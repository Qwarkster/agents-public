"""Mobile drive-first 4-tab shell (Option A): structure and behaviour contract.

Pins the production markup under system/agentsctl/static/panel/ (mirrored into
the legacy single-file shell), the touch/theme CSS contract, and the pure data
mapping/rendering helpers that turn the live /api/overview, /api/queue,
/api/messages, /api/metrics and /api/low-power responses into the Home, Queue
and Waiting screens.

Run with:  python3 -m unittest system.tests.test_mobile_drive_shell -v
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "system" / "agentsctl" / "static"
PANEL = STATIC / "panel"
INDEX = STATIC / "index.html"
SHELL = PANEL / "index.html"
CSS = PANEL / "panel.css"
JS = PANEL / "panel-notes-mobile.js"
NODE = shutil.which("node")
START = "// --8<-- mobile-drive:pure"
END = "// --8<-- end mobile-drive:pure"

TABS = ["home", "queue", "waiting", "send"]
SCREENS = ["ms-home", "ms-queue", "ms-waiting", "ms-send"]

HARNESS = r"""
const out = {};
// Priority mapping: numeric API values and string labels both normalize.
out.prio = [msPriority(0).key, msPriority(1).key, msPriority(2).key,
            msPriority(3).key, msPriority("urgent").key, msPriority("bogus").key];
// Send validation + subject/body split from the single task box.
out.sendEmpty = msSendBody({ task: "  ", to: "main" });
out.sendNoAgent = msSendBody({ task: "Do it", to: "" });
const send = msSendBody({ task: "Fix the thing\nDetails line 1\nDetails line 2",
                          to: "main", priority: "high", project: " agents " });
out.send = send;
out.sendBadPriority = msSendBody({ task: "x", to: "ops", priority: "bogus" }).body.priority;
// Project dropdown options: blank None option plus escaped slugs, no chips.
out.projectOptions = msProjectOptionsHTML(["agents", "ops"], "ops");
out.projectOptionsNone = msProjectOptionsHTML(["agents"], "missing");
out.projectOptionsEsc = msProjectOptionsHTML(["a\"b<c>"], "a\"b<c>");

// Projected claim order: priority DESC, created ASC, deferred rows last.
const now = Date.parse("2026-12-25T12:00:00Z");
const qraw = { defer: true, capacity: 4, agents: [{ name: "ops", queued: 4,
  running: 1, needs_input: 0, dead: 1, items: [
  { id: "qnormal", subject: "n", state: "queued", priority: 1,
    created_at: "2026-12-25T10:00:00Z", deferrable: true, deferred: false },
  { id: "qurgent", subject: "u", state: "queued", priority: 3,
    created_at: "2026-12-25T11:00:00Z", deferrable: true, deferred: false },
  { id: "qdeferred", subject: "d", state: "queued", priority: 3,
    created_at: "2026-12-25T09:00:00Z", deferrable: true, deferred: true,
    deferred_until: "2026-12-25T22:00:00Z" },
  { id: "runitem", subject: "r", state: "running", priority: 2,
    created_at: "2026-12-25T09:00:00Z" }
] }] };
const queued = msQueueQueued(qraw, now);
out.queuedIds = queued.map((q) => q.id);
out.queuedMeta = queued.map((q) => ({ prio: q.priority, label: q.priorityLabel,
  deferred: q.deferred, deferSupported: q.deferSupported }));

// Merged view from the live endpoint payloads.
const view = msBuildView({
  overview: { ts: "2026-12-25T12:00:00Z",
    stale_after: "2026-12-25T11:50:00Z", supervisor: { pid: 4321 },
    agents: [{ name: "main", role: "Chief of Staff" }, { name: "ops", role: "Ops" }],
    active: [
      { run_id: "run_a", agent: "ops", subject: "Do <b>work</b>",
        started_at: "2026-12-25T11:55:00Z", heartbeat_at: "2026-12-25T11:59:00Z" },
      { run_id: "run_stale", agent: "main", subject: "Stale run",
        started_at: "2026-12-25T11:00:00Z", heartbeat_at: "2026-12-25T10:00:00Z" }
    ] },
  queue: qraw,
  failed: { total: 2, messages: [{ id: "m_dead", state: "dead", recipient: "ops",
    subject: "Broken <img src=x onerror=1>", attempts: 2, max_attempts: 2,
    error: "boom <script>", priority: 2, created_at: "2026-12-25T10:00:00Z" }] },
  needs: { total: 1, messages: [{ id: "m_need", state: "needs_input",
    recipient: "main", subject: "Pick \"one\" & two", body: "long body",
    project: "agents", created_at: "2026-12-25T11:00:00Z" }] },
  metrics: { cost: { low_power: { enabled: true, agents: 2, max_agents: 4,
    cap: 2, engaged: true } } },
  state: { restart_pending: { queued: true, reason: "deploy <x>", target: "supervisor" } },
  details: { m_need: {
    message: { id: "m_need", recipient: "main", subject: "Pick \"one\" & two",
      body: "long body", project: "agents", created_at: "2026-12-25T11:00:00Z" },
    runs: [{ result: { questions: ["Which option?"] } }] } }
}, now);
out.viewCounts = view.counts;
out.viewCapacity = view.capacity;
out.viewLimit = { supported: view.limit.supported, agents: view.limit.agents,
  maxAgents: view.limit.maxAgents, engaged: view.limit.engaged, cap: view.limit.cap };
out.limitText = msLimitText(view.limit);
out.viewSupervisor = view.supervisorPid;
out.needsRow = view.needs[0];
out.staleFlags = view.running.map((r) => [r.id, r.stale]);

out.homeHTML = msHomeHTML(view);
out.queueHTML = msQueueHTML(view);
out.agentCounts = msAgentTaskCounts(view);
out.agentSummaryEmpty = msAgentSummaryHTML({});
out.waitingHTML = msWaitingHTML(view.needs);
out.failedHTML = msFailedCardHTML(view.failed[0]);
out.queuedHTML = msQueuedCardHTML(queued[0], 0);
const qNoDefer = JSON.parse(JSON.stringify(qraw));
delete qNoDefer.defer;
delete qNoDefer.capabilities;
out.queueNoDeferHTML = msQueueHTML(Object.assign({}, view, { queued: msQueueQueued(qNoDefer, now) }));

// Structured answer options (question objects and shared result options).
const optModel = msAnswerModel({
  message: { id: "m2", recipient: "pm", subject: "Ship?", body: "context",
    created_at: "2026-12-25T11:00:00Z" },
  runs: [{ result: { questions: [{ text: "Ship now?",
    options: [{ label: "Ship", value: "ship" }, { label: "Hold", value: "hold" }] }],
    summary: "Context summary" } }]
});
out.optModel = optModel;
out.optHTML = msWaitingHTML([{ id: "m2", agent: "pm", subject: "Ship?",
  context: optModel.context, questions: optModel.questions, options: optModel.options,
  created_at: "2026-12-25T11:00:00Z" }]);
const resOpts = msAnswerModel({ message: { id: "m3" },
  runs: [{ result: { questions: ["Go?"], answer_options: ["Yes", "No"] } }] });
out.resOpts = { questions: resOpts.questions, options: resOpts.options };
out.sharedOptHTML = msWaitingHTML([{ id: "m3", agent: "ops", subject: "Go?",
  questions: resOpts.questions, options: resOpts.options }]);

// Escaping in attributes and text.
out.escaped = msEsc("<a href=\"x\">'&");
out.injectModel = msAnswerModel({ message: { id: "m4", recipient: "ops", subject: "Q" },
  runs: [{ result: { questions: ["Pick?"], answer_options: [
    { label: "<b>Bad</b>", value: "x\" onmouseover=\"evil" }] } }] });
out.injectHTML = msWaitingHTML([{ id: "m4", agent: "ops", subject: "<img src=x onerror=1>",
  context: "<script>alert(1)</script>", questions: out.injectModel.questions,
  options: out.injectModel.options }]);

// Active Agents model: absent, disabled, absolute agents and legacy fallback.
out.limitMissing = msLimitModel({});
out.limitDisabled = msLimitModel({ cost: { low_power: { enabled: false,
  agents: 1, max_agents: 4, cap: 1 } } });
out.limitDisabledAbsent = msLimitModel({ cost: { low_power: { agents: 1,
  max_agents: 4, cap: 1 } } });
out.limitLegacy = msLimitModel({ cost: { low_power: { enabled: true,
  cap: 2, normal_cap: 4 } } });
out.limitOff = msLimitModel({ cost: { low_power: { enabled: true, agents: 0,
  max_agents: 4, cap: 0, engaged: true } } });
out.limitNotes = [msLimitText(view.limit), msLimitText(out.limitLegacy),
  msLimitText(out.limitOff)];
// Empty waiting state and empty queue state.
out.waitingEmpty = msWaitingHTML([]);
out.queueEmpty = msQueueHTML({ counts: {}, running: [], failed: [], queued: [] });
console.log(JSON.stringify(out));
"""


def _extract(html: str) -> str:
    start = html.index(START)
    return html[start:html.index(END, start)]


class MobileDriveStructureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")
        self.shell = SHELL.read_text(encoding="utf-8")
        self.css = CSS.read_text(encoding="utf-8")
        self.js = JS.read_text(encoding="utf-8")

    def test_shell_markup_has_four_tabs_and_four_screens(self) -> None:
        for text in (self.shell, self.html):
            self.assertIn('id="mapp"', text)
            self.assertIn('id="ms-modal"', text)
            self.assertIn('id="ms-toast"', text)
            tabs = re.findall(r'<button type="button" class="ms-tab[^"]*" data-ms-tab="([^"]+)"', text)
            self.assertEqual(tabs, TABS)
            self.assertEqual(sorted(re.findall(r'id="(ms-[a-z]+)" class="ms-screen', text)),
                             sorted(SCREENS))
            self.assertIn('id="ms-send-form"', text)
            self.assertIn('id="ms-task"', text)
            external = re.findall(r'(?:src|href)="(?:https?:)?//[^"]+"', text)
            self.assertEqual(external, [])

    def test_shell_ids_are_unique(self) -> None:
        ids = re.findall(r'\sid="([^"]+)"', self.shell)
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        self.assertEqual(dupes, [])

    def test_pure_block_is_identical_in_split_and_legacy_assets(self) -> None:
        split_block = _extract(self.js)
        self.assertIn(split_block, self.html)
        self.assertEqual(self.js.count(START), 1)
        self.assertEqual(self.html.count(START), 1)
        for name in ("msSendBody", "msBuildView", "msAnswerModel", "msHomeHTML",
                     "msQueueHTML", "msWaitingHTML", "msLowPowerModel_absent"):
            if name in ("msLowPowerModel_absent",):
                continue
            self.assertIn("function " + name, split_block)

    def test_mutations_use_the_existing_backend_routes(self) -> None:
        for route in ("/api/overview", "/api/queue?limit=100",
                      "/api/messages?state=needs_input&limit=50",
                      "/api/messages?state=dead,failed&limit=50",
                      "/api/projects", "/api/low-power", "/api/metrics?days=1",
                      "/api/state"):
            self.assertIn(route, self.js, route)
        for fragment in ("/cancel", "/retry", "/dismiss", "/answer",
                         "/defer", "/api/messages"):
            self.assertIn(fragment, self.js, fragment)
        self.assertIn('"/api/runs/"', self.js)
        self.assertIn('"/api/messages/"', self.js)
        self.assertIn('"/api/queue/"', self.js)

    def test_no_fake_controls_for_missing_backend_primitives(self) -> None:
        block = _extract(self.js)
        for absent in ('data-ms-act="pause"', 'data-ms-act="resume"',
                       'data-ms-act="pause-all"', 'data-ms-act="move-up"',
                       'data-ms-act="cancel-queued"'):
            self.assertNotIn(absent, block, absent)
        # The gap is named in the UI, not silently dropped.
        self.assertIn("Pause and resume of a running task need a backend endpoint", block)

    def test_mobile_screens_have_no_intro_header_or_lead(self) -> None:
        for text in (self.shell, self.html):
            for screen, label in (("ms-home", "Home"), ("ms-queue", "Queue"),
                                  ("ms-waiting", "Waiting on you"),
                                  ("ms-send", "Send work")):
                self.assertIn('id="%s" class="ms-screen' % screen, text)
                self.assertIn('aria-label="%s" tabindex="-1"' % label, text)
            body_start = text.index('id="mapp"')
            body_end = text.index('class="ms-tabbar"', body_start)
            mobile = text[body_start:body_end]
            self.assertNotIn("<h1", mobile)
            self.assertNotIn("ms-lead", mobile)
            for title in ("ms-home-title", "ms-queue-title", "ms-waiting-title",
                          "ms-send-title"):
                self.assertNotIn(title, mobile)

    def test_send_work_has_dropdowns_with_names_only(self) -> None:
        for text in (self.shell, self.html):
            form_start = text.index('id="ms-send-form"')
            form_end = text.index("</form>", form_start)
            form = text[form_start:form_end]
            self.assertIn('<label class="ms-field-label" for="ms-project">Project</label>', form)
            self.assertIn('<select id="ms-project" name="project" class="select-ctl"></select>', form)
            self.assertIn('<select id="ms-agent" name="to" class="select-ctl"></select>', form)
            self.assertNotIn("ms-project-chips", form)
            self.assertNotIn("ms-chip-row", form)
            self.assertNotIn("ms-agent-hint", form)
            self.assertNotIn("aria-describedby=\"ms-agent-hint", form)
            self.assertNotIn("ms-task-hint", form)
            self.assertNotIn("First line becomes the subject", form)
            self.assertIn('aria-describedby="ms-task-error"', form)
        self.assertNotIn("msProjectChipsHTML", self.js)
        self.assertNotIn("msSyncAgentHint", self.js)

    def test_mobile_css_contract_touch_targets_theme_and_overflow(self) -> None:
        gate = ('@media (max-width: 900px), (pointer: coarse) and (max-width: 1024px)')
        self.assertIn(gate, self.css)
        self.assertIn("body.mobile-drive > header,", self.css)
        self.assertIn("body.mobile-drive > main,", self.css)
        self.assertIn("body.mobile-drive > #mobile-tabs,", self.css)
        self.assertIn("body.mobile-drive > #mobile-bar { display: none !important; }", self.css)
        self.assertIn("#mapp .ms-main", self.css)
        self.assertIn("overflow-x: hidden;", self.css)
        self.assertIn("#mapp textarea, #mapp input, #mapp select", self.css)
        self.assertIn("font-size: 16px;", self.css)
        self.assertIn("min-height: 44px;", self.css)
        self.assertIn("width: 44px; height: 44px; min-height: 44px;", self.css)
        self.assertIn("min-height: 52px;", self.css)
        self.assertIn("position: sticky; bottom: 0;", self.css)
        self.assertIn('[data-ms-theme="light"]', self.css)
        self.assertIn('[data-ms-theme="dark"]', self.css)
        self.assertIn("prefers-reduced-motion: reduce", self.css)
        # Desktop gate must not leak: the base rule keeps #mapp hidden.
        self.assertIn("#mapp { display: none; }", self.css)

    def test_mobile_priority_tones_and_summary_use_theme_tokens(self) -> None:
        for rule in (
            "#mapp .ms-badge.urgent { color: var(--ms-bad);",
            "#mapp .ms-badge.high { color: var(--ms-warn);",
            "#mapp .ms-badge.low { color: var(--ms-dim); border-style: dashed; }",
            "#mapp .ms-seg button[data-ms-priority=\"urgent\"] { color: var(--ms-bad); }",
            "#mapp .ms-seg button[data-ms-priority=\"high\"] { color: var(--ms-warn); }",
            "#mapp .ms-seg button[data-ms-priority=\"normal\"] { color: var(--ms-fg); }",
        ):
            self.assertIn(rule, self.css)
        # Both themes define the tokens these rules read.
        for theme in ("dark", "light"):
            self.assertIn('[data-ms-theme="' + theme + '"]', self.css)


@unittest.skipUnless(NODE, "node is required to exercise the mobile drive helpers")
class MobileDrivePureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        html = JS.read_text(encoding="utf-8")
        block = _extract(html)
        proc = subprocess.run(
            [NODE, "-e", block + "\n" + HARNESS],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError("mobile drive harness failed:\n" + (proc.stderr or proc.stdout))
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_priority_mapping(self) -> None:
        self.assertEqual(self.out["prio"], ["low", "normal", "high", "urgent", "urgent", "normal"])

    def test_send_validation_and_first_line_subject(self) -> None:
        self.assertFalse(self.out["sendEmpty"]["ok"])
        self.assertIn("task", self.out["sendEmpty"]["error"])
        self.assertFalse(self.out["sendNoAgent"]["ok"])
        self.assertIn("agent", self.out["sendNoAgent"]["error"])
        send = self.out["send"]
        self.assertTrue(send["ok"])
        self.assertEqual(send["body"], {
            "to": "main", "type": "task", "priority": "high", "project": "agents",
            "subject": "Fix the thing", "body": "Details line 1\nDetails line 2",
        })
        self.assertEqual(self.out["sendBadPriority"], "normal")

    def test_queued_order_and_meta(self) -> None:
        self.assertEqual(self.out["queuedIds"], ["qurgent", "qnormal", "qdeferred"])
        meta = self.out["queuedMeta"]
        self.assertEqual(meta[0]["label"], "Urgent")
        self.assertFalse(meta[0]["deferred"])
        self.assertTrue(meta[2]["deferred"])
        self.assertTrue(meta[0]["deferSupported"])

    def test_build_view_counts_capacity_limit_and_stale(self) -> None:
        counts = self.out["viewCounts"]
        self.assertEqual(counts["running"], 2)
        self.assertEqual(counts["queued"], 4)  # per-agent counter is authoritative
        self.assertEqual(counts["failed"], 2)
        self.assertEqual(counts["needs"], 1)
        self.assertEqual(self.out["viewCapacity"], 4)
        self.assertEqual(self.out["viewLimit"], {
            "supported": True, "agents": 2, "maxAgents": 4,
            "engaged": True, "cap": 2})
        self.assertEqual(self.out["limitText"], "2 of 4 agents active")
        self.assertEqual(self.out["viewSupervisor"], 4321)
        self.assertEqual(self.out["staleFlags"], [["run_a", False], ["run_stale", True]])
        needs = self.out["needsRow"]
        self.assertEqual(needs["id"], "m_need")
        self.assertEqual(needs["agent"], "main")
        self.assertEqual(needs["questions"][0]["text"], "Which option?")
        self.assertEqual(needs["questions"][0]["options"], [])
        self.assertEqual(needs["context"], "long body")

    def test_home_queue_waiting_render_real_controls(self) -> None:
        home = self.out["homeHTML"]
        self.assertIn('data-ms-act="cancel-run" data-ms-id="run_a"', home)
        self.assertIn('data-ms-act="retry" data-ms-id="m_dead"', home)
        self.assertIn('data-ms-act="dismiss-failed" data-ms-id="m_dead"', home)
        self.assertIn('data-ms-act="limit-open"', home)
        self.assertIn("Active Agents", home)
        self.assertIn("2 of 4 agents active", home)
        self.assertNotIn("50%", home)
        self.assertIn('data-ms-value="waiting"', home)
        self.assertIn('data-ms-value="send"', home)
        self.assertIn("1 waiting on you", home)
        self.assertIn("Restart queued", home)
        self.assertNotIn('data-ms-act="pause"', home)
        queue = self.out["queueHTML"]
        self.assertIn('data-ms-act="defer" data-ms-id="qurgent"', queue)
        self.assertIn('data-ms-value="0"', queue)  # Clear defer on held row
        self.assertNotIn('data-ms-act="defer" data-ms-id="runitem"', queue)
        self.assertNotIn('class="ms-legend"', queue)
        self.assertNotIn("no badge = Normal", queue)
        self.assertNotIn("ms-foot-note", queue)
        # Per-agent task summary: live running/queued/failed rows, plain text.
        self.assertIn('class="ms-agent-summary" role="group" aria-label="Tasks by agent"', queue)
        self.assertIn("ops: 5", queue)  # 1 running + 3 queued + 1 failed
        self.assertIn("main: 1", queue)
        self.assertNotIn('class="ms-badge', queue[queue.index("ms-agent-summary"):
                                                     queue.index("ms-agent-summary") + 400])
        self.assertIn('ms-badge urgent">Urgent', queue)
        waiting = self.out["waitingHTML"]
        self.assertIn('data-ms-act="answer-reply" data-ms-id="m_need"', waiting)
        self.assertIn('data-ms-act="dismiss-waiting" data-ms-id="m_need"', waiting)
        self.assertIn('data-ms-reply="m_need"', waiting)
        self.assertIn("Which option?", waiting)
        self.assertIn("Send answer", waiting)
        self.assertNotIn('data-ms-act="pause"', waiting)

    def test_queue_without_defer_support_omits_defer_button(self) -> None:
        self.assertNotIn('data-ms-act="defer"', self.out["queueNoDeferHTML"])

    def test_project_dropdown_and_agent_summary_helpers(self) -> None:
        self.assertEqual(
            self.out["projectOptions"],
            '<option value="">No project</option>'
            '<option value="agents">agents</option>'
            '<option value="ops" selected>ops</option>')
        self.assertEqual(
            self.out["projectOptionsNone"],
            '<option value="">No project</option>'
            '<option value="agents">agents</option>')
        self.assertEqual(
            self.out["projectOptionsEsc"],
            '<option value="">No project</option>'
            '<option value="a&quot;b&lt;c&gt;" selected>a&quot;b&lt;c&gt;</option>')
        self.assertEqual(self.out["agentCounts"],
                         [{"agent": "ops", "count": 5}, {"agent": "main", "count": 1}])
        self.assertEqual(self.out["agentSummaryEmpty"], "")
        summary = self.out["queueHTML"]
        self.assertNotIn("ms-chip", summary)
        self.assertNotIn("ms-legend", summary)
        self.assertNotIn("ms-foot-note", summary)

    def test_structured_options_render_one_tap_answers(self) -> None:
        opt = self.out["optModel"]
        self.assertEqual(opt["questions"][0]["text"], "Ship now?")
        self.assertEqual(opt["questions"][0]["options"], [
            {"label": "Ship", "value": "ship"}, {"label": "Hold", "value": "hold"}])
        self.assertEqual(opt["context"], "Context summary")
        html = self.out["optHTML"]
        self.assertIn('data-ms-act="answer-option" data-ms-id="m2" data-ms-value="ship"', html)
        self.assertIn('data-ms-act="answer-option" data-ms-id="m2" data-ms-value="hold"', html)
        res = self.out["resOpts"]
        self.assertEqual(res["options"], [{"label": "Yes", "value": "Yes"},
                                          {"label": "No", "value": "No"}])
        shared = self.out["sharedOptHTML"]
        self.assertIn('data-ms-value="Yes"', shared)
        self.assertIn('data-ms-value="No"', shared)

    def test_every_interpolated_value_is_escaped(self) -> None:
        self.assertEqual(self.out["escaped"], "&lt;a href=&quot;x&quot;&gt;&#39;&amp;")
        home = self.out["homeHTML"]
        self.assertIn("Do &lt;b&gt;work&lt;/b&gt;", home)
        self.assertIn("deploy &lt;x&gt;", home)
        failed = self.out["failedHTML"]
        self.assertIn("Broken &lt;img src=x onerror=1&gt;", failed)
        self.assertIn("boom &lt;script&gt;", failed)
        self.assertNotIn("<img", failed)
        self.assertNotIn("<script", failed)
        waiting = self.out["waitingHTML"]
        self.assertIn("Pick &quot;one&quot; &amp; two", waiting)
        self.assertNotIn("<img", self.out["injectHTML"])
        self.assertNotIn("<script>", self.out["injectHTML"])
        self.assertNotIn("<b>Bad</b>", self.out["injectHTML"])
        self.assertIn("&lt;img src=x onerror=1&gt;", self.out["injectHTML"])
        self.assertIn('data-ms-value="x&quot; onmouseover=&quot;evil"', self.out["injectHTML"])
        self.assertIn("&lt;b&gt;Bad&lt;/b&gt;", self.out["injectHTML"])

    def test_low_power_limit_model_and_active_agents(self) -> None:
        self.assertFalse(self.out["limitMissing"]["supported"])
        # enabled false/absent hides the control on mobile too.
        self.assertFalse(self.out["limitDisabled"]["supported"])
        self.assertFalse(self.out["limitDisabledAbsent"]["supported"])
        legacy = self.out["limitLegacy"]
        self.assertTrue(legacy["supported"])
        self.assertEqual(legacy["agents"], 2)
        self.assertEqual(legacy["maxAgents"], 4)
        self.assertEqual(self.out["limitOff"]["agents"], 0)
        self.assertTrue(self.out["limitOff"]["engaged"])
        self.assertEqual(self.out["limitNotes"], [
            "2 of 4 agents active", "2 of 4 agents active",
            "0 of 4 agents active · off"])
        # Mobile posts the absolute count and renders a range slider.
        js = JS.read_text(encoding="utf-8")
        self.assertIn('post("/api/low-power", { agents: n })', js)
        self.assertIn('type="range" id="ms-limit-slider"', js)
        self.assertNotIn("MS_LIMIT_PERCENTAGES", js)
        self.assertNotIn("msLimitCap", js)
        self.assertNotIn("{ percentage:", js)

    def test_empty_states(self) -> None:
        waiting = self.out["waitingEmpty"]
        self.assertIn("caught up", waiting)
        self.assertIn('data-ms-act="nav" data-ms-value="home"', waiting)
        queue = self.out["queueEmpty"]
        self.assertIn("Queue is empty", queue)
        self.assertIn('data-ms-value="send"', queue)


if __name__ == "__main__":
    unittest.main()
