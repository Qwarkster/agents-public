"""Help view contract: README section parsing and the read-only panel API.

Run with:  python3 -m unittest system.tests.test_help -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import help_center, web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

INDEX = Path(__file__).resolve().parents[1] / "agentsctl" / "static" / "index.html"

README = """# Org handbook

Welcome to the org.

## Quickstart

Run `./agentsctl status`.

```bash
# this is a comment, not a heading
agentsctl web --port 8787
```

### Start the panel

Open http://127.0.0.1:8787/.

## Quickstart

Duplicate heading text keeps a stable, distinct slug.

## Safety {#security}

<script>alert("x")</script>

![shot](https://example.com/x.png)
"""


class ParsingTests(unittest.TestCase):
    def test_tree_nesting_and_levels(self) -> None:
        records = help_center.parse_readme(README)
        slugs = [record["slug"] for record in records]
        self.assertEqual(
            slugs, ["org-handbook", "quickstart", "start-the-panel", "quickstart-2", "security"]
        )
        by_slug = {record["slug"]: record for record in records}
        self.assertEqual(by_slug["quickstart"]["parent"], "org-handbook")
        self.assertEqual(by_slug["start-the-panel"]["parent"], "quickstart")
        self.assertEqual(by_slug["start-the-panel"]["depth"], 2)
        tree = help_center._tree(records)
        self.assertEqual([node["slug"] for node in tree], ["org-handbook"])
        self.assertEqual([node["slug"] for node in tree[0]["children"]],
                         ["quickstart", "quickstart-2", "security"])

    def test_duplicate_heading_text_gets_a_stable_suffix(self) -> None:
        records = help_center.parse_readme("## Repeat\n\none\n\n## Repeat\n\ntwo\n")
        self.assertEqual([record["slug"] for record in records], ["repeat", "repeat-2"])
        again = help_center.parse_readme("## Repeat\n\none\n\n## Repeat\n\ntwo\n")
        self.assertEqual([record["slug"] for record in again], ["repeat", "repeat-2"])

    def test_hash_inside_code_fence_is_not_a_heading(self) -> None:
        records = help_center.parse_readme(README)
        self.assertNotIn("this-is-a-comment-not-a-heading", [r["slug"] for r in records])
        code = next(r for r in records if r["slug"] == "quickstart")["markdown"]
        self.assertIn("# this is a comment, not a heading", code)
        self.assertIn("&lt;script&gt;", next(r for r in records if r["slug"] == "security")["html"])
        self.assertNotIn("<script>", next(r for r in records if r["slug"] == "security")["html"])

    def test_explicit_anchor_wins(self) -> None:
        records = help_center.parse_readme(README)
        self.assertEqual(next(r for r in records if r["slug"] == "security")["heading"], "Safety")


class HelpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        settings = Settings(home=self.home, file_env={}, env={})
        self.settings = settings
        self.org = None
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    def serve(self) -> str:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get_json(self, url: str):
        with self._opener.open(Request(url), timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_help_payload_shape(self) -> None:
        (self.home / "README.md").write_text(README, encoding="utf-8")
        base = self.serve()
        status, payload = self.get_json(base + "/api/help")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["available"])
        section = payload["sections"][0]
        for key in ("slug", "heading", "level", "html", "text"):
            self.assertIn(key, section)
        self.assertIn("<p>", payload["sections"][0]["html"])
        self.assertEqual(payload["tree"][0]["slug"], "org-handbook")

    def test_unknown_section_is_404(self) -> None:
        (self.home / "README.md").write_text(README, encoding="utf-8")
        base = self.serve()
        with self.assertRaises(HTTPError) as caught:
            self.get_json(base + "/api/help/section?slug=nope")
        self.assertEqual(caught.exception.code, 404)

    def test_section_endpoint_returns_one_body(self) -> None:
        (self.home / "README.md").write_text(README, encoding="utf-8")
        base = self.serve()
        status, payload = self.get_json(base + "/api/help/section?slug=quickstart")
        self.assertEqual(status, 200)
        self.assertEqual(payload["section"]["slug"], "quickstart")
        self.assertIn("agentsctl status", payload["section"]["html"])

    def test_missing_readme_is_an_empty_state_not_an_error(self) -> None:
        base = self.serve()
        status, payload = self.get_json(base + "/api/help")
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["available"])
        self.assertEqual(payload["tree"], [])
        self.assertTrue(payload["error"])


class HelpPanelMarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = INDEX.read_text(encoding="utf-8")

    def test_help_view_exists_with_nav_search_and_close(self) -> None:
        for marker in (
            'id="help-view"',
            'id="help-nav"',
            'id="help-doc"',
            'id="help-search"',
            'id="help-crumbs"',
            'id="help-empty"',
            'id="help-open"',
            'id="help-close"',
        ):
            self.assertIn(marker, self.html)
        self.assertIn('aria-label="Help sections"', self.html)
        self.assertIn('aria-label="Filter help sections and text"', self.html)

    def test_help_uses_hash_routing_and_live_api(self) -> None:
        for marker in (
            "HELP_HASH_RE",
            "#help/",
            'window.addEventListener("hashchange", helpSync)',
            'api("/api/help")',
            "history.replaceState",
        ):
            self.assertIn(marker, self.html)

    def test_help_is_keyboard_and_narrow_width_aware(self) -> None:
        self.assertIn('event.key === "Escape"', self.html)
        self.assertIn('"ArrowDown"', self.html)
        self.assertIn(":focus-visible", self.html)
        self.assertIn("@media (max-width: 700px)", self.html)


if __name__ == "__main__":
    unittest.main()
