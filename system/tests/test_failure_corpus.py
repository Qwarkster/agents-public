"""SI-132: the frozen failure-replay corpus.

Twenty captured payloads in ``system/tests/fixtures/failures/`` each name the
class a classifier must return. The suite asserts the corpus is intact, covers
the five mandated classes, and classifies 20/20.

Run with:  python3 -m unittest system.tests.test_failure_corpus -v
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import failure_corpus  # noqa: E402

CORPUS = failure_corpus.CORPUS_DIR


class FailureCorpusTest(unittest.TestCase):
    def copy_corpus(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        destination = Path(tmp.name) / "failures"
        shutil.copytree(CORPUS, destination)
        return destination

    def test_corpus_holds_twenty_unique_payloads(self) -> None:
        fixtures = failure_corpus.load_corpus()
        self.assertEqual(len(fixtures), 20)
        self.assertEqual(len({fixture["id"] for fixture in fixtures}), 20)
        self.assertEqual(len(list(CORPUS.glob(failure_corpus.PAYLOAD_GLOB))), 20)

    def test_manifest_lists_exactly_the_payload_files(self) -> None:
        manifest = json.loads((CORPUS / failure_corpus.MANIFEST_NAME).read_text(encoding="utf-8"))
        files = sorted(path.name for path in CORPUS.glob(failure_corpus.PAYLOAD_GLOB))
        self.assertEqual(manifest["count"], 20)
        self.assertEqual(manifest["classes"], {name: 4 for name in failure_corpus.CLASSES})
        self.assertEqual([entry["file"] for entry in manifest["payloads"]], files)

    def test_twenty_of_twenty_classify_as_expected(self) -> None:
        report = failure_corpus.corpus_report()
        print(f"{report['matched']}/{report['total']} payloads classified as expected")
        self.assertEqual(report["total"], 20)
        self.assertEqual(report["mismatches"], [])
        self.assertEqual(report["matched"], 20)

    def test_covers_the_five_mandated_classes(self) -> None:
        report = failure_corpus.corpus_report()
        for name in failure_corpus.CLASSES:
            self.assertGreater(report["by_class"][name], 0, f"no {name} payload")

    def test_edited_payload_is_rejected(self) -> None:
        corpus = self.copy_corpus()
        path = corpus / "01-thinking-400-run-error-1.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))
        fixture["payload"]["text"] += " (edited)"
        path.write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(failure_corpus.CorpusError):
            failure_corpus.load_corpus(corpus)

    def test_removed_payload_is_rejected(self) -> None:
        corpus = self.copy_corpus()
        (corpus / "20-sigterm-4.json").unlink()
        with self.assertRaises(failure_corpus.CorpusError):
            failure_corpus.load_corpus(corpus)

    def test_unrecognised_text_has_no_class(self) -> None:
        self.assertIsNone(failure_corpus.classify("agent finished the task"))
        self.assertIsNone(failure_corpus.classify({"surface": "runs.error", "text": ""}))


if __name__ == "__main__":
    unittest.main()
