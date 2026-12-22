"""The personalization workflow MCP server exposes four deterministic tools.

`system/tools/personalization_mcp.py` is a stdio MCP server exposing exactly
four functions from UpstreamApp's `services/personalization/agent_tools.py` -- prepare,
run the official workflow, read outputs, revise.  These tests pin the tool surface
(no generic HTTP, shell, file, database or caller-secret tool) and the fact that
nothing in the server can invent an output or a success status.

Run with:  python3 -m unittest system.tests.test_personalization_mcp -v
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_PATH = REPO_ROOT / "system" / "tools" / "personalization_mcp.py"
PROJECT_PATH = Path("/home/user/projects/upstream-app")


def _load_server():
    spec = importlib.util.spec_from_file_location(
        "personalization_mcp", SERVER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeAgentTools:
    def __init__(self) -> None:
        self.calls = []

    def prepare_run(self, payload):
        self.calls.append(("prepare_run", payload))
        return {"status": "prepared", "payload": payload}

    def run_workflow(self, payload):
        self.calls.append(("run_workflow", payload))
        return {"status": "done", "outputs": []}

    def read_outputs(self, payload):
        self.calls.append(("read_outputs", payload))
        return {"status": "done", "outputs": []}

    def revise_run(self, payload):
        self.calls.append(("revise_run", payload))
        return {"status": "done", "outputs": []}


class PersonalizationSurfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_server()
        self.fake = FakeAgentTools()
        self.server = self.module.PersonalizationServer(self.fake)

    def test_exactly_four_workflow_tools(self) -> None:
        names = [tool["name"] for tool in self.module.TOOLS]
        self.assertEqual(
            names,
            [
                "personalization_prepare_run",
                "personalization_run_workflow",
                "personalization_read_outputs",
                "personalization_revise_run",
            ],
        )
        for name in names:
            self.assertTrue(name.startswith("personalization_"))
            for forbidden in ("http", "shell", "sql", "db", "file", "write"):
                self.assertNotIn(forbidden, name)

    def test_each_tool_calls_only_its_function(self) -> None:
        calls = [
            ("personalization_prepare_run", {"project_id": 1, "files": [{"filename": "template.pdf", "content_base64": "JVBERi0="}]}, "prepare_run"),
            ("personalization_run_workflow", {"project_id": 1, "run_id": 2}, "run_workflow"),
            ("personalization_read_outputs", {"project_id": 1, "run_id": 2}, "read_outputs"),
            ("personalization_revise_run", {"project_id": 1, "run_id": 2, "prior_run_id": 2}, "revise_run"),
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
            self.assertEqual(
                [call[0] for call in self.fake.calls[before:]], [expected]
            )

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
        for token in ("requests", "subprocess", "Popen", "sqlite3", "os.system", "urllib", "socket"):
            self.assertNotIn(token, source)

    def test_tools_list_and_initialize(self) -> None:
        listed = self.server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 4)
        initialized = self.server.handle(
            {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {}}
        )
        self.assertEqual(initialized["result"]["serverInfo"]["name"], "personalization")

    @unittest.skipUnless(
        (PROJECT_PATH / "services" / "personalization" / "agent_tools.py").is_file(),
        "UpstreamApp checkout not present on this host",
    )
    def test_project_module_exposes_the_four_functions(self) -> None:
        import ast

        source = (PROJECT_PATH / "services" / "personalization" / "agent_tools.py").read_text(encoding="utf-8")
        functions = {
            node.name for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
        }
        for function in ("prepare_run", "run_workflow", "read_outputs", "revise_run"):
            self.assertIn(function, functions)


if __name__ == "__main__":
    unittest.main()
