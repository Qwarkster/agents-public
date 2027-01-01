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
home only) and audited as ``metrics.shadow``. A manual catch-up run
(``scheduler_job --job metrics-v2-shadow --now <ts>``) stamps the appended row
``ts`` with that explicit UTC time instead of the wall clock, so one backfilled
row can sit inside a missed 15m slot gap and split a >30m gap into two <=15m
pairs. A normal scheduled run passes ``now`` at/near the wall clock, so its
output is unchanged.

Every wait is bounded inside the job's 840s scheduler deadline: the SQLite
connection uses a short busy timeout (the generic db.busy_retry loop retries
for 120s per statement), and the read transaction is entered only once its
WAL snapshot is available. WAL readers are never blocked by writers, so a read
that does not start immediately means another long read transaction holds the
WAL read-mark; waiting for it would outlast the deadline and the supervisor
would SIGTERM the job before it could append its row (2026-12-27T13:00:24Z ->
13:52:18Z gap). When the bounded wait expires the job still appends a
keys-and-hashes-only row with ``error="LockTimeoutError"`` so the canary slot
is recorded.

Per-wait bounds alone do not bound the job: the dual 7-day snapshot issues
~130 SQL statements, so a 60s busy-retry per statement sums far past 840s, and
a slow (but not locked) scan returns no SQLITE_BUSY at all. The snapshot
therefore also carries one total deadline (``SNAPSHOT_BUDGET_SECONDS`` capped
by the child's own deadline from ``db.BUSY_RETRY_DEADLINE``), enforced by a
SQLite progress handler that interrupts a running statement. When it expires
the job aborts the snapshot and appends the ``LockTimeoutError`` row while the
child still has time to audit and exit before the supervisor's kill.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import db, metrics, metrics_router, metrics_shared, metrics_v2, shadow

JOB_NAME = "metrics-v2-shadow"
STAGE = shadow.STAGE_METRICS_V2
CHECK_NAME = "metrics_v2"
WINDOW_DAYS = 7
LIST_CAP = 8
# Fields derived from the wall clock at snapshot time: two sequential reads
# over 546 KB can cross a second boundary, which is not payload drift.
VOLATILE_FIELDS = ("generated_at", "oldest_queued_seconds")
# Per-operation wait bounds (seconds), all well inside the 840s job deadline.
CONNECT_TIMEOUT_SECONDS = 2.0
AUDIT_TIMEOUT_SECONDS = 5.0
SNAPSHOT_WAIT_SECONDS = 60.0
SNAPSHOT_POLL_SECONDS = 0.2
# Total wall-clock budget for the dual snapshot (seconds). The per-statement
# wait caps above sum over ~130 statements, and a slow successful scan is not
# bounded by them at all; stop by this deadline and still append the row.
SNAPSHOT_BUDGET_SECONDS = 720.0
# Time kept back from the child's deadline for the row write and audits.
SNAPSHOT_FINISH_RESERVE_SECONDS = 30.0
PROGRESS_HANDLER_N = 10000


class LockTimeoutError(TimeoutError):
    """The snapshot's total budget or WAL read-mark wait expired."""


@contextmanager
def _bounded_sqlite_wait(seconds: float, *, deadline: float | None = None):
    """Cap ``db.busy_retry`` for this thread and optionally its total deadline."""
    old_seconds = db.BUSY_RETRY_SECONDS
    old_timeout = db.BUSY_TIMEOUT_MS
    old_deadline = db.BUSY_RETRY_DEADLINE
    db.BUSY_RETRY_SECONDS = max(0.0, float(seconds))
    db.BUSY_TIMEOUT_MS = max(100, int(float(seconds) * 1000))
    if deadline is not None:
        db.BUSY_RETRY_DEADLINE = (
            deadline if old_deadline is None else min(old_deadline, deadline)
        )
    try:
        yield
    finally:
        db.BUSY_RETRY_SECONDS = old_seconds
        db.BUSY_TIMEOUT_MS = old_timeout
        db.BUSY_RETRY_DEADLINE = old_deadline


def _deadlines() -> tuple[float, float]:
    """Return (snapshot deadline, job deadline) as monotonic timestamps."""
    now = time.monotonic()
    outer = db.BUSY_RETRY_DEADLINE
    snapshot = now + SNAPSHOT_BUDGET_SECONDS
    if outer is not None:
        return min(snapshot, outer - SNAPSHOT_FINISH_RESERVE_SECONDS), outer
    return snapshot, snapshot + SNAPSHOT_FINISH_RESERVE_SECONDS


def _error_class(exc: BaseException, deadline: float) -> str:
    """Record a class name; an SQLite failure past the deadline is a timeout."""
    if isinstance(exc, LockTimeoutError):
        return LockTimeoutError.__name__
    if isinstance(exc, sqlite3.Error) and time.monotonic() >= deadline:
        return LockTimeoutError.__name__
    return type(exc).__name__


def _wait_for_read_mark(conn: sqlite3.Connection, seconds: float) -> bool:
    """Return True once a read statement can start (no WAL read-mark blocker)."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return True
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(SNAPSHOT_POLL_SECONDS)


def _normalize(payload: dict) -> dict:
    normalized = dict(payload)
    for name in VOLATILE_FIELDS:
        if name in normalized:
            normalized[name] = "" if name == "generated_at" else 0
    return normalized


def build_record(
    conn,
    home: Path | str,
    *,
    days: int = WINDOW_DAYS,
    deadline: float | None = None,
) -> dict:
    """Dual-compute the legacy and v2 snapshots and return the shadow row."""
    home = Path(home)
    if deadline is None:
        deadline = time.monotonic() + SNAPSHOT_BUDGET_SECONDS
    legacy = None
    candidate = None
    error = ""
    started = False
    try:
        # Capture the snapshot clock once so both renders share every window
        # edge. Helpers that read the wall clock internally (cancellations,
        # deferred_by_window, schedule_costs, ...) took their own db.utcnow(),
        # so a row on the 7-day boundary could enter legacy only
        # (2026-12-31T23:00:24Z cancellations race).
        snapshot_now = db.utcnow()
        # Deliverable counts read the filesystem (merge-intent JSONL and
        # artifact meta.json) outside the SQLite read transaction. Capture
        # them once before either render so a concurrent merge or artifact
        # cannot make v2 see data legacy did not (2026-12-28T05:00:25Z).
        frozen_deliverables = metrics_shared.freeze_deliverables(
            home, days=days, now=snapshot_now
        )
        if not conn.in_transaction:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _wait_for_read_mark(
                conn, min(SNAPSHOT_WAIT_SECONDS, remaining)
            ):
                raise LockTimeoutError("snapshot read-mark wait expired")
            conn.execute("BEGIN")
            started = True
        conn.set_progress_handler(
            lambda: 1 if time.monotonic() >= deadline else 0,
            PROGRESS_HANDLER_N,
        )
        try:
            legacy = metrics.snapshot(
                conn,
                days=days,
                home=home,
                deliverables_frozen=frozen_deliverables,
                frozen_now=snapshot_now,
            )
        except Exception as exc:  # recorded as class only; never raises
            error = _error_class(exc, deadline)
        if not error:
            if time.monotonic() >= deadline:
                error = LockTimeoutError.__name__
            else:
                try:
                    candidate = metrics_v2.snapshot(
                        conn,
                        days=days,
                        home=home,
                        deliverables_frozen=frozen_deliverables,
                        frozen_now=snapshot_now,
                    )
                except Exception as exc:  # class name only, never the message
                    error = _error_class(exc, deadline)
    except LockTimeoutError:
        error = LockTimeoutError.__name__
    except sqlite3.Error as exc:
        error = _error_class(exc, deadline)
    finally:
        try:
            conn.set_progress_handler(None, 0)
        except (AttributeError, sqlite3.Error):
            pass
        if started:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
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
    snapshot_deadline, job_deadline = _deadlines()
    try:
        # Dedicated connection: metrics_views.install creates temp views that
        # shadow base table names on the connection, so never reuse the
        # supervisor's connection for the canary's dual read. Every wait is
        # bounded inside the scheduler deadline: a busy DB must not keep the
        # child alive past 840s before it appends its row.
        with _bounded_sqlite_wait(
            SNAPSHOT_WAIT_SECONDS, deadline=snapshot_deadline
        ):
            canary_conn = db.connect(
                settings.db_path, timeout=CONNECT_TIMEOUT_SECONDS
            )
            try:
                canary_conn.execute(
                    f"PRAGMA busy_timeout={int(CONNECT_TIMEOUT_SECONDS * 1000)}"
                )
                record = build_record(
                    canary_conn, home, days=WINDOW_DAYS, deadline=snapshot_deadline
                )
            finally:
                canary_conn.close()
    except Exception as exc:  # the canary must never break the scheduler tick
        record = {
            "check": CHECK_NAME,
            "flag": metrics_router.flag_mode(),
            "window_days": WINDOW_DAYS,
            "matched": False,
            "changed_blocks": [],
            "error": _error_class(exc, snapshot_deadline),
        }
    if now is not None:
        # Explicit catch-up time (scheduler_job --now) pins the row timestamp
        # so a backfill can land inside a missed slot gap; write_record keeps
        # the supplied ts via setdefault. Scheduled runs pass now~=wall clock.
        record["ts"] = db.iso(now)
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
    with _bounded_sqlite_wait(AUDIT_TIMEOUT_SECONDS, deadline=job_deadline):
        db.audit(conn, JOB_NAME, "metrics.shadow", None, detail)
    return detail
