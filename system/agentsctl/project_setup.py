"""Per-project setup commands run before an agent starts (SI-096).

A project may list shell commands under ``projects.<slug>.setup`` in
``system/config/org.json``, for example ``["npm ci"]``. They run once,
sequentially, in the checkout the run will use. A stamp file under
``runtime/setup/`` records the successful run for the exact command list and
checkout, so follow-up messages on the same thread skip the work; a changed
command list or a different checkout invalidates the stamp.

Absent or empty ``setup`` keeps the historical behaviour exactly: no
subprocess, no stamp file and no trace line. A failing command stops the
sequence and fails the preflight with the command and its exit code.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import db
from .config import ProjectConfig, Settings, write_json_atomic

DEFAULT_TIMEOUT_SECONDS = 600
STAMP_VERSION = 1
OUTPUT_LIMIT = 800


@dataclass
class CommandRun:
    command: str
    status: str  # "ok" | "failed" | "timeout" | "error"
    exit_code: int | None
    duration_ms: float
    output: str = ""

    def as_dict(self) -> dict:
        return {
            "command": self.command,
            "status": self.status,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "output": self.output,
        }


@dataclass
class SetupResult:
    project: str
    checkout: str
    commands: list[str] = field(default_factory=list)
    status: str = "none"  # "none" | "ran" | "skipped" | "failed"
    reason: str | None = None
    steps: list[CommandRun] = field(default_factory=list)
    error: str | None = None
    duration_ms: float = 0.0
    stamp_written: bool = False

    @property
    def empty(self) -> bool:
        return self.status == "none"

    @property
    def failed(self) -> bool:
        return self.status == "failed"

    def as_dict(self) -> dict:
        return {
            "project": self.project,
            "checkout": self.checkout,
            "commands": list(self.commands),
            "status": self.status,
            "reason": self.reason,
            "steps": [step.as_dict() for step in self.steps],
            "error": self.error,
            "duration_ms": self.duration_ms,
            "stamp_written": self.stamp_written,
        }


def commands_for(project: ProjectConfig | None) -> list[str]:
    """The configured setup commands, with blank entries dropped."""
    if project is None:
        return []
    return [str(command) for command in (project.setup or []) if str(command).strip()]


def command_hash(commands: list[str]) -> str:
    blob = json.dumps([str(command) for command in commands], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def stamps_dir(settings: Settings) -> Path:
    return settings.runtime_dir / "setup"


def _slug_part(slug: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in slug)


def stamp_path(settings: Settings, slug: str, commands: list[str]) -> Path:
    return stamps_dir(settings) / f"{_slug_part(slug)}.{command_hash(commands)}.json"


def read_stamp(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_stamp(path: Path, payload: dict) -> bool:
    try:
        write_json_atomic(path, payload)
    except OSError:
        return False
    return True


def cache_lookup(
    settings: Settings, project: ProjectConfig, commands: list[str], checkout: Path
) -> tuple[bool, str]:
    """``(hit, reason)`` for the stamp covering ``commands`` in ``checkout``."""
    path = stamp_path(settings, project.slug, commands)
    if not path.is_file():
        # A stamp for this checkout under another command list means the list
        # changed, which is more useful in the trace than a bare cache miss.
        for other in sorted(stamps_dir(settings).glob(f"{_slug_part(project.slug)}.*.json")):
            other_data = read_stamp(other)
            if other_data and str(other_data.get("checkout") or "") == str(checkout):
                return False, "command-list-changed"
        return False, "stamp-missing"
    data = read_stamp(path)
    if data is None or data.get("version") != STAMP_VERSION:
        return False, "stamp-invalid"
    if [str(item) for item in data.get("commands") or []] != commands:
        return False, "command-list-changed"
    if str(data.get("checkout") or "") != str(checkout):
        return False, "checkout-changed"
    return True, "stamp"


def _run_command(command: str, checkout: Path, timeout: int) -> CommandRun:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=str(checkout),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return CommandRun(command, "timeout", None, _elapsed_ms(started))
    except OSError as exc:
        return CommandRun(command, "error", None, _elapsed_ms(started), str(exc)[:OUTPUT_LIMIT])
    output = (completed.stderr or "") + (completed.stdout or "")
    output = output[-OUTPUT_LIMIT:]
    status = "ok" if completed.returncode == 0 else "failed"
    return CommandRun(command, status, completed.returncode, _elapsed_ms(started), output)


def _elapsed_ms(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 1)


def _failure(slug: str, run: CommandRun, timeout: int) -> str:
    if run.status == "timeout":
        detail = f"timed out after {timeout}s"
    elif run.status == "error":
        detail = f"could not start ({run.output or 'unknown error'})"
    else:
        detail = f"exited {run.exit_code}"
    return f"project setup failed for {slug}: `{run.command}` {detail}"


def run_setup(
    settings: Settings,
    project: ProjectConfig | None,
    checkout: Path | str,
    *,
    force: bool = False,
    timeout: int | None = None,
) -> SetupResult:
    """Run the project's setup commands unless a valid stamp covers them.

    ``force`` ignores the stamp (``agentsctl project doctor``) but still writes
    a fresh one after a clean run. An absent or empty list returns status
    ``none`` without touching the filesystem or spawning anything.
    """
    commands = commands_for(project)
    resolved = Path(checkout).expanduser().resolve()
    result = SetupResult(
        project=project.slug if project is not None else "",
        checkout=str(resolved),
        commands=commands,
    )
    if not commands:
        return result
    if not resolved.is_dir():
        result.status = "failed"
        result.error = f"project setup cannot run for {result.project}: checkout not found: {resolved}"
        return result

    if not force:
        hit, reason = cache_lookup(settings, project, commands, resolved)
        if hit:
            result.status = "skipped"
            result.reason = reason
            return result
    else:
        reason = "forced"

    if timeout is None:
        timeout = settings.get_int("AGENTS_SETUP_TIMEOUT", DEFAULT_TIMEOUT_SECONDS)
    timeout = max(1, int(timeout))
    result.reason = reason

    started = time.monotonic()
    for command in commands:
        step = _run_command(command, resolved, timeout)
        result.steps.append(step)
        if step.status != "ok":
            result.status = "failed"
            result.error = _failure(result.project, step, timeout)
            result.duration_ms = _elapsed_ms(started)
            return result

    result.status = "ran"
    result.duration_ms = _elapsed_ms(started)
    result.stamp_written = _write_stamp(
        stamp_path(settings, project.slug, commands),
        {
            "version": STAMP_VERSION,
            "project": project.slug,
            "checkout": str(resolved),
            "commands": commands,
            "commands_hash": command_hash(commands),
            "ran_at": db.iso(),
            "duration_ms": result.duration_ms,
        },
    )
    return result
