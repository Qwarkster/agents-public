"""Event-driven PR triage dispatch.

pm's scheduled ``sched_pr_triage`` tick (every 20m) remains the fallback
backstop. A PR submission event (``opened``, ``reopened``, ``synchronize`` or
``ready_for_review``) enqueues one triage task to `pm` promptly
instead of waiting up to 20m for the next tick.

The event only starts the existing triage step: pm still evaluates readiness
with ``agentsctl pr status --project <slug> --json`` and merges only what policy
allows. Nothing here auto-merges or bypasses policy.

Duplicate dispatch is suppressed in three layers:

* an exact GitHub delivery id replays the stored idempotency key;
* an in-flight task for the same PR, or an in-flight broad triage task covering
  the project (the scheduled tick has no project tag), absorbs the event;
* a finished triage task for the same project/PR inside the dedupe window absorbs
  the event. A recently finished broad tick is deliberately not used: it may have
  run before this PR existed, so the next event must not wait up to 20m for the
  next backstop tick.

The handler supports a GitHub ``pull_request`` webhook payload (the
``X-GitHub-Event: pull_request`` delivery) as well as a small flat payload
(``project``, ``pr``, ``action``, ``sha``, ``repo``, ``url``, ``title``) for
local callers and tests.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from datetime import datetime, timedelta, timezone

from . import db, inbox, location, preflight, routing
from .config import Org, Settings
from .models import Envelope

PR_EVENT_SOURCE = "pr-event"
PR_EVENT_ACTIONS = ("opened", "reopened", "synchronize", "ready_for_review")
PR_EVENT_DEDUPE_SECONDS = 300
_DEDUPE_ENV = "AGENTSCTL_PR_EVENT_DEDUPE_SECONDS"
_ENABLED_ENV = "AGENTSCTL_PR_EVENTS"

ENDPOINTS = ("/api/pr/events", "/api/pr-events", "/api/github/events")
EVENT_HEADER = "X-GitHub-Event"
DELIVERY_HEADER = "X-GitHub-Delivery"
SIGNATURE_HEADER = "X-Hub-Signature-256"
WEBHOOK_SECRET_ENVS = ("GITHUB_WEBHOOK_SECRET", "AGENTS_PR_EVENT_SECRET")


def normalize_action(value: object) -> str:
    """Canonical event action (``ready-for-review`` -> ``ready_for_review``)."""
    text = str(value or "").strip().lower().replace("-", "_")
    if text in ("ready_for_review", "readyforreview", "ready"):
        return "ready_for_review"
    if text == "synchronized":
        return "synchronize"
    return text


def is_enabled(org: Org) -> bool:
    """Whether event-driven PR dispatch is on (absent config means on)."""
    config = getattr(org, "pr_events", None)
    if isinstance(config, dict) and "enabled" in config:
        return bool(config["enabled"])
    raw = (os.environ.get(_ENABLED_ENV) or "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes", "on")
    return True


def dedupe_seconds(org: Org, override: int | None = None) -> int:
    """Seconds a finished triage task for the same PR absorbs a new event."""
    if override is not None:
        return max(0, int(override))
    raw = (os.environ.get(_DEDUPE_ENV) or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    config = getattr(org, "pr_events", None)
    if isinstance(config, dict):
        value = config.get("dedupe_seconds")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return PR_EVENT_DEDUPE_SECONDS


def _moment(value: datetime | str | None) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            return db.parse_iso(value.strip())
        except ValueError:
            pass
    return db.utcnow()


def webhook_secret(settings: Settings) -> str | None:
    for name in WEBHOOK_SECRET_ENVS:
        value = settings.get(name)
        if value:
            return str(value)
    return None


def verify_signature(settings: Settings, raw: bytes, signature: str | None) -> bool:
    """Constant-time check of GitHub's ``X-Hub-Signature-256`` header."""
    secret = webhook_secret(settings)
    if not secret or not signature:
        return False
    presented = str(signature).strip()
    if not presented.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw or b"", hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, presented)


def _extract(
    payload: dict,
    *,
    event: str | None = None,
    delivery_id: str | None = None,
    project: str | None = None,
    number: object = None,
    action: object = None,
    sha: str | None = None,
    repo: str | None = None,
    url: str | None = None,
    title: str | None = None,
) -> dict:
    """Normalize a GitHub webhook or flat payload into one event record."""
    github_event = str(event or payload.get("event") or "").strip().lower()
    pr_obj = payload.get("pull_request")
    if isinstance(pr_obj, dict):
        repo_obj = payload.get("repository")
        repo_obj = repo_obj if isinstance(repo_obj, dict) else {}
        if not repo:
            repo = str(repo_obj.get("full_name") or "").strip() or None
        if not repo:
            base = pr_obj.get("base") if isinstance(pr_obj.get("base"), dict) else {}
            base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
            repo = str(base_repo.get("full_name") or "").strip() or None
        if action is None:
            action = payload.get("action")
        if number is None:
            number = pr_obj.get("number") or payload.get("number")
        if sha is None:
            head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
            sha = head.get("sha")
        if url is None:
            url = pr_obj.get("html_url") or payload.get("html_url")
        if title is None:
            title = pr_obj.get("title")
        draft = pr_obj.get("draft")
    else:
        # Flat payload: explicit keyword overrides first, then the payload.
        if project is None:
            project = payload.get("project")
        if number is None:
            number = payload.get("pr")
            if number is None:
                number = payload.get("number")
            if isinstance(number, dict):
                number = number.get("number")
        if action is None:
            action = payload.get("action")
        if sha is None:
            sha = payload.get("sha") or payload.get("head_sha")
        if repo is None:
            repo_value = payload.get("repo") or payload.get("repository")
            if isinstance(repo_value, dict):
                repo_value = repo_value.get("full_name")
            repo = str(repo_value).strip() if repo_value else None
        if url is None:
            url = payload.get("url") or payload.get("html_url")
        if title is None:
            title = payload.get("title")
        draft = payload.get("draft")
    if delivery_id is None:
        delivery_id = payload.get("delivery_id") or payload.get("delivery")
    return {
        "event": github_event or "pull_request",
        "action": normalize_action(action),
        "raw_action": action,
        "project": str(project).strip() if project else None,
        "repo": str(repo).strip() if repo else None,
        "number": number,
        "sha": str(sha).strip() if sha else "",
        "url": str(url).strip() if url else "",
        "title": str(title or "").strip(),
        "draft": draft if isinstance(draft, bool) else None,
        "delivery_id": str(delivery_id).strip() if delivery_id else "",
    }


def _pr_number(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def _repo_key(repo: str | None) -> str:
    return str(repo or "").strip().lower()


def _project_for_repo(org: Org, repo: str | None) -> tuple[object | None, str | None]:
    if not repo:
        return None, "project-unknown"
    key = _repo_key(repo)
    matches = [
        project
        for project in (getattr(org, "projects", {}) or {}).values()
        if project.repo and _repo_key(project.repo) == key
    ]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, "project-unknown"
    return None, "project-ambiguous"


def _ref_pr(refs: dict) -> int | None:
    for key in ("pr", "pr_number", "pull_request", "pull"):
        value = refs.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    return None


def _ref_names(project: str, repo: str | None, pr: int) -> set[str]:
    names = {f"{project.lower()}#{pr}"}
    if repo:
        key = repo.lower()
        names.add(f"{key}#{pr}")
        names.add(f"{key.rsplit('/', 1)[-1]}#{pr}")
    return names


def _row_project_matches(row, project: str, repo: str | None, refs: dict) -> bool:
    row_project = row["project"]
    if row_project and str(row_project) != project:
        return False
    if not row_project:
        row_repo = str(refs.get("repo") or refs.get("repository") or "").strip().lower()
        if row_repo and repo and row_repo != repo.lower():
            return False
    return True


def _row_names_pr(row, project: str, pr: int, repo: str | None, refs: dict) -> bool:
    if not _row_project_matches(row, project, repo, refs):
        return False
    if _ref_pr(refs) is not None:
        return _ref_pr(refs) == pr
    work = inbox.work_target(row["subject"], row["body"])
    if work is not None and work.get("kind") == "pr":
        return str(work.get("ref") or "") in _ref_names(project, repo, pr)
    text = f"{row['subject'] or ''}\n{row['body'] or ''}"
    pattern = re.compile(
        rf"(?:github\.com/[^\s]+/pull/{pr}(?!\d)|(?<![\w])#{pr}(?!\d))",
        re.IGNORECASE,
    )
    if pattern.search(text):
        return True
    return False


def _covers_project_triage(row, project: str, repo: str | None, pr: int, refs: dict) -> bool:
    """In-flight broad triage for this project covers a PR without naming it."""
    subject = str(row["subject"] or "").strip().lower()
    if not any(subject.startswith(prefix) for prefix in inbox._TRIAGE_PREFIXES):
        return False
    if not _row_project_matches(row, project, repo, refs):
        return False
    work = inbox.work_target(row["subject"], row["body"])
    if work is not None and work.get("kind") == "pr":
        # A PR-specific triage task for some other PR does not cover ours.
        return str(work.get("ref") or "") in _ref_names(project, repo, pr)
    return True


def in_flight_triage(conn, recipient: str, projects: set[str] | None = None):
    """Return an in-flight triage task row for ``recipient``, or None.

    A scheduled ``PR triage tick`` and a PR-event ``PR triage: ...`` task both
    count, so the schedule guard skips while the lead already has triage work
    queued, claimed or running. When ``projects`` is given, a task tagged with
    a project outside that set does not count; an untagged broad tick does.
    """
    rows = conn.execute(
        """
        SELECT id, state, subject, project, created_at
        FROM messages
        WHERE recipient = ? AND state IN (?, ?, ?)
        ORDER BY created_at ASC, id ASC
        """,
        (recipient, *preflight.IN_FLIGHT_STATES),
    ).fetchall()
    for row in rows:
        subject = str(row["subject"] or "").strip().lower()
        if not any(subject.startswith(prefix) for prefix in inbox._TRIAGE_PREFIXES):
            continue
        project = row["project"]
        if projects is not None and project and str(project) not in projects:
            continue
        return row
    return None


def find_duplicate(
    conn,
    *,
    recipient: str,
    project: str,
    repo: str | None,
    pr: int,
    window_seconds: int,
    now: str,
):
    """Return ``(row, reason)`` for an in-flight or recent triage task, else None.

    In-flight: the same PR, or a broad triage task covering the project (the
    scheduled tick is untagged). Recent: only a finished task that names this
    PR, so a just-finished broad tick cannot swallow a newly opened PR and make
    it wait up to 20m for the next backstop tick.
    """
    in_flight = conn.execute(
        """
        SELECT id, project, subject, body, state, refs_json, sender,
               created_at, updated_at, completed_at
        FROM messages
        WHERE recipient = ? AND state IN (?, ?, ?)
        ORDER BY created_at ASC, id ASC
        """,
        (recipient, *preflight.IN_FLIGHT_STATES),
    ).fetchall()
    for row in in_flight:
        refs = db.loads(row["refs_json"], {})
        refs = refs if isinstance(refs, dict) else {}
        if _row_names_pr(row, project, pr, repo, refs):
            return row, "in-flight"
        if _covers_project_triage(row, project, repo, pr, refs):
            return row, "in-flight-triage"
    if window_seconds <= 0:
        return None
    cutoff = db.iso(db.parse_iso(now) - timedelta(seconds=window_seconds))
    placeholders = ",".join("?" * len(inbox.TERMINAL_STATES))
    recent = conn.execute(
        f"""
        SELECT id, project, subject, body, state, refs_json, sender,
               created_at, updated_at, completed_at
        FROM messages
        WHERE recipient = ?
          AND state IN ({placeholders})
          AND state != 'cancelled'
          AND COALESCE(NULLIF(completed_at, ''), NULLIF(updated_at, ''), created_at) >= ?
        ORDER BY created_at DESC, id DESC
        """,
        (recipient, *inbox.TERMINAL_STATES, cutoff),
    ).fetchall()
    for row in recent:
        refs = db.loads(row["refs_json"], {})
        refs = refs if isinstance(refs, dict) else {}
        if _row_names_pr(row, project, pr, repo, refs):
            return row, "recent"
    return None


def _body(project: str, repo: str | None, number: int, action: str, sha: str, title: str, url: str) -> str:
    lines = [
        f"PR submission event: {repo or project}#{number} {action}.",
    ]
    if title:
        lines.append(f"Title: {title}")
    if url:
        lines.append(f"URL: {url}")
    if sha:
        lines.append(f"Head: {sha}")
    lines.extend(
        [
            "",
            f"Immediate triage step for project {project}. Run:",
            f"./agentsctl pr status --project {project} --json",
            "Merge only what the unchanged merge policy allows (never auto-merge), "
            "delegate fixes to the responsible contributor via next_actions, and "
            "report merged/delegated/blocked. The 20m PR triage tick remains the "
            "fallback backstop.",
        ]
    )
    return "\n".join(lines)


def _result(**fields) -> dict:
    out = {
        "event": "pull_request",
        "status": "ignored",
        "dispatched": False,
        "task_id": None,
        "duplicate_of": None,
        "reason": None,
        "project": None,
        "repo": None,
        "pr": None,
        "action": None,
        "sha": None,
        "url": None,
        "recipient": None,
    }
    out.update(fields)
    return out


def _audit(conn, action: str, target: str | None, detail: dict) -> None:
    db.audit(conn, PR_EVENT_SOURCE, action, target, detail)


def handle_event(
    conn,
    settings: Settings,
    org: Org,
    payload: dict | None = None,
    *,
    mailbox=None,
    event: str | None = None,
    delivery_id: str | None = None,
    project: str | None = None,
    number: object = None,
    action: object = None,
    sha: str | None = None,
    repo: str | None = None,
    url: str | None = None,
    title: str | None = None,
    now: datetime | str | None = None,
    dedupe_override: int | None = None,
) -> dict:
    """Handle one PR submission event: enqueue at most one pm triage task."""
    payload = payload if isinstance(payload, dict) else {}
    extracted = _extract(
        payload,
        event=event,
        delivery_id=delivery_id,
        project=project,
        number=number,
        action=action,
        sha=sha,
        repo=repo,
        url=url,
        title=title,
    )
    pr = _pr_number(extracted["number"])
    project_slug = extracted["project"]
    repo_name = extracted["repo"]
    event_action = extracted["action"]
    base = _result(
        event=extracted["event"],
        project=project_slug,
        repo=repo_name,
        pr=pr,
        action=event_action,
        sha=extracted["sha"] or None,
        url=extracted["url"] or None,
    )

    if extracted["event"] not in ("pull_request", "pull_request_target"):
        result = {
            **base,
            "reason": "event-not-pull_request",
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result

    if event_action not in PR_EVENT_ACTIONS:
        result = {
            **base,
            "reason": "action-not-submission",
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result

    if not is_enabled(org):
        result = {
            **base,
            "status": "disabled",
            "reason": "disabled",
            "backstop": "sched_pr_triage",
        }
        _audit(conn, "pr.event.disabled", None, result)
        return result

    if pr is None:
        result = {
            **base,
            "reason": "pr-missing",
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result

    resolved = None
    if project_slug:
        resolved = (getattr(org, "projects", {}) or {}).get(project_slug)
        if resolved is None:
            result = {
                **base,
                "reason": "project-unknown",
            }
            _audit(conn, "pr.event.ignored", None, result)
            return result
    else:
        resolved, reason = _project_for_repo(org, repo_name)
        if resolved is None:
            result = {
                **base,
                "reason": reason or "project-unknown",
            }
            _audit(conn, "pr.event.ignored", None, result)
            return result
        project_slug = resolved.slug

    if not repo_name:
        repo_name = resolved.repo or project_slug
    base = {**base, "project": project_slug, "repo": repo_name}

    if not resolved.pr_triage:
        result = {
            **base,
            "reason": "not-triaged",
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result

    lead = getattr(resolved, "lead", None)
    if lead and lead != "pm":
        result = {
            **base,
            "lead": lead,
            "reason": "lead-not-pm",
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result

    moment = _moment(now)
    owner = routing.owner_at(org, resolved, now=moment)
    if routing.is_agents_project(resolved):
        owner = routing.AGENTS_OWNER
    try:
        site = location.load(settings).name
    except Exception:
        site = location.DEFAULT_LOCATION
    if owner and owner != site:
        result = {
            **base,
            "reason": "other-site",
            "owner": owner,
            "site": site,
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result

    recipient = "pm"
    agent_cfg = (getattr(org, "agents", {}) or {}).get(recipient)
    if agent_cfg is None or not getattr(agent_cfg, "enabled", True):
        result = {
            **base,
            "recipient": recipient,
            "reason": "lead-unavailable",
        }
        _audit(conn, "pr.event.ignored", None, result)
        return result
    base = {**base, "recipient": recipient}

    now_text = db.iso(moment)
    delivery = extracted["delivery_id"]
    if delivery:
        replay_key = f"{PR_EVENT_SOURCE}:{delivery}"
        existing = conn.execute(
            "SELECT id, state FROM messages WHERE idempotency_key = ?",
            (replay_key,),
        ).fetchone()
        if existing is not None:
            result = {
                **base,
                "status": "deduped",
                "task_id": existing["id"],
                "duplicate_of": existing["id"],
                "reason": "delivery-replay",
                "idempotent_replay": True,
            }
            _audit(conn, "pr.event.deduped", existing["id"], result)
            return result

    duplicate = find_duplicate(
        conn,
        recipient=recipient,
        project=project_slug,
        repo=repo_name,
        pr=pr,
        window_seconds=dedupe_seconds(org, dedupe_override),
        now=now_text,
    )
    if duplicate is not None:
        row, reason = duplicate
        result = {
            **base,
            "status": "deduped",
            "duplicate_of": row["id"],
            "reason": reason,
        }
        _audit(conn, "pr.event.deduped", row["id"], result)
        return result

    refs = {
        "pr": pr,
        "pr_number": pr,
        "head_sha": extracted["sha"],
        "sha": extracted["sha"],
        "url": extracted["url"],
        "title": extracted["title"],
        "repo": repo_name,
        "action": "review",
        "event_action": event_action,
        "source": "pr_event",
        "pr_event": {
            "event": extracted["event"],
            "action": event_action,
            "repo": repo_name,
            "number": pr,
            "head_sha": extracted["sha"],
            "url": extracted["url"],
            "delivery_id": delivery,
        },
    }
    envelope = Envelope.from_dict(
        {
            "to": recipient,
            "from": PR_EVENT_SOURCE,
            "type": "task",
            "subject": f"PR triage: {project_slug}#{pr} {event_action.replace('_', '-')}",
            "body": _body(
                project_slug,
                repo_name,
                pr,
                event_action.replace("_", "-"),
                extracted["sha"],
                extracted["title"],
                extracted["url"],
            ),
            "project": project_slug,
            "priority": "normal",
            "idempotency_key": f"{PR_EVENT_SOURCE}:{delivery}" if delivery else None,
            "refs": refs,
            "max_attempts": settings.max_attempts,
        }
    )
    envelope.created_at = now_text
    agents = list((getattr(org, "agents", {}) or {}).keys())
    task_id = inbox.enqueue(conn, envelope, mailbox, agents, org=org)
    result = {
        **base,
        "status": "queued",
        "dispatched": True,
        "task_id": task_id,
    }
    _audit(conn, "pr.event.queued", task_id, result)
    return result
