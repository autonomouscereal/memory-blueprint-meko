#!/usr/bin/env python3
"""Warm inbox drainer and writer for Memory Blueprint -> Meko.

Consumes `.hook` envelopes written by `meko_spool_hook.py`, normalizes & redacts
them via `src.meko_bridge`, delivers them to Meko MCP, and isolates repeated or
corrupt entries after bounded retries without losing events.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
  sys.path.insert(0, str(ROOT))

from src.meko_bridge import CrossAgentMemoryBridge, DEFAULT_MCP_URL, MekoMCPClient  # noqa: E402


MAX_ATTEMPTS = 3


def drain_inbox_once(
    bridge: CrossAgentMemoryBridge,
    *,
    inbox_dir: pathlib.Path,
) -> dict[str, int]:
  """Drains all valid `.hook` files from `inbox_dir`, returning counters."""
  inbox_dir.mkdir(parents=True, exist_ok=True)
  bad_dir = inbox_dir / "bad"
  bad_dir.mkdir(parents=True, exist_ok=True)
  delivered = 0
  spooled_pending = 0
  retried = 0
  quarantined = 0

  # Replay previously spooled outage events before processing new arrivals.
  replayed = bridge.replay_spool()

  for path in sorted(inbox_dir.glob("*.hook")):
    try:
      envelope: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
      path.replace(bad_dir / path.name)
      quarantined += 1
      continue

    payload = envelope.get("payload")
    raw_event: dict[str, Any] = dict(payload) if isinstance(payload, dict) else {"content": str(payload or "")}
    raw_event.setdefault("harness", envelope.get("harness") or "codex")
    raw_event.setdefault("hook_event_name", envelope.get("event") or "Stop")
    if envelope.get("space") and "space" not in raw_event:
      raw_event["space"] = envelope["space"]
    if envelope.get("session_id") and "session_id" not in raw_event:
      raw_event["session_id"] = envelope["session_id"]
    if envelope.get("cwd") and "cwd" not in raw_event:
      raw_event["cwd"] = envelope["cwd"]

    res = bridge.ingest_event(raw_event, default_harness=str(raw_event["harness"]))
    if res.get("status") == "delivered":
      path.unlink(missing_ok=True)
      delivered += 1
      continue

    attempts = int(envelope.get("attempts") or 0) + 1
    envelope["attempts"] = attempts
    envelope["last_error"] = res.get("error", "")
    if attempts >= MAX_ATTEMPTS:
      # Already preserved atomically inside `bridge.spool` (`logs/pending/`).
      path.unlink(missing_ok=True)
      spooled_pending += 1
    else:
      tmp = path.with_suffix(".tmp")
      tmp.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
      tmp.replace(path)
      retried += 1

  heartbeat = inbox_dir.parent / "writer.heartbeat.json"
  heartbeat.write_text(
      json.dumps({
          "pid": os.getpid(),
          "updated_at": round(time.time(), 3),
          "delivered": delivered,
          "replayed": replayed["replayed"],
          "spooled_pending": spooled_pending,
          "retried": retried,
          "quarantined": quarantined,
      }, indent=2),
      encoding="utf-8",
  )
  return {
      "delivered": delivered,
      "replayed": replayed["replayed"],
      "spooled_pending": spooled_pending,
      "retried": retried,
      "quarantined": quarantined,
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Drain Meko spool hook inbox and deliver to Meko MCP")
  parser.add_argument("--endpoint", default=os.getenv("MEKO_MCP_URL", os.getenv("MEKO_LIVE_URL", DEFAULT_MCP_URL)))
  parser.add_argument("--token", default=os.getenv("MEKO_API_KEY", os.getenv("MEKO_TOKEN", "")))
  parser.add_argument("--inbox-dir", default=str(ROOT / "logs" / "inbox"))
  parser.add_argument("--spool-dir", default=str(ROOT / "logs" / "pending"))
  parser.add_argument("--drain-inbox", action="store_true")
  args = parser.parse_args(argv)

  inbox_dir = pathlib.Path(args.inbox_dir)
  lock_file = inbox_dir.parent / "writer.lock"
  lock_file.parent.mkdir(parents=True, exist_ok=True)
  lock_file.write_text(str(os.getpid()), encoding="utf-8")
  try:
    client = MekoMCPClient(endpoint_url=args.endpoint, token=args.token)
    bridge = CrossAgentMemoryBridge(client, pathlib.Path(args.spool_dir))
    summary = drain_inbox_once(bridge, inbox_dir=inbox_dir)
    print(json.dumps(summary))
  finally:
    lock_file.unlink(missing_ok=True)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
