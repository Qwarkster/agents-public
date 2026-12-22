"""Provider service store, secret handling and global active switch tests.

Run with:  python3 -m unittest system.tests.test_providers -v
"""

from __future__ import annotations

import json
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

from agentsctl import db, providers, restart as restart_mod, web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

DEEPSEEK_KEY = "test-deepseek-key-123456"
OPENSCALE_KEY = "test-openscale-plan-key-654321"
EXTRA_KEY = "test-extra-provider-key-777"
ORIGINAL_ENV = (
    "# Provider configuration for Copilot CLI.\n"
    "COPILOT_PROVIDER_TYPE=anthropic\n"
    "COPILOT_PROVIDER_BASE_URL=https://api.deepseek.com/anthropic\n"
    f"COPILOT_PROVIDER_API_KEY={DEEPSEEK_KEY}\n"
    "COPILOT_MODEL=deepseek-flash\n"
    "COPILOT_PROVIDER_MAX_PROMPT_TOKENS=840000\n"
    "COPILOT_PROVIDER_MAX_OUTPUT_TOKENS=384000\n"
    "\n"
    "# --- Email notifications ---\n"
    "AGENTS_SMTP_PASSWORD=mail-secret-should-stay\n"
    "# trailing comment\n"
)


class ProviderTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state_dir = self.root / "host-state"
        self.env_file = self.home / "copilot.env"
        self.env_file.write_text(ORIGINAL_ENV, encoding="utf-8")
        self.env_file.chmod(0o600)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_PROVIDER_STATE_DIR": str(self.state_dir)},
        )
        self.settings.ensure_dirs()

    def update_service(self, service_id: str, **fields) -> dict:
        payload = {
            "name": "OpenScale Unlimited",
            "provider_type": "anthropic",
            "base_url": "https://api.openscale.so/anthropic",
            "model": "deepseek/deepseek-v4.1-flash",
            "max_prompt_tokens": 664568,
            "max_output_tokens": 384000,
        }
        payload.update(fields)
        return providers.save_service(self.settings, payload, service_id)


class ProviderStoreTests(ProviderTestBase):
    def test_seed_is_default_off_and_preserves_live_env(self) -> None:
        before = self.env_file.read_bytes()
        status = providers.status(self.settings)
        self.assertEqual(self.env_file.read_bytes(), before)
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(status["active_id"], "deepseek-direct")
        self.assertEqual(status["state"], "healthy")
        services = {service["id"]: service for service in status["services"]}
        self.assertEqual(set(services), {"deepseek-direct", "openscale-unlimited"})
        direct = services["deepseek-direct"]
        self.assertTrue(direct["active"])
        self.assertTrue(direct["has_key"])
        self.assertEqual(direct["model"], "deepseek-flash")
        openscale = services["openscale-unlimited"]
        self.assertFalse(openscale["active"])
        self.assertFalse(openscale["has_key"])
        self.assertEqual(openscale["name"], "OpenScale Unlimited")
        self.assertEqual(openscale["base_url"], "https://api.openscale.so/anthropic")
        self.assertEqual(openscale["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(
            (openscale["max_prompt_tokens"], openscale["max_output_tokens"]),
            (664568, 384000),
        )
        effective = status["effective"]
        self.assertEqual(effective["model"], "deepseek-flash")
        self.assertTrue(effective["has_key"])
        # Store lives host-side (outside the checkout), mode 0600.
        store_file = self.state_dir / "providers.json"
        self.assertTrue(store_file.is_file())
        self.assertEqual(store_file.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.home / "providers.json").exists())
        # No key or key fragment leaves the module through a public payload.
        blob = json.dumps(status)
        for secret in (DEEPSEEK_KEY, OPENSCALE_KEY):
            self.assertNotIn(secret, blob)
        self.assertNotIn("api_key", blob)

    def test_service_crud_preserves_key_when_omitted_and_clears_on_request(self) -> None:
        result = providers.save_service(self.settings, {
            "name": "Custom Anthropic",
            "provider_type": "openai",
            "base_url": "https://example.test/v1",
            "model": "model-a",
            "models": ["model-a", "model-b"],
            "max_prompt_tokens": 100000,
            "max_output_tokens": 20000,
            "api_key": EXTRA_KEY,
        })
        service = result["service"]
        self.assertEqual(service["id"], "custom-anthropic")
        self.assertTrue(service["has_key"])
        self.assertIn("model-b", service["models"])
        self.assertNotIn(EXTRA_KEY, json.dumps(result))

        # Editing without re-entering the key preserves it.
        updated = providers.save_service(self.settings, {"name": "Renamed"}, service["id"])
        self.assertTrue(updated["service"]["has_key"])
        self.assertEqual(updated["service"]["name"], "Renamed")
        stored = json.loads((self.state_dir / "providers.json").read_text(encoding="utf-8"))
        found = next(item for item in stored["services"] if item["id"] == service["id"])
        self.assertEqual(found["api_key"], EXTRA_KEY)

        # Model changes extend the selectable list; a custom model id is accepted.
        custom = providers.save_service(self.settings, {"model": "model-c"}, service["id"])
        self.assertIn("model-c", custom["service"]["models"])
        self.assertIn("model-b", custom["service"]["models"])

        # Clearing the key is explicit and supported.
        cleared = providers.save_service(self.settings, {"clear_key": True}, service["id"])
        self.assertFalse(cleared["service"]["has_key"])
        stored = json.loads((self.state_dir / "providers.json").read_text(encoding="utf-8"))
        found = next(item for item in stored["services"] if item["id"] == service["id"])
        self.assertEqual(found["api_key"], "")

        removed = providers.delete_service(self.settings, service["id"])
        self.assertNotIn(service["id"], {item["id"] for item in removed["services"]})
        with self.assertRaises(LookupError):
            providers.delete_service(self.settings, service["id"])
        with self.assertRaises(RuntimeError):
            providers.delete_service(self.settings, "deepseek-direct")

    def test_service_validation_rejects_bad_fields(self) -> None:
        base = {
            "name": "Bad",
            "provider_type": "anthropic",
            "base_url": "https://example.test",
            "model": "model-a",
            "max_prompt_tokens": 10,
            "max_output_tokens": 10,
        }
        for patch in (
            {"provider_type": "gemini"},
            {"base_url": "ftp://example.test"},
            {"model": "bad model"},
            {"max_prompt_tokens": 0},
            {"max_output_tokens": "nope"},
            {"api_key": "key with spaces"},
            {"name": ""},
        ):
            with self.subTest(patch=patch):
                with self.assertRaises(providers.ProviderError):
                    providers.save_service(self.settings, {**base, **patch})

    def test_activate_requires_key_atomic_apply_backup_and_rollback(self) -> None:
        original_bytes = self.env_file.read_bytes()
        with self.assertRaisesRegex(providers.ProviderError, "no API key"):
            providers.activate(self.settings, {"service_id": "openscale-unlimited"})
        self.assertEqual(self.env_file.read_bytes(), original_bytes)
        self.assertEqual(providers.status(self.settings)["backups"], [])

        self.update_service("openscale-unlimited", api_key=OPENSCALE_KEY)
        result = providers.activate(
            self.settings,
            {"service_id": "openscale-unlimited", "model": "deepseek/deepseek-v4.1-flash"},
        )
        self.assertTrue(result["applied"])
        self.assertNotIn(OPENSCALE_KEY, json.dumps(result))
        self.assertNotIn(DEEPSEEK_KEY, json.dumps(result))
        self.assertEqual(result["active"]["id"], "openscale-unlimited")
        self.assertEqual(result["effective"]["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(result["effective"]["base_url"], "https://api.openscale.so/anthropic")
        self.assertEqual(result["state"], "pending_restart")
        self.assertTrue(result["restart_required"] is False)
        self.assertTrue(result["restart_pending"]["queued"])
        self.assertIn("provider switch", result["restart_pending"]["reason"])
        self.assertEqual(result["effective"]["max_output_tokens"], 384000)
        self.assertEqual(result["effective"]["max_prompt_tokens"], 664568)

        text = self.env_file.read_text(encoding="utf-8")
        values = {}
        for line in text.splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key] = value
        self.assertEqual(values["COPILOT_PROVIDER_TYPE"], "anthropic")
        self.assertEqual(values["COPILOT_PROVIDER_BASE_URL"], "https://api.openscale.so/anthropic")
        self.assertEqual(values["COPILOT_MODEL"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(values["COPILOT_PROVIDER_API_KEY"], OPENSCALE_KEY)
        self.assertEqual(values["COPILOT_PROVIDER_MAX_PROMPT_TOKENS"], "664568")
        self.assertEqual(values["COPILOT_PROVIDER_MAX_OUTPUT_TOKENS"], "384000")
        self.assertEqual(values["AGENTS_SMTP_PASSWORD"], "mail-secret-should-stay")
        self.assertIn("# trailing comment", text)
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)

        backups = result["backups"]
        self.assertEqual(len(backups), 1)
        backup_files = list((self.state_dir / "backups").iterdir())
        self.assertEqual(len(backup_files), 1)
        self.assertEqual(backup_files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup_files[0].read_bytes(), original_bytes)
        self.assertFalse(backup_files[0].is_relative_to(self.home))

        rolled = providers.rollback(self.settings, {})
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(self.env_file.read_bytes(), original_bytes)
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(rolled["active_id"], "deepseek-direct")
        self.assertEqual(rolled["effective"]["model"], "deepseek-flash")
        self.assertTrue(rolled["restart_pending"]["queued"])
        request_file = self.settings.runtime_dir / "restart.request"
        if request_file.is_file():
            asks = request_file.read_text(encoding="utf-8")
            self.assertIn("rollback", asks)
        blob = json.dumps(rolled)
        self.assertNotIn(OPENSCALE_KEY, blob)
        self.assertNotIn(DEEPSEEK_KEY, blob)

    def test_activate_with_custom_model_records_it_and_refuses_unknown_service(self) -> None:
        self.update_service("openscale-unlimited", api_key=OPENSCALE_KEY)
        result = providers.activate(
            self.settings,
            {"service_id": "openscale-unlimited", "model": "deepseek/deepseek-v5"},
        )
        self.assertEqual(result["active"]["model"], "deepseek/deepseek-v5")
        self.assertIn("deepseek/deepseek-v5", result["active"]["models"])
        with self.assertRaises(LookupError):
            providers.activate(self.settings, {"service_id": "missing"})


class FakeResponse:
    def __init__(self, body: dict, status: int = 200):
        self.status = status
        self._body = json.dumps(body).encode("utf-8")
        self.closed = False

    def getcode(self):
        return self.status

    def read(self, size: int = -1) -> bytes:
        return self._body[:size] if size is not None and size >= 0 else self._body

    def close(self):
        self.closed = True


class WebProvidersTests(ProviderTestBase):
    def setUp(self) -> None:
        super().setUp()
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        conn.close()
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()

    def serve(self, *, settings: Settings | None = None, lan: bool = False) -> str:
        settings = settings or self.settings
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": settings, "org": None})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def request(self, method: str, url: str, payload: dict | None = None,
                headers: dict | None = None) -> tuple[int, bytes]:
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers = {**(headers or {}), "Content-Type": "application/json"}
        request = Request(url, data=data, method=method, headers=headers or {})
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read() or b"{}"

    def get(self, url: str, headers: dict | None = None) -> tuple[int, bytes]:
        return self.request("GET", url, headers=headers)

    def post(self, url: str, payload: dict, headers: dict | None = None) -> tuple[int, bytes]:
        return self.request("POST", url, payload, headers)

    def test_status_and_html_never_expose_secrets_and_default_off(self) -> None:
        before = self.env_file.read_bytes()
        base = self.serve()
        code, raw = self.get(base + "/api/providers")
        self.assertEqual(code, 200)
        status = json.loads(raw)
        self.assertEqual(status["active_id"], "deepseek-direct")
        self.assertEqual(self.env_file.read_bytes(), before)
        text = raw.decode("utf-8")
        self.assertNotIn(DEEPSEEK_KEY, text)
        self.assertNotIn(OPENSCALE_KEY, text)
        code, page = self.get(base + "/")
        self.assertEqual(code, 200)
        html = page.decode("utf-8")
        self.assertIn('id="providers-panel" data-panel="providers" data-name="Providers"', html)
        self.assertIn("function initProviders(", html)
        self.assertNotIn(DEEPSEEK_KEY, html)
        self.assertNotIn(OPENSCALE_KEY, html)

    def test_api_crud_test_activate_rollback_never_leak_secret_or_audit_it(self) -> None:
        base = self.serve()
        code, raw = self.post(base + "/api/providers/services", {
            "name": "No Key Service",
            "provider_type": "openai",
            "base_url": "https://example.test/v1",
            "model": "model-z",
            "max_prompt_tokens": 1000,
            "max_output_tokens": 1000,
        })
        self.assertEqual(code, 200)
        created = json.loads(raw)["service"]
        self.assertFalse(created["has_key"])
        code, raw = self.post(base + "/api/providers/activate", {"service_id": created["id"]})
        self.assertEqual(code, 400)
        self.assertIn("no API key", raw.decode("utf-8"))
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), ORIGINAL_ENV)

        code, raw = self.post(base + f"/api/providers/services/{created['id']}", {
            "api_key": EXTRA_KEY,
        })
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["service"]["has_key"])
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))

        captured: list[Request] = []

        def fake_open(request, timeout):
            captured.append(request)
            return FakeResponse({"data": [{"id": "model-z"}], "echo": EXTRA_KEY})

        with mock.patch.object(providers, "_open", side_effect=fake_open):
            code, raw = self.post(base + f"/api/providers/services/{created['id']}/test", {})
        self.assertEqual(code, 200)
        tested = json.loads(raw)
        self.assertTrue(tested["ok"])
        self.assertEqual(tested["models_count"], 1)
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))
        self.assertEqual(captured[0].headers.get("Authorization"), f"Bearer {EXTRA_KEY}")
        self.assertEqual(tested["probe"], "models")

        def failing_open(request, timeout):
            raise HTTPError(
                request.full_url, 401, "Unauthorized", {}, FakeResponse({"error": EXTRA_KEY})
            )

        with mock.patch.object(providers, "_open", side_effect=failing_open):
            code, raw = self.post(base + f"/api/providers/services/{created['id']}/test", {})
        self.assertEqual(code, 200)
        failed = json.loads(raw)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["status"], 401)
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))

        code, raw = self.post(base + "/api/providers/activate", {
            "service_id": created["id"], "model": "model-z",
        })
        self.assertEqual(code, 200)
        activated = json.loads(raw)
        self.assertTrue(activated["applied"])
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))
        self.assertIn(f"COPILOT_MODEL=model-z", self.env_file.read_text(encoding="utf-8"))
        self.assertIn(f"COPILOT_PROVIDER_API_KEY={EXTRA_KEY}", self.env_file.read_text(encoding="utf-8"))
        self.assertTrue(self.env_file.stat().st_mode & 0o777 == 0o600)

        code, raw = self.post(base + "/api/providers/rollback", {})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["rolled_back"])
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), ORIGINAL_ENV)

        code, raw = self.post(base + f"/api/providers/services/{created['id']}/delete", {})
        self.assertEqual(code, 200)
        remaining = {item["id"] for item in json.loads(raw)["services"]}
        self.assertNotIn(created["id"], remaining)

        conn = db.connect(self.settings.db_path)
        try:
            rows = conn.execute("SELECT action, detail_json FROM audit").fetchall()
        finally:
            conn.close()
        audit_text = "\n".join(row["detail_json"] for row in rows)
        actions = {row["action"] for row in rows}
        self.assertIn("provider.activated", actions)
        self.assertIn("provider.rolled_back", actions)
        for secret in (DEEPSEEK_KEY, OPENSCALE_KEY, EXTRA_KEY):
            self.assertNotIn(secret, audit_text)

    def test_models_406_falls_back_to_a_one_token_messages_probe(self) -> None:
        base = self.serve()
        code, raw = self.post(base + "/api/providers/services", {
            "name": "OpenScale style gateway",
            "provider_type": "anthropic",
            "base_url": "https://gateway.test/anthropic",
            "model": "deepseek/deepseek-v4.1-flash",
            "max_prompt_tokens": 840000,
            "max_output_tokens": 180000,
            "api_key": EXTRA_KEY,
        })
        self.assertEqual(code, 200)
        service_id = json.loads(raw)["service"]["id"]
        captured: list[Request] = []

        def gateway(request, timeout):
            captured.append(request)
            if request.get_method() == "GET":
                raise HTTPError(
                    request.full_url,
                    406,
                    "Not Acceptable",
                    {},
                    FakeResponse({"error": "Only HTML requests are supported here"}),
                )
            return FakeResponse({"id": "msg_1", "type": "message"})

        with mock.patch.object(providers, "_open", side_effect=gateway):
            code, raw = self.post(base + f"/api/providers/services/{service_id}/test", {})
        self.assertEqual(code, 200)
        tested = json.loads(raw)
        self.assertTrue(tested["ok"])
        self.assertEqual(tested["status"], 200)
        self.assertEqual(tested["probe"], "messages")
        self.assertEqual(tested["url"], "https://gateway.test/anthropic/v1/messages")
        self.assertIn("GET /v1/models HTTP 406", tested["detail"])
        self.assertIn("POST /v1/messages HTTP 200", tested["detail"])
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))
        self.assertEqual([r.get_method() for r in captured], ["GET", "POST"])
        probe = captured[1]
        self.assertEqual(probe.full_url, "https://gateway.test/anthropic/v1/messages")
        self.assertEqual(probe.headers.get("X-api-key"), EXTRA_KEY)
        self.assertEqual(json.loads(probe.data.decode("utf-8"))["max_tokens"], 1)

    def test_messages_probe_failure_reports_its_status_and_hides_the_body(self) -> None:
        base = self.serve()
        code, raw = self.post(base + "/api/providers/services", {
            "name": "OpenScale style gateway",
            "provider_type": "anthropic",
            "base_url": "https://gateway.test/anthropic",
            "model": "deepseek/deepseek-v4.1-flash",
            "max_prompt_tokens": 840000,
            "max_output_tokens": 180000,
            "api_key": EXTRA_KEY,
        })
        self.assertEqual(code, 200)
        service_id = json.loads(raw)["service"]["id"]

        def gateway(request, timeout):
            if request.get_method() == "GET":
                raise HTTPError(request.full_url, 406, "Not Acceptable", {}, FakeResponse({}))
            raise HTTPError(
                request.full_url, 401, "Unauthorized", {}, FakeResponse({"error": EXTRA_KEY})
            )

        with mock.patch.object(providers, "_open", side_effect=gateway):
            code, raw = self.post(base + f"/api/providers/services/{service_id}/test", {})
        self.assertEqual(code, 200)
        tested = json.loads(raw)
        self.assertFalse(tested["ok"])
        self.assertEqual(tested["status"], 401)
        self.assertEqual(tested["probe"], "messages")
        self.assertIn("POST /v1/messages HTTP 401", tested["detail"])
        self.assertNotIn(EXTRA_KEY, raw.decode("utf-8"))

    def test_new_endpoints_require_panel_token_for_lan_peer(self) -> None:
        token = "panel-secret-token"
        settings = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_PROVIDER_STATE_DIR": str(self.state_dir),
                "AGENTS_WEB_TOKEN": token,
            },
        )
        base = self.serve(settings=settings, lan=True)
        code, raw = self.get(base + "/api/providers")
        self.assertEqual(code, 401)
        self.assertNotIn(DEEPSEEK_KEY, raw.decode("utf-8"))
        code, raw = self.get(base + "/api/providers", {"X-Agents-Token": token})
        self.assertEqual(code, 200)
        self.assertNotIn(DEEPSEEK_KEY, raw.decode("utf-8"))
        code, _ = self.post(base + "/api/providers/activate", {"service_id": "openscale-unlimited"})
        self.assertEqual(code, 401)
        code, _ = self.post(
            base + "/api/providers/activate",
            {"service_id": "openscale-unlimited"},
            {"X-Agents-Token": token},
        )
        self.assertEqual(code, 400)

    def test_cross_origin_provider_write_is_refused(self) -> None:
        base = self.serve()
        before = self.env_file.read_bytes()
        code, raw = self.post(
            base + "/api/providers/activate",
            {"service_id": "deepseek-direct"},
            {"Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)
        self.assertIn(b"cross-origin", raw)
        self.assertEqual(self.env_file.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
