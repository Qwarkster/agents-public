"""Low Power manual cap: operator-chosen concurrency percentage.

State is one small JSON file in the runtime dir (``low_power.json``), so a
scheduler restart keeps the operator's choice. The setting is manual only:

``100``  normal cap (``settings.max_parallel``)
``50``   half the normal cap
``25``   a quarter of the normal cap

The percentage is applied with floor division and clamped to at least one slot,
so it never exceeds the normal cap and never reaches zero. Nothing engages
automatically at a peak-window boundary and no choice re-arms later: there is
no auto mode and ``spend.peak_window`` is not consulted here. In particular a
provider whose ``peak_window.relevant`` is false still honours the manual
percentage exactly as selected (no silent enable, no silent disable).

Legacy state files that only carry ``mode`` load as the configured default
(100 unless ``sendwork.low_power.percentage`` says otherwise), so an old
``off`` override becomes the normal 100% cap.

The panel reads the block on ``GET /api/metrics`` under ``cost.low_power`` and
writes ``POST /api/low-power {"percentage": 100|50|25}``. ``"50%"`` strings
and a numeric ``mode`` field are accepted as aliases; the removed
``auto``/``on``/``off`` words are rejected.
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


def default_percentage(org=None) -> int:
    raw = getattr(org, "sendwork", None) if org is not None else None
    block = raw.get("low_power") if isinstance(raw, dict) else None
    if isinstance(block, dict):
        pct = block.get("percentage")
        if isinstance(pct, int) and not isinstance(pct, bool) and pct in PERCENTAGES:
            return pct
    return DEFAULT_PERCENTAGE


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


def state_path(settings) -> Path:
    return Path(settings.runtime_dir) / _STATE_NAME


def _load(settings, default_percentage: int = DEFAULT_PERCENTAGE) -> dict:
    fallback = normalize_percentage(default_percentage)
    try:
        raw = json.loads(state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"percentage": fallback}
    if not isinstance(raw, dict):
        return {"percentage": fallback}
    try:
        percentage = normalize_percentage(raw.get("percentage"))
    except ValueError:
        # Absent, invalid or legacy mode-only files (auto/on/off) reset safely
        # to the configured default instead of re-arming on a later peak.
        percentage = fallback
    return {"percentage": percentage}


def _save(settings, state: dict) -> None:
    path = state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _window(peak_window):
    if peak_window is not None:
        return peak_window
    from . import metrics

    return metrics._effective_peak_window()


def status(settings, peak_window=None, now: datetime | None = None,
           enabled: bool = True, default_percentage: int = DEFAULT_PERCENTAGE) -> dict:
    """Machine-readable manual percentage and effective cap.

    ``peak_window`` and ``now`` are accepted for call-site compatibility and
    deliberately ignored: no window boundary changes the cap.
    """
    fallback = normalize_percentage(default_percentage)
    normal_cap = max(1, int(settings.max_parallel))
    if not enabled:
        return {
            "enabled": False,
            "mode": MODE,
            "percentage": fallback,
            "percentages": list(PERCENTAGES),
            "engaged": False,
            "cap": normal_cap,
            "normal_cap": normal_cap,
            "next_arm_utc": None,
            "endpoint": ENDPOINT,
        }
    percentage = _load(settings, fallback)["percentage"]
    cap = min(normal_cap, max(1, (normal_cap * percentage) // 100))
    return {
        "enabled": True,
        "mode": MODE,
        "percentage": percentage,
        "percentages": list(PERCENTAGES),
        "engaged": cap < normal_cap,
        "cap": cap,
        "normal_cap": normal_cap,
        "next_arm_utc": None,
        "endpoint": ENDPOINT,
    }


def set_percentage(settings, percentage, peak_window=None, now: datetime | None = None,
                    enabled: bool = True,
                    default_percentage: int = DEFAULT_PERCENTAGE) -> dict:
    if not enabled:
        raise ValueError("low power is disabled in org config")
    value = normalize_percentage(percentage)
    _save(settings, {"percentage": value})
    return status(settings, peak_window, now=now, enabled=enabled,
                  default_percentage=default_percentage)


def set_mode(settings, percentage, peak_window=None, now: datetime | None = None,
             enabled: bool = True,
             default_percentage: int = DEFAULT_PERCENTAGE) -> dict:
    """Legacy name for :func:`set_percentage`; auto/on/off words are rejected."""
    return set_percentage(settings, percentage, peak_window, now=now, enabled=enabled,
                          default_percentage=default_percentage)


def effective_cap(settings, peak_window=None, now: datetime | None = None,
                  enabled: bool = True,
                  default_percentage: int = DEFAULT_PERCENTAGE) -> int:
    """Current dispatch cap, used by the supervisor's slot gate each tick."""
    return int(status(settings, peak_window, now=now, enabled=enabled,
                      default_percentage=default_percentage)["cap"])
