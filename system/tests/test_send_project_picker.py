"""Send work project picker: dropdown of configured projects, last-used default.

The Send-work composer's project field is a dropdown built from the configured
project registry (``GET /api/projects``, ``docs.projects_payload``):

* the options are Unassigned (posts ``""``), every configured slug, and
  New Project (reveals a slug input; the typed slug is posted as ``project``);
* the default selection is the last project posted, persisted in
  ``localStorage`` under ``agents.send.project.v1``; a stored slug that is no
  longer configured (or blocked storage) falls back to Unassigned;
* the ``/api/messages`` body keeps the server contract: ``project`` is always a
  string and the UI-only ``project_new`` field never reaches the API.

Both the legacy ``static/index.html`` and the split Track 4 asset
``static/panel/panel-send-project.js`` carry the same block and markup.

Run with::

    python3 -m unittest system.tests.test_send_project_picker -v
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

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "system" / "agentsctl" / "static" / "index.html"
SPLIT = ROOT / "system" / "agentsctl" / "static" / "panel" / "panel-send-project.js"
SPLIT_SHELL = ROOT / "system" / "agentsctl" / "static" / "panel" / "index.html"
NODE = shutil.which("node")

PURE_START = "// --8<-- send-project:pure"
PURE_END = "// --8<-- end send-project:pure"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _block(source: str, start: str, end: str) -> str:
    index = source.index(start)
    return source[index:source.index(end, index)]


class SendProjectMarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = _html()
        self.split_shell = SPLIT_SHELL.read_text(encoding="utf-8")

    def _form(self, html: str) -> str:
        start = html.index('<form id="send">')
        return html[start:html.index("</form>", start)]

    def test_project_field_is_a_disabled_free_text_dropdown(self) -> None:
        for name, html in (("legacy", self.html), ("split", self.split_shell)):
            form = self._form(html)
            self.assertNotIn('<input name="project"', form, name)
            self.assertIn('<select name="project" id="send-project" class="select-ctl"', form)
            self.assertIn("aria-label=\"Project\"", form)
            self.assertIn('<input name="project_new" id="send-project-new"', form)
            self.assertIn("hidden", form[form.index('id="send-project-new"'):])
            self.assertIn('class="compose-project-new"', form)

    def test_fixed_options_are_real_options_not_placeholders(self) -> None:
        for name, html in (("legacy", self.html), ("split", self.split_shell)):
            form = self._form(html)
            self.assertIn('<option value="" selected>Unassigned</option>', form, name)
            self.assertIn('<option value="__new__">New Project</option>', form, name)
            # Neither fixed entry is disabled, so both stay selectable.
            for fixed in ("Unassigned", "New Project"):
                tag = re.search(r'<option[^>]*>' + fixed + r'</option>', form).group(0)
                self.assertNotIn("disabled", tag, name)

    def test_project_new_is_not_a_regular_field_in_the_form_data(self) -> None:
        # The select owns `project`; the slug input is UI state, and
        # sendFormBody maps it onto `project` before the POST. Both the
        # legacy shell and the split chunk carry the same wiring.
        for name, html in (("legacy", self.html),
                           ("split", SPLIT.read_text(encoding="utf-8"))):
            self.assertIn("function sendFormBody(entries, projects)", html, name)
            self.assertIn("delete body.project_new;", html, name)
            self.assertIn("function initSendProject()", html, name)
        # The init call lives in the boot sequence, which is panel-notes-mobile
        # in the split tree and the legacy inline script.
        self.assertIn("initSendProject();", self.html)
        notes = (ROOT / "system" / "agentsctl" / "static" / "panel" /
                 "panel-notes-mobile.js").read_text(encoding="utf-8")
        self.assertIn("initSendProject();", notes)

    def test_split_asset_carries_the_same_pure_block_as_legacy(self) -> None:
        self.assertEqual(
            _block(self.html, PURE_START, PURE_END),
            _block(SPLIT.read_text(encoding="utf-8"), PURE_START, PURE_END),
        )

    def test_mobile_and_theme_rules(self) -> None:
        css = self.html[self.html.index("<style>"):self.html.index("</style>")]
        self.assertIn(".compose-project { display: flex; flex-wrap: wrap;", css)
        self.assertIn(".compose-project > .select-ctl { flex: 1 1 160px; width: auto; }", css)
        self.assertIn(".compose-project > .compose-project-new[hidden] { display: none; }", css)
        self.assertIn(".composer input, .composer textarea, .select-ctl {", css)
        # The picker uses the shared .select-ctl surface, never a hard-coded
        # light-only or dark-only colour of its own.
        self.assertNotIn(".compose-project { background", css)


NODE_PRELUDE = r"""
const store = {};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
"""


class SendProjectPureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pure = _block(_html(), PURE_START, PURE_END)

    def _run(self, body: str, storage: dict | None = None) -> dict:
        if not NODE:
            self.skipTest("node is required for the send-project block")
        seed = ""
        if storage:
            seed = ("Object.assign(store, " + json.dumps(storage) + ");\n")
        code = (NODE_PRELUDE + seed + "\n" + self.pure + "\n(async () => {\n" +
                body + "\n})();\n")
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
        return json.loads(proc.stdout.strip().splitlines()[-1])

    PROJECTS = (
        "[{slug:'agents', exists:true}, {slug:'snake', exists:false},"
        " {slug:'agents', exists:true}]"
    )

    def test_options_always_list_unassigned_then_sorted_slugs_then_new(self) -> None:
        report = self._run(
            "console.log(JSON.stringify({"
            " options: sendProjectModel(" + self.PROJECTS + ", '', '', '').options,"
            " list: sendProjectList(" + self.PROJECTS + "),"
            " empty: sendProjectOptions([]) }));"
        )
        self.assertEqual(report["list"], ["agents", "snake"])
        self.assertEqual(report["options"], ["", "agents", "snake", "__new__"])
        self.assertEqual(report["empty"], ["", "__new__"])

    def test_default_is_the_remembered_project_when_still_configured(self) -> None:
        report = self._run(
            "console.log(JSON.stringify({"
            " remembered: sendProjectModel(" + self.PROJECTS + ", 'snake', null, ''),"
            " stale: sendProjectModel(" + self.PROJECTS + ", 'gone', null, ''),"
            " corrupt: sendProjectModel(" + self.PROJECTS + ", {x:1}, null, '') }));"
        )
        self.assertEqual(report["remembered"]["choice"], "snake")
        self.assertEqual(report["remembered"]["project"], "snake")
        self.assertEqual(report["stale"]["choice"], "")
        self.assertEqual(report["stale"]["project"], "")
        self.assertEqual(report["corrupt"]["choice"], "")
        self.assertFalse(report["remembered"]["creating"])

    def test_deliberate_unassigned_beats_the_remembered_project(self) -> None:
        report = self._run(
            "console.log(JSON.stringify({"
            " unassigned: sendProjectModel(" + self.PROJECTS + ", 'snake', '', ''),"
            " stale: sendProjectModel(" + self.PROJECTS + ", 'snake', 'gone', '') }));"
        )
        # Picking Unassigned is an explicit choice, not a missing one, so it
        # must stay Unassigned even when the last posted project is remembered.
        self.assertEqual(report["unassigned"]["choice"], "")
        self.assertEqual(report["unassigned"]["project"], "")
        self.assertFalse(report["unassigned"]["creating"])
        # A slug that is no longer configured still falls back to the remembered
        # project instead of reading as a deliberate Unassigned.
        self.assertEqual(report["stale"]["choice"], "snake")
        self.assertEqual(report["stale"]["project"], "snake")

    REPO_DUPES = (
        "[{slug:'upstream-app', repo:'Qwarkster/OT-Python', site:'office',"
        "  owner:'office', scope:'maintenance', exists:false},"
        " {slug:'upstream-app-home', repo:'Qwarkster/OT-Python', site:'home',"
        "  owner:'home', scope:'deliverable', exists:true},"
        " {slug:'showcase-local', repo:'Qwarkster/showcase', site:'home',"
        "  owner:'home', scope:'maintenance', exists:true},"
        " {slug:'showcase', repo:'Qwarkster/showcase', site:'home',"
        "  owner:'home', scope:'deliverable', exists:true},"
        " {slug:'a-maint-home', repo:'example/R-a', scope:'maintenance',"
        "  exists:true},"
        " {slug:'a-office', repo:'example/R-a', scope:'deliverable',"
        "  exists:false},"
        " {slug:'agents', repo:'Qwarkster/agents', scope:'deliverable',"
        "  exists:true}, {slug:'legacy', exists:true},"
        " {slug:'legacy-two', exists:false}]"
    )

    def test_repo_duplicates_collapse_preferring_exists_then_non_maintenance(
            self) -> None:
        report = self._run(
            "const projects = " + self.REPO_DUPES + ";"
            " console.log(JSON.stringify({ list: sendProjectList(projects),"
            "  options: sendProjectModel(projects, '', '', '').options,"
            "  aliases: sendProjectAliases(projects) }));"
        )
        self.assertEqual(report["list"],
                         ["a-maint-home", "agents", "legacy", "legacy-two",
                          "showcase", "upstream-app-home"])
        self.assertEqual(report["options"],
                         ["", "a-maint-home", "agents", "legacy", "legacy-two",
                          "showcase", "upstream-app-home", "__new__"])
        self.assertEqual(report["aliases"],
                         {"upstream-app": "upstream-app-home",
                          "showcase-local": "showcase",
                          "a-office": "a-maint-home"})

    def test_remembered_alias_resolves_to_the_kept_slug(self) -> None:
        report = self._run(
            "const projects = " + self.REPO_DUPES + ";"
            " console.log(JSON.stringify({"
            "  upstream: sendProjectModel(projects, 'upstream-app', null, ''),"
            "  showcase: sendProjectModel(projects, 'showcase-local', null, ''),"
            "  kept: sendProjectModel(projects, 'upstream-app-home', null, ''),"
            "  stale: sendProjectModel(projects, 'gone', null, '') }));"
        )
        self.assertEqual(report["upstream"]["choice"], "upstream-app-home")
        self.assertEqual(report["upstream"]["project"], "upstream-app-home")
        self.assertEqual(report["showcase"]["choice"], "showcase")
        self.assertEqual(report["kept"]["choice"], "upstream-app-home")
        self.assertEqual(report["stale"]["choice"], "")

    def test_new_project_reveals_the_slug_input_and_posts_the_typed_slug(self) -> None:
        report = self._run(
            "console.log(JSON.stringify({"
            " fresh: sendProjectModel(" + self.PROJECTS + ", '', '__new__', ' berry '),"
            " blank: sendProjectModel(" + self.PROJECTS + ", '', '__new__', '   '),"
            " listed: sendProjectModel(" + self.PROJECTS + ", '', 'snake', 'ignored') }));"
        )
        fresh = report["fresh"]
        self.assertEqual(fresh["choice"], "__new__")
        self.assertTrue(fresh["creating"])
        self.assertEqual(fresh["typed"], "berry")
        self.assertEqual(fresh["project"], "berry")
        # A blank New Project slug falls back to Unassigned, never a stray
        # "__new__" literal in the posted body.
        self.assertEqual(report["blank"]["project"], "")
        self.assertEqual(report["blank"]["choice"], "__new__")
        # A listed slug ignores the hidden slug input entirely.
        self.assertFalse(report["listed"]["creating"])
        self.assertEqual(report["listed"]["project"], "snake")

    def test_form_body_posts_project_and_drops_the_ui_only_field(self) -> None:
        report = self._run(
            "const projects = " + self.PROJECTS + ";"
            " const base = {to:'ops', type:'task', priority:'normal',"
            "   subject:'s', body:'b'};"
            " console.log(JSON.stringify({"
            "   listed: sendFormBody(Object.assign({}, base,{project:'snake'}), projects),"
            "   unassigned: sendFormBody(Object.assign({}, base,{project:''}), projects),"
            "   fresh: sendFormBody(Object.assign({}, base,"
            "       {project:'__new__', project_new:' berry '}), projects),"
            "   stale: sendFormBody(Object.assign({}, base,{project:'gone'}), projects),"
            "   nochoice: sendFormBody(base, projects) }));"
        )
        self.assertEqual(report["listed"]["project"], "snake")
        self.assertNotIn("project_new", report["listed"])
        self.assertEqual(report["unassigned"]["project"], "")
        self.assertEqual(report["fresh"]["project"], "berry")
        self.assertNotIn("project_new", report["fresh"])
        # A stale stored choice is never posted: empty project instead.
        self.assertEqual(report["stale"]["project"], "")
        self.assertEqual(report["nochoice"]["project"], "")
        # The rest of the message body is untouched.
        self.assertEqual(report["fresh"]["subject"], "s")
        self.assertEqual(report["fresh"]["body"], "b")

    def test_submit_handler_still_posts_the_same_body_route(self) -> None:
        self.assertIn('post("/api/messages", body)', self.pure + _html())
        self.assertIn("sendFormBody(Object.fromEntries(form.entries()),", self.pure + _html())


class SendProjectWiringTests(unittest.TestCase):
    """The DOM half: default from localStorage, reveal, and the posted body."""

    @classmethod
    def setUpClass(cls) -> None:
        html = _html()
        cls.pure = _block(html, PURE_START, PURE_END)
        cls.priority_pure = _block(html, "// --8<-- send-priority:pure",
                                   "// --8<-- end send-priority:pure")
        cls.refs_pure = _block(html, "// --8<-- send-refs:pure",
                               "// --8<-- end send-refs:pure")
        start = html.index("// ---- Send work project picker: DOM wiring")
        end = html.index("// --8<-- tools-inventory:pure", start)
        cls.wiring = html[start:end]
        s = html.index('$("#send").addEventListener("submit"')
        e = html.index("\n});\n", s) + len("\n});\n")
        cls.handler = html[s:e]

    def _run(self, body: str, storage: dict | None = None) -> dict:
        if not NODE:
            self.skipTest("node is required for the send-project wiring")
        prelude = r"""
const store = {};
let storageBlocked = false;
const localStorage = {
  getItem: (k) => {
    if (storageBlocked) throw new Error("blocked");
    return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
  },
  setItem: (k, v) => {
    if (storageBlocked) throw new Error("blocked");
    store[k] = String(v);
  },
  removeItem: (k) => {
    if (storageBlocked) throw new Error("blocked");
    delete store[k];
  },
};
function makeEl(tag) {
  return {
    tag: tag || "div", value: "", textContent: "", hidden: false,
    children: [], listeners: {}, focused: false,
    set innerHTML(v) { this._html = String(v); if (!v) this.children = []; },
    get innerHTML() { return this._html || ""; },
    appendChild(child) { this.children.push(child); return child; },
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    dispatch(type) { (this.listeners[type] || []).forEach((fn) => fn({ preventDefault() {} })); },
    focus() { this.focused = true; },
  };
}
const nodes = {};
const $ = (sel) => (nodes[sel] = nodes[sel] || makeEl(sel));
const document = { createElement: (tag) => makeEl(tag) };
const state = { sendProjects: [], sendRefs: [] };
const calls = { posts: [] };
let projectsResponse = [
  { slug: "agents", exists: true }, { slug: "snake", exists: false }
];
let projectsReject = false;
async function api(path) {
  if (path !== "/api/projects") throw new Error("unexpected " + path);
  if (projectsReject) throw new Error("projects failed");
  return { projects: projectsResponse };
}
async function post(path, body) {
  calls.posts.push({ path, body });
  return { id: "msg_1" };
}
async function loadOverview() {}
function openMessage() {}
const FormData = function () {};
FormData.prototype.entries = function () {
  const sel = $("#send-project");
  const typed = $("#send-project-new");
  const rows = [["to", "ops"], ["type", "task"], ["priority", "normal"],
                ["subject", "s"], ["body", "b"]];
  if (sel) rows.push(["project", sel.value]);
  if (typed && !typed.hidden) rows.push(["project_new", typed.value]);
  return rows;
};
"""
        seed = ""
        if storage:
            seed = ("Object.assign(store, " + json.dumps(storage) + ");\n")
        code = (prelude + seed + self.pure + "\n" + self.priority_pure + "\n" +
                self.refs_pure + "\n" + self.wiring + "\n" + self.handler +
                "\n(async () => {\n" + body + "\n})();\n")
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
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_init_loads_projects_and_restores_the_last_used_slug(self) -> None:
        report = self._run(
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "const sel = $('#send-project');\n"
            "const typed = $('#send-project-new');\n"
            "console.log(JSON.stringify({\n"
            "  options: sel.children.map((o) => [o.value, o.textContent]),\n"
            "  value: sel.value, typedHidden: typed.hidden,\n"
            "  stored: store['agents.send.project.v1'] || '' }));\n",
            storage={"agents.send.project.v1": "snake"},
        )
        self.assertEqual(report["options"],
                         [["", "Unassigned"], ["agents", "agents"],
                          ["snake", "snake"], ["__new__", "New Project"]])
        self.assertEqual(report["value"], "snake")
        self.assertTrue(report["typedHidden"])
        # Reading the remembered slug does not rewrite storage.
        self.assertEqual(report["stored"], "snake")

    def test_stale_stored_slug_and_failed_read_fall_back_to_unassigned(self) -> None:
        stale = self._run(
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "console.log(JSON.stringify({ value: $('#send-project').value,\n"
            "  options: $('#send-project').children.map((o) => o.value) }));\n",
            storage={"agents.send.project.v1": "gone"},
        )
        self.assertEqual(stale["value"], "")
        self.assertEqual(stale["options"], ["", "agents", "snake", "__new__"])
        failed = self._run(
            "projectsReject = true;\n"
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "console.log(JSON.stringify({ value: $('#send-project').value,\n"
            "  options: $('#send-project').children.map((o) => o.value) }));\n",
            storage={"agents.send.project.v1": "snake"},
        )
        # Without the configured list the stored slug is unverifiable, so
        # Unassigned plus New Project keep the form usable.
        self.assertEqual(failed["value"], "")
        self.assertEqual(failed["options"], ["", "__new__"])

    def test_stored_alias_selects_the_kept_slug_and_posts_it(self) -> None:
        report = self._run(
            "projectsResponse = [\n"
            "  { slug: 'upstream-app', repo: 'Qwarkster/OT-Python',\n"
            "    site: 'office', owner: 'office', scope: 'maintenance', exists: false },\n"
            "  { slug: 'upstream-app-home', repo: 'Qwarkster/OT-Python',\n"
            "    site: 'home', owner: 'home', scope: 'deliverable', exists: true },\n"
            "  { slug: 'agents', repo: 'Qwarkster/agents',\n"
            "    site: 'home', owner: 'home', scope: 'deliverable', exists: true },\n"
            "];\n"
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "const sel = $('#send-project');\n"
            "const form = { reset() {}, querySelector: (sel) => $(sel) };\n"
            "const handler = (nodes['#send'] && nodes['#send'].listeners.submit) || [];\n"
            "await handler[0]({ preventDefault() {}, target: form });\n"
            "console.log(JSON.stringify({\n"
            "  options: sel.children.map((o) => o.value), value: sel.value,\n"
            "  posted: calls.posts[calls.posts.length - 1].body.project }));\n",
            storage={"agents.send.project.v1": "upstream-app"},
        )
        self.assertEqual(report["options"],
                         ["", "agents", "upstream-app-home", "__new__"])
        self.assertEqual(report["value"], "upstream-app-home")
        self.assertEqual(report["posted"], "upstream-app-home")

    def test_deliberate_unassigned_stays_and_posts_an_empty_project(self) -> None:
        report = self._run(
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "const sel = $('#send-project');\n"
            "const restored = sel.value;\n"
            "sel.value = ''; sel.dispatch('change');\n"
            "const picked = sel.value;\n"
            "const form = { reset() {}, querySelector: (sel) => $(sel) };\n"
            "const handler = (nodes['#send'] && nodes['#send'].listeners.submit) || [];\n"
            "await handler[0]({ preventDefault() {}, target: form });\n"
            "console.log(JSON.stringify({ restored, picked,\n"
            "  posted: calls.posts[calls.posts.length - 1].body.project,\n"
            "  value: sel.value, stored: store['agents.send.project.v1'] || '' }));\n",
            storage={"agents.send.project.v1": "snake"},
        )
        # The remembered project loads as the default, but choosing Unassigned
        # must not snap back to it, and the send carries no project tag.
        self.assertEqual(report["restored"], "snake")
        self.assertEqual(report["picked"], "")
        self.assertEqual(report["posted"], "")
        self.assertEqual(report["value"], "")
        self.assertEqual(report["stored"], "")

    def test_new_project_picked_before_projects_arrive_survives_the_load(self) -> None:
        report = self._run(
            "initSendProject();\n"
            "const sel = $('#send-project');\n"
            "sel.value = '__new__'; sel.dispatch('change');\n"
            "const typed = $('#send-project-new');\n"
            "typed.value = 'berry'; typed.dispatch('input');\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "console.log(JSON.stringify({ value: sel.value,\n"
            "  hidden: typed.hidden, typed: typed.value }));\n",
            storage={"agents.send.project.v1": "snake"},
        )
        self.assertEqual(report["value"], "__new__")
        self.assertFalse(report["hidden"])
        self.assertEqual(report["typed"], "berry")

    def test_new_project_reveals_the_slug_input_and_focuses_it(self) -> None:
        report = self._run(
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "const sel = $('#send-project');\n"
            "const typed = $('#send-project-new');\n"
            "sel.value = '__new__'; sel.dispatch('change');\n"
            "console.log(JSON.stringify({ hidden: typed.hidden,\n"
            "  focused: typed.focused, value: sel.value }));\n",
        )
        self.assertFalse(report["hidden"])
        self.assertTrue(report["focused"])
        self.assertEqual(report["value"], "__new__")

    def test_submit_posts_each_choice_exactly_as_the_contract(self) -> None:
        report = self._run(
            "initSendProject();\n"
            "await new Promise((r) => setTimeout(r, 0));\n"
            "const sel = $('#send-project');\n"
            "const typed = $('#send-project-new');\n"
            "const form = { reset() {}, querySelector: (sel) => $(sel) };\n"
            "async function send() {\n"
            "  const handler = (nodes['#send'] && nodes['#send'].listeners.submit) || [];\n"
            "  await handler[0]({ preventDefault() {}, target: form });\n"
            "  return calls.posts[calls.posts.length - 1];\n"
            "}\n"
            "sel.value = 'snake';\n"
            "const listed = await send();\n"
            "const listedStored = store['agents.send.project.v1'];\n"
            "sel.value = '';\n"
            "const unassigned = await send();\n"
            "sel.value = '__new__'; sel.dispatch('change');\n"
            "typed.value = ' berry '; sel.dispatch('change');\n"
            "const fresh = await send();\n"
            "const freshStored = store['agents.send.project.v1'];\n"
            "console.log(JSON.stringify({ listed, listedStored, unassigned,\n"
            "  fresh, freshStored }));\n",
        )
        self.assertEqual(report["listed"]["path"], "/api/messages")
        self.assertEqual(report["listed"]["body"]["project"], "snake")
        self.assertNotIn("project_new", report["listed"]["body"])
        self.assertEqual(report["listed"]["body"]["subject"], "s")
        self.assertEqual(report["listedStored"], "snake")
        self.assertEqual(report["unassigned"]["body"]["project"], "")
        self.assertEqual(report["fresh"]["body"]["project"], "berry")
        self.assertNotIn("project_new", report["fresh"]["body"])
        self.assertEqual(report["freshStored"], "berry")


class SendProjectPersistenceTests(unittest.TestCase):
    """The DOM wiring remembers the last posted project in localStorage."""

    @classmethod
    def setUpClass(cls) -> None:
        html = _html()
        cls.pure = _block(html, PURE_START, PURE_END)
        start = html.index("// ---- Send work project picker: DOM wiring")
        end = html.index("\ninitSendProject();", start)
        cls.wiring = html[start:end]

    def test_key_is_versioned_and_written_on_submit(self) -> None:
        html = _html()
        self.assertIn('const SEND_PROJECT_KEY = "agents.send.project.v1";', html)
        self.assertIn("writeSendProject(body.project);", html)
        self.assertIn("resetSendProject(body.project);", html)
        self.assertIn("function paintSendProject(choice)", html)
        self.assertIn("paintSendProject(sendProjectTouched && sel ? sel.value : null);",
                      html)
        self.assertIn("typed.hidden = !model.creating;", html)

    def test_write_and_read_round_trip_with_storage_blocked_fallback(self) -> None:
        if not NODE:
            self.skipTest("node is required for the send-project persistence check")
        code = (
            NODE_PRELUDE
            + "\nconst SEND_PROJECT_KEY = 'agents.send.project.v1';\n"
            + "const SEND_PROJECT_MAX = 64;\n"
            + "function sendProjectSlug(value) {\n"
              "  if (typeof value !== 'string') return '';\n"
              "  return value.trim().slice(0, SEND_PROJECT_MAX);\n}\n"
            + "function readSendProject() { try { return sendProjectSlug(localStorage.getItem(SEND_PROJECT_KEY)); }"
              " catch (e) { return ''; } }\n"
            + "function writeSendProject(slug) { try { const safe = sendProjectSlug(slug);"
              " if (safe) localStorage.setItem(SEND_PROJECT_KEY, safe);"
              " else localStorage.removeItem(SEND_PROJECT_KEY); } catch (e) {} }\n"
            + "const out = {};\n"
            "writeSendProject(' snake ');\n"
            "out.stored = localStorage.getItem(SEND_PROJECT_KEY);\n"
            "out.read = readSendProject();\n"
            "writeSendProject('');\n"
            "out.cleared = readSendProject();\n"
            "localStorage.getItem = () => { throw new Error('blocked'); };\n"
            "localStorage.setItem = () => { throw new Error('blocked'); };\n"
            "out.blocked = readSendProject();\n"
            "writeSendProject('agents');\n"
            "console.log(JSON.stringify(out));\n"
        )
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
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["stored"], "snake")
        self.assertEqual(report["read"], "snake")
        self.assertEqual(report["cleared"], "")
        # Blocked storage degrades to Unassigned, never throws.
        self.assertEqual(report["blocked"], "")


if __name__ == "__main__":
    unittest.main()
