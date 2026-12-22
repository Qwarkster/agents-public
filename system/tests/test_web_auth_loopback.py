"""Panel auth: loopback peers never need the token, LAN peers always do.

A ``AGENTS_WEB_TOKEN`` used to gate *every* request, so a token in
``copilot.env`` locked the human out of their own panel at ``127.0.0.1``.
The panel token is a LAN boundary, not a same-host one.

Run with:  python3 -m unittest system.tests.test_web_auth_loopback -v
"""

from __future__ import annotations

import email.message
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

TOKEN = "panel-token"


def _settings(home: Path, token: str | None) -> Settings:
    return Settings(home=home, file_env={}, env={"AGENTS_WEB_TOKEN": token} if token else {})


def _handler(home: Path, token: str | None, peer: str, headers: dict | None = None):
    handler = object.__new__(web.Handler)
    handler.settings = _settings(home, token)
    handler.headers = email.message.Message()
    for key, value in (headers or {}).items():
        handler.headers[key] = value
    handler.client_address = (peer, 54321)
    return handler


class PeerClassificationTests(unittest.TestCase):
    def test_loopback_addresses(self) -> None:
        for peer in ("127.0.0.1", "127.0.0.5", "::1", "::ffff:127.0.0.1", "::1%lo"):
            self.assertTrue(web.ip_is_loopback(peer), peer)

    def test_non_loopback_addresses(self) -> None:
        for peer in ("192.168.1.20", "10.0.2.100", "8.8.8.8", "2001:db8::1", "", None, "garbage"):
            self.assertFalse(web.ip_is_loopback(peer), peer)

    def test_token_required_only_off_loopback(self) -> None:
        self.assertFalse(web.panel_token_required("127.0.0.1", TOKEN))
        self.assertTrue(web.panel_token_required("192.168.1.20", TOKEN))
        # No configured token means nothing is gated anywhere.
        self.assertFalse(web.panel_token_required("192.168.1.20", None))


class PanelAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loopback_is_token_free(self) -> None:
        self.assertTrue(_handler(self.home, TOKEN, "127.0.0.1")._panel_ok({}))
        self.assertTrue(_handler(self.home, TOKEN, "::1")._panel_ok({}))
        self.assertTrue(_handler(self.home, TOKEN, "127.0.0.1")._logs_ok())

    def test_lan_peer_needs_the_token(self) -> None:
        bare = _handler(self.home, TOKEN, "192.168.1.20")
        self.assertFalse(bare._panel_ok({}))
        self.assertFalse(bare._logs_ok())
        self.assertFalse(bare._panel_ok({"token": ["wrong"]}))

    def test_lan_peer_with_the_token(self) -> None:
        header = _handler(self.home, TOKEN, "192.168.1.20", {"X-Agents-Token": TOKEN})
        self.assertTrue(header._panel_ok({}))
        self.assertTrue(header._logs_ok())
        self.assertTrue(_handler(self.home, TOKEN, "192.168.1.20")._panel_ok({"token": [TOKEN]}))
        bearer = _handler(self.home, TOKEN, "192.168.1.20", {"Authorization": f"Bearer {TOKEN}"})
        self.assertTrue(bearer._panel_ok({}))

    def test_unconfigured_token_gates_nothing(self) -> None:
        self.assertTrue(_handler(self.home, None, "192.168.1.20")._panel_ok({}))


class LoopbackServeTests(unittest.TestCase):
    """The real listener on loopback answers a bare request when a token is set."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def test_bare_loopback_request_is_served(self) -> None:
        settings = _settings(self.home, TOKEN)
        settings.ensure_dirs()
        bound = type("BoundHandler", (web.Handler,), {"settings": settings, "org": None})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.httpd.server_address[1]}/api/health"
        with self._opener.open(Request(url), timeout=5) as response:
            self.assertEqual(200, response.status)


if __name__ == "__main__":
    unittest.main()
