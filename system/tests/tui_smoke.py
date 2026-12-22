#!/usr/bin/env python3
"""Headless smoke test for the read-only curses TUI (T2).

Run with:  python3 system/tests/tui_smoke.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl.tui import load_layout  # noqa: E402
from system.tests.tui_harness import HeadlessHarness, down_snapshot, sample_snapshot  # noqa: E402


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def main() -> int:
    checks = 0
    with tempfile.TemporaryDirectory(prefix="agentsctl-tui-smoke-") as tmp:
        root = Path(tmp)
        layout_path = root / "tui-layout.json"
        env = {"AGENTS_TUI_LAYOUT": str(layout_path), "AGENTS_LOCATION": "home"}
        harness = HeadlessHarness(sample_snapshot(), env=env)
        try:
            frame = harness.render(80, 24)
            _check(len(frame) == 24 and all(len(line) == 80 for line in frame), "80x24 frame geometry")
            text = "\n".join(frame)
            for title in ("[1] Queue", "[2] Agents", "[3] Runs", "[4] Status", "[5] Backlog"):
                _check(title in text, f"missing panel title {title}")
                checks += 1
            _check("web: ok" in frame[1] and "cli: ok" in frame[1], "header web/cli states")
            _check("refreshed 01:20:24" in frame[1], "header refresh time")
            _check("degraded 0" in frame[21], "degraded count")
            checks += 3

            harness.press("?")
            help_text = harness.frame_text()
            _check("agentsctl tui — help" in help_text, "help overlay title")
            _check("Read-only: no send, answer, dismiss, ack, retry or cancel." in help_text, "help overlay read-only")
            _check(not harness.press("q"), "q closes help instead of quitting")
            _check(not harness.app.help_visible, "help closed")
            checks += 4

            harness.press("2")
            _check("panel Agents" in harness.frame_text(), "focus key 2")
            harness.press("/")
            for char in "ops":
                harness.press(char)
            harness.press("Enter")
            filtered = harness.frame_text()
            _check("ops" in filtered, "filter matches ops")
            agent_rows = harness.app._selected_rows()
            _check(len(agent_rows) == 1 and "ops" in agent_rows[0].search, "filter hides non-matching agents")
            harness.press("Esc")
            _check(len(harness.app._selected_rows()) == 3, "Esc clears filter")
            checks += 4

            harness.press("1")
            harness.press("x")
            _check(layout_path.exists(), "x writes layout")
            saved = json.loads(layout_path.read_text(encoding="utf-8"))
            queue = next(panel for panel in saved["panels"] if panel["id"] == "queue")
            _check(queue["visible"] is False, "x hides queue in layout")
            harness.press("o")
            _check("show hidden panel" in harness.frame_text(), "hidden panel picker")
            harness.press("Enter")
            _check("panel Queue" in harness.frame_text(), "picker shows queue")
            checks += 5

            harness.press("]")
            saved = json.loads(layout_path.read_text(encoding="utf-8"))
            queue = next(panel for panel in saved["panels"] if panel["id"] == "queue")
            _check(queue["column"] == 2, ") moves queue to column 2")
            harness.press("[")
            harness.press("w")
            saved = json.loads(layout_path.read_text(encoding="utf-8"))
            queue = next(panel for panel in saved["panels"] if panel["id"] == "queue")
            _check(queue["width"] == 32, "w cycles column width 24 -> 32")
            checks += 3

            harness.press("J")
            saved = json.loads(layout_path.read_text(encoding="utf-8"))
            order = {panel["id"]: panel["order"] for panel in saved["panels"]}
            _check(order["queue"] > order["agents"], "J moves queue down in panel order")
            harness.press("K")
            checks += 2

            small = harness.render(60, 16)
            _check(len(small) == 16 and all(len(line) == 60 for line in small), "60x16 frame geometry")
            _check("terminal too small" not in "\n".join(small), "60x16 is allowed")
            tiny = harness.render(50, 10)
            _check("terminal too small: 80x24 needed (have 50x10)" in "\n".join(tiny), "minimum size message")
            _check(not harness.press("j", cols=50, rows=10), "tiny keys ignored")
            _check(harness.press("q", cols=50, rows=10), "tiny q quits")
            checks += 4
        finally:
            harness.close()

        down = HeadlessHarness(down_snapshot(), env=env)
        try:
            down_text = down.frame_text()
            _check("cli: down" in down_text, "all-down header cli state")
            _check("cli unavailable —" in down_text, "all-down panel rendering")
            _check("degraded 5" in down_text, "all-down degraded count")
            _check(not down.press("Tab") and "panel" in down.frame_text(), "all-down focus still works")
            _check(down.press("q"), "all-down q quits")
            checks += 5
        finally:
            down.close()

        corrupt_path = root / "corrupt.json"
        corrupt_path.write_text("{not json", encoding="utf-8")
        corrupt_env = {"AGENTS_TUI_LAYOUT": str(corrupt_path)}
        loaded = load_layout(env=corrupt_env)
        _check(loaded.columns == 2 and len(loaded.panels) == 5, "corrupt layout defaults")
        _check(corrupt_path.read_text(encoding="utf-8") == "{not json", "corrupt layout not rewritten on read")
        corrupt = HeadlessHarness(sample_snapshot(), env=corrupt_env)
        try:
            corrupt.press("x")
            _check((root / "corrupt.json.bak").read_text(encoding="utf-8") == "{not json", "corrupt backup kept")
            saved = json.loads(corrupt_path.read_text(encoding="utf-8"))
            _check(saved["version"] == 1, "corrupt layout replaced with v1")
        finally:
            corrupt.close()
        checks += 3

    print(f"tui smoke OK: {checks} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
