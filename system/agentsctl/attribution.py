"""Deterministic project attribution for inbox messages.

A message names the project it is about in several places: the form field
(``--project``), paths inside the subject/body, a PR or repository in
``refs``, the branch it ran on and the worktree it was dispatched into. When
the form field is empty those are the only evidence, and this module resolves
them without a model:

* an explicit project always wins -- even one that is not a registered slug;
* subject/body paths (``.../projects/<slug>`` and ``projects/<slug>/``) and
  repository signals (a ``refs`` PR URL, ``owner/repo#n``, ``repo:<owner/repo>``
  or a ``refs`` repo key matched against the registry's ``repo`` field) are
  *strong*: they say what the message is about;
* the worktree and the branch name are *contextual*: they say where the work
  ran, so they only decide when no strong signal exists;
* two different slugs at the same strength are a conflict: the answer is no
  project plus ``ambiguous``, never a guess.

``refs.scope`` is deliberately ignored. It is derived from the explicit
project when a run is dispatched, so it is never independent evidence about it.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import db

#: ``refs_json`` key recording how the stored project was decided.
SOURCE_KEY = "project_source"
SOURCE_EXPLICIT = "explicit"
SOURCE_INFERRED = "inferred"
SOURCE_NONE = ""

STRONG = "strong"
CONTEXT = "context"

#: ``refs`` keys that may carry a repository name outright.
REPO_REF_KEYS = (
    "repo",
    "repository",
    "repos",
    "pr_repo",
    "base_repo",
    "head_repo",
    "target_repo",
)

#: ``refs`` subtrees that are derived from the project, not evidence about it.
DERIVED_REF_KEYS = ("scope",)

#: The backfill's audit actions. ``message.project`` is one row per update,
#: ``message.project.revert`` one per revert, so the change is reviewable.
AUDIT_ACTION = "message.project"
AUDIT_REVERT = "message.project.revert"
BACKFILL_ACTOR = "agentsctl:project-backfill"

#: Audited re-tag of named rows, separate from the backfill so each revert
#: path only ever undoes its own writes.
AUDIT_RETAG = "message.project.retag"
AUDIT_RETAG_REVERT = "message.project.retag.revert"
RETAG_ACTOR = "agentsctl:project-retag"

# A path token ends at whitespace, sentence punctuation or a closing bracket. It
# must not be followed by a path character (``/``, ``-``, ``.``, a word char), or
# ``/projects/showcase-local`` and ``delve.worktrees`` would match their shorter
# neighbours.
_AFTER = r"(?=$|[\s,;:()\[\]{}<>\"'`!?*|/])"
_BEFORE = r"(?<![\w/~.-])"

_GITHUB_URL_RE = re.compile(r"github\.com[/:]([\w.-]+)/([\w.-]+)", re.IGNORECASE)
# ``owner/repo`` or ``owner/repo#12``, optionally prefixed with ``repo:``. A
# value with more than one slash (a file path) is not a repository.
_OWNER_REPO_RE = re.compile(r"^(?:repo:)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:#\d+)?$")
# ``owner/repo#12`` in a subject or body. The ``#`` keeps plain paths and
# prose slashes out of it: only a PR/issue reference names a repository.
_TEXT_REPO_RE = re.compile(
    r"(?<![\w/])(?:repo:)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)#\d+"
)


@dataclass(frozen=True)
class Attribution:
    """The resolved project plus why it was chosen."""

    project: str | None
    source: str
    ambiguous: bool
    detail: str
    strong: tuple[str, ...] = ()
    context: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "project": self.project,
            "source": self.source,
            "ambiguous": self.ambiguous,
            "detail": self.detail,
            "strong": list(self.strong),
            "context": list(self.context),
        }


def _norm_path(value: object) -> str:
    return str(value or "").strip().replace("\\", "/").rstrip("/")


def source_of(project: object, refs: object) -> str:
    """Read the stored source for a row; an unmarked project is explicit.

    Rows written before this module carry no marker and were always entered by
    hand (or inherited from a tagged parent), so they read as explicit rather
    than as unattributed.
    """
    stored = ""
    if isinstance(refs, dict):
        stored = str(refs.get(SOURCE_KEY) or "").strip().lower()
    if stored in (SOURCE_EXPLICIT, SOURCE_INFERRED):
        return stored
    return SOURCE_EXPLICIT if str(project or "").strip() else SOURCE_NONE


class Resolver:
    """Resolve one message's project from the registry and its own signals."""

    def __init__(self, org, home: Path | None = None):
        self.home = Path(home) if home is not None else None
        self.slugs = sorted(getattr(org, "projects", {}) or {})
        self._slug_by_lower = {slug.lower(): slug for slug in self.slugs}
        self._paths: dict[str, set[str]] = {}
        self._repos: dict[str, set[str]] = {}
        self._basenames: dict[str, set[str]] = {}
        for slug in self.slugs:
            project = org.projects[slug]
            path = self._project_path(project)
            if path:
                self._paths.setdefault(path.lower(), set()).add(slug)
            name = str(getattr(project, "repo", None) or "").strip().lower().rstrip("/")
            if name.endswith(".git"):
                name = name[: -len(".git")]
            if name:
                self._repos.setdefault(name, set()).add(slug)
                self._basenames.setdefault(name.rsplit("/", 1)[-1], set()).add(slug)

        # Two registry entries for the same checkout and repo are one project
        # under two names (``showcase`` and ``showcase-local``). That is a
        # registry alias, not a message conflict: the shortest slug is the
        # canonical name, and the alias pair is reported, never hidden.
        groups: dict[tuple[str, str], list[str]] = {}
        for slug in self.slugs:
            project = org.projects[slug]
            path = self._project_path(project)
            repo = str(getattr(project, "repo", None) or "").strip().lower()
            if path:
                groups.setdefault((repo, path.lower()), []).append(slug)
        self._aliases: dict[str, str] = {}
        self.alias_groups: dict[str, tuple[str, ...]] = {}
        for members in groups.values():
            if len(members) < 2:
                continue
            canonical = sorted(members, key=lambda slug: (len(slug), slug))[0]
            self.alias_groups[canonical] = tuple(sorted(members))
            for slug in members:
                self._aliases[slug] = canonical

        absolute = sorted(self._paths, key=len, reverse=True)
        self._abs_re = (
            re.compile(_BEFORE + r"(" + "|".join(re.escape(p) for p in absolute) + r")" + _AFTER, re.IGNORECASE)
            if absolute
            else None
        )
        # A relative path may continue with another segment (a file under the
        # project), so it allows a trailing slash; the slug itself must be whole.
        self._rel_re = re.compile(
            _BEFORE + r"projects/([a-z0-9][a-z0-9-]*)(?=$|[/\s,;:()\[\]{}<>\"'`!?*|])",
            re.IGNORECASE,
        )

    def _project_path(self, project: object) -> str:
        """Registry path for matching, resolved against home when relative."""
        raw = _norm_path(getattr(project, "path", None))
        if not raw:
            return ""
        path = Path(raw).expanduser()
        if not path.is_absolute() and self.home is not None:
            path = (self.home / path).resolve()
        return _norm_path(path)

    # -- individual signals -------------------------------------------------
    def text_signals(self, text: str) -> set[str]:
        """Slugs named by a path inside the subject/body text."""
        found: set[str] = set()
        if not text:
            return found
        if self._abs_re is not None:
            for match in self._abs_re.finditer(text):
                found |= self._paths.get(match.group(1).lower(), set())
        for match in self._rel_re.finditer(text):
            slug = self._slug_by_lower.get(match.group(1).lower())
            if slug:
                found.add(slug)
        repos = {f"{match.group(1)}/{match.group(2)}" for match in _GITHUB_URL_RE.finditer(text)}
        repos |= {
            f"{match.group(1)}/{match.group(2)}" for match in _TEXT_REPO_RE.finditer(text)
        }
        for repo in repos:
            found |= self.repo_signal(repo)
        return found

    def repo_signal(self, repo: object) -> set[str]:
        """Slugs whose registry repo matches ``repo`` (owner/repo or bare name)."""
        name = str(repo or "").strip().strip("`'\"").lower().rstrip("/")
        if not name:
            return set()
        if name.endswith(".git"):
            name = name[: -len(".git")]
        if "/" in name:
            owner, _, tail = name.partition("/")
            if not owner or not tail or "/" in tail:
                return set()
            name = f"{owner}/{tail}"
        slugs = self._repos.get(name)
        if slugs:
            return set(slugs)
        return set(self._basenames.get(name.rsplit("/", 1)[-1], ()))

    def refs_signals(self, refs: object) -> set[str]:
        """Slugs named by repositories or a declared project in ``refs``.

        ``inputs.project`` is how older dispatchers carried the project when
        the ``next_actions`` contract omitted a top-level field.
        """
        if not isinstance(refs, dict):
            return set()
        repos: set[str] = set()
        for key in REPO_REF_KEYS:
            value = refs.get(key)
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str) and "/" in item:
                    repos.add(item)
        for value in _strings(refs, skip=DERIVED_REF_KEYS):
            for match in _GITHUB_URL_RE.finditer(value):
                repos.add(f"{match.group(1)}/{match.group(2)}")
            candidate = value.strip().strip("`'\"")
            if " " not in candidate and _OWNER_REPO_RE.match(candidate):
                repos.add(candidate.partition("#")[0])
        found: set[str] = set()
        for repo in repos:
            found |= self.repo_signal(repo)
        inputs = refs.get("inputs")
        if isinstance(inputs, dict):
            declared = inputs.get("project")
            if isinstance(declared, str):
                slug = self._slug_by_lower.get(declared.strip().lower())
                if slug:
                    found.add(slug)
        return found

    def worktree_signal(self, worktree: object) -> set[str]:
        """Slug of the checkout a worktree path belongs to."""
        path = _norm_path(worktree)
        if not path:
            return set()
        for marker in (".worktrees/", "/worktrees/"):
            index = path.find(marker)
            if index > 0:
                path = path[:index].rstrip("/")
                break
        if not path:
            return set()
        slugs = self._paths.get(path.lower())
        if slugs:
            return set(slugs)
        head = path.split("/", 1)[0]
        if head.endswith(".worktrees"):
            head = head[: -len(".worktrees")]
        slug = self._slug_by_lower.get(head.lower())
        if slug:
            return {slug}
        match = self._rel_re.search(path)
        if match:
            slug = self._slug_by_lower.get(match.group(1).lower())
            if slug:
                return {slug}
        return set()

    def branch_signal(self, branch: object) -> set[str]:
        """Longest registered slug that prefixes the branch name.

        ``agent/<role>/...`` matches nothing, ``<slug>/<topic>`` matches that
        slug, and the longest prefix wins so ``showcase-local`` is not read as
        ``showcase``.
        """
        name = str(branch or "").strip().lower()
        if not name:
            return set()
        best = ""
        for slug in self.slugs:
            low = slug.lower()
            if (name == low or name.startswith(low + "/") or name.startswith(low + "-")) and len(low) > len(best):
                best = low
        return {self._slug_by_lower[best]} if best else set()

    # -- resolution ---------------------------------------------------------
    def _collapse(self, slugs: set[str]) -> tuple[set[str], str]:
        """Fold registry aliases and describe the chosen name."""
        collapsed = {self._aliases.get(slug, slug) for slug in slugs}
        note = ""
        if len(collapsed) == 1:
            canonical = next(iter(collapsed))
            members = self.alias_groups.get(canonical)
            if members and set(members) & slugs:
                note = " (alias " + "/".join(members) + ")"
        return collapsed, note

    def resolve(
        self,
        *,
        subject: str = "",
        body: str = "",
        refs: object = None,
        branch: object = None,
        worktree: object = None,
        project: object = None,
    ) -> Attribution:
        explicit = str(project or "").strip()
        if explicit:
            return Attribution(explicit, SOURCE_EXPLICIT, False, "explicit project")

        raw_strong = self.text_signals(f"{subject or ''}\n{body or ''}") | self.refs_signals(refs)
        strong, alias = self._collapse(raw_strong)
        if strong:
            if len(strong) == 1:
                return Attribution(
                    next(iter(strong)),
                    SOURCE_INFERRED,
                    False,
                    "subject/body path or refs repo" + alias,
                    strong=tuple(sorted(strong)),
                )
            return Attribution(
                None,
                SOURCE_NONE,
                True,
                "conflicting strong signals: " + ", ".join(sorted(strong)),
                strong=tuple(sorted(strong)),
            )

        raw_context = self.worktree_signal(worktree) | self.branch_signal(branch)
        context, alias = self._collapse(raw_context)
        if context:
            if len(context) == 1:
                return Attribution(
                    next(iter(context)),
                    SOURCE_INFERRED,
                    False,
                    "worktree or branch" + alias,
                    context=tuple(sorted(context)),
                )
            return Attribution(
                None,
                SOURCE_NONE,
                True,
                "conflicting worktree/branch signals: " + ", ".join(sorted(context)),
                context=tuple(sorted(context)),
            )
        return Attribution(None, SOURCE_NONE, False, "no signal")


def infer(org, home: Path | None, **signals) -> Attribution:
    """One-shot resolve; builds the registry index for a single message."""
    return Resolver(org, home).resolve(**signals)


def _strings(value: object, *, skip: tuple[str, ...] = (), _depth: int = 0):
    """Every string in a JSON value, skipping the keys in ``skip``."""
    if _depth > 8:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in skip:
                continue
            yield from _strings(item, skip=skip, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item, skip=skip, _depth=_depth + 1)


# ---------------------------------------------------------------------------
# backfill
# ---------------------------------------------------------------------------


@dataclass
class Update:
    message_id: str
    project: str
    detail: str
    previous: str | None = None
    whitespace: bool = False


@dataclass
class Backfill:
    """Counters for one dry run, apply or revert."""

    mode: str
    scanned: int = 0
    tagged: int = 0
    untagged: int = 0
    whitespace: int = 0
    inferred: int = 0
    ambiguous: int = 0
    no_signal: int = 0
    projects: dict[str, int] = field(default_factory=dict)
    conflicts: dict[str, int] = field(default_factory=dict)
    updated: int = 0
    reverted: int = 0
    skipped: int = 0
    revertable: int = 0
    updates: list[Update] = field(default_factory=list)
    sample: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    backup: str | None = None
    limit: int | None = None
    truncated: bool = False

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "scanned": self.scanned,
            "tagged": self.tagged,
            "untagged": self.untagged,
            "whitespace": self.whitespace,
            "inferred": self.inferred,
            "ambiguous": self.ambiguous,
            "no_signal": self.no_signal,
            "projects": dict(sorted(self.projects.items())),
            "conflicts": dict(sorted(self.conflicts.items())),
            "updated": self.updated,
            "reverted": self.reverted,
            "skipped": self.skipped,
            "revertable": self.revertable,
            "pending": len(self.updates),
            "sample": self.sample,
            "errors": self.errors,
            "backup": self.backup,
            "limit": self.limit,
            "truncated": self.truncated,
        }


def _project_lines(report: Backfill) -> list[str]:
    if not report.projects:
        return []
    lines = ["per project:"]
    for slug, count in sorted(report.projects.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"  {slug:<18} {count}")
    return lines


SAMPLE_SIZE = 10


def snapshot_db(settings, label: str = "project-backfill") -> Path:
    """Copy the live database with SQLite's backup API before a write run."""
    destination = (
        settings.runtime_dir
        / "backups"
        / f"{settings.db_path.name}.pre-{label}-{db.utcnow().strftime('%Y%m%d-%H%M%S')}.sqlite"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(settings.db_path), timeout=15)
    target = sqlite3.connect(str(destination))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return destination


def _rows(conn, limit: int | None):
    query = (
        "SELECT id, subject, body, project, branch, worktree, refs_json"
        " FROM messages ORDER BY created_at, id"
    )
    for index, row in enumerate(conn.execute(query)):
        if limit is not None and index >= limit:
            return
        yield row


def _untagged(project: object) -> bool:
    return project is None or str(project).strip() == ""


def _whitespace(project: object) -> bool:
    return project is not None and str(project).strip() == ""


def run(
    conn,
    settings,
    org,
    *,
    apply: bool = False,
    revert: bool = False,
    limit: int | None = None,
) -> Backfill:
    """Scan messages and (with ``apply``/``revert``) rewrite their projects.

    Dry run by default: nothing is written and no backup is taken. ``apply``
    infers only rows whose project is empty (whitespace-only counts as empty),
    in one transaction, and writes an audit row per message. ``revert`` undoes
    only rows still marked ``project_source=inferred`` and only while their
    project still equals what the audit recorded, so a hand edit wins.
    """
    if apply and revert:
        raise ValueError("apply and revert are mutually exclusive")
    resolver = Resolver(org, getattr(settings, "home", None))
    report = Backfill(
        mode="revert" if revert else ("apply" if apply else "dry-run"),
        limit=limit,
    )
    if revert:
        return _revert(conn, settings, report)
    return _scan(conn, settings, resolver, report, apply=apply)


def _scan(conn, settings, resolver: Resolver, report: Backfill, *, apply: bool) -> Backfill:
    for row in _rows(conn, report.limit):
        report.scanned += 1
        project = row["project"]
        if not _untagged(project):
            report.tagged += 1
            continue
        whitespace = _whitespace(project)
        if whitespace:
            report.whitespace += 1
        else:
            report.untagged += 1
        refs = db.loads(row["refs_json"], {})
        found = resolver.resolve(
            subject=row["subject"] or "",
            body=row["body"] or "",
            refs=refs,
            branch=row["branch"],
            worktree=row["worktree"],
        )
        if found.ambiguous:
            report.ambiguous += 1
            report.conflicts[found.detail] = report.conflicts.get(found.detail, 0) + 1
            continue
        if not found.project:
            report.no_signal += 1
            continue
        report.inferred += 1
        report.projects[found.project] = report.projects.get(found.project, 0) + 1
        update = Update(
            message_id=row["id"],
            project=found.project,
            detail=found.detail,
            previous=project,
            whitespace=whitespace,
        )
        report.updates.append(update)
        if len(report.sample) < SAMPLE_SIZE:
            report.sample.append(
                {
                    "id": update.message_id,
                    "project": update.project,
                    "previous": update.previous,
                    "why": update.detail,
                    "was_whitespace": whitespace,
                    "subject": (row["subject"] or "")[:60],
                }
            )
    if not apply:
        return report
    if not report.updates:
        return report
    report.backup = str(snapshot_db(settings))
    with db.transaction(conn):
        for update in report.updates:
            row = conn.execute(
                "SELECT project, refs_json FROM messages WHERE id = ?", (update.message_id,)
            ).fetchone()
            if row is None or not _untagged(row["project"]):
                # A concurrent send may have tagged it since the scan; the
                # stored tag is the authority, so leave it alone.
                report.skipped += 1
                continue
            refs = db.loads(row["refs_json"], {})
            refs = dict(refs) if isinstance(refs, dict) else {}
            refs[SOURCE_KEY] = SOURCE_INFERRED
            conn.execute(
                "UPDATE messages SET project = ?, refs_json = ?, updated_at = ? WHERE id = ?",
                (update.project, db.dumps(refs), db.iso(), update.message_id),
            )
            db.audit(
                conn,
                BACKFILL_ACTOR,
                AUDIT_ACTION,
                update.message_id,
                {
                    "from": update.previous,
                    "to": update.project,
                    "source": SOURCE_INFERRED,
                    "why": update.detail,
                },
            )
            report.updated += 1
    return report


def _revert(conn, settings, report: Backfill) -> Backfill:
    # Only rows this module tagged can be reverted; the refs marker is checked
    # in Python, so a tag the operator typed by hand is never touched.
    candidates = []
    for row in _rows(conn, report.limit):
        report.scanned += 1
        if _untagged(row["project"]):
            report.untagged += 1
            continue
        report.tagged += 1
        refs = db.loads(row["refs_json"], {})
        if not isinstance(refs, dict) or str(refs.get(SOURCE_KEY) or "").strip().lower() != SOURCE_INFERRED:
            continue
        audit = conn.execute(
            "SELECT detail_json FROM audit WHERE action = ? AND target = ? ORDER BY id DESC LIMIT 1",
            (AUDIT_ACTION, row["id"]),
        ).fetchone()
        detail = db.loads(audit["detail_json"], {}) if audit is not None else {}
        detail = detail if isinstance(detail, dict) else {}
        if str(detail.get("to") or "") != str(row["project"]):
            # The tag was edited by hand after the backfill wrote it.
            report.skipped += 1
            continue
        report.revertable += 1
        report.projects[row["project"]] = report.projects.get(row["project"], 0) + 1
        candidates.append((row["id"], str(row["project"]), detail.get("from")))
    if not candidates:
        return report
    report.backup = str(snapshot_db(settings, label="project-revert"))
    with db.transaction(conn):
        for message_id, project, previous in candidates:
            current = conn.execute(
                "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            if current is None or str(current["project"] or "") != project:
                report.skipped += 1
                continue
            refs = db.loads(current["refs_json"], {})
            refs = dict(refs) if isinstance(refs, dict) else {}
            refs.pop(SOURCE_KEY, None)
            conn.execute(
                "UPDATE messages SET project = ?, refs_json = ?, updated_at = ? WHERE id = ?",
                (previous, db.dumps(refs), db.iso(), message_id),
            )
            db.audit(
                conn,
                BACKFILL_ACTOR,
                AUDIT_REVERT,
                message_id,
                {"from": project, "to": previous, "source": SOURCE_INFERRED},
            )
            report.reverted += 1
    return report


@dataclass
class RetagUpdate:
    message_id: str
    previous: str | None
    previous_source: str
    subject: str = ""
    detail: str = ""


@dataclass
class Retag:
    """Counters for one audited re-tag dry run, apply or revert."""

    mode: str
    project: str
    reason: str = ""
    requested: int = 0
    updated: int = 0
    unchanged: int = 0
    reverted: int = 0
    skipped: int = 0
    updates: list[RetagUpdate] = field(default_factory=list)
    backup: str | None = None
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        sample = []
        for item in self.updates[:SAMPLE_SIZE]:
            target = self.project if self.mode != "revert" else item.previous
            sample.append(
                {
                    "id": item.message_id,
                    "from": item.previous if self.mode != "revert" else self.project,
                    "to": target,
                    "subject": (item.subject or "")[:60],
                }
            )
        return {
            "mode": self.mode,
            "project": self.project,
            "reason": self.reason,
            "requested": self.requested,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "reverted": self.reverted,
            "skipped": self.skipped,
            "pending": len(self.updates),
            "sample": sample,
            "errors": self.errors,
            "backup": self.backup,
        }


def _source_marker(refs: object) -> str:
    if isinstance(refs, dict):
        stored = str(refs.get(SOURCE_KEY) or "").strip().lower()
        if stored in (SOURCE_EXPLICIT, SOURCE_INFERRED):
            return stored
    return SOURCE_NONE


def retag(
    conn,
    settings,
    *,
    project: str,
    message_ids: list[str],
    apply: bool = False,
    revert: bool = False,
    reason: str = "",
) -> Retag:
    """Audited re-tag of explicit messages, one transaction with a backup.

    Forward mode moves each named message to ``project``. Revert mode undoes
    the latest retag toward ``project`` while the row still carries it; a hand
    edit after the retag wins. Both modes snapshot the database first and audit
    every changed row.
    """
    if apply and revert:
        raise ValueError("apply and revert are mutually exclusive")
    target = str(project or "").strip()
    if not target:
        raise ValueError("project is required")
    report = Retag(
        mode="revert" if revert else ("apply" if apply else "dry-run"),
        project=target,
        reason=str(reason or ""),
    )
    ids = [str(item).strip() for item in message_ids if str(item).strip()]
    report.requested = len(ids)
    if revert:
        return _retag_revert(conn, settings, report, ids)
    if not ids:
        return report
    for message_id in ids:
        row = conn.execute(
            "SELECT project, refs_json, subject FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            report.errors.append(f"{message_id}: not found")
            continue
        current = row["project"]
        if str(current or "").strip() == target:
            report.unchanged += 1
            continue
        report.updates.append(
            RetagUpdate(
                message_id=message_id,
                previous=current,
                previous_source=_source_marker(db.loads(row["refs_json"], {})),
                subject=row["subject"] or "",
                detail=f"retag to {target}",
            )
        )
    if not apply or not report.updates:
        return report
    report.backup = str(snapshot_db(settings, label="project-retag"))
    with db.transaction(conn):
        for update in report.updates:
            row = conn.execute(
                "SELECT project, refs_json FROM messages WHERE id = ?", (update.message_id,)
            ).fetchone()
            if row is None or str(row["project"] or "") != str(update.previous or ""):
                report.skipped += 1
                continue
            refs = db.loads(row["refs_json"], {})
            refs = dict(refs) if isinstance(refs, dict) else {}
            refs[SOURCE_KEY] = SOURCE_EXPLICIT
            conn.execute(
                "UPDATE messages SET project = ?, refs_json = ?, updated_at = ? WHERE id = ?",
                (target, db.dumps(refs), db.iso(), update.message_id),
            )
            db.audit(
                conn,
                RETAG_ACTOR,
                AUDIT_RETAG,
                update.message_id,
                {
                    "from": update.previous,
                    "to": target,
                    "source": SOURCE_EXPLICIT,
                    "from_source": update.previous_source,
                    "why": report.reason or "operator retag",
                },
            )
            report.updated += 1
    return report


def _retag_revert(conn, settings, report: Retag, ids: list[str]) -> Retag:
    for message_id in ids:
        audit = conn.execute(
            "SELECT detail_json FROM audit WHERE action = ? AND target = ? ORDER BY id DESC LIMIT 1",
            (AUDIT_RETAG, message_id),
        ).fetchone()
        if audit is None:
            report.skipped += 1
            continue
        detail = db.loads(audit["detail_json"], {}) or {}
        if not isinstance(detail, dict) or str(detail.get("to") or "") != report.project:
            report.skipped += 1
            continue
        row = conn.execute(
            "SELECT project, refs_json, subject FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            report.errors.append(f"{message_id}: not found")
            continue
        if str(row["project"] or "").strip() != report.project:
            report.skipped += 1
            continue
        report.updates.append(
            RetagUpdate(
                message_id=message_id,
                previous=detail.get("from"),
                previous_source=str(detail.get("from_source") or ""),
                subject=row["subject"] or "",
                detail=f"revert retag from {report.project}",
            )
        )
    if not report.updates:
        return report
    report.backup = str(snapshot_db(settings, label="project-retag-revert"))
    with db.transaction(conn):
        for update in report.updates:
            row = conn.execute(
                "SELECT project, refs_json FROM messages WHERE id = ?", (update.message_id,)
            ).fetchone()
            if row is None or str(row["project"] or "").strip() != report.project:
                report.skipped += 1
                continue
            refs = db.loads(row["refs_json"], {})
            refs = dict(refs) if isinstance(refs, dict) else {}
            if update.previous_source in (SOURCE_EXPLICIT, SOURCE_INFERRED):
                refs[SOURCE_KEY] = update.previous_source
            else:
                refs.pop(SOURCE_KEY, None)
            conn.execute(
                "UPDATE messages SET project = ?, refs_json = ?, updated_at = ? WHERE id = ?",
                (update.previous, db.dumps(refs), db.iso(), update.message_id),
            )
            db.audit(
                conn,
                RETAG_ACTOR,
                AUDIT_RETAG_REVERT,
                update.message_id,
                {
                    "from": report.project,
                    "to": update.previous,
                    "source": update.previous_source or SOURCE_NONE,
                },
            )
            report.reverted += 1
    return report


def format_retag(report: Retag) -> str:
    lines = [
        f"project retag: {report.mode}  project {report.project}  requested {report.requested}"
    ]
    if report.mode == "revert":
        lines.append(f"reverted: {report.reverted}  skipped: {report.skipped}")
    else:
        lines.append(
            f"updated: {report.updated}  unchanged: {report.unchanged}  skipped: {report.skipped}"
        )
    if report.reason:
        lines.append(f"reason: {report.reason}")
    if report.backup:
        lines.append(f"backup: {report.backup}")
    for error in report.errors:
        lines.append(f"error: {error}")
    if report.updates:
        lines.append("sample:")
        for item in report.updates[:SAMPLE_SIZE]:
            target = report.project if report.mode != "revert" else item.previous
            lines.append(
                f"  {item.message_id}  {item.previous!r} -> {target!r}  {(item.subject or '')[:60]}"
            )
    return "\n".join(lines)


def format_report(report: Backfill) -> str:
    """Human summary: counts per project, whitespace, ambiguity and a sample."""
    lines: list[str] = []
    head = f"project backfill: {report.mode}  scanned {report.scanned}"
    if report.limit is not None:
        head += f" (limit {report.limit})"
    lines.append(head)
    lines.append(
        f"tagged: {report.tagged}  untagged: {report.untagged}  "
        f"whitespace: {report.whitespace}"
    )
    if report.mode == "revert":
        lines.append(f"revertable: {report.revertable}  reverted: {report.reverted}  skipped: {report.skipped}")
    else:
        lines.append(
            f"inferred: {report.inferred}  ambiguous: {report.ambiguous}  "
            f"no signal: {report.no_signal}"
        )
        if report.conflicts:
            lines.append("ambiguous:")
            for reason, count in sorted(report.conflicts.items(), key=lambda item: (-item[1], item[0])):
                lines.append(f"  {count:>5}  {reason}")
        if report.mode == "apply":
            lines.append(f"updated: {report.updated}  skipped: {report.skipped}")
    lines.extend(_project_lines(report))
    if report.backup:
        lines.append(f"backup: {report.backup}")
    for error in report.errors:
        lines.append(f"error: {error}")
    if report.sample:
        lines.append("sample:")
        for item in report.sample:
            previous = item.get("previous")
            was = f" (was {previous!r})" if previous not in (None, "") else ""
            lines.append(
                f"  {item['id']}  {item['project']:<14} {item['why']}{was}  {item['subject']}"
            )
    return "\n".join(lines)
