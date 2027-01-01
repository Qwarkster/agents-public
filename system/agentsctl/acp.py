"""Minimal ACP (Agent Client Protocol) client.

Used for ``runner: "acp"`` agents: the CLI runs as a long-lived ACP server, we
open or load a session, send one prompt, and forward every update into the same
event pipeline as job mode. This is what makes permission requests, cancellation
and richer live views possible.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from . import db, stop_policy
from .runlog import StdoutMirror


class AcpError(RuntimeError):
    """Protocol or process failure."""


class AcpTimeout(AcpError):
    """The agent did not answer in time."""


MAX_REMEMBERED_TOOL_NAMES = 512


def _remember_tool_name(tool_names: dict[str, str], call_id, name: str) -> None:
    key = str(call_id)
    tool_names.pop(key, None)
    tool_names[key] = str(name)
    while len(tool_names) > MAX_REMEMBERED_TOOL_NAMES:
        tool_names.pop(next(iter(tool_names)), None)


ACP_TOOL_OLD_KEYS = (
    "patch", "diff", "old_text", "oldText", "old_str", "old_string",
    "old_content", "before", "old",
)


def _parse_raw_payload(value):
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in ("{", "["):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return value
    return value


def _flatten_raw_payload(value):
    if not isinstance(value, dict):
        return value
    payload = dict(value)
    nested = payload.get("arguments")
    if isinstance(nested, str):
        text = nested.strip()
        if text[:1] in ("{", "["):
            try:
                nested = json.loads(text)
            except json.JSONDecodeError:
                nested = None
        else:
            nested = None
    if isinstance(nested, dict):
        payload.pop("arguments", None)
        merged = dict(nested)
        for key, item in payload.items():
            merged.setdefault(key, item)
        return merged
    return payload


def _tool_arguments(update: dict):
    """Carry rawInput/rawOpenAI and any top-level diff/old-text fields."""
    values: list[tuple[str, object]] = []
    for key in ("rawInput", "rawOpenAI"):
        raw = _parse_raw_payload(update.get(key))
        if raw in (None, "", {}, []):
            continue
        values.append((key, _flatten_raw_payload(raw)))
    if not values:
        return {
            key: update[key]
            for key in ACP_TOOL_OLD_KEYS
            if update.get(key) is not None
        }
    primary_key, primary = values[0]
    result = primary if len(values) == 1 else None
    if result is None:
        if isinstance(primary, dict):
            result = dict(primary)
        else:
            result = {primary_key: primary}
        for key, value in values[1:]:
            if isinstance(value, dict):
                for item_key, item_value in value.items():
                    result.setdefault(item_key, item_value)
            else:
                result.setdefault(key, value)
    if isinstance(result, dict):
        for key in ACP_TOOL_OLD_KEYS:
            if update.get(key) is not None:
                result.setdefault(key, update[key])
    return result


def map_update(update: dict, tool_names: dict[str, str] | None = None) -> dict | None:
    """Normalize an ACP session/update into our event vocabulary.

    ``tool_names`` is the session's ``toolCallId -> toolName`` map: starts
    record their name there and completions inherit it when the completion
    update itself carries no title/kind (e.g. resumed mid-call). Completions
    omit ``toolName`` when no name was ever seen.
    """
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
        call_id = update.get("toolCallId")
        name = update.get("title") or update.get("kind") or "tool"
        if tool_names is not None and call_id is not None:
            _remember_tool_name(tool_names, call_id, name)
        return {
            "type": "tool.execution_start",
            "data": {
                "toolName": name,
                "arguments": _tool_arguments(update),
                "toolCallId": call_id,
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
        call_id = update.get("toolCallId")
        name = None
        if tool_names is not None and call_id is not None:
            name = tool_names.get(str(call_id))
        if not name:
            name = update.get("title") or update.get("kind")
        data = {
            "success": status == "completed",
            "result": {"content": text[:8000]},
            "toolCallId": call_id,
        }
        arguments = _tool_arguments(update)
        if arguments:
            data["arguments"] = arguments
        if name:
            data["toolName"] = str(name)
        return {"type": "tool.execution_complete", "data": data}
    if kind == "plan":
        return {"type": "session.plan", "data": {"entries": update.get("entries") or []}}
    if kind == "available_commands_update":
        return None
    return {"type": "session.update", "data": update}


class ThoughtAggregator:
    """Coalesce consecutive ``assistant.thought_delta`` events into one.

    The client already renders consecutive chunks as one thinking block; doing
    it here keeps the transcript from paying one JSON line per streamed chunk.
    Event order is preserved: any non-thought event flushes buffered text
    first, and the session flushes when a request response (turn end) arrives.
    """

    def __init__(self) -> None:
        self._parts: list[str] = []

    def push(self, event: dict) -> list[dict]:
        if event.get("type") == "assistant.thought_delta":
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            text = str(data.get("content") or "")
            if text:
                self._parts.append(text)
            return []
        return [*self.flush(), event]

    def flush(self) -> list[dict]:
        if not self._parts:
            return []
        content = "".join(self._parts)
        self._parts.clear()
        return [{"type": "assistant.thought_delta", "data": {"content": content}}]

    def clear(self) -> None:
        self._parts.clear()


def _process_group_alive(pid: int) -> bool:
    try:
        own = os.getpgid(0)
    except OSError:
        return False
    if pid is None or int(pid) == own:
        return False
    try:
        os.killpg(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _signal_tree(proc: subprocess.Popen, sig: int) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    try:
        own = os.getpgid(0)
    except OSError:
        own = None
    if pgid is not None and pgid != own:
        try:
            os.killpg(pgid, sig)
            return
        except OSError:
            pass
    elif pgid is None and proc.pid != own:
        try:
            os.killpg(proc.pid, sig)
            return
        except OSError:
            pass
    try:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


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
        self._tool_names: dict[str, str] = {}
        self._thoughts = ThoughtAggregator()
        self._event_lock = threading.RLock()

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
            start_new_session=True,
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
        if proc is not None and (proc.poll() is None or _process_group_alive(proc.pid)):
            _signal_tree(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if proc.poll() is None or _process_group_alive(proc.pid):
                _signal_tree(proc, signal.SIGKILL)
                try:
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if self._stderr_reader is not None:
            self._stderr_reader.join(timeout=5)
        self.flush_pending_events()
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
                self._dispatch({"type": "raw", "data": {"text": line[:2000]}})
                continue
            if "method" in message:
                try:
                    self._handle_method(message)
                except Exception as exc:  # never kill the reader
                    self._dispatch(
                        {"type": "session.warning", "data": {"message": f"acp handler: {exc}"}}
                    )
            elif "id" in message:
                self._handle_response(message)

    def _dispatch(self, event: dict) -> None:
        with self._event_lock:
            for item in self._thoughts.push(event):
                self.on_event(item)

    def _dispatch_update(self, update: dict) -> None:
        with self._event_lock:
            event = map_update(update, self._tool_names)
            if event is not None:
                for item in self._thoughts.push(event):
                    self.on_event(item)

    def flush_pending_events(self) -> None:
        """Emit buffered thought text now (turn end, close)."""
        with self._event_lock:
            for item in self._thoughts.flush():
                self.on_event(item)

    def discard_pending_events(self) -> None:
        """Drop buffered thought text when a pooled session changes hands."""
        with self._event_lock:
            self._thoughts.clear()

    def _handle_response(self, message: dict) -> None:
        # A response closes the request/turn; flush thought before releasing
        # the caller so no chunk is left buffered past a turn boundary.
        self.flush_pending_events()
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
            self._dispatch_update(update)
            return
        if method == "github.com/copilot/sessionEvent":
            self._dispatch({"type": "session.event", "data": params})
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
        self._dispatch(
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
        with self._event_lock:
            self._tool_names.clear()
        result = self.request("session/new", {"cwd": str(cwd), "mcpServers": []}, timeout=timeout)
        session_id = result.get("sessionId")
        if not session_id:
            raise AcpError("session/new returned no sessionId")
        return session_id

    def load_session(self, session_id: str, cwd: Path, timeout: float = 120.0) -> str:
        # Clear before the request: a replayed session may re-announce its
        # in-flight tool starts and populate the map again.
        with self._event_lock:
            self._tool_names.clear()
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

    def __init__(self, db_path, run_id: str, transcript_path: Path, result_gate=None):
        self.conn = db.connect(db_path)
        self.run_id = run_id
        self.transcript_path = Path(transcript_path)
        # When set, per-attempt ``result`` events go to the transcript and the
        # gate instead of the live event stream (flush result event gate).
        self.result_gate = result_gate
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.transcript_path.open("a", encoding="utf-8")
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True, name="acp-sink")
        # Another phase of the same run (repair, fallback, verify) may already
        # have written events: continue the run's seq instead of restarting.
        self._seq = db.next_event_seq(self.conn, run_id) - 1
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
            event = dict(item)
            event.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            self._file.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._file.flush()
            if self.result_gate is not None and event.get("type") == "result":
                self.result_gate.hold(event)
                continue
            self._seq += 1
            batch.append((self._seq, event))
            if len(batch) >= 10:
                self._flush(batch)
                batch = []
                last_flush = time.monotonic()

    def _flush(self, batch: list[tuple[int, dict]]) -> None:
        items = [
            (seq, event)
            for seq, event in sorted(batch, key=lambda item: item[0])
            if not db.is_ephemeral_event(event)
        ]
        if not items:
            return
        try:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE run_id = ?",
                (str(self.run_id),),
            ).fetchone()
            floor = int(row["max_seq"] or 0)
            rows = []
            for seq, event in items:
                if seq <= floor:
                    seq = floor + 1
                floor = seq
                payload = db.event_payload(event)
                rows.append(
                    (
                        self.run_id,
                        seq,
                        str(event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                        str(event.get("type") or "unknown"),
                        stop_policy.event_agent_id(event),
                        payload,
                    )
                )
            with db.transaction(self.conn):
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
