"""Mobile drive-first 5-tab shell (Option A): structure and behaviour contract.

Pins the production markup under system/agentsctl/static/panel/ (mirrored into
the legacy single-file shell), the touch/theme CSS contract, and the pure data
mapping/rendering helpers that turn the live /api/overview, /api/queue,
/api/messages, /api/metrics and /api/low-power responses into the Home, Queue,
Info and Waiting screens.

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

TABS = ["home", "queue", "info", "waiting", "send"]
SCREENS = ["ms-home", "ms-queue", "ms-info", "ms-waiting", "ms-send"]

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
out.sendLow = msSendBody({ task: "x", to: "ops", priority: "low" }).body.priority;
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
  deferred: q.deferred, deferredUntil: q.deferred_until }));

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

// Pause/resume shape from the ops overview payload: paused rows stay visible
// (not stale), pausing rows disable the pause button.
const pausedView = msBuildView({
  overview: { ts: "2026-12-25T12:00:00Z", supervisor: { pid: 4321 },
    active: [
      { run_id: "run_p", agent: "ops", subject: "Paused task",
        started_at: "2026-12-25T11:00:00Z", heartbeat_at: "2026-12-25T11:10:00Z",
        status: "paused", paused: true, pausing: false,
        paused_at: "2026-12-25T11:20:00Z", message_state: "paused", resumable: true },
      { run_id: "run_pausing", agent: "main", subject: "Pausing task",
        started_at: "2026-12-25T11:55:00Z", heartbeat_at: "2026-12-25T11:59:00Z",
        status: "running", paused: false, pausing: true }
    ] }
}, now);
out.pausedRun = pausedView.running[0];
out.pausedRunHTML = msRunCardHTML(pausedView.running[0]);
out.pausingRunHTML = msRunCardHTML(pausedView.running[1]);
out.queuedEscHTML = msQueuedCardHTML({ id: "q\"<b>x", subject: "Q",
  state: "queued", deferred: true, deferred_until: "2026-12-25T22:00:00Z" }, 0);

out.homeHTML = msHomeHTML(view);
out.queueHTML = msQueueHTML(view);
out.queueStatsAll = msQueueHTML(Object.assign({}, view, {
  totals: { queued: 5, running: 2, needs: 2, review: 3, dead: 1 },
  counts: { running: 2, queued: 5, failed: 3, needs: 2, review: 3 },
  running: [], failed: [], queued: []
}));
out.queueStatsIdle = msQueueHTML({ totals: { queued: 0, running: 0, needs: 0,
  review: 0, dead: 0 }, counts: {}, running: [], failed: [], queued: [] });
out.agentCounts = msAgentTaskCounts(view);
out.agentSummaryEmpty = msAgentSummaryHTML({});
out.waitingHTML = msWaitingHTML(view.needs);
// Dedicated answers: state user_answer, safe markdown/text, no reply box.
const answerPayload = { total: 1, messages: [{ id: "m_ans", state: "user_answer",
  recipient: "ops", subject: "Answer <b>summary</b>", body: "Question context <script>alert(1)</script>",
  project: "agents", created_at: "2026-12-25T11:00:00Z",
  answer: { body: "# Heading <img src=x onerror=1>\n- **bold** item\n`code <x>`",
    format: "markdown", key_points: ["<b>key</b>", "second"] } }] };
const answerView = msBuildView({ answers: answerPayload }, now);
out.answerCounts = answerView.counts;
out.answerRows = answerView.answers;
out.answerWaitingHTML = msWaitingHTML(answerView.needs);
const textView = msBuildView({ answers: { messages: [{ id: "m_txt", state: "user_answer",
  recipient: "pm", subject: "Text answer", body: "ctx",
  answer: { body: "line1 <x>\nline2", format: "text", key_points: [] } }] } }, now);
out.answerTextHTML = msWaitingHTML(textView.needs);
const twoView = msBuildView({ answers: { messages: [
  { id: "m_a", state: "user_answer", recipient: "ops", subject: "A", answer: "raw **string**" },
  { id: "m_b", state: "user_answer", recipient: "pm", subject: "B", answer: { body: "B", format: "text" } }
] } }, now);
out.answerTwoHTML = msWaitingHTML(twoView.needs);
out.failedHTML = msFailedCardHTML(view.failed[0]);
out.queuedHTML = msQueuedCardHTML(queued[0], 0);
const qNoDefer = JSON.parse(JSON.stringify(qraw));
delete qNoDefer.defer;
delete qNoDefer.capabilities;
out.queueNoDeferHTML = msQueueHTML(Object.assign({}, view, { queued: msQueueQueued(qNoDefer, now) }));
// Editable queued rows: view/edit affordance only when server marks editable.
const editRaw = { defer: true, agents: [{ name: "ops", queued: 2, running: 0, items: [
  { id: "msg_edit", subject: "Fix <b>\"x\"</b> & <img src=x onerror=1>",
    state: "queued", priority: 1, created_at: "2026-12-25T10:00:00Z",
    deferrable: true, deferred: false, editable: true },
  { id: "msg_agent", subject: "Agent work", state: "queued", priority: 1,
    created_at: "2026-12-25T10:00:00Z", deferrable: true, deferred: false,
    editable: false }
] }] };
const editQueued = msQueueQueued(editRaw, now);
out.editQueuedMeta = editQueued.map((q) => ({ id: q.id, editable: q.editable }));
out.editQueueHTML = msQueueHTML(Object.assign({}, view, { queued: editQueued }));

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
out.infoTab = [msInfoTabOf("terminal"), msInfoTabOf("header"),
               msInfoTabOf("bogus"), msInfoTabOf(undefined)];
out.infoTarget = [
  msInfoRunTarget([], ""),
  msInfoRunTarget([], "old"),
  msInfoRunTarget([{ id: "a" }, { id: "b" }], "b"),
  msInfoRunTarget([{ id: "a" }, { id: "b" }], "old"),
  msInfoRunTarget([{ run_id: "a" }], "")
];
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

// user_review rows join the Waiting screen as review cards (no reply form),
// with a bulk clear control only when reviews are listed.
const reviewRaw = { total: 2, messages: [
  { id: "m_rev", state: "user_review", recipient: "pm",
    subject: "Review <this> & that", body: "Check the <b>diff</b>",
    project: "agents", created_at: "2026-12-25T11:30:00Z" },
  { id: "m_rev2", state: "user_review", recipient: "ops",
    subject: "Second review", body: "second body",
    created_at: "2026-12-25T11:20:00Z" },
  { id: "m_done", state: "done", recipient: "ops", subject: "Already done" }
] };
const reviewQueue = JSON.parse(JSON.stringify(qraw));
reviewQueue.agents[0].user_review = 2;
const reviewDetails = { m_rev: {
  message: { id: "m_rev", recipient: "pm", subject: "Review <this> & that",
    body: "Check the <b>diff</b>", project: "agents",
    created_at: "2026-12-25T11:30:00Z" },
  runs: [{ result: { summary: "Context <summary>" } }]
} };
const reviewView = msBuildView({
  overview: { ts: "2026-12-25T12:00:00Z", supervisor: { pid: 4321 },
    agents: [{ name: "main", role: "Chief of Staff" }] },
  queue: reviewQueue, needs: null, reviews: reviewRaw, details: reviewDetails
}, now);
out.reviewRows = reviewView.reviews.map((r) => ({
  id: r.id, state: r.state, subject: r.subject, agent: r.agent,
  project: r.project, context: r.context, full: r.full }));
out.reviewCounts = reviewView.counts;
out.reviewIds = msReviewIds(reviewView.waiting);
out.waitingDedupe = msWaitingRows(
  [{ id: "dup", state: "needs_input", subject: "Q" }],
  [{ id: "dup", state: "user_review" }, { id: "r2", state: "user_review" }]
).map((r) => r.id);
out.waitingCounts = [msWaitingCount(reviewView.counts),
  msWaitingCount({ needs: 1, review: 2, waiting: 4 }), msWaitingCount({})];
out.reviewWaitingHTML = msWaitingHTML(reviewView.waiting);
out.reviewHomeHTML = msHomeHTML(reviewView);
const mixedView = Object.assign({}, reviewView, {
  needs: view.needs,
  waiting: msWaitingRows(view.needs, reviewView.reviews),
  counts: Object.assign({}, reviewView.counts, {
    needs: 1, review: 2, waiting: 3 })
});
out.mixedWaitingHTML = msWaitingHTML(mixedView.waiting);
out.mixedHomeHTML = msHomeHTML(mixedView);
out.questionOnlyHTML = msWaitingHTML(view.needs);
// Long review messages keep the clipped preview plus the full detail text for tap-to-expand.
const longBody = "Review first line <b>raw</b>\nSecond line <script>alert(1)</script>\n"
  + "Detail body sentence repeated to exceed the preview clip. ".repeat(8) + "\nFinal line tail";
const longReviewRaw = { total: 1, messages: [
  { id: "m_long", state: "user_review", recipient: "pm",
    subject: "Long review", body: longBody, project: "agents",
    created_at: "2026-12-25T11:30:00Z" }
] };
const longReviewDetails = { m_long: {
  message: { id: "m_long", recipient: "pm", subject: "Long review", body: longBody,
    project: "agents", created_at: "2026-12-25T11:30:00Z" },
  runs: []
} };
const longView = msBuildView({ reviews: longReviewRaw, details: longReviewDetails }, now);
out.longReviewBody = longBody;
out.longReviewRows = longView.reviews.map((r) => ({
  id: r.id, context: r.context, full: r.full }));
out.longReviewHTML = msWaitingHTML(longView.waiting);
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

    def test_queued_edit_dialog_is_present_in_both_shells(self) -> None:
        for name, text in (("split", self.shell), ("legacy", self.html)):
            self.assertIn('id="msg-edit" hidden', text, name)
            self.assertIn('id="msg-edit-subject"', text, name)
            self.assertIn('id="msg-edit-body"', text, name)
            self.assertIn('role="dialog" aria-modal="true"', text, name)
            self.assertIn('id="msg-edit-loading" role="status"', text, name)
            self.assertIn('id="msg-edit-error" role="alert" hidden', text, name)
            self.assertIn('id="msg-edit-save"', text, name)
            self.assertIn('id="msg-edit-cancel"', text, name)
            self.assertIn('id="msg-edit-toast" role="status" aria-live="polite"', text, name)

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
                      "/api/messages?state=user_answer&limit=50",
                      "/api/projects", "/api/low-power", "/api/metrics?days=1",
                      "/api/state"):
            self.assertIn(route, self.js, route)
        for fragment in ("/cancel", "/retry", "/dismiss", "/answer",
                         "/answer/read", "/pause", "/resume", "/api/messages"):
            self.assertIn(fragment, self.js, fragment)
        self.assertIn('"/api/runs/"', self.js)
        self.assertIn('"/api/messages/"', self.js)
        self.assertIn('/api/messages/" + encodeURIComponent(id) + "/cancel"', self.js)
        # Defer is agent-driven: the mobile human surface has no defer write.
        self.assertNotIn('"/api/queue/"', self.js)
        self.assertNotIn("/defer", self.js)

    def test_pause_resume_and_cancel_queued_controls_use_the_backend_routes(self) -> None:
        for present in ('"pause-run"', '"resume-run"', '"cancel-queued"',
                        "ms-card-ctl", "ms-card-play", "ms-card-pause"):
            self.assertIn(present, self.js, present)
        for gone in ("ms-home-foot", "Pause and resume of a running task",
                     'data-ms-act="defer"', 'data-ms-act="move-up"',
                     'data-ms-act="pause-all"'):
            self.assertNotIn(gone, self.js if gone != "ms-home-foot" else self.html, gone)
        # Both controls live in the top-right card control cluster.
        self.assertIn('class="ms-card-controls"', _extract(self.js))

    def test_info_tab_sits_after_queue_with_header_then_terminal_subtabs(self) -> None:
        for name, text in (("split", self.shell), ("legacy", self.html)):
            self.assertEqual(
                re.findall(r'class="ms-tab[^"]*" data-ms-tab="([^"]+)"', text), TABS, name)
            self.assertIn('data-ms-tab="info"', text, name)
            self.assertIn('<span>Info</span>', text, name)
            queue_at = text.index('data-ms-tab="queue"')
            info_at = text.index('data-ms-tab="info"')
            waiting_at = text.index('data-ms-tab="waiting"')
            self.assertTrue(queue_at < info_at < waiting_at, name)
            # Info screen: header-info sub-tab first, terminal second.
            info_screen = text[text.index('id="ms-info"'):text.index('id="ms-waiting"')]
            header_btn = info_screen.index('data-ms-info-tab="header"')
            term_btn = info_screen.index('data-ms-info-tab="terminal"')
            self.assertLess(header_btn, term_btn, name)
            header_markup = info_screen[info_screen.rindex("<button", 0, header_btn):
                                        info_screen.index("</button>", header_btn)]
            term_markup = info_screen[info_screen.rindex("<button", 0, term_btn):
                                      info_screen.index("</button>", term_btn)]
            self.assertIn('aria-selected="true"', header_markup, name)
            self.assertIn('aria-selected="false"', term_markup, name)
            self.assertIn('id="ms-info-head"', info_screen, name)
            self.assertIn('id="ms-info-term"', info_screen, name)
            self.assertIn('id="ms-info-term" class="ms-infopane" role="tabpanel"\n'
                          '           aria-labelledby="ms-info-tab-terminal" hidden',
                          info_screen, name)
        js = self.js
        self.assertIn('const names = ["home", "queue", "info", "waiting", "send"];', js)
        self.assertIn('const MS_INFO_TABS = ["header", "terminal"];', js)
        # Reuse the existing Following panel nodes and events/SSE pipeline.
        for needed in ('#run-progress', '#d-failure', '#transcript', 'openRun(target'):
            self.assertIn(needed, js, needed)
        self.assertIn('msSetInfoTab(msDrive.infoTab)', js)
        self.assertIn('data-ms-info-tab', js)

    def test_info_mobile_styles_use_theme_tokens_and_five_tab_grid(self) -> None:
        css = self.css
        self.assertIn('#mapp .ms-tabbar {\n    flex: 0 0 auto; display: grid; '
                      'grid-template-columns: repeat(5, minmax(0, 1fr));', css)
        for rule in (
            '#mapp .ms-infotabs {',
            '#mapp .ms-infotab {',
            '#mapp .ms-infotab.ms-on { background: var(--ms-accent-bg); color: var(--ms-accent); }',
            '#mapp #run-progress { border: 1px solid var(--ms-line);',
            '#mapp #run-progress .rp-subject {',
            '#mapp #run-progress .rp-turn {',
            '#mapp #run-progress .rp-timing {',
            '#mapp #run-progress .rp-status.running { color: var(--ms-accent);',
            '#mapp #transcript {',
            '#mapp #d-failure {',
        ):
            self.assertIn(rule, css, rule)
        # Both theme token sets still back the Info rules.
        for theme in ('dark', 'light'):
            self.assertIn('[data-ms-theme="' + theme + '"]', css, theme)
        self.assertIn('--bg: var(--ms-app); --panel: var(--ms-panel);', css)

    def test_mobile_screens_have_no_intro_header_or_lead(self) -> None:
        for text in (self.shell, self.html):
            for screen, label in (("ms-home", "Home"), ("ms-queue", "Queue"),
                                  ("ms-info", "Info"),
                                  ("ms-waiting", "Waiting on you"),
                                  ("ms-send", "Interact")):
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

    def test_interact_rename_and_low_priority_option(self) -> None:
        for text in (self.shell, self.html):
            self.assertIn('id="compose-panel" data-dock="compose" data-name="Interact"', text)
            self.assertIn("<h2>Interact</h2>", text)
            self.assertIn('aria-label="Interact sections"', text)
            self.assertIn('id="mobile-send">Interact</button>', text)
            send_screen = text[text.index('id="ms-send"'):]
            send_screen = send_screen[:send_screen.index(">") + 1]
            self.assertIn('aria-label="Interact"', send_screen)
            seg = text[text.index('id="ms-priority"'):]
            seg = seg[:seg.index("</div>")]
            for prio, label in (("low", "Low"), ("normal", "Normal"),
                                ("high", "High"), ("urgent", "Urgent")):
                self.assertIn('data-ms-priority="%s"' % prio, seg)
                self.assertIn('>%s</button>' % label, seg)
        # Bottom tab stays just "Send".
        self.assertIn('<span>Send</span>', self.shell)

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
        # The top-right card control slot and its compact X keep a 44px hit area.
        self.assertIn("#mapp .ms-card-controls", self.css)
        self.assertIn("#mapp .ms-card-x", self.css)
        self.assertIn("#mapp .ms-card-ctl", self.css)
        self.assertIn("#mapp .ms-card-pause { border-color: var(--ms-warn-line); color: var(--ms-warn); }", self.css)
        self.assertIn("#mapp .ms-state-chip.paused", self.css)
        self.assertIn("#mapp .ms-run-card.paused", self.css)
        self.assertIn("inset: -5px;", self.css)
        self.assertNotIn("#mapp .ms-home-foot", self.css)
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
        # Queue count chips use the same semantic color tokens as the desktop
        # page-header strip (ok / accent / review / warn / bad).
        for rule in (
            "#mapp .ms-qcount.queued .ms-qcount-n { color: var(--ms-ok); }",
            "#mapp .ms-qcount.running .ms-qcount-n { color: var(--ms-accent); }",
            "#mapp .ms-qcount.review .ms-qcount-icon,",
            "#mapp .ms-qcount.review .ms-qcount-n { color: var(--ms-review); }",
            "#mapp .ms-qcount.warn .ms-qcount-n { color: var(--ms-warn); }",
            "#mapp .ms-qcount.bad .ms-qcount-n { color: var(--ms-bad); }",
            "--ms-review: #a371f7;",
            "--ms-review: #7c3aed;",
        ):
            self.assertIn(rule, self.css)

    def test_mobile_waiting_review_routes_and_css_contract(self) -> None:
        self.assertIn("/api/messages?state=user_review&limit=50", self.js)
        for fragment in ('act === "ack-review"', 'act === "clear-reviews"',
                         'act === "toggle-review"', "msToggleReview(id, btn)",
                         "msAcknowledgeReview(id, btn)", "msClearReviews(",
                         '"/review", {}', "msReviewCardHTML", "msWaitingCount",
                         "msReviewRows", "msWaitingRows", "msReviewIds"):
            self.assertIn(fragment, self.js, fragment)
        # Review cards never render a reply form or one-tap answer options.
        card = self.js[self.js.index("function msReviewCardHTML"):
                       self.js.index("function msWaitingHTML")]
        self.assertNotIn("textarea", card)
        self.assertNotIn("ms-reply-box", card)
        self.assertNotIn("answer-reply", card)
        self.assertNotIn("answer-option", card)
        # Bulk clear uses only the idempotent per-message review POST, no dialog.
        clear = self.js[self.js.index("function msClearReviews"):
                        self.js.index("// --8<-- end mobile-drive:pure")]
        self.assertNotIn("window.confirm", clear)
        self.assertNotIn("/review-clear", clear)
        self.assertIn('/api/messages/" + encodeURIComponent(id) + "/review", {}', clear)
        # Review CSS uses only the mobile light/dark tokens.
        for rule in (
            "#mapp .ms-wait-tools {",
            "#mapp .ms-wait-summary {",
            "#mapp .ms-review-clear {",
            "#mapp .ms-review-card { border-left: 3px solid var(--ms-review); }",
            "#mapp .ms-review-done {",
            "#mapp .ms-state-chip.review {",
            "#mapp .ms-review-expand { width: 100%; min-height: 44px;",
            "#mapp .ms-review-full { color: var(--ms-fg); }",
            "#mapp .ms-review-full[hidden], #mapp .ms-review-preview[hidden] { display: none; }",
        ):
            self.assertIn(rule, self.css)
        review_css = self.css[self.css.index("#mapp .ms-wait-tools"):
                              self.css.index("#mapp .ms-wait-age")]
        self.assertNotRegex(review_css, r"#[0-9a-fA-F]{3,8}\b")
        for theme in ("dark", "light"):
            self.assertIn('[data-ms-theme="' + theme + '"]', self.css)
        for rule in ("#mapp .ms-review-card { border-left: 3px solid var(--ms-review); }",
                     "#mapp .ms-review-expand { width: 100%; min-height: 44px;",
                     "#mapp .ms-review-full[hidden], #mapp .ms-review-preview[hidden] { display: none; }"):
            self.assertIn(rule, self.html)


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

    def test_info_tab_normalization_and_run_target(self) -> None:
        self.assertEqual(self.out["infoTab"],
                         ["terminal", "header", "header", "header"])
        self.assertEqual(self.out["infoTarget"],
                         ["", "old", "b", "a", "a"])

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
        self.assertEqual(meta[2]["deferredUntil"], "2026-12-25T22:00:00Z")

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
        self.assertEqual(self.out["limitText"], "2 of 4")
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
        # Cancel run is an icon-only X in the card's top-right control slot.
        self.assertIn('class="ms-card-controls"', home)
        self.assertIn('class="ms-card-x"', home)
        self.assertIn('aria-label="Cancel run" title="Cancel run"', home)
        # Pause sits in the same top-right control cluster as Cancel.
        self.assertIn('class="ms-card-ctl ms-card-pause" data-ms-act="pause-run" data-ms-id="run_a"', home)
        self.assertIn('aria-label="Pause run" title="Pause run"', home)
        self.assertNotIn("ms-btn-danger-outline", home)
        self.assertNotIn("ms-home-foot", home)
        self.assertNotIn("Logs, history and detail panels", home)
        self.assertIn('data-ms-act="retry" data-ms-id="m_dead"', home)
        self.assertIn('data-ms-act="dismiss-failed" data-ms-id="m_dead"', home)
        self.assertIn('data-ms-act="limit-open"', home)
        self.assertIn("Active Agents", home)
        self.assertIn("2 of 4", home)
        self.assertNotIn("50%", home)
        self.assertIn('data-ms-value="waiting"', home)
        self.assertIn('data-ms-value="send"', home)
        self.assertIn("1 waiting on you", home)
        self.assertIn("Restart queued", home)
        self.assertNotIn('data-ms-act="pause"', home)
        queue = self.out["queueHTML"]
        self.assertNotIn('data-ms-act="defer"', queue)
        # Unstarted queued cards get the top-right X cancel control.
        self.assertIn('data-ms-act="cancel-queued" data-ms-id="qurgent"', queue)
        self.assertIn('aria-label="Cancel queued task" title="Cancel queued task"', queue)
        self.assertIn('class="ms-badge deferred">Deferred', queue)
        self.assertIn("Held until", queue)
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

    def test_paused_run_shows_resume_and_pausing_disables_pause(self) -> None:
        paused = self.out["pausedRun"]
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["status"], "paused")
        self.assertFalse(paused["stale"])
        self.assertEqual(paused["paused_at"], "2026-12-25T11:20:00Z")
        self.assertTrue(paused["resumable"])
        html = self.out["pausedRunHTML"]
        self.assertIn('class="ms-card ms-run-card paused"', html)
        self.assertIn('class="ms-state-chip paused">Paused</span>', html)
        self.assertIn('class="ms-card-ctl ms-card-play" data-ms-act="resume-run" data-ms-id="run_p"', html)
        self.assertIn('aria-label="Resume run" title="Resume run"', html)
        # Cancel stays beside Resume inside the same top-right cluster.
        self.assertIn('data-ms-act="cancel-run" data-ms-id="run_p"', html)
        self.assertIn("Paused ", html)
        self.assertNotIn("Started ", html)
        pausing = self.out["pausingRunHTML"]
        self.assertIn('data-ms-act="pause-run" data-ms-id="run_pausing"', pausing)
        self.assertIn('class="ms-state-chip running">Pausing…</span>', pausing)
        self.assertIn('aria-label="Pausing…" title="Pausing…" disabled>', pausing)

    def test_queued_cancel_escapes_the_message_id(self) -> None:
        esc = self.out["queuedEscHTML"]
        self.assertIn('data-ms-act="cancel-queued" data-ms-id="q&quot;&lt;b&gt;x"', esc)
        self.assertNotIn("<b>", esc)
        self.assertIn('class="ms-badge deferred">Deferred', esc)
        self.assertIn("Held until", esc)

    def test_queue_never_renders_defer_buttons_and_keeps_deferred_badge(self) -> None:
        for html in (self.out["queueHTML"], self.out["queueNoDeferHTML"]):
            self.assertNotIn('data-ms-act="defer"', html)
            self.assertNotIn("Defer", html.replace("Deferred", ""))
            self.assertNotIn("Clear defer", html)
            self.assertIn('class="ms-badge deferred">Deferred', html)
            self.assertIn("Held until", html)

    def test_mobile_queue_header_matches_desktop_page_header_counts(self) -> None:
        html = self.out["queueStatsAll"]
        chips = [
            'class="ms-qcount queued" title="5 queued" aria-label="5 queued"',
            'class="ms-qcount running" title="2 running" aria-label="2 running"',
            'class="ms-qcount review" title="3 review" aria-label="3 review"',
            'class="ms-qcount warn" title="2 needs input" aria-label="2 needs input"',
            'class="ms-qcount bad" title="1 dead" aria-label="1 dead"',
        ]
        positions = []
        for chip in chips:
            self.assertIn(chip, html)
            positions.append(html.index(chip))
        # Same order as the desktop #queue-total strip: queued, running, then
        # review / needs input / dead icon chips.
        self.assertEqual(positions, sorted(positions))
        self.assertIn(
            '<span class="ms-qcount-icon" aria-hidden="true">◆</span>'
            '<span class="ms-qcount-n">3</span>'
            '<span class="ms-qcount-label">review</span>', html)
        self.assertIn(
            '<span class="ms-qcount-icon" aria-hidden="true">⚠</span>'
            '<span class="ms-qcount-n">2</span>'
            '<span class="ms-qcount-label">needs input</span>', html)
        self.assertIn(
            '<span class="ms-qcount-icon" aria-hidden="true">✕</span>'
            '<span class="ms-qcount-n">1</span>'
            '<span class="ms-qcount-label">dead</span>', html)
        # The view's queue totals drive the chips; nonzero-only status chips
        # match the default harness view (queued 4, running 1, dead 1).
        queue = self.out["queueHTML"]
        self.assertIn('class="ms-qcount queued"', queue)
        self.assertIn('class="ms-qcount running"', queue)
        self.assertIn('class="ms-qcount bad"', queue)
        self.assertNotIn('class="ms-qcount review"', queue)
        self.assertNotIn('class="ms-qcount warn"', queue)
        self.assertNotIn("failed</span>", queue)
        # Idle queue keeps only the queued zero, like the desktop strip.
        idle = self.out["queueStatsIdle"]
        self.assertIn('class="ms-qcount queued" title="0 queued"', idle)
        for cls in ("running", "review", "warn", "bad"):
            self.assertNotIn('class="ms-qcount ' + cls + '"', idle)
        # Icons and wording agree with the desktop qcount() helper verbatim.
        desktop = (PANEL / "panel-queue.js").read_text(encoding="utf-8")
        mobile = JS.read_text(encoding="utf-8")
        self.assertIn('const QCOUNT_ICON = { warn: "⚠", review: "◆", answer: "✉", bad: "✕" };', desktop)
        self.assertIn('const MS_QCOUNT_ICON = { review: "◆", warn: "⚠", bad: "✕" };', mobile)
        for label in ('review: "review"', 'warn: "needs input"', 'bad: "dead"',
                      'running: "running"', 'queued: "queued"'):
            self.assertIn(label, desktop)
            self.assertIn(label, mobile)

    def test_editable_queued_card_shows_escaped_view_edit_action(self) -> None:
        meta = {item["id"]: item["editable"] for item in self.out["editQueuedMeta"]}
        self.assertEqual(meta, {"msg_edit": True, "msg_agent": False})
        html = self.out["editQueueHTML"]
        self.assertIn('data-ms-act="edit-msg" data-ms-id="msg_edit"', html)
        self.assertNotIn('data-ms-act="edit-msg" data-ms-id="msg_agent"', html)
        self.assertIn("View / edit", html)
        self.assertIn("Fix &lt;b&gt;&quot;x&quot;&lt;/b&gt; &amp; &lt;img src=x onerror=1&gt;", html)
        self.assertNotIn("<img src=x onerror=1>", html)
        self.assertNotIn("<b>", html)
        # The mobile shell routes the edit action to the shared dialog helper.
        self.assertIn('else if (act === "edit-msg") openMessageEdit(id);',
                      JS.read_text(encoding="utf-8"))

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

    def test_low_priority_is_sent_and_accepted(self) -> None:
        self.assertEqual(self.out["sendLow"], "low")
        self.assertEqual(self.out["send"]["body"]["priority"], "high")
        self.assertEqual(self.out["sendBadPriority"], "normal")

    def test_answer_rows_render_without_a_reply_box_and_escape_html(self) -> None:
        self.assertEqual(self.out["answerCounts"]["needs"], 1)
        self.assertEqual(self.out["answerRows"][0]["kind"], "answer")
        html = self.out["answerWaitingHTML"]
        self.assertIn('data-ms-act="ack-answer" data-ms-id="m_ans"', html)
        self.assertIn('aria-label="Mark m_ans answer read"', html)
        self.assertIn("Question context &lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;b&gt;summary&lt;/b&gt;", html)
        self.assertIn("&lt;img src=x onerror=1&gt;", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn("<code>code &lt;x&gt;</code>", html)
        self.assertIn("&lt;b&gt;key&lt;/b&gt;", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("data-ms-reply", html)
        text_html = self.out["answerTextHTML"]
        self.assertIn("line1 &lt;x&gt;<br>line2", text_html)
        self.assertNotIn("data-ms-reply", text_html)
        two = self.out["answerTwoHTML"]
        self.assertIn('data-ms-act="clear-answers"', two)
        self.assertIn("2 answers waiting", two)
        self.assertIn("<strong>string</strong>", two)
        self.assertIn("Clear answers", two)
        self.assertNotIn("data-ms-reply", two)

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
            "2 of 4", "2 of 4", "0 of 4 · off"])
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

    def test_review_rows_render_as_cards_without_reply_form(self) -> None:
        rows = self.out["reviewRows"]
        self.assertEqual([r["id"] for r in rows], ["m_rev", "m_rev2"])
        self.assertEqual(rows[0]["state"], "user_review")
        self.assertEqual(rows[0]["agent"], "pm")
        self.assertEqual(rows[0]["project"], "agents")
        self.assertEqual(rows[0]["context"], "Context <summary>")
        html = self.out["reviewWaitingHTML"]
        self.assertIn('class="ms-card ms-review-card" data-review-card="m_rev"', html)
        self.assertIn('class="ms-state-chip review">Review</span>', html)
        self.assertIn('data-ms-act="ack-review" data-ms-id="m_rev"', html)
        self.assertIn('aria-label="Mark m_rev reviewed"', html)
        self.assertIn('title="Acknowledge this review; no reply needed"', html)
        self.assertIn("Review &lt;this&gt; &amp; that", html)
        self.assertIn("Context &lt;summary&gt;", html)
        self.assertNotIn("<summary>", html)
        # No reply box or answer options on review cards.
        self.assertNotIn("<textarea", html)
        self.assertNotIn("ms-reply-box", html)
        self.assertNotIn('data-ms-act="answer-reply"', html)
        self.assertNotIn('data-ms-act="answer-option"', html)
        self.assertNotIn("ms-questions", html)
        # Bulk clear control offers the count to assistive tech and fingers.
        self.assertIn('data-ms-act="clear-reviews"', html)
        self.assertIn('aria-label="Clear 2 reviews"', html)
        self.assertIn('title="Acknowledge all 2 review rows"', html)
        self.assertIn("2 reviews", html)
        # Ids are stable and deduped, and the bulk helper sees reviews only.
        self.assertEqual(self.out["waitingDedupe"], ["dup", "r2"])
        self.assertEqual(self.out["reviewIds"], ["m_rev", "m_rev2"])

    def test_long_review_renders_expand_control_and_full_escaped_text(self) -> None:
        rows = self.out["longReviewRows"]
        self.assertEqual([r["id"] for r in rows], ["m_long"])
        preview, full = rows[0]["context"], rows[0]["full"]
        body = self.out["longReviewBody"]
        self.assertEqual(full, body)
        self.assertGreater(len(full), len(preview))
        self.assertLessEqual(len(preview), 240)
        self.assertTrue(preview.endswith("…"))
        html = self.out["longReviewHTML"]
        card = html[html.index('data-review-card="m_long"'):]
        self.assertIn('<p class="ms-card-context ms-review-preview" id="ms-review-preview-m_long">', card)
        self.assertIn('<p class="ms-card-context ms-review-full" id="ms-review-full-m_long" hidden>', card)
        self.assertIn('<button type="button" class="ms-btn ms-review-expand" id="ms-review-toggle-m_long"', card)
        self.assertIn('data-ms-act="toggle-review" data-ms-id="m_long" aria-expanded="false" '
                      'aria-controls="ms-review-full-m_long"', card)
        def esc(s):
            return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    .replace('"', "&quot;").replace("'", "&#39;"))
        self.assertIn(esc(preview), card)
        self.assertIn(esc(full), card)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", card)
        self.assertIn("Final line tail", card)
        self.assertNotIn("<script>", card)
        self.assertNotIn("<b>raw</b>", card)
        self.assertIn('data-ms-act="ack-review" data-ms-id="m_long"', card)
        self.assertNotIn("<textarea", card)
        # Short reviews (context == full) keep the plain preview with no expand control.
        self.assertEqual(self.out["reviewRows"][0]["full"], "Context <summary>")
        self.assertEqual(self.out["reviewRows"][1]["context"], "second body")
        self.assertEqual(self.out["reviewRows"][1]["full"], "second body")
        self.assertNotIn('data-ms-act="toggle-review"', self.out["reviewWaitingHTML"])

    @unittest.skipUnless(NODE, "node is required to exercise review expand toggle")
    def test_review_expand_toggle_flips_dom_only(self) -> None:
        block = _extract(JS.read_text(encoding="utf-8"))
        body = r"""
const els = {};
function makeNode(id, hidden) {
  return { id: id, hidden: hidden, textContent: "", attrs: {},
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); } };
}
const preview = makeNode("preview", false);
const full = makeNode("full", true);
const btn = makeNode("toggle", false);
btn.attrs["aria-expanded"] = "false";
els["ms-review-preview-m_long"] = preview;
els["ms-review-full-m_long"] = full;
els["ms-review-toggle-m_long"] = btn;
const document = { getElementById: (id) => els[id] || null };
const calls = { posted: [], refreshed: 0 };
const post = async (url, body) => { calls.posted.push([url, body]); };
const msAction = async (key, fn) => { await fn(); };
const msRefresh = async () => { calls.refreshed += 1; };
const msToast = () => {};
(async () => {
  const first = msToggleReview("m_long", btn);
  const expanded = { first, previewHidden: preview.hidden, fullHidden: full.hidden,
    expanded: btn.attrs["aria-expanded"], text: btn.textContent };
  const second = msToggleReview("m_long", btn);
  const collapsed = { second, previewHidden: preview.hidden, fullHidden: full.hidden,
    expanded: btn.attrs["aria-expanded"], text: btn.textContent };
  const noId = msToggleReview("", btn);
  console.log(JSON.stringify({ expanded, collapsed, noId,
    posted: calls.posted.length, refreshed: calls.refreshed }));
})();
"""
        proc = subprocess.run([NODE, "-"], input=block + "\n" + body,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["expanded"], {"first": True, "previewHidden": True,
                         "fullHidden": False, "expanded": "true", "text": "Show less"})
        self.assertEqual(report["collapsed"], {"second": False, "previewHidden": False,
                         "fullHidden": True, "expanded": "false", "text": "Show full message"})
        self.assertFalse(report["noId"])
        # Toggling never acknowledges the review or refreshes the waiting list.
        self.assertEqual(report["posted"], 0)
        self.assertEqual(report["refreshed"], 0)

    def test_mixed_waiting_keeps_question_and_review_cards_apart(self) -> None:
        html = self.out["mixedWaitingHTML"]
        self.assertIn("1 question · 2 reviews", html)
        self.assertIn('data-wait-card="m_need"', html)
        self.assertIn('data-ms-act="answer-reply" data-ms-id="m_need"', html)
        self.assertIn('data-review-card="m_rev"', html)
        self.assertIn('data-ms-act="ack-review" data-ms-id="m_rev"', html)
        self.assertIn('data-ms-act="clear-reviews"', html)
        # Questions only: no review controls, question card unchanged.
        only = self.out["questionOnlyHTML"]
        self.assertIn("1 question", only)
        self.assertIn('data-ms-act="answer-reply" data-ms-id="m_need"', only)
        self.assertNotIn('data-ms-act="clear-reviews"', only)
        self.assertNotIn("ms-review-card", only)
        self.assertNotIn("ms-review-clear", only)
        # Empty state stays the caught-up panel with no bulk control.
        empty = self.out["waitingEmpty"]
        self.assertIn("caught up", empty)
        self.assertNotIn("clear-reviews", empty)
        self.assertNotIn("ms-review-card", empty)

    def test_counts_badges_and_home_include_reviews(self) -> None:
        counts = self.out["reviewCounts"]
        self.assertEqual(counts["needs"], 0)
        self.assertEqual(counts["review"], 2)
        self.assertEqual(counts["waiting"], 2)
        self.assertEqual(self.out["waitingCounts"], [2, 4, 0])
        home = self.out["reviewHomeHTML"]
        self.assertIn("2 waiting on you", home)
        self.assertIn('class="ms-nb-go">Review</span>', home)
        self.assertIn("2 waiting", home)
        self.assertNotIn("Nothing waiting on you", home)
        mixed = self.out["mixedHomeHTML"]
        self.assertIn("3 waiting on you", mixed)
        self.assertIn('class="ms-nb-go">Answer</span>', mixed)
        self.assertIn("3 waiting", mixed)
        js = JS.read_text(encoding="utf-8")
        self.assertIn("wCount = msWaitingCount(counts);", js)

    @unittest.skipUnless(NODE, "node is required to exercise review actions")
    def test_review_actions_post_review_and_loop_review_ids_only(self) -> None:
        block = _extract(JS.read_text(encoding="utf-8"))
        body = r"""
const calls = { posted: [], refreshed: 0, toasts: [] };
let failAt = null;
const post = async (url, body) => {
  calls.posted.push([url, body]);
  if (failAt && url.indexOf(failAt) >= 0) throw new Error("boom");
};
const msAction = async (key, fn) => {
  try { await fn(); } catch (err) { calls.toasts.push(String(err && err.message || err)); }
};
const msRefresh = async (force) => { calls.refreshed += 1; };
const msToast = (msg) => { calls.toasts.push(String(msg)); };
function makeBtn(text) {
  return { disabled: false, textContent: text, title: "", attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; } };
}
(async () => {
  const done = makeBtn("Done");
  await msAcknowledgeReview("m_rev", done);
  const singlePosted = calls.posted.map((p) => [p[0], p[1]]);
  const doneState = { disabled: done.disabled, text: done.textContent,
    busy: done.attrs["aria-busy"] || null };
  calls.posted.length = 0; calls.refreshed = 0; calls.toasts.length = 0;
  const clear = makeBtn("Clear reviews");
  await msClearReviews([
    { id: "m_rev", state: "user_review" },
    { id: "m_need", state: "needs_input" },
    { id: "m_rev2", state: "user_review" },
    { id: "m_rev", state: "user_review" }
  ], clear);
  const bulkPosted = calls.posted.map((p) => p[0]);
  const bulkToasts = calls.toasts.slice();
  const clearState = { disabled: clear.disabled, text: clear.textContent,
    busy: clear.attrs["aria-busy"] || null };
  calls.posted.length = 0; calls.refreshed = 0; calls.toasts.length = 0;
  failAt = "m_bad";
  const bad = makeBtn("Done");
  await msAcknowledgeReview("m_bad", bad);
  const badState = { disabled: bad.disabled, text: bad.textContent,
    title: bad.title, posted: calls.posted.map((p) => p[0]),
    refreshed: calls.refreshed, toast: calls.toasts.slice() };
  calls.posted.length = 0; calls.refreshed = 0; calls.toasts.length = 0;
  const partial = makeBtn("Clear reviews");
  await msClearReviews([
    { id: "m_ok", state: "user_review" },
    { id: "m_bad", state: "user_review" }
  ], partial);
  const partialState = { disabled: partial.disabled, text: partial.textContent,
    title: partial.title, refreshed: calls.refreshed,
    posted: calls.posted.map((p) => p[0]) };
  calls.posted.length = 0; calls.refreshed = 0;
  await msClearReviews([{ id: "m_need", state: "needs_input" }],
    makeBtn("Clear reviews"));
  console.log(JSON.stringify({
    singlePosted, doneState, bulkPosted, bulkToasts, clearState,
    badState, partialState,
    noReviewPosted: calls.posted.length, noReviewRefreshed: calls.refreshed
  }));
})();
"""
        proc = subprocess.run([NODE, "-"], input=block + "\n" + body,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["singlePosted"],
                         [["/api/messages/m_rev/review", {}]])
        self.assertEqual(report["doneState"],
                         {"disabled": False, "text": "Done", "busy": None})
        self.assertEqual(report["bulkPosted"],
                         ["/api/messages/m_rev/review",
                          "/api/messages/m_rev2/review"])
        self.assertEqual(report["clearState"],
                         {"disabled": False, "text": "Clear reviews", "busy": None})
        self.assertIn("Cleared 2 reviews", report["bulkToasts"])
        self.assertEqual(report["badState"]["posted"],
                         ["/api/messages/m_bad/review"])
        self.assertEqual(report["badState"]["refreshed"], 0)
        self.assertFalse(report["badState"]["disabled"])
        self.assertEqual(report["badState"]["text"], "Done")
        self.assertEqual(report["badState"]["title"],
                         "Could not acknowledge: boom")
        self.assertEqual(report["badState"]["toast"], ["boom"])
        self.assertEqual(report["partialState"]["posted"],
                         ["/api/messages/m_ok/review",
                          "/api/messages/m_bad/review"])
        self.assertEqual(report["partialState"]["refreshed"], 1)
        self.assertEqual(report["partialState"]["text"], "Clear reviews")
        self.assertEqual(report["partialState"]["title"],
                         "Cleared 1 of 2: boom")
        self.assertEqual(report["noReviewPosted"], 0)
        self.assertEqual(report["noReviewRefreshed"], 0)


if __name__ == "__main__":
    unittest.main()
