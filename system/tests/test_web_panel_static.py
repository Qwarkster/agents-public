"""GET panel shell and split-asset routes behind AGENTS_PANEL_STATIC_V2.

Run with:  python3 -m unittest system.tests.test_web_panel_static -v
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import panel_router, web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

class WebPanelStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "Test")
        (self.home / "file.txt").write_text("one\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "one")
        self.stamp = self._git("rev-parse", "--short", "HEAD").stdout.strip()
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in reversed(self._servers):
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.home), *args],
            capture_output=True, text=True, check=True,
        )

    def _serve(self) -> str:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": None})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def _get(self, url: str):
        try:
            with self._opener.open(Request(url), timeout=5) as response:
                return response.status, response.headers, response.read()
        except HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    @contextlib.contextmanager
    def _flag(self, value: str | None):
        with mock.patch.dict(os.environ, {}, clear=False):
            if value is None:
                os.environ.pop(panel_router.ENV_FLAG, None)
            else:
                os.environ[panel_router.ENV_FLAG] = value
            yield

    def test_flag_off_serves_legacy_shell_at_root_and_index(self) -> None:
        base = self._serve()
        expected = web.index_html(self.home).encode("utf-8")
        for value in (None, "off", "bogus"):
            with self._flag(value):
                for path in ("/", "/index.html"):
                    status, headers, body = self._get(base + path)
                    self.assertEqual(status, 200, (value, path))
                    self.assertEqual("text/html; charset=utf-8", headers["Content-Type"])
                    self.assertEqual(body, expected, (value, path))
                    self.assertIn(b"<style>", body, (value, path))
        self.assertIn(
            f'<meta name="agents-build" content="{self.stamp}">'.encode("utf-8"), expected
        )

    def test_static_index_raw_probe_is_unchanged_while_flag_is_off(self) -> None:
        base = self._serve()
        raw = (web.STATIC_DIR / "index.html").read_bytes()
        for value in (None, "off"):
            with self._flag(value):
                status, headers, body = self._get(base + "/static/index.html")
                self.assertEqual(status, 200, value)
                self.assertEqual("text/html; charset=utf-8", headers["Content-Type"])
                self.assertEqual(int(headers["Content-Length"]), len(raw))
                self.assertEqual(body, raw)
                self.assertNotIn(b'name="agents-build"', body)

    def test_flag_on_serves_split_shell_with_live_build_stamp(self) -> None:
        base = self._serve()
        expected = panel_router.shell_html(self.stamp).encode("utf-8")
        with self._flag("on"):
            for path in ("/", "/index.html"):
                status, headers, body = self._get(base + path)
                self.assertEqual(status, 200, path)
                self.assertEqual("text/html; charset=utf-8", headers["Content-Type"])
                self.assertEqual(body, expected, path)
                self.assertIn(b'href="/static/panel/panel.css"', body)
                self.assertIn(
                    f'<meta name="agents-build" content="{self.stamp}">'.encode("utf-8"), body
                )

    def test_flag_on_serves_whitelisted_split_assets(self) -> None:
        base = self._serve()
        with self._flag("on"):
            for name in panel_router.asset_names():
                status, headers, body = self._get(f"{base}/static/panel/{name}")
                raw = (panel_router.PANEL_DIR / name).read_bytes()
                self.assertEqual(status, 200, name)
                self.assertEqual(panel_router.content_type(name), headers["Content-Type"], name)
                self.assertEqual("nosniff", headers["X-Content-Type-Options"], name)
                self.assertEqual(int(headers["Content-Length"]), len(raw), name)
                self.assertEqual(body, raw, name)

    def test_flag_on_404s_unknown_assets_and_legacy_index(self) -> None:
        base = self._serve()
        with self._flag("on"):
            for path in (
                "/static/panel/missing.js",
                "/static/panel/index.html",
                "/static/panel/",
                "/static/panel/panel.css/extra",
            ):
                status, headers, body = self._get(base + path)
                self.assertEqual(status, 404, path)
                self.assertIn(b"error", body, path)

    def test_flag_off_does_not_route_split_assets(self) -> None:
        base = self._serve()
        with self._flag("off"):
            for name in ("panel.css", "panel-core.js", "missing.js"):
                status, headers, body = self._get(f"{base}/static/panel/{name}")
                self.assertEqual(status, 404, name)
                self.assertIn(b"error", body, name)

    def test_flag_on_legacy_static_index_is_not_reachable(self) -> None:
        base = self._serve()
        with self._flag("on"):
            status, headers, body = self._get(base + "/static/index.html")
        self.assertEqual(status, 404)
        self.assertNotIn((web.STATIC_DIR / "index.html").read_bytes()[:200], body)

if __name__ == "__main__":
    unittest.main()
