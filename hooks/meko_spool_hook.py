#!/usr/bin/env python3
"""Ultra-fast stdlib-only hook frontend (safe under `python -I -S`).

Mirrors agent-memory-blueprint's zero-delay fast hook pattern:
- Never imports third-party packages or opens network sockets inside the harness hook
- Strips secret-named environment variables before spooling
- Atomically fsyncs `.hook` files into `logs/inbox/`
- Launches the background warm writer (`hooks/meko_writer.py`) when idle
- Always exits 0 so coding-agent harnesses never fail or stall
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time
import uuid


SAFE_ENV_KEYS = frozenset({
    "MEKO_MCP_URL",
    "MEKO_LIVE_URL",
    "MEKO_SPACE",
    "MEKO_PROJECT",
    "MEKO_HARNESS",
    "AGENT_MEMORY_SPACE",
    "AGENT_MEMORY_AGENT",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_SESSION_ID",
})


def _sanitize_env(env: dict[str, str]) -> dict[str, str]:
  return {k: v for k, v in env.items() if k in SAFE_ENV_KEYS and v}


def _default_inbox_dir() -> pathlib.Path:
  override = os.environ.get("MEKO_INBOX_DIR")
  if override:
    return pathlib.Path(override)
  return pathlib.Path(__file__).resolve().parents[1] / "logs" / "inbox"


def enqueue_hook_file(
    *,
    event: str,
    harness: str,
    raw_stdin: str,
    space: str = "",
    session_id: str = "",
    inbox_dir: pathlib.Path | None = None,
    cwd: str | None = None,
) -> pathlib.Path:
  """Writes a sanitized atomic `.hook` JSON envelope to `inbox_dir`."""
  box = pathlib.Path(inbox_dir or _default_inbox_dir())
  box.mkdir(parents=True, exist_ok=True)
  payload_raw: object = raw_stdin
  if raw_stdin.strip():
    try:
      payload_raw = json.loads(raw_stdin)
    except json.JSONDecodeError:
      payload_raw = raw_stdin
  envelope = {
      "version": 1,
      "queued_at": time.time(),
      "attempts": 0,
      "event": event,
      "harness": harness,
      "space": space,
      "session_id": session_id,
      "cwd": cwd or os.getcwd(),
      "env": _sanitize_env(dict(os.environ)),
      "payload": payload_raw,
  }
  encoded = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
  digest = hashlib.sha256(encoded).hexdigest()[:12]
  target = box / f"{int(time.time() * 1000)}_{os.getpid()}_{digest}_{uuid.uuid4().hex[:6]}.hook"
  tmp = target.with_suffix(".tmp")
  fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  try:
    os.write(fd, encoded)
    os.fsync(fd)
  finally:
    os.close(fd)
  os.replace(tmp, target)
  return target


def maybe_spawn_writer(inbox_dir: pathlib.Path, no_spawn: bool = False) -> bool:
  if no_spawn:
    return False
  writer = pathlib.Path(__file__).resolve().with_name("meko_writer.py")
  if not writer.exists():
    return False
  lock_file = inbox_dir.parent / "writer.lock"
  if lock_file.exists():
    try:
      age = time.time() - lock_file.stat().st_mtime
      if age < 30.0:
        return False
    except OSError:
      return False
  kwargs: dict[str, object] = {
      "stdin": subprocess.DEVNULL,
      "stdout": subprocess.DEVNULL,
      "stderr": subprocess.DEVNULL,
  }
  if os.name == "nt":
    kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
    )
  else:
    kwargs["start_new_session"] = True
  subprocess.Popen(
      [sys.executable, str(writer), "--drain-inbox", "--inbox-dir", str(inbox_dir)],
      **kwargs,  # type: ignore[arg-type]
  )
  return True


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Fail-open stdlib spool hook for Meko")
  parser.add_argument("--event", default="Stop")
  parser.add_argument("--harness", "--agent", dest="harness", default="claude_code")
  parser.add_argument("--space", default="")
  parser.add_argument("--session-id", default="")
  parser.add_argument("--inbox-dir", default="")
  parser.add_argument("--emit-json", action="store_true")
  parser.add_argument("--no-spawn", action="store_true")
  args, extra = parser.parse_known_args(argv)
  try:
    stdin_raw = ""
    if not sys.stdin.isatty():
      stdin_raw = sys.stdin.read()
    elif extra:
      stdin_raw = " ".join(extra)
    box = pathlib.Path(args.inbox_dir) if args.inbox_dir else _default_inbox_dir()
    enqueue_hook_file(
        event=args.event,
        harness=args.harness,
        raw_stdin=stdin_raw,
        space=args.space,
        session_id=args.session_id,
        inbox_dir=box,
    )
    maybe_spawn_writer(box, no_spawn=args.no_spawn)
  except Exception:
    # Never fail or block a coding-agent harness hook.
    pass
  if args.emit_json:
    sys.stdout.write('{"continue":true,"suppressOutput":true}\n')
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
