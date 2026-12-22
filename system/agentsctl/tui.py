"""Read-only stdlib curses TUI for agentsctl (T2).

Entry point without a new ``agentsctl`` verb::

    ./agentsctl-tui
    PYTHONPATH=system python3 -m agentsctl.tui

The app renders the read-only snapshot from :mod:`agentsctl.tui_data` at
80x24 (minimum 60x16), persists panel show/hide/order/column/width changes in
a local JSON layout file, and never sends a control-plane request.  The
``TuiApp`` class is independent of curses so tests and the headless harness
can drive it one key at a time.
"""

from __future__ import annotations

import argparse
import curses
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import tui_data

PANEL_IDS = tui_data.PANELS
PANEL_LABELS = {
    "queue": "Queue",
    "agents": "Agents",
    "runs": "Runs",
    "status": "Status",
    "backlog": "Backlog",
}
PANEL_KEYS = {"1": "queue", "2": "agents", "3": "runs", "4": "status", "5": "backlog"}
PANEL_NUMBERS = {pid: str(i + 1) for i, pid in enumerate(PANEL_IDS)}

MIN_COLS = 60
MIN_ROWS = 16
NOMINAL_COLS = 80
NOMINAL_ROWS = 24

WIDTH_CYCLE: tuple[int | str, ...] = (24, 32, 40, "half")
LAYOUT_VERSION = 1

HELP_LINES = [
    "  1-5  focus panel        Tab/Shift-Tab  next/prev panel",
    "  j/k  move row           PgDn/PgUp      page",
    "  g/G  first/last         Enter          expand/collapse",
    "  /    filter             Esc            clear filter",
    "  x    hide panel         o              show hidden panel",
    "  K/J  move panel         [ ]            move column",
    "  w    column width       r              refresh",
    "  ?    close help         q              quit",
    "  Read-only: no send, answer, dismiss, ack, retry or cancel.",
    "  Layout: ~/.config/agents/tui-layout.json (XDG_CONFIG_HOME/agents/…)",
]

HELP_HINTS = "? close help  Esc close  q close"


# ---------------------------------------------------------------------------
# layout model + persistence
# ---------------------------------------------------------------------------


@dataclass
class PanelLayout:
    id: str
    visible: bool = True
    order: int = 1
    column: int = 1
    width: int | str = 0

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "visible": self.visible,
            "order": self.order,
            "column": self.column,
            "width": self.width,
        }

    def copy(self) -> "PanelLayout":
        return PanelLayout(self.id, self.visible, self.order, self.column, self.width)


@dataclass
class Layout:
    version: int = LAYOUT_VERSION
    columns: int = 2
    panels: list[PanelLayout] = field(default_factory=list)

    def panel(self, pid: str) -> PanelLayout:
        for panel in self.panels:
            if panel.id == pid:
                return panel
        raise KeyError(pid)

    def ordered(self, *, visible_only: bool = False) -> list[PanelLayout]:
        panels = [p for p in self.panels if p.visible or not visible_only]
        return sorted(panels, key=lambda p: (p.order, p.id))

    def copy(self) -> "Layout":
        return Layout(self.version, self.columns, [p.copy() for p in self.panels])

    def normalize_orders(self) -> None:
        for index, panel in enumerate(self.ordered(), start=1):
            panel.order = index

    def as_dict(self) -> dict:
        return {
            "version": self.version,
            "columns": self.columns,
            "panels": [p.as_dict() for p in self.panels],
        }


def default_layout() -> Layout:
    """The documented five-panel, two-column default layout."""
    panels = []
    defaults = {
        "queue": (1, 1, 24),
        "agents": (2, 1, 24),
        "runs": (3, 2, 0),
        "status": (4, 2, 0),
        "backlog": (5, 2, 0),
    }
    for pid in PANEL_IDS:
        order, column, width = defaults[pid]
        panels.append(PanelLayout(pid, True, order, column, width))
    return Layout(LAYOUT_VERSION, 2, panels)


def resolve_layout_path(env: dict[str, str] | None = None) -> Path:
    """First match wins: $AGENTS_TUI_LAYOUT, XDG, then ~/.config."""
    env = os.environ if env is None else env
    explicit = env.get("AGENTS_TUI_LAYOUT")
    if explicit:
        return Path(explicit).expanduser()
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "agents" / "tui-layout.json"
    home = env.get("HOME") or os.path.expanduser("~")
    return Path(home).expanduser() / ".config" / "agents" / "tui-layout.json"


def _valid_width(value: Any) -> bool:
    if value == "half":
        return True
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_layout(payload: Any) -> Layout:
    """Validate a layout document; raise ValueError on any invalid check."""
    if not isinstance(payload, dict):
        raise ValueError("layout: expected object")
    if payload.get("version") != LAYOUT_VERSION or isinstance(payload.get("version"), bool):
        raise ValueError("layout.version: expected 1")
    columns = payload.get("columns")
    if not isinstance(columns, int) or isinstance(columns, bool) or columns not in (1, 2):
        raise ValueError("layout.columns: expected 1 or 2")
    raw_panels = payload.get("panels")
    if not isinstance(raw_panels, list):
        raise ValueError("layout.panels: expected array")
    panels: dict[str, PanelLayout] = {}
    for raw in raw_panels:
        if not isinstance(raw, dict):
            raise ValueError("layout.panels[]: expected object")
        pid = raw.get("id")
        if not isinstance(pid, str):
            raise ValueError("layout.panels[].id: expected string")
        if pid not in PANEL_IDS:
            # Unknown ids are dropped, not treated as corruption.
            continue
        if pid in panels:
            raise ValueError(f"layout.panels: duplicate id {pid}")
        visible = raw.get("visible")
        if not isinstance(visible, bool):
            raise ValueError("layout.panels[].visible: expected boolean")
        order = raw.get("order")
        if not isinstance(order, int) or isinstance(order, bool) or order < 0:
            raise ValueError("layout.panels[].order: expected non-negative integer")
        column = raw.get("column")
        if not isinstance(column, int) or isinstance(column, bool) or column not in (1, 2):
            raise ValueError("layout.panels[].column: expected 1 or 2")
        width = raw.get("width")
        if not _valid_width(width):
            raise ValueError("layout.panels[].width: expected non-negative integer or half")
        panels[pid] = PanelLayout(pid, visible, order, column, width)
    if set(panels) != set(PANEL_IDS):
        missing = sorted(set(PANEL_IDS) - set(panels))
        raise ValueError(f"layout.panels: missing {', '.join(missing)}")
    return Layout(LAYOUT_VERSION, columns, [panels[pid] for pid in PANEL_IDS])


def load_layout(path: str | Path | None = None, *, env: dict[str, str] | None = None) -> Layout:
    """Load a valid layout or return the default; never writes anything."""
    target = Path(path).expanduser() if path is not None else resolve_layout_path(env)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return default_layout()
    try:
        return _parse_layout(json.loads(text))
    except (ValueError, TypeError):
        return default_layout()


def _is_valid_layout_file(path: Path) -> bool:
    try:
        _parse_layout(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return False
    return True


def save_layout(
    layout: Layout,
    path: str | Path | None = None,
    *,
    env: dict[str, str] | None = None,
) -> Path:
    """Write a valid v1 layout atomically; keep a corrupt input as .bak."""
    target = Path(path).expanduser() if path is not None else resolve_layout_path(env)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and not _is_valid_layout_file(target):
        shutil.copy2(target, target.with_name(target.name + ".bak"))
    data = json.dumps(layout.as_dict(), indent=2) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".tui-layout-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except OSError:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return target


# ---------------------------------------------------------------------------
# geometry
# ---------------------------------------------------------------------------


def _stored_width(layout: Layout, column: int) -> int | str:
    for panel in layout.ordered():
        effective = panel.column if layout.columns == 2 else 1
        if effective == column:
            return panel.width
    return 0


def _spec_cells(spec: int | str, usable: int) -> int:
    if spec == "half":
        return max(1, usable // 2)
    return int(spec)


def _clamp_column_width(width: int, usable: int) -> int:
    if usable < 40:
        return max(1, usable // 2)
    return max(20, min(int(width), usable - 20))


def column_widths(layout: Layout, cols: int) -> list[int]:
    """Recompute panel column widths from the current terminal width."""
    if layout.columns == 1:
        return [max(1, cols - 2)]
    usable = max(1, cols - 3)
    left_spec = _stored_width(layout, 1)
    right_spec = _stored_width(layout, 2)
    if left_spec in (0, None) and right_spec in (0, None):
        left = _clamp_column_width(24, usable)
        right = usable - left
    elif left_spec in (0, None):
        right = _clamp_column_width(_spec_cells(right_spec, usable), usable)
        left = usable - right
    elif right_spec in (0, None):
        left = _clamp_column_width(_spec_cells(left_spec, usable), usable)
        right = usable - left
    else:
        left = _clamp_column_width(_spec_cells(left_spec, usable), usable)
        right = usable - left
    return [max(1, left), max(1, right)]


def next_width(spec: int | str) -> int | str:
    if spec == 24:
        return 32
    if spec == 32:
        return 40
    if spec == 40:
        return "half"
    return 24


# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------


def _clean(text: Any) -> str:
    return str(text).replace("\t", "  ").replace("\r", " ").replace("\n", " ")


def _fit(text: Any, width: int) -> str:
    text = _clean(text)
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def _pad(text: Any, width: int) -> str:
    return _fit(text, width).ljust(max(0, width))


# ---------------------------------------------------------------------------
# rows for rendering
# ---------------------------------------------------------------------------


@dataclass
class Row:
    key: str
    lines: list[str]
    search: str
    toggle: str | None = None


@dataclass
class PanelView:
    selected: int = 0
    scroll: int = 0
    filter: str = ""
    page: int = 10


# ---------------------------------------------------------------------------
# app
# ---------------------------------------------------------------------------


class TuiApp:
    """Curses-independent read-only TUI state machine."""

    def __init__(
        self,
        snapshot: tui_data.Snapshot | None = None,
        *,
        layout: Layout | None = None,
        layout_path: str | Path | None = None,
        env: dict[str, str] | None = None,
        refresh: Callable[[], tui_data.Snapshot] | None = None,
    ) -> None:
        self.env = env
        self.layout_path = Path(layout_path) if layout_path is not None else None
        self.layout = layout if layout is not None else load_layout(layout_path, env=env)
        self.refresh = refresh
        self.size = (NOMINAL_COLS, NOMINAL_ROWS)
        self.snapshot = snapshot if snapshot is not None else _empty_snapshot()
        self.last_good: dict[str, dict] = {}
        self._adopt_snapshot(self.snapshot)
        self.focus: str | None = self._first_visible()
        self.views = {pid: PanelView() for pid in PANEL_IDS}
        self.collapsed: set[str] = set()
        self.expanded_notes: set[str] = set()
        self.help_visible = False
        self.filter_mode = False
        self.picker: list[str] | None = None
        self.picker_index = 0
        self.status_message = ""
        self.refresh_count = 0
        self.quit_requested = False

    # -- snapshot / state -------------------------------------------------

    def _adopt_snapshot(self, snapshot: tui_data.Snapshot) -> None:
        self.snapshot = snapshot
        panels = getattr(snapshot, "panels", {}) or {}
        for pid in PANEL_IDS:
            surface = panels.get(pid)
            if surface is None:
                continue
            if surface.state == tui_data.OK:
                self.last_good[pid] = surface.data
            elif surface.state == tui_data.EMPTY:
                self.last_good.pop(pid, None)

    def _surface(self, pid: str) -> tui_data.Surface:
        panels = getattr(self.snapshot, "panels", {}) or {}
        surface = panels.get(pid)
        if surface is None:
            return tui_data.Surface(tui_data.MALFORMED, "unknown panel")
        return surface

    def _visible_ordered(self) -> list[PanelLayout]:
        return self.layout.ordered(visible_only=True)

    def _first_visible(self) -> str | None:
        visible = self._visible_ordered()
        return visible[0].id if visible else None

    def set_size(self, cols: int, rows: int) -> None:
        self.size = (max(1, cols), max(1, rows))

    def _too_small(self) -> bool:
        cols, rows = self.size
        return cols < MIN_COLS or rows < MIN_ROWS

    # -- refresh ----------------------------------------------------------

    def refresh_now(self) -> tui_data.Snapshot:
        self.refresh_count += 1
        if self.refresh is None:
            self.status_message = "refreshed"
            return self.snapshot
        try:
            snapshot = self.refresh()
        except Exception as exc:  # noqa: BLE001 - a transport must not crash the TUI
            self.status_message = f"refresh failed: {type(exc).__name__}: {exc}"[:120]
            return self.snapshot
        if isinstance(snapshot, tui_data.Snapshot):
            self._adopt_snapshot(snapshot)
            self.status_message = "refreshed"
            return snapshot
        self.status_message = "refresh failed: no snapshot"
        return self.snapshot

    # -- layout persistence ----------------------------------------------

    def _save_layout(self, message: str) -> None:
        try:
            save_layout(self.layout, self.layout_path, env=self.env)
            self.status_message = message
        except OSError as exc:
            self.status_message = f"layout not saved: {type(exc).__name__}: {exc}"[:120]

    # -- key handling -----------------------------------------------------

    def handle_key(self, key: str) -> bool:
        """Handle one canonical key; return True when the app should quit."""
        if key == "Resize":
            return False
        if self._too_small():
            if key == "q":
                self.quit_requested = True
                return True
            if key == "?":
                self.help_visible = not self.help_visible
            return False
        if self.help_visible:
            if key in ("?", "Esc", "q"):
                self.help_visible = False
            return False
        if self.picker is not None:
            self._handle_picker_key(key)
            return False
        if self.filter_mode:
            self._handle_filter_key(key)
            return False
        if key == "q":
            self.quit_requested = True
            return True
        if key == "?":
            self.help_visible = True
            return False
        if key in PANEL_KEYS:
            self._focus_panel(PANEL_KEYS[key])
            return False
        if key in ("Tab", "BTab", "BTAB", "Shift-Tab"):
            self._cycle_focus(1 if key == "Tab" else -1)
            return False
        if key in ("j", "Down"):
            self._move_selection(1)
            return False
        if key in ("k", "Up"):
            self._move_selection(-1)
            return False
        if key in ("PgDn", "PageDown", " "):
            self._page_selection(1)
            return False
        if key in ("PgUp", "PageUp", "b"):
            self._page_selection(-1)
            return False
        if key == "g":
            self._set_selection(0)
            return False
        if key == "G":
            self._set_selection(None, last=True)
            return False
        if key in ("Enter", "KEY_ENTER"):
            self._toggle_selected()
            return False
        if key == "/":
            if self.focus is not None:
                self.filter_mode = True
                self.status_message = ""
            return False
        if key in ("n", "N"):
            self._next_match(1 if key == "n" else -1)
            return False
        if key == "Esc":
            self._clear_filter()
            return False
        if key == "x":
            self._hide_active()
            return False
        if key == "o":
            self._open_picker()
            return False
        if key == "K":
            self._move_panel(-1)
            return False
        if key == "J":
            self._move_panel(1)
            return False
        if key == "[":
            self._move_column(1)
            return False
        if key == "]":
            self._move_column(2)
            return False
        if key == "w":
            self._cycle_width()
            return False
        if key == "r":
            self.refresh_now()
            return False
        if key == "Q":
            self.status_message = "read-only MVP: write keys are not available"
            return False
        return False

    def _handle_filter_key(self, key: str) -> None:
        if self.focus is None:
            self.filter_mode = False
            return
        view = self.views[self.focus]
        if key == "Esc":
            view.filter = ""
            view.selected = 0
            view.scroll = 0
            self.filter_mode = False
            return
        if key in ("Enter", "KEY_ENTER"):
            self.filter_mode = False
            return
        if key == "Backspace":
            view.filter = view.filter[:-1]
            view.selected = 0
            view.scroll = 0
            return
        if len(key) == 1 and key.isprintable():
            view.filter += key
            view.selected = 0
            view.scroll = 0

    def _handle_picker_key(self, key: str) -> None:
        hidden = self.picker or []
        if key == "Esc":
            self.picker = None
            return
        if not hidden:
            self.picker = None
            return
        if key in ("Down", "j"):
            self.picker_index = (self.picker_index + 1) % len(hidden)
            return
        if key in ("Up", "k"):
            self.picker_index = (self.picker_index - 1) % len(hidden)
            return
        if key in ("Enter", "KEY_ENTER"):
            pid = hidden[self.picker_index]
            panel = self.layout.panel(pid)
            panel.visible = True
            self.focus = pid
            self.picker = None
            self._save_layout(f"shown {PANEL_LABELS[pid]}")

    def _focus_panel(self, pid: str) -> None:
        if self.layout.panel(pid).visible:
            self.focus = pid
            self.status_message = ""
        else:
            self.status_message = f"{PANEL_LABELS[pid]} is hidden (o to show)"

    def _cycle_focus(self, delta: int) -> None:
        visible = self._visible_ordered()
        if not visible:
            self.focus = None
            return
        ids = [p.id for p in visible]
        if self.focus not in ids:
            self.focus = ids[0]
            return
        self.focus = ids[(ids.index(self.focus) + delta) % len(ids)]

    def _selected_rows(self, pid: str | None = None) -> list[Row]:
        pid = pid or self.focus
        if pid is None:
            return []
        surface = self._surface(pid)
        data: dict = {}
        if surface.state == tui_data.OK:
            data = surface.data
        elif pid in self.last_good:
            data = self.last_good[pid]
        _, rows = self._build_panel(pid, data)
        view = self.views[pid]
        if view.filter:
            needle = view.filter.lower()
            rows = [r for r in rows if needle in r.search.lower()]
        return rows

    def _move_selection(self, delta: int) -> None:
        if self.focus is None:
            return
        rows = self._selected_rows()
        if not rows:
            return
        view = self.views[self.focus]
        view.selected = max(0, min(len(rows) - 1, view.selected + delta))

    def _page_selection(self, direction: int) -> None:
        if self.focus is None:
            return
        view = self.views[self.focus]
        rows = self._selected_rows()
        if not rows:
            return
        jump = max(1, view.page)
        view.selected = max(0, min(len(rows) - 1, view.selected + direction * jump))

    def _set_selection(self, index: int | None, *, last: bool = False) -> None:
        if self.focus is None:
            return
        rows = self._selected_rows()
        if not rows:
            return
        view = self.views[self.focus]
        view.selected = len(rows) - 1 if last else max(0, int(index or 0))

    def _next_match(self, delta: int) -> None:
        if self.focus is None:
            return
        view = self.views[self.focus]
        if not view.filter:
            self.status_message = "no filter"
            return
        rows = self._selected_rows()
        if not rows:
            return
        view.selected = (view.selected + delta) % len(rows)

    def _clear_filter(self) -> None:
        if self.focus is None:
            return
        view = self.views[self.focus]
        view.filter = ""
        view.selected = 0
        view.scroll = 0

    def _toggle_selected(self) -> None:
        if self.focus is None:
            return
        rows = self._selected_rows()
        if not rows:
            return
        view = self.views[self.focus]
        index = max(0, min(len(rows) - 1, view.selected))
        row = rows[index]
        if not row.toggle:
            return
        kind, _, value = row.toggle.partition(":")
        if kind == "queue_agent":
            if value in self.collapsed:
                self.collapsed.remove(value)
            else:
                self.collapsed.add(value)
        elif kind == "backlog_notes":
            if value in self.expanded_notes:
                self.expanded_notes.remove(value)
            else:
                self.expanded_notes.add(value)

    def _hide_active(self) -> None:
        if self.focus is None:
            return
        pid = self.focus
        panel = self.layout.panel(pid)
        panel.visible = False
        visible = self._visible_ordered()
        if visible:
            current = self.layout.ordered()
            ids = [p.id for p in current]
            old_index = ids.index(pid)
            after = [p for p in visible if ids.index(p.id) > old_index]
            self.focus = after[0].id if after else visible[0].id
        else:
            self.focus = None
        self._save_layout(f"hidden {PANEL_LABELS[pid]}")

    def _open_picker(self) -> None:
        hidden = [p.id for p in self.layout.ordered() if not p.visible]
        if not hidden:
            self.status_message = "no hidden panels"
            return
        self.picker = hidden
        self.picker_index = 0

    def _move_panel(self, delta: int) -> None:
        if self.focus is None or self.layout.columns == 0:
            return
        visible = self._visible_ordered()
        if len(visible) < 2:
            return
        ids = [p.id for p in visible]
        if self.focus not in ids:
            return
        pos = ids.index(self.focus)
        target_pos = pos + delta
        if target_pos < 0 or target_pos >= len(visible):
            return
        neighbour = visible[target_pos].id
        all_panels = self.layout.ordered()
        all_ids = [p.id for p in all_panels]
        a, b = all_ids.index(self.focus), all_ids.index(neighbour)
        all_panels[a], all_panels[b] = all_panels[b], all_panels[a]
        for index, panel in enumerate(all_panels, start=1):
            panel.order = index
        self.layout.panels = all_panels
        self._save_layout(f"moved {PANEL_LABELS[self.focus]} {'up' if delta < 0 else 'down'}")

    def _move_column(self, target: int) -> None:
        if self.focus is None:
            return
        if self.layout.columns == 1:
            if target != 1:
                self.status_message = "single column layout"
            return
        panel = self.layout.panel(self.focus)
        if panel.column == target:
            return
        existing = [
            p.width
            for p in self.layout.ordered()
            if p.column == target and p.id != panel.id
        ]
        panel.column = target
        panel.width = existing[0] if existing else (0 if target == 2 else 24)
        self._save_layout(f"moved {PANEL_LABELS[panel.id]} to column {target}")

    def _cycle_width(self) -> None:
        if self.focus is None:
            return
        panel = self.layout.panel(self.focus)
        column = panel.column if self.layout.columns == 2 else 1
        current = _stored_width(self.layout, column)
        new = next_width(current)
        for item in self.layout.panels:
            if self.layout.columns == 1 or item.column == column:
                item.width = new
            else:
                item.width = 0
        self._save_layout(f"column {column} width {new}")

    # -- rows -------------------------------------------------------------

    def _build_panel(self, pid: str, data: dict) -> tuple[list[str], list[Row]]:
        if pid == "queue":
            return self._build_queue(data)
        if pid == "agents":
            return self._build_agents(data)
        if pid == "runs":
            return self._build_runs(data)
        if pid == "status":
            return self._build_status(data)
        if pid == "backlog":
            return self._build_backlog(data)
        return [], []

    def _build_queue(self, data: dict) -> tuple[list[str], list[Row]]:
        rows: list[Row] = []
        for ai, agent in enumerate(data.get("agents", []) or []):
            name = str(agent.get("name", "?"))
            key = f"{ai}:{name}"
            collapsed = key in self.collapsed
            marker = "▸" if collapsed else "▾"
            role = str(agent.get("role", "-"))
            state = str(agent.get("state", "unknown"))
            first = f"{marker} {name}  {role}  {state}"
            second = (
                f" Q {agent.get('queued', 0)} R {agent.get('running', 0)}"
                f" N {agent.get('needs_input', 0)} U {agent.get('user_review', 0)}"
                f" D {agent.get('dead', 0)}"
            )
            items = agent.get("items", []) or []
            search = " ".join(
                [name, role, state, *(str(item.get("id", "")) for item in items)]
            )
            rows.append(
                Row(
                    key=f"queue_agent:{key}",
                    lines=[first, second],
                    search=search,
                    toggle=f"queue_agent:{key}",
                )
            )
            if collapsed:
                continue
            for ii, item in enumerate(items):
                item_id = str(item.get("id", "?"))
                item_type = str(item.get("type", "-"))
                project = str(item.get("project", "-"))
                subject = str(item.get("subject", ""))
                deferred = "  (deferred)" if item.get("deferred") else ""
                line = f"  {item_id}  {item_type}  {project}  {subject}{deferred}"
                search = " ".join(
                    [
                        name,
                        item_id,
                        subject,
                        item_type,
                        project,
                        str(item.get("state", "")),
                        "deferred" if item.get("deferred") else "",
                    ]
                )
                rows.append(Row(f"queue_item:{key}:{ii}", [line], search))
        return [], rows

    def _build_agents(self, data: dict) -> tuple[list[str], list[Row]]:
        rows: list[Row] = []
        for ai, agent in enumerate(data.get("agents", []) or []):
            name = str(agent.get("name", "?"))
            role = str(agent.get("role", "-"))
            state = str(agent.get("state", "unknown"))
            first = f"{name}  {role}  {state}"
            second = (
                f" Q {agent.get('queued', 0)} R {agent.get('running', 0)}"
                f" N {agent.get('needs_input', 0)} D {agent.get('dead', 0)}"
            )
            search = " ".join([name, role, state])
            rows.append(Row(f"agent:{ai}:{name}", [first, second], search))
        return [], rows

    def _build_runs(self, data: dict) -> tuple[list[str], list[Row]]:
        rows: list[Row] = []
        for ri, run in enumerate(data.get("runs", []) or []):
            run_id = str(run.get("id", "?"))
            agent = str(run.get("agent", "-"))
            status = str(run.get("status", "unknown"))
            exit_code = run.get("exit_code")
            stop = run.get("stop_cause") or "-"
            error_class = str(run.get("error_class", "unknown"))
            error = str(run.get("error", ""))
            started = str(run.get("started_at", ""))
            line = (
                f"{run_id}  {agent}  {status}  exit={exit_code}"
                f"  stop={stop}  {error_class}  {error}  {started}"
            )
            search = " ".join([run_id, agent, status, error_class, error, started])
            rows.append(Row(f"run:{ri}:{run_id}", [line], search))
        return [], rows

    def _build_status(self, data: dict) -> tuple[list[str], list[Row]]:
        lines: list[str] = []
        message_counts = data.get("message_counts") or {}
        if message_counts:
            parts = " ".join(f"{key} {value}" for key, value in sorted(message_counts.items()))
            lines.append(f"messages {parts}")
        today = data.get("today") or {}
        lines.append(
            f"today tokens in {today.get('input_tokens', 0)} out {today.get('output_tokens', 0)}"
        )
        location = data.get("location") or {}
        lines.append(
            f"location {location.get('name', '-')}  open {bool(location.get('open'))}"
            f"  parked {location.get('parked', 0)}"
        )
        deviations = data.get("deviations") or {}
        lines.append(
            f"deviations open {deviations.get('open', 0)}"
            f" review {deviations.get('review_owed', 0)}"
            f" fix {deviations.get('fix_pending', 0)}"
            f" flag {bool(deviations.get('flag'))}"
        )
        lines.append(
            f"schedules {data.get('schedules', 0)}  deferred {data.get('deferred_count', 0)}"
        )
        metrics = data.get("metrics") or {}
        if metrics:
            lines.append(
                f"metrics window {metrics.get('window_days', 0)}d"
                f" runs {metrics.get('runs_total', 0)}"
                f" ok {metrics.get('runs_completed', 0)}"
                f" fail {metrics.get('runs_failed', 0)}"
            )
            failures = metrics.get("failures_by_class") or {}
            failure_text = " ".join(f"{key} {value}" for key, value in sorted(failures.items()))
            lines.append(
                f"failures {metrics.get('failures_total', 0)}"
                + (f" {failure_text}" if failure_text else "")
            )
            lines.append(
                f"tokens in {metrics.get('tokens_in', 0)}"
                f" out {metrics.get('tokens_out', 0)}"
                f" usd {metrics.get('est_usd')}"
            )
        metrics_state = data.get("metrics_state")
        if metrics_state and metrics_state not in (tui_data.OK, tui_data.EMPTY):
            lines.append(
                f"metrics {tui_data.state_label(str(metrics_state))} — "
                f"{data.get('metrics_detail', '')}"
            )
        lines = [_clean(line) for line in lines if line]
        rows = [Row(f"status:{i}", [line], line) for i, line in enumerate(lines)]
        return [], rows

    def _build_backlog(self, data: dict) -> tuple[list[str], list[Row]]:
        fixed: list[str] = []
        counts = data.get("counts") or {}
        if counts:
            preferred = ["ready", "pending", "in_progress", "gated", "blocked", "done", "dropped"]
            ordered = [key for key in preferred if key in counts]
            ordered += sorted(key for key in counts if key not in preferred)
            summary = "counts " + " ".join(f"{key} {counts[key]}" for key in ordered)
            if data.get("next_ready"):
                summary += f"  next {data['next_ready']}"
            fixed.append(summary)
        elif data.get("next_ready"):
            fixed.append(f"next {data['next_ready']}")
        rows: list[Row] = []
        for ii, item in enumerate(data.get("items", []) or []):
            item_id = str(item.get("id", "?"))
            area = str(item.get("area", "-"))
            size = str(item.get("size", "-"))
            state = str(item.get("state", "?"))
            text = str(item.get("item", ""))
            notes = str(item.get("notes", ""))
            line = f"{item_id}  {area}  {size}  {state}  {text}"
            lines = [line]
            if item_id in self.expanded_notes and notes:
                lines.append(f"  notes {notes}")
            search = " ".join([item_id, area, size, state, text, notes])
            rows.append(
                Row(
                    f"backlog:{ii}:{item_id}",
                    lines,
                    search,
                    toggle=f"backlog_notes:{item_id}",
                )
            )
        return fixed, rows

    # -- rendering --------------------------------------------------------

    def _header_line(self) -> str:
        web_state = self._web_state()
        cli_state = self._cli_state()
        build = self._build_label()
        location = (self.env or os.environ).get("AGENTS_LOCATION", "home")
        refreshed = self._refresh_label()
        return (
            f"agentsctl tui  {location}  build {build}"
            f"  web: {web_state}  cli: {cli_state}  refreshed {refreshed}"
        )

    def _build_label(self) -> str:
        snapshot = self.snapshot
        build = getattr(snapshot, "build", "")
        if not build:
            status = self._surface("status")
            if status.state == tui_data.OK:
                build = status.data.get("build", "")
        if not build:
            build = (self.env or os.environ).get("AGENTS_BUILD", "")
        return str(build) if build else "-"

    def _refresh_label(self) -> str:
        fetched = getattr(self.snapshot, "fetched_at", "") or ""
        if "T" in fetched and len(fetched) >= 19:
            return fetched.split("T", 1)[1][:8]
        return fetched[:8] if fetched else "--:--:--"

    def _web_state(self) -> str:
        surface = self._surface("queue")
        source = surface.data.get("source") if isinstance(surface.data, dict) else None
        if surface.state in (tui_data.OK, tui_data.EMPTY):
            return "down" if source == "cli-status" else "ok"
        if surface.state in (tui_data.WEB_UNAVAILABLE, tui_data.MALFORMED):
            return "down" if source != "cli-status" else "down"
        return "unknown"

    def _cli_state(self) -> str:
        states = [self._surface(pid).state for pid in ("agents", "runs", "status", "backlog")]
        queue = self._surface("queue")
        if queue.state in (tui_data.OK, tui_data.EMPTY) and (queue.data or {}).get("source") == "cli-status":
            states.append(queue.state)
        if any(state == tui_data.CLI_UNAVAILABLE for state in states):
            return "down"
        if any(state in (tui_data.OK, tui_data.EMPTY) for state in states):
            return "ok"
        if any(state == tui_data.MALFORMED for state in states):
            return "ok"
        return "unknown"

    def _degraded_count(self) -> int:
        panels = getattr(self.snapshot, "panels", {}) or {}
        return sum(
            1
            for pid in PANEL_IDS
            if (panels.get(pid) or tui_data.Surface(tui_data.MALFORMED)).state
            not in (tui_data.OK, tui_data.EMPTY)
        )

    def _status_line(self) -> str:
        degraded = self._degraded_count()
        if self.focus is None:
            base = f"panel none  degraded {degraded}"
        else:
            pid = self.focus
            surface = self._surface(pid)
            data = surface.data if isinstance(surface.data, dict) else {}
            if pid == "queue":
                count = f"{len(data.get('agents', []) or [])} agents"
                items = sum(len(a.get("items", []) or []) for a in data.get("agents", []) or [])
                count += f"  {items} items"
                source = data.get("source", "web")
            elif pid == "agents":
                count = f"{len(data.get('agents', []) or [])} agents"
                source = "cli"
            elif pid == "runs":
                count = f"{len(data.get('runs', []) or [])} runs"
                source = "cli"
            elif pid == "status":
                count = f"schedules {data.get('schedules', 0)}"
                source = "cli"
            else:
                count = f"{len(data.get('items', []) or [])} items"
                source = "cli"
            view = self.views[pid]
            extra = f"  filter “{view.filter}”" if view.filter else ""
            base = (
                f"panel {PANEL_LABELS[pid]}  source {source}"
                f"  state {tui_data.state_label(surface.state)}  {count}"
                f"  degraded {degraded}{extra}"
            )
        return base

    def _hints_line(self) -> str:
        if self.help_visible:
            base = HELP_HINTS
        elif self.picker is not None:
            base = "↑/↓ select  Enter show  Esc cancel"
        elif self.filter_mode and self.focus is not None:
            view = self.views[self.focus]
            base = f"filter: {view.filter}_  Enter apply  Esc clear"
        else:
            base = "? help  r refresh  / filter  q quit  Tab panel  x hide  o show  K/J move  [ ] col  w width"
        if self.status_message:
            return f"{self.status_message}  {base}"
        return base

    def _error_line(self, surface: tui_data.Surface) -> str:
        state = surface.state
        if state == tui_data.CLI_UNAVAILABLE:
            label = "cli unavailable"
        elif state == tui_data.WEB_UNAVAILABLE:
            label = "web unavailable"
        elif state == tui_data.MALFORMED:
            label = "malformed json"
        else:
            label = tui_data.state_label(state)
        detail = _clean(surface.detail or "")
        if state == tui_data.MALFORMED:
            detail = detail[:80]
        elif len(detail) > 120:
            detail = detail[:119] + "…"
        return f"{label} — {detail}".rstrip(" —")

    def _empty_line(self, surface: tui_data.Surface) -> str:
        return f"(empty) — {_clean(surface.detail)}".rstrip(" —")

    def _render_panel(self, pid: str, width: int, height: int) -> list[str]:
        if height <= 0:
            return []
        marker = ">" if self.focus == pid else " "
        title = f"{marker}[{PANEL_NUMBERS[pid]}] {PANEL_LABELS[pid]}"
        if height == 1:
            return [_pad(title, width)]
        body_h = height - 1
        surface = self._surface(pid)
        state = surface.state
        data: dict = {}
        prefix_lines: list[str] = []
        rows: list[Row] = []
        if state == tui_data.EMPTY:
            prefix_lines = [self._empty_line(surface)]
        elif state != tui_data.OK:
            prefix_lines = [self._error_line(surface)]
            if pid in self.last_good:
                fixed, rows = self._build_panel(pid, self.last_good[pid])
                prefix_lines = [self._error_line(surface), *fixed]
        else:
            data = surface.data if isinstance(surface.data, dict) else {}
            fixed, rows = self._build_panel(pid, data)
            prefix_lines = list(fixed)
        view = self.views[pid]
        if state in (tui_data.OK, tui_data.EMPTY) and view.filter:
            needle = view.filter.lower()
            if state == tui_data.EMPTY:
                rows = []
            else:
                rows = [row for row in rows if needle in row.search.lower()]
        elif state not in (tui_data.OK, tui_data.EMPTY) and view.filter:
            needle = view.filter.lower()
            rows = [row for row in rows if needle in row.search.lower()]
        if not rows and not prefix_lines and state in (tui_data.OK, tui_data.EMPTY):
            prefix_lines = [self._empty_line(tui_data.Surface(tui_data.EMPTY, "no rows"))]
        if view.filter and not rows and state in (tui_data.OK, tui_data.EMPTY):
            prefix_lines = [f"(no matches for “{view.filter}”)"]
        elif view.filter and not rows:
            prefix_lines.append(f"(no matches for “{view.filter}”)")
        if rows:
            view.selected = max(0, min(view.selected, len(rows) - 1))
        else:
            view.selected = 0
        flat: list[tuple[int | None, str]] = [(None, line) for line in prefix_lines]
        for idx, row in enumerate(rows):
            for li, line in enumerate(row.lines):
                prefix = ">" if idx == view.selected and li == 0 else " "
                flat.append((idx, prefix + line))
        if rows:
            start = next((i for i, (tag, _) in enumerate(flat) if tag == view.selected), 0)
            end = max(
                i + 1 for i, (tag, _) in enumerate(flat) if tag == view.selected
            )
            if start < view.scroll:
                view.scroll = start
            elif end > view.scroll + body_h:
                view.scroll = max(start, end - body_h)
        max_scroll = max(0, len(flat) - body_h)
        view.scroll = max(0, min(view.scroll, max_scroll))
        view.page = max(1, body_h - 1)
        visible = flat[view.scroll : view.scroll + body_h]
        body = [_fit(text, width) for _, text in visible]
        body += [""] * max(0, body_h - len(body))
        return [_pad(title, width)] + [_pad(line, width) for line in body[:body_h]]

    def _render_column(self, panels: list[PanelLayout], width: int, height: int) -> list[str]:
        if not panels:
            return [" " * width for _ in range(height)]
        count = len(panels)
        base = height // count
        remainder = height % count
        lines: list[str] = []
        for index, panel in enumerate(panels):
            alloc = base + (1 if index < remainder else 0)
            if alloc <= 0:
                continue
            lines.extend(self._render_panel(panel.id, width, alloc))
        if len(lines) < height:
            lines.extend([" " * width for _ in range(height - len(lines))])
        return lines[:height]

    @staticmethod
    def _box_top(prefix: str, inner: int) -> str:
        top_width = inner - 2
        if len(prefix) > top_width:
            text = _fit(prefix, top_width)
        else:
            text = prefix + "─" * (top_width - len(prefix))
        return "┌" + text + "┐"

    def _help_box(self, cols: int, rows: int) -> list[str]:
        longest = max([len(line) for line in HELP_LINES] + [len("agentsctl tui — help")])
        inner = max(24, min(cols - 4, longest + 4))
        top_text = "─ agentsctl tui — help "
        if len(top_text) > inner - 2:
            top_text = "─ help "
        box = [self._box_top(top_text, inner)]
        for line in HELP_LINES:
            box.append("│ " + _pad(line, inner - 4) + " │")
        box.append("└" + "─" * (inner - 2) + "┘")
        return box

    def _picker_box(self, cols: int) -> list[str]:
        hidden = self.picker or []
        width = min(52, max(24, cols - 4))
        box = [self._box_top("─ show hidden panel ", width)]
        for index, pid in enumerate(hidden):
            marker = ">" if index == self.picker_index else " "
            label = f"{marker} [{PANEL_NUMBERS[pid]}] {PANEL_LABELS[pid]}"
            box.append("│ " + _pad(label, width - 4) + " │")
        box.append("│ " + _pad("↑/↓ select  Enter show  Esc cancel", width - 4) + " │")
        box.append("└" + "─" * (width - 2) + "┘")
        return box

    def _overlay(self, frame: list[str], box: list[str], cols: int, rows: int) -> None:
        if not box:
            return
        width = len(box[0])
        height = len(box)
        x = max(0, (cols - width) // 2)
        y = max(0, (rows - height) // 2)
        for offset, line in enumerate(box):
            y_pos = y + offset
            if y_pos < 0 or y_pos >= len(frame):
                continue
            current = frame[y_pos]
            line = _pad(line, width)
            frame[y_pos] = (current[:x] + line + current[x + width :])[:cols]

    def _too_small_frame(self, cols: int, rows: int) -> list[str]:
        frame = [" " * cols for _ in range(rows)]
        text = f"terminal too small: 80x24 needed (have {cols}x{rows})"
        text = _fit(text, cols)
        if rows > 0:
            x = max(0, (cols - len(text)) // 2)
            row = [" "] * cols
            row[x : x + len(text)] = list(text)
            frame[rows // 2] = "".join(row)
        return frame

    def render_lines(self, cols: int | None = None, rows: int | None = None) -> list[str]:
        if cols is not None and rows is not None:
            self.set_size(cols, rows)
        cols, rows = self.size
        if self._too_small():
            return self._too_small_frame(cols, rows)

        header = self._header_line()
        widths = column_widths(self.layout, cols)
        content_h = rows - 7
        verticals = self.layout.columns == 2
        if verticals:
            left_w, right_w = widths
            cols_panels: list[list[PanelLayout]] = [[], []]
            for panel in self.layout.ordered(visible_only=True):
                index = 0 if panel.column == 1 else 1
                cols_panels[index].append(panel)
            left = self._render_column(cols_panels[0], left_w, content_h)
            right = self._render_column(cols_panels[1], right_w, content_h)
            body = [
                "│" + _pad(left[i], left_w) + "│" + _pad(right[i], right_w) + "│"
                for i in range(content_h)
            ]
            split_top = "├" + "─" * left_w + "┬" + "─" * right_w + "┤"
            split_bottom = "├" + "─" * left_w + "┴" + "─" * right_w + "┤"
        else:
            width = widths[0]
            panels = self.layout.ordered(visible_only=True)
            column = self._render_column(panels, width, content_h)
            body = ["│" + _pad(column[i], width) + "│" for i in range(content_h)]
            split_top = "├" + "─" * width + "┤"
            split_bottom = "├" + "─" * width + "┤"

        title_prefix = "─ agentsctl tui "
        top_inner = title_prefix + "─" * max(0, cols - 2 - len(title_prefix))
        frame = [
            "┌" + _fit(top_inner, cols - 2) + "┐",
            "│" + _pad(header, cols - 2) + "│",
            split_top,
            *body,
            split_bottom,
            "│" + _pad(self._status_line(), cols - 2) + "│",
            "│" + _pad(self._hints_line(), cols - 2) + "│",
            "└" + "─" * (cols - 2) + "┘",
        ]
        if self.help_visible:
            self._overlay(frame, self._help_box(cols, rows), cols, rows)
        elif self.picker is not None:
            self._overlay(frame, self._picker_box(cols), cols, rows)
        return [ _pad(line, cols) for line in frame[:rows] ]


def _empty_snapshot() -> tui_data.Snapshot:
    return tui_data.Snapshot(
        panels={
            pid: tui_data.Surface(tui_data.CLI_UNAVAILABLE, "not loaded")
            for pid in PANEL_IDS
        },
        fetched_at="",
    )


# ---------------------------------------------------------------------------
# curses adapter
# ---------------------------------------------------------------------------


def map_curses_key(ch: Any) -> str:
    """Map a ``get_wch`` result to the canonical key names TuiApp uses."""
    if isinstance(ch, str):
        special = {
            "\t": "Tab",
            "\x1b": "Esc",
            "\n": "Enter",
            "\r": "Enter",
            "\x7f": "Backspace",
            "\b": "Backspace",
        }
        return special.get(ch, ch)
    mapping = {
        curses.KEY_UP: "Up",
        curses.KEY_DOWN: "Down",
        curses.KEY_NPAGE: "PgDn",
        curses.KEY_PPAGE: "PgUp",
        curses.KEY_ENTER: "Enter",
        curses.KEY_BTAB: "BTab",
        curses.KEY_BACKSPACE: "Backspace",
        curses.KEY_RESIZE: "Resize",
    }
    return mapping.get(ch, "")


def run_curses(app: TuiApp) -> int:
    """Run the blocking curses loop for an already-created TuiApp."""

    def loop(stdscr: Any) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        while True:
            rows, cols = stdscr.getmaxyx()
            app.set_size(cols, rows)
            frame = app.render_lines(cols, rows)
            stdscr.erase()
            for y, line in enumerate(frame[:rows]):
                try:
                    stdscr.addnstr(y, 0, line, cols)
                except curses.error:
                    pass
            stdscr.refresh()
            try:
                ch = stdscr.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:
                return 130
            key = map_curses_key(ch)
            if key == "Resize":
                continue
            rows, cols = stdscr.getmaxyx()
            app.set_size(cols, rows)
            if app.handle_key(key):
                break
        return 0

    return curses.wrapper(loop)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agentsctl-tui",
        description="Read-only terminal agents TUI (no agentsctl verb, no writes to the control plane).",
    )
    parser.add_argument("--home", help="org home directory (default: AGENTS_HOME or repo root)")
    parser.add_argument("--web-base", help="read-only web base (default: http://127.0.0.1:8787)")
    parser.add_argument("--layout", help="layout file (default: $AGENTS_TUI_LAYOUT / XDG / ~/.config)")
    args = parser.parse_args(argv)
    collector = tui_data.Collector(home=args.home, web_base=args.web_base)
    snapshot = collector.snapshot()
    layout = load_layout(args.layout)
    app = TuiApp(
        snapshot,
        layout=layout,
        layout_path=args.layout,
        refresh=collector.snapshot,
    )
    return run_curses(app)


if __name__ == "__main__":
    raise SystemExit(main())
