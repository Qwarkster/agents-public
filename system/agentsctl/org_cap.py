"""W6: the rolling count of merged org-tooling PRs (reporting only).

**The cap is retired.** On 2026-12-05 the human removed the merge cap
(``msg_179651541884782352f``): capping merges did not solve work-about-work, and
volume is no longer a reason to refuse a merge. The counting below is kept as a
*report* -- it still classifies process vs product merges for ``pr status`` and
``metrics`` -- but ``guard merge`` no longer refuses a merge for being over a
limit. Enforcement is off unless an operator opts it back in with
``AGENTSCTL_ORG_TOOLING_CAP_GATE=1``.

The original rule (``org/WORKFLOWS.md``, W6) limited *process* merges, not
product merges, and the outcome test belongs to pm. This module supplies the
machine-checkable fallback the rule named: a merged PR counts as org-tooling
when every path it changes lives under ``org/``, ``system/``,
``shared/memory/``, ``docs/``, ``agents/<role>/`` or is the root
``README.md``. That is W6's list verbatim; a narrower prefix set would
undercount process merges, the one direction the cap must not miss.

Counting is otherwise conservative. A PR that also touches a project
checkout or CI config is not counted: pm still judges that merge by outcome.
A PR whose file list is truncated by GitHub (more than 300 changed files) is
not counted either, because its remaining paths are unknown. Merges before the
day rule 6 merged (:data:`CAP_COUNT_START`) are outside the cap by the rule's
own words; they are reported as ``pre_count_start`` and never counted.

Because pm's ``merge-outcome:`` line is the primary classification, this
path-based payload is the **fallback**: it can overcount a product merge that
also touches org tooling (``basis`` says ``path-fallback``), while it never
undercounts one whose paths are all in scope.

The number is surfaced by ``agentsctl pr status --json`` and ``agentsctl
metrics`` so the process/product split is a read, not a ``gh pr list`` sweep.
The result is cached for :data:`CACHE_TTL_SECONDS`; ``--refresh`` (or deleting
the cache file) forces a new query. ``AGENTSCTL_ORG_TOOLING_CAP=0`` turns the
reporting lookup off; nothing refuses on volume either way.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Sequence

from . import db

#: A PR is org-tooling only when every changed path matches one of these.
PATH_PREFIXES = ("org/", "system/", "shared/memory/", "docs/")
ROLE_PREFIX = "agents/"
#: Root documents W6 names as org tooling (exact path, not any README).
ROOT_FILES = ("README.md",)

#: W6 limits, stated once: process merges at home.
CAP_PER_DAY = 12
CAP_PER_WEEK = 60
WINDOW_DAYS = 7

#: Rule 6's own start date: "the count starts from the day this section
#: merges" (``org/WORKFLOWS.md``, section merged 2026-11-30 in #1036). Merges
#: before this day predate the cap and are reported, never counted.
CAP_COUNT_START = "2026-11-30"

CACHE_TTL_SECONDS = 600
_ENV_DISABLE = "AGENTSCTL_ORG_TOOLING_CAP"
_DISABLED_VALUES = {"0", "off", "false", "no"}
#: 2026-12-05: the human retired the merge cap. The counter keeps reporting, but
#: ``guard merge`` enforces it only when an operator opts the gate back in.
_ENV_GATE = "AGENTSCTL_ORG_TOOLING_CAP_GATE"
_GATE_VALUES = {"1", "on", "true", "yes"}
#: GitHub stops listing files past this many; such a PR is not classified.
MAX_LISTED_FILES = 300


def enabled(env: dict | None = None) -> bool:
    """False when the operator has switched the reporting lookup off."""
    raw = (env if env is not None else os.environ).get(_ENV_DISABLE)
    return str(raw or "1").strip().lower() not in _DISABLED_VALUES


def cap_enforced(env: dict | None = None) -> bool:
    """True only when an operator opts the retired cap gate back in.

    The cap was retired on 2026-12-05 (human ``msg_179651541884782352f``), so the
    default is off: ``guard merge`` never refuses a merge for volume. The counter
    keeps reporting through :func:`enabled`; enforcement needs
    ``AGENTSCTL_ORG_TOOLING_CAP_GATE=1``.
    """
    raw = (env if env is not None else os.environ).get(_ENV_GATE)
    return str(raw or "").strip().lower() in _GATE_VALUES


def is_org_tooling_path(path: str) -> bool:
    """True when ``path`` alone is inside the org-tooling prefixes."""
    value = str(path or "").strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    value = value.lstrip("/")
    if not value:
        return False
    if value in ROOT_FILES:
        return True
    for prefix in PATH_PREFIXES:
        if value == prefix.rstrip("/") or value.startswith(prefix):
            return True
    parts = value.split("/")
    return len(parts) >= 2 and parts[0] == ROLE_PREFIX.rstrip("/") and bool(parts[1])


def pr_paths(pr: dict) -> list[str]:
    """Changed paths of one ``gh pr list --json files`` row.

    ``gh`` lists at most 100 files even though the documented cap is 300, so a
    truncated row can look complete. When the row also carries ``changedFiles``
    (``pr view --json changedFiles``), a listed count below it is a truncation:
    return no paths so the caller treats the PR as unclassifiable rather than
    classifying it from a partial list.
    """
    files = pr.get("files")
    if not isinstance(files, list) or len(files) >= MAX_LISTED_FILES:
        return []
    changed = pr.get("changedFiles")
    if isinstance(changed, int) and len(files) < changed:
        return []
    paths: list[str] = []
    for item in files:
        if isinstance(item, dict) and item.get("path"):
            paths.append(str(item["path"]))
        elif isinstance(item, str) and item:
            paths.append(item)
    return paths


def is_org_tooling_pr(pr: dict) -> bool:
    """True when every changed path of ``pr`` is org-tooling."""
    paths = pr_paths(pr)
    return bool(paths) and all(is_org_tooling_path(path) for path in paths)


def _merged_at(pr: dict) -> datetime | None:
    raw = pr.get("mergedAt") or pr.get("merged_at")
    if not raw:
        return None
    try:
        return db.parse_iso(str(raw))
    except ValueError:
        return None


def _count_floor(
    now: datetime, days: int, count_start: str | None
) -> tuple[datetime, datetime]:
    """The rolling window start and the effective count start.

    Rule 6 counts from the day its section merged, so a row merged before
    :data:`CAP_COUNT_START` is outside the cap even when it sits inside the
    rolling window. The floor only binds until the window rolls past it.
    """
    since = now - timedelta(days=max(1, int(days)))
    floor = since
    if count_start:
        try:
            start_day = datetime.fromisoformat(str(count_start)).replace(tzinfo=timezone.utc)
        except ValueError:
            start_day = None
        if start_day is not None and start_day > floor:
            floor = start_day
    return since, floor


def summarise(
    prs: Iterable[dict],
    *,
    repo: str | None = None,
    now: datetime | None = None,
    days: int = WINDOW_DAYS,
    source: str = "gh",
    cache_age_seconds: int | None = None,
    count_start: str | None = CAP_COUNT_START,
) -> dict:
    """Roll the merged PRs up into the cap payload.

    ``prs`` are ``gh pr list`` rows carrying ``mergedAt`` and ``files``. Rows
    outside the rolling window or without a merge timestamp are ignored, and
    rows merged before ``count_start`` are reported as ``pre_count_start``
    rather than counted (``None`` disables the floor).
    """
    now = (now or db.utcnow()).astimezone(timezone.utc)
    since, floor = _count_floor(now, days, count_start)
    merged: list[tuple[datetime, dict]] = []
    pre_start = 0
    for pr in prs or []:
        moment = _merged_at(pr)
        if moment is None or moment < since:
            continue
        if moment < floor:
            if is_org_tooling_pr(pr):
                pre_start += 1
            continue
        merged.append((moment, pr))
    org_tooling = [(moment, pr) for moment, pr in merged if is_org_tooling_pr(pr)]
    by_day: dict[str, int] = {}
    for moment, _ in org_tooling:
        key = moment.date().isoformat()
        by_day[key] = by_day.get(key, 0) + 1
    today = now.date().isoformat()
    today_count = by_day.get(today, 0)
    numbers = sorted(
        int(pr["number"]) for _, pr in org_tooling if isinstance(pr.get("number"), int)
    )
    return {
        "repo": repo,
        "source": source,
        "cache_age_seconds": cache_age_seconds,
        "generated_at": db.iso(now),
        "window_days": max(1, int(days)),
        "window_since": db.iso(since),
        "count_start": db.iso(floor),
        "pre_count_start": pre_start,
        "since": db.iso(floor),
        "merged": len(merged),
        "org_tooling": len(org_tooling),
        "product": len(merged) - len(org_tooling),
        "today": {"date": today, "org_tooling": today_count},
        "limits": {"per_day": CAP_PER_DAY, "per_week": CAP_PER_WEEK},
        "over": {
            "day": today_count > CAP_PER_DAY,
            "week": len(org_tooling) > CAP_PER_WEEK,
        },
        "by_day": [{"date": key, "org_tooling": by_day[key]} for key in sorted(by_day)],
        "prs": numbers,
        "basis": "path-fallback",
        "paths": [*PATH_PREFIXES, *ROOT_FILES, f"{ROLE_PREFIX}<role>/"],
    }


def fetch_merged(
    repo: str,
    *,
    gh_json: Callable[[list[str]], object],
    days: int = WINDOW_DAYS,
    now: datetime | None = None,
    limit: int = 1000,
) -> list[dict]:
    """Merged PRs for the rolling window, newest first.

    One ``gh pr list`` call: the cap must be cheaper than the sweep it
    replaces, so this never walks PRs individually.
    """
    now = (now or db.utcnow()).astimezone(timezone.utc)
    since = (now - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = gh_json(
        [
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "merged",
            "--limit",
            str(int(limit)),
            "--search",
            f"merged:>={since}",
            "--json",
            "number,title,mergedAt,files",
        ]
    )
    return [row for row in (rows or []) if isinstance(row, dict)]


def _read_cache(path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_cache(path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # A read-only runtime dir must not make the cap unreadable.
        pass


def report(
    repo: str,
    *,
    gh_json: Callable[[list[str]], object],
    cache_path,
    days: int = WINDOW_DAYS,
    now: datetime | None = None,
    refresh: bool = False,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> dict:
    """Cap payload for ``repo``, reusing the cached PR list when it is fresh.

    Raises whatever ``gh_json`` raises when the cache is cold and the query
    fails: the caller decides whether a cap lookup may degrade its output.
    """
    ttl = max(0, int(ttl_seconds))
    cached = None if refresh else _read_cache(cache_path)
    if cached is not None and cached.get("repo") == repo and isinstance(cached.get("prs"), list):
        age = int(time.time() - float(cached.get("fetched_at") or 0))
        if 0 <= age <= ttl:
            return summarise(
                cached["prs"],
                repo=repo,
                now=now,
                days=days,
                source="cache",
                cache_age_seconds=age,
            )
    prs = fetch_merged(repo, gh_json=gh_json, days=days, now=now)
    _write_cache(
        cache_path,
        {"repo": repo, "fetched_at": time.time(), "prs": prs},
    )
    return summarise(prs, repo=repo, now=now, days=days, source="gh", cache_age_seconds=0)


def render_line(payload: dict) -> str:
    """One-line cap status for table output (never raises on a bad payload)."""
    if not payload:
        return ""
    if payload.get("error"):
        return f"org-tooling cap: unavailable ({payload['error']})"
    limits = payload.get("limits") or {}
    over = payload.get("over") or {}
    flag = " OVER" if over.get("day") or over.get("week") else ""
    pre_start = int(payload.get("pre_count_start") or 0)
    start_day = str(payload.get("count_start") or "")[:10]
    excluded = (
        f" [{pre_start} merged before {start_day} not counted]" if pre_start else ""
    )
    return (
        f"org-tooling merges: {payload.get('org_tooling', 0)} in "
        f"{payload.get('window_days', WINDOW_DAYS)}d "
        f"(cap {limits.get('per_week', CAP_PER_WEEK)}); "
        f"today {((payload.get('today') or {}).get('org_tooling', 0))} "
        f"(cap {limits.get('per_day', CAP_PER_DAY)}){flag}{excluded}"
    )


def render_prometheus(payload: dict) -> str:
    """Gauges for the cap counters."""
    if not payload or payload.get("error"):
        return ""
    lines = [
        "# HELP agents_org_tooling_merges Rolling merged org-tooling PRs.",
        "# TYPE agents_org_tooling_merges gauge",
        f"agents_org_tooling_merges{{window=\"7d\"}} {payload.get('org_tooling', 0)}",
        "# HELP agents_org_tooling_merges_today Today's merged org-tooling PRs.",
        "# TYPE agents_org_tooling_merges_today gauge",
        f"agents_org_tooling_merges_today {((payload.get('today') or {}).get('org_tooling', 0))}",
        "# HELP agents_org_tooling_cap_limit The W6 cap.",
        "# TYPE agents_org_tooling_cap_limit gauge",
        f"agents_org_tooling_cap_limit{{window=\"7d\"}} {(payload.get('limits') or {}).get('per_week', CAP_PER_WEEK)}",
        f"agents_org_tooling_cap_limit{{window=\"1d\"}} {(payload.get('limits') or {}).get('per_day', CAP_PER_DAY)}",
    ]
    return "\n".join(lines) + "\n"


def paths_summary(paths: Sequence[str] | None = None) -> str:
    """Human list of the counted prefixes (PR bodies and help text)."""
    return ", ".join(paths or [*PATH_PREFIXES, *ROOT_FILES, f"{ROLE_PREFIX}<role>/"])
