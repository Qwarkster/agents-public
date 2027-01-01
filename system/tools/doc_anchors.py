#!/usr/bin/env python3
"""Reusable doc-anchor check, resolve and refresh helper.

Track 4 docs carry many ``path:line`` and ``path:line-range`` anchors.  Ad-hoc
scripts that resolved a basename by walking the working tree picked the wrong
file more than once (``guard-tool.py``, ``static/index.html``).  This helper
resolves anchors against the git-tracked file list for a named ref instead.

Commands::

    python3 system/tools/doc_anchors.py check docs/foo.md --ref origin/main
    python3 system/tools/doc_anchors.py resolve index.html --ref origin/main
    python3 system/tools/doc_anchors.py refresh docs/foo.md --base-ref <old>

Resolution rule (deterministic):

1. an exact repo-relative tracked path wins;
2. otherwise every tracked path equal to the name or ending in ``/<name>`` is a
   candidate; the winner is the one with the fewest path components, then the
   shortest path, then lexicographic order.  When more than one candidate
   exists the choice is reported as ambiguous with the full candidate list.

``check`` flags anchors whose target is unresolved or whose line range falls
outside the target file at ``--ref`` (exit 1 on any stale anchor).
``refresh`` maps anchors from ``--base-ref`` to ``--ref`` with a line diff and
optionally rewrites the markdown in the working tree (``--write``).
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])"
    r"([A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z][A-Za-z0-9]*)"
    r":(\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)"
    r"(?![\w-])"
)


class GitError(RuntimeError):
    """A git command needed by the helper failed."""


@dataclass
class Resolution:
    path: str
    candidates: list[str] = field(default_factory=list)


@dataclass
class Anchor:
    doc: str
    doc_line: int
    start: int
    end: int
    name: str
    spec: str

    @property
    def text(self) -> str:
        return f"{self.name}:{self.spec}"


def _git(repo: Path, *args: str, binary: bool = False):
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        timeout=120,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(detail or f"git {' '.join(args)} failed")
    if binary:
        return proc.stdout
    return proc.stdout.decode("utf-8", "replace")


def is_worktree(ref: str | None) -> bool:
    return ref in (None, "", "worktree", "-")


def tracked_files(repo: Path, ref: str | None = "HEAD") -> list[str]:
    """Tracked paths at ``ref`` (``git ls-files`` for the working tree)."""
    if is_worktree(ref):
        out = _git(repo, "ls-files", "-z")
    else:
        out = _git(repo, "ls-tree", "-r", "--name-only", "-z", str(ref))
    return [item for item in out.split("\0") if item]


def _rank(path: str) -> tuple[int, int, str]:
    return (path.count("/"), len(path), path)


def resolve(name: str, files: list[str]) -> Resolution | None:
    """Resolve a path or basename against ``files`` deterministically."""
    name = name.strip()
    while name.startswith("./"):
        name = name[2:]
    if not name:
        return None
    if name in files:
        return Resolution(name, [name])
    suffix = "/" + name
    candidates = sorted((path for path in files if path.endswith(suffix)), key=_rank)
    if not candidates:
        return None
    return Resolution(candidates[0], candidates)


def parse_spec(spec: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for part in spec.split(","):
        if "-" in part:
            start, end = part.split("-", 1)
            lo, hi = int(start), int(end)
        else:
            lo = hi = int(part)
        if lo < 1 or hi < lo:
            raise ValueError(f"invalid line range {part!r}")
        ranges.append((lo, hi))
    return ranges


def format_spec(ranges: list[tuple[int, int]]) -> str:
    parts = [f"{lo}-{hi}" if lo != hi else str(lo) for lo, hi in ranges]
    return ",".join(parts)


def _read_lines(repo: Path, ref: str | None, path: str, cache: dict) -> list[str] | None:
    key = (ref, path)
    if key in cache:
        return cache[key]
    lines: list[str] | None
    if is_worktree(ref):
        try:
            lines = (repo / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = None
    else:
        try:
            text = _git(repo, "show", f"{ref}:{path}")
            lines = text.splitlines()
        except GitError:
            lines = None
    cache[key] = lines
    return lines


def scan_anchors(doc: str, lines: list[str]) -> list[Anchor]:
    anchors: list[Anchor] = []
    for number, line in enumerate(lines, 1):
        for match in ANCHOR_RE.finditer(line):
            anchors.append(
                Anchor(
                    doc=doc,
                    doc_line=number,
                    start=match.start(1),
                    end=match.end(2),
                    name=match.group(1),
                    spec=match.group(2),
                )
            )
    return anchors


def _default_docs(repo: Path) -> list[str]:
    docs: list[str] = []
    for path in tracked_files(repo, "worktree"):
        if path.startswith("docs/") and path.endswith(".md"):
            if (repo / path).is_file():
                docs.append(path)
    return sorted(docs)


def check_docs(
    repo: Path,
    docs: list[str] | None = None,
    ref: str | None = "HEAD",
) -> dict:
    repo = Path(repo)
    docs = docs or _default_docs(repo)
    files = tracked_files(repo, ref)
    file_set = set(files)
    cache: dict = {}
    issues: list[dict] = []
    ambiguities: list[dict] = []
    total = 0

    for doc in docs:
        doc_path = Path(doc)
        if not doc_path.is_absolute():
            doc_path = repo / doc
        try:
            doc_lines = doc_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            issues.append({"doc": doc, "status": "missing-doc", "reason": str(exc)})
            continue
        for anchor in scan_anchors(doc, doc_lines):
            total += 1
            resolution = resolve(anchor.name, files)
            if resolution is None:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "status": "unresolved",
                        "reason": f"no tracked file at {ref} matches {anchor.name}",
                    }
                )
                continue
            if len(resolution.candidates) > 1:
                ambiguities.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "name": anchor.name,
                        "resolved": resolution.path,
                        "candidates": resolution.candidates,
                    }
                )
            # resolve() only consults the tracked list, so path must be present.
            assert resolution.path in file_set
            target_lines = _read_lines(repo, ref, resolution.path, cache)
            if target_lines is None:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": resolution.path,
                        "status": "missing-target",
                        "reason": f"could not read {resolution.path} at {ref}",
                    }
                )
                continue
            try:
                ranges = parse_spec(anchor.spec)
            except ValueError as exc:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": resolution.path,
                        "status": "invalid-range",
                        "reason": str(exc),
                    }
                )
                continue
            bad = [(lo, hi) for lo, hi in ranges if hi > len(target_lines)]
            if bad:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": resolution.path,
                        "status": "out-of-range",
                        "reason": (
                            f"line {format_spec(bad)} exceeds {len(target_lines)} "
                            f"line(s) in {resolution.path} at {ref}"
                        ),
                    }
                )

    return {
        "ref": ref,
        "docs": len(docs),
        "anchors": total,
        "stale": len(issues),
        "issues": issues,
        "ambiguous": ambiguities,
    }


def _line_map(old_lines: list[str], new_lines: list[str]) -> dict[int, int]:
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    mapping: dict[int, int] = {}
    for old_start, new_start, size in matcher.get_matching_blocks():
        for offset in range(size):
            mapping[old_start + offset + 1] = new_start + offset + 1
    return mapping


def _map_ranges(
    ranges: list[tuple[int, int]],
    old_lines: list[str],
    new_lines: list[str] | None,
) -> tuple[list[tuple[int, int]], str]:
    if new_lines is None:
        return [], "gone"
    mapping = _line_map(old_lines, new_lines)
    mapped: list[tuple[int, int]] = []
    missing = 0
    for lo, hi in ranges:
        points: list[int] = []
        for number in range(lo, hi + 1):
            if number in mapping:
                points.append(mapping[number])
            else:
                missing += 1
        if points:
            mapped.append((min(points), max(points)))
    if missing == 0 and len(mapped) == len(ranges):
        return mapped, "moved"
    if len(mapped) == len(ranges):
        return mapped, "partial"
    return mapped, "gone"


def refresh_docs(
    repo: Path,
    docs: list[str] | None = None,
    base_ref: str = "HEAD~1",
    ref: str | None = "worktree",
    write: bool = False,
) -> dict:
    repo = Path(repo)
    docs = docs or _default_docs(repo)
    base_files = tracked_files(repo, base_ref)
    target_files = tracked_files(repo, ref)
    base_cache: dict = {}
    target_cache: dict = {}
    changes: list[dict] = []
    issues: list[dict] = []
    replacements: dict[str, list[tuple[int, int, int, str]]] = {}
    total = 0

    for doc in docs:
        doc_path = Path(doc)
        if not doc_path.is_absolute():
            doc_path = repo / doc
        try:
            doc_lines = doc_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            issues.append({"doc": doc, "status": "missing-doc", "reason": str(exc)})
            continue
        for anchor in scan_anchors(doc, doc_lines):
            total += 1
            base_res = resolve(anchor.name, base_files)
            if base_res is None:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "status": "base-unresolved",
                        "reason": f"no tracked file at {base_ref} matches {anchor.name}",
                    }
                )
                continue
            target_res = resolve(anchor.name, target_files)
            if target_res is None:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": base_res.path,
                        "status": "gone",
                        "reason": f"target missing at {ref}",
                    }
                )
                continue
            try:
                ranges = parse_spec(anchor.spec)
            except ValueError as exc:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": base_res.path,
                        "status": "invalid-range",
                        "reason": str(exc),
                    }
                )
                continue
            old_lines = _read_lines(repo, base_ref, base_res.path, base_cache)
            if old_lines is None:
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": base_res.path,
                        "status": "base-missing-file",
                        "reason": f"could not read {base_res.path} at {base_ref}",
                    }
                )
                continue
            if any(hi > len(old_lines) for _, hi in ranges):
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": base_res.path,
                        "status": "base-out-of-range",
                        "reason": (
                            f"anchor exceeds {len(old_lines)} line(s) in "
                            f"{base_res.path} at {base_ref}"
                        ),
                    }
                )
                continue
            new_lines = _read_lines(repo, ref, target_res.path, target_cache)
            new_ranges, status = _map_ranges(ranges, old_lines, new_lines)
            if status == "gone":
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": target_res.path,
                        "status": "gone",
                        "reason": "anchored lines no longer map onto the target file",
                    }
                )
                continue
            if status == "partial":
                issues.append(
                    {
                        "doc": anchor.doc,
                        "doc_line": anchor.doc_line,
                        "anchor": anchor.text,
                        "target": target_res.path,
                        "status": "partial",
                        "reason": "only part of the anchored range maps onto the target file",
                    }
                )
            new_spec = format_spec(new_ranges)
            new_text = f"{target_res.path}:{new_spec}"
            if target_res.path == anchor.name and new_spec == anchor.spec:
                continue
            changes.append(
                {
                    "doc": anchor.doc,
                    "doc_line": anchor.doc_line,
                    "old": anchor.text,
                    "new": new_text,
                    "start": anchor.start,
                    "end": anchor.end,
                }
            )
            replacements.setdefault(doc, []).append(
                (anchor.doc_line, anchor.start, anchor.end, new_text)
            )

    written = 0
    if write and replacements:
        for doc, edits in replacements.items():
            doc_path = Path(doc)
            if not doc_path.is_absolute():
                doc_path = repo / doc
            original = doc_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            # Apply edits per line, right-to-left so earlier spans stay valid.
            by_line: dict[int, list[tuple[int, int, str]]] = {}
            for line_number, start, end, new_text in edits:
                by_line.setdefault(line_number, []).append((start, end, new_text))
            for line_number, line_edits in by_line.items():
                if line_number > len(original):
                    continue
                line = original[line_number - 1]
                for start, end, new_text in sorted(line_edits, reverse=True):
                    line = line[:start] + new_text + line[end:]
                original[line_number - 1] = line
            doc_path.write_text("".join(original), encoding="utf-8")
            written += len(edits)

    return {
        "base_ref": base_ref,
        "ref": ref,
        "docs": len(docs),
        "anchors": total,
        "changes": changes,
        "issues": issues,
        "written": written,
    }


def _print_check(report: dict) -> None:
    print(
        f"doc-anchors check: {report['anchors']} anchor(s) in {report['docs']} doc(s) "
        f"at {report['ref']}: {report['stale']} stale, {len(report['ambiguous'])} ambiguous"
    )
    for item in report["ambiguous"]:
        others = ", ".join(item["candidates"])
        print(
            f"  ambiguous {item['doc']}:{item['doc_line']} {item['name']} -> "
            f"{item['resolved']} (candidates: {others})"
        )
    for issue in report["issues"]:
        if "doc_line" in issue:
            print(
                f"  {issue['status'].upper()} {issue['doc']}:{issue['doc_line']} "
                f"{issue['anchor']} -- {issue['reason']}"
            )
        else:
            print(f"  {issue['status'].upper()} {issue['doc']} -- {issue['reason']}")


def _print_refresh(report: dict) -> None:
    mode = "written" if report["written"] else "dry-run"
    print(
        f"doc-anchors refresh: {report['anchors']} anchor(s) in {report['docs']} doc(s) "
        f"{report['base_ref']} -> {report['ref']}: {len(report['changes'])} update(s), "
        f"{len(report['issues'])} issue(s) ({mode})"
    )
    for change in report["changes"]:
        print(f"  UPDATE {change['doc']}:{change['doc_line']} {change['old']} -> {change['new']}")
    for issue in report["issues"]:
        if "doc_line" in issue:
            print(
                f"  {issue['status'].upper()} {issue['doc']}:{issue['doc_line']} "
                f"{issue['anchor']} -- {issue['reason']}"
            )
        else:
            print(f"  {issue['status'].upper()} {issue['doc']} -- {issue['reason']}")


def _resolve_command(repo: Path, names: list[str], ref: str | None) -> dict:
    files = tracked_files(repo, ref)
    results = []
    for name in names:
        resolution = resolve(name, files)
        results.append(
            {
                "name": name,
                "resolved": resolution.path if resolution else None,
                "candidates": resolution.candidates if resolution else [],
            }
        )
    return {"ref": ref, "results": results}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check, resolve or refresh path:line doc anchors against a git ref."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(target: argparse.ArgumentParser) -> None:
        target.add_argument("--repo", default=str(ROOT), help="repository root")
        target.add_argument(
            "--ref",
            default="HEAD",
            help="branch, tag or commit for resolution/checks (default: HEAD; 'worktree')",
        )
        target.add_argument("--json", action="store_true", help="machine-readable report")

    p_check = sub.add_parser("check", help="flag unresolved or out-of-range anchors")
    p_check.add_argument("docs", nargs="*", help="markdown files (default: docs/**/*.md)")
    add_common(p_check)

    p_resolve = sub.add_parser("resolve", help="resolve path/basename fragments deterministically")
    p_resolve.add_argument("names", nargs="+", help="path or basename fragment")
    add_common(p_resolve)

    p_refresh = sub.add_parser("refresh", help="map anchors from a base ref to the target ref")
    p_refresh.add_argument("docs", nargs="*", help="markdown files (default: docs/**/*.md)")
    p_refresh.add_argument("--base-ref", required=True, help="ref the anchors were written for")
    p_refresh.add_argument(
        "--write", action="store_true", help="rewrite the markdown files in the working tree"
    )
    add_common(p_refresh)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo = Path(args.repo)
    try:
        if args.command == "resolve":
            report = _resolve_command(repo, args.names, args.ref)
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                for item in report["results"]:
                    if item["resolved"]:
                        suffix = ""
                        if len(item["candidates"]) > 1:
                            suffix = f" (ambiguous: {', '.join(item['candidates'])})"
                        print(f"{item['name']} -> {item['resolved']}{suffix}")
                    else:
                        print(f"{item['name']} -> UNRESOLVED")
            return 0 if all(item["resolved"] for item in report["results"]) else 1
        if args.command == "check":
            report = check_docs(repo, args.docs or None, args.ref)
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                _print_check(report)
            return 1 if report["stale"] else 0
        if args.command == "refresh":
            report = refresh_docs(repo, args.docs or None, args.base_ref, args.ref, args.write)
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                _print_refresh(report)
            return 1 if report["issues"] else 0
    except GitError as exc:
        print(f"doc-anchors: git error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
