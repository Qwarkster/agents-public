"""Contracts for the SI-040 offline token regression gate.

Run with:  python3 -m pytest system/tests/test_token_gate.py
    or:    python3 -m unittest system.tests.test_token_gate -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system" / "tools"))

import token_gate  # noqa: E402


def run_gate(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = token_gate.main(list(args))
    return code, out.getvalue(), err.getvalue()


class TokenGateRepoFixtureTests(unittest.TestCase):
    """The committed fixture set and baseline must be green on main."""

    def test_current_baseline_passes(self) -> None:
        started = time.monotonic()
        code, out, err = run_gate("--check")
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0, msg=out + err)
        self.assertIn("OK: prompt tokens within", out)
        self.assertLess(elapsed, 60.0, "gate must run well under 60s")

    def test_baseline_matches_current_fixtures_exactly(self) -> None:
        measured = token_gate.measure(token_gate.load_scenarios())
        baseline = token_gate.load_baseline()
        self.assertEqual(
            {name: data["total"] for name, data in measured.items()},
            {name: data["total"] for name, data in baseline["scenarios"].items()},
        )
        self.assertEqual(baseline["tokenizer"], token_gate.TOKENIZER_ID)
        self.assertEqual(baseline["tolerance"], 0.10)


class TokenGateSyntheticTests(unittest.TestCase):
    """Regression semantics on synthetic scenarios with exact token growth."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="token-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fixtures = self.tmp / "scenarios.json"
        self.baseline = self.tmp / "baseline.json"
        self._write(400)

    def _write(self, words: int, name: str = "synthetic") -> None:
        # One token per word in the offline counter, so growth is exact.
        self.fixtures.write_text(
            json.dumps(
                {
                    "scenarios": [
                        {
                            "name": name,
                            "segments": {"prompt": " ".join(["token"] * words)},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    def _baseline(self) -> None:
        code, out, err = run_gate(
            "--update-baseline", "--fixtures", str(self.fixtures), "--baseline", str(self.baseline)
        )
        self.assertEqual(code, 0, msg=out + err)

    def _check(self, *extra: str) -> tuple[int, str, str]:
        return run_gate(
            "--check", "--fixtures", str(self.fixtures), "--baseline", str(self.baseline), *extra
        )

    def test_synthetic_15_percent_growth_fails(self) -> None:
        self._baseline()
        self._write(460)  # +15%
        code, out, err = self._check()
        self.assertEqual(code, 1, msg=out + err)
        self.assertIn("FAIL:", out)
        self.assertIn("synthetic", out)
        self.assertIn("+15.0%", out)

    def test_exactly_10_percent_growth_passes(self) -> None:
        self._baseline()
        self._write(440)
        code, out, err = self._check()
        self.assertEqual(code, 0, msg=out + err)

    def test_under_threshold_growth_passes(self) -> None:
        self._baseline()
        self._write(420)  # +5%
        code, out, err = self._check()
        self.assertEqual(code, 0, msg=out + err)

    def test_shrinking_prompt_passes(self) -> None:
        self._baseline()
        self._write(300)  # -25%
        code, out, err = self._check()
        self.assertEqual(code, 0, msg=out + err)

    def test_tolerance_flag_is_honoured(self) -> None:
        self._baseline()
        self._write(460)
        code, out, err = self._check("--tolerance", "0.20")
        self.assertEqual(code, 0, msg=out + err)

    def test_new_scenario_without_baseline_fails(self) -> None:
        self._baseline()
        data = json.loads(self.fixtures.read_text(encoding="utf-8"))
        data["scenarios"].append(
            {"name": "unbaselined", "segments": {"prompt": "a new prompt"}}
        )
        self.fixtures.write_text(json.dumps(data), encoding="utf-8")
        code, out, err = self._check()
        self.assertEqual(code, 1, msg=out + err)
        self.assertIn("no baseline entry", out)

    def test_missing_baseline_fails_closed(self) -> None:
        code, out, err = self._check()
        self.assertEqual(code, 2, msg=out + err)
        self.assertIn("baseline not found", err)
        self.assertIn("--update-baseline", err)

    def test_update_baseline_roundtrip(self) -> None:
        self._baseline()
        self._write(500)
        code, out, err = self._check()
        self.assertEqual(code, 1, msg=out + err)
        self._baseline()
        code, out, err = self._check()
        self.assertEqual(code, 0, msg=out + err)
        self.assertIn("Baseline bump rule", self._baseline_text())

    def _baseline_text(self) -> str:
        code, out, err = run_gate(
            "--update-baseline", "--fixtures", str(self.fixtures), "--baseline", str(self.baseline)
        )
        self.assertEqual(code, 0, msg=out + err)
        return out

    def test_json_report_shape(self) -> None:
        self._baseline()
        self._write(460)
        code, out, err = self._check("--json")
        self.assertEqual(code, 1, msg=out + err)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertEqual(report["tolerance"], 0.10)
        self.assertEqual(report["regressions"][0]["scenario"], "synthetic")


class OfflineTokenizerTests(unittest.TestCase):
    def test_count_is_deterministic_and_additive_per_segment(self) -> None:
        text = "Memory is durable facts, journal is narration.\nSecond line with 12345."
        self.assertEqual(token_gate.count_tokens(text), token_gate.count_tokens(text))
        self.assertGreater(token_gate.count_tokens(text), 0)
        self.assertEqual(
            token_gate.count_tokens("hello world"),
            token_gate.count_tokens("hello") + token_gate.count_tokens("world"),
        )

    def test_count_grows_with_content(self) -> None:
        short = "one two three"
        self.assertLess(token_gate.count_tokens(short), token_gate.count_tokens(short * 3))

    def test_empty_text_is_zero(self) -> None:
        self.assertEqual(token_gate.count_tokens(""), 0)


if __name__ == "__main__":
    unittest.main()
