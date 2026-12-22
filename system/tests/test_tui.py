"""T2: stdlib curses terminal TUI tests.

Run with:  python3 -m unittest system.tests.test_tui -v
"""

from __future__ import annotations

import builtins
import curses
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "system"))

from agentsctl import tui, tui_data  # noqa: E402
from system.tests.tui_harness import (  # noqa: E402
    HeadlessHarness,
    down_snapshot,
    normalize_key,
    sample_snapshot,
)


def _copy_snapshot(**replacements: tui_data.Surface) -> tui_data.Snapshot:
    panels = dict(sample_snapshot().panels)
    panels.update(replacements)
    return tui_data.Snapshot(panels=panels, fetched_at="2026-12-18T01:20:24Z")


def _valid_layout_payload() -> dict:
    return {
        "version": 1,
        "columns": 2,
        "panels": [
            {"id": "queue", "visible": True, "order": 1, "column": 1, "width": 24},
            {"id": "agents", "visible": True, "order": 2, "column": 1, "width": 24},
            {"id": "runs", "visible": True, "order": 3, "column": 2, "width": 0},
            {"id": "status", "visible": True, "order": 4, "column": 2, "width": 0},
            {"id": "backlog", "visible": True, "order": 5, "column": 2, "width": 0},
        ],
    }


class TuiTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agentsctl-tui-test-")
        self.root = Path(self._tmp.name)
        self.layout_path = self.root / "tui-layout.json"
        self.env = {
            "AGENTS_TUI_LAYOUT": str(self.layout_path),
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "AGENTS_LOCATION": "home",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def harness(self, snapshot=None, **kwargs) -> HeadlessHarness:
        kwargs.setdefault("env", self.env)
        return HeadlessHarness(snapshot, **kwargs)


class LayoutPersistenceTests(TuiTestBase):
    def test_path_resolution_priority(self) -> None:
        self.assertEqual(
            tui.resolve_layout_path({"AGENTS_TUI_LAYOUT": "/tmp/a.json", "XDG_CONFIG_HOME": "/tmp/x", "HOME": "/tmp/h"}),
            Path("/tmp/a.json"),
        )
        self.assertEqual(
            tui.resolve_layout_path({"XDG_CONFIG_HOME": "/tmp/x", "HOME": "/tmp/h"}),
            Path("/tmp/x/agents/tui-layout.json"),
        )
        self.assertEqual(
            tui.resolve_layout_path({"HOME": "/tmp/h"}),
            Path("/tmp/h/.config/agents/tui-layout.json"),
        )
        self.assertEqual(
            tui.resolve_layout_path({"AGENTS_TUI_LAYOUT": "", "HOME": "/tmp/h"}),
            Path("/tmp/h/.config/agents/tui-layout.json"),
        )

    def test_default_layout_matches_design(self) -> None:
        layout = tui.default_layout()
        self.assertEqual((layout.version, layout.columns), (1, 2))
        self.assertEqual([p.id for p in layout.ordered()], list(tui.PANEL_IDS))
        by_id = {p.id: p for p in layout.panels}
        snapshot = [(p.id, p.visible, p.order, p.column, p.width) for p in layout.panels]
        self.assertEqual(
            snapshot,
            [
                ("queue", True, 1, 1, 24),
                ("agents", True, 2, 1, 24),
                ("runs", True, 3, 2, 0),
                ("status", True, 4, 2, 0),
                ("backlog", True, 5, 2, 0),
            ],
        )
        self.assertEqual(set(by_id), set(tui.PANEL_IDS))

    def test_missing_layout_returns_default_without_creating_file(self) -> None:
        missing = self.root / "nested" / "tui-layout.json"
        layout = tui.load_layout(env={"AGENTS_TUI_LAYOUT": str(missing)})
        self.assertEqual(layout.as_dict(), tui.default_layout().as_dict())
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_corrupt_layouts_return_default_and_are_never_rewritten_on_read(self) -> None:
        corrupt_documents = [
            "{not json",
            "[]",
            json.dumps({**_valid_layout_payload(), "version": 2}),
            json.dumps({**_valid_layout_payload(), "version": True}),
            json.dumps({**_valid_layout_payload(), "columns": 3}),
            json.dumps({**_valid_layout_payload(), "columns": True}),
            json.dumps({**_valid_layout_payload(), "panels": {}}),
            json.dumps({**_valid_layout_payload(), "panels": []}),
        ]
        base = _valid_layout_payload()
        bad_panels = [
            [{**panel, "id": "queue", "visible": "yes"} for panel in base["panels"]],
            [{**panel, "id": "queue", "order": -1} for panel in base["panels"]],
            [{**panel, "id": "queue", "order": True} for panel in base["panels"]],
            [{**panel, "id": "queue", "column": 3} for panel in base["panels"]],
            [{**panel, "id": "queue", "width": -1} for panel in base["panels"]],
            [{**panel, "id": "queue", "width": True} for panel in base["panels"]],
            [panel for panel in base["panels"] if panel["id"] != "queue"],
            base["panels"] + [base["panels"][0]],
        ]
        corrupt_documents += [json.dumps({**base, "panels": panels}) for panels in bad_panels]
        path = self.root / "corrupt.json"
        for document in corrupt_documents:
            path.write_text(document, encoding="utf-8")
            layout = tui.load_layout(path)
            self.assertEqual(layout.as_dict(), tui.default_layout().as_dict(), document[:80])
            self.assertEqual(path.read_text(encoding="utf-8"), document)

    def test_unknown_ids_are_dropped_from_otherwise_valid_layout(self) -> None:
        payload = _valid_layout_payload()
        payload["panels"].append(
            {"id": "bogus", "visible": False, "order": 9, "column": 2, "width": 12}
        )
        path = self.root / "layout.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        layout = tui.load_layout(path)
        self.assertEqual(len(layout.panels), 5)
        self.assertNotIn("bogus", {p.id for p in layout.panels})

    def test_valid_layout_roundtrip_including_half_width_and_duplicate_order(self) -> None:
        payload = _valid_layout_payload()
        payload["panels"][0]["width"] = "half"
        payload["panels"][1]["order"] = 1
        payload["panels"][2]["visible"] = False
        path = self.root / "custom.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        layout = tui.load_layout(path)
        self.assertEqual(layout.panel("queue").width, "half")
        self.assertFalse(layout.panel("runs").visible)
        self.assertEqual(
            [p.id for p in layout.ordered()],
            ["agents", "queue", "runs", "status", "backlog"],
        )
        self.assertEqual([p.id for p in layout.ordered(visible_only=True)][:2], ["agents", "queue"])

    def test_save_creates_parents_atomically_without_backup_for_valid(self) -> None:
        path = self.root / "deep" / "config" / "tui-layout.json"
        tui.save_layout(tui.default_layout(), path)
        self.assertTrue(path.is_file())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload, tui.default_layout().as_dict())
        self.assertFalse(path.with_name(path.name + ".bak").exists())
        self.assertEqual(list(path.parent.glob(".tui-layout-*.tmp")), [])

    def test_save_replaces_corrupt_and_keeps_bak(self) -> None:
        path = self.root / "tui-layout.json"
        path.write_text("{broken", encoding="utf-8")
        tui.save_layout(tui.default_layout(), path)
        self.assertEqual(path.with_name(path.name + ".bak").read_text(encoding="utf-8"), "{broken")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 1)

    def test_load_explicit_path_beats_env(self) -> None:
        explicit = self.root / "explicit.json"
        explicit.write_text(json.dumps(_valid_layout_payload()), encoding="utf-8")
        layout = tui.load_layout(explicit, env={"AGENTS_TUI_LAYOUT": str(self.root / "other.json")})
        self.assertEqual(layout.as_dict(), tui.default_layout().as_dict())
        self.assertEqual(len(layout.panels), 5)


class RenderTests(TuiTestBase):
    def test_80x24_frame_dimensions_and_chrome(self) -> None:
        with self.harness() as harness:
            frame = harness.render(80, 24)
            self.assertEqual(len(frame), 24)
            self.assertTrue(all(len(line) == 80 for line in frame))
            self.assertTrue(frame[0].startswith("┌"))
            self.assertTrue(frame[23].startswith("└"))
            self.assertIn("web: ok", frame[1])
            self.assertIn("cli: ok", frame[1])
            self.assertIn("refreshed 01:20:24", frame[1])
            self.assertEqual(frame[2].count("┬"), 1)
            self.assertEqual(frame[2].index("┬"), 1 + 24)
            self.assertIn("panel Queue", frame[21])
            self.assertIn("source web", frame[21])
            self.assertIn("state ok", frame[21])
            self.assertIn("2 agents", frame[21])
            self.assertIn("3 items", frame[21])
            self.assertIn("degraded 0", frame[21])
            self.assertIn("? help", frame[22])
            self.assertIn("q quit", frame[22])

    def test_all_five_panels_render_content(self) -> None:
        with self.harness() as harness:
            text = harness.frame_text()
            for title in ("[1] Queue", "[2] Agents", "[3] Runs", "[4] Status", "[5] Backlog"):
                self.assertIn(title, text)
            for needle in (
                "pm  Project lead",
                "msg_1797",
                "run_1797",
                "messages done 10 queued 3 running 1",
                "today tokens in 100 out 20",
                "counts ready 2",
                "SI-1",
            ):
                self.assertIn(needle, text)
            harness.press("4")
            harness.press("G")
            status_text = harness.frame_text()
            self.assertIn("tokens in 1000 out 50", status_text)
            self.assertIn("failures 3", status_text)

    def test_digit_focus_and_tab_cycle(self) -> None:
        with self.harness() as harness:
            self.assertEqual(harness.app.focus, "queue")
            self.assertIn(">[1] Queue", harness.frame_text())
            harness.press("3")
            self.assertEqual(harness.app.focus, "runs")
            self.assertIn(">[3] Runs", harness.frame_text())
            self.assertIn("panel Runs", harness.frame_text())
            harness.press("Tab")
            self.assertEqual(harness.app.focus, "status")
            harness.press("BTab")
            self.assertEqual(harness.app.focus, "runs")
            harness.press("BTab")
            self.assertEqual(harness.app.focus, "agents")
            harness.press("Tab")
            self.assertEqual(harness.app.focus, "runs")

    def test_selection_j_k_g_G(self) -> None:
        with self.harness() as harness:
            harness.press("3")
            self.assertEqual(harness.app.views["runs"].selected, 0)
            harness.press("j")
            self.assertEqual(harness.app.views["runs"].selected, 1)
            harness.press("j")
            self.assertEqual(harness.app.views["runs"].selected, 1)
            harness.press("G")
            self.assertEqual(harness.app.views["runs"].selected, 1)
            self.assertIn(">run_1798", harness.frame_text())
            harness.press("k")
            self.assertEqual(harness.app.views["runs"].selected, 0)
            harness.press("G")
            harness.press("g")
            self.assertEqual(harness.app.views["runs"].selected, 0)
            self.assertIn(">run_1797", harness.frame_text())

    def test_paging_keys(self) -> None:
        runs_payload = [
            {
                "id": f"run_{index}",
                "agent": "pm",
                "status": "completed",
                "exit_code": 0,
                "error_class": "unknown",
                "error": "-",
            }
            for index in range(30)
        ]
        snapshot = _copy_snapshot(runs=tui_data.normalize_runs(runs_payload))
        with self.harness(snapshot) as harness:
            harness.press("3")
            harness.render()
            page = harness.app.views["runs"].page
            self.assertGreater(page, 1)
            harness.press("PgDn")
            self.assertEqual(harness.app.views["runs"].selected, page)
            harness.press(" ")
            self.assertEqual(harness.app.views["runs"].selected, page * 2)
            harness.press("b")
            self.assertEqual(harness.app.views["runs"].selected, page)
            harness.press("PgUp")
            self.assertEqual(harness.app.views["runs"].selected, 0)
            harness.press("PgDn")
            harness.press("PgUp")
            self.assertEqual(harness.app.views["runs"].selected, 0)

    def test_enter_expands_and_collapses_queue_items(self) -> None:
        with self.harness() as harness:
            rows = harness.app._selected_rows()
            self.assertEqual(len(rows), 5)
            self.assertIn("msg_1797", harness.frame_text())
            harness.press("Enter")
            rows = harness.app._selected_rows()
            self.assertEqual(len(rows), 3)
            self.assertNotIn("msg_1797", harness.frame_text())
            self.assertIn("msg_1799", harness.frame_text())
            harness.press("Enter")
            self.assertEqual(len(harness.app._selected_rows()), 5)
            self.assertIn("msg_1797", harness.frame_text())

    def test_enter_expands_backlog_notes(self) -> None:
        with self.harness() as harness:
            harness.press("5")
            self.assertNotIn("notes needs a small follow-up", harness.frame_text())
            harness.press("Enter")
            self.assertIn("SI-1", harness.app.expanded_notes)
            self.assertIn("notes needs a small follow-up", harness.frame_text())
            harness.press("Enter")
            self.assertNotIn("SI-1", harness.app.expanded_notes)
            self.assertNotIn("notes needs a small follow-up", harness.frame_text())

    def test_filter_mode_enter_clear_and_navigation(self) -> None:
        with self.harness() as harness:
            harness.press("2")
            harness.press("/")
            self.assertTrue(harness.app.filter_mode)
            for char in "ops":
                harness.press(char)
            self.assertTrue(harness.app.filter_mode)
            self.assertIn("filter: ops_", harness.frame_text())
            harness.press("Enter")
            self.assertFalse(harness.app.filter_mode)
            self.assertEqual(len(harness.app._selected_rows()), 1)
            self.assertIn("filter “ops”", harness.frame_text())
            harness.press("n")
            harness.press("N")
            harness.press("/")
            harness.press("Esc")
            self.assertFalse(harness.app.filter_mode)
            self.assertEqual(harness.app.views["agents"].filter, "")
            self.assertEqual(len(harness.app._selected_rows()), 3)

    def test_filter_backspace_no_matches_and_esc_clears(self) -> None:
        with self.harness() as harness:
            harness.press("3")
            harness.press("/")
            for char in "zzz":
                harness.press(char)
            harness.press("Backspace")
            self.assertEqual(harness.app.views["runs"].filter, "zz")
            harness.press("Enter")
            self.assertEqual(harness.app._selected_rows(), [])
            self.assertIn("(no matches", harness.frame_text())
            harness.press("n")
            harness.press("N")
            harness.press("Esc")
            self.assertEqual(harness.app.views["runs"].filter, "")
            self.assertEqual(len(harness.app._selected_rows()), 2)

    def test_help_overlay_and_close_keys(self) -> None:
        with self.harness() as harness:
            harness.press("?")
            text = harness.frame_text()
            self.assertIn("agentsctl tui — help", text)
            self.assertIn("Read-only: no send, answer, dismiss, ack, retry or cancel.", text)
            self.assertIn("Layout: ~/.config/agents/tui-layout.json", text)
            self.assertIn("? close help", harness.frame_text())
            harness.press("j")
            self.assertEqual(harness.app.views["queue"].selected, 0)
            harness.press("?")
            self.assertFalse(harness.app.help_visible)
            harness.press("?")
            self.assertFalse(harness.press("q"))
            self.assertFalse(harness.app.help_visible)
            self.assertFalse(harness.app.quit_requested)
            harness.press("?")
            harness.press("Esc")
            self.assertFalse(harness.app.help_visible)

    def test_q_quits_and_Q_is_read_only_reserved(self) -> None:
        with self.harness() as harness:
            self.assertFalse(harness.press("Q"))
            self.assertIn("read-only MVP: write keys are not available", harness.frame_text())
            self.assertFalse(harness.app.quit_requested)
            self.assertTrue(harness.press("q"))
            self.assertTrue(harness.app.quit_requested)

    def test_unknown_keys_and_space_are_safe(self) -> None:
        with self.harness() as harness:
            for key in ("Z", "8", "Enter", "Backspace"):
                self.assertFalse(harness.press(key))
            self.assertEqual(len(harness.render()), 24)
            harness.press("1")
            harness.press(" ")
            self.assertGreaterEqual(harness.app.views["queue"].selected, 1)

    def test_minimum_size_and_too_small_message_and_recovery(self) -> None:
        with self.harness() as harness:
            frame = harness.render(60, 16)
            self.assertEqual(len(frame), 16)
            self.assertTrue(all(len(line) == 60 for line in frame))
            self.assertNotIn("terminal too small", "\n".join(frame))
            harness.press("3")
            harness.press("/")
            harness.press("r")
            harness.press("Enter")
            filter_before = harness.app.views["runs"].filter
            self.assertEqual(filter_before, "r")
            for cols, rows in ((59, 24), (80, 15), (55, 8)):
                tiny = harness.render(cols, rows)
                self.assertEqual(len(tiny), rows)
                self.assertTrue(all(len(line) == cols for line in tiny))
                message = f"terminal too small: 80x24 needed (have {cols}x{rows})"
                self.assertIn(message, "\n".join(tiny))
                self.assertFalse(harness.press("j", cols=cols, rows=rows))
                self.assertFalse(harness.press("Resize", cols=cols, rows=rows))
            tiny = harness.render(30, 8)
            self.assertIn("terminal too small", "\n".join(tiny))
            restored = harness.render(80, 24)
            self.assertEqual(len(restored), 24)
            self.assertEqual(harness.app.focus, "runs")
            self.assertEqual(harness.app.views["runs"].filter, filter_before)
            self.assertFalse(harness.layout_path.exists())

    def test_too_small_q_quits_and_question_toggles_help(self) -> None:
        with self.harness() as harness:
            harness.render(50, 10)
            self.assertFalse(harness.press("?"))
            self.assertTrue(harness.app.help_visible)
            self.assertIn("terminal too small", harness.frame_text())
            self.assertTrue(harness.press("q"))
            self.assertTrue(harness.app.quit_requested)

    def test_resize_preserves_selection_and_filter(self) -> None:
        with self.harness() as harness:
            harness.press("3")
            harness.press("j")
            harness.press("/")
            harness.press("r")
            harness.press("Enter")
            harness.render(80, 24)
            selected = harness.app.views["runs"].selected
            harness.render(60, 16)
            harness.render(100, 30)
            frame = harness.render(80, 24)
            self.assertEqual(harness.app.focus, "runs")
            self.assertEqual(harness.app.views["runs"].selected, selected)
            self.assertEqual(harness.app.views["runs"].filter, "r")
            self.assertEqual(len(frame), 24)

    def test_width_clamping_and_half_and_single_column(self) -> None:
        layout = tui.default_layout()
        layout.panel("queue").width = 999
        width = tui.column_widths(layout, 80)
        self.assertEqual(width[0], 77 - 20)
        self.assertEqual(sum(width), 77)
        layout.panel("queue").width = 1
        width = tui.column_widths(layout, 80)
        self.assertEqual(width[0], 20)
        layout.panel("queue").width = "half"
        width = tui.column_widths(layout, 80)
        self.assertEqual(width[0], 77 // 2)
        single = tui.Layout(version=1, columns=1, panels=tui.default_layout().panels)
        self.assertEqual(tui.column_widths(single, 80), [78])
        with self.harness() as harness:
            self.assertIn("Tab panel", harness.frame_text())

    def test_single_column_layout_renders_and_move_column_is_noop(self) -> None:
        payload = _valid_layout_payload()
        payload["columns"] = 1
        self.layout_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.harness() as harness:
            frame = harness.render(60, 16)
            self.assertNotIn("┬", frame[2])
            text = "\n".join(frame)
            for title in ("[1] Queue", "[2] Agents", "[3] Runs", "[4] Status", "[5] Backlog"):
                self.assertIn(title, text)
            self.assertFalse(harness.press("]"))
            self.assertIn("single column layout", harness.frame_text())
            self.assertEqual(json.loads(self.layout_path.read_text(encoding="utf-8"))["columns"], 1)

    def test_empty_states_render_without_degrading(self) -> None:
        snapshot = tui_data.Snapshot(
            panels={
                "queue": tui_data.Surface(tui_data.EMPTY, "queues are empty"),
                "agents": tui_data.Surface(tui_data.EMPTY, "no agents registered"),
                "runs": tui_data.Surface(tui_data.EMPTY, "no runs recorded"),
                "status": tui_data.Surface(tui_data.EMPTY, "no status counters yet"),
                "backlog": tui_data.Surface(tui_data.EMPTY, "backlog is empty"),
            },
            fetched_at="2026-12-18T01:20:24Z",
        )
        with self.harness(snapshot) as harness:
            text = harness.frame_text()
            self.assertIn("(empty) — queues are", text)
            self.assertIn("(empty) — no runs recorded", text)
            self.assertIn("degraded 0", text)
            self.assertNotIn("unavailable", text)

    def test_error_states_render_and_malformed_detail_is_80_chars(self) -> None:
        long_detail = "X" * 200
        snapshot = _copy_snapshot(
            queue=tui_data.Surface(tui_data.WEB_UNAVAILABLE, "Connection refused"),
            agents=tui_data.Surface(tui_data.CLI_UNAVAILABLE, "No module named agentsctl"),
            runs=tui_data.Surface(tui_data.MALFORMED, long_detail),
            status=tui_data.Surface(tui_data.EMPTY, "no status counters yet"),
        )
        with self.harness(snapshot) as harness:
            text = harness.frame_text()
            self.assertIn("web unavailable — Conn", text)
            self.assertIn("cli unavailable — No", text)
            self.assertIn("malformed json —", text)
            self.assertIn("degraded 3", text)
            self.assertIn("web: down", harness.frame_text())
            self.assertIn("cli: down", harness.frame_text())
            line = harness.app._error_line(tui_data.Surface(tui_data.MALFORMED, long_detail))
            self.assertEqual(line, "malformed json — " + "X" * 80)

    def test_header_web_down_when_queue_fell_back_to_cli_status(self) -> None:
        queue = tui_data.normalize_queue_from_status(
            {"agents": [["pm", "Project lead", "running", "2", "1", "0", "0", "0"]]}
        )
        with self.harness(_copy_snapshot(queue=queue)) as harness:
            text = harness.frame_text()
            self.assertIn("web: down", text)
            self.assertIn("cli: ok", text)
            self.assertIn("source cli-status", text)
            self.assertIn("degraded 0", text)

    def test_last_good_is_kept_when_refresh_errors(self) -> None:
        good = sample_snapshot()
        bad = _copy_snapshot(agents=tui_data.Surface(tui_data.CLI_UNAVAILABLE, "boom"))
        responses = [bad, good]

        def refresh():
            return responses.pop(0)

        with self.harness(good, refresh=refresh) as harness:
            harness.press("r")
            text = harness.frame_text()
            self.assertIn("cli unavailable — boom", text)
            self.assertIn("pm  Project lead", text)
            self.assertIn("cli: down", text)
            self.assertIn("degraded 1", text)
            harness.press("r")
            text = harness.frame_text()
            self.assertNotIn("cli unavailable — boom", text)
            self.assertIn("cli: ok", text)
            self.assertEqual(harness.app.refresh_count, 2)

    def test_all_surfaces_down_stays_usable_and_refresh_recovers(self) -> None:
        good = sample_snapshot()

        def refresh():
            return good

        with self.harness(down_snapshot(), refresh=refresh) as harness:
            text = harness.frame_text()
            self.assertIn("cli: down", text)
            self.assertIn("cli unavailable —", text)
            self.assertIn("degraded 5", text)
            self.assertIn("panel Queue", harness.frame_text())
            self.assertFalse(harness.press("Tab"))
            self.assertEqual(harness.app.focus, "agents")
            harness.press("?")
            self.assertTrue(harness.app.help_visible)
            harness.press("?")
            self.assertFalse(harness.app.help_visible)
            harness.press("r")
            text = harness.frame_text()
            self.assertIn("cli: ok", text)
            self.assertIn("pm  Project lead", text)
            self.assertIn("degraded 0", text)
            self.assertEqual(harness.app.refresh_count, 1)

    def test_refresh_exception_is_caught_into_status(self) -> None:
        def refresh():
            raise RuntimeError("offline")

        with self.harness(refresh=refresh) as harness:
            harness.press("r")
            text = harness.frame_text()
            self.assertIn("refresh failed: RuntimeError: offline", text)
            self.assertEqual(harness.app.refresh_count, 1)


class LayoutKeyTests(TuiTestBase):
    def test_hide_moves_focus_and_writes_layout(self) -> None:
        with self.harness() as harness:
            harness.press("x")
            self.assertEqual(harness.app.focus, "agents")
            self.assertFalse(harness.app.layout.panel("queue").visible)
            self.assertNotIn("[1] Queue", harness.frame_text())
            saved = json.loads(self.layout_path.read_text(encoding="utf-8"))
            self.assertFalse(next(p for p in saved["panels"] if p["id"] == "queue")["visible"])
            harness.press("x")
            self.assertEqual(harness.app.focus, "runs")
            for _ in range(3):
                harness.press("x")
            self.assertIsNone(harness.app.focus)
            self.assertIn("panel none", harness.frame_text())

    def test_hidden_digit_focus_is_ignored(self) -> None:
        with self.harness() as harness:
            harness.press("x")
            self.assertEqual(harness.app.focus, "agents")
            harness.press("1")
            self.assertEqual(harness.app.focus, "agents")
            self.assertIn("Queue is hidden (o to show)", harness.frame_text())

    def test_picker_show_cancel_and_no_hidden(self) -> None:
        with self.harness() as harness:
            harness.press("o")
            self.assertIsNone(harness.app.picker)
            self.assertIn("no hidden panels", harness.frame_text())
            harness.press("1")
            harness.press("x")
            harness.press("2")
            harness.press("x")
            self.assertEqual(harness.app.focus, "runs")
            harness.press("o")
            self.assertEqual(harness.app.picker, ["queue", "agents"])
            self.assertIn("show hidden panel", harness.frame_text())
            harness.press("Down")
            self.assertEqual(harness.app.picker_index, 1)
            harness.press("Esc")
            self.assertIsNone(harness.app.picker)
            self.assertFalse(harness.app.layout.panel("queue").visible)
            harness.press("o")
            harness.press("Down")
            harness.press("Enter")
            self.assertIsNone(harness.app.picker)
            self.assertTrue(harness.app.layout.panel("agents").visible)
            self.assertEqual(harness.app.focus, "agents")
            saved = json.loads(self.layout_path.read_text(encoding="utf-8"))
            self.assertTrue(next(p for p in saved["panels"] if p["id"] == "agents")["visible"])

    def test_picker_wraps_up_down(self) -> None:
        with self.harness() as harness:
            harness.press("1")
            harness.press("x")
            harness.press("o")
            harness.press("Up")
            self.assertEqual(harness.app.picker_index, 0)
            harness.press("Down")
            self.assertEqual(harness.app.picker_index, 0)

    def test_J_K_moves_panel_order_and_persists(self) -> None:
        with self.harness() as harness:
            harness.press("1")
            harness.press("J")
            order = {p.id: p.order for p in harness.app.layout.panels}
            self.assertGreater(order["queue"], order["agents"])
            self.assertIn("moved Queue down", harness.frame_text())
            saved = json.loads(self.layout_path.read_text(encoding="utf-8"))
            saved_order = {p["id"]: p["order"] for p in saved["panels"]}
            self.assertEqual(saved_order, order)
            harness.press("K")
            order = {p.id: p.order for p in harness.app.layout.panels}
            self.assertLess(order["queue"], order["agents"])
            harness.press("K")
            order = {p.id: p.order for p in harness.app.layout.panels}
            self.assertEqual(order["queue"], 1)

    def test_square_brackets_move_panel_between_columns(self) -> None:
        with self.harness() as harness:
            harness.press("1")
            harness.press("]")
            panel = harness.app.layout.panel("queue")
            self.assertEqual(panel.column, 2)
            self.assertEqual(panel.width, 0)
            saved = json.loads(self.layout_path.read_text(encoding="utf-8"))
            self.assertEqual(next(p for p in saved["panels"] if p["id"] == "queue")["column"], 2)
            harness.press("]")
            self.assertEqual(harness.app.layout.panel("queue").column, 2)
            harness.press("[")
            panel = harness.app.layout.panel("queue")
            self.assertEqual(panel.column, 1)
            self.assertEqual(panel.width, 24)
            self.assertIn("moved Queue to column 1", harness.frame_text())

    def test_w_cycles_width_24_32_40_half_and_persists(self) -> None:
        with self.harness() as harness:
            harness.press("1")
            expected = [32, 40, "half", 24, 32]
            for width in expected:
                harness.press("w")
                panel = harness.app.layout.panel("queue")
                self.assertEqual(panel.width, width)
                self.assertEqual(harness.app.layout.panel("agents").width, width)
                self.assertEqual(harness.app.layout.panel("runs").width, 0)
                saved = json.loads(self.layout_path.read_text(encoding="utf-8"))
                self.assertEqual(next(p for p in saved["panels"] if p["id"] == "queue")["width"], width)
                harness.render(80, 24)
            harness.press("]")
            harness.press("w")
            self.assertEqual(harness.app.layout.panel("queue").width, 24)
            self.assertEqual(harness.app.layout.panel("runs").width, 24)
            self.assertEqual(harness.app.layout.panel("agents").width, 0)
            self.assertEqual(tui.column_widths(harness.app.layout, 80)[1], 24)

    def test_corrupt_layout_is_replaced_only_on_layout_key(self) -> None:
        self.layout_path.write_text("{corrupt", encoding="utf-8")
        with self.harness() as harness:
            harness.render(80, 24)
            harness.press("j")
            harness.press("?")
            harness.press("?")
            self.assertEqual(self.layout_path.read_text(encoding="utf-8"), "{corrupt")
            self.assertFalse(self.layout_path.with_name(self.layout_path.name + ".bak").exists())
            harness.press("x")
            self.assertEqual(
                self.layout_path.with_name(self.layout_path.name + ".bak").read_text(encoding="utf-8"),
                "{corrupt",
            )
            self.assertEqual(json.loads(self.layout_path.read_text(encoding="utf-8"))["version"], 1)

    def test_layout_save_error_is_reported_not_raised(self) -> None:
        with self.harness() as harness:
            with mock.patch.object(tui, "save_layout", side_effect=OSError("read-only")):
                self.assertFalse(harness.press("x"))
            self.assertFalse(harness.app.layout.panel("queue").visible)
            self.assertIn("layout not saved: OSError: read-only", harness.frame_text())

    def test_only_layout_keys_and_q_never_write(self) -> None:
        with self.harness() as harness:
            calls: list[str] = []

            def forbidden(*args, **kwargs):
                calls.append("save")
                raise AssertionError("save called")

            with mock.patch.object(tui, "save_layout", side_effect=forbidden):
                for key in ("2", "j", "k", "Tab", "g", "G", "?", "?", "r", "Q"):
                    self.assertFalse(harness.press(key))
                harness.press("/")
                harness.press("a")
                harness.press("Enter")
                harness.press("Esc")
                harness.render(60, 16)
                harness.render(80, 24)
                self.assertFalse(harness.layout_path.exists())
                self.assertTrue(harness.press("q"))
            self.assertEqual(calls, [])

    def test_read_only_paths_do_not_open_writes_or_launch_subprocesses(self) -> None:
        with self.harness() as harness:
            real_open = builtins.open

            def guarded_open(file, mode="r", *args, **kwargs):
                if any(flag in mode for flag in ("w", "a", "x", "+")):
                    raise AssertionError(f"write open: {file} {mode}")
                return real_open(file, mode, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=guarded_open), mock.patch(
                "subprocess.Popen", side_effect=AssertionError("subprocess launched")
            ), mock.patch("subprocess.run", side_effect=AssertionError("subprocess launched")):
                for key in ("1", "2", "3", "4", "5", "j", "k", "g", "G", "Enter", "?", "?", "r", "Q"):
                    harness.press(key)
                harness.press("/")
                harness.press("p")
                harness.press("Enter")
                harness.press("Esc")
                harness.render(80, 24)
                self.assertTrue(harness.press("q"))
            self.assertFalse(harness.layout_path.exists())


class CursesAdapterTests(TuiTestBase):
    def test_map_curses_key(self) -> None:
        self.assertEqual(tui.map_curses_key("\t"), "Tab")
        self.assertEqual(tui.map_curses_key("\x1b"), "Esc")
        self.assertEqual(tui.map_curses_key("\n"), "Enter")
        self.assertEqual(tui.map_curses_key("\r"), "Enter")
        self.assertEqual(tui.map_curses_key("\x7f"), "Backspace")
        self.assertEqual(tui.map_curses_key("\b"), "Backspace")
        self.assertEqual(tui.map_curses_key("x"), "x")
        self.assertEqual(tui.map_curses_key("?"), "?")
        self.assertEqual(tui.map_curses_key(" "), " ")
        self.assertEqual(tui.map_curses_key(curses.KEY_UP), "Up")
        self.assertEqual(tui.map_curses_key(curses.KEY_DOWN), "Down")
        self.assertEqual(tui.map_curses_key(curses.KEY_NPAGE), "PgDn")
        self.assertEqual(tui.map_curses_key(curses.KEY_PPAGE), "PgUp")
        self.assertEqual(tui.map_curses_key(curses.KEY_ENTER), "Enter")
        self.assertEqual(tui.map_curses_key(curses.KEY_BTAB), "BTab")
        self.assertEqual(tui.map_curses_key(curses.KEY_BACKSPACE), "Backspace")
        self.assertEqual(tui.map_curses_key(curses.KEY_RESIZE), "Resize")
        self.assertEqual(tui.map_curses_key(999999), "")

    def test_question_question_mark_normalizes(self) -> None:
        self.assertEqual(normalize_key("Space"), " ")
        self.assertEqual(normalize_key("Down"), "Down")
        self.assertEqual(normalize_key("x"), "x")

    def test_run_curses_loop_handles_keys_resize_and_quit(self) -> None:
        class FakeScreen:
            def __init__(self) -> None:
                self.size = (24, 80)
                self.events: list[object] = ["2", curses.KEY_RESIZE, "q"]
                self.drawn: list[list[str]] = []
                self.refreshes = 0

            def getmaxyx(self):
                return self.size

            def erase(self):
                pass

            def addnstr(self, y, x, text, cols):
                while len(self.drawn) <= y:
                    self.drawn.append([])
                self.drawn[y].append(text[:cols])

            def refresh(self):
                self.refreshes += 1

            def get_wch(self):
                event = self.events.pop(0)
                if event == curses.KEY_RESIZE:
                    self.size = (30, 100)
                return event

            def keypad(self, flag):
                pass

        screen = FakeScreen()
        app = tui.TuiApp(sample_snapshot(), env=self.env)
        with mock.patch.object(tui.curses, "wrapper", side_effect=lambda fn: fn(screen)), mock.patch.object(
            tui.curses, "curs_set", side_effect=curses.error
        ):
            self.assertEqual(tui.run_curses(app), 0)
        self.assertTrue(app.quit_requested)
        # initial 80x24 frame, resize redraw at 100x30, and quit redraw.
        self.assertGreaterEqual(screen.refreshes, 3)
        self.assertEqual(app.size, (100, 30))
        flat = ["".join(parts) for parts in screen.drawn]
        self.assertTrue(any("panel Agents" in line for line in flat))

    def test_run_curses_loop_tolerates_errors_and_keyboard_interrupt(self) -> None:
        class FakeScreen:
            def __init__(self) -> None:
                self.events: list[object] = [curses.error("transient"), KeyboardInterrupt()]

            def getmaxyx(self):
                return (24, 80)

            def erase(self):
                pass

            def addnstr(self, y, x, text, cols):
                raise curses.error("write failed")

            def refresh(self):
                pass

            def get_wch(self):
                event = self.events.pop(0)
                if isinstance(event, BaseException):
                    raise event
                return event

            def keypad(self, flag):
                pass

        app = tui.TuiApp(sample_snapshot(), env=self.env)
        with mock.patch.object(tui.curses, "wrapper", side_effect=lambda fn: fn(FakeScreen())), mock.patch.object(
            tui.curses, "curs_set", side_effect=lambda flag: None
        ):
            self.assertEqual(tui.run_curses(app), 130)

    def test_main_help_exits_zero_without_curses(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            tui.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("agentsctl-tui", out.getvalue())
        self.assertIn("--layout", out.getvalue())

    def test_launcher_is_executable_and_help_runs(self) -> None:
        launcher = ROOT / "agentsctl-tui"
        self.assertTrue(launcher.is_file())
        self.assertTrue(launcher.stat().st_mode & stat.S_IXUSR)
        text = launcher.read_text(encoding="utf-8")
        self.assertIn("python3 -m agentsctl.tui", text)
        self.assertNotIn("agentsctl.cli", text)
        completed = subprocess.run(
            [str(launcher), "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("agentsctl-tui", completed.stdout)

    def test_smoke_script_runs_headlessly(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(ROOT / "system" / "tests" / "tui_smoke.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("tui smoke OK:", completed.stdout)

    def test_tui_does_not_define_agentsctl_tui_verb(self) -> None:
        source = (ROOT / "system" / "agentsctl" / "tui.py").read_text(encoding="utf-8")
        self.assertNotIn("cli.py", source)
        self.assertEqual(tui.main.__module__, "agentsctl.tui")


class HarnessTests(TuiTestBase):
    def test_harness_script_and_quit(self) -> None:
        with self.harness() as harness:
            frames, quit_seen = harness.script(["?", "?", "q"])
            self.assertEqual(len(frames), 3)
            self.assertTrue(quit_seen)
            self.assertTrue(all(len(frame) == 24 for frame in frames))
            self.assertTrue(all(len(line) == 80 for frame in frames for line in frame))

    def test_harness_render_asserts_geometry(self) -> None:
        with self.harness() as harness:
            frame = harness.render(60, 16)
            self.assertEqual((len(frame), len(frame[0])), (16, 60))
            with self.assertRaises(AssertionError):
                harness.app.render_lines = lambda cols, rows: ["short"]
                harness.render(60, 16)


if __name__ == "__main__":
    unittest.main()
