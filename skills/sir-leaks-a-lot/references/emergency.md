# Emergency steps

For likely break-ins. These are steps for the account owner to take. Share the ones that fit, say what each could break, and leave the doing to them. Afterwards, rerun the checks to confirm the hole is closed.

## The order that works

1. **Work from a clean device** if the computer itself may be affected.
2. **Save evidence first when it takes a minute:** the report, the relevant log lines, the time window. Speed wins if damage is happening now.
3. **Cut access:** disable rather than delete, because a disabled key can still be studied.
4. **Look for what they left behind** before relaxing: new users, keys, roles, functions, OAuth apps, mail rules.
5. **Rotate** everything the intruder could have read.
6. **Close the hole,** then ask for a deep run.

## AWS

- **Leaked or decoy key used:** deactivate the key. Taking on a role with a stolen key creates sessions that outlive it, so also revoke active sessions on affected roles (IAM, the role, Revoke sessions).
- **Root sign in by somebody else:** change the root password and MFA, delete root keys, check the account's email and phone, and open an AWS Support case.
- **Logging stopped:** turn the trail back on, then read event history in every region around that time.
- **Surprise servers or spending:** check every region. Stop the machines and keep the disks for evidence, then contact AWS Support about the bill.
- **Hiding places:** new IAM users, a second access key on an old user, role trust policies, outside login providers, Lambda functions and layers, EC2 user data, EventBridge schedules.

## Azure

- Disable the account, revoke its sessions, then reset the password and MFA.
- Remove unfamiliar role assignments, app secrets, federated credentials and OAuth grants.
- Rotate storage keys and Key Vault secrets that were read.
- Check guest users, automation accounts, and mail forwarding rules in Microsoft 365.

## GitHub

- Revoke the token, SSH key, deploy key or app. Changing the password alone leaves tokens working.
- Review the account's security log, recent pushes to every repo, workflow files, webhooks and self hosted runners.
- Treat every Actions secret in an affected repo as leaked.

## A key in public

Revoke first. Deleting the file or rewriting history comes second, because bots copy public keys within minutes. Then read that service's logs from the moment of the leak.

## A private route or MCP server that answers strangers

Block the route or take the server offline. Then use its access logs to list who called it and what they received. If personal data left, the user may have legal duties to notify people. The rules depend on where the user and the affected people are, and deadlines can be short: the EU's GDPR gives 72 hours to tell the regulator. Suggest a lawyer early.

## Domain or name server change

Contact the registrar at once and lock the domain. Whoever controls DNS can receive mail and issue certificates, so secure the registrar login and mail before anything else.

## Email account

Change the password, sign out every session, remove unfamiliar recovery details, forwarding rules and connected apps. Email resets everything else, so it goes near the top of any list.
