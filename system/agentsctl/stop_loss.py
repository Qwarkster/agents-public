"""Per-run stop-loss (SI-060 phase 2): bound runaway fresh input, default OFF.

"Fresh input" is the same measure phase 1 used (``run_length_stats.py``)::

    inputTokens - cacheReadTokens - cacheWriteTokens

``inputTokens`` is the provider's total prompt count and already contains the
cache reads/writes, so the subtraction leaves the tokens the run actually paid
full price for. The approved advisory threshold is 200,000 tokens (ceil of
2.5x the 7d p95, 72,537).

The guard is opt-in and has three states:

* **disabled** -- no ``stop_loss`` block, or a malformed one. The runner does
  not even observe the run, so nothing is written for any usage.
* **advisory** -- an explicit block with ``enforce: false``. A crossing writes
  one advisory line in the run directory and lets the run continue.
* **enforcing** -- ``enforce: true``. A crossing marks the run failed with the
  ``budget_exhausted`` taxonomy class and is not retried.

Only real JSON booleans arm the guard: ``bool("false")`` is true, so a string
``enforce`` value is treated as a malformed (disabled) config.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

DEFAULT_THRESHOLD_TOKENS = 200_000
ADVISORY_FILE = "stop-loss.log"

OFF = "off"
DISABLED = "disabled"
UNDER = "under"
ADVISORY = "advisory"
STOP = "stop"


@dataclass(frozen=True)
class StopLossConfig:
    """Resolved guard settings. ``enabled=False`` is the unconfigured default.

    ``enabled=True, enforce=False`` is the explicit advisory opt-in. Nothing
    can be armed without ``enabled``; ``enforce=True`` implies it.
    """

    enabled: bool = False
    enforce: bool = False
    threshold_tokens: int = DEFAULT_THRESHOLD_TOKENS

    def __post_init__(self) -> None:
        try:
            threshold = int(self.threshold_tokens)
        except (TypeError, ValueError):
            threshold = 0
        enforce = self.enforce if isinstance(self.enforce, bool) else False
        enabled = self.enabled if isinstance(self.enabled, bool) else False
        # A non-positive threshold cannot be crossed. Treat it as the
        # unconfigured org: disabled, so no advisory is written for every run.
        if threshold <= 0:
            enabled = enforce = False
        if enforce:
            enabled = True
        object.__setattr__(self, "threshold_tokens", threshold)
        object.__setattr__(self, "enabled", enabled)
        object.__setattr__(self, "enforce", enforce)


@dataclass(frozen=True)
class Decision:
    """Outcome of one observation; ``action`` is the public contract."""

    action: str
    observed: int
    threshold: int
    run_id: str | None = None
    message: str = ""
    error: str | None = None


def config_from_org(org: object) -> StopLossConfig:
    """Read the optional ``stop_loss`` block.

    Absent -- or malformed in any way -- is the unconfigured org: disabled, so
    no observation, no log line, no stop.
    """
    raw = org.get("stop_loss") if isinstance(org, dict) else None
    if not isinstance(raw, dict):
        return StopLossConfig()
    enforce = raw.get("enforce", False)
    if not isinstance(enforce, bool):
        # bool("false") is True; never arm the guard from a string.
        return StopLossConfig()
    raw_threshold = raw.get("threshold_tokens", raw.get("threshold", DEFAULT_THRESHOLD_TOKENS))
    if isinstance(raw_threshold, bool):
        return StopLossConfig()
    try:
        threshold = int(raw_threshold)
    except (TypeError, ValueError):
        return StopLossConfig()
    if threshold <= 0:
        # observed >= 0 would always cross and advisory-write every run.
        return StopLossConfig()
    return StopLossConfig(enabled=True, enforce=enforce, threshold_tokens=threshold)


def load_config_file(path: Path | str) -> StopLossConfig:
    """Load the guard block from one config file; missing/malformed is OFF."""
    try:
        return config_from_org(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return StopLossConfig()


def load_config(home: Path | str) -> StopLossConfig:
    """Load ``<home>/system/config/org.json`` (no ``AGENTS_ORG_CONFIG``)."""
    return load_config_file(Path(home) / "system" / "config" / "org.json")


def config_for(settings) -> StopLossConfig:
    """Resolve the guard for a runner ``Settings``.

    ``Settings.org_config_path`` honours ``AGENTS_ORG_CONFIG``; using it keeps
    the guard on the same registry the rest of the runner reads.
    """
    path = getattr(settings, "org_config_path", None)
    if path is not None:
        return load_config_file(path)
    home = getattr(settings, "home", None)
    return load_config(home) if home is not None else StopLossConfig()


def _number(usage: object, *keys: str) -> int:
    for key in keys:
        value = usage.get(key) if isinstance(usage, dict) else None
        if isinstance(value, (int, float)):
            return max(0, int(value))
    return 0


def fresh_input_tokens(usage: object) -> int:
    """Fresh input for one usage record or one summarised token dict.

    Accepts both the provider record (``inputTokens``/``cacheReadTokens``/
    ``cacheWriteTokens``) and the runner's summary (``input``/``cache_read``/
    ``cache_write``) so callers do not have to normalise first.
    """
    total = _number(usage, "inputTokens", "input")
    return max(0, total - _number(usage, "cacheReadTokens", "cache_read") - _number(usage, "cacheWriteTokens", "cache_write"))


def file_logger(path: Path | str, run_id: str | None = None):
    """Return a logging callable that appends one line per advisory crossing."""

    def log(text: str) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write((text if run_id is None else f"[{run_id}] {text}") + "\n")

    return log


class StopLoss:
    """Track one run's largest fresh-input reading and decide what to do.

    ``observe`` is idempotent per outcome: the advisory line is written once
    and a stop is reported once, so repeated readings of the same cumulative
    usage cannot spam the log or the run error.
    """

    def __init__(self, config: StopLossConfig, run_id: str | None = None, *, log=None):
        self.config = config
        self.run_id = run_id
        self.log = log
        self.observed = 0
        self._advised = False
        self._stopped = False

    def observe(self, usage: object) -> Decision:
        observed = fresh_input_tokens(usage)
        self.observed = max(self.observed, observed)
        threshold = int(self.config.threshold_tokens)
        if not self.config.enabled:
            return Decision(DISABLED, self.observed, threshold, self.run_id)
        crossed = self.observed >= threshold

        if crossed and self.config.enforce:
            if self._stopped:
                return Decision(OFF, self.observed, threshold, self.run_id)
            self._stopped = True
            message = (
                (f"run {self.run_id}: " if self.run_id else "")
                + f"run stop-loss: budget_exhausted after {self.observed:,} fresh input "
                f"tokens crossed the {threshold:,}-token threshold"
            )
            return Decision(STOP, self.observed, threshold, self.run_id, message, message)

        if crossed:
            if self._advised:
                return Decision(OFF, self.observed, threshold, self.run_id)
            self._advised = True
            message = (
                f"run stop-loss advisory: {self.observed:,} fresh input tokens would have "
                f"crossed the {threshold:,}-token threshold; enforcement is off"
            )
            if self.log is not None:
                self.log(message)
            return Decision(ADVISORY, self.observed, threshold, self.run_id, message)

        return Decision(OFF if not self.config.enforce else UNDER, self.observed, threshold, self.run_id)
