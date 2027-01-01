"""Gate-day canary quarter-hour slot guard (Track 4 pre-gate).

The 2027-01-01 gate is zero-slack on the metrics_v2 canary: the 15m shadow
producer dispatches at :00:19 (row ~:24/:25) and the panel producer at :01:24
(row ~:25), so a restart, update, merge or deploy inside the guarded windows
around each quarter-hour can erase a slot. The guarded windows are the 30s
before through 2m after each quarter-hour (UTC)::

    :59:30..:02:00   :14:30..:17:00   :29:30..:32:00   :44:30..:47:00

The guard is active only while the canary window is pre-close
(2026-12-25T13:04:05Z through 2027-01-01T13:04:05Z) and is inert afterwards,
so it is behaviour-scoped to the gate period. It is a pure clock helper: no
config, flag or state is changed.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

CANARY_WINDOW_START = "2026-12-25T13:04:05Z"
CANARY_WINDOW_END = "2027-01-01T13:04:05Z"
WINDOW_PERIOD = timedelta(minutes=15)
WINDOW_BEFORE = timedelta(seconds=30)
WINDOW_AFTER = timedelta(seconds=120)


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(str(text).strip().replace("Z", "+00:00")).astimezone(
        timezone.utc
    )


_START = _parse(CANARY_WINDOW_START)
_END = _parse(CANARY_WINDOW_END)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utcnow() -> datetime:
    """Current UTC time, or an explicit test/probe override via env."""
    override = (os.environ.get("AGENTS_CANARY_SLOT_NOW") or "").strip()
    if override:
        return _parse(override)
    return datetime.now(timezone.utc)


def as_utc(now: datetime | str | None = None) -> datetime:
    if now is None:
        return utcnow()
    if isinstance(now, str):
        return _parse(now)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def pre_close(now: datetime | str | None = None) -> bool:
    """True while the canary window is still running (gate pre-close)."""
    t = as_utc(now)
    return _START <= t < _END


def _quarter_floor(t: datetime) -> datetime:
    return t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)


def guarded_window_at(now: datetime | str | None = None) -> tuple[datetime, datetime] | None:
    """The guarded window containing ``now``, or None."""
    t = as_utc(now)
    if not pre_close(t):
        return None
    q = _quarter_floor(t)
    for base in (q, q + WINDOW_PERIOD):
        start = base - WINDOW_BEFORE
        end = base + WINDOW_AFTER
        if start <= t <= end:
            return start, end
    return None


def in_guarded_window(now: datetime | str | None = None) -> bool:
    return guarded_window_at(now) is not None


def next_guarded_window(
    now: datetime | str | None = None,
) -> tuple[datetime, datetime] | None:
    """The current or next guarded window clipped to the active period."""
    t = as_utc(now)
    if not pre_close(t):
        return None
    q = _quarter_floor(t)
    base = q - WINDOW_PERIOD
    for _ in range(8):
        start = base - WINDOW_BEFORE
        end = base + WINDOW_AFTER
        if end >= t and start < _END and end > _START:
            return start, end
        base += WINDOW_PERIOD
    return None


def operation_overlap(
    now: datetime | str | None = None, span_seconds: float = 0.0
) -> tuple[datetime, datetime] | None:
    """The guarded window overlapped by an operation running ``span_seconds``.

    Returns None when the gate is already closed or ``[now, now + span]``
    touches no guarded window, so the operation is safe to start.
    """
    t = as_utc(now)
    if not pre_close(t):
        return None
    end_at = t + timedelta(seconds=max(0.0, float(span_seconds)))
    base = _quarter_floor(t) - WINDOW_PERIOD
    for _ in range(16):
        start = base - WINDOW_BEFORE
        end = base + WINDOW_AFTER
        if start <= end_at and end >= t and start < _END and end > _START:
            return start, end
        if start > end_at:
            break
        base += WINDOW_PERIOD
    return None


def operation_safe(
    now: datetime | str | None = None, *, span_seconds: float = 0.0
) -> bool:
    return operation_overlap(now, span_seconds) is None


def describe(now: datetime | str | None = None) -> dict:
    t = as_utc(now)
    current = guarded_window_at(t)
    upcoming = next_guarded_window(t)
    return {
        "now": iso(t),
        "active": pre_close(t),
        "in_guarded_window": current is not None,
        "window_start": iso(current[0]) if current else None,
        "window_end": iso(current[1]) if current else None,
        "next_window_start": iso(upcoming[0]) if upcoming else None,
        "next_window_end": iso(upcoming[1]) if upcoming else None,
        "canary_window_start": CANARY_WINDOW_START,
        "gate_pre_close_end": CANARY_WINDOW_END,
        "period_seconds": int(WINDOW_PERIOD.total_seconds()),
        "before_seconds": int(WINDOW_BEFORE.total_seconds()),
        "after_seconds": int(WINDOW_AFTER.total_seconds()),
    }
