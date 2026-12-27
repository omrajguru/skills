# Read only logins

A guide for you, the account owner. Sir Leaks-a-Lot never creates logins or roles, so do these steps yourself. Skip any service you don't use.

## AWS

Best choice: a role that an existing sign in can take on. It has only viewing rights, and it adds no new long lived keys.

1. Create a role named `sir-leaks-a-lot` that trusts your own account, with MFA required.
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

## Azure

1. Give the login the `Reader` role on each subscription, plus `Security Reader` for Defender alerts.
2. For Entra checks, give it the `Global Reader` directory role.
3. Sign in with `az login`.

An owner account works as well, though a dedicated reader is safer: if Sir Leaks's computer is compromised, a reader login can only look.

## GitHub

`gh auth login`, then `gh auth refresh -s read:org,read:public_key`. Some lists, such as webhooks and collaborators, need admin rights on the repo. Turn on Dependabot alerts, and secret scanning where the plan includes it.
