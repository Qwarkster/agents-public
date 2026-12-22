"""GET/PUT /api/notes contract tests: host-local store, rev guard, caps, auth.

Run with:  python3 -m unittest system.tests.test_web_notes -v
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

from agentsctl import notes, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402


def note(note_id: str, title: str = "t", body: str = "b", updated_at: str = "2026-12-09T01:02:03Z") -> dict:
    return {"id": note_id, "title": title, "body": body, "updated_at": updated_at}


class WebNotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"agents": {"alpha": {"role": "Alpha role"}}, "projects": {}, "schedules": []}), encoding="utf-8")
        self.org = Org.load(config)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    @property
    def store(self) -> Path:
        return self.home / "runtime" / "notes.json"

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

    def stop(self, base: str | None = None) -> None:
        httpd = self._servers.pop()
        httpd.shutdown()
        httpd.server_close()
        if base is not None:
            self.assertNotIn(httpd.server_address[1], base)

    def get(self, url: str, token: str | None = None):
        headers = {"X-Agents-Token": token} if token else {}
        return self._opener.open(Request(url, headers=headers), timeout=5)

    def put(self, url: str, payload, *, token: str | None = None, extra_headers: dict | None = None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Agents-Token"] = token
        headers.update(extra_headers or {})
        request = Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="PUT"
        )
        return self._opener.open(request, timeout=5)

    def put_status(self, url: str, payload, **kwargs) -> tuple[int, dict]:
        try:
            with self.put(url, payload, **kwargs) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    # -- read ------------------------------------------------------------
    def test_empty_store_reads_as_empty_document(self) -> None:
        base = self.serve()
        with self.get(base + "/api/notes") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(
                json.loads(response.read()), {"notes": [], "rev": 0, "saved_at": None}
            )
        self.assertFalse(self.store.exists(), "a read must not create the store")

    def test_document_survives_a_restart(self) -> None:
        base = self.serve()
        payload = {"notes": [note("n1", "Groceries", "- milk")], "rev": 0}
        with self.put(base + "/api/notes", payload) as response:
            saved = json.loads(response.read())
        self.assertEqual(saved["rev"], 1)
        self.assertIsNotNone(saved["saved_at"])
        self.stop()

        restarted = self.serve()
        with self.get(restarted + "/api/notes") as response:
            self.assertEqual(json.loads(response.read()), saved)
        self.assertTrue(self.store.exists())
        leftovers = [p.name for p in self.store.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_rev_increments_and_stale_rev_returns_current_document(self) -> None:
        base = self.serve()
        url = base + "/api/notes"
        first = json.loads(self.put(url, {"notes": [note("n1")], "rev": 0}).read())
        second = json.loads(self.put(url, {"notes": [note("n1"), note("n2")], "rev": 1}).read())
        self.assertEqual((first["rev"], second["rev"]), (1, 2))

        status, body = self.put_status(url, {"notes": [note("n1")], "rev": 1})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "rev_mismatch")
        self.assertEqual(body["rev"], 2)
        self.assertEqual([item["id"] for item in body["notes"]], ["n1", "n2"])
        self.assertEqual(body["saved_at"], second["saved_at"])
        with self.get(url) as response:
            self.assertEqual(json.loads(response.read()), second)

    # -- validation ------------------------------------------------------
    def test_invalid_payloads_are_rejected_with_400(self) -> None:
        base = self.serve()
        url = base + "/api/notes"
        cases = {
            "notes not a list": {"notes": {"a": 1}, "rev": 0},
            "rev missing": {"notes": []},
            "rev a bool": {"notes": [], "rev": True},
            "note not an object": {"notes": ["x"], "rev": 0},
            "id missing": {"notes": [{"title": "t", "body": "b"}], "rev": 0},
            "id blank": {"notes": [note("  ")], "rev": 0},
            "duplicate ids": {"notes": [note("dup"), note("dup")], "rev": 0},
            "body not a string": {"notes": [{"id": "n1", "body": 7}], "rev": 0},
            "bad updated_at": {"notes": [note("n1", updated_at="yesterday")], "rev": 0},
        }
        for label, payload in cases.items():
            with self.subTest(label=label):
                status, body = self.put_status(url, payload)
                self.assertEqual(status, 400, body)
                self.assertTrue(body["error"])
        self.assertFalse(self.store.exists(), "rejected writes must not create the store")

    def test_put_body_must_be_a_json_object(self) -> None:
        base = self.serve()
        request = Request(
            base + "/api/notes",
            data=b"[]",
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with self.assertRaises(HTTPError) as caught:
            self._opener.open(request, timeout=5)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("object", json.loads(caught.exception.read())["error"])

    def test_caps_reject_with_413(self) -> None:
        base = self.serve()
        url = base + "/api/notes"

        status, body = self.put_status(
            url, {"notes": [note(f"n{i}") for i in range(notes.MAX_NOTES + 1)], "rev": 0}
        )
        self.assertEqual(status, 413, body)
        self.assertIn(str(notes.MAX_NOTES), body["error"])

        big = "x" * (notes.MAX_BODY_BYTES + 1)
        status, body = self.put_status(url, {"notes": [note("big", body=big)], "rev": 0})
        self.assertEqual(status, 413, body)

        # 50 notes x 3000 bytes clears the count and per-body caps but not the doc cap.
        wide = [note(f"w{i}", body="y" * 3000) for i in range(notes.MAX_NOTES)]
        status, body = self.put_status(url, {"notes": wide, "rev": 0})
        self.assertEqual(status, 413, body)
        self.assertIn(str(notes.MAX_DOC_BYTES), body["error"])

        self.assertFalse(self.store.exists(), "rejected writes must not publish a document")

    def test_body_exactly_at_the_cap_is_accepted(self) -> None:
        base = self.serve()
        exact = "z" * notes.MAX_BODY_BYTES
        status, body = self.put_status(
            base + "/api/notes", {"notes": [note("edge", body=exact)], "rev": 0}, token=None
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["notes"][0]["body"], exact)

    # -- corrupt store ---------------------------------------------------
    def test_corrupt_store_degrades_to_503_and_is_never_overwritten(self) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        self.store.write_text("{not json", encoding="utf-8")
        base = self.serve()

        with self.assertRaises(HTTPError) as caught:
            self.get(base + "/api/notes")
        self.assertEqual(caught.exception.code, 503)
        body = json.loads(caught.exception.read())
        self.assertEqual(body["error"], "notes_store_corrupt")
        self.assertIn("recovery", body["detail"])

        status, body = self.put_status(base + "/api/notes", {"notes": [note("n1")], "rev": 0})
        self.assertEqual(status, 503, body)
        self.assertEqual(self.store.read_text(encoding="utf-8"), "{not json")

    def test_corrupt_note_shape_is_reported_not_500(self) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        self.store.write_text(json.dumps({"notes": [{"title": "no id"}], "rev": 1}), encoding="utf-8")
        base = self.serve()
        with self.assertRaises(HTTPError) as caught:
            self.get(base + "/api/notes")
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(json.loads(caught.exception.read())["error"], "notes_store_corrupt")

    # -- auth / origin ---------------------------------------------------
    def test_write_uses_the_existing_post_gate(self) -> None:
        payload = {"notes": [note("n1")], "rev": 0}
        lan = self.serve(token="secret", lan=True)

        status, body = self.put_status(lan + "/api/notes", payload)
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"], "unauthorized")
        status, body = self.put_status(lan + "/api/notes", payload, token="secret")
        self.assertEqual(status, 200, body)

    def test_loopback_write_needs_no_token(self) -> None:
        base = self.serve(token="secret")
        status, body = self.put_status(base + "/api/notes", {"notes": [], "rev": 0})
        self.assertEqual(status, 200, body)

    def test_cross_origin_write_is_refused(self) -> None:
        base = self.serve()
        status, body = self.put_status(
            base + "/api/notes",
            {"notes": [note("n1")], "rev": 0},
            extra_headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403, body)
        self.assertFalse(self.store.exists())

        status, body = self.put_status(
            base + "/api/notes", {"notes": [note("n1")], "rev": 0}, extra_headers={"Origin": base}
        )
        self.assertEqual(status, 200, body)

    def test_no_cors_headers_are_exposed(self) -> None:
        base = self.serve()
        with self.get(base + "/api/notes") as response:
            exposed = [name for name in response.headers if name.lower().startswith("access-control-")]
        self.assertEqual(exposed, [])


if __name__ == "__main__":
    unittest.main()
