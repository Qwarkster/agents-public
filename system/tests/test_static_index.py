"""Rendering smoke tests for system/agentsctl/static/index.html.

Checks structure and contracts, not pixels: the five left sections must be
addressable as a dock, the needs_input answer box must sit above the actions,
the composer must expose notify_email, and the page must stay dependency-free.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
PANEL_QUEUE = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "panel" / "panel-queue.js"
PANELS = ["follow", "agents", "queue", "backlog", "active", "inbox", "outbox", "artifacts", "prs", "projects", "metrics", "history", "logs", "notes", "providers", "tools", "project-services"]
NODE = shutil.which("node")


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.order: list[tuple[str, dict[str, str]]] = []
        self.external: list[str] = []
        self.checkboxes: list[dict[str, str]] = []
        self.script_chars = ""

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        self.order.append((tag, attr))
        for key in ("src", "href"):
            value = attr.get(key) or ""
            if value.startswith(("http://", "https://", "//")):
                self.external.append(value)
        if tag == "link":
            self.external.append(attr.get("href") or "")
        if tag == "input" and attr.get("type") == "checkbox":
            self.checkboxes.append(attr)


class _PanelTree(HTMLParser):
    """Start tags with their depth and parent, to prove DOM parentage."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, dict[str, str]]] = []
        self.tags: list[tuple[str, dict[str, str], int, tuple[str, dict[str, str]] | None]] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        parent = self.stack[-1] if self.stack else None
        self.tags.append((tag, attr, len(self.stack), parent))
        if tag not in self.VOID:
            self.stack.append((tag, attr))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return



def s_panels(html_text: str) -> str:
    start = html_text.index("const PANELS = [")
    end = html_text.index("];", start)
    return html_text[start:end]

class StaticIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")
        self.parser = _Collector()
        self.parser.feed(self.html)
        self.ids = [a["id"] for _, a in self.parser.order if "id" in a]

    def test_dollar_id_lookups_use_a_hash_selector(self):
        """`$` is querySelector, so `$("low-power")` is a tag name, not an id.

        The Low Power adapter shipped with a bare-id lookup: #low-power never
        unhid even when /api/metrics carried cost.low_power. Every literal
        `$("...")` argument must therefore be a real CSS selector.
        """
        bad = re.findall(r'\$\(\s*"(?!#|\.|\[)([^"]+)"\s*\)', self.html)
        self.assertEqual(bad, [])

    def test_state_initializer_reads_no_later_top_level_const(self):
        """A top-level `const` read before its line blanks the whole page.

        `const` is in the temporal dead zone until its declaration runs, so the
        script throws on load and every panel stays "loading". `node --check`
        cannot see this: the file is valid JavaScript. METRICS_DEFAULT_DAYS
        took the panel down this way when it was declared below `state`.
        """
        script = self.html[self.html.index("<script>") + 8:self.html.rindex("</script>")]
        start = re.search(r"^const state\s*=\s*\{", script, re.M)
        self.assertIsNotNone(start, "state initializer not found at top level")
        stop = re.search(r"^const SELECTION_KEY\b", script[start.end():], re.M)
        self.assertIsNotNone(stop, "state initializer end marker not found")
        initializer = script[start.start():start.end() + stop.start()]
        # Column-zero declarations are the top-level ones; indented `const
        # state` badges inside callbacks are function-scoped and hoisted/whole.
        declared = {}
        for m in re.finditer(r"^(const|let|class)\s+([A-Za-z_$][\w$]*)",
                             script, re.M):
            declared.setdefault(m.group(2), (m.group(1), m.start()))
        later = {name for name, (kind, at) in declared.items()
                 if at > start.start() and kind in ("const", "let", "class")}
        # Ignore comments; then property keys (`metrics:`) and members (`x.y`).
        code = re.sub(r"//[^\n]*|/\*.*?\*/", "", initializer, flags=re.S)
        used = {m.group(1) for m in re.finditer(
            r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?![\w$]|\s*:)", code)}
        self.assertEqual(sorted(later & used), [],
                         "state reads top-level consts declared after it")

    def test_dock_has_addressable_panels(self):
        # The Following panel is a dock section now, so it is first in PANELS
        # and inside #left with the rest of the workspace panels.
        got = [a["data-panel"] for _, a in self.parser.order if "data-panel" in a]
        self.assertEqual(got, PANELS)
        left = self._block('<section id="left"', "</section>")
        for panel in PANELS:
            self.assertIn('data-name="', self.html)
            self.assertIn('data-panel="' + panel + '"', left)
        self.assertIn('id="dock-workspaces"', self.html)

    def test_logs_panel_is_a_dock_section_not_a_fixed_block(self):
        # Logs moves, hides, restores and persists like every other section:
        # it is one member of the dock panel set, inside #left, with a name and
        # the shared drag grip/hide control that initDock attaches.
        left_start = self.html.index('<section id="left"')
        left = self.html[left_start:self.html.index("</section>", left_start)]
        self.assertIn('id="logs-panel" data-panel="logs" data-name="Logs"', left)
        self.assertEqual(self.html.count('id="logs-panel"'), 1)
        self.assertNotIn("margin: 0 12px 12px;\n  }\n  #logs-panel", self.html)
        self.assertIn('logs: "w1", notes: "w1", compose: "w1",', self.html)
        # A layout that predates the section keeps it hidden once, then the
        # saved logsSeen flag preserves whatever the human chose afterwards.
        # A payload that already stacks Logs in a container is the choice too:
        # reading only the flag painted the box header with an invisible
        # member on every reload (2026-11-28 human report).
        state = self._block("function loadDock", "function saveDock")
        self.assertIn("dock.logsSeen = raw.logsSeen === true ||\n"
                      "                    !!(raw.boxParent && raw.boxParent.logs);",
                      state)
        # Logs paints as a container member like any other panel; the default
        # seed leaves it unboxed until the human opts in, so panelVisible()
        # needs no logs-only gate.
        self.assertNotIn('if (id === "logs" && !dock.logsSeen && !hidden[id])',
                         self.html)
        self.assertIn('id !== COMPOSE && !(id === "logs" && !dock.logsSeen) &&',
                      self.html)
        # An empty source list is explained inside the panel. Panels paint
        # only as box members, so hiding the panel left the box painting an
        # empty slot with nothing to explain it (2026-11-28 human report).
        self.assertNotIn("#logs-panel.no-source", self.html)
        self.assertNotIn('classList.toggle("no-source"', self.html)
        self.assertIn("empty.hidden = logState.sources.length > 0;", self.html)
        # Every reveal path opts in before the paint (startChipDrag at drop
        # time, showPanelOn/selectDockPanel synchronously), so no drop can be
        # swallowed by the one-time default hide.
        for name, end in (
                ("function startChipDrag", "function endChipDrag"),
                ("function showPanelOn", "function showPanel("),
                ("function selectDockPanel", "function workspaceSummary")):
            block = self._block(name, end)
            self.assertIn("dock.logsSeen = true;", block, name)
        # A drop rehomes the panel with its box and clears every hide, so the
        # visibility rule's ownership clause cannot drop it from the slot the
        # box just painted.
        mover = self._block("function movePanelIntoBox",
                            "// Closing a container unboxes")
        self.assertIn("dock.placement[panelId] = boxWorkspace(boxId);", mover)
        self.assertIn("delete dock.hidden[panelId];", mover)
        # Escaping unchanged: server text still lands in the log via textContent.
        self.assertIn("node.textContent = text;", self.html)

    def test_dock_state_is_remembered_and_reorderable(self):
        self.assertIn("localStorage", self.html)
        self.assertIn("agents.dock.v1", self.html)
        self.assertEqual(len(re.findall(r'data-workspace="w[1-4]"', self.html)), 4)
        self.assertNotIn("data-mode=", self.html)
        self.assertIn("movePanel", self.html)  # keyboard reorder on the drag grip

    def test_removed_rail_layout_leaves_no_dead_markup(self):
        # 'rail' and 'sections' were dropped on 2026-11-21: layout switcher,
        # CSS and JS branches all have to be gone, not just hidden.
        self.assertNotIn('id="rail"', self.html)
        self.assertNotIn("rail-btn", self.html)
        self.assertNotIn("body.rail", self.html)
        self.assertNotIn("mode-stack", self.html)
        self.assertNotIn("drawer-open", self.html)
        self.assertNotIn("64px 340px minmax(0, 1fr)", self.html)
        self.assertIn("@media (max-width: 900px)", self.html)

    # ---- dock controls live in the header, not the observation column ----

    def test_dock_bar_is_a_header_child(self):
        header = self._block("<header>", "</header>")
        self.assertIn('id="dock-bar"', header)
        self.assertLess(header.index('id="health"'), header.index('id="dock-bar"'))
        self.assertLess(header.index('id="dock-bar"'), header.index('id="clock"'))
        main = self._block("<main>", "</main>")
        self.assertNotIn('id="dock-bar"', main)
        # The bottom bar is gone: the Following panel is a page row no more.
        self.assertNotIn('data-place="top"', self.html)
        self.assertEqual(header.count('role="tab"'), 4)
        self.assertIn('id="dock-workspaces"', header)
        self.assertNotIn("data-mode=", self.html)
        self.assertIn('<body class="mode-columns">', self.html)

    # ---- queued-restart indicator in the header --------------------------

    def test_restart_indicator_lives_in_the_header_hidden_by_default(self):
        header = self._block("<header>", "</header>")
        self.assertIn('id="restart-indicator"', header)
        self.assertIn('role="status"', header)
        self.assertIn('aria-live="polite"', header)
        # Present but hidden: absent state must occupy no space at all.
        self.assertIn('id="restart-indicator" class="pill warn"', header)
        self.assertIn('hidden></div>', header)
        # Compact, warning-toned and ellipsised so long reasons cannot widen
        # the header or overflow a phone.
        self.assertIn("#restart-indicator { color: var(--warn);", self.html)
        self.assertIn("#restart-indicator[hidden] { display: none; }", self.html)
        self.assertIn("max-width: min(100%, 18rem);", self.html)
        self.assertIn("text-overflow: ellipsis;", self.html)
        # Fed only by the state poll; the field may arrive late from ops.
        self.assertIn('api("/api/state")', self.html)
        self.assertIn("data.restart_pending", self.html)
        self.assertIn("loadState();", self.html)
        self.assertIn("setInterval(loadState, 3000);", self.html)
        # No new control-plane affordance: an indicator, not a button.
        self.assertNotIn('<button id="restart-indicator"', self.html)
        chip = self._block("// --8<-- restart-chip:pure",
                           "// --8<-- end restart-chip:pure")
        self.assertNotIn("innerHTML", chip)
        self.assertIn('el.textContent = "Restart queued · " + target', chip)
        self.assertIn('el.title = "Restart queued for the "', chip)

    @unittest.skipUnless(NODE, "node is required to exercise the restart chip")
    def test_restart_indicator_paints_only_when_queued(self):
        prelude = (
            'const els = {};\n'
            'function makeEl(tag) { return { tag, textContent: "", title: "", hidden: true }; }\n'
            'const $ = (sel) => (els[sel] = els[sel] || makeEl(sel));\n'
        )
        body = (
            'const el = $("#restart-indicator");\n'
            'const out = {};\n'
            'renderRestartIndicator(undefined);\n'
            'out.missing = { hidden: el.hidden, text: el.textContent, title: el.title };\n'
            'renderRestartIndicator({ queued: false, reason: "", requested_at: null });\n'
            'out.clear = { hidden: el.hidden, text: el.textContent, title: el.title };\n'
            'renderRestartIndicator({ queued: true, reason: "update 1.2 -> 1.3",\n'
            '  requested_at: new Date(Date.now() - 90000).toISOString(),\n'
            '  target: "supervisor" });\n'
            'out.queued = { hidden: el.hidden, text: el.textContent, title: el.title };\n'
            'renderRestartIndicator({ queued: true, reason: "", age_seconds: 5,\n'
            '  target: "web" });\n'
            'out.fallback = { hidden: el.hidden, text: el.textContent, title: el.title };\n'
            'renderRestartIndicator({ queued: false });\n'
            'out.after = { hidden: el.hidden, text: el.textContent, title: el.title };\n'
            'console.log(JSON.stringify(out));\n'
        )
        report = json.loads(self._dock_js("// --8<-- restart-chip:pure",
                                          "// --8<-- end restart-chip:pure",
                                          prelude, body))
        empty = {"hidden": True, "text": "", "title": ""}
        self.assertEqual(report["missing"], empty)
        self.assertEqual(report["clear"], empty)
        self.assertEqual(report["after"], empty)
        self.assertEqual(report["queued"]["text"],
                         "Restart queued · supervisor · 1m ago")
        self.assertFalse(report["queued"]["hidden"])
        self.assertIn("update 1.2 -> 1.3", report["queued"]["title"])
        self.assertIn("supervisor", report["queued"]["title"])
        self.assertIn("1m ago", report["queued"]["title"])
        # No requested_at still works from age_seconds alone.
        self.assertIn("web", report["fallback"]["title"])
        self.assertEqual(report["fallback"]["text"],
                         "Restart queued · web · 5s ago")
        self.assertIn("5s ago", report["fallback"]["title"])

    @unittest.skipUnless(NODE, "node is required to exercise providersRestartModel")
    def test_providers_restart_model_matches_state_and_restart_pending(self):
        # One restart truth for the Providers panel: a queued restart wins
        # over every other flag; apply_pending with no queued restart says
        # "applied, waiting for the next restart" and never claims a queued
        # badge (providers.py apply_pending does not queue one).
        prelude = (
            'const cases = {\n'
            '  empty: {},\n'
            '  healthy: { state: "active", restart_pending: { queued: false } },\n'
            '  queuedFlag: { state: "active", restart_pending: { queued: true, reason: "provider switch" } },\n'
            '  queuedState: { state: "pending_restart" },\n'
            '  appliedWaiting: { state: "apply_pending", restart_pending: { queued: false } },\n'
            '  envDiffersRequired: { state: "active", restart_required: true },\n'
            '  envDiffersMismatch: { state: "active", matches_active: false },\n'
            '  queuedBeatsApply: { state: "apply_pending", restart_pending: { queued: true }, restart_required: true },\n'
            '  applyBeatsEnv: { state: "apply_pending", restart_required: true, matches_active: false },\n'
            '};\n'
            'const out = {};\n'
            'for (const key of Object.keys(cases)) {\n'
            '  const rec = providersRestartModel(cases[key]);\n'
            '  out[key] = { queued: rec.queued, appliedWaiting: rec.appliedWaiting,\n'
            '    envDiffers: rec.envDiffers,\n'
            '    message: providersActionMessage("Switched active provider", cases[key]) };\n'
            '}\n'
        )
        body = "console.log(JSON.stringify(out));\n"
        report = json.loads(self._dock_js("function providersRestartModel",
                                          "async function providersActivate",
                                          prelude, body))
        self.assertEqual(report["empty"],
                         {"queued": False, "appliedWaiting": False, "envDiffers": False,
                          "message": "Switched active provider; active now."})
        self.assertEqual(report["healthy"]["queued"], False)
        self.assertEqual(report["healthy"]["message"],
                         "Switched active provider; active now.")
        self.assertEqual(report["queuedFlag"],
                         {"queued": True, "appliedWaiting": False, "envDiffers": False,
                          "message": "Switched active provider; restart queued."})
        self.assertEqual(report["queuedState"]["queued"], True)
        self.assertEqual(report["queuedState"]["message"],
                         "Switched active provider; restart queued.")
        self.assertEqual(report["appliedWaiting"],
                         {"queued": False, "appliedWaiting": True, "envDiffers": False,
                          "message": "Switched active provider; applied to copilot.env. "
                                     "Activation waits for the next supervisor restart."})
        self.assertTrue(report["envDiffersRequired"]["envDiffers"])
        self.assertEqual(report["envDiffersRequired"]["message"],
                         "Switched active provider; copilot.env differs from the active service.")
        self.assertTrue(report["envDiffersMismatch"]["envDiffers"])
        self.assertEqual(report["queuedBeatsApply"],
                         {"queued": True, "appliedWaiting": False, "envDiffers": False,
                          "message": "Switched active provider; restart queued."})
        self.assertEqual(report["applyBeatsEnv"],
                         {"queued": False, "appliedWaiting": True, "envDiffers": False,
                          "message": "Switched active provider; applied to copilot.env. "
                                     "Activation waits for the next supervisor restart."})

    @unittest.skipUnless(NODE, "node is required to exercise restart surfaces")
    def test_restart_indicator_and_mobile_status_agree_on_queued(self):
        # The header chip (#restart-indicator, fed by /api/state restart_pending)
        # and the mobile Home status card (msBuildView) must agree: both say
        # "Restart queued" iff restart_pending.queued is true, and both stay
        # quiet for queued:false or a missing field.
        chip = self._block("// --8<-- restart-chip:pure",
                           "// --8<-- end restart-chip:pure")
        mobile = self._block("// --8<-- mobile-drive:pure",
                             "// --8<-- end mobile-drive:pure")
        prelude = (
            "const els = {};\n"
            'function makeEl(tag) { return { tag, textContent: "", title: "", hidden: true }; }\n'
            'const $ = (sel) => (els[sel] = els[sel] || makeEl(sel));\n'
        )
        body = (
            'function home(state) {\n'
            '  const view = msBuildView({ overview: { ts: "2026-12-26T18:00:00Z",\n'
            '      supervisor: { pid: 4321 } }, queue: { ts: "2026-12-26T18:00:00Z" },\n'
            '    state }, Date.parse("2026-12-26T18:00:00Z"));\n'
            '  return { restart: view.restart, html: msHomeHTML(view) };\n'
            '}\n'
            'const out = {};\n'
            'const queued = { queued: true, reason: "deploy <x>", target: "supervisor" };\n'
            'renderRestartIndicator(queued);\n'
            'const chipQ = els["#restart-indicator"];\n'
            'out.queued = { chip: { hidden: chipQ.hidden, text: chipQ.textContent,\n'
            '  title: chipQ.title }, home: home({ restart_pending: queued }) };\n'
            'renderRestartIndicator({ queued: false, reason: "old" });\n'
            'const chipC = els["#restart-indicator"];\n'
            'out.clear = { chip: { hidden: chipC.hidden, text: chipC.textContent },\n'
            '  home: home({ restart_pending: { queued: false, reason: "old" } }) };\n'
            'renderRestartIndicator(undefined);\n'
            'const chipM = els["#restart-indicator"];\n'
            'out.missing = { chip: { hidden: chipM.hidden, text: chipM.textContent },\n'
            '  home: home({}) };\n'
            'console.log(JSON.stringify(out));\n'
        )
        proc = subprocess.run([NODE, "-"], input=chip + "\n" + mobile + "\n" + prelude + body,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertFalse(report["queued"]["chip"]["hidden"])
        self.assertEqual(report["queued"]["chip"]["text"],
                         "Restart queued · supervisor")
        self.assertIn("deploy <x>", report["queued"]["chip"]["title"])
        self.assertEqual(report["queued"]["home"]["restart"],
                         {"queued": True, "reason": "deploy <x>", "target": "supervisor"})
        self.assertIn("Restart queued: deploy &lt;x&gt;", report["queued"]["home"]["html"])
        self.assertNotIn("Restart queued: deploy <x>", report["queued"]["home"]["html"])
        for quiet in ("clear", "missing"):
            with self.subTest(state=quiet):
                self.assertTrue(report[quiet]["chip"]["hidden"])
                self.assertEqual(report[quiet]["chip"]["text"], "")
                self.assertIsNone(report[quiet]["home"]["restart"])
                self.assertNotIn("Restart queued", report[quiet]["home"]["html"])

    def test_deploy_release_widget_sits_immediately_left_of_the_clock(self):
        header = self._block("<header>", "</header>")
        self.assertIn('id="deploy-release"', header)
        self.assertIn('role="status"', header)
        self.assertIn('aria-live="polite"', header)
        self.assertIn('id="deploy-release" role="status" aria-live="polite"', header)
        self.assertIn('hidden></div>', header)
        # Immediately left of the clock: queue totals, deploy release, clock.
        self.assertLess(header.index('id="queue-total"'),
                        header.index('id="deploy-release"'))
        self.assertLess(header.index('id="deploy-release"'),
                        header.index('id="clock"'))
        # Read-only indicator, not a control.
        self.assertNotIn('<button id="deploy-release"', self.html)
        self.assertIn('api("/api/state")', self.html)
        self.assertIn("renderDeployRelease(data && data.deploy);", self.html)
        self.assertIn("loadState();", self.html)
        self.assertIn("setInterval(loadState, 3000);", self.html)
        rules = re.search(r"#deploy-release \{([^}]*)\}", self.html).group(1)
        for rule in ("flex: 0 1 auto;", "min-width: 0;", "white-space: nowrap;",
                     "overflow: hidden;", "text-overflow: ellipsis;"):
            self.assertIn(rule, rules)
        self.assertIn("#deploy-release[hidden] { display: none; }", self.html)
        self.assertIn("#deploy-release.deploying { color: var(--warn);", self.html)
        block = self._block("// --8<-- deploy-release:pure",
                            "// --8<-- end deploy-release:pure")
        self.assertNotIn("innerHTML", block)
        self.assertIn('"Deployed release "', block)
        self.assertIn('"deploying "', block)

    @unittest.skipUnless(NODE, "node is required to exercise the deploy widget")
    def test_deploy_release_widget_paints_deployed_in_progress_and_clears(self):
        prelude = (
            'const els = {};\n'
            'function makeEl(tag) {\n'
            '  const classes = new Set();\n'
            '  return { tag, textContent: "", title: "", hidden: true, attrs: {},\n'
            '    classList: { toggle: (n, on) => { on ? classes.add(n) : classes.delete(n); },\n'
            '                  remove: (n) => classes.delete(n),\n'
            '                  contains: (n) => classes.has(n) },\n'
            '    setAttribute(k, v) { this.attrs[k] = v; },\n'
            '    removeAttribute(k) { delete this.attrs[k]; } };\n'
            '}\n'
            'const $ = (sel) => (els[sel] = els[sel] || makeEl(sel));\n'
        )
        sha = "a" * 40
        target = "b" * 40
        body = (
            'const el = $("#deploy-release");\n'
            'const out = {};\n'
            'const snap = () => ({ hidden: el.hidden, text: el.textContent,\n'
            '  title: el.title, deploying: el.classList.contains("deploying") });\n'
            'renderDeployRelease(undefined);\n'
            'out.missing = snap();\n'
            'renderDeployRelease({ state: "missing", in_progress: false,\n'
            '  deployed: null, deploy: null });\n'
            'out.none = snap();\n'
            'renderDeployRelease({ state: "deployed", in_progress: false,\n'
            '  deployed: { release: "' + sha + '", sha: "' + sha + '",\n'
            '    created_at: "2026-12-01T10:00:00Z",\n'
            '    activated_at: "2026-12-01T10:05:00Z" }, deploy: null });\n'
            'out.deployed = snap();\n'
            'renderDeployRelease({ state: "in_progress", in_progress: true,\n'
            '  deployed: { release: "' + sha + '" },\n'
            '  deploy: { status: "running", operation: "apply", active: true,\n'
            '    release: "' + target + '", started_at: "2026-12-02T03:00:00Z" } });\n'
            'out.running = snap();\n'
            'renderDeployRelease({ state: "in_progress", in_progress: true,\n'
            '  deployed: null,\n'
            '  deploy: { status: "gating", operation: "rollback", active: true,\n'
            '    release: "' + target + '", activated_at: "2026-12-02T03:01:00Z" } });\n'
            'out.rollback = snap();\n'
            'renderDeployRelease({ state: "in_progress", in_progress: true,\n'
            '  deployed: null, deploy: { status: "running", operation: "apply",\n'
            '    active: true, release: null } });\n'
            'out.unknown = snap();\n'
            'renderDeployRelease({ state: "failed", in_progress: false,\n'
            '  deployed: { release: "' + sha + '", sha: "' + sha + '",\n'
            '    created_at: "2026-12-01T10:00:00Z" },\n'
            '  deploy: { status: "failed", operation: "apply", active: false,\n'
            '    release: "' + target + '", failed_at: "2026-12-02T03:05:00Z" } });\n'
            'out.failed = snap();\n'
            'renderDeployRelease({ state: "failed", in_progress: false,\n'
            '  deployed: null, deploy: { status: "rolled-back", active: false } });\n'
            'out.aborted = snap();\n'
            'console.log(JSON.stringify(out));\n'
        )
        report = json.loads(self._dock_js("// --8<-- deploy-release:pure",
                                          "// --8<-- end deploy-release:pure",
                                          prelude, body))
        hidden = {"hidden": True, "text": "", "title": "", "deploying": False}
        self.assertEqual(report["missing"], hidden)
        self.assertEqual(report["none"], hidden)
        self.assertEqual(report["aborted"], hidden)
        deployed = report["deployed"]
        self.assertFalse(deployed["hidden"])
        self.assertFalse(deployed["deploying"])
        self.assertEqual("release " + sha[:7], deployed["text"])
        self.assertIn(sha, deployed["title"])
        self.assertIn("activated 2026-12-01T10:05:00Z", deployed["title"])
        self.assertIn("created 2026-12-01T10:00:00Z", deployed["title"])
        running = report["running"]
        self.assertFalse(running["hidden"])
        self.assertTrue(running["deploying"])
        self.assertEqual("deploying " + target[:7], running["text"])
        self.assertIn("deploying " + target, running["title"])
        self.assertIn("started 2026-12-02T03:00:00Z", running["title"])
        self.assertIn("status running", running["title"])
        rollback = report["rollback"]
        self.assertTrue(rollback["deploying"])
        self.assertEqual("rolling back " + target[:7], rollback["text"])
        self.assertEqual("deploying …", report["unknown"]["text"])
        # Failed/aborted clears the deploying state and falls back to live.
        self.assertFalse(report["failed"]["deploying"])
        self.assertEqual("release " + sha[:7], report["failed"]["text"])

    # ---- header cleanup: no queue button, right clock ---------------------

    def test_header_drops_queue_button_and_right_aligns_a_digital_clock(self):
        header = self._block("<header>", "</header>")
        # The unused "Process queue" control and its fetch path are gone.
        self.assertNotIn('id="tick"', self.html)
        self.assertNotIn("Process queue", self.html)
        self.assertNotIn("/api/tick", self.html)
        # Clock stays in the header, pushed right, monospace tabular digits in
        # a fixed-width slot so seconds cannot reflow the header.
        self.assertIn('id="clock"', header)
        self.assertIn("#clock-strip { display: flex; flex: 1 1 14rem; "
                      "min-width: 0; margin-left: auto;", self.html)
        self.assertIn("font-variant-numeric: tabular-nums;", self.html)
        # Hugs the digits (no oversized slot, no wrapped digits).
        self.assertIn("flex: 0 0 auto;", self.html)
        self.assertIn("white-space: nowrap;", self.html)
        self.assertNotIn("width: 8.75rem;", self.html)
        self.assertNotIn("width: 6.5rem;", self.html)

    def test_verbose_and_agent_only_controls_are_gone(self):
        # Follow controls drop verbose and Agent Only: default event set only.
        for stale in ('id="verbose"', 'for="verbose"', 'id="agent-only"',
                      'for="agent-only"', "Agent Only", "verbose-toggle",
                      "FOLLOW_VERBOSE_KEY", "FOLLOW_AGENT_ONLY_KEY",
                      "readFollowFlag", "writeFollowFlag", "loadFollowPrefs",
                      "applyFollowPrefs", "state.verbose", "state.agentOnly",
                      "agentOnly: false", "verbose: false",
                      "agents.follow.verbose.v1", "agents.follow.agentOnly.v1"):
            self.assertNotIn(stale, self.html)
        follow = self._block('id="run-progress"', 'id="transcript"')
        self.assertNotIn("verbose", follow)
        self.assertNotIn("agent-only", follow)
        node = self._block("function eventNode", "function appendEvents")
        self.assertNotIn("state.agentOnly", node)
        self.assertNotIn("state.verbose", node)
        # Default rendering still includes the normal event set.
        for branch in ('t === "user.message"', 't === "session.steer"',
                       't === "assistant.message"', 't === "tool.execution_start"',
                       't === "tool.execution_complete"', 't === "result"'):
            self.assertIn(branch, node)
        self.assertNotIn('t === "raw"', node)
        self.assertIn("return null;", node)
        self.assertNotIn("// --8<-- follow-prefs:pure", self.html)
        self.assertIn("restoreSelection();", self.html)

    # ---- Send work on the left, observations on the right ----------------

    def test_composer_precedes_observation_area(self):
        # Send work and the observation panels are items of one wrapping flex
        # band, so neither side is pinned to a fixed sidebar width.
        self.assertIn("display: flex; flex-wrap: wrap;", self.html)
        self.assertIn(
            "body.mode-columns main > .panel, body.mode-columns .mode-columns > .panel,",
            self.html)
        self.assertIn("body.mode-columns .composer {", self.html)
        self.assertIn("flex: 1 1 200px; height: var(--dock-band, auto);", self.html)
        self.assertIn("width: 100%; min-width: 0; max-width: 100%;", self.html)
        self.assertNotIn("repeat(4, minmax(0,1fr))", self.html)

    def test_composer_width_is_fluid_not_a_fixed_340px(self):
        # Flex shares the band; a pinned width still uses the same 30/40/50 set
        # and shares the band with its flex siblings instead of claiming a row.
        self.assertNotIn("340px", self.html)
        self.assertIn("body.mode-columns .panel.ws-fixed,", self.html)
        self.assertIn("body.mode-columns .composer.ws-fixed {", self.html)
        fixed = self._block("body.mode-columns .panel.ws-fixed,", "/* Columns mode: every panel")
        # A pinned panel resolves its % against the row minus its share of the
        # flex gap, so fixed 50% + fixed 50% breaks onto the same row as
        # flex + flex instead of overflowing by one 12px gap (#755).
        self.assertIn(
            "width: clamp(220px, calc(var(--compose-w, 30%) "
            "- var(--dock-gap, 12px) / 2),", fixed)
        self.assertIn("flex: 0 1 auto;", fixed)
        self.assertNotIn("grid-column", fixed)
        self.assertIn("function applyPanelWidth(id, value) {", self.html)
        # The leftover Send-work width row is gone with its dead wiring; boxes
        # and Following keep the shared width control.
        self.assertNotIn("applyComposeWidth", self.html)
        self.assertNotIn("setComposeWidth", self.html)
        self.assertNotIn("Panel width", self.html)

    def test_result_panel_is_retired_from_the_dock(self):
        # The Result dock panel was removed: selection flows into the Following
        # panel and a needs_input question flows into Send work's Respond tab.
        left = self._block('<section id="left"', "</section>")
        self.assertIn('id="follow-dock" data-panel="follow" data-name="Following"', left)
        self.assertEqual(self.html.count('data-panel="result"'), 0)
        self.assertNotIn('id="result-panel"', self.html)
        self.assertNotIn('id="result-width"', self.html)
        self.assertNotIn('id="d-main"', self.html)
        self.assertNotIn('id="d-result"', self.html)
        # Drawer-only chrome stays gone too.
        for gone in ('id="result-drawer"', 'id="result-close"', "result-scrim",
                     "result-sheet", "openResultOverlay", "closeResultOverlay",
                     "initResultOverlay"):
            self.assertNotIn(gone, self.html)
        # Result is no longer a registry entry or a default workspace panel.
        self.assertIn('const PANELS = ["follow", "agents",', self.html)
        self.assertNotIn('"result"', s_panels(self.html))
        self.assertNotIn('result: "w1"', self.html)
        self.assertIn("#follow-dock { display: flex;", self.html)
        self.assertEqual(self.html.count('id="d-side"'), 1)
        # The old console/result tab pair stays retired.
        self.assertNotIn("follow-tabs", self.html)
        self.assertNotIn("data-follow-tab", self.html)
        self.assertNotIn("followTab", self.html)
        self.assertNotIn("setFollowTab", self.html)
        # Retired width keys/helpers are gone with the panel.
        for gone in ("RESULT_WIDTH_KEY", "storedResultWidth", "migrateResultWidth",
                     "revealResultPanel", "resultPanelInView", "initResultWidth",
                     "--result-w"):
            self.assertNotIn(gone, self.html)
        # Selection still flows into the Following panel and Respond tab and
        # never opens or focuses a dock panel (human decision 2026-11-27).
        message = self._block("async function openMessage", "// --8<-- run-failure:pure")
        run = self._block("async function openRun", '$("#send").addEventListener')
        self.assertIn("rememberRespondMessage(m);", message)
        self.assertNotIn("revealResultPanel", message)
        self.assertNotIn("showPanel(\"result\")", message)
        for block in (message, run):
            self.assertNotIn("revealResultPanel", block)
            self.assertNotIn("showPanel(\"result\")", block)
        self.assertIn("wirePanelChip(box, id, {", self.html)
        self.assertNotIn("chip.onclick = () => showPanel(id);", self.html)
        self.assertNotIn("data-panel-height", self.html)
        self.assertIn('if ("heights" in raw) migrated = true;', self.html)
        self.assertIn("openRun(saved.runId, { reveal: false })", self.html)
        self.assertIn("openRun(run.run_id, { trigger: row })", self.html)
        self.assertIn("openMessage(m.id, { trigger: el })", self.html)

    def test_follow_panel_has_width_control(self):
        # The Following panel uses the shared flex/30/40/50 control; Send work
        # no longer carries its own leftover width row.
        panel = self._block('id="follow-dock"', 'data-panel="agents"')
        self.assertIn('id="follow-width" class="seg" data-panel-width="follow"', panel)
        for width in ('data-width="flex"', 'data-width="30"', 'data-width="40"',
                      'data-width="50"'):
            self.assertIn(width, panel)
        compose = self._block('id="compose-panel"', "</main>")
        self.assertNotIn('id="compose-width"', compose)
        self.assertNotIn('data-panel-width="compose"', compose)
        self.assertNotIn("Panel width", compose)
        width = self._block("function applyPanelWidth", "function applyFollowWidth")
        self.assertIn('data-panel-width="\' + id + \'"', width)
        self.assertIn("function setFollowWidth(value) {", self.html)
        self.assertIn('setFollowWidth(btn.dataset.width)', self.html)
        # Reload restores the width from agents.dock.v1.
        self.assertIn("if (raw.followWidth !== undefined)", self.html)

    def test_panels_are_always_full_height(self):
        # Height controls are gone: every panel is the whole dock band, and no
        # per-panel height is stored or painted.
        main = self._block("main { flex: 1 1 auto;", ".panel {")
        self.assertIn("--dock-band: calc(2 * var(--dock-row) + 12px);", main)
        # A wrapped band is one --dock-band tall, so wrapping can never squeeze
        # the first band into half height.
        self.assertIn("--dock-row: max(140px, calc((100dvh - var(--header-h, 51px) "
                      "- 36px) / 2));", main)
        self.assertIn("align-content: flex-start;", main)
        self.assertNotIn(".half-height", self.html)
        self.assertNotIn(".full-height", self.html)
        self.assertNotIn("ph-height", self.html)
        self.assertNotIn("togglePanelHeight", self.html)
        self.assertNotIn("applyPanelHeights", self.html)
        self.assertNotIn("normaliseHeights", self.html)
        self.assertNotIn("dock.heights", self.html)
        self.assertNotIn("heights:", self.html)
        left = self._block("body.mode-columns main > .panel,", "body.mode-columns .panel.hidden-panel")
        self.assertIn("height: var(--dock-band, auto);", left)
        self.assertNotIn("grid-row: span 1;", left)

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_legacy_heights_load_as_full_height(self):
        # An old payload with half heights must load without error and be
        # normalized to full height: the heights key is ignored on read and
        # never written back.
        binder = ("const __store = {};\n"
                  "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                  " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n")
        out = self._dock_js(
            "const PANELS =", "// --8<-- end dock-state", binder,
            'localStorage.setItem("agents.dock.v1", JSON.stringify('
            '{ heights: { agents: "half", queue: "half", logs: "full" },'
            ' followTab: "result" }));\n'
            "loadDock();\n"
            "saveDock();\n"
            "const saved = JSON.parse(localStorage.getItem(\"agents.dock.v1\"));\n"
            "console.log(JSON.stringify({hasHeights: \"heights\" in dock,"
            " savedHasHeights: \"heights\" in saved,"
            " hasFollowTab: \"followTab\" in dock}));\n",
        )
        self.assertEqual(json.loads(out),
                         {"hasHeights": False, "savedHasHeights": False,
                          "hasFollowTab": False})

    def test_no_split_panel_markup_in_any_combination(self):
        for markup in ('id="d-side"', 'id="follow-dock"'):
            self.assertEqual(self.html.count(markup), 1, markup)
        self.assertNotIn('id="detail"', self.html)
        self.assertNotIn("flip-follow", self.html)
        self.assertNotIn("follow-bottom", self.html)
        # Nothing moves either half out of the panel any more: the tabs only
        # toggle which one is painted.
        self.assertIn("function initFollowPanel() {", self.html)
        self.assertIn("initFollowPanel();", self.html)
        self.assertNotIn("main.before(dockEl)", self.html)
        self.assertNotIn("main.after(dockEl)", self.html)

    def test_viewport_units_subtract_the_header(self):
        # dvh everywhere (vh only as the legacy fallback), with the measured
        # header height available to the caps that need it.
        self.assertIn("--header-h: 51px;", self.html)
        self.assertNotIn("--follow-h", self.html)
        self.assertIn("height: 100vh; height: 100dvh;", self.html)
        self.assertIn("max-height: 45dvh;", self.html)
        for stale in ("40vh", "55vh", "45vh"):
            self.assertNotIn(stale, self.html)
        measure = self._block("function measureChrome", "if (typeof window")
        self.assertIn('root.style.setProperty("--header-h", header.offsetHeight + "px");', measure)
        self.assertIn('window.addEventListener("resize", measureChrome)', self.html)

    def test_dock_rows_stretch_to_one_height_across_workspaces(self):
        # One band policy across workspaces: both rows plus the gap make
        # --dock-band and every panel takes it, so a short workspace cannot
        # render shorter columns than a busy one.
        main = self._block("main { flex: 1 1 auto;", ".panel {")
        self.assertIn("--dock-band: calc(2 * var(--dock-row) + 12px);", main)
        self.assertIn("align-content: flex-start;", main)
        self.assertIn("height: var(--dock-band, auto);", self.html)

    def test_observation_panels_flow_side_by_side(self):
        main = self._block("main { flex: 1 1 auto;", ".panel {")
        self.assertIn("display: flex; flex-wrap: wrap;", main)
        self.assertIn("  #left { display: contents; }", self.html)
        self.assertIn('<section id="left" class="mode-columns">', self.html)
        self.assertIn('const WORKSPACES = [', self.html)
        self.assertIn('data-workspace="w4"', self.html)

    def test_columns_panels_stick_their_heads(self):
        # Column panels scroll on their own, so the title row and its controls
        # have to stay pinned: one sticky .panel-head per section, spanning the
        # panel padding and painting an opaque background.
        sticky = self._block("@media (min-width: 901px)", "body.mode-columns main")
        # Send work is outside #left, so its drag position is CSS order, fed by
        # the same combined dockOrder() index every panel gets.
        self.assertIn("order: var(--dock-order, 0);", self.html)
        self.assertIn("body.mode-columns main > .panel, body.mode-columns #left > .panel {",
                      self.html)
        self.assertIn("body.mode-columns #left > .panel > .panel-head {", sticky)
        self.assertIn("position: sticky; top: 0; z-index: 2;", sticky)
        # The band paints the card surface, not the darker app background, so
        # it reads as the panel showing through rather than a separate bar.
        self.assertIn("background: var(--panel);", sticky)
        self.assertNotIn("background: var(--bg);", sticky)
        self.assertIn("body.mode-columns #left > .panel { padding-top: 0; }", sticky)
        self.assertIn("padding: 10px 0 8px;", sticky)
        # The head must sit above scrolling rows and close flush: no collapsed
        # bottom margin can leave an 8px strip where rows show through.
        self.assertIn("> :last-child { margin-bottom: 0; }", sticky)
        # Every columns panel wraps its title row and controls in the head.
        sections = self._block('<section id="left" class="mode-columns">', "</section>")
        self.assertEqual(sections.count('class="panel-head"'), len(PANELS))
        # Split on the head opener: the Following head nests its tabs and
        # width control, so a non-greedy <div>…</div> regex would stop early.
        heads = sections.split('<div class="panel-head">')[1:]
        self.assertEqual(len(heads), len(PANELS))
        for control in ("backlog-filters", "backlog-tick", "filters"):
            self.assertTrue(any('id="%s"' % control in head for head in heads),
                            "control %s is outside the sticky head" % control)
        # Stacking under 900px keeps plain, non-sticky headers.
        media = self._block("@media (max-width: 900px)", "@media (max-width: 420px)")
        self.assertNotIn("position: sticky", media)

    def test_queue_totals_ride_the_header_strip(self):
        # Human decision 2026-11-22: queue counts left the queue panel head and
        # now sit centered in the open strip between the dock controls and
        # the clock, styled like the clock. The head keeps only its title,
        # so removing the counts cannot leave a trailing gap.
        sections = self._block('<section id="left" class="mode-columns">', "</section>")
        self.assertNotIn('id="queue-total"', sections)
        self.assertIn("<h2>Queue</h2>", sections)
        header = self._block("<header>", "</header>")
        self.assertLess(header.index('id="dock-add-box"'), header.index('id="queue-total"'))
        self.assertLess(header.index('id="queue-total"'), header.index('id="clock"'))
        # The Help entry point (from the help panel) still rides the header.
        self.assertIn('id="help-open"', header)
        # Relocated, not rewired: the existing JS write path still targets the id.
        self.assertIn('$("#queue-total").textContent = parts.join(" · ");', self.html)
        # Capacity counts agent slots, not tasks: it rides the /api/queue
        # payload but never the task-unit header strip or the mirrored title.
        self.assertNotIn('parts.push("capacity "', self.html)
        self.assertNotIn('parts.push("cap "', self.html)
        stats = re.search(r"#queue-total \{([^}]*)\}", self.html).group(1)
        clock = re.search(r"#clock \{([^}]*)\}", self.html).group(1)
        # Same instrument treatment as the clock, not a second visual language.
        for rule in ("font-family: var(--mono);", "font-size: 13px;",
                     "font-variant-numeric: tabular-nums;", "letter-spacing: .12em;",
                     "color: var(--accent);"):
            self.assertIn(rule, stats)
            self.assertIn(rule, clock)
        # Centered in the free strip and shrink-safe: it truncates rather than
        # overlapping the hidden chips or the clock.
        for rule in ("flex: 1 1 auto;", "text-align: center;", "min-width: 0;",
                     "white-space: nowrap;", "text-overflow: ellipsis;"):
            self.assertIn(rule, stats)
        empty = re.search(r"#queue-total:empty \{([^}]*)\}", self.html).group(1)
        self.assertIn("display: none;", empty)
        # The clock box hugs HH:MM:SS (no oversized slot, no digit wrap) while
        # tabular numerals keep the seconds from shifting the layout.
        self.assertIn("flex: 0 0 auto;", clock)
        self.assertIn("white-space: nowrap;", clock)
        self.assertNotIn("width: 8.75rem;", clock)
        self.assertNotIn("width: 6.5rem;", clock)


    def test_tabs_mode_is_gone_not_just_hidden(self):
        # Columns is the only layout: the toggle, its CSS and its state are
        # removed rather than hidden, so no dead tab-mode branch remains.
        for dead in ("mode-tabs", "dock-tabs", "dock-modes", "setDockMode", "dock.tab"):
            self.assertNotIn(dead, self.html)

    def test_panel_renderers_keep_the_scroll_body_class(self):
        # Regression for the 2026-11-21 follow-up: three renderers replaced the
        # "loading…" placeholder with `box.className = ""`, which also dropped
        # panel-body. Tabs mode then had no bounded body to scroll and #left's
        # overflow: hidden clipped the rows, so nothing scrolled at all.
        self.assertNotIn('box.className = "";', self.html)
        for fn, panel in (("renderQueue", "queue"), ("renderBacklog", "backlog"),
                          ("renderHistory", "history")):
            start = self.html.index("function %s(" % fn)
            render = self.html[start:start + 1500]
            self.assertIn('const box = $("#%s");' % panel, render)
            self.assertIn('box.classList.remove("empty");', render)
            self.assertNotIn("box.className", render)
        # No renderer may assign a class list to a panel root wholesale.
        self.assertNotRegex(
            self.html,
            r'\$\("#(agents|queue|backlog|active|messages|history)"\)\.className\s*=')
        # Every panel root still declares panel-body in the served markup.
        self.assertEqual(len(re.findall(r'class="[^"]*\bpanel-body\b', self.html)),
                         len(PANELS))

    def test_panel_scroll_chain_has_no_tab_mode(self):
        # Panel roots still declare a head plus exactly one body, but the
        # retired tab-mode single-track rule must be gone.
        tree = _PanelTree()
        tree.feed(self.html)
        roots = [(i, x) for i, x in enumerate(tree.tags) if x[0] == "div"
                 and "panel" in (x[1].get("class") or "").split()
                 and x[3] is not None and x[3][0] == "section"
                 and x[3][1].get("id") == "left"]
        self.assertEqual(len(roots), len(PANELS))
        for index, (_tag, attr, depth, _parent) in roots:
            direct = []
            for tag, child, child_depth, _p in tree.tags[index + 1:]:
                if child_depth <= depth:
                    break
                if child_depth == depth + 1:
                    direct.append((tag, child))
            self.assertEqual(len(direct), 2, attr.get("data-name"))
            self.assertIn("panel-head", (direct[0][1].get("class") or "").split())
            self.assertIn("panel-body", (direct[1][1].get("class") or "").split())
        self.assertNotIn("mode-tabs", self.html)
        self.assertIn("height: 100vh; height: 100dvh; overflow: hidden;", self.html)
        self.assertIn("#follow-dock { display: flex; flex-direction: column;", self.html)

    def test_every_panel_has_one_scroll_body_after_its_head(self):
        sections = self._block('<section id="left" class="mode-columns">', "</section>")
        self.assertEqual(sections.count('class="panel"'), len(PANELS))
        self.assertEqual(len(re.findall(r'class="[^"]*\bpanel-body\b', sections)),
                         len(PANELS))
        panels = re.split(r'<div class="panel"', sections)[1:]
        self.assertEqual(len(panels), len(PANELS))
        for panel_html in panels:
            self.assertIn('class="panel-head"', panel_html)
            self.assertLess(panel_html.index('class="panel-head"'),
                            panel_html.index('panel-body'))
            self.assertEqual(len(re.findall(r'\bpanel-body\b', panel_html)), 1)
        self.assertIn("const WORKSPACES = [", self.html)
        self.assertNotIn("mode-tabs", self.html)

    def test_narrow_viewports_stack_with_transcript_last(self):
        media = self._block("@media (max-width: 900px)", "@media (max-width: 420px)")
        self.assertIn("display: flex; flex-direction: column;", media)
        self.assertIn("#left, #left.mode-columns { order: 1;", media)
        self.assertIn(".composer { order: 2;", media)
        # Stacked page keeps DOM order: the band height and pinned width are
        # released, nothing is re-parented, and panels size to content.
        self.assertIn("flex: 1 1 auto; height: auto; width: auto;", media)
        self.assertIn("max-height: 78dvh;", media)
        self.assertNotIn('id="detail"', self.html)
        self.assertNotIn("body.rail", media)

    def test_mobile_box_container_is_content_sized(self):
        # PR #792 follow-up: the generic `#left > .panel { max-height: none }`
        # restatement in this block is LOWER specificity than the ID-scoped
        # box rule, so the box rule must itself release the band. Otherwise,
        # with overflow: visible, a 4+ panel stack paints outside the border.
        media = self._block("@media (max-width: 900px)", "@media (max-width: 420px)")
        rule = re.search(
            r"body\.mode-columns #left > \.panel\.box \{\s*([^}]*)\}", media)
        self.assertIsNotNone(rule, "mobile .panel.box rule not found")
        declarations = rule.group(1)
        self.assertIn("max-height: none;", declarations)
        self.assertNotIn("78dvh", declarations)
        self.assertIn("height: auto;", declarations)

    def test_respond_tab_hosts_the_shared_answer_box(self):
        compose = self._block('id="compose-panel"', "</section>")
        self.assertIn('id="compose-pane-respond"', compose)
        self.assertLess(compose.index('id="compose-tabs"'),
                        compose.index('id="d-answer"'))
        self.assertLess(compose.index('id="compose-pane-respond"'),
                        compose.index('id="d-answer"'))
        follow = self._block('id="follow-dock"', 'data-panel="agents"')
        self.assertLess(follow.index('id="d-failure"'), follow.index('id="d-actions"'))
        self.assertLess(follow.index('id="d-actions"'), follow.index('id="transcript"'))
        self.assertIn('"/answer"', self.html)
        self.assertIn('{ body: text }', self.html)
        self.assertIn("Send answer", self.html)

    def test_answer_send_button_sits_beside_the_textarea(self):
        # The answer submit rides the textarea row, mirroring Send work's
        # compose-send layout (msg_1795794744674fb3a64).
        row = self.html[self.html.index(".answer-send {"):]
        row = row[:row.index(".answer-status {")]
        self.assertIn("display: flex;", row)
        self.assertIn("flex-wrap: wrap;", row)
        self.assertIn("align-items: stretch;", row)
        self.assertIn(".answer-send > textarea {", row)
        self.assertIn("flex: 1 1 160px;", row)
        rule = self.html[self.html.index(".answer-send > button {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("flex: 0 0 auto;", rule)
        self.assertIn("align-self: stretch;", rule)
        self.assertIn("min-width: 44px;", rule)
        self.assertIn("min-height: 44px;", rule)
        self.assertIn("white-space: nowrap;", rule)
        ring = self.html[self.html.index(".answer-send > button:focus-visible {"):]
        ring = ring[:ring.index("}")]
        self.assertIn("outline: 2px solid var(--accent);", ring)
        # One builder builds both the messages and outbox forms, so the row
        # wraps the same textarea and button it used to append one after the
        # other.
        start = self.html.index("function answerFormElement")
        builder = self.html[start:self.html.index("// ---- outbox panel", start)]
        self.assertIn('sendRow.className = "answer-send";', builder)
        self.assertLess(builder.index("sendRow.appendChild(input);"),
                        builder.index("sendRow.appendChild(send);"))
        self.assertIn("wrap.appendChild(sendRow);", builder)
        self.assertNotIn("wrap.appendChild(send);", builder)

    def test_answer_escapes_and_surfaces_errors(self):
        # User/agent text only ever lands in the DOM through textContent.
        start = self.html.index("function renderAnswerBox")
        block = self.html[start:self.html.index("function ago(", start)]
        # Only empty-string resets are allowed; no interpolated markup.
        assignments = [m.group(1).strip() for m in re.finditer(r"innerHTML\s*=\s*([^;\n]*)", block)]
        self.assertTrue(assignments)
        self.assertEqual(set(assignments), {'""'})
        # The route is live (PR #101): a failed answer explains itself inline
        # instead of hiding the control.
        self.assertNotIn("answerSupported", self.html)
        self.assertIn('answerStatus(why, "bad")', block)
        self.assertIn("err.status === 404", block)
        self.assertIn("loadOverview();", block)

    def test_composer_packs_op_and_task_selects_with_send_inline(self):
        # Short dock cells: the operation/task selectors share one wrapping row
        # and Send rides the body row instead of a footer, so the button stays
        # reachable without scrolling the panel (msg_1795780315303663a48).
        self.assertIn(".compose-picks { display: flex; flex-wrap: wrap;", self.html)
        self.assertIn(".compose-send {", self.html)
        self.assertIn(".compose-send > textarea {", self.html)
        self.assertIn(".composer textarea { grid-column: auto; min-height: 72px;", self.html)
        form = self.html[self.html.index('<form id="send">'):]
        form = form[:form.index("</form>")]
        picks = form[form.index('<div class="compose-picks">'):]
        picks = picks[:picks.index("</div>")]
        for name in ('name="to"', 'name="type"', 'name="priority"'):
            self.assertIn(name, picks)
        send = form[form.index('<div class="compose-send">'):]
        send = send[:send.index("</div>")]
        self.assertLess(send.index('name="body"'), send.index('type="submit"'))
        self.assertNotIn('<div class="compose-send">', picks)

    def _compose_send_button(self) -> str:
        form = self.html[self.html.index('<form id="send">'):]
        form = form[:form.index("</form>")]
        send = form[form.index('<div class="compose-send">'):]
        send = send[:send.index("</div>")]
        return send[send.index("<button"):send.index("</button>") + len("</button>")]

    def test_composer_send_button_is_a_currentcolor_icon(self):
        # Send is a paper-plane icon, not a text label, while the accessible
        # name and submit behaviour stay intact (msg_179578414658795a14f).
        button = self._compose_send_button()
        self.assertIn('type="submit"', button)
        self.assertIn('aria-label="Send"', button)
        self.assertIn("<svg", button)
        self.assertIn("<title>Send</title>", button)
        self.assertIn("currentColor", button)
        # No visible text label and no external asset or icon font.
        self.assertNotRegex(button, r"<button[^>]*>\s*Send\s*<")
        self.assertNotIn("http", button)
        text = re.sub(r"<svg.*?</svg>", "", button, flags=re.S)
        self.assertEqual(re.sub(r"<[^>]+>", "", text).strip(), "")

    def test_compose_send_button_stretches_to_the_textarea_height(self):
        # The button boxes with the textarea at every breakpoint: the pair
        # stretches, so no fixed height drifts when the font changes, and the
        # wrapped mobile button keeps a 44px touch target.
        pair = self.html[self.html.index(".compose-send {"):]
        pair = pair[:pair.index(".composer input")]
        self.assertIn("align-items: stretch;", pair)
        self.assertNotIn("align-items: flex-start;", pair)
        rule = self.html[self.html.index(".compose-send > button {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("align-self: stretch;", rule)
        self.assertIn("min-width: 44px;", rule)
        self.assertIn("min-height: 44px;", rule)
        self.assertNotRegex(rule, r"(?<!min-)(?<!max-)height:")
        # The icon swap keeps a visible keyboard focus ring.
        ring = self.html[self.html.index(".compose-send > button:focus-visible {"):]
        ring = ring[:ring.index("}")]
        self.assertIn("outline: 2px solid var(--accent);", ring)

    def test_composer_offers_email_notifications_off_by_default(self):
        notify = [c for c in self.parser.checkboxes if c.get("name") == "notify_email"]
        self.assertEqual(len(notify), 1)
        self.assertEqual(notify[0].get("value"), "all")
        self.assertNotIn("checked", notify[0])
        self.assertIn("Email me all notifications for this task", self.html)

    def test_no_external_assets_or_fonts(self):
        self.assertEqual(self.parser.external, [])
        self.assertNotIn("@import", self.html)
        self.assertIsNone(re.search(r"<link\b", self.html, re.I))

    # ---- the watched run changes only when the human clicks -------------

    def _block(self, start_marker: str, end_marker: str) -> str:
        start = self.html.index(start_marker)
        return self.html[start:self.html.index(end_marker, start)]

    def test_no_call_site_but_a_click_selects_a_run(self):
        # Human decision 2026-11-21: nothing moves the watched run on its own.
        self.assertNotIn("followActiveRun", self.html)
        self.assertNotIn("pendingFollow", self.html)
        self.assertNotIn("applyPendingFollow", self.html)
        overview = self._block("async function loadOverview", "function eventNode")
        self.assertIn("renderOverview();", overview)
        for call in ("openRun(", "openMessage(", "followActiveRun"):
            self.assertNotIn(call, overview)
        rendered = self._block("function renderOverview", "function renderFilters")
        # Only click handlers may select from the overview list.
        self.assertEqual(rendered.count("openRun("), 1)
        self.assertIn("el.onclick = () => openRun(r.run_id, { trigger: el });", rendered)
        self.assertIn("el.onclick = () => openMessage(m.id, { trigger: el });", rendered)
        # Nothing but a handler body mentions those functions.
        for name in ("openRun", "openMessage"):
            for m in re.finditer(name + r"\([^;]*", rendered):
                before = rendered[max(0, m.start() - 24):m.start()]
                self.assertIn("=> ", before)

    def test_stream_end_only_refreshes_the_lists(self):
        handler = self._block('es.addEventListener("end"', "es.onerror")
        self.assertIn("loadOverview();", handler)
        for call in ("openRun(", "openMessage(", "followActiveRun"):
            self.assertNotIn(call, handler)

    def test_a_message_refresh_keeps_the_watched_run(self):
        # Clicking a message may show its newest run; a keepRun refresh may not.
        message = self._block("async function openMessage", "// --8<-- run-failure:pure")
        self.assertIn("if (latest && !keepRun) {", message)
        self.assertLess(message.index("if (latest && !keepRun) {"),
                        message.index("await openRun(latest.id"))
        self.assertIn("if (state.messageId === m.id) {\n        openMessage(m.id, { keepRun: true, reveal: false }).catch(() => {});",
                      self.html)
        # The refresh is immediate: a delayed re-open pulled the human back to
        # the answered task after they had selected another one.
        self.assertNotIn("setTimeout(() => {\n        if (state.messageId === m.id)", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the Respond tab")
    def test_respond_tab_attention_and_count_mirror_needs_input(self):
        prelude = (
            'function makeEl(tag) {\n'
            '  const el = { tag, className: "", textContent: "", children: [], hidden: false,\n'
            '    dataset: {}, attrs: {}, tabIndex: 0, onclick: null, onkeydown: null,\n'
            '    classList: { toggle(cls, on) { el._cls = el._cls || {}; el._cls[cls] = !!on; },\n'
            '                  add(cls) { el._cls = el._cls || {}; el._cls[cls] = true; },\n'
            '                  remove(cls) { el._cls = el._cls || {}; el._cls[cls] = false; },\n'
            '                  contains(cls) { return !!(el._cls && el._cls[cls]); } },\n'
            '    setAttribute(k, v) { this.attrs[k] = v; },\n'
            '    removeAttribute(k) { delete this.attrs[k]; },\n'
            '    appendChild(c) { this.children.push(c); return c; },\n'
            '    append(...cs) { this.children.push(...cs); },\n'
            '    querySelector() { return null; } };\n'
            '  return el;\n'
            '}\n'
            'const nodes = {};\n'
            'const $ = (sel) => (nodes[sel] = nodes[sel] || makeEl("div"));\n'
            'const document = { createElement: makeEl, activeElement: null,\n'
            '  querySelectorAll(sel) {\n'
            '    if (sel === "#compose-tabs [data-compose-tab]" )\n'
            '      return [Object.assign(makeEl("button"), { dataset: { composeTab: "send" } }),\n'
            '              Object.assign(makeEl("button"), { dataset: { composeTab: "respond" } })];\n'
            '    return [];\n'
            '  },\n'
            '  querySelector() { return null; } };\n'
            'const COMPOSE = "compose";\n'
            'const answerDetails = new Map();\n'
            'const answeredMessages = new Map();\n'
            'let answerMessageId = null;\n'
            'const dock = { workspace: "w1", hidden: {} };\n'
            'function panelWorkspace() { return "w1"; }\n'
            'function workspaceById(id) { return id; }\n'
            'function answerEntry(m) { return answeredMessages.get(m.id) || null; }\n'
            'function renderAnswerBox() {}\n'
            'function clearAnswerPanel() {}\n'
            'function outboxUnseenNeeds() { return []; }\n'
            'function outboxVisibleHere() { return true; }\n'
            'function api() { return Promise.resolve({}); }\n'
            'function rememberAnswerDetail() {}\n'
            'const state = { overview: { messages: [\n'
            '  { id: "m1", state: "needs_input", subject: "first", created_at: "2026-12-26T01:00:00Z" },\n'
            '  { id: "m2", state: "needs_input", subject: "second", created_at: "2026-12-26T02:00:00Z" },\n'
            '  { id: "m3", state: "done", subject: "done", created_at: "2026-12-26T03:00:00Z" } ] } };\n'
        )
        body = (
            'const before = { tab: composeTab, count: respondPendingCount(),\n'
            '  waiting: respondWaiting().map((m) => m.id) };\n'
            'applyRespondAttention();\n'
            'const tab = nodes["#compose-tab-respond"];\n'
            'const badge = nodes["#respond-badge"];\n'
            'const cue = nodes["#respond-cue"];\n'
            'const panel = nodes["#compose-panel"];\n'
            'const after = { badge: badge.textContent, badgeHidden: badge.hidden,\n'
            '  cue: cue.textContent, cueHidden: cue.hidden,\n'
            '  needs: tab.classList.contains("needs"), current: tab.attrs["aria-current"],\n'
            '  label: tab.attrs["aria-label"], alert: panel.classList.contains("needs-alert") };\n'
            'answeredMessages.set("m2", { text: "yes", attempts: 1 });\n'
            'const answered = { count: respondPendingCount(), waiting: respondWaiting().map((m) => m.id) };\n'
            'applyRespondAttention();\n'
            'const quiet = { badge: badge.textContent, hidden: badge.hidden,\n'
            '  needs: tab.classList.contains("needs"), current: tab.attrs["aria-current"] };\n'
            'state.overview.messages = [];\n'
            'answeredMessages.clear();\n'
            'applyRespondAttention();\n'
            'console.log(JSON.stringify({ before, after, answered, quiet,\n'
            '  empty: { badge: badge.textContent, hidden: badge.hidden, cue: cue.textContent,\n'
            '           cueHidden: cue.hidden, alert: panel.classList.contains("needs-alert") } }));\n'
        )
        out = self._dock_js(
            "function answerCollapse", "// ---- outbox panel",
            prelude, body)
        report = json.loads(out)
        self.assertEqual(report["before"], {"tab": "send", "count": 2,
                                            "waiting": ["m2", "m1"]})
        self.assertEqual(report["after"]["badge"], "2")
        self.assertFalse(report["after"]["badgeHidden"])
        self.assertIn("2 waiting", report["after"]["cue"])
        self.assertFalse(report["after"]["cueHidden"])
        self.assertTrue(report["after"]["needs"])
        self.assertEqual(report["after"]["current"], "true")
        self.assertIn("2 questions waiting", report["after"]["label"])
        self.assertTrue(report["after"]["alert"])
        # A locally answered message drops out of the pending count at once.
        self.assertEqual(report["answered"], {"count": 1, "waiting": ["m1"]})
        self.assertTrue(report["quiet"]["needs"])
        self.assertEqual(report["quiet"]["current"], "true")
        # No needs_input message: the badge, cue and panel highlight go quiet,
        # while the Respond tab itself stays present with its empty state.
        self.assertEqual(report["empty"], {"badge": "", "hidden": True, "cue": "",
                                           "cueHidden": True, "alert": False})

    @unittest.skipUnless(NODE, "node is required to exercise the Respond tab")
    def test_respond_tab_keeps_a_hidden_or_off_workspace_cue_in_the_header(self):
        prelude = (
            'function makeEl(tag) {\n'
            '  const el = { tag, className: "", textContent: "", children: [], hidden: false,\n'
            '    dataset: {}, attrs: {}, classList: { toggle(c, on) { el._cls = el._cls || {};\n'
            '      el._cls[c] = !!on; }, add(c) { (el._cls = el._cls || {})[c] = true; },\n'
            '      remove(c) { (el._cls = el._cls || {})[c] = false; },\n'
            '      contains(c) { return !!(el._cls && el._cls[c]); } },\n'
            '    setAttribute(k, v) { this.attrs[k] = v; },\n'
            '    removeAttribute(k) { delete this.attrs[k]; },\n'
            '    appendChild(c) { this.children.push(c); return c; } };\n'
            '  return el;\n'
            '}\n'
            'const nodes = {};\n'
            'const $ = (sel) => (nodes[sel] = nodes[sel] || makeEl("div"));\n'
            'const document = { createElement: makeEl, querySelectorAll() { return []; } };\n'
            'const COMPOSE = "compose";\n'
            'let hiddenCompose = false;\n'
            'const answeredMessages = new Map();\n'
            'function answerEntry() { return null; }\n'
            'function outboxUnseenNeeds() { return []; }\n'
            'const dock = { workspace: "w1", hidden: {} };\n'
            'function workspaceById(id) { return id; }\n'
            'function panelWorkspace(id) { return id === "compose" ? "w1" : "w1"; }\n'
            'const state = { overview: { messages: [\n'
            '  { id: "m1", state: "needs_input", subject: "q", created_at: "2026-12-26T01:00:00Z" } ] } };\n'
        )
        body = (
            'const panel = $("#compose-panel");\n'
            'const add = $("#dock-add-panel");\n'
            'const shown = { hidden: respondHiddenAttention() };\n'
            'applyRespondAttention();\n'
            'const beforeAdd = add.classList.contains("needs");\n'
            'panel.classList.add("hidden-panel");\n'
            'const hidden = { hidden: respondHiddenAttention() };\n'
            'applyRespondAttention();\n'
            'const afterAdd = add.classList.contains("needs");\n'
            'state.overview.messages = [];\n'
            'applyRespondAttention();\n'
            'console.log(JSON.stringify({ shown, beforeAdd, hidden, afterAdd,\n'
            '  quietAdd: add.classList.contains("needs") }));\n'
        )
        out = self._dock_js("function answerCollapse", "// ---- outbox panel", prelude, body)
        report = json.loads(out)
        self.assertFalse(report["shown"]["hidden"])
        self.assertFalse(report["beforeAdd"])
        self.assertTrue(report["hidden"]["hidden"])
        self.assertTrue(report["afterAdd"])
        self.assertFalse(report["quietAdd"])

    @unittest.skipUnless(NODE, "node is required to exercise the saved dock payload")
    def test_saved_dock_payload_tolerates_the_removed_result_panel(self):
        binder = ("const __store = {};\n"
                  "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                  " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n")
        out = self._dock_js(
            "const PANELS =", "// --8<-- end dock-state", binder,
            'localStorage.setItem("agents.dock.v1", JSON.stringify({\n'
            '  workspace: "w1", order: ["follow", "result", "agents", "queue"],\n'
            '  placement: { follow: "w1", result: "w1", queue: "w2" },\n'
            '  boxes: ["box1", "box2"],\n'
            '  boxPlacement: { box1: "w1", box2: "w1" },\n'
            '  boxParent: { follow: "box1", result: "box2" },\n'
            '  hidden: { result: true },\n'
            '  hiddenWs: { w1: { result: true }, w2: {}, w3: {}, w4: {} } }));\n'
            "loadDock();\n"
            "saveDock();\n"
            "const saved = JSON.parse(localStorage.getItem(\"agents.dock.v1\"));\n"
            "console.log(JSON.stringify({ order: dock.order,\n"
            "  boxes: dock.boxes, placement: Object.keys(dock.placement),\n"
            "  parent: dock.boxParent, hiddenW1: Object.keys(dock.hiddenWs.w1),\n"
            "  savedOrder: saved.order, savedBoxes: saved.boxes,\n"
            "  inOrder: dock.order.indexOf(\"result\"), inPlacement: \"result\" in dock.placement }));\n",
        )
        report = json.loads(out)
        self.assertEqual(report["inOrder"], -1)
        self.assertFalse(report["inPlacement"])
        self.assertEqual(report["boxes"], ["box1"])
        self.assertNotIn("result", report["order"])
        self.assertNotIn("result", report["parent"])
        self.assertNotIn("result", report["hiddenW1"])
        self.assertNotIn("result", report["savedOrder"])
        self.assertEqual(report["savedBoxes"], ["box1"])
        self.assertIn("follow", report["parent"])

    @unittest.skipUnless(NODE, "node is required to exercise run failure rendering")
    def test_failed_run_renders_failure_class_and_tool_error_class(self):
        prelude = (
            'function makeEl(tag) {\n'
            '  return { tag, className: "", textContent: "", children: [], hidden: false,\n'
            '    _html: "", set innerHTML(v) { this._html = String(v);\n'
            '      if (!v) this.children = []; },\n'
            '    get innerHTML() { return this._html; },\n'
            '    appendChild(c) { this.children.push(c); return c; } };\n'
            '}\n'
            'const box = makeEl("div"); box.hidden = true;\n'
            'const $ = (sel) => (sel === "#d-failure" ? box : null);\n'
            'const document = { createElement: makeEl };\n'
        )
        body = (
            'const failureEvent = {\n'
            '  type: "tool.execution_complete",\n'
            '  data: { toolCallId: "c1", success: false,\n'
            '          error: { code: "failure", message: "Path already exists" } },\n'
            '};\n'
            'const events = [\n'
            '  { seq: 1, type: "tool.execution_start",\n'
            '    data: { toolName: "edit", toolCallId: "c1" } },\n'
            '  Object.assign({ seq: 2 }, failureEvent),\n'
            '];\n'
            'const runError = "copilot exited with code 1: session.error: 400 The "\n'
            '  + "`content[].thinking` in the thinking mode must be passed back "\n'
            '  + "to the API.";\n'
            'const failed = { id: "run_1", status: "failed", error: runError };\n'
            'const completed = { id: "run_2", status: "completed", error: null };\n'
            'const snap = () => ({\n'
            '  hidden: box.hidden,\n'
            '  texts: box.children.map((c) => c.textContent),\n'
            '  classes: box.children.map((c) => c.className),\n'
            '});\n'
            'renderRunFailure(failed, events);\n'
            'const failedDom = snap();\n'
            'renderRunFailure(completed, events);\n'
            'const completedDom = snap();\n'
            'console.log(JSON.stringify({\n'
            '  failedModel: runFailureModel(failed, events),\n'
            '  completedModel: runFailureModel(completed, events),\n'
            '  failedDom, completedDom,\n'
            '  runClasses: {\n'
            '    thinking: runFailureClass(runError),\n'
            '    turn: runFailureClass("turn budget reached (80 turns, limit 80)"),\n'
            '    sigterm: runFailureClass("copilot exited with code -15: tail"),\n'
            '    unknown: runFailureClass("something nobody has seen yet"),\n'
            '  },\n'
            '  toolClasses: {\n'
            '    exists: classifyToolError("Path already exists"),\n'
            '    missing: classifyToolError("Parent directory does not exist"),\n'
            '    denied: classifyToolError("opaque", "denied"),\n'
            '    exit: classifyToolError("", "", 2),\n'
            '  },\n'
            '}));\n'
        )
        report = json.loads(self._dock_js(
            "// --8<-- run-failure:pure", "async function openRun",
            prelude, body))
        self.assertEqual(report["failedModel"], {
            "failureClass": "thinking_400",
            "toolErrors": [{"tool": "edit", "error_class": "already_exists"}],
            "errorText": (
                "copilot exited with code 1: session.error: 400 The "
                "`content[].thinking` in the thinking mode must be passed back "
                "to the API."
            ),
        })
        self.assertIsNone(report["completedModel"])
        self.assertTrue(report["failedDom"]["hidden"] is False)
        self.assertEqual(report["failedDom"]["texts"][:2],
                         ["thinking_400", "edit:already_exists"])
        self.assertIn("badge failure-class", report["failedDom"]["classes"][0])
        self.assertIn("badge tool-error", report["failedDom"]["classes"][1])
        # A completed run paints nothing in the failure strip, even when an
        # earlier tool call failed and the run recovered.
        self.assertEqual(report["completedDom"],
                         {"hidden": True, "texts": [], "classes": []})
        self.assertEqual(report["runClasses"], {
            "thinking": "thinking_400",
            "turn": "turn_budget",
            "sigterm": "external_sigterm",
            "unknown": "unknown",
        })
        self.assertEqual(report["toolClasses"], {
            "exists": "already_exists",
            "missing": "missing_path",
            "denied": "denied",
            "exit": "exit_code",
        })
        # The run detail panel wires the strip into openRun and clears it for
        # a message with no runs; the batch read carries the events.
        run = self._block("async function openRun", '$("#send").addEventListener')
        self.assertIn("renderRunFailure(run, run.events);", run)
        events_read = self._block("async function loadEvents", "function stopStream")
        self.assertIn("events: Array.isArray(data.events) ? data.events : []", events_read)
        message = self._block("async function openMessage", "// --8<-- run-failure:pure")
        self.assertIn("renderRunFailure(null, []);", message)
        self.assertIn('id="d-failure"', self.html)

    def test_selection_is_remembered_and_restored(self):
        self.assertIn('const SELECTION_KEY = "agents.selection.v1";', self.html)
        self.assertIn("localStorage.setItem(SELECTION_KEY", self.html)
        run = self._block("async function openRun", '$("#send").addEventListener')
        self.assertIn("rememberSelection();", run)
        self.assertLess(run.index("rememberSelection();"), run.index("renderOverview();"))
        # A reload restores only a selection the human made earlier.
        self.assertIn("restoreSelection();", self.html)
        self.assertIn("if (!saved || !saved.runId) return;", self.html)

    def test_completed_runs_controls_and_markers_are_gone(self):
        for stale in ('id="attention"', 'id="clear-finished"', 'id="open-latest"',
                      'id="d-follow"', "Clear all", 'btn.textContent = "Open "',
                      "renderAttention", "clearFinishedRuns", "clearFinishedMarkers",
                      "finishedClearVisible", "noteRunTransitions", "attentionCounts",
                      "state.finishedRuns", "finishedRuns:", "finished since you left",
                      "badge att", ".badge.att", "#open-latest", "#clear-finished",
                      "#attention", "finished-clear", "#d-follow {"):
            self.assertNotIn(stale, self.html)
        # History stays; the retired Result panel's run list and cards are gone.
        self.assertIn('id="history"', self.html)
        for gone in ('id="d-runs"', "renderRunList", "renderResult",
                     "safeResultUrl", "result-url"):
            self.assertNotIn(gone, self.html)

    def test_clicking_a_run_or_message_still_opens_it(self):
        self.assertIn("el.onclick = () => openMessage(m.id, { trigger: el });", self.html)
        self.assertIn("el.onclick = () => openRun(r.run_id, { trigger: el });", self.html)

    def test_agent_rows_open_the_agents_running_run(self):
        row = self._block("// --8<-- agent-row:pure", "// --8<-- end agent-row:pure")
        # The run id is resolved from o.active by agent name, first match:
        # o.active is server-ordered, most recently started first.
        self.assertIn("function activeRunFor(name, active) {", row)
        self.assertIn("(active || []).find((r) => r.agent === name && r.run_id)", row)
        self.assertIn("const run = activeRunFor(a.name, active);", row)
        self.assertIn("const open = () => openRun(run.run_id, { trigger: row });", row)
        self.assertIn("o.active is ordered by the server", row)
        self.assertIn("agents.appendChild(renderAgentRow(a, live))", self.html)
        # Clickable rows are still a plain div, not a link.
        self.assertNotIn("<a ", row)
        self.assertNotIn("href", row)
        self.assertIn('row.setAttribute("role", "button");', row)
        self.assertIn("row.tabIndex = 0;", row)
        self.assertIn('row.title = "Open run: "', row)
        for key in ('ev.key === "Enter"', 'ev.key === " "', 'ev.key === "Spacebar"'):
            self.assertIn(key, row)
        self.assertIn("ev.preventDefault();", row)
        # Affordance lives on .has-run only, so inert rows keep the default
        # cursor and never look clickable.
        self.assertIn(".agent.has-run { cursor: pointer; }", self.html)
        self.assertIn(".agent.has-run:hover, .agent.has-run:focus-visible", self.html)
        self.assertNotIn(".agent:hover {", self.html)
        # One openRun call, inside the click handler: renderAgentRow never
        # opens a run by itself.
        self.assertEqual(row.count("openRun("), 1)
        before = row[:row.index("openRun(")]
        self.assertIn("=> ", before[before.rindex("\n") if "\n" in before else 0:])

    @unittest.skipUnless(NODE, "node is required to exercise agent rows")
    def test_clicking_or_keying_an_agent_row_opens_its_run(self):
        prelude = (
            'const opened = [];\n'
            'function openRun(id) { opened.push(id); return Promise.resolve(); }\n'
            'function makeEl(tag) {\n'
            '  const cls = new Set();\n'
            '  return { tag, className: "", textContent: "", children: [], attrs: {},\n'
            '    title: "", tabIndex: -1, onclick: null, onkeydown: null,\n'
            '    setAttribute(k, v) { this.attrs[k] = v; },\n'
            '    classList: { add(c) { cls.add(c); }, has(c) { return cls.has(c); } },\n'
            '    append(...els) { this.children.push(...els); },\n'
            '    classes() { return Array.from(cls); } };\n'
            '}\n'
            'const document = { createElement(tag) { return makeEl(tag); } };\n'
        )
        body = (
            'const active = [\n'
            '  { agent: "ops", run_id: "run-new", subject: "newest ops run" },\n'
            '  { agent: "ops", run_id: "run-old", subject: "older ops run" },\n'
            '  { agent: "pm", run_id: "run-pm", subject: "pm run" }\n'
            '];\n'
            'const ops = renderAgentRow({ name: "ops", role: "ops", state: "running", queued: 2 }, active);\n'
            'const triage = renderAgentRow({ name: "triage", role: "triage", state: "idle" }, active);\n'
            'const tap = (row, key) => { const ev = { key, prevented: 0,\n'
            '  preventDefault() { this.prevented += 1; } }; row.onkeydown(ev); return ev.prevented; };\n'
            'const before = opened.length;\n'
            'ops.onclick();\n'
            'const enter = tap(ops, "Enter");\n'
            'const space = tap(ops, " ");\n'
            'const other = tap(ops, "x");\n'
            'console.log(JSON.stringify({\n'
            '  opened,\n'
            '  ops: { tag: ops.tag, classes: ops.classes(), role: ops.attrs.role,\n'
            '         tabIndex: ops.tabIndex, title: ops.title,\n'
            '         click: typeof ops.onclick, key: typeof ops.onkeydown },\n'
            '  triage: { tag: triage.tag, classes: triage.classes(),\n'
            '            role: triage.attrs.role || null, title: triage.title,\n'
            '            inertClick: triage.onclick === null,\n'
            '            inertKey: triage.onkeydown === null, tabIndex: triage.tabIndex },\n'
            '  text: [ops.children[0].textContent, ops.children[1].textContent,\n'
            '         ops.children[2].textContent],\n'
            '  before, enter, space, other\n'
            '}));\n'
        )
        out = self._dock_js("// --8<-- agent-row:pure", "// --8<-- end agent-row:pure", prelude, body)
        report = json.loads(out)
        # First (most recent) match wins, and only a human gesture opens it.
        self.assertEqual(report["opened"], ["run-new", "run-new", "run-new"])
        self.assertEqual(report["before"], 0)
        self.assertEqual((report["enter"], report["space"]), (1, 1))
        self.assertEqual(report["other"], 0)
        self.assertEqual(report["ops"]["tag"], "div")
        self.assertEqual(report["ops"]["role"], "button")
        self.assertEqual(report["ops"]["tabIndex"], 0)
        self.assertIn("has-run", report["ops"]["classes"])
        self.assertEqual(report["ops"]["title"], "Open run: newest ops run")
        self.assertEqual((report["ops"]["click"], report["ops"]["key"]), ("function", "function"))
        # Name/role/state text, including the queued suffix, is unchanged.
        self.assertEqual(report["text"], ["ops", "ops", "running \u00b7 2 queued"])
        # An agent with no running run stays inert: no handler, no focus
        # target, no pointer affordance.
        self.assertEqual(report["triage"]["tag"], "div")
        self.assertEqual(report["triage"]["classes"], [])
        self.assertIsNone(report["triage"]["role"])
        self.assertEqual(report["triage"]["title"], "")
        self.assertTrue(report["triage"]["inertClick"])
        self.assertTrue(report["triage"]["inertKey"])
        self.assertEqual(report["triage"]["tabIndex"], -1)

    def test_runs_that_need_input_are_marked_without_opening(self):
        self.assertIn('(m.state === "needs_input" ? " needs-input" : "")', self.html)
        self.assertIn('.msg.needs-input { border-left: 3px solid var(--warn); }', self.html)
        rendered = self._block('const list = $("#messages");', 'if (!shown.length)')
        # The list only marks the row; opening still needs a click.
        self.assertEqual(rendered.count("openMessage("), 1)
        before = rendered[:rendered.index("openMessage(")]
        self.assertIn("el.onclick = () => ", before[before.rindex("\n") + 1:])
        self.assertNotIn("followActiveRun", self.html)

    # ---- a needs_input answer in progress is never disturbed ------------

    def test_typed_answer_and_selection_survive_a_re_render(self):
        render = self._block("function renderAnswerBox", "function ago(")
        # Capture happens before the old form is thrown away ...
        self.assertLess(render.index("captureAnswerDraft()"), render.index('box.innerHTML = ""'))
        # ... and is replayed into the rebuilt textarea.
        self.assertIn("const draft = answerDrafts.get(m.id);", render)
        self.assertIn("input.value = draft.value;", render)
        self.assertIn("setAnswerSelection(input, draft);", render)
        self.assertIn("input.addEventListener(\"input\"", render)
        # Focus returns to the same control when the render was for that message.
        self.assertIn("answerFocus.id === m.id", render)
        self.assertIn("target.focus();", render)
        self.assertIn("answerFocus.field === \"send\"", render)
        # A successful send drops the draft so it cannot resurface.
        self.assertIn("answerDrafts.delete(answeredId);", render)

    def test_busy_answer_form_is_never_rendered_over(self):
        render = self._block("function renderAnswerBox", "function ago(")
        self.assertIn("rememberAnswerDetail(m, result);", render)
        # Return before the old form is torn down.
        self.assertLess(render.index("answerBlocksFollow()"), render.index('box.innerHTML = ""'))
        self.assertIn("const sameMessage =", render)
        # Value, selection and scroll all round-trip through the draft.
        self.assertIn("scroll: input.scrollTop", self.html)
        self.assertIn("input.scrollTop = draft.scroll || 0;", render)
        # Nothing automatic reaches the form any more (poll/run end/run start).
        self.assertNotIn("openMessage(state.messageId", self.html)

    def test_answer_detail_survives_a_run_without_result(self):
        memo = self._block("function rememberAnswerDetail", "function renderAnswerBox")
        self.assertIn("answerDetails.set(m.id, { questions: qs.slice() });", memo)
        self.assertIn("answerDetails.delete(m.id);", memo)
        render = self._block("function renderAnswerBox", "function ago(")
        # A run switch drops a panel owned by another message, including the
        # "Answer sent" entry (whose answerMessageId is already null).
        runs = self._block("async function openRun", '$("#send").addEventListener')
        self.assertIn("answerPanelOwner()", runs)
        self.assertIn("clearAnswerPanel();", runs)
        self.assertIn("box.dataset.messageId = id;", self.html)
        # A latest run with no result falls back to the questions already known,
        # but a run that reported questions: [] is current and clears them.
        self.assertIn("const known = answerDetails.get(m.id);", render)
        self.assertIn("reportedQuestions(result)", render)
        self.assertIn(': (known ? known.questions : [])', render)
        self.assertIn("else answerDetails.delete(m.id);", memo)
        # An answered message keeps its local entry through later polls.
        self.assertIn("const answeredMessages = new Map();", self.html)
        self.assertIn("answerEntry(m)", render)
        self.assertIn("answeredMessages.get(m.id)", self.html)

    # ---- a submitted answer clears the form without a refresh -----------

    _ANSWER_DOM = (
        'class El {\n'
        '  constructor(tag) {\n'
        '    this.tag = tag; this.className = ""; this.textContent = ""; this.value = "";\n'
        '    this.disabled = false; this.type = ""; this.placeholder = ""; this.dataset = {};\n'
        '    this.attrs = {}; this.children = []; this.scrollTop = 0;\n'
        '    this.selectionStart = 0; this.selectionEnd = 0; this._html = "";\n'
        '  }\n'
        '  set innerHTML(v) { this._html = v; if (!v) this.children = []; }\n'
        '  get innerHTML() { return this._html; }\n'
        '  appendChild(c) { this.children.push(c); return c; }\n'
        '  append(...cs) { this.children.push(...cs); }\n'
        '  setAttribute(k, v) { this.attrs[k] = v; }\n'
        '  addEventListener(t, fn) { this.listeners = this.listeners || {}; this.listeners[t] = fn; }\n'
        '  setSelectionRange(s, e) { this.selectionStart = s; this.selectionEnd = e; }\n'
        '  focus() { document.activeElement = this; }\n'
        '  querySelector(sel) { return descendants(this).find((el) => matches(el, sel)) || null; }\n'
        '  querySelectorAll(sel) { return descendants(this).filter((el) => matches(el, sel)); }\n'
        '}\n'
        'function descendants(el) { return el.children.flatMap((c) => [c].concat(descendants(c))); }\n'
        'function matches(el, sel) {\n'
        '  if (sel.charAt(0) === ".") return (" " + el.className + " ").includes(" " + sel.slice(1) + " ");\n'
        '  return el.tag === sel;\n'
        '}\n'
        'const document = { activeElement: null, createElement: (tag) => new El(tag) };\n'
        'const box = new El("div");\n'
        'function $(sel) { return sel === "#d-answer" ? box : null; }\n'
        'const answerDrafts = new Map();\n'
        'const answerDetails = new Map();\n'
        'const answeredMessages = new Map();\n'
        'let answerMessageId = null;\n'
        'let answerFocus = null;\n'
        'let posted = null;\n'
        'let overviews = 0;\n'
        'let reopened = 0;\n'
        'const state = { messageId: "m1" };\n'
        'function loadOverview() { overviews += 1; }\n'
        'function openMessage() { reopened += 1; return Promise.resolve(); }\n'
        'function requestAnimationFrame() {}\n'
        'function setTimeout() { return 0; }\n'
    )

    def _answer_js(self, post_def: str, body: str) -> str:
        return self._dock_js(
            "function answerWrap", "function ago(",
            self._ANSWER_DOM + post_def,
            body,
        )

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_successful_answer_replaces_the_panel_immediately(self):
        out = self._answer_js(
            'async function post(path, body) { posted = { path, body };'
            ' return { id: "m1", state: "done" }; }\n',
            '(async () => {\n'
            '  const m = { id: "m1", state: "needs_input", body: "Which release?" };\n'
            '  renderAnswerBox(m, { questions: ["Which release?"] });\n'
            '  const input = box.querySelector("textarea");\n'
            '  input.value = "ship it";\n'
            '  const send = box.querySelector("button");\n'
            '  await send.onclick();\n'
            '  const text = (sel) => { const el = box.querySelector(sel);'
            ' return el && el.textContent; };\n'
            '  const after = {\n'
            '    heading: text("h3"), hasTextarea: !!box.querySelector("textarea"),\n'
            '    hasForm: !!box.querySelector("button"), entry: text(".answer-sent"),\n'
            '    answered: answeredMessages.has("m1"),\n'
            '    path: posted && posted.path, sentBody: posted && posted.body.body,\n'
            '    overviews,\n'
            '  };\n'
            '  renderAnswerBox(m, { questions: ["Which release?"] });\n'
            '  const stale = {\n'
            '    heading: text("h3"), hasTextarea: !!box.querySelector("textarea"),\n'
            '    entry: text(".answer-sent"),\n'
            '  };\n'
            '  console.log(JSON.stringify({ after, stale, reopened }));\n'
            '})();\n'
        )
        report = json.loads(out)
        after = report["after"]
        self.assertEqual(after["heading"], "Answer sent")
        self.assertFalse(after["hasTextarea"])
        self.assertFalse(after["hasForm"])
        self.assertEqual(after["entry"], "ship it")
        self.assertTrue(after["answered"])
        self.assertEqual(after["path"], "/api/messages/m1/answer")
        self.assertEqual(after["sentBody"], "ship it")
        self.assertEqual(after["overviews"], 1)
        # The answer POST must not block the task view: it refreshes once.
        self.assertEqual(report["reopened"], 1)
        # A poll that still says needs_input must not resurrect the form.
        self.assertEqual(report["stale"]["heading"], "Answer sent")
        self.assertFalse(report["stale"]["hasTextarea"])
        self.assertEqual(report["stale"]["entry"], "ship it")
        self.assertNotIn("next refresh", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_failed_answer_keeps_the_panel_and_typed_text(self):
        out = self._answer_js(
            'async function post() { const err = new Error("server exploded");'
            ' err.status = 500; throw err; }\n',
            '(async () => {\n'
            '  const m = { id: "m1", state: "needs_input", body: "Which release?" };\n'
            '  renderAnswerBox(m, { questions: ["Which release?"] });\n'
            '  const input = box.querySelector("textarea");\n'
            '  input.value = "keep me";\n'
            '  const send = box.querySelector("button");\n'
            '  await send.onclick();\n'
            '  const status = box.querySelector(".answer-status");\n'
            '  const again = box.querySelector("textarea");\n'
            '  console.log(JSON.stringify({\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    hasTextarea: !!again, value: again && again.value,\n'
            '    status: status && status.textContent,\n'
            '    statusBad: status && status.className,\n'
            '    disabled: send.disabled, answered: answeredMessages.has("m1"),\n'
            '    overviews,\n'
            '  }));\n'
            '})();\n'
        )
        report = json.loads(out)
        self.assertEqual(report["heading"], "Answer required")
        self.assertTrue(report["hasTextarea"])
        self.assertEqual(report["value"], "keep me")
        self.assertEqual(report["status"], "server exploded")
        self.assertIn("bad", report["statusBad"])
        self.assertFalse(report["disabled"])
        self.assertFalse(report["answered"])
        self.assertEqual(report["overviews"], 0)

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_questionless_blocked_run_gets_a_neutral_answer_form(self):
        out = self._answer_js(
            'async function post() { throw new Error("unused"); }\n',
            '(async () => {\n'
            '  const m = { id: "m1", state: "needs_input", body: "Blocked on the vendor." };\n'
            '  renderAnswerBox(m, { status: "blocked", questions: ["Which release?"] });\n'
            '  const asked = {\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    items: box.querySelectorAll("ol").length,\n'
            '  };\n'
            '  // The latest run reported questions: [] - nothing was asked.\n'
            '  renderAnswerBox(m, { status: "blocked", summary: "Vendor never replied.",'
            ' questions: [] });\n'
            '  const blocked = {\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    hasOl: box.querySelectorAll("ol").length,\n'
            '    hasTextarea: !!box.querySelector("textarea"),\n'
            '    mentionsAnswerRequired: box.innerHTML.includes("Answer required"),\n'
            '    summary: box.querySelector(".answer-ask").textContent,\n'
            '  };\n'
            '  // A later poll with no result yet must not replay the old questions.\n'
            '  renderAnswerBox(m, null);\n'
            '  const later = {\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    hasOl: box.querySelectorAll("ol").length,\n'
            '    hasTextarea: !!box.querySelector("textarea"),\n'
            '  };\n'
            '  console.log(JSON.stringify({ asked, blocked, later }));\n'
            '})();\n'
        )
        report = json.loads(out)
        self.assertEqual(report["asked"]["heading"], "Answer required")
        self.assertEqual(report["asked"]["items"], 0)
        # A blocked run with no questions: neutral heading, no question list.
        self.assertEqual(report["blocked"]["heading"], "Response needed")
        self.assertEqual(report["blocked"]["hasOl"], 0)
        self.assertFalse(report["blocked"]["mentionsAnswerRequired"])
        self.assertTrue(report["blocked"]["hasTextarea"])
        self.assertEqual(report["blocked"]["summary"], "Vendor never replied.")
        # Stale questions from the earlier run never come back.
        self.assertEqual(report["later"]["heading"], "Response needed")
        self.assertEqual(report["later"]["hasOl"], 0)
        self.assertTrue(report["later"]["hasTextarea"])

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_question_headline_is_short_and_full_details_stay_collapsed(self):
        out = self._answer_js(
            'async function post() { throw new Error("unused"); }\n',
            '(async () => {\n'
            '  const longWhy = "I investigated the failing deploy twice and checked the\\n"\n'
            '    + "rollback history in detail before concluding the release is blocked.";\n'
            '  const q1 = "Context paragraph one. The release is blocked on the vendor. Which release should ship?";\n'
            '  const q2 = "Should the old tag stay live until Monday?";\n'
            '  const m = { id: "m1", state: "needs_input",\n'
            '    body: "Full message body with all the background and links." };\n'
            '  renderAnswerBox(m, { status: "blocked", summary: longWhy,\n'
            '    explanation: "Explanation text for the blocked run.",\n'
            '    questions: [q1, q2] });\n'
            '  const box = $("#d-answer");\n'
            '  const details = box.querySelector("details");\n'
            '  console.log(JSON.stringify({\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    ask: box.querySelector(".answer-ask").textContent,\n'
            '    more: box.querySelectorAll("ol").map((o) => o.children.map((li) => li.textContent)),\n'
            '    hasDetails: !!details, open: details ? !!details.open : null,\n'
            '    detailsText: details ? details.children.map((c) => c.textContent).join("|") : "",\n'
            '    detailsHasQuestions: details ? details.querySelectorAll("li").map((li) => li.textContent) : [],\n'
            '    hasTextarea: !!box.querySelector("textarea"),\n'
            '    rec: box.querySelector(".answer-rec"),\n'
            '  }));\n'
            '})();\n'
        )
        report = json.loads(out)
        self.assertEqual(report["heading"], "Answer required")
        # The lead-in context is held as detail: the ask line is the question
        # sentence itself, not the preamble.
        self.assertEqual(report["ask"],
                         "Which release should ship?")
        # Remaining questions are listed up front rather than hidden.
        self.assertTrue(any("Should the old tag stay live until Monday?" in
                            " ".join(items) for items in report["more"]))
        # Only the reasoning sits behind the details disclosure: the question's
        # lead-in context, result.explanation and summary; never the questions
        # list and never the original task prompt.
        self.assertTrue(report["hasDetails"])
        self.assertFalse(report["open"])
        self.assertIn("Context paragraph one. The release is blocked on the vendor.",
                      report["detailsText"])
        self.assertIn("Explanation text for the blocked run.", report["detailsText"])
        self.assertEqual(report["detailsHasQuestions"], [])
        self.assertNotIn("Full message body with all the background and links.",
                         report["detailsText"])
        self.assertNotIn("Which release should ship?", report["detailsText"])
        self.assertTrue(report["hasTextarea"])
        # No recommendation on this run: no Accept control and no empty block.
        self.assertIsNone(report["rec"])

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_recommendation_is_offered_with_accept_and_own_answer(self):
        out = self._answer_js(
            'async function post(path, body) { posted = { path, body };'
            ' return { id: "m1", state: "done" }; }\n',
            '(async () => {\n'
            '  const m = { id: "m1", state: "needs_input",\n'
            '    body: "Original task prompt paragraph that restates the proposal." };\n'
            '  renderAnswerBox(m, { status: "needs_input",\n'
            '    summary: "Same proposal again in the summary.",\n'
            '    recommendation: "Approve the Phase 5 amendment as proposed.",\n'
            '    explanation: "Reasoning: the plan keeps Phase 5 behind its gate.",\n'
            '    questions: ["Approve the Phase 5 amendment?"] });\n'
            '  const box = $("#d-answer");\n'
            '  const snap = {\n'
            '    ask: box.querySelector(".answer-ask").textContent,\n'
            '    recText: box.querySelectorAll(".answer-rec-text").map((el) => el.textContent),\n'
            '    accept: box.querySelector(".answer-accept") && box.querySelector(".answer-accept").textContent,\n'
            '    hasDetails: !!box.querySelector("details"),\n'
            '    details: box.querySelector("details") ? box.querySelector("details").children.map((c) => c.textContent).join("|") : "",\n'
            '  };\n'
            '  await box.querySelector(".answer-accept").onclick();\n'
            '  const first = { path: posted && posted.path, body: posted && posted.body.body,\n'
            '    sent: box.querySelector(".answer-sent") && box.querySelector(".answer-sent").textContent };\n'
            '  // Own answer path on a fresh message with a recommendation too.\n'
            '  const m2 = { id: "m2", state: "needs_input", body: "Which release?" };\n'
            '  renderAnswerBox(m2, { status: "needs_input",\n'
            '    recommendation: "Ship today.",\n'
            '    questions: ["Which release?"] });\n'
            '  const box2 = $("#d-answer");\n'
            '  const recAt = box2.querySelectorAll(".answer-rec-text").map((el) => el.textContent);\n'
            '  const placeholder = box2.querySelector("textarea").placeholder;\n'
            '  box2.querySelector("textarea").value = "Ship tomorrow instead";\n'
            '  const sendBtn = box2.querySelectorAll("button").filter((b) => b.textContent === "Send answer")[0];\n'
            '  await sendBtn.onclick();\n'
            '  console.log(JSON.stringify(Object.assign({ first, recAt, placeholder,\n'
            '    ownBody: posted && posted.body.body }, snap)));\n'
            '})();\n'
        )
        report = json.loads(out)
        self.assertEqual(report["ask"], "Approve the Phase 5 amendment?")
        self.assertEqual(report["recText"], ["Approve the Phase 5 amendment as proposed."])
        self.assertEqual(report["accept"], "Accept recommendation")
        # The Accept control sends the recommendation text as the answer.
        self.assertEqual(report["first"]["path"], "/api/messages/m1/answer")
        self.assertEqual(report["first"]["body"],
                         "Approve the Phase 5 amendment as proposed.")
        self.assertEqual(report["first"]["sent"],
                         "Approve the Phase 5 amendment as proposed.")
        # Details hold only the reasoning, never the ask/recommendation again.
        self.assertTrue(report["hasDetails"])
        self.assertIn("Reasoning: the plan keeps Phase 5 behind its gate.",
                      report["details"])
        self.assertNotIn("Approve the Phase 5 amendment?", report["details"])
        self.assertNotIn("Approve the Phase 5 amendment as proposed.",
                         report["details"])
        # The textarea stays for the human's own answer, even beside a
        # recommendation, and the fallback placeholder says so.
        self.assertEqual(report["recAt"], ["Ship today."])
        self.assertEqual(report["ownBody"], "Ship tomorrow instead")
        self.assertIn("your own answer", report["placeholder"])

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_old_run_without_recommendation_field_falls_back_to_question_advice(self):
        out = self._answer_js(
            'async function post() { throw new Error("unused"); }\n',
            '(async () => {\n'
            '  const m = { id: "m1", state: "needs_input", body: "Which release?" };\n'
            '  renderAnswerBox(m, { status: "needs_input",\n'
            '    questions: ["Ship release 1.3? (recommended: yes)"] });\n'
            '  const box = $("#d-answer");\n'
            '  console.log(JSON.stringify({\n'
            '    ask: box.querySelector(".answer-ask").textContent,\n'
            '    rec: box.querySelectorAll(".answer-rec-text").map((el) => el.textContent),\n'
            '    accept: !!box.querySelector(".answer-accept"),\n'
            '  }));\n'
            '  renderAnswerBox(m, { status: "needs_input",\n'
            '    questions: ["Approve the Phase 5 amendment and dispatch the core chain? Starting point: the proposal at agents/pm/artifacts/x.md."] });\n'
            '  const box2 = $("#d-answer");\n'
            '  console.log(JSON.stringify({\n'
            '    ask: box2.querySelector(".answer-ask").textContent,\n'
            '    rec: box2.querySelectorAll(".answer-rec-text").map((el) => el.textContent),\n'
            '    details: box2.querySelector("details") ? box2.querySelector("details").children.map((c) => c.textContent).join("|") : "",\n'
            '  }));\n'
            '})();\n'
        )
        lines = [line for line in out.strip().splitlines() if line.startswith("{")]
        first = json.loads(lines[0])
        # Old runs without result.recommendation still surface bracketed advice.
        self.assertEqual(first["ask"], "Ship release 1.3?")
        self.assertEqual(first["rec"], ["yes"])
        self.assertTrue(first["accept"])
        second = json.loads(lines[1])
        # A plain single sentence is the full ask, never cut to a teaser, and a
        # long question is not duplicated into the details.
        self.assertEqual(second["ask"], "Approve the Phase 5 amendment and dispatch the core chain?")
        self.assertIn("Starting point: the proposal at agents/pm/artifacts/x.md.", second["details"])
        self.assertEqual(second["rec"], [])
        self.assertNotIn("Approve the Phase 5 amendment", second["details"])

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_numbered_decision_question_becomes_clear_rows_with_advice(self):
        out = self._answer_js(
            'async function post() { throw new Error("unused"); }\n',
            '(async () => {\n'
            '  const q = "delve Phase 5 (Campaigns and Living State) needs a human decision. "\n'
            '    + "Proposal: agents/pm/artifacts/x.md. "\n'
            '    + "(1) Approve the Phase 5 amendment and dispatch the core chain \u2014 recommended: approve as proposed; alternatives: amend scope first / hold. "\n'
            '    + "(2) Postgres gate: authorize provisioning a dedicated database and run the rehearsal after core (recommended; SQLite stays production), OR defer the gate to Phase 6. "\n'
            '    + "(3) Optional maps/tokens: hold as separately gated not dispatched now (recommended), OR approve now.";\n'
            '  const m = { id: "m1", state: "needs_input", body: "Original task prompt." };\n'
            '  renderAnswerBox(m, { status: "needs_input", summary: "Proposal summary.", questions: [q] });\n'
            '  const box = $("#d-answer");\n'
            '  console.log(JSON.stringify({\n'
            '    ask: box.querySelector(".answer-ask").textContent,\n'
            '    rows: box.querySelectorAll(".answer-decision").map((row) => ({\n'
            '      q: row.querySelector(".answer-decision-q").textContent,\n'
            '      rec: row.querySelector(".answer-decision-rec") && row.querySelector(".answer-decision-rec").textContent,\n'
            '      alt: row.querySelector(".answer-decision-alt") && row.querySelector(".answer-decision-alt").textContent,\n'
            '    })),\n'
            '    details: !!box.querySelector("details"),\n'
            '  }));\n'
            '})();\n'
        )
        report = json.loads(out)
        self.assertEqual(report["ask"],
                         "delve Phase 5 (Campaigns and Living State) needs a human decision. Proposal: agents/pm/artifacts/x.md.")
        self.assertEqual(len(report["rows"]), 3)
        self.assertEqual(report["rows"][0]["q"],
                         "1. Approve the Phase 5 amendment and dispatch the core chain?")
        self.assertEqual(report["rows"][0]["rec"],
                         "Recommended: approve as proposed")
        self.assertEqual(report["rows"][0]["alt"],
                         "Alternatives: amend scope first / hold")
        self.assertIn("2. Postgres gate", report["rows"][1]["q"])
        self.assertEqual(report["rows"][1]["rec"], "Recommended: SQLite stays production")
        self.assertIsNone(report["rows"][1]["alt"])
        self.assertIn("3. Optional maps/tokens", report["rows"][2]["q"])
        self.assertEqual(report["rows"][2]["rec"], "Recommended: this option")
        # The long question was rendered in full as rows: no duplicate details.
        self.assertFalse(report["details"])

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_answer_sent_entry_is_scoped_to_its_message(self):
        out = self._answer_js(
            'async function post(path, body) { posted = { path, body };'
            ' return { id: "m1", state: "done" }; }\n',
            '(async () => {\n'
            '  const m1 = { id: "m1", state: "needs_input", body: "Which release?" };\n'
            '  renderAnswerBox(m1, { questions: ["Which release?"] });\n'
            '  box.querySelector("textarea").value = "ship it";\n'
            '  await box.querySelector("button").onclick();\n'
            '  const m2 = { id: "m2", state: "needs_input", body: "Other task?" };\n'
            '  renderAnswerBox(m2, { questions: ["Other task?"] });\n'
            '  const other = {\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    entry: box.querySelector(".answer-sent"),\n'
            '    hasTextarea: !!box.querySelector("textarea"),\n'
            '    owner: box.dataset.messageId,\n'
            '  };\n'
            '  renderAnswerBox(m1, { questions: ["Which release?"] });\n'
            '  const back = {\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    sent: box.querySelectorAll(".answer-sent").length,\n'
            '    text: box.querySelector(".answer-sent").textContent,\n'
            '    owner: box.dataset.messageId,\n'
            '  };\n'
            '  console.log(JSON.stringify({ other, back }));\n'
            '})();\n'
        )
        report = json.loads(out)
        # (a) A different selected task never shows the previous sent entry.
        self.assertEqual(report["other"]["heading"], "Answer required")
        self.assertIsNone(report["other"]["entry"])
        self.assertTrue(report["other"]["hasTextarea"])
        self.assertEqual(report["other"]["owner"], "m2")
        # Returning to the answered message shows one sent entry, not a ghost.
        self.assertEqual(report["back"]["heading"], "Answer sent")
        self.assertEqual(report["back"]["sent"], 1)
        self.assertEqual(report["back"]["text"], "ship it")
        self.assertEqual(report["back"]["owner"], "m1")

    @unittest.skipUnless(NODE, "node is required to exercise the answer submit")
    def test_task_view_keeps_rendering_after_the_answer_post(self):
        out = self._answer_js(
            'async function post(path, body) { posted = { path, body };'
            ' return { id: "m1", state: "done" }; }\n',
            '(async () => {\n'
            '  const m = { id: "m1", state: "needs_input", attempts: 3, body: "Which release?" };\n'
            '  renderAnswerBox(m, { questions: ["Which release?"] });\n'
            '  box.querySelector("textarea").value = "ship it";\n'
            '  await box.querySelector("button").onclick();\n'
            '  const reopenedAfterPost = reopened;\n'
            '  // A newer server attempt asks again: the following render must apply\n'
            '  // the server state instead of staying frozen on the sent entry.\n'
            '  renderAnswerBox({ id: "m1", state: "needs_input", attempts: 4 });\n'
            '  const next = {\n'
            '    heading: box.querySelector("h3").textContent,\n'
            '    hasTextarea: !!box.querySelector("textarea"),\n'
            '    entry: box.querySelector(".answer-sent"),\n'
            '    answered: answeredMessages.has("m1"),\n'
            '    owner: box.dataset.messageId,\n'
            '  };\n'
            '  console.log(JSON.stringify({ reopenedAfterPost, next }));\n'
            '})();\n'
        )
        report = json.loads(out)
        # The answer POST refreshes the task view instead of blocking it.
        self.assertEqual(report["reopenedAfterPost"], 1)
        # Poll/render still swaps: a bumped attempt shows the new form.
        self.assertEqual(report["next"]["heading"], "Answer required")
        self.assertTrue(report["next"]["hasTextarea"])
        self.assertIsNone(report["next"]["entry"])
        self.assertFalse(report["next"]["answered"])
        self.assertEqual(report["next"]["owner"], "m1")

    # ---- side-by-side sections can be hidden and brought back -----------
    def test_panels_have_desktop_drag_and_close_chrome(self):
        # Human 2026-11-27: the grab handle and the X close control are desktop
        # chrome (#424/#825). Restoring them must not touch the mobile shell:
        # the only rule that hides them lives inside the mobile gate.
        for marker in ("ph-grip", "ph-hide", "ph-box-remove",
                       'grip.addEventListener("dragstart"',
                       "hidePanel(id);"):
            self.assertIn(marker, self.html)
        init = self._block("function initDock", "initDock();")
        self.assertIn("h2.tabIndex = 0;", init)
        self.assertIn('movePanelToWorkspace(id, "w" + e.key);', init)
        self.assertIn("movePanel(id, dir);", init)
        gate_at = self.html.index(
            "@media (max-width: 900px), (pointer: coarse) and (max-width: 1024px)")
        depth, end = 0, None
        for i in range(self.html.index("{", gate_at), len(self.html)):
            if self.html[i] == "{":
                depth += 1
            elif self.html[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        gate = self.html[gate_at:end]
        hide_rules = [m.start() for m in re.finditer(
            r"\.ph-grip, \.ph-hide, \.panel\.box \.ph-box-remove, \.dock-gap \{"
            r" display: none; \}", self.html)]
        self.assertEqual(len(hide_rules), 1, "exactly one chrome hide rule")
        self.assertGreater(hide_rules[0], gate_at)
        self.assertLess(hide_rules[0], end)
        self.assertIn(".ph-hide { display: inline-block; }", self.html)

    def test_panel_drag_paints_no_duplicate_ghost(self):
        # Human 2026-11-27: dragging a panel must not paint a copy of it — the
        # ghost reads as a second panel and can duplicate it near a drop slot.
        # The browser drag image is replaced by a 1px in-DOM proxy instead.
        start = self._block("function startSectionDrag", "function endSectionDrag")
        self.assertIn("setDragImage(dragGhostProxy(), 0, 0)", start)
        self.assertNotIn("setDragImage(el", self.html)
        self.assertNotIn("dragAnchor", self.html)
        proxy = self._block("function dragGhostProxy", "// Which coordinate")
        self.assertIn("width:1px;height:1px", proxy)
        self.assertIn("pointer-events:none", proxy)
        self.assertIn('node.setAttribute("aria-hidden", "true")', proxy)
        self.assertIn("document.body.appendChild(node)", proxy)

    def test_every_panel_participates_in_visibility_not_only_stored_order(self):
        # A payload whose order dropped an id used to leave that panel painted
        # on every workspace, narrowing the selected one.
        apply_dock = self._block("function applyDock", "function initDock")
        self.assertIn("WORKSPACE_PANELS.forEach((id) => {", apply_dock)
        # The paint condition lives in one helper (workspace + hide + box
        # membership) that the Add Panel menu reads too, so "painted" and
        # "offered as addable" cannot drift apart.
        self.assertIn("el.classList.toggle(\"hidden-panel\", !panelPaintsHere(id))",
                      apply_dock)
        paint = self._block("function panelPaintsHere", "// ---- Layout containers")
        self.assertIn("panelVisible(dock.hidden, id)", paint)
        self.assertIn("id === COMPOSE || !!boxForPanel(id)", paint)
        self.assertNotIn("dock.order.forEach((id) => {", apply_dock)

    def test_stored_hides_survive_a_reload(self):
        # The X close control is back on desktop, so a stored hide must not be
        # wiped on load: the Add Panel menu chip is the way back.
        load = self._block("function loadDock", "function saveDock")
        self.assertNotIn("dock.hiddenWs[ws] = {};", load)
        self.assertIn("dock.hidden = dock.hiddenWs[dock.workspace] || {};", load)
        # Every workspace section (Send work included) is a panel badge, so a
        # hidden or unboxed panel is listed in the Add Panel menu instead of
        # standing beside it (2026-11-29 and 2026-12-03 human reports: '+ Box'
        # is the only control outside it). No standalone restore strip remains.
        self.assertNotIn("dock-hidden", self.html)
        menu = self._block("function renderPullTabs", "function renderDock")
        self.assertIn("WORKSPACE_PANELS.indexOf(id) >= 0", menu)
        self.assertNotIn("!isHidden(id)", menu)
        self.assertNotIn("isHidden(id)", menu)
        self.assertIn("const tabs = panels.filter((id) => !paints(id));", menu)

    @unittest.skipUnless(NODE, "node is required to exercise the dock load")
    def test_box_only_layout_seeds_and_normalises_once(self):
        # Rev 6 (the box-only layout, drag-to-insert with a live end-state reflow
        # and the header strips as selectors):
        # a panel paints only as a box member. A fresh browser and a
        # pre-container payload are boxed once (one container per workspace
        # holding its sections), a second load writes nothing new, and a
        # payload that already has containers keeps its unboxed ids stored but
        # out of the paint. Logs is the one section the seed leaves unboxed:
        # it starts hidden and only a human action (or a stored membership)
        # paints it, so a box never holds a member nobody asked for.
        binder = (
            "const __store = {};\n"
            "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
            " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
        )
        body = (
            'const KEY = "agents.dock.v1";\n'
            'loadDock();\n'
            'const fresh = { rev: dock.rev, boxes: dock.boxes.slice(),\n'
            '  boxed: PANELS.filter((id) => id !== "logs" && id !== "project-services"'
            ' && id !== "tools").every((id) => !!boxForPanel(id)),\n'
            '  logsUnboxed: !boxForPanel("logs"),\n'
            '  homes: PANELS.filter((id) => id !== "logs" && id !== "tools").every((id) =>\n'
            '    boxWorkspace(boxForPanel(id)) === panelWorkspace(id)),\n'
            '  composeFree: !boxForPanel(COMPOSE),\n'
            '  projectServicesUnboxed: !boxForPanel("project-services"),\n'
            '  toolsUnboxed: !boxForPanel("tools"),\n'
            '  stored: localStorage.getItem(KEY) };\n'
            'loadDock();\n'
            'const again = localStorage.getItem(KEY);\n'
            'localStorage.setItem(KEY, JSON.stringify({ rev: 2, workspace: "w1",\n'
            '  order: ["inbox", "agents", "queue"], placement: {},\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} } }));\n'
            'loadDock();\n'
            'const legacy = { rev: dock.rev, boxes: dock.boxes.length,\n'
            '  boxed: PANELS.filter((id) => id !== "logs" && id !== "notes" &&'
            ' id !== "project-services" && id !== "tools").every((id) => !!boxForPanel(id)),\n'
            '  logsUnboxed: !boxForPanel("logs"),\n'
            '  notesUnboxed: !boxForPanel("notes"),\n'
            '  projectServicesUnboxed: !boxForPanel("project-services"),\n'
            '  toolsUnboxed: !boxForPanel("tools") };\n'
            'const legacyStored = JSON.parse(localStorage.getItem(KEY));\n'
            'localStorage.setItem(KEY, JSON.stringify({ rev: 3, workspace: "w1",\n'
            '  order: ["inbox", "agents", "queue"],\n'
            '  boxes: ["box1"], boxPlacement: { box1: "w1" },\n'
            '  boxParent: { inbox: "box1" } }));\n'
            'loadDock();\n'
            'const mixed = { boxes: dock.boxes.slice(), inbox: boxForPanel("inbox"),\n'
            '  agents: boxForPanel("agents"), order: dock.order.slice(),\n'
            '  rev: dock.rev };\n'
            'localStorage.setItem(KEY, JSON.stringify({ rev: 4, workspace: "w1",\n'
            '  order: ["inbox", "agents"], placement: {}, boxes: [],\n'
            '  boxParent: {},\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} } }));\n'
            'loadDock();\n'
            'const noBoxes = { rev: dock.rev, boxes: dock.boxes.slice(),\n'
            '  inbox: boxForPanel("inbox"),\n'
            '  storedBoxes: JSON.parse(localStorage.getItem(KEY)).boxes };\n'
            'console.log(JSON.stringify({ fresh: { rev: fresh.rev, boxes: fresh.boxes,\n'
            '  boxed: fresh.boxed, logsUnboxed: fresh.logsUnboxed,\n'
            '  projectServicesUnboxed: fresh.projectServicesUnboxed,\n'
            '  toolsUnboxed: fresh.toolsUnboxed,\n'
            '  homes: fresh.homes,\n'
            '  composeFree: fresh.composeFree }, same: again === fresh.stored,\n'
            '  legacy, legacyStoredRev: legacyStored.rev, mixed, noBoxes }));\n'
        )
        report = json.loads(self._dock_js(
            "const PANELS =", "// --8<-- end dock-state", binder, body))
        self.assertEqual(report["fresh"]["rev"], 8)
        self.assertEqual(report["fresh"]["boxes"], ["box1", "box2", "box3", "box4"])
        self.assertTrue(report["fresh"]["boxed"])
        self.assertTrue(report["fresh"]["logsUnboxed"])
        self.assertFalse(report["fresh"]["projectServicesUnboxed"])
        self.assertTrue(report["fresh"]["toolsUnboxed"])
        self.assertTrue(report["fresh"]["homes"])
        # Send work keeps its own dock slot; it is the one non-panel section.
        self.assertTrue(report["fresh"]["composeFree"])
        # Idempotent: the second load of the same payload writes no new bytes.
        self.assertTrue(report["same"])
        self.assertEqual(report["legacy"], {"rev": 8, "boxes": 4, "boxed": True,
                                           "logsUnboxed": True,
                                           "notesUnboxed": True,
                                           "projectServicesUnboxed": True,
                                           "toolsUnboxed": True})
        self.assertEqual(report["legacyStoredRev"], 8)
        # A payload that already has a container is not re-seeded: the unboxed
        # ids keep their order slot and placement, they are just not painted.
        self.assertEqual(report["mixed"]["boxes"], ["box1"])
        self.assertEqual(report["mixed"]["inbox"], "box1")
        self.assertIsNone(report["mixed"]["agents"])
        # The unboxed id keeps its stored slot instead of being spliced out.
        self.assertEqual(report["mixed"]["order"][:3],
                         ["inbox", "agents", "queue"])
        self.assertEqual(report["mixed"]["rev"], 8)
        # A rev bump never re-seeds a layout: a payload that already carries
        # the container model with zero containers (every box was removed) is
        # only stamped, so the human's empty layout survives the upgrade.
        self.assertEqual(report["noBoxes"], {"rev": 8, "boxes": [],
                                             "inbox": None,
                                             "storedBoxes": []})

    def test_a_panel_paints_only_as_a_box_member(self):
        # The invariant, in one place: paint is gated on box membership, the
        # painted sequence drops unboxed ids, and a drop target only exists
        # inside a box (or, for a box, on another box), so a panel or header
        # chip released outside a box changes nothing.
        self.assertIn("const DOCK_REV = 8;", self.html)
        apply_dock = self._block("function applyDock", "function initDock")
        self.assertIn("el.classList.toggle(\"hidden-panel\", !panelPaintsHere(id))",
                      apply_dock)
        # Send work is the one non-panel section: no box requirement.
        self.assertIn("compose.classList.toggle(\"hidden-panel\",\n      !panelVisible(dock.hidden, COMPOSE));",
                      apply_dock)
        self.assertIn("const sections = dockRenderSections();", apply_dock)
        seq = self._block("function dockRenderSections", "function movePanelInBox")
        self.assertIn("boxIsContainer(id)", seq)
        self.assertIn("boxForPanel(id)", seq)
        gaps = self._block("function renderDockGaps", "// Shared drag source")
        # Insertion slots are painted inside box bodies only; a container drag
        # paints none at all, so no bar can appear between boxes.
        self.assertIn('"i:" + boxId', gaps)
        self.assertIn("if (!dockDragId || boxIsContainer(dockDragId)) { clearDockGaps(); return; }",
                      gaps)
        self.assertNotIn('slot("b:"', gaps)
        self.assertNotIn("dockRenderSections()", gaps)
        gap = self._block("function dockGapEl", "// A gap is identified")
        # The only slot a panel can target is inside its box; the global
        # boundary is gone, so a between-boxes drop cannot be advertised.
        self.assertIn("if (!dockDragId || boxIsContainer(dockDragId)) return;", gap)
        self.assertIn("reorderInBox(dragged, boxId, target, !before);", gap)
        self.assertNotIn("!inBox", gap)
        # No drag handler on a member panel: its targets are the containing
        # box body and the slots inside it.
        init = self._block("function initDock", "// ---- answer a needs_input")
        self.assertNotIn('el.addEventListener("dragover"', init)
        self.assertNotIn("dockRoot.addEventListener", init)
        self.assertNotIn("commitDockDropAt(", init)
        self.assertNotIn("clearPanelBox(", init)
        # The box body still accepts a panel or a chip and sets its membership.
        drop = self._block("function wireBoxDrop", "function movePanel(")
        self.assertIn("movePanelIntoBox(dragged, id);", drop)
        # Closing a populated container unboxes its members instead of
        # refusing, so no box can be stuck behind a dead ×.
        box = self._block("// Closing a container unboxes its members",
                          "function setBoxWidth")
        self.assertIn("delete dock.boxParent[pid];", box)
        self.assertNotIn("if (members.length) return false;", box)

    def test_send_work_is_a_tabbed_panel(self):
        compose = self._block('id="compose-panel"', "</section>")
        self.assertIn('id="compose-tabs"', compose)
        self.assertIn('role="tablist"', compose)
        self.assertIn('id="compose-tab-send"', compose)
        self.assertIn('id="compose-tab-respond"', compose)
        self.assertIn('aria-controls="compose-pane-send"', compose)
        self.assertIn('aria-controls="compose-pane-respond"', compose)
        self.assertIn('id="compose-pane-send"', compose)
        self.assertIn('id="compose-pane-respond"', compose)
        self.assertIn('aria-labelledby="compose-tab-send"', compose)
        self.assertIn('aria-labelledby="compose-tab-respond"', compose)
        # The Respond tab exists even when nothing is waiting: its empty state
        # is part of the served markup, not a JS-only branch.
        self.assertIn('id="respond-empty"', compose)
        self.assertIn("Nothing waiting on you.", compose)
        self.assertIn('id="respond-badge"', compose)
        self.assertIn('id="respond-cue"', compose)
        self.assertIn('role="status"', compose)
        self.assertIn('aria-live="polite"', compose)
        # The composer markup stays intact inside its own pane.
        self.assertIn('id="send"', compose)
        self.assertNotIn('id="compose-width"', compose)
        # The attention cue paints while Send work is the active tab too: the
        # cue lives in the compose head, outside both panes.
        self.assertLess(compose.index('id="respond-cue"'),
                        compose.index('id="compose-pane-send"'))
        self.assertLess(compose.index('id="respond-cue"'),
                        compose.index('id="compose-pane-respond"'))

    def test_mobile_pinned_width_fills_the_swipe_page(self):
        self.assertIn("flex: 0 0 100%; width: 100%; max-width: 100%;", self.html)
        # The pin must not carry the desktop band height onto the slide: the
        # shared .ws-fixed rule (0,3,0) outranks the stacked-page height:auto
        # (0,2,2), so a stored width used to repaint every page at the dock
        # band (600x900: 734px -> 702px). The mobile restatement releases it.
        self.assertIn("height: auto; max-height: 100%; min-height: 0; "
                      "align-self: auto; }", self.html)



    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_workspace_gating_covers_compose_like_every_panel(self):
        out = self._dock_js(
            "const PANELS =", "// --8<-- end dock-state", "",
            'console.log(JSON.stringify({'
            ' hidden: panelVisible({ inbox: true }, "inbox"),'
            ' shown: panelVisible({ inbox: true }, "active"),'
            ' foreign: panelVisible({}, "queue", "w1"),'
            ' composeShown: panelVisible({}, "compose", "w1"),'
            ' composeHidden: panelVisible({ compose: true }, "compose", "w1"),'
            ' composeForeign: panelVisible({}, "compose", "w2"),'
            ' w2: panelVisible({}, "projects", "w2") }));',
        )
        self.assertEqual(json.loads(out), {
            "hidden": False, "shown": True, "foreign": False,
            "composeShown": True, "composeHidden": False,
            "composeForeign": False, "w2": True,
        })

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_send_work_drag_offers_a_box_and_the_drop_moves_it(self):
        """A Box is a valid home for Send work, not only for dock panels.

        The dragover predicate excluded COMPOSE, so hovering a Box during a
        Send work drag never called preventDefault and the drop was
        discarded. The box still accepts the drag, but paints no target-box
        highlight: the in-box .dock-gap caret is the only drop cue. This
        drives the real wireBoxDrop over the pure dock-boxes block.
        """
        prelude = (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["agents", "queue"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2", "w3", "w4"];\n'
            'const dock = { boxes: ["box1", "box2"],\n'
            '  boxPlacement: { box1: "w1", box2: "w1" },\n'
            '  boxWidth: { box1: "flex", box2: "flex" }, boxParent: {},\n'
            '  order: ["agents", "queue", "compose"],\n'
            '  placement: { compose: "w1", agents: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const composeWidthValue = (v) => v || "flex";\n'
            'const saveDock = () => {};\n'
            'const applyDock = () => {};\n'
            'let dockDragId = "compose";\n'
            'const clearDropMarks = () => {};\n'
            'const revertDockPreview = () => {};\n'
            'const host = () => ({ _l: {},\n'
            '  addEventListener(t, fn) { this._l[t] = fn; } });\n'
            'const boxEl = host();\n'
            'boxEl.classList = { on: new Set(),\n'
            '  toggle(c, v) { if (v) this.on.add(c); else this.on.delete(c); } };\n'
            'boxEl.contains = () => false;\n'
            'const bodyEl = host();\n'
        )
        body = (
            self._block("function wireBoxDrop", "function movePanel(") + "\n"
            "wireBoxDrop(boxEl, bodyEl, 'box1');\n"
            "let prevented = 0;\n"
            "const ev = (dataTransfer) => ({ dataTransfer, relatedTarget: null,\n"
            "  preventDefault() { prevented += 1; }, stopPropagation() {} });\n"
            "boxEl._l.dragover(ev({}));\n"
            "const hover = { prevented,\n"
            "  painted: boxEl.classList.on.has('drop-into') };\n"
            "boxEl._l.drop(ev({ getData: () => 'compose' }));\n"
            "const afterBox1 = { parent: dock.boxParent.compose,\n"
            "  workspace: dock.placement.compose,\n"
            "  inBox1: panelsInBox('box1').indexOf('compose') >= 0 };\n"
            "movePanelIntoBox('compose', 'box2');\n"
            "const afterBox2 = { parent: dock.boxParent.compose,\n"
            "  inBox1: panelsInBox('box1').indexOf('compose') >= 0,\n"
            "  inBox2: panelsInBox('box2').indexOf('compose') >= 0,\n"
            "  homes: [dock.placement.compose] };\n"
            "const reloaded = normaliseBoxParents({ compose: 'box1' }, ['box1']);\n"
            "console.log(JSON.stringify({ hover, afterBox1, afterBox2, reloaded }));\n"
        )
        report = json.loads(self._dock_js(
            "// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes", prelude, body))
        # Accepted, but no .drop-into outline: the box must not paint a
        # target-box highlight over the caret.
        self.assertEqual(report["hover"], {"prevented": 1, "painted": False})
        self.assertEqual(report["afterBox1"], {"parent": "box1",
                                               "workspace": "w1",
                                               "inBox1": True})
        # One home: the second box takes the membership over, never both.
        self.assertEqual(report["afterBox2"], {"parent": "box2", "inBox1": False,
                                               "inBox2": True, "homes": ["w1"]})
        # A stored membership survives a reload instead of being dropped.
        self.assertEqual(report["reloaded"], {"compose": "box1"})

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_box_child_move_permutes_only_that_boxs_slots(self):
        # A child move must not depend on the box member being adjacent to a
        # member in the global sequence: it permutes the slots that box's
        # members already own, so outside panels and the container slot stay.
        prelude = (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["agents", "queue", "history", "inbox"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2", "w3", "w4"];\n'
            'const dock = { boxes: ["box1"], boxPlacement: { box1: "w1" },\n'
            '  boxWidth: { box1: "flex" },\n'
            '  boxParent: { agents: "box1", history: "box1" },\n'
            '  order: ["agents", "queue", "history", "inbox"], composeAt: 4,\n'
            '  boxAt: { box1: 0 }, placement: { compose: "w1", agents: "w1",\n'
            '    queue: "w1", history: "w1", inbox: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const saveDock = () => {};\n'
            'const applyDock = () => {};\n'
        )
        body = (
            'const start = { members: panelsInBox("box1"),\n'
            '  order: dock.order.slice(), boxAt: dock.boxAt.box1 };\n'
            'movePanelInBox("agents", 1);\n'
            'const one = { members: panelsInBox("box1"),\n'
            '  order: dock.order.slice(), boxAt: dock.boxAt.box1,\n'
            '  outside: dock.order.indexOf("queue"), composeAt: dock.composeAt };\n'
            'const again = movePanelInBox("agents", 1);\n'
            'const bottom = { moved: again, members: panelsInBox("box1") };\n'
            'movePanelInBox("agents", -1);\n'
            'const top = { members: panelsInBox("box1"),\n'
            '  topBlocked: movePanelInBox("agents", -1) };\n'
            'console.log(JSON.stringify({ start, one, bottom, top }));\n'
        )
        js = (prelude
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
              + "\n" + self._block("function setDockSequence",
                                   "// Insert id before/after")
              + "\n" + self._block("function applyBoxMembership",
                                   "// Box-child arrows sit") + "\n" + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["start"]["members"], ["agents", "history"])
        # One step inside the box; the non-member between the two members and
        # Send work's slot are untouched.
        self.assertEqual(report["one"]["members"], ["history", "agents"])
        self.assertEqual(report["one"]["order"], ["history", "queue", "agents", "inbox"])
        self.assertEqual(report["one"]["outside"], 1)
        self.assertEqual(report["one"]["boxAt"], 0)
        self.assertEqual(report["one"]["composeAt"], 4)
        # The bottom of the stack is a no-op, never a jump out of the box.
        self.assertFalse(report["bottom"]["moved"])
        self.assertEqual(report["bottom"]["members"], ["history", "agents"])
        self.assertEqual(report["top"]["members"], ["agents", "history"])
        self.assertFalse(report["top"]["topBlocked"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_box_child_move_survives_a_global_non_member_neighbour(self):
        # Reproduces the report: the boxed panel's global neighbour is a panel
        # that is not in the box, so the one-slot global swap changes nothing
        # inside .box-body and the arrow looked dead.
        prelude = (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["agents", "queue", "history", "inbox"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2", "w3", "w4"];\n'
            'const dock = { boxes: ["box1"], boxPlacement: { box1: "w1" },\n'
            '  boxWidth: { box1: "flex" },\n'
            '  boxParent: { agents: "box1", history: "box1" },\n'
            '  order: ["agents", "queue", "history", "inbox"], composeAt: 4,\n'
            '  boxAt: { box1: 0 }, placement: { compose: "w1", agents: "w1",\n'
            '    queue: "w1", history: "w1", inbox: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const saveDock = () => {};\n'
            'const applyDock = () => {};\n'
        )
        js = (prelude
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
              + "\n" + self._block("function movePanel", "function setDockSequence")
              + "\n" + self._block("function setDockSequence",
                                   "// Insert id before/after")
              + "\nmovePanel(\"agents\", 1);\n"
              'const globalMove = panelsInBox("box1");\n'
              'movePanelInBox("agents", 1);\n'
              'const childMove = panelsInBox("box1");\n'
              'console.log(JSON.stringify({ globalMove, childMove }));\n')
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        # The old global path swaps the member with the non-member and leaves
        # the box order as it was: that is the defect the child path fixes.
        self.assertEqual(report["globalMove"], ["agents", "history"])
        self.assertEqual(report["childMove"], ["history", "agents"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_box_gap_drop_writes_child_order(self):
        # A gap inside .box-body targets a member id, so the drop lands at the
        # painted boundary: before the first child, after the last one, and a
        # panel dragged in from outside joins in the same write.
        prelude = (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["agents", "queue", "history", "inbox"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2", "w3", "w4"];\n'
            'const dock = { boxes: ["box1"], boxPlacement: { box1: "w1" },\n'
            '  boxWidth: { box1: "flex" },\n'
            '  boxParent: { agents: "box1", history: "box1" },\n'
            '  order: ["agents", "queue", "history", "inbox"], composeAt: 4,\n'
            '  boxAt: { box1: 0 }, placement: { compose: "w1", agents: "w1",\n'
            '    queue: "w1", history: "w1", inbox: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const saveDock = () => {};\n'
            'const applyDock = () => {};\n'
        )
        js = (prelude
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
              + "\n" + self._block("function insertInOrder",
                                   "// Drop a dragged section")
              + "\n" + self._block("function setDockSections",
                                   "// Insert id before/after")
              + "\n" + self._block("function insertInOrder",
                                   "// A gap on the dragged section\'s own boundary")
              + '\nreorderInBox("inbox", "box1", "agents", false);\n'
              'const head = { members: panelsInBox("box1"),\n'
              '  parent: boxForPanel("inbox"), order: dock.order.slice() };\n'
              'reorderInBox("agents", "box1", "history", true);\n'
              'const tail = { members: panelsInBox("box1"),\n'
              '  order: dock.order.slice() };\n'
              'const rejected = reorderInBox("box1", "box1", "agents", false);\n'
              'console.log(JSON.stringify({ head, tail, rejected }));\n')
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        # Before the first child: the outsider becomes the head of the stack.
        self.assertEqual(report["head"]["members"], ["inbox", "agents", "history"])
        self.assertEqual(report["head"]["parent"], "box1")
        self.assertEqual(report["head"]["order"],
                         ["inbox", "agents", "queue", "history"])
        # After the last child: the dragged member lands at the bottom.
        self.assertEqual(report["tail"]["members"], ["inbox", "history", "agents"])
        self.assertEqual(report["tail"]["order"],
                         ["inbox", "queue", "history", "agents"])
        # A container is never a stack member.
        self.assertFalse(report["rejected"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_box_child_move_repaints_the_body_in_the_new_order(self):
        # The acceptance check reads the painted stack, not only dock.order:
        # movePanelInBox() followed by applyBoxMembership() must leave the
        # .box-body children in the moved order.
        prelude = (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["agents", "queue", "history"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2", "w3", "w4"];\n'
            'const dock = { boxes: ["box1"], boxPlacement: { box1: "w1" },\n'
            '  boxWidth: { box1: "flex" },\n'
            '  boxParent: { agents: "box1", history: "box1" },\n'
            '  order: ["agents", "history", "queue"], composeAt: 3,\n'
            '  boxAt: { box1: 0 }, placement: { compose: "w1", agents: "w1",\n'
            '    queue: "w1", history: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const saveDock = () => {};\n'
            'const applyDock = () => {};\n'
            'const mk = (classes, panel) => ({ classList: {\n'
            '  set: new Set(classes.split(" ")),\n'
            '  contains(c) { return this.set.has(c); },\n'
            '  toggle(c, on) { if (on) this.set.add(c); else this.set.delete(c); } },\n'
            '  dataset: { panel }, children: [],\n'
            '  appendChild(el) { const i = this.children.indexOf(el);\n'
            '    if (i >= 0) this.children.splice(i, 1);\n'
            '    this.children.push(el); return el; } });\n'
            'const body = mk("box-body", "");\n'
            'body.dataset.boxBody = "box1";\n'
            'const els = { box1: { classList: { set: new Set(["panel", "box"]),\n'
            '  contains(c) { return this.set.has(c); },\n'
            '  toggle(c, on) { if (on) this.set.add(c); else this.set.delete(c); } },\n'
            '  querySelector: () => body } };\n'
            '["agents", "history", "compose", "queue"].forEach((id) => {\n'
            '  els[id] = mk("panel", id);\n'
            '});\n'
            'body.children.push(els.agents, els.history);\n'
            'const document = { querySelector: (sel) => {\n'
            '  const m = /data-panel="([^"]+)"/.exec(sel) ||\n'
            '    /data-dock="([^"]+)"/.exec(sel);\n'
            '  return m ? (els[m[1]] || null) : null; } };\n'
        )
        body = (
            'applyBoxMembership();\n'
            'const before = body.children.map((el) => el.dataset.panel);\n'
            'const moved = movePanelInBox("agents", 1);\n'
            'const changed = applyBoxMembership();\n'
            'const after = body.children.map((el) => el.dataset.panel);\n'
            'const settled = applyBoxMembership();\n'
            'console.log(JSON.stringify({ before, moved, changed, after, settled }));\n'
        )
        js = (prelude
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
              + "\n" + self._block("function setDockSequence",
                                   "// Insert id before/after")
              + "\n" + self._block("function applyBoxMembership",
                                   "// Box-child arrows sit") + "\n" + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["before"], ["agents", "history"])
        self.assertTrue(report["moved"])
        self.assertTrue(report["changed"])
        self.assertEqual(report["after"], ["history", "agents"])
        # A settled stack is not detached on the next poll repaint.
        self.assertFalse(report["settled"])

    def test_box_child_reorder_controls_and_gaps_are_wired(self):
        init = self._block("function initDock", "// ---- answer a needs_input")
        self.assertIn('movePanelInBox(id, -1)', init)
        self.assertIn('movePanelInBox(id, 1)', init)
        self.assertIn('if (boxForPanel(id)) movePanelInBox(id, dir);', init)
        self.assertIn('ph-box-prev', init)
        self.assertIn('ph-box-next', init)
        sync = self._block("function syncBoxChildMoveTools", "function wireBoxDrop")
        self.assertIn('"Move " + name + " up within " + boxName', sync)
        self.assertIn('"Move " + name + " down within " + boxName', sync)
        # A .box-body stacks in every layout, so the controls are always
        # vertical: triangle glyphs and up/down wording, never left/right.
        self.assertIn(r"\u25B2", sync)
        self.assertIn(r"\u25BC", sync)
        self.assertNotIn("left", sync)
        self.assertNotIn("right", sync)
        self.assertNotIn("stackedLayout", self.html)
        self.assertNotIn("BOX_STACK_MQ", self.html)
        # The created markup also starts on the triangle glyphs.
        self.assertIn(r'movePrev.textContent = "\u25B2";', init)
        self.assertIn(r'moveNext.textContent = "\u25BC";', init)
        # Gap targets inside a box body carry their container and resolve the
        # drop against the box's own child list.
        gap = self._block("function dockGapEl", "// A gap is identified")
        self.assertIn("dataset.gapBox", gap)
        self.assertIn("reorderInBox(dragged, boxId, target, !before);", gap)
        render = self._block("function renderDockGaps", "// Shared drag source")
        self.assertIn('"i:" + boxId', render)
        self.assertIn('.box-body', render)
        self.assertIn(".ph-box-move { display: inline-block; }", self.html)
        self.assertIn(".ph-box-move { font-size:", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_send_work_moves_as_one_home_and_hides_everywhere(self):
        out = self._dock_js(
            "const PANELS =", "// --8<-- end dock-state", "",
            "function saveDock() {}\n"
            "function applyDock() {}\n"
            "function loadWorkspacePanels() {}\n"
            + self._block("function assignPanel", "function applyFollowWidth")
            + "\n" + self._block("function hidePanel", "function showPanel")
            + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
            + "\n"
            'assignPanel("compose", "w3");\n'
            'const first = { placement: dock.placement.compose, hidden: !!dock.hidden.compose };\n'
            'assignPanel("compose", "w4");\n'
            'const second = {\n'
            '  placement: dock.placement.compose,\n'
            '  w3: workspaceSections("w3").indexOf("compose"),\n'
            '  w4: workspaceSections("w4").indexOf("compose") >= 0,\n'
            '};\n'
            'hidePanel("compose");\n'
            'const hidden = panelVisible(dock.hidden, "compose", "w4");\n'
            'dock.hidden = {};\n'
            'const restored = panelVisible(dock.hidden, "compose", "w4");\n'
            'const invalid = normalisePlacement({ compose: ["w1", "w2"] }).compose;\n'
            'const legacy = normalisePlacement({ inbox: "w2" }).compose;\n'
            'const hid = normaliseHidden({ compose: true }).compose;\n'
            'console.log(JSON.stringify({ first, second, hidden, restored, invalid, legacy, hid }));',
        )
        self.assertEqual(json.loads(out), {
            "first": {"placement": "w3", "hidden": False},
            "second": {"placement": "w4", "w3": -1, "w4": True},
            "hidden": False, "restored": True,
            "invalid": "w1", "legacy": "w1", "hid": True,
        })

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_history_position_persists_in_agents_dock_v1(self):
        binder = ("const __store = {};\n"
                  "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                  " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n")
        out = self._dock_js(
            "function movePanel", "function setWorkspace",
            self._block("const PANELS =", "// --8<-- end dock-state") + "\n"
            + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
            + "\n" + binder,
            "const applyDock = () => {};\n"
            "loadDock();\n"
            "const initial = dock.order.slice();\n"
            'movePanel("history", -1);\n'
            "const moved = dock.order.slice();\n"
            "const storedAfterMove = JSON.parse(localStorage.getItem("
            '"agents.dock.v1")).order;\n'
            'movePanel("history", 1);\n'
            "const movedBack = dock.order.slice();\n"
            'movePanel("history", 1);\n'
            "const clamped = dock.order.slice();\n"
            "console.log(JSON.stringify({ initial, moved, storedAfterMove,"
            " movedBack, clamped }));\n",
        )
        report = json.loads(out)
        # Default order keeps History last, and it is a persisted dock section.
        self.assertEqual(report["initial"],
                         ["follow", "agents", "queue", "backlog", "active", "inbox",
                          "outbox", "artifacts", "prs", "projects", "metrics", "history",
                          "logs", "notes", "providers", "tools", "project-services"])
        self.assertEqual(report["moved"],
                         ["follow", "agents", "queue", "backlog", "active", "inbox",
                          "outbox", "artifacts", "prs", "projects", "history", "metrics",
                          "logs", "notes", "providers", "tools", "project-services"])
        # movePanel writes the new order straight into agents.dock.v1.
        self.assertEqual(report["storedAfterMove"], report["moved"])
        # Right moves it back; logs sits after History, so the first step lands
        # History between metrics and logs and the return restores the start.
        self.assertEqual(report["movedBack"], report["initial"])
        self.assertEqual(report["clamped"],
                         ["follow", "agents", "queue", "backlog", "active", "inbox",
                          "outbox", "artifacts", "prs", "projects", "metrics", "logs",
                          "history", "notes", "providers", "tools", "project-services"])

    def test_hiding_history_keeps_it_pollable_and_restorable(self):
        # Hide/show only toggles a class: the panel content, the polling path
        # and the scroll position are never rebuilt by a hide.
        hide = self._block("function hidePanel", "function showPanel")
        show = self._block("function showPanel", "function selectedDockPanel")
        for fn in (hide, show):
            for destructive in ("innerHTML", "removeChild", "replaceChildren", "loadHistory"):
                self.assertNotIn(destructive, fn)
        self.assertIn('dock.hidden[id] = true;', hide)
        self.assertIn("delete dock.hidden[id];", show)
        # The same read-only poll still feeds the same node after a restore.
        self.assertIn("raw = await api(historyQuery(", self.html)
        self.assertIn("while (silent && offset < target)", self.html)
        self.assertIn("loadHistory({ silent: true });", self.html)

    def test_hiding_history_keeps_it_pollable_and_restorable(self):
        # Hide/show only toggles a class: the panel content, the polling path
        # and the scroll position are never rebuilt by a hide.
        hide = self._block("function hidePanel", "function showPanel")
        show = self._block("function showPanel", "function selectedDockPanel")
        for fn in (hide, show):
            for destructive in ("innerHTML", "removeChild", "replaceChildren", "loadHistory"):
                self.assertNotIn(destructive, fn)
        self.assertIn('dock.hidden[id] = true;', hide)
        self.assertIn("delete dock.hidden[id];", show)
        # The same read-only poll still feeds the same node after a restore.
        self.assertIn("raw = await api(historyQuery(", self.html)
        self.assertIn("while (silent && offset < target)", self.html)
        self.assertIn("loadHistory({ silent: true });", self.html)

    def test_legacy_follow_placement_controls_are_gone(self):
        # Bar above/below and Console: left/right are retired with the tabbed
        # panel; none of their markup, state or helpers may survive.
        for stale in ('data-follow-place=', 'id="follow-side"', 'Bar above', 'Bar below',
                      'Console: left', 'Console: right', 'function placeFollowDock',
                      'function setFollowPlace', 'function setFollowSide',
                      'function flipFollowSide', 'function applyFollowLayout',
                      'function initFollowLayout', "dock.followPlace", "dock.followSide"):
            self.assertNotIn(stale, self.html)
        self.assertNotIn('id="d-follow"', self.html)
        self.assertNotIn("#d-follow {", self.html)
        self.assertNotIn('for="verbose"', self.html)
        self.assertNotIn('id="agent-only"', self.html)

    def test_reorder_controls_look_clickable_after_the_restyle(self):
        # The header restyle dropped the pointer cursor, so the arrows read as
        # status chips even though they are buttons.
        rule = re.search(r"\.ph-tools button \{[^}]*\}", self.html)
        self.assertIsNotNone(rule)
        self.assertIn("cursor: pointer", rule.group(0))

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_dragover_preview_moves_the_panel_into_its_slot(self):
        # Human feedback 2026-11-22: the drop only outlined the target, so the
        # section seemed to stay put until release. Dragover has to move the
        # panel itself, and the order painted at release has to equal the
        # committed dockOrder exactly.
        prelude = (
            'const PANELS = ["inbox", "observation", "detail"];\n'
            'const dock = { order: PANELS.slice(), composeAt: 0 };\n'
            'const saved = [];\n'
            'let applies = 0;\n'
            'function saveDock() { saved.push(JSON.stringify(dock.order)); }\n'
            'function applyDock() { applies += 1; }\n'
            'function makePanel(id) {\n'
            '  const classes = new Set();\n'
            '  return { id, parentNode: null, dataset: {},\n'
            '    style: { setProperty(name, value) { this[name] = value; } },\n'
            '    classList: { add: (c) => classes.add(c),\n'
            '      remove: (c) => classes.delete(c),\n'
            '      toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); },\n'
            '      contains: (c) => classes.has(c) },\n'
            '    contains: () => false };\n'
            '}\n'
            'const left = { children: [], appends: 0, appendChild(el) {\n'
            '  const at = this.children.indexOf(el);\n'
            '  if (at >= 0) this.children.splice(at, 1);\n'
            '  this.children.push(el); el.parentNode = this; this.appends += 1;\n'
            '} };\n'
            'const panels = {};\n'
            'PANELS.forEach((id) => {\n'
            '  panels[id] = makePanel(id); left.appendChild(panels[id]);\n'
            '});\n'
            'const compose = makePanel("compose");\n'
            'const $ = () => left;\n'
            'const ids = () => left.children.map((el) => el.id);\n'
            'const document = { querySelectorAll: () => [],\n'
            '  querySelector: (sel) => {\n'
            '    const m = /data-(?:panel|dock)="([^"]+)"/.exec(sel);\n'
            '    if (!m) return null;\n'
            '    return panels[m[1]] || (m[1] === "compose" ? compose : null);\n'
            '  } };\n'
        )
        body = """
const snap = () => ({ painted: ids(), order: dock.order.slice(),
                      preview: dockPreview && dockPreview.slice() });
const base = dockOrder().slice();
const out = { base };
// Right by one: "after the immediate right neighbour" is one slot, not a
// no-op from the pre-splice index.
previewDockDrop("inbox", insertInOrder(base, "inbox", "observation", true));
out.rightOne = snap();
const appends = left.appends;
// The same candidate must not re-insert: dragover fires continuously.
previewDockDrop("inbox", insertInOrder(dockOrder(), "inbox", "observation", true));
out.repeats = left.appends - appends;
// Right by N.
previewDockDrop("inbox", insertInOrder(base, "inbox", "detail", true));
out.rightN = snap();
// Left by one and left by N.
previewDockDrop("detail", insertInOrder(base, "detail", "observation", false));
out.leftOne = snap();
previewDockDrop("detail", insertInOrder(base, "detail", "inbox", false));
out.leftN = snap();
// Release: drop commits the preview it showed, nothing recomputed.
commitDockPreview(out.leftN.preview);
out.committed = { order: dock.order.slice(), composeAt: dock.composeAt,
                  saved: saved.slice(), applies };
// Cancel after another preview: the stored order wins again.
previewDockDrop("detail", insertInOrder(dockOrder(), "detail", "observation", true));
const beforeCancel = ids();
revertDockPreview();
out.cancel = { before: beforeCancel, after: ids(), preview: dockPreview,
               savedCount: saved.length };
console.log(JSON.stringify(out));
"""
        out = json.loads(self._dock_js(
            "function dockOrder", "// Switching workspaces keeps", prelude, body))
        base = ["compose", "inbox", "observation", "detail"]
        self.assertEqual(out["base"], base)
        # Each preview paints the dragged section in the slot it would land in
        # (Send work is ordered by CSS, so only panels move in the DOM) while
        # dock.order itself stays untouched until release.
        self.assertEqual(out["rightOne"]["painted"], ["observation", "inbox", "detail"])
        # dock.order is the panel list (Send work lives outside it) and must
        # stay untouched while only the preview paints.
        self.assertEqual(out["rightOne"]["order"], ["inbox", "observation", "detail"])
        self.assertEqual(out["rightOne"]["preview"], ["compose", "observation", "inbox", "detail"])
        self.assertEqual(out["repeats"], 0)
        self.assertEqual(out["rightN"]["painted"], ["observation", "detail", "inbox"])
        self.assertEqual(out["rightN"]["preview"], ["compose", "observation", "detail", "inbox"])
        self.assertEqual(out["leftOne"]["painted"], ["inbox", "detail", "observation"])
        self.assertEqual(out["leftOne"]["preview"], ["compose", "inbox", "detail", "observation"])
        self.assertEqual(out["leftN"]["painted"], ["detail", "inbox", "observation"])
        self.assertEqual(out["leftN"]["preview"], ["compose", "detail", "inbox", "observation"])
        # The release order is exactly the previewed one, persisted once.
        self.assertEqual(out["committed"]["order"], ["detail", "inbox", "observation"])
        self.assertEqual(out["committed"]["composeAt"], 0)
        self.assertEqual(out["committed"]["applies"], 1)
        self.assertEqual(json.loads(out["committed"]["saved"][-1]),
                         ["detail", "inbox", "observation"])
        # A cancelled drag repaints the stored order and saves nothing.
        self.assertEqual(out["cancel"]["before"], ["inbox", "observation", "detail"])
        self.assertEqual(out["cancel"]["after"], ["detail", "inbox", "observation"])
        self.assertIsNone(out["cancel"]["preview"])
        self.assertEqual(out["cancel"]["savedCount"], 1)
        # A poll re-render mid-drag must keep the preview rather than snap back.
        apply_dock = self._block("function applyDock", "function initDock")
        self.assertIn("if (dockPreview) paintDockOrder(dockPreview);", apply_dock)

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_drop_axis_comes_from_the_dock_layout_not_the_panel_shape(self):
        # Human feedback 2026-11-22: four full-width panels stacked in the
        # default dock share one x midpoint, so the comparison axis has to
        # come from the layout. Wide panels still split on x when they sit in
        # a row, and dropAfter must use the same decision.
        prelude = (
            'const mk = (r) => ({ getBoundingClientRect: () =>\n'
            '  ({ left: r[0], top: r[1], width: r[2], height: r[3] }) });\n'
            'const find = (rects) => (id) => rects[id] || null;\n'
            'const document = { querySelectorAll: () => [],\n'
            '  querySelector: () => null };\n'
        )
        body = """
const column = { a: mk([0, 0, 900, 150]), b: mk([0, 162, 900, 150]),
                 c: mk([0, 324, 900, 150]) };
const row = { a: mk([0, 0, 900, 150]), b: mk([912, 0, 900, 150]),
              c: mk([1824, 0, 900, 150]) };
const stacked = dockDropBoxes(["a", "b", "c"], find(column));
const inRow = dockDropBoxes(["a", "b", "c"], find(row));
const out = {
  stackedAxis: stacked[0].axis, stackedMids: stacked.map((b) => b.mid),
  rowAxis: inRow[0].axis, rowMids: inRow.map((b) => b.mid),
  columnHelper: dockDropAxis([column.a.getBoundingClientRect(),
    column.b.getBoundingClientRect(), column.c.getBoundingClientRect()]),
  rowHelper: dockDropAxis([row.a.getBoundingClientRect(),
    row.b.getBoundingClientRect(), row.c.getBoundingClientRect()]),
  single: dockDropAxis([mk([0, 0, 120, 300]).getBoundingClientRect()]),
  wideSingle: dockDropAxis([mk([0, 0, 900, 150]).getBoundingClientRect()]),
};
// A wide panel in a column ignores x entirely: far right but above the
// midpoint still inserts before the section.
out.columnAnchor = dockDropAnchor({ x: 5000, y: 50 }, stacked, "a");
out.columnAnchorAfter = dockDropAnchor({ x: 0, y: 300 }, stacked, "a");
// dropAfter shares the frozen axis: same wide panel, opposite answers.
dockDragBoxes = stacked;
const wide = mk([0, 0, 900, 150]);
out.columnDropRight = dropAfter(wide, { clientX: 890, clientY: 10 });
out.columnDropBelow = dropAfter(wide, { clientX: 0, clientY: 100 });
dockDragBoxes = inRow;
out.rowDropRight = dropAfter(wide, { clientX: 890, clientY: 10 });
out.rowDropLeft = dropAfter(wide, { clientX: 10, clientY: 900 });
console.log(JSON.stringify(out));
"""
        out = json.loads(self._dock_js(
            "function insertInOrder", "// Switching workspaces keeps", prelude, body))
        self.assertEqual(out["columnHelper"], "y")
        self.assertEqual(out["rowHelper"], "x")
        self.assertEqual(out["stackedAxis"], "y")
        self.assertEqual(out["stackedMids"], [75, 237, 399])
        self.assertEqual(out["rowAxis"], "x")
        self.assertEqual(out["rowMids"], [450, 1362, 2274])
        # Ambiguous single boxes fall back to the longer side.
        self.assertEqual(out["single"], "y")
        self.assertEqual(out["wideSingle"], "x")
        self.assertEqual(out["columnAnchor"], {"targetId": "b", "after": False})
        self.assertEqual(out["columnAnchorAfter"], {"targetId": "b", "after": True})
        self.assertFalse(out["columnDropRight"])
        self.assertTrue(out["columnDropBelow"])
        self.assertTrue(out["rowDropRight"])
        self.assertFalse(out["rowDropLeft"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_four_stacked_panels_land_in_every_slot_band(self):
        # Human feedback 2026-11-22: the default dock stacks full-width
        # panels, so only the first and last slots were reachable. Each band
        # between the frozen y midpoints must commit its own slot.
        prelude = (
            'const PANELS = ["inbox", "observation", "detail", "active"];\n'
            'const dock = { order: PANELS.slice(), composeAt: 0 };\n'
            'const saved = [];\n'
            'function saveDock() { saved.push(JSON.stringify(dock.order)); }\n'
            'function applyDock() {}\n'
            'function setDockSequence(seq) {\n'
            '  const at = seq.indexOf("compose");\n'
            '  dock.composeAt = at < 0 ? 0 : at;\n'
            '  dock.order = seq.filter((id) => id !== "compose");\n'
            '  saveDock();\n'
            '}\n'
            'const dockOrder = () => ["compose"].concat(dock.order);\n'
            'const dockSections = () => dockOrder();\n'
            'function setDockSections(seq) { const p = seq.filter((id) => id !== "compose"); dock.composeAt = Math.max(0, p.indexOf("compose")); dock.order = p.filter((id) => id !== "compose"); saveDock(); }\n'
            'const rects = { inbox: [0, 0, 900, 150], observation: [0, 162, 900, 150],\n'
            '                detail: [0, 324, 900, 150], active: [0, 486, 900, 150] };\n'
            'function makePanel(id) {\n'
            '  const classes = new Set();\n'
            '  return { id, parentNode: null, dataset: {},\n'
            '    style: { setProperty(name, value) { this[name] = value; } },\n'
            '    getBoundingClientRect: () => ({ left: rects[id][0], top: rects[id][1],\n'
            '      width: rects[id][2], height: rects[id][3] }),\n'
            '    classList: { add: (c) => classes.add(c),\n'
            '      remove: (c) => classes.delete(c),\n'
            '      toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); },\n'
            '      contains: (c) => classes.has(c) },\n'
            '    contains: () => false };\n'
            '}\n'
            'const left = { children: [], appendChild(el) {\n'
            '  const at = this.children.indexOf(el);\n'
            '  if (at >= 0) this.children.splice(at, 1);\n'
            '  this.children.push(el); el.parentNode = this;\n'
            '} };\n'
            'const panels = {};\n'
            'PANELS.forEach((id) => {\n'
            '  panels[id] = makePanel(id); left.appendChild(panels[id]);\n'
            '});\n'
            'const $ = () => left;\n'
            'const panelEl = (id) => panels[id] || null;\n'
            'const ids = () => left.children.map((el) => el.id);\n'
            'const document = { querySelectorAll: () => [],\n'
            '  querySelector: (sel) => {\n'
            '    const m = /data-(?:panel|dock)="([^"]+)"/.exec(sel);\n'
            '    return m ? (panels[m[1]] || null) : null;\n'
            '  } };\n'
        )
        body = """
const bands = { front: 50, second: 200, third: 350, end: 700 };
const out = { axis: null, bands: {} };
Object.keys(bands).forEach((name) => {
  dock.order = PANELS.slice();
  dockPreview = null;
  dockDragBoxes = dockDropBoxes(dockOrder(), panelEl);
  out.axis = out.axis || (dockDragBoxes[0] && dockDragBoxes[0].axis);
  const anchor = dockDropAnchor({ x: 450, y: bands[name] }, dockDragBoxes, "detail");
  const seq = anchor ? insertInOrder(dockOrder(), "detail", anchor.targetId, anchor.after) : null;
  previewDockDrop("detail", seq);
  commitDockPreview(dockPreview);
  out.bands[name] = { anchor, order: dock.order.slice() };
});
console.log(JSON.stringify(out));
"""
        out = json.loads(self._dock_js(
            "function insertInOrder", "// Switching workspaces keeps", prelude, body))
        self.assertEqual(out["axis"], "y")
        # Dragging the third section; others sit at y midpoints 75, 237, 561.
        self.assertEqual(out["bands"]["front"]["order"],
                         ["detail", "inbox", "observation", "active"])
        self.assertEqual(out["bands"]["second"]["order"],
                         ["inbox", "detail", "observation", "active"])
        self.assertEqual(out["bands"]["third"]["order"],
                         ["inbox", "observation", "detail", "active"])
        self.assertEqual(out["bands"]["end"]["order"],
                         ["inbox", "observation", "active", "detail"])

    def test_workspace_tabs_are_plain_switches_with_halved_padding(self):
        # Four tab buttons, no wrapper, no drop affordance: a panel changes
        # workspace by being pulled in, never by being dragged onto a tab.
        header = self._block("<header>", "</header>")
        self.assertNotIn("ws-tabgroup", header)
        tablist = header[header.index('id="dock-workspaces"'):header.index('id="dock-add"')]
        self.assertEqual(tablist.count('class="ws-tab'), 4)
        self.assertEqual(tablist.count("data-workspace="), 4)
        self.assertEqual(len(re.findall(r'class="ws-tab(?: on)?"', tablist)), 4)
        # The Add Panel control is a fifth tab-shaped button, outside the
        # tablist: it opens the chip menu and never selects a workspace.
        add = header[header.index('id="dock-add"'):header.index('id="dock-add-box"')]
        self.assertEqual(add.count('class="ws-tab'), 1)
        self.assertIn('id="dock-add-panel"', add)
        self.assertIn('aria-label="Add Panel"', add)
        self.assertIn('aria-controls="dock-pull"', add)
        self.assertIn('aria-expanded="false"', add)
        # The menu is a group of draggable buttons, not an ARIA menu: the
        # button is a disclosure, so it must not promise menu semantics.
        self.assertNotIn("aria-haspopup", add)
        self.assertNotIn("data-workspace=", add)

        rules = re.findall(r"\.ws-tab \{[^}]*\}", self.html)
        rule = rules[0]
        # Width and icon size stay at the larger size; only the vertical
        # padding is halved (0.5 * the old 64px height around a 22px glyph).
        self.assertIn("width: 64px", rule)
        self.assertIn("padding: 10px 0", rule)
        self.assertIn("font-size: 22px", rule)
        self.assertNotIn("height: 64px", rule)
        # Phones keep the same shape: width and icon size stay, padding halves.
        mobile = [r for r in rules[1:] if "width: 44px" in r]
        self.assertTrue(mobile, rules)
        self.assertIn("padding: 6px 0", mobile[0])
        self.assertIn("font-size: 18px", mobile[0])

        # No drag-to-workspace path remains in markup, CSS or JS.
        for dead in (".ws-tab.drop-hover", "data-drop-panel", "markWorkspaceTarget",
                     'class="ws-add"', "ws-add-menu", "data-add-workspace",
                     "function openAddMenu", "function addablePanels",
                     "closeAddMenus"):
            self.assertNotIn(dead, self.html)
        init = self._block("function initDock", "// ---- answer a needs_input")
        for btn in re.findall(r"#dock-workspaces \[data-workspace\]\"\)\.forEach\(\(btn, index\) => \{(.{0,400})",
                              self.html, re.S):
            self.assertNotIn('addEventListener("dragover"', btn)
            self.assertNotIn('addEventListener("drop"', btn)
        self.assertNotIn("movePanelToWorkspace(dragged", init)
        # The keyboard move stays; it is not drag-and-drop.
        self.assertIn('if (e.altKey && /^[1-4]$/.test(e.key))', init)
        self.assertIn('movePanelToWorkspace(id, "w" + e.key)', init)

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_drop_places_section_before_or_after_the_target(self):
        prelude = (
            'const PANELS = ["agents", "queue", "backlog", "inbox"];\n'
            'const dock = { order: PANELS.slice(), composeAt: 0 };\n'
            'const saved = [];\n'
            'let applies = 0;\n'
            "function saveDock() { saved.push(JSON.stringify(dock.order)); }\n"
            "function applyDock() { applies += 1; }\n"
        )
        body = (
            "const before = dockOrder().slice();\n"
            'movePanelTo("inbox", "agents", false);\n'
            "const atHead = dockOrder().slice();\n"
            'movePanelTo("agents", "backlog", true);\n'
            "const atTail = dockOrder().slice();\n"
            'const noop = movePanelTo("queue", "queue", true);\n'
            'const unknown = movePanelTo("nope", "agents", true);\n'
            "console.log(JSON.stringify({ before, atHead, atTail, noop, unknown,"
            " saved, applies }));\n"
        )
        out = self._dock_js(
            "function dockOrder", "function movePanelToWorkspace", prelude, body)
        report = json.loads(out)
        self.assertEqual(report["before"],
                         ["compose", "agents", "queue", "backlog", "inbox"])
        # before/after are relative to the target, not to the dragged index.
        self.assertEqual(report["atHead"],
                         ["compose", "inbox", "agents", "queue", "backlog"])
        self.assertEqual(report["atTail"],
                         ["compose", "inbox", "queue", "backlog", "agents"])
        self.assertFalse(report["noop"])
        self.assertFalse(report["unknown"])
        self.assertEqual(report["applies"], 2)
        self.assertEqual(len(report["saved"]), 2)
        self.assertEqual(json.loads(report["saved"][-1]),
                         ["inbox", "queue", "backlog", "agents"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_reorder_moves_panels_in_the_dom_not_just_in_state(self):
        # Regression for #208: applyDock skipped reparenting panels that were
        # already children of #left, so the arrows wrote dock.order but the
        # sections never moved on screen. Every mode lays sections out in
        # document order, so the DOM itself has to be re-ordered.
        prelude = (
            'function makePanel(id) {\n'
            '  return { id, classList: { contains: (cls) => cls === "panel" } };\n'
            '}\n'
            'const left = { children: [], appendChild(el) {\n'
            '  const at = this.children.indexOf(el);\n'
            '  if (at >= 0) this.children.splice(at, 1);\n'
            '  this.children.push(el);\n'
            '} };\n'
            'const panels = {};\n'
            '["agents", "queue", "backlog", "active", "inbox"].forEach((id) => {\n'
            '  panels[id] = makePanel(id);\n'
            '  left.appendChild(panels[id]);\n'
            '});\n'
            'const find = (id) => panels[id] || null;\n'
            'const ids = () => left.children.map((el) => el.id);\n'
        )
        body = (
            'const moved = applyPanelOrder(left,'
            ' ["queue", "agents", "backlog", "active", "inbox"], find);\n'
            'const afterMove = ids();\n'
            'const noop = applyPanelOrder(left,'
            ' ["queue", "agents", "backlog", "active", "inbox"], find);\n'
            'const afterNoop = ids();\n'
            'applyPanelOrder(left, ["inbox", "agents", "queue", "backlog", "active"], find);\n'
            'console.log(JSON.stringify({ moved, afterMove, noop, afterNoop,'
            ' afterThird: ids() }));\n'
        )
        out = self._dock_js("function applyPanelOrder", "function movePanel", prelude, body)
        report = json.loads(out)
        self.assertTrue(report["moved"])
        self.assertEqual(report["afterMove"], ["queue", "agents", "backlog", "active", "inbox"])
        # An unchanged order is left alone so focus in a header survives.
        self.assertFalse(report["noop"])
        self.assertEqual(report["afterNoop"], report["afterMove"])
        self.assertEqual(report["afterThird"], ["inbox", "agents", "queue", "backlog", "active"])
        # applyDock must actually call it, not rely on dock.order alone.
        apply_dock = self._block("function applyDock", "function initDock")
        self.assertIn("applyPanelOrder(left, dock.order, panelEl);", apply_dock)
        self.assertNotIn("if (el.parentNode !== left)", apply_dock)

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_apply_panel_order_ignores_container_children(self):
        # N1: a Box is also a .panel child of #left but never appears in
        # dock.order, so counting it in `current` made every applyDock()
        # re-append all panels, detaching them on each poll tick.
        prelude = (
            'function makeEl(id, classes) {\n'
            '  return { id, dataset: { panel: id },\n'
            '           classList: { contains: (cls) => classes.indexOf(cls) >= 0 } };\n'
            '}\n'
            'const left = { children: [], appendChild(el) {\n'
            '  const at = this.children.indexOf(el);\n'
            '  if (at >= 0) this.children.splice(at, 1);\n'
            '  this.children.push(el);\n'
            '} };\n'
            'const panels = {};\n'
            '["agents", "inbox"].forEach((id) => {\n'
            '  panels[id] = makeEl(id, ["panel"]);\n'
            '  left.appendChild(panels[id]);\n'
            '});\n'
            'const box = makeEl("box1", ["panel", "box"]);\n'
            'left.appendChild(box);\n'
            'const find = (id) => panels[id] || null;\n'
            'const ids = () => left.children.map((el) => el.id);\n'
        )
        body = (
            'const moved = applyPanelOrder(left, ["inbox", "agents"], find);\n'
            'const after = ids();\n'
            'const noop = applyPanelOrder(left, ["inbox", "agents"], find);\n'
            'console.log(JSON.stringify({ moved, after, noop, again: ids() }));\n'
        )
        out = self._dock_js("function applyPanelOrder", "function movePanel", prelude, body)
        report = json.loads(out)
        self.assertTrue(report["moved"])
        self.assertEqual(report["after"], ["box1", "inbox", "agents"])
        # Same order again: the box must not force a re-append.
        self.assertFalse(report["noop"])
        self.assertEqual(report["again"], report["after"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_repeated_same_direction_move_steps_exactly_one_visible_slot(self):
        # Human report 2026-11-22: the first arrow press moved a section one
        # column but the next same-direction press jumped two. movePanel moved
        # the panel in dock.order *and* shifted composeAt for the same crossing,
        # so the visible sequence advanced twice. One click must always be one
        # visible slot, including around Send work and at both edges.
        prelude = (
            'const PANELS = ["inbox", "observation", "detail"];\n'
            'const dock = { order: PANELS.slice(), composeAt: 0 };\n'
            'const saved = [];\n'
            'let applies = 0;\n'
            'function saveDock() {\n'
            '  saved.push(JSON.stringify({ order: dock.order, composeAt: dock.composeAt }));\n'
            '}\n'
            'function applyDock() { applies += 1; }\n'
        )
        body = """
function reset(order, composeAt) {
  dock.order = order.slice();
  dock.composeAt = composeAt;
}
function snap() {
  return { order: dock.order.slice(), composeAt: dock.composeAt, seq: dockOrder() };
}
const out = {};
const walk = [];
reset(["inbox", "observation", "detail"], 0);
walk.push(snap());
movePanel("inbox", 1); walk.push(snap());   // one visible slot right
movePanel("inbox", 1); walk.push(snap());   // exactly one more
movePanel("inbox", 1); walk.push(snap());   // rightmost: no-op
movePanel("inbox", -1); walk.push(snap());  // and back exactly one
out.rightward = walk;
const left = [];
reset(["inbox", "observation", "detail"], 1);   // [inbox, compose, observation, detail]
left.push(snap());
movePanel("observation", -1); left.push(snap());  // swaps with Send work only
movePanel("observation", -1); left.push(snap());  // one more slot, past inbox
movePanel("observation", -1); left.push(snap());  // leftmost now: no-op
out.crossLeft = left;
const right = [];
reset(["inbox", "observation", "detail"], 2);   // [inbox, observation, compose, detail]
right.push(snap());
movePanel("observation", 1); right.push(snap());   // swaps with Send work only
movePanel("observation", 1); right.push(snap());   // one more slot, past detail
movePanel("observation", 1); right.push(snap());   // rightmost now: no-op
out.crossRight = right;
const comp = [];
reset(["inbox", "observation", "detail"], 1);
comp.push(snap());
movePanel("compose", -1); comp.push(snap());
movePanel("compose", -1); comp.push(snap());   // left edge: no-op
movePanel("compose", 1);  comp.push(snap());
out.compose = comp;
out.saved = saved;
out.applies = applies;
console.log(JSON.stringify(out));
"""
        report = json.loads(self._dock_js(
            "function dockOrder", "function setWorkspace", prelude, body))

        def seqs(steps):
            return [step["seq"] for step in steps]

        def orders(steps):
            return [step["order"] for step in steps]

        rightward = report["rightward"]
        self.assertEqual(seqs(rightward), [
            ["compose", "inbox", "observation", "detail"],
            ["compose", "observation", "inbox", "detail"],
            ["compose", "observation", "detail", "inbox"],
            ["compose", "observation", "detail", "inbox"],   # right edge is stable
            ["compose", "observation", "inbox", "detail"],
        ])
        self.assertEqual(orders(rightward)[1], ["observation", "inbox", "detail"])
        self.assertEqual(orders(rightward)[2], ["observation", "detail", "inbox"])

        cross_left = report["crossLeft"]
        self.assertEqual(seqs(cross_left), [
            ["inbox", "compose", "observation", "detail"],
            ["inbox", "observation", "compose", "detail"],
            ["observation", "inbox", "compose", "detail"],
            ["observation", "inbox", "compose", "detail"],   # left edge is stable
        ])
        # Crossing Send work moves the section and Send work only: the stored
        # panel order and composeAt still describe the same sequence.
        self.assertEqual(orders(cross_left)[1], ["inbox", "observation", "detail"])
        self.assertEqual(cross_left[1]["composeAt"], 2)
        self.assertEqual(orders(cross_left)[2], ["observation", "inbox", "detail"])

        cross_right = report["crossRight"]
        self.assertEqual(seqs(cross_right), [
            ["inbox", "observation", "compose", "detail"],
            ["inbox", "compose", "observation", "detail"],
            ["inbox", "compose", "detail", "observation"],
            ["inbox", "compose", "detail", "observation"],   # right edge is stable
        ])
        self.assertEqual(orders(cross_right)[1], ["inbox", "observation", "detail"])
        self.assertEqual(cross_right[1]["composeAt"], 1)
        self.assertEqual(orders(cross_right)[2], ["inbox", "detail", "observation"])

        compose = report["compose"]
        self.assertEqual(seqs(compose), [
            ["inbox", "compose", "observation", "detail"],
            ["compose", "inbox", "observation", "detail"],
            ["compose", "inbox", "observation", "detail"],   # left edge is stable
            ["inbox", "compose", "observation", "detail"],
        ])

        # Send work stays in the sequence exactly once and every panel stays
        # present, so a move can never drop or duplicate a section.
        panels = ["inbox", "observation", "detail"]
        for steps in (rightward, cross_left, cross_right, compose):
            for step in steps:
                self.assertEqual(len(step["seq"]), len(panels) + 1)
                self.assertEqual(step["seq"].count("compose"), 1)
                self.assertEqual(sorted(step["order"]), sorted(panels))
        # Every successful move re-saves the derived state and renders once.
        self.assertEqual(report["applies"], 3 + 2 + 2 + 2)
        self.assertEqual(len(report["saved"]), report["applies"])
        self.assertEqual(json.loads(report["saved"][-1]),
                         {"order": ["inbox", "observation", "detail"], "composeAt": 1})

    # ---- only tabs and side-by-side layouts remain ------------------------


    def test_four_workspaces_replace_the_layout_toggle(self):
        self.assertEqual(re.findall(r'data-workspace="(w[1-4])"', self.html),
                         ["w1", "w2", "w3", "w4"])
        self.assertNotIn("data-mode=", self.html)
        # Named, keyboard-reachable tabs with a roving tabindex: the four
        # workspace tabs (the artifacts panel adds its own two collection tabs).
        dock = self._block('<div id="dock-workspaces" role="tablist"', '<section id="left"')
        self.assertEqual(dock.count('role="tab"'), 4)
        self.assertIn('aria-selected="true"', self.html)
        self.assertIn('aria-selected="false"', self.html)
        self.assertIn('tabindex="-1"', self.html)
        # Positional only: the buttons read exactly 1-4, with no category.
        for label in ("1", "2", "3", "4"):
            self.assertIn(">" + label + "</button>", self.html)
        for stale in ("1 Inbox", "2 Projects", "3 Health", "4 Runs"):
            self.assertNotIn(stale, self.html)
        self.assertIn("function workspaceStep", self.html)
        # The old title caption is gone; its place is the Add Panel control.
        self.assertNotIn("dock-ws-name", self.html)
        self.assertIn('id="dock-add-panel"', self.html)
        self.assertIn('id="dock-pull"', self.html)
        self.assertIn('role="group" aria-label="Add a panel"', self.html)

    def test_add_panel_menu_lists_draggable_chips(self):
        # Structure: the menu holds one chip per panel in dock order that is
        # not painted on the active workspace, labelled through textContent
        # (never innerHTML). A chip is a drag source; the drop into a box does
        # the move, so a click places nothing, and no render closes the menu.
        self.assertNotIn("function offWorkspacePanels", self.html)
        self.assertIn("function renderPullTabs", self.html)
        self.assertIn("function setPanelMenuOpen", self.html)
        render = self._block("function renderPullTabs", "function renderDock")
        self.assertIn("dockOrder()", render)
        # Send work is a dock section, so the menu iterates every workspace
        # section - not the PANELS list that predated the general menu and
        # left Send work unofferable on workspaces 2-4 (human 2026-11-29).
        self.assertIn("WORKSPACE_PANELS.indexOf(id) >= 0", render)
        # The filter is the paint condition, not just the hide flag: a panel
        # already on screen is not offered again, and Send work is no
        # exception - a hidden composer is a menu chip too (2026-12-03).
        self.assertIn("const tabs = panels.filter((id) => !paints(id));", render)
        self.assertIn("panelPaintsHere", render)
        self.assertNotIn("!isHidden(id)", render)
        self.assertNotIn("COMPOSE && isHidden", render)
        self.assertIn("wirePanelChip(box, id, {", render)
        self.assertIn("className: \"pull-tab\"", render)
        self.assertNotIn("assignPanel(id, dock.workspace)", render)
        self.assertNotIn(".onclick", render)
        self.assertNotIn("innerHTML +=", render)
        self.assertNotIn("insertAdjacentHTML", render)
        # A drop rebuilds the chips but never writes the menu's hidden state,
        # so the menu stays open across drops.
        self.assertNotIn("box.hidden =", render)
        chip = self._block("function wirePanelChip", "// Container drop target")
        self.assertIn("chip.draggable = true;", chip)
        self.assertIn('addEventListener("dragstart"', chip)
        self.assertIn("startChipDrag(e, id, chip)", chip)
        self.assertNotIn(".onclick", chip)
        dock_render = self._block("function renderDock", "function applyDock")
        self.assertIn("renderPullTabs();", dock_render)
        # Bottom bar / following chrome is not a panel, so it never gets a tab.
        self.assertNotIn("follow", render)
        self.assertNotIn("dock-hidden", render)

    def test_tab_mode_is_absent_from_the_dock(self):
        self.assertNotIn("dock.mode", self.html)
        self.assertNotIn("mode-tabs", self.html)
        self.assertNotIn("data-mode=", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_fixed_width_is_capped_at_half_and_arrows_wrap(self):
        out = self._dock_js(
            "const PANELS =", "// --8<-- end dock-state", "",
            'console.log(JSON.stringify({'
            ' flex: composeWidthCss("flex"), max: composeWidthCss(50),'
            ' over: composeWidthCss(75), neg: composeWidthCss(-5),'
            ' stepped: workspaceStep(0, "ArrowLeft", 4),'
            ' home: workspaceStep(3, "Home", 4), end: workspaceStep(0, "End", 4),'
            ' right: workspaceStep(3, "ArrowRight", 4) }));',
        )
        self.assertEqual(json.loads(out), {
            "flex": "flex", "max": "50%", "over": "50%", "neg": "flex",
            "stepped": 3, "home": 0, "end": 3, "right": 0,
        })

    @unittest.skipUnless(NODE, "node is required to exercise workspace switching")
    def test_switching_workspace_swaps_the_visible_panel_set(self):
        prelude = (
            'const PANELS = ["agents", "queue", "backlog", "active", "inbox",'
            ' "artifacts", "projects", "metrics", "history"];\n'
            'const dock = { workspace: "w1", order: PANELS.slice(), composeAt: 0,'
            ' hidden: {}, hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} },\n'
            '  composeWidth: "flex", followPlace: "top", followSide: "left" };\n'
            'const localStorage = { getItem: () => null, setItem: () => {} };\n'
            'const applyDock = () => {};\n'
            'const loadArtifacts = () => {};\n'
            'const loadMetrics = () => {};\n'
        )
        body = (
            'const out = {};\n'
            'out.w1 = PANELS.filter((id) => panelVisible(dock.hidden, id));\n'
            'dock.hidden = { inbox: true };\n'
            'out.composeHome = panelVisible(dock.hidden, "compose");\n'
            'setWorkspace("w3");\n'
            'out.w3 = PANELS.filter((id) => panelVisible(dock.hidden, id));\n'
            'out.composeW3 = panelVisible(dock.hidden, "compose");\n'
            'setWorkspace("w1");\n'
            'out.back = PANELS.filter((id) => panelVisible(dock.hidden, id));\n'
            'out.workspace = dock.workspace;\n'
            'console.log(JSON.stringify(out));\n'
        )
        report = json.loads(self._dock_js(
            "// --8<-- dock-state:pure", "// --8<-- end dock-state",
            prelude + self._block("function setWorkspace", "function applyFollowWidth"),
            body))
        self.assertEqual(report["w1"], ["active", "inbox"])
        self.assertEqual(report["w3"], ["queue", "backlog", "metrics"])
        # Send work has one home: visible there, absent on the other workspace.
        # Workspace 1's hide survives the trip.
        self.assertTrue(report["composeHome"])
        self.assertFalse(report["composeW3"])
        self.assertEqual(report["back"], ["active"])
        self.assertEqual(report["workspace"], "w1")


    def test_active_panel_labels_runs_and_agents_separately(self):
        self.assertIn('<h2>Active <span id="active-total" class="dim"></span></h2>', self.html)
        self.assertIn('activeTotal.textContent = activeSummary(o.active, o.stale_after, o.messages);', self.html)
        self.assertIn('activeLiveRows(o.active, o.stale_after, o.messages)', self.html)
        self.assertNotIn('o.active.forEach', self.html)
        summary = self._block("// --8<-- active-summary:pure", "// --8<-- end active-summary:pure")
        self.assertIn("new Set(live.map((r) => r.agent)).size", summary)
        self.assertIn("counts AGENTS whose message state is 'running'", summary)
        self.assertIn("isStaleRun(run, staleAfter)", summary)
        self.assertIn("function activeLiveRows", summary)
        self.assertIn("FINISHED_MESSAGE_STATES", summary)
        # The derived queue path must not count finished runs as running work.
        self.assertNotIn("(o.active || []).filter((r) => r.agent === a.name).length", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the active list filter")
    def test_active_list_drops_stale_and_finished_runs(self):
        # Regression for the human report (2026-11-22): rows whose work had
        # already finished were still listed under Active. A row renders only
        # when its message is not terminal (overview window) or, if the message
        # is unknown, when its heartbeat is inside the reaper cutoff. Row-level
        # status is honoured too.
        #
        # Ground truth from home at 2026-11-22T23:57Z: 14 rows status='running'
        # but only 4 messages state='running'; 9 of the rows had terminal
        # messages and their orphaned workers kept heartbeating, so heartbeat
        # freshness alone cannot hide them.
        body = (
            'const after = "2026-11-22T20:40:00Z";\n'
            'const messages = [\n'
            '  { id: "m1", state: "running" },\n'
            '  { id: "m2", state: "running" },\n'
            '  { id: "m3", state: "running" },\n'
            '  { id: "m4", state: "done" },\n'
            '  { id: "m5", state: "cancelled" },\n'
            '];\n'
            'const rows = [\n'
            '  { agent: "ops", message_id: "m1", status: "running", heartbeat_at: "2026-11-22T20:41:00Z" },\n'
            '  { agent: "frontend", message_id: "m2", status: "running", heartbeat_at: "2026-11-22T20:20:00Z" },\n'
            '  { agent: "pm", message_id: "m3", status: "running", heartbeat_at: null },\n'
            '  { agent: "main", message_id: "m4", status: "running", heartbeat_at: "2026-11-22T20:41:00Z" },\n'
            '  { agent: "reviewer", message_id: "m5", status: "running", heartbeat_at: "2026-11-22T20:41:00Z" },\n'
            '  { agent: "clerk", message_id: "m9", status: "completed", heartbeat_at: "2026-11-22T20:41:00Z" },\n'
            '];\n'
            'const live = activeLiveRows(rows, after, messages);\n'
            'console.log(JSON.stringify({\n'
            '  agents: live.map((r) => r.agent),\n'
            '  summary: activeSummary(rows, after, messages),\n'
            '  onlyStale: activeSummary([rows[1]], after, messages),\n'
            '  finishedOnly: activeSummary([rows[3], rows[4]], after, messages),\n'
            '}));\n'
        )
        report = json.loads(self._dock_js(
            "// --8<-- active-summary:pure", "// --8<-- end active-summary:pure", "", body))
        # A fresh heartbeat does not keep a run alive once its message is done.
        self.assertEqual(report["agents"], ["ops"])
        self.assertEqual(report["summary"], "1 run \u00b7 1 agent \u00b7 3 finished \u00b7 2 stale")
        self.assertEqual(report["onlyStale"], "0 runs \u00b7 1 stale")
        self.assertEqual(report["finishedOnly"], "0 runs \u00b7 2 finished")

    @unittest.skipUnless(NODE, "node is required to exercise the active summary")
    def test_active_summary_reconciles_runs_with_agents(self):
        body = (
            'const nine = ["frontend", "frontend", "frontend", "ops", "pm",\n'
            '  "resources", "researcher", "researcher", "reviewer"]\n'
            '  .map((agent, i) => ({ agent, run_id: "run" + i }));\n'
            'const one = [{ agent: "ops", run_id: "run1" }];\n'
            'const after = "2026-11-22T20:40:00Z";\n'
            'const withStale = [\n'
            '  { agent: "frontend", heartbeat_at: "2026-11-22T20:41:00Z" },\n'
            '  { agent: "ops", heartbeat_at: "2026-11-22T20:20:00Z" },\n'
            '  { agent: "pm", heartbeat_at: null },\n'
            '];\n'
            'const fresh = [{ agent: "ops", heartbeat_at: "2026-11-22T20:41:00Z" }];\n'
            'console.log(JSON.stringify({\n'
            '  nine: activeSummary(nine),\n'
            '  one: activeSummary(one),\n'
            '  none: activeSummary([]),\n'
            '  missing: activeSummary(undefined),\n'
            '  stale: activeSummary(withStale, after),\n'
            '  fresh: activeSummary(fresh, after),\n'
            '  noCutoff: activeSummary(withStale)\n'
            '}));\n'
        )
        report = json.loads(self._dock_js(
            "// --8<-- active-summary:pure", "// --8<-- end active-summary:pure", "", body))
        # The human's 9-vs-6 report: nine live runs held by six agents.
        self.assertEqual(report["nine"], "9 runs \u00b7 6 agents")
        self.assertEqual(report["one"], "1 run \u00b7 1 agent")
        self.assertEqual(report["none"], "")
        self.assertEqual(report["missing"], "")
        # Rows past the reaper's cutoff (or with no heartbeat) are hidden, not live.
        self.assertEqual(report["stale"], "1 run \u00b7 1 agent \u00b7 2 stale")
        self.assertEqual(report["fresh"], "1 run \u00b7 1 agent")
        self.assertEqual(report["noCutoff"], "3 runs \u00b7 3 agents")

    @unittest.skipUnless(NODE, "node is required to exercise the dock partition")
    def test_assigning_a_panel_rehomes_it_without_duplicating_a_section(self):
        prelude = ("const __store = {};\n"
                   "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                   " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
                   "function saveDock() {}\n"
                   "function applyDock() {}\n"
                   "function loadArtifacts() {}\n"
                   "function loadMetrics() {}\n")
        body = (
            "loadDock();\n"
            "const view = () => ({ w1: workspaceSections('w1'),\n"
            "  w2: workspaceSections('w2'), w3: workspaceSections('w3'),\n"
            "  w4: workspaceSections('w4') });\n"
            "const before = view();\n"
            "assignPanel('inbox', 'w2');\n"
            "const after = view();\n"
            "console.log(JSON.stringify({ before, after,\n"
            "  inboxVisible: panelVisible(dock.hidden, 'inbox', 'w2'),\n"
            "  all: WORKSPACE_PANELS.slice().sort() }));\n"
        )
        report = json.loads(self._dock_js(
            "const PANELS =", "// --8<-- end dock-order", prelude,
            self._block("function setWorkspace", "function applyFollowWidth") + body))
        # Placement is a partition: every section (Send work included) has
        # exactly one workspace, before and after a move.
        for label, view in (("before", report["before"]),
                            ("after", report["after"])):
            combined = [id for ws in ("w1", "w2", "w3", "w4")
                        for id in view[ws]]
            self.assertEqual(sorted(combined), report["all"], label)
        self.assertIn("inbox", report["before"]["w1"])
        self.assertNotIn("inbox", report["before"]["w2"])
        # Moving rehomes it: w1 loses the section, w2 gains it, no duplicate.
        self.assertNotIn("inbox", report["after"]["w1"])
        self.assertIn("inbox", report["after"]["w2"])
        self.assertTrue(report["inboxVisible"])

    @unittest.skipUnless(NODE, "node is required to render the pull strip")
    def test_pull_strip_renders_grab_targets_that_ignore_clicks(self):
        prelude = ("const __store = {};\n"
                   "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                   " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
                   "function saveDock() {}\n"
                   "function applyDock() {}\n"
                   "function loadArtifacts() {}\n"
                   "function loadMetrics() {}\n"
                   "const assignments = [];\n"
                   "function assignPanel(id, ws) { assignments.push([id, ws]); }\n"
                   "const chosen = [];\n"
                   "function selectDockPanel(id) { chosen.push(id); }\n"
                   "const box = { innerHTML: 'stale', hidden: false, children: [],\n"
                   "  appendChild(child) { this.children.push(child); } };\n"
                   "const made = [];\n"
                   "globalThis.document = {\n"
                   "  querySelector: (sel) => ({ dataset: { name: 'name:' + sel } }),\n"
                   "  createElement: (tag) => { const el = { tag, attrs: {}, dataset: {},\n"
                   "    textContent: '', listeners: {},\n"
                   "    setAttribute(k, v) { this.attrs[k] = v; },\n"
                   "    addEventListener(t, fn) { this.listeners[t] = fn; } };\n"
                   "    made.push(el); return el; } };\n"
                   "function $(sel) { return sel === '#dock-pull' ? box : null; }\n")
        body = (
            "loadDock();\n"
            "renderPullTabs();\n"
            "const first = box.children[0];\n"
            "const dragStart = first.listeners.dragstart;\n"
            "const dt = { setData(k, v) { this.type = k; this.value = v; } };\n"
            "dragStart({ dataTransfer: dt });\n"
            "const drag = { id: dockDragId, chip: chipDragId, plain: dt.value,\n"
            "  dragged: first.attrs['aria-grabbed'] };\n"
            "dockDragId = null; chipDragId = null; chipDragEl = null;\n"
            "first.listeners.keydown({ key: 'Enter', preventDefault() {} });\n"
            "console.log(JSON.stringify({\n"
            "  hidden: box.hidden, count: box.children.length,\n"
            "  panels: PANELS.slice(),\n"
            "  ids: box.children.map((el) => el.dataset.panel),\n"
            "  tags: box.children.map((el) => el.tag).filter((t) => t !== 'button'),\n"
            "  names: box.children.map((el) => el.textContent),\n"
            "  classes: box.children.map((el) => el.className),\n"
            "  titles: box.children.map((el) => el.attrs['aria-label']),\n"
            "  draggable: box.children.map((el) => el.draggable),\n"
            "  listeners: box.children.map((el) => Object.keys(el.listeners)),\n"
            "  assignments, chosen, drag, made: made.length,\n"
            "}));\n"
        )
        report = json.loads(self._dock_js(
            "const PANELS =", "// --8<-- end dock-order", prelude,
            self._block("function renderPullTabs", "function renderDock") +
            body))
        self.assertFalse(report["hidden"])
        # The menu is dock order minus every section already painted on the
        # active workspace. A fresh dock boxes workspace 1's panels and homes
        # Send work there, so exactly the off-workspace panels plus the
        # unboxed Logs are offered (2026-11-29: no already-visible sections).
        painted_here = ["follow", "result", "active", "inbox", "outbox", "notes"]
        self.assertEqual(report["ids"],
                         [p for p in report["panels"] if p not in painted_here])
        self.assertEqual(report["ids"][:2], ["agents", "queue"])
        self.assertIn("logs", report["ids"])
        self.assertNotIn("compose", report["ids"])
        self.assertEqual(report["count"], len(report["names"]))
        self.assertGreater(report["count"], 0)
        self.assertEqual(report["tags"], [])
        self.assertTrue(all(n.startswith("name:") for n in report["names"]))
        self.assertTrue(all(c == "pull-tab" for c in report["classes"]))
        self.assertTrue(all(t.startswith("Drag ") for t in report["titles"]))
        self.assertTrue(all("a box" in t for t in report["titles"]))
        # Every chip is a grab target: drag resolves the panel, Enter/Space
        # keeps the keyboard path, and a pointer click is not a control at all
        # (the human report was "add buttons must not do anything on click").
        self.assertTrue(all(report["draggable"]))
        self.assertTrue(all("dragstart" in ls for ls in report["listeners"]))
        self.assertTrue(all("click" not in ls for ls in report["listeners"]))
        self.assertTrue(all("keydown" in ls for ls in report["listeners"]))
        self.assertEqual(report["assignments"], [])
        # Send work paints on workspace 1 in this fresh dock, so it is not
        # offered; the chips stay dock order, making Agents first. Enter has
        # always been the keyboard placement path.
        self.assertEqual(report["chosen"], ["agents"])
        # The drag carries the panel id and nothing else has been written.
        self.assertEqual(report["drag"]["id"], "agents")
        self.assertEqual(report["drag"]["chip"], "agents")
        self.assertEqual(report["drag"]["plain"], "agents")
        self.assertEqual(report["drag"]["dragged"], "true")

    @unittest.skipUnless(NODE, "node is required to render the pull strip")
    def test_add_panel_menu_omits_panels_already_on_the_workspace(self):
        # Human 2026-11-29: "add panel menu should not show already visible
        # panels". The menu is the not-painted set: a boxed panel on the
        # active workspace is absent, a hidden one returns as a chip, and a
        # workspace holding every panel gets an explanatory note instead of an
        # empty menu.
        prelude = ("const __store = {};\n"
                   "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                   " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
                   "function saveDock() {}\n"
                   "function applyDock() {}\n"
                   "function loadArtifacts() {}\n"
                   "function loadMetrics() {}\n"
                   "function selectDockPanel(id) {}\n"
                   "const pull = { innerHTML: 'stale', hidden: true, children: [],\n"
                   "  appendChild(child) { this.children.push(child); } };\n"
                   "globalThis.document = { querySelector: () => null,\n"
                   "  createElement: (tag) => ({ tag, attrs: {}, dataset: {},\n"
                   "    textContent: '', listeners: {},\n"
                   "    setAttribute(k, v) { this.attrs[k] = v; },\n"
                   "    addEventListener(t, fn) { this.listeners[t] = fn; } }) };\n"
                   "function $(sel) { return sel === '#dock-pull' ? pull : null; }\n")
        body = (
            "loadDock();\n"
            "const ids = () => pull.children.map((el) => el.dataset.panel)\n"
            "  .filter(Boolean);\n"
            "const render = () => { pull.children = []; renderPullTabs(); };\n"
            "render();\n"
            "const fresh = ids();\n"
            "const paintedFresh = ['follow', 'result', 'active', 'inbox', 'outbox',\n"
            "  'notes'];\n"
            "dock.hidden.inbox = true;\n"
            "render();\n"
            "const hiddenOne = ids();\n"
            "delete dock.hidden.inbox;\n"
            "PANELS.forEach((id) => { dock.placement[id] = 'w1';\n"
            "  dock.boxParent[id] = 'box1'; });\n"
            "render();\n"
            "const full = { ids: ids(), tags: pull.children.map((el) => el.tag),\n"
            "  classes: pull.children.map((el) => el.className),\n"
            "  text: pull.children.map((el) => el.textContent) };\n"
            "console.log(JSON.stringify({ panels: PANELS.slice(), fresh, paintedFresh,\n"
            "  hiddenOne, full }));\n"
        )
        report = json.loads(self._dock_js(
            "const PANELS =", "// --8<-- end dock-order", prelude,
            self._block("function renderPullTabs", "function renderDock") + body))
        # Nothing already painted here is offered again.
        self.assertEqual(report["fresh"],
                         [p for p in report["panels"]
                          if p not in report["paintedFresh"]])
        # A hidden panel is still reachable - through the menu, not a chip
        # standing beside it.
        self.assertIn("inbox", report["hiddenOne"])
        self.assertNotIn("follow", report["hiddenOne"])
        # Every panel on this workspace: no chips, one explanatory note.
        self.assertEqual(report["full"]["ids"], [])
        self.assertEqual(report["full"]["tags"], ["span"])
        self.assertEqual(report["full"]["classes"], ["pull-empty"])
        self.assertEqual(report["full"]["text"],
                         ["Every panel is on this workspace"])

    @unittest.skipUnless(NODE, "node is required to render the pull strip")
    def test_add_panel_menu_offers_send_work_beyond_its_home_workspace(self):
        # Human 2026-11-29: workspaces 2-4 never offered Send work in the Add
        # Panel menu. It is a section like any other, so the menu offers it
        # whatever it does not paint; selecting it moves the one composer
        # (never a second copy) and the 1-workspace cap holds; a hidden Send
        # work is a menu chip too, never a standalone header control
        # (2026-12-03 human report).
        prelude = ("const __store = {};\n"
                   "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
                   " setItem: (k, v) => { __store[k] = String(v); },"
                   " removeItem: (k) => { delete __store[k]; } };\n"
                   "function saveDock() {}\n"
                   "function applyDock() {}\n"
                   "function loadArtifacts() {}\n"
                   "function loadMetrics() {}\n"
                   "function loadWorkspacePanels() {}\n"
                   "function markDockSelection() {}\n"
                   "const mobileShell = { on: false };\n"
                   + self._block("function assignPanel", "function applyFollowWidth") +
                   self._block("function selectDockPanel", "function workspaceSummary") +
                   "const pull = { innerHTML: 'stale', hidden: true, children: [],\n"
                   "  appendChild(child) { this.children.push(child); } };\n"
                   "globalThis.document = { querySelector: () => null,\n"
                   "  createElement: (tag) => ({ tag, attrs: {}, dataset: {},\n"
                   "    textContent: '', listeners: {},\n"
                   "    setAttribute(k, v) { this.attrs[k] = v; },\n"
                   "    addEventListener(t, fn) { this.listeners[t] = fn; } }) };\n"
                   "function $(sel) { return sel === '#dock-pull' ? pull : null; }\n")
        body = (
            "loadDock();\n"
            "const ids = () => pull.children.map((el) => el.dataset.panel)"
            ".filter(Boolean);\n"
            "const render = () => { pull.children = []; renderPullTabs(); };\n"
            "render();\n"
            "const fresh = { ws: dock.workspace, ids: ids(),\n"
            "  paints: panelPaintsHere(COMPOSE), home: panelWorkspace(COMPOSE) };\n"
            "const offered = {};\n"
            "WORKSPACES.slice(1).forEach((ws) => { dock.workspace = ws; render();\n"
            "  offered[ws] = ids().indexOf('compose') >= 0; });\n"
            "dock.workspace = 'w2'; render();\n"
            "const before = { home: panelWorkspace(COMPOSE),\n"
            "  paints: panelPaintsHere(COMPOSE) };\n"
            "selectDockPanel('compose');\n"
            "const moved = { home: panelWorkspace(COMPOSE),\n"
            "  boxed: boxForPanel(COMPOSE), hidden: !!dock.hidden[COMPOSE],\n"
            "  hiddenWs: WORKSPACES.filter((ws) => dock.hiddenWs[ws][COMPOSE]),\n"
            "  homes: Object.keys(dock.placement)"
            ".filter((id) => dock.placement[id] === 'w2') };\n"
            "render();\n"
            "const after = { ids: ids(), paints: panelPaintsHere(COMPOSE) };\n"
            "dock.workspace = 'w1'; render();\n"
            "const away = { ids: ids(), paints: panelPaintsHere(COMPOSE) };\n"
            "dock.workspace = 'w2'; dock.hidden.compose = true; render();\n"
            "const hiddenHere = ids().indexOf('compose') >= 0;\n"
            "console.log(JSON.stringify({ fresh, offered, before, moved, after,\n"
            "  away, hiddenHere }));\n"
        )
        report = json.loads(self._dock_js(
            "const PANELS =", "// --8<-- end dock-order", prelude,
            self._block("function renderPullTabs", "function renderDock") + body))
        # A fresh dock homes Send work on workspace 1, so it paints there and
        # the menu does not offer it again.
        self.assertEqual(report["fresh"]["ws"], "w1")
        self.assertTrue(report["fresh"]["paints"])
        self.assertNotIn("compose", report["fresh"]["ids"])
        # Workspaces 2, 3 and 4 all offer it: the special case is gone.
        self.assertEqual(report["offered"], {"w2": True, "w3": True, "w4": True})
        self.assertEqual(report["before"], {"home": "w1", "paints": False})
        # Selecting the chip moves the single composer to this workspace,
        # unboxed on its own dock slot, with no hide flag left behind.
        self.assertEqual(report["moved"]["home"], "w2")
        self.assertIsNone(report["moved"]["boxed"])
        self.assertFalse(report["moved"]["hidden"])
        self.assertEqual(report["moved"]["hiddenWs"], [])
        self.assertIn("compose", report["moved"]["homes"])
        # Painted here now, so the menu drops it here ...
        self.assertNotIn("compose", report["after"]["ids"])
        self.assertTrue(report["after"]["paints"])
        # ... and offers it again on the workspace it left: one home, no clone.
        self.assertIn("compose", report["away"]["ids"])
        self.assertFalse(report["away"]["paints"])
        # Hidden Send work is an Add Panel menu chip, the same as any panel:
        # no second control stands outside the menu (2026-12-03).
        self.assertTrue(report["hiddenHere"])

    def test_add_box_button_and_mobile_gate_are_untouched(self):
        # Human 2026-11-29: leave the +Box control alone. The mobile gate (>900
        # px hides the desktop selector) is unchanged too: the swipe tabs stay
        # the only selector there.
        header = self._block("<header>", "</header>")
        self.assertIn('id="dock-add-box"', header)
        self.assertIn(">+ Box</button>", header)
        self.assertIn("function addBox(", self.html)
        gate = re.search(
            r"@media \(max-width: 900px\), \(pointer: coarse\) and "
            r"\(max-width: 1024px\) \{[^@]*?"
            r"#dock-workspaces, #dock-pull, #dock-add-box \{ display: none; \}",
            self.html)
        self.assertIsNotNone(gate)
        self.assertIn("#dock-add, #dock-add-panel { display: none; }", self.html)

    def test_only_constant_chrome_is_outside_the_workspace_panels(self):
        left = self._block('<section id="left"', "</section>")
        for panel in PANELS:
            self.assertIn('data-panel="' + panel + '"', left)
        self.assertIn('data-panel="history"', left)
        self.assertIn('id="ws-empty"', left)
        for panel in PANELS:
            self.assertEqual(self.html.count('data-panel="' + panel + '"'), 1)
        self.assertEqual(self.html.count('data-panel="history"'), 1)
        # Send work stays outside #left so its draft and caret are never
        # rebuilt; the Following panel is a normal workspace panel now. One
        # node, so moving it between workspaces can never paint a second copy.
        self.assertNotIn('data-dock="compose"', left)
        self.assertEqual(self.html.count('data-dock="compose"'), 1)
        self.assertIn('id="follow-dock"', left)
        self.assertNotIn("data-panels=", self.html)
        self.assertNotIn("ws.panels", self.html)
        self.assertIn("function assignPanel", self.html)
        self.assertNotIn('className = "ph-ws"', self.html)
        init = self._block("function initDock", "// ---- answer a needs_input")
        self.assertNotIn("movePanelToWorkspace(dragged", init)
        self.assertIn('movePanelToWorkspace(id, "w" + e.key)', init)

    def _dock_js(self, start: str, end: str, prelude: str, body: str) -> str:
        js = prelude + self._block(start, end) + "\n" + body
        # Instant formatters live in the shared mbt block; include it whenever
        # an extracted slice calls fmtMBT without defining it.
        if "fmtMBT" in js and "function fmtMBT" not in js:
            js = self._block("// --8<-- mbt:pure", "// --8<-- end mbt:pure") + "\n" + js
        # formatDuration lives in the metrics slice; include it whenever an
        # extracted slice formats a duration without defining it.
        if "formatDuration" in js and "function formatDuration" not in js:
            js = self._block("// --8<-- metrics:pure",
                             "// --8<-- end metrics:pure") + "\n" + js
        # Feed the script on stdin: the extracted dock block now exceeds
        # Linux's per-argument limit (ARG_MAX), which made `node -e` raise
        # OSError "Argument list too long" instead of running the test.
        out = subprocess.run([NODE, "-"], input=js, capture_output=True,
                             text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    # ---- stale dock state heals on load; every tab has a + picker --------

    def test_workspace_tabs_have_no_add_panel_badge(self):
        header = self._block("<header>", "</header>")
        # The tab strip is only the four workspace icons: no + badge, no menu
        # markup and no menu JS left behind.
        self.assertEqual(header.count('class="ws-add"'), 0)
        self.assertNotIn("ws-add-menu", header)
        self.assertNotIn('aria-haspopup="menu"', header)
        for ws in ("w1", "w2", "w3", "w4"):
            self.assertNotIn('data-add-workspace="%s"' % ws, self.html)
            self.assertNotIn('id="ws-add-%s"' % ws, self.html)
        self.assertNotIn("function openAddMenu(wsId)", self.html)
        self.assertNotIn("function closeAddMenus", self.html)
        self.assertNotIn("function addablePanels", self.html)
        # Panels still reach a workspace: the pull strip uses the shared
        # single-home move and unhide path.
        self.assertIn("function showPanelOn(id, wsId)", self.html)
        self.assertIn("showPanelOn(id, dock.workspace);", self.html)

    # ---- tab title carries the queue summary ---------------------------

    def _queue_title(self, payload):
        block = self._block("// --8<-- queue-summary:pure", "// --8<-- end queue-summary")
        num_def = re.search(r"const num = \(value, floor\) => \{.*?\n\};", self.html, re.S).group(0)
        js = num_def + "\n" + block + "\nconsole.log(queueTitle(JSON.parse(process.argv[1])));"
        out = subprocess.run([NODE, "-e", js, json.dumps(payload)],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.rstrip("\n")

    def test_static_title_is_agent_supervisor_before_data(self):
        m = re.search(r"<title>(.*?)</title>", self.html, re.S)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1).strip(), "Agent Supervisor")
        self.assertNotIn("agents / supervisor", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the title builder")
    def test_tab_title_shows_mixed_queue_summary(self):
        title = self._queue_title({
            "capacity": 6,
            "agents": [
                {"name": "ops", "queued": 2, "running": 1},
                {"name": "pm", "queued": 1, "running": 1, "needs_input": 1},
            ],
        })
        # Capacity is agent slots, not a task count: it must not appear even
        # when the payload carries it.
        self.assertEqual(
            title,
            "Agent Supervisor - 3 queued \u00b7 2 running \u00b7 1 needs input",
        )
        self.assertNotIn("cap", title)
        self.assertNotIn("  ", title)
        self.assertFalse(title.endswith(("\u00b7", "-", " ")))

    @unittest.skipUnless(NODE, "node is required to exercise the title builder")
    def test_tab_title_drops_zero_and_absent_parts(self):
        for payload in ({}, {"capacity": 0, "agents": []},
                        {"agents": [{"name": "a", "queued": 0, "running": 0,
                                     "needs_input": 0}]}):
            self.assertEqual(self._queue_title(payload), "Agent Supervisor")
        self.assertEqual(self._queue_title({"agents": [{"name": "a", "queued": 3}]}),
                         "Agent Supervisor - 3 queued")
        self.assertEqual(self._queue_title({"agents": [{"name": "a", "running": 2}]}),
                         "Agent Supervisor - 2 running")
        self.assertEqual(self._queue_title({"capacity": 4, "agents": [{"name": "a", "running": 2}]}),
                         "Agent Supervisor - 2 running")

    @unittest.skipUnless(NODE, "node is required to exercise the title builder")
    def test_tab_title_coerces_values_and_stays_text(self):
        title = self._queue_title({
            "capacity": "<script>alert(1)</script>",
            "agents": [{"name": "<img>", "queued": "<b>9</b>", "needs_input": "1"}],
        })
        self.assertEqual(title, "Agent Supervisor - 1 needs input")
        self.assertNotIn("<", title)
        self.assertIn("document.title = queueTitle(data)", self.html)
        self.assertNotIn("innerHTML", self._block("function queueTitle", "// --8<-- end queue-summary"))

    def test_title_uses_the_one_queue_data_path(self):
        self.assertEqual(self.html.count('api("/api/queue?limit=100")'), 1)
        self.assertEqual(self.html.count("document.title ="), 2)
        panel = self._block("function renderQueue", "async function loadQueue")
        self.assertIn("const counts = queueCounts(raw);", panel)
        self.assertIn("document.title = queueTitle(data)", panel)
        load = self._block("async function loadQueue", "// Self-improvement panel")
        self.assertIn("renderQueue(queueFromOverview(state.overview))", load)
        self.assertIn('document.title = "Agent Supervisor"', load)


    # ---- batch 2026-11-21: compact queue, docked composer, history, statuses ----

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_idle_agents_are_not_rendered_and_panel_says_queue_is_empty(self):
        # Every group has zero queued rows: no header, no empty container, no
        # 0-count chip, just one panel-level message.
        body = (
            "renderQueue({ agents: [\n"
            "  { name: \"alpha\", role: \"Alpha role\", queued: 0, running: 0,\n"
            "    needs_input: 0, user_review: 0, dead: 0, items: [] },\n"
            "  { name: \"idle\", role: \"Idle role\", queued: 0, running: 0, items: [] }\n"
            "]});\n"
            "console.log(JSON.stringify({\n"
            "  cards: nodes[\"#queue\"].querySelectorAll(\".q-agent\").length,\n"
            "  text: flatten(nodes[\"#queue\"], []).map((n) => n.text),\n"
            "  html: nodes[\"#queue\"].innerHTML\n"
            "}));\n"
        )
        report = json.loads(self._render_queue_js(body))
        self.assertEqual(report["cards"], 0)
        self.assertNotIn("alpha", report["text"])
        self.assertNotIn("idle", report["text"])
        self.assertNotIn("0 queued", report["text"])
        # One message and nothing else: no bare heading, separator or spacer.
        self.assertEqual(report["html"], '<div class="q-empty">Queue is empty</div>')

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_zero_queued_group_is_hidden_while_busy_groups_keep_todays_shape(self):
        body = (
            "const items = [{ id: \"m1\", subject: \"do it\", state: \"queued\",\n"
            "  created_at: \"2026-11-21T00:00:00Z\" }];\n"
            "renderQueue({ agents: [\n"
            "  { name: \"alpha\", queued: 2, running: 0, items },\n"
            "  { name: \"idle\", queued: 0, running: 0, items: [] },\n"
            "  { name: \"busy\", queued: 0, running: 1, items: [] }\n"
            "]});\n"
            "const cards = nodes[\"#queue\"].querySelectorAll(\".q-agent\");\n"
            "console.log(JSON.stringify({\n"
            "  names: cards.map((n) => n.dataset.agent),\n"
            "  texts: flatten(nodes[\"#queue\"], []).map((n) => n.text),\n"
            "  chips: cards.map((n) => n.querySelectorAll(\".q-count\").map((c) => c.textContent)),\n"
            "  toggles: nodes[\"#queue\"].querySelectorAll(\".q-toggle\").length,\n"
            "  headKids: cards.map((n) => n.children[0].children.map((c) => c.className)),\n"
            "  toggleKids: cards.map((n) => n.children[0].children[0].children.map((c) => c.className)),\n"
            "  arrows: nodes[\"#queue\"].querySelectorAll(\".q-up\").length +\n"
            "    nodes[\"#queue\"].querySelectorAll(\".q-down\").length +\n"
            "    nodes[\"#queue\"].querySelectorAll(\".q-tool\").length\n"
            "}));\n"
        )
        report = json.loads(self._render_queue_js(body))
        # Only the idle group disappears; queued and running groups stay.
        self.assertEqual(report["names"], ["alpha", "busy"])
        self.assertNotIn("idle", report["texts"])
        self.assertNotIn("Queue is empty", report["texts"])
        # Counts, rows and the card controls are exactly as before.
        self.assertIn("2 queued", report["texts"])
        self.assertIn("do it", report["texts"])
        self.assertIn("1 running", report["texts"])
        self.assertEqual(report["chips"], [["2 queued"], ["1 running", "0 queued"]])
        self.assertEqual(report["toggles"], 2)
        # Header rows show chevron + agent name + counts only: no role label,
        # and no up/down arrow controls.
        self.assertEqual(report["headKids"], [["q-toggle", "q-counts"],
                                             ["q-toggle", "q-counts"]])
        self.assertEqual(report["toggleKids"], [["q-chev", "q-name"],
                                                ["q-chev", "q-name"]])
        self.assertEqual(report["arrows"], 0)

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_hidden_group_returns_on_the_next_render(self):
        # The existing poll re-renders from a fresh payload; no reload needed.
        body = (
            "const idle = [{ name: \"alpha\", queued: 0, running: 0, items: [] }];\n"
            "renderQueue({ agents: idle });\n"
            "const before = nodes[\"#queue\"].innerHTML;\n"
            "renderQueue({ agents: [{ name: \"alpha\", queued: 1, running: 0, items: [\n"
            "  { id: \"m1\", subject: \"new work\", state: \"queued\",\n"
            "    created_at: \"2026-11-21T00:00:00Z\" }] }] });\n"
            "const back = nodes[\"#queue\"].querySelectorAll(\".q-agent\")\n"
            "  .map((n) => n.dataset.agent);\n"
            "renderQueue({ agents: idle });\n"
            "console.log(JSON.stringify({ before, back, after: nodes[\"#queue\"].innerHTML }));\n"
        )
        report = json.loads(self._render_queue_js(body))
        self.assertEqual(report["before"], '<div class="q-empty">Queue is empty</div>')
        self.assertEqual(report["back"], ["alpha"])
        self.assertEqual(report["after"], '<div class="q-empty">Queue is empty</div>')

    def test_queue_visibility_reuses_the_payload_counts(self):
        summary = self._block("// --8<-- queue-summary:pure", "// --8<-- end queue-summary")
        self.assertIn("function queueAgentHasWork(agent)", summary)
        render = self._block("function renderQueue", "async function loadQueue")
        # One count path and a render-time filter: nothing new is counted and
        # the full payload stays in state for totals and the review section.
        self.assertIn("const counts = queueCounts(raw);", render)
        self.assertIn(".filter(queueAgentHasWork)", render)
        self.assertIn("state.queueRaw = data;", render)
        self.assertIn('queuePrefs.order).filter(queueAgentHasWork)', render)

    def _render_queue_js(self, body: str, source: str | None = None) -> str:
        text = self.html if source is None else source

        def block(start_marker: str, end_marker: str) -> str:
            start = text.index(start_marker)
            return text[start:text.index(end_marker, start)]

        num_match = re.search(r"const num = \(value, floor\) => \{.*?\n\};", text, re.S)
        if num_match is None:
            # Split panel modules share panel-core.js's num helper.
            num_match = re.search(r"const num = \(value, floor\) => \{.*?\n\};", self.html, re.S)
        num_def = num_match.group(0)
        summary = block("// --8<-- queue-summary:pure", "// --8<-- end queue-summary")
        order = block("// --8<-- queue-order:pure", "// --8<-- end queue-order")
        age = block("// --8<-- queue-age:pure", "// --8<-- end queue-age")
        order_run = block("// --8<-- queue-run-order:pure", "// --8<-- end queue-run-order")
        render = block("function renderQueue", "async function loadQueue")
        # Expand/collapse and drop reorder redraw through queueRedraw, so the
        # harness needs the card lookup, focus fallback and toggles too.
        card = block("function queueCard(name)", "function queueNames")
        funcs = block("function queueNames", "let queueDragName")
        prelude = (
            num_def + "\n" + summary + "\n" + order + "\n" + age + "\n" + order_run + "\n" + card + "\n" + funcs + "\n"
            "const queuePrefs = { order: [], collapsed: {} };\n"
            "function saveQueuePrefs() {}\n"
            "let focused = null;\n"
            "const hasClass = (n, c) => (\" \" + (n.className || \"\") + \" \").indexOf(\" \" + c + \" \") >= 0;\n"
            "function walk(n, fn) { fn(n); (n.children || []).forEach((c) => walk(c, fn)); }\n"
            "function findClass(root, sel) {\n"
            "  const cls = sel.replace(/^\\./, \"\"); let hit = null;\n"
            "  walk(root, (n) => { if (!hit && hasClass(n, cls)) hit = n; });\n"
            "  return hit;\n"
            "}\n"
            "function makeEl(tag) {\n"
            "  return { tag, className: \"\", textContent: \"\", style: {}, children: [],\n"
            "    dataset: {}, attrs: {}, disabled: false, draggable: false,\n"
            "    _html: \"\",\n"
            "    classList: { add() {}, remove() {} },\n"
            "    setAttribute(k, v) { this.attrs[k] = String(v); },\n"
            "    addEventListener() {},\n"
            "    querySelector(sel) { return findClass(this, sel); },\n"
            "    querySelectorAll(sel) {\n"
            "      const out = []; walk(this, (n) => { if (hasClass(n, sel.replace(/^\\./, \"\"))) out.push(n); });\n"
            "      return out;\n"
            "    },\n"
            "    focus() { focused = this; },\n"
            "    set innerHTML(v) { this._html = v; if (v === \"\") this.children = []; },\n"
            "    get innerHTML() { return this._html; },\n"
            "    append(...els) { this.children.push(...els.map(toNode)); },\n"
            "    appendChild(el) { this.children.push(toNode(el)); } };\n"
            "}\n"
            "const toNode = (el) => typeof el === \"string\" ? { className: \"\", textContent: el, children: [] } : el;\n"
            "const nodes = {};\n"
            "const document = { title: \"\", createElement: (tag) => makeEl(tag) };\n"
            "const $ = (sel) => (nodes[sel] = nodes[sel] || makeEl(\"div\"));\n"
            "const state = {};\n"
            "function openMessage() {}\n"
            "function reviewDoneButton() { return makeEl(\"button\"); }\n"
            "const ago = () => \"1m\";\n"
            "function stampAgo(el, iso, suffix) {\n"
            "  el.textContent = (iso ? ago(iso) : \"\") + (suffix || \"\");\n"
            "  return el;\n"
            "}\n"
            "function qcount(n, cls, label) {\n"
            "  const el = document.createElement(\"span\");\n"
            "  el.className = \"q-count \" + cls; el.textContent = n + \" \" + label;\n"
            "  return el;\n"
            "}\n"
            "function reviewRows() { return []; }\n"
            "function flatten(el, out) {\n"
            "  out.push({ cls: el.className, text: el.textContent, attrs: el.attrs || {} });\n"
            "  (el.children || []).forEach((c) => flatten(c, out));\n"
            "  return out;\n"
            "}\n"
        )
        out = subprocess.run([NODE, "-e", prelude + "\n" + render + "\n" + body],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_queue_renders_every_item_without_a_four_item_cap(self):
        body = (
            "const items = [];\n"
            "for (let i = 1; i <= 8; i += 1) items.push({\n"
            "  id: \"m\" + i, subject: \"task \" + i, state: \"queued\",\n"
            "  created_at: \"2026-11-21T00:00:00Z\" });\n"
            "renderQueue({ agents: [{ name: \"busy\", queued: 8, running: 0, items }] });\n"
            "const open = flatten(nodes[\"#queue\"], []).map((n) => n.text);\n"
            "const rows = nodes[\"#queue\"].querySelectorAll(\".q-item\").length;\n"
            "const more = findClass(nodes[\"#queue\"], \"q-more\");\n"
            "queuePrefs.collapsed = { busy: true };\n"
            "renderQueue({ agents: [{ name: \"busy\", queued: 12, running: 0, items }] });\n"
            "const residual = (() => { let hit = null; walk(nodes[\"#queue\"], (n) => { if (!hit && hasClass(n, \"q-residual\")) hit = n; }); return hit; })();\n"
            "const collapsed = flatten(nodes[\"#queue\"], []);\n"
            "const toggles = collapsed.filter((n) => n.cls === \"q-toggle\");\n"
            "renderQueue({ agents: [{ name: \"idle\", queued: 0, running: 0, items: [] }] });\n"
            "const idleCards = nodes[\"#queue\"].querySelectorAll(\".q-agent\").length;\n"
            "const idleEmpty = nodes[\"#queue\"].innerHTML;\n"
            "console.log(JSON.stringify({ open, rows, more: !!more, residual: residual ? residual.textContent : null, collapsed, toggles, idleCards, idleEmpty }));\n"
        )
        report = json.loads(self._render_queue_js(body))
        # Every returned row is rendered (8, never the old 4-row slice).
        self.assertEqual(report["rows"], 8)
        self.assertIn("task 8", report["open"])
        # The old "+N more" gate is gone; a residual note appears only when
        # the server's queued count exceeds what the API returned (here 12 vs 8).
        self.assertFalse(report["more"])
        self.assertIn("+4 more queued", report["residual"])
        self.assertIn("100", report["residual"])
        # A collapsed section shows the existing count badges only: the old
        # "N items" chip is gone, and no agent role label rides the toggle.
        self.assertFalse([n for n in report["collapsed"] if "q-items" in n["cls"]])
        self.assertFalse([n for n in report["collapsed"] if "q-role" in n["cls"]])
        self.assertIn("12 queued", [n["text"] for n in report["collapsed"]])
        self.assertNotIn("12 items", [n["text"] for n in report["collapsed"]])
        self.assertNotIn("4 items", [n["text"] for n in report["collapsed"]])
        # The collapsed (disabled) toggle keeps aria-expanded; an idle group is
        # not rendered at all, so it contributes no card and no toggle.
        self.assertEqual([t["attrs"].get("aria-expanded") for t in report["toggles"]], ["false"])
        self.assertEqual(report["idleCards"], 0)
        self.assertEqual(report["idleEmpty"], '<div class="q-empty">Queue is empty</div>')

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_queue_rows_render_in_run_order_and_priority_labels_are_plain(self):
        body = (
            "const items = [\n"
            "  { id: \"low1\", subject: \"low old\", state: \"queued\", priority: \"low\", created_at: \"2026-11-21T00:00:00Z\" },\n"
            "  { id: \"norm1\", subject: \"normal old\", state: \"queued\", priority: \"normal\", created_at: \"2026-11-21T00:01:00Z\" },\n"
            "  { id: \"urg1\", subject: \"urgent\", state: \"queued\", priority: \"urgent\", created_at: \"2026-11-21T00:03:00Z\" },\n"
            "  { id: \"high1\", subject: \"high new\", state: \"queued\", priority: \"high\", created_at: \"2026-11-21T00:04:00Z\" },\n"
            "  { id: \"high2\", subject: \"high old\", state: \"queued\", priority: \"high\", created_at: \"2026-11-21T00:02:00Z\" },\n"
            "  { id: \"held1\", subject: \"held soon\", state: \"queued\", priority: \"urgent\", deferred: true, deferred_until: \"2027-01-01T05:00:00Z\", created_at: \"2026-11-20T00:00:00Z\" },\n"
            "  { id: \"held2\", subject: \"held later\", state: \"queued\", priority: \"urgent\", deferred: true, deferred_until: \"2027-01-01T06:00:00Z\", created_at: \"2026-11-20T00:00:00Z\" },\n"
            "  { id: \"rev1\", subject: \"review me\", state: \"user_review\", priority: \"high\", created_at: \"2026-11-20T00:00:00Z\" },\n"
            "  { id: \"run1\", subject: \"running now\", state: \"running\", priority: \"low\", created_at: \"2026-11-21T05:00:00Z\" }\n"
            "];\n"
            "renderQueue({ agents: [{ name: \"busy\", queued: 7, running: 1, items }] });\n"
            "const rows = nodes[\"#queue\"].querySelectorAll(\".q-item\");\n"
            "const order = rows.map((r) => r.children[0].textContent);\n"
            "const classes = rows.map((r) => r.className);\n"
            "const chips = rows.map((r) => (r.children[1].children.filter((c) => (c.className || \"\").indexOf(\"q-pri\") === 0) || []).map((c) => c.textContent));\n"
            "const metaText = rows.map((r) => r.children[1].children.map((c) => c.textContent).join(\" | \"));\n"
            "const badges = rows.map((r) => r.children[1].children.filter((c) => (c.className || \"\").indexOf(\"badge \") === 0).map((c) => ({ text: c.textContent, cls: c.className, title: c.title || \"\", label: (c.attrs || {})[\"aria-label\"] || \"\" })));\n"
            "console.log(JSON.stringify({ order, classes, chips, metaText, badges }));\n"
        )
        report = json.loads(self._render_queue_js(body))
        # A running row is pinned above queued work even with low priority and a
        # newer timestamp; queued rows keep priority/then-age order below it.
        self.assertEqual(report["order"], [
            "running now", "urgent", "high old", "high new", "normal old", "low old",
            "held soon", "held later", "review me"])
        # Priority chips are plain words; normal is quiet (no chip text).
        self.assertEqual(report["chips"], [["Low"], ["Urgent"], ["High"], ["High"], [], ["Low"], ["Urgent"], ["Urgent"], ["High"]])
        for text in report["metaText"]:
            self.assertNotIn("normal priority", text)
            self.assertNotIn(" priority", text)
        # The running row carries an explicit Running badge and tooltip.
        self.assertEqual(report["badges"][0][0]["text"], "Running")
        self.assertIn("running", report["badges"][0][0]["cls"])
        self.assertIn("pinned above queued work", report["badges"][0][0]["title"])
        self.assertIn("Running", report["badges"][0][0]["label"])
        # Running, runnable, deferred and non-queued rows are distinct classes.
        self.assertIn("q-running", report["classes"][0])
        self.assertNotIn("q-non-runnable", report["classes"][0])
        self.assertIn("q-runnable", report["classes"][1])
        self.assertIn("q-deferred", report["classes"][6])
        self.assertIn("q-non-runnable", report["classes"][8])
        self.assertNotIn("q-runnable", report["classes"][8])

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_queue_numeric_api_priorities_render_urgent_chip_and_sort_first(self):
        # GET /api/queue serializes priority as an integer (0 low .. 3 urgent),
        # so the renderer must read numbers exactly like name strings.
        body = (
            "const items = [\n"
            "  { id: \"low1\", subject: \"low old\", state: \"queued\", priority: 0, created_at: \"2026-11-21T00:00:00Z\" },\n"
            "  { id: \"norm1\", subject: \"normal old\", state: \"queued\", priority: 1, created_at: \"2026-11-21T00:01:00Z\" },\n"
            "  { id: \"high1\", subject: \"high mid\", state: \"queued\", priority: 2, created_at: \"2026-11-21T00:03:00Z\" },\n"
            "  { id: \"urg1\", subject: \"urgent new\", state: \"queued\", priority: 3, created_at: \"2026-11-21T00:05:00Z\" },\n"
            "  { id: \"run1\", subject: \"running now\", state: \"running\", priority: 1, created_at: \"2026-11-21T00:06:00Z\" }\n"
            "];\n"
            "renderQueue({ agents: [{ name: \"busy\", queued: 4, running: 1, items }] });\n"
            "const rows = nodes[\"#queue\"].querySelectorAll(\".q-item\");\n"
            "const order = rows.map((r) => r.children[0].textContent);\n"
            "const chips = rows.map((r) => r.children[1].children\n"
            "  .filter((c) => (c.className || \"\").indexOf(\"q-pri\") === 0)\n"
            "  .map((c) => ({ text: c.textContent, cls: c.className })));\n"
            "const keys = [0, 1, 2, 3, \"0\", \"3\", \"Urgent\", \"low\", null, undefined, 9, \"bogus\"]\n"
            "  .map((v) => queuePriorityKey(v));\n"
            "console.log(JSON.stringify({ order, chips, keys }));\n"
        )
        expected_keys = [
            "low", "normal", "high", "urgent", "low", "urgent", "urgent", "low",
            "normal", "normal", "normal", "normal",
        ]
        sources = {
            "legacy": self.html,
            "panel-queue.js": PANEL_QUEUE.read_text(encoding="utf-8"),
        }
        for label, source in sources.items():
            with self.subTest(source=label):
                report = json.loads(self._render_queue_js(body, source))
                self.assertEqual(report["order"], [
                    "running now", "urgent new", "high mid", "normal old", "low old"])
                self.assertEqual(report["chips"], [
                    [], [{"text": "Urgent", "cls": "q-pri urgent"}],
                    [{"text": "High", "cls": "q-pri high"}], [],
                    [{"text": "Low", "cls": "q-pri low"}]])
                self.assertEqual(report["keys"], expected_keys)

    def test_queue_legend_is_left_bar_only_and_send_priority_shares_chip_tokens(self):
        # The queue legend carries the three left-bar swatches and their plain
        # labels only: no Priority chips, no titles, no colour words.
        queue_head = self._block('id="queue-panel"', 'id="queue" class')
        legend = queue_head[queue_head.index('id="queue-legend"'):]
        legend = legend[:legend.index("</div>")]
        for text in ("running", "ready", "deferred"):
            self.assertIn(">" + text + "<", legend)
        for text in ("Priority", "Urgent", "High", "Low", "no chip = Normal",
                     "Left bar", "(blue)", "(green)", "(amber)", ">runnable<",
                     "q-pri", "q-legend-title", "q-legend-note"):
            self.assertNotIn(text, legend)
        self.assertEqual(legend.count("q-bar-swatch"), 3)
        for cls in ('class="q-bar-swatch running"',
                    'class="q-bar-swatch runnable"',
                    'class="q-bar-swatch deferred"'):
            self.assertIn(cls, legend)
        normalized = re.sub(r"\s+", " ", self.html)
        for token in ("--pri-urgent: var(--bad)", "--pri-high: var(--warn)",
                      "--pri-low: var(--dim)", "--pri-normal: var(--fg)",
                      "--q-running-bar: var(--accent)",
                      "--q-runnable-bar: var(--ok)",
                      "--q-deferred-bar: var(--warn)"):
            self.assertEqual(self.html.count(token), 1, token)
        for rule in (
            ".q-pri.urgent { color: var(--pri-urgent); border-color: var(--pri-urgent); }",
            ".q-pri.high { color: var(--pri-high); border-color: var(--pri-high); }",
            ".q-pri.low { color: var(--pri-low); border-style: dashed; }",
            ".q-bar-swatch.running { background: var(--q-running-bar); }",
            ".q-bar-swatch.runnable { background: var(--q-runnable-bar); }",
            ".q-bar-swatch.deferred { background: var(--q-deferred-bar); }",
            ".q-item.q-running { border-left-color: var(--q-running-bar); }",
            ".q-item.q-runnable { border-left-color: var(--q-runnable-bar); }",
            ".q-item.q-deferred { border-left-color: var(--q-deferred-bar); }",
        ):
            self.assertIn(rule, normalized)
        # The send-work priority dropdown wears the same tones (Normal neutral).
        form = self._block('<form id="send">', "</form>")
        self.assertIn('id="send-priority"', form)
        self.assertIn('class="select-ctl priority-select"', form)
        for value, cls, label in (("normal", "prio-normal", "Normal"),
                                  ("high", "prio-high", "High"),
                                  ("urgent", "prio-urgent", "Urgent"),
                                  ("low", "prio-low", "Low")):
            option = re.search(r'<option[^>]*value="' + value + r'"[^>]*>[^<]*</option>', form)
            self.assertIsNotNone(option, value)
            self.assertIn('class="' + cls + '"', option.group(0))
            self.assertIn(">" + label + "<", option.group(0))
        for tone, token in (("normal", "--pri-normal"), ("high", "--pri-high"),
                            ("urgent", "--pri-urgent"), ("low", "--pri-low")):
            self.assertIn('.priority-select[data-priority="' + tone
                          + '"] { color: var(' + token + ");", normalized)
            self.assertIn(".priority-select option.prio-" + tone
                          + " { color: var(" + token + "); }", normalized)
        # The dropdown paints its current tone on load and on change.
        self.assertIn("function paintSendPriority(sel)", self.html)
        self.assertIn("initSendPriority();", self.html)
        self.assertIn("initSendPriority();", (Path(__file__).resolve().parents[1]
                      / "agentsctl" / "static" / "panel" / "panel-notes-mobile.js")
                      .read_text(encoding="utf-8"))

    @unittest.skipUnless(NODE, "node is required to exercise send priority tones")
    def test_send_priority_tone_paints_known_values_and_defaults_normal(self):
        block = self._block("// --8<-- send-priority:pure",
                            "// --8<-- end send-priority:pure")
        body = (
            "const sel = { value: '', dataset: {}, title: '' };\n"
            "const out = [];\n"
            "for (const value of ['', 'normal', 'high', 'URGENT', 'low', 'bogus']) {\n"
            "  sel.value = value;\n"
            "  out.push({ key: paintSendPriority(sel), p: sel.dataset.priority, title: sel.title });\n"
            "}\n"
            "console.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run([NODE, "-e", block + "\n" + body],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual([r["key"] for r in report],
                         ["normal", "normal", "high", "urgent", "low", "normal"])
        self.assertEqual([r["p"] for r in report],
                         ["normal", "normal", "high", "urgent", "low", "normal"])
        self.assertEqual(report[0]["title"], report[1]["title"])
        self.assertIn("default queue order", report[1]["title"])
        self.assertIn("runs first", report[3]["title"])
        self.assertIn("before normal", report[2]["title"])
        self.assertIn("after normal", report[4]["title"])

    @unittest.skipUnless(NODE, "node is required to exercise send priority tones")
    def test_send_priority_reset_repaints_normal_only_on_successful_send(self):
        block = self._block("// --8<-- send-priority:pure",
                            "// --8<-- end send-priority:pure")
        body = (
            "const sel = { value: 'urgent', dataset: { priority: 'urgent' },\n"
            "  title: 'Urgent priority: runs first' };\n"
            "const nullKey = resetSendPriority(null);\n"
            "const key = resetSendPriority(sel);\n"
            "console.log(JSON.stringify({ nullKey, key, value: sel.value,\n"
            "  p: sel.dataset.priority, title: sel.title }));\n"
        )
        proc = subprocess.run([NODE, "-e", block + "\n" + body],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["nullKey"], "normal")
        self.assertEqual(report["key"], "normal")
        self.assertEqual(report["value"], "normal")
        self.assertEqual(report["p"], "normal")
        self.assertEqual(report["title"], "Normal priority: default queue order")
        # The successful submit path repaints right after the form reset; a
        # failed send returns through catch without touching the chosen tone.
        panel_dir = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "panel"
        views = (panel_dir / "panel-views.js").read_text(encoding="utf-8")
        for label, source in (("legacy", self.html), ("panel-views.js", views)):
            with self.subTest(source=label):
                start = source.index('$("#send").addEventListener("submit"')
                handler = source[start:source.index("// ---- Help:", start)]
                reset_at = handler.index("ev.target.reset();")
                repaint_at = handler.index(
                    'resetSendPriority(ev.target.querySelector("#send-priority"));',
                    reset_at)
                catch_at = handler.index("} catch (err) {")
                self.assertLess(repaint_at, catch_at)
                self.assertNotIn("SendPriority", handler[catch_at:])
        # The split send-project asset carries the same pure reset helper.
        split = (panel_dir / "panel-send-project.js").read_text(encoding="utf-8")
        self.assertIn("function resetSendPriority(sel) {", split)

    @unittest.skipUnless(NODE, "node is required to exercise the queue renderer")
    def test_queue_load_asks_for_the_100_item_cap(self):
        self.assertEqual(self.html.count('api("/api/queue?limit=100")'), 1)

    @unittest.skipUnless(NODE, "node is required to exercise queue reordering")
    def test_queue_expanded_entries_keep_reorder_math(self):
        body = (
            "const items = [];\n"
            "for (let i = 1; i <= 8; i += 1) items.push({\n"
            "  id: \"m\" + i, subject: \"task \" + i, state: \"queued\",\n"
            "  created_at: \"2026-11-21T00:00:00Z\" });\n"
            "const rows = [{ name: \"a\", queued: 8, running: 0, items },\n"
            "  { name: \"b\", queued: 2, running: 0, items: [] },\n"
            "  { name: \"c\", queued: 0, running: 1, items: [] }];\n"
            "state.queueExpanded = { a: true };\n"
            "renderQueue({ agents: rows });\n"
            "const tools = nodes[\"#queue\"].querySelectorAll(\".q-up\").length +\n"
            "  nodes[\"#queue\"].querySelectorAll(\".q-down\").length +\n"
            "  nodes[\"#queue\"].querySelectorAll(\".q-tool\").length;\n"
            "const draggable = nodes[\"#queue\"].querySelectorAll(\".q-head\").map((h) => h.draggable);\n"
            "const expandedItems = nodes[\"#queue\"].querySelectorAll(\".q-item\").length;\n"
            "dropQueueAgent(\"a\", \"c\");\n"
            "const down = queuePrefs.order.slice();\n"
            "dropQueueAgent(\"c\", \"b\");\n"
            "const up = queuePrefs.order.slice();\n"
            "console.log(JSON.stringify({ tools, draggable, expandedItems, down, up }));\n"
        )
        report = json.loads(self._render_queue_js(body))
        self.assertEqual(report["expandedItems"], 8)
        # No arrow controls remain; every card header stays drag-reorderable.
        self.assertEqual(report["tools"], 0)
        self.assertEqual(report["draggable"], [True, True, True])
        # Downward inserts after the target; upward inserts before it.
        self.assertEqual(report["down"], ["b", "c", "a"])
        self.assertEqual(report["up"], ["c", "b", "a"])

    def test_queue_focus_falls_back_to_toggle(self):
        redraw = self._block("function queueRedraw", "function queueNames")
        self.assertNotIn(".q-up", redraw)
        self.assertNotIn(".q-down", redraw)
        self.assertNotIn("QUEUE_FOCUS_FALLBACK", redraw)
        self.assertIn('[focusClass, ".q-toggle"]', redraw)
        self.assertIn("!btn.disabled", redraw)

    # ---- queue groups: manual order and collapse ------------------------

    @unittest.skipUnless(NODE, "node is required to exercise queue ordering")
    def test_queue_order_is_manual_then_count_sorted(self):
        body = (
            "const rows = [\n"
            "  { name: \"ops\", queued: 0 }, { name: \"pm\", queued: 5 },\n"
            "  { name: \"frontend\", queued: 5 }, { name: \"docs\", queued: 9 }\n"
            "];\n"
            "const names = (list) => list.map((a) => a.name);\n"
            "console.log(JSON.stringify({\n"
            "  raw: queueOrderList([\" pm \", \"pm\", 3, \"\", null, \"ops\"]),\n"
            "  notArray: queueOrderList(\"pm\"),\n"
            "  auto: names(orderQueueAgents(rows, [])),\n"
            "  manual: names(orderQueueAgents(rows, [\"ops\", \"docs\"])),\n"
            "  stale: names(orderQueueAgents(rows, [\"gone\", \"frontend\"])),\n"
            "  moved: moveQueueName([\"a\", \"b\", \"c\"], \"b\", -1),\n"
            "  clamped: moveQueueName([\"a\", \"b\", \"c\"], \"a\", -1),\n"
            "  unknown: moveQueueName([\"a\", \"b\"], \"zzz\", 1)\n"
            "}));\n"
        )
        report = json.loads(self._dock_js(
            "// --8<-- queue-order:pure", "// --8<-- end queue-order", "", body))
        self.assertEqual(report["raw"], ["pm", "ops"])
        self.assertEqual(report["notArray"], [])
        self.assertEqual(report["auto"], ["docs", "frontend", "pm", "ops"])
        self.assertEqual(report["manual"], ["ops", "docs", "frontend", "pm"])
        self.assertEqual(report["stale"], ["frontend", "docs", "pm", "ops"])
        self.assertEqual(report["moved"], ["b", "a", "c"])
        self.assertEqual(report["clamped"], ["a", "b", "c"])
        self.assertEqual(report["unknown"], ["a", "b"])

    @unittest.skipUnless(NODE, "node is required to exercise queue collapse")
    def test_queue_collapse_only_trusts_explicit_true(self):
        body = (
            "const map = queueCollapsedMap({ ops: true, pm: false, x: \"true\", y: 1 });\n"
            "console.log(JSON.stringify({\n"
            "  map,\n"
            "  hit: queueIsCollapsed(map, \"ops\"),\n"
            "  miss: queueIsCollapsed(map, \"pm\"),\n"
            "  missing: queueIsCollapsed(null, \"ops\"),\n"
            "  badShape: queueCollapsedMap([\"ops\"])\n"
            "}));\n"
        )
        report = json.loads(self._dock_js(
            "// --8<-- queue-order:pure", "// --8<-- end queue-order", "", body))
        self.assertEqual(report["map"], {"ops": True})
        self.assertTrue(report["hit"])
        self.assertFalse(report["miss"])
        self.assertFalse(report["missing"])
        self.assertEqual(report["badShape"], {})

    def test_queue_layout_keys_and_controls_are_wired(self):
        order = self._block("// --8<-- queue-order:pure", "// --8<-- end queue-order")
        self.assertIn('const QUEUE_ORDER_KEY = "agents.queue-order.v1";', order)
        self.assertIn('const QUEUE_COLLAPSED_KEY = "agents.queue-collapsed.v1";', order)
        self.assertEqual(self.html.count('const DOCK_KEY = "agents.dock.v1";'), 1)
        render = self._block("function renderQueue", "async function loadQueue")
        # One normalisation path: the manual order is applied on every redraw.
        self.assertIn("orderQueueAgents(data.agents, queuePrefs.order)", render)
        self.assertIn('toggle.setAttribute("aria-expanded"', render)
        self.assertIn('toggle.setAttribute("aria-controls", bodyId)', render)
        self.assertIn('toggle.onclick = () => toggleQueueAgent(agentName);', render)
        self.assertIn('head.draggable = agents.length > 1;', render)
        self.assertIn('dropQueueAgent(queueDragName, agentName);', render)
        self.assertNotIn("q-tool", render)
        self.assertNotIn(".q-up", render)
        self.assertNotIn(".q-down", render)
        self.assertNotIn("reorderQueueAgent", self.html)
        self.assertNotIn("q-role", self.html)
        self.assertNotIn("q-items", self.html)
        self.assertIn('card.dataset.agent = agentName;', render)
        self.assertIn('localStorage.setItem(QUEUE_ORDER_KEY', self.html)
        self.assertIn('localStorage.setItem(QUEUE_COLLAPSED_KEY', self.html)
        self.assertLess(self.html.index("loadQueuePrefs();"),
                        self.html.index("loadOverview();\nensureTimeTicker"))
        self.assertIn("restoreSelection();", self.html)
        self.assertNotIn("innerHTML", order)

    @unittest.skipUnless(NODE, "node is required to exercise dock ordering")
    def test_dock_sequence_places_send_work_between_sections(self):
        prelude = (
            'const PANELS = ["agents", "queue", "backlog", "active", "inbox", "artifacts"];\n'
            'const dock = { order: PANELS.slice(), composeAt: 0 };\n'
        )
        body = (
            "const first = dockOrder();\n"
            "dock.composeAt = 2; const middle = dockOrder();\n"
            "dock.composeAt = 7; const last = dockOrder();\n"
            "console.log(JSON.stringify({ first, middle, last }));\n"
        )
        out = self._dock_js("function dockOrder", "function panelEl", prelude, body)
        report = json.loads(out)
        self.assertEqual(report["first"][0], "compose")
        self.assertEqual(report["middle"],
                         ["agents", "queue", "compose", "backlog", "active", "inbox",
                          "artifacts"])
        self.assertEqual(report["last"][-1], "compose")
        self.assertEqual(len(report["first"]), 7)

    @unittest.skipUnless(NODE, "node is required to exercise history trimming")
    def test_history_is_newest_first_and_pages_fifty_at_a_time(self):
        body = (
            "const rows = [\n"
            "  { id: \"old\", state: \"done\", completed_at: \"2026-11-19T01:00:00Z\" },\n"
            "  { id: \"new\", state: \"done\", completed_at: \"2026-11-21T01:00:00Z\" },\n"
            "  { id: \"mid\", state: \"done\", updated_at: \"2026-11-20T01:00:00Z\" },\n"
            "  { id: \"queued\", state: \"queued\", created_at: \"2026-11-22T01:00:00Z\" }\n"
            "];\n"
            "const ordered = historyItems(rows, HISTORY_CAP).map((m) => m.id);\n"
            "const many = Array.from({ length: 80 }, (_, i) => ({\n"
            "  id: \"m\" + i, state: \"done\",\n"
            "  completed_at: new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString() }));\n"
            "const capped = historyItems(many, HISTORY_CAP);\n"
            "const whole = historyItems(many, 0);\n"
            "console.log(JSON.stringify({ ordered, inbox: INBOX_CAP, cap: HISTORY_CAP,\n"
            "  len: capped.length, whole: whole.length, top: capped[0].id,\n"
            "  bottom: capped[capped.length - 1].id }));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        report = json.loads(out)
        self.assertEqual(report["ordered"], ["new", "mid", "old"])
        # History pages at 50; the inbox keeps its own 150-item budget.
        self.assertEqual(report["cap"], 50)
        self.assertEqual(report["inbox"], 150)
        self.assertEqual(report["len"], 50)
        self.assertEqual(report["whole"], 80)
        self.assertEqual(report["top"], "m79")
        self.assertEqual(report["bottom"], "m30")
        # Own empty state, textContent only, and the read-only browse route.
        self.assertIn('? "no completed items match these filters"', self.html)
        self.assertIn('empty.textContent = historyFiltered()', self.html)
        render = self._block("function renderHistory", "async function loadHistory")
        self.assertNotIn("innerHTML", render)
        self.assertIn("li.onclick = () => openMessage(m.id, { trigger: li });", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise history labels")
    def test_history_rows_lead_with_subject_and_keep_the_id_secondary(self):
        body = (
            "const rows = [\n"
            "  { id: \"msg_17952575597996a2c95\", state: \"done\", subject: \"agents ui history panel details\" },\n"
            "  { id: \"msg_2\", state: \"done\", subject: \"\" },\n"
            "  { id: \"msg_3\", state: \"done\" },\n"
            "  { id: \"msg_4\", state: \"done\", subject: \"   \" },\n"
            "  { id: \"msg_5\", state: \"done\", subject: \"Backlog triage\" }\n"
            "];\n"
            "console.log(JSON.stringify(rows.map((m) => {\n"
            "  return { label: historyLabel(m), id: historyId(m) };\n"
            "})));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        report = json.loads(out)
        # Subject is the primary label; the id is secondary and still carried.
        self.assertEqual(report[0], {"label": "agents ui history panel details",
                                     "id": "msg_17952575597996a2c95"})
        self.assertEqual(report[4], {"label": "Backlog triage", "id": "msg_5"})
        # Empty/undefined/whitespace subjects get an explicit placeholder, never
        # "undefined" and never a bare id as the label.
        for row in report[1:4]:
            self.assertEqual(row["label"], "(no subject)")
            self.assertTrue(row["id"].startswith("msg_"))
            self.assertNotIn("undefined", row["label"])
        # Structural: the row builder writes subject to .t and the id separately.
        render = self._block("function historyRow", "function renderHistory")
        self.assertIn("title.textContent = label;", render)
        self.assertNotIn('m.id + " "', render)
        self.assertIn('ref.className = "q-id";', render)
        self.assertIn("ref.textContent = id;", render)
        self.assertIn("li.title = label", render)
        self.assertIn(".q-meta .q-id", self.html)
        # A message row with a resolved run gets a run button that opens the
        # timeline without also opening the message row.
        self.assertIn("function historyRunId(", self.html)
        self.assertIn("const runId = historyRunId(m);", render)
        self.assertIn('run.className = "q-run";', render)
        self.assertIn('run.textContent = "run";', render)
        self.assertIn('run.setAttribute("data-run-id", runId);', render)
        self.assertIn("ev.stopPropagation();", render)
        self.assertIn("openRun(runId, { trigger: run });", render)
        self.assertIn(".q-meta .q-run", self.html)
        self.assertNotRegex(render, r"innerHTML\s*=")

    @unittest.skipUnless(NODE, "node is required to exercise history run ids")
    def test_history_run_id_helper_trims_and_ignores_missing(self):
        body = (
            "const rows = [{run_id: \" run_1 \"}, {run_id: \"\"}, {run_id: null},\n"
            "  {}, null];\n"
            "console.log(JSON.stringify(rows.map(historyRunId)));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        self.assertEqual(json.loads(out), ["run_1", "", "", "", ""])

    @unittest.skipUnless(NODE, "node is required to exercise history run time")
    def test_history_run_seconds_reads_additive_field_or_run_timing(self):
        body = (
            "const rows = [\n"
            "  { duration_seconds: 125 },\n"
            "  { duration_seconds: '90' },\n"
            "  { run_started_at: '2026-12-24T20:00:00Z',\n"
            "    run_ended_at: '2026-12-24T20:02:05Z' },\n"
            "  { run_id: 'run_2', runs: [\n"
            "    { id: 'run_1', started_at: '2026-12-24T20:00:00Z',\n"
            "      ended_at: '2026-12-24T20:05:00Z' },\n"
            "    { id: 'run_2', started_at: '2026-12-24T20:10:00Z',\n"
            "      ended_at: '2026-12-24T20:10:45Z' } ] },\n"
            "  { runs: [{ id: 'run_1', started_at: '2026-12-24T20:00:00Z',\n"
            "    ended_at: '2026-12-24T20:01:30Z' }] },\n"
            "  { run_id: 'run_x', runs: [] },\n"
            "  { run_started_at: '2026-12-24T20:02:00Z',\n"
            "    run_ended_at: '2026-12-24T20:00:00Z' },\n"
            "  { duration_seconds: 'nope' },\n"
            "  {},\n"
            "  null\n"
            "];\n"
            "console.log(JSON.stringify({\n"
            "  seconds: rows.map(historyRunSeconds),\n"
            "  text: rows.map((m) => historyDurationText(historyRunSeconds(m))),\n"
            "  format: [0.4, 45, 125, 3720].map(historyDurationText),\n"
            "}));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        report = json.loads(out)
        self.assertEqual(report["seconds"],
                         [125, 90, 125, 45, 90, None, None, None, None, None])
        # formatDuration style: HH/m/s, short runs in seconds.
        self.assertEqual(report["text"],
                         ["2m 5s", "1m 30s", "2m 5s", "45s", "1m 30s",
                          "", "", "", "", ""])
        self.assertEqual(report["format"], ["<1s", "45s", "2m 5s", "1h 2m"])

    def test_history_rows_show_a_compact_run_time_token_when_timed(self):
        render = self._block("function historyDurationNode", "function historyRow")
        self.assertIn('el.className = "q-duration";', render)
        self.assertIn("el.textContent = text;", render)
        self.assertIn('el.title = "Total run time";', render)
        self.assertNotIn("innerHTML", render)
        # No timing means no node: rows without timing render unchanged.
        self.assertIn("if (!text) return null;", render)
        row = self._block("function historyRow", "function renderHistory")
        self.assertIn("const duration = historyDurationNode(historyRowSeconds(m));",
                      row)
        self.assertIn("if (duration) meta.append(duration);", row)
        self.assertNotRegex(row, r"innerHTML\s*=")
        # Review rows get the same token when the payload supplies timing.
        review = self._block("function renderReviewSection", "function historyPrefs")
        self.assertIn("historyDurationNode(historyRowSeconds(m))", review)
        self.assertIn("duration_seconds: m.duration_seconds,", self.html)
        # The token is a theme-colour meta item, never a hard-coded colour.
        rule = re.search(r"\.q-meta \.q-duration \{([^}]*)\}", self.html)
        self.assertIsNotNone(rule)
        self.assertNotRegex(rule.group(1), r"#[0-9a-fA-F]{3,8}\b")
        self.assertIn("white-space: nowrap;", rule.group(1))
        # Missing row timing comes from the message read: bounded concurrency,
        # one read per message id, and a miss stays hidden.
        self.assertIn("const HISTORY_TIMING_CONCURRENCY = 4;", self.html)
        self.assertIn('api("/api/messages/" + encodeURIComponent(job.messageId))',
                      self.html)
        self.assertIn("if (seconds == null) return;", self.html)
        self.assertIn("historyFetchTimings(shownRows);", self.html)
        self.assertIn("historyFetchTimings(rows);", self.html)

    def test_history_controls_are_structured_and_mobile_friendly(self):
        # Human request 2026-12-07: completed work must be searchable and
        # browsable, not just the newest page. The controls sit above the rows
        # inside the panel body; every control has a label and the stylesheet
        # stacks them one per row at phone width.
        self.assertIn('id="history-q" class="h-input h-q" type="search"', self.html)
        self.assertIn('aria-label="Search completed history"', self.html)
        self.assertIn('id="history-range"', self.html)
        for value in ("24h", "7d", "30d", "all", "custom"):
            self.assertIn('option value="%s"' % value, self.html)
        self.assertIn('id="history-agent"', self.html)
        self.assertIn('id="history-reset"', self.html)
        self.assertIn('id="history-from"', self.html)
        self.assertIn('id="history-to"', self.html)
        self.assertIn('<div class="h-row h-row-dates" id="history-dates" hidden>', self.html)
        self.assertIn('id="history-rows"', self.html)
        self.assertIn('class="h-status" id="history-status" role="status" aria-live="polite"',
                      self.html)
        # The panel still has a head plus exactly one scroll body.
        panel = self._block('id="history-panel"', 'id="logs-panel"')
        self.assertEqual(len(re.findall(r'\bpanel-body\b', panel)), 1)
        self.assertIn('class="panel-body history-body"', panel)
        # Controls are inside that body, above the row container.
        self.assertLess(panel.index('id="history-controls"'), panel.index('id="history-rows"'))
        self.assertIn("const HISTORY_CAP = 50;", self.html)
        self.assertIn("const INBOX_CAP = 150;", self.html)
        # Phone width: full-width search/selects, dates share a row.
        css = self._block("/* ---- History: search, filters and paging over completed work",
                          "/* ---- Projects: read-only markdown browser")
        self.assertIn("@media (max-width: 600px)", css)
        self.assertIn(".h-q, .h-range, .h-agent, .h-project {", css)
        self.assertIn(".h-range, .h-agent, .h-project { flex: 0 1 auto;", css)
        # Inside a short docked panel the body is the scrollport: the controls
        # and the row stack must keep their natural heights. With shrinkable
        # flex items the review block and done list collapsed and overlapped.
        self.assertRegex(css, r"\.history-controls\s*\{[^}]*flex:\s*0 0 auto")
        self.assertRegex(css, r"\.history-rows\s*\{[^}]*flex:\s*0 0 auto")
        self.assertRegex(css, r"\.history-review\s*\{[^}]*flex:\s*0 0 auto")
        # Light/dark: the panel ships one dark palette, so the controls must not
        # hard-code a colour. Every colour is a theme variable, which is what
        # lets a future light palette (or forced dark mode) repaint them.
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,8}\b")
        self.assertIn("color: var(--fg)", css)
        self.assertIn("background: var(--panel-2)", css)
        self.assertIn("border: 1px solid var(--line)", css)
        # Rendered values are text, never markup; preferences use a versioned key.
        for fn in ("function historyRow", "function renderHistory", "async function loadHistory",
                   "function initHistory"):
            block = self._block(fn, "\nfunction " if fn != "async function loadHistory" else
                                "// Saved filters")
            self.assertNotIn("innerHTML", block, fn)
        self.assertIn('const HISTORY_PREFS_KEY = "agents.history.v1";', self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the history query")
    def test_history_query_is_server_side_and_fully_encoded(self):
        body = (
            "const parse = (u) => Object.fromEntries("
            "new URLSearchParams(u.split('?')[1]).entries());\n"
            "const defaults = defaultHistoryPrefs();\n"
            "const plain = parse(historyQuery(defaults, 0, HISTORY_CAP));\n"
            "const search = parse(historyQuery({ q: 'PR #1234', range: 'all',\n"
            "  from: '', to: '', agent: '' }, 50, HISTORY_CAP));\n"
            "const recent = parse(historyQuery({ q: '', range: '24h',\n"
            "  from: '', to: '', agent: 'ops' }, 0, 0, Date.UTC(2026, 0, 2, 0, 0, 0)));\n"
            "const custom = parse(historyQuery({ q: '', range: 'custom',\n"
            "  from: '2026-01-01', to: '2026-01-31', agent: '' }, 0, HISTORY_CAP));\n"
            "const projected = parse(historyQuery({ q: '', range: 'all',\n"
            "  from: '', to: '', agent: '', project: ' Agents,frontend ' },\n"
            "  0, HISTORY_CAP));\n"
            "const everything = parse(historyQuery({ q: '', range: 'all',\n"
            "  from: '', to: '', agent: '', project: '' }, 0, 999));\n"
            "console.log(JSON.stringify({ plain, search, recent, custom, projected,\n"
            "  everything,\n"
            "  fallback: normalizeHistoryPrefs({ q: 5, range: 'weekly', agent: [] }) }));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        report = json.loads(out)
        # Empty filters are all history: only the fixed scope and paging remain.
        self.assertEqual(report["plain"], {"state": "done", "order": "history",
                                           "limit": "50", "offset": "0"})
        # The term is URL-encoded and searched server-side; paging is offset+limit.
        self.assertEqual(report["search"]["q"], "PR #1234")
        self.assertEqual(report["search"]["offset"], "50")
        self.assertEqual(report["search"]["limit"], "50")
        # A preset is relative to now, an agent narrows the recipient.
        self.assertEqual(report["recent"]["from"], "2026-01-01T00:00:00.000Z")
        self.assertEqual(report["recent"]["agent"], "ops")
        self.assertEqual(report["recent"]["limit"], "50")
        # Custom days are inclusive whole UTC days.
        self.assertEqual(report["custom"]["from"], "2026-01-01T00:00:00Z")
        self.assertEqual(report["custom"]["to"], "2026-01-31T23:59:59Z")
        # A caller cannot widen the page past the server's own cap.
        self.assertEqual(report["everything"]["limit"], "999")
        for key in ("q", "from", "to", "agent", "project"):
            self.assertNotIn(key, report["everything"])
        self.assertEqual(report["fallback"],
                         {"q": "", "range": "all", "from": "", "to": "", "agent": "",
                          "project": ""})
        # The project filter is server-side like the others and URL-encoded.
        self.assertEqual(report["projected"]["project"], "Agents,frontend")
        self.assertEqual(report["projected"]["limit"], "50")
        self.assertNotIn("project", report["plain"])
        self.assertNotIn("project", report["search"])

    @unittest.skipUnless(NODE, "node is required to exercise history prefs")
    def test_history_prefs_round_trip_survive_corruption_and_reset(self):
        prelude = (
            "const __store = {};\n"
            "const blocked = { read: false, write: false, remove: false };\n"
            "const localStorage = {\n"
            "  getItem: (k) => { if (blocked.read) throw new Error('blocked');\n"
            "    return k in __store ? __store[k] : null; },\n"
            "  setItem: (k, v) => { if (blocked.write) throw new Error('blocked');\n"
            "    __store[k] = String(v); },\n"
            "  removeItem: (k) => { if (blocked.remove) throw new Error('blocked');\n"
            "    delete __store[k]; } };\n"
        )
        body = (
            "const fresh = loadHistoryPrefs();\n"
            "saveHistoryPrefs({ q: '  deploy  ', range: '7d', from: '2026-01-02',\n"
            "  to: '', agent: 'ops', extra: 'drop me' });\n"
            "const stored = __store[HISTORY_PREFS_KEY];\n"
            "const restored = loadHistoryPrefs();\n"
            "__store[HISTORY_PREFS_KEY] = '{not json';\n"
            "const corrupt = loadHistoryPrefs();\n"
            "__store[HISTORY_PREFS_KEY] = JSON.stringify({ q: 5, range: 'weekly',\n"
            "  from: 'yesterday', to: 7, agent: [], legacy: true });\n"
            "const unknown = loadHistoryPrefs();\n"
            "clearHistoryPrefs();\n"
            "const cleared = HISTORY_PREFS_KEY in __store;\n"
            "const afterClear = loadHistoryPrefs();\n"
            "blocked.read = true; blocked.write = true; blocked.remove = true;\n"
            "const blockedRead = loadHistoryPrefs();\n"
            "saveHistoryPrefs({ q: 'x', range: '24h', from: '', to: '', agent: '' });\n"
            "clearHistoryPrefs();\n"
            "console.log(JSON.stringify({ fresh, stored, restored, corrupt, unknown,\n"
            "  cleared, afterClear, blockedRead }));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure",
                            prelude, body)
        report = json.loads(out)
        defaults = {"q": "", "range": "all", "from": "", "to": "", "agent": "",
                    "project": ""}
        self.assertEqual(report["fresh"], defaults)
        self.assertEqual(report["stored"],
                         '{"q":"deploy","range":"7d","from":"2026-01-02","to":"",'
                         '"agent":"ops","project":""}')
        self.assertEqual(report["restored"],
                         {"q": "deploy", "range": "7d", "from": "2026-01-02",
                          "to": "", "agent": "ops", "project": ""})
        # Unparseable and unknown values fall back instead of reaching a query.
        self.assertEqual(report["corrupt"], defaults)
        self.assertEqual(report["unknown"], defaults)
        # Reset removes the key, so the next load is the default view again.
        self.assertFalse(report["cleared"])
        self.assertEqual(report["afterClear"], defaults)
        # Blocked storage costs persistence, never the in-session filters.
        self.assertEqual(report["blockedRead"], defaults)

    @unittest.skipUnless(NODE, "node is required to exercise history paging")
    def test_history_merge_and_count_never_duplicate_a_row(self):
        body = (
            "const merged = historyMerge([{ id: 'a' }, { id: 'b' }],\n"
            "  [{ id: 'b' }, { id: 'c' }], 0).map((m) => m.id);\n"
            "const capped = historyMerge([], [{ id: 'x' }, { id: 'y' }, { id: 'z' }], 2)\n"
            "  .map((m) => m.id);\n"
            "const empty = historyMerge(null, null, 0);\n"
            "console.log(JSON.stringify({ merged, capped, empty,\n"
            "  counts: [historyCount(50, 1234), historyCount(0, 0), historyCount(3, 2)] }));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        report = json.loads(out)
        # A page that repeats a row already shown appends only the new ones.
        self.assertEqual(report["merged"], ["a", "b", "c"])
        self.assertEqual(report["capped"], ["x", "y"])
        self.assertEqual(report["empty"], [])
        self.assertEqual(report["counts"],
                         ["showing 50 of 1234", "showing 0 of 0", "showing 3 of 3"])

    @unittest.skipUnless(NODE, "node is required to exercise the project filter")
    def test_history_project_filter_is_server_side_with_facet(self):
        # The route applies project= in SQL and returns a project facet, so the
        # dropdown options are the whole scope and a change refetches.
        self.assertIn('id="history-project"', self.html)
        self.assertIn("historyFillProjects(history.projects, history.rows);",
                      self.html)
        self.assertIn("if (raw && Array.isArray(raw.projects)) history.projects = raw.projects;",
                      self.html)
        load = self._block("async function loadHistory", "// Saved filters")
        self.assertIn('(offset ? "" : "&facets=1&by=project")', load)
        init = self._block("function initHistory", "// A 401 before")
        self.assertIn("historySetPrefs({ project: project.value })", init)
        paint = self._block("function historyPaint", "\nfunction renderHistory")
        self.assertIn("historyProjectRows(history.rows, prefs.project)", paint)
        body = (
            "const rows = [{ id: 'a', project: 'agents' },\n"
            "  { id: 'b', project: ' Agents ' }, { id: 'c', project: '' },\n"
            "  { id: 'd' }, { id: 'e', project: 'delve' },\n"
            "  { id: 'f', project: 'agents' }, { id: 'g', project: '-' }];\n"
            "const ids = (list) => list.map((m) => m.id).join('');\n"
            "console.log(JSON.stringify({\n"
            "  all: ids(historyProjectRows(rows, '')),\n"
            "  agents: ids(historyProjectRows(rows, 'AGENTS')),\n"
            "  delve: ids(historyProjectRows(rows, ' delve ')),\n"
            "  none: ids(historyProjectRows(rows, 'circuits')),\n"
            "  junk: ids(historyProjectRows(rows, null)),\n"
            "  notArray: historyProjectRows(null, 'agents').length,\n"
            "  order: historyProjects(rows),\n"
            "  counts: [historyCount(5, 8093), historyCount(0, 0), historyCount(3, 2)],\n"
            "  prefs: normalizeHistoryPrefs({ project: '  agents  ' }).project,\n"
            "  junkPrefs: normalizeHistoryPrefs({ project: ['agents'] }).project,\n"
            "  longPrefs: normalizeHistoryPrefs({ project: 'x'.repeat(100) }).project.length,\n"
            "  untaggedPrefs: normalizeHistoryPrefs({ project: ' - ' }).project,\n"
            "  options: historyProjectOptions([{ project: 'agents', count: 12 },\n"
            "    { project: ' Agents ', count: 3 }, { project: '', count: 9 },\n"
            "    { project: '-', count: 4 }, null, { project: 'delve', count: 2 }], rows),\n"
            "  fallbackOptions: historyProjectOptions(null, rows),\n"
            "}));\n"
        )
        out = self._dock_js("// --8<-- history:pure", "// --8<-- end history:pure", "", body)
        report = json.loads(out)
        # An empty choice is every loaded row, so the panel looks unchanged.
        self.assertEqual(report["all"], "abcdefg")
        # A project is a slug: the match trims and ignores case, twice over.
        self.assertEqual(report["agents"], "abf")
        self.assertEqual(report["delve"], "e")
        # A project with nothing on this page is empty, not every row.
        self.assertEqual(report["none"], "")
        self.assertEqual(report["junk"], "abcdefg")
        self.assertEqual(report["notArray"], 0)
        # The fallback order leads with the most-loaded project; blanks and the
        # "-" placeholder are untagged rows, not choices.
        self.assertEqual(report["order"], ["agents", "delve"])
        # The server total is exact for every filter, so the note is plain.
        self.assertEqual(report["counts"],
                         ["showing 5 of 8093", "showing 0 of 0", "showing 3 of 3"])
        self.assertEqual(report["prefs"], "agents")
        self.assertEqual(report["junkPrefs"], "")
        self.assertEqual(report["longPrefs"], 64)
        self.assertEqual(report["untaggedPrefs"], "")
        # The facet is the option set, most-used first, deduped and trim-clean.
        self.assertEqual(report["options"], ["agents", "delve"])
        self.assertEqual(report["fallbackOptions"], ["agents", "delve"])

    # ---- history controls repaint what they read ------------------------

    @unittest.skipUnless(NODE, "node is required to boot the panel script")
    def test_history_controls_repopulate_review_rows_without_a_reload(self):
        # Behaviour, not structure: the real inline script boots in a DOM and
        # the panel's own control handlers are driven. Review rows come from
        # /api/queue and done rows from /api/messages, so a queue answer that
        # landed after the history answer used to leave the review rows
        # unpainted (the silent poll skips an unchanged page) until a reload.
        harness = Path(__file__).with_name("history_controls_harness.mjs")
        proc = subprocess.run([NODE, str(harness), str(INDEX)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         "history controls failed:\n" + (proc.stderr or proc.stdout))
        self.assertIn("HISTORY OK", proc.stdout)

    def test_history_review_block_does_not_overlap_done_rows(self):
        # Rendered geometry: in a docked box the History panel is short, and
        # the review block used to collapse onto the done list. This boots the
        # real page with a stub API and checks both row blocks at 1440x900 and
        # 1280x720; it skips when no Chromium is installed.
        harness = Path(__file__).with_name("history_review_overlap_check.py")
        proc = subprocess.run([sys.executable, str(harness)],
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0,
                         "history review overlap:\n" + (proc.stderr or proc.stdout))
        self.assertTrue("HISTORY OVERLAP OK" in proc.stdout or
                        "SKIP:" in proc.stdout,
                        proc.stdout + proc.stderr)

    @unittest.skipUnless(NODE, "node is required to exercise status filters")
    def test_status_toggles_filter_independently(self):
        prelude = ""
        block = self._block("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure")
        body = (
            "const all = { queued: true, running: true, done: true, needs_input: true, user_review: true, failed: true };\n"
            "const onlyQueued = { queued: true, running: false, done: false, needs_input: false, user_review: false, failed: false };\n"
            "const onlyRunning = { queued: false, running: true, done: false, needs_input: false, user_review: false, failed: false };\n"
            "const none = { queued: false, running: false, done: false, needs_input: false, user_review: false, failed: false };\n"
            "const rows = [\n"
            "  { state: \"queued\" },\n"
            "  { state: \"claimed\" },\n"
            "  { state: \"done\" },\n"
            "  { state: \"needs_input\" },\n"
            "  { state: \"dead\" },\n"
            "  { state: \"cancelled\" }\n"
            "];\n"
            "const pick = (st) => rows.filter((m) => messagePassesFilters(m, st)).map((m) => m.state);\n"
            "console.log(JSON.stringify({\n"
            "  all: pick(all),\n"
            "  onlyQueued: pick(onlyQueued),\n"
            "  onlyRunning: pick(onlyRunning),\n"
            "  noneSelected: anyStatusOn(none),\n"
            "  allSelected: anyStatusOn(all),\n"
            "  missingKey: statusOn({ queued: true }, \"done\"),\n"
            "  defaultOn: statusOn({ queued: true }, \"queued\")\n"
            "}));\n"
        )
        out = self._dock_js("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure", prelude, body)
        report = json.loads(out)
        self.assertEqual(report["all"], ["queued", "claimed", "done", "needs_input", "dead", "cancelled"])
        self.assertEqual(report["onlyQueued"], ["queued"])
        self.assertEqual(report["onlyRunning"], ["claimed"])
        self.assertFalse(report["noneSelected"])
        self.assertTrue(report["allSelected"])
        self.assertTrue(report["missingKey"])  # absent keys fall back to visible
        self.assertTrue(report["defaultOn"])

    def test_inbox_status_chips_are_the_only_filter_axis(self):
        self.assertIn('chip.dataset.status = key;', self.html)
        self.assertIn("statusOn(state.statuses, key)", self.html)
        self.assertIn("state.statuses[key] = !statusOn(state.statuses, key);", self.html)
        # Status is consulted, and all-off is an explicit empty state.
        rendered = self._block("function renderOverview", "function renderFilters")
        self.assertIn("anyStatusOn(state.statuses)", rendered)
        self.assertIn("messagePassesFilters(m, state.statuses)", rendered)
        self.assertIn('"no filters selected — turn on a status filter"', self.html)
        self.assertIn("statuses: { queued: true", self.html)
        # The category chip axis is gone, not merely hidden.
        for dead in ("CATEGORIES", "state.category", "data-category",
                     'chip.className = "chip cat"'):
            self.assertNotIn(dead, self.html)
        # The header summary is gone; the per-status chip counts remain.
        self.assertNotIn('id="counts"', self.html)
        self.assertIn('chip.innerHTML = escHtml(label) + \'<span class="n">\'', self.html)

    @unittest.skipUnless(NODE, "node is required to exercise inbox filters")
    def test_narrowed_status_filter_lists_all_matching_rows(self):
        # Regression for the reported bug: the overview slice is capped (30
        # then, 150 now). With Queued on, only a few of that slice were queued
        # while the chip (all-history GROUP BY) said 13. A narrowed filter must
        # read its own set from /api/messages so the list and the chip agree.
        prelude = "const INBOX_CAP = 150;\n"
        body = (
            "const all = { queued: true, running: true, done: true, needs_input: true,"
            " user_review: true, failed: true };\n"
            "const onlyQueued = { queued: true, running: false, done: false,"
            " needs_input: false, user_review: false, failed: false };\n"
            "const onlyRunning = { queued: false, running: true, done: false,"
            " needs_input: false, user_review: false, failed: false };\n"
            "const onlyFailed = { queued: false, running: false, done: false,"
            " needs_input: false, user_review: false, failed: true };\n"
            "const queuedAndInput = Object.assign({}, onlyQueued, { needs_input: true });\n"
            "const none = { queued: false, running: false, done: false,"
            " needs_input: false, user_review: false, failed: false };\n"
            "const allCats = defaultCategories();\n"
            "const overviewRows = [];\n"
            "for (let i = 0; i < 26; i += 1) overviewRows.push({ state: \"done\", category: \"report\" });\n"
            "for (let i = 0; i < 4; i += 1) overviewRows.push({ state: \"queued\", category: \"work\" });\n"
            "const fetchedQueued = [];\n"
            "for (let i = 0; i < 13; i += 1) fetchedQueued.push({ state: \"queued\", category: \"work\" });\n"
            "const fetchedQuery = [];\n"
            "for (let i = 0; i < 13; i += 1) fetchedQuery.push({ state: \"queued\" });\n"
            "for (let i = 0; i < 2; i += 1) fetchedQuery.push({ state: \"needs_input\" });\n"
            "const categories = [\n"
            "  { category: \"work\", state: \"queued\", n: 11 },\n"
            "  { category: \"human\", state: \"queued\", n: 2 },\n"
            "  { category: \"report\", state: \"done\", n: 26 }\n"
            "];\n"
            "const visible = (rows, st, cats) => rows.filter((m) =>\n"
            "  messagePassesFilters(m, st) && messagePassesCategory(m, cats));\n"
            "const showAllCats = defaultCategories();\n"
            "const noOther = defaultCategories(); noOther.other = false;\n"
            "const noOtherWork = Object.assign({}, noOther, { work: false });\n"
            "console.log(JSON.stringify({\n"
            "  queuedNarrow: inboxStatusesNarrowed(onlyQueued),\n"
            "  allNarrow: inboxStatusesNarrowed(all),\n"
            "  noneNarrow: inboxStatusesNarrowed(none),\n"
            "  queuedQuery: inboxQuery(onlyQueued, allCats, INBOX_CAP),\n"
            "  runningQuery: inboxQuery(onlyRunning, allCats, INBOX_CAP),\n"
            "  failedQuery: inboxQuery(onlyFailed, allCats, INBOX_CAP),\n"
            "  unionQuery: inboxQuery(queuedAndInput, allCats, INBOX_CAP),\n"
            "  allQuery: inboxQuery(all, allCats, INBOX_CAP),\n"
            "  offQuery: inboxQuery(none, allCats, INBOX_CAP),\n"
            "  fetchCatsAll: inboxFetchCategories(showAllCats),\n"
            "  fetchCatsNoOther: inboxFetchCategories(noOther),\n"
            "  fetchCatsNoOtherWork: inboxFetchCategories(noOtherWork),\n"
            "  preFixRows: visible(overviewRows, onlyQueued, allCats).length,\n"
            "  fixedRows: visible(inboxSource(overviewRows, onlyQueued, fetchedQueued),"
            " onlyQueued, allCats).length,\n"
            "  unionRows: visible(inboxSource(overviewRows, queuedAndInput, fetchedQuery),"
            " queuedAndInput, allCats).length,\n"
            "  allOnRows: inboxSource(overviewRows, all, fetchedQueued).length,\n"
            "  total: inboxMatchTotal(categories, onlyQueued, allCats),\n"
            "  totalNoWork: inboxMatchTotal(categories, onlyQueued, noOtherWork),\n"
            "  capNote: inboxSliceNote({ rows: fetchedQuery, total: 200, error: false }, 150),\n"
            "  underCapNote: inboxSliceNote({ rows: fetchedQuery, total: 13, error: false }, 13),\n"
            "  errorNote: inboxSliceNote({ rows: fetchedQuery, total: 13, error: true }, 13),\n"
            "  errorEmptyNote: inboxSliceNote({ rows: [], total: 13, error: true }, 0),\n"
            "  noRowsNote: inboxSliceNote({ rows: null, total: 13, error: false }, 0)\n"
            "}));\n"
        )
        js = (prelude
              + self._block("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure")
              + self._block("// --8<-- inbox-category:pure", "// --8<-- end inbox-category:pure")
              + self._block("// --8<-- inbox-slice:pure", "// --8<-- end inbox-slice:pure")
              + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        # The pre-fix state is reproduced from the overview slice: 4 rows.
        self.assertEqual(report["preFixRows"], 4)
        # The narrowed filter now reads the route that matches the chip total.
        self.assertTrue(report["queuedNarrow"])
        self.assertFalse(report["allNarrow"])
        self.assertFalse(report["noneNarrow"])
        self.assertEqual(report["queuedQuery"], "/api/messages?state=queued&limit=150")
        self.assertEqual(report["runningQuery"],
                         "/api/messages?state=claimed%2Crunning&limit=150")
        self.assertEqual(report["failedQuery"],
                         "/api/messages?state=failed%2Cdead%2Ccancelled&limit=150")
        self.assertEqual(report["unionQuery"],
                         "/api/messages?state=queued%2Cneeds_input&limit=150")
        # All-on keeps the overview source; all-off fetches nothing.
        self.assertEqual(report["allQuery"], "")
        self.assertEqual(report["offQuery"], "")
        self.assertEqual(report["fixedRows"], 13)
        self.assertEqual(report["unionRows"], 15)
        self.assertEqual(report["allOnRows"], 30)
        # Category visibility stays client-side except when "other" is hidden:
        # SQL cannot match a NULL category, so the param is withheld while
        # "other" is visible and only then narrowed.
        self.assertEqual(report["fetchCatsAll"], [])
        self.assertEqual(report["fetchCatsNoOther"],
                         ["human", "standup", "triage", "work", "report"])
        self.assertEqual(report["fetchCatsNoOtherWork"],
                         ["human", "standup", "triage", "report"])
        # The match total is the same GROUP BY the chips read.
        self.assertEqual(report["total"], 13)
        self.assertEqual(report["totalNoWork"], 2)
        # The cap is announced, not silent.
        self.assertEqual(report["capNote"], "showing 150 of 200 matching")
        self.assertEqual(report["underCapNote"], "")
        self.assertEqual(report["errorNote"],
                         "could not refresh — showing the last loaded list")
        self.assertEqual(report["errorEmptyNote"], "could not load matching messages")
        self.assertEqual(report["noRowsNote"], "")

    @unittest.skipUnless(NODE, "node is required to exercise the narrowed inbox load")
    def test_narrowed_inbox_load_guards_stale_and_keeps_last_good(self):
        prelude = (
            "const INBOX_CAP = 150;\n"
            "const state = { overview: { categories: [{ category: \"work\","
            " state: \"queued\", n: 13 }] }, statuses: null, categories: null,\n"
            "  inbox: { rows: null, total: 0, error: false, seq: 0 } };\n"
            "let calls = [];\n"
            "const pending = [];\n"
            "function api(path) { calls.push(path);\n"
            "  return new Promise((resolve, reject) => pending.push({ resolve, reject })); }\n"
            "const renderOverview = () => {};\n"
        )
        body = (
            "(async () => {\n"
            "  const queued = { queued: true, running: false, done: false,"
            " needs_input: false, user_review: false, failed: false };\n"
            "  const running = { queued: false, running: true, done: false,"
            " needs_input: false, user_review: false, failed: false };\n"
            "  state.categories = defaultCategories();\n"
            "  state.statuses = queued;\n"
            "  const first = loadInboxRows();\n"
            "  state.statuses = running;\n"
            "  const second = loadInboxRows();\n"
            "  pending[1].resolve({ messages: [{ id: \"r1\", state: \"claimed\" },"
            " { id: \"r2\", state: \"running\" }] });\n"
            "  const secondOk = await second;\n"
            "  pending[0].resolve({ messages: [{ id: \"q1\", state: \"queued\" }] });\n"
            "  const firstOk = await first;\n"
            "  const afterStale = state.inbox.rows.map((m) => m.id);\n"
            "  const third = loadInboxRows();\n"
            "  pending[2].reject(new Error(\"boom\"));\n"
            "  const thirdOk = await third;\n"
            "  const afterError = { rows: state.inbox.rows.map((m) => m.id),"
            " error: state.inbox.error };\n"
            "  const callCount = calls.length;\n"
            "  state.statuses = defaultStatuses();\n"
            "  const fourth = await loadInboxRows();\n"
            "  console.log(JSON.stringify({\n"
            "    calls, secondOk, firstOk, thirdOk, fourth,\n"
            "    afterStale, afterError,\n"
            "    allOnCalls: calls.length - callCount,\n"
            "    allOnRows: state.inbox.rows, allOnTotal: state.inbox.total,\n"
            "    allOnError: state.inbox.error\n"
            "  }));\n"
            "})();\n"
        )
        js = (prelude
              + self._block("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure")
              + self._block("// --8<-- inbox-category:pure", "// --8<-- end inbox-category:pure")
              + self._block("// --8<-- inbox-slice:pure", "// --8<-- end inbox-slice:pure")
              + self._block("// --8<-- inbox-load:pure", "// --8<-- end inbox-load:pure")
              + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["calls"][0],
                         "/api/messages?state=queued&limit=150")
        self.assertEqual(report["calls"][1],
                         "/api/messages?state=claimed%2Crunning&limit=150")
        self.assertTrue(report["secondOk"])
        # The queued response landed after the filters moved on; it is dropped.
        self.assertFalse(report["firstOk"])
        self.assertEqual(report["afterStale"], ["r1", "r2"])
        # A failed refresh keeps the last good list and flags the error.
        self.assertFalse(report["thirdOk"])
        self.assertEqual(report["afterError"], {"rows": ["r1", "r2"], "error": True})
        # The all-on view goes back to overview.messages: no fetch, rows clear.
        self.assertFalse(report["fourth"])
        self.assertEqual(report["allOnCalls"], 0)
        self.assertIsNone(report["allOnRows"])
        self.assertEqual(report["allOnTotal"], 0)
        self.assertFalse(report["allOnError"])

    @unittest.skipUnless(NODE, "node is required to exercise category filters")
    def test_category_filters_persist_compose_and_degrade(self):
        prelude = (
            "const store = {};\n"
            "const localStorage = {\n"
            "  getItem: (k) => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,\n"
            "  setItem: (k, v) => { store[k] = String(v); }\n"
            "};\n"
        )
        body = (
            "const defaults = defaultCategories();\n"
            "const hidden = defaultCategories(); hidden.triage = false; hidden.other = false;\n"
            "saveCategoryFilters(hidden);\n"
            "const reloaded = loadCategoryFilters();\n"
            "store[INBOX_CATS_KEY] = \"{not json\";\n"
            "const corrupt = loadCategoryFilters();\n"
            "const arrayStore = normalizeCategories([false, false]);\n"
            "const unknown = normalizeCategories({ future: false, human: false });\n"
            "const statuses = { queued: true, running: true, done: true, needs_input: true,"
            " user_review: true, failed: true };\n"
            "const queuedOnly = { queued: true, running: false, done: false, needs_input: false,"
            " user_review: false, failed: false };\n"
            "const keepAll = { human: true, standup: true, triage: true, work: true, report: true, other: true };\n"
            "const hideWork = Object.assign({}, keepAll, { work: false });\n"
            "const rows = [\n"
            "  { state: \"queued\", category: \"work\" },\n"
            "  { state: \"queued\", category: \"human\" },\n"
            "  { state: \"done\", category: \"work\" },\n"
            "  { state: \"done\", category: \"report\" },\n"
            "  { state: \"queued\" },\n"
            "  { state: \"done\", category: \"mystery\" }\n"
            "];\n"
            "const visible = (cats, st) => rows\n"
            "  .filter((m) => messagePassesFilters(m, st) && messagePassesCategory(m, cats))\n"
            "  .map((m) => m.state + \":\" + (m.category || \"(none)\"));\n"
            "console.log(JSON.stringify({\n"
            "  defaultAllOn: allCategoriesOn(defaults),\n"
            "  defaultHidden: hiddenCategories(defaults),\n"
            "  reloaded,\n"
            "  corrupt,\n"
            "  arrayStore,\n"
            "  unknown,\n"
            "  hiddenCount: hiddenCategories(hidden).length,\n"
            "  allOff: allCategoriesOn({ human: false, standup: false, triage: false, work: false,"
            " report: false, other: false }),\n"
            "  mysteryKey: categoryKey(\"Mystery\"),\n"
            "  blankKey: categoryKey(\"\"),\n"
            "  allRows: visible(keepAll, statuses),\n"
            "  noWork: visible(hideWork, statuses),\n"
            "  statusAndCategory: visible(keepAll, queuedOnly)\n"
            "}));\n"
        )
        js = (prelude
              + self._block("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure")
              + self._block("// --8<-- inbox-category:pure", "// --8<-- end inbox-category:pure")
              + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertTrue(report["defaultAllOn"])
        self.assertEqual(report["defaultHidden"], [])
        # Persistence round-trip: only the hidden categories come back hidden.
        self.assertFalse(report["reloaded"]["triage"])
        self.assertFalse(report["reloaded"]["other"])
        self.assertTrue(report["reloaded"]["work"])
        self.assertEqual(report["hiddenCount"], 2)
        # Corrupt, array and absent storage all fall back to all visible.
        for key, stored in (("corrupt", report["corrupt"]), ("arrayStore", report["arrayStore"])):
            self.assertEqual(len(stored), 6, key)
            self.assertTrue(all(stored.values()), key)
        # Unknown keys are dropped, not remembered as hidden.
        self.assertNotIn("future", report["unknown"])
        self.assertFalse(report["unknown"]["human"])
        self.assertFalse(report["allOff"])
        self.assertEqual(report["mysteryKey"], "other")
        self.assertEqual(report["blankKey"], "other")
        # AND-composition: category alone, status alone, and both together.
        self.assertEqual(len(report["allRows"]), 6)
        self.assertEqual(report["noWork"],
                         ["queued:human", "done:report", "queued:(none)", "done:mystery"])
        self.assertEqual(report["statusAndCategory"],
                         ["queued:work", "queued:human", "queued:(none)"])

    def test_category_hiding_is_badge_driven_with_a_conditional_restore(self):
        init = self._block("// --8<-- end inbox-category:pure", "function headers")
        # Loaded at script top level, before the first overview render.
        self.assertIn("state.categories = loadCategoryFilters();", init)
        self.assertIn('"agents.inbox.categories.v1"', self.html)
        self.assertIn('const INBOX_CATS = ["human", "standup", "triage", "work", "report", "other"]',
                      self.html)
        rendered = self._block("function renderOverview", "function renderFilters")
        # AND with the status chips, never a replacement for them.
        self.assertIn("messagePassesFilters(m, state.statuses) &&", rendered)
        self.assertIn("messagePassesCategory(m, state.categories)", rendered)
        self.assertIn("anyStatusOn(state.statuses)", rendered)
        # Clicking the row badge hides that category; the click does not open
        # the message.
        self.assertIn("cat.setAttribute(\"role\", \"button\");", rendered)
        self.assertIn("cat.onclick = (ev) => { ev.stopPropagation(); toggleCategory(); };",
                      rendered)
        self.assertIn("saveCategoryFilters(state.categories);", rendered)
        self.assertIn('"no categories visible — restore categories"', rendered)
        # The keyboard stop announces the action, not just the category.
        self.assertIn('cat.setAttribute("aria-label", "Hide " + catKey + " messages");',
                      rendered)
        # A truly empty inbox says so before blaming hidden categories; a
        # narrowed filter has its own loading/failure states above the empty
        # list messages.
        empty_state = self._block("if (!shown.length) {", "list.appendChild(empty);")
        self.assertLess(empty_state.index("!statusesOn"),
                        empty_state.index("narrowed && !state.inbox.rows"))
        self.assertLess(empty_state.index("narrowed && !state.inbox.rows"),
                        empty_state.index("!base.length"))
        self.assertLess(empty_state.index("!base.length"),
                        empty_state.index("!allCategoriesOn"))
        # Escaped rendering: the badge text goes through textContent via badge().
        self.assertIn("el.textContent = text;", self._block("function badge", "// --8<-- agent-row:pure"))
        self.assertNotIn("innerHTML", self._block("const catKey = categoryKey", "const to ="))
        # Restore control is conditional and counts what is hidden.
        filters = self._block("function renderFilters", "// Queue visibility panel")
        self.assertIn("const hiddenCats = hiddenCategories(state.categories);", filters)
        self.assertIn("if (hiddenCats.length) {", filters)
        self.assertIn('restore.textContent = hiddenCats.length + " hidden";', filters)
        self.assertIn("state.categories = defaultCategories();", filters)
        # No category chip bar: the six categories are never rendered as chips.
        self.assertNotIn("INBOX_CATS.forEach", filters)
        self.assertNotIn("data-cat-axis", self.html)
        self.assertNotIn('chip.className = "chip cat', self.html)

    @unittest.skipUnless(NODE, "node is required to exercise category filters")
    def test_category_restore_control_appears_only_while_hidden(self):
        prelude = (
            "const escHtml = (v) => String(v);\n"
            "const state = { overview: { categories: [{ state: \"queued\", n: 2 }] },"
            " statuses: null, categories: null };\n"
            "const box = { children: [],\n"
            "  set innerHTML(v) { this.children = []; },\n"
            "  appendChild(c) { this.children.push(c); } };\n"
            "const document = { createElement: () => ({ type: '', className: '',"
            " textContent: '', title: '', dataset: {}, innerHTML: '', onclick: null,"
            " setAttribute() {} }) };\n"
            "const $ = () => box;\n"
            "let renders = 0;\n"
            "const renderOverview = () => { renders += 1; };\n"
            "const applyInboxFilters = () => { renderOverview(); };\n"
            + self._block("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure")
            + self._block("// --8<-- inbox-category:pure", "// --8<-- end inbox-category:pure")
            + self._block("function renderFilters", "// Queue visibility panel") + "\n"
        )
        body = (
            "const restoreChip = () => box.children.find((c) => c.dataset.catRestore === \"all\");\n"
            "state.categories = defaultCategories();\n"
            "renderFilters();\n"
            "const noneHidden = restoreChip() === undefined;\n"
            "state.categories.human = false; state.categories.report = false;\n"
            "box.children = []; renderFilters();\n"
            "const chip = restoreChip();\n"
            "const text = chip.textContent;\n"
            "chip.onclick();\n"
            "console.log(JSON.stringify({\n"
            "  noneHidden, text, allBack: allCategoriesOn(state.categories), renders\n"
            "}));\n"
        )
        js = prelude + body
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertTrue(report["noneHidden"])
        self.assertEqual(report["text"], "2 hidden")
        self.assertTrue(report["allBack"])
        self.assertEqual(report["renders"], 1)

    @unittest.skipUnless(NODE, "node is required to exercise backlog filters")
    def test_backlog_status_filters_derive_from_state(self):
        body = (
            "const items = [\n"
            "  { id: \"SI-1\", status: \"ready\" },\n"
            "  { id: \"SI-2\", status: \"done 2026-11-18\", state: \"done\" },\n"
            "  { id: \"SI-3\", status: \"in_progress 2026-11-19 (msg_x)\" },\n"
            "  { id: \"SI-4\", status: \"blocked\" },\n"
            "  { id: \"SI-5\", status: \"gated 2026-12-01\" },\n"
            "  { id: \"SI-6\", status: \"something new\" },\n"
            "  { id: \"SI-7\", status: \"\" }\n"
            "];\n"
            "const totals = backlogStatusCounts(items);\n"
            "const onlyReady = Object.fromEntries(BACKLOG_STATUS_KEYS.map((k) => [k, k === \"ready\"]));\n"
            "const none = Object.fromEntries(BACKLOG_STATUS_KEYS.map((k) => [k, false]));\n"
            "const pick = (f) => items.filter((it) => backlogPassesStatusFilters(it, f)).map((it) => it.id);\n"
            "console.log(JSON.stringify({\n"
            "  order: Object.keys(totals),\n"
            "  totals: totals,\n"
            "  all: pick(null),\n"
            "  onlyReady: pick(onlyReady),\n"
            "  noneSelected: anyBacklogStatusOn(none, totals),\n"
            "  allSelected: anyBacklogStatusOn(null, totals),\n"
            "  emptyTotals: anyBacklogStatusOn(none, {}),\n"
            "  missingKey: backlogStatusOn({ ready: false }, \"done\"),\n"
            "  labels: BACKLOG_STATUS_KEYS.map(backlogStatusLabel)\n"
            "}));\n"
        )
        report = json.loads(self._dock_js("// --8<-- backlog-status:pure",
                                          "// --8<-- end backlog-status:pure", "", body))
        self.assertEqual(report["order"],
                         ["ready", "in_progress", "gated", "blocked", "done", "unknown"])
        self.assertEqual(report["totals"],
                         {"ready": 1, "in_progress": 1, "blocked": 1, "done": 1,
                          "gated": 1, "unknown": 2})
        self.assertEqual(report["all"],
                         ["SI-1", "SI-2", "SI-3", "SI-4", "SI-5", "SI-6", "SI-7"])
        self.assertEqual(report["onlyReady"], ["SI-1"])
        self.assertFalse(report["noneSelected"])
        self.assertTrue(report["allSelected"])
        self.assertFalse(report["emptyTotals"])
        self.assertTrue(report["missingKey"])  # absent keys fall back to visible
        self.assertEqual(report["labels"][1], "in progress")

    @unittest.skipUnless(NODE, "node is required to exercise backlog filters")
    def test_backlog_status_filters_persist_on_key_and_all_off_round_trip(self):
        store = ("const __store = {};\n"
                 "const localStorage = {\n"
                 "  getItem: (k) => (k in __store ? __store[k] : null),\n"
                 "  setItem: (k, v) => { __store[k] = String(v); },\n"
                 "  removeItem: (k) => { delete __store[k]; }\n"
                 "};\n")
        body = (
            "const report = {};\n"
            "report.key = BACKLOG_FILTERS_KEY;\n"
            "report.defaults = loadBacklogStatuses();\n"
            "const map = (on) => Object.fromEntries(BACKLOG_STATUS_KEYS.map((k) => [k, on.includes(k)]));\n"
            "saveBacklogStatuses(map([\"ready\"]));\n"
            "report.storedReady = JSON.parse(localStorage.getItem(BACKLOG_FILTERS_KEY));\n"
            "const ready = loadBacklogStatuses();\n"
            "report.readyOn = backlogStatusOn(ready, \"ready\");\n"
            "report.doneOn = backlogStatusOn(ready, \"done\");\n"
            "saveBacklogStatuses(map([]));\n"
            "report.storedNone = JSON.parse(localStorage.getItem(BACKLOG_FILTERS_KEY));\n"
            "const none = loadBacklogStatuses();\n"
            "report.noneSelected = anyBacklogStatusOn(none, { ready: 2, done: 1 });\n"
            "report.noneEveryKeyOff = BACKLOG_STATUS_KEYS.every((k) => !backlogStatusOn(none, k));\n"
            "localStorage.setItem(BACKLOG_FILTERS_KEY, JSON.stringify([\"ready\", \"bogus\"]));\n"
            "const mixed = loadBacklogStatuses();\n"
            "report.mixedReady = backlogStatusOn(mixed, \"ready\");\n"
            "report.mixedUnknownAbsent = !(\"bogus\" in mixed);\n"
            "report.mixedDoneOff = !backlogStatusOn(mixed, \"done\");\n"
            "localStorage.setItem(BACKLOG_FILTERS_KEY, JSON.stringify([\"bogus\"]));\n"
            "report.unknownOnly = loadBacklogStatuses();\n"
            "localStorage.setItem(BACKLOG_FILTERS_KEY, JSON.stringify({ ready: false }));\n"
            "report.legacyMap = loadBacklogStatuses();\n"
            "localStorage.setItem(BACKLOG_FILTERS_KEY, \"not json\");\n"
            "report.corrupt = loadBacklogStatuses();\n"
            "saveBacklogStatuses(map(BACKLOG_STATUS_KEYS));\n"
            "report.allOn = loadBacklogStatuses();\n"
            "saveBacklogStatuses(null);\n"
            "report.cleared = localStorage.getItem(BACKLOG_FILTERS_KEY);\n"
            "console.log(JSON.stringify(report));\n"
        )
        report = json.loads(self._dock_js("// --8<-- backlog-status:pure",
                                          "// --8<-- end backlog-status:pure", store, body))
        self.assertEqual(report["key"], "agents:backlog-statuses:v1")
        self.assertIsNone(report["defaults"])
        self.assertEqual(report["storedReady"], ["ready"])
        self.assertTrue(report["readyOn"])
        self.assertFalse(report["doneOn"])
        # An explicitly empty selection stays all-off instead of reverting.
        self.assertEqual(report["storedNone"], [])
        self.assertFalse(report["noneSelected"])
        self.assertTrue(report["noneEveryKeyOff"])
        # Hand-edited payloads never inject unknown statuses.
        self.assertTrue(report["mixedReady"])
        self.assertTrue(report["mixedUnknownAbsent"])
        self.assertTrue(report["mixedDoneOff"])
        self.assertIsNone(report["unknownOnly"])
        self.assertIsNone(report["legacyMap"])
        self.assertIsNone(report["corrupt"])
        self.assertIsNone(report["allOn"])
        self.assertIsNone(report["cleared"])

    def test_backlog_status_filters_wire_key_load_and_save(self):
        self.assertIn('const BACKLOG_FILTERS_KEY = "agents:backlog-statuses:v1";', self.html)
        load = self._block("function loadBacklogStatuses(", "function saveBacklogStatuses(")
        self.assertIn("normalizeBacklogStatuses(JSON.parse(", load)
        self.assertIn("localStorage.getItem(BACKLOG_FILTERS_KEY)", load)
        save = self._block("function saveBacklogStatuses(", "// --8<-- end backlog-status:pure")
        self.assertIn("localStorage.setItem(BACKLOG_FILTERS_KEY", save)
        self.assertIn("BACKLOG_STATUS_KEYS.filter((key) => backlogStatusOn(filters, key))", save)
        self.assertIn("localStorage.removeItem(BACKLOG_FILTERS_KEY)", save)
        # Loaded once at boot, before the first backlog fetch can render chips.
        self.assertIn("state.backlogStatuses = loadBacklogStatuses();", self.html)
        filters = self._block("function renderBacklogFilters", "function renderBacklogUnavailable")
        self.assertIn("saveBacklogStatuses(state.backlogStatuses);", filters)
        self.assertIn("state.backlogStatuses = next;", filters)
        # Untouched by unrelated actions: only the toggle and boot reference it.
        self.assertEqual(self.html.count("saveBacklogStatuses("), 2)  # definition + toggle

    def test_backlog_panel_has_status_chips_and_compact_rows(self):
        # Header: the title alone is the headline; the old ready/in_progress
        # summary span and its renderer are deleted, not hidden.
        self.assertNotIn("backlog-counts", self.html)
        head = self._block('id="backlog-panel"', 'id="backlog"')
        self.assertIn("<h2>Self-improvement</h2>", head)
        self.assertIn('id="backlog-filters" class="chips"', head)
        self.assertNotIn("<span", head.split("<h2>")[1].split("</h2>")[0])
        # One chip per Status value present, with its count. Buttons are the
        # multi-toggle, keyboard-reachable equivalent of the inbox chips.
        render_filters = self._block("function renderBacklogFilters",
                                     "function renderBacklogUnavailable")
        self.assertIn('chip.className = "chip si-chip " + key', render_filters)
        self.assertIn("chip.dataset.status = key;", render_filters)
        self.assertIn('chip.setAttribute("aria-pressed"', render_filters)
        self.assertIn("backlogStatusCounts(items)", render_filters)
        self.assertIn("backlogStatusLabel(key)", render_filters)
        self.assertIn("backlogStatusOn(state.backlogStatuses, key)", render_filters)
        self.assertIn("state.backlogStatuses = next;", render_filters)
        self.assertIn("again.focus({ preventScroll: true });", render_filters)
        rendered = self._block("function backlogRowNode(", "async function loadBacklog")
        self.assertIn("renderBacklogFilters(sprintItems);", rendered)
        self.assertIn("anyBacklogStatusOn(state.backlogStatuses, state.backlogTotals)", rendered)
        self.assertIn("backlogPassesStatusFilters(it, state.backlogStatuses)", rendered)
        self.assertIn('"no filters selected — turn on a status filter"', self.html)
        # One compact row: badge, id, title, area/size, notes affordance.
        self.assertIn('li.className = "si-row " + key;', rendered)
        self.assertIn('statusEl.className = "badge si-status " + key;', rendered)
        self.assertIn('notes.className = "si-notes";', rendered)
        self.assertIn("notes.hidden = !expanded;", rendered)
        self.assertIn('btn.setAttribute("aria-expanded"', rendered)
        self.assertIn("state.backlogNotes", rendered)
        self.assertIn('box.append(section);', rendered)
        # Category chips and the old wall-of-text layout are gone, not hidden.
        for dead in ("backlogCategory", "backlogCatOn", "backlogFilters",
                     "backlogPassesFilters", "data-area", "chip area"):
            self.assertNotIn(dead, self.html)
        self.assertNotIn("CATEGORIES", self.html)
        self.assertNotIn("state.category", self.html)

    def test_backlog_status_badges_use_theme_tokens(self):
        # Every status maps to a class the renderer adds and CSS colours from a
        # theme token, so a light palette changes the badges with the page.
        style = self._block("/* Self-improvement backlog", ".badge.cat {")
        for key in ("ready", "in_progress", "pending", "gated", "blocked",
                    "done", "dropped", "unknown"):
            self.assertIn(".si-status.%s" % key, style)
            self.assertIn(".si-chip.%s" % key, style)
            self.assertIn(".si-row.%s" % key, style)
        for token in ("var(--ok)", "var(--accent)", "var(--warn)", "var(--bad)",
                      "var(--review)", "var(--dim)"):
            self.assertIn(token, style)
        self.assertIn("color-mix(in srgb, var(--sc) 14%, transparent)", style)
        # Compact mobile row and a filter bar pinned in the stacked layout.
        self.assertIn("@media (max-width: 600px)", style)
        self.assertIn(".si-title { flex: 1 1 100%; order: 1;", style)
        self.assertIn("position: sticky; top: var(--header-h); z-index: 3;", self.html)
        self.assertIn("#backlog-panel > .panel-head {", self.html)

    @unittest.skipUnless(NODE, "node is required to render a backlog row")
    def test_backlog_rows_escape_collapse_notes_and_filter(self):
        prelude = (
            "const escHtml = (s) => String(s);\n"
            "const stampAgo = (el) => el;\n"
            "const state = { backlogStatuses: null, backlogNotes: new Set(),\n"
            "                backlogRaw: null, backlogTotals: {} };\n"
            "const nodes = {};\n"
            "function el(tag) { return {\n"
            "  tagName: tag, className: '', title: '', type: '', id: '', hidden: false,\n"
            "  dataset: {}, attrs: {}, children: [], _html: '', _text: '',\n"
            "  set textContent(v) { this._text = String(v); this.children = []; },\n"
            "  get textContent() { return this._text +"
            " this.children.map((c) => c.textContent).join(''); },\n"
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
            + self._block("// --8<-- backlog-status:pure",
                          "// --8<-- end backlog-status:pure") + "\n"
            + self._block("// --8<-- backlog-sprint:pure",
                          "// --8<-- end backlog-sprint:pure") + "\n"
            + self._block("function renderBacklogSprints",
                          "function renderBacklogFilters") + "\n"
            + self._block("function renderBacklogFilters",
                          "function renderBacklogUnavailable") + "\n"
        )
        body = (
            "const payload = { last_tick: { state: 'ok', started_at: '2026-11-22T10:00:00Z' }, items: [\n"
            "  { id: 'SI-1', area: 'ui', size: 'S', status: 'ready', state: 'ready',\n"
            "    item: '<img src=x onerror=alert(1)>', notes: 'long '.repeat(80) },\n"
            "  { id: 'SI-2', area: 'docs', size: 'M', status: 'done 2026-11-18',\n"
            "    state: 'done', item: 'Finished row' },\n"
            "  { id: 'SI-3', area: 'ops', size: 'S', status: 'blocked',\n"
            "    state: 'blocked', item: 'Blocked row', notes: 'waiting on ops' }\n"
            "], counts: {} };\n"
            "renderBacklog(payload);\n"
            "const chips = $('#backlog-filters').children.map((c) => ({\n"
            "  key: c.dataset.status, pressed: c.attrs['aria-pressed'], html: c.innerHTML }));\n"
            "const groups = $('#backlog').children;\n"
            "const rows = [];\n"
            "groups.forEach((g) => g.children[1].children.forEach((r) => rows.push(r)));\n"
            "const first = rows[0];\n"
            "const btn = first.children.find((c) => c.className === 'si-notes-btn');\n"
            "const notes = first.children.find((c) => c.className === 'si-notes');\n"
            "const before = { hidden: notes.hidden, expanded: btn.attrs['aria-expanded'],\n"
            "                 controls: btn.attrs['aria-controls'], text: notes.textContent };\n"
            "btn.onclick();\n"
            "const after = { hidden: notes.hidden, expanded: btn.attrs['aria-expanded'],\n"
            "                stored: state.backlogNotes.has('SI-1') };\n"
            "const snapshot = { chips,\n"
            "  groupClasses: groups.map((g) => g.className),\n"
            "  groupCounts: groups.map((g) => g.children[0].children[1].textContent),\n"
            "  rowClasses: rows.map((r) => r.className),\n"
            "  badges: rows.map((r) => r.children[0].className),\n"
            "  titles: rows.map((r) => r.children.find((c) => c.className === 'si-title').textContent),\n"
            "  before, after };\n"
            "for (const c of $('#backlog-filters').children) c.onclick();\n"
            "snapshot.allOff = { className: $('#backlog').children[0].className,\n"
            "                    text: $('#backlog').children[0].textContent };\n"
            "console.log(JSON.stringify(snapshot));\n"
        )
        report = json.loads(self._dock_js("function backlogRowNode(", "async function loadBacklog",
                                          prelude, body))
        self.assertEqual(report["chips"], [
            {"key": "ready", "pressed": "true", "html": 'ready<span class="n">1</span>'},
            {"key": "blocked", "pressed": "true", "html": 'blocked<span class="n">1</span>'},
            {"key": "done", "pressed": "true", "html": 'done<span class="n">1</span>'},
        ])
        self.assertEqual(report["groupClasses"],
                         ["si-group ready", "si-group in_progress", "si-group done",
                          "si-group blocked"])
        self.assertEqual(report["groupCounts"], ["1", "0", "1", "1"])
        self.assertEqual(report["rowClasses"], ["si-row ready", "si-row done", "si-row blocked"])
        self.assertEqual(report["badges"], ["badge si-status ready", "badge si-status done",
                                            "badge si-status blocked"])
        # Item text lands via textContent: markup stays literal, never parsed.
        self.assertEqual(report["titles"][0], "<img src=x onerror=alert(1)>")
        self.assertEqual(report["titles"][1], "Finished row")
        self.assertEqual(report["before"]["hidden"], True)
        self.assertEqual(report["before"]["expanded"], "false")
        self.assertEqual(report["before"]["controls"], "si-notes-0")
        self.assertEqual(report["before"]["text"], "long " * 80)
        self.assertEqual(report["after"],
                         {"hidden": False, "expanded": "true", "stored": True})
        self.assertEqual(report["allOff"],
                         {"className": "si-empty",
                          "text": "no filters selected — turn on a status filter"})

    @unittest.skipUnless(NODE, "node is required to render parked backlog rows")
    def test_backlog_pending_rows_render_parked_group_with_named_dependency(self):
        # SI-163: a pending row is parked (the tick never picks it), so it
        # renders in its own `parked` group with the dependency named in its
        # Notes, never inside the ready group or as an unlabelled extra.
        prelude = (
            "const escHtml = (s) => String(s);\n"
            "const stampAgo = (el) => el;\n"
            "const state = { backlogStatuses: null, backlogNotes: new Set(),\n"
            "                backlogRaw: null, backlogTotals: {} };\n"
            "const nodes = {};\n"
            "function el(tag) { return {\n"
            "  tagName: tag, className: '', title: '', type: '', id: '', hidden: false,\n"
            "  dataset: {}, attrs: {}, children: [], _html: '', _text: '',\n"
            "  set textContent(v) { this._text = String(v); this.children = []; },\n"
            "  get textContent() { return this._text +"
            " this.children.map((c) => c.textContent).join(''); },\n"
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
            + self._block("// --8<-- backlog-status:pure",
                          "// --8<-- end backlog-status:pure") + "\n"
            + self._block("// --8<-- backlog-sprint:pure",
                          "// --8<-- end backlog-sprint:pure") + "\n"
            + self._block("function renderBacklogSprints",
                          "function renderBacklogFilters") + "\n"
            + self._block("function renderBacklogFilters",
                          "function renderBacklogUnavailable") + "\n"
        )
        body = (
            "const payload = { last_tick: null, counts: { ready: 1, pending: 2 },\n"
            "  items: [\n"
            "  { id: 'SI-1', area: 'ui', size: 'S', state: 'pending', item: 'Parked one',\n"
            "    notes: 'Deps: SI-139 (`untagged` bucket).' },\n"
            "  { id: 'SI-2', area: 'ops', size: 'S', state: 'pending', item: 'Parked two',\n"
            "    notes: 'waiting for triage' },\n"
            "  { id: 'SI-3', area: 'docs', size: 'S', state: 'ready', item: 'Ready one',\n"
            "    notes: 'owner docs' }\n"
            "] };\n"
            "renderBacklog(payload);\n"
            "const groups = $('#backlog').children.map((g) => ({\n"
            "  cls: g.className, status: g.dataset.status,\n"
            "  head: g.children[0].children[0].textContent,\n"
            "  count: g.children[0].children[1].textContent,\n"
            "  rows: g.children[1].children.map((r) => ({\n"
            "    cls: r.className,\n"
            "    id: r.children.find((c) => c.className === 'si-id').textContent,\n"
            "    depends: r.children.find((c) => c.className === 'si-detail')\n"
            "      .children.filter((c) => c.className === 'si-depends')\n"
            "      .map((c) => c.textContent),\n"
            "  })),\n"
            "}));\n"
            "const chips = $('#backlog-filters').children.map((c) => ({\n"
            "  key: c.dataset.status, html: c.innerHTML }));\n"
            "const parked = $('#backlog-filters').children.find((c) => c.dataset.status === 'pending');\n"
            "parked.onclick();\n"
            "const afterOff = $('#backlog').children.map((g) => g.className);\n"
            "console.log(JSON.stringify({ groups, chips, afterOff }));\n"
        )
        report = json.loads(self._dock_js("function backlogRowNode(", "async function loadBacklog",
                                          prelude, body))
        self.assertEqual([g["cls"] for g in report["groups"]],
                         ["si-group ready", "si-group in_progress", "si-group done",
                          "si-group parked"])
        self.assertEqual([g["status"] for g in report["groups"]],
                         ["ready", "in_progress", "done", "parked"])
        self.assertEqual([g["head"] for g in report["groups"]],
                         ["ready", "in progress", "done", "parked"])
        self.assertEqual([g["count"] for g in report["groups"]], ["1", "0", "0", "2"])
        parked = report["groups"][3]
        self.assertEqual([r["id"] for r in parked["rows"]], ["SI-1", "SI-2"])
        self.assertEqual([r["cls"] for r in parked["rows"]],
                         ["si-row pending", "si-row pending"])
        self.assertEqual(parked["rows"][0]["depends"], ["depends on SI-139"])
        self.assertEqual(parked["rows"][1]["depends"], ["no named dependency"])
        # A ready row carries no dependency label.
        ready = report["groups"][0]
        self.assertEqual(ready["rows"][0]["depends"], [])
        # Filter chips keep the server's pending count key.
        self.assertEqual(report["chips"], [
            {"key": "ready", "html": 'ready<span class="n">1</span>'},
            {"key": "pending", "html": 'pending<span class="n">2</span>'},
        ])
        # Toggling pending off removes the whole parked group.
        self.assertEqual(report["afterOff"], ["si-group ready", "si-group in_progress",
                                              "si-group done"])

    @unittest.skipUnless(NODE, "node is required to exercise the backlog failure path")
    def test_failed_backlog_load_clears_stale_chips_and_counts(self):
        # Regression: a failed /api/backlog used to rewrite only #backlog-tick,
        # leaving the previous payload's category chips and counts above an
        # unavailable/empty body. Both failure routes (network error and the
        # server's `error` payload) must leave one consistent unavailable state.
        failed = self._block("async function loadBacklog", "// History panel")
        self.assertIn("renderBacklogUnavailable(", failed)
        self.assertNotIn('$("#backlog-tick").textContent = "backlog unavailable"', failed)
        rendered = self._block("function renderBacklog", "async function loadBacklog")
        self.assertIn("renderBacklogUnavailable(String(data.error))", rendered)

        prelude = (
            "const escHtml = (v) => String(v);\n"
            "const stampAgo = (el) => el;\n"
            "const state = { backlogStatuses: null, backlogNotes: new Set(),\n"
            "                backlogRaw: null, backlogTotals: {} };\n"
            "const nodes = {};\n"
            "function el() { return {\n"
            "  className: '', title: '', dataset: {}, children: [], _html: '',\n"
            "  set textContent(v) { this._text = String(v); this.children = []; },\n"
            "  get textContent() { return (this._text || '') +"
            " this.children.map((c) => (typeof c === 'string' ? c : (c.textContent || '')))"
            ".join(''); },\n"
            "  classList: { remove() {}, add() {} },\n"
            "  replaceChildren(...cs) { this._text = ''; this.children = cs.slice(); },\n"
            "  append(...cs) { cs.forEach((c) => this.children.push(c)); },\n"
            "  setAttribute() {}, focus() {},\n"
            "  set innerHTML(v) { this._html = String(v); },\n"
            "  get innerHTML() { return this._html; },\n"
            "}; }\n"
            "const $ = (sel) => (nodes[sel] = nodes[sel] || el());\n"
            "const document = { createElement: () => el() };\n"
            "let api = async () => ({});\n"
            + self._block("// --8<-- backlog-status:pure",
                          "// --8<-- end backlog-status:pure") + "\n"
            + self._block("// --8<-- backlog-sprint:pure",
                          "// --8<-- end backlog-sprint:pure") + "\n"
            + self._block("function renderBacklogSprints",
                          "function renderBacklogFilters") + "\n"
            + self._block("function renderBacklogFilters",
                          "function renderBacklogUnavailable") + "\n"
        )
        body = (
            "const ok = { items: [\n"
            "  { id: 'SI-1', area: 'tooling', size: 'S', state: 'ready' },\n"
            "  { id: 'SI-2', area: 'comms', size: 'S', state: 'ready' },\n"
            "  { id: 'SI-3', area: 'tooling', size: 'S', state: 'ready' }\n"
            "], last_tick: { state: 'ok', started_at: '2026-11-21T10:00:00Z' } };\n"
            "const snap = () => ({\n"
            "  chips: $('#backlog-filters').children.map((c) => c.innerHTML),\n"
            "  totals: Object.assign({}, state.backlogTotals),\n"
            "  tick: $('#backlog-tick').textContent,\n"
            "  body: $('#backlog').children.map((c) => c.className + '|' + c.textContent),\n"
            "  rows: $('#backlog').children.reduce(\n"
            "    (n, g) => n + ((g.children[1] && g.children[1].children) || []).length, 0),\n"
            "});\n"
            "(async () => {\n"
            "  renderBacklog(ok);\n"
            "  const loaded = snap();\n"
            "  api = async () => { throw new Error('/api/backlog -> 500'); };\n"
            "  await loadBacklog();\n"
            "  const fetchFailed = snap();\n"
            "  renderBacklog(ok);\n"
            "  renderBacklog({ error: 'FileNotFoundError: missing' });\n"
            "  const errorPayload = snap();\n"
            "  api = async () => ok;\n"
            "  await loadBacklog();\n"
            "  const recovered = snap();\n"
            "  console.log(JSON.stringify({ loaded, fetchFailed, errorPayload, recovered }));\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        report = json.loads(self._dock_js("function renderBacklogUnavailable",
                                          "// History panel", prelude, body))

        self.assertEqual(report["loaded"]["chips"],
                         ['ready<span class="n">3</span>'])
        self.assertEqual(report["loaded"]["totals"], {"ready": 3})
        self.assertEqual(report["loaded"]["rows"], 3)
        # Three status groups render even when two are empty; Sprint view.
        self.assertEqual(len(report["loaded"]["body"]), 3)
        self.assertEqual(report["loaded"]["tick"], "ok · ")
        # Counts must not survive a failed fetch: no chips, no totals, one body
        # node explaining the failure.
        for key in ("fetchFailed", "errorPayload"):
            self.assertEqual(report[key]["chips"], [])
            self.assertEqual(report[key]["totals"], {})
            self.assertEqual(report[key]["tick"], "backlog unavailable")
            self.assertEqual(len(report[key]["body"]), 1)
            self.assertEqual(report[key]["rows"], 0)
            self.assertTrue(report[key]["body"][0].startswith("empty|backlog unavailable"))
        self.assertIn("/api/backlog -> 500", report["fetchFailed"]["body"][0])
        self.assertIn("FileNotFoundError: missing", report["errorPayload"]["body"][0])
        # A later successful load replaces the unavailable state completely.
        self.assertEqual(report["recovered"]["chips"], report["loaded"]["chips"])
        self.assertEqual(report["recovered"]["rows"], 3)
        self.assertNotIn("unavailable", " ".join(report["recovered"]["body"]))
        self.assertNotIn("unavailable", report["recovered"]["tick"])

    def test_one_second_timer_owns_the_clock_and_ages(self):
        # A single 1s ticker re-renders the header clock and every relative
        # time; the 3s poll only asks for it to exist.
        self.assertIn("setInterval(tickTimes, 1000)", self.html)
        self.assertIn('document.querySelectorAll("[data-ago]")', self.html)
        self.assertIn("ensureTimeTicker();", self.html)
        ticker = self._block("function tickTimes", "function badge")
        self.assertIn('$("#clock")', ticker)
        # The clock renders the fixed MBT zone, never the host default.
        self.assertIn("metricsZoneClock(new Date())", ticker)
        self.assertNotIn("toLocaleTimeString", ticker)
        self.assertIn("data-ago", ticker)
        # Arming is idempotent, so N polls cannot stack intervals.
        ensure = self._block("function ensureTimeTicker", "function badge")
        self.assertIn("if (!timeTicker)", ensure)
        self.assertEqual(self.html.count("setInterval(tickTimes"), 1)
        # The poll renders data, never the clock.
        rendered = self._block("function renderOverview", "function renderFilters")
        self.assertNotIn('$("#clock")', rendered)
        self.assertIn("ensureTimeTicker();", rendered)

    def test_relative_time_nodes_carry_their_source_stamp(self):
        stamp = self._block("function stampAgo", "function tickTimes")
        self.assertIn("el.dataset.ago = iso;", stamp)
        self.assertIn("el.dataset.agoSuffix = suffix;", stamp)
        self.assertIn("stampAgo(", self._block("function renderFilters", "async function loadQueue"))
        # Guard against regressing to poll-only rendering: ago() is formatted
        # only by the two helpers, never inline at a render site.
        stripped = re.sub(r"function ago\(iso\) \{.*?\n\}", "", self.html, flags=re.S)
        stripped = stripped.replace("el.textContent = ago(iso) + suffix;", "")
        stripped = stripped.replace(
            'el.textContent = ago(el.dataset.ago) + (el.dataset.agoSuffix || "");', "")
        self.assertNotIn("ago(", stripped)

    # ---- inbox filter visibility survives a reload ---------------------

    def test_inbox_filter_visibility_is_client_side_and_preloaded(self):
        # Category chips were removed in #272; the live filter axis is status.
        # Its visibility is a browser preference, so it must need no endpoint.
        self.assertIn('const INBOX_FILTERS_KEY = "agents.inbox.filters.v1";', self.html)
        # Loaded at script evaluation, before the first overview fetch, so the
        # saved chips paint instead of flashing the defaults.
        init = self._block("// --8<-- end inbox-status:pure", "function headers")
        self.assertIn("state.statuses = loadStatusFilters();", init)
        self.assertNotIn("await ", init)
        filters = self._block("function renderFilters", "// Queue visibility panel")
        self.assertIn("saveStatusFilters(state.statuses);", filters)
        self.assertIn("state.statuses[key] = !statusOn(state.statuses, key);", filters)
        # Reset path exists only while something is off.
        self.assertIn("if (!allStatusOn(state.statuses)) {", filters)
        self.assertIn("state.statuses = defaultStatuses();", filters)
        self.assertIn('reset.dataset.statusReset = "all";', filters)
        # Filter gestures repaint immediately and then reconcile through the
        # inbox loader; the loader is the only place that calls the read-only
        # route, so chip rendering itself stays free of fetch calls.
        self.assertIn("applyInboxFilters();", filters)
        self.assertNotIn("fetch(", filters)
        self.assertNotIn("api(", filters)

    @unittest.skipUnless(NODE, "node is required to exercise inbox filters")
    def test_inbox_filter_chips_render_default_saved_and_corrupt_state(self):
        prelude = (
            "const __store = {};\n"
            "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
            " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
            "const escHtml = (v) => String(v);\n"
            "const state = { overview: { categories: [{ state: \"queued\", n: 2 }] },"
            " statuses: null, categories: null };\n"
            "const box = { children: [], _html: '',\n"
            "  set innerHTML(v) { this._html = v; this.children = []; },\n"
            "  get innerHTML() { return this._html; },\n"
            "  appendChild(c) { this.children.push(c); } };\n"
            "const document = { createElement: () => ({ type: '', className: '',"
            " textContent: '', title: '', dataset: {}, innerHTML: '', onclick: null,"
            " setAttribute() {} }) };\n"
            "const $ = () => box;\n"
            "const renderOverview = () => {};\n"
            "const applyInboxFilters = () => { renderOverview(); };\n"
            + self._block("// --8<-- inbox-category:pure", "// --8<-- end inbox-category:pure")
            + self._block("function renderFilters", "// Queue visibility panel") + "\n"
        )
        body = (
            'const snap = () => box.children.map((c) => ({'
            ' key: c.dataset.status || c.dataset.statusReset,'
            ' on: c.className.split(" ").includes("on") }));\n'
            "const run = (raw) => { if (raw === null) delete __store[INBOX_FILTERS_KEY];"
            " else __store[INBOX_FILTERS_KEY] = raw;"
            " state.statuses = loadStatusFilters(); box.children = []; renderFilters();"
            " return snap(); };\n"
            "const def = run(null);\n"
            'const saved = run(JSON.stringify({ done: false, needs_input: false,'
            ' gone: false }));\n'
            'const corrupt = run("{not json");\n'
            'const array = run(JSON.stringify([false, false]));\n'
            'const blank = run("");\n'
            'run(JSON.stringify({ failed: false }));\n'
            'const doneChip = box.children.find((c) => c.dataset.status === "done");\n'
            "doneChip.onclick();\n"
            "const storedAfterToggle = JSON.parse(__store[INBOX_FILTERS_KEY]);\n"
            "state.statuses = loadStatusFilters(); box.children = []; renderFilters();\n"
            "const reloaded = snap();\n"
            'const resetChip = box.children.find((c) => c.dataset.statusReset === "all");\n'
            "resetChip.onclick();\n"
            "const storedAfterReset = JSON.parse(__store[INBOX_FILTERS_KEY]);\n"
            "state.statuses = loadStatusFilters(); box.children = []; renderFilters();\n"
            "console.log(JSON.stringify({ def, saved, corrupt, array, blank,"
            " storedAfterToggle, reloaded, storedAfterReset, afterReset: snap() }));\n"
        )
        out = self._dock_js("// --8<-- inbox-status:pure",
                            "// --8<-- end inbox-status:pure", prelude, body)
        report = json.loads(out)
        keys = ["queued", "running", "done", "user_review", "needs_input", "failed"]
        all_on = [{"key": k, "on": True} for k in keys]
        self.assertEqual(report["def"], all_on)
        self.assertEqual(report["corrupt"], all_on)
        self.assertEqual(report["array"], all_on)
        self.assertEqual(report["blank"], all_on)
        # Saved state restores exactly; the unknown "gone" key is ignored and
        # the reset chip appears because two filters are off.
        self.assertEqual(report["saved"], [
            {"key": "queued", "on": True}, {"key": "running", "on": True},
            {"key": "done", "on": False}, {"key": "user_review", "on": True},
            {"key": "needs_input", "on": False},
            {"key": "failed", "on": True}, {"key": "all", "on": False},
        ])
        # A toggle is written through and survives the next load.
        self.assertEqual(report["storedAfterToggle"], {
            "queued": True, "running": True, "done": False, "user_review": True,
            "needs_input": True, "failed": False,
        })
        self.assertEqual(report["reloaded"][:6], [
            {"key": "queued", "on": True}, {"key": "running", "on": True},
            {"key": "done", "on": False}, {"key": "user_review", "on": True},
            {"key": "needs_input", "on": True}, {"key": "failed", "on": False},
        ])
        # The reset chip turns every filter back on and is gone afterwards.
        self.assertEqual(report["storedAfterReset"],
                         {k: True for k in keys})
        self.assertEqual(report["afterReset"], all_on)


    # ---- user_review: terminal, review-only, never part of done -------

    def test_user_review_rows_have_a_done_only_action(self):
        section = self._block("// --8<-- user-review:pure", "// --8<-- end user-review")
        self.assertIn('m.state !== "user_review"', section)
        # Review rows lead the panel and repaint when the queue payload
        # changes, not only when a history read repaints the whole box.
        self.assertIn("renderReviewSection(wrap, rows);", self.html)
        self.assertIn("if (typeof historyPaintReviews === \"function\") "
                      "historyPaintReviews();", self.html)
        self.assertIn("reviewDoneButton(m.id)", self.html)
        done = self._block("async function markReviewed", "function qcount")
        self.assertIn('"/review", {}', done)
        self.assertIn("await loadQueue();", done)
        self.assertNotIn("textarea", done)
        # Review rows never get an answer form.
        self.assertIn('if (!m || m.state !== "needs_input") {', self.html)
        # The queue card counts reviews next to needs_input without reusing it.
        self.assertIn('qcount(a.user_review, "review", "review")', self.html)

    def test_result_panel_offers_done_for_the_open_review(self):
        # The result/detail panel is a second entry point for the same review:
        # openRun rebuilds #d-actions, so Done must be re-added there and both
        # surfaces must share one builder and one markReviewed() handler.
        run = self._block("async function openRun", '$("#send").addEventListener')
        self.assertIn('if (actions && m.message.state === "user_review") {', run)
        self.assertIn("detailReviewDoneButton(m.message.id)", run)
        message = self._block("async function openMessage", "// --8<-- run-failure:pure")
        self.assertIn("detailReviewDoneButton(m.id)", message)
        builder = self._block("function detailReviewDoneButton", "async function markReviewed")
        self.assertIn("markReviewed(id, btn, ev)", builder)
        # The acknowledgement refreshes the open panel instead of leaving the
        # in-flight "…" disabled forever.
        done = self._block("async function markReviewed", "function reviewClearButton")
        self.assertIn("if (state.messageId === id) await openMessage(id, { keepRun: true });", done)

    @unittest.skipUnless(NODE, "node is required to exercise review acknowledgement")
    def test_mark_reviewed_posts_once_and_refreshes_the_open_panel(self):
        body = (
            "const posted = []; const refreshed = [];\n"
            "let release; const gate = new Promise((r) => { release = r; });\n"
            "const post = async (url) => { posted.push(url); await gate; };\n"
            "const loadQueue = async () => { refreshed.push('queue'); };\n"
            "const loadOverview = () => { refreshed.push('overview'); };\n"
            "const loadHistory = () => { refreshed.push('history'); };\n"
            "const state = { messageId: 'msg_1' };\n"
            "const openMessage = async (id, opts) => {\n"
            "  refreshed.push('open:' + id + ':' + String(!!(opts && opts.keepRun)));\n"
            "};\n"
            "const btn = { disabled: false, textContent: 'Done', title: '',\n"
            "  setAttribute() {}, removeAttribute() {} };\n"
            "(async () => {\n"
            "  const pending = markReviewed('msg_1', btn);\n"
            "  const inFlight = { disabled: btn.disabled, text: btn.textContent };\n"
            "  release();\n"
            "  await pending;\n"
            "  console.log(JSON.stringify({ posted, refreshed, inFlight }));\n"
            "})();\n"
        )
        out = self._dock_js("async function markReviewed", "function reviewClearButton", "", body)
        report = json.loads(out)
        # One click = one POST, no duplicate handler.
        self.assertEqual(report["posted"], ["/api/messages/msg_1/review"])
        self.assertEqual(report["inFlight"], {"disabled": True, "text": "…"})
        self.assertEqual(report["refreshed"], [
            "queue", "overview", "history", "open:msg_1:true",
        ])

    def test_clear_reviews_is_one_bulk_control(self):
        queue_head = self._block('id="queue-panel"', 'id="queue" class')
        self.assertIn('id="queue-clear-reviews"', queue_head)
        self.assertIn("review-clear", queue_head)
        self.assertIn("hidden", queue_head)
        section = self._block("function renderReviewSection", "function renderHistory")
        self.assertIn("reviewClearButton(rows.map((m) => m.id))", section)
        bulk = self._block("function reviewClearButton", "function qcount")
        self.assertNotIn("window.confirm(", bulk)
        self.assertIn('"/review", {}', bulk)
        self.assertIn("encodeURIComponent(id)", bulk)
        # Per-row Done stays exactly as it was; clearing never replaces it.
        self.assertIn("reviewDoneButton", self.html)
        self.assertIn("meta.append(reviewDoneButton(m.id))", self.html)
        self.assertNotIn("/review-clear", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise bulk review clearing")
    def test_clear_reviews_clears_without_a_dialog(self):
        body = (
            "let confirmed = 0;\n"
            # A dialog would block the clear; returning false proves none is used.
            "globalThis.window = { confirm: () => { confirmed += 1; return false; } };\n"
            "const posted = []; let refreshed = 0;\n"
            "const post = async (url) => { posted.push(url); };\n"
            "const loadQueue = async () => { refreshed += 1; };\n"
            "const loadOverview = () => { refreshed += 1; };\n"
            "const loadHistory = () => { refreshed += 1; };\n"
            "const document = { createElement: () => ({ setAttribute() {},"
            " removeAttribute() {} }) };\n"
            "(async () => {\n"
            "  const btn = reviewClearButton(['a', 'b'], 'Clear reviews');\n"
            "  await btn.onclick({});\n"
            "  const afterFirst = posted.length;\n"
            "  const empty = reviewClearButton([], 'Clear reviews');\n"
            "  await empty.onclick({});\n"
            "  console.log(JSON.stringify({ confirmed, afterFirst, posted, refreshed,\n"
            "    text: btn.textContent, disabled: btn.disabled }));\n"
            "})();\n"
        )
        out = self._dock_js("// Bulk acknowledgement", "function qcount", "", body)
        report = json.loads(out)
        self.assertEqual(report["confirmed"], 0)  # no dialog on click
        self.assertEqual(report["afterFirst"], 2)  # one click clears the whole set
        self.assertEqual(report["posted"], [
            "/api/messages/a/review", "/api/messages/b/review",
        ])
        self.assertEqual(report["refreshed"], 3)
        self.assertEqual(report["text"], "Clear reviews")
        self.assertFalse(report["disabled"])

    def test_done_view_and_filter_exclude_user_review(self):
        history = self._block("// --8<-- history:pure", "// --8<-- end history:pure")
        self.assertIn('m.state === "done"', history)
        # The server scope is state=done and comes from the history query builder.
        self.assertIn('const parts = ["state=done", "order=history"];', self.html)
        status = self._block("const STATUS_FILTERS", "function statusKey")
        self.assertIn('["user_review", "Review"]', status)
        self.assertIn('user_review: ["user_review"]', status)
        self.assertIn('done: ["done"]', status)

    @unittest.skipUnless(NODE, "node is required to exercise review rows")
    def test_review_rows_come_from_the_queue_payload(self):
        body = (
            "const raw = { agents: ["
            '  { name: "ops", items: ['
            '    { id: "msg_1", subject: "A", state: "user_review" },'
            '    { id: "msg_2", subject: "B", state: "done" } ] },'
            '  { name: "pm", items: ['
            '    { id: "msg_3", state: "user_review", created_at: "2026-11-21T00:00:00Z" } ] } ] };\n'
            "console.log(JSON.stringify(reviewRows(raw).map((r) => [r.id, r.agent, r.subject])));\n"
        )
        out = self._dock_js("// --8<-- user-review:pure", "// --8<-- end user-review", "", body)
        self.assertEqual(json.loads(out), [["msg_1", "ops", "A"], ["msg_3", "pm", "msg_3"]])

    # ---- artifacts panel (ARTIFACT-WORKFLOW-PLAN.md §7) -----------------

    def test_artifacts_panel_matches_the_frozen_contract(self):
        self.assertIn('"follow", "agents", "queue",', self.html)
        self.assertIn('"prs", "projects", "metrics", "history",', self.html)
        panel = self._block('id="artifacts-panel"', 'id="projects-panel"')
        self.assertIn('data-panel="artifacts"', panel)
        self.assertIn('id="artifacts" class="panel-body"', panel)
        self.assertIn("No artifacts yet — email ", self.html)
        self.assertIn('"[ARTIFACT] <what you want>"', self.html)
        css = self._block("/* Artifacts panel:", "@media (max-width: 900px)")
        self.assertIn("aspect-ratio: 4 / 3", css)
        self.assertIn(".art-grid { display: grid; grid-template-columns: minmax(0, 1fr);", css)
        self.assertIn("@media (min-width: 601px)", css)
        self.assertIn("repeat(2, minmax(0, 1fr))", css)
        self.assertIn("@media (min-width: 1025px)", css)
        self.assertIn("repeat(3, minmax(0, 1fr))", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn(".art-more button { min-height: 44px;", css)
        self.assertIn("-webkit-line-clamp: 2", css)
        self.assertIn("@media (max-width: 600px)", css)
        # Cards are buttons and the drawer has a real Download anchor.
        card = self._block("function renderArtifactCard", "function renderArtifacts")
        self.assertIn('artifactNode("button", "art-card")', card)
        drawer = self._block("function openArtifact", "function closeArtifact")
        self.assertIn('artifactNode("a", "art-download", "Download")', drawer)
        self.assertIn('link.setAttribute("download", "")', drawer)
        load = self._block("async function loadArtifacts", "function openArtifact")
        self.assertIn('await api("/api/artifacts?" + query.toString())', load)
        # No infinite scroll: the cursor advances only through the button.
        self.assertIn('btn.onclick = () => loadArtifacts({ reset: false });', self.html)
        self.assertNotIn("IntersectionObserver", self.html)

    def test_artifact_renderers_never_inline_untrusted_markup(self):
        for fn, end in (("function renderArtifactCard", "function renderArtifacts"),
                        ("function renderArtifacts", "async function loadArtifacts"),
                        ("function openArtifact", "function closeArtifact")):
            block = self._block(fn, end)
            self.assertNotIn("innerHTML", block, fn)
            self.assertNotIn("insertAdjacentHTML", block, fn)
        thumb = self._block("function artifactThumbUrl", "function artifactDownloadUrl")
        self.assertIn('mime === "image/svg+xml"', thumb)
        self.assertIn("/^\\/api\\/artifacts\\/([^/?#]+)\\/thumbnail$/", thumb)
        self.assertIn("ARTIFACT_ID_RE.test(m[1])", thumb)
        card = self._block("function renderArtifactCard", "function renderArtifacts")
        self.assertIn('artifactNode("div", "art-title", artifactTitle(item))', card)
        self.assertIn('img.loading = "lazy"', self.html)

    @unittest.skipUnless(NODE, "node is required to exercise artifact helpers")
    def test_artifact_helpers_format_and_reject_foreign_urls(self):
        body = (
            "const out = {\n"
            "  size0: artifactSize(0), sizeB: artifactSize(900), sizeK: artifactSize(1536),\n"
            "  sizeM: artifactSize(1234567), sizeBad: artifactSize('x'),\n"
            "  dl: artifactDownloadUrl({ id: 'art-20261121-a1b2c3' }),\n"
            "  dlBad: artifactDownloadUrl({ id: '../../etc/passwd' }),\n"
            "  thumbSvg: artifactThumbUrl({ mime: 'image/svg+xml', thumbnail_url: '/api/artifacts/art-20261121-a1b2c3/thumbnail' }),\n"
            "  thumbForeign: artifactThumbUrl({ mime: 'image/png', thumbnail_url: 'https://evil/x.png' }),\n"
            "  thumbOk: artifactThumbUrl({ mime: 'image/png', thumbnail_url: '/api/artifacts/art-20261121-a1b2c3/thumbnail' }),\n"
            "  parsed: artifactList({ items: [{ id: 'a' }, null], counts: { total: 9 }, next: 'c1' }),\n"
            "  empty: artifactList({ items: [], counts: { total: 0 } }),\n"
            "  glyph: artifactGlyph({ type: 'document' })\n"
            "};\n"
            "console.log(JSON.stringify(out));\n"
        )
        out = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                       "// --8<-- end artifacts:pure",
                                       "const TOKEN = '';\n", body))
        self.assertEqual(out["size0"], "0 B")
        self.assertEqual(out["sizeB"], "900 B")
        self.assertEqual(out["sizeK"], "1.5 KB")
        self.assertEqual(out["sizeM"], "1.2 MB")
        self.assertEqual(out["sizeBad"], "unknown size")
        self.assertEqual(out["dl"], "/api/artifacts/art-20261121-a1b2c3/download")
        self.assertEqual(out["dlBad"], "")
        self.assertEqual(out["thumbSvg"], "")
        self.assertEqual(out["thumbForeign"], "")
        self.assertEqual(out["thumbOk"], "/api/artifacts/art-20261121-a1b2c3/thumbnail")
        self.assertEqual(out["parsed"], {"items": [{"id": "a"}], "total": 9, "next": "c1"})
        self.assertEqual(out["empty"], {"items": [], "total": 0, "next": ""})
        self.assertEqual(out["glyph"], "▤")

    @unittest.skipUnless(NODE, "node is required to exercise artifact helpers")
    def test_artifact_urls_carry_the_web_token(self):
        # <img src> and <a download href> cannot send X-Agents-Token, so both
        # URLs must carry ?token= when AGENTS_WEB_TOKEN is configured.
        body = (
            "const out = {\n"
            "  dl: artifactDownloadUrl({ id: 'art-20261121-a1b2c3' }),\n"
            "  thumb: artifactThumbUrl({ mime: 'image/png',\n"
            "    thumbnail_url: '/api/artifacts/art-20261121-a1b2c3/thumbnail' }),\n"
            "  traversal: artifactThumbUrl({ mime: 'image/png',\n"
            "    thumbnail_url: '/api/artifacts/../../x/thumbnail' }),\n"
            "  noId: artifactDownloadUrl({ id: 'art-2026-zz' })\n"
            "};\n"
            "console.log(JSON.stringify(out));\n"
        )
        out = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                       "// --8<-- end artifacts:pure",
                                       "const TOKEN = 'tok en';\n", body))
        self.assertEqual(out["dl"],
                         "/api/artifacts/art-20261121-a1b2c3/download?token=tok%20en")
        self.assertEqual(out["thumb"],
                         "/api/artifacts/art-20261121-a1b2c3/thumbnail?token=tok%20en")
        self.assertEqual(out["traversal"], "")
        self.assertEqual(out["noId"], "")

    @unittest.skipUnless(NODE, "node is required to exercise artifact rendering")
    def test_artifacts_render_empty_state_and_escaped_cards(self):
        prelude = (
            "const TOKEN = '';\n"
            "class El { constructor(tag) { this.tag = tag; this.children = [];\n"
            "  this.className = ''; this.dataset = {}; this.textContent = ''; this.attrs = {};\n"
            "  this.classList = { add: () => {}, contains: () => false, toggle: () => {},\n"
            "    remove: (c) => { this.className = this.className.split(' ')\n"
            "      .filter((x) => x !== c).join(' '); } }; }\n"
            "  append(...nodes) { nodes.forEach((n) => this.children.push(n)); }\n"
            "  appendChild(n) { this.children.push(n); }\n"
            "  replaceChildren(...nodes) { this.children = nodes.slice(); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; }\n"
            "  addEventListener() {}\n"
            "  get flat() { return [this].concat(this.children.flatMap((c) =>\n"
            "    c.flat ? c.flat : [c])); } }\n"
            "const document = { createElement: (t) => new El(t),\n"
            "  createTextNode: (t) => ({ text: String(t) }) };\n"
            "const box = new El('div'); const count = new El('span');\n"
            "const $ = (sel) => (sel === '#artifacts' ? box : count);\n"
            "const state = { artifacts: { items: [], next: '', total: 0, loading: false, error: '' } };\n"
            "const openArtifact = () => {}; const loadArtifacts = () => {};\n"
        )
        body = (
            "renderArtifacts();\n"
            "const empty = box.children.map((c) => c.className);\n"
            "const emptyText = box.children[0].children.map((c) => c.textContent || c.text).join('');\n"
            "state.artifacts.items = [\n"
            "  { id: 'art-20261121-a1b2c3', title: '<img src=x onerror=alert(1)>', type: 'image',\n"
            "    mime: 'image/png', size: 1234567, created_at: '2026-11-21T21:40:00Z',\n"
            "    thumbnail_url: '/api/artifacts/art-20261121-a1b2c3/thumbnail' },\n"
            "  { id: 'art-20261121-a1b2c4', title: 'Doc', type: 'document', mime: 'application/pdf',\n"
            "    size: 2048, created_at: '2026-11-20T00:00:00Z', thumbnail_url: '' } ];\n"
            "state.artifacts.next = 'c1'; state.artifacts.total = 2;\n"
            "renderArtifacts();\n"
            "const cards = box.flat.filter((n) => n.className === 'art-card');\n"
            "const titles = box.flat.filter((n) => n.className === 'art-title').map((n) => n.textContent);\n"
            "const imgs = box.flat.filter((n) => n.tag === 'img');\n"
            "const more = box.flat.filter((n) => n.className === 'art-more');\n"
            "console.log(JSON.stringify({ empty, emptyText, count: cards.length, titles,\n"
            "  imgs: imgs.length, lazy: imgs.every((i) => i.loading === 'lazy'),\n"
            "  more: more.length, countLabel: count.textContent }));\n"
        )
        report = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                          "async function loadArtifacts", prelude, body))
        self.assertEqual(report["empty"], ["art-empty"])
        self.assertIn("No artifacts yet — email", report["emptyText"])
        self.assertIn("[ARTIFACT] <what you want>", report["emptyText"])
        self.assertEqual(report["count"], 2)
        self.assertEqual(report["titles"][0], "<img src=x onerror=alert(1)>")
        self.assertEqual(report["imgs"], 1)  # PNG preview only; no SVG
        self.assertTrue(report["lazy"])
        self.assertEqual(report["more"], 1)
        self.assertEqual(report["countLabel"], "2")

    def test_artifacts_panel_has_inbox_archive_tabs_and_view_controls(self):
        panel = self._block('id="artifacts-panel"', 'id="projects-panel"')
        # Exactly two tabs, real ARIA tab semantics over one tabpanel.
        self.assertEqual(panel.count('role="tab"'), 2)
        self.assertIn('id="art-tabs" role="tablist"', panel)
        self.assertIn('id="art-tab-inbox" data-art-tab="inbox" role="tab" '
                      'aria-selected="true"', panel)
        self.assertIn('id="art-tab-archive" data-art-tab="archive" role="tab" '
                      'aria-selected="false"', panel)
        self.assertEqual(panel.count('aria-controls="artifacts"'), 2)
        self.assertIn('role="tabpanel" aria-labelledby="art-tab-inbox"', panel)
        # Two layouts only (tiled default, list) and a tiled size radiogroup.
        self.assertEqual(panel.count('data-art-view="'), 2)
        self.assertIn('role="radiogroup" aria-label="Artifact layout"', panel)
        self.assertIn('data-art-view="tiled" role="radio" aria-checked="true"', panel)
        self.assertIn('data-art-view="list" role="radio" aria-checked="false"', panel)
        self.assertEqual(panel.count('data-art-tile="'), 2)
        self.assertIn('id="art-tile-size" role="radiogroup" aria-label="Tile size"', panel)
        self.assertIn('data-art-tile="small" role="radio" aria-checked="false"', panel)
        self.assertIn('data-art-tile="large" role="radio" aria-checked="true"', panel)
        # Keyboard support, prefs and the archive write path.
        for needle in ("function artifactTabKey(", "function artifactRadioKey(",
                       "function syncArtifactControls(",
                       "function initArtifactControls(",
                       'post("/api/artifacts/" + id + "/archive"',
                       'query.set("archived", "1")'):
            self.assertIn(needle, self.html)
        self.assertIn('"agents.artifacts.view.v1"', self.html)
        self.assertIn('"agents.artifacts.tile.v1"', self.html)
        # List rows are real controls; download stays a real anchor.
        row = self._block("function renderArtifactRow", "function renderArtifacts")
        self.assertIn('artifactNode("button", "art-row-open")', row)
        self.assertIn('artifactNode("a", "art-row-dl", "Download")', row)
        self.assertIn('link.setAttribute("download", "")', row)
        self.assertIn('artifactNode("button", "art-archive"', self.html)
        # Mobile: the tiled grid still collapses to one column.
        css = self._block("/* Artifacts panel:", "@media (max-width: 900px)")
        self.assertIn('@media (min-width: 601px)', css)
        self.assertIn('.art-library[data-tile="small"] .art-grid', css)

    @unittest.skipUnless(NODE, "node is required to exercise artifact rendering")
    def test_artifact_tool_stays_out_of_tiles_and_rows(self):
        # Human direction 2026-11-29: the creating tool belongs only in the
        # artifact detail dialog. Tiles and rows keep type/date/size so the
        # panel looks the same whether or not the producer recorded a tool.
        prelude = (
            "const TOKEN = '';\n"
            "class El { constructor(tag) { this.tag = tag; this.children = [];\n"
            "  this.className = ''; this.dataset = {}; this.textContent = ''; this.attrs = {};\n"
            "  this.classList = { add: () => {}, remove: () => {}, contains: () => false }; }\n"
            "  append(...n) { n.forEach((x) => this.children.push(x)); }\n"
            "  appendChild(n) { this.children.push(n); }\n"
            "  replaceChildren(...n) { this.children = n.slice(); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; }\n"
            "  addEventListener() {} focus() {}\n"
            "  get flat() { return [this].concat(this.children.flatMap((c) =>\n"
            "    c.flat ? c.flat : [c])); } }\n"
            "const document = { createElement: (t) => new El(t), activeElement: null,\n"
            "  createTextNode: (t) => ({ text: String(t) }) };\n"
            "const box = new El('div'); const body = new El('div');\n"
            "const drawer = new El('div'); const close = new El('button');\n"
            "const $ = (sel) => (sel === '#artifacts' ? box : sel === '#art-drawer-body'\n"
            "  ? body : sel === '#art-drawer' ? drawer : sel === '#art-close' ? close : new El('i'));\n"
            "const history = { replaceState() {} };\n"
            "const state = { artifacts: { items: [], next: '', total: 0, loading: false,\n"
            "  error: '', view: 'tiled', tile: 'large', tab: 'inbox',\n"
            "  counts: { inbox: 2, archived: 0 } } };\n"
            "const loadArtifacts = () => {};\n"
        ) + self._block("function openArtifact(", "function closeArtifact")
        body_js = (
            "state.artifacts.items = [\n"
            "  { id: 'art-a', title: 'One', type: 'document', size: 2048,\n"
            "    created_at: '2026-11-21T21:40:00Z', tool: 'pdfcraft' },\n"
            "  { id: 'art-b', title: 'Two', type: 'document', size: 2048,\n"
            "    created_at: '2026-11-21T21:40:00Z' } ];\n"
            "state.artifacts.total = 2;\n"
            "renderArtifacts();\n"
            "const tile = { toolNodes: box.flat.filter((n) => n.className === 'art-tool').length,\n"
            "  metas: box.flat.filter((n) => n.className === 'art-meta')\n"
            "    .map((m) => m.children.map((c) => c.textContent)),\n"
            "  leaked: box.flat.map((n) => String(n.textContent || '')).filter((t) =>\n"
            "    t.includes('pdfcraft')).length };\n"
            "state.artifacts.view = 'list';\n"
            "renderArtifacts();\n"
            "const rowMeta = box.flat.filter((n) => n.className === 'art-row-meta')\n"
            "  .map((n) => n.textContent);\n"
            "const pairs = () => { const out = [];\n"
            "  const dl = body.flat.find((n) => n.className === 'art-facts');\n"
            "  if (!dl) return out;\n"
            "  for (let i = 0; i < dl.children.length; i += 2) {\n"
            "    out.push([dl.children[i].textContent, dl.children[i + 1].textContent]); }\n"
            "  return out; };\n"
            "openArtifact(state.artifacts.items[0]);\n"
            "const withTool = pairs();\n"
            "openArtifact(state.artifacts.items[1]);\n"
            "const withoutTool = pairs();\n"
            "console.log(JSON.stringify({ tile, rowMeta, withTool, withoutTool }));\n"
        )
        report = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                          "async function loadArtifacts", prelude, body_js))
        self.assertEqual(report["tile"]["toolNodes"], 0)
        self.assertEqual([len(m) for m in report["tile"]["metas"]], [2, 2])
        self.assertFalse([m for m in report["tile"]["metas"]
                          for text in m if "pdfcraft" in text])
        self.assertEqual(report["tile"]["leaked"], 0)
        for meta in report["rowMeta"]:
            self.assertNotIn("pdfcraft", meta)
            self.assertEqual(meta.count(" · "), 2)
        self.assertIn(["Tool", "pdfcraft"], report["withTool"])
        self.assertNotIn("Tool", [label for label, _ in report["withoutTool"]])

    @unittest.skipUnless(NODE, "node is required to exercise artifact helpers")
    def test_prs_panel_registers_dock_tabs_and_polling(self):
        panel = self._block('id="prs-panel"', 'id="projects-panel"')
        self.assertIn('data-panel="prs" data-name="PRs"', panel)
        self.assertIn('id="pr-tabs" role="tablist" aria-label="Project pull requests"', panel)
        self.assertIn('id="prs" class="panel-body" role="tabpanel"', panel)
        self.assertIn('id="prs-updated" class="dim"', panel)
        for needle in ('api("/api/prs")', "const PR_POLL_MS = 60000;",
                       "function prRender(", "function syncPrPoller(",
                       "function initPrPanel(", 'document.addEventListener("visibilitychange", syncPrPoller)',
                       "dock.prTab[dock.workspace] = slug", 'target="_blank" rel="noopener"',
                       "if (!on && prTimer != null)", "if (on && prTimer == null)"):
            self.assertIn(needle, self.html)
        # Registered as a normal dock panel on the projects workspace.
        self.assertIn('prs: "w2"', self.html)
        self.assertIn("initPrPanel();", self.html)
        # Chips reuse palette tokens rather than hard-coded colours.
        css = self._block("/* PRs panel:", "/* Artifacts panel:")
        for token in ("var(--ok)", "var(--bad)", "var(--warn)", "var(--dim)"):
            self.assertIn(token, css)
        # Mobile width still stacks the row.
        self.assertIn("@media (max-width: 600px)", css)

    @unittest.skipUnless(NODE, "node is required to exercise PR panel helpers")
    def test_prs_panel_renders_tabs_empty_error_and_stale_rows(self):
        prelude = (
            "const TOKEN = '';\n"
            "const escHtml = (s) => String(s == null ? '' : s)"
            ".split('&').join('&amp;').split('<').join('&lt;')"
            ".split('>').join('&gt;');\n"
            "const els = {};\n"
            "const $ = (sel) => { if (!els[sel]) els[sel] = { innerHTML: '', "
            "textContent: '', attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } }; "
            "return els[sel]; };\n"
            "const dock = { workspace: 'w2', prTab: {} };\n"
            "function saveDock() {}\n"
            + self._block("// --8<-- mbt:pure", "// --8<-- end mbt:pure")
        )
        body = (
            "const pr = (n) => ({ number: n, title: 'T' + n, author: 'ann', "
            "url: 'https://x/' + n, age_hours: 2, state: 'ready', reason: null });\n"
            "const proj = (slug, open, extra) => Object.assign({ project: slug, "
            "label: slug.toUpperCase(), repo: 'o/' + slug, open: open, error: null }, "
            "extra || {});\n"
            "const mk = (projects, at) => ({ updated_at: at, projects: projects });\n"
            "prView.payload = mk([proj('alpha', [pr(1)]), "
            "proj('beta', [], { error: 'boom' }), proj('gamma', [pr(2)])], "
            "'2026-11-26T12:00:00Z');\n"
            "prRender();\n"
            "const first = { tabs: els['#pr-tabs'].innerHTML, body: els['#prs'].innerHTML, "
            "stamp: els['#prs-updated'].textContent };\n"
            "dock.prTab.w2 = 'gamma'; prRender();\n"
            "const second = { tabs: els['#pr-tabs'].innerHTML, body: els['#prs'].innerHTML };\n"
            "dock.prTab.w2 = 'gone'; prRender();\n"
            "const fallback = els['#prs'].innerHTML;\n"
            "prView.error = 'PRs unavailable'; prRender();\n"
            "const stale = els['#prs'].innerHTML;\n"
            "prView.payload = mk([proj('alpha', []), proj('beta', [])], ''); prView.error = '';\n"
            "prRender();\n"
            "const emptyAll = els['#prs'].innerHTML;\n"
            "prView.payload = mk([proj('<img src=x>', [{ number: 3, title: '<b>x</b>', "
            "author: '<i>', url: 'javascript:alert(1)', age_hours: 3, state: 'weird', "
            "reason: '\" onmouseover=\"x' }])], '');\n"
            "prRender();\n"
            "const hostile = { tabs: els['#pr-tabs'].innerHTML, body: els['#prs'].innerHTML };\n"
            "console.log(JSON.stringify({ first: first, second: second, "
            "fallback: fallback, stale: stale, emptyAll: emptyAll, hostile: hostile }));\n"
        )
        out = json.loads(self._dock_js("// --8<-- prs:panel", "// --8<-- end prs:panel",
                                       prelude, body))
        first = out["first"]
        self.assertEqual(first["tabs"].count('role="tab"'), 3)
        self.assertIn('data-pr-tab="alpha" role="tab" aria-selected="true"', first["tabs"])
        self.assertIn('data-pr-tab="beta" role="tab" aria-selected="false"', first["tabs"])
        self.assertIn("pr-dot", first["tabs"])
        self.assertIn('>ALPHA <span class=\"dim\">1</span>', first["tabs"])
        self.assertIn('href="https://x/1"', first["body"])
        self.assertIn("#1 T1", first["body"])
        self.assertIn("pr-chip ready", first["body"])
        # MBT wall clock (fixed UTC-5), same helper as the header clock.
        self.assertEqual(first["stamp"], "updated 11-26 07:00 MBT")
        # Switching tabs persists the project and renders its rows.
        self.assertIn('data-pr-tab="gamma" role="tab" aria-selected="true"', out["second"]["tabs"])
        self.assertIn("#2 T2", out["second"]["body"])
        # A project that disappears falls back to the first tab.
        self.assertIn("#1 T1", out["fallback"])
        # A failed poll keeps the previous rows and surfaces the error.
        self.assertIn("#1 T1", out["stale"])
        self.assertIn("PRs unavailable", out["stale"])
        # Every project empty is one whole-panel empty state.
        self.assertEqual(out["emptyAll"], '<div class="empty">No open PRs</div>')
        # Hostile values are escaped and javascript: URLs never become anchors.
        hostile = out["hostile"]
        self.assertNotIn("<img", hostile["tabs"])
        self.assertNotIn("<b>", hostile["body"])
        self.assertNotIn("javascript:", hostile["body"])
        self.assertNotIn("href=", hostile["body"])
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", hostile["body"])
        self.assertIn("pr-chip ready", hostile["body"])

    def test_artifact_prefs_normalize_legacy_values(self):
        body = (
            "const out = {\n"
            "  vLegacy: artifactView('grid'), vRows: artifactView('rows'),\n"
            "  vBad: artifactView('rail'), vNull: artifactView(null),\n"
            "  tSm: artifactTile('sm'), tBig: artifactTile('lg'), tBad: artifactTile('huge'),\n"
            "  tabArchived: artifactTab('archived'), tabBad: artifactTab('segmented'),\n"
            "  countsNew: artifactCounts({ counts: { total: 3, inbox: 3, archived: 4 } }),\n"
            "  countsLegacy: artifactCounts({ counts: { total: 3 } }),\n"
            "  countsNone: artifactCounts(null)\n"
            "};\n"
            "console.log(JSON.stringify(out));\n"
        )
        out = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                       "// --8<-- end artifacts:pure",
                                       "const TOKEN = '';\n", body))
        self.assertEqual(out["vLegacy"], "tiled")
        self.assertEqual(out["vRows"], "list")
        self.assertEqual(out["vBad"], "tiled")
        self.assertEqual(out["vNull"], "tiled")
        self.assertEqual(out["tSm"], "small")
        self.assertEqual(out["tBig"], "large")
        self.assertEqual(out["tBad"], "large")
        self.assertEqual(out["tabArchived"], "archive")
        self.assertEqual(out["tabBad"], "inbox")
        self.assertEqual(out["countsNew"], {"inbox": 3, "archived": 4})
        self.assertEqual(out["countsLegacy"], {"inbox": 3, "archived": 0})
        self.assertEqual(out["countsNone"], {"inbox": 0, "archived": 0})

    @unittest.skipUnless(NODE, "node is required to exercise artifact rendering")
    def test_artifact_list_rows_escape_titles_and_offer_archive(self):
        prelude = (
            "const TOKEN = '';\n"
            "class El { constructor(tag) { this.tag = tag; this.children = [];\n"
            "  this.className = ''; this.dataset = {}; this.textContent = ''; this.attrs = {};\n"
            "  this.classList = { add: () => {}, contains: () => false, toggle: () => {},\n"
            "    remove: (c) => { this.className = this.className.split(' ')\n"
            "      .filter((x) => x !== c).join(' '); } }; }\n"
            "  append(...nodes) { nodes.forEach((n) => this.children.push(n)); }\n"
            "  appendChild(n) { this.children.push(n); }\n"
            "  replaceChildren(...nodes) { this.children = nodes.slice(); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; }\n"
            "  addEventListener() {}\n"
            "  get flat() { return [this].concat(this.children.flatMap((c) =>\n"
            "    c.flat ? c.flat : [c])); } }\n"
            "const document = { createElement: (t) => new El(t),\n"
            "  createTextNode: (t) => ({ text: String(t) }) };\n"
            "const box = new El('div'); const count = new El('span');\n"
            "const $ = (sel) => (sel === '#artifacts' ? box : count);\n"
            "const state = { artifacts: { items: [], next: '', total: 0, loading: false,\n"
            "  error: '', view: 'list', tile: 'large', tab: 'inbox',\n"
            "  counts: { inbox: 2, archived: 1 } } };\n"
            "const openArtifact = () => {}; const loadArtifacts = () => {};\n"
        )
        body = (
            "state.artifacts.items = [\n"
            "  { id: 'art-20261121-a1b2c3', title: '<img src=x onerror=alert(1)>',\n"
            "    type: 'image', mime: 'image/png', size: 1234567,\n"
            "    created_at: '2026-11-21T21:40:00Z', archived: false,\n"
            "    thumbnail_url: '/api/artifacts/art-20261121-a1b2c3/thumbnail' },\n"
            "  { id: 'art-20261121-a1b2c4', title: '<script>alert(2)</script>',\n"
            "    type: 'document', mime: 'application/pdf', size: 2048,\n"
            "    created_at: '2026-11-20T00:00:00Z', archived: true } ];\n"
            "state.artifacts.total = 2;\n"
            "renderArtifacts();\n"
            "const rows = box.flat.filter((n) => n.className === 'art-row');\n"
            "const titles = box.flat.filter((n) => n.className === 'art-row-title')\n"
            "  .map((n) => n.textContent);\n"
            "const archive = box.flat.filter((n) => n.className === 'art-archive');\n"
            "const dls = box.flat.filter((n) => n.className === 'art-row-dl');\n"
            "const lib = box.flat.filter((n) => n.className === 'art-library');\n"
            "console.log(JSON.stringify({ rows: rows.length, titles,\n"
            "  archive: archive.map((b) => [b.tag, b.textContent, b.attrs['aria-label']]),\n"
            "  dl: dls.map((a) => a.href), view: lib[0] && lib[0].dataset.view,\n"
            "  countLabel: count.textContent }));\n"
        )
        report = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                          "async function loadArtifacts", prelude, body))
        self.assertEqual(report["rows"], 2)
        self.assertEqual(report["titles"][0], "<img src=x onerror=alert(1)>")
        self.assertEqual(report["titles"][1], "<script>alert(2)</script>")
        self.assertEqual(report["archive"][0][0], "button")
        self.assertEqual(report["archive"][0][1], "Archive")
        self.assertEqual(report["archive"][1][1], "Unarchive")
        self.assertEqual(report["archive"][0][2],
                         "Archive <img src=x onerror=alert(1)>")
        self.assertEqual(report["dl"],
                         ["/api/artifacts/art-20261121-a1b2c3/download",
                          "/api/artifacts/art-20261121-a1b2c4/download"])
        self.assertEqual(report["view"], "list")
        self.assertEqual(report["countLabel"], "2")

    # ---- metrics panel ---------------------------------------------------
    def test_metrics_panel_has_window_tiles_chart_and_tables(self):
        self.assertIn('id="metrics-panel" data-panel="metrics" data-name="Metrics"', self.html)
        panel = self._block('<div class="panel" id="metrics-panel"',
                            '<div class="panel" id="history-panel"')
        self.assertIn('class="panel-head"', panel)
        self.assertIn('id="metrics-window" role="group" aria-label="Metrics time window"', panel)
        # Five windows, ascending, 7d the default pressed button.
        self.assertIn('data-days="1" aria-pressed="false" title="Show the last 1 day">1d',
                      panel)
        self.assertIn('data-days="3" aria-pressed="false" title="Show the last 3 days">3d',
                      panel)
        self.assertIn('data-days="7" aria-pressed="true"', panel)
        self.assertIn('data-days="30"', panel)
        self.assertIn('data-days="90"', panel)
        order = [panel.index('data-days="%d"' % d)
                 for d in (1, 3, 7, 30, 90)]
        self.assertEqual(order, sorted(order))
        self.assertEqual(panel.count('aria-pressed="true"'), 1)
        self.assertIn("const METRICS_WINDOWS = [1, 3, 7, 30, 90];", self.html)
        # A single-day window must not read "last 1 days".
        self.assertIn('function metricsDaysLabel(', self.html)
        self.assertIn('metricsDaysLabel(current)', self.html)
        self.assertIn('id="metrics" class="panel-body"', panel)
        self.assertIn('id="metrics-panel"', self.html)
        # The window reuses the API's days query param, clamped by metricsDays.
        self.assertIn('new URLSearchParams(location.search).get("days")', self.html)
        self.assertIn('next.searchParams.set("days"', self.html)
        self.assertIn('"/api/metrics?days=" + metrics.days', self.html)
        # One renderer per required region, all dependency-free.
        for call in ("renderMetricsTiles(vm)", "renderMetricsChart(vm)",
                     "renderMetricsAgents(vm)", "renderMetricsProjects(vm)",
                     'renderMetricsList("By model"',
                     'renderMetricsList("By task"', "renderMetricsFailures(vm)"):
            self.assertIn(call, self.html)
        # Bars per bucket, an x-axis of bucket starts, and the same legend.
        for needle in ("function metricsChartBars(", "metricsChartTicks(",
                       "metricsChartTitle(", "metricsChartBuckets(",
                       '"bar bar-" + seg.key', 'metricsText("div", "m-xaxis")',
                       '["cache", "Input (cache hit)"], ["input", "Input (cache miss)"]'):
            self.assertIn(needle, self.html)
        self.assertNotIn("metricsAreaPath", self.html)
        self.assertNotIn("metricsChartPoints", self.html)
        # PR #916 aligned the series window to its first bucket, so no bar
        # folds two dates; the folded-span helper must stay gone.
        self.assertNotIn("metricsFoldedSpan", self.html)
        self.assertIn(".m-chart .bar-input { fill: var(--accent); }", self.html)
        self.assertIn(".m-xaxis { display: grid;", self.html)
        self.assertIn("if (vm.chart.length) box.appendChild(renderMetricsChart(vm));",
                      self.html)
        self.assertIn("metricsSortRows", self.html)
        # Project/task rollups and durations are optional additions: parse both
        # the nested and flat shape, label one null percentile as an em dash.
        self.assertIn("function metricsDurationStats(", self.html)
        self.assertIn("function formatDuration(", self.html)
        self.assertIn("vm.tasksTotal > vm.tasks.length", self.html)
        self.assertIn('"By project"', self.html)
        self.assertIn('"Est. cost"', self.html)
        projects = self._block("function renderMetricsProjects", "function renderMetricsList")
        self.assertIn("formatUsd(row.estUsd)", projects)
        self.assertIn('row.estUsd == null ? "—" : formatUsd(row.estUsd)', projects)
        self.assertIn('" · est. " + formatUsd(vm.cost.estUsd) + " total"', projects)
        self.assertNotRegex(projects, r"innerHTML\s*=")
        self.assertIn('renderMetricsUnavailable(metrics.error)', self.html)
        self.assertIn('empty.id = "metrics-empty";', self.html)

    def test_metrics_panel_follows_panel_conventions(self):
        panel = self._block('<div class="panel" id="metrics-panel"',
                            '<div class="panel" id="history-panel"')
        # Same design tokens and mobile stack as every other panel.
        self.assertIn(".m-tile { border: 1px solid var(--line)", self.html)
        self.assertIn("background: var(--panel-2)", self.html)
        self.assertIn("@media (max-width: 600px)", self.html)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr))", self.html)
        # Five windows stay in one row and remain tappable at ~600px.
        self.assertIn("#metrics-window button { flex: 1 1 auto; padding: 6px 4px; }",
                      self.html)
        self.assertIn('class="seg" id="metrics-window"', panel)
        # Payload strings are set as text, never parsed as markup.
        self.assertIn("function metricsText(", self.html)
        self.assertIn("el.textContent = text;", self.html)
        self.assertNotIn('innerHTML = "<', self.html)
        render = self._block("function renderMetrics(", "async function loadMetrics(")
        self.assertNotRegex(render, r"innerHTML\s*=\s*[^;\s\"]")

    @unittest.skipUnless(NODE, "node is required to exercise metrics day labels")
    def test_metrics_days_helpers_accept_one_and_three(self):
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        js = block + r"""
console.log(JSON.stringify({
  one: metricsDays("1"), three: metricsDays("3"), seven: metricsDays("7"),
  bad: metricsDays("0"), huge: metricsDays("999"),
  oneLabel: metricsDaysLabel(1), threeLabel: metricsDaysLabel(3),
  windows: METRICS_WINDOWS
}));
"""
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {
            "one": 1, "three": 3, "seven": 7, "bad": 7, "huge": 7,
            "oneLabel": "1 day", "threeLabel": "3 days",
            "windows": [1, 3, 7, 30, 90],
        })

    @unittest.skipUnless(NODE, "node is required to exercise metrics mapping")
    def test_metrics_view_model_maps_payload_and_empty_state(self):
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        js = block + r"""
const payload = {
  window_days: 7,
  tokens: {input: 1000, output: 500, cache_read: 500, cache_write: 0, reasoning: 0},
  runs: {total: 9, by_status: {done: 8, failed: 1}},
  failures: {total: 2, by_class: {guard: 2}},
  daily: [
    {day: "2026-11-20", input: 600, output: 300, cache_read: 100},
    {day: "2026-11-21", input: 400, output: 200, cache_read: 400}
  ],
  agents: [
    {name: "ops", input_tokens: 700, output_tokens: 400, cache_read: 300, runs: 4,
     duration: {runs: 3, p50_seconds: 12, p90_seconds: 60}},
    {name: "frontend", input_tokens: 300, output_tokens: 100, cache_read: 200, runs: 2}
  ],
  models: [{model: "m1", tier: "fast", input_tokens: 900, output_tokens: 500,
            cache_read: 400, runs: 5}],
  projects: [{project: "proj/x", runs: 3, completed: 2, failed: 1, tasks: 1,
              tokens: {input: 1200, output: 600, cache_read: 100,
                       cache_write: 0, reasoning: 0},
              est_usd: 0.0425,
              duration: {runs: 2, p50_seconds: 30, p90_seconds: 90}}],
  tasks: [{message_id: "msg_1", project: "proj/x", subject: "Ship it", agent: "ops",
           runs: 2, completed: 1, failed: 1,
           tokens: {input: 1200, output: 600, cache_read: 100,
                    cache_write: 0, reasoning: 0},
           duration: {runs: 1, p50_seconds: 30, p90_seconds: null}}]
  , tasks_total: 12,
  durations: {overall: {runs: 5, p50_seconds: 12.5, p90_seconds: 120},
              by_agent: {}, by_project: {}}
};
const vm = metricsViewModel(payload);
const legacy = metricsViewModel({tasks: [{name: "old", input_tokens: 5}]});
const sorted = metricsSortRows(vm.agents, "total", -1).map((a) => [a.name, a.total]);
const empty = metricsViewModel({});
console.log(JSON.stringify({
  days: vm.days, total: vm.tokens.total, cacheShare: vm.cacheShare, runs: vm.runs,
  failureEntries: vm.failures.entries, daily: vm.daily.length, agents: vm.agents.length,
  models: vm.models.length, tasks: vm.tasks[0].total, sorted,
  projects: vm.projects.length, project: vm.projects[0].name,
  projectTotal: vm.projects[0].total, projectP50: vm.projects[0].duration.p50,
  projectEst: vm.projects[0].estUsd,
  legacyProjectEst: metricsViewModel({projects: [{project: "old", runs: 1}]})
    .projects[0].estUsd,
  task: vm.tasks[0].name, taskProject: vm.tasks[0].project, taskAgent: vm.tasks[0].agent,
  taskP50: vm.tasks[0].duration.p50, taskP90: vm.tasks[0].duration.p90,
  tasksTotal: vm.tasksTotal, overallP50: vm.duration.p50, agentP50: vm.agents[0].duration.p50,
  legacyTask: legacy.tasks[0].name, legacyTotal: legacy.tasks[0].total,
  legacyDuration: legacy.tasks[0].duration,
  empty: empty.empty, emptyDay: empty.days, emptyProjects: empty.projects.length,
  emptyDuration: empty.duration,
  k: formatTokens(1500), m: formatTokens(2000000),
  taskPct: formatDuration(12.5), minute: formatDuration(125),
  chart: vm.chart.length
}));
"""
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        self.assertEqual(got, {
            "days": 7, "total": 1500, "cacheShare": 33, "runs": 9,
            "failureEntries": [["guard", 2]], "daily": 2, "agents": 2, "models": 1,
            "tasks": 1800, "sorted": [["ops", 1100], ["frontend", 400]],
            "projects": 1, "project": "proj/x", "projectTotal": 1800, "projectP50": 30,
            "projectEst": 0.0425, "legacyProjectEst": None,
            "task": "Ship it", "taskProject": "proj/x", "taskAgent": "ops",
            "taskP50": 30, "taskP90": None, "tasksTotal": 12,
            "overallP50": 12.5, "agentP50": 12,
            "legacyTask": "old", "legacyTotal": 5, "legacyDuration": None,
            "empty": True, "emptyDay": 7, "emptyProjects": 0, "emptyDuration": None,
            "k": "1.5k", "m": "2M", "taskPct": "13s", "minute": "2m 5s",
            "chart": 2,
        })

    @unittest.skipUnless(NODE, "node is required to render the project table")
    def test_metrics_projects_table_renders_usd_column_and_legacy_dash(self):
        pure = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        helpers = self._block("function metricsBlock", "function metricsBar")
        prelude = pure + "\n" + helpers + r"""
function makeEl(tag) {
  return { tag, className: "", textContent: "", attrs: {}, children: [],
    setAttribute(k, v) { this.attrs[k] = String(v); },
    appendChild(el) { this.children.push(el); return el; } };
}
const document = { createElement: (tag) => makeEl(tag) };
"""
        body = r"""
const vm = metricsViewModel({window_days: 7,
  cost: {est_usd: 0.0123, est_usd_off_peak: 0.0100, est_usd_peak: 0.0023,
         basis: "mixed"},
  projects: [
    {project: "agents", runs: 2, completed: 1, failed: 1, tasks: 1,
     tokens: {input: 100, output: 50}, est_usd: 0.0123,
     duration: {runs: 1, p50_seconds: 12, p90_seconds: 60}},
    {project: "legacy", runs: 0, completed: 0, failed: 0, tasks: 0,
     tokens: {input: 0, output: 0}},
    {project: "<img src=x>", runs: 0, completed: 0, failed: 0, tasks: 0,
     tokens: {input: 0, output: 0}, est_usd: 0.0},
  ]});
const wrap = renderMetricsProjects(vm);
const textOf = (n) => (n.textContent || "") +
  (n.children || []).map(textOf).join("");
const all = [];
const walk = (n) => { all.push(n); (n.children || []).forEach(walk); };
walk(wrap);
console.log(JSON.stringify({
  headers: all.filter((n) => n.tag === "th").map((n) => n.textContent),
  caption: (all.find((n) => n.tag === "caption") || {}).textContent,
  rows: all.filter((n) => n.tag === "tr")
    .map((tr) => {
      const tds = (tr.children || []).filter((c) => c.tag === "td");
      if (!tds.length) return null;
      const name = ((tds[0].children || [])[0] || {}).textContent || "";
      return { name, cells: tds.map(textOf) };
    }).filter(Boolean),
}));
"""
        out = self._dock_js("function renderMetricsProjects", "function renderMetricsList",
                            prelude, body)
        report = json.loads(out)
        self.assertEqual(report["headers"], [
            "Project", "Runs", "Input (miss)", "Input (hit)", "Output", "Total",
            "Est. cost", "p50", "p90",
        ])
        self.assertEqual(report["caption"],
                         "Tokens, tasks, est. cost and wall-clock run duration per "
                         "project · est. $0.0123 total")
        by_name = {row["name"]: row["cells"] for row in report["rows"]}
        self.assertEqual(by_name["agents"][6], "$0.0123")
        self.assertEqual(by_name["legacy"][6], "—")
        self.assertEqual(by_name["<img src=x>"][6], "$0.0000")

    @unittest.skipUnless(NODE, "node is required to exercise the bar chart")
    def test_metrics_chart_buckets_follow_the_window(self):
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        js = block + r"""
function series(count, stepHours) {
  const start = Date.UTC(2026, 10, 20, 6, 0, 0);
  const rows = [];
  for (let i = 0; i < count; i += 1) {
    const t = new Date(start + i * stepHours * 3600 * 1000).toISOString();
    rows.push({ start: t, input: i === 0 ? 0 : 100, output: i === 0 ? 0 : 50,
                cache_read: i === 0 ? 0 : 20, runs: 1 });
  }
  return rows;
}
const vmOne = metricsViewModel({window_days: 1, series: series(24, 1)});
const vmThree = metricsViewModel({window_days: 3, series: series(18, 4)});
const vmSeven = metricsViewModel({window_days: 7, series: series(7, 24)});
const legacy = metricsViewModel({window_days: 1,
  daily: [{day: "2026-11-20", input: 10, output: 5, cache_read: 2}]});
const bars = metricsChartBars(vmThree.chart, 600, 130);
const flat = metricsChartBars(vmThree.chart, 600, 0);
console.log(JSON.stringify({
  one: vmOne.chart.length, three: vmThree.chart.length, seven: vmSeven.chart.length,
  seriesAlias: metricsSeriesRows({series: [{start: "2026-11-20T00:00:00Z",
    input_tokens: 4, output_tokens: 2, cache_read_tokens: 1}]})[0].total,
  noStart: metricsSeriesRows({series: [{input: 4}]}).length,
  legacy: legacy.chart.length, legacyStart: legacy.chart[0].start,
  titleOne: metricsChartTitle(1), titleThree: metricsChartTitle(3),
  titleSeven: metricsChartTitle(7),
  ticksOne: metricsChartTicks(vmOne.chart, "hour").filter(Boolean),
  ticksThree: metricsChartTicks(vmThree.chart, "dayhour").filter(Boolean),
  ticksSeven: metricsChartTicks(vmSeven.chart, "day").filter(Boolean),
  bars: bars.bars.length, segments: bars.bars[0].segments.length,
  zeroHeights: bars.bars[0].segments.map((s) => s.height),
  peak: metricsChartPeak(vmThree.chart), max: bars.max,
  totals: [vmThree.chart[0].total, vmThree.chart[1].total, vmThree.chart[2].total],
  flatMax: flat.max, flatBars: flat.bars.length,
  emptyTicks: metricsChartTicks([], "hour").length,
  emptyBars: metricsChartBars([], 600, 130).bars.length
}));
"""
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {
            "one": 24, "three": 18, "seven": 7, "seriesAlias": 6, "noStart": 0,
            "legacy": 1, "legacyStart": "2026-11-20T00:00:00-05:00",
            "titleOne": "Tokens per hour, last 1 day",
            "titleThree": "Tokens per 4 hours, last 3 days",
            "titleSeven": "Tokens per day, last 7 days",
            # Bucket starts are UTC; intraday ticks print in MBT, daily ticks
            # print the bucket's own calendar date.
            "ticksOne": ["01:00", "05:00", "09:00", "13:00", "17:00", "21:00"],
            "ticksThree": ["11-20 01:00", "11-20 13:00", "11-21 01:00",
                           "11-21 13:00", "11-22 01:00", "11-22 13:00"],
            "ticksSeven": ["11-20", "11-21", "11-22", "11-23", "11-24", "11-25",
                           "11-26"],
            # One stacked bar per bucket, never a growing cumulative line:
            # the first three buckets hold the same own-bucket total.
            "bars": 18, "segments": 3, "zeroHeights": [0, 0, 0],
            "peak": 150, "max": 150, "totals": [0, 150, 150],
            "flatMax": 150, "flatBars": 18, "emptyTicks": 0, "emptyBars": 0,
        })

    @unittest.skipUnless(NODE, "node is required to exercise chart labels")
    def test_metrics_chart_y_axis_and_tooltip_values(self):
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        js = block + r"""
function series(count, stepHours) {
  const start = Date.UTC(2026, 10, 20, 6, 0, 0);
  const rows = [];
  for (let i = 0; i < count; i += 1) {
    const t = new Date(start + i * stepHours * 3600 * 1000).toISOString();
    rows.push({ start: t, input: i === 0 ? 0 : 100, output: i === 0 ? 0 : 50,
                cache_read: i === 0 ? 0 : 20, runs: 1 });
  }
  return rows;
}
const bars = metricsChartBars(
  metricsViewModel({window_days: 3, series: series(18, 4)}).chart, 600, 130);
const full = metricsBarTooltip(bars.bars[1], "dayhour");
const tiny = metricsBarTooltip({start: "2026-11-20T04:00:00Z", total: 1001,
  segments: [{key: "input", value: 1000}, {key: "output", value: 1}]}, "dayhour");
console.log(JSON.stringify({
  y170: metricsChartYTicks(170),
  yZero: metricsChartYTicks(0),
  ySmall: metricsChartYTicks(1),
  yBig: metricsChartYTicks(1500000),
  tip: full,
  tipZero: metricsBarTooltip(bars.bars[0], "dayhour"),
  aria: metricsTooltipAria(full, "11-20 05:00 MBT"),
  ariaZero: metricsTooltipAria(null, "11-20 01:00 MBT"),
  anchors: [0, 1, 2, 3].map((i) => metricsTooltipAnchor(i, 4)),
  anchors24: [0, 11, 12, 23].map((i) => metricsTooltipAnchor(i, 24)),
  pctSum: full.segments.reduce((s, seg) => s + seg.percent, 0),
  tiny: tiny.segments.map((seg) => seg.text),
  tinyAria: metricsTooltipAria(tiny, "11-19 23:00 MBT")
}));
"""
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {
            "y170": [
                {"frac": 1, "value": 170, "label": "170", "place": "first"},
                {"frac": 0.5, "value": 85, "label": "85", "place": ""},
                {"frac": 0, "value": 0, "label": "0", "place": "last"},
            ],
            # No peak means no gutter labels, and a duplicated rendered label
            # (small peaks) is dropped rather than printed twice.
            "yZero": [],
            "ySmall": [
                {"frac": 1, "value": 1, "label": "1", "place": "first"},
                {"frac": 0, "value": 0, "label": "0", "place": "last"},
            ],
            "yBig": [
                {"frac": 1, "value": 1500000, "label": "1.5M", "place": "first"},
                {"frac": 0.5, "value": 750000, "label": "750k", "place": ""},
                {"frac": 0, "value": 0, "label": "0", "place": "last"},
            ],
            "tip": {
                "when": "11-20 05:00 MBT", "total": 150,
                "totalText": "150 tokens",
                # Every row keeps its absolute count and gains its share of
                # the stacked bar; rounding lands on the largest row so the
                # printed integers add up to exactly 100.
                "segments": [
                    {"key": "cache", "label": "Input (cache hit)", "value": 20,
                     "percent": 13, "percentText": "13%",
                     "text": "20 tokens · 13%"},
                    {"key": "input", "label": "Input (cache miss)", "value": 80,
                     "percent": 54, "percentText": "54%",
                     "text": "80 tokens · 54%"},
                    {"key": "output", "label": "Output", "value": 50,
                     "percent": 33, "percentText": "33%",
                     "text": "50 tokens · 33%"},
                ],
            },
            # A zero-height bucket stays tooltip-free: no invented 0 value.
            "tipZero": None,
            "aria": "11-20 05:00 MBT, 150 tokens (20 tokens · 13% "
                    "input (cache hit), 80 tokens · 54% input (cache miss), "
                    "50 tokens · 33% output)",
            "ariaZero": "11-20 01:00 MBT, no tokens",
            "anchors": ["start", "start", "end", "end"],
            "anchors24": ["start", "mid", "mid", "end"],
            "pctSum": 100,
            # A non-zero slice below half a percent reads "<1%", never "0%".
            "tiny": ["1k tokens · 100%", "1 tokens · <1%"],
            "tinyAria": "11-19 23:00 MBT, 1k tokens (1k tokens · 100% "
                        "input (cache miss), 1 tokens · <1% output)",
        })

    @unittest.skipUnless(NODE, "node is required to exercise chart labels")
    def test_metrics_daily_bars_print_the_server_date_and_never_fold_a_second_day(self):
        # Ground truth from home 2026-11-28 after ops PR #916: snapshot() starts
        # its run query at series[0].start, so the 7d window's first bucket is
        # the whole UTC day 11-22 (465,223,786 tokens) and nothing folds into
        # it. A daily bar must print the server's date key verbatim and hold
        # exactly that one row's tokens.
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        script = block + r"""
const day22 = {start: "2026-11-22T00:00:00Z", input: 454557906,
               input_cache_miss: 35447381, cache_read: 419110525,
               output: 7437267, reasoning: 3228613, total: 465223786};
const day23 = {start: "2026-11-23T00:00:00Z", input: 298220651,
               input_cache_miss: 22575851, cache_read: 275644800,
               output: 4837658, total: 305093546};
const day21 = {start: "2026-11-21T00:00:00Z", input: 413374027,
               input_cache_miss: 30156619, cache_read: 383217408,
               output: 6498350, reasoning: 2752809, total: 422625186};
const vm = metricsViewModel({window_days: 7, since: "2026-11-22T00:00:00Z",
                             series: [day22, day23]});
const bars = metricsChartBars(vm.chart, 600, 130);
const tip0 = metricsBarTooltip(bars.bars[0], "day");
const tip1 = metricsBarTooltip(bars.bars[1], "day");
const old = metricsChartBars(metricsSeriesRows({series: [day21, day22]}), 600, 130);
const oldTotals = old.bars.map((b) => metricsBarTooltip(b, "day").total);
console.log(JSON.stringify({
  ticks: metricsChartTicks(vm.chart, "day"),
  when0: tip0.when, total0: tip0.total, totalText0: tip0.totalText,
  segs0: tip0.segments.map((s) => [s.key, s.value, s.text]),
  pctSum0: tip0.segments.reduce((s, seg) => s + seg.percent, 0),
  when1: tip1.when, total1: tip1.total,
  hasSpan: bars.bars.map((b) => "span" in b),
  oldTotals,
  dayKey: metricsTickLabel("2026-11-21T00:00:00Z", "day"),
  hourTip: metricsBarTooltip({start: "2026-11-21T00:00:00Z", total: 1,
    segments: [{key: "output", value: 1}]}, "hour").when,
  ticksThree: metricsChartTicks(metricsSeriesRows({series: [
    {start: "2026-11-22T00:00:00Z", total: 1},
    {start: "2026-11-22T04:00:00Z", total: 1}]}), "dayhour")
}));
"""
        out = subprocess.run([NODE, "-e", script], capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        # A daily bucket prints the date it was keyed with, never a span and
        # never the previous MBT day.
        self.assertEqual(got["ticks"], ["11-22", "11-23"])
        self.assertEqual(got["dayKey"], "11-21")
        self.assertEqual(got["when0"], "11-22")
        self.assertEqual(got["when1"], "11-23")
        # The first bar holds exactly the 465.2M row, not that row plus 11-21.
        self.assertEqual(got["total0"], 465223786)
        self.assertEqual(round(got["total0"] / 1e6, 1), 465.2)
        self.assertEqual(got["totalText0"], "465M tokens")
        self.assertEqual(got["total1"], 305093546)
        self.assertEqual(got["segs0"], [["cache", 419110525, "419M tokens · 90%"],
                                        ["input", 35447381, "35M tokens · 8%"],
                                        ["output", 7437267, "7.4M tokens · 2%"]])
        self.assertEqual(got["pctSum0"], 100)
        # The span field is gone, so no bar can carry a second date's copy.
        self.assertEqual(got["hasSpan"], [False, False])
        # Two daily rows stay two bars, each with its own total.
        self.assertEqual(got["oldTotals"], [422625186, 465223786])
        # Intraday buckets are instants and keep the MBT label.
        self.assertEqual(got["hourTip"], "19:00 MBT")
        self.assertEqual(got["ticksThree"], ["11-21 19:00", "11-21 23:00"])

    @unittest.skipUnless(NODE, "node is required to render the chart")
    def test_metrics_chart_renders_server_dates_and_no_mbt_claim_for_days(self):
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        render = self._block("function metricsText(", "function metricsSortHeader(")
        prelude = r"""
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.className = "";
    this.dataset = {}; this.style = {}; this.attrs = {}; this.events = {};
    this.textContent = ""; this.hidden = false; }
  appendChild(n) { this.children.push(n); return n; }
  append(...ns) { ns.forEach((n) => this.children.push(n)); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(t, f) { (this.events[t] = this.events[t] || []).push(f); }
  fire(t) { (this.events[t] || []).forEach((f) => f()); }
  get flat() { return [this].concat(this.children.flatMap(
    (c) => (c.flat ? c.flat : [c]))); }
}
const document = { createElement: (t) => new El(t),
  createElementNS: (ns, t) => new El(t),
  createTextNode: (t) => ({ text: String(t), children: [],
    get flat() { return [this]; } }) };
const metricsBlock = (text) => {
  const wrap = document.createElement("section");
  wrap.title = text;
  return wrap;
};
"""
        body = r"""
const chart = metricsSeriesRows({series: [
  {start: "2026-11-22T00:00:00Z", input: 454557906, input_cache_miss: 35447381,
   cache_read: 419110525, output: 7437267, total: 465223786},
  {start: "2026-11-23T00:00:00Z", input: 298220651, input_cache_miss: 22575851,
   cache_read: 275644800, output: 4837658, total: 305093546}]});
const wrap = renderMetricsChart({days: 7, chart, cost: null});
const flat = wrap.flat;
const axis = flat.find((n) => n.className === "m-xaxis");
const hits = flat.filter((n) => n.className === "m-hit");
const tip = flat.find((n) => n.getAttribute
  && n.getAttribute("role") === "tooltip");
const svg = flat.find((n) => n.tag === "svg");
const note = flat.find((n) => n.className === "m-chart-note");
hits[0].fire("mouseenter");
const textOf = (cls) => tip.children.find(
  (c) => c.className === cls).textContent;
const rowsBox = tip.children.find((c) => c.className === "" &&
  c.children.some((r) => r.className === "m-tip-row"));
console.log(JSON.stringify({
  xlabels: axis.children.map((s) => s.textContent),
  aria: hits.map((h) => h.getAttribute("aria-label")),
  svgAria: svg.getAttribute("aria-label"),
  tipWhen: textOf("m-tip-when"), tipTotal: textOf("m-tip-total"),
  tipRows: rowsBox.children.map((r) => r.children.map((s) => s.textContent)),
  note: note.textContent
}));
"""
        out = subprocess.run([NODE, "-e", block + render + prelude + body],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        # The first bar is the server's 11-22 date key, with that row's total;
        # no bar prints a second date or an arrow span.
        self.assertEqual(got["xlabels"], ["11-22", "11-23"])
        self.assertEqual(got["tipWhen"], "11-22")
        self.assertEqual(got["tipTotal"], "465M tokens")
        # Hover rows pair the absolute count with the slice's share of the bar.
        self.assertEqual(got["tipRows"], [
            ["Input (cache hit)", "419M tokens · 90%"],
            ["Input (cache miss)", "35M tokens · 8%"],
            ["Output", "7.4M tokens · 2%"],
        ])
        self.assertEqual(got["aria"][0], "11-22, 465M tokens "
                         "(419M tokens · 90% input (cache hit), "
                         "35M tokens · 8% input (cache miss), "
                         "7.4M tokens · 2% output)")
        # Daily dates carry no MBT claim: the bars plot server calendar days.
        self.assertEqual(got["svgAria"], "Tokens per day, last 7 days: "
                         "2 buckets, peak 465M tokens per day.")
        self.assertEqual(got["note"], "Each bar is one day · peak 465M")

    @unittest.skipUnless(NODE, "node is required to exercise MBT labels")
    def test_metrics_times_render_in_manitoba_standard_time(self):
        # Manitoba Standard Time is fixed UTC-5 year-round, so every intraday
        # label is a plain shift of the UTC bucket start: no host or browser
        # zone. A daily bucket start is a date key, not an instant, so the day
        # axis keeps the date the API keyed it with.
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        script = block + r"""
const starts = ["2026-11-20T03:30:00Z", "2026-11-21T00:00:00Z",
                "2026-05-31T04:59:00Z"];
console.log(JSON.stringify({
  clock: metricsZoneClock(new Date("2026-11-20T03:30:00Z")),
  clockSpring: metricsZoneClock("2026-05-31T04:59:00Z"),
  parts: starts.map(metricsBucketParts),
  hour: starts.map((s) => metricsTickLabel(s, "hour")),
  dayhour: starts.map((s) => metricsTickLabel(s, "dayhour")),
  day: starts.map((s) => metricsTickLabel(s, "day")),
  tip: metricsBarTooltip({start: "2026-11-21T00:00:00Z", total: 1,
    segments: [{key: "output", value: 1}]}, "day").when,
  offset: METRICS_TZ_OFFSET_MS, label: METRICS_TZ_LABEL,
  legacy: metricsDailyBuckets([{day: "2026-11-20", input: 1}])[0].start
}));
"""
        reports = []
        for tz in ("UTC", "America/New_York"):
            out = subprocess.run([NODE, "-e", script], capture_output=True,
                                 text=True, timeout=30,
                                 env=dict(os.environ, TZ=tz))
            self.assertEqual(out.returncode, 0, out.stderr)
            reports.append(json.loads(out.stdout))
        # Identical on a UTC host and on the not-yet-rebased New York host.
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0], {
            "clock": "22:30:00 MBT", "clockSpring": "23:59:00 MBT",
            "parts": [
                {"month": "Nov", "day": 19, "hour": 22, "minute": 30},
                {"month": "Nov", "day": 20, "hour": 19, "minute": 0},
                {"month": "May", "day": 30, "hour": 23, "minute": 59},
            ],
            "hour": ["22:30", "19:00", "23:59"],
            "dayhour": ["11-19 22:30", "11-20 19:00", "05-30 23:59"],
            "day": ["11-20", "11-21", "05-31"],
            "tip": "11-21",
            "offset": -18000000, "label": "MBT",
            "legacy": "2026-11-20T00:00:00-05:00",
        })
        # The zone copy is kept for intraday buckets only; daily bars print
        # calendar dates, so they never claim an MBT axis.
        render = self._block("function renderMetricsChart", "function metricsSortHeader")
        self.assertIn('spec.axis === "day" ? "" : " (" + METRICS_TZ_LABEL + ")"', render)
        self.assertIn('", times " + METRICS_TZ_LABEL + "."', render)
        self.assertNotIn(" UTC", render)
        self.assertIn('aria-label="Manitoba Standard Time (MBT)"', self.html)

    def test_no_human_time_renders_in_utc_or_host_zone(self):
        # Every instant goes through fmtMBT (fixed UTC-5): no browser-zone
        # formatter and no bare UTC label may reach a human.
        self.assertNotIn("toLocale", self.html)
        self.assertNotIn('" UTC"', self.html)
        self.assertIn('const MBT_TZ_LABEL = "MBT";', self.html)
        # Intl is tolerated only for peak-window state, with an explicit zone.
        for match in re.finditer(r"new Intl\.DateTimeFormat\(", self.html):
            self.assertIn("timeZone:",
                          self.html[match.start():match.start() + 400])

    @unittest.skipUnless(NODE, "node is required to prove host-zone independence")
    def test_human_times_ignore_the_host_timezone(self):
        # Same instant, three host zones: every label must stay identical,
        # which proves the render is offset-based rather than host-based.
        block = (self._block("// --8<-- mbt:pure", "// --8<-- end mbt:pure")
                 + "\n" + self._block("function queueDeferWake", "function queueDeferModel")
                 + "\n" + self._block("function artifactDate", "function artifactTitle"))
        script = block + r"""
console.log(JSON.stringify({
  clock: fmtMBT("2026-11-20T03:30:00Z", "clock"),
  seconds: fmtMBT("2026-11-20T03:30:00Z", "seconds"),
  date: fmtMBT("2026-11-20T03:30:00Z", "date"),
  datetime: fmtMBT("2026-11-20T03:30:00Z", "datetime"),
  long: fmtMBT("2026-11-20T03:30:00Z", "long"),
  peak: fmtMBT("2026-11-25T14:00:00Z", "clock"),
  defer: queueDeferWake("2026-11-26T09:00:00Z"),
  artifact: artifactDate("2026-11-20T03:30:00Z"),
  badArtifact: artifactDate("not-a-date"),
  badDefer: queueDeferWake("")
}));
"""
        for tz in ("UTC", "America/New_York", "Asia/Tokyo"):
            out = subprocess.run([NODE, "-e", script], capture_output=True,
                                 text=True, timeout=30,
                                 env=dict(os.environ, TZ=tz))
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout), {
                "clock": "22:30 MBT", "seconds": "22:30:00 MBT",
                "date": "11-19", "datetime": "11-19 22:30 MBT",
                "long": "Nov 19, 2026 MBT", "peak": "09:00 MBT",
                "defer": "11-26 04:00 MBT",
                "artifact": "Nov 19, 2026 MBT",
                "badArtifact": "unknown date", "badDefer": "",
            })

    def test_metrics_chart_renders_y_axis_labels_and_edge_safe_tooltips(self):
        # Y labels are HTML beside the plot, never stretched SVG text.
        for needle in ('metricsText("div", "m-yaxis")',
                       "metricsChartYTicks(max)",
                       ".m-yaxis { position: relative;",
                       ".m-chart-body { display: grid;",
                       ".m-yaxis span.last { transform: translateY(-100%); }",
                       ".m-yaxis { font-size: 9px; min-width: 22px; }"):
            self.assertIn(needle, self.html)
        # Every bucket gets a focusable hit target wired to an HTML tooltip.
        for needle in ('metricsText("div", "m-hits")',
                       'metricsText("div", "m-tip")',
                       'tip.setAttribute("role", "tooltip")',
                       "tip.hidden = true",
                       '"m-tip " + metricsTooltipAnchor',
                       'btn.setAttribute("aria-label"',
                       "metricsTooltipAria(",
                       "btn.addEventListener(\"focus\"",
                       ".m-tip.start { left: 0; }",
                       ".m-tip.end { right: 0; }",
                       ".m-hit:focus-visible { outline: 2px solid var(--accent);"):
            self.assertIn(needle, self.html)
        render = self._block("function renderMetricsChart(",
                             "function metricsSortHeader(")
        # Tooltip and label copy is textContent only; payload strings are never
        # parsed as markup, and empty buckets never open a tooltip.
        self.assertNotRegex(render, r"innerHTML\s*=")
        self.assertIn("if (!info) { hide(); return; }", render)
        self.assertIn("plot.appendChild(hits);", render)
        # The x-axis stays under the bars, inside the plot column.
        self.assertIn("plot.appendChild(axis);", render)


    @unittest.skipUnless(NODE, "node is required to exercise cost tooltips")
    def test_metrics_chart_shows_server_estimated_cost_per_bar_and_total(self):
        # The panel never owns the DeepSeek rate table: it only formats the
        # server's per-bucket USD and the window cost summary.
        for needle in (".m-tip .m-tip-cost {", "function formatUsd(",
                       "function metricsCost(", "function metricsBucketBasis(",
                       "cost: metricsCost(data.cost)", "tipCost.textContent = info.costText",
                       "tipCost.hidden = !info.costText",
                       'tile(formatUsd(vm.cost.estUsd), "Est. cost"',
                       '" basis · off-peak " + formatUsd(vm.cost.offPeak)',
                       '" · est. " + formatUsd(vm.cost.estUsd) + " total"',
                       "formatUsd(bar.estUsd)"):
            self.assertIn(needle, self.html)
        # No pricing constants or rate arithmetic in the client.
        self.assertNotIn("0.003", self.html)
        self.assertNotIn("0.15", self.html)
        block = self._block("// --8<-- metrics:pure", "// --8<-- end metrics:pure")
        js = block + r"""
const vm = metricsViewModel({window_days: 3, cost: {est_usd: 0.0123,
  est_usd_off_peak: 0.0100, est_usd_peak: 0.0023, basis: "mixed"},
  series: [
    {start: "2026-11-20T00:00:00Z", input: 100, output: 50, cache_read: 20,
     input_cache_miss: 80, total: 150, runs: 2, est_usd: 0.0123,
     est_usd_off_peak: 0.0100, est_usd_peak: 0.0023, peak_runs: 1,
     off_peak_runs: 1},
    {start: "2026-11-20T04:00:00Z", input: 0, output: 0, cache_read: 0,
     input_cache_miss: 0, total: 0, runs: 0, est_usd: 0.0, peak_runs: 0,
     off_peak_runs: 0},
  ]});
const bars = metricsChartBars(vm.chart, 600, 130);
const full = metricsBarTooltip(bars.bars[0], "dayhour");
console.log(JSON.stringify({
  cost: vm.cost,
  costText: full.costText,
  aria: metricsTooltipAria(full, "11-19 19:00 MBT"),
  zero: metricsBarTooltip(bars.bars[1], "dayhour"),
  legacy: (() => { const tip = metricsBarTooltip({start: "2026-11-20T00:00:00Z",
    total: 3, segments: [{key: "output", value: 3}]}, "day");
    return Object.prototype.hasOwnProperty.call(tip, "costText"); })(),
}));
"""
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {
            "cost": {"estUsd": 0.0123, "offPeak": 0.01, "peak": 0.0023,
                     "basis": "mixed", "model": ""},
            "costText": "est. $0.0123 (mixed basis)",
            "aria": "11-19 19:00 MBT, 150 tokens (20 tokens · 13% "
                    "input (cache hit), 80 tokens · 54% input (cache miss), "
                    "50 tokens · 33% output), est. $0.0123 (mixed basis)",
            "zero": None,
            # Older payloads keep the original tooltip shape: no invented price.
            "legacy": False,
        })

    # ---- auto-refresh (artifacts + metrics) ------------------------------
    def test_panels_auto_refresh_without_reload(self):
        self.assertIn("const PANEL_POLL_MS = 5000;", self.html)
        self.assertIn('document.addEventListener("visibilitychange"', self.html)
        self.assertIn('window.addEventListener("focus"', self.html)
        # No page reload or navigation: the refresh is data-only.
        self.assertNotIn("location.reload", self.html)
        poller = self._block("// --8<-- panel-refresh:pure",
                             "// --8<-- end panel-refresh:pure")
        # One timer, replaced on tab/mode switches instead of stacking.
        self.assertIn("function syncPanelPoller()", poller)
        self.assertIn("stopPanelPoller();", poller)
        self.assertIn("syncPanelPoller();", self.html)
        self.assertIn("loadArtifacts({ reset: true, silent: true })", poller)
        # Metrics keep their throttle; only focus/resume forces a read.
        self.assertIn("loadMetrics({ force: force })", poller)

    @unittest.skipUnless(NODE, "node is required to exercise the panel poller")
    def test_poller_is_bounded_and_pauses_when_hidden(self):
        prelude = (
            "const log = { timers: [], cleared: 0, loads: [], metrics: [], handlers: {} };\n"
            "let panelShown = true;\n"
            "const document = { hidden: false, activeElement: null,\n"
            "  addEventListener(t, fn) { log.handlers[t] = fn; } };\n"
            "const window = { addEventListener(t, fn) { log.handlers['win:' + t] = fn; } };\n"
            "const dock = { mode: 'tabs', hidden: [], tab: 'artifacts' };\n"
            "function panelVisible() { return panelShown; }\n"
            "function loadArtifacts(opts) { log.loads.push(opts); }\n"
            "function loadMetrics(opts) { log.metrics.push(opts || {}); }\n"
            "let tick = null;\n"
            "function setInterval(fn, ms) { tick = fn; log.timers.push(ms); return log.timers.length; }\n"
            "function clearInterval() { log.cleared += 1; tick = null; }\n"
        )
        body = (
            "initPanelRefresh();\n"
            "const ms = log.timers[0];\n"
            "const armed = log.timers.length;\n"
            "tick();\n"
            "const first = { loads: log.loads.length, metrics: log.metrics.length,\n"
            "  silent: log.loads[0].silent, reset: log.loads[0].reset,\n"
            "  force: Boolean(log.metrics[0].force) };\n"
            "syncPanelPoller();\n"
            "const restacked = log.timers.length;\n"
            "document.hidden = true;\n"
            "log.handlers.visibilitychange();\n"
            "const hidden = { loads: log.loads.length, metrics: log.metrics.length, tick };\n"
            "document.hidden = false;\n"
            "log.handlers.visibilitychange();\n"
            "const resumed = { loads: log.loads.length, metrics: log.metrics.length,\n"
            "  forced: Boolean(log.metrics[log.metrics.length - 1].force),\n"
            "  timers: log.timers.length, armed: tick !== null };\n"
            "panelShown = false; syncPanelPoller();\n"
            "const off = { timers: log.timers.length, cleared: log.cleared, armed: tick !== null };\n"
            "panelShown = true; syncPanelPoller();\n"
            "const on = { timers: log.timers.length, cleared: log.cleared, armed: tick !== null };\n"
            "console.log(JSON.stringify({ ms, armed, first, restacked, hidden, resumed, off, on }));\n"
        )
        report = json.loads(self._dock_js("// --8<-- panel-refresh:pure",
                                          "// --8<-- end panel-refresh:pure",
                                          prelude, body))
        # Bounded cadence: a few seconds, never the 3s overview tick either.
        self.assertGreaterEqual(report["ms"], 3000)
        self.assertLessEqual(report["ms"], 10000)
        self.assertEqual(report["armed"], 1)
        # The timer actually fires and reads both panels, artifacts silently.
        self.assertEqual((report["first"]["loads"], report["first"]["metrics"]), (1, 1))
        self.assertTrue(report["first"]["silent"])
        self.assertTrue(report["first"]["reset"])
        self.assertFalse(report["first"]["force"])
        # Same visible set -> the existing timer is kept, never duplicated.
        self.assertEqual(report["restacked"], 1)
        # Hidden tab: timer stopped, zero requests.
        self.assertEqual(report["hidden"]["loads"], report["first"]["loads"])
        self.assertEqual(report["hidden"]["metrics"], report["first"]["metrics"])
        self.assertIsNone(report["hidden"]["tick"])
        # Returning to visible: immediate refresh, metrics forced.
        self.assertEqual(report["resumed"]["loads"], report["first"]["loads"] + 1)
        self.assertEqual(report["resumed"]["metrics"], report["first"]["metrics"] + 1)
        self.assertTrue(report["resumed"]["forced"])
        self.assertEqual(report["resumed"]["timers"], 2)
        self.assertTrue(report["resumed"]["armed"])
        # Panel switch off/on replaces the one timer instead of stacking.
        self.assertEqual(report["off"]["cleared"], 2)
        self.assertFalse(report["off"]["armed"])
        self.assertEqual(report["on"]["timers"], report["off"]["timers"] + 1)
        self.assertTrue(report["on"]["armed"])

    @unittest.skipUnless(NODE, "node is required to exercise artifact polling")
    def test_polling_an_unchanged_artifact_page_does_not_touch_the_dom(self):
        prelude = (
            "const TOKEN = '';\n"
            "class El { constructor(tag) { this.tag = tag; this.children = [];\n"
            "  this.className = ''; this.dataset = {}; this.textContent = ''; this.attrs = {};\n"
            "  this.classList = { add: () => {}, contains: () => false, toggle: () => {},\n"
            "    remove: (c) => { this.className = this.className.split(' ')\n"
            "      .filter((x) => x !== c).join(' '); } }; }\n"
            "  append(...nodes) { nodes.forEach((n) => this.children.push(n)); }\n"
            "  appendChild(n) { this.children.push(n); }\n"
            "  replaceChildren(...nodes) { box.paints += 1; this.children = nodes.slice(); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; }\n"
            "  addEventListener() {}\n"
            "  get flat() { return [this].concat(this.children.flatMap((c) =>\n"
            "    c.flat ? c.flat : [c])); } }\n"
            "const document = { createElement: (t) => new El(t),\n"
            "  createTextNode: (t) => ({ text: String(t) }) };\n"
            "const box = new El('div'); box.paints = 0;\n"
            "const count = new El('span');\n"
            "const $ = (sel) => (sel === '#artifacts' ? box : count);\n"
            "const state = { artifacts: { items: [], next: '', total: 0, loading: false,\n"
            "  error: '', sig: '' } };\n"
            "const openArtifact = () => {}; const loadArtifacts = () => {};\n"
        )
        body = (
            "const one = { items: [{ id: 'art-20261121-a1b2c3', title: 'One', type: 'document' }],\n"
            "  total: 1, next: '' };\n"
            "const first = mergeArtifactPage(state.artifacts, artifactList(one));\n"
            "renderArtifacts();\n"
            "const painted = box.paints;\n"
            "const rows = box.children.slice();\n"
            "const again = mergeArtifactPage(state.artifacts, artifactList(one));\n"
            "if (again) renderArtifacts();\n"
            "const untouched = { paints: box.paints, same: box.children.length === rows.length &&\n"
            "  box.children.every((c, i) => c === rows[i]) };\n"
            "const two = { items: [{ id: 'art-20261122-b2c3d4', title: 'Two', type: 'image' },\n"
            "  { id: 'art-20261121-a1b2c3', title: 'One', type: 'document' }], total: 2, next: '' };\n"
            "const changed = mergeArtifactPage(state.artifacts, artifactList(two));\n"
            "if (changed) renderArtifacts();\n"
            "console.log(JSON.stringify({ first, painted, again, untouched, changed,\n"
            "  total: state.artifacts.total, ids: state.artifacts.items.map((r) => r.id),\n"
            "  cards: box.flat.filter((n) => n.className === 'art-card').length,\n"
            "  countLabel: count.textContent }));\n"
        )
        report = json.loads(self._dock_js("// --8<-- artifacts:pure",
                                          "async function loadArtifacts",
                                          prelude + self._block("function artifactNode",
                                                               "async function loadArtifacts"),
                                          body))
        self.assertTrue(report["first"])
        self.assertEqual(report["painted"], 1)
        # Unchanged payload: no re-render, same nodes, no duplicate rows.
        self.assertFalse(report["again"])
        self.assertEqual(report["untouched"]["paints"], report["painted"])
        self.assertTrue(report["untouched"]["same"])
        # Changed payload: one in-place re-render with the new row first.
        self.assertTrue(report["changed"])
        self.assertEqual(report["total"], 2)
        self.assertEqual(report["ids"],
                         ["art-20261122-b2c3d4", "art-20261121-a1b2c3"])
        self.assertEqual(report["cards"], 2)
        self.assertEqual(report["countLabel"], "2")


    # ---- panel token: a reload without ?token= must still reach the API ----

    _TOKEN_PRELUDE = (
        'const store = new Map();\n'
        'const localStorage = {\n'
        '  getItem: (k) => (store.has(k) ? store.get(k) : null),\n'
        '  setItem: (k, v) => store.set(k, String(v)),\n'
        '  removeItem: (k) => store.delete(k),\n'
        '};\n'
    )

    def _token_block(self) -> str:
        return self._block("// --8<-- panel-token:pure", "// --8<-- end panel-token:pure")

    @unittest.skipUnless(NODE, "node is required to exercise the token bootstrap")
    def test_panel_token_persists_for_a_reload_without_the_query(self):
        prelude = self._TOKEN_PRELUDE + 'const location = { search: "?token=abc123" };\n'
        first = self._dock_js(
            "// --8<-- panel-token:pure", "// --8<-- end panel-token:pure",
            prelude,
            'console.log(JSON.stringify({ token: TOKEN, saved: store.get("agents.web.token.v1") }));\n',
        )
        report = json.loads(first)
        self.assertEqual(report["token"], "abc123")
        self.assertEqual(report["saved"], "abc123")
        # Same stored profile, no query string: the saved token is used.
        prelude = (self._TOKEN_PRELUDE
                   + 'store.set("agents.web.token.v1", "abc123");\n'
                   + 'const location = { search: "" };\n')
        second = self._dock_js(
            "// --8<-- panel-token:pure", "// --8<-- end panel-token:pure", prelude,
            'console.log(TOKEN);\n',
        )
        self.assertEqual(second.strip(), "abc123")
        # A URL token wins over the stored one (rotation) and replaces it.
        prelude = (self._TOKEN_PRELUDE
                   + 'store.set("agents.web.token.v1", "old");\n'
                   + 'const location = { search: "?token=new" };\n')
        third = self._dock_js(
            "// --8<-- panel-token:pure", "// --8<-- end panel-token:pure", prelude,
            'console.log(JSON.stringify([TOKEN, store.get("agents.web.token.v1")]));\n',
        )
        self.assertEqual(json.loads(third), ["new", "new"])

    @unittest.skipUnless(NODE, "node is required to exercise the token stripping")
    def test_panel_token_is_stripped_from_the_address_bar(self):
        prelude = (
            self._TOKEN_PRELUDE
            + 'const location = { search: "?token=abc123&tab=inbox", pathname: "/panel",\n'
            + '                   hash: "#queue" };\n'
            + 'let replaced = null;\n'
            + 'const history = { replaceState: (a, b, url) => { replaced = url; } };\n'
        )
        out = self._dock_js(
            "// --8<-- panel-token:pure", "// --8<-- end panel-token:pure", prelude,
            'console.log(JSON.stringify({ url: replaced, saved: store.get("agents.web.token.v1") }));\n',
        )
        report = json.loads(out)
        # Other params and the routing hash survive; the token does not.
        self.assertEqual(report["url"], "/panel?tab=inbox#queue")
        self.assertEqual(report["saved"], "abc123")
        # A token-less load must not rewrite the address bar.
        prelude = (self._TOKEN_PRELUDE
                   + 'store.set("agents.web.token.v1", "abc123");\n'
                   + 'const location = { search: "", pathname: "/panel", hash: "" };\n'
                   + 'let replaced = null;\n'
                   + 'const history = { replaceState: (a, b, url) => { replaced = url; } };\n')
        out = self._dock_js(
            "// --8<-- panel-token:pure", "// --8<-- end panel-token:pure", prelude,
            'console.log(String(replaced));\n',
        )
        self.assertEqual(out.strip(), "null")

    @unittest.skipUnless(NODE, "node is required to exercise the api 401 path")
    def test_api_401_shows_a_token_hint_and_success_clears_it(self):
        prelude = (
            'const authBox = { textContent: "", hidden: true };\n'
            'function $(sel) { return sel === "#auth" ? authBox : null; }\n'
            'function headers() { return {}; }\n'
            'const AUTH_HELP = "open with ?token=…";\n'
            'let calls = 0;\n'
            'async function fetch() {\n'
            '  calls += 1;\n'
            '  return calls === 1\n'
            '    ? { ok: false, status: 401, json: async () => ({}) }\n'
            '    : { ok: true, status: 200, json: async () => ({ ok: true }) };\n'
            '}\n'
        )
        body = (
            '(async () => {\n'
            '  let status = 0;\n'
            '  try { await api("/api/overview"); } catch (e) { status = e.status; }\n'
            '  const shown = { status, hidden: authBox.hidden, text: authBox.textContent };\n'
            '  await api("/api/overview");\n'
            '  console.log(JSON.stringify({ shown, cleared: authBox.hidden, text: authBox.textContent }));\n'
            '})();\n'
        )
        out = self._dock_js("function setAuthNotice", "async function post(", prelude, body)
        report = json.loads(out)
        self.assertEqual(report["shown"]["status"], 401)
        self.assertFalse(report["shown"]["hidden"])
        self.assertIn("?token=", report["shown"]["text"])
        self.assertTrue(report["cleared"])
        self.assertEqual(report["text"], "")

    @unittest.skipUnless(NODE, "node is required to exercise the 401 render")
    def test_unauthorized_overview_explains_the_empty_panels(self):
        prelude = (
            'const nodes = {\n'
            '  "#health": { textContent: "", className: "" },\n'
            '  "#messages": { children: [], set innerHTML(v) { this.children = []; },\n'
            '                 appendChild(c) { this.children.push(c); } },\n'
            '};\n'
            'function $(sel) { return nodes[sel] || null; }\n'
            'const document = { createElement: (tag) => ({ tag, className: "", textContent: "" }) };\n'
            'const state = { overview: null, metrics: {} };\n'
            'function api() { const e = new Error("x -> 401"); e.status = 401; return Promise.reject(e); }\n'
            'function loadQueue() {} function loadBacklog() {} function loadHistory() {}\n'
            'function loadMetrics() {} function syncFollowSubject() {} function renderOverview() {}\n'
            'function loadOutboxAcks() {}\n'
        )
        body = (
            '(async () => {\n'
            '  await loadOverview();\n'
            '  const empty = nodes["#messages"].children[0];\n'
            '  console.log(JSON.stringify({ health: nodes["#health"].textContent,\n'
            '    cls: nodes["#health"].className, msg: empty && empty.textContent }));\n'
            '})();\n'
        )
        out = self._dock_js("function markUnauthenticated", "function eventNode", prelude, body)
        report = json.loads(out)
        self.assertEqual(report["health"], "token required")
        self.assertIn("bad", report["cls"])
        self.assertIn("?token=", report["msg"])

    @unittest.skipUnless(NODE, "node is required to exercise inbox filters")
    def test_inbox_filters_keep_an_escape_hatch_when_poisoned(self):
        prelude = self._TOKEN_PRELUDE
        prelude += (
            'const msgs = [{ state: "queued", category: "work" },\n'
            '              { state: "needs_input", category: "human" },\n'
            '              { state: "done", category: "report" }];\n'
            'function report(messages) {\n'
            '  const statuses = loadStatusFilters();\n'
            '  const cats = loadCategoryFilters();\n'
            '  const shown = messages.filter((m) => messagePassesFilters(m, statuses)\n'
            '    && messagePassesCategory(m, cats));\n'
            '  return { shown: shown.length, anyStatusOn: anyStatusOn(statuses),\n'
            '           hiddenCats: hiddenCategories(cats).length, allCats: allCategoriesOn(cats) };\n'
            '}\n'
        )
        body = (
            'store.delete("agents.inbox.filters.v1");\n'
            'store.delete("agents.inbox.categories.v1");\n'
            'const fresh = report(msgs);\n'
            'store.set("agents.inbox.categories.v1", JSON.stringify({ human: false, standup: false,\n'
            '  triage: false, work: false, report: false, other: false }));\n'
            'const catsOff = report(msgs);\n'
            'store.delete("agents.inbox.categories.v1");\n'
            'store.set("agents.inbox.filters.v1", JSON.stringify({ queued: false, running: false,\n'
            '  done: false, needs_input: false, user_review: false, failed: false }));\n'
            'const statusOff = report(msgs);\n'
            'store.set("agents.inbox.filters.v1", "[]");\n'
            'store.set("agents.inbox.categories.v1", String.fromCharCode(123, 125));\n'
            'const corrupt = report(msgs);\n'
            'const emptyApi = report([]);\n'
            'console.log(JSON.stringify({ fresh, catsOff, statusOff, corrupt, emptyApi }));\n'
        )
        block = (self._block("// --8<-- inbox-status:pure", "// --8<-- end inbox-status:pure")
                 + "\n" + self._block("// --8<-- inbox-category:pure",
                                      "// --8<-- end inbox-category:pure") + "\n")
        js = prelude + block + body
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["fresh"]["shown"], 3)
        self.assertEqual(report["catsOff"]["shown"], 0)
        self.assertEqual(report["catsOff"]["hiddenCats"], 6)
        self.assertFalse(report["catsOff"]["allCats"])
        self.assertEqual(report["statusOff"]["shown"], 0)
        self.assertFalse(report["statusOff"]["anyStatusOn"])
        # Corrupt storage degrades to everything visible, never a blank list.
        self.assertEqual(report["corrupt"]["shown"], 3)
        self.assertEqual(report["emptyApi"]["shown"], 0)
        # The restore controls and the empty-state text are reachable code.
        filters = self._block("function renderFilters", "function queueFromOverview")
        self.assertIn("restore.dataset.catRestore = \"all\"", filters)
        self.assertIn("Show every category again", filters)
        self.assertIn("reset.dataset.statusReset = \"all\"", filters)
        self.assertIn("no categories visible — restore categories", self.html)


    # ---- Outbox panel: destination for agent mail and needs_input ----------
    def test_outbox_panel_is_a_dock_section(self):
        sections = self._block('<section id="left" class="mode-columns">', "</section>")
        self.assertIn('data-panel="outbox"', sections)
        panel = re.search(r'<div class="panel" id="outbox-panel".*?</div>\s*</div>', sections, re.S)
        self.assertIsNotNone(panel)
        block = panel.group(0)
        self.assertIn('data-name="Outbox"', block)
        self.assertLess(block.index("panel-head"), block.index("panel-body"))
        self.assertIn('"outbox"', self.html)
        self.assertIn('outbox: "w1"', self.html)
        for fn in ("movePanel", "assignPanel", "hidePanel", "showPanel"):
            self.assertIn("function " + fn, self.html)
        # A hidden Outbox is an Add Panel chip now, never a standalone restore
        # chip: the badge rides the menu chip and the Add Panel button.
        menu = self._block("function renderPullTabs", "function renderDock")
        self.assertIn('badge: id === "outbox" ? unseenNeeds : (id === COMPOSE ? waitingAnswers : 0)', menu)

    def test_outbox_highlights_panel_workspace_and_hidden_tab(self):
        for css in (".panel.needs-alert", ".ws-tab.needs",
                    ".pull-tab.needs", ".ob-item.unread", ".ob-item.needs"):
            self.assertIn(css, self.html)
        attention = self._block("function applyOutboxAttention", "function focusOutbox")
        self.assertIn('classList.toggle("needs-alert"', attention)
        self.assertIn("dock.workspace !== home", attention)
        # The hidden Outbox has no restore chip any more, so the menu chip and
        # the (closed) Add Panel button carry the unseen-needs badge.
        self.assertNotIn("dock.hidden.outbox", attention)
        self.assertIn('el.dataset.panel === "outbox"', attention)
        self.assertIn('addButton.classList.toggle("needs"', attention)
        self.assertIn("function focusOutbox", self.html)
        self.assertIn("outboxUnseenNeeds", self.html)
        self.assertIn("focusOutbox();", self.html)

    def test_outbox_reuses_the_messages_answer_control(self):
        self.assertIn("function answerFormElement", self.html)
        start = self.html.index("function answerFormElement")
        builder = self.html[start:self.html.index("// ---- outbox panel", start)]
        self.assertIn('"/answer"', builder)
        self.assertIn("{ body: text }", builder)
        self.assertIn("Send answer", builder)
        self.assertIn("answerFormElement(m, result", self.html)
        self.assertIn("answerFormElement(full, result", self.html)
        self.assertEqual(self.html.count("Send answer"), 1)
        outbox = self.html[self.html.index("// ---- outbox panel"):]
        self.assertIn("/api/messages/", outbox)
        render = outbox[outbox.index("function renderOutbox("):outbox.index("function initOutbox")]
        self.assertIn("outboxFocusHeld()", render)
        self.assertIn("outboxExpanded", render)
        # Opening or closing an answer forces a rebuild; a poll with the same
        # row set keeps the open form intact instead of wiping it.
        self.assertIn("renderOutbox({ force: true });", self.html)
        self.assertIn("outboxExpanded && sig === outboxSig", self.html)


    def test_outbox_lists_delivery_acks_from_read_api(self):
        outbox = self.html[self.html.index("// ---- outbox panel"):]
        self.assertIn("/api/outbox?limit=50", outbox)
        self.assertIn("loadOutboxAcks();", self.html)
        load = outbox[outbox.index("function outboxAckRows"):outbox.index("function outboxItems")]
        self.assertIn("agent_message_id", load)
        self.assertIn("state.outboxAcks", load)
        self.assertIn("renderOutbox()", load)
        items = outbox[outbox.index("function outboxItems"):outbox.index("function outboxSeen")]
        self.assertIn("outboxAckRows()", items)
        self.assertIn("have.has(r.id)", items)
        render = outbox[outbox.index("function renderOutboxRow"):outbox.index("function renderOutbox(")]
        self.assertIn("m.delivery", render)
        self.assertIn("m.messageId", render)
        # Delivery rows without a message have no dead "Open" link.
        self.assertIn("if (target)", render)
        self.assertIn("delivery", render)


    @unittest.skipUnless(NODE, "node is required to list every delivery ack")
    def test_outbox_keeps_ack_and_later_notification_for_one_message(self):
        # Each outbox row is a distinct email, so an ack and the later
        # completion notification for the same agent_message_id both render.
        prelude = (
            'const state = { messageId: null, outboxAcks: [\n'
            '  { id: "out_10", kind: "notification", agent: "alpha",\n'
            '    subject: "Re: [ACK] msg_9", status: "sent",\n'
            '    created_at: "2026-11-22T12:05:00Z", agent_message_id: "msg_9" },\n'
            '  { id: "out_9", kind: "ack", agent: "alpha", subject: "[ACK] msg_9",\n'
            '    status: "sent", created_at: "2026-11-22T12:00:00Z",\n'
            '    agent_message_id: "msg_9" },\n'
            '],\n'
            '  overview: { messages: [] } };\n'
        )
        body = ('console.log(JSON.stringify(outboxItems().map(\n'
                '  (m) => ({ id: m.id, delivery: !!m.delivery, kind: m.kind,\n'
                '            state: m.state, messageId: m.messageId }))));\n')
        out = self._dock_js("// Delivery acks (kind", "function outboxSeen", prelude, body)
        rows = json.loads(out)
        self.assertEqual([r["id"] for r in rows], ["out_10", "out_9"])
        self.assertEqual([r["kind"] for r in rows], ["notification", "ack"])
        self.assertEqual([r["delivery"] for r in rows], [True, True])
        self.assertEqual([r["messageId"] for r in rows], ["msg_9", "msg_9"])
        self.assertEqual([r["state"] for r in rows], ["sent", "sent"])

    @unittest.skipUnless(NODE, "node is required to merge delivery acks")
    def test_outbox_keeps_message_rows_alongside_delivery_rows(self):
        prelude = (
            'const state = { messageId: null, outboxAcks: [\n'
            '  { id: "out_9", kind: "ack", agent: "alpha", subject: "[ACK] msg_2",\n'
            '    status: "sent", created_at: "2026-11-22T12:00:00Z",\n'
            '    agent_message_id: "msg_2" },\n'
            '],\n'
            '  overview: { messages: [\n'
            '    { id: "msg_2", category: "ack", subject: "Done",\n'
            '      created_at: "2026-11-22T11:00:00Z" },\n'
            '  ] } };\n'
        )
        body = ('console.log(JSON.stringify(outboxItems().map(\n'
                '  (m) => ({ id: m.id, delivery: !!m.delivery }))));\n')
        out = self._dock_js("// Delivery acks (kind", "function outboxSeen", prelude, body)
        rows = json.loads(out)
        self.assertEqual([r["id"] for r in rows], ["out_9", "msg_2"])
        self.assertEqual([r["delivery"] for r in rows], [True, False])

    # ---- outbox type filters: needs input / mail / acks --------------------

    def test_outbox_filters_are_row_types_not_delivery_statuses(self):
        # Chips name what a row IS. A needs_input question must be isolatable in
        # one click, so the delivery-status axis is gone, not merely demoted.
        self.assertIn('id="outbox-filters"', self.html)
        block = self.html[self.html.index("const OUTBOX_TYPES = ["):]
        js_list = block[:block.index("];")]
        self.assertEqual(re.findall(r'"([a-z_]+)"', js_list),
                         ["needs_input", "mail", "ack"])
        self.assertNotIn("OUTBOX_STATUSES", self.html)
        self.assertIn("function outboxItemType(", self.html)
        self.assertIn('if (m.state === "needs_input") return "needs_input";', self.html)
        self.assertIn('return kind === "ack" ? "ack" : "mail";', self.html)
        self.assertIn("return outboxTypeOn(types, outboxItemType(m));", self.html)
        chips = self._block("function renderOutboxFilters", "// --8<-- end outbox-status")
        self.assertIn("chip.dataset.type = key;", chips)
        self.assertNotIn("dataset.status", chips)
        self.assertIn('chip.setAttribute("aria-pressed"', chips)
        self.assertIn("chip.textContent = outboxTypeLabel(key);", chips)
        self.assertIn('n.className = "n";', chips)
        # Fresh v2 key; the retired v1 status payload is never read on load.
        self.assertIn('const OUTBOX_FILTERS_KEY = "agents.outbox.filters.v2";', self.html)
        self.assertIn("state.outboxTypes = loadOutboxFilters();", self.html)
        load = self._block("function loadOutboxFilters", "function saveOutboxFilters")
        self.assertNotIn("V1_KEY", load)
        # All-off is explicit, and "Show all" exists only while hiding.
        self.assertIn("no filters selected — turn on a type filter", self.html)
        self.assertIn("if (!allOutboxTypeOn(state.outboxTypes))", self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the outbox filters")
    def test_outbox_filter_state_defaults_visible_and_ignores_stale_status_map(self):
        prelude = (
            "const __store = {};\n"
            "const localStorage = {\n"
            "  getItem: (k) => (k in __store ? __store[k] : null),\n"
            "  setItem: (k, v) => { __store[k] = String(v); },\n"
            "  removeItem: (k) => { delete __store[k]; } };\n"
        )
        body = (
            "const state = {};\n"
            "const fresh = loadOutboxFilters();\n"
            "state.outboxTypes = Object.assign({}, fresh);\n"
            "state.outboxTypes.needs_input = false;\n"
            "localStorage.setItem('agents.outbox.filters.v1',"
            " JSON.stringify({ sent: false }));\n"
            "saveOutboxFilters(state.outboxTypes);\n"
            "const stored = JSON.parse(localStorage.getItem(OUTBOX_FILTERS_KEY));\n"
            "const v1After = localStorage.getItem('agents.outbox.filters.v1');\n"
            "const inboxKey = localStorage.getItem('agents.inbox.filters.v1');\n"
            "const reloaded = loadOutboxFilters();\n"
            "__store[OUTBOX_FILTERS_KEY] = '{not json';\n"
            "const corrupt = loadOutboxFilters();\n"
            "__store[OUTBOX_FILTERS_KEY] = JSON.stringify({ needs_input: false,"
            " retired: false });\n"
            "const stale = loadOutboxFilters();\n"
            "delete __store[OUTBOX_FILTERS_KEY];\n"
            "__store['agents.outbox.filters.v1'] = JSON.stringify({ queued: false,"
            " sending: false, sent: false, failed: false, cancelled: false });\n"
            "const upgraded = loadOutboxFilters();\n"
            "console.log(JSON.stringify({ fresh, stored, v1After, inboxKey,"
            " reloaded, corrupt, stale, upgraded }));\n"
        )
        out = self._dock_js("// --8<-- outbox-status:pure", "// --8<-- end outbox-status",
                            prelude, body)
        report = json.loads(out)
        self.assertTrue(all(report["fresh"].values()))
        self.assertFalse(report["stored"]["needs_input"])
        self.assertTrue(report["stored"]["mail"])
        self.assertIsNone(report["v1After"])  # obsolete payload is cleared on save
        self.assertIsNone(report["inboxKey"])
        self.assertFalse(report["reloaded"]["needs_input"])
        self.assertTrue(all(report["corrupt"].values()))
        self.assertFalse(report["stale"]["needs_input"])
        self.assertNotIn("retired", report["stale"])
        # A stale all-off delivery-status map cannot hide everything on upgrade.
        self.assertTrue(all(report["upgraded"].values()))

    @unittest.skipUnless(NODE, "node is required to exercise the outbox filters")
    def test_outbox_filters_compose_and_all_off_hides_rows(self):
        prelude = (
            "const __store = {};\n"
            "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
            " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
            "const state = {};\n"
        )
        body = (
            "const items = [\n"
            "  { id: 'task', state: 'needs_input' },\n"
            "  { id: 'task-ack', state: 'needs_input', category: 'ack' },\n"
            "  { id: 'mail', state: 'sent' },\n"
            "  { id: 'notice', delivery: true, kind: 'notification' },\n"
            "  { id: 'receipt', state: 'sent', delivery: true, kind: 'ack' },\n"
            "  { id: 'msg-ack', category: 'ack' },\n"
            "];\n"
            "const types = items.map(outboxItemType);\n"
            "const ids = (t) => items.filter((m) => outboxItemPassesFilters(m, t))\n"
            "  .map((m) => m.id);\n"
            "const all = defaultOutboxTypes();\n"
            "const needsOnly = { needs_input: true, mail: false, ack: false };\n"
            "const mailOff = Object.assign({}, all, { mail: false });\n"
            "const none = { needs_input: false, mail: false, ack: false };\n"
            "const statusPayload = { queued: false, sending: false, sent: false,"
            " failed: false, cancelled: false };\n"
            "console.log(JSON.stringify({ types, all: ids(all),"
            " needsOnly: ids(needsOnly), mailOff: ids(mailOff), none: ids(none),"
            " staleStatus: ids(statusPayload) }));\n"
        )
        out = self._dock_js("// --8<-- outbox-status:pure", "// --8<-- end outbox-status",
                            prelude, body)
        report = json.loads(out)
        self.assertEqual(report["types"], ["needs_input", "needs_input", "mail",
                                           "mail", "ack", "ack"])
        every = ["task", "task-ack", "mail", "notice", "receipt", "msg-ack"]
        self.assertEqual(report["all"], every)
        # One click isolates the questions; nothing else rides along.
        self.assertEqual(report["needsOnly"], ["task", "task-ack"])
        self.assertEqual(report["mailOff"], ["task", "task-ack", "receipt", "msg-ack"])
        self.assertEqual(report["none"], [])
        # Delivery statuses no longer take part, so a stale status map hides
        # nothing, needs_input rows included.
        self.assertEqual(report["staleStatus"], every)

    @unittest.skipUnless(NODE, "node is required to exercise the outbox filters")
    def test_outbox_filter_chips_count_toggle_and_offer_show_all(self):
        prelude = (
            "const __store = {};\n"
            "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
            " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
            "const state = {};\n"
            "function makeEl(tag) {\n"
            "  const node = { tagName: tag, children: [], classes: [], dataset: {},\n"
            "    attrs: {}, textContent: '', html: '',\n"
            "    appendChild(c) { this.children.push(c); return c; },\n"
            "    append(c) { this.children.push(c); },\n"
            "    setAttribute(k, v) { this.attrs[k] = String(v); },\n"
            "    set innerHTML(v) { this.html = String(v); if (!v) this.children = []; },\n"
            "    get innerHTML() { return this.html; } };\n"
            "  Object.defineProperty(node, 'className', {\n"
            "    get() { return this.classes.join(' '); },\n"
            "    set(v) { this.classes = String(v).split(/\\s+/).filter(Boolean); } });\n"
            "  return node;\n"
            "}\n"
            "const box = makeEl('div');\n"
            "const $ = (sel) => (sel === '#outbox-filters' ? box : null);\n"
            "const document = { createElement: makeEl };\n"
            "const escHtml = (v) => String(v).replace(/&/g, '&amp;')\n"
            "  .replace(/</g, '&lt;').replace(/>/g, '&gt;');\n"
            "function renderOutbox() {}\n"
            "const items = [{ id: 'q', state: 'needs_input' },\n"
            "  { id: 'm1', state: 'sent' }, { id: 'm2', state: 'queued' },\n"
            "  { id: 'a1', state: 'sent', delivery: true, kind: 'ack' }];\n"
        )
        body = (
            "state.outboxTypes = defaultOutboxTypes();\n"
            "const report = () => box.children.map((c) => ({\n"
            "  type: c.dataset.type || null, text: c.textContent,\n"
            "  pressed: c.attrs['aria-pressed'] || null,\n"
            "  count: (c.children[0] && c.children[0].textContent) || null }));\n"
            "renderOutboxFilters(items);\n"
            "const initial = report();\n"
            "const mail = box.children.find((c) => c.dataset.type === 'mail');\n"
            "mail.onclick();\n"
            "renderOutboxFilters(items);\n"
            "const hidden = report();\n"
            "const reset = box.children.find((c) => c.dataset.typeReset === 'all');\n"
            "const stored = JSON.parse(localStorage.getItem(OUTBOX_FILTERS_KEY));\n"
            "reset.onclick();\n"
            "renderOutboxFilters(items);\n"
            "const restored = report();\n"
            "console.log(JSON.stringify({ initial, hidden, restored, stored }));\n"
        )
        out = self._dock_js("// --8<-- outbox-status:pure", "// --8<-- end outbox-status",
                            prelude, body)
        report = json.loads(out)
        initial = report["initial"]
        self.assertEqual([c["type"] for c in initial], ["needs_input", "mail", "ack"])
        self.assertEqual([c["text"] for c in initial], ["Needs input", "Mail", "Acks"])
        self.assertTrue(all(c["pressed"] == "true" for c in initial))
        # Per-type counts come from the fetched rows.
        self.assertEqual([c["count"] for c in initial], ["1", "2", "1"])
        hidden = report["hidden"]
        self.assertFalse(next(c for c in hidden if c["type"] == "mail")["pressed"] == "true")
        self.assertTrue(hidden[-1]["text"] == "Show all")
        self.assertFalse(report["stored"]["mail"])
        self.assertEqual([c["type"] for c in report["restored"]],
                         ["needs_input", "mail", "ack"])
        self.assertTrue(all(c["pressed"] == "true" for c in report["restored"]))

    @unittest.skipUnless(NODE, "node is required to classify every outbox row")
    def test_every_outbox_row_classifies_into_exactly_one_type(self):
        prelude = (
            "const __store = {};\n"
            "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null),"
            " setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
            "const state = { messageId: null, outboxAcks: [\n"
            "  { id: 'out_1', kind: 'ack', status: 'sent', agent: 'alpha',\n"
            "    subject: '[ACK] msg_1', created_at: '2026-11-22T12:00:00Z',\n"
            "    agent_message_id: 'msg_1' },\n"
            "  { id: 'out_2', kind: 'notification', status: 'failed', agent: 'alpha',\n"
            "    subject: 'Re: done', created_at: '2026-11-22T12:05:00Z',\n"
            "    agent_message_id: 'msg_2' },\n"
            "  { id: 'out_3', status: 'queued', agent: 'beta', subject: 'question',\n"
            "    created_at: '2026-11-22T12:01:00Z' },\n"
            "], overview: { messages: [\n"
            "  { id: 'msg_1', state: 'needs_input', subject: 'Which door?',\n"
            "    created_at: '2026-11-22T11:00:00Z' },\n"
            "  { id: 'msg_2', state: 'needs_input', category: 'ack', subject: 'Both',\n"
            "    created_at: '2026-11-22T11:10:00Z' },\n"
            "  { id: 'msg_3', category: 'ack', subject: 'Done',\n"
            "    created_at: '2026-11-22T11:20:00Z' },\n"
            "  { id: 'msg_4', type: 'ack', subject: 'Ack',\n"
            "    created_at: '2026-11-22T11:30:00Z' },\n"
            "] } };\n"
        )
        js = (prelude +
              self._block("// --8<-- outbox-status:pure", "// --8<-- end outbox-status") +
              "\n" +
              self._block("// Delivery acks (kind", "function outboxSeen") +
              "\nconst items = outboxItems();\n"
              "const rows = items.map((m) => ({ id: m.id, type: outboxItemType(m) }));\n"
              "const totals = {};\n"
              "rows.forEach((r) => { totals[r.type] = (totals[r.type] || 0) + 1; });\n"
              "console.log(JSON.stringify({ rows, totals,\n"
              "  known: rows.every((r) => OUTBOX_TYPES.includes(r.type)) }));\n")
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertTrue(report["known"])
        self.assertEqual(report["totals"], {"needs_input": 2, "mail": 2, "ack": 3})
        self.assertEqual(len(report["rows"]), 7)
        self.assertEqual(sum(report["totals"].values()), len(report["rows"]))


    # ---- Following panel: human-friendly live run activity --------------

    def _follow_dom_js(self, prelude: str, body: str) -> str:
        pure = self._block("// --8<-- follow-activity:pure",
                           "// --8<-- end follow-activity:pure")
        return self._dock_js("// --8<-- follow-activity:dom",
                             "// --8<-- end follow-activity:dom",
                             pure + "\n" + prelude, body)

    def test_follow_progress_header_and_activity_markup(self):
        panel = self._block('id="follow-dock"', 'data-panel="agents"')
        self.assertIn('id="run-progress" class="run-progress"', panel)
        self.assertIn('aria-label="Run progress" hidden>', panel)
        self.assertLess(panel.index('id="run-progress"'), panel.index('id="transcript"'))
        for element_id in ("rp-subject", "rp-agent", "rp-status", "rp-elapsed",
                           "rp-turn", "rp-tokens", "rp-last", "rp-tools",
                           "rp-timing", "rp-api", "rp-tooltime",
                           "rp-turntiming", "rp-phases", "rp-action"):
            self.assertIn('id="' + element_id + '"', panel)
        self.assertIn('id="rp-subject" class="rp-subject" hidden', panel)
        self.assertIn(".run-progress .rp-subject {", self.html)
        self.assertIn(".run-progress .rp-subject[hidden] { display: none; }", self.html)
        for element_id in ("rp-turn", "rp-tokens", "rp-last", "rp-api", "rp-tooltime",
                           "rp-turntiming"):
            self.assertIn('id="' + element_id + '" class="' + element_id + '" hidden',
                          panel)
        self.assertIn('id="rp-timing" class="rp-line rp-timing" hidden', panel)
        self.assertIn('id="rp-phases" class="rp-phases" hidden', panel)
        self.assertIn('id="rp-status" class="rp-status" role="status" aria-live="polite"',
                      panel)
        self.assertIn('id="rp-action" class="rp-action" role="status" aria-live="polite"',
                      panel)
        self.assertIn('id="rp-elapsed" class="rp-elapsed" role="timer" aria-label="Elapsed time"',
                      panel)
        # Successful tool rows are neutral cards with a green status accent, not
        # a wall of green text; reasoning gets its own labelled style.
        self.assertIn(".ev.tool.ok { border-left: 3px solid var(--ok); }", self.html)
        self.assertNotIn(".ev.ok { color: var(--ok); }", self.html)
        self.assertIn(".ev.thinking .k { color: var(--review); }", self.html)
        self.assertIn(".ev-details[hidden] { display: none; }", self.html)
        self.assertIn(".ev-preview[hidden] { display: none; }", self.html)
        self.assertIn(".ev-duration[hidden] { display: none; }", self.html)
        self.assertIn("#run-progress[hidden] { display: none; }", self.html)
        self.assertIn(".run-progress .rp-turn[hidden], .run-progress .rp-tokens[hidden],",
                      self.html)
        self.assertIn(".run-progress .rp-last[hidden] { display: none; }", self.html)
        self.assertIn(".run-progress .rp-tokens { color: var(--fg); }", self.html)
        self.assertIn(".run-progress .rp-phases[hidden],", self.html)
        self.assertIn(".run-progress .rp-turntiming[hidden] { display: none; }",
                      self.html)
        self.assertIn(".ev.timing { display: flex;", self.html)
        # New activity styles use theme tokens (light/dark safe) and reset
        # detail indentation at phone width.
        activity_css = self._block("/* Following panel run progress:",
                                   "  .composer { display: flex;")
        for token in ("var(--fg)", "var(--dim)", "var(--ok)", "var(--bad)",
                      "var(--accent)", "var(--review)", "var(--panel-2)",
                      "var(--line)", "var(--bg)"):
            self.assertIn(token, activity_css)
        self.assertNotRegex(activity_css, r"#[0-9a-fA-F]{3,6}")
        self.assertIn("@media (max-width: 600px)", activity_css)
        self.assertIn(".ev-preview, .ev-details { margin-left: 0; }", activity_css)
        node = self._block("function eventNode", "function appendEvents")
        self.assertIn('return followThinkingNode(ev);', node)
        self.assertIn('return followToolStartNode(ev);', node)
        self.assertIn('return followToolCompleteNode(ev);', node)
        self.assertNotIn("innerHTML", node)
        dom = self._block("// --8<-- follow-activity:dom",
                          "// --8<-- end follow-activity:dom")
        self.assertNotIn("innerHTML", dom)
        self.assertNotIn("escHtml", dom)
        self.assertIn("followElement(", dom)
        self.assertIn("noteFollowEvent(ev);", self.html)
        self.assertIn("beginFollowRun(", self.html)
        self.assertIn("clearFollowActivity();", self.html)

    def test_follow_progress_subject_is_wired_from_run_and_overview(self):
        # The followed run's task subject shows on the run-progress header for
        # the live run opened from loadEvents/openRun and refreshed by polls.
        load = self._block("async function loadEvents", "function stopStream")
        self.assertIn("if (!runInfo.subject) runInfo.subject = followActiveSubject(state.overview, runId);", load)
        run = self._block("async function openRun", '$("#send").addEventListener')
        self.assertIn("if (followActivity.runId === String(run.id)) setFollowSubject(m.message.subject);", run)
        overview = self._block("async function loadOverview", "function eventNode")
        self.assertIn("syncFollowSubject(state.overview);", overview)
        self.assertNotIn("noteRunTransitions", self.html)
        core = self._block("// --8<-- follow-activity:pure",
                           "// --8<-- end follow-activity:pure")
        self.assertIn("function followSubjectText(value) {", core)
        self.assertIn("function followActiveSubject(overview, runId) {", core)
        dom = self._block("// --8<-- follow-activity:dom",
                          "// --8<-- end follow-activity:dom")
        self.assertIn("function setFollowSubject(subject) {", dom)
        self.assertIn("function syncFollowSubject(overview) {", dom)
        self.assertIn('followSetField($("#rp-subject"), model.subject);', dom)

    @unittest.skipUnless(NODE, "node is required to exercise follow subject display")
    def test_follow_progress_paints_only_the_followed_run_subject(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tag = tag; this.className = ""; this.textContent = ""; this.hidden = false;
    this.attrs = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "", overview: null };
const progressEls = {
  "#run-progress": new El("div"),
  "#rp-subject": new El("div"),
  "#rp-agent": new El("span"),
  "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"),
  "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"),
  "#rp-last": new El("span"),
  "#rp-tools": new El("span"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-subject", "#rp-turn", "#rp-tokens", "#rp-last"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const $ = (sel) => progressEls[sel] || null;
function setInterval() { return 1; }
function clearInterval() {}
'''
        body = r'''
const subjectSnap = () => ({
  text: progressEls["#rp-subject"].textContent,
  hidden: progressEls["#rp-subject"].hidden,
  aria: progressEls["#run-progress"].attrs["aria-label"] || "",
});
const pure = {
  collapsed: followSubjectText("  Fix   the\tpanel subject  "),
  empty: followSubjectText(null),
  long: followSubjectText("x".repeat(240)),
  match: followActiveSubject({ active: [
    { run_id: "run_other", subject: "Other task" },
    { run_id: "run_s1", subject: "  Panel  subject task " },
  ] }, "run_s1"),
  foreign: followActiveSubject({ active: [
    { run_id: "run_other", subject: "Other task" }] }, "run_s1"),
  missing: followActiveSubject(null, "run_s1"),
  model: progressHeaderModel({ subject: "Ship the subject",
    agent: "frontend", status: "running", startedMs: 0, nowMs: 0 }),
};
const modelText = progressHeaderText(pure.model);
beginFollowRun({
  id: "run_s1", agent: "frontend", status: "running",
  subject: "  Ship   the panel subject  ",
  started_at: "2026-01-01T00:00:00Z",
});
const initial = subjectSnap();
syncFollowSubject({ active: [
  { run_id: "run_other", subject: "Foreign task" },
] });
const foreign = subjectSnap();
syncFollowSubject({ active: [
  { run_id: "run_s1", subject: "Refreshed overview subject" },
] });
const synced = subjectSnap();
applyFollowTelemetry({
  run_id: "run_s1", status: "running", subject: "SSE frame subject",
});
const framed = subjectSnap();
applyFollowTelemetry({
  run_id: "run_other", status: "running", subject: "Bad frame subject",
});
const foreignFrame = subjectSnap();
setFollowSubject("Direct subject");
const direct = subjectSnap();
clearFollowActivity();
const cleared = subjectSnap();
console.log(JSON.stringify({ pure, modelText, initial, foreign, synced,
  framed, foreignFrame, direct, cleared }));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        pure = report["pure"]
        self.assertEqual(pure["collapsed"], "Fix the panel subject")
        self.assertEqual(pure["empty"], "")
        self.assertEqual(len(pure["long"]), 200)
        self.assertIn("…", pure["long"])
        self.assertEqual(pure["match"], "Panel subject task")
        self.assertEqual(pure["foreign"], "")
        self.assertEqual(pure["missing"], "")
        self.assertEqual(pure["model"]["subject"], "Ship the subject")
        self.assertTrue(report["modelText"].startswith("Ship the subject · agent frontend"))
        # beginFollowRun seeds the subject; foreign overview/SSE rows never
        # overwrite the followed run's subject.
        initial = report["initial"]
        self.assertEqual(initial["text"], "Ship the panel subject")
        self.assertFalse(initial["hidden"])
        self.assertTrue(initial["aria"].startswith("Run progress: Ship the panel subject · "))
        self.assertEqual(report["foreign"], initial)
        self.assertEqual(report["synced"]["text"], "Refreshed overview subject")
        self.assertEqual(report["framed"]["text"], "SSE frame subject")
        self.assertEqual(report["foreignFrame"], report["framed"])
        self.assertEqual(report["direct"]["text"], "Direct subject")
        cleared = report["cleared"]
        self.assertEqual(cleared["text"], "")
        self.assertTrue(cleared["hidden"])

    @unittest.skipUnless(NODE, "node is required to exercise tool activity helpers")
    def test_follow_tool_action_labels_and_progress_model(self):
        body = r'''
const toolCases = {
  view: describeToolCall("view", { path: "/repo/src/main.js" }).action,
  read_file: describeToolCall("read_file", { file_path: "README.md" }).action,
  bash: describeToolCall("bash", { command: "ls -la system" }).action,
  tests_pytest: describeToolCall("bash", { command: "pytest -q system/tests" }).action,
  tests_unittest: describeToolCall("shell", {
    command: "python3 -m unittest discover -s system/tests" }).action,
  tests_npm: describeToolCall("shell", { command: "npm test -- --runInBand" }).action,
  grep: describeToolCall("grep", { pattern: "needle", path: "src" }).action,
  glob: describeToolCall("glob", { pattern: "**/*.py" }).action,
  edit: describeToolCall("edit", { path: "system/a.py" }).action,
  patch: describeToolCall("apply_patch", {
    changes: [{ path: "changed.txt" }] }).action,
  patch_text: describeToolCall("apply_patch", {
    patch: "*** Update File: from-diff.txt\n@@ -1 +1 @@\n-a\n+b" }).action,
  create: describeToolCall("create", { path: "new.py" }).action,
  search_web: describeToolCall("web_search", { query: "panel docs" }).action,
  fetch: describeToolCall("web_fetch", { url: "https://example.test/x" }).action,
  skill: describeToolCall("skill", { name: "frontend-delivery" }).action,
  list_bash: describeToolCall("list_bash", {}).action,
  read_agent: describeToolCall("read_agent", { agent_id: "ops" }).action,
  write_agent: describeToolCall("write_agent", {
    agent_id: "ops", subject: "Fix the feed" }).action,
  task: describeToolCall("task", {
    agent_type: "explore", description: "Find usages" }).action,
  wait: describeToolCall("wait", { agent_id: "reviewer" }).action,
  unknown: describeToolCall("mystery_tool", { path: "/x/y" }).action,
  unknown_no_args: describeToolCall("mystery_tool", {}).action,
  missing_name: describeToolCall("", {}).action,
  no_args: describeToolCall("bash", {}).action,
};
const longCommand = "pytest -q " + "a".repeat(180) + " --tail-marker";
const longDescribe = describeToolCall("bash", { command: longCommand });
const longTarget = describeToolCall("view", {
  path: "/" + "deep/".repeat(40) + "final-file.js" });
const ellipsis = {
  value: middleEllipsis("prefix-" + "x".repeat(200) + "-suffix", 40),
  short: middleEllipsis("short value", 40),
  length: middleEllipsis("prefix-" + "x".repeat(200) + "-suffix", 40).length,
};
const collapse = {
  many: collapseToolOutput("line one\nline two\nline three\nline four\n"),
  blank: collapseToolOutput("\n\n   \n"),
  deco: collapseToolOutput("-----\nreal summary\nother line\n"),
};
const model = progressHeaderModel({
  runId: "run_1234567890abcdef", agent: "frontend", status: "running",
  startedMs: Date.parse("2026-01-01T00:00:00Z"), endedMs: 0,
  nowMs: Date.parse("2026-01-01T00:01:35Z"),
  completed: 3, running: 1, failed: 0,
  lastAction: "Running command: pytest -q",
});
const done = progressHeaderModel({
  runId: "run_123", agent: "ops", status: "completed",
  startedMs: Date.parse("2026-01-01T00:00:00Z"),
  endedMs: Date.parse("2026-01-01T00:02:05Z"),
  nowMs: Date.parse("2026-01-01T09:00:00Z"),
  completed: 4, running: 0, failed: 1,
  lastAction: "Run completed (exit 0)",
});
const tokenModel = progressHeaderModel({
  runId: "run_123", agent: "frontend", status: "running",
  startedMs: Date.parse("2026-01-01T00:00:00Z"), endedMs: 0,
  nowMs: Date.parse("2026-01-01T00:03:00Z"),
  completed: 2, running: 0, failed: 0,
  lastAction: "Wrote response",
  turn: 3, tokensTotal: 12345, lastCallTokens: 678,
});
const zeroModel = progressHeaderModel({
  runId: "run_1", agent: "frontend", status: "running",
  startedMs: 0, nowMs: 0, completed: 0, running: 0, failed: 0,
  turn: 0, tokensTotal: 0, lastCallTokens: 0,
});
console.log(JSON.stringify({
  toolCases, longDescribe, longTarget, ellipsis, collapse,
  elapsed: [0, 59, 60, 3600, 3725].map(formatElapsedSeconds),
  model, done, tokenModel, zeroModel,
  modelText: progressHeaderText(model),
  doneText: progressHeaderText(done),
  tokenText: progressHeaderText(tokenModel),
  zeroText: progressHeaderText(zeroModel),
}));
'''
        report = json.loads(self._dock_js(
            "// --8<-- follow-activity:pure",
            "// --8<-- end follow-activity:pure", "", body))
        cases = report["toolCases"]
        self.assertEqual(cases["view"], "Reading file /repo/src/main.js")
        self.assertEqual(cases["read_file"], "Reading file README.md")
        self.assertEqual(cases["bash"], "Running command: ls -la system")
        self.assertTrue(cases["tests_pytest"].startswith("Running tests: pytest -q"))
        self.assertTrue(cases["tests_unittest"].startswith(
            "Running tests: python3 -m unittest"))
        self.assertTrue(cases["tests_npm"].startswith("Running tests: npm test"))
        self.assertEqual(cases["grep"], "Searching for needle")
        self.assertEqual(cases["glob"], "Searching files matching **/*.py")
        self.assertEqual(cases["edit"], "Editing system/a.py")
        self.assertEqual(cases["patch"], "Editing changed.txt")
        self.assertEqual(cases["patch_text"], "Editing from-diff.txt")
        self.assertEqual(cases["create"], "Creating new.py")
        self.assertEqual(cases["search_web"], "Searching the web for panel docs")
        self.assertEqual(cases["fetch"], "Fetching https://example.test/x")
        self.assertEqual(cases["skill"], "Loading skill frontend-delivery")
        self.assertEqual(cases["list_bash"], "Listing bash sessions")
        self.assertEqual(cases["read_agent"], "Reading agent ops")
        self.assertEqual(cases["write_agent"],
                         "Sending message to agent ops: Fix the feed")
        self.assertEqual(cases["task"], "Delegating to explore: Find usages")
        self.assertEqual(cases["wait"], "Waiting for reviewer")
        self.assertEqual(cases["unknown"], "Using mystery_tool: /x/y")
        self.assertEqual(cases["unknown_no_args"], "Using mystery_tool")
        self.assertEqual(cases["missing_name"], "Tool call")
        self.assertNotEqual(cases["missing_name"], "Using tool")
        self.assertEqual(cases["no_args"], "Running command")
        # Long summaries keep both ends instead of a blind cut.
        self.assertIn("…", report["longDescribe"]["summary"])
        self.assertLessEqual(len(report["longDescribe"]["summary"]), 120)
        self.assertTrue(report["longDescribe"]["summary"].endswith("--tail-marker"))
        self.assertIn("…", report["longTarget"]["summary"])
        self.assertTrue(report["longTarget"]["summary"].endswith("final-file.js"))
        self.assertIn("…", report["ellipsis"]["value"])
        self.assertTrue(report["ellipsis"]["value"].startswith("prefix-"))
        self.assertTrue(report["ellipsis"]["value"].endswith("-suffix"))
        self.assertEqual(report["ellipsis"]["length"], 40)
        self.assertEqual(report["ellipsis"]["short"], "short value")
        # Output collapses to the first meaningful line and a +N lines count.
        many = report["collapse"]["many"]
        self.assertEqual(many["preview"], "line one")
        self.assertEqual(many["extra"], 3)
        self.assertEqual(report["collapse"]["blank"]["preview"], "")
        self.assertEqual(report["collapse"]["blank"]["extra"], 0)
        self.assertEqual(report["collapse"]["deco"]["preview"], "real summary")
        self.assertEqual(report["collapse"]["deco"]["extra"], 2)
        self.assertEqual(report["elapsed"], ["0s", "59s", "1m 00s", "1h 00m", "1h 02m"])
        model = report["model"]
        self.assertEqual(model["agent"], "agent frontend")
        self.assertEqual(model["status"], "running")
        self.assertEqual(model["statusClass"], "running")
        self.assertEqual(model["elapsed"], "1m 35s")
        self.assertEqual(model["tools"], "3 tool calls · 1 running")
        self.assertEqual(model["action"], "now: Running command: pytest -q")
        self.assertTrue(model["active"])
        self.assertIn("agent frontend · running · 1m 35s · 3 tool calls · 1 running",
                      report["modelText"])
        done = report["done"]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["elapsed"], "2m 05s")
        self.assertEqual(done["tools"], "4 tool calls · 1 failed")
        self.assertEqual(done["action"], "last: Run completed (exit 0)")
        self.assertFalse(done["active"])
        self.assertIn("last: Run completed (exit 0)", report["doneText"])
        # New telemetry fields are omitted, not zero-filled, without inputs.
        for key in ("turn", "tokens", "lastCall"):
            self.assertEqual(model[key], "")
            self.assertEqual(done[key], "")
        for key in ("turnNumber", "tokensTotal", "lastCallTokens"):
            self.assertIsNone(model[key])
            self.assertIsNone(done[key])
        self.assertNotIn("turn ", report["modelText"])
        self.assertNotIn("tokens ", report["modelText"])
        self.assertNotIn("last call", report["modelText"])
        token_model = report["tokenModel"]
        self.assertEqual(token_model["turn"], "turn 3")
        self.assertEqual(token_model["turnNumber"], 3)
        self.assertEqual(token_model["tokens"], "tokens 12345 total")
        self.assertEqual(token_model["tokensTotal"], 12345)
        self.assertEqual(token_model["lastCall"], "last call 678")
        self.assertEqual(token_model["lastCallTokens"], 678)
        self.assertIn("turn 3 · tokens 12345 total · last call 678",
                      report["tokenText"])
        # Explicit numeric zeros are real values, not the absence of one.
        zero = report["zeroModel"]
        self.assertEqual(zero["turn"], "turn 0")
        self.assertEqual(zero["tokens"], "tokens 0 total")
        self.assertEqual(zero["lastCall"], "last call 0")
        self.assertIn("turn 0 · tokens 0 total · last call 0", report["zeroText"])

    @unittest.skipUnless(NODE, "node is required to exercise telemetry folding")
    def test_follow_telemetry_folds_turns_calls_and_usage(self):
        body = r'''
const initial = followTelemetryInit();
const bareModel = progressHeaderModel({
  agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
  turn: followTurnNumber(initial), tokensTotal: initial.totalTokens,
  lastCallTokens: initial.lastCallTokens,
});
let state = followTelemetryEvent(initial, {
  type: "assistant.turn_start", data: { turnId: "0" },
});
const afterStart = {
  state,
  turn: followTurnNumber(state),
  model: progressHeaderModel({
    agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
    turn: followTurnNumber(state), tokensTotal: state.totalTokens,
    lastCallTokens: state.lastCallTokens,
  }),
};
state = followTelemetryEvent(state, {
  type: "assistant.message", data: { turnId: "0", outputTokens: 120 },
});
const afterCall = {
  state, turn: followTurnNumber(state),
  model: progressHeaderModel({
    agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
    turn: followTurnNumber(state), tokensTotal: state.totalTokens,
    lastCallTokens: state.lastCallTokens,
  }),
};
state = followTelemetryEvent(state, {
  type: "tool.execution_complete",
  data: { turnId: "0", toolTelemetry: { metrics: { context_current_tokens: 500 } } },
});
const afterTool = {
  state, turn: followTurnNumber(state),
  model: progressHeaderModel({
    agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
    turn: followTurnNumber(state), tokensTotal: state.totalTokens,
    lastCallTokens: state.lastCallTokens,
  }),
};
state = followTelemetryEvent(state, {
  type: "assistant.message", data: { turnId: "1", outputTokens: 80 },
});
const afterSecondCall = {
  state, turn: followTurnNumber(state),
  model: progressHeaderModel({
    agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
    turn: followTurnNumber(state), tokensTotal: state.totalTokens,
    lastCallTokens: state.lastCallTokens,
  }),
};
const fallbackOne = followTurnNumber(followTelemetryEvent(followTelemetryInit(), {
  type: "assistant.turn_start", data: {},
}));
const fallbackTwo = followTurnNumber(
  followTelemetryEvent(followTelemetryEvent(followTelemetryInit(), {
    type: "assistant.turn_start", data: {},
  }), { type: "assistant.turn_start", data: {} }));
const withUsage = followTelemetryUsage(state, {
  lastCallInputTokens: 700, lastCallOutputTokens: 80,
  totalNanoAiu: 42, totalPremiumRequests: 3,
  modelMetrics: {
    m1: { requests: { count: 4 }, usage: { inputTokens: 1000, outputTokens: 200 } },
    m2: { requests: { count: 2 }, usage: { inputTokens: 50, outputTokens: 5 } },
  },
});
const checkpoint = followTelemetryEvent(state, {
  type: "session.usage_checkpoint", data: { totalNanoAiu: 9, totalPremiumRequests: 2 },
});
console.log(JSON.stringify({
  initial, bareModel, bareText: progressHeaderText(bareModel),
  afterStart, afterCall, afterTool, afterSecondCall,
  fallbackOne, fallbackTwo, withUsage, checkpoint,
  afterStartText: progressHeaderText(afterStart.model),
  afterCallText: progressHeaderText(afterCall.model),
  afterToolText: progressHeaderText(afterTool.model),
  afterSecondText: progressHeaderText(afterSecondCall.model),
}));
'''
        report = json.loads(self._dock_js(
            "// --8<-- follow-activity:pure",
            "// --8<-- end follow-activity:pure", "", body))
        initial = report["initial"]
        self.assertIsNone(initial["totalTokens"])
        self.assertIsNone(initial["lastCallTokens"])
        self.assertEqual(report["bareModel"]["turn"], "")
        self.assertEqual(report["bareModel"]["tokens"], "")
        self.assertEqual(report["bareModel"]["lastCall"], "")
        self.assertNotIn("turn", report["bareText"])
        self.assertNotIn("tokens", report["bareText"])
        # A turn_start with a numeric turnId is authoritative (0 -> turn 1).
        start = report["afterStart"]
        self.assertEqual(start["state"]["turnStarts"], 1)
        self.assertEqual(start["state"]["turnId"], "0")
        self.assertEqual(start["turn"], 1)
        self.assertEqual(start["model"]["turn"], "turn 1")
        self.assertIsNone(start["state"]["totalTokens"])
        self.assertIn("turn 1", report["afterStartText"])
        self.assertNotIn("tokens ", report["afterStartText"])
        # Each assistant.message carries that call's outputTokens; without a
        # prompt-context signal the last call still changes and the total grows.
        call = report["afterCall"]
        self.assertEqual(call["state"]["lastCallOutputTokens"], 120)
        self.assertIsNone(call["state"]["lastCallInputTokens"])
        self.assertEqual(call["state"]["lastCallTokens"], 120)
        self.assertEqual(call["state"]["totalTokens"], 120)
        self.assertEqual(call["state"]["requests"], 1)
        self.assertEqual(call["model"]["turn"], "turn 1")
        self.assertEqual(call["model"]["tokens"], "tokens 120 total")
        self.assertEqual(call["model"]["lastCall"], "last call 120")
        self.assertIn("tokens 120 total", report["afterCallText"])
        self.assertIn("last call 120", report["afterCallText"])
        # toolTelemetry prompt context feeds the next call's input estimate.
        tool = report["afterTool"]
        self.assertEqual(tool["state"]["contextTokens"], 500)
        self.assertEqual(tool["state"]["totalTokens"], 120)
        self.assertEqual(tool["state"]["lastCallTokens"], 120)
        self.assertIn("tokens 120 total", report["afterToolText"])
        # A later turnId is authoritative even without a second turn_start and
        # the last call changes while the total accumulates.
        second = report["afterSecondCall"]
        self.assertEqual(second["state"]["turnStarts"], 1)
        self.assertEqual(second["state"]["turnId"], "1")
        self.assertEqual(second["turn"], 2)
        self.assertEqual(second["state"]["lastCallTokens"], 580)
        self.assertEqual(second["state"]["totalTokens"], 700)
        self.assertEqual(second["state"]["requests"], 2)
        self.assertEqual(second["model"]["turn"], "turn 2")
        self.assertEqual(second["model"]["tokens"], "tokens 700 total")
        self.assertEqual(second["model"]["lastCall"], "last call 580")
        self.assertIn("turn 2 · tokens 700 total · last call 580",
                      report["afterSecondText"])
        # Without any turnId, count assistant.turn_start boundaries.
        self.assertEqual(report["fallbackOne"], 1)
        self.assertEqual(report["fallbackTwo"], 2)
        # usage.json fields override with exact cumulative/last-call counts.
        usage = report["withUsage"]
        self.assertEqual(usage["lastCallTokens"], 780)
        self.assertEqual(usage["totalTokens"], 1255)
        self.assertEqual(usage["requests"], 6)
        self.assertEqual(usage["nanoAiu"], 42)
        self.assertEqual(usage["premiumRequests"], 3)
        # session.usage_checkpoint records credits without touching tokens.
        checkpoint = report["checkpoint"]
        self.assertEqual(checkpoint["nanoAiu"], 9)
        self.assertEqual(checkpoint["premiumRequests"], 2)
        self.assertEqual(checkpoint["totalTokens"], 700)
        self.assertEqual(checkpoint["lastCallTokens"], 580)

    @unittest.skipUnless(NODE, "node is required to exercise tool row rendering")
    def test_follow_tool_rows_escape_expand_and_collapse_output(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.title = "";
    this.type = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_1" };
const progressEls = {
  "#run-progress": new El("div"),
  "#rp-agent": new El("span"),
  "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"),
  "#rp-tools": new El("span"),
  "#rp-action": new El("div"),
};
progressEls["#run-progress"].hidden = true;
const $ = (sel) => progressEls[sel] || null;
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
function nodeTags(root) {
  const out = [root.tag];
  (root.children || []).forEach((child) => out.push.apply(out, nodeTags(child)));
  return out;
}
function nodeTexts(root) {
  const out = [];
  if (root.textContent) out.push(String(root.textContent));
  (root.children || []).forEach((child) => out.push.apply(out, nodeTexts(child)));
  return out;
}
'''
        body = r'''
const hostile = '<img src=x onerror="boom()"> & <script>alert(1)</script>';
const longCommand = "pytest -q " + "a".repeat(180) + " --tail-marker";
const row = followToolStartNode({
  type: "tool.execution_start", seq: 1, ts: "2026-01-01T00:00:00Z",
  data: { toolCallId: "c1", toolName: "bash", arguments: { command: longCommand } },
});
const head = row.children[0];
const preview = row.children[1];
const details = row.children[2];
const before = {
  cls: row.className,
  expanded: head.attrs["aria-expanded"],
  detailsHidden: details.hidden,
  toggle: head.children[2].textContent,
  action: head.children[1].textContent,
  args: details.children[1].textContent,
};
head.click();
const opened = {
  detailsHidden: details.hidden,
  expanded: head.attrs["aria-expanded"],
  toggle: head.children[2].textContent,
};
head.click();
const closed = {
  detailsHidden: details.hidden,
  expanded: head.attrs["aria-expanded"],
  toggle: head.children[2].textContent,
};
const completedReturn = followToolCompleteNode({
  type: "tool.execution_complete", seq: 2,
  data: { toolCallId: "c1", success: true,
          result: { content: hostile + "\nsecond\nthird\nfourth" } },
});
const after = {
  returned: completedReturn,
  cls: row.className,
  status: head.children[0].textContent,
  previewHidden: preview.hidden,
  preview: preview.children[0].textContent,
  more: preview.children[1].textContent,
  moreHidden: preview.children[1].hidden,
  result: details.children[3].textContent,
  tags: nodeTags(row),
  texts: nodeTexts(row),
  args: details.children[1].textContent,
};
const failRow = followToolCompleteNode({
  type: "tool.execution_complete", seq: 3,
  data: { toolCallId: "c9", toolName: "edit", success: false,
          error: { code: "failure", message: "Path already exists" } },
});
const failed = {
  cls: failRow.className,
  status: failRow.children[0].children[0].textContent,
  action: failRow.children[0].children[1].textContent,
  preview: failRow.children[1].children[0].textContent,
  moreHidden: failRow.children[1].children[1].hidden,
  result: failRow.children[2].children[3].textContent,
  tags: nodeTags(failRow),
};
const thinking = followThinkingNode({
  type: "assistant.reasoning", data: { content: hostile + "\nwhy" },
});
const thinkHead = thinking.children[0];
const thinkBody = thinking.children[1];
const think = {
  cls: thinking.className,
  hidden: thinkBody.hidden,
  expanded: thinkHead.attrs["aria-expanded"],
  label: thinkHead.children[0].textContent,
  preview: thinkHead.children[1].textContent,
  toggle: thinkHead.children[2].textContent,
  body: thinkBody.textContent,
  tags: nodeTags(thinking),
};
console.log(JSON.stringify({ before, opened, closed, after, failed, think }));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        before = report["before"]
        self.assertEqual(before["cls"], "ev tool running")
        self.assertEqual(before["expanded"], "false")
        self.assertTrue(before["detailsHidden"])
        self.assertEqual(before["toggle"], "details")
        self.assertTrue(before["action"].startswith("Running tests: pytest -q"))
        self.assertIn("…", before["action"])
        self.assertTrue(before["action"].endswith("--tail-marker"))
        # Expand/collapse is explicit and never loses the full command.
        long_command = "pytest -q " + "a" * 180 + " --tail-marker"
        self.assertIn(long_command, before["args"])
        self.assertEqual(json.loads(before["args"])["command"], long_command)
        self.assertFalse(report["opened"]["detailsHidden"])
        self.assertEqual(report["opened"]["expanded"], "true")
        self.assertEqual(report["opened"]["toggle"], "hide")
        self.assertTrue(report["closed"]["detailsHidden"])
        self.assertEqual(report["closed"]["expanded"], "false")
        self.assertEqual(report["closed"]["toggle"], "details")
        # Completion updates the same row; no extra node is appended.
        after = report["after"]
        self.assertIsNone(after["returned"])
        self.assertEqual(after["cls"], "ev tool ok")
        self.assertEqual(after["status"], "✓")
        self.assertFalse(after["previewHidden"])
        self.assertIn("<img src=x", after["preview"])
        self.assertIn("<script>", after["preview"])
        self.assertEqual(after["more"], "+3 lines")
        self.assertFalse(after["moreHidden"])
        hostile = '<img src=x onerror="boom()"> & <script>alert(1)</script>'
        self.assertEqual(after["result"], hostile + "\nsecond\nthird\nfourth")
        self.assertEqual(set(after["tags"]), {"div", "button", "span", "pre"})
        self.assertNotIn("img", after["tags"])
        self.assertNotIn("script", after["tags"])
        self.assertTrue(any("<img src=x" in text and "<script>" in text
                            for text in after["texts"]))
        failed = report["failed"]
        self.assertEqual(failed["cls"], "ev tool bad")
        self.assertEqual(failed["status"], "✗")
        self.assertEqual(failed["action"], "Editing file")
        self.assertIn("Path already exists", failed["preview"])
        self.assertTrue(failed["moreHidden"])
        self.assertIn("Path already exists", failed["result"])
        self.assertEqual(set(failed["tags"]), {"div", "button", "span", "pre"})
        think = report["think"]
        self.assertEqual(think["cls"], "ev thinking")
        self.assertTrue(think["hidden"])
        self.assertEqual(think["expanded"], "false")
        self.assertEqual(think["label"], "thinking")
        self.assertEqual(think["preview"], hostile + " why")
        self.assertEqual(think["toggle"], "details")
        self.assertEqual(think["body"], hostile + "\nwhy")
        self.assertEqual(set(think["tags"]), {"div", "span", "button"})

    @unittest.skipUnless(NODE, "node is required to exercise tool row rendering")
    def test_follow_tool_completion_without_start_and_empty_arguments(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.title = "";
    this.type = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
}
const document = { createElement: (tag) => new El(tag) };
'''
        body = r'''
const orphan = followToolCompleteNode({
  type: "tool.execution_complete", seq: 1,
  data: { toolCallId: "orphan-1", success: true, result: { content: "done" } },
});
const listBashComplete = followToolCompleteNode({
  type: "tool.execution_complete", seq: 2,
  data: { toolCallId: "lb-1", toolName: "list_bash", success: true,
          result: { content: "" } },
});
const listStart = followToolStartNode({
  type: "tool.execution_start", seq: 3,
  data: { toolCallId: "lb-2", toolName: "list_bash", arguments: {} },
});
const matched = followToolCompleteNode({
  type: "tool.execution_complete", seq: 4,
  data: { toolCallId: "lb-2", success: true, result: { content: "" } },
});
const duplicate = followToolCompleteNode({
  type: "tool.execution_complete", seq: 5,
  data: { toolCallId: "lb-2", success: true, result: { content: "again" } },
});
const unknown = followToolCompleteNode({
  type: "tool.execution_complete", seq: 6,
  data: { toolCallId: "u-1", toolName: "mystery_tool", success: true,
          arguments: { path: "/x/y" }, result: { content: "" } },
});
const row = (el) => ({
  action: el.children[0].children[1].textContent,
  args: el.children[2].children[1].textContent,
  status: el.children[0].children[0].textContent,
});
console.log(JSON.stringify({
  orphan: row(orphan),
  listBashComplete: row(listBashComplete),
  listStart: row(listStart),
  matchedReturned: matched,
  duplicateReturned: duplicate,
  unknown: row(unknown),
}));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        # A completion with no start row, no toolName and no arguments (the
        # live payload shape) must not fall back to generic "Using tool".
        orphan = report["orphan"]
        self.assertEqual(orphan["action"], "Tool call")
        self.assertNotEqual(orphan["action"], "Using tool")
        self.assertEqual(orphan["args"], "(no arguments)")
        # list_bash carries {} arguments; expand shows explicit empty state.
        lb = report["listBashComplete"]
        self.assertEqual(lb["action"], "Listing bash sessions")
        self.assertEqual(lb["args"], "(no arguments)")
        start = report["listStart"]
        self.assertEqual(start["action"], "Listing bash sessions")
        self.assertEqual(start["args"], "(no arguments)")
        self.assertNotIn("{}", start["args"])
        # Matching completion without toolName updates the start row in place;
        # a duplicate completion does not append a fresh generic row.
        self.assertIsNone(report["matchedReturned"])
        self.assertIsNone(report["duplicateReturned"])
        self.assertEqual(start["status"], "✓")
        self.assertEqual(start["action"], "Listing bash sessions")
        # Unknown tools still name the raw tool.
        unknown = report["unknown"]
        self.assertEqual(unknown["action"], "Using mystery_tool: /x/y")
        self.assertIn("/x/y", unknown["args"])

    @unittest.skipUnless(NODE, "node is required to exercise thinking disclosure")
    def test_follow_thinking_blocks_are_collapsible_and_stream_in_place(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.title = "";
    this.type = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
}
const document = { createElement: (tag) => new El(tag) };
function nodeTags(root) {
  const out = [root.tag];
  (root.children || []).forEach((child) => out.push.apply(out, nodeTags(child)));
  return out;
}
'''
        body = r'''
const hostile = '<img src=x onerror="boom()"> & <script>alert(1)</script>';
const first = followThinkingNode({
  type: "assistant.thought_delta", seq: 1,
  data: { content: hostile + "\nfirst thought" },
});
const head = first.children[0];
const nodeBody = first.children[1];
const collapsed = {
  cls: first.className,
  headTag: head.tag,
  expanded: head.attrs["aria-expanded"],
  bodyRole: nodeBody.attrs.role,
  hidden: nodeBody.hidden,
  label: head.children[0].textContent,
  preview: head.children[1].textContent,
  toggle: head.children[2].textContent,
  body: nodeBody.textContent,
  tags: nodeTags(first),
};
head.click();
const expanded = {
  hidden: nodeBody.hidden,
  expanded: head.attrs["aria-expanded"],
  toggle: head.children[2].textContent,
};
const second = followThinkingNode({
  type: "assistant.thought_delta", seq: 2, data: { content: "\nsecond delta" },
});
const streamedOpen = {
  same: second === first,
  hidden: nodeBody.hidden,
  expanded: head.attrs["aria-expanded"],
  preview: head.children[1].textContent,
  body: nodeBody.textContent,
};
head.click();
const third = followThinkingNode({
  type: "assistant.thought_delta", seq: 3, data: { content: "\nthird delta" },
});
const streamedClosed = {
  same: third === first,
  hidden: nodeBody.hidden,
  expanded: head.attrs["aria-expanded"],
  toggle: head.children[2].textContent,
  preview: head.children[1].textContent,
  body: nodeBody.textContent,
};
const nonStream = followThinkingNode({
  type: "assistant.reasoning", seq: 4, data: { content: "final\nreasoning" },
});
const finalBlock = {
  separate: nonStream !== first,
  hidden: nonStream.children[1].hidden,
  preview: nonStream.children[0].children[1].textContent,
  body: nonStream.children[1].textContent,
};
console.log(JSON.stringify({ collapsed, expanded, streamedOpen, streamedClosed, finalBlock }));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        hostile = '<img src=x onerror="boom()"> & <script>alert(1)</script>'
        collapsed = report["collapsed"]
        self.assertEqual(collapsed["cls"], "ev thinking")
        self.assertEqual(collapsed["headTag"], "button")
        self.assertEqual(collapsed["expanded"], "false")
        self.assertEqual(collapsed["bodyRole"], "region")
        self.assertTrue(collapsed["hidden"])
        self.assertEqual(collapsed["label"], "thinking")
        self.assertEqual(collapsed["preview"], hostile + " first thought")
        self.assertEqual(collapsed["toggle"], "details")
        self.assertEqual(collapsed["body"], hostile + "\nfirst thought")
        self.assertEqual(set(collapsed["tags"]), {"div", "span", "button"})
        self.assertNotIn("img", collapsed["tags"])
        self.assertNotIn("script", collapsed["tags"])
        expanded = report["expanded"]
        self.assertFalse(expanded["hidden"])
        self.assertEqual(expanded["expanded"], "true")
        self.assertEqual(expanded["toggle"], "hide")
        streamed_open = report["streamedOpen"]
        self.assertTrue(streamed_open["same"])
        self.assertFalse(streamed_open["hidden"])
        self.assertEqual(streamed_open["expanded"], "true")
        self.assertEqual(streamed_open["body"], hostile + "\nfirst thoughtsecond delta")
        self.assertEqual(streamed_open["preview"], hostile + " first thoughtsecond delta")
        streamed_closed = report["streamedClosed"]
        self.assertTrue(streamed_closed["same"])
        self.assertTrue(streamed_closed["hidden"])
        self.assertEqual(streamed_closed["expanded"], "false")
        self.assertEqual(streamed_closed["toggle"], "details")
        self.assertEqual(streamed_closed["body"], hostile + "\nfirst thoughtsecond deltathird delta")
        self.assertEqual(streamed_closed["preview"], hostile + " first thoughtsecond deltathird delta")
        final = report["finalBlock"]
        self.assertTrue(final["separate"])
        self.assertTrue(final["hidden"])
        self.assertEqual(final["preview"], "final reasoning")
        self.assertEqual(final["body"], "final\nreasoning")

    @unittest.skipUnless(NODE, "node is required to exercise live progress header")
    def test_follow_progress_header_updates_live_from_events(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  click() { (this.listeners.click || []).forEach((fn) => fn(this)); }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_1" };
const progressEls = {
  "#run-progress": new El("div"),
  "#rp-agent": new El("span"),
  "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"),
  "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"),
  "#rp-last": new El("span"),
  "#rp-tools": new El("span"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-turn", "#rp-tokens", "#rp-last"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const $ = (sel) => progressEls[sel] || null;
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
'''
        body = r'''
const base = Date.parse("2026-01-01T00:00:00Z");
Date.now = () => base + 95000;
const snap = () => ({
  hidden: progressEls["#run-progress"].hidden,
  aria: progressEls["#run-progress"].attrs["aria-label"] || "",
  agent: progressEls["#rp-agent"].textContent,
  status: progressEls["#rp-status"].textContent,
  statusCls: progressEls["#rp-status"].className,
  elapsed: progressEls["#rp-elapsed"].textContent,
  turn: progressEls["#rp-turn"].textContent,
  turnHidden: progressEls["#rp-turn"].hidden,
  tokens: progressEls["#rp-tokens"].textContent,
  tokensHidden: progressEls["#rp-tokens"].hidden,
  last: progressEls["#rp-last"].textContent,
  lastHidden: progressEls["#rp-last"].hidden,
  tools: progressEls["#rp-tools"].textContent,
  action: progressEls["#rp-action"].textContent,
  timers: Object.keys(__timers).length,
});
beginFollowRun({
  id: "run_abcdef123456", agent: "frontend", status: "running",
  started_at: "2026-01-01T00:00:00Z",
});
const initial = snap();
noteFollowEvent({
  type: "assistant.turn_start", ts: "2026-01-01T00:00:00Z",
  data: { turnId: "0" },
});
const turnStart = snap();
noteFollowEvent({
  type: "user.message", ts: "2026-01-01T00:00:01Z",
  data: { content: "do the thing" },
});
noteFollowEvent({
  type: "assistant.message", ts: "2026-01-01T00:00:01Z",
  data: { turnId: "0", content: "working", outputTokens: 120 },
});
const callOne = snap();
noteFollowEvent({
  type: "tool.execution_start", ts: "2026-01-01T00:00:02Z",
  data: { toolCallId: "c1", toolName: "bash",
          arguments: { command: "pytest -q system/tests" } },
});
const running = snap();
noteFollowEvent({
  type: "tool.execution_complete", ts: "2026-01-01T00:00:10Z",
  data: { toolCallId: "c1", success: true, result: { content: "ok" },
          toolTelemetry: { metrics: { context_current_tokens: 500 } } },
});
const toolDone = snap();
noteFollowEvent({
  type: "tool.execution_start", ts: "2026-01-01T00:00:11Z",
  data: { toolCallId: "c2", toolName: "view", arguments: { path: "a.py" } },
});
noteFollowEvent({
  type: "tool.execution_complete", ts: "2026-01-01T00:00:12Z",
  data: { toolCallId: "c2", success: false,
          error: { code: "failure", message: "missing file" } },
});
const toolFailed = snap();
noteFollowEvent({
  type: "assistant.message", ts: "2026-01-01T00:00:13Z",
  data: { turnId: "1", content: "done", outputTokens: 80 },
});
const callTwo = snap();
noteFollowEvent({
  type: "result", ts: "2026-01-01T00:02:00Z", data: { exitCode: 0 },
});
const finished = snap();
clearFollowActivity();
const cleared = snap();
console.log(JSON.stringify({
  initial, turnStart, callOne, running, toolDone, toolFailed, callTwo, finished, cleared,
}));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        initial = report["initial"]
        self.assertFalse(initial["hidden"])
        self.assertEqual(initial["agent"], "agent frontend")
        self.assertEqual(initial["status"], "running")
        self.assertIn("running", initial["statusCls"])
        self.assertEqual(initial["elapsed"], "1m 35s")
        self.assertEqual(initial["tools"], "0 tool calls")
        self.assertEqual(initial["action"], "waiting for activity…")
        self.assertIn("Run progress: agent frontend · running · 1m 35s · 0 tool calls",
                      initial["aria"])
        self.assertEqual(initial["timers"], 1)
        # No fabricated zeros: telemetry stays empty and hidden until events.
        for key in ("turn", "tokens", "last"):
            self.assertEqual(initial[key], "")
        for key in ("turnHidden", "tokensHidden", "lastHidden"):
            self.assertTrue(initial[key])
        turn_start = report["turnStart"]
        self.assertEqual(turn_start["turn"], "turn 1")
        self.assertFalse(turn_start["turnHidden"])
        self.assertTrue(turn_start["tokensHidden"])
        self.assertTrue(turn_start["lastHidden"])
        self.assertIn("turn 1", turn_start["aria"])
        call_one = report["callOne"]
        self.assertEqual(call_one["turn"], "turn 1")
        self.assertEqual(call_one["tokens"], "tokens 120 total")
        self.assertEqual(call_one["last"], "last call 120")
        self.assertFalse(call_one["tokensHidden"])
        self.assertFalse(call_one["lastHidden"])
        self.assertIn("turn 1 · tokens 120 total · last call 120", call_one["aria"])
        running = report["running"]
        self.assertEqual(running["tools"], "0 tool calls · 1 running")
        self.assertEqual(running["action"], "now: Running tests: pytest -q system/tests")
        self.assertEqual(running["tokens"], "tokens 120 total")
        self.assertEqual(running["last"], "last call 120")
        tool_done = report["toolDone"]
        self.assertEqual(tool_done["tools"], "1 tool call")
        self.assertEqual(tool_done["action"],
                         "last: Completed: Running tests: pytest -q system/tests")
        self.assertEqual(tool_done["tokens"], "tokens 120 total")
        self.assertEqual(tool_done["last"], "last call 120")
        tool_failed = report["toolFailed"]
        self.assertEqual(tool_failed["tools"], "2 tool calls · 1 failed")
        self.assertEqual(tool_failed["action"], "last: Failed: Reading file a.py")
        call_two = report["callTwo"]
        self.assertEqual(call_two["turn"], "turn 2")
        self.assertEqual(call_two["tokens"], "tokens 700 total")
        self.assertEqual(call_two["last"], "last call 580")
        self.assertIn("turn 2 · tokens 700 total · last call 580", call_two["aria"])
        finished = report["finished"]
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["statusCls"], "rp-status completed")
        self.assertEqual(finished["elapsed"], "2m 00s")
        self.assertEqual(finished["action"], "last: Run completed (exit 0)")
        self.assertEqual(finished["timers"], 0)
        self.assertEqual(finished["tokens"], "tokens 700 total")
        self.assertEqual(finished["last"], "last call 580")
        cleared = report["cleared"]
        self.assertTrue(cleared["hidden"])
        self.assertEqual(cleared["timers"], 0)
        for key in ("turn", "tokens", "last"):
            self.assertEqual(cleared[key], "")
        for key in ("turnHidden", "tokensHidden", "lastHidden"):
            self.assertTrue(cleared[key])

    @unittest.skipUnless(NODE, "node is required to exercise server telemetry folding")
    def test_follow_telemetry_prefers_server_snapshot_over_client_folding(self):
        # PR #1642 contract: run payloads and SSE usage frames carry turns,
        # turn_id and usage{running_total,last_call,last_call_input,
        # last_call_output,requests,...}. The server snapshot wins over the
        # event-folded estimate; zeros never fabricate or erase a real count.
        body = r'''
const initial = followTelemetryInit();
const folded = followTelemetryEvent(followTelemetryEvent(initial, {
  type: "assistant.turn_start", data: { turnId: "2" },
}), { type: "assistant.message", data: { turnId: "2", outputTokens: 100 } });
const empty = followTelemetryRun(folded, {
  turns: 0, turn_id: null,
  usage: { running_total: 0, last_call: 0, last_call_input: 0,
           last_call_output: 0, requests: 0 },
});
const snapshot = followTelemetryRun(folded, {
  turns: 27, turn_id: "26",
  usage: { running_total: 4321940, last_call: 120278,
           last_call_input: 119870, last_call_output: 408, requests: 37,
           lastCallInputTokens: 119870, lastCallOutputTokens: 408,
           totalUserRequests: 3, totalNanoAiu: 42, totalPremiumRequests: 3,
           modelMetrics: { m1: { requests: { count: 4 },
             usage: { inputTokens: 1000, outputTokens: 200 } } } },
});
const noLast = followTelemetryUsage(folded, {
  running_total: 2000, last_call: 0, last_call_input: 0,
  last_call_output: 0, requests: 5,
});
const camel = followTelemetryUsage(initial, {
  lastCallInputTokens: 700, lastCallOutputTokens: 80,
  modelMetrics: { m1: { requests: { count: 4 },
    usage: { inputTokens: 1000, outputTokens: 200 } } },
});
const idOnly = followTelemetryRun(initial, {
  turns: 0, turn_id: "4", usage: null,
});
const model = (t) => progressHeaderModel({
  agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
  turn: followTurnNumber(t), tokensTotal: t.totalTokens,
  lastCallTokens: t.lastCallTokens,
});
console.log(JSON.stringify({
  foldedTurn: followTurnNumber(folded), empty, emptyModel: model(empty),
  snapshot, snapshotTurn: followTurnNumber(snapshot),
  snapshotModel: model(snapshot), noLast, camel,
  idOnlyTurn: followTurnNumber(idOnly), bareTurn: followTurnNumber(initial),
}));
'''
        report = json.loads(self._dock_js(
            "// --8<-- follow-activity:pure",
            "// --8<-- end follow-activity:pure", "", body))
        self.assertEqual(report["foldedTurn"], 3)
        self.assertEqual(report["bareTurn"], None)
        # A zeroed server snapshot leaves the live event estimate in place.
        empty = report["empty"]
        self.assertEqual(empty["totalTokens"], 100)
        self.assertEqual(empty["lastCallTokens"], 100)
        self.assertEqual(report["emptyModel"]["turn"], "turn 3")
        self.assertEqual(report["emptyModel"]["tokens"], "tokens 100 total")
        self.assertEqual(report["emptyModel"]["lastCall"], "last call 100")
        # snake_case running_total/last_call/requests are canonical and beat
        # camelCase/modelMetrics totals carried alongside them.
        snapshot = report["snapshot"]
        self.assertEqual(snapshot["totalTokens"], 4321940)
        self.assertEqual(snapshot["lastCallTokens"], 120278)
        self.assertEqual(snapshot["lastCallInputTokens"], 119870)
        self.assertEqual(snapshot["lastCallOutputTokens"], 408)
        self.assertEqual(snapshot["requests"], 37)
        self.assertEqual(snapshot["nanoAiu"], 42)
        self.assertEqual(snapshot["premiumRequests"], 3)
        self.assertEqual(snapshot["turns"], 27)
        self.assertEqual(snapshot["turnId"], "26")
        self.assertEqual(report["snapshotTurn"], 27)
        self.assertEqual(report["snapshotModel"]["turn"], "turn 27")
        self.assertEqual(report["snapshotModel"]["tokens"],
                         "tokens 4321940 total")
        self.assertEqual(report["snapshotModel"]["lastCall"],
                         "last call 120278")
        # Totals without a last-call snapshot keep the prior last-call count.
        no_last = report["noLast"]
        self.assertEqual(no_last["totalTokens"], 2000)
        self.assertEqual(no_last["lastCallTokens"], 100)
        self.assertEqual(no_last["requests"], 5)
        # Older camelCase usage.json payloads still fold modelMetrics counts.
        camel = report["camel"]
        self.assertEqual(camel["totalTokens"], 1200)
        self.assertEqual(camel["lastCallTokens"], 780)
        self.assertEqual(camel["requests"], 4)
        # Without a turns count a numeric turn_id is still authoritative.
        self.assertEqual(report["idOnlyTurn"], 5)

    @unittest.skipUnless(NODE, "node is required to exercise live server telemetry")
    def test_follow_header_applies_server_usage_frame_without_reload(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_live" };
const progressEls = {
  "#run-progress": new El("div"),
  "#rp-agent": new El("span"),
  "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"),
  "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"),
  "#rp-last": new El("span"),
  "#rp-tools": new El("span"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-turn", "#rp-tokens", "#rp-last"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const $ = (sel) => progressEls[sel] || null;
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
'''
        body = r'''
const base = Date.parse("2026-01-01T00:00:00Z");
Date.now = () => base + 5000;
const snap = () => ({
  turn: progressEls["#rp-turn"].textContent,
  turnHidden: progressEls["#rp-turn"].hidden,
  tokens: progressEls["#rp-tokens"].textContent,
  tokensHidden: progressEls["#rp-tokens"].hidden,
  last: progressEls["#rp-last"].textContent,
  lastHidden: progressEls["#rp-last"].hidden,
  aria: progressEls["#run-progress"].attrs["aria-label"] || "",
  timers: Object.keys(__timers).length,
});
beginFollowRun({
  id: "run_live", agent: "ops", status: "running",
  started_at: "2026-01-01T00:00:00Z",
});
const initial = snap();
applyFollowTelemetry({
  run_id: "run_live", status: "running", turns: 4, turn_id: "3",
  usage: { running_total: 10500, last_call: 1280, last_call_input: 1200,
           last_call_output: 80, requests: 4 },
});
const opened = snap();
applyFollowTelemetry({
  run_id: "run_other", status: "running", turns: 9, turn_id: "8",
  usage: { running_total: 99999, last_call: 9999 },
});
const foreign = snap();
applyFollowTelemetry({
  run_id: "run_live", status: "running", turns: 5, turn_id: "4",
  usage: { running_total: 21120, last_call: 2620, last_call_input: 2500,
           last_call_output: 120, requests: 5 },
});
const live = snap();
applyFollowTelemetry(null);
const junk = snap();
applyFollowTelemetry({
  run_id: "run_live", status: "completed", turns: 6, turn_id: "5",
  usage: { running_total: 30000, last_call: 4000, last_call_input: 3900,
           last_call_output: 100, requests: 7 },
});
const done = snap();
console.log(JSON.stringify({ initial, opened, foreign, live, junk, done }));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        initial = report["initial"]
        for key in ("turn", "tokens", "last"):
            self.assertEqual(initial[key], "")
        for key in ("turnHidden", "tokensHidden", "lastHidden"):
            self.assertTrue(initial[key])
        self.assertEqual(initial["timers"], 1)
        # The first usage frame paints turn, running total and last call.
        opened = report["opened"]
        self.assertEqual(opened["turn"], "turn 4")
        self.assertFalse(opened["turnHidden"])
        self.assertEqual(opened["tokens"], "tokens 10500 total")
        self.assertFalse(opened["tokensHidden"])
        self.assertEqual(opened["last"], "last call 1280")
        self.assertFalse(opened["lastHidden"])
        self.assertIn("turn 4 · tokens 10500 total · last call 1280", opened["aria"])
        # A frame for a different run cannot overwrite the followed run.
        self.assertEqual(report["foreign"], opened)
        # A later frame changes the last call while the total accumulates.
        live = report["live"]
        self.assertEqual(live["turn"], "turn 5")
        self.assertEqual(live["tokens"], "tokens 21120 total")
        self.assertEqual(live["last"], "last call 2620")
        self.assertIn("turn 5 · tokens 21120 total · last call 2620", live["aria"])
        self.assertEqual(report["junk"], live)
        # A terminal status on the frame finishes the header and stops the clock.
        done = report["done"]
        self.assertEqual(done["turn"], "turn 6")
        self.assertEqual(done["tokens"], "tokens 30000 total")
        self.assertEqual(done["last"], "last call 4000")
        self.assertEqual(done["timers"], 0)

    @unittest.skipUnless(NODE, "node is required to exercise stream telemetry wiring")
    def test_follow_panel_wires_server_usage_route_and_sse_usage_frame(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "", lastSeq: 0 };
const TOKEN = "";
const runTiming = {
  enabled: true, duration_ms: 123456.7, model_wait_ms: 61000.2,
  tool_ms: 42000.4,
  phases: {
    prompt_assembly: { duration_ms: 1200 },
    model_wait: { duration_ms: 61000.2, calls: 5, failures: 0 },
    tool_execution: { duration_ms: 42000.4, calls: 9 },
    verify: { duration_ms: 3000, commands: 1, failed: 0 },
    settle: { duration_ms: 250 },
  },
  turns: [
    { turn_id: "3", duration_ms: null, model_wait_ms: 2500.5, model_calls: 1,
      tool_ms: 750, tool_calls: 1 },
  ],
};
const topTiming = {
  enabled: true, duration_ms: 5000, model_wait_ms: 3000, tool_ms: 2000,
  phases: { model_wait: { duration_ms: 3000 },
            tool_execution: { duration_ms: 2000 } },
  turns: [{ turn_id: "1", duration_ms: 5000, model_wait_ms: 3000,
            tool_ms: 2000, tool_calls: 1 }],
};
const progressEls = {
  "#run-progress": new El("div"),
  "#rp-agent": new El("span"),
  "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"),
  "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"),
  "#rp-last": new El("span"),
  "#rp-tools": new El("span"),
  "#rp-timing": new El("div"),
  "#rp-api": new El("span"),
  "#rp-tooltime": new El("span"),
  "#rp-turntiming": new El("span"),
  "#rp-phases": new El("div"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-turn", "#rp-tokens", "#rp-last", "#rp-timing",
                   "#rp-api", "#rp-tooltime", "#rp-turntiming", "#rp-phases"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const transcriptEl = new El("div");
transcriptEl.classList = { removed: [], remove(c) { this.removed.push(c); } };
const $ = (sel) => (sel === "#transcript" ? transcriptEl : progressEls[sel] || null);
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
function loadOverview() {}
const calls = [];
const plainUsage = { running_total: 5000, last_call: 900, last_call_input: 850,
                     last_call_output: 50, requests: 2 };
const runs = {
  run_live: { id: "run_live", status: "running", turns: 4, turn_id: "3",
    timing: runTiming,
    usage: { running_total: 10500, last_call: 1280, last_call_input: 1200,
             last_call_output: 80, requests: 4 } },
  run_plain: { id: "run_plain", status: "completed", turns: 2, turn_id: "1" },
  run_none: { id: "run_none", status: "running", turns: 1, turn_id: "0" },
};
async function api(path) {
  calls.push(path);
  let m = path.match(/^\/api\/runs\/([^/]+)\/events\?after=0$/);
  if (m) return { run: runs[m[1]], events: [],
                  timing: m[1] === "run_plain" ? topTiming : undefined };
  m = path.match(/^\/api\/runs\/([^/]+)\/usage$/);
  if (m && m[1] === "run_plain") return plainUsage;
  if (m && m[1] === "run_none") throw new Error("404 not found");
  throw new Error("unexpected " + path);
}
let appendEvents = (events) => { events.forEach(noteFollowEvent); };
const streams = [];
class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.listeners = {};
    this.closed = false;
    streams.push(this);
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  emit(type, data) {
    if (type === "message") {
      if (this.onmessage) this.onmessage({ data });
      return;
    }
    (this.listeners[type] || []).forEach((fn) => fn({ data }));
  }
  close() { this.closed = true; }
}
const EventSource = FakeEventSource;
''' + self._block("async function loadEvents", "async function openMessage") + "\n"
        body = r'''
(async () => {
  const snap = () => ({
    turn: progressEls["#rp-turn"].textContent,
    turnHidden: progressEls["#rp-turn"].hidden,
    tokens: progressEls["#rp-tokens"].textContent,
    tokensHidden: progressEls["#rp-tokens"].hidden,
    last: progressEls["#rp-last"].textContent,
    lastHidden: progressEls["#rp-last"].hidden,
    api: progressEls["#rp-api"].textContent,
    apiHidden: progressEls["#rp-api"].hidden,
    tooltime: progressEls["#rp-tooltime"].textContent,
    turntiming: progressEls["#rp-turntiming"].textContent,
    phases: progressEls["#rp-phases"].textContent,
    phasesHidden: progressEls["#rp-phases"].hidden,
    timingHidden: progressEls["#rp-timing"].hidden,
    status: progressEls["#rp-status"].textContent,
    aria: progressEls["#run-progress"].attrs["aria-label"] || "",
    runId: followActivity.runId,
  });
  state.runId = "run_live";
  await loadEvents("run_live");
  const loaded = snap();
  const loadCalls = calls.slice();
  startStream("run_live");
  const es = streams[streams.length - 1];
  const streamUrl = es.url;
  es.emit("usage", JSON.stringify({
    run_id: "run_live", status: "running", turns: 5, turn_id: "4",
    usage: { running_total: 21120, last_call: 2620, last_call_input: 2500,
             last_call_output: 120, requests: 5 },
    timing: {
      enabled: true, duration_ms: 130000, model_wait_ms: 62000, tool_ms: 43000,
      phases: { prompt_assembly: { duration_ms: 1500 },
                model_wait: { duration_ms: 62000 },
                tool_execution: { duration_ms: 43000 },
                verify: { duration_ms: 0 },
                settle: { duration_ms: 500 } },
      turns: [{ turn_id: "4", model_wait_ms: 3100, tool_ms: 850,
                tool_calls: 2 }],
    },
  }));
  const live = snap();
  es.emit("usage", JSON.stringify({
    run_id: "run_other", status: "running", turns: 99, turn_id: "98",
    usage: { running_total: 99999, last_call: 9999 },
    timing: { enabled: true, model_wait_ms: 99999, tool_ms: 99999 },
  }));
  const foreign = snap();
  let batchSeen = null;
  appendEvents = (batch) => { batchSeen = batch; };
  es.emit("message", JSON.stringify([{ seq: 7, type: "assistant.message" }]));
  const batchOut = batchSeen;
  const plainStart = calls.length;
  state.runId = "run_plain";
  await loadEvents("run_plain");
  const fallback = snap();
  const fallbackCalls = calls.slice(plainStart);
  state.runId = "run_none";
  await loadEvents("run_none");
  const missing = snap();
  console.log(JSON.stringify({ loaded, loadCalls, streamUrl, live, foreign,
    batchSeen: batchOut, fallback, fallbackCalls, missing }));
})();
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        loaded = report["loaded"]
        self.assertEqual(loaded["runId"], "run_live")
        self.assertEqual(loaded["turn"], "turn 4")
        self.assertEqual(loaded["tokens"], "tokens 10500 total")
        self.assertEqual(loaded["last"], "last call 1280")
        self.assertEqual(loaded["status"], "running")
        self.assertEqual(loaded["api"], "api wait 1m 01s")
        self.assertEqual(loaded["tooltime"], "tool time 42s")
        self.assertEqual(loaded["turntiming"], "this turn: api wait 2.5s · tools 750ms")
        self.assertIn("phases: prompt 1.2s · model 1m 01s · tools 42s · verify 3s · settle 250ms",
                      loaded["phases"])
        self.assertIn("turn 4 · tokens 10500 total · last call 1280", loaded["aria"])
        # The run payload already had usage, so no second /usage request.
        self.assertEqual(report["loadCalls"], ["/api/runs/run_live/events?after=0"])
        self.assertEqual(report["streamUrl"], "/api/runs/run_live/stream?after=0")
        # The named SSE usage frame updates the header live without reload.
        live = report["live"]
        self.assertEqual(live["turn"], "turn 5")
        self.assertEqual(live["tokens"], "tokens 21120 total")
        self.assertEqual(live["last"], "last call 2620")
        self.assertEqual(live["api"], "api wait 1m 02s")
        self.assertEqual(live["tooltime"], "tool time 43s")
        self.assertEqual(live["turntiming"], "this turn: api wait 3.1s · tools 850ms")
        self.assertIn("verify 0ms · settle 500ms", live["phases"])
        self.assertEqual(report["foreign"], live)
        # The default onmessage event batch is unchanged.
        self.assertEqual(report["batchSeen"], [{"seq": 7, "type": "assistant.message"}])
        # Payload without usage falls back to GET /api/runs/<id>/usage.
        fallback = report["fallback"]
        self.assertEqual(report["fallbackCalls"],
                         ["/api/runs/run_plain/events?after=0",
                          "/api/runs/run_plain/usage"])
        self.assertEqual(fallback["runId"], "run_plain")
        self.assertEqual(fallback["turn"], "turn 2")
        self.assertEqual(fallback["tokens"], "tokens 5000 total")
        self.assertEqual(fallback["last"], "last call 900")
        self.assertEqual(fallback["status"], "completed")
        # Top-level timing on the events response seeds the header too.
        self.assertEqual(fallback["api"], "api wait 3s")
        self.assertEqual(fallback["tooltime"], "tool time 2s")
        self.assertEqual(fallback["turntiming"], "this turn: api wait 3s · tools 2s")
        self.assertIn("model 3s · tools 2s", fallback["phases"])
        # A missing /usage route still paints the turn from the run payload.
        missing = report["missing"]
        self.assertEqual(missing["runId"], "run_none")
        self.assertEqual(missing["turn"], "turn 1")
        self.assertTrue(missing["tokensHidden"])
        self.assertTrue(missing["lastHidden"])
        # Without timing anywhere the timing rows stay hidden.
        self.assertTrue(missing["timingHidden"])
        self.assertEqual(missing["api"], "")

    @unittest.skipUnless(NODE, "node is required to exercise timing telemetry folding")
    def test_follow_timing_folds_phases_turns_and_api_wait(self):
        body = r'''
const raw = {
  enabled: true, duration_ms: 123456.7,
  model_wait_ms: 61000.2, tool_ms: 42000.4,
  phases: {
    prompt_assembly: { duration_ms: 1200 },
    model_wait: { duration_ms: 61000.2, calls: 5, failures: 0 },
    tool_execution: { duration_ms: 42000.4, calls: 9 },
    verify: { duration_ms: 3000, commands: 1, failed: 0 },
    settle: { duration_ms: 0 },
  },
  turn_count: 2,
  turns: [
    { turn_id: "0", duration_ms: 50000, model_wait_ms: 30000, model_calls: 2,
      tool_ms: 15000, tool_calls: 3 },
    { turn_id: "1", duration_ms: null, model_wait_ms: 2500.5, model_calls: 1,
      tool_ms: 750, tool_calls: 1 },
  ],
  tools: { bash: { count: 4, total_ms: 12000, p50_ms: 2000, p90_ms: 6000,
                   max_ms: 7000 } },
};
const initial = followTimingInit();
const timing = followTimingSnapshot(initial, raw);
const telemetry = followTelemetryRun(followTelemetryInit(), {
  turns: 2, turn_id: "1",
});
const turnTiming = followTurnTiming(timing, telemetry);
const model = progressHeaderModel({
  agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
  durationMs: timing.durationMs, apiWaitMs: timing.modelWaitMs,
  toolMs: timing.toolMs, phases: timing.phases, turnTiming,
  turn: followTurnNumber(telemetry), tokensTotal: 1000, lastCallTokens: 200,
});
const bare = progressHeaderModel({
  agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
});
const noop = followTimingSnapshot(timing, null);
const empty = followTimingSnapshot(timing, {});
const disabled = followTimingSnapshot(timing, {
  enabled: false, duration_ms: 100,
});
const partial = followTimingSnapshot(timing, {
  tool_ms: 5000,
  turns: [{ turn_id: "2", model_wait_ms: 10, tool_ms: 5, tool_calls: 1 }],
});
const phaseOnly = followTimingSnapshot(followTimingInit(), {
  enabled: true,
  phases: { model_wait: { duration_ms: 1250 },
            tool_execution: { duration_ms: 2400 } },
});
const byCount = followTurnTiming(timing, { turnId: "", turns: 2 });
const noTurn = followTurnTiming(timing, { turnId: "9", turns: 0 });
const formats = [0, 450, 999.6, 1500, 12000, 65000, -1, "bad", null, "250"]
  .map(followFormatMs);
console.log(JSON.stringify({
  initial, timing, turnTiming, model,
  modelText: progressHeaderText(model),
  bare, bareText: progressHeaderText(bare),
  noop, empty, disabled, partial, phaseOnly, byCount, noTurn, formats,
}));
'''
        report = json.loads(self._dock_js(
            "// --8<-- follow-activity:pure",
            "// --8<-- end follow-activity:pure", "", body))
        initial = report["initial"]
        self.assertFalse(initial["enabled"])
        self.assertIsNone(initial["durationMs"])
        self.assertEqual(initial["turns"], [])
        timing = report["timing"]
        self.assertTrue(timing["enabled"])
        self.assertEqual(timing["durationMs"], 123456.7)
        self.assertEqual(timing["modelWaitMs"], 61000.2)
        self.assertEqual(timing["toolMs"], 42000.4)
        self.assertEqual(timing["phases"], {
            "promptAssemblyMs": 1200, "modelWaitMs": 61000.2,
            "toolExecutionMs": 42000.4, "verifyMs": 3000, "settleMs": 0,
        })
        self.assertEqual(len(timing["turns"]), 2)
        self.assertEqual(timing["turns"][1]["turnId"], "1")
        self.assertEqual(timing["turns"][1]["modelWaitMs"], 2500.5)
        self.assertEqual(timing["turns"][1]["toolMs"], 750)
        self.assertEqual(timing["turns"][1]["toolCalls"], 1)
        # The current turn rollup renders api wait and tool time per turn.
        turn_timing = report["turnTiming"]
        self.assertEqual(turn_timing["turnId"], "1")
        model = report["model"]
        self.assertEqual(model["elapsed"], "2m 03s")
        self.assertEqual(model["apiWait"], "api wait 1m 01s")
        self.assertEqual(model["toolTime"], "tool time 42s")
        self.assertEqual(model["turnTiming"],
                         "this turn: api wait 2.5s · tools 750ms")
        self.assertEqual(
            model["phases"],
            "phases: prompt 1.2s · model 1m 01s · tools 42s · verify 3s · settle 0ms")
        text = report["modelText"]
        self.assertIn("2m 03s", text)
        self.assertIn("turn 2 · tokens 1000 total · last call 200", text)
        self.assertIn("api wait 1m 01s", text)
        self.assertIn("tool time 42s", text)
        self.assertIn("this turn: api wait 2.5s · tools 750ms", text)
        self.assertIn("phases: prompt 1.2s", text)
        # Without timing inputs the header omits every timing field.
        bare = report["bare"]
        for key in ("apiWait", "toolTime", "turnTiming", "phases"):
            self.assertEqual(bare[key], "")
        for banned in ("api wait", "tool time", "this turn", "phases:"):
            self.assertNotIn(banned, report["bareText"])
        # Missing or empty snapshots are a no-op; disabled clears the timing.
        self.assertEqual(report["noop"], timing)
        self.assertEqual(report["empty"], timing)
        disabled = report["disabled"]
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["turns"], [])
        self.assertIsNone(disabled["phases"]["settleMs"])
        # A partial update touches only the fields it carries.
        partial = report["partial"]
        self.assertEqual(partial["durationMs"], 123456.7)
        self.assertEqual(partial["modelWaitMs"], 61000.2)
        self.assertEqual(partial["toolMs"], 5000)
        self.assertEqual([t["turnId"] for t in partial["turns"]], ["2"])
        # Phase blocks remain a fallback when top-level totals are omitted.
        phase_only = report["phaseOnly"]
        self.assertEqual(phase_only["modelWaitMs"], 1250)
        self.assertEqual(phase_only["toolMs"], 2400)
        self.assertTrue(phase_only["enabled"])
        # The server turn count resolves the current rollup without a turn_id.
        self.assertEqual(report["byCount"]["turnId"], "1")
        self.assertIsNone(report["noTurn"])
        self.assertEqual(report["formats"], [
            "0ms", "450ms", "1s", "1.5s", "12s", "1m 05s", "", "", "", "250ms",
        ])

    @unittest.skipUnless(NODE, "node is required to exercise live timing header")
    def test_follow_header_renders_server_timing_and_hides_it_when_absent(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_t" };
const progressEls = {
  "#run-progress": new El("div"),
  "#rp-agent": new El("span"),
  "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"),
  "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"),
  "#rp-last": new El("span"),
  "#rp-tools": new El("span"),
  "#rp-timing": new El("div"),
  "#rp-api": new El("span"),
  "#rp-tooltime": new El("span"),
  "#rp-turntiming": new El("span"),
  "#rp-phases": new El("div"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-turn", "#rp-tokens", "#rp-last", "#rp-timing",
                   "#rp-api", "#rp-tooltime", "#rp-turntiming", "#rp-phases"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const $ = (sel) => progressEls[sel] || null;
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
'''
        body = r'''
const base = Date.parse("2026-01-01T00:00:00Z");
Date.now = () => base + 5000;
const rawTiming = {
  enabled: true, duration_ms: 123456.7, model_wait_ms: 61000.2,
  tool_ms: 42000.4,
  phases: {
    prompt_assembly: { duration_ms: 1200 },
    model_wait: { duration_ms: 61000.2, calls: 5, failures: 0 },
    tool_execution: { duration_ms: 42000.4, calls: 9 },
    verify: { duration_ms: 3000, commands: 1, failed: 0 },
    settle: { duration_ms: 250 },
  },
  turns: [
    { turn_id: "0", duration_ms: 50000, model_wait_ms: 30000, model_calls: 2,
      tool_ms: 15000, tool_calls: 3 },
    { turn_id: "1", duration_ms: null, model_wait_ms: 2500.5, model_calls: 1,
      tool_ms: 750, tool_calls: 1 },
  ],
};
const snap = () => ({
  elapsed: progressEls["#rp-elapsed"].textContent,
  turn: progressEls["#rp-turn"].textContent,
  tokens: progressEls["#rp-tokens"].textContent,
  tooltime: progressEls["#rp-tooltime"].textContent,
  tooltimeHidden: progressEls["#rp-tooltime"].hidden,
  api: progressEls["#rp-api"].textContent,
  apiHidden: progressEls["#rp-api"].hidden,
  turntiming: progressEls["#rp-turntiming"].textContent,
  turntimingHidden: progressEls["#rp-turntiming"].hidden,
  phases: progressEls["#rp-phases"].textContent,
  phasesHidden: progressEls["#rp-phases"].hidden,
  timingHidden: progressEls["#rp-timing"].hidden,
  aria: progressEls["#run-progress"].attrs["aria-label"] || "",
  timers: Object.keys(__timers).length,
});
beginFollowRun({
  id: "run_t", agent: "ops", status: "running",
  started_at: "2026-01-01T00:00:00Z", timing: rawTiming,
});
const seeded = snap();
applyFollowTelemetry({
  run_id: "run_t", status: "running", turns: 2, turn_id: "1",
  usage: { running_total: 1000, last_call: 200, last_call_input: 150,
           last_call_output: 50, requests: 2 },
  timing: rawTiming,
});
const live = snap();
applyFollowTelemetry({
  run_id: "run_other", status: "running", turns: 9, turn_id: "8",
  timing: { enabled: true, model_wait_ms: 99999, tool_ms: 99999,
            phases: { settle: { duration_ms: 99999 } } },
});
const foreign = snap();
applyFollowTelemetry({ run_id: "run_t", status: "running", turns: 3 });
const noTimingFrame = snap();
applyFollowTelemetry({
  run_id: "run_t", status: "completed", turns: 3,
  timing: { enabled: false, duration_ms: 99999 },
});
const disabled = snap();
clearFollowActivity();
const cleared = snap();
console.log(JSON.stringify({
  seeded, live, foreign, noTimingFrame, disabled, cleared,
}));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        seeded = report["seeded"]
        self.assertEqual(seeded["elapsed"], "2m 03s")
        self.assertEqual(seeded["api"], "api wait 1m 01s")
        self.assertFalse(seeded["apiHidden"])
        self.assertEqual(seeded["tooltime"], "tool time 42s")
        self.assertFalse(seeded["tooltimeHidden"])
        self.assertEqual(
            seeded["phases"],
            "phases: prompt 1.2s · model 1m 01s · tools 42s · verify 3s · settle 250ms")
        self.assertFalse(seeded["phasesHidden"])
        self.assertFalse(seeded["timingHidden"])
        self.assertTrue(seeded["turntimingHidden"])
        live = report["live"]
        self.assertEqual(live["turn"], "turn 2")
        self.assertEqual(live["tokens"], "tokens 1000 total")
        self.assertEqual(live["turntiming"], "this turn: api wait 2.5s · tools 750ms")
        self.assertFalse(live["turntimingHidden"])
        for bit in ("2m 03s", "api wait 1m 01s", "tool time 42s",
                    "this turn: api wait 2.5s · tools 750ms",
                    "phases: prompt 1.2s"):
            self.assertIn(bit, live["aria"])
        # A usage frame for another run cannot overwrite timing either.
        self.assertEqual(report["foreign"], live)
        # A frame without timing leaves the previous timing visible.
        no_timing = report["noTimingFrame"]
        self.assertEqual(no_timing["api"], "api wait 1m 01s")
        self.assertEqual(no_timing["turn"], "turn 3")
        # AGENTS_RUN_TIMING=off returns timing.enabled false: fields no-op.
        disabled = report["disabled"]
        for key in ("api", "tooltime", "turntiming", "phases"):
            self.assertEqual(disabled[key], "")
        for key in ("apiHidden", "tooltimeHidden", "turntimingHidden",
                    "phasesHidden", "timingHidden"):
            self.assertTrue(disabled[key])
        self.assertEqual(disabled["turn"], "turn 3")
        self.assertEqual(disabled["tokens"], "tokens 1000 total")
        self.assertEqual(disabled["timers"], 0)
        cleared = report["cleared"]
        self.assertEqual(cleared["api"], "")
        self.assertTrue(cleared["timingHidden"])

    @unittest.skipUnless(NODE, "node is required to exercise tool row durations")
    def test_follow_tool_rows_render_server_duration_per_step(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_1" };
const $ = () => null;
'''
        body = r'''
const row = followToolStartNode({
  type: "tool.execution_start", seq: 1, ts: "2026-01-01T00:00:00Z",
  data: { toolCallId: "c1", toolName: "bash",
          arguments: { command: "pytest -q system/tests" } },
});
const head = row.children[0];
const durationEl = head.children[3];
const before = { hidden: durationEl.hidden, text: durationEl.textContent };
const completedReturn = followToolCompleteNode({
  type: "tool.execution_complete", seq: 2, duration_ms: 1234.5,
  data: { toolCallId: "c1", success: true, result: { content: "ok" } },
});
const after = {
  returned: completedReturn,
  hidden: durationEl.hidden,
  text: durationEl.textContent,
  aria: head.attrs["aria-label"] || "",
  tags: head.children.map((c) => c.tag),
};
const fresh = followToolCompleteNode({
  type: "tool.execution_complete", seq: 3, duration_ms: 450,
  data: { toolCallId: "c9", toolName: "view", success: true,
          result: { content: "ok" } },
});
const freshHead = fresh.children[0];
const freshDur = freshHead.children[3];
const plain = followToolCompleteNode({
  type: "tool.execution_complete", seq: 4,
  data: { toolCallId: "c10", toolName: "view", success: false,
          error: { message: "missing" } },
});
const plainHead = plain.children[0];
const plainDur = plainHead.children[3];
const negative = followToolCompleteNode({
  type: "tool.execution_complete", seq: 5, duration_ms: -5,
  data: { toolCallId: "c11", toolName: "view", success: true,
          result: { content: "ok" } },
});
const badHead = negative.children[0];
console.log(JSON.stringify({
  before, after,
  fresh: { hidden: freshDur.hidden, text: freshDur.textContent },
  plain: { hidden: plainDur.hidden, text: plainDur.textContent,
           aria: plainHead.attrs["aria-label"] || "" },
  negative: { hidden: badHead.children[3].hidden,
              text: badHead.children[3].textContent },
}));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        self.assertTrue(report["before"]["hidden"])
        self.assertEqual(report["before"]["text"], "")
        after = report["after"]
        self.assertIsNone(after["returned"])
        self.assertFalse(after["hidden"])
        self.assertEqual(after["text"], "1.2s")
        self.assertEqual(after["aria"], "Succeeded: Running tests: pytest -q system/tests in 1.2s")
        self.assertEqual(after["tags"], ["span", "span", "span", "span"])
        self.assertFalse(report["fresh"]["hidden"])
        self.assertEqual(report["fresh"]["text"], "450ms")
        # Missing or invalid server durations no-op: no invented step time.
        self.assertTrue(report["plain"]["hidden"])
        self.assertEqual(report["plain"]["text"], "")
        self.assertEqual(report["plain"]["aria"], "Failed: Reading file")
        self.assertTrue(report["negative"]["hidden"])
        self.assertEqual(report["negative"]["text"], "")

    @unittest.skipUnless(NODE, "node is required to exercise timing event rows")
    def test_follow_timing_event_rows_render_api_wait_and_turn_rollup(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_1" };
const $ = () => null;
'''
        body = r'''
followActivity.timing = followTimingSnapshot(followTimingInit(), {
  enabled: true,
  turns: [{ turn_id: "1", model_wait_ms: 2500, tool_ms: 750, tool_calls: 2 }],
});
const apiRow = followTimingEventNode({
  type: "model.call_finished", duration_ms: 4321.2, data: { turnId: "1" },
});
const apiFail = followTimingEventNode({
  type: "model.call_failure", duration_ms: 900, data: {},
});
const turnRow = followTimingEventNode({
  type: "assistant.turn_end", duration_ms: 60000, data: { turnId: "1" },
});
const turnNoRollup = followTimingEventNode({
  type: "assistant.turn_end", duration_ms: 2500, data: { turnId: "7" },
});
const noDuration = followTimingEventNode({
  type: "model.call_finished", data: { turnId: "1" },
});
const unknown = followTimingEventNode({
  type: "tool.execution_start", duration_ms: 10, data: {},
});
const shape = (node) => (node ? {
  cls: node.className,
  label: node.children[0].textContent,
  text: node.children[1].textContent,
} : null);
console.log(JSON.stringify({
  api: shape(apiRow), apiFail: shape(apiFail), turn: shape(turnRow),
  turnNoRollup: shape(turnNoRollup), noDuration, unknown,
}));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        self.assertEqual(report["api"], {
            "cls": "ev timing", "label": "api wait", "text": "4.3s"})
        self.assertEqual(report["apiFail"], {
            "cls": "ev timing", "label": "api wait", "text": "900ms"})
        self.assertEqual(report["turn"], {
            "cls": "ev timing", "label": "turn 2",
            "text": "1m 00s · api wait 2.5s · tools 750ms"})
        self.assertEqual(report["turnNoRollup"], {
            "cls": "ev timing", "label": "turn 8", "text": "2.5s"})
        self.assertIsNone(report["noDuration"])
        self.assertIsNone(report["unknown"])
        node = self._block("function eventNode", "function appendEvents")
        self.assertIn('return followTimingEventNode(ev);', node)

    @unittest.skipUnless(NODE, "node is required to exercise subagent turn telemetry")
    def test_follow_subagent_turns_and_terminal_notices_stay_labeled(self):
        body = r'''
const mainStart = followTelemetryEvent(followTelemetryInit(), {
  type: "assistant.turn_start", data: { turnId: "0" },
});
const started = followTelemetryEvent(mainStart, {
  type: "subagent.started", agentId: "w-a",
  data: { toolCallId: "call-a", agentDisplayName: "p3c-worker-a",
          agentDescription: "migrate" },
});
const subTurnOne = followTelemetryEvent(started, {
  type: "assistant.turn_start", agentId: "w-a",
  data: { turnId: "0", parentToolCallId: "call-a" },
});
const subTurnTwo = followTelemetryEvent(subTurnOne, {
  type: "assistant.turn_start", agentId: "w-a",
  data: { turnId: "1", parentToolCallId: "call-a" },
});
const server = followTelemetryRun(subTurnTwo, {
  turns: 60, subagent_turns: 59, turn_id: "59", usage: null,
});
const model = progressHeaderModel({
  agent: "frontend", status: "failed", startedMs: 0, nowMs: 0,
  turn: followTurnNumber(server), subagentTurns: server.subagentTurns,
});
const onlyMain = progressHeaderModel({
  agent: "frontend", status: "running", startedMs: 0, nowMs: 0,
  turn: 4, subagentTurns: 0,
});
const notice = (ev) => followTurnBudgetNotice(ev);
console.log(JSON.stringify({
  mainTurn: followTurnNumber(mainStart),
  subTurnOne: { turn: followTurnNumber(subTurnOne),
                subTurns: subTurnOne.subagentTurns },
  subTurnTwo: { turn: followTurnNumber(subTurnTwo),
                subTurns: subTurnTwo.subagentTurns },
  serverTurn: followTurnNumber(server),
  serverSubTurns: server.subagentTurns,
  model: { turn: model.turn, main: model.mainTurns, sub: model.subagentTurns,
           total: model.totalTurns },
  text: progressHeaderText(model),
  onlyMain: onlyMain.turn,
  notices: {
    warning: notice({ type: "session.warning",
      data: { turn_budget: { turns: 118, limit: 120 } } }),
    message: notice({ type: "session.warning",
      data: { message: "Turn budget: this run has used 119 of 120 model turns." } }),
    steer: notice({ type: "session.steer", data: { kind: "turn_budget" } }),
    other: notice({ type: "session.warning", data: { message: "Read cluster" } }),
    noticeEvent: notice({ type: "notice", data: { kind: "turn_budget" } }),
  },
  terminal: {
    failed: followTerminalStatus("failed"),
    completed: followTerminalStatus("completed"),
    cancelled: followTerminalStatus("cancelled"),
    running: followTerminalStatus("running"),
    queued: followTerminalStatus("queued"),
  },
}));
'''
        report = json.loads(self._dock_js(
            "// --8<-- follow-activity:pure",
            "// --8<-- end follow-activity:pure", "", body))
        self.assertEqual(report["mainTurn"], 1)
        # Subagent turns restart at 0 per worker and must not move the main
        # turn counter or its current turnId.
        self.assertEqual(report["subTurnOne"], {"turn": 1, "subTurns": 1})
        self.assertEqual(report["subTurnTwo"], {"turn": 1, "subTurns": 2})
        # Server telemetry is authoritative and labels main vs subagent vs total.
        self.assertEqual(report["serverTurn"], 60)
        self.assertEqual(report["serverSubTurns"], 59)
        self.assertEqual(report["model"], {
            "turn": "turn 60 main · 59 subagent turns · 119 total turns",
            "main": 60, "sub": 59, "total": 119,
        })
        self.assertIn("turn 60 main · 59 subagent turns · 119 total turns",
                      report["text"])
        self.assertEqual(report["onlyMain"], "turn 4")
        self.assertEqual(report["notices"], {
            "warning": True, "message": True, "steer": True,
            "other": False, "noticeEvent": True,
        })
        self.assertEqual(report["terminal"], {
            "failed": True, "completed": True, "cancelled": True,
            "running": False, "queued": False,
        })

    @unittest.skipUnless(NODE, "node is required to exercise stopped runs")
    def test_follow_stopped_run_closes_tools_and_labels_subagent_activity(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.type = "";
    this.title = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "run_stop", lastSeq: 0, follow: false };
const progressEls = {
  "#run-progress": new El("div"), "#rp-subject": new El("div"),
  "#rp-agent": new El("span"), "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"), "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"), "#rp-last": new El("span"),
  "#rp-tools": new El("span"), "#rp-timing": new El("div"),
  "#rp-api": new El("span"), "#rp-tooltime": new El("span"),
  "#rp-turntiming": new El("span"), "#rp-phases": new El("div"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-turn", "#rp-tokens", "#rp-last", "#rp-timing",
                   "#rp-api", "#rp-tooltime", "#rp-turntiming", "#rp-phases"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const transcriptEl = new El("div");
const $ = (sel) => (sel === "#transcript" ? transcriptEl : progressEls[sel] || null);
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
Date.now = () => Date.parse("2026-01-01T00:29:45Z");
''' + self._block("function eventNode", "// --8<-- log-follower:pure")
        body = r'''
function allText(el) {
  if (!el) return "";
  let out = el.textContent || "";
  (el.children || []).forEach((child) => { out += " " + allText(child); });
  return out.split(/\s+/).join(" ").trim();
}
function tags(el) {
  if (!el) return [];
  let out = [el.tagName || ""];
  (el.children || []).forEach((child) => { out = out.concat(tags(child)); });
  return out;
}
function snap() {
  return {
    status: progressEls["#rp-status"].textContent,
    tools: progressEls["#rp-tools"].textContent,
    turn: progressEls["#rp-turn"].textContent,
    action: progressEls["#rp-action"].textContent,
    aria: progressEls["#run-progress"].attrs["aria-label"] || "",
    timers: Object.keys(__timers).length,
    running: followActivity.running,
    terminal: followActivity.terminal,
    rows: transcriptEl.children.map((n) => ({ cls: n.className, text: allText(n) })),
    rowsText: transcriptEl.children.map(allText),
    tagNames: tags(transcriptEl),
  };
}
function rowWith(text) {
  return transcriptEl.children.map((n) => ({ cls: n.className, text: allText(n) }))
    .filter((row) => row.text.indexOf(text) >= 0);
}
beginFollowRun({
  id: "run_stop", agent: "frontend", status: "running",
  started_at: "2026-01-01T00:00:00Z",
});
const events = [
  { seq: 1, type: "assistant.turn_start", ts: "2026-01-01T00:29:00Z",
    data: { turnId: "50" } },
  { seq: 2, type: "tool.execution_start", ts: "2026-01-01T00:29:00Z",
    data: { toolCallId: "main-1", toolName: "bash",
            arguments: { command: "pytest -q" } } },
  { seq: 3, type: "tool.execution_start", ts: "2026-01-01T00:29:00Z",
    data: { toolCallId: "main-2", toolName: "view",
            arguments: { path: "src/app.py" } } },
  { seq: 4, type: "subagent.started", ts: "2026-01-01T00:29:01Z",
    agentId: "w-a",
    data: { toolCallId: "call-a", agentName: "general-purpose",
            agentDisplayName: "p3c-worker-a",
            agentDescription: "Migrate <b>config</b> roles" } },
  { seq: 5, type: "tool.execution_start", ts: "2026-01-01T00:29:02Z",
    agentId: "w-a",
    data: { toolCallId: "w-tool", toolName: "view",
            arguments: { path: "worker.py" }, parentToolCallId: "call-a" } },
  { seq: 6, type: "assistant.message", ts: "2026-01-01T00:29:03Z",
    agentId: "w-a",
    data: { content: "worker finished", turnId: "0",
            parentToolCallId: "call-a", outputTokens: 40 } },
  { seq: 7, type: "tool.execution_complete", ts: "2026-01-01T00:29:04Z",
    agentId: "w-a",
    data: { toolCallId: "w-tool", success: true, result: { content: "ok" },
            parentToolCallId: "call-a" } },
  { seq: 8, type: "tool.execution_complete", ts: "2026-01-01T00:29:05Z",
    data: { success: false, error: { message: "orphan failure" },
            result: { content: "" } } },
  { seq: 9, type: "subagent.completed", ts: "2026-01-01T00:29:06Z",
    agentId: "w-a",
    data: { toolCallId: "call-a", agentDisplayName: "p3c-worker-a" } },
];
appendEvents(events);
const beforeStop = snap();
appendEvents([
  { seq: 10, type: "session.warning", ts: "2026-01-01T00:29:51Z",
    data: { message: "Turn budget: this run has used 119 of 120 model turns.",
            turn_budget: { turns: 119, limit: 120 } } },
]);
const stopped = snap();
applyFollowTelemetry({
  run_id: "run_stop", status: "failed", turns: 60, subagent_turns: 59,
  turn_id: "59", ended_at: "2026-01-01T00:31:39Z",
});
const failed = snap();
appendEvents([
  { seq: 11, type: "tool.execution_complete", ts: "2026-01-01T00:31:39Z",
    data: { toolCallId: "main-1", success: true, result: { content: "late ok" } } },
]);
const late = snap();
appendEvents([
  { seq: 12, type: "subagent.started", ts: "2026-01-01T00:31:40Z",
    agentId: "w-b",
    data: { toolCallId: "call-b", agentName: "general-purpose",
            agentDisplayName: 'p3c-worker-<img src=x onerror="boom()">',
            agentDescription: "hostile name" } },
]);
const hostile = snap();
clearFollowActivity();
beginFollowRun({
  id: "run_result", agent: "frontend", status: "running",
  started_at: "2026-01-01T00:00:00Z",
});
appendEvents([
  { seq: 1, type: "tool.execution_start", ts: "2026-01-01T00:00:01Z",
    data: { toolCallId: "r-1", toolName: "bash",
            arguments: { command: "sleep 1" } } },
]);
const startedAgain = snap();
appendEvents([
  { seq: 2, type: "result", ts: "2026-01-01T00:00:05Z",
    data: { exitCode: 0 } },
]);
const resultDone = snap();
console.log(JSON.stringify({
  beforeStop, stopped, failed, late,
  hostileRows: hostile.rows.filter((row) =>
    row.text.indexOf("p3c-worker-<img") >= 0),
  hostileTags: hostile.tagNames,
  startedAgain, resultDone,
  stoppedRowsLate: late.rows.filter((row) => row.cls === "ev tool stopped"),
}));
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        before = report["beforeStop"]
        # Unmatched completions do not steal another open tool's running slot.
        self.assertEqual(before["running"], 2)
        self.assertEqual(before["tools"], "2 tool calls · 2 running · 1 failed")
        self.assertEqual(before["turn"], "turn 51")
        self.assertEqual(before["timers"], 1)
        stopped = report["stopped"]
        # A turn-budget notice is terminal: clock stops, running indicators
        # close, and both open rows become explicit stopped rows.
        self.assertTrue(stopped["terminal"])
        self.assertEqual(stopped["status"], "ended")
        self.assertEqual(stopped["running"], 0)
        self.assertEqual(stopped["timers"], 0)
        self.assertEqual(stopped["tools"], "2 tool calls · 1 failed")
        self.assertEqual(stopped["action"], "last: Stopped: turn budget reached")
        self.assertNotIn("running", stopped["tools"])
        stopped_rows = [r for r in stopped["rows"] if r["cls"] == "ev tool stopped"]
        self.assertEqual(len(stopped_rows), 2)
        for row in stopped_rows:
            self.assertIn("Stopped before tool finished", row["text"])
        started_rows = [r for r in stopped["rows"] if r["cls"] == "ev subagent started"]
        self.assertEqual(len(started_rows), 1)
        self.assertIn("subagent started", started_rows[0]["text"])
        self.assertIn("p3c-worker-a", started_rows[0]["text"])
        self.assertIn("Migrate <b>config</b> roles", started_rows[0]["text"])
        completed_rows = [r for r in stopped["rows"] if r["cls"] == "ev subagent completed"]
        self.assertEqual(len(completed_rows), 1)
        self.assertIn("subagent completed", completed_rows[0]["text"])
        # Worker tool and message rows are labeled by the started display name.
        worker_tool = [r for r in stopped["rows"]
                       if "Reading file worker.py" in r["text"]]
        self.assertEqual(len(worker_tool), 1)
        self.assertIn("subagent p3c-worker-a", worker_tool[0]["text"])
        worker_msg = [r for r in stopped["rows"]
                      if "worker finished" in r["text"]]
        self.assertEqual(len(worker_msg), 1)
        self.assertIn("subagent p3c-worker-a", worker_msg[0]["text"])
        orphan = [r for r in stopped["rows"]
                  if r["cls"] == "ev tool bad" and "orphan failure" in r["text"]]
        self.assertEqual(len(orphan), 1)
        self.assertIn("Tool call", orphan[0]["text"])
        failed = report["failed"]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["running"], 0)
        self.assertEqual(failed["timers"], 0)
        self.assertEqual(failed["turn"],
                         "turn 60 main · 59 subagent turns · 119 total turns")
        self.assertIn("turn 60 main · 59 subagent turns · 119 total turns",
                      failed["aria"])
        # A late completion after the stop updates its row without reopening
        # the running indicator; the other open tool stays stopped.
        late = report["late"]
        self.assertEqual(late["running"], 0)
        self.assertEqual(late["tools"], "3 tool calls · 1 failed")
        self.assertEqual(len(report["stoppedRowsLate"]), 1)
        main_one = [r for r in late["rows"]
                    if "Running tests: pytest -q" in r["text"]]
        self.assertEqual(len(main_one), 1)
        self.assertEqual(main_one[0]["cls"], "ev tool ok")
        self.assertIn("✓", main_one[0]["text"])
        # Hostile display names stay text (no injected image element).
        hostile_rows = report["hostileRows"]
        self.assertEqual(len(hostile_rows), 1)
        self.assertIn('p3c-worker-<img src=x onerror="boom()">', hostile_rows[0]["text"])
        self.assertNotIn("IMG", report["hostileTags"])
        # A result event also closes in-flight tools and stops the clock.
        self.assertEqual(report["startedAgain"]["timers"], 1)
        result_done = report["resultDone"]
        self.assertEqual(result_done["status"], "completed")
        self.assertEqual(result_done["running"], 0)
        self.assertEqual(result_done["timers"], 0)
        self.assertEqual(result_done["tools"], "0 tool calls")
        self.assertEqual(result_done["action"], "last: Run completed (exit 0)")

    @unittest.skipUnless(NODE, "node is required to exercise event paging")
    def test_follow_history_replays_past_the_1000_event_page_through_stop(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.type = "";
    this.title = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { items.forEach((item) => this.children.push(item)); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  get textContent() { return this._text || ""; }
  set textContent(value) { this._text = String(value == null ? "" : value); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "", lastSeq: 0, follow: false, overview: { active: [] } };
const progressEls = {
  "#run-progress": new El("div"), "#rp-subject": new El("div"),
  "#rp-agent": new El("span"), "#rp-status": new El("span"),
  "#rp-elapsed": new El("span"), "#rp-turn": new El("span"),
  "#rp-tokens": new El("span"), "#rp-last": new El("span"),
  "#rp-tools": new El("span"), "#rp-timing": new El("div"),
  "#rp-api": new El("span"), "#rp-tooltime": new El("span"),
  "#rp-turntiming": new El("span"), "#rp-phases": new El("div"),
  "#rp-action": new El("div"),
};
for (const sel of ["#rp-turn", "#rp-tokens", "#rp-last", "#rp-timing",
                   "#rp-api", "#rp-tooltime", "#rp-turntiming", "#rp-phases"]) {
  progressEls[sel].hidden = true;
}
progressEls["#run-progress"].hidden = true;
const transcriptEl = new El("div");
transcriptEl.classList = { removed: [], remove(c) { this.removed.push(c); } };
const $ = (sel) => (sel === "#transcript" ? transcriptEl : progressEls[sel] || null);
let __timerSeq = 0;
const __timers = {};
function setInterval(fn, ms) { __timers[++__timerSeq] = { fn, ms }; return __timerSeq; }
function clearInterval(id) { delete __timers[id]; }
const calls = [];
const run = {
  id: "run_long", status: "failed", turns: 60, subagent_turns: 59,
  turn_id: "59", started_at: "2026-01-01T00:00:00Z",
  ended_at: "2026-01-01T00:31:39Z",
  usage: { running_total: 1000, last_call: 10, requests: 2 },
};
function ev(seq, type, data) {
  return { seq, type, ts: "2026-01-01T00:20:00Z", data: data || {} };
}
const pageOne = [];
for (let i = 1; i <= 998; i++) pageOne.push(ev(i, "context.truncated", {}));
pageOne.push(ev(999, "tool.execution_start",
  { toolCallId: "tail-1", toolName: "bash", arguments: { command: "pytest" } }));
pageOne.push(ev(1000, "tool.execution_complete",
  { toolCallId: "tail-1", success: true, result: { content: "ok" } }));
const pageTwo = [ev(1001, "tool.execution_start",
  { toolCallId: "open-stop", toolName: "view", arguments: { path: "late.py" } })];
for (let i = 1002; i <= 1011; i++) pageTwo.push(ev(i, "context.truncated", {}));
pageTwo.push(ev(1012, "assistant.message",
  { content: "tail event 1012", turnId: "59" }));
async function api(path) {
  calls.push(path);
  const m = path.match(/^\/api\/runs\/run_long\/events\?after=(\d+)$/);
  if (!m) throw new Error("unexpected " + path);
  const after = Number(m[1]);
  if (after === 0) return { run: run, events: pageOne, timing: null };
  if (after === 1000) return { run: run, events: pageTwo, timing: null };
  return { run: run, events: [], timing: null };
}
''' + self._block("function eventNode", "// --8<-- log-follower:pure") + "\n" + \
            self._block("async function loadEvents", "function stopStream")
        body = r'''
function allText(el) {
  if (!el) return "";
  let out = el.textContent || "";
  (el.children || []).forEach((child) => { out += " " + allText(child); });
  return out.split(/\s+/).join(" ").trim();
}
(async () => {
  const data = await loadEvents("run_long");
  const rows = transcriptEl.children.map((n) => ({ cls: n.className, text: allText(n) }));
  console.log(JSON.stringify({
    calls,
    returned: data.events.length,
    lastSeq: data.events[data.events.length - 1].seq,
    stateLastSeq: state.lastSeq,
    status: progressEls["#rp-status"].textContent,
    turn: progressEls["#rp-turn"].textContent,
    tools: progressEls["#rp-tools"].textContent,
    action: progressEls["#rp-action"].textContent,
    aria: progressEls["#run-progress"].attrs["aria-label"] || "",
    timers: Object.keys(__timers).length,
    running: followActivity.running,
    terminal: followActivity.terminal,
    lastRowText: rows.length ? rows[rows.length - 1].text : "",
    rows,
  }));
})();
'''
        report = json.loads(self._follow_dom_js(prelude, body))
        self.assertEqual(report["calls"], [
            "/api/runs/run_long/events?after=0",
            "/api/runs/run_long/events?after=1000",
        ])
        self.assertEqual(report["returned"], 1012)
        self.assertEqual(report["lastSeq"], 1012)
        self.assertEqual(report["stateLastSeq"], 1012)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["turn"],
                         "turn 60 main · 59 subagent turns · 119 total turns")
        self.assertEqual(report["tools"], "1 tool call")
        self.assertNotIn("running", report["tools"])
        self.assertEqual(report["timers"], 0)
        self.assertEqual(report["running"], 0)
        self.assertTrue(report["terminal"])
        self.assertIn("tail event 1012", report["lastRowText"])
        stopped = [r for r in report["rows"] if r["cls"] == "ev tool stopped"]
        self.assertEqual(len(stopped), 1)
        self.assertIn("late.py", stopped[0]["text"])
        self.assertIn("Stopped before tool finished", stopped[0]["text"])
        ok_rows = [r for r in report["rows"] if r["cls"] == "ev tool ok"]
        self.assertEqual(len(ok_rows), 1)
        self.assertIn("Running tests: pytest", ok_rows[0]["text"])

    def test_follow_terminal_subagent_and_replay_wiring(self):
        core = self._block("// --8<-- follow-activity:pure",
                           "// --8<-- end follow-activity:pure")
        dom = self._block("// --8<-- follow-activity:dom",
                          "// --8<-- end follow-activity:dom")
        load = self._block("async function loadEvents", "function stopStream")
        run = self._block("async function openRun", '$("#send").addEventListener')
        node = self._block("function eventNode", "function appendEvents")
        for name in ("followTurnBudgetNotice", "followTerminalStatus",
                     "followEventIsSubagent", "subagentTurns"):
            self.assertIn(name, core)
        for name in ("finalizeFollowTerminal", "closeFollowRunningToolRows",
                     "followSubagentLifecycleNode", "followSubagentContext"):
            self.assertIn(name, dom)
        self.assertIn("followSubagentContext(ev)", node)
        self.assertIn("followSubagentLifecycleNode(ev, subagent)", node)
        self.assertIn('followElement("span", "ev-subagent"', dom)
        self.assertIn("page.events.length === 1000", load)
        self.assertIn('"/events?after=" +', load)
        self.assertIn("subagent_turns: data.run && data.run.subagent_turns", load)
        self.assertIn("status: data.run && data.run.status", load)
        self.assertLess(load.index("data.events = events;"),
                        load.index("beginFollowRun(runInfo);"))
        # A terminal run still streams so events written after the last page
        # are replayed through the stop instead of leaving a tail gap.
        self.assertIn("startStream(run.id);", run)
        self.assertIn("// Stream even for a terminal run", run)
        self.assertEqual(run.count("startStream(run.id);"), 1)
        activity_css = self._block("/* Following panel run progress:",
                                   "  .composer { display: flex;")
        for token in (".ev.tool.stopped", ".ev-subagent", ".ev.subagent",
                      ".ev-subagent-name", ".ev-tool-head .ev-subagent { order: 5; }"):
            self.assertIn(token, activity_css)
        self.assertIn("@media (max-width: 600px)", activity_css)
        self.assertNotRegex(activity_css, r"#[0-9a-fA-F]{3,6}")
    def test_follow_model_call_placeholder_wiring_and_styles(self):
        node = self._block("function eventNode", "function appendEvents")
        self.assertIn('if (t === "model.call_start") {', node)
        self.assertIn("return followModelCallStartNode(ev);", node)
        self.assertIn("followNoteModelCall(ev);", self.html)
        self.assertIn('row.setAttribute("role", "status")', self.html)
        self.assertIn('row.setAttribute("aria-live", "polite")', self.html)
        self.assertIn('row.setAttribute("aria-label", "Waiting for model response")', self.html)
        self.assertIn('"ev-model-spinner"', self.html)
        self.assertIn('"Waiting for model…"', self.html)
        self.assertIn("function followSyncModelCalls()", self.html)
        self.assertIn("followSyncModelCalls();", self._block("function paintRunProgress", "function setFollowSubject"))
        activity_css = self._block("/* Following panel run progress:",
                                   "  .composer { display: flex;")
        for token in (".ev.model-call {", ".ev-model-spinner {",
                      "@keyframes follow-model-spin",
                      "@media (prefers-reduced-motion: reduce)"):
            self.assertIn(token, activity_css)
        for theme in ("var(--fg)", "var(--dim)", "var(--accent)", "var(--line)"):
            self.assertIn(theme, activity_css)
        self.assertNotRegex(activity_css, r"#[0-9a-fA-F]{3,6}")
        self.assertIn(".ev.model-call { padding-left: 6px; }", activity_css)
        model_dom = self._block("// --8<-- follow-model-call:dom",
                                "// --8<-- end follow-model-call:dom")
        self.assertNotIn("innerHTML", model_dom)
        self.assertIn("function followNoteModelCall(ev)", model_dom)
        self.assertIn("function followModelCallStartNode(ev)", model_dom)

    @unittest.skipUnless(NODE, "node is required to exercise model-call placeholders")
    def test_follow_model_call_spinner_lifecycle_and_replay(self):
        prelude = r'''
class El {
  constructor(tag) {
    this.tag = tag; this.className = ""; this.textContent = ""; this.hidden = false;
    this.children = []; this.attrs = {}; this.listeners = {}; this.parentNode = null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) {
    if (child.parentNode && child.parentNode.removeChild) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const i = this.children.indexOf(child);
    if (i >= 0) this.children.splice(i, 1);
    child.parentNode = null;
    return child;
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  get textContent() { return this._text || ""; }
  set textContent(v) { this._text = String(v == null ? "" : v); }
}
const document = { createElement: (tag) => new El(tag) };
const state = { runId: "", overview: null, lastSeq: 0, follow: true };
const transcriptBox = new El("div");
const progressEls = { "#run-progress": new El("div") };
const $ = (sel) => sel === "#transcript" ? transcriptBox : (progressEls[sel] || null);
function setInterval() { return 1; }
function clearInterval() {}
'''
        body = r'''
const hostile = '<img src=x onerror="boom()"> & <script>alert(1)</script>';
const snap = () => transcriptBox.children.map((n) => ({
  cls: n.className,
  role: n.attrs.role || null,
  live: n.attrs["aria-live"] || null,
  ariaLabel: n.attrs["aria-label"] || null,
  childClasses: n.children.map((c) => c.className),
  childText: n.children.map((c) => c.textContent),
  childTags: n.children.map((c) => c.tag),
  hidden: n.children.map((c) => !!c.attrs["aria-hidden"]),
  text: n._text || "",
}));
const reset = (status) => {
  transcriptBox.children.slice().forEach((c) => transcriptBox.removeChild(c));
  followActivity.runId = "";
  followModelCalls.runId = "";
  followModelCalls.active = [];
  followModelCalls.pending = null;
  beginFollowRun({ id: "run_1", status: status || "running" });
};
const ev = (type, seq, data) => ({
  type, seq, ts: "2026-01-01T00:00:0" + seq + "Z", data: data || {},
});

reset("running");
appendEvents([ev("assistant.turn_start", 1, { turnId: "0" })]);
const beforeStart = snap().length;
appendEvents([ev("model.call_start", 2, { turnId: "0", model: "m" })]);
const onStart = snap();

appendEvents([ev("assistant.thought_delta", 3, { content: "first thought" })]);
const afterDelta = snap();
const thinkingNode = transcriptBox.children[0];
appendEvents([ev("assistant.thought_delta", 4, { content: " more" })]);
const deltaReuse = transcriptBox.children[0] === thinkingNode;
const deltaText = thinkingNode.children[1].textContent;

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
appendEvents([ev("assistant.reasoning", 3, { content: hostile })]);
const durableReplace = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
appendEvents([ev("model.call_finished", 3, { turnId: "0" })]);
const afterFinish = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
appendEvents([ev("model.call_failure", 3, {})]);
const afterFailure = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
appendEvents([ev("assistant.message_start", 3, {})]);
const afterNextAssistant = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
appendEvents([ev("tool.execution_start", 3, {
  toolCallId: "c1", toolName: "bash", arguments: { command: "pytest -q" },
})]);
const afterTool = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
appendEvents([ev("model.call_final_result", 3, {})]);
const afterFinal = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
const duplicateOld = transcriptBox.children[0];
appendEvents([ev("model.call_start", 3, { turnId: "0" })]);
const afterDup = { len: snap().length, detached: transcriptBox.children.indexOf(duplicateOld) < 0 };
appendEvents([ev("model.call_start", 4, { turnId: "1" })]);
const concurrent = snap().length;
appendEvents([ev("model.call_finished", 5, { turnId: "0" })]);
const afterOneFinish = snap().length;
appendEvents([ev("model.call_finished", 6, { turnId: "1" })]);
const afterBothFinish = snap().length;

reset("completed");
appendEvents([
  ev("assistant.turn_start", 1, { turnId: "0" }),
  ev("model.call_start", 2, { turnId: "0", model: "m" }),
  ev("model.call_finished", 3, { turnId: "0" }),
  ev("assistant.reasoning", 4, { content: "why", turnId: "0" }),
  ev("model.call_final_result", 5, {}),
  ev("result", 6, { exitCode: 0 }),
]);
const replay = snap();
reset("completed");
appendEvents([ev("model.call_start", 1, { turnId: "0" }), ev("result", 2, { exitCode: 0 })]);
const replayUnpaired = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
const liveBeforeTerminal = snap().length;
applyFollowTelemetry({ run_id: "run_1", status: "completed" });
const afterTerminal = snap();

reset("running");
appendEvents([ev("model.call_start", 2, { turnId: "0" })]);
finishFollowStream();
const afterStreamEnd = snap();

console.log(JSON.stringify({
  beforeStart, onStart, afterDelta, deltaReuse, deltaText, durableReplace,
  afterFinish, afterFailure, afterNextAssistant, afterTool, afterFinal,
  afterDup, concurrent, afterOneFinish, afterBothFinish,
  replay, replayUnpaired, liveBeforeTerminal, afterTerminal, afterStreamEnd,
}));
'''
        pure = self._block("// --8<-- follow-activity:pure",
                           "// --8<-- end follow-activity:pure")
        dom = self._block("// --8<-- follow-activity:dom",
                          "// --8<-- end follow-activity:dom")
        model_dom = self._block("// --8<-- follow-model-call:dom",
                                "// --8<-- end follow-model-call:dom")
        views = self._block("function eventNode", "// --8<-- log-follower:pure")
        js = (prelude + "\n" + pure + "\n" + dom + "\n" + model_dom + "\n"
              + views + "\n" + body)
        out = subprocess.run([NODE, "-"], input=js, capture_output=True,
                             text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)

        self.assertEqual(report["beforeStart"], 0)
        on_start = report["onStart"]
        self.assertEqual(len(on_start), 1)
        spinner = on_start[0]
        self.assertEqual(spinner["cls"], "ev model-call running")
        self.assertEqual(spinner["role"], "status")
        self.assertEqual(spinner["live"], "polite")
        self.assertEqual(spinner["ariaLabel"], "Waiting for model response")
        self.assertEqual(spinner["childClasses"], ["ev-model-spinner", "ev-model-label"])
        self.assertEqual(spinner["childTags"], ["span", "span"])
        self.assertEqual(spinner["hidden"], [True, False])
        self.assertEqual(spinner["childText"], ["", "Waiting for model…"])

        after_delta = report["afterDelta"]
        self.assertEqual(len(after_delta), 1)
        self.assertEqual(after_delta[0]["cls"], "ev thinking")
        self.assertEqual(after_delta[0]["childClasses"], ["ev-thinking-head", "ev-thinking-text"])
        self.assertNotIn("ev model-call running", [n["cls"] for n in after_delta])
        self.assertTrue(report["deltaReuse"])
        self.assertEqual(report["deltaText"], "first thoughtmore")

        durable = report["durableReplace"]
        self.assertEqual(len(durable), 1)
        self.assertEqual(durable[0]["cls"], "ev thinking")
        self.assertIn("<img src=x", durable[0]["childText"][1])
        self.assertIn("<script>", durable[0]["childText"][1])
        self.assertEqual(set(durable[0]["childTags"]), {"button", "div"})

        self.assertEqual(report["afterFinish"], [])
        self.assertEqual(report["afterFailure"], [])
        self.assertEqual(report["afterNextAssistant"], [])
        self.assertEqual(report["afterFinal"], [])
        after_tool = report["afterTool"]
        self.assertEqual(len(after_tool), 1)
        self.assertEqual(after_tool[0]["cls"], "ev tool running")
        self.assertEqual(report["afterDup"], {"len": 1, "detached": True})
        self.assertEqual(report["concurrent"], 2)
        self.assertEqual(report["afterOneFinish"], 1)
        self.assertEqual(report["afterBothFinish"], 0)

        replay = report["replay"]
        self.assertEqual([n["cls"] for n in replay], ["ev thinking", "ev result dim"])
        self.assertNotIn("ev model-call running", [n["cls"] for n in replay])
        replay_unpaired = report["replayUnpaired"]
        self.assertEqual([n["cls"] for n in replay_unpaired], ["ev result dim"])
        self.assertEqual(report["liveBeforeTerminal"], 1)
        self.assertEqual(report["afterTerminal"], [])
        self.assertEqual(report["afterStreamEnd"], [])


class TestLogFollowerPanel(unittest.TestCase):
    """The log-follower panel reuses the agent-follow viewport for a source.

    Structure and state transitions matter here, not pixels: the picker lists
    configured names with a real empty state, follow is paused by scrolling up
    instead of yanking the scroll position, a broken source paints its own
    error, gaps are explicit and the DOM line count is bounded.
    """

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX.read_text(encoding="utf-8")

    def _block(self, start, end):
        i = self.html.index(start)
        return self.html[i:self.html.index(end, i) + len(end)]

    @unittest.skipUnless(NODE, "node is required to exercise the log follower")
    def _run(self, body):
        script = self._block("// --8<-- log-follower:pure",
                             "// --8<-- end log-follower:pure") + "\n" + body
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return json.loads(proc.stdout)

    def test_panel_markup_reuses_the_follow_viewport(self):
        # The log follower is a dock section inside #left, not constant chrome.
        self.assertGreater(self.html.index('id="logs-panel"'),
                           self.html.index('<section id="left" class="mode-columns">'))
        self.assertLess(self.html.index('id="logs-panel"'), self.html.index("</main>"))
        panel = self.html[self.html.index('<div class="panel" id="logs-panel"'):
                          self.html.index("<!-- /log-follower -->")]
        self.assertIn('aria-label="Log follower"', panel)
        self.assertIn('id="logs-source"', panel)
        self.assertIn('aria-label="Log source"', panel)
        self.assertIn('id="logs-follow"', panel)
        self.assertIn('aria-pressed="true"', panel)
        self.assertIn('id="logs-bottom"', panel)
        self.assertIn('id="logs-resume"', panel)
        self.assertIn('id="logs-view" role="log"', panel)
        self.assertIn('id="logs-empty" class="empty" hidden', panel)
        self.assertIn('id="logs-error" class="dim" role="alert" hidden', panel)
        self.assertIn('id="logs-source-note" class="dim" role="status" hidden',
                      panel)
        self.assertIn("logSourceStatusLabel(source)", self.html)
        self.assertIn("logSourceNote(logState.sources)", self.html)
        self.assertIn('id="logs-status"', panel)
        # The live region is the viewport, not the whole panel.
        self.assertIn('max-height: 45dvh', self.html)
        self.assertIn('font-family: var(--mono)', self.html)
        # Paused-by-scroll affordance is wired and the DOM is trimmed by count.
        self.assertIn('"Resume follow · "', self.html)
        self.assertIn('while (view.children.length > follower.maxLines)', self.html)
        self.assertIn('node.textContent = text;', self.html)

    def test_failing_source_never_hides_the_others(self):
        # Per-source state rides in the picker: a down source is visible
        # without selecting it, and its error must not blank the panel.
        body = '''
console.log(JSON.stringify({
  failed: logSourceStatusLabel({ state: "error", error: "timeout" }),
  bare: logSourceStatusLabel({ state: "error" }),
  online: logSourceStatusLabel({ state: "ok" }),
  connecting: logSourceStatusLabel({ state: "connecting" }),
  paused: logSourceStatusLabel({ state: "paused" }),
  none: logSourceStatusLabel(null),
  note: logSourceNote([
    { id: "a", label: "Office prod", state: "error", error: "timeout" },
    { id: "b", label: "Home", state: "ok" },
    { id: "c", label: "Lab", state: "error" },
  ]),
  noteClean: logSourceNote([{ id: "b", label: "Home", state: "ok" }]),
  noteEmpty: logSourceNote([]),
  noteRedacted: logSourceNote([
    { id: "a", label: "Office prod", state: "error",
      error: "GET https://x/log?token=sekret failed" },
  ]),
  noteJunk: logSourceNote("nope"),
}));
'''
        report = self._run(body)
        self.assertEqual(report["failed"], " · timeout")
        self.assertEqual(report["bare"], " · error")
        self.assertEqual(report["online"], "")
        self.assertEqual(report["connecting"], " · connecting")
        self.assertEqual(report["paused"], " · paused")
        self.assertEqual(report["none"], "")
        self.assertEqual(report["note"],
                         "Unavailable sources: Office prod (timeout); Lab")
        self.assertEqual(report["noteClean"], "")
        self.assertEqual(report["noteEmpty"], "")
        self.assertIn("token=redacted", report["noteRedacted"])
        self.assertNotIn("sekret", report["noteRedacted"])
        self.assertEqual(report["noteJunk"], "")

    @unittest.skipUnless(NODE, "node is required to exercise the log follower")
    def test_sources_status_follow_and_gap(self):
        body = r'''
const sources = logSourceList([
  {id: "upstream-app-prod", label: "Office UpstreamApp prod", backlog_lines: 500,
   url: "https://example/?token=abc", auth: {token_env: "AGENTS_LOG_TOKEN"}},
  {id: "upstream-app-prod", label: "duplicate", backlog_lines: 50},
  {id: "   ", label: "blank"},
  null,
  {id: "home-supervisor", label: "", state: "error",
   error: "dial tcp: no route?token=sekret"},
  {id: "office-only", label: "Office only", state: "error",
   error: "only available at site office", available_at: "office", remote: true},
]);
const empty = logSourceList(undefined);
const f = createLogFollower(3);
const live = logStatusInfo("live", "ignored");
f.setStatus("live");
f.append(2);
const following = {follow: f.follow, pending: f.pending, label: f.resumeLabel()};
f.scroll(false);
f.append(3);
const suspended = {follow: f.follow, pending: f.pending, label: f.resumeLabel()};
f.resume();
const resumed = {follow: f.follow, pending: f.pending, label: f.resumeLabel()};
const toggledOff = f.toggle();
const toggledOn = f.toggle();
const err = logStatusInfo("error", "dial tcp: timeout?token=sekret");
const errNoReason = logStatusInfo("error");
const reconnect = logStatusInfo("reconnecting", "retry 2");
const first = logSourceList([{id: "a"}]);
const fallback = createLogFollower(2);
fallback.append(2);
const trimmed = fallback.append(4);
const batch = logBatch({lines: [{seq: 1, text: "a"}], cursor: 9, truncated: true});
console.log(JSON.stringify({
  sources, empty,
  remembered: rememberedLogSource(sources, "missing"),
  match: rememberedLogSource(sources, "home-supervisor"),
  emptyChoice: rememberedLogSource(empty, "x"),
  keys: Object.keys(sources[0] || {}),
  placeholderFields: { available_at: sources[2].available_at,
                       remote: sources[2].remote },
  placeholder: logSourcePlaceholder(sources[2]),
  notPlaceholder: logSourcePlaceholder(sources[0]),
  unavailable: logSourceUnavailable(sources[2]),
  unavailableBare: logSourceUnavailable({}),
  skipPlaceholder: rememberedLogSource(sources, "office-only"),
  onlyPlaceholder: rememberedLogSource([sources[2]], ""),
  rememberedPlaceholder: rememberedLogSource([sources[2]], "office-only"),
  label: sources[0].label,
  sourceError: sources[1].error,
  okLabel: logStatusInfo("ok").label,
  batch: {lines: batch.lines, cursor: batch.cursor, dropped: batch.dropped},
  live: live.label, following, suspended, resumed, toggledOff, toggledOn,
  err, errNoReason, reconnect,
  gap: createLogFollower(2).gapMarker(12),
  oneGap: createLogFollower(2).gapMarker(1),
  boolGap: createLogFollower(2).gapMarker(true),
  noGap: createLogFollower(2).gapMarker(0),
  trimmed, lineCount: fallback.lineCount,
  cap: logLineCap({scrollback_lines: 10}),
  defaultScrollback: logScrollback({}),
}));
'''
        report = self._run(body)
        names = [s["id"] for s in report["sources"]]
        self.assertEqual(names, ["upstream-app-prod", "home-supervisor",
                                 "office-only"])
        # The picker view never carries URLs or auth refs.
        self.assertEqual(report["keys"],
                         ["id", "label", "scrollback_lines", "state", "error",
                          "available_at", "remote"])
        # A foreign-site row is display-only: it names the owning site and the
        # reader must never be sent at its id.
        self.assertEqual(report["placeholderFields"],
                         {"available_at": "office", "remote": True})
        self.assertIs(report["placeholder"], True)
        self.assertFalse(report["notPlaceholder"])
        self.assertEqual(report["unavailable"],
                         "Log output is only available at site office.")
        self.assertEqual(report["unavailableBare"],
                         "Log output is only available at another site.")
        # A readable source wins even when the remembered one is a placeholder;
        # a placeholder list still selects its row so the panel can explain it.
        self.assertEqual(report["skipPlaceholder"], "upstream-app-prod")
        self.assertEqual(report["onlyPlaceholder"], "office-only")
        self.assertEqual(report["rememberedPlaceholder"], "office-only")
        self.assertEqual(report["label"], "Office UpstreamApp prod")
        self.assertEqual(report["sources"][0]["scrollback_lines"], 500)
        self.assertEqual(report["sources"][1]["scrollback_lines"], 200)
        self.assertIn("no route", report["sourceError"])
        self.assertNotIn("sekret", report["sourceError"])
        self.assertIn("token=redacted", report["sourceError"])
        self.assertEqual(report["okLabel"], "live")
        self.assertEqual(report["batch"]["lines"], ["a"])
        self.assertEqual(report["batch"]["cursor"], 9)
        self.assertIs(report["batch"]["dropped"], True)
        self.assertEqual(report["empty"], [])
        self.assertEqual(report["emptyChoice"], "")
        self.assertEqual(report["remembered"], "upstream-app-prod")
        self.assertEqual(report["match"], "home-supervisor")
        # Live append while following never counts as unread.
        self.assertEqual(report["following"]["pending"], 0)
        self.assertEqual(report["following"]["label"], "")
        # Scrolling up suspends follow and reports the backlog instead of
        # moving the scroll position.
        self.assertFalse(report["suspended"]["follow"])
        self.assertEqual(report["suspended"]["pending"], 3)
        self.assertEqual(report["suspended"]["label"],
                         "Resume follow · 3 new lines")
        # Resuming returns to the bottom and clears the unread count.
        self.assertTrue(report["resumed"]["follow"])
        self.assertEqual(report["resumed"]["pending"], 0)
        self.assertEqual(report["resumed"]["label"], "")
        self.assertFalse(report["toggledOff"])
        self.assertTrue(report["toggledOn"])
        self.assertEqual(report["err"]["label"], "error")
        self.assertEqual(report["err"]["cls"], "bad")
        self.assertIn("timeout", report["err"]["reason"])
        self.assertNotIn("sekret", report["err"]["reason"])
        self.assertIn("token=redacted", report["err"]["reason"])
        self.assertEqual(report["errNoReason"]["reason"], "source unreachable")
        self.assertEqual(report["reconnect"]["label"], "reconnecting")
        self.assertEqual(report["reconnect"]["reason"], "")
        self.assertEqual(report["gap"], "… 12 lines dropped …")
        self.assertEqual(report["oneGap"], "… 1 line dropped …")
        self.assertEqual(report["boolGap"], "… earlier lines dropped …")
        self.assertEqual(report["noGap"], "")
        # The line cap trims the oldest and reports how many it dropped.
        self.assertEqual(report["trimmed"]["dropped"], 4)
        self.assertEqual(report["lineCount"], 2)
        self.assertEqual(report["cap"], 500)
        self.assertEqual(report["defaultScrollback"], 200)

    @unittest.skipUnless(NODE, "node is required to exercise the renderer")
    def test_placeholder_row_keeps_the_panel_and_explains_itself(self):
        html = self.html
        start = html.index("function renderLogSources")
        block = html[start:html.index("function setLogStatus", start)]
        prelude = r"""
const toggles = [];
function makeEl(id) {
  const classes = new Set();
  const el = {
    id: id, hidden: false, disabled: false, value: "", textContent: "",
    innerHTML: "", children: [], classes: classes,
    classList: {
      add(c) { classes.add(c); toggles.push([id, "add", c]); },
      remove(c) { classes.delete(c); toggles.push([id, "remove", c]); },
      contains(c) { return classes.has(c); },
    },
    appendChild(child) { el.children.push(child); },
  };
  return el;
}
const elements = {};
["#logs-source", "#logs-empty", "#logs-view", "#logs-source-note",
 "#logs-panel"].forEach((sel) => { elements[sel] = makeEl(sel); });
const logState = { sources: [], current: "", loadError: "" };
const document = { createElement(tag) { return makeEl(tag); } };
function $(sel) { return elements[sel] || null; }
"""
        body = r"""
logState.sources = logSourceList([{
  id: "upstream-app-prod", label: "Office UpstreamApp prod", state: "error",
  error: "only available at site office", available_at: "office", remote: true,
}]);
logState.current = "upstream-app-prod";
renderLogSources();
const option = elements["#logs-source"].children[0];
console.log(JSON.stringify({
  emptyHidden: elements["#logs-empty"].hidden,
  pickerDisabled: elements["#logs-source"].disabled,
  optionText: option.textContent,
  optionValue: option.value,
  noteText: elements["#logs-source-note"].textContent,
  noteHidden: elements["#logs-source-note"].hidden,
  panelClasses: Array.from(elements["#logs-panel"].classes),
}));
"""
        script = (self._block("// --8<-- log-follower:pure",
                              "// --8<-- end log-follower:pure")
                  + "\n" + prelude + block + body)
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        report = json.loads(proc.stdout)
        # A non-empty placeholder list is a state of the panel, never a reason
        # to hide it: the explainer rides in the note and the option, so the
        # generic empty copy stays hidden while the panel keeps painting.
        self.assertTrue(report["emptyHidden"])
        self.assertFalse(report["pickerDisabled"])
        self.assertEqual(report["optionValue"], "upstream-app-prod")
        self.assertEqual(report["optionText"],
                         "Office UpstreamApp prod · only available at site office")
        self.assertFalse(report["noteHidden"])
        self.assertEqual(report["noteText"],
                         "Unavailable source: Office UpstreamApp prod "
                         "(only available at site office)")
        self.assertNotIn("no-source", report["panelClasses"])

    @unittest.skipUnless(NODE, "node is required to exercise the attach path")
    def test_placeholder_attaches_no_follower_and_fetches_nothing(self):
        start = self.html.index("function attachLogSource")
        block = self.html[start:self.html.index("function initLogFollower", start)]
        prelude = r"""
const calls = [];
const classes = new Set();
const view = {
  innerHTML: "", textContent: "",
  classList: {
    add(c) { classes.add(c); calls.push(["class-add", c]); },
    remove(c) { classes.delete(c); calls.push(["class-remove", c]); },
  },
};
const logState = {
  sources: [], current: "", follower: { follow: true, pending: 3, lineCount: 2 },
  cursor: 7, fails: 2, backoff: 100, serverPaused: true, remote: false,
  view: view,
};
function $(sel) { return sel === "#logs-view" ? view : null; }
function logSourcePlaceholder(source) {
  return !!(source && (source.remote === true || source.available_at));
}
function logSourceUnavailable(source) {
  return "only at " + (source.available_at || source.site);
}
function stopLogStream() { calls.push(["stop"]); }
function renderLogSources() { calls.push(["sources"]); }
function renderLogFollow() { calls.push(["follow"]); }
function setLogStatus(status, reason) { calls.push(["status", status, reason || ""]); }
function logStoreSource(id) { calls.push(["store", id]); }
function loadLogScrollback(source) { calls.push(["scrollback", source.id]); }
function renderLogMore() { calls.push(["more"]); }
"""
        body = r"""
logState.sources = [{
  id: "office-only", label: "Office", state: "error",
  error: "only available at site office", available_at: "office", remote: true,
}];
attachLogSource("office-only", true);
const placeholder = {
  current: logState.current, remote: logState.remote,
  viewText: view.textContent, viewEmpty: classes.has("empty"),
  follow: logState.follower.follow, pending: logState.follower.pending,
  calls: calls.slice(),
};
calls.length = 0;
logState.sources = [{ id: "home", label: "Home", state: "live" }];
attachLogSource("home", true);
const live = {
  current: logState.current, remote: logState.remote,
  follow: logState.follower.follow, calls: calls.slice(),
};
console.log(JSON.stringify({ placeholder: placeholder, live: live }));
"""
        script = prelude + block + body
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        report = json.loads(proc.stdout)
        remote = report["placeholder"]
        self.assertEqual(remote["current"], "office-only")
        self.assertIs(remote["remote"], True)
        self.assertEqual(remote["viewText"], "only at office")
        self.assertIs(remote["viewEmpty"], True)
        self.assertFalse(remote["follow"])
        self.assertEqual(remote["pending"], 0)
        self.assertIn(["status", "error", "only available at site office"],
                      remote["calls"])
        # No backend exists behind the placeholder id (a fetch is a 404), so
        # attaching must neither poll it nor remember it as the reader's source.
        self.assertEqual(
            [c for c in remote["calls"] if c[0] == "scrollback"], [])
        self.assertEqual([c for c in remote["calls"] if c[0] == "store"], [])
        live = report["live"]
        self.assertEqual(live["current"], "home")
        self.assertIs(live["remote"], False)
        self.assertTrue(live["follow"])
        self.assertIn(["scrollback", "home"], live["calls"])
        self.assertIn(["store", "home"], live["calls"])

    @unittest.skipUnless(NODE, "node is required to exercise the SSE reader")
    def test_stream_frames_resume_without_duplicates(self):
        body = r"""
const one = logSseParse(': ping\n\nretry: 1000\n\nevent: line\ndata: {"seq": 7, "text": "seven"}\n\nid: 8\nevent: line\ndata: {"seq": 8, "text": "eig');
const two = logSseParse(one.rest + 'ht"}\n\nevent: state\ndata: paused\n\nevent: error\ndata: {"error": "boom?token=sekret"}\n\nevent: line\ndata: {"seq": 8, "text": "dup"}\n\nevent: line\ndata: {"seq": 9, "text": "nine"}\n\n');
const frames = one.frames.concat(two.frames);
const actions = frames.map(logStreamAction);
let cursor = 7;
const fresh = actions.filter((a) => a.kind === "line").map((a) => {
  const ok = logStreamFresh(a.seq, cursor);
  if (ok && a.seq != null) cursor = a.seq;
  return [a.seq, ok];
});
console.log(JSON.stringify({
  frameCount: frames.length,
  restAfterFirst: one.rest.length,
  restAfterSecond: two.rest,
  events: frames.map((f) => f.event),
  ids: frames.map((f) => f.id),
  actions,
  fresh, finalCursor: cursor,
  backoff: [logBackoff(0, [100, 200]), logBackoff(1, [100, 200]),
            logBackoff(9, [100, 200]), logBackoff(0, null)],
}));
"""
        report = self._run(body)
        # Comment and retry preamble frames are skipped, never rendered.
        self.assertEqual(report["events"], ["line", "line", "state", "error", "line", "line"])
        self.assertEqual(report["restAfterFirst"], len('id: 8\nevent: line\ndata: {"seq": 8, "text": "eig'))
        self.assertEqual(report["restAfterSecond"], "")
        self.assertEqual(report["ids"], ["", "8", "", "", "", ""])
        self.assertEqual(report["actions"][0]["text"], "seven")
        self.assertEqual(report["actions"][1]["text"], "eight")
        self.assertEqual(report["actions"][2], {"kind": "state", "state": "paused"})
        # Stream errors are redacted before they reach the panel.
        self.assertEqual(report["actions"][3]["kind"], "error")
        self.assertIn("boom", report["actions"][3]["message"])
        self.assertNotIn("sekret", report["actions"][3]["message"])
        self.assertIn("token=redacted", report["actions"][3]["message"])
        self.assertEqual(report["actions"][4], {"kind": "line", "text": "dup", "seq": 8})
        # Last-Event-ID replay: the resent cursor line is dropped, later lines kept.
        self.assertEqual(report["fresh"],
                         [[7, False], [8, True], [8, False], [9, True]])
        self.assertEqual(report["finalCursor"], 9)
        self.assertEqual(report["backoff"], [100, 200, 200, 500])

    @unittest.skipUnless(NODE, "node is required to exercise the log follower")
    def test_first_paint_caps_at_500_and_load_more_pages_back(self):
        # A 20MB source opens with its last 500 lines, never the whole
        # scrollback; load more prepends the previous 500 and a short source
        # has no control at all.
        body = r"""
const el = (tag) => ({
  tag: tag, children: [], dataset: {}, className: "", textContent: "",
  style: {}, scrollTop: 0, scrollHeight: 0,
  classList: { add() {}, remove() {} },
  appendChild(node) {
    const add = node && node.isFragment ? node.children : [node];
    for (const child of add) this.children.push(child);
    if (node && node.isFragment) node.children = [];
    this.scrollHeight += add.length;
    return node;
  },
  insertBefore(node, ref) {
    let at = ref ? this.children.indexOf(ref) : this.children.length;
    if (at < 0) at = 0;
    const add = node && node.isFragment ? node.children : [node];
    for (const child of add) { this.children.splice(at++, 0, child); }
    if (node && node.isFragment) node.children = [];
    this.scrollHeight += add.length;
    return node;
  },
  removeChild(node) {
    const at = this.children.indexOf(node);
    if (at >= 0) this.children.splice(at, 1);
    this.scrollHeight = Math.max(0, this.scrollHeight - 1);
    return node;
  },
  get firstChild() { return this.children[0] || null; },
});
const view = el("view");
const more = el("more");
const elements = { "#logs-view": view, "#logs-more": more };
function $(sel) { return elements[sel] || null; }
const document = {
  createElement: (tag) => el(tag),
  createDocumentFragment: () => {
    const frag = el("fragment"); frag.isFragment = true; return frag;
  },
};
const logState = {
  sources: [], current: "", follower: createLogFollower(800), view: view,
  timer: null, stream: null, cursor: null, fails: 0, backoff: null,
  serverPaused: false, loadError: "", remote: false, oldest: null, drops: 0,
  more: false, loadingMore: false, moreError: "",
};
function renderLogFollow() {}
function setLogStatus(status) { logState.follower.setStatus(status); }
function startLogStream() {}
function retryLogStream() {}
function stopLogStream() {}
// A 20MB fixture: 5000 lines of ~4KB. The server pages it in slices.
const big = [];
const pad = "x".repeat(4000);
for (let i = 1; i <= 5000; i += 1) {
  big.push({ seq: i, text: "line " + i + " " + pad });
}
const short = Array.from({ length: 50 }, (_, i) => ({
  seq: i + 1, text: "short " + (i + 1),
}));
const requests = [];
function page(name, query) {
  const rows = name === "short" ? short : big;
  const limit = Number(query.get("limit") || "200");
  if (!query.has("cursor")) {
    return { lines: rows.slice(-limit), cursor: rows[rows.length - 1].seq,
             truncated: false, drops: 0, state: "live" };
  }
  const cursor = Number(query.get("cursor"));
  const after = rows.filter((row) => row.seq > cursor);
  const chunk = after.slice(0, limit);
  return { lines: chunk, cursor: rows[rows.length - 1].seq,
           truncated: cursor + 1 < rows[0].seq, drops: 0, state: "live" };
}
function api(path) {
  requests.push(path);
  const [base, search] = String(path).split("?");
  const name = base.slice("/api/logs/".length);
  return Promise.resolve(page(name, new URLSearchParams(search || "")));
}
const out = {};
(async () => {
  logState.sources = [{ id: "big", label: "Big", state: "live" }];
  logState.current = "big";
  const started = Date.now();
  await loadLogScrollback(logState.sources[0]);
  out.paintMs = Date.now() - started;
  out.first = {
    lines: view.children.length,
    firstText: view.children[0].textContent.slice(0, 12),
    firstSeq: view.children[0].dataset.seq,
    lastSeq: view.children[view.children.length - 1].dataset.seq,
    moreHidden: more.hidden, moreText: more.textContent,
    request: requests[0],
  };
  await loadMoreLogLines();
  out.more = {
    lines: view.children.length,
    firstSeq: view.children[0].dataset.seq,
    lastSeq: view.children[view.children.length - 1].dataset.seq,
    moreHidden: more.hidden,
    request: requests[1],
  };
  view.children.length = 0;
  logState.oldest = null; logState.drops = 0; logState.more = false;
  logState.follower = createLogFollower(800);
  logState.sources = [{ id: "short", label: "Short", state: "live" }];
  logState.current = "short";
  logState.view = view;
  await loadLogScrollback(logState.sources[0]);
  out.short = {
    lines: view.children.length,
    moreHidden: more.hidden,
    firstSeq: view.children[0].dataset.seq,
    lastSeq: view.children[view.children.length - 1].dataset.seq,
  };
  out.pure = {
    cap: logFirstPaint({}),
    last500: logFirstPaintItems(big).length,
    lastFirstSeq: logFirstPaintItems(big)[0].seq,
    olderCursor: logOlderCursor(4501, 0, 500),
    shortCursor: logOlderCursor(1, 0, 500),
    dropsCursor: logOlderCursor(195501, 195000, 500),
    olderItems: logOlderItems(
      [{ seq: 4500, text: "b" }, { seq: 4501, text: "c" },
       { seq: 4499, text: "a" }], 4501, 500).map((i) => i.seq),
    badItems: logOlderItems([{ seq: 4501, text: "dup" }], 4501, 500),
  };
  console.log(JSON.stringify(out));
})();
"""
        def slice_between(start, end):
            at = self.html.index(start)
            return self.html[at:self.html.index(end, at)]

        script = (
            self._block("// --8<-- log-follower:pure",
                        "// --8<-- end log-follower:pure")
            + "\n"
            + slice_between("function appendLogLines",
                            "function resumeLogFollow")
            + "\n"
            + slice_between("function renderLogMore",
                            "function renderLogSources")
            + "\n"
            + slice_between("async function loadLogScrollback",
                            "// SSE is the live path")
            + "\n"
            + body
        )
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["pure"]["cap"], 500)
        self.assertEqual(report["pure"]["last500"], 500)
        self.assertEqual(report["pure"]["lastFirstSeq"], 4501)
        self.assertEqual(report["pure"]["olderCursor"], 4000)
        self.assertIsNone(report["pure"]["shortCursor"])
        self.assertEqual(report["pure"]["dropsCursor"], 195000)
        self.assertEqual(report["pure"]["olderItems"], [4499, 4500])
        self.assertEqual(report["pure"]["badItems"], [])
        self.assertLess(report["paintMs"], 1000)
        self.assertEqual(report["first"]["lines"], 500)
        self.assertEqual(report["first"]["firstSeq"], "4501")
        self.assertEqual(report["first"]["lastSeq"], "5000")
        self.assertFalse(report["first"]["moreHidden"])
        self.assertEqual(report["first"]["moreText"], "Load more")
        self.assertIn("limit=500", report["first"]["request"])
        self.assertNotIn("cursor=", report["first"]["request"])
        # load more appends the previous 500 above the first paint.
        self.assertEqual(report["more"]["lines"], 1000)
        self.assertEqual(report["more"]["firstSeq"], "4001")
        self.assertEqual(report["more"]["lastSeq"], "5000")
        self.assertEqual(
            report["more"]["request"], "/api/logs/big?cursor=4000&limit=500")
        self.assertFalse(report["more"]["moreHidden"])
        # A short log paints whole and has no control.
        self.assertEqual(report["short"]["lines"], 50)
        self.assertTrue(report["short"]["moreHidden"])
        self.assertEqual(report["short"]["firstSeq"], "1")
        self.assertEqual(report["short"]["lastSeq"], "50")

    def test_stream_and_pause_are_wired_to_the_contract(self):
        self.assertIn('"/stream"', self.html)
        self.assertIn('request["Last-Event-ID"] = String(logState.cursor)', self.html)
        self.assertIn('Accept: "text/event-stream"', self.html)
        self.assertIn('"/pause"', self.html)
        self.assertIn('{ paused: paused }', self.html)
        self.assertIn('logState.cursor = null;', self.html)


class SendWorkRateBadgeRemovedTests(unittest.TestCase):
    """The send-work rate-window badge is gone: no peak/off-peak text or CSS."""

    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")

    def test_send_work_has_no_rate_window_badge(self):
        panel = self.html[self.html.index('id="compose-panel"'):]
        panel = panel[:panel.index("</section>")]
        self.assertNotIn('id="peak-badge"', panel)
        self.assertNotIn('id="peak-note"', panel)
        self.assertNotIn("Rate window", panel)
        self.assertNotIn("Peak rates", panel)
        self.assertNotIn("Off-peak rates", panel)
        self.assertNotIn("peakRateModel", self.html)
        self.assertNotIn("renderPeakRate", self.html)
        self.assertNotIn("loadPeakRate", self.html)
        self.assertNotIn(".badge.rate.", self.html)
        self.assertNotIn("#peak-note", self.html)


class LowPowerAndQueueDeferTests(unittest.TestCase):
    """Send-work Low Power control and per-task deferral, both feature-gated."""

    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")

    def _block(self, start: str, end: str) -> str:
        index = self.html.index(start)
        return self.html[index:self.html.index(end, index)]

    def _node(self, js: str) -> str:
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_low_power_control_is_agents_slider_hidden_by_default(self):
        """An older server paints no control: the group starts [hidden]."""
        panel = self.html[self.html.index('id="compose-panel"'):]
        panel = panel[:panel.index("</section>")]
        self.assertIn('id="low-power"', panel)
        self.assertIn('class="low-power" id="low-power" role="group"', panel)
        self.assertIn('aria-label="Active Agents" hidden', panel)
        self.assertIn('for="low-power-slider">Active Agents</label>', panel)
        self.assertIn('id="low-power-slider"', panel)
        self.assertIn('type="range"', panel)
        self.assertIn('min="0"', panel)
        self.assertIn('step="1"', panel)
        self.assertIn('id="low-power-note"', panel)
        # No percentage controls or text remain in the control.
        low = panel[panel.index('id="low-power"'):panel.index('<form id="send">')]
        self.assertNotIn("%", low)
        self.assertNotIn("data-lp-percentage", panel)
        self.assertNotIn(">Limit</span>", panel)
        # The leftover Panel width row is gone from Send work.
        self.assertNotIn("Panel width", panel)
        self.assertNotIn("compose-size", panel)
        self.assertNotIn("compose-width", panel)
        self.assertIn(".low-power[hidden] { display: none; }", self.html)
        self.assertLess(panel.index('id="low-power"'), panel.index('<form id="send">'))

    def test_defer_control_is_css_and_queue_wired(self):
        self.assertIn(".q-defer { flex: none; font-size: 11px;", self.html)
        self.assertIn(".badge.deferred { color: var(--warn);", self.html)
        self.assertIn(".q-defer-wrap { display: inline-flex;", self.html)
        renderer = self._block("function renderQueue(raw)", "async function loadQueue")
        self.assertIn("? queueDeferSupported(data) : false;", renderer)
        self.assertIn("if (state.queueDefer) {", renderer)
        self.assertIn("queueDeferControl(m)", renderer)
        # Defer writes are isolated behind one endpoint helper.
        self.assertIn('const queueDeferEndpoint = (id) =>', self.html)
        self.assertIn("setQueueDefer(m.id, true, btn)", self.html)
        self.assertIn("setQueueDefer(m.id, false, clear)", self.html)
        # Server-supplied hold flag and reason are read, never re-derived.
        self.assertIn("m.defer_reason", self.html)

    def test_payload_fields_reuse_existing_cost_names(self):
        """The control reads low_power from the same metrics/overview payload."""
        loader = self._block("async function loadLowPower", "function metricsViewModel")
        self.assertIn('api("/api/metrics?days=1")', loader)
        self.assertIn("renderLowPower(lowPowerModel(raw));", loader)
        self.assertIn("cost.low_power", self.html)
        self.assertNotIn("low_power_est_usd", self.html)
        # Existing rate fields keep their names; no parallel cost aliases.
        for name in ("est_usd_peak", "est_usd_off_peak", "peak_runs", "off_peak_runs"):
            self.assertIn(name, self.html)

    def test_low_power_posts_agents_and_wires_slider(self):
        """Writes carry {"agents": n}; the slider follows the server state."""
        self.assertIn("async function setLowPowerAgents(agents)", self.html)
        self.assertIn("await post(model.endpoint, { agents: clamped });", self.html)
        self.assertNotIn("{ percentage:", self.html)
        wire = self._block("function wireLowPower", "async function loadLowPower")
        self.assertIn('addEventListener("input"', wire)
        self.assertIn('addEventListener("change"', wire)
        self.assertIn("setLowPowerAgents(slider.value);", wire)
        render = self._block("function renderLowPower", "async function setLowPowerAgents")
        self.assertIn('slider.min = "0";', render)
        self.assertIn("slider.max = String(model.maxAgents);", render)
        self.assertIn('slider.step = "1";', render)
        self.assertIn("slider.value = String(model.agents);", render)

    @unittest.skipUnless(NODE, "node is required to exercise the feature gates")
    def test_low_power_model_present_and_absent(self):
        body = (
            'const absent = lowPowerModel({});\n'
            'const absentCost = lowPowerModel({ cost: {} }, null);\n'
            'const enabledAbsent = lowPowerModel({ low_power: { agents: 2, max_agents: 4 } });\n'
            'const disabled = lowPowerModel({ low_power: { enabled: false, agents: 2,\n'
            '  max_agents: 4, normal_cap: 4, cap: 2 } });\n'
            'const engaged = lowPowerModel({ cost: { low_power: {\n'
            '  enabled: true, mode: "manual", agents: 2, max_agents: 4,\n'
            '  cap: 2, engaged: true, next_arm_utc: null, endpoint: "/api/low-power" } } });\n'
            'const full = lowPowerModel({ low_power: { enabled: true, agents: 4,\n'
            '  max_agents: 4, cap: 4, engaged: false } });\n'
            'const off = lowPowerModel({ low_power: { enabled: true, agents: 0,\n'
            '  max_agents: 4, cap: 0, engaged: true } });\n'
            'const legacy = lowPowerModel({ low_power: { enabled: true, percentage: 50,\n'
            '  cap: 2, normal_cap: 4 } });\n'
            'console.log(JSON.stringify({\n'
            '  absent, absentCost, enabledAbsent, disabled, engaged, full, off, legacy,\n'
            '  engagedNote: lowPowerNote(engaged), fullNote: lowPowerNote(full),\n'
            '  offNote: lowPowerNote(off), legacyNote: lowPowerNote(legacy) }));\n'
        )
        report = json.loads(self._node(self._block(
            "const LOW_POWER_ENDPOINT", "async function setLowPowerAgents") + "\n" + body))
        self.assertFalse(report["absent"]["supported"])
        self.assertFalse(report["absentCost"]["supported"])
        # enabled false or absent hides the group.
        self.assertFalse(report["enabledAbsent"]["supported"])
        self.assertFalse(report["disabled"]["supported"])
        self.assertTrue(report["engaged"]["supported"])
        self.assertEqual(report["engaged"]["agents"], 2)
        self.assertEqual(report["engaged"]["maxAgents"], 4)
        self.assertEqual(report["engaged"]["endpoint"], "/api/low-power")
        self.assertTrue(report["engaged"]["engaged"])
        self.assertEqual(report["engagedNote"], "2 of 4 agents active")
        self.assertFalse(report["full"]["engaged"])
        self.assertEqual(report["fullNote"], "4 of 4 agents active")
        self.assertEqual(report["off"]["agents"], 0)
        self.assertEqual(report["offNote"], "0 of 4 agents active · off")
        # Older servers: agents falls back to cap, max_agents to normal_cap.
        self.assertEqual(report["legacy"]["agents"], 2)
        self.assertEqual(report["legacy"]["maxAgents"], 4)
        self.assertEqual(report["legacyNote"], "2 of 4 agents active")

    @unittest.skipUnless(NODE, "node is required to exercise the feature gates")
    def test_queue_defer_model_present_and_absent(self):
        body = (
            'const absent = queueDeferSupported({});\n'
            'const flag = queueDeferSupported({ defer: true });\n'
            'const caps = queueDeferSupported({ capabilities: { defer: true } });\n'
            'const rowFlag = queueDeferSupported({ agents: [{ items: [\n'
            '  { id: "m1", deferrable: true }] }] });\n'
            'const deferredRow = queueDeferSupported({ agents: [{ items: [\n'
            '  { id: "m1", deferred: true, deferred_until: null }] }] });\n'
            'const held = queueDeferModel({ id: "m1", state: "queued",\n'
            '  deferred_until: "2026-11-26T09:00:00Z" });\n'
            'const heldNoWake = queueDeferModel({ id: "m4", state: "queued",\n'
            '  deferred: true, deferred_until: null, defer_reason: "peak window" });\n'
            'const plain = queueDeferModel({ id: "m2", state: "queued" });\n'
            'const refused = queueDeferModel({ id: "m3", state: "queued", deferrable: false });\n'
            'console.log(JSON.stringify({ absent, flag, caps, rowFlag, deferredRow,\n'
            '  held, heldNoWake, plain, refused }));\n'
        )
        report = json.loads(self._node(self._block(
            "// --8<-- mbt:pure", "// --8<-- end mbt:pure") + "\n" + self._block(
            "function queueDeferSupported", "// --8<-- end queue-defer:pure") + "\n" + body))
        self.assertFalse(report["absent"])
        self.assertTrue(report["flag"])
        self.assertTrue(report["caps"])
        self.assertTrue(report["rowFlag"])
        self.assertTrue(report["deferredRow"])
        self.assertTrue(report["held"]["deferred"])
        self.assertEqual(report["held"]["wake"], "11-26 04:00 MBT")
        # `deferred` alone holds the row even when no wake time is sent.
        self.assertTrue(report["heldNoWake"]["deferred"])
        self.assertEqual(report["heldNoWake"]["wake"], "")
        self.assertEqual(report["heldNoWake"]["reason"], "peak window")
        self.assertTrue(report["plain"]["actionable"])
        self.assertFalse(report["plain"]["deferred"])
        self.assertFalse(report["refused"]["actionable"])

    def test_queue_age_and_countdown_are_wired(self):
        # Header reads the metrics gauge `oldest_queued_seconds` and falls back
        # to the oldest queued row; a held row pins its `not_before` countdown.
        self.assertIn("oldestQueuedSeconds(data, state.metrics && state.metrics.raw)", self.html)
        self.assertIn('"oldest " + queueAgeLabel(oldestQueued)', self.html)
        self.assertIn('chip.dataset.countdown = model.notBefore;', self.html)
        self.assertIn('document.querySelectorAll("[data-countdown]")', self.html)
        self.assertIn('chip.textContent = queueHoldLabel(model.notBefore, model.wake);', self.html)

    @unittest.skipUnless(NODE, "node is required to exercise the queue age helpers")
    def test_queue_age_and_countdown_render_deferred_queues(self):
        body = (
            'const now = Date.parse("2026-11-26T06:00:00Z");\n'
            'const held = { id: "m1", state: "queued", deferred: true,\n'
            '  deferred_until: "2026-11-26T09:00:00Z", defer_reason: "peak window" };\n'
            'const review = { id: "m2", state: "user_review", created_at: "2026-11-20T00:00:00Z" };\n'
            'const queue = { agents: [{ name: "a", items: [review, held] }] };\n'
            'console.log(JSON.stringify({\n'
            '  soon: queueCountdown("2026-11-26T06:00:45Z", now),\n'
            '  minutes: queueCountdown("2026-11-26T06:03:20Z", now),\n'
            '  hours: queueCountdown("2026-11-26T08:05:00Z", now),\n'
            '  past: queueCountdown("2026-11-26T05:00:00Z", now),\n'
            '  bad: queueCountdown("", now),\n'
            '  label: queueHoldLabel("2026-11-26T08:05:00Z", "11-26 03:05 MBT", now),\n'
            '  labelPast: queueHoldLabel("2026-11-26T05:00:00Z", "11-26 00:00 MBT", now),\n'
            '  labelPlain: queueHoldLabel("", "", now),\n'
            '  age: queueAgeLabel(4972),\n'
            '  sent: oldestQueuedSeconds(queue, { oldest_queued_seconds: 4972 }),\n'
            '  none: oldestQueuedSeconds({ agents: [{ name: "a", items: [review] }] }, null)\n'
            '}));\n'
        )
        report = json.loads(self._node(self._block(
            "// --8<-- queue-age:pure", "// --8<-- end queue-age:pure") + "\n" + body))
        self.assertEqual(report["soon"], "in 45s")
        self.assertEqual(report["minutes"], "in 4m")
        self.assertEqual(report["hours"], "in 2h 05m")
        self.assertEqual(report["past"], "")
        self.assertEqual(report["bad"], "")
        self.assertEqual(report["label"], "deferred · in 2h 05m")
        self.assertEqual(report["labelPast"], "deferred · 11-26 00:00 MBT")
        self.assertEqual(report["labelPlain"], "deferred")
        self.assertEqual(report["age"], "1h")
        self.assertEqual(report["sent"], 4972)
        # Only rows in state `queued` carry the age: a review row does not.
        self.assertIsNone(report["none"])


class MobileShellTests(unittest.TestCase):
    """Mobile/tablet shell: gated swipe pages, tab strip, pinned Send bar."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX.read_text(encoding="utf-8")
        start = cls.html.index("/* ---- Mobile / tablet shell")
        cls.css = cls.html[start:cls.html.index("</style>", start)]
        cls.js = cls.html[cls.html.index("// --8<-- mobile-shell:pure"):
                          cls.html.index("// --8<-- end mobile-shell:pure")]

    def test_mobile_block_is_gated_not_unconditional(self):
        gate = "@media (max-width: 900px), (pointer: coarse) and (max-width: 1024px)"
        self.assertIn(gate, self.css)
        # Layout primitives exist only inside the gate.
        for token in ("scroll-snap-type: x mandatory", "overscroll-behavior-x",
                      "env(safe-area-inset-bottom", "min-height: 44px",
                      "font-size: 16px"):
            self.assertIn(token, self.css)
        # The structural primitives exist nowhere outside the gate.
        for token in ("scroll-snap-type", "overscroll-behavior-x", "mobile-page"):
            self.assertEqual(self.html.count(token), self.css.count(token)
                             + self.html.count(token, self.html.index("</style>")))
        # Base chrome is hide-only, so a >900px desktop gets no mobile layout.
        self.assertIn("#mobile-tabs, #mobile-bar { display: none; }", self.html)
        head = self.html[:self.html.index("/* ---- Mobile / tablet shell")]
        self.assertNotIn("scroll-snap", head)
        self.assertNotIn("mobile-page", head)

    def test_desktop_dock_is_not_rewritten(self):
        # The desktop contract survives; the gate restates #left only itself.
        self.assertIn("#left { display: contents; }", self.html)
        self.assertIn("body.mode-columns #left, body.mode-columns #left.mode-columns {\n"
                      "      display: contents;", self.css)
        for forbidden in ("saveDock(", "dock.order =", "dock.composeAt =",
                          "dock.boxAt =", "dock.hidden =",
                          "localStorage.setItem(DOCK_KEY"):
            self.assertNotIn(forbidden, self.js)
        self.assertIn('const MOBILE_PANEL_KEY = "agents.mobile.panel.v1";', self.html)

    def test_swipe_pages_and_tabs_are_wired(self):
        self.assertIn('id="mobile-tabs" role="tablist"', self.html)
        self.assertIn('setAttribute("role", "tab")', self.js)
        self.assertIn('setAttribute("aria-selected"', self.js)
        self.assertIn('setAttribute("data-mobile-tab", id)', self.js)
        self.assertIn("scrollIntoView({ behavior:", self.js)
        self.assertIn("workspaceStep(index, ev.key, ids.length)", self.js)
        self.assertIn('main.addEventListener("scroll"', self.js)
        self.assertIn('mq.addEventListener("change", apply)', self.js)
        self.assertIn("prefers-reduced-motion: reduce", self.css)
        self.assertIn('return mobilePrefersReduced() ? "auto" : "smooth";', self.js)
        self.assertIn("touch-action: manipulation", self.css)

    def test_pinned_send_bar_and_safe_area(self):
        self.assertIn('id="mobile-bar" hidden', self.html)
        self.assertIn('id="mobile-send"', self.html)
        self.assertIn("padding: 8px 10px calc(8px + env(safe-area-inset-bottom, 0px));",
                      self.css)
        self.assertIn('btn.setAttribute("form", "send");', self.js)
        self.assertIn('btn.textContent = composing ? "Send" : "Send work";', self.js)
        self.assertIn("#mobile-tabs button { font-size: 16px; }", " ".join(self.css.split()))
        self.assertIn("#mobile-send {\n      flex: 1 1 auto; border-radius: 8px;",
                      self.css)

    def test_input_required_badge_and_exact_message_jump(self):
        self.assertIn('id="mobile-needs"', self.html)
        self.assertIn("function mobileNeedsRows()", self.js)
        self.assertIn('m.state !== "needs_input" && m.state !== "user_review"', self.js)
        self.assertIn("updateMobileBadges();", self.js)
        self.assertIn('btn.classList.toggle("needs", wait > 0)', self.js)
        self.assertIn("openMessage(target.id).catch(() => {});", self.js)
        self.assertNotIn("openMessage(target.id, { reveal: true })", self.js)
        self.assertIn('document.querySelector("#messages .msg.sel")', self.js)
        # Poll refresh repaints badges without a second endpoint.
        self.assertIn("refreshMobileShell();", self.html)
        self.assertIn("function refreshMobileShell()", self.js)

    def test_strip_lists_every_panel_as_its_own_page(self):
        # Human report 2026-11-28: the strip listed boxes instead of panels.
        # The deck is the panel set in dock order; a box is chrome, never a
        # page, and a hide flag never removes a page.
        ids = self.js[self.js.index("function mobilePanelIds"):]
        ids = ids[:ids.index("function mobilePageFor")]
        self.assertIn("dockOrder", ids)
        self.assertIn("boxIsContainer", ids)
        self.assertIn("WORKSPACE_PANELS.forEach(add)", ids)
        for forbidden in ("boxForPanel", "dockSections", "hiddenAnywhere",
                          "mobileBoxLabel"):
            self.assertNotIn(forbidden, self.js)
        self.assertNotIn("(empty)", self.js)
        # One page per panel: the slide that reaches a panel is the panel.
        page = self.js[self.js.index("function mobilePageFor"):]
        page = page[:page.index("function mobileNeedsRows")]
        self.assertIn("mobilePanelIds().indexOf(id) >= 0 ? id : \"\"", page)
        # Tabs are named by the panel, never by a container's stack.
        self.assertIn('label.textContent = panelName(id);', self.js)
        self.assertIn("const title = panelName(id);", self.js)

    def test_boxes_dissolve_inside_the_gate_only(self):
        # The gate dissolves a box (contents, no head, no body box, no drop
        # hint, no in-box arrows) so no box slide or tab can appear; the
        # desktop blocks keep every box rule untouched.
        gate = self.css
        for decl in ("body.mobile-shell #left > .panel.box,",
                     "display: contents !important;",
                     "body.mobile-shell .panel.box > .panel-head { display: none; }",
                     "body.mobile-shell .panel.box > .box-body { display: contents; }",
                     "content: none;",
                     ".panel.box > .box-body .ph-box-move { display: none; }",
                     # An unboxed page is a direct child of #left, so the
                     # desktop --dock-order rule would otherwise claim it and
                     # pull the page to slide 0. The deck order is restated at
                     # that ID selector's specificity.
                     "body.mobile-shell #left > .panel.mobile-page {\n"
                     "      order: var(--mobile-order, 0); }",
                     "body.mobile-shell .panel:not(.mobile-page):not(.box) {"):
            self.assertIn(decl, gate, decl)
        head = self.html[:self.html.index("/* ---- Mobile / tablet shell")]
        for forbidden in ("display: contents !important",
                          ".panel.box > .box-body::after"):
            self.assertNotIn(forbidden, head)

    def test_mobile_pages_carry_the_dock_rev(self):
        # Served markup/JS semantics changed: every page must be rev 7 so a
        # cached shell is replaced, while the stored layout keeps its meaning.
        self.assertIn("const DOCK_REV = 8;", self.html)
        rev = self.html[self.html.index("const DOCK_REV = 8;"):]
        comment = self.html[self.html.index("// Bumped when a persisted layout"):]
        comment = comment[:comment.index("const DOCK_REV")]
        self.assertIn("Rev 7 is the", comment)
        self.assertIn("mobile", comment.lower())

    def test_viewport_keeps_zoom_and_has_no_external_assets(self):
        self.assertIn('content="width=device-width, initial-scale=1"', self.html)
        self.assertNotIn("maximum-scale", self.html)
        self.assertNotIn("user-scalable=no", self.html)
        self.assertNotIn("touch-action: none", self.css)
        self.assertNotIn("http://", self.css)
        self.assertNotIn("https://", self.css)


class DockDragModelTests(unittest.TestCase):
    """Box drags and panel drags both insert with a live reflow (2026-11-28).

    Human report after panels became box members only: a box drag painted
    insertion bars between boxes, moved the dragged box into a preview slot so
    its size jumped, and left a ghost behind. The model now inserts - a box
    lands beside its target instead of exchanging slots - and a panel dropped
    onto a box that already holds one APPENDS a second member instead of
    swapping the two. A panel's only slots are the gaps inside a box body, so
    a release outside every box is a no-op, and nothing (stored payload or
    DOM) changes before the release: Escape and a cancel restore the pre-drag
    layout.
    """

    PRELUDE = r"""
const PANEL_IDS = ["inbox", "observation"];
class El {
  constructor() {
    this.children = []; this.parentNode = null; this.dataset = {}; this.style = {};
    this.className = ""; this.attrs = {}; this.listeners = {};
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); } };
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  get previousElementSibling() {
    const i = this.parentNode ? this.parentNode.children.indexOf(this) : -1;
    return i > 0 ? this.parentNode.children[i - 1] : null;
  }
  get lastElementChild() {
    return this.children.length ? this.children[this.children.length - 1] : null;
  }
  appendChild(el) { if (el.parentNode) el.parentNode.removeChild(el);
    this.children.push(el); el.parentNode = this; return el; }
  insertBefore(el, ref) { if (el.parentNode) el.parentNode.removeChild(el);
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) this.children.push(el); else this.children.splice(at, 0, el);
    el.parentNode = this; return el; }
  removeChild(el) { const i = this.children.indexOf(el);
    if (i >= 0) this.children.splice(i, 1); el.parentNode = null; return el; }
  querySelectorAll(sel) {
    const cls = sel.replace(".", "");
    const out = [];
    const walk = (node) => node.children.forEach((child) => {
      if (child.className.split(" ").indexOf(cls) >= 0) out.push(child);
      walk(child);
    });
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  fire(type, ev) {
    const base = { preventDefault() {}, stopPropagation() {},
                   dataTransfer: { setData() {}, dropEffect: "" }, target: this };
    (this.listeners[type] || []).forEach((fn) => fn(Object.assign(base, ev || {})));
  }
}
const document = { createElement: () => new El() };
const left = new El();
const body = new El(); body.className = "box-body"; body.dataset.boxBody = "box1";
body.classList.add("box-body");
const box = new El(); box.className = "panel box"; box.dataset.panel = "box1";
box.classList.add("panel"); box.classList.add("box");
box.appendChild(body); left.appendChild(box);
const panels = {};
PANEL_IDS.forEach((id) => {
  const el = new El(); el.className = "panel"; el.dataset.panel = id;
  el.classList.add("panel");
  body.appendChild(el); panels[id] = el;
});
const $ = () => left;
const panelEl = (id) => (id === "box1" ? box : (panels[id] || null));
const dock = { boxes: ["box1"] };
const boxIsContainer = (id) => /^box[0-9]+$/.test(String(id == null ? "" : id));
let dockDragId = null;
const reordered = [];
function reorderInBox(panelId, boxId, targetId, after) {
  reordered.push([panelId, boxId, targetId, after]);
}
function clearDropMarks() { clearDockGaps(); dockDragId = null; }
function gaps() { return left.querySelectorAll(".dock-gap"); }
function gapBefore(id) {
  return gaps().filter((g) => g.dataset.gapBefore === id)[0];
}
"""

    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")

    def _block(self, start_marker: str, end_marker: str) -> str:
        start = self.html.index(start_marker)
        return self.html[start:self.html.index(end_marker, start)]

    def _run(self, body: str) -> dict:
        js = (self.PRELUDE +
              self._block("function clearDockGaps", "// Explicit insertion slot") +
              "\n" +
              self._block("function dockGapEl", "// A gap is identified") +
              "\n" +
              self._block("function dockGapKey", "// One gap node per boundary") +
              "\n" +
              self._block("function renderDockGaps", "// Shared drag source") +
              "\n" + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_box_drag_inserts_with_a_live_reflow_and_no_swap_marks(self):
        # Human decision 2026-11-28 (msg_1795859616622bc54cf): the dock is
        # drag-to-INSERT with a live end-state reflow. A container drag paints
        # no ghost, no placeholder, no destination highlight, no .drop-swap
        # mark and no inter-box insertion bar; it shows the layout the release
        # would commit and resizes nothing.
        start = self._block("function startSectionDrag", "// A 1px, near-invisible")
        self.assertNotIn("dockDragBoxes = null;", start)
        self.assertIn("dockDragBoxes = isBox", start)
        self.assertIn('document.body.classList.toggle("dock-dragging-box", isBox);', start)
        self.assertIn('document.body.classList.toggle("dock-dragging-panel", !isBox);', start)
        self.assertIn("setDragImage(dragGhostProxy(), 0, 0)", start)
        self.assertNotIn("setDragImage(el", self.html)
        gaps = self._block("function renderDockGaps", "// Shared drag source")
        self.assertIn("if (!dockDragId || boxIsContainer(dockDragId)) { clearDockGaps(); return; }",
                      gaps)
        self.assertNotIn('slot("b:"', gaps)
        gap = self._block("function dockGapEl", "// A gap is identified")
        self.assertIn("if (!dockDragId || boxIsContainer(dockDragId)) return;", gap)
        self.assertIn("reorderInBox(dragged, boxId, target, !before);", gap)
        self.assertNotIn("!inBox", gap)
        # The container handler previews the insertion (live reflow) and
        # commits exactly the painted sequence; it never exchanges two boxes.
        handler = self._block("function wireSectionReorder",
                              "// ---- Layout container rendering")
        self.assertIn("insertInOrder(dockSections(), dragged, id, dropAfter(el, e))",
                      handler)
        self.assertIn("previewDockDrop(dockDragId, seq);", handler)
        self.assertIn("commitDockPreview(seq);", handler)
        self.assertIn("revertDockPreview();", handler)
        self.assertNotIn("swapDockBoxes", handler)
        self.assertNotIn("drop-swap", handler)
        self.assertNotIn("drop-before", handler)
        # The swap model is history: no swap helper and no swap outline rule.
        self.assertNotIn("swapDockBoxes", self.html)
        self.assertNotIn(".panel.box.drop-swap", self.html)
        self.assertIn("body.dock-dragging-panel .panel.box:not(.dragging)", self.html)

    @staticmethod
    def _swap_prelude() -> str:
        return (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["inbox", "agents"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2", "w3", "w4"];\n'
            'const dock = { boxes: ["box1", "box2"],\n'
            '  boxPlacement: { box1: "w1", box2: "w1" },\n'
            '  boxWidth: { box1: "flex", box2: "flex" },\n'
            '  boxParent: { inbox: "box1", agents: "box2" },\n'
            '  order: ["inbox", "agents"], composeAt: 2,\n'
            '  boxAt: { box1: 0, box2: 2 },\n'
            '  placement: { compose: "w1", inbox: "w1", agents: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const saved = [];\n'
            'function saveDock() { saved.push(JSON.stringify({\n'
            '  boxes: dock.boxes.slice(), boxAt: dock.boxAt })); }\n'
            'function applyDock() {}\n'
        )

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_box_drop_inserts_beside_the_target_and_rejects_a_bad_target(self):
        # The release path itself, not a helper beside it: hovering a sibling
        # paints the insertion, the dragged box and a box on another workspace
        # are not targets, and the drop persists exactly the painted order once
        # without touching the selection.
        prelude = (self._swap_prelude() + r"""
dock.boxPlacement.box3 = "w2";
class El {
  constructor(id) {
    this.id = id; this.children = []; this.parentNode = null; this.dataset = {};
    this.style = { setProperty(name, value) { this[name] = value; } };
    this.listeners = {};
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); } };
  }
  appendChild(el) { if (el.parentNode) el.parentNode.removeChild(el);
    this.children.push(el); el.parentNode = this; return el; }
  removeChild(el) { const i = this.children.indexOf(el);
    if (i >= 0) this.children.splice(i, 1); el.parentNode = null; return el; }
  contains(el) { return this.children.indexOf(el) >= 0; }
  querySelectorAll() { return []; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  fire(type, extra) {
    const base = { preventDefault() {}, stopPropagation() {},
                   dataTransfer: { dropEffect: "" }, target: this };
    (this.listeners[type] || []).forEach((fn) => fn(Object.assign(base, extra || {})));
    return base;
  }
}
const left = new El("left");
const els = {};
["box1", "inbox", "agents", "box2", "box3", "compose"].forEach((id) => {
  els[id] = new El(id);
});
["box1", "box2", "compose"].forEach((id) => { left.appendChild(els[id]); });
function panelEl(id) { return els[id] || null; }
const $ = () => left;
const document = {
  querySelectorAll: () => [],
  querySelector: (sel) => {
    if (/box-body/.test(sel)) return null;
    const m = /data-(?:panel|dock)="([^"]+)"/.exec(sel);
    return m ? (els[m[1]] || null) : null;
  },
};
function renderDockGaps() {}
function clearDockGaps() {}
function clearDropMarks() {}
// The pointer side is another test's subject; this one owns the release.
function dropAfter(el, e) { return e.after; }
let dockDragId = null;
let dockPreview = null;
""")
        body = """
const out = {};
const sibling = new El("box2");
wireSectionReorder(sibling, "box2");
const foreign = new El("box3");
wireSectionReorder(foreign, "box3");
const selfEl = new El("box1");
wireSectionReorder(selfEl, "box1");
dock.selected = "agents";
dockDragId = "box1";
// A box is not its own target: the pointer holds where it is.
selfEl.fire("dragover", { after: true });
out.selfPreview = dockPreview;
// A box on another workspace is not a target.
const cross = foreign.fire("dragover", { after: true });
out.crossPreview = dockPreview;
out.crossEffect = cross.dataTransfer.dropEffect;
// Hovering a sibling paints the insertion the release would commit.
sibling.fire("dragover", { after: true });
out.hoverPreview = dockPreview && dockPreview.slice();
out.savedOnHover = saved.length;
// The release commits the painted order and writes it once.
sibling.fire("drop", { after: true });
out.after = dockSections();
out.boxes = dock.boxes;
out.boxAt = dock.boxAt;
out.saved = saved.length;
out.stored = saved.length ? JSON.parse(saved[0]) : null;
out.selected = dock.selected;
console.log(JSON.stringify(out));
"""
        js = (prelude
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
              + "\n" + self._block("function setDockSections",
                                   "// Insert id before/after")
              + "\n" + self._block("function insertInOrder",
                                   "// A gap on the dragged section\'s own boundary")
              + "\n" + self._block("function paintDockOrder",
                                   "// Move the dragged section into its candidate slot")
              + "\n" + self._block("function previewDockDrop",
                                   "function revertDockPreview")
              + "\n" + self._block("function commitDockPreview",
                                   "// Switching workspaces keeps")
              + "\n" + self._block("function wireSectionReorder",
                                   "// ---- Layout container rendering")
              + "\n" + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        # Neither the source nor a box on another workspace previews a landing.
        self.assertIsNone(report["selfPreview"])
        self.assertIsNone(report["crossPreview"])
        self.assertEqual(report["crossEffect"], "none")
        # The live reflow is a paint only: insertion, not a swap, and nothing
        # written while the pointer moves.
        self.assertEqual(report["hoverPreview"],
                         ["inbox", "agents", "box2", "box1", "compose"])
        self.assertEqual(report["savedOnHover"], 0)
        # Insertion, not a swap: box1 lands immediately after box2 and every
        # sibling between the two shifts one place, so the boxes are adjacent
        # in the new order instead of exchanging their slots.
        self.assertEqual(report["after"],
                         ["inbox", "agents", "box2", "box1", "compose"])
        self.assertEqual(report["boxes"], ["box2", "box1"])
        self.assertEqual(report["boxAt"], {"box2": 2, "box1": 2})
        # The release persists that picture once, through setDockSections().
        self.assertEqual(report["saved"], 1)
        self.assertEqual(report["stored"],
                         {"boxes": ["box2", "box1"],
                          "boxAt": {"box2": 2, "box1": 2}})
        # A drag inserts without silently changing what is selected.
        self.assertEqual(report["selected"], "agents")

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_box_preview_paints_the_end_state_and_cancel_restores_it(self):
        # The live reflow is a paint only: the stored order is untouched until
        # the release, and a cancelled gesture (Escape, off-window release,
        # leaving the dock) repaints the stored order without a write.
        prelude = self._swap_prelude() + r"""
class El {
  constructor(id) {
    this.id = id; this.children = []; this.parentNode = null; this.dataset = {};
    this.style = { setProperty(name, value) { this[name] = value; } };
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); } };
  }
  appendChild(el) { if (el.parentNode) el.parentNode.removeChild(el);
    this.children.push(el); el.parentNode = this; return el; }
  removeChild(el) { const i = this.children.indexOf(el);
    if (i >= 0) this.children.splice(i, 1); el.parentNode = null; return el; }
  querySelectorAll() { return []; }
}
const left = new El("left");
const els = {};
["box1", "inbox", "agents", "box2", "compose"].forEach((id) => {
  els[id] = new El(id);
});
// Boxed panels live inside their body, never as #left children.
["box1", "box2", "compose"].forEach((id) => { left.appendChild(els[id]); });
function panelEl(id) { return els[id] || null; }
const $ = () => left;
const ids = () => left.children.map((el) => el.id);
function renderDockGaps() { clearDockGaps(); }
function clearDockGaps() {}
const document = {
  querySelectorAll: () => [],
  querySelector: (sel) => {
    if (/box-body/.test(sel)) return null;
    const m = /data-(?:panel|dock)="([^"]+)"/.exec(sel);
    return m ? (els[m[1]] || null) : null;
  },
};
let dockDragId = null;
let dockPreview = null;
"""
        body = """
const out = {};
const base = dockSections();
const candidate = insertInOrder(base, "box1", "box2", true);
dockDragId = "box1";
out.painted = previewDockDrop("box1", candidate);
out.during = ids();
out.preview = dockPreview.slice();
out.stored = dockSections();
out.savedDuring = saved.length;
revertDockPreview();
out.afterCancel = ids();
out.previewAfter = dockPreview;
out.savedAfterCancel = saved.length;
// Release: the drop commits the very picture the preview painted.
dockDragId = "box1";
previewDockDrop("box1", candidate);
commitDockPreview(dockPreview);
out.committed = dockSections();
out.paintedAfterCommit = ids();
out.savedCommit = saved.length;
console.log(JSON.stringify(out));
"""
        js = (prelude
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("// --8<-- dock-order:pure", "function applyPanelOrder")
              + "\n" + self._block("function setDockSections",
                                   "// Insert id before/after")
              + "\n" + self._block("function insertInOrder",
                                   "// A gap on the dragged section\'s own boundary")
              + "\n" + self._block("function paintDockOrder",
                                   "// Move the dragged section into its candidate slot")
              + "\n" + self._block("function previewDockDrop",
                                   "function revertDockPreview")
              + "\n" + self._block("function revertDockPreview",
                                   "// Commit exactly what the preview showed")
              + "\n" + self._block("function commitDockPreview",
                                   "// Switching workspaces keeps")
              + "\n" + body)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertTrue(report["painted"])
        # Live reflow: the dock paints the candidate end state (Send work stays
        # outside the stored panel list, so compose keeps its CSS slot).
        self.assertEqual(report["during"], ["box2", "box1", "compose"])
        self.assertEqual(report["preview"],
                         ["inbox", "agents", "box2", "box1", "compose"])
        # Nothing is written while the pointer moves.
        self.assertEqual(report["stored"],
                         ["box1", "inbox", "agents", "box2", "compose"])
        self.assertEqual(report["savedDuring"], 0)
        # A cancelled drag repaints the stored order and saves nothing.
        self.assertEqual(report["afterCancel"], ["box1", "box2", "compose"])
        self.assertIsNone(report["previewAfter"])
        self.assertEqual(report["savedAfterCancel"], 0)
        # The release persists exactly what was painted, once.
        self.assertEqual(report["committed"],
                         ["inbox", "agents", "box2", "box1", "compose"])
        self.assertEqual(report["paintedAfterCommit"],
                         ["box2", "box1", "compose"])
        self.assertEqual(report["savedCommit"], 1)

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_arrow_move_exchanges_container_slots_and_persists(self):
        # The keyboard path must leave the same picture a reload paints. Boxes
        # can sit in different panel-count slots, so reordering the list alone
        # was not enough: the two containers exchange their slots too.
        js = (self._swap_prelude()
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + '\nconst moved = moveBox("box2", -1);\n'
              'const atEdge = moveBox("box2", -1);\n'
              'console.log(JSON.stringify({ moved, atEdge, boxes: dock.boxes,\n'
              '  boxAt: dock.boxAt, saved: saved.length }));\n')
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertTrue(report["moved"])
        self.assertFalse(report["atEdge"])
        self.assertEqual(report["boxes"], ["box2", "box1"])
        self.assertEqual(report["boxAt"], {"box2": 0, "box1": 2})
        self.assertEqual(report["saved"], 1)

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_in_box_gaps_are_stable_and_reorder_the_member(self):
        # A panel drag paints one slot per boundary inside a box body, keeps
        # the hovered node connected across a repaint, and the release resolves
        # against the box's own child list.
        body = """
dockDragId = "observation";
renderDockGaps(left);
const first = gaps();
const out = { gaps: first.length,
              inBody: first.every((g) => g.parentNode === body),
              classes: first.map((g) => g.dataset.gapBox) };
const target = gapBefore("observation");
// A repaint must move the same node, never replace the one under the pointer.
renderDockGaps(left);
const again = gaps();
out.sameNode = again.indexOf(target) >= 0;
out.copies = again.filter((g) => g.dataset.gapBefore === "observation").length;
target.fire("dragover", {});
out.on = target.classList.contains("on");
target.fire("drop", {});
out.reordered = reordered;
out.cleared = dockDragId === null;
// A container drag paints no slot at all.
dockDragId = "box1";
renderDockGaps(left);
out.boxGaps = gaps().length;
console.log(JSON.stringify(out));
"""
        order = self._run(body)
        # before the first member, before the second, and past the last one.
        self.assertEqual(order["gaps"], 3)
        self.assertTrue(order["inBody"])
        self.assertEqual(order["classes"], ["box1", "box1", "box1"])
        self.assertTrue(order["sameNode"])
        self.assertEqual(order["copies"], 1)
        self.assertTrue(order["on"])
        # Dropped on the slot before the member: it lands before it, still
        # inside the same box.
        self.assertEqual(order["reordered"],
                         [["observation", "box1", "observation", False]])
        self.assertTrue(order["cleared"])
        self.assertEqual(order["boxGaps"], 0)

    @staticmethod
    def _occupied_box_prelude() -> str:
        return (
            'const COMPOSE = "compose";\n'
            'const PANELS = ["inbox", "observation"];\n'
            'const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);\n'
            'const WORKSPACES = ["w1", "w2"];\n'
            'const dock = { boxes: ["box1", "box2"],\n'
            '  boxPlacement: { box1: "w1", box2: "w1" },\n'
            '  boxWidth: { box1: "flex", box2: "flex" },\n'
            '  boxParent: { inbox: "box1" },\n'
            '  order: ["inbox", "observation"], composeAt: 2,\n'
            '  boxAt: { box1: 0, box2: 2 },\n'
            '  placement: { compose: "w1", inbox: "w1", observation: "w1" },\n'
            '  hiddenWs: { w1: {}, w2: {} }, hidden: {} };\n'
            'const workspaceById = (id) => id || "w1";\n'
            'const saved = [];\n'
            'function saveDock() { saved.push(JSON.stringify({\n'
            '  boxParent: Object.assign({}, dock.boxParent) })); }\n'
            'function applyDock() {}\n'
        )

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_panel_drop_onto_an_occupied_box_appends_instead_of_swapping(self):
        # The human's actual complaint (msg_1795859616622bc54cf item c): a
        # panel dropped onto a box that already held a panel swapped the two,
        # so the box kept one member and the resident panel was pushed out. A
        # box is a stack: the drop appends the dragged panel as a second
        # member, in one persisted write, and displaces nothing.
        js = (self._occupied_box_prelude()
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + '\nconst before = panelsInBox("box1", dock.order);\n'
              'const beforeElsewhere = panelsInBox("box2", dock.order);\n'
              'const appended = movePanelIntoBox("observation", "box1");\n'
              'const after = panelsInBox("box1", dock.order);\n'
              'console.log(JSON.stringify({ before, beforeElsewhere, appended, after,\n'
              '  box2: panelsInBox("box2", dock.order),\n'
              '  homes: { inbox: boxForPanel("inbox"),\n'
              '           observation: boxForPanel("observation") },\n'
              '  saved }));\n')
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["before"], ["inbox"])
        self.assertEqual(report["beforeElsewhere"], [])
        self.assertTrue(report["appended"])
        # Append, not swap: the box ends with both members in dock order, the
        # resident panel keeps its home and the other box gains nothing.
        self.assertEqual(report["after"], ["inbox", "observation"])
        self.assertEqual(report["box2"], [])
        self.assertEqual(report["homes"],
                         {"inbox": "box1", "observation": "box1"})
        # Appending is a membership write, persisted exactly once.
        self.assertEqual(len(report["saved"]), 1)
        self.assertEqual(json.loads(report["saved"][0])["boxParent"],
                         {"inbox": "box1", "observation": "box1"})

    PRELUDE_DOM = r"""
class El {
  constructor(id) {
    this.id = id; this.children = []; this.parentNode = null; this.dataset = {};
    this.className = ""; this.attrs = {};
    this.style = { setProperty(name, value) { this[name] = value; } };
    const list = () => String(this.className).split(" ").filter(Boolean);
    const write = (values) => { this.className = values.join(" "); };
    this.classList = {
      add: (...cs) => { const v = list();
        cs.forEach((c) => { if (v.indexOf(c) < 0) v.push(c); }); write(v); },
      remove: (...cs) => { write(list().filter((x) => cs.indexOf(x) < 0)); },
      contains: (c) => list().indexOf(c) >= 0,
      toggle: (c, on) => {
        if (on) this.classList.add(c); else this.classList.remove(c); } };
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  get previousElementSibling() {
    const i = this.parentNode ? this.parentNode.children.indexOf(this) : -1;
    return i > 0 ? this.parentNode.children[i - 1] : null;
  }
  get lastElementChild() {
    return this.children.length ? this.children[this.children.length - 1] : null;
  }
  appendChild(el) { if (el.parentNode) el.parentNode.removeChild(el);
    this.children.push(el); el.parentNode = this; return el; }
  insertBefore(el, ref) { if (el.parentNode) el.parentNode.removeChild(el);
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) this.children.push(el); else this.children.splice(at, 0, el);
    el.parentNode = this; return el; }
  removeChild(el) { const i = this.children.indexOf(el);
    if (i >= 0) this.children.splice(i, 1); el.parentNode = null; return el; }
  addEventListener(type, fn) { (this.listeners = this.listeners || {})[type] =
    (this.listeners[type] || []).concat([fn]); }
  fire(type, ev) {
    const base = { preventDefault() {}, stopPropagation() {},
                   dataTransfer: { setData() {}, getData: () => "", dropEffect: "" },
                   target: this, relatedTarget: null };
    (this.listeners && this.listeners[type] || [])
      .forEach((fn) => fn(Object.assign(base, ev || {})));
  }
  contains(el) { return el === this || this.children.indexOf(el) >= 0; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const groups = String(sel).split(",").map((part) => part.trim());
    const match = (el, group) => String(group).split(".").filter(Boolean)
      .every((cls) => String(el.className).split(" ").indexOf(cls) >= 0);
    const out = [];
    const walk = (node) => node.children.forEach((child) => {
      if (groups.some((group) => match(child, group))) out.push(child);
      walk(child);
    });
    walk(this);
    return out;
  }
}
const left = new El("left");
const box = new El("box1"); box.className = "panel box"; box.dataset.panel = "box1";
box.classList.add("panel"); box.classList.add("box");
const body = new El("body1"); body.className = "box-body";
body.dataset.boxBody = "box1"; body.classList.add("box-body");
box.appendChild(body); left.appendChild(box);
function panelEl(id) { return id === "box1" ? box : null; }
const $ = () => left;
const dock = { boxes: ["box1", "box2"], boxPlacement: { box1: "w1", box2: "w1" },
  boxWidth: { box1: "flex", box2: "flex" }, boxParent: {},
  order: ["inbox", "observation"], placement: {}, hiddenWs: { w1: {}, w2: {} },
  hidden: {} };
const workspaceById = (id) => id || "w1";
const saved = [];
function saveDock() { saved.push(JSON.stringify({
  boxParent: Object.assign({}, dock.boxParent) })); }
function applyDock() {}
let dockDragId = null;
let dockPreview = null;
let dockDropCellId = null;
let dockDragBoxes = null;
let chipDragId = null;
let chipDragEl = null;
function clearDropMarks() { dockDragId = null; }
function revertDockPreview() {}
const document = { body: new El("body"),
  querySelectorAll: (sel) => left.querySelectorAll(sel),
  createElement: () => new El("") };
const COMPOSE = "compose";
const PANELS = ["inbox", "observation"];
const WORKSPACE_PANELS = PANELS.concat([COMPOSE]);
const WORKSPACES = ["w1", "w2"];
"""

    @unittest.skipUnless(NODE, "node is required to exercise the dock state")
    def test_out_of_box_and_invalid_releases_are_no_ops(self):
        # A panel's only destinations are inside a box body. A release outside
        # every box, a container dragged onto a stack (never a panel target)
        # and a stale or unknown member all leave the membership payload
        # untouched and save nothing.
        js = (self.PRELUDE_DOM
              + self._block("// --8<-- dock-boxes:pure", "// --8<-- end dock-boxes")
              + "\n" + self._block("function wireBoxDrop", "function movePanel")
              + "\n" + self._block("function wireSectionReorder",
                                   "// ---- Layout container rendering")
              + r"""
wireBoxDrop(box, body, "box1");
wireSectionReorder(box, "box1");
const out = {};
// A release outside every box body: nothing is wired on #left, and a box drop
// target rejects a container drag before it writes anything.
dockDragId = "observation";
left.fire("drop", {});
dockDragId = "box2";
body.fire("drop", {});
out.savedAfterHandlers = saved.length;
// Invalid members: a container id, a panel the dock does not know, and a
// container that does not exist.
out.container = movePanelIntoBox("box2", "box1");
out.unknownPanel = movePanelIntoBox("ghost", "box1");
out.missingBox = movePanelIntoBox("observation", "box9");
out.parents = Object.assign({}, dock.boxParent);
out.savedAfterModel = saved.length;
out.marked = body.classList.contains("drop-into");
out.draggingId = dockDragId;
console.log(JSON.stringify(out));
""")
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["savedAfterHandlers"], 0)
        self.assertFalse(report["container"])
        self.assertFalse(report["unknownPanel"])
        self.assertFalse(report["missingBox"])
        self.assertEqual(report["parents"], {})
        self.assertEqual(report["savedAfterModel"], 0)
        self.assertFalse(report["marked"])

    @unittest.skipUnless(NODE, "node is required to exercise the dock reorder")
    def test_panel_drag_cancel_restores_the_pre_drag_dom(self):
        # A panel drag only paints slots and marks while it is live. Escape (or
        # any other cancel: they all take endSectionDrag) must put the box body
        # back exactly as it was, with no slot, no dragging mark and no
        # dock-dragging state, and save nothing.
        prelude = self.PRELUDE_DOM + r"""
const panels = {};
["inbox", "observation"].forEach((id) => {
  const el = new El(id); el.className = "panel"; el.dataset.panel = id;
  el.classList.add("panel"); body.appendChild(el); panels[id] = el;
});
dock.boxParent = { inbox: "box1", observation: "box1" };
"""
        body_js = r"""
const snap = () => body.children.map((el) => el.dataset.panel || el.className);
const sections = () => left.children.map((el) => el.dataset.panel || el.className);
const marks = () => ["dock-dragging", "dock-dragging-box", "dock-dragging-panel"]
  .filter((c) => document.body.classList.contains(c));
const out = {};
out.before = snap();
out.beforeSections = sections();
out.beforeMarks = marks();
startSectionDrag({}, panels["inbox"], "inbox", null);
out.dragging = panels["inbox"].classList.contains("dragging");
out.bodyMarks = marks();
out.during = snap();
out.gaps = out.during.filter((c) => c === "dock-gap").length;
out.duringSections = sections();
// Escape / cancel: the way out of every gesture that is not a valid drop.
endSectionDrag();
out.after = snap();
out.afterSections = sections();
out.stillDragging = panels["inbox"].classList.contains("dragging");
out.bodyAfter = marks();
out.saved = saved.length;
console.log(JSON.stringify(out));
"""
        js = (prelude
              + self._block("const BOX_ID", "function normaliseBoxes")
              + "\n" + self._block("function dockOrder", "// The painted sequence")
              + "\n" + self._block("function clearDockGaps", "// Explicit insertion slot")
              + "\n" + self._block("function dockGapEl", "// A gap is identified")
              + "\n" + self._block("function dockGapKey", "// One gap node per boundary")
              + "\n" + self._block("function renderDockGaps", "// Shared drag source")
              + "\n" + self._block("function startSectionDrag",
                                   "// A 1px, near-invisible")
              + "\n" + self._block("function endSectionDrag", "// Add Panel chips")
              + "\n" + self._block("function clearDropMarks", "// Which coordinate")
              + "\n" + self._block("function revertDockPreview",
                                   "// Commit exactly what the preview showed")
              + "\n" + body_js)
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        # The live drag paints one slot per boundary and marks the section.
        self.assertGreater(report["gaps"], 0)
        self.assertNotEqual(report["during"], report["before"])
        self.assertEqual(report["dragging"], True)
        self.assertEqual(report["bodyMarks"], ["dock-dragging", "dock-dragging-panel"])
        self.assertEqual(report["beforeMarks"], [])
        self.assertEqual(report["beforeSections"], report["duringSections"])
        # Cancel: the body is exactly the pre-drag list again and nothing was
        # written.
        self.assertEqual(report["after"], report["before"])
        self.assertEqual(report["afterSections"], report["beforeSections"])
        self.assertFalse(report["stillDragging"])
        self.assertEqual(report["bodyAfter"], [])
        self.assertEqual(report["saved"], 0)

    @unittest.skipUnless(NODE, "node is required to exercise prompt segment bars")
    def test_metrics_panel_renders_prompt_segment_bars(self):
        prelude = (
            'const metricsNumber = (v) => { const n = Number(v);\n'
            '  return Number.isFinite(n) ? Math.max(0, n) : 0; };\n'
            'const metricsShare = (part, whole) => { const total = metricsNumber(whole);\n'
            '  return total ? Math.round(metricsNumber(part) / total * 100) : 0; };\n'
            'function formatTokens(v) { return String(Math.round(metricsNumber(v))); }\n'
            'function makeEl(tag) {\n'
            '  return { tag, className: "", textContent: "", children: [], hidden: false,\n'
            '    dataset: {}, attrs: {}, style: {},\n'
            '    setAttribute(k, v) { this.attrs[k] = String(v); },\n'
            '    appendChild(c) { this.children.push(c); return c; } };\n'
            '}\n'
            'function metricsBlock(title) {\n'
            '  const wrap = makeEl("section"); wrap.className = "m-block";\n'
            '  const head = makeEl("h3"); head.textContent = title; wrap.appendChild(head);\n'
            '  return wrap;\n'
            '}\n'
            'function metricsText(tag, cls, text) {\n'
            '  const el = makeEl(tag); if (cls) el.className = cls;\n'
            '  if (text != null) el.textContent = text; return el;\n'
            '}\n'
        )
        body = (
            'const payload = { context: { segments: {\n'
            '  system: { bytes: 1000, cache_read: 100 },\n'
            '  agent_prompt: { bytes: 2000, cache_read: 300 },\n'
            '  history: { bytes: 1500, cache_read: 400 },\n'
            '  memory: { bytes: 500, cache_read: 50 },\n'
            '  tool_results: { bytes: 5000, cache_read: 150 },\n'
            '} } };\n'
            'const model = metricsPromptSegments(payload);\n'
            'const rendered = renderMetricsSegments(model);\n'
            'const list = rendered.children[1];\n'
            'const rows = list.children.map((item) => ({\n'
            '  segment: item.dataset.segment,\n'
            '  name: item.children[0].children[0].textContent,\n'
            '  meta: item.children[0].children[1].textContent,\n'
            '  width: parseFloat(item.children[1].children[0].style.width),\n'
            '}));\n'
            'const widths = rows.reduce((sum, row) => sum + row.width, 0);\n'
            'console.log(JSON.stringify({\n'
            '  title: rendered.children[0].textContent,\n'
            '  rows, widths,\n'
            '  shares: model.rows.map((row) => row.cacheShare),\n'
            '  totalBytes: model.totalBytes, totalCacheRead: model.totalCacheRead,\n'
            '  missing: metricsPromptSegments({ context: {} }),\n'
            '  zero: metricsPromptSegments({ context: { segments: {\n'
            '    system: { bytes: 0, cache_read: 0 } } } }),\n'
            '}));\n'
        )
        block = self._block("// --8<-- prompt-segments:pure",
                            "// --8<-- end prompt-segments:pure")
        out = subprocess.run([NODE, "-"], input=prelude + block + "\n" + body,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["title"], "Prompt segments")
        self.assertEqual([row["segment"] for row in report["rows"]],
                         ["system", "agent_prompt", "history", "memory", "tool_results"])
        self.assertEqual([round(row["width"], 2) for row in report["rows"]],
                         [10.0, 20.0, 15.0, 5.0, 50.0])
        self.assertAlmostEqual(report["widths"], 100.0)
        self.assertEqual(report["shares"], [10, 30, 40, 5, 15])
        self.assertEqual(report["totalBytes"], 10000)
        self.assertEqual(report["totalCacheRead"], 1000)
        self.assertIn("cache-read", report["rows"][4]["meta"])
        self.assertIn("(15%)", report["rows"][4]["meta"])
        self.assertIsNone(report["missing"])
        self.assertIsNone(report["zero"])
        # The block is wired into the metrics panel view and only painted when
        # the payload carries segments; a payload without them renders none.
        view = self._block("function metricsViewModel", "function metricsBucketSpec")
        self.assertIn("const segments = metricsPromptSegments(data);", view)
        self.assertIn("!segments", view)
        render = self._block("function renderMetrics(raw)", "function renderMetricsUnavailable")
        self.assertIn("if (vm.segments) box.appendChild(renderMetricsSegments(vm.segments));",
                      render)
        self.assertIn(".m-seg-head { display: flex; flex-wrap: wrap;", self.html)
        self.assertIn(".m-seg-fill { display: block; height: 100%;", self.html)

if __name__ == "__main__":
    unittest.main()
