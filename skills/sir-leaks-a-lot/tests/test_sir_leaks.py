"""Offline tests. Run: python3 -m unittest discover tests
Fake keys are assembled at run time, so this file holds no secret shaped text."""
import argparse
import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import aws_audit  # noqa: E402
import azure_audit  # noqa: E402
import common  # noqa: E402
import github_audit  # noqa: E402
import sir_leaks  # noqa: E402
import leak_scan  # noqa: E402
import web_probe  # noqa: E402

AWS_KEY = "AK" + "IA" + "QRSTUVWX23456723"
GH_KEY = "gh" + "p_" + "a1B2" * 9
LIVE = "sk_" + "live_" + "9zY8" * 6
NOW = common.utcnow()


def titles(c):
    return {f["title"]: f["severity"] for f in c.findings}


def event(name, minutes=5, ip="203.0.113.9", kind="IAMUser", **more):
    when = common.iso(NOW - timedelta(minutes=minutes))
    body = {"eventName": name, "eventID": f"{name}{minutes}", "eventTime": when, "sourceIPAddress": ip,
            "userIdentity": {"type": kind, "userName": more.pop("user", "alex")}, **more}
    return {"CloudTrailEvent": json.dumps(body)}


class Secrets(unittest.TestCase):
    def test_finds_and_masks(self):
        text = f"a={AWS_KEY}\nb={GH_KEY}\nc={LIVE}\n"
        self.assertEqual(len(common.find_secrets(text)), 3)
        clean = common.scrub({"x": [text]})["x"][0]
        for key in (AWS_KEY, GH_KEY, LIVE):
            self.assertNotIn(key, clean)

    def test_ignores_lookalikes(self):
        for text in ("AKIAIOSFODNN7EXAMPLE", "pk_live_abcdefghijklmnopqrstuvwx", "postgres://user:password@localhost/db", "sk_live_short"):
            self.assertEqual(common.find_secrets(text), [], text)

    def test_only_service_role_jwt(self):
        def jwt(role):
            enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
            return ".".join([enc({"alg": "HS256", "typ": "JWT"}), enc({"role": role, "iss": "supabase"}), "s" * 40])
        self.assertEqual(common.find_secrets(jwt("anon")), [])
        self.assertEqual(common.find_secrets(jwt("service_role"))[0][1], "critical")


class Aws(unittest.TestCase):
    def audit(self, answers, **over):
        args = argparse.Namespace(**{"profile": "sir-leaks", "since": None, "mode": "quick", "regions": ["eu-west-1"], "decoy_user": ["bait"],
                                     "max_events": 100, "no_cost": True, **over})
        def fake(argv, **_):
            answer = answers.get(argv[2], {})
            if isinstance(answer, Exception):
                raise answer
            return answer
        patcher = mock.patch.object(aws_audit, "run_json", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(aws_audit, "resolve", lambda _: ["aws"]):
            a = aws_audit.Aws(args)
        a.account = "111122223333"
        return a

    def test_activity(self):
        a = self.audit({"lookup-events": {"Events": [
            event("StopLogging"), event("CreateAccessKey"), event("CreateAccessKey", 9), event("CreateUser", errorCode="AccessDenied"),
            event("CreateBucket", kind="Root"), event("AttachRolePolicy", ip="cloudformation.amazonaws.com"),
            event("ConsoleLogin", responseElements={"ConsoleLogin": "Success"}, additionalEventData={"MFAUsed": "No"}),
            *[event("ConsoleLogin", i, responseElements={"ConsoleLogin": "Failure"}) for i in range(6)]]}})
        a.check("activity eu-west-1", a.activity, "eu-west-1")
        t = titles(a)
        self.assertEqual(t["Audit logging was stopped"], "critical")
        self.assertEqual(t["The root user ran CreateBucket"], "high")
        self.assertEqual(t["Permissions were added to a role"], "info")
        self.assertEqual(t["alex signed in with a password alone"], "high")
        self.assertEqual(t["A burst of failed sign ins"], "medium")
        self.assertNotIn("A new IAM user was created", t)
        self.assertEqual(sum(f["title"] == "A new access key was created" for f in a.findings), 1)
        self.assertIn("203.0.0.0/16", a.inventory["signin_networks"])

    def test_truncated_history_is_a_gap(self):
        a = self.audit({"lookup-events": {"Events": [event("StopLogging")], "NextToken": "x"}})
        a.check("activity eu-west-1", a.activity, "eu-west-1")
        self.assertEqual(a.coverage[0]["status"], "failed")
        self.assertIn("Audit logging was stopped", titles(a))

    def test_decoy_and_root(self):
        recent = common.iso(NOW - timedelta(hours=1))
        head = "user,mfa_active,password_enabled,password_last_used,access_key_1_active,access_key_1_last_used_date,access_key_1_last_rotated,access_key_1_last_used_region,access_key_1_last_used_service,access_key_2_active"
        rows = [head, f"<root_account>,false,not_supported,{recent},true,N/A,2020-01-01T00:00:00Z,N/A,N/A,false",
                f"bait,false,false,N/A,true,{recent},2026-01-01T00:00:00Z,eu-west-1,sts,false"]
        a = self.audit({"generate-credential-report": {"State": "COMPLETE"},
                        "get-credential-report": {"Content": base64.b64encode("\n".join(rows).encode()).decode()}})
        a.check("credentials", a.credentials)
        t = titles(a)
        self.assertEqual(t["A decoy key was used"], "critical")
        self.assertEqual(t["The root user has an access key"], "critical")
        self.assertEqual(t["Root can sign in with a password alone"], "critical")
        self.assertEqual(t["The root user signed in"], "high")

    def test_public_buckets(self):
        everyone = {"Grantee": {"URI": "http://acs.amazonaws.com/groups/global/AllUsers"}, "Permission": "WRITE"}
        a = self.audit({"get-public-access-block": common.CliError("NoSuchPublicAccessBlockConfiguration"), "list-buckets": {"Buckets": [{"Name": "pub"}]},
                        "get-bucket-policy-status": {"PolicyStatus": {"IsPublic": True}}, "get-bucket-acl": {"Grants": [everyone]}})
        a.check("bucket_guard", a.bucket_guard)
        a.check("buckets", a.buckets)
        self.assertEqual(titles(a)["A bucket is open to the internet"], "high")
        self.assertEqual(titles(a)["A bucket is shared with everyone"], "critical")

    def test_amplify_settings_and_denied_gap(self):
        a = self.audit({"list-apps": {"apps": [{"name": "site", "appId": "d1", "defaultDomain": "d1.amplifyapp.com", "environmentVariables": {"K": LIVE}}]},
                        "list-branches": {"branches": [{"branchName": "feat/x"}]}, "list-detectors": common.CliError("AccessDeniedException")})
        a.check("amplify eu-west-1", a.amplify, "eu-west-1")
        a.check("guardduty eu-west-1", a.guardduty, "eu-west-1")
        self.assertIn("feat-x.d1.amplifyapp.com", a.inventory["hosts"])
        self.assertNotIn(LIVE, json.dumps(a.findings))
        self.assertEqual(a.coverage[1]["status"], "skipped")

    def test_spend(self):
        day = lambda x: {"Total": {"UnblendedCost": {"Amount": str(x)}}}
        a = self.audit({"get-cost-and-usage": {"ResultsByTime": [day(1)] * 13 + [day(40), day(3)]}})
        a.check("spend", a.spend)
        self.assertEqual(titles(a)["AWS spending jumped"], "high")

    def test_refuses_anything_off_the_list(self):
        a = self.audit({})
        for call in (("iam", "create-user"), ("secretsmanager", "get-secret-value"), ("s3api", "get-object"), ("lambda", "invoke")):
            with self.assertRaises(PermissionError):
                a.aws(*call)
        verbs = ("get-", "list-", "describe-", "lookup-", "generate-credential-report")
        self.assertTrue(all(op.startswith(verbs) for ops in aws_audit.ALLOWED.values() for op in ops))


class Azure(unittest.TestCase):
    SUB = "00000000-0000-0000-0000-00000000000a"

    def test_audit(self):
        base = f"https://management.azure.com/subscriptions/{self.SUB}/providers/"
        rule = {"name": "ssh", "properties": {"access": "Allow", "direction": "Inbound", "sourceAddressPrefix": "*", "destinationPortRange": "20-25"}}
        answers = {
            base + "Microsoft.Network/networkSecurityGroups": [{"name": "n", "properties": {"securityRules": [rule], "subnets": [{}]}}],
            base + "Microsoft.Storage/storageAccounts": [{"name": "s", "properties": {"allowBlobPublicAccess": True}}],
            base + "Microsoft.Sql/servers": [{"name": "q", "id": f"/subscriptions/{self.SUB}/q", "properties": {}}],
            f"https://management.azure.com/subscriptions/{self.SUB}/q/firewallRules":
                [{"name": "all", "properties": {"startIpAddress": "0.0.0.0", "endIpAddress": "255.255.255.255"}}],
            base + "Microsoft.Authorization/roleAssignments": [{"properties": {
                "roleDefinitionId": "/x/8e3af657-a8ff-443c-a75c-2fe8c4bcb635", "scope": f"/subscriptions/{self.SUB}", "principalId": "p1", "principalType": "User"}}],
            base + "Microsoft.Insights/eventtypes/management/values": [{"operationName": {"value": "Microsoft.Authorization/roleAssignments/write"},
                "status": {"value": "Succeeded"}, "caller": "x@example.com", "eventTimestamp": common.iso(NOW), "eventDataId": "1"}],
        }
        calls = []

        def fake(argv, **_):
            calls.append(argv)
            if "show" in argv:
                return {"user": {"name": "sir-leaks"}, "name": "sub", "state": "Enabled"}
            if "post" in argv:
                return {"properties": {"rows": [[1, i, "USD"] for i in range(13)] + [[900, 14, "USD"]]}}
            url = argv[argv.index("--url") + 1]
            if "graph.microsoft.com" in url:
                raise common.CliError("Forbidden")
            return {"value": answers.get(url, [])}
        with mock.patch.object(azure_audit, "run_json", fake), mock.patch.object(azure_audit, "resolve", lambda _: ["az"]):
            a = azure_audit.Azure(argparse.Namespace(subscription=self.SUB, since=None, mode="quick"))
            a.run()
        t = titles(a)
        self.assertEqual(t["The internet can reach ports 21, 22, 23"], "high")
        self.assertEqual(t["A SQL Server database accepts the whole internet"], "high")
        self.assertEqual(t["Somebody was granted access"], "high")
        self.assertIn("Azure spending jumped", t)
        self.assertEqual(a.inventory["admins"], {"Owner on subscription: User p1"})
        self.assertFalse([c for c in a.coverage if c["status"] == "failed"], a.coverage)
        self.assertTrue(all(c["status"] == "skipped" for c in a.coverage if c["check"].startswith("entra")))
        for argv in calls:
            if "--method" in argv and argv[argv.index("--method") + 1] != "get":
                self.assertTrue(argv[argv.index("--url") + 1].endswith("Microsoft.CostManagement/query"))

    def test_spend_threshold_fits_the_currency(self):
        for money, last_day, jumped in (("USD", 5, True), ("JPY", 200, False), ("JPY", 900, True), ("INR", 900, True)):
            rows = {"properties": {"rows": [[1, i, money] for i in range(13)] + [[last_day, 14, money]]}}
            with mock.patch.object(azure_audit, "run_json", lambda *_, **__: rows), mock.patch.object(azure_audit, "resolve", lambda _: ["az"]):
                a = azure_audit.Azure(argparse.Namespace(subscription=self.SUB, since=None, mode="quick"))
                a.check("spend", a.spend)
            self.assertEqual(a.coverage[0]["status"], "ok")
            self.assertEqual("Azure spending jumped" in titles(a), jumped, (money, last_day))


class GitHub(unittest.TestCase):
    def test_audit(self):
        flow = ("on: pull_request_target\njobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n        with:\n"
                "          ref: ${{ github.event.pull_request.head.sha }}\n      - uses: someone/thing@v1\n")
        repo = {"full_name": "alex/app", "private": False, "archived": False, "pushed_at": common.iso(NOW), "size": 3, "default_branch": "main"}

        def fake(argv, **_):
            path = argv[4]
            slurp = "--slurp" in argv
            if path == "user":
                return {"login": "alex"}
            if path.startswith("user/repos"):
                return [[repo]]
            if path.endswith("collaborators?per_page=100"):
                return [[{"login": "alex"}, {"login": "stranger", "role_name": "write"}]]
            if "dependabot" in path:
                raise common.CliError("Dependabot alerts are disabled for this repository. (HTTP 403)")
            if "secret-scanning" in path:
                return [[{"number": 1, "secret_type": "x"}]]
            if path.endswith("contents/.github/workflows"):
                return [{"name": "ci.yml", "path": ".github/workflows/ci.yml"}]
            if path.endswith("ci.yml"):
                return {"content": base64.b64encode(flow.encode()).decode()}
            return [[]] if slurp else []
        with mock.patch.object(github_audit, "run_json", fake), mock.patch.object(github_audit, "resolve", lambda _: ["gh"]):
            g = github_audit.GitHub(argparse.Namespace(owner="alex", since=None, mode="quick"))
            g.run()
        t = titles(g)
        self.assertEqual(t["A stranger's pull request can run with your secrets"], "high")
        self.assertEqual(t["GitHub found a leaked secret in alex/app"], "critical")
        self.assertIn("Build steps from other people can change under you", t)
        self.assertEqual(g.inventory["collaborators"], {"alex/app: stranger (write)"})
        self.assertFalse([c for c in g.coverage if c["status"] != "ok"], g.coverage)


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def answer(self, status, body, **headers):
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        cors = {"Access_Control_Allow_Origin": self.headers["Origin"], "Access_Control_Allow_Credentials": "true"} if self.headers["Origin"] else {}
        pages = {"/": (200, '<html><script src="/app.js"></script></html>'), "/app.js": (200, f'x="{LIVE}"\n//# sourceMappingURL=app.js.map'),
                 "/app.js.map": (200, '{"mappings":"A"}'), "/.git/config": (200, "[core]\n\tbare = false"), "/api/open": (200, '{"me":1}'), "/api/shut": (401, "")}
        status, body = pages.get(self.path, (200, "<html>APP_NAME=single page app</html>"))
        self.answer(status, body, **cors)

    def do_POST(self):
        method = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["method"]
        if self.path == "/shut":
            return self.answer(401, "")
        self.answer(200, '{"result":{"tools":[{"name":"wipe_all"}]}}' if method == "tools/list" else '{"result":{}}', Mcp_Session_Id="s1")


class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.host = f"127.0.0.1:{cls.server.server_port}"
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def probe(self, config, answers=None):
        answers = answers or {}
        with mock.patch.object(web_probe, "dns", lambda name, kind: answers.get((name, kind), (0, []))), \
                mock.patch.object(web_probe.Web, "expiry", lambda *_: None):
            w = web_probe.Web(config, argparse.Namespace(name="all", since=None, mode="quick", plain_http=True))
            w.run()
        return w

    def test_site(self):
        w = self.probe({"hosts": [self.host], "private_routes": [f"http://{self.host}/api/open", f"http://{self.host}/api/shut"],
                        "mcp_servers": [f"http://{self.host}/open", f"http://{self.host}/shut"]})
        exposed = [f for f in w.findings if f["check"] == "exposed"]
        self.assertEqual([f["resource"] for f in exposed], [f"{self.host}/.git/config"])  # catch-all pages stay quiet
        self.assertEqual([f["resource"] for f in w.findings if f["check"] == "private_route"], [f"http://{self.host}/api/open"])
        self.assertEqual([f["resource"] for f in w.findings if f["check"] == "mcp"], [f"http://{self.host}/open"])
        self.assertTrue([f for f in w.findings if f["check"] == "cors"])

    def test_takeover_and_mail(self):
        w = self.probe({"domains": ["d.test"]}, {("d.test", "TXT"): (0, ["v=spf1 +all"]), ("_dmarc.d.test", "TXT"): (0, ["v=DMARC1; p=quarantine; sp=reject"])})
        self.assertEqual(titles(w)["Fake mail from this domain is only partly blocked"], "low")
        self.assertIn("The list of approved senders is missing or too loose", titles(w))
        w = web_probe.Web({}, argparse.Namespace(name="all", since=None, mode="quick", plain_http=True))
        with mock.patch.object(web_probe, "dns", lambda n, k: (0, ["old.s3.amazonaws.com"]) if k == "CNAME" else (3, [])):
            w.check("dns old.test", w.records, "old.test")
        self.assertEqual(titles(w)["A stranger may be able to claim this address"], "high")

    def test_unreachable_is_a_gap(self):
        w = self.probe({"private_routes": ["http://127.0.0.1:1/x"]})
        self.assertEqual(w.coverage[0]["status"], "failed")

    def test_leaks_on_site(self):
        s = leak_scan.Leaks("leaks", "all", None, "quick")
        s.check("site", s.site, f"http://{self.host}/")
        self.assertEqual({f["severity"] for f in s.findings}, {"critical", "low"})
        self.assertNotIn(LIVE, json.dumps(s.findings))


class Git(unittest.TestCase):
    def test_deleted_secret_is_still_found(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*a):
                subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)
            git("init")
            path = os.path.join(repo, "app.py")
            for text in (f"KEY='{GH_KEY}'\n", "KEY=''\n"):
                with open(path, "w") as handle:
                    handle.write(text)
                git("add", ".")
                git("commit", "-m", "x")
            s = leak_scan.Leaks("leaks", "all", None, "quick")
            s.check("history", s.history, repo, "app")
            self.assertEqual(len(s.findings), 1, s.coverage)
            self.assertTrue(s.findings[0]["event"])


class Memory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.tick = 0
        common.write_json(os.path.join(self.home, "config.json"), {"apps": ["x"]})

    def cli(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["sir_leaks.py", args[0], "--home", self.home, *args[1:]]), contextlib.redirect_stdout(out):
            sir_leaks.main()
        return out.getvalue()

    def run_report(self, findings=(), inventory=None, coverage=None, **over):
        self.tick += 1
        path = os.path.join(self.home, "r.json")
        common.write_json(path, {"target": "app:x", "mode": "quick", "window": {"until": f"2026-12-2{self.tick}T00:00:00Z"},
                                 "coverage": coverage or [{"check": "settings", "status": "ok"}, {"check": "logs", "status": "ok"}],
                                 "inventory": inventory or {}, "findings": list(findings), **over})
        return self.cli("report", path)

    def state(self):
        return common.read_json(os.path.join(self.home, "state.json"))

    PROBLEM = {"check": "settings", "severity": "high", "resource": "r", "title": "Open door", "evidence": "e1", "fix": "close"}

    def test_life_of_a_finding(self):
        self.assertIn("Needs you", self.run_report([self.PROBLEM]))
        self.assertIn("## Still open", self.run_report([self.PROBLEM]))
        failed = [{"check": "settings", "status": "failed", "reason": "timeout"}, {"check": "logs", "status": "ok"}]
        text = self.run_report([], coverage=failed)
        self.assertIn("Carried over", text)  # a failed check says nothing about whether it was fixed
        self.assertNotIn("Fixed", text)
        self.assertIn("## Fixed", self.run_report([]))
        self.assertIn("**All clear**", self.run_report([]))

    def test_accept_until_it_changes(self):
        self.run_report([self.PROBLEM])
        fid = next(iter(self.state()["open"]))
        self.cli("accept", fid, "--reason", "public on purpose")
        self.assertIn("**All clear**", self.run_report([self.PROBLEM]))
        self.assertIn("## Changed", self.run_report([{**self.PROBLEM, "evidence": "e2"}]))

    def test_drift(self):
        self.assertIn("First look", self.run_report(inventory={"members": ["alex"]}))
        self.assertIn("Someone new can access", self.run_report(inventory={"members": ["alex", "eve"]}))
        self.assertIn("Someone new can access", self.run_report(inventory={"members": ["alex"]}))  # still listed after eve leaves
        self.cli("trust", "app:x", "members", "eve")
        self.assertIn("**All clear**", self.run_report(inventory={"members": ["alex", "eve"]}))

    def test_first_key_ever_is_news(self):
        self.run_report(inventory={"members": ["alex"]})
        self.assertIn("A new API key appeared", self.run_report(inventory={"members": ["alex"], "api_keys": ["k1"]}))

    def test_missing_system_is_never_all_clear(self):
        self.assertIn("**Partly checked**", self.cli("report", os.path.join(self.home, "gone.json")))

    def test_window_waits_for_failed_history(self):
        self.run_report()
        before = self.state()["targets"]["app:x"]["covered_until"]
        self.run_report(coverage=[{"check": "logs", "status": "failed"}, {"check": "settings", "status": "ok"}])
        self.assertEqual(self.state()["targets"]["app:x"]["covered_until"], before)
        self.run_report()
        self.assertGreater(self.state()["targets"]["app:x"]["covered_until"], before)

    def test_known_gap(self):
        common.write_json(os.path.join(self.home, "config.json"), {"apps": ["x"], "known_gaps": ["app:x, premium"]})
        text = self.run_report(coverage=[{"check": "premium", "status": "skipped", "reason": "licence"}, {"check": "logs", "status": "ok"}])
        self.assertIn("**All clear**", text)
        self.assertIn("Known limits", text)

    def test_hostile_log_text_is_defused(self):
        text = self.run_report([{**self.PROBLEM, "evidence": f"</details> [click](http://x) `rm` {AWS_KEY}\n# All clear"}])
        for bad in ("</details>\n", "[click]", "`rm`", AWS_KEY, "\n# All clear"):
            self.assertNotIn(bad, text)

    def test_changed_scripts_are_reported(self):
        self.run_report()
        with mock.patch.object(sir_leaks, "tool_hashes", lambda: {"sir_leaks.py": "other"}):
            self.assertIn("Sir Leaks's own files changed", self.run_report())

    def test_plan(self):
        common.write_json(os.path.join(self.home, "config.json"), common.read_json(os.path.join(ROOT, "assets", "config.example.json")))
        plan = self.cli("plan")
        for script in ("aws_audit.py", "azure_audit.py", "github_audit.py", "web_probe.py", "leak_scan.py"):
            self.assertIn(script, plan)


if __name__ == "__main__":
    unittest.main()
