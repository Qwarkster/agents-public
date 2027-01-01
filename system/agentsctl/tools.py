"""Zero-LLM tool-recipe catalog and advisory handoff lint (SI-050).

The catalog is data, not prose: one checked-in JSON file maps a task to a
single preferred command, a one-line when-to-use, the expected output shape
and the owning doc.  ``agentsctl tools index`` renders it without a model run,
and ``agentsctl tools lint`` reports handoff scriptlets that re-invent a
catalogued command.  The lint is advisory: it never changes a run's outcome.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# Bundled next to the package so an editable install and a checked-out CLI see
# the same data.
CATALOG_PATH = Path(__file__).with_name("tool_recipes.json")
CATALOG_VERSION = 1
REQUIRED_FIELDS = ("id", "area", "when", "command", "output", "source")
HANDOFF_GLOBS = (
    "runtime/out/*/result.json",
    "agents/*/memory/journal/*.md",
)

class RecipeError(ValueError):
    """The catalog is missing or does not match the checked-in schema."""

def load_recipes(path: Path | str | None = None) -> list[dict]:
    """Load and validate the catalog; raise ``RecipeError`` on drift."""
    target = Path(path) if path is not None else CATALOG_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RecipeError(f"cannot read recipe catalog {target}: {exc}") from exc
    except ValueError as exc:
        raise RecipeError(f"recipe catalog {target} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise RecipeError("recipe catalog must be a JSON object")
    if raw.get("version") != CATALOG_VERSION:
        raise RecipeError(f"recipe catalog version must be {CATALOG_VERSION}")
    recipes = raw.get("recipes")
    if not isinstance(recipes, list) or not recipes:
        raise RecipeError("recipe catalog needs a non-empty 'recipes' list")

    seen: set[str] = set()
    for index, recipe in enumerate(recipes):
        where = f"recipe {index}"
        if not isinstance(recipe, dict):
            raise RecipeError(f"{where} must be an object")
        for field in REQUIRED_FIELDS:
            value = recipe.get(field)
            if not isinstance(value, str) or not value.strip():
                raise RecipeError(f"{where} needs a non-empty {field!r}")
        rid = recipe["id"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", rid):
            raise RecipeError(f"{where} id {rid!r} must be kebab-case")
        if rid in seen:
            raise RecipeError(f"duplicate recipe id {rid!r}")
        seen.add(rid)
        detect = recipe.get("detect", [])
        if not isinstance(detect, list) or not all(
            isinstance(item, str) and item.strip() for item in detect
        ):
            raise RecipeError(f"recipe {rid!r} detect must be a list of strings")
    return recipes

def _catalog_core(command: str) -> str:
    """The catalogued command without placeholders or leading ``./``."""
    return re.sub(r"\s+", " ", command.replace("./", "")).strip()

def index_payload(recipes: list[dict], area: str | None = None) -> dict:
    selected = [recipe for recipe in recipes if area is None or recipe["area"] == area]
    return {"version": CATALOG_VERSION, "area": area, "count": len(selected), "recipes": selected}

# Recipes the run prompt's preflight cheat-sheet surfaces, in order. The
# catalog stays the single source of truth: each line is the catalog command.
CHEAT_SHEET_RECIPE_IDS = (
    "finish",
    "backlog-add",
    "backlog-list",
    "outbox-send",
    "worktree-private",
    "memory-note",
    "memory-write",
    "artifact-add",
    "artifact-deliver",
    "pr-status",
)


def cheat_sheet(
    recipes: list[dict], ids: tuple[str, ...] = CHEAT_SHEET_RECIPE_IDS
) -> list[str]:
    """Commands for the prompt cheat-sheet, in catalog order, missing ids omitted."""
    by_id = {recipe["id"]: recipe for recipe in recipes}
    return [by_id[rid]["command"] for rid in ids if rid in by_id]


def render_index(recipes: list[dict], area: str | None = None) -> str:
    """Compact human index: id, when-to-use and the one command."""
    selected = [recipe for recipe in recipes if area is None or recipe["area"] == area]
    if not selected:
        return "no recipes" + (f" in area {area}" if area else "")
    id_width = max(len(recipe["id"]) for recipe in selected)
    lines = [f"{len(selected)} recipes"]
    for recipe in selected:
        lines.append(f"{recipe['id']:<{id_width}}  {recipe['when']}")
        lines.append(f"{'':<{id_width}}  {recipe['command']}")
    return "\n".join(lines)

_FENCE = re.compile(r"```[ \t]*(?:bash|sh|shell|console)?\s*\n(.*?)```", re.DOTALL)
_INLINE = re.compile(r"`([^`\n]+)`")

def _code_candidates(text: str) -> list[str]:
    """Shell-ish spans from fenced blocks and inline code, newlines flattened."""
    found: list[str] = []
    for block in _FENCE.findall(text):
        for line in block.splitlines():
            if line.strip():
                found.append(line.strip())
    for span in _INLINE.findall(text):
        found.append(span.strip())
    return found

def _looks_like_command(span: str) -> bool:
    return bool(
        re.search(
            r"(?:\bagentsctl\b|\bgh\b|\bgit\b|\bpython3?\b|\bcurl\b|\bjq\b|\bgrep\b|"
            r"\bsqlite3\b|\bpsql\b|\bfind\b|\bawk\b|\bsed\b|&&|\|\||\$\(|;\s)",
            span,
        )
    )

def lint_text(text: str, recipes: list[dict]) -> list[dict]:
    """Ad-hoc scriptlets in one handoff that a catalogued recipe covers."""
    findings: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for span in _code_candidates(text):
        if not _looks_like_command(span):
            continue
        if any(_catalog_core(recipe["command"]) in _catalog_core(span) for recipe in recipes):
            continue  # already the preferred command
        for recipe in recipes:
            if any(alias in span for alias in recipe.get("detect", [])):
                key = (recipe["id"], span)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(
                    {
                        "recipe": recipe["id"],
                        "scriptlet": span,
                        "suggested": recipe["command"],
                    }
                )
                break
    return findings

def _handoff_strings(value) -> list[str]:
    """Every string inside a handoff JSON document (summary, bodies, ...)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for child in value for item in _handoff_strings(child)]
    if isinstance(value, dict):
        return [item for child in value.values() for item in _handoff_strings(child)]
    return []

def _targets(paths: list[str], root: Path) -> list[Path]:
    if paths:
        found: list[Path] = []
        for raw in paths:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = root / candidate
            if candidate.is_dir():
                found.extend(sorted(path for path in candidate.rglob("*") if path.is_file()))
            elif candidate.is_file():
                found.append(candidate)
        return found
    found = []
    for pattern in HANDOFF_GLOBS:
        found.extend(sorted(root.glob(pattern)))
    return found

def lint_paths(paths: list[str] | None = None, root: Path | str | None = None,
               recipes: list[dict] | None = None) -> dict:
    """Scan handoff files (default: runtime results and journals) for findings."""
    recipes = recipes if recipes is not None else load_recipes()
    base = Path(root) if root is not None else Path.cwd()
    findings: list[dict] = []
    files = 0
    for path in _targets(paths or [], base):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files += 1
        if path.suffix == ".json":
            try:
                text = "\n".join(_handoff_strings(json.loads(text)))
            except ValueError:
                pass  # fall back to the raw text
        for finding in lint_text(text, recipes):
            finding["file"] = str(path)
            findings.append(finding)
    return {"files": files, "count": len(findings), "clean": not findings, "findings": findings}

def render_lint(report: dict) -> str:
    if report["clean"]:
        return f"clean: no ad-hoc scriptlets in {report['files']} handoff file(s)"
    lines = [
        f"advisory: {report['count']} ad-hoc scriptlet(s) in {report['files']} handoff file(s); "
        "a catalogued recipe exists"
    ]
    for finding in report["findings"]:
        lines.append(f"  {finding['file']}: {finding['scriptlet']}")
        lines.append(f"    use {finding['recipe']}: {finding['suggested']}")
    return "\n".join(lines)
