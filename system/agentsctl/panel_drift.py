"""Compare the panel's served ``static/index.html`` with ``origin/main``.

A merged ``system/agentsctl/static/**`` change is not live until the shared
checkout is fast-forwarded. On 2026-11-24 PR #559 merged but the root checkout
stayed 6 commits behind; the panel kept serving the pre-#559 page and nothing
alerted until a human noticed (#559 loss). ``/api/health`` already reports the
served build and ``pr status`` warns about a stale policy checkout, but neither
ties the bytes the panel serves to ``origin/main``.

:func:`check` is the bounded guard: it hashes the ``static/index.html`` the
panel serves from disk (the panel reads it per request) and the blob at
``origin/main:system/agentsctl/static/index.html``, then reports ``in_sync``,
``behind`` or ``unknown`` with the exact fix command. It never writes.

The health probe runs it without fetching, against the last known
``origin/main``, so a minute-by-minute poll stays offline; the standalone
``./agentsctl panel-drift`` command fetches first (best effort, like
``checkout_guard.inspect``). ``AGENTS_CHECKOUT_FETCH=0`` disables that fetch.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .config import Settings

REPO_PATH = "system/agentsctl/static/index.html"
FIX = "./agentsctl update"
DEFAULT_STATIC = Path(__file__).with_name("static") / "index.html"


def _git(home: Path, *args: str, timeout: int = 30, text: bool = True):
    import subprocess

    try:
        return subprocess.run(
            ["git", "-C", str(home), *args], capture_output=True, text=text, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def _short(sha: str) -> str:
    return sha[:7] if sha else "unknown"


def _report(status: str, detail: str, **fields) -> dict:
    report = {
        "status": status,
        "ok": status != "behind",
        "detail": detail,
        "fix": FIX,
        "served_sha": None,
        "origin_sha": None,
        "served_head": None,
        "origin_head": None,
        "behind": 0,
        "path": REPO_PATH,
    }
    report.update(fields)
    return report


def check(
    settings: Settings,
    *,
    fetch: bool = False,
    static_path: Path | None = None,
    repo_path: str = REPO_PATH,
) -> dict:
    """Return the panel/origin drift report. Never raises, never writes."""
    home = Path(settings.home)
    static_file = Path(static_path) if static_path is not None else DEFAULT_STATIC
    top = _git(home, "rev-parse", "--show-toplevel")
    if top is None or top.returncode != 0:
        return _report("unknown", "skipped: not a git checkout")
    if fetch and os.environ.get("AGENTS_CHECKOUT_FETCH", "1") != "0":
        _git(home, "fetch", "--quiet", "origin", "main", timeout=30)
    origin = _git(home, "rev-parse", "--verify", "--quiet", "origin/main")
    if origin is None or origin.returncode != 0:
        return _report("unknown", "skipped: no origin/main to compare with")
    origin_head = origin.stdout.strip()
    head = _git(home, "rev-parse", "HEAD")
    served_head = head.stdout.strip() if head is not None and head.returncode == 0 else ""
    behind = 0
    counts = _git(home, "rev-list", "--left-right", "--count", "HEAD...origin/main")
    if counts is not None and counts.returncode == 0:
        parts = counts.stdout.split()
        if len(parts) == 2:
            behind = int(parts[1])
    try:
        served_bytes = static_file.read_bytes()
    except OSError as exc:
        return _report("unknown", f"skipped: cannot read {static_file}: {exc}")
    blob = _git(home, "show", f"origin/main:{repo_path}", text=False)
    if blob is None or blob.returncode != 0:
        return _report("unknown", f"skipped: origin/main has no {repo_path}")
    origin_bytes = blob.stdout
    served_sha, origin_sha = _digest(served_bytes), _digest(origin_bytes)
    fields = {
        "served_sha": served_sha,
        "origin_sha": origin_sha,
        "served_head": _short(served_head),
        "origin_head": _short(origin_head),
        "behind": behind,
    }
    if served_sha == origin_sha:
        note = f"matches origin/main ({_short(origin_head)})"
        if behind:
            note += f"; checkout is {behind} commit(s) behind on unrelated files"
        return _report("in_sync", f"served {repo_path} {note}", **fields)
    return _report(
        "behind",
        f"served {repo_path} ({served_sha}) differs from origin/main "
        f"({origin_sha}); checkout {_short(served_head)} is {behind} commit(s) behind "
        f"origin/main {_short(origin_head)}; fix: {FIX}",
        **fields,
    )


def format_report(report: dict) -> str:
    """One warning/OK line plus the fix command when the panel drifted."""
    prefix = {"in_sync": "panel-origin: ok", "behind": "panel-origin: DRIFT"}.get(
        report["status"], "panel-origin: skipped"
    )
    line = f"{prefix}: {report['detail']}"
    if report["status"] == "behind":
        line += f"\n  Fix: {report['fix']}   (then restart the panel if it is not queued)"
    return line
