"""Frozen failure-replay corpus (SI-132).

``system/tests/fixtures/failures/`` holds twenty payloads captured from
``runtime/db/agents.sqlite``. Each fixture carries the class a classifier must
return for that payload, so a change to a classifier is measured against fixed
evidence instead of a fresh (and therefore incomparable) sample.

Five classes are mandated by SI-132:

=================  ======================================================
``thinking_400``    provider 400 rejecting replayed thinking blocks
``create_exists``   ``create`` on a path that already exists
``kill_pid``        ``kill`` rejected because the PID is not numeric
``turn_budget``     the run stopped at the configured turn budget
``external_sigterm`` an external SIGTERM (``-15`` or shell ``143``) ended it
=================  ======================================================

The corpus is *frozen*: :func:`load_corpus` recomputes the payload hash and the
manifest hash for every fixture and refuses to load a corpus whose bytes moved.
An intentional edit must update ``payload_sha256`` and ``_manifest.json`` in the
same change; rewriting a payload to make a classifier pass defeats the point.

:func:`classify` is the reference matcher for the corpus vocabulary. It is not
wired into the run path; the runtime classifiers (``metrics.classify_error``,
``stop_policy``, and the SI-111 tool-error taxonomy) are the production path.
SI-133 and later classifier rows compare their output with this reference.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

CORPUS_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "failures"
MANIFEST_NAME = "_manifest.json"
PAYLOAD_GLOB = "[0-9][0-9]-*.json"

#: The five classes SI-132 requires, in report order.
CLASSES: tuple[str, ...] = (
    "thinking_400",
    "create_exists",
    "kill_pid",
    "turn_budget",
    "external_sigterm",
)

#: The human-facing names used by the SI-132 acceptance line.
CLASS_LABELS: dict[str, str] = {
    "thinking_400": "thinking-400",
    "create_exists": "create-exists",
    "kill_pid": "kill-PID",
    "turn_budget": "turn-budget",
    "external_sigterm": "sigterm",
}

#: Payload surfaces captured from the runtime. ``source.kind`` must equal the
#: payload's ``surface`` so a fixture cannot claim one provenance and replay
#: another.
SURFACES: tuple[str, ...] = (
    "runs.error",
    "session.error",
    "tool.execution_complete",
)

#: Terminal run causes outrank an embedded provider or tool error in the same
#: captured tail: a run that ended on the turn budget and also logged a 503 is
#: a ``turn_budget`` payload, and the rule is documented in the corpus README.
_CLASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("turn_budget", re.compile(r"turn budget reached|\bturn_budget\b", re.I)),
    ("external_sigterm", re.compile(r"exited with code (?:-15|143)\b|\bsigterm\b", re.I)),
    ("thinking_400", re.compile(r"content\[\]\.thinking|must be passed back", re.I)),
    (
        "create_exists",
        re.compile(r"already exists as a (?:file|directory)|\bfile exists\b|\bEEXIST\b", re.I),
    ),
    ("kill_pid", re.compile(r"'kill' command must specify at least one numeric PID", re.I)),
)

_REQUIRED_KEYS = (
    "schema",
    "id",
    "captured_at",
    "source",
    "expected_class",
    "payload",
    "payload_sha256",
)


class CorpusError(ValueError):
    """The corpus or one fixture does not match its frozen manifest."""


def canonical_json(value) -> bytes:
    """Stable bytes for hashing, independent of file formatting and key order."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sha256(value) -> str:
    """SHA-256 of :func:`canonical_json` of ``value``."""
    return hashlib.sha256(canonical_json(value)).hexdigest()


def payload_text(payload: dict) -> str | None:
    """The captured text a classifier reads from one payload object."""
    if not isinstance(payload, dict):
        return None
    surface = payload.get("surface")
    text = None
    if surface == "runs.error":
        text = payload.get("text")
    elif surface == "session.error":
        event = payload.get("event") or {}
        data = event.get("data") if isinstance(event, dict) else None
        text = data.get("message") if isinstance(data, dict) else None
    elif surface == "tool.execution_complete":
        result = payload.get("result") or {}
        text = result.get("content") if isinstance(result, dict) else None
    return text if isinstance(text, str) and text.strip() else None


def classify(payload: dict | str) -> str | None:
    """Reference class for one payload, or ``None`` when no rule matches.

    Accepts a captured payload object or the raw text a classifier would see.
    The precedence is terminal-run-cause first, then provider, create and kill.
    """
    text = payload if isinstance(payload, str) else payload_text(payload)
    if not text:
        return None
    for name, pattern in _CLASS_PATTERNS:
        if pattern.search(text):
            return name
    return None


def _fail(path: Path, reason: str) -> CorpusError:
    return CorpusError(f"{path.name}: {reason}")


def _validate_fixture(path: Path, fixture: dict, manifest_entry: dict) -> None:
    if not isinstance(fixture, dict):
        raise _fail(path, "fixture is not a JSON object")
    missing = [key for key in _REQUIRED_KEYS if key not in fixture]
    if missing:
        raise _fail(path, f"missing keys: {', '.join(missing)}")
    if fixture["schema"] != 1:
        raise _fail(path, f"unsupported schema {fixture['schema']!r}")
    if not isinstance(fixture["id"], str) or not fixture["id"]:
        raise _fail(path, "id must be a non-empty string")
    if fixture["id"] != manifest_entry.get("id"):
        raise _fail(path, "id does not match the manifest")
    if fixture["expected_class"] not in CLASSES:
        raise _fail(path, f"unknown expected_class {fixture['expected_class']!r}")
    if fixture["expected_class"] != manifest_entry.get("class"):
        raise _fail(path, "expected_class does not match the manifest")

    source = fixture["source"]
    payload = fixture["payload"]
    if not isinstance(source, dict) or source.get("kind") not in SURFACES:
        raise _fail(path, f"source.kind must be one of {', '.join(SURFACES)}")
    if not isinstance(payload, dict) or payload.get("surface") not in SURFACES:
        raise _fail(path, f"payload.surface must be one of {', '.join(SURFACES)}")
    if source["kind"] != payload["surface"]:
        raise _fail(path, "source.kind and payload.surface disagree")
    if not isinstance(source.get("run_id"), str) or not source["run_id"]:
        raise _fail(path, "source.run_id must name the captured run")
    if payload_text(payload) is None:
        raise _fail(path, "payload carries no classifier text")

    actual_payload_hash = sha256(payload)
    if actual_payload_hash != fixture["payload_sha256"]:
        raise _fail(path, "payload changed since it was frozen (payload_sha256 mismatch)")
    actual_fixture_hash = sha256(fixture)
    if actual_fixture_hash != manifest_entry.get("sha256"):
        raise _fail(path, "fixture changed since it was frozen (manifest sha256 mismatch)")


def load_corpus(directory: Path | str | None = None) -> list[dict]:
    """Load and verify the frozen corpus, ordered by file name.

    Raises :class:`CorpusError` when the manifest is missing or stale, a payload
    was edited, or the file set differs from the manifest.
    """
    root = Path(directory) if directory is not None else CORPUS_DIR
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CorpusError(f"missing corpus manifest {manifest_path}") from exc
    except (OSError, ValueError) as exc:
        raise CorpusError(f"unreadable corpus manifest {manifest_path}: {exc}") from exc

    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        raise CorpusError(f"{MANIFEST_NAME}: unsupported manifest schema")
    entries = manifest.get("payloads")
    if not isinstance(entries, list) or not entries:
        raise CorpusError(f"{MANIFEST_NAME}: payloads must be a non-empty list")
    if manifest.get("count") != len(entries):
        raise CorpusError(f"{MANIFEST_NAME}: count does not match its payload list")

    files = sorted(path.name for path in root.glob(PAYLOAD_GLOB))
    if any(not isinstance(entry, dict) for entry in entries):
        raise CorpusError(f"{MANIFEST_NAME}: payload entry is not an object")
    expected_files = [entry.get("file") for entry in entries]
    if files != expected_files:
        raise CorpusError(
            f"{MANIFEST_NAME}: file set differs from the manifest "
            f"(on disk {files}, manifest {expected_files})"
        )

    fixtures: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        name = entry.get("file")
        if not isinstance(name, str) or name not in files:
            raise CorpusError(f"{MANIFEST_NAME}: bad file entry {name!r}")
        path = root / name
        try:
            fixture = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _fail(path, f"unreadable fixture: {exc}") from exc
        _validate_fixture(path, fixture, entry)
        if fixture["id"] in seen:
            raise _fail(path, f"duplicate id {fixture['id']!r}")
        seen.add(fixture["id"])
        fixtures.append(fixture)

    counts = {name: 0 for name in CLASSES}
    for fixture in fixtures:
        counts[fixture["expected_class"]] += 1
    if manifest.get("classes") != counts:
        raise CorpusError(
            f"{MANIFEST_NAME}: class counts {manifest.get('classes')!r} "
            f"do not match the payloads {counts!r}"
        )
    return fixtures


def corpus_report(directory: Path | str | None = None) -> dict:
    """Replay every payload through :func:`classify` and summarise the result."""
    fixtures = load_corpus(directory)
    by_class = {name: 0 for name in CLASSES}
    mismatches: list[dict] = []
    matched = 0
    for fixture in fixtures:
        expected = fixture["expected_class"]
        by_class[expected] += 1
        actual = classify(fixture["payload"])
        if actual == expected:
            matched += 1
        else:
            mismatches.append({"id": fixture["id"], "expected": expected, "actual": actual})
    return {
        "total": len(fixtures),
        "matched": matched,
        "by_class": by_class,
        "mismatches": mismatches,
    }
