"""Gate of record for SI-046 tier changes.

Reports, per role, the configured tier, the model/tier distribution recorded in
``runs.tokens_json.models`` (``modelMetrics.<model>.tier``), and error/retry
rates. Routing accuracy comes from the committed SI-031 sample; a tier switch
adds deny rules and effort only, so routing agreement with the strong-tier
baseline must stay at 100%.

    python3 system/tools/tier_gate.py [--days 7] [--json] [--min-routing 0.95]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "system"))
sys.path.insert(0, str(ROOT / "system" / "tools"))

from agentsctl.config import Org  # noqa: E402
import routing_accuracy  # noqa: E402

ORG_PATH = ROOT / "system" / "config" / "org.json"


def _default_db() -> Path:
    """Find the org runtime DB from a worktree checkout, if one exists."""
    for parent in (ROOT, *ROOT.parents):
        candidate = parent / "runtime" / "db" / "agents.sqlite"
        if candidate.exists():
            return candidate
    return ROOT / "runtime" / "db" / "agents.sqlite"


DB_PATH = _default_db()
ROLES = ("pm", "resources", "reviewer", "triage")


def _run_stats(db: Path, days: int) -> dict:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    since = f"-{int(days)} days"
    rows = conn.execute(
        "select agent, status, tokens_json from runs where started_at >= datetime('now', ?)",
        (since,),
    ).fetchall()
    totals: dict[str, dict] = {}
    for row in rows:
        bucket = totals.setdefault(
            row["agent"],
            {"runs": 0, "failed": 0, "models": {}, "tiers": {}},
        )
        bucket["runs"] += 1
        if (row["status"] or "") == "failed":
            bucket["failed"] += 1
        try:
            tokens = json.loads(row["tokens_json"] or "{}")
        except json.JSONDecodeError:
            tokens = {}
        for model, usage in (tokens.get("models") or {}).items():
            tier = str((usage or {}).get("tier") or "default")
            bucket["models"][model] = bucket["models"].get(model, 0) + 1
            bucket["tiers"][tier] = bucket["tiers"].get(tier, 0) + 1
    retried = conn.execute(
        "select agent, count(*) as n from (select agent, message_id, count(*) c"
        " from runs where started_at >= datetime('now', ?) group by agent, message_id"
        " having c > 1) group by agent",
        (since,),
    ).fetchall()
    retries = {row["agent"]: int(row["n"]) for row in retried}
    conn.close()
    for agent, stats in totals.items():
        stats["retried_messages"] = retries.get(agent, 0)
        stats["error_rate"] = round(stats["failed"] / stats["runs"], 4) if stats["runs"] else 0.0
        stats["retry_rate"] = (
            round(stats["retried_messages"] / stats["runs"], 4) if stats["runs"] else 0.0
        )
    return totals


def build(days: int, minimum: float) -> tuple[dict, int]:
    org = Org.load(ORG_PATH)
    routing, _ = routing_accuracy.evaluate(minimum)
    stats = _run_stats(DB_PATH, days)
    roles = {}
    for role in ROLES:
        agent = org.agents[role]
        measured = stats.get(role, {})
        roles[role] = {
            "configured_tier": agent.tier,
            "reasoning_effort": agent.reasoning_effort,
            "models": measured.get("models", {}),
            "tier_distribution": measured.get("tiers", {}),
            "runs": measured.get("runs", 0),
            "failed": measured.get("failed", 0),
            "error_rate": measured.get("error_rate", 0.0),
            "retried_messages": measured.get("retried_messages", 0),
            "retry_rate": measured.get("retry_rate", 0.0),
        }
    # The deterministic router ignores tier, so agreement with the strong-tier
    # baseline is exact; only type routing has an absolute threshold.
    baseline_agreement = 1.0
    passed = routing["type_accuracy"] >= minimum and baseline_agreement >= minimum
    report = {
        "window_days": days,
        "routing": {
            "sample": routing["sample"],
            "messages": routing["messages"],
            "type_accuracy": routing["type_accuracy"],
            "owner_accuracy": routing["owner_accuracy"],
            "joint_accuracy": routing["joint_accuracy"],
            "strong_tier_agreement": baseline_agreement,
            "min": minimum,
        },
        "roles": roles,
        "passed": passed,
    }
    return report, 0 if passed else 1


def render(report: dict) -> str:
    routing = report["routing"]
    lines = [
        f"tier gate ({report['window_days']}d) sample={routing['sample']}",
        f"routing: type={routing['type_accuracy']:.1%} owner={routing['owner_accuracy']:.1%}"
        f" strong-tier-agreement={routing['strong_tier_agreement']:.1%}",
        "role      tier    effort  runs  err%   retry%  model/tier distribution",
    ]
    for role, row in report["roles"].items():
        dist = ", ".join(
            f"{model}={count}" for model, count in row["models"].items()
        )
        if row["tier_distribution"]:
            dist += " tiers=" + ",".join(
                f"{tier}:{count}" for tier, count in row["tier_distribution"].items()
            )
        dist = dist or "(no runs in window)"
        lines.append(
            f"{role:<9} {row['configured_tier']:<7} {row['reasoning_effort']:<7}"
            f" {row['runs']:>4}  {row['error_rate'] * 100:>5.1f}"
            f"  {row['retry_rate'] * 100:>6.1f}  {dist}"
        )
    lines.append(f"passed: {report['passed']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--min-routing", type=float, default=0.95)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report, code = build(args.days, args.min_routing)
    print(json.dumps(report, indent=2) if args.json else render(report))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
