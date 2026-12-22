"""Contracts for the tracked-tree Upstream bearing guard.

Run with:  python3 -m pytest system/tests/test_bearing_guard.py
    or:    python3 -m unittest system.tests.test_bearing_guard -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system" / "tools"))

import check_bearing  # noqa: E402

TOKEN = "SYNTHETIC-TOKEN-ABCDEF"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    )


class OtBearingGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        self.patterns = self.root / "patterns.txt"
        self.patterns.write_text(f"\\b{TOKEN}\\b\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, relative: str, text: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_main(self, *args: str) -> tuple[int, str]:
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = check_bearing.main(
                ["--repo", str(self.repo), "--patterns", str(self.patterns), *args]
            )
        return code, out.getvalue()

    def test_clean_tree_exits_zero(self) -> None:
        self.write("README.md", "nothing to see\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertIn("clean", out)

    def test_bearing_file_exits_one_and_names_the_path(self) -> None:
        self.write("notes/leak.md", f"customer {TOKEN}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

        code, out = self.run_main()
        self.assertEqual(code, 1, out)
        self.assertIn("notes/leak.md", out)

    def test_known_benign_paths_are_excluded(self) -> None:
        for relative in check_bearing.KNOWN_BENIGN:
            self.write(relative, f"quoted false positive: {TOKEN}\n")
        self.write("README.md", "clean\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertIn("clean", out)

    def test_missing_pattern_file_is_a_noop(self) -> None:
        self.patterns.unlink()
        self.write("notes/leak.md", f"customer {TOKEN}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertIn("skipped", out)

    def test_ref_scan_reads_the_commit_and_strips_the_prefix(self) -> None:
        self.write("notes/leak.md", f"customer {TOKEN}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "rm", "-q", "notes/leak.md")
        git(self.repo, "commit", "-qm", "redact")

        code, out = self.run_main("--json", "--ref", "HEAD")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["hits"], [])

    def test_non_git_directory_is_an_error(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        report = check_bearing.scan(plain, self.patterns)
        self.assertEqual(report["status"], "error")
        self.assertTrue(report["reason"])


if __name__ == "__main__":
    unittest.main()
