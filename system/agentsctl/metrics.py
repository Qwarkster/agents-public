"""Operational metrics from the DB, for the CLI, web API and scrapers.

Everything is derived from durable rows, so a restarted supervisor reports the
same numbers. The window applies to runs and message counts; queue depth gauges
stay current.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db, mbt, shadow

# Re-exported from metrics_shared so existing imports keep working; new code
# should import shared helpers from agentsctl.metrics_shared directly.
from .metrics_shared import (
    CACHE_BREAKPOINT,
    DEFAULT_BUDGET_DAYS,
    DEFAULT_BUDGET_WARN_AT,
    ERROR_CLASSES,
    FETCH_AGENTS,
    FLASH_CACHE_SPLIT_ASSUMPTION,
    FLASH_MODEL,
    FLASH_PEAK_EXCLUDED_HOLIDAYS,
    FLASH_PEAK_HOURS_UTC,
    FLASH_PRICING,
    LEGACY_DENIAL_RULES,
    MEMORY_HEADING,
    MERGE_INTENT_FILENAME,
    OUTPUT_HEADING,
    PROMPT_SEGMENTS,
    SEGMENT_BYTES_PER_TOKEN,
    SEGMENT_CACHE_READ_ALLOCATION,
    SEGMENT_COST_NOTE,
    SEGMENT_FRESH_ALLOCATION,
    SKILLS_LOADED_EVENT,
    SKILL_ADOPTION_WARNING,
    SKILL_LOAD_FAIL_EVENT,
    TASK_ROLLUP_LIMIT,
    TOKEN_KEYS,
    TOKEN_ROLLUP_KEYS,
    TOOL_ERROR_CLASSES,
    TOOL_OUTPUT_FIELDS,
    UNATTRIBUTED_MODEL,
    UNATTRIBUTED_RULE,
    UNATTRIBUTED_TOOL,
    UNTAGGED_PROJECT,
    VERIFY_AGENTS,
    _CANCEL_UNRECORDED_EXPLANATION,
    _ERROR_PATTERNS,
    _LEGACY_CLASS_RE,
    _LEGACY_TOOL_RE,
    _PEAK_WINDOW,
    _TOOL_CLASS_ALIASES,
    _TOOL_ERROR_PATTERNS,
    _TOOL_FAIL_ACTION,
    _WEEKDAY_LABELS,
    _agent_budget_check,
    _artifact_count,
    _blank_segments,
    _blank_tool_output_bucket,
    _budget_run_tokens,
    _cancel_coverage,
    _cancel_lifetime,
    _compact_days,
    _db_failed_calls,
    _duration_stats,
    _effective_peak_window,
    _escape,
    _finish_tool_output_bucket,
    _headroom_suffix,
    _hook_failed_calls,
    _ledger_counts,
    _ledger_key,
    _legacy_denial_rule,
    _merge_intent_count,
    _parse_ts,
    _peak_description,
    _peak_description_utc,
    _percentile,
    _project_name,
    _run_seconds,
    _scale_down,
    _seconds_since,
    _segment_rates,
    _series_buckets,
    _skill_event_data,
    _table_exists,
    _utc_datetime,
    _window_line,
    agent_costs,
    blank_model_bucket,
    blank_token_totals,
    budget_band,
    budget_check,
    budget_headroom,
    budget_reset_at,
    cancellations,
    classify_error,
    classify_tool_error,
    concise_counts,
    configure_peak_window,
    cost_basis,
    cost_summary,
    current_peak,
    deferred_by_window,
    deliverables,
    denial_counts,
    failure_classes,
    finish_tool_output,
    format_tokens,
    guard_routed_counts,
    merge_tool_output,
    model_token_parts,
    normalise_segments,
    normalise_tool_class,
    normalise_tool_output,
    peak_relevant,
    peak_window,
    peak_window_structure,
    project_filter,
    prompt_segments,
    render_prometheus,
    run_fresh_tokens,
    schedule_costs,
    segment_cost_assumption,
    series_spec,
    skill_load_counts,
    subagent_split,
    task_stage,
    token_split,
    tool_error,
    tool_exit_code,
    tool_failure_counts,
    turn_retry_counts,
    usage_cost,
)


# SI-141: a task's runs fall into three stages so a retry that front-loads
# input tokens is visible on the task row. Advisory/recon roles fetch context,
# implementation roles change code, and review/lead roles verify and merge.
TASK_STAGES = ("fetch", "implement", "verify")

DEFAULT_BUDGET_TOKENS = 10_000_000


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names for a table, empty when it does not exist (minimal fixtures)."""
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return set()


def _runs_has_error_column(conn: sqlite3.Connection) -> bool:
    """True when ``runs`` carries the SI-026 ``error`` column.

    Fixtures and pre-migration DBs build a minimal ``runs`` table, so the
    metrics query must not assume the column exists.
    """
    try:
        return any(row[1] == "error" for row in conn.execute("PRAGMA table_info(runs)"))
    except sqlite3.OperationalError:
        return False


def _window_run_rows(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Run rows started since ``since`` with optional schema columns as NULL."""
    has_messages = _table_exists(conn, "messages")
    run_columns = _table_columns(conn, "runs")
    message_columns = _table_columns(conn, "messages")
    error_select = "error" if _runs_has_error_column(conn) else "'' AS error"
    ended_select = "runs.ended_at" if "ended_at" in run_columns else "NULL AS ended_at"
    project_select = "runs.project" if "project" in run_columns else "NULL AS project"
    has_message_id = "message_id" in run_columns
    message_id_select = "runs.message_id" if has_message_id else "NULL AS message_id"
    join_messages = (
        " LEFT JOIN messages ON messages.id = runs.message_id"
        if has_message_id and has_messages
        else ""
    )
    message_project = (
        "messages.project AS message_project"
        if has_messages and has_message_id and "project" in message_columns
        else "NULL AS message_project"
    )
    message_subject = (
        "messages.subject AS message_subject"
        if has_messages and has_message_id and "subject" in message_columns
        else "NULL AS message_subject"
    )
    return conn.execute(
        "SELECT runs.id AS run_id, runs.agent, runs.status, runs.tokens_json,"
        f" runs.credits, runs.started_at, {ended_select}, {project_select}, {message_id_select},"
        f" {message_project}, {message_subject},"
        f" {error_select} FROM runs{join_messages}"
        " WHERE runs.started_at >= ?",
        (since,),
    ).fetchall()


def scoped_run_ids(
    conn: sqlite3.Connection, since: str, project: str | None
) -> set[str] | None:
    """Run ids for one project's window (SI-154); ``None`` when unscoped."""
    selected = project_filter(project)
    if selected is None:
        return None
    return {
        str(row["run_id"])
        for row in _window_run_rows(conn, since)
        if _project_name(row["message_project"], row["project"]) == selected
    }


def tool_failure_reconciliation(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Both failed-call counts side by side for a window (SI-106).

    ``hook_rows`` is the durable ``tool.fail`` ledger; ``db_paired`` is the
    event pairing, which only reaches back to the oldest retained completion
    event (``events_since``). ``counted`` is the single unit used by
    ``tool_failure_counts``. In a fixture with one failed call all three are 1;
    on a live 14-day window ``hook_rows`` is expected to exceed ``db_paired``
    once events older than the retention window have been pruned.
    """
    db_pairs = _db_failed_calls(conn, since, run_ids=run_ids)
    hook_ledger = _hook_failed_calls(conn, since, run_ids=run_ids)
    counts = _ledger_counts(db_pairs, hook_ledger)
    events_since = None
    if _table_exists(conn, "events"):
        row = conn.execute(
            "SELECT MIN(ts) FROM events WHERE type = 'tool.execution_complete'"
        ).fetchone()
        events_since = row[0] if row else None
    return {
        "since": since,
        "hook_rows": hook_ledger["rows"],
        "hook_rows_paired": len(hook_ledger["paired"]),
        "db_paired": len(db_pairs),
        "overlap": len(set(db_pairs) & set(hook_ledger["paired"])),
        "counted": counts["tool_total"],
        "by_tool": counts["by_tool"],
        "events_since": events_since,
    }


def render_tool_failure_reconciliation(report: dict) -> str:
    """Text block printing both failed-call counts and the counted unit."""
    events_since = report.get("events_since")
    db_line = f"  db paired calls:     {report.get('db_paired', 0)}"
    if events_since:
        db_line += f"  (events retained from {events_since})"
    return "\n".join(
        [
            f"tool-failure reconciliation (since {report.get('since')}):",
            f"  tool.fail hook rows: {report.get('hook_rows', 0)}"
            f"  (paired={report.get('hook_rows_paired', 0)})",
            db_line,
            f"  overlap dropped:     {report.get('overlap', 0)}",
            f"  counted once:        {report.get('counted', 0)}",
        ]
    )


def snapshot(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    schedules: bool = False,
    home: Path | None = None,
    now: datetime | None = None,
    project: str | None = None,
    deliverables_frozen: dict | None = None,
    frozen_now: datetime | None = None,
) -> dict:
    days = max(1, min(int(days), 365))
    selected_project = project_filter(project)
    # ``rate_now`` is only a test seam for the rate window; the run window
    # still starts from the live clock below.
    rate_now = now
    # A dual read (legacy + v2 shadow) passes one frozen clock so both
    # snapshots share every window edge; public callers keep the live clock.
    now = _utc_datetime(frozen_now) or db.utcnow()
    if rate_now is None and frozen_now is not None:
        rate_now = now
    # Start the run window at the first bucket rather than ``now - days``.
    # Buckets are anchored to UTC midnight (daily) or the bucket width, so a
    # window measured back from "now" leaves part of a leading bucket before
    # the first one; those runs folded into the first bar and made a daily bar
    # ~2x a real day. Aligning the query to the anchor gives every daily bar
    # exactly one whole UTC day and keeps sum(series) == sum(daily).
    series, series_anchor, series_width = _series_buckets(days, now)
    since = series[0]["start"]

    # A partial DB can carry runs.message_id without a messages table; count
    # nothing rather than failing the whole snapshot on the missing table.
    has_messages = _table_exists(conn, "messages")
    message_counts = {}
    queue_counts = {}
    if has_messages:
        # SI-105: the messages block shares the run window, so a 7d read and a
        # 14d read report different totals. The old query grouped every row,
        # which made the block a lifetime count under any --days value.
        # SI-135: ``since`` is the first series bucket's ``start``, so the block
        # shares its edges with the bars instead of ``now - days``.
        message_counts = {
            row["state"]: int(row["n"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS n FROM messages"
                " WHERE created_at >= ? GROUP BY state",
                (since,),
            )
        }
        # Queue depth is a current gauge, not a window: a queued message older
        # than the window still needs a worker, so it keeps counting in
        # ``queued``/``running`` even when it falls out of ``messages``.
        queue_counts = {
            row["state"]: int(row["n"])
            for row in conn.execute("SELECT state, COUNT(*) AS n FROM messages GROUP BY state")
        }
    # A deferred message is intentionally held, so it is still queued for the
    # count gauge but not eligible to run and must not age the queue. Match
    # the claim query: queued and either unheld or past its ``not_before``.
    oldest = None
    if has_messages:
        if "not_before" in _table_columns(conn, "messages"):
            oldest = conn.execute(
                "SELECT created_at FROM messages WHERE state = 'queued'"
                " AND (not_before IS NULL OR not_before <= ?)"
                " ORDER BY created_at LIMIT 1",
                (db.iso(now),),
            ).fetchone()
        else:
            oldest = conn.execute(
                "SELECT created_at FROM messages WHERE state = 'queued'"
                " ORDER BY created_at LIMIT 1"
            ).fetchone()
    queued = queue_counts.get("queued", 0)
    running = queue_counts.get("running", 0) + queue_counts.get("claimed", 0)

    agents: dict[str, dict] = {}
    for row in (
        conn.execute("SELECT name, role, state FROM agents ORDER BY name")
        if _table_exists(conn, "agents")
        else []
    ):
        agents[row["name"]] = {
            "name": row["name"],
            "role": row["role"],
            "state": row["state"],
            "messages": {},
            "runs": 0,
            "completed": 0,
            "failed": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "input_cache_miss": 0,
            "total": 0,
            "context_bytes": 0,
            "nano_aiu": 0.0,
            "last_run_at": None,
            "subagents": {},
        }
    if has_messages:
        for row in conn.execute(
            "SELECT recipient, state, COUNT(*) AS n FROM messages"
            " WHERE created_at >= ? GROUP BY recipient, state",
            (since,),
        ):
            agent = agents.setdefault(
                row["recipient"],
                {
                    "name": row["recipient"],
                    "role": "",
                    "state": "unknown",
                    "messages": {},
                    "runs": 0,
                    "completed": 0,
                    "failed": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "input_cache_miss": 0,
                    "total": 0,
                    "context_bytes": 0,
                    "nano_aiu": 0.0,
                    "last_run_at": None,
                    "subagents": {},
                },
            )
            agent["messages"][row["state"]] = int(row["n"])

    runs_by_status: dict[str, int] = {}
    daily: dict[str, dict] = {}
    token_totals = blank_token_totals()
    cost_totals = {
        "usd": 0.0,
        "usd_off_peak": 0.0,
        "usd_peak": 0.0,
        "peak_runs": 0,
        "off_peak_runs": 0,
        "assumed_runs": 0,
    }
    context_totals = {
        "bytes": 0,
        "kept_bytes": 0,
        "seen_bytes": 0,
        "omitted_bytes": 0,
        "deduped_bytes": 0,
        "delta_repeats": 0,
        "delta_saved_bytes": 0,
        "truncated_bytes": 0,
        "truncations": 0,
        "prompt_bytes": 0,
        "prompt_runs": 0,
        "segment_runs": 0,
        "segments": _blank_segments(),
        # SI-037: replay/compaction totals from each run's prompt meta. A run
        # with no replayed history contributes nothing, so a fresh install
        # reports zeros.
        "replay_runs": 0,
        "compactions": 0,
        "compaction_saved_bytes": 0,
        "compaction_compacted_bytes": 0,
        # SI-181: history compaction savings split by tool class (read/edit/
        # test/other), exposed as history_saved_bytes.by_class.
        "history_saved_bytes": {"total": 0, "by_class": {}},
        # SI-119: bytes dropped from the run's kept tool output (live budget
        # and replayed history) and any spill file the report cannot resolve.
        "evicted_bytes": 0,
        "evicted_calls": 0,
        "unresolved_spills": 0,
        # SI-144: bytes freed by deleting a finished run's unreferenced spills.
        "spills_reclaimed_bytes": 0,
        # SI-145: memory segment bytes attributed to injected keys (and the
        # framing remainder that is not a key line).
        "memory_key_bytes": 0,
        "memory_framing_bytes": 0,
        # SI-184: per-tool/per-verb calls, kept bytes, truncations, dedupe
        # savings and JSON share. Sums reconcile with kept_bytes above.
        "path_omitted_bytes": 0,
        # SI-183: bytes added by the spill digest lines attached to elisions.
        "spill_digest_bytes": 0,
        "by_tool": {},
        "by_verb": {},
    }
    memory_key_totals: dict[tuple[str, str], dict] = {}
    nano_aiu_total = 0.0
    model_attributed_total = 0
    models_totals: dict[str, dict] = {}
    failed_rows: list[sqlite3.Row] = []
    projects_totals: dict[str, dict] = {}
    tasks_totals: dict[str, dict] = {}
    prompt_rows: list[dict] = []
    skill_agents: dict[str, dict] = {}
    agent_seconds: dict[str, list[float]] = {}
    project_seconds: dict[str, list[float]] = {}
    all_seconds: list[float] = []
    # Fixtures and pre-migration DBs can lag the current schema, so optional
    # columns are projected as NULL rather than making the whole snapshot fail.
    run_rows = _window_run_rows(conn, since)
    if selected_project is not None:
        # SI-154: scope every run-derived block (runs, tokens, cost, failures,
        # agents, daily, series, models) to the selected project. Attribution
        # matches the unscoped per-project rows: message project wins over run.
        run_rows = [
            row
            for row in run_rows
            if _project_name(row["message_project"], row["project"]) == selected_project
        ]
    selected_run_ids = (
        {str(row["run_id"]) for row in run_rows}
        if selected_project is not None
        else None
    )
    for row in run_rows:
        agent = agents.setdefault(
            row["agent"],
            {
                "name": row["agent"],
                "role": "",
                "state": "unknown",
                "messages": {},
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read": 0,
                "cache_write": 0,
                "reasoning": 0,
                "input_cache_miss": 0,
                "total": 0,
                "context_bytes": 0,
                "nano_aiu": 0.0,
                "last_run_at": None,
            },
        )
        status = row["status"] or "unknown"
        runs_by_status[status] = runs_by_status.get(status, 0) + 1
        tokens = db.loads(row["tokens_json"], {}) or {}
        part = token_split(tokens)
        own_part, run_subagents = subagent_split(tokens)
        credits = float(row["credits"] or 0)
        cost = usage_cost(tokens, basis=cost_basis(row["started_at"]))
        cost_off_peak = usage_cost(tokens, basis="off_peak")["usd"]
        cost_peak = usage_cost(tokens, basis="peak")["usd"]
        cost_totals["usd"] += cost["usd"]
        cost_totals["usd_off_peak"] += cost_off_peak
        cost_totals["usd_peak"] += cost_peak
        if cost["basis"] == "peak":
            cost_totals["peak_runs"] += 1
        else:
            cost_totals["off_peak_runs"] += 1
        if cost["cache_split_assumed"]:
            cost_totals["assumed_runs"] += 1
        # Attribution uses the message's project (the authoritative row); the
        # run's own column is only a fallback for older/foreign rows. SI-139:
        # trim whitespace and bucket project-less work as ``untagged``.
        project = _project_name(row["message_project"], row["project"])
        project_bucket = projects_totals.setdefault(
            project,
            {
                "project": project,
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "tasks": 0,
                "tokens": blank_token_totals(),
                "est_usd": 0.0,
            },
        )
        project_bucket["runs"] += 1
        project_bucket["est_usd"] += cost["usd"]
        message_id = str(row["message_id"] or "").strip() or "(untagged task)"
        subject = str(row["message_subject"] or "").strip() or message_id
        task_agent = str(row["agent"] or "").strip() or "unknown"
        task_bucket = tasks_totals.setdefault(
            message_id,
            {
                "message_id": message_id,
                "project": project,
                "subject": subject,
                "agent": task_agent,
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "tokens": blank_token_totals(),
                "est_usd": 0.0,
                "est_usd_off_peak": 0.0,
                "est_usd_peak": 0.0,
                "stages": {},
                "duration_seconds": [],
                "run_inputs": [],
            },
        )
        task_bucket["runs"] += 1
        task_bucket["est_usd"] += cost["usd"]
        task_bucket["est_usd_off_peak"] += cost_off_peak
        task_bucket["est_usd_peak"] += cost_peak
        stage_name = task_stage(row["agent"])
        stage = task_bucket["stages"].setdefault(
            stage_name, {"runs": 0, "input_tokens": 0}
        )
        stage["runs"] += 1
        stage["input_tokens"] += part["input"]
        task_bucket["run_inputs"].append(
            (row["started_at"] or "", str(row["run_id"] or ""), part["input"])
        )
        if status == "completed":
            project_bucket["completed"] += 1
            task_bucket["completed"] += 1
        elif status == "failed":
            project_bucket["failed"] += 1
            task_bucket["failed"] += 1
        for key in TOKEN_ROLLUP_KEYS:
            value = part[key]
            project_bucket["tokens"][key] += value
            task_bucket["tokens"][key] += value
        seconds = _run_seconds(row["started_at"], row["ended_at"])
        if seconds is not None:
            all_seconds.append(seconds)
            agent_seconds.setdefault(row["agent"], []).append(seconds)
            project_seconds.setdefault(project, []).append(seconds)
            task_bucket["duration_seconds"].append(seconds)
        context = tokens.get("context") if isinstance(tokens.get("context"), dict) else {}
        kept_context = int(context.get("kept_bytes", 0) or 0)
        context_totals["bytes"] += kept_context
        context_totals["kept_bytes"] += kept_context
        context_totals["seen_bytes"] += int(context.get("seen_bytes", 0) or 0)
        context_totals["deduped_bytes"] += int(context.get("deduped_bytes", 0) or 0)
        context_totals["delta_repeats"] += int(context.get("delta_repeats", 0) or 0)
        context_totals["delta_saved_bytes"] += int(
            context.get("delta_saved_bytes", 0) or 0
        )
        context_totals["path_omitted_bytes"] += int(
            context.get("path_omitted_bytes", 0) or 0
        )
        context_totals["spill_digest_bytes"] += int(
            context.get("spill_digest_bytes", 0) or 0
        )
        omitted_context = int(context.get("omitted_bytes", 0) or 0)
        context_totals["omitted_bytes"] += omitted_context
        context_totals["truncated_bytes"] += omitted_context
        context_totals["truncations"] += int(context.get("truncations", 0) or 0)
        prompt = tokens.get("prompt") if isinstance(tokens.get("prompt"), dict) else {}
        if prompt:
            # SI-136: keep each assembly's prompt-economy counters visible in
            # metrics --json next to skills_index_items, so an inert journal or
            # project-notes knob can be seen without a selfcheck liveness run.
            prompt_rows.append(
                {
                    "run_id": str(row["run_id"] or ""),
                    "agent": str(row["agent"] or ""),
                    "started_at": row["started_at"],
                    "journal_injected": int(prompt.get("journal_injected", 0) or 0),
                    "project_notes_bytes": int(
                        prompt.get("project_notes_bytes", 0) or 0
                    ),
                    "skills_index_items": int(
                        prompt.get("skills_index_items", 0) or 0
                    ),
                }
            )
            index_items = int(prompt.get("skills_index_items", 0) or 0)
            body_reads = int(prompt.get("skill_loads", 0) or 0)
            # SI-150: a run without skills dir records both zeros, so the agent
            # is omitted instead of reporting a phantom row.
            if index_items > 0 or body_reads > 0:
                agent_name = str(row["agent"] or "").strip() or "unknown"
                bucket = skill_agents.setdefault(
                    agent_name,
                    {
                        "agent": agent_name,
                        "skills_index_items": 0,
                        "skill_body_reads": 0,
                        "last_read": None,
                    },
                )
                bucket["skills_index_items"] = max(
                    bucket["skills_index_items"], index_items
                )
                bucket["skill_body_reads"] += body_reads
                if body_reads > 0 and row["started_at"]:
                    last = bucket["last_read"]
                    if last is None or str(row["started_at"]) > str(last):
                        bucket["last_read"] = row["started_at"]
        memory_keys = prompt.get("memory_keys")
        if isinstance(memory_keys, list):
            for entry in memory_keys:
                if not isinstance(entry, dict):
                    continue
                entry_bytes = max(0, int(entry.get("bytes", 0) or 0))
                if str(entry.get("kind") or "key") == "framing":
                    context_totals["memory_framing_bytes"] += entry_bytes
                    continue
                scope = str(entry.get("scope") or "")
                key = str(entry.get("key") or "(no key)")
                bucket = memory_key_totals.setdefault(
                    (scope, key),
                    {"scope": scope, "key": key, "bytes": 0, "runs": 0},
                )
                bucket["bytes"] += entry_bytes
                bucket["runs"] += 1
                context_totals["memory_key_bytes"] += entry_bytes
        prompt_bytes = int(prompt.get("bytes", 0) or 0)
        context_totals["prompt_bytes"] += prompt_bytes
        if prompt_bytes:
            context_totals["prompt_runs"] += 1
        if int(prompt.get("history_turns", 0) or 0):
            context_totals["replay_runs"] += 1
        compacted = int(prompt.get("history_compacted", 0) or 0)
        if compacted:
            context_totals["compactions"] += compacted
            context_totals["compaction_saved_bytes"] += int(
                prompt.get("history_saved_bytes", 0) or 0
            )
            context_totals["compaction_compacted_bytes"] += int(
                prompt.get("history_compacted_bytes", 0) or 0
            )
            # SI-181: per-class breakdown of the bytes history compaction saved.
            saved_by_class = prompt.get("history_saved_bytes_by_class")
            history_bucket = context_totals["history_saved_bytes"]
            if isinstance(saved_by_class, dict) and saved_by_class:
                for cls_name, saved_value in saved_by_class.items():
                    value = max(0, int(saved_value or 0))
                    if not value:
                        continue
                    key = str(cls_name)
                    history_bucket["by_class"][key] = (
                        history_bucket["by_class"].get(key, 0) + value
                    )
                    history_bucket["total"] += value
            else:
                value = max(0, int(prompt.get("history_saved_bytes", 0) or 0))
                if value:
                    history_bucket["by_class"]["unclassified"] = (
                        history_bucket["by_class"].get("unclassified", 0) + value
                    )
                    history_bucket["total"] += value
        # SI-119: live eviction (context) and replayed-history eviction (prompt).
        context_totals["evicted_bytes"] += int(context.get("evicted_bytes", 0) or 0)
        context_totals["evicted_calls"] += int(context.get("evicted_calls", 0) or 0)
        context_totals["evicted_bytes"] += int(
            prompt.get("history_evicted_bytes", 0) or 0
        )
        context_totals["evicted_calls"] += int(prompt.get("history_evicted", 0) or 0)
        context_totals["unresolved_spills"] += int(
            prompt.get("history_unresolved_spills", 0) or 0
        )
        context_totals["spills_reclaimed_bytes"] += int(
            context.get("spills_reclaimed_bytes", 0) or 0
        )
        merge_tool_output(
            context_totals["by_tool"], context.get("by_tool"), fallback_bytes=kept_context
        )
        merge_tool_output(
            context_totals["by_verb"], context.get("by_verb"), fallback_bytes=kept_context
        )
        stored_segments = prompt.get("segments")
        if stored_segments:
            context_totals["segment_runs"] += 1
            for name, item in normalise_segments(stored_segments).items():
                bucket = context_totals["segments"][name]
                bucket["bytes"] += item["bytes"]
                bucket["cache_read"] += item["cache_read"]
                bucket["fresh_tokens_est"] += item["fresh_tokens_est"]
                bucket["est_usd"] += item["est_usd"]
        agent["context_bytes"] += kept_context
        agent["runs"] += 1
        if status == "completed":
            agent["completed"] += 1
        elif status == "failed":
            agent["failed"] += 1
            failed_rows.append(row)
        agent["input_tokens"] += own_part["input"]
        agent["output_tokens"] += own_part["output"]
        for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
            agent[key] = agent.get(key, 0) + own_part[key]
        for name, child in run_subagents.items():
            bucket = agent["subagents"].setdefault(
                name,
                {
                    "name": name,
                    "runs": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "input_cache_miss": 0,
                    "total": 0,
                },
            )
            bucket["runs"] += 1
            bucket["input_tokens"] += child["input"]
            bucket["output_tokens"] += child["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] = bucket.get(key, 0) + child[key]
        agent["nano_aiu"] += credits
        agent["last_run_at"] = max(agent["last_run_at"] or "", row["started_at"])

        moment = _utc_datetime(row["started_at"])
        if moment is not None:
            index = (int(moment.timestamp()) - series_anchor) // series_width
            point = series[min(max(index, 0), len(series) - 1)]
            point["runs"] += 1
            for key in TOKEN_ROLLUP_KEYS:
                point[key] = point.get(key, 0) + part[key]
            point["est_usd"] += cost["usd"]
            point["est_usd_off_peak"] += cost_off_peak
            point["est_usd_peak"] += cost_peak
            if cost["basis"] == "peak":
                point["peak_runs"] += 1
            else:
                point["off_peak_runs"] += 1

        day = (row["started_at"] or "")[:10]
        if day:
            bucket = daily.setdefault(
                day,
                {
                    "date": day,
                    "runs": 0,
                    "completed": 0,
                    "failed": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "input_cache_miss": 0,
                    "total": 0,
                    "nano_aiu": 0.0,
                    "est_usd": 0.0,
                    "est_usd_off_peak": 0.0,
                    "est_usd_peak": 0.0,
                    "peak_runs": 0,
                    "off_peak_runs": 0,
                },
            )
            bucket["runs"] += 1
            if status == "completed":
                bucket["completed"] += 1
            elif status == "failed":
                bucket["failed"] += 1
            bucket["input_tokens"] += part["input"]
            bucket["output_tokens"] += part["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] += part[key]
            bucket["nano_aiu"] += credits
            bucket["est_usd"] += cost["usd"]
            bucket["est_usd_off_peak"] += cost_off_peak
            bucket["est_usd_peak"] += cost_peak
            if cost["basis"] == "peak":
                bucket["peak_runs"] += 1
            else:
                bucket["off_peak_runs"] += 1

        for key in TOKEN_ROLLUP_KEYS:
            token_totals[key] += part[key]
        per_model = tokens.get("models") if isinstance(tokens.get("models"), dict) else {}
        model_parts = model_token_parts(tokens)
        model_covered = blank_token_totals()
        for model_name, usage in per_model.items():
            if not isinstance(usage, dict):
                continue
            tier = str(usage.get("tier") or "default")
            bucket = models_totals.setdefault(
                (str(model_name), tier),
                blank_model_bucket(str(model_name), tier),
            )
            bucket["runs"] += 1
            # Clipped to this run's own totals: a resumed session's cumulative
            # model counters must not re-count the previous run (see
            # model_token_parts).
            model_part = model_parts.get(str(model_name)) or token_split(usage)
            bucket["input_tokens"] += model_part["input"]
            bucket["output_tokens"] += model_part["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] += model_part[key]
            for key in TOKEN_ROLLUP_KEYS:
                model_covered[key] += model_part[key]
        # A run whose usage file has no ``models`` dict, or whose per-model
        # counters cover only part of the row, still contributes to the
        # headline. Attribute the remainder to an explicit row so ``models[]``
        # adds up to ``tokens.total`` and can never be read as a silent
        # complete breakdown. Clipping means every remainder is non-negative.
        residual = {
            "input": max(0, part["input"] - model_covered["input"]),
            "output": max(0, part["output"] - model_covered["output"]),
            "cache_read": max(0, part["cache_read"] - model_covered["cache_read"]),
            "cache_write": max(0, part["cache_write"] - model_covered["cache_write"]),
            "reasoning": max(0, part["reasoning"] - model_covered["reasoning"]),
        }
        residual["input_cache_miss"] = max(
            0, residual["input"] - residual["cache_read"] - residual["cache_write"]
        )
        residual["total"] = residual["input"] + residual["output"] + residual["reasoning"]
        if residual["total"]:
            bucket = models_totals.setdefault(
                (UNATTRIBUTED_MODEL, ""),
                blank_model_bucket(UNATTRIBUTED_MODEL, ""),
            )
            bucket["runs"] += 1
            bucket["input_tokens"] += residual["input"]
            bucket["output_tokens"] += residual["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] += residual[key]
        model_attributed_total += model_covered["total"]
        fallback = tokens.get("tier_fallback") if isinstance(tokens.get("tier_fallback"), dict) else None
        if fallback:
            # A cheap attempt that was abandoned for the default tier is its own
            # models row even when it produced no usage file, so the fallback
            # (model used, tier, reason) is always visible.
            model_name = str(fallback.get("model") or "default")
            tier = str(fallback.get("to") or "default")
            bucket = models_totals.setdefault(
                (model_name, tier),
                blank_model_bucket(model_name, tier),
            )
            bucket["fallbacks"] += 1
            reason = str(fallback.get("reason") or "")
            if reason:
                bucket["fallback_reasons"].append(reason)
        nano_aiu_total += credits

    for name, seconds in agent_seconds.items():
        agents[name]["duration"] = _duration_stats(seconds)
    for name in agents:
        agents[name].setdefault("duration", _duration_stats([]))
    for name, bucket in projects_totals.items():
        bucket["duration"] = _duration_stats(project_seconds.get(name, []))
        bucket["tasks"] = sum(1 for task in tasks_totals.values() if task["project"] == name)
        bucket["est_usd"] = round(bucket["est_usd"], 4)
    # SI-140: ``--project untagged`` (or a project slug) selects the task
    # rows for that project, so a reader sees which task is untagged without
    # a DB query. The row keeps its subject and agent; the selected view is
    # not clipped by the global top-N cap.
    tasks: list[dict] = []
    for bucket in tasks_totals.values():
        if selected_project is not None and bucket["project"] != selected_project:
            continue
        bucket["duration"] = _duration_stats(bucket.pop("duration_seconds"))
        # SI-142: compare the first two runs chronologically. A retry that
        # costs more input tokens than the run before it is amplification.
        inputs = [item[2] for item in sorted(bucket.pop("run_inputs"))]
        bucket["first_run_input_tokens"] = inputs[0] if inputs else 0
        bucket["second_run_input_tokens"] = inputs[1] if len(inputs) > 1 else None
        bucket["retry_amplified"] = len(inputs) > 1 and inputs[1] > inputs[0]
        # SI-199: per-task USD (run-basis total plus both fixed bases) and
        # cache breakdown, so a task can be ranked by dollars and cache use.
        bucket["est_usd"] = round(bucket["est_usd"], 6)
        bucket["est_usd_off_peak"] = round(bucket["est_usd_off_peak"], 6)
        bucket["est_usd_peak"] = round(bucket["est_usd_peak"], 6)
        bucket["cache_read"] = bucket["tokens"]["cache_read"]
        bucket["input_cache_miss"] = bucket["tokens"]["input_cache_miss"]
        bucket["cache_hit_pct"] = (
            round(
                100.0 * bucket["tokens"]["cache_read"] / bucket["tokens"]["input"],
                2,
            )
            if bucket["tokens"]["input"]
            else None
        )
        tasks.append(bucket)
    tasks.sort(
        key=lambda item: (
            -(item["tokens"]["total"]),
            item["message_id"],
        )
    )
    tasks_total = len(tasks)
    if selected_project is None:
        tasks = tasks[:TASK_ROLLUP_LIMIT]
    durations = {
        "overall": _duration_stats(all_seconds),
        "by_agent": {name: agents[name]["duration"] for name in agents},
        "by_project": {
            name: projects_totals[name]["duration"] for name in projects_totals
        },
    }
    # SI-139: ``projects[]`` carries tagged projects only. The project-less
    # aggregate moves to one explicit top-level ``untagged`` block so tagged
    # plus untagged still covers every task, run and token in the window.
    untagged = projects_totals.pop(UNTAGGED_PROJECT, None)
    if untagged is None:
        untagged = {
            "project": UNTAGGED_PROJECT,
            "runs": 0,
            "completed": 0,
            "failed": 0,
            "tasks": 0,
            "tokens": blank_token_totals(),
            "est_usd": 0.0,
            "duration": _duration_stats([]),
        }

    # ``models[]`` always covers the headline: the unattributed row carries any
    # tokens whose run had no ``models`` dict. The block below states the split
    # explicitly so a consumer that filters rows still sees the gap.
    unattributed_total = max(0, token_totals["total"] - model_attributed_total)
    models_coverage = {
        "headline_total": token_totals["total"],
        "attributed_total": model_attributed_total,
        "unattributed_total": unattributed_total,
        "attributed_percent": (
            round(100.0 * model_attributed_total / token_totals["total"], 2)
            if token_totals["total"]
            else 100.0
        ),
        "complete": unattributed_total == 0,
    }

    tool_counts = tool_failure_counts(conn, since, run_ids=selected_run_ids)
    context_totals["by_tool"] = finish_tool_output(context_totals["by_tool"])
    context_totals["by_verb"] = finish_tool_output(context_totals["by_verb"])
    for bucket in context_totals["segments"].values():
        bucket["est_usd"] = round(bucket["est_usd"], 6)
    context_totals["segment_cost"] = segment_cost_assumption()
    deliverable_block = deliverables(
        home,
        since=since,
        until=db.iso(now),
        usd=cost_totals["usd"],
        inputs=deliverables_frozen,
    )

    data = {
        "generated_at": db.iso(),
        "window_days": days,
        "since": since,
        "messages": message_counts,
        "queued": queued,
        "running": running,
        "oldest_queued_seconds": _seconds_since(oldest["created_at"] if oldest else None, now=now),
        "runs": {
            "total": len(run_rows),
            "by_status": runs_by_status,
        },
        # SI-026: failed runs grouped by a fixed error class, so a spike is
        # triaged from `metrics` without opening each log.
        # SI-094: failed tool calls by tool, same window; ``tool_total`` is its
        # own unit and is not expected to equal the failed-run total.
        # SI-111: tool errors also carry their own class block (``tool_by_class``)
        # so it cannot overwrite the run-level ``by_class``.
        "failures": {
            **failure_classes(failed_rows),
            "tool_total": tool_counts["tool_total"],
            "by_tool": tool_counts["by_tool"],
            "tool_by_class": tool_counts["by_class"],
        },
        # SI-099: guard denials by rule over the same window, so a recurring
        # block becomes a tunable instruction fix instead of a lost turn.
        "denials": denial_counts(conn, since, run_ids=selected_run_ids),
        # SI-195: provider turn retries over the same window; retry events
        # carry ephemeral: true in their payload but persist and are counted.
        "turn_retries": turn_retry_counts(
            conn, since, run_ids=selected_run_ids
        ),
        # SI-186: capped bash-read routes, kept apart from denials because the
        # call ran bounded instead of being blocked.
        "guard_routed": guard_routed_counts(
            conn, since, run_ids=selected_run_ids
        ),
        # SI-147: session.skill_load_fail joined to session.skills_loaded, so
        # a failed load is distinguishable from a skill that was not needed.
        # SI-150: per-agent index items, body reads and last read timestamp.
        "skills": {
            **skill_load_counts(conn, since, run_ids=selected_run_ids),
            "agents": [skill_agents[name] for name in sorted(skill_agents)],
        },
        "tokens": token_totals,
        # Informational only: tokens remain the budget unit for `metrics budget`.
        # A 'peak' split is only reported when peak rates are relevant; on a
        # flat table those runs were charged off-peak, so they count there.
        "cost": cost_summary(
            cost_totals["usd"],
            cost_totals["usd_off_peak"],
            cost_totals["usd_peak"],
            peak_runs=cost_totals["peak_runs"] if peak_relevant() else 0,
            off_peak_runs=cost_totals["off_peak_runs"]
            + (0 if peak_relevant() else cost_totals["peak_runs"]),
            assumed_runs=cost_totals["assumed_runs"],
            now=rate_now,
        ),
        # The window in force, described from config, so the panel can derive
        # the state even if a payload ever lacks cost.current_peak.
        "peak_window": _effective_peak_window().describe(),
        # SI-074: scheduled ticks moved out of the paid peak window.
        "deferred_by_window": deferred_by_window(conn, days=days, now=now),
        "models": [models_totals[key] for key in sorted(models_totals)],
        "models_coverage": models_coverage,
        "context": context_totals,
        # SI-176: agent-invoked read verbs default-on concise adoption.
        "concise": concise_counts(conn, since),
        # SI-136: per-assembly prompt-economy counters from tokens.prompt,
        # including journal_injected and project_notes_bytes next to
        # skills_index_items so an inert knob is visible in metrics --json.
        "prompts": sorted(
            prompt_rows,
            key=lambda item: (str(item["started_at"] or ""), item["run_id"]),
        ),
        # SI-145: top-10 memory keys by bytes injected in the window.
        "memory_keys": sorted(
            memory_key_totals.values(),
            key=lambda item: (-item["bytes"], -item["runs"], item["scope"], item["key"]),
        )[:10],
        # SI-030/SI-036: the tool-output figures under their gate path
        # (metrics.tool_output.*), same numbers as "context".
        "tool_output": context_totals,
        "nano_aiu": nano_aiu_total,
        "cancellations": cancellations(conn, days=days, now=now),
        "agents": [agents[name] for name in sorted(agents)],
        "daily": [daily[day] for day in sorted(daily)],
        # Intraday token series for the panel: 1h buckets for 1d, 4h for 3d,
        # daily for longer windows. Same window and attribution as `daily`.
        "series": series,
        # Project/task token attribution (runs -> messages.project) and
        # wall-clock percentiles, all additive to the keys above.
        "projects": [projects_totals[name] for name in sorted(projects_totals)],
        "untagged": untagged,
        "tasks": tasks,
        "tasks_total": tasks_total,
        "durations": durations,
        # SI-123: outcome denominators for the spend block.
        "deliverables": deliverable_block,
        "cost_per_merge": deliverable_block["cost_per_merge"],
        "cost_per_artifact": deliverable_block["cost_per_artifact"],
    }
    if schedules:
        data["schedules"] = schedule_costs(conn, days=days, now=now)
    return data


DEFAULT_CACHE_HIT_WARN_DELTA_PP = 5.0
DEFAULT_CACHE_TOP_RUNS = 10
UNLISTED_SCHEDULE = "unlisted"
#: Cause bucket for a run that paid miss tokens without a recorded prefix
#: change or tool output: flat per-request misses or events older than the window.
NO_PREFIX_CHANGE_CAUSE = "no_prefix_change"
#: Cause used when a ``prompt_cache_prefix_change`` event has no parseable
#: ``changes`` list (an overloaded event is stored compacted).
UNSPECIFIED_PREFIX_CHANGE_CAUSE = "prefix_change_unspecified"
#: SI-164: cause for a run whose static prefix did not change but whose prompt
#: grew with tool output (the run has a tool completion and no prefix-change
#: event). It used to be folded into ``no_prefix_change``.
TOOL_OUTPUT_UNCHANGED_CAUSE = "tool_output_unchanged"
TOOL_OUTPUT_EVENT_TYPE = "tool.execution_complete"


def _cache_bucket(field: str, key: str) -> dict:
    return {
        field: key,
        "runs": 0,
        "input_tokens": 0,
        "cache_read": 0,
        "cache_miss": 0,
        "est_miss_usd": 0.0,
        "assumed_runs": 0,
        "hit_ratio": None,
        "warn": False,
    }


def _cache_rows(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Runs in the window with their message idempotency key (schedule attribution).

    The join is optional because old/partial DBs may lack ``messages``; a run
    without a key then falls into the unlisted bucket instead of disappearing.
    """
    if _table_exists(conn, "messages"):
        return conn.execute(
            "SELECT r.id, r.agent, r.started_at, r.tokens_json, "
            "m.idempotency_key AS key "
            "FROM runs r LEFT JOIN messages m ON m.id = r.message_id "
            "WHERE r.started_at >= ?",
            (since,),
        ).fetchall()
    return conn.execute(
        "SELECT id, agent, started_at, tokens_json, NULL AS key FROM runs "
        "WHERE started_at >= ?",
        (since,),
    ).fetchall()


def _finish_cache_bucket(bucket: dict) -> None:
    if bucket["input_tokens"]:
        bucket["hit_ratio"] = round(bucket["cache_read"] / bucket["input_tokens"], 4)
    bucket["est_miss_usd"] = round(bucket["est_miss_usd"], 4)


def _cache_sort_key(field: str):
    def key(bucket: dict):
        ratio = bucket["hit_ratio"]
        return (ratio is None, ratio if ratio is not None else 0.0, bucket[field])

    return key


def _miss_causes_by_run(conn: sqlite3.Connection, since: str) -> dict[str, list[str]]:
    """Run id -> unique causes observed in its events.

    A ``prompt_cache_prefix_change`` event names the static-prefix contributions
    whose bytes changed (``data.changes[].contribution``); those names stay the
    run's cause and win over tool output in the same run. A run without a
    prefix-change event but with a ``tool.execution_complete`` event changed only
    through tool output, so it is bucketed as ``tool_output_unchanged`` (SI-164)
    instead of ``no_prefix_change``. A missing events table (minimal fixtures or
    pre-event DBs) means no cause was observed, never an error.
    """
    if not _table_exists(conn, "events"):
        return {}
    try:
        rows = conn.execute(
            "SELECT run_id, type, payload FROM events"
            " WHERE type IN ('prompt_cache_prefix_change', ?)"
            " AND substr(ts, 1, 19) >= ?",
            (TOOL_OUTPUT_EVENT_TYPE, since[:19]),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    causes: dict[str, list[str]] = {}
    tool_output_runs: set[str] = set()
    for row in rows:
        run_id = str(row["run_id"])
        if row["type"] == TOOL_OUTPUT_EVENT_TYPE:
            tool_output_runs.add(run_id)
            continue
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        changes = data.get("changes") if isinstance(data, dict) else None
        names: list[str] = []
        if isinstance(changes, list):
            for change in changes:
                if not isinstance(change, dict):
                    continue
                name = str(change.get("contribution") or "").strip()
                if name and name not in names:
                    names.append(name)
        if not names:
            names = [UNSPECIFIED_PREFIX_CHANGE_CAUSE]
        bucket = causes.setdefault(run_id, [])
        for name in names:
            if name not in bucket:
                bucket.append(name)
    for run_id in tool_output_runs:
        if run_id not in causes:
            causes[run_id] = [TOOL_OUTPUT_UNCHANGED_CAUSE]
    return causes


def _assign_cause_shares(causes: list[dict], window_miss: int) -> None:
    """Set cause shares in basis points so they sum to exactly 100% (SI-164).

    Flooring every exact share and giving the leftover basis points to the
    largest fractional remainders keeps the printed percentages at 100.00%
    instead of drifting by per-bucket rounding.
    """
    if not window_miss:
        for bucket in causes:
            bucket["share"] = 0.0
        return
    total_bps = 10000
    raw = [int(bucket["cache_miss"]) * total_bps for bucket in causes]
    shares = [value // window_miss for value in raw]
    leftover = max(0, total_bps - sum(shares))
    order = sorted(
        range(len(causes)),
        key=lambda index: (-(raw[index] % window_miss), index),
    )
    for index in order[:leftover]:
        shares[index] += 1
    for bucket, bps in zip(causes, shares):
        bucket["share"] = round(bps / total_bps, 4)


def _miss_cause_report(
    conn: sqlite3.Connection,
    since: str,
    runs: list[dict],
    top_runs: list[dict],
    totals: dict,
) -> dict:
    """Join every run to its prefix-change contributions and share the misses.

    Each run is charged to exactly one cause bucket so the shares add up to the
    window miss total: a run that changed two contributions is labelled with both
    (``a+b``) instead of being double-counted. ``misses`` counts the runs that
    actually paid miss tokens, which is the "one change, one miss" case.
    """
    causes_by_run = _miss_causes_by_run(conn, since)
    buckets: dict[str, dict] = {}
    for run in runs:
        names = causes_by_run.get(str(run["run"])) or [NO_PREFIX_CHANGE_CAUSE]
        run["causes"] = names
        run["cause"] = names[0] if len(names) == 1 else "+".join(names)
        bucket = buckets.setdefault(
            run["cause"],
            {
                "contribution": run["cause"],
                "runs": 0,
                "misses": 0,
                "cache_miss": 0,
                "share": 0.0,
            },
        )
        bucket["runs"] += 1
        bucket["cache_miss"] += run["cache_miss"]
        bucket["misses"] += 1 if run["cache_miss"] > 0 else 0
    window_miss = int(totals.get("input_cache_miss") or 0)
    ordered = sorted(
        buckets.values(), key=lambda item: (-item["cache_miss"], item["contribution"])
    )
    _assign_cause_shares(ordered, window_miss)
    attributed = [
        bucket
        for bucket in ordered
        if bucket["contribution"]
        not in (NO_PREFIX_CHANGE_CAUSE, TOOL_OUTPUT_UNCHANGED_CAUSE)
    ]
    attributed_miss = sum(bucket["cache_miss"] for bucket in attributed)
    return {
        "enabled": True,
        "window_miss_tokens": window_miss,
        "attributed_runs": sum(bucket["runs"] for bucket in attributed),
        "attributed_misses": sum(bucket["misses"] for bucket in attributed),
        "attributed_miss_tokens": attributed_miss,
        "attributed_share": (
            round(attributed_miss / window_miss, 4) if window_miss else None
        ),
        "causes": ordered,
        "top_runs": top_runs,
        "events_table": _table_exists(conn, "events"),
    }


def cache_attribution(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    top: int = DEFAULT_CACHE_TOP_RUNS,
    warn_delta_pp: float | None = None,
    miss_report: bool = False,
) -> dict:
    """Cache hit ratio per schedule and agent plus the worst individual runs.

    Reuses the scheduler's ``<schedule-id>:<slot>`` idempotency key for schedule
    attribution (the same mapping as ``schedule_costs``); runs whose key is not a
    known schedule are bucketed as ``unlisted``. A run with no ``cacheReadTokens``
    field is counted as all-miss and reported as ``assumed``, never as a hit.

    ``miss_report=True`` additionally joins each run to its
    ``prompt_cache_prefix_change`` contributions and tool output events and
    reports the share of window miss tokens per cause (SI-125, SI-164).
    """
    days = max(1, min(int(days), 365))
    top = max(1, min(int(top), 100))
    since = db.iso(db.utcnow() - timedelta(days=days))
    schedule_ids: set[str] = set()
    if _table_exists(conn, "schedules"):
        schedule_ids = {row[0] for row in conn.execute("SELECT id FROM schedules")}

    totals = blank_token_totals()
    total_miss_usd = 0.0
    assumed_runs = 0
    schedules: dict[str, dict] = {}
    agents: dict[str, dict] = {}
    runs: list[dict] = []
    for row in _cache_rows(conn, since):
        key = row["key"] or ""
        schedule = key.split(":", 1)[0] if ":" in key else ""
        if schedule not in schedule_ids:
            schedule = UNLISTED_SCHEDULE
        agent = row["agent"] or "unknown"
        tokens = db.loads(row["tokens_json"], {}) or {}
        if not isinstance(tokens, dict):
            tokens = {}
        part = token_split(tokens)
        assumed = tokens.get("cacheReadTokens") is None and part["input"] > 0
        rates = FLASH_PRICING["rates"].get(cost_basis(row["started_at"])) \
            or FLASH_PRICING["rates"]["off_peak"]
        miss_usd = part["input_cache_miss"] * rates["input_cache_miss"] / FLASH_PRICING["unit_tokens"]

        totals["input"] += part["input"]
        totals["cache_read"] += part["cache_read"]
        totals["input_cache_miss"] += part["input_cache_miss"]
        totals["output"] += part["output"]
        totals["total"] += part["total"]
        total_miss_usd += miss_usd
        assumed_runs += 1 if assumed else 0

        for table, field, name in (
            (schedules, "schedule", schedule),
            (agents, "agent", agent),
        ):
            bucket = table.setdefault(name, _cache_bucket(field, name))
            bucket["runs"] += 1
            bucket["input_tokens"] += part["input"]
            bucket["cache_read"] += part["cache_read"]
            bucket["cache_miss"] += part["input_cache_miss"]
            bucket["est_miss_usd"] += miss_usd
            bucket["assumed_runs"] += 1 if assumed else 0

        runs.append(
            {
                "run": row["id"],
                "agent": agent,
                "schedule": schedule,
                "started_at": row["started_at"],
                "input_tokens": part["input"],
                "cache_read": part["cache_read"],
                "cache_miss": part["input_cache_miss"],
                "est_miss_usd": round(miss_usd, 4),
                "assumed": assumed,
            }
        )

    window_ratio = (
        round(totals["cache_read"] / totals["input"], 4) if totals["input"] else None
    )
    delta_pp = DEFAULT_CACHE_HIT_WARN_DELTA_PP if warn_delta_pp is None else max(0.0, float(warn_delta_pp))
    threshold = None if window_ratio is None else max(0.0, window_ratio - delta_pp / 100.0)
    for table, field in ((schedules, "schedule"), (agents, "agent")):
        for bucket in table.values():
            _finish_cache_bucket(bucket)
            if threshold is not None and bucket["hit_ratio"] is not None:
                bucket["warn"] = bucket["hit_ratio"] < threshold
    ordered_schedules = sorted(schedules.values(), key=_cache_sort_key("schedule"))
    ordered_agents = sorted(agents.values(), key=_cache_sort_key("agent"))
    top_runs = sorted(runs, key=lambda item: (-item["cache_miss"], item["run"]))[:top]
    miss_causes = (
        _miss_cause_report(conn, since, runs, top_runs, totals) if miss_report else None
    )

    return {
        "window_days": days,
        "since": since,
        "top": top,
        "totals": {
            **totals,
            "cache_miss": totals["input_cache_miss"],
            "est_miss_usd": round(total_miss_usd, 4),
        },
        "window_hit_ratio": window_ratio,
        "warn": {
            "delta_pp": round(delta_pp, 2),
            "threshold_ratio": round(threshold, 4) if threshold is not None else None,
            "warned_schedules": [b["schedule"] for b in ordered_schedules if b["warn"]],
            "warned_agents": [b["agent"] for b in ordered_agents if b["warn"]],
            "warn_only": True,
        },
        "schedules": ordered_schedules,
        "agents": ordered_agents,
        "top_runs": top_runs,
        "unlisted": next(
            (b for b in ordered_schedules if b["schedule"] == UNLISTED_SCHEDULE), None
        ),
        "assumed_runs": assumed_runs,
        "assumption": FLASH_CACHE_SPLIT_ASSUMPTION,
        "rates_usd_per_million": FLASH_PRICING["rates"],
        **({"miss_report": miss_causes} if miss_causes is not None else {}),
    }


def _ratio_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.2f}%"


def render_cache_report(data: dict) -> str:
    """Plain-text cache attribution for `metrics cache`."""
    totals = data["totals"]
    warn = data["warn"]
    threshold = warn["threshold_ratio"]
    lines = [
        f"window: {data['window_days']}d since {data['since']}",
        "cache: input={input} cache_hit={hit} cache_miss={miss} hit_ratio={ratio}"
        " out={output} est_miss_usd=${usd:.4f}".format(
            input=format_tokens(totals["input"]),
            hit=format_tokens(totals["cache_read"]),
            miss=format_tokens(totals["cache_miss"]),
            ratio=_ratio_text(data["window_hit_ratio"]),
            output=format_tokens(totals["output"]),
            usd=float(totals["est_miss_usd"]),
        ),
    ]
    if threshold is None:
        lines.append("warn: no runs in window (warn-only)")
    else:
        lines.append(
            "warn: hit ratio below {thr} (window {avg} - {delta:.1f} points);"
            " warn-only".format(
                thr=_ratio_text(threshold),
                avg=_ratio_text(data["window_hit_ratio"]),
                delta=warn["delta_pp"],
            )
        )
    for title, field, items in (
        ("schedules", "schedule", data["schedules"]),
        ("agents", "agent", data["agents"]),
    ):
        lines.append(f"{title} (worst first):")
        if not items:
            lines.append("  (none)")
        for item in items:
            lines.append(
                "  {name} runs={runs} input={input} hit={hit} ratio={ratio}"
                " miss={miss} est_miss_usd=${usd:.4f}{flag}".format(
                    name=item[field],
                    runs=item["runs"],
                    input=format_tokens(item["input_tokens"]),
                    hit=format_tokens(item["cache_read"]),
                    ratio=_ratio_text(item["hit_ratio"]),
                    miss=format_tokens(item["cache_miss"]),
                    usd=float(item["est_miss_usd"]),
                    flag=" WARN" if item["warn"] else "",
                )
            )
    lines.append(f"top {data['top']} runs by cache-miss tokens:")
    if not data["top_runs"]:
        lines.append("  (none)")
    show_cause = bool(data.get("miss_report"))
    for item in data["top_runs"]:
        lines.append(
            "  {run} agent={agent} schedule={schedule} miss={miss}"
            " est_miss_usd=${usd:.4f} started={started}{cause}{flag}".format(
                run=item["run"],
                agent=item["agent"],
                schedule=item["schedule"],
                miss=format_tokens(item["cache_miss"]),
                usd=float(item["est_miss_usd"]),
                started=item["started_at"],
                cause=f" cause={item['cause']}" if show_cause else "",
                flag=" (assumed all-miss)" if item["assumed"] else "",
            )
        )
    miss_report = data.get("miss_report")
    if miss_report:
        lines.append("cache-miss causes (prefix-change contributions and tool output):")
        if not miss_report["causes"]:
            lines.append("  (none)")
        for item in miss_report["causes"]:
            lines.append(
                "  {name} runs={runs} misses={misses} miss={miss}"
                " share={share}".format(
                    name=item["contribution"],
                    runs=item["runs"],
                    misses=item["misses"],
                    miss=format_tokens(item["cache_miss"]),
                    share=f"{item['share'] * 100:.2f}%",
                )
            )
        if not miss_report["events_table"]:
            lines.append(
                "note: no events table; every run is bucketed as"
                " '{bucket}'".format(bucket=NO_PREFIX_CHANGE_CAUSE)
            )
        else:
            lines.append(
                "attributed: {runs} run(s) with a prefix-change event ({misses} with"
                " miss tokens); {miss} of {total} window miss tokens ({share})".format(
                    runs=miss_report["attributed_runs"],
                    misses=miss_report["attributed_misses"],
                    miss=format_tokens(miss_report["attributed_miss_tokens"]),
                    total=format_tokens(miss_report["window_miss_tokens"]),
                    share=_ratio_text(miss_report["attributed_share"]),
                )
            )
    if data.get("unlisted"):
        unlisted = data["unlisted"]
        lines.append(
            "note: {runs} run(s) had no schedule attribution; bucketed as"
            " '{bucket}' ({miss} cache-miss tokens)".format(
                runs=unlisted["runs"],
                bucket=UNLISTED_SCHEDULE,
                miss=format_tokens(unlisted["cache_miss"]),
            )
        )
    if data["assumed_runs"]:
        lines.append(
            f"assumed: {data['assumed_runs']} run(s) had no cache-hit split and are charged"
            " as all-miss (upper bound)"
        )
    return "\n".join(lines)


def budget_escalation(result: dict, *, override_tokens: int) -> tuple[str, str]:
    """Build the ``needs_input`` subject and body for a budget escalation.

    The body carries the measured tokens, the window, the cap and a recommended
    override so the human can approve a new cap without inspecting the host.
    """
    scope = result.get("schedule") or result.get("agent") or "unknown"
    days = int(result.get("days", DEFAULT_BUDGET_DAYS))
    measured = int(result.get("measured_tokens", 0))
    cap = int(result.get("max_tokens", DEFAULT_BUDGET_TOKENS))
    band = result.get("band") or budget_band(measured, cap)
    label = "at/over the cap" if band == "over" else "in the warning band"
    subject = f"[BUDGET] {scope} {label}: {format_tokens(measured)} tokens in {days}d (cap {format_tokens(cap)})"
    body = "\n".join(
        [
            f"The scheduled work `{scope}` is {label} for its {days}-day token budget.",
            "",
            f"- measured: {measured:,} tokens (input+output) in the trailing {days}d",
            f"- cap: {cap:,} tokens",
            f"- warning band: {int(float(result.get('warn_at', DEFAULT_BUDGET_WARN_AT)) * 100)}% ({int(cap * float(result.get('warn_at', DEFAULT_BUDGET_WARN_AT))):,} tokens)",
            f"- ticks measured: {int(result.get('ticks', 0))}",
            "",
            (
                "The tick was skipped while the cap is exceeded; the schedule resumes as soon as "
                "the cap is raised or the window rolls over."
                if band == "over"
                else "The tick still runs at this level; the loop stops only once it is over the cap."
            ),
            (
                f"Recommended override: `--max-tokens {int(override_tokens):,}` "
                f"({format_tokens(int(override_tokens))}) in the guard for `{scope}`."
            ),
            "",
            "Reply with the approved cap to continue, or change the `--max-tokens` value in "
            "system/config/org.json (schedule `guard`). See system/GUARDS.md.",
        ]
    )
    return subject, body


def _skill_load_line(skills: dict) -> str:
    """One table line joining skill load failures to session.skills_loaded."""
    loaded = int(skills.get("loaded", 0) or 0)
    failed = int(skills.get("failed", 0) or 0)
    if not failed:
        line = f"skills: loaded={loaded}  failed=0  (none)"
    else:
        parts = [f"loaded={loaded}", f"failed={failed}"]
        by_skill = skills.get("failed_by_skill") or {}
        if by_skill:
            parts.append(
                "by skill: "
                + "  ".join(f"{name}={count}" for name, count in by_skill.items())
            )
        by_reason = skills.get("failed_by_reason") or {}
        if by_reason:
            parts.append(
                "by reason: "
                + "  ".join(f"{name}={count}" for name, count in by_reason.items())
            )
        line = "skills: " + "  ".join(parts)
    agents = skills.get("agents") or []
    if agents:
        adoption = "  ".join(
            f"{row.get('agent')}:index={int(row.get('skills_index_items', 0) or 0)}"
            f",reads={int(row.get('skill_body_reads', 0) or 0)}"
            f",last={row.get('last_read') or '-'}"
            for row in agents
        )
        line += "  adoption: " + adoption
    return line


def _guard_routed_line(routed: dict) -> str:
    text = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (routed.get("by_rule") or {}).items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    return f"guard routed: {text or '0'}  (total={routed.get('total', 0)})"


def _turn_retry_line(retries: dict) -> str:
    reasons = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (retries.get("by_reason") or {}).items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    agents = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (retries.get("by_agent") or {}).items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    return (
        f"turn retries: {reasons or '0'}"
        f"  (total={retries.get('total', 0)},"
        f" affected_runs={retries.get('affected_runs', 0)})"
        f"  agents: {agents or '0'}"
    )


def render_table(data: dict) -> str:
    """Plain-text summary for `metrics --format table`."""
    failures = data.get("failures") or {}
    tools = failures.get("by_tool") or {}
    tool_text = "  ".join(
        f"{name}={count}"
        for name, count in sorted(tools.items(), key=lambda item: (-item[1], item[0]))
    )
    tool_classes = failures.get("tool_by_class") or {}
    tool_class_text = "  ".join(
        f"{name}={count}"
        for name, count in tool_classes.items()
        if count
    )
    denials = data.get("denials") or {}
    denial_text = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (denials.get("by_rule") or {}).items(), key=lambda item: (-item[1], item[0])
        )
    )
    lines = [
        _window_line(data),
        f"messages: " + "  ".join(f"{k}={v}" for k, v in sorted(data["messages"].items())),
        f"queued: {data['queued']}  running: {data['running']}",
        f"runs: {data['runs']['total']}  " + "  ".join(
            f"{k}={v}" for k, v in sorted(data["runs"]["by_status"].items())
        ),
        "failures: " + (
            "  ".join(
                f"{k}={v}"
                for k, v in data["failures"]["by_class"].items()
                if v
            )
            or "0"
        )
        + f"  (total={data['failures']['total']})",
        f"tool failures: {tool_text or '0'}  (total={failures.get('tool_total', 0)})",
        f"tool failure classes: {tool_class_text or '0'}"
        f"  (total={failures.get('tool_total', 0)})",
        f"denials: {denial_text or '0'}  (total={denials.get('total', 0)})",
        _turn_retry_line(data.get("turn_retries") or {}),
        _guard_routed_line(data.get("guard_routed") or {}),
        "concise: calls={calls} concise_calls={concise_calls} adoption={adoption:.0%}"
        " bytes_saved={bytes_saved}".format(
            calls=(data.get("concise") or {}).get("calls", 0),
            concise_calls=(data.get("concise") or {}).get("concise_calls", 0),
            adoption=float((data.get("concise") or {}).get("adoption", 0.0) or 0.0),
            bytes_saved=(data.get("concise") or {}).get("bytes_saved", 0),
        ),
        _skill_load_line(data.get("skills") or {}),
        f"cancellations: {data['cancellations']['total']}",
    ]
    cost = data.get("cost") or {}
    tokens = data.get("tokens") or {}
    lines += [
        "tokens: total={total} in={input} (cache_hit={cache_read} cache_miss={cache_miss}"
        " cache_write={cache_write}) out={output} reasoning={reasoning}".format(
            total=tokens.get("total", 0),
            input=tokens.get("input", 0),
            cache_read=tokens.get("cache_read", 0),
            cache_miss=tokens.get("input_cache_miss", 0),
            cache_write=tokens.get("cache_write", 0),
            output=tokens.get("output", 0),
            reasoning=tokens.get("reasoning", 0),
        ),
        "cost: est. USD ${usd:.4f} ({model} {basis} basis; off-peak ${off:.4f}, peak ${peak:.4f}; "
        "{assumed} run(s) assumed all-cache-miss)".format(
            usd=float(cost.get("est_usd", 0.0)),
            model=cost.get("model", FLASH_MODEL),
            basis=cost.get("basis", "off_peak"),
            off=float(cost.get("est_usd_off_peak", 0.0)),
            peak=float(cost.get("est_usd_peak", 0.0)),
            assumed=int(cost.get("assumed_cache_miss_runs", 0)),
        ),
    ]
    deliverable_block = data.get("deliverables") or {}
    per_merge = deliverable_block.get("cost_per_merge")
    per_artifact = deliverable_block.get("cost_per_artifact")
    lines.append(
        "deliverables: {merges} merged PR(s), {artifacts} artifact(s); "
        "USD per merge={merge}, per artifact={artifact}".format(
            merges=int(deliverable_block.get("merges", 0)),
            artifacts=int(deliverable_block.get("artifacts", 0)),
            merge=f"${per_merge:.4f}" if per_merge is not None else "n/a",
            artifact=f"${per_artifact:.4f}" if per_artifact is not None else "n/a",
        )
    )
    lines += [
        "context: {kept} bytes kept, {omitted} omitted ({n} run(s) truncated),"
        " prompt {prompt} bytes/run over {runs} run(s)".format(
            kept=data["context"]["bytes"],
            omitted=data["context"]["omitted_bytes"],
            n=data["context"]["truncations"],
            prompt=(data["context"]["prompt_bytes"] // data["context"]["prompt_runs"])
            if data["context"]["prompt_runs"]
            else 0,
            runs=data["context"]["prompt_runs"],
        ),
        " history replay: {runs} run(s), {compacted} stubbed payload(s),"
        " {saved} bytes saved".format(
            runs=data["context"].get("replay_runs", 0),
            compacted=data["context"].get("compactions", 0),
            saved=data["context"].get("compaction_saved_bytes", 0),
        ),
    ]
    for name, item in data["context"].get("segments", {}).items():
        lines.append(
            f"  segment {name}: {item['bytes']} bytes, cache_read={item['cache_read']},"
            f" fresh_est={item.get('fresh_tokens_est', 0)},"
            f" est_usd={float(item.get('est_usd', 0.0)):.6f}"
        )
    memory_keys = data.get("memory_keys") or []
    if memory_keys:
        lines.append("memory keys (top 10 by injected bytes):")
        for item in memory_keys:
            lines.append(
                f"  [{item.get('scope') or '?'}] {item.get('key')}:"
                f" {item.get('bytes', 0)} bytes over {item.get('runs', 0)} run(s)"
            )
    width = max([len(reason) for reason in data["cancellations"]["by_reason"]] + [6])
    for reason, count in data["cancellations"]["by_reason"].items():
        lines.append(f"  {reason.ljust(width)}  {count}")
    if not data["cancellations"]["by_reason"]:
        lines.append("  (none)")
    if data["cancellations"]["by_code"]:
        lines.append("  by code:")
        width = max([len(code) for code in data["cancellations"]["by_code"]] + [6])
        for code, count in data["cancellations"]["by_code"].items():
            lines.append(f"  {code.ljust(width)}  {count}")
    coverage = data["cancellations"].get("coverage") or {}
    if coverage:
        lines.append(
            "  coverage: reason {reason}/{total} ({reason_pct:.1f}%), "
            "code {code}/{total} ({code_pct:.1f}%)".format(
                reason=coverage.get("reason_recorded", 0),
                code=coverage.get("code_recorded", 0),
                total=coverage.get("total", 0),
                reason_pct=100.0 * coverage.get("reason_ratio", 0.0),
                code_pct=100.0 * coverage.get("code_ratio", 0.0),
            )
        )
    lifetime = data["cancellations"].get("lifetime") or {}
    if lifetime.get("total"):
        lines.append(
            "  lifetime: {total} cancelled; reason unrecorded={reason},"
            " code unrecorded={code} (pre-column rows are not recoverable)".format(
                total=lifetime.get("total", 0),
                reason=lifetime.get("reason_unrecorded", 0),
                code=lifetime.get("code_unrecorded", 0),
            )
        )
    if data.get("models"):
        lines.append("models:")
        for model in data["models"]:
            lines.append(
                "  {model} [{tier}]: runs={runs} in={input_tokens}"
                " (cache_hit={cache_read} cache_miss={input_cache_miss}) out={output_tokens}"
                " total={total} fallbacks={fallbacks}".format(
                    **model
                )
            )
            for reason in model["fallback_reasons"]:
                lines.append(f"    fallback: {reason}")
        coverage = data.get("models_coverage") or {}
        if coverage:
            lines.append(
                "models coverage: {attributed} of {headline} tokens"
                " ({percent}%) attributed; unattributed={unattributed}".format(
                    attributed=coverage.get("attributed_total", 0),
                    headline=coverage.get("headline_total", 0),
                    percent=coverage.get("attributed_percent", 0),
                    unattributed=coverage.get("unattributed_total", 0),
                )
            )
    else:
        lines.append("models: (none recorded)")
    subagent_lines = []
    for agent in data.get("agents") or []:
        for name, sub in sorted((agent.get("subagents") or {}).items()):
            subagent_lines.append(
                "  {parent}->{child}: runs={runs} in={input} out={output} total={total}".format(
                    parent=agent["name"],
                    child=name,
                    runs=sub.get("runs", 0),
                    input=sub.get("input_tokens", 0),
                    output=sub.get("output_tokens", 0),
                    total=sub.get("total", 0),
                )
            )
    if subagent_lines:
        lines.append("subagents (split from the parent run):")
        lines.extend(subagent_lines)
    overall = data.get("durations", {}).get("overall") or {}
    if overall.get("runs"):
        lines.append(
            "duration: p50={p50}s p90={p90}s over {runs} run(s)".format(
                p50=overall["p50_seconds"], p90=overall["p90_seconds"], runs=overall["runs"]
            )
        )
    untagged = data.get("untagged") or {}
    if data.get("projects") or untagged.get("runs"):
        lines.append("projects:")
        for item in [*(data.get("projects") or []), *(
            [untagged] if untagged.get("runs") else []
        )]:
            tokens = item["tokens"]
            lines.append(
                "  {project}: runs={runs} total={total} in={input}"
                " (cache_hit={cache_read}) out={output} p50={p50}s".format(
                    project=item["project"],
                    runs=item["runs"],
                    total=tokens["total"],
                    input=tokens["input"],
                    cache_read=tokens["cache_read"],
                    output=tokens["output"],
                    p50=item["duration"]["p50_seconds"],
                )
            )
    return "\n".join(lines)


def context_report(conn, last: int = 20, by_tool: bool = False) -> dict:
    """SI-030/SI-184: recent capped runs plus per-tool/per-verb result telemetry."""
    last = max(1, int(last))
    try:
        rows = conn.execute(
            "SELECT run_id, MAX(ts) AS ts FROM ("
            " SELECT run_id, ts FROM events WHERE type = 'context.truncated'"
            " UNION ALL"
            " SELECT id AS run_id, COALESCE(started_at, '') AS ts FROM runs"
            " WHERE tokens_json LIKE '%\"by_tool\"%'"
            ") GROUP BY run_id ORDER BY ts DESC LIMIT ?",
            (last,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(
            "SELECT run_id, MAX(ts) AS ts FROM events"
            " WHERE type = 'context.truncated' GROUP BY run_id ORDER BY ts DESC LIMIT ?",
            (last,),
        ).fetchall()
    runs: list[dict] = []
    global_by_tool: dict[str, dict] = {}
    global_by_verb: dict[str, dict] = {}
    totals = {
        "truncations": 0,
        "duplicates": 0,
        "omitted_bytes": 0,
        "seen_bytes": 0,
        "deduped_bytes": 0,
        "delta_repeats": 0,
        "delta_saved_bytes": 0,
        "evicted_bytes": 0,
        "evicted_calls": 0,
        "normalized_bytes": 0,
        "turn_omitted_bytes": 0,
        "path_omitted_bytes": 0,
        "spill_paths": 0,
        "unresolved_spills": 0,
        "spills_reclaimed_bytes": 0,
        "spill_digest_bytes": 0,
        "history_saved_bytes": {"total": 0, "by_class": {}},
    }
    for row in rows:
        run = conn.execute(
            "SELECT agent, status, started_at, tokens_json FROM runs WHERE id = ?", (row["run_id"],)
        ).fetchone()
        tokens = db.loads(run["tokens_json"], {}) if run is not None else {}
        context = tokens.get("context") if isinstance(tokens.get("context"), dict) else {}
        prompt = tokens.get("prompt") if isinstance(tokens.get("prompt"), dict) else {}
        events = []
        spill_paths: list[str] = list(prompt.get("history_spill_paths") or [])
        for event in conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'context.truncated' ORDER BY seq",
            (row["run_id"],),
        ).fetchall():
            data = db.loads(event["payload"], {}) or {}
            data = data.get("data", data) if isinstance(data, dict) else {}
            event_spills = [str(path) for path in (data.get("spill_paths") or []) if path]
            for evicted in data.get("evicted") or []:
                path = (evicted or {}).get("spill_path")
                if path:
                    event_spills.append(str(path))
            spill_paths.extend(event_spills)
            events.append(
                {
                    "tool": data.get("tool"),
                    "verb": data.get("verb"),
                    "verb_limit": int(data.get("verb_limit", 0) or 0),
                    "bytes": int(data.get("bytes", 0) or 0),
                    "kept_bytes": int(data.get("kept_this_call", data.get("kept_bytes", 0)) or 0),
                    "omitted_bytes": int(data.get("omitted_bytes", 0) or 0),
                    "evicted_bytes": int(data.get("evicted_bytes", 0) or 0),
                    "deduped": bool(data.get("deduped")),
                    "normalized_bytes": int(data.get("normalized_bytes", 0) or 0),
                    "spill_digest_bytes": int(
                        data.get("spill_digest_bytes", 0) or 0
                    ),
                    "path": data.get("path"),
                    "path_omitted_bytes": int(data.get("path_omitted_bytes", 0) or 0),
                    "delta_repeat": bool(data.get("delta_repeat")),
                    "delta_saved_bytes": int(data.get("delta_saved_bytes", 0) or 0),
                    "spill_paths": event_spills,
                }
            )
        spill_paths = list(dict.fromkeys(spill_paths))
        reclaimed_paths = {
            str(path)
            for path in (context.get("spills_reclaimed_paths") or [])
            if path
        }
        # SI-144: a spill the supervisor deliberately deleted at run end is
        # reclaimed, not unresolved; unresolved keeps meaning a named spill
        # file that is missing without a reclaim record.
        unresolved = sum(
            1
            for path in spill_paths
            if not Path(path).is_file() and path not in reclaimed_paths
        )
        run_by_tool = normalise_tool_output(context.get("by_tool"))
        run_by_verb = normalise_tool_output(context.get("by_verb"))
        merge_tool_output(global_by_tool, context.get("by_tool"))
        merge_tool_output(global_by_verb, context.get("by_verb"))
        saved_by_class = prompt.get("history_saved_bytes_by_class")
        if not isinstance(saved_by_class, dict):
            saved_by_class = {}
        run_history_saved = {
            str(name): max(0, int(value or 0))
            for name, value in saved_by_class.items()
            if int(value or 0)
        }
        item = {
            "run_id": row["run_id"],
            "agent": (run["agent"] if run is not None else None),
            "status": (run["status"] if run is not None else None),
            "started_at": (run["started_at"] if run is not None else None),
            "truncations": int(context.get("truncations", 0) or 0),
            "duplicates": int(context.get("duplicates", 0) or 0),
            "omitted_bytes": int(context.get("omitted_bytes", 0) or 0),
            "seen_bytes": int(context.get("seen_bytes", 0) or 0),
            "deduped_bytes": int(context.get("deduped_bytes", 0) or 0),
            "delta_repeats": int(context.get("delta_repeats", 0) or 0),
            "delta_saved_bytes": int(context.get("delta_saved_bytes", 0) or 0),
            "evicted_bytes": int(context.get("evicted_bytes", 0) or 0)
            + int(prompt.get("history_evicted_bytes", 0) or 0),
            "evicted_calls": int(context.get("evicted_calls", 0) or 0)
            + int(prompt.get("history_evicted", 0) or 0),
            "normalized_bytes": int(context.get("normalized_bytes", 0) or 0),
            "turn_omitted_bytes": int(context.get("turn_omitted_bytes", 0) or 0),
            "path_omitted_bytes": int(
                context.get("path_omitted_bytes", 0) or 0
            ),
            "spill_paths": len(spill_paths),
            "unresolved_spills": unresolved,
            "spills_reclaimed_bytes": int(
                context.get("spills_reclaimed_bytes", 0) or 0
            ),
            "spill_digest_bytes": int(
                context.get("spill_digest_bytes", 0) or 0
            ),
            "history_saved_bytes": {
                "total": sum(run_history_saved.values()),
                "by_class": run_history_saved,
            },
            "by_tool": finish_tool_output(run_by_tool),
            "by_verb": finish_tool_output(run_by_verb),
            "events": events,
        }
        for key in totals:
            if isinstance(totals[key], dict):
                for cls_name, value in item[key]["by_class"].items():
                    totals[key]["by_class"][cls_name] = (
                        totals[key]["by_class"].get(cls_name, 0) + value
                    )
                    totals[key]["total"] += value
            else:
                totals[key] += item[key]
        runs.append(item)
    by_tool_rows = [
        {"tool": name, **bucket}
        for name, bucket in finish_tool_output(global_by_tool).items()
    ]
    by_tool_rows.sort(key=lambda item: (-item["bytes"], item["tool"]))
    by_verb_rows = [
        {"verb": name, **bucket}
        for name, bucket in finish_tool_output(global_by_verb).items()
    ]
    by_verb_rows.sort(key=lambda item: (-item["bytes"], item["verb"]))
    return {
        "last": last,
        "runs": runs,
        "totals": totals,
        "by_tool": by_tool_rows[:10],
        "by_verb": by_verb_rows[:10],
        "by_tool_requested": bool(by_tool),
    }


def render_context_report(data: dict) -> str:
    lines = [
        f"context report: last {data['last']} run(s) with capped tool output"
        f" (truncations={data['totals']['truncations']},"
        f" duplicates={data['totals']['duplicates']},"
        f" omitted={data['totals']['omitted_bytes']}/{data['totals']['seen_bytes']} bytes,"
        f" deduped_bytes={data['totals']['deduped_bytes']},"
        f" delta_repeats={data['totals']['delta_repeats']},"
        f" delta_saved_bytes={data['totals']['delta_saved_bytes']},"
        f" evicted={data['totals']['evicted_bytes']} bytes"
        f" in {data['totals']['evicted_calls']} result(s),"
        f" normalized_bytes={data['totals']['normalized_bytes']},"
        f" turn_omitted_bytes={data['totals']['turn_omitted_bytes']},"
        f" path_omitted_bytes={data['totals']['path_omitted_bytes']},"
        f" spills={data['totals']['spill_paths']}"
        f" unresolved={data['totals']['unresolved_spills']}"
        f" spills_reclaimed_bytes={data['totals']['spills_reclaimed_bytes']}"
        f" spill_digest_bytes={data['totals']['spill_digest_bytes']})"
    ]
    if not data["runs"]:
        lines.append("  (none)")
    for run in data["runs"]:
        lines.append(
            f"{run['run_id']}  {run['agent']}  {run['status']}  {run['started_at']}"
            f"  truncations={run['truncations']} duplicates={run['duplicates']}"
            f" deduped_bytes={run['deduped_bytes']}"
            f" delta_repeats={run['delta_repeats']}"
            f" delta_saved_bytes={run['delta_saved_bytes']}"
            f" omitted={run['omitted_bytes']}/{run['seen_bytes']}"
            f" evicted_bytes={run['evicted_bytes']}"
            f" normalized_bytes={run['normalized_bytes']}"
            f" turn_omitted_bytes={run['turn_omitted_bytes']}"
            f" path_omitted_bytes={run['path_omitted_bytes']}"
            f" spills={run['spill_paths']} unresolved={run['unresolved_spills']}"
            f" spills_reclaimed_bytes={run['spills_reclaimed_bytes']}"
            f" spill_digest_bytes={run['spill_digest_bytes']}"
        )
        for event in run["events"]:
            if event.get("delta_repeat"):
                kind = "delta"
            elif event["deduped"]:
                kind = "duplicate"
            else:
                kind = "kept"
            evicted = (
                f" ({event['evicted_bytes']} evicted)" if event["evicted_bytes"] else ""
            )
            verb = event.get("verb") or event.get("tool") or "tool"
            delta_note = (
                f" delta_saved={event['delta_saved_bytes']}"
                if event.get("delta_repeat")
                else ""
            )
            normalized_note = (
                f" normalized={event['normalized_bytes']}"
                if event.get("normalized_bytes")
                else ""
            )
            path_note = (
                f" path_omitted={event['path_omitted_bytes']}"
                if event.get("path_omitted_bytes")
                else ""
            )
            lines.append(
                f"  {verb}: {kind} {event['kept_bytes']}/{event['bytes']} bytes"
                f" ({event['omitted_bytes']} omitted){evicted}"
                f"{normalized_note}{delta_note}{path_note}"
                f" limit={event.get('verb_limit', 0)}"
            )
    history_saved = data["totals"].get("history_saved_bytes") or {}
    if history_saved.get("by_class") or history_saved.get("total"):
        parts = ", ".join(
            f"{name}={value}"
            for name, value in sorted(history_saved["by_class"].items())
        )
        lines.append(
            f"  history_saved_bytes.by_class: total={history_saved.get('total', 0)}"
            + (f" ({parts})" if parts else "")
        )
    if data.get("by_tool_requested"):
        lines.append(f"  by_tool (top {len(data.get('by_tool') or [])} by bytes):")
        for item in data.get("by_tool") or []:
            lines.append(
                f"    {item['tool']}: calls={item['calls']} bytes={item['bytes']}"
                f" truncations={item['truncations']}"
                f" deduped_bytes={item['deduped_bytes']}"
                f" json_share={item['json_share']}"
            )
        if not data.get("by_tool"):
            lines.append("    (none)")
        lines.append(f"  by_verb (top {len(data.get('by_verb') or [])} by bytes):")
        for item in data.get("by_verb") or []:
            lines.append(
                f"    {item['verb']}: calls={item['calls']} bytes={item['bytes']}"
                f" truncations={item['truncations']}"
                f" deduped_bytes={item['deduped_bytes']}"
                f" json_share={item['json_share']}"
            )
        if not data.get("by_verb"):
            lines.append("    (none)")
    return "\n".join(lines)


# --- test-blocking acceptance metrics (2026-11-28 review) -------------------
#
# Read-only: every number is derived from rows the supervisor already writes.
# Sources and caveats are returned in the report itself so a reader can judge
# the baseline without reading this file.

TEST_COMMAND_RE = re.compile(
    r"(?:python3?\s+-m\s+(?:unittest|pytest)\b)"
    r"|(?:\bunittest\s+(?:discover|system\.tests))"
    r"|(?:\./agentsctl\s+pr\s+tests\b)"
    r"|(?:\bnpm\s+(?:run\s+)?test\b)"
    r"|(?:\bpytest\b(?=\s|$))"
)
FULL_SUITE_RE = re.compile(r"discover\s+-s\s+system/tests")
SCOPED_UNITTEST_RE = re.compile(r"(?:python3?\s+-m\s+)?unittest\s+system\.tests\.[\w.]+")
ENDED_STATES = {"done", "cancelled", "dead", "failed", "user_review", "user_answer"}


def test_command_kind(command: str | None) -> str | None:
    """Classify a shell command or PR test plan: full suite, scoped, or not a test.

    ``pr tests`` itself emits a scoped ``unittest system.tests.test_core.X``
    command, and CI keeps a full ``discover -s system/tests`` run, so both may
    appear in one body. A full-suite mention alone is "full"; any scoped
    selector wins when both are present because that is what the worker ran.
    """
    text = str(command or "")
    if not TEST_COMMAND_RE.search(text):
        return None
    if SCOPED_UNITTEST_RE.search(text) or re.search(r"\bpr\s+tests\b", text):
        return "scoped"
    if FULL_SUITE_RE.search(text):
        return "full"
    return "other"


def test_block_time(conn) -> dict:
    """Wall-clock each run/turn spent inside test commands, from tool events.

    Pairs ``tool.execution_start`` with ``tool.execution_complete`` on
    (run_id, toolCallId). Only bash calls whose command matches a test runner
    count. A start without a complete (run killed mid-command) is reported as
    unmatched rather than silently dropped.
    """
    events = conn.execute(
        "SELECT run_id, ts, type, payload FROM events"
        " WHERE type IN ('tool.execution_start', 'tool.execution_complete') ORDER BY run_id, seq"
    ).fetchall()
    runs: dict[str, dict] = {}
    pending: dict[tuple, dict] = {}
    unmatched = 0
    for row in events:
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data", payload) if isinstance(payload, dict) else {}
        call_id = data.get("toolCallId")
        if not call_id:
            continue
        key = (row["run_id"], call_id)
        if row["type"] == "tool.execution_start":
            arguments = data.get("arguments") or {}
            command = arguments.get("command") if isinstance(arguments, dict) else None
            pending[key] = {
                "ts": row["ts"],
                "turn": str(data.get("turnId") or ""),
                "kind": test_command_kind(command),
            }
        else:
            start = pending.pop(key, None)
            if start is None or start["kind"] is None:
                continue
            begin, end = _parse_ts(start["ts"]), _parse_ts(row["ts"])
            if begin is None or end is None:
                unmatched += 1
                continue
            seconds = (end - begin).total_seconds()
            if seconds < 0:
                unmatched += 1
                continue
            item = runs.setdefault(
                row["run_id"], {"run_id": row["run_id"], "turns": {}, "calls": 0, "seconds": 0.0}
            )
            turn = item["turns"].setdefault(
                start["turn"], {"turn": start["turn"], "calls": 0, "seconds": 0.0, "kinds": {}}
            )
            turn["calls"] += 1
            turn["seconds"] += seconds
            turn["kinds"][start["kind"]] = turn["kinds"].get(start["kind"], 0) + 1
            item["calls"] += 1
            item["seconds"] += seconds
    unmatched += len([1 for value in pending.values() if value["kind"] is not None])

    meta: dict[str, dict] = {}
    if runs:
        for row in conn.execute(
            "SELECT id, agent, project, message_id, started_at, ended_at, status FROM runs"
        ).fetchall():
            if row["id"] in runs:
                meta[row["id"]] = dict(row)
    out = []
    for run_id, item in runs.items():
        info = meta.get(run_id, {})
        turns = []
        for turn in item["turns"].values():
            turns.append(
                {
                    "turn": turn["turn"],
                    "seconds": round(turn["seconds"], 3),
                    "calls": turn["calls"],
                    "kinds": turn["kinds"],
                }
            )
        turns.sort(key=lambda turn: turn["turn"])
        out.append(
            {
                "run_id": run_id,
                "agent": info.get("agent"),
                "project": info.get("project"),
                "message_id": info.get("message_id"),
                "started_at": info.get("started_at"),
                "status": info.get("status"),
                "seconds": round(item["seconds"], 3),
                "calls": item["calls"],
                "turns": turns,
            }
        )
    out.sort(key=lambda run: run["started_at"] or "")
    all_turns = [turn["seconds"] for run in out for turn in run["turns"]]
    return {
        "runs": out,
        "runs_with_tests": len(out),
        "total_seconds": round(sum(run["seconds"] for run in out), 3),
        "turn_seconds": {
            "count": len(all_turns),
            "median": _percentile(all_turns, 0.5),
            "p90": _percentile(all_turns, 0.9),
            "max": _percentile(all_turns, 1.0),
            "over_120s": sum(1 for value in all_turns if value > 120),
        },
        "unmatched": unmatched,
    }


def queue_depth(conn, *, since: str, until: str, recipient: str = "pm") -> dict:
    """Inbox depth over the window, reconstructed from message timestamps.

    There is no historical queue-depth table, so depth at time t is
    "created at/before t and not yet completed at t". Running messages count as
    queued load; ``requires_answer`` states (needs_input) stay open. One sample
    per minute, so median/max are over minutes, not over events.
    """
    from datetime import datetime, timedelta, timezone

    begin, end = _parse_ts(since), _parse_ts(until)
    if begin is None or end is None or end <= begin:
        return {"recipient": recipient, "samples": 0, "days": [], "error": "invalid window"}
    rows = conn.execute(
        "SELECT created_at, completed_at, updated_at, state FROM messages WHERE recipient = ?", (recipient,)
    ).fetchall()
    starts: list[object] = []
    ends: list[object] = []
    for row in rows:
        created = _parse_ts(row["created_at"])
        if created is None:
            continue
        closed = _parse_ts(row["completed_at"])
        if closed is None and row["state"] in ENDED_STATES:
            closed = _parse_ts(row["updated_at"])
        starts.append(created)
        if closed is not None:
            ends.append(closed)
    starts.sort()
    ends.sort()
    import bisect

    by_day: dict[str, list[int]] = {}
    cursor = begin
    step = timedelta(minutes=1)
    while cursor < end:
        point = cursor.isoformat().replace("+00:00", "Z")
        depth = bisect.bisect_right(starts, cursor) - bisect.bisect_right(ends, cursor)
        by_day.setdefault(point[:10], []).append(depth)
        cursor += step
    days = []
    for day, values in sorted(by_day.items()):
        ordered = sorted(values)
        days.append(
            {
                "day": day,
                "max": max(ordered),
                "median": ordered[len(ordered) // 2],
                "mean": round(sum(ordered) / len(ordered), 2),
                "samples": len(ordered),
            }
        )
    current = bisect.bisect_right(starts, end) - bisect.bisect_right(ends, end)
    return {"recipient": recipient, "samples": sum(day["samples"] for day in days), "days": days, "at_until": current}


def _gh_pr_rows(repo: str, args: list[str]):
    import subprocess

    try:
        completed = subprocess.run(
            ["gh", "pr", "list", "-R", repo, *args], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        return None, (completed.stderr or "").strip()[:300] or f"gh exited {completed.returncode}"
    try:
        rows = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        return None, f"invalid gh JSON: {exc}"
    return (rows if isinstance(rows, list) else []), None


def pr_delivery(projects: list[dict], *, since: str, until: str) -> dict:
    """PR test-plan adoption and merge throughput per configured project.

    Neutral on whether scoped testing is good: it only counts bodies that carry
    a scoped selector versus the full suite, plus merges per day and the
    open->merge time. Needs ``gh`` and a readable token; each project records
    its own error and the rest still report.
    """
    since_date, until_date = since[:10], until[:10]
    items = []
    for project in projects:
        slug, repo = project.get("slug"), project.get("repo")
        if not repo:
            items.append({"project": slug, "repo": None, "error": "no repo configured"})
            continue
        created, created_error = _gh_pr_rows(
            repo,
            [
                "--state",
                "all",
                "--search",
                f"created:>={since_date}",
                "--limit",
                "200",
                "--json",
                "number,title,url,body,createdAt,mergedAt",
            ],
        )
        merged, merged_error = _gh_pr_rows(
            repo,
            [
                "--state",
                "merged",
                "--search",
                f"merged:>={since_date}",
                "--limit",
                "200",
                "--json",
                "number,title,url,createdAt,mergedAt",
            ],
        )
        item = {"project": slug, "repo": repo, "created_prs": 0, "scoped": 0, "full": 0,
                "merged_prs": 0, "merged_by_day": {}, "open_to_merge_hours": []}
        if created_error or merged_error:
            item["error"] = created_error or merged_error
        for pr in created or []:
            item["created_prs"] += 1
            kind = test_command_kind(pr.get("body"))
            if kind == "scoped":
                item["scoped"] += 1
            elif kind == "full":
                item["full"] += 1
            if pr.get("mergedAt") and pr["mergedAt"][:10] >= since_date and pr["mergedAt"][:10] < until_date:
                pass
        for pr in merged or []:
            merged_day = str(pr.get("mergedAt") or "")[:10]
            if not merged_day or merged_day < since_date or merged_day >= until_date:
                continue
            item["merged_prs"] += 1
            item["merged_by_day"][merged_day] = item["merged_by_day"].get(merged_day, 0) + 1
            start, done = _parse_ts(pr.get("createdAt")), _parse_ts(pr.get("mergedAt"))
            if start and done:
                item["open_to_merge_hours"].append(round((done - start).total_seconds() / 3600.0, 2))
        with_command = item["scoped"] + item["full"]
        item["scoped_share"] = round(item["scoped"] / with_command, 3) if with_command else None
        item["open_to_merge_median_hours"] = _percentile(item["open_to_merge_hours"], 0.5)
        item["open_to_merge_max_hours"] = _percentile(item["open_to_merge_hours"], 1.0)
        items.append(item)
    return {"projects": items}


def tests_report(conn, *, since: str, until: str, projects: list[dict] | None = None,
                 use_gh: bool = True) -> dict:
    """The single read-only acceptance report for the 2026-11-28 review."""
    blocked = test_block_time(conn)
    by_day: dict[str, list[float]] = {}
    for run in blocked["runs"]:
        day = str(run["started_at"] or "")[:10]
        for turn in run["turns"]:
            by_day.setdefault(day, []).append(turn["seconds"])
    daily = []
    for day, values in sorted(by_day.items()):
        if day < since[:10] or day >= until[:10]:
            continue
        daily.append(
            {
                "day": day,
                "turns": len(values),
                "total_seconds": round(sum(values), 3),
                "median_seconds": _percentile(values, 0.5),
                "max_seconds": _percentile(values, 1.0),
                "over_120s": sum(1 for value in values if value > 120),
            }
        )
    caveats = [
        "Test time is tool wall-clock, not CPU: it includes command startup and any "
        "sandbox overhead, and a run killed mid-command has no duration (counted as unmatched).",
        "Sandbox runs and host runs look identical here; the run's agent/project is the "
        "only proxy. Treat cross-lane comparisons as indicative.",
        "Queue depth is reconstructed from message created_at/completed_at, sampled once "
        "per minute; it cannot show sub-minute spikes and has no historical table to verify against.",
    ]
    prs = None
    if use_gh:
        prs = pr_delivery(projects or [], since=since, until=until)
        errored = [item for item in prs["projects"] if item.get("error")]
        if errored:
            caveats.append(
                "PR metrics unreadable for: "
                + ", ".join(str(item["project"]) for item in errored)
                + " (gh or token unavailable); those rows are not evidence of zero activity."
            )
    else:
        caveats.append("PR metrics skipped (--no-gh).")
    return {
        "window": {"since": since, "until": until, "until_is_exclusive": True},
        "data_sources": {
            "test_block_time": "runtime DB events: tool.execution_start/complete, paired on toolCallId",
            "queue_depth": "runtime DB messages.created_at/completed_at/updated_at",
            "prs": "gh pr list per project repo (read-only API calls)",
        },
        "test_block_time": blocked,
        "daily": daily,
        "queue": queue_depth(conn, since=since, until=until),
        "prs": prs,
        "caveats": caveats,
    }


def render_tests_report(data: dict) -> str:
    window = data["window"]
    lines = [f"test acceptance metrics {window['since']}..{window['until']} (until exclusive)"]
    block = data["test_block_time"]
    turns = block["turn_seconds"]
    lines.append(
        f"test-blocked turns: {turns['count']} in {block['runs_with_tests']} run(s);"
        f" median={turns['median']}s p90={turns['p90']}s max={turns['max']}s"
        f" over120s={turns['over_120s']} unmatched={block['unmatched']}"
    )
    for day in data["daily"]:
        lines.append(
            f"  {day['day']}  turns={day['turns']} median={day['median_seconds']}s"
            f" max={day['max_seconds']}s total={day['total_seconds']}s over120s={day['over_120s']}"
        )
    queue = data["queue"]
    lines.append(f"{queue['recipient']} queue depth (per minute): at_until={queue['at_until']}")
    for day in queue["days"]:
        lines.append(f"  {day['day']}  max={day['max']} median={day['median']} mean={day['mean']}")
    if data.get("prs"):
        lines.append("PRs:")
        for item in data["prs"]["projects"]:
            if item.get("error"):
                lines.append(f"  {item['project']}: unreadable ({item['error']})")
                continue
            share = item["scoped_share"]
            lines.append(
                f"  {item['project']}: created={item['created_prs']}"
                f" scoped={item['scoped']} full={item['full']}"
                f" scoped_share={'n/a' if share is None else f'{share:.0%}'}"
                f" merged={item['merged_prs']} by_day={item['merged_by_day']}"
                f" open_to_merge_median={item['open_to_merge_median_hours']}h"
            )
    lines.append("caveats:")
    for caveat in data["caveats"]:
        lines.append(f"  - {caveat}")
    return "\n".join(lines)


# SI-113: a provider thinking-block 400 fails the attempt; the supervisor then
# grants the *message* one fresh-session retry, so the failed-run count is a
# per-attempt measure that recovery does not reduce. One unit is one failed run,
# matched on ``runs.error`` or a ``session.error`` payload, so a run that merely
# echoed the provider text in tool output cannot inflate the count.
THINKING_400_DEFAULT_DAYS = 7
THINKING_400_EVENT_TYPE = "session.error"
THINKING_400_RECOVERY_ACTION = "run.thinking_recovery"
THINKING_400_EXHAUSTED_ACTION = "run.thinking_recovery_exhausted"


def thinking_400_report(
    conn, *, days: int = THINKING_400_DEFAULT_DAYS, now: datetime | None = None
) -> dict:
    """Count failed runs the provider rejected for missing thinking blocks.

    The window is exactly ``days * 24h`` back from ``now``, not calendar days: a
    day-aligned 7d window spans 8 UTC days and reads ~20% high (the pre-SI-113
    baseline 84/133 was measured that way; the same rows at 7x24h are 55/111).

    ``messages`` and ``attempts_per_message`` are the SI-113 view: recovery
    requeues the message, so the failing run still counts and only a per-message
    cap shows up here (one recovery, then one exhausted row).
    """
    from .runner import is_thinking_400

    days = max(1, min(int(days), 365))
    until = now or db.utcnow()
    since = until - timedelta(days=days)
    since_iso, until_iso = db.iso(since), db.iso(until)
    error_expr = "error" if "error" in _table_columns(conn, "runs") else "NULL"
    rows = conn.execute(
        f"SELECT id, message_id, agent, {error_expr} AS error FROM runs"
        " WHERE status = 'failed' AND started_at >= ? AND started_at < ?",
        (since_iso, until_iso),
    ).fetchall()
    hit_ids = {row["id"] for row in rows if is_thinking_400(row["error"])}
    if _table_exists(conn, "events"):
        for event in conn.execute(
            "SELECT e.run_id, e.payload FROM events e JOIN runs r ON r.id = e.run_id"
            " WHERE r.status = 'failed' AND r.started_at >= ? AND r.started_at < ?"
            " AND e.type = ? AND e.payload IS NOT NULL",
            (since_iso, until_iso, THINKING_400_EVENT_TYPE),
        ):
            if event["run_id"] not in hit_ids and is_thinking_400(event["payload"]):
                hit_ids.add(event["run_id"])
    by_agent: dict[str, int] = {}
    per_message: dict[str, int] = {}
    for row in rows:
        if row["id"] in hit_ids:
            by_agent[row["agent"]] = by_agent.get(row["agent"], 0) + 1
            per_message[row["message_id"]] = per_message.get(row["message_id"], 0) + 1
    attempts = {
        str(n): sum(1 for v in per_message.values() if v == n)
        for n in sorted(set(per_message.values()))
    }
    recovery = {"granted": 0, "exhausted": 0}
    if _table_exists(conn, "audit"):
        counts = {
            row["action"]: int(row["n"])
            for row in conn.execute(
                "SELECT action, COUNT(*) AS n FROM audit WHERE ts >= ? AND ts < ?"
                " AND action IN (?, ?) GROUP BY action",
                (
                    since_iso,
                    until_iso,
                    THINKING_400_RECOVERY_ACTION,
                    THINKING_400_EXHAUSTED_ACTION,
                ),
            )
        }
        recovery = {
            "granted": counts.get(THINKING_400_RECOVERY_ACTION, 0),
            "exhausted": counts.get(THINKING_400_EXHAUSTED_ACTION, 0),
        }
    total, hits = len(rows), len(hit_ids)
    return {
        "window": {"days": days, "since": since_iso, "until": until_iso, "until_is_exclusive": True},
        "failed_runs": total,
        "thinking_400_failed_runs": hits,
        "thinking_400_share": round(hits / total, 3) if total else None,
        "by_agent": dict(sorted(by_agent.items(), key=lambda item: (-item[1], item[0]))),
        "messages": len(per_message),
        "attempts_per_message": attempts,
        "recovery": recovery,
        "definition": (
            "runs.status='failed' AND started_at in window AND (runs.error or a "
            "session.error event payload carries the provider thinking-block text)"
        ),
        "sources": {
            "failed_runs": "runtime DB runs.status/started_at",
            "thinking_400": "runtime DB runs.error plus events(type='session.error')",
            "recovery": "runtime DB audit run.thinking_recovery / _exhausted (SI-113)",
        },
        "caveats": [
            "One unit is one failed attempt: SI-113 requeues the message, so a recovered "
            "message still contributes its failing run. Read `messages` and "
            "`attempts_per_message` with the audit rows, not the failed-run count alone.",
            "runs.error is a truncated stdout mirror, so the provider text usually lives "
            "only in the session.error event.",
            "The window is now-N*24h, not N calendar days: a day-aligned 7d window covers "
            "8 UTC days and reads about 20% high.",
        ],
    }


def render_thinking_400(data: dict) -> str:
    window = data["window"]
    share = data["thinking_400_share"]
    by_agent = ", ".join(f"{agent} {n}" for agent, n in data["by_agent"].items())
    return "\n".join(
        [
            f"thinking-block 400, last {window['days']}d: {window['since']}..{window['until']}"
            " (until exclusive)",
            f"  failed runs {data['failed_runs']} | with 400"
            f" {data['thinking_400_failed_runs']}"
            f" ({'n/a' if share is None else f'{share:.0%}'})",
            f"  by agent: {by_agent or 'none'}",
            f"  messages: {data['messages']} | attempts per message:"
            f" {', '.join(f'{k}x{v}' for k, v in data['attempts_per_message'].items()) or 'none'}",
            f"  recovery: granted={data['recovery']['granted']}"
            f" exhausted={data['recovery']['exhausted']} (audit run.thinking_recovery*)",
        ]
    )


VERIFY_ACTION = "run.verify"
VERIFY_DEFAULT_DAYS = 7


def verify_failure_report(
    conn, *, days: int = VERIFY_DEFAULT_DAYS, now: datetime | None = None
) -> dict:
    """List runs whose latest recorded verify failed without a feedback retry.

    SI-187 gives a non-zero ``result.verify`` one feedback turn, then reruns it
    and records ``attempts: 2`` plus ``first_exit_code`` in both result.json and
    the second ``run.verify`` audit row. A run whose latest audit row still has
    ``exit_code != 0`` and ``attempts == 1`` therefore never reached the
    feedback path. Read-only: this queries the audit table only.
    """
    days = max(1, min(int(days), 365))
    until = now or db.utcnow()
    since = until - timedelta(days=days)
    since_iso, until_iso = db.iso(since), db.iso(until)
    latest: dict[str, dict] = {}
    if _table_exists(conn, "audit"):
        rows = conn.execute(
            "SELECT id, ts, actor, target, detail_json FROM audit"
            " WHERE action = ? AND ts >= ? AND ts < ? ORDER BY id",
            (VERIFY_ACTION, since_iso, until_iso),
        ).fetchall()
        for row in rows:
            detail = db.loads(row["detail_json"], {}) or {}
            if not isinstance(detail, dict):
                continue
            run_id = str(row["target"] or "")
            if not run_id:
                continue
            try:
                attempts = int(detail.get("attempts", 1) or 1)
            except (TypeError, ValueError):
                attempts = 1
            latest[run_id] = {
                "run_id": run_id,
                "ts": row["ts"],
                "agent": row["actor"],
                "command": detail.get("command"),
                "exit_code": detail.get("exit_code"),
                "attempts": attempts,
                "first_exit_code": detail.get("first_exit_code"),
            }
    failed = [
        row for row in latest.values() if row["exit_code"] not in (0, None)
    ]
    by_attempts: dict[str, int] = {}
    for row in failed:
        key = str(row["attempts"])
        by_attempts[key] = by_attempts.get(key, 0) + 1
    once = sorted(
        (row for row in failed if row["attempts"] == 1),
        key=lambda row: (str(row["ts"] or ""), row["run_id"]),
    )
    return {
        "window": {
            "days": days,
            "since": since_iso,
            "until": until_iso,
            "until_is_exclusive": True,
        },
        "recorded_runs": len(latest),
        "failed_runs": len(failed),
        "attempts_1_runs": len(once),
        "by_attempts": dict(sorted(by_attempts.items(), key=lambda item: int(item[0]))),
        "run_ids": [row["run_id"] for row in once],
        "rows": once,
        "definition": (
            "latest audit run.verify row per run in the window has exit_code != 0 "
            "and attempts == 1"
        ),
        "sources": {"verify": "runtime DB audit action='run.verify' (SI-127/SI-187)"},
    }


def render_verify_failures(data: dict) -> str:
    window = data["window"]
    attempts = ", ".join(f"{k}x{v}" for k, v in data["by_attempts"].items())
    lines = [
        f"verify failures, last {window['days']}d: {window['since']}..{window['until']}"
        " (until exclusive)",
        f"  failed runs {data['failed_runs']} | attempts=1"
        f" {data['attempts_1_runs']} | by attempts: {attempts or 'none'}",
    ]
    if not data["rows"]:
        lines.append("  run ids (attempts=1): none")
    else:
        lines.append("  run ids (attempts=1):")
        for row in data["rows"]:
            lines.append(
                f"  {row['run_id']}  {row['agent']}  exit {row['exit_code']}"
                f"  {row['ts']}  {row['command'] or ''}".rstrip()
            )
    return "\n".join(lines)


SHADOW_DEFAULT_SINCE = shadow.DEFAULT_SINCE
SHADOW_MIN_DAYS = 14
SHADOW_MIN_SESSIONS = 200
SHADOW_MAX_MISS_RATE = 0.01


def _shadow_ids(value) -> list[str]:
    ids: list[str] = []
    for raw in value or []:
        if isinstance(raw, str) and raw.strip():
            ids.append(raw.strip())
        elif isinstance(raw, dict):
            ids.append(shadow.key_id(raw.get("scope"), raw.get("key")))
    return ids


def _shadow_hashes(value) -> list[str]:
    return [
        str(raw).strip()
        for raw in (value or [])
        if isinstance(raw, str) and raw.strip()
    ]


def _shadow_updates(conn, stage: str) -> list[tuple[datetime, str, str, str, str]]:
    if conn is None or not _table_exists(conn, "memories"):
        return []
    columns = _table_columns(conn, "memories")
    if "updated_at" not in columns or "key" not in columns:
        return []
    names = ["scope", "key", "updated_at"]
    if "agent" in columns:
        names.append("agent")
    updates: list[tuple[datetime, str, str, str, str]] = []
    try:
        rows = conn.execute(f"SELECT {', '.join(names)} FROM memories").fetchall()
    except sqlite3.Error:
        return []
    for row in rows:
        moment = _parse_ts(row["updated_at"])
        if moment is None:
            continue
        scope = str(row["scope"] or "shared")
        key = str(row["key"] or "")
        agent = str(row["agent"] or "") if "agent" in columns else ""
        updates.append(
            (moment, agent, scope, key, shadow.key_hash(stage, scope, key))
        )
    return updates


def _shadow_trace_ids(value) -> list[str]:
    ids: list[str] = []
    for raw in value or []:
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
            ids.append(text if ":" in text else shadow.key_id("shared", text))
        elif isinstance(raw, dict):
            if str(raw.get("kind") or "") == "framing":
                continue
            key = raw.get("key")
            if key in (None, ""):
                continue
            ids.append(shadow.key_id(raw.get("scope"), key))
    return ids


def _shadow_recall_entries(
    home: Path,
    conn,
    stage: str,
    start: datetime,
    until: datetime,
) -> list[tuple[datetime, str, str, str, str]]:
    """Later recall/re-teach from memory_search and next-session traces.

    Returns ``(moment, agent, scope, key, source)`` entries; keys only, never
    values or message text. Sources are the keys-only ``memory_search`` log
    and ``prompt.assembled`` trace lines (SI-145 ``memory_keys``) written by
    later sessions.
    """
    entries: list[tuple[datetime, str, str, str, str]] = []
    for rec in shadow.read_memory_search(home):
        moment = _parse_ts(rec.get("ts"))
        if moment is None or moment < start or moment > until:
            continue
        agent = str(rec.get("agent") or "")
        for uid in _shadow_ids(rec.get("keys")):
            scope, key = shadow.split_id(uid)
            entries.append((moment, agent, scope, key, "memory_search"))
    runtime_dir = Path(home) / "runtime"
    runs_dir = runtime_dir / "runs"
    agent_by_run: dict[str, str] = {}
    if conn is not None:
        try:
            if _table_exists(conn, "runs"):
                columns = _table_columns(conn, "runs")
                if "id" in columns and "agent" in columns:
                    for row in conn.execute(
                        "SELECT id, agent FROM runs"
                    ).fetchall():
                        agent_by_run[str(row["id"] or "")] = str(
                            row["agent"] or ""
                        )
        except sqlite3.Error:
            agent_by_run = {}
    cutoff = start.timestamp()
    try:
        paths = sorted(runs_dir.glob("*/events.jsonl"))
    except OSError:
        paths = []
    for path in paths:
        try:
            if path.stat().st_mtime < cutoff:
                continue
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for raw in handle:
                if (
                    "prompt.assembled" not in raw
                    and "memory.search" not in raw
                    and "memory_search" not in raw
                ):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                step = str(event.get("step") or event.get("type") or "")
                moment = _parse_ts(event.get("ts"))
                if moment is None or moment < start or moment > until:
                    continue
                run_id = str(event.get("run_id") or "")
                agent = str(
                    event.get("agent") or agent_by_run.get(run_id, "")
                )
                if step == "prompt.assembled":
                    ids = _shadow_trace_ids(event.get("memory_keys"))
                elif step in ("memory.search", "memory_search"):
                    ids = _shadow_ids(event.get("keys"))
                else:
                    continue
                for uid in ids:
                    scope, key = shadow.split_id(uid)
                    entries.append((moment, agent, scope, key, "trace"))
    return entries


def _shadow_index(
    records: list[dict],
    updates: list[tuple[datetime, str, str, str, str]],
    stage: str,
    recall_entries: list[tuple[datetime, str, str, str, str]] | None = None,
) -> dict[str, list[tuple[datetime, str, str, str]]]:
    index: dict[str, list[tuple[datetime, str, str, str]]] = {}

    def add(uid: str, moment: datetime, agent: str, scope: str, source: str) -> None:
        index.setdefault(uid, []).append((moment, agent, scope, source))
        _, key = shadow.split_id(uid)
        hashed = "hash:" + shadow.key_hash(stage, scope, key)
        index.setdefault(hashed, []).append((moment, agent, scope, source))

    for rec in records:
        moment = rec.get("_ts")
        if moment is None:
            continue
        agent = str(rec.get("agent") or "")
        ids: set[str] = set()
        for field in ("keys", "proposed_keys", "added"):
            ids.update(_shadow_ids(rec.get(field)))
        for uid in ids:
            scope, _ = shadow.split_id(uid)
            add(uid, moment, agent, scope, "record")
    for moment, agent, scope, key, hashed in updates:
        uid = shadow.key_id(scope, key)
        index.setdefault(uid, []).append((moment, agent, scope, "db"))
        index.setdefault("hash:" + hashed, []).append(
            (moment, agent, scope, "db")
        )
    for moment, agent, scope, key, source in recall_entries or []:
        add(shadow.key_id(scope, key), moment, agent, scope, source)
    return index


def _shadow_seen_later(
    index: dict[str, list[tuple[datetime, str, str, str]]],
    uid: str,
    after: datetime,
    agent: str,
) -> bool:
    for moment, seen_agent, seen_scope, seen_source in index.get(uid, []):
        if moment <= after:
            continue
        if seen_agent == agent or not seen_agent:
            return True
        if seen_source == "db" and seen_scope == "shared":
            return True
    return False


def shadow_report(
    home: Path,
    stage: str,
    *,
    since: str = SHADOW_DEFAULT_SINCE,
    now: datetime | None = None,
    conn=None,
) -> dict:
    """SI-247: would-change and later-recall/re-teach report for one stage.

    Reads keys-only shadow lines under ``runtime/usage/shadow/<stage>.jsonl`` and
    scores a later recall/re-teach of a would-drop key as a miss against a hashed
    5% control sample of proposed-kept keys. Text, values and keys stay out of the
    report; the verdict waits for 14 days, 200 session starts, a control sample
    and at least one outcome before it can pass or fail.
    """
    home = Path(home)
    stage = str(stage or "").strip()
    until = now or db.utcnow()
    try:
        days = shadow.parse_since_days(since, until)
    except ValueError:
        days = 14.0
    start = shadow.window_start(until, days)
    records: list[dict] = []
    for raw in shadow.read_records(home, stage):
        moment = _parse_ts(raw.get("ts"))
        if moment is None:
            continue
        item = dict(raw)
        item["_ts"] = moment
        records.append(item)
    records.sort(key=lambda item: item["_ts"])
    window = [item for item in records if start <= item["_ts"] <= until]
    updates = _shadow_updates(conn, stage)
    recalls = _shadow_recall_entries(home, conn, stage, start, until)
    index = _shadow_index(records, updates, stage, recalls)

    sessions: set[str] = set()
    changed_sessions: set[str] = set()
    changed_rows = 0
    would_add = 0
    would_drop = 0
    dropped_keys = 0
    misses = 0
    control_keys = 0
    control_hits = 0
    for position, rec in enumerate(window):
        session = str(rec.get("session") or rec.get("message_id") or "")
        if not session:
            session = f"record:{position}"
        sessions.add(session)
        agent = str(rec.get("agent") or "")
        changed = bool(rec.get("would_change"))
        dropped = _shadow_ids(rec.get("dropped"))
        added = _shadow_ids(rec.get("added"))
        if changed:
            changed_sessions.add(session)
            changed_rows += 1
        try:
            add_count = int(rec.get("would_add"))
        except (TypeError, ValueError):
            add_count = None
        try:
            drop_count = int(rec.get("would_drop"))
        except (TypeError, ValueError):
            drop_count = None
        would_add += len(added) if add_count is None else add_count
        would_drop += len(dropped) if drop_count is None else drop_count
        dropped_keys += len(dropped)
        moment = rec["_ts"]
        for uid in dropped:
            if _shadow_seen_later(index, uid, moment, agent):
                misses += 1
        controls = _shadow_hashes(rec.get("control_sample"))
        control_keys += len(controls)
        for hashed in controls:
            if _shadow_seen_later(index, "hash:" + hashed, moment, agent):
                control_hits += 1

    miss_rate = round(misses / dropped_keys, 4) if dropped_keys else None
    control_rate = round(control_hits / control_keys, 4) if control_keys else None
    outcomes = misses + control_hits
    observed_days = (
        round((until - records[0]["_ts"]).total_seconds() / 86400, 2)
        if records
        else 0.0
    )
    wait_reasons: list[str] = []
    if days < SHADOW_MIN_DAYS:
        wait_reasons.append(
            f"window {days:g}d < {SHADOW_MIN_DAYS}d"
        )
    if observed_days < SHADOW_MIN_DAYS:
        wait_reasons.append(
            f"observed {observed_days:g}d < {SHADOW_MIN_DAYS}d"
        )
    if len(sessions) < SHADOW_MIN_SESSIONS:
        wait_reasons.append(
            f"sessions {len(sessions)} < {SHADOW_MIN_SESSIONS}"
        )
    if control_keys < 1:
        wait_reasons.append("no control sample")
    if dropped_keys < 1:
        wait_reasons.append("no would-drop key")
    if outcomes < 1:
        wait_reasons.append("no later recall/re-teach outcome")
    if wait_reasons:
        verdict = "wait"
        verdict_reason = "; ".join(wait_reasons)
    elif miss_rate <= SHADOW_MAX_MISS_RATE and (
        control_rate is None or miss_rate <= control_rate
    ):
        verdict = "pass"
        verdict_reason = "miss rate <= 1% and no higher than control"
    else:
        verdict = "fail"
        verdict_reason = "miss rate > 1% or higher than control"
    return {
        "stage": stage,
        "window": {
            "since": db.iso(start),
            "until": db.iso(until),
            "days": round(days, 4),
            "until_is_exclusive": True,
        },
        "rows": len(window),
        "sessions": len(sessions),
        "would_change": len(changed_sessions),
        "would_change_rows": changed_rows,
        "would_add": would_add,
        "would_drop": would_drop,
        "dropped_keys": dropped_keys,
        "misses": misses,
        "miss_rate": miss_rate,
        "control_keys": control_keys,
        "control_hits": control_hits,
        "control_rate": control_rate,
        "outcomes": outcomes,
        "observed_days": observed_days,
        "verdict": verdict,
        "verdict_reason": verdict_reason,
        "wait_reasons": wait_reasons,
        "log_path": str(shadow.shadow_log_path(home, stage)),
        "definition": (
            "would-change: proposed selection differs from the delivered one; "
            "miss: a would-drop key later recalled or re-taught in the same "
            "agent's shadow record, memory_search log, next-session trace or "
            "memory DB; control: a hashed 5% sample of proposed-kept keys "
            "scored the same way"
        ),
        "sources": {
            "shadow": f"runtime/usage/shadow/{stage}.jsonl (keys/counts/hashes only)",
            "re-teach": "runtime DB memories.updated_at when a conn is supplied",
            "recall": (
                "runtime/usage/shadow/memory_search.jsonl (keys only) and "
                "next-session runtime/runs/*/events.jsonl prompt.assembled "
                "memory_keys"
            ),
        },
        "caveats": [
            "Only keys, counts and hashed control samples are logged; fact "
            "values, summaries and prompt text never enter the log or report.",
            "A later recall is observed from later shadow records (same agent), "
            "the memory_search keys-only log, next-session prompt trace lines "
            "or memory DB updates; a reader that cannot see those calls waits.",
            "The verdict requires 14 days, 200 session starts, a control "
            "sample and at least one outcome before it can pass or fail.",
        ],
    }


def render_shadow_report(data: dict) -> str:
    window = data["window"]
    miss = data["miss_rate"]
    control = data["control_rate"]
    lines = [
        f"shadow stage {data['stage']}, last {window['days']:g}d: "
        f"{window['since']}..{window['until']} (until exclusive)",
        f"  sessions {data['sessions']} | rows {data['rows']}"
        f" | would-change {data['would_change']} session(s)"
        f" / {data['would_change_rows']} row(s)",
        f"  would-add {data['would_add']} | would-drop {data['would_drop']}"
        f" (dropped keys {data['dropped_keys']})",
        f"  later recall/re-teach {data['misses']} ("
        f"{'n/a' if miss is None else f'{miss:.1%}'})",
        f"  control {data['control_hits']}/{data['control_keys']} ("
        f"{'n/a' if control is None else f'{control:.1%}'})"
        f" | outcomes {data['outcomes']} | observed {data['observed_days']:g}d",
        f"  verdict: {data['verdict']} ({data['verdict_reason']})",
    ]
    return "\n".join(lines)


def render_concise(data: dict) -> str:
    """Compact metrics record: counts, failures, tokens, cost and context only."""
    from . import concise

    runs = data.get("runs", {})
    failures = data.get("failures", {})
    tokens = data.get("tokens", {})
    cost = data.get("cost", {})
    context = data.get("context", {})
    prompt_runs = context.get("prompt_runs") or 0
    prompt_bytes = (context.get("prompt_bytes", 0) // prompt_runs) if prompt_runs else 0
    by_status = " ".join(f"{k}={v}" for k, v in sorted(runs.get("by_status", {}).items()) if v)
    by_class = " ".join(f"{k}={v}" for k, v in failures.get("by_class", {}).items() if v)
    tool_total = failures.get("tool_total", 0)
    failure_line = f"failures: total={failures.get('total', 0)} {by_class}".rstrip()
    if tool_total:
        failure_line += f" tools={tool_total}"
    lines = [
        concise.record(
            window=f"{data.get('window_days')}d",
            queued=data.get("queued", 0),
            running=data.get("running", 0),
            runs=runs.get("total", 0),
        ),
        f"states: {by_status or 'none'}",
        failure_line,
        concise.record(
            tokens_in=tokens.get("input", 0),
            tokens_out=tokens.get("output", 0),
            cache_read=tokens.get("cache_read", 0),
            usd=f"{float(cost.get('est_usd', 0.0)):.4f}",
        ),
        concise.record(context_prompt_bytes_per_run=prompt_bytes, truncated_runs=context.get("truncations", 0)),
        "concise: calls={calls} concise_calls={concise_calls} adoption={adoption:.0%} bytes_saved={bytes_saved}".format(
            calls=(data.get("concise") or {}).get("calls", 0),
            concise_calls=(data.get("concise") or {}).get("concise_calls", 0),
            adoption=float((data.get("concise") or {}).get("adoption", 0.0) or 0.0),
            bytes_saved=(data.get("concise") or {}).get("bytes_saved", 0),
        ),
        concise.hint("./agentsctl metrics --format table"),
    ]
    return "\n".join(lines)
