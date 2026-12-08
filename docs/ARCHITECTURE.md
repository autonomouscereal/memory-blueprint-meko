# Architecture: Memory Blueprint -> Yugabyte Meko

## Overview
**Memory Blueprint -> Meko** connects the fail-open multi-harness hook pipeline from Cyril Blyseth's production PostgreSQL `agent-memory-blueprint` (`agent_memory.py` + `agent_memory_hook.py` — running since May 2026 across 1.88M+ events and 2,137 project spaces) onto **Yugabyte Meko's** unified `/mcp` context engine (`Meko 1.20261207.0` / Meko Cloud).

## End-to-End Flow

```
  Claude Code ──┐
  Codex CLI   ──┼─> hooks/meko_spool_hook.py (python -I -S, atomic logs/inbox/*.hook, exit 0)
  Hermes      ──┤         │
  Cursor/Kiro ──┘         v
                   hooks/meko_writer.py (warm queue drainer + retries -> logs/pending)
                          │
                          v
                   src/meko_bridge.py (redact secrets + compact >12KB + deterministic seed)
                          │
      ┌───────────────────┼───────────────────┬────────────────────┐
      v                   v                   v                    v
Meko Project/Space   Knowledge Base      Memories + Learn     Artifacts (SHA-256)
(project_create /   (ADR upload +        (memory_add +        (artifact_put +
 datapack_create)    poll completed)     corroborated promote) artifact_get verify)
                          ^
                          │
              src/pg_blueprint_adapter.py
         (PostgreSQL/pgvector schema + JSONL sync)
```

## Alignment With Meko Operating Contracts
1. **Failure vs Empty Search**: Tool errors (`{"error": ...}`, `isError: true`, HTTP failures) raise explicit errors rather than returning false empty results; `recall_context` supports configurable abstention (`--abstain-below`).
2. **Complete Paging**: `list_all_memories()` pages `memory_get_all` through `total_pages` for both personal and `promoted=True` collective memory.
3. **Breadth vs Reader Budget**: Retrieves up to 25 candidates and slices the top 10 highest-scoring evidence items into the reader context.
4. **Verified Writes & Space Isolation**:
   - Projects/spaces map cleanly into dedicated Meko projects, folders, and isolated datapacks.
   - Artifacts verify matching local SHA-256 on `artifact_put` and re-fetch byte-for-byte via `artifact_get`.
   - Knowledge Base documents poll `knowledgebase_document_status` until `state == "completed"`.
   - Hook events compute deterministic `seed` hashes so retries never duplicate conversation turns.
