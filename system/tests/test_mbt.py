"""MBT display helper and CLI presentation contract tests."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import mbt  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


class MbtHelperTests(unittest.TestCase):
    def test_stamp_shifts_utc_to_fixed_minus_five(self):
        self.assertEqual(mbt.mbt_stamp("2026-11-26T16:13:16Z"), "2026-11-26 11:13 MBT")

    def test_stamp_accepts_datetime_and_naive_utc(self):
        instant = datetime(2026, 11, 26, 16, 13, 16, tzinfo=timezone.utc)
        self.assertEqual(mbt.mbt_stamp(instant), "2026-11-26 11:13 MBT")
        self.assertEqual(mbt.mbt_stamp(datetime(2026, 11, 26, 16, 13, 16)), "2026-11-26 11:13 MBT")

    def test_no_dst_at_us_dst_boundaries(self):
        # US spring-forward instant: 2026-03-08 02:00 EST -> 03:00 EDT.
        self.assertEqual(mbt.mbt_stamp("2026-03-08T07:00:00Z"), "2026-03-08 02:00 MBT")
        # US fall-back instant: 2026-11-01 02:00 EDT -> 01:00 EST.
        self.assertEqual(mbt.mbt_stamp("2026-11-01T06:00:00Z"), "2026-11-01 01:00 MBT")

    def test_day_is_mbt_calendar_date(self):
        self.assertEqual(mbt.mbt_day("2026-11-26T03:30:00Z"), "2026-11-25")
        self.assertEqual(mbt.mbt_day("2026-11-26T16:13:16Z"), "2026-11-26")

    def test_short_form(self):
        self.assertEqual(mbt.mbt_short("2026-11-26T16:13:16Z"), "11-26 11:13 MBT")

    def test_unparseable_returns_empty_not_raise(self):
        for value in (None, "", "not-a-time", 12.5):
            self.assertEqual(mbt.mbt_stamp(value), "")
            self.assertEqual(mbt.mbt_day(value), "")
            self.assertEqual(mbt.mbt_short(value), "")
        self.assertEqual(mbt.MBT_LABEL, "MBT")
        # -5 is a deliberate display convention (human wall clock), not civil
        # Manitoba standard time, which would be -6.
        self.assertEqual(mbt.MBT_OFFSET.total_seconds(), -5 * 3600)


class CliMbtPresentationTests(unittest.TestCase):
    """Human tables label MBT; stored/contract values stay UTC ISO-8601."""

    def _source(self, name: str) -> str:
        return (ROOT / "system" / "agentsctl" / name).read_text()

    def test_human_tables_use_mbt_helper(self):
        cli = self._source("cli.py")
        for header in ('"next (MBT)"', '"last (MBT)"', '"started (MBT)"', '"next run (MBT)"'):
            self.assertIn(header, cli)
        inbox = self._source("inbox.py")
        self.assertIn('"created (MBT)"', inbox)
        self.assertIn('"started (MBT)"', inbox)

    def test_deviation_deploy_backup_renders_use_mbt_helper(self):
        cli = self._source("cli.py")
        for site in (
            'f"{mbt.mbt_stamp(row[\'created_at\'])} {row[\'trigger\']}',
            "defer expires {mbt.mbt_stamp(applied.get('defer_expires_at'))",
            "{mbt.mbt_stamp(item.get('created_at')) or '?'}",
            "{mbt.mbt_stamp(item['created_at'])}  {item['bytes']",
        ):
            with self.subTest(site=site):
                self.assertIn(site, cli)

    def test_only_remaining_utc_render_is_the_json_payload_field(self):
        # The only allowed UTC formatters are JSON payload fields that must stay
        # byte-identical for --json consumers: the stale-branch "last_commit"
        # stamp, the merge-intent ledger "ts" and the merge-guard "checked_at".
        # Everything human-facing renders through the MBT helper.
        allowed = {"last_commit", "ts", "expires_at", "checked_at"}
        utc_lines = [
            line.strip()
            for line in self._source("cli.py").splitlines()
            if "%Y-%m-%dT%H:%M:%SZ" in line or "time.gmtime" in line
        ]
        fields = set()
        for line in utc_lines:
            self.assertTrue(line.startswith('"'), line)
            field = line.split('"')[1]
            self.assertIn(field, allowed, line)
            fields.add(field)
        self.assertEqual(fields, allowed, utc_lines)
        # "ts" appears in two JSON payload fields, hence one extra line.
        self.assertEqual(len(utc_lines), len(allowed) + 1, utc_lines)


class MbtClockGoldenTests(unittest.TestCase):
    """Known instants in both seasons prove the fixed -5h offset, not a label."""

    def test_known_instant_summer_and_winter_shift_by_five_hours(self):
        # Same wall clock in MBT in January and July: no DST in the helper.
        self.assertEqual(mbt.mbt_stamp("2026-01-15T15:00:00Z"), "2026-01-15 10:00 MBT")
        self.assertEqual(mbt.mbt_stamp("2026-07-15T15:00:00Z"), "2026-07-15 10:00 MBT")

    def test_utc_window_shifts_to_mbt(self):
        # Org peak window is stored in UTC; 01:00-04:00 UTC is 20:00-23:00 MBT.
        self.assertEqual(mbt.mbt_window("01:00", "04:00", "UTC"), "20:00-23:00 MBT")
        self.assertEqual(mbt.mbt_window("06:00", "10:00", "UTC"), "01:00-05:00 MBT")
        # The weekday list shifts only when the start clock crosses midnight.
        weekdays = ["mon", "tue", "wed", "thu", "fri"]
        self.assertEqual(mbt.mbt_day_label(weekdays, "01:00", "UTC"), "Sun-Thu")
        self.assertEqual(mbt.mbt_day_label(weekdays, "06:00", "UTC"), "Mon-Fri")
        self.assertEqual(mbt.mbt_day_shift("01:00", "UTC"), -1)
        self.assertEqual(mbt.mbt_day_shift("06:00", "UTC"), 0)

    def test_utc_minus_five_window_is_identity_on_the_mbt_clock(self):
        # America/New_York is the org's fixed -5 operating offset for display.
        self.assertEqual(
            mbt.mbt_window("08:00", "18:00", "America/New_York"), "08:00-18:00 MBT"
        )

    def test_unparseable_clock_returns_input(self):
        self.assertEqual(mbt.mbt_clock("", "UTC"), "")
        self.assertEqual(mbt.mbt_clock("nope", "UTC"), "nope")


class JournalMbtLabelTests(unittest.TestCase):
    """Journal dates: UTC stays the storage key, MBT is the visible label."""

    INSTANT = datetime(2026, 11, 26, 3, 30, tzinfo=timezone.utc)  # 2026-11-25 22:30 MBT

    def _render(self, tz: str):
        import os
        from unittest import mock

        from agentsctl import memory

        with mock.patch.dict(os.environ, {"TZ": tz}):
            header = memory.journal_header(self.INSTANT)
            entry = memory.journal_note_entry("hello", self.INSTANT)
        return header, entry

    def test_header_and_note_labelled_mbt_under_any_host_tz(self):
        for tz in ("UTC", "America/New_York"):
            with self.subTest(tz=tz):
                header, entry = self._render(tz)
                self.assertEqual(header, "# 2026-11-26 (UTC) · 2026-11-25 MBT\n\n")
                self.assertEqual(
                    entry.splitlines()[0],
                    "## 2026-11-26T03:30:00Z — note · 2026-11-25 22:30 MBT",
                )
                self.assertEqual(entry.splitlines()[1], "")
                self.assertEqual(entry.splitlines()[2], "hello")

    def test_journal_filename_stays_the_utc_storage_key(self):
        import os
        from tempfile import TemporaryDirectory
        from unittest import mock

        from agentsctl import memory

        for tz in ("UTC", "America/New_York"):
            with self.subTest(tz=tz), TemporaryDirectory() as tmp:
                profile = Path(tmp)
                with mock.patch.dict(os.environ, {"TZ": tz}), mock.patch.object(
                    memory.db, "utcnow", return_value=self.INSTANT
                ):
                    path = memory.journal_append(profile, memory.journal_note_entry("hi"))
                # The stem is parsed as the source day by digest/inbox tooling.
                self.assertEqual(path.name, "2026-11-26.md")
                text = path.read_text()
                self.assertTrue(text.startswith("# 2026-11-26 (UTC) · 2026-11-25 MBT\n"))
                self.assertIn("— note · 2026-11-25 22:30 MBT", text)


if __name__ == "__main__":
    unittest.main()
