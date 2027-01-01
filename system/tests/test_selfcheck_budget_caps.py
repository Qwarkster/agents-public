"""Selfcheck doc-drift guard: documented caps and cadence must match the schedule store.

The live `sched_self_improvement` guard has no budget segment since the
2026-12-31 human decision, so a capless guard with a capless doc passes.

Run with:  python3 -m unittest system.tests.test_selfcheck_budget_caps -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import selfcheck  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

DOC = """# Self-improvement loop

| Piece | Where | Cadence |
|---|---|---|
| Tick | `system/config/org.json` → `sched_self_improvement` (`agent: main`, `every: {every}`) | every {minutes} minutes (home only) |
| Guard | `./agentsctl work has-work --agent main --backlog-idle --backlog-max-in-progress 3 && ./agentsctl canary-slot clear --span 180` | tick is skipped while `main` is busy |
"""

DOC_WITH_CAP = """# Self-improvement loop

| Piece | Where | Cadence |
|---|---|---|
| Tick | `system/config/org.json` → `sched_self_improvement` (`agent: main`, `every: {every}`) | every {minutes} minutes (home only) |
| Guard | `./agentsctl work has-work --agent main && ./agentsctl metrics budget --schedule sched_self_improvement --max-tokens {cap} --days 7 --warn-at 0.8 --override-tokens {override} --escalate` | tick is skipped while `main` is busy |
"""

GUARD = (
    "./agentsctl work has-work --agent main --backlog-idle "
    "--backlog-max-in-progress 3 && ./agentsctl canary-slot clear --span 180"
)
BUDGET_GUARD = (
    "./agentsctl work has-work --agent main && ./agentsctl metrics budget "
    "--schedule sched_self_improvement --max-tokens {cap} --days 7 "
    "--warn-at 0.8 --override-tokens {override} --escalate"
)


class DocDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        (self.home / "org").mkdir(parents=True)
        (self.home / "system" / "config").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _doc(self, every: str = "15m", minutes: int = 15, cap: int = 250_000_000,
             override: int = 250_000_000, budget: bool = False) -> None:
        template = DOC_WITH_CAP if budget else DOC
        (self.home / "org" / "SELF-IMPROVEMENT.md").write_text(
            template.format(every=every, minutes=minutes, cap=cap, override=override),
            encoding="utf-8",
        )

    def _config(self, *, every: str = "15m", cap: int = 250_000_000,
                override: int = 250_000_000, guard: bool = True,
                enabled: bool = True, budget: bool = False) -> None:
        schedule: dict = {"id": "sched_self_improvement", "agent": "main", "enabled": enabled}
        if every is not None:
            schedule["every"] = every
        if guard:
            template = BUDGET_GUARD if budget else GUARD
            schedule["guard"] = template.format(cap=cap, override=override)
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps({"schedules": [schedule]}), encoding="utf-8"
        )

    def test_matching_values_pass(self) -> None:
        self._doc()
        self._config()
        check = selfcheck._check_doc_drift(self.settings)
        self.assertTrue(check["ok"])
        self.assertIn("every 15m", check["detail"])
        self.assertIn("no budget cap in guard", check["detail"])
        self.assertNotIn("--max-tokens", check["detail"])

    def test_documented_cap_with_capless_guard_fails(self) -> None:
        self._doc(budget=True)
        self._config()
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIs(check["ok"], False)
        self.assertIn("line 6", check["detail"])
        self.assertIn(
            "--max-tokens 250000000 documented but registry guard has no budget cap",
            check["detail"],
        )

    def test_matching_budget_flags_pass(self) -> None:
        self._doc(budget=True)
        self._config(budget=True)
        check = selfcheck._check_doc_drift(self.settings)
        self.assertTrue(check["ok"])
        self.assertIn("--max-tokens 250000000", check["detail"])
        self.assertIn("--override-tokens 250000000", check["detail"])

    def test_cap_mismatch_names_line_and_both_values(self) -> None:
        self._doc(cap=50_000_000, override=250_000_000, budget=True)
        self._config(cap=250_000_000, budget=True)
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIs(check["ok"], False)
        self.assertIn("line 6", check["detail"])
        self.assertIn("--max-tokens 50000000", check["detail"])
        self.assertIn("registry 250000000", check["detail"])

    def test_cadence_mismatch_fails(self) -> None:
        self._doc(every="30m", minutes=30)
        self._config(every="15m")
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIs(check["ok"], False)
        self.assertIn("line 5", check["detail"])
        self.assertIn("30m", check["detail"])
        self.assertIn("registry every 15m", check["detail"])

    def test_non_15m_cadence_fails_even_when_doc_matches(self) -> None:
        self._doc(every="2h", minutes=120)
        self._config(every="2h")
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIs(check["ok"], False)
        self.assertIn("registry every 2h != required every 15m", check["detail"])

    def test_missing_optional_guard_key_does_not_crash(self) -> None:
        self._doc()
        self._config(guard=False)
        check = selfcheck._check_doc_drift(self.settings)
        self.assertTrue(check["ok"])
        self.assertIn("every 15m", check["detail"])
        self.assertIn("no budget cap in guard", check["detail"])

    def test_missing_every_key_does_not_crash(self) -> None:
        self._doc(budget=True)
        self._config(every=None, budget=True)  # type: ignore[arg-type]
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIsNotNone(check["ok"])
        self.assertIn("--max-tokens 250000000", check["detail"])

    def test_missing_every_with_capless_guard_reports_cadence_drift(self) -> None:
        self._doc()
        self._config(every=None)  # type: ignore[arg-type]
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIs(check["ok"], False)
        self.assertIn("registry no every cadence != required every 15m", check["detail"])

    def test_disabled_schedule_skips_instead_of_failing(self) -> None:
        # Office disables the home-owned tick but keeps every: 4h in its registry;
        # the doc documents the enabled site's 2h, which must not be called drift.
        self._doc(every="15m", minutes=15)
        self._config(every="1h", enabled=False)
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIsNone(check["ok"])
        self.assertIn("disabled", check["detail"])

    def test_absent_schedule_skips_instead_of_failing(self) -> None:
        self._doc()
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps({"schedules": []}), encoding="utf-8"
        )
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIsNone(check["ok"])
        self.assertIn("skipped", check["detail"])

    def test_missing_doc_skips_instead_of_failing(self) -> None:
        self._config()
        check = selfcheck._check_doc_drift(self.settings)
        self.assertIsNone(check["ok"])
        self.assertIn("skipped", check["detail"])

    def test_schedule_store_is_read_for_doc_drift(self) -> None:
        self._doc()
        schedule = {
            "id": "sched_self_improvement",
            "agent": "main",
            "enabled": True,
            "every": "15m",
            "guard": GUARD,
        }
        (self.home / "system" / "config" / "org.json").write_text(
            json.dumps({"schedules": []}), encoding="utf-8"
        )
        (self.home / "system" / "config" / "schedules.json").write_text(
            json.dumps([schedule]), encoding="utf-8"
        )
        check = selfcheck._check_doc_drift(self.settings)
        self.assertTrue(check["ok"])
        self.assertIn("every 15m", check["detail"])
        self.assertIn("no budget cap in guard", check["detail"])


if __name__ == "__main__":
    unittest.main()
