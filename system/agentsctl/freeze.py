"""Rewrite-phase freeze: a deliberate pause on new SI rows and org.json keys.

Option C (human ``msg_17979008016207e7298``) is an incremental rebuild behind a
behaviour contract. Track 0 freezes *new* work while the contract is written:

* new ``org/SELF-IMPROVEMENT.md`` rows are paused (``backlog add`` refuses
  them, the tick dispatches a rewrite slice instead of a feature row);
* the 3 ``in_progress`` rows finish under their own owners;
* new top-level ``system/config/org.json`` keys are refused (``config audit``
  reports them and exits 1) until they are classified.

The freeze is **not** a correction for runaway behaviour. The self-improvement
cadence was human-requested (2026-12-15 hourly, 2026-12-20 every 15m with 25
ready rows, 2026-12-21 depth 3) and resumes at that cadence in Track 4.

The decision lives in ``shared/memory/facts.md`` as the
``rewrite.option-c-scope-and-freeze-2026-12-22`` fact. The machine-readable
state fact ``rewrite.freeze`` (``active=true|false; decision=...; since=...;
mode=rewrite-slices; resume=Track 4``) overrides it when present, so Track 4
lifts the pause by recording ``active=false`` instead of deleting the decision.
With no state fact, the decision fact means the freeze is active and an absent
fact keeps the pre-freeze behaviour. The tick and the guard read the same
facts from the org home instead of a hard-coded flag.
"""

from __future__ import annotations

import re
from pathlib import Path

FACT_KEY = "rewrite.option-c-scope-and-freeze-2026-12-22"
STATE_KEY = "rewrite.freeze"
FACTS_RELPATH = Path("shared") / "memory" / "facts.md"
_FACT_LINE_RE = re.compile(r"^-\s*\[[0-9-]+\]\s*(.+?)\s+—\s+(.*)$")
_FROM_RE = re.compile(r"\s+\(from\s+[^)]*\)\s*$")
_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0"}


class FreezeError(ValueError):
    """The recorded freeze state cannot be read safely."""


def facts_path(home: Path) -> Path:
    return Path(home) / FACTS_RELPATH


def _fact_value(text: str, key: str) -> str | None:
    """Return the newest (last) value recorded for ``key``.

    ``memory write`` appends a new fact line instead of replacing the old one
    and ``memory garden`` compaction keeps the newest line per key, so a
    duplicate key resolves last-wins here too. First-match would keep the
    stale ``active=true`` line after a lift appends ``active=false``.
    """
    value: str | None = None
    for line in text.splitlines():
        match = _FACT_LINE_RE.match(line.strip())
        if not match or match.group(1).strip() != key:
            continue
        value = _FROM_RE.sub("", match.group(2)).strip()
    return value


def parse_state(value: str) -> dict:
    """Parse the ``rewrite.freeze`` state fact (``key=value; ...``)."""
    fields: dict[str, str] = {}
    for part in (value or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise FreezeError(f"{STATE_KEY} has a field without '=': {part!r}")
        name, raw = part.split("=", 1)
        fields[name.strip().lower()] = raw.strip().strip("`\"'")
    raw_active = fields.get("active")
    if raw_active is None:
        raise FreezeError(f"{STATE_KEY} must declare active=true or active=false")
    flag = raw_active.strip().lower()
    if flag in _TRUE:
        active = True
    elif flag in _FALSE:
        active = False
    else:
        raise FreezeError(f"{STATE_KEY} active must be true or false, got {raw_active!r}")
    return {
        "active": active,
        "decision": fields.get("decision") or FACT_KEY,
        "since": fields.get("since") or "",
        "mode": fields.get("mode") or "rewrite-slices",
        "resume": fields.get("resume") or "Track 4",
        "source": "state",
    }


def read(home: Path | None) -> dict:
    """Return the recorded freeze state for ``home``.

    The explicit ``rewrite.freeze`` state fact wins; otherwise the decision
    fact means active, and an absent or unreadable file means inactive.
    """
    inactive = {
        "active": False,
        "decision": FACT_KEY,
        "since": "",
        "mode": "rewrite-slices",
        "resume": "Track 4",
        "source": "absent",
    }
    if home is None:
        return inactive
    try:
        text = facts_path(home).read_text(encoding="utf-8")
    except OSError:
        return inactive
    state = _fact_value(text, STATE_KEY)
    if state is not None:
        return parse_state(state)
    if _fact_value(text, FACT_KEY) is not None:
        return {
            "active": True,
            "decision": FACT_KEY,
            "since": "2026-12-22",
            "mode": "rewrite-slices",
            "resume": "Track 4",
            "source": "decision",
        }
    return inactive


def active(home: Path | None) -> bool:
    """True while the option C rewrite-phase freeze is active for ``home``."""
    return bool(read(home)["active"])


def reason(home: Path | None) -> str:
    """One-line explanation for a refused write, or empty when not frozen."""
    if not active(home):
        return ""
    return (
        "rewrite-phase freeze is active (option C, msg_17979008016207e7298): "
        "new SI rows and new org.json keys are paused while the behaviour "
        "contract is written; the 3 in_progress rows finish under their "
        "owners and the parked pending rows are Track 3 rewrite slices "
        "dispatched by the SI tick. This is a deliberate rewrite-phase "
        "pause, not a runaway correction, and the loop resumes at the "
        "human-requested 15m/depth-3 cadence in Track 4."
    )


def backlog_add_refusal(home: Path | None, *, allow: bool = False) -> str:
    """Why ``backlog add`` is refused, or empty when it may append."""
    if allow:
        return ""
    return reason(home)


def unread_org_keys(config: dict, classified: set[str] | None = None) -> list[str]:
    """Top-level org.json keys the audit does not classify, in file order."""
    if classified is None:
        from . import backlog

        classified = set(backlog.ORG_CONFIG_CONSUMERS) | set(
            backlog.ORG_CONFIG_LOCAL_OVERRIDES
        )
    return [key for key in config if key not in classified]
