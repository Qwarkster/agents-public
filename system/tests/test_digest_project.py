"""SI-143: project-aware ``agentsctl digest`` grouping.

A task naming a project is grouped under a project line carrying the project's
last merged PR, open-PR count and notes index line. A task naming no project
renders byte-identically to the flat digest.

Run with:  python3 -m unittest system.tests.test_digest_project -v
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_core import OrgTestCase  # noqa: E402

NOTES = "# delve notes\n\nRound two plan lives in PLAN.md.\n"


class DigestProjectTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.backlog_path = self.home / "org" / "SELF-IMPROVEMENT.md"
        self.project_dir = self.home / "projects" / "delve"
        notes = self.project_dir / "notes"
        notes.mkdir(parents=True)
        (notes / "README.md").write_text(NOTES, encoding="utf-8")
        self.write_org(with_project=True)

    def write_org(self, *, with_project: bool) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        projects = {}
        if with_project:
            projects["delve"] = {
                "repo": "example-org/delve",
                "path": str(self.project_dir),
                "site": "home",
                "lead": "pm",
                "contributors": ["main"],
            }
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}, "pm": {}}, "projects": projects, "schedules": []}),
            encoding="utf-8",
        )

    def args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "agent": "main",
            "json": False,
            "max_bytes": cli.DIGEST_DEFAULT_BYTES,
            "no_prs": False,
            "file": str(self.backlog_path),
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def run_digest(self, **overrides) -> tuple[int, str]:
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            code = cli.cmd_digest(self.args(**overrides))
        return code, out.getvalue()

    @staticmethod
    def fake_gh(args: list[str]):
        repo = args[args.index("-R") + 1]
        state = args[args.index("--state") + 1]
        if repo != "example-org/delve":
            return []
        if state == "open":
            return [
                {"number": 42, "title": "open UI work", "url": "https://example.test/pr/42"},
                {"number": 43, "title": "docs", "url": "https://example.test/pr/43"},
            ]
        if state == "merged":
            return [
                {
                    "number": 41,
                    "title": "land auth",
                    "url": "https://example.test/pr/41",
                    "mergedAt": "2026-12-15T10:00:00Z",
                }
            ]
        return []

    def test_task_naming_project_shows_project_line(self) -> None:
        self.enqueue(subject="delve auth work", project="delve")
        with mock.patch.object(cli, "_gh_json_optional", side_effect=self.fake_gh):
            code, text = self.run_digest()
        self.assertEqual(code, 0)
        self.assertIn("project delve  open=2  last merged #41 land auth", text)
        self.assertIn("notes=notes/README.md: # delve notes", text)
        # The task itself is grouped under the project line, indented deeper.
        self.assertIn("      msg_", text)

    def test_project_line_uses_inferred_subject_path(self) -> None:
        self.enqueue(subject=f"fix {self.project_dir}/src/main.rs")
        with mock.patch.object(cli, "_gh_json_optional", side_effect=self.fake_gh):
            code, text = self.run_digest()
        self.assertEqual(code, 0)
        self.assertIn("project delve  open=2  last merged #41", text)

    def test_json_carries_project_entry(self) -> None:
        self.enqueue(subject="delve auth work", project="delve")
        with mock.patch.object(cli, "_gh_json_optional", side_effect=self.fake_gh):
            code, text = self.run_digest(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(text)
        self.assertEqual(payload["inbox"]["items"][0]["project"], "delve")
        project = payload["projects"][0]
        self.assertEqual(project["slug"], "delve")
        self.assertEqual(project["open"], 2)
        self.assertEqual(project["last_merged"]["number"], 41)
        self.assertEqual(project["notes"]["path"], "notes/README.md")
        self.assertEqual(project["notes"]["line"], "# delve notes")

    def test_no_project_task_is_byte_identical(self) -> None:
        self.enqueue(subject="do a thing")
        with mock.patch("agentsctl.db.iso", return_value="2026-12-15T12:00:00Z"):
            baseline_code, baseline = self.run_digest()
            self.write_org(with_project=True)
            with_project_code, with_project = self.run_digest()
        self.assertEqual(baseline_code, 0)
        self.assertEqual(with_project_code, 0)
        self.assertEqual(baseline, with_project)
        self.assertNotIn("project ", baseline)

        with mock.patch("agentsctl.db.iso", return_value="2026-12-15T12:00:00Z"):
            code, text = self.run_digest(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(text)
        self.assertNotIn("projects", payload)
        self.assertNotIn("project", payload["inbox"]["items"][0])

    def test_projects_stay_bounded_in_json(self) -> None:
        self.enqueue(subject="delve auth work", project="delve")
        with mock.patch.object(cli, "_gh_json_optional", side_effect=self.fake_gh):
            code, text = self.run_digest(json=True, max_bytes=500)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(text.encode("utf-8")), 500)
        payload = json.loads(text)
        self.assertTrue(payload["truncated"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
