"""Retention: prune old finished work and the files it leaves behind.

The DB is the source of truth, so one policy covers both:

* terminal messages (``done``, ``dead``, ``cancelled``) older than the cutoff,
  plus their runs, events and steering rows;
* old audit rows;
* transcripts, run output, run/process logs and archived mail.

Active work is never touched: queued, claimed, running, needs_input and failed
messages stay. Orphaned runtime files are removed only after they are older
than the cutoff, which also cleans crashes that never produced a run row.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db
from .config import Settings

TERMINAL_STATES = ("done", "dead", "cancelled")
_MESSAGE_FILTER = "state IN ('done', 'dead', 'cancelled') AND COALESCE(completed_at, updated_at) < ?"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    except OSError:
        pass
    return 0


def _remove(
    path: Path, root: Path, report: dict, *, dry_run: bool, protected: set[str] | None = None
) -> None:
    if not _inside(path, root) or not path.exists():
        return
    if protected and str(path.resolve()) in protected:
        report["skipped"].append({"path": str(path), "reason": "live_or_referenced"})
        return
    report["files"] += 1
    report["bytes"] += _size(path)
    if dry_run:
        return
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        report["errors"].append(f"{path}: {exc}")


def _old(path: Path, cutoff: str) -> bool:
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except (OSError, ValueError):
        return False
    return db.iso(mtime) < cutoff


def prune(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    days: int = 30,
    events_days: int = 7,
    transcripts_days: int = 7,
    dry_run: bool = False,
    vacuum: bool = False,
    protected: set[str] | None = None,
) -> dict:
    """Apply the retention policy. Returns counts and freed bytes."""
    if days < 0:
        raise ValueError("days must be zero or positive")
    if events_days < 0 or transcripts_days < 0:
        raise ValueError("events_days and transcripts_days must be zero or positive")
    cutoff = db.iso(db.utcnow() - timedelta(days=days))
    events_cutoff = (
        db.iso(db.utcnow() - timedelta(days=events_days)) if events_days > 0 else None
    )
    transcripts_cutoff = (
        db.iso(db.utcnow() - timedelta(days=transcripts_days)) if transcripts_days > 0 else None
    )
    report = {
        "cutoff": cutoff,
        "days": days,
        "events_days": events_days,
        "transcripts_days": transcripts_days,
        "dry_run": dry_run,
        "messages": 0,
        "runs": 0,
        "events": 0,
        "events_expired": 0,
        "events_noise": 0,
        "runs_expired": 0,
        "steering": 0,
        "audit": 0,
        "email": 0,
        "files": 0,
        "bytes": 0,
        "vacuumed": False,
        "skipped": [],
        "errors": [],
    }

    message_rows = conn.execute(
        f"SELECT id, recipient FROM messages WHERE {_MESSAGE_FILTER}", (cutoff,)
    ).fetchall()
    message_ids = [row["id"] for row in message_rows]
    run_rows = []
    if message_ids:
        placeholders = ", ".join("?" for _ in message_ids)
        run_rows = conn.execute(
            f"SELECT r.* FROM runs r WHERE r.message_id IN ({placeholders})", message_ids
        ).fetchall()
    run_ids = [row["id"] for row in run_rows]

    # Events and transcripts have shorter, independent windows: a retained
    # message must not keep hundreds of megabytes of streaming rows alive for a
    # month. Only terminal runs (ended_at set) are eligible.
    expired_event_runs: list[sqlite3.Row] = []
    expired_file_runs: list[sqlite3.Row] = []
    if events_cutoff or transcripts_cutoff:
        # Most recent cutoff includes every run eligible for either policy.
        query_cutoff = max(filter(None, (events_cutoff, transcripts_cutoff)))
        candidates = conn.execute(
            "SELECT * FROM runs WHERE ended_at IS NOT NULL AND ended_at < ?",
            (query_cutoff,),
        ).fetchall()
        if events_cutoff:
            expired_event_runs = [row for row in candidates if row["ended_at"] < events_cutoff]
        if transcripts_cutoff:
            expired_file_runs = [row for row in candidates if row["ended_at"] < transcripts_cutoff]
    expired_event_ids = [row["id"] for row in expired_event_runs]
    expired_file_ids = [row["id"] for row in expired_file_runs]
    if expired_event_ids:
        placeholders = ", ".join("?" for _ in expired_event_ids)
        report["events_expired"] = conn.execute(
            f"SELECT COUNT(*) FROM events WHERE run_id IN ({placeholders})", expired_event_ids
        ).fetchone()[0]
    report["runs_expired"] = len(expired_file_ids)
    # Older databases stored every streamed delta. New runs do not, so drop the
    # historical noise from terminal runs regardless of the event window.
    noise_filter = (
        "(substr(type, -6) = '_delta' OR type = 'session.background_tasks_changed') "
        "AND run_id IN (SELECT id FROM runs WHERE ended_at IS NOT NULL)"
    )
    report["events_noise"] = conn.execute(
        f"SELECT COUNT(*) FROM events WHERE {noise_filter}"
    ).fetchone()[0]

    if message_ids:
        report["messages"] = len(message_ids)
        report["runs"] = len(run_ids)
        if run_ids:
            placeholders = ", ".join("?" for _ in run_ids)
            report["events"] = conn.execute(
                f"SELECT COUNT(*) FROM events WHERE run_id IN ({placeholders})", run_ids
            ).fetchone()[0]
            report["steering"] = conn.execute(
                f"SELECT COUNT(*) FROM steering WHERE run_id IN ({placeholders})", run_ids
            ).fetchone()[0]
    report["audit"] = conn.execute(
        "SELECT COUNT(*) FROM audit WHERE ts < ?", (cutoff,)
    ).fetchone()[0]
    report["email"] = conn.execute(
        "SELECT COUNT(*) FROM email_messages WHERE created_at < ?", (cutoff,)
    ).fetchone()[0]

    if not dry_run:
        with db.transaction(conn):
            if run_ids:
                placeholders = ", ".join("?" for _ in run_ids)
                conn.execute(f"DELETE FROM events WHERE run_id IN ({placeholders})", run_ids)
                conn.execute(f"DELETE FROM steering WHERE run_id IN ({placeholders})", run_ids)
                conn.execute(f"DELETE FROM runs WHERE id IN ({placeholders})", run_ids)
            if message_ids:
                placeholders = ", ".join("?" for _ in message_ids)
                # SI-049 claims and dispatch dedupe aliases reference the
                # message; drop them with it so FK enforcement does not block
                # retention on databases whose table predates ON DELETE CASCADE.
                conn.execute(f"DELETE FROM intent_claims WHERE message_id IN ({placeholders})", message_ids)
                conn.execute(f"DELETE FROM dispatch_aliases WHERE message_id IN ({placeholders})", message_ids)
                conn.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", message_ids)
            conn.execute("DELETE FROM audit WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM email_messages WHERE created_at < ?", (cutoff,))
            if expired_event_ids:
                placeholders = ", ".join("?" for _ in expired_event_ids)
                conn.execute(
                    f"DELETE FROM events WHERE run_id IN ({placeholders})", expired_event_ids
                )
            conn.execute(f"DELETE FROM events WHERE {noise_filter}")
            if expired_file_ids:
                placeholders = ", ".join("?" for _ in expired_file_ids)
                conn.execute(
                    f"UPDATE runs SET transcript_path = NULL, log_path = NULL WHERE id IN ({placeholders})",
                    expired_file_ids,
                )

    # Transcripts and run output follow the shorter file window even when the
    # message and run row are retained.
    for row in expired_file_runs:
        if row["transcript_path"]:
            _remove(Path(row["transcript_path"]), settings.transcripts_dir, report, dry_run=dry_run, protected=protected)
        if row["log_path"]:
            _remove(Path(row["log_path"]), settings.logs_dir, report, dry_run=dry_run, protected=protected)
        _remove(settings.out_dir / row["id"], settings.out_dir, report, dry_run=dry_run, protected=protected)

    # Files tied to pruned rows. Paths are re-checked against their root so a
    # corrupted row can never point the deleter outside the runtime tree.
    for row in run_rows:
        if row["transcript_path"]:
            _remove(Path(row["transcript_path"]), settings.transcripts_dir, report, dry_run=dry_run, protected=protected)
        if row["log_path"]:
            _remove(Path(row["log_path"]), settings.logs_dir, report, dry_run=dry_run, protected=protected)
        _remove(settings.out_dir / row["id"], settings.out_dir, report, dry_run=dry_run, protected=protected)

    for row in message_rows:
        for box in ("processed", "dead", "inbox"):
            _remove(
                settings.mail_dir / row["recipient"] / box / f"{row['id']}.json",
                settings.mail_dir,
                report,
                dry_run=dry_run,
            )

    # Orphans: files with no live DB reference, old enough to be abandoned.
    remaining_runs = conn.execute("SELECT id, transcript_path, log_path FROM runs").fetchall()
    remaining_ids = {row["id"] for row in remaining_runs}
    if dry_run:
        remaining_ids.difference_update(run_ids)
    referenced = {
        str(Path(row[column]).resolve())
        for row in remaining_runs
        for column in ("transcript_path", "log_path")
        if row[column]
    }
    for path in settings.transcripts_dir.glob("*.jsonl"):
        if str(path.resolve()) not in referenced and _old(path, cutoff):
            _remove(path, settings.transcripts_dir, report, dry_run=dry_run, protected=protected)
    if settings.out_dir.is_dir():
        for path in settings.out_dir.iterdir():
            if path.name not in remaining_ids and _old(path, cutoff):
                _remove(path, settings.out_dir, report, dry_run=dry_run, protected=protected)
    for path in settings.logs_dir.glob("*.log"):
        if path.name in {"supervisor.log", "web.log", "acp-main.log"}:
            continue
        if not path.name.startswith(("process-", "run_")):
            continue
        if str(path.resolve()) not in referenced and _old(path, cutoff):
            _remove(path, settings.logs_dir, report, dry_run=dry_run, protected=protected)

    live_message_ids = {
        row["id"] for row in conn.execute("SELECT id FROM messages").fetchall()
    }
    for path in settings.mail_dir.glob("*/*/*.json"):
        if path.stem not in live_message_ids and _old(path, cutoff):
            _remove(path, settings.mail_dir, report, dry_run=dry_run, protected=protected)

    from . import snapshot as snapshot_store

    report["snapshots"] = snapshot_store.prune(
        settings, days=days, dry_run=dry_run
    )

    if vacuum and not dry_run:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        report["vacuumed"] = True

    return report
