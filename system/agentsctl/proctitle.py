"""Name Copilot CLI child processes after the agent running them.

Linux derives a process name from its main thread's ``comm``
(``/proc/<pid>/comm``). Node names the Copilot main thread ``MainThread``, so
system monitors show every agent run the same way. :func:`apply` preloads a
tiny shim (``copilot_title_shim.c``) that substitutes ``Agent <name>`` from
``AGENTS_AGENT`` for ``MainThread``; the shim is compiled once into the
runtime cache and left out (the child keeps its default name) when no C
compiler is available. Linux caps ``comm`` at 15 bytes, so long agent names
are truncated in the monitor's process-name column.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import Settings

SOURCE = Path(__file__).with_name("copilot_title_shim.c")
COMM_MAX = 15
PREFIX = "Agent "

_FAILED: set[str] = set()


def comm_title(agent: str) -> str:
    """The single-line comm value for ``agent``, capped at Linux's 15 bytes."""
    return f"{PREFIX}{agent}"[:COMM_MAX]


def _compiler() -> list[str] | None:
    configured = (os.environ.get("CC") or "").strip()
    argv = shlex.split(configured) if configured else []
    if argv:
        if shutil.which(argv[0]):
            return argv
        return None
    for candidate in ("cc", "gcc"):
        found = shutil.which(candidate)
        if found:
            return [found]
    return None


def shim_path(settings: Settings) -> Path | None:
    """Build (or reuse) the preload library; None when that is not possible."""
    try:
        source = SOURCE.read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256(source).hexdigest()[:12]
    target = settings.runtime_dir / "cache" / f"copilot-title-shim-{digest}.so"
    if target.is_file():
        return target
    if digest in _FAILED:
        return None
    compiler = _compiler()
    if compiler is None:
        return None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".copilot-title-", suffix=".so", dir=target.parent)
        os.close(fd)
    except OSError:
        return None
    try:
        completed = subprocess.run(
            [*compiler, "-shared", "-fPIC", "-O2", "-o", tmp_name, str(SOURCE)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is None or completed.returncode != 0 or not Path(tmp_name).is_file():
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        _FAILED.add(digest)
        return None
    os.replace(tmp_name, target)
    return target


def apply(settings: Settings, env: dict[str, str]) -> None:
    """Prepend the preload library to ``env['LD_PRELOAD']`` in place."""
    shim = shim_path(settings)
    if shim is None:
        return
    path = str(shim)
    current = (env.get("LD_PRELOAD") or "").strip()
    if current:
        if path in current.split(":"):
            return
        env["LD_PRELOAD"] = f"{path}:{current}"
    else:
        env["LD_PRELOAD"] = path
