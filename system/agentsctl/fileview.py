"""Read-only panel file viewer support (``GET /api/view``).

The panel links file references in transcripts, notes, messages and logs to a
full-screen viewer. This module resolves and serves one viewable local file
safely: allowlisted roots only, an extension/MIME allowlist, secret-file deny
rules, path-traversal and symlink-escape checks, a bounded response size and
explicit gone markers so the viewer can distinguish a cleaned-up temporary
file from a missing repository file or an expired artifact.

Status contract (JSON body on every error):

* ``404`` ``gone="missing"`` - no such file under an allowed root.
* ``410`` ``gone="temp"`` - a temporary file (``runtime/tmp``, ``/tmp``,
  ``$TMPDIR``) was cleaned up.
* ``403`` ``gone="outside"`` / ``gone="denied"`` - traversal outside the
  allowlisted roots, or a secret / non-viewable file.
* ``415`` ``gone="unviewable"`` - extension not on the viewer allowlist.
* ``413`` ``gone="too_large"`` - file exceeds the viewer byte bound.
* ``404`` ``gone="artifact"`` / ``gone="artifact_missing"`` and ``410``
  ``gone="artifact_expired"`` - artifact id lookups.
"""

from __future__ import annotations

import mimetypes
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote

from . import artifacts
from .config import Settings

ENDPOINT = "/api/view"
RESOLVE_ENDPOINT = "/api/resolve"

# Text/code previews stop at 2 MiB; PDF/image embeds allow a larger bound.
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_BINARY_BYTES = 12 * 1024 * 1024
MAX_PATH_CHARS = 4096
MAX_RESOLVE_BATCH = 64

# Suffix-search bounds: resolving a relative reference that is not under its
# shown base may fall back to a unique path-suffix match inside allowlisted
# roots. The walk is bounded so one huge checkout cannot stall a render.
SEARCH_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist",
    "build", "target", "vendor", ".mypy_cache", ".pytest_cache", "runtime",
})
SEARCH_MAX_ENTRIES = 8000
SEARCH_MAX_DEPTH = 12
SEARCH_MAX_CANDIDATES = 20
# Total entries a single /api/resolve batch may index across all roots. One
# unresolved reference used to walk every root (39 roots x 8000 entries on a
# populated host); a batch now builds each root index once and reuses it, and
# this ceiling keeps an unusually broad root set bounded.
SEARCH_MAX_TOTAL_ENTRIES = 120000


class _WalkCache:
    """Per-request file index of allowlisted roots keyed by basename.

    ``resolve_batch`` resolves up to ``MAX_RESOLVE_BATCH`` references; every
    unresolved one repeated the full suffix walk. Building each root's index
    lazily once per batch turns that into one walk per root.
    """

    def __init__(self, budget: int = SEARCH_MAX_TOTAL_ENTRIES) -> None:
        self.index: dict[str, dict[str, list[tuple[tuple[str, ...], str]]]] = {}
        self.budget = max(0, int(budget))
        self.scanned_dirs: set[str] = set()

    def root_index(
        self, root: Path
    ) -> dict[str, list[tuple[tuple[str, ...], str]]]:
        key = str(root)
        cached = self.index.get(key)
        if cached is not None:
            return cached
        index, visited = _build_root_index(root, self.budget, self.scanned_dirs)
        self.budget = max(0, self.budget - visited)
        self.index[key] = index
        return index


def _build_root_index(
    root: Path, budget: int, scanned_dirs: set[str] | None = None
) -> tuple[dict[str, list[tuple[tuple[str, ...], str]]], int]:
    """Viewable non-secret files under ``root`` grouped by basename.

    Returns ``(index, visited)``. Only files are indexed; secret and
    unviewable names are filtered here once instead of per lookup. Matching
    only compares relative path tuples, avoiding per-entry ``Path`` work.
    ``scanned_dirs`` is shared across roots in one request so an ancestor root
    walk covers a nested root without scanning that directory twice.
    """
    index: dict[str, list[tuple[tuple[str, ...], str]]] = {}
    if budget <= 0 or not root.is_dir():
        return index, 0
    if any(seg in DENY_SEGMENTS for seg in root.parts):
        return index, 0
    if scanned_dirs is None:
        scanned_dirs = set()
    limit = min(SEARCH_MAX_ENTRIES, budget)
    visited = 0
    stack: list[tuple[str, tuple[str, ...], int]] = [(str(root), (), 0)]
    while stack and visited < limit:
        directory, rel_parts, depth = stack.pop()
        if directory in scanned_dirs:
            continue
        scanned_dirs.add(directory)
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > limit:
                break
            name = entry.name
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if (depth < SEARCH_MAX_DEPTH and
                            name not in SEARCH_SKIP_DIRS and
                            name not in DENY_SEGMENTS):
                        stack.append((entry.path, rel_parts + (name,), depth + 1))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if not _kind_for_name(name) or _DENY_BASENAME_RE.match(name):
                continue
            index.setdefault(name, []).append((rel_parts + (name,), entry.path))
    return index, visited

MARKDOWN_EXTS = frozenset({".md", ".markdown", ".mdown", ".mkd"})
PDF_EXTS = frozenset({".pdf"})
IMAGE_EXTS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
}
TEXT_EXTS = frozenset({
    ".txt", ".text", ".log", ".json", ".jsonl", ".ndjson", ".csv", ".tsv",
    ".xml", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css",
    ".scss", ".less", ".html", ".htm", ".vue", ".svelte", ".sh", ".bash",
    ".zsh", ".fish", ".sql", ".diff", ".patch", ".rs", ".go", ".c", ".h",
    ".cc", ".cpp", ".hpp", ".java", ".kt", ".scala", ".rb", ".php", ".pl",
    ".lua", ".r", ".swift", ".dart", ".ex", ".exs", ".erl", ".hs", ".ml",
    ".clj", ".graphql", ".gql", ".proto", ".tf", ".dockerfile", ".make",
})
# Extensionless text files worth previewing (matched by exact basename).
TEXT_NAMES = frozenset({
    "Makefile", "Dockerfile", "Containerfile", "LICENSE", "README",
    "CHANGELOG", "AGENTS", "CLAUDE", ".gitignore", ".dockerignore",
    ".editorconfig", ".prettierrc", ".eslintrc",
})

# Path segments and basenames that are secret-ish and never served inline.
DENY_SEGMENTS = frozenset({
    ".git", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
    "credentials", "secrets",
})
_DENY_BASENAME_RE = re.compile(
    r"(?:"
    r"^\.env(?:\..*)?$"          # .env, .env.local
    r"|^[^.].*\.env$"            # copilot.env
    r"|^id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?$"
    r"|^(?:\.netrc|\.npmrc|\.pypirc|\.git-credentials)$"
    r"|^[^.].*\.(?:pem|key|p12|pfx|jks|keystore|token|secret)$"
    r")",
    re.IGNORECASE,
)

_TRAVERSAL_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")

# Agents often write scratch files to /tmp, which the bash sandbox keeps
# private per call and the view/create tools do not expose; suggest the
# sandbox-visible temp and artifact locations in every outside-path error.
SANDBOX_PATH_HINT = (
    "bash /tmp is private per bash call and not visible to the view/create"
    " tools; write cross-call files under $TMPDIR (runtime/tmp) or"
    " agents/<agent>/artifacts/"
)


def outside_path_message(path) -> str:
    """Error text for a view/create path outside the allowed sandbox roots."""
    return f"path {path} is outside the allowed roots; {SANDBOX_PATH_HINT}"


class ViewError(RuntimeError):
    """A request the file viewer cannot satisfy; carries HTTP status + marker."""

    def __init__(self, status: int, message: str, gone: str = "") -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.gone = gone

    def payload(self) -> dict:
        body: dict = {"error": self.message}
        if self.gone:
            body["gone"] = self.gone
        return body


def _kind_for_name(name: str) -> str:
    """``kind_for`` for an already-split basename (avoids ``Path`` per entry)."""
    lower = name.lower()
    dot = lower.rfind(".")
    suffix = lower[dot:] if 0 < dot < len(lower) - 1 else ""
    if suffix in MARKDOWN_EXTS:
        return "markdown"
    if suffix in PDF_EXTS:
        return "pdf"
    if suffix in IMAGE_EXTS:
        return "image"
    if suffix in TEXT_EXTS or name in TEXT_NAMES:
        return "text"
    return ""


def kind_for(path: str | Path) -> str:
    """Return ``text|markdown|pdf|image`` for a viewable path, else ``""``."""
    return _kind_for_name(Path(str(path)).name)


def mime_for(path: str | Path) -> str:
    """Content-Type used when serving a viewable file inline."""
    kind = kind_for(path)
    if kind == "pdf":
        return "application/pdf"
    if kind == "image":
        return IMAGE_EXTS.get(Path(str(path)).lower().suffix, "application/octet-stream")
    # Text/code/markdown is always text/plain so an .html or .svg source file
    # can never execute when opened directly in a browser tab.
    return "text/plain; charset=utf-8"


_ROOTS_CACHE: dict[tuple, tuple[float, tuple[Path, ...]]] = {}
_ROOTS_TTL_S = 30.0


def cached_allowlisted_roots(settings: Settings, org=None) -> list[Path]:
    """``allowlisted_roots`` memoized briefly per (settings, org).

    Overview calls ``surface_base`` once per active run and per visible
    message; each uncached call resolved 40+ project/worktree/temp roots and
    cost seconds per poll on a host with many projects. The roots only change
    when org.json or a directory does, so a short TTL keeps the set fresh.
    """
    config = getattr(org, "config_path", None)
    if config is None:
        config = getattr(org, "projects", None)
    key = (id(settings), str(getattr(settings, "home", "")), id(org), repr(config))
    now = time.monotonic()
    hit = _ROOTS_CACHE.get(key)
    if hit is not None and now - hit[0] < _ROOTS_TTL_S:
        return list(hit[1])
    roots = allowlisted_roots(settings, org)
    if len(_ROOTS_CACHE) > 64:
        _ROOTS_CACHE.clear()
    _ROOTS_CACHE[key] = (now, tuple(roots))
    return roots


def _within(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _temp_roots(settings: Settings) -> list[Path]:
    roots: list[Path] = []
    candidates = [settings.home / "runtime" / "tmp", Path(tempfile.gettempdir())]
    env_tmp = str(settings.get("TMPDIR", "") or "").strip()
    if env_tmp:
        candidates.append(Path(env_tmp))
    for raw in candidates:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def allowlisted_roots(settings: Settings, org=None) -> list[Path]:
    """Directories the viewer may read: repo/worktrees, workspaces, temp."""
    home = Path(settings.home).resolve()
    roots: list[Path] = [home]
    worktrees = home.parent / f"{home.name}.worktrees"
    if worktrees.is_dir():
        try:
            resolved = worktrees.resolve()
            if resolved not in roots:
                roots.append(resolved)
        except OSError:
            pass
    projects = getattr(org, "projects", None) if org is not None else None
    if isinstance(projects, dict):
        for project in projects.values():
            raw = getattr(project, "path", None) or (
                project.get("path") if isinstance(project, dict) else None
            )
            if not raw:
                continue
            try:
                candidate = Path(str(raw)).expanduser()
                if not candidate.is_absolute():
                    candidate = home / candidate
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_dir() and resolved not in roots:
                roots.append(resolved)
            raw_worktrees = getattr(project, "worktrees", None) or (
                project.get("worktrees") if isinstance(project, dict) else None
            )
            worktree_candidates: list[Path] = []
            if raw_worktrees:
                configured = Path(str(raw_worktrees)).expanduser()
                if not configured.is_absolute():
                    configured = home / configured
                worktree_candidates.append(configured)
            else:
                # Default project worktree root: <repo>.worktrees next to the checkout.
                worktree_candidates.append(resolved.parent / f"{resolved.name}.worktrees")
            for candidate in worktree_candidates:
                try:
                    worktrees_resolved = candidate.resolve()
                except OSError:
                    continue
                if worktrees_resolved.is_dir() and worktrees_resolved not in roots:
                    roots.append(worktrees_resolved)
    for tmp in _temp_roots(settings):
        if tmp not in roots:
            roots.append(tmp)
    return roots


def _deny_name(path: Path) -> bool:
    for segment in path.parts:
        if segment in DENY_SEGMENTS:
            return True
    return bool(_DENY_BASENAME_RE.match(path.name))


def _safe_display(target: Path, settings: Settings, roots: list[Path]) -> str:
    home = Path(settings.home).resolve()
    if _within(target, home):
        try:
            return str(target.relative_to(home))
        except ValueError:
            pass
    return str(target)


def _expand_temp_prefix(raw: str, base: Path) -> str:
    for prefix in ("$TMPDIR", "${TMPDIR}"):
        if raw == prefix or raw.startswith(prefix + "/"):
            rest = raw[len(prefix):].lstrip("/")
            return str(base / rest) if rest else str(base)
    return raw


def _user_home() -> Path:
    """Home directory for ``~`` expansion (split out so tests can pin it)."""
    return Path.home()


def _tmp_base(settings: Settings) -> Path:
    env_tmp = str(settings.get("TMPDIR", "") or "").strip()
    return Path(env_tmp).expanduser().resolve() if env_tmp else Path(tempfile.gettempdir()).resolve()


def _expand_ref(raw: str, settings: Settings) -> str:
    """Normalize a reference: file:// URL, ~, $TMPDIR and percent escapes."""
    text = str(raw or "").strip()
    if text.lower().startswith("file://"):
        rest = text[7:]
        if rest.lower().startswith("localhost/"):
            rest = rest[len("localhost"):]
        text = unquote(rest)
    if text == "~" or text.startswith("~/"):
        home = _user_home()
        rest = text[2:] if text.startswith("~/") else ""
        text = str(home / rest) if rest else str(home)
    return _expand_temp_prefix(text, _tmp_base(settings))


_ANCHOR_COLON_RE = re.compile(r":(\d+)(?:-(\d+))?$")
_ANCHOR_HASH_RE = re.compile(r"#L(\d+)(?:-L?(\d+))?$", re.IGNORECASE)


def _split_anchor(raw: str) -> tuple[str, int, int]:
    """Strip a trailing ``:line[-end]`` or ``#Lnn[-Lmm]`` anchor."""
    text = str(raw or "").strip()
    for pattern in (_ANCHOR_HASH_RE, _ANCHOR_COLON_RE):
        match = pattern.search(text)
        if not match:
            continue
        stem = text[:match.start()]
        # A colon anchor only applies after a path-like stem (never a URL).
        if pattern is _ANCHOR_COLON_RE and ("://" in stem or "/" not in stem and "." not in stem):
            continue
        line = int(match.group(1) or 0)
        line_end = int(match.group(2) or 0) if match.group(2) else 0
        return stem, line, line_end
    return text, 0, 0


def _classify_missing(target: Path, settings: Settings, temp_roots: list[Path]) -> str:
    home = Path(settings.home).resolve()
    if _within(target, (home / "runtime" / "tmp").resolve()):
        return "temp"
    if _within(target, home):
        return "missing"
    for root in temp_roots:
        if root != home and _within(target, root):
            return "temp"
    return "missing"


def _base_dir(settings: Settings, roots: list[Path], raw: str) -> Path:
    """Resolve and validate an optional client base/cwd hint."""
    text = str(raw or "").strip()
    if not text:
        return Path(settings.home).resolve()
    if "\x00" in text or len(text) > MAX_PATH_CHARS:
        raise ViewError(400, "invalid base", "bad_request")
    expanded = _expand_ref(text, settings)
    try:
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = Path(settings.home).resolve() / candidate
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ViewError(400, "invalid base", "bad_request") from exc
    if not any(_within(resolved, root) for root in roots):
        raise ViewError(403, "base is outside the allowed roots", "outside")
    if resolved.exists() and not resolved.is_dir():
        raise ViewError(400, "base is not a directory", "bad_request")
    return resolved


def _confinement_root(base_dir: Path, roots: list[Path]) -> Path:
    """Most specific allowlisted root containing ``base_dir``.

    ``..`` in a relative reference may move around inside that root but never
    escape it (so a traversal cannot reach a sibling temp directory merely
    because ``/tmp`` is also an allowlisted root).
    """
    inside = [root for root in roots if _within(base_dir, root)]
    if not inside:
        return base_dir
    return max(inside, key=lambda path: len(path.parts))


def _resolve_path(
    settings: Settings, org, raw: str, base: str = ""
) -> tuple[Path, list[Path], list[Path]]:
    text = str(raw or "").strip()
    if not text:
        raise ViewError(400, "path is required", "bad_request")
    if "\x00" in text or len(text) > MAX_PATH_CHARS:
        raise ViewError(400, "invalid path", "bad_request")
    temp_roots = _temp_roots(settings)
    roots = allowlisted_roots(settings, org)
    base_dir = _base_dir(settings, roots, base) if str(base or "").strip() else Path(settings.home).resolve()
    expanded = _expand_ref(text, settings)
    try:
        if expanded.startswith("/"):
            target = Path(expanded)
        else:
            target = base_dir / expanded
        target = target.resolve()
    except (OSError, RuntimeError) as exc:
        raise ViewError(400, "invalid path", "bad_request") from exc
    if not any(_within(target, root) for root in roots):
        raise ViewError(403, outside_path_message(target), "outside")
    if _TRAVERSAL_RE.search(text) and not _within(target, _confinement_root(base_dir, roots)):
        raise ViewError(403, "path traversal is not allowed", "outside")
    return target, roots, temp_roots


def _search_suffix(expanded: str) -> list[str]:
    """Path components used to find a unique suffix match in allowlisted roots."""
    parts = [part for part in Path(expanded).parts if part not in ("/", "", ".")]
    cleaned: list[str] = []
    for part in parts:
        if part == "..":
            cleaned = []
            continue
        cleaned.append(part)
    return cleaned


def _suffix_candidates(
    settings: Settings,
    org,
    suffix: list[str],
    roots: list[Path],
    cache: _WalkCache | None = None,
) -> list[Path]:
    """All viewable, non-secret files under allowlisted roots ending in suffix."""
    if not suffix:
        return []
    suffix_parts = tuple(suffix)
    matches: list[Path] = []
    seen: set[str] = set()

    def add_match(path: Path) -> None:
        if len(matches) >= SEARCH_MAX_CANDIDATES:
            return
        if _deny_name(path) or not kind_for(path):
            return
        try:
            resolved = path.resolve()
        except OSError:
            return
        if not any(_within(resolved, r) for r in roots):
            return
        key = str(resolved)
        if key in seen:
            return
        seen.add(key)
        matches.append(resolved)

    # Fast path: a root-relative join covers most repo-, doc- and
    # project-relative citations without walking a large tree.
    for root in roots:
        candidate = root.joinpath(*suffix)
        try:
            if candidate.is_file():
                add_match(candidate)
        except OSError:
            continue
    if matches:
        return matches
    walk = cache if cache is not None else _WalkCache()
    # Ancestor roots first: their walk already indexes nested roots, and the
    # shared scanned_dirs set keeps each directory out of two root walks.
    ordered_roots = sorted(roots, key=lambda p: (len(p.parts), str(p)))
    for root in ordered_roots:
        if not root.is_dir():
            continue
        index = walk.root_index(root)
        for rel_parts, path_str in index.get(suffix_parts[-1], ()):
            if (len(rel_parts) < len(suffix_parts) or
                    rel_parts[-len(suffix_parts):] != suffix_parts):
                continue
            add_match(Path(path_str))
            if len(matches) >= SEARCH_MAX_CANDIDATES:
                break
        if len(matches) >= SEARCH_MAX_CANDIDATES:
            break
    return matches


def resolve_reference(
    settings: Settings,
    org,
    raw: str,
    base: str = "",
) -> dict:
    """Resolve one panel file reference to an absolute viewable file or a miss.

    Returns a status dict (``resolved``, ``ambiguous``, ``missing``,
    ``denied``, ``unviewable`` or ``outside``). Never returns a path outside
    the allowlisted roots and never silently chooses between candidates.
    """
    text = str(raw or "").strip()
    if not text:
        raise ViewError(400, "path is required", "bad_request")
    roots = allowlisted_roots(settings, org)
    temp_roots = _temp_roots(settings)
    base_dir = _base_dir(settings, roots, base)
    return _resolve_prepared(
        settings, org, raw, base_dir=base_dir, roots=roots,
        temp_roots=temp_roots,
    )


def _resolve_prepared(
    settings: Settings,
    org,
    raw: str,
    *,
    base_dir: Path,
    roots: list[Path],
    temp_roots: list[Path],
    cache: _WalkCache | None = None,
) -> dict:
    text = str(raw or "").strip()
    if not text:
        raise ViewError(400, "path is required", "bad_request")
    if "\x00" in text or len(text) > MAX_PATH_CHARS:
        raise ViewError(400, "invalid path", "bad_request")
    stem, anchor_line, anchor_end = _split_anchor(text)
    expanded = _expand_ref(stem, settings)
    try:
        if expanded.startswith("/"):
            target = Path(expanded)
        else:
            target = base_dir / expanded
        target = target.resolve()
    except (OSError, RuntimeError) as exc:
        raise ViewError(400, "invalid path", "bad_request") from exc
    inside = any(_within(target, root) for root in roots)
    escaped = bool(_TRAVERSAL_RE.search(stem)) and not _within(
        target, _confinement_root(base_dir, roots)
    )
    if escaped or (not inside and target.exists()):
        return {
            "status": "outside", "query": stem, "path": str(target),
            "display": str(target), "line": anchor_line, "line_end": anchor_end,
        }
    if inside and target.exists():
        if not target.is_file():
            return {
                "status": "unviewable", "query": stem, "path": str(target),
                "display": _safe_display(target, settings, roots),
                "line": anchor_line, "line_end": anchor_end,
            }
        if _deny_name(target):
            return {
                "status": "denied", "query": stem, "path": str(target),
                "display": _safe_display(target, settings, roots),
                "line": anchor_line, "line_end": anchor_end,
            }
        kind = kind_for(target)
        if not kind:
            return {
                "status": "unviewable", "query": stem, "path": str(target),
                "display": _safe_display(target, settings, roots),
                "line": anchor_line, "line_end": anchor_end,
            }
        return {
            "status": "resolved", "query": stem, "path": str(target),
            "display": _safe_display(target, settings, roots),
            "kind": kind, "filename": target.name,
            "size": target.stat().st_size,
            "line": anchor_line, "line_end": anchor_end,
        }
    suffix = _search_suffix(expanded)
    candidates = _suffix_candidates(settings, org, suffix, roots, cache=cache)
    if len(candidates) == 1:
        found = candidates[0]
        return {
            "status": "resolved", "query": stem, "path": str(found),
            "display": _safe_display(found, settings, roots),
            "kind": kind_for(found), "filename": found.name,
            "size": found.stat().st_size,
            "line": anchor_line, "line_end": anchor_end,
            "matched": "suffix",
        }
    if len(candidates) > 1:
        return {
            "status": "ambiguous", "query": stem,
            "line": anchor_line, "line_end": anchor_end,
            "candidates": [
                {
                    "path": str(path),
                    "display": _safe_display(path, settings, roots),
                    "kind": kind_for(path),
                }
                for path in candidates
            ],
        }
    gone = _classify_missing(target, settings, temp_roots)
    return {
        "status": "missing", "query": stem, "gone": gone,
        "path": str(target), "line": anchor_line, "line_end": anchor_end,
    }


def resolve_batch(settings: Settings, query: dict, org=None) -> dict:
    """Resolve a batch of ``/api/resolve`` references against one base hint."""
    def values(keys: tuple[str, ...]) -> list[str]:
        out: list[str] = []
        if not isinstance(query, dict):
            return out
        for key in keys:
            raw = query.get(key)
            if raw is None:
                continue
            items = raw if isinstance(raw, (list, tuple)) else [raw]
            for item in items:
                if item is not None:
                    out.append(str(item))
        return out

    base_vals = values(("base", "cwd"))
    base = base_vals[0] if base_vals else ""
    refs = values(("path", "ref"))
    if not refs:
        raise ViewError(400, "path is required", "bad_request")
    if len(refs) > MAX_RESOLVE_BATCH:
        raise ViewError(400, f"at most {MAX_RESOLVE_BATCH} references per request", "bad_request")
    roots = allowlisted_roots(settings, org)
    temp_roots = _temp_roots(settings)
    resolved_base = _base_dir(settings, roots, base)
    cache = _WalkCache()
    results = []
    for raw in refs:
        try:
            result = _resolve_prepared(
                settings, org, raw, base_dir=resolved_base, roots=roots,
                temp_roots=temp_roots, cache=cache,
            )
        except ViewError as exc:
            result = {
                "status": exc.gone or "error", "query": raw, "error": exc.message,
            }
        results.append(result)
    return {"base": str(resolved_base) if base else "", "results": results}


def surface_base(
    settings: Settings,
    org,
    *,
    workdir: str | None = None,
    project: str | None = None,
    roots: list[Path] | None = None,
) -> str:
    """A validated directory a panel surface's references should resolve from.

    Prefers the backend-provided run workdir/worktree, then the registered
    project checkout. Returns ``""`` when neither is an allowed directory so
    the client falls back to the safe default resolution search. ``roots``
    lets a caller resolving many rows reuse one ``cached_allowlisted_roots`` result.
    """
    home = Path(settings.home).resolve()
    candidates: list[object] = []
    if workdir:
        candidates.append(workdir)
    if project and org is not None:
        projects = getattr(org, "projects", None)
        config = projects.get(str(project)) if isinstance(projects, dict) else None
        if config is not None:
            raw = getattr(config, "path", None)
            if isinstance(config, dict):
                raw = config.get("path")
            if raw:
                candidate = Path(str(raw)).expanduser()
                if not candidate.is_absolute():
                    candidate = home / candidate
                candidates.append(candidate)
    if roots is None:
        roots = cached_allowlisted_roots(settings, org)
    root_parts = [root.parts for root in roots]
    for raw in candidates:
        try:
            path = Path(str(raw)).expanduser()
            if not path.is_absolute():
                path = home / path
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_dir():
            continue
        parts = resolved.parts
        # ``Path.relative_to`` per root cost ~1ms per message on a host with
        # 40+ roots; a prefix tuple comparison is the same containment check.
        for root_part in root_parts:
            if len(parts) >= len(root_part) and parts[:len(root_part)] == root_part:
                return str(resolved)
    return ""


def _check_secret(target: Path) -> None:
    if _deny_name(target):
        raise ViewError(403, "file is not viewable", "denied")


def _read_bytes(target: Path, limit: int) -> bytes:
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise ViewError(404, "file not found", "missing") from exc
    if size > limit:
        raise ViewError(413, f"file is too large to preview (limit {limit} bytes)", "too_large")
    try:
        return target.read_bytes()
    except PermissionError as exc:
        raise ViewError(403, "file is not readable", "denied") from exc
    except OSError as exc:
        raise ViewError(404, "file not found", "missing") from exc


def _meta(target: Path, kind: str, settings: Settings, roots: list[Path], raw: str) -> dict:
    display = _safe_display(target, settings, roots) if target else raw
    return {
        "kind": kind,
        "mime": mime_for(target) if kind else "application/octet-stream",
        "filename": target.name if target else "",
        "path": str(target) if target else "",
        "display": display,
        "size": target.stat().st_size if target and target.exists() else 0,
    }


def _resolve_artifact(settings: Settings, artifact_id: str):
    ident = str(artifact_id or "").strip()
    if not artifacts.ARTIFACT_ID_RE.match(ident):
        raise ViewError(400, "invalid artifact id", "bad_request")
    meta = artifacts.find(settings.home, ident)
    if meta is None:
        raise ViewError(404, f"unknown artifact: {ident}", "artifact")
    if artifacts.is_expired(meta):
        raise ViewError(410, f"artifact expired: {ident}", "artifact_expired")
    path = artifacts.primary_file(meta)
    if path is None or not Path(path).is_file():
        raise ViewError(404, f"artifact file missing: {ident}", "artifact_missing")
    target = Path(path).resolve()
    _check_secret(target)
    mime = str(meta.get("mime") or "").split(";")[0].strip().lower()
    kind = ""
    if mime == "application/pdf":
        kind = "pdf"
    elif mime.startswith("image/"):
        kind = "image"
    elif mime.startswith("text/"):
        kind = "markdown" if ("markdown" in mime or target.suffix.lower() in MARKDOWN_EXTS) else "text"
    if not kind:
        kind = kind_for(target)
    return target, meta, kind or "none"


def read(settings: Settings, query: dict, org=None) -> dict:
    """Resolve one ``/api/view`` query.

    Returns ``{"status": 200, "kind", "body", "content_type", "filename",
    "download", "path", "display"}`` or raises :class:`ViewError`.
    """
    def one(key: str) -> str:
        values = query.get(key) if isinstance(query, dict) else None
        if not values:
            return ""
        return str(values[0] if isinstance(values, (list, tuple)) else values)

    download = one("download").strip().lower() in ("1", "true", "yes", "on")
    want_meta = one("meta").strip().lower() in ("1", "true", "yes", "on")
    artifact_id = one("artifact").strip()
    if artifact_id:
        target, meta, kind = _resolve_artifact(settings, artifact_id)
        if kind == "none":
            if want_meta:
                return {
                    "status": 200, "kind": "none", "body": b"{}",
                    "content_type": "application/json; charset=utf-8",
                    "filename": target.name, "download": download,
                    "path": str(target), "display": str(meta.get("title") or artifact_id),
                }
            raise ViewError(415, "artifact type is not viewable", "unviewable")
        limit = MAX_TEXT_BYTES if kind in ("text", "markdown") else MAX_BINARY_BYTES
        body_bytes = _read_bytes(target, limit)
        filename = target.name
        mime = str(meta.get("mime") or "") or mime_for(target)
        if kind in ("text", "markdown"):
            mime = "text/plain; charset=utf-8"
        if want_meta:
            import json
            payload = {
                "id": artifact_id, "kind": kind, "mime": mime,
                "filename": filename, "title": str(meta.get("title") or filename),
                "size": len(body_bytes),
            }
            return {
                "status": 200, "kind": kind,
                "body": json.dumps(payload).encode("utf-8"),
                "content_type": "application/json; charset=utf-8",
                "filename": filename, "download": download,
                "path": str(target), "display": str(meta.get("title") or filename),
            }
        return {
            "status": 200, "kind": kind, "body": body_bytes,
            "content_type": mime, "filename": filename, "download": download,
            "path": str(target), "display": str(meta.get("title") or filename),
        }

    raw = one("path")
    base_hint = one("base") or one("cwd")
    target, roots, temp_roots = _resolve_path(settings, org, raw, base_hint)
    _check_secret(target)
    if not target.exists():
        gone = _classify_missing(target, settings, temp_roots)
        if gone == "temp":
            raise ViewError(410, "temporary file is no longer available", "temp")
        raise ViewError(404, "file not found", "missing")
    if not target.is_file():
        raise ViewError(404, "not a file", "missing")
    kind = kind_for(target)
    if not kind:
        raise ViewError(415, "file type is not viewable", "unviewable")
    if want_meta:
        import json
        payload = _meta(target, kind, settings, roots, raw)
        payload["mime"] = mime_for(target)
        payload["display"] = _safe_display(target, settings, roots)
        return {
            "status": 200, "kind": kind,
            "body": json.dumps(payload).encode("utf-8"),
            "content_type": "application/json; charset=utf-8",
            "filename": target.name, "download": download,
            "path": str(target), "display": payload["display"],
        }
    limit = MAX_TEXT_BYTES if kind in ("text", "markdown") else MAX_BINARY_BYTES
    body_bytes = _read_bytes(target, limit)
    return {
        "status": 200, "kind": kind, "body": body_bytes,
        "content_type": mime_for(target), "filename": target.name,
        "download": download, "path": str(target),
        "display": _safe_display(target, settings, roots),
    }


def view_url(path: str = "", artifact_id: str = "", line: int = 0, download: bool = True) -> str:
    """Relative panel URL for a path/artifact reference (no token)."""
    from urllib.parse import urlencode
    params = {}
    if artifact_id:
        params["artifact"] = artifact_id
    else:
        params["path"] = path
    if download:
        params["download"] = "1"
    if line:
        params["line"] = str(line)
    return f"{ENDPOINT}?{urlencode(params)}"
