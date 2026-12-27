"""Band resolution tests for dock drag and drop (2026-11-27 human report).

The report on top of #890: dropping into the 2nd slot was "almost
impossible" and 2->3 "doesn't seem to catch" - the pointer had to cross a
single midpoint of the target cell while the excluded source cell widened the
no-op band next to it.

The resolver now gives every cell one contiguous band along the dock axis:
the pointer takes the slot of the cell it is over, a small margin holds the
cell it is leaving (hysteresis), and the dragged section keeps its own cell
so its position never changes a neighbour's band.

These tests run the panel's real ``dockDropAnchor`` / ``insertInOrder`` /
``setDockSections`` in node against frozen box rects.

Run with:  python3 -m unittest system.tests.test_dock_drop_bands -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
NODE = shutil.which("node")

STEP = 4          # pointer sweep step, px
WIDTH = 300       # one dock column
LEAD = 24         # left edge of the first column
GAP = 12          # the dock's own gap between cells


def _slice(html: str, start: str, end: str) -> str:
    begin = html.index(start)
    finish = html.index(end, begin)
    return html[begin:finish]


def _axis(html: str) -> str:
    return _slice(html, "function dockDropAxis(", "// Visible sections and")


def _geometry(html: str) -> str:
    return _slice(html, "const DOCK_ROW_SLOP = 24;",
                  "// Columns at desktop, stacked under 900px")


def _order(html: str) -> str:
    return _slice(html, "function insertInOrder(", "function movePanelTo(")


def _state(html: str) -> str:
    return _slice(html, "const PANELS =", "// --8<-- end dock-state")


def _sections(html: str) -> str:
    return _slice(html, "function setDockSections(", "function insertInOrder(")


GEOMETRY = """\
// One row of columns: cell i spans [LEAD + i * (WIDTH + GAP), +WIDTH].
function boxes() {
  return ORDER.map((id, i) => ({
    id,
    rect: { left: LEAD + i * (WIDTH + GAP), top: 120, width: WIDTH, height: 620 },
    axis: "x",
    horizontal: true,
    mid: LEAD + i * (WIDTH + GAP) + WIDTH / 2,
  }));
}
function slotAt(source, pointer) {
  const anchor = dockDropAnchor(pointer, boxes(), source);
  if (!anchor) return { slot: -1, anchor: null };
  const seq = insertInOrder(ORDER, source, anchor.targetId, anchor.after);
  return { slot: seq ? seq.indexOf(source) + 1 : -1, anchor, seq };
}
function cellOffset(index, offset) {
  return { x: LEAD + index * (WIDTH + GAP) + WIDTH * offset, y: 400 };
}
function reset() { dockDropCellId = null; }
"""

SWEEP = """\
const rows = [];
const first = LEAD;
const last = LEAD + (ORDER.length - 1) * (WIDTH + GAP) + WIDTH;
for (let pos = first; pos <= last; pos += STEP) {
  const at = slotAt(SOURCE, { x: pos, y: 400 });
  rows.push({ pos, slot: at.slot, anchor: at.anchor });
}
console.log(JSON.stringify({ rows }));
"""

OFFSETS = """\
const out = {};
OFFSETS_LIST.forEach((entry) => {
  reset();
  out[entry.label] = slotAt(entry.source, cellOffset(entry.cell, entry.offset)).slot;
});
console.log(JSON.stringify(out));
"""


def _prelude(html: str) -> str:
    return (_axis(html) + "\n" + _geometry(html) + "\n" + _order(html) + "\n"
            + 'const ORDER = ["c1", "c2", "c3", "c4", "c5", "c6"];\n'
            + "const STEP = %d, WIDTH = %d, LEAD = %d, GAP = %d;\n"
            % (STEP, WIDTH, LEAD, GAP)
            + (GEOMETRY % {}) + "\n")


def _run(html: str, body: str) -> dict:
    assert NODE, "node is required for the dock band tests"
    out = subprocess.run([NODE, "-e", _prelude(html) + body],
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def _bands(rows: list[dict]) -> list[dict]:
    runs: list[dict] = []
    for row in rows:
        if runs and runs[-1]["slot"] == row["slot"]:
            runs[-1]["last"] = row["pos"]
            runs[-1]["steps"] += 1
        else:
            runs.append({"slot": row["slot"], "first": row["pos"],
                         "last": row["pos"], "steps": 1})
    return runs


class DockBandResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")

    def _sweep(self, source: str) -> list[dict]:
        return _run(self.html, "const SOURCE = %r;\n" % source + SWEEP)["rows"]

    def _assert_bands(self, source: str) -> list[dict]:
        rows = self._sweep(source)
        self.assertEqual([r["slot"] for r in rows if r["slot"] < 0], [],
                         "unresolved step: %s" % source)
        runs = _bands(rows)
        slots = [run["slot"] for run in runs]
        self.assertEqual(sorted(slots), list(range(1, 7)), (source, runs))
        self.assertEqual(len(slots), len(set(slots)), (source, runs))
        self.assertEqual(slots, sorted(slots), (source, runs))
        for run in runs:
            self.assertGreaterEqual(run["steps"], 2, (source, run))
        return runs

    def test_sweep_covers_every_slot_for_each_source(self):
        for source in ("c1", "c2", "c3", "c4", "c5", "c6"):
            with self.subTest(source=source):
                self._assert_bands(source)

    def test_slot_band_starts_at_the_cell_leading_edge(self):
        # No dead strip inside a target cell: entering the 2nd/3rd column
        # takes that slot, whatever the source position.
        for source in ("c1", "c6"):
            runs = {run["slot"]: run for run in self._assert_bands(source)}
            self.assertLessEqual(abs(runs[2]["first"] - (LEAD + WIDTH + GAP)),
                                 12, (source, runs[2]))
            self.assertLessEqual(abs(runs[3]["first"] - (LEAD + 2 * (WIDTH + GAP))),
                                 12, (source, runs[3]))

    def test_slot_two_and_two_to_three_resolve_on_entry(self):
        # Explicit human cases: 1->2 and 2->3, probed inside the target cell.
        probes = {("c1", 1): 2, ("c2", 2): 3, ("c3", 1): 2, ("c4", 2): 3}
        for (source, cell), expected in probes.items():
            for offset in (0.1, 0.25, 0.5, 0.75, 0.95):
                with self.subTest(source=source, cell=cell, offset=offset):
                    report = _run(
                        self.html,
                        "const OFFSETS_LIST = [{label: 'p', source: %r,"
                        " cell: %d, offset: %f}];\n" % (source, cell, offset)
                        + OFFSETS)
                    self.assertEqual(report["p"], expected)

    def test_same_offset_resolves_the_same_slot_from_either_side(self):
        # Symmetry: a source left of the cell and one right of it agree at
        # the same offset from the cell's leading edge.
        for cell, want in ((1, 2), (2, 3), (3, 4), (4, 5)):
            left = "c1" if cell > 0 else "c2"
            right = "c6" if cell < 5 else "c5"
            for offset in (0.25, 0.5, 0.75):
                with self.subTest(cell=cell, offset=offset):
                    report = _run(
                        self.html,
                        "const OFFSETS_LIST = ["
                        "{label: 'l', source: %r, cell: %d, offset: %f},"
                        "{label: 'r', source: %r, cell: %d, offset: %f}];\n"
                        % (left, cell, offset, right, cell, offset)
                        + OFFSETS)
                    self.assertEqual(report["l"], want)
                    self.assertEqual(report["r"], want)

    def test_source_cell_is_a_cancel_band_not_a_dead_zone(self):
        # The old dead zone was the source's slot widening by a whole
        # neighbour. It is now one cell: past the margin after the source's
        # trailing edge the sweep never resolves back to the source slot.
        rows = self._sweep("c2")
        end = LEAD + (WIDTH + GAP) + WIDTH + 12
        after = [row for row in rows if row["pos"] > end]
        self.assertTrue(after)
        self.assertEqual([row["slot"] for row in after if row["slot"] == 2], [])

    def test_release_commits_and_survives_a_reload(self):
        # 2->3 and 1->2 commit through setDockSections, then a fresh loadDock
        # reads the same order back out of agents.dock.v1.
        js = (
            "const __store = {};\n"
            "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
            " setItem: (k, v) => { __store[k] = String(v); },"
            " removeItem: (k) => { delete __store[k]; } };\n"
            "function applyDock() {}\n"
            "const dockSections = () => dock.order;\n"
            + _state(self.html) + "\n"
            + _axis(self.html) + "\n" + _geometry(self.html) + "\n"
            + _order(self.html) + "\n" + _sections(self.html) + "\n"
            + "const ORDER = PANELS.slice(0, 6);\n"
            + "const STEP = %d, WIDTH = %d, LEAD = %d, GAP = %d;\n"
            % (STEP, WIDTH, LEAD, GAP)
            + (GEOMETRY % {}) + "\n"
            "function release(source, cell, offset) {\n"
            "  reset();\n"
            "  const anchor = dockDropAnchor(cellOffset(cell, offset), boxes(), source);\n"
            "  const seq = insertInOrder(ORDER, source, anchor.targetId, anchor.after);\n"
            "  setDockSections(seq);\n"
            "  return seq;\n"
            "}\n"
            "dock.order = ORDER.slice();\n"
            "const twoToThree = release(ORDER[1], 2, 0.25);\n"
            "const savedTwoToThree = JSON.parse(localStorage.getItem('agents.dock.v1'));\n"
            "dock.order = ORDER.slice();\n"
            "const oneToTwo = release(ORDER[0], 1, 0.25);\n"
            "const savedOneToTwo = JSON.parse(localStorage.getItem('agents.dock.v1'));\n"
            "dock.order = [];\n"
            "loadDock();\n"
            "console.log(JSON.stringify({\n"
            "  order: ORDER, twoToThree, oneToTwo,\n"
            "  savedTwoToThree: savedTwoToThree.order.slice(0, 6),\n"
            "  savedOneToTwo: savedOneToTwo.order.slice(0, 6),\n"
            "  reloaded: dock.order.slice(0, 6),\n"
            "}));\n"
        )
        out = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True,
                             timeout=30)
        if out.returncode != 0:
            raise AssertionError(out.stderr)
        report = json.loads(out.stdout)
        a, b, c, d, e, f = report["order"]
        want_two_to_three = [a, c, b, d, e, f]
        want_one_to_two = [b, a, c, d, e, f]
        self.assertEqual(report["twoToThree"], want_two_to_three)
        self.assertEqual(report["oneToTwo"], want_one_to_two)
        self.assertEqual(report["savedTwoToThree"], want_two_to_three)
        self.assertEqual(report["savedOneToTwo"], want_one_to_two)
        self.assertEqual(report["reloaded"], want_one_to_two)


if __name__ == "__main__":
    unittest.main()
