"""Configuration loading for the agent org supervisor.

Two sources of truth:

* ``copilot.env`` in the org root: provider + email credentials (never committed).
* ``system/config/org.json``: agents, projects and defaults; ``system/config/schedules.json``: schedules.

Environment variables always win over ``copilot.env`` so systemd units, CI and
ad-hoc shells can override without editing files.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import TypedDict, get_type_hints
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import tiers, version_pin
from .memory import HumanAnswerCapture, parse_human_answers
from .hooks import (
    HOOK_EVENTS,
    MESSAGE_START_CONTEXT_KEY,
    MessageStartContext,
    POST_EDIT_LINT_KEY,
    PostEditLint,
    TOOL_FAIL_CONTEXT_KEY,
    TOOL_POST_CONTEXT_KEY,
    ToolFailContext,
    ToolPostContext,
    parse_hook_commands,
    parse_message_start_context,
    parse_post_edit_lint,
    parse_tool_fail_context,
    parse_tool_post_context,
)


class ConfigError(RuntimeError):
    """Raised when configuration is missing or invalid."""


# `guard merge` accepts any agent whose role contains this word
# (``cli.caller_is_lead``); keep one definition for the load-time cross-check.
LEAD_ROLE_MARKER = "lead"

# Project-services registry: an explicit allowlist of systemd units the panel may
# inspect and start/stop/restart. Unit names are argv-safe by construction and
# control-plane units (agentsctl*.service) are never mappable.
SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SYSTEMD_UNIT_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,254}\."
    r"(?:service|socket|timer|target|path|mount|automount|slice|scope|device|swap)$"
)
CONTROL_PLANE_UNIT_RE = re.compile(r"^agentsctl(?:[.-]|$)")
MAX_PROJECT_SERVICES = 32


def validate_service_unit(unit: object, where: str = "unit") -> str:
    """Return a safe systemd unit name or raise ConfigError.

    Rejects whitespace, shell/path metacharacters, overlong names, path-like
    ``..`` and control-plane ``agentsctl`` units so the allowlist can only name
    ordinary project units that fit argv execution.
    """
    if not isinstance(unit, str):
        raise ConfigError(f"{where} must be a systemd unit name string")
    if unit != unit.strip():
        raise ConfigError(f"{where} must not have surrounding whitespace")
    if not unit:
        raise ConfigError(f"{where} is required")
    if len(unit) > 255:
        raise ConfigError(f"{where} must be at most 255 characters")
    if ".." in unit or not SYSTEMD_UNIT_RE.fullmatch(unit):
        raise ConfigError(
            f"{where} must be a safe systemd unit name like minecraft.service"
        )
    if CONTROL_PLANE_UNIT_RE.match(unit):
        raise ConfigError(f"{where} must not map control-plane unit {unit!r}")
    return unit


_HOSTNAME_RE = re.compile(
    r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def valid_web_host(value: str) -> bool:
    """True for one hostname or IP token; false for anything a unit could split."""
    if not value or any(ch.isspace() for ch in value) or value.startswith("-"):
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    return _HOSTNAME_RE.fullmatch(value) is not None


def write_json_atomic(path: Path, data: object) -> None:
    """Write ``data`` to ``path`` as JSON, atomically and per-writer.

    Each call renders into its own temp file, so two concurrent writers cannot
    truncate each other's buffer. A fixed ``<name>.tmp`` sibling is not safe
    here: ``workspace add``, ``project new`` and a supervisor reload can overlap,
    and the loser's partial document would then be published as org.json.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def update_json_atomic(path: Path, mutate) -> dict:
    """Re-read ``path`` under an exclusive lock, mutate it and publish it.

    Atomic replacement keeps readers from seeing a torn document, but it does
    not prevent a lost update: two writers that each loaded the same snapshot
    would publish sequentially and the first writer's change would vanish.
    Holding an advisory lock across the read-modify-write cycle makes the
    merge authoritative, which matters because schedule edits, workspace
    grants and project registration all land in the same file.

    ``mutate`` receives the freshly parsed document and may edit it in place or
    return a replacement. The written document is returned.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            result = mutate(data)
            if result is not None:
                data = result
            write_json_atomic(path, data)
            return data
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def find_home() -> Path:
    override = os.environ.get("AGENTS_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    home: Path
    file_env: dict[str, str] = field(default_factory=dict)
    # Ambient environment consulted by ``get``. Tests pass ``{}`` so results do
    # not depend on the operator's shell.
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))

    @classmethod
    def load(
        cls, home: Path | None = None, env: dict[str, str] | None = None
    ) -> "Settings":
        """Load settings for ``home``.

        ``env`` defaults to the ambient environment. Tests that build a throwaway
        home must pass ``env={}``: otherwise an ambient ``AGENTS_ORG_CONFIG``
        (or any other override) points the fixture at the live config and the
        test writes over it.
        """
        home = Path(home).expanduser().resolve() if home else find_home()
        return cls(
            home=home,
            file_env=_read_env_file(home / "copilot.env"),
            env=dict(os.environ) if env is None else env,
        )

    # -- environment -----------------------------------------------------
    def get(self, key: str, default: str | None = None) -> str | None:
        if key in self.env:
            return self.env[key]
        return self.file_env.get(key, default)

    def get_int(self, key: str, default: int) -> int:
        raw = self.get(key)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            return int(str(raw).strip())
        except ValueError as exc:
            raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc

    def get_float(self, key: str, default: float) -> float:
        raw = self.get(key)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            return float(str(raw).strip())
        except ValueError as exc:
            raise ConfigError(f"{key} must be a number, got {raw!r}") from exc

    def get_bool(self, key: str, default: bool) -> bool:
        raw = self.get(key)
        if raw is None or str(raw).strip() == "":
            return default
        return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}

    def subprocess_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Environment for a Copilot child process.

        ``copilot.env`` provides the provider configuration; the ambient
        environment overrides it; explicit ``extra`` values win last.
        """
        env: dict[str, str] = {}
        env.update(self.file_env)
        env.update(os.environ)
        env.setdefault("AGENTS_HOME", str(self.home))
        if extra:
            env.update(extra)
        return env

    # -- paths -----------------------------------------------------------
    @property
    def runtime_dir(self) -> Path:
        return self.home / "runtime"

    @property
    def db_path(self) -> Path:
        return self.runtime_dir / "db" / "agents.sqlite"

    @property
    def mail_dir(self) -> Path:
        return self.runtime_dir / "mail"

    @property
    def out_dir(self) -> Path:
        return self.runtime_dir / "out"

    @property
    def transcripts_dir(self) -> Path:
        return self.runtime_dir / "transcripts"

    @property
    def logs_dir(self) -> Path:
        return self.runtime_dir / "logs"

    @property
    def org_config_path(self) -> Path:
        override = self.get("AGENTS_ORG_CONFIG")
        if override:
            return Path(override).expanduser().resolve()
        return self.home / "system" / "config" / "org.json"

    @property
    def inforce_org_config_path(self) -> Path:
        """Last-good org config snapshot written by the running supervisor.

        Zero-LLM job children fall back to this copy when the checkout's
        ``org.json`` has moved ahead of their build (deploy/config-version
        skew), so a schema addition cannot fail a scheduled job and drop its
        slot while the supervisor itself is still running on the old build.
        """
        return self.runtime_dir / "config" / "org.inforce.json"

    # -- operational settings -------------------------------------------
    @property
    def max_parallel(self) -> int:
        return self.get_int("AGENTS_MAX_PARALLEL", 2)

    @property
    def lease_seconds(self) -> int:
        return self.get_int("AGENTS_LEASE_SECONDS", 180)

    @property
    def max_attempts(self) -> int:
        return self.get_int("AGENTS_MAX_ATTEMPTS", 2)

    @property
    def run_timeout(self) -> int:
        return self.get_int("AGENTS_RUN_TIMEOUT", 1800)

    @property
    def poll_seconds(self) -> float:
        return self.get_float("AGENTS_POLL_SECONDS", 2.0)

    @property
    def heartbeat_seconds(self) -> int:
        return self.get_int("AGENTS_HEARTBEAT_SECONDS", 15)

    @property
    def copilot_bin(self) -> str:
        return self.get("AGENTS_COPILOT_BIN") or shutil.which("copilot") or "copilot"

    @property
    def garden_seconds(self) -> int:
        """Interval for automatic memory gardening; 0 disables it."""
        return self.get_int("AGENTS_GARDEN_SECONDS", 21600)

    @property
    def max_events(self) -> int:
        """Abort a runaway run after this many durable streamed events; 0 disables.

        Streaming deltas are not counted (and not persisted); this is a cap on
        meaningful events such as tool calls, turns and assistant messages.
        """
        return self.get_int("AGENTS_MAX_EVENTS", 10000)

    @property
    def context_max_bytes(self) -> int:
        """Per-run ceiling on kept tool-output bytes; 0 or empty disables it.

        Sane default (~512 KiB, roughly 128K tokens) keeps a runaway tool
        result from crowding out the prompt without touching normal runs.
        """
        return max(0, self.get_int("AGENTS_CONTEXT_MAX_BYTES", 512_000))

    @property
    def context_max_bytes_per_tool(self) -> int:
        """Per-call cap on one tool result; org.json overrides, 0 disables (SI-030)."""
        return max(0, self.get_int("AGENTS_CONTEXT_MAX_BYTES_PER_TOOL", 20_000))

    @property
    def context_max_bytes_per_turn(self) -> int:
        """Per-turn aggregate cap on tool results; 0 disables (SI-173)."""
        return max(0, self.get_int("AGENTS_CONTEXT_MAX_BYTES_PER_TURN", 24_000))

    @property
    def context_full_output(self) -> bool:
        """SI-175: skip delta-only repeated command output and send full results.

        Off by default. Set ``AGENTS_CONTEXT_FULL_OUTPUT=1`` or pass
        ``--full-output`` to ``agentsctl tick``/``daemon`` as the escape hatch.
        """
        return self.get_bool("AGENTS_CONTEXT_FULL_OUTPUT", False)

    @property
    def context_evict_oldest(self) -> bool:
        """SI-119: evict the oldest tool result when the run ceiling is reached.

        On by default: the newest output is the one the next turn needs. Set
        ``AGENTS_CONTEXT_EVICT_OLDEST=off`` to restore newest-first truncation;
        the spill path is unchanged either way, and ``context_max_bytes=0``
        still disables the run ceiling entirely.
        """
        return self.get_bool("AGENTS_CONTEXT_EVICT_OLDEST", True)

    @property
    def context_compact_after_turns(self) -> int:
        """Turns of history kept byte-intact before tool payloads become stubs.

        SI-037. ``limits.context_compact_after_turns`` in org.json wins over
        ``AGENTS_CONTEXT_COMPACT_AFTER_TURNS``; ``0`` disables compaction.
        """
        return max(0, self.get_int("AGENTS_CONTEXT_COMPACT_AFTER_TURNS", 10))

    @property
    def context_handoff_bytes(self) -> int:
        """Budget for the pre-compaction handoff (SI-097); 0 disables it.

        ``limits.context_handoff_bytes`` in org.json wins over
        ``AGENTS_CONTEXT_HANDOFF_BYTES``.
        """
        return max(0, self.get_int("AGENTS_CONTEXT_HANDOFF_BYTES", 1200))

    @property
    def replay_history(self) -> bool:
        """Whether a fresh session replays the thread's stored conversation.

        SI-037. A native resume carries the turns itself, so only a fresh
        session is replayed (``on`` by default); ``off`` restores the old
        fresh-session behavior without touching the compaction window.
        """
        return self.get_bool("AGENTS_REPLAY_HISTORY", True)

    @property
    def replay_max_events(self) -> int:
        """Cap on replayed events for one fresh session (SI-037); default 400."""
        return max(1, self.get_int("AGENTS_REPLAY_MAX_EVENTS", 400))

    @property
    def max_repeat_calls(self) -> int:
        """Abort after the same tool call repeats this many times; 0 disables."""
        return self.get_int("AGENTS_MAX_REPEAT_CALLS", 3)

    @property
    def loop_similarity(self) -> float:
        """Similarity ratio (0, 1] above which two tool calls count as a loop.

        ``1.0`` only ever matches exact duplicates (which the repeat counter
        already catches), ``0.95`` separates progressive edits (~0.84) from
        genuine near-identical loops (~0.995).
        """
        value = self.get_float("AGENTS_LOOP_SIMILARITY", 0.95)
        if not 0.0 < value <= 1.0:
            raise ConfigError(
                f"AGENTS_LOOP_SIMILARITY must be between 0 (exclusive) and 1, got {value!r}"
            )
        return value

    @property
    def max_tool_calls(self) -> int:
        """Absolute per-run tool-call cap; 0 disables."""
        return self.get_int("AGENTS_MAX_TOOL_CALLS", 500)

    @property
    def max_tool_calls_without_progress(self) -> int:
        """Abort after this many consecutive tool calls with no substantive message."""
        return self.get_int("AGENTS_MAX_TOOL_CALLS_WITHOUT_PROGRESS", 120)

    @property
    def events_retention_days(self) -> int:
        """Days to keep event rows for terminal runs; 0 disables event pruning."""
        return self.get_int("AGENTS_EVENTS_RETENTION_DAYS", 7)

    @property
    def transcripts_retention_days(self) -> int:
        """Days to keep transcripts/logs/output for terminal runs; 0 disables."""
        return self.get_int("AGENTS_TRANSCRIPTS_RETENTION_DAYS", 7)

    @property
    def run_log_mirror_kib(self) -> int:
        """KiB of run stdout mirrored into runtime/logs/<run>.log; 0 = no cap.

        The transcript already holds the full event stream, so mirroring every
        byte doubles per-run writes. The log keeps the head of the run plus a
        truncation marker; stderr is always written in full.
        """
        return self.get_int("AGENTS_RUN_LOG_MIRROR_KIB", 512)

    @property
    def retention_days(self) -> int:
        """Days to keep finished messages and their artifacts; 0 disables pruning."""
        return self.get_int("AGENTS_RETENTION_DAYS", 30)

    @property
    def prune_seconds(self) -> int:
        """How often the supervisor applies retention; 0 disables it."""
        return self.get_int("AGENTS_PRUNE_SECONDS", 86400)

    def ensure_dirs(self) -> None:
        for path in (
            self.runtime_dir,
            self.db_path.parent,
            self.mail_dir,
            self.out_dir,
            self.transcripts_dir,
            self.logs_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# org.json model
# ---------------------------------------------------------------------------


def profile_frontmatter_issue(path: Path) -> str | None:
    """Best-effort check for the YAML subset used by Copilot agent profiles.

    Copilot parses the frontmatter itself; this catches the common fatal case
    early (an unquoted ``description`` containing ``": "``) so ``doctor`` can
    flag a broken profile before the supervisor dead-letters every message to
    that agent. Returns ``None`` when the file looks well formed.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return f"unreadable: {exc}"
    if not text.startswith("---"):
        return "missing YAML frontmatter"
    parts = text.split("---", 2)
    if len(parts) < 3:
        return "unterminated YAML frontmatter"
    for number, raw in enumerate(parts[1].splitlines(), start=2):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key in {"name", "description"} and value and value[0] not in "\"'|>":
            if ": " in value:
                return f"line {number}: quote the {key} value; it contains ': '"
    return None


def _skill_frontmatter(path: Path) -> tuple[dict[str, str] | None, str | None]:
    """Read the small ``key: value`` subset skills put between the ``---`` fences."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"unreadable: {exc}"
    if not text.startswith("---"):
        return None, "missing YAML frontmatter"
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, "unterminated YAML frontmatter"
    fields: dict[str, str] = {}
    for raw in parts[1].splitlines():
        if raw[:1] in (" ", "\t"):
            continue
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        fields[key] = value
    return fields, None


def skill_frontmatter_issue(path: Path) -> str | None:
    """Lint one ``SKILL.md`` against its directory (SI-149).

    Copilot indexes a skill by its directory name, so a mismatched or missing
    ``name`` or an absent ``description`` means the index and the file disagree.
    """
    fields, error = _skill_frontmatter(path)
    if error is not None:
        return error
    assert fields is not None
    directory = Path(path).parent.name
    name = fields.get("name", "")
    if not name:
        return f"missing name (directory {directory})"
    if name != directory:
        return f"name {name} != directory {directory}"
    if not fields.get("description", "").strip():
        return f"missing description (name {name})"
    return None


def skill_frontmatter_issues(paths: list[Path]) -> list[str]:
    """Lint every skill file and flag a ``name`` shared by two directories."""
    issues: list[str] = []
    owners: dict[str, Path] = {}
    for path in sorted(paths):
        path = Path(path)
        fields, error = _skill_frontmatter(path)
        directory = path.parent.name
        if error is not None or fields is None:
            issues.append(f"{directory}: {error or 'unreadable'}")
            continue
        name = fields.get("name", "").strip()
        description = fields.get("description", "").strip()
        if not name:
            issues.append(f"{directory}: missing name")
        elif name != directory:
            issues.append(f"{directory}: name {name} != directory {directory}")
        if not description:
            issues.append(f"{directory}: missing description (name {name or directory})")
        if not name:
            continue
        first = owners.get(name)
        if first is None:
            owners[name] = path
        elif first != path:
            issues.append(f"name {name} repeated in {first} and {path}")
    return issues


def _as_str(value: object, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{where} must be a string")
    return value


def _cli_version(value: object, where: str) -> str | None:
    """A per-lane CLI version; reject anything the launcher cannot name."""
    text = _as_str(value, where)
    if text is None or not text.strip():
        return None
    text = text.strip()
    if not version_pin.is_cli_version(text):
        raise ConfigError(f"{where} must be a semver like 1.0.118-2, got {text!r}")
    return text


def _as_str_list(value: object, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise ConfigError(f"{where} must be a string or a list of strings")


def _as_int(value: object, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where} must be an integer")
    return value


_PROVIDER_FIELDS = ("type", "base_url", "model", "api_key_env")
_PROVIDER_INT_FIELDS = ("max_prompt_tokens", "max_output_tokens")
FALLBACK_MODEL_LIMIT = 3


def _as_fallback_models(value: object, where: str) -> list[str]:
    """Validate an opt-in fallback model chain (SI-194), capped at three."""
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, list):
        raise ConfigError(f"{where} must be a list of model names")
    if not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{where} must be a list of model names")
    models = [item.strip() for item in value]
    if any(not model for model in models):
        raise ConfigError(f"{where} model names must not be blank")
    if len(models) > FALLBACK_MODEL_LIMIT:
        raise ConfigError(
            f"{where} allows at most {FALLBACK_MODEL_LIMIT} models, got {len(models)}"
        )
    if len(set(models)) != len(models):
        raise ConfigError(f"{where} has duplicate model names")
    return models


@dataclass(frozen=True)
class ProviderOverride:
    """Per-agent BYOK provider (``agents.<name>.provider`` in org.json).

    Empty means off: the agent keeps the global provider from ``copilot.env``.
    No credential belongs here — ``api_key_env`` only names the environment
    variable the supervisor reads the key from at spawn time.
    """

    type: str = ""
    base_url: str = ""
    model: str = ""
    api_key_env: str = ""
    max_prompt_tokens: int = 0
    max_output_tokens: int = 0

    def is_empty(self) -> bool:
        return not (
            self.type
            or self.base_url
            or self.model
            or self.api_key_env
            or self.max_prompt_tokens
            or self.max_output_tokens
        )

    def is_active(self, settings: "Settings | None") -> bool:
        """Whether the lane will actually run, i.e. the key is configured.

        A declared block whose key variable is absent or blank is off: the run
        falls back to the default provider (fail-closed, no empty credential).
        """
        if self.is_empty():
            return False
        if settings is None:
            # No settings to resolve the key against; assume the declared lane
            # is live so a caller can never leak memory on a failed lookup.
            return True
        return bool((settings.get(self.api_key_env) or "").strip())


#: Runner-seam pilot adapters: a lane opts in with ``agents.<name>.pilot``.
#: Only ``codex`` exists; anything else fails loudly instead of running
#: Copilot while the config claims a pilot.
_PILOT_RUNNERS = {"": None, "codex": "codex"}


def _pilot_runner(value: object, where: str) -> str | None:
    raw = _as_str(value, where)
    key = (raw or "").lower()
    if key not in _PILOT_RUNNERS:
        raise ConfigError(
            f"{where} must be one of: {', '.join(k for k in _PILOT_RUNNERS if k)}"
        )
    return _PILOT_RUNNERS[key]


def _provider_override(value: object, where: str) -> ProviderOverride | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be an object")
    unknown = set(value) - set(_PROVIDER_FIELDS) - set(_PROVIDER_INT_FIELDS)
    if unknown:
        raise ConfigError(f"{where} has unknown keys: {', '.join(sorted(unknown))}")
    fields = {key: _as_str(value.get(key), f"{where}.{key}") or "" for key in _PROVIDER_FIELDS}
    ints: dict[str, int] = {}
    for key in _PROVIDER_INT_FIELDS:
        parsed = _as_int(value.get(key), f"{where}.{key}")
        if parsed is not None and parsed < 0:
            raise ConfigError(f"{where}.{key} must not be negative")
        ints[key] = parsed or 0
    override = ProviderOverride(**fields, **ints)
    if override.is_empty():
        return None
    missing = [key for key in _PROVIDER_FIELDS if not getattr(override, key)]
    if missing:
        raise ConfigError(f"{where} is missing: {', '.join(missing)}")
    return override


_WINDOW_DAYS = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


def _parse_clock(value: object, where: str) -> int:
    """Parse ``HH:MM`` into a minute-of-day; reject anything ambiguous."""
    if not isinstance(value, str):
        raise ConfigError(f"{where} must be an HH:MM string")
    try:
        parsed = datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError as exc:
        raise ConfigError(f"{where} must be an HH:MM string, got {value!r}") from exc
    return parsed.hour * 60 + parsed.minute


@dataclass(frozen=True)
class LocationWindow:
    """When periodic work may fire at one site.

    ``always_on`` (or ``stay_awake``) means the window never closes. Otherwise
    the window is open only on ``days`` between ``start_minute`` and
    ``end_minute`` in ``tz``. Windows do not span midnight: a site that needs
    overnight coverage should use ``always_on``.
    """

    always_on: bool = False
    stay_awake: bool = False
    days: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)
    start_minute: int = 0
    end_minute: int = 24 * 60
    tz: str = "UTC"

    @property
    def open_ended(self) -> bool:
        return self.always_on or self.stay_awake

    def is_open(self, moment: datetime) -> bool:
        if self.open_ended:
            return True
        local = moment.astimezone(ZoneInfo(self.tz))
        if local.weekday() not in self.days:
            return False
        minute = local.hour * 60 + local.minute
        return self.start_minute <= minute < self.end_minute

    def next_open(self, moment: datetime) -> datetime:
        """First minute inside the window at or after ``moment`` (UTC)."""
        if self.open_ended or self.is_open(moment):
            return moment.astimezone(timezone.utc).replace(second=0, microsecond=0)
        zone = ZoneInfo(self.tz)
        local = moment.astimezone(zone)
        for offset in range(0, 15):
            day = local.date() + timedelta(days=offset)
            if day.weekday() not in self.days:
                continue
            candidate = datetime.combine(day, time(0, 0), tzinfo=zone) + timedelta(
                minutes=self.start_minute
            )
            if candidate >= local:
                return candidate.astimezone(timezone.utc)
        # Default days cover every weekday, so this is unreachable for valid configs.
        return moment.astimezone(timezone.utc)

    def describe(self) -> dict:
        return {
            "always_on": self.open_ended,
            "stay_awake": self.stay_awake,
            "days": [_WINDOW_DAYS_REVERSE[day] for day in self.days],
            "start": f"{self.start_minute // 60:02d}:{self.start_minute % 60:02d}",
            "end": f"{self.end_minute // 60:02d}:{self.end_minute % 60:02d}",
            "tz": self.tz,
        }


@dataclass(frozen=True)
class PeakWindow:
    """Paid peak-rate hours: when model calls cost double.

    ``windows`` are ``(start_minute, end_minute)`` ranges in ``tz`` on ``days``
    (Python weekday numbers). ``days`` are the calendar days *in* ``tz``, not
    the operator's local days: the org window is the provider's Mon-Fri UTC
    week, so a window whose start lands on the previous evening locally still
    belongs to the next UTC day. ``defer_scheduled`` says whether scheduled
    ticks that are not user-facing should be nudged out of this window, and
    ``relevant`` is the global switch: when it is off the window is still
    parsed and displayed, but nothing is deferred for peak and cost never pays
    the peak uplift (the active provider charges no peak rates at all). The
    values live in ``spend.peak_window`` so hours and timezone are never
    hard-coded.
    """

    days: tuple[int, ...] = (0, 1, 2, 3, 4)
    windows: tuple[tuple[int, int], ...] = ()
    tz: str = "UTC"
    defer_scheduled: bool = False
    # Global peak switch: default true keeps the historical behaviour, false
    # means the provider has no peak rates so no work may wait for off-peak.
    relevant: bool = True
    # ISO dates (YYYY-MM-DD) inside ``tz`` that are holidays, so a weekday
    # holiday is off-peak everywhere (metrics, cost basis and deferral).
    holidays: tuple[str, ...] = ()

    def is_peak(self, moment: datetime) -> bool:
        # Weekday and holiday both follow the window's own zone. Do not switch
        # this to the operator's local day: that would move real spend (the
        # Friday-evening Eastern window is off-peak because it is Saturday in
        # the provider's Mon-Fri UTC week).
        local = moment.astimezone(ZoneInfo(self.tz))
        if local.weekday() not in self.days:
            return False
        if local.date().isoformat() in self.holidays:
            return False
        minute = local.hour * 60 + local.minute
        return any(start <= minute < end for start, end in self.windows)

    def next_off_peak(self, moment: datetime) -> datetime:
        """First minute at or after ``moment`` outside the peak window (UTC)."""
        return self._next_matching(moment, want_peak=False)

    def next_peak(self, moment: datetime) -> datetime:
        """First minute at or after ``moment`` inside the peak window (UTC)."""
        return self._next_matching(moment, want_peak=True)

    def _next_matching(self, moment: datetime, *, want_peak: bool) -> datetime:
        utc = moment.astimezone(timezone.utc)
        current = utc.replace(second=0, microsecond=0)
        if current < utc:
            current += timedelta(minutes=1)
        for _ in range(60 * 24 * 8):
            if self.is_peak(current) is want_peak:
                return current
            current += timedelta(minutes=1)
        state = "opens" if want_peak else "closes"
        raise ConfigError(f"peak window never {state} within 8 days")

    def describe(self) -> dict:
        return {
            "tz": self.tz,
            "days": [_WINDOW_DAYS_REVERSE[day] for day in self.days],
            "windows": [
                {"start": f"{start // 60:02d}:{start % 60:02d}", "end": f"{end // 60:02d}:{end % 60:02d}"}
                for start, end in self.windows
            ],
            "defer_scheduled": self.defer_scheduled,
            "relevant": self.relevant,
            "holidays": list(self.holidays),
        }


def _parse_peak_window(raw: object, where: str) -> PeakWindow | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    tz = _as_str(raw.get("tz"), f"{where}.tz") or "UTC"
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"{where}.tz {tz!r} is not a known timezone") from exc
    days_raw = raw.get("days", ["mon", "tue", "wed", "thu", "fri"])
    if not isinstance(days_raw, list) or not days_raw:
        raise ConfigError(f"{where}.days must be a non-empty list of weekday names")
    days: list[int] = []
    for day in days_raw:
        key = str(day).strip().lower()[:3]
        if key not in _WINDOW_DAYS:
            raise ConfigError(f"{where}.days has unknown weekday {day!r}")
        days.append(_WINDOW_DAYS[key])
    ranges_raw = raw.get("windows")
    if ranges_raw is None:
        ranges_raw = [{"start": raw.get("start"), "end": raw.get("end")}]
    if not isinstance(ranges_raw, list) or not ranges_raw:
        raise ConfigError(f"{where}.windows must be a non-empty list")
    ranges: list[tuple[int, int]] = []
    for index, item in enumerate(ranges_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"{where}.windows[{index}] must be an object")
        start = _parse_clock(item.get("start"), f"{where}.windows[{index}].start")
        end = _parse_clock(item.get("end"), f"{where}.windows[{index}].end")
        if end <= start:
            raise ConfigError(f"{where}.windows[{index}] must end after it starts")
        ranges.append((start, end))
    defer = raw.get("defer_scheduled", False)
    if not isinstance(defer, bool):
        raise ConfigError(f"{where}.defer_scheduled must be a boolean")
    relevant = raw.get("relevant", True)
    if not isinstance(relevant, bool):
        raise ConfigError(f"{where}.relevant must be a boolean")
    holidays_raw = raw.get("holidays", [])
    if not isinstance(holidays_raw, list):
        raise ConfigError(f"{where}.holidays must be a list of YYYY-MM-DD dates")
    holidays: list[str] = []
    for index, item in enumerate(holidays_raw):
        text = str(item).strip() if item is not None else ""
        try:
            parsed = date.fromisoformat(text)
        except ValueError as exc:
            raise ConfigError(
                f"{where}.holidays[{index}] {item!r} is not a YYYY-MM-DD date"
            ) from exc
        if parsed.isoformat() != text:
            raise ConfigError(f"{where}.holidays[{index}] {item!r} is not a YYYY-MM-DD date")
        holidays.append(text)
    return PeakWindow(
        days=tuple(sorted(set(days))),
        windows=tuple(ranges),
        tz=tz,
        defer_scheduled=defer,
        relevant=relevant,
        holidays=tuple(sorted(set(holidays))),
    )


_WINDOW_DAYS_REVERSE = {value: key for key, value in _WINDOW_DAYS.items()}


def _parse_location(name: str, item: object, where: str) -> LocationWindow:
    if not isinstance(item, dict):
        raise ConfigError(f"{where} must be an object")
    always_on = item.get("always_on", False)
    stay_awake = item.get("stay_awake", False)
    for key, value in (("always_on", always_on), ("stay_awake", stay_awake)):
        if not isinstance(value, bool):
            raise ConfigError(f"{where}.{key} must be a boolean")
    window_raw = item.get("window")
    if window_raw is None:
        return LocationWindow(always_on=always_on or True, stay_awake=stay_awake)
    if not isinstance(window_raw, dict):
        raise ConfigError(f"{where}.window must be an object")

    days_raw = window_raw.get("days", ["mon", "tue", "wed", "thu", "fri"])
    if isinstance(days_raw, str):
        days_raw = [days_raw]
    if not isinstance(days_raw, list) or not days_raw:
        raise ConfigError(f"{where}.window.days must be a non-empty list of day names")
    days: list[int] = []
    for entry in days_raw:
        key = str(entry).strip().lower()
        if key not in _WINDOW_DAYS:
            raise ConfigError(
                f"{where}.window.days entry {entry!r} is not one of {', '.join(_WINDOW_DAYS)}"
            )
        days.append(_WINDOW_DAYS[key])
    start_minute = _parse_clock(window_raw.get("start", "09:00"), f"{where}.window.start")
    end_minute = _parse_clock(window_raw.get("end", "17:00"), f"{where}.window.end")
    if start_minute >= end_minute:
        raise ConfigError(
            f"{where}.window: start {window_raw.get('start')!r} must be before end"
            f" {window_raw.get('end')!r} (a window cannot span midnight; use always_on)"
        )
    timezone_name = window_raw.get("tz", "UTC")
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ConfigError(f"{where}.window.tz must be an IANA timezone name")
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"{where}.window.tz {timezone_name!r} is not a known timezone") from exc
    return LocationWindow(
        always_on=always_on,
        stay_awake=stay_awake,
        days=tuple(days),
        start_minute=start_minute,
        end_minute=end_minute,
        tz=timezone_name,
    )


@dataclass
class AgentConfig:
    name: str
    role: str = ""
    description: str = ""
    profile: str | None = None
    agent_id: str | None = None
    model: str | None = None
    # Opt-in fallback model chain (SI-194): at most three models tried once
    # each when the primary fails with a provider overload/server error.
    # Empty means primary-only; an org-level chain is inherited when this is
    # empty.
    fallback_models: list[str] = field(default_factory=list)
    max_credits: int | None = None
    timeout: int | None = None
    sandbox: bool | None = None
    enable_memory: bool = False
    allow: list[str] = field(default_factory=lambda: ["all"])
    deny: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    mcp_config: str | None = None
    reasoning_effort: str | None = None
    # Per-agent CLI build for one bounded trial (``1.0.118-2``). ``None``
    # launches ``Settings.copilot_bin`` (``AGENTS_COPILOT_BIN`` or the host
    # ``copilot``); the pin file is asserted by health/CI, it does not select a
    # binary here.
    cli_version: str | None = None
    # Per-agent provider lane; ``None`` keeps the global ``copilot.env`` provider.
    provider: ProviderOverride | None = None
    # Shared catalog skills linked by name (``agents.<name>.skills`` in
    # org.json). The loader resolves each name under
    # ``shared/skills/<category>/<name>/SKILL.md`` and adds one index line;
    # no copy of the skill lives in the profile.
    skills: list[str] = field(default_factory=list)
    # Tool *presence* filters (schemas in the prompt), not permissions. Empty
    # means "no filter", so an unset config keeps today's argv.
    available_tools: list[str] = field(default_factory=list)
    excluded_tools: list[str] = field(default_factory=list)
    # Headless runs cannot answer a question; ``False`` passes --no-ask-user.
    # Default True because CLI 1.0.102's bundle does not advertise the flag.
    ask_user: bool = True
    tier: str = tiers.DEFAULT_TIER
    tier_requested: str | None = None
    tier_fallback: bool = False
    tier_fallback_reason: str | None = None
    context_max_bytes: int | None = None
    context_max_bytes_per_tool: int | None = None
    runner: str = "job"
    # Bounded runner-seam pilot: ``"codex"`` opts one lane into the Codex CLI
    # adapter instead of the Copilot CLI. Default off (``None``) keeps every
    # lane on Copilot; a pilot lane is also limited by ``AGENTS_CODEX_PILOT``.
    pilot: str | None = None
    enabled: bool = True
    # Contract promise: this agent turns its work into ``next_actions``. A done
    # run from such an agent with no actions is a deviation, not a success.
    delegates: bool = False
    # Agent-scoped lifecycle hooks (SI-220): applied only to this agent's runs
    # on top of the shared org hooks, validated like org hooks and traced with
    # ``source: "agent"``. Empty keeps org hooks only.
    hooks: dict[str, list] = field(default_factory=dict)

    @property
    def agent_name(self) -> str:
        """Value passed to ``copilot --agent``."""
        return self.agent_id or self.name

    def profile_dir(self, home: Path) -> Path:
        raw = self.profile or f"agents/{self.name}"
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (home / path).resolve()

    def profile_file(self, home: Path) -> Path:
        return self.profile_dir(home) / ".github" / "agents" / f"{self.agent_name}.agent.md"


def _as_build_cache(raw: object, where: str) -> dict:
    """Validate a project's shared build cache block.

    ``dir`` must be an absolute path: a shared target dir is only safe to
    point at when every run resolves the same location, and a relative path
    would silently become per-worktree again. ``env`` is a flat NAME->value
    map of strings (C_INCLUDE_PATH, LIBRARY_PATH, ...).
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    directory = raw.get("dir")
    if directory is not None:
        directory = _as_str(directory, f"{where}.dir")
        if directory and not Path(directory).expanduser().is_absolute():
            raise ConfigError(f"{where}.dir must be an absolute path")
    env_raw = raw.get("env")
    if env_raw is not None and not isinstance(env_raw, dict):
        raise ConfigError(f"{where}.env must be an object of NAME: value strings")
    env: dict[str, str] = {}
    for name, value in (env_raw or {}).items():
        if not isinstance(name, str) or not name.strip() or not isinstance(value, str):
            raise ConfigError(f"{where}.env must map a variable name to a string value")
        env[name.strip()] = value
    return {"dir": str(Path(directory).expanduser()) if directory else "", "env": env}


def _parse_project_services(raw: object, where: str) -> list[dict[str, object]]:
    """Validate and normalise ``projects.<slug>.services`` allowlist entries."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{where} must be a list")
    if len(raw) > MAX_PROJECT_SERVICES:
        raise ConfigError(f"{where} has more than {MAX_PROJECT_SERVICES} entries")
    services: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    seen_units: set[str] = set()
    for index, item in enumerate(raw):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{at} must be an object with id, label, unit and optional port")
        extra = sorted(set(item) - {"id", "label", "unit", "port"})
        if extra:
            raise ConfigError(f"{at} has unknown keys: {', '.join(extra)}")
        service_id = item.get("id")
        if not isinstance(service_id, str) or not SERVICE_ID_RE.fullmatch(service_id):
            raise ConfigError(
                f"{at}.id must be 1-64 chars of a-z, 0-9, '-' or '_'"
            )
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ConfigError(f"{at}.label is required")
        label = " ".join(label.split())
        if len(label) > 120:
            raise ConfigError(f"{at}.label must be at most 120 characters")
        unit = validate_service_unit(item.get("unit"), f"{at}.unit")
        port = item.get("port")
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ConfigError(f"{at}.port must be an integer between 1 and 65535")
        if service_id in seen_ids:
            raise ConfigError(f"{at}.id {service_id!r} is duplicated in {where}")
        if unit in seen_units:
            raise ConfigError(f"{at}.unit {unit!r} is duplicated in {where}")
        seen_ids.add(service_id)
        seen_units.add(unit)
        entry: dict[str, object] = {"id": service_id, "label": label, "unit": unit}
        if port is not None:
            entry["port"] = port
        services.append(entry)
    return services


@dataclass
class ProjectConfig:
    slug: str
    repo: str | None = None
    path: str | None = None
    lead: str | None = None
    contributors: list[str] = field(default_factory=list)
    allow: list[str] | None = None
    deny: list[str] = field(default_factory=list)
    max_credits: int | None = None
    sandbox: bool | None = None
    pr_triage: bool = True
    merge_policy: dict = field(default_factory=dict)
    worktrees: str | None = None
    branch_prefix: str | None = None
    # The branch a merge deploys from. Set only for projects with a standing
    # deploy ask: a run that merges into it and closes done must ask.
    deploy_branch: str | None = None
    # Merges into ``deploy_branch`` are already covered by a standing human
    # deploy approval: the result guard records no deploy ask for them.
    deploy_standing_approval: bool = False
    worktree_base: str | None = None
    # Shell commands run once in the checkout before an agent starts (SI-096).
    # Empty means no setup: no subprocess, no stamp and no trace line.
    setup: list[str] = field(default_factory=list)
    isolation: str = "host"
    # Which site owns deliverable work for this project (``home`` or
    # ``office``). ``None`` means the local site. A project owned by another
    # site is still registered locally when the local checkout exists, so that
    # maintenance and read-only work can use it without claiming
    # feature/doc/code work.
    site: str | None = None
    # A site that owns this project exclusively during its location window
    # (``locations.<site>.window`` in org.json). UpstreamApp sets ``office`` so
    # work routes to office during office business hours and home outside them.
    exclusive_window: str | None = None
    # Slug this site-local registration corresponds to in the tracked shipped
    # registry when the two names differ (for example after the public
    # conversion privacy scrub renamed a site's project rows). The drift check
    # accepts the row when either slug is in the shipped office allowlist.
    shipped_slug: str | None = None
    # ``deliverable``: the owner takes feature, doc and code work.
    # ``maintenance``: the local checkout exists only for site-local upkeep
    # (install, panel/binary, reading); deliverable work belongs to the owner.
    scope: str = "deliverable"
    # Explicit allowlist of project services: [{"id", "label", "unit"}], with
    # an optional "port" (1-65535) for services that listen on a TCP port.
    services: list[dict[str, object]] = field(default_factory=list)
    # Shared build cache: {"dir": "<absolute path>", "env": {"NAME": "value"}}.
    # A Rust project sets ``dir`` to a shared CARGO_TARGET_DIR under
    # ~/.cache so every worktree reuses one dependency build instead of
    # duplicating 5-6 GB of debug artifacts per tree, and ``env`` carries the
    # host sysroot paths (C_INCLUDE_PATH/LIBRARY_PATH) that the cargo
    # fingerprint compares. Empty means no shared cache and no env override.
    build_cache: dict = field(default_factory=dict)
    # Project-scoped lifecycle hooks (SI-243): applied only to runs whose
    # message project is this slug, on top of the org hooks and validated the
    # same way, traced with ``source: "project"`` and this slug. Empty keeps
    # only org hooks.
    hooks: dict[str, list] = field(default_factory=dict)

    def owner_is_local(self, site: str | None) -> bool:
        if not self.site:
            return True
        return site is None or self.site == site

    def is_maintenance_only(self, site: str | None) -> bool:
        return self.scope == "maintenance" and not self.owner_is_local(site)

    def workdir(self, home: Path) -> Path | None:
        if not self.path:
            return None
        path = Path(self.path).expanduser()
        return path if path.is_absolute() else (home / path).resolve()

    def repo_path(self, home: Path) -> Path | None:
        return self.workdir(home)


def _parse_lifecycle_hooks(
    hooks_raw: object,
    path: Path,
    label: str,
    source: str,
    project: str | None = None,
) -> dict[str, list]:
    """Validate one lifecycle-hook map: org, agent or project hooks.

    Same event names and hook-entry validation in all three places (SI-220,
    SI-243); the ``source`` tag (``org``, ``agent`` or ``project``) rides on
    every parsed Hook, and project hooks also carry their project slug.
    """
    if not isinstance(hooks_raw, dict):
        raise ConfigError(f"{path}: '{label}' must be an object")
    hooks: dict[str, list] = {}
    for event_name, commands in hooks_raw.items():
        if event_name not in HOOK_EVENTS:
            raise ConfigError(
                f"{path}: {label}.{event_name} is not a lifecycle event"
                f" (known: {', '.join(HOOK_EVENTS)})"
            )
        try:
            parsed = parse_hook_commands(
                commands, source=source, project=project
            )
        except ValueError as exc:
            raise ConfigError(f"{path}: {label}.{event_name} {exc}") from exc
        if parsed:
            hooks[event_name] = parsed
    return hooks


@dataclass
class Org:
    agents: dict[str, AgentConfig]
    projects: dict[str, ProjectConfig]
    schedules: list[dict]
    defaults: dict
    source: Path
    # Host directories outside the org root that sandboxed runs may access.
    # Copilot's OS sandbox only exposes the working directory and --add-dir
    # paths, so a sibling checkout looks "missing" without one of these.
    extra_dirs: list[str] = field(default_factory=list)
    # Reviewed panel bind: {"host": "127.0.0.1", "port": 8787}. Anything other
    # than loopback is an explicit, reviewable exposure decision.
    web: dict = field(default_factory=dict)
    # Lifecycle hook commands: {"message.start": [...], "tool.post": [...],
    # "result.pre": [...], "run.end": [...]}. Missing or empty means no
    # hooks (SI-016, SI-200). The
    # ``post_edit_lint``, ``message_start_context``, ``tool_post_context`` and
    # ``tool_fail_context`` sentinels are parsed into their own fields below and
    # never appear here.
    hooks: dict[str, list[str]] = field(default_factory=dict)
    # Optional post-edit linter, disabled unless configured (SI-091).
    post_edit_lint: PostEditLint | None = None
    # Optional prompt-tail context from ``message.start`` hook stdout, disabled
    # unless configured (SI-101).
    message_start_context: MessageStartContext | None = None
    # Optional tool-result context from ``tool.post`` hook stdout, disabled
    # unless configured (SI-169).
    tool_post_context: ToolPostContext | None = None
    # Optional failed-tool context from ``tool.fail`` hook stdout, disabled
    # unless configured (SI-188).
    tool_fail_context: ToolFailContext | None = None
    # Prompt assembly knobs: {"journal_limit": 3, "project_notes_bytes": 2000,
    # "repo_map_bytes": 1500}. Missing means the defaults in prompt_blocks.py
    # (SI-029, SI-086, SI-092).
    prompt: dict = field(default_factory=dict)
    # Memory maintenance knobs: {"journal_digest_days": 7,
    # "journal_rotate_days": 30}. 0 digest days keeps journals unscanned-by-digest
    # so older configs behave unchanged (SI-047); rotation defaults to 30 in the
    # supervisor and still only compresses days that already have a digest (R5).
    memory: dict = field(default_factory=dict)
    # Optional human-answer candidate capture (SI-190) from
    # ``memory.human_answers``; disabled unless configured.
    human_answers: HumanAnswerCapture | None = None
    # Deviation guard knobs: {"max_reopens": 3}. Missing means the default in
    # ``deviation.DEFAULT_MAX_REOPENS`` (3): the fourth review item for the same
    # case escalates to ``main`` as needs_input instead of being dispatched.
    deviation: dict = field(default_factory=dict)
    # Host-wide limits: {"context_max_bytes_per_tool": 20000,
    # "context_max_bytes_per_turn": 24000,
    # "context_max_bytes_by_verb": {"sed -n": 4000},
    # "context_compact_after_turns": 10, "wip_checkpoints": 0}. Per-agent
    # entries win over these (SI-030, SI-037, SI-171, SI-173).
    # ``wip_checkpoints`` is 0/1 and off by default (SI-098).
    limits: dict = field(default_factory=dict)
    # Per-site business-hours windows: {"office": LocationWindow(...)}. A site
    # missing from this map is always on, which keeps home (and older configs)
    # unchanged.
    locations: dict[str, LocationWindow] = field(default_factory=dict)
    # Authenticated external callers (contract v0 WS1): caller id -> validated
    # registry entry. Missing means no external ingress at all (fail closed).
    external_callers: dict[str, dict] = field(default_factory=dict)
    # Paid peak-rate hours from ``spend.peak_window`` (SI-074). None keeps the
    # historical metrics default and disables scheduled-tick deferral.
    peak_window: PeakWindow | None = None
    # ``spend.cache_hit_warn_delta_pp`` (SI-093): warn when a schedule's or
    # agent's cache-hit ratio is this many points below the window average.
    # None keeps the metrics default; warn-only, never an exit code.
    cache_hit_warn_delta_pp: float | None = None
    # Send-work backends (S2 Low Power): ``{"low_power": {"enabled": false,
    # "agents": 2}}`` (or legacy ``"percentage": 100``). ``agents`` is the
    # active-agent default, clamped to max_parallel at runtime; the legacy
    # percentage (100, 50 or 25) maps to absolute counts at the normal cap.
    # Runtime state holds the operator's choice. Empty means every send-work
    # backend stays off; nothing turns itself on.
    sendwork: dict = field(default_factory=dict)
    # Consent allowlist for per-agent provider lanes: ``{"allow": ["scout"]}``.
    # Empty (the default) means no agent may carry a non-empty ``provider``
    # block; loading such a config raises ConfigError. An empty ``provider``
    # block is off and needs no entry.
    provider_lanes: dict = field(default_factory=dict)
    # Opt-in org-wide fallback model chain (SI-194), at most three models.
    # Per-agent ``fallback_models`` override this list; empty means
    # primary-only and preserves the existing failure path.
    fallback_models: list[str] = field(default_factory=list)
    # Maintenance branch pruning (SI-198): ``{"apply": false}`` is the safe
    # dry-run default; ``{"prune": {"apply": true}}`` is also accepted. The
    # maintenance job only ever deletes provably-safe unheld agent refs.
    branches: dict = field(default_factory=dict)
    # Prompt/memory policy stages (SI-247): ``policies.shadow_stages`` (list
    # or {stage: true}) or a stage block's ``shadow: true`` opts one stage
    # into shadow logging. Absent means every stage is off and prompt bytes
    # are unchanged; flipping a shared stage to enforce is an org config
    # change and is never done by code.
    policies: dict = field(default_factory=dict)
    # Event-driven PR triage dispatch: ``{"enabled": true,
    # "dedupe_seconds": 300}``. A PR submission event (opened, reopened,
    # synchronize, ready_for_review) enqueues one triage task to the project's
    # pm; the 20m sched_pr_triage tick stays the fallback backstop. Absent
    # means enabled with the default dedupe window.
    pr_events: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "Org":
        path = Path(path)
        try:
            raw_text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ConfigError(f"org config not found: {path}") from exc
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
        data = validate_org_config(data, path)

        agents_raw = data.get("agents")
        if not isinstance(agents_raw, dict) or not agents_raw:
            raise ConfigError(f"{path}: 'agents' must be a non-empty object")

        agents: dict[str, AgentConfig] = {}
        for name, item in agents_raw.items():
            where = f"agents.{name}"
            if not isinstance(item, dict):
                raise ConfigError(f"{path}: {where} must be an object")
            profile = _as_str(item.get("profile"), f"{where}.profile")
            runner = (_as_str(item.get("runner"), f"{where}.runner") or "job").lower()
            if runner not in {"job", "acp"}:
                raise ConfigError(f"{path}: {where}.runner must be 'job' or 'acp'")
            tier_raw = _as_str(item.get("tier"), f"{where}.tier")
            tier, tier_fallback_reason = tiers.normalize(tier_raw)
            tier_defaults = tiers.profile(tier)
            agents[name] = AgentConfig(
                name=name,
                role=_as_str(item.get("role"), f"{where}.role") or "",
                description=_as_str(item.get("description"), f"{where}.description") or "",
                profile=profile,
                agent_id=_as_str(item.get("agent_id"), f"{where}.agent_id"),
                model=_as_str(item.get("model"), f"{where}.model") or tier_defaults["model"],
                fallback_models=_as_fallback_models(
                    item.get("fallback_models"), f"{where}.fallback_models"
                ),
                max_credits=_as_int(item.get("max_credits"), f"{where}.max_credits"),
                timeout=_as_int(item.get("timeout"), f"{where}.timeout"),
                sandbox=item.get("sandbox") if isinstance(item.get("sandbox"), bool) else None,
                enable_memory=bool(item.get("enable_memory", False)),
                allow=_as_str_list(item.get("allow"), f"{where}.allow") or ["all"],
                deny=_as_str_list(item.get("deny"), f"{where}.deny"),
                extra_args=_as_str_list(item.get("extra_args"), f"{where}.extra_args"),
                mcp_config=_as_str(item.get("mcp_config"), f"{where}.mcp_config"),
                cli_version=_cli_version(item.get("cli_version"), f"{where}.cli_version"),
                provider=_provider_override(item.get("provider"), f"{where}.provider"),
                reasoning_effort=_as_str(item.get("reasoning_effort"), f"{where}.reasoning_effort")
                or tier_defaults["reasoning_effort"],
                skills=_as_str_list(item.get("skills"), f"{where}.skills"),
                available_tools=_as_str_list(
                    item.get("available_tools"), f"{where}.available_tools"
                ),
                excluded_tools=_as_str_list(
                    item.get("excluded_tools"), f"{where}.excluded_tools"
                ),
                ask_user=bool(item.get("ask_user", True)),
                tier=tier,
                tier_requested=tier_raw,
                tier_fallback=bool(tier_fallback_reason),
                tier_fallback_reason=tier_fallback_reason,
                context_max_bytes=_as_int(
                    item.get("context_max_bytes"), f"{where}.context_max_bytes"
                ),
                context_max_bytes_per_tool=_as_int(
                    item.get("context_max_bytes_per_tool"), f"{where}.context_max_bytes_per_tool"
                ),
                runner=(_as_str(item.get("runner"), f"{where}.runner") or "job").lower(),
                pilot=_pilot_runner(item.get("pilot"), f"{where}.pilot"),
                enabled=bool(item.get("enabled", True)),
                delegates=bool(item.get("delegates", False)),
                hooks=_parse_lifecycle_hooks(
                    item.get("hooks") if item.get("hooks") is not None else {},
                    path,
                    f"{where}.hooks",
                    "agent",
                ),
            )

        provider_lanes_raw = data.get("provider_lanes")
        if provider_lanes_raw is None:
            provider_lanes_raw = {}
        if not isinstance(provider_lanes_raw, dict):
            raise ConfigError(f"{path}: 'provider_lanes' must be an object")
        unknown_lane_keys = set(provider_lanes_raw) - {"allow"}
        if unknown_lane_keys:
            raise ConfigError(
                f"{path}: provider_lanes has unknown keys:"
                f" {', '.join(sorted(unknown_lane_keys))}"
            )
        provider_lane_allow = _as_str_list(
            provider_lanes_raw.get("allow"), "provider_lanes.allow"
        )
        for name in provider_lane_allow:
            if name not in agents:
                raise ConfigError(
                    f"{path}: provider_lanes.allow names {name!r},"
                    " which is not a configured agent"
                )
        # Consent boundary: a non-empty provider block is honoured only for an
        # explicitly allowlisted agent. An empty block is off, not a lane.
        for name, agent_config in agents.items():
            if agent_config.provider is not None and name not in provider_lane_allow:
                raise ConfigError(
                    f"{path}: agents.{name}.provider is not allowed;"
                    f" add {name!r} to provider_lanes.allow only with an explicit"
                    " consent decision (see agents/ops/notes/scout-free-tier-lane-2026-11-29.md)"
                )
        provider_lanes = {"allow": provider_lane_allow}
        fallback_models = _as_fallback_models(
            data.get("fallback_models"), f"{path}: fallback_models"
        )

        # `guard merge` accepts any project lead, while guard-tool.py refuses
        # `gh pr merge` for anyone outside tool_guards.lead_agents. A lead
        # missing from that list would pass the gate and fail at the hook, so
        # validate the documented invariant at load time. guard-tool.py starts
        # from DEFAULTS["lead_agents"] and only overrides it from a present,
        # valid list, so an absent block (or an absent key) uses the same set
        # here and never skips the check.
        tool_guards_raw = data.get("tool_guards")
        lead_agents: set[str] = {"main", "pm"}
        if isinstance(tool_guards_raw, dict):
            configured_leads = tool_guards_raw.get("lead_agents")
            if configured_leads is not None:
                if not isinstance(configured_leads, list) or not all(
                    isinstance(name, str) and name.strip() for name in configured_leads
                ):
                    raise ConfigError(
                        f"{path}: 'tool_guards.lead_agents' must be a list of agent names"
                    )
                lead_agents = {name.strip() for name in configured_leads}
            # SI-248: shadowed-program guard config is optional and off by
            # default; reject obvious shape mistakes at load instead of letting
            # guard-tool.py ignore them silently.
            shadow_mode = tool_guards_raw.get("deny_shadowed_program")
            if shadow_mode is not None:
                valid_modes = {
                    "off", "false", "warning", "warn", "audit",
                    "enforce", "true", "deny",
                }
                if not isinstance(shadow_mode, bool) and not (
                    isinstance(shadow_mode, str)
                    and shadow_mode.strip().lower() in valid_modes
                ):
                    raise ConfigError(
                        f"{path}: 'tool_guards.deny_shadowed_program' must be a"
                        " boolean or one of off/warning/enforce"
                    )
            trusted_dirs = tool_guards_raw.get("trusted_program_dirs")
            if trusted_dirs is not None and (
                not isinstance(trusted_dirs, list)
                or not all(
                    isinstance(item, str) and item.strip()
                    for item in trusted_dirs
                )
            ):
                raise ConfigError(
                    f"{path}: 'tool_guards.trusted_program_dirs' must be a list"
                    " of directory paths"
                )
            witnessed = tool_guards_raw.get("witnessed_programs")
            if witnessed is not None:
                if isinstance(witnessed, dict):
                    if not all(isinstance(item, str) for item in witnessed):
                        raise ConfigError(
                            f"{path}: 'tool_guards.witnessed_programs' keys"
                            " must be strings"
                        )
                elif isinstance(witnessed, list):
                    if not all(
                        isinstance(item, (str, dict)) for item in witnessed
                    ):
                        raise ConfigError(
                            f"{path}: 'tool_guards.witnessed_programs' entries"
                            " must be strings or {path, sha256} objects"
                        )
                else:
                    raise ConfigError(
                        f"{path}: 'tool_guards.witnessed_programs' must be an"
                        " object or list"
                    )

        # `guard merge` also accepts an agent whose role names a lead, so the
        # same set must contain it or the gate passes and the hook refuses.
        for name, agent_config in agents.items():
            if (
                LEAD_ROLE_MARKER in (agent_config.role or "").lower()
                and name not in lead_agents
            ):
                raise ConfigError(
                    f"{path}: agents.{name} holds a lead role ({agent_config.role})"
                    " but is not in tool_guards.lead_agents, so guard merge would"
                    " accept its merge and guard-tool.py would refuse it"
                )

        projects: dict[str, ProjectConfig] = {}
        projects_raw = data.get("projects") or {}
        if not isinstance(projects_raw, dict):
            raise ConfigError(f"{path}: 'projects' must be an object")
        for slug, item in projects_raw.items():
            where = f"projects.{slug}"
            if not isinstance(item, dict):
                raise ConfigError(f"{path}: {where} must be an object")
            allow_raw = item.get("allow")
            pr_triage_raw = item.get("pr_triage", True)
            if not isinstance(pr_triage_raw, bool):
                raise ConfigError(f"{path}: {where}.pr_triage must be a boolean")
            site = _as_str(item.get("site"), f"{where}.site")
            legacy_owner = _as_str(item.get("managed_by"), f"{where}.managed_by")
            if site and legacy_owner and site.strip().lower() != legacy_owner.strip().lower():
                raise ConfigError(
                    f"{path}: {where}.site and {where}.managed_by disagree"
                )
            site = site or legacy_owner
            if site is not None:
                site = site.strip().lower()
                if not site or not all(c.isalnum() or c in "-_" for c in site):
                    raise ConfigError(
                        f"{path}: {where}.site must be a site name"
                        " (1+ chars of a-z, 0-9, '-' or '_')"
                    )
            exclusive_window = _as_str(
                item.get("exclusive_window"), f"{where}.exclusive_window"
            )
            if exclusive_window is not None:
                exclusive_window = exclusive_window.strip().lower()
                if not exclusive_window or not all(
                    c.isalnum() or c in "-_" for c in exclusive_window
                ):
                    raise ConfigError(
                        f"{path}: {where}.exclusive_window must be a site name"
                        " (1+ chars of a-z, 0-9, '-' or '_')"
                    )
            scope = (_as_str(item.get("scope"), f"{where}.scope") or "deliverable").strip().lower()
            if scope not in {"deliverable", "maintenance"}:
                raise ConfigError(
                    f"{path}: {where}.scope must be 'deliverable' or 'maintenance'"
                )
            services = _parse_project_services(
                item.get("services"), f"{path}: {where}.services"
            )
            project_hooks = _parse_lifecycle_hooks(
                item.get("hooks") if item.get("hooks") is not None else {},
                path,
                f"{where}.hooks",
                "project",
                project=slug,
            )
            projects[slug] = ProjectConfig(
                slug=slug,
                repo=_as_str(item.get("repo"), f"{where}.repo"),
                path=_as_str(item.get("path"), f"{where}.path"),
                lead=_as_str(item.get("lead"), f"{where}.lead"),
                contributors=_as_str_list(item.get("contributors"), f"{where}.contributors"),
                allow=_as_str_list(allow_raw, f"{where}.allow") if allow_raw is not None else None,
                deny=_as_str_list(item.get("deny"), f"{where}.deny"),
                max_credits=_as_int(item.get("max_credits"), f"{where}.max_credits"),
                sandbox=item.get("sandbox") if isinstance(item.get("sandbox"), bool) else None,
                pr_triage=pr_triage_raw,
                merge_policy=item.get("merge_policy") if isinstance(item.get("merge_policy"), dict) else {},
                worktrees=_as_str(item.get("worktrees"), f"{where}.worktrees"),
                branch_prefix=_as_str(item.get("branch_prefix"), f"{where}.branch_prefix"),
                deploy_branch=_as_str(item.get("deploy_branch"), f"{where}.deploy_branch"),
                deploy_standing_approval=(
                    item.get("deploy_standing_approval")
                    if isinstance(item.get("deploy_standing_approval"), bool)
                    else False
                ),
                worktree_base=_as_str(item.get("worktree_base"), f"{where}.worktree_base"),
                setup=_as_str_list(item.get("setup"), f"{where}.setup"),
                isolation=(_as_str(item.get("isolation"), f"{where}.isolation") or "host").lower(),
                site=site,
                exclusive_window=exclusive_window,
                shipped_slug=_as_str(
                    item.get("shipped_slug"), f"{where}.shipped_slug"
                ),
                scope=scope,
                services=services,
                build_cache=_as_build_cache(item.get("build_cache"), f"{where}.build_cache"),
                hooks=project_hooks,
            )

        _apply_host_project_repos(path, projects)

        mapped_units: dict[str, str] = {}
        for slug, project in projects.items():
            if project.lead and project.lead not in agents:
                raise ConfigError(f"{path}: project {slug!r} lead {project.lead!r} is not a configured agent")
            if project.lead and lead_agents is not None and project.lead not in lead_agents:
                raise ConfigError(
                    f"{path}: project {slug!r} lead {project.lead!r} is not in"
                    " tool_guards.lead_agents, so guard-tool.py would refuse its merges"
                )
            for contributor in project.contributors:
                if contributor not in agents:
                    raise ConfigError(
                        f"{path}: project {slug!r} contributor {contributor!r} is not a configured agent"
                    )
            if project.lead and project.lead in project.contributors:
                raise ConfigError(f"{path}: project {slug!r} lead is also listed as a contributor")
            if project.isolation not in {"host", "container"}:
                raise ConfigError(f"{path}: project {slug!r} isolation must be 'host' or 'container'")
            for service in project.services:
                unit = service["unit"]
                previous = mapped_units.get(unit)
                if previous is not None:
                    raise ConfigError(
                        f"{path}: unit {unit!r} is mapped to both {previous!r} and {slug!r}"
                    )
                mapped_units[unit] = slug

        from . import schedule_store as _schedule_store

        schedules, _, _ = _schedule_store.load_schedules(path, data, agents)

        from . import ingress as _ingress

        try:
            external_callers = _ingress.validate_registry(
                data.get("external_callers"), agents, str(path)
            )
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

        defaults = data.get("defaults") or {}
        if not isinstance(defaults, dict):
            raise ConfigError(f"{path}: 'defaults' must be an object")

        workspace = data.get("workspace") or {}
        if not isinstance(workspace, dict):
            raise ConfigError(f"{path}: 'workspace' must be an object")
        extra_dirs = _as_str_list(workspace.get("extra_dirs"), f"{path}: workspace.extra_dirs")

        web_raw = data.get("web") or {}
        if not isinstance(web_raw, dict):
            raise ConfigError(f"{path}: 'web' must be an object")
        web: dict = {}
        host = web_raw.get("host")
        if host is not None:
            if not isinstance(host, str) or not valid_web_host(host.strip()):
                raise ConfigError(
                    f"{path}: web.host must be one hostname or IP address"
                    " (no whitespace, newlines or leading '-')"
                )
            web["host"] = host.strip()
        port = web_raw.get("port")
        if port is not None:
            if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                raise ConfigError(f"{path}: web.port must be an integer between 1 and 65535")
            web["port"] = port

        hooks_raw = data.get("hooks") or {}
        if not isinstance(hooks_raw, dict):
            raise ConfigError(f"{path}: 'hooks' must be an object")
        post_edit_lint = None
        message_start_context = None
        tool_post_context = None
        tool_fail_context = None
        for event_name, commands in hooks_raw.items():
            if event_name == POST_EDIT_LINT_KEY:
                try:
                    post_edit_lint = parse_post_edit_lint(commands)
                except ValueError as exc:
                    raise ConfigError(f"{path}: hooks.{event_name} {exc}") from exc
            elif event_name == MESSAGE_START_CONTEXT_KEY:
                try:
                    message_start_context = parse_message_start_context(commands)
                except ValueError as exc:
                    raise ConfigError(f"{path}: hooks.{event_name} {exc}") from exc
            elif event_name == TOOL_POST_CONTEXT_KEY:
                try:
                    tool_post_context = parse_tool_post_context(commands)
                except ValueError as exc:
                    raise ConfigError(f"{path}: hooks.{event_name} {exc}") from exc
            elif event_name == TOOL_FAIL_CONTEXT_KEY:
                try:
                    tool_fail_context = parse_tool_fail_context(commands)
                except ValueError as exc:
                    raise ConfigError(f"{path}: hooks.{event_name} {exc}") from exc
        hooks = _parse_lifecycle_hooks(
            {
                key: value
                for key, value in hooks_raw.items()
                if key
                not in (
                    POST_EDIT_LINT_KEY,
                    MESSAGE_START_CONTEXT_KEY,
                    TOOL_POST_CONTEXT_KEY,
                    TOOL_FAIL_CONTEXT_KEY,
                )
            },
            path,
            "hooks",
            "org",
        )

        prompt_raw = data.get("prompt") or {}
        if not isinstance(prompt_raw, dict):
            raise ConfigError(f"{path}: 'prompt' must be an object")
        prompt: dict = {}
        journal_limit = prompt_raw.get("journal_limit")
        if journal_limit is not None:
            if isinstance(journal_limit, bool) or not isinstance(journal_limit, int) or journal_limit < 0:
                raise ConfigError(f"{path}: prompt.journal_limit must be a non-negative integer")
            prompt["journal_limit"] = journal_limit
        memory_values = prompt_raw.get("memory_values")
        if memory_values is not None:
            if (
                isinstance(memory_values, bool)
                or not isinstance(memory_values, int)
                or memory_values < 0
                or memory_values > 10
            ):
                raise ConfigError(f"{path}: prompt.memory_values must be an integer from 0 to 10")
            prompt["memory_values"] = memory_values
        preflight_bytes = prompt_raw.get("preflight_bytes")
        if preflight_bytes is not None:
            if (
                isinstance(preflight_bytes, bool)
                or not isinstance(preflight_bytes, int)
                or preflight_bytes < 0
            ):
                raise ConfigError(
                    f"{path}: prompt.preflight_bytes must be a non-negative integer"
                )
            prompt["preflight_bytes"] = preflight_bytes
        project_notes_bytes = prompt_raw.get("project_notes_bytes")
        if project_notes_bytes is not None:
            if (
                isinstance(project_notes_bytes, bool)
                or not isinstance(project_notes_bytes, int)
                or project_notes_bytes < 0
            ):
                raise ConfigError(
                    f"{path}: prompt.project_notes_bytes must be a non-negative integer"
                )
            prompt["project_notes_bytes"] = project_notes_bytes
        repo_map_bytes = prompt_raw.get("repo_map_bytes")
        if repo_map_bytes is not None:
            if (
                isinstance(repo_map_bytes, bool)
                or not isinstance(repo_map_bytes, int)
                or repo_map_bytes < 0
            ):
                raise ConfigError(
                    f"{path}: prompt.repo_map_bytes must be a non-negative integer"
                )
            prompt["repo_map_bytes"] = repo_map_bytes
        skills_bytes = prompt_raw.get("skills_bytes")
        if skills_bytes is not None:
            if (
                isinstance(skills_bytes, bool)
                or not isinstance(skills_bytes, int)
                or skills_bytes < 0
            ):
                raise ConfigError(
                    f"{path}: prompt.skills_bytes must be a non-negative integer"
                )
            prompt["skills_bytes"] = skills_bytes

        memory_raw = data.get("memory") or {}
        if not isinstance(memory_raw, dict):
            raise ConfigError(f"{path}: 'memory' must be an object")
        memory: dict = {}
        digest_days = memory_raw.get("journal_digest_days")
        if digest_days is not None:
            if isinstance(digest_days, bool) or not isinstance(digest_days, int) or digest_days < 0:
                raise ConfigError(f"{path}: memory.journal_digest_days must be a non-negative integer")
            memory["journal_digest_days"] = digest_days
        rotate_days = memory_raw.get("journal_rotate_days")
        if rotate_days is not None:
            if isinstance(rotate_days, bool) or not isinstance(rotate_days, int) or rotate_days < 0:
                raise ConfigError(f"{path}: memory.journal_rotate_days must be a non-negative integer")
            memory["journal_rotate_days"] = rotate_days
        human_answers = None
        human_answers_raw = memory_raw.get("human_answers")
        if human_answers_raw is not None:
            try:
                human_answers = parse_human_answers(human_answers_raw)
            except ValueError as exc:
                raise ConfigError(f"{path}: memory.human_answers {exc}") from exc

        deviation_raw = data.get("deviation") or {}
        if not isinstance(deviation_raw, dict):
            raise ConfigError(f"{path}: 'deviation' must be an object")
        deviation: dict = {}
        max_reopens = deviation_raw.get("max_reopens")
        if max_reopens is not None:
            if (
                isinstance(max_reopens, bool)
                or not isinstance(max_reopens, int)
                or max_reopens < 1
            ):
                raise ConfigError(f"{path}: deviation.max_reopens must be a positive integer")
            deviation["max_reopens"] = max_reopens

        limits_raw = data.get("limits") or {}
        if not isinstance(limits_raw, dict):
            raise ConfigError(f"{path}: 'limits' must be an object")
        limits: dict = {}
        for key in (
            "context_max_bytes",
            "context_max_bytes_per_tool",
            "context_max_bytes_per_turn",
            "context_max_bytes_per_path",
            "context_compact_after_turns",
            "context_handoff_bytes",
            "wip_checkpoints",
            "task_budget_tokens",
        ):
            value = limits_raw.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError(f"{path}: limits.{key} must be a non-negative integer")
            limits[key] = value
        by_verb_raw = limits_raw.get("context_max_bytes_by_verb")
        if by_verb_raw is not None:
            if not isinstance(by_verb_raw, dict):
                raise ConfigError(
                    f"{path}: limits.context_max_bytes_by_verb must be an object"
                )
            by_verb: dict[str, int] = {}
            for verb, value in by_verb_raw.items():
                if not isinstance(verb, str) or not verb.strip():
                    raise ConfigError(
                        f"{path}: limits.context_max_bytes_by_verb keys must be"
                        " non-empty verb labels"
                    )
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ConfigError(
                        f"{path}: limits.context_max_bytes_by_verb.{verb} must be a"
                        " non-negative integer"
                    )
                by_verb[verb.strip()] = value
            limits["context_max_bytes_by_verb"] = by_verb

        sendwork_raw = data.get("sendwork") or {}
        if not isinstance(sendwork_raw, dict):
            raise ConfigError(f"{path}: 'sendwork' must be an object")
        sendwork = dict(sendwork_raw)
        low_power_raw = sendwork.get("low_power")
        if low_power_raw is not None:
            if not isinstance(low_power_raw, dict):
                raise ConfigError(f"{path}: sendwork.low_power must be an object")
            low_power_cfg = dict(low_power_raw)
            # The S2 fixed cap is superseded by the manual percentage; drop a
            # legacy key instead of crashing a config that predates the switch.
            low_power_cfg.pop("cap", None)
            lp_enabled = low_power_cfg.get("enabled", False)
            if not isinstance(lp_enabled, bool):
                raise ConfigError(
                    f"{path}: sendwork.low_power.enabled must be a boolean"
                )
            pct_raw = low_power_cfg.get("percentage", 100)
            if isinstance(pct_raw, str):
                pct_text = pct_raw.strip()
                if pct_text.endswith("%"):
                    pct_text = pct_text[:-1].strip()
                try:
                    pct_raw = int(pct_text)
                except ValueError:
                    pct_raw = None
            if (not isinstance(pct_raw, int) or isinstance(pct_raw, bool)
                    or pct_raw not in (100, 50, 25)):
                raise ConfigError(
                    f"{path}: sendwork.low_power.percentage must be 100, 50 or 25"
                )
            low_power_cfg["enabled"] = lp_enabled
            low_power_cfg["percentage"] = pct_raw
            if "agents" in low_power_cfg:
                agents_raw = low_power_cfg["agents"]
                if (isinstance(agents_raw, bool) or not isinstance(agents_raw, int)
                        or agents_raw < 0):
                    raise ConfigError(
                        f"{path}: sendwork.low_power.agents must be a non-negative"
                        " integer"
                    )
                low_power_cfg["agents"] = agents_raw
            sendwork["low_power"] = low_power_cfg

        locations_raw = data.get("locations") or {}
        if not isinstance(locations_raw, dict):
            raise ConfigError(f"{path}: 'locations' must be an object")
        locations: dict[str, LocationWindow] = {}
        for name, item in locations_raw.items():
            locations[name] = _parse_location(name, item, f"{path}: locations.{name}")

        spend_raw = data.get("spend") or {}
        if not isinstance(spend_raw, dict):
            raise ConfigError(f"{path}: 'spend' must be an object")
        peak_window = _parse_peak_window(spend_raw.get("peak_window"), f"{path}: spend.peak_window")
        cache_delta_raw = spend_raw.get("cache_hit_warn_delta_pp")
        cache_delta: float | None = None
        if cache_delta_raw is not None:
            if isinstance(cache_delta_raw, bool) or not isinstance(cache_delta_raw, (int, float)):
                raise ConfigError(
                    f"{path}: spend.cache_hit_warn_delta_pp must be a number"
                )
            cache_delta = float(cache_delta_raw)

        policies_raw = data.get("policies") or {}
        if not isinstance(policies_raw, dict):
            raise ConfigError(f"{path}: 'policies' must be an object")
        policies = _parse_policies(policies_raw, f"{path}: policies")

        branches_raw = data.get("branches") or {}
        if not isinstance(branches_raw, dict):
            raise ConfigError(f"{path}: 'branches' must be an object")
        prune_raw = branches_raw.get("prune")
        if prune_raw is None:
            prune_raw = branches_raw
        elif not isinstance(prune_raw, dict):
            raise ConfigError(f"{path}: branches.prune must be an object")
        branches: dict = {}
        branch_apply = prune_raw.get("apply")
        if branch_apply is not None:
            if not isinstance(branch_apply, bool):
                raise ConfigError(f"{path}: branches.apply must be a boolean")
            branches["apply"] = branch_apply
        branch_base = prune_raw.get("base")
        if branch_base is not None:
            if not isinstance(branch_base, str) or not branch_base.strip():
                raise ConfigError(f"{path}: branches.base must be a non-empty string")
            branches["base"] = branch_base.strip()

        pr_events = _parse_pr_events(data.get("pr_events"), f"{path}: pr_events")

        return cls(
            agents=agents,
            projects=projects,
            schedules=schedules,
            defaults=defaults,
            source=path,
            extra_dirs=extra_dirs,
            web=web,
            hooks=hooks,
            post_edit_lint=post_edit_lint,
            message_start_context=message_start_context,
            tool_post_context=tool_post_context,
            tool_fail_context=tool_fail_context,
            prompt=prompt,
            memory=memory,
            human_answers=human_answers,
            deviation=deviation,
            limits=limits,
            locations=locations,
            external_callers=external_callers,
            peak_window=peak_window,
            cache_hit_warn_delta_pp=cache_delta,
            sendwork=sendwork,
            provider_lanes=provider_lanes,
            fallback_models=fallback_models,
            branches=branches,
            policies=policies,
            pr_events=pr_events,
        )

    def shadow_stage(self, stage: str) -> bool:
        """Whether a prompt/memory policy stage is opted into shadow (SI-247)."""
        name = str(stage or "").strip()
        if not name:
            return False
        policies = self.policies if isinstance(self.policies, dict) else {}
        stages = policies.get("shadow_stages")
        if isinstance(stages, list):
            if any(isinstance(item, str) and item.strip() == name for item in stages):
                return True
        elif isinstance(stages, dict):
            value = stages.get(name)
            if value is True or value == "shadow":
                return True
            if isinstance(value, dict):
                flag = value.get("shadow")
                if flag is True or flag == "shadow":
                    return True
        stage_cfg = policies.get(name)
        if isinstance(stage_cfg, dict):
            flag = stage_cfg.get("shadow")
            if flag is True or flag == "shadow":
                return True
        return False

    def agent(self, name: str) -> AgentConfig:
        try:
            return self.agents[name]
        except KeyError as exc:
            raise ConfigError(f"unknown agent {name!r}; known: {', '.join(sorted(self.agents))}") from exc

    def project(self, slug: str | None) -> ProjectConfig | None:
        if not slug:
            return None
        return self.projects.get(slug)

    def enabled_agents(self) -> list[AgentConfig]:
        return [a for a in self.agents.values() if a.enabled]


# Host-local project repo overrides. After the public-conversion privacy scrub
# the tracked ``system/config/org.json`` carries placeholder ``example-org/<slug>``
# repos; the real private ``owner/name`` must not return to tracked config, so a
# host records the real repo map in ``runtime/config/project-repos.json`` (gitignored
# runtime state) or the file named by ``AGENTS_PROJECT_REPOS``. Missing file means
# no override and the tracked registry stays authoritative.
PROJECT_REPOS_REL = "runtime/config/project-repos.json"


def _project_repos_path(org_path: Path) -> Path:
    # ``<checkout>/system/config/org.json`` -> ``<checkout>/runtime/config/project-repos.json``
    root = org_path.resolve().parents[2] if len(org_path.resolve().parents) >= 3 else org_path.parent
    override = (os.environ.get("AGENTS_PROJECT_REPOS") or "").strip()
    if not override:
        override = (_read_env_file(root / "copilot.env").get("AGENTS_PROJECT_REPOS") or "").strip()
    if override:
        target = Path(override).expanduser()
        return target if target.is_absolute() else (root / target).resolve()
    return root / PROJECT_REPOS_REL


def _apply_host_project_repos(org_path: Path, projects: dict) -> None:
    """Replace placeholder project ``repo`` values from a host-local map.

    The map is ``{slug: "owner/name"}``. Only an existing project's blank or
    ``example-org/`` placeholder repo is replaced: a real repo already in the
    tracked registry stays, so the override never silently retargets a project
    the registry names explicitly. An unknown slug is ignored with a warning:
    a host can register a project's map entry before the tracked registry
    change deploys, and failing ``Org.load`` here would kill every scheduler
    job (and drop zero-LLM canary slots) until the map is edited. A malformed
    file or repo value still fails loud rather than falling back to a
    placeholder that makes triage crash.
    """
    path = _project_repos_path(org_path)
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{path}: invalid project repos override: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be an object of {{slug: repo}}")
    for slug, repo in raw.items():
        owner, sep, name = (repo or "").strip().partition("/") if isinstance(repo, str) else ("", "", "")
        if not sep or not owner or not name or any(ch.isspace() for ch in owner + name):
            raise ConfigError(f"{path}: {slug!r} must map to an 'owner/name' repo")
        project = projects.get(slug)
        if project is None:
            print(
                f"[config] warning: {path}: ignoring unknown project {slug!r}"
                " in host project-repos override (not in the active org registry)",
                file=sys.stderr,
            )
            continue
        tracked = project.repo or ""
        if tracked and not tracked.lower().startswith("example-org/"):
            continue
        project.repo = f"{owner}/{name}"


def _parse_pr_events(raw: object, where: str) -> dict:
    """Validate the optional ``pr_events`` block; absent means enabled default."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    unknown = set(raw) - {"enabled", "dedupe_seconds"}
    if unknown:
        raise ConfigError(
            f"{where} has unknown keys: {', '.join(sorted(unknown))}"
        )
    out: dict = {}
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ConfigError(f"{where}.enabled must be a boolean")
        out["enabled"] = raw["enabled"]
    if "dedupe_seconds" in raw:
        value = raw["dedupe_seconds"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(f"{where}.dedupe_seconds must be an integer >= 0")
        out["dedupe_seconds"] = value
    return out


def _parse_policies(raw: dict, where: str) -> dict:
    """Validate the non-role policy block, keeping absent stages off (SI-247)."""
    policies = dict(raw)
    stages = raw.get("shadow_stages")
    if stages is not None:
        if isinstance(stages, list):
            for name in stages:
                if not isinstance(name, str) or not name.strip():
                    raise ConfigError(
                        f"{where}.shadow_stages must be a list of stage names"
                    )
        elif isinstance(stages, dict):
            for name, value in stages.items():
                if not isinstance(name, str) or not name.strip():
                    raise ConfigError(
                        f"{where}.shadow_stages must name a stage"
                    )
                flag = value.get("shadow") if isinstance(value, dict) else value
                if not (
                    isinstance(flag, bool) or flag in ("off", "shadow", "enforce")
                ):
                    raise ConfigError(
                        f"{where}.shadow_stages.{name} must be true/false"
                        " or off/shadow/enforce"
                    )
        else:
            raise ConfigError(
                f"{where}.shadow_stages must be a list or object"
            )
    for name, value in raw.items():
        if name == "shadow_stages":
            continue
        if isinstance(value, dict) and "shadow" in value:
            flag = value.get("shadow")
            if not (isinstance(flag, bool) or flag in ("off", "shadow", "enforce")):
                raise ConfigError(
                    f"{where}.{name}.shadow must be true/false"
                    " or off/shadow/enforce"
                )
    return policies


def _origin_repo(root: Path) -> str | None:
    """``owner/name`` of a checkout's origin remote, or None when unknown."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    url = completed.stdout.strip()
    if completed.returncode != 0 or not url:
        return None
    url = re.sub(r"^[a-z+]+://[^/]+/", "", url) if "://" in url else url.split(":", 1)[-1]
    return url.removesuffix(".git").strip("/") or None


def _checkout_path_key(value) -> str | None:
    """Canonical absolute path for a config ``path`` value, or None."""
    if not isinstance(value, (str, Path)) or not str(value).strip():
        return None
    try:
        return str(Path(str(value)).expanduser().resolve())
    except (OSError, ValueError):
        return None


def office_registry_drift(
    office_path: str | Path, shipped_path: str | Path | None = None
) -> list[str]:
    """Project slugs an office registry adds beyond the shipped site allowlist.

    The allowlist is derived from the committed registry, never hand-written:
    every shipped project whose ``site`` is ``office``, plus the checkout the
    shipped file itself lives in (so a site may register its own checkout, e.g.
    ``agents-local`` for ``Qwarkster/agents``). That checkout is allowed by
    ``repo`` when the row carries one and by ``path`` when it does not, because
    a repo-less maintenance row still points at the same local install. An
    office entry outside that set is drift: ``pr has-work`` and the scheduler
    would keep targeting a project the shipped registry never assigned to this
    site.
    """
    office_file = Path(office_path)
    shipped_file = Path(shipped_path) if shipped_path else office_file
    if office_file.resolve() == shipped_file.resolve():
        return []
    office = json.loads(office_file.read_text(encoding="utf-8")).get("projects") or {}
    shipped = json.loads(shipped_file.read_text(encoding="utf-8")).get("projects") or {}
    if not isinstance(office, dict) or not isinstance(shipped, dict):
        raise ConfigError(f"{office_file}: 'projects' must be an object")
    allowed_slugs = {
        slug
        for slug, item in shipped.items()
        if isinstance(item, dict) and str(item.get("site") or "").strip().lower() == "office"
    }
    checkout_root = shipped_file.resolve().parents[2]
    allowed_repos = {_origin_repo(checkout_root)} - {None}
    allowed_paths = {_checkout_path_key(checkout_root)} - {None}
    return sorted(
        slug
        for slug, item in office.items()
        if slug not in allowed_slugs
        and not (
            isinstance(item, dict)
            and item.get("shipped_slug") in allowed_slugs
        )
        and not (
            isinstance(item, dict)
            and (
                item.get("repo") in allowed_repos
                or (
                    not item.get("repo")
                    and _checkout_path_key(item.get("path")) in allowed_paths
                )
            )
        )
    )


class OrgConfigSchema(TypedDict, total=False):
    """Typed top-level schema of ``system/config/org.json`` (Track 1, option C).

    Every key classified by the Track 0 usage audit is typed here, plus the
    optional top-level blocks ``Org.load`` parses but the shipped file omits
    (``defaults``, ``fallback_models``, ``branches``). ``schedules`` and
    ``fallback_models`` are lists; every other top-level block is an object.
    """

    web: dict
    outbox: dict
    workspace: dict
    disk: dict
    hooks: dict
    tool_guards: dict
    stop_policy: dict
    deviation: dict
    limits: dict
    spend: dict
    provider_lanes: dict
    agents: dict
    projects: dict
    locations: dict
    schedules: list
    prompt: dict
    memory: dict
    retention: dict
    policies: dict
    external_callers: dict
    sendwork: dict
    pr_events: dict
    defaults: dict
    fallback_models: list
    branches: dict


ORG_CONFIG_TOP_LEVEL_TYPES: dict[str, type] = get_type_hints(OrgConfigSchema)

# Top-level keys Org.load reads with no fallback default: a missing (or
# wrong-typed) key refuses to load instead of defaulting. The audit verb lists
# them as ``read_with_no_default``; every other classified key defaults to
# {} / [] / None.
ORG_CONFIG_NO_DEFAULT: dict[str, str] = {
    "agents": "Org.load requires a non-empty object; missing raises ConfigError",
}


def validate_org_config(data: object, path: Path | str = "org.json") -> dict:
    """Validate the top-level ``org.json`` document against the typed schema.

    Unknown top-level keys fail with ``ConfigError`` so an unclassified block or
    a typo cannot be silently ignored during the rewrite. ``None`` keeps its
    historical meaning of an absent optional block; ``agents`` stays required
    and is checked by its own non-empty-object branch in ``Org.load``.
    """
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a JSON object")
    unknown = set(data) - set(ORG_CONFIG_TOP_LEVEL_TYPES)
    if unknown:
        raise ConfigError(
            f"{path}: unknown top-level key(s): {', '.join(sorted(unknown))}"
        )
    for key, expected in ORG_CONFIG_TOP_LEVEL_TYPES.items():
        if key not in data or data[key] is None:
            continue
        if not isinstance(data[key], expected):
            if key == "agents":
                raise ConfigError(f"{path}: 'agents' must be a non-empty object")
            label = "an object" if expected is dict else "a list"
            raise ConfigError(f"{path}: '{key}' must be {label}")
    return data
