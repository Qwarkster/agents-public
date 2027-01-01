"""Host-side crash-loop detection with a bounded rollback.

The supervisor cannot report its own crash loop: ``bootstrap`` runs before the
loop starts and before ``selfcheck`` can announce anything. On 2026-11-30 a
checkout drift blocked bootstrap, systemd restarted the unit 4089 times over
about eleven hours, and the only signal was one deduplicated mail.

This module is meant to run from ``agentsctl-watchdog.timer``: a host-side
``systemd --user`` timer that does not import the activated release (the code
most likely to be broken). It:

1. treats a fresh supervisor tick as healthy and does nothing;
2. detects a crash loop from ``NRestarts`` deltas, a systemd start-limit
   failure, and recent tracebacks in ``supervisor.log``;
3. diagnoses the cause from the log tail;
4. repairs checkout drift with :func:`checkout_guard.recover`, or rolls back to
   the retained previous-good release for an unexplained failure;
5. starts the unit again (``reset-failed`` + ``start`` after a start limit);
6. raises one deduplicated alert per incident.

Rollback is deliberately narrow: only the retained previous-good release, only
when the active release was activated recently, once per cooldown, and never
when the active release is already the release a previous rollback selected.
A crash loop that survives the rollback escalates to a human instead of
ping-ponging between two releases.

Environment:
``AGENTS_WATCHDOG_THRESHOLD``        restarts within the window that count as a loop (3)
``AGENTS_WATCHDOG_WINDOW_S``         sampling window (600)
``AGENTS_WATCHDOG_MIN_UPTIME_S``     an active unit younger than this may be starting (60)
``AGENTS_WATCHDOG_TICK_MAX_S``       a fresh tick is healthy within this age (300)
``AGENTS_WATCHDOG_ROLLBACK_MAX_AGE_S``  only roll back a release activated this recently (21600)
``AGENTS_WATCHDOG_ROLLBACK_COOLDOWN_S`` one rollback per window (1800)
``AGENTS_WATCHDOG_GRACE_S``          wait this long after an action before judging again (120)
``AGENTS_WATCHDOG_DOWN_ALERT_S``     alert when the supervisor stays down without a loop (600)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import checkout_guard, db, deploy, notifier, restart as restart_mod
from .config import Settings, write_json_atomic

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

STATE_FILE = "watchdog.json"
LOCK_FILE = "watchdog.lock"
TICK_FILE = "tick.json"

DEFAULT_THRESHOLD = 3
DEFAULT_WINDOW_S = 600.0
DEFAULT_MIN_UPTIME_S = 60.0
DEFAULT_TICK_MAX_S = 300
DEFAULT_ROLLBACK_MAX_AGE_S = 6 * 60 * 60
DEFAULT_ROLLBACK_COOLDOWN_S = 30 * 60
DEFAULT_GRACE_S = 120.0
# Dead-man's-switch: a supervisor that is down without crash-loop evidence (a
# manual stop, OOM with no restarts, a failed unit under the burst threshold)
# currently produces no alert. After this long without a fresh tick, escalate
# directly over SMTP so it is noticed now, not at the next hourly update tick.
DEFAULT_DOWN_ALERT_S = 600

LOG_TAIL_BYTES = 512 * 1024

# One bootstrap crash prints a "Bootstrap checkout repair skipped" line when the
# checkout guard refuses, and one or two Python tracebacks otherwise. Counting
# the explicit mark plus half the tracebacks keeps the estimate conservative.
BOOTSTRAP_MARKER = "Bootstrap checkout repair skipped:"
TRACEBACK_MARKER = "Traceback (most recent call last):"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        ).timestamp()
    except (TypeError, ValueError):
        return None


def _same_commit(a: str | None, b: str | None) -> bool:
    left = (a or "").strip().lower()
    right = (b or "").strip().lower()
    return bool(left and right) and (left.startswith(right) or right.startswith(left))


def state_path(settings: Settings) -> Path:
    return settings.runtime_dir / STATE_FILE


def load_state(settings: Settings) -> dict:
    try:
        payload = json.loads(state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_state(settings: Settings, state: dict) -> None:
    settings.ensure_dirs()
    write_json_atomic(state_path(settings), state)


def _acquire_lock(settings: Settings) -> tuple[object | None, str | None]:
    if fcntl is None:
        return None, None
    path = settings.runtime_dir / LOCK_FILE
    try:
        handle = path.open("a+", encoding="utf-8")
    except OSError as exc:
        return None, str(exc)
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None, "another watchdog run holds the lock"
    return handle, None


def _release_lock(handle) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def tick_age(settings: Settings) -> float | None:
    try:
        payload = json.loads(
            (settings.runtime_dir / TICK_FILE).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    try:
        return max(0.0, time.time() - float(payload.get("epoch") or 0.0))
    except (TypeError, ValueError):
        return None


def _read_log_tail(settings: Settings, limit: int = LOG_TAIL_BYTES) -> tuple[str, float | None]:
    path = settings.logs_dir / "supervisor.log"
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            raw = handle.read()
        return raw.decode("utf-8", "replace"), path.stat().st_mtime
    except OSError:
        return "", None


TIMESTAMP_LINE = re.compile(r"(?m)^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\]")


def _count_crashes(tail: str) -> int:
    """Crash marks written since the last timestamped lifecycle line.

    Tracebacks carry no timestamp, and the tail keeps the previous incident's
    tracebacks after the log becomes active again. Counting only the segment
    after the newest ``[ISO]`` line stops a healthy restart (which logs
    ``supervisor started``) from inheriting an old crash loop.
    """
    matches = list(TIMESTAMP_LINE.finditer(tail))
    segment = tail[matches[-1].end():] if matches else tail
    explicit = segment.count(BOOTSTRAP_MARKER)
    tracebacks = segment.count(TRACEBACK_MARKER)
    return max(explicit, tracebacks // 2 if tracebacks > 1 else tracebacks)


def _diagnose(tail: str) -> str:
    """Best-effort cause from the crash tail; drives the remediation choice."""
    if (
        "CheckoutDriftError" in tail
        or BOOTSTRAP_MARKER in tail
        or "behind origin/main" in tail
        or "not 'main'" in tail
    ):
        return "checkout-drift"
    if "ModuleNotFoundError" in tail or "ImportError" in tail or "SyntaxError" in tail:
        return "bad-release"
    if "ConfigError" in tail or "invalid config" in tail:
        return "config"
    return "unknown"


def _monotonic() -> float:
    try:
        return time.clock_gettime(time.CLOCK_MONOTONIC)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return time.monotonic()


def unit_status(settings: Settings) -> dict | None:
    """systemd's view of the supervisor unit, or ``None`` without systemd."""
    scope = restart_mod.unit_scope(restart_mod.UNIT)
    if scope is None:
        return None
    properties = (
        "NRestarts",
        "ActiveState",
        "SubState",
        "Result",
        "ActiveEnterTimestampMonotonic",
    )
    try:
        completed = subprocess.run(
            [*scope, "show", restart_mod.UNIT, f"--property={','.join(properties)}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"scope": scope, "error": str(exc)}
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        return {"scope": scope, "error": detail or "systemctl show failed"}
    values: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        key, _, value = line.partition("=")
        if key:
            values[key] = value
    try:
        nrestarts = int(values.get("NRestarts") or 0)
    except ValueError:
        nrestarts = 0
    try:
        entered = int(values.get("ActiveEnterTimestampMonotonic") or 0) / 1_000_000
    except ValueError:
        entered = 0.0
    uptime = _monotonic() - entered if entered > 0 else None
    return {
        "scope": scope,
        "nrestarts": nrestarts,
        "active_state": values.get("ActiveState") or "",
        "sub_state": values.get("SubState") or "",
        "result": values.get("Result") or "",
        "uptime_s": uptime,
    }


def _prune_samples(raw, now: float, window: float) -> list[list[float]]:
    samples: list[list[float]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            stamp = float(item[0])
            restarts = int(item[1])
        except (TypeError, ValueError):
            continue
        if now - stamp <= window:
            samples.append([stamp, restarts])
    return samples


def _restart_delta(samples: list[list[float]]) -> int:
    """Largest restart-count increase within the sample window.

    ``NRestarts`` resets on a manual restart, so a decrease starts a new
    baseline instead of producing a negative delta.
    """
    if len(samples) < 2:
        return 0
    base = samples[0][1]
    largest = 0
    for _, restarts in samples[1:]:
        if restarts < base:
            base = restarts
            largest = 0
        else:
            largest = max(largest, restarts - base)
    return largest


def detect(
    settings: Settings,
    *,
    threshold: int = DEFAULT_THRESHOLD,
    window: float = DEFAULT_WINDOW_S,
    min_uptime: float = DEFAULT_MIN_UPTIME_S,
    tick_max: int = DEFAULT_TICK_MAX_S,
) -> dict:
    """Read-only crash-loop verdict for the supervisor unit."""
    now = time.time()
    describe = restart_mod.describe(settings)
    age = tick_age(settings)
    unit = unit_status(settings)
    tail, log_mtime = _read_log_tail(settings)
    log_recent = log_mtime is not None and (now - log_mtime) <= window
    crashes = _count_crashes(tail) if log_recent else 0
    state = load_state(settings)
    samples = _prune_samples(state.get("samples"), now, window)
    if unit is not None and unit.get("nrestarts") is not None:
        samples.append([now, unit["nrestarts"]])
    delta = _restart_delta(samples)

    healthy = bool(describe.get("running") is True) and age is not None and age <= tick_max
    failed = bool(unit and unit.get("active_state") == "failed")
    start_limit = bool(unit and unit.get("result") == "start-limit-hit")
    # systemd reports Result=exit-code, not start-limit-hit, after it gives up
    # with "Start request repeated too quickly". Once the log ages out and
    # NRestarts stops rising, the delta evidence disappears even though the
    # unit is still parked in the start-limit failure. A failed unit with a
    # cumulative restart count over the threshold is that state.
    try:
        nrestarts = int((unit or {}).get("nrestarts") or 0)
    except (TypeError, ValueError):
        nrestarts = 0
    starting = bool(
        unit
        and describe.get("running") is True
        and not start_limit
        and unit.get("active_state") in {"active", "activating", "reloading"}
        and unit.get("uptime_s") is not None
        and unit["uptime_s"] < min_uptime
        and crashes < threshold
    )
    if healthy:
        verdict = "healthy"
    elif starting:
        # A manual/deploy restart is not a loop even when the sample window
        # still contains older restarts and the first tick has not landed yet.
        verdict = "starting"
    elif start_limit or (
        failed and (delta >= threshold or crashes >= threshold or nrestarts >= threshold)
    ):
        verdict = "crashloop"
    elif delta >= threshold or crashes >= threshold:
        verdict = "crashloop"
    else:
        verdict = "down"

    return {
        "state": verdict,
        "cause": _diagnose(tail if (log_recent or verdict == "crashloop") else ""),
        "now": now,
        "tick_age_s": age,
        "describe": describe,
        "unit": unit,
        "log_mtime": log_mtime,
        "log_recent": log_recent,
        "crash_markers": crashes,
        "restart_delta": delta,
        "samples": samples,
    }


def _rollback_plan(
    settings: Settings, state: dict, report: dict, *, max_age: float, cooldown: float
) -> tuple[str | None, str | None]:
    target, error = deploy.rollback_target(settings)
    if error:
        return None, error
    active = deploy.active_release(settings)
    cycle = state.get("rollback_cycle")
    if isinstance(cycle, dict) and active and _same_commit(active, cycle.get("to")):
        return None, (
            "already rolled back to this release; a second rollback would only "
            "ping-pong between releases"
        )
    last = state.get("last_action")
    if isinstance(last, dict) and last.get("kind") == "rollback":
        at = last.get("at")
        try:
            at = float(at)
        except (TypeError, ValueError):
            at = 0.0
        if at and report["now"] - at < cooldown:
            return None, (
                f"a rollback ran {int(report['now'] - at)}s ago; waiting out "
                f"the {int(cooldown)}s cooldown before another"
            )
    activated = _parse_iso(str(deploy.load_state(settings).get("updated_at") or ""))
    if activated is not None and report["now"] - activated > max_age:
        return None, (
            "the active release was activated "
            f"{int((report['now'] - activated) / 60)}m ago (> {int(max_age / 60)}m); "
            "the loop is more likely environmental than a bad release"
        )
    return target, None


def _ensure_running(settings: Settings, unit: dict | None) -> dict:
    """Start the supervisor after a repair/rollback, clearing a start limit."""
    if unit and unit.get("scope"):
        if unit.get("active_state") in {"active", "activating", "reloading"}:
            return {"attempted": False, "ok": True, "detail": "unit already active"}
        scope = unit["scope"]
        reset = subprocess.run(
            [*scope, "reset-failed", restart_mod.UNIT],
            capture_output=True,
            text=True,
            timeout=15,
        )
        completed = subprocess.run(
            [*scope, "start", restart_mod.UNIT],
            capture_output=True,
            text=True,
            timeout=30,
        )
        detail = (completed.stderr or completed.stdout).strip()
        return {
            "attempted": True,
            "ok": completed.returncode == 0,
            "backend": "systemd",
            "reset_failed_exit": reset.returncode,
            "start_exit": completed.returncode,
            "detail": detail or "started",
        }
    try:
        if restart_mod.describe(settings).get("running") is True:
            return {"attempted": False, "ok": True, "detail": "already running"}
        report = restart_mod.respawn(settings, timeout=30)
        return {"attempted": True, "ok": True, "backend": "process", **report}
    except Exception as exc:  # noqa: BLE001 - the watchdog must answer, never traceback
        return {"attempted": True, "ok": False, "backend": "process", "detail": str(exc)}


def _alert(settings: Settings, key: str, subject: str, body: str) -> bool:
    # The watchdog runs on the host, outside the supervisor. Send SMTP first:
    # queueing to the outbox is useless when the supervisor that drains it is
    # the unit that cannot start.
    try:
        return notifier.alert_once(settings, key, subject, body, direct=True)
    except Exception as exc:  # noqa: BLE001 - alerting must not break remediation
        print(f"watchdog alert failed ({key}): {exc}", file=sys.stderr)
        return False


def _audit(settings: Settings, report: dict) -> None:
    try:
        conn = db.connect(settings.db_path)
        db.init_db(conn, fast=True)
        db.audit(conn, "watchdog", "watchdog.crashloop", None, report)
        conn.close()
    except Exception:  # noqa: BLE001 - audit is best effort
        pass


def check_and_remediate(
    settings: Settings,
    *,
    dry_run: bool = False,
    allow_rollback: bool = True,
    threshold: int | None = None,
    window: float | None = None,
    min_uptime: float | None = None,
    tick_max: int | None = None,
    rollback_max_age: float | None = None,
    rollback_cooldown: float | None = None,
    grace: float | None = None,
) -> dict:
    """Detect a crash loop and take at most one bounded action.

    Returns a JSON-able report. ``report["state"]`` is the verdict; ``action``
    is ``None`` or ``{kind, ok, ...}`` and records the one thing this run did.
    """
    threshold = settings.get_int("AGENTS_WATCHDOG_THRESHOLD", DEFAULT_THRESHOLD) if threshold is None else threshold
    window = settings.get_float("AGENTS_WATCHDOG_WINDOW_S", DEFAULT_WINDOW_S) if window is None else window
    min_uptime = settings.get_float("AGENTS_WATCHDOG_MIN_UPTIME_S", DEFAULT_MIN_UPTIME_S) if min_uptime is None else min_uptime
    tick_max = settings.get_int("AGENTS_WATCHDOG_TICK_MAX_S", DEFAULT_TICK_MAX_S) if tick_max is None else tick_max
    rollback_max_age = settings.get_float("AGENTS_WATCHDOG_ROLLBACK_MAX_AGE_S", DEFAULT_ROLLBACK_MAX_AGE_S) if rollback_max_age is None else rollback_max_age
    rollback_cooldown = settings.get_float("AGENTS_WATCHDOG_ROLLBACK_COOLDOWN_S", DEFAULT_ROLLBACK_COOLDOWN_S) if rollback_cooldown is None else rollback_cooldown
    grace = settings.get_float("AGENTS_WATCHDOG_GRACE_S", DEFAULT_GRACE_S) if grace is None else grace

    # A dry run never mutates, so it also never creates the runtime lock.
    lock, lock_error = (None, None) if dry_run else _acquire_lock(settings)
    try:
        if lock_error:
            return {"ok": True, "state": "skipped", "action": None,
                    "detail": f"watchdog: {lock_error}"}
        report = detect(
            settings, threshold=threshold, window=window,
            min_uptime=min_uptime, tick_max=tick_max,
        )
        state = load_state(settings)
        report["action"] = None
        report["alerted"] = False

        if report["state"] != "crashloop":
            state["samples"] = report["samples"]
            if report["state"] in {"healthy", "starting"}:
                state.pop("down_since", None)
            if report["state"] == "healthy":
                cycle = state.get("rollback_cycle")
                if isinstance(cycle, dict):
                    at = cycle.get("at") or 0
                    try:
                        at = float(at)
                    except (TypeError, ValueError):
                        at = 0.0
                    active = deploy.active_release(settings)
                    if not active or not _same_commit(active, cycle.get("to")) or (
                        at and report["now"] - at >= rollback_cooldown
                    ):
                        state.pop("rollback_cycle", None)
                state["last_healthy"] = {"at": report["now"], "iso": _now_iso()}
            elif report["state"] == "down":
                since = state.get("down_since")
                try:
                    since = float(since) if since is not None else None
                except (TypeError, ValueError):
                    since = None
                if since is None:
                    state["down_since"] = report["now"]
                elif not dry_run:
                    down_alert_s = settings.get_int(
                        "AGENTS_WATCHDOG_DOWN_ALERT_S", DEFAULT_DOWN_ALERT_S
                    )
                    if down_alert_s > 0 and report["now"] - since >= down_alert_s:
                        report["alerted"] = _alert(
                            settings,
                            f"watchdog:down:{report['cause']}",
                            f"agentsctl supervisor down ({report['cause']})",
                            (
                                f"agentsctl.service has no fresh tick and no crash-loop evidence.\n"
                                f"state: down; cause: {report['cause']}\n"
                                f"tick_age_s: {report['tick_age_s']}\n"
                                f"restart delta: {report['restart_delta']}; "
                                f"crash markers: {report['crash_markers']}\n"
                                f"down for {int(report['now'] - since)}s "
                                f"(threshold {down_alert_s}s)\n"
                                f"diagnose: ./agentsctl restart status; ./agentsctl health --fix; "
                                f"journalctl --user -u {restart_mod.UNIT} -n 50 --no-pager\n"
                            ),
                        )
            state["updated_at"] = _now_iso()
            if not dry_run:
                _save_state(settings, state)
            report["ok"] = True
            return report

        state["samples"] = report["samples"]
        last = state.get("last_action")
        if isinstance(last, dict):
            try:
                at = float(last.get("at") or 0)
            except (TypeError, ValueError):
                at = 0.0
            if at and report["now"] - at < grace:
                report["action"] = {"kind": "hold", "ok": True,
                                    "detail": f"waiting {int(grace)}s after the last action"}
                state["updated_at"] = _now_iso()
                if not dry_run:
                    _save_state(settings, state)
                report["ok"] = True
                return report

        if dry_run:
            report["action"] = {"kind": "dry-run", "ok": True,
                                "cause": report["cause"],
                                "detail": "would remediate; no changes made"}
            report["ok"] = True
            return report

        cause = report["cause"]
        action: dict = {"kind": "escalate", "ok": False, "cause": cause}
        start = None

        if cause == "checkout-drift":
            repair = checkout_guard.recover(settings)
            recovered = bool(repair.get("recovered"))
            blocker = repair.get("reason")
            # recover() reports nothing to do (no reason, no action) when the
            # checkout is already on main and current -- for example the hourly
            # updater fast-forwarded it while the unit was parked in a
            # start-limit failure. There is nothing left for a human to clear,
            # so treat this as repaired and restart the unit.
            if not recovered and not blocker:
                recovered = True
            action = {"kind": "repair-checkout", "ok": recovered,
                      "cause": cause, "detail": blocker or
                      ", ".join(repair.get("actions") or []) or
                      "checkout already on main and current"}
            if not recovered and blocker:
                action["escalate"] = (
                    "a code rollback cannot repair the shared checkout; "
                    f"{blocker}. {checkout_guard.STRAY_OUTPUT_REMEDY}, then run "
                    f"./agentsctl update --json && systemctl --user reset-failed "
                    f"{restart_mod.UNIT} && systemctl --user start {restart_mod.UNIT}"
                )
        elif cause == "config":
            action["detail"] = ("the shared org config is invalid; rollback does "
                                "not revert config. Fix system/config/org.json by hand.")
        else:
            gate = deploy.gate_state(settings)
            if gate:
                result = deploy.gate(settings, rollback_on_failure=True)
                action = {"kind": "gate", "ok": bool(result.get("ok")),
                          "cause": cause, "result": result}
            elif allow_rollback:
                target, reason = _rollback_plan(
                    settings, state, report,
                    max_age=rollback_max_age, cooldown=rollback_cooldown,
                )
                if target:
                    active = deploy.active_release(settings)
                    result = deploy.rollback(settings)
                    action = {"kind": "rollback", "ok": bool(result.get("ok")),
                              "cause": cause, "from": active, "to": target,
                              "result": result}
                    if action["ok"]:
                        state["rollback_cycle"] = {"from": active, "to": target,
                                                   "at": report["now"]}
                else:
                    action["detail"] = reason
            else:
                action["detail"] = "rollback disabled by --no-rollback"

        if action["kind"] != "escalate" and action.get("ok"):
            start = _ensure_running(settings, unit_status(settings))
            action["start"] = start
            if start.get("attempted") and not start.get("ok"):
                action["ok"] = False
                detail = action.get("detail")
                action["detail"] = (
                    (f"{detail}; " if detail else "")
                    + f"start failed: {start.get('detail') or 'unknown error'}"
                )

        report["action"] = action
        report["ok"] = bool(action.get("ok"))
        state["last_action"] = {"kind": action["kind"], "ok": action["ok"],
                                "at": report["now"], "iso": _now_iso(),
                                "cause": cause}
        state["updated_at"] = _now_iso()
        if not dry_run:
            _save_state(settings, state)
            if action.get("ok"):
                subject = f"agentsctl crash loop: {action['kind']} {cause}"
                body = (
                    f"crash loop detected for agentsctl.service\n"
                    f"cause: {cause}\n"
                    f"restart delta: {report['restart_delta']} in {int(window)}s; "
                    f"crash markers: {report['crash_markers']}\n"
                    f"action: {action['kind']} ok={action['ok']}\n"
                    f"detail: {action.get('detail') or ''}\n"
                    f"start: {json.dumps(start, default=str)}\n"
                )
                report["alerted"] = _alert(settings, f"watchdog:{action['kind']}:{cause}",
                                           subject, body)
            else:
                subject = f"agentsctl crash loop: watchdog could not remediate ({cause})"
                body = (
                    f"watchdog detected a crash loop and could not remediate it.\n"
                    f"cause: {cause}\n"
                    f"action: {action['kind']} ok=False\n"
                    f"detail: {action.get('detail') or ''}\n"
                    f"escalate: {action.get('escalate') or 'repair by hand, then restart'}\n"
                    f"read: runtime/logs/supervisor.log\n"
                )
                report["alerted"] = _alert(settings, f"watchdog:escalate:{cause}",
                                           subject, body)
            _audit(settings, report)
        return report
    finally:
        _release_lock(lock)
