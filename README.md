# Memory Blueprint -> Meko (Yugabyte ContextCon: Remember Everything)

**Track:** One Memory, Every Coding Agent
**Architecture:** Adapts Cyril Blyseth's **agent-memory-blueprint** patterns (multi-harness hook normalization, structured secret redaction, atomic offline spooling, and corroborated/certified fact promotion) onto **Yugabyte Meko**'s `/mcp` context engine and governed datapacks.

## What Is Built
- `src/meko_bridge.py`:
  - `MekoMCPClient`: Streamable HTTP JSON-RPC client for Meko Cloud (`https://mcp.mekodata.ai/mcp`) or self-hosted Meko (`http://127.0.0.1:7777/mcp`).
  - `normalize_hook_event` + `redact_payload`: Normalizes Claude Code, Codex CLI, Cursor, and Antigravity hook payloads while stripping tokens/JWTs/private keys/passwords before transmission.
  - `SpoolQueue` + `CrossAgentMemoryBridge`: Atomically spools events on disk during Meko outages, replays them cleanly, maps workspace spaces to Meko datapacks, and promotes corroborated decisions (`memory_promote`) once confirmed across agents or certified by a human.
- `tests/test_meko_bridge.py`: End-to-end HTTP MCP mock test suite covering cross-agent recall, secret redaction, offline spool replay, and corroborated promotion.

## Platform Note
Per `../meko/README.md`, native `meko` server binaries support **Linux (x64/arm64)** and **Apple Silicon macOS** (not native Windows). On Windows, run `npx @yugabytedb/meko-mcp` against **Meko Cloud**, or host the `meko` binary on the Linux AI server (`192.168.50.222`).

## Run Tests
```bash
python -m unittest discover -s tests -v
```
