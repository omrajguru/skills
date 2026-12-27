#!/usr/bin/env python3
"""Look at your own sites the way a signed out stranger would. Sends ordinary, harmless requests only."""
import json
import re
import socket
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

from common import CliError, Collector, base_parser, find_secrets, mask, parse_time, read_json, since_arg, utcnow

AGENT = "SirLeaksALot/1.0 (owner security check)"
# path -> (severity, title, pattern that proves it is real). Many sites answer 200 to everything, so content decides.
EXPOSED = {
    "/.env": ("critical", "The settings file is public", r"(?m)^\s*(?:export\s+)?[A-Z][A-Z0-9_]{2,}\s*=\s*\S"),
    "/.env.local": ("critical", "The settings file is public", r"(?m)^\s*(?:export\s+)?[A-Z][A-Z0-9_]{2,}\s*=\s*\S"),
    "/.env.production": ("critical", "The settings file is public", r"(?m)^\s*(?:export\s+)?[A-Z][A-Z0-9_]{2,}\s*=\s*\S"),
    "/.git/config": ("critical", "The whole code history can be downloaded", r"\[core\]"),
    "/.git/HEAD": ("critical", "The whole code history can be downloaded", r"^ref: refs/"),
    "/.aws/credentials": ("critical", "AWS keys are public", r"aws_access_key_id"),
    "/.npmrc": ("critical", "The npm login file is public", r"_authToken="),
    "/docker-compose.yml": ("high", "The server setup file is public", r"(?m)^services:"),
    "/backup.sql": ("critical", "A database backup is public", r"(?i)(CREATE TABLE|INSERT INTO)"),
    "/dump.sql": ("critical", "A database backup is public", r"(?i)(CREATE TABLE|INSERT INTO)"),
    "/actuator/env": ("critical", "Server settings are public", r"\"propertySources\""),
    "/debug/pprof/": ("high", "Debug pages are public", r"Types of profiles available"),
    "/server-status": ("medium", "The server status page is public", r"Apache Server Status"),
    "/phpinfo.php": ("medium", "Server details are public", r"phpinfo\(\)"),
    "/openapi.json": ("info", "The API's map is public", r"\"openapi\"\s*:"),
    "/swagger.json": ("info", "The API's map is public", r"\"swagger\"\s*:"),
}
TAKEOVER = [
    (r"\.s3[.\-][\w.\-]*amazonaws\.com$", r"NoSuchBucket"), (r"\.github\.io$", r"There isn't a GitHub Pages site here"),
    (r"\.cloudfront\.net$", r"ERROR: The request could not be satisfied[\s\S]*Bad request"),
    (r"\.(azurewebsites\.net|cloudapp\.azure\.com|trafficmanager\.net|blob\.core\.windows\.net|azureedge\.net|azurefd\.net)$", r"404 Web Site not found"),
    (r"\.(vercel\.app|vercel-dns(-\d+)?\.com)$", r"DEPLOYMENT_NOT_FOUND"), (r"\.netlify\.(app|com)$", r"Not Found - Request ID"),
    (r"\.herokuapp\.com$|\.herokudns\.com$", r"No such app"), (r"\.pages\.dev$|\.workers\.dev$", r"error code: 1016"),
    (r"\.amplifyapp\.com$", r"$^"), (r"\.(fly\.dev|onrender\.com|up\.railway\.app)$", r"Application not found|no-server"),
]


class Page:
    def __init__(self, status, headers, body, url):
        self.status, self.headers, self.url = status, headers, url
        self.text = body.decode("utf-8", "replace")


class Same(urllib.request.HTTPRedirectHandler):
    def __init__(self, follow):
        self.follow = follow

    def redirect_request(self, *args):
        return super().redirect_request(*args) if self.follow else None


def fetch(url, method="GET", headers=None, body=None, follow=True, limit=300_000, timeout=20):
    if urlparse(url).scheme not in ("http", "https"):
        raise CliError("only web addresses can be fetched")
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": AGENT, "Accept": "*/*", **(headers or {})})
    opener = urllib.request.build_opener(Same(follow))
    try:
        with opener.open(req, timeout=timeout) as r:
            return Page(r.status, r.headers, r.read(limit), r.url)
    except urllib.error.HTTPError as e:
        return Page(e.code, e.headers, e.read(limit), url)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CliError(f"could not reach {urlparse(url).netloc}: {getattr(e, 'reason', e)}")


def dns(name, kind):
    """DNS over HTTPS. Returns (status, answers), where status 3 means the name is gone."""
    codes = {"A": 1, "NS": 2, "CNAME": 5, "MX": 15, "TXT": 16, "CAA": 257}
    error = None
    for base in ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query"):
        try:
            page = fetch(f"{base}?name={quote(name)}&type={kind}", headers={"Accept": "application/dns-json"})
            data = json.loads(page.text)
            if data.get("Status") not in (0, 3):
                raise CliError(f"DNS answered with code {data.get('Status')}")
            return data["Status"], [a["data"].strip('"').replace('" "', "").rstrip(".") for a in data.get("Answer", []) if a["type"] == codes[kind]]
        except (CliError, ValueError, KeyError) as exc:
            error = exc
    raise CliError(f"DNS lookup failed for {name}: {error}")


class Web(Collector):
    def __init__(self, config, args):
        super().__init__("web", args.name, since_arg(args), args.mode)
        self.config, self.http = config, "http" if args.plain_http else "https"

    # one host -----------------------------------------------------------------
    def host(self, host):
        self.check(f"dns {host}", self.records, host)
        if self.http == "https":
            self.check(f"certificate {host}", self.certificate, host)
        self.check(f"pages {host}", self.pages, host)

    def records(self, host):
        status, cname = dns(host, "CNAME")
        self.have("host_dns", [f"{host} CNAME {c}" for c in cname])
        for target in cname:
            gone = dns(target, "A")[0] == 3
            for pattern, proof in TAKEOVER:
                if re.search(pattern, target):
                    text = ""
                    if not gone:
                        try:
                            text = fetch(f"{self.http}://{host}/").text
                        except CliError:
                            pass
                    if gone or re.search(proof, text):
                        self.finding("takeover", "high", host, "A stranger may be able to claim this address", f"points at {target}, which is unclaimed",
                                     "Delete the DNS record, or recreate the service behind it.")
                    break
            else:
                if gone:
                    self.finding("takeover", "medium", host, "A DNS record points at something gone", target, "Delete the record.")

    def certificate(self, host):
        try:
            with socket.create_connection((host, 443), timeout=15) as raw:
                with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as s:
                    cert = s.getpeercert()
        except ssl.SSLCertVerificationError as exc:
            self.finding("certificate", "high", host, "The site's certificate is broken", exc.verify_message, "Renew or reissue it.")
            return
        except OSError as exc:
            raise CliError(f"could not connect to {host}: {exc}")
        left = (datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc) - utcnow()).days
        if left < 14:
            self.finding("certificate", "high" if left < 5 else "medium", host, "The site's certificate is about to expire", f"{left} days left",
                         "Check that automatic renewal is working.", signal="expiring")
        issuer = dict(x[0] for x in cert["issuer"]).get("organizationName", "unknown")
        self.have("certificate_issuers", [f"{host} {issuer}"])

    def pages(self, host):
        root = f"{self.http}://{host}"
        home = fetch(root + "/", limit=2_000_000)
        same = (urlparse(home.url).hostname or "") == host.split(":")[0]
        if home.status < 400 and same:
            self.headers(host, home)
        for path, (sev, title, proof) in EXPOSED.items():
            page = fetch(root + path, follow=False, limit=20_000)
            html = "<html" in page.text[:2000].lower() and "phpinfo" not in path and "status" not in path and "pprof" not in path
            if page.status == 200 and not html and re.search(proof, page.text):
                self.finding("exposed", sev, f"{host}{path}", title, f"{host}{path} gives real content to strangers",
                             "Block it now. For settings, keys or code history, rotate every secret inside.", signal="open")
        odd = "https://sir-leaks-a-lot.invalid"
        for path in ["/", *self.config.get("cors_paths", {}).get(host, [])]:
            page = fetch(root + path, headers={"Origin": odd}, follow=False)
            if page.headers.get("Access-Control-Allow-Origin") == odd and str(page.headers.get("Access-Control-Allow-Credentials")).lower() == "true":
                self.finding("cors", "high", f"{host}{path}", "Any website can act as your signed in visitors", "every origin is accepted, with cookies",
                             "Allow a fixed list of your own origins.")

    def headers(self, host, page):
        h = page.headers
        csp = h.get("Content-Security-Policy", "")
        gaps = [label for label, missing in (
            ("Strict-Transport-Security", not h.get("Strict-Transport-Security")), ("Content-Security-Policy", not csp),
            ("X-Content-Type-Options", (h.get("X-Content-Type-Options") or "").lower() != "nosniff"),
            ("framing protection", "frame-ancestors" not in csp and not h.get("X-Frame-Options"))) if missing]
        if gaps:
            self.finding("headers", "low", host, "Browser protections are missing", ", ".join(gaps), "Add these response headers.")
        for hit in find_secrets(page.text):
            self.finding("exposed", hit[1], f"{host} {hit[0]}", f"{hit[0]} visible on the home page", mask(hit[2]), "Revoke it, then remove it.")

    # things that must refuse strangers ------------------------------------------
    def private_route(self, url):
        page = fetch(url, follow=False)
        where = page.headers.get("Location", "")
        self.have("private_routes_checked", [url])
        if 200 <= page.status < 300:
            self.finding("private_route", "high", url, "A private address answered a stranger", f"HTTP {page.status}, {len(page.text)} characters",
                         "Require sign in on the server. Then check the logs for who used it.", signal="open")
        elif page.status in (301, 302, 303, 307, 308) and not re.search(r"(?i)login|sign-?in|auth|clerk|accounts?\.", where):
            raise CliError(f"it redirected somewhere other than a sign in page ({urlparse(where).path or where}). Check by hand")
        elif page.status == 404 or page.status >= 500 or page.status == 429:
            raise CliError(f"HTTP {page.status}, so the sign in check is unproven. Check by hand")

    def mcp(self, url):
        """An unsigned tools/list only reads the menu. Private servers should answer 401."""
        def call(method, params, session=None):
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            extra = {"Mcp-Session-Id": session} if session else {}
            return fetch(url, "POST", {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **extra}, body, follow=False)
        first = call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "sir-leaks-a-lot", "version": "1"}})
        if first.status in (401, 403):
            return
        listed = call("tools/list", {}, first.headers.get("Mcp-Session-Id"))
        if listed.status in (401, 403):
            return
        if listed.status == 200 and '"tools"' in listed.text:
            names = re.findall(r'"name"\s*:\s*"([\w.\-/]+)"', listed.text)
            self.finding("mcp", "high", url, "An agent server shows its tools to strangers", f"unsigned request listed {len(names)} tools: {', '.join(names[:8])}",
                         "Require OAuth on every request. If the list is public by design, confirm that running a tool needs sign in, then accept this.",
                         signal=",".join(sorted(names)))
        else:
            raise CliError(f"unclear answer, HTTP {listed.status}. Check by hand")

    # domains -------------------------------------------------------------------
    def domain(self, name):
        self.have("nameservers", [f"{name} {n}" for n in dns(name, "NS")[1]])
        self.have("mail_servers", [f"{name} {m}" for m in dns(name, "MX")[1]])
        spf = [t for t in dns(name, "TXT")[1] if t.lower().startswith("v=spf1")]
        dmarc = [t for t in dns("_dmarc." + name, "TXT")[1] if t.lower().startswith("v=dmarc1")]
        policy = re.search(r"(?i)\bp\s*=\s*(\w+)", dmarc[0]) if dmarc else None
        if len(spf) != 1 or re.search(r"[+?]all\b", spf[0]):
            self.finding("email", "medium", name + " spf", "The list of approved senders is missing or too loose", f"{len(spf)} SPF records",
                         "Publish one SPF record ending in ~all or -all. For a domain that sends no mail, use v=spf1 -all.")
        if not policy:
            self.finding("email", "medium", name + " dmarc", "Strangers can send mail as this domain", "DMARC is missing", "Publish DMARC, starting at p=none with reports.")
        elif policy.group(1).lower() != "reject":
            self.finding("email", "low", name + " dmarc", "Fake mail from this domain is only partly blocked", f"DMARC is p={policy.group(1).lower()}",
                         "Read the DMARC reports, then move to p=reject.")

    def expiry(self, name):
        page = fetch(f"https://rdap.org/domain/{quote(name)}")
        if page.status != 200:
            raise CliError(f"registration data is unavailable, HTTP {page.status}")
        data = json.loads(page.text)
        ends = [parse_time(e["eventDate"]) for e in data.get("events", []) if e["eventAction"] == "expiration"]
        if ends:
            left = (ends[0] - utcnow()).days
            if left < 45:
                self.finding("expiry", "high" if left < 14 else "medium", name, "This domain is about to expire", f"{left} days left",
                             "Renew it and turn on auto renew.", signal="expiring")
        if not any("transfer" in s for s in data.get("status", [])):
            self.finding("expiry", "low", name, "This domain lacks a transfer lock", "status is " + (", ".join(data.get("status", [])) or "empty"), "Turn on the registrar lock.")

    def certificates_issued(self, name):
        page = fetch(f"https://crt.sh/?q={quote(name)}&output=json&exclude=expired", limit=8_000_000, timeout=60)
        if page.status != 200:
            raise CliError(f"certificate log is unavailable, HTTP {page.status}")
        self.have("hosts", {h.strip().lower() for row in json.loads(page.text) for h in row["name_value"].splitlines() if "*" not in h and "@" not in h})

    def run(self):
        c = self.config
        jobs = [(f"host {h}", self.host, h) for h in c.get("hosts", [])]
        jobs += [(f"private {u}", self.private_route, u) for u in c.get("private_routes", [])]
        jobs += [(f"mcp {u}", self.mcp, u) for u in c.get("mcp_servers", [])]
        for d in c.get("domains", []):
            jobs += [(f"domain {d}", self.domain, d), (f"expiry {d}", self.expiry, d)]
            if self.mode == "deep":
                jobs.append((f"issued {d}", self.certificates_issued, d))
        self.parallel(jobs, workers=6)


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--config", required=True, help="config.json, whose web section lists only things you own")
    parser.add_argument("--name", default="all")
    parser.add_argument("--plain-http", action="store_true", help="for local testing")
    args = parser.parse_args()
    config = (read_json(args.config) or {}).get("web") or {}
    if not any(config.get(k) for k in ("hosts", "private_routes", "mcp_servers", "domains")):
        sys.exit("The web section of the config is empty")
    probe = Web(config, args)
    probe.run()
    probe.save(args.out)


if __name__ == "__main__":
    main()
