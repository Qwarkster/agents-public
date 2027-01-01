"""Default-off router flag for the metrics v2 switch (Track 3 phase 5).

``AGENTS_METRICS_V2`` selects which metrics reader answers ``metrics`` in the
CLI and ``/api/metrics`` / ``/metrics`` in the web panel:

* unset/``off`` (default): the legacy reader in :mod:`agentsctl.metrics`
  answers unchanged; the temp views and v2 snapshot are not installed or called.
* ``shadow``: both compute, the legacy snapshot is returned unchanged, and one
  keys-and-hashes-only comparison row is appended to
  ``runtime/usage/shadow/metrics_v2.jsonl`` (window, digests, byte sizes,
  changed block names, matched bool and exception class - never metric values,
  subjects or message bodies), so a host-day shadow can compare without
  flipping behaviour.
* ``on``: the v2 snapshot over the SQL views in
  :mod:`agentsctl.metrics_views` answers; a v2 exception falls back to legacy
  and appends one bounded ``router_fallback`` line to
  ``runtime/usage/shadow/router_fallback.jsonl``.

The router is the only place the flag is read; no ``org.json`` key is added and
the legacy metrics module stays in the tree until a later retire PR.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import metrics, metrics_v2, shadow

ENV_FLAG = "AGENTS_METRICS_V2"
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
STAGE = shadow.STAGE_METRICS_V2
_OFF_VALUES = frozenset({"", "off", "false", "0", "no"})
_SHADOW_VALUES = frozenset({"shadow", "audit", "warn", "warning"})
_ON_VALUES = frozenset({"on", "true", "1", "yes", "enforce"})


def flag_mode(env: dict | None = None) -> str:
    """Normalized router mode; unknown or unset values default to off."""
    source = os.environ if env is None else env
    raw = str(source.get(ENV_FLAG) or "").strip().lower()
    if raw in _OFF_VALUES:
        return MODE_OFF
    if raw in _SHADOW_VALUES:
        return MODE_SHADOW
    if raw in _ON_VALUES:
        return MODE_ON
    return MODE_OFF


def _stable(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _changed_blocks(legacy: dict | None, candidate: dict | None) -> list[str]:
    if not isinstance(legacy, dict) or not isinstance(candidate, dict):
        return []
    changed = []
    for name in sorted(set(legacy) | set(candidate)):
        if name not in legacy or name not in candidate:
            changed.append(str(name))
        elif _stable(legacy[name]) != _stable(candidate[name]):
            changed.append(str(name))
    return changed


def shadow_record(
    *,
    legacy: dict | None,
    candidate: dict | None,
    error: str = "",
    window_days=None,
) -> dict:
    """Build one keys-and-hashes-only comparison row for the shadow log."""
    legacy_text = _stable(legacy) if isinstance(legacy, dict) else ""
    candidate_text = _stable(candidate) if isinstance(candidate, dict) else ""
    record = {
        "window_days": window_days,
        "legacy_sha256": _sha256(legacy_text) if isinstance(legacy, dict) else "",
        "v2_sha256": _sha256(candidate_text) if isinstance(candidate, dict) else "",
        "legacy_bytes": len(legacy_text.encode("utf-8")),
        "v2_bytes": len(candidate_text.encode("utf-8")),
        "changed_blocks": _changed_blocks(legacy, candidate),
        "matched": not error and isinstance(legacy, dict) and legacy == candidate,
    }
    if error:
        record["error"] = error
    return record


def decide(
    legacy_call,
    candidate_call,
    *,
    home: Path | str | None = None,
    env: dict | None = None,
    window_days=None,
):
    """Route one metrics read according to the default-off flag."""
    mode = flag_mode(env)
    if mode == MODE_OFF:
        return legacy_call()
    if mode == MODE_ON:
        try:
            return candidate_call()
        except Exception as exc:
            shadow.record_router_fallback(
                home,
                router="metrics",
                shadow_stage=STAGE,
                error=type(exc).__name__,
            )
            return legacy_call()
    legacy = legacy_call()
    error = ""
    candidate = None
    try:
        candidate = candidate_call()
    except Exception as exc:  # shadow never changes the delivered payload
        error = type(exc).__name__
    record = shadow_record(
        legacy=legacy if isinstance(legacy, dict) else None,
        candidate=candidate if isinstance(candidate, dict) else None,
        error=error,
        window_days=window_days,
    )
    if home is not None:
        shadow.write_record(Path(home), STAGE, record)
    return legacy


def snapshot(
    conn,
    *,
    home: Path | str | None = None,
    env: dict | None = None,
    **kwargs,
):
    """Route ``metrics.snapshot`` through legacy or the SQL-view v2 reader."""
    return decide(
        lambda: metrics.snapshot(conn, **kwargs),
        lambda: metrics_v2.snapshot(conn, **kwargs),
        home=home,
        env=env,
        window_days=kwargs.get("days"),
    )
