"""Append-only per-run trace of tool calls (SI-014).

Each run writes ``runtime/runs/<run_id>/events.jsonl``: one JSON object per
line, appended as the run progresses. The file is never rewritten or
truncated, so a retry that reuses a run id keeps the earlier history.

Writes are best-effort: any failure disables tracing for that run instead of
failing the run.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

TRACE_DIRNAME = "runs"
TRACE_FILENAME = "events.jsonl"
ARGS_PREVIEW_LIMIT = 400
#: SI-157: the step name of one ``done`` run's recorded verify receipt.
VERIFY_STEP = "verify.receipt"
#: SI-194: the step name of one fallback-model switch.
MODEL_FALLBACK_STEP = "run.model_fallback"
SECRET_KEY = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|access[_-]?key|authorization|cookie|credential)",
    re.IGNORECASE,
)


def runs_dir(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / TRACE_DIRNAME


def trace_path(runtime_dir: Path, run_id: str) -> Path:
    return runs_dir(runtime_dir) / str(run_id) / TRACE_FILENAME


def redact(value, depth: int = 0):
    """Return a copy of ``value`` with secret-looking keys masked."""
    if depth > 6:
        return "..."
    if isinstance(value, dict):
        return {
            key: "[redacted]" if SECRET_KEY.search(str(key)) else redact(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, depth + 1) for item in value]
    return value


def args_digest(arguments) -> str:
    """Short, stable digest of the (redacted) arguments."""
    try:
        blob = json.dumps(redact(arguments), sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = repr(arguments)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:16]


def args_preview(arguments, limit: int = ARGS_PREVIEW_LIMIT) -> str:
    """Truncated JSON rendering of the (redacted) arguments."""
    try:
        text = json.dumps(redact(arguments), ensure_ascii=False, default=str)
    except Exception:
        text = repr(arguments)
    if len(text) > limit:
        return text[:limit] + "..."
    return text


def first_failing_line(output: object, limit: int = 240) -> str | None:
    """The first non-blank line of a failing verify's output, or None.

    The line is stripped of control characters and capped, so one long line
    cannot bloat the trace. No output means no failing line to name.
    """
    if not isinstance(output, str):
        return None
    for raw in output.splitlines():
        text = "".join(ch for ch in raw if ch == "\t" or not ch.isspace() or ch == " ").strip()
        if text:
            return text[:limit]
    return None


def _iso(ts) -> str:
    if isinstance(ts, str) and ts.strip():
        return ts
    from . import db

    return db.iso()


class RunTrace:
    """Best-effort writer for one run's ``events.jsonl``."""

    def __init__(self, runtime_dir: Path, run_id: str, message_id: str | None = None) -> None:
        self.path = trace_path(runtime_dir, run_id)
        self.run_id = str(run_id)
        self.message_id = message_id
        self.disabled = False
        self._pending: dict[str, tuple[float, str | None]] = {}
        self._open()

    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            self.disabled = True

    def record(self, event: dict, seq: int | None = None) -> None:
        """Append a line for a tool step. Never raises."""
        if self.disabled or not isinstance(event, dict):
            return
        try:
            self._record(event, seq)
        except Exception:
            self.disabled = True

    def _record(self, event: dict, seq: int | None) -> None:
        event_type = str(event.get("type") or "")
        if event_type not in (
            "tool.execution_start",
            "tool.execution_complete",
            "tool.denied",
            "guard.routed",
            "guard.rewritten",
            "guard.approved",
        ):
            return
        import time as _time

        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        tool = str(data.get("toolName") or data.get("name") or "tool")
        line: dict = {
            "ts": _iso(event.get("timestamp")),
            "run_id": self.run_id,
            "message_id": self.message_id,
            "seq": seq,
        }
        key = str(call_id) if call_id else f"{tool}:{seq}"
        if event_type == "tool.denied":
            line.update(
                {
                    "step": "tool.denied",
                    "tool": tool,
                    "call_id": key,
                    "status": "denied",
                    "reason": str(data.get("reason") or "")[:400],
                    "hook": str(data.get("hook") or "")[:200],
                }
            )
            if data.get("rule"):
                line["rule"] = str(data.get("rule"))
            # SI-248: shadowed-program trace keeps the resolved path only,
            # never environment values.
            if data.get("resolved_path"):
                line["resolved_path"] = str(data.get("resolved_path"))[:400]
            if data.get("warning"):
                line["warning"] = True
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
            return
        if event_type == "guard.routed":
            line.update(
                {
                    "step": "guard.routed",
                    "tool": tool,
                    "call_id": key,
                    "status": "routed",
                    "route": str(data.get("route") or "capped"),
                }
            )
            for key_name in ("rule", "verb", "hook", "reason", "resolved_path"):
                value = data.get(key_name)
                if value not in (None, ""):
                    line[key_name] = str(value)[:400]
            if data.get("rule"):
                line["rule"] = str(data.get("rule"))
            if data.get("cap") is not None:
                line["cap"] = data.get("cap")
            if data.get("warning"):
                line["warning"] = True
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
            return
        if event_type == "guard.rewritten":
            line.update(
                {
                    "step": "guard.rewritten",
                    "tool": tool,
                    "call_id": key,
                    "status": "rewritten",
                    "rule": str(data.get("rule") or "guard_rewritten")[:120],
                }
            )
            if data.get("rule"):
                line["rule"] = str(data.get("rule"))[:120]
            if data.get("hook"):
                line["hook"] = str(data.get("hook"))[:200]
            if data.get("bytes") is not None:
                line["bytes"] = int(data.get("bytes") or 0)
            if data.get("digest"):
                line["digest"] = str(data.get("digest"))[:80]
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
            return
        if event_type == "guard.approved":
            line.update(
                {
                    "step": "guard.approved",
                    "tool": tool,
                    "call_id": key,
                    "status": "approved",
                    "rule": str(data.get("rule") or "guard_approved")[:120],
                }
            )
            for key_name in ("approval_rule", "hook", "reason"):
                value = data.get(key_name)
                if value not in (None, ""):
                    limit = 400 if key_name == "reason" else 200
                    line[key_name] = str(value)[:limit]
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
            return
        if event_type == "tool.execution_start":
            arguments = data.get("arguments")
            line.update(
                {
                    "step": "tool.start",
                    "tool": tool,
                    "call_id": key,
                    "args_digest": args_digest(arguments),
                    "args": args_preview(arguments),
                    "status": "started",
                }
            )
            self._pending[key] = (_time.monotonic(), tool)
        else:
            started = self._pending.pop(key, None)
            status = "ok" if data.get("success", True) else "error"
            line.update(
                {
                    "step": "tool.complete",
                    "tool": started[1] if started else tool,
                    "call_id": key,
                    "status": status,
                }
            )
            if started is not None:
                line["duration_ms"] = round((_time.monotonic() - started[0]) * 1000, 1)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")


    def record_run(self, *, model: str | None, tier: str, extra: dict | None = None) -> None:
        """Append one per-run line naming the model and tier (SI-031).

        ``model`` is the configured value; ``None`` means the CLI default, so
        the line still records the tier. Never raises.
        """
        if self.disabled:
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "run.model",
                "model": model or "default",
                "tier": tier or "default",
                "status": "recorded",
            }
            if extra:
                line.update(extra)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_model_fallback(self, record: dict) -> None:
        """Append one fallback-model switch line (SI-194). Never raises.

        The line names both models, the trigger reason and the fallback
        attempt's duration so ``agentsctl show`` can surface the substitution.
        """
        if self.disabled or not isinstance(record, dict):
            return
        try:
            duration = record.get("duration_ms")
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": MODEL_FALLBACK_STEP,
                "tool": None,
                "status": "applied" if not record.get("failed") else "failed",
                "failed_model": str(record.get("failed_model") or "default"),
                "model": str(record.get("model") or "default"),
                "reason": str(record.get("reason") or "provider overload/server error"),
                "duration_ms": (
                    duration if isinstance(duration, (int, float)) and not isinstance(duration, bool)
                    else None
                ),
            }
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_verify(self, result: dict) -> None:
        """Append one verify-receipt line (SI-157). Never raises.

        A run with no verify command records nothing: ``agentsctl show`` says
        ``none`` from the absent line. One line per executed verify names the
        command, exit code, duration and the first failing line, with
        ``status`` ``ok`` or ``failed``.
        """
        if self.disabled or not isinstance(result, dict):
            return
        command = str(result.get("command") or "").strip()
        if not command:
            return
        try:
            duration = result.get("duration_ms")
            exit_code = result.get("exit_code")
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "verify.receipt",
                "tool": command,
                "status": "ok" if exit_code == 0 else "failed",
                "exit_code": exit_code,
                "duration_ms": duration if isinstance(duration, (int, float)) else None,
                "first_failing_line": (
                    None if exit_code == 0 else first_failing_line(result.get("output_tail"))
                ),
            }
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_prompt(self, meta: dict) -> None:
        """Append one prompt-assembly line. Never raises."""
        if self.disabled or not isinstance(meta, dict):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "prompt.assembled",
                "status": "ok",
            }
            for key in (
                "agent",
                "duration_ms",
                "bytes",
                "static_bytes",
                "journal_cap",
                "journal_injected",
                "memory_items",
                "memory_full_values",
                "memory_index_items",
                "memory_bytes",
                "memory_keys",
                "memory.fallback",
                "deduped",
                "project_notes_bytes",
                "project_notes_cap",
                "skills_index_items",
                "skills_index_bytes",
                "skills_index_cap",
                "triggered_skill_items",
                "triggered_skill_bytes",
                "triggered_skill_cap",
                "triggered_skills",
                "skill_triggers",
                "skill_bytes",
                "skill_loads",
                "skill_body_cap",
                "skill_body_warnings",
                "preflight_bytes",
                "preflight_cap",
                "repo_map_bytes",
                "repo_map_cap",
                "repo_map_files",
                "repo_map_symbols",
                "limits_bytes",
                "limits_turn_budget",
                "limits_repeat_calls",
                "task_budget_tokens",
                "task_budget_spent",
                "task_budget_remaining",
                "task_budget_bytes",
                "message_original_bytes",
                "message_bytes",
                "message_stripped_bytes",
                "message_trimmed",
                "message_quoted_blocks",
                "message_boilerplate_blocks",
                "message_start_context",
                "message_start_context_bytes",
                "message_start_context_digest",
                "message_start_context_hooks",
                "message_start_context_errors",
                "message_start_context_truncated",
                # SI-190: captured human-answer candidates on the prompt tail.
                "human_answers",
                "human_answers_items",
                "human_answers_bytes",
                "human_answers_digest",
                "human_answers_suppressed",
                "human_answers_truncated",
                # SI-037 replay/compaction counters: without these the run trace
                # cannot show that a fresh session was replayed or what the
                # compaction saved.
                "history_turns",
                "history_turns_compacted",
                "history_keep_turns",
                "history_compacted",
                "history_compacted_bytes",
                "history_saved_bytes",
                "history_saved_bytes_by_class",
                "history_trigger",
                "handoff_pre_hook_calls",
                "handoff_written_bytes",
                "handoff_injected_bytes",
                "handoff_error",
            ):
                if key in meta:
                    line[key] = meta[key]
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_skill(self, result: dict) -> None:
        """Append one skill-body load line (SI-146, SI-151). Never raises.

        One line per loaded skill body naming its bytes, the run total,
        whether the body is over ``skill_bytes`` and the load source
        (``explicit`` for a skill tool call), plus any
        ``metadata.superseded_by`` successor; the advisory warning is a
        separate ``session.warning`` event and never changes the load.
        """
        if self.disabled or not isinstance(result, dict):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "skill.loaded",
                "skill": str(result.get("skill") or ""),
                "bytes": int(result.get("bytes") or 0),
                "cap": int(result.get("cap") or 0),
                "over_cap": bool(result.get("over_cap")),
                "total_bytes": int(result.get("total_bytes") or 0),
                "loads": int(result.get("loads") or 0),
                "source": str(result.get("source") or "explicit"),
                "status": "warn" if result.get("over_cap") else "ok",
            }
            if result.get("superseded_by"):
                line["superseded_by"] = str(result.get("superseded_by"))
                line["deprecated"] = True
            if result.get("context_bytes"):
                line["context_bytes"] = int(result.get("context_bytes") or 0)
            resources = result.get("resources")
            if isinstance(resources, (list, tuple)) and resources:
                line["resources"] = [str(item) for item in resources]
            if result.get("resources_truncated"):
                line["resources_truncated"] = 1
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_skill_trigger(self, result: dict) -> None:
        """Append one trigger-matched skill load line (SI-189). Never raises.

        Records the matched trigger (keyword/command, path glob or explicit
        ``/skill-name``), its source, which fixture path matched it, and the
        capped body bytes; never the body.
        """
        if self.disabled or not isinstance(result, dict):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "skill.triggered",
                "skill": str(result.get("skill") or ""),
                "trigger": str(result.get("trigger") or ""),
                "trigger_kind": str(result.get("trigger_kind") or ""),
                "matched_trigger": str(result.get("trigger") or ""),
                "matched": str(result.get("matched") or ""),
                "bytes": int(result.get("bytes") or 0),
                "cap": int(result.get("cap") or 0),
                "over_cap": bool(result.get("truncated")),
                "truncated": 1 if result.get("truncated") else 0,
                "source": str(
                    result.get("source")
                    or (
                        "explicit"
                        if str(result.get("trigger_kind") or "") == "explicit"
                        else "model"
                    )
                ),
                "status": "warn" if result.get("truncated") else "ok",
            }
            if result.get("path"):
                line["path"] = str(result.get("path"))
            if result.get("context_bytes"):
                line["context_bytes"] = int(result.get("context_bytes") or 0)
            resources = result.get("resources")
            if isinstance(resources, (list, tuple)) and resources:
                line["resources"] = [str(item) for item in resources]
            if result.get("resources_truncated"):
                line["resources_truncated"] = 1
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_setup(self, result: dict) -> None:
        """Append the project-setup preflight lines (SI-096). Never raises.

        One ``setup.preflight`` line carries the skipped-vs-ran decision and
        one ``setup.command`` line per command carries its duration and exit.
        """
        if self.disabled or not isinstance(result, dict):
            return
        if result.get("status") in (None, "none"):
            return
        try:
            base = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
            }
            lines = [
                {
                    **base,
                    "step": "setup.preflight",
                    "status": str(result.get("status") or "unknown"),
                    "project": result.get("project"),
                    "checkout": result.get("checkout"),
                    "reason": result.get("reason"),
                    "command_count": len(result.get("commands") or []),
                    "duration_ms": result.get("duration_ms"),
                }
            ]
            for step in result.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                lines.append(
                    {
                        **base,
                        "step": "setup.command",
                        "tool": str(step.get("command") or ""),
                        "status": str(step.get("status") or "error"),
                        "exit_code": step.get("exit_code"),
                        "duration_ms": step.get("duration_ms"),
                        "output": str(step.get("output") or "")[-400:],
                    }
                )
            with self.path.open("a", encoding="utf-8") as handle:
                for line in lines:
                    handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_wip(self, result: dict) -> None:
        """Append one WIP checkpoint line (SI-098). Never raises."""
        if self.disabled or not isinstance(result, dict):
            return
        if not result.get("commit"):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "wip.checkpoint",
                "status": str(result.get("status") or "ok"),
                "commit": str(result.get("commit")),
                "files": result.get("files"),
                "branch": result.get("branch"),
            }
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_hook(self, result: dict) -> None:
        """Append one lifecycle-hook line (SI-016). Never raises."""
        if self.disabled or not isinstance(result, dict):
            return
        try:
            line = {
                "ts": _iso(result.get("ts")),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": f"hook.{result.get('event') or 'unknown'}",
                "tool": str(result.get("command") or "")[:200],
                "status": str(result.get("status") or "error"),
                "exit_code": result.get("exit_code"),
                "duration_ms": result.get("duration_ms"),
                "stdout": result.get("stdout") or "",
                "stderr": result.get("stderr") or "",
            }
            for key in (
                "async",
                "timeout",
                "source",
                "project",
                "tool_post_context",
                "tool_post_context_bytes",
                "tool_post_context_digest",
                "tool_post_context_hooks",
                "tool_post_context_errors",
                "tool_post_context_truncated",
                "tool_fail_context",
                "tool_fail_context_bytes",
                "tool_fail_context_digest",
                "tool_fail_context_hooks",
                "tool_fail_context_errors",
                "tool_fail_context_truncated",
                # SI-219: compact.post counters on the hook trace line.
                "before_bytes",
                "after_bytes",
                "turns",
                "keep_turns",
                "turns_compacted",
            ):
                if key in result:
                    line[key] = result[key]
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_result_pre(self, decision: dict) -> None:
        """Append one pre-finalize ``result.pre`` decision line (SI-200).

        ``status`` is ``continue`` when the decision triggered the single bounded
        continuation turn and ``ignored`` when the cap or run state rejected it.
        Never raises.
        """
        if self.disabled or not isinstance(decision, dict):
            return
        try:
            status = "continue" if decision.get("continue") else "ignored"
            line = {
                "ts": _iso(decision.get("ts")),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "result.pre",
                "status": status,
                "action": status,
                "hook": str(decision.get("hook") or "")[:200],
                "reason": str(decision.get("reason") or "")[:400],
                "continuation": int(decision.get("continuation") or 0),
            }
            if decision.get("rule"):
                line["rule"] = str(decision.get("rule"))[:120]
            if decision.get("ignored_reason"):
                line["ignored_reason"] = str(decision.get("ignored_reason"))[:200]
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_result_schema(self, result: dict) -> None:
        """Append one result-schema decision line (SI-239).

        ``status`` is ``ok`` when the result satisfied the task's declared
        ``refs.result_schema`` and ``rejected`` when it still failed after the
        repair attempt. Never raises.
        """
        if self.disabled or not isinstance(result, dict):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "result_schema",
                "status": "rejected" if result.get("rejected") else "ok",
                "fields": [
                    str(name) for name in (result.get("fields") or []) if isinstance(name, str)
                ][:32],
            }
            if result.get("rejected"):
                line["errors"] = [
                    str(error)[:300]
                    for error in (result.get("errors") or [])
                    if isinstance(error, str)
                ][:32]
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_tool_context(self, meta: dict) -> None:
        """Append one tool.post hook context line (SI-169). Never raises."""
        if self.disabled or not isinstance(meta, dict):
            return
        if not meta.get("tool_post_context"):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "tool.post.context",
                "status": "ok",
            }
            for key in (
                "tool",
                "call_id",
                "tool_post_context",
                "tool_post_context_bytes",
                "tool_post_context_digest",
                "tool_post_context_hooks",
                "tool_post_context_errors",
                "tool_post_context_truncated",
            ):
                if key in meta:
                    line[key] = meta[key]
            if "tool_post_context_bytes" in meta:
                line["bytes"] = meta["tool_post_context_bytes"]
            if "tool_post_context_digest" in meta:
                line["digest"] = meta["tool_post_context_digest"]
            if meta.get("tool_post_context_truncated"):
                line["truncated"] = 1
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True

    def record_tool_fail_context(self, meta: dict) -> None:
        """Append one tool.fail hook context line (SI-188). Never raises."""
        if self.disabled or not isinstance(meta, dict):
            return
        if not meta.get("tool_fail_context"):
            return
        try:
            line = {
                "ts": _iso(None),
                "run_id": self.run_id,
                "message_id": self.message_id,
                "step": "tool.fail.context",
                "status": "ok",
            }
            for key in (
                "tool",
                "call_id",
                "tool_fail_context",
                "tool_fail_context_bytes",
                "tool_fail_context_digest",
                "tool_fail_context_hooks",
                "tool_fail_context_errors",
                "tool_fail_context_truncated",
            ):
                if key in meta:
                    line[key] = meta[key]
            if "tool_fail_context_bytes" in meta:
                line["bytes"] = meta["tool_fail_context_bytes"]
            if "tool_fail_context_digest" in meta:
                line["digest"] = meta["tool_fail_context_digest"]
            if meta.get("tool_fail_context_truncated"):
                line["truncated"] = 1
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except Exception:
            self.disabled = True


def _read_trace_file(path: Path) -> list[dict]:
    """Parsed trace lines, skipping blank, corrupt and truncated lines."""
    entries: list[dict] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
    except OSError:
        return []
    return entries


def read_trace(runtime_dir: Path, run_id: str) -> list[dict]:
    """Read a run's trace, skipping malformed lines. Missing file -> []."""
    return _read_trace_file(trace_path(runtime_dir, run_id))


def read_trace_status(runtime_dir: Path, run_id: str) -> tuple[bool, list[dict]]:
    """``(trace present, parsed lines)`` for one run.

    Present means the file exists, even when it holds no usable lines. A
    missing file is ``(False, [])``; a truncated last line is skipped.
    """
    path = trace_path(runtime_dir, run_id)
    return path.is_file(), _read_trace_file(path)
