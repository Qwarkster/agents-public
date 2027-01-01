"""Post-restart self-verification and the single local health probe.

One place answers "did the org come back up cleanly?" after a restart. The same
checks feed ``./agentsctl health`` so any external uptime monitor can poll the
host without knowing the vendor: exit 0 healthy, non-zero unhealthy, one reason
line per failed check.

Checks:

``supervisor``   lock holder alive (sandbox pid invisibility does not read as down)
``tick``         the supervisor wrote ``runtime/tick.json`` recently
``panel``        the UI answers ``/api/health``, serves the checkout's build and binds
                 the ``org.json`` web.host it was reviewed for (loopback vs LAN)
``checkout``     expected branch, no detached HEAD, no merge conflicts, no code drift
``root-strays``  no untracked checkout-root output that could block a fast-forward
                 (deliverables belong under ``agents/<agent>/artifacts/`` or
                 ``runtime/artifacts/``)
``backlog``      dead/failed messages and the queued depth stay under thresholds
``actions-policy`` no project workflow carries a non-release GitHub Actions trigger
``doc-drift``    documented budget caps and schedule cadence match the schedule store
``routing-warn`` report the 7d ``action.routing_warn`` count and top pairs
                 (warn-only; nonzero is shown with a ``WARN`` prefix)
``memory-warnings`` latest ``memory.garden`` size warnings (warn-only; shown
                 with a ``WARN`` prefix so they do not stay audit-only)
``liveness``     (``selfcheck --liveness``) each prompt-enrichment knob has a
                 nonzero count in the recent prompt assemblies, so a silently
                 disabled or inert knob fails instead of reporting zero quietly

Safe remediation only (``fix=True``): check out the expected branch when the
tree holds no work, drop a stale pid/lock file, and start/restart the panel via
:func:`restart.ensure_web`. A dirty tree, a detached HEAD with local changes or
a conflicted merge is reported loudly and never "fixed" by discarding state.

Dirty *bookkeeping* paths (agent memory, shared memory, runtime, org notes) do
not change the code the supervisor imports, so they are counted but not fatal;
modified code under the checkout root is fatal.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import (
    checkout_guard,
    db,
    deploy,
    diskmon,
    notifier,
    panel_drift,
    restart as restart_mod,
    schedule_store,
    stop_policy,
    trace as trace_store,
    version_pin,
)
from .config import Org, Settings, write_json_atomic

TICK_FILE = "tick.json"
STATE_FILE = "selfcheck.json"
JOURNAL_FILE = "selfcheck.log"

# Paths whose edits are bookkeeping, not the code a restart must import. The
# prefixes live in checkout_guard so the bootstrap repair and this probe agree.
BOOKKEEPING_PREFIXES = checkout_guard.BOOKKEEPING_PREFIXES

# ``system/tools`` is not a package, so probes load their tool by path.
TOOLS_DIR = Path(__file__).resolve().parents[2] / "system" / "tools"


def _git(home: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(home), *args], capture_output=True, text=True, timeout=timeout
    )


def _check(name: str, ok: bool | None, detail: str, *, remedied: bool = False) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "remedied": remedied}


def record_tick(settings: Settings) -> None:
    """Stamp liveness for the supervisor loop; written once per completed tick."""
    settings.ensure_dirs()
    write_json_atomic(
        settings.runtime_dir / TICK_FILE,
        {
            "epoch": time.time(),
            "ts": db.iso(),
            "pid": os.getpid(),
            "build": restart_mod.build_id(settings),
            "release": (restart_mod.process_state(settings) or {}).get("release"),
            "turn_budget": stop_policy.turn_budget_for(settings),
        },
    )


def _ticks(settings: Settings) -> dict | None:
    try:
        payload = json.loads((settings.runtime_dir / TICK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def has_tick(settings: Settings) -> bool:
    """True when a previous supervisor tick is on disk."""
    return _ticks(settings) is not None


def _reported_release(settings: Settings) -> str | None:
    """Release the live supervisor reported at startup, never the checkout's."""
    try:
        state = restart_mod.process_state(settings) or {}
        live = restart_mod.supervisor_pid(settings)
    except Exception:  # noqa: BLE001 - a health probe must never raise here
        return None
    if state.get("pid") is None or (live is not None and state.get("pid") != live):
        return None
    release = state.get("release")
    return str(release) if release else None


def _check_supervisor(settings: Settings) -> dict:
    info = restart_mod.describe(settings)
    running = info.get("running")
    if running is True:
        release = _reported_release(settings)
        suffix = f", release {release}" if release else ", release unknown"
        return _check(
            "supervisor", True, f"pid {info.get('pid')} ({info.get('state')}){suffix}"
        )
    if running == "unknown_due_to_sandbox":
        return _check(
            "supervisor",
            True,
            f"lock held, pid {info.get('pid')} hidden by the sandbox; log marker proves it started",
        )
    state = info.get("state") or "unknown"
    # A held flock is proof that some process is alive even when the sandbox
    # hides its pid; a dead process releases the lock, so a stale file does not
    # pass this test.
    if restart_mod._lock_held(settings) is True:
        return _check(
            "supervisor",
            True,
            f"lock held; pid {info.get('pid')} hidden by the sandbox (state={state})",
        )
    hint = "run ./agentsctl restart" if state == "stopped" else "run ./agentsctl restart status"
    return _check("supervisor", False, f"not running (state={state}); {hint}")


def _check_tick(settings: Settings, supervisor_ok: bool, *, startup: bool = False) -> dict:
    # A dead/crash-looping supervisor must not hide a stale tick behind "skipped":
    # on 2026-11-23 the loop wrote its last tick at 16:22Z and nobody saw the
    # 6h07m gap because the probe reported the tick check as skipped.
    max_age = settings.get_int("AGENTS_HEALTH_TICK_MAX_S", 300)
    if max_age <= 0:
        return _check("tick", None, "skipped: AGENTS_HEALTH_TICK_MAX_S=0")
    payload = _ticks(settings)
    if payload is None:
        if not supervisor_ok:
            return _check("tick", None, f"skipped: supervisor is not running and no {TICK_FILE} on disk")
        if startup:
            # The supervisor stamps its first tick at the end of the first loop
            # iteration, after this startup pass; a fresh process is not stuck.
            return _check(
                "tick",
                None,
                f"pending: no {TICK_FILE} yet, the first tick lands within one poll interval",
            )
        return _check(
            "tick",
            False,
            f"no {TICK_FILE}: the supervisor has not completed a tick since this checkout started",
        )
    age = time.time() - float(payload.get("epoch") or 0.0)
    if age > max_age:
        cause = (
            "the loop is stuck or the clock jumped"
            if supervisor_ok
            else "the supervisor is not running (crash-looping or stopped)"
        )
        return _check(
            "tick",
            False,
            f"last completed tick {restart_mod.format_age(age)} ago (> {max_age}s); {cause}",
        )
    return _check("tick", True, f"last completed tick {restart_mod.format_age(age)} ago")


def _panel_bind_drift(settings: Settings, live_host: str) -> str | None:
    """Detail when the panel serves loopback while the registry reviews a LAN bind.

    ``web_info`` reports the bind the panel was started with, so a spawn that
    bypassed the reviewed value (a lost ``web.json`` on an older build, a manual
    ``agentsctl web --host 127.0.0.1``) still answered health and reported
    ``panel: ok`` while no LAN peer could connect. Comparing the two values is
    the only check that catches that regression. A missing or broken registry
    has nothing to compare against, so it stays quiet.
    """
    try:
        want_host, want_port = deploy.web_bind(Org.load(settings.org_config_path))
    except Exception:
        return None
    if deploy.is_loopback(want_host) or not deploy.is_loopback(live_host):
        return None
    return (
        f"panel serves loopback {live_host} but system/config/org.json web.host is "
        f"{want_host}:{want_port}; LAN peers cannot connect "
        f"(start it with ./agentsctl web --host {want_host} --port {want_port})"
    )


def _check_panel(settings: Settings, fix: bool) -> dict:
    info = restart_mod.web_info(settings)
    host = info.get("host") or "127.0.0.1"
    port = int(info.get("port") or 8787)
    health = restart_mod._http_health(settings, host, port) if info.get("running") else None

    def unhealthy(detail: str) -> dict:
        if not fix:
            return _check("panel", False, detail)
        before = detail
        try:
            result = restart_mod.ensure_web(settings, timeout=20.0)
        except Exception as exc:  # remediation must not turn into a traceback
            return _check("panel", False, f"{detail}; restart attempt raised {exc}")
        now = restart_mod.web_info(settings)
        probed = restart_mod._http_health(settings, host, port) if now.get("running") else None
        if now.get("running") and probed and probed.get("ok"):
            return _check("panel", True, f"remediated ({before}); {result.get('web')}", remedied=True)
        return _check("panel", False, f"{detail}; remediation failed: {result.get('web')}")

    if not info.get("running"):
        stale = ""
        pid = info.get("pid")
        if fix and pid is not None and not restart_mod._pid_alive(pid):
            for name in ("web.json", "web.lock"):
                try:
                    (settings.runtime_dir / name).unlink()
                except OSError:
                    pass
            stale = f" (cleared stale pid/lock files for pid {pid})"
        return unhealthy(f"panel not running (state={info.get('state')}){stale}")
    if health is None:
        return unhealthy(f"no answer from http://{host}:{port}/api/health")
    if not health.get("ok"):
        return unhealthy(f"panel answered unhealthy: {health}")
    build = restart_mod.build_id(settings)
    served = health.get("build") or info.get("build")
    if build != "unknown" and served and not (
        build.startswith(str(served)) or str(served).startswith(build)
    ):
        return unhealthy(
            f"panel serves build {served} but the checkout is {build}; "
            "the UI is running old code"
        )
    drift = _panel_bind_drift(settings, host)
    if drift:
        return _check("panel", False, drift)
    return _check(
        "panel", True, f"pid {health.get('pid') or info.get('pid')} on {host}:{port}, build {served or '?'}"
    )


def _check_panel_origin(settings: Settings) -> dict:
    """Fail when the ``static/index.html`` served differs from ``origin/main``.

    The panel reads its assets from disk per request, so this compares the file
    the panel would serve against the blob at ``origin/main``. The existing
    ``panel`` check proves the process serves this checkout; together they prove
    the live page is the merged one (#559).
    """
    report = panel_drift.check(settings)
    if report["status"] == "unknown":
        return _check("panel_origin", None, report["detail"])
    return _check(
        "panel_origin",
        report["status"] == "in_sync",
        report["detail"],
    )


def _porcelain(home: Path) -> list[str]:
    """Tracked changes only: an untracked file is not checkout drift.

    Untracked junk at the org root (``replay_pid5.log`` and friends) failed the
    health probe for three days in 2026-12-09..11. ``update`` already ignores
    untracked dirt (``--untracked-files=no``); the probe reports the count apart.
    """
    proc = _git(home, "status", "--porcelain", "--untracked-files=no")
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _untracked(home: Path) -> list[str]:
    proc = _git(home, "ls-files", "--others", "--exclude-standard")
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _unmerged(home: Path) -> list[str]:
    proc = _git(home, "diff", "--name-only", "--diff-filter=U")
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _is_bookkeeping(path: str) -> bool:
    return checkout_guard.is_bookkeeping_path(path)


def _check_checkout(settings: Settings, fix: bool) -> dict:
    report = checkout_guard.inspect(settings.home, fetch=False)
    if report is None:
        return _check("checkout", None, "skipped: not a git checkout")
    expected = settings.get("AGENTS_HEALTH_BRANCH") or "main"
    branch = report.get("branch") or "HEAD"
    head = (report.get("head") or "")[:7]
    dirty = _porcelain(settings.home)
    untracked = _untracked(settings.home)
    conflicts = _unmerged(settings.home)
    code_dirty = [line for line in dirty if not _is_bookkeeping(line[3:].strip())]
    if conflicts:
        return _check(
            "checkout",
            False,
            f"merge conflict in {', '.join(conflicts[:3])}; resolve or abort the merge by hand",
        )
    if branch == expected:
        if code_dirty:
            return _check(
                "checkout",
                False,
                f"on {branch} but {len(code_dirty)} code path(s) modified: "
                f"{', '.join(line[3:].strip() for line in code_dirty[:3])}",
            )
        note = f" on {branch} ({head})"
        if dirty:
            note += f"; {len(dirty)} bookkeeping path(s) dirty"
        if untracked:
            note += f"; {len(untracked)} untracked file(s) ignored"
        return _check("checkout", True, note.strip())
    where = "detached HEAD" if branch == "HEAD" else f"branch {branch!r}"
    if code_dirty:
        return _check(
            "checkout",
            False,
            f"{where} instead of {expected!r} with uncommitted code changes; refusing to switch. "
            f"Fix: commit/stash, then git checkout {expected}",
        )
    if not fix:
        return _check(
            "checkout", False, f"{where} instead of {expected!r} (clean); run ./agentsctl health --fix"
        )
    switch = _git(settings.home, "checkout", expected)
    if switch.returncode != 0:
        detail = (switch.stderr or switch.stdout).strip().splitlines()
        return _check(
            "checkout", False, f"could not check out {expected!r}: {detail[-1] if detail else 'git checkout failed'}"
        )
    after = checkout_guard.inspect(settings.home, fetch=False) or {}
    return _check(
        "checkout",
        True,
        f"remediated: checked out {expected!r} from {where} (now {(after.get('head') or '')[:7]})",
        remedied=True,
    )


def _check_root_strays(settings: Settings) -> dict:
    """Flag agent output left at the checkout root.

    Root-level ``artifacts/`` is tolerated by :func:`checkout_guard.recover`
    but still misplaced; any other untracked top-level path would block a
    fast-forward. Catch both before the next update or restart (2026-12-28).
    """
    try:
        strays = checkout_guard.root_strays(settings.home)
    except Exception as exc:  # a broken probe must report, not crash health
        return _check("root-strays", None, f"probe error: {exc}")
    if strays is None:
        return _check("root-strays", None, "skipped: not a git checkout")
    if not strays:
        return _check("root-strays", True, "no stray checkout-root output")
    return _check(
        "root-strays",
        False,
        f"{len(strays)} untracked checkout-root path(s): {', '.join(strays[:5])}; "
        f"{checkout_guard.STRAY_OUTPUT_REMEDY}",
    )


def _check_stale_lock(settings: Settings, supervisor_ok: bool, fix: bool) -> dict | None:
    """Clear a pid/lock file nobody holds; a held lock is never touched."""
    lock = settings.runtime_dir / "supervisor.lock"
    if supervisor_ok or not lock.exists():
        return None
    held = restart_mod._lock_held(settings)
    if held is not False:
        return None
    if not fix:
        return _check("lock", False, "stale supervisor.lock (no holder); run ./agentsctl health --fix")
    try:
        lock.unlink()
    except OSError as exc:
        return _check("lock", False, f"could not remove stale supervisor.lock: {exc}")
    return _check("lock", True, "remediated: removed stale supervisor.lock", remedied=True)


def _check_actions_policy(settings: Settings) -> dict:
    """Actions ban guard: fail when a checkout has any workflow file.

    Local-only (no network) so the probe stays fast; the ``--remote`` mode of the
    same tool audits GitHub. The tool is loaded by path because ``system/tools``
    is not a package.
    """
    try:
        spec = importlib.util.spec_from_file_location(
            "check_actions_policy", TOOLS_DIR / "check_actions_policy.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        config = json.loads(module.CONFIG.read_text(encoding="utf-8"))
        problems = module.registry_violations(config) + module.local_violations(config)
    except Exception as exc:  # a broken probe must report, not crash health
        return _check("actions-policy", None, f"probe error: {exc}")
    if problems:
        head = "; ".join(problems[:3])
        more = f" (+{len(problems) - 3} more)" if len(problems) > 3 else ""
        return _check("actions-policy", False, head + more)
    return _check("actions-policy", True, "banned: no workflow files")


def _check_office_registry(settings: Settings) -> dict:
    """Fail when the active registry registers projects the shipped registry
    does not assign to this site; those slugs would be ticked forever."""
    from .config import office_registry_drift

    # The shipped baseline lives with the data tree. When the process runs from
    # an immutable release, ``__file__`` is the release snapshot, not the
    # checkout, and comparing it against the checkout's registry reports every
    # home-owned project as office drift.
    shipped = settings.home / "system" / "config" / "org.json"
    try:
        drift = office_registry_drift(settings.org_config_path, shipped)
    except Exception as exc:
        return _check("office-registry", None, f"skipped: {exc}")
    if drift:
        return _check("office-registry", False, "projects outside site allowlist: " + ", ".join(drift))
    return _check("office-registry", True, "projects match shipped site allowlist")


def _check_project_paths(settings: Settings) -> dict:
    """Fail when a configured ``projects.<slug>.path`` does not resolve here.

    Catches a HOME/env drift (the 2026-12-22 ``/home/user/projects/agents``
    incident) before the dispatcher starts failing runs with
    ``run.checkout_missing`` (P7).
    """
    from .config import ConfigError, Org

    if not settings.org_config_path.is_file():
        return _check("project-paths", None, "skipped: no org config")
    try:
        org = Org.load(settings.org_config_path)
    except ConfigError as exc:
        return _check("project-paths", False, f"cannot load org config: {exc}")
    missing: list[str] = []
    checked = 0
    for slug in sorted(org.projects):
        project = org.projects[slug]
        configured = project.workdir(settings.home)
        if configured is None:
            continue
        checked += 1
        if not configured.is_dir():
            missing.append(f"{slug}={configured}")
    if missing:
        return _check(
            "project-paths",
            False,
            "projects.<slug>.path does not resolve: " + ", ".join(missing),
        )
    return _check(
        "project-paths",
        True,
        f"{checked} configured project path(s) resolve",
    )


SELF_IMPROVEMENT_DOC = Path("org") / "SELF-IMPROVEMENT.md"
SELF_IMPROVEMENT_SCHEDULE = schedule_store.SELF_IMPROVEMENT_SCHEDULE

# The doc states the tick cadence as `every: 4h` in code and "every 4 hours" in
# prose, and the budget cap as the `--max-tokens`/`--override-tokens` flags of
# the guard command when a budget segment is present. The guard has carried no
# budget cap since the 2026-12-31 human decision (the segment was removed), so
# an absent cap is valid and only a documented cap in a capless guard is drift.
# All of these drift silently when only the schedule store or only the doc
# changes, which is what this probe exists to catch.
_DOC_EVERY_CODE = re.compile(r"`every:\s*([0-9]+)\s*([hm])`", re.IGNORECASE)
_DOC_EVERY_PROSE = re.compile(r"\bevery\s+([0-9]+)\s*(hours?|minutes?|hrs?|min)\b", re.IGNORECASE)
_DOC_CAP_FLAG = re.compile(r"--(max|override)-tokens\s+([0-9][0-9_]*)")
_EVERY_VALUE = re.compile(r"\s*([0-9]+)\s*([hm])\s*", re.IGNORECASE)


def _as_minutes(value: str) -> int | None:
    match = _EVERY_VALUE.fullmatch(value or "")
    if not match:
        return None
    count = int(match.group(1))
    return count * (60 if match.group(2).lower() == "h" else 1)


def _human_minutes(minutes: int) -> str:
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def _live_schedule(settings: Settings) -> dict | None:
    return schedule_store.find_raw_schedule(
        settings.org_config_path, SELF_IMPROVEMENT_SCHEDULE
    )


def _check_doc_drift(settings: Settings) -> dict:
    """Fail when SELF-IMPROVEMENT.md documents a cap or cadence the schedule store no longer has.

    Read-only: it compares the doc with the active registry and names the doc
    line plus both values, so the fix is to edit whichever side is stale. A
    guard with no budget segment (the post-2026-12-31 state) is valid; a doc
    that still names `--max-tokens` then fails as stale.
    """
    doc_path = settings.home / SELF_IMPROVEMENT_DOC
    try:
        lines = doc_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return _check("doc-drift", None, f"skipped: cannot read {SELF_IMPROVEMENT_DOC}: {exc}")
    schedule = _live_schedule(settings)
    if schedule is None:
        return _check(
            "doc-drift", None, f"skipped: no {SELF_IMPROVEMENT_SCHEDULE} in {settings.org_config_path}"
        )
    if schedule.get("enabled") is False:
        # A locally disabled schedule (e.g. office disables the home-owned tick)
        # keeps its own cadence; the doc describes the enabled site's value.
        return _check(
            "doc-drift", None, f"skipped: {SELF_IMPROVEMENT_SCHEDULE} disabled in {settings.org_config_path}"
        )

    live_every = _as_minutes(str(schedule.get("every") or ""))
    required_every = schedule_store.SELF_IMPROVEMENT_EVERY_MINUTES
    live_caps: dict[str, int] = {}
    for kind, value in _DOC_CAP_FLAG.findall(str(schedule.get("guard") or "")):
        live_caps[kind] = int(value.replace("_", ""))

    problems: list[str] = []
    if live_every != required_every:
        actual = f"every {_human_minutes(live_every)}" if live_every is not None else "no every cadence"
        problems.append(
            f"registry {actual} != required every {schedule_store.SELF_IMPROVEMENT_EVERY} "
            "(human directive msg_17978021467096c23b5)"
        )
    for number, line in enumerate(lines, start=1):
        for match in _DOC_EVERY_CODE.finditer(line):
            raw = f"{match.group(1)}{match.group(2)}"
            documented = _as_minutes(raw)
            if documented is None or live_every is None:
                continue
            if documented != live_every:
                problems.append(
                    f"line {number}: cadence {raw} != registry every {_human_minutes(live_every)}"
                )
        for match in _DOC_EVERY_PROSE.finditer(line):
            unit = match.group(2).lower()
            documented = int(match.group(1)) * (1 if unit.startswith("min") else 60)
            if live_every is None:
                continue
            if documented != live_every:
                problems.append(
                    f"line {number}: cadence 'every {match.group(1)} {match.group(2)}' "
                    f"!= registry every {_human_minutes(live_every)}"
                )
        for kind, value in _DOC_CAP_FLAG.findall(line):
            documented = int(value.replace("_", ""))
            live = live_caps.get(kind)
            if live is None:
                if not live_caps:
                    problems.append(
                        f"line {number}: --{kind}-tokens {documented} documented but "
                        "registry guard has no budget cap"
                    )
                continue  # registry omits an optional flag; documented value stands alone
            if documented != live:
                problems.append(
                    f"line {number}: --{kind}-tokens {documented} != registry {live}"
                )

    if problems:
        detail = "; ".join(problems)
        if live_caps:
            detail += " (registry: " + ", ".join(
                f"--{kind}-tokens {value}" for kind, value in sorted(live_caps.items())
            ) + ")"
        return _check("doc-drift", False, detail)
    if live_every is None and not live_caps:
        return _check("doc-drift", None, "skipped: registry has no cadence or cap to compare")
    compared = [f"every {_human_minutes(live_every)}"] if live_every else []
    compared += [f"--{kind}-tokens {value}" for kind, value in sorted(live_caps.items())]
    if not live_caps:
        compared.append("no budget cap in guard")
    return _check("doc-drift", True, "docs match registry: " + ", ".join(compared))


def _check_disk(settings: Settings, conn) -> dict:
    """Cheap statvfs probe for configured disk roots; warns in detail, fails below fail."""
    try:
        report = diskmon.check_health(settings, conn=conn)
    except Exception as exc:
        return _check("disk", None, f"skipped: disk probe failed: {exc}")
    if report.get("skipped"):
        return _check("disk", None, f"skipped: {report['skipped']}")
    detail = diskmon.describe_space(report)
    if report.get("status") in ("warn", "fail"):
        top = diskmon.saved_top(settings, 3)
        if top:
            detail += "; top: " + ", ".join(
                f"{row.get('name')} {diskmon._human_bytes(float(row.get('bytes') or 0))}"
                for row in top
            )
    if report.get("status") == "fail":
        return _check("disk", False, detail)
    if report.get("status") == "warn":
        return _check("disk", True, "WARN " + detail)
    return _check("disk", True, detail)


def _check_backlog(settings: Settings, conn) -> dict:
    if conn is None:
        return _check("backlog", None, "skipped: no database")
    from .inbox import counts

    states = counts(conn)
    dead = int(states.get("dead", 0)) + int(states.get("failed", 0))
    queued = int(states.get("queued", 0))
    dead_max = settings.get_int("AGENTS_HEALTH_DEAD_MAX", 5)
    queued_max = settings.get_int("AGENTS_HEALTH_QUEUED_MAX", 250)
    problems = []
    if dead > dead_max:
        problems.append(f"{dead} dead/failed messages (> {dead_max})")
    if queued > queued_max:
        problems.append(f"{queued} queued (> {queued_max})")
    if problems:
        return _check(
            "backlog",
            False,
            "; ".join(problems) + ": inspect with ./agentsctl ls --state dead,queued",
        )
    return _check("backlog", True, f"dead/failed {dead}, queued {queued}")


ROUTING_WARN_ACTION = "action.routing_warn"
ROUTING_WARNED_ACTION = "run.routing_warned"
ROUTING_WARN_DAYS = 7


def routing_warn_report(
    settings: Settings,
    *,
    days: int = ROUTING_WARN_DAYS,
    now: float | None = None,
    conn=None,
) -> dict:
    """Count warn-only routing mismatches in the audit log over ``days``.

    Reads ``action.routing_warn`` rows (and ``run.routing_warned``) from the
    runtime DB and ranks the recipient/category pairs. Warn-only routing does
    not fail health; this makes the weekly count visible instead of letting the
    table drift unobserved.
    """
    own_conn = conn is None
    if own_conn:
        conn = _open_db(settings)
    try:
        cutoff = db.iso(
            datetime.fromtimestamp(
                (time.time() if now is None else now) - days * 86400,
                timezone.utc,
            )
        )
        report = {
            "window_days": days,
            "since": cutoff,
            "warnings": 0,
            "run_warnings": 0,
            "top": [],
        }
        if conn is None:
            report["skipped"] = "no database"
            return report
        try:
            rows = conn.execute(
                "SELECT detail_json FROM audit WHERE action = ? AND ts >= ?",
                (ROUTING_WARN_ACTION, cutoff),
            ).fetchall()
            run_row = conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = ? AND ts >= ?",
                (ROUTING_WARNED_ACTION, cutoff),
            ).fetchone()
        except Exception as exc:
            report["skipped"] = f"audit query failed: {exc}"
            return report
        report["run_warnings"] = int(run_row[0] or 0) if run_row else 0
        pairs: dict[tuple[str, str], int] = {}
        for row in rows:
            report["warnings"] += 1
            detail = db.loads(row[0], {}) or {}
            if not isinstance(detail, dict):
                detail = {}
            to = str(detail.get("to") or "unknown")
            category = str(detail.get("category") or "unknown")
            pairs[(to, category)] = pairs.get((to, category), 0) + 1
        report["top"] = [
            {"to": to, "category": category, "count": count}
            for (to, category), count in sorted(
                pairs.items(), key=lambda item: (-item[1], item[0])
            )[:5]
        ]
        return report
    finally:
        if own_conn and conn is not None:
            conn.close()


def _check_memory_warnings(settings: Settings, conn) -> dict:
    """Surface the latest garden size warnings outside the audit row (warn-only)."""
    if conn is None:
        return _check("memory-warnings", None, "skipped: no database")
    try:
        row = conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'memory.garden' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except Exception as exc:  # a broken audit read must not fail health
        return _check("memory-warnings", None, f"skipped: {exc}")
    if row is None:
        return _check("memory-warnings", None, "skipped: no memory.garden report yet")
    try:
        report = json.loads(row["detail_json"] or "{}")
    except (TypeError, ValueError):
        return _check("memory-warnings", None, "skipped: latest memory.garden report unreadable")
    warnings = report.get("warnings") if isinstance(report, dict) else None
    if not isinstance(warnings, list) or not warnings:
        return _check("memory-warnings", True, "no garden warnings")
    parts: list[str] = []
    for warning in warnings:
        if not isinstance(warning, dict):
            continue
        kind = str(warning.get("kind") or "warning")
        where = warning.get("path") or f"{warning.get('rows')} rows"
        limit = warning.get("limit")
        parts.append(f"{kind} {where} > {limit}" if limit is not None else f"{kind} {where}")
    detail = "; ".join(parts) or f"{len(warnings)} garden warning(s)"
    return _check("memory-warnings", True, "WARN " + detail)


def _check_routing_warn(settings: Settings, conn) -> dict:
    report = routing_warn_report(settings, conn=conn)
    if report.get("skipped"):
        return _check("routing-warn", None, f"skipped: {report['skipped']}")
    detail = (
        f"{report['warnings']} action.routing_warn in {report['window_days']}d"
        f" (run.routing_warned {report['run_warnings']})"
    )
    if report["top"]:
        detail += "; top: " + ", ".join(
            f"{row['to']} {row['category']} {row['count']}" for row in report["top"]
        )
    if report["warnings"]:
        return _check("routing-warn", True, "WARN " + detail)
    return _check("routing-warn", True, detail)


def _open_db(settings: Settings):
    if not settings.db_path.exists():
        return None
    try:
        return db.connect(settings.db_path)
    except Exception:
        return None


def _check_cli_version(settings: Settings) -> dict:
    """Report the payload version against the pinned version (item 7).

    The pin is a reviewed *trailing record*, not a selector: a launcher resolves
    its payload from the shared ``~/.cache/copilot/pkg`` cache, so a newer cached
    payload wins over ``AGENTS_COPILOT_BIN`` and the pin legitimately lags each
    upstream release. A newer payload therefore reports ok (refresh the pin after
    review) instead of FAIL; only a payload *older* than the pin is a failure.
    The install label is reported because ``session.start`` records it, not the
    payload.
    """
    expected = version_pin.pinned_version()
    if not expected:
        return _check("cli_version", False, "missing or invalid system/config/copilot-version.txt")
    launcher = settings.copilot_bin
    try:
        completed = subprocess.run(
            [launcher, "--version"], capture_output=True, text=True, timeout=25
        )
    except FileNotFoundError:
        return _check("cli_version", None, f"skipped: {launcher} not on PATH; pinned {expected}")
    except Exception as exc:
        return _check("cli_version", None, f"skipped: probe failed: {exc}")
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    first = output.splitlines()[0] if output else ""
    if completed.returncode != 0:
        return _check(
            "cli_version", None, f"skipped: {launcher} --version exited {completed.returncode}"
        )
    label = version_pin.launcher_label(launcher)
    if label and label != expected:
        detail = (
            f"{first} (pinned {expected}; launcher label {label} resolves the pinned"
            " payload from the shared cache)"
        )
    else:
        detail = f"{first} (pinned {expected})"
    if version_pin.matches(first):
        return _check("cli_version", True, detail)
    if version_pin.is_newer(first, expected):
        return _check(
            "cli_version",
            True,
            f"{first} is newer than the pinned {expected}; the pin is a reviewed"
            " trailing record, not a selector: runs launch AGENTS_COPILOT_BIN and"
            " the launcher resolves its payload from the shared"
            " ~/.cache/copilot/pkg cache, so a newer cached payload wins. Refresh"
            " system/config/copilot-version.txt after review"
            + (f" (launcher label {label})" if label else ""),
        )
    return _check(
        "cli_version",
        False,
        f"reported {first!r} is older than the pinned {expected}; the host is behind"
        " the reviewed pin, which no cached payload explains. Install the pinned"
        f" build (npm install --prefix runtime/cli/{expected}"
        f" @github/copilot@{expected}) or update system/config/copilot-version.txt"
        " after review"
        + (f" (launcher label {label})" if label else ""),
    )


def _check_cli_lanes(settings: Settings) -> dict:
    """Assert every per-lane CLI override is installed and reports its version.

    A missing install fails every run on that lane, so a merged trial pin that
    was never installed must be loud in health rather than only in one agent's
    dead-lettered runs. No override configured keeps today's report unchanged.
    """
    try:
        org = Org.load(settings.org_config_path)
    except Exception as exc:  # a broken probe must report, not crash health
        return _check("cli-lanes", None, f"skipped: {exc}")
    lanes = [
        (name, agent.cli_version)
        for name, agent in sorted(org.agents.items())
        if agent.cli_version
    ]
    if not lanes:
        return _check("cli-lanes", True, "no per-lane CLI override")
    problems: list[str] = []
    for name, version in lanes:
        launcher = version_pin.versioned_launcher(
            settings.home, version, settings.get(version_pin.VERSIONS_DIR_ENV)
        )
        if not launcher.exists():
            prefix = launcher.parents[2]
            problems.append(
                f"{name}: {launcher} missing"
                f" (npm install --prefix {prefix} @github/copilot@{version})"
            )
            continue
        try:
            completed = subprocess.run(
                [str(launcher), "--version"], capture_output=True, text=True, timeout=25
            )
        except Exception as exc:
            problems.append(f"{name}: probe failed: {exc}")
            continue
        output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        first = output.splitlines()[0] if output else ""
        if completed.returncode != 0:
            problems.append(f"{name}: {launcher} --version exited {completed.returncode}")
        elif not version_pin.matches_version(first, version):
            problems.append(f"{name}: reported {first!r} != {version}")
    if problems:
        return _check("cli-lanes", False, "; ".join(problems))
    return _check("cli-lanes", True, ", ".join(f"{name}={version}" for name, version in lanes))


# -- prompt-knob liveness (SI-107) ------------------------------------------
#
# A knob can be "on" in org.json and still contribute nothing: the default was
# zero, the key did not reach ``Org.load``, or the block came out empty for
# every run. Trace evidence showed repo_map, skills_index, journal_injected and
# history at 0 in 700/700 assemblies while the health probe stayed green, so
# this report turns that silence into a failing count.

LIVENESS_DAYS = 7
LIVENESS_KNOBS = ("repo_map", "skills_index", "journal_injected", "dedupe", "history")


def _positive(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _trace_stamp(value: object) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return db.parse_iso(text).timestamp()
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def prompt_liveness_counts(
    settings: Settings, *, days: int = LIVENESS_DAYS, now: float | None = None
) -> dict:
    """Count prompt assemblies and the ones where each knob was nonzero.

    Reads only ``prompt.assembled`` trace lines inside the window. A run whose
    ``events.jsonl`` has not been touched since the cutoff cannot hold a fresh
    line, so its contents are never parsed.
    """
    cutoff = (time.time() if now is None else now) - days * 86400
    counts = {name: 0 for name in LIVENESS_KNOBS}
    counts.update({"assemblies": 0, "history_compacted": 0})
    try:
        runs = trace_store.runs_dir(settings.runtime_dir)
        paths = sorted(runs.glob(f"*/{trace_store.TRACE_FILENAME}"))
    except OSError:
        paths = []
    for path in paths:
        try:
            if path.stat().st_mtime < cutoff:
                continue
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                if "prompt.assembled" not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("step") != "prompt.assembled":
                    continue
                stamp = _trace_stamp(event.get("ts"))
                if stamp is None or stamp < cutoff:
                    continue
                counts["assemblies"] += 1
                if _positive(event.get("repo_map_bytes")):
                    counts["repo_map"] += 1
                if _positive(event.get("skills_index_items")) or _positive(
                    event.get("skills_index_bytes")
                ):
                    counts["skills_index"] += 1
                if _positive(event.get("journal_injected")):
                    counts["journal_injected"] += 1
                if _positive(event.get("deduped")):
                    counts["dedupe"] += 1
                compacted = _positive(event.get("history_compacted"))
                if compacted:
                    counts["history_compacted"] += 1
                if compacted or _positive(event.get("history_turns")):
                    counts["history"] += 1
    return counts


def _liveness_config_sections(org: Org | None) -> dict[str, dict]:
    """Raw ``prompt`` and ``limits`` sections, falling back to the loaded Org."""
    if org is None:
        return {}
    sections: dict[str, dict] = {}
    source = getattr(org, "source", None)
    if source:
        try:
            raw = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            for section in ("prompt", "limits"):
                value = raw.get(section)
                if isinstance(value, dict):
                    sections[section] = dict(value)
    for section in ("prompt", "limits"):
        value = sections.setdefault(section, {})
        loaded = getattr(org, section, None)
        if isinstance(loaded, dict):
            value.update(loaded)
    return sections


def _liveness_configured(
    org: Org | None, config_key: str | None, sections: dict[str, dict]
) -> bool:
    if org is None or not config_key:
        return False
    section, _, key = config_key.partition(".")
    values = sections.get(section)
    return isinstance(values, dict) and key in values


def _liveness_rows(
    settings: Settings, counts: dict, days: int
) -> tuple[list[dict], str | None]:
    """One row per knob: its nonzero count, its configured budget and its verdict."""
    from . import context_budget, prompt_blocks

    org = None
    config_error = None
    try:
        org = Org.load(settings.org_config_path)
    except Exception as exc:  # noqa: BLE001 - a report must name the gap, not raise
        config_error = str(exc)
    limits = getattr(org, "limits", None) or {}
    if org is not None:
        repo_cap = prompt_blocks._repo_map_limit(org)
        skills_cap = prompt_blocks._skills_limit(org)
        journal_cap = prompt_blocks._context_journal_limit(org)
        keep_turns = context_budget.compact_after_turns(settings, limits)
    else:
        repo_cap = skills_cap = journal_cap = keep_turns = None

    sections = _liveness_config_sections(org)
    assemblies = counts["assemblies"]
    specs = (
        ("repo_map", "prompt.repo_map_bytes", repo_cap, "cap"),
        ("skills_index", "prompt.skills_bytes", skills_cap, "cap"),
        ("journal_injected", "prompt.journal_limit", journal_cap, "limit"),
        ("dedupe", None, None, None),
        ("history", "limits.context_compact_after_turns", keep_turns, "keep_turns"),
    )
    rows: list[dict] = []
    for name, config_key, cap, label in specs:
        nonzero = counts[name]
        if name == "history":
            counted = f"{nonzero}/{assemblies} nonzero, compacted {counts['history_compacted']}"
        else:
            counted = f"{nonzero}/{assemblies} nonzero"
        if cap is None:
            detail = counted
        else:
            detail = f"{counted} ({label} {cap})"
        if org is not None and not _liveness_configured(org, config_key, sections):
            ok = None
            state = "not_configured"
            key_name = config_key or "prompt.*"
            detail = f"not_configured: no {key_name} config value; {detail}"
        elif config_key and cap is not None and cap <= 0:
            ok = False
            state = "disabled"
            detail = f"disabled by config {config_key}={cap}: {counted}"
        elif assemblies == 0:
            ok = None
            state = "no_data"
            detail = f"{detail}; no prompt assemblies in the last {days}d"
        elif nonzero == 0:
            ok = False
            state = "inert"
            detail = f"inert: 0/{assemblies} nonzero in the last {days}d"
        else:
            ok = True
            state = "ok"
        rows.append(
            {
                "name": name,
                "nonzero": nonzero,
                "assemblies": assemblies,
                "ok": ok,
                "state": state,
                "status": state,
                "config_key": config_key,
                "detail": detail,
            }
        )
    return rows, config_error


def liveness_report(
    settings: Settings, *, days: int = LIVENESS_DAYS, now: float | None = None
) -> dict:
    """Report every prompt knob's 7-day nonzero count and fail an inert one.

    Unlike :func:`verify` this is read-only and never alerts: it exists to make
    a zero-contribution knob visible on demand. A knob configured to 0 is a
    failure even with no trace evidence, so a fixture with
    ``prompt.repo_map_bytes=0`` exits nonzero deterministically.
    """
    counts = prompt_liveness_counts(settings, days=days, now=now)
    rows, config_error = _liveness_rows(settings, counts, days)
    failures = [f"{row['name']}: {row['detail']}" for row in rows if row["ok"] is False]
    cutoff = (time.time() if now is None else now) - days * 86400
    report = {
        "ok": not failures,
        "checked_at": db.iso(),
        "window_days": days,
        "since": db.iso(datetime.fromtimestamp(cutoff, timezone.utc)),
        "assemblies": counts["assemblies"],
        "knobs": rows,
        "failures": failures,
    }
    if config_error:
        report["config_error"] = config_error
    return report


def print_liveness(report: dict) -> None:
    print(f"prompt assemblies, last {report['window_days']}d: {report['assemblies']}")
    for knob in report["knobs"]:
        mark = "skip" if knob["ok"] is None else ("ok  " if knob["ok"] else "FAIL")
        print(f"{mark} {knob['name']:<16} {knob['detail']}")
    if report.get("config_error"):
        print(f"note: org config unavailable: {report['config_error']}")
    if report["ok"]:
        print("liveness: ok")
    else:
        print(f"liveness: FAIL ({len(report['failures'])} knob(s) inert)")


def _prior_failing_checks(settings: Settings) -> dict[str, dict]:
    """Checks that failed in the last persisted report, keyed by name.

    A skip (``ok=None``) only means the probe could not judge the check, not
    that the host recovered. Carrying a previous FAIL forward keeps a
    sandboxed probe (for example ``cli_version`` with no ``copilot`` on PATH)
    from overwriting runtime/selfcheck.json with a false healthy verdict.
    """
    try:
        payload = json.loads(
            (settings.runtime_dir / STATE_FILE).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    checks = payload.get("checks") if isinstance(payload, dict) else None
    if not isinstance(checks, list):
        return {}
    return {
        str(check["name"]): check
        for check in checks
        if isinstance(check, dict)
        and check.get("name")
        and check.get("ok") is False
    }


def verify(
    settings: Settings,
    *,
    conn=None,
    fix: bool = False,
    probe_panel: bool = True,
    announce: bool = True,
    startup: bool = False,
) -> dict:
    """Run every check, apply the safe remediations, persist and announce.

    ``fix`` performs only reversible repairs. ``announce`` writes the loud
    supervisor journal entry; a probe passes ``False`` so an external monitor
    polling every minute cannot spam the journal. ``startup`` marks the
    post-restart pass, where a missing tick is pending rather than failed.
    """
    own_conn = conn is None
    if own_conn:
        conn = _open_db(settings)
    try:
        supervisor = _check_supervisor(settings)
        checks = [supervisor]
        tick = _check_tick(settings, supervisor["ok"] is True, startup=startup)
        checks.append(tick)
        if probe_panel:
            checks.append(_check_panel(settings, fix))
        else:
            checks.append(_check("panel", None, "skipped: --no-panel"))
        checks.append(_check_panel_origin(settings))
        checks.append(_check_checkout(settings, fix))
        checks.append(_check_root_strays(settings))
        checks.append(_check_disk(settings, conn))
        checks.append(_check_cli_version(settings))
        checks.append(_check_cli_lanes(settings))
        stale = _check_stale_lock(settings, supervisor["ok"] is True, fix)
        if stale is not None:
            checks.append(stale)
        checks.append(_check_backlog(settings, conn))
        checks.append(_check_actions_policy(settings))
        checks.append(_check_office_registry(settings))
        checks.append(_check_project_paths(settings))
        checks.append(_check_doc_drift(settings))
        checks.append(_check_memory_warnings(settings, conn))
        checks.append(_check_routing_warn(settings, conn))
        prior_failures = _prior_failing_checks(settings)
        for check in checks:
            previous = prior_failures.get(check["name"])
            if check["ok"] is None and previous is not None:
                check["ok"] = False
                check["detail"] = (
                    f"{previous.get('detail', 'failed in the previous report')}"
                    f" (preserved from the previous report; this probe skipped: {check['detail']})"
                )
        failures = [c for c in checks if c["ok"] is False]
        report = {
            "ok": not failures,
            "checked_at": db.iso(),
            "build": restart_mod.build_id(settings),
            "release": _reported_release(settings),
            "checks": checks,
            "failures": [f"{c['name']}: {c['detail']}" for c in failures],
        }
        try:
            settings.ensure_dirs()
            write_json_atomic(settings.runtime_dir / STATE_FILE, report)
        except Exception:
            pass
        if not report["ok"]:
            _alert_unhealthy(settings, report, conn)
        if announce:
            _announce(settings, report, conn)
        return report
    finally:
        if own_conn and conn is not None:
            conn.close()


def _alert_unhealthy(settings: Settings, report: dict, conn=None) -> None:
    """Mail the human once per unhealthy incident, even on a read-only probe.

    The 16:22Z-22:29Z crashloop was silent: the supervisor wrote 6005
    tracebacks and no agent or mail said so. ``notifier.alert_once`` dedupes so
    a monitor polling every minute still produces one email.
    """
    # Disk warnings/failures alert through diskmon.alert_space with the top
    # offenders; keeping it out of this key avoids a duplicate mail.
    names = sorted(
        c["name"] for c in report["checks"] if c["ok"] is False and c["name"] != "disk"
    )
    if not names:
        return
    body = "\n".join(f"FAIL {failure}" for failure in report["failures"])
    try:
        notifier.alert_once(
            settings,
            "health:" + "|".join(names),
            f"org unhealthy: {', '.join(names)}",
            f"{body}\n\nbuild {report['build']}; run ./agentsctl health --fix",
            conn=conn,
        )
    except Exception as exc:  # the probe must still answer with a report
        print(f"health alert failed: {exc}", file=sys.stderr)


def _announce(settings: Settings, report: dict, conn) -> None:
    remedied = [c for c in report["checks"] if c.get("remedied")]
    if not report["ok"]:
        lines = [
            "",
            "=" * 72,
            "SELF-CHECK FAILED: the org is not fully up after the restart",
            f"build {report['build']} at {report['checked_at']}",
            "=" * 72,
            *[f"  FAIL {failure}" for failure in report["failures"]],
            "  Run: ./agentsctl health --fix   (safe repairs only)",
            "  Runbook: system/deploy/README.md#bring-the-org-back-up",
            "=" * 72,
            "",
        ]
        text = "\n".join(lines)
        print(text, file=sys.stderr)
        try:
            settings.ensure_dirs()
            with (settings.logs_dir / JOURNAL_FILE).open("a", encoding="utf-8") as handle:
                handle.write(f"[{report['checked_at']}] unhealthy\n{text}\n")
        except OSError:
            pass
        if conn is not None:
            try:
                db.audit(conn, "supervisor", "selfcheck.failed", None, report)
            except Exception:
                pass
    elif remedied:
        detail = "; ".join(f"{c['name']}: {c['detail']}" for c in remedied)
        print(f"[{db.iso()}] self-check remediated: {detail}", file=sys.stderr)
        try:
            settings.ensure_dirs()
            with (settings.logs_dir / JOURNAL_FILE).open("a", encoding="utf-8") as handle:
                handle.write(f"[{report['checked_at']}] remediated {detail}\n")
        except OSError:
            pass
        if conn is not None:
            try:
                db.audit(conn, "supervisor", "selfcheck.remediated", None, report)
            except Exception:
                pass


def print_report(report: dict) -> None:
    for check in report["checks"]:
        if check["ok"] is None:
            mark = "skip"
        else:
            mark = "ok  " if check["ok"] else "FAIL"
        print(f"{mark} {check['name']:<10} {check['detail']}")
    print("healthy" if report["ok"] else f"unhealthy ({len(report['failures'])} check(s) failed)")
