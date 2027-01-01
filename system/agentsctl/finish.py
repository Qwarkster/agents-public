"""One-call finish helper for ``result.json`` (P2 from the 2026-12-26 tooling review).

``agentsctl finish`` merges the final result fields into the run's existing
``result.json`` checkpoint in one call, validates the shape and the
``done`` repo-work ``verify`` rule before writing, and can append a journal
note and enqueue outbox mail in the same step. ``result_guard`` stays the
supervisor-side backstop: refusing to write here gives the model a visible
error it can fix before the run finalizes and the supervisor spends a repair
turn.

Long markdown summaries and JSON actions can be passed without shell quoting
through ``--summary-file``, ``--next-action-file`` and ``--from-json`` /
``--result-file``. Omitting ``--summary`` keeps the summary already in
``result.json``, and ``--verify-only`` updates only the verify fields.

The supervisor refreshes ``result.json`` between a ``view`` and an ``edit``:
the checkpoint writer can replace the file while the agent is composing an
edit, which is why hand edits race with ``No match found``. ``finish`` merge-
writes the current file (read, merge, atomic replace) instead of replacing it
from a stale read, and the same race rationale is repeated in ``--help``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import memory as memory_store
from . import outbox as outbox_store
from . import result_guard, worktree as worktree_store

CHECKPOINT_FLAG = "checkpoint"


class FinishError(ValueError):
    """Invalid finish input (bad flag value, missing result path)."""


def resolve_result_path(
    settings,
    *,
    result: str | None = None,
    run_id: str | None = None,
) -> Path:
    """Resolve the result path from --result, --run or ``AGENTS_RUN_ID``."""
    if result:
        return Path(result).expanduser()
    run = run_id or os.environ.get("AGENTS_RUN_ID") or ""
    if not run:
        raise FinishError(
            "no result path: pass --result PATH or set AGENTS_RUN_ID/--run"
        )
    return Path(settings.out_dir) / run / "result.json"


def parse_artifact(raw: str) -> dict:
    """Parse ``type|url|description`` (or ``url`` / ``type|url``)."""
    text = str(raw or "").strip()
    if not text:
        raise FinishError("empty --artifact value")
    parts = text.split("|", 2)
    if len(parts) == 3:
        kind, url, description = parts
    elif len(parts) == 2:
        kind, url = parts
        description = ""
    else:
        kind, url, description = "url", parts[0], ""
    kind = kind.strip() or "url"
    url = url.strip()
    if not url:
        raise FinishError(f"--artifact needs a url/path: {raw!r}")
    return {"type": kind, "url": url, "description": description.strip()}


def parse_outbox(raw: str) -> dict:
    """Parse ``to|subject|body`` (optionally ``to1,to2|subject|body``)."""
    text = str(raw or "")
    parts = text.split("|", 2)
    if len(parts) != 3:
        raise FinishError(f"--outbox expects 'to|subject|body': {raw!r}")
    to, subject, body = (part.strip() for part in parts)
    if not to or not subject or not body:
        raise FinishError(f"--outbox needs to, subject and body: {raw!r}")
    return {
        "to": [item.strip() for item in to.split(",") if item.strip()],
        "subject": subject,
        "body": body,
    }


def parse_memory(raw: str) -> dict:
    """Parse ``key=value`` into a memories entry."""
    key, sep, value = str(raw or "").partition("=")
    if not sep or not key.strip() or not value.strip():
        raise FinishError(f"--memory expects 'key=value': {raw!r}")
    return {"key": key.strip(), "value": value.strip(), "scope": "agent"}


def parse_next_action(raw: str) -> dict:
    """Parse one ``--next-action`` JSON object."""
    try:
        item = json.loads(raw)
    except ValueError as exc:
        raise FinishError(f"--next-action is not valid JSON: {exc}") from exc
    if not isinstance(item, dict):
        raise FinishError("--next-action must be a JSON object")
    return item


def read_text_file(path: str, *, label: str = "file") -> str:
    """Read a file argument (``-`` reads stdin) as UTF-8 text."""
    raw = str(path or "").strip()
    if not raw:
        raise FinishError(f"empty {label} path")
    if raw == "-":
        try:
            return sys.stdin.read()
        except OSError as exc:
            raise FinishError(f"cannot read stdin for {label}: {exc}") from exc
    target = Path(raw).expanduser()
    try:
        return target.read_text(encoding="utf-8")
    except OSError as exc:
        raise FinishError(f"cannot read {label} {raw!r}: {exc}") from exc


def parse_next_action_file(path: str) -> list[dict]:
    """Parse one ``--next-action-file``: a JSON object, array, or JSON Lines."""
    text = read_text_file(path, label="--next-action-file")
    try:
        doc = json.loads(text)
    except ValueError:
        doc = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                doc.append(json.loads(line))
            except ValueError as exc:
                raise FinishError(
                    f"--next-action-file {path!r} is not valid JSON: {exc}"
                ) from exc
    if isinstance(doc, dict):
        doc = [doc]
    if not isinstance(doc, list):
        raise FinishError(
            f"--next-action-file {path!r} must be a JSON object or array"
        )
    actions: list[dict] = []
    for item in doc:
        if not isinstance(item, dict):
            raise FinishError(
                f"--next-action-file {path!r} entries must be JSON objects"
            )
        actions.append(item)
    return actions


RESULT_LIST_KEYS = ("artifacts", "questions", "next_actions", "memories")


def fields_from_json_document(doc: object, *, source: str = "--from-json") -> dict:
    """Normalize a result-shaped JSON object into finish fields."""
    if not isinstance(doc, dict):
        raise FinishError(f"{source} must contain a JSON object")
    fields: dict = {}
    for key in ("status", "summary", "recommendation"):
        if doc.get(key) is not None:
            fields[key] = doc[key]
    verify = doc.get("verify")
    if isinstance(verify, dict):
        if verify.get("command") is not None:
            fields["verify"] = verify["command"]
        if verify.get("cwd") is not None:
            fields["verify_cwd"] = verify["cwd"]
    elif verify is not None:
        fields["verify"] = verify
    if doc.get("verify_cwd") is not None:
        fields["verify_cwd"] = doc["verify_cwd"]
    if "answer" in doc and doc.get("answer") is not None:
        fields["answer"] = doc["answer"]
    for key in RESULT_LIST_KEYS:
        value = doc.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            raise FinishError(f"{source}: {key} must be a JSON array")
        fields[key] = value
    return fields


def parse_result_files(paths: list[str], *, label: str = "--from-json") -> dict:
    """Read and merge one or more JSON result files into finish fields."""
    merged: dict = {}
    for raw in paths or []:
        text = read_text_file(raw, label=label)
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise FinishError(f"{label} {raw!r} is not valid JSON: {exc}") from exc
        incoming = fields_from_json_document(doc, source=f"{label} {raw!r}")
        for key, value in incoming.items():
            if key in RESULT_LIST_KEYS:
                merged.setdefault(key, [])
                merged[key] = [*merged[key], *value]
            else:
                merged[key] = value
    return merged


def build_payload(
    existing: object, *, fields: dict, verify_only: bool = False
) -> dict:
    """Merge finish fields into an existing result/checkpoint object.

    With ``verify_only`` the existing non-checkpoint result is kept intact
    except for ``verify`` / ``verify_cwd``: a supervisor checkpoint is not a
    usable base because its status and summary are placeholders.
    """
    if verify_only:
        if not isinstance(existing, dict) or existing.get(CHECKPOINT_FLAG) is True:
            raise FinishError(
                "--verify-only needs an existing result.json; write the result first"
            )
        base = dict(existing)
        base.pop(CHECKPOINT_FLAG, None)
        if fields.get("verify") is not None:
            verify = str(fields["verify"]).strip()
            if verify:
                base["verify"] = verify
        if fields.get("verify_cwd") is not None:
            base["verify_cwd"] = str(fields["verify_cwd"]).strip()
        return base

    base = {}
    if isinstance(existing, dict) and existing.get(CHECKPOINT_FLAG) is not True:
        base = dict(existing)
    base.pop(CHECKPOINT_FLAG, None)
    base.pop("cause", None)
    base.pop("summary_source", None)
    base.pop("stop_cause", None)

    if fields.get("status") is not None:
        base["status"] = str(fields["status"]).strip().lower()
    if fields.get("summary") is not None:
        base["summary"] = str(fields["summary"]).strip()
    if fields.get("verify") is not None:
        verify = str(fields["verify"]).strip()
        if verify:
            base["verify"] = verify
    if fields.get("verify_cwd") is not None:
        base["verify_cwd"] = str(fields["verify_cwd"]).strip()
    for key in RESULT_LIST_KEYS:
        items = fields.get(key)
        if not items:
            continue
        current = base.get(key)
        if not isinstance(current, list):
            current = []
        base[key] = [*current, *items]
    if fields.get("recommendation") is not None:
        base["recommendation"] = str(fields["recommendation"]).strip()
    if fields.get("answer") is not None:
        base["answer"] = fields["answer"]
    for key in RESULT_LIST_KEYS:
        base.setdefault(key, [])
    return base


def write_result_file(path: Path, payload: dict) -> None:
    """Write the result atomically so a reader never sees a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def detection_repo_work(cwd: Path, verify_cwd: str | None = None) -> bool:
    """Whether the finish call runs inside a repository checkout/worktree."""
    roots = [Path(cwd)]
    if verify_cwd:
        roots.insert(0, Path(verify_cwd).expanduser())
    for root in roots:
        try:
            if worktree_store.repo_root(root) is not None:
                return True
        except OSError:
            continue
    return False


def validate_payload(payload: dict, *, repo_work: bool) -> list[str]:
    """Fatal errors for the pre-write check (shape + done repo-work verify)."""
    errors = list(result_guard.validate_result(payload))
    errors.extend(
        result_guard.verify_required_errors(
            payload, repo_work=repo_work, enforce=True
        )
    )
    return errors


def finish(
    *,
    settings,
    org,
    conn,
    agent_name: str,
    result_path: Path,
    fields: dict,
    repo_work: bool,
    journal: list[str] | None = None,
    outbox_items: list[dict] | None = None,
    write_only_on_valid: bool = True,
    verify_only: bool = False,
) -> dict:
    """Validate, write result.json, then append journal/outbox side effects."""
    existing = None
    try:
        existing = json.loads(Path(result_path).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        existing = None
    payload = build_payload(existing, fields=fields, verify_only=verify_only)
    errors = validate_payload(payload, repo_work=repo_work)
    warnings = result_guard.shape_warnings(payload)
    report: dict = {
        "ok": not errors,
        "path": str(result_path),
        "errors": errors,
        "warnings": warnings,
        "written": False,
        "journal": [],
        "outbox": [],
    }
    if errors and write_only_on_valid:
        report["payload"] = payload
        return report

    write_result_file(Path(result_path), payload)
    report["written"] = True
    report["payload"] = payload

    agent = org.agent(agent_name)
    profile = agent.profile_dir(settings.home)
    for text in journal or []:
        note = str(text or "").strip()
        if not note:
            continue
        journal_path = memory_store.journal_append(
            profile, memory_store.journal_note_entry(note), source="finish"
        )
        report["journal"].append(str(journal_path))

    for item in outbox_items or []:
        queued = outbox_store.enqueue(
            conn,
            settings,
            kind="reply",
            agent=agent.name,
            subject=item["subject"],
            body=item["body"],
            to=item.get("to") or None,
            transport="email",
        )
        if queued is None:
            raise FinishError("email is not configured (AGENTS_SMTP_HOST / AGENTS_EMAIL_TO)")
        report["outbox"].append(queued.id)
    return report
