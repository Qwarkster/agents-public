"""Schedules: cron/interval ticks that enqueue work.

A schedule fires into the inbox with an idempotency key derived from the exact
scheduled slot, so a restart can never double-fire the same slot.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import branch_hygiene, corpus_refresh, dead_settle, maintenance, metrics_shadow, panel_hygiene, panel_shadow, routing, track4_onweek, worktree_lifecycle
from . import db
from .config import ConfigError, Org, Settings
from .inbox import Mailbox, enqueue
from .models import Envelope

_WEEKDAYS = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}



def _externally_owned_tick(
    org: Org, spec: dict, location: str | None, now: datetime | None = None
) -> routing.RouteDecision | None:
    """The cross-site redirect for this tick, or None when it stays local."""
    project_slug = str(spec.get("project") or "")
    if not project_slug:
        return None
    decision = routing.classify(
        org,
        project_slug=project_slug,
        subject=str(spec.get("subject") or ""),
        body=str(spec.get("body") or ""),
        site=location,
        now=now,
    )
    return decision if decision.redirect else None

_USER_FACING_TYPES = {"question", "report", "note", "reply"}
_USER_FACING_PRIORITIES = {"urgent", "high"}


def is_user_facing(spec: dict) -> bool:
    """True when a scheduled tick produces mail a human is waiting on.

    Derived from the schedule's existing envelope metadata instead of a
    hand-maintained list: an explicit ``user_facing`` flag wins, otherwise
    question/report mail, urgent/high priority and reply-expecting ticks count.
    """
    if "user_facing" in spec:
        return bool(spec["user_facing"])
    if str(spec.get("type") or "task").lower() in _USER_FACING_TYPES:
        return True
    if str(spec.get("priority") or "normal").lower() in _USER_FACING_PRIORITIES:
        return True
    return bool(spec.get("expects_reply", False))


def defer_for_peak(spec: dict, slot: datetime, peak_window) -> tuple[datetime, dict | None]:
    """Nudge ``slot`` to the nearest off-peak minute (SI-074).

    Only non-user-facing ticks move, and the tick is moved rather than dropped:
    the returned slot is the run time and ``detail`` records where it came from
    so the deferral can be audited and recorded on the run. Nothing moves when
    the window is switched off (``spend.peak_window.relevant: false``): a
    provider with no peak rates has no reason to hold work.
    """
    if peak_window is None or not peak_window.defer_scheduled:
        return slot, None
    if not getattr(peak_window, "relevant", True):
        return slot, None
    if is_user_facing(spec) or not peak_window.is_peak(slot):
        return slot, None
    try:
        nudged = peak_window.next_off_peak(slot)
    except ConfigError:
        return slot, None
    if nudged <= slot:
        return slot, None
    return nudged, {"slot": db.iso(slot), "deferred_to": db.iso(nudged)}


def schedule_id(spec: dict) -> str:
    material = {
        "agent": spec.get("agent"),
        "cron": spec.get("cron"),
        "every": spec.get("every"),
        "subject": spec.get("subject"),
    }
    if spec.get("tz"):
        material["tz"] = spec["tz"]
    return "sched_" + hashlib.sha256(
        json.dumps(material, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]


def _zone(value) -> timezone | ZoneInfo:
    if value is None or value == "":
        return timezone.utc
    if isinstance(value, (timezone, ZoneInfo)):
        return value
    try:
        return ZoneInfo(str(value))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"unknown timezone {value!r}") from exc


def parse_every(spec: str) -> timedelta:
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(spec), re.IGNORECASE)
    if not match:
        raise ConfigError(f"invalid 'every' value {spec!r}; use e.g. 30s, 15m, 2h, 1d")
    amount = int(match.group(1))
    unit = match.group(2).lower()
    if amount <= 0:
        raise ConfigError(f"'every' must be positive, got {spec!r}")
    units = {
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
    }
    return units[unit]


def _parse_field(field: str, low: int, high: int, *, names: dict | None = None) -> set[int]:
    values: set[int] = set()
    for chunk in field.split(","):
        chunk = chunk.strip().lower()
        if not chunk:
            raise ConfigError(f"empty cron field element in {field!r}")
        step = 1
        if "/" in chunk:
            chunk, step_text = chunk.split("/", 1)
            try:
                step = int(step_text)
            except ValueError as exc:
                raise ConfigError(f"invalid cron step in {field!r}") from exc
            if step < 1:
                raise ConfigError(f"invalid cron step in {field!r}")
        if names and chunk in names:
            chunk = str(names[chunk])
        if chunk == "*":
            start, end = low, high
        elif "-" in chunk:
            start_text, end_text = chunk.split("-", 1)
            start = int(names.get(start_text, start_text)) if names else int(start_text)
            end = int(names.get(end_text, end_text)) if names else int(end_text)
        else:
            start = int(chunk)
            end = high if step > 1 else start
        if start < low or end > high or start > end:
            raise ConfigError(f"cron value out of range in {field!r}")
        values.update(range(start, end + 1, step))
    return values


def cron_next(spec: str, after: datetime, tz=None) -> datetime:
    fields = str(spec).split()
    if len(fields) != 5:
        raise ConfigError(f"cron expression needs 5 fields, got {len(fields)}: {spec!r}")
    try:
        minutes = _parse_field(fields[0], 0, 59)
        hours = _parse_field(fields[1], 0, 23)
        days = _parse_field(fields[2], 1, 31)
        months = _parse_field(fields[3], 1, 12)
        weekdays = _parse_field(fields[4], 0, 7, names=_WEEKDAYS)
    except ValueError as exc:
        raise ConfigError(f"invalid cron expression {spec!r}: {exc}") from exc
    weekdays = {0 if day == 7 else day for day in weekdays}

    dom_restricted = fields[2] != "*"
    dow_restricted = fields[4] != "*"

    zone = _zone(tz)
    start = after.astimezone(zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.date()
    limit = day + timedelta(days=366 * 5)
    while day <= limit:
        if day.month in months:
            dow = (day.weekday() + 1) % 7  # Python Monday=0, cron Sunday=0
            dom_ok = day.day in days
            dow_ok = dow in weekdays
            if dom_restricted and dow_restricted:
                day_ok = dom_ok or dow_ok
            elif dom_restricted:
                day_ok = dom_ok
            elif dow_restricted:
                day_ok = dow_ok
            else:
                day_ok = True
            if day_ok:
                for hour in sorted(hours):
                    for minute in sorted(minutes):
                        candidate = datetime(
                            day.year, day.month, day.day, hour, minute, tzinfo=zone
                        )
                        if candidate >= start:
                            return candidate.astimezone(timezone.utc)
        day += timedelta(days=1)
    raise ConfigError(f"cron expression never fires within 5 years: {spec!r}")


def next_fire(spec: dict, after: datetime) -> datetime:
    if spec.get("every"):
        return after.astimezone(timezone.utc) + parse_every(spec["every"])
    if spec.get("cron"):
        return cron_next(spec["cron"], after, spec.get("tz"))
    raise ConfigError(f"schedule needs 'cron' or 'every': {spec!r}")


def window_for(org: Org, location: str | None):
    """The window that gates ``location``; ``None`` means always open."""
    if not location:
        return None
    return org.locations.get(location)


def in_scope(spec: dict, location: str | None) -> bool:
    """A schedule with ``location`` only fires on that site's supervisor.

    The committed org.json is shared by every host, so a catch-up tick that
    belongs to the office must not run at home as well.
    """
    wanted = spec.get("location")
    if not wanted:
        return True
    return location is None or wanted == location


def slot_allowed(spec: dict, slot: datetime, window, location: str | None = None) -> bool:
    if not in_scope(spec, location):
        return False
    if window is None or spec.get("outside_window"):
        return True
    return window.is_open(slot)


def next_allowed(
    spec: dict, after: datetime, window, location: str | None = None
) -> datetime:
    """Next slot that is in scope and inside the location window.

    Cron entries *skip* out-of-window occurrences (they are wall-clock
    appointments). Interval entries *clamp* to the window open: a 20m tick has
    no reason to wait for 08:20 when 08:00 is available.
    """
    if not in_scope(spec, location):
        raise ConfigError(
            f"schedule {spec.get('id') or spec.get('subject')!r} belongs to"
            f" location {spec.get('location')!r}, not {location!r}"
        )
    candidate = next_fire(spec, after)
    for _ in range(10000):
        if slot_allowed(spec, candidate, window, location):
            return candidate
        if window is None:
            raise ConfigError(f"schedule {spec.get('id')!r} has no rearm path")
        if spec.get("cron"):
            # Rewind a minute so a cron hit exactly at window open is kept.
            candidate = next_fire(spec, window.next_open(candidate) - timedelta(minutes=1))
        else:
            candidate = window.next_open(candidate)
    raise ConfigError(f"schedule cannot find an in-window slot: {spec!r}")


def next_slot(
    spec: dict, slot: datetime, now: datetime, window=None, location: str | None = None
) -> datetime:
    """Advance from the previous slot, skipping any slots missed while late.

    Anchoring on the slot keeps the cadence stable: a tick that runs late does
    not push the whole schedule forward by ``now + interval`` each time.
    """
    candidate = next_allowed(spec, slot, window, location)
    for _ in range(10000):
        if candidate > now:
            return candidate
        candidate = next_allowed(spec, candidate, window, location)
    raise ConfigError(f"schedule cannot advance past {db.iso(now)}: {spec!r}")


def seed(
    conn: sqlite3.Connection,
    org: Org,
    now: datetime | None = None,
    location: str | None = None,
) -> None:
    now_dt = now or db.utcnow()
    window = window_for(org, location)
    peak_window = getattr(org, "peak_window", None)

    def _arm(spec: dict, after: datetime) -> tuple[str | None, dict | None]:
        try:
            slot = next_allowed(spec, after, window, location)
        except ConfigError:
            if not in_scope(spec, location):
                return None, None
            raise
        slot, deferral = defer_for_peak(spec, slot, peak_window)
        return db.iso(slot), deferral

    configured: set[str] = set()
    for spec in org.schedules:
        sid = spec.get("id") or schedule_id(spec)
        configured.add(sid)
        existing = conn.execute("SELECT * FROM schedules WHERE id = ?", (sid,)).fetchone()
        enabled = bool(spec.get("enabled", True)) and in_scope(spec, location)
        spec_json = db.dumps(spec)
        if existing is None:
            next_run, deferral = _arm(spec, now_dt) if enabled else (None, None)
            conn.execute(
                """
                INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at, deferred_json)
                VALUES (?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    sid, spec["agent"], spec_json, next_run,
                    1 if enabled else 0, db.iso(),
                    db.dumps(deferral) if deferral else None,
                ),
            )
        else:
            old_spec = db.loads(existing["spec_json"], {}) or {}
            timing_changed = any(
                old_spec.get(field) != spec.get(field) for field in ("every", "cron", "tz")
            )
            next_run = existing["next_run"]
            deferral = db.loads(existing["deferred_json"], {}) if "deferred_json" in existing.keys() else {}
            if not enabled:
                next_run = None
                deferral = None
            elif next_run is None or timing_changed:
                next_run, deferral = _arm(spec, now_dt)
            elif not slot_allowed(spec, db.parse_iso(next_run), window, location):
                # The window moved (or was added) since this row was armed.
                next_run, deferral = _arm(spec, now_dt)
            elif not deferral and enabled:
                # A peak window may have been added since this row was armed.
                _, deferral = defer_for_peak(spec, db.parse_iso(next_run), peak_window)
                if deferral:
                    next_run = deferral["deferred_to"]
            conn.execute(
                "UPDATE schedules SET agent = ?, spec_json = ?, enabled = ?, next_run = ?, updated_at = ?, deferred_json = ? WHERE id = ?",
                (
                    spec["agent"], spec_json, 1 if enabled else 0, next_run, db.iso(),
                    db.dumps(deferral) if deferral else None, sid,
                ),
            )
    # org.json is the source of truth. A schedule removed or re-keyed by a
    # config change is disabled rather than left to keep firing.
    if configured:
        placeholders = ", ".join("?" for _ in configured)
        conn.execute(
            f"UPDATE schedules SET enabled = 0, next_run = NULL, updated_at = ? "
            f"WHERE enabled = 1 AND id NOT IN ({placeholders})",
            (db.iso(), *sorted(configured)),
        )
    else:
        conn.execute(
            "UPDATE schedules SET enabled = 0, next_run = NULL, updated_at = ? WHERE enabled = 1",
            (db.iso(),),
        )


def due(conn: sqlite3.Connection, now: datetime | None = None) -> list[sqlite3.Row]:
    now_ts = db.iso(now)
    return conn.execute(
        "SELECT * FROM schedules WHERE enabled = 1 AND next_run IS NOT NULL AND next_run <= ? ORDER BY next_run",
        (now_ts,),
    ).fetchall()


def _run_guard(spec: dict, settings: Settings) -> tuple[bool, dict]:
    """Run a cheap shell precheck before spending an agent run.

    Exit 0 means "there is work"; any other result skips the tick. Guards are
    trusted org.json commands and run on the host, not inside an agent sandbox.
    """
    command = (spec.get("guard") or "").strip()
    if not command:
        return True, {}
    timeout = settings.get_int("AGENTS_GUARD_TIMEOUT", 60)
    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=settings.home,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=settings.subprocess_env({"AGENTS_GUARD": "1"}),
        )
    except Exception as exc:
        return False, {"guard": command, "error": str(exc)}
    detail = {
        "guard": command,
        "exit": completed.returncode,
        "stdout": (completed.stdout or "").strip()[-500:],
        "stderr": (completed.stderr or "").strip()[-500:],
    }
    return completed.returncode == 0, detail


#: Zero-LLM jobs run off the supervisor loop and get killed at this deadline.
#: Kept below the shortest 15m canary cadence so a wedged job cannot erase a slot.
DEFAULT_JOB_TIMEOUT_SECONDS = 600
JOB_KILL_GRACE_SECONDS = 10.0
#: Per-job deadline overrides (seconds), used instead of the global default.
#: The metrics-v2 shadow canary dual-computes two full 7-day snapshots over the
#: multi-GB runtime DB (~6s idle). During the 2026-12-27T06:15-07:25Z host/DB
#: contention it took 596-644s, past the 600s default, so the supervisor killed
#: every slot before it appended its row (06:00:42Z..07:25:17Z gap). 840s covers
#: that observed slowdown and still expires before the next 15m (900s) slot.
JOB_TIMEOUTS: dict[str, float] = {
    metrics_shadow.JOB_NAME: 840.0,
}
JOB_ERROR_TAIL_CHARS = 800


def run_job(
    job: str,
    conn: sqlite3.Connection,
    org: Org,
    settings: Settings,
    now: datetime | None = None,
    mailbox: Mailbox | None = None,
) -> dict:
    """Dispatch one zero-LLM scheduler job by name."""
    if job == worktree_lifecycle.JOB_NAME:
        return worktree_lifecycle.run(conn, org, settings, now=now)
    if job == dead_settle.JOB_NAME:
        return dead_settle.run(conn, org, settings, now=now, mailbox=mailbox)
    if job == panel_hygiene.JOB_NAME:
        return panel_hygiene.run(conn, org, settings, now=now)
    if job == panel_shadow.JOB_NAME:
        return panel_shadow.run(conn, org, settings, now=now)
    if job == metrics_shadow.JOB_NAME:
        return metrics_shadow.run(conn, org, settings, now=now)
    if job == corpus_refresh.JOB_NAME:
        return corpus_refresh.run(conn, org, settings, now=now)
    if job == branch_hygiene.JOB_NAME:
        return branch_hygiene.run(conn, org, settings, now=now)
    if job == track4_onweek.JOB_NAME:
        return track4_onweek.run(conn, org, settings, now=now)
    if job == "public-sync":
        from . import public_sync

        return public_sync.run_job(conn, org, settings, now=now)
    return maintenance.run(conn, org, settings, now=now)


class BackgroundJobs:
    """Run zero-LLM scheduled jobs in detached subprocesses.

    The supervisor loop must never block on a metrics snapshot or a worktree
    purge: each job gets its own process group, SQLite connection and deadline.
    ``submit`` returns as soon as the child is spawned; ``reap`` records its
    exit and kills anything past its deadline (SIGTERM then SIGKILL after a
    short grace). Jobs run under their own session so a kill takes their
    git/gh children too. A job's combined output is mirrored to
    ``runtime/logs/scheduler-jobs.log`` and, on a non-zero exit or timeout, the
    tail is surfaced in ``schedule.error``/``schedule.timeout`` and the
    supervisor log instead of leaving only an exit code.
    """

    def __init__(
        self,
        settings: Settings,
        location: str | None = None,
        *,
        timeout: float | None = None,
        grace: float | None = None,
        job_timeouts: dict[str, float] | None = None,
    ) -> None:
        self.settings = settings
        self.location = location
        configured = settings.get_int("AGENTS_SCHED_JOB_TIMEOUT", DEFAULT_JOB_TIMEOUT_SECONDS)
        self.timeout = float(timeout if timeout is not None else max(1, configured))
        # An explicit timeout= (tests) applies to every job; production uses the
        # global default plus the per-job overrides (e.g. the metrics canary).
        self.job_timeouts: dict[str, float] = (
            {} if timeout is not None else dict(JOB_TIMEOUTS)
        )
        if job_timeouts:
            self.job_timeouts.update({str(k): float(v) for k, v in job_timeouts.items()})
        configured_grace = settings.get_int(
            "AGENTS_SCHED_JOB_KILL_GRACE", int(JOB_KILL_GRACE_SECONDS)
        )
        self.grace = float(grace if grace is not None else max(0, configured_grace))
        self._running: dict[str, dict] = {}
        self._lock = threading.Lock()

    def timeout_for(self, job: str) -> float:
        """Deadline in seconds for ``job`` (per-job override or global default)."""
        override = self.job_timeouts.get(job)
        return float(override) if override is not None else self.timeout

    @staticmethod
    def _log_token(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "")).strip("._")[:80] or "job"

    def _slot_log_path(self, job: str, schedule_id: str) -> Path:
        log_dir = Path(self.settings.logs_dir) / "scheduler-jobs"
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir / f"{self._log_token(schedule_id)}-{self._log_token(job)}.log"

    def _surface_log(self, entry: dict, *, failed: bool) -> str:
        """Mirror a finished job's new output to scheduler-jobs.log; return tail."""
        path = entry.get("log_path")
        offset = int(entry.get("log_offset") or 0)
        if path is None:
            return ""
        try:
            with Path(path).open("rb") as handle:
                handle.seek(offset)
                delta = handle.read(1 << 20)
        except OSError:
            delta = b""
        if delta:
            shared = Path(self.settings.logs_dir) / "scheduler-jobs.log"
            try:
                with shared.open("ab") as handle:
                    handle.write(delta)
                    if not delta.endswith(b"\n"):
                        handle.write(b"\n")
            except OSError:
                pass
        if not failed or not delta:
            return ""
        text = delta.decode("utf-8", "replace").strip()
        return text[-JOB_ERROR_TAIL_CHARS:]

    def _command(self, job: str, schedule_id: str, slot: str, now_dt: datetime) -> list[str]:
        return [
            sys.executable,
            "-m",
            "agentsctl.scheduler_job",
            "--home",
            str(self.settings.home),
            "--job",
            job,
            "--schedule-id",
            schedule_id,
            "--slot",
            slot or "",
            "--now",
            db.iso(now_dt),
        ]

    def _env(self) -> dict[str, str]:
        env = self.settings.subprocess_env({"AGENTS_HOME": str(self.settings.home)})
        system_dir = str(Path(__file__).resolve().parents[1])
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            system_dir + (os.pathsep + existing if existing else "")
        )
        # Flush partial output before a deadline kill so the error tail is real.
        env["PYTHONUNBUFFERED"] = "1"
        return env

    @staticmethod
    def _signal_group(pid: int, sig: int) -> None:
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = None
        if pgid is not None and pgid != os.getpgid(0):
            try:
                os.killpg(pgid, sig)
                return
            except OSError:
                pass
        try:
            os.kill(pid, sig)
        except OSError:
            pass

    def _terminate(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        self._signal_group(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + max(0.0, self.grace)
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            self._signal_group(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def submit(
        self,
        job: str,
        schedule_id: str,
        slot: str,
        now_dt: datetime | None = None,
        *,
        requeue: dict | None = None,
    ) -> dict:
        """Spawn ``job`` unless the same schedule is still running.

        ``requeue`` carries the schedule row state from before ``fire_due``
        advanced it, so ``stop()`` can restore the due slot if this job is
        terminated while still in flight.
        """
        with self._lock:
            existing = self._running.get(schedule_id)
            if existing is not None:
                if existing["proc"].poll() is None:
                    return {
                        "job": job,
                        "schedule_id": schedule_id,
                        "busy": True,
                        "pid": existing["proc"].pid,
                    }
                self._running.pop(schedule_id, None)
        now_dt = now_dt or db.utcnow()
        timeout = self.timeout_for(job)
        log_path = self._slot_log_path(job, schedule_id)
        try:
            log_offset = log_path.stat().st_size
        except OSError:
            log_offset = 0
        with log_path.open("ab") as handle:
            proc = subprocess.Popen(
                self._command(job, schedule_id, slot, now_dt),
                cwd=str(self.settings.home),
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        started = time.monotonic()
        entry = {
            "proc": proc,
            "job": job,
            "schedule_id": schedule_id,
            "slot": slot,
            "started_at": started,
            "deadline": started + timeout,
            "timeout": timeout,
            "log_path": log_path,
            "log_offset": log_offset,
            "requeue": dict(requeue) if requeue else None,
        }
        with self._lock:
            self._running[schedule_id] = entry
        return {
            "job": job,
            "schedule_id": schedule_id,
            "async": True,
            "pid": proc.pid,
            "timeout_seconds": timeout,
        }

    def reap(self, conn: sqlite3.Connection) -> list[dict]:
        """Audit finished jobs and kill any that outlived their deadline."""
        now = time.monotonic()
        events: list[dict] = []
        with self._lock:
            items = list(self._running.items())
        for schedule_id, entry in items:
            proc = entry["proc"]
            elapsed = round(now - entry["started_at"], 1)
            code = proc.poll()
            if code is not None:
                with self._lock:
                    self._running.pop(schedule_id, None)
                tail = self._surface_log(entry, failed=code != 0)
                if code != 0:
                    detail = {
                        "job": entry["job"],
                        "exit": code,
                        "elapsed_seconds": elapsed,
                    }
                    if tail:
                        detail["error_tail"] = tail
                    db.audit(conn, "scheduler", "schedule.error", schedule_id, detail)
                    print(
                        f"[{db.iso()}] scheduler job {entry['job']} ({schedule_id})"
                        f" exited {code} after {elapsed}s"
                        + (f": {tail.splitlines()[-1]}" if tail else ""),
                        file=sys.stderr,
                    )
                    events.append({"schedule_id": schedule_id, **detail})
                continue
            if now < entry["deadline"]:
                continue
            self._terminate(proc)
            with self._lock:
                self._running.pop(schedule_id, None)
            tail = self._surface_log(entry, failed=True)
            detail = {
                "job": entry["job"],
                "timeout_seconds": entry["timeout"],
                "elapsed_seconds": elapsed,
            }
            if tail:
                detail["error_tail"] = tail
            db.audit(conn, "scheduler", "schedule.timeout", schedule_id, detail)
            print(
                f"[{db.iso()}] scheduler job {entry['job']} ({schedule_id}) timed out"
                f" after {elapsed}s (deadline {entry['timeout']:.0f}s); killed"
                + (f": {tail.splitlines()[-1]}" if tail else ""),
                file=sys.stderr,
            )
            events.append({"schedule_id": schedule_id, **detail})
        return events

    def active(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "schedule_id": entry["schedule_id"],
                    "job": entry["job"],
                    "pid": entry["proc"].pid,
                    "elapsed_seconds": round(
                        time.monotonic() - entry["started_at"], 1
                    ),
                }
                for entry in self._running.values()
            ]

    def stop(self) -> None:
        """Terminate every in-flight job (called when the supervisor stops).

        A job killed mid-run had already had its schedule row advanced past the
        due slot by ``fire_due``; arm that slot back (next_run, last_run and
        deferred_json) so the next supervisor boot retries it instead of
        dropping the row. Completed jobs are left alone.
        """
        with self._lock:
            items = list(self._running.items())
            self._running.clear()
        terminated: list[dict] = []
        for _, entry in items:
            was_running = False
            try:
                was_running = entry["proc"].poll() is None
                self._terminate(entry["proc"])
            except Exception:
                pass
            try:
                self._surface_log(entry, failed=False)
            except Exception:
                pass
            if was_running:
                terminated.append(entry)
        self._requeue_terminated(terminated)

    def _requeue_terminated(self, entries: list[dict]) -> None:
        if not entries:
            return
        db_path = Path(self.settings.db_path)
        if not db_path.exists():
            return
        try:
            conn = db.connect(db_path)
        except Exception:
            return
        try:
            for entry in entries:
                try:
                    self._requeue_slot(conn, entry)
                except Exception:
                    pass
        finally:
            conn.close()

    @staticmethod
    def _requeue_slot(conn: sqlite3.Connection, entry: dict) -> bool:
        schedule_id = entry.get("schedule_id")
        slot = entry.get("slot")
        if not schedule_id or not slot:
            return False
        requeue = entry.get("requeue") or {}
        row = conn.execute(
            "SELECT * FROM schedules WHERE id = ?", (schedule_id,)
        ).fetchone()
        if row is None or not row["enabled"]:
            return False
        if row["last_run"] != slot:
            return False
        keys = set(row.keys())
        has_deferred = "deferred_json" in keys
        current_deferred = row["deferred_json"] if has_deferred else None
        if (
            "advanced_next_run" in requeue
            and row["next_run"] != requeue["advanced_next_run"]
        ):
            return False
        if (
            "advanced_deferred_json" in requeue
            and has_deferred
            and current_deferred != requeue["advanced_deferred_json"]
        ):
            return False
        previous_last_run = requeue.get("last_run", row["last_run"])
        previous_deferred = (
            requeue["deferred_json"] if "deferred_json" in requeue else current_deferred
        )
        if has_deferred:
            cur = conn.execute(
                "UPDATE schedules SET last_run = ?, next_run = ?, updated_at = ?, deferred_json = ?"
                " WHERE id = ? AND enabled = 1 AND last_run = ? AND next_run IS ?"
                " AND deferred_json IS ?",
                (
                    previous_last_run,
                    slot,
                    db.iso(),
                    previous_deferred,
                    schedule_id,
                    slot,
                    row["next_run"],
                    current_deferred,
                ),
            )
        else:
            cur = conn.execute(
                "UPDATE schedules SET last_run = ?, next_run = ?, updated_at = ?"
                " WHERE id = ? AND enabled = 1 AND last_run = ? AND next_run IS ?",
                (
                    previous_last_run,
                    slot,
                    db.iso(),
                    schedule_id,
                    slot,
                    row["next_run"],
                ),
            )
        if cur.rowcount <= 0:
            return False
        db.audit(
            conn,
            "scheduler",
            "schedule.requeued",
            schedule_id,
            {
                "job": entry.get("job"),
                "slot": slot,
                "reason": "supervisor_stop",
                "previous_next_run": row["next_run"],
            },
        )
        return True


def _call_job_runner(job_runner, job, schedule_id, slot, now_dt, requeue):
    """Call a zero-LLM job runner, passing requeue state when it accepts it."""
    try:
        params = inspect.signature(job_runner).parameters.values()
        accepts = any(
            param.name == "requeue" or param.kind is inspect.Parameter.VAR_KEYWORD
            for param in params
        )
    except (TypeError, ValueError):
        accepts = False
    if accepts:
        return job_runner(job, schedule_id, slot, now_dt, requeue=requeue)
    return job_runner(job, schedule_id, slot, now_dt)


def fire_due(
    conn: sqlite3.Connection,
    org: Org,
    settings: Settings,
    mailbox: Mailbox | None = None,
    now: datetime | None = None,
    location: str | None = None,
    *,
    job_runner=None,
) -> list[str]:
    fired: list[str] = []
    now_dt = now or db.utcnow()
    window = window_for(org, location)
    peak_window = getattr(org, "peak_window", None)
    for row in due(conn, now_dt):
        spec = db.loads(row["spec_json"], {}) or {}
        slot = row["next_run"]
        armed_deferral = (
            db.loads(row["deferred_json"], {}) if "deferred_json" in row.keys() else {}
        ) or {}
        deferred_from = (
            armed_deferral.get("slot")
            if armed_deferral.get("deferred_to") == slot
            else None
        )
        agent = spec.get("agent") or row["agent"]
        if not in_scope(spec, location):
            conn.execute(
                "UPDATE schedules SET enabled = 0, next_run = NULL, updated_at = ? WHERE id = ?",
                (db.iso(), row["id"]),
            )
            continue
        if not slot_allowed(spec, db.parse_iso(slot), window, location):
            # The window closed after this slot was armed (or a window was just
            # added). Park the tick at the next open slot; it is not a failure.
            try:
                next_run = next_allowed(spec, now_dt, window, location)
            except ConfigError as exc:
                db.audit(conn, "scheduler", "schedule.invalid", row["id"], {"error": str(exc)})
                conn.execute(
                    "UPDATE schedules SET enabled = 0, updated_at = ? WHERE id = ?",
                    (db.iso(), row["id"]),
                )
                continue
            next_run, deferral = defer_for_peak(spec, next_run, peak_window)
            conn.execute(
                "UPDATE schedules SET last_run = ?, next_run = ?, updated_at = ?, deferred_json = ? WHERE id = ?",
                (
                    slot, db.iso(next_run), db.iso(),
                    db.dumps(deferral) if deferral else None, row["id"],
                ),
            )
            db.audit(
                conn,
                "scheduler",
                "schedule.parked",
                row["id"],
                {"slot": slot, "next_run": db.iso(next_run), "location": location},
            )
            continue
        ok, guard_detail = _run_guard(spec, settings)
        if not ok:
            try:
                next_run = next_slot(spec, db.parse_iso(slot), now_dt, window, location)
            except ConfigError as exc:
                db.audit(conn, "scheduler", "schedule.invalid", row["id"], {"error": str(exc)})
                conn.execute(
                    "UPDATE schedules SET enabled = 0, updated_at = ? WHERE id = ?",
                    (db.iso(), row["id"]),
                )
                continue
            next_run, deferral = defer_for_peak(spec, next_run, peak_window)
            conn.execute(
                "UPDATE schedules SET last_run = ?, next_run = ?, updated_at = ?, deferred_json = ? WHERE id = ?",
                (
                    slot, db.iso(next_run), db.iso(),
                    db.dumps(deferral) if deferral else None, row["id"],
                ),
            )
            db.audit(conn, "scheduler", "schedule.skipped", row["id"], guard_detail)
            continue
        # Advance and persist the next slot BEFORE running the job or enqueueing.
        # A slow zero-LLM job must not leave next_run in the past (the next tick
        # would then skip/fan out missed slots when the loop unblocks). Anchor on
        # the injected clock (not the wall clock) so a late tick advances from
        # the slot deterministically and tests can control time.
        previous_last_run = row["last_run"]
        previous_deferred_json = (
            row["deferred_json"] if "deferred_json" in row.keys() else None
        )
        deferral = None
        try:
            next_run = next_slot(spec, db.parse_iso(slot), now_dt, window, location)
            next_run, deferral = defer_for_peak(spec, next_run, peak_window)
        except ConfigError as exc:
            db.audit(conn, "scheduler", "schedule.invalid", row["id"], {"error": str(exc)})
            conn.execute("UPDATE schedules SET enabled = 0, updated_at = ? WHERE id = ?", (db.iso(), row["id"]))
            next_run = None
        advanced_next_run = db.iso(next_run) if next_run else None
        advanced_deferred_json = db.dumps(deferral) if deferral else None
        conn.execute(
            "UPDATE schedules SET last_run = ?, next_run = ?, updated_at = ?, deferred_json = ? WHERE id = ?",
            (
                slot, advanced_next_run, db.iso(),
                advanced_deferred_json, row["id"],
            ),
        )
        if deferral:
            db.audit(conn, "scheduler", "schedule.deferred", row["id"], deferral)
        if spec.get("job"):
            # Zero-LLM scheduled job: no message, no agent run.
            job = str(spec.get("job") or "")
            requeue = {
                "last_run": previous_last_run,
                "deferred_json": previous_deferred_json,
                "advanced_next_run": advanced_next_run,
                "advanced_deferred_json": advanced_deferred_json,
            }
            try:
                if job_runner is not None:
                    detail = _call_job_runner(
                        job_runner, job, row["id"], slot, now_dt, requeue
                    )
                    if (detail or {}).get("busy"):
                        # Same schedule still running: this due slot was not
                        # started, so keep it armed for the next loop tick
                        # instead of consuming it (a late/contended 840s job
                        # can overlap the next 15m slot and drop its row).
                        conn.execute(
                            "UPDATE schedules SET last_run = ?, next_run = ?, updated_at = ?, deferred_json = ? WHERE id = ?",
                            (
                                row["last_run"],
                                slot,
                                db.iso(),
                                row["deferred_json"] if "deferred_json" in row.keys() else None,
                                row["id"],
                            ),
                        )
                    db.audit(
                        conn,
                        "scheduler",
                        "schedule.job.dispatch",
                        row["id"],
                        {"job": job, **(detail or {})},
                    )
                else:
                    detail = run_job(
                        job, conn, org, settings, now=now_dt, mailbox=mailbox
                    )
                    db.audit(conn, "scheduler", "schedule.job", row["id"], {"job": job, **detail})
            except Exception as exc:  # a bad job must not stop the loop
                db.audit(conn, "scheduler", "schedule.error", row["id"], {"error": str(exc)})
            message_id = None
        elif (cross_site := _externally_owned_tick(org, spec, location, now_dt)) is not None:
            # A checkout owned by another site must not spend a local agent run
            # on deliverable work.
            db.audit(
                conn,
                "scheduler",
                "schedule.redirected",
                row["id"],
                {"project": spec.get("project"), "owner": cross_site.owner},
            )
            message_id = None
        else:
            refs: dict = {"schedule_id": row["id"]}
            if spec.get("acceptance_command"):
                # SI-084: the runner executes it before accepting a done result.
                refs["acceptance_command"] = spec["acceptance_command"]
            if spec.get("outside_window"):
                refs["outside_window"] = True
            if deferred_from:
                refs["deferred_by_window"] = True
                refs["deferred_from"] = deferred_from
            try:
                envelope = Envelope.from_dict(
                    {
                        "to": agent,
                        "from": "scheduler",
                        "type": spec.get("type", "task"),
                        "subject": spec.get("subject") or f"scheduled tick for {agent}",
                        "body": spec.get("body") or "",
                        "project": spec.get("project"),
                        "priority": spec.get("priority", "normal"),
                        "idempotency_key": f"{row['id']}:{slot}",
                        "expects_reply": bool(spec.get("expects_reply", False)),
                        "refs": refs,
                    }
                )
                message_id = enqueue(conn, envelope, mailbox, org=org)
            except Exception as exc:  # a bad schedule must not stop the loop
                db.audit(conn, "scheduler", "schedule.error", row["id"], {"error": str(exc)})
                message_id = None
        if message_id:
            fired.append(message_id)
    return fired


def plan(org: Org, location: str | None, now: datetime | None = None) -> dict:
    """Projected schedule state for one site, without touching the database.

    ``agentsctl schedules --location office`` uses this as the dry-run view: it
    answers "what would the office supervisor fire next?" from the committed
    config, even when run from home.
    """
    now_dt = now or db.utcnow()
    window = window_for(org, location)
    open_now = window is None or window.is_open(now_dt)
    rows: list[dict] = []
    for spec in org.schedules:
        sid = spec.get("id") or schedule_id(spec)
        item = {
            "id": sid,
            "agent": spec.get("agent"),
            "subject": spec.get("subject"),
            "location": spec.get("location"),
            "outside_window": bool(spec.get("outside_window")),
            "enabled": bool(spec.get("enabled", True)),
            "next_run": None,
            "state": "disabled",
        }
        if not in_scope(spec, location):
            item["state"] = "other-location"
        elif not item["enabled"]:
            item["state"] = "disabled"
        else:
            try:
                nxt = next_allowed(spec, now_dt, window, location)
            except ConfigError as exc:
                item["state"] = "invalid"
                item["error"] = str(exc)
            else:
                item["next_run"] = db.iso(nxt)
                item["state"] = "scheduled"
                planned, deferral = defer_for_peak(
                    spec, nxt, getattr(org, "peak_window", None)
                )
                if deferral:
                    item["next_run"] = db.iso(planned)
                    item["deferred_by_window"] = True
                    item["deferred_from"] = deferral["slot"]
        rows.append(item)
    return {
        "location": location,
        "window": window.describe() if window else {"always_on": True, "tz": "UTC"},
        "open": open_now,
        "next_open": None
        if open_now or window is None
        else db.iso(window.next_open(now_dt)),
        "schedules": rows,
    }
