# Owner alert diagnosis

Source workers keep their existing owner Telegram delivery and credentials.
Each source retains its event durably before calling the analysis mailbox.
The model sees technical event codes, counts, timestamps and vetted facts.
The source retries pending analysis without counting it as a Telegram attempt.
Once Codex returns a diagnosis, the source adds it to its owner notification.

On the shared production VPS, install the reviewed queue and bridge scripts at
`/opt/codex-project-alerts` as root. Register each mailbox in root-owned
`/etc/codex-project-alerts/sources.json` as a mapping from its slug to the Linux
account that owns the corresponding directory under
`/var/lib/codex-project-alerts`. Source directories are private (mode 0700).
The central worker connects over the owner's existing SSH alias and runs the
bridge, which reads or updates each queue as that source's account.

Send a bounded JSON object to `queue.py request` under the source account.
Set `CODEX_ALERT_QUEUE` to that source's directory. The request has a stable
64-character lowercase hex id, project, source, kind, occurred_at, and optional
technical signals, count, routes and facts. Do not send notification text,
credentials, customer details or user identifiers. `request` returns pending
until there is a diagnosis, then diagnosed with its five report fields.
Call `queue.py ack` with that id after confirmed delivery if the sender stores
a durable receipt. This lets completed records age out without expiring pending
ones. Missing Mac access or unavailable Codex delays delivery until it recovers.

Install or update the companion LaunchAgent using the procedure in
[scripts/gmk-incidents](../gmk-incidents/README.md) after installing the remote
bridge. The main Telegram application is deployed independently.
