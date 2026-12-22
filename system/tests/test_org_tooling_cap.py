"""W6: the rolling merged org-tooling PR counter.

Run with:  python3 -m unittest system.tests.test_org_tooling_cap -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import org_cap  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(number: int, paths: list[str], *, hours_ago: float = 1.0) -> dict:
    return {
        "number": number,
        "mergedAt": _iso(NOW - timedelta(hours=hours_ago)),
        "files": [{"path": path} for path in paths],
    }


class CapRetirementTest(unittest.TestCase):
    def test_enforcement_is_off_unless_opted_in(self) -> None:
        # The human retired the W6 cap on 2026-12-05: no merge may be refused
        # for volume, so enforcement is opt-in and the default is off.
        self.assertFalse(org_cap.cap_enforced({}))
        self.assertFalse(org_cap.cap_enforced({"AGENTSCTL_ORG_TOOLING_CAP_GATE": "0"}))
        self.assertFalse(org_cap.cap_enforced({"AGENTSCTL_ORG_TOOLING_CAP_GATE": "off"}))
        self.assertTrue(org_cap.cap_enforced({"AGENTSCTL_ORG_TOOLING_CAP_GATE": "1"}))
        self.assertTrue(org_cap.cap_enforced({"AGENTSCTL_ORG_TOOLING_CAP_GATE": "on"}))

    def test_reporting_lookup_stays_on_by_default(self) -> None:
        self.assertTrue(org_cap.enabled({}))
        self.assertFalse(org_cap.enabled({"AGENTSCTL_ORG_TOOLING_CAP": "0"}))


class PathClassificationTest(unittest.TestCase):
    def test_org_tooling_prefixes(self) -> None:
        for path in (
            "org/WORKFLOWS.md",
            "system/agentsctl/cli.py",
            "shared/memory/facts.md",
            "agents/ops/memory/facts.md",
            "docs/runbook.md",
            "README.md",
            "./org/ROLES.md",
        ):
            self.assertTrue(org_cap.is_org_tooling_path(path), path)

    def test_everything_else_is_not_org_tooling(self) -> None:
        for path in (
            "AGENTS.md",
            ".github/workflows/ci.yml",
            "projects/showcase/index.html",
            "projects/showcase/README.md",
            "agents",
            "",
        ):
            self.assertFalse(org_cap.is_org_tooling_path(path), path)

    def test_a_pr_needs_every_path_in_scope(self) -> None:
        self.assertTrue(org_cap.is_org_tooling_pr(_pr(1, ["org/A.md", "system/b.py"])))
        # W6 names the root README as org tooling too.
        self.assertTrue(org_cap.is_org_tooling_pr(_pr(2, ["org/A.md", "README.md"])))
        self.assertFalse(org_cap.is_org_tooling_pr(_pr(5, ["org/A.md", "AGENTS.md"])))
        self.assertFalse(org_cap.is_org_tooling_pr(_pr(3, [])))

    def test_truncated_file_list_is_not_counted(self) -> None:
        pr = {
            "number": 4,
            "mergedAt": _iso(NOW),
            "files": [{"path": "org/A.md"}] * org_cap.MAX_LISTED_FILES,
        }
        self.assertFalse(org_cap.is_org_tooling_pr(pr))

    def test_a_file_list_shorter_than_changed_files_is_not_counted(self) -> None:
        # gh caps `files` at 100, so the 300-file guard alone never trips on a
        # >100-file PR. `changedFiles` makes the truncation visible.
        pr = {
            "number": 6,
            "mergedAt": _iso(NOW),
            "files": [{"path": "org/A.md"}],
            "changedFiles": 150,
        }
        self.assertEqual(org_cap.pr_paths(pr), [])
        self.assertFalse(org_cap.is_org_tooling_pr(pr))

    def test_a_file_list_matching_changed_files_is_counted(self) -> None:
        pr = {
            "number": 7,
            "mergedAt": _iso(NOW),
            "files": [{"path": "org/A.md"}, {"path": "system/b.py"}],
            "changedFiles": 2,
        }
        self.assertEqual(org_cap.pr_paths(pr), ["org/A.md", "system/b.py"])


class SummaryTest(unittest.TestCase):
    def test_counts_window_today_and_caps(self) -> None:
        prs = [
            _pr(1, ["org/WORKFLOWS.md"], hours_ago=1),
            _pr(2, ["system/agentsctl/inbox.py"], hours_ago=2),
            _pr(3, ["agents/pm/memory/facts.md"], hours_ago=3),
            _pr(4, ["system/agentsctl/cli.py", "projects/x/a.py"], hours_ago=4),
            _pr(5, ["org/ROLES.md"], hours_ago=24 * 8),
        ]
        data = org_cap.summarise(prs, repo="o/r", now=NOW)
        self.assertEqual(data["merged"], 4)
        self.assertEqual(data["org_tooling"], 3)
        self.assertEqual(data["product"], 1)
        self.assertEqual(data["prs"], [1, 2, 3])
        self.assertEqual(data["today"]["org_tooling"], 3)
        self.assertFalse(data["over"]["day"])
        self.assertFalse(data["over"]["week"])
        self.assertEqual(data["limits"], {"per_day": 12, "per_week": 60})
        self.assertEqual(data["source"], "gh")

    def test_over_flags_follow_the_limits(self) -> None:
        prs = [_pr(n, ["org/WORKFLOWS.md"], hours_ago=1) for n in range(1, 14)]
        data = org_cap.summarise(prs, now=NOW)
        self.assertTrue(data["over"]["day"])
        self.assertFalse(data["over"]["week"])
        prs = [_pr(n, ["org/WORKFLOWS.md"], hours_ago=1) for n in range(1, 62)]
        data = org_cap.summarise(prs, now=NOW)
        self.assertTrue(data["over"]["week"])

    def test_merges_without_a_timestamp_are_ignored(self) -> None:
        data = org_cap.summarise([{"number": 9, "files": [{"path": "org/A.md"}]}], now=NOW)
        self.assertEqual(data["merged"], 0)

    def test_merges_before_the_rule_start_are_reported_not_counted(self) -> None:
        # NOW is 2026-11-30T12:00Z and rule 6 counts from that day.
        prs = [
            _pr(1, ["org/WORKFLOWS.md"], hours_ago=2),
            _pr(2, ["system/agentsctl/cli.py"], hours_ago=24 * 2),
            _pr(3, ["org/ROLES.md"], hours_ago=24 * 3),
        ]
        data = org_cap.summarise(prs, repo="o/r", now=NOW)
        self.assertEqual(data["org_tooling"], 1)
        self.assertEqual(data["merged"], 1)
        self.assertEqual(data["pre_count_start"], 2)
        self.assertEqual(data["count_start"], "2026-11-30T00:00:00Z")
        self.assertEqual(data["window_since"], "2026-11-23T12:00:00Z")
        self.assertEqual([row["date"] for row in data["by_day"]], ["2026-11-30"])

    def test_pre_rule_merges_do_not_trip_the_week_cap(self) -> None:
        prs = [_pr(n, ["org/WORKFLOWS.md"], hours_ago=24 * 2) for n in range(1, 62)]
        prs.append(_pr(99, ["org/WORKFLOWS.md"], hours_ago=1))
        data = org_cap.summarise(prs, now=NOW)
        self.assertEqual(data["org_tooling"], 1)
        self.assertEqual(data["pre_count_start"], 61)
        self.assertFalse(data["over"]["week"])

    def test_the_floor_stops_binding_once_the_window_rolls_past_it(self) -> None:
        later = NOW + timedelta(days=10)
        prs = [_pr(n, ["org/WORKFLOWS.md"], hours_ago=24 * 8) for n in range(1, 4)]
        prs = [
            {
                **pr,
                "mergedAt": _iso(later - timedelta(days=2, hours=n)),
            }
            for n, pr in enumerate(prs, start=1)
        ]
        data = org_cap.summarise(prs, now=later)
        self.assertEqual(data["org_tooling"], 3)
        self.assertEqual(data["pre_count_start"], 0)
        self.assertEqual(data["count_start"], data["window_since"])

    def test_count_start_none_disables_the_floor(self) -> None:
        prs = [_pr(1, ["org/WORKFLOWS.md"], hours_ago=24 * 3)]
        data = org_cap.summarise(prs, now=NOW, count_start=None)
        self.assertEqual(data["org_tooling"], 1)
        self.assertEqual(data["pre_count_start"], 0)
        self.assertEqual(data["count_start"], "2026-11-23T12:00:00Z")


class ReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name) / "cache" / "org-tooling-prs.json"
        self.calls: list[list[str]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def gh(self, rows):
        def call(args):
            self.calls.append(list(args))
            return rows
        return call

    def test_cache_is_reused_then_refreshed(self) -> None:
        rows = [_pr(1, ["org/WORKFLOWS.md"])]
        first = org_cap.report(
            "o/r", gh_json=self.gh(rows), cache_path=self.cache, now=NOW
        )
        second = org_cap.report(
            "o/r", gh_json=self.gh(rows), cache_path=self.cache, now=NOW
        )
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(first["source"], "gh")
        self.assertEqual(second["source"], "cache")
        self.assertEqual(second["org_tooling"], 1)

        org_cap.report(
            "o/r", gh_json=self.gh(rows), cache_path=self.cache, now=NOW, refresh=True
        )
        self.assertEqual(len(self.calls), 2)

    def test_cache_is_per_repo_and_ignores_a_stale_entry(self) -> None:
        rows = [_pr(1, ["org/WORKFLOWS.md"])]
        org_cap.report("o/r", gh_json=self.gh(rows), cache_path=self.cache, now=NOW)
        org_cap.report("o/other", gh_json=self.gh(rows), cache_path=self.cache, now=NOW)
        self.assertEqual(len(self.calls), 2)
        payload = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(payload["repo"], "o/other")

    def test_fetch_asks_for_merged_prs_since_the_window(self) -> None:
        org_cap.report("o/r", gh_json=self.gh([]), cache_path=self.cache, now=NOW)
        args = self.calls[0]
        self.assertEqual(args[:3], ["pr", "list", "-R"])
        self.assertIn("--state", args)
        self.assertEqual(args[args.index("--state") + 1], "merged")
        search = args[args.index("--search") + 1]
        self.assertEqual(search, "merged:>=2026-11-23T12:00:00Z")
        self.assertIn("files", args[args.index("--json") + 1])


class RenderTest(unittest.TestCase):
    def test_line_names_both_caps(self) -> None:
        data = org_cap.summarise([_pr(1, ["org/A.md"])], now=NOW)
        line = org_cap.render_line(data)
        self.assertIn("1 in 7d", line)
        self.assertIn("cap 60", line)
        self.assertIn("today 1", line)
        self.assertIn("cap 12", line)
        self.assertNotIn("OVER", line)

    def test_line_reports_an_error_and_over_state(self) -> None:
        self.assertIn("unavailable", org_cap.render_line({"error": "gh: boom"}))
        prs = [_pr(n, ["org/A.md"]) for n in range(1, 14)]
        self.assertIn("OVER", org_cap.render_line(org_cap.summarise(prs, now=NOW)))

    def test_prometheus_gauges(self) -> None:
        data = org_cap.summarise([_pr(1, ["org/A.md"])], now=NOW)
        text = org_cap.render_prometheus(data)
        self.assertIn('agents_org_tooling_merges{window="7d"} 1', text)
        self.assertIn("agents_org_tooling_merges_today 1", text)
        self.assertIn('agents_org_tooling_cap_limit{window="7d"} 60', text)
        self.assertEqual(org_cap.render_prometheus({"error": "x"}), "")


# The counter reads a rolling 7-day window from the real clock, so the fixture
# dates must move with it; a hard-coded day silently ages out of the window.
_RECENT = datetime.now(timezone.utc)

MERGED_ROWS = [
    {"number": 11, "mergedAt": _iso(_RECENT - timedelta(hours=3)), "files": [{"path": "org/A.md"}]},
    {"number": 12, "mergedAt": _iso(_RECENT - timedelta(hours=2)), "files": [{"path": "docs/B.md"}]},
    {"number": 13, "mergedAt": _iso(_RECENT - timedelta(hours=1)), "files": [{"path": "projects/x/a.py"}]},
]

OPEN_PR = {
    "number": 5,
    "title": "t",
    "author": {"login": "ops"},
    "headRefName": "agent/ops/x",
    "baseRefName": "main",
    "isDraft": False,
    "mergeable": "MERGEABLE",
    "reviewDecision": "APPROVED",
    "statusCheckRollup": [{"conclusion": "SUCCESS"}],
    "body": "python3 -m unittest discover -s system/tests -v\nOK",
    "url": "https://github.com/Qwarkster/agents/pull/5",
    "updatedAt": "2026-11-30T12:00:00Z",
}


def _is_merged_query(args: list[str]) -> bool:
    if args[:2] != ["pr", "list"]:
        return False
    if "--state" not in args:
        return False
    return args[args.index("--state") + 1] == "merged"


def _fake_gh(args: list[str]):
    if _is_merged_query(args):
        return MERGED_ROWS
    return [OPEN_PR] if args[:2] == ["pr", "list"] else []


def _failing_merged_gh(args: list[str]):
    if _is_merged_query(args):
        raise RuntimeError("gh: boom")
    return [OPEN_PR] if args[:2] == ["pr", "list"] else []


class PrStatusAndMetricsJsonTest(unittest.TestCase):
    """The cap is a read: both JSON surfaces carry ``org_tooling``.

    ``pr status`` must stay usable when the ``gh`` merge query fails, so the
    failure is an error field, never an exception or a lost readiness verdict.
    """

    def setUp(self) -> None:
        from agentsctl.config import Settings
        from agentsctl import db

        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}, "pm": {}},
                    "projects": {
                        "agents": {
                            "repo": "Qwarkster/agents",
                            "lead": "pm",
                            "merge_policy": {"require_ci": True},
                        }
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pr_args(self):
        import argparse

        return argparse.Namespace(
            home=str(self.home),
            pr_command="status",
            project="agents",
            repo=None,
            lead=None,
            limit=20,
            state="open",
            base=None,
            search=None,
            json=True,
            refresh=True,
        )

    def test_pr_status_json_carries_the_counter(self) -> None:
        import io
        from agentsctl import cli

        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=_fake_gh), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_pr(self._pr_args()), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["org_tooling"]["repo"], "Qwarkster/agents")
        self.assertEqual(payload["org_tooling"]["org_tooling"], 2)
        self.assertEqual(payload["org_tooling"]["product"], 1)
        self.assertTrue(payload["prs"][0]["ready"])

    def test_gh_failure_leaves_readiness_intact(self) -> None:
        import io
        from agentsctl import cli

        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=_failing_merged_gh), mock.patch(
            "sys.stdout", out
        ):
            self.assertEqual(cli.cmd_pr(self._pr_args()), 0)
        payload = json.loads(out.getvalue())
        self.assertIn("boom", payload["org_tooling"]["error"])
        self.assertTrue(payload["prs"][0]["ready"])

    def test_metrics_json_carries_the_counter(self) -> None:
        import argparse
        import io
        from agentsctl import cli

        args = argparse.Namespace(
            home=str(self.home), days=1, format="json", schedules=False, refresh=True
        )
        out = io.StringIO()
        with mock.patch.object(cli, "_gh_json", side_effect=_fake_gh), mock.patch("sys.stdout", out):
            self.assertEqual(cli.cmd_metrics(args), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["org_tooling"]["org_tooling"], 2)
