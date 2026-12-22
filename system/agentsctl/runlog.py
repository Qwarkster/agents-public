"""Bounded stdout mirroring for per-run logs.

Copilot writes its event stream to stdout, and the runner already persists every
line in ``runtime/transcripts/<run>.jsonl``. ``runtime/logs/<run>.log`` mirrors
the same lines so a run log is tailable while the run is live, but mirroring
both streams in full doubles per-run disk writes: measured on the home host
2026-11-28, transcripts grew ~1.2 GB/day and the byte-identical run logs another
~1.0 GB/day.

``StdoutMirror`` caps only the mirrored copy. The transcript stays complete, and
the log keeps the head of the run plus one marker where mirroring stopped.
stderr is never capped: it is the diagnostic channel and the source of the
bounded stop-cause tail.

A capped mirror is still a *log*, and stop-cause readers (``runner._tail``,
``last_attempt_thinking_400``, ``metrics.classify_error``) read its end. Ending
the file at the cap point once meant a verbose run's stored error was a
mid-JSON fragment from wherever the budget ran out - observed 2026-11-28 on a
``unittest discover -v`` lane run whose real cause was a provider 400 far below
the marker. The mirror therefore remembers the tail of the *uncapped* stream and
``closing_lines`` replays it after the marker, so the file still ends with the
run's last event.
"""

from __future__ import annotations

TRUNCATION_MARKER = (
    "[agentsctl] stdout mirror truncated at {limit} bytes; "
    "the full event stream stays in the transcript\n"
)

# Bounded copy of the uncapped stdout used to rebuild a useful log ending.
TAIL_BYTES = 2000

CLOSING_MARKER = (
    "[agentsctl] stdout tail (last {size} chars of the uncapped stream): {tail}\n"
)

TRANSCRIPT_MARKER = "[agentsctl] full event stream: {transcript}\n"


class StdoutMirror:
    """Byte budget for the stdout copy written into a run log.

    ``limit_bytes <= 0`` disables the cap and mirrors every line (historical
    behaviour, useful for a post-mortem on a single lane).
    """

    def __init__(self, limit_bytes: int = 0, tail_bytes: int = TAIL_BYTES):
        self.limit_bytes = max(0, int(limit_bytes or 0))
        self.written = 0
        self.truncated = False
        self.tail_bytes = max(0, int(tail_bytes or 0))
        self._tail = ""
        self.transcript: str | None = None

    def admit(self, line: str, *, stderr: bool = False) -> tuple[bool, str | None]:
        """Decide whether ``line`` reaches the log file.

        Returns ``(write_it, marker)``. ``marker`` is the single line to write
        in place of the first dropped line and ``None`` for every later drop.
        """
        size = len(line.encode("utf-8"))
        if not stderr and self.tail_bytes:
            # Remember the real ending before deciding: the log's own tail stops
            # at the cap, so only this copy can report how the run ended.
            self._tail = (self._tail + line)[-self.tail_bytes * 2 :]
        if stderr or self.limit_bytes <= 0:
            self.written += size
            return True, None
        if self.truncated:
            return False, None
        if self.written + size <= self.limit_bytes:
            self.written += size
            return True, None
        self.truncated = True
        return False, TRUNCATION_MARKER.format(limit=self.limit_bytes)

    def closing_lines(self) -> list[str]:
        """Lines that repair the log ending after a truncated mirror.

        Empty unless the mirror dropped stdout: an untruncated log already ends
        with the run's last event. The tail line goes last because readers take
        the *end* of the file.
        """
        if not self.truncated:
            return []
        lines: list[str] = []
        if self.transcript:
            lines.append(TRANSCRIPT_MARKER.format(transcript=self.transcript))
        text = " ".join(self._tail.split())[-self.tail_bytes :] if self.tail_bytes else ""
        lines.append(CLOSING_MARKER.format(size=len(text), tail=text))
        return lines
