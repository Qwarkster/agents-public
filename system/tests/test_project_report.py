"""SI-155: one bounded brief per project via `agentsctl report --project <slug>`.

Run with:  python3 -m unittest system.tests.test_project_report -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import (  # noqa: E402
    cli,
    db,
    metrics,
    metrics_v2,
    project_report,
    shadow,
)
from agentsctl.config import Settings  # noqa: E402


class ProjectReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.delve = self.home / "projects" / "delve"
        self.labyrinth = self.home / "projects" / "labyrinth"
        (self.delve / "notes").mkdir(parents=True)
        (self.labyrinth / "notes").mkdir(parents=True)
        (self.delve / "notes" / "README.md").write_text(
            "# delve notes\n", encoding="utf-8"
        )
        (self.labyrinth / "notes" / "PLAN.md").write_text(
            "# plan\n", encoding="utf-8"
        )
        (self.labyrinth / "notes" / "INTAKE.md").write_text(
            "# intake\n", encoding="utf-8"
        )
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True)
        config_dir.joinpath("org.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "main": {"role": "Lead"},
                        "pm": {"role": "Lead"},
                        "ops": {"role": "Ops"},
                    },
                    "projects": {
                        "delve": {
                            "repo": "example-org/delve",
                            "path": str(self.delve),
                            "lead": "pm",
                            "contributors": ["ops"],
                        },
                        "labyrinth": {
                            "repo": "example-org/labyrinth",
                            "path": str(self.labyrinth),
                            "lead": "pm",
                            "contributors": ["ops"],
                        },
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        self.settings = Settings.load(self.home, env={})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        stamp = db.iso(started)
        rows = (
            ("msg_delve", "delve", "r_delve", {"inputTokens": 1000, "outputTokens": 100}),
            ("msg_agents", "agents", "r_agents", {"inputTokens": 5000, "outputTokens": 500}),
        )
        for message_id, project, run_id, tokens in rows:
            conn.execute(
                "INSERT INTO messages (id, root_id, sender, recipient, type, project,"
                " subject, created_at, updated_at) VALUES (?, ?, 'pm', 'ops',"
                " 'task', ?, 'task', ?, ?)",
                (message_id, message_id, project, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO runs (id, message_id, agent, project, status,"
                " tokens_json, started_at, ended_at) VALUES (?, ?, 'ops', ?,"
                " 'completed', ?, ?, ?)",
                (run_id, message_id, project, json.dumps(tokens), stamp, stamp),
            )
        conn.commit()
        expected = metrics.snapshot(
            conn, days=7, home=self.settings.home, project="delve"
        )["cost"]["est_usd"]
        conn.close()
        return expected

    def _run(self, *argv: str, gh=None):
        out, err = io.StringIO(), io.StringIO()
        if gh is None:
            gh = lambda argv: []  # noqa: E731
        with mock.patch.object(cli, "_gh_json_optional", side_effect=gh):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(
                    ["--home", str(self.home), "report", *argv]
                )
        return code, out.getvalue(), err.getvalue()

    def _assert_cited(self, text: str) -> None:
        self.assertTrue(text.endswith("\n"))
        for line in text.splitlines():
            self.assertTrue(line.strip(), "blank line without a citation")
            first = line.split(" ", 1)[0]
            if first.startswith("#") and first[1:].isdigit():
                continue
            self.assertTrue(
                Path(first).is_absolute(),
                f"line lacks path or #<pr> citation: {line!r}",
            )

    def _fake_gh(self, merged, opened):
        def fake(argv):
            state = argv[argv.index("--state") + 1] if "--state" in argv else ""
            return merged if state == "merged" else opened

        return fake

    def test_parser_exposes_project_report_without_subcommand(self) -> None:
        args = cli.build_parser().parse_args(
            ["report", "--project", "delve"]
        )
        self.assertIs(args.func, cli.cmd_report)
        self.assertEqual(args.project, "delve")
        self.assertIsNone(args.report_command)

    def test_brief_includes_registry_merged_open_spend_and_notes(self) -> None:
        expected_spend = self._seed()
        merged = [
            {
                "number": 10,
                "title": "older merge",
                "url": "https://github.com/example-org/delve/pull/10",
                "mergedAt": "2026-12-01T10:00:00Z",
            },
            {
                "number": 12,
                "title": "newest merge",
                "url": "https://github.com/example-org/delve/pull/12",
                "mergedAt": "2026-12-14T10:00:00Z",
            },
        ]
        opened = [
            {
                "number": 21,
                "title": "open feature",
                "url": "https://github.com/example-org/delve/pull/21",
            }
        ]
        code, out, err = self._run(
            "--project", "delve", gh=self._fake_gh(merged, opened)
        )
        self.assertEqual(code, 0, err)
        self.assertLess(len(out.encode("utf-8")), project_report.MAX_BYTES)
        self.assertIn(f"{self.delve} project=delve", out)
        self.assertIn("repo=example-org/delve", out)
        self.assertIn("#12 merged", out)
        self.assertNotIn("#10 merged", out)
        self.assertIn("#21 open", out)
        self.assertIn("open_prs=1", out)
        self.assertIn(f"7d_spend=${expected_spend:.4f}", out)
        self.assertIn(f"{self.delve / 'notes' / 'README.md'} notes_index", out)
        self._assert_cited(out)

    def test_brief_is_bounded_and_open_prs_are_dropped_whole(self) -> None:
        self._seed()
        opened = [
            {
                "number": number,
                "title": "a very long open pull request title " * 4,
                "url": f"https://github.com/example-org/delve/pull/{number}",
            }
            for number in range(1, 101)
        ]
        code, out, err = self._run(
            "--project", "delve",
            gh=self._fake_gh([], opened),
        )
        self.assertEqual(code, 0, err)
        self.assertLess(len(out.encode("utf-8")), project_report.MAX_BYTES)
        self.assertIn("open_prs=100", out)
        self.assertIn("open_prs_omitted=", out)
        self._assert_cited(out)

    def test_project_with_no_runs_still_prints_registry_line(self) -> None:
        code, out, err = self._run(
            "--project", "labyrinth",
            gh=self._fake_gh([], []),
        )
        self.assertEqual(code, 0, err)
        self.assertLess(len(out.encode("utf-8")), project_report.MAX_BYTES)
        self.assertIn(f"{self.labyrinth} project=labyrinth", out)
        self.assertIn("open_prs=0", out)
        self.assertIn("7d_spend=$0.0000", out)
        # First *.md in name order is the notes fallback index.
        self.assertIn(f"{self.labyrinth / 'notes' / 'INTAKE.md'} notes_index", out)
        self._assert_cited(out)

    def test_unreadable_gh_still_prints_registry_and_spend(self) -> None:
        expected_spend = self._seed()
        code, out, err = self._run(
            "--project", "delve", gh=lambda argv: None
        )
        self.assertEqual(code, 0, err)
        self.assertIn(f"{self.delve} project=delve", out)
        self.assertIn("last_merged=unreadable", out)
        self.assertIn("open_prs=unreadable", out)
        self.assertIn(f"7d_spend=${expected_spend:.4f}", out)
        self._assert_cited(out)

    def test_missing_notes_dir_still_cites_registry_path(self) -> None:
        empty = self.home / "projects" / "empty"
        empty.mkdir()
        config_path = self.settings.org_config_path
        document = json.loads(config_path.read_text(encoding="utf-8"))
        document["projects"]["empty"] = {
            "repo": "example-org/empty",
            "path": str(empty),
            "lead": "pm",
        }
        config_path.write_text(json.dumps(document), encoding="utf-8")

        code, out, err = self._run(
            "--project", "empty",
            gh=self._fake_gh([], []),
        )
        self.assertEqual(code, 0, err)
        self.assertIn(f"{empty} notes_index=none", out)
        self._assert_cited(out)

    def test_unknown_project_exits_two_naming_registry(self) -> None:
        code, _, err = self._run("--project", "ghost")
        self.assertEqual(code, 2)
        self.assertIn("unknown project", err)
        self.assertIn("delve", err)
        self.assertIn("registry", err)

    def test_json_output_carries_scoped_spend_and_notes(self) -> None:
        expected_spend = self._seed()
        opened = [
            {
                "number": 21,
                "title": "open feature",
                "url": "https://github.com/example-org/delve/pull/21",
            }
        ]
        code, out, err = self._run(
            "--project", "delve", "--json",
            gh=self._fake_gh([], opened),
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["project"], "delve")
        self.assertEqual(payload["registry"]["path"], str(self.delve))
        self.assertEqual(payload["spend_7d"]["days"], 7)
        self.assertEqual(payload["spend_7d"]["est_usd"], expected_spend)
        self.assertEqual(
            payload["notes_index"], str(self.delve / "notes" / "README.md")
        )
        self.assertEqual([row["number"] for row in payload["open_prs"]], [21])

    @contextlib.contextmanager
    def _metrics_flag(self, value: str | None):
        env = dict(os.environ)
        if value is None:
            env.pop("AGENTS_METRICS_V2", None)
        else:
            env["AGENTS_METRICS_V2"] = value
        with mock.patch.dict(os.environ, env, clear=True):
            yield

    def test_report_snapshot_is_legacy_when_flag_off_or_unset(self) -> None:
        expected_spend = self._seed()
        for value in (None, "off"):
            with self.subTest(flag=value), self._metrics_flag(value):
                with mock.patch.object(
                    metrics_v2,
                    "snapshot",
                    side_effect=AssertionError("v2 should not run"),
                ):
                    code, out, err = self._run(
                        "--project", "delve", "--json",
                        gh=self._fake_gh([], []),
                    )
                self.assertEqual(code, 0, err)
                payload = json.loads(out)
                self.assertEqual(
                    payload["spend_7d"]["est_usd"], expected_spend
                )

    def test_report_snapshot_uses_v2_when_flag_on(self) -> None:
        expected_spend = self._seed()
        with self._metrics_flag("on"):
            with mock.patch.object(
                metrics_v2, "snapshot", wraps=metrics_v2.snapshot
            ) as v2_snapshot:
                code, out, err = self._run(
                    "--project", "delve", "--json",
                    gh=self._fake_gh([], []),
                )
                self.assertEqual(code, 0, err)
                self.assertTrue(v2_snapshot.called)
                payload = json.loads(out)
                self.assertEqual(
                    payload["spend_7d"]["est_usd"], expected_spend
                )
            code, text, err = self._run(
                "--project", "delve", gh=self._fake_gh([], [])
            )
        self.assertEqual(code, 0, err)
        self.assertIn(f"{self.delve} project=delve", text)
        self.assertIn(f"7d_spend=${expected_spend:.4f}", text)
        self._assert_cited(text)

    def test_report_snapshot_is_legacy_in_shadow_mode(self) -> None:
        expected_spend = self._seed()
        with self._metrics_flag("shadow"):
            with mock.patch.object(
                metrics_v2, "snapshot", wraps=metrics_v2.snapshot
            ) as v2_snapshot:
                code, out, err = self._run(
                    "--project", "delve", "--json",
                    gh=self._fake_gh([], []),
                )
        self.assertEqual(code, 0, err)
        self.assertTrue(v2_snapshot.called)
        payload = json.loads(out)
        self.assertEqual(payload["spend_7d"]["est_usd"], expected_spend)
        records = shadow.read_records(
            self.settings.home, shadow.STAGE_METRICS_V2
        )
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["matched"])

    def test_report_snapshot_falls_back_to_legacy_on_v2_error(self) -> None:
        expected_spend = self._seed()
        with self._metrics_flag("on"):
            with mock.patch.object(
                metrics_v2, "snapshot", side_effect=RuntimeError("boom")
            ):
                code, out, err = self._run(
                    "--project", "delve", "--json",
                    gh=self._fake_gh([], []),
                )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["spend_7d"]["est_usd"], expected_spend)


if __name__ == "__main__":
    unittest.main()
