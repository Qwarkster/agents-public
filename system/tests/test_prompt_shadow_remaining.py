"""SI-249: shadow stages for repo-map, injection attribution and verify-feedback.

Each new stage computes a proposed selection alongside the delivered one,
logs only keys/counts plus a hashed control sample to
``runtime/usage/shadow/<stage>.jsonl``, and never changes prompt bytes. The
metrics shadow report scores later recall/re-teach from shadow rows, memory DB
updates, the ``memory_search`` keys-only log and next-session prompt traces.

Run with:
    python3 -m unittest system.tests.test_prompt_shadow_remaining -v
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

from agentsctl import db, hooks, memory, metrics, prompts, runner, shadow, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402

FIXED_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
SECRET = "SHADOW-VALUE-SECRET-249"


def _org(
    home: Path,
    agent: AgentConfig,
    *,
    policies: dict | None = None,
    prompt: dict | None = None,
    project: ProjectConfig | None = None,
) -> Org:
    projects = {}
    if project is not None:
        projects[project.slug] = project
    return Org(
        agents={agent.name: agent},
        projects=projects,
        schedules=[],
        defaults={},
        source=home / "system" / "config" / "org.json",
        prompt=prompt if prompt is not None else {},
        policies={} if policies is None else policies,
    )


class _PromptHome(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.message = {
            "id": "msg_si249",
            "root_id": "root_si249",
            "reply_to": None,
            "sender": "main",
            "type": "task",
            "priority": 1,
            "subject": "work on deploy",
            "body": "continue the work",
            "refs_json": "{}",
        }

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def build(
        self,
        agent: AgentConfig,
        *,
        org: Org,
        project: ProjectConfig | None = None,
        cwd: Path | None = None,
        meta: dict | None = None,
    ) -> tuple[str, dict]:
        meta = meta if meta is not None else {}
        prompt = prompts.build_prompt(
            agent=agent,
            project=project,
            message=self.message,
            org=org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=cwd or self.home,
            conn=self.conn,
            meta=meta,
        )
        return prompt, meta


class RepoMapShadowTests(_PromptHome):
    def setUp(self) -> None:
        super().setUp()
        self.agent = AgentConfig(name="implementer", role="Software engineer")
        self.workdir = self.home / "projects" / "demo"
        (self.workdir / "pkg").mkdir(parents=True)
        for index in range(40):
            (self.workdir / "pkg" / f"mod_{index:02d}.py").write_text(
                f"def handler_{index}(a, b):\n    return {SECRET!r}\n",
                encoding="utf-8",
            )
        (self.workdir / "pkg" / "zzz_target.py").write_text(
            f"def target():\n    return {SECRET!r}\n", encoding="utf-8"
        )
        self.project = ProjectConfig(slug="demo", path=str(self.workdir))
        self.prompt_cfg = {"repo_map_bytes": 400}

    def test_shadow_logs_touched_order_keys_only_and_keeps_bytes(self) -> None:
        baseline, baseline_meta = self.build(
            self.agent,
            org=_org(self.home, self.agent, project=self.project, prompt=self.prompt_cfg),
            project=self.project,
            cwd=self.workdir,
        )
        self.assertFalse(
            shadow.shadow_log_path(self.home, shadow.STAGE_REPO_MAP_RELEVANCE).exists()
        )

        run_trace = trace.RunTrace(self.home / "runtime", "run_x", "msg_si249")
        run_trace.record(
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": "call1",
                    "toolName": "edit",
                    "arguments": {"path": str(self.workdir / "pkg" / "zzz_target.py")},
                },
                "timestamp": db.iso(FIXED_NOW),
            },
            1,
        )

        shadowed, shadowed_meta = self.build(
            self.agent,
            org=_org(
                self.home,
                self.agent,
                project=self.project,
                prompt=self.prompt_cfg,
                policies={"shadow_stages": [shadow.STAGE_REPO_MAP_RELEVANCE]},
            ),
            project=self.project,
            cwd=self.workdir,
        )

        self.assertEqual(baseline, shadowed)
        self.assertEqual(baseline_meta["bytes"], shadowed_meta["bytes"])
        self.assertEqual(baseline_meta["repo_map_bytes"], shadowed_meta["repo_map_bytes"])
        log_path = shadow.shadow_log_path(self.home, shadow.STAGE_REPO_MAP_RELEVANCE)
        raw = log_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        record = json.loads(raw.splitlines()[-1])
        self.assertEqual(record["stage"], shadow.STAGE_REPO_MAP_RELEVANCE)
        self.assertEqual(record["ranked"], 1)
        self.assertTrue(record["would_change"])
        self.assertIn("repo:pkg/zzz_target.py", record["added"])
        self.assertTrue(record["dropped"])
        self.assertTrue(record["control_sample"])
        for forbidden in ("value", "display", "summary", "body"):
            self.assertNotIn(forbidden, record)

    def test_absent_stage_writes_no_log(self) -> None:
        self.build(
            self.agent,
            org=_org(self.home, self.agent, project=self.project, prompt=self.prompt_cfg),
            project=self.project,
            cwd=self.workdir,
        )
        self.assertFalse(
            shadow.shadow_log_path(self.home, shadow.STAGE_REPO_MAP_RELEVANCE).exists()
        )


class InjectionAttributionShadowTests(_PromptHome):
    def setUp(self) -> None:
        super().setUp()
        self.agent = AgentConfig(name="generalist", role="Generalist")
        filler = "step " * 80
        for index in range(24):
            key = f"deploy.{index:03d}." + ("k" * 80)
            memory.upsert(
                self.conn,
                scope="shared",
                owner="shared",
                key=key,
                value=f"deploy {SECRET} {index} {filler}",
                confidence=0.9 - index * 0.01,
            )
        self.prompt_cfg = {"memory_values": 10}

    def test_shadow_logs_attributed_selection_keys_only_and_keeps_bytes(self) -> None:
        baseline, baseline_meta = self.build(
            self.agent,
            org=_org(self.home, self.agent, prompt=self.prompt_cfg),
        )
        self.assertFalse(
            shadow.shadow_log_path(
                self.home, shadow.STAGE_MEMORY_INJECTION_ATTRIBUTION
            ).exists()
        )

        shadowed, shadowed_meta = self.build(
            self.agent,
            org=_org(
                self.home,
                self.agent,
                prompt=self.prompt_cfg,
                policies={"shadow_stages": [shadow.STAGE_MEMORY_INJECTION_ATTRIBUTION]},
            ),
        )

        self.assertEqual(baseline, shadowed)
        self.assertEqual(baseline_meta["bytes"], shadowed_meta["bytes"])
        self.assertEqual(baseline_meta["memory_bytes"], shadowed_meta["memory_bytes"])
        log_path = shadow.shadow_log_path(
            self.home, shadow.STAGE_MEMORY_INJECTION_ATTRIBUTION
        )
        raw = log_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        record = json.loads(raw.splitlines()[-1])
        self.assertEqual(record["stage"], shadow.STAGE_MEMORY_INJECTION_ATTRIBUTION)
        self.assertTrue(record["would_change"])
        self.assertTrue(record["dropped"])
        self.assertTrue(record["control_sample"])
        self.assertIn("limit", record)
        self.assertGreater(record["attributed_bytes"], 4000)
        for forbidden in ("value", "display", "summary", "body"):
            self.assertNotIn(forbidden, record)


class VerifyFeedbackShadowTests(_PromptHome):
    def setUp(self) -> None:
        super().setUp()
        self.agent = AgentConfig(name="ops", role="Organisation infrastructure engineer", model="main-model")

    def test_runner_shadow_logs_model_selection_and_keeps_prompt_bytes(self) -> None:
        baseline, baseline_meta = self.build(
            self.agent,
            org=_org(self.home, self.agent),
        )
        shadowed, shadowed_meta = self.build(
            self.agent,
            org=_org(
                self.home,
                self.agent,
                policies={"shadow_stages": [shadow.STAGE_VERIFY_FEEDBACK]},
            ),
        )
        self.assertEqual(baseline, shadowed)
        self.assertEqual(baseline_meta["bytes"], shadowed_meta["bytes"])
        self.assertFalse(
            shadow.shadow_log_path(self.home, shadow.STAGE_VERIFY_FEEDBACK).exists()
        )

        policies = {
            "shadow_stages": [shadow.STAGE_VERIFY_FEEDBACK],
            "result_verify": {"feedback_model": "cheap-model"},
        }
        org = _org(self.home, self.agent, policies=policies)
        runner._record_verify_feedback_shadow(
            org, self.settings, self.agent, self.message, current_model="main-model"
        )
        log_path = shadow.shadow_log_path(self.home, shadow.STAGE_VERIFY_FEEDBACK)
        raw = log_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        record = json.loads(raw.splitlines()[-1])
        self.assertEqual(record["stage"], shadow.STAGE_VERIFY_FEEDBACK)
        self.assertTrue(record["would_change"])
        self.assertIn("verify_feedback:model:main-model", record["dropped"])
        self.assertIn("verify_feedback:model:cheap-model", record["added"])
        self.assertTrue(record["control_sample"])
        for forbidden in ("value", "display", "summary", "body"):
            self.assertNotIn(forbidden, record)


class RecallAndReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stage_record(
        self,
        moment: datetime,
        session: str,
        *,
        stage: str = shadow.STAGE_MEMORY_VALUE_RANKING,
        dropped: list[str],
        control: list[str],
    ) -> dict:
        return {
            "ts": db.iso(moment),
            "stage": stage,
            "agent": "ops",
            "session": session,
            "message_id": f"msg_{session}",
            "would_change": bool(dropped),
            "would_drop": len(dropped),
            "would_add": 0,
            "dropped": dropped,
            "added": [],
            "keys": list(dropped),
            "proposed_keys": [],
            "control_sample": control,
        }

    def _base_records(self, stage: str) -> list[dict]:
        records = [
            self._stage_record(
                FIXED_NOW - timedelta(days=20),
                "old",
                stage=stage,
                dropped=["shared:old"],
                control=[],
            )
        ]
        for index in range(200):
            moment = FIXED_NOW - timedelta(days=13, minutes=index * 5)
            records.append(
                self._stage_record(
                    moment,
                    f"s{index}",
                    stage=stage,
                    dropped=[f"shared:k{index:03d}"],
                    control=[
                        shadow.key_hash(stage, "shared", f"keep{index:03d}")
                    ],
                )
            )
        return records

    def test_memory_search_and_next_session_traces_count_as_recall(self) -> None:
        stage = shadow.STAGE_MEMORY_VALUE_RANKING
        records = self._base_records(stage)
        log_path = shadow.shadow_log_path(self.home, stage)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            "\n".join(json.dumps(line) for line in records) + "\n",
            encoding="utf-8",
        )

        # 1) memory_search keys-only log recalls k000 and control keep000.
        shadow.memory_search_log_path(self.home).write_text(
            json.dumps(
                {
                    "ts": db.iso(FIXED_NOW - timedelta(hours=3)),
                    "source": "memory_search",
                    "agent": "ops",
                    "session": "later",
                    "message_id": "msg_later",
                    "count": 2,
                    "keys": ["shared:k000", "shared:keep000"],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # 2) next-session prompt trace recalls k001 and control keep001.
        trace_path = trace.trace_path(self.home / "runtime", "run_later")
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        trace_path.write_text(
            json.dumps(
                {
                    "ts": db.iso(FIXED_NOW - timedelta(hours=2)),
                    "run_id": "run_later",
                    "message_id": "msg_later",
                    "step": "prompt.assembled",
                    "agent": "ops",
                    "memory_keys": [
                        {"scope": "shared", "key": "k001", "bytes": 40},
                        {"scope": "shared", "key": "keep001", "bytes": 40},
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # 3) a later shadow row recalls k002.
        records.append(
            self._stage_record(
                FIXED_NOW - timedelta(hours=1),
                "later",
                stage=stage,
                dropped=[],
                control=[],
            ) | {"keys": ["shared:k002"], "proposed_keys": ["shared:k002"]}
        )
        log_path.write_text(
            "\n".join(json.dumps(line) for line in records) + "\n",
            encoding="utf-8",
        )

        # 4) a later memory DB update re-teaches k003.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE memories (scope TEXT, agent TEXT, key TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO memories (scope, agent, key, updated_at)"
            " VALUES ('shared', 'shared', 'k003', ?)",
            (db.iso(FIXED_NOW - timedelta(minutes=30)),),
        )
        try:
            data = metrics.shadow_report(
                self.home, stage, since="14d", now=FIXED_NOW, conn=conn
            )
        finally:
            conn.close()

        self.assertEqual(data["rows"], 201)
        self.assertEqual(data["sessions"], 201)
        self.assertEqual(data["misses"], 4)
        self.assertEqual(data["control_hits"], 2)
        self.assertEqual(data["control_keys"], 200)
        text = metrics.render_shadow_report(data)
        self.assertIn("later recall/re-teach 4", text)
        self.assertNotIn("shared:", text)
        self.assertNotIn(SECRET, text)

    def test_writer_logs_memory_search_keys_only_and_hooks_parse_pairs(self) -> None:
        self.assertTrue(
            shadow.record_memory_search(
                self.home,
                "ops",
                [
                    {"scope": "shared", "key": "deploy.a", "value": SECRET},
                    {"scope": "agent", "key": "deploy.b", "value": SECRET},
                ],
            )
        )
        raw = shadow.memory_search_log_path(self.home).read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        record = json.loads(raw.splitlines()[0])
        self.assertEqual(record["count"], 2)
        self.assertEqual(record["keys"], ["agent:deploy.b", "shared:deploy.a"])
        self.assertNotIn("value", record)

        event = {
            "type": "tool.execution_complete",
            "data": {
                "toolCallId": "c1",
                "success": True,
                "result": {
                    "content": (
                        "[shared] deploy.a: " + SECRET + "\n"
                        "[agent] deploy.b: " + SECRET + "\n"
                        "no matches"
                    )
                },
            },
        }
        self.assertEqual(
            hooks.memory_search_keys(event, {"c1": "memory_search"}),
            [("shared", "deploy.a"), ("agent", "deploy.b")],
        )
        self.assertEqual(hooks.memory_search_keys(event, {"c1": "bash"}), [])

    def test_report_rows_for_every_new_stage(self) -> None:
        agents = AgentConfig(name="ops", role="Organisation infrastructure engineer")
        settings = self.settings
        for stage in (
            shadow.STAGE_REPO_MAP_RELEVANCE,
            shadow.STAGE_MEMORY_INJECTION_ATTRIBUTION,
            shadow.STAGE_VERIFY_FEEDBACK,
        ):
            shadow.write_record(
                self.home,
                stage,
                {
                    "agent": "ops",
                    "session": f"s_{stage}",
                    "message_id": f"msg_{stage}",
                    "would_change": False,
                    "would_drop": 0,
                    "would_add": 0,
                    "keys": ["repo:a.py" if stage == shadow.STAGE_REPO_MAP_RELEVANCE else "shared:k"],
                    "proposed_keys": [],
                    "dropped": [],
                    "added": [],
                    "control_sample": [],
                },
            )
            data = metrics.shadow_report(self.home, stage, since="14d")
            self.assertEqual(data["stage"], stage)
            self.assertEqual(data["rows"], 1)
            self.assertEqual(data["sessions"], 1)
            self.assertIn("rows 1", metrics.render_shadow_report(data))
            self.assertIn("memory_search.jsonl", data["sources"]["recall"])

        # CLI accepts --stage for the new names and --all for every stage.
        args = cli_parse(
            ["metrics", "shadow", "--stage", shadow.STAGE_REPO_MAP_RELEVANCE, "--json"]
        )
        self.assertEqual(args.func.__name__, "cmd_metrics_shadow")
        all_args = cli_parse(["metrics", "shadow", "--all", "--json"])
        self.assertTrue(all_args.all)


def cli_parse(argv: list[str]):
    from agentsctl import cli

    return cli.build_parser().parse_args(argv)


if __name__ == "__main__":
    unittest.main()
