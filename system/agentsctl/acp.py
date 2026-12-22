"""Minimal ACP (Agent Client Protocol) client.

Used for ``runner: "acp"`` agents: the CLI runs as a long-lived ACP server, we
open or load a session, send one prompt, and forward every update into the same
event pipeline as job mode. This is what makes permission requests, cancellation
and richer live views possible.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from . import db
from .runlog import StdoutMirror


class AcpError(RuntimeError):
    """Protocol or process failure."""


class AcpTimeout(AcpError):
    """The agent did not answer in time."""


def map_update(update: dict) -> dict | None:
    """Normalize an ACP session/update into our event vocabulary."""
    kind = update.get("sessionUpdate")
    if kind == "agent_message_chunk":
        content = update.get("content")
        text = content.get("text", "") if isinstance(content, dict) else ""
        return {"type": "assistant.message_delta", "data": {"content": text}} if text else None
    if kind == "agent_thought_chunk":
        content = update.get("content")
        text = content.get("text", "") if isinstance(content, dict) else ""
        return {"type": "assistant.thought_delta", "data": {"content": text}} if text else None
    if kind == "tool_call":
        return {
            "type": "tool.execution_start",
            "data": {
                "toolName": update.get("title") or update.get("kind") or "tool",
                "arguments": update.get("rawInput") or {},
                "toolCallId": update.get("toolCallId"),
            },
        }
    if kind == "tool_call_update":
        status = str(update.get("status") or "")
        if status not in {"completed", "failed"}:
            return None
        text = ""
        for part in update.get("content") or []:
            if not isinstance(part, dict):
                continue
            block = part.get("content")
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                text += block["text"]
        return {
            "type": "tool.execution_complete",
            "data": {
                "success": status == "completed",
                "result": {"content": text[:8000]},
                "toolCallId": update.get("toolCallId"),
            },
        }
    if kind == "plan":
        return {"type": "session.plan", "data": {"entries": update.get("entries") or []}}
    if kind == "available_commands_update":
        return None
    return {"type": "session.update", "data": update}


class AcpSession:
    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        log_path: Path,
        on_event: Callable[[dict], None],
        permission: str = "allow",
        append_log: bool = False,
        mirror_limit_bytes: int = 0,
    ):
        self.argv = argv
        self.cwd = Path(cwd)
        self.env = env
        self.log_path = Path(log_path)
        self.on_event = on_event
        self.permission = permission
        self.append_log = append_log
        self._mirror = StdoutMirror(0 if append_log else mirror_limit_bytes)
        self.proc: subprocess.Popen | None = None
        self._log = None
        self._next_id = 0
        self._pending: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._stderr: list[str] = []
        self._stderr_chars = 0
        self._stderr_reader: threading.Thread | None = None
        self._reader: threading.Thread | None = None
        self._closed = False
        self._buffer: list[str] = []

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = self.log_path.open("a" if self.append_log else "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            self.argv,
            cwd=str(self.cwd),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True, name="acp-stderr")
        self._stderr_reader.start()
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="acp-reader")
        self._reader.start()

    def _log_line(self, line: str, *, stderr: bool = False) -> None:
        """Mirror one child line into the run log; stderr also keeps a tail."""
        log = self._log
        if log is None:
            return
        if not stderr:
            write_it, marker = self._mirror.admit(line)
            if not write_it:
                if not marker:
                    return
                line = marker
        if not line.endswith("\n"):
            line += "\n"
        with self._log_lock:
            try:
                log.write(line)
                log.flush()
            except (OSError, ValueError):
                return
            if stderr:
                self._stderr.append(line)
                self._stderr_chars += len(line)
                while self._stderr_chars > 4000 and len(self._stderr) > 1:
                    self._stderr_chars -= len(self._stderr.pop(0))

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                self._log_line(line, stderr=True)
        finally:
            self.proc.stderr.close()

    def stderr_text(self) -> str:
        """Bounded stderr tail; agent stdout prose never reaches this."""
        with self._log_lock:
            text = "".join(self._stderr)
        return " ".join(text.splitlines())[-4000:]

    def reset_stderr_tail(self) -> None:
        """Clear the tail so a pooled session reports only this run's stderr."""
        with self._log_lock:
            self._stderr = []
            self._stderr_chars = 0

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        if self._stderr_reader is not None:
            self._stderr_reader.join(timeout=5)
        if self._log is not None:
            # A capped mirror would otherwise leave the run log ending at the
            # cap point instead of the run's last event (see runlog.StdoutMirror).
            closing = self._mirror.closing_lines()
            if closing:
                with self._log_lock:
                    try:
                        for line in closing:
                            self._log.write(line)
                    except (OSError, ValueError):
                        pass
            self._log.close()

    def is_alive(self) -> bool:
        return not self._closed and self.proc is not None and self.proc.poll() is None

    # -- transport -------------------------------------------------------
    def _write(self, payload: dict) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise AcpError("process not started")
        # The run thread and a steering prompt can write concurrently; keep each
        # JSON-RPC frame on one line.
        with self._write_lock:
            try:
                self.proc.stdin.write(json.dumps(payload) + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise AcpError(f"agent process closed the pipe: {exc}") from exc

    def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            self._log_line(line)
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                self.on_event({"type": "raw", "data": {"text": line[:2000]}})
                continue
            if "method" in message:
                try:
                    self._handle_method(message)
                except Exception as exc:  # never kill the reader
                    self.on_event({"type": "session.warning", "data": {"message": f"acp handler: {exc}"}})
            elif "id" in message:
                with self._lock:
                    slot = self._pending.pop(message["id"], None)
                if slot is not None:
                    slot["response"] = message
                    slot["event"].set()

    def _handle_method(self, message: dict) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "session/update":
            update = params.get("update") or {}
            event = map_update(update)
            if event is not None:
                self.on_event(event)
            return
        if method == "github.com/copilot/sessionEvent":
            self.on_event({"type": "session.event", "data": params})
            return
        request_id = message.get("id")
        if request_id is None:
            return  # notification
        if method in {"session/request_permission", "session/request_elicitation"}:
            self._respond_permission(request_id, method, params)
            return
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"unsupported client method: {method}"},
            }
        )

    def _respond_permission(self, request_id, method: str, params: dict) -> None:
        options = params.get("options") or []
        selected = None
        if self.permission == "allow":
            for preferred in ("allow_always", "allow_once", "allow"):
                for option in options:
                    if str(option.get("kind") or "").lower() == preferred:
                        selected = option.get("optionId")
                        break
                if selected:
                    break
        self.on_event(
            {
                "type": "session.permission",
                "data": {
                    "method": method,
                    "tool": (params.get("toolCall") or {}).get("title"),
                    "decision": "allow" if selected else "deny",
                },
            }
        )
        if selected:
            result = {"outcome": {"outcome": "selected", "optionId": selected}}
        else:
            result = {"outcome": {"outcome": "cancelled"}}
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def request(self, method: str, params: dict, timeout: float = 120.0) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            slot = {"event": threading.Event()}
            self._pending[request_id] = slot
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        if not slot["event"].wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise AcpTimeout(f"no response to {method} within {timeout:.0f}s")
        response = slot.get("response") or {}
        if "error" in response:
            raise AcpError(f"{method}: {response['error'].get('message')}")
        return response.get("result") or {}

    def notify(self, method: str, params: dict) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    # -- protocol --------------------------------------------------------
    def initialize(self, timeout: float = 60.0) -> dict:
        return self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "_meta": {
                        "github.com/copilot": {
                            "events": ["assistant.turn_start", "assistant.idle", "session.idle"]
                        }
                    }
                },
                "clientInfo": {"name": "agentsctl", "version": "0.2.0"},
            },
            timeout=timeout,
        )

    def new_session(self, cwd: Path, timeout: float = 120.0) -> str:
        result = self.request("session/new", {"cwd": str(cwd), "mcpServers": []}, timeout=timeout)
        session_id = result.get("sessionId")
        if not session_id:
            raise AcpError("session/new returned no sessionId")
        return session_id

    def load_session(self, session_id: str, cwd: Path, timeout: float = 120.0) -> str:
        result = self.request(
            "session/load", {"sessionId": session_id, "cwd": str(cwd), "mcpServers": []}, timeout=timeout
        )
        return result.get("sessionId") or session_id

    def prompt(self, session_id: str, text: str, timeout: float = 1800.0) -> dict:
        return self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
            timeout=timeout,
        )

    def cancel(self, session_id: str) -> None:
        try:
            self.notify("session/cancel", {"sessionId": session_id})
        except AcpError:
            pass


class EventSink:
    """Ordered, thread-safe bridge from the ACP reader thread to DB + transcript."""

    def __init__(self, db_path, run_id: str, transcript_path: Path):
        self.conn = db.connect(db_path)
        self.run_id = run_id
        self.transcript_path = Path(transcript_path)
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.transcript_path.open("a", encoding="utf-8")
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True, name="acp-sink")
        self._seq = 0
        self._thread.start()

    def push(self, event: dict) -> None:
        self._queue.put(event)

    def _run(self) -> None:
        batch: list[tuple[int, dict]] = []
        last_flush = time.monotonic()
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if batch and time.monotonic() - last_flush > 0.5:
                    self._flush(batch)
                    batch = []
                    last_flush = time.monotonic()
                continue
            if item is None:
                if batch:
                    self._flush(batch)
                return
            self._seq += 1
            event = dict(item)
            event.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            self._file.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._file.flush()
            batch.append((self._seq, event))
            if len(batch) >= 10:
                self._flush(batch)
                batch = []
                last_flush = time.monotonic()

    def _flush(self, batch: list[tuple[int, dict]]) -> None:
        rows = []
        for seq, event in batch:
            if db.is_ephemeral_event(event):
                continue
            payload = db.event_payload(event)
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            rows.append(
                (
                    self.run_id,
                    seq,
                    str(event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                    str(event.get("type") or "unknown"),
                    data.get("agentId"),
                    payload,
                )
            )
        try:
            self.conn.executemany(
                "INSERT INTO events(run_id, seq, ts, type, agent_id, payload) VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        except Exception:
            pass

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(timeout=10)
        self._file.close()
        self.conn.close()
