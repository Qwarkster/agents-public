"""Per-run notice queue for in-band delivery to job-mode CLI children.

A job-mode child gets its prompt on stdin and the runner closes the pipe, so
mid-run ``session.warning`` notices (turn budget at N-2, loop guard, guard
denials, read nudges, hook context, post-edit lint, skill triggers) cannot be
steered through ACP. They are queued here as small JSON files under the run's
output directory instead, and the Copilot CLI plugin loaded with
``--plugin-dir`` (``system/cli_plugin``) claims them on ``postToolUse`` /
``postToolUseFailure`` and returns them as ``additionalContext`` for the model.

The queue lives under ``runtime/out/<run_id>/notices`` because that directory
is already granted to the child (``cli_add_dir_root``), so the hook can read
it inside the CLI sandbox. Delivery records are appended to
``runtime/out/<run_id>/notice_deliveries.jsonl`` and turned into
``session.steer`` events and steering rows by the runner as they arrive.

CLI 1.0.129 does not run ``--plugin-dir`` hooks when resuming a session that
has a custom agent selected (every org session), so the runner also mirrors the
same hook into the user hook directory (``$COPILOT_HOME/hooks``) with
:func:`ensure_user_hook`. User hooks run on fresh and resumed sessions alike.

Delivery is opt-in through ``stop_policy.in_band_notices`` in ``org.json``
(env ``AGENTS_STOP_IN_BAND_NOTICES``); with the flag off the job path keeps
the previous ``delivery="trace_only"`` behaviour.
"""

from __future__ import annotations

import json
import os
import shlex
import time
import uuid
from pathlib import Path

#: Filename of the user-level hook that mirrors the repo plugin.
USER_HOOK_FILENAME = "agents-runner-notices.json"

#: Per-run spool the native preToolUse guard hook appends decisions to.
GUARD_EVENTS_FILENAME = "tool_guard_events.jsonl"
GUARD_HOOK_MATCHER = "bash|run|shell|create|create_file"

#: Hook text cap; the CLI concatenates additionalContext for all hooks and
#: caps the combined value at 10 KB, so leave room for other hooks.
MAX_CONTEXT_BYTES = 8000
#: Longest single notice text kept in one queue file.
MAX_NOTICE_CHARS = 12000


def plugin_dir(settings) -> Path:
    """The repo-owned Copilot CLI plugin that delivers queued notices."""
    return Path(settings.home) / "system" / "cli_plugin"


def notices_dir(out_dir) -> Path:
    """The per-run directory the runner writes pending notices into."""
    return Path(out_dir) / "notices"


def deliveries_path(notice_dir) -> Path:
    """Where the CLI hook records each notice it handed to the model."""
    return Path(notice_dir).parent / "notice_deliveries.jsonl"


def copilot_home(env: dict | None = None) -> Path:
    """The CLI user config directory the child will read its user hooks from."""
    env = env or {}
    raw = str(env.get("COPILOT_HOME") or os.environ.get("COPILOT_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    home = str(env.get("HOME") or os.environ.get("HOME") or Path.home()).strip()
    return Path(home).expanduser() / ".copilot"


def user_hook_path(env: dict | None = None) -> Path:
    """User-level hook file loaded on both fresh and resumed CLI sessions."""
    return copilot_home(env) / "hooks" / USER_HOOK_FILENAME


def guard_events_path(out_dir) -> Path:
    """The per-run JSONL spool the native preToolUse guard hook appends to."""
    return Path(out_dir) / GUARD_EVENTS_FILENAME


def user_hook_doc(plugin: Path) -> dict:
    """Hook document pointing at the repo-owned plugin hook scripts.

    Claude/Copilot CLI treats a failed ``preToolUse`` hook as deny (a timeout
    lets the call run), so the wrappers end in ``|| true`` and notice hooks use
    a short timeout. The notice hook itself always exits 0 with a bounded lock
    wait; the guard hook's ``|| true`` keeps a crash fail-open too.
    """
    hook = Path(plugin) / "notice_hook.py"
    command = f"python3 {shlex.quote(str(hook))} 2>/dev/null || true"
    hooks: dict = {
        "postToolUse": [
            {"type": "command", "bash": command, "timeoutSec": 5}
        ],
        "postToolUseFailure": [
            {"type": "command", "bash": command, "timeoutSec": 5}
        ],
    }
    guard_hook = Path(plugin) / "guard_hook.py"
    if guard_hook.is_file():
        guard_command = (
            f"python3 {shlex.quote(str(guard_hook))} 2>/dev/null || true"
        )
        hooks["preToolUse"] = [
            {
                "type": "command",
                "bash": guard_command,
                "matcher": GUARD_HOOK_MATCHER,
                "timeoutSec": 10,
            }
        ]
    return {"version": 1, "hooks": hooks}


def ensure_user_hook(settings, env: dict | None = None) -> Path | None:
    """Install/refresh the user-level hook companion to ``system/cli_plugin``.

    The CLI loads ``--plugin-dir`` hooks on a fresh session but not when
    resuming a session with a custom agent (CLI 1.0.129). Hooks under
    ``$COPILOT_HOME/hooks`` still run on resume, so mirroring the plugin's
    postToolUse command there keeps job-mode notices deliverable. Idempotent;
    never raises.
    """
    plugin = plugin_dir(settings)
    if not (plugin / "notice_hook.py").is_file():
        return None
    target = user_hook_path(env)
    body = json.dumps(user_hook_doc(plugin), indent=2) + "\n"
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == body:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
        return target
    except OSError:
        return None


def enqueue(
    notice_dir,
    *,
    actor: str,
    text: str,
    kind: str | None = None,
    extra: dict | None = None,
) -> bool:
    """Queue one notice atomically. Never raises; returns whether it landed."""
    body = str(text or "").strip()
    if not body:
        return False
    try:
        directory = Path(notice_dir)
        directory.mkdir(parents=True, exist_ok=True)
        doc: dict = {
            "actor": str(actor or "runner"),
            "text": body[:MAX_NOTICE_CHARS],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if kind:
            doc["kind"] = str(kind)
        if extra:
            doc["data"] = dict(extra)
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.json"
        tmp = directory / f".{name}.tmp"
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, directory / name)
        return True
    except OSError:
        return False


class DeliveryTail:
    """Incremental reader for the hook's delivery log.

    The hook appends one JSON line per delivered notice. The runner polls this
    while reading the child's stream so the panel and DB see the delivery
    during the run, not only after it ends.
    """

    def __init__(self, notice_dir) -> None:
        self.path = deliveries_path(notice_dir)
        self._offset = 0

    def poll(self) -> list[dict]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size <= self._offset:
            return []
        try:
            with self.path.open("rb") as handle:
                handle.seek(self._offset)
                data = handle.read()
        except OSError:
            return []
        # Only advance past complete lines: the hook may still be writing one.
        end = data.rfind(b"\n")
        if end < 0:
            return []
        chunk = data[: end + 1]
        self._offset += len(chunk)
        items: list[dict] = []
        for raw in chunk.splitlines():
            try:
                doc = json.loads(raw)
            except ValueError:
                continue
            if isinstance(doc, dict):
                items.append(doc)
        return items


class GuardEventTail:
    """Incremental reader for the native preToolUse guard hook's spool.

    The guard hook appends one JSON line per denial/route/approval before the
    CLI emits ``tool.execution_start`` for that call id. The runner polls this
    so ``tool.denied``, ``guard.routed`` and ``guard.approved`` keep landing in
    the trace and events table without evaluating the guard twice.
    """

    def __init__(self, out_dir) -> None:
        self.path = guard_events_path(out_dir)
        self._offset = 0

    def poll(self) -> list[dict]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size <= self._offset:
            return []
        try:
            with self.path.open("rb") as handle:
                handle.seek(self._offset)
                data = handle.read()
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        chunk = data[: end + 1]
        self._offset += len(chunk)
        items: list[dict] = []
        for raw in chunk.splitlines():
            try:
                doc = json.loads(raw)
            except ValueError:
                continue
            if isinstance(doc, dict):
                items.append(doc)
        return items
