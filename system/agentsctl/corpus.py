"""Read-only decision-point corpus extractor (Track 2 deliverable 1).

The differential harness replays the three decisions the runner makes from real
history, one JSONL file per decision point:

``guard``   tool call (``tool.execution_start``) -> guard decision
            (``tool.denied`` / ``guard.routed`` / allowed)
``prompt``  recorded message -> assembled prompt (the full ``user.message``
            prompt in ``runtime/transcripts``, identified by hash and size)
``result``  a failed run's recorded events/error -> failure class from
            :func:`agentsctl.metrics.classify_error`

Every file records its count, date range and JSONL sha256 in ``manifest.json``;
the manifest itself carries a canonical sha256 so two runs over the same inputs
produce byte-identical output. The extractor opens the event store read-only
(``mode=ro``) and never writes the store, transcripts, or any runtime state;
output goes only under the corpus output directory (default
``runtime/corpus``).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import metrics_shared
from .failure_corpus import canonical_json, sha256 as canonical_sha256

CORPUS_VERSION = 1
DEFAULT_DAYS = 7
MIN_DAYS = 7
MANIFEST_NAME = "manifest.json"
DECISION_POINTS: tuple[str, ...] = ("guard", "prompt", "result")
CORPUS_FILES: dict[str, str] = {name: f"{name}.jsonl" for name in DECISION_POINTS}


class CorpusError(ValueError):
    """The extractor cannot read its inputs or cannot build the corpus."""


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_ts(value: datetime | None) -> str | None:
    if value is None:
        return None
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _manifest_sha256(manifest: dict) -> str:
    payload = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    return canonical_sha256(payload)


def _payload(raw) -> dict:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _open_db(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise CorpusError(f"event store not found: {path}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        if not _has_table(conn, "events") or not _has_table(conn, "runs"):
            conn.close()
            raise CorpusError(f"event store has no events/runs table: {path}")
        return conn
    except sqlite3.Error as exc:
        raise CorpusError(f"cannot read event store {path}: {exc}") from exc


def _window(latest: datetime | None, days: int) -> datetime | None:
    if latest is None:
        return None
    return latest - timedelta(days=days)


def _in_window(value: datetime | None, latest: datetime | None, cutoff: datetime | None) -> bool:
    if latest is None or cutoff is None:
        return True
    if value is None:
        return False
    return cutoff <= value <= latest


def _sort_records(records: list[dict], key: str = "key") -> list[dict]:
    floor = datetime.min.replace(tzinfo=timezone.utc)

    def order(record: dict):
        parsed = _parse_ts(record.get("ts")) or floor
        return (parsed, str(record.get(key) or ""))

    return sorted(records, key=order)


def _decision_event(row) -> tuple[tuple[str, str], dict] | None:
    payload = _payload(row["payload"])
    data = payload.get("data")
    if not isinstance(data, dict):
        data = {}
    call_id = data.get("toolCallId")
    if not isinstance(call_id, str) or not call_id:
        return None
    kind = row["type"]
    if kind == "tool.denied":
        output = {
            "decision": "deny",
            "rule": data.get("rule"),
            "reason": data.get("reason"),
            "hook": data.get("hook"),
        }
    else:
        output = {
            "decision": "route",
            "rule": data.get("rule"),
            "route": data.get("route"),
            "verb": data.get("verb"),
            "cap": data.get("cap"),
            "reason": data.get("reason"),
        }
    return (str(row["run_id"]), call_id), output


def _extract_guard(conn: sqlite3.Connection, days: int) -> tuple[list[dict], dict]:
    decisions: dict[tuple[str, str], dict] = {}
    for row in conn.execute(
        "SELECT run_id, type, payload FROM events"
        " WHERE type IN ('tool.denied', 'guard.routed') ORDER BY id"
    ):
        parsed = _decision_event(row)
        if parsed is None:
            continue
        key, output = parsed
        previous = decisions.get(key)
        # A denial is the stronger decision if a call carries both events.
        if previous is None or (output["decision"] == "deny" and previous["decision"] != "deny"):
            decisions[key] = output

    starts: dict[tuple[str, str], dict] = {}
    for row in conn.execute(
        "SELECT run_id, ts, payload FROM events WHERE type = 'tool.execution_start' ORDER BY id"
    ):
        payload = _payload(row["payload"])
        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}
        call_id = data.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            continue
        key = (str(row["run_id"]), call_id)
        if key in starts:
            continue
        ts = row["ts"] or payload.get("timestamp")
        starts[key] = {
            "ts": ts,
            "parsed_ts": _parse_ts(ts),
            "tool": data.get("toolName"),
            "arguments": data.get("arguments"),
        }

    latest = max((item["parsed_ts"] for item in starts.values() if item["parsed_ts"]), default=None)
    cutoff = _window(latest, days)
    records: list[dict] = []
    for (run_id, call_id), start in starts.items():
        if not _in_window(start["parsed_ts"], latest, cutoff):
            continue
        records.append(
            {
                "decision_point": "guard",
                "key": f"{run_id}:{call_id}",
                "ts": start["ts"],
                "run_id": run_id,
                "tool_call_id": call_id,
                "input": {"tool": start["tool"], "arguments": start["arguments"]},
                "output": decisions.get((run_id, call_id)) or {"decision": "allow", "rule": None},
            }
        )
    return _sort_records(records), {"from": _format_ts(cutoff), "to": _format_ts(latest)}


def _run_id_from_transcript(path: Path) -> str:
    name = path.name
    if name.endswith(".jsonl"):
        name = name[: -len(".jsonl")]
    for suffix in ("-fallback", "-repair"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _event_id(event: dict) -> str:
    identifier = event.get("id")
    return identifier if isinstance(identifier, str) and identifier else ""


def _scan_transcripts(transcripts_dir: Path) -> tuple[list[dict], dict, dict]:
    """Collect prompt records plus per-run transcript result/session errors."""
    prompts: list[dict] = []
    results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    if not transcripts_dir.is_dir():
        return prompts, results, errors
    for path in sorted(transcripts_dir.glob("*.jsonl")):
        run_id = _run_id_from_transcript(path)
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                if (
                    '"user.message"' not in line
                    and '"result"' not in line
                    and '"session.error"' not in line
                ):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "user.message":
                    data = event.get("data")
                    if not isinstance(data, dict):
                        continue
                    content = data.get("content")
                    if not isinstance(content, str) or not content:
                        continue
                    ts = event.get("timestamp")
                    message_id = data.get("messageId") or ""
                    event_id = _event_id(event)
                    key = event_id or f"{run_id}:{ts}:{message_id}"
                    transformed = data.get("transformedContent")
                    prompts.append(
                        {
                            "key": key,
                            "ts": ts,
                            "parsed_ts": _parse_ts(ts),
                            "run_id": run_id,
                            "session_message_id": message_id,
                            "turn_id": data.get("turnId"),
                            "transcript_file": path.name,
                            "output": {
                                "prompt_sha256": _text_sha256(content),
                                "prompt_bytes": len(content.encode("utf-8")),
                                "transformed_sha256": (
                                    _text_sha256(transformed)
                                    if isinstance(transformed, str)
                                    else None
                                ),
                                "transformed_bytes": (
                                    len(transformed.encode("utf-8"))
                                    if isinstance(transformed, str)
                                    else None
                                ),
                            },
                        }
                    )
                elif kind == "result":
                    results[run_id] = {
                        "exit_code": event.get("exitCode"),
                        "ts": event.get("timestamp"),
                        "session_id": event.get("sessionId"),
                    }
                elif kind == "session.error":
                    data = event.get("data")
                    message = data.get("message") if isinstance(data, dict) else None
                    if isinstance(message, str) and message:
                        errors[run_id] = message
    return prompts, results, errors


def _inbox_messages(conn: sqlite3.Connection) -> dict[str, dict]:
    if not _has_table(conn, "messages"):
        return {}
    mapping: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT r.id AS run_id, m.id AS message_id, m.subject, m.body"
        " FROM runs r JOIN messages m ON m.id = r.message_id"
    ):
        body = row["body"]
        if not isinstance(body, str):
            body = ""
        mapping[str(row["run_id"])] = {
            "inbox_message_id": row["message_id"],
            "subject": row["subject"],
            "body_sha256": _text_sha256(body),
            "body_bytes": len(body.encode("utf-8")),
        }
    return mapping


def _extract_prompt(
    conn: sqlite3.Connection, days: int, transcripts_dir: Path
) -> tuple[list[dict], dict]:
    candidates, transcript_results, transcript_errors = _scan_transcripts(transcripts_dir)
    inbox = _inbox_messages(conn)
    latest = max((item["parsed_ts"] for item in candidates if item["parsed_ts"]), default=None)
    cutoff = _window(latest, days)
    records: list[dict] = []
    for item in candidates:
        if not _in_window(item["parsed_ts"], latest, cutoff):
            continue
        message = inbox.get(item["run_id"], {})
        records.append(
            {
                "decision_point": "prompt",
                "key": item["key"],
                "ts": item["ts"],
                "run_id": item["run_id"],
                "input": {
                    "inbox_message_id": message.get("inbox_message_id"),
                    "subject": message.get("subject"),
                    "body_sha256": message.get("body_sha256"),
                    "body_bytes": message.get("body_bytes"),
                    "session_message_id": item["session_message_id"],
                    "turn_id": item["turn_id"],
                    "transcript_file": item["transcript_file"],
                },
                "output": item["output"],
            }
        )
    return _sort_records(records), {
        "from": _format_ts(cutoff),
        "to": _format_ts(latest),
        "transcript_results": transcript_results,
        "transcript_errors": transcript_errors,
    }


def _out_result_status(out_dir: Path, run_id: str) -> str | None:
    path = out_dir / run_id / "result.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) else None


def _extract_result(
    conn: sqlite3.Connection,
    days: int,
    out_dir: Path,
    transcript_results: dict,
    transcript_errors: dict,
) -> tuple[list[dict], dict]:
    all_runs = [row["started_at"] for row in conn.execute("SELECT started_at FROM runs")]
    parsed_runs = [item for item in (_parse_ts(value) for value in all_runs) if item]
    latest = max(parsed_runs, default=None)
    cutoff = _window(latest, days)

    event_counts: dict[str, int] = {}
    for row in conn.execute("SELECT run_id, COUNT(*) AS n FROM events GROUP BY run_id"):
        event_counts[str(row["run_id"])] = int(row["n"])

    result_events: dict[str, dict] = {}
    session_errors: dict[str, str] = {}
    for row in conn.execute(
        "SELECT run_id, type, ts, payload FROM events"
        " WHERE type IN ('result', 'session.error') ORDER BY id"
    ):
        payload = _payload(row["payload"])
        run_id = str(row["run_id"])
        if row["type"] == "result":
            result_events[run_id] = {
                "exit_code": payload.get("exitCode"),
                "ts": payload.get("timestamp") or row["ts"],
                "session_id": payload.get("sessionId"),
            }
        else:
            data = payload.get("data")
            message = data.get("message") if isinstance(data, dict) else None
            if isinstance(message, str) and message:
                session_errors[run_id] = message

    records: list[dict] = []
    for row in conn.execute(
        "SELECT id, agent, status, exit_code, error, stop_cause, started_at"
        " FROM runs WHERE status = 'failed' ORDER BY id"
    ):
        started = _parse_ts(row["started_at"])
        if not _in_window(started, latest, cutoff):
            continue
        run_id = str(row["id"])
        error = row["error"] if isinstance(row["error"], str) else ""
        event = result_events.get(run_id)
        transcript_result = transcript_results.get(run_id) or {}
        transcript_error = transcript_errors.get(run_id) or session_errors.get(run_id)
        records.append(
            {
                "decision_point": "result",
                "key": run_id,
                "ts": row["started_at"],
                "run_id": run_id,
                "agent": row["agent"],
                "input": {
                    "status": row["status"],
                    "exit_code": row["exit_code"],
                    "stop_cause": row["stop_cause"],
                    "error": error,
                    "events": {
                        "count": event_counts.get(run_id, 0),
                        "result_exit_code": event.get("exit_code") if event else None,
                        "session_error": session_errors.get(run_id),
                    },
                    "transcript": {
                        "result_exit_code": transcript_result.get("exit_code"),
                        "session_error": transcript_error,
                    },
                    "out_result_status": _out_result_status(out_dir, run_id),
                },
                "output": {"failure_class": metrics_shared.classify_error(error)},
            }
        )
    return _sort_records(records), {"from": _format_ts(cutoff), "to": _format_ts(latest)}


def _range(records: list[dict]) -> dict:
    if not records:
        return {"first": None, "last": None}
    first = records[0].get("ts")
    last = records[-1].get("ts")
    return {"first": first, "last": last}


def extract(runtime_dir: Path | str, out_dir: Path | str | None = None, *, days: int = DEFAULT_DAYS) -> dict:
    """Extract every decision-point corpus under ``out_dir`` and return the manifest."""
    days = int(days)
    if days < MIN_DAYS:
        raise CorpusError(
            f"--days must be at least {MIN_DAYS} so every corpus covers the last "
            f"{MIN_DAYS} days (got {days})"
        )
    runtime = Path(runtime_dir)
    out = Path(out_dir) if out_dir is not None else runtime / "corpus"
    db_path = runtime / "db" / "agents.sqlite"
    transcripts_dir = runtime / "transcripts"
    runs_out_dir = runtime / "out"

    conn = _open_db(db_path)
    try:
        guard_records, guard_window = _extract_guard(conn, days)
        prompt_records, prompt_info = _extract_prompt(conn, days, transcripts_dir)
        result_records, result_window = _extract_result(
            conn,
            days,
            runs_out_dir,
            prompt_info.get("transcript_results", {}),
            prompt_info.get("transcript_errors", {}),
        )
    except sqlite3.Error as exc:
        raise CorpusError(f"cannot read event store {db_path}: {exc}") from exc
    finally:
        conn.close()

    records_by_point = {
        "guard": guard_records,
        "prompt": prompt_records,
        "result": result_records,
    }
    windows = {
        "guard": guard_window,
        "prompt": {"from": prompt_info.get("from"), "to": prompt_info.get("to")},
        "result": result_window,
    }
    payloads: dict[str, bytes] = {}
    for name in DECISION_POINTS:
        lines = [
            json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
            for record in records_by_point[name]
        ]
        payloads[name] = "".join(lines).encode("utf-8")

    manifest = {
        "schema": 1,
        "version": CORPUS_VERSION,
        "window_days": days,
        "decision_points": {
            name: {
                "file": CORPUS_FILES[name],
                "count": len(records_by_point[name]),
                "date_range": _range(records_by_point[name]),
                "window": windows[name],
                "sha256": hashlib.sha256(payloads[name]).hexdigest(),
            }
            for name in DECISION_POINTS
        },
    }
    manifest["manifest_sha256"] = _manifest_sha256(manifest)

    out.mkdir(parents=True, exist_ok=True)
    for name in DECISION_POINTS:
        (out / CORPUS_FILES[name]).write_bytes(payloads[name])
    (out / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return manifest


def load_manifest(out_dir: Path | str) -> dict:
    """Read and verify one extracted corpus manifest."""
    root = Path(out_dir)
    path = root / MANIFEST_NAME
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CorpusError(f"missing corpus manifest {path}") from exc
    except (OSError, ValueError) as exc:
        raise CorpusError(f"unreadable corpus manifest {path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        raise CorpusError(f"{MANIFEST_NAME}: unsupported manifest schema")
    points = manifest.get("decision_points")
    if not isinstance(points, dict):
        raise CorpusError(f"{MANIFEST_NAME}: decision_points must be an object")
    for name in DECISION_POINTS:
        entry = points.get(name)
        if not isinstance(entry, dict):
            raise CorpusError(f"{MANIFEST_NAME}: missing decision point {name!r}")
        corpus_path = root / CORPUS_FILES[name]
        try:
            payload = corpus_path.read_bytes()
        except OSError as exc:
            raise CorpusError(f"cannot read {corpus_path}: {exc}") from exc
        if hashlib.sha256(payload).hexdigest() != entry.get("sha256"):
            raise CorpusError(f"{corpus_path.name}: sha256 does not match the manifest")
        count = len([line for line in payload.splitlines() if line.strip()])
        if count != entry.get("count"):
            raise CorpusError(f"{corpus_path.name}: count does not match the manifest")
    if _manifest_sha256(manifest) != manifest.get("manifest_sha256"):
        raise CorpusError(f"{MANIFEST_NAME}: manifest_sha256 does not match the manifest")
    return manifest


def render(manifest: dict) -> str:
    """Compact human view of the manifest: counts, date ranges and hashes."""
    lines = [f"window: last {manifest.get('window_days')} days"]
    points = manifest.get("decision_points") or {}
    for name in DECISION_POINTS:
        entry = points.get(name) or {}
        date_range = entry.get("date_range") or {}
        window = entry.get("window") or {}
        lines.append(
            f"{name}: {entry.get('count', 0)} records "
            f"[{date_range.get('first') or '-'} .. {date_range.get('last') or '-'}] "
            f"window [{window.get('from') or '-'} .. {window.get('to') or '-'}] "
            f"sha256 {entry.get('sha256', '-')}"
        )
    lines.append(f"manifest sha256: {manifest.get('manifest_sha256', '-')}")
    return "\n".join(lines)
