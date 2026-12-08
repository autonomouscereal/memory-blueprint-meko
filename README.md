# Memory Blueprint -> Yugabyte Meko (`ContextCon: One Memory, Every Coding Agent`)

Adaptable, fail-open coding-agent memory layer connecting Cyril Blyseth's production PostgreSQL/pgvector [`agent-memory-blueprint`](https://github.com/autonomouscereal/agent-memory-blueprint) harness architecture (Claude Code, Codex CLI, Hermes, Cursor, Antigravity) onto **Yugabyte Meko**'s unified `/mcp` context engine.

## ContextCon Feature Coverage
- **Projects, Folders & Datapacks**: Organizes workspaces into isolated Meko project folders (`project_create`, `project_folder_create`, `datapack_create`, `project_add_datapack`, `project_stats`).
- **Knowledge Base (ADRs & Style Guides)**: Uploads team architecture standards (`docs/standards/ADR-001-billing-idempotency.md`) via `knowledgebase_upload_document`, polls `knowledgebase_document_status` until `completed`, and retrieves them via `knowledgebase_search`.
- **Fast Stdlib-Only Multi-Agent Hooks**: `hooks/meko_spool_hook.py` runs safely under `python -I -S`, scrubs secrets (`SECRET_REGEXES` + `*_token`/`password` keys), atomically writes `logs/inbox/*.hook`, and dispatches to `hooks/meko_writer.py` without blocking any coding-agent harness (exits `0`).
- **Corroborated Learning (`memory_promote`)**: Personal agent memories remain isolated from shared team knowledge until either `>= 2` coding harnesses confirm the invariant or a human certifies it (`certified_by`).
- **Verified Artifacts (`artifact_put` + `artifact_get`)**: Checks SHA-256 hashes on write and verifies byte-for-byte round-trips on read.
- **PostgreSQL Blueprint Connector (`src/pg_blueprint_adapter.py`)**: Replays existing `agent_memory_events` + `agent_memory_certifications` from PostgreSQL (`--pg-dsn`) or JSONL exports (`--jsonl`) into Meko datapacks with idempotent `seed` deduplication.

## Quickstart

```bash
# 1. Run unit & end-to-end contract tests locally
python -m unittest discover -s tests -v

# 2. Run the 4-agent ADLC lifecycle demo + benchmark (mock mode)
python scripts/adlc_lifecycle_demo.py --mock

# 3. Run live against Meko MCP (self-hosted or Meko Cloud)
MEKO_LIVE_URL=http://127.0.0.1:7777/mcp python -m unittest discover -s tests -v
python scripts/adlc_lifecycle_demo.py --endpoint http://127.0.0.1:7777/mcp
```

## CLI (`src/cli.py`)
```bash
python -m src.cli --json ingest --harness claude_code --space billing-adlc --content "ADR-001: integer cents"
python -m src.cli --json recall --space billing-adlc --harness codex --query "billing cents idempotency"
python -m src.cli --json kb-upload --space billing-adlc --file docs/standards/ADR-001-billing-idempotency.md
python -m src.cli --json artifact-put --space billing-adlc --file README.md
python -m src.cli --json pg-sync --jsonl sample.jsonl --project-name ContextCon-ADLC
python -m src.cli --json status --space billing-adlc
```

## Hook Integration
See [hooks/harness_configs.json](hooks/harness_configs.json) for ready-to-merge hook entries for **Claude Code**, **Codex CLI**, **Hermes**, and **Cursor**, and [skills/memory-blueprint-meko/SKILL.md](skills/memory-blueprint-meko/SKILL.md) for agent recall instructions.

## Live ADLC Demo & Trace Explorer
Inspect captured cross-agent telemetry and token savings in [docs/index.html](docs/index.html) (loads `docs/data/demo_trace.json`; ready for GitHub Pages from `/docs`).
