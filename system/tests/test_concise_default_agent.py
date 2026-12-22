"""SI-176: default-on concise for agent-invoked read verbs.

The runner sets AGENTS_CONCISE=1 for agent processes; a covered read verb then
prints its concise record without --concise, while --full or --format table
restore the existing detailed bytes. Human invocations (no env) unchanged.
Metrics report concise adoption and bytes saved.

Run with:  python3 -m unittest system.tests.test_concise_default_agent -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import cli, concise, db, metrics, runner  # noqa: E402
from agentsctl.config import AgentConfig, Settings  # noqa: E402
from test_core import OrgTestCase  # noqa: E402


def _without_concise_env():
    return mock.patch.dict(os.environ, {}, clear=False)


class ConciseDefaultSwitchTests(unittest.TestCase):
    def test_env_defaults_on_and_escapes_restore_detailed(self) -> None:
        parser = argparse.ArgumentParser()
        concise.add_flag(parser)
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}):
            self.assertTrue(concise.enabled(parser.parse_args([])))
            self.assertFalse(concise.enabled(parser.parse_args(["--full"])))
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}):
            self.assertFalse(concise.enabled(types.SimpleNamespace(format="table")))
        with mock.patch.dict(os.environ, {"AGENTS_CONCISE": "1"}):
            self.assertFalse(concise.enabled(types.SimpleNamespace(full=True)))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(concise.enabled(parser.parse_args([])))
            self.assertTrue(concise.enabled(parser.parse_args(["--concise"])))

    def test_runner_sets_agents_concise_for_agent_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={}, env={})
            settings.ensure_dirs()
            env = runner.run_env(settings, AgentConfig(name="ops", role="engineer"), Path(tmp) / "agents" / "ops")
            self.assertEqual(env["AGENTS_CONCISE"], "1")
            self.assertEqual(env["AGENTS_AGENT"], "ops")
            human = Settings(home=Path(tmp), file_env={}, env={})
            self.assertIsNone(human.get("AGENTS_CONCISE"))


class ConciseDefaultCliTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

    def _run(self, argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
        out = io.StringIO()
        base = {key: value for key, value in os.environ.items() if key != "AGENTS_CONCISE"}
        if env:
            base.update(env)
        with mock.patch.dict(os.environ, base, clear=True):
            with contextlib.redirect_stdout(out):
                code = cli.main(argv)
        return code, out.getvalue()

    def test_status_is_concise_for_agent_and_full_restores_bytes(self) -> None:
        argv = ["--home", str(self.home), "status", "--no-prs"]
        code, detailed = self._run(argv)
        self.assertEqual(code, 0)
        self.assertIn("agent", detailed)
        self.assertNotIn("next: ./agentsctl status --full", detailed)

        code, compact = self._run(argv, {"AGENTS_CONCISE": "1"})
        self.assertEqual(code, 0)
        self.assertIn("agent=main", compact)
        self.assertIn("next: ./agentsctl status --full", compact)
        self.assertNotIn("2026-", compact)

        code, full = self._run(
            ["--home", str(self.home), "status", "--no-prs", "--full"],
            {"AGENTS_CONCISE": "1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(full, detailed)

        code, table = self._run(
            ["--home", str(self.home), "status", "--no-prs", "--format", "table"],
            {"AGENTS_CONCISE": "1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(table, detailed)

    def test_metrics_reports_concise_adoption_and_bytes_saved(self) -> None:
        self._run(
            ["--home", str(self.home), "status", "--no-prs"],
            {"AGENTS_CONCISE": "1"},
        )
        conn = db.connect(self.settings.db_path)
        try:
            db.init_db(conn, fast=True)
            data = metrics.snapshot(conn, days=7)
        finally:
            conn.close()
        block = data["concise"]
        self.assertGreaterEqual(block["calls"], 1)
        self.assertGreaterEqual(block["concise_calls"], 1)
        self.assertGreater(block["adoption"], 0)
        self.assertGreater(block["bytes_saved"], 0)
        self.assertIn("concise: calls=", metrics.render_table(data))
        self.assertIn("bytes_saved=", metrics.render_concise(data))


if __name__ == "__main__":
    unittest.main()
