"""Opt-in concise responses for the noisy read verbs (SI-059).

Concise mode is requested per call with ``--concise`` (or ``--format concise``
where a verb already has a format switch). The default output is unchanged, so
hooks and existing scripts keep working byte-for-byte.

A concise record keeps what an agent must act on -- state, owner/assignee,
subject/title, branch/PR reference and the next command -- and drops timestamps,
absolute paths and incidental ids. Records are pipe-separated without padding;
``next:`` lines name the corrective or follow-up command.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

NEXT_PREFIX = "next: "
CONCISE_ENV = "AGENTS_CONCISE"
TELEMETRY_ACTION = "cli.read"


@dataclass(frozen=True)
class VerbPolicy:
    """Explicit concise-output policy for one covered read verb."""

    verb: str
    concise: bool
    env_default: bool
    flag: bool = True
    note: str = ""


# Every covered read verb names its own policy instead of inheriting one global
# AGENTS_CONCISE switch: whether a concise form exists, whether the runner's
# agent-process default selects it, and whether the parser accepts the flag.
VERB_POLICY: dict[str, VerbPolicy] = {
    "ls": VerbPolicy("ls", True, True, note="one pipe-separated message record per row"),
    "show": VerbPolicy("show", True, True, note="keeps state, subject, error and next command"),
    "status": VerbPolicy("status", True, True, note="agent queue and spend counters"),
    "runs": VerbPolicy("runs", True, True, note="one failed/recent run per row plus stop causes"),
    "metrics": VerbPolicy("metrics", True, True, note="counts, tokens, cost and next table command"),
    "backlog": VerbPolicy("backlog", True, True, note="row id, state, title, PR and next command"),
    "pr status": VerbPolicy("pr status", True, True, note="readiness rows plus policy line"),
    "outbox status": VerbPolicy("outbox status", True, True, note="outbox queue counters"),
    "outbox list": VerbPolicy("outbox list", True, True, note="one queued/sent mail record per row"),
    "memory search": VerbPolicy("memory search", True, True, note="ranked fact keys with next page command"),
    "memory keys": VerbPolicy("memory keys", True, True, note="key plus one-line summary"),
    "brief get": VerbPolicy(
        "brief get", False, False, True,
        note="briefs are always returned whole; the flag is accepted for symmetry",
    ),
}


def policy_for(verb: str | None) -> VerbPolicy | None:
    """Return the explicit policy for ``verb``, or ``None`` when not covered."""
    if verb is None:
        return None
    return VERB_POLICY.get(str(verb))


def add_flag(parser, help_text: str | None = None, verb: str | None = None) -> None:
    if verb is not None:
        parser.set_defaults(concise_verb=verb)
    parser.add_argument(
        "--concise",
        action="store_true",
        help=help_text
        or "compact one-record-per-row output: no timestamps, absolute paths or padding",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="print the full detailed output even when AGENTS_CONCISE is set for an agent run",
    )


def env_enabled() -> bool:
    """True when the runner marked this process as an agent invocation."""
    return str(os.environ.get(CONCISE_ENV, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def enabled(args, verb: str | None = None) -> bool:
    """True when this verb's explicit policy selects concise output.

    Each covered verb in :data:`VERB_POLICY` decides whether the runner's
    AGENTS_CONCISE default applies; a verb absent from the table has no concise
    output. ``--full`` and an explicit non-concise ``--format`` (for example
    ``--format table``) still restore the detailed output byte-for-byte.
    Callers that pass no verb at all (older generic helpers and parser tests)
    keep the historical AGENTS_CONCISE behaviour.
    """
    if getattr(args, "full", False):
        return False
    selected_verb = verb or getattr(args, "concise_verb", None)
    policy = policy_for(selected_verb)
    if selected_verb is not None and policy is None:
        return False
    explicit = bool(getattr(args, "concise", False)) or getattr(
        args, "format", None
    ) == "concise"
    if explicit:
        return True if policy is None else policy.concise
    fmt = getattr(args, "format", None)
    if fmt in {"table", "json", "prometheus"}:
        return False
    if policy is None:
        return env_enabled()
    return policy.env_default and env_enabled()


def record_call(
    verb: str,
    detailed_bytes: int | str,
    concise_bytes: int | str,
    *,
    args=None,
    conn=None,
    concise_mode: bool | None = None,
) -> dict:
    """Record one covered read call (SI-176) for metrics adoption/savings.

    The row is an audit event ``cli.read`` with the verb, whether concise output
    was emitted, both byte sizes and ``bytes_saved``. Telemetry is best-effort:
    a missing or read-only database never fails a read command.
    """
    used = enabled(args) if concise_mode is None and args is not None else bool(concise_mode)
    detailed = (
        len(detailed_bytes.encode("utf-8"))
        if isinstance(detailed_bytes, str)
        else int(detailed_bytes or 0)
    )
    compact = (
        len(concise_bytes.encode("utf-8"))
        if isinstance(concise_bytes, str)
        else int(concise_bytes or 0)
    )
    detail = {
        "verb": verb,
        "concise": used,
        "detailed_bytes": detailed,
        "concise_bytes": compact,
        "bytes_saved": max(0, detailed - compact) if used else 0,
    }
    try:
        from . import db

        if conn is not None:
            db.audit(conn, "cli", TELEMETRY_ACTION, verb, detail)
            conn.commit()
            return detail
        if not (
            getattr(args, "home", None)
            or os.environ.get("AGENTS_HOME")
            or os.environ.get("AGENTS_AGENT")
        ):
            return detail
        from .config import Settings

        settings = Settings.load(Path(args.home) if getattr(args, "home", None) else None)
        settings.ensure_dirs()
        fresh = db.connect(settings.db_path)
        try:
            db.init_db(fresh, fast=True)
            db.audit(fresh, "cli", TELEMETRY_ACTION, verb, detail)
            fresh.commit()
        finally:
            fresh.close()
    except Exception:
        pass
    return detail


def relpath(value, home=None) -> str:
    """Repo-relative path when under ``home``, otherwise just the basename."""
    if not value:
        return ""
    path = Path(str(value))
    if home is not None:
        try:
            return str(path.resolve().relative_to(Path(home).resolve()))
        except (ValueError, OSError):
            pass
    return path.name


def short(value, limit: int = 60) -> str:
    if not value:
        return ""
    text = " ".join(str(value).splitlines()).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def cell(value) -> str:
    """One table cell: no separators or newlines so a record stays one line."""
    if value is None:
        return ""
    return " ".join(str(value).splitlines()).strip().replace("|", "/")


def line(values) -> str:
    return "|".join(cell(value) for value in values)


def record(**fields) -> str:
    return " ".join(f"{key}={cell(value)}" for key, value in fields.items() if value not in (None, ""))


def hint(command: str) -> str:
    return f"{NEXT_PREFIX}{command}"


def table(rows: list[list[str]], headers: list[str]) -> str:
    """Aligned table used by the detailed (default) output."""
    if not rows:
        return "(empty)"
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(str(value)))
    lines = ["  ".join(str(header).ljust(widths[i]) for i, header in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(str(value).ljust(widths[i]) for i, value in enumerate(row)).rstrip())
    return "\n".join(lines)
