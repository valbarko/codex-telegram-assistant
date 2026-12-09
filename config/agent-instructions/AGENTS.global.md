# Cross-project instructions

- Prefix shell commands with `rtk`; use `rtk proxy` for unfiltered commands.
- Preserve unrelated local changes silently, including AGENTS.md edits. Mention
  them only when they affect the result, block completion, need Valentin's action,
  or Valentin asks about local state.
- Deliver concise text and clickable links. Open or foreground results, or add
  inline media previews, only on Valentin's explicit request. Hidden inspection
  and necessary verification are allowed.

- Delegate independent local work to a faster, lower-cost subagent (for example
  `gpt-6-luna` when available) when the time or tokens saved justify startup and
  review. Pass only the relevant context, file scope and acceptance check.
  Give parallel writers separate scopes. The lead agent owns risk decisions,
  integration and final verification. Do one-step tasks directly unless
  Valentin explicitly asks for delegation.

Read each reference when its trigger matches. For CODING_STANDARDS.md and
WORKFLOWS.md, read the matching section through the next heading of the same
or higher level. Follow further references only for matching triggers.

Absolute paths are local dependencies on Valentin's Mac, not checkout files.

| Trigger | Read or apply |
| --- | --- |
| Code changes or review, user-facing copy, interface work, browser use, phone previews, indexed-code exploration, shared-host configuration | `/Users/valentinbarko/.codex/agent-instructions/CODING_STANDARDS.md` |
| Multi-step work | `/Users/valentinbarko/.codex/agent-instructions/WORKFLOWS.md` — Completion |
| PR creation, release/cleanup or release status, “сделай пр”, “закрой”, or “заверши задачу” | `/Users/valentinbarko/.codex/agent-instructions/WORKFLOWS.md` — Release |
| Document, spreadsheet, presentation, or other usable artifact | `/Users/valentinbarko/.codex/agent-instructions/WORKFLOWS.md` — Artifacts |
| Durable preferences, project direction, active commitments, life/career/money/business/work/travel/relocation advice, or owned-project evaluation | `/Users/valentinbarko/.codex/agent-instructions/WORKFLOWS.md` — Memory and advice |
| Factual correction, disputed recommendation, optional MCP, or Codex/tool configuration | `/Users/valentinbarko/.codex/agent-instructions/WORKFLOWS.md` — Evidence and tools |
| Public indexable pages or search visibility | `/Users/valentinbarko/.codex/skills/seo-playbook/SKILL.md` |
| Marketing plans, new marketing copy, or substantial marketing restructuring | `/Users/valentinbarko/.codex/skills/valentin-content-marketing/SKILL.md` |
| Changed public Russian copy | `/Users/valentinbarko/.codex/skills/russian-typography/SKILL.md`, after meaning, facts, and voice are settled |
