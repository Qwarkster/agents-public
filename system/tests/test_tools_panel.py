"""Tools inventory panel: every role's capabilities and the tool recipes.

The panel is a normal dock section (id ``tools``) introduced hidden like Logs,
so a fresh browser and an older layout both offer it in the Add Panel menu.
Its data comes from the checked-in read-only sources:

* ``org/CAPABILITIES.md`` (the role index),
* ``agents/<name>/CAPABILITIES.md`` (each full capability sheet),
* ``system/agentsctl/tool_recipes.json`` (the 30 tool recipes).

The bundled snapshot paints immediately; when the panel server is reachable,
one ``GET /api/tools`` refreshes roles, sheet text and recipes live from the
same checked-in files.

Coverage layers:

* markup/registration: ``tools`` is in PANELS and the Add Panel menu, default
  placement w4, one-time hidden seed gate and every reveal path opts in;
* CSS: theme-token-only colours, mobile 600px rules and no horizontal overflow;
* node boot of the real pure block: bundled snapshot shape, parsing the live
  doc payload, search/mode filtering, escaping, details open/closed and empty
  states, live refresh plus its bundled fallback and init wiring;
* real headless-Chromium probes at 1440x900, 1280x720 and 600x900: the Add
  Panel chip activates Tools, all configured roles and recipes paint live from
  the repo docs, filters and reset work, and nothing overflows on a phone.

Run with::

    python3 -m unittest system.tests.test_tools_panel -v
"""

from __future__ import annotations

import html as htmllib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "system" / "agentsctl" / "static" / "index.html"
SPLIT_NOTES = ROOT / "system" / "agentsctl" / "static" / "panel" / "panel-notes-mobile.js"
NODE = shutil.which("node")

sys.path.insert(0, str(ROOT / "system"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentsctl import tools_inventory  # noqa: E402
import panel_chrome  # noqa: E402

BROWSER = panel_chrome.find_chromium()

PURE_START = "// --8<-- tools-inventory:pure"
PURE_END = "// --8<-- end tools-inventory:pure"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _block(source: str, start: str, end: str) -> str:
    index = source.index(start)
    return source[index:source.index(end, index)]


def _expected_roles() -> list[dict]:
    rows = []
    for line in (ROOT / "org" / "CAPABILITIES.md").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 5:
            continue
        name = cells[0].strip("`")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            continue
        rows.append({"name": name, "role": cells[1], "type": cells[2],
                     "summary": cells[3],
                     "sheet": f"agents/{name}/CAPABILITIES.md"})
    return rows


def _expected_recipes() -> list[dict]:
    payload = json.loads(
        (ROOT / "system" / "agentsctl" / "tool_recipes.json").read_text(encoding="utf-8")
    )
    return payload["recipes"]


def _tools_payload() -> dict:
    return tools_inventory.inventory_payload(ROOT)


def _fetch_stub(payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return r"""
window.fetch = function (url) {
  var path = String(url || "");
  function reply(body) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/tools") >= 0) {
    return reply(__TOOLS__);
  }
  return reply({});
};
""".replace("__TOOLS__", data)


NODE_PRELUDE = r"""
const esc = (s) => String(s == null ? "" : s);
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const escHtml = (s) => esc(s).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);

let focusedId = "";
class Element {
  constructor(id) {
    this.id = id || "";
    this._html = "";
    this.textContent = "";
    this.value = "";
    this.disabled = false;
    this.attrs = {};
    this.listeners = {};
    this.children = [];
    this._classes = new Set();
    const self = this;
    this.classList = {
      add(c) { self._classes.add(c); },
      remove(c) { self._classes.delete(c); },
      contains(c) { return self._classes.has(c); },
      toggle(c, on) {
        const next = on === undefined ? !self._classes.has(c) : !!on;
        if (next) self._classes.add(c); else self._classes.delete(c);
        return next;
      },
    };
  }
  set innerHTML(v) {
    this._html = String(v);
    this.textContent = this._html.replace(/<[^>]*>/g, " ");
  }
  get innerHTML() { return this._html; }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  }
  querySelectorAll(sel) {
    if (sel === "[data-tools-mode]") return this.children;
    return [];
  }
  focus() { focusedId = this.id; }
  emit(type, ev) {
    const event = ev || { target: this };
    (this.listeners[type] || []).forEach((fn) => fn(event));
  }
}
const elMap = {};
function mk(id) {
  const el = new Element(id);
  elMap["#" + id] = el;
  return el;
}
function $(sel) { return elMap[sel] || null; }

const modeGroup = mk("tools-mode");
const modeButtons = ["all", "roles", "tools"].map((mode) => {
  const button = new Element("mode-" + mode);
  button.setAttribute("data-tools-mode", mode);
  button.closest = (sel) => (sel === "[data-tools-mode]" ? button : null);
  modeGroup.children.push(button);
  return button;
});
mk("tools-list"); mk("tools-count"); mk("tools-status");
mk("tools-reset"); mk("tools-refresh");

const apiCalls = [];
let apiImpl = async () => { throw new Error("no api configured"); };
async function api(path) { apiCalls.push(path); return apiImpl(path); }

function sampleData() {
  return {
    roles: [
      { name: "alpha", role: "First role", type: "Lead",
        summary: "Owns the **alpha** work.",
        sheet: "agents/alpha/CAPABILITIES.md",
        preamble: "<p><strong>Reports to:</strong> main</p>",
        sections: [
          { key: "what", title: "What I do", html: "<ul><li>Do alpha work</li></ul>" },
          { key: "tools", title: "Skills and tools", html: "<ul><li>Tool A</li></ul>" },
          { key: "boundaries", title: "Boundaries", html: "<ul><li>Never <em>beta</em></li></ul>" },
          { key: "handoffs", title: "Hand off to", html: "<ul><li>beta</li></ul>" },
          { key: "extra", title: "Godot review delta", html: "<ol><li>Check UID</li></ol>" },
        ] },
      { name: "beta", role: "Second role", type: "Worker",
        summary: "Does <b>beta</b> work; <script>alert(1)</script>",
        sheet: "agents/beta/CAPABILITIES.md", preamble: "", sections: [] },
    ],
    recipes: [
      { id: "digest", area: "orientation", when: "Start a run",
        command: "./agentsctl digest --json", output: "one JSON object",
        source: "org/WORKFLOWS.md" },
      { id: "weird", area: "tooling", when: "Use <tags> & <script>",
        command: "echo \"<x>\" && ls", output: "shows <out>", source: "src" },
    ],
  };
}
"""


class ToolsMarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = _html()

    def test_panel_is_registered_hidden_with_a_seed_gate(self) -> None:
        panels = _block(self.html, "const PANELS = [", "];")
        self.assertIn('"tools"', panels)
        placement = _block(self.html, "const DEFAULT_PLACEMENT = {", "};")
        self.assertIn('"tools": "w4"', placement)
        seed = _block(self.html, "function applyDefaultBoxes", "function addBox")
        self.assertIn('!(id === "tools" && !dock.toolsSeen)', seed)
        fresh = _block(self.html, "function loadDock", "if (WORKSPACES.indexOf(raw.workspace)")
        self.assertNotIn("dock.toolsSeen = true;", fresh)
        load = _block(self.html, "function loadDock", "function saveDock")
        self.assertIn("dock.toolsSeen = raw.toolsSeen === true ||", load)
        self.assertIn("!!(raw.boxParent && raw.boxParent.tools);", load)
        # Every reveal path opts the new panel in before the paint.
        for name, end, needle in (
                ("function movePanelIntoBox", "// Closing a container unboxes",
                 'if (panelId === "tools") dock.toolsSeen = true;'),
                ("function startChipDrag", "function endChipDrag",
                 'if (id === "tools") dock.toolsSeen = true;'),
                ("function assignPanel", "function applyFollowWidth",
                 'if (id === "tools") dock.toolsSeen = true;'),
                ("function showPanelOn", "function selectDockPanel",
                 'if (id === "tools") dock.toolsSeen = true;'),
                ("function selectDockPanel", "function workspaceSummary",
                 'if (id === "tools") dock.toolsSeen = true;')):
            self.assertIn(needle, _block(self.html, name, end), name)

    def test_panel_markup_is_inside_the_dock_with_controls(self) -> None:
        left = _block(self.html, '<section id="left"', "</section>")
        start = left.index('id="tools-panel"')
        panel = left[start - 30:left.index('<div class="panel" id="project-services-panel"',
                                           start + 30)]
        self.assertIn('id="tools-panel" data-panel="tools" data-name="Tools"', panel)
        self.assertEqual(self.html.count('id="tools-panel"'), 1)
        self.assertIn('class="panel-head"', panel)
        self.assertIn('id="tools-q"', panel)
        self.assertIn('id="tools-mode"', panel)
        for mode in ("all", "roles", "tools"):
            self.assertIn('data-tools-mode="%s"' % mode, panel)
        self.assertIn('id="tools-status"', panel)
        self.assertIn('id="tools-list"', panel)
        self.assertIn('id="tools-refresh"', panel)
        self.assertNotRegex(panel, r"\son[a-z]+=")
        self.assertEqual(len(re.findall(r"\bpanel-body\b", panel)), 1)
        self.assertIn("initToolsInventory();", self.html)

    def test_css_uses_theme_tokens_and_mobile_rules(self) -> None:
        css = _block(self.html, "/* ---- Tools inventory:", "/* ---- History:")
        for needle in (".tools-body {", ".tools-q {", ".tools-controls {",
                       ".tl-roles, .tl-tools {", ".tl-role, .tl-tool {",
                       ".tl-cmd {", ".tl-more > summary", "@media (max-width: 600px)",
                       "overflow-wrap: anywhere;", "min-width: 0;",
                       "grid-template-columns: minmax(0, 1fr);"):
            self.assertIn(needle, css)
        # Light/dark safe: every colour is a theme variable, never a literal.
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", css))

    def test_live_source_is_the_single_tools_api(self) -> None:
        self.assertIn('const TOOLS_API = "/api/tools";', self.html)
        self.assertNotIn("TOOLS_DOC_API", self.html)
        self.assertNotIn("TOOLS_INDEX_API", self.html)
        self.assertIn('const TOOLS_INDEX_PATH = "org/CAPABILITIES.md";', self.html)
        self.assertIn('const TOOLS_SHEET_PREFIX = "agents/";', self.html)

    def test_split_asset_carries_the_same_block(self) -> None:
        legacy = _block(self.html, PURE_START, PURE_END)
        split = _block(SPLIT_NOTES.read_text(encoding="utf-8"), PURE_START, PURE_END)
        self.assertEqual(split, legacy)


class ToolsPureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pure = _block(_html(), PURE_START, PURE_END)

    def _run(self, body: str) -> dict:
        if not NODE:
            self.skipTest("node is required for the tools inventory block")
        code = (NODE_PRELUDE + "\n" + self.pure + "\n(async () => {\n" +
                body + "\n})().catch((err) => { console.error(err); process.exit(1); });\n")
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                         encoding="utf-8") as handle:
            handle.write(code)
            path = handle.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_bundled_snapshot_covers_every_role_and_recipe(self) -> None:
        report = self._run(
            'const data = TOOLS_INVENTORY;\n'
            'const core = ["what", "tools", "boundaries", "handoffs"];\n'
            'console.log(JSON.stringify({\n'
            '  roleNames: data.roles.map((r) => r.name),\n'
            '  sheets: data.roles.map((r) => r.sheet),\n'
            '  missingCore: data.roles.filter((r) => {\n'
            '    const keys = (r.sections || []).map((s) => s.key);\n'
            '    return !core.every((k) => keys.indexOf(k) >= 0);\n'
            '  }).map((r) => r.name),\n'
            '  recipeIds: data.recipes.map((r) => r.id),\n'
            '  recipeFields: data.recipes.every((r) =>\n'
            '    ["id", "area", "when", "command", "output", "source"]\n'
            '      .every((k) => typeof r[k] === "string" && r[k].length > 0)),\n'
            '  roleFields: data.roles.every((r) =>\n'
            '    r.name && r.role && r.type && r.summary && r.sheet &&\n'
            '    Array.isArray(r.sections)),\n'
            '}));\n')
        # The bundled fallback is a snapshot; a few stable anchors prove it
        # carries real roles and recipes without coupling it to every catalog
        # edit (the live /api/tools refresh is covered below).
        self.assertTrue({"main", "ops", "frontend", "reviewer"}
                        .issubset(set(report["roleNames"])))
        self.assertTrue({"digest", "tools-index"}
                        .issubset(set(report["recipeIds"])))
        self.assertGreaterEqual(len(report["roleNames"]), 12)
        self.assertGreaterEqual(len(report["recipeIds"]), 24)
        self.assertEqual(report["missingCore"], [])
        self.assertTrue(report["recipeFields"])
        self.assertTrue(report["roleFields"])
        for sheet in report["sheets"]:
            self.assertTrue((ROOT / sheet).is_file(), sheet)

    def test_parses_live_index_and_splits_sheet_sections(self) -> None:
        report = self._run(
            'const indexHtml = "<div class=\\"md-table\\"><table><tbody>"\n'
            '  + "<tr><td><code>gamma</code></td><td>Gamma lead</td>"\n'
            '  + "<td>Worker</td><td>Does &lt;gamma&gt; &amp; more</td>"\n'
            '  + "<td><span class=\\"md-link-ref\\">gamma</span></td></tr>"\n'
            '  + "<tr><td><code>bad name</code></td><td>x</td><td>y</td><td>z</td></tr>"\n'
            '  + "</tbody></table></div>";\n'
            'const sheetHtml = "<h1>gamma &mdash; capabilities</h1>"\n'
            '  + "<p><strong>Role:</strong> Gamma lead</p>"\n'
            '  + "<h2>Purpose</h2><ul><li>Own gamma</li></ul>"\n'
            '  + "<h2>Allowed actions</h2><ul><li>Use tool</li></ul>"\n'
            '  + "<h2>Non-goals</h2><p>No beta</p>"\n'
            '  + "<h2>Hand off to</h2><ul><li>delta</li></ul>"\n'
            '  + "<h2>Godot review delta</h2><ol><li>Check UID</li></ol>";\n'
            'console.log(JSON.stringify({\n'
            '  rows: toolsParseIndexHtml(indexHtml),\n'
            '  empty: toolsParseIndexHtml("no table"),\n'
            '  split: toolsSplitSheetHtml(sheetHtml),\n'
            '  keys: ["Purpose", "Allowed actions", "Non-goals", "Hand off to",\n'
            '         "Godot review delta"].map(toolsSectionKey),\n'
            '  strip: toolsStripHtml("<p>A &amp; B</p>"),\n'
            '}));\n')
        self.assertEqual(report["rows"], [{
            "name": "gamma", "role": "Gamma lead", "type": "Worker",
            "summary": "Does <gamma> & more",
            "sheet": "agents/gamma/CAPABILITIES.md",
        }])
        self.assertEqual(report["empty"], [])
        split = report["split"]
        self.assertEqual(
            split["preamble"],
            '<p><strong>Role:</strong> Gamma lead</p>')
        self.assertEqual(
            [section["key"] for section in split["sections"]],
            ["what", "tools", "boundaries", "handoffs", "extra"])
        self.assertEqual(
            [section["title"] for section in split["sections"]],
            ["Purpose", "Allowed actions", "Non-goals", "Hand off to",
             "Godot review delta"])
        self.assertEqual(split["sections"][0]["html"],
                         "<ul><li>Own gamma</li></ul>")
        self.assertEqual(report["keys"],
                         ["what", "tools", "boundaries", "handoffs", "extra"])
        self.assertEqual(report["strip"], "A & B")

    def test_render_escapes_values_and_shows_core_and_recipe_fields(self) -> None:
        report = self._run(
            'toolsView.data = sampleData();\n'
            'toolsView.q = ""; toolsSetMode("all");\n'
            'const html = $("#tools-list").innerHTML;\n'
            'console.log(JSON.stringify({\n'
            '  roleCount: (html.match(/data-tools-role=/g) || []).length,\n'
            '  toolCount: (html.match(/data-tools-tool=/g) || []).length,\n'
            '  hasCore: html.includes("tl-sec-what") && html.includes("Do alpha work")\n'
            '    && html.includes("tl-sec-tools") && html.includes("tl-sec-boundaries")\n'
            '    && html.includes("tl-sec-handoffs"),\n'
            '  hasExtras: html.includes("Godot review delta") && html.includes("tl-more"),\n'
            '  escapedSummary: html.includes("&lt;script&gt;alert(1)&lt;/script&gt;")\n'
            '    && !html.includes("<script>alert(1)"),\n'
            '  escapedRecipe: html.includes("echo &quot;&lt;x&gt;&quot; &amp;&amp; ls")\n'
            '    && html.includes("Use &lt;tags&gt; &amp; &lt;script&gt;"),\n'
            '  noSectionsText: html.includes("No capability sections are listed."),\n'
            '  count: $("#tools-count").textContent,\n'
            '  status: $("#tools-status").textContent,\n'
            '  resetDisabled: $("#tools-reset").disabled,\n'
            '  detailsOpen: (html.match(/<details class="tl-more" open>/g) || []).length,\n'
            '}));\n')
        self.assertEqual(report["roleCount"], 2)
        self.assertEqual(report["toolCount"], 2)
        self.assertTrue(report["hasCore"])
        self.assertTrue(report["hasExtras"])
        self.assertTrue(report["escapedSummary"])
        self.assertTrue(report["escapedRecipe"])
        self.assertTrue(report["noSectionsText"])
        self.assertEqual(report["count"], "2 roles · 2 tools")
        self.assertEqual(report["status"],
                         "Showing 2 roles · 2 tools · bundled snapshot")
        self.assertTrue(report["resetDisabled"])
        self.assertEqual(report["detailsOpen"], 0)

    def test_search_modes_open_matching_details_and_empty_states(self) -> None:
        report = self._run(
            'toolsView.data = sampleData();\n'
            'const out = {};\n'
            'function view() { return $("#tools-list").innerHTML; }\n'
            'toolsView.q = "godot"; toolsSetMode("all");\n'
            'out.godotRoles = (view().match(/data-tools-role="([^"]+)"/g) || [])\n'
            '  .map((s) => s.split("\\"")[1]);\n'
            'out.godotTools = (view().match(/data-tools-tool="([^"]+)"/g) || [])\n'
            '  .map((s) => s.split("\\"")[1]);\n'
            'out.godotOpen = /<details class="tl-more" open>/.test(view());\n'
            'toolsView.q = "alpha"; toolsSetMode("all");\n'
            'out.alphaOpen = /<details class="tl-more" open>/.test(view());\n'
            'toolsView.q = "alpha work"; toolsSetMode("tools");\n'
            'out.toolsEmpty = $("#tools-list").textContent.trim();\n'
            'out.modePressed = modeButtons.map((b) => b.getAttribute("aria-pressed"));\n'
            'out.modeOn = modeButtons.map((b) => b.classList.contains("on"));\n'
            'toolsView.q = ""; toolsSetMode("roles");\n'
            'out.rolesOnly = { roles: (view().match(/data-tools-role=/g) || []).length,\n'
            '  tools: (view().match(/data-tools-tool=/g) || []).length };\n'
            'toolsSetMode("tools");\n'
            'out.toolsOnly = { roles: (view().match(/data-tools-role=/g) || []).length,\n'
            '  tools: (view().match(/data-tools-tool=/g) || []).length };\n'
            'toolsView.q = "zzz-no-match"; toolsSetMode("all");\n'
            'out.noneAll = $("#tools-list").textContent.trim();\n'
            'toolsSetMode("roles"); out.noneRoles = $("#tools-list").textContent.trim();\n'
            'toolsSetMode("tools"); out.noneTools = $("#tools-list").textContent.trim();\n'
            'toolsView.q = ""; toolsView.data = { roles: [], recipes: [] };\n'
            'toolsSetMode("all"); out.emptyData = $("#tools-list").textContent.trim();\n'
            'toolsView.data = { roles: [], recipes: sampleData().recipes };\n'
            'toolsSetMode("roles"); out.noRoles = $("#tools-list").textContent.trim();\n'
            'out.countEmpty = $("#tools-count").textContent;\n'
            'toolsView.data = sampleData(); toolsView.q = "digest"; toolsSetMode("all");\n'
            'out.digestTool = view().includes("data-tools-tool=\\"digest\\"");\n'
            'out.digestRoles = view().includes("data-tools-role=");\n'
            'toolsView.data = null; toolsSetMode("all");\n'
            'out.noData = $("#tools-list").textContent.trim();\n'
            'console.log(JSON.stringify(out));\n')
        self.assertEqual(report["godotRoles"], ["alpha"])
        self.assertEqual(report["godotTools"], [])
        self.assertTrue(report["godotOpen"],
                        "a search hitting an extra section opens its details")
        self.assertFalse(report["alphaOpen"],
                         "a core match keeps the extra details closed")
        self.assertEqual(report["toolsEmpty"], "No tools match this search.")
        self.assertEqual(report["modePressed"], ["false", "false", "true"])
        self.assertEqual(report["modeOn"], [False, False, True])
        self.assertEqual(report["rolesOnly"], {"roles": 2, "tools": 0})
        self.assertEqual(report["toolsOnly"], {"roles": 0, "tools": 2})
        self.assertEqual(report["noneAll"], "No roles or tools match this search.")
        self.assertEqual(report["noneRoles"], "No roles match this search.")
        self.assertEqual(report["noneTools"], "No tools match this search.")
        self.assertEqual(report["emptyData"], "No roles or tool recipes are listed.")
        self.assertEqual(report["noRoles"], "No roles are configured.")
        self.assertEqual(report["countEmpty"], "0 roles · 2 tools")
        self.assertTrue(report["digestTool"])
        self.assertEqual(report["noData"], "No tools or capabilities are available yet.")

    def test_live_refresh_uses_tools_api_and_keeps_bundled_fallback(self) -> None:
        report = self._run(
            'const mappedDefault = toolsRoleFromApi({ name: "nodoc", available: false });\n'
            'const mappedCustom = toolsRoleFromApi({ name: "baddoc", available: false,\n'
            '  error: "agents/baddoc/CAPABILITIES.md missing" });\n'
            'const mappedTrunc = toolsRoleFromApi({ name: "long", available: true,\n'
            '  truncated: true, capabilities: [\n'
            '    { key: "what", title: "What I do", html: "<ul><li>Long</li></ul>" }] });\n'
            'apiImpl = async () => ({\n'
            '  roles: [\n'
            '    { name: "gamma", role: "Gamma lead", type: "Worker",\n'
            '      summary: "Does <gamma> work", sheet: "agents/gamma/CAPABILITIES.md",\n'
            '      available: true, truncated: false, error: "",\n'
            '      preamble: "<p><strong>Role:</strong> Gamma lead</p>",\n'
            '      capabilities: [\n'
            '        { key: "what", title: "What I do", html: "<ul><li>Own gamma</li></ul>" },\n'
            '        { key: "handoffs", title: "Hand off to", html: "<ul><li>delta</li></ul>" },\n'
            '      ] },\n'
            '    { name: "delta", role: "Delta role", type: "Staff",\n'
            '      summary: "Delta summary", sheet: "agents/delta/CAPABILITIES.md",\n'
            '      available: true, truncated: true, error: "",\n'
            '      preamble: "", capabilities: [] },\n'
            '    { name: "omega", role: "Omega role", type: "Staff",\n'
            '      summary: "Omega summary", sheet: "agents/omega/CAPABILITIES.md",\n'
            '      available: false, truncated: false,\n'
            '      error: "agents/omega/<CAPABILITIES.md> missing",\n'
            '      preamble: "", capabilities: [] },\n'
            '  ],\n'
            '  recipes: [\n'
            '    { id: "live-one", area: "live", when: "Live recipe",\n'
            '      command: "./agentsctl live", output: "out", source: "src" },\n'
            '  ],\n'
            '  errors: [],\n'
            '});\n'
            'toolsView.data = TOOLS_INVENTORY; toolsView.q = ""; toolsView.mode = "all";\n'
            'toolsView.live = false; toolsView.liveTried = false; toolsView.liveError = "";\n'
            'await toolsRefreshLive(false);\n'
            'const first = { live: toolsView.live, liveError: toolsView.liveError,\n'
            '  names: toolsView.data.roles.map((r) => r.name),\n'
            '  keys: toolsView.data.roles[0].sections.map((s) => s.key),\n'
            '  preamble: toolsView.data.roles[0].preamble,\n'
            '  recipes: toolsView.data.recipes.map((r) => r.id),\n'
            '  truncatedNote: toolsView.data.roles[1].sheetNotice,\n'
            '  truncatedError: toolsView.data.roles[1].sheetError,\n'
            '  unavailableError: toolsView.data.roles[2].sheetError,\n'
            '  unavailableSections: toolsView.data.roles[2].sections.length,\n'
            '  calls: apiCalls.slice(),\n'
            '  status: $("#tools-status").textContent,\n'
            '  html: $("#tools-list").innerHTML };\n'
            'const callsAfterFirst = apiCalls.length;\n'
            'await toolsRefreshLive(false);\n'
            'const skipped = apiCalls.length === callsAfterFirst;\n'
            'apiImpl = async () => ({ roles: [{ name: "gamma", available: true }],\n'
            '  recipes: [], errors: ["org/CAPABILITIES.md missing"] });\n'
            'apiCalls.length = 0; toolsView.liveTried = false; toolsView.liveError = "";\n'
            'await toolsRefreshLive(false);\n'
            'const errored = { live: toolsView.live, liveError: toolsView.liveError,\n'
            '  bundled: toolsView.data === TOOLS_INVENTORY,\n'
            '  roles: toolsView.data.roles.length, status: $("#tools-status").textContent };\n'
            'apiImpl = async () => { throw new Error("boom"); };\n'
            'apiCalls.length = 0; toolsView.liveTried = false; toolsView.liveError = "";\n'
            'await toolsRefreshLive(false);\n'
            'const failed = { live: toolsView.live, liveError: toolsView.liveError,\n'
            '  bundled: toolsView.data === TOOLS_INVENTORY,\n'
            '  roles: toolsView.data.roles.length, calls: apiCalls.slice(),\n'
            '  status: $("#tools-status").textContent };\n'
            'apiImpl = async () => ({});\n'
            'apiCalls.length = 0; toolsView.liveTried = false; toolsView.liveError = "";\n'
            'await toolsRefreshLive(false);\n'
            'const emptyReply = { live: toolsView.live, liveError: toolsView.liveError,\n'
            '  bundled: toolsView.data === TOOLS_INVENTORY,\n'
            '  roles: toolsView.data.roles.length };\n'
            'console.log(JSON.stringify({ mapped: {\n'
            '  defaultError: mappedDefault.sheetError, customError: mappedCustom.sheetError,\n'
            '  truncatedNote: mappedTrunc.sheetNotice, truncatedSections: mappedTrunc.sections.length,\n'
            '  truncatedError: mappedTrunc.sheetError }, first, skipped, errored, failed, emptyReply }));\n')
        mapped = report["mapped"]
        self.assertEqual(mapped["defaultError"], "sheet not available")
        self.assertEqual(mapped["customError"], "agents/baddoc/CAPABILITIES.md missing")
        self.assertTrue(mapped["truncatedNote"])
        self.assertEqual(mapped["truncatedSections"], 1)
        self.assertEqual(mapped["truncatedError"], "")
        first = report["first"]
        self.assertTrue(first["live"])
        self.assertEqual(first["liveError"], "")
        self.assertEqual(first["names"], ["gamma", "delta", "omega"])
        self.assertEqual(first["keys"], ["what", "handoffs"])
        self.assertEqual(first["preamble"],
                         "<p><strong>Role:</strong> Gamma lead</p>")
        self.assertEqual(first["recipes"], ["live-one"])
        self.assertTrue(first["truncatedNote"])
        self.assertEqual(first["truncatedError"], "")
        self.assertEqual(first["unavailableError"],
                         "agents/omega/<CAPABILITIES.md> missing")
        self.assertEqual(first["unavailableSections"], 0)
        self.assertEqual(first["calls"], ["/api/tools"])
        self.assertIn("live from repo", first["status"])
        self.assertIn('data-tools-role="gamma"', first["html"])
        self.assertIn("Own gamma", first["html"])
        self.assertIn("Delta summary", first["html"])
        self.assertIn('data-tools-tool="live-one"', first["html"])
        self.assertIn("tl-sheet-note", first["html"])
        self.assertIn("Full capability sheet unavailable: "
                      "agents/omega/&lt;CAPABILITIES.md&gt; missing", first["html"])
        self.assertTrue(report["skipped"],
                        "a second non-forced refresh must not refetch")
        errored = report["errored"]
        self.assertFalse(errored["live"])
        self.assertTrue(errored["bundled"])
        self.assertIn("org/CAPABILITIES.md missing", errored["liveError"])
        self.assertIn("bundled snapshot", errored["status"])
        self.assertIn("org/CAPABILITIES.md missing", errored["status"])
        self.assertGreater(errored["roles"], 2)
        self.assertFalse(report["failed"]["live"])
        self.assertEqual(report["failed"]["liveError"], "live refresh unavailable")
        self.assertTrue(report["failed"]["bundled"])
        self.assertEqual(report["failed"]["calls"], ["/api/tools"])
        self.assertGreater(report["failed"]["roles"], 2)
        self.assertIn("bundled snapshot", report["failed"]["status"])
        self.assertFalse(report["emptyReply"]["live"])
        self.assertEqual(report["emptyReply"]["liveError"], "")
        self.assertTrue(report["emptyReply"]["bundled"])
        self.assertGreater(report["emptyReply"]["roles"], 2)

    def test_init_wires_search_mode_reset_and_refresh(self) -> None:
        report = self._run(
            'apiImpl = async () => ({});\n'
            'const q = mk("tools-q"); const reset = mk("tools-reset");\n'
            'const refresh = mk("tools-refresh"); mk("tools-list");\n'
            'mk("tools-count"); mk("tools-status");\n'
            'initToolsInventory();\n'
            'await new Promise((resolve) => setTimeout(resolve, 0));\n'
            'const out = {};\n'
            'out.afterInit = { mode: toolsView.mode, q: toolsView.q,\n'
            '  resetDisabled: reset.disabled, calls: apiCalls.slice(),\n'
            '  roleCards: ($("#tools-list").innerHTML.match(/data-tools-role=/g) || []).length };\n'
            'q.value = "godot"; q.emit("input");\n'
            'out.afterInput = { q: toolsView.q, disabled: reset.disabled,\n'
            '  cards: ($("#tools-list").innerHTML.match(/data-tools-role=/g) || []).length };\n'
            'modeGroup.emit("click", { target: modeButtons[1] });\n'
            'out.afterMode = { mode: toolsView.mode, pressed: modeButtons[1].getAttribute("aria-pressed"),\n'
            '  cards: ($("#tools-list").innerHTML.match(/data-tools-role=/g) || []).length };\n'
            'modeGroup.emit("click", { target: modeButtons[2] });\n'
            'out.afterToolsMode = { mode: toolsView.mode,\n'
            '  tools: ($("#tools-list").innerHTML.match(/data-tools-tool=/g) || []).length };\n'
            'const beforeRefresh = apiCalls.length;\n'
            'refresh.emit("click");\n'
            'await new Promise((resolve) => setTimeout(resolve, 0));\n'
            'out.refreshCalls = apiCalls.length - beforeRefresh;\n'
            'reset.emit("click");\n'
            'out.afterReset = { q: q.value, viewQ: toolsView.q, mode: toolsView.mode,\n'
            '  focused: focusedId, resetDisabled: reset.disabled,\n'
            '  roles: ($("#tools-list").innerHTML.match(/data-tools-role=/g) || []).length,\n'
            '  tools: ($("#tools-list").innerHTML.match(/data-tools-tool=/g) || []).length };\n'
            'out.bundledRecipes = TOOLS_INVENTORY.recipes.length;\n'
            'console.log(JSON.stringify(out));\n')
        self.assertEqual(report["afterInit"]["mode"], "all")
        self.assertEqual(report["afterInit"]["q"], "")
        self.assertTrue(report["afterInit"]["resetDisabled"])
        self.assertGreaterEqual(report["afterInit"]["roleCards"], 3)
        self.assertEqual(report["afterInit"]["calls"], ["/api/tools"])
        self.assertEqual(report["afterInput"]["q"], "godot")
        self.assertFalse(report["afterInput"]["disabled"])
        self.assertLess(report["afterInput"]["cards"], report["afterInit"]["roleCards"])
        self.assertEqual(report["afterMode"]["mode"], "roles")
        self.assertEqual(report["afterMode"]["pressed"], "true")
        self.assertEqual(report["afterToolsMode"]["mode"], "tools")
        self.assertEqual(report["afterToolsMode"]["tools"], 1)
        self.assertGreaterEqual(report["refreshCalls"], 1)
        self.assertEqual(report["afterReset"], {
            "q": "", "viewQ": "", "mode": "all", "focused": "tools-q",
            "resetDisabled": True,
            "roles": report["afterInit"]["roleCards"],
            "tools": report["bundledRecipes"],
        })


PROBE_RENDER = r"""
var errors = [];
window.addEventListener("error", function (e) { errors.push(String(e.message)); });
window.addEventListener("unhandledrejection", function (e) {
  errors.push("unhandled: " + String((e.reason && e.reason.message) || e.reason));
});
setTimeout(function () {
  var out = { errors: errors };
  function emit() {
    var pre = document.createElement("pre");
    pre.id = "toolscheck";
    pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }
  try {
    var chip = document.querySelector('#dock-pull .pull-tab[data-panel="tools"]');
    out.chip = chip ? {
      text: (chip.textContent || "").trim(),
      title: chip.getAttribute("title") || "",
    } : null;
    if (chip) {
      chip.dispatchEvent(new KeyboardEvent("keydown",
        { key: "Enter", bubbles: true, cancelable: true }));
    }
  } catch (e) { errors.push(String(e && e.stack || e)); }
  setTimeout(function () {
    try {
      var panel = document.querySelector('.panel[data-panel="tools"]');
      var list = document.querySelector("#tools-list");
      var rect = panel ? panel.getBoundingClientRect() : null;
      out.shown = !!panel && getComputedStyle(panel).display !== "none" &&
        !!rect && rect.width > 1 && rect.height > 1;
      var roleCards = panel ? Array.prototype.slice.call(panel.querySelectorAll("[data-tools-role]")) : [];
      var toolCards = panel ? Array.prototype.slice.call(panel.querySelectorAll("[data-tools-tool]")) : [];
      out.roleCount = roleCards.length;
      out.roleNames = roleCards.map(function (el) { return el.getAttribute("data-tools-role"); });
      out.recipeCount = toolCards.length;
      out.recipeIds = toolCards.map(function (el) { return el.getAttribute("data-tools-tool"); });
      out.areaCount = panel ? panel.querySelectorAll("[data-tools-area]").length : 0;
      out.countText = (document.querySelector("#tools-count") || {}).textContent || "";
      out.status = (document.querySelector("#tools-status") || {}).textContent || "";
      out.rolesWithCore = roleCards.filter(function (el) {
        return ["what", "tools", "boundaries", "handoffs"].every(function (key) {
          return !!el.querySelector(".tl-sec-" + key);
        });
      }).length;
      out.rolesWithMd = roleCards.filter(function (el) {
        return el.querySelectorAll(".tl-md").length > 0;
      }).length;
      out.rolesWithSecs = roleCards.filter(function (el) {
        return el.querySelectorAll(".tl-sec").length > 0;
      }).length;
      out.detailsOpen = panel ? panel.querySelectorAll(".tl-more[open]").length : 0;
      // The card surfaces follow the theme tokens: repainting --panel-2 and
      // --fg must change the computed card and name colours (light/dark safe).
      var card = panel ? panel.querySelector(".tl-role") : null;
      var name = panel ? panel.querySelector(".tl-role-name") : null;
      if (card && name) {
        var bgBefore = getComputedStyle(card).backgroundColor;
        var fgBefore = getComputedStyle(name).color;
        document.documentElement.style.setProperty("--panel-2", "#ffffff");
        document.documentElement.style.setProperty("--fg", "#0a0a0a");
        out.themeTokens = getComputedStyle(card).backgroundColor !== bgBefore &&
          getComputedStyle(name).color !== fgBefore;
        document.documentElement.style.removeProperty("--panel-2");
        document.documentElement.style.removeProperty("--fg");
      }
      out.panelOverflow = panel ? panel.scrollWidth - panel.clientWidth : null;
      out.docOverflow = document.documentElement.scrollWidth - window.innerWidth;
      var q = document.querySelector("#tools-q");
      var modes = document.querySelector("#tools-mode");
      function setQ(value) {
        q.value = value;
        q.dispatchEvent(new Event("input", { bubbles: true }));
      }
      function clickMode(mode) {
        modes.querySelector('[data-tools-mode="' + mode + '"]').click();
      }
      setQ("godot");
      var godotRoles = Array.prototype.slice.call(panel.querySelectorAll("[data-tools-role]"));
      out.godotRoles = godotRoles.map(function (el) { return el.getAttribute("data-tools-role"); });
      out.godotRecipes = Array.prototype.slice.call(panel.querySelectorAll("[data-tools-tool]"))
        .map(function (el) { return el.getAttribute("data-tools-tool"); });
      out.godotAllMatch = godotRoles.every(function (el) {
        return (el.textContent || "").toLowerCase().indexOf("godot") >= 0;
      });
      out.godotOpen = panel.querySelectorAll(".tl-more[open]").length;
      setQ("zzzz-no-match");
      clickMode("tools");
      out.noneTools = (list.textContent || "").trim();
      clickMode("roles");
      out.noneRoles = (list.textContent || "").trim();
      clickMode("all");
      out.noneAll = (list.textContent || "").trim();
      setQ("");
      clickMode("roles");
      out.rolesMode = {
        roles: panel.querySelectorAll("[data-tools-role]").length,
        tools: panel.querySelectorAll("[data-tools-tool]").length,
      };
      clickMode("tools");
      out.toolsMode = {
        roles: panel.querySelectorAll("[data-tools-role]").length,
        tools: panel.querySelectorAll("[data-tools-tool]").length,
      };
      clickMode("all");
      setQ("digest");
      out.digestTool = !!panel.querySelector('[data-tools-tool="digest"]');
      document.querySelector("#tools-reset").click();
      out.afterReset = {
        roles: panel.querySelectorAll("[data-tools-role]").length,
        tools: panel.querySelectorAll("[data-tools-tool]").length,
        q: q.value,
        mode: panel.querySelector('[data-tools-mode="all"]').getAttribute("aria-pressed"),
        status: (document.querySelector("#tools-status") || {}).textContent || "",
        overflow: panel.scrollWidth - panel.clientWidth,
      };
    } catch (e) { errors.push(String(e && e.stack || e)); }
    emit();
  }, 900);
}, 1300);
"""

PROBE_MOBILE = r"""
var errors = [];
window.addEventListener("error", function (e) { errors.push(String(e.message)); });
window.addEventListener("unhandledrejection", function (e) {
  errors.push("unhandled: " + String((e.reason && e.reason.message) || e.reason));
});
setTimeout(function () {
  var out = { errors: errors };
  function emit() {
    var pre = document.createElement("pre");
    pre.id = "toolsmobile";
    pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }
  try {
    var app = document.getElementById("mapp");
    var tabs = Array.prototype.slice.call(document.querySelectorAll("#mapp .ms-tab"));
    var home = document.getElementById("ms-home");
    var r = home ? home.getBoundingClientRect() : null;
    var tools = document.querySelector("#tools-panel");
    out.mobile = document.body.classList.contains("mobile-drive");
    out.appShown = !!app && !app.hidden && getComputedStyle(app).display !== "none";
    out.tabs = tabs.map(function (b) { return b.getAttribute("data-ms-tab"); });
    out.hasTab = out.tabs.indexOf("home") >= 0;
    out.tabText = tabs.map(function (b) { return (b.textContent || "").trim(); }).join(" ");
    out.page = out.mobile && out.appShown;
    out.inView = !!r && r.width > 1 && r.left > -1 && r.left < window.innerWidth;
    out.noHOverflow = document.documentElement.scrollWidth <= window.innerWidth + 1;
    // Option A keeps the Tools inventory on the desktop dock, not on mobile.
    var tr = tools ? tools.getBoundingClientRect() : null;
    out.toolsHidden = !tr || tr.width < 1 || tr.height < 1 ||
      getComputedStyle(tools).display === "none";
    out.docOverflow = document.documentElement.scrollWidth - window.innerWidth;
  } catch (e) { errors.push(String(e && e.stack || e)); }
  emit();
}, 1500);
"""


def _run_page(probe: str, size: str, stub: str, marker: str) -> dict:
    source = INDEX.read_text(encoding="utf-8")
    source = source.replace("</head>", "<script>\n" + stub + "\n</script>\n</head>")
    source = source.replace("</body>", "<script>\n" + probe + "\n</script>\n</body>")
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(source)
        path = handle.name
    try:
        proc = panel_chrome.run(
            BROWSER,
            ["--headless", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--virtual-time-budget=9000",
             "--force-prefers-reduced-motion", "--window-size=" + size,
             "--dump-dom", "file://" + path],
            timeout=120,
        )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    match = re.search(r'<pre id="%s">(.*?)</pre>' % marker, proc.stdout, re.S)
    if not match:
        raise AssertionError("no probe output at " + size + "\n" +
                             (proc.stderr or "")[-800:])
    return json.loads(htmllib.unescape(match.group(1)))


@unittest.skipUnless(BROWSER, "headless Chromium is required to render the panel")
class ToolsRenderedTests(unittest.TestCase):
    def _check_desktop(self, size: str, stub: str, live: bool) -> None:
        report = _run_page(PROBE_RENDER, size, stub, "toolscheck")
        expected_roles = _expected_roles()
        expected_recipes = _expected_recipes()
        role_names = [row["name"] for row in expected_roles]
        recipe_ids = [row["id"] for row in expected_recipes]
        areas = sorted({row["area"] for row in expected_recipes})
        self.assertEqual(report["errors"], [])
        self.assertIsNotNone(report["chip"], "Add Panel has no Tools chip")
        self.assertIn("Tools", report["chip"]["text"] + " " + report["chip"]["title"])
        self.assertTrue(report["shown"], "the Add Panel chip must reveal Tools")
        self.assertEqual(report["roleCount"], len(expected_roles))
        self.assertEqual(set(report["roleNames"]), set(role_names))
        self.assertEqual(report["recipeCount"], len(expected_recipes))
        self.assertEqual(set(report["recipeIds"]), set(recipe_ids))
        self.assertEqual(report["areaCount"], len(areas))
        self.assertEqual(report["countText"],
                         "%d roles · %d tools" % (len(expected_roles), len(expected_recipes)))
        self.assertGreaterEqual(report["rolesWithCore"], 1)
        self.assertEqual(report["rolesWithSecs"], len(expected_roles))
        self.assertEqual(report["rolesWithMd"], len(expected_roles))
        self.assertEqual(report["detailsOpen"], 0)
        self.assertTrue(report["themeTokens"],
                        "cards must follow the theme tokens for light/dark")
        self.assertLessEqual(report["panelOverflow"], 1, "panel scrolls sideways at " + size)
        self.assertEqual(report["docOverflow"], 0)
        self.assertIn("live from repo" if live else "bundled snapshot",
                      report["status"])
        # Search across roles + recipes: "godot" hits the two Godot sheets and
        # the Godot project template recipe.
        sheets = {row["name"]: (ROOT / row["sheet"]).read_text(encoding="utf-8").lower()
                  for row in expected_roles}
        expected_godot = [row["name"] for row in expected_roles
                          if "godot" in (row["name"] + " " + row["role"] + " " +
                                         row["type"] + " " + row["summary"]).lower()
                          or "godot" in sheets[row["name"]]]
        expected_godot_recipes = sorted(
            row["id"] for row in expected_recipes
            if "godot" in json.dumps(row, ensure_ascii=False).lower())
        self.assertEqual(sorted(report["godotRoles"]), sorted(expected_godot))
        self.assertEqual(sorted(report["godotRecipes"]), expected_godot_recipes)
        self.assertTrue(report["godotAllMatch"])
        self.assertGreaterEqual(report["godotOpen"], 1,
                                "a search hitting an extra sheet section opens it")
        self.assertEqual(report["noneTools"], "No tools match this search.")
        self.assertEqual(report["noneRoles"], "No roles match this search.")
        self.assertEqual(report["noneAll"], "No roles or tools match this search.")
        self.assertEqual(report["rolesMode"],
                         {"roles": len(expected_roles), "tools": 0})
        self.assertEqual(report["toolsMode"],
                         {"roles": 0, "tools": len(expected_recipes)})
        self.assertTrue(report["digestTool"])
        self.assertEqual(report["afterReset"], {
            "roles": len(expected_roles), "tools": len(expected_recipes),
            "q": "", "mode": "true", "status": report["status"],
            "overflow": report["afterReset"]["overflow"],
        })
        self.assertLessEqual(report["afterReset"]["overflow"], 1)

    def test_add_panel_tools_renders_live_inventory_at_1440x900(self) -> None:
        self._check_desktop("1440,900", _fetch_stub(_tools_payload()), live=True)

    def test_add_panel_tools_renders_live_inventory_at_1280x720(self) -> None:
        self._check_desktop("1280,720", _fetch_stub(_tools_payload()), live=True)

    def test_bundled_snapshot_renders_when_live_docs_are_unavailable(self) -> None:
        self._check_desktop("1280,720", _fetch_stub({}), live=False)

    def test_mobile_drive_shell_fits_600px(self) -> None:
        report = _run_page(PROBE_MOBILE, "600,900", _fetch_stub(_tools_payload()),
                           "toolsmobile")
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["mobile"])
        self.assertTrue(report["appShown"])
        self.assertTrue(report["hasTab"], "mobile shell lost its tab bar")
        self.assertIn("Home", report["tabText"])
        self.assertEqual(report["tabs"], ["home", "queue", "info", "waiting", "send"])
        self.assertTrue(report["page"])
        self.assertTrue(report["inView"])
        self.assertTrue(report["noHOverflow"])
        self.assertEqual(report["docOverflow"], 0)
        self.assertTrue(report["toolsHidden"])


if __name__ == "__main__":
    unittest.main()
