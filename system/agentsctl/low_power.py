"""Low Power manual cap: operator-chosen active agent count.

State is one small JSON file in the runtime dir (``low_power.json``), so a
scheduler restart keeps the operator's choice:

    {"agents": N}

``N`` is an integer from ``0`` to the normal cap (``settings.max_parallel``).
``0`` means the control is effectively off: the dispatch cap is zero, so
queued work holds until the operator raises the count. Nothing engages
automatically at a peak-window boundary and no choice re-arms later: there is
no auto mode and ``spend.peak_window`` is not consulted here. In particular a
provider whose ``peak_window.relevant`` is false still honours the manual
count exactly as selected (no silent enable, no silent disable).

Legacy percentage state (``{"percentage": 50}``) and POST bodies
(``{"percentage": 100|50|25}``) remain accepted: they map to absolute agent
counts at the current normal cap using floor division clamped to at least one
slot, so old state files and callers keep their old caps. Legacy state files
that only carry ``mode`` load as the configured default.

The panel reads the block on ``GET /api/metrics`` under ``cost.low_power`` and
writes ``POST /api/low-power {"agents": N}``. ``agents`` is an integer (not a
bool or float) in ``0..max_agents``; anything else is rejected.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from . import db

PERCENTAGES = (100, 50, 25)
DEFAULT_PERCENTAGE = 100
MODE = "manual"
ENDPOINT = "/api/low-power"
_STATE_NAME = "low_power.json"
_GATE_ENV = "AGENTS_LOW_POWER"


def enabled(org=None) -> bool:
    """Feature gate: off unless ``sendwork.low_power.enabled`` (or env) says on.

    Absent gate means the backend is inert: the normal cap applies, the panel
    hides the control and POST /api/low-power answers 400 instead of writing
    state.
    """
    raw = getattr(org, "sendwork", None) if org is not None else None
    if isinstance(raw, dict):
        block = raw.get("low_power")
        if isinstance(block, dict) and block.get("enabled") is True:
            return True
    return (os.environ.get(_GATE_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def _low_power_block(org) -> dict | None:
    raw = getattr(org, "sendwork", None) if org is not None else None
    if isinstance(raw, dict):
        block = raw.get("low_power")
        if isinstance(block, dict):
            return block
    return None


def default_percentage(org=None) -> int:
    block = _low_power_block(org)
    if block is not None:
        pct = block.get("percentage")
        if isinstance(pct, int) and not isinstance(pct, bool) and pct in PERCENTAGES:
            return pct
    return DEFAULT_PERCENTAGE


def default_agents(org=None, max_parallel: int | None = None) -> int | None:
    """Configured absolute default (``sendwork.low_power.agents``), if any.

    Values above the normal cap are clamped to ``max_parallel``. Returns None
    when the config carries no ``agents`` key so callers fall back to the
    legacy percentage default.
    """
    block = _low_power_block(org)
    if block is not None:
        agents = block.get("agents")
        if isinstance(agents, int) and not isinstance(agents, bool) and agents >= 0:
            if max_parallel is None:
                return agents
            return max(0, min(int(max_parallel), agents))
    return None


def normalize_percentage(value) -> int:
    """Validate a manual percentage (100, 50 or 25); ``"50%"`` is accepted."""
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            text = text[:-1].strip()
        try:
            value = int(text)
        except ValueError:
            value = None
    if isinstance(value, bool) or not isinstance(value, int) or value not in PERCENTAGES:
        allowed = ", ".join(str(p) for p in PERCENTAGES)
        raise ValueError(f"percentage must be one of {allowed}")
    return value


def normalize_agents(value, max_agents: int) -> int:
    """Validate an active-agent count: strict integer in ``0..max_agents``."""
    if (isinstance(value, bool) or not isinstance(value, int)
            or value < 0 or value > max_agents):
        raise ValueError(f"agents must be an integer between 0 and {max_agents}")
    return value


def legacy_cap_from_percentage(normal_cap: int, percentage: int) -> int:
    """Map a legacy percentage to absolute agents at the current normal cap."""
    normal_cap = max(1, int(normal_cap))
    percentage = normalize_percentage(percentage)
    return min(normal_cap, max(1, (normal_cap * percentage) // 100))


def state_path(settings) -> Path:
    return Path(settings.runtime_dir) / _STATE_NAME


def _load(settings, fallback_agents: int, max_agents: int) -> dict:
    fallback = max(0, min(int(max_agents), int(fallback_agents)))
    try:
        raw = json.loads(state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"agents": fallback}
    if not isinstance(raw, dict):
        return {"agents": fallback}
    if "agents" in raw:
        agents = raw.get("agents")
        if (not isinstance(agents, bool) and isinstance(agents, int)
                and agents >= 0):
            return {"agents": min(int(max_agents), agents)}
        return {"agents": fallback}
    try:
        percentage = normalize_percentage(raw.get("percentage"))
    except ValueError:
        # Absent, invalid or legacy mode-only files (auto/on/off) reset safely
        # to the configured default instead of re-arming on a later peak.
        return {"agents": fallback}
    return {"agents": legacy_cap_from_percentage(max_agents, percentage)}


def _save(settings, state: dict) -> None:
    path = state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _window(peak_window):
    if peak_window is not None:
        return peak_window
    from . import metrics_shared

    return metrics_shared._effective_peak_window()


def _legacy_percentage(agents: int, normal_cap: int) -> int:
    if normal_cap <= 0:
        return 0
    if agents >= normal_cap:
        return 100
    if agents <= 0:
        return 0
    return round(100 * agents / normal_cap)


def _normal_cap(settings) -> int:
    return max(1, int(settings.max_parallel))


def _fallback_agents(settings, default_percentage: int, default_agents: int | None) -> int:
    normal_cap = _normal_cap(settings)
    if default_agents is not None:
        return max(0, min(normal_cap, int(default_agents)))
    return legacy_cap_from_percentage(normal_cap, default_percentage)


def status(settings, peak_window=None, now: datetime | None = None,
           enabled: bool = True, default_percentage: int = DEFAULT_PERCENTAGE,
           default_agents: int | None = None) -> dict:
    """Machine-readable active-agent count and effective cap.

    ``peak_window`` and ``now`` are accepted for call-site compatibility and
    deliberately ignored: no window boundary changes the cap. The legacy
    ``percentage``/``percentages``/``normal_cap`` fields stay populated for
    older clients; ``agents``/``max_agents``/``cap`` are authoritative.
    """
    normal_cap = _normal_cap(settings)
    if not enabled:
        agents = normal_cap
    else:
        fallback = _fallback_agents(settings, default_percentage, default_agents)
        agents = _load(settings, fallback, normal_cap)["agents"]
    return {
        "enabled": bool(enabled),
        "mode": MODE,
        "agents": agents,
        "max_agents": normal_cap,
        "cap": agents,
        "engaged": agents < normal_cap,
        "percentage": _legacy_percentage(agents, normal_cap),
        "percentages": list(PERCENTAGES),
        "normal_cap": normal_cap,
        "next_arm_utc": None,
        "endpoint": ENDPOINT,
    }


def set_agents(settings, agents, peak_window=None, now: datetime | None = None,
               enabled: bool = True, default_percentage: int = DEFAULT_PERCENTAGE,
               default_agents: int | None = None) -> dict:
    """Set the active-agent count (0..max_parallel) and persist ``{"agents": N}``."""
    if not enabled:
        raise ValueError("low power is disabled in org config")
    value = normalize_agents(agents, _normal_cap(settings))
    _save(settings, {"agents": value})
    return status(settings, peak_window, now=now, enabled=enabled,
                  default_percentage=default_percentage,
                  default_agents=default_agents)


def set_percentage(settings, percentage, peak_window=None, now: datetime | None = None,
                   enabled: bool = True,
                   default_percentage: int = DEFAULT_PERCENTAGE,
                   default_agents: int | None = None) -> dict:
    """Legacy percentage setter: maps 100/50/25 to absolute agents at current cap."""
    if not enabled:
        raise ValueError("low power is disabled in org config")
    pct = normalize_percentage(percentage)
    normal_cap = _normal_cap(settings)
    _save(settings, {"agents": legacy_cap_from_percentage(normal_cap, pct)})
    return status(settings, peak_window, now=now, enabled=enabled,
                  default_percentage=default_percentage,
                  default_agents=default_agents)


def set_mode(settings, percentage, peak_window=None, now: datetime | None = None,
             enabled: bool = True,
             default_percentage: int = DEFAULT_PERCENTAGE,
             default_agents: int | None = None) -> dict:
    """Legacy name for :func:`set_percentage`; auto/on/off words are rejected."""
    return set_percentage(settings, percentage, peak_window, now=now, enabled=enabled,
                          default_percentage=default_percentage,
                          default_agents=default_agents)


def effective_cap(settings, peak_window=None, now: datetime | None = None,
                  enabled: bool = True,
                  default_percentage: int = DEFAULT_PERCENTAGE,
                  default_agents: int | None = None) -> int:
    """Current dispatch cap, used by the supervisor's slot gate each tick.

    Returns ``0`` when the operator selected zero active agents; the
    supervisor's slot gate then stops dispatch until the count is raised.
    """
    return int(status(settings, peak_window, now=now, enabled=enabled,
                      default_percentage=default_percentage,
                      default_agents=default_agents)["cap"])
