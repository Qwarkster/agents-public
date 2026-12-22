"""Offline routing-accuracy sample for SI-031.

The cheap tier routes mail without changing the routing contract: an inbound
message must still reach the same owner and the same message type. This script
replays the deterministic intake router over a committed sample of real inbound
email so the agreement rate can be scored offline, before a tier is switched.

    python3 system/tools/routing_accuracy.py --dump   # rebuild the sample from agents.sqlite
    python3 system/tools/routing_accuracy.py          # score the committed sample

Scoring exits non-zero when owner or type agreement is below ``--min`` (0.90 by
default), so the sample can gate a config change rather than merely describe it.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "system"))

from agentsctl.config import Org  # noqa: E402
from agentsctl.email_intake import KIND_TYPES, _kind, _metadata, _route_agent  # noqa: E402

SAMPLE = ROOT / "system" / "tests" / "fixtures" / "si031_routing_sample.jsonl"
ORG_PATH = ROOT / "system" / "config" / "org.json"
DB_PATH = ROOT / "runtime" / "db" / "agents.sqlite"
HUMAN = "owner@example.com"


def dump(limit: int, db: Path = DB_PATH) -> int:
    """Rebuild the sample from accepted human mail and the routing it produced."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = conn.execute(
        """
        select e.subject, m.body, m.recipient, m.type, m.root_id,
               m.reply_to, p.recipient as thread_owner
          from email_messages e
          join messages m on m.id = e.agent_message_id
          left join messages p on p.id = m.reply_to
         where e.status = 'accepted'
           and e.sender = ?
           and length(m.body) > 0
         order by e.received_at desc
        """,
        (HUMAN,),
    ).fetchall()
    seen: set[tuple[str, str]] = set()
    out = []
    for subject, body, owner, kind, root, reply_to, thread_owner in rows:
        key = (subject or "", body or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "id": root,
                "sender": HUMAN,
                "subject": subject,
                "body": body,
                "owner": owner,
                "type": kind,
                "reply_to": reply_to,
                "thread_owner": thread_owner,
            }
        )
        if len(out) >= limit:
            break
    SAMPLE.parent.mkdir(parents=True, exist_ok=True)
    SAMPLE.write_text("".join(json.dumps(row) + "\n" for row in out), encoding="utf-8")
    print(f"wrote {len(out)} samples to {SAMPLE.relative_to(ROOT)}")
    return 0


def evaluate(minimum: float) -> tuple[dict, int]:
    org = Org.load(ORG_PATH)
    agents = set(org.agents)
    default = org.defaults.get("default_agent", "main")
    rows = [
        json.loads(line)
        for line in SAMPLE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(rows) < 50:
        print(f"sample too small: {len(rows)} < 50", file=sys.stderr)
        return 2
    owner_ok = type_ok = both = 0
    failures = []
    for row in rows:
        # Same context intake has: the reply header names the thread's owner and
        # In-Reply-To decides the reply/default kind.
        thread_owner = row.get("thread_owner")
        headers = {"X-Agents-Agent": thread_owner} if thread_owner else {}
        got_owner = _route_agent(row["subject"], row["body"], headers, agents, default)
        meta = _metadata(row["body"], org)
        kind = _kind(row["subject"], row["body"], headers, is_reply=bool(row.get("reply_to")))
        got_type = meta["type"] if meta["type"] != "task" else KIND_TYPES.get(kind, meta["type"])
        owner_hit = got_owner == row["owner"]
        type_hit = got_type == row["type"]
        owner_ok += owner_hit
        type_ok += type_hit
        both += owner_hit and type_hit
        if not (owner_hit and type_hit):
            failures.append(
                {
                    "id": row["id"],
                    "subject": row["subject"],
                    "owner": {"expected": row["owner"], "got": got_owner},
                    "type": {"expected": row["type"], "got": got_type},
                }
            )
    total = len(rows)
    result = {
        "sample": str(SAMPLE.relative_to(ROOT)),
        "messages": total,
        "owner_accuracy": round(owner_ok / total, 4),
        "type_accuracy": round(type_ok / total, 4),
        "joint_accuracy": round(both / total, 4),
        "min": minimum,
        "failures": failures,
    }
    code = 0 if min(result["owner_accuracy"], result["type_accuracy"]) >= minimum else 1
    return result, code


def score(minimum: float) -> int:
    result, code = evaluate(minimum)
    print(json.dumps(result, indent=2))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", action="store_true", help="rebuild the sample from the live DB")
    parser.add_argument("--limit", type=int, default=60, help="samples to dump")
    parser.add_argument("--min", type=float, default=0.90, help="required accuracy")
    args = parser.parse_args(argv)
    return dump(args.limit) if args.dump else score(args.min)


if __name__ == "__main__":
    raise SystemExit(main())
