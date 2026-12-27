#!/usr/bin/env python3
"""Sir Leaks-a-Lot's memory: plans runs, compares results with what is normal, and writes the report.

  sir_leaks.py init                     create the home folder and a starter config
  sir_leaks.py plan  [--mode deep]      print the commands for this run, with the right time window
  sir_leaks.py report RESULTS...        compare, write report.md, update memory
  sir_leaks.py accept ID --reason ...   mute a finding until it changes (or until --days pass)
  sir_leaks.py trust TARGET KIND [ITEM] approve new inventory (ITEM missing means every new one)
  sir_leaks.py status                   last good run per target, and what is still open
"""
import argparse
import hashlib
import os
import re
import sys
from datetime import timedelta

from common import SEVERITIES, find_secrets, iso, parse_time, read_json, scrub, utcnow, write_json

HERE = os.path.dirname(os.path.abspath(__file__))

# New items of these kinds raise a finding. Everything else is recorded quietly.
WATCH_NEW = {
    "admins": ("high", "A new identity has admin power"), "entra_admins": ("high", "A new directory admin appeared"),
    "iam_users": ("high", "A new IAM user appeared"), "access_keys": ("high", "A new access key appeared"),
    "outside_accounts": ("high", "Another AWS account gained access"), "roles": ("low", "A new role appeared"),
    "signin_networks": ("medium", "A sign in came from a new network"), "signin_places": ("high", "A sign in came from a new country"),
    "active_extra_regions": ("high", "Activity in a region you usually leave empty"), "servers": ("medium", "A new server appeared"),
    "public_urls": ("medium", "A new public function address appeared"), "open_routes": ("medium", "A new API route skips sign in at the gateway"),
    "functions": ("low", "A new function appeared"), "buckets": ("low", "A new bucket appeared"), "databases": ("low", "A new database appeared"),
    "dns_records": ("medium", "A DNS record was added or changed"), "host_dns": ("medium", "A site points somewhere new"),
    "nameservers": ("critical", "A domain's name servers changed"), "mail_servers": ("high", "A domain's mail servers changed"),
    "certificate_issuers": ("low", "A certificate came from a new issuer"), "hosts": ("low", "A new web address appeared"),
    "public_repos": ("high", "A repo is newly public"), "collaborators": ("high", "Someone gained access to a repo"),
    "deploy_keys": ("high", "A repo has a new deploy key"), "webhooks": ("medium", "A repo sends its events somewhere new"),
    "ssh_keys": ("high", "Your GitHub account has a new SSH key"), "org_admins": ("high", "The organization has a new admin"),
    "org_members": ("medium", "The organization has a new member"), "github_apps": ("medium", "A new GitHub app is installed"),
    "entra_apps": ("medium", "A new directory app appeared"), "entra_app_secrets": ("high", "A directory app has a new secret"),
    "oauth_grants": ("high", "A new app was given access to your directory"), "members": ("high", "Someone new can access this service"),
    "api_keys": ("high", "A new API key appeared"), "oauth_apps": ("high", "A new app or agent was connected"),
    "redirect_urls": ("medium", "A new sign in redirect address appeared"), "integrations": ("medium", "A new integration appeared"),
    "scheduled_tasks": ("low", "A new scheduled task appeared"), "projects": ("low", "A new project appeared"),
}
# Checks that read a time window, as opposed to current settings.
TIMED = {"identity", "repos", "activity", "entra_audit", "entra_signins", "credentials", "pipeline", "history", "logs"}
# Losing one of these weakens your defences.
WATCH_GONE = {"trails": ("critical", "An audit trail disappeared"), "detectors": ("high", "Threat detection disappeared")}


def home_dir(args):
    return os.path.abspath(os.path.expanduser(args.home or os.environ.get("SIR_LEAKS_HOME") or "~/.sir-leaks-a-lot"))


def finding_id(target, f):
    return hashlib.sha256(f"{target}|{f['check']}|{f['resource']}|{f['title']}".encode()).hexdigest()[:8]


def signal_of(f):
    return hashlib.sha256(f"{f['severity']}|{f.get('signal', f['evidence'])}".encode()).hexdigest()[:12]


def tool_hashes():
    out = {}
    for name in sorted(os.listdir(HERE)):
        if name.endswith(".py"):
            with open(os.path.join(HERE, name), "rb") as handle:
                out[name] = hashlib.sha256(handle.read().replace(b"\r\n", b"\n")).hexdigest()
    return out


def load(args):
    home = home_dir(args)
    config = read_json(os.path.join(home, "config.json"))
    if config is None:
        sys.exit(f"Sir Leaks has yet to be set up here. Run: sir_leaks.py init --home \"{home}\"")
    state = read_json(os.path.join(home, "state.json")) or {}
    for key in ("targets", "open", "accepted", "tools"):
        state.setdefault(key, {})
    return home, config, state


def targets(config):
    """Everything config says should be checked. A missing one makes the run partial."""
    out = [f"aws:{a['profile']}" for a in config.get("aws", [])]
    out += [f"azure:{a['subscription']}" for a in config.get("azure", [])]
    out += [f"github:{o}" for o in config.get("github", [])]
    if config.get("leaks", {}).get("repos") or config.get("leaks", {}).get("urls"):
        out.append("leaks:all")
    if any((config.get("web") or {}).values()):
        out.append("web:all")
    return out + [f"app:{a}" for a in config.get("apps", [])]


def cmd_init(args):
    home = home_dir(args)
    path = os.path.join(home, "config.json")
    if os.path.exists(path):
        sys.exit(f"{path} is already there, left as it was")
    example = read_json(os.path.join(HERE, "..", "assets", "config.example.json"))
    write_json(path, example)
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass
    print(f"Created {path}. Replace the examples with your own accounts.")


def quoted(parts):
    return " ".join(f'"{p}"' if re.search(r"[^\w@%+=:,./\\~-]", p) else p for p in map(str, parts))


def cmd_plan(args):
    home, config, state = load(args)
    runs = os.path.join(home, "runs", utcnow().strftime("%Y%m%d-%H%M"))
    print(f"# Results folder: {runs}")
    if state["tools"] and state["tools"] != tool_hashes():
        print("# STOP: the scripts changed since the last approved run. Review the change, then: sir_leaks.py trust sir-leaks:self tools")

    def since(target):
        good = parse_time((state["targets"].get(target) or {}).get("covered_until"))
        # Overlap by an hour: cloud logs arrive late. Repeats are merged by ID.
        return iso(good - timedelta(hours=1) if good else utcnow() - timedelta(days=7))

    def show(script, target, *extra):
        print(quoted(["python" if os.name == "nt" else "python3", os.path.join(HERE, script), "--mode", args.mode, "--since", since(target),
                      "--out", os.path.join(runs, re.sub(r"[^\w.\-]", "_", target) + ".json"), *extra]))

    for a in config.get("aws", []):
        extra = ["--profile", a["profile"], "--regions", *a.get("regions", ["us-east-1"])]
        for user in a.get("decoy_users", []):
            extra += ["--decoy-user", user]
        show("aws_audit.py", f"aws:{a['profile']}", *extra, *([] if a.get("cost_check", True) else ["--no-cost"]))
    for a in config.get("azure", []):
        show("azure_audit.py", f"azure:{a['subscription']}", "--subscription", a["subscription"])
    for owner in config.get("github", []):
        show("github_audit.py", f"github:{owner}", "--owner", owner)
    if "web:all" in targets(config):
        show("web_probe.py", "web:all", "--config", os.path.join(home, "config.json"))
    if "leaks:all" in targets(config):
        leaks = config["leaks"]
        show("leak_scan.py", "leaks:all", *[x for r in leaks.get("repos", []) for x in ("--repo", os.path.expanduser(r))],
             *[x for u in leaks.get("urls", []) for x in ("--url", u)])
    for app in config.get("apps", []):
        print(f"# app:{app}  use references/apps.md, window from {since('app:' + app)}, write {os.path.join(runs, 'app_' + app + '.json')}")


def check_result(data, path):
    need = {"target": str, "window": dict, "coverage": list, "findings": list}
    for key, kind in need.items():
        if not isinstance(data.get(key), kind):
            sys.exit(f"{path}: '{key}' is missing or the wrong shape. See references/results-format.md")
    for f in data["findings"]:
        missing = [k for k in ("check", "severity", "resource", "title", "evidence", "fix") if k not in f]
        if missing or f["severity"] not in SEVERITIES:
            sys.exit(f"{path}: a finding needs {missing or 'a valid severity'}. See references/results-format.md")


def compare_inventory(target, data, known, first):
    """Turn drift in the inventory into findings."""
    out, partial = [], any(c["status"] != "ok" for c in data["coverage"])
    for kind, items in (data.get("inventory") or {}).items():
        if kind not in known:
            known[kind] = sorted(items) if first else []  # after the first look, a new kind of thing is news too
            if first:
                continue
        if kind in WATCH_NEW:
            sev, title = WATCH_NEW[kind]
            for item in sorted(set(items) - set(known[kind])):
                out.append({"check": f"new:{kind}", "severity": sev, "resource": item, "title": title, "evidence": item, "signal": item,
                            "fix": "If this is yours, tell Sir Leaks to trust it. Otherwise follow references/emergency.md.", "event": True})
                if sev == "low":
                    known[kind] = sorted({*known[kind], item})  # minor drift is mentioned once
        else:
            known[kind] = sorted(set(known[kind]) | set(items))
    for kind, (sev, title) in WATCH_GONE.items():
        for item in sorted(set(known.get(kind, [])) - set((data.get("inventory") or {}).get(kind, []))):
            if not partial and (kind == "trails" or data.get("mode") == "deep"):  # quick runs visit fewer regions
                out.append({"check": f"gone:{kind}", "severity": sev, "resource": item, "title": title, "evidence": item, "signal": item,
                            "fix": "Find out who removed it, then restore it.", "event": True})
    return out


def cmd_report(args):
    home, config, state = load(args)
    now, results, seen, gaps, limits, notes, groups = utcnow(), [], set(), [], [], [], {"new": [], "changed": [], "open": [], "fixed": []}
    for path in args.results:
        data = read_json(path)
        if data is None:
            gaps.append(f"{os.path.basename(path)}: results are missing")
            continue
        check_result(data, path)
        results.append(scrub(data))

    tools, old_tools = tool_hashes(), state["tools"]
    if old_tools and old_tools != tools:
        changed = [n for n in sorted(set(tools) | set(old_tools)) if tools.get(n) != old_tools.get(n)]
        results.append({"target": "sir-leaks:self", "window": {}, "coverage": [], "findings": [{
            "check": "self", "severity": "medium", "resource": "scripts", "title": "Sir Leaks's own files changed since the last run", "event": True,
            "evidence": ", ".join(changed), "signal": str(sorted(tools.items())), "fix": "If you updated the skill, approve it: sir_leaks.py trust sir-leaks:self tools"}]})
    elif not old_tools:
        state["tools"] = tools

    baseline = []
    for data in results:
        target = data["target"]
        seen.add(target)
        mem = state["targets"].setdefault(target, {})
        first = not mem.get("baselined")
        if first and data.get("inventory"):
            baseline.append(target)
            mem["baselined"] = iso(now)
        notes += data.get("notes") or []
        found = data["findings"] + compare_inventory(target, data, mem.setdefault("inventory", {}), first)
        bad = [c for c in data["coverage"] if c["status"] != "ok"]
        for c in bad:
            text = f"{target}, {c['check']}: {c.get('reason') or c['status']}"
            (limits if f"{target}, {c['check']}" in config.get("known_gaps", []) else gaps).append(text)
        ran = {c["check"] for c in data["coverage"] if c["status"] == "ok"}
        current = {}
        for f in found:
            fid, sig = finding_id(target, f), signal_of(f)
            if fid in current and SEVERITIES.index(current[fid]["severity"]) <= SEVERITIES.index(f["severity"]):
                continue
            current[fid] = {**f, "id": fid, "target": target, "sig": sig}
        for fid, f in current.items():
            muted = state["accepted"].get(fid)
            until = parse_time(muted.get("until")) if muted else None
            if muted and muted["sig"] == f["sig"] and (until is None or until > now):
                state["open"].pop(fid, None)
                continue
            before = state["open"].get(fid)
            f["first_seen"] = before["first_seen"] if before else iso(now)
            status = "open" if before and before["sig"] == f["sig"] else "changed" if before or muted else "new"
            if muted:
                state["accepted"].pop(fid)
            state["open"][fid] = f
            groups[status].append(f)
        for fid, f in list(state["open"].items()):
            if f["target"] != target or fid in current:
                continue
            if f.get("event"):  # an event stays listed until a person has looked at it
                if f["severity"] in ("critical", "high", "medium"):
                    groups["open"].append(f)
                else:
                    state["open"].pop(fid)
            elif f.get("by", f["check"]) not in ran or f.get("deep") and data.get("mode") != "deep":
                groups["open"].append({**f, "unchecked": True})
            else:
                groups["fixed"].append(state["open"].pop(fid))
        # Move the window forward only when everything that reads history worked. Otherwise the next run catches up.
        # Permission gaps repeat every run, so they are reported without holding the window back.
        until = data["window"].get("until")
        stuck = any(c["status"] == "failed" and c["check"].split()[0] in TIMED for c in bad)
        if ran and not stuck and parse_time(until):
            mem["covered_until"] = until
        mem["last_run"] = iso(now)

    missing = [t for t in targets(config) if t not in seen]
    gaps += [f"{t}: skipped this run" for t in missing]
    for f in state["open"].values():
        if f["target"] not in seen:
            groups["open"].append({**f, "unchecked": True})

    text = render(now, groups, gaps, limits, notes, baseline, len(state["accepted"]))
    write_json(os.path.join(home, "state.json"), state)
    out = args.out or os.path.join(home, "reports", now.strftime("%Y-%m-%d-%H%M") + ".md")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(text)
    print(f"\nSaved to {out}")


def verdict(groups, gaps):
    live = groups["new"] + groups["changed"] + groups["open"]
    worst = min((SEVERITIES.index(f["severity"]) for f in live), default=9)
    fresh = min((SEVERITIES.index(f["severity"]) for f in groups["new"] + groups["changed"]), default=9)
    if worst <= 1 or fresh <= 2:
        return "Needs you" + (" (and some systems went unchecked)" if gaps else "")
    if gaps:
        return "Partly checked"
    return "Quiet, with known items still open" if worst <= 2 else "All clear"


def render(now, groups, gaps, limits, notes, baseline, muted):
    order = lambda f: (SEVERITIES.index(f["severity"]), f["target"], f["resource"])
    out = [f"# Sir Leaks-a-Lot, {iso(now)[:16].replace('T', ' ')} UTC", "", f"**{verdict(groups, gaps)}**", ""]
    total = {s: sum(f["severity"] == s for k in ("new", "changed", "open") for f in groups[k]) for s in SEVERITIES}
    out += [", ".join(f"{n} {s}" for s, n in total.items() if n) or "No findings.", ""]
    for key, title in (("new", "New"), ("changed", "Changed"), ("open", "Still open"), ("fixed", "Fixed since last time")):
        rows = sorted(groups[key], key=order)
        if not rows:
            continue
        out += [f"## {title}", ""]
        big = rows if key == "fixed" else [f for f in rows if f["severity"] in ("critical", "high", "medium")]
        for f in big:
            line = f"- **{f['severity'].upper()}** {clean(f['title'])} (`{clean(f['resource'])}`, {f['target']}, id `{f['id']}`)"
            if key == "fixed":
                out.append(line)
                continue
            out += [line, f"  - Evidence: {clean(f['evidence'])}", f"  - Fix: {clean(f['fix'])}"]
            if f.get("unchecked"):
                out.append("  - Carried over: this one was left out of today's checks.")
        small = [f for f in rows if f not in big]
        if small:
            out += ["", f"<details><summary>{len(small)} minor</summary>", ""]
            out += [f"- {f['severity']}: {clean(f['title'])} (`{clean(f['resource'])}`, id `{f['id']}`). {clean(f['evidence'])}" for f in small] + ["", "</details>"]
        out.append("")
    if gaps:
        out += ["## Unchecked", ""] + [f"- {clean(g)}" for g in gaps] + [""]
    if limits:
        out += ["## Known limits", ""] + [f"- {clean(g)}" for g in limits] + [""]
    if baseline:
        out += ["## First look", "", "These are now treated as normal, so please review them once: " + ", ".join(baseline) + ". See state.json, inventory.", ""]
    if notes:
        out += ["## Notes", ""] + [f"- {clean(n)}" for n in notes] + [""]
    if muted:
        out += [f"{muted} accepted finding(s) stayed quiet.", ""]
    return "\n".join(out)


def clean(text):
    """Log text comes from strangers, so strip anything that could act as markup."""
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]", " ", str(text))
    return re.sub(r"[`<>\[\]|]", "", text)[:600]


def cmd_accept(args):
    home, _, state = load(args)
    f = state["open"].pop(args.id, None)
    if not f:
        sys.exit(f"{args.id} is missing from the open findings. Run: sir_leaks.py status")
    if find_secrets(args.reason):
        sys.exit("The reason contains something that looks like a secret. Reword it.")
    state["accepted"][args.id] = {"sig": f["sig"], "title": f["title"], "resource": f["resource"], "target": f["target"], "reason": args.reason,
                                  "on": iso(utcnow()), "until": iso(utcnow() + timedelta(days=args.days)) if args.days else None}
    if f["check"].startswith("new:"):
        trust(state, f["target"], f["check"][4:], f["resource"])
    write_json(os.path.join(home, "state.json"), state)
    print(f"Accepted: {f['title']} ({f['resource']})")


def trust(state, target, kind, item):
    known = state["targets"].setdefault(target, {}).setdefault("inventory", {}).setdefault(kind, [])
    if item not in known:
        known.append(item)
        known.sort()


def cmd_trust(args):
    home, _, state = load(args)
    if (args.target, args.kind) == ("sir-leaks:self", "tools"):
        state["tools"] = tool_hashes()
        done = [i for i, f in state["open"].items() if f["target"] == "sir-leaks:self"]
    else:
        done = [i for i, f in state["open"].items() if f["target"] == args.target and f["check"] in (f"new:{args.kind}", f"gone:{args.kind}")
                and args.item in (None, f["resource"])]
        if not done:
            sys.exit("No matching items. Run: sir_leaks.py status")
    for fid in done:
        f = state["open"].pop(fid)
        if f["check"].startswith("new:"):
            trust(state, f["target"], args.kind, f["resource"])
        elif f["check"].startswith("gone:"):
            state["targets"][f["target"]]["inventory"][args.kind].remove(f["resource"])
        print(f"Trusted: {f['resource']}")
    write_json(os.path.join(home, "state.json"), state)


def cmd_status(args):
    _, config, state = load(args)
    for t in targets(config):
        good = (state["targets"].get(t) or {}).get("covered_until")
        print(f"{t}: " + (f"covered until {good}" if good else "waiting for its first complete run"))
    for fid, f in sorted(state["open"].items(), key=lambda x: SEVERITIES.index(x[1]["severity"])):
        print(f"{fid}  {f['severity']:<8}  {f['title']}  ({f['resource']}, {f['target']})")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--home", help="Sir Leaks's private folder (default ~/.sir-leaks-a-lot, or SIR_LEAKS_HOME)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", parents=[shared])
    sub.add_parser("plan", parents=[shared]).add_argument("--mode", choices=["quick", "deep"], default="quick")
    p = sub.add_parser("report", parents=[shared])
    p.add_argument("results", nargs="+")
    p.add_argument("--out")
    p = sub.add_parser("accept", parents=[shared])
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--days", type=int)
    p = sub.add_parser("trust", parents=[shared])
    p.add_argument("target")
    p.add_argument("kind")
    p.add_argument("item", nargs="?")
    sub.add_parser("status", parents=[shared])
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    {"init": cmd_init, "plan": cmd_plan, "report": cmd_report, "accept": cmd_accept, "trust": cmd_trust, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    main()
