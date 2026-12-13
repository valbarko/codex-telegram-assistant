# TVK task and operations workflows

Read the matching branch before acting. Paths resolve from the TVK repository
root; execute wrappers in the selected task checkout. Wrappers/safety gates remain
authoritative; use `rtk proxy` when exact raw output is required.

## Task start and continuation

The main local checkout is `/Users/valentinbarko/WORK/trenervkarmane`. New
implementation starts from fresh `origin/main` on `codex/<slug>`. Continue an old
branch only when Valentin explicitly says so, using its existing worktree.
From the dispatcher root, use `scripts/codex-start-task.sh <slug> --role <role>
--worktree` or `scripts/codex-tiny-start.sh <slug>` for tiny UI/copy. Roles are
architect/developer/reviewer/infra/data-migration/code-researcher as appropriate.

Keep project-created worktrees and scratch clones in ignored `tmp/worktrees/`.
Using a path under `~/Downloads` requires Valentin's explicit request. Reuse a Codex-managed task checkout and omit
`--worktree`; never create a second sandbox for it. Tools that change working
directory need an explicit repository `cd` prefix. Usage-lane labels may include
tiny/safe/batch/full/infra/research/unknown; state their mapping when it matters.
Delivery paths are local-only/docs-only/prod/no-deploy, not retired remote staging.

## Local runtime, DB and browser operations

Use the raw-command-quarantine and preview procedures in
`docs/runbooks/codex-toolbelt.md` before choosing tooling.
TVK `http://127.0.0.1:8080` is on demand: browser wrappers or
`scripts/start-local-server.sh --ensure 8080`. Keep warm GMK `:8081` and local
MySQL `:3307`; do not start Docker or stop persistent services for routine QA.

Phone/worktree previews use `scripts/start-local-preview-server.sh <port> 10800
<label>` through the shared `com.valentin.local-preview.supervisor`, with a
three-hour TTL. No ad-hoc background server or task-specific LaunchAgent.
Use project DB wrappers from the first attempt: `scripts/local-db-ops.sh`,
`scripts/local-readonly-probe.php`, `scripts/local-db-readonly.php`, or
`scripts/local-db-write.php`; do not improvise PHP DB diagnostics around db.php.
Use project Playwright wrappers for browser QA and `scripts/github-gateway.sh`
or `scripts/gh-actions-readonly.sh` for GitHub API/PR/Actions. CI uses `val-ci`;
production deploy uses `prod`. Verify current commands and targets in the
repository, including whether the relevant `make` target exists.

## Production and incidents

Production source is merged `main`, path `/srv/inyourbody`. For release or
verification, use [iyb-release-flow](.agents/skills/iyb-release-flow/SKILL.md) and
the [deploy runbook](docs/runbooks/deploy.md). For database changes, read the
[DB migration runbook](docs/runbooks/db-migration.md). Use project wrappers for
production DB, SSH, GitHub and deploy. Keep ignored secrets such as
`config/db.php` in their current protected source.

Remote staging is retired. For a staging question or a new rebuild decision,
read the [staging policy](.agents/skills/iyb-staging-ops/SKILL.md). For ordinary
pre-production verification, use local checks. Send approved Telegram operator
reports and postmortems through the MarkdownV2 wrapper in
[Incident hotfix](docs/runbooks/incident-hotfix.md#telegram-report).

## Minor program-data edits

An explicit production request for a small existing-program data edit authorizes
`scripts/prod-ops.sh --approved program-data-set ...`, one exact target ID and one
field per call. Verify structured before/after evidence. Allowed: program/day
text, sets/reps/rest, coach comments, hiding an existing program from self-selection.
The scoped data edit needs no migration/PR/deploy/VERSION/changelog ceremony and
no second confirmation for the same operation.

Use admin/migration/training-core/release flow for catalog publication or enabling
self-selection, other status/visibility/ownership/system identity, new programs,
exercise substitution/addition/removal/reorder, day structure, assignments, bulk
edits, schema, deletes or workout session/set/history rows. Never use arbitrary
production SQL for this shortcut.

## AI credential diagnosis

Upstream OpenAI credentials, including speech-to-text, live only on VPS3 in
`/etc/inyourbody/ai-bridge.env`. TVK stores only bridge URL/shared secret/pinned TLS;
do not copy `OPENAI_API_KEY` into a repository, worktree or local configuration.
Before reporting it missing, use a sanitized boolean existence/status check via
`scripts/project-ssh.sh vps3` and verify `inyourbody-ai-bridge.service` is active.
Never return or print the key, including unguarded grep/output.

## Store artifacts and runtime parity

Current release constraints: iOS external TestFlight is the rollout focus; Android
RC4 and its pending RuStore moderation entry are frozen. Do not replace, rebuild,
upload or mutate that entry. Owner-approved cross-wrapper work may change Android
source as a separately versioned post-RC4 candidate. Shared UI/copy/web-runtime
changes apply to both wrappers; OS forks require a concrete native reason/parity
record. Remote Push/launcher badges wait for RC4 approval and an owner-opened
provider task. Provider-independent local workout notifications and their
permission/status bridges may progress in the post-RC4 candidate without touching
the moderation artifact. Superseded native branches, worktrees and archives are
historical evidence only. Use current `origin/main` and the thin-wrapper plan for
implementation, parity, release readiness and task resumption.

After both public mobile releases, standalone/installable PWA retirement still
requires a separate audited project and explicit command. It never implicitly
removes PHP routes/backend/shared shell/partial-screen contracts required by stores.

## PR, release and closeout

Before PR, production promotion or broad/high-risk push, run
`scripts/codex-branch-guard.sh --before-pr` with path allowlists when useful.
`codex/**` pushes may run CI but never deploy; high-risk merge needs explicit
review/approval within the task's existing authorization.
Use matching shared WORKFLOWS release/cleanup sections and
`docs/runbooks/codex-toolbelt.md` for preservation evidence and safe local cleanup.

Use the [global release instructions](/Users/valentinbarko/.codex/agent-instructions/workflows/RELEASE.md)
for PR, closeout and status command meanings. A status question authorizes
inspection only; complete a missing Git step only when already authorized for
this task. An explicit production command follows the production runbook and
verified local Git closeout. Preserve dirty, unpreserved, protected, open-PR
and owner-kept work. Required checks and high-risk approval still apply.

Before reporting nontrivial implementation, review or deploy work, record task
usage with `scripts/codex-finish-task.sh --minutes <N> --summary "..."`; Tiny
tasks use `scripts/codex-tiny-finish.sh`. Final implementation status is local only, pushed
branch, PR pending, merged to origin/main, deployed to production, or abandoned.
