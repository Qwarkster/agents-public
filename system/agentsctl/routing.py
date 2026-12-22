"""Location boundary for project work.

A site may register a checkout it does not own so that it can maintain its own
install and read the code. Deliverable work (features, docs, code, tests) for
that project belongs to the owning site, so the dispatcher must redirect the
request instead of handing it to a local worker.

The decision is data-driven: a project carries ``site`` (the owning site)
and ``scope`` (``deliverable`` or ``maintenance``). Nothing here guesses from
project names. The one fixed rule is that ``Qwarkster/agents`` is home-owned
from every site, so an office row that records ``site: office`` for its local
install still redirects deliverable work and keeps only the local carve-outs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

AGENTS_REPO = "Qwarkster/agents"
AGENTS_OWNER = "home"
REDIRECT_SUBJECT_PREFIX = "[ACTION][agents]"

# The checkout this module runs from. A repo-less local row (``agents-local``
# on office) that points here is the agents repo checkout too.
_CHECKOUT_ROOT = Path(__file__).resolve().parents[2]

# Reading and site-local upkeep stay local. These are checked first so that
# "update the local install" is not mistaken for deliverable work.
_CARVE_OUTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "read",
        re.compile(
            r"\b(read|reading|inspect|review|explain|summari[sz]e|grep|search|list|show|"
            r"status|locate|find|look\s+(?:at|into)|audit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "install",
        re.compile(
            r"\b(local\s+install|install|uninstall|reinstall|bootstrap|checkout\s+sync|"
            r"sync\s+(?:the\s+)?checkout|agentsctl\s+init|agentsctl\s+update|"
            r"agentsctl\s+doctor|doctor|health)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "panel",
        re.compile(
            r"\b(panel|binary|supervisor|scheduler|daemon|service|web\.json|launchd|systemd|"
            r"restart|stop|start)\b",
            re.IGNORECASE,
        ),
    ),
)

_DELIVERABLE = re.compile(
    r"\b(implement|feature|fix|bug|refactor|add|create|build|write|update|change|"
    r"documentation|docs?|readme|tests?|port|migrate|release|pull\s+request|pr|"
    r"commit|branch|code|ci|workflow|endpoint|schema|parser|cli\s+command)\b",
    re.IGNORECASE,
)

@dataclass(frozen=True)
class RouteDecision:
    action: str
    project: str | None
    owner: str | None
    peer: str | None
    reason: str
    carve_out: str | None = None
    repo: str | None = None

    @property
    def redirect(self) -> bool:
        return self.action == "redirect"

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "project": self.project,
            "owner": self.owner,
            "peer": self.peer,
            "reason": self.reason,
            "carve_out": self.carve_out,
            "repo": self.repo,
        }


def carve_out(text: str) -> str | None:
    """Name the local-only carve-out a request matches, if any."""
    for name, pattern in _CARVE_OUTS:
        if pattern.search(text or ""):
            return name
    return None


def meets_intent(text: str) -> bool:
    return bool(_DELIVERABLE.search(text or ""))


def is_agents_project(project) -> bool:
    """True when a project row is the Qwarkster/agents repo or its checkout.

    ``repo`` is authoritative. A row without a repo that points at the running
    checkout is that site's local agents install (``agents-local``); bootstrap
    writes the run's location into ``site``, so that field cannot be trusted to
    describe ownership for this repo.
    """
    repo = str(getattr(project, "repo", "") or "").strip()
    if repo:
        return repo.lower() == AGENTS_REPO.lower()
    path = getattr(project, "path", None)
    if not path:
        return False
    try:
        return Path(str(path)).expanduser().resolve() == _CHECKOUT_ROOT
    except (OSError, ValueError):
        return False


def owner_at(org, project, *, now: datetime | None = None) -> str | None:
    """Effective owner of ``project`` at ``now``.

    A project's registered ``site`` owns it by default. ``exclusive_window``
    names a location that owns it during that location's open window, and a
    missing location entry means the window never closes.
    """
    owner = project.site
    exclusive = getattr(project, "exclusive_window", None)
    if exclusive:
        window = org.locations.get(exclusive)
        moment = now or datetime.now(timezone.utc)
        if window is None or window.is_open(moment):
            owner = exclusive
    return owner


def classify(
    org,
    *,
    project_slug: str | None,
    subject: str,
    body: str = "",
    site: str | None = None,
    now: datetime | None = None,
) -> RouteDecision:
    """Decide whether a request is local work or a redirect to the owner.

    A redirect is emitted when the project is owned by another site and either
    the scope is deliverable or the request reads like deliverable work.
    Read, install and panel/binary upkeep stay local. ``Qwarkster/agents`` is
    always home-owned and always uses the maintenance carve-outs here.
    """
    project = org.project(project_slug) if project_slug else None
    if project is None:
        return RouteDecision("local", project_slug, None, None, "project is not registered")
    owner = owner_at(org, project, now=now)
    scope = project.scope
    if is_agents_project(project):
        owner = AGENTS_OWNER
        scope = "maintenance"
    if not owner or owner == site:
        return RouteDecision("local", project.slug, owner, None, "project is owned locally")
    text = f"{subject or ''}\n{body or ''}"
    if scope == "maintenance":
        local_reason = carve_out(text)
        if local_reason:
            return RouteDecision(
                "local", project.slug, owner, None,
                f"local carve-out: {local_reason}", carve_out=local_reason, repo=project.repo,
            )
        if not meets_intent(text):
            return RouteDecision(
                "local", project.slug, owner, None, "no deliverable request detected", repo=project.repo
            )
    return RouteDecision(
        "redirect", project.slug, owner, owner,
        f"{project.repo or project.slug} deliverable work is owned by {owner}",
        repo=project.repo,
    )


def redirect_subject(subject: str) -> str:
    cleaned = (subject or "").strip() or "agents repo request"
    lowered = cleaned.lower()
    if lowered.startswith("[action][agents]"):
        return cleaned
    return f"{REDIRECT_SUBJECT_PREFIX} {cleaned}"


def redirect_body(
    *,
    subject: str,
    body: str,
    requester: str,
    site: str | None,
    message_id: str | None,
    project: str = "agents",
    repo: str | None = None,
    owner: str = "home",
) -> str:
    lines = [
        "Routed here by the location boundary guard.",
        "",
        f"project: {project}",
        f"repo: {repo or AGENTS_REPO}",
        f"owner: {owner}",
    ]
    if site:
        lines.append(f"requested_from: {site}")
    if requester:
        lines.append(f"requested_by: {requester}")
    if message_id:
        lines.append(f"source_message: {message_id}")
    lines += [
        "",
        f"subject: {subject.strip()}",
        "",
        (body or "").strip(),
        "",
        "Please implement/land this on the home side. The office checkout is",
        "maintenance-only and must not be used for deliverable work.",
    ]
    return "\n".join(lines)


def ack_body(*, subject: str, owner: str, local_site: str | None) -> str:
    where = f"the {owner} team" if owner else "the owning site"
    via = f" from {local_site}" if local_site else ""
    return (
        f"Ack: '{subject.strip()}' was routed to {where}{via}. "
        f"That project is owned by {owner}; the local checkout is maintenance-only."
    )
