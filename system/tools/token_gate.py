"""Deterministic offline token/cost regression gate (SI-040).

Compares the prompt tokens of a committed scenario set against a committed
baseline and fails when any scenario (or the total) grows by more than the
tolerance (10% by default). The counter is a dependency-free approximation of a
BPE tokenizer: it needs no network, no model and no tokenizer download, so the
gate is deterministic on a fresh CI runner and on a laptop alike.

    python3 system/tools/token_gate.py --check
    python3 system/tools/token_gate.py --update-baseline

Exit codes: 0 = pass, 1 = regression, 2 = fixture/baseline error.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = ROOT / "system" / "tests" / "fixtures" / "token_gate"
SCENARIOS_PATH = FIXTURES_DIR / "scenarios.json"
BASELINE_PATH = FIXTURES_DIR / "baseline.json"

TOKENIZER_ID = "offline-bpe-approx-v1"
BASELINE_VERSION = 1
DEFAULT_TOLERANCE = 0.10

# Word runs and single non-space characters. Long runs are split the way BPE
# merges ASCII words into ~4-character pieces; punctuation is one token each.
_CHUNK_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")


class FixtureError(RuntimeError):
    """The fixture set or the baseline is unusable."""


def count_tokens(text: str) -> int:
    """Approximate token count for ``text`` (deterministic, no network)."""
    total = 0
    for chunk in _CHUNK_RE.findall(text):
        if len(chunk) == 1:
            total += 1
        else:
            total += max(1, math.ceil(len(chunk) / 4))
    return total


def load_scenarios(path: Path = SCENARIOS_PATH) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FixtureError(f"scenario file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise FixtureError(f"scenario file is not valid JSON: {path}: {exc}") from exc
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise FixtureError(f"{path}: 'scenarios' must be a non-empty list")
    seen: set[str] = set()
    for scenario in scenarios:
        name = scenario.get("name")
        segments = scenario.get("segments")
        if not isinstance(name, str) or not name:
            raise FixtureError(f"{path}: every scenario needs a non-empty name")
        if name in seen:
            raise FixtureError(f"{path}: duplicate scenario {name!r}")
        seen.add(name)
        if not isinstance(segments, dict) or not segments:
            raise FixtureError(f"{path}: scenario {name!r} needs non-empty 'segments'")
        for segment, text in segments.items():
            if not isinstance(text, str):
                raise FixtureError(
                    f"{path}: scenario {name!r} segment {segment!r} must be a string"
                )
    return scenarios


def measure(scenarios: list[dict]) -> dict:
    """Token counts per scenario/segment plus the scenario total."""
    measured: dict[str, dict] = {}
    for scenario in scenarios:
        segments = {
            name: count_tokens(text) for name, text in scenario["segments"].items()
        }
        measured[scenario["name"]] = {
            "segments": segments,
            "total": sum(segments.values()),
        }
    return measured


def load_baseline(path: Path = BASELINE_PATH) -> dict:
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FixtureError(
            f"baseline not found: {path} (generate it with --update-baseline)"
        ) from exc
    except json.JSONDecodeError as exc:
        raise FixtureError(f"baseline is not valid JSON: {path}: {exc}") from exc
    if baseline.get("version") != BASELINE_VERSION:
        raise FixtureError(
            f"{path}: baseline version {baseline.get('version')!r} != {BASELINE_VERSION}"
        )
    if baseline.get("tokenizer") != TOKENIZER_ID:
        raise FixtureError(
            f"{path}: baseline tokenizer {baseline.get('tokenizer')!r} != {TOKENIZER_ID}; "
            "regenerate it with --update-baseline"
        )
    if not isinstance(baseline.get("scenarios"), dict):
        raise FixtureError(f"{path}: 'scenarios' must be an object")
    return baseline


def compare(
    measured: dict,
    baseline: dict,
    tolerance: float = DEFAULT_TOLERANCE,
) -> tuple[list[dict], list[str]]:
    """Return (regressions, warnings).

    A regression is growth strictly above ``tolerance``. A scenario missing from
    the baseline is a regression: it must be baselined before it can be guarded.
    A baseline scenario no longer in the fixture set only produces a warning.
    """
    regressions: list[dict] = []
    warnings: list[str] = []
    baseline_scenarios = baseline.get("scenarios", {})

    for name in sorted(measured):
        current = measured[name]["total"]
        entry = baseline_scenarios.get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("total"), int):
            regressions.append(
                {
                    "scenario": name,
                    "baseline": None,
                    "current": current,
                    "growth": None,
                    "reason": "no baseline entry; run --update-baseline and explain the bump in the PR body",
                }
            )
            continue
        previous = entry["total"]
        growth = (current - previous) / previous if previous else (0.0 if current == 0 else 1.0)
        if previous <= 0:
            if current > 0:
                regressions.append(
                    {
                        "scenario": name,
                        "baseline": previous,
                        "current": current,
                        "growth": growth,
                        "reason": "baseline has no tokens to compare against",
                    }
                )
            continue
        if growth > tolerance + 1e-9:
            regressions.append(
                {
                    "scenario": name,
                    "baseline": previous,
                    "current": current,
                    "growth": growth,
                    "reason": f"grew {growth:+.1%}, tolerance {tolerance:.0%}",
                }
            )

    for name in sorted(set(baseline_scenarios) - set(measured)):
        warnings.append(
            f"baseline scenario {name!r} is no longer in the fixture set (kept for reference)"
        )

    shared = [name for name in measured if name in baseline_scenarios]
    if shared:
        current_total = sum(measured[name]["total"] for name in shared)
        baseline_total = sum(baseline_scenarios[name]["total"] for name in shared)
        if baseline_total > 0:
            growth = (current_total - baseline_total) / baseline_total
            if growth > tolerance + 1e-9:
                regressions.append(
                    {
                        "scenario": "*total*",
                        "baseline": baseline_total,
                        "current": current_total,
                        "growth": growth,
                        "reason": f"scenario total grew {growth:+.1%}, tolerance {tolerance:.0%}",
                    }
                )
    return regressions, warnings


def build_baseline(measured: dict) -> dict:
    return {
        "version": BASELINE_VERSION,
        "tokenizer": TOKENIZER_ID,
        "tolerance": DEFAULT_TOLERANCE,
        "scenarios": {
            name: {"segments": data["segments"], "total": data["total"]}
            for name, data in sorted(measured.items())
        },
    }


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="compare against the baseline (default)")
    mode.add_argument(
        "--update-baseline",
        action="store_true",
        help="rewrite the baseline from the current fixtures",
    )
    mode.add_argument(
        "--responses",
        action="store_true",
        help="measure detailed vs concise response bytes (SI-059)",
    )
    parser.add_argument("--fixtures", type=Path, default=SCENARIOS_PATH)
    parser.add_argument(
        "--response-fixtures", type=Path, default=RESPONSES_PATH,
        help="canned read-verb payloads for --responses",
    )
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    parser.add_argument(
        "--tolerance",
        type=float,
        default=DEFAULT_TOLERANCE,
        help=f"allowed growth fraction (default {DEFAULT_TOLERANCE})",
    )
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    args = parser.parse_args(argv)

    if args.responses:
        try:
            scenarios = load_responses(args.response_fixtures)
            report = measure_responses(scenarios)
        except FixtureError as exc:
            print(f"token_gate: {exc}", file=sys.stderr)
            return 2
        drift = [
            scenario["name"]
            for scenario in scenarios
            if scenario.get("detailed_bytes") is not None
            and report["scenarios"][scenario["name"]]["detailed_bytes"]
            != scenario["detailed_bytes"]
        ]
        ok = report["median_reduction"] >= MIN_MEDIAN_REDUCTION and not drift
        if args.json:
            print(json.dumps({**report, "drift": drift, "ok": ok}, indent=2, sort_keys=True))
        else:
            for name in sorted(report["scenarios"]):
                row = report["scenarios"][name]
                print(
                    f"  {name:22s} {row['verb']:14s} {row['detailed_bytes']:7d} -> "
                    f"{row['concise_bytes']:6d} bytes  {row['reduction']:+.1%}"
                )
            print(
                f"median per-verb reduction {report['median_reduction']:.1%} "
                f"(floor {MIN_MEDIAN_REDUCTION:.0%})"
            )
            if drift:
                print("detailed output drifted for: " + ", ".join(drift))
            print("OK" if ok else "FAIL")
        return 0 if ok else 1

    try:
        scenarios = load_scenarios(args.fixtures)
        measured = measure(scenarios)
    except FixtureError as exc:
        print(f"token_gate: {exc}", file=sys.stderr)
        return 2

    if args.update_baseline:
        _write_json(args.baseline, build_baseline(measured))
        total = sum(data["total"] for data in measured.values())
        if args.json:
            print(json.dumps({"baseline": str(args.baseline), "total": total}, sort_keys=True))
        else:
            print(f"Baseline written: {args.baseline}")
            print(f"Scenarios: {len(measured)}  total prompt tokens: {total}")
            print(
                "Baseline bump rule: say in the pull request body which scenario grew, by how "
                "much, and why (see system/tools/README.md)."
            )
        return 0

    try:
        baseline = load_baseline(args.baseline)
    except FixtureError as exc:
        print(f"token_gate: {exc}", file=sys.stderr)
        return 2

    regressions, warnings = compare(measured, baseline, args.tolerance)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": not regressions,
                    "tolerance": args.tolerance,
                    "measured": measured,
                    "regressions": regressions,
                    "warnings": warnings,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for name in sorted(measured):
            current = measured[name]["total"]
            entry = baseline.get("scenarios", {}).get(name)
            previous = entry.get("total") if isinstance(entry, dict) else None
            if previous is None:
                print(f"  {name:28s} {current:7d} tokens  (no baseline)")
            else:
                growth = (current - previous) / previous if previous else 0.0
                print(
                    f"  {name:28s} {current:7d} tokens  {growth:+.1%} vs {previous}"
                )
        if regressions:
            print(
                f"\nFAIL: {len(regressions)} prompt-token regression(s) above "
                f"{args.tolerance:.0%} tolerance"
            )
            for item in regressions:
                print(f"  - {item['scenario']}: {item['reason']}")
        else:
            print(f"\nOK: prompt tokens within {args.tolerance:.0%} of the baseline")

    return 1 if regressions else 0



# ---------------------------------------------------------------------------
# SI-059: response-byte scenarios for the opt-in concise read verbs
# ---------------------------------------------------------------------------

RESPONSES_PATH = FIXTURES_DIR / "responses.json"
MIN_MEDIAN_REDUCTION = 0.30


def load_responses(path: Path = RESPONSES_PATH) -> list[dict]:
    """Canned read-verb payloads: one scenario per covered verb response."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FixtureError(f"response fixture not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise FixtureError(f"response fixture is not valid JSON: {path}: {exc}") from exc
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise FixtureError(f"{path}: 'scenarios' must be a non-empty list")
    seen: set[str] = set()
    for scenario in scenarios:
        name = scenario.get("name")
        if not isinstance(name, str) or not name:
            raise FixtureError(f"{path}: every scenario needs a non-empty name")
        if name in seen:
            raise FixtureError(f"{path}: duplicate scenario {name!r}")
        seen.add(name)
        if not isinstance(scenario.get("verb"), str) or not scenario["verb"]:
            raise FixtureError(f"{path}: scenario {name!r} needs a 'verb'")
        if not isinstance(scenario.get("payload"), dict):
            raise FixtureError(f"{path}: scenario {name!r} needs a 'payload' object")
    return scenarios


def _default_renderers() -> dict:
    """Import the real per-verb renderers (stdlib only, no third-party deps)."""
    system = str(ROOT / "system")
    if system not in sys.path:
        sys.path.insert(0, system)
    from agentsctl import backlog, briefs, inbox, memory, metrics  # noqa: PLC0415

    return {
        "backlog": lambda payload, compact: backlog.render_rows(
            payload["items"],
            payload["totals"],
            payload.get("upcoming"),
            Path(payload["path"]),
            concise_mode=compact,
        ),
        "ls": lambda payload, compact: inbox.render_messages(
            payload["rows"], concise_mode=compact
        ),
        "show": lambda payload, compact: inbox.render_show(
            payload["message"],
            payload["runs"],
            payload["event_count"],
            concise_mode=compact,
            body_text=payload.get("body"),
        ),
        "metrics": lambda payload, compact: (
            metrics.render_concise(payload)
            if compact
            else metrics.render_table(payload)
        ),
        "memory-search": lambda payload, compact: memory.render_search(
            payload["results"], concise_mode=compact
        ),
        "memory-keys": lambda payload, compact: memory.render_keys(
            payload["items"], concise_mode=compact
        ),
        "brief": lambda payload, compact: briefs.render(
            payload["key"], payload["text"], concise_mode=compact
        ),
    }


def measure_responses(scenarios: list[dict], renderers: dict | None = None) -> dict:
    """Per-scenario detailed/concise bytes and the median per-verb reduction.

    Concise mode must keep the fields an agent acts on (checked by the test);
    this harness only measures size so a regression is visible in one number.
    """
    renderers = renderers or _default_renderers()
    rows: dict[str, dict] = {}
    by_verb: dict[str, list[float]] = {}
    for scenario in scenarios:
        name = scenario["name"]
        render = renderers.get(scenario["verb"])
        if render is None:
            raise FixtureError(f"no renderer for verb {scenario['verb']!r} ({name})")
        detailed = render(scenario["payload"], False)
        compact = render(scenario["payload"], True)
        detailed_bytes = len(detailed.encode("utf-8"))
        concise_bytes = len(compact.encode("utf-8"))
        reduction = (
            (detailed_bytes - concise_bytes) / detailed_bytes if detailed_bytes else 0.0
        )
        rows[name] = {
            "verb": scenario["verb"],
            "detailed_bytes": detailed_bytes,
            "concise_bytes": concise_bytes,
            "reduction": reduction,
        }
        by_verb.setdefault(scenario["verb"], []).append(reduction)
    import statistics

    verb_medians = {
        verb: statistics.median(values) for verb, values in sorted(by_verb.items())
    }
    median_reduction = statistics.median(verb_medians.values()) if verb_medians else 0.0
    return {
        "scenarios": rows,
        "verbs": verb_medians,
        "median_reduction": median_reduction,
        "min_reduction": min(verb_medians.values()) if verb_medians else 0.0,
        "total_detailed_bytes": sum(row["detailed_bytes"] for row in rows.values()),
        "total_concise_bytes": sum(row["concise_bytes"] for row in rows.values()),
    }

if __name__ == "__main__":
    raise SystemExit(main())
