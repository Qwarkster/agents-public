"""Project plans: discovery, durable active/inactive state and the plan tick.

A *plan* is a markdown project-plan document checked into a registered project
checkout.  Discovery is deliberately narrow and deterministic:

* ``PLAN.md``, ``PLANS.md`` or ``ROADMAP.md`` (case-insensitive) at the
  project root or directly under ``docs/``;
* any markdown file directly under ``docs/plans/`` or ``plans/``;
* any markdown file at the project root or directly under ``docs/`` whose
  filename carries a ``plan``/``plans``/``roadmap`` token (for example
  ``docs/public-sync-plan-2026-12-23.md``).

Discovery never follows symlinks, skips dotfiles and stays at those fixed
directories, so it is cheap and cannot escape the checkout.  Humans can pin a
doc that the rule does not match with ``plan register`` and can ignore a
discovered plan with ``plan set <id> --state ignored`` (or ``plan ignore``).

State lives in one atomic JSON document under the host runtime dir
(``runtime/plans.json``) rather than the shared org.json because the panel and
CLI mutate it live and it is site-local.  Discovered plans default to
``inactive`` until a human activates them.

A plan is *covered* while any queued (including deferred/gated with a future
``not_before``), claimed or running task exists for its project (or a task's
refs name ``plan``/``plan_id``/``plans`` explicitly).  Plan-tick tasks
themselves never count as covering work, so the guard can skip while one is in
flight without masking the plan it is about to advance.

The deterministic guard ``agentsctl plan has-work [--lead <agent>]
[--skip-queued]`` exits 0 only when an active plan lacks a covering task and
records a ``plan.has_work`` audit row on every evaluation.  ``plan record``
writes a ``plan.tick.record`` audit row plus a ``runtime/usage/plan_tick.jsonl``
metrics line for each plan a plan tick handles.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import db, docs as project_docs, location, routing
from .config import Org, Settings

STORE_NAME = "plans.json"
STATES = ("active", "inactive", "ignored")
DEFAULT_STATE = "inactive"
PLAN_TICK_SCHEDULE_ID = "sched_plan_tick"
PLAN_TICK_SUBJECT_PREFIX = "plan tick"
COVERING_STATES = ("queued", "claimed", "running")
RECORD_STATUSES = ("created", "revived", "covered", "skipped")
PLAN_DOC_NAMES = {"plan.md", "plans.md", "roadmap.md"}
PLAN_DIR_NAMES = ("docs", "plans")
MARKDOWN_SUFFIXES = {".md", ".markdown"}
_PLAN_TOKEN_RE = re.compile(r"(?:^|[-_.\s])(plan|plans|roadmap)(?:[-_.\s]|$)", re.IGNORECASE)
_MESSAGE_ID_RE = re.compile(r"^msg_[A-Za-z0-9_-]{1,120}$")
MAX_TITLE_CHARS = 120
_LOCK = threading.Lock()


class PlanError(ValueError):
    """A structured plan error that maps onto an HTTP status and a CLI exit."""

    def __init__(self, status: int, code: str, message: str, *, payload: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = {"error": message, "code": code, **(payload or {})}


def _now_iso() -> str:
    return db.iso()


def store_path(settings: Settings) -> Path:
    return Path(settings.runtime_dir) / STORE_NAME


def metrics_path(settings: Settings) -> Path:
    return Path(settings.runtime_dir) / "usage" / "plan_tick.jsonl"


def plan_id(project: str, path: str) -> str:
    return f"{project}:{path}"


def _local_site(settings: Settings) -> str:
    raw = settings.get("AGENTS_SITE")
    if raw and str(raw).strip():
        try:
            return location.normalize(str(raw))
        except location.LocationError:
            pass
    try:
        return location.load(settings).name
    except location.LocationError:
        return location.DEFAULT_LOCATION


# -- discovery -------------------------------------------------------------


def _is_markdown(name: str) -> bool:
    return Path(name).suffix.lower() in MARKDOWN_SUFFIXES


def _has_plan_token(name: str) -> bool:
    stem = Path(name).stem
    return bool(_PLAN_TOKEN_RE.search(stem))


def _child_dir(parent: Path | None, wanted: str) -> Path | None:
    if parent is None or not parent.is_dir() or parent.is_symlink():
        return None
    try:
        entries = sorted(os.scandir(parent), key=lambda entry: entry.name.lower())
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.name.lower() != wanted:
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                return Path(entry.path)
        except OSError:
            continue
    return None


def _scan_plans_dir(directory: Path, root: Path, found: set[str], *, any_markdown: bool) -> None:
    if directory is None or not directory.is_dir() or directory.is_symlink():
        return
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name.lower())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        if not _is_markdown(entry.name):
            continue
        if not any_markdown and entry.name.lower() not in PLAN_DOC_NAMES and not _has_plan_token(entry.name):
            continue
        try:
            rel = Path(entry.path).relative_to(root).as_posix()
        except ValueError:  # pragma: no cover - defensive
            continue
        found.add(rel)


def discover_plan_docs(root: Path | None) -> list[str]:
    """Relative POSIX paths of plan docs in ``root`` (see module docstring)."""
    if root is None or not root.exists() or not root.is_dir() or root.is_symlink():
        return []
    try:
        root = root.resolve(strict=True)
    except OSError:
        return []
    found: set[str] = set()
    docs_dir = _child_dir(root, "docs")
    _scan_plans_dir(root, root, found, any_markdown=False)
    _scan_plans_dir(docs_dir, root, found, any_markdown=False)
    _scan_plans_dir(_child_dir(root, "plans"), root, found, any_markdown=True)
    _scan_plans_dir(_child_dir(docs_dir, "plans"), root, found, any_markdown=True)
    return sorted(found)


def _fallback_title(rel: str) -> str:
    stem = Path(rel).stem.replace("_", " ").replace("-", " ").strip()
    return (stem.capitalize() or rel)[:MAX_TITLE_CHARS]


def _doc_title(path: Path, rel: str) -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(64 * 1024)
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return _fallback_title(rel)
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^#{1,3}\s+(.+?)\s*#*$", stripped)
        if match:
            title = " ".join(match.group(1).split())
            if title:
                return title[:MAX_TITLE_CHARS]
    return _fallback_title(rel)


def _root_for(config, settings: Settings) -> Path | None:
    root = config.workdir(Path(settings.home))
    if root is None:
        return None
    try:
        return root.resolve(strict=True) if root.is_dir() else None
    except OSError:
        return None


# -- durable state store ---------------------------------------------------


def empty_document() -> dict:
    return {"version": 1, "plans": {}}


def _corrupt(path: Path, detail: str) -> PlanError:
    return PlanError(
        503,
        "plan_store_corrupt",
        f"{path} is not a valid plans document ({detail}); file left untouched for recovery",
    )


def load_store(settings: Settings) -> dict:
    path = store_path(settings)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_document()
    except OSError as exc:
        raise PlanError(503, "plan_store_unreadable", f"{path}: {exc}") from exc
    if not raw.strip():
        return empty_document()
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise _corrupt(path, str(exc)) from exc
    if not isinstance(document, dict) or not isinstance(document.get("plans"), dict):
        raise _corrupt(path, "expected an object with a 'plans' map")
    cleaned: dict[str, dict] = {}
    for ident, entry in document["plans"].items():
        if not isinstance(ident, str) or ":" not in ident or not isinstance(entry, dict):
            raise _corrupt(path, f"bad plan entry {ident!r}")
        project = entry.get("project")
        rel = entry.get("path")
        state = entry.get("state")
        if not isinstance(project, str) or not project or not isinstance(rel, str) or not rel:
            raise _corrupt(path, f"bad plan entry {ident!r}")
        if state not in STATES or ident != plan_id(project, rel):
            raise _corrupt(path, f"bad plan entry {ident!r}")
        cleaned[ident] = dict(entry)
    return {"version": 1, "plans": cleaned}


def _write(settings: Settings, document: dict) -> None:
    path = store_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:  # make the rename durable; best effort on exotic filesystems
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:  # pragma: no cover - platform dependent
        pass


# -- plan records ----------------------------------------------------------


def parse_plan_id(org: Org, raw: object) -> tuple[str, str]:
    if not isinstance(raw, str) or not raw.strip():
        raise PlanError(400, "invalid_request", "plan id is required")
    value = raw.strip()
    if ":" not in value:
        raise PlanError(
            400, "invalid_plan_id", f"plan id must be '<project>:<path>': {value!r}"
        )
    project, rel = value.split(":", 1)
    project = project.strip()
    rel = rel.strip()
    if not project or not rel:
        raise PlanError(
            400, "invalid_plan_id", f"plan id must be '<project>:<path>': {value!r}"
        )
    if project not in org.projects:
        raise PlanError(404, "unknown_project", f"unknown project: {project}")
    parts = Path(rel).parts
    if (
        rel.startswith(("/", "\\"))
        or re.match(r"^[A-Za-z]:[\\/]", rel)
        or not parts
        or any(part in ("", ".", "..") or part.startswith(".") for part in parts)
        or Path(rel).suffix.lower() not in MARKDOWN_SUFFIXES
    ):
        raise PlanError(400, "invalid_plan_id", f"invalid plan path: {rel!r}")
    return project, Path(rel).as_posix()


def _record(config, settings: Settings, store: dict, discovered: set[str], path: str) -> dict:
    ident = plan_id(config.slug, path)
    entry = store["plans"].get(ident)
    state = entry["state"] if entry else DEFAULT_STATE
    root = _root_for(config, settings)
    doc_path = (root / path) if root is not None else None
    exists = bool(doc_path is not None and doc_path.is_file() and not doc_path.is_symlink())
    return {
        "id": ident,
        "project": config.slug,
        "path": path,
        "title": _doc_title(doc_path, path) if exists and doc_path is not None else _fallback_title(path),
        "state": state,
        "active": state == "active",
        "discovered": path in discovered,
        "registered": bool(entry and entry.get("registered")),
        "exists": exists,
        "site": config.site,
        "updated_at": entry.get("updated_at") if entry else None,
        "updated_by": entry.get("updated_by") if entry else None,
    }


def _records_for_project(config, settings: Settings, store: dict) -> list[dict]:
    root = _root_for(config, settings)
    discovered = set(discover_plan_docs(root))
    stored_paths = {
        entry["path"]
        for ident, entry in store["plans"].items()
        if entry.get("project") == config.slug and ident == plan_id(config.slug, entry["path"])
    }
    paths = sorted(discovered | stored_paths)
    return [_record(config, settings, store, discovered, path) for path in paths]


def _find_record(org: Org, settings: Settings, store: dict, ident: str) -> dict:
    project, path = parse_plan_id(org, ident)
    config = org.projects[project]
    for record in _records_for_project(config, settings, store):
        if record["id"] == plan_id(project, path):
            return record
    raise PlanError(404, "unknown_plan", f"unknown plan: {ident}")


def list_payload(org: Org, settings: Settings, *, project: str | None = None) -> dict:
    """``GET /api/projects/plans`` and ``plan list --json`` payload."""
    if project:
        if project not in org.projects:
            raise PlanError(404, "unknown_project", f"unknown project: {project}")
        slugs = [project]
    else:
        slugs = sorted(org.projects)
    store = load_store(settings)
    plans: list[dict] = []
    for slug in slugs:
        plans.extend(_records_for_project(org.projects[slug], settings, store))
    plans.sort(key=lambda item: (item["project"], item["path"]))
    counts = {state: 0 for state in STATES}
    for item in plans:
        counts[item["state"]] = counts.get(item["state"], 0) + 1
    payload = {
        "updated_at": _now_iso(),
        "plans": plans,
        "counts": counts,
    }
    if project:
        payload["project"] = project
    return payload


def set_state(
    org: Org,
    settings: Settings,
    ident: object,
    state: object,
    *,
    updated_by: str = "cli",
    note: str | None = None,
) -> dict:
    """Set one plan's active/inactive/ignored state; returns the updated record."""
    if not isinstance(state, str) or state not in STATES:
        raise PlanError(
            400, "invalid_state", f"state must be one of {', '.join(STATES)}"
        )
    with _LOCK:
        store = load_store(settings)
        current = _find_record(org, settings, store, str(ident))
        project, path = parse_plan_id(org, str(ident))
        previous = current["state"]
        entry = dict(store["plans"].get(current["id"]) or {})
        updated = {
            "project": project,
            "path": path,
            "state": state,
            "registered": bool(entry.get("registered")),
            "updated_at": _now_iso(),
            "updated_by": updated_by,
        }
        if note is not None:
            updated["note"] = str(note)[:500]
        elif entry.get("note") is not None:
            updated["note"] = entry["note"]
        store["plans"][current["id"]] = updated
        _write(settings, store)
    store = load_store(settings)
    record = _record(org.projects[project], settings, store, set(discover_plan_docs(_root_for(org.projects[project], settings))), path)
    return {
        "ok": True,
        "plan": record,
        "previous_state": previous,
        "updated_at": updated["updated_at"],
    }


def set_state_payload(
    org: Org, settings: Settings, payload: object, *, updated_by: str = "web"
) -> dict:
    """Validate ``POST /api/projects/plans/state`` and apply the state change."""
    if not isinstance(payload, dict):
        raise PlanError(400, "invalid_request", "JSON body must be an object")
    extra = sorted(set(payload) - {"plan", "state"})
    if extra:
        raise PlanError(400, "invalid_request", f"unknown field(s): {', '.join(extra)}")
    if "plan" not in payload:
        raise PlanError(400, "invalid_request", "plan is required")
    if "state" not in payload:
        raise PlanError(400, "invalid_request", "state is required")
    return set_state(
        org,
        settings,
        payload.get("plan"),
        payload.get("state"),
        updated_by=updated_by,
    )


def register_plan(
    org: Org,
    settings: Settings,
    project: object,
    rel_path: object,
    *,
    state: object | None = None,
    updated_by: str = "cli",
    note: str | None = None,
) -> dict:
    """Pin one existing markdown doc as a plan, even if discovery would skip it."""
    if not isinstance(project, str) or not project.strip():
        raise PlanError(400, "invalid_request", "project is required")
    project = project.strip()
    config = org.projects.get(project)
    if config is None:
        raise PlanError(404, "unknown_project", f"unknown project: {project}")
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise PlanError(400, "invalid_request", "path is required")
    if state is not None and state not in STATES:
        raise PlanError(400, "invalid_state", f"state must be one of {', '.join(STATES)}")
    try:
        root = project_docs.project_root(org, Path(settings.home), project)
        resolved = project_docs.resolve_doc(root, rel_path.strip())
        rel = resolved.relative_to(root).as_posix()
    except project_docs.DocError as exc:
        raise PlanError(exc.status, "invalid_plan_path", str(exc)) from exc
    ident = plan_id(project, rel)
    with _LOCK:
        store = load_store(settings)
        existing = store["plans"].get(ident) or {}
        chosen = state or existing.get("state") or DEFAULT_STATE
        updated = {
            "project": project,
            "path": rel,
            "state": chosen,
            "registered": True,
            "updated_at": _now_iso(),
            "updated_by": updated_by,
        }
        if note is not None:
            updated["note"] = str(note)[:500]
        elif existing.get("note") is not None:
            updated["note"] = existing["note"]
        store["plans"][ident] = updated
        _write(settings, store)
    store = load_store(settings)
    record = _record(config, settings, store, set(discover_plan_docs(_root_for(config, settings))), rel)
    return {"ok": True, "plan": record, "updated_at": updated["updated_at"]}


# -- coverage and the plan-tick guard --------------------------------------


def _refs_of(row) -> dict:
    try:
        refs = db.loads(row["refs_json"], {})
    except Exception:
        return {}
    return refs if isinstance(refs, dict) else {}


def is_plan_tick_message(subject: object, refs: dict | None = None) -> bool:
    if str(subject or "").strip().lower().startswith(PLAN_TICK_SUBJECT_PREFIX):
        return True
    refs = refs or {}
    if refs.get("schedule_id") == PLAN_TICK_SCHEDULE_ID:
        return True
    return refs.get("plan_tick") is True


def _plan_refs(refs: dict) -> set[str]:
    out: set[str] = set()
    for key in ("plan", "plan_id"):
        value = refs.get(key)
        if isinstance(value, str) and value.strip():
            out.add(value.strip())
    for key in ("plans", "plan_ids", "plan_refs"):
        value = refs.get(key)
        if isinstance(value, list):
            out.update(str(item).strip() for item in value if isinstance(item, str) and item.strip())
    return out


def in_flight_plan_tick(conn, *, recipient: str | None = None, projects: set[str] | None = None):
    """The first queued/claimed/running plan-tick task, or None."""
    sql = (
        "SELECT id, state, subject, project, recipient, refs_json, created_at "
        "FROM messages WHERE state IN (?, ?, ?)"
    )
    params: list = list(COVERING_STATES)
    if recipient:
        sql += " AND recipient = ?"
        params.append(recipient)
    sql += " ORDER BY created_at ASC, id ASC"
    for row in conn.execute(sql, params).fetchall():
        refs = _refs_of(row)
        if not is_plan_tick_message(row["subject"], refs):
            continue
        project = row["project"]
        if projects is not None and project and str(project) not in projects:
            continue
        return row
    return None


def covering_tasks(conn, org: Org, settings: Settings, selected_projects: list[str], plans: list[dict]) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """Covering tasks per project and per explicit plan id.

    Queued rows count regardless of ``not_before`` or gating refs: a deferred
    or gated task is still created work that will eventually release.
    """
    placeholders = ",".join("?" for _ in COVERING_STATES)
    rows = conn.execute(
        f"SELECT id, recipient, project, state, subject, refs_json, not_before, created_at "
        f"FROM messages WHERE state IN ({placeholders}) ORDER BY created_at ASC, id ASC",
        COVERING_STATES,
    ).fetchall()
    project_tasks: dict[str, list[dict]] = defaultdict(list)
    plan_tasks: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        refs = _refs_of(row)
        if is_plan_tick_message(row["subject"], refs):
            continue
        summary = {
            "id": row["id"],
            "state": row["state"],
            "recipient": row["recipient"],
            "project": row["project"],
            "subject": row["subject"],
            "not_before": row["not_before"],
        }
        if row["project"]:
            project_tasks[str(row["project"])].append(summary)
        for ident in _plan_refs(refs):
            plan_tasks[ident].append(summary)
    known_projects = set(selected_projects)
    known_plans = {item["id"] for item in plans}
    return (
        {key: value for key, value in project_tasks.items() if key in known_projects},
        {key: value for key, value in plan_tasks.items() if key in known_plans},
    )


def select_projects(
    org: Org,
    settings: Settings,
    *,
    project: str | None = None,
    lead: str | None = None,
    now: datetime | None = None,
) -> list:
    if project:
        config = org.projects.get(project)
        if config is None:
            raise PlanError(404, "unknown_project", f"unknown project: {project}")
        return [config]
    site = _local_site(settings)
    moment = now or datetime.now(timezone.utc)
    chosen = []
    for slug in sorted(org.projects):
        config = org.projects[slug]
        if lead is not None and config.lead != lead:
            continue
        owner = routing.owner_at(org, config, now=moment)
        if owner not in (None, site):
            continue
        chosen.append(config)
    return chosen


def evaluate_guard(
    org: Org,
    settings: Settings,
    conn,
    *,
    project: str | None = None,
    lead: str | None = None,
    skip_queued: bool = False,
    now: datetime | None = None,
) -> dict:
    """Evaluate ``plan has-work``: active plans and their covering tasks."""
    selected = select_projects(org, settings, project=project, lead=lead, now=now)
    store = load_store(settings)
    plans: list[dict] = []
    for config in selected:
        plans.extend(_records_for_project(config, settings, store))
    active = [item for item in plans if item["state"] == "active"]
    project_tasks, plan_tasks = covering_tasks(
        conn, org, settings, [config.slug for config in selected], plans
    )
    uncovered: list[dict] = []
    covered_plans: list[dict] = []
    for item in active:
        tasks_by_id: dict[str, dict] = {}
        for task in project_tasks.get(item["project"], []) + plan_tasks.get(item["id"], []):
            tasks_by_id[task["id"]] = task
        if tasks_by_id:
            covered_plans.append({"id": item["id"], "tasks": list(tasks_by_id.values())})
        else:
            uncovered.append(item)
    skipped = None
    tick = None
    if skip_queued:
        row = in_flight_plan_tick(
            conn,
            recipient=lead,
            projects={config.slug for config in selected},
        )
        if row is not None:
            skipped = "in-flight-plan-tick"
            tick = {
                "id": row["id"],
                "state": row["state"],
                "subject": row["subject"],
                "project": row["project"],
            }
    work = bool(uncovered) and skipped is None
    return {
        "work": work,
        "site": _local_site(settings),
        "projects": [config.slug for config in selected],
        "active": len(active),
        "covered": len(active) - len(uncovered),
        "uncovered": [
            {
                "id": item["id"],
                "project": item["project"],
                "path": item["path"],
                "title": item["title"],
            }
            for item in uncovered
        ],
        "covered_plans": covered_plans,
        "skipped": skipped,
        "tick": tick,
    }


def record_guard_audit(conn, payload: dict, *, actor: str = "plan-guard") -> None:
    detail = {
        "work": bool(payload.get("work")),
        "site": payload.get("site"),
        "projects": payload.get("projects"),
        "active": payload.get("active"),
        "covered": payload.get("covered"),
        "uncovered": [item["id"] for item in payload.get("uncovered") or []],
        "skipped": payload.get("skipped"),
        "tick": payload.get("tick"),
    }
    db.audit(conn, actor, "plan.has_work", None, detail)
    conn.commit()


# -- plan-tick evidence recording ------------------------------------------


def record_tick(
    org: Org,
    settings: Settings,
    conn,
    *,
    tick: object,
    plan: object,
    status: object,
    created: list | tuple = (),
    note: str | None = None,
    agent: str = "cli",
) -> dict:
    """Record one plan-tick outcome: an audit row plus a metrics JSONL line."""
    if not isinstance(tick, str) or not _MESSAGE_ID_RE.match(tick.strip()):
        raise PlanError(400, "invalid_request", "tick must be a msg_ id")
    tick = tick.strip()
    if status not in RECORD_STATUSES:
        raise PlanError(
            400, "invalid_status", f"status must be one of {', '.join(RECORD_STATUSES)}"
        )
    store = load_store(settings)
    record = _find_record(org, settings, store, str(plan))
    created_ids: list[str] = []
    if isinstance(created, str):
        created = [created]
    for raw in created or ():
        if not isinstance(raw, str) or not _MESSAGE_ID_RE.match(raw.strip()):
            raise PlanError(400, "invalid_request", f"created id is not a msg_ id: {raw!r}")
        value = raw.strip()
        if value not in created_ids:
            created_ids.append(value)
    moment = _now_iso()
    detail = {
        "tick": tick,
        "plan": record["id"],
        "project": record["project"],
        "path": record["path"],
        "status": status,
        "created": created_ids,
        "agent": agent,
    }
    if note:
        detail["note"] = str(note)[:500]
    db.audit(conn, agent, "plan.tick.record", tick, detail)
    conn.commit()
    path = metrics_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"ts": moment, **detail}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
    return {
        "ok": True,
        "record": line,
        "audit": "plan.tick.record",
        "metrics_file": str(path),
    }
