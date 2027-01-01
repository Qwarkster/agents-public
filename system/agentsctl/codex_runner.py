"""Codex CLI runner-seam pilot: default-off, one lane at a time.

The supervisor normally runs every agent through the Copilot CLI (job or ACP
mode). This module is a bounded pilot seam that runs *one* opted-in agent through
Codex CLI (``codex exec --json``) against the already stored OpenScale
provider, with the same prompt assembly, the same memory/skill index and the
same lifecycle hooks as Copilot.

It is off by default and fails closed:

* ``agents.<name>.pilot`` in ``system/config/org.json`` names the runner
  (only ``codex`` exists); an unset field keeps the agent on Copilot.
* ``AGENTS_CODEX_PILOT`` in ``copilot.env`` must name the pilot lane(s)
  (comma-separated agent names) before the seam activates. Setting the field in
  org.json alone is not enough to move a lane.
* the provider is the stored OpenScale record: ``COPILOT_PROVIDER_BASE_URL``
  ``https://api.openscale.so/anthropic`` is translated to OpenScale's OpenAI
  Responses endpoint ``https://api.openscale.so/v1`` (the OpenAI-compatible
  surface that ``codex exec`` speaks natively: Codex has no Anthropic Messages
  wire, so no Anthropic-compatible request is sent). The same stored key is
  passed as ``CODEX_API_KEY``; it is never written to disk, logged or printed.
* the Codex binary is the pinned ``@openai/codex`` 0.178.0 under
  ``runtime/codex/0.178.0`` (``AGENTS_CODEX_BIN`` overrides it). A missing
  binary is a typed ``binary_missing`` failure, never a silent fallback to
  Copilot or to direct DeepSeek.

The runner fires the same ``message.start``, ``tool.pre``, ``tool.post``,
``tool.fail`` and ``run.end`` hooks, and Codex's JSONL events are translated to
the Copilot event shapes so the same trace/loop-guard/usage code sees them.
Known pilot limitation: ``tool.pre`` denials are traced and queued as steering,
but Codex 0.178.0 does not consume that steering queue, so a denied call is not
blocked in-process the way Copilot blocks it. Codex does ship a stable ``hooks``
feature; wiring its ``PreToolUse`` hook to the same guard is the next step before
any wider rollout.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import AgentConfig, ProjectConfig, Settings

#: Env key that enrolls a lane in the pilot (comma-separated agent names).
PILOT_ENV = "AGENTS_CODEX_PILOT"
#: Explicit Codex launcher override; default is the pinned install below.
CODEX_BIN_ENV = "AGENTS_CODEX_BIN"
#: Pinned Codex version and the install location in the org runtime dir.
CODEX_VERSION = "0.178.0"
CODEX_INSTALL_DIR = ("codex", CODEX_VERSION)
#: Provider wire: Codex speaks OpenAI Responses only (no Anthropic Messages).
CODEX_WIRE = "responses"
OPENSCALE_RESPONSES_SUFFIX = "/v1"
ANTHROPIC_SUFFIX = "/anthropic"


class CodexUnavailable(RuntimeError):
    """The pilot cannot run: typed reason, never a silent fallback."""

    def __init__(self, message: str, *, reason: str = "codex_unavailable") -> None:
        super().__init__(message)
        self.reason = reason


def pilot_enabled(settings: Settings, agent: AgentConfig) -> bool:
    """True only when the agent opted in *and* the operator enrolled it."""
    if getattr(agent, "pilot", None) != "codex":
        return False
    raw = settings.get(PILOT_ENV) or ""
    enrolled = {name.strip() for name in raw.split(",") if name.strip()}
    return agent.name in enrolled


def codex_bin(settings: Settings) -> str:
    override = (settings.get(CODEX_BIN_ENV) or "").strip()
    if override:
        return override
    return str(
        settings.runtime_dir.joinpath(*CODEX_INSTALL_DIR).resolve()
        / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    )


def resolve_codex_binary(settings: Settings) -> str:
    path = codex_bin(settings)
    if not Path(path).is_file():
        raise CodexUnavailable(
            f"binary_missing: codex binary not found: {path} (install @openai/codex"
            f" {CODEX_VERSION} under {settings.runtime_dir.joinpath(*CODEX_INSTALL_DIR)}"
            f" or set {CODEX_BIN_ENV})",
            reason="binary_missing",
        )
    return path


def provider_config(settings: Settings) -> dict[str, str]:
    """The stored OpenScale provider translated to Codex's Responses wire.

    Fails closed: a non-OpenScale or missing provider is an error, never a
    silent fallback to direct DeepSeek or the public OpenAI API.
    """
    base = (settings.get("COPILOT_PROVIDER_BASE_URL") or "").strip().rstrip("/")
    model = (settings.get("COPILOT_MODEL") or "").strip()
    key = (settings.get("COPILOT_PROVIDER_API_KEY") or "").strip()
    if not base or not model:
        raise CodexUnavailable(
            "provider_missing: stored provider (COPILOT_PROVIDER_BASE_URL /"
            " COPILOT_MODEL) is not configured",
            reason="provider_missing",
        )
    if not key:
        raise CodexUnavailable(
            "provider_missing: stored provider key (COPILOT_PROVIDER_API_KEY) is empty",
            reason="provider_missing",
        )
    if base.endswith(ANTHROPIC_SUFFIX):
        base = base[: -len(ANTHROPIC_SUFFIX)]
    if "api.openscale.so" not in base:
        raise CodexUnavailable(
            "provider_unsupported: the Codex pilot only runs against the stored"
            f" OpenScale provider (got {base}); refusing to fall back",
            reason="provider_unsupported",
        )
    return {"base_url": base + OPENSCALE_RESPONSES_SUFFIX, "model": model, "api_key": key}


def codex_home(settings: Settings, agent: AgentConfig) -> Path:
    """Per-pilot ``CODEX_HOME`` (outside the temp dir, mode 0700)."""
    path = settings.runtime_dir / "codex" / "home" / agent.name
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_config(home: Path, provider: dict[str, str]) -> Path:
    """Write the Codex ``config.toml`` pointing at OpenScale's Responses API.

    The key is referenced by env var name only, never written to the file.
    """
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    body = (
        f'model = "{provider["model"]}"\n'
        'model_provider = "openscale"\n'
        'approval_policy = "never"\n'
        "\n"
        "[model_providers.openscale]\n"
        'name = "OpenScale"\n'
        f'base_url = "{provider["base_url"]}"\n'
        'env_key = "CODEX_API_KEY"\n'
        'wire_api = "responses"\n'
    )
    config.write_text(body, encoding="utf-8")
    return config


def build_argv(
    *,
    settings: Settings,
    agent: AgentConfig,
    cwd: Path,
    out_dir: Path,
    session_id: str,
    resume: bool,
    sandbox: bool,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    """Codex argv for one attempt. The prompt arrives on stdin.

    ``resume`` continues a prior thread by id (a fresh 400 thinking-replay is
    the caller's decision, as with Copilot); the prompt is the same assembled
    prompt as the Copilot lane, including its role and skill index.
    """
    launcher = resolve_codex_binary(settings)
    model = provider_config(settings)["model"]
    last_message = str(Path(out_dir) / "codex-last-message.txt")
    mode = "danger-full-access" if sandbox else "workspace-write"
    if resume:
        # ``codex exec resume`` accepts a narrower flag set than ``codex exec``:
        # no -C/-s/--add-dir. The process cwd is set by the caller and the
        # sandbox/writable roots ride on -c config overrides instead.
        argv = [
            "node", launcher, "exec", "resume",
            "--json",
            "--skip-git-repo-check",
            "-m", model,
            "-c", 'model_provider="openscale"',
            "-c", f'sandbox_mode="{mode}"',
            "--output-last-message", last_message,
        ]
        for directory in extra_dirs or []:
            roots = json.dumps([str(directory)])
            argv += ["-c", f"sandbox_workspace_write.writable_roots={roots}"]
        argv.append(session_id)
        return argv
    argv = [
        "node",
        launcher,
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-C",
        str(cwd),
        "-m",
        model,
        "-c",
        'model_provider="openscale"',
        "--output-last-message",
        last_message,
        "-s",
        mode,
    ]
    for directory in extra_dirs or []:
        argv += ["--add-dir", str(directory)]
    return argv


def child_env(settings: Settings, agent: AgentConfig, base_env: dict[str, str],
              provider: dict[str, str], home: Path) -> dict[str, str]:
    """Environment for the Codex child: the stored key, never logged."""
    env = dict(base_env)
    env["CODEX_HOME"] = str(home)
    env["CODEX_API_KEY"] = provider["api_key"]
    env["OPENAI_BASE_URL"] = provider["base_url"]
    env["AGENTS_AGENT"] = agent.name
    # Never let a nested Copilot provider variable leak the key into the child log.
    for name in ("COPILOT_PROVIDER_API_KEY", "AGENTS_SMTP_PASSWORD",
                 "AGENTS_IMAP_PASSWORD"):
        env.pop(name, None)
    return env


class CodexSession:
    """Run one Codex attempt and translate its JSONL stream.

    The prompt is written to stdin and stdin is closed immediately (Codex reads
    a piped prompt from stdin). stdout lines are parsed as JSON events and
    handed to ``on_event`` in Copilot shapes; the raw line is kept for the
    transcript through ``on_line``.
    """

    def __init__(self, argv: list[str], *, cwd: Path, env: dict[str, str],
                 on_line=None, on_event=None, timeout: float = 1200.0,
                 on_start=None) -> None:
        self.argv = argv
        self.cwd = Path(cwd)
        self.env = env
        self.on_line = on_line
        self.on_event = on_event
        self.on_start = on_start
        self.timeout = timeout
        self.proc = None
        self.exit_code: int | None = None
        self.timed_out = False
        self.usage: dict[str, int] = {}
        self.thread_id: str | None = None
        self.last_text = ""
        self.stderr_tail = ""
        self.events: list[dict] = []

    def run(self, prompt: str):
        import subprocess
        import threading
        import time

        try:
            self.proc = subprocess.Popen(
                self.argv,
                cwd=str(self.cwd),
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise CodexUnavailable(
                f"binary_missing: codex launcher failed to spawn: {exc}",
                reason="binary_missing",
            ) from exc
        if self.on_start is not None and self.proc is not None:
            try:
                self.on_start(self.proc)
            except Exception:
                pass

        stderr_lines: list[str] = []

        def drain() -> None:
            assert self.proc.stderr is not None
            for line in self.proc.stderr:
                stderr_lines.append(line)
                if len(stderr_lines) > 200:
                    del stderr_lines[:100]

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.write(prompt)
                self.proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

        deadline = time.monotonic() + self.timeout
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            if self.on_line is not None:
                self.on_line(line)
            if time.monotonic() > deadline and not self.timed_out:
                self.timed_out = True
                try:
                    self.proc.terminate()
                except OSError:
                    pass
            self._consume(line)
            if self.timed_out:
                break
        try:
            self.exit_code = self.proc.wait()
        finally:
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        reader.join(timeout=5)
        self.stderr_tail = "".join(stderr_lines[-40:])[-2000:]
        return self.finish()

    def _consume(self, line: str) -> None:
        raw = line.strip()
        if not raw:
            return
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "thread.started" and event.get("thread_id"):
            self.thread_id = str(event["thread_id"])
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
            self.usage = {
                "inputTokens": int(usage.get("input_tokens") or 0),
                "outputTokens": int(usage.get("output_tokens") or 0),
                "cacheReadTokens": int(usage.get("cached_input_tokens") or 0),
                "cacheWriteTokens": 0,
            }
        if event.get("type") == "item.completed":
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                self.last_text = item["text"]
        translated = translate_event(event)
        for output in translated:
            self.events.append(output)
            if self.on_event is not None:
                self.on_event(output)

    def finish(self) -> "CodexSession":
        return self


def usage_payload(session: "CodexSession", model: str) -> dict:
    """Codex usage in the Copilot usage.json shape the runner already reads."""
    totals = usage_totals(session.usage)
    return {
        "totalPremiumRequestCost": 0,
        "totalUserRequests": 1,
        "totalNanoAiu": 0,
        "aiCreditsStatus": "unavailable",
        "modelMetrics": {
            model: {
                "requests": {"count": 1, "cost": 0},
                "usage": totals,
                "totalNanoAiu": 0,
                "aiCreditsStatus": "unavailable",
            }
        },
    }


# ---------------------------------------------------------------------------
# Event translation (Codex JSONL -> Copilot event shapes)
# ---------------------------------------------------------------------------


FILE_CHANGE_TEXT_KEYS = (
    "patch", "diff", "aggregated_output", "output",
    "old_text", "oldText", "old_str", "old_string", "old_content", "before", "old",
    "new_text", "newText", "new_str", "new_string", "new_content", "after",
    "content", "file_text",
)


def _file_change_arguments(item: dict) -> dict:
    """Apply-patch arguments carrying the changes and any attached patch/old text."""
    arguments: dict = {"changes": item.get("changes") or []}
    for key in FILE_CHANGE_TEXT_KEYS:
        value = item.get(key)
        if value is not None and value != "":
            arguments[key] = value
    return arguments


def _tool_of(item: dict) -> tuple[str, dict]:
    """Copilot-shaped tool name and arguments for one Codex item."""
    item_type = str(item.get("type") or "")
    if item_type == "command_execution":
        command = item.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        return "shell", {"command": str(command or "")}
    if item_type == "file_change":
        return "apply_patch", _file_change_arguments(item)
    if item_type == "mcp_tool_call":
        return str(item.get("tool") or "mcp"), {
            "server": item.get("server"),
            "arguments": item.get("arguments"),
        }
    if item_type == "web_search":
        return "web_search", {"query": item.get("query")}
    return item_type or "tool", {}


def translate_event(event: dict) -> list[dict]:
    """Translate one Codex JSONL event into zero or more Copilot-style events.

    ``thread.started`` -> ``session.start``; ``item.completed`` of
    ``agent_message`` -> ``assistant.message``; ``turn.completed.usage`` ->
    one ``assistant.usage`` carrying input/cached/output tokens.
    """
    kind = str(event.get("type") or "")
    out: list[dict] = []
    if kind == "thread.started":
        out.append(
            {
                "type": "session.start",
                "data": {"sessionId": event.get("thread_id"), "copilotVersion": f"codex-{CODEX_VERSION}"},
            }
        )
    elif kind == "turn.started":
        out.append({"type": "assistant.turn_start", "data": {}})
    elif kind in ("item.started", "item.completed"):
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        item_type = str(item.get("type") or "")
        if kind == "item.started" and item_type in (
            "command_execution", "file_change", "mcp_tool_call", "web_search"
        ):
            tool, arguments = _tool_of(item)
            out.append(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": str(item.get("id") or ""),
                        "toolName": tool,
                        "arguments": arguments,
                    },
                }
            )
        elif kind == "item.started" and item_type == "agent_message":
            out.append({"type": "assistant.message_start", "data": {}})
        elif kind == "item.completed" and item_type == "agent_message":
            out.append(
                {
                    "type": "assistant.message",
                    "data": {"content": item.get("text") or "", "usage": None},
                }
            )
        elif kind == "item.completed" and item_type == "reasoning":
            out.append(
                {
                    "type": "assistant.reasoning",
                    "data": {"content": item.get("text") or ""},
                }
            )
        elif kind == "item.completed" and item_type == "error":
            out.append(
                {
                    "type": "session.warning",
                    "data": {"message": item.get("message") or "codex warning"},
                }
            )
        elif kind == "item.completed" and item_type in (
            "command_execution", "file_change", "mcp_tool_call", "web_search"
        ):
            tool, arguments = _tool_of(item)
            status = str(item.get("status") or "")
            success = status not in ("failed", "error", "declined")
            completion_arguments = None
            if item_type == "command_execution":
                exit_code = item.get("exit_code")
                if exit_code is not None:
                    success = int(exit_code) == 0
                content = str(item.get("aggregated_output") or "")
            elif item_type == "mcp_tool_call":
                success = not item.get("error")
                result = item.get("result")
                content = result if isinstance(result, str) else json.dumps(result or {}, ensure_ascii=False)[:4000]
            elif item_type == "file_change":
                completion_arguments = arguments
                content = json.dumps(
                    arguments if len(arguments) > 1 else (arguments["changes"] or []),
                    ensure_ascii=False,
                )[:4000]
            else:
                content = str(item.get("result") or item.get("query") or "")
            data: dict = {
                "toolCallId": str(item.get("id") or ""),
                "toolName": tool,
                "success": success,
                "result": {"content": content},
            }
            if completion_arguments is not None:
                data["arguments"] = completion_arguments
            out.append({"type": "tool.execution_complete", "data": data})
    elif kind == "turn.completed":
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        out.append(
            {
                "type": "assistant.usage",
                "data": {
                    "inputTokens": int(usage.get("input_tokens") or 0),
                    "outputTokens": int(usage.get("output_tokens") or 0),
                    "cacheReadTokens": int(usage.get("cached_input_tokens") or 0),
                },
            }
        )
        out.append({"type": "assistant.turn_end", "data": {}})
    elif kind in ("error", "turn.failed"):
        message = event.get("message")
        if not message and isinstance(event.get("error"), dict):
            message = event["error"].get("message")
        out.append(
            {
                "type": "session.error",
                "data": {"message": str(message or "codex failed")},
            }
        )
    return out


def usage_totals(usage: dict[str, int] | None) -> dict[str, int]:
    """Codex token counts in the Copilot usage key names."""
    usage = usage or {}
    return {
        "inputTokens": int(usage.get("inputTokens") or 0),
        "outputTokens": int(usage.get("outputTokens") or 0),
        "cacheReadTokens": int(usage.get("cacheReadTokens") or 0),
        "cacheWriteTokens": 0,
    }


