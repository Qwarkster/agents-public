"""Infer a project from a request that did not carry its ``project`` field.

Untagged project-repo work used to run and verify in the org root. Matching a
registered repository or checkout in the message text is deterministic: an
unambiguous match lets the dispatcher and runner tag/route the task instead of
running it untagged.
"""

from __future__ import annotations

import re
from pathlib import Path


def _refs_text(refs: object) -> str:
    if not isinstance(refs, dict):
        return ""
    parts: list[str] = []
    for value in refs.values():
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value)
    return "\n".join(parts)


def _org_root(org) -> Path | None:
    """The org checkout root (the org home), from the registry source path."""
    source = getattr(org, "source", None)
    if not source:
        return None
    try:
        return Path(source).resolve().parents[2]
    except (OSError, IndexError):
        return None


def _resolved_project_path(org, project) -> Path | None:
    """Resolve a project path against the org home, never the process cwd.

    A relative registry path such as ``../agents`` must resolve the same when
    the caller runs from a task worktree or another directory.
    """
    raw = getattr(project, "path", None)
    if not raw:
        return None
    path = Path(str(raw)).expanduser()
    root = _org_root(org)
    try:
        if not path.is_absolute():
            if root is None:
                return None
            path = root / path
        return path.resolve()
    except OSError:
        return None


def is_org_repo(org, project_or_slug: object) -> bool:
    """True for the project that is the org checkout itself.

    A deliberately broken or misconfigured path must not let inference
    re-attach the org repo either: the project whose slug or repo name matches
    the org checkout directory is still the same repository.
    """
    projects = (getattr(org, "projects", None) or {}) if org is not None else {}
    if isinstance(project_or_slug, str):
        project = projects.get(project_or_slug)
    else:
        project = project_or_slug
    if project is None:
        return False
    root = _org_root(org)
    if root is None:
        return False
    resolved = _resolved_project_path(org, project)
    if resolved is not None and resolved == root:
        return True
    expected = root.name.strip().lower()
    slug = str(getattr(project, "slug", None) or "").strip().lower()
    if expected and slug == expected:
        return True
    repo = str(getattr(project, "repo", None) or "").strip().lower().rstrip("/")
    return bool(expected and repo) and repo.rsplit("/", 1)[-1] == expected


def _org_repo(org, project) -> bool:
    """True for the project that is the org checkout itself."""
    return is_org_repo(org, project)


def signals(org, project) -> list[str]:
    """Return text signals for one project's repository or checkout path."""
    found: list[str] = []
    repo = str(getattr(project, "repo", None) or "").strip()
    if repo:
        found.append(repo.lower())
        name = repo.rsplit("/", 1)[-1]
        # Case-sensitive bare names such as UpstreamApp avoid matching prose like
        # "the test suite"; full owner/repo matching stays case-insensitive.
        if len(name) >= 4 and name != "agents":
            found.append(name)
    path = str(getattr(project, "path", None) or "").strip().rstrip("/")
    if path:
        found.append(path.lower())
    return found


def infer_project(org, subject: object = "", body: object = "", refs: object = None) -> str | None:
    """Return the one project whose repo/path the message names, else None."""
    projects = (getattr(org, "projects", None) or {}) if org is not None else {}
    if not projects:
        return None
    text = f"{subject or ''}\n{body or ''}\n{_refs_text(refs)}"
    if not text.strip():
        return None
    lowered = text.lower()
    matches: list[str] = []
    for slug, project in projects.items():
        if _org_repo(org, project):
            continue
        for signal in signals(org, project):
            if "/" in signal:
                hit = signal.lower() in lowered
            elif signal != signal.lower():
                hit = re.search(
                    r"(?<![A-Za-z0-9_-])" + re.escape(signal) + r"(?![A-Za-z0-9_-])",
                    text,
                ) is not None
            else:
                hit = re.search(
                    r"(?<![A-Za-z0-9_-])" + re.escape(signal) + r"(?![A-Za-z0-9_-])",
                    lowered,
                ) is not None
            if hit:
                matches.append(slug)
                break
    return matches[0] if len(matches) == 1 else None
