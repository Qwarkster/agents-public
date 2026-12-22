"""Off-hours are not capped separately: dispatch uses the same manual cap."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import low_power  # noqa: E402
from agentsctl.config import AgentConfig, Org, PeakWindow, Settings  # noqa: E402
from agentsctl.supervisor import Supervisor  # noqa: E402

WINDOW = PeakWindow(
    days=(0, 1, 2, 3, 4),
    windows=((60, 240), (360, 600)),
    tz="UTC",
    defer_scheduled=True,
    holidays=("2026-11-26",),
)
PEAK = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)
OFF_PEAK = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


class OffHoursNoCapTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_MAX_PARALLEL": "6"},
        )
        self.settings.ensure_dirs()
        self.org = Org(
            agents={"main": AgentConfig(name="main")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            peak_window=WINDOW,
            sendwork={"low_power": {"enabled": True, "percentage": 100}},
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_off_hours_uses_same_cap_as_peak(self) -> None:
        self.assertFalse(hasattr(self.org, "max_parallel_off_hours"))
        self.assertFalse(hasattr(low_power, "dispatch_cap"))
        for percentage, expected in ((100, 6), (50, 3), (25, 1)):
            with self.subTest(percentage=percentage):
                if percentage != 100:
                    low_power.set_percentage(self.settings, percentage, WINDOW,
                                             now=PEAK, enabled=True)
                off_hours = low_power.effective_cap(
                    self.settings, WINDOW, now=OFF_PEAK,
                    enabled=low_power.enabled(self.org),
                )
                peak = low_power.effective_cap(
                    self.settings, WINDOW, now=PEAK,
                    enabled=low_power.enabled(self.org),
                )
                self.assertEqual(off_hours, expected)
                self.assertEqual(peak, expected)

    def test_supervisor_capacity_off_hours_is_max_parallel(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            from unittest import mock
            with mock.patch.object(low_power.db, "utcnow", return_value=OFF_PEAK):
                self.assertEqual(supervisor._capacity(), 6)
            low_power.set_percentage(self.settings, 50, WINDOW, now=PEAK, enabled=True)
            self.assertEqual(supervisor._capacity(), 3)
        finally:
            supervisor.close()


if __name__ == "__main__":
    unittest.main()
