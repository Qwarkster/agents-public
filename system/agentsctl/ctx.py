"""Bounded file digests and tails: the worker-side half of SI-035.

A worker or subagent that reads a 5,000-line log must not hand that log back to
its parent: raw tool output never re-enters the parent's context. This module is
the tool boundary behind that rule -- two read-only verbs that print a bounded
excerpt of one file and name the elided range and the full path, so the caller
cites ``path:line`` evidence instead of pasting the payload.

The ceilings are the scout digest budget (SI-033), documented in
``agents/scout/CAPABILITIES.md`` and ``org/WORKFLOWS.md`` ("Bounded
reconnaissance: scout"): at most 100 lines and 1200 bytes per digest, 10-25
lines typical. There is no second format.

* :func:`digest` keeps the head and the tail of the file within the byte and
  line caps and elides the middle with one marker naming the elided line range
  and byte count; with ``view_range=(first, last)`` it prints only that exact
  1-based line slice (SI-183 spill follow-up command);
* :func:`tail` keeps the last N lines (default 50) within a byte cap.

Both are pure reads over one regular file and never write. A missing path, a
directory, an unreadable file, binary content and a single line larger than the
cap are all handled without a traceback: binary content returns metadata only,
and an oversized line is cut with the same visible marker style as the SI-030
per-call cap. Nothing here replaces the parent-side enqueue cap (SI-044,
:mod:`agentsctl.handoff_caps`): a digest at the default cap always fits that
1200-char summary limit, which is what lets a worker return it as ``summary``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

# Scout digest budget (SI-033): <=100 lines and <=1200 bytes, evidence as paths.
DIGEST_MAX_LINES = 100
DIGEST_MAX_BYTES = 1200
# Below this a marker cannot name the elided range usefully.
MIN_BYTES = 200
TAIL_DEFAULT_LINES = 50
TAIL_DEFAULT_BYTES = 4000
# Files above this size are read as a head and a tail window instead of whole.
MAX_PARSE_BYTES = 8 * 1024 * 1024
WINDOW_BYTES = 256 * 1024
BINARY_PROBE_BYTES = 4096
# Head gets the larger share, matching the SI-030 per-call cap.
HEAD_SHARE = 0.6
MARKER_RESERVE = 160


@dataclass(frozen=True)
class Snippet:
    """One bounded excerpt plus the figures the caller may report."""

    path: str
    text: str
    bytes: int
    lines: int
    kept_lines: int
    kept_bytes: int
    elided_lines: int
    elided_bytes: int
    binary: bool = False

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "bytes": self.bytes,
            "lines": self.lines,
            "kept_lines": self.kept_lines,
            "kept_bytes": self.kept_bytes,
            "elided_lines": self.elided_lines,
            "elided_bytes": self.elided_bytes,
            "binary": self.binary,
            "text": self.text,
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False) + "\n"


def _size(line: str) -> int:
    return len(line.encode("utf-8")) + 1


def _check(path: Path) -> int:
    """Validate one regular file and return its size in bytes."""
    total = path.stat().st_size  # FileNotFoundError / PermissionError propagate
    if not path.is_file():
        raise IsADirectoryError(f"not a regular file: {path}")
    return total


def _count_lines(path: Path) -> int:
    """Exact line count without loading the file whole."""
    total = 0
    last = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            total += chunk.count(b"\n")
            last = chunk[-1:]
    if last and last != b"\n":
        total += 1
    return total


def _is_binary(path: Path) -> bool:
    with path.open("rb") as handle:
        return b"\0" in handle.read(BINARY_PROBE_BYTES)


def _windows(path: Path, total_bytes: int) -> tuple[list[str], list[str], bool]:
    """Return head lines, tail lines and whether they are the whole file.

    For a small file both lists are the same full line list and the flag is
    true; for a large file they are disjoint windows that start and end on line
    boundaries.
    """
    if total_bytes <= MAX_PARSE_BYTES:
        lines = path.read_bytes().decode("utf-8", "replace").splitlines()
        return lines, lines, True
    start = max(0, total_bytes - WINDOW_BYTES)
    with path.open("rb") as handle:
        head_payload = handle.read(WINDOW_BYTES)
        if start:
            handle.seek(start - 1)
            at_line_start = handle.read(1) == b"\n"
        else:
            at_line_start = True
        handle.seek(start)
        tail_payload = handle.read()
    head_lines = head_payload.decode("utf-8", "replace").splitlines()
    if not head_payload.endswith(b"\n"):
        head_lines = head_lines[:-1]
    tail_lines = tail_payload.decode("utf-8", "replace").splitlines()
    if not at_line_start:
        tail_lines = tail_lines[1:]
    return head_lines, tail_lines, False


def _pick(
    head_pool: list[str],
    tail_pool: list[str],
    *,
    head_budget: int,
    tail_budget: int,
    max_head: int,
    max_tail: int,
) -> tuple[list[str], list[str]]:
    """Greedily keep head lines from the front and tail lines from the back."""
    head: list[str] = []
    used = 0
    for line in head_pool:
        if len(head) >= max_head:
            break
        cost = _size(line)
        if used + cost > head_budget:
            break
        head.append(line)
        used += cost
    tail: list[str] = []
    used = 0
    for line in reversed(tail_pool):
        if len(tail) >= max_tail:
            break
        cost = _size(line)
        if used + cost > tail_budget:
            break
        tail.append(line)
        used += cost
    tail.reverse()
    return head, tail


def _compose(header: str, head: list[str], tail: list[str], marker: str) -> str:
    rows = list(head)
    if marker:
        rows.append(marker)
    rows.extend(tail)
    return "\n".join([header] + rows) + "\n"


def _marker(path: Path, elided_lines: int, elided_bytes: int, first: int, last: int) -> str:
    if elided_lines <= 0:
        return ""
    return (
        f"[elided {elided_lines} line(s), {elided_bytes} bytes at {path} "
        f"(lines {first}-{last})]"
    )


def _fit(
    path: Path,
    header: str,
    head: list[str],
    tail: list[str],
    *,
    total_lines: int,
    total_bytes: int,
    max_bytes: int,
    max_lines: int,
) -> tuple[str, list[str], list[str], str]:
    """Compose and drop lines until both caps hold; returns the final pieces."""
    while True:
        first = len(head) + 1
        last = total_lines - len(tail)
        kept_bytes = sum(_size(line) for line in head) + sum(_size(line) for line in tail)
        marker = _marker(
            path,
            max(0, total_lines - len(head) - len(tail)),
            max(0, total_bytes - kept_bytes),
            first,
            last,
        )
        text = _compose(header, head, tail, marker)
        if len(text.encode("utf-8")) <= max_bytes and len(text.splitlines()) <= max_lines:
            return text, head, tail, marker
        if tail:
            tail.pop()
        elif head:
            head.pop()
        else:
            # Only the header and marker are left: hard cut rather than fail.
            raw = text.encode("utf-8")[:max_bytes]
            return raw.decode("utf-8", "ignore"), head, tail, marker


def _fragments(
    path: Path,
    header: str,
    *,
    total_bytes: int,
    total_lines: int,
    max_bytes: int,
) -> Snippet:
    """Last resort for one line (or a few) larger than any whole-line budget."""
    content_bytes = max(1, max_bytes - len(header.encode("utf-8")) - 1 - MARKER_RESERVE)
    head_budget = max(1, int(content_bytes * HEAD_SHARE))
    tail_budget = max(1, content_bytes - head_budget)
    with path.open("rb") as handle:
        raw_head = handle.read(head_budget)
        raw_tail = b""
        if total_bytes > tail_budget:
            handle.seek(total_bytes - tail_budget)
            raw_tail = handle.read()
    head_text = raw_head.decode("utf-8", "replace").rstrip("\n")
    tail_text = raw_tail.decode("utf-8", "replace").lstrip("\n") if raw_tail else ""
    if tail_text and tail_text in head_text:
        tail_text = ""
    kept_bytes = len(head_text.encode("utf-8")) + len(tail_text.encode("utf-8"))
    kept_lines = min(total_lines, 2 if tail_text else 1)
    omitted = max(0, total_bytes - kept_bytes)
    marker = (
        f"[partial line(s): {omitted} of {total_bytes} bytes omitted;"
        f" {total_lines} line(s) total; full text at {path}]"
    )
    rows = [header, head_text, marker]
    if tail_text:
        rows.append(tail_text)
    text = _bounded("\n".join(rows) + "\n", max_bytes)
    return Snippet(
        path=str(path),
        text=text,
        bytes=total_bytes,
        lines=total_lines,
        kept_lines=kept_lines,
        kept_bytes=kept_bytes,
        elided_lines=max(0, total_lines - kept_lines),
        elided_bytes=omitted,
    )


def digest(
    path: str | Path,
    *,
    max_bytes: int = DIGEST_MAX_BYTES,
    max_lines: int = DIGEST_MAX_LINES,
    view_range: tuple[int, int] | None = None,
) -> Snippet:
    """Head+tail digest of one file, bounded by ``max_bytes`` and ``max_lines``.

    With ``view_range=(first, last)`` (1-based, inclusive) return only that
    exact line slice instead, so a marker can carry a ready follow-up command.
    Raises ``FileNotFoundError``, ``IsADirectoryError`` or ``OSError`` for an
    unusable path; callers translate those into a one-line CLI error.
    """
    path = Path(path)
    max_bytes = max(MIN_BYTES, int(max_bytes))
    max_lines = max(4, int(max_lines))
    total_bytes = _check(path)
    if _is_binary(path):
        text = _bounded(
            f"digest {path} (binary): {total_bytes} bytes, no text lines\n"
            f"[binary file: no digest; read it with a tool that understands the format"
            f" at {path}]\n",
            max_bytes,
        )
        return Snippet(
            path=str(path),
            text=text,
            bytes=total_bytes,
            lines=0,
            kept_lines=0,
            kept_bytes=0,
            elided_lines=0,
            elided_bytes=total_bytes,
            binary=True,
        )
    if view_range is not None:
        total_lines = _count_lines(path)
        first = max(1, int(view_range[0]))
        last = max(first, int(view_range[1]))
        selected: list[bytes] = []
        if total_lines:
            with path.open("rb") as handle:
                for index, raw_line in enumerate(handle, 1):
                    if index < first:
                        continue
                    if index > last:
                        break
                    selected.append(raw_line)
        text = b"".join(selected).decode("utf-8", "replace")
        kept_bytes = len(text.encode("utf-8"))
        kept_lines = len(selected)
        return Snippet(
            path=str(path),
            text=text,
            bytes=total_bytes,
            lines=total_lines,
            kept_lines=kept_lines,
            kept_bytes=kept_bytes,
            elided_lines=max(0, total_lines - kept_lines),
            elided_bytes=max(0, total_bytes - kept_bytes),
        )

    head_pool, tail_pool, whole = _windows(path, total_bytes)
    # A whole-file read already has every line; only a windowed read pays for a
    # second pass to count them.
    total_lines = len(head_pool) if whole else _count_lines(path)
    header = f"digest {path}  {total_lines} lines, {total_bytes} bytes"
    content_lines = max(1, max_lines - 2)  # header + marker
    content_bytes = max(1, max_bytes - len(header.encode("utf-8")) - 1 - MARKER_RESERVE)
    max_head = max(1, int(content_lines * HEAD_SHARE))
    max_tail = max(0, content_lines - max_head)
    head, tail = _pick(
        head_pool,
        tail_pool,
        head_budget=max(1, int(content_bytes * HEAD_SHARE)),
        tail_budget=max(1, content_bytes - int(content_bytes * HEAD_SHARE)),
        max_head=max_head,
        max_tail=max_tail,
    )
    if not head and not tail and total_bytes:
        return _fragments(
            path,
            header,
            total_bytes=total_bytes,
            total_lines=total_lines,
            max_bytes=max_bytes,
        )
    if whole and len(head) + len(tail) >= total_lines:
        # The whole file fits: show it once, with no elision marker.
        return Snippet(
            path=str(path),
            text=_compose(header, head_pool, [], ""),
            bytes=total_bytes,
            lines=total_lines,
            kept_lines=len(head_pool),
            kept_bytes=total_bytes,
            elided_lines=0,
            elided_bytes=0,
        )

    text, head, tail, marker = _fit(
        path,
        header,
        head,
        tail,
        total_lines=total_lines,
        total_bytes=total_bytes,
        max_bytes=max_bytes,
        max_lines=max_lines,
    )
    kept_lines = len(head) + len(tail)
    kept_bytes = sum(_size(line) for line in head) + sum(_size(line) for line in tail)
    return Snippet(
        path=str(path),
        text=text,
        bytes=total_bytes,
        lines=total_lines,
        kept_lines=kept_lines,
        kept_bytes=kept_bytes,
        elided_lines=max(0, total_lines - kept_lines),
        elided_bytes=max(0, total_bytes - kept_bytes),
    )


def _bounded(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    return text if len(raw) <= max_bytes else raw[:max_bytes].decode("utf-8", "ignore")


def tail(
    path: str | Path,
    *,
    lines: int = TAIL_DEFAULT_LINES,
    max_bytes: int = TAIL_DEFAULT_BYTES,
) -> Snippet:
    """The last ``lines`` lines of one file, bounded by ``max_bytes``."""
    path = Path(path)
    lines = max(1, int(lines))
    max_bytes = max(MIN_BYTES, int(max_bytes))
    total_bytes = _check(path)
    if _is_binary(path):
        text = _bounded(
            f"tail {path} (binary): {total_bytes} bytes, no text lines\n"
            f"[binary file: no tail; read it with a tool that understands the format at {path}]\n",
            max_bytes,
        )
        return Snippet(
            path=str(path),
            text=text,
            bytes=total_bytes,
            lines=0,
            kept_lines=0,
            kept_bytes=0,
            elided_lines=0,
            elided_bytes=total_bytes,
            binary=True,
        )

    total_lines = _count_lines(path)
    if total_lines == 0:
        text = _bounded(f"[tail {path}: lines 0-0 of 0, {total_bytes} bytes]\n", max_bytes)
        return Snippet(
            path=str(path),
            text=text,
            bytes=total_bytes,
            lines=0,
            kept_lines=0,
            kept_bytes=0,
            elided_lines=0,
            elided_bytes=0,
        )

    # One window big enough for the requested lines at a generous line length;
    # the byte cap below decides what is actually shown.
    window = min(total_bytes, max(max_bytes * 4, 64 * 1024, lines * 160))
    start = max(0, total_bytes - window)
    with path.open("rb") as handle:
        if start:
            handle.seek(start - 1)
            at_line_start = handle.read(1) == b"\n"
        else:
            at_line_start = True
        handle.seek(start)
        payload = handle.read()
    pool = payload.decode("utf-8", "replace").splitlines()
    lead_cut = 0
    if not at_line_start and pool:
        if len(pool) > 1:
            pool = pool[1:]
        else:
            # One line longer than the window: the window holds its tail.
            lead_cut = start
    kept = pool[-lines:]
    last = total_lines
    first = max(1, total_lines - len(kept) + 1)
    note = (
        f"[line {last} truncated: {lead_cut} bytes omitted; full text at {path}]"
        if lead_cut
        else ""
    )

    def render() -> str:
        header = (
            f"[tail {path}: lines {first}-{last} of {total_lines}, {total_bytes} bytes]"
        )
        rows = ([note] if note else []) + kept
        return "\n".join([header] + rows) + "\n"

    while True:
        text = render()
        if len(text.encode("utf-8")) <= max_bytes:
            break
        if len(kept) > 1:
            kept.pop(0)
            first += 1
            continue
        raw = kept[0].encode("utf-8") if kept else b""
        if not raw:
            text = _bounded(render(), max_bytes)
            break
        # One line larger than the cap: keep its end, where the failure is.
        header_len = len(
            f"[tail {path}: lines {first}-{last} of {total_lines}, {total_bytes} bytes]"
        )
        room = max(0, max_bytes - header_len - 2 - 160)
        shown = raw[-room:].decode("utf-8", "ignore") if room else ""
        kept = [shown] if shown else []
        omitted = max(0, total_bytes - len(shown.encode("utf-8")))
        note = f"[line {last} truncated: {omitted} bytes omitted; full text at {path}]"
        text = render()
        if len(text.encode("utf-8")) > max_bytes:
            text = _bounded(text, max_bytes)
        break

    kept_lines = len(kept)
    kept_bytes = sum(_size(line) for line in kept)
    return Snippet(
        path=str(path),
        text=text,
        bytes=total_bytes,
        lines=total_lines,
        kept_lines=kept_lines,
        kept_bytes=kept_bytes,
        elided_lines=max(0, total_lines - kept_lines),
        elided_bytes=max(0, total_bytes - kept_bytes),
    )
