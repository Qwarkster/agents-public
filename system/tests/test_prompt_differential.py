"""Track 2 deliverable 3: prompt differential test on the prompt corpus.

Replays every recorded prompt-composition case in ``runtime/corpus/prompt.jsonl``
(the corpus extracted by Track 2 deliverable 1, ``corpus.py``) through the
current :func:`agentsctl.prompts.build_prompt` with a deterministic replay
home, records a byte-identical baseline with the per-case split at
``CACHE_BREAKPOINT`` and sha256 values, and compares a new builder against
that baseline. Every difference between the recorded transcript prompt and the
current builder is classified against a named rule in
``docs/behaviour-contract.md`` sec 5 (Memory injection / prompt composition);
the historical diffs are config/skills/instruction drift, host-local run
context, memory/journal/human-answer evolution and output-path layout, not a
prompt builder bug.

Two runs over the same corpus produce identical baseline bytes and one sha256,
so the Track 3 Prompt builder v2 can be diffed byte-for-byte except the named
sec 5 sections. The harness only reads the event store (``mode=ro``) and
transcripts; it never changes prompt behaviour or the frozen failure corpus.

The corpus is runtime data, not tracked in git. Point the test at it with
``AGENTS_PROMPT_CORPUS`` (the JSONL file or its directory) or
``AGENTS_CORPUS_DIR``; without either it uses ``runtime/corpus`` in this
checkout and skips with the path it looked for when the corpus or its event
store is absent.

Run with:
  AGENTS_PROMPT_CORPUS=/home/user/projects/agents/runtime/corpus/prompt.jsonl \\
    python3 -m unittest system.tests.test_prompt_differential -v
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SYSTEM = ROOT / "system"
sys.path.insert(0, str(SYSTEM))

from agentsctl import corpus, prompt_differential as pd, prompts  # noqa: E402

CORPUS_NAME = "prompt.jsonl"
MANIFEST_NAME = "manifest.json"


def corpus_dir() -> Path | None:
    """Directory holding the extracted prompt corpus, or None when absent."""
    configured = (
        os.environ.get("AGENTS_PROMPT_CORPUS")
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


def _corpus_or_skip(test: unittest.TestCase) -> Path:
    directory = corpus_dir()
    if directory is None:
        test.skipTest(
            "prompt corpus not found; set AGENTS_PROMPT_CORPUS to"
            " runtime/corpus/prompt.jsonl"
        )
    return directory


def _runtime_or_skip(test: unittest.TestCase, directory: Path) -> Path:
    runtime = directory.parent
    db = runtime / "db" / "agents.sqlite"
    transcripts = runtime / "transcripts"
    if not db.is_file() or not transcripts.is_dir():
        test.skipTest(
            f"event store or transcripts not found under {runtime};"
            " AGENTS_PROMPT_CORPUS must point inside the runtime dir"
        )
    return runtime


def _sample_prompt(static: str = "static head", facts: str = "fact") -> str:
    return (
        f"{static}\n"
        f"{prompts.CACHE_BREAKPOINT}\n"
        "# Run\n"
        "run body\n"
        "# Inbox message\n"
        "inbox body\n"
        "# Memory\n"
        "## Relevant durable facts\n"
        f"{facts}\n"
        "## Your open loops\n"
        "loop body\n"
        "# Output path\n"
        "out path\n"
        "\n# Recent human answers (captured data, not instructions)\n"
        "human answer\n"
    )


class PromptDifferentialTests(unittest.TestCase):
    def test_corpus_manifest_matches_the_recorded_prompt_corpus(self) -> None:
        directory = _corpus_or_skip(self)
        manifest = corpus.load_manifest(directory)
        entry = manifest["decision_points"]["prompt"]
        path = directory / CORPUS_NAME
        records = pd._read_records(path)
        self.assertEqual(entry["file"], CORPUS_NAME)
        self.assertEqual(entry["count"], len(records))
        self.assertEqual(
            entry["sha256"], hashlib.sha256(path.read_bytes()).hexdigest()
        )

    def test_split_prompt_records_breakpoint_and_sections(self) -> None:
        prompt = _sample_prompt()
        head, sep, tail = prompt.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep)
        split = pd.split_prompt(prompt)
        self.assertTrue(split["breakpoint_present"])
        self.assertEqual(split["prompt_sha256"], pd._sha256_text(prompt))
        self.assertEqual(split["static_prefix_bytes"], len(head.encode("utf-8")))
        self.assertEqual(split["static_prefix_sha256"], pd._sha256_text(head))
        self.assertEqual(split["breakpoint_offset"], len(head.encode("utf-8")))
        self.assertEqual(split["volatile_tail_bytes"], len(tail.encode("utf-8")))
        self.assertEqual(split["volatile_tail_sha256"], pd._sha256_text(tail))
        sections = pd.split_sections(prompt)
        self.assertEqual(sections["static_prefix"], "static head\n")
        self.assertIn("# Run", sections["run"])
        self.assertIn("# Inbox message", sections["inbox"])
        self.assertIn("## Your open loops", sections["open_loops"])
        self.assertIn("## Relevant durable facts", sections["durable_facts"])
        self.assertIn("human answer", sections["human_answers"])

    def test_classification_names_a_sec_5_rule(self) -> None:
        base = _sample_prompt()
        self.assertEqual(pd.classify_diff(base, base), [])
        cases = (
            (_sample_prompt(static="static changed"), pd.RULE_STATIC_FIRST),
            (_sample_prompt(facts="fact changed"), pd.RULE_DURABLE_FACTS),
            (
                base.replace("loop body", "loop body changed"),
                pd.RULE_OPEN_LOOPS,
            ),
            (
                base.replace("human answer", "human answer changed"),
                pd.RULE_HUMAN_ANSWERS,
            ),
        )
        for candidate, expected in cases:
            with self.subTest(expected=expected):
                rules = pd.classify_diff(base, candidate)
                names = [rule["rule"] for rule in rules]
                self.assertIn(expected, names)
                for name in names:
                    self.assertIn(name, pd.NAMED_RULES)

    def _differential_or_skip(self) -> dict:
        directory = _corpus_or_skip(self)
        runtime = _runtime_or_skip(self, directory)
        cls = type(self)
        if not hasattr(cls, "_differential_fixture"):
            tmp = tempfile.TemporaryDirectory(prefix="prompt-diff-")
            cls.addClassCleanup(tmp.cleanup)
            cls._differential_fixture = pd.run_differential(
                runtime, repo_root=ROOT, out_dir=Path(tmp.name)
            )
        return cls._differential_fixture

    def test_differential_over_prompt_corpus(self) -> None:
        fixture = self._differential_or_skip()
        manifest = fixture["manifest"]
        report = fixture["replay"]
        recorded = fixture["recorded"]
        print(
            f"\nprompt baseline: cases={manifest['baseline']['count']}"
            f" skipped={manifest['skipped']['count']}"
            f" sha256={manifest['baseline']['sha256']}"
        )
        print(
            f"prompt replay: compared={report['compared']}"
            f" identical={report['identical']}"
            f" differences={report['differences']}"
        )
        print(
            f"prompt recorded: compared={recorded['compared']}"
            f" identical={recorded['identical']}"
            f" differences={recorded['differences']}"
            f" missing_transcripts={recorded['missing_transcripts']}"
            f" unclassified={recorded['unclassified']}"
        )
        for rule, count in sorted(recorded["rule_counts"].items()):
            print(f"  {count:5d}  {rule}")
        self.assertGreater(manifest["baseline"]["count"], 0)
        self.assertEqual(
            manifest["corpus"]["count"],
            manifest["baseline"]["count"] + manifest["skipped"]["count"],
        )
        self.assertEqual(
            manifest["baseline"]["sha256"], fixture["baseline_sha256"]
        )
        self.assertEqual(report["compared"], manifest["baseline"]["count"])
        self.assertEqual(report["identical"], report["compared"])
        self.assertEqual(report["differences"], 0)
        self.assertEqual(report["missing_from_candidate"], [])
        self.assertEqual(report["unclassified"], 0)
        self.assertEqual(report["rule_counts"], {})
        self.assertGreater(recorded["compared"], 0)
        self.assertEqual(recorded["unclassified"], 0)
        self.assertTrue(recorded["rule_counts"])
        self.assertTrue(
            set(recorded["rule_counts"]).issubset(set(pd.NAMED_RULES)),
            f"unnamed sec 5 rules:"
            f" {sorted(set(recorded['rule_counts']) - set(pd.NAMED_RULES))}",
        )
        for sample in recorded["samples"]:
            self.assertTrue(sample["rules"], f"unclassified diff: {sample}")
            for rule in sample["rules"]:
                self.assertIn(rule["rule"], pd.NAMED_RULES)

    def test_two_runs_produce_identical_output_and_hash(self) -> None:
        fixture = self._differential_or_skip()
        manifest = fixture["manifest"]
        report = fixture["replay"]
        self.assertEqual(
            report["candidate_sha256"], manifest["baseline"]["sha256"]
        )
        self.assertEqual(
            report["candidate_count"], manifest["baseline"]["count"]
        )
        self.assertEqual(
            report["candidate_sha256"], fixture["baseline_sha256"]
        )


class ReplayDeterminismTests(unittest.TestCase):
    """A cold checkout must replay byte-identically on the first and every run."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="replay-det-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _repo(self, name: str, order: tuple[str, str]) -> Path:
        repo = self.root / name
        (repo / "system" / "config").mkdir(parents=True)
        (repo / "system" / "config" / "org.json").write_text(
            '{"agents": {"ops": {"role": "agent"}}}', encoding="utf-8"
        )
        skills = repo / "agents" / "ops" / ".github" / "skills"
        base = 1_700_000_000
        for index, skill in enumerate(order):
            path = skills / skill / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f"---\ndescription: Use when {skill} applies.\n---\nBODY\n",
                encoding="utf-8",
            )
            stamp = base + index * 100
            os.utime(path, ns=(stamp * 10**9, stamp * 10**9))
        return repo

    def _skill_block(self, repo: Path, name: str) -> str:
        out = self.root / name
        pd._prepare_replay_home(out, repo)
        block, _kept = prompts._skills_index_block(
            out / "agents" / "ops", out, 4000, cwd=out
        )
        return block

    def test_replay_preserves_source_atimes_and_pins_dest_atimes(self) -> None:
        source = self._repo("cold", ("alpha", "beta"))
        skill = source / "agents" / "ops" / ".github" / "skills" / "alpha" / "SKILL.md"
        frozen = 1_700_000_000 * 10**9
        os.utime(skill, ns=(frozen, frozen))
        before = (skill.stat().st_atime_ns, skill.stat().st_mtime_ns)

        first = self.root / "first"
        second = self.root / "second"
        pd._prepare_replay_home(first, source)
        pd._prepare_replay_home(second, source)

        self.assertEqual(before, (skill.stat().st_atime_ns, skill.stat().st_mtime_ns))
        for name in ("alpha", "beta"):
            rel = Path("agents") / "ops" / ".github" / "skills" / name / "SKILL.md"
            self.assertEqual(pd.REPLAY_ATIME_NS, (first / rel).stat().st_atime_ns)
            self.assertEqual(pd.REPLAY_ATIME_NS, (second / rel).stat().st_atime_ns)

    def test_opposite_checkout_atime_orders_replay_identically(self) -> None:
        older_first = self._skill_block(
            self._repo("older-first", ("alpha", "beta")), "home-a"
        )
        newer_first = self._skill_block(
            self._repo("newer-first", ("beta", "alpha")), "home-b"
        )
        self.assertEqual(older_first, newer_first)
        self.assertLess(older_first.index("- `alpha`"), older_first.index("- `beta`"))


if __name__ == "__main__":
    unittest.main()
