"""Stdio MCP server exposing agent memory.

Run directly for testing; no agent wires it into the CLI (``mcp_config`` is null
for every agent), so ``agents/main/mcp.json`` was removed as inert::

    python3 -m agentsctl.memory_mcp --agent main

Tools: memory_search, memory_write, memory_note, memory_facts, memory_state.
Scoping comes from ``AGENTS_MEMORY_AGENT`` (default ``main``): an agent can read
its own facts and shared facts, never another agent's.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import db
from . import memory as memory_store
from . import shadow
from .config import Org, Settings

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "agents-memory", "version": "0.1.0"}

TOOLS = [
    {
        "name": "memory_search",
        "description": (
            "Search durable agent memory: your own facts, shared org facts and "
            "journal entries. Use this before asking a human for context you may already have."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "words to look for"},
                "scope": {"type": "string", "enum": ["auto", "agent", "shared"], "default": "auto"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_write",
        "description": (
            "Store a durable fact worth recalling in future runs (a convention, decision, "
            "credential location, gotcha). Do not store narration of the current run."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "short stable key, e.g. build.tooling"},
                "value": {"type": "string", "description": "the fact, one sentence"},
                "scope": {"type": "string", "enum": ["agent", "shared"], "default": "agent"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.7},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "memory_note",
        "description": "Append a note to today's journal for this agent (episodic memory).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "memory_facts",
        "description": "Read the raw facts file for your agent or for the whole org.",
        "inputSchema": {
            "type": "object",
            "properties": {"scope": {"type": "string", "enum": ["agent", "shared"], "default": "agent"}},
        },
    },
    {
        "name": "memory_state",
        "description": (
            "Read or update your working state: current focus and open loops. "
            "Call with no arguments to read."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "set_focus": {"type": "string"},
                "add_loop": {"type": "string"},
                "close_loop": {"type": "string", "description": "substring of a loop to close"},
            },
        },
    },
]


class MemoryServer:
    def __init__(self, settings: Settings, agent: str, profile_dir: Path, conn):
        self.settings = settings
        self.agent = agent
        self.profile_dir = Path(profile_dir)
        self.conn = conn

    # -- protocol --------------------------------------------------------
    def handle(self, request: dict):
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
                result = self.call_tool(params.get("name"), params.get("arguments") or {})
            else:
                return self.error(request_id, -32601, f"method not found: {method}")
        except Exception as exc:  # tool failures are reported, not raised
            return self.error(request_id, -32603, f"{type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def error(self, request_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    @staticmethod
    def text(value: str, is_error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": value}], "isError": is_error}

    # -- tools -----------------------------------------------------------
    def call_tool(self, name: str | None, arguments: dict) -> dict:
        if name == "memory_search":
            results = memory_store.search(
                self.conn,
                self.settings.home,
                self.profile_dir,
                self.agent,
                str(arguments.get("query") or ""),
                limit=int(arguments.get("limit") or 10),
                scope=str(arguments.get("scope") or "auto"),
            )
            try:
                org = Org.load(self.settings.org_config_path)
                memory_shadow = any(
                    org.shadow_stage(name) for name in shadow.MEMORY_STAGES
                )
            except Exception:
                memory_shadow = False
            if memory_shadow:
                shadow.record_memory_search(
                    self.settings.home,
                    self.agent,
                    results,
                    session=os.environ.get("AGENTS_RUN_ID", ""),
                    message_id=os.environ.get("AGENTS_MESSAGE_ID", ""),
                    source="memory_search",
                )
            if not results:
                return self.text("no matches")
            lines = [
                f"[{item['scope']}] {item['key']}: {item['value']}"
                + (f" (from {item['source']})" if item.get("source") else "")
                for item in results
            ]
            return self.text("\n".join(lines))

        if name == "memory_write":
            key = str(arguments.get("key") or "").strip()
            value = str(arguments.get("value") or "").strip()
            if not key or not value:
                return self.text("key and value are required", is_error=True)
            shape_error = memory_store.fact_shape_error(key, value)
            if shape_error:
                return self.text(shape_error, is_error=True)
            scope, owner = memory_store.normalize_scope(arguments.get("scope"), self.agent)
            memory_store.upsert(
                self.conn,
                scope=scope,
                owner=owner,
                key=key,
                value=value,
                confidence=float(arguments.get("confidence") or 0.7),
                source_message="mcp",
                expires_at=memory_store.default_expires_at(key),
            )
            memory_store.append_fact(self.settings.home, scope, self.profile_dir, key, value, source="mcp")
            return self.text(f"stored {scope} fact: {key}")

        if name == "memory_note":
            text = str(arguments.get("text") or "").strip()
            if not text:
                return self.text("text is required", is_error=True)
            path = memory_store.journal_append(self.profile_dir, f"## {db.iso()} — note\n\n{text}", source="mcp")
            return self.text(f"journaled to {path}")

        if name == "memory_facts":
            scope = str(arguments.get("scope") or "agent")
            content = memory_store.read_facts(self.settings.home, scope, self.profile_dir)
            return self.text(content.rstrip() or "(no facts)")

        if name == "memory_state":
            updates = {
                "current_focus": arguments.get("set_focus"),
                "add_loops": [arguments["add_loop"]] if arguments.get("add_loop") else [],
                "close_loops": [arguments["close_loop"]] if arguments.get("close_loop") else [],
            }
            if not arguments.get("set_focus") and not arguments.get("add_loop") and not arguments.get("close_loop"):
                return self.text(json.dumps(memory_store.read_state(self.profile_dir), indent=2))
            state = memory_store.update_state(self.profile_dir, agent=self.agent, **updates)
            return self.text(json.dumps(state, indent=2))

        return self.text(f"unknown tool: {name}", is_error=True)


def _resolve() -> tuple[Settings, str, Path]:
    settings = Settings.load()
    agent = os.environ.get("AGENTS_MEMORY_AGENT", "main").strip() or "main"
    try:
        org = Org.load(settings.org_config_path)
        profile_dir = org.agent(agent).profile_dir(settings.home)
    except Exception:
        profile_dir = settings.home / "agents" / agent
    return settings, agent, profile_dir


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--agent" in argv:
        os.environ["AGENTS_MEMORY_AGENT"] = argv[argv.index("--agent") + 1]
    settings, agent, profile_dir = _resolve()
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_db(conn)
    server = MemoryServer(settings, agent, profile_dir, conn)
    print(f"[agents-memory] agent={agent} profile={profile_dir}", file=sys.stderr, flush=True)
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
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
