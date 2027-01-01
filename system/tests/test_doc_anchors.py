"""Contracts for the reusable doc-anchor helper (system/tools/doc_anchors.py).

Run with:  python3 -m unittest system.tests.test_doc_anchors -v
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system" / "tools"))

import doc_anchors  # noqa: E402


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


class DocAnchorsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "checkout", "-q", "-b", "main")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, relative: str, text: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", message)
        return git(self.repo, "rev-parse", "HEAD").strip()

    def run_main(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doc_anchors.main([args[0], "--repo", str(self.repo), *args[1:]])
        return code, out.getvalue()

    def seed_ambiguous_tree(self) -> None:
        self.write("system/agentsctl/static/index.html", "<p>panel</p>\n")
        self.write("system/agentsctl/static/panel/index.html", "<p>nested</p>\n")
        self.write("shared/templates/project/static/index.html", "<p>template</p>\n")
        self.write("system/hooks/guard-tool.py", "one\ntwo\nthree\n")
        self.commit("seed")

    def test_ambiguous_basename_resolves_deterministically(self) -> None:
        self.seed_ambiguous_tree()
        files = doc_anchors.tracked_files(self.repo, "main")
        first = doc_anchors.resolve("index.html", files)
        self.assertIsNotNone(first)
        assert first is not None
        # Fewest path components wins; the full candidate list stays visible.
        self.assertEqual(first.path, "system/agentsctl/static/index.html")
        self.assertEqual(len(first.candidates), 3)
        self.assertEqual(first.candidates, sorted(first.candidates, key=doc_anchors._rank))
        self.assertEqual(doc_anchors.resolve("index.html", list(reversed(files))).path, first.path)

    def test_exact_tracked_path_wins(self) -> None:
        self.seed_ambiguous_tree()
        files = doc_anchors.tracked_files(self.repo, "main")
        resolved = doc_anchors.resolve("system/agentsctl/static/panel/index.html", files)
        assert resolved is not None
        self.assertEqual(resolved.path, "system/agentsctl/static/panel/index.html")
        self.assertEqual(resolved.candidates, ["system/agentsctl/static/panel/index.html"])

    def test_resolve_command_prints_candidates_and_is_json_serializable(self) -> None:
        self.seed_ambiguous_tree()
        code, out = self.run_main("resolve", "index.html", "missing.py", "--ref", "main", "--json")
        self.assertEqual(code, 1, out)
        report = json.loads(out)
        by_name = {item["name"]: item for item in report["results"]}
        self.assertEqual(
            by_name["index.html"]["resolved"], "system/agentsctl/static/index.html"
        )
        self.assertEqual(len(by_name["index.html"]["candidates"]), 3)
        self.assertIsNone(by_name["missing.py"]["resolved"])

    def test_check_reports_ok_and_flags_stale_anchor_against_named_branch(self) -> None:
        self.write("system/hooks/guard-tool.py", "one\ntwo\nthree\n")
        self.write("docs/guide.md", "See guard-tool.py:2 for the rule.\n")
        self.commit("base")
        code, out = self.run_main("check", "docs/guide.md", "--ref", "main", "--json")
        self.assertEqual(code, 0, out)
        report = json.loads(out)
        self.assertEqual(report["anchors"], 1)
        self.assertEqual(report["stale"], 0)

        self.write("docs/stale.md", "gone guard-tool.py:99 and nope.py:1\n")
        self.commit("stale doc")
        code, out = self.run_main("check", "docs/stale.md", "--ref", "main", "--json")
        self.assertEqual(code, 1, out)
        report = json.loads(out)
        statuses = {item["status"] for item in report["issues"]}
        self.assertEqual(statuses, {"out-of-range", "unresolved"})

        # The same anchor verified against a shorter branch is stale there.
        git(self.repo, "checkout", "-q", "-b", "short")
        self.write("system/hooks/guard-tool.py", "only-one\n")
        self.commit("shorten")
        code, out = self.run_main("check", "docs/guide.md", "--ref", "short", "--json")
        self.assertEqual(code, 1, out)
        issue = json.loads(out)["issues"][0]
        self.assertEqual(issue["status"], "out-of-range")
        self.assertEqual(issue["target"], "system/hooks/guard-tool.py")

    def test_refresh_maps_moved_lines_and_can_write_doc(self) -> None:
        self.write("system/hooks/guard-tool.py", "one\ntwo\nthree\n")
        self.write("docs/guide.md", "Rule at guard-tool.py:2.\n")
        base = self.commit("base")
        git(self.repo, "checkout", "-q", "-b", "shifted")
        self.write("system/hooks/guard-tool.py", "header\nanother\none\ntwo\nthree\n")
        self.commit("shift")

        code, out = self.run_main(
            "refresh", "docs/guide.md", "--base-ref", base, "--ref", "shifted", "--json"
        )
        self.assertEqual(code, 0, out)
        report = json.loads(out)
        self.assertEqual(len(report["changes"]), 1)
        self.assertEqual(report["changes"][0]["new"], "system/hooks/guard-tool.py:4")
        self.assertIn("guard-tool.py:2", (self.repo / "docs/guide.md").read_text())

        code, out = self.run_main(
            "refresh",
            "docs/guide.md",
            "--base-ref",
            base,
            "--ref",
            "shifted",
            "--write",
            "--json",
        )
        self.assertEqual(code, 0, out)
        self.assertIn("system/hooks/guard-tool.py:4", (self.repo / "docs/guide.md").read_text())

    def test_refresh_flags_gone_anchor(self) -> None:
        self.write("system/hooks/guard-tool.py", "one\ntwo\nthree\n")
        self.write("docs/guide.md", "Rule at guard-tool.py:3.\n")
        base = self.commit("base")
        git(self.repo, "checkout", "-q", "-b", "rewritten")
        self.write("system/hooks/guard-tool.py", "completely\ndifferent\ntext\n")
        self.commit("rewrite")
        code, out = self.run_main(
            "refresh", "docs/guide.md", "--base-ref", base, "--ref", "rewritten", "--json"
        )
        self.assertEqual(code, 1, out)
        report = json.loads(out)
        self.assertEqual(report["issues"][0]["status"], "gone")


if __name__ == "__main__":
    unittest.main()
