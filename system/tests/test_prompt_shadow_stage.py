"""SI-247: keys-only shadow stage receipts and the metrics shadow report.

A shadow stage computes the proposed memory value ranking alongside the current
one, never changes the delivered prompt bytes, and writes only keys/counts plus a
hashed control sample to ``runtime/usage/shadow/<stage>.jsonl``. The metrics
report scores a later recall/re-teach of a would-drop key as a miss against the
hashed control sample and waits for 14 days / 200 sessions / an outcome.

Run with:
    python3 -m unittest system.tests.test_prompt_shadow_stage -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, memory, metrics, prompts, shadow  # noqa: E402
from agentsctl.config import AgentConfig, ConfigError, Org, Settings  # noqa: E402

FIXED_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
STAGE = shadow.STAGE_MEMORY_VALUE_RANKING
SECRET = "VALUE-SECRET-123"


def _org(home: Path, agent: AgentConfig, *, policies: dict | None = None) -> Org:
    return Org(
        agents={agent.name: agent},
        projects={},
        schedules=[],
        defaults={},
        source=home / "system" / "config" / "org.json",
        prompt={"memory_values": 1},
        policies={} if policies is None else policies,
    )


def _log_rec(
    moment: datetime,
    session: str,
    *,
    dropped: list[str],
    control: list[str],
    keys: list[str],
    agent: str = "ops",
) -> dict:
    return {
        "ts": db.iso(moment),
        "stage": STAGE,
        "agent": agent,
        "session": session,
        "message_id": f"msg_{session}",
        "would_change": bool(dropped),
        "would_drop": len(dropped),
        "would_add": 0,
        "dropped": dropped,
        "added": [],
        "keys": keys,
        "proposed_keys": [],
        "control_sample": control,
    }


class ShadowStageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="generalist", role="Generalist")
        self.message = {
            "id": "msg_si247",
            "root_id": "root_si247",
            "reply_to": None,
            "sender": "main",
            "type": "task",
            "priority": 1,
            "subject": "alpha deploy",
            "body": "alpha deploy pipeline",
            "refs_json": "{}",
        }
        memory.upsert(
            self.conn,
            scope="shared",
            owner="shared",
            key="deploy.a",
            value=f"alpha deploy {SECRET} " + ("step " * 40),
            confidence=0.4,
        )
        memory.upsert(
            self.conn,
            scope="shared",
            owner="shared",
            key="deploy.b",
            value=f"deploy {SECRET} " + ("step " * 40),
            confidence=0.9,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def build(self, *, policies: dict | None = None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=_org(self.home, self.agent, policies=policies),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )
        return prompt, meta

    def test_shadow_changes_no_prompt_bytes_and_logs_keys_only(self) -> None:
        baseline, baseline_meta = self.build()
        self.assertFalse(
            shadow.shadow_log_path(self.home, STAGE).exists(),
            "absent shadow config must write no log",
        )

        shadowed, shadow_meta = self.build(
            policies={"shadow_stages": [STAGE]}
        )

        self.assertEqual(baseline, shadowed)
        self.assertEqual(baseline_meta["bytes"], shadow_meta["bytes"])
        self.assertEqual(baseline_meta["memory_bytes"], shadow_meta["memory_bytes"])
        log_path = shadow.shadow_log_path(self.home, STAGE)
        raw = log_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        record = json.loads(raw.splitlines()[-1])
        self.assertTrue(record["would_change"])
        self.assertEqual(record["dropped"], ["shared:deploy.a"])
        self.assertEqual(record["added"], ["shared:deploy.b"])
        self.assertEqual(record["control_sample"], [
            shadow.key_hash(STAGE, "shared", "deploy.b")
        ])
        for forbidden in ("value", "display", "summary", "body"):
            self.assertNotIn(forbidden, record)

    def test_shadow_stage_flag_forms_and_absent_off(self) -> None:
        cases = [
            ({"shadow_stages": [STAGE]}, True),
            ({"shadow_stages": {STAGE: True}}, True),
            ({"shadow_stages": {STAGE: {"shadow": True}}}, True),
            ({STAGE: {"shadow": True}}, True),
            ({"shadow_stages": {STAGE: "enforce"}}, False),
            ({}, False),
        ]
        for policies, expected in cases:
            org = _org(self.home, self.agent, policies=policies)
            self.assertEqual(org.shadow_stage(STAGE), expected, policies)

        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "agents": {"generalist": {"role": "Generalist"}},
                    "policies": {"shadow_stages": [STAGE]},
                }
            ),
            encoding="utf-8",
        )
        loaded = Org.load(path)
        self.assertTrue(loaded.shadow_stage(STAGE))
        self.assertFalse(loaded.shadow_stage("other_stage"))

        path.write_text(
            json.dumps(
                {"agents": {"generalist": {}}, "policies": {"shadow_stages": 3}}
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            Org.load(path)

    def test_report_scores_later_recall_and_control(self) -> None:
        log_path = shadow.shadow_log_path(self.home, STAGE)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            _log_rec(
                FIXED_NOW - timedelta(days=20),
                "old",
                dropped=["shared:old"],
                control=[],
                keys=["shared:old"],
            )
        ]
        for index in range(200):
            moment = FIXED_NOW - timedelta(days=13, minutes=index * 5)
            key = f"k{index:03d}"
            keep = f"keep{index:03d}"
            lines.append(
                _log_rec(
                    moment,
                    f"s{index}",
                    dropped=[f"shared:{key}"],
                    control=[shadow.key_hash(STAGE, "shared", keep)],
                    keys=[f"shared:{key}"],
                )
            )
        # One later recall for the first dropped key and one control hit.
        lines.append(
            _log_rec(
                FIXED_NOW - timedelta(hours=1),
                "later",
                dropped=[],
                control=[],
                keys=["shared:k000", "shared:keep000"],
            )
        )
        log_path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )

        data = metrics.shadow_report(
            self.home, STAGE, since="14d", now=FIXED_NOW
        )

        self.assertEqual(data["sessions"], 201)
        self.assertEqual(data["would_change"], 200)
        self.assertEqual(data["would_drop"], 200)
        self.assertEqual(data["misses"], 1)
        self.assertEqual(data["miss_rate"], 0.005)
        self.assertEqual(data["control_keys"], 200)
        self.assertEqual(data["control_hits"], 1)
        self.assertEqual(data["control_rate"], 0.005)
        self.assertEqual(data["verdict"], "pass")
        text = metrics.render_shadow_report(data)
        self.assertIn("verdict: pass", text)
        self.assertNotIn("shared:", text)
        self.assertNotIn(SECRET, text)

    def test_report_waits_and_fails_on_miss_rate(self) -> None:
        log_path = shadow.shadow_log_path(self.home, STAGE)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            _log_rec(
                FIXED_NOW - timedelta(days=20),
                "old",
                dropped=["shared:old"],
                control=[],
                keys=["shared:old"],
            )
        ]
        for index in range(200):
            moment = FIXED_NOW - timedelta(days=13, minutes=index * 5)
            records.append(
                _log_rec(
                    moment,
                    f"s{index}",
                    dropped=[f"shared:k{index:03d}"],
                    control=[shadow.key_hash(STAGE, "shared", f"keep{index:03d}")],
                    keys=[f"shared:k{index:03d}"],
                )
            )
        log_path.write_text(
            "\n".join(json.dumps(line) for line in records) + "\n",
            encoding="utf-8",
        )
        waiting = metrics.shadow_report(
            self.home, STAGE, since="14d", now=FIXED_NOW
        )
        self.assertEqual(waiting["verdict"], "wait")
        self.assertIn("no later recall/re-teach outcome", waiting["wait_reasons"])

        # Three later recalls over 200 dropped keys = 1.5% > 1%: fail.
        records.append(
            _log_rec(
                FIXED_NOW - timedelta(hours=1),
                "later",
                dropped=[],
                control=[],
                keys=["shared:k000", "shared:k001", "shared:k002"],
            )
        )
        log_path.write_text(
            "\n".join(json.dumps(line) for line in records) + "\n",
            encoding="utf-8",
        )
        failed = metrics.shadow_report(
            self.home, STAGE, since="14d", now=FIXED_NOW
        )
        self.assertEqual(failed["misses"], 3)
        self.assertEqual(failed["miss_rate"], 0.015)
        self.assertEqual(failed["verdict"], "fail")

    def test_db_update_counts_as_reteach_and_cli_parses(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE memories (scope TEXT, agent TEXT, key TEXT,"
            " updated_at TEXT)"
        )
        log_path = shadow.shadow_log_path(self.home, STAGE)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            _log_rec(
                FIXED_NOW - timedelta(days=20),
                "old",
                dropped=["shared:old"],
                control=[],
                keys=["shared:old"],
            )
        ]
        for index in range(200):
            moment = FIXED_NOW - timedelta(days=13, minutes=index * 5)
            records.append(
                _log_rec(
                    moment,
                    f"s{index}",
                    dropped=[f"shared:k{index:03d}"],
                    control=[shadow.key_hash(STAGE, "shared", f"keep{index:03d}")],
                    keys=[f"shared:k{index:03d}"],
                )
            )
        log_path.write_text(
            "\n".join(json.dumps(line) for line in records) + "\n",
            encoding="utf-8",
        )
        for key in ("k000", "keep000"):
            conn.execute(
                "INSERT INTO memories (scope, agent, key, updated_at)"
                " VALUES ('shared', 'shared', ?, ?)",
                (key, db.iso(FIXED_NOW - timedelta(hours=2))),
            )
        try:
            data = metrics.shadow_report(
                self.home, STAGE, since="14d", now=FIXED_NOW, conn=conn
            )
        finally:
            conn.close()
        self.assertEqual(data["misses"], 1)
        self.assertEqual(data["control_hits"], 1)
        self.assertEqual(data["verdict"], "pass")

        args = cli.build_parser().parse_args(
            ["metrics", "shadow", "--stage", STAGE, "--since", "14d", "--json"]
        )
        self.assertEqual(args.func, cli.cmd_metrics_shadow)
        self.assertEqual(args.stage, STAGE)
        self.assertEqual(args.since, "14d")


if __name__ == "__main__":
    unittest.main()
