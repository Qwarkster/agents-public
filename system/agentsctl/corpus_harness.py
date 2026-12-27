"""Track 2 differential gate: run all three differentials over the fresh corpus.

The differential unittest modules skip when ``runtime/corpus`` is absent, so a
stale or missing corpus cannot fail them. This module is the repeatable gate:
it verifies the corpus manifest first and fails (never skips) on a missing,
mismatched, empty or stale manifest, then runs the guard differential
(``system/hooks/guard-tool.py`` vs ``system/agentsctl/guard_rules.py``), the
prompt differential (``prompt_differential.run_differential``) and the result
classifier differential (``test_result_classifier_differential``). Each
decision point prints one bounded summary line and the gate exits non-zero if
any difference is unclassified/blocking or any compared differential is
non-zero. The prompt recorded differences are historical prompts vs the
current builder; they are allowed only when every one classifies under a named
``docs/behaviour-contract.md`` sec 5 rule.

Refresh first with ``./agentsctl corpus extract --days 7 --json`` (the weekly
zero-LLM ``corpus-refresh`` job does the same on home).
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import corpus

ROOT = Path(__file__).resolve().parents[2]
SUMMARY_LIMIT = 180
REFRESH_HINT = "./agentsctl corpus extract --days 7 --json"


class HarnessError(ValueError):
    """The harness cannot verify the corpus or run one differential."""


def parse_now(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC override for freshness checks."""
    if value is None:
        return None
    parsed = corpus._parse_ts(value)
    if parsed is None:
        raise HarnessError(f"--now is not an ISO-8601 timestamp: {value!r}")
    return parsed.astimezone(timezone.utc)


def _bound(text: object) -> str:
    value = " ".join(str(text).split())
    if len(value) <= SUMMARY_LIMIT:
        return value
    return value[: SUMMARY_LIMIT - 3] + "..."


def _int(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _data_through(manifest: dict) -> datetime | None:
    latest: datetime | None = None
    for name in corpus.DECISION_POINTS:
        entry = ((manifest.get("decision_points") or {}).get(name) or {})
        parsed = corpus._parse_ts((entry.get("window") or {}).get("to"))
        if parsed is not None and (latest is None or parsed > latest):
            latest = parsed
    return latest


def verify_manifest(
    manifest: dict,
    *,
    now: datetime | None = None,
    max_age_days: int | None = None,
) -> dict:
    """Check the manifest is non-empty and fresh; return freshness metadata."""
    window_days = _int(manifest.get("window_days")) or corpus.DEFAULT_DAYS
    limit = window_days + 1 if max_age_days is None else _int(max_age_days)
    if limit < 1:
        raise HarnessError("--max-age-days must be at least 1")
    points = manifest.get("decision_points") or {}
    empty = [
        name
        for name in corpus.DECISION_POINTS
        if _int((points.get(name) or {}).get("count")) <= 0
    ]
    if empty:
        raise HarnessError(
            f"corpus is empty for decision point(s): {', '.join(empty)};"
            f" refresh with `{REFRESH_HINT}`"
        )
    latest = _data_through(manifest)
    if latest is None:
        raise HarnessError(
            f"corpus manifest has no data window; refresh with `{REFRESH_HINT}`"
        )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = current - latest
    if age > timedelta(days=limit):
        raise HarnessError(
            f"stale corpus: newest window end {corpus._format_ts(latest)} is"
            f" older than {limit}d; refresh with `{REFRESH_HINT}`"
        )
    return {
        "window_days": window_days,
        "max_age_days": limit,
        "data_through": corpus._format_ts(latest),
    }


def _guard_summary(report: dict) -> dict:
    compared = _int(report.get("compared"))
    differences = _int(report.get("differences"))
    mismatches = list(report.get("mismatches") or [])
    unclassified = sum(
        1 for item in mismatches if item.get("classification") != "intended"
    )
    ok = compared > 0 and differences == 0 and unclassified == 0
    line = (
        f"guard: compared={compared} differences={differences}"
        f" unclassified={unclassified} verdict={'pass' if ok else 'fail'}"
    )
    return {
        "ok": ok,
        "verdict": "pass" if ok else "fail",
        "line": line,
        "compared": compared,
        "differences": differences,
        "unclassified": unclassified,
    }


def _prompt_summary(fixture: dict) -> dict:
    manifest = fixture.get("manifest") or {}
    replay = fixture.get("replay") or {}
    recorded = fixture.get("recorded") or {}
    baseline = manifest.get("baseline") or {}
    baseline_count = _int(baseline.get("count"))
    baseline_sha = str(baseline.get("sha256") or "")
    replay_compared = _int(replay.get("compared"))
    replay_differences = _int(replay.get("differences"))
    replay_unclassified = _int(replay.get("unclassified"))
    recorded_differences = _int(recorded.get("differences"))
    recorded_unclassified = _int(recorded.get("unclassified"))
    rules = recorded.get("rule_counts") or {}
    unnamed = sorted(
        name for name in rules if name not in set(_prompt_named_rules())
    )
    candidate_sha = str(replay.get("candidate_sha256") or "")
    sha_ok = not baseline_sha or not candidate_sha or candidate_sha == baseline_sha
    ok = (
        baseline_count > 0
        and replay_compared == baseline_count
        and replay_differences == 0
        and replay_unclassified == 0
        and recorded_unclassified == 0
        and not unnamed
        and sha_ok
    )
    unclassified = replay_unclassified + recorded_unclassified
    line = (
        f"prompt: baseline={baseline_count} replay_compared={replay_compared}"
        f" replay_differences={replay_differences}"
        f" recorded_differences={recorded_differences}"
        f" unclassified={unclassified} unnamed_rules={len(unnamed)}"
        f" verdict={'pass' if ok else 'fail'}"
    )
    return {
        "ok": ok,
        "verdict": "pass" if ok else "fail",
        "line": line,
        "baseline_count": baseline_count,
        "replay_compared": replay_compared,
        "replay_differences": replay_differences,
        "recorded_differences": recorded_differences,
        "unclassified": unclassified,
        "unnamed_rules": unnamed,
    }


def _result_summary(report: dict) -> dict:
    compared = _int(report.get("compared"))
    differences = _int(report.get("differences"))
    mismatches = list(report.get("mismatches") or [])
    unclassified = sum(
        1 for item in mismatches if item.get("classification") != "intended"
    )
    ok = compared > 0 and differences == 0 and unclassified == 0
    line = (
        f"result: compared={compared} differences={differences}"
        f" unclassified={unclassified} verdict={'pass' if ok else 'fail'}"
    )
    return {
        "ok": ok,
        "verdict": "pass" if ok else "fail",
        "line": line,
        "compared": compared,
        "differences": differences,
        "unclassified": unclassified,
    }


def _prompt_named_rules() -> tuple[str, ...]:
    from . import prompt_differential

    return prompt_differential.NAMED_RULES


def default_runners(runtime_dir: Path | str, repo_root: Path | str | None = None) -> dict:
    """The three real differentials over ``runtime_dir/corpus``."""
    runtime = Path(runtime_dir).resolve()
    root = Path(repo_root).resolve() if repo_root is not None else ROOT
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from system.tests import test_guard_differential as guard_tests
    from system.tests import test_result_classifier_differential as result_tests

    from . import prompt_differential

    def guard(corpus_dir: Path) -> dict:
        return guard_tests.run_differential(corpus_dir / "guard.jsonl")

    def prompt(corpus_dir: Path) -> dict:
        with tempfile.TemporaryDirectory(prefix="corpus-gate-") as tmp:
            return prompt_differential.run_differential(
                runtime, repo_root=root, out_dir=Path(tmp)
            )

    def result(corpus_dir: Path) -> dict:
        return result_tests.run_differential(corpus_dir / "result.jsonl")

    return {"guard": guard, "prompt": prompt, "result": result}


def run_harness(
    runtime_dir: Path | str,
    *,
    corpus_dir: Path | str | None = None,
    now: datetime | None = None,
    max_age_days: int | None = None,
    runners: dict | None = None,
    repo_root: Path | str | None = None,
) -> dict:
    """Verify the corpus and run all three differentials; never skips."""
    runtime = Path(runtime_dir)
    directory = Path(corpus_dir) if corpus_dir is not None else runtime / "corpus"
    manifest = corpus.load_manifest(directory)
    freshness = verify_manifest(
        manifest, now=now, max_age_days=max_age_days
    )
    if runners is None:
        if directory.resolve() != (runtime / "corpus").resolve():
            raise HarnessError(
                "the prompt differential reads <runtime>/corpus;"
                " pass runners explicitly for a custom corpus directory"
            )
        runners = default_runners(runtime, repo_root=repo_root)

    points: dict[str, dict] = {}
    lines: list[str] = []
    for name, summarize in (
        ("guard", _guard_summary),
        ("prompt", _prompt_summary),
        ("result", _result_summary),
    ):
        try:
            report = runners[name](directory)
            summary = summarize(report)
        except Exception as exc:  # one failed differential still reports all three
            message = _bound(f"{name} differential failed: {type(exc).__name__}: {exc}")
            summary = {
                "ok": False,
                "verdict": "fail",
                "line": f"{name}: error={_bound(exc)} verdict=fail",
                "error": message,
            }
        points[name] = summary
        lines.append(summary["line"])

    ok = all(point["ok"] for point in points.values())
    return {
        "ok": ok,
        "corpus": str(directory),
        "manifest_sha256": str(manifest.get("manifest_sha256") or ""),
        "window_days": freshness["window_days"],
        "max_age_days": freshness["max_age_days"],
        "data_through": freshness["data_through"],
        "summary": lines,
        "decision_points": points,
    }


def render(report: dict) -> str:
    """Bounded human output: manifest line plus one summary line per point."""
    lines = [
        f"corpus: manifest_sha256={report.get('manifest_sha256') or '-'}"
        f" window_days={report.get('window_days')}"
        f" data_through={report.get('data_through') or '-'}"
    ]
    lines.extend(report.get("summary") or [])
    lines.append(f"harness gate: {'pass' if report.get('ok') else 'fail'}")
    return "\n".join(_bound(line) for line in lines)
