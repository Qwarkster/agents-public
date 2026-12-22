"""SI-035: bounded `agentsctl ctx digest|tail` and the worker isolation contract.

The 5,000-line log is generated in the test rather than checked in: at ~14 bytes
per line it is 70 KB, inside the 60-150 KB acceptance range, and the test owns
the exact content without a 70 KB fixture in the tree.

Run with:
    python3 -m unittest system.tests.test_ctx -v
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import ctx, handoff_caps  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402


def log_lines(count: int = 5000) -> list[str]:
    return [f"test_{index:05d} ok" for index in range(count)]


class TmpFileCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_log(self) -> Path:
        return self.write("test.log", "\n".join(log_lines()) + "\n")


class DigestTests(TmpFileCase):
    def test_5000_line_log_becomes_a_capped_digest(self) -> None:
        path = self.write_log()
        self.assertGreaterEqual(path.stat().st_size, 60_000)
        self.assertLessEqual(path.stat().st_size, 150_000)

        snippet = ctx.digest(path)

        raw = snippet.text.encode("utf-8")
        self.assertLessEqual(len(raw), ctx.DIGEST_MAX_BYTES)
        self.assertLessEqual(len(snippet.text.splitlines()), ctx.DIGEST_MAX_LINES)
        self.assertLessEqual(len(raw), 2048)  # the row's <=2 KB acceptance
        self.assertEqual(snippet.lines, 5000)
        self.assertIn(str(path), snippet.text)
        self.assertIn("test_00000 ok", snippet.text)  # head kept
        self.assertIn("test_04999 ok", snippet.text)  # tail kept
        self.assertIn("[elided", snippet.text)
        self.assertRegex(snippet.text, r"\(lines \d+-\d+\)")
        self.assertEqual(snippet.kept_lines + snippet.elided_lines, 5000)
        self.assertGreater(snippet.elided_bytes, 60_000)

    def test_default_digest_fits_the_si044_summary_cap(self) -> None:
        snippet = ctx.digest(self.write_log())
        self.assertLessEqual(len(snippet.text), handoff_caps.SUMMARY_LIMIT)
        result = AgentResult(summary=snippet.text, artifacts=[
            {"type": "file", "url": str(self.root / "test.log"), "description": "evidence"}
        ])
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(handoff_caps.cap_result(result, out), [])
        self.assertEqual(result.summary, snippet.text)
        self.assertEqual(len(result.artifacts), 1)

    def test_byte_cap_is_honoured_for_multibyte_content(self) -> None:
        path = self.write("unicode.log", ("é" * 40 + "\n") * 500)
        snippet = ctx.digest(path, max_bytes=600)
        self.assertLessEqual(len(snippet.text.encode("utf-8")), 600)
        self.assertGreater(snippet.elided_lines, 0)

    def test_line_cap_is_honoured(self) -> None:
        snippet = ctx.digest(self.write_log(), max_lines=12)
        self.assertLessEqual(len(snippet.text.splitlines()), 12)
        self.assertIn("[elided", snippet.text)

    def test_small_file_is_returned_whole_without_a_marker(self) -> None:
        path = self.write("small.txt", "alpha\nbeta\ngamma\n")
        snippet = ctx.digest(path)
        self.assertIn("alpha", snippet.text)
        self.assertIn("gamma", snippet.text)
        self.assertNotIn("[elided", snippet.text)
        self.assertEqual(snippet.elided_lines, 0)
        self.assertEqual(snippet.elided_bytes, 0)

    def test_empty_file_is_not_an_error(self) -> None:
        snippet = ctx.digest(self.write("empty.txt", ""))
        self.assertEqual(snippet.lines, 0)
        self.assertIn("0 lines", snippet.text)

    def test_single_line_larger_than_the_cap_keeps_an_anchored_fragment(self) -> None:
        path = self.write("one-line.log", "x" * 200_000)
        snippet = ctx.digest(path)
        self.assertLessEqual(len(snippet.text.encode("utf-8")), ctx.DIGEST_MAX_BYTES)
        self.assertIn("[partial line(s):", snippet.text)
        self.assertIn(str(path), snippet.text)
        self.assertGreater(snippet.elided_bytes, 190_000)

    def test_binary_file_returns_metadata_not_bytes(self) -> None:
        path = self.root / "blob.bin"
        path.write_bytes(b"\x00\x01\x02payload" * 5000)
        snippet = ctx.digest(path)
        self.assertTrue(snippet.binary)
        self.assertIn("binary", snippet.text)
        self.assertLessEqual(len(snippet.text.encode("utf-8")), ctx.DIGEST_MAX_BYTES)
        self.assertNotIn("payload", snippet.text)

    def test_json_output_parses_and_matches_the_metadata(self) -> None:
        path = self.write_log()
        snippet = ctx.digest(path)
        payload = json.loads(snippet.to_json())
        self.assertEqual(payload["path"], str(path))
        self.assertEqual(payload["text"], snippet.text)
        self.assertEqual(payload["lines"], 5000)
        self.assertEqual(payload["kept_lines"], snippet.kept_lines)

    def test_missing_and_directory_paths_raise(self) -> None:
        with self.assertRaises(FileNotFoundError):
            ctx.digest(self.root / "absent.log")
        with self.assertRaises(IsADirectoryError):
            ctx.digest(self.root)


class TailTests(TmpFileCase):
    def test_tail_returns_exactly_the_last_lines(self) -> None:
        path = self.write_log()
        snippet = ctx.tail(path, lines=10)
        rows = snippet.text.splitlines()
        self.assertEqual(rows[-10:], log_lines()[-10:])
        self.assertIn("lines 4991-5000 of 5000", rows[0])
        self.assertLessEqual(len(snippet.text.encode("utf-8")), ctx.TAIL_DEFAULT_BYTES)

    def test_tail_honours_the_byte_cap(self) -> None:
        path = self.write_log()
        snippet = ctx.tail(path, lines=200, max_bytes=500)
        self.assertLessEqual(len(snippet.text.encode("utf-8")), 500)
        self.assertIn("test_04999 ok", snippet.text)
        self.assertEqual(snippet.kept_lines + snippet.elided_lines, 5000)

    def test_tail_of_a_single_huge_line_keeps_the_end(self) -> None:
        path = self.write("one-line.log", "a" * 100_000 + "FAILED at the end\n")
        snippet = ctx.tail(path, max_bytes=400)
        self.assertLessEqual(len(snippet.text.encode("utf-8")), 400)
        self.assertIn("FAILED at the end", snippet.text)
        self.assertIn("truncated", snippet.text)

    def test_tail_missing_file_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            ctx.tail(self.root / "absent.log")

    def test_tail_empty_file_is_not_an_error(self) -> None:
        snippet = ctx.tail(self.write("empty.txt", ""))
        self.assertIn("lines 0-0 of 0", snippet.text)

    def test_tail_binary_file_returns_metadata(self) -> None:
        path = self.root / "blob.bin"
        path.write_bytes(b"\x00" * 4096)
        snippet = ctx.tail(path)
        self.assertTrue(snippet.binary)
        self.assertIn("binary", snippet.text)


class CtxCommandTests(TmpFileCase):
    def args(self, **overrides) -> argparse.Namespace:
        payload = {
            "ctx_command": "digest",
            "path": str(self.write_log()),
            "max_bytes": ctx.DIGEST_MAX_BYTES,
            "max_lines": ctx.DIGEST_MAX_LINES,
            "json": False,
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def run_cmd(self, args: argparse.Namespace) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", new=out), mock.patch("sys.stderr", new=err):
            code = cli_cmd(args)
        return code, out.getvalue(), err.getvalue()

    def test_digest_prints_a_bounded_excerpt(self) -> None:
        code, out, err = self.run_cmd(self.args())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertLessEqual(len(out.encode("utf-8")), ctx.DIGEST_MAX_BYTES)

    def test_json_flag_prints_a_document(self) -> None:
        code, out, _ = self.run_cmd(self.args(json=True))
        self.assertEqual(code, 0)
        self.assertIn("kept_lines", json.loads(out))

    def test_tail_subcommand(self) -> None:
        code, out, _ = self.run_cmd(
            self.args(ctx_command="tail", lines=5, max_bytes=ctx.TAIL_DEFAULT_BYTES)
        )
        self.assertEqual(code, 0)
        self.assertIn("test_04999 ok", out)

    def test_missing_path_is_one_stderr_line_and_exit_one(self) -> None:
        for command in ("digest", "tail"):
            code, out, err = self.run_cmd(
                self.args(ctx_command=command, path=str(self.root / "absent.log"))
            )
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertEqual(
                err.strip().splitlines(),
                [f"error: no such file: {self.root / 'absent.log'}"],
            )

    def test_directory_path_is_one_stderr_line_and_exit_one(self) -> None:
        code, _, err = self.run_cmd(self.args(path=str(self.root)))
        self.assertEqual(code, 1)
        self.assertIn("not a regular file", err)


def cli_cmd(args: argparse.Namespace) -> int:
    from agentsctl import cli

    return cli.cmd_ctx(args)


class IsolationContractTests(unittest.TestCase):
    """The prompt states the rule and points at the two verbs."""

    def build(self) -> tuple[str, dict]:
        from system.agentsctl import prompts
        from system.agentsctl.config import AgentConfig, Org

        home = Path(tempfile.mkdtemp(prefix="si-035-prompt-"))
        agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        org = Org(
            agents={"ops": agent},
            projects={},
            schedules=[],
            defaults={},
            source=home / "org.json",
        )
        message = {
            "id": "msg_si035",
            "root_id": "root_si035",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do the task",
            "body": "Do it.",
            "refs_json": "{}",
        }
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=agent,
            project=None,
            message=message,
            org=org,
            home=home,
            result_path=home / "runtime" / "out" / "run_x" / "result.json",
            cwd=home,
            meta=meta,
        )
        return prompt, meta

    def test_prompt_states_the_isolation_rule_and_both_verbs(self) -> None:
        prompt, _ = self.build()
        self.assertIn("# Context isolation", prompt)
        self.assertIn("agentsctl ctx digest --path", prompt)
        self.assertIn("agentsctl ctx tail --path", prompt)
        self.assertIn("Raw tool output never re-enters a parent's context", prompt)
        self.assertIn("never an inlined log", prompt)
        self.assertIn("at most 30 lines", prompt)

    def test_the_rule_is_in_the_cacheable_prefix(self) -> None:
        from system.agentsctl import prompts

        prompt, _ = self.build()
        prefix = prompts.split_cache_breakpoint(prompt)[0]
        self.assertIn("# Context isolation", prefix)


if __name__ == "__main__":
    unittest.main()
