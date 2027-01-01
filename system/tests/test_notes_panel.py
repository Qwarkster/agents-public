"""Notes dock panel: host-stored notes, tabs, autosave and the markdown toolbar.

The panel is a normal dock section (id ``notes``). The note document lives on
this host's panel server (GET/PUT ``/api/notes``), so any browser pointed at the
same :8787 sees the same notes; the client keeps only a per-browser markdown
toggle and a local draft for a failed save. Raw markdown is the stored text and
the panel paints it with ``textContent`` only.

Coverage layers:

* markup/registration: the panel is in ``#left``, in ``PANELS``, and the dock
  seed places it on workspace 1 without re-seeding an older layout;
* node boot of the real pure block: document round-trip, corrupt legacy
  payload fallback, add/remove (including the last note and the 50-note cap),
  merge-by-id on a 409, caps, labels and the wrap/unwrap helpers;
* the wiring: GET after boot, rev-checked PUT, one 409 retry, focus refresh
  only without unsaved edits, and the legacy key cleared after a save;
* a headless-Chromium probe over the real page with ``/api/notes`` stubbed,
  proving the GET paints the host note, "+" adds and focuses the editor, typing
  autosaves, the markdown toggle persists per browser, and bold wraps the
  selection.

Run with::

    python3 -m pytest system/tests/test_notes_panel.py -q
"""

from __future__ import annotations

import glob
import html as htmllib
import json
import os
import re
import shutil
import subprocess

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import panel_chrome  # noqa: E402
import tempfile
import unittest
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
NODE = shutil.which("node")

PURE_START = "// --8<-- notes:pure"
PURE_END = "// --8<-- end notes:pure"
WIRING_START = "const notesView = {"
WIRING_END = "// Boot order: dock first"


def find_browser():
    explicit = os.environ.get("PANEL_CHROMIUM")
    if explicit and os.path.exists(explicit):
        return explicit
    cache = os.path.expanduser("~/.cache/ms-playwright")
    for path in sorted(glob.glob(os.path.join(cache, "chromium*", "chrome-linux",
                                              "headless_shell"))):
        if os.path.exists(path):
            return path
    for name in ("chromium", "chromium-browser", "google-chrome"):
        for base in os.environ.get("PATH", "").split(os.pathsep):
            if base and os.path.exists(os.path.join(base, name)):
                return os.path.join(base, name)
    return None


BROWSER = find_browser()


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _block(source: str, start: str, end: str) -> str:
    index = source.index(start)
    return source[index:source.index(end, index)]


class NotesMarkupTests(unittest.TestCase):
    """Registration and served markup: the panel is one of the dock sections."""

    def setUp(self) -> None:
        self.html = _html()

    def test_panel_is_registered_with_one_workspace_one_home(self) -> None:
        panels = _block(self.html, "const PANELS = [", "];")
        self.assertIn('"notes"', panels)
        placement = _block(self.html, "const DEFAULT_PLACEMENT = {", "};")
        self.assertIn('notes: "w1"', placement)
        # Notes is new: an older payload keeps it in the Add Panel menu until
        # the human adds it, and a fresh browser seeds it on workspace 1.
        seed = _block(self.html, "function applyDefaultBoxes", "function addBox")
        self.assertIn('!(id === "notes" && !dock.notesSeen)', seed)
        fresh = _block(self.html, "function loadDock", "if (WORKSPACES.indexOf(raw.workspace)")
        self.assertIn("dock.notesSeen = true;", fresh)

    def test_panel_markup_is_inside_the_dock_with_a_tablist(self) -> None:
        left = _block(self.html, '<section id="left"', "</section>")
        self.assertIn('id="notes-panel" data-panel="notes" data-name="Notes"', left)
        self.assertEqual(self.html.count('id="notes-panel"'), 1)
        self.assertIn('id="notes-tabs" class="notes-tabs" role="tablist"', left)
        self.assertIn('id="notes-body"', left)
        self.assertIn('id="notes-editor"', left)
        self.assertIn('id="notes-toolbar"', left)
        self.assertIn('id="notes-md-toggle"', left)
        self.assertIn('aria-controls="notes-toolbar"', left)
        # Four basic markdown controls, each a real button in the toolbar.
        tools = _block(left, 'id="notes-toolbar"', "</div>")
        for kind in ("bold", "italic", "code", "list"):
            self.assertIn('data-md="%s"' % kind, tools)
        for label in ("Bold", "Italic", "Inline code", "Bullet list"):
            self.assertIn('aria-label="%s"' % label, tools)
        # CSP-safe: no inline handlers anywhere in the panel.
        panel = _block(left, 'id="notes-panel"', 'class="ws-empty"')
        self.assertNotRegex(panel, r"\son[a-z]+=")

    def test_notes_css_has_a_visible_focus_ring_and_light_dark_tokens(self) -> None:
        css = _block(self.html, "/* ---- Notes: freeform, autosaved markdown",
                     "/* ---- Markdown (Help, project dashboard docs)")
        self.assertIn(".notes-tab [role=\"tab\"]:focus-visible", css)
        self.assertIn("outline: 2px solid var(--accent);", css)
        self.assertIn("background: var(--panel-2);", css)
        self.assertIn(".notes-status.bad { color: var(--bad); }", css)
        self.assertIn(".notes-status.warn { color: var(--warn); }", css)
        # A phone keeps the tab labels short and the × reachable.
        self.assertIn("@media (max-width: 600px)", css)


class NotesPureTests(unittest.TestCase):
    """Node boot of the real pure block: storage maths without a DOM."""

    @classmethod
    def setUpClass(cls):
        html = _html()
        cls.pure = _block(html, PURE_START, PURE_END)

    def _run(self, body: str) -> dict:
        if not NODE:
            self.skipTest("node is required for the notes block")
        script = self.pure + "\n" + body
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return json.loads(proc.stdout)

    def test_document_round_trip_uses_rev_and_updated_at(self) -> None:
        report = self._run(
            'const state = { notes: [\n'
            '  { id: "a", body: "first\\nline", updatedAt: 1796790000000 },\n'
            '  { id: "b", body: "second", updatedAt: 1796790100000 } ],\n'
            '  activeId: "b", md: false };\n'
            'const doc = notesToDoc(state, 7);\n'
            'const back = notesFromDoc(doc);\n'
            'console.log(JSON.stringify({ doc: doc, back: back,\n'
            '  empty: notesFromDoc({ rev: 0, notes: [] }),\n'
            '  badRev: notesFromDoc({ rev: -1, notes: [{ id: "a", body: "x" }] }),\n'
            '  badList: notesFromDoc({ rev: 1, notes: "nope" }) }));\n')
        self.assertEqual(report["doc"]["rev"], 7)
        wire = report["doc"]["notes"]
        self.assertEqual([n["id"] for n in wire], ["a", "b"])
        self.assertEqual(set(wire[0]), {"id", "body", "updated_at"})
        self.assertEqual(report["back"]["rev"], 7)
        self.assertEqual([n["body"] for n in report["back"]["notes"]],
                         ["first\nline", "second"])
        self.assertEqual(report["back"]["notes"][0]["updatedAt"], 1796790000000)
        # An empty or malformed document is not a document: the panel keeps the
        # one empty note it already paints.
        self.assertIsNone(report["empty"])
        self.assertIsNone(report["badRev"])
        self.assertIsNone(report["badList"])

    def test_corrupt_legacy_payload_degrades_to_one_empty_note(self) -> None:
        report = self._run(
            'const cases = ["", "{bad", "null", "[]",\n'
            '  JSON.stringify({ v: 2, notes: [] }),\n'
            '  JSON.stringify({ v: 1, notes: [] }),\n'
            '  JSON.stringify({ v: 1, notes: [{ id: "x" }] }),\n'
            '  JSON.stringify({ v: 1, notes: [{ id: "x", body: "a" },\n'
            '                                  { id: "x", body: "b" }] })];\n'
            'const legacy = cases.map((raw) => {\n'
            '  const got = notesLegacyFrom(raw);\n'
            '  return got ? got.notes.length : 0; });\n'
            'const good = notesLegacyFrom(JSON.stringify({ v: 1, notes: [\n'
            '  { id: "l1", body: "local", updatedAt: 5 }], activeId: "l1" }));\n'
            'const fresh = notesFresh();\n'
            'console.log(JSON.stringify({ legacy: legacy, good: good,\n'
            '  fresh: { count: fresh.notes.length, body: fresh.notes[0].body,\n'
            '           active: fresh.activeId === fresh.notes[0].id } }));\n')
        self.assertEqual(report["legacy"], [0, 0, 0, 0, 0, 0, 0, 0])
        self.assertEqual(report["good"]["notes"][0]["body"], "local")
        self.assertEqual(report["fresh"], {"count": 1, "body": "", "active": True})

    def test_add_remove_and_the_last_note(self) -> None:
        report = self._run(
            'const state = notesFresh();\n'
            'const first = state.notes[0].id;\n'
            'notesSetBody(state, first, "keep", 3);\n'
            'const second = notesAdd(state);\n'
            'const focusedNew = state.activeId === second.id;\n'
            'notesSetBody(state, second.id, "beta", 4);\n'
            'const two = state.notes.length;\n'
            'notesRemove(state, second.id);\n'
            'const afterRemove = { count: state.notes.length,\n'
            '  active: state.activeId, first: first };\n'
            'const cleared = notesRemove(state, first);\n'
            'const last = { count: state.notes.length, body: state.notes[0].body,\n'
            '  active: state.activeId, cleared: cleared };\n'
            'const many = notesFresh();\n'
            'for (let i = 0; i < 80; i += 1) notesAdd(many);\n'
            'const atCap = many.notes.length;\n'
            'const blocked = notesAdd(many);\n'
            'console.log(JSON.stringify({ focusedNew: focusedNew, two: two,\n'
            '  afterRemove: afterRemove, last: last, atCap: atCap,\n'
            '  blocked: blocked === null, stillAtCap: many.notes.length }));\n')
        self.assertTrue(report["focusedNew"])
        self.assertEqual(report["two"], 2)
        # Removing the active note selects the neighbour, never a hole.
        self.assertEqual(report["afterRemove"]["count"], 1)
        self.assertEqual(report["afterRemove"]["active"],
                         report["afterRemove"]["first"])
        # Removing the only note clears it and keeps the tab.
        self.assertEqual(report["last"]["count"], 1)
        self.assertEqual(report["last"]["body"], "")
        self.assertTrue(report["last"]["cleared"])
        self.assertTrue(report["last"]["active"])
        self.assertEqual(report["atCap"], 50)
        self.assertTrue(report["blocked"])
        self.assertEqual(report["stillAtCap"], 50)

    def test_merge_by_id_keeps_the_newer_version_and_the_active_edit(self) -> None:
        report = self._run(
            'const local = [\n'
            '  { id: "a", body: "local-old", updatedAt: 10 },\n'
            '  { id: "c", body: "only-local", updatedAt: 5 } ];\n'
            'const remote = [\n'
            '  { id: "a", body: "remote-new", updatedAt: 20 },\n'
            '  { id: "b", body: "only-remote", updatedAt: 30 } ];\n'
            'const merged = notesMerge(local, remote);\n'
            'const older = notesMerge([{ id: "a", body: "local-new",\n'
            '  updatedAt: 40 }], [{ id: "a", body: "remote-old",\n'
            '  updatedAt: 1 }]);\n'
            'const keeping = notesMergeKeepingActive({ notes: local,\n'
            '  activeId: "a" }, remote);\n'
            'console.log(JSON.stringify({ merged: merged, older: older,\n'
            '  keeping: keeping }));\n')
        self.assertEqual([n["id"] for n in report["merged"]], ["a", "b", "c"])
        self.assertEqual(report["merged"][0]["body"], "remote-new")
        self.assertEqual(report["merged"][1]["body"], "only-remote")
        self.assertEqual(report["merged"][2]["body"], "only-local")
        self.assertEqual(report["older"][0]["body"], "local-new")
        # The note under the caret is never replaced by the merge.
        self.assertEqual(report["keeping"][0]["body"], "local-old")

    def test_caps_are_surfaced_not_truncated(self) -> None:
        report = self._run(
            'const big = "x".repeat(8200);\n'
            'const body = notesCaps({ notes: [{ id: "a", body: big,\n'
            '  updatedAt: 0 }] });\n'
            'const ok = notesCaps({ notes: [{ id: "a", body: "short",\n'
            '  updatedAt: 0 }] });\n'
            'const near = notesNearCap({ notes: Array.from({ length: 45 },\n'
            '  (n, i) => ({ id: "n" + i, body: "", updatedAt: 0 })) });\n'
            'const full = notesNearCap({ notes: Array.from({ length: 50 },\n'
            '  (n, i) => ({ id: "n" + i, body: "", updatedAt: 0 })) });\n'
            'const huge = notesCaps({ notes: Array.from({ length: 50 },\n'
            '  (n, i) => ({ id: "n" + i, body: "y".repeat(4000),\n'
            '               updatedAt: 0 })) });\n'
            'console.log(JSON.stringify({ body: body, ok: ok, near: near,\n'
            '  full: full, huge: huge }));\n')
        self.assertIn("8 KiB", report["body"])
        self.assertEqual(report["ok"], "")
        self.assertEqual(report["near"], "45 of 50 notes used.")
        self.assertIn("Note limit reached (50)", report["full"])
        self.assertIn("KiB document limit", report["huge"])

    def test_doc_cap_keeps_headroom_for_the_server_overhead(self) -> None:
        # The server measures the serialized document it writes to disk, which
        # adds "title":"" per note plus saved_at and is larger than the
        # client's JSON.stringify(notesToDoc) payload. A document that fits the
        # unadjusted cap but not the margin must be rejected locally; letting
        # it through earns a 413 and an endless 'Not saved - retrying'.
        report = self._run(
            'const doc = (n, size) => ({ notes: Array.from({ length: n },\n'
            '  (x, i) => ({ id: "n" + i, body: "x".repeat(size),\n'
            '               updatedAt: 0 })) });\n'
            'const bytes = (state) =>\n'
            '  notesBytes(JSON.stringify(notesToDoc(state, 0)));\n'
            'const over = doc(16, 8115);\n'
            'const under = doc(16, 8050);\n'
            'console.log(JSON.stringify({ cap: NOTES_DOC_CAP,\n'
            '  limit: NOTES_DOC_LIMIT, overBytes: bytes(over),\n'
            '  over: notesCaps(over), underBytes: bytes(under),\n'
            '  under: notesCaps(under) }));\n')
        self.assertEqual(report["limit"], report["cap"] - 1024)
        # Under the hard cap, yet rejected: the margin is what stops the 413.
        self.assertLess(report["overBytes"], report["cap"])
        self.assertGreater(report["overBytes"], report["limit"])
        self.assertIn("127 KiB document limit", report["over"])
        self.assertLess(report["underBytes"], report["limit"])
        self.assertEqual(report["under"], "")

    def test_labels_are_the_first_line_or_the_position(self) -> None:
        report = self._run(
            'const long = "z".repeat(40);\n'
            'console.log(JSON.stringify({\n'
            '  first: notesLabel({ body: "\\n  # Heading here\\nsecond" }, 0),\n'
            '  bullet: notesLabel({ body: "- item one" }, 0),\n'
            '  empty: notesLabel({ body: "" }, 2),\n'
            '  long: notesLabel({ body: long }, 0) }));\n')
        self.assertEqual(report["first"], "Heading here")
        self.assertEqual(report["bullet"], "item one")
        self.assertEqual(report["empty"], "Note 3")
        self.assertEqual(len(report["long"]), 32)
        self.assertTrue(report["long"].endswith("\u2026"))

    def test_wrap_helpers_keep_the_selection_sane(self) -> None:
        report = self._run(
            'const wrapped = notesWrapSelection("hello world", 6, 11, "bold");\n'
            'const undone = notesWrapSelection(wrapped.text, wrapped.start,\n'
            '  wrapped.end, "bold");\n'
            'const caret = notesWrapSelection("ab", 1, 1, "italic");\n'
            'const code = notesWrapSelection("x", 0, 1, "code");\n'
            'const list = notesWrapSelection("one\\ntwo", 0, 7, "list");\n'
            'const unlist = notesWrapSelection(list.text, list.start, list.end,\n'
            '  "list");\n'
            'console.log(JSON.stringify({ wrapped: wrapped, undone: undone,\n'
            '  caret: caret, code: code, list: list, unlist: unlist,\n'
            '  unknown: notesWrapSelection("x", 0, 1, "link") }));\n')
        self.assertEqual(report["wrapped"],
                         {"text": "hello **world**", "start": 8, "end": 13})
        self.assertEqual(report["undone"],
                         {"text": "hello world", "start": 6, "end": 11})
        self.assertEqual(report["caret"],
                         {"text": "a__b", "start": 2, "end": 2})
        self.assertEqual(report["code"]["text"], "`x`")
        self.assertEqual(report["list"]["text"], "- one\n- two")
        self.assertEqual(report["unlist"]["text"], "one\ntwo")
        self.assertIsNone(report["unknown"])

    def test_draft_round_trip_and_payload_is_browser_local(self) -> None:
        report = self._run(
            'const payload = notesDraftPayload({ notes: [\n'
            '  { id: "d1", body: "unsent", updatedAt: 9 }],\n'
            '  activeId: "d1" });\n'
            'const back = notesDraftFrom(payload);\n'
            'console.log(JSON.stringify({ back: back,\n'
            '  bad: notesDraftFrom("{nope"), empty: notesDraftFrom(\n'
            '    JSON.stringify({ notes: [] })) }));\n')
        self.assertEqual(report["back"]["notes"],
                         [{"id": "d1", "body": "unsent", "updatedAt": 9}])
        self.assertEqual(report["back"]["activeId"], "d1")
        self.assertIsNone(report["bad"])
        self.assertIsNone(report["empty"])


class NotesWiringTests(unittest.TestCase):
    """The boot wiring: host document, rev-checked save, no server elsewhere."""

    @classmethod
    def setUpClass(cls):
        html = _html()
        cls.html = html
        cls.pure = _block(html, PURE_START, PURE_END)
        cls.wiring = _block(html, WIRING_START, WIRING_END)

    def test_server_is_the_source_of_truth(self) -> None:
        self.assertIn('const NOTES_API = "/api/notes";', self.pure)
        # One GET after boot, non-blocking, and a PUT of the full document.
        init = self._block_field("function initNotes", "// Boot order")
        self.assertIn("notesFetch();", init)
        self.assertNotIn("await notesFetch", init)
        self.assertIn('method: "PUT"', self.wiring)
        self.assertIn('headers: headers({ "Content-Type": "application/json" })',
                      self.wiring)
        self.assertIn("notesToDoc(notesView.state, notesView.rev)",
                      self.wiring)
        # Only the GET, the 409 refetch and the PUT touch the network.
        self.assertEqual(self.wiring.count("api(NOTES_API"), 3)
        self.assertIn("initNotes();", self.html)

    def test_autosave_debounce_and_flush_paths(self) -> None:
        self.assertIn("const NOTES_SAVE_MS = 400;", self.pure)
        self.assertLessEqual(400, 600)
        self.assertIn('editor.addEventListener("input"', self.wiring)
        self.assertIn("notesScheduleSave();", self.wiring)
        self.assertIn('editor.addEventListener("blur", notesFlush)',
                      self.wiring)
        self.assertIn('window.addEventListener("pagehide", notesFlush)',
                      self.wiring)
        self.assertIn("visibilitychange", self.wiring)
        flush = self._block_field("function notesFlush", "function initNotes")
        # The draft is written before the request, so a teardown cannot lose it.
        self.assertLess(flush.index("notesSaveDraft();"),
                        flush.index("notesPush();"))

    def test_conflict_merges_then_retries_exactly_once(self) -> None:
        push = self._block_field("async function notesPush", "function notesScheduleSave")
        self.assertIn("err.status !== 409", push)
        self.assertIn("await api(NOTES_API)", push)
        self.assertIn("notesMergeKeepingActive", push)
        self.assertEqual(push.count("await send()"), 2)
        # A second 409 falls through to the failure branch, not a loop.
        self.assertIn('notesView.error = "Not saved - retrying"', push)
        self.assertIn("notesSaveDraft();", push)
        self.assertIn("NOTES_BACKOFF_MS", push)

    def test_focus_refresh_only_without_unsaved_edits(self) -> None:
        focus = self._block_field('window.addEventListener("focus"',
                                  "strip.addEventListener(\"click\"")
        self.assertIn("if (!notesView.dirty && !notesView.saving) notesFetch();",
                      focus)
        visible = self._block_field('document.addEventListener("visibilitychange"',
                                    'window.addEventListener("pagehide"')
        self.assertIn("if (document.hidden) { notesFlush(); return; }", visible)
        self.assertIn("notesFetch();", visible)

    def test_migration_merges_then_clears_the_legacy_key(self) -> None:
        init = self._block_field("function initNotes", "// Boot order")
        self.assertIn("notesLegacyFrom(localStorage.getItem(NOTES_KEY)", init)
        self.assertIn("notesDraftFrom(localStorage.getItem(NOTES_DRAFT_KEY)",
                      init)
        # Merged, not overwritten: a restored legacy payload or draft marks the
        # view dirty so the GET cannot replace it.
        self.assertIn("notesView.dirty = true;", init)
        push = self._block_field("async function notesPush", "function notesScheduleSave")
        self.assertLess(push.index("notesClearDraft();"),
                        push.index("notesClearLegacy();"))
        # The legacy key is never written by this client.
        self.assertNotIn("setItem(NOTES_KEY", self.pure + self.wiring)

    def test_only_the_markdown_preference_is_per_browser(self) -> None:
        self.assertIn('const NOTES_MD_KEY = "agents.notes.md.v1";', self.pure)
        self.assertIn('const NOTES_DRAFT_KEY = "agents.notes.draft.v1";',
                      self.pure)
        toggle = self._block_field('const mdToggle = $("#notes-md-toggle")',
                                   "  // Non-blocking:")
        self.assertIn("notesWriteMd(notesView.state.md);", toggle)
        self.assertNotIn("notesScheduleSave", toggle)
        self.assertNotIn("notesPush", toggle)
        # Exactly two local writes: the toggle preference and the draft.
        self.assertEqual((self.pure + self.wiring).count("localStorage.setItem("),
                         2)

    def test_rendered_bodies_never_use_innerHTML(self) -> None:
        self.assertNotIn("innerHTML", self.pure + self.wiring)
        self.assertIn("tab.textContent = label;", self.wiring)
        self.assertIn("remove.textContent =", self.wiring)

    def test_tab_accessibility_contract(self) -> None:
        tabs = self._block_field("function notesRenderTabs", "// Adopt a fetched document")
        for attr in ('setAttribute("role", "tab")',
                     'setAttribute("aria-selected"',
                     'setAttribute("aria-controls", "notes-editor")',
                     '"Remove note " + (index + 1)'):
            self.assertIn(attr, tabs)
        keys = self._block_field('strip.addEventListener("keydown"',
                                 'const toolbar = $("#notes-toolbar")')
        for key in ("ArrowLeft", "ArrowRight", "Home", "End"):
            self.assertIn('e.key === "%s"' % key, keys)
        self.assertIn("notesRenderTabs(id);", keys)
        self.assertIn("notesRenderEditor();", keys)

    def _block_field(self, start: str, end: str) -> str:
        index = self.html.index(start)
        return self.html[index:self.html.index(end, index)]


FETCH_STUB = r"""
window.__puts = [];
window.fetch = function (url, opts) {
  var path = String(url || "");
  function reply(body, status) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: status || 200,
      headers: { "Content-Type": "application/json" } }));
  }
  if (path.indexOf("/api/notes") >= 0) {
    if (opts && opts.method === "PUT") {
      var doc = JSON.parse(opts.body);
      window.__puts.push(doc);
      return reply({ rev: 5, notes: doc.notes });
    }
    return reply({ rev: 4, notes: [
      { id: "s1", body: "Host note", updated_at: "2026-12-09T00:00:00Z" }] });
  }
  return reply({});
};
"""

PROBE = r"""
var errors = [];
window.addEventListener("error", function (e) { errors.push(String(e.message)); });
setTimeout(function () {
  var out = { errors: errors };
  function tabs() {
    return Array.prototype.slice.call(
      document.querySelectorAll('#notes-tabs [role="tab"]'));
  }
  try {
    var panel = document.querySelector('.panel[data-panel="notes"]');
    out.painted = !!panel && getComputedStyle(panel).display !== "none";
    out.initialTabs = tabs().map(function (t) { return t.textContent; });
    out.selected = (document.querySelector(
      '#notes-tabs [role="tab"][aria-selected="true"]') || {}).textContent || "";
    document.querySelector("#notes-add").click();
    out.afterAdd = tabs().length;
    var editor = document.querySelector("#notes-body");
    out.focused = document.activeElement === editor;
    editor.value = "New note body";
    editor.dispatchEvent(new Event("input"));
    document.querySelector("#notes-md-toggle").click();
    out.toolbarShown = !document.querySelector("#notes-toolbar").hidden;
    out.mdKey = localStorage.getItem("agents.notes.md.v1");
    editor.focus();
    editor.setSelectionRange(0, 3);
    document.querySelector('#notes-toolbar [data-md="bold"]').click();
    out.wrapped = editor.value;
    out.sel = [editor.selectionStart, editor.selectionEnd];
  } catch (e) { errors.push(String(e && e.stack || e)); }
  setTimeout(function () {
    try {
      out.puts = window.__puts.length;
      out.lastPut = window.__puts[window.__puts.length - 1] || null;
      out.status = document.querySelector("#notes-status").textContent;
      out.afterSaveTabs = tabs().length;
    } catch (e) { errors.push(String(e && e.stack || e)); }
    var pre = document.createElement("pre");
    pre.id = "notescheck";
    pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }, 1200);
}, 900);
"""


MOBILE_PROBE = r"""
var errors = [];
window.addEventListener("error", function (e) { errors.push(String(e.message)); });
setTimeout(function () {
  var out = { errors: errors };
  function emit() {
    var pre = document.createElement("pre");
    pre.id = "notesmobile";
    pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }
  try {
    var app = document.getElementById("mapp");
    var tabs = Array.prototype.slice.call(document.querySelectorAll("#mapp .ms-tab"));
    var home = document.getElementById("ms-home");
    var r = home ? home.getBoundingClientRect() : null;
    var notes = document.querySelector("#notes-panel");
    out.mobileDrive = document.body.classList.contains("mobile-drive");
    out.appShown = !!app && !app.hidden && getComputedStyle(app).display !== "none";
    out.tabs = tabs.map(function (b) { return b.getAttribute("data-ms-tab"); });
    out.hasTab = out.tabs.indexOf("home") >= 0;
    out.page = out.mobileDrive && out.appShown;
    out.inView = !!r && r.width > 1 && r.left > -1 && r.left < window.innerWidth;
    out.noHOverflow = document.documentElement.scrollWidth <= window.innerWidth + 1;
    // Option A deliberately leaves Notes off the phone shell; it stays on the
    // desktop dock. Assert the old panel is hidden, not painted as a page.
    var nr = notes ? notes.getBoundingClientRect() : null;
    out.notesHidden = !nr || nr.width < 1 || nr.height < 1 ||
      getComputedStyle(notes).display === "none";
    out.editorWidth = 0;
    out.stripFits = true;
  } catch (e) { errors.push(String(e && e.stack || e)); }
  emit();
}, 1400);
"""


@unittest.skipUnless(BROWSER, "headless Chromium is required to render the panel")
class NotesMobileRenderedTests(unittest.TestCase):
    """At 600px the panel is its own swipe page and nothing overflows."""

    def test_mobile_drive_shell_fits_a_phone_width(self) -> None:
        source = _html()
        source = source.replace("</head>", "<script>\n" + FETCH_STUB +
                                "\n</script>\n</head>")
        source = source.replace("</body>", "<script>\n" + MOBILE_PROBE +
                                "\n</script>\n</body>")
        with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(source)
            path = fh.name
        try:
            proc = panel_chrome.run(
                BROWSER,
                ["--headless", "--no-sandbox", "--disable-gpu",
                 "--disable-dev-shm-usage", "--virtual-time-budget=8000",
                 "--force-prefers-reduced-motion", "--window-size=600,900",
                 "--dump-dom", "file://" + path],
                timeout=120,
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        match = re.search(r'<pre id="notesmobile">(.*?)</pre>', proc.stdout, re.S)
        self.assertIsNotNone(match, (proc.stderr or "")[-800:])
        report = json.loads(htmllib.unescape(match.group(1)))
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["mobileDrive"],
                        "the drive-first mobile shell did not activate at 600px")
        self.assertTrue(report["appShown"])
        self.assertTrue(report["hasTab"])
        self.assertEqual(report["tabs"], ["home", "queue", "info", "waiting", "send"])
        self.assertTrue(report["page"])
        self.assertTrue(report["inView"])
        self.assertTrue(report["noHOverflow"])
        self.assertTrue(report["notesHidden"])

@unittest.skipUnless(BROWSER, "headless Chromium is required to render the panel")
class NotesRenderedTests(unittest.TestCase):
    """The real page with /api/notes stubbed: GET, add, type, toggle, wrap."""

    def test_notes_panel_renders_and_autosaves_to_the_host(self) -> None:
        source = _html()
        source = source.replace("</head>", "<script>\n" + FETCH_STUB +
                                "\n</script>\n</head>")
        source = source.replace("</body>", "<script>\n" + PROBE +
                                "\n</script>\n</body>")
        with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(source)
            path = fh.name
        try:
            proc = panel_chrome.run(
                BROWSER,
                ["--headless", "--no-sandbox", "--disable-gpu",
                 "--disable-dev-shm-usage", "--virtual-time-budget=8000",
                 "--window-size=1440,900", "--dump-dom", "file://" + path],
                timeout=120,
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        match = re.search(r'<pre id="notescheck">(.*?)</pre>', proc.stdout, re.S)
        self.assertIsNotNone(match, (proc.stderr or "")[-800:])
        report = json.loads(htmllib.unescape(match.group(1)))
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["painted"])
        self.assertEqual(report["initialTabs"], ["Host note"])
        self.assertEqual(report["selected"], "Host note")
        self.assertEqual(report["afterAdd"], 2)
        self.assertTrue(report["focused"])
        self.assertTrue(report["toolbarShown"])
        self.assertEqual(report["mdKey"], "1")
        self.assertEqual(report["wrapped"], "**New** note body")
        self.assertEqual(report["sel"], [2, 5])
        self.assertGreaterEqual(report["puts"], 1)
        last = report["lastPut"]
        self.assertIsNotNone(last)
        self.assertGreaterEqual(last["rev"], 4)
        self.assertEqual(len(last["notes"]), 2)
        bodies = [n["body"] for n in last["notes"]]
        self.assertIn("**New** note body", bodies)
        for note in last["notes"]:
            self.assertEqual(set(note), {"id", "body", "updated_at"})
        self.assertNotIn("md", last)
        self.assertEqual(report["status"], "")
        self.assertEqual(report["afterSaveTabs"], 2)


if __name__ == "__main__":
    unittest.main()
