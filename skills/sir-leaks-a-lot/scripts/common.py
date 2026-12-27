"""Shared pieces for every Sir Leaks-a-Lot collector. Standard library only."""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

SEVERITIES = ["critical", "high", "medium", "low", "info"]

# (name, severity, pattern). High confidence formats only, so alerts stay worth reading.
SECRET_PATTERNS = [
    ("AWS access key", "critical", r"\b(?:AKIA|ASIA)[A-Z2-7]{16}\b"),
    ("Private key", "critical", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY(?: BLOCK)?-----"),
    ("GitHub token", "critical", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b"),
    ("Anthropic key", "critical", r"\bsk-ant-[A-Za-z0-9_\-]{30,}"),
    ("OpenAI key", "critical", r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{30,}"),
    ("Live secret key (Stripe, Clerk or WorkOS style)", "critical", r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}"),
    ("Test secret key (Stripe, Clerk or WorkOS style)", "medium", r"\bsk_test_[A-Za-z0-9]{20,}"),
    ("Supabase secret key", "critical", r"\bsb_secret_[A-Za-z0-9_\-]{20,}"),
    ("Resend key", "high", r"\bre_[A-Za-z0-9]{8,}_[A-Za-z0-9]{16,}\b"),
    ("Slack token", "critical", r"\bxox[abprs]-[A-Za-z0-9\-]{20,}"),
    ("Slack webhook", "high", r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{20,}"),
    ("Discord webhook", "high", r"https://discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{40,}"),
    ("npm token", "critical", r"\bnpm_[A-Za-z0-9]{36}\b"),
    ("Azure storage key", "critical", r"AccountKey=[A-Za-z0-9+/]{80,}={0,2}"),
    ("Azure client secret", "critical", r"(?<![A-Za-z0-9_~.\-])[A-Za-z0-9_~.\-]{3}8Q~[A-Za-z0-9_~.\-]{34}(?![A-Za-z0-9_~.\-])"),
    ("Google API key", "medium", r"\bAIza[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])"),
    ("Google OAuth secret", "critical", r"\bGOCSPX-[A-Za-z0-9_\-]{28}"),
    ("Telegram bot token", "high", r"\b\d{8,10}:AA[A-Za-z0-9_\-]{33}(?![A-Za-z0-9_\-])"),
    ("Database URL with password", "critical",
     r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)://[^\s:/@'\"`<>]*:[^\s@'\"`<>/]{6,}@[^\s'\"`<>/]+"),
    ("AWS secret access key", "critical",
     r"(?i)aws_?secret_?(?:access_?)?key['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"),
]
JWT = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")
COMPILED = [(n, s, re.compile(p)) for n, s, p in SECRET_PATTERNS]
PLACEHOLDER = re.compile(
    r"(?i)example|placeholder|changeme|your[_\-]|xxxx|<[a-z_ \-]+>|\$\{|\{\{|:password@|:pass@|:postgres@|localhost|127\.0\.0\.1")


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def fingerprint(value):
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:10]


def mask(value):
    """Keep enough to recognise a secret, too little to use it."""
    return f"{value[:4]}****(fp {fingerprint(value)})"


def service_role_jwt(token):
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return isinstance(claims, dict) and claims.get("role") == "service_role"
    except Exception:
        return False


def find_secrets(text):
    """Return [(name, severity, secret, offset)] for real looking secrets in text."""
    hits = []
    for name, severity, pattern in COMPILED:
        for m in pattern.finditer(text):
            if name != "Private key" and PLACEHOLDER.search(m.group(0)):
                continue
            hits.append((name, severity, m.group(0), m.start()))
    for m in JWT.finditer(text):
        if service_role_jwt(m.group(0)):
            hits.append(("Supabase service role key", "critical", m.group(0), m.start()))
    return hits


def scrub(value):
    """Mask anything secret shaped, everywhere, before it reaches disk or a report."""
    if isinstance(value, str):
        for _, _, pattern in COMPILED:
            value = pattern.sub(lambda m: mask(m.group(0)), value)
        return JWT.sub(lambda m: mask(m.group(0)), value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


def resolve(tool):
    """Find a CLI. On Windows, call Azure's own Python so symbols in URLs survive cmd.exe."""
    path = shutil.which(tool)
    if not path:
        return None
    if tool == "az" and path.lower().endswith((".cmd", ".bat")):
        python = os.path.join(os.path.dirname(os.path.dirname(path)), "python.exe")
        if os.path.exists(python):
            return [python, "-IBm", "azure.cli"]
    return [path]


class CliError(Exception):
    def __init__(self, message):
        super().__init__(message)
        low = message.lower()
        self.denied = any(w in low for w in (
            "accessdenied", "access denied", "unauthorizedoperation", "not authorized", "authorizationfailed",
            "authorization_requestdenied", "insufficient privileges", "http 403", "forbidden",
            "must have admin rights", "not accessible by"))
        self.missing = any(w in low for w in ("nosuch", "notfound", "not found", "http 404", "does not exist"))


def run_json(argv, timeout=120, env=None):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        raise CliError(f"timed out after {timeout}s")
    except OSError as exc:
        raise CliError(str(exc))
    if done.returncode != 0:
        lines = (done.stderr or done.stdout or "command failed").strip().splitlines()
        raise CliError(" ".join(line.strip() for line in lines if line.strip())[:400])
    if not done.stdout.strip():
        return {}
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise CliError("the command returned something other than JSON")


class Collector:
    """Holds one collector's results. Every check records whether it really ran."""

    def __init__(self, kind, target, since=None, mode="quick"):
        self.target = f"{kind}:{target}"
        self.kind = kind
        self.mode = mode
        self.started = utcnow()
        self.since = since or self.started - timedelta(days=2)
        self.findings, self.coverage, self.inventory, self.notes = [], [], {}, []
        self.local = threading.local()

    def finding(self, check, severity, resource, title, evidence, fix, signal=None, event=False, deep=False):
        assert severity in SEVERITIES
        self.findings.append({
            "check": check, "severity": severity, "resource": str(resource), "title": title,
            "evidence": str(evidence), "fix": fix, "event": event, "deep": deep,
            "by": getattr(self.local, "check", check),  # lets the report tell "fixed" from "unchecked"
            "signal": str(signal if signal is not None else evidence)})

    def have(self, kind, items):
        bucket = self.inventory.setdefault(kind, set())
        bucket.update(str(i) for i in items if i)

    def cover(self, check, status="ok", reason=""):
        self.coverage.append({"check": check, "status": status, "reason": reason})

    def check(self, name, func, *args):
        """Run one check. A failure is recorded as a gap, so silence always means it ran."""
        outer = getattr(self.local, "check", None)
        self.local.check = name
        try:
            result = func(*args)
            self.cover(name)
            return result
        except CliError as exc:
            self.cover(name, "skipped" if exc.denied else "failed",
                       ("permission needed: " if exc.denied else "") + str(exc)[:240])
        except Exception as exc:  # one broken check must leave the others running
            self.cover(name, "failed", f"{type(exc).__name__}: {exc}"[:240])
        finally:
            if outer:
                self.local.check = outer
            else:
                del self.local.check
        return None

    def parallel(self, jobs, workers=8):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(self.check, name, func, *args) for name, func, *args in jobs]:
                future.result()

    def save(self, path):
        data = scrub({
            "target": self.target, "mode": self.mode,
            "window": {"since": iso(self.since), "until": iso(self.started)},
            "finished": iso(utcnow()), "coverage": sorted(self.coverage, key=lambda c: c["check"]),
            "inventory": {k: sorted(v) for k, v in sorted(self.inventory.items())},
            "notes": self.notes, "findings": self.findings})
        write_json(path, data)
        gaps = sum(c["status"] != "ok" for c in self.coverage)
        print(f"{self.target}: {len(self.findings)} findings, {len(self.coverage)} checks, {gaps} gaps -> {path}")


def write_json(path, data):
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def read_json(path, default=None):
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8-sig") as handle:
        return json.load(handle)


def base_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--since", help="start of the window, ISO time (default: 2 days ago)")
    parser.add_argument("--mode", choices=["quick", "deep"], default="quick")
    parser.add_argument("--out", required=True, help="where to write the results JSON")
    return parser


def since_arg(args):
    since = parse_time(args.since)
    if args.since and not since:
        sys.exit("--since needs an ISO time such as 2026-12-27T00:00:00Z")
    return since
