# First run

Do this together with the user. Creating logins and roles changes their accounts, so they approve each step or do it themselves.

## 1. Tools

Python 3.9+, then the AWS CLI, Azure CLI and GitHub CLI for whichever services they use. Keep a copy of this folder on the computer that will run the checks.

## 2. Read only login for AWS

Best choice: a role that an existing sign in can take on. It has only viewing rights, and it adds no new long lived keys.

1. Create a role named `sir-leaks-a-lot` that trusts the user's own account, with MFA required.
2. Attach AWS's managed policies `SecurityAudit` and `ViewOnlyAccess`.
3. Add `assets/aws-extra-policy.json` as an inline policy. It covers the few reads those two may leave out.
4. Add a profile to `~/.aws/config`:

```ini
[profile sir-leaks]
role_arn = arn:aws:iam::ACCOUNT_ID:role/sir-leaks-a-lot
source_profile = default
region = us-east-1
```

If the source sign in uses MFA codes, add `mfa_serial`. For unattended runs, an IAM Identity Center profile with a read only permission set works better, and it needs a fresh sign in whenever its session ends.

Check it with `aws sts get-caller-identity --profile sir-leaks`.

**Cost:** the spending check makes one Cost Explorer request per run, which AWS bills at $0.01. Set `cost_check` to `false` to skip it. Everything else uses free calls.

## 3. Read only login for Azure

1. Give the login the `Reader` role on each subscription, plus `Security Reader` for Defender alerts.
2. For Entra checks, give it the `Global Reader` directory role.
3. Sign in with `az login`.

Entra sign in logs need a paid Entra ID P1 licence. Otherwise the check is reported as skipped, and the user can add `azure:SUBSCRIPTION_ID, entra_signins` to `known_gaps`.

An owner account works as well, though a dedicated reader is safer: if Sir Leaks's computer is compromised, a reader login can only look.

## 4. GitHub

`gh auth login`, then `gh auth refresh -s read:org,read:public_key`. Some lists, such as webhooks and collaborators, need admin rights on the repo. Turn on Dependabot alerts, and secret scanning where the plan includes it.

## 5. Config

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
| `apps` | Connected apps to check, empty at first. Add the ones the user has: `vercel`, `cloudflare`, `clerk`, `workos`, `supabase`, `resend`, `blacksmith`, `gmail`, `agents` |
| `known_gaps` | Checks that can stay skipped, as `target, check` |

Help by proposing entries from connectors: Vercel domains, Clerk production hosts, the GitHub repo list. The AWS inventory lists `hosts` after the first run. The user confirms the list, because Sir Leaks only probes what they own.

## 6. First look

Run in deep mode. Whatever exists at that moment becomes "normal", so go through the inventory once with the user: admins, access keys, outside accounts, deploy keys, OAuth grants and public repos. Anything they fail to recognise is a finding, even on day one.
