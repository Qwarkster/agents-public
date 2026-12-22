"""The deterministic Upstream lookup tool stays read-only (no home lane wiring).

`system/tools/upstream_lookup_mcp.py` is a stdio MCP server exposing exactly four
functions from UpstreamApp's `services/upstream_lookup.py`.  These tests pin the tool
surface (no generic HTTP, no shell, no DB) and the fact that nothing in the
server can write to UpstreamService.  The `upstream_search` lane itself is office-only and
is not registered in this (home) registry: see `test_service_agent_config.py`,
which guards the 2026-11-29 removal.

Run with:  python3 -m unittest system.tests.test_upstream_lookup_mcp -v
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_PATH = REPO_ROOT / "system" / "tools" / "upstream_lookup_mcp.py"
PROJECT_PATH = Path("/home/user/projects/upstream-app")


def _load_server():
    spec = importlib.util.spec_from_file_location("upstream_lookup_mcp", SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLookup:
    def __init__(self) -> None:
        self.calls = []

    def customer_search(self, name, limit=10):
        self.calls.append(("customer_search", name, limit))
        return {"status": "match", "query": name, "matches": [{"id": 7, "name": name}]}

    def last_order_for_customer(self, name):
        self.calls.append(("last_order_for_customer", name))
        return {"status": "ok", "customer": {"id": 7, "name": name}, "order": {"doc_no": 12345}}

    def orders_for_customer(self, name, limit=10, include_closed=False):
        self.calls.append(("orders_for_customer", name, limit, include_closed))
        return {"status": "ok", "orders": []}

    def order_detail(self, doc_no):
        self.calls.append(("order_detail", doc_no))
        return {"status": "ok", "doc_no": doc_no, "lines": []}


class LookupSurfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_server()
        self.fake = FakeLookup()
        self.server = self.module.LookupServer(self.fake)

    def test_exactly_four_read_only_tools(self) -> None:
        names = [tool["name"] for tool in self.module.TOOLS]
        self.assertEqual(
            names,
            [
                "record_customer_search",
                "record_last_order",
                "record_orders_for_customer",
                "record_order_detail",
            ],
        )
        for name in names:
            for forbidden in ("http", "shell", "sql", "db", "file", "write"):
                self.assertNotIn(forbidden, name)

    def test_each_tool_calls_only_its_lookup_function(self) -> None:
        calls = [
            ("record_customer_search", {"customer": "example-customer"}, "customer_search"),
            ("record_last_order", {"customer": "example-customer"}, "last_order_for_customer"),
            ("record_orders_for_customer", {"customer": "example-customer"}, "orders_for_customer"),
            ("record_order_detail", {"doc_no": 12345}, "order_detail"),
        ]
        for tool_name, arguments, expected in calls:
            before = len(self.fake.calls)
            response = self.server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                }
            )
            self.assertFalse(response["result"]["isError"])
            self.assertEqual([call[0] for call in self.fake.calls[before:]], [expected])

    def test_unknown_tool_is_an_error_and_performs_no_call(self) -> None:
        response = self.server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "http_get", "arguments": {"url": "http://127.0.0.1"}},
            }
        )
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(self.fake.calls, [])

    def test_server_has_no_network_shell_or_db_plumbing(self) -> None:
        source = SERVER_PATH.read_text(encoding="utf-8")
        for token in ("requests", "subprocess", "Popen", "sqlite3", "os.system", "urllib"):
            self.assertNotIn(token, source)

    @unittest.skipUnless(
        (PROJECT_PATH / "services" / "upstream_lookup.py").is_file(),
        "UpstreamApp checkout not present on this host",
    )
    def test_project_module_is_read_only_and_exposes_the_four_functions(self) -> None:
        import ast

        source = (PROJECT_PATH / "services" / "upstream_lookup.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
        for function in (
            "customer_search",
            "last_order_for_customer",
            "orders_for_customer",
            "order_detail",
        ):
            self.assertIn(function, functions)
        for forbidden in ("put_request", "delete_request"):
            self.assertNotIn(forbidden, source)
        self.assertIn("get_request", source)
        self.assertIn("post_request", source)


if __name__ == "__main__":
    unittest.main()
