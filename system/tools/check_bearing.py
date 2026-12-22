#!/usr/bin/env python3
"""Tracked-tree Upstream bearing guard.

Scans the tracked tree for the org's Upstream sweep pattern set so a redaction
regression is caught before it ships. The pattern set is a host-local, mode-0600
file and is never committed; when it is absent the guard reports ``skipped`` and
exits 0, so CI and fresh clones stay green.

    python3 system/tools/check_bearing.py            # working tree
    python3 system/tools/check_bearing.py --ref HEAD # one commit
    python3 system/tools/check_bearing.py --json

Exit codes: 0 = clean or skipped, 1 = bearing file, 2 = git/pattern error.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATTERNS = Path.home() / ".cache" / "private-quarantine" / "sweep-patterns.txt"
PATTERNS_ENV = "PRIVATE_SWEEP_PATTERNS"

# Tracked files that match the pattern set but carry no identifier. Excluded by
# pathspec; never edited or deleted, so the record stays intact.
KNOWN_BENIGN: dict[str, str] = {}


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def pattern_file() -> Path:
    override = os.environ.get(PATTERNS_ENV)
    return Path(override).expanduser() if override else DEFAULT_PATTERNS


def patterns_available(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def scan(repo: Path, patterns: Path, ref: str | None = None) -> dict:
    result: dict = {
        "repo": str(repo),
        "patterns": str(patterns),
        "ref": ref or "worktree",
        "excluded": sorted(KNOWN_BENIGN),
    }
    if not patterns_available(patterns):
        result.update(status="skipped", reason=f"pattern file absent: {patterns}", hits=[])
        return result

    args = ["grep", "-l", "-I", "-E", "-f", str(patterns)]
    if ref:
        args.append(ref)
    args.append("--")
    args.append(".")
    args.extend(f":(exclude,literal){path}" for path in KNOWN_BENIGN)

    proc = _git(repo, *args)
    if proc.returncode not in (0, 1):
        result.update(
            status="error",
            reason=(proc.stderr or proc.stdout or "git grep failed").strip(),
            hits=[],
        )
        return result

    hits = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if ref:
        prefix = f"{ref}:"
        hits = [hit[len(prefix):] if hit.startswith(prefix) else hit for hit in hits]
    result.update(status="bearing" if hits else "clean", hits=hits)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when a tracked file still matches the Upstream sweep patterns."
    )
    parser.add_argument("--repo", default=str(ROOT), help="repository root (default: org root)")
    parser.add_argument(
        "--patterns",
        default=None,
        help=f"pattern file (default: ${PATTERNS_ENV} or {DEFAULT_PATTERNS})",
    )
    parser.add_argument("--ref", default=None, help="scan one commit instead of the working tree")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args(argv)

    patterns = Path(args.patterns).expanduser() if args.patterns else pattern_file()
    report = scan(Path(args.repo), patterns, args.ref)

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif report["status"] == "skipped":
        print(f"ot-bearing: skipped ({report['reason']})")
    elif report["status"] == "error":
        print(f"ot-bearing: error: {report['reason']}", file=sys.stderr)
    elif report["hits"]:
        print(f"ot-bearing: {len(report['hits'])} file(s) match the Upstream sweep patterns:")
        for hit in report["hits"]:
            print(f"  {hit}")
        print("Redact or quarantine the content; do not add real hits to KNOWN_BENIGN.")
    else:
        print(f"ot-bearing: clean ({len(KNOWN_BENIGN)} known-benign exclusion(s))")

    return {"skipped": 0, "clean": 0, "bearing": 1, "error": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
