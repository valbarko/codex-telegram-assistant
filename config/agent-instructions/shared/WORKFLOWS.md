# Shared project workflows

Read only matching sections. Current project procedures supersede these
defaults; global instructions own command meanings and existing authorization.

## Task scope

Keep the one-developer workflow small while preserving version control, CI,
rollback, and production smoke. Default lanes are:

- `fast`: copy, CSS, small route-local UI, small PHP/JS fixes, or docs.
- `normal`: ordinary feature work with local smoke.
- `risk`: DB/schema/data, auth/session/CSRF, secrets, deploy/CI/runners,
  production infrastructure, payments/finance integrity, health/private data,
  or training/session persistence.

Projects may define different lane names and stricter operation-based criteria.
Use existing project wrappers; `make ship` and `make ship-risk` apply only where
the project actually exposes them. `make ship` is for fast/normal work; risk work
uses `make ship-risk` or the project's risk wrapper. A route displaying sensitive
information is not by itself a data-handling change.

Follow the delegation rule in `~/.codex/AGENTS.md`.

## Checks

For a small edit, lint changed files and run the test for the affected behavior.
Use the project's existing test selector where it has one. Run MySQL, browser,
or device checks when the changed behavior needs that environment. Keep the
project's required PR and release checks, and use the broader suite for shared
contracts, data changes, or an uncertain change scope.

## Delivery

Default production flow is branch → local check → PR → CI → merge → deploy →
smoke. Production deploys remain project-specific. Server-first projects follow
their own branch, verification, and committed-main rules; server-first does not
authorize uncommitted edits to a running release.

Use the global Release workflow for "сделай пр", "закрой", "заверши задачу",
explicit limits, and status questions. It owns authorization semantics; preserve
the project's risk safeguards and required checks.

Local pre-production is the default. Remote staging is outside that default;
rebuilding it requires an explicit project decision. Legacy staging topology or
command examples do not authorize new staging operations.

A production wrapper should report project, version, commit SHA, deploy run or
command ID, health/smoke result, and rollback target. Keep deployment queues
serialized without mid-flight cancellation. Check whether the SHA is still
current `origin/main` before expensive work and immediately before switching
releases; stale jobs exit successfully as skipped. Identify the intended deploy
run by expected head SHA rather than creation time alone. Retry post-switch
health/smoke checks before rollback.

Keep version/changelog work proportional. A safe micro-fix may use the project's
automatic patch bump and short generated entry; risky or product-visible releases
may need a fuller manual entry. Version ceremony alone does not block micro-fixes.

## Closeout

After the last Android check using `small_phone`, follow [Android emulator shutdown](/Users/valentinbarko/.codex/agent-instructions/MOBILE_TESTING.md#android-emulator-shutdown)
before finishing the task or removing its worktree. Apply this when the task
ends with a failed or canceled check as well.

Finish the local tail after merge/production smoke unless work is protected or
the owner asks to keep it. Establish evidence in order:

1. The PR is merged, or the owner explicitly abandoned the task.
2. Prove the inspected HEAD is in fresh `origin/main` by ancestry or exact
   merged-PR head identity plus merge-commit ancestry. `git cherry` and patch
   IDs are advisory; they omit merge resolution and whitespace-sensitive
   differences. Apply the same proof to the actual deployed SHA for shipped work.
3. If shipped, the project's production status source or safe wrapper confirms
   that the deployed SHA includes the work.
4. The worktree is clean and required ignored artifacts/configuration are saved
   outside it. Preserve dirty worktrees as protected follow-up work. Stop task
   build processes and follow the global Workspaces and builds cleanup procedure.
5. Close the usage ledger/task status through the project wrapper before removing
   the checkout containing that wrapper. Accounting status does not authorize
   deletion or replace the preservation evidence above.
6. Before worktree removal, identify completed service review chats belonging to
   this task, including review subagent threads that use or are attached to the
   worktree. Preserve their final findings and changes, then archive those chats
   with `set_thread_archived` and confirm their archived status. Their shared
   attachments can otherwise retain the worktree. Keep active reviews and
   unrelated or user-owned chats open unless their archival is also authorized.
7. Follow `/Users/valentinbarko/.codex/agent-instructions/workflows/RESOURCE_CLOSEOUT.md`
   and use the verified project resource-closeout wrapper. It preserves needed
   artifacts and rechecks quarantined source identity before deletion. Codex
   managed copies use supported native archive/handoff actions. Delete a local
   task branch with safe `git branch -d`; forced deletion requires the same
   ancestry or exact merged-PR preservation proof above.
8. Verify removed paths are absent from disk and `git worktree list`; a queued
   archive request is pending until both checks pass. Report
   measured reclaimed space or retained-resource reasons. `git worktree prune`
   clears stale registry entries, not existing checkout directories.

An absent upstream, closed PR, or missing remote branch alone is insufficient
deletion evidence. Preserve dirty, current, detached-with-unique-commits,
open-PR, protected, staging-only, and owner-kept worktrees.

## Backups

Before backup changes, use
`/Users/valentinbarko/WORK/trenervkarmane/ops/backup-policy/projects.json` and
`/Users/valentinbarko/WORK/trenervkarmane/docs/runbooks/yandex-disk-server-backups.md`.
They own verified local generations, freshness checks, restore drills, and
Yandex Disk long-term backup. Retired cross-VPS backup mirrors are not recreated
by routine cleanup. Keep deletion evidence and evidence-only `offsite-sync`
separate from backup cleanup.
