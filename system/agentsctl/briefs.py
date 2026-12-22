"""Named org briefs fetched by key instead of inlined (SI-053).

Handoffs repeat the same context and policy boilerplate on every dispatch. A
brief is a checked-in block at ``org/briefs/<key>.md``; the enqueue path
replaces a verbatim copy of a known block with ``[brief: key]`` and the receiver
resolves it once with ``agentsctl brief get <key>``.

Replacement is lossless: the block can be recovered byte-for-byte from the
store, and an unknown key fails loudly rather than leaving a silently truncated
body. Questions are never rewritten -- a ``question`` message is skipped whole,
and the ``Questions`` section of any body is left untouched.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_QUESTIONS_RE = re.compile(r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?questions[ \t]*:?[ \t]*$")
# Below this a replacement saves little and matching becomes noisy.
MIN_BLOCK_BYTES = 120


class BriefError(Exception):
    """Unknown key, malformed key, or a brief larger than the caller's cap."""


def default_dir() -> Path:
    home = os.environ.get("AGENTS_HOME")
    if home:
        return Path(home) / "org" / "briefs"
    return Path(__file__).resolve().parents[2] / "org" / "briefs"


def _validate(key: str) -> str:
    key = str(key or "").strip()
    if not KEY_RE.match(key):
        raise BriefError(f"invalid brief key: {key!r}")
    return key


def _path(key: str, directory: Path | None = None) -> Path:
    return Path(directory or default_dir()) / f"{_validate(key)}.md"


def keys(directory: Path | None = None) -> list[str]:
    root = Path(directory or default_dir())
    if not root.is_dir():
        return []
    return sorted(path.stem for path in root.glob("*.md") if KEY_RE.match(path.stem))


def get(key: str, directory: Path | None = None, max_bytes: int | None = None) -> str:
    """Return one brief's text; unknown key raises :class:`BriefError`."""
    path = _path(key, directory)
    if not path.is_file():
        known = ", ".join(keys(directory)) or "(none)"
        raise BriefError(
            f"unknown brief: {key}; known: {known}; run ./agentsctl brief get <key> with one of them"
        )
    text = path.read_text(encoding="utf-8")
    if max_bytes is not None and max_bytes >= 0 and len(text.encode("utf-8")) > max_bytes:
        raise BriefError(
            f"brief {key} is {len(text.encode('utf-8'))} bytes, over --max-bytes {max_bytes}; "
            "nothing was truncated -- raise the cap or fetch the file directly"
        )
    return text


def apply(
    text: str, directory: Path | None = None, message_type: str = "task"
) -> tuple[str, list[str]]:
    """Replace verbatim copies of known briefs with ``[brief: key]``.

    Returns the new body and the keys used. A ``question`` body is returned
    unchanged, and any ``Questions`` section is preserved verbatim.
    """
    if not text or str(message_type or "").strip().lower() == "question":
        return text, []
    root = Path(directory or default_dir())
    if not root.is_dir():
        return text, []
    head, sep, tail = _split_questions(text)
    used: list[str] = []
    blocks = []
    for key in keys(root):
        try:
            block = get(key, root).strip("\n")
        except BriefError:
            continue
        if len(block.encode("utf-8")) >= MIN_BLOCK_BYTES:
            blocks.append((key, block))
    # Longest first so a short brief nested inside a long one cannot win.
    for key, block in sorted(blocks, key=lambda item: len(item[1]), reverse=True):
        if block in head:
            head = head.replace(block, f"[brief: {key}]")
            used.append(key)
    return head + sep + tail, used


def _split_questions(text: str) -> tuple[str, str, str]:
    match = _QUESTIONS_RE.search(text)
    if not match:
        return text, "", ""
    return text[: match.start()], text[match.start() : match.end()], text[match.end() :]


def render(key: str, text: str, concise_mode: bool = False) -> str:
    """A brief is the payload: concise mode does not truncate it."""
    return text
