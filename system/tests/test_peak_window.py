"""SI-074: scheduled ticks are nudged out of the paid peak window."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from system.agentsctl import config, db, metrics, scheduler
from system.tests.test_core import OrgTestCase


ORG_JSON = Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"

PEAK = config.PeakWindow(
    days=(0, 1, 2, 3, 4),
    windows=((1 * 60, 4 * 60), (6 * 60, 10 * 60)),
    tz="UTC",
    defer_scheduled=True,
)


def _org(base: OrgTestCase, spec: dict, peak=PEAK, **overrides):
    return config.Org(
        agents={"main": base.agent},
        projects={},
        schedules=[spec],
        defaults={},
        source=Path("org.json"),
        peak_window=peak,
        **overrides,
    )


def _row(conn):
    return conn.execute("SELECT * FROM schedules").fetchone()


def _refs(conn, message_id):
    raw = conn.execute("SELECT refs_json FROM messages WHERE id = ?", (message_id,)).fetchone()
    return db.loads(raw["refs_json"], {})


class PeakWindowConfigTests(unittest.TestCase):
    def test_parses_spend_window_and_rejects_bad_ranges(self) -> None:
        window = config._parse_peak_window(
            {"tz": "UTC", "days": ["mon", "fri"], "windows": [{"start": "01:00", "end": "04:00"}]},
            "spend.peak_window",
        )
        self.assertEqual(window.days, (0, 4))
        self.assertEqual(window.windows, ((60, 240),))
        self.assertFalse(window.defer_scheduled)
        self.assertTrue(window.relevant)
        with self.assertRaises(config.ConfigError):
            config._parse_peak_window({"windows": [{"start": "05:00", "end": "05:00"}]}, "w")
        with self.assertRaises(config.ConfigError):
            config._parse_peak_window({"tz": "Not/AZone", "windows": [{"start": "01:00", "end": "02:00"}]}, "w")

    def test_relevant_switch_parses_echoes_and_rejects_non_boolean(self) -> None:
        base = {"windows": [{"start": "01:00", "end": "04:00"}]}
        off = config._parse_peak_window({**base, "relevant": False}, "spend.peak_window")
        self.assertFalse(off.relevant)
        self.assertFalse(off.describe()["relevant"])
        described = config._parse_peak_window(base, "spend.peak_window").describe()
        self.assertTrue(described["relevant"])
        with self.assertRaises(config.ConfigError):
            config._parse_peak_window({**base, "relevant": "no"}, "spend.peak_window")


class PeakDeferralTests(OrgTestCase):
    def test_interval_tick_inside_window_is_nudged_to_next_off_peak(self) -> None:
        spec = {"id": "sched_nightly", "agent": "main", "every": "1h", "subject": "tick"}
        org = _org(self, spec)
        scheduler.seed(self.conn, org, now=datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc))
        row = _row(self.conn)
        self.assertEqual(row["next_run"], "2026-11-23T04:00:00Z")
        self.assertEqual(db.loads(row["deferred_json"], {})["slot"], "2026-11-23T01:30:00Z")

    def test_deferred_run_is_recorded_and_never_skips_a_day(self) -> None:
        spec = {"id": "sched_daily", "agent": "main", "cron": "30 2 * * *", "subject": "tick"}
        org = _org(self, spec)
        scheduler.seed(self.conn, org, now=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(_row(self.conn)["next_run"], "2026-11-23T04:00:00Z")

        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox,
            now=datetime(2026, 11, 23, 4, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(len(fired), 1)
        refs = _refs(self.conn, fired[0])
        self.assertTrue(refs["deferred_by_window"])
        self.assertEqual(refs["deferred_from"], "2026-11-23T02:30:00Z")
        # The next day still runs, at the off-peak nudge: no day is dropped.
        self.assertEqual(_row(self.conn)["next_run"], "2026-11-24T04:00:00Z")

    def test_user_facing_mail_is_never_deferred(self) -> None:
        for overrides in ({"type": "question"}, {"priority": "urgent"}, {"expects_reply": True}):
            with self.subTest(overrides=overrides):
                spec = {"id": "sched_human", "agent": "main", "every": "1h", "subject": "ask", **overrides}
                org = _org(self, spec)
                scheduler.seed(self.conn, org, now=datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc))
                self.assertEqual(_row(self.conn)["next_run"], "2026-11-23T01:30:00Z")

    def test_deferral_disabled_leaves_slots_alone(self) -> None:
        spec = {"id": "sched_nightly", "agent": "main", "every": "1h", "subject": "tick"}
        org = _org(self, spec, peak=config.PeakWindow(windows=((60, 240),), defer_scheduled=False))
        scheduler.seed(self.conn, org, now=datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc))
        self.assertEqual(_row(self.conn)["next_run"], "2026-11-23T01:30:00Z")

    def test_irrelevant_peak_leaves_slots_alone(self) -> None:
        spec = {"id": "sched_nightly", "agent": "main", "every": "1h", "subject": "tick"}
        org = _org(
            self,
            spec,
            peak=config.PeakWindow(windows=((60, 240),), defer_scheduled=True, relevant=False),
        )
        scheduler.seed(self.conn, org, now=datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc))
        row = _row(self.conn)
        self.assertEqual(row["next_run"], "2026-11-23T01:30:00Z")
        self.assertFalse(db.loads(row["deferred_json"], {}))

    def test_plan_reports_the_deferred_slot(self) -> None:
        spec = {"id": "sched_nightly", "agent": "main", "every": "1h", "subject": "tick"}
        org = _org(self, spec)
        planned = scheduler.plan(org, None, now=datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc))
        self.assertEqual(planned["schedules"][0]["next_run"], "2026-11-23T04:00:00Z")
        self.assertTrue(planned["schedules"][0]["deferred_by_window"])


class PeakWindowHolidayTests(unittest.TestCase):
    def tearDown(self) -> None:
        metrics.configure_peak_window(None)

    def _window(self, holidays=()) -> config.PeakWindow:
        return config.PeakWindow(
            days=(0, 1, 2, 3, 4),
            windows=((60, 240), (360, 600)),
            tz="UTC",
            holidays=tuple(holidays),
        )

    def test_parses_and_dedupes_holiday_dates(self) -> None:
        parsed = config._parse_peak_window(
            {
                "windows": [{"start": "01:00", "end": "04:00"}],
                "holidays": ["2026-01-01", "2026-01-01"],
            },
            "spend.peak_window",
        )
        self.assertEqual(parsed.holidays, ("2026-01-01",))
        self.assertEqual(parsed.describe()["holidays"], ["2026-01-01"])
        with self.assertRaises(config.ConfigError):
            config._parse_peak_window(
                {"windows": [{"start": "01:00", "end": "04:00"}], "holidays": ["01/01/2026"]},
                "spend.peak_window",
            )

    def test_weekday_holiday_is_off_peak_and_skipped_by_next_peak(self) -> None:
        metrics.configure_peak_window(self._window(("2026-11-26",)))
        # Thursday 09:00Z is inside 06:00-10:00 but a holiday, so the next peak
        # is the next working day at 01:00Z.
        holiday = metrics.current_peak(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
        self.assertEqual(holiday["state"], "off_peak")
        self.assertEqual(holiday["next_change_utc"], "2026-11-27T01:00:00Z")

    def test_every_boundary_is_exact_on_both_sides(self) -> None:
        metrics.configure_peak_window(self._window())
        cases = [
            ("2026-11-23T00:59:59+00:00", "off_peak", "2026-11-23T01:00:00Z"),
            ("2026-11-23T01:00:00+00:00", "peak", "2026-11-23T04:00:00Z"),
            ("2026-11-23T03:59:59+00:00", "peak", "2026-11-23T04:00:00Z"),
            ("2026-11-23T04:00:00+00:00", "off_peak", "2026-11-23T06:00:00Z"),
            ("2026-11-23T05:59:59+00:00", "off_peak", "2026-11-23T06:00:00Z"),
            ("2026-11-23T06:00:00+00:00", "peak", "2026-11-23T10:00:00Z"),
            ("2026-11-23T09:59:59+00:00", "peak", "2026-11-23T10:00:00Z"),
            # Friday 10:00Z -> weekend -> Monday 01:00Z.
            ("2026-11-27T10:00:00+00:00", "off_peak", "2026-11-30T01:00:00Z"),
            ("2026-11-29T12:00:00+00:00", "off_peak", "2026-11-30T01:00:00Z"),
        ]
        for at, state, nxt in cases:
            with self.subTest(at=at):
                got = metrics.current_peak(datetime.fromisoformat(at))
                self.assertEqual(got["state"], state)
                self.assertEqual(got["next_change_utc"], nxt)
                self.assertEqual(got["tz"], "MBT")


class PeakMetricsTests(OrgTestCase):
    def test_config_override_changes_cost_basis(self) -> None:
        peak = config.PeakWindow(tz="America/New_York", windows=((9 * 60, 10 * 60),))
        metrics.configure_peak_window(peak)
        try:
            # 14:30Z is 09:30 EST.
            self.assertEqual(metrics.cost_basis("2026-11-23T14:30:00Z"), "peak")
            self.assertEqual(metrics.cost_basis("2026-11-23T15:30:00Z"), "off_peak")
        finally:
            metrics.configure_peak_window(None)
        self.assertEqual(metrics.cost_basis("2026-11-23T02:00:00Z"), "peak")

    def test_metrics_count_and_expose_deferred_runs(self) -> None:
        spec = {"id": "sched_daily", "agent": "main", "cron": "30 2 * * *", "subject": "tick"}
        org = _org(self, spec)
        scheduler.seed(self.conn, org, now=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc))
        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox,
            now=datetime(2026, 11, 23, 4, 0, tzinfo=timezone.utc),
        )
        # The window filter is anchored on utcnow, so stamp the fixture run now
        # rather than at the fire instant; a fixed 2026-11-23 start falls out of
        # the 7-day window as the wall clock advances.
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, status, started_at) "
            "VALUES (?, ?, 'main', 'job', 'completed', ?)",
            ("run_1", fired[0], db.iso(db.utcnow())),
        )
        report = metrics.deferred_by_window(self.conn, days=7)
        self.assertEqual(report["runs"], 1)
        self.assertEqual(report["by_schedule"], {"sched_daily": 1})

        metrics.configure_peak_window(PEAK)
        try:
            data = metrics.snapshot(self.conn, days=7)
        finally:
            metrics.configure_peak_window(None)
        self.assertEqual(data["deferred_by_window"]["runs"], 1)
        self.assertEqual(data["peak_window"]["tz"], "UTC")
        self.assertEqual(
            [item["start"] for item in data["peak_window"]["windows"]],
            ["01:00", "06:00"],
        )
        rendered = metrics.render_prometheus(data)
        self.assertIn("agents_deferred_by_window_total 1", rendered)
        self.assertIn('agents_deferred_by_window{schedule="sched_daily"} 1', rendered)


class CurrentPeakTests(unittest.TestCase):
    def tearDown(self) -> None:
        metrics.configure_peak_window(None)

    def test_reports_state_and_next_boundary(self) -> None:
        metrics.configure_peak_window(PEAK)
        # Monday 02:00Z is inside 01:00-04:00, so the next change is 04:00Z.
        peak = metrics.current_peak(datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(peak["state"], "peak")
        self.assertEqual(peak["next_change_utc"], "2026-11-23T04:00:00Z")
        self.assertEqual(peak["tz"], "MBT")
        # Monday 04:00Z is off-peak; the next peak starts at 06:00Z.
        off = metrics.current_peak(datetime(2026, 11, 23, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(off["state"], "off_peak")
        self.assertEqual(off["next_change_utc"], "2026-11-23T06:00:00Z")
        # Sunday is all off-peak; the next peak is Monday 01:00Z.
        weekend = metrics.current_peak(datetime(2026, 11, 22, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(weekend["state"], "off_peak")
        self.assertEqual(weekend["next_change_utc"], "2026-11-23T01:00:00Z")

    def test_falls_back_to_builtin_hours_without_config(self) -> None:
        metrics.configure_peak_window(None)
        fallback = metrics.current_peak(datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(fallback["state"], "peak")
        self.assertEqual(fallback["next_change_utc"], "2026-11-23T04:00:00Z")

    def test_payload_cost_block_carries_current_peak(self) -> None:
        metrics.configure_peak_window(PEAK)
        block = metrics.cost_summary(0.0, 0.0, 0.0, peak_runs=0, off_peak_runs=0, assumed_runs=0)
        self.assertEqual(
            set(block["current_peak"]), {"state", "next_change_utc", "tz", "relevant"}
        )
        self.assertTrue(block["current_peak"]["relevant"])
        self.assertIn(block["current_peak"]["state"], {"peak", "off_peak"})
        self.assertTrue(block["current_peak"]["next_change_utc"].endswith("Z"))

    def test_payload_cost_block_carries_structured_peak_window(self) -> None:
        metrics.configure_peak_window(PEAK)
        block = metrics.cost_summary(0.0, 0.0, 0.0, peak_runs=0, off_peak_runs=0, assumed_runs=0)
        self.assertEqual(
            block["peak_window"],
            {
                "tz": "UTC",
                "days": ["mon", "tue", "wed", "thu", "fri"],
                "windows": [
                    {"start": "01:00", "end": "04:00"},
                    {"start": "06:00", "end": "10:00"},
                ],
                "relevant": True,
            },
        )
        # The legacy human string is retained; the panel must not parse it.
        self.assertIn("peak_hours_utc", block)

    def test_peak_description_attributes_weekdays_per_range(self) -> None:
        # 01:00 UTC lands on the previous MBT day, so only that range shifts.
        metrics.configure_peak_window(PEAK)
        self.assertEqual(
            metrics._peak_description(),
            "Sun-Thu 20:00-23:00, Mon-Fri 01:00-05:00 MBT",
        )

    def test_hours_strings_derive_from_org_json(self) -> None:
        raw = json.loads(ORG_JSON.read_text(encoding="utf-8"))["spend"]["peak_window"]
        # Pin the config these strings are asserted against, so a window edit
        # fails here with the exact fields instead of a mystery string diff.
        self.assertEqual(raw["tz"], "UTC")
        self.assertEqual(raw["days"], ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(
            [(item["start"], item["end"]) for item in raw["windows"]],
            [("01:00", "04:00"), ("06:00", "10:00")],
        )
        metrics.configure_peak_window(
            config._parse_peak_window(raw, "spend.peak_window")
        )
        block = metrics.cost_summary(
            0.0, 0.0, 0.0, peak_runs=0, off_peak_runs=0, assumed_runs=0
        )
        self.assertEqual(block["peak_hours_utc"], "Mon-Fri 01:00-04:00, 06:00-10:00 UTC")
        self.assertEqual(
            block["peak_hours_mbt"],
            "Sun-Thu 20:00-23:00, Mon-Fri 01:00-05:00 MBT",
        )
        self.assertNotEqual(block["peak_hours_utc"], block["peak_hours_mbt"])

    def test_hours_strings_follow_the_configured_window(self) -> None:
        # Nothing hard-coded: a Saturday UTC window reads back on both clocks.
        window = config.PeakWindow(days=(5,), windows=((12 * 60, 13 * 60),), tz="UTC")
        metrics.configure_peak_window(window)
        block = metrics.cost_summary(
            0.0, 0.0, 0.0, peak_runs=0, off_peak_runs=0, assumed_runs=0
        )
        self.assertEqual(block["peak_hours_utc"], "Sat 12:00-13:00 UTC")
        self.assertEqual(block["peak_hours_mbt"], "Sat 07:00-08:00 MBT")

    def test_structured_peak_window_falls_back_without_config(self) -> None:
        metrics.configure_peak_window(None)
        window = metrics.peak_window_structure()
        self.assertEqual(window["tz"], "UTC")
        self.assertEqual(window["days"], ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(
            window["windows"],
            [
                {"start": "01:00", "end": "04:00"},
                {"start": "06:00", "end": "10:00"},
            ],
        )

    def test_structured_peak_window_keeps_stored_zone_wall_clock(self) -> None:
        # The client converts to MBT; the payload must not pre-apply an offset.
        metrics.configure_peak_window(
            config.PeakWindow(tz="America/New_York", windows=((9 * 60, 10 * 60),))
        )
        window = metrics.peak_window_structure()
        self.assertEqual(window["tz"], "America/New_York")
        self.assertEqual(window["windows"], [{"start": "09:00", "end": "10:00"}])


class PeakRelevanceTests(unittest.TestCase):
    """``spend.peak_window.relevant: false``: no peak premium anywhere."""

    USAGE = {"inputTokens": 1_000_000, "outputTokens": 1_000_000, "cacheReadTokens": 0}
    FLAT = config.PeakWindow(windows=((1 * 60, 4 * 60),), tz="UTC", relevant=False)

    def tearDown(self) -> None:
        metrics.configure_peak_window(None)

    def test_irrelevant_peak_charges_off_peak_and_reports_neutral_state(self) -> None:
        metrics.configure_peak_window(self.FLAT)
        # Monday 02:00Z is inside the window, yet nothing carries a premium.
        self.assertEqual(metrics.cost_basis("2026-11-23T02:00:00Z"), "off_peak")
        flat = metrics.usage_cost(self.USAGE, basis="peak")
        self.assertEqual(flat["basis"], "off_peak")
        self.assertAlmostEqual(
            flat["usd"], metrics.usage_cost(self.USAGE, basis="off_peak")["usd"]
        )
        self.assertAlmostEqual(flat["usd"], 0.75)
        state = metrics.current_peak(datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(state["state"], "off_peak")
        self.assertIsNone(state["next_change_utc"])
        self.assertFalse(state["relevant"])
        self.assertEqual(state["tz"], "MBT")
        block = metrics.cost_summary(
            flat["usd"], flat["usd"], flat["usd"],
            peak_runs=0, off_peak_runs=1, assumed_runs=0,
        )
        self.assertEqual(block["basis"], "off_peak")
        self.assertEqual(block["est_usd_peak"], block["est_usd_off_peak"])
        self.assertFalse(block["peak_window"]["relevant"])

    def test_relevant_peak_keeps_the_uplift(self) -> None:
        metrics.configure_peak_window(
            config.PeakWindow(windows=((1 * 60, 4 * 60),), tz="UTC")
        )
        self.assertEqual(metrics.cost_basis("2026-11-23T02:00:00Z"), "peak")
        self.assertAlmostEqual(metrics.usage_cost(self.USAGE, basis="peak")["usd"], 1.50)
        state = metrics.current_peak(datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(state["state"], "peak")
        self.assertTrue(state["relevant"])
        self.assertEqual(state["next_change_utc"], "2026-11-23T04:00:00Z")

    def test_peak_instant_costs_the_same_with_and_without_relevance(self) -> None:
        # Monday 02:00Z is a peak instant on the DeepSeek window: the same run
        # is charged the 2x table when peak is relevant and off-peak when not.
        metrics.configure_peak_window(
            config.PeakWindow(windows=((1 * 60, 4 * 60),), tz="UTC")
        )
        self.assertEqual(metrics.cost_basis("2026-11-23T02:00:00Z"), "peak")
        self.assertAlmostEqual(metrics.usage_cost(self.USAGE, basis="peak")["usd"], 1.50)
        self.assertAlmostEqual(metrics.usage_cost(self.USAGE, basis="off_peak")["usd"], 0.75)
        flat_off = metrics.usage_cost(self.USAGE, basis="off_peak")["usd"]

        metrics.configure_peak_window(self.FLAT)
        self.assertEqual(metrics.cost_basis("2026-11-23T02:00:00Z"), "off_peak")
        self.assertAlmostEqual(
            metrics.usage_cost(self.USAGE, basis="peak")["usd"], flat_off
        )

    def test_peak_instant_current_peak_is_neutral_without_relevance(self) -> None:
        at = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)
        metrics.configure_peak_window(
            config.PeakWindow(windows=((1 * 60, 4 * 60),), tz="UTC")
        )
        live = metrics.current_peak(at)
        self.assertEqual(live["state"], "peak")
        self.assertEqual(live["next_change_utc"], "2026-11-23T04:00:00Z")

        metrics.configure_peak_window(self.FLAT)
        neutral = metrics.current_peak(at)
        self.assertEqual(neutral["state"], "off_peak")
        self.assertIsNone(neutral["next_change_utc"])
        self.assertFalse(neutral["relevant"])

    def test_snapshot_never_applies_the_uplift_without_relevance(self) -> None:
        base = OrgTestCase(methodName="runTest")
        base.setUp()
        self.addCleanup(base.tearDown)
        current = datetime.now(timezone.utc)
        peak_at = (current - timedelta(days=current.weekday() + 7)).replace(
            hour=2, minute=0, second=0, microsecond=0
        )
        message_id = base.enqueue(subject="peak cost run")
        base.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, credits, tokens_json,"
            " started_at) VALUES ('run_peak', ?, 'main', 'completed', 0, ?, ?)",
            (message_id, json.dumps(self.USAGE), db.iso(peak_at)),
        )
        live_window = config.PeakWindow(windows=((1 * 60, 4 * 60),), tz="UTC")

        metrics.configure_peak_window(live_window)
        live = metrics.snapshot(base.conn, days=30, now=peak_at)["cost"]
        self.assertEqual(live["basis"], "peak")
        self.assertEqual(live["peak_runs"], 1)
        self.assertAlmostEqual(live["est_usd"], 1.50)
        self.assertAlmostEqual(live["est_usd_peak"], 1.50)

        metrics.configure_peak_window(self.FLAT)
        flat = metrics.snapshot(base.conn, days=30, now=peak_at)["cost"]
        self.assertEqual(flat["basis"], "off_peak")
        self.assertEqual(flat["peak_runs"], 0)
        self.assertEqual(flat["off_peak_runs"], 1)
        self.assertAlmostEqual(flat["est_usd_peak"], flat["est_usd_off_peak"])
        self.assertAlmostEqual(flat["est_usd"], live["est_usd_off_peak"])
        self.assertEqual(flat["current_peak"]["state"], "off_peak")
        self.assertIsNone(flat["current_peak"]["next_change_utc"])

    def test_live_org_json_switch_is_off_and_keeps_the_window(self) -> None:
        raw = json.loads(ORG_JSON.read_text(encoding="utf-8"))["spend"]["peak_window"]
        self.assertIs(raw["relevant"], False)
        window = config._parse_peak_window(raw, "spend.peak_window")
        # The DeepSeek window stays intact, so flipping the switch restores it.
        self.assertEqual(window.windows, ((60, 240), (360, 600)))
        metrics.configure_peak_window(window)
        self.assertEqual(metrics.cost_basis("2026-11-23T02:00:00Z"), "off_peak")


class PeakUtcDayAttributionTests(unittest.TestCase):
    """Weekdays are the window's ``tz`` days, not the operator's local days.

    Reported 2026-11-27 21:46 America/New_York: the operator expected the
    20:00 local start (01:00 UTC) to be peak. The provider window is Mon-Fri
    in UTC, so that instant is already Saturday and off-peak; on the local
    clock the evening peak runs Sun-Thu. These cases pin that boundary so a
    future "local day" change fails loudly instead of moving real spend.
    """

    NY = ZoneInfo("America/New_York")

    def setUp(self) -> None:
        metrics.configure_peak_window(PEAK)

    def tearDown(self) -> None:
        metrics.configure_peak_window(None)

    def test_reported_friday_evening_is_off_peak(self) -> None:
        at = datetime(2026, 11, 27, 21, 46, tzinfo=self.NY)
        self.assertEqual(
            at.astimezone(timezone.utc),
            datetime(2026, 11, 28, 2, 46, tzinfo=timezone.utc),
        )
        self.assertFalse(PEAK.is_peak(at))
        self.assertEqual(metrics.cost_basis(at), "off_peak")
        current = metrics.current_peak(at)
        self.assertEqual(current["state"], "off_peak")
        # Friday evening's next peak is Monday 01:00Z = Sunday 20:00 in New York.
        self.assertEqual(current["next_change_utc"], "2026-11-30T01:00:00Z")
        self.assertEqual(
            datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc).astimezone(self.NY),
            datetime(2026, 11, 29, 20, 0, tzinfo=self.NY),
        )

    def test_local_evening_peak_runs_sunday_to_thursday(self) -> None:
        cases = [
            # Thursday 20:00 local is Friday 01:00Z: inside the UTC weekday.
            (datetime(2026, 11, 26, 20, 0, tzinfo=self.NY), True),
            (datetime(2026, 11, 26, 22, 59, tzinfo=self.NY), True),
            # 23:00 local ends the 01:00-04:00Z range.
            (datetime(2026, 11, 26, 23, 0, tzinfo=self.NY), False),
            # Friday 20:00 local is Saturday 01:00Z: off-peak all evening.
            (datetime(2026, 11, 27, 20, 0, tzinfo=self.NY), False),
            (datetime(2026, 11, 27, 22, 59, tzinfo=self.NY), False),
            # Sunday 20:00 local is Monday 01:00Z: the evening peak opens.
            (datetime(2026, 11, 29, 19, 59, tzinfo=self.NY), False),
            (datetime(2026, 11, 29, 20, 0, tzinfo=self.NY), True),
        ]
        for at, want in cases:
            with self.subTest(at=at.isoformat()):
                self.assertIs(PEAK.is_peak(at), want)

    def test_utc_midnight_is_not_the_weekday_boundary(self) -> None:
        # Saturday 00:00Z is still Friday 19:00 local and off-peak; the first
        # peak of the UTC week after it is Monday 01:00Z (Sunday evening).
        saturday_midnight = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
        friday_evening = saturday_midnight.astimezone(self.NY)
        self.assertEqual((friday_evening.day, friday_evening.hour), (27, 19))
        self.assertFalse(PEAK.is_peak(saturday_midnight))
        self.assertEqual(
            PEAK.next_peak(saturday_midnight),
            datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            PEAK.next_peak(datetime(2026, 11, 27, 21, 46, tzinfo=self.NY)),
            datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc),
        )


if __name__ == "__main__":
    unittest.main()
