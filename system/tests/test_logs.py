"""Log-follower backend: config-only sources, 401, reconnect, backpressure.

Run with:  python3 -m unittest system.tests.test_logs -v
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import logs, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

TOKEN = "log-suite-token"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "log-sources.local.json"


class LogBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"AGENTS_WEB_TOKEN": TOKEN})
        self.settings.ensure_dirs()
        org_path = self.settings.org_config_path
        org_path.parent.mkdir(parents=True, exist_ok=True)
        org_path.write_text(json.dumps({"agents": {"watcher": {"role": "Watches logs"}}, "projects": {}, "schedules": []}))
        self.org = Org.load(org_path)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))
        self.fixture_log = self.home / "system/tests/fixtures/sample.log"
        self.fixture_log.parent.mkdir(parents=True, exist_ok=True)
        self.fixture_log.write_text("")

    def tearDown(self) -> None:
        logs.reset_registry(self.home)
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def write_config(self, sources: list[dict] | str) -> None:
        path = logs.config_path(self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(sources, str):
            path.write_text((FIXTURE if sources == "fixture" else Path(sources)).read_text())
        else:
            path.write_text(json.dumps({"sources": sources}))

    def serve(self, *, lan: bool = False) -> tuple[str, int]:
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return "127.0.0.1", httpd.server_address[1]

    def get(self, base: str, path: str, token: str | None = TOKEN):
        request = Request(base + path, headers={"X-Agents-Token": token} if token else {})
        return self._opener.open(request, timeout=5)

    def post(self, base: str, path: str, body: bytes | str, token: str | None = TOKEN):
        data = body.encode() if isinstance(body, str) else body
        request = Request(base + path, data=data, method="POST",
                          headers={"X-Agents-Token": token} if token else {})
        return self._opener.open(request, timeout=5)

    def wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        return predicate()

    def states(self, base: str) -> dict:
        payload = json.loads(self.get(base, "/api/logs/sources").read())
        return {row["id"]: row for row in payload["sources"]}

    def append(self, text: str) -> None:
        with self.fixture_log.open("a", encoding="utf-8") as fh:
            fh.write(text)

    # -- config-only source ---------------------------------------------
    def test_fixture_source_works_by_config_alone(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config("fixture")
        sources = self.states(base)
        self.assertEqual(list(sources), ["fixture-tail"])
        self.assertEqual(sources["fixture-tail"]["transport"], "file")
        self.assertTrue(self.wait_for(lambda: self.states(base)["fixture-tail"]["state"] == "ok"))

        self.append("alpha\nbeta\ngamma\ndelta\n")
        body = self.wait_for(lambda: self._lines(base, expect=4))
        self.assertEqual([line["text"] for line in body["lines"]], ["alpha", "beta", "gamma", "delta"])
        self.assertEqual([line["seq"] for line in body["lines"]], [1, 2, 3, 4])

        self.append("epsilon\nzeta\n")
        body = self.wait_for(lambda: self._lines(base, expect=5))
        self.assertEqual([line["text"] for line in body["lines"]][-2:], ["epsilon", "zeta"])
        # Ring buffer bounded by max_lines (5) and upstream file never truncated.
        self.assertLessEqual(len(body["lines"]), 5)
        self.assertEqual(self.fixture_log.read_text(), "alpha\nbeta\ngamma\ndelta\nepsilon\nzeta\n")

    def _lines(self, base: str, expect: int):
        body = json.loads(self.get(base, "/api/logs/fixture-tail").read())
        return body if len(body["lines"]) >= expect else None

    def test_backlog_lines_bounds_last_n(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([{
            "id": "fixture-tail", "transport": "file", "path": str(self.fixture_log),
            "poll_ms": 50, "backlog_lines": 3, "max_lines": 20,
        }])
        self.append("\n".join(f"line-{index}" for index in range(6)) + "\n")
        body = self.wait_for(lambda: self._lines(base, expect=3))
        self.assertEqual(len(body["lines"]), 3)  # backlog_lines = 3
        self.assertEqual(body["lines"][-1]["text"], "line-5")
        sources = json.loads(self.get(base, "/api/logs/sources").read())["sources"]
        entry = [item for item in sources if item["id"] == "fixture-tail"][0]
        self.assertEqual(entry["backlog_lines"], 3)
        self.assertEqual(entry["state"], "ok")

    # -- auth ------------------------------------------------------------
    def test_401_without_token_on_every_endpoint(self) -> None:
        base = f"http://127.0.0.1:{self.serve(lan=True)[1]}"
        self.write_config("fixture")
        for path in ("/api/logs/sources", "/api/logs/fixture-tail",
                     "/api/logs/fixture-tail/stream", "/api/logs/fixture-tail/ingest",
                     "/api/logs/fixture-tail/pause"):
            with self.subTest(path=path):
                with self.assertRaises(HTTPError) as caught:
                    if path.endswith(("/ingest", "/pause")):
                        self.post(base, path, "{}", token=None)
                    else:
                        self.get(base, path, token=None)
                self.assertEqual(caught.exception.code, 401)
        self.assertEqual(self.states(base)["fixture-tail"]["id"], "fixture-tail")

    def test_unknown_source_404(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([])
        with self.assertRaises(HTTPError) as caught:
            self.get(base, "/api/logs/nope")
        self.assertEqual(caught.exception.code, 404)

    # -- reconnect -------------------------------------------------------
    def test_cursor_replay_without_duplication(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config("fixture")
        self.append("one\ntwo\n")
        first = self.wait_for(lambda: self._lines(base, expect=2))
        cursor = first["cursor"]
        self.append("three\nfour\n")
        after = self.wait_for(lambda: self._lines(base, expect=4))
        replay = json.loads(self.get(base, f"/api/logs/fixture-tail?cursor={cursor}").read())
        self.assertEqual([line["seq"] for line in replay["lines"]], [3, 4])
        self.assertFalse(replay["truncated"])
        self.assertEqual([line["seq"] for line in after["lines"]], [1, 2, 3, 4])

    def test_sse_reconnect_uses_last_event_id(self) -> None:
        host, port = self.serve()
        self.write_config("fixture")
        self.append("one\ntwo\n")
        time.sleep(0.2)
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request("GET", "/api/logs/fixture-tail/stream",
                     headers={"X-Agents-Token": TOKEN, "Last-Event-ID": "1"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        seen: list[tuple[int, str]] = []
        current_id = None
        deadline = time.monotonic() + 4
        try:
            while time.monotonic() < deadline:
                line = response.readline().decode("utf-8", "replace").strip()
                if line.startswith("id: "):
                    current_id = int(line[4:])
                elif line.startswith("data: ") and current_id is not None:
                    payload = json.loads(line[6:])
                    if "text" in payload:
                        seen.append((current_id, payload["text"]))
                if len(seen) >= 1:
                    break
        finally:
            conn.close()
        self.assertEqual(seen[0], (2, "two"))

    # -- state isolation -------------------------------------------------
    def test_unreachable_pull_source_isolated(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([
            {"id": "local", "transport": "file", "path": str(self.fixture_log), "poll_ms": 50},
            {"id": "remote", "transport": "pull", "url": "http://127.0.0.1:9/never",
             "timeout_ms": 200, "backoff_ms": [50], "poll_ms": 50},
        ])
        self.append("alive\n")
        states = self.wait_for(lambda: self._states_settled(base))
        self.assertEqual(states["local"]["state"], "ok")
        self.assertEqual(states["remote"]["state"], "error")
        self.assertTrue(states["remote"]["error"])
        self.assertEqual(states["local"]["error"], "")
        body = json.loads(self.get(base, "/api/logs/local").read())
        self.assertIn("alive", [line["text"] for line in body["lines"]])

    def _states_settled(self, base: str):
        states = self.states(base)
        if states.get("local", {}).get("state") == "ok" and states.get("remote", {}).get("state") == "error":
            return states
        return None

    def test_pause_and_resume(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config("fixture")
        self.assertTrue(self.wait_for(lambda: self.states(base)["fixture-tail"]["state"] == "ok"))
        paused = json.loads(self.post(base, "/api/logs/fixture-tail/pause", '{"paused": true}').read())
        self.assertEqual(paused["state"], "paused")
        self.assertTrue(self.states(base)["fixture-tail"]["paused"])
        resumed = json.loads(self.post(base, "/api/logs/fixture-tail/pause", '{"paused": false}').read())
        self.assertEqual(resumed["state"], "connecting")
        self.assertTrue(self.wait_for(lambda: self.states(base)["fixture-tail"]["state"] == "ok"))

    # -- push fallback ---------------------------------------------------
    def test_push_ingest_bounded_sheds_and_rejects_oversized_batch(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([{
            "id": "shipper", "transport": "push", "ingest_queue_lines": 3,
            "ingest_max_batch": 2, "max_lines": 10,
        }])
        self.assertEqual(self.states(base)["shipper"]["state"], "ok")
        self.post(base, "/api/logs/shipper/pause", '{"paused": true}')
        first = json.loads(self.post(base, "/api/logs/shipper/ingest", "p1\np2\n").read())
        self.assertEqual(first, {"accepted": 2, "dropped": 0})
        second = json.loads(self.post(base, "/api/logs/shipper/ingest", "p3\np4\n").read())
        self.assertEqual(second, {"accepted": 1, "dropped": 1})  # queue bound 3
        with self.assertRaises(HTTPError) as caught:
            self.post(base, "/api/logs/shipper/ingest", "a\nb\nc\n")
        self.assertEqual(caught.exception.code, 413)
        self.assertGreaterEqual(self.states(base)["shipper"]["drops"], 1)
        self.post(base, "/api/logs/shipper/pause", '{"paused": false}')
        body = self.wait_for(lambda: (
            lambda payload: payload if len(payload["lines"]) == 3 else None
        )(json.loads(self.get(base, "/api/logs/shipper").read())))
        self.assertEqual([line["text"] for line in body["lines"]], ["p1", "p2", "p3"])

    def test_sources_report_last_line_age(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([{"id": "shipper", "transport": "push", "max_lines": 10}])
        self.post(base, "/api/logs/shipper/ingest", "fresh line\n")
        row = self.wait_for(lambda: (
            lambda r: r if r.get("last_line_age_s") is not None else None
        )(self.states(base)["shipper"]))
        self.assertEqual(row["last_line"], "fresh line")
        self.assertIsNotNone(row["last_line_at"])
        self.assertLess(row["last_line_age_s"], 60)

    def test_ingest_on_pull_source_is_409(self) -> None:
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config("fixture")
        with self.assertRaises(HTTPError) as caught:
            self.post(base, "/api/logs/fixture-tail/ingest", "x\n")
        self.assertEqual(caught.exception.code, 409)

    # -- canonical sources[] contract ------------------------------------
    def test_normalize_reads_canonical_keys_and_derives_fallback(self) -> None:
        spec = logs.normalize({
            "name": "upstream-app-prod", "site": "office", "transport": "sse",
            "endpoint": "http://192.0.2.28:8787/api/logs/stream?source=upstream-app-prod",
            "auth": {"token_ref": "AGENTS_WEB_TOKEN", "header": "X-Agents-Token",
                     "scheme": "header"},
            "scrollback_lines": 200, "latency_budget_ms": 2000,
        })
        self.assertEqual(spec["name"], "upstream-app-prod")
        self.assertEqual(spec["id"], "upstream-app-prod")
        self.assertEqual(spec["transport"], "sse")
        self.assertEqual(spec["scrollback_lines"], 200)
        self.assertEqual(spec["backlog_lines"], 200)
        self.assertEqual(spec["auth"], {"token_ref": "AGENTS_WEB_TOKEN",
                                        "header": "X-Agents-Token", "scheme": "header"})
        self.assertEqual(spec["fallback"]["transport"], "http-tail")
        self.assertTrue(spec["fallback"]["endpoint"].endswith(
            "/api/logs/tail?source=upstream-app-prod"))

    def test_normalize_maps_578_aliases_to_canonical(self) -> None:
        spec = logs.normalize({
            "id": "legacy", "url": "http://127.0.0.1:9/stream?source=legacy",
            "transport": "pull", "auth": {"type": "bearer", "token_env": "T"},
            "backlog_lines": 42,
        })
        self.assertEqual(spec["name"], "legacy")
        self.assertEqual(spec["endpoint"], "http://127.0.0.1:9/stream?source=legacy")
        self.assertEqual(spec["transport"], "sse")
        self.assertEqual(spec["scrollback_lines"], 42)
        self.assertEqual(spec["auth"], {"token_ref": "T", "header": "Authorization",
                                        "scheme": "bearer"})

    def test_site_scoped_entry_loads_only_at_owning_site(self) -> None:
        self.write_config([{
            "id": "office-only", "site": "office", "scope": "site",
            "transport": "http-tail", "endpoint": "http://127.0.0.1:9/tail",
        }])
        self.assertEqual([spec["id"] for spec in logs.load_sources(self.home, site="office")],
                         ["office-only"])
        self.assertEqual(logs.load_sources(self.home, site="home"), [])

    def _two_site_config(self) -> None:
        self.write_config([
            {"id": "portable", "transport": "file", "path": str(self.fixture_log)},
            {"id": "office-only", "label": "Office only", "site": "office",
             "scope": "site", "transport": "http-tail",
             "endpoint": "http://127.0.0.1:9/tail"},
        ])

    def test_site_scoped_entry_listed_at_other_site_without_follower(self) -> None:
        self._two_site_config()
        with mock.patch.dict(os.environ, {"AGENTS_SITE": "home", "AGENTS_LOCATION": "home"}):
            registry = logs.registry(self.home)
            payload = registry.sources_payload()
            rows = {row["id"]: row for row in payload["sources"]}
            self.assertEqual(sorted(rows), ["office-only", "portable"])
            placeholder = rows["office-only"]
            self.assertEqual(placeholder["state"], "error")
            self.assertEqual(placeholder["error"], "only available at site office")
            self.assertEqual(placeholder["available_at"], "office")
            self.assertEqual(placeholder["label"], "Office only")
            self.assertEqual(placeholder["transport"], "http-tail")
            self.assertEqual([item["id"] for item in payload["sources"]],
                             ["office-only", "portable"])
            # Listed, never probed: no Source, no follower thread for the foreign entry.
            self.assertEqual(sorted(registry._sources), ["portable"])
            self.assertNotIn("office-only", registry._specs)
            with self.assertRaises(logs.UnknownSource) as caught:
                registry.get("office-only")
            self.assertIn("only available at site office", str(caught.exception))

    def test_site_scoped_entry_is_live_at_owning_site(self) -> None:
        self._two_site_config()
        with mock.patch.dict(os.environ, {"AGENTS_SITE": "office", "AGENTS_LOCATION": "office"}):
            registry = logs.registry(self.home)
            rows = {row["id"]: row for row in registry.sources_payload()["sources"]}
            self.assertIn("office-only", rows)
            self.assertNotIn("available_at", rows["office-only"])
            self.assertEqual(sorted(registry._sources), ["office-only", "portable"])

    def test_http_log_sources_lists_foreign_site_placeholder(self) -> None:
        self._two_site_config()
        host, port = self.serve()
        base = f"http://{host}:{port}"
        with mock.patch.dict(os.environ, {"AGENTS_SITE": "home", "AGENTS_LOCATION": "home"}):
            payload = json.loads(self.get(base, "/api/logs/sources").read())
            self.assertEqual([row["id"] for row in payload["sources"]],
                             ["office-only", "portable"])
            placeholder = payload["sources"][0]
            self.assertEqual(placeholder["available_at"], "office")
            self.assertEqual(placeholder["state"], "error")
            with self.assertRaises(HTTPError) as err:
                self.get(base, "/api/logs/office-only")
            self.assertEqual(err.exception.code, 404)
            body = json.loads(err.exception.read().decode("utf-8"))
            self.assertIn("only available at site office", body["error"])

    def test_reading_site_prefers_agents_site_then_location(self) -> None:
        with mock.patch.dict(
                os.environ, {"AGENTS_SITE": "home", "AGENTS_LOCATION": "office"}):
            self.assertEqual(logs.reading_site(), "home")
        with mock.patch.dict(
                os.environ, {"AGENTS_LOCATION": "office"}, clear=True):
            self.assertEqual(logs.reading_site(), "office")

    def test_http_tail_polls_with_offset_and_resumes(self) -> None:
        calls = {"n": 0}

        class Remote(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                calls["n"] += 1
                body = json.dumps({
                    "source": "office", "offset": 100 * calls["n"],
                    "lines": [f"office-{calls['n']}"],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        remote = ThreadingHTTPServer(("127.0.0.1", 0), Remote)
        remote.daemon_threads = True
        threading.Thread(target=remote.serve_forever, daemon=True).start()
        self.addCleanup(remote.shutdown)
        self.addCleanup(remote.server_close)
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([{
            "name": "office", "site": "office", "transport": "http-tail",
            "endpoint": f"http://127.0.0.1:{remote.server_address[1]}/api/logs/tail?source=office",
            "poll_ms": 50, "scrollback_lines": 5, "backoff_ms": [50],
        }])
        body = self.wait_for(lambda: (
            lambda payload: payload if len(payload["lines"]) >= 2 else None
        )(json.loads(self.get(base, "/api/logs/office").read())))
        self.assertEqual([line["text"] for line in body["lines"][:2]],
                         ["office-1", "office-2"])
        entry = [row for row in self.states(base).values() if row["name"] == "office"][0]
        self.assertEqual(entry["transport"], "http-tail")
        self.assertEqual(entry["endpoint"],
                         f"http://127.0.0.1:{remote.server_address[1]}/api/logs/tail?source=office")

    def test_sse_reads_scrollback_then_live_batches(self) -> None:
        class Remote(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'event: scrollback\ndata: {"offset": 10, "lines": ["boot-1", "boot-2"]}\n\n'
                )
                self.wfile.flush()
                self.wfile.write(b'data: {"offset": 20, "lines": ["live-1"]}\n\n')
                self.wfile.flush()
                time.sleep(0.5)

        remote = ThreadingHTTPServer(("127.0.0.1", 0), Remote)
        remote.daemon_threads = True
        threading.Thread(target=remote.serve_forever, daemon=True).start()
        self.addCleanup(remote.shutdown)
        self.addCleanup(remote.server_close)
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([{
            "name": "office", "site": "office", "transport": "sse",
            "endpoint": f"http://127.0.0.1:{remote.server_address[1]}/api/logs/stream?source=office",
            "scrollback_lines": 5, "backoff_ms": [50],
        }])
        body = self.wait_for(lambda: (
            lambda payload: payload if len(payload["lines"]) >= 3 else None
        )(json.loads(self.get(base, "/api/logs/office").read())))
        self.assertEqual([line["text"] for line in body["lines"][:3]],
                         ["boot-1", "boot-2", "live-1"])
        self.assertTrue(self.wait_for(
            lambda: self.states(base)["office"]["state"] == "ok"))

    def test_pull_source_reports_ok_while_stream_is_still_open(self) -> None:
        class Remote(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'event: scrollback\ndata: {"offset": 10, "lines": ["open-1"]}\n\n'
                )
                self.wfile.flush()
                time.sleep(2.0)  # long-lived follow: the reader never returns

        remote = ThreadingHTTPServer(("127.0.0.1", 0), Remote)
        remote.daemon_threads = True
        threading.Thread(target=remote.serve_forever, daemon=True).start()
        self.addCleanup(remote.shutdown)
        self.addCleanup(remote.server_close)
        base = f"http://127.0.0.1:{self.serve()[1]}"
        self.write_config([{
            "name": "office", "site": "office", "transport": "sse",
            "endpoint": f"http://127.0.0.1:{remote.server_address[1]}/api/logs/stream?source=office",
            "scrollback_lines": 5, "backoff_ms": [50],
        }])
        self.assertTrue(self.wait_for(
            lambda: self.states(base)["office"]["state"] == "ok", timeout=1.5))

    def test_shipped_config_does_not_pull_its_own_registry_route(self) -> None:
        import urllib.parse
        shipped = Path(__file__).resolve().parents[2] / "system/config/log-sources.json"
        for row in json.loads(shipped.read_text())["sources"]:
            if str(row.get("transport") or "").lower() not in ("pull", "sse"):
                continue
            own = f"/api/logs/{row.get('id') or row.get('name')}/stream"
            self.assertNotEqual(urllib.parse.urlsplit(row["endpoint"]).path, own,
                                f"{row.get('id')}: a reader must not pull its own registry route")


if __name__ == "__main__":
    unittest.main()
