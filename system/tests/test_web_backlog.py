"""GET /api/backlog contract tests: backlog rows, counts and the last tick.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog, db, inbox, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
NODE = shutil.which("node")

BACKLOG = """# Self-improvement

## Backlog

| ID | Area | Item | Size | Status | Notes |
|---|---|---|---|---|---|
| SI-001 | system | First thing | S | done 2026-11-18 | shipped |
| SI-002 | docs | Second thing | M | in_progress 2026-11-19 (msg_x) | ticket |
| SI-003 | web | Third thing | S | ready | next |
| SI-004 | ops | Parked thing | S | pending | parked |

## Other
"""


class WebBacklogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"agents": {"alpha": {"role": "Alpha"}}}), encoding="utf-8")
        self.org = Org.load(path)
        self.backlog_path = backlog.path_for(self.home)
        self.backlog_path.parent.mkdir(parents=True, exist_ok=True)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def write_backlog(self, text: str) -> None:
        self.backlog_path.write_text(text, encoding="utf-8")

    def enqueue(
        self,
        created_at: str | None = None,
        key: str = "sched_self_improvement:2026-11-19T02:45:00Z",
        subject: str = "Self-improvement tick",
    ) -> str:
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "alpha",
                    "from": "scheduler",
                    "type": "task",
                    "subject": subject,
                    "body": "details",
                    "idempotency_key": key,
                }
            ),
            self.mailbox,
            list(self.org.agents),
        )
        if created_at is not None:
            self.conn.execute(
                "UPDATE messages SET created_at = ? WHERE id = ?", (created_at, message_id)
            )
        return message_id

    def add_run(
        self,
        status: str,
        started_at: str,
        summary: str = "",
        key: str | None = None,
        message_id: str | None = None,
    ) -> str:
        message_id = message_id or self.enqueue(
            key=key or f"sched_self_improvement:{started_at}"
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, mode, status, result_json, started_at, ended_at)"
            " VALUES (?, ?, 'alpha', 'job', ?, ?, ?, ?)",
            (
                f"run_{started_at}",
                message_id,
                status,
                json.dumps({"status": status, "summary": summary}),
                started_at,
                started_at,
            ),
        )
        return message_id

    def snapshot(self) -> dict:
        self.conn.commit()
        return web.backlog_snapshot(self.home, self.conn)

    def serve(self) -> str:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str):
        return self._opener.open(Request(url), timeout=5)

    def _index_block(self, start: str, end: str) -> str:
        html = INDEX.read_text(encoding="utf-8")
        at = html.index(start)
        return html[at:html.index(end, at)]

    def _panel_js(self, body: str) -> dict:
        """Run one backlog-panel script body against a tiny DOM stub."""
        prelude = (
            "const escHtml = (v) => String(v);\n"
            "const stampAgo = (el) => el;\n"
            "const state = { backlogStatuses: null, backlogNotes: new Set(),\n"
            "                backlogRaw: null, backlogTotals: {}, backlogSprint: undefined };\n"
            "const nodes = {};\n"
            "function el(tag) { return {\n"
            "  tagName: tag || 'div', className: '', title: '', type: '', id: '',\n"
            "  hidden: false, href: '', rel: '', target: '', dataset: {}, attrs: {},\n"
            "  children: [], onclick: null, _html: '', _text: '',\n"
            "  set textContent(v) { this._text = String(v); this.children = []; },\n"
            "  get textContent() { return this._text + this.children.map(\n"
            "    (c) => (typeof c === 'string' ? c : (c.textContent || ''))).join(''); },\n"
            "  classList: { remove() {}, add() {} },\n"
            "  replaceChildren(...cs) { this._text = ''; this.children = cs.slice(); },\n"
            "  append(...cs) { cs.forEach((c) => this.children.push(c)); },\n"
            "  setAttribute(k, v) { this.attrs[k] = String(v); },\n"
            "  getAttribute(k) { return this.attrs[k]; },\n"
            "  focus() {},\n"
            "  set innerHTML(v) { this._html = String(v); },\n"
            "  get innerHTML() { return this._html; },\n"
            "}; }\n"
            "const $ = (sel) => (nodes[sel] = nodes[sel] || el(sel));\n"
            "const document = { createElement: (tag) => el(tag) };\n"
            + self._index_block("// --8<-- backlog-status:pure",
                                "// --8<-- end backlog-status:pure") + "\n"
            + self._index_block("// --8<-- backlog-sprint:pure",
                                "// --8<-- end backlog-sprint:pure") + "\n"
            + self._index_block("function renderBacklogSprints", "async function loadBacklog") + "\n"
        )
        out = subprocess.run([NODE, "-e", prelude + body],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    # -- backlog rows ----------------------------------------------------
    def test_rows_and_counts_come_from_the_file(self) -> None:
        self.write_backlog(BACKLOG)
        payload = self.snapshot()
        # Newest (last row in the file) first; counts stay on the whole file.
        self.assertEqual([item["id"] for item in payload["items"]], ["SI-004", "SI-003", "SI-002", "SI-001"])
        first = payload["items"][0]
        self.assertEqual(
            {key: first[key] for key in ("id", "area", "item", "size", "status", "notes")},
            {
                "id": "SI-004",
                "area": "ops",
                "item": "Parked thing",
                "size": "S",
                "status": "pending",
                "notes": "parked",
            },
        )
        self.assertEqual(payload["counts"]["ready"], 1)
        self.assertEqual(payload["counts"]["pending"], 1)
        self.assertEqual(payload["counts"]["in_progress"], 1)
        self.assertEqual(payload["counts"]["done"], 1)
        self.assertEqual(payload["counts"]["gated"], 0)
        self.assertIsNone(payload["last_tick"])
        self.assertIsNone(payload["error"])

    def test_rows_follow_file_edits(self) -> None:
        self.write_backlog(BACKLOG)
        self.snapshot()
        self.write_backlog(BACKLOG.replace("Third thing", "Renamed thing"))
        items = self.snapshot()["items"]
        self.assertEqual(next(item["item"] for item in items if item["id"] == "SI-003"), "Renamed thing")

    # -- last tick -------------------------------------------------------
    def test_last_tick_is_the_newest_run_with_its_summary(self) -> None:
        self.write_backlog(BACKLOG)
        self.add_run("completed", "2026-11-19T02:45:00Z", "delegated SI-008")
        self.add_run("failed", "2026-11-19T06:45:00Z", "boom")
        tick = self.snapshot()["last_tick"]
        self.assertEqual(tick["state"], "failed")
        self.assertEqual(tick["started_at"], "2026-11-19T06:45:00Z")
        self.assertEqual(tick["summary"], "boom")

    def test_ok_tick_reports_completed_as_ok(self) -> None:
        self.write_backlog(BACKLOG)
        self.add_run("completed", "2026-11-19T02:45:00Z", "delegated SI-008")
        tick = self.snapshot()["last_tick"]
        self.assertEqual(tick["state"], "ok")
        self.assertEqual(tick["started_at"], "2026-11-19T02:45:00Z")
        self.assertEqual(tick["summary"], "delegated SI-008")

    def test_guard_skip_newer_than_run_is_reported(self) -> None:
        self.write_backlog(BACKLOG)
        self.add_run("completed", "2026-11-19T02:45:00Z", "delegated SI-008")
        db.audit(
            self.conn,
            "scheduler",
            "schedule.skipped",
            "sched_self_improvement",
            {"reason": "main busy"},
        )
        self.conn.execute("UPDATE audit SET ts = '2026-11-19T06:45:00Z'")
        tick = self.snapshot()["last_tick"]
        self.assertEqual(tick["state"], "skipped")
        self.assertEqual(tick["started_at"], "2026-11-19T06:45:00Z")
        self.assertIn("main busy", tick["summary"])

    def test_no_tick_recorded_when_the_schedule_never_ran(self) -> None:
        self.write_backlog(BACKLOG)
        self.add_run("completed", "2026-11-19T02:45:00Z", "other schedule")
        self.conn.execute(
            "UPDATE messages SET idempotency_key = 'sched_other:2026-11-19T02:45:00Z'"
        )
        self.assertIsNone(self.snapshot()["last_tick"])

    def test_newest_tick_message_beats_older_run_and_newer_non_tick(self) -> None:
        # The 2026-11-26 "6d ago SI-015" report: three day-old ticks completed
        # and a non-tick message ran more recently. The badge must show the
        # newest *tick*, never the stale SI-015 summary.
        self.write_backlog(BACKLOG)
        self.add_run(
            "completed", "2026-11-20T18:00:00Z",
            "Self-improvement tick: picked SI-015 (context budget guard) and delegated it to ops.",
        )
        self.add_run("completed", "2026-11-21T18:00:00Z", "tick two")
        self.add_run("completed", "2026-11-22T18:00:00Z", "tick three")
        # Newer message, but a different schedule: it must not win.
        self.add_run("completed", "2026-11-26T18:00:00Z", "hourly update",
                     key="sched_self_update:2026-11-26T18:00:00Z")
        tick = self.snapshot()["last_tick"]
        self.assertEqual(tick["state"], "ok")
        self.assertEqual(tick["started_at"], "2026-11-22T18:00:00Z")
        self.assertEqual(tick["summary"], "tick three")
        self.assertNotIn("SI-015", tick["summary"])

    def test_newer_tick_message_queued_without_run_beats_older_completed_tick(self) -> None:
        # The real-world gap: a tick is enqueued (or its run has not started)
        # before the panel polls. Ordering by runs.started_at alone pins the
        # badge to the previous tick for a whole slot.
        self.write_backlog(BACKLOG)
        self.add_run("completed", "2026-11-20T18:00:00Z", "picked SI-015")
        self.enqueue(
            created_at="2026-11-26T18:00:25Z",
            key="sched_self_improvement:2026-11-26T18:00:00Z",
        )
        self.add_run("completed", "2026-11-26T18:00:30Z", "hourly update",
                     key="sched_self_update:2026-11-26T18:00:00Z")
        tick = self.snapshot()["last_tick"]
        self.assertEqual(tick["state"], "queued")
        self.assertIsNone(tick["run_id"])
        self.assertEqual(tick["started_at"], "2026-11-26T18:00:25Z")
        self.assertNotIn("SI-015", tick["summary"])

    @unittest.skipUnless(NODE, "node is required to exercise the tick badge")
    def test_long_tick_summary_is_glanceable_and_fully_readable(self) -> None:
        summary = (
            "Self-improvement tick: picked SI-015 (context budget guard) and delegated it to ops. "
            + "detail " * 40
        )
        body = (
            "const longSummary = " + json.dumps(summary) + ";\n"
            "renderBacklog({ last_tick: { state: 'ok', started_at: '2026-11-26T18:00:00Z',\n"
            "  summary: longSummary }, items: [] });\n"
            "const snap = () => { const box = $('#backlog-tick');\n"
            "  const line = box.children.find((c) => c.className === 'tick-line');\n"
            "  const more = box.children.find((c) => c.className === 'tick-more');\n"
            "  const full = more && more.children.find((c) => c.className === 'tick-full');\n"
            "  return { lineText: line ? line.textContent : '', title: line && line.title,\n"
            "    aria: line && line.attrs['aria-label'], hasMore: Boolean(more),\n"
            "    summaryText: (full && full.textContent) || '' }; };\n"
            "const long = snap();\n"
            "renderBacklog({ last_tick: { state: 'ok', started_at: '2026-11-26T18:00:00Z',\n"
            "  summary: 'short tick' }, items: [] });\n"
            "const short = snap();\n"
            "console.log(JSON.stringify({ long, short, length: longSummary.length }));\n"
        )
        report = self._panel_js(body)
        self.assertGreater(report["length"], 200)
        long_tick = report["long"]
        # Glanceable one-liner stays: state stamp first, ellipsis at the cut.
        self.assertTrue(long_tick["lineText"].startswith("ok · "))
        self.assertTrue(long_tick["lineText"].endswith("…"))
        self.assertLess(len(long_tick["lineText"]), report["length"])
        # ...and nothing is hidden: title + aria + disclosure body carry it all.
        self.assertEqual(long_tick["title"], summary)
        self.assertEqual(long_tick["aria"], "ok: " + summary)
        self.assertTrue(long_tick["hasMore"])
        self.assertEqual(long_tick["summaryText"], summary)
        # A short summary needs no disclosure and is shown whole.
        self.assertTrue(report["short"]["lineText"].startswith("ok · "))
        self.assertTrue(report["short"]["lineText"].endswith("short tick"))
        self.assertNotIn("…", report["short"]["lineText"])
        self.assertFalse(report["short"]["hasMore"])

    # -- degraded inputs -------------------------------------------------
    def test_missing_backlog_file_is_an_empty_state_not_an_error(self) -> None:
        payload = self.snapshot()
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["counts"]["ready"], 0)
        self.assertTrue(payload["error"])
        self.assertIsNone(payload["last_tick"])

    def test_empty_backlog_file_renders_empty(self) -> None:
        self.write_backlog("")
        payload = self.snapshot()
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["counts"]["ready"], 0)
        self.assertIsNone(payload["error"])

    def test_malformed_backlog_file_does_not_raise(self) -> None:
        self.write_backlog("| ID | Area |\n| broken |\nnot a table\n|||\n## Backlog\n| a | b |")
        payload = self.snapshot()
        self.assertIsInstance(payload["items"], list)
        self.assertIn("ready", payload["counts"])

    # -- HTTP route ------------------------------------------------------
    def test_route_serves_backlog_json(self) -> None:
        self.write_backlog(BACKLOG)
        self.add_run("completed", "2026-11-19T02:45:00Z", "delegated SI-008")
        self.conn.commit()
        with self.get(f"{self.serve()}/api/backlog") as response:
            self.assertEqual(response.status, 200)
            payload = json.load(response)
        self.assertEqual(set(payload), {"ts", "schedule", "file", "counts", "items", "last_tick", "error"})
        self.assertEqual(len(payload["items"]), 4)
        self.assertEqual(payload["items"][0]["id"], "SI-004")
        self.assertEqual(payload["items"][-1]["id"], "SI-001")
        self.assertEqual(payload["last_tick"]["state"], "ok")


    # -- sprint view -----------------------------------------------------
    def test_panel_keeps_frozen_ids_and_adds_one_client_side_filter(self) -> None:
        html = INDEX.read_text(encoding="utf-8")
        head = html[html.index('id="backlog-panel"'):html.index('id="backlog"')]
        for control in ('id="backlog-filters"', 'id="backlog-sprints"', 'id="backlog-tick"'):
            self.assertIn(control, head)
        self.assertIn('id="backlog"', html)
        # Theme tokens only (light/dark) and the ~600px layout stacks the
        # detail line under the title instead of squeezing five columns.
        self.assertIn(".si-detail { flex: 1 1 100%; order: 3; }", html)
        sprint_css = html[html.index(".si-sprint {"):html.index("#backlog-tick")]
        self.assertNotIn("#", sprint_css)
        self.assertIn("var(--accent)", sprint_css)
        # The sprint view is client-side only: the endpoint count stays one.
        web_source = (INDEX.parents[1] / "web.py").read_text(encoding="utf-8")
        self.assertEqual(web_source.count('"/api/backlog"'), 1)

    @unittest.skipUnless(NODE, "node is required to exercise the sprint view")
    def test_sprint_view_groups_rows_with_owner_wave_and_links(self) -> None:
        body = (
            "const payload = { last_tick: null, items: [\n"
            "  { id: 'SI-1', area: 'ops', size: 'S', state: 'ready', item: 'One',\n"
            "    notes: 'W1; owner ops; PR #582 (agent/ops/x, head ceff867) merged de1031f16ab' },\n"
            "  { id: 'SI-2', area: 'ui', size: 'S', state: 'in_progress', item: 'Two',\n"
            "    notes: 'W2; owner frontend; ticket msg_x' },\n"
            "  { id: 'SI-3', area: 'docs', size: 'M', state: 'done 2026-11-24', item: 'Three',\n"
            "    notes: 'W1; owner ops; PR #568 merged 8421a74' },\n"
            "  { id: 'SI-4', area: 'projects', size: 'S', state: 'ready', item: 'Four',\n"
            "    notes: 'W2; owner implementer; repo example-org/retro-weather; PR #27, merge SHA 9d5d4b5' },\n"
            "  { id: 'SI-5', area: 'ops', size: 'S', state: 'ready', item: 'Five',\n"
            "    notes: 'parked with no wave' }\n"
            "]};\n"
            "renderBacklog(payload);\n"
            "const groups = $('#backlog').children.map((g) => ({\n"
            "  cls: g.className, count: g.children[0].children[1].textContent,\n"
            "  rows: g.children[1].children.length }));\n"
            "const rows = [];\n"
            "$('#backlog').children.forEach((g) => g.children[1].children.forEach((r) => rows.push(r)));\n"
            "const row = (id) => rows.find((r) =>\n"
            "  r.children.find((c) => c.className === 'si-id').textContent === id);\n"
            "const detail = (id) => {\n"
            "  const d = row(id).children.find((c) => c.className === 'si-detail');\n"
            "  return {\n"
            "    owner: d.children.find((c) => c.className.indexOf('si-owner') === 0).textContent,\n"
            "    wave: d.children.find((c) => c.className === 'si-wave').textContent,\n"
            "    links: d.children.filter((c) => c.className === 'si-pr' || c.className === 'si-merge')\n"
            "      .map((a) => ({ cls: a.className, href: a.href, text: a.textContent })),\n"
            "  };\n"
            "};\n"
            "console.log(JSON.stringify({ groups, one: detail('SI-1'), three: detail('SI-3'),\n"
            "  four: detail('SI-4'), five: detail('SI-5') }));\n"
        )
        report = self._panel_js(body)
        self.assertEqual([g["cls"] for g in report["groups"]],
                         ["si-group ready", "si-group in_progress", "si-group done"])
        self.assertEqual([g["count"] for g in report["groups"]], ["3", "1", "1"])
        self.assertEqual([g["rows"] for g in report["groups"]], [3, 1, 1])
        self.assertEqual(report["one"]["owner"], "owner ops")
        self.assertEqual(report["one"]["wave"], "W1")
        self.assertEqual(report["one"]["links"], [
            {"cls": "si-pr", "href": "https://github.com/Qwarkster/agents/pull/582",
             "text": "PR #582"},
            {"cls": "si-merge", "href": "https://github.com/Qwarkster/agents/commit/de1031f16ab",
             "text": "merge de1031f"},
        ])
        self.assertEqual(report["three"]["links"][0]["text"], "PR #568")
        self.assertEqual(report["four"]["wave"], "W2")
        self.assertEqual([link["href"] for link in report["four"]["links"]], [
            "https://github.com/example-org/retro-weather/pull/27",
            "https://github.com/example-org/retro-weather/commit/9d5d4b5",
        ])
        self.assertEqual(report["five"]["wave"], "no wave")
        self.assertEqual(report["five"]["links"], [])

    @unittest.skipUnless(NODE, "node is required to exercise the sprint filter")
    def test_sprint_filter_narrows_rows_and_counts(self) -> None:
        body = (
            "const payload = { last_tick: null, items: [\n"
            "  { id: 'SI-1', state: 'ready', item: 'One', notes: 'W1; owner ops' },\n"
            "  { id: 'SI-2', state: 'in_progress', item: 'Two', notes: 'W2; owner frontend' },\n"
            "  { id: 'SI-3', state: 'done 2026-11-24', item: 'Three', notes: 'W1; owner ops' }\n"
            "]};\n"
            "state.backlogSprint = 'W1';\n"
            "renderBacklog(payload);\n"
            "const snap = () => ({\n"
            "  groups: $('#backlog').children.map((g) => ({\n"
            "    cls: g.className, count: g.children[0].children[1].textContent,\n"
            "    titles: g.children[1].children.map((r) =>\n"
            "      r.children.find((c) => c.className === 'si-title').textContent) })),\n"
            "  chips: $('#backlog-sprints').children.map((c) => ({\n"
            "    sprint: c.dataset.sprint, pressed: c.attrs['aria-pressed'], html: c.innerHTML })),\n"
            "});\n"
            "const w1 = snap();\n"
            "$('#backlog-sprints').children.find((c) => c.dataset.sprint === 'W2').onclick();\n"
            "const w2 = snap();\n"
            "console.log(JSON.stringify({ w1, w2 }));\n"
        )
        report = self._panel_js(body)
        self.assertEqual([(g["cls"], g["count"], g["titles"]) for g in report["w1"]["groups"]], [
            ("si-group ready", "1", ["One"]),
            ("si-group in_progress", "0", []),
            ("si-group done", "1", ["Three"]),
        ])
        self.assertEqual(report["w1"]["chips"], [
            {"sprint": "", "pressed": "false", "html": 'all<span class="n">3</span>'},
            {"sprint": "W1", "pressed": "true", "html": 'W1<span class="n">2</span>'},
            {"sprint": "W2", "pressed": "false", "html": 'W2<span class="n">1</span>'},
        ])
        self.assertEqual([(g["cls"], g["count"], g["titles"]) for g in report["w2"]["groups"]], [
            ("si-group ready", "0", []),
            ("si-group in_progress", "1", ["Two"]),
            ("si-group done", "0", []),
        ])
        self.assertEqual(report["w2"]["chips"][2]["pressed"], "true")

    @unittest.skipUnless(NODE, "node is required to render an empty sprint")
    def test_empty_sprint_renders_zeroed_counts(self) -> None:
        body = (
            "const payload = { last_tick: null, items: [\n"
            "  { id: 'SI-1', state: 'ready', item: 'One', notes: 'W1; owner ops' }\n"
            "]};\n"
            "state.backlogSprint = 'W9';\n"
            "renderBacklog(payload);\n"
            "const box = $('#backlog').children[0];\n"
            "console.log(JSON.stringify({\n"
            "  children: $('#backlog').children.length,\n"
            "  cls: box.className, sprint: box.dataset.sprint, text: box.textContent,\n"
            "  chips: $('#backlog-sprints').children.map((c) => ({\n"
            "    sprint: c.dataset.sprint, pressed: c.attrs['aria-pressed'], html: c.innerHTML })),\n"
            "}));\n"
        )
        report = self._panel_js(body)
        self.assertEqual(report["children"], 1)
        self.assertEqual(report["cls"], "si-empty si-empty-sprint")
        self.assertEqual(report["sprint"], "W9")
        self.assertIn("sprint W9 has no rows", report["text"])
        self.assertIn("ready 0 · in progress 0 · done 0", report["text"])
        self.assertEqual(report["chips"][-1],
                         {"sprint": "W9", "pressed": "true", "html": 'W9<span class="n">0</span>'})

    @unittest.skipUnless(NODE, "node is required to exercise the sprint helpers")
    def test_sprint_helpers_read_only_from_notes(self) -> None:
        body = (
            "const notes = 'W2; owner Frontend; PR #582 (agent/ops/x) merged de1031f16ab';\n"
            "console.log(JSON.stringify({\n"
            "  wave: backlogSprintId({ notes }),\n"
            "  owner: backlogOwner({ notes }),\n"
            "  pr: backlogPrRef({ notes }),\n"
            "  merge: backlogMergeRef({ notes }),\n"
            "  passingMention: backlogPrRef({ notes: 'gated by PR #228 later' }),\n"
            "  repo: backlogRepo({ notes: 'repo example-org/retro-weather; PR #27' }),\n"
            "  passes: [backlogPassesSprint({ notes }, 'W2'),\n"
            "           backlogPassesSprint({ notes }, 'W1'),\n"
            "           backlogPassesSprint({ notes }, null)],\n"
            "  groups: backlogGroupCounts([{ state: 'ready' }, { state: 'done 2026-01-01' },\n"
            "                              { state: 'ready' }]),\n"
            "  order: backlogGroupOrder([{ state: 'blocked' }, { state: 'ready' }]),\n"
            "  ids: backlogSprintIds([{ notes: 'W2' }, { notes: 'W1' }, { notes: 'W2' }], 'W9'),\n"
            "}));\n"
        )
        report = self._panel_js(body)
        self.assertEqual(report["wave"], "W2")
        self.assertEqual(report["owner"], "frontend")
        self.assertEqual(report["pr"]["number"], 582)
        self.assertEqual(report["pr"]["url"], "https://github.com/Qwarkster/agents/pull/582")
        self.assertEqual(report["merge"]["url"],
                         "https://github.com/Qwarkster/agents/commit/de1031f16ab")
        self.assertIsNone(report["passingMention"])
        self.assertEqual(report["repo"], "example-org/retro-weather")
        self.assertEqual(report["passes"], [True, False, True])
        self.assertEqual(report["groups"], {"ready": 2, "in_progress": 0, "done": 1})
        self.assertEqual(report["order"], ["ready", "in_progress", "done", "blocked"])
        self.assertEqual(report["ids"], ["W1", "W2", "W9"])


if __name__ == "__main__":
    unittest.main()
