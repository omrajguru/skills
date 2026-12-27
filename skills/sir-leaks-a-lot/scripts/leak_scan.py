#!/usr/bin/env python3
"""Find leaked keys in Git repos (files and history) and in the code a website sends to browsers."""
import os
import re
import subprocess
import sys
from urllib.parse import urljoin, urlparse

from common import CliError, Collector, base_parser, find_secrets, fingerprint, iso, mask, resolve, since_arg
from web_probe import fetch

SKIP = re.compile(r"(^|/)(node_modules|vendor|\.venv|dist-info)/|\.(png|jpe?g|gif|webp|ico|woff2?|ttf|otf|mp4|mov|zip|gz|pdf|wasm)$")
TESTY = re.compile(r"(?i)(^|/)(tests?|__tests__|fixtures?|examples?|mocks?|docs)/|\.(test|spec)\.")


class Leaks(Collector):
    def add(self, where, place, hit, extra="", event=False):
        name, sev, secret, _ = hit
        if TESTY.search(place) and sev != "info":
            sev = "medium" if sev in ("critical", "high") else "low"
        self.finding("leaks", sev, f"{where} {name} {fingerprint(secret)}", f"{name} leaked in {where}", f"{place}: {mask(secret)}{extra}",
                     "Revoke the key first. Then remove it, and clean the history if the repo is or ever was public.", signal=fingerprint(secret), event=event)

    def git(self, repo, *args):
        # Hooks, pagers and outside diff tools stay off, because a scanned repo is untrusted.
        argv = [*resolve("git"), "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-C", repo, *args]
        return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

    def history(self, repo, label):
        args = ["log", "--all", "--no-textconv", "--no-ext-diff", "--no-color", "-p", "-U0", "--format=commit %H"]
        if self.mode == "quick":
            args.append(f"--since={iso(self.since)}")
        proc, seen = self.git(repo, *args), set()
        commit = path = ""
        for line in proc.stdout:
            if line.startswith("commit "):
                commit = line[7:17]
            elif line.startswith("+++ "):
                path = line[6:].strip()
            elif line.startswith("+") and len(line) < 200_000 and not SKIP.search(path):
                for hit in find_secrets(line[1:]):
                    if hit[2] not in seen:
                        seen.add(hit[2])
                        self.add(label, path, hit, f", commit {commit}", event=True)  # Git remembers, so it stays listed until handled
        error = proc.communicate()[1]
        if proc.returncode:
            raise CliError(error.strip()[:200])

    def shallow(self, repo, label):
        if self.git(repo, "rev-parse", "--is-shallow-repository").communicate()[0].strip() == "true":
            raise CliError(f"{label} is a partial clone, so older history is missing. Run git fetch --unshallow")

    def tracked_env(self, repo, label):
        files = self.git(repo, "ls-files", "-z").communicate()[0].split("\0")
        for f in files:
            if re.search(r"(^|/)(\.env(\.(local|production|development))?|credentials|id_rsa|id_ed25519|.*\.(pem|p12|pfx|keystore))$", f) and not TESTY.search(f):
                self.finding("leaks", "medium", f"{label} {f}", "A file that usually holds secrets is in Git", f, "Check it, rotate what it holds, then ignore it.")

    def site(self, url):
        page = fetch(url, limit=5_000_000)
        base, texts = page.url, {url: page.text}
        host = urlparse(base).hostname
        links = re.findall(r"""(?:src|href)=["']?([^"'\s>]+\.m?js[^"'\s>]*)""", page.text) + re.findall(r"""["'](/[\w./\-]+\.js)["']""", page.text)
        for link in list(dict.fromkeys(urljoin(base, x) for x in links))[:60]:
            if urlparse(link).hostname != host:
                continue
            script = fetch(link, limit=10_000_000)
            if script.status == 200:
                texts[link] = script.text
                m = re.search(r"//# sourceMappingURL=(\S+)\s*$", script.text[-500:])
                if m and not m.group(1).startswith("data:"):
                    src = urljoin(link, m.group(1))
                    if urlparse(src).hostname == host:
                        got = fetch(src, limit=20_000_000)
                        if got.status == 200 and '"mappings"' in got.text:
                            texts[src] = got.text
                            self.finding("source_maps", "low", f"{host} source maps", "The site publishes its original source code",
                                         urlparse(src).path, "Turn off public source maps, unless the project is open source.", signal="maps")
        for place, text in texts.items():
            for hit in find_secrets(text):
                self.add(host, urlparse(place).path or "/", hit)


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--repo", action="append", default=[], help="path to a local clone")
    parser.add_argument("--url", action="append", default=[], help="page on a site you own")
    parser.add_argument("--name", default="all", help="label for this scan in the report")
    args = parser.parse_args()
    if not args.repo and not args.url:
        sys.exit("Give at least one --repo or --url")
    scan = Leaks("leaks", args.name, since_arg(args), args.mode)
    for repo in args.repo:
        label = os.path.basename(os.path.abspath(repo))
        scan.check(f"history {label}", scan.history, repo, label)
        scan.check(f"files {label}", scan.tracked_env, repo, label)
        if args.mode == "deep":
            scan.check(f"full history {label}", scan.shallow, repo, label)
    scan.parallel([(f"site {u}", scan.site, u) for u in args.url], workers=4)
    scan.save(args.out)


if __name__ == "__main__":
    main()
