# Shared heavy CI admission on the current VPS

The original repository listeners keep their identities and work directories. A root-installed STARTED hook
admits up to two heavy jobs across the shared host. Production deploy is not hooked.
The existing two-core/3 GiB high/4 GiB maximum shared cgroup budget stays in force.

Only the exact `vbclub-training / CI / classify` and
`telovporiadke / Site placeholder / validate` combinations bypass the heavy
slot. New or renamed jobs default to heavy. This is not a FIFO scheduler.
Waiting happens in the runner hook, so GitHub shows a running job with a
waiting message, not necessarily a queued workflow. The wait is bounded to
the workflow's own timeout or cancellation. There is no separate 30-minute
queue failure. Progress includes elapsed wait once a minute. Telo's workflow
has a separate 180-minute overall guard; other workflows retain their own guards.
All registrations remain repository-specific.

## Independently provisioned targeted listener

The optional `telo-ci-targeted.service` runs as `telo-ci-targeted` for
`valbarko/telovporiadke`. It shares the same heavy slots and has no light bypass.
Only `check / check` and `Targeted pilot / replay` workflow/job pairs are
accepted on this unit. All other pairs fail before acquiring a slot. The
normal Worker identity, repository and cgroup checks also apply.

Provision this listener separately before starting it. Its cgroup must be
`/system.slice/system-valci.slice/telo-ci-targeted.service`. Give only its
service `SupplementaryGroups=shared-ci-queue`, the same
`ACTIONS_RUNNER_HOOK_JOB_STARTED` path, and
`SHARED_CI_QUEUE_UNIT=telo-ci-targeted.service`. Create its per-unit state
directory under `/run/shared-ci-queue` with the same tmpfiles ownership and
mode as the existing units, using `telo-ci-targeted` as owner. Preserve the
existing lock inodes and two-slot policy. Provisioning must also arrange the
runner's repository, labels and least-privilege service restrictions.

The shared installer and reconciler do not install, restart or remove this
unit. Status includes its lease and runtime hook state when present. Recovery
accepts `--unit telo-ci-targeted.service` and applies the same frozen-worker
and descendant checks as for the original listeners. Shared rollback refuses
while the optional unit or its state directory exists. Deprovision and inspect
the targeted listener separately before attempting shared rollback.

## Lifetime and failure policy

The hook finds its actual Runner.Worker ancestor and verifies its user,
repository and service cgroup. It takes `flock` on a precreated root-owned
inode for one of two slots, checks incident records, then transfers the open description to a tiny
independently exec'ed keeper. The hook succeeds only after the keeper has
recorded ownership and acknowledged the handoff. The keeper receives a minimal
environment without `RUNNER_TRACKING_ID`; the ordinary runner orphan cleanup
therefore does not kill it early. Job environment contents are never logged.

The keeper holds the slot through the Worker lifetime, including post steps
and cleanup, using Linux pidfd plus process start ticks. After Worker exit it
checks the service cgroup for the old job's tracking marker. The inventory must
be stable, including process start identities; unreadable processes fail closed.
If an orphan is found, the keeper leaves an incident record and releases its FD.
The record prevents subsequent heavy jobs from proceeding, even if the orphan
later exits. A keeper crash likewise leaves a nonterminal incident latch. No
waiting hook overwrites the earlier holder's record. Admission and keeper
acknowledgement are serialized by a short-lived separate `admission.lock`.
An active holder in another slot is permitted only while its slot lock is still
held. An incident, duplicate slot record or a nonterminal record with an unlocked
slot blocks new work. A missing `slot` field means the original slot 1, preserving
existing keepers during upgrade. This favors safety over
automatic recovery from an ambiguous process failure.

This coordinates trusted reviewed CI; it is not a sandbox against a malicious
workflow running as the same user. Deliberately removing process tracking or
modifying that user's lease files is outside the guarantee. The queue grants
no sudo, production secrets, Docker socket or production database access.

## Install and activate

Use the reviewed committed source, only after local tests, Linux fixtures,
independent review and merge. Install the accompanying updated
`shared-ci-budget.py` at its existing `/usr/local/sbin/shared-ci-budget` path
first; its default reconciliation is unchanged, and the additional restart
argument accepts only the four CI listeners.

The queue installer creates a dedicated empty system group, eight dedicated
files and a tmpfiles policy. No user receives persistent group membership;
only the four listener units receive `SupplementaryGroups=shared-ci-queue`.
The tmpfiles policy recreates root-owned lock storage and private per-unit
setgid state directories on boot. They are outside runner workspaces and are
not removed on a listener restart. Preexisting hooks/paths/groups cause refusal.
Runner `.env`, `.runner`, credentials, labels, ExecStart and application releases
are not modified. Installation itself does not restart listeners.

The STARTED entrypoint is `/usr/local/libexec/shared-ci-queue-hook.sh`. The
`.sh` suffix is required by the runner's script interpreter selection; a
shebang alone does not make an extensionless path acceptable to the runner.
See GitHub's [runner hook script requirements](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts).

```sh
rtk proxy ssh gmk-root python3 /var/tmp/REVIEWED-QUEUE.py install --backup /var/backups/shared-ci-queue-TIMESTAMP
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue reconcile
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue status
```

Reconcile uses the existing frozen-idle listener migration safeguards. A live
Worker, a holding/incident lease or an incomplete shared resource budget prevents
the affected restart. Busy listeners remain pending; repeat after they finish.
No application or test database restart is needed for queue activation.
Confirm actual MainPID environment and supplementary groups on every listener,
GitHub online/listening status and successful normal CI jobs before declaring
activation complete. Listener session renewal can take time after restart.

An installation failure removes only its unchanged newly installed files and
reloads systemd. Its private backup, dedicated group and runtime evidence remain
for inspection; do not erase them blindly to force a retry.

## Inspect or recover an incident

Status omits the cleanup tracking marker. Inspect the relevant Worker, service
processes and runner logs before recovery. Recovery cannot kill a Worker or an
orphan. It requires an available global lock, freezes only the allowlisted CI
service, refuses an existing unrelated freeze, verifies the original Worker and
tracked descendants are gone, records release and thaws the service in finally.
It refuses recovery while a real keeper still holds the global lock.

```sh
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue status
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue recover --unit telo-ci.service
```

Do not unlink or recreate `slot.lock`, delete a nonterminal lease, or make the
lock/world state writable. That would remove crash protection. Reboot clears
`/run` only after all old processes have died with the previous boot.

## Rollback

```sh
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue rollback --backup /var/backups/shared-ci-queue-TIMESTAMP
```

Rollback verifies the install hashes, removes only queue drop-ins, reloads systemd
and restarts only safely idle listeners. Busy/incident listeners remain pending
and keep the installed hook files so their next startup cannot reference a
missing executable. Repeat after completion or verified incident recovery.
Only after no listener uses the hook and every lease is terminal are the remaining
managed files removed. The shared cgroup budget remains installed. The
empty dedicated group and runtime evidence are retained until an inspected
cleanup/reboot; they grant no access to application state.

## Upgrade the existing installation and change capacity

The root-owned `/etc/shared-ci-queue-slots.json` stores `{"slots": 1}` or
`{"slots": 2}`. Missing policy defaults to one slot for a safe upgrade. It survives
reboots. `slot.lock` remains slot 1; never replace its inode while a job is active.
The additional `slot-2.lock` and `admission.lock` are root-owned `0640`, group
`shared-ci-queue`, and must also appear in the existing tmpfiles policy.

Before publishing an upgrade, verify the old installed source against the
previous committed source, back up the library, tmpfiles policy and capacity
policy in a private `/var/backups/shared-ci-queue-upgrade-*` directory, create only
the two missing lock files without replacing existing inodes, and extend the
tmpfiles policy. Atomically replace only the library with reviewed merged source.
No runner restart, database restart or application release switch is necessary.

Record hook processes by PID **and process start ticks** before and immediately
after publication. Keep capacity at one until those observed hooks have exited:
an old in-memory hook still uses the old global latch check. Existing keepers and
Workers finish normally; new hooks use the new source. Only then enable two slots.

```sh
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue configure --slots 2
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue status
# Reversible capacity rollback, without cancelling running jobs:
rtk proxy ssh gmk-root /usr/local/sbin/shared-ci-queue configure --slots 1
```

Reducing capacity prevents new slot-2 admissions; an already running job there
finishes normally. Keep the aggregate two-CPU/4-GiB budget. Check real overlap,
production HTTPS responses, CPU/memory pressure, swap activity and OOM events.
For a full code rollback, first reduce to one and wait until all heavy Workers
and hooks finish, then restore the verified backup. The older full-uninstall
manifest is tied to the older source: do not use it as a code downgrade tool.

## Disposable MySQL performance

Telo currently has 54 SQL suites and 89 migrations. Many suites independently
drop and rebuild their disposable schema. CI logs from November 16 show the SQL
stage taking 25–30 minutes, even without queue wait. Preserve account isolation,
concurrent saves/deletes, nutrition and mocked billing coverage; scope pure
mobile changes separately and report suite durations to find repeated setup.

The isolated `tvk-ci-mysql.service` is separate from production `mysql.service`.
Only on that disposable instance, `innodb_flush_log_at_trx_commit=2` can avoid
synchronous durable log flushes on every test transaction. Use its existing
private root client file; verify `@@socket=/run/tvk-ci-mysql/mysql.sock`,
`@@datadir=/var/lib/tvk-ci-mysql/` and disabled binary logging before any change.
Record the previous value, benchmark in a uniquely named disposable database,
and apply with `SET PERSIST` so it survives restarts. This accepts losing recent
**test-only** transactions during a host crash; every suite recreates its data.
Production durability, MySQL users/grants and CI memory/CPU limits stay intact.

## Verification

```sh
rtk proxy python3 -B -m unittest discover -s test/ops -p 'test_*.py' -v
rtk proxy python3 -B test/ops/run_ci_queue_linux_fixture.py --self-test
rtk proxy python3 test/ops/run_ci_queue_linux_fixture.py --source scripts/ops/shared-ci-queue.py --host gmk-root
```

Also replay the real Linux fixture: actual processes, flock, pidfd, both CI UIDs,
cancellation while waiting, two simultaneous payloads with a third waiting,
live reduction to one without cancelling Workers, abrupt Worker/keeper death, orphan incident latching,
same-unit waiting without state overwrite, group permissions and frozen recovery.
Fixtures use separate transient units, tiny CPU/memory budgets and private
temporary storage. They do not mutate production runner units, labels or secrets.
They reject an extensionless reviewed hook before allocation and execute the
fixture `.sh` entrypoint with `bash -e`, matching the runner's shell invocation.
This fixture does not replace the final successful job through the real runner.
Preserve their evidence and remove only their owned units, processes and group.
The executable fixture copy is staged under `/var/lib` because `/run` is
mounted noexec on this host. Evidence defaults to `.private/reports/ci-queue-linux`
and can be directed outside the task checkout with `--output` before closeout.

## Targeted deployment and rollback

Stage only the reviewed, merged queue library, the three Python programs and
installer from `scripts/ops/targeted`, and the four targeted and two CI watch unit files
from `infra` as regular files in a fresh root-only directory. Compare every
file to its source checksum. Do not execute anything from a runner checkout.
Take a host/queue snapshot first. Require both existing slots, healthy apps,
no incident lease, an idle queue at the library handoff and adequate free space.
A partial installation requires inspection. Never adopt an existing data
directory or reset the primary listener's registration.

1. Run `python3 -ISB telo-targeted-db.py --install`, then `--check`.
   Use a new socket-only MySQL instance with private bootstrap and a fresh
   password. Confirm database identity, grants and disabled binary logging.
2. Run `bash install-listener.sh`. This checks the pinned distribution and
   base library, creates the service identity and config, and updates only
   the queue program under its existing admission lock. Keep `queue.original`
   for rollback. Remove the verified distribution archive after extraction.
3. Register once as the new unprivileged user in the new runner directory
   with a fresh repository registration token passed through stdin to an
   isolated process environment. Never persist the token or reuse credentials.
   Give the new registration only the two custom labels `telo-targeted-pilot`
   and `telo-targeted`. Add `telo-targeted` to the primary without removing
   its existing labels. Run `systemctl enable --now telo-ci-targeted.service`.
4. Verify the UID, PID, cgroup, socket access, independent network table,
   fresh heartbeat, status and two-slot ceiling. Once all three listeners
   are online, start `telo-ci-watch.service`, inspect its state and enable
   `systemctl enable --now telo-ci-watch.timer`. Compare the same main tree
   and command digest on both registrations using the read-only pilot workflow.
   Include a deliberate regression, overlapping jobs and offline fallback.
   Only then enable the repository routing variable. Reassess after 20 eligible
   checks with at least five overlaps, including the sibling queues.

### Pauses, incidents and alerts

The health timer runs every 15 seconds. At admission the hook checks a
root-owned marker under the existing lock. Its age follows the original API
probe and must be under 45 seconds. During a transient pause the hook retries
outside the lock, without occupying a slot. Running jobs can finish.

* A single nonempty PHP queue requires two distinct healthy probes. Repeated
  pressure, a temporary API failure or a closing worker requires four. A
  confirmed HTTP error incident (only `active.errors`, matching the API error
  window) pauses admission throughout the incident and for at least 300
  continuous healthy seconds **after** it clears. A fresh ordinary 5xx,
  queue or API pressure resets that interval. Samples must be 10–25 seconds
  apart. Duplicates do not advance the count, gaps restart the interval.
  The timer checks isolation, memory and API windows throughout, verifies
  the private database and isolation again and rereads the API state both
  after the DB probe and under admission lock. A fourth attempted automatic
  return in 30 minutes requires manual investigation.
* Deploy the API guard with `catalog_image_evidence` and `latest_api_5xx_ts`
  first. Only the exact PHP-confirmed GET catalog image route qualifies.
  Match each 5xx once by hashed request UUID, method, status and time
  (within five seconds). Keep the request in total volume and count
  `image_errors` separately. No URLs, keys or request data enter CI samples.
  If a completed window outruns the guard, recheck it for up to 30 seconds,
  pausing admission for a potential burst. Never delay a latency or sibling
  stop. Missing or conflicting evidence keeps the error in the normal count.
* A five-minute window with at least three remaining 5xx and at least 1%
  errors remains a hard stop, except when all match PHP API records and
  the guard confirmed the HTTP incident in that window or on its closing
  tick. On December 29 the two 4/154 and 4/283 bursts were catalog images.
  Keep both cases and simultaneous ordinary errors in the regression suite.
* A four-second subprocess timeout reading the targeted network policy
  or checking private MySQL during recovery keeps the listener connected
  and pauses admission. The journal identifies which probe timed out.
  Recovery requires four new consecutive healthy observations, then another
  successful private DB check and isolation check. A timeout restarts any
  longer incident quiet interval and spends no return. Persistent timeouts
  keep the gate closed and trigger the existing five-minute alert.
  The timer never clears an existing `blocked` file, including a legacy
  `monitor-TimeoutExpired` with no recorded probe identity.
* Invalid or stale observations, internal or mixed incidents, database
  failures, lost network isolation, low memory, OOM or a counter reset
  within a boot, latency regression and sibling bursts disable admission
  and persist `blocked`. An internal alert can include unavailable DB or
  pool telemetry even when its latest sample looks healthy.
  To drain manually use `python3 -ISB /usr/local/libexec/telo-targeted-health.py block`.
  This revokes admission under the same lock. Never create or remove a
  marker by hand while the listener is enabled. No timer starts a manually
  stopped service or clears an incident or a queue lease.
* Every 30 seconds the independent watch checks the service and listener
  process of the primary, targeted and light runners plus targeted admission.
  Five continuous minutes of unavailability queue one owner Telegram alert.
  A verified return queues one recovery. Inspect `/var/lib/telo-ci-watch/state.json`
  for timestamps, pending notifications and exhausted deliveries (eight
  attempts per message). A gap over 90 seconds restarts the pending interval.
  GitHub connectivity is checked separately from the Mac, even with no jobs.
  The server has no GitHub admin token.

The latency rule
compares two consecutive five-minute windows against similar-volume idle
windows. Each active window needs 20 successful responses during observed
worker activity. Earlier requests cannot trigger the latency rule. Volume and
5xx checks still cover the whole window. Idle references need 20 successes.
The threshold is a p95 increase greater than 15%.
A quiet service may not have enough data. Check the sample counts separately.
A blocked listener drains before stopping. Inspect the reason and the queue
before rearming. Keep the latch until the cause is resolved and check the
worker and descendants before touching an incident lease.

Rearm only after the drain. Require no workers, released leases, four fresh
healthy API probes, valid network policy and a successful private DB `--check`.
Preserve the latch and samples in a root-only backup. For a memory event,
verify the new baseline with the operator before resetting its counters in
the saved state. Move only the reviewed latch aside, run the health service,
require fresh admission and start the listener. Verify both the process and
GitHub registration. An unresolved cause must close admission again.

For an in-place upgrade, verify old and new checksums and back up the
installed files. Install the service definitions and reload systemd. When the
queue is idle, hold admission and both slot locks, replace the queue program
first and the health program second using same-directory atomic renames.
Preserve the lock inodes and both slots. Run the health service and check all
listeners before enabling the watch. Before downgrading, wait for any active timed pause to finish or latch the
listener manually. For a code rollback disable the watch,
drain the targeted listener, check receipts and restore the old health program
and service before the queue program under the same locks. Remove the watch
units only after stopping its timer and letting an active observation finish.
Keep persistent incident evidence and reload systemd.

To remove the listener, disable the repository variable and watch timer, drain and stop the targeted
service and its timer, and leave the primary label available for queued jobs.
Check the original listeners, leases and apps. The optional mapping is safe
while inactive. For full removal, remove only the new registration and its
units after checking for workers and preserving the evidence. Remove the
dedicated tmpfiles entry and released state. Restore the exact previous queue
library atomically under the same lock only if the installed digest still
matches the deployment receipt. Remove only the new network table and test
instance after confirming they have no remaining consumers. Do not use global
queue reconciliation for a targeted rollback.

This persistent listener is for the private owner-only repository. Keep fork
workflows disabled. Its jobs share the service identity with the listener.
Never admit untrusted code or rely on labels as a security boundary. The hook
also checks the actor, event and exact workflow ref. Disable the routing variable
before expanding access, accepting other automation accounts or changing the
default branch. Review trust boundaries before re-enabling it.
