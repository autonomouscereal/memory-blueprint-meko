"""End-to-end tests for Memory Blueprint -> Meko (mock contract server + optional live Meko)."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stdout


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import meko_bridge  # noqa: E402
from hooks import meko_spool_hook, meko_writer  # noqa: E402
from scripts import adlc_lifecycle_demo  # noqa: E402
from src import cli, pg_blueprint_adapter  # noqa: E402


class MockMekoState:
  def __init__(self) -> None:
    self.projects: dict[str, dict] = {}
    self.folders: dict[str, dict] = {}
    self.datapacks: dict[str, dict] = {}
    self.conversations: dict[str, dict] = {}
    self.memories: list[dict] = []
    self.promoted: list[str] = []
    self.artifacts: dict[tuple[str, str], dict] = {}
    self.knowledge_docs: dict[str, dict] = {}
    self.calls: list[str] = []


def make_handler(state: MockMekoState):
  class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
      return

    def do_POST(self):
      length = int(self.headers.get("Content-Length", "0"))
      body_bytes = self.rfile.read(length)

      if self.path.startswith("/api/v1/knowledge-uploads/"):
        key = self.path.split("/api/v1/knowledge-uploads/", 1)[1]
        if key in state.knowledge_docs:
          state.knowledge_docs[key]["state"] = "completed"
          state.knowledge_docs[key]["raw"] = body_bytes.decode("utf-8", errors="replace")
        self.send_response(204)
        self.end_headers()
        return

      req = json.loads(body_bytes.decode("utf-8"))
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

      # Enforce real Meko contract (upstream kode_contract_test.go / memories.go / projects.go).
      if tool in ("datapack_list", "datapack_create", "datapack_metrics", "datapack_describe", "memory_promote", "project_list", "project_create", "project_describe", "project_stats", "project_folder_create", "project_add_datapack"):
        if not args.get("conversation_id"):
          return {"error": "conversation_id_required", "detail": "Pass conversation_id from the stored chat."}

      if tool == "project_list":
        return list(state.projects.values())
      if tool == "project_create":
        err = need("project_name")
        if err:
          return err
        pid = str(uuid.uuid4())
        proj = {"project_id": pid, "project_name": args["project_name"], "description": args.get("description", ""), "folders": []}
        for fname in (args.get("folders") or []):
          fid = str(uuid.uuid4())
          fld = {"folder_id": fid, "folder_name": fname, "project_id": pid, "datapacks": []}
          state.folders[fid] = fld
          proj["folders"].append(fld)
        state.projects[pid] = proj
        return proj
      if tool == "project_describe":
        err = need("project_id")
        return err or state.projects[args["project_id"]]
      if tool == "project_folder_create":
        err = need("project_id", "folder_name")
        if err:
          return err
        fid = str(uuid.uuid4())
        fld = {"folder_id": fid, "folder_name": args["folder_name"], "project_id": args["project_id"], "datapacks": []}
        state.folders[fid] = fld
        state.projects[args["project_id"]]["folders"].append(fld)
        return fld
      if tool == "project_add_datapack":
        err = need("datapack_id", "folder_id")
        if err:
          return err
        dp = state.datapacks[args["datapack_id"]]
        dp["folder_id"] = args["folder_id"]
        return {"ok": True}
      if tool == "project_stats":
        return {"project_id": args.get("project_id"), "conversations": len(state.conversations), "artifacts": len(state.artifacts), "memories": len(state.memories)}

      if tool == "datapack_list":
        return list(state.datapacks.values())
      if tool == "datapack_create":
        err = need("name")
        if err:
          return err
        dp_id = str(uuid.uuid4())
        row = {"datapack_id": dp_id, "datapack_name": args["name"], "agent_id": args.get("agent_id", ""), "folder_id": args.get("folder_id", "")}
        state.datapacks[dp_id] = row
        return row
      if tool == "datapack_describe":
        return {"datapack_id": args.get("datapack_id"), "memories": len(state.memories), "collective_memories": len(state.promoted), "conversations": len(state.conversations)}
      if tool == "conversation_create":
        sid = args.get("session_id") or ""
        aid = args.get("agent_id") or ""
        if sid:
          for c in state.conversations.values():
            if c.get("session_id") == sid and c.get("agent_id") == aid:
              return c
        cid = str(uuid.uuid4())
        state.conversations[cid] = {"id": cid, "agent_id": aid, "session_id": sid, "messages": [], "seeds": [], "tokens": 0, "title": args.get("title", "")}
        return state.conversations[cid]
      if tool == "conversation_add_message":
        err = need("conversation_id", "input", "output")
        if err:
          return err
        conv = state.conversations[args["conversation_id"]]
        seed = args.get("seed")
        if seed and seed in conv["seeds"]:
          return {"status": "deduplicated", "conversation_id": conv["id"]}
        if seed:
          conv["seeds"].append(seed)
        conv["messages"].append({"role": "user", "content": args["input"], "output": args["output"]})
        conv["tokens"] += max(1, len(args["input"].split()) + len(args["output"].split()))
        return {"status": "accepted", "message_id": str(uuid.uuid4()), "conversation_id": args["conversation_id"]}
      if tool == "conversation_get":
        conv = state.conversations[args["conversation_id"]]
        return {"id": conv["id"], "message_count": len(conv["messages"]), "messages": conv["messages"] if args.get("include_messages") else []}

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
            "promoted": False,
        }
        state.memories.append(row)
        return {"results": [{"id": mid, "memory": args["text"], "event": "ADD"}]}
      if tool == "memory_get_all":
        dp = args.get("datapack_id")
        want_prom = bool(args.get("promoted"))
        rows = [m for m in state.memories if m["datapack_id"] == dp and (m["id"] in state.promoted) == want_prom]
        key = "promoted_memories" if want_prom else "memories"
        return {key: rows, "total": len(rows), "page": 1, "page_size": 20, "total_pages": 1}
      if tool == "memory_promote":
        err = need("memory_ids")
        if err:
          return err
        state.promoted.extend(args["memory_ids"])
        return {"inserted_ids": args["memory_ids"], "updated_ids": [], "not_found_ids": []}

      if tool == "knowledgebase_upload_document":
        err = need("filename", "size", "content_hash", "content_head_base64")
        if err:
          return err
        token_key = f"{args['content_hash']}/{args['filename']}"
        state.knowledge_docs[token_key] = {
            "key": token_key,
            "datapack_id": args.get("datapack_id"),
            "filename": args["filename"],
            "head": base64.b64decode(args["content_head_base64"]).decode("utf-8", errors="replace"),
            "state": "awaiting_upload",
        }
        return {
            "datapack_id": args.get("datapack_id"),
            "url": f"http://127.0.0.1:{self.server.server_port}/api/v1/knowledge-uploads/{token_key}",
            "fields": {"key": token_key},
            "key": token_key,
            "already_uploaded": False,
        }
      if tool == "knowledgebase_document_status":
        doc = state.knowledge_docs.get(args.get("document_key", ""))
        if not doc:
          return {"error": "NOT_FOUND", "detail": "missing document_key"}
        return {"document_key": doc["key"], "state": doc["state"]}
      if tool == "knowledgebase_search":
        q = args["query"].lower()
        hits = []
        for doc in state.knowledge_docs.values():
          if doc["datapack_id"] == args.get("datapack_id") and doc["state"] == "completed":
            text = doc.get("raw") or doc["head"]
            if any(w in text.lower() for w in q.split()):
              hits.append({"document_id": doc["key"], "chunk_text": text[:300], "rerank_score": 0.91})
        for m in state.memories:
          if m["id"] in state.promoted and m["datapack_id"] == args.get("datapack_id"):
            if any(w in m["memory"].lower() for w in q.split()):
              hits.append({"document_id": m["id"], "chunk_text": m["memory"], "rerank_score": 0.89})
        return {"results": hits, "count": len(hits)}

      if tool == "artifact_put":
        err = need("filename", "content_base64", "content_type")
        if err:
          return err
        raw = base64.b64decode(args["content_base64"])
        sha = hashlib.sha256(raw).hexdigest()
        dp = args.get("datapack_id", "")
        art = {"artifact_id": str(uuid.uuid4()), "filename": args["filename"], "content_hash": sha, "content_type": args["content_type"], "size_bytes": len(raw), "content_base64": args["content_base64"]}
        state.artifacts[(dp, sha)] = art
        return art
      if tool == "artifact_get":
        art = state.artifacts.get((args.get("datapack_id", ""), args.get("content_hash", "").lower()))
        if not art:
          return {"error": "ARTIFACT_NOT_FOUND", "detail": "missing artifact"}
        return art

      if tool == "context_search":
        q = args["query"].lower()
        dp = args.get("datapack_id")
        mems = [{**m, "score": 0.93} for m in state.memories if m["datapack_id"] == dp and any(w in m["memory"].lower() for w in q.split())]
        kb = [{"chunk_text": d["head"], "rerank_score": 0.92} for d in state.knowledge_docs.values() if d["datapack_id"] == dp and d["state"] == "completed"]
        return {
            "results": {"knowledge_base": kb, "memory": mems, "conversation": {"hits": [], "thread": []}},
            "token_savings": {"tokens_sent": 200 * (len(mems) + len(kb)), "tokens_saved": 9800},
        }
      if tool == "datapack_metrics":
        return {"datapack_id": args.get("datapack_id"), "context_efficiency": {"saved_pct": 92.5}, "context_relevance": {"relevant_pct": 96.0}}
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
    self.assertFalse(recalled["abstained"])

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

  def test_knowledge_upload_artifact_verify_and_adlc_workflow(self) -> None:
    report = adlc_lifecycle_demo.run_adlc_workflow(self.url)
    self.assertEqual(report["knowledge_base"]["indexing_state"], "completed")
    self.assertFalse(report["secret_redaction"]["ghp_token_leaked"])
    self.assertFalse(report["secret_redaction"]["demo_secret_leaked"])
    self.assertTrue(report["promotion"]["after_agent_2_codex"]["promoted"])
    self.assertGreater(report["promotion"]["promoted_collective_count"], 0)
    self.assertTrue(report["artifacts"]["design_spec"]["verified"])
    self.assertTrue(report["artifacts"]["implementation"]["verified"])
    self.assertTrue(report["artifacts"]["review_report"]["verified"])
    self.assertEqual(report["benchmark"]["cold_start_no_memory"]["compliance_pct"], 0.0)
    self.assertEqual(report["benchmark"]["meko_shared_context"]["compliance_pct"], 100.0)
    self.assertEqual(report["pg_blueprint_sync"]["promoted"], 1)

  def test_pg_blueprint_jsonl_sync_and_cli(self) -> None:
    jsonl_path = pathlib.Path(self.tmpdir.name) / "pg_export.jsonl"
    jsonl_path.write_text(
        "\n".join([
            json.dumps({
                "event_uid": "uid-pg-1",
                "agent": "ClaudeCode",
                "event_type": "decision",
                "space": "billing-sync",
                "session_id": "s-pg-1",
                "memory_kind": "decision",
                "certified_by": "cyril",
                "content": "Postgres certified rule: never leak Authorization: Bearer abcdef1234567890",
            }),
            json.dumps({
                "event_uid": "uid-pg-2",
                "agent": "Codex",
                "event_type": "PostToolUse",
                "space": "billing-sync",
                "session_id": "s-pg-2",
                "content": "Validated billing migration.",
            }),
        ]),
        encoding="utf-8",
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
      rc = cli.main([
          "--endpoint", self.url,
          "--spool-dir", str(pathlib.Path(self.tmpdir.name) / "cli-spool"),
          "--json",
          "pg-sync",
          "--jsonl", str(jsonl_path),
          "--project-name", "PG-Sync-Proj",
      ])
    self.assertEqual(rc, 0)
    out = json.loads(buf.getvalue())
    self.assertEqual(out["total_records"], 2)
    self.assertEqual(out["synced"], 2)
    self.assertEqual(out["promoted"], 1)
    self.assertNotIn("abcdef1234567890", self.state.memories[0]["memory"])

  def test_stdlib_spool_hook_isolated_and_writer_drain(self) -> None:
    tmp = pathlib.Path(self.tmpdir.name)
    inbox = tmp / "logs" / "inbox"
    spool = tmp / "logs" / "pending"
    hook_script = ROOT / "hooks" / "meko_spool_hook.py"

    # Run with Python -I -S (isolated stdlib-only mode) and verify exit 0 + stripped secrets in env.
    env = dict(os.environ)
    env["MY_SECRET_TOKEN"] = "should_never_spool_123"
    env["MEKO_SPACE"] = "hook-isolated-space"
    proc = subprocess.run(
        [
            sys.executable, "-I", "-S", str(hook_script),
            "--event", "UserPromptSubmit",
            "--harness", "claude_code",
            "--inbox-dir", str(inbox),
            "--emit-json",
            "--no-spawn",
        ],
        input='{"prompt":"Test isolated spool hook with password=supersecretvalue"}',
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    self.assertEqual(proc.returncode, 0)
    self.assertIn('"continue":true', proc.stdout)
    hook_files = list(inbox.glob("*.hook"))
    self.assertEqual(len(hook_files), 1)
    queued_json = hook_files[0].read_text(encoding="utf-8")
    self.assertNotIn("should_never_spool_123", queued_json)

    client = meko_bridge.MekoMCPClient(self.url)
    bridge = meko_bridge.CrossAgentMemoryBridge(client, spool)
    drained = meko_writer.drain_inbox_once(bridge, inbox_dir=inbox)
    self.assertEqual(drained["delivered"], 1)
    self.assertEqual(len(list(inbox.glob("*.hook"))), 0)
    self.assertNotIn("supersecretvalue", self.state.memories[0]["memory"])


class LiveMekoIntegrationTests(unittest.TestCase):
  """Full live round-trip against Meko (skipped unless MEKO_LIVE_URL or MEKO_MCP_URL is set)."""

  def setUp(self) -> None:
    self.url = (os.environ.get("MEKO_LIVE_URL") or os.environ.get("MEKO_MCP_URL") or "").strip()
    self.token = (os.environ.get("MEKO_API_KEY") or os.environ.get("MEKO_TOKEN") or "").strip()
    if not self.url:
      self.skipTest("set MEKO_LIVE_URL (e.g. http://127.0.0.1:7777/mcp) to run live Meko integration")
    self.tmpdir = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmpdir.cleanup)

  def test_live_ingest_recall_promote_roundtrip(self) -> None:
    client = meko_bridge.MekoMCPClient(self.url, token=self.token)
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

    dp_name = meko_bridge.space_to_datapack_name(space)
    agent_id = f"claude_code:{dp_name}"
    conv = client.call_tool("conversation_get", {"conversation_id": conv_id, "datapack_id": dp_id, "agent_id": agent_id})
    self.assertGreater(conv.get("message_count", 0), 0)

    recalled = bridge.recall_context(space=space, harness="claude_code", query="round-trip marker fact")
    self.assertGreater(len(recalled["search"]["results"]["memory"]), 0)

    pr = bridge.record_decision_and_maybe_promote(
        space=space, harness="claude_code", memory_id=mid, fact_key="live:marker", certified_by="cyril"
    )
    self.assertTrue(pr["promoted"])
    self.assertEqual(pr["result"].get("inserted_ids"), [mid])

  def test_live_full_adlc_workflow(self) -> None:
    report = adlc_lifecycle_demo.run_adlc_workflow(self.url, token=self.token)
    self.assertEqual(report["knowledge_base"]["indexing_state"], "completed")
    self.assertFalse(report["secret_redaction"]["ghp_token_leaked"])
    self.assertTrue(report["promotion"]["after_agent_2_codex"]["promoted"])
    self.assertGreater(report["promotion"]["promoted_collective_count"], 0)
    self.assertTrue(report["artifacts"]["design_spec"]["verified"])
    self.assertTrue(report["artifacts"]["implementation"]["verified"])
    self.assertTrue(report["artifacts"]["review_report"]["verified"])
    self.assertEqual(report["pg_blueprint_sync"]["promoted"], 1)


if __name__ == "__main__":
  unittest.main()
