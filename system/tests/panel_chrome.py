"""One place for the headless Chrome invocation used by the panel checks.

office-host (the office host) runs Chrome 144, where the default multi-process
zygote/broker startup deadlocks: ``chrome --headless --dump-dom about:blank``
never writes a DOM and never exits. It also ignores SIGTERM, and its
``chrome_crashpad_handler`` children keep an inherited stdout pipe open, so a
plain ``timeout 20 chrome ... | cat`` hangs forever even after the timeout.

``--single-process`` starts the whole browser in one process and returns in
well under a second; ``--no-zygote`` and ``--disable-crash-reporter`` remove
the remaining child processes so nothing can outlive the run.

Every panel harness goes through :func:`run` so one edit carries the working
flag set, and teardown kills the whole process group rather than just the
direct child.

Verified on office-host (Chrome 144.0.7559.96):

    google-chrome --headless --no-sandbox --disable-gpu --single-process \
        --no-zygote --disable-crash-reporter \
        --user-data-dir=$(mktemp -d) --dump-dom about:blank
"""

import os
import shutil
import signal
import subprocess
import tempfile

#: Flags that make headless Chrome start at all on office-host, plus hygiene that
#: keeps a first run from stalling on profile creation.
REQUIRED_FLAGS = (
    "--single-process",
    "--no-zygote",
    "--disable-crash-reporter",
    "--no-first-run",
)


def chrome_flags(extra=()):
    """Base flags plus ``extra``, with one temp profile per invocation.

    The caller owns the returned profile directory via :func:`cleanup_profile`.
    """
    return list(REQUIRED_FLAGS) + list(extra)


def find_chromium():
    """First usable chromium binary, honouring ``PANEL_CHROMIUM``."""
    env = os.environ.get("PANEL_CHROMIUM")
    if env and os.path.exists(env):
        return env
    import glob
    for root in ("~/.cache/ms-playwright", "~/.cache/puppeteer"):
        for name in ("headless_shell", "chrome", "chromium",
                     "chrome-headless-shell"):
            hits = sorted(glob.glob(os.path.join(os.path.expanduser(root), "**",
                                                 name), recursive=True))
            if hits:
                return hits[-1]
    for name in ("chromium", "chromium-browser", "google-chrome"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


class Result:
    """Small stand-in for :class:`subprocess.CompletedProcess`."""

    def __init__(self, args, returncode, stdout, stderr):
        self.args = args
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def run(browser, args, timeout=120):
    """Run one headless Chrome command and never leave a process behind.

    ``args`` are the command-specific flags (``--dump-dom``, ``--screenshot=…``,
    ``--window-size=…``).  A fresh ``--user-data-dir`` is added unless the caller
    supplied one, and the whole process group is SIGKILLed on timeout and after
    the run, which is what actually stops Chrome 144 on office-host.
    """
    args = list(args)
    profile = None
    if not any(a.startswith("--user-data-dir") for a in args):
        profile = tempfile.mkdtemp(prefix="panel-chrome-")
        args.append("--user-data-dir=" + profile)
    cmd = [browser] + chrome_flags() + args
    # A set DISPLAY makes --single-process headless Chrome hang on the
    # Playwright 131 headless_shell (the home host exports DISPLAY=:0), so
    # run headless children without it.
    env = dict(os.environ)
    env.pop("DISPLAY", None)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            start_new_session=True, env=env)
    try:
        out, err = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        out, err = proc.communicate()
        rc = -signal.SIGKILL
        err = (err or "") + "\n[panel_chrome] killed after %ss" % timeout
    finally:
        _kill_group(proc)
        if profile:
            shutil.rmtree(profile, ignore_errors=True)
    return Result(cmd, rc, out or "", err or "")


def _kill_group(proc):
    """SIGKILL the process group led by ``proc`` (never just the child)."""
    if proc.poll() is not None and proc.returncode is not None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
