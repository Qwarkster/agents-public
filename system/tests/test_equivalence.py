"""Patch-id equivalence: a PR that replays base history is not ready.

Regression: UpstreamApp#140 duplicated #139's cherry-pick and was merged while a
close-as-redundant task was still queued. These tests build the two histories
locally so the detection does not depend on ``gh`` or the network.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import equivalence


class EquivalenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "test")
        self._write("file.txt", "base\n")
        self._git("add", "file.txt")
        self._git("commit", "-qm", "base")
        self.base_sha = self._sha()

        # The "already merged" change on main, then a PR branch cut from the
        # pre-change base that cherry-picks it: same patch, different commit.
        self._write("file.txt", "merged change\n")
        self._git("commit", "-qam", "merged change")
        self.merged_sha = self._sha()
        self._git("checkout", "-q", self.base_sha, "--detach")
        self._git("checkout", "-q", "-b", "duplicate")
        self._git("cherry-pick", self.merged_sha)
        # Amending only changes the commit metadata; patch-id (diff-only) is
        # unchanged, which is exactly the duplicate-commit case we detect.
        self._git("commit", "--amend", "-qm", "duplicate cherry-pick")
        self.duplicate_sha = self._sha()
        self._git("checkout", "-q", "main")
        self._git("checkout", "-q", "-b", "fresh")
        self._write("file.txt", "genuinely new\n")
        self._git("commit", "-qam", "new content")
        self.fresh_sha = self._sha()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if completed.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {completed.stderr}")
        return completed.stdout

    def _sha(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def _write(self, name: str, text: str) -> None:
        (self.repo / name).write_text(text)

    def _state(self, **kwargs):
        return equivalence.state_for_pr(self.repo, **kwargs)

    def test_duplicate_cherry_pick_is_equivalent_of_merged_commit(self) -> None:
        state, shas = self._state(base_refs=["main"], head_refs=["duplicate"])
        self.assertEqual(state, equivalence.STATE_EQUIVALENT)
        self.assertEqual(shas, [self.merged_sha])

    def test_genuinely_new_commit_is_not_equivalent(self) -> None:
        state, shas = self._state(base_refs=["main"], head_refs=["fresh"])
        self.assertEqual(state, equivalence.STATE_NEW)
        self.assertEqual(shas, [])

    def test_empty_diff_is_not_equivalent(self) -> None:
        state, shas = self._state(base_refs=["main"], head_refs=["main"])
        self.assertEqual(state, equivalence.STATE_NEW)
        self.assertEqual(shas, [])

    def test_missing_base_or_non_git_degrades_to_unknown(self) -> None:
        state, shas = self._state(base_refs=["does-not-exist"], head_refs=["duplicate"])
        self.assertEqual((state, shas), (equivalence.STATE_UNKNOWN, []))
        with tempfile.TemporaryDirectory() as plain:
            state, shas = equivalence.state_for_pr(
                Path(plain), base_refs=["main"], head_refs=["main"]
            )
        self.assertEqual((state, shas), (equivalence.STATE_UNKNOWN, []))

    def test_non_utf8_history_does_not_raise(self) -> None:
        # A base commit touching a non-UTF-8 blob must not crash patch-id
        # comparison (creators has binary/legacy-encoded outputs in history).
        self._git("checkout", "-q", "main")
        self._git("checkout", "-q", "-b", "binary-base")
        (self.repo / "legacy.bin").write_bytes(b"\xff\xfe\xfd\x80")
        self._git("add", "legacy.bin")
        self._git("commit", "-qm", "add non-utf8 blob")
        binary_base = self._sha()
        self._git("checkout", "-q", "-b", "on-binary-base")
        self._write("file.txt", "changed after binary base\n")
        self._git("commit", "-qam", "change after binary base")
        state, shas = equivalence.state_for_pr(
            self.repo, base_refs=[binary_base], head_refs=["on-binary-base"]
        )
        self.assertEqual((state, shas), (equivalence.STATE_NEW, []))



if __name__ == "__main__":
    unittest.main()
