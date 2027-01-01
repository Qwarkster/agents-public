"""Subprocess entry point for zero-LLM scheduled jobs.

The supervisor's :class:`agentsctl.scheduler.BackgroundJobs` spawns one of these
per due job so a slow metrics snapshot, worktree purge or public sync cannot
block the main loop. The child owns its SQLite connection, resolves the current
org config and closes with a non-zero exit code on failure; the supervisor's
``reap`` audits that exit and kills anything past its deadline.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
import traceback
from pathlib import Path

from . import db, scheduler
from .config import ConfigError, Org, Settings
from .inbox import Mailbox

#: The child stops waiting on SQLite this many seconds before the supervisor's
#: per-job deadline (BackgroundJobs.reap sends SIGTERM at the timeout and
#: SIGKILL after the grace), so a bounded retry can fail and the child can exit
#: cleanly instead of being killed mid-statement.
CHILD_DEADLINE_RESERVE_SECONDS = 60.0


def job_deadline_seconds(job: str, settings: Settings) -> float:
    """Wall-clock budget for one child job, inside its supervisor deadline."""
    override = scheduler.JOB_TIMEOUTS.get(job)
    if override is not None:
        timeout = float(override)
    else:
        timeout = float(
            settings.get_int(
                "AGENTS_SCHED_JOB_TIMEOUT", scheduler.DEFAULT_JOB_TIMEOUT_SECONDS
            )
        )
    return max(1.0, timeout - CHILD_DEADLINE_RESERVE_SECONDS)


def load_org(settings: Settings) -> Org:
    """Load the org config, falling back to the supervisor's in-force copy.

    A job child runs the supervisor's release build while org.json lives in
    the shared checkout, which a deploy/update can move ahead of that build.
    When the live document fails validation (a new optional field the running
    build does not know yet), use the last-good snapshot the supervisor wrote
    from the config in force instead of failing the job and losing its slot.
    """
    try:
        return Org.load(settings.org_config_path)
    except ConfigError as primary:
        snapshot = settings.inforce_org_config_path
        if not snapshot.is_file():
            raise
        try:
            return Org.load(snapshot)
        except ConfigError as fallback:
            raise primary from fallback


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one zero-LLM scheduled job")
    parser.add_argument("--home", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--schedule-id", required=True)
    parser.add_argument("--slot", default="")
    parser.add_argument("--now", default="")
    args = parser.parse_args(argv)

    def _terminated(signum, _frame):
        print(
            json.dumps(
                {"job": args.job, "ok": False, "terminated": signum},
                sort_keys=True,
            ),
            flush=True,
        )
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, _terminated)
    except ValueError:  # not on the main thread (tests importing main directly)
        pass
    settings = Settings.load(Path(args.home).expanduser())
    org = load_org(settings)
    now = db.parse_iso(args.now) if args.now else db.utcnow()
    previous_deadline = db.BUSY_RETRY_DEADLINE
    child_deadline = time.monotonic() + job_deadline_seconds(args.job, settings)
    db.BUSY_RETRY_DEADLINE = (
        child_deadline
        if previous_deadline is None
        else min(previous_deadline, child_deadline)
    )
    conn = None
    try:
        conn = db.connect(settings.db_path)
        db.init_db(conn, fast=True)
        detail = scheduler.run_job(
            args.job,
            conn,
            org,
            settings,
            now=now,
            mailbox=Mailbox(settings.mail_dir),
        )
        db.audit(
            conn,
            "scheduler",
            "schedule.job",
            args.schedule_id,
            {"job": args.job, **(detail or {})},
        )
        outcome: dict = {"job": args.job, "ok": True}
        if isinstance(detail, dict):
            if "ok" in detail:
                outcome["ok"] = bool(detail.get("ok"))
            if detail.get("action") is not None:
                outcome["action"] = detail.get("action")
            if not outcome["ok"] and detail.get("reason"):
                outcome["reason"] = str(detail.get("reason"))[:300]
        print(json.dumps(outcome, sort_keys=True), flush=True)
    except Exception as exc:  # the parent audits the non-zero exit
        traceback.print_exc()
        print(
            json.dumps(
                {
                    "job": args.job,
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc)[:500],
                },
                sort_keys=True,
            ),
            file=sys.stderr,
            flush=True,
        )
        return 1
    finally:
        if conn is not None:
            conn.close()
        db.BUSY_RETRY_DEADLINE = previous_deadline
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
