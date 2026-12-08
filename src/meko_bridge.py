"""Memory Blueprint -> Meko Bridge for Yugabyte ContextCon ('One Memory, Every Coding Agent').

Bridges multi-harness coding agent lifecycles (Claude Code, Codex CLI, Cursor,
Antigravity) to a single Meko MCP/REST endpoint with structured secret
redaction, atomic offline spooling, project-space datapack routing, and
evidence-backed fact promotion.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
import urllib.error
import urllib.request
import uuid
from typing import Any


SECRET_REGEXES = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:ghp|gho|github_pat|xoxb|xoxp|sk|AKIA)[_-]?[A-Za-z0-9]{12,}\b"),
    re.compile(r"(https?://[^:\s/@]+:)([^@\s]+)(@)", re.I),
    re.compile(
        r"(\b(?:api[_-]?key|secret|password|passwd|auth[_-]?token|bearer|access[_-]?token)\b\s*[:=]\s*['\"]?)([^\s'\",;]+)",
        re.I,
    ),
)

DEFAULT_MCP_URL = "https://mcp.mekodata.ai/mcp"


def redact_text(text: str) -> str:
  """Redacts credentials, JWTs, private keys, and URL passwords before storage."""
  out = text
  out = SECRET_REGEXES[0].sub("[REDACTED_PRIVATE_KEY]", out)
  out = SECRET_REGEXES[1].sub("[REDACTED_JWT]", out)
  out = SECRET_REGEXES[2].sub("[REDACTED_TOKEN]", out)
  out = SECRET_REGEXES[3].sub(r"\1[REDACTED]\3", out)
  out = SECRET_REGEXES[4].sub(r"\1[REDACTED]", out)
  return out


def redact_payload(obj: Any) -> Any:
  """Recursively redacts sensitive string values while preserving safe metadata keys."""
  if isinstance(obj, str):
    return redact_text(obj)
  if isinstance(obj, list):
    return [redact_payload(v) for v in obj]
  if isinstance(obj, dict):
    out: dict[str, Any] = {}
    for k, v in obj.items():
      low = str(k).lower()
      if low in ("password", "api_key", "secret", "authorization", "token", "access_token") and isinstance(v, str):
        out[k] = "[REDACTED]"
      else:
        out[k] = redact_payload(v)
    return out
  return obj


def space_to_datapack_name(space: str) -> str:
  """Maps a workspace or project space name to a valid Meko datapack name (3..60 chars)."""
  slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", space.strip()).strip("-") or "default-space"
  if len(slug) < 3:
    slug = f"ws-{slug}"
  return slug[:60]


def normalize_hook_event(raw: dict[str, Any], default_harness: str = "codex") -> dict[str, Any]:
  """Normalizes snake_case and camelCase hook payloads across Claude Code, Codex, Cursor, and Antigravity."""
  harness = str(raw.get("harness") or raw.get("agent") or default_harness).lower()
  session_id = str(raw.get("session_id") or raw.get("sessionId") or uuid.uuid4())
  cwd = str(raw.get("cwd") or raw.get("workspace") or "")
  space = str(raw.get("space") or raw.get("memory_space") or pathlib.PurePath(cwd).name or "workspace")
  event_type = str(raw.get("hook_event_name") or raw.get("hookEventName") or raw.get("event") or "note")
  summary_raw = (
      raw.get("prompt")
      or raw.get("response")
      or raw.get("summary")
      or raw.get("content")
      or raw.get("tool_name")
      or raw.get("toolName")
      or event_type
  )
  if not isinstance(summary_raw, str):
    summary_raw = json.dumps(summary_raw, ensure_ascii=False)
  return redact_payload({
      "harness": harness,
      "agent_id": f"{harness}:{space_to_datapack_name(space)}",
      "session_id": session_id,
      "space": space,
      "datapack_name": space_to_datapack_name(space),
      "event_type": event_type,
      "content": summary_raw,
      "metadata": {
          "harness": harness,
          "cwd": cwd,
          "event_type": event_type,
          "tool_name": raw.get("tool_name") or raw.get("toolName"),
          "recorded_at": int(time.time()),
      },
  })


class MekoMCPClient:
  """Minimal Streamable HTTP JSON-RPC client for Meko's `/mcp` endpoint."""

  def __init__(self, endpoint_url: str = DEFAULT_MCP_URL, token: str = "", timeout_sec: float = 15.0):
    self.endpoint_url = endpoint_url.rstrip("/")
    self.token = token
    self.timeout_sec = timeout_sec
    self._initialized = False
    self._req_id = 0
    self._bootstrap_conversation_id: str | None = None

  def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if self.token:
      headers["Authorization"] = f"Bearer {self.token}"
    req = urllib.request.Request(
        self.endpoint_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
      raw = resp.read().decode("utf-8")
      return json.loads(raw) if raw.strip() else {}

  def initialize(self) -> dict[str, Any]:
    if self._initialized:
      return {}
    self._req_id += 1
    res = self._post({
        "jsonrpc": "2.0",
        "id": self._req_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "memory-blueprint-meko", "version": "0.1.0"},
        },
    })
    self._initialized = True
    return res

  def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    self.initialize()
    self._req_id += 1
    body = self._post({
        "jsonrpc": "2.0",
        "id": self._req_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    if "error" in body:
      raise RuntimeError(f"Meko JSON-RPC error: {body['error']}")
    result = body.get("result") or {}
    is_err = bool(result.get("isError"))
    parsed: Any
    if isinstance(result.get("structuredContent"), dict) and "result" in result["structuredContent"]:
      inner = result["structuredContent"]["result"]
      parsed = json.loads(inner) if isinstance(inner, str) else inner
    else:
      content = result.get("content") or []
      if content and isinstance(content[0], dict) and content[0].get("text"):
        text = content[0]["text"]
        try:
          parsed = json.loads(text)
        except json.JSONDecodeError:
          parsed = {"text": text}
      else:
        parsed = result
    # Meko reports tool-level failures as {error, detail} (optionally with isError=true), NOT as a
    # top-level JSON-RPC error. Surface them here so callers never see a swallowed failure.
    if isinstance(parsed, dict) and "error" in parsed:
      raise RuntimeError(f"Meko tool '{name}' error: {parsed.get('error')} - {parsed.get('detail', '')}")
    if is_err:
      raise RuntimeError(f"Meko tool '{name}' returned isError=true: {str(parsed)[:200]}")
    return parsed

  def bootstrap_conversation_id(self, agent_id: str = "memory_blueprint") -> str:
    """Meko requires a conversation_id on datapack_list/datapack_create (it is the caller's
    context anchor; see upstream kode_contract_test.go). Seed one default conversation lazily so
    ensure_datapack can run before any per-session conversation exists."""
    if self._bootstrap_conversation_id is None:
      created = self.call_tool(
          "conversation_create",
          {"agent_id": agent_id, "title": f"memory-blueprint bootstrap ({agent_id})"},
      )
      cid = created.get("id") or created.get("conversation_id")
      if not cid:
        raise RuntimeError(f"Meko conversation_create returned no id: {created!r}")
      self._bootstrap_conversation_id = str(cid)
    return self._bootstrap_conversation_id

  def ensure_datapack(self, name: str, agent_id: str, description: str = "") -> str:
    conv_id = self.bootstrap_conversation_id(agent_id)
    listed = self.call_tool("datapack_list", {"query": name, "limit": 50, "conversation_id": conv_id})
    rows = listed if isinstance(listed, list) else listed.get("datapacks", [])
    for row in rows:
      if row.get("datapack_name") == name or row.get("name") == name:
        return str(row["datapack_id"])
    created = self.call_tool(
        "datapack_create",
        {
            "name": name,
            "agent_id": agent_id,
            "conversation_id": conv_id,
            "description": description or f"Shared context for {name}",
        },
    )
    return str(created["datapack_id"])


class SpoolQueue:
  """Atomic disk spooler so coding-agent hooks never fail when Meko is unreachable."""

  def __init__(self, spool_dir: pathlib.Path):
    self.spool_dir = pathlib.Path(spool_dir)
    self.spool_dir.mkdir(parents=True, exist_ok=True)

  def enqueue(self, event: dict[str, Any]) -> pathlib.Path:
    digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    target = self.spool_dir / f"{int(time.time() * 1000)}_{digest}.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)
    return target

  def pending(self) -> list[pathlib.Path]:
    return sorted(self.spool_dir.glob("*.json"))


class CrossAgentMemoryBridge:
  """Coordinates shared memories, decision traces, and certified promotions across coding agents."""

  def __init__(
      self,
      client: MekoMCPClient,
      spool_dir: pathlib.Path,
      min_corroboration: int = 2,
  ):
    self.client = client
    self.spool = SpoolQueue(spool_dir)
    self.min_corroboration = min_corroboration
    self._datapack_cache: dict[str, str] = {}
    self._conversations: dict[tuple[str, str], str] = {}
    self._evidence: dict[str, set[str]] = {}

  def _datapack_id(self, dp_name: str, agent_id: str) -> str:
    if dp_name not in self._datapack_cache:
      self._datapack_cache[dp_name] = self.client.ensure_datapack(dp_name, agent_id)
    return self._datapack_cache[dp_name]

  def _conversation_id(self, session_id: str, agent_id: str, datapack_id: str) -> str:
    key = (session_id, agent_id)
    if key not in self._conversations:
      created = self.client.call_tool(
          "conversation_create",
          {
              "agent_id": agent_id,
              "datapack_id": datapack_id,
              "title": f"{agent_id} ({session_id[:8]})",
          },
      )
      self._conversations[key] = str(created["id"])
    return self._conversations[key]

  def ingest_event(self, raw_event: dict[str, Any], default_harness: str = "codex") -> dict[str, Any]:
    event = normalize_hook_event(raw_event, default_harness=default_harness)
    try:
      return self._deliver(event)
    except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
      path = self.spool.enqueue(event)
      return {"status": "spooled", "path": str(path), "error": str(exc)}

  def _deliver(self, event: dict[str, Any]) -> dict[str, Any]:
    dp_id = self._datapack_id(event["datapack_name"], event["agent_id"])
    conv_id = self._conversation_id(event["session_id"], event["agent_id"], dp_id)
    msg = self.client.call_tool(
        "conversation_add_message",
        {
            "conversation_id": conv_id,
            "agent_id": event["agent_id"],
            "datapack_id": dp_id,
            # Meko stores one turn as input (the user's prompt) + output (the answer); both are
            # required strings (conversations.go). A {messages:[...]} body is silently dropped and
            # records a 0-token empty turn.
            "input": event["content"],
            "output": f"[{event['harness']}] recorded: {event['content']}",
        },
    )
    mem = self.client.call_tool(
        "memory_add",
        {
            "agent_id": event["agent_id"],
            "conversation_id": conv_id,
            "datapack_id": dp_id,
            # memory_add requires a top-level `text` fact (memories.go); `messages` is optional
            # context only. Omitting text fails the required-arg check once errors are surfaced.
            "text": event["content"],
            "messages": json.dumps([{"role": "user", "content": event["content"]}]),
            "metadata": event["metadata"],
        },
    )
    return {"status": "delivered", "datapack_id": dp_id, "conversation_id": conv_id, "message": msg, "memory": mem}

  def replay_spool(self) -> dict[str, int]:
    replayed = 0
    failed = 0
    for path in self.spool.pending():
      event = json.loads(path.read_text(encoding="utf-8"))
      try:
        self._deliver(event)
        path.unlink()
        replayed += 1
      except (urllib.error.URLError, TimeoutError, OSError, RuntimeError):
        failed += 1
    return {"replayed": replayed, "failed": failed}

  def record_decision_and_maybe_promote(
      self,
      *,
      space: str,
      harness: str,
      memory_id: str,
      fact_key: str,
      certified_by: str | None = None,
  ) -> dict[str, Any]:
    """Promotes a memory into shared Meko knowledge once confirmed by >=2 agents or a human."""
    dp_name = space_to_datapack_name(space)
    dp_id = self._datapack_id(dp_name, f"{harness}:{dp_name}")
    agents = self._evidence.setdefault(fact_key, set())
    agents.add(harness.lower())

    if certified_by or len(agents) >= self.min_corroboration:
      conv_id = self._conversation_id(f"promote-{harness}", f"{harness}:{dp_name}", dp_id)
      promoted = self.client.call_tool(
          "memory_promote",
          {"datapack_id": dp_id, "memory_ids": [memory_id], "conversation_id": conv_id, "agent_id": f"{harness}:{dp_name}"},
      )
      return {
          "promoted": True,
          "corroborators": sorted(agents),
          "certified_by": certified_by,
          "result": promoted,
      }
    return {"promoted": False, "corroborators": sorted(agents), "needed": self.min_corroboration}

  def recall_context(self, *, space: str, harness: str, query: str) -> dict[str, Any]:
    dp_name = space_to_datapack_name(space)
    agent_id = f"{harness}:{dp_name}"
    dp_id = self._datapack_id(dp_name, agent_id)
    conv_id = self._conversation_id(f"recall-{harness}", agent_id, dp_id)
    search = self.client.call_tool(
        "context_search",
        {"query": query, "datapack_id": dp_id, "agent_id": agent_id, "conversation_id": conv_id},
    )
    metrics = self.client.call_tool("datapack_metrics", {"datapack_id": dp_id, "conversation_id": conv_id})
    return {"search": search, "metrics": metrics}
