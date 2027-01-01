"""Project attribution: deterministic resolver, backfill, ingress and reads.

Run with: python3 -m unittest system.tests.test_project_attribution -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import attribution, cli, db, inbox, ingress, runner, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402


def _org(**extra) -> Org:
    projects = {
        "agents": ProjectConfig(
            slug="agents",
            repo="Qwarkster/agents",
            path="/home/user/projects/agents",
            lead="ops",
            contributors=["main"],
            scope="deliverable",
        ),
        "upstream-app": ProjectConfig(
            slug="upstream-app",
            repo="example-org/UpstreamApp",
            path="/home/user/projects/upstream-app",
            lead="pm",
            scope="deliverable",
        ),
        "showcase": ProjectConfig(
            slug="showcase",
            repo="example-org/showcase",
            path="/home/user/projects/showcase",
            scope="deliverable",
        ),
        "showcase-local": ProjectConfig(
            slug="showcase-local",
            repo="example-org/showcase",
            path="/home/user/projects/showcase",
            scope="deliverable",
        ),
    }
    return Org(
        agents={
            "main": AgentConfig(name="main", role="Chief of Staff"),
            "ops": AgentConfig(name="ops", role="Infra"),
            "pm": AgentConfig(name="pm", role="Lead"),
            "implementer": AgentConfig(name="implementer", role="Dev"),
        },
        projects=projects,
        schedules=[],
        defaults={},
        source=Path("/tmp/org.json"),
        **extra,
    )


class ResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resolver = attribution.Resolver(_org(), Path("/home/user"))

    def test_explicit_project_wins_even_when_unregistered(self) -> None:
        found = self.resolver.resolve(
            project="custom",
            subject="fix /home/user/projects/agents/x.py",
        )
        self.assertEqual(found.project, "custom")
        self.assertEqual(found.source, attribution.SOURCE_EXPLICIT)
        self.assertFalse(found.ambiguous)

    def test_absolute_project_path_in_subject_or_body(self) -> None:
        found = self.resolver.resolve(subject="fix /home/user/projects/upstream-app/pkg/a.py")
        self.assertEqual(found.project, "upstream-app")
        self.assertEqual(found.source, attribution.SOURCE_INFERRED)
        found = self.resolver.resolve(body="see /home/user/projects/agents/system/x.py")
        self.assertEqual(found.project, "agents")

    def test_relative_projects_path_names_the_slug(self) -> None:
        found = self.resolver.resolve(subject="bug in projects/upstream-app/mod.py")
        self.assertEqual(found.project, "upstream-app")

    def test_checkout_relative_registry_path_resolves_against_home(self) -> None:
        org = _org()
        org.projects["custom"] = ProjectConfig(slug="custom", path="../CustomCheckout")
        resolver = attribution.Resolver(org, Path("/home/user/projects/agents"))
        found = resolver.resolve(subject="fix /home/user/projects/CustomCheckout/x.py")
        self.assertEqual(found.project, "custom")

    def test_refs_pr_repo_and_registry_repo(self) -> None:
        found = self.resolver.resolve(
            refs={"url": "https://github.com/example-org/UpstreamApp/pull/12"}
        )
        self.assertEqual(found.project, "upstream-app")
        found = self.resolver.resolve(refs={"repo": "Qwarkster/agents#7"})
        self.assertEqual(found.project, "agents")

    def test_refs_inputs_project_is_a_strong_signal(self) -> None:
        found = self.resolver.resolve(
            subject="Track 4 follow-up",
            refs={"inputs": {"project": "agents", "track": "Track 4"}},
        )
        self.assertEqual(found.project, "agents")
        self.assertEqual(found.source, attribution.SOURCE_INFERRED)
        unknown = self.resolver.resolve(
            subject="Track 4 follow-up", refs={"inputs": {"project": "custom"}}
        )
        self.assertIsNone(unknown.project)

    def test_scope_is_not_evidence(self) -> None:
        found = self.resolver.resolve(
            refs={"scope": {"repos": ["example-org/UpstreamApp"]}, "repo": "Qwarkster/agents"}
        )
        self.assertEqual(found.project, "agents")

    def test_branch_and_worktree_are_context_only(self) -> None:
        found = self.resolver.resolve(branch="upstream-app/fix-parser")
        self.assertEqual(found.project, "upstream-app")
        found = self.resolver.resolve(worktree="/home/user/projects/agents.worktrees/task")
        self.assertEqual(found.project, "agents")
        strong = self.resolver.resolve(
            branch="upstream-app/fix-parser", subject="fix /home/user/projects/agents/x.py"
        )
        self.assertEqual(strong.project, "agents")

    def test_agent_branch_prefix_has_no_signal(self) -> None:
        found = self.resolver.resolve(branch="agent/ops/project-attribution")
        self.assertIsNone(found.project)
        self.assertFalse(found.ambiguous)
        self.assertEqual(found.source, attribution.SOURCE_NONE)

    def test_conflicting_strong_signals_are_ambiguous(self) -> None:
        found = self.resolver.resolve(
            subject="fix /home/user/projects/agents/x.py",
            body="also /home/user/projects/upstream-app/y.py",
        )
        self.assertIsNone(found.project)
        self.assertTrue(found.ambiguous)
        self.assertEqual(found.source, attribution.SOURCE_NONE)

    def test_registry_alias_is_collapsed_not_a_conflict(self) -> None:
        found = self.resolver.resolve(subject="fix /home/user/projects/showcase/x.py")
        self.assertEqual(found.project, "showcase")
        self.assertIn("alias", found.detail)


    def test_text_repository_signals_and_github_url(self) -> None:
        found = self.resolver.resolve(subject="Triage example-org/showcase#7")
        self.assertEqual(found.project, "showcase")
        found = self.resolver.resolve(
            body="see https://github.com/example-org/UpstreamApp/pull/12"
        )
        self.assertEqual(found.project, "upstream-app")

    def test_relative_path_prefix_does_not_match_shorter_slug(self) -> None:
        found = self.resolver.resolve(subject="Look at projects/showcase-local/x")
        self.assertEqual(found.project, "showcase")
        self.assertIn("alias", found.detail)

    def test_conflicting_context_signals_are_ambiguous(self) -> None:
        found = self.resolver.resolve(
            subject="Work",
            branch="showcase/task-1",
            worktree="/home/user/projects/agents.worktrees/msg-1",
        )
        self.assertIsNone(found.project)
        self.assertTrue(found.ambiguous)

    def test_source_of_unmarked_row_is_explicit(self) -> None:
        self.assertEqual(attribution.source_of("delve", {}), "explicit")
        self.assertEqual(attribution.source_of("", {}), "")
        self.assertEqual(
            attribution.source_of("delve", {"project_source": "inferred"}),
            "inferred",
        )


class BackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={
                "agents": ProjectConfig(
                    slug="agents",
                    repo="Qwarkster/agents",
                    path="/home/user/projects/agents",
                    scope="deliverable",
                ),
                "upstream-app": ProjectConfig(
                    slug="upstream-app",
                    repo="example-org/UpstreamApp",
                    path="/home/user/projects/upstream-app",
                    scope="deliverable",
                ),
            },
            schedules=[],
            defaults={},
            source=self.home / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def row(self, message_id: str, **overrides):
        now = db.iso()
        data = {
            "id": message_id,
            "root_id": message_id,
            "sender": "main",
            "recipient": "main",
            "type": "task",
            "project": None,
            "state": "queued",
            "subject": "do a thing",
            "body": "details",
            "refs_json": "{}",
            "created_at": now,
            "updated_at": now,
            "branch": None,
            "worktree": None,
        }
        data.update(overrides)
        columns = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        self.conn.execute(f"INSERT INTO messages ({columns}) VALUES ({marks})", list(data.values()))
        self.conn.commit()
        return data

    def project(self, message_id: str):
        return self.conn.execute(
            "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def audit(self, action: str, message_id: str):
        return self.conn.execute(
            "SELECT * FROM audit WHERE action = ? AND target = ? ORDER BY id DESC",
            (action, message_id),
        ).fetchall()

    def test_dry_run_counts_paths_whitespace_ambiguity_and_sample(self) -> None:
        self.row("msg_tagged", project="upstream-app", subject="projects/agents/x")
        self.row("msg_path", subject="fix /home/user/projects/agents/x.py")
        self.row("msg_ws", project="   ", body="projects/upstream-app/y.py")
        self.row(
            "msg_ambig",
            subject="fix /home/user/projects/agents/x.py /home/user/projects/upstream-app/y.py",
        )
        self.row("msg_none", subject="just a thing")
        report = attribution.run(self.conn, self.settings, self.org)
        self.assertEqual(report.mode, "dry-run")
        self.assertEqual(report.scanned, 5)
        self.assertEqual(report.tagged, 1)
        self.assertEqual(report.untagged, 3)
        self.assertEqual(report.whitespace, 1)
        self.assertEqual(report.inferred, 2)
        self.assertEqual(report.ambiguous, 1)
        self.assertEqual(report.no_signal, 1)
        self.assertEqual(report.projects, {"agents": 1, "upstream-app": 1})
        self.assertEqual(report.updated, 0)
        self.assertEqual(len(report.sample), 2)
        self.assertEqual(self.project("msg_path")["project"], None)

    def test_apply_is_audited_backed_up_and_idempotent(self) -> None:
        self.row("msg_path", subject="fix /home/user/projects/agents/x.py")
        self.row("msg_ws", project="   ", subject="projects/upstream-app/y.py")
        applied = attribution.run(self.conn, self.settings, self.org, apply=True)
        self.assertEqual(applied.updated, 2)
        self.assertTrue(applied.backup and Path(applied.backup).exists())
        row = self.project("msg_path")
        self.assertEqual(row["project"], "agents")
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs[attribution.SOURCE_KEY], attribution.SOURCE_INFERRED)
        self.assertEqual(self.project("msg_ws")["project"], "upstream-app")
        audits = self.audit(attribution.AUDIT_ACTION, "msg_path")
        self.assertEqual(len(audits), 1)
        detail = db.loads(audits[0]["detail_json"], {})
        self.assertEqual(detail["to"], "agents")
        self.assertEqual(detail["source"], "inferred")
        again = attribution.run(self.conn, self.settings, self.org, apply=True)
        self.assertEqual(again.updated, 0)
        self.assertEqual(self.project("msg_path")["project"], "agents")

    def test_revert_restores_previous_and_skips_hand_edits(self) -> None:
        self.row("msg_path", subject="fix /home/user/projects/agents/x.py")
        self.row("msg_ws", project="   ", subject="projects/upstream-app/y.py")
        self.row("msg_hand", subject="projects/agents/z.py")
        attribution.run(self.conn, self.settings, self.org, apply=True)
        # A hand edit after apply must win over the inferred tag.
        self.conn.execute("UPDATE messages SET project = 'upstream-app' WHERE id = 'msg_hand'")
        self.conn.commit()
        reverted = attribution.run(self.conn, self.settings, self.org, revert=True)
        self.assertEqual(reverted.reverted, 2)
        self.assertTrue(reverted.backup and Path(reverted.backup).exists())
        self.assertIsNone(self.project("msg_path")["project"])
        self.assertEqual(self.project("msg_ws")["project"], "   ")
        self.assertEqual(self.project("msg_hand")["project"], "upstream-app")
        refs = db.loads(self.project("msg_path")["refs_json"], {})
        self.assertNotIn(attribution.SOURCE_KEY, refs)
        self.assertEqual(len(self.audit(attribution.AUDIT_REVERT, "msg_path")), 1)
        again = attribution.run(self.conn, self.settings, self.org, revert=True)
        self.assertEqual(again.reverted, 0)
        self.assertEqual(again.revertable, 0)

    def test_text_report_prints_counts_and_sample(self) -> None:
        self.row("msg_path", subject="fix /home/user/projects/agents/x.py")
        report = attribution.run(self.conn, self.settings, self.org)
        text = attribution.format_report(report)
        self.assertIn("project backfill: dry-run", text)
        self.assertIn("whitespace: 0", text)
        self.assertIn("per project:", text)
        self.assertIn("msg_path", text)


    def test_apply_and_revert_leave_explicit_tags_untouched(self) -> None:
        self.row(
            "msg_explicit",
            project="upstream-app",
            subject="fix /home/user/projects/agents/x.py",
        )
        self.row("msg_path", subject="fix /home/user/projects/agents/y.py")
        attribution.run(self.conn, self.settings, self.org, apply=True)
        row = self.project("msg_explicit")
        self.assertEqual(row["project"], "upstream-app")
        self.assertNotIn(attribution.SOURCE_KEY, db.loads(row["refs_json"], {}))
        reverted = attribution.run(self.conn, self.settings, self.org, revert=True)
        self.assertEqual(reverted.reverted, 1)
        self.assertEqual(self.project("msg_explicit")["project"], "upstream-app")

    def test_backfill_uses_inputs_project_from_refs(self) -> None:
        self.row(
            "msg_input",
            subject="Track 4 follow-up",
            refs_json=json.dumps({"inputs": {"project": "agents"}}),
        )
        self.row("msg_ref_repo", subject="Review PR", refs_json=json.dumps(
            {"url": "https://github.com/example-org/UpstreamApp/pull/9"}
        ))
        report = attribution.run(self.conn, self.settings, self.org)
        self.assertEqual(report.projects, {"agents": 1, "upstream-app": 1})
        applied = attribution.run(self.conn, self.settings, self.org, apply=True)
        self.assertEqual(applied.updated, 2)
        self.assertEqual(self.project("msg_input")["project"], "agents")
        self.assertEqual(self.project("msg_ref_repo")["project"], "upstream-app")

    def test_limit_bounds_the_scan(self) -> None:
        self.row("msg_a", subject="fix /home/user/projects/agents/x.py")
        self.row("msg_b", subject="fix /home/user/projects/upstream-app/y.py")
        report = attribution.run(self.conn, self.settings, self.org, limit=1)
        self.assertEqual(report.scanned, 1)


class RetagTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents", path="/home/user/projects/agents"
                ),
                "raspberry": ProjectConfig(
                    slug="raspberry", repo="Qwarkster/raspberry", path="/home/user/projects/raspberry"
                ),
            },
            schedules=[],
            defaults={},
            source=self.home / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def row(self, message_id: str, *, project=None, refs=None) -> None:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " project, refs_json, created_at, updated_at)"
            " VALUES (?, ?, 'main', 'main', 'task', 'Track 4 soak ruling', 'body', ?, ?, ?, ?)",
            (message_id, message_id, project, json.dumps(refs or {}), now, now),
        )
        self.conn.commit()

    def test_apply_is_audited_backed_up_and_revertable(self) -> None:
        self.row("msg_a", project="raspberry", refs={"project_source": "inferred"})
        self.row("msg_b", project="raspberry", refs={"project_source": "inferred"})
        dry = attribution.retag(
            self.conn, self.settings, project="agents",
            message_ids=["msg_a", "msg_b"], reason="audit correction",
        )
        self.assertEqual(dry.mode, "dry-run")
        self.assertEqual(dry.updated, 0)
        self.assertEqual(len(dry.updates), 2)
        self.assertIsNone(dry.backup)
        applied = attribution.retag(
            self.conn, self.settings, project="agents",
            message_ids=["msg_a", "msg_b"], apply=True, reason="audit correction",
        )
        self.assertEqual(applied.updated, 2)
        self.assertTrue(applied.backup and Path(applied.backup).exists())
        for message_id in ("msg_a", "msg_b"):
            row = self.conn.execute(
                "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            self.assertEqual(row["project"], "agents")
            refs = db.loads(row["refs_json"], {})
            self.assertEqual(refs[attribution.SOURCE_KEY], attribution.SOURCE_EXPLICIT)
            audits = self.conn.execute(
                "SELECT * FROM audit WHERE action = ? AND target = ?",
                (attribution.AUDIT_RETAG, message_id),
            ).fetchall()
            self.assertEqual(len(audits), 1)
            detail = db.loads(audits[0]["detail_json"], {})
            self.assertEqual(detail["from"], "raspberry")
            self.assertEqual(detail["to"], "agents")
            self.assertEqual(detail["from_source"], "inferred")
            self.assertEqual(detail["why"], "audit correction")
        reverted = attribution.retag(
            self.conn, self.settings, project="agents",
            message_ids=["msg_a", "msg_b"], revert=True,
        )
        self.assertEqual(reverted.reverted, 2)
        self.assertTrue(reverted.backup and Path(reverted.backup).exists())
        for message_id in ("msg_a", "msg_b"):
            row = self.conn.execute(
                "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            self.assertEqual(row["project"], "raspberry")
            refs = db.loads(row["refs_json"], {})
            self.assertEqual(refs[attribution.SOURCE_KEY], attribution.SOURCE_INFERRED)
        again = attribution.retag(
            self.conn, self.settings, project="agents",
            message_ids=["msg_a"], revert=True,
        )
        self.assertEqual(again.reverted, 0)
        self.assertEqual(again.skipped, 1)

    def test_revert_skips_hand_edits_and_unknown_ids(self) -> None:
        self.row("msg_a", project="raspberry")
        attribution.retag(
            self.conn, self.settings, project="agents",
            message_ids=["msg_a"], apply=True,
        )
        self.conn.execute("UPDATE messages SET project = 'raspberry' WHERE id = 'msg_a'")
        self.conn.commit()
        report = attribution.retag(
            self.conn, self.settings, project="agents",
            message_ids=["msg_a", "msg_missing"], revert=True,
        )
        self.assertEqual(report.reverted, 0)
        self.assertEqual(report.skipped, 2)
        self.assertEqual(
            self.conn.execute(
                "SELECT project FROM messages WHERE id = 'msg_a'"
            ).fetchone()["project"],
            "raspberry",
        )

    def test_text_and_json_report(self) -> None:
        self.row("msg_a", project="raspberry")
        report = attribution.retag(
            self.conn, self.settings, project="agents", message_ids=["msg_a"]
        )
        text_out = attribution.format_retag(report)
        self.assertIn("project retag: dry-run", text_out)
        self.assertIn("msg_a", text_out)
        self.assertEqual(report.as_dict()["pending"], 1)


class ActionProjectPropagationTests(unittest.TestCase):
    """next_actions carry their project into the child message."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = Mailbox(self.settings.mail_dir)
        self.org = _org()
        self.org = Org(
            agents={
                **self.org.agents,
                "main": AgentConfig(name="main", role="Chief of Staff"),
                "ops": AgentConfig(name="ops", role="Infra"),
            },
            projects=self.org.projects,
            schedules=[],
            defaults={},
            source=self.org.source,
        )
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " project, state, refs_json, created_at, updated_at)"
            " VALUES ('msg_parent', 'msg_parent', 'human', 'main', 'task',"
            " 'delegate project work', 'body', NULL, 'running', '{}', ?, ?)",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def dispatch(self, actions: list[dict]) -> list[str]:
        result = AgentResult.from_dict(
            {"status": "done", "summary": "delegating", "next_actions": actions}
        )
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = 'msg_parent'"
        ).fetchone()
        return runner._enqueue_actions(
            self.conn,
            self.org,
            self.org.agents["main"],
            message,
            result,
            self.mailbox,
            run_id="run_prop",
            failures=[],
            warnings=[],
        )

    def child(self, message_id: str):
        return self.conn.execute(
            "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def test_next_action_project_propagates_to_child_message(self) -> None:
        created = self.dispatch(
            [
                {
                    "to": "ops",
                    "type": "task",
                    "project": "agents",
                    "subject": "Track 4 follow-up",
                    "body": "plain details without a repo signal",
                }
            ]
        )
        self.assertEqual(len(created), 1)
        row = self.child(created[0])
        self.assertEqual(row["project"], "agents")
        self.assertNotIn(
            attribution.SOURCE_KEY, db.loads(row["refs_json"], {})
        )

    def test_inputs_project_fallback_when_top_level_omitted(self) -> None:
        created = self.dispatch(
            [
                {
                    "to": "ops",
                    "type": "task",
                    "subject": "Track 4 follow-up",
                    "body": "plain details without a repo signal",
                    "inputs": {"project": "agents", "track": "Track 4"},
                }
            ]
        )
        self.assertEqual(len(created), 1)
        row = self.child(created[0])
        self.assertEqual(row["project"], "agents")
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["inputs"]["project"], "agents")

    def test_inputs_project_fallback_beats_parent_project(self) -> None:
        self.conn.execute(
            "UPDATE messages SET project = 'upstream-app' WHERE id = 'msg_parent'"
        )
        self.conn.commit()
        created = self.dispatch(
            [
                {
                    "to": "ops",
                    "type": "task",
                    "subject": "Track 4 follow-up",
                    "body": "plain details without a repo signal",
                    "inputs": {"project": "agents"},
                }
            ]
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(self.child(created[0])["project"], "agents")

    def test_empty_inputs_project_inherits_parent_project(self) -> None:
        self.conn.execute(
            "UPDATE messages SET project = 'upstream-app' WHERE id = 'msg_parent'"
        )
        self.conn.commit()
        created = self.dispatch(
            [
                {
                    "to": "ops",
                    "type": "task",
                    "subject": "Track 4 follow-up",
                    "body": "plain details without a repo signal",
                    "inputs": {"project": ""},
                }
            ]
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(self.child(created[0])["project"], "upstream-app")


class CliAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "main": {"role": "Chief of Staff"},
                        "ops": {"role": "Infra"},
                    },
                    "projects": {
                        "agents": {
                            "repo": "Qwarkster/agents",
                            "path": "/home/user/projects/agents",
                            "contributors": ["main"],
                            "scope": "deliverable",
                        },
                        "upstream-app": {
                            "repo": "example-org/UpstreamApp",
                            "path": "/home/user/projects/upstream-app",
                            "scope": "deliverable",
                        },
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        self.settings = Settings.load(self.home)
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = Org.load(self.settings.org_config_path)
        self.mailbox = Mailbox(self.settings.mail_dir)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_cli(self, argv: list[str]):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_backfill_cli_dry_run_apply_revert(self) -> None:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " refs_json, created_at, updated_at)"
            " VALUES ('msg_1', 'msg_1', 'main', 'main', 'task',"
            " 'fix /home/user/projects/agents/x.py', 'body', '{}', ?, ?)",
            (now, now),
        )
        self.conn.commit()
        code, out, err = self.run_cli(["project", "backfill", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "dry-run")
        self.assertEqual(payload["inferred"], 1)
        code, out, _ = self.run_cli(["project", "backfill", "--apply", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["updated"], 1)
        code, out, _ = self.run_cli(["project", "backfill"])
        self.assertEqual(code, 0)
        code, out, _ = self.run_cli(["show", "msg_1", "--json"])
        shown = json.loads(out)
        self.assertEqual(shown["project"], "agents")
        self.assertEqual(shown["project_source"], "inferred")
        code, out, _ = self.run_cli(["ls", "--project", "agents", "--json"])
        listed = json.loads(out)
        self.assertEqual([item["id"] for item in listed], ["msg_1"])
        self.assertEqual(listed[0]["project_source"], "inferred")
        code, out, _ = self.run_cli(["ls", "--project", "upstream-app", "--json"])
        self.assertEqual(json.loads(out), [])
        code, out, err = self.run_cli(
            ["project", "backfill", "--revert-inferred", "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["reverted"], 1)
        code, out, _ = self.run_cli(["ls", "--project", "agents", "--json"])
        self.assertEqual(json.loads(out), [])

    def test_retag_cli_dry_run_apply_revert(self) -> None:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " project, refs_json, created_at, updated_at)"
            " VALUES ('msg_1', 'msg_1', 'main', 'main', 'task', 'Track 4 ruling',"
            " 'body', 'upstream-app', ?, ?, ?)",
            (json.dumps({attribution.SOURCE_KEY: attribution.SOURCE_INFERRED}), now, now),
        )
        self.conn.commit()
        code, out, err = self.run_cli(
            ["project", "retag", "msg_1", "--project", "agents", "--reason", "audit fix", "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["pending"], 1)
        code, out, err = self.run_cli(
            ["project", "retag", "msg_1", "--project", "agents", "--reason", "audit fix", "--apply", "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["updated"], 1)
        code, out, _ = self.run_cli(["show", "msg_1", "--json"])
        shown = json.loads(out)
        self.assertEqual(shown["project"], "agents")
        self.assertEqual(shown["project_source"], "explicit")
        code, out, err = self.run_cli(
            ["project", "retag", "msg_1", "--project", "agents", "--revert", "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["reverted"], 1)
        code, out, _ = self.run_cli(["show", "msg_1", "--json"])
        shown = json.loads(out)
        self.assertEqual(shown["project"], "upstream-app")
        self.assertEqual(shown["project_source"], "inferred")

    def test_ls_text_prints_project_and_source(self) -> None:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " project, refs_json, created_at, updated_at)"
            " VALUES ('msg_2', 'msg_2', 'main', 'main', 'task', 'thing', 'body',"
            " 'upstream-app', ?, ?, ?)",
            (json.dumps({attribution.SOURCE_KEY: attribution.SOURCE_INFERRED}), now, now),
        )
        self.conn.commit()
        args = argparse.Namespace(
            home=str(self.home), json=False, agent=None, state=None, limit=20,
            category=None, project="upstream-app", concise=False,
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_ls(args)
        self.assertEqual(code, 0)
        text = buffer.getvalue()
        self.assertIn("project", text)
        self.assertIn("source", text)
        self.assertIn("upstream-app", text)
        self.assertIn("inferred", text)

    def test_show_text_prints_project_and_source(self) -> None:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " project, refs_json, created_at, updated_at)"
            " VALUES ('msg_3', 'msg_3', 'main', 'main', 'task', 'thing', 'body',"
            " 'upstream-app', ?, ?, ?)",
            (json.dumps({attribution.SOURCE_KEY: attribution.SOURCE_INFERRED}), now, now),
        )
        self.conn.commit()
        code, out, err = self.run_cli(["show", "msg_3"])
        self.assertEqual(code, 0, err)
        self.assertIn("project: upstream-app", out)
        self.assertIn("(inferred)", out)

    def send(self, **overrides):
        data = dict(
            to="main", sender="human", type="task", subject="do a thing",
            body="details", body_file=None, project=None, priority="normal",
            reply_to=None, root_id=None, idempotency_key=None, max_attempts=None,
            expects_reply=False, runner="job", run=False, json=True,
            allow_local=False, sha=None, pr=None, force=False, allow_ack=False,
            operator=True, depends_on=None, gate_deadline=None, gate_slack=None,
        )
        data.update(overrides)
        args = argparse.Namespace(**data)
        buffer = io.StringIO()
        conn = db.connect(self.settings.db_path)
        with mock_open((self.settings, self.org, conn, self.mailbox)), \
                contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = cli.cmd_send(args)
        return code, buffer.getvalue()

    def test_send_infers_project_and_marks_source(self) -> None:
        code, out = self.send(subject="fix /home/user/projects/agents/x.py")
        self.assertEqual(code, 0)
        message_id = json.loads(out)["id"]
        row = self.conn.execute(
            "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        self.assertEqual(row["project"], "agents")
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs[attribution.SOURCE_KEY], attribution.SOURCE_INFERRED)

    def test_send_explicit_project_is_untouched(self) -> None:
        code, out = self.send(
            project="upstream-app", subject="fix /home/user/projects/agents/x.py"
        )
        self.assertEqual(code, 0)
        message_id = json.loads(out)["id"]
        row = self.conn.execute(
            "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        self.assertEqual(row["project"], "upstream-app")
        self.assertNotIn(attribution.SOURCE_KEY, db.loads(row["refs_json"], {}))

    def test_send_ambiguous_evidence_leaves_project_empty(self) -> None:
        code, out = self.send(
            subject="fix /home/user/projects/agents/x.py /home/user/projects/upstream-app/y.py"
        )
        self.assertEqual(code, 0)
        message_id = json.loads(out)["id"]
        row = self.conn.execute(
            "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        self.assertIsNone(row["project"])
        self.assertNotIn(attribution.SOURCE_KEY, db.loads(row["refs_json"], {}))


@contextlib.contextmanager
def mock_open(value):
    from unittest import mock

    with mock.patch.object(cli, "_open", return_value=value):
        yield


class IngressAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"TEST_CALLER_SECRET": "s3cret"})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={
                "main": AgentConfig(name="main"),
                "implementer": AgentConfig(name="implementer"),
            },
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents",
                    path="/home/user/projects/agents", scope="deliverable",
                ),
                "upstream-app": ProjectConfig(
                    slug="upstream-app", repo="example-org/UpstreamApp",
                    path="/home/user/projects/upstream-app", scope="deliverable",
                ),
            },
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            external_callers={
                "caller-a": {
                    "agents": ["implementer"],
                    "projects": [],
                    "max_priority": "normal",
                    "mode": "pull",
                    "secret_env": "TEST_CALLER_SECRET",
                    "callback_secret_env": "",
                    "max_deadline_seconds": 86400,
                    "enabled": True,
                }
            },
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def submit(self, **overrides):
        payload = {
            "envelope_version": "0",
            "caller": "caller-a",
            "caller_task_id": "task-1",
            "agent": "implementer",
            "task_class": "task",
            "subject": "fix the thing",
            "body": "please fix it",
            "priority": "normal",
        }
        payload.update(overrides)
        return ingress.submit(
            self.conn, self.settings, self.org, payload, self.mailbox,
            presented_secret="s3cret", remote="127.0.0.1",
        )

    def row(self, message_id: str):
        return self.conn.execute(
            "SELECT project, refs_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def test_submit_infers_and_explicit_stays_untouched(self) -> None:
        body, status = self.submit(subject="fix /home/user/projects/agents/x.py")
        self.assertEqual(status, 202)
        row = self.row(body["task_id"])
        self.assertEqual(row["project"], "agents")
        self.assertEqual(
            db.loads(row["refs_json"], {})[attribution.SOURCE_KEY],
            attribution.SOURCE_INFERRED,
        )
        body, _ = self.submit(
            caller_task_id="task-2",
            project="upstream-app",
            subject="fix /home/user/projects/agents/other.py",
            body="please fix it now",
        )
        row = self.row(body["task_id"])
        self.assertEqual(row["project"], "upstream-app")
        self.assertNotIn(attribution.SOURCE_KEY, db.loads(row["refs_json"], {}))

    def test_submit_ambiguity_leaves_project_empty(self) -> None:
        body, status = self.submit(
            subject="fix /home/user/projects/agents/x.py /home/user/projects/upstream-app/y.py"
        )
        self.assertEqual(status, 202)
        self.assertIsNone(self.row(body["task_id"])["project"])

    def test_panel_create_message_infers_project(self) -> None:
        fake = type("FakeHandler", (), {})()
        fake.settings = self.settings
        fake.org = self.org
        fake.headers = {}
        fake.client_address = ("127.0.0.1", 0)
        fake._org = lambda: self.org
        fake._conn = lambda: db.connect(self.settings.db_path)
        result = web.Handler._create_message(
            fake,
            {"to": "main", "subject": "fix projects/upstream-app/x.py", "body": "details"},
        )
        row = self.row(result["id"])
        self.assertEqual(row["project"], "upstream-app")
        self.assertEqual(
            db.loads(row["refs_json"], {})[attribution.SOURCE_KEY],
            attribution.SOURCE_INFERRED,
        )

    def test_panel_referenced_messages_preserve_the_attribution_marker(self) -> None:
        fake = type("FakeHandler", (), {})()
        fake.settings = self.settings
        fake.org = self.org
        fake.headers = {}
        fake.client_address = ("127.0.0.1", 0)
        fake._org = lambda: self.org
        fake._conn = lambda: db.connect(self.settings.db_path)
        result = web.Handler._create_message(
            fake,
            {
                "to": "main",
                "subject": "fix projects/upstream-app/x.py",
                "body": "details",
                "refs": {
                    "referenced_messages": ["msg_aaa", "msg_aaa", "msg_bbb"],
                    attribution.SOURCE_KEY: "explicit",
                },
            },
        )
        row = self.row(result["id"])
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["referenced_messages"], ["msg_aaa", "msg_bbb"])
        self.assertEqual(refs[attribution.SOURCE_KEY], attribution.SOURCE_INFERRED)
        # The attached ids are not project evidence on their own.
        plain = web.Handler._create_message(
            fake,
            {
                "to": "main",
                "subject": "tidy the porch light",
                "body": "not tied to any checkout",
                "refs": {"referenced_messages": ["msg_upstream_app"]},
            },
        )
        plain_row = self.row(plain["id"])
        self.assertIsNone(plain_row["project"])
        plain_refs = db.loads(plain_row["refs_json"], {})
        self.assertEqual(plain_refs["referenced_messages"], ["msg_upstream_app"])
        self.assertNotIn(attribution.SOURCE_KEY, plain_refs)

    def test_panel_create_message_unassigned_project_has_no_tag(self) -> None:
        fake = type("FakeHandler", (), {})()
        fake.settings = self.settings
        fake.org = self.org
        fake.headers = {}
        fake.client_address = ("127.0.0.1", 0)
        fake._org = lambda: self.org
        fake._conn = lambda: db.connect(self.settings.db_path)
        for project, recipient in (("", "main"), (None, "implementer")):
            result = web.Handler._create_message(
                fake,
                {"to": recipient, "project": project,
                 "subject": "tidy the porch light %s" % (project if project else "blank"),
                 "body": "not tied to any registered checkout"},
            )
            row = self.row(result["id"])
            self.assertIsNone(row["project"])
            self.assertNotIn(
                attribution.SOURCE_KEY, db.loads(row["refs_json"], {})
            )


if __name__ == "__main__":
    unittest.main()
