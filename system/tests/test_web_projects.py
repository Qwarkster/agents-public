"""Project browser contract tests: discovery, path safety, rendering, auth.

Run with:  python3 -m pytest system/tests/test_web_projects.py -q
"""

from __future__ import annotations

import json
import re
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
    """The panel shell itself: dock registration, two-step controls, mobile CSS."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = (
            Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_panel_is_a_dock_section_with_two_step_controls(self) -> None:
        self.assertIn('data-panel="projects" data-name="Projects"', self.html)
        self.assertIn('id="projects-panel"', self.html)
        self.assertIn('id="pb-project"', self.html)
        self.assertIn('id="pb-doc"', self.html)
        self.assertIn('id="pb-doc-body" class="markdown"', self.html)
        self.assertIn("const PANELS = [", self.html)
        self.assertIn('"projects"', self.html.split("const PANELS = [", 1)[1].split("]", 1)[0])
        self.assertIn("initProjects();", self.html)

    def test_browser_uses_existing_tokens_and_handles_mobile(self) -> None:
        for token in ("var(--panel)", "var(--panel-2)", "var(--line)", "var(--accent)",
                      "var(--mono)", "var(--dim)", "var(--bad)"):
            self.assertIn(token, self.html)
        self.assertIn("@media (max-width: 600px)", self.html)
        self.assertIn(".pb-field { display: flex; flex-direction: column; gap: 4px; min-width: 0; }",
                      self.html)

    def test_dropdowns_share_one_class_and_stack_vertically(self) -> None:
        # Both panels use the same class list, and the styling lives in a single
        # rule keyed on that class instead of a Projects-only copy.
        # The invariant is one shared class, not a fixed dropdown count: the
        # Logs dock added a source picker after this test was written.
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
        self.assertNotIn(".composer select", self.html)

        # One dropdown per row, full width: a column, never an inline wrap.
        self.assertIn(".pb-controls { display: flex; flex-direction: column; gap: 8px; }",
                      self.html)
        self.assertNotIn(".pb-controls { display: flex; flex-wrap: wrap", self.html)
        controls = self.html.split('<div class="pb-controls">', 1)[1].split(
            '<div class="pb-foot">', 1)[0]
        self.assertEqual(controls.count('<div class="pb-field">'), 2)
        self.assertIn('id="pb-project" class="select-ctl"', controls)
        self.assertIn('id="pb-doc" class="select-ctl"', controls)

        # Reload moved out of the dropdown group onto the current-file row.
        self.assertNotIn("pb-refresh", controls)
        foot = self.html.split('<div class="pb-foot">', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="pb-refresh"', foot)
        self.assertIn('id="pb-status"', foot)

    def test_errors_clear_stale_content_and_render_without_innerHTML(self) -> None:
        self.assertIn("pbClearDoc();", self.html)
        self.assertIn("body.innerHTML = data.html", self.html)
        self.assertIn('pre.textContent = data.content || "";', self.html)
        self.assertIn('box.textContent = text || "";', self.html)
        # Project/doc lists are built with DOM nodes and textContent only.
        self.assertIn("picker.appendChild(pbOption(project.slug, label, !project.exists));",
                      self.html)
        self.assertNotIn("innerHTML = path", self.html)


if __name__ == "__main__":
    unittest.main()
