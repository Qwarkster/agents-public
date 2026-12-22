"""Offline run-length distribution for the SI-060 per-run stop-loss (phase 1).

Reports the distribution of per-run *fresh* input tokens (the non-cached part of
the provider prompt total), wall time and turn count, so a stop-loss threshold
can be chosen from data instead of a guess and re-measured later.

Fresh input is ``inputTokens - cacheReadTokens - cacheWriteTokens`` from
``runs.tokens_json`` (the provider total already includes both cache slices; see
``agentsctl.metrics.token_split``). Nothing is written: the DB is opened
read-only and only ``runtime/runs/*/events.jsonl`` is read for turn counts when
the ``events`` table has no rows for a run.

    python3 system/tools/run_length_stats.py --days 7
    python3 system/tools/run_length_stats.py --days 30 --json

Exit codes: 0 = report, 2 = database missing/unusable.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "system"))

from agentsctl import db  # noqa: E402

DEFAULT_DAYS = 7
# Advisory headroom applied to p95 before rounding. A stop-loss is a safety net:
# it should cut the runaway tail without killing ordinary long runs, so the
# suggestion sits above observed p95, never at it.
ADVISORY_HEADROOM = 2.5
ADVISORY_QUANTUM = 50_000
# Turns are counted from the DB ``events`` table; older runs that predate it
# (or fixtures) fall back to the per-run JSONL step log.
TURN_EVENT_TYPES = ("assistant.turn_start", "model.call_start")
TURN_JSONL_STEPS = ("run.model", "assistant.turn_start")
COUNTED_STATUSES = ("completed", "failed")


def default_db() -> Path:
    """Locate the org runtime DB from a checkout or worktree."""
    for parent in (ROOT, *ROOT.parents):
        candidate = parent / "runtime" / "db" / "agents.sqlite"
        if candidate.exists():
            return candidate
    return ROOT / "runtime" / "db" / "agents.sqlite"


def percentile(values: list[float], fraction: float) -> float | None:
    """Linear-interpolated percentile (0.5 = p50, 0.95 = p95); None if empty."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def fresh_input(usage: dict | None) -> int:
    """Non-cached prompt tokens for one usage record, never negative."""
    usage = usage if isinstance(usage, dict) else {}

    def number(key: str) -> int:
        value = usage.get(key)
        return max(0, int(value)) if isinstance(value, (int, float)) else 0

    return max(0, number("inputTokens") - number("cacheReadTokens") - number("cacheWriteTokens"))


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (table,),
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _parse_time(value) -> datetime | None:
    try:
        parsed = db.parse_iso(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _jsonl_turns(path: Path) -> int | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    turns = 0
    for line in lines:
        try:
            step = json.loads(line).get("step")
        except (json.JSONDecodeError, AttributeError):
            continue
        if step in TURN_JSONL_STEPS:
            turns += 1
    return turns


def _turn_counts(conn: sqlite3.Connection, runs_dir: Path) -> dict[str, int]:
    """Turns per run from the ``events`` table, JSONL fallback per missing run."""
    counts: dict[str, int] = {}
    if _table_exists(conn, "events"):
        placeholders = ",".join("?" for _ in TURN_EVENT_TYPES)
        for run_id, count in conn.execute(
            f"SELECT run_id, COUNT(*) FROM events WHERE type IN ({placeholders}) GROUP BY run_id",
            TURN_EVENT_TYPES,
        ):
            counts[run_id] = int(count)
    for path in runs_dir.glob("*/events.jsonl"):
        run_id = path.parent.name
        if run_id in counts:
            continue
        turns = _jsonl_turns(path)
        if turns is not None:
            counts[run_id] = turns
    return counts


def collect(
    db_path: Path | str,
    runs_dir: Path | str,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> list[dict]:
    """Per-run samples for runs that started within ``days`` of ``now``.

    Rows without an end time or a parseable ``tokens_json`` are skipped: an
    unfinished run has no wall time and a pre-token run has no input count, so
    either would bias the distribution.
    """
    now = now or db.utcnow()
    cutoff = now - timedelta(days=days)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        if not {"id", "started_at", "ended_at", "tokens_json"} <= columns:
            return []
        status_column = "status" if "status" in columns else "'' AS status"
        rows = conn.execute(
            f"SELECT id, started_at, ended_at, tokens_json, {status_column} FROM runs"
        ).fetchall()
        turns = _turn_counts(conn, Path(runs_dir))
    finally:
        conn.close()

    samples = []
    for row in rows:
        started = _parse_time(row["started_at"])
        ended = _parse_time(row["ended_at"])
        if started is None or ended is None or started < cutoff:
            continue
        if row["status"] not in COUNTED_STATUSES:
            continue
        if not row["tokens_json"]:
            continue
        try:
            usage = json.loads(row["tokens_json"])
        except json.JSONDecodeError:
            continue
        if not isinstance(usage, dict):
            continue
        samples.append(
            {
                "id": row["id"],
                "started_at": row["started_at"],
                "status": row["status"],
                "fresh_input": fresh_input(usage),
                "wall_seconds": max(0.0, (ended - started).total_seconds()),
                "turns": turns.get(row["id"]),
            }
        )
    return samples


def _describe(values: list[float], digits: int = 0) -> dict:
    stats = {
        "n": len(values),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "max": max(values) if values else None,
        "mean": (sum(values) / len(values)) if values else None,
    }
    return {
        key: (round(value, digits) if isinstance(value, float) else value)
        for key, value in stats.items()
    }


def suggest_threshold(
    p95: float | None,
    headroom: float = ADVISORY_HEADROOM,
    quantum: int = ADVISORY_QUANTUM,
) -> int | None:
    """Advisory fresh-input stop-loss threshold, rounded up to ``quantum``.

    Advisory only: phase 1 measures and recommends, the pm/main owner decides
    and phase 2 opts in.
    """
    if not p95:
        return None
    return int(math.ceil(p95 * headroom / quantum) * quantum)


def summarise(samples: list[dict], days: int) -> dict:
    fresh = [row["fresh_input"] for row in samples]
    wall = [row["wall_seconds"] for row in samples]
    turns = [row["turns"] for row in samples if row["turns"] is not None]
    fresh_stats = _describe(fresh)
    return {
        "window_days": days,
        "runs": len(samples),
        "fresh_input_tokens": fresh_stats,
        "wall_seconds": _describe(wall, digits=1),
        "turns": _describe(turns),
        "recommended_fresh_input_threshold": suggest_threshold(fresh_stats["p95"]),
        "headroom": ADVISORY_HEADROOM,
        "advisory": True,
    }


def render(report: dict) -> str:
    def row(label: str, stats: dict) -> str:
        n = stats["n"]
        return (
            f"{label:<22} {n:>6} {stats['p50'] if n else '-'!s:>12}"
            f" {stats['p95'] if n else '-'!s:>12} {stats['max'] if n else '-'!s:>12}"
        )

    lines = [
        f"run-length distribution, last {report['window_days']}d (N={report['runs']})",
        f"{'metric':<22} {'n':>6} {'p50':>12} {'p95':>12} {'max':>12}",
        row("fresh input tokens", report["fresh_input_tokens"]),
        row("wall seconds", report["wall_seconds"]),
        row("turns", report["turns"]),
    ]
    threshold = report["recommended_fresh_input_threshold"]
    if threshold:
        lines.append(
            f"advisory threshold (not enforced): {threshold:,} fresh input tokens"
            f" = ceil(p95 x {report['headroom']})"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--db", default=str(default_db()))
    parser.add_argument("--runs-dir", default=str(ROOT / "runtime" / "runs"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 2
    try:
        samples = collect(db_path, args.runs_dir, days=args.days)
    except sqlite3.Error as exc:
        print(f"database unusable: {exc}", file=sys.stderr)
        return 2
    report = summarise(samples, args.days)
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
