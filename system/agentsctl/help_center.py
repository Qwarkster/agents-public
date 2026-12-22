"""Read-only org README browser backing the panel's Help view.

README.md at the checkout root is the single source of truth: it is re-read on
every request, parsed into an ATX heading tree with stable slugs, and every
section body is rendered with :func:`agentsctl.docs.render_markdown` (escaped
text, closed tag set, no raw HTML). Nothing is cached across requests, so an
edit by another agent shows up on the next panel load.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import docs

README_NAME = "README.md"
MAX_READ_BYTES = 1024 * 1024

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_ANCHOR_RE = re.compile(r"[ \t]*\{#([A-Za-z0-9_\-]+)\}[ \t]*$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_CODE_RE = re.compile(r"`([^`]*)`")


class HelpError(ValueError):
    """A rejected or unavailable help request; ``status`` is the HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _heading_text(raw: str) -> tuple[str, str | None]:
    """Plain display text and an explicit ``{#anchor}`` when the heading has one."""
    text = raw.strip()
    anchor = None
    match = _ANCHOR_RE.search(text)
    if match:
        anchor = match.group(1)
        text = text[: match.start()].strip()
    text = _CODE_RE.sub(r"\1", text)
    text = _LINK_RE.sub(r"\1", text)
    text = text.replace("**", "").replace("__", "").replace("~~", "")
    text = re.sub(r"(?<![\w*])[*_]([^*_]+)[*_](?![\w*])", r"\1", text)
    return text.strip(), anchor


def slugify(text: str) -> str:
    """GitHub-ish slug: lowercase alphanumerics joined by single hyphens."""
    lowered = text.strip().lower()
    kept = [ch if (ch.isalnum() or ch in "-_ ") else " " for ch in lowered]
    slug = re.sub(r"[\s_]+", "-", "".join(kept)).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug or "section"


def _unique_slug(base: str, seen: set[str]) -> str:
    slug = base
    counter = 2
    while slug in seen:
        slug = f"{base}-{counter}"
        counter += 1
    seen.add(slug)
    return slug


def _read_readme(home: Path) -> tuple[str, int, bool] | None:
    path = Path(home) / README_NAME
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_READ_BYTES + 1)
        size = path.stat().st_size
    except OSError:
        return None
    truncated = len(raw) > MAX_READ_BYTES
    raw = raw[:MAX_READ_BYTES]
    if b"\x00" in raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n"), size, truncated


def _blocks(lines: list[str]) -> list[tuple[int, str, str, str]]:
    """Split a README into ``(level, heading, slug_hint, markdown)`` records.

    ATX headings inside fenced code are content, never structure.
    """
    heads: list[tuple[int, str, str]] = []
    bodies: list[str] = []
    preamble: list[str] = []
    current: list[str] = []
    started = False
    fence: str | None = None
    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            current.append(line)
            if (
                fence_match
                and fence_match.group(1)[0] == fence[0]
                and len(fence_match.group(1)) >= len(fence)
            ):
                fence = None
            continue
        if fence_match:
            fence = fence_match.group(1)
            current.append(line)
            continue
        heading = _HEADING_RE.match(line)
        if not heading:
            (current if started else preamble).append(line)
            continue
        if started:
            bodies.append("\n".join(current).strip())
        elif any(part.strip() for part in preamble):
            heads.append((1, "Overview", ""))
            bodies.append("\n".join(preamble).strip())
        started = True
        current = []
        title, anchor = _heading_text(heading.group(2))
        heads.append((len(heading.group(1)), title, anchor or ""))
    if started:
        bodies.append("\n".join(current).strip())
    elif any(part.strip() for part in preamble):
        heads.append((1, "Overview", ""))
        bodies.append("\n".join(preamble).strip())
    return [
        (level, title, anchor, bodies[index])
        for index, (level, title, anchor) in enumerate(heads)
    ]


def parse_readme(source: str) -> list[dict]:
    """Parse ATX headings outside code fences into flat section records."""
    seen: set[str] = set()
    records: list[dict] = []
    for level, title, explicit, body in _blocks(source.split("\n")):
        base = explicit or slugify(title)
        slug = _unique_slug(base, seen)
        records.append(
            {
                "slug": slug,
                "heading": title,
                "level": level,
                "markdown": body,
                "html": docs.render_markdown(body) if body else "",
                "text": body,
                "parent": "",
                "depth": 0,
                "children": [],
            }
        )

    stack: list[dict] = []
    for record in records:
        while stack and stack[-1]["level"] >= record["level"]:
            stack.pop()
        if stack:
            record["parent"] = stack[-1]["slug"]
            record["depth"] = stack[-1]["depth"] + 1
            stack[-1]["children"].append(record["slug"])
        stack.append(record)
    return records


def _tree(records: list[dict]) -> list[dict]:
    by_slug = {record["slug"]: record for record in records}

    def node(slug: str) -> dict:
        record = by_slug[slug]
        return {
            "slug": record["slug"],
            "heading": record["heading"],
            "level": record["level"],
            "children": [node(child) for child in record["children"]],
        }

    return [node(record["slug"]) for record in records if not record["parent"]]


def help_payload(home: Path) -> dict:
    """``GET /api/help``: the whole section tree, bodies included.

    A missing, unreadable or binary README is a normal empty result (200), so
    the panel can paint an empty state instead of an error page.
    """
    read = _read_readme(home)
    if read is None:
        return {
            "ok": False,
            "available": False,
            "source": README_NAME,
            "error": f"{README_NAME} is not available in the org checkout",
            "tree": [],
            "sections": [],
        }
    text, size, truncated = read
    records = parse_readme(text)
    title = next((r["heading"] for r in records if r["level"] == 1), "Help")
    return {
        "ok": True,
        "available": True,
        "source": README_NAME,
        "title": title,
        "bytes": size,
        "truncated": truncated,
        "tree": _tree(records),
        "sections": [
            {
                "slug": record["slug"],
                "heading": record["heading"],
                "level": record["level"],
                "parent": record["parent"],
                "depth": record["depth"],
                "html": record["html"],
                "text": record["text"],
            }
            for record in records
        ],
    }


def section_payload(home: Path, slug: str) -> dict:
    """``GET /api/help/section``: one section body; 404 for an unknown slug."""
    slug = (slug or "").strip()
    if not slug:
        raise HelpError(400, "slug is required")
    payload = help_payload(home)
    if not payload["available"]:
        raise HelpError(404, payload["error"])
    for section in payload["sections"]:
        if section["slug"] == slug:
            return {
                "ok": True,
                "source": README_NAME,
                "truncated": payload["truncated"],
                "section": section,
            }
    raise HelpError(404, f"unknown help section: {slug}")
