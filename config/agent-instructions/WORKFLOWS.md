# Cross-project workflows

Read only sections triggered by the task.

## Completion

For multi-step work, infer a verifiable finish line from the requested outcome and
the project's workflow. Continue through authorized implementation, checks, and
closeout; a progress update is not a stopping point. Reuse authorization already
given. Stop when user input is essential, an explicit limit is reached, or an
external blocker leaves no useful independent step.

Before reporting completed implementation, release or cleanup, follow
`/Users/valentinbarko/.codex/agent-instructions/workflows/RESOURCE_CLOSEOUT.md`.
Report functional delivery and verified resource cleanup as separate outcomes.

For work at risk of context compaction, keep a brief checkpoint of decisions,
completed/remaining steps, checks, and blockers in the existing journal or outside
tracked source. Narrow follow-ups preserve settled decisions unless new evidence
or Valentin's correction changes the result.

## Workspaces and builds

Keep ordinary checkouts, QA fixtures, dev servers, build caches and temporary
files on the Mac's internal disk. For media, follow
`/Users/valentinbarko/.codex/agent-instructions/workflows/MEDIA_STORAGE.md`
and run task-workspace from the authorized SSD media checkout.

1. Before creating a checkout, inspect the current checkout and registered
   worktrees. Continue the same task in its existing copy; use the project's
   start wrapper only when a new isolated task needs one. A Codex-managed task
   checkout already supplies isolation. Read-only research needs no new copy;
   parallel writers use separate task checkouts.
2. After task start, before heavy builds, and at finish run
   `python3 -B /Users/valentinbarko/.codex/tools/task-workspace.py status --summary`
   from the task checkout. Full `status` also measures registered worktrees,
   project/task `tmp` and legacy temporary directories; nested sizes overlap.
   Treat less than 30 GiB free or a task build cache over 10 GiB
   as a reason to inspect capacity and eligible cleanup before allocating more.
   Record additional scratch copies and their purpose in the existing task
   journal/ledger.
3. Reuse one build directory per task checkout, platform and configuration.
   Run the whole build/check workflow with the helper's
   `run --platform <platform> --configuration <configuration> -- <command>`;
   pass its `TASK_BUILD_CACHE` to the build tool. The lease covers pauses,
   export and install stages; competing builds/cleanup refuse the same cache.
   `build-path` allocates a path only and does not protect a later build.
   Project scripts use their installed `scripts/lib/task-workspace.sh` adapter.
   Unique run directories contain logs/reports; generated fixture apps/projects
   stay in the reusable cache. Keep parallel builds in separate directories. Use
   package-manager-supported shared download stores; `.worktreeinclude` copies
   only required small local setup files, excluding dependencies/build outputs.
4. Keep incremental caches between checks. At task Closeout, export required
   reports, release packages and symbols outside the disposable build cache.
   Once task build processes have stopped, run the
   helper's `clean-build` to inspect the plan, then `clean-build --apply` for
   eligible owned caches. It preserves unregistered directories and important
   artifacts and busy leases; report any retained paths and reasons. Deletion
   uses pinned directory descriptors. Existing caches require a
   separate inspected cleanup plan rather than adoption into this registry.
   Apply this at every project's closeout, including local-only tasks. Check
   each checkout, not just the main one. Use the shared helper's dry run and
   verified SSD export for protected artifacts. It may discard only an exact
   dangling Xcode archive product alias inside a registered disposable cache.
   Preserve real products, unknown links and their targets. Never use blanket
   symlink removal. Check live lock holders and active device leases before
   diagnosing a build. A background adb server alone is not a running build.
   Keep the cache lease in the build supervisor, not in persistent daemons.
   Retry the plan after resolving blockers and record remaining bytes/reasons.
5. Worktree/branch removal follows Closeout in
   `/Users/valentinbarko/WORK/valentin-rules/WORKFLOWS.md`. A ledger close or a
   clean Git status alone is insufficient. Preserve active work, open PRs,
   pending releases, unique commits and required ignored files. Use Codex's
   managed-worktree archive flow for its copies and project/Git wrappers for
   project-created copies. Verify directory and Git-registry removal, then
   report measured reclaimed space or why the resources remain.

Keep the Codex retention setting proportional to parallel work; the initial
target is 8 managed worktrees. Before enabling or lowering automatic retention,
inventory/protect current work and owner-kept releases. The app's count limit
does not bound build-cache bytes or cover project-created scratch copies.

## Release

- “сделай пр” alone: commit, push, and create a draft PR.
- “закрой”, “сделай пр и закрой”, or “заверши задачу”: make the PR ready, wait for
  CI, merge, deploy to production when supported by the project flow, verify
  production smoke and release metadata, then remove task branches and worktree.
- Explicit limits such as “без деплоя” narrow that scope. A status question such as
  “закрыто?” supplies no new production authorization.

Preserve project checks, risk-specific safeguards, and owner-kept work. Reuse the
same authorization for a dictated follow-up; clarify only material ambiguity.

## Artifacts

Deliver the finished usable file when feasible. For substantial plans or artifacts,
check dates, names, numbers, totals, and labels against the source. Inspect an
available original chart, screenshot, or diagram instead of relying on retyped
details. Report what was verified and any source limitation.

## Memory and advice

Before work that depends on durable preferences, project direction, or active
commitments, read the relevant local profiles under
`/Users/valentinbarko/.memsearch/profile/`:

- `USER.md`: personal and working preferences.
- `PROJECTS.md`: cross-project decisions and direction.
- `ACTIVE.md`: time-sensitive intentions and commitments.
- `LIFE.md`: life architecture and the mandatory advisory filter.

For life, career, money, business-model, work, travel, relocation advice, or
owned-project evaluation, read all four. Apply LIFE.md's Mandatory advisory filter
and Durable project-evaluation rule corrected on 2026-09-12, including its explicit
classification. Those sections own the criteria; historical debt-first rules are
superseded.

Respect status, source, review dates, and expiry. Verify unstable facts against
current evidence. Use private memory only when relevant to the request; profile
writes require an explicit curation task or its approved automation.

## Evidence and tools

For factual corrections or disputed recommendations, read Evidence and Independent
Judgment in `/Users/valentinbarko/.codex/RTK.md` before reaching a verdict.

Before optional MCP or Codex/tool configuration work, read MCP Policy and On-demand
MCP servers in `/Users/valentinbarko/.codex/RTK.md`. They own task-scoped enablement,
minimal server selection, owner notice/restart consent, and restoration. Tool
installation alone does not authorize a resident server.
