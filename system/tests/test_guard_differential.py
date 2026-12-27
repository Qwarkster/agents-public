"""Track 2 deliverable 2: guard differential test on the recorded corpus.

Runs the current guard (``system/hooks/guard-tool.py``) and the new rule engine
(``system/agentsctl/guard_rules.py``) on every recorded guard call in
``runtime/corpus/guard.jsonl`` and reports the count of differences. Every
mismatch must classify either as an intended behaviour change named in
``docs/behaviour-contract.md`` sec 3 (Guard rules) or as a bug to fix.

The corpus is runtime data, not tracked in git. Point the test at it with
``AGENTS_GUARD_CORPUS`` (the JSONL file or its directory) or
``AGENTS_CORPUS_DIR``; without either it uses ``runtime/corpus`` in this
checkout and skips with the path it looked for when that file is absent.

Run with:
  AGENTS_GUARD_CORPUS=/home/user/projects/agents/runtime/corpus/guard.jsonl \\
    python3 -m unittest system.tests.test_guard_differential -v
"""

from __future__ import annotations

import ast
import concurrent.futures
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SYSTEM = ROOT / "system"
sys.path.insert(0, str(SYSTEM))

from agentsctl import corpus, guard_rules  # noqa: E402

GUARD_PATH = ROOT / "system" / "hooks" / "guard-tool.py"
CORPUS_NAME = "guard.jsonl"
MANIFEST_NAME = "manifest.json"
WORKERS = max(1, min(4, os.cpu_count() or 1))
CHUNKS = 16


def corpus_dir() -> Path | None:
    """Directory holding the extracted guard corpus, or None when absent."""
    configured = (
        os.environ.get("AGENTS_GUARD_CORPUS")
        or os.environ.get("AGENTS_CORPUS_DIR")
        or ""
    ).strip()
    candidates: list[Path] = []
    if configured:
        path = Path(configured).expanduser()
        candidates.append(path.parent if path.name == CORPUS_NAME else path)
    candidates.append(ROOT / "runtime" / "corpus")
    for candidate in candidates:
        if (candidate / CORPUS_NAME).is_file() and (
            candidate / MANIFEST_NAME
        ).is_file():
            return candidate
    return None


def _canonical_event(record: dict) -> dict:
    """Replay event from a corpus input with the harness's fixed context."""
    data = record.get("input") if isinstance(record, dict) else {}
    if not isinstance(data, dict):
        data = {}
    return {
        "event": "tool.pre",
        "tool": data.get("tool"),
        "arguments": data.get("arguments"),
        "agent": "ops",
        "cwd": str(ROOT),
    }


def _decision_rule(decision: dict | None) -> str | None:
    if decision is None:
        return None
    if decision.get("routed"):
        return "guard_routed"
    return decision.get("rule")


def _load_modules():
    spec = importlib.util.spec_from_file_location(
        "guard_tool_under_test", GUARD_PATH
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {GUARD_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, guard_rules


def _worker_init(guard_path: str, corpus_path: str, org_root: str) -> None:
    global _GUARD, _ENGINE, _RULES, _CORPUS_PATH, _ORG_ROOT
    spec = importlib.util.spec_from_file_location("guard_tool_worker", guard_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _GUARD = module
    _RULES = module._load_rules()
    # The current guard reads org.json on every evaluate; cache the same rules
    # once per worker so the replay stays pure and bounded (behavior unchanged).
    module._load_rules = lambda: _RULES
    _ENGINE = guard_rules
    _CORPUS_PATH = corpus_path
    _ORG_ROOT = org_root


def _worker_run(bounds: tuple[int, int]) -> dict:
    import itertools

    start, end = bounds
    from collections import Counter

    diffs: Counter = Counter()
    samples: dict[tuple, list[str]] = {}
    compared = 0
    with open(_CORPUS_PATH, "r", encoding="utf-8") as handle:
        for line in itertools.islice(handle, start, end):
            if not line.strip():
                continue
            record = json.loads(line)
            event = {
                "event": "tool.pre",
                "tool": (record.get("input") or {}).get("tool"),
                "arguments": (record.get("input") or {}).get("arguments"),
                "agent": "ops",
                "cwd": _ORG_ROOT,
            }
            current = _GUARD.evaluate(event)
            engine = _ENGINE.evaluate(event, _RULES)
            compared += 1
            if current == engine:
                continue
            signature = (
                str(event["tool"]),
                _decision_rule(current),
                _decision_rule(engine),
                (current or {}).get("deny"),
                (engine or {}).get("deny"),
            )
            diffs[signature] += 1
            if len(samples.setdefault(signature, [])) < 3:
                samples[signature].append(str(record.get("key") or ""))
    return {
        "compared": compared,
        "differences": {repr(key): value for key, value in diffs.items()},
        "samples": {repr(key): value for key, value in samples.items()},
    }


# Named intended behaviour changes from docs/behaviour-contract.md sec 3.
INTENDED_CHANGES: dict[tuple, tuple[str, str]] = {
    ("guard_routed", "deny_bash_read"): (
        "sec 3 Read routing",
        "SI-171/SI-186 route a safe bash read to the per-verb cap instead"
        " of denying (guard-tool.py:2007 _bash_read_route)",
    ),
    ("deny_shadowed_program", None): (
        "sec 3 deny_shadowed_program",
        "SI-248 shadowed-program audit is off by default when configured"
        " disabled; warning/enforce are the configured modes (guard-tool.py:809)",
    ),
}


def classify_mismatch(
    tool: str,
    current_rule: str | None,
    engine_rule: str | None,
) -> dict:
    """Classify a guard-vs-engine mismatch as intended (contract sec 3) or bug."""
    intended = INTENDED_CHANGES.get((current_rule, engine_rule))
    if intended:
        section, detail = intended
        return {
            "classification": "intended",
            "contract": section,
            "detail": detail,
            "tool": tool,
            "current_rule": current_rule,
            "engine_rule": engine_rule,
        }
    return {
        "classification": "bug",
        "contract": "not named in docs/behaviour-contract.md sec 3",
        "detail": "fix the new rule engine before switching it in",
        "tool": tool,
        "current_rule": current_rule,
        "engine_rule": engine_rule,
    }


def run_differential(corpus_path: str | Path) -> dict:
    """Compare current guard and new engine over the guard corpus."""
    path = Path(corpus_path)
    with path.open(encoding="utf-8") as handle:
        count = sum(1 for line in handle if line.strip())
    bounds = []
    step = max(1, (count + CHUNKS - 1) // CHUNKS)
    for start in range(0, count, step):
        bounds.append((start, min(count, start + step)))
    compared = 0
    differences: dict = {}
    samples: dict = {}
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=min(WORKERS, max(1, len(bounds))),
        initializer=_worker_init,
        initargs=(str(GUARD_PATH), str(path), str(ROOT)),
    ) as pool:
        for result in pool.map(_worker_run, bounds):
            compared += result["compared"]
            for key, value in result["differences"].items():
                differences[key] = differences.get(key, 0) + value
            for key, value in result["samples"].items():
                target = samples.setdefault(key, [])
                for item in value:
                    if len(target) < 3 and item not in target:
                        target.append(item)
    total = sum(differences.values())
    classified = []
    for key, occurrences in sorted(differences.items()):
        signature = ast.literal_eval(key)
        tool, current_rule, engine_rule = signature[0], signature[1], signature[2]
        verdict = classify_mismatch(tool, current_rule, engine_rule)
        verdict["occurrences"] = occurrences
        verdict["samples"] = samples.get(key, [])
        classified.append(verdict)
    return {
        "corpus": str(path),
        "compared": compared,
        "differences": total,
        "mismatches": classified,
    }


def _corpus_path_or_skip(test: unittest.TestCase) -> Path:
    directory = corpus_dir()
    if directory is None:
        test.skipTest(
            "guard corpus not found; set AGENTS_GUARD_CORPUS to"
            " runtime/corpus/guard.jsonl"
        )
    return directory / CORPUS_NAME


class GuardDifferentialTests(unittest.TestCase):
    def test_corpus_manifest_matches_the_recorded_guard_corpus(self) -> None:
        directory = corpus_dir()
        if directory is None:
            self.skipTest(
                "guard corpus not found; set AGENTS_GUARD_CORPUS to"
                " runtime/corpus/guard.jsonl"
            )
        manifest = corpus.load_manifest(directory)
        entry = manifest["decision_points"]["guard"]
        self.assertEqual(entry["file"], CORPUS_NAME)
        self.assertGreater(entry["count"], 0)

    def test_new_rule_engine_is_not_the_current_guard_module(self) -> None:
        source = Path(guard_rules.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imports = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        self.assertNotIn("guard_tool", imports)
        self.assertFalse(
            any(name.endswith("guard-tool") for name in imports),
            "the new rule engine must not import the current guard",
        )
        self.assertTrue(callable(getattr(guard_rules, "evaluate", None)))
        self.assertTrue(guard_rules.RULES)

    def test_every_contract_rule_group_has_a_named_rule(self) -> None:
        ids = {rule.rule for rule in guard_rules.RULES}
        for expected in (
            "deny_git_in_org_root",
            "deny_force_push",
            "deny_pr_merge_non_lead",
            "deny_pr_self_review",
            "deny_outbound_secrets",
            "deny_copilot_env_write",
            "deny_create_existing_path",
            "deny_kill_non_numeric_pid",
            "deny_bash_read",
            "deny_send_operator",
            "deny_guard_approve",
        ):
            with self.subTest(rule=expected):
                self.assertIn(expected, ids)

    def test_mismatch_classifier_names_contract_or_bug(self) -> None:
        intended = classify_mismatch(
            "bash", "guard_routed", "deny_bash_read"
        )
        self.assertEqual(intended["classification"], "intended")
        self.assertIn("sec 3", intended["contract"])
        bug = classify_mismatch("bash", "deny_force_push", None)
        self.assertEqual(bug["classification"], "bug")
        self.assertIn("sec 3", bug["contract"])

    def test_differential_over_guard_corpus(self) -> None:
        path = _corpus_path_or_skip(self)
        report = run_differential(path)
        summary = (
            f"guard differential: compared={report['compared']}"
            f" differences={report['differences']}"
        )
        print("\n" + summary)
        for mismatch in report["mismatches"]:
            print(
                f"  {mismatch['classification']}: {mismatch['tool']}"
                f" {mismatch['current_rule']!r} -> {mismatch['engine_rule']!r}"
                f" x{mismatch['occurrences']} ({mismatch['contract']})"
            )
        self.assertGreater(report["compared"], 0)
        bugs = [
            item
            for item in report["mismatches"]
            if item["classification"] == "bug"
        ]
        self.assertEqual(
            bugs,
            [],
            f"{len(bugs)} unclassified guard differences: {bugs[:3]}",
        )


if __name__ == "__main__":
    unittest.main()
