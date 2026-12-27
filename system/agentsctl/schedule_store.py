"""Schedule store for tick specs moved out of ``system/config/org.json``.

Track 3 phase 1 keeps schedules in their own JSON store next to the org config
(``system/config/schedules.json``) while preserving every existing spec field,
notably ``location`` (site scoping) and ``outside_window`` (pre-workday
catch-up). A host registry may still keep the legacy inline ``schedules`` list:
the sibling store wins when present and the inline list stays the fallback for
older configs, host overlays and tests.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import ConfigError

STORE_FILE = "schedules.json"
# Human directive 2026-12-20 (msg_17978021467096c23b5): the self-improvement
# tick runs every 15 minutes on the home site. Both the guard (``work
# has-work --backlog-idle``) and selfcheck doc-drift compare against this.
SELF_IMPROVEMENT_SCHEDULE = "sched_self_improvement"
SELF_IMPROVEMENT_EVERY = "15m"
SELF_IMPROVEMENT_EVERY_MINUTES = 15


class ScheduleSpec(TypedDict, total=False):
    """Typed schedule spec stored in ``system/config/schedules.json``."""

    id: str
    agent: str
    cron: str
    every: str
    tz: str
    enabled: bool
    type: str
    priority: str
    subject: str
    body: str
    guard: str
    acceptance_command: str
    project: str
    location: str
    outside_window: bool
    job: str
    note: str
    expects_reply: bool
    values: dict
    user_facing: bool


def store_path(org_config_path: Path | str) -> Path:
    """Path of the schedule store for an org config.

    ``AGENTS_SCHEDULES_CONFIG`` wins; otherwise the store is the sibling
    ``schedules.json`` of the effective org config. That keeps a host overlay
    (``AGENTS_ORG_CONFIG=~/.config/agents/org.office.json``) paired with its
    own ``~/.config/agents/schedules.json`` without a merge.
    """
    override = (os.environ.get("AGENTS_SCHEDULES_CONFIG") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path(org_config_path).with_name(STORE_FILE)


def validate_schedules(
    raw: object,
    agents: dict,
    path: Path | str,
    label: str = "schedules",
) -> list[dict]:
    """Validate a schedule list against the configured agents and cadence rules."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{path}: '{label}' must be a list")
    schedules: list[dict] = []
    for index, item in enumerate(raw):
        where = f"{label}[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{path}: {where} must be an object")
        agent_name = item.get("agent")
        if agent_name not in agents:
            raise ConfigError(
                f"{path}: {where}.agent {agent_name!r} is not a configured agent"
            )
        if not item.get("cron") and not item.get("every"):
            raise ConfigError(f"{path}: {where} needs 'cron' or 'every'")
        if item.get("guard") is not None and not isinstance(item.get("guard"), str):
            raise ConfigError(f"{path}: {where}.guard must be a shell command string")
        if item.get("acceptance_command") is not None and not isinstance(
            item.get("acceptance_command"), str
        ):
            raise ConfigError(
                f"{path}: {where}.acceptance_command must be a shell command string"
            )
        timezone_name = item.get("tz")
        if timezone_name is not None:
            if not isinstance(timezone_name, str) or not timezone_name.strip():
                raise ConfigError(f"{path}: {where}.tz must be an IANA timezone name")
            try:
                ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ConfigError(
                    f"{path}: {where}.tz {timezone_name!r} is not a known timezone"
                ) from exc
        schedule = dict(item)
        schedule.setdefault("enabled", True)
        schedule.setdefault("type", "task")
        schedule.setdefault("priority", "normal")
        schedules.append(schedule)
    return schedules


def parse_store(data: object, agents: dict, path: Path | str) -> list[dict]:
    """Parse a schedule store document: a list or ``{"schedules": [...]}``."""
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        raw = data.get("schedules")
        if raw is None:
            raw = []
    else:
        raise ConfigError(
            f"{path}: schedule store must be a list or an object with 'schedules'"
        )
    return validate_schedules(raw, agents, path, "schedules")


def load_store(path: Path | str, agents: dict) -> list[dict] | None:
    """Load a schedule store file; ``None`` when the file does not exist."""
    path = Path(path)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read schedule store: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    return parse_store(data, agents, path)


def load_schedules(
    org_path: Path | str,
    data: dict,
    agents: dict,
) -> tuple[list[dict], Path, str]:
    """Load schedules for an org config: store first, legacy inline fallback.

    Returns ``(schedules, source_path, source)`` where ``source`` is ``store``
    or ``inline``.
    """
    store = store_path(org_path)
    from_store = load_store(store, agents)
    if from_store is not None:
        return from_store, store, "store"
    inline = data.get("schedules") or []
    return (
        validate_schedules(inline, agents, org_path, "schedules"),
        Path(org_path),
        "inline",
    )


def load_raw_schedules(org_config_path: Path | str) -> list[dict]:
    """Read schedule specs for read-only checks that do not load the org.

    Used by ``selfcheck`` doc-drift and the ``run-start`` hook: prefers the
    store (or legacy inline block) without validating agents or cadence so a
    malformed store cannot crash a health probe. Missing/broken files yield [].
    """
    org_path = Path(org_config_path)
    store = store_path(org_path)
    for path in (store, org_path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if path == store:
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if isinstance(data, dict) and isinstance(data.get("schedules"), list):
                return [item for item in data["schedules"] if isinstance(item, dict)]
            continue
        if isinstance(data, dict) and isinstance(data.get("schedules"), list):
            return [item for item in data["schedules"] if isinstance(item, dict)]
    return []


def every_minutes(value: object) -> int | None:
    """Minutes in an ``every`` spec (``30s``, ``15m``, ``2h``, ``1d``), or None."""
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(value or ""), re.IGNORECASE)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    factor = {"s": 1 / 60, "m": 1, "h": 60, "d": 1440}[unit]
    minutes = amount * factor
    return int(minutes) if float(minutes).is_integer() else None


def find_raw_schedule(org_config_path: Path | str, schedule_id: str) -> dict | None:
    """The raw schedule spec with ``id == schedule_id``, or ``None``."""
    for schedule in load_raw_schedules(org_config_path):
        if schedule.get("id") == schedule_id:
            return schedule
    return None


def self_improvement_cadence_problems(org_config_path: Path | str) -> list[str]:
    """Why ``sched_self_improvement`` is not enabled at the 15m cadence."""
    schedule = find_raw_schedule(org_config_path, SELF_IMPROVEMENT_SCHEDULE)
    source = store_path(org_config_path)
    if schedule is None:
        return [f"no {SELF_IMPROVEMENT_SCHEDULE} schedule in {source}"]
    problems: list[str] = []
    if schedule.get("enabled") is False:
        problems.append(f"{SELF_IMPROVEMENT_SCHEDULE} is disabled in {source}")
    if schedule.get("cron"):
        problems.append(
            f"{SELF_IMPROVEMENT_SCHEDULE} uses cron {schedule.get('cron')!r}, "
            f"expected every={SELF_IMPROVEMENT_EVERY}"
        )
        return problems
    every = schedule.get("every")
    minutes = every_minutes(every)
    if minutes is None:
        problems.append(
            f"{SELF_IMPROVEMENT_SCHEDULE} every={every!r}, "
            f"expected {SELF_IMPROVEMENT_EVERY}"
        )
    elif minutes != SELF_IMPROVEMENT_EVERY_MINUTES:
        problems.append(
            f"{SELF_IMPROVEMENT_SCHEDULE} every={every!s}, "
            f"expected {SELF_IMPROVEMENT_EVERY}"
        )
    return problems
