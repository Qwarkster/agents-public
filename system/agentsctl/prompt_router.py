"""Default-off router flag for the prompt builder v2 switch (Track 3 phase 3).

``AGENTS_PROMPT_BUILDER_V2`` selects which prompt composer answers a run:

* unset/``off`` (default): the legacy builder in :mod:`agentsctl.prompts` is
  returned unchanged; the v2 composer is not called.
* ``shadow``: both compose, the legacy prompt is returned unchanged, and one
  keys-and-hashes-only comparison line is appended to
  ``runtime/usage/shadow/prompt_builder_v2.jsonl`` (message id, agent,
  request kind, baseline/v2 prompt and split hashes, byte sizes, matched bool
  and truncation names - never prompt text, memory values or message bodies).
* ``on``: the pure v2 composer in :mod:`agentsctl.prompt_builder_v2` answers;
  a v2 exception returns the legacy prompt and appends one bounded
  ``router_fallback`` line to ``runtime/usage/shadow/router_fallback.jsonl``.

The router is the only place the flag is read; no ``org.json`` key is added and
the legacy builder stays in the tree until a later retire PR.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from . import prompt_builder_v2, shadow
from .prompt_blocks import CACHE_BREAKPOINT

ENV_FLAG = "AGENTS_PROMPT_BUILDER_V2"
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
STAGE = shadow.STAGE_PROMPT_BUILDER_V2
_OFF_VALUES = frozenset({"", "off", "false", "0", "no"})
_SHADOW_VALUES = frozenset({"shadow", "audit", "warn", "warning"})
_ON_VALUES = frozenset({"on", "true", "1", "yes", "enforce"})


def flag_mode(env: dict | None = None) -> str:
    """Normalized router mode; unknown or unset values default to off."""
    source = os.environ if env is None else env
    raw = str(source.get(ENV_FLAG) or "").strip().lower()
    if raw in _OFF_VALUES:
        return MODE_OFF
    if raw in _SHADOW_VALUES:
        return MODE_SHADOW
    if raw in _ON_VALUES:
        return MODE_ON
    return MODE_OFF


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _split_hashes(prompt: str) -> dict[str, str]:
    head, _sep, tail = prompt.partition(CACHE_BREAKPOINT)
    return {
        "static_sha256": _sha256(head),
        "tail_sha256": _sha256(tail),
    }


def shadow_record(
    *,
    legacy: str,
    candidate: prompt_builder_v2.PromptResult | None,
    agent: str = "",
    message_id: str = "",
    request_kind: str = "",
    error: str = "",
) -> dict:
    """Build one keys-and-hashes-only shadow comparison row."""
    baseline_bytes = len(legacy.encode("utf-8"))
    record = {
        "agent": str(agent or ""),
        "message_id": str(message_id or ""),
        "request_kind": str(request_kind or ""),
        "baseline_sha256": _sha256(legacy),
        "baseline_bytes": baseline_bytes,
        "baseline_split": _split_hashes(legacy),
        "matched": False,
    }
    if candidate is None:
        record["v2_sha256"] = ""
        record["v2_bytes"] = 0
        record["v2_split"] = {}
        record["truncated"] = []
        if error:
            record["error"] = error
        return record
    v2_text = candidate.text
    record.update(
        {
            "v2_sha256": _sha256(v2_text),
            "v2_bytes": len(v2_text.encode("utf-8")),
            "v2_split": _split_hashes(v2_text),
            "truncated": list(candidate.truncated),
            "matched": not error and legacy == v2_text,
        }
    )
    if error:
        record["error"] = error
    return record


def decide(
    *,
    legacy: str,
    blocks,
    home: Path | str | None,
    agent: str = "",
    message_id: str = "",
    request_kind: str = "",
    env: dict | None = None,
    budgets: dict[str, int] | None = None,
) -> str:
    """Route one composed prompt according to the default-off flag.

    ``blocks`` is a :class:`PromptBlocks` or a zero-arg callable returning one;
    a callable is only invoked after the flag says non-off, so the default path
    never renders or composes the v2 blocks. ``budgets`` optionally overrides
    per-block byte budgets (for example ``prompt.preflight_bytes``) so the v2
    composer matches the legacy block caps byte-for-byte.
    """
    mode = flag_mode(env)
    if mode == MODE_OFF:
        return legacy
    error = ""
    candidate: prompt_builder_v2.PromptResult | None = None
    try:
        resolved = blocks() if callable(blocks) else blocks
        candidate = prompt_builder_v2.compose(resolved, budgets)
    except Exception as exc:  # shadow never changes the delivered prompt
        error = type(exc).__name__
    if mode == MODE_ON:
        if candidate is not None and not error:
            return candidate.text
        shadow.record_router_fallback(
            home,
            router="prompt",
            shadow_stage=STAGE,
            error=error or "EmptyCandidate",
            agent=agent,
            message_id=message_id,
        )
        return legacy
    record = shadow_record(
        legacy=legacy,
        candidate=candidate,
        agent=agent,
        message_id=message_id,
        request_kind=request_kind,
        error=error,
    )
    if home is not None:
        shadow.write_record(Path(home), STAGE, record)
    return legacy
