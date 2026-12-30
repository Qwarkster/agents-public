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
import sys
import traceback
from pathlib import Path

from . import db, scheduler
from .config import Org, Settings
from .inbox import Mailbox


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one zero-LLM scheduled job")
    parser.add_argument("--home", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--schedule-id", required=True)
    parser.add_argument("--slot", default="")
    parser.add_argument("--now", default="")
    args = parser.parse_args(argv)
    settings = Settings.load(Path(args.home).expanduser())
    org = Org.load(settings.org_config_path)
    now = db.parse_iso(args.now) if args.now else db.utcnow()
    conn = db.connect(settings.db_path)
    try:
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
        print(json.dumps({"job": args.job, "ok": True}, sort_keys=True))
    except Exception as exc:  # the parent audits the non-zero exit
        traceback.print_exc()
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
