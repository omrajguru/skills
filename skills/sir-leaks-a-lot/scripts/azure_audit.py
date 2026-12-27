#!/usr/bin/env python3
"""Read only Azure and Entra audit. Uses GET requests through `az rest`, plus one cost query."""
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from datetime import timedelta

from common import CliError, Collector, base_parser, iso, parse_time, resolve, run_json, since_arg, utcnow

ARM, GRAPH = "https://management.azure.com", "https://graph.microsoft.com/v1.0"
STRONG_ROLES = {"8e3af657-a8ff-443c-a75c-2fe8c4bcb635": "Owner", "b24988ac-6180-42a0-ab88-20f7382dd24c": "Contributor",
                "18d7d88d-d35e-4fb5-a5c3-7773c20a72d9": "User Access Administrator",
                "f58310d9-a9f6-439a-9e8d-f62e7b41a168": "Role Based Access Control Administrator"}
RISKY_PORTS = (21, 22, 23, 445, 1433, 2375, 3306, 3389, 5432, 5900, 6379, 6443, 8888, 9200, 11434, 27017)
OPEN = {"*", "0.0.0.0/0", "0.0.0.0", "internet", "any", "::/0"}
EVENTS = [
    (r"diagnosticsettings/delete$", "critical", "Audit logging was removed"),
    (r"roleassignments/write$", "high", "Somebody was granted access"),
    (r"roledefinitions/write$", "high", "A custom role was changed"),
    (r"elevateaccess/action$", "critical", "An admin took control of every subscription"),
    (r"securityrules/write$|networksecuritygroups/write$", "medium", "A firewall rule changed"),
    (r"locks/delete$", "medium", "A deletion lock was removed"),
    (r"runcommand/action$", "high", "A command was run on a server"),
    (r"storageaccounts/listkeys/action$", "low", "Storage keys were read"),
    (r"vaults/(write|accesspolicies/write)$", "medium", "A key vault's settings changed"),
    (r"pricings/write$|securitycontacts/delete$", "medium", "Defender settings changed"),
    (r"virtualmachines/write$", "low", "A server was created or changed"),
    (r"federatedidentitycredentials/write$", "high", "A new outside login was trusted"),
]
# Smallest jump worth reporting: roughly two US dollars. Currencies missing here use 2.
SMALL_JUMP = {"BRL": 11, "CNY": 14, "DKK": 14, "INR": 150, "JPY": 300, "KRW": 2800, "NOK": 20, "RUB": 160, "SEK": 20, "TWD": 60}
FIX_EVENT = "Confirm this was you. If it was somebody else, follow references/emergency.md, section Azure."


class Azure(Collector):
    def __init__(self, args):
        super().__init__("azure", args.subscription, since_arg(args), args.mode)
        self.cli, self.args = resolve("az"), args
        self.sub = f"/subscriptions/{args.subscription}"

    def get(self, url, **params):
        """GET only. Query values travel separately, so symbols survive every shell."""
        rows, url = [], url if url.startswith("https://") else ARM + url
        if not url.startswith((ARM + "/", GRAPH + "/")):
            raise PermissionError("only Azure Resource Manager and Microsoft Graph are allowed")
        argv = [*self.cli, "rest", "--method", "get", "--url", url, "--output", "json"]
        if params:
            argv += ["--url-parameters", *[f"{k.replace('api_version', 'api-version').replace('odata_', '$')}={v}" for k, v in params.items()]]
        for _ in range(40):
            page = run_json(argv)
            if "value" not in page:
                return page
            rows += page["value"] if isinstance(page["value"], list) else [page["value"]]
            link = page.get("nextLink") or page.get("@odata.nextLink")
            if not link:
                return rows
            if not link.startswith((ARM + "/", GRAPH + "/")):
                raise CliError("the next page pointed at an unexpected address")
            argv = [*self.cli, "rest", "--method", "get", "--url", link, "--output", "json"]
        raise CliError("results were cut off after 40 pages")

    def listing(self, provider, version):
        return self.get(f"{self.sub}/providers/{provider}", api_version=version)

    def identity(self):
        me = run_json([*self.cli, "account", "show", "--subscription", self.args.subscription, "--output", "json"])
        self.me = me["user"]["name"]
        self.notes.append(f"Subscription {me['name']}, state {me['state']}.")

    def access(self):
        for a in self.get(f"{self.sub}/providers/Microsoft.Authorization/roleAssignments", api_version="2022-04-01"):
            p = a["properties"]
            role = STRONG_ROLES.get(p["roleDefinitionId"].split("/")[-1])
            if role:
                scope = "subscription" if p["scope"].lower() == self.sub.lower() else p["scope"].split("/")[-1] or "everything"
                self.have("admins", [f"{role} on {scope}: {p.get('principalType', 'identity')} {p['principalId']}"])

    def firewalls(self):
        for nsg in self.listing("Microsoft.Network/networkSecurityGroups", "2023-09-01"):
            p = nsg["properties"]
            live = bool(p.get("networkInterfaces") or p.get("subnets"))
            for rule in p.get("securityRules", []):
                r = rule["properties"]
                sources = [str(s).lower() for s in [r.get("sourceAddressPrefix"), *(r.get("sourceAddressPrefixes") or [])] if s]
                if r.get("access") != "Allow" or r.get("direction") != "Inbound" or not OPEN & set(sources):
                    continue
                ports = [str(x) for x in [r.get("destinationPortRange"), *(r.get("destinationPortRanges") or [])] if x]
                hit = sorted({n for n in RISKY_PORTS for x in ports if covers(x, n)})
                if hit:
                    what = "every port" if "*" in ports else "ports " + ", ".join(map(str, hit))
                    self.finding("firewalls", "high" if live else "low", f"{nsg['name']} {rule['name']}", f"The internet can reach {what}",
                                 "rule in use" if live else "rule is unused", "Limit the source to your own address, or use Bastion.")

    def storage(self):
        for a in self.listing("Microsoft.Storage/storageAccounts", "2023-01-01"):
            p, name = a["properties"], a["name"]
            self.have("storage", [name])
            if p.get("allowBlobPublicAccess", False):
                self.finding("storage", "medium", name, "Files here can be made public", "allowBlobPublicAccess is on",
                             "Turn it off unless a container serves public files.")
            if p.get("supportsHttpsTrafficOnly") is False:
                self.finding("storage", "medium", name, "Storage accepts plain HTTP", "HTTPS only is off", "Require secure transfer.")
            if p.get("minimumTlsVersion") in ("TLS1_0", "TLS1_1"):
                self.finding("storage", "low", name, "Storage accepts outdated encryption", p["minimumTlsVersion"], "Set the minimum to TLS 1.2.")
            if self.mode == "deep" and p.get("allowSharedKeyAccess", True):
                self.finding("storage", "info", name, "Storage still accepts account keys", "shared key access is on",
                             "Move apps to managed identities, then turn keys off.", deep=True)

    def databases(self):
        for provider, version, kind in (("Microsoft.Sql/servers", "2021-11-01", "SQL Server"),
                                        ("Microsoft.DBforPostgreSQL/flexibleServers", "2022-12-01", "Postgres"),
                                        ("Microsoft.DBforMySQL/flexibleServers", "2021-05-01", "MySQL")):
            for s in self.listing(provider, version):
                self.have("databases", [f"{kind} {s['name']}"])
                for rule in self.get(f"{s['id']}/firewallRules", api_version=version):
                    r = rule["properties"]
                    if r["startIpAddress"] == "0.0.0.0" and r["endIpAddress"] == "255.255.255.255":
                        self.finding("databases", "high", s["name"], f"A {kind} database accepts the whole internet", rule["name"],
                                     "Delete this rule and allow only your apps.")
                    elif r["startIpAddress"] == r["endIpAddress"] == "0.0.0.0":
                        self.finding("databases", "medium", s["name"] + " azure", f"A {kind} database accepts any Azure customer",
                                     "the allow Azure services rule is on", "Use a private endpoint or your app's fixed addresses.")

    def vaults(self):
        for v in self.listing("Microsoft.KeyVault/vaults", "2023-07-01"):
            p = v["properties"]
            self.have("vaults", [v["name"]])
            if (p.get("networkAcls") or {}).get("defaultAction", "Allow") == "Allow" and p.get("publicNetworkAccess", "Enabled") == "Enabled":
                self.finding("vaults", "low", v["name"], "A key vault answers from any network", "sign in is still required",
                             "Limit it to the networks your apps use.")
            if not p.get("enablePurgeProtection"):
                self.finding("vaults", "low", v["name"], "A key vault can be wiped for good", "purge protection is off", "Turn on purge protection.")

    def web_apps(self):
        for a in self.listing("Microsoft.Web/sites", "2022-03-01"):
            p = a["properties"]
            self.have("web_apps", [a["name"]])
            self.have("hosts", p.get("hostNames") or [])
            if not p.get("httpsOnly"):
                self.finding("web_apps", "medium", a["name"], "An app answers over plain HTTP", "HTTPS only is off", "Turn on HTTPS only.")
        for a in self.listing("Microsoft.App/containerApps", "2023-05-01"):
            ingress = ((a["properties"].get("configuration") or {}).get("ingress")) or {}
            self.have("web_apps", [a["name"]])
            if ingress.get("external"):
                self.have("hosts", [ingress.get("fqdn")])

    def registries(self):
        for r in self.listing("Microsoft.ContainerRegistry/registries", "2023-07-01"):
            p = r["properties"]
            if p.get("anonymousPullEnabled"):
                self.finding("registries", "high", r["name"], "Strangers can download your container images", "anonymous pull is on",
                             "Turn it off, then rotate any secret baked into an image.")
            if p.get("adminUserEnabled"):
                self.finding("registries", "low", r["name"], "The shared registry admin login is on", "admin user enabled", "Use identities instead.")

    def ai_services(self):
        for a in self.listing("Microsoft.CognitiveServices/accounts", "2023-05-01"):
            self.have("ai_services", [a["name"]])
            if not a["properties"].get("disableLocalAuth"):
                self.finding("ai_services", "low", a["name"], "An AI service accepts long lived keys", "key sign in is on",
                             "Move to managed identities. Stolen AI keys run up large bills.")

    def activity(self):
        since = max(self.since, self.started - timedelta(days=89))
        rows = self.get(f"{self.sub}/providers/Microsoft.Insights/eventtypes/management/values", api_version="2015-04-01",
                        odata_filter=f"eventTimestamp ge '{iso(since)}' and eventTimestamp le '{iso(self.started)}'")
        groups, failures = defaultdict(list), defaultdict(int)
        for e in rows:
            op, status = e["operationName"]["value"].lower(), (e.get("status") or {}).get("value", "")
            who = e.get("caller") or "Azure itself"
            if status == "Failed" and (e.get("subStatus") or {}).get("value") in ("Forbidden", "Unauthorized"):
                failures[who] += 1
            if status not in ("Succeeded", "Success"):
                continue
            for pattern, sev, title in EVENTS:
                if re.search(pattern, op):
                    groups[(op, who, sev, title, e["eventTimestamp"][:10])].append(e)
                    break
        for (op, who, sev, title, day), evs in groups.items():
            times = sorted(e["eventTimestamp"] for e in evs)
            ips = sorted({(e.get("httpRequest") or {}).get("clientIpAddress") or "unknown address" for e in evs})[:4]
            self.finding("activity", sev, f"{op} {who} {day}", title,
                         f"{len(evs)} time(s) by {who}, {times[0]} to {times[-1]}, from {', '.join(ips)}", FIX_EVENT, signal=times[-1], event=True)
        for who, count in failures.items():
            if count >= 10:
                self.finding("activity", "medium", f"denied {who} {iso(self.started)[:10]}", "Many refused requests from one identity",
                             f"{count} refusals for {who}", "Often a broken app. Also what a stolen login looks like.", signal="burst", event=True)

    def logging(self):
        if not self.get(f"{self.sub}/providers/Microsoft.Insights/diagnosticSettings", api_version="2021-05-01-preview"):
            self.finding("logging", "low", "subscription", "Audit history is kept for 90 days only", "export is missing",
                         "Send the activity log to a storage account.")

    def defender(self):
        for a in self.listing("Microsoft.Security/alerts", "2022-01-01"):
            p = a["properties"]
            if p.get("status") in ("Active", "InProgress"):
                sev = {"High": "critical", "Medium": "high", "Low": "medium"}.get(p.get("severity"), "info")
                self.finding("defender", sev, a["name"], f"Defender: {p.get('alertDisplayName')}", p.get("compromisedEntity", ""),
                             "Open it in Defender for Cloud and follow references/emergency.md.", event=True)

    # Entra ----------------------------------------------------------------------
    def entra_admins(self):
        for role in self.get(f"{GRAPH}/directoryRoles", odata_expand="members"):
            if re.search(r"Administrator", role["displayName"]):
                self.have("entra_admins", [f"{role['displayName']}: {m.get('userPrincipalName') or m.get('displayName') or m['id']}"
                                           for m in role.get("members", [])])

    def entra_defaults(self):
        if not self.get(f"{GRAPH}/policies/identitySecurityDefaultsEnforcementPolicy").get("isEnabled"):
            self.finding("entra_defaults", "medium", "tenant", "Microsoft's basic sign in protections are off", "security defaults are off",
                         "Turn them on, or confirm Conditional Access requires MFA for everyone and then accept this.")

    def entra_apps(self):
        now = utcnow()
        for app in self.get(f"{GRAPH}/applications", odata_select="displayName,appId,passwordCredentials,keyCredentials"):
            self.have("entra_apps", [f"{app['displayName']} {app['appId']}"])
            for c in app.get("passwordCredentials", []) + app.get("keyCredentials", []):
                self.have("entra_app_secrets", [f"{app['displayName']} {c['keyId']}"])
                end = parse_time(re.sub(r"\.\d+", "", c.get("endDateTime") or ""))
                if end and (end - now).days > 730:
                    self.finding("entra_apps", "low", f"{app['appId']} {c['keyId']}", "An app secret lasts for years",
                                 f"{app['displayName']} until {end.date()}", "Replace it with one lasting six months or less.")

    def entra_grants(self):
        for g in self.get(f"{GRAPH}/oauth2PermissionGrants"):
            self.have("oauth_grants", [f"{g['clientId']} {g['consentType']} {' '.join(sorted(g.get('scope', '').split()))}"])

    def entra_audit(self):
        watch = re.compile(r"(?i)add (owned? |owner|service principal|member to role|app role)|consent to application|credentials|"
                           r"disable strong|reset user password|(update|delete) (conditional access|policy)|invite external user")
        for e in self.get(f"{GRAPH}/auditLogs/directoryAudits", odata_filter=f"activityDateTime ge {iso(self.since)}"):
            if e.get("result") == "success" and watch.search(e["activityDisplayName"]):
                by = e.get("initiatedBy") or {}
                who = (by.get("user") or {}).get("userPrincipalName") or (by.get("app") or {}).get("displayName") or "unknown"
                what = ", ".join(t.get("displayName") or t.get("userPrincipalName") or "" for t in e.get("targetResources", []))
                self.finding("entra_audit", "high" if re.search("(?i)role|credential|consent|strong", e["activityDisplayName"]) else "medium",
                             e["id"], f"Directory change: {e['activityDisplayName']}", f"{what} by {who} at {e['activityDateTime']}", FIX_EVENT, event=True)

    def entra_signins(self):
        fails = defaultdict(list)
        for s in self.get(f"{GRAPH}/auditLogs/signIns", odata_filter=f"createdDateTime ge {iso(self.since)}"):
            who, place = s.get("userPrincipalName"), s.get("location") or {}
            if (s.get("status") or {}).get("errorCode") == 0:
                self.have("signin_places", [f"{who} {place.get('countryOrRegion') or 'unknown'}"])
            else:
                fails[who].append(s.get("ipAddress"))
        for who, ips in fails.items():
            if len(ips) >= 10:
                self.finding("entra_signins", "medium", f"{who} {iso(self.started)[:10]}", "A burst of failed sign ins",
                             f"{len(ips)} failures for {who} from {len(set(ips))} address(es)", "Check MFA on this account.", signal="burst", event=True)

    def spend(self):
        end = self.started.date()
        body = {"type": "ActualCost", "timeframe": "Custom",
                "timePeriod": {"from": f"{end - timedelta(days=15)}T00:00:00Z", "to": f"{end - timedelta(days=1)}T23:59:59Z"},
                "dataset": {"granularity": "Daily", "aggregation": {"total": {"name": "Cost", "function": "Sum"}}}}
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as handle:
            json.dump(body, handle)
        try:  # Azure's cost reader is a POST that only returns data. It is the single one here.
            data = run_json([*self.cli, "rest", "--method", "post", "--url",
                             f"{ARM}{self.sub}/providers/Microsoft.CostManagement/query", "--url-parameters", "api-version=2023-03-01",
                             "--body", "@" + path, "--output", "json"])
        finally:
            os.unlink(path)
        rows = data["properties"]["rows"]
        if len(rows) < 5:
            return
        days, money = [float(r[0]) for r in rows], rows[-1][-1]
        latest, usual = max(days[-2:]), sorted(days[:-2])[len(days[:-2]) // 2]
        self.notes.append(f"Azure spend: latest day {latest:.2f} {money}, typical day {usual:.2f} {money}.")
        if latest > usual * 2.5 and latest - usual > SMALL_JUMP.get(money, 2):
            self.finding("spend", "medium", f"spend {end}", "Azure spending jumped", f"{latest:.2f} {money} in a day against {usual:.2f}",
                         "Open Cost analysis grouped by service.", event=True)

    def run(self):
        self.me = None
        self.check("identity", self.identity)
        if not self.me:
            return
        jobs = [self.access, self.firewalls, self.storage, self.databases, self.vaults, self.web_apps, self.registries, self.ai_services,
                self.activity, self.logging, self.defender, self.entra_admins, self.entra_defaults, self.entra_apps, self.entra_grants,
                self.entra_audit, self.entra_signins, self.spend]
        self.parallel([(f.__name__, f) for f in jobs], workers=6)


def covers(port_range, port):
    if port_range == "*":
        return True
    lo, _, hi = port_range.partition("-")
    return lo.isdigit() and int(lo) <= port <= int(hi or lo)


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--subscription", required=True, help="subscription ID")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", args.subscription):
        sys.exit("--subscription needs the subscription ID, a 36 character value")
    if not resolve("az"):
        sys.exit("The Azure CLI is missing. See references/setup.md.")
    audit = Azure(args)
    audit.run()
    audit.save(args.out)


if __name__ == "__main__":
    main()
