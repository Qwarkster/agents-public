"""Default-off router flag for the split panel static assets (Track 4).

``AGENTS_PANEL_STATIC_V2`` selects which panel shell the web process serves:

* unset/``off`` (default): the single-file ``static/index.html`` legacy shell
  is served and the split assets are not routed.
* ``on``: the split shell ``static/panel/index.html`` and its CSS/JS assets
  under ``static/panel/`` are served.

This router is the only place the flag is read. It adds no ``org.json`` key and
does not delete the legacy ``static/index.html``: retirement stays with ops
Track 4 D2 once this flag has been on for a week with the differential green
and shadow done. The legacy ``/static/index.html`` raw-asset route is served
only in the off/rollback branch; with the flag ``on`` (live since
2026-12-25T13:04:03Z) it returns 404, while legacy shadow/drift tooling still
reads the file on disk until retirement.
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path

ENV_FLAG = "AGENTS_PANEL_STATIC_V2"
MODE_OFF = "off"
MODE_ON = "on"

STATIC_DIR = Path(__file__).with_name("static")
PANEL_DIR = STATIC_DIR / "panel"
SHELL_NAME = "index.html"
ASSETS = (
    "panel.css",
    "panel-core.js",
    "panel-dock.js",
    "panel-queue.js",
    "panel-history.js",
    "panel-views.js",
    "panel-send-project.js",
    "panel-notes-mobile.js",
    "panel-routines.js",
    "panel-links.js",
)

_OFF_VALUES = frozenset({"", "off", "false", "0", "no", "legacy", "old"})
_ON_VALUES = frozenset({"on", "true", "1", "yes", "enforce", "split", "new"})


def flag_mode(env: dict | None = None) -> str:
    """Normalized router mode; unknown or unset values default to off."""
    source = os.environ if env is None else env
    raw = str(source.get(ENV_FLAG) or "").strip().lower()
    if raw in _ON_VALUES:
        return MODE_ON
    if raw in _OFF_VALUES:
        return MODE_OFF
    return MODE_OFF


def uses_split_assets(env: dict | None = None) -> bool:
    """True when the split panel shell and assets should be served."""
    return flag_mode(env) == MODE_ON


def legacy_reachable(env: dict | None = None) -> bool:
    """The legacy index is routed only through the flag's legacy branch."""
    return flag_mode(env) == MODE_OFF


def asset_path(name: str) -> Path | None:
    """Resolve one whitelisted split asset; never escapes the panel directory."""
    if name not in ASSETS:
        return None
    root = PANEL_DIR.resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        return None
    return path


def asset_names() -> tuple[str, ...]:
    return ASSETS


def content_type(name: str) -> str:
    """MIME type for a split asset, with a charset for text assets."""
    if name not in ASSETS:
        return "application/octet-stream"
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
        return f"{mime}; charset=utf-8"
    return mime


def shell_html(build_stamp: str = "") -> str:
    """Split panel shell with the same build stamp meta the legacy shell gets."""
    text = (PANEL_DIR / SHELL_NAME).read_text(encoding="utf-8")
    if 'name="agents-build"' in text or not build_stamp:
        return text
    stamp = str(build_stamp).replace('"', "").replace("<", "").replace(">", "")
    meta = f'  <meta name="agents-build" content="{stamp}">\n'
    return text.replace("</head>", meta + "</head>", 1) if "</head>" in text else text
