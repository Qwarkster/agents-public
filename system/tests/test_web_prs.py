"""GET /api/prs contract tests: shape, 60s cache and per-project failure.

Run with:  python3 -m unittest system.tests.test_web_prs -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, inbox, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402

AGENTS = {"alpha": {"role": "Alpha role"}, "pm": {"role": "PM role"}}
PROJECTS = {
    "lunar-lander": {"repo": "example-org/lunar-lander", "lead": "pm"},
    "retro-weather": {"repo": "example-org/retro-weather", "lead": "pm"},
}

READY_PR = {
    "number": 12,
    "title": "Add score screen",
    "author": {"login": "implementer"},
    "url": "https://github.com/example-org/lunar-lander/pull/12",
    "createdAt": "2026-11-20T00:00:00Z",
    "isDraft": False,
    "mergeable": "MERGEABLE",
    "reviewDecision": "",
    "body": "python3 -m unittest system.tests.test_core\n3 passed",
    "statusCheckRollup": [],
}


class WebPrsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"agents": AGENTS, "projects": PROJECTS, "schedules": []}),
            encoding="utf-8",
        )
        self.org = Org.load(path)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))
        web.reset_pr_panel_cache()
        self.calls: list[str] = []

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        web.reset_pr_panel_cache()
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def fetcher(self, prs_by_repo: dict):
        def fetch(repo: str):
            self.calls.append(repo)
            result = prs_by_repo.get(repo, [])
            if isinstance(result, Exception):
                raise result
            return result

        return fetch

    def serve(self, fetcher) -> str:
        bound = type(
            "BoundHandler",
            (web.Handler,),
            {"settings": self.settings, "org": self.org, "pr_fetcher": fetcher},
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url: str):
        return self._opener.open(Request(url), timeout=5)

    # -- payload ---------------------------------------------------------
    def test_shape_with_no_open_prs(self) -> None:
        payload = web.pr_panel_payload(
            self.settings, self.org, fetch=self.fetcher({})
        )
        self.assertEqual(set(payload), {"updated_at", "projects"})
        self.assertEqual([item["project"] for item in payload["projects"]],
                         ["lunar-lander", "retro-weather"])
        for item in payload["projects"]:
            self.assertEqual(set(item), {"project", "label", "repo", "open", "error"})
            self.assertEqual(item["open"], [])
            self.assertIsNone(item["error"])
        self.assertEqual(payload["projects"][0]["label"], "Lunar Lander")

    def test_shape_with_open_prs_and_state_mapping(self) -> None:
        draft = {**READY_PR, "number": 13, "isDraft": True}
        conflict = {**READY_PR, "number": 14, "mergeable": "CONFLICTING"}
        blocked = {**READY_PR, "number": 15, "body": ""}
        payload = web.pr_panel_payload(
            self.settings,
            self.org,
            fetch=self.fetcher({PROJECTS["lunar-lander"]["repo"]: [READY_PR, draft, conflict, blocked]}),
        )
        lunar = payload["projects"][0]
        rows = {row["number"]: row for row in lunar["open"]}
        self.assertEqual(set(rows[12]), {
            "number", "title", "author", "url", "created_at", "age_hours", "state", "reason",
        })
        self.assertEqual(rows[12]["state"], "ready")
        self.assertIsNone(rows[12]["reason"])
        self.assertEqual(rows[12]["author"], "implementer")
        self.assertEqual(rows[12]["created_at"], "2026-11-20T00:00:00Z")
        self.assertGreaterEqual(rows[12]["age_hours"], 0.0)
        self.assertEqual(rows[13]["state"], "draft")
        self.assertEqual(rows[14]["state"], "conflict")
        self.assertEqual(rows[15]["state"], "blocked")
        self.assertIn("no local test evidence", rows[15]["reason"])
        self.assertEqual([row["number"] for row in lunar["open"]], [12, 13, 14, 15])

    def test_project_filter_reads_the_same_cache(self) -> None:
        fetch = self.fetcher({PROJECTS["lunar-lander"]["repo"]: [READY_PR]})
        full = web.pr_panel_payload(self.settings, self.org, fetch=fetch)
        filtered = web.pr_panel_payload(
            self.settings, self.org, project="lunar-lander", fetch=fetch
        )
        self.assertEqual([item["project"] for item in filtered["projects"]], ["lunar-lander"])
        self.assertEqual(filtered["updated_at"], full["updated_at"])
        unknown = web.pr_panel_payload(self.settings, self.org, project="nope", fetch=fetch)
        self.assertEqual(unknown["projects"], [])
        self.assertEqual(len(self.calls), len(PROJECTS))

    def test_cache_serves_second_call_within_60s(self) -> None:
        clock = [1000.0]
        fetch = self.fetcher({})
        first = web.pr_panel_payload(self.settings, self.org, fetch=fetch, clock=lambda: clock[0])
        self.assertEqual(len(self.calls), len(PROJECTS))
        clock[0] += 59.0
        second = web.pr_panel_payload(self.settings, self.org, fetch=fetch, clock=lambda: clock[0])
        self.assertEqual(len(self.calls), len(PROJECTS), "second poll must not refetch")
        self.assertEqual(first, second)
        clock[0] += 2.0
        web.pr_panel_payload(self.settings, self.org, fetch=fetch, clock=lambda: clock[0])
        self.assertEqual(len(self.calls), len(PROJECTS) * 2, "cache expires after 60s")

    def test_one_failing_project_keeps_the_rest(self) -> None:
        fetch = self.fetcher({
            PROJECTS["lunar-lander"]["repo"]: [READY_PR],
            PROJECTS["retro-weather"]["repo"]: RuntimeError("gh: not authenticated"),
        })
        payload = web.pr_panel_payload(self.settings, self.org, fetch=fetch)
        items = {item["project"]: item for item in payload["projects"]}
        self.assertEqual(len(items["lunar-lander"]["open"]), 1)
        self.assertIsNone(items["lunar-lander"]["error"])
        self.assertEqual(items["retro-weather"]["open"], [])
        self.assertIn("not authenticated", items["retro-weather"]["error"])

    def test_project_without_repo_reports_error(self) -> None:
        path = self.settings.org_config_path
        projects = dict(PROJECTS)
        projects["orphan"] = {"lead": "pm"}
        path.write_text(json.dumps({"agents": AGENTS, "projects": projects, "schedules": []}),
                        encoding="utf-8")
        org = Org.load(path)
        payload = web.pr_panel_payload(self.settings, org, fetch=self.fetcher({}))
        orphan = [item for item in payload["projects"] if item["project"] == "orphan"][0]
        self.assertEqual(orphan["repo"], None)
        self.assertIn("no repo", orphan["error"])

    # -- HTTP route ------------------------------------------------------
    def test_route_serves_json_and_filter(self) -> None:
        base = self.serve(self.fetcher({PROJECTS["lunar-lander"]["repo"]: [READY_PR]}))
        with self.get(base + "/api/prs") as response:
            self.assertEqual(response.status, 200)
            payload = json.load(response)
        self.assertEqual(set(payload), {"updated_at", "projects"})
        self.assertEqual(len(payload["projects"]), len(PROJECTS))
        with self.get(base + "/api/prs?project=lunar-lander") as response:
            filtered = json.load(response)
        self.assertEqual([item["project"] for item in filtered["projects"]], ["lunar-lander"])
        self.assertEqual(filtered["projects"][0]["open"][0]["number"], 12)

    def test_route_is_get_only(self) -> None:
        base = self.serve(self.fetcher({}))
        request = Request(base + "/api/prs", data=b"{}", method="POST")
        with self.assertRaises(HTTPError) as denied:
            self._opener.open(request, timeout=5)
        self.assertIn(denied.exception.code, (404, 405))


if __name__ == "__main__":
    unittest.main()
