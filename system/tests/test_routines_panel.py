"""Routines panel: human-readable view of agent schedules and routines.

The panel is a normal dock section (id ``routines``) with the one-time
``routinesSeen`` opt-in gate: a fresh browser seeds it into a container, while
an older payload keeps it in the Add Panel menu until the human adds it. It is
read-only and paints live state from ``GET /api/routines``, which combines the
committed schedule specs with the runtime DB and ``scheduler.plan``.

Coverage layers:

* markup/registration: ``routines`` is in PANELS, default placement w3, the
  seed gate and every reveal path opts in; panel markup lives inside the dock
  and the script boot wires it;
* CSS: theme-token-only colours, mobile 600px rules and wrapping;
* endpoint: combined shape (human cadence, subject/job, type, note, live
  state, next/last run, deferral, location/window); the rejected invalid cron
  route keeps a valid sibling; the empty-config route returns an empty list;
* node boot of the real pure block: grouped order (disabled/other-site never
  bury active rows), escaping, deferral and error rendering, empty and load
  error states.

Run with::

    python3 -m unittest system.tests.test_routines_panel -v
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "system" / "agentsctl" / "static" / "index.html"
SPLIT_ROUTINES = (
    ROOT / "system" / "agentsctl" / "static" / "panel" / "panel-routines.js")
NODE = shutil.which("node")

sys.path.insert(0, str(ROOT / "system"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentsctl import config, db, routines, scheduler, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, PeakWindow, Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

PURE_START = "// --8<-- routines:pure"
PURE_END = "// --8<-- end routines:pure"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _block(source: str, start: str, end: str) -> str:
    index = source.index(start)
    return source[index:source.index(end, index)]


class RoutinesMarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = _html()

    def test_panel_is_registered_with_one_workspace_and_a_seed_gate(self) -> None:
        panels = _block(self.html, "const PANELS = [", "];")
        self.assertIn('"routines"', panels)
        placement = _block(self.html, "const DEFAULT_PLACEMENT = {", "};")
        self.assertIn('routines: "w3"', placement)
        seed = _block(self.html, "function applyDefaultBoxes", "function addBox")
        self.assertIn(
            '!(id === "routines" && !dock.routinesSeen)', seed)
        fresh = _block(self.html, "function loadDock", "if (WORKSPACES.indexOf(raw.workspace)")
        self.assertIn("dock.routinesSeen = true;", fresh)
        load = _block(self.html, "function loadDock", "function saveDock")
        self.assertIn("dock.routinesSeen = raw.routinesSeen === true ||", load)
        self.assertIn("!!(raw.boxParent && raw.boxParent.routines);", load)
        # Every reveal path opts the new panel in before the paint.
        for name, end, needle in (
                ("function movePanelIntoBox", "// Closing a container unboxes",
                 'if (panelId === "routines") dock.routinesSeen = true;'),
                ("function startChipDrag", "function endChipDrag",
                 'if (id === "routines") dock.routinesSeen = true;'),
                ("function assignPanel", "function applyFollowWidth",
                 'if (id === "routines") dock.routinesSeen = true;'),
                ("function showPanelOn", "function selectDockPanel",
                 'if (id === "routines") dock.routinesSeen = true;'),
                ("function selectDockPanel", "function workspaceSummary",
                 'if (id === "routines") dock.routinesSeen = true;')):
            self.assertIn(needle, _block(self.html, name, end), name)

    def test_panel_markup_is_inside_the_dock_with_controls(self) -> None:
        left = _block(self.html, '<section id="left"', "</section>")
        start = left.index('id="routines-panel"')
        panel = left[start - 30:left.index('<div class="ws-empty" id="ws-empty"',
                                           start + 30)]
        self.assertIn('id="routines-panel" data-panel="routines" data-name="Routines"',
                      panel)
        self.assertEqual(self.html.count('id="routines-panel"'), 1)
        self.assertIn('class="panel-head"', panel)
        self.assertIn('<h2>Routines', panel)
        self.assertIn('id="routines-refresh"', panel)
        self.assertIn('id="routines-summary"', panel)
        self.assertIn('id="routines-status"', panel)
        self.assertIn('id="routines-list"', panel)
        self.assertNotRegex(panel, r"\son[a-z]+=")
        self.assertEqual(len(re.findall(r"\bpanel-body\b", panel)), 1)
        self.assertIn("initRoutines", self.html)
        self.assertIn("initRoutines();", self.html)

    def test_css_uses_theme_tokens_and_mobile_rules(self) -> None:
        css = _block(self.html, "/* ---- Routines:", "/* ---- History:")
        for needle in (".routines-body {", ".rt-cards {", ".rt-card {",
                       ".rt-pill {", ".rt-title {", ".rt-more {",
                       "@media (max-width: 600px)", "overflow-wrap: anywhere;",
                       "min-width: 0;", "grid-template-columns: minmax(0, 1fr);"):
            self.assertIn(needle, css)
        # Light/dark safe: every colour is a theme variable, never a literal.
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", css))

    def test_live_source_is_the_single_routines_api(self) -> None:
        self.assertIn('const ROUTINES_API = "/api/routines";', self.html)
        self.assertIn('ENDPOINT = "/api/routines"', (
            ROOT / "system" / "agentsctl" / "routines.py").read_text(encoding="utf-8"))

    def test_split_asset_carries_the_same_block(self) -> None:
        legacy = _block(self.html, PURE_START, PURE_END)
        split = _block(SPLIT_ROUTINES.read_text(encoding="utf-8"),
                       PURE_START, PURE_END)
        self.assertEqual(split, legacy)


NODE_PRELUDE = r"""
const calls = [];
let nextResponse = null;
let loadError = "";
async function api(path, opts) {
  calls.push(path);
  if (loadError) throw new Error(loadError);
  return JSON.parse(JSON.stringify(nextResponse));
}
const esc = (s) => String(s == null ? "" : s);
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const escHtml = (s) => esc(s).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
class Element {
  constructor() { this.className = ""; this.innerHTML = ""; this.textContent = "";
    this.disabled = false; this.listeners = {}; }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get innerHTML() { return this._html || ""; }
  set innerHTML(v) { this._html = String(v); }
  classList = { remove() {}, add() {}, toggle() {} };
}
const els = {
  "#routines-list": new Element(),
  "#routines-summary": new Element(),
  "#routines-status": new Element(),
  "#routines-count": new Element(),
  "#routines-refresh": new Element(),
  "#routines": new Element(),
};
function $(sel) { return els[sel] || null; }
"""


class RoutinesPureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pure = _block(_html(), PURE_START, PURE_END)

    def _run(self, body: str) -> dict:
        if not NODE:
            self.skipTest("node is required for the routines block")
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

    PAYLOAD = (
        "const payload = { ok: true, site: 'home',\n"
        "  window: { always_on: true, days: ['mon'], start: '00:00', end: '24:00', tz: 'UTC' },\n"
        "  open: true, next_open: null, routines: [\n"
        "  { id: 'r1', agent: 'main', title: 'Standup: review org state',\n"
        "    subject: 'Standup: review org state', job: null, type: 'task', priority: 'normal',\n"
        "    enabled: true, live_enabled: true, state: 'scheduled',\n"
        "    next_run: '2026-12-27T18:00:00Z', last_run: '2026-12-27T17:15:00Z',\n"
        "    deferred: false, deferred_by_window: false, deferred_from: null, deferred_to: null,\n"
        "    cadence: { kind: 'every', human: 'every 45 minutes', every: '45m', cron: null, tz: null },\n"
        "    location: null, outside_window: false, note: null, error: null },\n"
        "  { id: 'r2', agent: 'ops', title: 'Office catch-up',\n"
        "    subject: 'Office catch-up', job: null, type: 'task', priority: 'low',\n"
        "    enabled: true, live_enabled: false, state: 'other-location',\n"
        "    next_run: null, last_run: null,\n"
        "    deferred: false, deferred_by_window: false, deferred_from: null, deferred_to: null,\n"
        "    cadence: { kind: 'cron', human: 'Weekly on Monday at 07:30 (America/New_York)',\n"
        "      every: null, cron: '30 7 * * mon', tz: 'America/New_York' },\n"
        "    location: 'office', outside_window: true, note: null, error: null },\n"
        "  { id: 'r3', agent: 'main', title: 'Paused <script>alert(1)</script> & more',\n"
        "    subject: 'Paused <script>alert(1)</script> & more', job: null, type: 'report', priority: 'normal',\n"
        "    enabled: false, live_enabled: false, state: 'disabled',\n"
        "    next_run: null, last_run: '2026-12-20T12:00:00Z',\n"
        "    deferred: false, deferred_by_window: false, deferred_from: null, deferred_to: null,\n"
        "    cadence: { kind: 'cron', human: 'Daily at 06:00 (UTC)', every: null, cron: '0 6 * * *', tz: 'UTC' },\n"
        "    location: null, outside_window: true, note: 'Note with <b>markup</b>',\n"
        "    error: null },\n"
        "  { id: 'r4', agent: 'ops', title: 'Deferred canary',\n"
        "    subject: 'Deferred canary', job: 'panel-static-shadow', type: 'task', priority: 'low',\n"
        "    enabled: true, live_enabled: true, state: 'scheduled',\n"
        "    next_run: '2026-12-27T19:00:00Z', last_run: '2026-12-27T17:00:00Z',\n"
        "    deferred: true, deferred_by_window: false,\n"
        "    deferred_from: '2026-12-27T18:30:00Z', deferred_to: '2026-12-27T19:00:00Z',\n"
        "    cadence: { kind: 'every', human: 'every 15 minutes', every: '15m', cron: null, tz: null },\n"
        "    location: 'home', outside_window: false, note: null, error: null },\n"
        "  { id: 'r5', agent: 'ops', title: 'Broken cron',\n"
        "    subject: 'Broken cron', job: null, type: 'task', priority: 'normal',\n"
        "    enabled: true, live_enabled: true, state: 'invalid',\n"
        "    next_run: null, last_run: null,\n"
        "    deferred: false, deferred_by_window: false, deferred_from: null, deferred_to: null,\n"
        "    cadence: { kind: 'cron', human: 'cron nope (UTC)', every: null, cron: 'nope', tz: 'UTC' },\n"
        "    location: null, outside_window: false, note: null, error: 'invalid cron expression' } ] };\n"
    )

    def test_render_groups_active_first_and_escapes_values(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadRoutines();\n"
            "const html = els['#routines-list'].innerHTML;\n"
            "const groups = Array.from(html.matchAll(/data-routines-group=\"([^\"]+)\"/g))\n"
            "  .map((m) => m[1]);\n"
            "console.log(JSON.stringify({ html, groups,\n"
            "  cards: (html.match(/<article class=\"rt-card/g) || []).length,\n"
            "  scripts: (html.match(/<script/g) || []).length,\n"
            "  escapedTitle: html.includes('Paused &lt;script&gt;alert(1)&lt;/script&gt; &amp; more'),\n"
            "  escapedNote: html.includes('Note with &lt;b&gt;markup&lt;/b&gt;'),\n"
            "  deferral: html.includes('Deferred') && html.includes('off-peak window'),\n"
            "  error: html.includes('invalid cron expression'),\n"
            "  cadence: html.includes('every 45 minutes') &&\n"
            "           html.includes('Weekly on Monday at 07:30 (America/New_York)'),\n"
            "  otherSite: html.includes('office only') && html.includes('Runs on office only'),\n"
            "  counts: els['#routines-count'].textContent,\n"
            "  summary: els['#routines-summary'].innerHTML,\n"
            "  calls }));\n")
        self.assertEqual(report["groups"],
                         ["scheduled", "invalid", "other-location", "disabled"])
        self.assertEqual(report["cards"], 5)
        self.assertEqual(report["scripts"], 0)
        self.assertTrue(report["escapedTitle"])
        self.assertTrue(report["escapedNote"])
        self.assertTrue(report["deferral"])
        self.assertTrue(report["error"])
        self.assertTrue(report["cadence"])
        self.assertTrue(report["otherSite"])
        self.assertIn("2 active", report["counts"])
        self.assertIn("disabled", report["counts"])
        self.assertIn("Site home", report["summary"])
        self.assertEqual(report["calls"], ["/api/routines"])

    def test_disabled_and_other_site_never_bury_active_rows(self) -> None:
        report = self._run(
            self.PAYLOAD +
            "nextResponse = payload;\n"
            "await loadRoutines();\n"
            "const html = els['#routines-list'].innerHTML;\n"
            "const ids = (group) => {\n"
            "  const start = html.indexOf('data-routines-group=\"' + group + '\"');\n"
            "  const end = html.indexOf('</section>', start);\n"
            "  return Array.from(html.slice(start, end).matchAll(/data-routine-id=\"([^\"]+)\"/g))\n"
            "    .map((m) => m[1]);\n"
            "};\n"
            "const groups = Array.from(html.matchAll(/data-routines-group=\"([^\"]+)\"/g))\n"
            "  .map((m) => m[1]);\n"
            "console.log(JSON.stringify({ groups,\n"
            "  active: ids('scheduled'), invalid: ids('invalid'),\n"
            "  other: ids('other-location'), disabled: ids('disabled') }));\n")
        self.assertEqual(report["groups"],
                         ["scheduled", "invalid", "other-location", "disabled"])
        # Active rows sort by next_run; disabled/other-site never mix in.
        self.assertEqual(report["active"], ["r1", "r4"])
        self.assertEqual(report["invalid"], ["r5"])
        self.assertEqual(report["other"], ["r2"])
        self.assertEqual(report["disabled"], ["r3"])

    def test_empty_state_and_load_error(self) -> None:
        report = self._run(
            "nextResponse = { ok: true, site: 'home', routines: [],\n"
            "  window: { always_on: true }, open: true };\n"
            "await loadRoutines();\n"
            "const empty = els['#routines-list'].innerHTML;\n"
            "loadError = 'boom';\n"
            "nextResponse = null;\n"
            "await loadRoutines({ force: true });\n"
            "console.log(JSON.stringify({ empty,\n"
            "  error: els['#routines-list'].innerHTML,\n"
            "  status: els['#routines-status'].textContent }));\n")
        self.assertIn("No routines are configured.", report["empty"])
        self.assertNotIn("rt-card", report["empty"])
        # A failed refresh keeps the last good paint and says so.
        self.assertIn("Refresh failed: boom", report["error"])
        self.assertIn("Refresh failed: boom", report["status"])

    def test_empty_fresh_render_has_no_stale_loading(self) -> None:
        report = self._run(
            "nextResponse = { ok: true, site: 'home', routines: [],\n"
            "  window: { always_on: true }, open: true };\n"
            "await loadRoutines();\n"
            "console.log(JSON.stringify({ html: els['#routines-list'].innerHTML,\n"
            "  status: els['#routines-status'].textContent }));\n")
        self.assertNotIn("loading…", report["html"])
        self.assertEqual(report["status"], "")


class RoutinesEndpointTests(unittest.TestCase):
    """GET /api/routines combines schedule specs and live scheduler state."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))
        self.now = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        for httpd in reversed(self._servers):
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def _org(self, specs: list[dict], *, peak: PeakWindow | None = None) -> Org:
        return Org(
            agents={"main": AgentConfig(name="main", role="lead"),
                    "ops": AgentConfig(name="ops", role="ops"),
                    "pm": AgentConfig(name="pm", role="pm")},
            projects={},
            schedules=specs,
            defaults={},
            source=self.home / "system" / "config" / "org.json",
            peak_window=peak,
        )

    def _serve(self, org: Org, *, token: str | None = None, lan: bool = False) -> str:
        env = {"AGENTS_LOCATION": "home"}
        if token:
            env["AGENTS_WEB_TOKEN"] = token
        settings = Settings(home=self.home, file_env={}, env=env)
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {
            "settings": settings, "org": org, "routines_now": self.now})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def _get(self, url: str, token: str | None = None):
        headers = {"X-Agents-Token": token} if token else {}
        try:
            with self._opener.open(Request(url, headers=headers), timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_endpoint_combines_specs_and_live_state(self) -> None:
        specs = [
            {"id": "sched_health", "agent": "main", "every": "45m",
             "enabled": True, "type": "task", "priority": "normal",
             "subject": "Standup: review org state", "job": "unused"},
            {"id": "sched_night", "agent": "ops", "cron": "30 7 * * mon",
             "tz": "America/New_York", "location": "home", "enabled": True,
             "type": "task", "priority": "low", "subject": "Night job",
             "note": "Long note here", "outside_window": True},
            {"id": "sched_office", "agent": "ops", "every": "20m",
             "location": "office", "enabled": True, "type": "task",
             "priority": "normal", "subject": "Office catch-up"},
            {"id": "sched_paused", "agent": "pm", "cron": "0 6 * * *",
             "tz": "UTC", "enabled": False, "type": "report",
             "priority": "normal", "subject": "Paused report"},
            {"id": "sched_broken", "agent": "main", "cron": "nope",
             "tz": "UTC", "enabled": True, "type": "task",
             "priority": "normal", "subject": "Broken cron"},
            {"id": "sched_deferred", "agent": "ops", "every": "15m",
             "enabled": True, "type": "task", "priority": "low",
             "subject": "Canary", "job": "panel-static-shadow"},
            {"id": "sched_job", "agent": "ops", "every": "30m",
             "enabled": True, "type": "task", "priority": "low",
             "job": "dead-settle", "note": "Zero-LLM settlement"},
        ]
        peak = PeakWindow(days=(0, 1, 2, 3, 4), windows=((60, 1200),),
                          tz="UTC", defer_scheduled=True, relevant=True)
        org = self._org(specs, peak=peak)
        # Seed the live table so last_run and a live next_run come from the DB.
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sched_health", "main", db.dumps(specs[0]),
             "2026-12-28T15:45:00Z", "2026-12-28T14:15:00Z", 1,
             "2026-12-28T15:00:00Z"),
        )
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sched_deferred", "ops", db.dumps(specs[5]),
             "2026-12-28T20:00:00Z", None, 1, "2026-12-28T15:00:00Z"),
        )
        self.conn.commit()
        base = self._serve(org)
        status, body = self._get(base + "/api/routines")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["api_version"], 1)
        self.assertEqual(body["site"], "home")
        self.assertEqual(len(body["routines"]), len(specs))
        by_id = {row["id"]: row for row in body["routines"]}
        health = by_id["sched_health"]
        self.assertEqual(health["title"], "Standup: review org state")
        self.assertEqual(health["agent"], "main")
        self.assertEqual(health["type"], "task")
        self.assertEqual(health["cadence"]["kind"], "every")
        self.assertEqual(health["cadence"]["human"], "every 45 minutes")
        self.assertEqual(health["state"], "scheduled")
        self.assertEqual(health["next_run"], "2026-12-28T15:45:00Z")
        self.assertEqual(health["last_run"], "2026-12-28T14:15:00Z")
        self.assertTrue(health["enabled"])

        night = by_id["sched_night"]
        self.assertEqual(night["cadence"]["human"],
                         "Weekly on Monday at 07:30 (America/New_York)")
        self.assertEqual(night["cadence"]["cron"], "30 7 * * mon")
        self.assertTrue(night["outside_window"])
        self.assertEqual(night["note"], "Long note here")

        office = by_id["sched_office"]
        self.assertEqual(office["state"], "other-location")
        self.assertEqual(office["cadence"]["human"], "every 20 minutes")

        paused = by_id["sched_paused"]
        self.assertEqual(paused["state"], "disabled")
        self.assertFalse(paused["enabled"])

        broken = by_id["sched_broken"]
        self.assertEqual(broken["state"], "invalid")
        self.assertTrue(broken["error"])

        deferred = by_id["sched_deferred"]
        self.assertTrue(deferred["deferred"])
        self.assertTrue(deferred["deferred_by_window"])
        self.assertTrue(deferred["deferred_from"])
        self.assertEqual(deferred["deferred_to"], deferred["next_run"])

        job = by_id["sched_job"]
        self.assertEqual(job["title"], "Settle dead and failed rows")
        self.assertEqual(job["cadence"]["human"], "every 30 minutes")
        self.assertEqual(job["note"], "Zero-LLM settlement")

        self.assertEqual(body["counts"]["total"], len(specs))
        self.assertEqual(body["counts"]["invalid"], 1)
        self.assertEqual(body["counts"]["other_location"], 1)
        self.assertEqual(body["counts"]["disabled"], 1)
        self.assertEqual(body["counts"]["deferred"], 4)

    def test_empty_config_returns_an_empty_routine_list(self) -> None:
        org = self._org([])
        base = self._serve(org)
        status, body = self._get(base + "/api/routines")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["routines"], [])
        self.assertEqual(body["counts"]["total"], 0)
        self.assertEqual(body["counts"]["active"], 0)
        self.assertIn("window", body)
        self.assertEqual(body["site"], "home")

    def test_endpoint_requires_the_panel_token_for_lan_peers(self) -> None:
        org = self._org([
            {"id": "sched_a", "agent": "main", "every": "15m",
             "enabled": True, "type": "task", "subject": "Tick"},
        ])
        base = self._serve(org, token="panel-secret", lan=True)
        status, _ = self._get(base + "/api/routines")
        self.assertEqual(status, 401)
        status, body = self._get(base + "/api/routines", token="panel-secret")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["routines"]), 1)

    def test_shipped_schedules_produce_a_human_readable_catalogue(self) -> None:
        shipped = json.loads(
            (ROOT / "system" / "config" / "schedules.json").read_text(encoding="utf-8"))
        org = self._org(shipped)
        payload = routines.payload(org, self.settings, now=self.now)
        self.assertEqual(len(payload["routines"]), len(shipped))
        for row in payload["routines"]:
            self.assertTrue(row["cadence"]["human"])
            self.assertNotIn("cron ", row["cadence"]["human"])
            self.assertTrue(row["title"])
            self.assertIn(row["state"],
                          ("scheduled", "invalid", "other-location", "disabled"))
        titles = [row["title"] for row in payload["routines"]]
        self.assertTrue(all("<" not in title for title in titles))


class RoutinesCadenceTests(unittest.TestCase):
    def test_interval_and_cron_wording(self) -> None:
        self.assertEqual(routines.every_human("15m"), "every 15 minutes")
        self.assertEqual(routines.every_human("1h"), "every 1 hour")
        self.assertEqual(routines.every_human("6h"), "every 6 hours")
        self.assertEqual(routines.cron_human("10 6 * * *", "America/New_York"),
                         "Daily at 06:10 (America/New_York)")
        self.assertEqual(routines.cron_human("5 8 * * tue", "UTC"),
                         "Weekly on Tuesday at 08:05 (UTC)")
        self.assertEqual(routines.cron_human("0 8-17 * * mon-fri", "Etc/GMT+5"),
                         "Weekdays (Mon-Fri) every hour from 08:00 to 17:00 (Etc/GMT+5)")
        self.assertEqual(routines.cron_human("17 9 25 12 *", "UTC"),
                         "Yearly on December 25 at 09:17 (UTC)")
        self.assertIn("cron nope", routines.cron_human("nope", "UTC"))

    def test_job_label_fallback(self) -> None:
        self.assertEqual(routines._job_label("dead-settle"),
                         "Settle dead and failed rows")
        self.assertEqual(routines._job_label("mystery-job"), "Mystery job")


if __name__ == "__main__":
    unittest.main()
