"""Non-loopback peers for tests that assert the panel-token boundary.

Test servers bind to ``127.0.0.1``, but since #886 the panel token is a LAN
boundary only: loopback peers are exempt by design. A test that asserts the
token gate therefore has to present a non-loopback peer, which this mixin
does after the socket is accepted.
"""

from __future__ import annotations

LAN_PEER = "192.168.1.20"


class LanPeer:
    """Make the request handler see a non-loopback (LAN) peer."""

    peer = LAN_PEER

    def setup(self) -> None:
        super().setup()
        self.client_address = (self.peer, 54321)
