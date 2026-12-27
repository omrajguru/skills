# Decoy keys

A guide for you, the account owner. Decoys are optional, and Sir Leaks-a-Lot never creates them, so do these steps yourself.

A decoy is a real AWS key with no permissions and no legitimate use. Any use strongly suggests somebody is reading what they should leave alone. It is cheap, quiet, and rarely wrong.

1. Create an IAM user with an ordinary sounding name, such as `backup-sync`. Give it no permissions, attach an explicit deny on everything, and leave console access off.
2. Create one access key for it.
3. Place the key where an intruder would look and normal work never goes: a private repo you leave alone, an old notes folder, a spare server's `~/.aws/credentials`. One decoy per place tells you which place was breached.
4. Add the user name to `decoy_users` in the config.

Keep decoys out of public repos. Scanners find those within minutes, which only proves the internet is noisy, and AWS may restrict the account when a key goes public.

**How Sir Leaks notices:** AWS records when each key was last used, and he checks that on every run. AWS can take a few hours to update it. For a faster warning, add a CloudWatch or EventBridge alarm on the user name.

`leak_scan.py` will find a decoy in a scanned repo. Accept that finding with the reason "decoy".

**When one is used:** go straight to `references/emergency.md`. The key itself is harmless. What matters is the place it was taken from, and everything else stored there.
