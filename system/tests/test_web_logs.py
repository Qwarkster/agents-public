"""GET /api/logs/{sources,tail,stream} contract tests.

Run with:  python3 -m unittest system.tests.test_web_logs -v
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import logstream, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

TOKEN = "s3cret-token"


class WebLogsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.log = self.home / "app.log"
        self.log.write_text("".join(f"line {i}\n" for i in range(1, 51)), encoding="utf-8")
        base = Settings(home=self.home, file_env={}, env={})
        base.ensure_dirs()
        base.org_config_path.parent.mkdir(parents=True, exist_ok=True)
        base.org_config_path.write_text(
            json.dumps({"agents": {"alpha": {"role": "Alpha role"}}, "projects": {}}),
            encoding="utf-8",
        )
        self.org = Org.load(base.org_config_path)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def serve(self, *, token: str | None = TOKEN, lan: bool = False, **env: str) -> str:
        extra = {"AGENTS_LOG_SOURCES": json.dumps({"test": str(self.log)}), **env}
        if token:
            extra["AGENTS_WEB_TOKEN"] = token
        settings = Settings(home=self.home, file_env={}, env=extra)
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str, token: str | None = None) -> dict:
        headers = {"X-Agents-Token": token} if token else {}
        with self._opener.open(Request(url, headers=headers), timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # -- tests -----------------------------------------------------------
    def test_token_required_and_header_only(self) -> None:
        base = self.serve(lan=True)
        with self.assertRaises(HTTPError) as missing:
            self.get(f"{base}/api/logs/tail?source=test")
        self.assertEqual(missing.exception.code, 401)
        with self.assertRaises(HTTPError) as in_query:
            self.get(f"{base}/api/logs/tail?source=test&token={TOKEN}")
        self.assertEqual(in_query.exception.code, 401)
        payload = self.get(f"{base}/api/logs/tail?source=test&last=5", token=TOKEN)
        self.assertEqual(payload["lines"], [f"line {i}" for i in range(46, 51)])

    def test_authorization_bearer_authenticates_like_header_token(self) -> None:
        base = self.serve(lan=True)
        req = Request(
            f"{base}/api/logs/sources", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        with self._opener.open(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        self.assertIn("sources", payload)
        with self.assertRaises(HTTPError) as wrong:
            self._opener.open(
                Request(
                    f"{base}/api/logs/sources",
                    headers={"Authorization": "Bearer not-the-token"},
                ),
                timeout=10,
            )
        self.assertEqual(wrong.exception.code, 401)
        with self.assertRaises(HTTPError) as in_query:
            self.get(f"{base}/api/logs/sources?token={TOKEN}")
        self.assertEqual(in_query.exception.code, 401)

    def test_sources_lists_configured_log(self) -> None:
        base = self.serve()
        payload = self.get(f"{base}/api/logs/sources", token=TOKEN)
        names = {entry["name"]: entry for entry in payload["sources"]}
        self.assertTrue(names["test"]["exists"])
        self.assertEqual(names["test"]["size"], self.log.stat().st_size)

    def test_unknown_source_is_404(self) -> None:
        base = self.serve()
        with self.assertRaises(HTTPError) as err:
            self.get(f"{base}/api/logs/tail?source=nope", token=TOKEN)
        self.assertEqual(err.exception.code, 404)
        body = json.loads(err.exception.read().decode("utf-8"))
        self.assertIn("unknown log source", body["error"])

    def test_unknown_source_stream_is_4xx(self) -> None:
        base = self.serve()
        with self.assertRaises(HTTPError) as err:
            self.get(f"{base}/api/logs/stream?source=nope", token=TOKEN)
        self.assertEqual(err.exception.code, 404)
        body = json.loads(err.exception.read().decode("utf-8"))
        self.assertIn("unknown log source", body["error"])

    def test_tail_honors_offset_as_resume_token(self) -> None:
        base = self.serve()
        first = self.get(f"{base}/api/logs/tail?source=test&last=2", token=TOKEN)
        self.assertEqual(first["lines"], ["line 49", "line 50"])
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write("appended 1\nappended 2\n")
        resumed = self.get(
            f"{base}/api/logs/tail?source=test&last=10&offset={first['offset']}",
            token=TOKEN,
        )
        self.assertEqual(resumed["lines"], ["appended 1", "appended 2"])
        self.assertEqual(resumed["offset"], self.log.stat().st_size)
        empty = self.get(
            f"{base}/api/logs/tail?source=test&offset={resumed['offset']}", token=TOKEN
        )
        self.assertEqual(empty["lines"], [])
        self.assertEqual(empty["offset"], resumed["offset"])

    def test_tail_ignores_partial_line_at_offset(self) -> None:
        base = self.serve()
        start = self.log.stat().st_size
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write("partial")
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(" done\nnext\n")
        payload = self.get(
            f"{base}/api/logs/tail?source=test&offset={start}", token=TOKEN
        )
        self.assertEqual(payload["lines"], ["partial done", "next"])

    def test_stream_scrollback_then_follow(self) -> None:
        base = self.serve(AGENTS_LOG_STREAM_SECONDS="20")
        host, port = base.removeprefix("http://").split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=10)
        conn.request(
            "GET",
            "/api/logs/stream?source=test&last=3",
            headers={"X-Agents-Token": TOKEN},
        )
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
        scrollback = None
        while scrollback is None:
            line = resp.fp.readline().decode("utf-8")
            self.assertTrue(line, "stream closed before scrollback")
            if line.startswith("data: "):
                scrollback = json.loads(line[len("data: "):])
        self.assertEqual(scrollback["lines"], ["line 48", "line 49", "line 50"])
        self.assertEqual(scrollback["offset"], self.log.stat().st_size)

        with self.log.open("a", encoding="utf-8") as fh:
            fh.write("appended live\n")
        found = None
        deadline = time.monotonic() + 10
        while found is None and time.monotonic() < deadline:
            line = resp.fp.readline().decode("utf-8")
            if line.startswith("data: "):
                batch = json.loads(line[len("data: "):])
                if "appended live" in batch.get("lines", []):
                    found = batch
        self.assertIsNotNone(found, "followed line never arrived")
        conn.close()

    def test_scrollback_capped(self) -> None:
        base = self.serve()
        payload = self.get(f"{base}/api/logs/tail?source=test&last=99999", token=TOKEN)
        self.assertEqual(len(payload["lines"]), 50)


class FollowerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "app.log"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_partial_line_is_not_split_across_polls(self) -> None:
        self.path.write_bytes(b"")
        follower = logstream.Follower(self.path, offset=0)
        self.addCleanup(follower.close)
        with self.path.open("ab") as fh:
            fh.write(b"half")
        self.assertEqual(follower.poll().lines, [])
        with self.path.open("ab") as fh:
            fh.write(b" line\n")
        self.assertEqual(follower.poll().lines, ["half line"])

    def test_lag_skips_ahead_instead_of_buffering(self) -> None:
        self.path.write_bytes(b"")
        follower = logstream.Follower(self.path, offset=0, max_lag_bytes=2048)
        self.addCleanup(follower.close)
        with self.path.open("ab") as fh:
            fh.write(b"".join(b"x" * 99 + b"\n" for _ in range(200)))
        batch = follower.poll()
        self.assertGreater(batch.dropped, 0)
        self.assertLessEqual(len(batch.lines), logstream.MAX_SCROLLBACK)
        self.assertEqual(follower.offset, self.path.stat().st_size)

    def test_rotation_reports_reset(self) -> None:
        self.path.write_text("old\n", encoding="utf-8")
        follower = logstream.Follower(self.path)
        self.addCleanup(follower.close)
        rotated = self.path.with_suffix(".1")
        self.path.rename(rotated)
        self.path.write_text("new\n", encoding="utf-8")
        self.assertTrue(follower.poll().reset)
        self.assertEqual(follower.poll().lines, ["new"])

    def test_truncation_reports_reset(self) -> None:
        self.path.write_text("a\nb\nc\n", encoding="utf-8")
        follower = logstream.Follower(self.path)
        self.addCleanup(follower.close)
        self.path.write_text("z\n", encoding="utf-8")
        self.assertTrue(follower.poll().reset)
        self.assertEqual(follower.poll().lines, ["z"])


if __name__ == "__main__":
    unittest.main()
