"""Host-day canary for the metrics-v2 router (Track 4).

``AGENTS_METRICS_V2`` stays unset/off: the legacy reader in
:mod:`agentsctl.metrics` answers every metrics call unchanged. This zero-LLM
job dual-computes the legacy metrics snapshot and the metrics-v2 snapshot over
the live home runtime without setting the flag, and appends one
keys-and-hashes-only comparison row to
``runtime/usage/shadow/metrics_v2.jsonl``.

The row follows the router's ``shadow`` shape: window days, payload digests,
byte sizes, changed top-level block names, the matched bool and an exception
class (never metric values, subjects or message bodies). Both snapshots read
inside one SQLite read transaction so concurrent live writes cannot drift the
comparison, and the two clock-derived fields (``generated_at`` and
``oldest_queued_seconds``) are normalised before hashing. ``matched`` is true
when the stable payloads are byte-identical in canonical JSON. Nothing here
changes the router flag, the event store schema or any served metrics payload.

The job is run by the ``sched_metrics_v2_shadow`` schedule (``every: 15m``,
home only) and audited as ``metrics.shadow``.
"""

from __future__ import annotations

from pathlib import Path

from . import db, metrics, metrics_router, metrics_v2, shadow

JOB_NAME = "metrics-v2-shadow"
STAGE = shadow.STAGE_METRICS_V2
CHECK_NAME = "metrics_v2"
WINDOW_DAYS = 7
LIST_CAP = 8
# Fields derived from the wall clock at snapshot time: two sequential reads
# over 546 KB can cross a second boundary, which is not payload drift.
VOLATILE_FIELDS = ("generated_at", "oldest_queued_seconds")


def _normalize(payload: dict) -> dict:
    normalized = dict(payload)
    for name in VOLATILE_FIELDS:
        if name in normalized:
            normalized[name] = "" if name == "generated_at" else 0
    return normalized


def build_record(conn, home: Path | str, *, days: int = WINDOW_DAYS) -> dict:
    """Dual-compute the legacy and v2 snapshots and return the shadow row."""
    home = Path(home)
    legacy = None
    candidate = None
    error = ""
    started = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN")
            started = True
        try:
            legacy = metrics.snapshot(conn, days=days, home=home)
        except Exception as exc:  # recorded as class only; never raises
            error = type(exc).__name__
        if not error:
            try:
                candidate = metrics_v2.snapshot(conn, days=days, home=home)
            except Exception as exc:  # class name only, never the message
                error = type(exc).__name__
    finally:
        if started:
            conn.execute("ROLLBACK")
    record = metrics_router.shadow_record(
        legacy=_normalize(legacy) if isinstance(legacy, dict) else None,
        candidate=_normalize(candidate) if isinstance(candidate, dict) else None,
        error=error,
        window_days=days,
    )
    record["check"] = CHECK_NAME
    record["flag"] = metrics_router.flag_mode()
    return record


def run(conn, org, settings, now=None) -> dict:
    """Append one shadow comparison row and audit the job result."""
    home = Path(settings.home)
    try:
        # Dedicated connection: metrics_views.install creates temp views that
        # shadow base table names on the connection, so never reuse the
        # supervisor's connection for the canary's dual read.
        canary_conn = db.connect(settings.db_path)
        try:
            record = build_record(canary_conn, home, days=WINDOW_DAYS)
        finally:
            canary_conn.close()
    except Exception as exc:  # the canary must never break the scheduler tick
        record = {
            "check": CHECK_NAME,
            "flag": metrics_router.flag_mode(),
            "window_days": WINDOW_DAYS,
            "matched": False,
            "changed_blocks": [],
            "error": type(exc).__name__,
        }
    logged = shadow.write_record(home, STAGE, record)
    detail = {
        "job": JOB_NAME,
        "stage": STAGE,
        "matched": bool(record.get("matched")),
        "changed_blocks": list(record.get("changed_blocks") or [])[:LIST_CAP],
        "window_days": record.get("window_days"),
        "flag": str(record.get("flag") or ""),
        "logged": bool(logged),
    }
    if record.get("error"):
        detail["error"] = record["error"]
    db.audit(conn, JOB_NAME, "metrics.shadow", None, detail)
    return detail
