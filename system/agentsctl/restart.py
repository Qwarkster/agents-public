"""Supervisor restart: stop the running daemon and start a fresh one.

The supervisor is the only always-on process, so "reboot the agents system"
means restarting it (plus the web panel when it runs under systemd). Two
backends are supported:

* ``systemd`` — when the supervisor runs under ``agentsctl.service`` (user or
  system unit). ``systemctl restart`` is the only correct move there: killing
  the process by hand just makes systemd respawn the old code.
* ``process`` — a bare ``./agentsctl daemon``. The daemon is signalled with
  SIGTERM (it drains running agents), then a detached replacement is spawned
  with the same interpreter and home.

``restart`` refuses to run from inside an agent run: the caller is a child of
the supervisor, so stopping it would kill the run mid-flight. Agents queue a
restart request instead (``agentsctl restart request``) and the supervisor
performs it between runs.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import db, deploy, stop_policy
from .config import Org, Settings, write_json_atomic

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

UNIT = "agentsctl.service"
WEB_UNIT = "agentsctl-web.service"
REQUEST_FILE = "restart.request"
WEB_REQUEST_FILE = "web-restart.request"
# Coalesced asks are only for humans reading `restart status`; keep the newest
# few and the first ask so the file stays small without losing the origin.
MAX_REQUEST_ASKS = 20
WEB_LOCK = "web.lock"
WEB_STATE = "web.json"
LOG_TAIL_BYTES = 64 * 1024
START_MARKER = "supervisor started:"
STOP_MARKERS = ("supervisor stopping", "restart requested (")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # EPERM: the pid exists but belongs to another user/namespace
        return True
    return True


def _lock_held(settings: Settings) -> bool | None:
    """True when some process holds the supervisor flock, False when free.

    The flock is the authoritative liveness signal: it is visible across PID
    namespaces (agent runs are bwrap --unshare-pid), unlike kill(pid, 0) on the
    pid recorded in the lock file. Returns None when flock is unavailable.
    """
    if fcntl is None:
        return None
    path = settings.runtime_dir / "supervisor.lock"
    try:
        handle = path.open("a+", encoding="utf-8")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def _lock_pid(settings: Settings) -> int | None:
    path = settings.runtime_dir / "supervisor.lock"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def supervisor_pid(settings: Settings) -> int | None:
    """PID recorded in the supervisor lock, or None when no daemon holds it.

    The flock is authoritative: a pid that is unreadable from inside an agent
    run (PID namespace isolation) still counts as alive while the lock is held.
    """
    pid = _lock_pid(settings)
    if pid is None:
        return None
    if _pid_alive(pid):
        return pid
    return pid if _lock_held(settings) else None


def _log_marker(settings: Settings) -> dict:
    """Last supervisor lifecycle marker written to ``supervisor.log``.

    Inside an agent run the supervisor pid is invisible (bwrap
    ``--unshare-pid``), but the log file is shared with the daemon. The last
    ``supervisor started`` / ``supervisor stopping`` / ``restart requested``
    line therefore still proves what the daemon last did.
    """
    empty = {"signal": None, "pid": None, "build": None}
    log = settings.runtime_dir / "logs" / "supervisor.log"
    try:
        with log.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - LOG_TAIL_BYTES))
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return empty
    signal = line = None
    for raw in tail.splitlines():
        if START_MARKER in raw:
            signal, line = "started", raw
        elif any(marker in raw for marker in STOP_MARKERS):
            signal, line = "stopping", raw
    pid = build = None
    if signal == "started" and line:
        for part in line.split(START_MARKER, 1)[1].split(","):
            key, _, value = part.strip().partition("=")
            if key == "pid" and value.isdigit():
                pid = int(value)
            elif key == "build":
                build = value
    return {"signal": signal, "pid": pid, "build": build}


def _lock_age(settings: Settings) -> float | None:
    try:
        return max(0.0, time.time() - (settings.runtime_dir / "supervisor.lock").stat().st_mtime)
    except OSError:
        return None


def _cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()


def _systemd_unit(pid: int) -> str | None:
    """Return the systemd unit that owns ``pid``, if any."""
    try:
        raw = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in raw.splitlines():
        for part in line.split("/"):
            # user@1000.service is the session manager, not the daemon's unit
            if part.endswith(".service") and not part.startswith("user@"):
                return part
    return None


def _systemctl_scope(unit: str) -> list[str] | None:
    """Pick the systemctl invocation that can see ``unit``."""
    if not shutil.which("systemctl"):
        return None
    for scope in (["systemctl", "--user"], ["systemctl"]):
        try:
            completed = subprocess.run(
                [*scope, "cat", unit],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode == 0:
            return scope
    return None


def unit_scope(unit: str) -> list[str] | None:
    """The ``systemctl`` invocation that can see ``unit`` (None when not systemd).

    Public wrapper for host-side checks (the crash-loop watchdog) that must
    inspect a unit even while no supervisor pid exists to derive it from.
    """
    return _systemctl_scope(unit)


def managed_unit(pid: int) -> str | None:
    """Return the systemd unit that will respawn ``pid``, or None.

    The cgroup name alone is not proof: agent runs inherit the supervisor's
    cgroup, so a daemon spawned from a run would look like it lives in
    ``agentsctl.service``. systemd sets ``INVOCATION_ID`` for processes it
    starts, so require both signals before trusting systemd to restart us.
    """
    if not os.environ.get("INVOCATION_ID"):
        return None
    return _systemd_unit(pid)


def web_unit_installed() -> bool:
    """True when a user unit is installed *and enabled* to serve the panel.

    Stage 2 moved the supervisor under ``agentsctl.service``, whose ExecStart
    runs ``agentsctl daemon`` alone: the panel is only supervised when
    ``agentsctl-web.service`` exists and is wanted by ``default.target``. A host
    can pass Stage 2 with the daemon unit alone, so "the supervisor has a unit"
    must not be read as "the panel has a unit".
    """
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    unit = config / "systemd" / "user" / WEB_UNIT
    wanted = unit.parent / "default.target.wants" / WEB_UNIT
    return unit.is_file() and wanted.exists()


def panel_supervised_by_unit(pid: int) -> bool:
    """True when systemd, not ``ensure_web``, is responsible for the panel."""
    return managed_unit(pid) is not None and web_unit_installed()


def describe(settings: Settings) -> dict:
    """Non-destructive view of how the supervisor is running.

    When the lock holder's pid is invisible (agent runs are bwrap
    ``--unshare-pid``), ``running`` must not read as ``False``: fall back to
    the lock plus the last ``supervisor.log`` lifecycle marker and label the
    result ``unknown_due_to_sandbox``. External behaviour when ``/proc`` can
    see the pid is unchanged.
    """
    pid = supervisor_pid(settings)
    pid_visible = pid is not None and _pid_alive(pid)
    unit = _systemd_unit(pid) if pid_visible else None
    scope = _systemctl_scope(unit) if unit else None
    request = pending(settings)
    marker = {"signal": None, "pid": None, "build": None}
    if pid is not None and not pid_visible:
        marker = _log_marker(settings)
    if pid_visible:
        state = "running"
        running: bool | str = True
    elif pid is not None or _lock_held(settings):
        # lock held but the holder's pid is unreadable (PID namespace isolation):
        # only a matching 'supervisor started' tail is positive proof of life
        started = marker["signal"] == "started"
        if started and marker["pid"] is not None and marker["pid"] != pid:
            started = False  # log belongs to a different daemon: restart in flight
        state = "unknown_due_to_sandbox" if started else "unknown"
        running = "unknown_due_to_sandbox" if started else False
    else:
        state = "stopped"
        running = False
    lock_age = _lock_age(settings)
    return {
        "pid": pid,
        "running": running,
        "state": state,
        "cmdline": _cmdline(pid) if pid_visible else "",
        "unit": unit,
        "systemd": scope is not None,
        "backend": "systemd" if scope is not None else "process",
        "pid_visible": pid_visible,
        "log_signal": marker["signal"],
        "lock_age_s": round(lock_age, 1) if lock_age is not None else None,
        "requested": request is not None,
        "requested_reason": request["reason"] if request else None,
        "requested_by": request["requested_by"] if request else None,
        "requested_at": request["requested_at"] if request else None,
        "requested_age_s": request["age_s"] if request else None,
        "requested_asks": request["asks"] if request else 0,
    }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _iso_to_epoch(text: str) -> float | None:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def format_age(seconds: float | None) -> str:
    """Compact age for CLI output: ``12s``, ``5m``, ``3h04m``, ``2d3h``."""
    if seconds is None:
        return "unknown"
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h{(total % 3600) // 60:02d}m"
    return f"{total // 86400}d{(total % 86400) // 3600}h"


def _load_request(path: Path) -> dict | None:
    """Parse the request file, accepting the pre-JSON bare-reason format.

    Older releases wrote just the reason line. Rewriting it as JSON on the
    next coalesced ask is safe because nothing else reads the raw file, but a
    pending legacy request must still be visible and consumable now.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    text = raw.strip()
    data: dict | None = None
    if text:
        try:
            loaded = json.loads(text)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict) and loaded.get("requested_at"):
            data = loaded
    if data is None:
        try:
            stamp = path.stat().st_mtime
        except OSError:
            stamp = time.time()
        reason = text or "no reason given"
        data = {
            "version": 1,
            "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp)),
            "requested_by": "unknown",
            "reason": reason,
            "asks": [{"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp)), "by": "unknown", "reason": reason}],
            "ask_count": 1,
        }
    asks = [ask for ask in data.get("asks") or [] if isinstance(ask, dict)]
    if not asks:
        asks = [{"at": data.get("requested_at", ""), "by": data.get("requested_by", "unknown"), "reason": data.get("reason", "")}]
    try:
        count = int(data.get("ask_count") or len(asks))
    except (TypeError, ValueError):
        count = len(asks)
    data["asks"] = asks
    data["ask_count"] = max(count, len(asks))
    data["requested_by"] = str(data.get("requested_by") or "unknown")
    data["requested_at"] = str(data.get("requested_at") or "")
    data["reason"] = str(data.get("reason") or "no reason given")
    return data


def pending(settings: Settings) -> dict | None:
    """The queued restart request, or None when the flag is not set.

    Stable shape for callers that only need to branch: ``requested`` is always
    true here; ``./agentsctl restart pending --json`` emits ``{"requested":
    false}`` when this returns None.
    """
    path = settings.runtime_dir / REQUEST_FILE
    data = _load_request(path)
    if data is None:
        return None
    requested = _iso_to_epoch(data["requested_at"])
    age = None if requested is None else max(0.0, time.time() - requested)
    return {
        "requested": True,
        "path": str(path),
        "requested_by": data["requested_by"],
        "requested_at": data["requested_at"],
        "age_s": round(age, 1) if age is not None else None,
        "reason": data["reason"],
        "asks": data["ask_count"],
    }


def web_pending(settings: Settings) -> dict | None:
    """The queued panel-restart request, or None when none is queued.

    ``request_web`` stores only the reason text, so the file mtime is the
    request time.
    """
    path = settings.runtime_dir / WEB_REQUEST_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        stamp = path.stat().st_mtime
    except OSError:
        stamp = time.time()
    return {
        "requested": True,
        "target": "web",
        "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp)),
        "age_s": round(max(0.0, time.time() - stamp), 1),
        "reason": raw.strip() or "no reason given",
    }


def pending_state(settings: Settings) -> dict:
    """Read-only queued-restart summary for the panel API.

    Never raises: a missing or unreadable runtime dir means "not queued".
    When both a supervisor and a web request are queued, the top-level fields
    describe the oldest one (supervisor wins a tie) and ``targets`` lists
    every queued target.
    """
    entries: list[tuple[float, dict]] = []
    try:
        supervisor = pending(settings)
    except Exception:  # pragma: no cover - defensive: state reads must never 500
        supervisor = None
    if supervisor is not None:
        requested = _iso_to_epoch(supervisor["requested_at"])
        entries.append((requested if requested is not None else float("inf"),
                        {**supervisor, "target": "supervisor"}))
    try:
        web = web_pending(settings)
    except Exception:  # pragma: no cover - defensive: state reads must never 500
        web = None
    if web is not None:
        requested = _iso_to_epoch(web["requested_at"])
        entries.append((requested if requested is not None else float("inf"), web))

    entries.sort(key=lambda item: item[0])
    if not entries:
        return {
            "queued": False,
            "reason": "",
            "requested_at": None,
            "age_seconds": None,
            "target": None,
            "targets": [],
        }
    entry = entries[0][1]
    return {
        "queued": True,
        "reason": entry["reason"],
        "requested_at": entry["requested_at"] or None,
        "age_seconds": entry["age_s"],
        "target": entry["target"],
        "targets": [item[1]["target"] for item in entries],
    }


def request(settings: Settings, reason: str = "", by: str | None = None) -> Path:
    """Queue one restart request, coalescing repeat asks into the first one.

    The first ask fixes ``requested_at`` and ``requested_by``: a second agent
    asking for a restart must not reset the clock or make the supervisor run a
    second restart. Its reason is appended as a note instead.
    """
    settings.ensure_dirs()
    path = settings.runtime_dir / REQUEST_FILE
    reason = reason.strip() or "no reason given"
    requester = (by or os.environ.get("AGENTS_AGENT") or "unknown").strip() or "unknown"
    now = _now_iso()
    data = _load_request(path)
    if data is None:
        data = {
            "version": 1,
            "requested_at": now,
            "requested_by": requester,
            "reason": reason,
            "asks": [{"at": now, "by": requester, "reason": reason}],
            "ask_count": 1,
        }
    else:
        asks = list(data["asks"])
        asks.append({"at": now, "by": requester, "reason": reason})
        if len(asks) > MAX_REQUEST_ASKS:
            asks = asks[:1] + asks[-(MAX_REQUEST_ASKS - 1):]
        data["asks"] = asks
        data["ask_count"] = data["ask_count"] + 1
        data["version"] = 1
    path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _request_log_text(data: dict) -> str:
    extras = []
    if data["requested_by"] not in ("", "unknown"):
        extras.append(f"by {data['requested_by']}")
    if data["ask_count"] > 1:
        extras.append(f"{data['ask_count']} asks")
    return data["reason"] + (f" [{', '.join(extras)}]" if extras else "")


def take_request_detail(settings: Settings) -> dict | None:
    """Consume the queued request, returning its parsed fields plus log text."""
    path = settings.runtime_dir / REQUEST_FILE
    data = _load_request(path)
    if data is None:
        return None
    try:
        path.unlink()
    except OSError:
        pass
    data["log_text"] = _request_log_text(data)
    return data


def take_request(settings: Settings) -> str | None:
    """Consume a queued restart request, returning its log-friendly text."""
    detail = take_request_detail(settings)
    return None if detail is None else detail["log_text"]


def build_id(settings: Settings) -> str:
    """Short git SHA of the checkout the daemon would import, for log markers."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(settings.home), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if completed.returncode != 0:
        return "unknown"
    return completed.stdout.strip() or "unknown"


PROCESS_FILE = "process.json"


def release_info(settings: Settings, *, module_file: Path | None = None) -> dict:
    """Release identity of the *running* code, not the checkout.

    The unit executes ``runtime/releases/current/agentsctl``; this module then
    lives in ``<release>/system/agentsctl``, so the manifest is two parents up.
    A checkout run has no adjacent manifest and reports no release.
    """
    root = Path(module_file or __file__).resolve().parents[2]
    manifest: dict = {}
    try:
        payload = json.loads((root / "release.json").read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            manifest = payload
    except (OSError, ValueError):
        pass
    release = manifest.get("release") or manifest.get("sha")
    return {
        "release": str(release) if release else None,
        "entry": str(root / "agentsctl"),
        "manifest": str(root / "release.json"),
    }


def write_process_state(settings: Settings) -> dict:
    """Record who is running and from which release; called once at startup."""
    settings.ensure_dirs()
    info = release_info(settings)
    payload = {
        "pid": os.getpid(),
        "release": info["release"],
        "build": build_id(settings),
        "entry": info["entry"],
        "turn_budget": stop_policy.turn_budget_for(settings),
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_json_atomic(settings.runtime_dir / PROCESS_FILE, payload)
    return payload


def process_state(settings: Settings) -> dict | None:
    """The last startup self-report, or None when this process never wrote one."""
    try:
        payload = json.loads(
            (settings.runtime_dir / PROCESS_FILE).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _spawn(settings: Settings) -> int:
    """Start a detached replacement daemon and return its pid."""
    log = settings.runtime_dir / "logs" / "supervisor.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    entry = Path(__file__).resolve().parents[1] / "agentsctl"
    if entry.is_file():
        argv = [sys.executable, str(entry), "--home", str(settings.home), "daemon"]
    else:  # installed package without the repo wrapper
        argv = [sys.executable, "-m", "agentsctl.cli", "--home", str(settings.home), "daemon"]
    with log.open("ab") as handle:
        proc = subprocess.Popen(
            argv,
            cwd=str(settings.home),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


def restart(settings: Settings, timeout: float = 120.0) -> dict:
    """Restart the supervisor. Returns a report dict; raises RuntimeError on failure."""
    info = describe(settings)
    if info["systemd"]:
        scope = _systemctl_scope(info["unit"])
        assert scope is not None
        units = [info["unit"]]
        if info["unit"] == UNIT and _systemctl_scope(WEB_UNIT):
            units.append(WEB_UNIT)
        completed = subprocess.run(
            [*scope, "restart", *units], capture_output=True, text=True, timeout=timeout
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"{' '.join(scope)} restart {' '.join(units)} failed: "
                f"{(completed.stderr or completed.stdout).strip()}"
            )
        return {"backend": "systemd", "units": units, "pid": supervisor_pid(settings)}

    old = info["pid"]
    if old is not None:
        try:
            os.kill(old, signal.SIGTERM)
        except OSError as exc:
            raise RuntimeError(f"cannot signal supervisor pid {old}: {exc}") from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and _pid_alive(old):
            time.sleep(0.2)
        if _pid_alive(old):
            raise RuntimeError(f"supervisor pid {old} did not exit within {timeout:.0f}s")
    report = respawn(settings)
    # the process backend has no unit to restart the panel, so this restart owns
    # it: otherwise UI code only goes live after someone starts `agentsctl web`
    panel = ensure_web(settings)
    return {"backend": "process", "old_pid": old, "web": panel.get("web"), **report}


def respawn(settings: Settings, timeout: float = 30.0) -> dict:
    """Start a detached daemon and prove it holds the supervisor lock.

    The caller must have released the lock first. The replacement is a fresh
    process, so it imports the current checkout: a queued restart therefore
    applies code changes instead of only cycling the old interpreter. A second
    supervisor cannot start because ``cmd_daemon`` exits 3 when the flock is
    taken, so waiting for ``supervisor_pid`` to equal the new pid also proves
    there is exactly one lock holder.
    """
    if _lock_held(settings):
        raise RuntimeError("cannot respawn: the supervisor lock is still held")
    new = _spawn(settings)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if supervisor_pid(settings) == new:
            return {"pid": new, "build": build_id(settings)}
        if not _pid_alive(new):
            raise RuntimeError(
                f"replacement supervisor pid {new} exited; see runtime/logs/supervisor.log"
            )
        time.sleep(0.2)
    raise RuntimeError(f"replacement supervisor pid {new} did not take the lock within {timeout:.0f}s")


def _path_lock_held(path: Path) -> bool | None:
    """True when some process holds the flock at ``path`` (namespace-safe)."""
    if fcntl is None:
        return None
    try:
        handle = path.open("a+", encoding="utf-8")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def _http_health(settings: Settings, host: str, port: int, timeout: float = 1.0) -> dict | None:
    """``GET /api/health`` of the panel, or None when nothing answers.

    A panel started by an older build (or by hand) writes no ``web.json`` and
    may not hold ``web.lock``, so file evidence alone reports "stopped" for a
    port that is demonstrably serving. The HTTP probe is the tie-breaker.

    ``/api/health`` sits behind the same ``AGENTS_WEB_TOKEN`` gate as every
    other route, so the probe must present the token: without it every restart
    looked unverified and update logged a false "restart left pid …" failure.
    """
    url = f"http://{host}:{port}/api/health"
    request = urllib.request.Request(url)
    token = settings.get("AGENTS_WEB_TOKEN")
    if token:
        request.add_header("X-Agents-Token", str(token))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _await_serving(
    settings: Settings, info: dict, old_pid: int | None, timeout: float
) -> tuple[dict | None, dict | None]:
    """Wait until the panel's own ``/api/health`` proves it serves this build.

    An exit code and a state file are claims, not evidence: ``systemctl
    restart`` returns 0 even when the unit's MainPID never changed, and update
    then reported ``web: restarted`` while the panel kept serving the old
    build. The answering panel's pid and build are the only proof.

    Returns ``(proving_health, last_health)``: the last observation is handed
    back so a failure names what is actually serving, not the pre-restart pid.
    """
    build = build_id(settings)
    host = info.get("host") or "127.0.0.1"
    port = int(info.get("port") or 8787)
    deadline = time.monotonic() + timeout
    last = None
    while True:
        health = _http_health(settings, host, port)
        if health and health.get("ok"):
            last = health
            replaced = old_pid is None or health.get("pid") != old_pid
            # ``build`` on /api/health is the live checkout HEAD; the process that
            # answers must also prove it started from that build.
            served_build = health.get("process_build") or health.get("build")
            if replaced and (build == "unknown" or served_build == build):
                return health, health
        if time.monotonic() >= deadline:
            return None, last
        time.sleep(0.2)


def _unit_state(scope: list[str], unit: str) -> dict:
    """``MainPID``/``ActiveState`` systemd reports for ``unit`` right now.

    The authoritative post-restart pid: ``restart_web`` used to compare the
    panel's answer against the pid captured *before* ``systemctl restart``, so
    a healthy unit on a new MainPID was still reported as a failure.
    """
    try:
        completed = subprocess.run(
            [*scope, "show", unit, "-p", "MainPID", "-p", "ActiveState"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0:
        return {}
    state: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        key, _, value = line.partition("=")
        state[key.strip()] = value.strip()
    try:
        pid = int(state.get("MainPID") or 0)
    except ValueError:
        pid = 0
    return {"pid": pid or None, "active": state.get("ActiveState") or None}


def _panel_known(settings: Settings) -> bool:
    """True when some evidence of a panel exists, so a probe is worth a timeout.

    Without this guard ``web_info`` would probe the default port on every host
    and could mistake an unrelated process for the panel.
    """
    return (settings.runtime_dir / WEB_STATE).exists() or (settings.runtime_dir / WEB_LOCK).exists()


def _reviewed_bind(settings: Settings) -> tuple[str, int] | None:
    """The reviewed panel bind from ``org.json``, or None when it is unreadable.

    ``web.json`` records how the running panel was started; when it is missing
    or unreadable the registry's reviewed bind is the only correct answer. A
    loopback fallback there let ``ensure_web`` resurrect a loopback-only panel
    on a LAN-bound host. A broken registry must not crash startup, so this
    fails soft to None and the caller keeps the loopback default.
    """
    try:
        return deploy.web_bind(Org.load(settings.org_config_path))
    except Exception:
        return None


def web_info(settings: Settings) -> dict:
    """Liveness of the ``agentsctl web`` panel written by :func:`web.serve`.

    ``web.json`` carries pid/host/port/build; ``web.lock`` is the authoritative
    liveness signal when the pid is unreadable from an agent run. When neither
    proves the panel is up, ``GET /api/health`` decides: a panel launched by an
    older build has no state file and would otherwise be reported "stopped".
    Without a state file the bind comes from ``org.json`` (the reviewed value)
    so ``ensure_web`` never spawns a loopback-only panel on a LAN-bound host.
    """
    payload: dict = {}
    try:
        payload = json.loads((settings.runtime_dir / WEB_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    pid = payload.get("pid") if isinstance(payload.get("pid"), int) else None
    host = payload.get("host")
    port = payload.get("port")
    if not host or not port:
        reviewed = _reviewed_bind(settings)
        if reviewed:
            host = host or reviewed[0]
            port = port or reviewed[1]
    host = host or deploy.DEFAULT_HOST
    port = int(port or deploy.DEFAULT_PORT)
    build = payload.get("build")
    visible = pid is not None and _pid_alive(pid)
    known = _panel_known(settings)  # before _path_lock_held creates the lock file
    held = _path_lock_held(settings.runtime_dir / WEB_LOCK)
    probed = False
    if visible or held:
        state, running = "running", True
    elif pid is not None and held is False:
        state, running = "stopped", False
    elif pid is not None:
        state, running = "unknown", False
    else:
        state, running = "stopped", False
    if not running and known:
        health = _http_health(settings, host, port)
        if health and health.get("ok"):
            probed = True
            state, running = "running", True
            if pid is None and isinstance(health.get("pid"), int):
                pid = health["pid"]
                visible = _pid_alive(pid)
            build = build or health.get("process_build") or health.get("build")
    return {
        "pid": pid,
        "running": running,
        "state": state,
        "pid_visible": visible,
        "probed": probed,
        "host": host,
        "port": port,
        "build": build,
    }


def running_builds(settings: Settings) -> dict:
    """Which checkout each UI-serving process was started from.

    ``stale`` names the processes whose build is not a prefix of HEAD: exactly
    the state a queued restart fixes, and the one an "up to date" self-update
    used to ignore (checkout at origin/main, daemon on an older commit).
    """
    head = build_id(settings)
    web = web_info(settings)
    marker = _log_marker(settings)
    supervisor = marker["build"] if marker["signal"] == "started" else None
    stale = [
        name
        for name, build in (("supervisor", supervisor), ("web", web.get("build")))
        if build and build != "unknown" and not head.startswith(build)
    ]
    return {
        "head": head,
        "supervisor": supervisor,
        "web": web.get("build"),
        "web_running": web["running"],
        "stale": stale,
    }


def request_web(settings: Settings, reason: str = "") -> Path:
    """Queue a panel restart for the supervisor to perform between runs."""
    settings.ensure_dirs()
    path = settings.runtime_dir / WEB_REQUEST_FILE
    path.write_text(reason.strip() or "no reason given", encoding="utf-8")
    return path


def take_web_request(settings: Settings) -> str | None:
    path = settings.runtime_dir / WEB_REQUEST_FILE
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        path.unlink()
    except OSError:
        pass
    return text


def _spawn_web(settings: Settings, host: str, port: int) -> int:
    """Start a detached ``agentsctl web`` and return its pid."""
    log = settings.logs_dir / "web.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    entry = Path(__file__).resolve().parents[1] / "agentsctl"
    if entry.is_file():
        argv = [sys.executable, str(entry), "--home", str(settings.home), "web", "--host", host, "--port", str(port)]
    else:
        argv = [sys.executable, "-m", "agentsctl.cli", "--home", str(settings.home), "web", "--host", host, "--port", str(port)]
    with log.open("ab") as handle:
        proc = subprocess.Popen(
            argv,
            cwd=str(settings.home),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


def restart_web(settings: Settings, timeout: float = 60.0) -> dict:
    """Restart the dashboard panel without touching the supervisor.

    Returns ``{"web": "restarted"|"skipped:<why>"|"failed:<why>", ...}``. Under
    systemd the unit is restarted; for a bare process the pid from ``web.json``
    is signalled and a detached replacement is spawned with the same host/port.
    """
    info = web_info(settings)
    if not info["running"]:
        return {"web": "skipped:not_running", "state": info["state"]}
    old = info["pid"]
    if old is not None and _pid_alive(old) and _systemd_unit(old) == WEB_UNIT:
        scope = _systemctl_scope(WEB_UNIT)
        if scope is None:
            return {"web": f"failed:cannot reach {WEB_UNIT}"}
        completed = subprocess.run(
            [*scope, "restart", WEB_UNIT], capture_output=True, text=True, timeout=timeout
        )
        if completed.returncode != 0:
            return {"web": f"failed:{(completed.stderr or completed.stdout).strip()[:200]}", "unit": WEB_UNIT}
        served, last = _await_serving(settings, info, old, timeout=min(timeout, 15.0))
        unit = _unit_state(scope, WEB_UNIT)
        current = unit.get("pid") or (last or {}).get("pid") or old
        if served is None and current != old and unit.get("active") == "active":
            # The unit provably came back on a new MainPID. The build sha is the
            # stronger proof but the probe can be gated or still warming, so
            # report the restart rather than a failure that never happened.
            return {
                "web": "restarted",
                "backend": "systemd",
                "unit": WEB_UNIT,
                "old_pid": old,
                "pid": current,
                "build": (last or {}).get("build") or build_id(settings),
                "verified": "mainpid",
            }
        if served is None:
            observed = last or {}
            return {
                "web": (
                    f"failed:{WEB_UNIT} restart left pid {current} "
                    f"serving {observed.get('build') or info.get('build') or 'unknown'}"
                ),
                "unit": WEB_UNIT,
                "old_pid": old,
                "pid": current,
            }
        return {
            "web": "restarted",
            "backend": "systemd",
            "unit": WEB_UNIT,
            "old_pid": old,
            "pid": served.get("pid"),
            "build": served.get("build"),
        }
    if old is None or not _pid_alive(old):
        # the flock proves it is up, but its pid is unreadable in this
        # namespace: only the supervisor can signal it
        return {"web": "skipped:unknown", "state": info["state"]}
    try:
        os.kill(old, signal.SIGTERM)
    except OSError as exc:
        return {"web": f"failed:cannot signal pid {old}: {exc}"}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _pid_alive(old):
        time.sleep(0.2)
    if _pid_alive(old):
        return {"web": f"failed:pid {old} did not exit within {timeout:.0f}s"}
    new = _spawn_web(settings, info["host"], info["port"])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        now = web_info(settings)
        if now["running"] and now["pid"] == new:
            served, _last = _await_serving(settings, info, old, timeout=min(timeout, 15.0))
            if served is None:
                return {
                    "web": f"failed:panel pid {new} does not serve build {build_id(settings)}",
                    "old_pid": old,
                    "pid": new,
                }
            return {
                "web": "restarted",
                "backend": "process",
                "old_pid": old,
                "pid": new,
                "build": served.get("build"),
            }
        if not _pid_alive(new):
            return {"web": f"failed:replacement pid {new} exited", "old_pid": old}
        time.sleep(0.2)
    return {"web": f"failed:replacement pid {new} did not take the lock", "old_pid": old}


def ensure_web(settings: Settings, timeout: float = 30.0) -> dict:
    """Make the panel serve the current checkout: leave, restart or start it.

    :func:`restart_web` deliberately does nothing when the panel is not running,
    which on a bare-process host left no path from "panel down" to "panel up":
    the queued web restart was consumed and dropped. ``restart()`` and the
    supervisor both call this instead.
    """
    info = web_info(settings)
    build = build_id(settings)
    if info["running"]:
        if info.get("build") and build != "unknown" and info["build"] == build:
            return {"web": "current", "pid": info["pid"], "build": build}
        result = restart_web(settings, timeout=timeout)
        result.setdefault("build", build)
        return result
    host, port = info["host"], info["port"]
    new = _spawn_web(settings, host, port)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        now = web_info(settings)
        if now["running"] and now["pid"] in (None, new):
            return {
                "web": "started",
                "backend": "process",
                "pid": new,
                "host": host,
                "port": port,
                "build": build,
            }
        if not _pid_alive(new):
            return {"web": f"failed:panel pid {new} exited", "pid": new}
        time.sleep(0.2)
    return {"web": f"failed:panel pid {new} did not answer within {timeout:.0f}s", "pid": new}
