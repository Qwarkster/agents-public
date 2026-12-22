"""Pinned Copilot CLI version (SELF-IMPROVEMENT item 7).

The pin is a repository file so CI and selfcheck read the same value. It is a
reviewed *trailing record*, not a selector: a run launches
``AGENTS_COPILOT_BIN`` (else ``copilot`` on ``PATH``) and that npm loader
resolves its payload from the shared ``~/.cache/copilot/pkg`` cache, so a newer
cached payload wins. ``./agentsctl health`` therefore reports a newer payload as
ok and only fails when the host is *older* than the reviewed pin.

A lane may name its own ``cli_version`` (``agents.<name>.cli_version``) for a
bounded A/B trial: that lane launches an npm install of exactly that version
from the versions root while every other lane keeps the global pin. The root is
``<org home>/runtime/cli`` unless ``AGENTS_CLI_VERSIONS_DIR`` points elsewhere.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

PIN_FILE = Path(__file__).resolve().parent.parent / "config" / "copilot-version.txt"
# Stable releases only: the committed pin must never name a prerelease.
_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
# Per-lane trials may use a prerelease such as ``1.0.118-2``.
_CLI_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$")
# One token, trailing punctuation excluded, so ``1.0.118-2.`` still matches.
_VERSION_TOKEN = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?")
VERSIONS_DIR_ENV = "AGENTS_CLI_VERSIONS_DIR"
DEFAULT_VERSIONS_DIR = Path("runtime") / "cli"
# npm creates this shim for ``npm install --prefix <root>/<version> ...``.
LAUNCHER_TAIL = Path("node_modules") / ".bin" / "copilot"


def pinned_version() -> str | None:
    try:
        value = PIN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if _SEMVER.match(value) else None


def is_cli_version(value: str | None) -> bool:
    """Whether ``value`` is a stable or prerelease version we may launch."""
    return bool(_CLI_VERSION.match((value or "").strip()))


def matches_version(reported: str | None, expected: str | None) -> bool:
    """Whether a ``copilot --version`` line names ``expected`` exactly."""
    if not expected or not reported:
        return False
    return expected in _VERSION_TOKEN.findall(reported)


def matches(reported: str | None) -> bool:
    """Whether a ``copilot --version`` line names the pinned version."""
    return matches_version(reported, pinned_version())


def _triplet(value: str | None) -> tuple[int, int, int] | None:
    found = _VERSION_TOKEN.search((value or "").strip())
    if not found:
        return None
    major, minor, patch = (int(part) for part in found.group(0).split("-")[0].split("."))
    return major, minor, patch


def is_newer(reported: str | None, expected: str | None) -> bool:
    """Whether ``reported`` names a version strictly newer than ``expected``.

    The pin is a trailing record, so a newer payload is expected drift rather
    than a failure; an unparseable side is never "newer".
    """
    got, want = _triplet(reported), _triplet(expected)
    if got is None or want is None:
        return False
    return got > want


def versions_dir(home: Path, override: str | None = None) -> Path:
    """Root holding one npm prefix per version, absolute for a given ``home``."""
    raw = (override or "").strip()
    path = Path(raw).expanduser() if raw else Path(home) / DEFAULT_VERSIONS_DIR
    return path if path.is_absolute() else Path(home) / path


def versioned_launcher(home: Path, version: str, override: str | None = None) -> Path:
    """Launcher path for one installed version; existence is the caller's check."""
    return versions_dir(home, override) / version.strip() / LAUNCHER_TAIL


#: How long ``copilot --version`` may take before the probe gives up. The real
#: launcher starts a ~230 MB binary; 15 s is generous and still bounded.
PROBE_TIMEOUT = 15.0


def version_token(text: str | None) -> str | None:
    """First version token in ``text`` (``GitHub Copilot CLI 1.0.120.`` -> ``1.0.120``)."""
    if not text:
        return None
    found = _VERSION_TOKEN.findall(text)
    return found[0] if found else None


def launcher_label(launcher: str | Path) -> str | None:
    """Version of the npm install ``launcher`` belongs to, without spawning it.

    This is the CLI's *label* -- what ``copilot --binary-version`` and the
    ``session.start`` event report. It is not what executes: a launcher can
    resolve a newer payload from the shared ``~/.cache/copilot/pkg`` cache.
    """
    try:
        resolved = Path(launcher).expanduser().resolve()
    except OSError:
        return None
    for parent in list(resolved.parents)[:4]:
        for candidate in (
            parent / "package.json",
            parent / "node_modules" / "@github" / "copilot" / "package.json",
        ):
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") == "@github/copilot":
                version = data.get("version")
                if isinstance(version, str) and _VERSION_TOKEN.match(version):
                    return version
                return None
    return None


def effective_version(launcher: str | Path, timeout: float = PROBE_TIMEOUT) -> str | None:
    """Payload version ``launcher --version`` reports, or None when unresolvable.

    ``--version`` prints the build that actually runs; ``--binary-version`` prints
    the install label. Comparing the former against the pin is the invariant.
    """
    completed = subprocess.run(
        [str(launcher), "--version"], capture_output=True, text=True, timeout=timeout
    )
    if completed.returncode != 0:
        return None
    return version_token((completed.stdout or "") + (completed.stderr or ""))


def cli_identity(launcher: str | Path, timeout: float = PROBE_TIMEOUT) -> dict:
    """Per-run record of what a launcher runs. Never raises.

    ``effective`` is the payload version that decides behaviour and ``label`` is
    the install version the CLI reports at ``session.start``. Recording both lets
    an audit tell a 1.0.120 run from a 1.0.119 label without re-probing history.
    """
    identity = {"launcher": str(launcher), "effective": None, "label": launcher_label(launcher)}
    try:
        identity["effective"] = effective_version(launcher, timeout)
    except Exception as exc:  # timeout, spawn failure, permission error
        identity["error"] = type(exc).__name__
    return identity
