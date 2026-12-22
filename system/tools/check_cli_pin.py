#!/usr/bin/env python3
"""CI guard for the pinned Copilot CLI version (item 7).

This cannot call ``copilot --version`` on a runner that does not install the
CLI, so it guards what CI can prove: the pin file is a valid stable semver,
every per-lane trial override is a valid version string, selfcheck exposes the
version checks, and the runner keeps ``--no-auto-update`` so a host cannot
silently drift mid-run.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIN = ROOT / "system" / "config" / "copilot-version.txt"
ORG = ROOT / "system" / "config" / "org.json"
SELFCHECK = ROOT / "system" / "agentsctl" / "selfcheck.py"
RUNNER = ROOT / "system" / "agentsctl" / "runner.py"
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
LANE_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$")


def main() -> int:
    errors: list[str] = []
    try:
        version = PIN.read_text(encoding="utf-8").strip()
    except OSError as exc:
        errors.append(f"cannot read {PIN}: {exc}")
        version = ""
    if not SEMVER.match(version):
        errors.append(f"{PIN} must contain one semver line, got {version!r}")
    if "_check_cli_version" not in SELFCHECK.read_text(encoding="utf-8"):
        errors.append("selfcheck.py lost the cli_version check")
    if "_check_cli_lanes" not in SELFCHECK.read_text(encoding="utf-8"):
        errors.append("selfcheck.py lost the per-lane cli check")
    try:
        agents = json.loads(ORG.read_text(encoding="utf-8")).get("agents") or {}
    except (OSError, ValueError) as exc:
        errors.append(f"cannot read per-lane overrides from {ORG}: {exc}")
        agents = {}
    for name, entry in agents.items():
        lane = entry.get("cli_version") if isinstance(entry, dict) else None
        if lane is None:
            continue
        if not isinstance(lane, str) or not LANE_SEMVER.match(lane):
            errors.append(f"agents.{name}.cli_version must be a version like 1.0.118-2, got {lane!r}")
    if "--no-auto-update" not in RUNNER.read_text(encoding="utf-8"):
        errors.append("runner.py lost --no-auto-update")
    if errors:
        for error in errors:
            print(f"FAIL cli-pin: {error}", file=sys.stderr)
        return 1
    print(f"ok cli-pin: {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
