#!/usr/bin/env python3
"""Copilot CLI hook: hand queued runner notices to the model in-band.

Loaded from the repo-owned plugin (``system/cli_plugin``) via
``--plugin-dir`` on job-mode runs, and mirrored into the user hook directory
(``$COPILOT_HOME/hooks/agents-runner-notices.json``) because CLI 1.0.129 drops
plugin hooks when resuming a session with a custom agent. On every completed
or failed tool call it claims any notices the runner queued under
``$AGENTS_NOTICE_DIR``, appends a delivery record to
``../notice_deliveries.jsonl`` and prints one ``{"additionalContext": "..."}``
object. With no notices (or no env) it prints nothing and exits 0, so the tool
result is unchanged and a crashed hook never blocks a tool.

Fail-open contract: every path exits 0, the lock wait is bounded (an atomic
rename already makes claiming safe, so a lock timeout proceeds without the
lock), and the plugin/user hook command wraps the script with ``|| true``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

MAX_CONTEXT_BYTES = 8000
#: Longest wait for the notice-dir lock; lock contention must not hang a hook.
LOCK_TIMEOUT_SECONDS = 1.0
LOCK_POLL_SECONDS = 0.02


def _notice_dir() -> Path | None:
    raw = (os.environ.get("AGENTS_NOTICE_DIR") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    try:
        return path if path.is_dir() else None
    except OSError:
        return None


def _claim(directory: Path) -> list[dict]:
    """Take every pending notice once. Each file is claimed by atomic rename."""
    items: list[dict] = []
    try:
        names = sorted(p for p in directory.iterdir() if p.suffix == ".json")
    except OSError:
        return items
    for path in names:
        claim = path.with_name(f"{path.name}.claiming.{os.getpid()}")
        try:
            os.replace(path, claim)
        except OSError:
            continue
        try:
            raw = claim.read_text(encoding="utf-8")
        except OSError:
            raw = ""
        finally:
            try:
                claim.unlink()
            except OSError:
                pass
        try:
            doc = json.loads(raw)
        except ValueError:
            continue
        if isinstance(doc, dict) and str(doc.get("text") or "").strip():
            items.append(doc)
    return items


def _context_text(items: list[dict]) -> str:
    parts = []
    for item in items:
        actor = str(item.get("actor") or "runner")
        text = str(item.get("text") or "").strip()
        if text:
            parts.append(f"[runner notice: {actor}]\n{text}")
    text = "\n\n".join(parts)
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_CONTEXT_BYTES:
        text = encoded[:MAX_CONTEXT_BYTES].decode("utf-8", "ignore")
    return text


def _record_delivery(directory: Path, items: list[dict]) -> None:
    target = directory.parent / "notice_deliveries.jsonl"
    try:
        with target.open("a", encoding="utf-8") as handle:
            for item in items:
                handle.write(
                    json.dumps(
                        {
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "actor": str(item.get("actor") or "runner"),
                            "kind": item.get("kind"),
                            "text": str(item.get("text") or ""),
                            "bytes": len(str(item.get("text") or "").encode("utf-8")),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
    except OSError:
        pass


def _claim_lock(directory: Path, timeout: float = LOCK_TIMEOUT_SECONDS):
    """Best-effort lock with a bounded wait; None means proceed without it."""
    try:
        import fcntl
    except Exception:
        return None
    try:
        handle = open(directory / ".lock", "w")
    except Exception:
        return None
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(LOCK_POLL_SECONDS)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass
    return None


def main() -> int:
    # Consume the hook payload first so the CLI never blocks on a full pipe,
    # even when there is nothing to deliver.
    try:
        sys.stdin.read()
    except Exception:
        pass
    directory = _notice_dir()
    if directory is None:
        return 0
    lock = _claim_lock(directory)
    try:
        items = _claim(directory)
        if not items:
            return 0
        context = _context_text(items)
        if not context:
            return 0
        _record_delivery(directory, items)
        print(json.dumps({"additionalContext": context}, ensure_ascii=False))
        return 0
    except Exception:
        # A hook failure must never change the tool result.
        return 0
    finally:
        if lock is not None:
            try:
                lock.close()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        raise SystemExit(0)
