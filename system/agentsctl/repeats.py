"""Cross-run repetition miner over ``runtime/runs/**/events.jsonl`` (SI-048).

LoopGuard (SI-018/SI-023) only kills repeats *inside* one run.  This module is
an offline, zero-LLM reader that finds tool sequences repeated *across* runs,
normalises volatile ids/paths/timestamps so one habit stays one cluster, ranks
clusters by runs touched x replays, and proposes one compact script per
cluster.  It never writes: suggestions are for SI-050's catalog
(``agentsctl tools index``), whose recipe ids are kebab-case.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPEATS_VERSION = 1
DEFAULT_DAYS = 7
DEFAULT_MIN_RUNS = 10
DEFAULT_LENGTHS = (2, 3, 4)
DEFAULT_TOP = 10
MAX_CALLS_PER_RUN = 500
SHAPE_CHARS = 60

_ID = re.compile(r"\b(?:run|msg|call|out|sched|pr|issue|task|session)_[A-Za-z0-9]+\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?")
_HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
_PATH = re.compile(r"(?<![\w:/-])(?:~|\.{1,2})?/(?:[\w.@+-]+/)*[\w.@+-]*")
_LONG_NUM = re.compile(r"\b\d{4,}\b")
_WS = re.compile(r"\s+")
_SKIP_LEAD = {"cd", "echo", "export", "set", "true", "if", "then", "fi", "for",
              "while", "do", "done", "printf", "source", "."}

PATH_FIELDS = ("path", "file", "file_path", "filePath", "filename", "notebook_path", "target")
TEXT_FIELDS = ("command", "cmd", "script", "pattern", "query", "url", "prompt", "description")


def runtime_runs_dir(runtime_dir: Path | str) -> Path:
    return Path(runtime_dir) / "runs"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize(text: str, limit: int = SHAPE_CHARS) -> str:
    """Collapse volatile ids, paths and timestamps so habits cluster."""
    text = _UUID.sub("<uuid>", text)
    text = _ISO.sub("<ts>", text)
    text = _ID.sub("<id>", text)
    text = _HEX.sub("<hex>", text)
    text = _PATH.sub("<path>", text)
    text = _LONG_NUM.sub("<n>", text)
    text = _WS.sub(" ", text).strip()
    return text[:limit]


def _bash_head(command: str) -> str:
    """First meaningful command segment: verb plus one discriminating token."""
    for segment in re.split(r"&&|\|\||[;|]", command):
        tokens = segment.strip().split()
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens.pop(0)
        if not tokens or tokens[0] in _SKIP_LEAD or tokens[0].startswith("#"):
            continue
        head = [tokens[0]]
        for token in tokens[1:]:
            if token.startswith("-"):
                head.append(token)  # first flag distinguishes read vs mutate
                break
            head.append(token)
            break
        return normalize(" ".join(head))
    return "shell"


def _suffix(path: str) -> str:
    name = str(path).rsplit("/", 1)[-1]
    if "." in name:
        return "." + name.rsplit(".", 1)[-1][:8]
    return ""


def _pluck(args_text: str, key: str) -> str:
    """First string value for ``key`` in possibly truncated JSON args."""
    match = re.search(r'"%s"\s*:\s*"((?:\\.|[^"\\])*)' % re.escape(key), args_text)
    if not match:
        return ""
    try:
        return json.loads('"' + match.group(1) + '"')
    except ValueError:
        return match.group(1)


def shape_token(tool: str, args_text: str) -> str:
    """Stable ``tool:shape`` token for one tool call."""
    args = None
    if args_text:
        try:
            args = json.loads(args_text)
        except (TypeError, ValueError):
            args = None
    if isinstance(args, dict):
        if tool == "bash":
            command = next(
                (str(args[key]) for key in ("command", "cmd") if isinstance(args.get(key), str)),
                "",
            )
            return f"{tool}:{_bash_head(command)}"
        for key in PATH_FIELDS:
            if isinstance(args.get(key), str):
                return f"{tool}:<path>{_suffix(args[key])}"
        for key in TEXT_FIELDS:
            if isinstance(args.get(key), str) and args[key].strip():
                return f"{tool}:{normalize(args[key], 40)}"
    if args_text:
        # Trace previews are truncated at 400 chars, so the JSON may not parse.
        if tool == "bash":
            return f"{tool}:{_bash_head(_pluck(args_text, 'command') or args_text)}"
        for key in PATH_FIELDS:
            value = _pluck(args_text, key)
            if value:
                return f"{tool}:<path>{_suffix(value)}"
        for key in TEXT_FIELDS:
            value = _pluck(args_text, key)
            if value.strip():
                return f"{tool}:{normalize(value, 40)}"
    return f"{tool}:<args>"


def read_run_shapes(path: Path, cutoff: datetime | None) -> list[str]:
    """Ordered, loop-collapsed shape tokens for one run."""
    shapes: list[str] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("step") != "tool.start":
                    continue
                if cutoff is not None:
                    stamp = _parse_ts(entry.get("ts"))
                    if stamp is not None and stamp < cutoff:
                        continue
                token = shape_token(str(entry.get("tool") or "tool"), str(entry.get("args") or ""))
                if not shapes or shapes[-1] != token:
                    shapes.append(token)
                if len(shapes) >= MAX_CALLS_PER_RUN:
                    break
    except OSError:
        return []
    return shapes


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def agent_map(db_path: Path | None) -> dict[str, str]:
    """Best-effort run -> agent map from the runtime DB (read-only)."""
    if db_path is None or not db_path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute("SELECT id, agent FROM runs").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return {str(run): str(agent) for run, agent in rows if agent}


def _kebab(text: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return re.sub(r"-{2,}", "-", text)


def recipe_suggestion(agent: str, shapes: list[str], run_ids: list[str]) -> dict:
    """A proposed (never auto-added) SI-050 recipe for one cluster."""
    parts = [_kebab(shape.split(":", 1)[0] + "-" + shape.split(":", 1)[-1]) for shape in shapes]
    key = _kebab("repeat-" + "-".join(parts))[:80].strip("-")
    script = f"system/tools/repeats/{key}.sh"
    return {
        "recipe_key": key,
        "id": key,
        "area": "repetition",
        "when": (
            f"{agent} runs this {len(shapes)}-step sequence in {len(run_ids)} runs; "
            "replace with one script"
        ),
        "command": f"bash {script}",
        "output": "the same effect as the steps below, one compact invocation",
        "source": "agentsctl tools repeats; runs " + ", ".join(run_ids[:5])
        + (f" (+{len(run_ids) - 5} more)" if len(run_ids) > 5 else ""),
        "status": "proposed-only",
        "script": script,
        "steps": shapes,
        "run_ids": run_ids,
    }


def _grants(cluster_shapes: tuple[str, ...], accepted: list[list[str]]) -> bool:
    for shapes in accepted:
        if len(shapes) <= len(cluster_shapes):
            continue
        joined, target = "|" + "|".join(shapes) + "|", "|" + "|".join(cluster_shapes) + "|"
        if target in joined:
            return True
    return False


def _rotation(cluster_shapes: tuple[str, ...], accepted: list[list[str]]) -> bool:
    """Same-length cyclic rotation of an accepted sequence (one habit, one row)."""
    size = len(cluster_shapes)
    if size < 3:
        return False
    doubled = cluster_shapes * 2
    for shapes in accepted:
        if len(shapes) != size:
            continue
        if any(tuple(doubled[start : start + size]) == tuple(shapes) for start in range(size)):
            return True
    return False


def mine(
    runtime_dir: Path | str,
    *,
    days: int = DEFAULT_DAYS,
    min_runs: int = DEFAULT_MIN_RUNS,
    lengths: tuple[int, ...] = DEFAULT_LENGTHS,
    top: int = DEFAULT_TOP,
    now: datetime | None = None,
) -> dict:
    """Scan the corpus and return the reproducible cluster report."""
    runtime = Path(runtime_dir)
    runs_root = runtime_runs_dir(runtime)
    current = now or _now()
    cutoff = current - timedelta(days=max(1, int(days)))
    agents = agent_map(runtime / "db" / "agents.sqlite")

    run_shapes: dict[str, list[str]] = {}
    agents_seen: dict[str, str] = {}
    tool_calls = 0
    for events in sorted(runs_root.glob("*/events.jsonl")):
        run_id = events.parent.name
        shapes = read_run_shapes(events, cutoff)
        if not shapes:
            continue
        run_shapes[run_id] = shapes
        tool_calls += sum(1 for _ in shapes)
        agents_seen[run_id] = agents.get(run_id, "unknown")

    counters: dict[tuple[str, int, tuple[str, ...]], dict] = {}
    for run_id, shapes in run_shapes.items():
        agent = agents_seen[run_id]
        for size in lengths:
            if size < 2 or len(shapes) < size:
                continue
            for start in range(len(shapes) - size + 1):
                gram = tuple(shapes[start : start + size])
                entry = counters.setdefault(
                    (agent, size, gram),
                    {"runs": set(), "occurrences": 0, "first": None, "last": None},
                )
                entry["runs"].add(run_id)
                entry["occurrences"] += 1

    candidates = []
    for (agent, size, gram), entry in counters.items():
        runs = sorted(entry["runs"])
        if len(runs) < min_runs:
            continue
        replays = max(0, entry["occurrences"] - len(runs))
        score = len(runs) * max(1, replays)
        candidates.append(
            {
                "agent": agent,
                "length": size,
                "shape": list(gram),
                "runs": len(runs),
                "replays": replays,
                "occurrences": entry["occurrences"],
                "score": score,
                "run_ids": runs,
            }
        )

    # Prefer the longer, equally-supported sequence so one habit is one cluster.
    candidates.sort(key=lambda item: (-item["length"], -item["score"], -item["runs"], item["shape"]))
    clusters: list[dict] = []
    accepted: list[list[str]] = []
    for item in candidates:
        if _grants(tuple(item["shape"]), accepted):
            continue
        if _rotation(tuple(item["shape"]), accepted):
            continue
        accepted.append(item["shape"])
        clusters.append(item)
    clusters.sort(key=lambda item: (-item["score"], -item["runs"], -item["length"], item["shape"]))
    clusters = clusters[: max(1, int(top))]
    taken: set[str] = set()
    for rank, cluster in enumerate(clusters, 1):
        cluster["rank"] = rank
        cluster["recipe"] = recipe_suggestion(
            cluster["agent"], cluster["shape"], cluster["run_ids"]
        )
        # SI-050 ids are kebab-case and unique; long shape keys get a suffix.
        base, suffix = cluster["recipe"]["id"][:72].strip("-"), 2
        key = base
        while key in taken:
            key = f"{base}-{suffix}"
            suffix += 1
        taken.add(key)
        cluster["recipe"]["id"] = cluster["recipe"]["recipe_key"] = key
        cluster["recipe"]["script"] = f"system/tools/repeats/{key}.sh"
        cluster["recipe"]["command"] = f"bash {cluster['recipe']['script']}"

    return {
        "version": REPEATS_VERSION,
        "days": days,
        "corpus": {
            "runtime": str(runtime),
            "runs": len(run_shapes),
            "tool_calls": tool_calls,
            "empty": not run_shapes,
        },
        "filters": {
            "min_runs": min_runs,
            "lengths": list(lengths),
            "top": top,
            "since": cutoff.isoformat().replace("+00:00", "Z"),
        },
        "clusters": clusters,
    }


def render(payload: dict) -> str:
    corpus = payload["corpus"]
    if corpus["empty"]:
        return (
            f"no tool events in the last {payload['days']}d "
            f"({corpus['runtime']}/runs); nothing to mine"
        )
    filters = payload["filters"]
    clusters = payload["clusters"]
    head = (
        f"{payload['days']}d corpus: {corpus['runs']} runs, {corpus['tool_calls']} tool steps; "
        f"{len(clusters)} clusters with >= {filters['min_runs']} runs"
    )
    if not clusters:
        return head + "\nno cross-run repetition above the threshold"
    width = max(len(cluster["agent"]) for cluster in clusters)
    lines = [head, f"{'#':>2} {'runs':>4} {'replays':>7} {'len':>3}  agent  shape"]
    for cluster in clusters:
        shape = " -> ".join(cluster["shape"])
        lines.append(
            f"{cluster['rank']:>2} {cluster['runs']:>4} {cluster['replays']:>7} "
            f"{cluster['length']:>3}  {cluster['agent']:<{width}}  {shape}"
        )
        lines.append(f"{'':>2}    recipe: {cluster['recipe']['command']}  (id: {cluster['recipe']['id']})")
    lines.append("")
    lines.append("suggestions only: add to tool_recipes.json when one is adopted (SI-050)")
    return "\n".join(lines)
