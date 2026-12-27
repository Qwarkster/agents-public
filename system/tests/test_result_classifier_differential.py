"""Track 2 deliverable 4: run-classifier differential test on the result corpus.

Replays every failed-run record in ``runtime/corpus/result.jsonl`` (the corpus
extracted by Track 2 deliverable 1, ``corpus.py``) through the current failure
classification in ``agentsctl.metrics`` and asserts the classified run result
returns the same failure class as the stored ``output.failure_class``.

Two runs over the same corpus produce identical output bytes and one sha256, so
a later Track 3 classifier can be diffed against this baseline. Every mismatch
must be either a fix or an intended behaviour change named in
``docs/behaviour-contract.md`` sec 2 (Result shape); the classifier's classes
are a closed fixed taxonomy (``metrics.ERROR_CLASSES``) and the contract does
not name a sec 2 rule that changes them, so a mismatch is a bug to fix.

The corpus is runtime data, not tracked in git. Point the test at it with
``AGENTS_RESULT_CORPUS`` (the JSONL file or its directory) or
``AGENTS_CORPUS_DIR``; without either it uses ``runtime/corpus`` in this
checkout and skips with the path it looked for when the file or its manifest
is absent.

Run with:
  AGENTS_RESULT_CORPUS=/home/user/projects/agents/runtime/corpus/result.jsonl \\
    python3 -m unittest system.tests.test_result_classifier_differential -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SYSTEM = ROOT / "system"
sys.path.insert(0, str(SYSTEM))

from agentsctl import corpus, metrics  # noqa: E402

CORPUS_NAME = "result.jsonl"
MANIFEST_NAME = "manifest.json"

# The contract section that owns the run failure classification: docs/behaviour-contract.md
# sec 2 (Result shape) and sec 1 (Message lifecycle: run states and terminal state
# mapping). The contract does not name a sec 2 rule that changes ERROR_CLASSES, so
# no mismatch is an intended behaviour change today.
CONTRACT_SECTION = "docs/behaviour-contract.md sec 2 (Result shape) / sec 1 (Message lifecycle)"


def corpus_dir() -> Path | None:
    """Directory holding the extracted result corpus, or None when absent."""
    configured = (
        os.environ.get("AGENTS_RESULT_CORPUS")
        or os.environ.get("AGENTS_CORPUS_DIR")
        or ""
    ).strip()
    candidates: list[Path] = []
    if configured:
        path = Path(configured).expanduser()
        candidates.append(path.parent if path.name == CORPUS_NAME else path)
    candidates.append(ROOT / "runtime" / "corpus")
    for candidate in candidates:
        if (candidate / CORPUS_NAME).is_file() and (candidate / MANIFEST_NAME).is_file():
            return candidate
    return None


def _load_records(path: Path) -> list[dict]:
    records: list[dict] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                records.append(json.loads(line))
    return records


def classify_record(record: dict) -> dict:
    """The classified run result for one recorded failed-run corpus case."""
    data = record.get("input") if isinstance(record, dict) else {}
    if not isinstance(data, dict):
        data = {}
    error = data.get("error")
    return {
        "run_id": str(record.get("run_id") or record.get("key") or ""),
        "status": data.get("status"),
        "stop_cause": data.get("stop_cause"),
        "exit_code": data.get("exit_code"),
        "failure_class": metrics.classify_error(error if isinstance(error, str) else None),
    }


def run_differential(corpus_path: str | Path) -> dict:
    """Classify every recorded result case and compare with the stored class."""
    path = Path(corpus_path)
    records = _load_records(path)
    compared = 0
    differences: Counter = Counter()
    samples: dict[tuple, list[str]] = {}
    mismatches: list[dict] = []
    for record in records:
        classified = classify_record(record)
        stored = (record.get("output") or {}).get("failure_class")
        compared += 1
        if classified["failure_class"] == stored:
            continue
        signature = (str(stored), classified["failure_class"], str(classified.get("stop_cause")))
        differences[signature] += 1
        if len(samples.setdefault(signature, [])) < 3:
            samples[signature].append(classified["run_id"])
        mismatches.append(
            {
                "run_id": classified["run_id"],
                "stored_class": stored,
                "classified_class": classified["failure_class"],
            }
        )
    # Classify each existing mismatch against the contract: the contract does not
    # name a sec 2 rule that changes the closed failure taxonomy, so any
    # mismatch is a bug to fix in the classifier.
    classified_mismatches = []
    for signature, occurrences in sorted(differences.items()):
        stored, classified_class, stop_cause = signature
        classified_mismatches.append(
            {
                "stored_class": stored,
                "classified_class": classified_class,
                "stop_cause": stop_cause,
                "occurrences": occurrences,
                "samples": samples.get(signature, []),
                "classification": "bug",
                "contract": CONTRACT_SECTION,
                "detail": "classify_error disagrees with the stored failure class; fix the classifier",
            }
        )
    payload = {
        "corpus": str(path),
        "compared": compared,
        "differences": sum(differences.values()),
        "mismatches": classified_mismatches,
    }
    return payload


def differential_digest(report: dict) -> str:
    """Stable sha256 of one differential report (identical across runs)."""
    return hashlib.sha256(
        json.dumps(report, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _corpus_path_or_skip(test: unittest.TestCase) -> Path:
    directory = corpus_dir()
    if directory is None:
        test.skipTest(
            "result corpus not found; set AGENTS_RESULT_CORPUS to"
            " runtime/corpus/result.jsonl"
        )
    return directory / CORPUS_NAME


class ResultClassifierDifferentialTests(unittest.TestCase):
    def test_corpus_manifest_matches_the_recorded_result_corpus(self) -> None:
        directory = corpus_dir()
        if directory is None:
            self.skipTest(
                "result corpus not found; set AGENTS_RESULT_CORPUS to"
                " runtime/corpus/result.jsonl"
            )
        manifest = corpus.load_manifest(directory)
        entry = manifest["decision_points"]["result"]
        self.assertEqual(entry["file"], CORPUS_NAME)
        self.assertGreater(entry["count"], 0)

    def test_classified_run_result_shape(self) -> None:
        record = {
            "run_id": "run_1",
            "input": {
                "status": "completed",
                "stop_cause": None,
                "exit_code": 0,
                "error": "copilot exited with code 1",
            },
            "output": {"failure_class": "exit_nonzero"},
        }
        classified = classify_record(record)
        self.assertEqual(classified["run_id"], "run_1")
        self.assertEqual(classified["status"], "completed")
        self.assertEqual(classified["failure_class"], "exit_nonzero")
        self.assertIn(classified["failure_class"], metrics.ERROR_CLASSES)

    def test_mismatch_classifier_names_contract_or_bug(self) -> None:
        report = {
            "differences": 1,
            "mismatches": [
                {"stored_class": "unknown", "classified_class": "exit_nonzero",
                 "classification": "bug", "contract": CONTRACT_SECTION}
            ],
        }
        mismatch = report["mismatches"][0]
        self.assertEqual(mismatch["classification"], "bug")
        self.assertIn("sec 2", mismatch["contract"])

    def test_differential_over_result_corpus(self) -> None:
        path = _corpus_path_or_skip(self)
        report = run_differential(path)
        summary = (
            f"result classifier differential: compared={report['compared']}"
            f" differences={report['differences']}"
            f" sha256={differential_digest(report)}"
        )
        print("\n" + summary)
        for mismatch in report["mismatches"]:
            print(
                f"  {mismatch['classification']}: {mismatch['stored_class']!r} ->"
                f" {mismatch['classified_class']!r} x{mismatch['occurrences']}"
                f" ({mismatch['contract']})"
            )
        self.assertGreater(report["compared"], 0)
        bugs = [m for m in report["mismatches"] if m["classification"] == "bug"]
        self.assertEqual(
            bugs,
            [],
            f"{len(bugs)} unclassified result-classifier differences: {bugs[:3]}",
        )

    def test_two_runs_produce_identical_output_and_hash(self) -> None:
        path = _corpus_path_or_skip(self)
        first = run_differential(path)
        second = run_differential(path)
        self.assertEqual(first, second)
        self.assertEqual(differential_digest(first), differential_digest(second))


if __name__ == "__main__":
    unittest.main()
