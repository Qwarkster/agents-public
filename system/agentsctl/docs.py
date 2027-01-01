"""Read-only project markdown browser backing the panel's Projects section.

Everything here is deliberately read-only: no git, no writes, no execution.
A doc path is resolved against the registered checkout and must stay inside
it, so ``../`` traversal and symlinks cannot escape the project root. Markdown
is rendered to a small, closed set of tags: every text run is escaped first,
so raw HTML in a doc is displayed, never interpreted.
"""

from __future__ import annotations

import html
import os
import re
import time
from pathlib import Path

from .config import Org

# A checkout can be huge (generated snapshots, worktrees, vendor trees). Only
# hand-written docs are interesting to a human, so bound the walk.
DOC_SUFFIXES = {".md", ".markdown"}
EXCLUDED_DIRS = {
    ".git", "node_modules", "__pycache__", "runtime", "out", "worktrees",
    "public", "dist", "build", "vendor", "venv", ".venv", ".tox", "target",
}
MAX_DEPTH = 4          # root is depth 0; docs up to four directories deep
MAX_DOCS_PER_PROJECT = 400
MAX_READ_BYTES = 512 * 1024
MAX_RENDER_BYTES = 256 * 1024
_CACHE_TTL = 15.0
_cache: dict[str, tuple[float, list[str]]] = {}


class DocError(ValueError):
    """A rejected or unreadable doc request; ``status`` is the HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _is_doc_name(name: str) -> bool:
    return Path(name).suffix.lower() in DOC_SUFFIXES


def _skip_dir(name: str) -> bool:
    lowered = name.lower()
    return name.startswith(".") or lowered in EXCLUDED_DIRS


def discover_docs(root: Path) -> list[str]:
    """Relative POSIX paths of markdown docs under ``root``, READMEs first.

    Dotfiles, excluded build/vendor directories, symlinks and anything deeper
    than ``MAX_DEPTH`` are skipped. The result is capped at
    ``MAX_DOCS_PER_PROJECT`` so one giant checkout cannot stall the panel.
    """
    try:
        root = root.resolve(strict=True)
    except OSError:
        return []
    if not root.is_dir():
        return []
    found: list[str] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and len(found) < MAX_DOCS_PER_PROJECT:
        directory, depth = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if depth < MAX_DEPTH and not _skip_dir(entry.name):
                    stack.append((Path(entry.path), depth + 1))
            elif is_file and _is_doc_name(entry.name):
                try:
                    rel = Path(entry.path).relative_to(root)
                except ValueError:  # pragma: no cover - defensive
                    continue
                found.append(rel.as_posix())
                if len(found) >= MAX_DOCS_PER_PROJECT:
                    break

    def order(rel: str) -> tuple[int, int, str]:
        parts = rel.split("/")
        name = parts[-1].lower()
        return (len(parts), 0 if name.startswith("readme") else 1, rel.lower())

    found.sort(key=order)
    return found


def project_root(org: Org, home: Path, slug: str) -> Path:
    """Registered checkout for ``slug`` or a 404 ``DocError``."""
    project = org.projects.get(slug)
    if project is None:
        raise DocError(404, f"unknown project: {slug or '(empty)'}")
    root = project.workdir(Path(home))
    if root is None:
        raise DocError(404, f"project {slug} has no checkout path")
    try:
        resolved = root.resolve(strict=True)
    except OSError:
        raise DocError(404, f"project {slug} checkout is not available") from None
    if not resolved.is_dir():
        raise DocError(404, f"project {slug} checkout is not a directory")
    return resolved


def _docs_for(root: Path) -> list[str]:
    key = str(root)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and now - hit[0] < _CACHE_TTL:
        return list(hit[1])
    docs = discover_docs(root)
    _cache[key] = (now, docs)
    return list(docs)


def projects_payload(home: Path, org: Org) -> dict:
    """``GET /api/projects``: every configured project plus its markdown docs."""
    out = []
    for slug in sorted(org.projects):
        config = org.projects[slug]
        entry = {
            "slug": slug,
            "repo": config.repo,
            "lead": config.lead,
            "site": config.site,
            "owner": config.site,
            "scope": config.scope,
            "path": None,
            "exists": False,
            "docs": [],
            "doc_count": 0,
            "truncated": False,
        }
        try:
            root = project_root(org, home, slug)
        except DocError:
            out.append(entry)
            continue
        docs = _docs_for(root)
        entry.update(
            path=str(root),
            exists=True,
            docs=docs,
            doc_count=len(docs),
            truncated=len(docs) >= MAX_DOCS_PER_PROJECT,
        )
        out.append(entry)
    return {
        "projects": out,
        "limits": {
            "depth": MAX_DEPTH,
            "docs_per_project": MAX_DOCS_PER_PROJECT,
            "render_bytes": MAX_RENDER_BYTES,
        },
    }


_REJECTED_PARTS = {"..", "."}


def resolve_doc(root: Path, rel: str) -> Path:
    """Resolve a requested doc path, rejecting traversal and symlink escapes."""
    rel = (rel or "").strip()
    if not rel:
        raise DocError(400, "path is required")
    if rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:[\\/]", rel):
        raise DocError(400, "absolute paths are not allowed")
    parts = Path(rel).parts
    if not parts or any(
        part in _REJECTED_PARTS or part.startswith(".") or part in EXCLUDED_DIRS
        for part in parts
    ):
        raise DocError(400, "path is not an allowed doc path")
    if Path(rel).suffix.lower() not in DOC_SUFFIXES:
        raise DocError(400, "only markdown docs can be read")
    root = root.resolve(strict=True)
    candidate = root / rel
    # Reject a symlinked component before resolving, so a link inside the tree
    # cannot happen to point back inside and hide the intent.
    probe = root
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            raise DocError(400, "symlinked docs are not allowed")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        raise DocError(404, f"doc not found: {rel}") from None
    if not resolved.is_relative_to(root):
        raise DocError(400, "path escapes the project root")
    if not resolved.is_file():
        raise DocError(404, f"doc not found: {rel}")
    rel_parts = resolved.relative_to(root).parts
    if any(part.startswith(".") or part in EXCLUDED_DIRS for part in rel_parts):
        raise DocError(400, "path is not an allowed doc path")
    return resolved


def doc_payload(home: Path, org: Org, slug: str, rel: str) -> dict:
    """``GET /api/project-doc``: safe rendered HTML, or a plain-text fallback."""
    root = project_root(org, home, slug)
    path = resolve_doc(root, rel)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_READ_BYTES + 1)
        size = path.stat().st_size
    except OSError:
        raise DocError(404, f"doc not readable: {rel}") from None
    truncated = len(raw) > MAX_READ_BYTES or size > MAX_READ_BYTES
    raw = raw[:MAX_READ_BYTES]
    shown = path.relative_to(root).as_posix()
    try:
        text = raw.decode("utf-8")
        unreadable = "\x00" in text
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
        unreadable = True
    if unreadable or truncated or len(raw) > MAX_RENDER_BYTES:
        return {
            "project": slug,
            "path": shown,
            "base": str(path.parent),
            "root": str(root),
            "format": "text",
            "content": text,
            "bytes": size,
            "truncated": truncated or len(raw) > MAX_RENDER_BYTES,
        }
    return {
        "project": slug,
        "path": shown,
        "base": str(path.parent),
        "root": str(root),
        "format": "html",
        "html": render_markdown(text),
        "bytes": size,
        "truncated": truncated,
    }


# -- markdown --------------------------------------------------------------
# A deliberately small CommonMark subset: headings, paragraphs, fenced code,
# lists (nested), blockquotes, tables, rules, links, inline code and emphasis.
# Anything outside it stays escaped text. No raw HTML ever survives.

_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*([^`\s]*)[^`]*$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_LIST_RE = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


def _safe_url(url: str) -> str | None:
    """An absolute http(s)/mailto URL, or None for anything else."""
    value = html.unescape(url).strip()
    if not value or any(ord(ch) < 0x20 for ch in value):
        return None
    scheme = _SCHEME_RE.match(value)
    if scheme is None:
        return None
    if scheme.group(1).lower() not in {"http", "https", "mailto"}:
        return None
    return value


def _inline(text: str) -> str:
    """Escape a text run, then apply the tiny inline markdown set."""
    escaped = html.escape(text.replace("\x00", ""), quote=False)
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    escaped = re.sub(
        r"`([^`\n]+)`", lambda m: keep("<code>" + m.group(1) + "</code>"), escaped
    )
    # Images are never fetched (no third-party content); keep only their alt text.
    escaped = _IMAGE_RE.sub(
        lambda m: keep('<span class="md-embed">' + m.group(1) + "</span>"), escaped
    )
    escaped = _LINK_RE.sub(
        lambda m: keep(_link_html(m.group(1), m.group(2))), escaped
    )
    escaped = re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<em>\1</em>", escaped)
    escaped = re.sub(r"__([^_\n]+)__", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"~~([^~\n]+)~~", r"<del>\1</del>", escaped)
    return _PLACEHOLDER_RE.sub(lambda m: stash[int(m.group(1))], escaped)


def _link_html(label: str, url: str) -> str:
    target = _safe_url(url)
    if target is None:
        # Relative links have no meaning inside the panel: keep the label.
        return f'<span class="md-link-ref">{label}</span>'
    href = html.escape(target, quote=True)
    return (
        f'<a href="{href}" target="_blank" rel="noopener noreferrer">{label}</a>'
    )


def _split_row(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [cell.strip() for cell in body.split("|")]


def _render_table(header: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_inline(cell)}</th>" for cell in header)
    body = []
    for row in rows:
        cells = row + [""] * (len(header) - len(row))
        body.append(
            "<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in cells[: len(header)]) + "</tr>"
        )
    return (
        '<div class="md-table"><table><thead><tr>'
        + head
        + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def _render_list(block: list[str]) -> str:
    items: list[tuple[int, bool, str]] = []
    for line in block:
        match = _LIST_RE.match(line)
        if match:
            indent = len(match.group(1).expandtabs(4))
            ordered = match.group(2)[0].isdigit()
            items.append((indent, ordered, match.group(3).strip()))
        elif items and line.strip():
            indent, ordered, text = items[-1]
            items[-1] = (indent, ordered, text + " " + line.strip())

    def build(index: int, indent: int) -> tuple[str, int]:
        first_ordered = items[index][1]
        tag = "ol" if first_ordered else "ul"
        parts = [f"<{tag}>"]
        while index < len(items):
            level, ordered, text = items[index]
            if level < indent:
                break
            if level > indent or ordered != first_ordered:
                break
            index += 1
            nested = ""
            if index < len(items) and items[index][0] > indent:
                nested, index = build(index, items[index][0])
            parts.append(f"<li>{_inline(text)}{nested}</li>")
        parts.append(f"</{tag}>")
        return "".join(parts), index

    out = []
    index = 0
    while index < len(items):
        chunk, index = build(index, items[index][0])
        out.append(chunk)
    return "".join(out)


def _starts_block(line: str) -> bool:
    return bool(
        _FENCE_RE.match(line)
        or _HEADING_RE.match(line)
        or _HR_RE.match(line)
        or _LIST_RE.match(line)
        or line.lstrip().startswith(">")
        or line.lstrip().startswith("|")
    )


def render_markdown(source: str) -> str:
    """Render markdown to escaped HTML (no raw tags from the source survive)."""
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if not line.strip():
            index += 1
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            language = re.sub(r"[^A-Za-z0-9_+#.-]", "", fence.group(2))[:20]
            index += 1
            code: list[str] = []
            while index < total and not re.match(
                r"^\s{0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}\s*$", lines[index]
            ):
                code.append(lines[index])
                index += 1
            index += 1
            cls = f' class="language-{language}"' if language else ""
            out.append(f"<pre><code{cls}>{html.escape(chr(10).join(code))}</code></pre>")
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            index += 1
            continue

        if _HR_RE.match(line):
            out.append("<hr>")
            index += 1
            continue

        if line.lstrip().startswith(">"):
            quoted: list[str] = []
            while index < total and lines[index].lstrip().startswith(">"):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[index]))
                index += 1
            out.append("<blockquote>" + render_markdown("\n".join(quoted)) + "</blockquote>")
            continue

        if (
            "|" in line
            and index + 1 < total
            and _TABLE_SEP_RE.match(lines[index + 1])
        ):
            header = _split_row(line)
            index += 2
            rows: list[list[str]] = []
            while index < total and lines[index].strip() and "|" in lines[index]:
                rows.append(_split_row(lines[index]))
                index += 1
            out.append(_render_table(header, rows))
            continue

        if _LIST_RE.match(line):
            block: list[str] = []
            while index < total and lines[index].strip():
                if not _LIST_RE.match(lines[index]) and not block:
                    break
                if not _LIST_RE.match(lines[index]) and not lines[index][:1].isspace():
                    break
                block.append(lines[index])
                index += 1
            out.append(_render_list(block))
            continue

        paragraph: list[str] = []
        while index < total and lines[index].strip() and not _starts_block(lines[index]):
            paragraph.append(lines[index].strip())
            index += 1
        if paragraph:
            out.append("<p>" + _inline(" ".join(paragraph)) + "</p>")
            continue
        index += 1
    return "\n".join(out)
