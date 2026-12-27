# Sir Leaks-a-Lot

A Claude skill that audits your whole setup, remembers what normal looks like, and sounds the alarm when something is off.

He checks AWS, Azure, GitHub, websites, domains, MCP servers and connected apps for open access, suspicious activity, signs of compromise, leaked keys and weak accounts. He only looks and reports: every fix is yours to make.

## Install

```
npx skills@latest add omrajguru/skills --skill sir-leaks-a-lot
```

**By hand in Claude Code:** put this folder at `~/.claude/skills/sir-leaks-a-lot`.

**Claude app:** upload the packaged `.skill` file, or a zip of this folder without any `.git` folder inside, where you manage skills.

Then say "set up Sir Leaks-a-Lot". [docs/logins.md](docs/logins.md) covers the read only logins, and [docs/decoys.md](docs/decoys.md) the optional bait keys.

## Use

- "Run Sir Leaks-a-Lot" for the everyday check
- "Run Sir Leaks-a-Lot deep" for the weekly one
- "That was me" to accept a finding until it changes

By hand:

```
python3 scripts/sir_leaks.py init
python3 scripts/sir_leaks.py plan --mode quick
python3 scripts/sir_leaks.py report ~/.sir-leaks-a-lot/runs/RUN/*.json
python3 scripts/sir_leaks.py status
```

## Safety

- The AWS collector can make only the calls on its built in list, all of them reads. The Azure and GitHub ones send GET requests, plus a single Azure cost query.
- Secret shaped text is masked before anything is written to disk, and before the AI sees a script's results.
- Checks for connected apps are off until you add them to the config. They read names, settings and counts, and leave secret values, source code, build output and email alone.
- A check that fails is reported as a gap. "All clear" requires every configured system to have been checked.
- The website checks look up your domains and hosts through public services: Google DNS (or Cloudflare DNS when Google is unavailable), rdap.org for expiry dates and, in deep mode, crt.sh for issued certificates. Those services see the names you check.
- Your config, memory and reports live in `~/.sir-leaks-a-lot`, outside this repo. They describe your infrastructure, so keep them private.

A clean run lowers your risk. A careful attacker can still stay hidden, so treat it as a smoke alarm rather than a guarantee.

## Test

```
python3 -m unittest discover tests
```

The tests run offline and use only the standard library.
