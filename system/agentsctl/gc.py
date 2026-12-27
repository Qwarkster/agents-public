"""Runtime artifact retention and safe GC (SI-056).

``retention.prune`` bounds the database and the files it names. This module
bounds the runtime *tree* -- ``runtime/runs``, transcripts, logs, ``runtime/out``
and agent worktrees -- and refuses to touch anything still referenced.

Reference sources, checked before any candidate is removed:

* a live run: message state ``queued``/``claimed``/``running`` or no ``ended_at``
  on the run row;
* a live claim (SI-049): a claim whose message is still live protects that
  message's runs;
* a path named by a run row (``transcript_path``/``log_path``) or a retained
  artifact;
* evidence whose run or message id appears in an open branch name (or in the
  optional ``runtime/gc-refs.json`` cache of open PR text).

Defaults are conservative: nothing younger than seven days is ever removed, and
the ``never_remove`` globs (database, mail, artifacts, backups, agent memory)
are hard-protected.
"""

from __future__ import annotations

import fnmatch
import json
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db
from .config import Settings

CATEGORIES = ("traces", "events", "worktrees", "logs", "other")
LIVE_STATES = ("queued", "claimed", "running")
# Contract v0.1 promises external callers 30 days for a terminal result.
# ``runtime/out/<run_id>`` has a shorter default GC window, so external runs
# must be protected explicitly for at least that long.
EXTERNAL_RETENTION_DAYS = 30
MIN_AGE_DAYS = 7
KIB = 1024
MIB = 1024 * KIB

DEFAULT_POLICY: dict = {
    "events": {"max_age_days": 14, "max_bytes": 200 * MIB, "keep_last_n": 200},
    "traces": {"max_age_days": 14, "max_bytes": 1024 * MIB, "keep_last_n": 200},
    "worktrees": {
        "max_age_days": 7,
        "max_bytes": 5 * 1024 * MIB,
        "keep_last_n": 20,
        "max_per_agent": 20,
    },
    "logs": {"max_age_days": 14, "max_bytes": 100 * MIB, "keep_last_n": 100},
    "other": {"max_age_days": 14, "max_bytes": 512 * MIB, "keep_last_n": 50},
    "never_remove": [
        "runtime/db",
        "runtime/mail",
        "runtime/artifacts",
        "runtime/backups",
        "runtime/web.json",
        "copilot.env",
        "agents/*/memory",
        ".git",
    ],
}


def load_policy(settings: Settings) -> dict:
    """Defaults merged with the ``retention`` block of ``org.json``.

    Age limits are clamped up to ``MIN_AGE_DAYS`` so a typo cannot make the CLI
    delete fresh evidence.
    """
    policy = {key: dict(value) for key, value in DEFAULT_POLICY.items() if key != "never_remove"}
    policy["never_remove"] = list(DEFAULT_POLICY["never_remove"])
    try:
        raw = json.loads(settings.org_config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    block = raw.get("retention") if isinstance(raw, dict) else None
    if isinstance(block, dict):
        for name in CATEGORIES:
            override = block.get(name)
            if isinstance(override, dict):
                policy[name].update(
                    {
                        k: v
                        for k, v in override.items()
                        if k in {"max_age_days", "max_bytes", "keep_last_n", "max_per_agent"}
                    }
                )
        if isinstance(block.get("never_remove"), list):
            policy["never_remove"] = [str(item) for item in block["never_remove"]]
    for name in CATEGORIES:
        entry = policy[name]
        entry["max_age_days"] = max(MIN_AGE_DAYS, int(entry.get("max_age_days", MIN_AGE_DAYS)))
        entry["max_bytes"] = max(0, int(entry.get("max_bytes", 0)))
        entry["keep_last_n"] = max(0, int(entry.get("keep_last_n", 0)))
    policy["worktrees"]["max_per_agent"] = max(
        1, int(policy["worktrees"].get("max_per_agent", 20))
    )
    return policy


def _size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    except OSError:
        pass
    return 0


def _removal_reason(entry: dict) -> str:
    """Why an aged candidate is on the list: past the age cap and over the keep window."""
    reason = f"older than {entry['max_age_days']}d"
    if entry["keep_last_n"]:
        reason += f" and outside keep_last_n={entry['keep_last_n']}"
    return reason


def _resolved(path: Path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def live_run_ids(conn: sqlite3.Connection) -> set[str]:
    """Run ids that must never be pruned: live message or no end timestamp."""
    marks = ", ".join("?" for _ in LIVE_STATES)
    rows = conn.execute(
        f"""
        SELECT r.id FROM runs r
        LEFT JOIN messages m ON m.id = r.message_id
        WHERE r.ended_at IS NULL OR m.state IN ({marks})
        """,
        LIVE_STATES,
    ).fetchall()
    return {row[0] for row in rows}


def live_claim_run_ids(conn: sqlite3.Connection) -> set[str]:
    """Run ids reachable from a live SI-049 claim."""
    try:
        marks = ", ".join("?" for _ in LIVE_STATES)
        rows = conn.execute(
            f"""
            SELECT DISTINCT r.id FROM intent_claims c
            JOIN messages m ON m.id = c.message_id
            LEFT JOIN runs r ON r.message_id = m.id
            WHERE m.state IN ({marks})
            """,
            LIVE_STATES,
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {row[0] for row in rows if row[0]}


def external_protected_run_ids(conn: sqlite3.Connection, settings: Settings) -> set[str]:
    """Runs whose result files an external caller may still poll.

    External tasks are marked by ``messages.idempotency_key`` (WS1 writes
    ``external:<caller>:<caller_task_id>``). Terminal tasks keep their result
    for the 30-day contract window; ``needs_input`` tasks are resumable and are
    kept regardless of age. Everything else follows normal GC.
    """
    days = max(EXTERNAL_RETENTION_DAYS, settings.retention_days)
    cutoff = db.iso(db.utcnow() - timedelta(days=days))
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT r.id FROM runs r
            JOIN messages m ON m.id = r.message_id
            WHERE m.idempotency_key LIKE 'external:%'
              AND (
                m.state = 'needs_input'
                OR (
                  m.state IN ('done', 'dead', 'cancelled')
                  AND COALESCE(m.completed_at, m.updated_at) >= ?
                )
              )
            """,
            (cutoff,),
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {row[0] for row in rows if row[0]}


def open_ref_text(settings: Settings) -> str:
    """Branch names plus any cached open-PR text, as one searchable string.

    Local branches cover ``agent/<agent>/<task>`` names, including PR head
    branches checked out on this host. ``runtime/gc-refs.json`` (written by a
    caller that queried ``gh``) may hold PR titles/bodies/head refs; it is
    optional so GC stays offline and read-only.
    """
    parts: list[str] = []
    try:
        result = subprocess.run(
            ["git", "-C", str(settings.home), "for-each-ref", "--format=%(refname:short)"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        parts.append(result.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    for cache in (settings.runtime_dir / "gc-refs.json", settings.runtime_dir / "pr-status.json"):
        try:
            parts.append(cache.read_text(encoding="utf-8"))
        except OSError:
            continue
    return "\n".join(parts)


def _never_remove(settings: Settings, policy: dict, path: Path) -> bool:
    try:
        rel = path.resolve().relative_to(settings.home.resolve())
    except (OSError, ValueError):
        return True
    text = str(rel).replace("\\", "/")
    return any(fnmatch.fnmatch(text, pat) or text == pat for pat in policy["never_remove"])


def _candidates(settings: Settings) -> list[dict]:
    """Every unit GC may consider, tagged with its category."""
    out: list[dict] = []

    def add(path: Path, category: str) -> None:
        if path.exists():
            out.append({"path": path, "category": category})

    runs_dir = settings.runtime_dir / "runs"
    if runs_dir.is_dir():
        for run_dir in runs_dir.iterdir():
            if not run_dir.is_dir():
                continue
            for child in run_dir.iterdir():
                add(child, "events" if child.name == "events.jsonl" else "traces")

    transcripts = settings.transcripts_dir
    if transcripts.is_dir():
        for path in transcripts.iterdir():
            add(path, "traces")

    logs_dir = settings.logs_dir
    if logs_dir.is_dir():
        for path in logs_dir.iterdir():
            if path.name in {"supervisor.log", "web.log", "acp-main.log"}:
                continue
            add(path, "logs")

    if settings.out_dir.is_dir():
        for path in settings.out_dir.iterdir():
            add(path, "other")

    worktree_roots = [settings.runtime_dir / "worktrees", settings.home / ".worktrees"]
    worktree_roots += sorted(settings.home.glob("agents/*/worktrees"))
    for root in worktree_roots:
        if root.is_dir():
            for path in root.iterdir():
                add(path, "worktrees")
    return out


def _run_id_of(path: Path) -> str | None:
    for part in (path.name, path.stem, *[p.name for p in path.parents[:2]]):
        if part.startswith(("run_", "msg_")):
            return part
    return None


def protected_paths(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    open_refs: str | None = None,
) -> tuple[set[str], dict[str, set[str]]]:
    """Resolved paths that must survive, and the run ids behind them."""
    live = live_run_ids(conn)
    claimed = live_claim_run_ids(conn)
    external = external_protected_run_ids(conn, settings)
    protected_runs = live | claimed | external
    paths: set[str] = set()
    rows = conn.execute(
        "SELECT id, message_id, transcript_path, log_path FROM runs"
    ).fetchall()
    refs = (open_ref_text(settings) if open_refs is None else open_refs) or ""
    for row in rows:
        run_id = row[0]
        if run_id in protected_runs or (run_id and run_id in refs):
            for column in (2, 3):
                if row[column]:
                    paths.add(_resolved(Path(row[column])))
            paths.add(_resolved(settings.out_dir / run_id))
    try:
        artifacts = conn.execute("SELECT path FROM artifacts").fetchall()
    except sqlite3.Error:
        artifacts = []
    for row in artifacts:
        if row[0]:
            paths.add(_resolved(Path(row[0])))

    for token in protected_runs:
        if token and token in refs:
            paths.add(_resolved(settings.out_dir / token))
    reasons: dict[str, set[str]] = {"live_run": live, "claim": claimed}
    reasons["external_retention"] = external
    reasons["open_ref"] = {token for token in live | claimed if token and token in refs}
    return paths, reasons


def collect(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    dry_run: bool = True,
    policy: dict | None = None,
    now: datetime | None = None,
    open_refs: str | None = None,
) -> dict:
    """Report (dry run) or remove expired, unreferenced runtime evidence.

    ``would_remove`` holds one entry per planned removal (path, category, bytes,
    age_days, reason) so a dry run can be audited item by item.
    """
    policy = policy or load_policy(settings)
    now = now or datetime.now(timezone.utc)
    paths, reasons = protected_paths(conn, settings, open_refs=open_refs)
    live = reasons["live_run"]
    claimed = reasons["claim"]
    external = reasons.get("external_retention", set())
    ref_tokens = open_ref_text(settings) if open_refs is None else open_refs
    ref_tokens = ref_tokens or ""

    candidates: list[dict] = []
    skipped: list[dict] = []
    for item in _candidates(settings):
        path = item["path"]
        resolved = _resolved(path)
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        run_id = _run_id_of(path)
        reason = None
        if resolved in paths:
            if run_id in live or run_id in claimed:
                reason = "referenced_by_live_run_or_claim"
            elif run_id in external:
                reason = "referenced_by_external_retention"
            else:
                reason = "referenced_by_db"
        elif run_id in live:
            reason = "live_run"
        elif run_id in claimed:
            reason = "referenced_by_live_claim"
        elif _never_remove(settings, policy, path):
            reason = "never_remove"
        age_days = (now - mtime).total_seconds() / 86400
        if reason is None and run_id and run_id in ref_tokens:
            reason = "referenced_by_open_pr_or_branch"
        if reason:
            skipped.append({"path": str(path), "category": item["category"], "reason": reason})
            continue
        candidates.append(
            {
                "path": path,
                "category": item["category"],
                "mtime": mtime,
                "bytes": _size(path),
                "age_days": age_days,
            }
        )

    selected: list[dict] = []
    for category in CATEGORIES:
        entry = policy[category]
        pool = [c for c in candidates if c["category"] == category]
        old = [c for c in pool if c["age_days"] >= entry["max_age_days"]]
        for candidate in pool:
            if candidate["age_days"] < entry["max_age_days"]:
                skipped.append(
                    {
                        "path": str(candidate["path"]),
                        "category": category,
                        "reason": f"too_new (<{entry['max_age_days']}d)",
                    }
                )
        old.sort(key=lambda c: c["mtime"], reverse=True)
        keep = old[: entry["keep_last_n"]]
        if entry["keep_last_n"]:
            for candidate in old[entry["keep_last_n"]:]:
                skipped.append({"path": str(candidate["path"]), "category": category, "reason": "keep_last_n"})
        if entry["max_bytes"]:
            while sum(c["bytes"] for c in old) > entry["max_bytes"] and old:
                dropped = old.pop()
                skipped.append(
                    {"path": str(dropped["path"]), "category": category, "reason": "size_limit"}
                )
        selected.extend(c for c in old if c not in keep)

    order = {name: index for index, name in enumerate(CATEGORIES)}
    would_remove = [
        {
            "path": str(candidate["path"]),
            "category": candidate["category"],
            "bytes": candidate["bytes"],
            "age_days": round(candidate["age_days"], 1),
            "reason": _removal_reason(policy[candidate["category"]]),
        }
        for candidate in sorted(
            selected, key=lambda c: (order[c["category"]], str(c["path"]))
        )
    ]

    categories = {
        name: {"bytes": 0, "files": 0, "removed": 0} for name in CATEGORIES
    }
    errors: list[str] = []
    for candidate in selected:
        bucket = categories[candidate["category"]]
        bucket["bytes"] += candidate["bytes"]
        bucket["files"] += 1
        if dry_run:
            continue
        try:
            if candidate["path"].is_dir():
                shutil.rmtree(candidate["path"])
            else:
                candidate["path"].unlink()
            bucket["removed"] += 1
            parent = candidate["path"].parent
            if parent != settings.runtime_dir / "runs" and parent.parent == settings.runtime_dir / "runs":
                try:
                    parent.rmdir()
                except OSError:
                    pass
        except OSError as exc:
            errors.append(f"{candidate['path']}: {exc}")

    return {
        "dry_run": dry_run,
        "now": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "policy": policy,
        "categories": categories,
        "total_bytes": sum(bucket["bytes"] for bucket in categories.values()),
        "total_files": sum(bucket["files"] for bucket in categories.values()),
        "would_remove": would_remove,
        "skipped": skipped,
        "skipped_count": len(skipped),
        "errors": errors,
    }
