"""SI-247/SI-249: keys-only shadow receipts for prompt/memory policy stages.

A shadow stage computes its proposed selection alongside the delivered one and
writes one JSONL line to ``runtime/usage/shadow/<stage>.jsonl``. The log holds
only keys, counts and a hashed control sample: fact values, summaries, message
bodies and prompt text never enter the file. Nothing here changes the prompt.

Stages: ``memory_value_ranking`` (SI-247), ``repo_map_relevance`` (SI-237),
``memory_injection_attribution`` (SI-145), ``verify_feedback`` (SI-229),
``guard_engine_v2`` (Track 3 guard engine shadow comparison, keys only) and
``prompt_builder_v2`` (Track 3 prompt builder baseline-vs-v2 hashes, no text) and
``runner_stages_v2`` (Track 3 runner stage legacy-vs-v2 decision hashes, no values)
and ``panel_static_v2`` (Track 4 split panel shell/assets equivalence hashes, no HTML) and
``metrics_v2`` (Track 4 legacy-vs-v2 metrics snapshot digests, no metric values)
and ``router_fallback`` (Track 4 on-mode v2 exception falling back to legacy;
see :func:`record_router_fallback`).
The memory_search keys-only log (``memory_search.jsonl``) feeds later-recall
scoring alongside shadow rows and memory DB updates.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

STAGE_MEMORY_VALUE_RANKING = "memory_value_ranking"
STAGE_REPO_MAP_RELEVANCE = "repo_map_relevance"
STAGE_MEMORY_INJECTION_ATTRIBUTION = "memory_injection_attribution"
STAGE_VERIFY_FEEDBACK = "verify_feedback"
STAGE_GUARD_ENGINE_V2 = "guard_engine_v2"
STAGE_PROMPT_BUILDER_V2 = "prompt_builder_v2"
STAGE_RUNNER_STAGES_V2 = "runner_stages_v2"
STAGE_EXPANSION_PROFILE = "expansion_profile"
STAGE_METRICS_V2 = "metrics_v2"
STAGE_PANEL_STATIC_V2 = "panel_static_v2"
STAGE_ROUTER_FALLBACK = "router_fallback"
KNOWN_STAGES = (
    STAGE_MEMORY_VALUE_RANKING,
    STAGE_REPO_MAP_RELEVANCE,
    STAGE_MEMORY_INJECTION_ATTRIBUTION,
    STAGE_VERIFY_FEEDBACK,
    STAGE_GUARD_ENGINE_V2,
    STAGE_PROMPT_BUILDER_V2,
    STAGE_RUNNER_STAGES_V2,
    STAGE_EXPANSION_PROFILE,
    STAGE_METRICS_V2,
    STAGE_PANEL_STATIC_V2,
    STAGE_ROUTER_FALLBACK,
)
# Memory stages whose later recall/re-teach is scored from memory_search and
# next-session traces (SI-249).
MEMORY_STAGES = (STAGE_MEMORY_VALUE_RANKING, STAGE_MEMORY_INJECTION_ATTRIBUTION)
SHADOW_DIRNAME = ("runtime", "usage", "shadow")
MEMORY_SEARCH_FILENAME = "memory_search.jsonl"
CONTROL_SAMPLE_MODULUS = 20  # pin a 5% hash sample of proposed-kept keys
DEFAULT_SINCE = "14d"
_SAFE_STAGE_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_KEY_NORMAL_RE = re.compile(r"[^a-z0-9]+")


def _normalize_key(value: object) -> str:
    return _KEY_NORMAL_RE.sub("-", str(value or "").casefold()).strip("-")


def shadow_log_path(home: Path, stage: str) -> Path:
    safe = _SAFE_STAGE_RE.sub("_", str(stage or "").strip()) or "stage"
    return Path(home).joinpath(*SHADOW_DIRNAME, f"{safe}.jsonl")


def key_id(scope: object, key: object) -> str:
    """Stable log identifier for one memory key (never a value)."""
    return f"{scope or 'shared'}:{key or ''}"


def key_hash(stage: str, scope: object, key: object) -> str:
    """Salted hash of a stage/scope/key, used for the control sample."""
    raw = f"{stage}\0{scope or ''}\0{_normalize_key(key)}"
    return hashlib.blake2b(raw.encode("utf-8"), digest_size=8).hexdigest()


def control_sample(stage: str, items: list[tuple[object, object]]) -> list[str]:
    """Deterministic hash sample (~5%) of proposed-kept (scope, key) pairs."""
    hashes = sorted({key_hash(stage, scope, key) for scope, key in items})
    if not hashes:
        return []
    size = max(1, (len(hashes) + CONTROL_SAMPLE_MODULUS - 1) // CONTROL_SAMPLE_MODULUS)
    return hashes[:size]


def write_record(home: Path, stage: str, record: dict) -> bool:
    """Append one keys-only shadow line. Best effort; never raises."""
    try:
        path = shadow_log_path(home, stage)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = dict(record)
        line.setdefault(
            "ts",
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        line["stage"] = str(stage)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        return True
    except Exception:
        return False


_ROUTER_FALLBACK_FIELD_MAX = 96


def _bounded_field(value: object, limit: int = _ROUTER_FALLBACK_FIELD_MAX) -> str:
    return " ".join(str(value or "").split())[:limit]


def record_router_fallback(
    home: Path | str | None,
    *,
    router: str,
    shadow_stage: str,
    error: str,
    agent: str = "",
    message_id: str = "",
    run_id: str = "",
    op: str = "",
) -> bool:
    """Append one bounded on-mode fallback-to-legacy record. Never raises.

    Every router in ``on`` mode still returns the legacy answer when the v2
    implementation raises; this writes one ``router_fallback`` line with the
    router name, exception class and short identifiers only - never prompt,
    event, result or metric payloads. Best effort, like :func:`write_record`.
    """
    if home is None:
        return False
    record = {
        "event": "on_fallback",
        "router": _bounded_field(router),
        "shadow_stage": _bounded_field(shadow_stage),
        "error": _bounded_field(error),
        "agent": _bounded_field(agent),
        "message_id": _bounded_field(message_id),
        "run_id": _bounded_field(run_id),
    }
    if op:
        record["op"] = _bounded_field(op)
    return write_record(Path(home), STAGE_ROUTER_FALLBACK, record)


def read_records(home: Path, stage: str) -> list[dict]:
    """Read the stage's shadow log, skipping malformed lines."""
    path = shadow_log_path(home, stage)
    records: list[dict] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    return records


def parse_since_days(value: object, now: datetime, default: float = 14.0) -> float:
    """Parse ``14d``/``12h``/``2w`` or an ISO date into a positive day span."""
    text = str(value or "").strip().lower()
    if not text:
        return default
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dhw])", text)
    if match:
        amount = float(match.group(1))
        unit = match.group(2)
        factor = {"h": 1 / 24, "d": 1.0, "w": 7.0}[unit]
        return max(0.01, amount * factor)
    try:
        moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid --since value: {value!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    days = (now - moment).total_seconds() / 86400
    if days <= 0:
        raise ValueError(f"--since must be in the past: {value!r}")
    return days


def split_id(value: object) -> tuple[str, str]:
    """Split a log ``scope:key`` identifier; default scope is shared."""
    text = str(value or "")
    if ":" in text:
        scope, key = text.split(":", 1)
        return scope or "shared", key
    return "shared", text


def window_start(now: datetime, days: float) -> datetime:
    return now - timedelta(days=days)


def memory_search_log_path(home: Path) -> Path:
    """Keys-only recall log written by memory_search calls (SI-249)."""
    return Path(home).joinpath(*SHADOW_DIRNAME, MEMORY_SEARCH_FILENAME)


def record_memory_search(
    home: Path,
    agent: object,
    results: list[dict],
    *,
    session: str = "",
    message_id: str = "",
    source: str = "memory_search",
) -> bool:
    """Append one keys-only recall line for a memory_search result. Never raises.

    Only ``scope:key`` identifiers and their count are written: never a value,
    query, summary or body. Best effort, like :func:`write_record`.
    """
    keys: list[str] = []
    for item in results or []:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if key in (None, ""):
            continue
        keys.append(key_id(item.get("scope"), key))
    keys = sorted(dict.fromkeys(keys))
    if not keys:
        return False
    try:
        path = memory_search_log_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": str(source or "memory_search"),
            "agent": str(agent or ""),
            "session": str(session or ""),
            "message_id": str(message_id or ""),
            "count": len(keys),
            "keys": keys,
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        return True
    except Exception:
        return False


def read_memory_search(home: Path) -> list[dict]:
    """Read the keys-only memory_search recall log, skipping malformed lines."""
    path = memory_search_log_path(home)
    records: list[dict] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    return records


def record_verify_feedback(
    home: Path,
    *,
    agent: object,
    session: str = "",
    message_id: str = "",
    current_model: str | None,
    proposed_model: str | None,
) -> bool:
    """Log the proposed SI-229 verify-feedback model choice, keys only.

    The delivered feedback turn keeps its current model: this only records what
    a configured ``policies.result_verify.feedback_model`` would select and
    whether that would change the choice.
    """
    stage = STAGE_VERIFY_FEEDBACK
    current = str(current_model or "default")
    proposed = str(proposed_model or current)
    current_ids = [key_id(stage, f"model:{current}")]
    proposed_ids = [key_id(stage, f"model:{proposed}")]
    dropped = sorted(set(current_ids) - set(proposed_ids))
    added = sorted(set(proposed_ids) - set(current_ids))
    control = control_sample(stage, [(stage, f"model:{proposed}")])
    return write_record(
        home,
        stage,
        {
            "agent": str(agent or ""),
            "session": str(session or ""),
            "message_id": str(message_id or ""),
            "would_change": bool(dropped or added),
            "would_add": len(added),
            "would_drop": len(dropped),
            "kept": len(current_ids),
            "proposed_kept": len(proposed_ids),
            "keys": current_ids,
            "proposed_keys": proposed_ids,
            "dropped": dropped,
            "added": added,
            "control_sample": control,
        },
    )
