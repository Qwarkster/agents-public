"""The supervisor: the only always-on process.

Loop: reap expired leases -> fire schedules -> dispatch queued messages.
Agents run one message at a time and at most ``AGENTS_MAX_PARALLEL`` run at once.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from . import acp_pool, canary_slot, checkout_guard, cleanup as cleanup_store, db, email_intake, external, gates, inbox, join, location, low_power, memory as memory_store, notifier, outbox, pause, restart as restart_mod, restart_resume, retention, runner, schedule_store, scheduler, selfcheck, stop_policy
from .config import Org, Settings
from .inbox import Mailbox

try:
    import fcntl
except ImportError:  # non-POSIX: lock degrades to a no-op
    fcntl = None


def _run_tree_alive(proc) -> bool:
    """True when a run's wrapper or any member of its process group is alive.

    Job runs lead their own process group (start_new_session); the node
    wrapper can exit before its native child. A restart forced-stopped after
    restart_grace must not report the run stopped while that child still holds
    the session lock, or the next supervisor resumes a live session.
    """
    if proc.poll() is None:
        return True
    try:
        own = os.getpgid(0)
    except OSError:
        return False
    if proc.pid == own:
        return False
    try:
        os.killpg(proc.pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def finalize_stopped_runs(
    settings, causes: dict[int, str], *, mailbox=None, restart: bool = False
) -> int:
    """Close out runs the stop ladder signalled, so no row stays ``running``.

    A SIGKILLed runner never reaches its own finalizer; without this the run
    row (and its message) would sit ``running`` until the lease reaper caught
    it, i.e. past the 2x-lease bound SI-071 sets. The run is closed with its
    ``stop_cause`` and a ``result.json`` naming it is written; the message goes
    through the normal retry/dead-letter policy. A genuine failure is
    ``status='failed'``; with ``restart=True`` (a queued supervisor restart,
    not an external stop) the run is marked ``status='restarted'`` with
    ``stop_cause='restart'`` and the ``result.json`` checkpoint carries the same
    marker.

    With ``restart=True`` the message instead returns to ``queued`` without
    burning an attempt and with its session id and checkpoint preserved, so the
    new supervisor resumes the same task in the same session.
    """
    if not causes:
        return 0
    try:
        conn = db.connect(settings.db_path)
    except Exception:
        return 0
    closed = 0
    try:
        for pid, cause in causes.items():
            rows = conn.execute(
                "SELECT id, message_id FROM runs WHERE pid = ? AND status = 'running'", (pid,)
            ).fetchall()
            for row in rows:
                exit_code = 137 if cause == stop_policy.EXTERNAL_SIGKILL else 143
                run_status = "restarted" if restart else "failed"
                run_stop_cause = stop_policy.RESTART if restart else cause
                error = (
                    f"supervisor stopped run for restart: {cause}"
                    if restart
                    else f"supervisor stopped run: {cause}"
                )
                conn.execute(
                    "UPDATE runs SET status = ?, exit_code = ?, stop_cause = ?,"
                    " error = COALESCE(NULLIF(error, ''), ?), ended_at = ?, heartbeat_at = ?"
                    " WHERE id = ?",
                    (run_status, exit_code, run_stop_cause, error, db.iso(), db.iso(), row["id"]),
                )
                try:
                    runner.record_stop_result(
                        row["id"],
                        settings.out_dir / row["id"],
                        run_stop_cause,
                        cause="supervisor_restart" if restart else "supervisor_stop",
                        status=run_status,
                    )
                    if restart:
                        payload = runner._read_result_json(
                            settings.out_dir / row["id"] / "result.json"
                        )
                        if isinstance(payload, dict) and runner.result_is_checkpoint(payload):
                            conn.execute(
                                "UPDATE runs SET result_json = ? WHERE id = ?",
                                (db.dumps(payload), row["id"]),
                            )
                except Exception:
                    pass
                message = conn.execute(
                    "SELECT * FROM messages WHERE id = ? AND state IN ('claimed', 'running')",
                    (row["message_id"],),
                ).fetchone()
                if message is not None:
                    if restart:
                        out_dir = settings.out_dir / row["id"]
                        checkpoint, _agent_written, checkpoint_path = (
                            restart_resume.capture_checkpoint(
                                settings,
                                result_path=out_dir / "result.json",
                                out_dir=out_dir,
                                run_id=row["id"],
                                session_id=message["session_id"],
                                fallback_text=runner.live_checkpoint_text(row["id"]),
                            )
                        )
                        restart_resume.record_checkpoint(
                            conn,
                            message_id=message["id"],
                            run_id=row["id"],
                            agent=message["recipient"],
                            session_id=message["session_id"],
                            checkpoint=checkpoint,
                            checkpoint_path=checkpoint_path,
                            agent_written=True,
                            reason="restart stop fallback",
                        )
                        if restart_resume.requeue_for_restart(
                            conn,
                            message_id=message["id"],
                            session_id=message["session_id"],
                            reason="restart stop fallback",
                            checkpoint_path=checkpoint_path,
                            run_id=row["id"],
                            agent=message["recipient"],
                        ):
                            closed += 1
                            continue
                        current = conn.execute(
                            "SELECT state FROM messages WHERE id = ?", (message["id"],)
                        ).fetchone()
                        if current is not None and current["state"] not in ("claimed", "running"):
                            # The runner thread requeued/parked the message for
                            # this restart first; never fail it as a stop race.
                            closed += 1
                            continue
                    inbox.fail(conn, message, error, mailbox=mailbox)
                closed += 1
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    return closed


class Supervisor:
    def __init__(self, settings: Settings, org: Org):
        self.settings = settings
        self.org = org
        self.mailbox = Mailbox(settings.mail_dir)
        self._stop = threading.Event()
        self.started_at = db.iso()
        self._lock = threading.Lock()
        self._busy: set[str] = set()
        self._active = 0
        # Fair dispatch: least-recently-served agent first (see _dispatch_order).
        self._last_served: dict[str, int] = {}
        self._serve_seq = 0
        self._futures: set[Future] = set()
        self._procs: dict[int, subprocess.Popen] = {}
        self._last_email_poll = 0.0
        self._email_retry_at = 0.0
        self._last_outbox_drain = 0.0
        # monotonic time of the last worktree-cleanup queue drain
        self._worktree_drain_at = 0.0
        self._org_mtime: tuple[float | None, float | None] | None = None
        # Raw text of the org document currently in force. A shrinking reload
        # (clobbered registry) snapshots this before the smaller org wins.
        self._org_document: str | None = None
        # monotonic time of the last periodic post-restart self-check
        self._selfcheck_at = 0.0
        # set when the startup pass found no tick yet; the report is stale
        # (tick pending) until the first loop iteration stamps one
        self._selfcheck_pending_tick = False
        # set when a queued restart must be followed by a detached respawn
        # (process backend); cmd_daemon spawns it after releasing the lock
        self.respawn_requested = False
        # Zero-LLM scheduled jobs run off the main loop in their own processes.
        self._jobs: scheduler.BackgroundJobs | None = None
        # Periodic self-check runs in a daemon thread so a slow probe (git or a
        # contended DB) cannot stall the loop.
        self._selfcheck_thread: threading.Thread | None = None
        # True while this supervisor is stopping FOR a queued restart, so the
        # stop path parks active messages as restart-resumable instead of
        # failing them; cleared is never needed (the process exits).
        self._restarting = False
        self._restart_checkpointed_at: float | None = None
        # When this supervisor first observed the pending request while runs
        # were active; the drain grace is measured from here, not from the
        # request file's wall-clock age across a boot/deferral.
        self._restart_observed_at: float | None = None
        self._restart_request_key: str | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, settings.max_parallel), thread_name_prefix="agent-run"
        )
        self.acp_pool = acp_pool.AcpPool(settings)
        # SI-071: one SIGTERM, a grace window strictly shorter than the lease,
        # then SIGKILL. The window is org config / env, never a constant.
        self.stop_policy = stop_policy.config_for(settings)
        try:
            self.location_name = location.load(settings).name
        except location.LocationError:
            self.location_name = location.DEFAULT_LOCATION

    # -- lifecycle -------------------------------------------------------
    @contextlib.contextmanager
    def lock(self):
        """Single-supervisor lock. Prevents two dispatchers double-spending."""
        if fcntl is None:
            yield True
            return
        self.settings.ensure_dirs()
        path = self.settings.runtime_dir / "supervisor.lock"
        # "a+" so a contender never truncates the holder's pid before flock fails.
        handle = path.open("a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def bootstrap(self):
        # Runs inherit this checkout's HEAD, so refuse a drifted branch before a
        # single message executes against stale code. A clean leftover branch is
        # repaired first: raising here without that repair made systemd restart
        # forever while ``_verify_startup`` never got the chance to self-heal.
        try:
            checkout_guard.assert_on_main(self.settings)
            repair = None
        except checkout_guard.CheckoutDriftError as exc:
            repair = checkout_guard.recover(self.settings)
            if not repair.get("recovered"):
                reason = repair.get("reason") or "no safe remediation available"
                # systemd respawns on every crash; one deduped mail per incident
                # plus agentsctl-watchdog.timer (host-side repair/rollback) are
                # the operator's signals while the loop is down.
                notifier.alert_once(
                    self.settings,
                    "bootstrap-checkout-drift",
                    "supervisor cannot start: shared checkout will not repair",
                    f"bootstrap refused to start:\n{exc}\nrepair skipped: {reason}\n\n"
                    "agentsctl.service respawns, so this repeats each attempt. "
                    f"Fix: git -C {self.settings.home} status && ./agentsctl health --fix",
                    direct=True,
                )
                raise checkout_guard.CheckoutDriftError(
                    f"{exc}\nBootstrap checkout repair skipped: {reason}"
                ) from exc
            print(
                f"[{db.iso()}] bootstrap checkout repair: {', '.join(repair['actions'])}",
                file=sys.stderr,
            )
            checkout_guard.assert_on_main(self.settings, fetch=False)
        self.settings.ensure_dirs()
        restart_mod.write_process_state(self.settings)
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        if repair:
            db.audit(conn, "supervisor", "checkout.repaired", None, repair)
        db.register_agents(conn, self.org, self.settings.home)
        db.register_projects(conn, self.org)
        scheduler.seed(conn, self.org, location=self.location_name)
        conn.execute("UPDATE agents SET state = 'idle' WHERE state != 'idle'")
        self._org_mtime = self._org_config_mtime()
        self._org_document = self._read_org_document()
        self._write_inforce_org_snapshot()
        return conn

    def _org_config_mtime(self) -> tuple[float | None, float | None]:
        try:
            config_mtime = self.settings.org_config_path.stat().st_mtime
        except OSError:
            config_mtime = None
        try:
            store_mtime = schedule_store.store_path(
                self.settings.org_config_path
            ).stat().st_mtime
        except OSError:
            store_mtime = None
        return config_mtime, store_mtime

    def _read_org_document(self) -> str | None:
        try:
            return self.settings.org_config_path.read_text(encoding="utf-8")
        except OSError:
            return None

    def _write_inforce_org_snapshot(self) -> Path | None:
        """Persist the org config in force for zero-LLM job children.

        Job children import the running supervisor's release build (via
        PYTHONPATH) but read org.json from the shared checkout. When an update
        advances the checkout ahead of the running build, a new schema key
        makes the child's Org.load fail and consumes its slot (2026-12-29
        15:00Z metrics_v2 gap). The snapshot carries the document in force
        with the in-force schedules inline, so the child can fall back to a
        config that matches its build.
        """
        if not self._org_document:
            return None
        try:
            data = json.loads(self._org_document)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        data["schedules"] = self.org.schedules
        path = self.settings.inforce_org_config_path
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            os.chmod(tmp, 0o600)
            # Never replace the last good snapshot with one this build cannot load.
            Org.load(tmp)
            os.replace(tmp, path)
        except Exception as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            print(
                f"[{db.iso()}] error: could not write in-force org snapshot {path}: {exc}",
                file=sys.stderr,
            )
            return None
        return path

    def _snapshot_before_shrink(self, document: str) -> Path | None:
        """Write the last good registry beside it before a shrinking reload.

        A clobbered registry (the 36-byte ops-only stub) looks like a roster
        edit to the reload path, and by the time we notice, the file on disk is
        already the damaged version. The snapshot turns that into a one-command
        restore. Mode 600, atomic, and never overwrites an existing snapshot.
        """
        registry = self.settings.org_config_path
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup = registry.with_name(f"{registry.name}.pre-shrink-{stamp}")
        suffix = 1
        while backup.exists():
            backup = registry.with_name(f"{registry.name}.pre-shrink-{stamp}-{suffix}")
            suffix += 1
        try:
            registry.parent.mkdir(parents=True, exist_ok=True)
            tmp = backup.with_name(backup.name + ".tmp")
            tmp.write_text(document, encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, backup)
            return backup
        except OSError as exc:
            print(
                f"[{db.iso()}] error: could not write pre-shrink snapshot beside {registry}: {exc}",
                file=sys.stderr,
            )
            return None

    def reload_org_if_changed(self, conn) -> bool:
        """Re-read org.json when it changes, so added agents need no restart.

        The web panel already re-reads the file per request; the supervisor used
        to keep its startup copy forever, so an inbox message addressed to a
        newly registered agent sat queued with no dispatcher. New schedules are
        reconciled here too. An invalid edit is logged and the last good org is
        kept, so a typo cannot stop the whole org.
        """
        mtime = self._org_config_mtime()
        if mtime[0] is None or mtime == self._org_mtime:
            return False
        self._org_mtime = mtime
        document = self._read_org_document()
        try:
            org = Org.load(self.settings.org_config_path)
        except Exception as exc:
            print(f"[{db.iso()}] org config reload failed: {exc}", file=sys.stderr)
            try:
                db.audit(conn, "supervisor", "org.reload.error", None, {"error": str(exc)})
            except Exception:
                pass
            return False
        previous = set(self.org.agents)
        removed = sorted(previous - set(org.agents))
        backup: Path | None = None
        if removed:
            if self._org_document:
                backup = self._snapshot_before_shrink(self._org_document)
            print(
                f"[{db.iso()}] error: org config reload would drop agents "
                f"({len(previous)} -> {len(org.agents)}), removing {','.join(removed)}; "
                f"pre-shrink snapshot saved to {backup or 'FAILED: no snapshot written'}",
                file=sys.stderr,
            )
        self.org = org
        self._org_document = document
        self._write_inforce_org_snapshot()
        db.register_agents(conn, org, self.settings.home)
        db.register_projects(conn, org)
        scheduler.seed(conn, org, location=self.location_name)
        added = sorted(set(org.agents) - previous)
        print(
            f"[{db.iso()}] org config reloaded: {len(org.agents)} agents"
            + (f", added={','.join(added)}" if added else "")
            + (f", removed={','.join(removed)}" if removed else ""),
            file=sys.stderr,
        )
        if removed:
            db.audit(
                conn,
                "supervisor",
                "org.reload.shrunk",
                None,
                {
                    "before": sorted(previous),
                    "after": sorted(org.agents),
                    "removed": removed,
                    "backup": str(backup) if backup else None,
                },
            )
        db.audit(
            conn,
            "supervisor",
            "org.reload",
            None,
            {
                "agents": sorted(org.agents),
                "added": added,
                "removed": removed,
                "schedules": len(org.schedules),
                "pre_shrink_backup": str(backup) if backup else None,
            },
        )
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._jobs is not None:
            # Terminates in-flight zero-LLM jobs and arms their due slots back
            # in ``schedules`` so the next boot's fire_due retries them.
            self._jobs.stop()
        with self._lock:
            procs = list(self._procs.values())
        restart_context = self._restarting or (
            restart_mod.pending(self.settings) is not None
        )
        stop_status = "restarted" if restart_context else "failed"
        stop_cause = stop_policy.RESTART if restart_context else stop_policy.EXTERNAL_SIGTERM
        stop_label = "supervisor_restart" if restart_context else "supervisor_stop"
        if procs:
            # SI-070/SI-071: leave a parseable result naming the cause before
            # any signal lands; escalation rewrites only the killed runs.
            try:
                runner.checkpoint_active_runs(
                    stop_label, stop_cause=stop_cause, status=stop_status
                )
            except Exception:
                pass
        causes = stop_policy.graceful_stop(
            procs,
            self.stop_policy.grace_seconds,
            signal_fn=runner.terminate_process,
            alive_fn=_run_tree_alive,
        )
        for pid, cause in causes.items():
            if cause != stop_policy.EXTERNAL_SIGKILL:
                continue
            for run_id in self._run_ids_for_pid(pid):
                try:
                    runner.record_stop_result(
                        run_id,
                        self.settings.out_dir / run_id,
                        stop_cause,
                        cause=stop_label,
                        status=stop_status,
                    )
                except Exception:
                    pass
        finalize_stopped_runs(
            self.settings,
            causes,
            mailbox=self.mailbox,
            restart=restart_context,
        )
        self.acp_pool.close()

    def close(self) -> None:
        if self._jobs is not None:
            # Same slot restore as stop(): any job still in flight at teardown
            # had its schedule row advanced and must be retried next boot.
            self._jobs.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.acp_pool.close()

    # -- dispatch --------------------------------------------------------
    def _capacity(self) -> int:
        """Dispatch cap for this tick: the operator's Active Agents count.

        0 means no dispatch: ``_slots`` clamps to 0 and ``dispatch`` stops
        claiming while queued work holds.
        """
        try:
            return low_power.effective_cap(
                self.settings,
                getattr(self.org, "peak_window", None),
                enabled=low_power.enabled(self.org),
                default_percentage=low_power.default_percentage(self.org),
                default_agents=low_power.default_agents(
                    self.org, self.settings.max_parallel
                ),
            )
        except Exception:  # pragma: no cover - never starve the queue on state I/O
            return self.settings.max_parallel

    def _claimable_depth(
        self, conn, agent: str, park_from: set[str] | None = None
    ) -> int:
        """Count queued messages this agent could claim right now.

        Mirrors the claimability filter in :func:`inbox.claim` without mutating
        state: due, ungated, non-``chain_apply`` rows, excluding parked periodic
        ticks. One indexed COUNT per eligible agent per dispatch pass.
        """
        now_ts = db.iso()
        parked = sorted(park_from or ())
        park_sql = ""
        params: list = [agent, now_ts]
        if parked:
            placeholders = ", ".join("?" for _ in parked)
            park_sql = (
                f" AND NOT (sender IN ({placeholders})"
                " AND COALESCE(json_extract(refs_json, '$.outside_window'), 0) != 1)"
            )
            params.extend(parked)
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS n FROM messages
            WHERE recipient = ? AND state = 'queued'
              AND (not_before IS NULL OR not_before <= ?)
              AND (
                    COALESCE(json_array_length(refs_json, '$.depends_on'), 0) = 0
                    OR json_extract(refs_json, '$.gate_released_at') IS NOT NULL
                  )
              AND json_extract(refs_json, '$.chain_apply') IS NULL
              {park_sql}
            """,
            tuple(params),
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def _dispatch_order(
        self, conn=None, park_from: set[str] | None = None
    ) -> list:
        """Eligible agents by longest claimable queue, then least-recently-served.

        Deep queues must drain rather than advance one item per fair turn (pm
        piled up 22 queued while round-robin served everyone evenly). Config
        order remains the final tie-break via stable sort, and LRU still
        rotates equal-depth queues so no agent starves. Busy agents are skipped
        both for counting and dispatch.

        ``main`` is the intake agent: when it has claimable work it takes the
        next available slot ahead of any deeper queue, so user mail is not
        stuck behind a backlog. This preemption is per dispatch pass; when
        ``main`` is busy or empty the normal ranking governs everyone.
        """
        with self._lock:
            served = dict(self._last_served)
            busy = set(self._busy)
        agents = self.org.enabled_agents()
        depths: dict[str, int] = {}
        if conn is not None:
            for agent in agents:
                if agent.name in busy:
                    continue
                depths[agent.name] = self._claimable_depth(
                    conn, agent.name, park_from
                )
        ordered = sorted(
            agents,
            key=lambda agent: (
                -depths.get(agent.name, 0),
                served.get(agent.name, -1),
            ),
        )
        if "main" not in busy and depths.get("main", 0) > 0:
            ordered.sort(key=lambda agent: 0 if agent.name == "main" else 1)
        return ordered

    def _slots(self) -> int:
        with self._lock:
            return max(0, self._capacity() - self._active)

    def _register_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs[proc.pid] = proc

    def _unregister_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.pop(proc.pid, None)

    def _run_ids_for_pid(self, pid: int) -> list[str]:
        try:
            conn = db.connect(self.settings.db_path)
        except Exception:
            return []
        try:
            return [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM runs WHERE pid = ? AND status = 'running'", (pid,)
                )
            ]
        except Exception:
            return []
        finally:
            conn.close()

    def _run_one(self, message_id: str):
        conn = db.connect(self.settings.db_path)
        proc_holder: dict[str, subprocess.Popen] = {}

        def on_start(proc: subprocess.Popen) -> None:
            proc_holder["proc"] = proc
            self._register_proc(proc)

        try:
            message = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if message is None:
                raise RuntimeError(f"message disappeared: {message_id}")
            return runner.run_message(
                conn=conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
                on_start=on_start,
                acp_pool=self.acp_pool,
            )
        finally:
            if "proc" in proc_holder:
                self._unregister_proc(proc_holder["proc"])
            conn.close()

    def _release_crashed(self, agent_name: str, message_id: str, exc: Exception) -> None:
        """Release a crashed worker's row instead of waiting for its lease.

        The run's heartbeat can outlive the crash and keep renewing the message
        lease until the run deadline, so the row would otherwise stay 'running'
        -- and inflate the running count against the slot budget -- for up to
        ``run_timeout`` after the worker is gone. Requeueing clears the lease,
        makes the lingering renewals no-ops and frees the agent for dispatch.
        """
        try:
            conn = db.connect(self.settings.db_path)
        except Exception as fatal:  # never let cleanup crash the callback
            print(f"[{db.iso()}] {agent_name}: crash cleanup failed: {fatal}", file=sys.stderr)
            return
        try:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None or row["state"] not in {"claimed", "running"}:
                return
            intent = restart_resume.get_intent(conn, message_id)
            if pause.is_pause(intent) and intent.get("state") in pause.ACTIVE_INTENT_STATES:
                run_id = intent.get("run_id") or ""
                out_dir = self.settings.out_dir / run_id
                checkpoint, _agent_written, checkpoint_path = (
                    restart_resume.capture_checkpoint(
                        self.settings,
                        result_path=out_dir / "result.json",
                        out_dir=out_dir,
                        run_id=run_id,
                        session_id=row["session_id"],
                        fallback_text=pause.RESUME_DEFAULT_TEXT,
                    )
                )
                parked = pause.park(
                    conn,
                    message_id=message_id,
                    run_id=run_id,
                    agent=row["recipient"],
                    session_id=row["session_id"],
                    checkpoint=checkpoint,
                    checkpoint_path=checkpoint_path,
                    reason=intent.get("reason") or pause.PAUSE_REASON,
                    requested_at=intent.get("requested_at"),
                    summary=str(checkpoint.get("summary") or "paused; worker crashed"),
                )
                state = "paused" if parked is not None else "unchanged"
            elif restart_resume.is_active(intent):
                now_ts = db.iso()
                run_ids = [
                    run["id"]
                    for run in conn.execute(
                        "SELECT id FROM runs WHERE message_id = ? AND status = 'running'",
                        (message_id,),
                    )
                ]
                restart_resume.requeue_for_restart(
                    conn,
                    message_id=message_id,
                    session_id=row["session_id"],
                    reason=intent.get("reason") or "restart requested",
                    checkpoint_path=intent.get("checkpoint_path"),
                    run_id=intent.get("run_id"),
                    agent=row["recipient"],
                    requested_at=intent.get("requested_at"),
                )
                conn.execute(
                    "UPDATE runs SET status = 'restarted', stop_cause = ?,"
                    " error = COALESCE(NULLIF(error, ''), ?),"
                    " ended_at = ?, heartbeat_at = COALESCE(heartbeat_at, ?)"
                    " WHERE message_id = ? AND status = 'running'",
                    (
                        stop_policy.RESTART,
                        f"worker crashed during supervisor restart: {exc}",
                        now_ts,
                        now_ts,
                        message_id,
                    ),
                )
                for run_id in run_ids:
                    try:
                        runner.record_stop_result(
                            run_id,
                            self.settings.out_dir / run_id,
                            stop_policy.RESTART,
                            cause="restart_worker_crash",
                            status="restarted",
                        )
                        payload = runner._read_result_json(
                            self.settings.out_dir / run_id / "result.json"
                        )
                        if isinstance(payload, dict) and runner.result_is_checkpoint(payload):
                            conn.execute(
                                "UPDATE runs SET result_json = ? WHERE id = ?",
                                (db.dumps(payload), run_id),
                            )
                    except Exception:
                        pass
                state = "queued"
            else:
                now_ts = db.iso()
                # A crashed worker may have left its child alive; never resume
                # that session on requeue (SessionInUseError). A fresh session
                # under the same message is the only safe retry.
                conn.execute(
                    "UPDATE messages SET session_id = NULL, updated_at = ? WHERE id = ?",
                    (now_ts, message_id),
                )
                db.audit(
                    conn,
                    "supervisor",
                    "session.reset",
                    message_id,
                    {
                        "reason": "worker crashed; starting fresh",
                        "error": str(exc),
                        "session": row["session_id"],
                        "action": "fresh",
                        "message_id": message_id,
                    },
                )
                # The worker future is done: close its run row now instead of
                # leaving it 'running' for the stale-heartbeat reaper.
                conn.execute(
                    "UPDATE runs SET status = 'failed',"
                    " error = COALESCE(NULLIF(error, ''), ?),"
                    " ended_at = ?, heartbeat_at = COALESCE(heartbeat_at, ?)"
                    " WHERE message_id = ? AND status = 'running'",
                    (f"worker crashed: {exc}", now_ts, now_ts, message_id),
                )
                state = inbox.fail(conn, row, f"worker crashed: {exc}", mailbox=self.mailbox)
            print(f"[{db.iso()}] {agent_name}: crashed -> {state} ({message_id})", file=sys.stderr)
        except Exception as fatal:
            print(f"[{db.iso()}] {agent_name}: crash cleanup failed: {fatal}", file=sys.stderr)
        finally:
            conn.close()

    def _on_done(self, future: Future, agent_name: str, message_id: str) -> None:
        with self._lock:
            self._busy.discard(agent_name)
            self._active = max(0, self._active - 1)
            self._futures.discard(future)
        try:
            outcome = future.result()
        except Exception as exc:  # a crashed worker must not kill the loop
            print(f"[{db.iso()}] {agent_name}: worker crashed: {exc}", file=sys.stderr)
            self._release_crashed(agent_name, message_id, exc)
        else:
            print(
                f"[{db.iso()}] {agent_name}: {outcome.status} -> {outcome.message_state} ({outcome.run_id})",
                file=sys.stderr,
            )

    def asleep(self) -> bool:
        """True when this site's business-hours window is closed."""
        window = self.org.locations.get(self.location_name)
        return window is not None and not window.is_open(db.utcnow())

    def _has_blocker_work(self, conn) -> bool:
        """True when queued non-scheduler work is runnable (not gate-stranded).

        Human policy 2026-12-15 (office.assigned-work-outside-window): assigned
        or on-demand work is a blocker and may run outside the office window;
        periodic scheduler ticks may still park. If every queued row is a
        parked periodic tick, the site stays asleep instead of waking for it.
        Gate-stranded rows are not runnable until their blockers resolve.
        """
        rows = conn.execute(
            "SELECT id, state, refs_json, sender FROM messages WHERE state = 'queued'"
        ).fetchall()
        if not rows:
            return False
        stranded = {item["id"] for item in gates.deadlocked(conn)}
        for row in rows:
            if row["id"] in stranded:
                continue
            refs = db.loads(row["refs_json"], {}) or {}
            if row["sender"] == "scheduler" and not refs.get("outside_window"):
                continue
            if refs.get("depends_on") and not refs.get("gate_released_at"):
                # Still gated on an unresolved dependency; sweep_gates inside
                # claim may release it, but it is not runnable work right now.
                continue
            return True
        return False

    def dispatch(self, conn) -> int:
        if restart_mod.pending(self.settings) is not None:
            return 0
        dispatched = 0
        # Outside the window, periodic scheduler ticks stay queued ("parked")
        # instead of spending tokens. Inbound/on-demand work still runs, and a
        # catch-up tick is explicitly exempt via refs.outside_window. Human
        # policy 2026-12-15: an awake site also claims its parked ticks so an
        # assigned blocker is never delayed by leaving agents idle; only a site
        # with no runnable non-scheduler work stays asleep.
        asleep = self.asleep()
        if asleep and self._has_blocker_work(conn):
            asleep = False
        park_from = {"scheduler"} if asleep else None
        while not self._stop.is_set() and self._slots() > 0:
            if restart_mod.pending(self.settings) is not None:
                break
            claimed_any = False
            for agent in self._dispatch_order(conn, park_from=park_from):
                if self._slots() <= 0:
                    break
                if restart_mod.pending(self.settings) is not None:
                    break
                with self._lock:
                    if agent.name in self._busy:
                        continue
                message = inbox.claim(
                    conn, agent.name, self.settings.lease_seconds, park_from=park_from
                )
                if message is None:
                    continue
                with self._lock:
                    self._busy.add(agent.name)
                    self._active += 1
                    self._serve_seq += 1
                    self._last_served[agent.name] = self._serve_seq
                future = self._executor.submit(self._run_one, message["id"])
                future.add_done_callback(
                    lambda fut, name=agent.name, mid=message["id"]: self._on_done(fut, name, mid)
                )
                with self._lock:
                    self._futures.add(future)
                dispatched += 1
                claimed_any = True
            if not claimed_any:
                break
        return dispatched

    def _wait_idle(self) -> None:
        while True:
            with self._lock:
                active = self._active
            if active == 0:
                return
            time.sleep(0.2)

    def _drain_web_request(self, conn) -> None:
        """Restart the panel on request, even while agent runs are in flight.

        A panel restart never touches agent runs, so gating it on ``_active``
        starved queued requests behind any long run: the panel kept serving a
        stale build for as long as a single slot stayed busy.
        """
        web_reason = restart_mod.take_web_request(self.settings)
        if web_reason is None:
            return
        try:
            result = restart_mod.ensure_web(self.settings)
        except Exception as exc:  # never let a panel failure stop the daemon
            result = {"web": f"failed:{exc}"}
        print(
            f"[{db.iso()}] panel restart requested (panel only; supervisor untouched) "
            f"({web_reason or 'no reason'}); {result.get('web')}",
            file=sys.stderr,
        )
        try:
            db.audit(conn, "supervisor", "web.restart", None, {"reason": web_reason, **result})
        except Exception:
            pass

    def _audit_restart(self, conn, detail: dict, age: float | None, *, forced: str | None = None) -> None:
        unit = restart_mod.managed_unit(os.getpid())
        try:
            db.audit(
                conn,
                "supervisor",
                "supervisor.restart",
                None,
                {
                    "reason": detail["reason"],
                    "requested_by": detail["requested_by"],
                    "asks": detail["ask_count"],
                    "pid": os.getpid(),
                    "backend": "systemd" if unit else "process",
                    "unit": unit,
                    "pending_s": round(age, 1) if age is not None else None,
                    "forced": forced,
                },
            )
        except Exception:
            pass

    def _restart_if_requested(self, conn) -> bool:
        """Stop dispatch for a queued restart and restart promptly.

        A pending request pauses all new claims immediately (``dispatch`` also
        checks it). In-flight runs watch the request themselves, receive a
        mid-run notice, write a checkpoint and end their turn; the request is
        consumed as soon as no run is active, then the daemon exits (systemd or
        the detached replacement respawns it).

        The wait is bounded, never indefinite: after
        ``stop_policy.restart_grace_seconds`` (or shortly after every active
        run has checkpointed, ``restart_finish_grace_seconds``) the existing
        graceful SIGTERM ladder stops whatever is still running, and the
        interrupted messages resume in the same session from their checkpoint
        after boot. Returns True while dispatch must stay paused because a
        request is still pending.
        """
        guarded = canary_slot.in_guarded_window()
        if not guarded:
            self._drain_web_request(conn)
        pending = restart_mod.pending(self.settings)
        if pending is None:
            self._restart_checkpointed_at = None
            self._restart_observed_at = None
            self._restart_request_key = None
            return False
        if guarded:
            window = canary_slot.guarded_window_at()
            marker = canary_slot.iso(window[0]) if window else ""
            if getattr(self, "_slot_defer_marker", None) != marker:
                self._slot_defer_marker = marker
                until = canary_slot.iso(window[1]) if window else ""
                print(
                    f"[{db.iso()}] restart deferred by gate-day canary slot guard until {until}",
                    file=sys.stderr,
                )
            with self._lock:
                active = self._active
            if active:
                try:
                    restart_resume.ensure_live_intents(conn, self.settings, pending)
                except Exception:
                    pass
            # Grace must not expire while the guard defers the restart.
            self._restart_observed_at = None
            self._restart_checkpointed_at = None
            return True
        self._slot_defer_marker = None
        with self._lock:
            active = self._active
        request_key = str(pending.get("requested_at") or "")
        if self._restart_request_key != request_key:
            self._restart_request_key = request_key
            self._restart_observed_at = None
            self._restart_checkpointed_at = None
        if self._restart_observed_at is None:
            self._restart_observed_at = time.time()
        if active:
            try:
                restart_resume.ensure_live_intents(conn, self.settings, pending)
            except Exception:
                pass
            now = time.time()
            grace = stop_policy.restart_grace_seconds(self.settings)
            requested = restart_mod._iso_to_epoch(pending.get("requested_at") or "")
            observed = self._restart_observed_at
            # Grace is measured from when this supervisor started draining the
            # request: a request left pending across a boot, a guard deferral
            # or a coalesced ask must not burn its window before runs are told.
            started = max(requested, observed) if requested is not None else observed
            deadline = started + grace
            forced_reason: str | None = None
            if now >= deadline:
                forced_reason = f"restart grace {grace}s elapsed"
            else:
                ready, live = restart_resume.all_checkpointed(
                    conn, pending.get("requested_at")
                )
                if ready and live:
                    if self._restart_checkpointed_at is None:
                        self._restart_checkpointed_at = time.monotonic()
                    finish_grace = stop_policy.restart_finish_grace_seconds(self.settings)
                    elapsed = time.monotonic() - self._restart_checkpointed_at
                    if elapsed >= finish_grace:
                        forced_reason = (
                            f"all {live} run(s) checkpointed; finish grace "
                            f"{finish_grace}s elapsed"
                        )
                else:
                    self._restart_checkpointed_at = None
            if forced_reason is None:
                return True
            detail = restart_mod.take_request_detail(self.settings)
            if detail is None:
                return False
            reason = detail["log_text"]
            age = pending["age_s"]
            waited = f"; pending {age:.0f}s" if age is not None else ""
            if not restart_mod.managed_unit(os.getpid()):
                self.respawn_requested = True
            print(
                f"[{db.iso()}] restart requested ({reason or 'no reason'}); "
                f"pid={os.getpid()} build={restart_mod.build_id(self.settings)}; "
                f"stopping {active} active run(s): {forced_reason}{waited}",
                file=sys.stderr,
            )
            self._audit_restart(conn, detail, age, forced=forced_reason)
            self._restarting = True
            self.stop()
            return True
        detail = restart_mod.take_request_detail(self.settings)
        if detail is None:
            return False
        reason = detail["log_text"]
        unit = restart_mod.managed_unit(os.getpid())
        if unit:
            # systemd owns the process here (Restart=always), so a plain exit
            # is enough; spawning here would race the unit's own respawn.
            action = f"exiting; {unit} will respawn"
        else:
            # bare process backend: nobody else will start us again
            self.respawn_requested = True
            action = "respawning a detached replacement after drain"
        age = pending["age_s"]
        waited = f"; pending {age:.0f}s" if age is not None else ""
        print(
            f"[{db.iso()}] restart requested ({reason or 'no reason'}); "
            f"pid={os.getpid()} build={restart_mod.build_id(self.settings)}; {action}{waited}",
            file=sys.stderr,
        )
        self._audit_restart(conn, detail, age)
        self._restart_checkpointed_at = None
        self._restarting = True
        self.stop()
        return True

    # -- post-restart verification ---------------------------------------
    def _verify_startup(self, conn) -> None:
        """Assert the whole stack came back and repair the safe cases.

        Runs once after a restart. A failure is announced loudly (stderr plus
        the supervisor journal) but does not kill the daemon: scheduling keeps
        working while the panel, checkout or queue shout for a human. A drifted
        checkout with code changes still raises earlier in ``bootstrap``.
        """
        if self.settings.get_int("AGENTS_STARTUP_SELFCHECK", 1) <= 0:
            return
        # A fresh process has not completed a loop iteration, so no tick.json
        # exists yet. Treat that as pending, then re-check after the first tick
        # lands so the persisted report does not stay stale.
        self._selfcheck_pending_tick = not selfcheck.has_tick(self.settings)
        report = selfcheck.verify(self.settings, conn=conn, fix=True, startup=True)
        self._selfcheck_at = time.monotonic()
        if not report["ok"]:
            print(
                f"[{db.iso()}] startup self-check FAILED: {len(report['failures'])} "
                "check(s) unhealthy; see runtime/logs/selfcheck.log",
                file=sys.stderr,
            )

    def _restamp_after_first_tick(self, conn) -> None:
        """Re-run the self-check once the first tick has been stamped.

        The startup pass ignores a missing tick as pending, so its persisted
        report would otherwise show that pending state until the periodic
        re-check. This makes ``runtime/selfcheck.json`` ok=true within the
        first poll interval.
        """
        if not self._selfcheck_pending_tick:
            return
        if not selfcheck.has_tick(self.settings):
            # record_tick has not landed yet; stay pending and try next loop
            return
        self._selfcheck_pending_tick = False
        self._selfcheck_at = time.monotonic()
        selfcheck.verify(self.settings, conn=conn, fix=False)

    def _selfcheck_if_due(self, conn) -> None:
        """Periodic re-check, run off the main loop so probes cannot stall it.

        The probe opens its own connection and writes its own report; a slow
        git call or contended metrics read must never delay scheduler ticks.
        """
        seconds = self.settings.get_int("AGENTS_SELFCHECK_SECONDS", 300)
        if seconds <= 0:
            return
        now = time.monotonic()
        if now - self._selfcheck_at < seconds:
            return
        if self._selfcheck_thread is not None and self._selfcheck_thread.is_alive():
            return
        self._selfcheck_at = now

        def _run() -> None:
            try:
                selfcheck.verify(self.settings, conn=None, fix=False)
            except Exception as exc:  # a broken probe must not kill its thread
                print(f"[{db.iso()}] self-check error: {exc}", file=sys.stderr)

        thread = threading.Thread(
            target=_run, name="selfcheck", daemon=True
        )
        self._selfcheck_thread = thread
        thread.start()

    # -- loops -----------------------------------------------------------
    def _garden_if_due(self, conn) -> dict | None:
        seconds = self.settings.garden_seconds
        if seconds <= 0:
            return None
        row = conn.execute(
            "SELECT MAX(ts) AS last FROM audit WHERE action = 'memory.garden'"
        ).fetchone()
        last = row["last"] if row is not None else None
        if last:
            try:
                elapsed = (db.utcnow() - db.parse_iso(last)).total_seconds()
            except ValueError:
                elapsed = seconds
            if elapsed < seconds:
                return None
        profiles = {
            agent.name: agent.profile_dir(self.settings.home)
            for agent in self.org.agents.values()
        }
        try:
            report = memory_store.garden(
                conn,
                self.settings.home,
                profiles,
                journal_digest_days=int(
                    (self.org.memory or {}).get("journal_digest_days", 0)
                ),
                journal_rotate_days=int(
                    (self.org.memory or {}).get(
                        "journal_rotate_days", memory_store.JOURNAL_ROTATE_DAYS
                    )
                ),
            )
        except Exception as exc:  # memory maintenance must never stop dispatch
            db.audit(conn, "supervisor", "memory.garden.error", None, {"error": str(exc)})
            return None
        db.audit(conn, "supervisor", "memory.garden", None, report)
        warnings = report.get("warnings") or []
        if warnings:
            kinds = sorted(
                {str(item.get("kind") or "warning") for item in warnings if isinstance(item, dict)}
            )
            lines = []
            for item in warnings:
                if not isinstance(item, dict):
                    continue
                where = item.get("path") or f"{item.get('rows')} rows"
                lines.append(
                    f"{item.get('kind') or 'warning'} {where} > {item.get('limit')}"
                )
            try:
                notifier.alert_once(
                    self.settings,
                    "memory-warnings:" + "|".join(kinds),
                    f"memory garden warnings: {len(warnings)}",
                    "\n".join(lines)
                    + "\n\nRun ./agentsctl health and ./agentsctl memory garden --dry-run",
                    conn=conn,
                )
            except Exception as exc:  # alerting must never stop dispatch
                db.audit(
                    conn,
                    "supervisor",
                    "memory.garden.alert_error",
                    None,
                    {"error": str(exc)},
                )
        return report

    def _prune_if_due(self, conn) -> dict | None:
        days = self.settings.retention_days
        seconds = self.settings.prune_seconds
        if days <= 0 or seconds <= 0:
            return None
        row = conn.execute(
            "SELECT MAX(ts) AS last FROM audit WHERE action = 'retention.prune'"
        ).fetchone()
        last = row["last"] if row is not None else None
        if last:
            try:
                elapsed = (db.utcnow() - db.parse_iso(last)).total_seconds()
            except ValueError:
                elapsed = seconds
            if elapsed < seconds:
                return None
        try:
            report = retention.prune(
                conn,
                self.settings,
                days=days,
                events_days=self.settings.events_retention_days,
                transcripts_days=self.settings.transcripts_retention_days,
            )
        except Exception as exc:  # retention must never stop dispatch
            db.audit(conn, "supervisor", "retention.error", None, {"error": str(exc)})
            return None
        db.audit(conn, "supervisor", "retention.prune", None, report)
        return report

    def _drain_worktree_requests(self, conn) -> dict | None:
        """Perform agent-requested worktree cleanups; only the host can do this.

        Runs are sandboxed and their `.git/worktrees` is read-only, so the
        supervisor (outside the sandbox) drains `runtime/worktree-queue` between
        runs. Any active run (in-memory worker or ``runs.status='running'``)
        defers the drain: the CLI sandbox mounts git worktree metadata and a
        worktree removed mid-run makes bwrap fail to start the preToolUse hook
        (CLI 1.0.129 denies the call when a hook fails to start). Throttled: an
        empty queue is checked at most every 30s.
        """
        if getattr(self, "_active", 0) > 0 or cleanup_store.running_runs(conn) > 0:
            return None
        now_mono = time.monotonic()
        if now_mono < self._worktree_drain_at:
            return None
        self._worktree_drain_at = now_mono + 30
        try:
            queued = cleanup_store.pending(self.settings)
        except Exception as exc:  # the queue must never stop dispatch
            db.audit(conn, "supervisor", "worktree.request.error", None, {"error": str(exc)})
            return None
        if not queued:
            return None
        try:
            report = cleanup_store.drain(self.settings, conn=conn)
        except Exception as exc:
            db.audit(conn, "supervisor", "worktree.request.error", None, {"error": str(exc)})
            return None
        db.audit(
            conn,
            "supervisor",
            "worktree.request.drain",
            None,
            {key: value for key, value in report.items() if key != "items"},
        )
        return report

    def _poll_email_if_due(self, conn) -> dict | None:
        config = email_intake.load_config(self.settings)
        if config is None or config.poll_seconds <= 0:
            return None
        now = time.monotonic()
        if now < self._email_retry_at:
            return None
        if self._last_email_poll and now - self._last_email_poll < config.poll_seconds:
            return None
        self._last_email_poll = now
        try:
            result = email_intake.poll(conn, self.settings, self.org, self.mailbox)
        except Exception as exc:  # mail must never stop dispatch
            self._email_retry_at = now + max(config.poll_seconds, 300)
            db.audit(conn, "supervisor", "email.error", None, {"error": str(exc)})
            return None
        self._email_retry_at = 0.0
        if result.get("scanned"):
            summary = {key: value for key, value in result.items() if key != "items"}
            db.audit(conn, "supervisor", "email.poll", None, summary)
        return result

    def _drain_outbox_if_due(self, conn) -> dict | None:
        """Deliver queued outbound mail. Only the host process has SMTP egress."""
        interval = self.settings.get_int("AGENTS_OUTBOX_DRAIN_SECONDS", 15)
        if interval <= 0:
            return None
        now = time.monotonic()
        if self._last_outbox_drain and now - self._last_outbox_drain < interval:
            return None
        self._last_outbox_drain = now
        try:
            recovered = outbox.recover_stale(conn)
            if recovered["recovered"]:
                db.audit(conn, "supervisor", "outbox.recovered", None, recovered)
            result = outbox.drain(conn, self.settings)
        except Exception as exc:  # mail must never stop dispatch
            db.audit(conn, "supervisor", "outbox.error", None, {"error": str(exc)})
            return None
        if result.get("sent") or result.get("failed"):
            db.audit(conn, "supervisor", "outbox.drain", None, result)
        return result

    def _notify_dead(self, conn, items) -> None:
        """Email a human for dead-lettered messages reaped by the sweeps."""
        for item in items:
            if item["state"] != "dead":
                continue
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (item["id"],)).fetchone()
            if row is None:
                continue
            try:
                runner.queue_dead_notification(
                    conn, self.settings, self.org, row, row["last_error"]
                )
            except Exception as exc:  # notification must not stop reaping
                db.audit(
                    conn,
                    "supervisor",
                    "notification.error",
                    item["id"],
                    {"error": str(exc)},
                )

    def run_once(self, max_rounds: int = 8) -> dict:
        conn = self.bootstrap()
        try:
            self.reload_org_if_changed(conn)
            fired = scheduler.fire_due(
                conn, self.org, self.settings, self.mailbox, location=self.location_name
            )
            reaped = inbox.reap_expired(
                conn, mailbox=self.mailbox,
                lease_seconds=self.settings.lease_seconds,
            )
            self._notify_dead(conn, reaped)
            # External tasks carry a per-task deadline; no accepted task may stay
            # non-terminal past deadline + grace.
            deadline_expired = external.reap_deadlines(conn, mailbox=self.mailbox)
            self._notify_dead(conn, deadline_expired)
            # Resolve before reaping: a terminal child is a result, even when the
            # parent has been parked longer than the deadline.
            resolved = inbox.resolve_waiting(conn, mailbox=self.mailbox)
            waiting_expired = inbox.reap_waiting(
                conn, self.settings.get_int("AGENTS_TEST_DEADLINE", 2700), mailbox=self.mailbox
            )
            self._notify_dead(conn, waiting_expired)
            # Cancel/reap move a child to a terminal state without the runner's
            # finalization hook; sweep any join group that is complete now.
            join_rollups = join.sweep(conn, self.org, self.mailbox)
            stale = runner.reap_stale_runs(conn, self.settings)
            self._garden_if_due(conn)
            self._prune_if_due(conn)
            self._drain_worktree_requests(conn)
            self._poll_email_if_due(conn)
            self._drain_outbox_if_due(conn)
            dispatched = 0
            for _ in range(max_rounds):
                count = self.dispatch(conn)
                dispatched += count
                if count == 0:
                    break
                self._wait_idle()
                if self._stop.is_set():
                    break
            selfcheck.record_tick(self.settings)
            return {
                "dispatched": dispatched,
                "scheduled": len(fired),
                "reaped": len(reaped),
                "stale_runs": stale,
                "waiting_expired": len(waiting_expired),
                "deadline_expired": len(deadline_expired),
                "resolved": len(resolved),
                "join_rollups": len(join_rollups),
                "pending": inbox.pending(conn),
                "counts": inbox.counts(conn),
            }
        finally:
            conn.close()

    def run_forever(self) -> None:
        conn = self.bootstrap()
        try:
            print(
                f"[{db.iso()}] supervisor started: pid={os.getpid()}, "
                f"build={restart_mod.build_id(self.settings)}, {len(self.org.agents)} agents, "
                f"max_parallel={self.settings.max_parallel}, db={self.settings.db_path}",
                file=sys.stderr,
            )
            self._verify_startup(conn)
            pre_boot = runner.reap_pre_boot_runs(conn, self.started_at)
            if pre_boot:
                db.audit(conn, "supervisor", "run.reaped_pre_boot", None, {"runs": pre_boot})
                print(f"[{db.iso()}] reaped {pre_boot} run(s) left over from a previous supervisor", file=sys.stderr)
            resumable = restart_resume.reconcile_on_boot(conn, self.settings, mailbox=self.mailbox)
            if resumable:
                print(
                    f"[{db.iso()}] resuming {len(resumable)} task(s) interrupted by the previous restart",
                    file=sys.stderr,
                )
            if self._jobs is None:
                self._jobs = scheduler.BackgroundJobs(
                    self.settings, location=self.location_name
                )
            while not self._stop.is_set():
                try:
                    self.reload_org_if_changed(conn)
                    self._jobs.reap(conn)
                    scheduler.fire_due(
                        conn,
                        self.org,
                        self.settings,
                        self.mailbox,
                        location=self.location_name,
                        job_runner=self._jobs.submit,
                    )
                    reaped = inbox.reap_expired(
                        conn,
                        mailbox=self.mailbox,
                        lease_seconds=self.settings.lease_seconds,
                    )
                    self._notify_dead(conn, reaped)
                    self._notify_dead(
                        conn, external.reap_deadlines(conn, mailbox=self.mailbox)
                    )
                    inbox.resolve_waiting(conn, mailbox=self.mailbox)
                    expired = inbox.reap_waiting(
                        conn, self.settings.get_int("AGENTS_TEST_DEADLINE", 2700), mailbox=self.mailbox
                    )
                    self._notify_dead(conn, expired)
                    join.sweep(conn, self.org, self.mailbox)
                    runner.reap_stale_runs(conn, self.settings)
                    self._garden_if_due(conn)
                    self._prune_if_due(conn)
                    self._drain_worktree_requests(conn)
                    self._poll_email_if_due(conn)
                    self._drain_outbox_if_due(conn)
                    dispatch_paused = self._restart_if_requested(conn)
                    if self._stop.is_set():
                        break
                    if not dispatch_paused:
                        self.dispatch(conn)
                    selfcheck.record_tick(self.settings)
                    self._restamp_after_first_tick(conn)
                    self._selfcheck_if_due(conn)
                except Exception as exc:  # keep the daemon alive
                    print(f"[{db.iso()}] supervisor loop error: {exc}", file=sys.stderr)
                    try:
                        db.audit(conn, "supervisor", "loop.error", None, {"error": str(exc)})
                    except Exception:
                        pass
                self._stop.wait(self.settings.poll_seconds)
            print(f"[{db.iso()}] supervisor stopping; waiting for running agents", file=sys.stderr)
            self._wait_idle()
        finally:
            conn.close()

    # -- introspection ---------------------------------------------------
    def snapshot(self, conn) -> dict:
        states = {row["name"]: row["state"] for row in conn.execute("SELECT name, state FROM agents")}
        agents = []
        for agent in self.org.agents.values():
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM messages WHERE recipient = ? GROUP BY state",
                (agent.name,),
            ).fetchall()
            agents.append(
                {
                    "name": agent.name,
                    "role": agent.role,
                    "state": states.get(agent.name, "unknown"),
                    "messages": {row["state"]: int(row["n"]) for row in rows},
                }
            )
        return {"agents": agents, "message_counts": inbox.counts(conn), "pending": inbox.pending(conn)}
