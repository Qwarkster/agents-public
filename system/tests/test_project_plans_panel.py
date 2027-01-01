"""Project dashboard Plans section: render, toggle, doc open and parity.

The panel reads the ops contract (PR #1851):

  GET  /api/projects/plans?project=<slug>
       -> {updated_at, project?, plans: [{id, project, path, title, state,
           active, discovered, registered, exists, site, updated_at,
           updated_by}], counts: {active, inactive, ignored}}
  POST /api/projects/plans/state
       {plan: "<project>:<path>", state: "active"|"inactive"|"ignored"}
       -> {ok: true, plan: {...}, previous_state, updated_at}

The dashboard renders the project's plans with a status pill, opens a plan doc
in the existing Docs viewer, and toggles active/inactive through the API with a
busy state that never mutates the list optimistically. These tests boot the
real ``project-dashboard:panel`` block in Node and assert on rendered markup,
requests, error paths, and split-panel vs legacy parity.

Run with::

    python3 -m unittest system.tests.test_project_plans_panel -v
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "agentsctl" / "static"
INDEX = ROOT / "index.html"
PANEL = ROOT / "panel"
JS = PANEL / "panel-send-project.js"
CSS = PANEL / "panel.css"
SHELL = PANEL / "index.html"
NODE = shutil.which("node")

PANEL_START = "// --8<-- project-dashboard:panel"
PANEL_END = "// --8<-- end project-dashboard:panel"


def _block(source: str, start: str, end: str) -> str:
    at = source.index(start)
    return source[at:source.index(end, at)]


PRELUDE = r"""
function escHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);
}
function projectDashSlug(value) {
  const slug = typeof value === "string" ? value.trim() : "";
  return /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(slug) ? slug : "";
}
function projectDashEl() { return null; }
const getCalls = [];
const postCalls = [];
const events = [];
let getHandler = (path) => { throw new Error("unexpected GET " + path); };
let postHandler = (path, body) => { throw new Error("unexpected POST " + path); };
async function api(path, opts) {
  getCalls.push(path);
  events.push("GET " + path);
  return JSON.parse(JSON.stringify(getHandler(path, opts)));
}
async function post(path, body) {
  postCalls.push({ path, body: JSON.parse(JSON.stringify(body)) });
  events.push("POST " + path);
  return postHandler(path, body);
}
function projectServicesInstalledServices(p) { return p.services || []; }
function projectServicesControllable(p) { return p.controllable === true; }
function projectServicesKey(p, s) { return p.slug + "/" + s.id; }
function projectServicesStatus(s) { return s.status || "unknown"; }
function projectServicesCanAct(p, s) { return p.controllable === true && s.controllable !== false; }
function metricsProjectRows() { return []; }
function metricsTaskRows() { return []; }
function prSafeUrl(u) { return String(u || ""); }
function prStateName(s) { return String(s || "open"); }
function prAgeLabel(h) { return String(h) + "h"; }
"""

OVERRIS = r"""
const renders = [];
renderProjectDashboard = function(slug) {
  const clean = projectDashSlug(slug);
  const s = projectDashStateFor(clean);
  renders.push(projectDashBodyHtml(clean, s));
};
"""


class ProjectPlansParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.legacy = INDEX.read_text(encoding="utf-8")
        cls.shell = SHELL.read_text(encoding="utf-8")
        cls.css = CSS.read_text(encoding="utf-8")
        cls.js = JS.read_text(encoding="utf-8")
        cls.legacy_panel = _block(cls.legacy, PANEL_START, PANEL_END)
        cls.split_panel = _block(cls.js, PANEL_START, PANEL_END)

    def test_split_and_legacy_carry_the_same_plans_panel_block(self) -> None:
        self.assertEqual(self.legacy_panel, self.split_panel)
        for needle in (
            '"/api/projects/plans?project="',
            'PROJECT_PLANS_STATE_API = "/api/projects/plans/state"',
            "function projectDashPlansHtml(slug, s)",
            "function projectDashPlanSet(slug, planId, nextState)",
            "function openProjectDashPlanDoc(slug, path)",
            "function projectDashActivePlanHtml(s)",
            'data-pd-active-plan="1"',
            "aria-label=\"Project plans\"",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.split_panel)
                self.assertIn(needle, self.legacy_panel)

    def test_legacy_index_style_matches_split_panel_css_with_plans_rules(self) -> None:
        legacy_style = self.legacy[self.legacy.index("<style>\n") + len("<style>\n"):
                                   self.legacy.index("</style>")]
        self.assertEqual(self.css, legacy_style)
        start = self.css.index("/* ---- Project dashboards:")
        end = self.css.index("/* ---- Help:", start)
        block = self.css[start:end]
        for needle in (".pd-plan-list {", ".pd-plan-main {", ".pd-plan-title {",
                       ".pd-plan-path {", ".pd-plan-actions {", ".pd-plan-missing {",
                       ".pd-plan-error {", ".pd-active-plan {", ".pd-active-plan-main {",
                       ".pd-active-plan-title {", ".pd-active-plans {",
                       ".ps-pill.ignored {", "@media (max-width: 600px)"):
            self.assertIn(needle, block)
        # New plan styling is theme-token only (light/dark safe), never a
        # hard-coded colour, and its buttons reuse the mobile touch rule.
        self.assertNotIn("background: #", block)
        plans_css = "\n".join(
            line for line in block.splitlines()
            if "pd-plan" in line or "pd-active-plan" in line
            or "ps-pill.ignored" in line
        )
        self.assertIn("var(--", plans_css)
        self.assertNotRegex(plans_css, r"#[0-9a-fA-F]{3,8}\b")
        mobile = block[block.index("@media (max-width: 600px)"):]
        self.assertIn(".pd-link", mobile)
        self.assertIn("min-height: 32px;", mobile)

    def test_split_js_reassembles_the_legacy_script(self) -> None:
        order = ["panel-core.js", "panel-dock.js", "panel-queue.js", "panel-history.js",
                 "panel-views.js", "panel-send-project.js", "panel-notes-mobile.js",
                 "panel-routines.js", "panel-links.js"]
        script = "".join((PANEL / name).read_text(encoding="utf-8") for name in order)
        legacy_script = self.legacy[self.legacy.index("<script>\n") + len("<script>\n"):
                                    self.legacy.rindex("</script>")]
        self.assertEqual(script, legacy_script)


class ProjectPlansRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.panel = _block(JS.read_text(encoding="utf-8"), PANEL_START, PANEL_END)

    def _run(self, body: str) -> dict:
        if not NODE:
            self.skipTest("node is required for the project plans checks")
        code = PRELUDE + "\n" + self.panel + "\n" + OVERRIS + "\n" + \
            "(async () => {\n" + body + "\n})().catch((err) => { " \
            "console.error(err && err.stack || err); process.exit(1); });\n"
        proc = subprocess.run([NODE, "-"], input=code, capture_output=True,
                              text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr or proc.stdout)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_plans_render_lists_status_pills_actions_and_escapes(self) -> None:
        report = self._run(r"""
const s = {
  plans: [
    { id: "agents:docs/PLAN.md", project: "agents", path: "docs/PLAN.md",
      title: "Roadmap <script>x</script>", state: "active", active: true,
      exists: true },
    { id: "agents:plans/next.md", project: "agents", path: "plans/next.md",
      title: "Next <b>plan</b>", state: "inactive", active: false, exists: true },
    { id: "agents:plans/ignored.md", project: "agents", path: "plans/ignored.md",
      title: "Ignored plan", state: "ignored", active: false, exists: true },
    { id: "agents:plans/gone.md", project: "agents", path: "plans/gone.md",
      title: "Gone plan", state: "inactive", active: false, exists: false },
  ],
  plansError: "", plansBusy: {}, plansActionError: {}, plansNotice: "",
};
const html = projectDashPlansHtml("agents", s);
const body = projectDashBodyHtml("agents", projectDashStateFor("agents"));
console.log(JSON.stringify({ html, body }));
""")
        html = report["html"]
        self.assertIn('aria-label="Project plans"', html)
        self.assertIn("1 active \u00b7 4 total", html)
        self.assertIn('class="ps-pill active">active</span>', html)
        self.assertIn('class="ps-pill inactive">inactive</span>', html)
        self.assertIn('class="ps-pill ignored">ignored</span>', html)
        self.assertIn("Roadmap &lt;script&gt;x&lt;/script&gt;", html)
        self.assertIn("Next &lt;b&gt;plan&lt;/b&gt;", html)
        for raw in ("<script>", "<b>plan</b>"):
            self.assertNotIn(raw, html)
        self.assertIn('data-pd-plan-doc="docs/PLAN.md"', html)
        self.assertIn('data-pd-plan-id="agents:docs/PLAN.md"', html)
        self.assertIn('data-pd-plan-next="inactive"', html)
        self.assertIn(">Deactivate</button>", html)
        self.assertIn('data-pd-plan-id="agents:plans/next.md" data-pd-plan-next="active"',
                      html)
        self.assertIn(">Activate</button>", html)
        # Active plan row: first act/inact pair is Deactivate; ignored offers Activate.
        self.assertIn("doc missing", html)
        self.assertRegex(
            html, r'data-pd-plan-doc="plans/gone\.md" disabled')
        self.assertIn('aria-label="Project plans"', report["body"])

    def test_plans_loading_empty_and_error_states_are_truthful(self) -> None:
        report = self._run(r"""
const loading = projectDashPlansHtml("agents", {
  plans: null, plansError: "", plansBusy: {}, plansActionError: {}, plansNotice: "",
});
const empty = projectDashPlansHtml("agents", {
  plans: [], plansError: "", plansBusy: {}, plansActionError: {}, plansNotice: "",
});
const failed = projectDashPlansHtml("agents", {
  plans: null, plansError: "plans backend <down>", plansBusy: {},
  plansActionError: {}, plansNotice: "",
});
const rowError = projectDashPlansHtml("agents", {
  plans: [{ id: "agents:docs/PLAN.md", project: "agents", path: "docs/PLAN.md",
            title: "Roadmap", state: "inactive", active: false, exists: true }],
  plansError: "", plansBusy: { "agents:docs/PLAN.md": "active" },
  plansActionError: { "agents:docs/PLAN.md": "409 Conflict <again>" },
  plansNotice: "",
});
console.log(JSON.stringify({ loading, empty, failed, rowError }));
""")
        self.assertIn("loading plans\u2026", report["loading"])
        self.assertIn('role="status"', report["loading"])
        self.assertIn("No plans found for this project.", report["empty"])
        self.assertNotIn("pd-plan-row", report["empty"])
        self.assertIn('role="alert"', report["failed"])
        self.assertIn("Plans: plans backend &lt;down&gt;", report["failed"])
        self.assertNotIn("pd-plan-row", report["failed"])
        self.assertIn('role="alert"', report["rowError"])
        self.assertIn("409 Conflict &lt;again&gt;", report["rowError"])
        self.assertIn("Activating\u2026", report["rowError"])
        self.assertIn('data-pd-plan-id="agents:docs/PLAN.md" data-pd-plan-next="active"'
                      ' disabled', report["rowError"])
        self.assertIn(">Activating\u2026</button>", report["rowError"])

    def test_plans_toggle_posts_plan_and_state_then_refreshes(self) -> None:
        report = self._run(r"""
const s = projectDashStateFor("agents");
s.project = { slug: "agents", repo: "Qwarkster/agents", lead: "pm", site: "home",
              path: "/tmp/agents", exists: true, docs: [] };
const planId = "agents:docs/PLAN.md";
const inactive = { id: planId, project: "agents", path: "docs/PLAN.md",
  title: "Road <img>", state: "inactive", active: false, exists: true };
const active = { id: planId, project: "agents", path: "docs/PLAN.md",
  title: "Road <img>", state: "active", active: true, exists: true };
s.plans = [inactive];
let resolvePost;
postHandler = (path, body) => new Promise((res) => { resolvePost = res; });
getHandler = (path) => {
  if (path !== "/api/projects/plans?project=agents") {
    throw new Error("unexpected GET " + path);
  }
  return { updated_at: "2026-12-30T00:00:00Z", project: "agents",
           plans: [active], counts: { active: 1, inactive: 0, ignored: 0 } };
};
const pending = projectDashPlanSet("agents", planId, "active");
const duplicate = projectDashPlanSet("agents", planId, "active");
const busy = {
  busy: s.plansBusy[planId],
  stateStillInactive: s.plans[0].state,
  html: renders[renders.length - 1],
  postCalls: postCalls.slice(),
};
resolvePost({ ok: true, plan: active, previous_state: "inactive",
              updated_at: "2026-12-30T00:00:00Z" });
await pending;
await duplicate;
const after = {
  plans: s.plans,
  busy: s.plansBusy,
  notice: s.plansNotice,
  html: renders[renders.length - 1],
  postCalls: postCalls.slice(),
  getCalls: getCalls.slice(),
  events: events.slice(),
};
console.log(JSON.stringify({ busy, after }));
""")
        busy = report["busy"]
        self.assertEqual(busy["busy"], "active")
        self.assertEqual(busy["stateStillInactive"], "inactive")
        self.assertIn("Activating\u2026", busy["html"])
        self.assertIn('class="ps-pill inactive">inactive</span>', busy["html"])
        # No optimistic indicator: the plan is still inactive until the refresh.
        self.assertNotIn("data-pd-active-plan", busy["html"])
        self.assertIn('data-pd-plan-id="agents:docs/PLAN.md" data-pd-plan-next="active"'
                      ' disabled', busy["html"])
        self.assertEqual(len(busy["postCalls"]), 1)
        self.assertEqual(busy["postCalls"][0]["path"], "/api/projects/plans/state")
        self.assertEqual(busy["postCalls"][0]["body"],
                         {"plan": "agents:docs/PLAN.md", "state": "active"})
        after = report["after"]
        self.assertEqual(after["plans"][0]["state"], "active")
        self.assertEqual(after["busy"], {})
        self.assertEqual(after["notice"], "Activated Road <img>")
        self.assertIn('class="ps-pill active">active</span>', after["html"])
        self.assertIn('data-pd-plan-id="agents:docs/PLAN.md" data-pd-plan-next="inactive"',
                      after["html"])
        self.assertIn(">Deactivate</button>", after["html"])
        self.assertIn("Road &lt;img&gt;", after["html"])
        self.assertIn('data-pd-active-plan="1" data-pd-active-count="1"', after["html"])
        self.assertIn('aria-label="Active plan"', after["html"])
        self.assertIn("data-pd-plan-doc=\"docs/PLAN.md\"", after["html"])
        self.assertEqual(len(after["postCalls"]), 1)
        self.assertEqual(after["getCalls"], ["/api/projects/plans?project=agents"])
        # No optimistic mutation: the POST succeeded before the refresh GET.
        self.assertEqual(after["events"], [
            "POST /api/projects/plans/state",
            "GET /api/projects/plans?project=agents",
        ])

    def test_plans_toggle_failure_surfaces_error_without_optimism(self) -> None:
        report = self._run(r"""
const s = projectDashStateFor("agents");
const planId = "agents:docs/PLAN.md";
s.plans = [{ id: planId, project: "agents", path: "docs/PLAN.md",
  title: "Roadmap", state: "inactive", active: false, exists: true }];
postHandler = () => { throw new Error("unknown plan: agents:docs/PLAN.md"); };
getHandler = () => { throw new Error("refresh should not run on POST failure"); };
await projectDashPlanSet("agents", planId, "active");
const thrown = {
  state: s.plans[0].state,
  busy: s.plansBusy,
  errors: s.plansActionError,
  notice: s.plansNotice,
  html: renders[renders.length - 1],
  getCalls: getCalls.slice(),
  postCalls: postCalls.slice(),
};
s.plansActionError = {};
postHandler = () => ({ ok: false, error: "state update <refused>" });
await projectDashPlanSet("agents", planId, "active");
const unconfirmed = {
  state: s.plans[0].state,
  errors: s.plansActionError,
  html: renders[renders.length - 1],
  getCalls: getCalls.slice(),
};
// A refresh failure after a confirmed POST must not leave the old list up.
postHandler = () => ({ ok: true, plan: { state: "active", title: "Roadmap" } });
getHandler = () => { throw new Error("plans GET -> 502"); };
s.plansActionError = {};
await projectDashPlanSet("agents", planId, "active");
const refreshFailed = {
  plans: s.plans,
  error: s.plansError,
  busy: s.plansBusy,
  html: renders[renders.length - 1],
};
console.log(JSON.stringify({ thrown, unconfirmed, refreshFailed }));
""")
        thrown = report["thrown"]
        self.assertEqual(thrown["state"], "inactive")
        self.assertEqual(thrown["busy"], {})
        self.assertEqual(thrown["errors"],
                         {"agents:docs/PLAN.md": "unknown plan: agents:docs/PLAN.md"})
        self.assertEqual(thrown["notice"], "")
        self.assertEqual(thrown["getCalls"], [])
        self.assertEqual(len(thrown["postCalls"]), 1)
        self.assertIn('class="ps-pill inactive">inactive</span>', thrown["html"])
        self.assertIn("unknown plan: agents:docs/PLAN.md", thrown["html"])
        self.assertIn('data-pd-plan-id="agents:docs/PLAN.md" data-pd-plan-next="active"'
                      ' aria-label="Activate Roadmap"', thrown["html"])
        self.assertIn(">Activate</button>", thrown["html"])
        self.assertNotIn('data-pd-plan-id="agents:docs/PLAN.md" data-pd-plan-next="active" disabled',
                         thrown["html"])
        unconfirmed = report["unconfirmed"]
        self.assertEqual(unconfirmed["state"], "inactive")
        self.assertEqual(unconfirmed["errors"],
                         {"agents:docs/PLAN.md": "state update <refused>"})
        self.assertIn("state update &lt;refused&gt;", unconfirmed["html"])
        self.assertEqual(unconfirmed["getCalls"], [])
        refresh_failed = report["refreshFailed"]
        self.assertIsNone(refresh_failed["plans"])
        self.assertIn("plans GET -> 502", refresh_failed["error"])
        self.assertEqual(refresh_failed["busy"], {})
        self.assertIn("Plans: plans GET -&gt; 502", refresh_failed["html"])
        self.assertNotIn("pd-plan-row", refresh_failed["html"])
        # A failed refresh drops the previous list, so no stale active indicator.
        self.assertNotIn("data-pd-active-plan", refresh_failed["html"])

    def test_active_plan_indicator_renders_escaped_title_path_and_control(self) -> None:
        report = self._run(r"""
const s = projectDashStateFor("agents");
s.project = { slug: "agents", repo: "Qwarkster/agents", lead: "pm", site: "home",
              path: "/tmp/agents", exists: true, docs: [] };
s.plans = [
  { id: "keel:docs/PLAN.md", project: "keel", path: "docs/PLAN.md",
    title: "Keel <img src=x onerror=\"1\">", state: "active", active: true,
    exists: true },
  { id: "keel:docs/OLD.md", project: "keel", path: "docs/OLD.md",
    title: "Old <b>plan</b>", state: "inactive", active: false, exists: true },
];
s.plansError = ""; s.plansBusy = {}; s.plansActionError = {}; s.plansNotice = "";
const summary = projectDashSummaryHtml(s);
const body = projectDashBodyHtml("agents", s);
console.log(JSON.stringify({ summary, body }));
""")
        summary = report["summary"]
        self.assertIn('aria-label="Active plan"', summary)
        self.assertIn('data-pd-active-plan="1" data-pd-active-count="1"', summary)
        self.assertIn(">Active plan</span>", summary)
        self.assertIn("Keel &lt;img src=x onerror=&quot;1&quot;&gt;", summary)
        self.assertNotIn("<img", summary)
        self.assertNotIn('onerror="1"', summary)
        self.assertIn("docs/PLAN.md", summary)
        self.assertNotIn("Old &lt;b&gt;plan&lt;/b&gt;", summary)
        self.assertIn('data-pd-plan-doc="docs/PLAN.md"', summary)
        self.assertIn('aria-label="Open active plan doc docs/PLAN.md"', summary)
        self.assertIn(">Open doc</button>", summary)
        self.assertIn(
            'class="ghost pd-link pd-active-plan-open" data-pd-plan-doc="docs/PLAN.md"',
            summary)
        self.assertIn('aria-label="Active plan"', report["body"])
        self.assertIn('aria-label="Project plans"', report["body"])

    def test_active_plan_indicator_is_truthful_without_active_plans(self) -> None:
        report = self._run(r"""
const project = { slug: "agents", repo: "Qwarkster/agents", lead: "pm", site: "home",
                  path: "/tmp/agents", exists: true, docs: [] };
const state = (plans, extra) => Object.assign({
  project, plans, plansError: "", plansBusy: {}, plansActionError: {}, plansNotice: "",
}, extra || {});
console.log(JSON.stringify({
  empty: projectDashSummaryHtml(state([])),
  inactive: projectDashSummaryHtml(state([
    { id: "a:1", project: "a", path: "p.md", title: "P", state: "inactive",
      active: false, exists: true }])),
  missingField: projectDashSummaryHtml(state(undefined)),
  loading: projectDashSummaryHtml(state(null)),
  error: projectDashSummaryHtml(state(null, { plansError: "plans backend <down>" })),
  missingDoc: projectDashSummaryHtml(state([
    { id: "a:gone", project: "a", path: "gone.md", title: "Gone", state: "active",
      active: true, exists: false }])),
}));
""")
        for name in ("empty", "inactive", "missingField", "error"):
            with self.subTest(state=name):
                self.assertNotIn("pd-active-plan", report[name])
                self.assertNotIn("data-pd-active-plan", report[name])
        loading = report["loading"]
        self.assertIn("pd-active-plan-loading", loading)
        self.assertIn('role="status"', loading)
        self.assertIn("loading plans\u2026", loading)
        self.assertNotIn("data-pd-active-plan", loading)
        missing = report["missingDoc"]
        self.assertIn('data-pd-active-plan="1"', missing)
        self.assertIn("Gone", missing)
        self.assertIn("doc missing", missing)
        self.assertRegex(missing, r'data-pd-plan-doc="gone\.md" disabled')

    def test_active_plan_indicator_counts_multiple_active_plans(self) -> None:
        report = self._run(r"""
const s = projectDashStateFor("agents");
s.project = { slug: "agents", repo: "Qwarkster/agents", lead: "pm", site: "home",
              path: "/tmp/agents", exists: true, docs: [] };
s.plans = [
  { id: "agents:docs/PLAN.md", project: "agents", path: "docs/PLAN.md",
    title: "Plan <one>", state: "active", active: true, exists: true },
  { id: "agents:plans/two.md", project: "agents", path: "plans/two.md",
    title: "Plan <two>", state: "active", active: true, exists: true },
  { id: "agents:plans/three.md", project: "agents", path: "plans/three.md",
    title: "Plan three", state: "inactive", active: false, exists: true },
];
s.plansError = ""; s.plansBusy = {}; s.plansActionError = {}; s.plansNotice = "";
console.log(JSON.stringify({ summary: projectDashSummaryHtml(s) }));
""")
        summary = report["summary"]
        self.assertEqual(summary.count('data-pd-active-plan="1"'), 1)
        self.assertIn('data-pd-active-count="2"', summary)
        self.assertIn('aria-label="Active plans"', summary)
        self.assertIn(">Active plans</span>", summary)
        self.assertIn("2 active", summary)
        self.assertIn("Plan &lt;one&gt;", summary)
        self.assertIn("Plan &lt;two&gt;", summary)
        self.assertNotIn("Plan three", summary)
        self.assertIn('data-pd-plan-doc="docs/PLAN.md"', summary)
        self.assertIn('data-pd-plan-doc="plans/two.md"', summary)
        self.assertNotIn("<one>", summary)
        self.assertNotIn("<two>", summary)

    def test_active_plan_control_opens_doc_without_optimistic_plan_mutation(self) -> None:
        report = self._run(r"""
const s = projectDashStateFor("agents");
s.project = { slug: "agents", repo: "Qwarkster/agents", lead: "pm", site: "home",
              path: "/tmp/agents", exists: true, docs: [] };
s.plans = [
  { id: "agents:docs/PLAN.md", project: "agents", path: "docs/PLAN.md",
    title: "Active <plan>", state: "active", active: true, exists: true },
];
s.plansError = ""; s.plansBusy = {}; s.plansActionError = {}; s.plansNotice = "";
getHandler = (path) => {
  if (path !== "/api/project-doc?project=agents&path=docs%2FPLAN.md") {
    throw new Error("unexpected GET " + path);
  }
  return { project: "agents", path: "docs/PLAN.md", format: "html",
           html: "<h1>Active plan doc</h1>", bytes: 32, truncated: false };
};
const button = {
  disabled: false,
  getAttribute: (name) => name === "data-pd-plan-doc" ? "docs/PLAN.md" : null,
};
projectDashClick("agents", { target: { closest: () => button } });
await new Promise((res) => setTimeout(res, 20));
const opened = {
  getCalls: getCalls.slice(),
  postCalls: postCalls.slice(),
  docPath: s.docPath,
  docHtml: s.docData && s.docData.html,
  planState: s.plans[0].state,
  plans: s.plans.length,
  body: projectDashBodyHtml("agents", s),
  docs: projectDashDocsHtml("agents", s),
};
const gone = {
  disabled: true,
  getAttribute: (name) => name === "data-pd-plan-doc" ? "plans/gone.md" : null,
};
projectDashClick("agents", { target: { closest: () => gone } });
await new Promise((res) => setTimeout(res, 20));
const afterGone = { getCalls: getCalls.slice(), postCalls: postCalls.slice(),
                    docPath: s.docPath };
console.log(JSON.stringify({ opened, afterGone }));
""")
        opened = report["opened"]
        self.assertEqual(opened["getCalls"],
                         ["/api/project-doc?project=agents&path=docs%2FPLAN.md"])
        self.assertEqual(opened["postCalls"], [])
        self.assertEqual(opened["docPath"], "docs/PLAN.md")
        self.assertEqual(opened["docHtml"], "<h1>Active plan doc</h1>")
        self.assertEqual(opened["planState"], "active")
        self.assertEqual(opened["plans"], 1)
        self.assertIn('data-pd-active-plan="1"', opened["body"])
        self.assertIn('value="docs/PLAN.md" selected', opened["docs"])
        after_gone = report["afterGone"]
        self.assertEqual(len(after_gone["getCalls"]), 1)
        self.assertEqual(after_gone["postCalls"], [])
        self.assertEqual(after_gone["docPath"], "docs/PLAN.md")

    def test_plan_doc_opens_in_the_dashboard_docs_viewer(self) -> None:
        report = self._run(r"""
const s = projectDashStateFor("agents");
s.project = { slug: "agents", docs: ["README.md"] };
s.plans = [{ id: "agents:plans/roadmap.md", project: "agents",
  path: "plans/roadmap.md", title: "Roadmap", state: "active", active: true,
  exists: true }];
getHandler = (path) => {
  if (path !== "/api/project-doc?project=agents&path=plans%2Froadmap.md") {
    throw new Error("unexpected GET " + path);
  }
  return { project: "agents", path: "plans/roadmap.md", format: "html",
           html: "<h1>Roadmap</h1>", bytes: 24, truncated: false };
};
await openProjectDashPlanDoc("agents", "plans/roadmap.md");
const docsHtml = projectDashDocsHtml("agents", s);
const doc = {
  docPath: s.docPath,
  html: s.docData && s.docData.html,
  loading: s.docLoading,
  error: s.docError,
  getCalls: getCalls.slice(),
  docsHtml,
};
console.log(JSON.stringify({ doc }));
""")
        doc = report["doc"]
        self.assertEqual(doc["getCalls"],
                         ["/api/project-doc?project=agents&path=plans%2Froadmap.md"])
        self.assertEqual(doc["docPath"], "plans/roadmap.md")
        self.assertEqual(doc["html"], "<h1>Roadmap</h1>")
        self.assertFalse(doc["loading"])
        self.assertEqual(doc["error"], "")
        # The Docs selector includes the opened plan path even outside project.docs.
        self.assertIn('value="plans/roadmap.md" selected', doc["docsHtml"])
        self.assertIn('data-pd-doc-body', doc["docsHtml"])


if __name__ == "__main__":
    unittest.main()
