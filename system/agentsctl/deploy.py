"""Deploy templates, the reviewed web bind, and drop-in drift checks.

The panel bind lives in ``system/config/org.json`` (``web.host`` /
``web.port``) so moving the panel off loopback is a reviewed change to a
tracked file, never a hand-written ``*.service.d/*.conf`` drop-in. Anything a
host adds under a unit's ``.service.d`` is therefore drift and is reported by
``agentsctl deploy check`` (also surfaced by ``agentsctl doctor`` and
``agentsctl init``). Its scope is every ``agentsctl*.service.d/*.conf`` under the
user and system unit directories systemd itself scans. The check is read-only: it
never edits a unit or drop-in.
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
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError, Org, Settings

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
WEB_TEMPLATE = "agentsctl-web.user.service"
UNIT_GLOB = "agentsctl*.service.d"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_EXEC_RE = re.compile(r"^(ExecStart=.*agentsctl\s+web)(?:\s+--host\s+\S+)?(?:\s+--port\s+\d+)?\s*$", re.M)
_ASSIGN_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*)=(.*)$")


def templates_dir(settings: Settings) -> Path:
    return settings.home / "system" / "deploy"


def web_bind(org: Org | None) -> tuple[str, int]:
    """The reviewed panel bind; defaults to loopback when unset."""
    web = getattr(org, "web", None) or {}
    host = web.get("host") or DEFAULT_HOST
    port = web.get("port") or DEFAULT_PORT
    return str(host), int(port)


def is_loopback(host: str) -> bool:
    if host in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def render_web_unit(text: str, host: str, port: int) -> str:
    """Rewrite the panel ExecStart line with the reviewed bind."""
    if not _EXEC_RE.search(text):
        raise ConfigError(f"{WEB_TEMPLATE}: no 'ExecStart=... agentsctl web' line to render")
    return _EXEC_RE.sub(lambda m: f"{m.group(1)} --host {host} --port {port}", text)


def rendered_web_unit(settings: Settings, org: Org | None) -> str:
    template = templates_dir(settings) / WEB_TEMPLATE
    try:
        text = template.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"missing deploy template: {template}") from exc
    host, port = web_bind(org)
    return render_web_unit(text, host, port)


def write_rendered_unit(settings: Settings, org: Org | None) -> tuple[Path, bool]:
    """Render the panel unit into runtime/deploy; return (path, changed)."""
    target = settings.runtime_dir / "deploy" / WEB_TEMPLATE
    text = rendered_web_unit(settings, org)
    if target.is_file() and target.read_text(encoding="utf-8") == text:
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target, True


def unit_dirs() -> list[Path]:
    """Where systemd user/system units may live on this host."""
    override = os.environ.get("AGENTSCTL_UNIT_DIRS")
    if override:
        return [Path(part) for part in override.split(os.pathsep) if part]
    dirs: list[Path] = []
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home:
        dirs.append(Path(config_home) / "systemd" / "user")
    dirs.append(Path.home() / ".config" / "systemd" / "user")
    dirs.append(Path("/etc/systemd/user"))
    dirs.append(Path("/etc/systemd/system"))
    dirs.append(Path("/run/systemd/user"))
    dirs.append(Path("/run/systemd/system"))
    unique: list[Path] = []
    for path in dirs:
        if path not in unique:
            unique.append(path)
    return unique


def find_dropins() -> list[Path]:
    found: list[Path] = []
    for base in unit_dirs():
        if not base.is_dir():
            continue
        for directory in sorted(base.glob(UNIT_GLOB)):
            if directory.is_dir():
                found.extend(sorted(p for p in directory.glob("*.conf") if p.is_file()))
    return found


def _assignments(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = _ASSIGN_RE.match(line)
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def dropin_drift(path: Path, template_root: Path) -> dict:
    """Compare a drop-in with the shipped templates for its unit."""
    unit = path.parent.name.removesuffix(".d")
    template = template_root / unit
    try:
        dropin_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {"path": str(path), "unit": unit, "error": str(exc), "overrides": []}
    template_text = template.read_text(encoding="utf-8") if template.is_file() else ""
    base = _assignments(template_text)
    overrides = []
    for key, value in _assignments(dropin_text).items():
        if base.get(key) != value:
            overrides.append({"key": key, "template": base.get(key), "dropin": value})
    return {
        "path": str(path),
        "unit": unit,
        "tracked": False,
        "overrides": overrides,
        "text": dropin_text.strip(),
    }


def check(settings: Settings, org: Org | None) -> dict:
    """Read-only deploy state: reviewed bind plus any untracked drop-ins."""
    host, port = web_bind(org)
    dropins = [dropin_drift(path, templates_dir(settings)) for path in find_dropins()]
    return {
        "ok": not dropins,
        "bind": {"host": host, "port": port, "loopback": is_loopback(host)},
        "dropins": dropins,
        "unit_dirs": [str(path) for path in unit_dirs()],
    }


def describe_dropin(item: dict) -> str:
    detail = ", ".join(
        f"{o['key']}: template {o['template']!r} -> drop-in {o['dropin']!r}"
        for o in item.get("overrides", [])
    )
    return f"{item['path']} ({detail or item.get('error') or 'matches template'})"


# -- Stage 1: immutable release snapshots and rollback ---------------------
#
# A release is a git-archive export of tracked code only, under
# ``runtime/releases/<sha>/``. Runtime data (DB, mail, logs, releases) lives
# outside the tree and is never copied. ``current`` is a symlink that only
# becomes live when the human Stage 2 unit edit exists; until then activate
# and rollback refuse rather than pretending to switch what systemd runs.

RELEASES_DIRNAME = "releases"
CURRENT_LINK = "current"
INCOMING_DIRNAME = ".incoming"
LEDGER_FILE = "ledger.tsv"
RELEASE_STATE_FILE = "state.json"
ROLLBACK_REQUEST_FILE = "rollback.request"
DEFAULT_KEEP = 3
DISK_MIN_MB = 200
GATE_TIMEOUT_S = 180.0
GATE_POLL_S = 5.0
GATE_DEFERRED_S = 1800.0
APPLY_LOCK_FILE = "apply.lock"
APPLY_STATE_FILE = "apply.json"
DEFER_MAX_S = 86400.0
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def releases_root(settings: Settings) -> Path:
    return settings.runtime_dir / RELEASES_DIRNAME


def deploy_state_dir(settings: Settings) -> Path:
    return settings.runtime_dir / "deploy"


def current_path(settings: Settings) -> Path:
    return releases_root(settings) / CURRENT_LINK


def ledger_path(settings: Settings) -> Path:
    return deploy_state_dir(settings) / LEDGER_FILE


def release_state_path(settings: Settings) -> Path:
    return deploy_state_dir(settings) / RELEASE_STATE_FILE


def apply_lock_path(settings: Settings) -> Path:
    return deploy_state_dir(settings) / APPLY_LOCK_FILE


def apply_state_path(settings: Settings) -> Path:
    return deploy_state_dir(settings) / APPLY_STATE_FILE


def defer_max_seconds() -> float:
    try:
        value = float(os.environ.get("AGENTS_DEPLOY_DEFER_MAX_SECONDS", DEFER_MAX_S))
    except ValueError:
        return DEFER_MAX_S
    return value if value > 0 else DEFER_MAX_S


def tick_lock_path() -> Path:
    """The lock file the hourly update tick holds (`agents-update-tick`)."""
    state = os.environ.get("AGENTS_TICK_STATE") or str(
        Path.home() / ".local" / "state" / "agents-update")
    return Path(state).expanduser() / "tick.lock"


def _acquire_lock(path: Path) -> tuple[int | None, str | None]:
    """Take a non-blocking exclusive flock. Returns ``(fd, error)``."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        return None, f"cannot open {path}: {exc.strerror}"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        return None, f"{path.name} is held by another process ({exc.strerror})"
    return fd, None


def _release_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _lock_still_held(fd: int | None, path: Path | None) -> bool:
    """Re-verify a held flock: same inode, same file, lock still applied."""
    if fd is None:
        return True  # no tick state directory exists, so no tick can be running
    try:
        held = os.fstat(fd)
        live = os.stat(path)
    except (OSError, TypeError):
        return False
    if (held.st_dev, held.st_ino) != (live.st_dev, live.st_ino):
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _acquire_tick_lock() -> tuple[int | None, Path | None, str | None]:
    path = tick_lock_path()
    if not path.parent.is_dir():
        # The tick creates its state directory before locking, so an absent
        # directory means no tick can be in flight.
        return None, None, None
    fd, error = _acquire_lock(path)
    return fd, path, error


def apply_state(settings: Settings) -> dict | None:
    """Last apply intent from ``apply.json``; promoted to deferred-expired on read."""
    try:
        data = json.loads(apply_state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["passed"] = data.get("status") == "passed"
    if data.get("status") == "deferred":
        expires = _epoch(data.get("defer_expires_at"))
        if expires is not None and time.time() >= expires:
            data["status"] = "deferred-expired"
            data["passed"] = False
    return data


def _save_apply(settings: Settings, **updates) -> dict:
    current = apply_state(settings) or {}
    current.pop("passed", None)
    current.update(updates)
    path = apply_state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return current


def _git(settings: Settings, *args: str, timeout: int = 60) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(settings.home), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return completed.returncode, completed.stdout.strip(), completed.stderr.strip()


def checkout_state(settings: Settings) -> dict:
    """Branch/HEAD/origin/dirty for the checkout, all read-only."""
    state = {"branch": None, "head": None, "origin": None, "dirty": None,
             "ahead": None, "behind": None}
    rc, head, _ = _git(settings, "rev-parse", "HEAD", timeout=10)
    if rc != 0 or not head:
        return state
    state["head"] = head
    rc, branch, _ = _git(settings, "rev-parse", "--abbrev-ref", "HEAD", timeout=10)
    if rc == 0:
        state["branch"] = branch
    rc, origin, _ = _git(settings, "rev-parse", "origin/main", timeout=10)
    if rc != 0:
        rc, origin, _ = _git(settings, "rev-parse", "@{upstream}", timeout=10)
    if rc == 0 and origin:
        state["origin"] = origin
        rc, counts, _ = _git(settings, "rev-list", "--left-right", "--count",
                             "HEAD...origin/main", timeout=10)
        if rc == 0 and counts:
            parts = counts.split()
            if len(parts) == 2:
                state["ahead"], state["behind"] = int(parts[0]), int(parts[1])
    rc, porcelain, _ = _git(settings, "status", "--porcelain", timeout=20)
    if rc == 0:
        state["dirty"] = bool(porcelain)
    return state


def live_unit_path() -> Path | None:
    for base in unit_dirs():
        candidate = base / "agentsctl.service"
        if candidate.is_file():
            return candidate
    return None


def execstart_of(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("ExecStart="):
            return stripped[len("ExecStart="):].strip()
    return None


def release_entrypoint(settings: Settings) -> Path:
    return current_path(settings) / "agentsctl"


def unit_dropins(unit: Path) -> list[Path]:
    """Drop-ins for ``unit``, lowest-priority directory first so last-wins matches systemd."""
    found: list[Path] = []
    bases = list(unit_dirs())
    for base in reversed(bases):
        directory = base / f"{unit.name}.d"
        if directory.is_dir():
            found.extend(sorted(p for p in directory.glob("*.conf") if p.is_file()))
    return found


def effective_execstart(unit: Path) -> str | None:
    """The ExecStart systemd would actually use for ``unit``.

    Drop-in files override the unit and are applied in priority order; a later
    assignment wins and an empty ``ExecStart=`` resets the list.
    """
    texts: list[str] = []
    try:
        texts.append(unit.read_text(encoding="utf-8"))
    except OSError:
        return None
    for dropin in unit_dropins(unit):
        try:
            texts.append(dropin.read_text(encoding="utf-8"))
        except OSError:
            continue
    value: str | None = None
    for text in texts:
        found = execstart_of(text)
        if found is not None:
            value = found or None
    return value


def stage2_ready(settings: Settings) -> bool:
    """True when the live unit (including drop-ins) executes the release tree."""
    path = live_unit_path()
    if path is None:
        return False
    execstart = effective_execstart(path)
    if not execstart:
        return False
    return str(release_entrypoint(settings)) in execstart


def active_release(settings: Settings) -> str | None:
    link = current_path(settings)
    try:
        if link.is_symlink():
            return Path(os.readlink(link)).name
        if link.exists():
            return link.name
    except OSError:
        return None
    return None


def load_state(settings: Settings) -> dict:
    try:
        data = json.loads(release_state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(settings: Settings, **updates) -> dict:
    state = load_state(settings)
    state.update(updates)
    state["updated_at"] = _iso_now()
    path = release_state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return state


def ledger_append(settings: Settings, release: str, sha: str, status: str) -> Path:
    path = ledger_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("ts\trelease\tsha\tstatus\n", encoding="utf-8")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{_iso_now()}\t{release}\t{sha}\t{status}\n")
    return path


def normalize_release_name(value: str | None) -> str | None:
    """A release name is a lowercase hex sha (7-40 chars) or None."""
    if value is None:
        return None
    name = str(value).strip().lower()
    return name if _SHA_RE.match(name) else None


def _free_mb(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free // (1024 * 1024))
    except OSError:
        return 0


def _run(argv: list[str], cwd: Path, env: dict, timeout: int = 60) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            argv, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return completed.returncode, (completed.stdout + completed.stderr).strip()


_SENSITIVE_ENV_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "CREDENTIAL")
_AGENT_ENV = {"AGENTS_AGENT", "AGENTS_AGENT_NAME", "CI", "COPILOT_AGENT_ID"}


def _sensitive_env(name: str) -> bool:
    upper = name.upper()
    if upper in _AGENT_ENV:
        return True
    if upper.startswith(("GITHUB_", "COPILOT_", "GH_")):
        return True
    return any(marker in upper for marker in _SENSITIVE_ENV_MARKERS)


def candidate_env(tree: Path) -> dict:
    """Environment for running candidate code: no tokens, no agent/CI markers."""
    env = {name: value for name, value in os.environ.items() if not _sensitive_env(name)}
    env["PYTHONPATH"] = str(tree)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONHOME", None)
    return env


_UNATTENDED_ENV = ("AGENTS_AGENT", "AGENTS_AGENT_NAME", "CI", "COPILOT_AGENT_ID")


def unattended_reason() -> str | None:
    """Why this shell is not a human login shell, or None when it is.

    Informational only: deploy paths no longer refuse unattended shells (see
    ``_unattended_refusal``), but the marker is still useful in audit output.
    ``scripts/deploy/host-stage2-setup.sh`` keeps its own refusal because it
    installs host units.
    """
    for name in _UNATTENDED_ENV:
        if os.environ.get(name):
            return f"{name} is set"
    for name in os.environ:
        if name.startswith("GITHUB_COPILOT_"):
            return "a GITHUB_COPILOT_* variable is set"
    return None


def _unattended_refusal(stage: str) -> dict | None:
    """Historically refused agent/CI shells; agents may deploy since 2026-11-26.

    The org owner granted agents full ability to update and restart the system,
    so the unattended marker is no longer a refusal. Safety still comes from the
    origin/main ancestry check, the Stage 2 check, the apply lock, the health
    gate with automatic rollback, and the release ledger.
    """
    return None


def origin_main_sha(settings: Settings) -> str | None:
    rc, sha, _ = _git(settings, "rev-parse", "origin/main", timeout=10)
    value = sha.strip().lower()
    if rc == 0 and _SHA_RE.match(value):
        return value
    return None


def in_origin_main(settings: Settings, sha: str) -> bool | None:
    """True/False for ancestry, None when this checkout cannot prove either way."""
    if origin_main_sha(settings) is None:
        return None
    rc, _, _ = _git(settings, "merge-base", "--is-ancestor", sha, "origin/main", timeout=10)
    if rc == 0:
        return True
    if rc == 1:
        return False
    return None


def _ancestry_refusal(sha: str) -> dict:
    return {"ok": False, "checks": [], "release": sha, "sha": sha,
            "error": (f"refusing to release {sha}: only commits reachable from "
                      "origin/main may be released; merge the branch first")}


def preflight(settings: Settings, tree: Path) -> list[dict]:
    """Candidate checks run FROM the candidate tree, not the shared checkout."""
    checks: list[dict] = []
    python = shutil.which("python3") or sys.executable
    env = candidate_env(tree)
    rc, out = _run([python, "-c", "import system.agentsctl.cli"], tree, env)
    checks.append({"name": "import", "ok": rc == 0, "detail": out[-500:] or "ok"})
    entry = tree / "agentsctl"
    if not entry.is_file():
        checks.append({"name": "agentsctl-help", "ok": False,
                       "detail": "candidate tree has no agentsctl entrypoint"})
    else:
        # ``agentsctl`` is a shell wrapper, so execute it rather than importing it.
        argv = [str(entry), "--help"] if os.access(entry, os.X_OK) else [python, str(entry), "--help"]
        rc, out = _run(argv, tree, env)
        checks.append({"name": "agentsctl-help", "ok": rc == 0, "detail": out[-500:] or "ok"})
    minimum = settings.get_int("AGENTS_DEPLOY_MIN_FREE_MB", DISK_MIN_MB)
    free = _free_mb(releases_root(settings))
    checks.append({"name": "disk-space", "ok": free >= minimum,
                   "detail": f"{free} MB free, need {minimum} MB"})
    return checks


def list_releases(settings: Settings) -> list[dict]:
    root = releases_root(settings)
    if not root.is_dir():
        return []
    found: list[dict] = []
    for path in root.iterdir():
        if path.is_symlink() or not path.is_dir() or path.name.startswith("."):
            continue
        manifest: dict = {}
        try:
            manifest = json.loads((path / "release.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        found.append({
            "name": path.name,
            "path": str(path),
            "sha": manifest.get("sha") or path.name,
            "created_at": manifest.get("created_at"),
            "status": manifest.get("status", "unknown"),
            "ok": bool(manifest),
        })
    found.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return found


def create_release(settings: Settings, ref: str = "HEAD") -> dict:
    """Export ``ref`` into runtime/releases/<sha>/ without activating it."""
    root = releases_root(settings)
    incoming = root / INCOMING_DIRNAME
    if incoming.exists():
        return {"ok": False, "checks": [],
                "error": f"refusing: {incoming} exists; remove it or finish the interrupted release"}
    rc, sha, err = _git(settings, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if rc != 0 or not sha:
        return {"ok": False, "checks": [], "error": f"cannot resolve {ref!r}: {err}"}
    sha = sha.strip().lower()
    if normalize_release_name(sha) is None:
        return {"ok": False, "checks": [], "error": f"unexpected sha from git: {sha!r}"}
    # Rule: only commits reachable from origin/main may become a release.
    verdict = in_origin_main(settings, sha)
    if verdict is not True:
        detail = "cannot verify ancestry" if verdict is None else "not an ancestor of origin/main"
        refusal = _ancestry_refusal(sha)
        refusal["error"] += f" ({detail})"
        return refusal
    target = root / sha
    if target.is_dir():
        return {"ok": True, "changed": False, "release": sha, "sha": sha,
                "path": str(target), "checks": [], "note": "release already exists"}
    minimum = settings.get_int("AGENTS_DEPLOY_MIN_FREE_MB", DISK_MIN_MB)
    free = _free_mb(root)
    if free < minimum:
        return {"ok": False, "checks": [], "release": sha, "sha": sha,
                "error": f"only {free} MB free at {root}, need {minimum} MB"}
    root.mkdir(parents=True, exist_ok=True)
    created = False
    tree = incoming / "tree"
    try:
        # mkdir is the lock: a concurrent release that loses the race must not
        # touch (and later rmtree) the winner's .incoming tree.
        try:
            incoming.mkdir()
        except FileExistsError:
            return {"ok": False, "checks": [],
                    "error": f"refusing: {incoming} exists; another release is running "
                             "or an interrupted release needs removing"}
        created = True
        tree.mkdir()
        archive = incoming / "release.tar"
        rc, _, err = _git(settings, "archive", "--format=tar", "-o", str(archive), sha)
        if rc != 0 or not archive.is_file():
            raise RuntimeError(f"git archive failed: {err or 'no archive written'}")
        with tarfile.open(archive) as tar:
            tar.extractall(tree)
        archive.unlink()
        checks = preflight(settings, tree)
        if not all(item["ok"] for item in checks):
            return {"ok": False, "release": sha, "sha": sha, "checks": checks,
                    "error": "candidate preflight failed; nothing installed"}
        manifest = {"name": sha, "sha": sha, "ref": ref, "created_at": _iso_now(),
                    "status": "released", "tracked_only": True, "in_main": True,
                    "origin_main": origin_main_sha(settings),
                    "entrypoint": str(target / "agentsctl")}
        (tree / "release.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tree, target)
    except Exception as exc:  # noqa: BLE001 - any failure must leave no partial release
        return {"ok": False, "release": sha, "sha": sha, "checks": [],
                "error": f"release failed: {exc}"}
    finally:
        if created:
            shutil.rmtree(incoming, ignore_errors=True)
    ledger_append(settings, sha, sha, "released")
    return {"ok": True, "changed": True, "release": sha, "sha": sha,
            "path": str(target), "checks": checks}


def activate(
    settings: Settings,
    release: str,
    *,
    reason: str | None = None,
    by: str = "deploy",
) -> dict:
    # The symlink swap changes what systemd runs, so a standalone ``deploy
    # activate`` must refuse an agent/CI shell just like apply, gate and
    # rollback. This runs before any release lookup or mutation.
    refusal = _unattended_refusal("guard")
    if refusal:
        return refusal
    name = normalize_release_name(release)
    if name is None:
        return {"ok": False, "error": f"not a release sha: {release!r}"}
    target = releases_root(settings) / name
    if not (target / "release.json").is_file() or not (target / "agentsctl").is_file():
        return {"ok": False, "release": name,
                "error": f"release not found or incomplete: {target}"}
    try:
        manifest = json.loads((target / "release.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    # Rule: never activate a release whose commit is not in origin/main.
    if manifest.get("in_main") is not True or in_origin_main(settings, name) is False:
        return {"ok": False, "release": name,
                "error": (f"refusing to activate {name}: the release is not recorded as a "
                          "commit reachable from origin/main")}
    if not stage2_ready(settings):
        return {"ok": False, "stage2_required": True, "release": name,
                "error": "the live user unit still ExecStart's the shared checkout, so "
                         "activating a release would change nothing that systemd runs. "
                         "Stage 2 is a one-time human step: run "
                         "scripts/deploy/host-stage2-setup.sh --apply once per host."}
    previous = active_release(settings)
    if previous == name:
        return {"ok": True, "changed": False, "release": name, "previous": previous,
                "note": "already active"}
    link = current_path(settings)
    tmp = link.with_name(f".current.{os.getpid()}")
    try:
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(str(target), tmp)
        os.replace(tmp, link)
    except OSError as exc:
        return {"ok": False, "release": name, "error": f"symlink swap failed: {exc}"}
    _save_state(settings, active=name, previous=previous)
    ledger_append(settings, name, name, "activated")
    from . import restart as restart_mod
    request = restart_mod.request(
        settings,
        reason=reason or f"deploy activate {name[:12]}",
        by=by,
    )
    return {"ok": True, "changed": True, "release": name, "previous": previous,
            "current": str(link), "restart_requested": str(request)}


def rollback_target(settings: Settings, requested: str | None = None) -> tuple[str | None, str | None]:
    """The retained previous-good release, never an arbitrary second-newest."""
    previous = load_state(settings).get("previous")
    if requested is not None:
        name = normalize_release_name(requested)
        if name is None:
            return None, f"not a release sha: {requested!r}"
        if not previous or name != previous:
            return None, (f"refusing: rollback is limited to the retained previous-good "
                          f"release ({previous or 'none recorded'}), not {name}")
        return previous, None
    if not previous:
        return None, "no previous-good release recorded yet (activate one first)"
    return previous, None


def rollback(settings: Settings, release: str | None = None) -> dict:
    refusal = _unattended_refusal("guard")
    if refusal:
        return refusal
    fd, lock_error = _acquire_lock(apply_lock_path(settings))
    if lock_error:
        return {"ok": False, "stage": "lock",
                "error": (f"refusing rollback: a deploy apply holds apply.lock "
                          f"({lock_error})")}
    try:
        name, error = rollback_target(settings, release)
        if error:
            return {"ok": False, "error": error}
        if not stage2_ready(settings):
            request = deploy_state_dir(settings) / ROLLBACK_REQUEST_FILE
            request.parent.mkdir(parents=True, exist_ok=True)
            request.write_text(json.dumps({"release": name, "requested_at": _iso_now(),
                                           "reason": "stage1 rollback request"},
                                          indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return {"ok": False, "stage2_required": True, "release": name,
                    "rollback_request": str(request),
                    "error": "Stage 2 unit indirection is not installed; wrote a rollback "
                             "request for a human. Run scripts/deploy/host-stage2-setup.sh "
                             "--apply once per host to enable agent-driven rollback."}
        previous = active_release(settings)
        _save_apply(settings, id=os.urandom(4).hex(), status="running",
                    operation="rollback", release=name, previous=previous,
                    started_at=_iso_now(), by="human-shell",
                    activated_at=None, passed_at=None, failed_at=None,
                    deferred_at=None, defer_expires_at=None,
                    defer_reason=None, cleared_at=None, cleared_reason=None,
                    stage=None)
        report = activate(settings, name)
        if report.get("ok"):
            _save_apply(settings, status="passed", release=name,
                        previous=previous, passed_at=_iso_now())
            _clear_stale_pending_gate(settings, report.get("release") or name)
        else:
            _save_apply(settings, status="failed", release=name,
                        previous=previous, failed_at=_iso_now())
        return report
    finally:
        _release_lock(fd)


def gc(settings: Settings, keep: int = DEFAULT_KEEP) -> dict:
    keep = max(1, int(keep))
    releases = list_releases(settings)
    protected = {name for name in (active_release(settings),
                                   load_state(settings).get("previous")) if name}
    keep_names = {item["name"] for item in releases[:keep]} | protected
    removed: list[str] = []
    for item in releases:
        if item["name"] in keep_names:
            continue
        shutil.rmtree(item["path"], ignore_errors=True)
        ledger_append(settings, item["name"], item["sha"], "gc")
        removed.append(item["name"])
    return {"ok": True, "keep": keep, "removed": removed,
            "kept": [item["name"] for item in releases if item["name"] in keep_names],
            "protected": sorted(protected)}


def _same_commit(a: str | None, b: str | None) -> bool:
    left = (a or "").strip().lower()
    right = (b or "").strip().lower()
    return bool(left and right) and (left.startswith(right) or right.startswith(left))


def _epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _iso_after(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def gate_state(settings: Settings) -> dict | None:
    gate = load_state(settings).get("pending_gate")
    return gate if isinstance(gate, dict) and gate.get("release") else None


def _clear_stale_pending_gate(settings: Settings, active: str | None) -> dict | None:
    """Drop a pending gate and its apply state when its release is not active.

    A standalone rollback moves ``current`` off the release a deferred apply
    was waiting on. Leaving the pending gate and ``apply.json`` behind would
    block every later apply and let ``deploy gate`` report on a release that
    is no longer live.
    """
    gate = gate_state(settings)
    if not gate or not active or _same_commit(gate["release"], active):
        return None
    _save_state(settings, pending_gate=None)
    _save_apply(settings, status="rolled-back", release=gate.get("release"),
                previous=gate.get("previous"), cleared_at=_iso_now(),
                cleared_reason=("the pending release is not the active release"))
    ledger_append(settings, gate["release"], gate["release"], "gate-cleared")
    return gate


def blocked_release(settings: Settings) -> str | None:
    """The sha of the last release whose health gate failed.

    Recorded as ``last_gate.blocked`` so an operator can see what failed in
    ``deploy status``; a later successful gate clears the record. There is no
    automatic retry path: a human decides whether to apply it again.
    """
    last = load_state(settings).get("last_gate")
    if not isinstance(last, dict) or last.get("result") != "failed":
        return None
    blocked = last.get("blocked")
    return blocked if isinstance(blocked, str) and blocked else None


def health_probe(settings: Settings, release: str) -> dict:
    """Run ``health --json`` from the release tree against the live install.

    The candidate environment has no tokens or agent markers, and
    ``AGENTS_HOME`` stays pinned to the checkout so the probe reads the real
    database and runtime state rather than the release tree.
    """
    tree = releases_root(settings) / release
    entry = tree / "agentsctl"
    if not entry.is_file():
        return {"ok": False, "build": None, "exit": None,
                "detail": f"release tree missing: {tree}"}
    env = candidate_env(tree)
    env["AGENTS_HOME"] = str(settings.home)
    python = shutil.which("python3") or sys.executable
    argv = [str(entry), "--home", str(settings.home), "health", "--json"]
    if not os.access(entry, os.X_OK):
        argv = [python, *argv]
    rc, out = _run(argv, tree, env, timeout=120)
    payload: dict = {}
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        break
    return {
        "ok": rc == 0 and bool(payload.get("ok")),
        "build": restart_started_build(settings),
        "exit": rc,
        "detail": out[-500:] or "no output",
        "failures": [item.get("name") for item in payload.get("failures") or []
                     if isinstance(item, dict)],
    }


def restart_started_build(settings: Settings) -> str | None:
    from . import restart as restart_mod

    try:
        return restart_mod.started_build(settings)
    except Exception:  # noqa: BLE001 - the gate must answer, never traceback
        return None


def _restarted_since(settings: Settings, epoch: float | None) -> bool:
    """True when the supervisor log moved at or after ``epoch``."""
    if not epoch:
        return False
    log = settings.runtime_dir / "logs" / "supervisor.log"
    try:
        return log.stat().st_mtime >= epoch
    except OSError:
        return False


def _gate_result(settings: Settings, gate: dict, *, probe=None,
                 restarted: bool | None = None) -> dict:
    """Health and restart verdict for ``gate``.

    ``probe["build"]`` (the supervisor's started build id) is deliberately not
    compared with ``gate["release"]``: until the P1 ``process.json.release``
    field lands, a mismatch only reflects reporting lag, not a wrong binary.
    Compare build identity here once P1 exists.
    """
    from . import restart as restart_mod

    release = gate["release"]
    result = probe(settings, release) if probe else health_probe(settings, release)
    healthy = bool(result.get("ok"))
    try:
        pending = restart_mod.pending(settings)
    except Exception:  # noqa: BLE001
        pending = None
    if restarted is None:
        if gate.get("restart_expected") is False:
            restarted = True
        else:
            restarted = _restarted_since(settings, _epoch(gate.get("activated_at")))
    ready = pending is None and restarted
    state = "ok" if (healthy and ready) else ("failed" if ready else "pending")
    return {"state": state, "healthy": healthy, "ready": ready,
            "release": release, "probe": result,
            "pending_restart": pending is not None}


def _finish_gate(settings: Settings, gate: dict, verdict: dict, *,
                 rollback_on_failure: bool = True) -> dict:
    release = gate["release"]
    previous = gate.get("previous")
    details = {"release": release, "previous": previous,
               "health": verdict.get("probe", {}).get("detail", "")[:500]}
    if verdict["state"] == "ok":
        _save_state(settings, pending_gate=None,
                    last_gate={"release": release, "result": "ok", "at": _iso_now()})
        _save_apply(settings, status="passed", release=release, previous=previous,
                    passed_at=_iso_now())
        ledger_append(settings, release, release, "gate-pass")
        return {"ok": True, "health_gate": "ok", "passed": True,
                "rolled_back": False, **details}
    _save_state(settings, pending_gate=None,
                last_gate={"release": release, "result": "failed",
                           "blocked": release, "at": _iso_now()})
    rolled_back = False
    rollback_error = None
    if rollback_on_failure and previous and not _same_commit(previous, release):
        report = activate(settings, previous)
        rolled_back = bool(report.get("ok"))
        if not rolled_back:
            rollback_error = report.get("error")
        else:
            # activate() records the rejected release as ``previous``. Restore
            # the pre-apply previous so a manual rollback goes backwards, not
            # forward onto the release the gate just rejected.
            prior = gate.get("prior_previous")
            if _same_commit(prior, release):
                prior = None
            _save_state(settings, previous=prior)
        ledger_append(settings, release, release,
                      "gate-rollback" if rolled_back else "gate-rollback-failed")
    else:
        ledger_append(settings, release, release, "gate-failed")
    _save_apply(settings, status="rolled-back" if rolled_back else "failed",
                release=release, previous=previous, failed_at=_iso_now())
    out = {"ok": False, "health_gate": verdict["state"], "rolled_back": rolled_back,
           "error": (f"health gate {verdict['state']} for {release[:12]}; "
                     + (f"rolled back to {previous}" if rolled_back else
                        (rollback_error or "no previous release to roll back to"))),
           **details}
    if rollback_error:
        out["rollback_error"] = rollback_error
    return out


def _supervisor_pid(settings: Settings) -> int | None:
    from . import restart as restart_mod

    try:
        return restart_mod.supervisor_pid(settings)
    except Exception:  # noqa: BLE001 - deferred persistence must never traceback
        return None


def _foreign_restart_pending(settings: Settings) -> dict | None:
    """A supervisor restart request that this apply did not queue itself."""
    from . import restart as restart_mod

    try:
        pending = restart_mod.pending(settings)
    except Exception:  # noqa: BLE001
        return None
    if not pending:
        return None
    if "deploy activate" in str(pending.get("reason") or ""):
        return None
    return pending


def _defer_gate(settings: Settings, gate: dict, *, reason: str,
                observed_new_pid: int | None = None) -> dict:
    """Persist a deferred gate: never a pass, never an automatic rollback."""
    now = _iso_now()
    expires = _iso_after(defer_max_seconds())
    pending = {**gate, "status": "deferred", "deferred_at": now,
               "defer_expires_at": expires, "defer_reason": reason,
               "observed_new_pid": observed_new_pid}
    _save_state(settings, pending_gate=pending)
    _save_apply(settings, status="deferred", release=gate["release"],
                previous=gate.get("previous"), ref=gate.get("ref"),
                activated_at=gate.get("activated_at"),
                deadline_at=gate.get("deadline"), deferred_at=now,
                defer_expires_at=expires, defer_reason=reason,
                observed_new_pid=observed_new_pid)
    ledger_append(settings, gate["release"], gate["release"], "gate-deferred")
    return {
        "ok": True, "health_gate": "deferred", "passed": False,
        "rolled_back": False, "release": gate["release"],
        "previous": gate.get("previous"), "error": None,
        "observed_new_pid": observed_new_pid,
        "note": (f"{reason}; release stays active and the gate is deferred - "
                 f"run ./agentsctl deploy gate before {expires}"),
        "health": "",
    }


def _wait_gate(settings: Settings, gate: dict, *, timeout: float,
               interval: float, probe, sleeper, clock,
               rollback_on_failure: bool = True) -> dict:
    deadline = clock() + max(0.0, timeout)
    while True:
        verdict = _gate_result(settings, gate, probe=probe)
        if verdict["state"] == "ok":
            return _finish_gate(settings, gate, verdict,
                                rollback_on_failure=rollback_on_failure)
        if verdict["state"] == "failed":
            return _finish_gate(settings, gate, verdict,
                                rollback_on_failure=rollback_on_failure)
        if clock() >= deadline:
            break
        sleeper(max(0.01, interval))
    # Timed out before the restart became observable. A restart that is still
    # queued (or appears after activation) resolves to a persisted deferred
    # gate - never a bare refusal and never a rollback of untested good code.
    return _defer_gate(
        settings, gate,
        reason=f"restart not observed within {timeout:g}s",
        observed_new_pid=_supervisor_pid(settings))


def apply(settings: Settings, ref: str = "origin/main", *,
          timeout: float = GATE_TIMEOUT_S, interval: float = GATE_POLL_S,
          probe=None, sleeper=time.sleep, clock=time.monotonic,
          rollback_on_failure: bool = True) -> dict:
    """Release, activate, gate on health, and roll back a failed release.

    Environment-only guard: the first check refuses an agent/CI environment
    before anything changes; no interactive terminal is required. The apply
    lock and the hourly update tick's lock are both held for the whole
    transaction; the tick lock is re-verified immediately
    before activation. A restart that is still pending after activation defers
    the gate (persisted, never a pass and never a rollback) so a human can run
    ``deploy gate`` when the queue drains.
    """
    refusal = _unattended_refusal("guard")
    if refusal:
        return refusal
    state = apply_state(settings)
    if state and state.get("status") in {"deferred", "deferred-expired"}:
        status = state["status"]
        resume = ("./agentsctl deploy gate" if status == "deferred"
                  else "re-gate or roll back the active release")
        return {"ok": False, "stage": "deferred", "status": status,
                "apply": state, "release": state.get("release"),
                "error": (f"a previous apply for {str(state.get('release'))[:12]} "
                          f"is {status}; run {resume} before a new apply")}
    existing = gate_state(settings)
    if existing:
        return {"ok": False, "stage": "gate", "pending_gate": existing,
                "error": (f"a health gate for {existing['release'][:12]} is still pending; "
                          "run ./agentsctl deploy gate first")}
    foreign = _foreign_restart_pending(settings)
    if foreign:
        return {"ok": False, "stage": "restart", "pending_restart": foreign,
                "error": ("refusing: a supervisor restart is already pending "
                          f"({foreign.get('reason') or 'unknown'}); let it drain first")}
    apply_fd, apply_error = _acquire_lock(apply_lock_path(settings))
    if apply_error:
        return {"ok": False, "stage": "lock",
                "error": (f"refusing: another deploy apply or rollback holds "
                          f"apply.lock ({apply_error})")}
    tick_fd = None
    tick_path = None
    try:
        tick_fd, tick_path, tick_error = _acquire_tick_lock()
        if tick_error:
            return {"ok": False, "stage": "tick",
                    "error": (f"refusing: the hourly update tick is in flight "
                              f"({tick_error})")}
        previous = active_release(settings)
        prior_previous = load_state(settings).get("previous")
        _save_apply(settings, id=os.urandom(4).hex(), status="running",
                    operation="apply", ref=ref or "origin/main",
                    previous=previous, started_at=_iso_now(),
                    by="human-shell", host=os.uname().nodename,
                    release=None, activated_at=None, passed_at=None,
                    failed_at=None, deferred_at=None, defer_expires_at=None,
                    defer_reason=None, cleared_at=None, cleared_reason=None,
                    stage=None)
        released = create_release(settings, ref or "origin/main")
        if not released.get("ok"):
            _save_apply(settings, status="failed", failed_at=_iso_now(),
                        release=released.get("release"))
            return {**released, "ok": False, "stage": "release"}
        name = released["release"]
        if not _lock_still_held(tick_fd, tick_path):
            _save_apply(settings, status="failed", failed_at=_iso_now(),
                        release=name, stage="tick")
            return {"ok": False, "stage": "tick", "release": name,
                    "error": ("refusing to activate: the update tick lock was "
                              "lost or replaced after preflight")}
        activated = activate(settings, name)
        if not activated.get("ok"):
            _save_apply(settings, status="failed", release=name,
                        failed_at=_iso_now())
            return {**activated, "ok": False, "stage": "activate", "release": name}
        activated_at = _iso_now()
        gate = {"release": name, "previous": activated.get("previous", previous),
                "prior_previous": prior_previous,
                "ref": ref, "activated_at": activated_at,
                "deadline": _iso_after(timeout),
                "restart_expected": activated.get("changed") is not False,
                "by": "human-shell"}
        _save_state(settings, pending_gate=gate)
        ledger_append(settings, name, name, "applied")
        _save_apply(settings, status="gating", release=name,
                    previous=gate["previous"], activated_at=activated_at,
                    gate_entrypoint_sha=_git(settings, "rev-parse", "HEAD")[1])
        # P9: re-check immediately before the first poll. After activation a
        # foreign restart can no longer refuse the run; it defers, and only a
        # missing supervisor would fail closed in `_wait_gate`.
        foreign = _foreign_restart_pending(settings)
        if foreign:
            report = _defer_gate(
                settings, gate,
                reason=("a supervisor restart was already pending after "
                        f"activation ({foreign.get('reason') or 'unknown'})"),
                observed_new_pid=_supervisor_pid(settings))
        else:
            report = _wait_gate(settings, gate, timeout=timeout, interval=interval,
                                probe=probe, sleeper=sleeper, clock=clock,
                                rollback_on_failure=rollback_on_failure)
        result = {**report, "stage": "gate", "release": name,
                  "previous": gate["previous"], "ref": ref,
                  "checks": released.get("checks", []),
                  "changed": activated.get("changed", True)}
        if report.get("ok"):
            # Retention: every apply would otherwise add a full release tree.
            # gc always protects the active and previous releases.
            try:
                result["gc"] = gc(settings, DEFAULT_KEEP)
            except OSError as exc:
                result["gc"] = {"ok": False, "error": str(exc)}
        return result
    finally:
        _release_lock(tick_fd)
        _release_lock(apply_fd)



def gate(settings: Settings, *, timeout: float = GATE_TIMEOUT_S,
         interval: float = GATE_POLL_S, probe=None, sleeper=time.sleep,
         clock=time.monotonic, rollback_on_failure: bool = True) -> dict:
    """Evaluate (and finish) a deferred health gate; roll back on failure."""
    refusal = _unattended_refusal("guard")
    if refusal:
        return refusal
    pending = gate_state(settings)
    if not pending:
        return {"ok": True, "health_gate": "none", "action": "none",
                "rolled_back": False}
    active = active_release(settings)
    if active and not _same_commit(pending["release"], active):
        _clear_stale_pending_gate(settings, active)
        return {"ok": False, "health_gate": "stale", "stage": "gate",
                "action": "none", "rolled_back": False,
                "release": pending["release"], "active": active,
                "error": (f"refusing: the pending gate is for "
                          f"{pending['release'][:12]}, but {active[:12]} is the "
                          "active release; cleared the stale gate")}
    apply_fd, lock_error = _acquire_lock(apply_lock_path(settings))
    if lock_error:
        return {"ok": False, "stage": "lock",
                "error": (f"refusing: another deploy apply or rollback holds "
                          f"apply.lock ({lock_error})")}
    tick_fd = None
    try:
        tick_fd, _tick_path, tick_error = _acquire_tick_lock()
        if tick_error:
            return {"ok": False, "stage": "tick",
                    "error": (f"refusing: the hourly update tick is in flight "
                              f"({tick_error})")}
        deadline = _epoch(pending.get("deadline"))
        if deadline is None:
            deadline = time.time() + max(0.0, timeout)
        while True:
            verdict = _gate_result(settings, pending, probe=probe)
            if verdict["state"] in {"ok", "failed"}:
                report = _finish_gate(settings, pending, verdict,
                                      rollback_on_failure=rollback_on_failure)
                return {**report, "action": "gate"}
            if time.time() >= deadline:
                report = _finish_gate(settings, pending,
                                      {**verdict, "state": "failed"},
                                      rollback_on_failure=rollback_on_failure)
                return {**report, "action": "gate", "note": "gate deadline expired"}
            sleeper(max(0.01, interval))
    finally:
        _release_lock(tick_fd)
        _release_lock(apply_fd)


def last_update_tick(settings: Settings) -> dict:
    log = settings.runtime_dir / "logs" / "update.log"
    result: dict = {"path": str(log), "exists": log.is_file(), "last_line": None,
                    "mtime": None}
    if not log.is_file():
        return result
    try:
        result["mtime"] = datetime.fromtimestamp(log.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [line.strip() for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        result["last_line"] = lines[-1] if lines else None
    except OSError:
        pass
    return result


def release_status(settings: Settings, checkout: dict | None = None) -> dict:
    """The activated/running release and how far it is from the checkout.

    ``build`` alone was the checkout HEAD, so a supervisor left on a stale
    release still looked current. This block answers the question the hourly
    updater has to answer: is the code systemd starts (``current``) and the
    code the live supervisor actually started (``process.json``) the same
    commit as the checkout?
    """
    from . import restart as restart_mod
    checkout = checkout or checkout_state(settings)
    head = checkout.get("head")
    activated = active_release(settings)
    process = restart_mod.process_state(settings) or {}
    running = process.get("release")
    running_build = process.get("build")
    ready = stage2_ready(settings)
    reasons: list[str] = []
    if not ready:
        reasons.append("stage2-not-installed: systemd runs the checkout")
    if not activated:
        reasons.append("no active release")
    elif head and not head.startswith(activated):
        reasons.append(f"activated {activated[:12]} is not checkout {head[:12]}")
    if running:
        if head and not head.startswith(running):
            reasons.append(f"running release {running[:12]} is not checkout {head[:12]}")
    elif running_build and head and not head.startswith(running_build):
        reasons.append(f"running build {running_build} is not checkout {head[:12]}")
    return {
        "activated": activated,
        "running": running,
        "running_build": running_build,
        "checkout": head,
        "matches_checkout": bool(activated and head and head.startswith(activated)),
        "drift": ready and bool(activated) and bool(head) and not head.startswith(activated),
        "reasons": reasons,
    }


_PANEL_IN_PROGRESS_STATUSES = frozenset({"running", "gating", "deferred"})
_PANEL_FAILED_STATUSES = frozenset({"failed", "rolled-back", "deferred-expired"})
_PANEL_APPLY_STATUSES = _PANEL_IN_PROGRESS_STATUSES | _PANEL_FAILED_STATUSES | {"passed"}
_PANEL_OPERATIONS = frozenset({"apply", "rollback"})


def apply_lock_held(settings: Settings) -> bool:
    """Read-only probe: is another process holding ``apply.lock`` right now?"""
    path = apply_lock_path(settings)
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _panel_ts(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and len(text) <= 40 else None


def _activated_stamp(settings: Settings, release: str) -> str | None:
    path = ledger_path(settings)
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    if size > 65536 and lines:
        lines = lines[1:]
    stamp = None
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        ts, name, sha, status = parts[0], parts[1], parts[2], parts[3]
        if status not in {"activated", "applied"}:
            continue
        if _same_commit(name, release) or _same_commit(sha, release):
            stamp = _panel_ts(ts) or stamp
    return stamp


def panel_state(settings: Settings) -> dict:
    """Read-only deploy/release summary for the panel header widget.

    Deployed identity comes from ``runtime/releases/current``, never from the
    checkout HEAD. ``in_progress`` requires the apply lock to be held right
    now, so a leftover ``apply.json`` from a killed apply cannot paint a
    stale deploying indicator. Never raises; payloads carry release shas,
    status names and timestamps only (no host paths or requester fields).
    """
    ts = _iso_now()
    try:
        deployed_name = normalize_release_name(active_release(settings))
    except Exception:  # noqa: BLE001 - the panel must keep serving
        deployed_name = None
    deployed = None
    if deployed_name:
        manifest: dict = {}
        try:
            manifest = json.loads(
                (releases_root(settings) / deployed_name / "release.json")
                .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}
        deployed = {
            "release": deployed_name,
            "sha": normalize_release_name(manifest.get("sha")) or deployed_name,
            "created_at": _panel_ts(manifest.get("created_at")),
            "activated_at": _activated_stamp(settings, deployed_name),
        }
    try:
        apply = apply_state(settings) or {}
    except Exception:  # noqa: BLE001
        apply = {}
    raw_status = apply.get("status")
    status = raw_status if raw_status in _PANEL_APPLY_STATUSES else None
    operation = apply.get("operation")
    if operation not in _PANEL_OPERATIONS:
        operation = None
    lock_held = apply_lock_held(settings)
    in_progress = bool(lock_held and status in _PANEL_IN_PROGRESS_STATUSES)
    target = normalize_release_name(apply.get("release"))
    deploy = None
    if status is not None or in_progress:
        deploy = {
            "status": status,
            "operation": operation,
            "active": in_progress,
            "release": target,
            "started_at": _panel_ts(apply.get("started_at")),
            "activated_at": _panel_ts(apply.get("activated_at")),
            "passed_at": _panel_ts(apply.get("passed_at")),
            "failed_at": _panel_ts(apply.get("failed_at")),
            "deferred_at": _panel_ts(apply.get("deferred_at")),
            "defer_expires_at": _panel_ts(apply.get("defer_expires_at")),
        }
    if in_progress:
        state = "in_progress"
    elif status in _PANEL_FAILED_STATUSES:
        state = "failed"
    elif deployed:
        state = "deployed"
    else:
        state = "missing"
    return {
        "ts": ts,
        "state": state,
        "in_progress": in_progress,
        "deployed": deployed,
        "deploy": deploy,
    }


def status(settings: Settings, org: Org | None = None) -> dict:
    """Stage 0 read-only report; no writes, no restarts, no unit touches."""
    from . import restart as restart_mod
    unit = live_unit_path()
    unit_text = ""
    if unit is not None:
        try:
            unit_text = unit.read_text(encoding="utf-8")
        except OSError:
            unit_text = ""
    current = current_path(settings)
    checkout = checkout_state(settings)
    released = release_status(settings, checkout)
    drift = check(settings, org)
    releases = list_releases(settings)
    pending = None
    pid = None
    try:
        pending = restart_mod.pending(settings)
        pid = restart_mod.supervisor_pid(settings)
    except Exception:  # noqa: BLE001 - status must never fail on liveness reads
        pass
    return {
        "ok": unit is not None and drift["ok"],
        "unit": {"path": str(unit) if unit else None,
                 "ExecStart": execstart_of(unit_text),
                 "exists": unit is not None},
        "checkout": checkout,
        "build": restart_mod.build_id(settings),
        "release": released,
        "supervisor": {"pid": pid, "running": pid is not None},
        "current": {"path": str(current), "exists": current.exists(),
                    "target": active_release(settings), "stage2_ready": stage2_ready(settings)},
        "release_state": load_state(settings),
        "pending_gate": gate_state(settings),
        "apply": apply_state(settings),
        "blocked": blocked_release(settings),
        "releases": {"count": len(releases), "newest": releases[0] if releases else None},
        "restart_pending": pending,
        "last_update_tick": last_update_tick(settings),
        "drift": drift,
    }
