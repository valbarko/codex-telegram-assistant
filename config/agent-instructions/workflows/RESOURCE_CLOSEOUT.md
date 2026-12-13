# Resource closeout

Run after functional implementation/release checks and before the final completion
report. Report functional delivery and resource cleanup separately.

1. Inventory the task checkout, build caches and attached Codex worktrees. Keep
   active work, open PRs, pending owner-kept release candidates and dirty trees.
   Record completion time for eligible resources; directory mtime is not a task
   completion signal.
2. Prove the inspected HEAD is in fresh `origin/main` by ancestry or the exact
   head SHA of a merged PR whose merge commit is in main. For shipped work,
   apply the same check against the actual production SHA. `git cherry` and
   patch IDs are advisory: they omit merge resolution and whitespace-sensitive
   differences. A changed HEAD invalidates the plan. A closed unmerged PR or
   absent remote branch is insufficient.
3. Check writers, processes, task ownership and chat attachments, then acquire
   existing build/cleanup leases before export. Hold them through verification
   and removal. Use the project resource-closeout wrapper where provided.
4. Export required ignored QA/release artifacts to the authorized SSD location.
   Use `/Users/valentinbarko/.codex/tools/task-workspace.py export-build --help`
   for owned cache exports and `clean-build --help` for receipt-based cleanup.
   Reacquire the lease and verify the complete receipt again when export and
   cleanup run as separate invocations. Verify file lists, SHA-256,
   source HEAD/identity and destination outside the disposable tree. Export
   allowed task-local settings; keep shared credentials at their canonical
   source and preserve links without dereferencing them.
   Run the shared cache cleanup before worktree archival so stale Xcode aliases
   are handled under the cache lease. Keep unresolved links and busy workspaces
   protected. Recheck that required files are readable on the SSD before removal.
5. Close task accounting through the current project wrapper. For ordinary task
   worktrees use the project/Git removal flow. Codex-managed trees use supported
   Codex archive/handoff actions; preserve the chat history and its original
   archived/pinned state unless the owner authorized a change. Keep active or
   shared/protected copies with their concrete reason. App database edits and
   raw deletion of managed trees are outside this flow.
6. Confirm completed removal by absence on disk and in `git worktree list`.
   A queued archive action is pending. Recheck retained exports and measure
   free bytes immediately before/after removal. Return `removed`,
   `requires_codex_archive` or `retained` with an actionable reason per resource.

When full managed-tree archival is protected, a separate inspected cleanup of
reproducible dependencies/caches may reduce its size while preserving sources,
chat attachments and recovery metadata. Do not relabel that as worktree removal.

Use the existing commands' `--help` for options. Re-run planning after any changed
HEAD, writer, attachment, artifact, destination or receipt. Keep unknown important
objects protected and resume safely after partial success.

InYourBody's `codex-complete-task.sh` and `codex-close-task.sh` invoke the shared
`codex-resource-closeout.sh` phase after successful functional closeout.
`codex-worktree-prune.sh` retries completed-task receipts through the same gates.
`codex-finish-task.sh` closes accounting without authorizing resource deletion.

An older InYourBody checkout may carry wrappers without the resource phase. Require a
resource result and receipt; do not infer cleanup from the functional wrapper's
success. In that case, run the installed
`/Users/valentinbarko/.codex/tools/tvk-resource-closeout.py` with `python3` and
the task's explicit checkout, HEAD and approved delivery route. This independent
installation survives project checkout resets and keeps local policy effective
while the versioned hook changes await integration.
