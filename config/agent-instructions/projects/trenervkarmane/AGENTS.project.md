# Тренер в кармане

TVK is the client training/coaching product on `trenervkarmane.ru`, bot
`@tvk_trainer_bot`. GMK is the separate CRM/calendar/finance product, bot
`@gdemoiklienti_bot`. Keep platform `users` and CRM `crm_users` /
`trainer_crm_clients` distinct unless an explicit code path links them.
Use «Тренер в кармане», formal `вы` and the author's singular voice in
user-facing copy. Informal address requires Valentin's request for that surface.

## Boundaries

- The live browser/PWA runtime has real users. Preserve auth, workouts,
  progression, offline/sync, notifications, admin tools and sensitive data.
  Store rollout and eventual standalone PWA retirement leave the authenticated
  PHP/web runtime and shared shell required by both thin wrappers in place.
- TVK uses dark/classic only, including fixtures, screenshots, recordings and QA.
  Shared UI/copy/web changes apply to both store wrappers. An OS-specific
  exception needs a native reason and a parity record. Preserve native mobile
  semantics and follow the client scope in [Client runtime](CODING_STANDARDS.md#client-runtime-and-interfaces).
- Android RC4 and its pending RuStore moderation entry are frozen. Use current
  `origin/main` and the thin-wrapper plan. Read [Store artifacts](WORKFLOWS.md#store-artifacts-and-runtime-parity)
  before any wrapper, push, permissions, badge or store work.
- Production changes require explicit authorization and project wrappers.
  Remote staging is retired. A visual QA request or a staging flag does not
  reopen it. Start with [Production and incidents](WORKFLOWS.md#production-and-incidents).
- Keep secrets, raw production data, private uploads and health metrics out
  of logs and context tools. Preserve canonical CRM QA fixtures and unrelated
  local changes. Add dependencies only when the task explicitly requires them.
  Work in the authorized checkout and search outside TVK only within scope
  Valentin provided.

## Start and verify

- Read only the rules for the current task. For read-only review, inspect the
  existing checkout. Choose a role before editing. New work starts from fresh
  `origin/main` with `scripts/codex-start-task.sh <slug> --role <role> --worktree`;
  use `scripts/codex-tiny-start.sh <slug>` for Tiny. Reuse an existing Codex task
  checkout or an explicitly continued branch. See [Task start](WORKFLOWS.md#task-start-and-continuation).
- Choose the lane before broad reads. `tiny` is bounded view/copy/CSS,
  `safe` is a small low-risk fix, `full` is normal feature work, `risk` covers
  sensitive or production-impacting operations, and `review-only` is read-only.
  Classify sensitive data by the operation, including persistence, access,
  transmission and calculation. A shell/UI edit can stay safe/full when it
  preserves the contract. Read the applicable [lane](docs/codex/codex-workflow-routing.md#lanes).
- Use project wrappers for local DB, browser checks, GitHub and production.
  Follow [RTK.md](RTK.md) for compact shell output and use `rtk proxy` for raw output.
  For UI critique, first render the current screen with a documented fixture.
  Prefer local fixtures. Report missing rendered verification explicitly.
- Use `scripts/codegraph-current.sh` for unfamiliar PHP/JS relationships and
  direct reads or `rg` for known files, scripts, docs and config. Read
  [Code mapping](CODING_STANDARDS.md#code-mapping-and-private-output) for scope.
- Before a PR, broad/high-risk push, deploy or closeout, use [PR, release and closeout](WORKFLOWS.md#pr-release-and-closeout).
  Keep protected work and run required checks. Record usage for tracked tasks.

### Tiny Rules

Read target files only, touch 1–3 files by default and run
`scripts/codex-tiny-check.sh`. Delegate only on an explicit request for this
Tiny task. Reclassify the same authorized work if it needs broader QA or a risk
lane. See [Tiny workflow](docs/codex/codex-workflow-routing.md#tiny).

## AI Replacement Fallback

Preserve the deterministic variant when entitlement, access, consent or any AI
step fails. Read [Data and AI contracts](CODING_STANDARDS.md#data-and-ai-contracts)
before replacing an existing deterministic block.

## Task references

| Task | Read the matching section |
| --- | --- |
| Code changes or review, UI, copy or theme | [Coding standards](CODING_STANDARDS.md), matching sections only |
| Rendered UI, Playwright or runtime screen assets | [Rendered verification](CODING_STANDARDS.md#rendered-verification-and-screen-assets) |
| Analytics, tracking, public counter changes | [Public analytics](CODING_STANDARDS.md#public-analytics) |
| DB design, privacy, workout data or AI outputs | [Data and AI contracts](CODING_STANDARDS.md#data-and-ai-contracts) |
| Local services, DB wrappers, phone previews or GitHub | [Local runtime, DB and browser operations](WORKFLOWS.md#local-runtime-db-and-browser-operations) |
| Explicit production program-data edit | [Minor program-data edits](WORKFLOWS.md#minor-program-data-edits) |
| AI key or speech-to-text diagnosis | [AI credential diagnosis](WORKFLOWS.md#ai-credential-diagnosis) |
| Incident or operator Telegram report | [Incident hotfix](docs/runbooks/incident-hotfix.md) |
| Shared delivery, backups, local tooling or weekly analytics | [Shared project rules](/Users/valentinbarko/WORK/valentin-rules/AGENTS.shared.md), matching trigger only |
