"""PostgreSQL Agent Memory Blueprint -> Yugabyte Meko Adapter & Migration Sync.

Bridges Cyril Blyseth's production `agent-memory-blueprint` PostgreSQL/pgvector
schema (`agent_memory_events`, `agent_memory_certifications`, `agent_memory_spaces`)
directly into Meko datapacks so existing local PostgreSQL history and live dual-sink
enterprise environments preserve space isolation, secret redaction, idempotency,
and human-certified knowledge promotion.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from dataclasses import dataclass, field
from typing import Any, Iterable

from .meko_bridge import CrossAgentMemoryBridge, redact_text, space_to_datapack_name


@dataclass(frozen=True)
class BlueprintEventRecord:
  """Canonical representation of an `agent_memory_events` row (+ certification flag)."""

  event_uid: str
  agent: str
  event_type: str
  space: str
  session_id: str
  content: str
  memory_kind: str = "observation"
  tags: tuple[str, ...] = ()
  certified_by: str | None = None
  metadata: dict[str, Any] = field(default_factory=dict)

  @classmethod
  def from_dict(cls, row: dict[str, Any]) -> "BlueprintEventRecord":
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
      try:
        meta = json.loads(meta)
      except json.JSONDecodeError:
        meta = {"raw_metadata": meta}
    tags = tuple(str(t) for t in (row.get("tags") or ()))
    cert = row.get("certified_by")
    return cls(
        event_uid=str(row.get("event_uid") or row.get("id") or ""),
        agent=str(row.get("agent") or "codex"),
        event_type=str(row.get("event_type") or "note"),
        space=str(row.get("space") or "workspace"),
        session_id=str(row.get("session_id") or f"pg-sync-{row.get('id', '0')}"),
        content=redact_text(str(row.get("content") or "")),
        memory_kind=str(row.get("memory_kind") or "observation"),
        tags=tags,
        certified_by=str(cert) if cert else None,
        metadata=dict(meta),
    )


def load_jsonl_records(path: pathlib.Path) -> list[BlueprintEventRecord]:
  """Loads Blueprint event records from a JSONL export file."""
  out: list[BlueprintEventRecord] = []
  for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if not stripped:
      continue
    out.append(BlueprintEventRecord.from_dict(json.loads(stripped)))
  return out


PG_BLUEPRINT_QUERY = """
SELECT
  e.event_uid,
  e.agent,
  e.event_type,
  e.space,
  e.session_id,
  e.content,
  e.memory_kind,
  e.tags,
  e.metadata,
  c.certified_by
FROM agent_memory_events e
LEFT JOIN agent_memory_certifications c
  ON c.event_id = e.id AND c.revoked_at IS NULL
WHERE ($1::text = '' OR e.space = $1)
ORDER BY e.created_at ASC, e.id ASC
LIMIT $2
"""


async def fetch_postgres_records_async(dsn: str, *, space: str = "", limit: int = 200) -> list[BlueprintEventRecord]:
  """Reads records lazily from a PostgreSQL/pgvector `agent_memory` instance using asyncpg."""
  try:
    import asyncpg  # type: ignore[import-not-found]
  except ImportError as exc:
    raise RuntimeError("asyncpg is required for live PostgreSQL sync (`pip install asyncpg`).") from exc

  conn = await asyncpg.connect(dsn, timeout=5.0)
  try:
    rows = await conn.fetch(PG_BLUEPRINT_QUERY, space, max(1, min(limit, 5000)))
    return [BlueprintEventRecord.from_dict(dict(r)) for r in rows]
  finally:
    await conn.close()


def fetch_postgres_records(dsn: str, *, space: str = "", limit: int = 200) -> list[BlueprintEventRecord]:
  """Synchronous wrapper around `fetch_postgres_records_async`."""
  return asyncio.run(fetch_postgres_records_async(dsn, space=space, limit=limit))


def sync_records_to_meko(
    records: Iterable[BlueprintEventRecord],
    bridge: CrossAgentMemoryBridge,
    *,
    project_name: str | None = None,
    folder_name: str = "pg-blueprint-sync",
    dry_run: bool = False,
) -> dict[str, Any]:
  """Replays PostgreSQL Blueprint events into Meko datapacks with idempotent seeds and cert promotions."""
  record_list = list(records)
  synced = 0
  promoted = 0
  spooled = 0
  datapacks_touched: set[str] = set()

  if project_name and not dry_run:
    spaces = sorted({r.space for r in record_list})
    for sp in spaces:
      bridge.ensure_project_space(project_name=project_name, folder_name=folder_name, space=sp, harness="pg_sync")

  for rec in record_list:
    dp_name = space_to_datapack_name(rec.space)
    datapacks_touched.add(dp_name)
    if dry_run:
      synced += 1
      if rec.certified_by:
        promoted += 1
      continue

    ing = bridge.ingest_event(
        {
            "event_uid": rec.event_uid,
            "harness": rec.agent.lower(),
            "space": rec.space,
            "session_id": rec.session_id,
            "hook_event_name": rec.event_type,
            "memory_kind": rec.memory_kind,
            "tags": list(rec.tags),
            "content": rec.content,
            "metadata": {**rec.metadata, "pg_source": "agent_memory_events", "pg_event_uid": rec.event_uid},
        },
        default_harness=rec.agent.lower(),
    )
    if ing.get("status") == "delivered":
      synced += 1
      if rec.certified_by:
        mem_rows = (ing.get("memory") or {}).get("results") or []
        if mem_rows:
          mid = str(mem_rows[0]["id"])
          pr = bridge.record_decision_and_maybe_promote(
              space=rec.space,
              harness=rec.agent.lower(),
              memory_id=mid,
              fact_key=f"pg-cert:{rec.event_uid}",
              certified_by=rec.certified_by,
          )
          if pr.get("promoted"):
            promoted += 1
    else:
      spooled += 1

  return {
      "dry_run": dry_run,
      "total_records": len(record_list),
      "synced": synced,
      "spooled": spooled,
      "promoted": promoted,
      "datapacks": sorted(datapacks_touched),
  }
