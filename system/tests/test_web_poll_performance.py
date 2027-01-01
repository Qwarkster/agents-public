"""Regression guards for the panel's hot polling endpoints.

The browser polls /api/overview, /api/state and /api/metrics while open. Two
costs made a freshly opened panel take seconds per poll:

* /api/overview called fileview.allowlisted_roots once per visible message and
  active run, and each call resolved 40+ project/worktree/temp roots.
* /api/metrics rebuilt the whole snapshot (scanning the events table) on every
  request even though the panel polls it every few seconds.

Run with:  python3 -m unittest system.tests.test_web_poll_performance -v
"""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import fileview, web  # noqa: E402
from agentsctl.config import Org, ProjectConfig, Settings  # noqa: E402


class AllowlistedRootsCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        fileview._ROOTS_CACHE.clear()

    def tearDown(self) -> None:
        fileview._ROOTS_CACHE.clear()
        self._tmp.cleanup()

    def test_surface_base_reuses_roots_across_messages(self) -> None:
        with mock.patch.object(
            fileview, "allowlisted_roots", wraps=fileview.allowlisted_roots
        ) as spy:
            for _ in range(25):
                fileview.surface_base(self.settings, None, workdir=str(self.home))
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(spy.call_args.args[0], self.settings)

    def test_cache_expires_after_the_ttl(self) -> None:
        with mock.patch.object(fileview, "time") as fake_time:
            fake_time.monotonic.return_value = 100.0
            fileview.cached_allowlisted_roots(self.settings)
            fileview.cached_allowlisted_roots(self.settings)
            self.assertEqual(len(fileview._ROOTS_CACHE), 1)
            fake_time.monotonic.return_value = 100.0 + fileview._ROOTS_TTL_S + 1
            fileview.cached_allowlisted_roots(self.settings)
            self.assertEqual(len(fileview._ROOTS_CACHE), 1)
            # A new timestamp replaced the entry rather than adding one.
            self.assertEqual(
                next(iter(fileview._ROOTS_CACHE.values()))[0],
                100.0 + fileview._ROOTS_TTL_S + 1,
            )


class MetricsResponseCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        web.clear_response_cache()

    def tearDown(self) -> None:
        web.clear_response_cache()
        self._tmp.cleanup()

    def _handler(self) -> web.Handler:
        handler = object.__new__(web.Handler)
        handler.settings = self.settings
        return handler

    def test_metrics_payload_is_served_from_cache_within_ttl(self) -> None:
        handler = self._handler()
        with mock.patch.object(web.metrics_router, "snapshot", return_value={"ok": 1}) as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(web, "low_power") as low_power, mock.patch.object(
                    handler, "_org", return_value=mock.MagicMock(config_path=Path("/tmp/org.json"))
                ):
                    low_power.enabled.return_value = False
                    first = handler._metrics(1)
                    second = handler._metrics(1)
            self.assertEqual(first, {"ok": 1})
            self.assertEqual(second, {"ok": 1})
            self.assertEqual(snap.call_count, 1)

    def test_stale_payload_serves_without_blocking_and_refreshes_once(self) -> None:
        handler = self._handler()
        org = mock.MagicMock(config_path=Path("/tmp/org.json"))
        key = ("metrics", str(self.settings.home), 1, Path("/tmp/org.json"))
        web._cache_put(key, {"stale": True}, web._METRICS_CACHE_TTL_S)
        # Age the entry past the fresh TTL but inside the stale window.
        web._RESPONSE_CACHE[key] = (time.monotonic() - 60, {"stale": True})
        started = threading.Event()
        release = threading.Event()

        def slow(conn, days, home):
            started.set()
            release.wait(2)
            return {"fresh": True}

        with mock.patch.object(web.metrics_router, "snapshot", side_effect=slow) as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                    web, "low_power"
                ) as low_power:
                    low_power.enabled.return_value = False
                    first = handler._metrics(1)
                    self.assertEqual(first, {"stale": True})
                    self.assertTrue(started.wait(2))
                    # A second stale read returns the same payload and does not
                    # start a second refresh while the first is still running.
                    second = handler._metrics(1)
                    self.assertEqual(second, {"stale": True})
                    release.set()
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and snap.call_count < 1:
                        time.sleep(0.01)
                    time.sleep(0.05)
                    self.assertEqual(snap.call_count, 1)
                    self.assertEqual(handler._metrics(1), {"fresh": True})

    def test_different_windows_do_not_share_a_cache_entry(self) -> None:
        handler = self._handler()
        with mock.patch.object(
            web.metrics_router, "snapshot", side_effect=lambda conn, days, home: {"days": days}
        ) as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(web, "low_power") as low_power, mock.patch.object(
                    handler, "_org", return_value=mock.MagicMock(config_path=Path("/tmp/org.json"))
                ):
                    low_power.enabled.return_value = False
                    self.assertEqual(handler._metrics(1), {"days": 1})
                    self.assertEqual(handler._metrics(7), {"days": 7})
            self.assertEqual(snap.call_count, 2)


class ColdMetricsPathTests(unittest.TestCase):
    """Cold first-hit GET /api/metrics must not block on the large-DB scan."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        web.clear_response_cache()

    def tearDown(self) -> None:
        web.clear_response_cache()
        self._tmp.cleanup()

    def _handler(self) -> web.Handler:
        handler = object.__new__(web.Handler)
        handler.settings = self.settings
        return handler

    def _org(self):
        config = self.home / "org.json"
        config.write_text("{}", encoding="utf-8")
        return mock.MagicMock(config_path=config, peak_window=None)

    def _wait_refresh(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and web._METRICS_REFRESHING:
            time.sleep(0.01)

    def test_cold_miss_returns_bounded_partial_while_refresh_runs(self) -> None:
        handler = self._handler()
        org = self._org()
        started = threading.Event()
        release = threading.Event()

        def slow(conn, days, home):
            started.set()
            release.wait(5)
            return {"fresh": True}

        try:
            with mock.patch.object(web, "_METRICS_COLD_WAIT_S", 0.05):
                with mock.patch.object(web.metrics_router, "snapshot", side_effect=slow) as snap:
                    with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                        with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                            web, "low_power"
                        ) as low_power:
                            low_power.enabled.return_value = False
                            begin = time.monotonic()
                            payload = handler._metrics(7)
                            elapsed = time.monotonic() - begin
                            self.assertTrue(started.wait(2))
                            self.assertLess(elapsed, 1.0)
                            self.assertTrue(payload.get("warming"))
                            self.assertEqual(payload["window_days"], 7)
                            self.assertEqual(payload["tokens"]["total"], 0)
                            for key in (
                                "generated_at", "since", "messages", "queued", "running",
                                "oldest_queued_seconds", "runs", "failures", "tokens",
                                "models", "models_coverage", "context", "tool_output",
                                "concise", "nano_aiu", "cancellations", "agents", "daily",
                                "series", "projects", "tasks", "durations", "deliverables",
                            ):
                                self.assertIn(key, payload)
                            release.set()
                            self._wait_refresh()
                            self.assertEqual(handler._metrics(7), {"fresh": True})
                            self.assertEqual(snap.call_count, 1)
        finally:
            release.set()
            self._wait_refresh()

    def test_cold_miss_returns_complete_snapshot_when_refresh_is_fast(self) -> None:
        handler = self._handler()
        org = self._org()
        with mock.patch.object(web.metrics_router, "snapshot", return_value={"ok": 2}) as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                    web, "low_power"
                ) as low_power:
                    low_power.enabled.return_value = False
                    self.assertEqual(handler._metrics(1), {"ok": 2})
        self.assertEqual(snap.call_count, 1)

    def test_fresh_persisted_last_good_payload_serves_without_blocking(self) -> None:
        handler = self._handler()
        org = self._org()
        web._save_metrics_disk(self.settings, 7, org, {"persisted": True})
        with mock.patch.object(web.metrics_router, "snapshot") as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                    web, "low_power"
                ) as low_power:
                    low_power.enabled.return_value = False
                    begin = time.monotonic()
                    payload = handler._metrics(7)
                    elapsed = time.monotonic() - begin
        self.assertEqual(payload, {"persisted": True})
        self.assertLess(elapsed, 0.5)
        self.assertEqual(snap.call_count, 0)

    def test_stale_persisted_payload_serves_and_refreshes(self) -> None:
        handler = self._handler()
        org = self._org()
        web._save_metrics_disk(self.settings, 7, org, {"stale_disk": True})
        path = web._metrics_disk_path(self.settings, 7, org)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["saved_at"] = time.time() - 60
        path.write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(
            web.metrics_router, "snapshot", return_value={"fresh_disk": True}
        ) as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                    web, "low_power"
                ) as low_power:
                    low_power.enabled.return_value = False
                    self.assertEqual(handler._metrics(7), {"stale_disk": True})
                    self._wait_refresh()
                    self.assertEqual(handler._metrics(7), {"fresh_disk": True})
        self.assertEqual(snap.call_count, 1)

    def test_expired_persisted_payload_is_ignored(self) -> None:
        handler = self._handler()
        org = self._org()
        web._save_metrics_disk(self.settings, 7, org, {"expired_disk": True})
        path = web._metrics_disk_path(self.settings, 7, org)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["saved_at"] = time.time() - web._METRICS_STALE_TTL_S - 10
        path.write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(
            web.metrics_router, "snapshot", return_value={"fresh": True}
        ) as snap:
            with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                    web, "low_power"
                ) as low_power:
                    low_power.enabled.return_value = False
                    self.assertEqual(handler._metrics(7), {"fresh": True})
        self.assertEqual(snap.call_count, 1)

    def test_changed_org_config_invalidates_persisted_payload(self) -> None:
        org = self._org()
        web._save_metrics_disk(self.settings, 7, org, {"persisted": True})
        self.assertIsNotNone(web._load_metrics_disk(self.settings, 7, org))
        org.config_path.write_text('{"changed": true}', encoding="utf-8")
        self.assertIsNone(web._load_metrics_disk(self.settings, 7, org))

    def test_cached_payload_gets_live_low_power_block(self) -> None:
        handler = self._handler()
        org = self._org()
        key = ("metrics", str(self.settings.home), 1, org.config_path)
        web._cache_put(key, {"cost": {"low_power": {"cap": 9}}, "other": 1}, web._METRICS_CACHE_TTL_S)
        with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
            web, "low_power"
        ) as low_power:
            low_power.enabled.return_value = True
            low_power.status.return_value = {"cap": 2}
            low_power.default_percentage.return_value = 100
            low_power.default_agents.return_value = 2
            payload = handler._metrics(1)
        self.assertEqual(payload["cost"]["low_power"], {"cap": 2})
        self.assertEqual(payload["other"], 1)
        self.assertEqual(web._RESPONSE_CACHE[key][1]["cost"]["low_power"], {"cap": 9})

    def test_warm_metrics_async_populates_selectable_windows(self) -> None:
        org = mock.MagicMock(config_path=None, peak_window=None)
        bound = type(
            "BoundHandler", (web.Handler,), {"settings": self.settings, "org": org}
        )
        with mock.patch.object(
            web.metrics_router,
            "snapshot",
            side_effect=lambda conn, days, home: {"days": days},
        ) as snap:
            with mock.patch.object(web.Handler, "_conn", return_value=mock.MagicMock()):
                with mock.patch.object(web.Handler, "_org", return_value=org), mock.patch.object(
                    web, "low_power"
                ) as low_power:
                    low_power.enabled.return_value = False
                    thread = web.warm_metrics_async(bound)
                    thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(
            sorted(call.kwargs["days"] for call in snap.call_args_list),
            [1, 3, 7, 30, 90],
        )
        for days in web._METRICS_WARM_DAYS:
            key = ("metrics", str(self.settings.home), days, None)
            self.assertIn(key, web._RESPONSE_CACHE)

    def test_warm_list_covers_panel_selectable_windows(self) -> None:
        static = Path(__file__).resolve().parents[1] / "agentsctl" / "static"
        for relative in ("panel/panel-core.js", "index.html"):
            text = (static / relative).read_text(encoding="utf-8")
            match = re.search(r"const METRICS_WINDOWS = \[([^\]]+)\];", text)
            self.assertIsNotNone(match, relative)
            windows = {int(part) for part in match.group(1).split(",")}
            self.assertTrue(
                windows <= set(web._METRICS_WARM_DAYS),
                f"{relative}: {sorted(windows - set(web._METRICS_WARM_DAYS))} not warmed",
            )
        for relative in ("panel/index.html", "index.html"):
            text = (static / relative).read_text(encoding="utf-8")
            buttons = {int(day) for day in re.findall(r'data-days="(\d+)"', text)}
            self.assertTrue(
                buttons <= set(web._METRICS_WARM_DAYS),
                f"{relative}: {sorted(buttons - set(web._METRICS_WARM_DAYS))} not warmed",
            )

    def test_refresh_failure_is_logged_and_rate_limited(self) -> None:
        handler = self._handler()
        org = self._org()
        stderr = io.StringIO()

        def fail(conn, days, home):
            raise RuntimeError(f"boom-{days}")

        with mock.patch.object(web, "_METRICS_COLD_WAIT_S", 0.01):
            with mock.patch.object(web.metrics_router, "snapshot", side_effect=fail):
                with mock.patch.object(handler, "_conn", return_value=mock.MagicMock()):
                    with mock.patch.object(handler, "_org", return_value=org), mock.patch.object(
                        web, "low_power"
                    ) as low_power:
                        low_power.enabled.return_value = False
                        with mock.patch.object(sys, "stderr", stderr):
                            handler._metrics(1)
                            self._wait_refresh()
                            first = stderr.getvalue()
                            self.assertIn("metrics refresh failed for days=1", first)
                            self.assertIn("RuntimeError: boom-1", first)
                            self.assertIn("Traceback", first)
                            # A second failure inside the log interval is
                            # suppressed rather than logged per request.
                            handler._metrics(1)
                            self._wait_refresh()
                            self.assertEqual(stderr.getvalue(), first)
                            # Once the interval elapses the report returns and
                            # carries the suppressed count.
                            with mock.patch.object(
                                web, "_METRICS_REFRESH_LOG_INTERVAL_S", 0.0
                            ):
                                handler._metrics(1)
                                self._wait_refresh()
                            second = stderr.getvalue()
                            self.assertEqual(
                                second.count("metrics refresh failed for days=1"), 2
                            )
                            self.assertIn("(1 more suppressed)", second)


class ResolveBatchSuffixWalkTests(unittest.TestCase):
    """A resolve batch must walk each allowlisted root once, not once per ref.

    Every unresolved reference used to repeat the full suffix walk over all
    roots (39 roots x 8000 entries on a populated host); a 45-path batch took
    tens of seconds and starved the panel's other API calls. The batch now
    builds one basename index per root and reuses it across references.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.proj_a = self.root / "projA"
        self.proj_b = self.root / "projB"
        for path, text in {
            self.home / "docs" / "home-note.md": "# home\n",
            self.proj_a / "src" / "deep" / "target.py": "print('a')\n",
            self.proj_a / "docs" / "dup.md": "# dup A\n",
            self.proj_b / "docs" / "dup.md": "# dup B\n",
        }.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.org = Org(
            agents={},
            projects={
                "alpha": ProjectConfig(slug="alpha", path=str(self.proj_a)),
                "beta": ProjectConfig(slug="beta", path=str(self.proj_b)),
            },
            schedules=[],
            defaults={},
            source=self.root / "org.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_batch_walks_each_directory_once_and_keeps_suffix_semantics(self) -> None:
        refs = [f"nope/missing-{i}.md" for i in range(12)]
        refs += ["src/deep/target.py", "docs/dup.md"]
        scanned: list[str] = []
        real_scandir = fileview.os.scandir

        def counting_scandir(path, *args, **kwargs):
            scanned.append(str(path))
            return real_scandir(path, *args, **kwargs)

        with mock.patch.object(fileview.os, "scandir", side_effect=counting_scandir):
            result = fileview.resolve_batch(
                self.settings, {"base": str(self.home), "path": refs}, org=self.org
            )
        results = result["results"]
        self.assertEqual([item["status"] for item in results[:12]], ["missing"] * 12)
        self.assertEqual(results[12]["status"], "resolved")
        self.assertEqual(results[12]["path"], str(self.proj_a / "src" / "deep" / "target.py"))
        self.assertEqual(results[13]["status"], "ambiguous")
        self.assertEqual(
            sorted(Path(item["path"]) for item in results[13]["candidates"]),
            sorted([self.proj_a / "docs" / "dup.md", self.proj_b / "docs" / "dup.md"]),
        )
        self.assertTrue(scanned)
        self.assertEqual(max(scanned.count(path) for path in set(scanned)), 1)


if __name__ == "__main__":
    unittest.main()
