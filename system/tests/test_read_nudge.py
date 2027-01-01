"""SI-126: the bash-read cluster nudge toward the ``view`` tool.

Run with:  python3 -m unittest system.tests.test_read_nudge -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, read_nudge, runner  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


def start(call_id: str, command: str, tool: str = "bash", turn=None) -> dict:
    arguments = {"command": command} if tool == "bash" else {"path": command}
    data = {"toolCallId": call_id, "toolName": tool, "arguments": arguments}
    if turn is not None:
        data["turnId"] = str(turn)
    return {"type": "tool.execution_start", "data": data}


def complete(call_id: str, turn=None) -> dict:
    data = {"toolCallId": call_id, "success": True}
    if turn is not None:
        data["turnId"] = str(turn)
    return {"type": "tool.execution_complete", "data": data}


class ReadCommandTests(unittest.TestCase):
    def test_sed_and_grep_reads_are_recognised(self) -> None:
        for command in (
            "sed -n '1,80p' system/agentsctl/runner.py",
            "grep -n 'def main' system/agentsctl/cli.py",
            "grep -rn validate_result system/",
            "cd /home/user/projects/agents && sed -n '1,20p' README.md",
            "grep -n 'x' file.py | head -20",
            "cat system/config/org.json",
        ):
            self.assertTrue(read_nudge.is_read_command(command), command)

    def test_writes_and_other_commands_are_not_reads(self) -> None:
        for command in (
            "",
            "sed -i 's/a/b/' file.py",
            "sed -Ei 's/a/b/' file.py",
            "cat > notes.md <<'EOF'\nx\nEOF",
            "python3 -m unittest system.tests.test_core -v",
            "git status --porcelain",
            "echo 'hello'",
            "grep -n foo file.py > out.txt",
        ):
            self.assertFalse(read_nudge.is_read_command(command), command)

    def test_command_from_accepts_json_arguments(self) -> None:
        self.assertEqual(
            read_nudge.command_from('{"command": "sed -n 1p f"}'), "sed -n 1p f"
        )
        self.assertEqual(read_nudge.command_from({"cmd": "grep x f"}), "grep x f")
        self.assertEqual(read_nudge.command_from(None), "")


class ReadNudgeTests(unittest.TestCase):
    def _replay(self, nudge, calls, *, turn=None):
        pending: dict[str, bool] = {}
        hints = []
        for index, (tool, command) in enumerate(calls):
            call_id = f"call_{index}"
            nudge.observe_start(start(call_id, command, tool, turn), {}, pending)
            hint = nudge.observe_complete(complete(call_id, turn), {}, pending)
            if hint:
                hints.append(hint)
        return hints

    def test_top_cluster_emits_exactly_one_hint(self) -> None:
        # The replay from ``agentsctl tools repeats --days 7``: sed -> grep -> sed.
        nudge = read_nudge.ReadNudge()
        hints = self._replay(
            nudge,
            [
                ("bash", "sed -n '1,80p' f.py"),
                ("bash", "grep -n 'def main' f.py"),
                ("bash", "sed -n '90,140p' f.py"),
            ],
        )
        self.assertEqual(hints, [read_nudge.NUDGE])
        self.assertEqual(nudge.hints, 1)

    def test_one_off_read_gets_no_hint(self) -> None:
        nudge = read_nudge.ReadNudge()
        hints = self._replay(nudge, [("bash", "sed -n '1,20p' f.py")])
        self.assertEqual(hints, [])
        self.assertEqual(nudge.consecutive, 1)

    def test_view_between_reads_resets_the_cluster(self) -> None:
        nudge = read_nudge.ReadNudge()
        hints = self._replay(
            nudge,
            [
                ("bash", "sed -n '1,20p' f.py"),
                ("view", "f.py"),
                ("bash", "grep -n 'x' f.py"),
            ],
        )
        self.assertEqual(hints, [])
        self.assertEqual(nudge.consecutive, 1)

    def test_non_read_bash_command_resets_the_cluster(self) -> None:
        nudge = read_nudge.ReadNudge()
        hints = self._replay(
            nudge,
            [
                ("bash", "grep -n 'x' f.py"),
                ("bash", "python3 -m unittest system.tests.test_core -v"),
                ("bash", "grep -n 'y' f.py"),
            ],
        )
        self.assertEqual(hints, [])

    def test_completion_without_start_event_still_counts(self) -> None:
        nudge = read_nudge.ReadNudge()
        pending: dict[str, bool] = {}
        nudge.observe_complete(
            {
                "type": "tool.execution_complete",
                "data": {
                    "toolCallId": "late",
                    "toolName": "bash",
                    "arguments": {"command": "sed -n 1p f.py"},
                },
            },
            {},
            pending,
        )
        self.assertEqual(nudge.consecutive, 1)

    def test_hint_repeats_after_turn_cooldown_up_to_max_hints(self) -> None:
        nudge = read_nudge.ReadNudge(max_hints=3, cooldown_turns=1)
        pending: dict[str, bool] = {}
        hints = []
        # Three clusters in consecutive turns: each pair of reads re-emits one hint.
        for turn in range(1, 5):
            for index, command in enumerate(
                ("sed -n 1p f.py", "grep -n x f.py")
            ):
                call_id = f"t{turn}_{index}"
                nudge.observe_start(start(call_id, command, turn=turn), {}, pending)
                hint = nudge.observe_complete(complete(call_id, turn=turn), {}, pending)
                if hint:
                    hints.append((turn, hint))
        self.assertEqual([turn for turn, _ in hints], [1, 2, 3])
        self.assertEqual(hints[0][1], read_nudge.NUDGE)
        self.assertEqual(nudge.hints, 3)
        self.assertIn("grep", read_nudge.NUDGE)
        self.assertIn("view_range", read_nudge.NUDGE)

    def test_no_hint_storm_within_one_turn(self) -> None:
        nudge = read_nudge.ReadNudge(max_hints=3, cooldown_turns=1)
        pending: dict[str, bool] = {}
        hints = []
        for index, command in enumerate(
            (
                "sed -n 1p a.py", "grep -n x a.py", "sed -n 2p b.py",
                "grep -n y b.py", "cat c.py", "head -5 d.py",
            )
        ):
            call_id = f"t1_{index}"
            nudge.observe_start(start(call_id, command, turn=1), {}, pending)
            hint = nudge.observe_complete(complete(call_id, turn=1), {}, pending)
            if hint:
                hints.append(hint)
        self.assertEqual(hints, [read_nudge.NUDGE])
        self.assertEqual(nudge.hints, 1)


class ReadNudgeWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.settings = Settings(home=Path(self._tmp.name), file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject,"
            " created_at, updated_at) VALUES ('msg_test', 'msg_test', 'main',"
            " 'main', 'task', 's', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, started_at)"
            " VALUES ('run_test', 'msg_test', 'main', 'job', ?)",
            (now,),
        )

    def test_nudge_event_queues_one_steering_message(self) -> None:
        nudge = read_nudge.ReadNudge()
        pending: dict[str, bool] = {}
        nudge.observe_start(start("a", "sed -n 1p f.py"), {}, pending)
        nudge.observe_complete(complete("a"), {}, pending)
        nudge.observe_start(start("b", "grep -n x f.py"), {}, pending)
        event = runner._read_nudge_event(
            nudge,
            complete("b"),
            {},
            pending,
            db_path=self.settings.db_path,
            run_id="run_test",
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["type"], "session.warning")
        self.assertEqual(event["data"]["message"], read_nudge.NUDGE)
        self.assertEqual(event["data"]["read_nudge"]["hints"], 1)
        row = self.conn.execute(
            "SELECT actor, text, state FROM steering WHERE run_id = 'run_test'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["actor"], "read_nudge")
        self.assertEqual(row["text"], read_nudge.NUDGE)
        self.assertEqual(row["state"], "pending")


if __name__ == "__main__":
    unittest.main()
