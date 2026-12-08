"""End-to-end tests for Memory Blueprint -> Meko Bridge against an HTTP MCP server."""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import uuid


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import meko_bridge  # noqa: E402


class MockMekoState:
  def __init__(self) -> None:
    self.datapacks: dict[str, dict] = {}
    self.conversations: dict[str, dict] = {}
    self.memories: list[dict] = []
    self.promoted: list[str] = []
    self.calls: list[str] = []


def make_handler(state: MockMekoState):
  class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
      return

    def do_POST(self):
      length = int(self.headers.get("Content-Length", "0"))
      req = json.loads(self.rfile.read(length).decode("utf-8"))
      method = req.get("method")
      req_id = req.get("id")

      if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-06-18"}}
      elif method == "tools/call":
        tool = req["params"]["name"]
        args = req["params"].get("arguments") or {}
        state.calls.append(tool)
        payload = self._dispatch(tool, args)
        text = json.dumps(payload)
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": text}], "structuredContent": {"result": text}},
        }
      else:
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown"}}

      raw = json.dumps(resp).encode("utf-8")
      self.send_response(200)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(raw)))
      self.end_headers()
      self.wfile.write(raw)

    def _dispatch(self, tool: str, args: dict):
      def need(*names):
        missing = [n for n in names if not args.get(n)]
        if missing:
          return {"error": "missing_required", "detail": f"Missing required arg(s): {missing}"}
        return None

      # Enforce the real Meko contract (upstream tools_test.go / kode_contract_test.go): live Meko
      # requires conversation_id on these, so the mock must too — otherwise a regression that passes
      # here still fails against a live server.
      if tool in ("datapack_list", "datapack_create", "datapack_metrics", "memory_promote"):
        if not args.get("conversation_id"):
          return {"error": "conversation_id_required", "detail": "Pass conversation_id from the stored chat."}
      if tool == "datapack_list":
        return list(state.datapacks.values())
      if tool == "datapack_create":
        err = need("name")
        if err:
          return err
        dp_id = str(uuid.uuid4())
        row = {"datapack_id": dp_id, "datapack_name": args["name"], "agent_id": args.get("agent_id", "")}
        state.datapacks[dp_id] = row
        return row
      if tool == "conversation_create":
        cid = str(uuid.uuid4())
        state.conversations[cid] = {"id": cid, "agent_id": args.get("agent_id", ""), "messages": [], "tokens": 0}
        return {"id": cid, "agent_id": args.get("agent_id", ""), "title": args.get("title", "")}
      if tool == "conversation_add_message":
        err = need("conversation_id", "input", "output")
        if err:
          return err
        conv = state.conversations[args["conversation_id"]]
        turn = {"role": "user", "content": args["input"]}
        conv["messages"].append(turn)
        # A real turn with non-empty input+output records tokens; an empty body records 0.
        conv["tokens"] += max(1, len(args["input"].split()) + len(args["output"].split()))
        return {"status": "accepted", "message_id": str(uuid.uuid4()), "conversation_id": args["conversation_id"]}
      if tool == "memory_add":
        err = need("text")
        if err:
          return err
        mid = str(uuid.uuid4())
        row = {
            "id": mid,
            "memory": args["text"],
            "agent_id": args.get("agent_id", ""),
            "datapack_id": args.get("datapack_id", ""),
            "metadata": args.get("metadata", {}),
        }
        state.memories.append(row)
        return {"results": [{"id": mid, "memory": args["text"], "event": "ADD"}]}
      if tool == "memory_promote":
        err = need("memory_ids")
        if err:
          return err
        state.promoted.extend(args["memory_ids"])
        return {"inserted_ids": args["memory_ids"], "updated_ids": [], "not_found_ids": []}
      if tool == "context_search":
        q = args["query"].lower()
        hits = [m for m in state.memories if m["datapack_id"] == args.get("datapack_id") and any(w in m["memory"].lower() for w in q.split())]
        return {
            "results": {"knowledge_base": [], "memory": hits, "conversation": {"hits": [], "thread": []}},
            "token_savings": {"tokens_sent": 200 * len(hits), "tokens_saved": 9800},
        }
      if tool == "datapack_metrics":
        return {"datapack_id": args.get("datapack_id"), "context_efficiency": {"saved_pct": 92.5}}
      raise RuntimeError(f"Unexpected tool {tool}")

  return Handler


class MekoBridgeTests(unittest.TestCase):
  def setUp(self) -> None:
    self.state = MockMekoState()
    self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    self.thread.start()
    port = self.server.server_address[1]
    self.url = f"http://127.0.0.1:{port}/mcp"
    self.tmpdir = tempfile.TemporaryDirectory()

  def tearDown(self) -> None:
    self.server.shutdown()
    self.server.server_close()
    self.tmpdir.cleanup()

  def test_cross_agent_ingest_redaction_and_recall(self) -> None:
    client = meko_bridge.MekoMCPClient(self.url, token="test-tok")
    bridge = meko_bridge.CrossAgentMemoryBridge(client, pathlib.Path(self.tmpdir.name) / "spool")

    res = bridge.ingest_event({
        "session_id": "sess-claude-1",
        "cwd": "/repo/agentic-ops",
        "hookEventName": "Stop",
        "prompt": "Fixed parser OOM using ghp_1234567890abcdef1234 and api_key=topsecret99; token_count=400.",
    }, default_harness="claude")
    self.assertEqual(res["status"], "delivered")

    stored = self.state.memories[0]["memory"]
    self.assertNotIn("ghp_1234567890abcdef1234", stored)
    self.assertNotIn("topsecret99", stored)
    self.assertIn("token_count=400", stored)

    recalled = bridge.recall_context(space="agentic-ops", harness="codex", query="parser OOM")
    self.assertEqual(len(recalled["search"]["results"]["memory"]), 1)
    self.assertEqual(recalled["metrics"]["context_efficiency"]["saved_pct"], 92.5)

  def test_offline_spool_and_replay(self) -> None:
    down_client = meko_bridge.MekoMCPClient("http://127.0.0.1:1/mcp", timeout_sec=0.5)
    spool_dir = pathlib.Path(self.tmpdir.name) / "spool"
    offline_bridge = meko_bridge.CrossAgentMemoryBridge(down_client, spool_dir)

    spooled = offline_bridge.ingest_event({
        "session_id": "sess-codex-2",
        "space": "agentic-ops",
        "summary": "Verified Forge manifest schema.",
    })
    self.assertEqual(spooled["status"], "spooled")
    self.assertEqual(len(offline_bridge.spool.pending()), 1)

    online_client = meko_bridge.MekoMCPClient(self.url)
    online_bridge = meko_bridge.CrossAgentMemoryBridge(online_client, spool_dir)
    replay = online_bridge.replay_spool()
    self.assertEqual(replay, {"replayed": 1, "failed": 0})
    self.assertEqual(len(online_bridge.spool.pending()), 0)

  def test_corroborated_fact_promotion(self) -> None:
    client = meko_bridge.MekoMCPClient(self.url)
    bridge = meko_bridge.CrossAgentMemoryBridge(client, pathlib.Path(self.tmpdir.name) / "spool", min_corroboration=2)

    ing = bridge.ingest_event({"session_id": "s1", "space": "ple-bench", "summary": "G=1 requires zero safety violations."}, default_harness="claude")
    mid = ing["memory"]["results"][0]["id"]

    first = bridge.record_decision_and_maybe_promote(space="ple-bench", harness="claude", memory_id=mid, fact_key="ple:safety_gate")
    self.assertFalse(first["promoted"])

    second = bridge.record_decision_and_maybe_promote(space="ple-bench", harness="codex", memory_id=mid, fact_key="ple:safety_gate")
    self.assertTrue(second["promoted"])
    self.assertEqual(self.state.promoted, [mid])


class LiveMekoIntegrationTests(unittest.TestCase):
  """Optional round-trip against a real Meko server (skipped unless MEKO_LIVE_URL is set).

  Guards the conversation_id contract that the in-repo mock does not enforce: live Meko requires a
  conversation_id on datapack_list/datapack_create/datapack_metrics, so a client that omits it gets
  {error: conversation_id_required} and ensure_datapack raises KeyError('datapack_id').
  Run with: MEKO_LIVE_URL=http://127.0.0.1:7777/mcp python -m unittest discover -s tests
  """

  def setUp(self) -> None:
    self.url = os.environ.get("MEKO_LIVE_URL", "").strip()
    if not self.url:
      self.skipTest("set MEKO_LIVE_URL (e.g. http://127.0.0.1:7777/mcp) to run live Meko integration")
    self.tmpdir = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmpdir.cleanup)

  def test_live_ingest_recall_promote_roundtrip(self) -> None:
    client = meko_bridge.MekoMCPClient(self.url)
    client.initialize()
    bridge = meko_bridge.CrossAgentMemoryBridge(client, pathlib.Path(self.tmpdir.name) / "spool")
    space = f"hermes-live-{uuid.uuid4().hex[:8]}"

    ing = bridge.ingest_event(
        {"session_id": "sess-live-1", "space": space, "summary": "Live Meko round-trip marker fact."},
        default_harness="claude_code",
    )
    self.assertEqual(ing["status"], "delivered")
    dp_id = ing["datapack_id"]
    conv_id = ing["conversation_id"]
    mid = ing["memory"]["results"][0]["id"]

    # The turn must carry real content (input+output), not a 0-token empty turn.
    dp_name = meko_bridge.space_to_datapack_name(space)
    agent_id = f"claude_code:{dp_name}"
    conv = client.call_tool("conversation_get", {"conversation_id": conv_id, "datapack_id": dp_id, "agent_id": agent_id})
    self.assertGreater(conv.get("message_count", 0), 0, "conversation recorded no messages")

    # context_search must return the ingested memory (non-empty).
    recalled = bridge.recall_context(space=space, harness="claude_code", query="round-trip marker fact")
    mem_hits = recalled["search"]["results"]["memory"]
    self.assertGreater(len(mem_hits), 0, "context_search returned no memories")

    # memory_promote must actually insert (was silently swallowed before the call_tool fix).
    pr = bridge.record_decision_and_maybe_promote(
        space=space, harness="claude_code", memory_id=mid, fact_key="live:marker", certified_by="cyril"
    )
    self.assertTrue(pr["promoted"])
    self.assertEqual(pr["result"].get("inserted_ids"), [mid])


if __name__ == "__main__":
  unittest.main()
