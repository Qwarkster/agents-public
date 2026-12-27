"""Per-run notice queue for in-band delivery to job-mode CLI children.

A job-mode child gets its prompt on stdin and the runner closes the pipe, so
mid-run ``session.warning`` notices (turn budget at N-2, loop guard, guard
denials, read nudges, hook context, post-edit lint, skill triggers) cannot be
steered through ACP. They are queued here as small JSON files under the run's
output directory instead, and the Copilot CLI plugin loaded with
``--plugin-dir`` (``system/cli_plugin``) claims them on ``postToolUse`` /
``postToolUseFailure`` and returns them as ``additionalContext`` for the model.

The queue lives under ``runtime/out/<run_id>/notices`` because that directory
is already granted to the child (``cli_add_dir_root``), so the hook can read
it inside the CLI sandbox. Delivery records are appended to
``runtime/out/<run_id>/notice_deliveries.jsonl`` and turned into
``session.steer`` events and steering rows by the runner as they arrive.

Delivery is opt-in through ``stop_policy.in_band_notices`` in ``org.json``
(env ``AGENTS_STOP_IN_BAND_NOTICES``); with the flag off the job path keeps
the previous ``delivery="trace_only"`` behaviour.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

#: Hook text cap; the CLI concatenates additionalContext for all hooks and
#: caps the combined value at 10 KB, so leave room for other hooks.
MAX_CONTEXT_BYTES = 8000
#: Longest single notice text kept in one queue file.
MAX_NOTICE_CHARS = 12000


def plugin_dir(settings) -> Path:
    """The repo-owned Copilot CLI plugin that delivers queued notices."""
    return Path(settings.home) / "system" / "cli_plugin"


def notices_dir(out_dir) -> Path:
    """The per-run directory the runner writes pending notices into."""
    return Path(out_dir) / "notices"


def deliveries_path(notice_dir) -> Path:
    """Where the CLI hook records each notice it handed to the model."""
    return Path(notice_dir).parent / "notice_deliveries.jsonl"


def enqueue(
    notice_dir,
    *,
    actor: str,
    text: str,
    kind: str | None = None,
    extra: dict | None = None,
) -> bool:
    """Queue one notice atomically. Never raises; returns whether it landed."""
    body = str(text or "").strip()
    if not body:
        return False
    try:
        directory = Path(notice_dir)
        directory.mkdir(parents=True, exist_ok=True)
        doc: dict = {
            "actor": str(actor or "runner"),
            "text": body[:MAX_NOTICE_CHARS],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if kind:
            doc["kind"] = str(kind)
        if extra:
            doc["data"] = dict(extra)
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.json"
        tmp = directory / f".{name}.tmp"
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, directory / name)
        return True
    except OSError:
        return False


class DeliveryTail:
    """Incremental reader for the hook's delivery log.

    The hook appends one JSON line per delivered notice. The runner polls this
    while reading the child's stream so the panel and DB see the delivery
    during the run, not only after it ends.
    """

    def __init__(self, notice_dir) -> None:
        self.path = deliveries_path(notice_dir)
        self._offset = 0

    def poll(self) -> list[dict]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size <= self._offset:
            return []
        try:
            with self.path.open("rb") as handle:
                handle.seek(self._offset)
                data = handle.read()
        except OSError:
            return []
        # Only advance past complete lines: the hook may still be writing one.
        end = data.rfind(b"\n")
        if end < 0:
            return []
        chunk = data[: end + 1]
        self._offset += len(chunk)
        items: list[dict] = []
        for raw in chunk.splitlines():
            try:
                doc = json.loads(raw)
            except ValueError:
                continue
            if isinstance(doc, dict):
                items.append(doc)
        return items
