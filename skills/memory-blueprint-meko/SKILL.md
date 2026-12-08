---
name: memory-blueprint-meko
description: Shared multi-agent ADLC memory contract backed by Yugabyte Meko + agent-memory-blueprint hooks. Use before starting design, coding, review, or merge across Claude Code, Codex CLI, Hermes, Cursor, or Antigravity so every agent reads and writes one governed datapack.
---

# Memory Blueprint -> Meko (Shared ADLC Agent Skill)

## Operating Rules (One Memory, Every Coding Agent)

1. **Recall before writing code:** Call `src/cli.py recall --space <space> --harness <harness> --query "<task>"` (or MCP `context_search`) before editing files. Search the Knowledge Base (`knowledgebase_search`) for ADRs and style guides first.
2. **Distinguish failed search from empty:** If Meko returns an error envelope or connection error, report `unknown` and abstain — never claim "no standards exist".
3. **Zero secret leakage:** Pipe hook events through `hooks/meko_spool_hook.py` (`python -I -S`) or `normalize_hook_event()` so JWTs, PEM keys, bearer headers, URL passwords, and `*_token` fields are scrubbed before leaving the workstation.
4. **Corroborate before promoting:** Private observations stay personal memories until either:
   - a second coding agent (`>= 2` harnesses) confirms the invariant via `promote`, or
   - a human explicitly certifies the decision (`--certified-by <name>`).
5. **Verify artifacts by SHA-256:** When sharing design specs, diffs, or review reports via `artifact_put`, always read back via `artifact_get` and verify matching `content_hash`.
6. **Codebase is ground truth:** Memory and Meko guide architectural decisions; always verify current files and live test results before claiming completion.
