"""GET /api/tools contract tests: roles, capability sheets, recipes, sources.

Run with:  python3 -m unittest system.tests.test_web_tools -v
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

from agentsctl import tools, web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]

INDEX = """# Agent capabilities

| Agent | Role | Type | Summary | Full sheet |
|---|---|---|---|---|
| `alpha` | First role | Lead | Owns **alpha** work. | [alpha](agents/alpha/CAPABILITIES.md) |
| `beta` | Second role | Worker | Does beta work. | [beta](agents/beta/CAPABILITIES.md) |
"""

ALPHA_SHEET = """# alpha — capabilities

**Role:** First role. **Reports to:** `main`.

## What I do

- Run alpha work and read [docs](https://example.com).

## Skills and tools

- Tool A
- Tool B

## Boundaries

- Never run <script>alert(1)</script>.

## Hand off to

- `beta`

## Extra notes

- Keep this in extras.
"""

BETA_SHEET = """# beta — capabilities

**Role:** Second role.

## Purpose

- Do beta work.

## Non-goals

- Not alpha.

## Allowed actions

- Use beta tools.

## Hand off to

- `alpha`
"""

RECIPES = {
    "version": 1,
    "recipes": [
        {
            "id": "digest",
            "area": "orientation",
            "when": "Start a run.",
            "command": "./agentsctl digest --json",
            "output": "one JSON object",
            "source": "org/WORKFLOWS.md",
            "detect": ["gh issue list"],
        },
        {
            "id": "tools-index",
            "area": "tooling",
            "when": "Check the recipe catalog.",
            "command": "./agentsctl tools index",
            "output": "one line per recipe",
            "source": "this catalog",
            "detect": ["jq"],
        },
    ],
}


class WebToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        (self.home / "org").mkdir(parents=True, exist_ok=True)
        (self.home / "agents" / "alpha").mkdir(parents=True, exist_ok=True)
        (self.home / "agents" / "beta").mkdir(parents=True, exist_ok=True)
        (self.home / "system" / "agentsctl").mkdir(parents=True, exist_ok=True)
        (self.home / "org" / "CAPABILITIES.md").write_text(INDEX, encoding="utf-8")
        (self.home / "agents" / "alpha" / "CAPABILITIES.md").write_text(
            ALPHA_SHEET, encoding="utf-8"
        )
        (self.home / "agents" / "beta" / "CAPABILITIES.md").write_text(
            BETA_SHEET, encoding="utf-8"
        )
        (self.home / "system" / "agentsctl" / "tool_recipes.json").write_text(
            json.dumps(RECIPES), encoding="utf-8"
        )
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
        bound = type("BoundHandler", bases, {"settings": settings, "org": None})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str, token: str | None = None):
        request = Request(url, headers={"X-Agents-Token": token} if token else {})
        return self._opener.open(request, timeout=5)

    def payload(self, path: str = "/api/tools", token: str | None = None) -> dict:
        with self.get(self.serve(token=token) + path, token=token) as response:
            return json.loads(response.read().decode("utf-8"))

    def post(self, path: str) -> None:
        request = Request(
            self.serve() + path,
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        self._opener.open(request, timeout=5)

    # -- contract --------------------------------------------------------
    def test_payload_is_a_stable_inventory_of_roles_capabilities_and_recipes(self) -> None:
        body = self.payload()

        self.assertTrue(body["ok"])
        self.assertEqual(body["api_version"], 1)
        self.assertEqual(body["version"], 1)
        self.assertIsNone(body["area"])
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["role_count"], 2)
        self.assertEqual(body["errors"], [])
        self.assertEqual(
            body["sources"],
            {
                "index": "org/CAPABILITIES.md",
                "sheets": "agents/<name>/CAPABILITIES.md",
                "recipes": "system/agentsctl/tool_recipes.json",
            },
        )
        self.assertIn("org/CAPABILITIES.md", body["source"])
        self.assertIn("agents/<name>/CAPABILITIES.md", body["source"])
        self.assertIn("system/agentsctl/tool_recipes.json", body["source"])
        self.assertEqual([role["name"] for role in body["roles"]], ["alpha", "beta"])

        alpha = body["roles"][0]
        self.assertEqual(alpha["role"], "First role")
        self.assertEqual(alpha["type"], "Lead")
        self.assertEqual(alpha["summary"], "Owns **alpha** work.")
        self.assertEqual(alpha["sheet"], "agents/alpha/CAPABILITIES.md")
        self.assertEqual(alpha["source"], alpha["sheet"])
        self.assertTrue(alpha["available"])
        self.assertFalse(alpha["truncated"])
        self.assertEqual(alpha["error"], "")
        self.assertIn("<strong>Role:</strong>", alpha["preamble"])
        self.assertNotIn("<h1>", alpha["preamble"])
        self.assertEqual(
            [(item["key"], item["title"]) for item in alpha["capabilities"]],
            [
                ("what", "What I do"),
                ("tools", "Skills and tools"),
                ("boundaries", "Boundaries"),
                ("handoffs", "Hand off to"),
                ("extra", "Extra notes"),
            ],
        )
        self.assertIn('href="https://example.com"', alpha["capabilities"][0]["html"])
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", alpha["capabilities"][2]["html"])
        self.assertNotIn("<script>", json.dumps(body))

        beta = body["roles"][1]
        self.assertEqual(
            [item["key"] for item in beta["capabilities"]],
            ["what", "boundaries", "tools", "handoffs"],
        )

        expected_index = tools.index_payload(RECIPES["recipes"])
        for key in ("version", "area", "count", "recipes"):
            self.assertEqual(body[key], expected_index[key])

    def test_area_filter_mirrors_tools_index_semantics(self) -> None:
        body = self.payload("/api/tools?area=tooling")
        expected = tools.index_payload(RECIPES["recipes"], "tooling")
        self.assertEqual(body["area"], "tooling")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["recipes"], expected["recipes"])
        self.assertEqual([recipe["id"] for recipe in body["recipes"]], ["tools-index"])
        self.assertEqual(body["role_count"], 2)

        alias = self.payload("/api/capabilities?area=missing")
        self.assertEqual(alias["area"], "missing")
        self.assertEqual(alias["count"], 0)
        self.assertEqual(alias["recipes"], [])
        self.assertEqual(alias["role_count"], 2)

    def test_missing_sheet_is_reported_per_role_and_reads_are_live(self) -> None:
        gamma_dir = self.home / "agents" / "gamma"
        gamma_dir.mkdir()
        with (self.home / "org" / "CAPABILITIES.md").open("a", encoding="utf-8") as handle:
            handle.write(
                "| `gamma` | Third role | Worker | No sheet yet. | "
                "[gamma](agents/gamma/CAPABILITIES.md) |\n"
            )
        base = self.serve()
        with self.get(base + "/api/tools") as response:
            first = json.loads(response.read().decode("utf-8"))
        gamma = first["roles"][2]
        self.assertEqual(gamma["name"], "gamma")
        self.assertFalse(gamma["available"])
        self.assertEqual(gamma["capabilities"], [])
        self.assertEqual(gamma["preamble"], "")
        self.assertIn("agents/gamma/CAPABILITIES.md", gamma["error"])
        self.assertEqual(first["errors"], [])

        (self.home / "agents" / "alpha" / "CAPABILITIES.md").write_text(
            ALPHA_SHEET.replace("- Tool A", "- Live tool A"), encoding="utf-8"
        )
        with self.get(base + "/api/tools") as response:
            second = json.loads(response.read().decode("utf-8"))
        self.assertIn("Live tool A", second["roles"][0]["capabilities"][1]["html"])

    def test_missing_index_and_invalid_catalog_degrade_without_changing_shape(self) -> None:
        (self.home / "org" / "CAPABILITIES.md").unlink()
        (self.home / "system" / "agentsctl" / "tool_recipes.json").write_text(
            "{not json", encoding="utf-8"
        )
        body = self.payload()
        for key in (
            "ok", "api_version", "version", "source", "sources", "area", "count",
            "role_count", "roles", "recipes", "errors",
        ):
            self.assertIn(key, body)
        self.assertEqual(body["roles"], [])
        self.assertEqual(body["role_count"], 0)
        self.assertEqual(body["recipes"], [])
        self.assertEqual(body["count"], 0)
        self.assertTrue(any("org/CAPABILITIES.md" in item for item in body["errors"]))
        self.assertTrue(
            any("system/agentsctl/tool_recipes.json" in item for item in body["errors"])
        )

    def test_secrets_and_symlinked_sheets_are_never_returned(self) -> None:
        secret = "TOP-SECRET-VALUE-12345"
        (self.home / "secret.md").write_text(f"# secret\n\n{secret}\n", encoding="utf-8")
        (self.home / "copilot.env").write_text(f"AGENTS_SMTP_PASSWORD={secret}\n", encoding="utf-8")
        (self.home / "agents" / "alpha" / "CAPABILITIES.md").unlink()
        (self.home / "agents" / "alpha" / "CAPABILITIES.md").symlink_to(
            self.home / "secret.md"
        )
        # A crafted index link must not redirect reads outside the canonical sheet path.
        (self.home / "org" / "CAPABILITIES.md").write_text(
            INDEX.replace(
                "[alpha](agents/alpha/CAPABILITIES.md)", "[alpha](copilot.env)"
            ),
            encoding="utf-8",
        )
        body = self.payload()
        self.assertNotIn(secret, json.dumps(body))
        alpha = body["roles"][0]
        self.assertEqual(alpha["sheet"], "agents/alpha/CAPABILITIES.md")
        self.assertFalse(alpha["available"])
        self.assertIn("agents/alpha/CAPABILITIES.md", alpha["error"])

    def test_endpoint_is_read_only_and_panel_token_gated(self) -> None:
        base = self.serve(token="secret-token", lan=True)
        for path in ("/api/tools", "/api/capabilities"):
            with self.subTest(path=path):
                with self.assertRaises(HTTPError) as caught:
                    self.get(base + path)
                self.assertEqual(caught.exception.code, 401)
                with self.get(base + path, token="secret-token") as response:
                    self.assertEqual(response.status, 200)

        with self.assertRaises(HTTPError) as caught:
            self.post("/api/tools")
        self.assertEqual(caught.exception.code, 404)

        first = self.payload()
        second = self.payload()
        self.assertEqual(first, second)

    def test_real_checkout_inventory_is_complete(self) -> None:
        body = self.payload_for_root()
        self.assertEqual(body["errors"], [])
        self.assertGreater(body["role_count"], 0)
        membership = {role["name"] for role in body["roles"]}
        self.assertTrue({"ops", "frontend", "main", "pm"}.issubset(membership))
        self.assertTrue(all(role["available"] for role in body["roles"]))
        self.assertTrue(all(role["capabilities"] for role in body["roles"]))
        self.assertEqual(
            body["recipes"], tools.index_payload(tools.load_recipes())["recipes"]
        )

    def payload_for_root(self) -> dict:
        from agentsctl import tools_inventory

        return tools_inventory.inventory_payload(ROOT)


if __name__ == "__main__":
    unittest.main()
