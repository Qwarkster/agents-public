"""SI-191: deterministic auto-settle of dead/failed tasks whose work is done.

A dead or failed message can be left behind after its work landed: a run that
completed ``done`` before the row died from lease expiry, or a row that cites a PR
which is already ``MERGED``. This pass finds those rows and dismisses them with
reason code ``obsolete``, naming the completed run or merged PR as evidence.

Evidence is deliberately narrow; anything else is left untouched and listed as
unclear:

* the latest linked run finished ``done`` and carries at least one durable
  artifact (the PR artifact is named when present); a completed run is enough
  even when its PR is still open -- the deliverable exists and only the dead row
  remains;
* every PR the message cites (``refs.pr``, a PR reference in its subject/body or
  a PR artifact) is ``MERGED``.

Rows whose PR is still OPEN/CLOSED, whose PR state cannot be read, or that have
no completed run and no merged PR are reported as unclear and never changed.
The pass only reads ``dead``/``failed`` rows, so a second run is a no-op and
cannot re-dismiss a row it already cancelled.
"""

from __future__ import annotations

import re
import sqlite3

from . import db, gates, inbox

DEFAULT_REPO = gates.DEFAULT_REPO
PR_URL_RE = re.compile(
    r"github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/pull/(?P<number>\d+)",
    re.IGNORECASE,
)
PR_API_RE = re.compile(
    r"repos/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/pulls/(?P<number>\d+)",
    re.IGNORECASE,
)
PR_OWNER_REPO_RE = re.compile(
    r"(?<![\w./-])(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)#(?P<number>\d+)\b"
)
# ``PR #40``, ``PR 40`` or a bare ``#40`` standing apart from owner/repo#N.
PR_BARE_RE = re.compile(r"(?<![\w./-])(?:PR\s*#?\s*|#)(?P<number>\d+)\b", re.IGNORECASE)
PR_VALUE_RE = re.compile(
    r"(?:([A-Za-z0-9_.-]+)/)?([A-Za-z0-9_.-]+)#(\d+)\b"
)
CANDIDATE_STATES = ("dead", "failed")
TERMINAL_RUN_STATUSES = {"completed", "done"}
STATE_MAP = {"done": "MERGED", "pending": "OPEN", "failed": "CLOSED"}


def _age_minutes(created_at, now) -> int | None:
    if not created_at or now is None:
        return None
    try:
        delta = now - db.parse_iso(str(created_at))
    except Exception:
        return None
    return max(0, int(delta.total_seconds() // 60))


def _row_get(row, key: str, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _repo_for(value, org=None, project_slug: str | None = None) -> str:
    """Resolve a repo slug/name to ``owner/name``, falling back to the org default."""
    text = str(value or "").strip()
    if "/" in text:
        return text
    if text:
        if org is not None and project_slug is not None and text == project_slug:
            project = org.project(text)
            if project is not None and project.repo:
                return project.repo
        if org is not None:
            project = org.project(text)
            if project is not None and project.repo:
                return project.repo
            for project in getattr(org, "projects", {}).values():
                repo = getattr(project, "repo", None)
                if repo and repo.split("/")[-1].lower() == text.lower():
                    return repo
        default_owner = DEFAULT_REPO.split("/")[0]
        if text.lower() == DEFAULT_REPO.split("/")[-1].lower():
            return DEFAULT_REPO
        return f"{default_owner}/{text}"
    return DEFAULT_REPO


def _base_repo(row, refs: dict, org=None) -> str:
    project_slug = _row_get(row, "project")
    if not isinstance(project_slug, str) or not project_slug:
        project_slug = refs.get("project") if isinstance(refs.get("project"), str) else None
    refs_repo = refs.get("repo") if isinstance(refs.get("repo"), str) else None
    if refs_repo and "/" in refs_repo:
        return refs_repo
    for slug in (refs_repo, project_slug):
        if slug:
            resolved = _repo_for(slug, org=org, project_slug=project_slug)
            if "/" in resolved:
                return resolved
    return DEFAULT_REPO


def _entry(repo: str, number: int, source: str) -> dict:
    return {
        "repo": repo,
        "number": int(number),
        "ref": f"{repo}#{int(number)}",
        "source": source,
    }


def _parse_pr_value(value, base_repo: str, source: str) -> dict | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return _entry(base_repo, value, source) if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    match = PR_URL_RE.search(text) or PR_API_RE.search(text)
    if match:
        return _entry(
            f"{match.group('owner')}/{match.group('repo')}",
            int(match.group("number")),
            source,
        )
    stripped = re.sub(r"^pr:", "", text, flags=re.IGNORECASE).strip()
    if stripped.isdigit():
        return _entry(base_repo, int(stripped), source)
    match = PR_VALUE_RE.search(stripped)
    if match:
        owner, repo_name, number = match.group(1), match.group(2), int(match.group(3))
        if owner:
            return _entry(f"{owner}/{repo_name}", number, source)
        base_owner, base_name = base_repo.split("/", 1)
        repo = base_repo if repo_name.lower() == base_name.lower() else f"{base_owner}/{repo_name}"
        return _entry(repo, number, source)
    match = PR_BARE_RE.search(stripped)
    if match:
        return _entry(base_repo, int(match.group("number")), source)
    return None


def _text_pr_refs(text, base_repo: str, source: str) -> list[dict]:
    found: list[dict] = []
    if not isinstance(text, str) or not text:
        return found
    seen: set[str] = set()

    def add(item: dict | None) -> None:
        if item is None:
            return
        key = item["ref"].lower()
        if key in seen:
            return
        seen.add(key)
        found.append({**item, "source": source})

    for pattern in (PR_URL_RE, PR_API_RE):
        for match in pattern.finditer(text):
            add(
                _entry(
                    f"{match.group('owner')}/{match.group('repo')}",
                    int(match.group("number")),
                    source,
                )
            )
    for match in PR_OWNER_REPO_RE.finditer(text):
        add(_entry(f"{match.group('owner')}/{match.group('repo')}", int(match.group("number")), source))
    for match in PR_BARE_RE.finditer(text):
        add(_entry(base_repo, int(match.group("number")), source))
    return found


def _result_payload(run) -> dict:
    if run is None:
        return {}
    raw = _row_get(run, "result_json")
    payload = db.loads(raw, {}) if raw else {}
    return payload if isinstance(payload, dict) else {}


def _artifacts(payload: dict) -> list[dict]:
    items = payload.get("artifacts")
    out: list[dict] = []
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("path") or "").strip()
        description = str(item.get("description") or "").strip()
        if not (url or description):
            continue
        out.append(
            {
                "type": str(item.get("type") or "note").strip(),
                "url": url,
                "description": description,
            }
        )
    return out


def _run_completed(run) -> bool:
    if run is None:
        return False
    status = str(_row_get(run, "status") or "").strip().lower()
    if status not in TERMINAL_RUN_STATUSES:
        return False
    result_status = str(_result_payload(run).get("status") or "").strip().lower()
    return not result_status or result_status == "done"


def _artifact_pr_refs(artifacts: list[dict], base_repo: str) -> list[dict]:
    refs: list[dict] = []
    seen: set[str] = set()
    for artifact in artifacts:
        for field in ("url", "description"):
            for item in _text_pr_refs(artifact.get(field), base_repo, "artifact"):
                key = item["ref"].lower()
                if key not in seen:
                    seen.add(key)
                    refs.append(item)
    return refs


def _cited_prs(row, refs: dict, artifacts: list[dict], payload: dict, base_repo: str) -> list[dict]:
    cited: list[dict] = []
    seen: set[str] = set()

    def add(item: dict | None) -> None:
        if item is None:
            return
        key = item["ref"].lower()
        if key in seen:
            return
        seen.add(key)
        cited.append(item)

    for key in ("pr", "pr_number", "pull_request", "pull"):
        value = refs.get(key)
        if key == "pull_request" and isinstance(value, dict):
            value = value.get("number") or value.get("url")
        add(_parse_pr_value(value, base_repo, f"refs.{key}"))
    if isinstance(refs.get("prs"), list):
        for value in refs["prs"]:
            add(_parse_pr_value(value, base_repo, "refs.prs"))
    add(_parse_pr_value(payload.get("pr"), base_repo, "result.pr"))
    for field in ("subject", "body"):
        for item in _text_pr_refs(_row_get(row, field), base_repo, field):
            add(item)
    for item in _artifact_pr_refs(artifacts, base_repo):
        add(item)
    return cited


def _gates_pr_state(conn: sqlite3.Connection):
    def check(ref: str):
        result = gates.evaluate(conn, f"pr:{ref}")
        return STATE_MAP.get(result)

    return check


def _query_state(checker, ref: str) -> str | None:
    try:
        value = checker(ref)
    except Exception:
        return None
    if value is None:
        return None
    state = str(value).strip().upper()
    if state.startswith("PR_STATE."):
        state = state.split(".", 1)[1]
    state = STATE_MAP.get(state.lower(), state)
    return state if state in {"MERGED", "OPEN", "CLOSED"} else None


def _evaluate(row, conn, org, checker) -> dict:
    message_id = row["id"]
    state = row["state"]
    refs = gates.refs_of(row)
    base_repo = _base_repo(row, refs, org)
    run = conn.execute(
        "SELECT * FROM runs WHERE message_id = ? ORDER BY started_at DESC, id DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    payload = _result_payload(run)
    artifacts = _artifacts(payload)
    cited = _cited_prs(row, refs, artifacts, payload, base_repo)
    run_id = _row_get(run, "id") if run is not None else None

    if _run_completed(run) and artifacts:
        artifact_pr = next(
            (item for item in _artifact_pr_refs(artifacts, base_repo)),
            None,
        )
        if artifact_pr is not None:
            pr = artifact_pr["ref"]
            reason = f"linked run {run_id} done with PR {pr}"
        else:
            artifact = artifacts[0]
            named = artifact["url"] or artifact["description"] or artifact["type"]
            pr = None
            reason = f"linked run {run_id} done with artifact {named}"
        return {
            "eligible": True,
            "id": message_id,
            "state": state,
            "recipient": row["recipient"],
            "subject": row["subject"],
            "run": run_id,
            "pr": pr,
            "evidence": "run_done",
            "reason": reason,
        }

    if not cited:
        if _run_completed(run):
            detail = f"linked run {run_id} is done but lists no artifact"
        elif run is not None:
            detail = f"linked run {run_id} is {_row_get(run, 'status') or 'unknown'}"
        else:
            detail = "no linked run"
        return {
            "eligible": False,
            "id": message_id,
            "state": state,
            "recipient": row["recipient"],
            "subject": row["subject"],
            "run": run_id,
            "created_at": _row_get(row, "created_at"),
            "reason": f"{detail}; no cited PR",
        }

    states = [(item, _query_state(checker, item["ref"])) for item in cited]
    blocked = [(item, value) for item, value in states if value != "MERGED"]
    if blocked:
        details = "; ".join(
            f"PR {item['ref']} is {value or 'unknown'}" for item, value in blocked
        )
        return {
            "eligible": False,
            "id": message_id,
            "state": state,
            "recipient": row["recipient"],
            "subject": row["subject"],
            "run": run_id,
            "created_at": _row_get(row, "created_at"),
            "reason": details,
        }
    first = cited[0]
    return {
        "eligible": True,
        "id": message_id,
        "state": state,
        "recipient": row["recipient"],
        "subject": row["subject"],
        "run": run_id if _run_completed(run) else None,
        "pr": first["ref"],
        "evidence": "pr_merged",
        "reason": f"cited PR {first['ref']} is MERGED",
    }


def clean_completed(
    conn: sqlite3.Connection,
    *,
    org=None,
    mailbox=None,
    apply: bool = False,
    pr_state=None,
    actor: str = "cli",
    now=None,
) -> dict:
    """Find and (with ``apply``) dismiss dead/failed rows whose work is done.

    Dry-run is the default: it reports the rows it would dismiss and the rows it
    leaves alone without writing anything. ``apply=True`` cancels only the
    eligible rows with ``reason_code=obsolete`` and audits each dismissal as
    ``message.dismissed``. The pass is idempotent because cancelled rows are
    no longer ``dead``/``failed``.
    """
    rows = conn.execute(
        "SELECT * FROM messages WHERE state IN (%s) ORDER BY created_at ASC, id ASC"
        % ",".join("?" for _ in CANDIDATE_STATES),
        CANDIDATE_STATES,
    ).fetchall()
    checker = pr_state or _gates_pr_state(conn)
    moment = now or db.utcnow()
    would_cancel: list[dict] = []
    unclear: list[dict] = []
    for row in rows:
        verdict = _evaluate(row, conn, org, checker)
        if verdict["eligible"]:
            would_cancel.append(verdict)
        else:
            unclear.append(
                {
                    "id": verdict["id"],
                    "state": verdict["state"],
                    "recipient": verdict["recipient"],
                    "subject": verdict["subject"],
                    "run": verdict.get("run"),
                    "created_at": verdict.get("created_at"),
                    "age_minutes": _age_minutes(verdict.get("created_at"), moment),
                    "reason": verdict["reason"],
                }
            )
    cancelled: list[dict] = []
    if apply:
        for item in would_cancel:
            current = conn.execute(
                "SELECT state FROM messages WHERE id = ?", (item["id"],)
            ).fetchone()
            if current is None or current["state"] not in CANDIDATE_STATES:
                continue
            detail = {"evidence": item["evidence"], "auto": True}
            if item.get("run"):
                detail["run"] = item["run"]
            if item.get("pr"):
                detail["pr"] = item["pr"]
            inbox.set_state(
                conn,
                item["id"],
                "cancelled",
                reason=item["reason"],
                code="obsolete",
                detail=detail,
                mailbox=mailbox,
                actor=actor,
            )
            db.audit(
                conn,
                actor,
                "message.dismissed",
                item["id"],
                {
                    "reason": item["reason"],
                    "code": "obsolete",
                    "from": item["state"],
                    "run": item.get("run"),
                    "pr": item.get("pr"),
                    "evidence": item["evidence"],
                    "auto": True,
                },
            )
            cancelled.append({**item, "new_state": "cancelled"})
        conn.commit()
    return {
        "apply": bool(apply),
        "dry_run": not apply,
        "scanned": len(rows),
        "would_cancel": would_cancel,
        "cancelled": cancelled,
        "unclear": unclear,
        "would_cancel_count": len(would_cancel),
        "cancelled_count": len(cancelled),
        "unclear_count": len(unclear),
    }
