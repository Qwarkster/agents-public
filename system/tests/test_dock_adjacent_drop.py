"""Regression tests for the 2026-11-27 dock 2->3 drag snap-back.

The human report: dragging a dock section from the 2nd column into the 3rd
painted an insertion mark, but releasing put it back in column 2 while 2->4
committed. The frozen-geometry anchor (PR #817) excludes the dragged section,
so hovering the *left* half of the next column resolved to "after the section
before it" - the dragged section's own slot - and the insert was a no-op.

These tests run the panel's real ``dockDropAnchor`` / ``insertInOrder`` /
``insertAcrossOrder`` in node against frozen box rects and assert an adjacent
cell drop always mutates the combined section order. They fail on the
pre-fix index.html, where a 2->3 anchor resolves to the source slot.

Run with:  python3 -m unittest system.tests.test_dock_adjacent_drop -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
NODE = shutil.which("node")

ORDER = ["c1", "c2", "c3", "c4"]


def _slice(html: str, start: str, end: str) -> str:
    begin = html.index(start)
    finish = html.index(end, begin)
    return html[begin:finish]


def _dock_geometry(html: str) -> str:
    return _slice(html, "const DOCK_ROW_SLOP = 24;",
                  "// Columns at desktop, stacked under 900px")


def _dock_order(html: str) -> str:
    # insertInOrder plus the cross-boundary variant added with the fix; a
    # pre-fix checkout simply has no insertAcrossOrder, which the node run
    # reports as a missing function for the gap test.
    block = _slice(html, "function insertInOrder(", "function movePanelTo(")
    if "function insertAcrossOrder(" not in block:
        block += (
            "function insertAcrossOrder() {"
            " throw new Error('insertAcrossOrder missing'); }"
        )
    return block


def _axis(html: str) -> str:
    return _slice(html, "function dockDropAxis(", "// Visible sections and")


WIDE_BOXES = """\
function boxes(deep) {
  return ["c1", "c2", "c3", "c4"].map((id, i) => ({
    id,
    rect: deep
      ? { left: 24, top: 120 + i * 300, width: 900, height: 288 }
      : { left: 24 + i * 360, top: 120, width: 336, height: 640 },
    axis: deep ? "y" : "x",
  }));
}
"""


def _run(html: str, body: str) -> dict:
    assert NODE, "node is required for the dock geometry tests"
    js = (
        "const ORDER = " + json.dumps(ORDER) + ";\n"
        + _axis(html) + "\n" + _dock_order(html) + "\n" + _dock_geometry(html)
        + "\n" + WIDE_BOXES + "\n" + body
    )
    out = subprocess.run([NODE, "-e", js], capture_output=True, text=True,
                         timeout=30)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


ANCHOR_PROBE = """\
const rows = [];
const deep = DEEP;
for (const [dragged, target] of ADJACENT) {
  const freeze = boxes(deep);
  const box = freeze.find((b) => b.id === target);
  const r = box.rect;
  for (const part of [0.25, 0.75]) {
    const pointer = deep
      ? { x: r.left + r.width / 2, y: r.top + r.height * part }
      : { x: r.left + r.width * part, y: r.top + r.height / 2 };
    const anchor = dockDropAnchor(pointer, freeze, dragged);
    const seq = anchor
      ? insertInOrder(ORDER, dragged, anchor.targetId, anchor.after)
      : null;
    rows.push({
      dragged, target, part,
      anchor,
      seq,
      changed: !!seq && seq.some((id, i) => id !== ORDER[i]),
      landed: seq ? seq.indexOf(dragged) : -1,
      expected: ORDER.indexOf(target),
    });
  }
}
console.log(JSON.stringify(rows));
"""

FINAL_PROBE = """\
const freeze = boxes(DEEP);
const seq = (() => {
  const last = freeze[freeze.length - 1].rect;
  const pointer = DEEP
    ? { x: last.left + last.width / 2, y: last.top + last.height + 80 }
    : { x: last.left + last.width + 120, y: last.top + last.height / 2 };
  const anchor = dockDropAnchor(pointer, freeze, "c1");
  return insertInOrder(ORDER, "c1", anchor.targetId, anchor.after);
})();
console.log(JSON.stringify({ seq }));
"""

GAP_PROBE = """\
const rows = [];
for (let i = 0; i < ORDER.length - 1; i += 1) {
  // Gap between ORDER[i] (dragged) and ORDER[i + 1]: "before the next cell".
  const seq = insertAcrossOrder(ORDER, ORDER[i], ORDER[i + 1], false);
  rows.push({ dragged: ORDER[i], next: ORDER[i + 1], seq,
              changed: !!seq && seq.indexOf(ORDER[i]) !== i });
}
console.log(JSON.stringify(rows));
"""


class DockAdjacentDropTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")

    def _anchors(self, deep: bool) -> list[dict]:
        adjacent = []
        for index in range(len(ORDER) - 1):
            adjacent.append([ORDER[index], ORDER[index + 1]])
            adjacent.append([ORDER[index + 1], ORDER[index]])
        body = ("const DEEP = %s;\nconst ADJACENT = %s;\n"
                % ("true" if deep else "false", json.dumps(adjacent)))
        return _run(self.html, body + ANCHOR_PROBE)

    def test_adjacent_column_drop_commits_in_both_directions(self):
        # Wide dock: four cells on one row, so the frozen axis is x.
        for row in self._anchors(deep=False):
            with self.subTest(dragged=row["dragged"], target=row["target"],
                              part=row["part"]):
                self.assertIsNotNone(row["anchor"])
                self.assertTrue(row["changed"],
                                "drop is the source slot again: %r" % (row,))
                self.assertEqual(row["landed"], row["expected"])

    def test_adjacent_stacked_drop_commits_in_both_directions(self):
        # Narrow dock (<=900px): one stacked column, so the axis is y.
        for row in self._anchors(deep=True):
            with self.subTest(dragged=row["dragged"], target=row["target"],
                              part=row["part"]):
                self.assertTrue(row["changed"],
                                "drop is the source slot again: %r" % (row,))
                self.assertEqual(row["landed"], row["expected"])

    def test_drop_past_the_last_section_commits(self):
        for deep in (False, True):
            report = _run(self.html, "const DEEP = %s;\n" % str(deep).lower()
                          + FINAL_PROBE)
            with self.subTest(stacked=deep):
                self.assertEqual(report["seq"], ["c2", "c3", "c4", "c1"])

    def test_gap_on_the_own_boundary_crosses_it(self):
        report = _run(self.html, GAP_PROBE)
        expected = {
            "c1": ["c2", "c1", "c3", "c4"],
            "c2": ["c1", "c3", "c2", "c4"],
            "c3": ["c1", "c2", "c4", "c3"],
        }
        for row in report:
            with self.subTest(dragged=row["dragged"]):
                self.assertTrue(row["changed"])
                self.assertEqual(row["seq"], expected[row["dragged"]])


if __name__ == "__main__":
    unittest.main()
