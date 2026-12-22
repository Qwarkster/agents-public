"""Stdio MCP server exposing the deterministic personalization workflow tools.

The ``personalization-service`` lane cannot run shell or generic HTTP tools and
still needs to prepare a job folder, run the official ``personalization-template``
workflow and read the generated PDFs.  This server gives the lane exactly four
deterministic workflow operations and nothing else -- no generic shell, HTTP,
file or database tool.

The functions themselves live in the UpstreamApp checkout
(``services/personalization/agent_tools.py``) and are loaded **by path**, so
there is one implementation and it is always the checkout's current one.  No
caller secret or customer data is read or copied here.

Run manually for testing::

    /home/user/projects/upstream-app/.venv/bin/python system/tools/personalization_mcp.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "personalization", "version": "0.1.0"}
DEFAULT_PROJECT_PATH = Path("/home/user/projects/upstream-app")
MODULE_RELATIVE_PATH = Path("services") / "personalization" / "agent_tools.py"

_FILE_ITEM = {
    "type": "object",
    "properties": {
        "filename": {"type": "string"},
        "role": {"type": "string", "enum": ["pdf", "font", "names", "other"]},
        "content_type": {"type": "string"},
        "size_bytes": {"type": "integer", "minimum": 0},
        "sha256": {"type": "string"},
        "content_base64": {"type": "string"},
    },
    "required": ["filename", "content_base64"],
}

_SETTINGS = {
    "type": "object",
    "properties": {
        "text_colour": {"type": "string"},
        "min_pt": {"type": "number"},
        "max_pt": {"type": "number"},
        "case": {"type": "string", "enum": ["upper", "title", "lower", "none"]},
        "margin_pct": {"type": "number"},
        "y_baseline": {"type": "number"},
        "output_flags": {
            "type": "array",
            "items": {"type": "string", "enum": ["laser", "digital"]},
        },
    },
}

TOOLS = [
    {
        "name": "personalization_prepare_run",
        "description": (
            "Validate a personalization run payload and copy the official "
            "personalization-template into the job folder for the project, "
            "writing the uploaded input files and resolving the font. Returns "
            "the prepared folder and input manifest; it does not generate PDFs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "integer"},
                "project_name": {"type": "string"},
                "run_id": {"type": "integer"},
                "template_key": {"type": "string"},
                "template_version": {"type": "string"},
                "instructions": {"type": "string"},
                "settings": _SETTINGS,
                "feedback": {"type": "string"},
                "files": {"type": "array", "items": _FILE_ITEM, "minItems": 1},
            },
            "required": [
                "project_id",
                "project_name",
                "run_id",
                "template_key",
                "template_version",
                "files",
            ],
        },
    },
    {
        "name": "personalization_run_workflow",
        "description": (
            "Run the official personalization-template workflow "
            "(generate.py or generate_from_proof.py) for a prepared run and "
            "return the output PDF manifest (label, filename, content type, "
            "size and SHA-256). It never fabricates an output or success."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "integer"},
                "run_id": {"type": "integer"},
                "driver": {
                    "type": "string",
                    "enum": ["auto", "generate", "proof"],
                    "default": "auto",
                },
            },
            "required": ["project_id", "run_id"],
        },
    },
    {
        "name": "personalization_read_outputs",
        "description": (
            "Read the generated output PDFs for a completed run, validate "
            "them against the contract (PDF only; laser needs one combined "
            "output, digital needs a per-name PDF) and return them with "
            "content_base64 for UpstreamApp to store and serve."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "integer"},
                "run_id": {"type": "integer"},
                "settings": _SETTINGS,
            },
            "required": ["project_id", "run_id"],
        },
    },
    {
        "name": "personalization_revise_run",
        "description": (
            "Prepare and run a revised personalization run from the prior "
            "run folder and feedback (with optional changed instructions, "
            "settings or files), writing a new run folder and returning the "
            "revised output PDFs. Prior run outputs are never overwritten "
            "and no PDF is edited in place."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "integer"},
                "run_id": {"type": "integer"},
                "prior_run_id": {"type": "integer"},
                "feedback": {"type": "string"},
                "instructions": {"type": "string"},
                "settings": _SETTINGS,
                "files": {"type": "array", "items": _FILE_ITEM},
            },
            "required": ["project_id", "run_id", "prior_run_id"],
        },
    },
]


def project_path() -> Path:
    return Path(os.environ.get("UPSTREAM_APP_PROJECT_PATH") or DEFAULT_PROJECT_PATH).expanduser()


def load_agent_tools_module(path: Path | str | None = None) -> Any:
    """Import ``services/personalization/agent_tools.py`` by path.

    The checkout is put first on ``sys.path`` and used as the working directory
    so the module's ``services`` imports resolve exactly as they do inside the
    app.
    """
    root = Path(path) if path is not None else project_path()
    module_path = root / MODULE_RELATIVE_PATH
    if not module_path.is_file():
        raise FileNotFoundError(
            f"{module_path} is missing: the UpstreamApp checkout is behind nextdev"
        )
    root_text = str(root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    if Path.cwd() != root:
        os.chdir(root)
    spec = importlib.util.spec_from_file_location("personalization_agent_tools", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _arguments(params: Dict[str, Any]) -> Dict[str, Any]:
    return params if isinstance(params, dict) else {}


class PersonalizationServer:
    TOOL_FUNCTIONS = {
        "personalization_prepare_run": "prepare_run",
        "personalization_run_workflow": "run_workflow",
        "personalization_read_outputs": "read_outputs",
        "personalization_revise_run": "revise_run",
    }

    def __init__(self, module: Any):
        self.module = module
        missing = [
            f"{name}->{func}"
            for name, func in self.TOOL_FUNCTIONS.items()
            if not callable(getattr(module, func, None))
        ]
        if missing:
            raise AttributeError("personalization agent_tools is missing: " + ", ".join(missing))
        self._dispatch: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            name: getattr(module, func)
            for name, func in self.TOOL_FUNCTIONS.items()
        }

    # -- protocol ----------------------------------------------------------
    def handle(self, request: dict) -> dict | None:
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params") or {}
        if request_id is None:
            return None  # notification
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                name = str(params.get("name"))
                handler = self._dispatch.get(name)
                if handler is None:
                    return self.text_response(
                        request_id, f"unknown tool: {name}", is_error=True
                    )
                payload = handler(_arguments(params.get("arguments")))
                return self.text_response(
                    request_id, json.dumps(payload, default=str)
                )
            else:
                return self.error(request_id, -32601, f"method not found: {method}")
        except Exception as exc:  # tool failures are reported, not raised
            return self.text_response(
                request_id, f"{type(exc).__name__}: {exc}", is_error=True
            )
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def error(self, request_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    @staticmethod
    def text(value: str, is_error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": value}], "isError": is_error}

    @classmethod
    def text_response(cls, request_id, value: str, is_error: bool = False) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": cls.text(value, is_error)}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path = project_path()
    if "--project-path" in argv:
        path = Path(argv[argv.index("--project-path") + 1]).expanduser()
    print(f"[personalization] project={path}", file=sys.stderr, flush=True)
    protocol_out = sys.stdout
    # The UpstreamApp imports print environment chatter to stdout; the MCP wire
    # protocol owns that stream, so everything else goes to stderr.
    sys.stdout = sys.stderr
    server = PersonalizationServer(load_agent_tools_module(path))
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                response = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }
            else:
                response = server.handle(request)
            if response is not None:
                protocol_out.write(json.dumps(response) + "\n")
                protocol_out.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
