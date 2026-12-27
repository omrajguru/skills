# First run

Do this together with the user. Anything that changes their accounts, such as creating a login or a role, is theirs to do.

## 1. Tools

Python 3.9+, then the AWS CLI, Azure CLI and GitHub CLI for whichever services they use. Keep a copy of this folder on the computer that will run the checks.

## 2. Read only logins

The user creates these themselves by following `docs/logins.md`, a guide written for people. Point them to it, answer questions, and leave their accounts alone.

When they are done, confirm each login works:

- `aws sts get-caller-identity --profile sir-leaks`
- `az account show`
- `gh auth status`

Entra sign in logs need a paid Entra ID P1 licence. Otherwise the check is reported as skipped, and the user can add `azure:SUBSCRIPTION_ID, entra_signins` to `known_gaps`.

## 3. Config

```
python3 scripts/sir_leaks.py init
```

Fill in `~/.sir-leaks-a-lot/config.json`:

| Key | What goes in |
|---|---|
| `aws` | Profile, the regions really in use with the main one first, decoy users |
| `azure` | Subscription IDs |
| `github` | User name and organizations |
| `web.domains` | Registered domains, for mail, expiry and name server checks |
| `web.hosts` | Every site and API host |
| `web.private_routes` | Addresses that must refuse signed out visitors. The most valuable list here |
| `web.mcp_servers` | Agent servers |
| `leaks.repos`, `leaks.urls` | Local clones, and pages whose public code should be searched |
| `apps` | Connected apps to check, empty at first. Add the ones the user has: `vercel`, `cloudflare`, `clerk`, `workos`, `supabase`, `resend`, `blacksmith`, `agents` |
| `known_gaps` | Checks that can stay skipped, as `target, check` |

Help by proposing entries from connectors: Vercel domains, Clerk production hosts, the GitHub repo list. The AWS inventory lists `hosts` after the first run. The user confirms the list, because Sir Leaks only probes what they own.

## 4. First look

Run in deep mode. Whatever exists at that moment becomes "normal", so go through the inventory once with the user: admins, access keys, outside accounts, deploy keys, OAuth grants and public repos. Anything they fail to recognise is a finding, even on day one.
