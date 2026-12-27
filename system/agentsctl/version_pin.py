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
import shutil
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
#: Installs kept on disk beyond the pinned current version (one-step rollback
#: plus headroom). Overridden by ``retention.cli_versions.keep_previous`` in
#: org.json or ``AGENTS_CLI_KEEP_PREVIOUS``; 0 keeps only pinned/agent pinned.
DEFAULT_KEEP_PREVIOUS = 3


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


def version_sort_key(version: str) -> tuple:
    """Sort key following semver precedence (prereleases sort below releases).

    Unparseable names sort lowest; callers normally filter with
    :func:`is_cli_version` first.
    """
    text = (version or "").strip()
    core, _, prerelease = text.partition("-")
    parts = core.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return (-1, -1, -1, 0, ())
    major, minor, patch = (int(part) for part in parts)
    if not prerelease:
        return (major, minor, patch, 1, ())
    pre_key = tuple(
        (0, int(chunk)) if chunk.isdigit() else (1, chunk)
        for chunk in prerelease.split(".")
    )
    return (major, minor, patch, 0, pre_key)


def installed_versions(root: Path) -> list[str]:
    """Version directories under ``root``, newest first."""
    root = Path(root)
    if not root.is_dir():
        return []
    names = [
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and is_cli_version(entry.name)
    ]
    return sorted(names, key=version_sort_key, reverse=True)


def _tree_size(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    except OSError:
        pass
    return 0


def prune_versions(
    root: Path,
    *,
    pinned: str | None = None,
    keep_previous: int = DEFAULT_KEEP_PREVIOUS,
    agent_pins: dict[str, str] | None = None,
    dry_run: bool = False,
) -> dict:
    """Bound ``<versions root>`` to the pinned version plus the last N installs.

    Selection is by version order, not directory mtime: the pinned current
    version is always kept, the ``keep_previous`` newest remaining installs are
    kept, and every version named by an agent's ``cli_version`` is kept as well
    (warned when it falls outside the window). Only directories named like a
    CLI version are candidates, so stray files under the root are untouched.
    """
    root = Path(root)
    keep_previous = max(0, int(keep_previous))
    installed = installed_versions(root)
    pin = (pinned or "").strip() or None
    if pin and not is_cli_version(pin):
        pin = None
    pins: dict[str, list[str]] = {}
    for agent, raw in sorted((agent_pins or {}).items()):
        value = str(raw or "").strip()
        if value and is_cli_version(value):
            pins.setdefault(value, []).append(str(agent))

    others = [version for version in installed if version != pin]
    window = others[:keep_previous]
    keep = set(window)
    if pin:
        keep.add(pin)
    keep.update(version for version in pins if version in installed)

    warnings: list[str] = []
    for version in sorted(pins, key=version_sort_key):
        if version in installed and version not in window and version != pin:
            warnings.append(
                f"agent pin {version} ({', '.join(pins[version])}) kept outside"
                f" the current+{keep_previous} window"
            )

    report = {
        "root": str(root),
        "dry_run": dry_run,
        "pinned": pin,
        "keep_previous": keep_previous,
        "kept": [version for version in installed if version in keep],
        "removed": [],
        "would_remove": [],
        "freed_bytes": 0,
        "would_free_bytes": 0,
        "agent_pins": pins,
        "warnings": warnings,
        "errors": [],
    }
    for version in installed:
        if version in keep:
            continue
        path = root / version
        size = _tree_size(path)
        report["would_remove"].append(version)
        report["would_free_bytes"] += size
        if dry_run:
            continue
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                shutil.rmtree(path)
        except OSError as exc:
            report["errors"].append(f"{path}: {exc}")
            continue
        report["removed"].append(version)
        report["freed_bytes"] += size
    return report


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
