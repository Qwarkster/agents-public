"""Proactive disk-space and project-growth monitoring.

The 2026-12-16 /dev/sda5 exhaustion incident filled the filesystem while
project worktree data grew to ~131 GiB and nothing warned the human.  Two
different cadences cover the problem:

* :func:`space_report` is a cheap ``statvfs`` probe for configured filesystems.
  ``./agentsctl health`` runs it on every supervisor self-check tick and fails
  below the fail threshold so the persisted self-check and panel see it.
* :func:`growth_report` walks the immediate children of the projects root and
  project worktree directories with a bounded depth.  It is intentionally part
  of the scheduled zero-LLM maintenance tick, never the five-minute health
  probe.  The last sample is persisted in ``runtime/disk-monitor.json`` so a
  later tick can flag absolute-size caps and rapid growth since the sample.

Alerts go through :func:`notifier.alert_once` (outbox/mail delivery and the
``runtime/health-alerts.json`` watermark).  The alert key is stable while the
severity and offender set are unchanged, so steady state does not resend mail.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db, notifier
from .config import Settings, write_json_atomic

GIB = 1024 * 1024 * 1024
MIB = 1024 * 1024
STATE_FILE = "disk-monitor.json"

DEFAULT_CONFIG: dict = {
    "roots": [],
    "warn_free_percent": 20.0,
    "warn_free_gib": 20.0,
    "fail_free_percent": 10.0,
    "fail_free_gib": 10.0,
    "project_root": None,
    "entry_cap_gib": 20.0,
    "growth_ratio": 0.5,
    "growth_delta_gib": 10.0,
    "growth_min_gib": 0.0625,
    "max_depth": 4,
    "top": 5,
    "scan_min_interval_s": 21600,
}

_ENV_KEYS = {
    "warn_free_percent": ("AGENTS_DISK_WARN_FREE_PERCENT", float),
    "warn_free_gib": ("AGENTS_DISK_WARN_FREE_GIB", float),
    "fail_free_percent": ("AGENTS_DISK_FAIL_FREE_PERCENT", float),
    "fail_free_gib": ("AGENTS_DISK_FAIL_FREE_GIB", float),
    "project_root": ("AGENTS_DISK_PROJECT_ROOT", str),
    "entry_cap_gib": ("AGENTS_DISK_ENTRY_CAP_GIB", float),
    "growth_ratio": ("AGENTS_DISK_GROWTH_RATIO", float),
    "growth_delta_gib": ("AGENTS_DISK_GROWTH_DELTA_GIB", float),
    "growth_min_gib": ("AGENTS_DISK_GROWTH_MIN_GIB", float),
    "max_depth": ("AGENTS_DISK_MAX_DEPTH", int),
    "top": ("AGENTS_DISK_TOP", int),
    "scan_min_interval_s": ("AGENTS_DISK_SCAN_MIN_INTERVAL_S", int),
}


def _coerce(value: object, kind: type) -> object | None:
    try:
        if kind is str:
            text = str(value).strip()
            return text or None
        if kind is int:
            if isinstance(value, bool):
                return None
            return int(value)
        if kind is float:
            if isinstance(value, bool):
                return None
            return float(value)
    except (TypeError, ValueError):
        return None
    return value


def _as_roots(value: object) -> list[str]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        return []
    return [item.strip() for item in items if item.strip()]


def _resolve_config_path(raw: str, home: Path) -> str:
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        path = (Path(home) / path).resolve()
    return str(path)


def load_config(settings: Settings) -> dict:
    """Defaults merged with ``disk`` in org.json, then environment overrides."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["roots"] = list(DEFAULT_CONFIG["roots"])
    try:
        raw = json.loads(Path(settings.org_config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    block = raw.get("disk") if isinstance(raw, dict) else None
    if isinstance(block, dict):
        for key in DEFAULT_CONFIG:
            if key not in block or block[key] is None:
                continue
            if key == "roots":
                cfg["roots"] = _as_roots(block[key])
            else:
                cfg[key] = block[key]

    roots_env = settings.get("AGENTS_DISK_ROOTS")
    if roots_env:
        cfg["roots"] = _as_roots(
            [item for item in roots_env.split(os.pathsep) if item.strip()]
        )
    for key, (env_key, kind) in _ENV_KEYS.items():
        raw_env = settings.get(env_key)
        if raw_env is None or not str(raw_env).strip():
            continue
        parsed = _coerce(raw_env, kind)
        if parsed is not None:
            cfg[key] = parsed

    cfg["roots"] = [
        _resolve_config_path(item, settings.home)
        for item in _as_roots(cfg.get("roots"))
    ]
    for key, default, low, high in (
        ("warn_free_percent", 20.0, 0.0, 100.0),
        ("warn_free_gib", 20.0, 0.0, None),
        ("fail_free_percent", 10.0, 0.0, 100.0),
        ("fail_free_gib", 10.0, 0.0, None),
        ("entry_cap_gib", 20.0, 0.0, None),
        ("growth_ratio", 0.5, 0.0, None),
        ("growth_delta_gib", 10.0, 0.0, None),
        ("growth_min_gib", 0.0625, 0.0, None),
    ):
        value = _coerce(cfg.get(key), float)
        if value is None:
            value = default
        value = max(low, value)
        if high is not None:
            value = min(high, value)
        cfg[key] = value
    for key, default, low, high in (
        ("max_depth", 4, 0, 64),
        ("top", 5, 1, 50),
        ("scan_min_interval_s", 21600, 0, None),
    ):
        value = _coerce(cfg.get(key), int)
        if value is None:
            value = default
        value = max(low, value)
        if high is not None:
            value = min(high, value)
        cfg[key] = value
    project_root = _coerce(cfg.get("project_root"), str)
    cfg["project_root"] = (
        _resolve_config_path(project_root, settings.home) if project_root else None
    )
    return cfg


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(now: datetime | float | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def _human_bytes(value: float) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def _usage(root: Path) -> dict:
    st = os.statvfs(root)
    total = st.f_frsize * st.f_blocks
    free = st.f_frsize * st.f_bavail
    dev = os.stat(root).st_dev
    return {"total": total, "free": free, "dev": dev}


def space_report(
    settings: Settings,
    *,
    roots: list[str] | None = None,
    config: dict | None = None,
) -> dict:
    """Report free/total bytes and warn/fail status for each configured root."""
    cfg = config or load_config(settings)
    configured = _as_roots(roots) if roots is not None else cfg["roots"]
    thresholds = {
        "warn_free_percent": cfg["warn_free_percent"],
        "warn_free_gib": cfg["warn_free_gib"],
        "fail_free_percent": cfg["fail_free_percent"],
        "fail_free_gib": cfg["fail_free_gib"],
    }
    report: dict = {
        "ok": True,
        "status": "skipped",
        "spaces": [],
        "errors": [],
        "thresholds": thresholds,
        "roots": [str(Path(item).expanduser()) for item in configured],
    }
    if not configured:
        report["skipped"] = "no disk roots configured"
        return report

    warn_bytes = cfg["warn_free_gib"] * GIB
    fail_bytes = cfg["fail_free_gib"] * GIB
    warn_pct = cfg["warn_free_percent"]
    fail_pct = cfg["fail_free_percent"]
    seen: set[object] = set()
    for raw in configured:
        root = Path(raw).expanduser()
        try:
            usage = _usage(root)
        except OSError as exc:
            report["errors"].append(f"{root}: {exc}")
            continue
        dev = usage.get("dev", str(root))
        if dev in seen:
            continue
        seen.add(dev)
        total = int(usage["total"])
        free = int(usage["free"])
        percent = round(free * 100.0 / total, 2) if total > 0 else 0.0
        if percent < fail_pct or free < fail_bytes:
            status = "fail"
        elif percent < warn_pct or free < warn_bytes:
            status = "warn"
        else:
            status = "ok"
        report["spaces"].append(
            {
                "root": str(root),
                "total_bytes": total,
                "free_bytes": free,
                "used_bytes": max(0, total - free),
                "used_percent": round(100.0 - percent, 2) if total > 0 else 0.0,
                "free_percent": percent,
                "status": status,
                "ok": status == "ok",
            }
        )
    if not report["spaces"]:
        report["skipped"] = "no readable disk roots"
        return report
    statuses = [item["status"] for item in report["spaces"]]
    if "fail" in statuses:
        report["status"] = "fail"
    elif "warn" in statuses:
        report["status"] = "warn"
    else:
        report["status"] = "ok"
    report["ok"] = report["status"] == "ok"
    return report


def describe_space(report: dict) -> str:
    if report.get("skipped"):
        return str(report["skipped"])
    parts = []
    for item in report.get("spaces", []):
        parts.append(
            f"{item['root']}: {_human_bytes(item['free_bytes'])} free of "
            f"{_human_bytes(item['total_bytes'])} "
            f"({item['free_percent']:.1f}% free, {item['status']})"
        )
    if report.get("errors"):
        parts.append("; ".join(report["errors"]))
    return "; ".join(parts)


def state_path(settings: Settings) -> Path:
    return Path(settings.runtime_dir) / STATE_FILE


def load_state(settings: Settings) -> dict:
    try:
        payload = json.loads(state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _entry_sizes(state: dict) -> dict[str, dict]:
    entries = state.get("entries")
    result: dict[str, dict] = {}
    if isinstance(entries, dict):
        for name, value in entries.items():
            if isinstance(value, dict):
                try:
                    size = int(value.get("bytes", 0))
                except (TypeError, ValueError):
                    continue
                result[str(name)] = {"bytes": size, "path": str(value.get("path") or name)}
            else:
                try:
                    size = int(value)
                except (TypeError, ValueError):
                    continue
                result[str(name)] = {"bytes": size, "path": str(name)}
    return result


def saved_top(settings: Settings, limit: int | None = None) -> list[dict]:
    """Top consumers from the persisted sample, without touching the filesystem."""
    state = load_state(settings)
    entries = _entry_sizes(state)
    if entries:
        rows = [
            {"name": name, "path": item["path"], "bytes": item["bytes"]}
            for name, item in entries.items()
        ]
        rows.sort(key=lambda row: (-row["bytes"], row["name"]))
        if limit is None:
            limit = int(load_config(settings)["top"])
        return rows[: max(1, int(limit))]
    top = state.get("top")
    if isinstance(top, list):
        return [row for row in top if isinstance(row, dict)]
    return []


def _is_worktree_root(name: str) -> bool:
    return name.endswith(".worktrees") or name.endswith("-worktrees")


def tree_bytes(path: Path, max_depth: int) -> int:
    """Total regular-file bytes at or above ``path``, bounded to ``max_depth``.

    Depth 0 counts files directly inside ``path``; each subdirectory increments
    the depth.  Symlinks are never followed and unreadable entries are skipped,
    so a racing worktree removal cannot break the scan.
    """
    total = 0
    stack: list[tuple[Path, int]] = [(Path(path), 0)]
    while stack:
        current, depth = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth < max_depth:
                        stack.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _measure(settings: Settings, cfg: dict) -> dict[str, dict]:
    root_value = cfg.get("project_root")
    if not root_value:
        return {}
    root = Path(str(root_value)).expanduser()
    if not root.is_dir():
        return {}
    try:
        children = sorted(
            (
                entry
                for entry in os.scandir(root)
                if entry.is_dir(follow_symlinks=False) and not entry.is_symlink()
            ),
            key=lambda entry: entry.name,
        )
    except OSError:
        return {}
    measured: dict[str, dict] = {}
    depth = int(cfg["max_depth"])
    for child in children:
        name = child.name
        path = Path(child.path)
        if _is_worktree_root(name):
            total = 0
            try:
                worktrees = sorted(
                    (
                        entry
                        for entry in os.scandir(path)
                        if entry.is_dir(follow_symlinks=False) and not entry.is_symlink()
                    ),
                    key=lambda entry: entry.name,
                )
            except OSError:
                worktrees = []
            for worktree in worktrees:
                size = tree_bytes(Path(worktree.path), depth)
                total += size
                key = f"{name}/{worktree.name}"
                measured[key] = {"path": str(worktree.path), "bytes": size}
            measured[name] = {"path": str(path), "bytes": total, "aggregate": True}
        else:
            measured[name] = {"path": str(path), "bytes": tree_bytes(path, depth)}
    return measured


def growth_report(
    settings: Settings,
    *,
    now: datetime | float | None = None,
    force: bool = False,
    save: bool = True,
    config: dict | None = None,
) -> dict:
    """Measure project children and compare against the persisted last sample."""
    cfg = config or load_config(settings)
    moment = _epoch(now)
    previous_state = load_state(settings)
    thresholds = {
        "entry_cap_gib": cfg["entry_cap_gib"],
        "growth_ratio": cfg["growth_ratio"],
        "growth_delta_gib": cfg["growth_delta_gib"],
        "growth_min_gib": cfg["growth_min_gib"],
        "max_depth": cfg["max_depth"],
    }
    report: dict = {
        "ok": True,
        "status": "skipped",
        "root": cfg.get("project_root"),
        "sampled_at": None,
        "previous_sampled_at": previous_state.get("sampled_at_iso"),
        "baseline": False,
        "entries": [],
        "top": saved_top(settings, cfg["top"]),
        "anomalies": [],
        "offenders": [],
        "thresholds": thresholds,
    }
    root_value = cfg.get("project_root")
    if not root_value:
        report["skipped"] = "no project root configured"
        return report
    if not Path(str(root_value)).expanduser().is_dir():
        report["skipped"] = f"project root {root_value} is missing"
        return report
    last_epoch: float | None = None
    try:
        if previous_state.get("sampled_at") is not None:
            last_epoch = float(previous_state["sampled_at"])
    except (TypeError, ValueError):
        last_epoch = None
    interval = int(cfg["scan_min_interval_s"])
    if (
        not force
        and interval > 0
        and last_epoch is not None
        and moment - last_epoch < interval
    ):
        report["skipped"] = "scan interval not elapsed"
        report["last_sampled_at"] = previous_state.get("sampled_at_iso")
        report["sampled_at"] = previous_state.get("sampled_at_iso")
        return report

    current = _measure(settings, cfg)
    previous = _entry_sizes(previous_state)
    same_root = previous_state.get("root") == str(root_value)
    baseline = not (same_root and previous)
    cap_bytes = cfg["entry_cap_gib"] * GIB
    delta_bytes = cfg["growth_delta_gib"] * GIB
    min_growth = cfg["growth_min_gib"] * GIB
    entries: list[dict] = []
    anomalies: list[dict] = []
    for name, item in current.items():
        size = int(item["bytes"])
        prev_item = previous.get(name) if not baseline else None
        prev = int(prev_item["bytes"]) if prev_item is not None else None
        delta = size - prev if prev is not None else 0
        ratio = (delta / prev) if prev and prev > 0 else None
        growth = False
        if not baseline:
            if prev is None:
                if size >= delta_bytes:
                    growth = True
            elif delta > 0 and (
                delta >= delta_bytes
                or (
                    delta >= min_growth
                    and ratio is not None
                    and ratio >= cfg["growth_ratio"]
                )
            ):
                growth = True
        over_cap = cap_bytes > 0 and size >= cap_bytes
        row = {
            "name": name,
            "path": item["path"],
            "bytes": size,
            "delta_bytes": delta if prev is not None else None,
            "growth_ratio": round(ratio, 3) if ratio is not None else None,
            "over_cap": over_cap,
            "growth": growth,
            "aggregate": bool(item.get("aggregate")),
        }
        entries.append(row)
        if over_cap or growth:
            anomalies.append(row)
    entries.sort(key=lambda row: (-row["bytes"], row["name"]))
    anomalies.sort(key=lambda row: (not row["over_cap"], -row["bytes"], row["name"]))
    top = entries[: cfg["top"]]
    report.update(
        {
            "ok": not anomalies,
            "status": "anomaly" if anomalies else "ok",
            "sampled_at": _iso(moment),
            "baseline": baseline,
            "entries": entries,
            "top": top,
            "anomalies": anomalies[: cfg["top"]],
            "offenders": [row["name"] for row in anomalies[: cfg["top"]]],
            "total_bytes": sum(int(item["bytes"]) for item in current.values() if not item.get("aggregate")),
        }
    )
    if save:
        state = {
            "root": str(root_value),
            "sampled_at": moment,
            "sampled_at_iso": _iso(moment),
            "entries": {
                name: {"path": item["path"], "bytes": int(item["bytes"])}
                for name, item in current.items()
            },
            "top": [{"name": row["name"], "path": row["path"], "bytes": row["bytes"]} for row in top],
            "thresholds": thresholds,
        }
        try:
            write_json_atomic(state_path(settings), state)
        except OSError:
            pass
    return report


def describe_growth(report: dict, limit: int = 5) -> str:
    if report.get("skipped"):
        return str(report["skipped"])
    top = report.get("top") or []
    top_text = ", ".join(f"{row['name']} {_human_bytes(row['bytes'])}" for row in top[:limit])
    if report.get("anomalies"):
        names = ", ".join(row["name"] for row in report["anomalies"][:limit])
        return f"anomalies: {names}; top: {top_text or 'none'}"
    return f"top: {top_text or 'none'}"


def bounded_growth(report: dict, limit: int = 8) -> dict:
    """Small JSON-safe copy for the bounded maintenance report."""
    if report.get("skipped"):
        return {
            "ok": report.get("ok", True),
            "status": report.get("status", "skipped"),
            "skipped": report["skipped"],
            "root": report.get("root"),
            "top": [dict(row) for row in (report.get("top") or [])[:limit]],
            "anomalies": [],
            "offenders": [],
        }
    return {
        "ok": report.get("ok", True),
        "status": report.get("status", "ok"),
        "root": report.get("root"),
        "sampled_at": report.get("sampled_at"),
        "baseline": report.get("baseline", False),
        "total_bytes": report.get("total_bytes", 0),
        "top": [dict(row) for row in (report.get("top") or [])[:limit]],
        "anomalies": [dict(row) for row in (report.get("anomalies") or [])[:limit]],
        "offenders": list((report.get("offenders") or [])[:limit]),
        "thresholds": dict(report.get("thresholds") or {}),
    }


def _offender_lines(offenders: list[dict], limit: int = 5) -> list[str]:
    lines = []
    for row in offenders[:limit]:
        name = row.get("name") or row.get("path") or "?"
        size = row.get("bytes")
        delta = row.get("delta_bytes")
        suffix = ""
        if size is not None:
            suffix = f" ({_human_bytes(float(size))}"
            if delta:
                suffix += f", {delta / GIB:+.1f} GiB"
            suffix += ")"
        lines.append(f"- {name}{suffix}")
    return lines


def alert_space(
    settings: Settings,
    report: dict,
    *,
    conn=None,
    offenders: list[dict] | None = None,
    direct: bool = False,
) -> bool:
    """Send one deduped low-space alert; include the current top consumers."""
    status = report.get("status")
    if status not in ("warn", "fail"):
        return False
    flagged = [item for item in report.get("spaces", []) if item.get("status") == status]
    roots = ",".join(sorted(str(item["root"]) for item in flagged))
    key = f"disk:space:{status}:{roots}"
    top = offenders if offenders is not None else saved_top(settings)
    subject = (
        f"low disk space ({status}): "
        f"{', '.join(str(item['root']) for item in flagged)}"
    )
    lines = [
        f"disk space is {status} (fail below "
        f"{report['thresholds']['fail_free_percent']:g}% free or "
        f"{report['thresholds']['fail_free_gib']:g} GiB free; warn below "
        f"{report['thresholds']['warn_free_percent']:g}% free or "
        f"{report['thresholds']['warn_free_gib']:g} GiB free).",
        "",
    ]
    for item in report.get("spaces", []):
        lines.append(
            f"{item['status'].upper()} {item['root']}: "
            f"{_human_bytes(item['free_bytes'])} free of "
            f"{_human_bytes(item['total_bytes'])} "
            f"({item['free_percent']:.1f}% free)"
        )
    if top:
        lines += ["", "Top consumers:"]
        lines += _offender_lines(top, int(load_config(settings)["top"]))
    lines += [
        "",
        "No files were deleted. Inspect: ./agentsctl health; "
        "./agentsctl disk report; cleanup is a separate task.",
    ]
    try:
        return notifier.alert_once(
            settings, key, subject, "\n".join(lines), conn=conn, direct=direct
        )
    except Exception as exc:  # alerting must never break the probe or tick
        print(f"disk space alert failed ({key}): {exc}", file=sys.stderr)
        return False


def alert_growth(settings: Settings, report: dict, *, conn=None) -> bool:
    """Send one deduped alert when growth/size anomalies are present."""
    anomalies = report.get("anomalies") or []
    if not anomalies:
        return False
    names = sorted(str(row.get("name") or row.get("path")) for row in anomalies)
    key = "disk:growth:" + ",".join(names)
    top = report.get("top") or anomalies
    subject = "disk growth anomaly: " + ", ".join(names[:3])
    lines = [
        f"Project growth scan under {report.get('root')} at {report.get('sampled_at')}:",
    ]
    for row in anomalies:
        reasons = []
        if row.get("over_cap"):
            reasons.append(
                f"over {report['thresholds']['entry_cap_gib']:g} GiB cap"
            )
        if row.get("growth"):
            ratio = row.get("growth_ratio")
            detail = f"grew {_human_bytes(float(row.get('delta_bytes') or 0))}"
            if ratio is not None:
                detail += f" (+{ratio * 100:.0f}%)"
            reasons.append(detail)
        lines.append(
            f"- {row['name']}: {_human_bytes(float(row['bytes']))} "
            f"({'; '.join(reasons)})"
        )
    lines += ["", "Top consumers:"]
    lines += _offender_lines(top, int(load_config(settings)["top"]))
    lines += [
        "",
        "No files were deleted. Cleanup is a separate task.",
    ]
    try:
        return notifier.alert_once(
            settings, key, subject, "\n".join(lines), conn=conn
        )
    except Exception as exc:  # alerting must never break the maintenance tick
        print(f"disk growth alert failed ({key}): {exc}", file=sys.stderr)
        return False


def maintenance_tick(
    settings: Settings,
    *,
    now: datetime | float | None = None,
    force: bool = False,
    conn=None,
    config: dict | None = None,
) -> dict:
    """Scheduled disk pass: cheap space probe, bounded growth sample, alerts."""
    cfg = config or load_config(settings)
    space = space_report(settings, config=cfg)
    growth = growth_report(settings, now=now, force=force, config=cfg)
    offenders = growth.get("top") or saved_top(settings)
    alerts = {
        "space": alert_space(settings, space, conn=conn, offenders=offenders),
        "growth": alert_growth(settings, growth, conn=conn),
    }
    return {"space": space, "growth": growth, "alerts": alerts}


def check_health(settings: Settings, *, conn=None, config: dict | None = None) -> dict:
    """Statvfs-only health probe; warns/fails alert through alert_once.

    On a warning/failure the alert names the current top consumers.  If no
    scheduled growth sample exists yet, take one bounded sample now (and then
    the scan interval suppresses further scans); steady-state health checks
    stay a single statvfs call plus a small state read.
    """
    report = space_report(settings, config=config)
    if report.get("status") in ("warn", "fail"):
        if not saved_top(settings):
            growth_report(settings, config=config)
        alert_space(settings, report, conn=conn)
    return report
