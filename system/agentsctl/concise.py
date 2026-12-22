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
from pathlib import Path

NEXT_PREFIX = "next: "
CONCISE_ENV = "AGENTS_CONCISE"
TELEMETRY_ACTION = "cli.read"


def add_flag(parser, help_text: str | None = None) -> None:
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


def enabled(args) -> bool:
    """True when concise output is requested by flag, format or agent default.

    ``--full`` and an explicit non-concise ``--format`` (for example
    ``--format table``) restore the detailed output byte-for-byte. The
    AGENTS_CONCISE default is only set by the runner, so human invocations keep
    their existing default output.
    """
    if getattr(args, "full", False):
        return False
    if getattr(args, "concise", False) or getattr(args, "format", None) == "concise":
        return True
    fmt = getattr(args, "format", None)
    if fmt in {"table", "json", "prometheus"}:
        return False
    return env_enabled()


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
