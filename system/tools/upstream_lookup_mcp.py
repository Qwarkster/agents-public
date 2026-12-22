"""Stdio MCP server exposing the read-only UpstreamService lookup tools.

The upstream_search lane cannot call UpstreamService directly: its ``url`` tool cannot set
auth headers, cannot POST ``/list`` and blocks loopback.  This server gives the
lane exactly four deterministic lookups and nothing else -- no generic HTTP, no
shell and no database tool.

The functions themselves live in the UpstreamApp checkout
(``services/upstream_lookup.py``) and are loaded **by path**, so there is one
implementation, always the project's current one.  Credentials are the app's
existing encrypted Upstream settings resolved by ``appsys.ot_base``
(``get_api_url`` / ``build_auth_headers``); nothing is copied into the lane's
environment.

Run manually for testing::

    /home/user/projects/upstream-app/.venv/bin/python system/tools/upstream_lookup_mcp.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "upstream-lookup", "version": "0.1.0"}
DEFAULT_PROJECT_PATH = Path("/home/user/projects/upstream-app")
MODULE_RELATIVE_PATH = Path("services") / "upstream_lookup.py"

TOOLS = [
    {
        "name": "record_customer_search",
        "description": (
            "Resolve an UpstreamService customer name to id/name candidates. "
            "status is match, ambiguous or no_match."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer": {"type": "string", "description": "customer name to look up"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["customer"],
        },
    },
    {
        "name": "record_last_order",
        "description": (
            "Exactly one order - the customer's newest sales order "
            "(header fields only). Use record_orders_for_customer for two or "
            "more orders or any explicit count."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer": {"type": "string", "description": "customer name"},
            },
            "required": ["customer"],
        },
    },
    {
        "name": "record_orders_for_customer",
        "description": (
            "A customer's sales orders, newest first; open orders only unless "
            "include_closed is true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer": {"type": "string", "description": "customer name"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                "include_closed": {"type": "boolean", "default": False},
            },
            "required": ["customer"],
        },
    },
    {
        "name": "record_order_detail",
        "description": "One sales order's header plus line items, by document number.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_no": {"type": "integer", "description": "sales order document number"},
            },
            "required": ["doc_no"],
        },
    },
]


def project_path() -> Path:
    return Path(os.environ.get("UPSTREAM_APP_PROJECT_PATH") or DEFAULT_PROJECT_PATH).expanduser()


def load_lookup_module(path: Path | str | None = None) -> Any:
    """Import ``services/upstream_lookup.py`` from the UpstreamApp checkout by path.

    The checkout is put first on ``sys.path`` and used as the working directory
    so the module's ``appsys``/``models`` imports and the encrypted credential
    store resolve exactly as they do inside the app.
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
    spec = importlib.util.spec_from_file_location("upstream_lookup_tool", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _arguments(params: Dict[str, Any]) -> Dict[str, Any]:
    return params if isinstance(params, dict) else {}


class LookupServer:
    def __init__(self, module: Any):
        self.module = module
        self._dispatch: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            "record_customer_search": self._customer_search,
            "record_last_order": self._last_order,
            "record_orders_for_customer": self._orders_for_customer,
            "record_order_detail": self._order_detail,
        }
        required = {
            "record_customer_search": "customer_search",
            "record_last_order": "last_order_for_customer",
            "record_orders_for_customer": "orders_for_customer",
            "record_order_detail": "order_detail",
        }
        missing = [f"{name}->{func}" for name, func in required.items() if not hasattr(module, func)]
        if missing:
            raise AttributeError("upstream_lookup is missing: " + ", ".join(missing))

    # -- read-only surface -------------------------------------------------
    def _customer(self, params: Dict[str, Any]) -> str:
        customer = params.get("customer") or params.get("name") or ""
        if not str(customer).strip():
            raise ValueError("customer is required")
        return str(customer)

    def _customer_search(self, params: Dict[str, Any]) -> Any:
        limit = int(params.get("limit") or 10)
        return self.module.customer_search(self._customer(params), limit=limit)

    def _last_order(self, params: Dict[str, Any]) -> Any:
        return self.module.last_order_for_customer(self._customer(params))

    def _orders_for_customer(self, params: Dict[str, Any]) -> Any:
        limit = int(params.get("limit") or 10)
        include_closed = bool(params.get("include_closed", False))
        return self.module.orders_for_customer(
            self._customer(params), limit=limit, include_closed=include_closed
        )

    def _order_detail(self, params: Dict[str, Any]) -> Any:
        if params.get("doc_no") in (None, ""):
            raise ValueError("doc_no is required")
        return self.module.order_detail(params["doc_no"])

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
                name = params.get("name")
                handler = self._dispatch.get(str(name))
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
    print(f"[upstream-lookup] project={path}", file=sys.stderr, flush=True)
    protocol_out = sys.stdout
    # The UpstreamApp imports print environment chatter to stdout; the MCP wire
    # protocol owns that stream, so everything else goes to stderr.
    sys.stdout = sys.stderr
    server = LookupServer(load_lookup_module(path))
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
