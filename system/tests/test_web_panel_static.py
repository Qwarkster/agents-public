"""GET panel shell and split-asset routes behind AGENTS_PANEL_STATIC_V2.

Run with:  python3 -m unittest system.tests.test_web_panel_static -v
"""

from __future__ import annotations

import contextlib
import json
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

from agentsctl import artifacts, fileview, panel_router, web  # noqa: E402
from agentsctl.config import Org, ProjectConfig, Settings  # noqa: E402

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

class WebFileViewTests(unittest.TestCase):
    """GET /api/view: safe file serving for the panel's document viewer."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.tmpdir = self.root / "tmp"
        self.tmpdir.mkdir()
        (self.home / "docs").mkdir()
        (self.home / "runtime" / "tmp").mkdir(parents=True)
        (self.home / "docs" / "notes.md").write_text("# Title\n\nhello <b>x</b>\n", encoding="utf-8")
        (self.home / "app.py").write_text("print('hi')\n", encoding="utf-8")
        self.settings = Settings(home=self.home, file_env={}, env={"TMPDIR": str(self.tmpdir)})
        self.settings.ensure_dirs()
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in reversed(self._servers):
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    def _serve(self, settings: Settings | None = None, handler_cls=None) -> str:
        base_cls = handler_cls or web.Handler
        bound = type("BoundHandler", (base_cls,), {
            "settings": settings or self.settings, "org": None,
        })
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

    def test_viewable_repo_file_inline_and_download(self) -> None:
        base = self._serve()
        status, headers, body = self._get(base + "/api/view?path=docs/notes.md")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("inline;", headers["Content-Disposition"])
        self.assertEqual(body.decode("utf-8"), "# Title\n\nhello <b>x</b>\n")
        status, headers, body = self._get(
            base + f"/api/view?path={self.home / 'app.py'}&download=1")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn('attachment; filename="app.py"', headers["Content-Disposition"])
        self.assertEqual(body, b"print('hi')\n")
        status, headers, body = self._get(base + "/api/view?path=docs/notes.md&meta=1")
        self.assertEqual(status, 200)
        meta = json.loads(body)
        self.assertEqual(meta["kind"], "markdown")
        self.assertEqual(meta["filename"], "notes.md")

    def test_traversal_outside_roots_and_symlink_escape_rejected(self) -> None:
        (self.root / "outside.txt").write_text("outside", encoding="utf-8")
        (self.home / "escape.txt").symlink_to("/etc/hosts")
        base = self._serve()
        for path in ("../outside.txt", "docs/../../outside.txt", "/etc/hosts", "escape.txt"):
            status, headers, body = self._get(
                base + "/api/view?path=" + path.replace("/", "%2F").replace("%25", "%"))
            self.assertEqual(status, 403, path)
            payload = json.loads(body)
            self.assertEqual(payload["gone"], "outside", path)
        status, headers, body = self._get(base + "/api/view")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["gone"], "bad_request")

    def test_secret_and_unviewable_files(self) -> None:
        (self.home / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.home / "copilot.env").write_text("SECRET=2\n", encoding="utf-8")
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "notes.txt").write_text("key notes\n", encoding="utf-8")
        (self.home / ".git").mkdir()
        (self.home / ".git" / "notes.txt").write_text("git\n", encoding="utf-8")
        (self.home / "data.bin").write_bytes(b"\x00\x01\x02")
        base = self._serve()
        for path in (".env", "copilot.env", ".ssh/notes.txt", ".git/notes.txt"):
            status, headers, body = self._get(base + "/api/view?path=" + path)
            self.assertEqual(status, 403, path)
            self.assertEqual(json.loads(body)["gone"], "denied", path)
        status, headers, body = self._get(base + "/api/view?path=data.bin")
        self.assertEqual(status, 415)
        self.assertEqual(json.loads(body)["gone"], "unviewable")

    def test_missing_temp_marker_410_and_missing_repo_404(self) -> None:
        temp_file = self.home / "runtime" / "tmp" / "tool-output.txt"
        temp_file.write_text("temporary\n", encoding="utf-8")
        base = self._serve()
        status, headers, body = self._get(
            base + "/api/view?path=runtime/tmp/tool-output.txt")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"temporary\n")
        temp_file.unlink()
        status, headers, body = self._get(
            base + "/api/view?path=runtime/tmp/tool-output.txt")
        self.assertEqual(status, 410)
        payload = json.loads(body)
        self.assertEqual(payload["gone"], "temp")
        self.assertIn("temporary", payload["error"])
        # $TMPDIR path: present, then cleaned up.
        env_file = self.tmpdir / "note.txt"
        env_file.write_text("env temp\n", encoding="utf-8")
        from urllib.parse import quote
        status, headers, body = self._get(
            base + "/api/view?path=" + quote("$TMPDIR/note.txt"))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"env temp\n")
        env_file.unlink()
        status, headers, body = self._get(
            base + "/api/view?path=" + quote("$TMPDIR/note.txt"))
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(body)["gone"], "temp")
        # Missing repository file is a plain 404, never a temp-gone marker.
        status, headers, body = self._get(base + "/api/view?path=docs/gone.md")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["gone"], "missing")

    def test_size_bound_and_artifact_lookup(self) -> None:
        (self.home / "big.txt").write_text("x" * 64, encoding="utf-8")
        base = self._serve()
        with mock.patch.object(fileview, "MAX_TEXT_BYTES", 16):
            status, headers, body = self._get(base + "/api/view?path=big.txt")
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["gone"], "too_large")
        source = self.home / "doc.md"
        source.write_text("# Artifact\n", encoding="utf-8")
        meta = artifacts.add(home=self.home, source=source, artifact_type="text",
                             title="Artifact title", tool="test", slug="artifact-title")
        status, headers, body = self._get(base + "/api/view?artifact=" + meta["id"])
        self.assertEqual(status, 200)
        self.assertEqual(body, b"# Artifact\n")
        status, headers, body = self._get(
            base + "/api/view?artifact=" + meta["id"] + "&meta=1")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["kind"], "markdown")
        self.assertEqual(payload["filename"], "doc.md")
        # Mark the artifact expired: distinct 410 marker, not temp-gone.
        meta_path = Path(meta["_dir"]) / "meta.json"
        stored = json.loads(meta_path.read_text(encoding="utf-8"))
        stored["expires_at"] = "2020-01-01T00:00:00Z"
        meta_path.write_text(json.dumps(stored), encoding="utf-8")
        status, headers, body = self._get(base + "/api/view?artifact=" + meta["id"])
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(body)["gone"], "artifact_expired")
        status, headers, body = self._get(base + "/api/view?artifact=art-20260101-abcdef")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["gone"], "artifact")

    def test_view_endpoint_keeps_panel_token_semantics(self) -> None:
        class LanHandler(web.Handler):
            def _peer_loopback(self) -> bool:
                return False
        settings = Settings(home=self.home, file_env={},
                            env={"TMPDIR": str(self.tmpdir), "AGENTS_WEB_TOKEN": "secret-token"})
        base = self._serve(settings=settings, handler_cls=LanHandler)
        status, headers, body = self._get(base + "/api/view?path=app.py")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": "unauthorized"})
        status, headers, body = self._get(base + "/api/view?path=app.py&token=secret-token")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"print('hi')\n")


class WebFileResolveTests(unittest.TestCase):
    """GET /api/resolve and base-aware /api/view: context-aware file resolution."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.tmpdir = self.root / "tmp"
        self.tmpdir.mkdir()
        self.proj_a = self.root / "projA"
        self.proj_b = self.root / "projB"
        self.proj_wt = self.root / "projA.worktrees" / "task1"
        self.worktrees = self.root / f"{self.home.name}.worktrees"
        for base in (self.proj_a, self.proj_b, self.proj_wt, self.worktrees / "wt"):
            base.mkdir(parents=True)
        for path, text in {
            self.home / "docs" / "notes.md": "# notes\n",
            self.home / "system" / "agentsctl" / "static" / "panel" / "panel-links.js": "// home\n",
            self.home / ".env": "SECRET=1\n",
            self.home / ".ssh" / "notes.txt": "key notes\n",
            self.home / "data.bin": "binary\n",
            self.proj_a / "docs" / "guide.md": "# guide A\n",
            self.proj_a / "src" / "app.py": "print('a')\n",
            self.proj_a / "panel" / "panel-links.js": "// project A\n",
            self.proj_a / "README.md": "# A\n",
            self.proj_b / "docs" / "guide.md": "# guide B\n",
            self.proj_b / "README.md": "# B\n",
            self.proj_b / "Makefile": "all:\n",
            self.worktrees / "wt" / "src" / "wtfile.py": "print('wt')\n",
            self.proj_wt / "src" / "pt.py": "print('project worktree')\n",
            self.tmpdir / "note.txt": "temp note\n",
            self.root / "outside.txt": "outside\n",
        }.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.settings = Settings(home=self.home, file_env={}, env={"TMPDIR": str(self.tmpdir)})
        self.settings.ensure_dirs()
        self.org = Org(
            agents={},
            projects={
                "alpha": ProjectConfig(slug="alpha", path=str(self.proj_a)),
                "beta": ProjectConfig(slug="beta", path=str(self.proj_b)),
            },
            schedules=[],
            defaults={},
            source=self.root / "org.json",
        )
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in reversed(self._servers):
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    def _serve(self, settings: Settings | None = None, handler_cls=None) -> str:
        base_cls = handler_cls or web.Handler
        bound = type("BoundHandler", (base_cls,), {
            "settings": settings or self.settings, "org": self.org,
        })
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

    def _resolve(self, base: str, *paths: str):
        from urllib.parse import urlencode
        params = [("base", base)] + [("path", p) for p in paths]
        base_url = self._serve()
        status, headers, body = self._get(base_url + "/api/resolve?" + urlencode(params))
        return status, json.loads(body)

    def test_relative_base_unique_ambiguous_and_missing_matches(self) -> None:
        status, body = self._resolve(
            str(self.proj_a / "docs"),
            "guide.md",
            "../src/app.py",
            "./notes-missing.md",
        )
        self.assertEqual(status, 200)
        first, second, third = body["results"]
        self.assertEqual(first["status"], "resolved")
        self.assertEqual(first["path"], str(self.proj_a / "docs" / "guide.md"))
        self.assertEqual(second["status"], "resolved")
        self.assertEqual(second["path"], str(self.proj_a / "src" / "app.py"))
        self.assertEqual(third["status"], "missing")
        # A missing relative reference falls back to a unique path-suffix match
        # across allowlisted roots (including project worktrees).
        status, body = self._resolve(str(self.proj_a), "wtfile.py", "Makefile")
        self.assertEqual(status, 200)
        unique_wt, unique_generic = body["results"]
        self.assertEqual(unique_wt["status"], "resolved")
        self.assertEqual(unique_wt["path"], str(self.worktrees / "wt" / "src" / "wtfile.py"))
        self.assertEqual(unique_generic["status"], "resolved")
        self.assertEqual(unique_generic["path"], str(self.proj_b / "Makefile"))
        # Direct match under the base wins even when another root also matches.
        status, body = self._resolve(str(self.proj_a), "docs/guide.md", "panel/panel-links.js")
        self.assertEqual(status, 200)
        self.assertEqual(body["results"][0]["path"], str(self.proj_a / "docs" / "guide.md"))
        self.assertEqual(body["results"][1]["path"], str(self.proj_a / "panel" / "panel-links.js"))
        # Ambiguous suffix matches return candidates and never pick one silently.
        status, body = self._resolve(str(self.proj_a / "docs"), "README.md", "panel-links.js")
        self.assertEqual(status, 200)
        for item in body["results"]:
            self.assertEqual(item["status"], "ambiguous")
            self.assertEqual(len(item["candidates"]), 2)
            self.assertTrue(all(Path(c["path"]).is_file() for c in item["candidates"]))
        # Project worktree roots (default <repo>.worktrees) are allowlisted
        # too, so a run working there resolves its own relative citations.
        status, body = self._resolve(str(self.proj_wt), "src/pt.py")
        self.assertEqual(body["results"][0]["status"], "resolved")
        self.assertEqual(body["results"][0]["path"], str(self.proj_wt / "src" / "pt.py"))
        # Batch order is preserved and a missing parameter is a 400.
        base_url = self._serve()
        status, headers, raw = self._get(base_url + "/api/resolve?base=" + str(self.proj_a))
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["gone"], "bad_request")

    def test_temp_tilde_file_url_dot_prefix_and_line_anchors(self) -> None:
        base_url = self._serve()
        from urllib.parse import quote
        path = self.home / "docs" / "notes.md"
        with mock.patch.object(fileview, "_user_home", return_value=self.home):
            status, body = self._resolve(
                str(self.proj_a),
                "$TMPDIR/note.txt",
                "${TMPDIR}/note.txt",
                "~/docs/notes.md",
                "file://" + str(path),
                "./docs/notes.md#L12-L20",
                "docs/notes.md:3",
            )
        self.assertEqual(status, 200)
        results = body["results"]
        self.assertEqual(results[0]["path"], str(self.tmpdir / "note.txt"))
        self.assertEqual(results[1]["path"], str(self.tmpdir / "note.txt"))
        self.assertEqual(results[2]["path"], str(path))
        self.assertEqual(results[3]["path"], str(path))
        self.assertEqual((results[4]["line"], results[4]["line_end"]), (12, 20))
        self.assertEqual(results[5]["line"], 3)
        # A file:// URL outside the allowed roots never resolves.
        status, body = self._resolve(str(self.home), "file:///etc/hosts")
        self.assertEqual(status, 200)
        self.assertEqual(body["results"][0]["status"], "outside")
        # The viewer accepts a validated base hint and resolves the relative path.
        url = (base_url + "/api/view?path=" + quote("../src/app.py") +
               "&base=" + quote(str(self.proj_a / "docs")))
        status, headers, payload = self._get(url)
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"print('a')\n")

    def test_security_base_outside_roots_secret_deny_and_traversal(self) -> None:
        base_url = self._serve()
        from urllib.parse import quote
        # A base hint outside the allowlisted roots is a 403.
        status, headers, raw = self._get(
            base_url + "/api/resolve?base=%2Fetc&path=" + quote("hosts"))
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["gone"], "outside")
        status, headers, raw = self._get(
            base_url + "/api/view?path=notes.md&base=%2Fetc")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["gone"], "outside")
        # Secret deny list applies to resolved paths and excludes suffix hits.
        status, body = self._resolve(
            str(self.home), ".env", ".ssh/notes.txt", "data.bin", "../outside.txt")
        self.assertEqual(status, 200)
        statuses = [item["status"] for item in body["results"]]
        self.assertEqual(statuses, ["denied", "denied", "unviewable", "outside"])
        # `..` staying inside the base root still resolves; escaping it does not.
        status, body = self._resolve(str(self.home), "docs/../docs/notes.md")
        self.assertEqual(body["results"][0]["status"], "resolved")
        # /api/view keeps refusing traversal that escapes its containment root.
        status, headers, raw = self._get(base_url + "/api/view?path=../outside.txt")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["gone"], "outside")
        status, headers, raw = self._get(base_url + "/api/view?path=.env")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["gone"], "denied")

    def test_surface_base_doc_base_and_token_semantics(self) -> None:
        self.assertEqual(
            fileview.surface_base(self.settings, self.org,
                                  workdir=str(self.proj_a), project="beta"),
            str(self.proj_a),
        )
        self.assertEqual(
            fileview.surface_base(self.settings, self.org,
                                  workdir=str(self.root / "missing"),
                                  project="beta"),
            str(self.proj_b),
        )
        self.assertEqual(fileview.surface_base(self.settings, self.org, workdir="/etc"),
                         "")
        base_url = self._serve()
        status, headers, raw = self._get(
            base_url + "/api/project-doc?project=alpha&path=docs%2Fguide.md")
        self.assertEqual(status, 200)
        doc = json.loads(raw)
        self.assertEqual(doc["base"], str(self.proj_a / "docs"))

        class LanHandler(web.Handler):
            def _peer_loopback(self) -> bool:
                return False
        settings = Settings(home=self.home, file_env={},
                            env={"TMPDIR": str(self.tmpdir), "AGENTS_WEB_TOKEN": "secret-token"})
        lan_base = self._serve(settings=settings, handler_cls=LanHandler)
        status, headers, raw = self._get(lan_base + "/api/resolve?path=docs%2Fnotes.md")
        self.assertEqual(status, 401)
        status, headers, raw = self._get(
            lan_base + "/api/resolve?path=docs%2Fnotes.md&token=secret-token")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["results"][0]["status"], "resolved")


if __name__ == "__main__":
    unittest.main()
