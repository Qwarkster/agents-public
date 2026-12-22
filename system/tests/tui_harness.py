"""Headless key-driven harness for the curses TUI (T2).

The harness drives :class:`agentsctl.tui.TuiApp` one canonical key at a time
and renders plain-text frames, so a test (or the smoke script) never needs a
real terminal.  Run it directly to inspect a scripted session::

    python3 system/tests/tui_harness.py --keys "?,j,Tab,q"
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import tui_data  # noqa: E402
from agentsctl.tui import TuiApp  # noqa: E402

SPECIAL_KEYS = {
    "Space": " ",
    "Enter": "Enter",
    "Esc": "Esc",
    "Tab": "Tab",
    "BTab": "BTab",
    "Down": "Down",
    "Up": "Up",
    "PgDn": "PgDn",
    "PgUp": "PgUp",
    "Backspace": "Backspace",
    "Resize": "Resize",
}


def normalize_key(token: str) -> str:
    return SPECIAL_KEYS.get(token, token)


def sample_snapshot() -> tui_data.Snapshot:
    """A realistic all-ok snapshot built through the T1 normalizers."""
    queue = tui_data.normalize_queue(
        {
            "capacity": 2,
            "agents": [
                {
                    "name": "pm",
                    "role": "Project lead",
                    "state": "running",
                    "queued": 2,
                    "running": 1,
                    "needs_input": 0,
                    "user_review": 0,
                    "dead": 0,
                    "items": [
                        {
                            "id": "msg_1797",
                            "subject": "deliver x",
                            "state": "queued",
                            "type": "task",
                            "project": "delve",
                        },
                        {
                            "id": "msg_1798",
                            "subject": "review y",
                            "state": "queued",
                            "type": "task",
                            "project": "agents",
                        },
                    ],
                },
                {
                    "name": "ops",
                    "role": "Org infrastructure engineer",
                    "state": "idle",
                    "queued": 1,
                    "running": 0,
                    "needs_input": 0,
                    "user_review": 0,
                    "dead": 0,
                    "items": [
                        {
                            "id": "msg_1799",
                            "subject": "provider",
                            "state": "queued",
                            "type": "task",
                            "project": "-",
                        }
                    ],
                },
            ],
        }
    )
    agents = tui_data.normalize_agents(
        {
            "agents": [
                ["pm", "Project lead", "running", "2", "1", "0", "0", "0"],
                ["ops", "Org infrastructure engineer", "idle", "1", "0", "0", "0", "0"],
                ["main", "Chief of Staff", "idle", "0", "0", "0", "0", "0"],
            ],
            "message_counts": {"queued": 3, "running": 1},
        }
    )
    runs = tui_data.normalize_runs(
        [
            {
                "id": "run_1797",
                "agent": "pm",
                "status": "completed",
                "exit_code": 0,
                "stop_cause": None,
                "error_class": "unknown",
                "error": "-",
                "started_at": "2026-12-18T01:00:00Z",
            },
            {
                "id": "run_1798",
                "agent": "ops",
                "status": "failed",
                "exit_code": 1,
                "stop_cause": "error",
                "error_class": "turn_budget",
                "error": "turn budget exhausted",
                "started_at": "2026-12-18T01:10:00Z",
            },
        ]
    )
    status = tui_data.normalize_status(
        {
            "message_counts": {"queued": 3, "running": 1, "done": 10},
            "today": {"input_tokens": 100, "output_tokens": 20},
            "runs": [
                {
                    "id": "run_1797",
                    "agent": "pm",
                    "status": "completed",
                    "exit_code": 0,
                    "tokens": "1/2",
                    "started_at": "2026-12-18T01:00:00Z",
                }
            ],
            "location": {"name": "home", "open": True, "parked": 0},
            "deviations": {"open": 1, "review_owed": 0, "fix_pending": 0, "flag": False},
            "schedules": [{"id": "sched_1"}],
        }
    )
    metrics = tui_data.normalize_metrics(
        {
            "generated_at": "2026-12-18T01:20:00Z",
            "window_days": 7,
            "queued": 3,
            "running": 1,
            "runs": {"total": 10, "by_status": {"completed": 7, "failed": 3}},
            "failures": {"total": 3, "by_class": {"thinking_400": 2, "provider": 1}},
            "tokens": {"input": 1000, "output": 50},
            "cost": {"est_usd": 1.5},
        }
    )
    status.data["metrics"] = metrics.data
    status.data["metrics_state"] = metrics.state
    backlog = tui_data.normalize_backlog(
        {
            "path": "SELF-IMPROVEMENT.md",
            "counts": {"ready": 2, "pending": 1, "done": 5},
            "next_ready": {"id": "SI-1"},
            "items": [
                {
                    "id": "SI-1",
                    "area": "memory",
                    "size": "S",
                    "state": "ready",
                    "item": "do x",
                    "notes": "needs a small follow-up",
                },
                {
                    "id": "SI-2",
                    "area": "tui",
                    "size": "M",
                    "state": "pending",
                    "item": "finish y",
                },
            ],
        }
    )
    return tui_data.Snapshot(
        panels={
            "queue": queue,
            "agents": agents,
            "runs": runs,
            "status": status,
            "backlog": backlog,
        },
        fetched_at="2026-12-18T01:20:24Z",
    )


def down_snapshot() -> tui_data.Snapshot:
    """Every surface down (simulates a disconnected host)."""
    return tui_data.Snapshot(
        panels={
            "queue": tui_data.Surface(tui_data.CLI_UNAVAILABLE, "Connection refused"),
            "agents": tui_data.Surface(tui_data.CLI_UNAVAILABLE, "No module named agentsctl"),
            "runs": tui_data.Surface(tui_data.CLI_UNAVAILABLE, "timed out after 20s"),
            "status": tui_data.Surface(tui_data.CLI_UNAVAILABLE, "exit 1"),
            "backlog": tui_data.Surface(tui_data.CLI_UNAVAILABLE, "FileNotFoundError: missing"),
        },
        fetched_at="2026-12-18T01:21:00Z",
    )


class HeadlessHarness:
    """Key-driven TUI driver with deterministic 80x24 frames."""

    def __init__(
        self,
        snapshot: tui_data.Snapshot | None = None,
        *,
        layout=None,
        layout_path: str | Path | None = None,
        env: dict[str, str] | None = None,
        refresh=None,
        cols: int = 80,
        rows: int = 24,
    ) -> None:
        self._tempdir: tempfile.TemporaryDirectory | None = None
        if env is None and layout_path is None:
            self._tempdir = tempfile.TemporaryDirectory(prefix="agentsctl-tui-headless-")
            env = {"AGENTS_TUI_LAYOUT": str(Path(self._tempdir.name) / "tui-layout.json")}
        self.env = env
        self.cols = cols
        self.rows = rows
        self.app = TuiApp(
            snapshot if snapshot is not None else sample_snapshot(),
            layout=layout,
            layout_path=layout_path,
            env=env,
            refresh=refresh,
        )
        self.app.set_size(cols, rows)
        self.keys: list[str] = []

    @property
    def layout_path(self) -> Path | None:
        if self.env and self.env.get("AGENTS_TUI_LAYOUT"):
            return Path(self.env["AGENTS_TUI_LAYOUT"])
        return None

    def close(self) -> None:
        if self._tempdir is not None:
            self._tempdir.cleanup()
            self._tempdir = None

    def __enter__(self) -> "HeadlessHarness":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def press(self, key: str, *, cols: int | None = None, rows: int | None = None) -> bool:
        """Set the size if given, deliver one key, return True on quit."""
        if cols is not None or rows is not None:
            self.cols = cols if cols is not None else self.cols
            self.rows = rows if rows is not None else self.rows
            self.app.set_size(self.cols, self.rows)
        token = normalize_key(key)
        self.keys.append(token)
        return self.app.handle_key(token)

    def render(self, cols: int | None = None, rows: int | None = None) -> list[str]:
        if cols is not None or rows is not None:
            self.cols = cols if cols is not None else self.cols
            self.rows = rows if rows is not None else self.rows
        frame = self.app.render_lines(self.cols, self.rows)
        assert len(frame) == self.rows, (len(frame), self.rows)
        assert all(len(line) == self.cols for line in frame)
        return frame

    def frame_text(self, cols: int | None = None, rows: int | None = None) -> str:
        return "\n".join(self.render(cols, rows))

    def script(
        self,
        keys: list[str],
        *,
        cols: int | None = None,
        rows: int | None = None,
    ) -> tuple[list[list[str]], bool]:
        """Deliver every key and collect the frame after each one."""
        frames: list[list[str]] = []
        quit_seen = False
        for key in keys:
            if cols is not None or rows is not None:
                quit_seen = self.press(key, cols=cols, rows=rows)
            else:
                quit_seen = self.press(key)
            frames.append(self.render())
            if quit_seen:
                break
        return frames, quit_seen


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drive the agents TUI headlessly.")
    parser.add_argument("--keys", default="", help="comma-separated keys, e.g. '?,j,Tab,Down,q'")
    parser.add_argument("--size", default="80x24", help="COLSxROWS (default 80x24)")
    parser.add_argument("--layout", help="layout file path")
    parser.add_argument("--down", action="store_true", help="render the all-surfaces-down fixture")
    args = parser.parse_args(argv)
    cols, rows = (int(part) for part in args.size.lower().split("x", 1))
    env = None
    layout_path = args.layout
    if layout_path is None:
        env = {"AGENTS_TUI_LAYOUT": os.path.join(tempfile.gettempdir(), "agentsctl-tui-harness-layout.json")}
    harness = HeadlessHarness(
        down_snapshot() if args.down else sample_snapshot(),
        layout_path=layout_path,
        env=env,
        cols=cols,
        rows=rows,
    )
    try:
        keys = [token for token in (part.strip() for part in args.keys.split(",")) if token]
        for key in keys:
            if harness.press(key):
                print(f"[key {key!r} -> quit]")
                break
            print("=" * cols)
            print(f"key: {key}")
            print(harness.frame_text())
        if not keys:
            print(harness.frame_text())
    finally:
        harness.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
