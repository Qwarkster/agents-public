"""The hourly update tick must be able to deliver its own alert.

Before 2026-12-13 every ``agentsctl send`` in ``agents-update-tick`` omitted
``--from``, so the CLI refused with "sending as 'human' needs --operator".
The first failure wrote the fingerprint anyway and all later ticks stayed quiet,
which is how a dirty registry blocked updates for ~16h without a mail.

These tests stub the updater and assert the alert command, the fingerprint
watermark, and the re-alert/retry behaviour. Each alert carries its own epoch in
the idempotency key so a re-alert cannot dedupe onto a cancelled or completed
earlier message (2026-12-24 credential-outage incident).

Run with:  python3 -m unittest system.tests.test_update_tick -v
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "system" / "deploy" / "agents-update-tick"

FAKE_AGENTSCTL = """#!/bin/sh
case "$1" in
  update)
    echo "update: refusing to update with uncommitted code changes"
    exit 2
    ;;
  send)
    printf '%s\\n' "$*" >> "$AGENTS_TEST_CALLS"
    if [ "${AGENTS_TEST_SEND_RC:-0}" != "0" ]; then
      echo "error: send failed"
      exit "${AGENTS_TEST_SEND_RC}"
    fi
    exit 0
    ;;
esac
exit 0
"""

FAKE_GIT = """#!/bin/sh
for arg in "$@"; do
  [ "$arg" = "rev-parse" ] && { echo "deadbee"; exit 0; }
done
exit 0
"""

# Deterministic epoch clock for the alert idempotency key: each `date +%s`
# advances one second. Log timestamps (`date -Is`) use the real clock.
FAKE_DATE = """#!/bin/sh
if [ "$1" = "+%s" ]; then
  clock="${AGENTS_TEST_CLOCK:-}"
  n=1700000000
  [ -n "$clock" ] && [ -f "$clock" ] && n="$(cat "$clock")"
  n=$((n + 1))
  [ -n "$clock" ] && printf '%s\\n' "$n" >"$clock"
  printf '%s\\n' "$n"
  exit 0
fi
exec __REAL_DATE__ "$@"
"""


class UpdateTickAlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.home = base / "agents"
        self.state = base / "state"
        self.calls = base / "calls"
        self.bin = base / "bin"
        for directory in (self.home, self.bin):
            directory.mkdir(parents=True)
        (self.home / "agentsctl").write_text(FAKE_AGENTSCTL, encoding="utf-8")
        (self.home / "agentsctl").chmod(0o755)
        (self.bin / "git").write_text(FAKE_GIT, encoding="utf-8")
        (self.bin / "git").chmod(0o755)
        real_date = shutil.which("date") or "/usr/bin/date"
        (self.bin / "date").write_text(
            FAKE_DATE.replace("__REAL_DATE__", real_date), encoding="utf-8"
        )
        (self.bin / "date").chmod(0o755)
        self.clock = base / "clock"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, **overrides: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "AGENTS_HOME": str(self.home),
            "AGENTS_TICK_STATE": str(self.state),
            "AGENTS_TEST_CALLS": str(self.calls),
            "AGENTS_TEST_CLOCK": str(self.clock),
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
        }
        env.update(overrides)
        return subprocess.run(
            ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
        )

    def _log(self) -> str:
        return (self.state / "tick.log").read_text(encoding="utf-8")

    def test_first_failure_alerts_as_scheduler_and_is_deduplicated(self) -> None:
        first = self._run()
        self.assertEqual(first.returncode, 1)
        calls = self.calls.read_text(encoding="utf-8")
        self.assertIn("send --to ops --from scheduler", calls)
        self.assertIn("--idempotency-key update-fail-", calls)
        self.assertIn("alert-enqueued to=ops", self._log())
        self.assertTrue((self.state / "failure.fingerprint").exists())

        second = self._run()
        self.assertEqual(second.returncode, 0)
        self.assertIn("idle-suppressed same-failure", self._log())
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_realert_interval_repeats_a_persistent_failure(self) -> None:
        self.assertEqual(self._run().returncode, 1)
        self.assertEqual(self._run(AGENTS_TICK_REALERT_S="0").returncode, 1)
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)

    def test_realert_uses_a_fresh_idempotency_key(self) -> None:
        # `agentsctl send` dedupes a repeated idempotency key even when the
        # earlier message is cancelled or done, so each alert generation must
        # carry its own key or a recurring failure silently queues nothing.
        self.assertEqual(self._run().returncode, 1)
        self.assertEqual(self._run(AGENTS_TICK_REALERT_S="0").returncode, 1)
        lines = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        keys = []
        for line in lines:
            parts = line.split()
            keys.append(parts[parts.index("--idempotency-key") + 1])
        self.assertRegex(keys[0], r"^update-fail-[0-9a-f]{16}-[0-9]+$")
        self.assertRegex(keys[1], r"^update-fail-[0-9a-f]{16}-[0-9]+$")
        self.assertNotEqual(keys[0], keys[1])

    def test_failed_enqueue_is_retried_on_the_next_tick(self) -> None:
        failed = self._run(AGENTS_TEST_SEND_RC="1")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("FAIL could not enqueue alert", self._log())
        self.assertFalse((self.state / "failure.fingerprint").exists())

        retried = self._run()
        self.assertEqual(retried.returncode, 1)
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)
        self.assertTrue((self.state / "failure.fingerprint").exists())

    def test_pending_restart_skips_update_and_activation(self) -> None:
        runtime = self.home / "runtime"
        runtime.mkdir()
        (runtime / "restart.request").write_text('{"reason": "deploy activate"}\n', encoding="utf-8")
        skipped = self._run()
        self.assertEqual(skipped.returncode, 0)
        self.assertIn("idle restart-pending", self._log())
        self.assertFalse(self.calls.exists())
        # the queued request is left for the supervisor to consume after drain
        self.assertTrue((runtime / "restart.request").exists())


if __name__ == "__main__":
    unittest.main()
