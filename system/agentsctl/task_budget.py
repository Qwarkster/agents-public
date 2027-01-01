"""Per-task token budget (SI-168).

``limits.task_budget_tokens`` (default 0 = off) caps the provider tokens spent
by a whole task thread, not one run: every run whose message shares the task's
``root_id`` counts, including retries and child runs. When enabled:

* the prompt volatile tail carries one countdown line,
  ``Task budget remaining: N tokens``, so the cached static prefix is untouched;
* at the next tool boundary, a run whose root total has reached the limit stops
  with a written checkpoint and ``stop_cause=task_budget``.

Tokens are counted with :func:`agentsctl.metrics.token_split`'s canonical
``total`` (provider total input, output and reasoning, cache hits counted once
inside input). Precedence for the limit: ``limits.task_budget_tokens`` in
``org.json``, then ``AGENTS_TASK_BUDGET_TOKENS``, then off. Zero or unset adds
no prompt bytes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_TASK_BUDGET_TOKENS = 0
ENV_LIMIT = "AGENTS_TASK_BUDGET_TOKENS"


def _non_negative(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _read_limits(settings) -> dict:
    path = getattr(settings, "org_config_path", None)
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    limits = data.get("limits")
    return limits if isinstance(limits, dict) else {}


def limit_for(settings=None, org=None) -> int:
    """Resolve the task token cap; 0 means the budget is off."""
    limits = getattr(org, "limits", None) if org is not None else None
    value = _non_negative(limits.get("task_budget_tokens")) if isinstance(limits, dict) else None
    if value is None and settings is not None:
        value = _non_negative(_read_limits(settings).get("task_budget_tokens"))
    if value is None:
        value = _non_negative(os.environ.get(ENV_LIMIT))
    if value is None:
        return DEFAULT_TASK_BUDGET_TOKENS
    return value


def tokens_used(tokens: dict | None) -> int:
    """Canonical total tokens for one run's stored ``tokens_json``."""
    from . import metrics_shared

    return int(metrics_shared.token_split(tokens if isinstance(tokens, dict) else {})["total"])


def root_tokens(conn, root_id: str | None) -> int:
    """Tokens already spent by every run whose message shares ``root_id``."""
    if conn is None or not root_id:
        return 0
    try:
        rows = conn.execute(
            "SELECT r.tokens_json FROM runs r "
            "JOIN messages m ON m.id = r.message_id WHERE m.root_id = ?",
            (root_id,),
        ).fetchall()
    except Exception:
        return 0
    total = 0
    for row in rows:
        raw = row[0]
        try:
            data = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except (TypeError, ValueError):
            data = None
        total += tokens_used(data if isinstance(data, dict) else {})
    return total


def countdown_line(remaining: int) -> str:
    return f"Task budget remaining: {max(0, int(remaining))} tokens"


def prompt_block(remaining: int) -> str:
    """Volatile-tail block; empty prefix/suffix when off is decided by caller."""
    return f"\n{countdown_line(remaining)}\n"


def event_usage_tokens(event: dict) -> int:
    """Token total carried by one event's usage payload, when present."""
    if not isinstance(event, dict):
        return 0
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    if usage is None and isinstance(event.get("usage"), dict):
        usage = event["usage"]
    if not isinstance(usage, dict):
        return 0
    normalized = {
        "inputTokens": usage.get("inputTokens", usage.get("input_tokens", 0)),
        "outputTokens": usage.get("outputTokens", usage.get("output_tokens", 0)),
        "reasoningTokens": usage.get("reasoningTokens", usage.get("thoughtTokens", 0)),
    }
    return tokens_used(normalized)


class TaskBudget:
    """Root-task token guard: count prior spend and stop at a tool boundary."""

    def __init__(self, limit: int, spent: int = 0) -> None:
        self.limit = max(0, int(limit or 0))
        self.spent = max(0, int(spent or 0))
        self.hit = False
        self.used_at_stop: int | None = None

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.spent) if self.enabled else 0

    def observe(self, event: dict, *, extra_tokens: int = 0) -> str | None:
        """Return ``"stop"`` at the next tool boundary once spend reaches limit."""
        if not self.enabled or self.hit:
            return None
        if str((event or {}).get("type") or "") != "tool.execution_start":
            return None
        used = self.spent + max(0, int(extra_tokens or 0))
        if used >= self.limit:
            self.hit = True
            self.used_at_stop = used
            return "stop"
        return None

    def detail(self, *, extra_tokens: int = 0) -> dict:
        used = self.spent + max(0, int(extra_tokens or 0))
        if self.used_at_stop is not None:
            used = self.used_at_stop
        return {
            "limit": self.limit,
            "spent": used,
            "remaining": max(0, self.limit - used),
        }
