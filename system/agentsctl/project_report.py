"""One bounded, read-only brief for a registered project (SI-155).

``agentsctl report --project <slug>`` composes the same facts a project lead
otherwise gathers from four places: the project registry entry (the panel's
``/api/projects`` view), the last merged PR, the open PRs (``/api/prs``), the
7-day project spend from ``agentsctl metrics --project`` (SI-154), and the
project notes index path used by the prompt notes block (SI-086).

The text brief is bounded under 2000 bytes and every line starts with a path or
a ``#<pr>`` citation.  A project with no runs still prints its registry line.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

from . import docs as project_docs, metrics_shared, metrics_router, prompt_blocks
from .config import ConfigError, Org, ProjectConfig, Settings

# The brief is "under 2000 bytes"; the formatter keeps the rendered text
# strictly below this ceiling.
MAX_BYTES = 2000
DEFAULT_DAYS = 7
OPEN_PR_LIMIT = 100
MERGED_SCAN_LIMIT = 20
TITLE_LIMIT = 60

GhJson = Callable[[list[str]], object]


def _short(value: object, limit: int = TITLE_LIMIT) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _default_gh(argv: list[str]) -> object:
    from .cli import _gh_json_optional

    return _gh_json_optional(argv)


def _gh_optional(gh_json: GhJson, argv: list[str]) -> list[dict] | None:
    """Rows from one gh call, or ``None`` when the token/command is unreadable."""
    try:
        rows = gh_json(argv)
    except Exception:
        return None
    if rows is None:
        return None
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


def _pr_number(row: dict) -> str:
    number = row.get("number")
    return str(number) if number is not None else "?"


def _last_merged(repo: str | None, gh_json: GhJson) -> tuple[dict | None, bool]:
    if not repo:
        return None, True
    rows = _gh_optional(
        gh_json,
        [
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "merged",
            "--limit",
            str(MERGED_SCAN_LIMIT),
            "--json",
            "number,title,url,mergedAt",
        ],
    )
    if rows is None:
        return None, False
    rows = [row for row in rows if row.get("number") is not None]
    if not rows:
        return None, True
    rows.sort(
        key=lambda row: str(row.get("mergedAt") or row.get("merged_at") or ""),
        reverse=True,
    )
    return rows[0], True


def _open_prs(repo: str | None, gh_json: GhJson) -> list[dict] | None:
    if not repo:
        return []
    rows = _gh_optional(
        gh_json,
        [
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--limit",
            str(OPEN_PR_LIMIT),
            "--json",
            "number,title,url",
        ],
    )
    if rows is None:
        return None
    return [row for row in rows if row.get("number") is not None]


def _notes_index(root: Path | None) -> Path | None:
    """The project notes index path (README.md, else first *.md)."""
    if root is None:
        return None
    notes = root / "notes"
    try:
        if not notes.is_dir():
            return None
        index = prompt_blocks._notes_index_file(notes)
    except OSError:
        return None
    if index is None:
        return None
    try:
        return index.resolve()
    except OSError:
        return index


def _registry_root(
    settings: Settings, project: ProjectConfig, entry: dict | None
) -> Path | None:
    if entry and entry.get("path"):
        return Path(entry["path"])
    return project.workdir(settings.home)


def _merged_line(basis: str, row: dict | None, readable: bool) -> str:
    if not row:
        return f"{basis} last_merged={'none' if readable else 'unreadable'}"
    parts = [f"#{_pr_number(row)}", "merged"]
    merged_at = str(row.get("mergedAt") or row.get("merged_at") or "").strip()
    if merged_at:
        parts.append(merged_at)
    url = str(row.get("url") or "").strip()
    if url:
        parts.append(url)
    title = _short(row.get("title"))
    if title:
        parts.append(title)
    return " ".join(parts)


def _open_line(row: dict) -> str:
    parts = [f"#{_pr_number(row)}", "open"]
    url = str(row.get("url") or "").strip()
    if url:
        parts.append(url)
    title = _short(row.get("title"))
    if title:
        parts.append(title)
    return " ".join(parts)


def _join(lines: list[str]) -> str:
    return "\n".join(lines) + ("\n" if lines else "")


def _fits(lines: list[str], max_bytes: int) -> bool:
    return len(_join(lines).encode("utf-8")) < max_bytes


def _bounded_lines(
    before: list[str],
    open_lines: list[str],
    after: list[str],
    omitted_line: Callable[[int], str],
    max_bytes: int,
) -> tuple[list[str], int]:
    """Keep whole, valid lines under ``max_bytes``; drop open-PR rows first."""
    selected = list(open_lines)
    omitted = 0
    while selected and not _fits(before + selected + after, max_bytes):
        selected.pop()
        omitted += 1
    if omitted:
        while selected and not _fits(
            before + selected + [omitted_line(omitted)] + after, max_bytes
        ):
            selected.pop()
            omitted += 1
        with_omitted = before + selected + [omitted_line(omitted)] + after
        if _fits(with_omitted, max_bytes):
            return with_omitted, omitted
    lines = before + selected + after
    if _fits(lines, max_bytes):
        return lines, omitted
    # Pathological path/title lengths: keep only lines that still fit whole.
    kept: list[str] = []
    for line in lines:
        if _fits(kept + [line], max_bytes):
            kept.append(line)
    return kept, omitted


def build_brief(
    settings: Settings,
    org: Org,
    conn: sqlite3.Connection,
    slug: str,
    *,
    days: int = DEFAULT_DAYS,
    gh_json: GhJson | None = None,
    max_bytes: int = MAX_BYTES,
) -> dict:
    """Build one bounded brief payload for ``slug``.

    Raises :class:`ConfigError` for an unregistered slug, naming the known
    projects and the project registry path.
    """
    selected = str(slug or "").strip()
    if selected not in org.projects:
        known = ", ".join(sorted(org.projects)) or "(none)"
        raise ConfigError(
            f"unknown project {selected!r}; known: {known}"
            f" (registry: {settings.org_config_path})"
        )
    project = org.projects[selected]
    gh_json = gh_json or _default_gh

    listing = project_docs.projects_payload(settings.home, org)
    entry = next(
        (
            item
            for item in listing.get("projects", [])
            if item.get("slug") == selected
        ),
        None,
    )
    root = _registry_root(settings, project, entry)
    basis = str(root) if root is not None else (project.repo or project.slug)
    notes_path = _notes_index(root)

    metrics_shared.configure_peak_window(getattr(org, "peak_window", None))
    snapshot = metrics_router.snapshot(
        conn, days=days, home=settings.home, project=selected
    )
    cost = snapshot.get("cost") or {}
    try:
        usd = float(cost.get("est_usd") or 0.0)
    except (TypeError, ValueError):
        usd = 0.0

    last_merged, merged_readable = _last_merged(project.repo, gh_json)
    open_rows = _open_prs(project.repo, gh_json)
    open_readable = open_rows is not None
    rows = open_rows or []

    registry_line = (
        f"{basis} project={selected} repo={project.repo or '-'}"
        f" lead={project.lead or '-'}"
    )
    merged_line = _merged_line(basis, last_merged, merged_readable)
    if open_readable:
        open_summary = f"{basis} open_prs={len(rows)}"
        open_lines = [_open_line(row) for row in rows]
    else:
        open_summary = f"{basis} open_prs=unreadable"
        open_lines = []
    spend_line = f"{basis} {int(days)}d_spend=${usd:.4f}"
    notes_line = (
        f"{notes_path} notes_index"
        if notes_path is not None
        else f"{basis} notes_index=none"
    )

    lines, omitted = _bounded_lines(
        [registry_line, merged_line, open_summary],
        open_lines,
        [spend_line, notes_line],
        lambda count: f"{basis} open_prs_omitted={count}",
        max_bytes,
    )
    text = _join(lines)
    return {
        "project": selected,
        "registry": {
            "slug": selected,
            "path": basis,
            "repo": project.repo,
            "lead": project.lead,
            "site": project.site,
            "scope": project.scope,
        },
        "last_merged": last_merged,
        "last_merged_readable": merged_readable,
        "open_prs": [row for row in rows],
        "open_prs_readable": open_readable,
        "open_prs_omitted": omitted,
        "spend_7d": {"days": int(days), "est_usd": round(usd, 4)},
        "notes_index": str(notes_path) if notes_path is not None else None,
        "lines": lines,
        "text": text,
        "bytes": len(text.encode("utf-8")),
    }
