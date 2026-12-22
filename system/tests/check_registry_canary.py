"""CI guard: the test suite must never write to the ambient org registry.

The 2026-11-20 registry clobber happened because a fixture picked up the
ambient ``AGENTS_ORG_CONFIG`` (the live roster) and wrote a 36-byte stub over
it. Unit tests cannot detect that from the inside, so this harness runs the
whole suite with ``AGENTS_ORG_CONFIG`` pointing at a throwaway canary roster
and asserts the canary is byte-identical afterwards.

Run from the repo root:  python3 system/tests/check_registry_canary.py
Exit code 0 means "suite passed and left the canary untouched".
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CANARY_ROSTER = {
    "agents": {
        "canary-one": {"role": "Canary One"},
        "canary-two": {"role": "Canary Two"},
        "canary-three": {"role": "Canary Three"},
    },
    "sentinel": "registry-canary-do-not-edit",
}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="registry-canary-") as tmp:
        tmp_path = Path(tmp)
        canary = tmp_path / "canary.json"
        canary.write_text(json.dumps(CANARY_ROSTER), encoding="utf-8")
        canary.chmod(0o600)
        before = _digest(canary)

        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTS_")}
        env["AGENTS_ORG_CONFIG"] = str(canary)
        env["AGENTS_HOME"] = str(tmp_path / "home")
        env["PYTHONPATH"] = str(ROOT / "system") + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )

        print(f"registry-canary: running suite with AGENTS_ORG_CONFIG={canary}")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "system" / "tests" / "run_public_suite.py"), "-v"],
            cwd=str(ROOT),
            env=env,
        )
        if proc.returncode != 0:
            print("registry-canary: FAIL - test suite failed", file=sys.stderr)
            return proc.returncode

        after = _digest(canary)
        if after != before:
            print(
                "registry-canary: FAIL - the test suite rewrote the ambient org "
                "registry.\n"
                f"  canary: {canary}\n"
                f"  before: {before}\n"
                f"  after:  {after}\n"
                f"  contents now: {canary.read_text(encoding='utf-8', errors='replace')!r}\n"
                "A test fixture is resolving org_config_path from os.environ. "
                "Build settings with Settings.load(home, env={}) and drop ambient "
                "AGENTS_* overrides at import.",
                file=sys.stderr,
            )
            return 1

        print("registry-canary: OK - canary registry byte-identical after the suite")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
