"""Host-local sticky notes store behind ``GET/PUT /api/notes``.

The document is one JSON file in the host's gitignored runtime dir
(``runtime/notes.json``) because the store is deliberately site-local: the
notes belong to *this* panel on *this* host, so a note written on one machine
appears when the panel is opened from another machine against the same
``:8787``. There is no peer replication, no sync and no network storage -- two
hosts keep two independent files.

Writes are rev-checked (lost-update protection), capped, and atomic: the
document is rendered into a same-directory temp file and published with
``os.replace``, so a reader never sees a torn file and a crash leaves either
the old document or the new one.

Caps (reject, never truncate): 50 notes, 8 KiB per note body, 128 KiB for the
serialized document that lands on disk.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from . import db

ENDPOINT = "/api/notes"
STATE_NAME = "notes.json"

MAX_NOTES = 50
MAX_BODY_BYTES = 8 * 1024
MAX_DOC_BYTES = 128 * 1024
MAX_ID_CHARS = 128

_LOCK = threading.Lock()


class NotesError(Exception):
    """Refusal that maps 1:1 onto an HTTP response for the panel."""

    def __init__(self, status: int, payload: dict):
        super().__init__(str(payload.get("error") or status))
        self.status = status
        self.payload = payload


def store_path(settings) -> Path:
    return Path(settings.runtime_dir) / STATE_NAME


def empty_document() -> dict:
    return {"notes": [], "rev": 0, "saved_at": None}


def _corrupt(path: Path, detail: str) -> NotesError:
    return NotesError(
        503,
        {
            "error": "notes_store_corrupt",
            "detail": f"{path} is not a valid notes document ({detail}); "
            "file left untouched for recovery",
        },
    )


def load(settings) -> dict:
    """Read the stored document, or the empty one when nothing was written yet.

    A corrupt file is reported as ``503 notes_store_corrupt`` and never
    overwritten: silently starting from an empty document would destroy the
    only copy of notes the human may still be able to recover.
    """
    path = store_path(settings)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_document()
    except OSError as exc:
        raise NotesError(
            503, {"error": "notes_store_unreadable", "detail": f"{path}: {exc}"}
        ) from exc
    if not raw.strip():
        return empty_document()
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise _corrupt(path, str(exc)) from exc
    if not isinstance(document, dict):
        raise _corrupt(path, "top level is not an object")
    notes = document.get("notes")
    rev = document.get("rev")
    saved_at = document.get("saved_at")
    if not isinstance(notes, list) or not isinstance(rev, int) or isinstance(rev, bool):
        raise _corrupt(path, "notes/rev have the wrong shape")
    if rev < 0 or saved_at is not None and not isinstance(saved_at, str):
        raise _corrupt(path, "rev/saved_at have the wrong shape")
    for note in notes:
        if not isinstance(note, dict) or not isinstance(note.get("id"), str) or not note["id"]:
            raise _corrupt(path, "a note is missing its id")
    return {"notes": notes, "rev": rev, "saved_at": saved_at}


def _write(settings, document: dict) -> None:
    path = store_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _render(document)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:  # make the rename itself durable; best effort on exotic filesystems
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:  # pragma: no cover - platform dependent
        pass


def _render(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def _bad(message: str) -> NotesError:
    return NotesError(400, {"error": message})


def _too_large(message: str) -> NotesError:
    return NotesError(413, {"error": message})


def _timestamp(value) -> str | None:
    """Return an ISO-8601 string unchanged, or ``None`` when it is not one."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    probe = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        datetime.fromisoformat(probe)
    except ValueError:
        return None
    return text


def clean_note(index: int, note) -> dict:
    if not isinstance(note, dict):
        raise _bad(f"note {index} must be an object")
    note_id = note.get("id")
    if not isinstance(note_id, str) or not note_id.strip():
        raise _bad(f"note {index} is missing its id")
    note_id = note_id.strip()
    if len(note_id) > MAX_ID_CHARS:
        raise _bad(f"note {index} id is {len(note_id)} chars; cap {MAX_ID_CHARS}")
    title = note.get("title", "")
    if not isinstance(title, str):
        raise _bad(f"note {note_id} title must be a string")
    body = note.get("body", "")
    if not isinstance(body, str):
        raise _bad(f"note {note_id} body must be a string")
    raw_updated = note.get("updated_at")
    if raw_updated is None:
        updated_at = db.iso()
    else:
        updated_at = _timestamp(raw_updated)
        if updated_at is None:
            raise _bad(f"note {note_id} updated_at must be an ISO-8601 string")
    return {"id": note_id, "title": title, "body": body, "updated_at": updated_at}


def _validate(payload: dict) -> tuple[list[dict], int]:
    notes = payload.get("notes")
    if not isinstance(notes, list):
        raise _bad("notes must be a list")
    rev = payload.get("rev")
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise _bad("rev must be an integer")
    cleaned = []
    seen = set()
    for index, note in enumerate(notes):
        item = clean_note(index, note)
        if item["id"] in seen:
            raise _bad(f"duplicate note id {item['id']}")
        seen.add(item["id"])
        cleaned.append(item)
    return cleaned, rev


def save(settings, payload: dict) -> dict:
    """Validate, rev-check and persist the client's document, returning it."""
    notes, client_rev = _validate(payload)
    with _LOCK:
        current = load(settings)
        if client_rev != current["rev"]:
            raise NotesError(
                409,
                {
                    "error": "rev_mismatch",
                    "notes": current["notes"],
                    "rev": current["rev"],
                    "saved_at": current["saved_at"],
                },
            )
        if len(notes) > MAX_NOTES:
            raise _too_large(f"too many notes: {len(notes)} > {MAX_NOTES}")
        for note in notes:
            size = len(note["body"].encode("utf-8"))
            if size > MAX_BODY_BYTES:
                raise _too_large(
                    f"note {note['id']} body is {size} bytes; cap {MAX_BODY_BYTES}"
                )
        document = {"notes": notes, "rev": current["rev"] + 1, "saved_at": db.iso()}
        if len(_render(document).encode("utf-8")) > MAX_DOC_BYTES:
            raise _too_large(
                f"document exceeds {MAX_DOC_BYTES} bytes; drop or shorten notes"
            )
        _write(settings, document)
        return document
