#!/usr/bin/env python3
"""Render an existing Markdown report to PDF with the LocalTool toolchain.

WordCraft 0.17.0 converts the Markdown verbatim to a paginated PDF body (inline
emphasis, bullets, tables and WordCraft's nested heading bookmarks intact).
PDFCraft 0.20.0 then finishes the report: cover page, generated contents page
with page numbers and internal links, footer page numbers, document metadata
and the final save. No PDF library is used.

    python3 docs/reports/render_markdown_report.py \
      --source path/to/report.md --out /tmp/report.pdf

Metadata defaults to the first H1 and the front-matter style lines under it are
left untouched. Pass --title/--subtitle/--author/--date/--footer to override the
cover. Only the standard library and the two LocalTool CLIs are required.

Pinned tool versions this was authored against:

    wordcraft-cli 0.17.0
    pdfcraft-cli 0.20.0
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CACHE = Path.home() / ".cache" / "local-tool-mcp-demo"
APPLICATIONS = Path.home() / "Applications"

PAGE_WIDTH = 612.0
PAGE_HEIGHT = 792.0
MARGIN = 72.0
TOC_TOP = 130.0
TOC_LINE = 20.0
TOC_BOTTOM = 700.0
COVER_FONT = "helvetica"

DEFAULT_HEADER_FILL = "DCE6F1"
DEFAULT_HEADER_TEXT = "1F3864"
WORDCRAFT_TABLE_STYLE = "Table Grid"

HEADING_RE = re.compile(r"^(#{1,3})\s+(.*?)\s*#*\s*$")
LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
EMPHASIS_RE = re.compile(r"(?<!\w)[*_]{1,2}(.+?)[*_]{1,2}(?!\w)")


class ToolUnavailable(RuntimeError):
    """An LocalTool CLI is not installed where this host keeps it."""


def resolve_cli(name: str) -> Path:
    env = os.environ.get(f"{name.upper()}_CLI")
    candidates = [Path(env).expanduser()] if env else []
    candidates += [CACHE / name / f"{name}-cli", Path.home() / ".local" / "bin" / f"{name}-cli"]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK) and version_of(candidate):
            return candidate
    appimages = sorted(APPLICATIONS.glob(f"{name}-*-linux-x86_64.AppImage"))
    raise ToolUnavailable(
        f"no working {name}-cli (looked in {CACHE / name}, ~/.local/bin and "
        f"{len(appimages)} AppImage(s) in {APPLICATIONS}); set {name.upper()}_CLI"
    )


def version_of(cli: Path) -> str:
    try:
        result = subprocess.run([str(cli), "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    return text.splitlines()[0] if text else ""


def run(command: list[str], *, timeout: float = 600) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{command[0]} timed out after {timeout}s")
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{command[0]} could not run: {exc}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()[-8:]
        raise RuntimeError(f"{command[0]} failed ({result.returncode}):\n  " + "\n  ".join(detail))
    return result


def plain(text: str) -> str:
    """Approximate the rendered text a reader sees (for the contents page)."""
    text = LINK_RE.sub(r"\1", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = EMPHASIS_RE.sub(r"\1", text)
    return " ".join(text.replace("\\", "").split())


def _split_row(line: str) -> list[str]:
    """Split a Markdown table row on pipes that are not escaped or in code."""
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    cells: list[str] = []
    current: list[str] = []
    in_code = False
    index = 0
    while index < len(body):
        char = body[index]
        if char == "`":
            in_code = not in_code
            current.append(char)
        elif char == "|" and not in_code:
            cells.append("".join(current).strip())
            current = []
        elif char == "\\" and index + 1 < len(body) and body[index + 1] == "|":
            current.append("|")
            index += 1
        else:
            current.append(char)
        index += 1
    cells.append("".join(current).strip())
    return cells


def _findable(candidate: str) -> bool:
    """Skip cells whose rendered text WordCraft's Find may rewrite (links, markup)."""
    return 4 <= len(candidate) <= 180 and not any(
        marker in candidate for marker in ("http", "://", "<", ">", "|", "*", "`")
    )


def table_anchors(markdown: str) -> list[str]:
    """Pick one unique rendered cell per table so WordCraft's Find can select it."""
    blocks: list[list[str]] = []
    current: list[str] = []
    in_fence = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.lstrip().startswith("|"):
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)

    haystack = plain(markdown)
    anchors: list[str] = []
    for rows in blocks:
        cells: list[str] = []
        for row in rows:
            values = _split_row(row)
            if all(re.fullmatch(r":?-{3,}:?", value) for value in values if value):
                continue
            cells.extend(plain(value) for value in values)
        chosen = ""
        for candidate in sorted(set(cells), key=len, reverse=True):
            if not _findable(candidate):
                continue
            if haystack.count(candidate) == 1:
                chosen = candidate
                break
        if chosen:
            anchors.append(chosen)
    return anchors


def headings(markdown: str) -> list[dict]:
    found: list[dict] = []
    in_fence = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING_RE.match(line)
        if match:
            title = plain(match.group(2))
            if title:
                found.append({"level": len(match.group(1)), "title": title})
    return found


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def heading_pages(pages: list[str], found: list[dict]) -> list[int]:
    """Map every heading to its 1-based body page using PDFCraft's extracted text."""
    stripped = [[line.strip() for line in page.splitlines()] for page in pages]
    normalized = [[_normalize(line) for line in lines] for lines in stripped]

    def find(title: str, start: int) -> int | None:
        for number in range(start, len(stripped) + 1):
            if title in stripped[number - 1]:
                return number
        for number in range(start, len(stripped) + 1):
            if any(title in line for line in stripped[number - 1]):
                return number
        wanted = _normalize(title)
        for number in range(start, len(normalized) + 1):
            if any(line == wanted for line in normalized[number - 1]):
                return number
        for number in range(start, len(normalized) + 1):
            if any(wanted and wanted in line for line in normalized[number - 1]):
                return number
        # WordCraft wraps long headings onto consecutive lines. Rejoin 2..5
        # lines per page and look for the composed title.
        for number in range(start, len(normalized) + 1):
            lines = normalized[number - 1]
            for index in range(len(lines)):
                for span in range(2, 6):
                    if " ".join(lines[index:index + span]) == wanted:
                        return number
        for number in range(start, len(normalized) + 1):
            lines = normalized[number - 1]
            for index in range(len(lines)):
                for span in range(2, 6):
                    if wanted and wanted in " ".join(lines[index:index + span]):
                        return number
        return None

    resolved: list[int] = []
    start = 1
    for heading in found:
        page = find(heading["title"], start)
        if page is None:
            raise RuntimeError(f"heading {heading['title']!r} not found in the converted PDF")
        resolved.append(page)
        start = page
    return resolved


def toc_layout(count: int) -> dict:
    per_page = int((TOC_BOTTOM - TOC_TOP) // TOC_LINE) + 1
    pages = max(1, math.ceil(count / per_page))
    return {"per_page": per_page, "toc_pages": pages, "front_pages": 1 + pages}


def _wrapped_lines(text: str, size: float, width: float, *, bold: bool = False) -> int:
    """Estimate the lines PDFCraft's plain-text wrapper draws for a cover string."""
    per_char = size * (0.55 if bold else 0.5)
    limit = max(1, int(width / per_char))
    lines = 0
    for paragraph in text.splitlines() or [""]:
        current = 0
        lines += 1
        for word in paragraph.split():
            addition = len(word) + (1 if current else 0)
            if current and current + addition > limit:
                lines += 1
                current = len(word)
            else:
                current += addition
    return max(1, lines)


def assembly_steps(meta: dict, body: Path, final: Path, found: list[dict],
                   pages: list[int], layout: dict, total_pages: int) -> list[dict]:
    front = layout["front_pages"]
    steps: list[dict] = [{"tool": "doc_open", "args": {"path": str(body)}}]
    for number in range(1, front + 1):
        steps.append({"tool": "page_insert_blank", "args": {
            "doc": 1, "at": number, "width": PAGE_WIDTH, "height": PAGE_HEIGHT,
        }})

    title = meta["title"]
    subtitle = meta.get("subtitle", "")
    author = meta.get("author", "")
    date = meta.get("date", "")
    title_top = 200.0
    title_size = 30.0
    title_width = PAGE_WIDTH - 2 * MARGIN
    # PDFCraft wraps to the given width; reserve the wrapped height before the
    # subtitle so a long title cannot collide with it.
    title_lines = _wrapped_lines(title, title_size, title_width, bold=True)
    subtitle_top = title_top + title_lines * title_size * 1.25 + 18.0
    steps.append({"tool": "page_add_text", "args": {
        "doc": 1, "page": 1, "text": title, "at": [MARGIN, title_top], "size": title_size,
        "bold": True, "font": COVER_FONT, "width": title_width,
    }})
    for value, top, size in ((subtitle, subtitle_top, 15), (author, subtitle_top + 48, 12),
                             (date, subtitle_top + 70, 11)):
        if value:
            steps.append({"tool": "page_add_text", "args": {
                "doc": 1, "page": 1, "text": value, "at": [MARGIN, top], "size": size,
                "font": COVER_FONT, "width": PAGE_WIDTH - 2 * MARGIN,
            }})

    for toc_page in range(2, front + 1):
        steps.append({"tool": "page_add_text", "args": {
            "doc": 1, "page": toc_page, "text": "Contents", "at": [MARGIN, 90], "size": 18,
            "bold": True, "font": COVER_FONT, "width": PAGE_WIDTH - 2 * MARGIN,
        }})
    for index, heading in enumerate(found):
        toc_page = 2 + index // layout["per_page"]
        row = index % layout["per_page"]
        top = TOC_TOP + row * TOC_LINE
        indent = (heading["level"] - 1) * 16.0
        left = MARGIN + indent
        steps.append({"tool": "page_add_text", "args": {
            "doc": 1, "page": toc_page, "text": heading["title"], "at": [left, top],
            "size": 10.5, "font": COVER_FONT, "width": 430 - indent,
        }})
        steps.append({"tool": "page_add_text", "args": {
            "doc": 1, "page": toc_page, "text": str(front + pages[index]),
            "at": [520, top], "size": 10.5, "align": "right", "font": COVER_FONT,
            "width": 24,
        }})
        steps.append({"tool": "link_add", "args": {
            "doc": 1, "page": toc_page,
            "rect": [left, top - 2, 544, top + 14], "to_page": front + pages[index],
        }})

    steps += [
        {"tool": "page_number", "args": {
            "doc": 1, "from": 1, "to": total_pages, "start": 1, "style": "decimal",
        }},
        {"tool": "doc_header_footer", "args": {
            "doc": 1,
            "footer_left": meta.get("footer", ""),
            "footer_center": "Page <<1>> of <<n>>",
            "font_size": 9,
            "start_number": 2,
            "pages": list(range(2, total_pages + 1)),
        }},
        {"tool": "bookmark_add", "args": {"doc": 1, "title": "Cover", "page": 1, "position": 1}},
        {"tool": "bookmark_add", "args": {"doc": 1, "title": "Contents", "page": 2, "position": 2}},
    ]
    for key, value in (("Title", title), ("Author", author),
                       ("Subject", meta.get("subject", "")),
                       ("Keywords", meta.get("keywords", ""))):
        if value:
            steps.append({"tool": "doc_set_info", "args": {"doc": 1, "key": key, "value": value}})
    steps.append({"tool": "doc_save", "args": {"doc": 1, "path": str(final), "full": True}})
    return steps


def wordcraft_commands(anchors: list[str]) -> list[dict]:
    # One style update styles every table WordCraft imported from the Markdown.
    commands: list[dict] = [{
        "command": "table.modifyStyle",
        "params": {
            "style": WORDCRAFT_TABLE_STYLE,
            "wholeTable": {"fill": "FFFFFF", "size": 8.5},
            "headerRow": {
                "fill": DEFAULT_HEADER_FILL,
                "bold": True,
                "color": DEFAULT_HEADER_TEXT,
                "vAlign": "center",
            },
        },
    }]
    for anchor in anchors:
        commands += [
            {"command": "caret.docStart", "params": {}},
            {"command": "edit.find", "params": {"text": anchor, "matchCase": True, "special": False}},
            {"command": "select.collapse", "params": {}},
            {"command": "table.selectTable", "params": {}},
            {"command": "table.autofit", "params": {"mode": "window"}},
            {"command": "table.properties", "params": {"allowBreak": False}},
        ]
    commands.append({"command": "edit.goto", "params": {"paragraph": 1}})
    return commands


def first_h1(markdown: str) -> str:
    for line in markdown.splitlines():
        match = HEADING_RE.match(line)
        if match and len(match.group(1)) == 1:
            return plain(match.group(2))
    return "Report"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="Markdown source file")
    parser.add_argument("--out", help="PDF output path (default: alongside the source)")
    parser.add_argument("--title", help="cover title (default: first H1)")
    parser.add_argument("--subtitle", default="", help="cover subtitle")
    parser.add_argument("--author", default="", help="cover author")
    parser.add_argument("--date", default="", help="cover date")
    parser.add_argument("--subject", default="", help="PDF subject metadata")
    parser.add_argument("--keywords", default="", help="comma-separated PDF keywords")
    parser.add_argument("--footer", default="", help="left footer text on body pages")
    parser.add_argument("--work-dir", help="directory for intermediate files")
    parser.add_argument("--keep", action="store_true", help="keep intermediate build files")
    args = parser.parse_args(argv)

    source = Path(args.source).expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"missing source: {source}")
    output = Path(args.out).expanduser().resolve() if args.out else source.with_suffix(".pdf")
    output.parent.mkdir(parents=True, exist_ok=True)

    markdown = source.read_text(encoding="utf-8")
    meta = {
        "title": args.title or first_h1(markdown),
        "subtitle": args.subtitle,
        "author": args.author,
        "date": args.date,
        "subject": args.subject or args.title or first_h1(markdown),
        "keywords": args.keywords,
        "footer": args.footer,
    }

    try:
        wordcraft = resolve_cli("wordcraft")
        pdfcraft = resolve_cli("pdfcraft")
    except ToolUnavailable as exc:
        raise SystemExit(f"cannot run: {exc}")

    work = Path(args.work_dir).expanduser().resolve() if args.work_dir else Path(
        tempfile.mkdtemp(prefix="markdown-report-"))
    work.mkdir(parents=True, exist_ok=True)
    body = work / "report-wordcraft-body.pdf"
    final = work / "report-finished.pdf"

    anchors = table_anchors(markdown)
    wc_script = work / "wordcraft-steps.json"
    wc_script.write_text(json.dumps({
        "file": str(source),
        "commands": wordcraft_commands(anchors),
        "save": [str(body)],
    }, indent=2) + "\n", encoding="utf-8")
    run([str(wordcraft), "run", "--script", str(wc_script)], timeout=600)
    if not body.is_file():
        raise SystemExit(f"WordCraft did not write {body}")

    pages = run([str(pdfcraft), "text", str(body)], timeout=300).stdout.split("\f")
    if len(pages) > 1 and pages[-1].strip() == "":
        pages = pages[:-1]
    found = [h for h in headings(markdown) if h["level"] > 1] or headings(markdown)
    pages_for_headings = heading_pages(pages, found)
    layout = toc_layout(len(found))
    total_pages = layout["front_pages"] + len(pages)

    pc_script = work / "pdfcraft-steps.json"
    pc_script.write_text(json.dumps(assembly_steps(
        meta, body, final, found, pages_for_headings, layout, total_pages,
    ), indent=2) + "\n", encoding="utf-8")
    run([str(pdfcraft), "run", "--script", str(pc_script), "--report"], timeout=600)
    if not final.is_file():
        raise SystemExit(f"PDFCraft did not write {final}")

    if output != final:
        output.unlink(missing_ok=True)
        final.replace(output)
    print(json.dumps({
        "source": str(source),
        "pdf": str(output),
        "pages": total_pages,
        "body_pages": len(pages),
        "headings": len(found),
        "tables": len(anchors),
        "wordcraft": version_of(wordcraft),
        "pdfcraft": version_of(pdfcraft),
        "work": str(work) if (args.keep or args.work_dir) else None,
    }, indent=2))
    if not args.keep and not args.work_dir:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
