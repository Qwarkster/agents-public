"""Live turn and token telemetry for run payloads (Following panel).

The panel needs the current turn, a run's running token total and the last
API call's token count without recomputing provider accounting from raw
events. This module produces one additive, secret-free snapshot for a run:

* live job runs read ``runtime/out/<run>/usage.json`` (lastCall*, cumulative
  modelMetrics totals and request counts) when it exists;
* live ACP/codex runs (no usage file yet) and any run before the file lands
  fold the durable event rows: ``assistant.turn_start``/``turn_end`` turn
  ids, ``assistant.message`` outputTokens, ``tool.execution_complete``
  ``toolTelemetry.metrics.context_current_tokens`` and
  ``session.usage_checkpoint`` credit counters;
* finished runs use the stored ``runs.tokens_json`` snapshot (token split and
  per-model ``models`` totals) and fall back to the last event call for the
  last-call count when the stored row predates lastCall capture.

Every field returned here is a bounded number or short identifier. No file
paths, event content, credentials or raw provider payloads are included.

Shape added to a run payload (and to ``/api/overview`` active rows and
``/api/state`` active rows)::

    {
      "turns": 27,
      "turn_limit": 120,
      "turn_id": "26",
      "usage": {
        "running_total": 4321940,
        "last_call": 120278,
        "last_call_input": 119870,
        "last_call_output": 408,
        "requests": 37,
        "lastCallInputTokens": 119870,
        "lastCallOutputTokens": 408,
        "totalUserRequests": 1,
        "totalNanoAiu": 0,
        "modelMetrics": {
          "deepseek/deepseek-v4.1-flash": {
            "usage": {"inputTokens": 3187780, "outputTokens": 41565,
                      "cacheReadTokens": 2639616, "cacheWriteTokens": 0},
            "requests": {"count": 37}
          }
        }
      }
    }

``running_total`` is the canonical provider token total (input + output +
reasoning, cache hits counted once inside input). The camelCase keys and
``modelMetrics`` mirror usage.json so the panel's existing usage folding can
consume the snapshot directly.

Run timing telemetry is additive to the same payloads (``duration_ms`` and
``timing``): model/API wait per turn and in total, phase durations (prompt
assembly, model wait, tool execution, verify, settle) and per-tool call
duration statistics (count, total, p50, p90, max). It folds the durable
``events`` rows plus the append-only ``runtime/runs/<run>/events.jsonl`` trace
and returns only bounded numbers and short identifiers. ``AGENTS_RUN_TIMING=off``
skips the fold and returns ``{"enabled": false}`` timing.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import db, metrics, stop_policy, trace

MAX_IDENTIFIER_LENGTH = 64
MAX_MODEL_NAME_LENGTH = 120
MAX_USAGE_FILE_BYTES = 1_000_000
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_USAGE_EVENT_TYPES = (
    "assistant.turn_start",
    "assistant.turn_end",
    "assistant.message",
    "tool.execution_complete",
    "session.usage_checkpoint",
)
#: SQL predicate: the row belongs to the main agent, not a spawned subagent.
#: Mirrors ``stop_policy.is_subagent_event``: any non-empty ``agentId`` (top
#: level or inside data) or ``data.parentToolCallId`` marks child work.
_MAIN_AGENT_CONDITION = """(
    CASE WHEN json_valid(payload) THEN
        COALESCE(TRIM(json_extract(payload, '$.agentId')), '') = ''
        AND COALESCE(TRIM(json_extract(payload, '$.data.agentId')), '') = ''
        AND COALESCE(TRIM(json_extract(payload, '$.data.parentToolCallId')), '') = ''
    ELSE 1 END
)"""
_USAGE_EVENT_SQL = """
SELECT type,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.turnId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.outputTokens') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.inputTokens') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.input_tokens') END,
       CASE WHEN json_valid(payload)
            THEN json_extract(payload, '$.data.toolTelemetry.metrics.context_current_tokens')
       END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.totalNanoAiu') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.totalPremiumRequests') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.agentId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.agentId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.parentToolCallId') END
FROM events
WHERE run_id = ? AND type IN (?, ?, ?, ?, ?)
ORDER BY seq
"""
_TURN_STARTS_SQL = f"""
SELECT COALESCE(SUM(CASE WHEN {_MAIN_AGENT_CONDITION} THEN 1 ELSE 0 END), 0),
       COALESCE(SUM(CASE WHEN {_MAIN_AGENT_CONDITION} THEN 0 ELSE 1 END), 0)
FROM events WHERE run_id = ? AND type = 'assistant.turn_start'
"""
_LATEST_TURN_SQL = """
SELECT CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.turnId') END
FROM events
WHERE run_id = ? AND payload IS NOT NULL
  AND type = 'assistant.turn_start'
  AND {main}
  AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.turnId') END IS NOT NULL
ORDER BY seq DESC LIMIT 1
""".format(main=_MAIN_AGENT_CONDITION)

RUN_TIMING_FLAG = "AGENTS_RUN_TIMING"
MAX_TOOL_NAME_LENGTH = 120
MAX_TIMING_TURNS = 500
MAX_TIMING_TOOLS = 64
MAX_TRACE_FILE_BYTES = 16_000_000
_TIMING_EVENT_TYPES = (
    "assistant.turn_start",
    "assistant.turn_end",
    "model.call_start",
    "model.call_finished",
    "model.call_failure",
    "tool.execution_start",
    "tool.execution_complete",
    "result",
)
_TIMING_EVENT_SQL = """
SELECT seq, ts, type,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.turnId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.toolCallId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.toolName') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.dispatchDurationMs') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.durationMs') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.success') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.outcome') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.usage.totalApiDurationMs') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.agentId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.agentId') END,
       CASE WHEN json_valid(payload) THEN json_extract(payload, '$.data.parentToolCallId') END
FROM events
WHERE run_id = ? AND type IN (?, ?, ?, ?, ?, ?, ?, ?)
ORDER BY seq
"""
_RUN_WINDOW_SQL = "SELECT started_at, ended_at FROM runs WHERE id = ?"


def _count(value) -> int | None:
    """Non-negative integer from a JSON number; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return max(0, int(value))


def _identifier(value, limit: int) -> str | None:
    """Bounded printable identifier (turn id, model name); None when empty."""
    if value is None:
        return None
    text = "".join(ch for ch in str(value) if ch >= " " and ch != "\x7f").strip()
    if not text:
        return None
    return text[:limit]


def _blank_usage() -> dict:
    return {
        "running_total": 0,
        "last_call": 0,
        "last_call_input": 0,
        "last_call_output": 0,
        "requests": 0,
    }


def _set_last_call(snap: dict, input_tokens, output_tokens) -> None:
    if input_tokens is None and output_tokens is None:
        return
    last_in = int(input_tokens or 0)
    last_out = int(output_tokens or 0)
    snap["last_call_input"] = last_in
    snap["last_call_output"] = last_out
    snap["last_call"] = last_in + last_out
    snap["lastCallInputTokens"] = last_in
    snap["lastCallOutputTokens"] = last_out


def _model_metrics(raw) -> dict | None:
    """Whitelist usage.json's ``modelMetrics`` down to numeric token counts."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, dict] = {}
    for name, block in raw.items():
        key = _identifier(name, MAX_MODEL_NAME_LENGTH)
        if key is None or not isinstance(block, dict):
            continue
        usage = block.get("usage") if isinstance(block.get("usage"), dict) else {}
        tokens = {}
        for field in (
            "inputTokens",
            "outputTokens",
            "cacheReadTokens",
            "cacheWriteTokens",
            "reasoningTokens",
        ):
            number = _count(usage.get(field))
            if number is not None:
                tokens[field] = number
        requests = block.get("requests")
        count = _count(requests.get("count")) if isinstance(requests, dict) else None
        entry: dict = {}
        if tokens:
            entry["usage"] = tokens
        if count is not None:
            entry["requests"] = {"count": count}
        if entry:
            out[key] = entry
    return out or None


def _models_as_metrics(raw) -> dict | None:
    """Convert stored ``tokens_json.models`` totals into modelMetrics + requests."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, dict] = {}
    for name, item in raw.items():
        key = _identifier(name, MAX_MODEL_NAME_LENGTH)
        if key is None or not isinstance(item, dict):
            continue
        tokens = {}
        for field in (
            "inputTokens",
            "outputTokens",
            "cacheReadTokens",
            "cacheWriteTokens",
            "reasoningTokens",
        ):
            number = _count(item.get(field))
            if number is not None:
                tokens[field] = number
        requests = _count(item.get("requests"))
        entry: dict = {}
        if tokens:
            entry["usage"] = tokens
        if requests is not None:
            entry["requests"] = {"count": requests}
        if entry:
            out[key] = entry
    return out or None


def _model_totals(model_metrics: dict | None) -> tuple[int, int]:
    """(running total, request count) from modelMetrics entries."""
    total = 0
    requests = 0
    for entry in (model_metrics or {}).values():
        usage = entry.get("usage") or {}
        total += (
            int(usage.get("inputTokens") or 0)
            + int(usage.get("outputTokens") or 0)
            + int(usage.get("reasoningTokens") or 0)
        )
        requests += int((entry.get("requests") or {}).get("count") or 0)
    return total, requests


def _premium_requests(data: dict):
    """Premium-request count from any source spelling.

    usage.json carries ``totalPremiumRequests`` on some provider builds but
    ``totalPremiumRequestCost`` on the current CLI; a finished run's stored
    tokens_json carries ``premiumRequests`` (runner._summarise_usage).
    """
    for key in ("totalPremiumRequests", "totalPremiumRequestCost", "premiumRequests"):
        value = _count(data.get(key))
        if value is not None:
            return value
    return None


def _snapshot_from_usage_data(data) -> dict:
    """Safe snapshot from a usage.json-shaped dict (live job or codex)."""
    snap = _blank_usage()
    if not isinstance(data, dict):
        return snap
    model_metrics = _model_metrics(data.get("modelMetrics"))
    if model_metrics:
        snap["modelMetrics"] = model_metrics
        snap["running_total"], snap["requests"] = _model_totals(model_metrics)
    else:
        top = metrics.token_split(data)["total"]
        if top:
            snap["running_total"] = int(top)
    _set_last_call(
        snap,
        _count(data.get("lastCallInputTokens")),
        _count(data.get("lastCallOutputTokens")),
    )
    user_requests = _count(data.get("totalUserRequests"))
    if user_requests is not None:
        snap["totalUserRequests"] = user_requests
    nano = _count(data.get("totalNanoAiu"))
    if nano is not None:
        snap["totalNanoAiu"] = nano
    premium = _premium_requests(data)
    if premium is not None:
        snap["totalPremiumRequests"] = premium
    return snap


def _snapshot_from_tokens(tokens) -> dict:
    """Safe snapshot from a finished run's stored ``tokens_json``."""
    snap = _blank_usage()
    if not isinstance(tokens, dict) or not tokens:
        return snap
    model_metrics = _models_as_metrics(tokens.get("models"))
    if model_metrics:
        snap["modelMetrics"] = model_metrics
        model_total, requests = _model_totals(model_metrics)
        snap["requests"] = requests
    has_top = any(k in tokens for k in ("inputTokens", "outputTokens", "reasoningTokens"))
    if has_top:
        snap["running_total"] = int(metrics.token_split(tokens)["total"])
    elif model_metrics:
        snap["running_total"] = model_total
    _set_last_call(
        snap,
        _count(tokens.get("lastCallInputTokens")),
        _count(tokens.get("lastCallOutputTokens")),
    )
    user_requests = _count(tokens.get("totalUserRequests"))
    if user_requests is not None:
        snap["totalUserRequests"] = user_requests
    nano = _count(tokens.get("totalNanoAiu"))
    if nano is not None:
        snap["totalNanoAiu"] = nano
    premium = _premium_requests(tokens)
    if premium is not None:
        snap["totalPremiumRequests"] = premium
    return snap


def _empty_event_state() -> dict:
    return {
        "turn_starts": 0,
        "subagent_turn_starts": 0,
        "turn_id": None,
        "calls": 0,
        "call_input_total": 0,
        "call_output_total": 0,
        "last_call_input": 0,
        "last_call_output": 0,
        "last_call": 0,
        "context_tokens": 0,
        "nano_aiu": None,
        "premium_requests": None,
    }


def _row_is_subagent(row, indexes=(8, 9, 10)) -> bool:
    """True when the projected event row carries a subagent marker."""
    for index in indexes:
        if index < len(row) and row[index] is not None and str(row[index]).strip():
            return True
    return False


def _fold_event_row(state: dict, row) -> None:
    event_type = row[0]
    subagent = _row_is_subagent(row)
    turn_id = _identifier(row[1], MAX_IDENTIFIER_LENGTH)
    if turn_id and not subagent:
        state["turn_id"] = turn_id
    if event_type == "assistant.turn_start":
        if subagent:
            state["subagent_turn_starts"] += 1
        else:
            state["turn_starts"] += 1
    elif event_type == "tool.execution_complete":
        context = _count(row[5])
        if context is not None:
            state["context_tokens"] = context
    elif event_type == "assistant.message":
        output = _count(row[2])
        explicit_input = _count(row[3])
        if explicit_input is None:
            explicit_input = _count(row[4])
        input_tokens = explicit_input if explicit_input is not None else state["context_tokens"]
        if output is not None or explicit_input is not None:
            in_count = int(input_tokens or 0)
            out_count = int(output or 0)
            state["call_input_total"] += in_count
            state["call_output_total"] += out_count
            state["last_call_input"] = in_count
            state["last_call_output"] = out_count
            state["last_call"] = in_count + out_count
            state["calls"] += 1
    elif event_type == "session.usage_checkpoint":
        nano = _count(row[6])
        premium = _count(row[7])
        if nano is not None:
            state["nano_aiu"] = nano
        if premium is not None:
            state["premium_requests"] = premium


def _event_state(conn, run_id: str) -> dict:
    """Fold one run's durable events into turn and token counters."""
    state = _empty_event_state()
    if not run_id:
        return state
    try:
        rows = conn.execute(_USAGE_EVENT_SQL, (run_id, *_USAGE_EVENT_TYPES)).fetchall()
    except (sqlite3.Error, TypeError, ValueError):
        return state
    for row in rows:
        _fold_event_row(state, row)
    return state


def _turn_state_full(conn, run_id: str) -> tuple[int, int, str | None]:
    """(main turn_start count, subagent turn_start count, latest main turnId).

    Subagent turns are counted separately so the budget-facing count and the
    panel's current turn always describe the main agent; child turns carry
    ``agentId``/``parentToolCallId`` and restart turnIds at 0 per worker.
    """
    if not run_id:
        return 0, 0, None
    turn_starts = 0
    subagent_turns = 0
    try:
        count_row = conn.execute(_TURN_STARTS_SQL, (run_id,)).fetchone()
        if count_row is not None:
            turn_starts = int(count_row[0] or 0)
            subagent_turns = int(count_row[1] or 0)
    except (sqlite3.Error, IndexError, TypeError, ValueError):
        turn_starts = 0
        subagent_turns = 0
    turn_id = None
    try:
        row = conn.execute(_LATEST_TURN_SQL, (run_id,)).fetchone()
        turn_id = _identifier(row[0], MAX_IDENTIFIER_LENGTH) if row is not None else None
    except sqlite3.Error:
        turn_id = None
    return turn_starts, subagent_turns, turn_id


def _turn_state(conn, run_id: str) -> tuple[int, str | None]:
    """(main assistant.turn_start count, latest main turnId) without payload loads."""
    turn_starts, _subagent_turns, turn_id = _turn_state_full(conn, run_id)
    return turn_starts, turn_id


def _turn_number(turn_starts: int, turn_id: str | None) -> int:
    """Current turn number: turn_start count, or 1-based numeric turnId."""
    numeric = int(turn_id) + 1 if turn_id and turn_id.isdigit() else 0
    return max(int(turn_starts or 0), numeric)


def _fill_from_events(snap: dict, state: dict) -> dict:
    if not snap.get("running_total") and state["calls"]:
        snap["running_total"] = state["call_input_total"] + state["call_output_total"]
    if not snap.get("last_call") and state["last_call"]:
        _set_last_call(snap, state["last_call_input"], state["last_call_output"])
    if not snap.get("requests") and state["calls"]:
        snap["requests"] = state["calls"]
    if "totalNanoAiu" not in snap and state["nano_aiu"] is not None:
        snap["totalNanoAiu"] = state["nano_aiu"]
    if "totalPremiumRequests" not in snap and state["premium_requests"] is not None:
        snap["totalPremiumRequests"] = state["premium_requests"]
    return snap


def _snapshot_from_events(state: dict) -> dict:
    snap = _blank_usage()
    snap["running_total"] = state["call_input_total"] + state["call_output_total"]
    snap["requests"] = state["calls"]
    _set_last_call(snap, state["last_call_input"], state["last_call_output"])
    if state["nano_aiu"] is not None:
        snap["totalNanoAiu"] = state["nano_aiu"]
    if state["premium_requests"] is not None:
        snap["totalPremiumRequests"] = state["premium_requests"]
    return snap


def timing_enabled(settings) -> bool:
    """True unless ``AGENTS_RUN_TIMING`` explicitly turns the timing fold off."""
    getter = getattr(settings, "get_bool", None)
    if not callable(getter):
        return True
    try:
        return bool(getter(RUN_TIMING_FLAG, True))
    except Exception:
        return True


def _iso_ms(value) -> float | None:
    """UTC epoch milliseconds from an ISO timestamp; None for unusable input."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.timestamp() * 1000.0
    except (OverflowError, OSError, ValueError):
        return None


def _elapsed_ms(start_ms, end_ms) -> float | None:
    """Non-negative millisecond delta, rounded to 0.1 ms."""
    if start_ms is None or end_ms is None:
        return None
    return round(max(0.0, end_ms - start_ms), 1)


def _duration_ms(value) -> float | None:
    """Non-negative numeric millisecond duration; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return round(max(0.0, float(value)), 1)


def _percentile_ms(ordered: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile of already sorted durations."""
    if not ordered:
        return None
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return round(ordered[index], 1)


def _timing_trace_lines(settings, run_id: str) -> list[dict]:
    """Parsed trace lines for one run; empty when absent or over the cap."""
    if not run_id or not _RUN_ID_RE.fullmatch(run_id):
        return []
    runtime_dir = getattr(settings, "runtime_dir", None)
    if runtime_dir is None:
        return []
    root = Path(runtime_dir)
    try:
        if trace.trace_path(root, run_id).stat().st_size > MAX_TRACE_FILE_BYTES:
            return []
    except OSError:
        return []
    return trace.read_trace(root, run_id)


def _tool_stats(values_by_tool: dict[str, list[float]]) -> dict:
    """Per-tool call count, total, p50, p90 and max, keyed by tool name."""
    stats: dict[str, dict] = {}
    for tool, values in values_by_tool.items():
        if not values:
            continue
        ordered = sorted(float(value) for value in values)
        stats[tool] = {
            "count": len(ordered),
            "total_ms": round(sum(ordered), 1),
            "p50_ms": _percentile_ms(ordered, 0.50),
            "p90_ms": _percentile_ms(ordered, 0.90),
            "max_ms": round(ordered[-1], 1),
        }
    if len(stats) > MAX_TIMING_TOOLS:
        ranked = sorted(stats.items(), key=lambda item: (-item[1]["total_ms"], item[0]))
        stats = dict(ranked[:MAX_TIMING_TOOLS])
    return dict(sorted(stats.items()))


def timing_snapshot(conn, settings, run: dict) -> dict:
    """Internal timing result: summary, wall duration and per-event durations."""
    run_id = _run_id(run)
    started_at = run.get("started_at")
    ended_at = run.get("ended_at")
    if run_id:
        try:
            row = conn.execute(_RUN_WINDOW_SQL, (run_id,)).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            if row[0] is not None:
                started_at = row[0]
            if row[1] is not None:
                ended_at = row[1]
    start_ms = _iso_ms(started_at)
    end_ms = _iso_ms(ended_at)
    wall_ms = _elapsed_ms(start_ms, end_ms)
    if not timing_enabled(settings):
        return {
            "enabled": False,
            "duration_ms": wall_ms,
            "timing": {"enabled": False, "duration_ms": wall_ms},
            "event_durations": {},
        }

    rows = []
    if run_id:
        try:
            rows = conn.execute(_TIMING_EVENT_SQL, (run_id, *_TIMING_EVENT_TYPES)).fetchall()
        except sqlite3.Error:
            rows = []

    prompt_assembled_ms = None
    prompt_duration_ms = None
    verify_total = 0.0
    verify_commands = 0
    verify_failed = 0
    trace_tools: dict[str, tuple[str, float, bool]] = {}
    for entry in _timing_trace_lines(settings, run_id):
        if not isinstance(entry, dict):
            continue
        step = entry.get("step")
        if step == "prompt.assembled":
            duration = _duration_ms(entry.get("duration_ms"))
            if duration is not None and prompt_duration_ms is None:
                prompt_duration_ms = duration
            if prompt_assembled_ms is None:
                prompt_assembled_ms = _iso_ms(entry.get("ts"))
        elif step == "verify.receipt":
            duration = _duration_ms(entry.get("duration_ms"))
            if duration is not None:
                verify_total += duration
            verify_commands += 1
            exit_code = entry.get("exit_code")
            if entry.get("status") == "failed" or (
                isinstance(exit_code, (int, float))
                and not isinstance(exit_code, bool)
                and exit_code != 0
            ):
                verify_failed += 1
        elif step == "tool.complete":
            call_id = _identifier(entry.get("call_id"), MAX_IDENTIFIER_LENGTH)
            duration = _duration_ms(entry.get("duration_ms"))
            if call_id and duration is not None:
                tool = _identifier(entry.get("tool"), MAX_TOOL_NAME_LENGTH) or "tool"
                trace_tools[call_id] = (tool, duration, entry.get("status") == "error")

    turns: dict[str, dict] = {}
    turn_order: list[str] = []
    turn_lookup: dict[str, str] = {}
    current_turn: str | None = None
    pending_model_starts: dict[str | None, list[float | None]] = {}
    pending_failures: dict[str | None, list[dict]] = {}
    tool_starts: dict[str, dict] = {}
    tool_values: dict[str, list[float]] = {}
    event_durations: dict[int, float] = {}
    total_model_wait = 0.0
    model_calls = 0
    model_failures = 0
    total_tool_ms = 0.0
    tool_calls = 0
    result_api_wait_ms = None
    last_activity_ms = None
    seen_tool_completes: set[str] = set()

    def attribute(turn_value) -> str | None:
        text = _identifier(turn_value, MAX_IDENTIFIER_LENGTH)
        if text is not None and text in turn_lookup:
            return turn_lookup[text]
        return current_turn

    for row in rows:
        try:
            seq = int(row[0])
        except (TypeError, ValueError):
            continue
        ts_ms = _iso_ms(row[1])
        if ts_ms is not None and (last_activity_ms is None or ts_ms > last_activity_ms):
            last_activity_ms = ts_ms
        event_type = str(row[2] or "")
        raw_turn_id = row[3]
        raw_call_id = row[4]
        raw_tool_name = row[5]
        subagent = _row_is_subagent(row, (11, 12, 13))

        if event_type == "assistant.turn_start":
            if subagent:
                continue
            turn_text = _identifier(raw_turn_id, MAX_IDENTIFIER_LENGTH)
            key = f"t{len(turn_order)}"
            turns[key] = {
                "turn_id": turn_text,
                "start_ms": ts_ms,
                "end_ms": None,
                "model_wait_ms": 0.0,
                "model_calls": 0,
                "tool_ms": 0.0,
                "tool_calls": 0,
            }
            turn_order.append(key)
            if turn_text:
                turn_lookup[turn_text] = key
            current_turn = key
            continue

        if event_type == "assistant.turn_end":
            if subagent:
                continue
            turn_text = _identifier(raw_turn_id, MAX_IDENTIFIER_LENGTH)
            key = turn_lookup.get(turn_text) if turn_text else None
            if key is None or turns[key]["end_ms"] is not None:
                key = None
                for candidate in reversed(turn_order):
                    if turns[candidate]["end_ms"] is None:
                        key = candidate
                        break
            if key is not None:
                turns[key]["end_ms"] = ts_ms
                duration = _elapsed_ms(turns[key]["start_ms"], ts_ms)
                if duration is not None:
                    event_durations[seq] = duration
                if current_turn == key:
                    current_turn = None
            continue

        if event_type == "model.call_start":
            key = None if subagent else attribute(raw_turn_id)
            pending_model_starts.setdefault(key, []).append(ts_ms)
            for pending in pending_failures.get(key, []):
                if pending["seq"] < seq:
                    pending["start_seen"] = True
            continue

        if event_type == "model.call_finished":
            key = None if subagent else attribute(raw_turn_id)
            starts = pending_model_starts.get(key) or []
            call_start_ms = starts.pop(0) if starts else None
            duration = _duration_ms(row[6])
            if duration is None:
                duration = _elapsed_ms(call_start_ms, ts_ms)
            pending = pending_failures.get(key) or []
            for index in range(len(pending) - 1, -1, -1):
                if not pending[index]["start_seen"]:
                    pending.pop(index)
                    break
            outcome = str(row[9] or "").strip().lower()
            if outcome == "error":
                model_failures += 1
            model_calls += 1
            if key is not None:
                turns[key]["model_calls"] += 1
                if duration is not None:
                    turns[key]["model_wait_ms"] += duration
            if duration is not None:
                total_model_wait += duration
                event_durations[seq] = duration
            continue

        if event_type == "model.call_failure":
            key = None if subagent else attribute(raw_turn_id)
            duration = _duration_ms(row[7])
            if duration is not None:
                event_durations[seq] = duration
            pending_failures.setdefault(key, []).append(
                {"seq": seq, "key": key, "duration_ms": duration, "start_seen": False}
            )
            continue

        if event_type == "tool.execution_start":
            call_id = _identifier(raw_call_id, MAX_IDENTIFIER_LENGTH) or f"seq{seq}"
            tool = _identifier(raw_tool_name, MAX_TOOL_NAME_LENGTH) or "tool"
            tool_starts[call_id] = {
                "tool": tool, "ts_ms": ts_ms, "turn": None if subagent else current_turn,
            }
            continue

        if event_type == "tool.execution_complete":
            call_id = _identifier(raw_call_id, MAX_IDENTIFIER_LENGTH)
            start = tool_starts.pop(call_id, None) if call_id else None
            if start is None and not call_id and tool_starts:
                for pending_id in list(tool_starts):
                    start = tool_starts.pop(pending_id)
                    call_id = pending_id
                    break
            trace_entry = trace_tools.get(call_id) if call_id else None
            duration = None
            tool = None
            if trace_entry is not None:
                tool, duration = trace_entry[0], trace_entry[1]
            if duration is None and start is not None:
                duration = _elapsed_ms(start.get("ts_ms"), ts_ms)
                tool = tool or start.get("tool")
            if tool is None:
                tool = _identifier(raw_tool_name, MAX_TOOL_NAME_LENGTH) or "tool"
            turn_key = None if subagent else attribute(raw_turn_id)
            if turn_key is None and start is not None:
                turn_key = start.get("turn")
            if call_id:
                seen_tool_completes.add(call_id)
            success = row[8]
            failed = (success is not None and not bool(success)) or bool(
                trace_entry is not None and trace_entry[2]
            )
            if duration is not None:
                tool_values.setdefault(tool, []).append(duration)
                total_tool_ms += duration
                tool_calls += 1
                if turn_key is not None:
                    turns[turn_key]["tool_ms"] += duration
                    turns[turn_key]["tool_calls"] += 1
                event_durations[seq] = duration
            continue

        if event_type == "result":
            value = _duration_ms(row[10])
            if value is not None and (result_api_wait_ms is None or value > result_api_wait_ms):
                result_api_wait_ms = value

    for pending in pending_failures.values():
        for item in pending:
            model_failures += 1
            model_calls += 1
            duration = item.get("duration_ms")
            key = item.get("key")
            if key is not None and key in turns:
                turns[key]["model_calls"] += 1
                if duration is not None:
                    turns[key]["model_wait_ms"] += duration
            if duration is not None:
                total_model_wait += duration

    if model_calls == 0 and result_api_wait_ms is not None:
        total_model_wait = result_api_wait_ms

    for call_id, (tool, duration, failed) in trace_tools.items():
        if call_id in seen_tool_completes or duration is None:
            continue
        tool_values.setdefault(tool, []).append(duration)
        total_tool_ms += duration
        tool_calls += 1

    serialized_turns = []
    for key in turn_order[-MAX_TIMING_TURNS:]:
        entry = turns[key]
        serialized_turns.append(
            {
                "turn_id": entry["turn_id"],
                "duration_ms": (
                    _elapsed_ms(entry["start_ms"], entry["end_ms"])
                    if entry["end_ms"] is not None
                    else None
                ),
                "model_wait_ms": round(entry["model_wait_ms"], 1),
                "model_calls": int(entry["model_calls"]),
                "tool_ms": round(entry["tool_ms"], 1),
                "tool_calls": int(entry["tool_calls"]),
            }
        )

    prompt_ms = (
        prompt_duration_ms
        if prompt_duration_ms is not None
        else _elapsed_ms(start_ms, prompt_assembled_ms)
    )
    settle_ms = (
        _elapsed_ms(last_activity_ms, end_ms)
        if end_ms is not None and last_activity_ms is not None
        else None
    )
    phases = {
        "prompt_assembly": {"duration_ms": prompt_ms},
        "model_wait": {
            "duration_ms": round(total_model_wait, 1),
            "calls": int(model_calls),
            "failures": int(model_failures),
        },
        "tool_execution": {
            "duration_ms": round(total_tool_ms, 1),
            "calls": int(tool_calls),
        },
        "verify": {
            "duration_ms": round(verify_total, 1) if verify_commands else None,
            "commands": int(verify_commands),
            "failed": int(verify_failed),
        },
        "settle": {"duration_ms": settle_ms},
    }
    timing = {
        "enabled": True,
        "duration_ms": wall_ms,
        "model_wait_ms": round(total_model_wait, 1),
        "tool_ms": round(total_tool_ms, 1),
        "phases": phases,
        "turn_count": len(turn_order),
        "turns": serialized_turns,
        "tools": _tool_stats(tool_values),
    }
    return {
        "enabled": True,
        "duration_ms": wall_ms,
        "timing": timing,
        "event_durations": event_durations,
    }


def timing_for_run(conn, settings, run: dict) -> dict:
    """Additive timing summary for one run (public timing object)."""
    return timing_snapshot(conn, settings, run)["timing"]


def enrich_events(conn, settings, run: dict, events: list[dict]) -> list[dict]:
    """Copy event rows adding ``duration_ms`` where the timing fold measured one."""
    if not events:
        return events
    durations = timing_snapshot(conn, settings, run).get("event_durations") or {}
    if not durations:
        return events
    enriched = []
    for event in events:
        if isinstance(event, dict):
            seq = event.get("seq")
            duration = durations.get(seq) if isinstance(seq, int) else None
            if duration is not None and not isinstance(event.get("duration_ms"), (int, float)):
                event = dict(event)
                event["duration_ms"] = duration
        enriched.append(event)
    return enriched


def _read_usage_file(settings, run_id: str) -> dict | None:
    """Read ``out_dir/<run_id>/usage.json``; None when absent or unreadable."""
    if not run_id or not _RUN_ID_RE.fullmatch(run_id):
        return None
    out_dir = getattr(settings, "out_dir", None)
    if out_dir is None:
        return None
    path = Path(out_dir) / run_id / "usage.json"
    try:
        if path.stat().st_size > MAX_USAGE_FILE_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _run_id(run: dict) -> str:
    return str(run.get("id") or run.get("run_id") or "")


def _run_tokens(run: dict) -> dict:
    tokens = run.get("tokens")
    if isinstance(tokens, dict):
        return tokens
    raw = run.get("tokens_json")
    if raw is None:
        return {}
    parsed = db.loads(raw, {})
    return parsed if isinstance(parsed, dict) else {}


def _run_context(conn, run_id: str) -> dict | None:
    """Durable row fields needed for resume/token accounting; None if absent."""
    if not run_id:
        return None
    try:
        row = conn.execute(
            "SELECT id, message_id, status, session_id, started_at, mode, tokens_json"
            " FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        values = dict(row) if hasattr(row, "keys") else dict(zip(
            ("id", "message_id", "status", "session_id", "started_at", "mode",
             "tokens_json"),
            row,
        ))
    except (TypeError, ValueError):
        return None
    return values


def _usage_file_is_cumulative(data, started_at: str) -> bool:
    """True when usage.json covers a session that started before this run.

    Copilot writes the whole session's cumulative counters on resume; a fresh
    session's ``sessionStartTime`` is at/after the run's own start. This mirrors
    ``runner._usage_delta``'s fresh-session check.
    """
    if not isinstance(data, dict) or not started_at:
        return False
    session_start = str(data.get("sessionStartTime") or "")
    if not session_start:
        return False
    return session_start[:19] < str(started_at)[:19]


def _stored_snapshot_is_cumulative(
    settings, run_id: str, started_at: str, stored_total: int
) -> bool:
    """Legacy restarted/paused rows stored the whole session snapshot.

    Older suspend paths wrote the raw cumulative usage into ``tokens_json``
    (the same total as the run's ``usage.json``). A newer delta snapshot has a
    different total once earlier runs spent tokens, so equality is a reliable
    legacy marker and prevents double counting across restart chains.
    """
    if stored_total <= 0:
        return False
    data = _read_usage_file(settings, run_id)
    if not data:
        return False
    if not _usage_file_is_cumulative(data, started_at):
        return False
    snap = _snapshot_from_usage_data(data)
    return int(snap.get("running_total") or 0) == int(stored_total)


def _prior_token_context(
    conn,
    settings,
    run_id: str,
    *,
    current_status: str,
    current_session_id: str,
    current_started_at: str,
    message_id: str,
) -> dict:
    """Tokens spent by earlier runs of this task when the current run resumes it.

    Scope: seeding activates only for a resumed task (a current restarted/paused
    run, or any run of a message that has a prior restarted/paused run), so a
    task that never restarted is byte-for-byte unchanged. Once active, ``total``
    counts **every** earlier run of the message (restarted, paused, failed,
    completed), matching the human wording "all runs". Increments are normalised
    per run so legacy session-cumulative suspend snapshots are not counted twice
    and cache reads stay inside provider input (counted once).
    """
    empty = {"active": False, "total": 0, "same_session": 0}
    if not run_id or not message_id:
        return empty
    try:
        resumed_ids = stop_policy.prior_resumed_run_ids(
            conn, message_id, excluding_run_id=run_id
        )
    except Exception:
        resumed_ids = []
    active = bool(resumed_ids) or current_status in stop_policy.RESUMED_TURN_STATUSES
    if not active:
        return empty
    try:
        rows = conn.execute(
            "SELECT id, status, session_id, started_at, tokens_json FROM runs"
            " WHERE message_id = ? AND id != ? ORDER BY started_at, id",
            (str(message_id), str(run_id)),
        ).fetchall()
    except Exception:
        return {"active": True, "total": 0, "same_session": 0}
    by_session: dict[str, int] = {}
    total = 0
    have_key = bool(current_started_at)
    for row in rows:
        try:
            values = dict(row) if hasattr(row, "keys") else {
                "id": row[0],
                "status": row[1],
                "session_id": row[2],
                "started_at": row[3],
                "tokens_json": row[4],
            }
        except Exception:
            continue
        prior_id = str(values.get("id") or "")
        if not prior_id:
            continue
        prior_started = str(values.get("started_at") or "")
        if have_key and (prior_started, prior_id) >= (
            str(current_started_at), str(run_id)
        ):
            continue
        raw = values.get("tokens_json")
        tokens = db.loads(raw, {}) if raw is not None else {}
        if not isinstance(tokens, dict):
            tokens = {}
        snap = _snapshot_from_tokens(tokens)
        stored = int(snap.get("running_total") or 0)
        session = str(values.get("session_id") or "")
        prior_cumulative = by_session.get(session, 0) if session else 0
        cumulative = False
        if stored > 0 and prior_cumulative > 0:
            cumulative = _stored_snapshot_is_cumulative(
                settings, prior_id, prior_started, stored
            )
        if cumulative and stored >= prior_cumulative:
            increment = stored - prior_cumulative
            if session:
                by_session[session] = stored
        else:
            increment = stored
            if session:
                by_session[session] = prior_cumulative + increment
        total += increment
    same_session = (
        by_session.get(str(current_session_id), 0) if current_session_id else 0
    )
    return {"active": True, "total": total, "same_session": same_session}


def _seed_usage_snapshot(
    snap: dict,
    *,
    active: bool,
    seed_tokens: bool,
    prior_total: int,
    prior_same_session: int,
    session_cumulative: bool,
) -> dict:
    """Replace the run's displayed token total with the resumed task total.

    ``snap``'s ``running_total`` is either this run's own increment or a
    session-cumulative snapshot (live usage.json / legacy suspend row). When it
    is cumulative, earlier same-session tokens are already inside it, so only
    the current increment is added to the prior all-run total. With
    ``seed_tokens=False`` (History's message payload) the snapshot keeps this
    run's own increment so the panel's existing sum over runs is not double
    counted.
    """
    if not active:
        return snap
    current = int(snap.get("running_total") or 0)
    if session_cumulative:
        increment = max(0, current - int(prior_same_session or 0))
    else:
        increment = max(0, current)
    if seed_tokens:
        snap["running_total"] = max(0, int(prior_total or 0) + increment)
    else:
        snap["running_total"] = increment
    return snap


def _prior_turn_seed(conn, run_id: str, turn_limit: int) -> tuple[int, int]:
    """(main, subagent) turns from restarted/paused prior runs of this task.

    Mirrors the runner's TurnBudget seeding so the live/Following turn display
    continues at the resumed count instead of restarting at 0. A disabled
    budget or a run with no prior restarted/paused run seeds nothing.
    """
    if turn_limit <= 0 or not run_id:
        return 0, 0
    try:
        row = conn.execute(
            "SELECT message_id FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    except sqlite3.Error:
        return 0, 0
    if row is None or not row[0]:
        return 0, 0
    seed = stop_policy.prior_resumed_turns(
        conn, str(row[0]), excluding_run_id=run_id
    )
    try:
        return int(seed.get("turns") or 0), int(seed.get("subagent_turns") or 0)
    except (TypeError, ValueError):
        return 0, 0


def for_run(conn, settings, run: dict, *, seed_tokens: bool = True) -> dict:
    """Additive telemetry fields for one run payload.

    Returns ``{"turns": int, "turn_limit": int, "turn_seed": int,
    "turn_id": str | None, "usage": dict, "duration_ms": float | None,
    "timing": dict}``.
    ``turn_limit`` is the configured ``stop_policy.turn_budget`` resolved with
    the runner's precedence (0 when disabled). The caller's existing fields
    are never read from disk paths; usage files are opened only for validated
    run ids (the live run's file, or a prior restarted/paused run's file solely
    to detect a legacy session-cumulative snapshot).

    A resumed task's usage snapshot is seeded with all earlier runs' tokens so
    Following/run-progress continues instead of resetting to 0. With
    ``seed_tokens=False`` (History's message payload) the snapshot keeps this
    run's own increment; the panel already sums runs.
    """
    run_id = _run_id(run)
    ctx = _run_context(conn, run_id) or {}
    status = str(run.get("status") or ctx.get("status") or "")
    live = status == "running"
    started_at = str(run.get("started_at") or ctx.get("started_at") or "")
    session_id = str(ctx.get("session_id") or run.get("session_id") or "")
    message_id = str(ctx.get("message_id") or run.get("message_id") or "")
    tokens = _run_tokens(run)
    if not tokens and ctx.get("tokens_json"):
        stored = db.loads(ctx.get("tokens_json"), {})
        tokens = stored if isinstance(stored, dict) else {}
    turn_limit = stop_policy.turn_budget_for(settings)
    seed_turns, seed_subagent_turns = _prior_turn_seed(conn, run_id, turn_limit)
    prior_tokens = _prior_token_context(
        conn,
        settings,
        run_id,
        current_status=status,
        current_session_id=session_id,
        current_started_at=started_at,
        message_id=message_id,
    )
    seed_active = bool(prior_tokens.get("active"))
    prior_total = int(prior_tokens.get("total") or 0)
    prior_same_session = int(prior_tokens.get("same_session") or 0)

    def seed(snap: dict, *, cumulative: bool) -> dict:
        return _seed_usage_snapshot(
            snap,
            active=seed_active,
            seed_tokens=seed_tokens,
            prior_total=prior_total,
            prior_same_session=prior_same_session,
            session_cumulative=cumulative,
        )

    if live:
        file_data = _read_usage_file(settings, run_id)
        snap = _snapshot_from_usage_data(file_data) if file_data else None
        has_file_data = bool(
            snap
            and (
                snap.get("modelMetrics")
                or snap.get("running_total")
                or snap.get("last_call")
                or "totalNanoAiu" in snap
                or "totalUserRequests" in snap
            )
        )
        if has_file_data:
            file_cumulative = bool(
                snap.get("running_total")
                and _usage_file_is_cumulative(file_data, started_at)
            )
            turn_starts, subagent_turns, turn_id = _turn_state_full(conn, run_id)
            if not snap.get("modelMetrics") or not snap.get("last_call"):
                state = _event_state(conn, run_id)
                _fill_from_events(snap, state)
                if not subagent_turns:
                    subagent_turns = state["subagent_turn_starts"]
            result = {
                "turns": _turn_number(turn_starts, turn_id) + seed_turns,
                "subagent_turns": subagent_turns + seed_subagent_turns,
                "turn_id": turn_id,
                "usage": seed(snap, cumulative=file_cumulative),
            }
        else:
            state = _event_state(conn, run_id)
            result = {
                "turns": _turn_number(state["turn_starts"], state["turn_id"]) + seed_turns,
                "subagent_turns": state["subagent_turn_starts"] + seed_subagent_turns,
                "turn_id": state["turn_id"],
                "usage": seed(_snapshot_from_events(state), cumulative=False),
            }
    else:
        snap = _snapshot_from_tokens(tokens)
        stored_cumulative = bool(
            seed_active
            and snap.get("running_total")
            and _stored_snapshot_is_cumulative(
                settings, run_id, started_at, int(snap.get("running_total") or 0)
            )
        )
        turn_starts, subagent_turns, turn_id = _turn_state_full(conn, run_id)
        raw_turns = _turn_number(turn_starts, turn_id)
        turns = raw_turns + seed_turns if (raw_turns or seed_turns) else 0
        stored_turns = _count(tokens.get("turns"))
        if not turns:
            if stored_turns is not None:
                turns = stored_turns
        elif stored_turns is not None:
            turns = max(turns, stored_turns)
        subagent_turns += seed_subagent_turns
        stored_subagent_turns = _count(tokens.get("subagent_turns"))
        if stored_subagent_turns:
            subagent_turns = max(subagent_turns, stored_subagent_turns)
        if not snap.get("last_call") or not snap.get("requests") or not turn_id:
            state = _event_state(conn, run_id)
            _fill_from_events(snap, state)
            if not turn_id:
                turn_id = state["turn_id"]
            if not turns:
                state_turns = _turn_number(state["turn_starts"], state["turn_id"])
                turns = (
                    state_turns + seed_turns
                    if (state_turns or seed_turns)
                    else 0
                )
            if not subagent_turns:
                subagent_turns = state["subagent_turn_starts"] + seed_subagent_turns
        result = {
            "turns": turns,
            "subagent_turns": subagent_turns,
            "turn_id": turn_id,
            "usage": seed(snap, cumulative=stored_cumulative),
        }

    result["turn_limit"] = turn_limit
    result["turn_seed"] = seed_turns
    snapshot = timing_snapshot(conn, settings, run)
    result["duration_ms"] = snapshot["duration_ms"]
    result["timing"] = snapshot["timing"]
    return result
