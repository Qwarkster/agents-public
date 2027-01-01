"""Project services panel: project -> service state with confirmed actions.

The panel reads the frozen contract:

  GET  /api/projects/services
       -> {site, updated_at, projects: {
             <slug>: {project, site, controllable, reason, services:
               [{id, label, unit, status, detail?, controllable}]}}}
       status is "active"|"failed"|"inactive"|"unknown" and `projects` is a
       slug-keyed map (the render also tolerates a list of project objects).
  POST /api/projects/services/action
       {project, service?, unit, action: "start"|"stop"|"restart", confirm: true}
       -> {ok, project, unit, action, status: {id, label, unit, status, ...},
           message?}

The endpoint is owned by the ops PR; these tests mock it in a small DOM, boot
the real pure block and assert on the rendered markup and the requests it
makes. Coverage:

* markup/registration: the panel is in #left and in PANELS, with a default
  home and the one-time seed gate (an older payload keeps it in the Add
  Panel menu);
* node boot of the pure block: render project -> services/status, pills and
  remote-project disablement, confirm and cancel, the exact POST payload
  (project, unit, action, confirm: true) and the panel auth header,
  pending/disabled state, success message refresh and the inline server
  error without wiping the panel, and no secret/env data painted;
* CSS: responsive phone rules, no horizontal overflow contract, and no
  shell/command input anywhere in the panel.

Run with::

    python3 -m unittest system.tests.test_project_services_panel -v
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
NODE = shutil.which("node")

PURE_START = "// --8<-- project-services:pure"
PURE_END = "// --8<-- end project-services:pure"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _block(source: str, start: str, end: str) -> str:
    index = source.index(start)
    return source[index:source.index(end, index)]


class ProjectServicesMarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = _html()

    def test_panel_is_registered_with_one_workspace_and_a_seed_gate(self) -> None:
        panels = _block(self.html, "const PANELS = [", "];")
        self.assertIn('"project-services"', panels)
        placement = _block(self.html, "const DEFAULT_PLACEMENT = {", "};")
        self.assertIn('"project-services": "w3"', placement)
        seed = _block(self.html, "function applyDefaultBoxes", "function addBox")
        self.assertIn(
            '!(id === "project-services" && !dock.projectServicesSeen)', seed)
        fresh = _block(self.html, "function loadDock", "if (WORKSPACES.indexOf(raw.workspace)")
        self.assertIn("dock.projectServicesSeen = true;", fresh)
        load = _block(self.html, "function loadDock", "function saveDock")
        self.assertIn("dock.projectServicesSeen = raw.projectServicesSeen === true ||",
                      load)

    def test_panel_markup_is_inside_the_dock_with_a_scroll_body(self) -> None:
        left = _block(self.html, '<section id="left"', "</section>")
        start = left.index('id="project-services-panel"')
        panel = left[start - 40:left.index('</div>\n    </div>\n    <div class="ws-empty"')]
        self.assertIn('data-panel="project-services"', panel)
        self.assertIn('data-name="Project services"', panel)
        self.assertIn('class="panel-head"', panel)
        self.assertIn('id="project-services"', panel)
        self.assertEqual(self.html.count('id="project-services-panel"'), 1)
        # No inline handlers and no command input: only fixed action buttons,
        # built in script. The panel markup carries no input at all.
        self.assertNotRegex(panel, r"\son[a-z]+=")
        self.assertNotIn("<input", left[start - 40:left.index('</div>\n    </div>\n    <div class="ws-empty"')])

    def test_script_boot_wires_the_panel(self) -> None:
        self.assertIn("initProjectServices();", self.html)
        self.assertIn('const PROJECT_SERVICES_API = "/api/projects/services";',
                      self.html)
        self.assertIn('const PROJECT_SERVICES_ACTION_API = "/api/projects/services/action";',
                      self.html)
        # Fixed action set only: no arbitrary shell/command field.
        actions = _block(self.html, "const PROJECT_SERVICE_ACTIONS = [", ";")
        self.assertEqual(actions, 'const PROJECT_SERVICE_ACTIONS = ["start", "stop", "restart"]')

    def test_css_has_mobile_and_light_dark_tokens(self) -> None:
        css = _block(self.html, "/* ---- Project services:", "/* ---- History:")
        for needle in (".ps-body {", ".ps-project {", ".ps-pill {", ".ps-actions {",
                       ".ps-confirm {", ".ps-error {", ".ps-port {", ".ps-sr-only {",
                       "@media (max-width: 600px)",
                       "overflow-wrap: anywhere;", "min-width: 0;"):
            self.assertIn(needle, css)


NODE_PRELUDE = r"""
const COMPOSE = "compose";
const WORKSPACE_PANELS = ["project-services", "inbox", COMPOSE];
const WORKSPACES = ["w1", "w2", "w3", "w4"];
const state = { projectServices: { data: null, loading: false, error: "",
  busy: {}, confirm: {}, results: {}, actionError: {} } };
const calls = [];
let nextResponse = null;
let lastLoadError = "";
function headers(extra) {
  return Object.assign({}, TOKEN ? { "X-Agents-Token": TOKEN } : {}, extra || {});
}
const TOKEN = "panel-token-123";
async function api(path, opts) {
  const fetchOpts = Object.assign({ headers: headers() }, opts || {});
  calls.push({ method: "GET", path, opts: fetchOpts });
  const reply = nextResponse || { projects: [] };
  if (reply && reply.__error) {
    lastLoadError = path + " -> " + (reply.status || 500);
    const err = new Error(lastLoadError);
    err.status = reply.status || 500;
    throw err;
  }
  lastLoadError = "";
  return JSON.parse(JSON.stringify(reply));
}
let postError = null;
async function post(path, body) {
  calls.push({ method: "POST", path, body,
               opts: { headers: headers({ "Content-Type": "application/json" }) } });
  if (postError) { const err = new Error(postError); err.status = 409; throw err; }
  const reply = nextResponse || { ok: true };
  return JSON.parse(JSON.stringify(reply));
}
const esc = (s) => String(s == null ? "" : s);
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const escHtml = (s) => esc(s).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
function $(sel) { return sel === "#project-services" ? box : null; }

class Element {
  constructor() {
    this.className = "";
    this.innerHTML = "";
    this.textContent = "";
    this.attrs = {};
    this._html = "";
    this.listeners = {};
    const self = this;
    this.classList = {
      remove(c) { self.className = self.className.split(/\s+/).filter((x) => x !== c).join(" "); },
      contains(c) { return self.className.split(/\s+/).includes(c); },
    };
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  set innerHTML(v) { this._html = String(v); }
  get innerHTML() { return this._html; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
}
const box = new Element();
const documentListeners = {};
const document = {
  addEventListener(type, fn) {
    (documentListeners[type] = documentListeners[type] || []).push(fn);
  },
  dispatchKey(key) {
    let prevented = 0;
    const ev = { key, type: "keydown", target: {},
                 preventDefault() { prevented += 1; } };
    (documentListeners.keydown || []).forEach((fn) => fn(ev));
    return prevented;
  },
};
function button(action, project, unit, label, key, serviceId) {
  const b = { disabled: false,
    getAttribute(k) {
      return { "data-ps-action": action, "data-project": project,
               "data-unit": unit, "data-label": label, "data-key": key,
               "data-service-id": serviceId || "" }[k] || null;
    },
    closest(sel) { return sel === "[data-ps-action]" ? b : null; } };
  return b;
}
function confirmButton(kind) {
  const b = { disabled: false,
    getAttribute(k) { return k === "data-ps-confirm" ? kind : null; },
    closest(sel) { return sel === "[data-ps-confirm]" ? b
      : (sel === "[data-service]" ? { getAttribute: () => keyOf } : null); } };
  return b;
}
let keyOf = "";
"""


class ProjectServicesPureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pure = _block(_html(), PURE_START, PURE_END)

    def _run(self, body: str, pure: str | None = None) -> dict:
        if not NODE:
            self.skipTest("node is required for the project services block")
        block = self.pure if pure is None else pure
        code = NODE_PRELUDE + "\n" + block + "\n(async () => {\n" + body + "\n})();\n"
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(code)
            path = fh.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        data = proc.stdout.strip().splitlines()[-1]
        return json.loads(data)

    PAYLOAD = (
        "const payload = { site: 'home', updated_at: '2026-12-16T00:00:00Z', projects: {\n"
        "  agents: { project: 'agents', site: 'home', controllable: true, reason: null,\n"
        "    services: [\n"
        "      { id: 'agents-daemon', label: 'Supervisor', unit: 'agentsctl.service',\n"
        "        status: 'active', detail: 'active (running)', controllable: true },\n"
        "      { id: 'agents-web', label: 'Panel server', unit: 'agents-web.service',\n"
        "        status: 'failed', detail: 'unit is failed', controllable: true },\n"
        "      { id: 'agents-idle', label: 'Timer', unit: 'agents-timer.timer',\n"
        "        status: 'inactive', detail: null, controllable: true } ] },\n"
        "  'secret-site': { project: 'secret-site', site: 'office',\n"
        "    controllable: false,\n"
        "    reason: 'project belongs to site office; services are not controllable from site home',\n"
        "    services: [ { id: 'ot', label: 'Upstream', unit: 'ot.service',\n"
        "                   status: 'unknown', controllable: false,\n"
        "                   detail: 'project belongs to site office' } ] } } };\n"
    )

    def test_render_lists_project_services_with_status_pills(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({ html,\n"
            "  projects: (html.match(/class=\"ps-project\"/g) || []).length,\n"
            "  rows: (html.match(/class=\"ps-service\"/g) || []).length,\n"
            "  pills: html.match(/ps-pill [a-z]+/g),\n"
            "  remote: html.includes('remote · unavailable'),\n"
            "  remoteDisabled: (html.match(/disabled/g) || []).length,\n"
            "  getCalls: calls.filter((c) => c.method === 'GET').map((c) => c.path),\n"
            "  getHeaders: calls[0].opts.headers }));\n")
        self.assertEqual(report["projects"], 2)
        self.assertEqual(report["rows"], 4)
        self.assertEqual(report["pills"][:5],
                         ["ps-pill active", "ps-pill failed", "ps-pill inactive",
                          "ps-pill remote", "ps-pill unknown"])
        self.assertTrue(report["remote"])
        # The three controllable rows have three enabled buttons each; the
        # remote row's three buttons are all disabled.
        self.assertEqual(report["remoteDisabled"], 3)
        self.assertEqual(report["getCalls"], ["/api/projects/services"])
        self.assertEqual(report["getHeaders"], {"X-Agents-Token": "panel-token-123"})
        # No secret or env data in the payload is painted.
        self.assertNotIn("environment", report["html"].lower())
        self.assertNotIn("api_key", report["html"].lower())

    def test_confirm_cancel_posts_nothing(self) -> None:
        report = self._run(
            self.PAYLOAD.replace("agents-daemon", "agents-daemon") +
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "nextResponse = { ok: true };\n"
            "projectServicesClick({ target: button('restart', 'agents', 'agentsctl.service',\n"
            "  'Supervisor', 'agents/agents-daemon', 'agents-daemon') });\n"
            "const openedHtml = box.innerHTML;\n"
            "const opened = { confirm: !!state.projectServices.confirm['agents/agents-daemon'],\n"
            "  action: (state.projectServices.confirm['agents/agents-daemon'] || {}).action };\n"
            "const confirms = openedHtml.includes('Confirm restart') &&\n"
            "  openedHtml.includes('Supervisor') && openedHtml.includes('for agents') &&\n"
            "  openedHtml.includes('Cancel');\n"
            "const postsBefore = calls.filter((c) => c.method === 'POST').length;\n"
            "keyOf = 'agents/agents-daemon';\n"
            "projectServicesClick({ target: confirmButton('no') });\n"
            "console.log(JSON.stringify({ opened, confirms,\n"
            "  postsBefore, postsAfter: calls.filter((c) => c.method === 'POST').length,\n"
            "  confirmAfter: !!state.projectServices.confirm['agents/agents-daemon'],\n"
            "  rowsAfter: (box.innerHTML.match(/class=\"ps-service\"/g) || []).length }));\n")
        self.assertEqual(report["opened"], {"confirm": True, "action": "restart"})
        self.assertTrue(report["confirms"])
        self.assertEqual(report["postsBefore"], 0)
        self.assertEqual(report["postsAfter"], 0)
        self.assertFalse(report["confirmAfter"])
        self.assertEqual(report["rowsAfter"], 4)

    def test_confirm_posts_exact_payload_with_auth_and_refreshes(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "projectServicesClick({ target: button('stop', 'agents', 'agents-web.service',\n"
            "  'Panel server', 'agents/agents-web', 'agents-web') });\n"
            "const refreshed = { site: 'home', projects: {\n"
            "  agents: Object.assign({}, payload.projects.agents, {\n"
            "    services: payload.projects.agents.services.map((s) => s.id === 'agents-web'\n"
            "      ? Object.assign({}, s, { status: 'inactive' }) : s) }),\n"
            "  'secret-site': payload.projects['secret-site'] } };\n"
            "keyOf = 'agents/agents-web';\n"
            "const posts = () => calls.filter((c) => c.method === 'POST');\n"
            "post = async (path, body) => {\n"
            "  calls.push({ method: 'POST', path, body,\n"
            "    opts: { headers: headers({ 'Content-Type': 'application/json' }) } });\n"
            "  nextResponse = refreshed;\n"
            "  return { ok: true, result: 'ok', project: 'agents',\n"
            "    service: { id: 'agents-web', label: 'Panel server',\n"
            "               unit: 'agents-web.service' },\n"
            "    action: 'stop', site: 'home',\n"
            "    status: { id: 'agents-web', label: 'Panel server',\n"
            "              unit: 'agents-web.service', status: 'inactive' } }; };\n"
            "await projectServicesSubmit(state.projectServices.confirm['agents/agents-web']);\n"
            "const postCalls = posts();\n"
            "const result = state.projectServices.results['agents'];\n"
            "console.log(JSON.stringify({ count: postCalls.length,\n"
            "  path: postCalls[0] && postCalls[0].path, body: postCalls[0] && postCalls[0].body,\n"
            "  headers: postCalls[0] && postCalls[0].opts.headers,\n"
            "  result, htmlHasStatus: /ps-pill inactive/.test(box.innerHTML),\n"
            "  pending: projectServicesPending(state.projectServices) }));\n")
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["path"], "/api/projects/services/action")
        self.assertEqual(report["body"], {
            "project": "agents", "service": "agents-web",
            "unit": "agents-web.service", "action": "stop", "confirm": True})
        self.assertEqual(report["headers"], {
            "X-Agents-Token": "panel-token-123", "Content-Type": "application/json"})
        self.assertTrue(report["result"]["ok"])
        self.assertIn("stop ok for Panel server", report["result"]["message"])
        self.assertIn("now inactive", report["result"]["message"])
        self.assertTrue(report["htmlHasStatus"], report["result"])
        self.assertFalse(report["pending"])

    def test_server_error_shows_inline_without_wiping_the_panel(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "postError = 'unit is masked and cannot be stopped';\n"
            "await projectServicesSubmit({ key: 'agents/agents-web', project: 'agents',\n"
            "  unit: 'agents-web.service', action: 'stop', label: 'Panel server' });\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({\n"
            "  error: state.projectServices.actionError['agents/agents-web'],\n"
            "  inHtml: html.includes('unit is masked and cannot be stopped'),\n"
            "  errorInProject: html.includes('ps-error'),\n"
            "  rows: (html.match(/class=\"ps-service\"/g) || []).length,\n"
            "  projects: (html.match(/class=\"ps-project\"/g) || []).length,\n"
            "  data: !!state.projectServices.data }));\n")
        self.assertEqual(report["error"], "unit is masked and cannot be stopped")
        self.assertTrue(report["inHtml"])
        self.assertTrue(report["errorInProject"])
        self.assertEqual(report["rows"], 4)
        self.assertEqual(report["projects"], 2)
        self.assertTrue(report["data"])

    def test_pending_request_disables_every_control(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "state.projectServices.busy['agents/agents-daemon'] = true;\n"
            "projectServicesRender();\n"
            "const busyHtml = box.innerHTML;\n"
            "const busyButtons = (busyHtml.match(/<button[^>]*data-ps-action[^>]*>/g) || []);\n"
            "console.log(JSON.stringify({\n"
            "  busy: busyButtons.length,\n"
            "  disabled: busyButtons.filter((b) => b.includes('disabled')).length,\n"
            "  pending: projectServicesPending(state.projectServices),\n"
            "  rows: (busyHtml.match(/class=\"ps-service\"/g) || []).length }));\n")
        self.assertEqual(report["busy"], 12)
        self.assertEqual(report["disabled"], 12)
        self.assertTrue(report["pending"])
        self.assertEqual(report["rows"], 4)

    def test_load_error_paints_message_then_recovers(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = { __error: 'panel token missing', status: 401 };\n"
            "await loadProjectServices();\n"
            "const errorHtml = box.innerHTML;\n"
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "const okHtml = box.innerHTML;\n"
            "console.log(JSON.stringify({\n"
            "  errorHtml, error: state.projectServices.error,\n"
            "  lastLoadError,\n"
            "  calls: calls.map((c) => c.method + ' ' + c.path),\n"
            "  okRows: (okHtml.match(/class=\"ps-service\"/g) || []).length }));\n")
        self.assertIn("Project services unavailable", report["errorHtml"])
        self.assertEqual(report["calls"], ["GET /api/projects/services",
                                         "GET /api/projects/services"])
        self.assertEqual(report["lastLoadError"], "")
        self.assertEqual(report["okRows"], 4)

    def test_escape_cancels_the_pending_confirm(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "initProjectServices();\n"
            "await new Promise((resolve) => setTimeout(resolve, 0));\n"
            "projectServicesClick({ target: button('start', 'agents', 'agentsctl.service',\n"
            "  'Supervisor', 'agents/agents-daemon', 'agents-daemon') });\n"
            "const before = !!state.projectServices.confirm['agents/agents-daemon'];\n"
            "const prevented = document.dispatchKey('Escape');\n"
            "console.log(JSON.stringify({ before, prevented,\n"
            "  after: !!state.projectServices.confirm['agents/agents-daemon'],\n"
            "  listeners: (documentListeners.keydown || []).length,\n"
            "  posts: calls.filter((c) => c.method === 'POST').length }));\n")
        self.assertTrue(report["before"])
        self.assertEqual(report["prevented"], 0)
        self.assertFalse(report["after"])
        self.assertGreaterEqual(report["listeners"], 1)
        self.assertEqual(report["posts"], 0)

    def test_empty_projects_payload_replaces_the_loading_placeholder(self) -> None:
        report = self._run(
            "nextResponse = { site: 'home', updated_at: '2026-12-16T00:00:00Z',\n"
            "  projects: {} };\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({ html,\n"
            "  stillLoading: html.includes('loading'),\n"
            "  hasEmpty: html.includes('No projects configured'),\n"
            "  projects: (html.match(/class=\"ps-project\"/g) || []).length }));\n")
        self.assertFalse(report["stillLoading"])
        self.assertTrue(report["hasEmpty"])
        self.assertEqual(report["projects"], 0)

    def test_empty_projects_refresh_error_is_kept_on_screen(self) -> None:
        report = self._run(
            "nextResponse = { site: 'home', projects: {} };\n"
            "await loadProjectServices();\n"
            "nextResponse = { __error: 'panel token missing', status: 401 };\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({ error: state.projectServices.error,\n"
            "  hasError: html.includes('/api/projects/services -&gt; 401'),\n"
            "  hasEmpty: html.includes('No projects configured'),\n"
            "  stillLoading: html.includes('loading') }));\n")
        self.assertEqual(report["error"], "/api/projects/services -> 401")
        self.assertTrue(report["hasError"])
        self.assertTrue(report["hasEmpty"])
        self.assertFalse(report["stillLoading"])

    def test_projects_without_installed_services_are_hidden(self) -> None:
        report = self._run(
            "nextResponse = { site: 'home', projects: {\n"
            "  agents: { project: 'agents', controllable: true, services: [] },\n"
            "  labyrinth: { project: 'labyrinth', controllable: true, services: [\n"
            "    { id: 'labyrinth-web', unit: 'labyrinth-web.service', status: 'inactive',\n"
            "      load_state: 'loaded', detail: null, controllable: true } ] },\n"
            "  minecraft: { project: 'minecraft', controllable: true, services: [\n"
            "    { id: 'minecraft', unit: 'minecraft.service', status: 'failed',\n"
            "      load_state: 'loaded', detail: 'unit is failed', controllable: true } ] },\n"
            "  showcase: { project: 'showcase', controllable: true, services: [\n"
            "    { id: 'showcase', unit: 'showcase.service', status: 'active',\n"
            "      load_state: 'loaded', detail: null, controllable: true } ] },\n"
            "  'upstream-app-home': { project: 'upstream-app-home', site: 'office',\n"
            "    controllable: false, services: [\n"
            "      { id: 'up', unit: 'up.service', status: 'active',\n"
            "        load_state: 'loaded', detail: null, controllable: false } ] } } };\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "const buttons = html.match(/<button[^>]*data-ps-action[^>]*>/g) || [];\n"
            "console.log(JSON.stringify({ html,\n"
            "  projects: (html.match(/class=\"ps-project\"/g) || []).length,\n"
            "  slugs: (html.match(/data-project=\"[^\"]+\"/g) || []),\n"
            "  failedPill: html.includes('ps-pill failed'),\n"
            "  disabled: buttons.filter((b) => b.includes('disabled')).length,\n"
            "  buttons: buttons.length }));\n")
        self.assertEqual(report["projects"], 4)
        self.assertIn('data-project="labyrinth"', report["html"])
        self.assertIn('data-project="minecraft"', report["html"])
        self.assertIn('data-project="showcase"', report["html"])
        self.assertIn('data-project="upstream-app-home"', report["html"])
        self.assertNotIn('data-project="agents"', report["html"])
        self.assertTrue(report["failedPill"])
        self.assertEqual(report["buttons"], 12)
        self.assertEqual(report["disabled"], 3)

    def test_not_found_services_are_hidden_and_do_not_keep_projects(self) -> None:
        report = self._run(
            "nextResponse = { projects: {\n"
            "  gone: { project: 'gone', controllable: true, services: [\n"
            "    { id: 'gone-web', unit: 'gone-web.service', status: 'unknown',\n"
            "      load_state: 'not-found', detail: 'unit not found', controllable: true } ] },\n"
            "  detailonly: { project: 'detailonly', controllable: true, services: [\n"
            "    { id: 'gone-worker', unit: 'gone-worker.service', status: 'unknown',\n"
            "      detail: 'Unit not found: gone-worker.service', controllable: true } ] },\n"
            "  mixed: { project: 'mixed', controllable: true, services: [\n"
            "    { id: 'mixed-gone', unit: 'mixed-gone.service', status: 'unknown',\n"
            "      load_state: 'not-found', detail: 'unit not found', controllable: true },\n"
            "    { id: 'mixed-live', unit: 'mixed-live.service', status: 'active',\n"
            "      load_state: 'loaded', detail: null, controllable: true } ] } } };\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({ html,\n"
            "  projects: (html.match(/class=\"ps-project\"/g) || []).length,\n"
            "  rows: (html.match(/class=\"ps-service\"/g) || []).length,\n"
            "  gone: html.includes('data-project=\"gone\"'),\n"
            "  detailonly: html.includes('data-project=\"detailonly\"'),\n"
            "  mixed: html.includes('data-project=\"mixed\"'),\n"
            "  mixedGone: html.includes('mixed/mixed-gone') }));\n")
        self.assertEqual(report["projects"], 1)
        self.assertEqual(report["rows"], 1)
        self.assertFalse(report["gone"])
        self.assertFalse(report["detailonly"])
        self.assertTrue(report["mixed"])
        self.assertFalse(report["mixedGone"])

    def test_empty_state_when_no_project_has_installed_services(self) -> None:
        report = self._run(
            "nextResponse = { projects: {\n"
            "  agents: { project: 'agents', controllable: true, services: [] },\n"
            "  gone: { project: 'gone', controllable: true, services: [\n"
            "    { id: 'gone-web', unit: 'gone-web.service', status: 'unknown',\n"
            "      load_state: 'not-found', detail: 'unit not found', controllable: true } ] } } };\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({ html,\n"
            "  projects: (html.match(/class=\"ps-project\"/g) || []).length,\n"
            "  empty: html.includes('No installed project services'),\n"
            "  configured: html.includes('No projects configured') }));\n")
        self.assertEqual(report["projects"], 0)
        self.assertTrue(report["empty"])
        self.assertFalse(report["configured"])

    PORT_PAYLOAD = (
        "const payload = { site: 'home', projects: {\n"
        "  labyrinth: { project: 'labyrinth', controllable: true, services: [\n"
        "    { id: 'labyrinth-web', label: 'Labyrinth web', unit: 'labyrinth-web.service',\n"
        "      status: 'active', detail: 'active (running)', port: 8788, controllable: true },\n"
        "    { id: 'workers', label: 'Worker', unit: 'labyrinth-worker.service',\n"
        "      status: 'inactive', detail: null, controllable: true },\n"
        "    { id: 'bad-port', label: 'Bad port', unit: 'bad.service',\n"
        "      status: 'unknown', detail: null, port: 70000, controllable: true },\n"
        "    { id: 'inj-port', label: 'Injected', unit: 'inj.service',\n"
        "      status: 'active', detail: null, port: '8<8790>', controllable: true },\n"
        "    { id: 'str-port', label: 'Str port', unit: 'str.service',\n"
        "      status: 'active', detail: null, port: '8790', controllable: true } ] } } };\n"
    )

    ROWS_SCRIPT = (
        "nextResponse = payload;\n"
        "await loadProjectServices();\n"
        "const html = box.innerHTML;\n"
        "const rows = {};\n"
        "html.split('<div class=\"ps-service\"').slice(1).forEach((chunk) => {\n"
        "  const at = chunk.indexOf('data-service=\"') + 14;\n"
        "  const id = chunk.slice(at, chunk.indexOf('\"', at));\n"
        "  rows[id] = { ports: (chunk.match(/class=\"ps-port\"/g) || []).length,\n"
        "    titles: chunk.match(/Listening port \\d+/g) || [],\n"
        "    sr: chunk.indexOf('<span aria-hidden=\"true\">:</span>"
        "<span class=\"ps-sr-only\">port </span>') >= 0 };\n"
        "});\n"
        "console.log(JSON.stringify({ rows, html }));\n"
    )

    def test_port_is_shown_when_present_and_omitted_otherwise(self) -> None:
        report = self._run(self.PORT_PAYLOAD + self.ROWS_SCRIPT)
        rows = report["rows"]
        # A numeric port renders a muted badge with accessible context.
        self.assertEqual(rows["labyrinth/labyrinth-web"]["ports"], 1)
        self.assertEqual(rows["labyrinth/labyrinth-web"]["titles"],
                         ["Listening port 8788"])
        self.assertTrue(rows["labyrinth/labyrinth-web"]["sr"])
        self.assertIn(
            '<span class="ps-port" title="Listening port 8788">'
            '<span aria-hidden="true">:</span>'
            '<span class="ps-sr-only">port </span>8788</span>',
            report["html"])
        # Numeric strings degrade to the same integer badge.
        self.assertEqual(rows["labyrinth/str-port"]["ports"], 1)
        self.assertEqual(rows["labyrinth/str-port"]["titles"],
                         ["Listening port 8790"])
        # Missing and malformed ports add nothing to the row (and inject no HTML).
        self.assertEqual(rows["labyrinth/workers"]["ports"], 0)
        self.assertEqual(rows["labyrinth/bad-port"]["ports"], 0)
        self.assertEqual(rows["labyrinth/inj-port"]["ports"], 0)
        self.assertNotIn("8<8790>", report["html"])
        self.assertNotIn("Listening port 70000", report["html"])
        # Port badges do not disturb rows, pills or action counts.
        self.assertEqual(len(rows), 5)
        self.assertEqual(
            len(re.findall(r'data-ps-action="(?:start|stop|restart)"', report["html"])),
            15)

    def test_port_renders_from_both_index_and_panel_views_blocks(self) -> None:
        views = (INDEX.parent / "panel" / "panel-views.js").read_text(encoding="utf-8")
        split_pure = _block(views, PURE_START, PURE_END)
        legacy = self._run(self.PORT_PAYLOAD + self.ROWS_SCRIPT)
        split = self._run(self.PORT_PAYLOAD + self.ROWS_SCRIPT, pure=split_pure)
        self.assertEqual(legacy, split)
        self.assertEqual(split["rows"]["labyrinth/labyrinth-web"]["titles"],
                         ["Listening port 8788"])
        self.assertEqual(split["rows"]["labyrinth/workers"]["ports"], 0)

    def test_split_panel_views_mirrors_the_pure_block(self) -> None:
        views = (INDEX.parent / "panel" / "panel-views.js").read_text(encoding="utf-8")
        self.assertEqual(_block(views, PURE_START, PURE_END),
                         _block(_html(), PURE_START, PURE_END))

    def test_status_pill_classes_are_defined_in_the_stylesheet(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "console.log(JSON.stringify({ pills: html.match(/ps-pill [a-z]+/g) }));\n")
        css = _block(_html(), "/* ---- Project services:", "/* ---- History:")
        defined = set(re.findall(r"\.ps-pill\.([a-z]+)", css))
        self.assertTrue(report["pills"])
        for pill in report["pills"]:
            self.assertIn(pill.split(" ", 1)[1], defined, pill)

    def test_labels_fall_back_and_remote_projects_never_act(self) -> None:
        report = self._run(
            "nextResponse = { projects: {\n"
            "  p2: { project: 'p2', name: 'Second', site: 'remote', controllable: false,\n"
            "    services: [ { id: 's', unit: 'x.service', status: 'active',\n"
            "                   controllable: false } ] },\n"
            "  p1: { project: 'p1', label: 'First', controllable: true,\n"
            "    services: [ { id: 'u1', label: 'U1', unit: 'u1.service', status: 'bogus',\n"
            "                   controllable: true } ] } } };\n"
            "await loadProjectServices();\n"
            "const html = box.innerHTML;\n"
            "const p1 = html.indexOf('data-project=\"p1\"');\n"
            "const p2 = html.indexOf('data-project=\"p2\"');\n"
            "console.log(JSON.stringify({\n"
            "  nameFallback: html.includes('Second'),\n"
            "  remoteFirstInRender: p2 < p1,\n"
            "  unknownPill: html.includes('ps-pill unknown'),\n"
            "  p1Disabled: (html.slice(p1, p2).match(/disabled/g) || []).length,\n"
            "  p2Disabled: (html.slice(p2).match(/disabled/g) || []).length }));\n")
        self.assertTrue(report["nameFallback"])
        self.assertTrue(report["remoteFirstInRender"])
        self.assertTrue(report["unknownPill"])
        self.assertEqual(report["p1Disabled"], 0)
        self.assertEqual(report["p2Disabled"], 3)


if __name__ == "__main__":
    unittest.main()
