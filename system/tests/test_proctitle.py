"""Process names for Copilot CLI children (Agent <name>, not MainThread).

Run with:  python3 -m unittest system.tests.test_proctitle -v
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import proctitle  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

_HELPER_SOURCE = """
typedef unsigned long size_t;
typedef long ssize_t;
typedef unsigned long pthread_t;
extern pthread_t pthread_self(void);
extern int pthread_setname_np(pthread_t, const char *);
extern int open(const char *, int, ...);
extern ssize_t read(int, void *, size_t);
extern long write(int, const void *, size_t);
extern int close(int);
int main(void) {
    char buf[64];
    ssize_t n;
    int fd;
    pthread_setname_np(pthread_self(), "MainThread");
    fd = open("/proc/self/comm", 0);
    if (fd < 0) return 1;
    n = read(fd, buf, sizeof(buf));
    close(fd);
    if (n <= 0) return 1;
    return write(1, buf, (size_t)n) < 0;
}
"""


class ProcessTitleTests(unittest.TestCase):
    def test_comm_title_matches_linux_limit(self) -> None:
        self.assertEqual(proctitle.comm_title("ops"), "Agent ops")
        self.assertEqual(proctitle.comm_title("implementer"), "Agent implement")
        for name in ("main", "implementer", "researcher", "resources"):
            self.assertLessEqual(len(proctitle.comm_title(name).encode()), 15)

    def test_apply_prepends_and_dedupes_preload(self) -> None:
        with mock.patch.object(proctitle, "shim_path", return_value=Path("/opt/shim.so")):
            env = {"LD_PRELOAD": "/opt/other.so"}
            proctitle.apply(Settings(home=Path("/tmp"), file_env={}, env={}), env)
            self.assertEqual(env["LD_PRELOAD"], "/opt/shim.so:/opt/other.so")
            proctitle.apply(Settings(home=Path("/tmp"), file_env={}, env={}), env)
            self.assertEqual(env["LD_PRELOAD"], "/opt/shim.so:/opt/other.so")
            bare: dict[str, str] = {}
            proctitle.apply(Settings(home=Path("/tmp"), file_env={}, env={}), bare)
            self.assertEqual(bare["LD_PRELOAD"], "/opt/shim.so")

    def test_apply_is_noop_without_shim(self) -> None:
        with mock.patch.object(proctitle, "shim_path", return_value=None):
            env = {"LD_PRELOAD": "/opt/other.so"}
            proctitle.apply(Settings(home=Path("/tmp"), file_env={}, env={}), env)
            self.assertEqual(env, {"LD_PRELOAD": "/opt/other.so"})

    def test_shim_renames_copilot_process_only(self) -> None:
        compiler = proctitle._compiler()
        if compiler is None:
            self.skipTest("no C compiler available")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(home=root, file_env={}, env={})
            shim = proctitle.shim_path(settings)
            self.assertIsNotNone(shim)
            self.assertTrue(shim.is_file())
            self.assertEqual(shim, proctitle.shim_path(settings))
            helper = root / "helper.c"
            helper.write_text(_HELPER_SOURCE, encoding="utf-8")
            binaries = {}
            for name in ("copilot", "other"):
                target = root / name
                completed = subprocess.run(
                    [*compiler, "-O2", "-o", str(target), str(helper), "-pthread"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                binaries[name] = target
            env = dict(os.environ)
            env["LD_PRELOAD"] = str(shim)
            env["AGENTS_AGENT"] = "implementer"
            renamed = subprocess.run(
                [str(binaries["copilot"])], capture_output=True, text=True, timeout=10, env=env
            )
            self.assertEqual(renamed.returncode, 0, renamed.stderr)
            self.assertEqual(renamed.stdout.strip(), "Agent implement")
            unrelated = subprocess.run(
                [str(binaries["other"])], capture_output=True, text=True, timeout=10, env=env
            )
            self.assertEqual(unrelated.returncode, 0, unrelated.stderr)
            self.assertEqual(unrelated.stdout.strip(), "MainThread")
            env.pop("AGENTS_AGENT")
            unnamed = subprocess.run(
                [str(binaries["copilot"])], capture_output=True, text=True, timeout=10, env=env
            )
            self.assertEqual(unnamed.returncode, 0, unnamed.stderr)
            self.assertEqual(unnamed.stdout.strip(), "MainThread")

    @unittest.skipUnless(shutil.which("cc") or shutil.which("gcc"), "no C compiler available")
    def test_shim_builds_into_runtime_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={}, env={})
            shim = proctitle.shim_path(settings)
            self.assertIsNotNone(shim)
            self.assertEqual(shim.parent, Path(tmp) / "runtime" / "cache")


if __name__ == "__main__":
    unittest.main()
