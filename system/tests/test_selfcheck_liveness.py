"""SI-138: liveness knobs without a prompt config value report not_configured."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import cli, db, selfcheck
from system.agentsctl.config import Settings


class LivenessNotConfiguredTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _org(self, prompt: dict | None = None, limits: dict | None = None) -> None:
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        config = {
            "agents": {"ops": {}},
            "prompt": prompt or {},
            "limits": limits or {},
        }
        path.write_text(json.dumps(config), encoding="utf-8")

    def _assembly(self, run_id: str, **fields) -> None:
        path = self.settings.runtime_dir / "runs" / run_id / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {"ts": db.iso(), "run_id": run_id, "step": "prompt.assembled", "status": "ok"}
        line.update(fields)
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")

    def _cmd_health(self, **kwargs) -> int:
        args = types.SimpleNamespace(
            home=str(self.home), json=True, fix=False, no_panel=False, **kwargs
        )
        stdout = io.StringIO()
        with (
            mock.patch.object(cli, "_settings", return_value=self.settings),
            contextlib.redirect_stdout(stdout),
        ):
            code = cli.cmd_health(args)
        self.cli_output = json.loads(stdout.getvalue())
        return code

    def test_unconfigured_knob_reports_not_configured_and_names_its_key(self) -> None:
        self._org({"repo_map_bytes": 1500, "journal_limit": 3})
        self._assembly(
            "run_full",
            repo_map_bytes=120,
            journal_injected=1,
            history_turns=2,
        )

        self.assertEqual(0, self._cmd_health(liveness=True))
        self.assertTrue(self.cli_output["ok"], self.cli_output["failures"])
        by_name = {row["name"]: row for row in self.cli_output["knobs"]}
        skills = by_name["skills_index"]
        self.assertEqual("not_configured", skills["state"])
        self.assertEqual("not_configured", skills["status"])
        self.assertIsNone(skills["ok"])
        self.assertEqual("prompt.skills_bytes", skills["config_key"])
        self.assertIn("not_configured", skills["detail"])
        self.assertIn("prompt.skills_bytes", skills["detail"])
        self.assertNotIn("prompt.skills_bytes", " ".join(self.cli_output["failures"]))

    def test_configured_knob_unused_still_fails(self) -> None:
        self._org({"repo_map_bytes": 1500})
        self._assembly("run_empty")

        report = selfcheck.liveness_report(self.settings)

        self.assertFalse(report["ok"])
        self.assertTrue(
            any("repo_map" in failure for failure in report["failures"]),
            report["failures"],
        )
        by_name = {row["name"]: row for row in report["knobs"]}
        repo_map = by_name["repo_map"]
        self.assertEqual("inert", repo_map["state"])
        self.assertFalse(repo_map["ok"])
        self.assertIn("inert: 0/1 nonzero", repo_map["detail"])

    def test_configured_skills_bytes_is_not_not_configured(self) -> None:
        self._org({"skills_bytes": 500})
        self._assembly("run_skills", skills_index_items=1)

        report = selfcheck.liveness_report(self.settings)

        self.assertTrue(report["ok"], report["failures"])
        by_name = {row["name"]: row for row in report["knobs"]}
        self.assertEqual(500, self.settings_org_prompt()["skills_bytes"])
        self.assertEqual("ok", by_name["skills_index"]["state"])
        self.assertIn("cap 500", by_name["skills_index"]["detail"])

    def test_configured_skills_bytes_unused_still_fails(self) -> None:
        self._org({"skills_bytes": 500})
        self._assembly("run_empty")

        report = selfcheck.liveness_report(self.settings)

        self.assertFalse(report["ok"])
        self.assertTrue(
            any("skills_index" in failure for failure in report["failures"]),
            report["failures"],
        )
        by_name = {row["name"]: row for row in report["knobs"]}
        self.assertEqual("inert", by_name["skills_index"]["state"])

    def settings_org_prompt(self) -> dict:
        from system.agentsctl.config import Org

        return Org.load(self.settings.org_config_path).prompt

    def test_configured_history_via_limits_can_fail(self) -> None:
        self._org({"repo_map_bytes": 1500}, {"context_compact_after_turns": 10})
        self._assembly("run_empty")

        report = selfcheck.liveness_report(self.settings)

        by_name = {row["name"]: row for row in report["knobs"]}
        history = by_name["history"]
        self.assertEqual("inert", history["state"])
        self.assertIn("limits.context_compact_after_turns", history["config_key"])


if __name__ == "__main__":
    unittest.main()
