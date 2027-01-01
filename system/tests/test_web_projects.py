"""Project browser contract tests: discovery, path safety, rendering, auth.

Run with:  python3 -m pytest system/tests/test_web_projects.py -q
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import docs, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

README = """# Alpha

Plain **bold** and *italic* and `code`.

- one
- two
  - nested

```python
print("<x>")
```

| name | value |
|------|-------|
| a    | 1     |

[site](https://example.com) and [relative](docs/guide.md) and [bad](javascript:alert(1)).

<script>alert(1)</script>
"""


class ProjectBrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.project = self.home / "projects" / "alpha"
        (self.project / "docs").mkdir(parents=True)
        (self.project / "notes" / "deep").mkdir(parents=True)
        (self.project / "node_modules" / "pkg").mkdir(parents=True)
        (self.project / "runtime").mkdir()
        (self.project / "out").mkdir()
        (self.project / "worktrees" / "w").mkdir(parents=True)
        (self.project / "public" / "snap").mkdir(parents=True)
        (self.project / ".hidden").mkdir()
        (self.project / "deep" / "a" / "b" / "c" / "d").mkdir(parents=True)
        (self.home / "secret").mkdir()
        (self.home / "secret" / "escape.md").write_text("# secret", encoding="utf-8")

        (self.project / "README.md").write_text(README, encoding="utf-8")
        (self.project / "docs" / "guide.md").write_text("# Guide\n\ntext\n", encoding="utf-8")
        (self.project / "notes" / "deep" / "ok.md").write_text("# ok\n", encoding="utf-8")
        (self.project / "big.md").write_text("x" * 300_000, encoding="utf-8")
        (self.project / "binary.md").write_bytes(b"\xff\xfe\x00bad")
        (self.project / ".dot.md").write_text("hidden", encoding="utf-8")
        (self.project / ".hidden" / "secret.md").write_text("hidden", encoding="utf-8")
        (self.project / "node_modules" / "pkg" / "README.md").write_text("vendor", encoding="utf-8")
        (self.project / "runtime" / "out.md").write_text("runtime", encoding="utf-8")
        (self.project / "out" / "x.md").write_text("out", encoding="utf-8")
        (self.project / "worktrees" / "w" / "README.md").write_text("wt", encoding="utf-8")
        (self.project / "public" / "snap" / "README.md").write_text("snap", encoding="utf-8")
        (self.project / "deep" / "a" / "b" / "c" / "d" / "too-deep.md").write_text(
            "deep", encoding="utf-8"
        )
        (self.project / "link.md").symlink_to(self.project / "README.md")
        (self.project / "escape.md").symlink_to(self.home / "secret" / "escape.md")

        self.org_path = self.settings.org_config_path
        self.org_path.parent.mkdir(parents=True, exist_ok=True)
        self.org_path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief"}, "pm": {"role": "Lead"}},
                    "projects": {
                        "alpha": {"repo": "o/alpha", "path": "projects/alpha", "lead": "pm"},
                        "missing": {"repo": "o/missing", "path": "projects/nope"},
                        "nowhere": {"repo": "o/nowhere"},
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        self.org = Org.load(self.org_path)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def serve(self, token: str | None = None, *, lan: bool = False) -> str:
        env = {"AGENTS_WEB_TOKEN": token} if token else {}
        settings = Settings(home=self.home, file_env={}, env=env)
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str, token: str | None = None):
        request = Request(url, headers={"X-Agents-Token": token} if token else {})
        return self._opener.open(request, timeout=5)

    # -- rendering -------------------------------------------------------
    def test_markdown_renders_supported_blocks(self) -> None:
        rendered = docs.render_markdown(README)
        for marker in (
            "<h1>Alpha</h1>", "<strong>bold</strong>", "<em>italic</em>",
            "<code>code</code>", "<ul>", "<li>nested</li>",
            "<pre><code class=\"language-python\">", "&lt;x&gt;",
            "<table>", "<th>name</th>", "<td>a</td>",
            'href="https://example.com"',
        ):
            self.assertIn(marker, rendered)

    def test_markdown_never_emits_raw_html(self) -> None:
        rendered = docs.render_markdown(README)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        rendered = docs.render_markdown('<img src=x onerror="alert(1)">')
        self.assertNotIn("<img", rendered)
        self.assertIn('&lt;img src=x onerror="alert(1)"&gt;', rendered)

    def test_markdown_rejects_unsafe_link_schemes(self) -> None:
        rendered = docs.render_markdown("[bad](javascript:alert(1)) [ok](mailto:a@b.c)")
        self.assertNotIn("javascript:", rendered)
        self.assertIn('href="mailto:a@b.c"', rendered)
        rendered = docs.render_markdown("[rel](docs/guide.md)")
        self.assertNotIn("<a ", rendered)
        self.assertIn("rel</span>", rendered)

    # -- discovery -------------------------------------------------------
    def test_discovery_filters_and_caps(self) -> None:
        root = self.project.resolve()
        found = docs.discover_docs(root)
        self.assertEqual(found[0], "README.md")
        self.assertIn("docs/guide.md", found)
        self.assertIn("notes/deep/ok.md", found)
        for skipped in (
            ".dot.md", ".hidden/secret.md", "node_modules/pkg/README.md",
            "runtime/out.md", "out/x.md", "worktrees/w/README.md",
            "public/snap/README.md", "deep/a/b/c/d/too-deep.md",
            "link.md", "escape.md",
        ):
            self.assertNotIn(skipped, found)
        self.assertLessEqual(len(found), docs.MAX_DOCS_PER_PROJECT)

    def test_projects_payload_lists_configured_and_missing(self) -> None:
        payload = docs.projects_payload(self.home, self.org)
        entries = {entry["slug"]: entry for entry in payload["projects"]}
        self.assertEqual(set(entries), {"alpha", "missing", "nowhere"})
        self.assertTrue(entries["alpha"]["exists"])
        self.assertGreaterEqual(entries["alpha"]["doc_count"], 4)
        self.assertFalse(entries["missing"]["exists"])
        self.assertFalse(entries["nowhere"]["exists"])
        self.assertEqual(payload["limits"]["depth"], docs.MAX_DEPTH)

    # -- path safety -----------------------------------------------------
    def test_resolve_doc_rejects_traversal_and_symlinks(self) -> None:
        root = self.project.resolve()
        self.assertEqual(docs.resolve_doc(root, "docs/guide.md"), root / "docs/guide.md")
        for bad in (
            "../secret/escape.md",
            "docs/../../secret/escape.md",
            "/etc/passwd",
            "C:\\secret.md",
            ".dot.md",
            ".hidden/secret.md",
            "node_modules/pkg/README.md",
            "link.md",
            "escape.md",
        ):
            with self.subTest(path=bad), self.assertRaises(docs.DocError):
                docs.resolve_doc(root, bad)

    def test_resolve_doc_rejects_non_markdown_and_missing(self) -> None:
        root = self.project.resolve()
        for bad, status in (("docs", 400), ("docs/guide.txt", 400), ("nope.md", 404)):
            with self.subTest(path=bad):
                with self.assertRaises(docs.DocError) as caught:
                    docs.resolve_doc(root, bad)
                self.assertEqual(caught.exception.status, status)

    # -- endpoints -------------------------------------------------------
    def test_project_endpoints_happy_path(self) -> None:
        base = self.serve()
        listing = json.loads(self.get(base + "/api/projects").read())
        self.assertEqual(len(listing["projects"]), 3)
        doc = json.loads(
            self.get(base + "/api/project-doc?project=alpha&path=README.md").read()
        )
        self.assertEqual(doc["format"], "html")
        self.assertIn("<h1>Alpha</h1>", doc["html"])
        self.assertNotIn("<script>", doc["html"])
        text = json.loads(
            self.get(base + "/api/project-doc?project=alpha&path=big.md").read()
        )
        self.assertEqual(text["format"], "text")
        self.assertTrue(text["truncated"])
        binary = json.loads(
            self.get(base + "/api/project-doc?project=alpha&path=binary.md").read()
        )
        self.assertEqual(binary["format"], "text")

    def test_project_doc_rejects_bad_paths_with_4xx(self) -> None:
        base = self.serve()
        cases = (
            ("/api/project-doc?project=alpha&path=../secret/escape.md", 400),
            ("/api/project-doc?project=alpha&path=/etc/passwd", 400),
            ("/api/project-doc?project=alpha&path=escape.md", 400),
            ("/api/project-doc?project=alpha&path=nope.md", 404),
            ("/api/project-doc?project=unknown&path=README.md", 404),
            ("/api/project-doc?project=missing&path=README.md", 404),
            ("/api/project-doc?project=alpha", 400),
        )
        for url, status in cases:
            with self.subTest(url=url):
                with self.assertRaises(HTTPError) as caught:
                    self.get(base + url)
                self.assertEqual(caught.exception.code, status)

    def test_project_endpoints_require_the_panel_token(self) -> None:
        base = self.serve(token="secret-token", lan=True)
        for path in ("/api/projects", "/api/project-doc?project=alpha&path=README.md"):
            with self.subTest(path=path):
                with self.assertRaises(HTTPError) as caught:
                    self.get(base + path)
                self.assertEqual(caught.exception.code, 401)
                ok = self.get(base + path, token="secret-token")
                self.assertEqual(ok.status, 200)


class StaticProjectPanelTests(unittest.TestCase):
    """The panel shell: retired Projects panel and the header + Dashboard menu."""

    @classmethod
    def setUpClass(cls) -> None:
        root = Path(__file__).resolve().parents[1] / "agentsctl" / "static"
        cls.html = (root / "index.html").read_text(encoding="utf-8")
        cls.shell = (root / "panel" / "index.html").read_text(encoding="utf-8")
        cls.css = (root / "panel" / "panel.css").read_text(encoding="utf-8")
        cls.js = (root / "panel" / "panel-send-project.js").read_text(encoding="utf-8")

    def test_projects_panel_markup_and_registry_are_gone(self) -> None:
        for name, html in (("legacy", self.html), ("split", self.shell)):
            self.assertNotIn('id="projects-panel"', html, name)
            self.assertNotIn('data-panel="projects"', html, name)
            self.assertNotIn('class="panel-body project-browser"', html, name)
            for gone in ('id="projects-count"', 'id="pb-project"', 'id="pb-doc"',
                         'id="pb-doc-body"', 'id="pb-refresh"', 'id="pb-status"',
                         'id="pb-dash"', 'id="pb-dash-chip"', 'id="pb-dash-dests"',
                         'id="pb-dash-project"', 'id="pb-dash-hint"'):
                self.assertNotIn(gone, html, name)
        self.assertIn("const PANELS = [", self.html)
        panels = self.html.split("const PANELS = [", 1)[1].split("]", 1)[0]
        self.assertNotIn('"projects"', panels)
        for gone in ("initProjects();", "function initProjects(", "function loadProjects(",
                     "pbProjects", "pbClearDoc", "renderProjectPicker",
                     'projects: "w2"', "LEGACY_WORKSPACE_PANELS = {\n  w1: [\"inbox\", \"active\"],\n  w2: [\"projects\""):
            self.assertNotIn(gone, self.html, gone)

    def test_dashboard_control_sits_beside_add_box_in_the_header(self) -> None:
        for name, html in (("legacy", self.html), ("split", self.shell)):
            header = html[html.index("<header>"):html.index("</header>")]
            box = header.index('id="dock-add-box"')
            dash = header.index('id="dock-add-dashboard-btn"')
            self.assertLess(box, dash, name)
            button = header[dash:header.index("</button>", dash)]
            self.assertIn('class="box-add"', button, name)
            self.assertIn(">+ Dashboard", button, name)
            self.assertIn('aria-expanded="false"', button, name)
            self.assertIn('aria-controls="dock-dash-menu"', button, name)
            self.assertIn('aria-label="Add Dashboard"', button, name)
            self.assertNotIn("aria-haspopup", button, name)
            self.assertIn('id="dock-dash-menu"', header, name)
            self.assertIn('class="dash-menu"', header, name)
            self.assertIn('role="group"', header, name)
            self.assertIn('aria-label="Add a project dashboard"', header, name)
            self.assertIn('id="dock-dash-projects"', header, name)
            self.assertIn('id="dock-dash-dests"', header, name)
        gate = re.search(
            r"@media \(max-width: 900px\), \(pointer: coarse\) and "
            r"\(max-width: 1024px\) \{[^@]*?"
            r"#dock-workspaces, #dock-pull, #dock-add-box, #dock-add-dashboard "
            r"\{ display: none; \}", self.html)
        self.assertIsNotNone(gate)

    def test_dashboard_menu_loads_projects_with_shared_tokens(self) -> None:
        self.assertIn('api("/api/projects")', self.js)
        for fn in ("function refreshDashProjects(", "function renderDashProjects(",
                   "function dashProjectButton(", "function toggleDashMenu(",
                   "function activateDashProject(", "function dashMenuOpen(",
                   "function setDashMenuOpen("):
            self.assertIn(fn, self.html, fn)
        for token in ("var(--panel)", "var(--panel-2)", "var(--line)", "var(--accent)",
                      "var(--mono)", "var(--dim)", "var(--bad)"):
            self.assertIn(token, self.html)
        self.assertIn("@media (max-width: 600px)", self.html)
        self.assertIn("#dock-dash-menu {", self.css)
        self.assertIn(".dash-proj {", self.css)
        self.assertIn(".dash-dests button, .pd-head-actions button", self.css)
        self.assertNotIn(".pb-dash-chip", self.css)
        self.assertNotIn(".project-browser", self.css)

    def test_menu_close_behavior_matches_the_add_panel_disclosure(self) -> None:
        init = self._block("function initProjectDashboards",
                           "// --8<-- end project-dashboard:panel")
        # Only the button, Escape and an outside click close the menu.
        self.assertIn('button.addEventListener("click"', init)
        self.assertIn('document.addEventListener("click"', init)
        self.assertIn("host.contains(ev.target)", init)
        self.assertIn('ev.key !== "Escape"', init)
        self.assertIn("setDashMenuOpen(false)", init)
        # A drag/drop keeps the menu open, like Add Panel.
        drop = init[init.index('left.addEventListener("drop"'):]
        drop = drop[:drop.index('if (typeof document !== "undefined"')]
        self.assertIn("spawnProjectDashboardByDrag", drop)
        self.assertNotIn("setDashMenuOpen(false)", drop)

    def test_dropdowns_share_one_class_and_stack_vertically(self) -> None:
        selects = re.findall(r"<select\b[^>]*>", self.html)
        self.assertGreaterEqual(len(selects), 5)
        for tag in selects:
            class_attr = re.search(r'class="([^"]*)"', tag)
            self.assertIsNotNone(class_attr, tag)
            self.assertIn("select-ctl", class_attr.group(1).split(), tag)
        self.assertEqual(
            len(re.findall(r'class="[^"]*\bselect-ctl\b[^"]*"', self.html)), len(selects)
        )
        self.assertIn(".composer input, .composer textarea, .select-ctl {", self.html)
        self.assertNotIn(".pb-controls select", self.html)
        self.assertNotIn(".pb-controls {", self.html)
        self.assertNotIn(".composer select", self.html)

    def test_dashboard_docs_render_safely_without_raw_trust(self) -> None:
        self.assertIn("docBody.innerHTML = data.html || \"\";", self.js)
        self.assertIn('pre.textContent = data.content || "";', self.js)
        self.assertIn('btn.textContent = missing ? slug + " (missing)" : slug;', self.js)
        self.assertIn("note.textContent = text;", self.js)
        self.assertNotIn("innerHTML = path", self.html)
        self.assertNotIn("function pbClearDoc(", self.html)

    def _block(self, start: str, end: str) -> str:
        a = self.html.index(start)
        b = self.html.index(end, a)
        return self.html[a:b]


class ProjectDashboardTests(unittest.TestCase):
    """Dynamic per-project dock dashboards: spawner, lifecycle and rendering."""

    @classmethod
    def setUpClass(cls) -> None:
        root = Path(__file__).resolve().parents[1] / "agentsctl" / "static"
        cls.html = (root / "index.html").read_text(encoding="utf-8")
        cls.shell = (root / "panel" / "index.html").read_text(encoding="utf-8")
        cls.css = (root / "panel" / "panel.css").read_text(encoding="utf-8")
        cls.js = (root / "panel" / "panel-send-project.js").read_text(encoding="utf-8")
        cls.node = shutil.which("node")

    def _block(self, start: str, end: str) -> str:
        a = self.html.index(start)
        b = self.html.index(end, a)
        return self.html[a:b]

    def _run(self, js: str) -> dict:
        if not self.node:
            self.skipTest("node is required for the project dashboard checks")
        proc = subprocess.run([self.node, "-"], input=js, capture_output=True,
                              text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr or proc.stdout)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_spawner_markup_is_draggable_keyboard_and_mobile_reachable(self) -> None:
        for name, html in (("legacy", self.html), ("split", self.shell)):
            self.assertIn('id="dock-add-dashboard-btn"', html, name)
            self.assertIn(">+ Dashboard", html, name)
            self.assertIn('aria-controls="dock-dash-menu"', html, name)
            self.assertIn('id="dock-dash-menu"', html, name)
            self.assertIn('id="dock-dash-projects"', html, name)
            self.assertIn('id="dock-dash-dests"', html, name)
            self.assertIn('role="group"', html, name)
            self.assertIn('id="ms-panels-btn"', html, name)
            self.assertIn('id="mobile-drive-back"', html, name)
        for rule in ("#dock-add-dashboard {", "#dock-dash-menu {",
                     ".dash-proj {", ".dash-dests {",
                     ".project-dashboard .panel-head", ".pd-body {", ".pd-section {",
                     ".pd-doc-controls {", ".pd-tile {",
                     "body.mobile-drive.mobile-tabs-open > main {",
                     "#mapp .ms-panels-btn {"):
            self.assertIn(rule, self.css)
        # Every colour comes from a theme token, never a hard-coded palette.
        start = self.css.index("/* ---- Project dashboards:")
        end = self.css.index("/* ---- Help:", start) if "/* ---- Help:" in self.css[start:] else len(self.css)
        block = self.css[start:end]
        self.assertNotIn("background: #", block)

    def test_dashboard_source_uses_project_scoped_reads_and_escaped_render(self) -> None:
        for literal in (
                '"/api/projects"',
                '"/api/projects/services?project="',
                '"/api/projects/plans?project="',
                '"/api/project-doc?project="',
                '"/api/prs?project="',
                '"/api/metrics?days="',
                '"/api/messages?state="',
                "PROJECT_SERVICES_ACTION_API",
                "PROJECT_PLANS_STATE_API"):
            self.assertIn(literal, self.js, literal)
        self.assertIn('const PROJECT_DASH_PREFIX = "project-dash:";', self.js)
        self.assertIn("function discoverProjectDashIds(raw)", self.js)
        self.assertIn("docBody.innerHTML = data.html || \"\";", self.js)
        self.assertIn("escHtml(subject)", self.js)
        self.assertIn("escHtml(confirm.action)", self.js)
        self.assertIn("data-pd-confirm", self.js)
        self.assertIn("data-pd-history", self.js)
        self.assertIn("data-pd-follow", self.js)
        self.assertIn("data-pd-plan-id", self.js)
        self.assertIn("data-pd-plan-doc", self.js)
        self.assertIn("data-pd-active-plan", self.js)
        self.assertIn("projectDashPlansHtml(slug, s)", self.js)
        self.assertIn("projectDashActivePlanHtml(s)", self.js)
        # A dynamic id is never inserted raw into an HTML selector/attribute.
        self.assertIn('data-panel="\' + id + \'"', self.html)

    def test_spawner_and_dashboard_lifecycle_is_unique_and_removal_is_clean(self) -> None:
        pure = self._block("// --8<-- project-dashboard:dock",
                           "// --8<-- end project-dashboard:dock")
        state = self._block("const PANELS =", "// --8<-- end dock-state")
        spawn = self._block("// --8<-- project-dashboard:spawn",
                            "// --8<-- end project-dashboard:spawn")
        prelude = """
const __store = {};
const localStorage = {
  getItem: (k) => (k in __store ? __store[k] : null),
  setItem: (k, v) => { __store[k] = String(v); },
  removeItem: (k) => { delete __store[k]; },
};
function $(sel) { return null; }
const created = [];
const focused = [];
const loaded = [];
function ensureProjectDashPanel(id) { if (created.indexOf(id) < 0) created.push(id); return null; }
function panelEl(id) {
  const idx = created.indexOf(id);
  if (idx < 0) return null;
  return { dataset: {}, parentNode: { removeChild() { created.splice(idx, 1); } } };
}
function loadProjectDashboard(slug, opts) { loaded.push([slug, !!(opts && opts.force)]); }
function updateProjectDashControl(slug) {}
function refreshMobileShell() {}
function setWorkspace(ws) {
  dock.workspace = ws;
  dock.hidden = dock.hiddenWs[ws] = dock.hiddenWs[ws] || {};
}
function selectDockPanel(id) {
  if (!isDockPanelId(id)) return false;
  dock.selected = id;
  return true;
}
var projectDashSpawnSlug = "";
"""
        body = r"""
let saved = 0;
let applied = 0;
saveDock = function () { saved += 1; };
applyDock = function () { applied += 1; };
const out = {};
dock.workspace = "w1";
dock.order = PANELS.slice();
dock.placement = normalisePlacement({});
dock.boxes = ["box1", "box2"];
dock.boxPlacement = { box1: "w1", box2: "w1" };
dock.boxWidth = { box1: "flex", box2: "flex" };
dock.boxParent = {};
dock.hiddenWs = { w1: {}, w2: {}, w3: {}, w4: {} };
dock.hidden = {};
const id = spawnProjectDashboard("agents");
out.first = {
  id: id,
  valid: isProjectDashId(id),
  inOrder: dock.order.indexOf(id) >= 0,
  placement: dock.placement[id],
  box: dock.boxParent[id],
  ids: projectDashPanelIds().slice(),
  created: created.slice(),
  loaded: loaded.slice(),
  saved: saved,
};
out.respawnId = spawnProjectDashboard("agents", { boxId: "box2" });
out.respawn = {
  count: projectDashPanelIds().length,
  orderCount: dock.order.filter((x) => x === id).length,
  selected: dock.selected,
  box: dock.boxParent[id],
  loadedCount: loaded.length,
  saved: saved,
};
const snake = spawnProjectDashboard("snake", { boxId: "box1" });
out.second = {
  id: snake,
  count: projectDashPanelIds().length,
  order: dock.order.slice(-2),
};
dock.hiddenWs.w1[id] = true;
dock.hidden[id] = true;
spawnProjectDashboard("agents");
out.revealedHidden = !dock.hiddenWs.w1[id] && !dock.hidden[id];
out.removed = removeProjectDashboard("snake");
out.afterRemove = {
  ids: projectDashPanelIds().slice(),
  inOrder: dock.order.indexOf(snake) >= 0,
  inPlacement: Object.prototype.hasOwnProperty.call(dock.placement, snake),
  inBox: Object.prototype.hasOwnProperty.call(dock.boxParent, snake),
  created: created.indexOf(snake) >= 0,
};
out.invalid = spawnProjectDashboard("bad slug");
// Pending spawner drag: a valid box creates, an invalid box is a no-op.
const pendingId = projectDashId("lunar-lander");
dashSpawnDragId = pendingId;
out.invalidBoxDrop = movePanelIntoBox(pendingId, "box99");
out.invalidBoxCreated = projectDashPanelIds().indexOf(pendingId) >= 0;
dashSpawnDragId = pendingId;
out.validBoxDrop = movePanelIntoBox(pendingId, "box1");
out.validBoxCreated = projectDashPanelIds().indexOf(pendingId) >= 0 &&
  dock.boxParent[pendingId] === "box1" && dock.placement[pendingId] === "w1";
out.afterDragFlag = dashSpawnDragId;
// loadDock tolerates dynamic ids and drops the retired static id.
__store["agents.dock.v1"] = JSON.stringify({
  rev: 8, workspace: "w2",
  order: ["projects", "project-dash:agents", "result"],
  placement: { projects: "w1", "project-dash:agents": "w2" },
  boxes: ["box7"], boxPlacement: { box7: "w2" },
  boxParent: { "project-dash:agents": "box7" },
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },
});
saveDock = function () {};
loadDock();
out.load = {
  orderHas: dock.order.indexOf("project-dash:agents") >= 0,
  orderHasProjects: dock.order.indexOf("projects") >= 0,
  placementHasProjects: Object.prototype.hasOwnProperty.call(dock.placement, "projects"),
  boxParentHasProjects: Object.prototype.hasOwnProperty.call(dock.boxParent, "projects"),
  staticCount: PANELS.filter((p) => dock.order.indexOf(p) >= 0).length,
  placement: dock.placement["project-dash:agents"],
  boxParent: dock.boxParent["project-dash:agents"],
  ids: projectDashPanelIds().slice(),
  retiredDropped: dock.order.indexOf("result") < 0,
};
const raw = { order: ["project-dash:bad slug"], placement: { "project-dash:agents": "w3",
  "project-dash:bad slug": "w1" }, hiddenWs: { w1: { "project-dash:agents": true } } };
DOCK_PROJECT_DASHES = discoverProjectDashIds(raw);
out.normalise = {
  ids: projectDashPanelIds().slice(),
  placement: normalisePlacement(raw.placement)["project-dash:agents"],
  hidden: normaliseHidden(raw.hiddenWs.w1)["project-dash:agents"],
  parent: normaliseBoxParents({ "project-dash:agents": "box7" }, ["box7"])["project-dash:agents"],
  bad: normaliseBoxParents({ "project-dash:bad slug": "box7" }, ["box7"])["project-dash:bad slug"] || null,
};
console.log(JSON.stringify(out));
"""
        report = self._run(prelude + "\n" + pure + "\n" + state + "\n" + spawn + "\n" + body)
        self.assertEqual(report["first"]["id"], "project-dash:agents")
        self.assertTrue(report["first"]["valid"])
        self.assertTrue(report["first"]["inOrder"])
        self.assertEqual(report["first"]["placement"], "w1")
        self.assertEqual(report["first"]["box"], "box1")
        self.assertEqual(report["first"]["ids"], ["project-dash:agents"])
        self.assertEqual(report["first"]["created"], ["project-dash:agents"])
        self.assertTrue(report["respawnId"] == report["first"]["id"])
        self.assertEqual(report["respawn"]["count"], 1)
        self.assertEqual(report["respawn"]["orderCount"], 1)
        self.assertEqual(report["respawn"]["selected"], "project-dash:agents")
        self.assertEqual(report["respawn"]["box"], "box1")
        self.assertEqual(report["respawn"]["loadedCount"], 2)
        self.assertEqual(report["second"]["id"], "project-dash:snake")
        self.assertEqual(report["second"]["count"], 2)
        self.assertEqual(report["second"]["order"], ["project-dash:agents", "project-dash:snake"])
        self.assertTrue(report["revealedHidden"])
        self.assertTrue(report["removed"])
        self.assertEqual(report["afterRemove"]["ids"], ["project-dash:agents"])
        for key in ("inOrder", "inPlacement", "inBox", "created"):
            self.assertFalse(report["afterRemove"][key], key)
        self.assertEqual(report["invalid"], "")
        self.assertFalse(report["invalidBoxDrop"])
        self.assertFalse(report["invalidBoxCreated"])
        self.assertTrue(report["validBoxDrop"])
        self.assertTrue(report["validBoxCreated"])
        self.assertIsNone(report["afterDragFlag"])
        self.assertTrue(report["load"]["orderHas"])
        self.assertFalse(report["load"]["orderHasProjects"])
        self.assertFalse(report["load"]["placementHasProjects"])
        self.assertFalse(report["load"]["boxParentHasProjects"])
        self.assertEqual(report["load"]["staticCount"], len(
            ["follow", "agents", "queue", "backlog", "active", "inbox", "outbox",
             "artifacts", "prs", "metrics", "history", "logs", "notes",
             "providers", "tools", "project-services", "routines"]))
        self.assertEqual(report["load"]["placement"], "w2")
        self.assertEqual(report["load"]["boxParent"], "box7")
        self.assertIn("project-dash:agents", report["load"]["ids"])
        self.assertTrue(report["load"]["retiredDropped"])
        self.assertEqual(report["normalise"]["ids"], ["project-dash:agents"])
        self.assertEqual(report["normalise"]["placement"], "w3")
        self.assertTrue(report["normalise"]["hidden"])
        self.assertEqual(report["normalise"]["parent"], "box7")
        self.assertIsNone(report["normalise"]["bad"])

    def test_plus_dashboard_menu_lists_projects_and_opens_the_destination_chooser(self) -> None:
        dock = self._block("// --8<-- project-dashboard:dock",
                           "// --8<-- end project-dashboard:dock")
        spawn = self._block("// --8<-- project-dashboard:spawn",
                            "// --8<-- end project-dashboard:spawn")
        menu = self._block("// --8<-- project-dashboard:menu",
                           "// --8<-- end project-dashboard:menu")
        prelude = r"""
const WORKSPACES = ["w1", "w2", "w3", "w4"];
const WORKSPACE_PANELS = [];
const dock = { workspace: "w1", order: [], placement: {}, boxes: ["box1"],
  boxPlacement: { box1: "w1" }, boxParent: {}, hidden: {},
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} } };
function workspaceById(id) { return WORKSPACES.indexOf(id) >= 0 ? id : "w1"; }
function workspaceLabel(id) { return String(WORKSPACES.indexOf(id) + 1); }
function workspaceBoxes(ws) { return ws === "w2" ? [] : ["box1"]; }
function boxTitleSpoken(id) { return "Box 1"; }
function panelEl() { return null; }
function ensureProjectDashPanel() {}
function loadProjectDashboard() {}
function refreshMobileShell() {}
function saveDock() {}
function applyDock() {}
function setWorkspace() {}
function selectDockPanel() { return true; }
const dragCalls = [];
const spawned = [];
const revealed = [];
const focused = [];
function startChipDrag(ev, id, chip) { dragCalls.push([id, !!chip]); }
function endChipDrag() {}
function makeEl(tag) {
  let html = "";
  const el = { tag: tag, attrs: {}, dataset: {}, children: [], listeners: {},
    hidden: true, textContent: "", className: "", disabled: false,
    draggable: false,
    classList: { add(c) { el.className = (el.className ? el.className + " " : "") + c; } },
    setAttribute(k, v) { el.attrs[k] = String(v); },
    getAttribute(k) { return el.attrs[k] == null ? null : el.attrs[k]; },
    addEventListener(t, fn) { el.listeners[t] = fn; },
    appendChild(c) { el.children.push(c); return c; },
    querySelectorAll(sel) {
      if (sel === ".dash-proj") return el.children.filter(
        (c) => String(c.className).split(" ").indexOf("dash-proj") >= 0);
      return [];
    },
    querySelector(sel) {
      if (sel === ".dash-dest") return el.children.filter(
        (c) => String(c.className).split(" ").indexOf("dash-dest") >= 0)[0] || null;
      return null;
    },
    focus() { focused.push(el); },
    contains(t) { return el === t || el.children.indexOf(t) >= 0; },
  };
  Object.defineProperty(el, "innerHTML", {
    get() { return html; },
    set(v) { html = String(v); if (!html) el.children.length = 0; },
  });
  return el;
}
const hosts = {
  "#dock-dash-menu": makeEl("div"),
  "#dock-add-dashboard-btn": makeEl("button"),
  "#dock-dash-projects": makeEl("div"),
  "#dock-dash-dests": makeEl("div"),
  "#dock-add-dashboard": makeEl("div"),
};
hosts["#dock-dash-menu"].hidden = true;
hosts["#dock-dash-dests"].hidden = true;
function $(sel) { return hosts[sel] || null; }
const document = { createElement: makeEl, addEventListener() {} };
function api(path) {
  if (path !== "/api/projects") throw new Error("unexpected path " + path);
  return Promise.resolve({ projects: [
    { slug: "alpha", exists: true, doc_count: 2 },
    { slug: "billing", exists: true, doc_count: 1 },
    { slug: "missing", exists: false, doc_count: 0 },
  ] });
}
var projectDashSpawnSlug = "";
"""
        body = r"""
(async () => {
  const menuEl = hosts["#dock-dash-menu"];
  const button = hosts["#dock-add-dashboard-btn"];
  const projects = hosts["#dock-dash-projects"];
  const dests = hosts["#dock-dash-dests"];
  spawnProjectDashboard = function (slug, opts) { spawned.push([slug, opts]); return "project-dash:" + slug; };
  revealProjectDashboard = function (slug, opts) {
    revealed.push([slug, !!(opts && opts.focus)]); return true;
  };
  setDashMenuOpen(true);
  await refreshDashProjects();
  const out = { open: { hidden: menuEl.hidden, expanded: button.attrs["aria-expanded"] } };
  out.projects = {
    labels: projects.children.map((c) => c.textContent),
    draggable: projects.children.map((c) => c.draggable),
    disabled: projects.children.map((c) => c.disabled),
    listeners: projects.children.map((c) => Object.keys(c.listeners)),
  };
  projects.children[0].listeners.dragstart({ dataTransfer: {} });
  out.drag = { calls: dragCalls.slice(), spawnId: dashSpawnDragId };
  dashSpawnDragId = null;
  projects.children[0].listeners.click();
  out.chooser = {
    slug: projectDashChooserSlug, hidden: dests.hidden,
    labels: dests.children.map((c) => c.textContent),
    expanded: projects.children[0].attrs["aria-expanded"],
    controls: projects.children[0].attrs["aria-controls"],
    focused: focused.length,
  };
  dests.children[1].onclick();
  out.afterDest = {
    spawned: spawned.slice(), menuHidden: menuEl.hidden,
    expanded: button.attrs["aria-expanded"], chooser: projectDashChooserSlug,
  };
  setDashMenuOpen(false);
  dock.order.push("project-dash:beta");
  activateDashProject("beta");
  out.existing = {
    revealed: revealed.slice(), menuHidden: menuEl.hidden,
    expanded: button.attrs["aria-expanded"],
  };
  console.log(JSON.stringify(out));
  process.exit(0);
})().catch((err) => { console.error(err && err.stack || err); process.exit(1); });
"""
        report = self._run(prelude + "\n" + dock + "\n" + spawn + "\n" + menu + "\n" + body)
        self.assertEqual(report["open"], {"hidden": False, "expanded": "true"})
        self.assertEqual(report["projects"]["labels"], ["alpha", "billing", "missing (missing)"])
        self.assertEqual(report["projects"]["draggable"], [True, True, False])
        self.assertEqual(report["projects"]["disabled"], [False, False, True])
        self.assertIn("dragstart", report["projects"]["listeners"][0])
        self.assertIn("click", report["projects"]["listeners"][0])
        self.assertIn("keydown", report["projects"]["listeners"][0])
        self.assertEqual(report["drag"]["calls"], [["project-dash:alpha", True]])
        self.assertEqual(report["drag"]["spawnId"], "project-dash:alpha")
        self.assertEqual(report["chooser"]["slug"], "alpha")
        self.assertFalse(report["chooser"]["hidden"])
        self.assertEqual(report["chooser"]["labels"][0], "Open alpha dashboard in")
        self.assertTrue(any("Box 1" in label for label in report["chooser"]["labels"]))
        self.assertIn("Cancel", report["chooser"]["labels"])
        self.assertEqual(report["chooser"]["expanded"], "true")
        self.assertEqual(report["chooser"]["controls"], "dock-dash-dests")
        self.assertGreaterEqual(report["chooser"]["focused"], 1)
        self.assertEqual(report["afterDest"]["spawned"],
                         [["alpha", {"boxId": "box1"}]])
        self.assertTrue(report["afterDest"]["menuHidden"])
        self.assertEqual(report["afterDest"]["expanded"], "false")
        self.assertEqual(report["afterDest"]["chooser"], "")
        self.assertEqual(report["existing"]["revealed"], [["beta", True]])
        self.assertTrue(report["existing"]["menuHidden"])
        self.assertEqual(report["existing"]["expanded"], "false")

    def test_stored_payload_with_projects_purges_cleanly(self) -> None:
        pure = self._block("// --8<-- project-dashboard:dock",
                           "// --8<-- end project-dashboard:dock")
        state = self._block("const PANELS =", "// --8<-- end dock-state")
        prelude = r"""
const __store = {};
const localStorage = {
  getItem: (k) => (k in __store ? __store[k] : null),
  setItem: (k, v) => { __store[k] = String(v); },
  removeItem: (k) => { delete __store[k]; },
};
function $() { return null; }
function applyDefaultBoxes() { return false; }
"""
        body = r"""
__store["agents.dock.v1"] = JSON.stringify({
  rev: 8, workspace: "w2", selected: "projects",
  order: ["projects", "inbox", "project-dash:agents", "result"],
  placement: { projects: "w1", inbox: "w1", "project-dash:agents": "w2" },
  boxes: ["box7", "box8"],
  boxPlacement: { box7: "w2", box8: "w1" },
  boxParent: { "project-dash:agents": "box7", projects: "box8" },
  hidden: { projects: true },
  hiddenWs: { w1: { projects: true }, w2: { projects: true }, w3: {}, w4: {} },
});
loadDock();
const saved = JSON.parse(__store["agents.dock.v1"]);
console.log(JSON.stringify({
  order: dock.order,
  boxes: dock.boxes,
  placement: Object.keys(dock.placement).sort(),
  boxParent: Object.keys(dock.boxParent).sort(),
  hiddenWsW1: Object.keys(dock.hiddenWs.w1),
  hiddenWsW2: Object.keys(dock.hiddenWs.w2),
  selected: dock.selected,
  savedOrder: saved.order,
  savedBoxes: saved.boxes,
  savedBoxParent: Object.keys(saved.boxParent || {}).sort(),
  savedSelected: saved.selected,
}));
"""
        report = self._run(prelude + "\n" + pure + "\n" + state + "\n" + body)
        self.assertEqual(report["order"].index("projects") if "projects" in report["order"] else -1, -1)
        self.assertEqual(report["order"].index("result") if "result" in report["order"] else -1, -1)
        self.assertIn("project-dash:agents", report["order"])
        self.assertIn("inbox", report["order"])
        self.assertEqual(report["boxes"], ["box7"])
        self.assertNotIn("projects", report["placement"])
        self.assertIn("project-dash:agents", report["placement"])
        self.assertIn("inbox", report["placement"])
        self.assertEqual(report["boxParent"], ["project-dash:agents"])
        self.assertEqual(report["hiddenWsW1"], [])
        self.assertEqual(report["hiddenWsW2"], [])
        self.assertEqual(report["selected"], "")
        self.assertNotIn("projects", report["savedOrder"])
        self.assertEqual(report["savedBoxes"], ["box7"])
        self.assertEqual(report["savedBoxParent"], ["project-dash:agents"])
        self.assertEqual(report["savedSelected"], "")

    def test_dashboard_body_escapes_project_data_and_keeps_boundaries(self) -> None:
        panel = self._block("// --8<-- project-dashboard:panel",
                            "// --8<-- end project-dashboard:panel")
        prelude = r"""
function escHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);
}
const state = {};
const document = { createElement: () => ({ style: {}, setAttribute() {},
  appendChild() {}, classList: { add() {} } }) };
const PROJECT_SERVICE_ACTIONS = ["start", "stop", "restart"];
const PROJECT_SERVICE_STATUS = ["active", "failed", "inactive", "unknown"];
function projectServicesInstalledServices(p) { return p.services || []; }
function projectServicesControllable(p) { return p.controllable === true; }
function projectServicesKey(p, s) { return p.slug + "/" + s.id; }
function projectServicesStatus(s) { return s.status || "unknown"; }
function projectServicesCanAct(p, s) { return p.controllable === true && s.controllable !== false; }
function metricsProjectRows() { return [{ name: "agents", total: 13000, input: 8000,
  output: 5000, cacheRead: 3000, runs: 12, completed: 10, failed: 2, tasks: 4,
  estUsd: 1.2345 }]; }
function metricsTaskRows() { return [{ name: "Task <b>one</b>", agent: "ops",
  total: 900, runs: 2, project: "agents", duration: { timed: true, p50: 10 } }]; }
function formatUsd(v) { return "$" + Number(v).toFixed(4); }
function formatDuration(v) { return String(v) + "s"; }
function prSafeUrl(u) { return /^https?:\/\//.test(String(u || "")) ? String(u) : ""; }
function prStateName(s) { return String(s || "open"); }
function prAgeLabel(h) { return String(h) + "h"; }
"""
        body = r"""
const now = new Date().toISOString();
const svc = { id: "web", label: "Web <img src=x>", unit: "agents-web.service",
              status: "active", load_state: "loaded", controllable: true };
const s = {
  loadedAt: Date.now(), loading: false,
  project: { slug: "agents", repo: "Qwarkster/<agents>", lead: "pm", site: "home",
             scope: "deliverable", path: "/tmp/<checkout>", exists: true,
             docs: ["README.md", "docs/<script>x</script>.md"] },
  running: [{ id: "m1", subject: "Run <img src=x onerror=alert(1)>",
              recipient: "ops", state: "running", run_started_at: now }],
  queued: [{ id: "m2", subject: "Queue <b>it</b>", recipient: "main",
             state: "queued", created_at: now }],
  waiting: [{ id: "m3", subject: "Wait <script>x</script>", state: "dead",
              recipient: "main", created_at: now }],
  recent: [{ id: "m4", subject: "Done & <em>done</em>", state: "done",
             recipient: "ops", updated_at: now }],
  runningError: "", queuedError: "", waitingError: "", recentError: "",
  metrics: {}, metricsDays: 7, metricsError: "",
  services: { slug: "agents", label: "Agents <b>", controllable: true, services: [svc] },
  servicesError: "", servicesBusy: {}, servicesConfirm: null,
  servicesResults: {}, servicesActionError: {},
  plans: [{ id: "agents:docs/PLAN.md", project: "agents", path: "docs/PLAN.md",
            title: "Active <img src=x plan>", state: "active", active: true,
            exists: true }],
  plansError: "", plansBusy: {}, plansActionError: {}, plansNotice: "",
  prs: { project: "agents", open: [{ number: 7, title: "PR <svg onload=1>",
          url: "javascript:alert(1)", author: "x", age_hours: 2, state: "open" }] },
  prsError: "", docPath: "README.md", docData: null, docLoading: false, docError: "",
};
const clean = projectDashBodyHtml("agents", s);
s.servicesConfirm = { key: "agents/web", action: "stop", service: "web",
                      unit: "agents-web.service", label: "Web <img src=x>" };
const confirm = projectDashBodyHtml("agents", s);
console.log(JSON.stringify({ clean, confirm }));
"""
        report = self._run(prelude + "\n" + panel + "\n" + body)
        clean = report["clean"]
        for raw in ("<img", "<script", "<svg", "<em>"):
            self.assertNotIn(raw, clean)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", clean)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", clean)
        self.assertIn("Qwarkster/&lt;agents&gt;", clean)
        # The active plan shows in the identity summary, escaped like any other value.
        self.assertIn('data-pd-active-plan="1"', clean)
        self.assertIn("Active &lt;img src=x plan&gt;", clean)
        self.assertIn('data-pd-plan-doc="docs/PLAN.md"', clean)
        self.assertIn("/tmp/&lt;checkout&gt;", clean)
        self.assertIn("Done &amp; &lt;em&gt;done&lt;/em&gt;", clean)
        # A javascript: PR URL is not linked; the title is still escaped.
        self.assertNotIn("javascript:alert", clean)
        self.assertIn("#7 PR &lt;svg onload=1&gt;", clean)
        for section in ("Project identity", "Project tasks", "Waiting on you",
                        "Project docs", "Project metrics", "Project services",
                        "Open pull requests", "Recent activity"):
            self.assertIn('aria-label="' + section + '"', clean)
        self.assertIn('data-pd-remove="agents"', clean)
        self.assertIn('data-pd-service-action="restart"', clean)
        self.assertIn('data-pd-confirm-row="agents/web"', report["confirm"])
        self.assertIn("Confirm stop for agents \u00b7 Web &lt;img src=x&gt;?", report["confirm"])


if __name__ == "__main__":
    unittest.main()
