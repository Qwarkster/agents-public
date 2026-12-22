"""Authenticated ingress for external service callers (contract v0, WS1).

An external service submits one envelope per task. Identity is a per-caller
shared secret bound to a registry entry in ``system/config/org.json``
(``external_callers``), *not* the transport token: ``AGENTS_WEB_TOKEN`` still
gates the HTTP listener, but it never decides who the caller is.

Everything is validated before a row is written, so a rejected request
leaves zero rows behind. Replays are deduplicated on
``(caller, caller_task_id)`` through the existing
``messages.idempotency_key`` unique column, which keeps WS1 free of schema
changes (schema belongs to WS2).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from typing import Any

from . import attribution, db, inbox, location, routing
from .external import ALLOWED_CALLBACK_FIELDS, ALLOWED_REFS_FIELDS, ALLOWED_WAIT_FIELDS, WAIT_MODES
from .models import Envelope, PRIORITIES, MESSAGE_TYPES

# Fields the caller may never supply: they select scope, state or identity on
# the server. Rejected (400), never ignored — that is what stops smuggling.
PRIVILEGED_FIELDS = frozenset(
    {
        "branch",
        "worktree",
        "scope",
        "tools",
        "state",
        "attempts",
        "max_attempts_internal",
        "from",
        "sender",
        "runner",
        "lane",
        "session_id",
        "parent_id",
        "notify_email",
        "id",
        "created_at",
        "owner",
    }
)

# Envelope keys understood by this ingress. Unknown keys are a 400.
ALLOWED_FIELDS = frozenset(
    {
        "envelope_version",
        "caller",
        "caller_task_id",
        "agent",
        "to",
        "task_class",
        "type",
        "project",
        "priority",
        "subject",
        "body",
        "refs",
        "deadline_seconds",
        "expects_reply",
        "thread_id",
        "reply_to",
    }
)

# WS4: fields of the echoed scope block. The caller never supplies them; a
# submission that carries any of them inside ``refs`` is rejected, not ignored.
SCOPE_REF_FIELDS = frozenset(
    {
        "scope",
        "workdir",
        "branch",
        "worktree",
        "tools",
        "repos",
        "memory_scope",
        "max_runtime_s",
        "max_credits",
    }
)

SCOPE_VERSION = "0"

TASK_CLASSES = ("task", "question", "report", "review_request", "escalation")
_CALLER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CALLER_TASK_ID_RE = re.compile(r"^[^\s]{1,128}$")
_MODES = ("pull", "webhook")


class CallerError(Exception):
    """A structured ingress rejection. ``status`` is the HTTP status."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


@dataclass
class Caller:
    id: str
    agents: list[str] = field(default_factory=list)
    projects: list[str] = field(default_factory=list)
    max_priority: str = "normal"
    mode: str = "pull"
    secret_env: str = ""
    callback_secret_env: str = ""
    max_deadline_seconds: int = 86400
    enabled: bool = True


def _priority_rank(name: str) -> int:
    return PRIORITIES[str(name).lower()]


def validate_registry(raw: Any, agents, path: str = "org.json") -> dict[str, dict]:
    """Validate the ``external_callers`` block. Raises ValueError (fail closed)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: 'external_callers' must be an object")
    known = set(agents or {})
    out: dict[str, dict] = {}
    for caller_id, item in raw.items():
        where = f"external_callers.{caller_id}"
        if not isinstance(caller_id, str) or not _CALLER_ID_RE.match(caller_id):
            raise ValueError(f"{path}: caller id {caller_id!r} must be a lowercase slug")
        if caller_id in ("main", "human", "web"):
            raise ValueError(f"{path}: caller id {caller_id!r} is reserved")
        if not isinstance(item, dict):
            raise ValueError(f"{path}: {where} must be an object")
        allowed = item.get("agents")
        if not isinstance(allowed, list) or not allowed:
            raise ValueError(f"{path}: {where}.agents must be a non-empty list")
        for name in allowed:
            if name not in known:
                raise ValueError(f"{path}: {where}.agents entry {name!r} is not a configured agent")
            if name == "main":
                raise ValueError(f"{path}: {where} must not allow 'main'")
        projects = item.get("projects")
        if projects is not None and not isinstance(projects, list):
            raise ValueError(f"{path}: {where}.projects must be a list")
        max_priority = str(item.get("max_priority") or "normal").lower()
        if max_priority not in PRIORITIES:
            raise ValueError(f"{path}: {where}.max_priority must be one of {', '.join(PRIORITIES)}")
        mode = str(item.get("mode") or "pull").lower()
        if mode not in _MODES:
            raise ValueError(f"{path}: {where}.mode must be 'pull' or 'webhook'")
        secret_env = item.get("secret_env")
        if not isinstance(secret_env, str) or not secret_env.strip():
            raise ValueError(f"{path}: {where}.secret_env must name an environment variable")
        callback_secret_env = item.get("callback_secret_env")
        if callback_secret_env is not None and not isinstance(callback_secret_env, str):
            raise ValueError(f"{path}: {where}.callback_secret_env must be a string")
        max_deadline = item.get("max_deadline_seconds", 86400)
        if isinstance(max_deadline, bool) or not isinstance(max_deadline, int) or max_deadline < 60:
            raise ValueError(f"{path}: {where}.max_deadline_seconds must be an integer >= 60")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{path}: {where}.enabled must be a boolean")
        if mode == "webhook" and not callback_secret_env:
            raise ValueError(f"{path}: {where} mode 'webhook' needs callback_secret_env")
        out[caller_id] = {
            "agents": list(allowed),
            "projects": list(projects or []),
            "max_priority": max_priority,
            "mode": mode,
            "secret_env": secret_env.strip(),
            "callback_secret_env": (callback_secret_env or "").strip(),
            "max_deadline_seconds": max_deadline,
            "enabled": enabled,
        }
    return out


def caller_from_registry(org, caller_id: str) -> Caller:
    """Look up an enabled caller, or raise 401/403 (fail closed)."""
    registry = getattr(org, "external_callers", {}) or {}
    if not isinstance(caller_id, str) or not _CALLER_ID_RE.match(caller_id or ""):
        raise CallerError(401, "unauthenticated", "unknown caller")
    item = registry.get(caller_id)
    if item is None:
        raise CallerError(401, "unauthenticated", "unknown caller")
    if not item.get("enabled", True):
        raise CallerError(403, "caller_disabled", "caller is disabled")
    return Caller(
        id=caller_id,
        agents=list(item.get("agents") or []),
        projects=list(item.get("projects") or []),
        max_priority=item.get("max_priority") or "normal",
        mode=item.get("mode") or "pull",
        secret_env=item.get("secret_env") or "",
        callback_secret_env=item.get("callback_secret_env") or "",
        max_deadline_seconds=int(item.get("max_deadline_seconds") or 86400),
        enabled=bool(item.get("enabled", True)),
    )


def authenticate(settings, caller: Caller, presented: str | None) -> None:
    """Constant-time check of the presented caller secret. Fails closed."""
    expected = settings.get(caller.secret_env) if caller.secret_env else None
    if not expected:
        # Misconfigured caller: no secret configured means nobody may use it.
        raise CallerError(401, "unauthenticated", "caller secret is not configured")
    if not presented:
        raise CallerError(401, "unauthenticated", "caller secret is required")
    if not hmac.compare_digest(str(presented), str(expected)):
        raise CallerError(401, "unauthenticated", "caller secret is invalid")


def _rel(path, settings) -> str | None:
    """Render a path inside the org home as a relative string, else absolute."""
    try:
        return str(path.resolve().relative_to(settings.home.resolve()))
    except (AttributeError, ValueError):
        return str(path)


def build_scope(settings, org, caller: Caller, agent_name: str, project_slug: str | None) -> dict:
    """Build the server-declared scope block echoed on acceptance (WS4).

    Every value comes from the project registry and the target agent's profile;
    nothing here is derived from the caller's envelope. The block is a
    *declaration* of the grants a normal run of that agent already has. It is
    not per-caller isolation: ``workspace.extra_dirs`` is host-global and
    memory scope is advisory (storage separation, not access control).
    """
    agent = (getattr(org, "agents", {}) or {}).get(agent_name)
    project = (getattr(org, "projects", {}) or {}).get(project_slug) if project_slug else None

    repos = [project.repo] if project is not None and project.repo else []
    workdir = None
    if project is not None:
        resolved = project.workdir(settings.home)
        workdir = _rel(resolved, settings) if resolved is not None else None
    elif agent is not None:
        workdir = _rel(agent.profile_dir(settings.home), settings)

    allow = list(getattr(agent, "allow", []) or [])
    deny = list(getattr(agent, "deny", []) or [])
    if project is not None:
        deny.extend(project.deny or [])
        if project.allow is not None:
            allow = list(project.allow) if "all" in allow else [n for n in allow if n in project.allow]
    if agent is not None and agent.sandbox is not None:
        sandbox = agent.sandbox
    elif project is not None and project.sandbox is not None:
        sandbox = project.sandbox
    else:
        sandbox = None

    tier = getattr(agent, "tier", None)
    return {
        "version": SCOPE_VERSION,
        "caller": caller.id,
        "agent": agent_name,
        "project": project_slug,
        "repos": repos,
        "workdir": workdir,
        "tools": {
            "allow": allow,
            "deny": deny,
            "available": list(getattr(agent, "available_tools", []) or []),
            "excluded": list(getattr(agent, "excluded_tools", []) or []),
            "sandbox": sandbox,
        },
        "memory_scope": {
            "agent": agent_name,
            "write": f"agents/{agent_name}/memory",
            "shared": "shared/memory",
            "enabled": bool(getattr(agent, "enable_memory", False)),
            "enforcement": "advisory",
        },
        "branch": {
            "prefix": (project.branch_prefix if project is not None else None)
            or f"agent/{agent_name}/",
            "base": (project.worktree_base if project is not None else None) or "HEAD",
            "worktree_template": project.worktrees if project is not None else None,
            "worktree": "run-owned",
            "caller_may_choose": False,
        },
        "max_runtime_s": getattr(agent, "timeout", None),
        "max_credits": getattr(agent, "max_credits", None),
        "tier": tier,
        "enforcement": {
            "source": "server",
            "declared_not_isolated": ["workdir", "repos", "tools", "memory_scope"],
            "notes": [
                "workspace.extra_dirs grants are host-global, not per caller",
                "memory scope separates storage; it is not an access control",
                "no per-caller quota in v0; limits are per run",
            ],
        },
    }


def _check_refs_scope(refs: dict) -> None:
    """Reject caller attempts to smuggle scope through ``refs`` (WS4)."""
    smuggled = sorted(set(refs) & SCOPE_REF_FIELDS)
    if smuggled:
        raise CallerError(
            400,
            "scope_not_callable",
            f"scope field(s) are server-declared, not callable: {', '.join(smuggled)}",
        )


def _check_refs_fields(refs: dict) -> None:
    """Reject caller refs outside the WS2 contract allowlist.

    Internal code trusts control keys inside ``refs`` (``tier``/``runner`` in
    the runner, ``outside_window`` in ``inbox.claim``, ``reason``/``failure``/
    ``question`` in the terminal payload, ``deadline_at`` in the expiry sweep,
    ``test_child``/``test_result`` in the test lane). The ingress copies refs
    into the stored row, so it must apply the same allowlist as
    ``external.validate_envelope``; otherwise the WS2 checks are bypassable
    through the live caller path.
    """
    unknown = sorted(set(refs) - ALLOWED_REFS_FIELDS)
    if unknown:
        raise CallerError(
            400,
            "envelope_invalid",
            f"'refs' field(s) are not callable: {', '.join(unknown)}",
        )

    callback = refs.get("callback")
    if isinstance(callback, dict):
        unknown = sorted(set(callback) - ALLOWED_CALLBACK_FIELDS)
        if unknown:
            raise CallerError(
                400,
                "envelope_invalid",
                f"'refs.callback' field(s) are not callable: {', '.join(unknown)}",
            )

    wait = refs.get("wait")
    if isinstance(wait, dict):
        unknown = sorted(set(wait) - ALLOWED_WAIT_FIELDS)
        if unknown:
            raise CallerError(
                400,
                "envelope_invalid",
                f"'refs.wait' field(s) are not callable: {', '.join(unknown)}",
            )


def _content_hash(payload: dict, agent: str, msg_type: str) -> str:
    canonical = {
        "agent": agent,
        "type": msg_type,
        "project": payload.get("project") or None,
        "priority": str(payload.get("priority") or "normal").lower(),
        "subject": str(payload.get("subject") or ""),
        "body": str(payload.get("body") or ""),
        # callback/wait hints are part of identity: a retry with a different
        # callback URL is a different request, not a replay.
        "refs": payload.get("refs") or {},
        "deadline_seconds": payload.get("deadline_seconds"),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _idempotency_key(caller_id: str, caller_task_id: str) -> str:
    return f"external:{caller_id}:{caller_task_id}"


def _check_fields(payload: dict) -> None:
    privileged = sorted(set(payload) & PRIVILEGED_FIELDS)
    if privileged:
        raise CallerError(
            400,
            "envelope_invalid",
            f"privileged field(s) not callable: {', '.join(privileged)}",
        )
    unknown = sorted(set(payload) - ALLOWED_FIELDS)
    if unknown:
        raise CallerError(400, "envelope_invalid", f"unknown field(s): {', '.join(unknown)}")


def _require_str(payload: dict, key: str, *, max_len: int | None = None) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CallerError(400, "envelope_invalid", f"'{key}' is required")
    value = value.strip()
    if max_len is not None and len(value) > max_len:
        raise CallerError(400, "envelope_invalid", f"'{key}' must be <= {max_len} characters")
    return value


def _build_envelope(
    settings, org, caller: Caller, payload: dict, content_hash: str, remote: str | None
) -> Envelope:
    _check_fields(payload)

    # The WS1 route contract makes both of these optional for callers (the
    # WS2 ``accept_task`` path is the strict one); only version "0" is valid.
    version = payload.get("envelope_version", "0")
    if not isinstance(version, str) or version != "0":
        raise CallerError(400, "envelope_invalid", f"unsupported envelope_version {version!r}")

    caller_task_id = payload.get("caller_task_id")
    if not isinstance(caller_task_id, str) or not _CALLER_TASK_ID_RE.match(caller_task_id):
        raise CallerError(400, "envelope_invalid", "'caller_task_id' must be 1-128 visible characters")

    agent = str(payload.get("agent") or payload.get("to") or "").strip()
    if not agent:
        raise CallerError(400, "envelope_invalid", "'agent' is required")
    if agent == "main" or agent not in caller.agents:
        raise CallerError(403, "agent_not_allowed", f"agent {agent!r} is not allowed for this caller")
    agent_cfg = (getattr(org, "agents", {}) or {}).get(agent)
    if agent_cfg is None or not getattr(agent_cfg, "enabled", True):
        raise CallerError(403, "agent_disabled", f"agent {agent!r} is disabled")

    task_class = str(payload.get("task_class") or payload.get("type") or "task").strip().lower()
    if task_class not in TASK_CLASSES:
        raise CallerError(400, "envelope_invalid", f"'task_class' must be one of {', '.join(TASK_CLASSES)}")

    project = str(payload.get("project") or "").strip() or None
    if project is not None:
        if project not in getattr(org, "projects", {}):
            raise CallerError(422, "project_unknown", f"project {project!r} is not registered")
        if caller.projects and project not in caller.projects:
            raise CallerError(403, "project_not_allowed", f"project {project!r} is not allowed for this caller")
        project_cfg = org.projects[project]
        if str(getattr(project_cfg, "scope", "deliverable")).lower() != "deliverable":
            raise CallerError(
                403,
                "project_not_deliverable",
                f"project {project!r} is maintenance-only at this site; external work is not accepted",
            )

    priority = str(payload.get("priority") or "normal").lower()
    if priority not in PRIORITIES:
        raise CallerError(400, "envelope_invalid", f"'priority' must be one of {', '.join(PRIORITIES)}")
    if _priority_rank(priority) > _priority_rank(caller.max_priority):
        priority = caller.max_priority

    subject = _require_str(payload, "subject", max_len=200)
    body = payload.get("body")
    if not isinstance(body, str) or not body.strip():
        raise CallerError(400, "envelope_invalid", "'body' is required")

    deadline_seconds = payload.get("deadline_seconds")
    if deadline_seconds is not None:
        if isinstance(deadline_seconds, bool) or not isinstance(deadline_seconds, int):
            raise CallerError(400, "envelope_invalid", "'deadline_seconds' must be an integer")
        if not 60 <= deadline_seconds <= caller.max_deadline_seconds:
            raise CallerError(
                400,
                "envelope_invalid",
                f"'deadline_seconds' must be 60..{caller.max_deadline_seconds}",
            )

    refs_in = payload.get("refs") or {}
    if not isinstance(refs_in, dict):
        raise CallerError(400, "envelope_invalid", "'refs' must be an object")
    _check_refs_scope(refs_in)
    _check_refs_fields(refs_in)
    try:
        refs_bytes = len(json.dumps(refs_in, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        raise CallerError(400, "envelope_invalid", "'refs' must be JSON-serialisable")
    if refs_bytes > 4096:
        raise CallerError(400, "envelope_invalid", "'refs' must be <= 4 KB")

    callback = refs_in.get("callback")
    if callback is not None:
        if not isinstance(callback, dict):
            raise CallerError(400, "envelope_invalid", "refs.callback must be an object")
        cb_mode = str(callback.get("mode") or caller.mode).lower()
        if cb_mode not in ("webhook", "pull", "none"):
            raise CallerError(400, "envelope_invalid", "refs.callback.mode must be webhook, pull or none")
        if cb_mode == "webhook":
            if caller.mode != "webhook" or not caller.callback_secret_env:
                raise CallerError(403, "webhook_not_allowed", "this caller is pull-only")
            url = callback.get("url")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise CallerError(400, "envelope_invalid", "refs.callback.url must be an http(s) URL")
            if callback.get("secret"):
                raise CallerError(400, "envelope_invalid", "callback secrets are never sent in the body")

    wait = refs_in.get("wait")
    if wait is not None:
        if not isinstance(wait, dict):
            raise CallerError(400, "envelope_invalid", "refs.wait must be an object")
        wait_mode = wait.get("mode")
        if wait_mode is not None and wait_mode not in WAIT_MODES:
            raise CallerError(
                400, "envelope_invalid", f"refs.wait.mode must be one of {', '.join(WAIT_MODES)}"
            )
        timeout = wait.get("timeout_seconds")
        if timeout is not None and not (
            isinstance(timeout, int) and not isinstance(timeout, bool) and 1 <= timeout <= 20
        ):
            raise CallerError(400, "envelope_invalid", "refs.wait.timeout_seconds must be an integer 1..20")

    inferred_project = False
    # An empty form field is not an untagged task: resolve the project from
    # the same deterministic signals a backfill uses. The caller's own project
    # allow-list and the deliverable-only rule still apply, so an inference can
    # never widen a caller's scope; ambiguous evidence leaves it unset.
    if project is None:
        found = attribution.Resolver(org, settings.home).resolve(
            subject=subject, body=body, refs=refs_in
        )
        if found.project is not None and found.project in getattr(org, "projects", {}):
            candidate = org.projects[found.project]
            allowed = not caller.projects or found.project in caller.projects
            deliverable = str(getattr(candidate, "scope", "deliverable")).lower() == "deliverable"
            if allowed and deliverable:
                project = found.project
                inferred_project = True

    refs = dict(refs_in)
    if inferred_project:
        refs[attribution.SOURCE_KEY] = attribution.SOURCE_INFERRED
    refs["caller"] = {
        "id": caller.id,
        "caller_task_id": caller_task_id,
        "mode": caller.mode,
        "remote": remote or "",
        "content_hash": content_hash,
    }
    scope = build_scope(settings, org, caller, agent, project)
    refs["scope"] = scope
    refs["envelope_version"] = "0"
    if deadline_seconds is not None:
        refs["deadline_seconds"] = deadline_seconds

    route = routing.classify(
        org,
        project_slug=project,
        subject=subject,
        body=body,
        site=location.load(settings).name,
    )
    if route.redirect:
        raise CallerError(
            409,
            "redirected",
            f"{route.project or project} work is owned by {route.owner} ({route.reason})",
        )

    envelope = Envelope.from_dict(
        {
            "to": agent,
            "from": f"external:{caller.id}",
            "type": task_class,
            "subject": subject,
            "body": body,
            "project": project,
            "priority": priority,
            "reply_to": payload.get("reply_to") or None,
            "root_id": payload.get("thread_id") or None,
            "idempotency_key": _idempotency_key(caller.id, caller_task_id),
            "max_attempts": settings.max_attempts,
            "expects_reply": bool(payload.get("expects_reply", False)),
            "refs": refs,
        }
    )
    return envelope, scope


def submit(
    conn,
    settings,
    org,
    payload: dict,
    mailbox=None,
    *,
    presented_secret: str | None = None,
    remote: str | None = None,
) -> tuple[dict, int]:
    """Validate and enqueue one external envelope. Returns (body, status)."""
    if not isinstance(payload, dict):
        raise CallerError(400, "envelope_invalid", "body must be an object")

    caller_block = payload.get("caller")
    if isinstance(caller_block, dict):
        caller_id = str(caller_block.get("id") or "").strip()
        presented_secret = presented_secret or (
            str(caller_block.get("secret")) if caller_block.get("secret") else None
        )
    else:
        caller_id = str(caller_block or "").strip()

    caller = caller_from_registry(org, caller_id)
    authenticate(settings, caller, presented_secret)

    content_hash = _content_hash(payload, str(payload.get("agent") or payload.get("to") or ""), str(payload.get("task_class") or "task"))
    idem = _idempotency_key(caller.id, str(payload.get("caller_task_id") or ""))

    existing = conn.execute(
        "SELECT id, root_id, state, refs_json FROM messages WHERE idempotency_key = ?",
        (idem,),
    ).fetchone()
    if existing is not None:
        stored_refs = db.loads(existing["refs_json"], {})
        stored = stored_refs.get("caller", {})
        if stored.get("content_hash") and stored["content_hash"] != content_hash:
            raise CallerError(409, "idempotency_conflict", "caller_task_id reused with a different body")
        replay = {
            "task_id": existing["id"],
            "thread_id": existing["root_id"],
            "state": existing["state"],
            "idempotent_replay": True,
        }
        if stored_refs.get("scope"):
            replay["scope"] = stored_refs["scope"]
        return replay, 200

    envelope, scope = _build_envelope(settings, org, caller, payload, content_hash, remote)
    message_id = inbox.enqueue(
        conn, envelope, mailbox, list(getattr(org, "agents", {}) or {}), org=org
    )
    db.audit(
        conn,
        f"external:{caller.id}",
        "message.external_accepted",
        message_id,
        {"caller": caller.id, "caller_task_id": payload.get("caller_task_id"), "remote": remote or ""},
    )
    return {
        "task_id": message_id,
        "thread_id": envelope.root_id,
        "state": "queued",
        "idempotent_replay": False,
        "caller": caller.id,
        "scope": scope,
        "poll": {"command": f"./agentsctl show {message_id}"},
    }, 202
