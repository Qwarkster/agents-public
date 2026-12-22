"""Deterministic email info desk.

Simple information requests should not cost an agent run. This module answers
read-only questions from the DB, org config and ``gh``, then the caller queues
the reply through the outbox. Unknown requests return ``None`` so the mail can
be routed to the clerk/agent.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import db

HELP = """\
[INFO] Email commands

- status              queue, agents and recent run summary
- agents              roster with a one-line capability summary per agent
- capabilities        what each agent can do, its boundaries and handoffs
- projects            registered projects
- project <slug>      project details and open PRs
- prs                 open pull requests across projects
- queue               queued/needs_input/dead/failed messages
- outbox              outbound queue state
- help                this message

For work, use [ACTION] in the subject or `kind: action` in the body. For a
running task, reply to its message or use [STEER]. Do not send credentials.
"""


def _command(parsed: dict) -> tuple[str, str]:
    subject = (parsed.get("subject") or "").strip()
    body = (parsed.get("body") or "").strip()
    first = body.splitlines()[0].strip() if body else ""
    text = f"{subject}\n{first}".lower()
    for command in (
        "status",
        "agents",
        "capabilities",
        "projects",
        "project",
        "prs",
        "queue",
        "outbox",
        "help",
    ):
        if text.startswith(command) or f" {command}" in text or f"{command} " in text:
            return command, body or subject
    if "roster" in text:
        return "agents", body or subject
    return "", body or subject


def _format_status(conn) -> str:
    counts = {
        row["state"]: int(row["n"])
        for row in conn.execute("SELECT state, COUNT(*) AS n FROM messages GROUP BY state")
    }
    agents = [
        f"- {row['name']} ({row['role'] or 'agent'}): {row['state']}"
        for row in conn.execute("SELECT name, role, state FROM agents ORDER BY name")
    ]
    recent = conn.execute(
        "SELECT id, agent, status, started_at FROM runs ORDER BY started_at DESC LIMIT 5"
    ).fetchall()
    lines = ["[INFO] Org status", "", f"messages: {json.dumps(counts, sort_keys=True)}", "", "agents:"]
    lines += agents or ["- (none)"]
    if recent:
        lines += ["", "recent runs:"]
        lines += [f"- {row['agent']} {row['status']} {row['started_at']} {row['id']}" for row in recent]
    return "\n".join(lines)


CAPABILITIES_INDEX = Path("org") / "CAPABILITIES.md"


def _capability_summary(home: Path, name: str) -> str:
    """One-line summary from the org capability index, else the agent description."""
    index = home / CAPABILITIES_INDEX
    try:
        for line in index.read_text(encoding="utf-8").splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) >= 4 and cells[0] == f"`{name}`":
                return cells[3]
    except OSError:
        pass
    return ""


def _format_agents(conn, org, home: Path) -> str:
    lines = ["[INFO] Roster", ""]
    for name, agent in sorted(org.agents.items()):
        summary = _capability_summary(home, name) or agent.description or ""
        line = f"- {name} ({agent.role or 'agent'}): {summary}".rstrip(": ")
        lines.append(line)
    lines += [
        "",
        "Full capability sheets: agents/<name>/CAPABILITIES.md",
        "Index: org/CAPABILITIES.md. Routing and boundaries: org/ROLES.md",
    ]
    return "\n".join(lines)


def _format_capabilities(org, home: Path) -> str:
    lines = ["[INFO] Capabilities", ""]
    for name, agent in sorted(org.agents.items()):
        sheet = home / "agents" / name / "CAPABILITIES.md"
        summary = _capability_summary(home, name) or agent.description or "(no summary)"
        lines.append(f"- {name} ({agent.role or 'agent'}): {summary}")
        lines.append(f"  sheet: {sheet.relative_to(home) if sheet.is_relative_to(home) else sheet}")
    lines += ["", "Index: org/CAPABILITIES.md. Routing and boundaries: org/ROLES.md"]
    return "\n".join(lines)


def _format_projects(org) -> str:
    if not org.projects:
        return "[INFO] Projects\n\nNo projects are registered."
    lines = ["[INFO] Projects", ""]
    for slug, project in sorted(org.projects.items()):
        lines.append(f"- {slug}: {project.repo or '(no repo)'} lead={project.lead or '(none)'}")
    return "\n".join(lines)


def _gh_prs(repo: str, cwd: Path) -> tuple[list[dict] | None, str]:
    if not repo:
        return [], "no repo configured"
    try:
        completed = subprocess.run(
            ["gh", "pr", "list", "-R", repo, "--state", "open", "--json", "number,title,url,isDraft", "--limit", "20"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        return None, str(exc)
    if completed.returncode != 0:
        return None, completed.stderr.strip()[:300]
    try:
        data = json.loads(completed.stdout or "[]")
        return data if isinstance(data, list) else [], ""
    except json.JSONDecodeError as exc:
        return None, f"invalid gh JSON: {exc}"


def _format_project(org, slug: str, cwd: Path) -> str:
    project = org.project(slug)
    if project is None:
        return f"[INFO] Unknown project {slug!r}. Known: {', '.join(sorted(org.projects)) or '(none)'}"
    lines = [
        f"[INFO] Project {slug}",
        "",
        f"repo: {project.repo or '(none)'}",
        f"path: {project.workdir(cwd) or '(none)'}",
        f"lead: {project.lead or '(none)'}",
        f"contributors: {', '.join(project.contributors) or '(none)'}",
        f"merge policy: {json.dumps(project.merge_policy or {}, ensure_ascii=False)}",
    ]
    prs, error = _gh_prs(project.repo or "", cwd)
    if error:
        lines += ["", f"open PRs: unavailable ({error})"]
    else:
        lines += ["", f"open PRs: {len(prs or [])}"]
        for pr in prs or []:
            lines.append(f"- #{pr.get('number')} {pr.get('title')} {pr.get('url')}")
    return "\n".join(lines)


def _format_prs(org, cwd: Path) -> str:
    if not org.projects:
        return "[INFO] Pull requests\n\nNo projects are registered."
    lines = ["[INFO] Open pull requests", ""]
    for slug, project in sorted(org.projects.items()):
        prs, error = _gh_prs(project.repo or "", cwd)
        if error:
            lines.append(f"- {slug}: unavailable ({error})")
            continue
        lines.append(f"- {slug}: {len(prs or [])} open")
        for pr in prs or []:
            lines.append(f"  #{pr.get('number')} {pr.get('title')} {pr.get('url')}")
    return "\n".join(lines)


def _format_queue(conn) -> str:
    rows = conn.execute(
        "SELECT id, recipient, state, subject, created_at FROM messages "
        "WHERE state IN ('queued','needs_input','dead','failed') ORDER BY created_at DESC LIMIT 30"
    ).fetchall()
    if not rows:
        return "[INFO] Queue\n\nNothing is queued, blocked or dead."
    lines = ["[INFO] Queue", ""]
    for row in rows:
        lines.append(f"- {row['id']} [{row['state']}] {row['recipient']}: {row['subject']}")
    return "\n".join(lines)


def _format_outbox(conn) -> str:
    counts = {
        row["status"]: int(row["n"])
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status")
    }
    recent = conn.execute(
        "SELECT id, status, subject, created_at FROM outbox ORDER BY created_at DESC LIMIT 10"
    ).fetchall()
    lines = ["[INFO] Outbox", "", f"counts: {json.dumps(counts, sort_keys=True)}"]
    if recent:
        lines += [""]
        lines += [f"- {row['id']} [{row['status']}] {row['subject']}" for row in recent]
    return "\n".join(lines)


def answer(conn, settings, org, parsed: dict) -> dict | None:
    """Return ``{"command", "body"}`` for a deterministic info request."""
    command, _text = _command(parsed)
    if not command:
        return None
    if command == "help":
        return {"command": "help", "body": HELP}
    if command == "status":
        return {"command": "status", "body": _format_status(conn)}
    if command == "agents":
        return {"command": "agents", "body": _format_agents(conn, org, Path(settings.home))}
    if command == "capabilities":
        return {"command": "capabilities", "body": _format_capabilities(org, Path(settings.home))}
    if command == "projects":
        return {"command": "projects", "body": _format_projects(org)}
    if command == "prs":
        return {"command": "prs", "body": _format_prs(org, Path(settings.home))}
    if command == "queue":
        return {"command": "queue", "body": _format_queue(conn)}
    if command == "outbox":
        return {"command": "outbox", "body": _format_outbox(conn)}
    if command == "project":
        slug = ""
        subject_tokens = (parsed.get("subject") or "").split()
        body_tokens = (parsed.get("body") or "").splitlines()[0:1]
        for token in subject_tokens + body_tokens:
            candidate = token.strip().strip(":[]")
            if not candidate or candidate.lower() in {"project", "info", "status", "projects"}:
                continue
            if candidate.startswith("#"):
                continue
            slug = candidate
            break
        return {"command": "project", "body": _format_project(org, slug, Path(settings.home))}
    return None
