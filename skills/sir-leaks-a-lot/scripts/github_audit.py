#!/usr/bin/env python3
"""Read only GitHub audit through the gh CLI. GET requests only."""
import base64
import re
import sys

from common import CliError, Collector, base_parser, iso, parse_time, resolve, run_json, since_arg


class GitHub(Collector):
    def __init__(self, args):
        super().__init__("github", args.owner, since_arg(args), args.mode)
        self.cli, self.owner = resolve("gh"), args.owner

    def get(self, path, pages=True):
        argv = [*self.cli, "api", "--method", "GET", path]
        if pages:
            argv += ["--paginate", "--slurp"]
        data = run_json(argv)
        if not pages:
            return data
        rows = []
        for page in data:
            rows += page if isinstance(page, list) else [page]
        return rows

    def repos(self):
        me = self.get("user", pages=False)["login"]
        self.is_me = me.lower() == self.owner.lower()
        if self.is_me:
            rows = self.get("user/repos?affiliation=owner&per_page=100")
        else:
            rows = self.get(f"orgs/{self.owner}/repos?per_page=100")
        self.all = [r for r in rows if not r.get("archived")]
        self.have("public_repos", [r["full_name"] for r in rows if not r["private"]])
        self.have("repos", [r["full_name"] for r in rows])

    def account(self):
        if self.is_me:
            self.have("ssh_keys", [f"{k['title']} {k['key'][-12:]}" for k in self.get("user/keys")])
            return
        self.have("org_members", [m["login"] for m in self.get(f"orgs/{self.owner}/members?per_page=100")])
        self.have("org_admins", [m["login"] for m in self.get(f"orgs/{self.owner}/members?role=admin&per_page=100")])
        if self.get(f"orgs/{self.owner}", pages=False).get("two_factor_requirement_enabled") is False:
            self.finding("account", "medium", self.owner, "Members can join with a password alone", "2FA requirement is off",
                         "Require two factor sign in for the organization.")

    def org_apps(self):
        for a in self.get(f"orgs/{self.owner}/installations?per_page=100"):
            self.have("github_apps", [i["app_slug"] for i in a.get("installations", [])])

    def access(self, repo):
        name = repo["full_name"]
        self.have("collaborators", [f"{name}: {c['login']} ({c.get('role_name')})"
                                    for c in self.get(f"repos/{name}/collaborators?per_page=100") if c["login"].lower() != self.owner.lower()])
        self.have("deploy_keys", [f"{name}: {k['title']} {'read only' if k['read_only'] else 'can write'}"
                                  for k in self.get(f"repos/{name}/keys?per_page=100")])
        for h in self.get(f"repos/{name}/hooks?per_page=100"):
            cfg = h.get("config") or {}
            self.have("webhooks", [f"{name}: {re.sub(r'[?#].*', '', cfg.get('url', ''))}"])
            if str(cfg.get("insecure_ssl", "0")) == "1":
                self.finding("access", "medium", f"{name} hook {h['id']}", "A webhook skips certificate checks", name, "Turn SSL verification on.")

    def alerts(self, repo):
        name = repo["full_name"]
        for feed, sev in (("secret-scanning", "critical"), ("dependabot", None)):
            try:
                rows = self.get(f"repos/{name}/{feed}/alerts?state=open&per_page=100")
            except CliError as exc:
                # These answer 403 or 404 when the feature is off, which is itself worth a quiet note.
                if exc.denied or exc.missing or "disabled" in str(exc).lower():
                    self.have("alerts_off", [f"{name} {feed}"])
                    continue
                raise
            if sev:
                for a in rows:
                    self.finding("alerts", sev, f"{name} secret {a['number']}", f"GitHub found a leaked secret in {name}",
                                 a.get("secret_type_display_name", a.get("secret_type")), "Revoke it first, then clean the history.")
                continue
            bad = [a for a in rows if a["security_advisory"]["severity"] in ("critical", "high")]
            if bad:
                names = sorted({a["dependency"]["package"]["name"] for a in bad})
                worst = any(a["security_advisory"]["severity"] == "critical" for a in bad)
                self.finding("alerts", "high" if worst else "medium", f"{name} packages", f"Serious package alerts in {name}",
                             f"{len(bad)} alerts: " + ", ".join(names[:8]), "Update these packages.", signal=",".join(names))

    def pipeline(self, repo):
        name = repo["full_name"]
        try:
            commits = self.get(f"repos/{name}/commits?path=.github/workflows&since={iso(self.since)}&per_page=20", pages=False)
        except CliError as exc:
            if "409" in str(exc) or "empty" in str(exc).lower():
                return
            raise
        for c in commits:
            who = (c.get("author") or {}).get("login") or c["commit"]["author"]["name"]
            self.finding("pipeline", "low" if who.lower() == self.owner.lower() else "medium", f"{name} {c['sha'][:10]}",
                         f"Build steps changed in {name}", f"{c['sha'][:10]} by {who}", "Read the diff and confirm it was intended.", event=True)
        try:
            files = self.get(f"repos/{name}/contents/.github/workflows", pages=False)
        except CliError as exc:
            if exc.missing:
                return
            raise
        for f in files if isinstance(files, list) else []:
            if not f["name"].endswith((".yml", ".yaml")):
                continue
            text = base64.b64decode(self.get(f"repos/{name}/contents/{f['path']}", pages=False)["content"]).decode("utf-8", "replace")
            for sev, title, why, fix in workflow_risks(text):
                self.finding("pipeline", sev if not repo["private"] or sev == "low" else "medium", f"{name} {f['name']} {title}", title,
                             f"{name}/{f['path']}: {why}", fix)

    def branches(self, repo):
        name = repo["full_name"]
        info = self.get(f"repos/{name}/branches/{repo['default_branch']}", pages=False)
        if not info.get("protected"):
            self.finding("branches", "low", name, "The main branch accepts force pushes", f"{name} {repo['default_branch']} is unprotected",
                         "Protect it. Private repos need a paid GitHub plan for this.")

    def run(self):
        self.all, self.is_me, self.have_fresh = [], False, []
        self.check("repos", self.repos)
        if not self.all:
            return
        jobs = [("account", self.account)] + ([] if self.is_me else [("org_apps", self.org_apps)])
        for r in self.all:
            pushed = parse_time(r.get("pushed_at"))
            fresh = self.mode == "deep" or (pushed and pushed >= self.since)
            jobs += [(f"access {r['full_name']}", self.access, r), (f"alerts {r['full_name']}", self.alerts, r)]
            if fresh and r.get("size"):
                jobs.append((f"pipeline {r['full_name']}", self.pipeline, r))
                self.have_fresh.append(r["full_name"])
            if self.mode == "deep" and r.get("size"):
                jobs.append((f"branches {r['full_name']}", self.branches, r))
        self.parallel(jobs)
        self.notes.append("Repos to scan for leaked keys this run: " + (", ".join(self.have_fresh) or "none"))



def workflow_risks(text):
    risks = []
    if "pull_request_target" in text and re.search(r"github\.event\.pull_request\.head|github\.head_ref", text):
        risks.append(("high", "A stranger's pull request can run with your secrets", "pull_request_target checks out outside code",
                      "Use pull_request, or stop checking out the pull request's code."))
    if re.search(r"run:[^\n]*(?:\n\s{4,}[^\n]*)*\$\{\{\s*github\.event\.(issue|comment|pull_request)\.(title|body)", text):
        risks.append(("high", "Issue or pull request text can run as commands", "untrusted text goes straight into a script",
                      "Pass it through an environment variable."))
    loose = sorted({m for m in re.findall(r"uses:\s*([\w.\-]+/[\w.\-/]+@[\w.\-/]+)", text)
                    if not m.startswith(("actions/", "github/")) and not re.search(r"@[0-9a-f]{40}$", m)})
    if loose:
        risks.append(("low", "Build steps from other people can change under you", ", ".join(loose[:6]), "Pin each one to a full commit hash."))
    return risks


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--owner", required=True, help="your user name or an organization you run")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9\-]+", args.owner):
        sys.exit("--owner needs a GitHub user or organization name")
    if not resolve("gh"):
        sys.exit("The GitHub CLI is missing. See references/setup.md.")
    audit = GitHub(args)
    audit.run()
    audit.save(args.out)


if __name__ == "__main__":
    main()
