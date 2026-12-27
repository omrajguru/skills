#!/usr/bin/env python3
"""Read only AWS audit through the AWS CLI. Every call is on the allowlist below."""
import csv
import io
import base64
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import timedelta
from urllib.parse import unquote

from common import CliError, Collector, base_parser, find_secrets, iso, mask, parse_time, resolve, run_json, since_arg, utcnow

# The complete set of calls this script can make. Calls that return secrets or change anything stay off it.
ALLOWED = {
    "sts": {"get-caller-identity"},
    "iam": {"generate-credential-report", "get-credential-report", "get-account-summary", "list-roles",
            "list-entities-for-policy", "get-account-password-policy", "list-attached-user-policies",
            "list-attached-role-policies", "list-groups-for-user", "list-attached-group-policies"},
    "ec2": {"describe-regions", "describe-security-groups", "describe-network-interfaces", "describe-instances",
            "describe-snapshots", "describe-images", "get-ebs-encryption-by-default"},
    "s3api": {"list-buckets", "get-public-access-block", "get-bucket-policy-status", "get-bucket-acl",
              "get-bucket-versioning"},
    "s3control": {"get-public-access-block"},
    "rds": {"describe-db-instances", "describe-db-snapshots", "describe-db-snapshot-attributes"},
    "lambda": {"list-functions", "list-function-url-configs", "get-policy"},
    "apigateway": {"get-rest-apis", "get-resources"},
    "apigatewayv2": {"get-apis", "get-routes"},
    "amplify": {"list-apps", "list-branches"},
    "cloudtrail": {"describe-trails", "get-trail-status", "lookup-events"},
    "guardduty": {"list-detectors", "list-findings", "get-findings"},
    "accessanalyzer": {"list-analyzers", "list-findings"},
    "route53": {"list-hosted-zones", "list-resource-record-sets"},
    "cloudfront": {"list-distributions"},
    "cognito-idp": {"list-user-pools", "describe-user-pool"},
    "cognito-identity": {"list-identity-pools", "describe-identity-pool"},
    "dynamodb": {"list-tables", "describe-continuous-backups"},
    "sqs": {"list-queues", "get-queue-attributes"},
    "sns": {"list-topics", "get-topic-attributes"},
    "secretsmanager": {"list-secrets"},
    "ce": {"get-cost-and-usage"},
}
RISKY_PORTS = {21: "FTP", 22: "SSH", 23: "Telnet", 445: "SMB", 1433: "SQL Server", 1521: "Oracle", 2375: "Docker",
               2376: "Docker", 3306: "MySQL", 3389: "Remote Desktop", 5432: "Postgres", 5601: "Kibana",
               5900: "VNC", 5984: "CouchDB", 6379: "Redis", 6443: "Kubernetes", 8888: "Jupyter",
               9200: "Elasticsearch", 10250: "Kubelet", 11211: "Memcached", 11434: "Ollama", 27017: "MongoDB"}
EVENTS = {
    "StopLogging": ("critical", "Audit logging was stopped"), "DeleteTrail": ("critical", "An audit trail was deleted"),
    "UpdateTrail": ("high", "An audit trail was changed"),
    "PutEventSelectors": ("high", "Audit log coverage was changed"),
    "DeleteDetector": ("critical", "GuardDuty was switched off"),
    "UpdateDetector": ("medium", "GuardDuty settings were changed"),
    "DeleteFlowLogs": ("high", "Network logs were deleted"),
    "DeactivateMFADevice": ("high", "An MFA device was removed"),
    "CreateUser": ("high", "A new IAM user was created"),
    "CreateAccessKey": ("high", "A new access key was created"),
    "CreateLoginProfile": ("high", "Console access was given to a user"),
    "UpdateLoginProfile": ("high", "A user's console password was changed"),
    "AttachUserPolicy": ("high", "Permissions were added to a user"),
    "PutUserPolicy": ("high", "Permissions were added to a user"),
    "AddUserToGroup": ("medium", "A user joined a permission group"),
    "AttachRolePolicy": ("medium", "Permissions were added to a role"),
    "PutRolePolicy": ("medium", "Permissions were added to a role"),
    "UpdateAssumeRolePolicy": ("high", "A role's trust settings changed"),
    "CreateOpenIDConnectProvider": ("high", "A new outside login provider was trusted"),
    "CreateSAMLProvider": ("high", "A new outside login provider was trusted"),
    "PutBucketPolicy": ("medium", "A bucket policy changed"), "PutBucketAcl": ("medium", "A bucket's sharing changed"),
    "DeleteBucketPublicAccessBlock": ("high", "A bucket's public access guard was removed"),
    "DeleteAccountPublicAccessBlock": ("high", "The account's public access guard was removed"),
    "PutBucketPublicAccessBlock": ("low", "A bucket's public access guard changed"),
    "AuthorizeSecurityGroupIngress": ("medium", "A firewall opening was added"),
    "ModifySnapshotAttribute": ("high", "A disk snapshot's sharing changed"),
    "ModifyImageAttribute": ("medium", "A machine image's sharing changed"),
    "ModifyDBSnapshotAttribute": ("high", "A database snapshot's sharing changed"),
    "PutKeyPolicy": ("medium", "An encryption key's policy changed"),
    "ScheduleKeyDeletion": ("high", "An encryption key is set for deletion"),
    "CreateFunctionUrlConfig": ("medium", "A public function address was created"),
    "RunInstances": ("low", "New servers were started"), "ImportKeyPair": ("medium", "An SSH key was imported"),
    "LeaveOrganization": ("critical", "The account left its organization"),
}
FIX_EVENT = "Confirm this was you. If it was somebody else, follow references/emergency.md, section AWS."
OLD_RUNTIMES = re.compile(r"^(nodejs(4|6|8|10|12|14|16|18)|python(2|3\.[6-9]$)|ruby2|java8$|go1|dotnetcore|dotnet[56])")


class Aws(Collector):
    def __init__(self, args):
        super().__init__("aws", args.profile, since_arg(args), args.mode)
        self.cli = resolve("aws")
        self.profile, self.args = args.profile, args
        self.home_regions = list(dict.fromkeys(args.regions + ["us-east-1"]))
        self.account = self.arn = None
        self.regions, self.guarded = self.home_regions, False

    def aws(self, service, op, *extra, region=None):
        if op not in ALLOWED.get(service, ()):
            raise PermissionError(f"{service} {op} is outside the read only allowlist")
        argv = [*self.cli, service, op, "--output", "json"]
        if self.profile != "default":
            argv += ["--profile", self.profile]
        argv += ["--region", region or self.home_regions[0], *map(str, extra)]
        for attempt in range(3):
            try:
                return run_json(argv, env={**os.environ, "AWS_PAGER": ""})
            except CliError as exc:
                if attempt == 2 or "throttl" not in str(exc).lower() and "rate exceeded" not in str(exc).lower():
                    raise
                time.sleep(2 * (attempt + 1))

    def maybe(self, *args, **kw):
        """For settings where 'absent' is an ordinary answer."""
        try:
            return self.aws(*args, **kw)
        except CliError as exc:
            if exc.missing:
                return None
            raise

    # identity ---------------------------------------------------------------
    def identity(self):
        me = self.aws("sts", "get-caller-identity")
        self.account, self.arn = me["Account"], me["Arn"]
        if self.arn.endswith(":root"):
            self.finding("self_access", "high", self.arn, "Sir Leaks is signed in as the root user", self.arn,
                         "Create the read only login in references/setup.md and remove root access keys.")
            return
        try:
            names = self.own_policies()
        except CliError:
            self.notes.append("Sir Leaks's own permissions were unreadable, so confirm its login is read only.")
            return
        strong = [n for n in names if n in ("AdministratorAccess", "PowerUserAccess", "IAMFullAccess")]
        if strong:
            self.finding("self_access", "medium", self.arn, "Sir Leaks's login can change things",
                         ", ".join(strong), "Switch this profile to the read only login in references/setup.md.")

    def own_policies(self):
        name = self.arn.split("/")
        if ":user/" in self.arn:
            user = name[-1]
            got = self.aws("iam", "list-attached-user-policies", "--user-name", user)["AttachedPolicies"]
            for group in self.aws("iam", "list-groups-for-user", "--user-name", user)["Groups"]:
                got += self.aws("iam", "list-attached-group-policies", "--group-name", group["GroupName"])["AttachedPolicies"]
        elif ":assumed-role/" in self.arn:
            got = self.aws("iam", "list-attached-role-policies", "--role-name", name[1])["AttachedPolicies"]
        else:
            return []
        return [p["PolicyName"] for p in got]

    def find_regions(self):
        rows = self.aws("ec2", "describe-regions")["Regions"]
        self.regions = sorted({r["RegionName"] for r in rows} | set(self.home_regions))

    # accounts ---------------------------------------------------------------
    def credentials(self):
        for _ in range(12):
            if self.aws("iam", "generate-credential-report").get("State") == "COMPLETE":
                break
            time.sleep(2)
        raw = base64.b64decode(self.aws("iam", "get-credential-report")["Content"]).decode()
        now = utcnow()
        for row in csv.DictReader(io.StringIO(raw)):
            user, root = row["user"], row["user"] == "<root_account>"
            decoy = user in self.args.decoy_user
            label = "root" if root else user
            if not root:
                self.have("iam_users", [user])
            if row.get("mfa_active") == "false" and (root or row.get("password_enabled") == "true"):
                self.finding("credentials", "critical" if root else "high", label,
                             f"{'Root' if root else user} can sign in with a password alone", "MFA is off",
                             "Turn on MFA, ideally a passkey or hardware key.")
            used = parse_time(row.get("password_last_used"))
            if root and used and used >= self.since:
                self.finding("credentials", "high", label, "The root user signed in", f"last used {iso(used)}",
                             FIX_EVENT, event=True)
            for n in ("1", "2"):
                if row.get(f"access_key_{n}_active") != "true":
                    continue
                last = parse_time(row.get(f"access_key_{n}_last_used_date"))
                born = parse_time(row.get(f"access_key_{n}_last_rotated"))
                if decoy:
                    if last and last >= self.since:
                        self.finding("credentials", "critical", f"{user} key {n}", "A decoy key was used",
                                     f"last used {iso(last)} in {row.get(f'access_key_{n}_last_used_region')} "
                                     f"for {row.get(f'access_key_{n}_last_used_service')}",
                                     "Treat this as an intruder: follow references/emergency.md now.", event=True)
                    continue
                if root:
                    self.finding("credentials", "critical", f"root key {n}", "The root user has an access key",
                                 "active key", "Delete it and use a role or a limited user.")
                    continue
                self.have("access_keys", [f"{user} key {n} from {born.date() if born else 'unknown date'}"])
                stale = (last or born) and (now - (last or born)).days > 90
                if stale:
                    self.finding("credentials", "medium", f"{user} key {n}", "An active key looks abandoned",
                                 "unused for over 90 days", "Deactivate it, wait a week, then delete it.")
                elif born and (now - born).days > 180:
                    self.finding("credentials", "low", f"{user} key {n}", "An access key is over 180 days old",
                                 f"created {born.date()}", "Rotate it, or move this job to a role.")

    def admins(self):
        found = self.aws("iam", "list-entities-for-policy", "--policy-arn",
                         "arn:aws:iam::aws:policy/AdministratorAccess")
        self.have("admins", [f"user {u['UserName']}" for u in found.get("PolicyUsers", [])]
                  + [f"role {r['RoleName']}" for r in found.get("PolicyRoles", [])]
                  + [f"group {g['GroupName']}" for g in found.get("PolicyGroups", [])])

    def roles(self):
        for role in self.aws("iam", "list-roles")["Roles"]:
            if role["Path"].startswith("/aws-service-role/"):
                continue
            name, doc = role["RoleName"], role.get("AssumeRolePolicyDocument") or {}
            if isinstance(doc, str):
                doc = json.loads(unquote(doc))
            self.have("roles", [name])
            for st in listify(doc.get("Statement")):
                if st.get("Effect") != "Allow":
                    continue
                who, cond = st.get("Principal", {}), json.dumps(st.get("Condition") or {})
                aws_who = listify(who if isinstance(who, str) else who.get("AWS"))
                if "*" in aws_who and cond == "{}":
                    self.finding("roles", "critical", name, "Any AWS account can use this role",
                                 "trust policy allows every account", "Limit the trust policy to your own account.")
                for arn in aws_who:
                    other = re.search(r"\d{12}", arn)
                    if other and other.group(0) != self.account:
                        self.have("outside_accounts", [f"{name} trusts account {other.group(0)}"])
                fed = " ".join(listify(who.get("Federated"))) if isinstance(who, dict) else ""
                if "token.actions.githubusercontent.com" in fed:
                    subs = re.findall(r'githubusercontent\.com:sub":\s*(\[[^\]]*\]|"[^"]*")', cond)
                    if not subs or re.search(r'"(repo:)?\*', " ".join(subs)):
                        self.finding("roles", "critical", name, "GitHub repos outside yours can use this role",
                                     "the repository condition is missing or a wildcard",
                                     "Set the sub condition to your exact repository and branch.")

    def password_policy(self):
        if self.maybe("iam", "get-account-password-policy") is None:
            self.finding("password_policy", "low", "account", "Password rules are at AWS defaults",
                         "custom policy absent", "Set a 14 character minimum, or move people to IAM Identity Center.")

    # logging and activity ----------------------------------------------------
    def trails(self):
        live = []
        for trail in self.aws("cloudtrail", "describe-trails")["trailList"]:
            status = self.aws("cloudtrail", "get-trail-status", "--name", trail["TrailARN"], region=trail["HomeRegion"])
            if status.get("IsLogging"):
                live.append(trail)
                self.have("trails", [trail["Name"]])
                if status.get("LatestDeliveryError"):
                    self.finding("trails", "high", trail["Name"], "Audit logs are failing to save",
                                 status["LatestDeliveryError"], "Check the log bucket and its policy.")
            else:
                self.finding("trails", "critical", trail["Name"], "An audit trail is switched off", "IsLogging is false",
                             "Turn logging back on, then find out who stopped it.")
        if not any(t.get("IsMultiRegionTrail") for t in live):
            self.finding("trails", "medium", "account", "Audit history is kept for 90 days only",
                         "a multi region trail that is logging is missing",
                         "Create one multi region trail to a locked bucket. The first copy of management events is free.")

    def activity(self, region):
        since = max(self.since, self.started - timedelta(days=89))
        data = self.aws("cloudtrail", "lookup-events", "--lookup-attributes",
                        "AttributeKey=ReadOnly,AttributeValue=false", "--start-time", iso(since),
                        "--end-time", iso(self.started), "--max-items", self.args.max_events, region=region)
        groups, failed, denied = defaultdict(list), defaultdict(list), defaultdict(int)
        people = 0
        for item in data.get("Events", []):
            ev = json.loads(item.get("CloudTrailEvent") or "{}")
            who = ev.get("userIdentity") or {}
            if who.get("type") == "AWSService":
                continue
            name, ip = ev.get("eventName", ""), ev.get("sourceIPAddress", "")
            person, day = actor(who), ev.get("eventTime", "")[:10]
            human = not ip.endswith(".amazonaws.com")
            people += human
            if name == "ConsoleLogin":
                if (ev.get("responseElements") or {}).get("ConsoleLogin") == "Failure":
                    failed[person].append((ev["eventTime"], ip))
                    continue
                self.have("signin_networks", [network(ip)])
                if who.get("type") in ("IAMUser", "Root") and (ev.get("additionalEventData") or {}).get("MFAUsed") == "No":
                    self.finding("activity", "high", f"{person} {ev.get('eventID')}", f"{person} signed in with a password alone",
                                 f"{ev['eventTime']} from {ip}", FIX_EVENT, event=True)
            error = ev.get("errorCode", "")
            if "AccessDenied" in error or "Unauthorized" in error:
                denied[person] += 1
            if error:
                continue
            if who.get("type") == "Root" and human and name != "ConsoleLogin":
                groups[("root:" + name, "root", True, day)].append(ev)
            elif name in EVENTS:
                groups[(name, person, human, day)].append(ev)
        for (name, person, human, day), evs in groups.items():
            sev, title = ("high", f"The root user ran {name[5:]}") if name.startswith("root:") else EVENTS[name]
            if not human and sev != "critical":
                sev = "info"  # made by CloudFormation, Amplify and friends as part of a deployment
            times = sorted(e["eventTime"] for e in evs)
            ips = sorted({e.get("sourceIPAddress", "") for e in evs})[:4]
            self.finding("activity", sev, f"{region} {name} {person} {day}", title,
                         f"{len(evs)} time(s) by {person}, {times[0]} to {times[-1]}, from {', '.join(ips)}, region {region}",
                         FIX_EVENT, signal=times[-1], event=True)
        for person, tries in failed.items():
            if len(tries) >= 5:
                self.finding("activity", "high" if len(tries) >= 20 else "medium", f"{region} failed {person} {tries[0][0][:10]}",
                             "A burst of failed sign ins", f"{len(tries)} failures for {person}, from {len({t[1] for t in tries})} address(es)",
                             "Check the account has MFA and that its password is unique.", signal="burst", event=True)
        for person, count in denied.items():
            if count >= 10:
                self.finding("activity", "medium", f"{region} denied {person} {iso(self.started)[:10]}",
                             "Many refused requests from one identity", f"{count} refusals for {person} in {region}",
                             "Often a broken app. Also what a stolen key looks like while someone explores.", signal="burst", event=True)
        if people and region not in self.home_regions:
            self.have("active_extra_regions", [region])
        if data.get("NextToken"):
            raise CliError(f"over {self.args.max_events} events, so only the newest were read. Raise --max-events")

    def guardduty(self, region):
        ids = self.aws("guardduty", "list-detectors", region=region).get("DetectorIds", [])
        if not ids:
            if region == self.home_regions[0]:
                self.finding("guardduty", "low", region, "GuardDuty threat detection is off", "detector absent",
                             "Consider turning it on. It is paid after a 30 day trial, so check the price first.")
            return
        self.have("detectors", [region])
        found = self.aws("guardduty", "list-findings", "--detector-id", ids[0], "--finding-criteria",
                         json.dumps({"Criterion": {"service.archived": {"Eq": ["false"]}}}), "--max-items", 50, region=region)
        if found.get("FindingIds"):
            for f in self.aws("guardduty", "get-findings", "--detector-id", ids[0], "--finding-ids", *found["FindingIds"][:50],
                              region=region)["Findings"]:
                score = f.get("Severity", 0)
                self.finding("guardduty", "critical" if score >= 7 else "high" if score >= 4 else "medium", f["Id"],
                             f"GuardDuty: {f.get('Title', f.get('Type'))}", f"{f.get('Type')} in {region}",
                             "Open it in GuardDuty and follow references/emergency.md.", event=True)

    def analyzer(self, region):
        for a in self.aws("accessanalyzer", "list-analyzers", region=region).get("analyzers", []):
            if a.get("type") not in ("ACCOUNT", "ORGANIZATION"):
                continue
            got = self.aws("accessanalyzer", "list-findings", "--analyzer-arn", a["arn"], "--filter",
                           json.dumps({"status": {"eq": ["ACTIVE"]}}), region=region)
            for f in got.get("findings", []):
                self.finding("analyzer", "high" if f.get("isPublic") else "medium", f.get("resource", f["id"]),
                             "A resource is shared outside this account", f"{f.get('resourceType')}, public: {bool(f.get('isPublic'))}",
                             "Archive it in Access Analyzer if you meant to share it, otherwise remove the access.")

    # storage and network ------------------------------------------------------
    def bucket_guard(self):
        block = (self.maybe("s3control", "get-public-access-block", "--account-id", self.account)
                 or {}).get("PublicAccessBlockConfiguration") or {}
        self.guarded = bool(block) and all(block.values())
        if not self.guarded:
            self.finding("buckets", "low", "account", "The account wide public storage guard is off", "Block Public Access is partial or off",
                         "Turn on Block Public Access for the account, after checking any bucket that serves a website directly.")

    def buckets(self):
        names = [b["Name"] for b in self.aws("s3api", "list-buckets").get("Buckets") or []]
        self.have("buckets", names)
        self.parallel([(f"bucket {n}", self.bucket, n, self.guarded) for n in names])

    def bucket(self, name, guarded):
        cfg = (self.maybe("s3api", "get-public-access-block", "--bucket", name) or {}).get("PublicAccessBlockConfiguration") or {}
        status = (self.maybe("s3api", "get-bucket-policy-status", "--bucket", name) or {}).get("PolicyStatus") or {}
        acl = self.aws("s3api", "get-bucket-acl", "--bucket", name).get("Grants", [])
        groups = [g for g in acl if (g.get("Grantee") or {}).get("URI", "").endswith(("AllUsers", "AuthenticatedUsers"))]
        if status.get("IsPublic") and not (guarded or cfg.get("RestrictPublicBuckets")):
            self.finding("buckets", "high", name, "A bucket is open to the internet", "public bucket policy",
                         "Serve it through CloudFront, then block public access. Accept this if it is a public website.")
        if groups and not (guarded or cfg.get("IgnorePublicAcls")):
            rights = sorted({g["Permission"] for g in groups})
            self.finding("buckets", "critical" if {"WRITE", "FULL_CONTROL", "WRITE_ACP"} & set(rights) else "high", name,
                         "A bucket is shared with everyone", "ACL grants " + ", ".join(rights), "Remove the public ACL grants.")
        if self.mode == "deep" and self.aws("s3api", "get-bucket-versioning", "--bucket", name).get("Status") != "Enabled":
            self.finding("buckets", "info", name, "Deleted files are gone for good", "versioning is off",
                         "Turn on versioning if this bucket holds data you need.", deep=True)

    def network(self, region):
        used = {g["GroupId"] for n in self.aws("ec2", "describe-network-interfaces", region=region)["NetworkInterfaces"]
                for g in n.get("Groups", [])}
        for sg in self.aws("ec2", "describe-security-groups", region=region)["SecurityGroups"]:
            for rule in sg.get("IpPermissions", []):
                opened = [r["CidrIp"] for r in rule.get("IpRanges", []) if r.get("CidrIp") == "0.0.0.0/0"] + \
                         [r["CidrIpv6"] for r in rule.get("Ipv6Ranges", []) if r.get("CidrIpv6") == "::/0"]
                if not opened:
                    continue
                if rule.get("IpProtocol") == "-1":
                    what = "every port"
                else:
                    lo, hi = rule.get("FromPort", -1), rule.get("ToPort", -1)
                    if rule.get("IpProtocol") not in ("tcp", "udp"):
                        continue
                    hit = [f"{label} ({p})" for p, label in RISKY_PORTS.items() if lo <= p <= hi]
                    if not hit:
                        continue
                    what = "every port" if hi - lo > 60000 else ", ".join(hit)
                live = sg["GroupId"] in used
                self.finding("network", "high" if live else "low", f"{region} {sg['GroupId']}",
                             f"The internet can reach {what}", f"group {sg.get('GroupName')}, " + ("in use" if live else "unused"),
                             "Limit it to your own address, or use Session Manager and close it." if live else "Delete this unused group.")

    def servers(self, region):
        for res in self.aws("ec2", "describe-instances", region=region)["Reservations"]:
            for i in res["Instances"]:
                if i["State"]["Name"] == "terminated":
                    continue
                self.have("servers", [f"{region} {i['InstanceId']}"])
                if i.get("PublicIpAddress") and (i.get("MetadataOptions") or {}).get("HttpTokens") == "optional":
                    self.finding("servers", "medium", f"{region} {i['InstanceId']}", "A public server allows the older metadata service",
                                 "IMDSv1 is allowed", "Require IMDSv2. The old version is a common way to steal server keys.")

    def snapshots(self, region):
        for s in self.aws("ec2", "describe-snapshots", "--owner-ids", "self", "--restorable-by-user-ids", "all", region=region)["Snapshots"]:
            if s.get("OwnerId") != self.account:
                continue
            self.finding("snapshots", "critical", f"{region} {s['SnapshotId']}", "A disk snapshot is public", "anyone can copy it",
                         "Make it private, then rotate every secret that was on that disk.")
        for i in self.aws("ec2", "describe-images", "--owners", "self", region=region)["Images"]:
            if i.get("Public") and i.get("OwnerId") == self.account:
                self.finding("snapshots", "high", f"{region} {i['ImageId']}", "A machine image is public", "anyone can launch it",
                             "Make it private, then rotate every secret inside it.")

    def databases(self, region):
        for d in self.aws("rds", "describe-db-instances", region=region)["DBInstances"]:
            name = f"{region} {d['DBInstanceIdentifier']}"
            self.have("databases", [name])
            if d.get("PubliclyAccessible"):
                self.finding("databases", "high", name, "A database has a public address", d.get("Engine", ""),
                             "Turn off public access and connect from inside the VPC.")
            if not d.get("StorageEncrypted"):
                self.finding("databases", "medium", name, "A database is stored unencrypted", "encryption is off",
                             "Restore an encrypted copy of a snapshot, then switch over.")
            if d.get("BackupRetentionPeriod", 0) == 0:
                self.finding("databases", "medium", name, "A database has no automatic backups", "retention is 0 days",
                             "Set at least 7 days.")
        if self.mode == "deep":
            for s in self.aws("rds", "describe-db-snapshots", "--snapshot-type", "manual", region=region)["DBSnapshots"]:
                attrs = self.aws("rds", "describe-db-snapshot-attributes", "--db-snapshot-identifier", s["DBSnapshotIdentifier"],
                                 region=region)["DBSnapshotAttributesResult"]["DBSnapshotAttributes"]
                if any("all" in a.get("AttributeValues", []) for a in attrs):
                    self.finding("databases", "critical", f"{region} {s['DBSnapshotIdentifier']}", "A database snapshot is public",
                                 "anyone can restore it", "Make it private and treat its data as leaked.", deep=True)

    # apps ---------------------------------------------------------------------
    def functions(self, region):
        funcs = self.aws("lambda", "list-functions", region=region)["Functions"]
        self.have("functions", [f"{region} {f['FunctionName']}" for f in funcs])
        for f in funcs:
            self.env_leaks("functions", f"{region} {f['FunctionName']}", (f.get("Environment") or {}).get("Variables") or {})
            if OLD_RUNTIMES.match(f.get("Runtime", "")):
                self.finding("functions", "medium", f"{region} {f['FunctionName']}", "A function runs on a retired runtime",
                             f["Runtime"], "Move it to a supported runtime.")
        self.parallel([(f"function {region} {f['FunctionName']}", self.function, region, f["FunctionName"]) for f in funcs])

    def function(self, region, name):
        for u in self.aws("lambda", "list-function-url-configs", "--function-name", name, region=region)["FunctionUrlConfigs"]:
            if u.get("AuthType") == "NONE":
                self.have("public_urls", [u["FunctionUrl"]])
                self.finding("functions", "medium", f"{region} {name} url", "A function answers anyone with its address",
                             "function URL has AuthType NONE", "Confirm the code checks sign in itself, then accept this. Otherwise use AWS_IAM.")
        policy = self.maybe("lambda", "get-policy", "--function-name", name, region=region)
        for st in listify(json.loads(policy["Policy"]).get("Statement")) if policy else []:
            cond = st.get("Condition") or {}
            if st.get("Effect") == "Allow" and st.get("Principal") in ("*", {"AWS": "*"}) and "lambda:FunctionUrlAuthType" not in json.dumps(cond):
                if not cond:
                    self.finding("functions", "high", f"{region} {name} policy", "Any AWS account can run this function",
                                 "resource policy allows everyone", "Limit the policy to the service or account that calls it.")

    def env_leaks(self, check, resource, env):
        for key, value in env.items():
            hits = find_secrets(f"{key}={value}")
            if hits:
                self.finding(check, "medium", f"{resource} {key}", "A secret sits in plain settings",
                             f"{hits[0][0]} in {key}, {mask(hits[0][2])}", "Move it to Secrets Manager or SSM Parameter Store, then rotate it.",
                             signal=key)

    def apis(self, region):
        for api in self.aws("apigatewayv2", "get-apis", region=region)["Items"]:
            routes = self.aws("apigatewayv2", "get-routes", "--api-id", api["ApiId"], region=region)["Items"]
            self.open_routes(region, api["ApiId"], api["Name"],
                             [r["RouteKey"] for r in routes if r.get("AuthorizationType", "NONE") == "NONE" and not r.get("ApiKeyRequired")])
        for api in self.aws("apigateway", "get-rest-apis", region=region).get("items") or []:
            rows = self.aws("apigateway", "get-resources", "--rest-api-id", api["id"], "--embed", "methods", region=region)["items"]
            self.open_routes(region, api["id"], api["name"], [
                f"{verb} {r.get('path')}" for r in rows for verb, m in (r.get("resourceMethods") or {}).items()
                if verb != "OPTIONS" and m.get("authorizationType", "NONE") == "NONE" and not m.get("apiKeyRequired")])

    def open_routes(self, region, api_id, name, routes):
        self.have("apis", [f"{region} {name} {api_id}"])
        routes = sorted(r for r in routes if not r.startswith("OPTIONS "))
        self.have("open_routes", [f"{name} {api_id}: {r}" for r in routes])
        if routes:
            self.finding("apis", "medium", f"{region} {api_id}", f"Routes on {name} skip the gateway's sign in check",
                         f"{len(routes)} routes: " + ", ".join(routes[:12]) + (" and more" if len(routes) > 12 else ""),
                         "Probe each private route signed out. If the code refuses strangers itself, accept this.")

    def amplify(self, region):
        for app in self.aws("amplify", "list-apps", region=region).get("apps", []):
            self.have("amplify_apps", [f"{region} {app['name']} {app['appId']}"])
            self.have("hosts", [app.get("defaultDomain")])
            self.env_leaks("amplify", f"{region} {app['name']}", app.get("environmentVariables") or {})
            for b in self.aws("amplify", "list-branches", "--app-id", app["appId"], region=region).get("branches", []):
                self.have("hosts", [f"{b['branchName'].replace('/', '-')}.{app['defaultDomain']}"])
                self.env_leaks("amplify", f"{region} {app['name']} {b['branchName']}", b.get("environmentVariables") or {})

    def dns(self):
        for zone in self.aws("route53", "list-hosted-zones")["HostedZones"]:
            if (zone.get("Config") or {}).get("PrivateZone"):
                continue
            for r in self.aws("route53", "list-resource-record-sets", "--hosted-zone-id", zone["Id"])["ResourceRecordSets"]:
                if r["Type"] == "SOA":
                    continue
                name = r["Name"].rstrip(".").replace("\\052", "*")
                values = [v["Value"] for v in r.get("ResourceRecords", [])] or [(r.get("AliasTarget") or {}).get("DNSName", "")]
                self.have("dns_records", [f"{name} {r['Type']} {' | '.join(sorted(values))[:300]}"])
                if r["Type"] in ("A", "AAAA", "CNAME") and not name.startswith(("_", "*")):
                    self.have("hosts", [name])

    # deep only ----------------------------------------------------------------
    def distributions(self):
        for d in (self.aws("cloudfront", "list-distributions").get("DistributionList") or {}).get("Items") or []:
            self.have("distributions", [d["Id"]])
            if d["DefaultCacheBehavior"].get("ViewerProtocolPolicy") == "allow-all":
                self.finding("distributions", "medium", d["Id"], "A site still answers over plain HTTP", d["DomainName"],
                             "Set the viewer policy to redirect to HTTPS.")

    def cognito(self, region):
        for p in self.aws("cognito-idp", "list-user-pools", "--max-results", 60, region=region)["UserPools"]:
            pool = self.aws("cognito-idp", "describe-user-pool", "--user-pool-id", p["Id"], region=region)["UserPool"]
            self.have("user_pools", [f"{region} {p['Name']}"])
            if pool.get("MfaConfiguration", "OFF") == "OFF":
                self.finding("cognito", "low", p["Id"], f"Sign in pool {p['Name']} has MFA off", "MfaConfiguration OFF", "Allow or require MFA.")
        for p in self.aws("cognito-identity", "list-identity-pools", "--max-results", 60, region=region)["IdentityPools"]:
            if self.aws("cognito-identity", "describe-identity-pool", "--identity-pool-id", p["IdentityPoolId"],
                        region=region).get("AllowUnauthenticatedIdentities"):
                self.finding("cognito", "high", p["IdentityPoolId"], "Signed out visitors receive AWS credentials", p["IdentityPoolName"],
                             "Turn off guest access, or limit the guest role to the bare minimum.")

    def tables(self, region):
        for t in self.aws("dynamodb", "list-tables", region=region)["TableNames"]:
            self.have("tables", [f"{region} {t}"])
            got = self.aws("dynamodb", "describe-continuous-backups", "--table-name", t, region=region)["ContinuousBackupsDescription"]
            if (got.get("PointInTimeRecoveryDescription") or {}).get("PointInTimeRecoveryStatus") != "ENABLED":
                self.finding("tables", "low", f"{region} {t}", "A table lacks point in time recovery", "recovery is off",
                             "Turn it on for tables with real data. It adds a small storage charge.")

    def queues(self, region):
        for url in self.aws("sqs", "list-queues", region=region).get("QueueUrls") or []:
            self.open_policy(region, url.split("/")[-1], (self.aws("sqs", "get-queue-attributes", "--queue-url", url, "--attribute-names",
                                                                   "Policy", region=region).get("Attributes") or {}).get("Policy"))
        for t in self.aws("sns", "list-topics", region=region)["Topics"]:
            self.open_policy(region, t["TopicArn"].split(":")[-1],
                             self.aws("sns", "get-topic-attributes", "--topic-arn", t["TopicArn"], region=region)["Attributes"].get("Policy"))

    def open_policy(self, region, name, policy):
        for st in listify(json.loads(policy).get("Statement")) if policy else []:
            if st.get("Effect") == "Allow" and st.get("Principal") in ("*", {"AWS": "*"}) and not st.get("Condition"):
                self.finding("queues", "high", f"{region} {name}", "A queue or topic is open to every AWS account",
                             "policy allows everyone", "Limit its policy to your account or add a source condition.")

    def secrets(self, region):
        for s in self.aws("secretsmanager", "list-secrets", region=region)["SecretList"]:
            changed = parse_time(s.get("LastChangedDate")) or parse_time(s.get("CreatedDate"))
            if changed and (utcnow() - changed).days > 365:
                self.finding("secrets", "low", f"{region} {s['Name']}", "A secret is over a year old", f"changed {changed.date()}", "Rotate it.")

    def spend(self):
        end = self.started.date()
        data = self.aws("ce", "get-cost-and-usage", "--time-period", f"Start={end - timedelta(days=15)},End={end}",
                        "--granularity", "DAILY", "--metrics", "UnblendedCost", region="us-east-1")
        days = [float(d["Total"]["UnblendedCost"]["Amount"]) for d in data["ResultsByTime"]]
        if len(days) < 5:
            return
        # The newest day is often incomplete, so judge the higher of the last two.
        latest, usual = max(days[-2:]), sorted(days[:-2])[len(days[:-2]) // 2]
        self.notes.append(f"AWS spend: latest day ${latest:.2f}, typical day ${usual:.2f}.")
        if latest > max(usual * 2.5, usual + 2):
            self.finding("spend", "high" if latest > usual * 6 and latest > 20 else "medium", f"spend {end}", "AWS spending jumped",
                         f"${latest:.2f} in a day against a typical ${usual:.2f}", "Open Cost Explorer grouped by service and region.", event=True)

    def run(self):
        if self.check("identity", self.identity) is None and not self.account:
            return
        self.check("regions", self.find_regions)
        scope = self.regions if self.mode == "deep" else self.home_regions
        jobs = [("credentials", self.credentials), ("admins", self.admins), ("roles", self.roles), ("trails", self.trails),
                ("dns", self.dns)]
        if not self.args.no_cost:
            jobs.append(("spend", self.spend))
        jobs += [(f"activity {r}", self.activity, r) for r in self.regions]
        regional = [self.network, self.servers, self.snapshots, self.databases, self.apis, self.amplify, self.guardduty, self.analyzer]
        if self.mode == "deep":
            jobs += [("password_policy", self.password_policy), ("distributions", self.distributions)]
            regional += [self.cognito, self.tables, self.queues, self.secrets]
        jobs += [(f"{f.__name__} {r}", f, r) for f in regional for r in scope]
        self.parallel(jobs)
        # These start their own workers, so they run after the main pool.
        self.check("bucket_guard", self.bucket_guard)
        self.check("buckets", self.buckets)
        for r in scope:
            self.check(f"functions {r}", self.functions, r)


def listify(value):
    return value if isinstance(value, list) else [] if value is None else [value]


def actor(who):
    """A stable name for whoever acted. Role sessions often carry random suffixes."""
    role = ((who.get("sessionContext") or {}).get("sessionIssuer") or {}).get("userName")
    if who.get("type") == "AssumedRole" and role:
        session = who.get("arn", "").split("/")[-1]
        return f"{role}/{session}" if role.startswith("AWSReservedSSO_") else role
    return who.get("userName") or who.get("principalId") or who.get("type") or "someone"


def network(ip):
    if ":" in ip:
        return ":".join(ip.split(":")[:3]) + "::/48"
    parts = ip.split(".")
    return ".".join(parts[:2]) + ".0.0/16" if len(parts) == 4 and parts[0].isdigit() else ip


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--profile", default="default")
    parser.add_argument("--regions", nargs="+", default=["us-east-1"], help="regions you really use, main one first")
    parser.add_argument("--decoy-user", action="append", default=[], help="IAM user whose key is bait")
    parser.add_argument("--max-events", type=int, default=3000, help="newest write events to read per region")
    parser.add_argument("--no-cost", action="store_true", help="skip Cost Explorer, which AWS bills at $0.01 per request")
    args = parser.parse_args()
    if not resolve("aws"):
        sys.exit("The AWS CLI is missing. See references/setup.md.")
    audit = Aws(args)
    audit.run()
    audit.save(args.out)


if __name__ == "__main__":
    main()
