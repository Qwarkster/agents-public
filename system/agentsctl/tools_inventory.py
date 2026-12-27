"""Read-only tools/capabilities inventory backing ``GET /api/tools``.

The inventory is assembled per request from three checked-in sources:

* ``org/CAPABILITIES.md`` -- the role index table,
* ``agents/<name>/CAPABILITIES.md`` -- each role's capability sheet,
* ``system/agentsctl/tool_recipes.json`` -- the tool-recipe catalog.

Reads are bounded to those paths, rendered with the same closed-set markdown
renderer as ``/api/project-doc`` and never touch git, the database or env.
The payload shape is stable: missing sources degrade to empty lists with an
``errors`` entry instead of changing the response structure.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

from . import docs, tools

INDEX_PATH = "org/CAPABILITIES.md"
SHEET_TEMPLATE = "agents/{name}/CAPABILITIES.md"
SHEET_SOURCE = "agents/<name>/CAPABILITIES.md"
RECIPES_PATH = "system/agentsctl/tool_recipes.json"
SOURCE_SUMMARY = f"{INDEX_PATH}; {SHEET_SOURCE}; {RECIPES_PATH}"
SOURCES = {
    "index": INDEX_PATH,
    "sheets": SHEET_SOURCE,
    "recipes": RECIPES_PATH,
}
ROLE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_H2_RE = re.compile(r"<h2[^>]*>([\s\S]*?)</h2>", re.IGNORECASE)
_H1_RE = re.compile(r"<h1[^>]*>[\s\S]*?</h1>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]*>")
_SECTION_KEYS = {
    "what i do": "what",
    "purpose": "what",
    "skills and tools": "tools",
    "allowed actions": "tools",
    "boundaries": "boundaries",
    "non goals": "boundaries",
    "hand off to": "handoffs",
}


def _plain(fragment: str) -> str:
    text = html.unescape(_TAG_RE.sub(" ", fragment))
    return re.sub(r"\s+", " ", text).strip()


def _section_key(title: str) -> str:
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return _SECTION_KEYS.get(norm, "extra")


def parse_index(source: str) -> list[dict]:
    """Role rows from the markdown table in ``org/CAPABILITIES.md``."""
    rows: list[dict] = []
    seen: set[str] = set()
    for line in source.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 5:
            continue
        name = cells[0].strip("`").strip()
        if not ROLE_NAME_RE.fullmatch(name) or name in seen:
            continue
        seen.add(name)
        rows.append(
            {
                "name": name,
                "role": cells[1],
                "type": cells[2],
                "summary": cells[3],
            }
        )
    return rows


def parse_sheet(source: str) -> dict:
    """Preamble and level-2 capability sections rendered to safe HTML."""
    rendered = docs.render_markdown(source)
    heads = list(_H2_RE.finditer(rendered))
    preamble_end = heads[0].start() if heads else len(rendered)
    preamble = _H1_RE.sub("", rendered[:preamble_end], count=1).strip()
    capabilities: list[dict] = []
    for position, match in enumerate(heads):
        end = heads[position + 1].start() if position + 1 < len(heads) else len(rendered)
        title = _plain(match.group(1))
        capabilities.append(
            {
                "key": _section_key(title),
                "title": title,
                "html": rendered[match.end():end].strip(),
            }
        )
    return {"preamble": preamble, "capabilities": capabilities}


def _read_doc(home: Path, rel: str) -> tuple[str | None, str, bool]:
    """Bounded, symlink-safe read of one markdown doc under ``home``."""
    try:
        path = docs.resolve_doc(home, rel)
    except (docs.DocError, OSError) as exc:
        return None, str(exc), False
    try:
        with open(path, "rb") as handle:
            raw = handle.read(docs.MAX_READ_BYTES + 1)
        size = path.stat().st_size
    except OSError:
        return None, f"doc not readable: {rel}", False
    truncated = len(raw) > docs.MAX_READ_BYTES or size > docs.MAX_READ_BYTES
    raw = raw[: docs.MAX_READ_BYTES]
    if b"\x00" in raw:
        return None, f"not a text document: {rel}", truncated
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"not UTF-8 text: {rel}", truncated
    return text.replace("\r\n", "\n").replace("\r", "\n"), "", truncated


def _role_entry(home: Path, row: dict) -> dict:
    sheet = SHEET_TEMPLATE.format(name=row["name"])
    entry = {
        "name": row["name"],
        "role": row["role"],
        "type": row["type"],
        "summary": row["summary"],
        "sheet": sheet,
        "source": sheet,
        "available": False,
        "truncated": False,
        "error": "",
        "preamble": "",
        "capabilities": [],
    }
    text, error, truncated = _read_doc(home, sheet)
    if text is None:
        message = error or "capability sheet unavailable"
        entry["error"] = message if sheet in message else f"{sheet}: {message}"
        return entry
    parsed = parse_sheet(text)
    entry.update(
        available=True,
        truncated=truncated,
        preamble=parsed["preamble"],
        capabilities=parsed["capabilities"],
    )
    return entry


def _recipe_path(home: Path) -> Path:
    """The checkout's recipe catalog, or the bundled one when absent."""
    candidate = Path(home) / RECIPES_PATH
    try:
        if candidate.is_symlink():
            raise tools.RecipeError("recipe catalog must not be a symlink")
        if not candidate.exists():
            return tools.CATALOG_PATH
        if not candidate.resolve().is_relative_to(Path(home).resolve()):
            raise tools.RecipeError("recipe catalog escapes the org checkout")
    except OSError as exc:
        raise tools.RecipeError(f"cannot inspect recipe catalog: {exc}") from exc
    return candidate


def inventory_payload(home: Path | str, area: str | None = None) -> dict:
    """``GET /api/tools`` body: roles from the index and sheets plus recipes.

    ``version``, ``area``, ``count`` and ``recipes`` mirror
    ``./agentsctl tools index --json``; roles and source paths are additive.
    """
    home = Path(home)
    area = area.strip() if isinstance(area, str) and area.strip() else None
    errors: list[str] = []
    roles: list[dict] = []
    index_text, index_error, _ = _read_doc(home, INDEX_PATH)
    if index_text is None:
        errors.append(f"{INDEX_PATH}: {index_error or 'capability index unavailable'}")
    else:
        rows = parse_index(index_text)
        if not rows:
            errors.append(f"{INDEX_PATH}: no role rows found")
        roles = [_role_entry(home, row) for row in rows]
    try:
        recipes = tools.load_recipes(_recipe_path(home))
        recipe_index = tools.index_payload(recipes, area)
    except tools.RecipeError as exc:
        errors.append(f"{RECIPES_PATH}: {exc}")
        recipe_index = {
            "version": tools.CATALOG_VERSION,
            "area": area,
            "count": 0,
            "recipes": [],
        }
    return {
        "ok": True,
        "api_version": 1,
        "version": recipe_index["version"],
        "source": SOURCE_SUMMARY,
        "sources": dict(SOURCES),
        "area": area,
        "count": recipe_index["count"],
        "role_count": len(roles),
        "roles": roles,
        "recipes": recipe_index["recipes"],
        "errors": errors,
    }
