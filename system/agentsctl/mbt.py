"""MBT — a fixed display zone at UTC-05:00 labelled MBT, no DST.

This is deliberately not civil Manitoba standard time: Manitoba standard time
is UTC-06:00 (CST) and UTC-05:00 is CDT. The label is a presentation
convention, not a civil zone identity.

Human-facing renderers use this module. Stored and contract timestamps stay
UTC ISO-8601; only the presentation layer shifts. Pure arithmetic: no
zoneinfo, no host TZ detection, no DST rules.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

MBT_LABEL = "MBT"
# Fixed offset chosen to match the human's wall clock, which follows the
# -05:00 convention year-round; civil Manitoba standard time would be -06:00.
MBT_OFFSET = timedelta(hours=-5)
_MBT_TZ = timezone(MBT_OFFSET)


def _as_mbt(value) -> datetime | None:
    """Parse a UTC ISO-8601 string or datetime and shift it to fixed UTC-5.

    -5 (not Manitoba's civil -6) keeps output on the human wall clock.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_MBT_TZ)


def mbt_stamp(value) -> str:
    """Return 'YYYY-MM-DD HH:MM MBT' for a UTC ISO-8601 string or datetime."""
    parsed = _as_mbt(value)
    return "" if parsed is None else parsed.strftime("%Y-%m-%d %H:%M ") + MBT_LABEL


def mbt_day(value) -> str:
    """Return the MBT calendar date 'YYYY-MM-DD'."""
    parsed = _as_mbt(value)
    return "" if parsed is None else parsed.strftime("%Y-%m-%d")


def mbt_short(value) -> str:
    """Return a compact 'MM-DD HH:MM MBT' for narrow table columns."""
    parsed = _as_mbt(value)
    return "" if parsed is None else parsed.strftime("%m-%d %H:%M ") + MBT_LABEL


# Fixed UTC offsets for the zone names the org config stores. Anything else is
# treated as the org's fixed UTC-5 operating offset: config tz values are
# contract data and must round-trip, but the human clock is always MBT.
_FIXED_SOURCE_OFFSETS = {
    "utc": timedelta(0),
    "etc/utc": timedelta(0),
    "gmt": timedelta(0),
    "z": timedelta(0),
}


def source_offset(source_tz) -> timedelta:
    """Fixed UTC offset assumed for a stored config zone name (no tzdata)."""
    return _FIXED_SOURCE_OFFSETS.get(str(source_tz or "").strip().lower(), MBT_OFFSET)


def mbt_clock(hhmm, source_tz=None) -> str:
    """Render an 'HH:MM' wall clock stored in ``source_tz`` on the MBT clock."""
    text = str(hhmm or "").strip()
    try:
        hour, minute = (int(part) for part in text.split(":", 1))
        base = datetime(2000, 1, 1, hour, minute)
    except (TypeError, ValueError):
        return text
    return (base - source_offset(source_tz) + MBT_OFFSET).strftime("%H:%M")


def mbt_window(start, end, source_tz=None) -> str:
    """Render a stored start-end window as 'HH:MM-HH:MM MBT'."""
    return f"{mbt_clock(start, source_tz)}-{mbt_clock(end, source_tz)} {MBT_LABEL}"


_WEEKDAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEKDAY_INDEX = {label.lower(): index for index, label in enumerate(_WEEKDAY_LABELS)}


def mbt_day_shift(start, source_tz=None) -> int:
    """Whole days a stored 'HH:MM' start moves when rendered on the MBT clock.

    Same arithmetic as ``mbt_clock``, so a start that crosses midnight carries
    its weekday with it: 01:00 UTC becomes 20:00 on the previous day. An
    unparseable clock shifts by zero.
    """
    text = str(start or "").strip()
    try:
        hour, minute = (int(part) for part in text.split(":", 1))
    except (TypeError, ValueError):
        return 0
    shift = int((MBT_OFFSET - source_offset(source_tz)).total_seconds() // 60)
    return (hour * 60 + minute + shift) // (24 * 60)


def mbt_day_label(days, start="00:00", source_tz=None) -> str:
    """Shift stored weekday short names onto MBT and compact them.

    ``days`` are short names ("mon"), shifted by the whole-day offset of the
    range's ``start`` clock so a midnight-crossing window keeps its weekday
    attribution. A contiguous, week-wrapping run collapses to "Sun-Thu";
    non-contiguous days are joined with "/".
    """
    shifted = set()
    for day in days or ():
        index = _WEEKDAY_INDEX.get(str(day).strip().lower()[:3])
        if index is None:
            continue
        shifted.add((index + mbt_day_shift(start, source_tz)) % 7)
    if not shifted:
        return ""
    ordered = sorted(shifted)
    if len(ordered) == 7:
        return "Mon-Sun"
    first = next(
        (index for index in ordered if (index - 1) % 7 not in shifted),
        ordered[0],
    )
    run = [first]
    while len(run) < 7 and (run[-1] + 1) % 7 in shifted:
        run.append((run[-1] + 1) % 7)
    if len(run) == len(ordered):
        if len(run) == 1:
            return _WEEKDAY_LABELS[run[0]]
        return f"{_WEEKDAY_LABELS[run[0]]}-{_WEEKDAY_LABELS[run[-1]]}"
    return "/".join(_WEEKDAY_LABELS[index] for index in ordered)
