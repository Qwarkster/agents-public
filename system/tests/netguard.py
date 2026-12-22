"""Test-environment policy for the agentsctl suite.

The default run is offline, bounded and completes in minutes:

* a non-loopback socket raises immediately instead of waiting on DNS/SMTP
  timeouts, so a network regression fails fast rather than holding a worker
  slot; and
* tests that genuinely need the network are skipped unless
  ``AGENTS_NETWORK_TESTS=1`` is set; and
* throwaway test databases run with ``synchronous=OFF``. Each schema statement
  otherwise fsyncs in autocommit, which costs seconds per test on a busy host
  and turns a 5-minute suite into 40+ minutes. The databases are temporary and
  never survive the test, so durability is irrelevant here; production
  ``db.connect`` is untouched.

Loopback stays open: web/HTTP tests run a local server on 127.0.0.1 and are
offline by construction.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import sqlite3
import unittest

NETWORK_TESTS_ENABLED = bool(os.environ.get("AGENTS_NETWORK_TESTS"))

# Upper bound for any connection a test may open. The production SMTP/IMAP
# clients use the same value so no single test can block for longer than this.
NETWORK_TIMEOUT = 10.0

network_tests = unittest.skipUnless(
    NETWORK_TESTS_ENABLED, "network tests disabled (set AGENTS_NETWORK_TESTS=1)"
)

_DISABLED = "network access is disabled in the default test run (set AGENTS_NETWORK_TESTS=1)"


def _host(address: object) -> str | None:
    if isinstance(address, tuple) and address:
        host = address[0]
        if isinstance(host, bytes):
            return host.decode("ascii", "ignore")
        return host if isinstance(host, str) else None
    return None


def _is_loopback(address: object) -> bool:
    host = _host(address)
    if host is None:
        return False
    if host in {"", "localhost"} or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _install_fast_sqlite() -> None:
    """Drop fsync on throwaway test databases (see module docstring)."""
    if getattr(sqlite3.connect, "_agents_fast_sqlite", False):
        return
    original_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        try:
            conn.execute("PRAGMA synchronous=OFF")
        except sqlite3.Error:
            pass
        return conn

    connect._agents_fast_sqlite = True  # type: ignore[attr-defined]
    sqlite3.connect = connect  # type: ignore[assignment]


def install() -> None:
    """Bound connection timeouts, forbid non-loopback sockets, speed up test DBs."""
    socket.setdefaulttimeout(NETWORK_TIMEOUT)
    _install_fast_sqlite()
    if NETWORK_TESTS_ENABLED or getattr(socket.socket.connect, "_agents_netguard", False):
        return
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guarded_connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(address):
            raise OSError(_DISABLED)
        return original_connect(self, address)

    def guarded_connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(address):
            return int(getattr(socket, "EACCES", 13))
        return original_connect_ex(self, address)

    guarded_connect._agents_netguard = True  # type: ignore[attr-defined]
    guarded_connect_ex._agents_netguard = True  # type: ignore[attr-defined]
    socket.socket.connect = guarded_connect  # type: ignore[assignment]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[assignment]
