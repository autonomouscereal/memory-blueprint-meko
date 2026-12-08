"""Memory Blueprint -> Meko Bridge for Yugabyte ContextCon ('One Memory, Every Coding Agent').

Bridges multi-harness coding agent lifecycles (Claude Code, Codex CLI, Hermes,
Cursor, Kiro, Antigravity) to a single Meko MCP endpoint with:
- Structured secret/credential redaction (parity with agent-memory-blueprint v2)
- Payload compaction for oversized tool logs
- Atomic offline spooling & replay when Meko is unreachable
- Project / folder / datapack hierarchy & Knowledge Base ADR indexing
- SHA-256 verified artifact round-trips (artifact_put + artifact_get)
- Cross-agent corroborated memory promotion (memory_promote)
- Auditable ADLC Decision Trace & token-savings telemetry
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import pathlib
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any


SECRET_REGEXES = (
    re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----.*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", re.S),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(
        r"\b(?:ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}"
        r"|xox[baprs]-[A-Za-z0-9-]{12,}|sk-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{12,}"
        r"|AIza[0-9A-Za-z_-]{20,}|hf_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9_-]{16,})\b"
    ),
    re.compile(r"(https?://[^:\s/@]+:)([^@\s]+)(@)", re.I),
    re.compile(r"((?:authorization|proxy-authorization)\s*[:=]\s*(?:(?:bearer|basic)\s+)?)([A-Za-z0-9._~+/=-]{8,})", re.I),
    re.compile(r"((?:cookie|set-cookie)\s*[:=]\s*)([^\r\n]{4,})", re.I),
    re.compile(
        r"(\b(?:api[_-]?key|apikey|secret|password|passwd|passphrase|auth[_-]?token|bearer|access[_-]?token|refresh[_-]?token)\b\s*[:=]\s*['\"]?)([^\s'\",;}]+)",
        re.I,
    ),
)

SENSITIVE_EXACT_KEYS = frozenset({
    "api_key",
    "apikey",
    "auth",
    "auth_token",
    "authorization",
    "bearer",
    "client_secret",
    "connection_uri",
    "cookie",
    "credentials",
    "dsn",
    "passphrase",
    "passwd",
    "password",
    "private_key",
    "proxy_authorization",
    "refresh_token",
    "secret",
    "set_cookie",
    "token",
    "access_token",
})

SENSITIVE_KEY_SUFFIXES = (
    "_api_key",
    "_auth_token",
    "_client_secret",
    "_credential",
    "_credentials",
    "_passphrase",
    "_passwd",
    "_password",
    "_private_key",
    "_refresh_token",
    "_secret",
    "_access_token",
    "_token",
)

DEFAULT_MCP_URL = "https://mcp.mekodata.ai/mcp"
MAX_CONTENT_CHARS = 12000


def redact_text(text: str) -> str:
  """Redacts credentials, JWTs, private keys, auth headers, and URL passwords before storage."""
  out = SECRET_REGEXES[0].sub("[REDACTED_PRIVATE_KEY]", text)
  out = SECRET_REGEXES[1].sub("[REDACTED_JWT]", out)
  out = SECRET_REGEXES[2].sub("[REDACTED_TOKEN]", out)
  out = SECRET_REGEXES[3].sub(r"\1[REDACTED]\3", out)
  out = SECRET_REGEXES[4].sub(r"\1[REDACTED]", out)
  out = SECRET_REGEXES[5].sub(r"\1[REDACTED]", out)
  out = SECRET_REGEXES[6].sub(r"\1[REDACTED]", out)
  return out


def _is_sensitive_key(key: str) -> bool:
  low = str(key).lower()
  if low in ("token_count", "tokens_saved", "tokens_sent", "prompt_tokens", "completion_tokens"):
    return False
  return low in SENSITIVE_EXACT_KEYS or low.endswith(SENSITIVE_KEY_SUFFIXES)


def redact_payload(obj: Any) -> Any:
  """Recursively redacts sensitive string values while preserving safe telemetry keys."""
  if isinstance(obj, str):
    return redact_text(obj)
  if isinstance(obj, list):
    return [redact_payload(v) for v in obj]
  if isinstance(obj, dict):
    out: dict[str, Any] = {}
    for k, v in obj.items():
      if _is_sensitive_key(str(k)) and isinstance(v, str):
        out[k] = "[REDACTED]"
      else:
        out[k] = redact_payload(v)
    return out
  return obj


def compact_text(text: str, max_chars: int = MAX_CONTENT_CHARS) -> str:
  """Compacts oversized payloads while keeping head preview + deterministic SHA-256."""
  if len(text) <= max_chars:
    return text
  digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
  head_len = max(256, max_chars - 128)
  return f"{text[:head_len]}\n...[COMPACTED chars={len(text)} sha256={digest}]"


def space_to_datapack_name(space: str) -> str:
  """Maps a workspace or project space name to a valid Meko datapack name (3..60 chars)."""
  slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", space.strip()).strip("-") or "default-space"
  if len(slug) < 3:
    slug = f"ws-{slug}"
  return slug[:60]


def normalize_hook_event(raw: dict[str, Any], default_harness: str = "codex") -> dict[str, Any]:
  """Normalizes snake_case and camelCase hook payloads across Claude Code, Codex, Cursor, Hermes, and Antigravity."""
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
  dp_name = space_to_datapack_name(space)
  clean_content = compact_text(redact_text(summary_raw))
  event_uid = raw.get("event_uid") or hashlib.sha256(
      f"{harness}|{dp_name}|{session_id}|{event_type}|{clean_content}".encode("utf-8")
  ).hexdigest()[:24]
  return redact_payload({
      "event_uid": str(event_uid),
      "harness": harness,
      "agent_id": f"{harness}:{dp_name}",
      "session_id": session_id,
      "space": space,
      "datapack_name": dp_name,
      "event_type": event_type,
      "content": clean_content,
      "reasoning": raw.get("reasoning"),
      "plan": raw.get("plan") if isinstance(raw.get("plan"), list) else None,
      "metadata": {
          "harness": harness,
          "cwd": cwd,
          "space": space,
          "event_type": event_type,
          "event_uid": str(event_uid),
          "model_id": raw.get("model_id") or raw.get("model"),
          "tool_name": raw.get("tool_name") or raw.get("toolName"),
          "memory_kind": raw.get("memory_kind") or "observation",
          "tags": raw.get("tags") or [harness, event_type, dp_name],
          "redaction_version": "v2-structured-20260710",
          "recorded_at": int(time.time()),
      },
  })


def _encode_multipart_form(fields: dict[str, Any], filename: str, data: bytes, content_type: str) -> tuple[bytes, str]:
  """Encodes multipart/form-data placing all form fields before the file entry (S3/Meko contract)."""
  boundary = f"----mekobridge{uuid.uuid4().hex}"
  parts: list[bytes] = []
  for k, v in fields.items():
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
    )
  safe_name = filename.replace('"', "_")
  parts.append(
      f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"\r\n"
      f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
  )
  parts.append(data)
  parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
  return b"".join(parts), f"multipart/form-data; boundary={boundary}"


@dataclass
class TraceRecorder:
  """Records structured ADLC decision-trace steps across multiple agents."""

  steps: list[dict[str, Any]] = field(default_factory=list)

  def record(self, *, stage: str, harness: str, action: str, datapack_id: str = "", summary: dict[str, Any] | None = None) -> None:
    self.steps.append({
        "seq": len(self.steps) + 1,
        "timestamp": round(time.time(), 3),
        "stage": stage,
        "harness": harness,
        "action": action,
        "datapack_id": datapack_id,
        "summary": summary or {},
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
            "clientInfo": {"name": "memory-blueprint-meko", "version": "0.2.0"},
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
    if isinstance(parsed, dict) and "error" in parsed:
      raise RuntimeError(f"Meko tool '{name}' error: {parsed.get('error')} - {parsed.get('detail', '')}")
    if isinstance(parsed, dict) and isinstance(parsed.get("text"), str) and parsed["text"].startswith("Error:"):
      raise RuntimeError(f"Meko tool '{name}' returned error text: {parsed['text']}")
    if is_err:
      raise RuntimeError(f"Meko tool '{name}' returned isError=true: {str(parsed)[:200]}")
    return parsed

  def bootstrap_conversation_id(self, agent_id: str = "memory_blueprint") -> str:
    """Seeds one default conversation lazily so project/datapack lookups carry a valid conversation_id."""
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

  def ensure_datapack(
      self,
      name: str,
      agent_id: str,
      description: str = "",
      folder_id: str = "",
  ) -> str:
    conv_id = self.bootstrap_conversation_id(agent_id)
    listed = self.call_tool("datapack_list", {"query": name, "limit": 50, "conversation_id": conv_id})
    rows = listed if isinstance(listed, list) else listed.get("datapacks", [])
    for row in rows:
      if row.get("datapack_name") == name or row.get("name") == name:
        dp_id = str(row["datapack_id"])
        if folder_id and not row.get("folder_id"):
          self.call_tool("project_add_datapack", {"datapack_id": dp_id, "folder_id": folder_id, "conversation_id": conv_id})
        return dp_id
    args: dict[str, Any] = {
        "name": name,
        "agent_id": agent_id,
        "conversation_id": conv_id,
        "description": description or f"Shared context for {name}",
    }
    if folder_id:
      args["folder_id"] = folder_id
    created = self.call_tool("datapack_create", args)
    return str(created["datapack_id"])

  def ensure_project_and_folder(
      self,
      *,
      project_name: str,
      folder_name: str,
      agent_id: str = "memory_blueprint",
      description: str = "",
  ) -> tuple[str, str]:
    """Ensures a Meko project and folder exist and returns `(project_id, folder_id)`."""
    conv_id = self.bootstrap_conversation_id(agent_id)
    listed = self.call_tool("project_list", {"conversation_id": conv_id})
    projects = listed if isinstance(listed, list) else listed.get("projects", [])
    project_id = ""
    for proj in projects:
      if proj.get("project_name") == project_name or proj.get("name") == project_name:
        project_id = str(proj.get("project_id") or proj.get("id"))
        break
    if not project_id:
      created = self.call_tool(
          "project_create",
          {
              "project_name": project_name,
              "description": description or f"Cross-agent ADLC context for {project_name}",
              "folders": [folder_name],
              "conversation_id": conv_id,
          },
      )
      project_id = str(created.get("project_id") or created.get("id"))
    desc = self.call_tool("project_describe", {"project_id": project_id, "conversation_id": conv_id})
    folders = desc.get("folders") or []
    for fld in folders:
      if fld.get("folder_name") == folder_name or fld.get("name") == folder_name:
        return project_id, str(fld.get("folder_id") or fld.get("id"))
    created_f = self.call_tool(
        "project_folder_create",
        {
            "project_id": project_id,
            "folder_name": folder_name,
            "description": f"Workstream datapacks for {folder_name}",
            "conversation_id": conv_id,
        },
    )
    return project_id, str(created_f.get("folder_id") or created_f.get("id"))

  def upload_knowledge_bytes(
      self,
      *,
      datapack_id: str,
      conversation_id: str,
      agent_id: str,
      filename: str,
      content: bytes,
      poll_timeout_sec: float = 20.0,
  ) -> dict[str, Any]:
    """Uploads bytes via `knowledgebase_upload_document`, POSTs to the upload URL, and polls until indexed."""
    sha = hashlib.sha256(content).hexdigest()
    head_b64 = base64.b64encode(content[:3072]).decode("ascii")
    offer = self.call_tool(
        "knowledgebase_upload_document",
        {
            "filename": filename,
            "size": len(content),
            "content_hash": sha,
            "content_head_base64": head_b64,
            "conversation_id": conversation_id,
            "datapack_id": datapack_id,
            "agent_id": agent_id,
        },
    )
    doc_key = str(offer.get("key") or (offer.get("fields") or {}).get("key") or "")
    if not offer.get("already_uploaded"):
      upload_url = str(offer.get("url") or "")
      if not upload_url:
        raise RuntimeError(f"knowledgebase_upload_document returned no url: {offer!r}")
      ctype = mimetypes.guess_type(filename)[0] or "text/markdown"
      body, mp_header = _encode_multipart_form(offer.get("fields") or {}, filename, content, ctype)
      headers = {"Content-Type": mp_header}
      if self.token and upload_url.startswith(self.endpoint_url.rsplit("/mcp", 1)[0]):
        headers["Authorization"] = f"Bearer {self.token}"
      req = urllib.request.Request(upload_url, data=body, headers=headers, method="POST")
      with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
        if resp.status >= 400:
          raise RuntimeError(f"Knowledge upload POST returned HTTP {resp.status}")

    deadline = time.monotonic() + poll_timeout_sec
    last_status: dict[str, Any] = {"state": "unknown"}
    while time.monotonic() <= deadline:
      last_status = self.call_tool(
          "knowledgebase_document_status",
          {
              "document_key": doc_key,
              "conversation_id": conversation_id,
              "datapack_id": datapack_id,
              "agent_id": agent_id,
          },
      )
      state = str(last_status.get("state") or "")
      if state == "completed":
        break
      if state == "failed":
        raise RuntimeError(f"Knowledge document '{filename}' failed indexing: {last_status}")
      time.sleep(0.25)
    if str(last_status.get("state") or "") != "completed":
      raise RuntimeError(f"Timed out waiting for knowledge indexing of '{filename}': {last_status}")
    return {
        "filename": filename,
        "content_hash": sha,
        "document_key": doc_key,
        "already_uploaded": bool(offer.get("already_uploaded")),
        "status": last_status,
    }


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
  """Coordinates shared memories, KB ADRs, verified artifacts, decision traces, and certified promotions."""

  def __init__(
      self,
      client: MekoMCPClient,
      spool_dir: pathlib.Path,
      min_corroboration: int = 2,
      trace: TraceRecorder | None = None,
  ):
    self.client = client
    self.spool = SpoolQueue(spool_dir)
    self.min_corroboration = min_corroboration
    self.trace = trace
    self._datapack_cache: dict[str, str] = {}
    self._folder_cache: dict[tuple[str, str], str] = {}
    self._conversations: dict[tuple[str, str], str] = {}
    self._evidence: dict[str, set[str]] = {}

  def ensure_project_space(self, *, project_name: str, folder_name: str, space: str, harness: str = "codex") -> dict[str, str]:
    dp_name = space_to_datapack_name(space)
    agent_id = f"{harness}:{dp_name}"
    project_id, folder_id = self.client.ensure_project_and_folder(
        project_name=project_name,
        folder_name=folder_name,
        agent_id=agent_id,
    )
    self._folder_cache[(project_name, folder_name)] = folder_id
    dp_id = self.client.ensure_datapack(dp_name, agent_id, folder_id=folder_id)
    self._datapack_cache[dp_name] = dp_id
    if self.trace:
      self.trace.record(
          stage="setup",
          harness=harness,
          action="ensure_project_space",
          datapack_id=dp_id,
          summary={"project_id": project_id, "folder_id": folder_id, "datapack_name": dp_name},
      )
    return {"project_id": project_id, "folder_id": folder_id, "datapack_id": dp_id, "datapack_name": dp_name}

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
              "session_id": session_id,
              "title": f"{agent_id} ({session_id[:16]})",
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
      if self.trace:
        self.trace.record(
            stage="spool",
            harness=event["harness"],
            action="ingest_spooled",
            summary={"path": str(path), "error": str(exc)},
        )
      return {"status": "spooled", "path": str(path), "error": str(exc)}

  def _deliver(self, event: dict[str, Any]) -> dict[str, Any]:
    dp_id = self._datapack_id(event["datapack_name"], event["agent_id"])
    conv_id = self._conversation_id(event["session_id"], event["agent_id"], dp_id)
    md_json = json.dumps(event["metadata"], ensure_ascii=False)
    seed = str(event.get("event_uid") or hashlib.sha256(event["content"].encode("utf-8")).hexdigest()[:24])
    msg_args: dict[str, Any] = {
        "conversation_id": conv_id,
        "agent_id": event["agent_id"],
        "datapack_id": dp_id,
        "input": event["content"],
        "output": f"[{event['harness']}] recorded ({event['event_type']}): {event['content']}",
        "metadata": md_json,
        "seed": seed,
    }
    if event.get("reasoning"):
      msg_args["reasoning"] = event["reasoning"]
    if event.get("plan"):
      msg_args["plan"] = event["plan"]
    msg = self.client.call_tool("conversation_add_message", msg_args)
    mem = self.client.call_tool(
        "memory_add",
        {
            "agent_id": event["agent_id"],
            "conversation_id": conv_id,
            "datapack_id": dp_id,
            "text": event["content"],
            "messages": json.dumps([{"role": "user", "content": event["content"]}]),
            "metadata": md_json,
        },
    )
    if self.trace:
      self.trace.record(
          stage=event["event_type"],
          harness=event["harness"],
          action="ingest_delivered",
          datapack_id=dp_id,
          summary={"conversation_id": conv_id, "seed": seed, "content_preview": event["content"][:140]},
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

  def publish_knowledge_doc(
      self,
      *,
      space: str,
      harness: str,
      filename: str,
      content: bytes | str,
      session_id: str | None = None,
  ) -> dict[str, Any]:
    raw_bytes = content.encode("utf-8") if isinstance(content, str) else content
    redacted_bytes = redact_text(raw_bytes.decode("utf-8", errors="replace")).encode("utf-8")
    dp_name = space_to_datapack_name(space)
    agent_id = f"{harness}:{dp_name}"
    dp_id = self._datapack_id(dp_name, agent_id)
    conv_id = self._conversation_id(session_id or f"kb-{harness}", agent_id, dp_id)
    res = self.client.upload_knowledge_bytes(
        datapack_id=dp_id,
        conversation_id=conv_id,
        agent_id=agent_id,
        filename=filename,
        content=redacted_bytes,
    )
    if self.trace:
      self.trace.record(
          stage="knowledge",
          harness=harness,
          action="knowledgebase_upload_completed",
          datapack_id=dp_id,
          summary={"filename": filename, "content_hash": res["content_hash"], "document_key": res["document_key"]},
      )
    return {"datapack_id": dp_id, "conversation_id": conv_id, **res}

  def save_verified_artifact(
      self,
      *,
      space: str,
      harness: str,
      filename: str,
      content: bytes | str,
      content_type: str = "text/markdown",
      session_id: str | None = None,
  ) -> dict[str, Any]:
    """Stores an artifact via `artifact_put`, checks `content_hash`, and verifies byte round-trip via `artifact_get`."""
    raw_bytes = content.encode("utf-8") if isinstance(content, str) else content
    local_sha = hashlib.sha256(raw_bytes).hexdigest()
    dp_name = space_to_datapack_name(space)
    agent_id = f"{harness}:{dp_name}"
    dp_id = self._datapack_id(dp_name, agent_id)
    conv_id = self._conversation_id(session_id or f"artifact-{harness}", agent_id, dp_id)
    put_res = self.client.call_tool(
        "artifact_put",
        {
            "filename": filename,
            "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
            "content_type": content_type,
            "conversation_id": conv_id,
            "datapack_id": dp_id,
            "agent_id": agent_id,
        },
    )
    returned_hash = str(put_res.get("content_hash") or "").lower()
    if returned_hash != local_sha:
      raise RuntimeError(f"artifact_put hash mismatch for {filename}: expected {local_sha}, got {returned_hash!r}")

    get_res = self.client.call_tool(
        "artifact_get",
        {
            "content_hash": returned_hash,
            "conversation_id": conv_id,
            "datapack_id": dp_id,
            "agent_id": agent_id,
        },
    )
    fetched = base64.b64decode(str(get_res.get("content_base64") or ""))
    if hashlib.sha256(fetched).hexdigest() != local_sha or fetched != raw_bytes:
      raise RuntimeError(f"artifact_get round-trip byte verification failed for {filename}")

    if self.trace:
      self.trace.record(
          stage="artifact",
          harness=harness,
          action="artifact_verified",
          datapack_id=dp_id,
          summary={"filename": filename, "content_hash": local_sha, "size_bytes": len(raw_bytes)},
      )
    return {
        "datapack_id": dp_id,
        "conversation_id": conv_id,
        "artifact_id": put_res.get("artifact_id"),
        "content_hash": local_sha,
        "size_bytes": len(raw_bytes),
        "verified": True,
    }

  def record_decision_and_maybe_promote(
      self,
      *,
      space: str,
      harness: str,
      memory_id: str,
      fact_key: str,
      certified_by: str | None = None,
  ) -> dict[str, Any]:
    """Promotes a memory into shared Meko knowledge once confirmed by >= min_corroboration agents or a human."""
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
      if self.trace:
        self.trace.record(
            stage="learning",
            harness=harness,
            action="memory_promoted",
            datapack_id=dp_id,
            summary={"memory_id": memory_id, "fact_key": fact_key, "corroborators": sorted(agents), "certified_by": certified_by},
        )
      return {
          "promoted": True,
          "corroborators": sorted(agents),
          "certified_by": certified_by,
          "result": promoted,
      }
    if self.trace:
      self.trace.record(
          stage="learning",
          harness=harness,
          action="corroboration_pending",
          datapack_id=dp_id,
          summary={"memory_id": memory_id, "fact_key": fact_key, "corroborators": sorted(agents), "needed": self.min_corroboration},
      )
    return {"promoted": False, "corroborators": sorted(agents), "needed": self.min_corroboration}

  def list_all_memories(self, *, space: str, harness: str, promoted: bool = False) -> list[dict[str, Any]]:
    """Pages through `memory_get_all` cleanly (Contract #2) for personal or promoted collective memories."""
    dp_name = space_to_datapack_name(space)
    agent_id = f"{harness}:{dp_name}"
    dp_id = self._datapack_id(dp_name, agent_id)
    conv_id = self._conversation_id(f"list-{harness}", agent_id, dp_id)
    first = self.client.call_tool(
        "memory_get_all",
        {"datapack_id": dp_id, "conversation_id": conv_id, "agent_id": agent_id, "promoted": promoted},
    )
    key = "promoted_memories" if promoted else "memories"
    rows = list(first.get(key) or first.get("results") or first.get("memories") or [])
    total_pages = int(first.get("total_pages") or 1)
    for page in range(2, total_pages + 1):
      nxt = self.client.call_tool(
          "memory_get_all",
          {
              "datapack_id": dp_id,
              "conversation_id": conv_id,
              "agent_id": agent_id,
              "promoted": promoted,
              "page": page,
              "page_size": int(first.get("page_size") or 20),
          },
      )
      rows.extend(nxt.get(key) or nxt.get("results") or nxt.get("memories") or [])
    return rows

  def recall_context(
      self,
      *,
      space: str,
      harness: str,
      query: str,
      limit: int = 25,
      top_k: int = 10,
      abstain_below: float = 0.0,
      session_id: str | None = None,
  ) -> dict[str, Any]:
    dp_name = space_to_datapack_name(space)
    agent_id = f"{harness}:{dp_name}"
    dp_id = self._datapack_id(dp_name, agent_id)
    conv_id = self._conversation_id(session_id or f"recall-{harness}", agent_id, dp_id)
    search = self.client.call_tool(
        "context_search",
        {"query": query, "datapack_id": dp_id, "agent_id": agent_id, "conversation_id": conv_id, "limit": limit},
    )
    kb_search = self.client.call_tool(
        "knowledgebase_search",
        {"query": query, "datapack_id": dp_id, "agent_id": agent_id, "conversation_id": conv_id, "limit": limit},
    )
    metrics = self.client.call_tool("datapack_metrics", {"datapack_id": dp_id, "conversation_id": conv_id})

    results = search.get("results") or {}
    mems = list(results.get("memory") or [])[:top_k]
    kbs = list(results.get("knowledge_base") or [])[:top_k]
    conv_hits = list(((results.get("conversation") or {}).get("hits")) or [])[:top_k]
    top_scores = [
        float(item.get("rerank_score") or item.get("score") or (1.0 - float(item["distance"]) if "distance" in item else 0.0))
        for item in (mems + kbs + (kb_search.get("results") or []))
    ]
    best_score = max(top_scores) if top_scores else 0.0
    total_hits = len(mems) + len(kbs) + len(conv_hits) + len(kb_search.get("results") or [])
    abstained = total_hits == 0 or (abstain_below > 0.0 and best_score < abstain_below)

    if self.trace:
      self.trace.record(
          stage="recall",
          harness=harness,
          action="context_search",
          datapack_id=dp_id,
          summary={
              "query": query,
              "memory_hits": len(mems),
              "kb_hits": len(kbs) or len(kb_search.get("results") or []),
              "conversation_hits": len(conv_hits),
              "token_savings": search.get("token_savings"),
              "abstained": abstained,
              "best_score": round(best_score, 4),
          },
      )
    return {
        "datapack_id": dp_id,
        "conversation_id": conv_id,
        "search": search,
        "knowledgebase_search": kb_search,
        "reader_context": {"memories": mems, "knowledge_base": kbs, "conversation_hits": conv_hits},
        "abstained": abstained,
        "best_score": round(best_score, 4),
        "metrics": metrics,
    }
