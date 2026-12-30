"""Lint and sync checks for the shared on-demand skills catalog.

``shared/skills/<category>/<skill>/SKILL.md`` is the library and
``org/SKILLS.md`` is its human index. Nothing loads a shared skill into a
prompt unless an agent links it by name (``agents.<name>.skills``), and the
link resolves to the same file; this module keeps the two sides from drifting.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

SHARED_PARTS = ("shared", "skills")
CATALOG_PARTS = ("org", "SKILLS.md")
SKILL_FILE_NAME = "SKILL.md"
REQUIRED_FRONTMATTER = (
    "name",
    "description",
    "when-to-load",
    "inputs",
    "outputs",
)
MAX_FRONTMATTER_KEYS = 6
BODY_LINE_CAP = 60


@dataclass(frozen=True)
class Finding:
    path: str
    rule: str
    message: str


def _relative(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _norm(value: str) -> str:
    return " ".join(value.split())


def _parse_frontmatter(text: str) -> tuple[dict[str, str] | None, list[str], list[str]]:
    """Return ``(keys, body_lines, errors)`` for a skill's YAML subset."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, lines, ["missing opening ---"]
    end: int | None = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
    if end is None:
        return None, lines, ["missing closing ---"]
    keys: dict[str, str] = {}
    errors: list[str] = []
    for offset, line in enumerate(lines[1:end], start=1):
        # Nested block mapping/list lines belong to a parent key such as
        # ``triggers:`` or ``paths:`` (SI-189), not another top-level key.
        if line[:1] in (" ", "\t") or line.lstrip().startswith("-"):
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition(":")
        if not separator or not key.strip():
            errors.append(f"line {offset + 1}: not a 'key: value' line")
            continue
        name = key.strip()
        if name in keys:
            errors.append(f"duplicate frontmatter key {name!r}")
        keys[name] = value.strip()
    return keys, lines[end + 1 :], errors


def _parse_tables(text: str) -> list[dict]:
    rows: list[dict] = []
    section = ""
    headers: list[str] | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            section = stripped[3:].strip()
            headers = None
            continue
        if not stripped.startswith("|"):
            headers = None
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if cells and all(cell and set(cell) <= set("-: ") for cell in cells):
            continue
        if headers is None:
            headers = [cell.lower() for cell in cells]
            continue
        if len(cells) != len(headers):
            continue
        rows.append(
            {
                "section": section,
                "headers": headers,
                "cells": dict(zip(headers, cells)),
            }
        )
    return rows


def _skill_name(cell: str) -> str:
    return cell.strip().strip("`").strip()


def _describe(keys: dict[str, str] | None) -> tuple[str, str]:
    if not keys:
        return "", ""
    return _norm(keys.get("name", "")), _norm(keys.get("description", ""))


def lint(root: Path | str) -> dict:
    """Check the shared skill files and every row in ``org/SKILLS.md``."""
    root = Path(root)
    findings: list[Finding] = []

    def add(path: Path | str, rule: str, message: str) -> None:
        if isinstance(path, Path):
            shown = _relative(root, path)
        else:
            shown = path
        findings.append(Finding(shown, rule, message))

    catalog_path = root.joinpath(*CATALOG_PARTS)
    shared_root = root.joinpath(*SHARED_PARTS)
    shared_files: list[Path] = []
    if shared_root.is_dir():
        try:
            shared_files = sorted(shared_root.rglob(SKILL_FILE_NAME))
        except OSError as exc:
            add(shared_root, "catalog", f"cannot scan shared skills: {exc}")

    shared_rows: list[tuple[str, str]] = []
    always_on_names: set[str] = set()
    always_on_paths: list[Path] = []
    all_rows = 0
    if not catalog_path.is_file():
        add(catalog_path, "catalog", "skills index is missing")
    else:
        try:
            catalog_text = catalog_path.read_text(encoding="utf-8")
        except OSError as exc:
            catalog_text = ""
            add(catalog_path, "catalog", f"cannot read skills index: {exc}")
        for row in _parse_tables(catalog_text):
            cells = row["cells"]
            if "skill" not in cells:
                continue
            name = _skill_name(cells["skill"])
            if not name:
                continue
            section = row["section"].lower()
            if "shared" in section:
                category = _skill_name(cells.get("category", ""))
                shared_rows.append((name, category))
                all_rows += 1
                expected = root.joinpath(*SHARED_PARTS) / category / name / SKILL_FILE_NAME
                if not expected.is_file():
                    add(
                        catalog_path,
                        "sync",
                        f"row `{name}` ({category or 'no category'}) has no file at"
                        f" {_relative(root, expected)}",
                    )
            elif "always-on" in section or "per-agent" in section:
                agent = _skill_name(cells.get("agent", ""))
                all_rows += 1
                expected = (
                    root
                    / "agents"
                    / agent
                    / ".github"
                    / "skills"
                    / name
                    / SKILL_FILE_NAME
                )
                if not expected.is_file():
                    add(
                        catalog_path,
                        "sync",
                        f"row `{name}` for {agent or 'no agent'} has no file at"
                        f" {_relative(root, expected)}",
                    )
                elif "always-on" in section:
                    always_on_names.add(name)
                    always_on_paths.append(expected)

    always_on_signatures: list[tuple[str, str, str]] = []
    for path in always_on_paths:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        keys, body_lines, _ = _parse_frontmatter(text)
        name, description = _describe(keys)
        body = _norm("\n".join(body_lines))
        always_on_signatures.append((name or path.parent.name, description, body))

    row_set = set(shared_rows)
    row_names: dict[str, list[str]] = {}
    for name, category in shared_rows:
        row_names.setdefault(name, []).append(category)

    seen_shared: dict[str, Path] = {}
    for path in shared_files:
        rel = path.relative_to(shared_root).parts if path.is_relative_to(shared_root) else ()
        if len(rel) != 3:
            add(
                path,
                "layout",
                "shared skill must live at shared/skills/<category>/<skill>/SKILL.md",
            )
            continue
        category, skill = rel[0], rel[1]
        try:
            raw = path.read_bytes()
        except OSError as exc:
            add(path, "ascii", f"cannot read skill: {exc}")
            continue
        if not raw.isascii():
            line_no = next(
                (index for index, line in enumerate(raw.splitlines(), start=1) if not line.isascii()),
                1,
            )
            add(path, "ascii", f"non-ASCII byte on line {line_no}")
        text = raw.decode("utf-8", errors="replace")
        keys, body_lines, parse_errors = _parse_frontmatter(text)
        for error in parse_errors:
            add(path, "frontmatter", error)
        if keys is None:
            keys = {}
        else:
            missing = [key for key in REQUIRED_FRONTMATTER if not keys.get(key)]
            if missing:
                add(path, "frontmatter", "missing required keys: " + ", ".join(missing))
            counted = [
                key
                for key in keys
                if key
                not in ("triggers", "trigger", "paths", "context_command")
            ]
            if len(counted) > MAX_FRONTMATTER_KEYS:
                add(
                    path,
                    "frontmatter",
                    f"{len(counted)} frontmatter keys exceeds the {MAX_FRONTMATTER_KEYS}-key cap",
                )
        name = keys.get("name", "")
        if name != skill:
            add(
                path,
                "frontmatter",
                f"name {name!r} must match directory {skill!r}",
            )
        if len(body_lines) > BODY_LINE_CAP:
            add(
                path,
                "body",
                f"body is {len(body_lines)} lines, over the {BODY_LINE_CAP}-line cap",
            )
        if (skill, category) not in row_set:
            add(
                catalog_path,
                "sync",
                f"shared skill `{skill}` ({category}) is not listed in org/SKILLS.md",
            )
        previous = seen_shared.get(skill)
        if previous is not None:
            add(
                path,
                "duplicate",
                f"skill name `{skill}` also lives at {_relative(root, previous)}",
            )
        else:
            seen_shared[skill] = path
        _, description = _describe(keys)
        body = _norm("\n".join(body_lines))
        duplicate_of = ""
        if skill in always_on_names or name in always_on_names:
            duplicate_of = skill
        elif description or body:
            for ao_name, ao_description, ao_body in always_on_signatures:
                if (description and description == ao_description) or (
                    body and body == ao_body
                ):
                    duplicate_of = ao_name
                    break
        if duplicate_of:
            add(
                path,
                "always-on-duplicate",
                f"restates always-on profile `{duplicate_of}`; keep the rule in its"
                " scoped .github/skills profile",
            )

    for name, categories in sorted(row_names.items()):
        if len(categories) > 1:
            add(
                catalog_path,
                "duplicate",
                f"skill `{name}` has multiple rows/categories: {', '.join(categories)}",
            )

    findings.sort(key=lambda finding: (finding.path, finding.rule, finding.message))
    return {
        "ok": not findings,
        "root": str(root),
        "skills": len(shared_files),
        "catalog_rows": all_rows,
        "count": len(findings),
        "findings": [asdict(finding) for finding in findings],
    }


def linked_shared_skill(home: Path, name: str) -> Path | None:
    """Path of the shared skill ``name`` under ``shared/skills/<category>/<name>``.

    Returns ``None`` when the name is blank, absent or unreadable.
    """
    if not name:
        return None
    shared_dir = Path(home).joinpath(*SHARED_PARTS)
    try:
        matches = sorted(
            path
            for path in shared_dir.glob(f"*/{name}/{SKILL_FILE_NAME}")
            if path.is_file()
        )
    except OSError:
        return None
    return matches[0] if matches else None


def materialize_linked_skills(
    home: Path, agent_name: str, linked_skills, runtime_dir: Path
) -> Path | None:
    """Overlay dir exposing linked shared skills to the CLI ``skill`` tool.

    The Copilot CLI discovers skills at ``<add-dir>/.github/skills/<name>/SKILL.md``.
    Linked shared skills live at ``shared/skills/<category>/<name>/SKILL.md``, so
    the runner passes an overlay directory as an extra ``--add-dir`` with one
    symlink per linked name. Profile skills keep precedence: the profile dir is
    added before the overlay and the CLI takes the first duplicate name.
    Returns ``None`` when there is nothing to expose.
    """
    names = [str(name).strip() for name in (linked_skills or []) if str(name).strip()]
    targets: dict[str, Path] = {}
    for name in dict.fromkeys(names):
        path = linked_shared_skill(home, name)
        if path is not None:
            targets[name] = path
    if not targets:
        return None
    overlay = Path(runtime_dir) / "skills" / str(agent_name)
    skills_dir = overlay.joinpath(".github", "skills")
    try:
        skills_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    # Drop stale entries for names no longer linked; leave the dir in place.
    try:
        for entry in skills_dir.iterdir():
            if entry.name in targets:
                continue
            if entry.is_symlink():
                entry.unlink()
                continue
            link = entry / SKILL_FILE_NAME
            if link.is_symlink():
                link.unlink()
            try:
                entry.rmdir()
            except OSError:
                pass
    except OSError:
        pass
    for name, target in targets.items():
        link_dir = skills_dir / name
        link = link_dir / SKILL_FILE_NAME
        try:
            if link.is_symlink() or link.exists():
                if link.resolve() == target.resolve():
                    continue
                link.unlink()
            elif not link_dir.is_dir():
                link_dir.mkdir(parents=True, exist_ok=True)
            os.symlink(target.resolve(), link)
        except OSError:
            continue
    return overlay


def render(report: dict) -> str:
    findings = report.get("findings") or []
    if not findings:
        return (
            f"skills catalog clean: {report.get('skills', 0)} shared skill(s),"
            f" {report.get('catalog_rows', 0)} catalog row(s)"
        )
    lines = [f"skills catalog: {len(findings)} finding(s)"]
    for finding in findings:
        lines.append(
            f"{finding['path']}: {finding['rule']}: {finding['message']}"
        )
    return "\n".join(lines)
