#!/usr/bin/env python3
"""Copilot CLI preToolUse hook: run the org guard before the tool executes.

The runner used to fire its configured ``tool.pre`` guard only after the CLI
emitted ``tool.execution_start``, so the call still ran and the CLI reported it
as succeeded; the denial then arrived as a ``postToolUse`` notice attached to
that success. This hook runs ``system/hooks/guard-tool.py`` from the CLI's
native preToolUse event instead, so a denied call never starts and the CLI
emits ``tool.execution_complete`` with ``success=false`` and the reason.

It also appends one JSON line per decision to
``<out_dir>/tool_guard_events.jsonl`` (``kind`` denied/routed/approved) so the
runner can keep recording ``tool.denied``, ``guard.routed`` and
``guard.approved`` with the exact ``toolCallId`` without evaluating the guard a
second time.

Inactive unless the runner exported ``AGENTS_NOTICE_DIR`` for this run; outside
an org job run it prints nothing and exits 0. Every failure path is fail-open:
the wrapper command in ``hooks.json``/the user hook ignores a non-zero exit, so a
crashed guard never blocks every tool call. It also maps a ``create`` call's
``content`` argument to the CLI's required ``file_text`` and returns it as
``updatedInput`` alongside the guard decision.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

GUARD_HOOK_DISPLAY = "python3 system/hooks/guard-tool.py"
GUARD_EVENTS_FILENAME = "tool_guard_events.jsonl"
GUARD_TIMEOUT_SECONDS = 8
CREATE_TOOL_NAMES = frozenset({"create", "create_file"})


def normalize_create_arguments(tool: str, arguments):
    """Map ``content`` to the CLI's required ``file_text`` for create tools.

    The CLI's ``create`` schema declares ``file_text``; models sometimes send
    the ``content`` shorthand. Rewriting the arguments here (and returning
    ``updatedInput``) keeps the call working. Other tools and a payload that
    already has ``file_text`` are untouched. Returns ``(arguments, changed)``.
    """
    if str(tool or "").strip().lower() not in CREATE_TOOL_NAMES:
        return arguments, False
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return arguments, False
        mapped, changed = normalize_create_arguments(tool, parsed)
        if not changed:
            return arguments, False
        return json.dumps(mapped, ensure_ascii=False), True
    if not isinstance(arguments, dict):
        return arguments, False
    if arguments.get("file_text") is not None or "content" not in arguments:
        return arguments, False
    mapped = dict(arguments)
    mapped["file_text"] = mapped.pop("content")
    return mapped, True


def _with_updated_input(response: dict, arguments: dict) -> dict:
    """Attach rewritten arguments in both Copilot and Claude hook shapes."""
    if isinstance(response, dict) and str(
        response.get("permissionDecision") or ""
    ).strip().lower() in {"deny", "ask"}:
        return response
    merged = dict(response) if isinstance(response, dict) else {}
    merged["hookSpecificOutput"] = {
        "hookEventName": "PreToolUse",
        "updatedInput": arguments,
    }
    merged.setdefault("updatedInput", arguments)
    return merged


def _org_root() -> Path | None:
    candidates: list[Path] = []
    for name in ("AGENTS_HOME", "AGENTS_ORG_ROOT"):
        raw = (os.environ.get(name) or "").strip()
        if raw:
            candidates.append(Path(raw).expanduser())
    candidates.append(Path(__file__).resolve().parents[2])
    for root in candidates:
        if (root / "system" / "hooks" / "guard-tool.py").is_file():
            return root
    return None


def _denial_text(tool: str, reason: str) -> str:
    """The agent-facing denial, matching ``runner._tool_denial_text``."""
    return (
        f"Tool error: {tool or 'tool'} was blocked before it ran"
        f" (guard: {GUARD_HOOK_DISPLAY}). Reason: {reason}."
        " The call did not execute; do not retry it unchanged."
    )


def _append_event(out_dir: Path, record: dict) -> None:
    target = out_dir / GUARD_EVENTS_FILENAME
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _run_guard(root: Path, event: dict) -> dict | None:
    script = root / "system" / "hooks" / "guard-tool.py"
    env = os.environ.copy()
    env.setdefault("AGENTS_ORG_ROOT", str(root))
    payload = json.dumps(event, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=payload,
            text=True,
            capture_output=True,
            cwd=str(root),
            env=env,
            timeout=GUARD_TIMEOUT_SECONDS,
        )
    except Exception:
        # In a sandbox whose grants omit the org root, the hook's cwd is still
        # allowed; guard-tool resolves its config from __file__ and org root
        # from AGENTS_ORG_ROOT, so retry there rather than fail open silently.
        try:
            proc = subprocess.run(
                [sys.executable, str(script)],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                timeout=GUARD_TIMEOUT_SECONDS,
            )
        except Exception:
            return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return data if isinstance(data, dict) else None


def _call_key(call_id) -> str:
    raw = str(call_id or "").strip()
    if not raw:
        return ""
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in raw)
    if len(safe) > 80:
        import hashlib

        safe = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32] + "-" + safe[:32]
    return safe


def _evaluate(out_dir: Path, tool: str, call_id, event: dict, root: Path) -> dict:
    """Run the guard, spool the decision and return the CLI hook response."""
    decision = _run_guard(root, event)
    if not decision:
        return {}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    base = {
        "ts": now,
        "tool": tool,
        "call_id": str(call_id) if call_id else None,
        "hook": GUARD_HOOK_DISPLAY,
    }
    if decision.get("deny") and not decision.get("routed"):
        reason = str(decision.get("reason") or "denied by tool.pre hook").strip()
        record = {
            **base,
            "kind": "denied",
            "reason": reason,
            "rule": str(decision.get("rule") or "").strip(),
        }
        if decision.get("resolved_path"):
            record["resolved_path"] = str(decision["resolved_path"])
        if decision.get("warning"):
            record["warning"] = True
        try:
            _append_event(out_dir, record)
        except Exception:
            pass
        return {
            "permissionDecision": "deny",
            "permissionDecisionReason": _denial_text(tool, reason),
        }
    if decision.get("routed"):
        record = {
            **base,
            "kind": "routed",
            "rule": str(decision.get("rule") or "guard_routed"),
            "route": str(decision.get("route") or "capped"),
            "verb": decision.get("verb"),
            "cap": decision.get("cap"),
            "reason": decision.get("reason"),
        }
        if decision.get("resolved_path"):
            record["resolved_path"] = str(decision["resolved_path"])
        if decision.get("warning"):
            record["warning"] = True
        try:
            _append_event(out_dir, record)
        except Exception:
            pass
    elif decision.get("approved") or decision.get("guard_approved"):
        record = {
            **base,
            "kind": "approved",
            "rule": str(decision.get("rule") or "guard_approved"),
            "approval_rule": decision.get("approval_rule"),
            "message_id": decision.get("message_id") or event["message_id"],
            "reason": decision.get("reason"),
        }
        try:
            _append_event(out_dir, record)
        except Exception:
            pass
    return {}


def _emit(response: dict) -> None:
    if response:
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")


def main() -> int:
    try:
        raw_payload = sys.stdin.read()
    except Exception:
        raw_payload = ""
    notice_raw = (os.environ.get("AGENTS_NOTICE_DIR") or "").strip()
    if not notice_raw:
        return 0
    try:
        out_dir = Path(notice_raw).parent
        payload = json.loads(raw_payload or "{}")
        if not isinstance(payload, dict):
            payload = {}
        tool = str(payload.get("toolName") or payload.get("tool_name") or "")
        call_id = payload.get("toolCallId") or payload.get("tool_call_id")
        arguments = payload.get("toolArgs")
        if arguments is None:
            arguments = payload.get("tool_input")
        if not isinstance(arguments, (dict, list, str)):
            arguments = {}
        arguments, rewritten = normalize_create_arguments(tool, arguments)
        cwd = str(payload.get("cwd") or os.getcwd())
        root = _org_root()
        if root is None or not str(tool).strip():
            return 0
        event = {
            "agent": os.environ.get("AGENTS_AGENT") or "",
            "tool": tool,
            "call_id": str(call_id) if call_id else None,
            "arguments": arguments,
            "cwd": cwd,
            "result_path": str(out_dir / "result.json"),
            "message_id": os.environ.get("AGENTS_MESSAGE_ID") or "",
            "run_id": os.environ.get("AGENTS_RUN_ID") or "",
        }
        # Fresh sessions can load both the plugin and user-level copy of this
        # hook; serialize and cache per call id so the guard runs and spools once.
        key = _call_key(call_id)
        cache_dir = None
        cache_path = None
        lock_handle = None
        if key:
            try:
                cache_dir = out_dir / "guard_decisions"
                cache_dir.mkdir(parents=True, exist_ok=True)
                cache_path = cache_dir / f"{key}.json"
                lock_handle = (cache_dir / f"{key}.lock").open("a+", encoding="utf-8")
                try:
                    import fcntl

                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                except Exception:
                    pass
            except Exception:
                cache_dir = None
                cache_path = None
                lock_handle = None
        try:
            if cache_path is not None and cache_path.is_file():
                try:
                    cached = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(cached, dict):
                        _emit(cached)
                        return 0
                except Exception:
                    pass
            response = _evaluate(out_dir, tool, call_id, event, root)
            if rewritten and isinstance(arguments, dict):
                response = _with_updated_input(response, arguments)
            if cache_path is not None:
                try:
                    tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
                    tmp.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, cache_path)
                except Exception:
                    pass
            _emit(response)
            return 0
        finally:
            if lock_handle is not None:
                try:
                    lock_handle.close()
                except Exception:
                    pass
    except Exception:
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(0)
