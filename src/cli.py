"""Unified CLI for Memory Blueprint -> Meko (ingest, recall, promote, KB, artifacts, PG sync, status)."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any

from .meko_bridge import CrossAgentMemoryBridge, DEFAULT_MCP_URL, MekoMCPClient, redact_payload, space_to_datapack_name
from .pg_blueprint_adapter import fetch_postgres_records, load_jsonl_records, sync_records_to_meko


def _make_bridge(args: argparse.Namespace) -> CrossAgentMemoryBridge:
  client = MekoMCPClient(endpoint_url=args.endpoint, token=args.token, timeout_sec=args.timeout)
  return CrossAgentMemoryBridge(client, pathlib.Path(args.spool_dir), min_corroboration=args.min_corroboration)


def _out(payload: Any, as_json: bool) -> None:
  if as_json:
    print(json.dumps(redact_payload(payload), indent=2, ensure_ascii=False))
  else:
    print(json.dumps(redact_payload(payload), ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(prog="memory-blueprint-meko", description="Shared cross-agent memory on Yugabyte Meko")
  parser.add_argument("--endpoint", default=os.getenv("MEKO_MCP_URL", os.getenv("MEKO_LIVE_URL", DEFAULT_MCP_URL)))
  parser.add_argument("--token", default=os.getenv("MEKO_API_KEY", os.getenv("MEKO_TOKEN", "")))
  parser.add_argument("--spool-dir", default=os.getenv("MEKO_SPOOL_DIR", str(pathlib.Path("logs") / "pending")))
  parser.add_argument("--timeout", type=float, default=15.0)
  parser.add_argument("--min-corroboration", type=int, default=2)
  parser.add_argument("--json", action="store_true", dest="as_json")

  sub = parser.add_subparsers(dest="command", required=True)

  p_ing = sub.add_parser("ingest", help="Normalize, redact, and deliver (or spool) an agent hook event")
  p_ing.add_argument("--harness", default="codex")
  p_ing.add_argument("--space", default="")
  p_ing.add_argument("--session-id", default="")
  p_ing.add_argument("--event-type", default="Stop")
  p_ing.add_argument("--content", default="")
  p_ing.add_argument("--stdin", action="store_true", help="Read JSON hook payload from stdin")

  p_rec = sub.add_parser("recall", help="Query unified Meko context (memories + KB + conversations)")
  p_rec.add_argument("--space", required=True)
  p_rec.add_argument("--harness", default="codex")
  p_rec.add_argument("--query", required=True)
  p_rec.add_argument("--limit", type=int, default=25)
  p_rec.add_argument("--top-k", type=int, default=10)
  p_rec.add_argument("--abstain-below", type=float, default=0.18)

  p_prom = sub.add_parser("promote", help="Corroborate or certify a decision into shared Meko knowledge")
  p_prom.add_argument("--space", required=True)
  p_prom.add_argument("--harness", required=True)
  p_prom.add_argument("--memory-id", required=True)
  p_prom.add_argument("--fact-key", required=True)
  p_prom.add_argument("--certified-by", default=None)

  p_kbu = sub.add_parser("kb-upload", help="Upload a Markdown/ADR/doc file to the datapack knowledge base")
  p_kbu.add_argument("--space", required=True)
  p_kbu.add_argument("--harness", default="claude_code")
  p_kbu.add_argument("--file", required=True)

  p_art_put = sub.add_parser("artifact-put", help="Upload and SHA-256 verify an artifact via artifact_put + artifact_get")
  p_art_put.add_argument("--space", required=True)
  p_art_put.add_argument("--harness", default="claude_code")
  p_art_put.add_argument("--file", required=True)
  p_art_put.add_argument("--content-type", default="text/markdown")

  p_pg = sub.add_parser("pg-sync", help="Sync agent-memory-blueprint PostgreSQL rows or JSONL export into Meko")
  p_pg.add_argument("--jsonl", default="", help="Path to JSONL dump matching agent_memory_events")
  p_pg.add_argument("--pg-dsn", default="", help="Live PostgreSQL DSN (requires asyncpg)")
  p_pg.add_argument("--space", default="")
  p_pg.add_argument("--project-name", default="")
  p_pg.add_argument("--limit", type=int, default=200)
  p_pg.add_argument("--dry-run", action="store_true")

  sub.add_parser("replay-spool", help="Flush spooled offline events to Meko")

  p_st = sub.add_parser("status", help="Inspect spool queue + datapack describe & metrics")
  p_st.add_argument("--space", default="workspace")
  p_st.add_argument("--harness", default="codex")

  return parser


def main(argv: list[str] | None = None) -> int:
  args = build_parser().parse_args(argv)
  bridge = _make_bridge(args)

  if args.command == "ingest":
    raw: dict[str, Any]
    if args.stdin and not sys.stdin.isatty():
      text = sys.stdin.read().strip()
      raw = json.loads(text) if text else {}
    else:
      raw = {
          "harness": args.harness,
          "hook_event_name": args.event_type,
          "content": args.content or args.event_type,
      }
    if args.space:
      raw["space"] = args.space
    if args.session_id:
      raw["session_id"] = args.session_id
    res = bridge.ingest_event(raw, default_harness=args.harness)
    _out(res, args.as_json)
    return 0

  if args.command == "recall":
    res = bridge.recall_context(
        space=args.space,
        harness=args.harness,
        query=args.query,
        limit=args.limit,
        top_k=args.top_k,
        abstain_below=args.abstain_below,
    )
    _out(res, args.as_json)
    return 0

  if args.command == "promote":
    res = bridge.record_decision_and_maybe_promote(
        space=args.space,
        harness=args.harness,
        memory_id=args.memory_id,
        fact_key=args.fact_key,
        certified_by=args.certified_by,
    )
    _out(res, args.as_json)
    return 0

  if args.command == "kb-upload":
    fp = pathlib.Path(args.file)
    res = bridge.publish_knowledge_doc(
        space=args.space,
        harness=args.harness,
        filename=fp.name,
        content=fp.read_bytes(),
    )
    _out(res, args.as_json)
    return 0

  if args.command == "artifact-put":
    fp = pathlib.Path(args.file)
    res = bridge.save_verified_artifact(
        space=args.space,
        harness=args.harness,
        filename=fp.name,
        content=fp.read_bytes(),
        content_type=args.content_type,
    )
    _out(res, args.as_json)
    return 0

  if args.command == "pg-sync":
    if args.jsonl:
      records = load_jsonl_records(pathlib.Path(args.jsonl))
      if args.space:
        records = [r for r in records if r.space == args.space]
    elif args.pg_dsn:
      records = fetch_postgres_records(args.pg_dsn, space=args.space, limit=args.limit)
    else:
      raise SystemExit("Pass either --jsonl or --pg-dsn to pg-sync")
    res = sync_records_to_meko(
        records,
        bridge,
        project_name=args.project_name or None,
        dry_run=args.dry_run,
    )
    _out(res, args.as_json)
    return 0

  if args.command == "replay-spool":
    _out(bridge.replay_spool(), args.as_json)
    return 0

  if args.command == "status":
    dp_name = space_to_datapack_name(args.space)
    agent_id = f"{args.harness}:{dp_name}"
    pending = len(bridge.spool.pending())
    payload: dict[str, Any] = {"space": args.space, "datapack_name": dp_name, "pending_spool": pending}
    try:
      conv_id = bridge.client.bootstrap_conversation_id(agent_id)
      dp_id = bridge.client.ensure_datapack(dp_name, agent_id)
      payload["datapack_id"] = dp_id
      payload["describe"] = bridge.client.call_tool("datapack_describe", {"datapack_id": dp_id, "include_status": True, "conversation_id": conv_id})
      payload["metrics"] = bridge.client.call_tool("datapack_metrics", {"datapack_id": dp_id, "conversation_id": conv_id})
      payload["meko_reachable"] = True
    except Exception as exc:
      payload["meko_reachable"] = False
      payload["error"] = str(exc)
    _out(payload, args.as_json)
    return 0

  return 1


if __name__ == "__main__":
  raise SystemExit(main())
