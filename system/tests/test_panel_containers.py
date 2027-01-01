"""Rendering/unit tests for the layout-container ("Box") dock panel.

The box is a dock section that stacks panels in a column. These tests cover
the pure membership/width logic (run through node, the same way the other
static-index tests run their extracted blocks), the generated control markup,
and the geometry rules that keep a stacked pair inside a container's band.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
NODE = shutil.which("node")

PRELUDE = """
const WORKSPACES = ["w1", "w2", "w3", "w4"];
const PANELS = ["follow", "agents", "inbox", "outbox"];
const COMPOSE = "compose";
const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);
const COMPOSE_MAX = 50;
const COMPOSE_WIDTHS = ["flex", 30, 40, 50];
const DEFAULT_PLACEMENT = { follow: "w1", agents: "w4", inbox: "w1",
                            outbox: "w1", compose: "w1" };
const dock = {
  workspace: "w1", order: PANELS.slice(), placement: {}, rev: 2,
  boxes: [], boxPlacement: {}, boxParent: {}, boxWidth: {},
  hidden: {}, hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },
};
function workspaceById(id) {
  return WORKSPACES.indexOf(id) >= 0 ? id : WORKSPACES[0];
}
function panelWorkspace(id) {
  return dock.placement[id] || DEFAULT_PLACEMENT[id] || WORKSPACES[0];
}
function composeWidthValue(value) {
  if (value === "flex" || value === null || value === undefined || value === "") {
    return "flex";
  }
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "flex";
  return Math.min(COMPOSE_MAX, Math.max(1, Math.round(n)));
}
function saveDock() {}
function applyDock() {}
function loadWorkspacePanels() {}
function out(value) { console.log(JSON.stringify(value)); }
"""


def block(start: str, end: str) -> str:
    text = INDEX.read_text()
    a = text.index(start)
    b = text.index(end, a)
    return text[a:b]


def _run_node(code: str) -> object:
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
        fh.write(code)
        path = fh.name
    try:
        proc = subprocess.run([NODE, path], capture_output=True, text=True, timeout=60)
    finally:
        Path(path).unlink(missing_ok=True)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr or proc.stdout)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_js(body: str, extra: str = "") -> object:
    code = PRELUDE + "\n" + block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes") \
        + "\n" + extra + "\n" + body
    return _run_node(code)


def run_render_js(body: str, setup: str = "") -> object:
    """Run applyBoxTitles() against a stub DOM, so aria/text fallback is real.

    The pure block carries the stored-title logic; applyBoxTitles lives outside
    it because it touches the document, so it is extracted on its own and run
    over a minimal node stub (setAttribute/querySelector/classList/dataset).
    """
    code = PRELUDE + "\n" \
        + block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes") + "\n" \
        + block("function applyBoxTitles", "function startBoxTitleEdit") + "\n" \
        + setup + "\n" + body
    return _run_node(code)


def _scan(css: str, media: str = "") -> list[tuple[str, str, str]]:
    """(media prelude, selector, declarations) for every rule, nested @media too."""
    rules: list[tuple[str, str, str]] = []
    buf = ""
    i = 0
    while i < len(css):
        ch = css[i]
        if ch == "{":
            prelude = " ".join(buf.split())
            depth, j = 1, i + 1
            while j < len(css) and depth:
                depth += (css[j] == "{") - (css[j] == "}")
                j += 1
            block = css[i + 1:j - 1]
            if prelude.startswith("@"):
                rules.extend(_scan(block, prelude))
            else:
                rules.append((media, prelude, " ".join(block.split())))
            buf, i = "", j
        elif ch == "}":
            buf, i = "", i + 1
        else:
            buf += ch
            i += 1
    return rules


def css_rules(html: str) -> list[tuple[str, str, str]]:
    style = html[html.index("<style>"):html.index("</style>")]
    return _scan(re.sub(r"/\*.*?\*/", " ", style, flags=re.S))


def find_rule(rules, selector: str, media: str | None = "") -> str | None:
    """Declarations of the rule whose selector list contains `selector`."""
    for rule_media, group, body in rules:
        if media is not None and (media == "") != (rule_media == ""):
            continue
        if media and media not in rule_media:
            continue
        if selector in [s.strip() for s in group.split(",")]:
            return body
    return None


def specificity(selector: str) -> tuple[int, int, int]:
    ids = len(re.findall(r"#[\w-]+", selector))
    classes = (len(re.findall(r"\.[\w-]+", selector))
               + len(re.findall(r"\[[^\]]+\]", selector))
               + len(re.findall(r":[\w-]+", selector)))
    elements = len(re.findall(r"(?:^|[\s>,+~])[a-zA-Z][\w-]*", selector))
    return ids, classes, elements


def stacked_panel_chain(html: str) -> tuple[str, str]:
    """The selector a stacked panel really has, read out of the DOM builders.

    syncBoxes() decides the container's parent and buildBoxEl() decides the
    class of the body the member panels are appended to, so the scroll rules
    are checked against those two facts instead of a hand-written guess (the
    `main > .panel.box` dead selector of PR #792 would fail here).
    """
    sync = block("function syncBoxes", "function wireBoxDrop")
    host = re.search(r'\$\("(#[\w-]+)"\)', sync).group(1)
    build = block("function buildBoxEl", "function syncBoxes")
    body_class = re.search(r'body\.className = "([\w-]+)"', build).group(1)
    return host, f".panel.box > .{body_class} > .panel"


class _BoxPanelChildren(HTMLParser):
    """Direct children of every dock panel, to prove the scroll root reaches it."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, dict[str, str]]] = []
        self.children: dict[str, list[list[str]]] = {}

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if self.stack:
            parent = self.stack[-1][1]
            if "panel" in (parent.get("class") or "").split():
                self.children.setdefault(parent.get("data-panel") or "", []).append(classes)
        if tag not in self.VOID:
            self.stack.append((tag, attr))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return


class ContainerStateTests(unittest.TestCase):
    def test_dynamic_project_dashboard_id_is_a_box_member(self) -> None:
        result = run_js("""
const a = addBox("w1");
const forced = normaliseBoxParents(
  { "project-dash:agents": "box4", "project-dash:bad slug": "box4" },
  [a, "box4"]);
dock.order.push("project-dash:agents");
const moved = movePanelIntoBox("project-dash:agents", a);
out({ parent: forced["project-dash:agents"] || null,
      bad: forced["project-dash:bad slug"] || null,
      moved, box: dock.boxParent["project-dash:agents"] || null,
      place: dock.placement["project-dash:agents"] || null,
      inBox: panelsInBox(a).indexOf("project-dash:agents") >= 0 });
""", extra="function isProjectDashId(id) {\n"
           "  return /^project-dash:[A-Za-z0-9][A-Za-z0-9._-]*$/.test(String(id || ''));\n"
           "}\n")
        self.assertEqual(result["parent"], "box4")
        self.assertIsNone(result["bad"])
        self.assertTrue(result["moved"])
        self.assertEqual(result["box"], "box1")
        self.assertEqual(result["place"], "w1")
        self.assertTrue(result["inBox"])

    def test_is_not_singleton_and_lands_on_any_workspace(self) -> None:
        result = run_js("""
dock.workspace = "w2";
const ids = [addBox("w1"), addBox("w2"), addBox("w4"), addBox("w2")];
out({ ids, unique: new Set(ids).size, w1: workspaceBoxes("w1").length,
      w2: workspaceBoxes("w2").length, w4: workspaceBoxes("w4").length });
""")
        self.assertEqual(result["unique"], 4)
        self.assertEqual(result["w1"], 1)
        self.assertEqual(result["w2"], 2)
        self.assertEqual(result["w4"], 1)

    def test_panels_stack_per_container_and_share_its_workspace(self) -> None:
        result = run_js("""
const a = addBox("w1");
const b = addBox("w2");
movePanelIntoBox("inbox", a);
movePanelIntoBox("outbox", a);
movePanelIntoBox("agents", b);
out({ a: panelsInBox(a), b: panelsInBox(b),
      inboxWs: panelWorkspace("inbox"), agentsWs: panelWorkspace("agents"),
      followBox: boxForPanel("follow") });
""")
        self.assertEqual(result["a"], ["inbox", "outbox"])
        self.assertEqual(result["b"], ["agents"])
        self.assertEqual(result["inboxWs"], "w1")
        self.assertEqual(result["agentsWs"], "w2")
        self.assertIsNone(result["followBox"])

    def test_closing_a_populated_container_unboxes_its_members(self) -> None:
        # A panel paints only inside a box, so closing a populated box must not
        # drop its members. removeBox() unboxes them instead: each keeps its
        # workspace and order slot (the Add Panel menu lists it) and can be
        # dragged into another container. The × is never refused.
        result = run_js("""
const a = addBox("w2");
movePanelIntoBox("inbox", a);
movePanelIntoBox("outbox", a);
const removed = removeBox(a);
out({ removed, boxes: dock.boxes, width: dock.boxWidth[a] === undefined,
      inboxParent: dock.boxParent.inbox === undefined,
      outboxParent: dock.boxParent.outbox === undefined,
      ws: panelWorkspace("inbox"), stillBoxed: !!boxForPanel("inbox"),
      ordered: dock.order.indexOf("inbox") >= 0 });
""")
        self.assertTrue(result["removed"])
        self.assertEqual(result["boxes"], [])
        self.assertTrue(result["width"])
        self.assertTrue(result["inboxParent"])
        self.assertTrue(result["outboxParent"])
        self.assertEqual(result["ws"], "w2")
        self.assertFalse(result["stillBoxed"])
        self.assertTrue(result["ordered"])

    def test_default_layout_boxes_every_section_once(self) -> None:
        # The rev-3 seed (and the fresh-browser layout): one container per
        # workspace holding that workspace's sections in dock order, Send work
        # included. No panel is left unboxed, and the pass is one-shot - a
        # payload that already has containers is never re-seeded.
        result = run_js("""
const first = applyDefaultBoxes();
const seeded = {
  boxes: dock.boxes.slice(),
  everyBoxed: PANELS.every((id) => !!boxForPanel(id)),
  homes: PANELS.every((id) =>
    boxWorkspace(boxForPanel(id)) === panelWorkspace(id)),
  perWorkspace: WORKSPACES.map((ws) => workspaceBoxes(ws).length),
  members: WORKSPACES.map((ws) =>
    workspaceBoxes(ws).map((b) => panelsInBox(b, dock.order))),
  composeBoxed: !!boxForPanel("compose"),
  composeHasSlot: panelWorkspace("compose") === "w1",
};
const second = applyDefaultBoxes();
out({ first, second, seeded, still: dock.boxes.length });
""")
        self.assertTrue(result["first"])
        self.assertFalse(result["second"])
        self.assertEqual(result["still"], 2)
        self.assertEqual(result["seeded"]["boxes"], ["box1", "box2"])
        self.assertTrue(result["seeded"]["everyBoxed"])
        self.assertTrue(result["seeded"]["homes"])
        # One container per populated workspace; an empty workspace gets none.
        self.assertEqual(result["seeded"]["perWorkspace"], [1, 0, 0, 1])
        # Send work is the one non-panel section: it keeps its dock slot.
        self.assertFalse(result["seeded"]["composeBoxed"])
        self.assertTrue(result["seeded"]["composeHasSlot"])
        self.assertEqual(result["seeded"]["members"][0][0],
                         ["follow", "inbox", "outbox"])
        self.assertEqual(result["seeded"]["members"][3][0], ["agents"])

    def test_show_paths_give_a_panel_a_container(self) -> None:
        # ensureBoxFor is the single repair: reuse the workspace's first
        # container, create one only when the workspace has none. assignPanel
        # and showPanelOn both use it, so a moved or restored panel is painted
        # on arrival even on a workspace that had no box.
        result = run_js("""
const a = addBox("w2");
out({ reused: ensureBoxFor("w2"), boxes: dock.boxes.slice(),
      created: ensureBoxFor("w4"), w4: workspaceBoxes("w4"),
      placement: dock.boxPlacement[workspaceBoxes("w4")[0]],
      width: dock.boxWidth[workspaceBoxes("w4")[0]] });
""")
        self.assertEqual(result["reused"], "box1")
        self.assertEqual(result["created"], "box2")
        self.assertEqual(result["w4"], ["box2"])
        self.assertEqual(result["placement"], "w4")
        self.assertEqual(result["width"], "flex")

    def test_container_width_uses_the_existing_panel_width_set(self) -> None:
        result = run_js("""
const a = addBox("w1");
const seen = [];
["flex", "30", "40", "50", "75", "bogus", 0].forEach((value) => {
  setBoxWidth(a, value);
  seen.push(dock.boxWidth[a]);
});
out({ seen, defaultWidth: boxWidth(addBox("w1")) });
""")
        self.assertEqual(result["seen"], ["flex", 30, 40, 50, 50, "flex", "flex"])
        self.assertEqual(result["defaultWidth"], "flex")

    def test_container_ids_are_validated_not_interpreted(self) -> None:
        result = run_js("""
out({
  ok: boxIsContainer("box12"),
  panel: boxIsContainer("inbox"),
  injected: boxIsContainer('box1"><img src=x onerror=alert(1)>'),
  blank: boxIsContainer(null),
  boxes: normaliseBoxes(["box2", "box2", "nope", 7, "box1"]),
  parents: normaliseBoxParents({ inbox: "box9", outbox: "box1" }, ["box1"]),
});
""")
        self.assertTrue(result["ok"])
        self.assertFalse(result["panel"])
        self.assertFalse(result["injected"])
        self.assertFalse(result["blank"])
        self.assertEqual(result["boxes"], ["box2", "box1"])
        self.assertEqual(result["parents"], {"outbox": "box1"})


class ContainerRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = INDEX.read_text()

    def test_add_control_and_container_builder_exist(self) -> None:
        self.assertIn('id="dock-add-box"', self.html)
        self.assertIn("class=\"box-add\"", self.html)
        self.assertIn('id="dock-add-dashboard-btn"', self.html)
        self.assertIn(">+ Dashboard</button>", self.html)
        for fragment in ("function buildBoxEl(", "function syncBoxes(",
                         "function applyBoxMembership(", "function wireBoxDrop("):
            self.assertIn(fragment, self.html)

    def test_container_exposes_the_panel_width_control(self) -> None:
        self.assertIn("seg.dataset.panelWidth = id;", self.html)
        self.assertIn('seg.className = "seg box-width";', self.html)
        self.assertIn("COMPOSE_WIDTHS.map", self.html)
        self.assertIn("setBoxWidth(id, btn.dataset.width)", self.html)

    def test_nested_panels_hide_their_width_controls(self) -> None:
        # A container owns the width control for what it stacks. Membership is
        # the selector, so the rule needs no per-panel class or JS: the switch
        # is hidden while the panel is in .box-body and reappears when it is
        # dragged back out. The box's own control sits in .panel-head, outside
        # .box-body, so it is never matched by this rule.
        self.assertIn(".panel.box > .box-body [data-panel-width] { display: none; }",
                      self.html)
        # Every width control in the page carries data-panel-width, so one
        # selector covers Following and any dock panel (Send work's leftover
        # width row is gone).
        for seg in ('id="follow-width" class="seg" data-panel-width="follow"',):
            self.assertIn(seg, self.html)
        self.assertNotIn('data-panel-width="compose"', self.html)
        self.assertNotIn("Panel width", self.html)
        # The generated container control is built into the head, not the body.
        build = block("function buildBoxEl", "function syncBoxes")
        self.assertIn("head.appendChild(seg);", build)
        self.assertIn("el.appendChild(body);", build)
        self.assertLess(build.index("head.appendChild(seg);"),
                        build.index("el.appendChild(body);"))
        # The rule outranks the .seg display rule and the stacked child rules
        # that set a width, so a pinned panel cannot keep a visible switch.
        self.assertIn("  .seg { display: inline-flex;", self.html)
        self.assertIn(".panel.box > .box-body > .panel {\n"
                      "    flex: 1 1 0; height: auto; width: auto;", self.html)

    def test_container_name_is_text_not_markup(self) -> None:
        # The head title must be textContent, and the only innerHTML writes a
        # fixed button list built from COMPOSE_WIDTHS literals.
        self.assertIn("const name = boxTitle(id);", self.html)
        self.assertIn("label.textContent = name;", self.html)
        self.assertIn("startBoxTitleEdit(el, id)", self.html)

    def test_stacked_children_flex_fill_and_clear_the_container_border(self) -> None:
        self.assertIn(
            ".panel.box > .box-body { flex: 1 1 auto; min-height: 0; display: flex;\n"
            "    flex-direction: column; gap: var(--dock-gap, 12px); padding: 0; }",
            self.html)
        self.assertIn(".panel.box > .box-body > .panel {\n"
                      "    flex: 1 1 0; height: auto; width: auto; min-height: 0; "
                      "margin: 0;", self.html)

    def test_container_band_rule_targets_the_element_sync_boxes_appends_to(self) -> None:
        # B1 regression (PR #792 review): syncBoxes() appends each container to
        # #left, so a `main > .panel.box` child combinator matched nothing: the
        # box stayed a block container, .box-body's flex:1 1 0 children had an
        # indefinite height, and a stacked pair collapsed to zero height.
        # Assert the rule's parent against the append target, not a CSS string.
        sync = block("function syncBoxes", "function wireBoxDrop")
        target = re.search(r'\$\("(#[\w-]+)"\)', sync).group(1)
        self.assertEqual(target, "#left")
        self.assertIn("left.appendChild(buildBoxEl(id));", sync)
        rule = re.search(
            r"(body\.mode-columns [^{}\n]+ > \.panel\.box) \{\n\s*height: var\(--dock-band",
            self.html)
        self.assertIsNotNone(rule, "container band rule not found")
        self.assertIn(target + " > .panel.box", rule.group(1))
        # No dead `main >` container rules anywhere, including the mobile twins.
        self.assertNotIn("main > .panel.box", self.html)
        self.assertIn("body.mode-columns #left > .panel.box > .box-body "
                      "{ min-height: 200px; }", self.html)
        self.assertIn("body.mode-columns #left > .panel.box > .box-body > .panel {\n"
                      "      flex: 1 1 auto; min-height: 160px;", self.html)
        # A boxed panel must never inherit the full band height again.
        self.assertNotIn(".box-body > .panel {\n    flex: 1 1 0; height: var(--dock-band",
                         self.html)

    def test_container_geometry_survives_specificity_collisions(self) -> None:
        # Review #792 blocking follow-up: the ID-scoped band rule outranks the
        # generic hide and stacked-page rules, so each needs a same-specificity
        # restatement or it silently loses.
        # 1) a box owned by another workspace must still disappear.
        self.assertIn(
            "body.mode-columns #left > .panel.box.hidden-panel "
            "{ display: none; }", self.html)
        # 2) the <=900px stack must size the box to its content, not the band.
        # The max-height twin needs releasing here too: this ID-scoped rule
        # outranks the generic `max-height: none` restatement, so keeping
        # 78dvh would paint a 4+ stack past the container (PR #792 follow-up).
        mobile = self.html.index("@media (max-width: 900px)")
        mobile_rule = (
            "body.mode-columns #left > .panel.box {\n"
            "      height: auto; max-height: none; overflow: visible; }")
        self.assertGreaterEqual(self.html.index(mobile_rule), mobile)
        # 3) the box head keeps its inset instead of the sticky-head padding.
        self.assertIn(
            "body.mode-columns #left > .panel.box > .panel-head {\n"
            "    padding: 10px 12px 6px; background: transparent; }", self.html)

    def test_send_work_stacks_like_any_section(self) -> None:
        # The composer is a dock section outside #left, but a Box is still one
        # placement: it stacks, keeps its single-workspace home, and a stored
        # boxParent survives a normalise pass while its container exists.
        result = run_js("""
const a = addBox("w1");
const moved = movePanelIntoBox("compose", a);
out({ moved,
      parent: dock.boxParent["compose"],
      ws: panelWorkspace("compose"),
      inBox: panelsInBox(a, ["follow", "compose", "agents"]),
      parents: normaliseBoxParents({ compose: a, inbox: a }, dock.boxes),
      released: normaliseBoxParents({ compose: "box9" }, dock.boxes),
      admitted: movePanelIntoBox("inbox", a) });
""")
        self.assertTrue(result["moved"])
        self.assertEqual(result["parent"], "box1")
        self.assertEqual(result["ws"], "w1")
        self.assertEqual(result["inBox"], ["compose"])
        self.assertEqual(result["parents"], {"compose": "box1", "inbox": "box1"})
        self.assertEqual(result["released"], {})
        self.assertTrue(result["admitted"])

    def test_membership_paints_from_the_combined_order(self) -> None:
        # Send work is spliced into dockOrder(), never stored in dock.order.
        # Filtering the stored list highlighted the box on drop but never
        # appended the composer, so it never landed.
        apply = block("function applyBoxMembership", "function wireBoxDrop")
        self.assertIn("panelsInBox(id, dockOrder())", apply)
        self.assertNotIn("panelsInBox(id, dock.order)", apply)
        html = INDEX.read_text(encoding="utf-8")
        self.assertIn("function restorePanelHomes(", html)
        self.assertIn('return id === COMPOSE ? document.querySelector("main") : $("#left");',
                      html)
        dock_paint = block("function applyDock", "function initDock")
        self.assertLess(dock_paint.index("restorePanelHomes();"),
                        dock_paint.index("syncBoxes();"))
        # An unstacked member is pulled home from any body it no longer owns.
        self.assertIn('document.querySelectorAll(".box-body > .panel")', html)

    def test_drop_reparents_the_composer_and_restores_it(self) -> None:
        # Behavioural check over a minimal DOM: a compose boxParent must put the
        # single composer node in .box-body, and clearing it must put the node
        # back in main (a body never owns a panel on its own).
        dom = """
function mkEl(cls, data) {
  const e = { children: [], parentNode: null, dataset: data || {},
    style: { setProperty() {} },
    classes: new Set((cls || "").split(" ").filter(Boolean)) };
  e.classList = {
    contains: (c) => e.classes.has(c),
    toggle: (c, on) => { if (on === undefined) on = !e.classes.has(c);
      if (on) e.classes.add(c); else e.classes.delete(c); return on; },
  };
  e.appendChild = (child) => {
    if (child.parentNode) child.parentNode.removeChild(child);
    e.children.push(child); child.parentNode = e; return child;
  };
  e.removeChild = (child) => { const i = e.children.indexOf(child);
    if (i >= 0) e.children.splice(i, 1); child.parentNode = null; return child; };
  e.querySelector = (sel) => e.children.find((c) =>
    ("." + Array.from(c.classes).join(".")) === sel) || null;
  return e;
}
const main = mkEl("");
const left = mkEl("mode-columns", {});
const box = mkEl("panel box", { panel: "box1" });
const body = mkEl("box-body", { boxBody: "box1" });
const compose = mkEl("panel composer", { dock: "compose" });
const inbox = mkEl("panel", { panel: "inbox" });
main.appendChild(compose);
left.appendChild(box); box.appendChild(body); left.appendChild(inbox);
const document = {
  querySelector(sel) {
    if (sel === "main") return main;
    if (sel === "#left") return left;
    let m = sel.match(/^#left \\.panel\\[data-panel="(.+)"\\]$/);
    if (m) return left.children.find((c) => c.dataset.panel === m[1] &&
      c.classes.has("panel")) || null;
    m = sel.match(/^\\[data-dock="(.+)"\\]$/);
    return m && compose.dataset.dock === m[1] ? compose : null;
  },
  querySelectorAll(sel) {
    return sel === ".box-body > .panel"
      ? body.children.filter((c) => c.classes.has("panel")) : [];
  },
};
function $(sel) { return document.querySelector(sel); }
function panelEl(id) {
  return document.querySelector('#left .panel[data-panel="' + id + '"]') ||
         document.querySelector('[data-dock="' + id + '"]');
}
function dockOrder() {
  const seq = dock.order.slice();
  seq.splice(Math.max(0, Math.min(seq.length, dock.composeAt || 0)), 0, COMPOSE);
  return seq;
}
"""
        result = run_js("""
dock.boxes = ["box1"];
dock.boxPlacement = { box1: "w1" };
dock.order = ["inbox", "follow", "agents", "outbox"];
dock.composeAt = 0;
dock.boxParent = { compose: "box1", inbox: "box1" };
applyBoxMembership();
const staged = { compose: compose.parentNode === body, inbox: inbox.parentNode === body,
  empty: box.classList.contains("empty"), order: body.children.map((c) => c.dataset.panel || c.dataset.dock) };
delete dock.boxParent.compose;
restorePanelHomes();
applyBoxMembership();
out({ staged, restored: compose.parentNode === main, still: inbox.parentNode === body,
      emptyAfter: box.classList.contains("empty") });
""", extra=dom + block("function panelHome", "function wireBoxDrop"))
        self.assertEqual(result["staged"], {
            "compose": True, "inbox": True, "empty": False,
            "order": ["compose", "inbox"]})
        self.assertTrue(result["restored"])
        self.assertTrue(result["still"])
        self.assertFalse(result["emptyAfter"])

    def test_pinned_composer_keeps_the_box_column_width(self) -> None:
        # Interact is a plain .panel box member now, so the standard child
        # rule overrides a pinned width exactly as it does for every other
        # panel; no composer-only override is needed or allowed.
        rules = css_rules(INDEX.read_text(encoding="utf-8"))
        child = find_rule(rules, ".panel.box > .box-body > .panel")
        self.assertIsNotNone(child)
        for decl in ("flex: 1 1 0", "width: auto", "height: auto",
                     "align-self: stretch"):
            self.assertIn(decl, child)
        self.assertIsNone(find_rule(rules, ".panel.box > .box-body > .composer"))
        self.assertIsNone(find_rule(
            rules, ".panel.box > .box-body > .composer.ws-fixed"))

    def test_assign_panel_rehomes_into_a_container_on_the_target(self) -> None:
        # N4: a panel pulled to another workspace must leave its old box (it
        # would be hidden with that box) and land in a container there, because
        # a panel paints only as a box member. A workspace without a box gets
        # one, so the move is never a hide.
        result = run_js("""
const a = addBox("w1");
movePanelIntoBox("inbox", a);
assignPanel("inbox", "w2");
const first = { ws: panelWorkspace("inbox"), box: boxForPanel("inbox"),
                boxes: dock.boxes.slice(), first: workspaceBoxes("w2")[0] };
assignPanel("inbox", "w3");
out({ first, second: { ws: panelWorkspace("inbox"),
                       box: boxForPanel("inbox"),
                       boxes: dock.boxes.slice() } });
""", extra=block("function assignPanel", "function applyFollowWidth"))
        self.assertEqual(result["first"]["ws"], "w2")
        self.assertEqual(result["first"]["box"], "box2")
        self.assertEqual(result["first"]["first"], "box2")
        self.assertEqual(result["second"]["ws"], "w3")
        self.assertEqual(result["second"]["box"], "box3")

    def test_boxes_get_a_dock_order_slot_after_the_panels(self) -> None:
        # N3: without --dock-order a new Box inherits order:0 and lands at the
        # head of the band. Containers are not in dock.order, so give them the
        # slots after the panels.
        apply_dock = block("function applyDock", "function initDock")
        self.assertIn("const sections = dockRenderSections();", apply_dock)
        self.assertIn("applySectionOrder(left, sections);", apply_dock)
        self.assertIn("sections.forEach((id, index) => {", apply_dock)
        self.assertIn('"--dock-order"', apply_dock)

    def test_bottom_send_bar_is_untouched(self) -> None:
        self.assertIn('id="compose-panel"', self.html)
        self.assertNotIn(".panel.box #compose-panel", self.html)
        self.assertNotIn(".box.panel.composer", self.html)


class BoxTitleTests(unittest.TestCase):
    """An empty container title is a stored choice, not a missing one.

    Blanking a title used to be discarded at three layers (setBoxTitle,
    normaliseBoxTitles, boxTitle), so a box always painted "Box N" and the
    blank state could never survive a reload. These cases pin the empty string
    as a present key, the spoken-name fallback, and the hit target that keeps
    a blank label clickable and focusable.
    """

    def setUp(self) -> None:
        self.html = INDEX.read_text()

    def test_explicit_empty_title_survives_normalise_and_round_trip(self) -> None:
        result = run_js("""
const boxes = ["box1", "box2", "box3", "box4"];
const raw = { box1: "", box2: "   ", box3: "Box 3", box4: null };
const first = normaliseBoxTitles(raw, boxes);
const round = normaliseBoxTitles(JSON.parse(JSON.stringify(first)), boxes);
out({ first, round, keys: Object.keys(round).sort(),
      absent: normaliseBoxTitles({}, boxes),
      unknownBox: normaliseBoxTitles({ box9: "" }, boxes) });
""")
        # A present empty/whitespace value is kept as ""; the generated
        # default and a null (unset) value are still dropped.
        self.assertEqual(result["first"], {"box1": "", "box2": ""})
        self.assertEqual(result["round"], {"box1": "", "box2": ""})
        self.assertEqual(result["keys"], ["box1", "box2"])
        self.assertEqual(result["absent"], {})
        self.assertEqual(result["unknownBox"], {})

    def test_box_title_reads_a_stored_blank_instead_of_the_fallback(self) -> None:
        result = run_js("""
dock.boxTitle = { box1: "", box2: "Runs" };
out({ blank: boxTitle("box1"), named: boxTitle("box2"),
      missing: boxTitle("box3"), spokenBlank: boxTitleSpoken("box1"),
      spokenMissing: boxTitleSpoken("box3"), spokenNamed: boxTitleSpoken("box2") });
""")
        self.assertEqual(result["blank"], "")
        self.assertEqual(result["named"], "Runs")
        self.assertEqual(result["missing"], "Box 3")
        # Every spoken/aria path keeps a name even when the visible one is blank.
        self.assertEqual(result["spokenBlank"], "Box 1")
        self.assertEqual(result["spokenMissing"], "Box 3")
        self.assertEqual(result["spokenNamed"], "Runs")

    def test_set_box_title_stores_a_blank_and_can_be_re_titled(self) -> None:
        result = run_js("""
dock.boxes = ["box1"];
dock.boxTitle = { box1: "Runs" };
setBoxTitle("box1", "");
const blank = { stored: dock.boxTitle.box1, present: "box1" in dock.boxTitle,
                title: boxTitle("box1") };
setBoxTitle("box1", "   ");
const spaced = { stored: dock.boxTitle.box1, title: boxTitle("box1") };
setBoxTitle("box1", "Nightly");
const renamed = { stored: dock.boxTitle.box1, title: boxTitle("box1") };
setBoxTitle("box1", "Box 1");
const reset = { present: "box1" in dock.boxTitle, title: boxTitle("box1") };
out({ blank, spaced, renamed, reset });
""")
        self.assertEqual(result["blank"],
                         {"stored": "", "present": True, "title": ""})
        self.assertEqual(result["spaced"], {"stored": "", "title": ""})
        self.assertEqual(result["renamed"],
                         {"stored": "Nightly", "title": "Nightly"})
        # Typing the generated default goes back to "no key", which paints it.
        self.assertEqual(result["reset"], {"present": False, "title": "Box 1"})

    def test_blank_title_renders_no_text_but_keeps_spoken_names(self) -> None:
        result = run_render_js("""
out({
  text: label.textContent,
  container: boxEl.attrs["aria-label"],
  labelAria: label.attrs["aria-label"],
  removeTitle: remove.title,
  removeAria: remove.attrs["aria-label"],
  removeDisabled: remove.disabled,
  datasetName: boxEl.dataset.name,
  bodyAria: bodyNode.attrs["aria-label"],
});
""", setup="""
function fakeNode() {
  const attrs = {};
  const kids = {};
  return {
    textContent: "", title: "", disabled: true, dataset: {}, attrs,
    classList: { set: [], contains(c) { return this.set.indexOf(c) >= 0; } },
    setAttribute(k, v) { attrs[k] = String(v); },
    child(sel, node) { kids[sel] = node; return node; },
    querySelector(sel) { return kids[sel] || null; },
  };
}
const label = fakeNode();
const remove = fakeNode();
const bodyNode = fakeNode();
const boxEl = fakeNode();
boxEl.child(".box-title", label);
boxEl.child(".ph-box-remove", remove);
boxEl.child(".box-body", bodyNode);
const panelEl = (id) => (id === "box1" ? boxEl : null);
dock.boxes = ["box1"];
dock.boxTitle = { box1: "" };
applyBoxTitles();
""")
        self.assertEqual(result["text"], "")
        self.assertEqual(result["container"], "Box 1 layout container")
        self.assertEqual(result["labelAria"],
                         "Box 1. Rename this container; press Enter to edit.")
        self.assertEqual(result["removeTitle"],
                         "Remove Box 1; its panels move to the Add Panel menu")
        self.assertEqual(result["removeAria"], result["removeTitle"])
        self.assertFalse(result["removeDisabled"])
        self.assertEqual(result["datasetName"], "Box 1")
        self.assertEqual(result["bodyAria"], "Box 1 contents")

    def test_named_title_still_paints_and_reads_its_name(self) -> None:
        result = run_render_js("""
out({ text: label.textContent, container: boxEl.attrs["aria-label"],
      removeTitle: remove.title });
""", setup="""
function fakeNode() {
  const attrs = {};
  const kids = {};
  return {
    textContent: "", title: "", disabled: true, dataset: {}, attrs,
    classList: { set: [], contains(c) { return this.set.indexOf(c) >= 0; } },
    setAttribute(k, v) { attrs[k] = String(v); },
    child(sel, node) { kids[sel] = node; return node; },
    querySelector(sel) { return kids[sel] || null; },
  };
}
const label = fakeNode();
const remove = fakeNode();
const boxEl = fakeNode();
boxEl.child(".box-title", label);
boxEl.child(".ph-box-remove", remove);
const panelEl = (id) => (id === "box1" ? boxEl : null);
dock.boxes = ["box1"];
dock.boxTitle = { box1: "Nightly" };
applyBoxTitles();
""")
        self.assertEqual(result["text"], "Nightly")
        self.assertEqual(result["container"], "Nightly layout container")
        self.assertEqual(result["removeTitle"],
                         "Remove Nightly; its panels move to the Add Panel menu")

    def test_blank_label_keeps_a_hit_target_and_stays_focusable(self) -> None:
        rules = css_rules(self.html)
        body = find_rule(rules, ".panel.box .box-title")
        self.assertIsNotNone(body)
        # An empty span collapses to 0x0 without a line box: the padding and
        # min-height keep it clickable and focus-reachable to re-title it.
        self.assertIn("min-height:", body)
        self.assertIn("padding: 1px 3px;", body)
        self.assertIn("cursor: text;", body)
        build = block("function buildBoxEl", "function syncBoxes")
        self.assertIn("label.tabIndex = 0;", build)
        self.assertIn('label.setAttribute("role", "button");', build)
        self.assertIn('label.addEventListener("click"', build)
        self.assertIn('label.addEventListener("keydown"', build)
        edit = block("function startBoxTitleEdit", "function clearDockGaps")
        # The edit starts blank for a blank box, hints the default, and commits
        # through setBoxTitle, so re-titling after a clear is the normal path.
        self.assertIn("input.value = boxTitle(id);", edit)
        self.assertIn("input.placeholder = boxTitleDefault(id);", edit)
        self.assertIn("if (commit) setBoxTitle(id, value);", edit)

    def test_builder_spoken_names_fall_back_to_the_default(self) -> None:
        build = block("function buildBoxEl", "function syncBoxes")
        self.assertIn("const spoken = boxTitleSpoken(id);", build)
        self.assertIn('el.setAttribute("aria-label", spoken + " layout container");',
                      build)
        self.assertIn('seg.setAttribute("aria-label", spoken + " width");', build)
        self.assertIn('body.setAttribute("aria-label", spoken + " contents");', build)
        for fragment in ('"Reorder " + spoken', 'remove.title = "Remove " + spoken',
                         'h2.setAttribute("aria-label", spoken +'):
            self.assertIn(fragment, build)


class StackedPanelScrollTests(unittest.TestCase):
    """A panel stacked in a Box must scroll its own content, not be clipped.

    The box has overflow: hidden on desktop, and a member panel only flex-fills
    its slice, so without a scroll chain of its own the content taller than the
    slice was simply cut off (same class of bug as the lost #269 scroll root).
    Every assertion below is derived from the DOM builders (syncBoxes/buildBoxEl)
    and from the panel markup, so a rule that stops matching the real parent
    fails even if it is still present in the file.
    """

    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")
        self.rules = css_rules(self.html)
        self.host, self.chain = stacked_panel_chain(self.html)

    def _base(self, selector: str) -> str:
        body = find_rule(self.rules, selector, media="")
        self.assertIsNotNone(body, f"no top-level rule for {selector!r}")
        return body

    def _mobile(self, selector: str) -> str:
        body = find_rule(self.rules, selector, media="max-width: 900px")
        self.assertIsNotNone(body, f"no <=900px rule for {selector!r}")
        return body

    def test_child_scroll_chain_matches_the_dom_the_builders_create(self) -> None:
        self.assertEqual(self.host, "#left")
        self.assertNotIn("main > .panel.box", self.html)
        child = self._base(self.chain)
        # Bounded by the stacked slot: cannot grow the box, cannot paint over
        # the next card, and is the flex column the head/body pair needs.
        for decl in ("flex: 1 1 0", "min-height: 0", "overflow: hidden",
                     "display: flex", "flex-direction: column"):
            self.assertIn(decl, child)
        head = self._base(self.chain + " > .panel-head")
        self.assertIn("flex: 0 0 auto", head)
        # The body is the scroll root, so the title row and filters stay put.
        body = self._base(self.chain + " > .panel-body")
        self.assertIn("flex: 1 1 auto", body)
        self.assertIn("min-height: 0", body)
        self.assertIn("overflow-y: auto", body)

    def test_every_dock_panel_exposes_the_scroll_root_the_rule_targets(self) -> None:
        # If a panel's content stops being a direct .panel-body child, the rule
        # above would target nothing and the panel would clip again.
        parser = _BoxPanelChildren()
        parser.feed(self.html)
        dock_panels = {pid: kids for pid, kids in parser.children.items() if pid}
        self.assertGreaterEqual(len(dock_panels), 8)
        self.assertIn("inbox", dock_panels)
        for pid, kids in dock_panels.items():
            with self.subTest(panel=pid):
                self.assertEqual(len(kids), 2, f"{pid} has extra direct children")
                self.assertIn("panel-head", kids[0])
                self.assertIn("panel-body", kids[1])

    def test_hidden_stacked_panel_still_hides_above_the_child_rule(self) -> None:
        # The child rule sets display: flex, which outranks the generic
        # .panel.hidden-panel hide; a panel stacked in another workspace's box
        # would otherwise stay painted inside a visible box.
        twin = self._base(self.chain + ".hidden-panel")
        self.assertIn("display: none", twin)
        self.assertGreater(specificity(self.chain + ".hidden-panel"),
                           specificity(self.chain))

    def test_stacked_page_releases_the_scroll_chain_to_the_page(self) -> None:
        # <=900px: the box is content-sized and the page scrolls, so a
        # fixed-height scroll inner would clip instead. The ID in the mobile
        # twins is what outranks the ID-less child rules.
        mobile_child_sel = f"body.mode-columns {self.host} > {self.chain}"
        mobile_body_sel = mobile_child_sel + " > .panel-body"
        child = self._mobile(mobile_child_sel)
        self.assertIn("overflow: visible", child)
        # A 0 flex basis resolves against the indefinite column to the 160px
        # min-height, so tall content painted over the next card.
        self.assertIn("flex: 1 1 auto", child)
        self.assertIn("overflow-y: visible", self._mobile(mobile_body_sel))
        self.assertGreater(specificity(mobile_child_sel), specificity(self.chain))
        self.assertGreater(specificity(mobile_body_sel),
                           specificity(self.chain + " > .panel-body"))

    def test_box_body_never_becomes_a_second_scroll_container(self) -> None:
        # Scrolling has to happen in the member panels; the box stays a clipped
        # band on desktop so the dock row keeps its height.
        for selector, decl in (
            (f"body.mode-columns {self.host} > .panel.box", "overflow: hidden"),
            (".panel.box > .box-body", "min-height: 0"),
        ):
            rule = find_rule(self.rules, selector, media="")
            self.assertIsNotNone(rule, f"no top-level rule for {selector!r}")
            self.assertIn(decl, rule)
            self.assertNotIn("overflow-y: auto", rule)
            self.assertNotIn("overflow: auto", rule)

    def test_each_box_member_owns_its_scrollport(self) -> None:
        # The box body clips instead of scrolling, so every member has to
        # carry its own scrollport: the same .panel-body chain now covers
        # Interact too (it used to be the scrollport itself, #805).
        for selector in (".panel.box > .box-body > .panel > .panel-body",
                         ".composer > .panel-body"):
            rule = find_rule(self.rules, selector, media="")
            self.assertIsNotNone(rule, f"no top-level rule for {selector!r}")
            self.assertIn("overflow-y: auto", rule)
        self.assertIsNone(find_rule(
            self.rules, ".panel.box > .box-body > .composer", media=""))
        composer = self.html[self.html.index('id="compose-panel"'):]
        composer = composer[:composer.index("</section>")]
        self.assertIn('class="panel-body compose-body"', composer)


class BoxBorderStateTests(unittest.TestCase):
    """A box paints no border in either state (border-removal experiment).

    The border used to be the empty drop affordance (dashed) and the resting
    chrome (solid). The experiment drops it everywhere: the base container rule
    must zero both the width `.panel` gives it and the style, no state rule or
    layout twin may paint one back, and the empty box stays discoverable
    through its "Drop a panel here" copy.
    """

    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")
        self.rules = css_rules(self.html)
        self.host, _ = stacked_panel_chain(self.html)
        self.box_sel = f"body.mode-columns {self.host} > .panel.box"

    def _base(self, selector: str) -> str:
        body = find_rule(self.rules, selector, media="")
        self.assertIsNotNone(body, f"no top-level rule for {selector!r}")
        return body

    def test_box_container_paints_no_border(self) -> None:
        body = self._base(self.box_sel)
        # A colored border-color must have nothing to paint over.
        self.assertIn("border-width: 0", body)
        self.assertIn("border-style: none", body)
        # `.panel`'s `border: 1px solid` must not survive on the container.
        self.assertNotIn("border-style: solid", body)

    def test_no_state_rule_paints_a_border(self) -> None:
        # The old dashed/solid state rules are gone: `.empty` only drives the
        # drop hint now, so neither state may restate a border.
        for suffix in (".empty", ":not(.empty)"):
            selector = self.box_sel + suffix
            self.assertIsNone(
                find_rule(self.rules, selector, media=""),
                f"a box state rule paints a border again: {selector}")

    def test_no_twin_paints_a_box_border(self) -> None:
        # Layout twins, drag framing and the mobile dissolve all touch a box;
        # each has to leave the zeroed border alone.
        for media, group, decls in self.rules:
            if ".panel.box" not in group:
                continue
            where = media or "top level"
            self.assertNotIn(
                "border-style: dashed", decls,
                f"painted box border in {where}: {group}")
            self.assertNotIn(
                "border-style: solid", decls,
                f"painted box border in {where}: {group}")
            self.assertNotIn(
                "border-width: 1px", decls,
                f"box border width re-added in {where}: {group}")

    def test_empty_box_stays_discoverable_without_a_border(self) -> None:
        # The in-body copy is the whole empty-state affordance now; it has to
        # stay on the `.empty` state both layouts share.
        rule = find_rule(self.rules, ".panel.box.empty > .box-body::after",
                         media="")
        self.assertIsNotNone(rule, "the empty-box drop hint is missing")
        self.assertIn('content: "Drop a panel here"', rule)

    def test_empty_class_is_read_from_the_dom_child_count(self) -> None:
        # Both empty and populated states are driven by one class toggle over
        # the real children, so no separate markup or JS path can disagree.
        apply = block("function applyBoxMembership", "function wireBoxDrop")
        self.assertIn('box.classList.toggle("empty", kids.length === 0)', apply)
        self.assertIn("body.children", apply)
        self.assertIn('"hidden-panel"', apply)
        self.assertIn("body.dataset.boxBody = id;", self.html)


class MobileDockChromeTests(unittest.TestCase):
    """The swipe strip is the only panel switcher on the mobile shell.

    The desktop dock chrome (workspace tabs, the pull-in strip, "+ Box") is
    hidden in place inside the mobile gate: the markup, the listeners and the
    desktop rules all stay, so no JS path or desktop pixel moves. These tests
    derive the gate from the rule that turns #mobile-tabs on instead of
    repeating its media list, so the check follows the file if it is edited.
    """

    HIDDEN = ("#dock-workspaces", "#dock-add-panel", "#dock-pull",
              "#dock-add-box", "#dock-add-dashboard")

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX.read_text()
        cls.rules = css_rules(cls.html)
        cls.gate = next(
            media for media, group, _ in cls.rules
            if media and "#mobile-tabs:not([hidden])"
            in [s.strip() for s in group.split(",")])

    def _gate_rule(self, selector: str) -> str | None:
        return find_rule(self.rules, selector, self.gate)

    def test_markup_is_kept_for_desktop_and_for_the_existing_listeners(self) -> None:
        self.assertIn('id="dock-workspaces"', self.html)
        self.assertIn('id="dock-pull"', self.html)
        self.assertIn('id="dock-add-box"', self.html)
        for ws in ("w1", "w2", "w3", "w4"):
            self.assertIn(f'data-workspace="{ws}"', self.html)
        self.assertIn("#dock-workspaces [data-workspace]", self.html)
        self.assertIn('$("#dock-add-box")', self.html)

    def test_hiding_lives_in_the_existing_mobile_gate_only(self) -> None:
        self.assertIn("max-width: 900px", self.gate)
        self.assertIn("pointer: coarse", self.gate)
        self.assertIn("max-width: 1024px", self.gate)
        for media, group, decls in self.rules:
            selectors = [s.strip() for s in group.split(",")]
            if media == self.gate or not any(s in selectors for s in self.HIDDEN):
                continue
            self.assertNotIn("display: none", decls,
                             f"dock chrome hidden outside the mobile gate: "
                             f"{group} in {media or 'base'}")

    def test_workspace_tabs_and_add_icons_are_hidden_under_the_mobile_gate(self) -> None:
        for selector in self.HIDDEN:
            body = self._gate_rule(selector)
            self.assertIsNotNone(body, f"{selector} is not hidden on mobile")
            self.assertIn("display: none", body)

    def test_bar_dissolves_so_the_header_gains_no_dead_space(self) -> None:
        # With every child hidden the bar itself would still be a zero-width
        # flex item and keep the header gap: contents removes it from flow.
        body = self._gate_rule("#dock-bar")
        self.assertIsNotNone(body)
        self.assertIn("display: contents", body)

    def test_desktop_rules_are_untouched(self) -> None:
        # A >900px fine-pointer desktop never matches the gate, so its rules
        # are exactly the pre-existing ones: the workspace tabs stay a flex
        # row, the Add Panel control is a fixed-size button, and its menu is
        # the only grid.
        workspaces = find_rule(self.rules, "#dock-workspaces", "")
        self.assertIsNotNone(workspaces)
        self.assertIn("display: flex", workspaces)
        add = find_rule(self.rules, "#dock-add", "")
        self.assertIsNotNone(add)
        self.assertIn("position: relative", add)
        self.assertIn("flex: 0 0 auto", add)
        menu = find_rule(self.rules, "#dock-pull", "")
        self.assertIsNotNone(menu)
        self.assertIn("display: grid", menu)
        self.assertIsNone(find_rule(self.rules, "#dock-add-box", ""))
        self.assertIn(".box-add {", self.html)

    def test_strip_lists_every_panel_including_send_work(self) -> None:
        self.assertIn('<nav id="mobile-tabs"', self.html)
        ids = block("function mobilePanelIds", "function mobileNeedsRows")
        # Dock order, never the painted (box-only) section list: every panel is
        # a page, and Send work keeps its own slot.
        self.assertIn("dockOrder", ids)
        self.assertIn("COMPOSE", ids)
        # A box is skipped as a page and never removes its members; a hide flag
        # never drops a page either (the strip is the only selector on mobile).
        self.assertIn("boxIsContainer", ids)
        self.assertNotIn("dockSections", ids)
        self.assertNotIn("boxForPanel", ids)
        self.assertNotIn("hiddenAnywhere", ids)
        # Alt+1-4 keyboard switching is not drag and must survive the CSS.
        self.assertIn("function movePanelToWorkspace", self.html)
        self.assertIn('"w" + e.key', self.html)

    def test_boxes_dissolve_on_the_mobile_gate(self) -> None:
        # A box is desktop chrome: the gate removes the frame, the head (grip,
        # rename, close, in-box arrows), the body wrapper and the trailing
        # "Drop a panel here" text, so its members are slides of main and no
        # box paints a slide of its own.
        host, _ = stacked_panel_chain(self.html)
        box = f"body.mobile-shell {host} > .panel.box"
        for selector in (box, box + ".ws-fixed", box + ".hidden-panel",
                         box + ".empty"):
            body = self._gate_rule(selector)
            self.assertIsNotNone(body, f"{selector} is not dissolved on mobile")
            self.assertIn("display: contents", body)
        head = self._gate_rule("body.mobile-shell .panel.box > .panel-head")
        self.assertIsNotNone(head)
        self.assertIn("display: none", head)
        body_wrapper = self._gate_rule("body.mobile-shell .panel.box > .box-body")
        self.assertIsNotNone(body_wrapper)
        self.assertIn("display: contents", body_wrapper)
        # display:contents still emits ::after as an anonymous flex item, so
        # the drop hint would become a blank leading slide.
        after = self._gate_rule(
            "body.mobile-shell .panel.box > .box-body::after")
        self.assertIsNotNone(after)
        self.assertIn("content: none", after)
        arrows = self._gate_rule(".panel.box > .box-body .ph-box-move")
        self.assertIsNotNone(arrows)
        self.assertIn("display: none", arrows)

    def test_one_panel_shows_at_a_time(self) -> None:
        # Only the selected page paints; a boxed member gets the same slide
        # geometry as an unboxed panel because display:contents changes the box
        # tree, never the DOM selector chain (`main > .panel` cannot match it).
        hidden = self._gate_rule(
            "body.mobile-shell .panel:not(.mobile-page):not(.box)")
        self.assertIsNotNone(hidden)
        self.assertIn("display: none", hidden)
        pages = [decls for media, group, decls in self.rules
                 if media == self.gate and
                 "body.mobile-shell .panel.mobile-page" in
                 [sel.strip() for sel in group.split(",")]]
        self.assertTrue(pages, "no mobile page rule")
        self.assertIn("display: block", " ".join(pages))
        self.assertIn("order: var(--mobile-order, 0)", " ".join(pages))
        member = self._gate_rule(
            "body.mobile-shell #left > .panel.box > .box-body > .panel")
        self.assertIsNotNone(member, "boxed members get no slide geometry")
        for decl in ("flex: 0 0 100%", "width: 100%", "scroll-snap-align: start",
                     "overflow-y: auto", "border-radius: 0"):
            self.assertIn(decl, member)
        # Tab index i is slide index i: the page rule carries the order, and
        # the form keeps its flex column when Send work is the page.
        composer = self._gate_rule("body.mobile-shell .composer.mobile-page")
        self.assertIsNotNone(composer)
        self.assertIn("display: flex", composer)

    def test_the_mobile_only_rules_live_in_the_gate(self) -> None:
        # A >900px desktop never matches the gate, so its dock keeps the byte
        # for byte rules: no dissolve, no one-panel rule outside it.
        for media, group, decls in self.rules:
            if media == self.gate:
                continue
            for token in ("display: contents", "mobile-page"):
                if token == "display: contents" and "#left" in group:
                    continue
                self.assertNotIn(
                    token, decls,
                    f"mobile-only rule leaked outside the gate: {group} "
                    f"in {media or 'base'}")


class DesktopHeaderOneLineTests(unittest.TestCase):
    """Desktop header: one line, one fixed-size Add Panel control.

    Human report 2026-11-28: at 1280px and 1440px the panel-selector chips
    (one per panel on another workspace) widened #dock-bar until the clock
    strip and Help were pushed onto a second header row. The 2026-11-29
    follow-up replaces the inline chip strip with one Add Panel button styled
    like the workspace tabs; the chips live in a 4-column menu underneath it,
    so the header never grows with the panel count. The mobile gate still
    hides the whole dock, so it is not part of this contract.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX.read_text()
        cls.rules = css_rules(cls.html)
        cls.desktop = next(media for media, group, _ in cls.rules
                           if media.startswith("@media (min-width: 1100px"))
        cls.gate = next(media for media, group, _ in cls.rules
                        if media and "#mobile-tabs:not([hidden])"
                        in [s.strip() for s in group.split(",")])

    def _rule(self, selector: str) -> str | None:
        return find_rule(self.rules, selector, self.desktop)

    def test_panel_menu_is_a_four_column_bounded_grid(self) -> None:
        # The chips no longer ride the header inline: the menu is a 4-column
        # grid under a fixed-size button and scrolls inside itself.
        base = find_rule(self.rules, "#dock-pull", "")
        self.assertIsNotNone(base)
        self.assertIn("display: grid", base)
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr))", base)
        self.assertIn("max-height:", base)
        self.assertIn("overflow-y: auto", base)
        self.assertIn("position: absolute", base)
        # The old inline strip's bounded max-width / wrap path is gone: the
        # menu is out of header flow, so no header rule needs to cap it.
        self.assertIsNone(self._rule("#dock-pull"))

    def test_narrow_desktop_anchors_the_open_menu_to_the_button_right(self) -> None:
        # 901-1099px is still desktop chrome, but the header is allowed to
        # wrap, so the button no longer sits far enough left to hold a 30rem
        # left-anchored menu: its last columns ran past the viewport, where
        # body overflow:hidden made them unreachable (2026-11-29).
        narrow = next(media for media, group, _ in self.rules
                      if media.startswith("@media (max-width: 1099px"))
        body = find_rule(self.rules, "#dock-pull", narrow)
        self.assertIsNotNone(body, "no narrow-desktop menu anchor rule")
        self.assertIn("left: auto", body)
        self.assertIn("right: 0", body)

    def test_header_items_cannot_wrap_to_a_second_row(self) -> None:
        self.assertIn("flex-wrap: nowrap", self._rule("header") or "")
        # Brand, health and Help keep their width; the strip absorbs the rest.
        for selector in ("header > .brand", "#health", "#help-open"):
            self.assertIn("flex: 0 0 auto", self._rule(selector) or "", selector)

    def test_workspace_tab_row_stays_one_row(self) -> None:
        self.assertIn("flex: 0 0 auto", self._rule("#dock-workspaces") or "")
        self.assertIn("flex-wrap: nowrap", self._rule("#dock-bar") or "")
        self.assertIn("flex: 0 0 auto", self._rule("#dock-add-box") or "")

    def test_clock_strip_keeps_a_minimum_and_wraps_its_queue_total(self) -> None:
        body = self._rule("#clock-strip") or ""
        self.assertIn("flex-wrap: wrap", body)
        self.assertRegex(body, r"flex: 1 0 [\d.]+rem")
        self.assertRegex(body, r"min-width: [\d.]+rem")

    def test_desktop_block_never_matches_the_mobile_gate(self) -> None:
        # The gate is (max-width: 900px) or (pointer: coarse) and
        # (max-width: 1024px); a 1100px floor cannot reach either branch.
        self.assertIn("min-width: 1100px", self.desktop)
        self.assertNotIn("max-width", self.desktop)


if __name__ == "__main__":
    unittest.main()
