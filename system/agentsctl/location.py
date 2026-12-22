"""Where this org runs.

One org can be installed on several hosts (``home``, ``office``, ...). Each host
gets its own ``copilot.env`` — provider key, mailbox, recipients — but the
committed ``org.json`` is shared. Location is therefore *host-local*: it comes
from the environment, never from the committed config.

The location is used for three things:

* identity in prompts, so an agent knows which site it is acting for;
* email, so mail between sites is addressed and routed explicitly;
* reporting, so a human reading mail from either site knows where it came from.
"""

from __future__ import annotations

import re
import socket
from dataclasses import dataclass
from email.utils import parseaddr

from .config import Settings

DEFAULT_LOCATION = "home"
LOCATION_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class LocationError(ValueError):
    """Raised when a configured location name is unusable."""


def normalize(raw: str | None) -> str:
    """Lower-case and validate a location name; empty means the default."""
    value = (raw or "").strip().lower()
    if not value:
        return DEFAULT_LOCATION
    if not LOCATION_RE.match(value):
        raise LocationError(
            f"invalid location {raw!r}: use 1-32 chars of a-z, 0-9, '-' or '_'"
        )
    return value


@dataclass(frozen=True)
class Location:
    name: str
    hostname: str
    # Other sites this org talks to, as ``name -> email address``.
    peers: dict[str, str]

    @property
    def tag(self) -> str:
        """Short marker for subjects and reports, e.g. ``[home]``."""
        return f"[{self.name}]"

    def address(self, settings: Settings) -> str | None:
        """This site's own mailbox, if configured."""
        return (settings.get("AGENTS_EMAIL_FROM") or settings.get("AGENTS_SMTP_USER") or "").strip() or None

    def peer_address(self, name: str) -> str | None:
        return self.peers.get(normalize(name))

    def describe(self) -> dict:
        return {
            "location": self.name,
            "hostname": self.hostname,
            "peers": dict(sorted(self.peers.items())),
        }


def _parse_peers(raw: str | None) -> dict[str, str]:
    peers: dict[str, str] = {}
    for item in (raw or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        name, _, raw_address = entry.partition("=")
        name = normalize(name)
        # Intake lower-cases every sender before matching, so peers must be
        # stored the same way or a mixed-case peer address never matches.
        address = parseaddr(raw_address.strip())[1].strip().lower()
        if not address or "@" not in address:
            raise LocationError(
                f"invalid AGENTS_LOCATION_PEERS entry {entry!r}: expected name=address@example.com"
            )
        if name in peers and peers[name] != address:
            raise LocationError(
                f"duplicate AGENTS_LOCATION_PEERS entry for {name!r}: "
                f"{peers[name]} and {address}"
            )
        peers[name] = address
    return peers


def load(settings: Settings) -> Location:
    """Resolve this host's location from the environment."""
    name = normalize(settings.get("AGENTS_LOCATION"))
    peers = _parse_peers(settings.get("AGENTS_LOCATION_PEERS"))
    peers.pop(name, None)
    return Location(name=name, hostname=socket.gethostname(), peers=peers)


def describe(settings: Settings) -> dict:
    """Non-secret view for CLI/doctor output."""
    try:
        location = load(settings)
    except LocationError as exc:
        return {"configured": False, "error": str(exc)}
    return {"configured": True, **location.describe(), "address": location.address(settings)}
