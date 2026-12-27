# Results file

Each app check writes one JSON file into the run folder, named `app_NAME.json`.

```json
{
  "target": "app:vercel",
  "mode": "quick",
  "window": {"since": "2026-12-26T00:00:00Z", "until": "2026-12-27T00:00:00Z"},
  "coverage": [
    {"check": "logs", "status": "ok"},
    {"check": "firewall", "status": "skipped", "reason": "permission needed"}
  ],
  "inventory": {"members": ["alex@example.com (owner)"], "projects": ["my-site"]},
  "notes": [],
  "findings": [
    {
      "check": "logs",
      "severity": "high",
      "resource": "my-site",
      "title": "Deployment protection was turned off",
      "evidence": "changed 2026-12-26 14:02 UTC by alex@example.com",
      "signal": "protection off",
      "fix": "Turn protection back on in project settings.",
      "event": true
    }
  ]
}
```

- **target** matches the name in `config.json`, as `app:NAME`.
- **coverage** lists every check that was attempted. `status` is `ok`, `skipped` (access is missing) or `failed` (tried and broke). Use the check name `logs` for anything that reads a time window. A failed `logs` check makes the next run start from the same point.
- **check** on a finding must equal a coverage name. That is how Sir Leaks tells "fixed" from "unchecked".
- **resource** and **title** identify the finding between runs, so keep dates and counts in `evidence`.
- **signal** is the part that matters when deciding whether an accepted finding changed. Leave it out to use the evidence.
- **event** is `true` for something that happened, such as a login. It stays listed until the user accepts it. Leave it out for a current setting.
- **inventory** drives drift alerts. New items in these kinds raise a finding: `members`, `admins`, `api_keys`, `oauth_apps`, `integrations`, `webhooks`, `redirect_urls`, `scheduled_tasks`, `projects`, `hosts`, `dns_records`. Use names or IDs, and leave key values out.

## Severity

| Level | Meaning | Examples |
|---|---|---|
| critical | An intruder is likely in, or could be within minutes | Live key in public, decoy used, logging stopped, public database copy |
| high | One step from serious harm, or a powerful change to confirm | Admin password without MFA, new access key, private route open |
| medium | Weakens defences | Missing SPF, public app address, burst of failed sign ins |
| low | Good hygiene | Missing headers, old secret |
| info | Context | Settings worth knowing |
