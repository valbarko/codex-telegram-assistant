# GMK incident diagnosis

The GMK error monitor remains the source of incident groups and the sender of
owner Telegram alerts. The assistant polls the production analysis queue every
minute over the owner's existing `gmk-root` SSH alias. No Telegram token or DB
credentials are configured on the Mac for this worker. The server retains an alert while diagnosis is unavailable.

The installed worker gathers a bounded set of facts from GMK application
diagnostics and the VPS journal, package and access logs. The model receives
allow-listed fields and structured observations, not the underlying logs.
The worker uses an ephemeral, tool-disabled Codex invocation with a read-only
sandbox. It submits a bounded text diagnosis through the GMK command; command
execution and Telegram delivery stay outside the model.

The worker also reads the shared project alert mailboxes through the fixed
root-owned SSH bridge. Each source's final sender waits for an accepted
diagnosis and delivers through its existing owner-only Telegram route.

For `host_load` in the TVK legacy mailbox, the alert provides load averages,
CPU count, thresholds and sample counts. The worker collects Netdata peaks,
monitor and workload timings, and TVK HTTP totals for the incident window up
to the current time. Codex receives aggregates only. The first diagnosis uses
the observations available when the worker processes the event.

## Owner installation

After the GMK release exposes `gmk-incident-analysis.php`, verify the deployed
GMK feed from the owner's Mac with `node scripts/gmk-incidents/worker.mjs --check`.
For a reviewed assistant commit, run `python3 -B scripts/gmk-incidents/install.py
--release <full-commit-sha>`. This installs a dedicated periodic LaunchAgent
alongside the main bot and does not change its Telegram polling, user data or
existing deployment. Check its first exit using
`launchctl print gui/$(id -u)/com.local.codex-telegram-assistant.gmk-incidents`.
Runtime logs contain counts and generic failures.

After the LaunchAgent works, enable analysis on the GMK metrics-alert service as
described in the GMK operations runbook. To roll back, turn off the GMK analysis
flag first so alerts resume direct delivery, then unload the LaunchAgent.
