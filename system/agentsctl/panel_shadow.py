"""Host-day canary for the split panel static-v2 router (Track 4).

``AGENTS_PANEL_STATIC_V2`` has no shadow mode of its own: the flag stays off
and ``web.py`` serves the legacy ``static/index.html`` shell. This zero-LLM
job dual-computes the response the split shell and assets under
``static/panel/`` would serve, compares it with the legacy response, and
appends one keys-and-hashes-only comparison row to
``runtime/usage/shadow/panel_static_v2.jsonl``.

The comparison checks the response contract rather than byte equality: the
split shell head, body, CSS asset and concatenated JS assets must reassemble to
the legacy shell, every whitelisted asset must resolve with its content type,
and the build stamp must match. ``matched`` is true when every check passes and
no route-contract difference exists. Nothing here changes the router flag or
the response served to a browser; differences are recorded for the Track 4
switch decision.

The job is run by the ``sched_panel_static_shadow`` schedule (``every: 15m``,
home only) and audited as ``panel.shadow``.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import db, panel_router, shadow

JOB_NAME = "panel-static-shadow"
STAGE = shadow.STAGE_PANEL_STATIC_V2
CHECK_NAME = "panel_static_v2"
LIST_CAP = 8

_BUILD_META_RE = re.compile(r'  <meta name="agents-build" content="[^"]*">\n?')
_STYLE_RE = re.compile(r"<style>\n?(.*?)</style>", re.S)
_SCRIPT_RE = re.compile(r"<script>\n?(.*?)</script>", re.S)
_LINK_RE = re.compile(r'<link rel="stylesheet" href="([^"]+)">')
_SCRIPT_SRC_RE = re.compile(r'<script src="([^"]+)"\s*></script>')
_CSS_NAME = "panel.css"
_STATIC_PREFIX = "/static/panel/"
_HTML_TYPE = "text/html; charset=utf-8"
_MISSING = "\x00missing"


def _sha256(value) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def _strip_build(text: str) -> str:
    return _BUILD_META_RE.sub("", text)


def _build_stamp_value(text: str) -> str:
    match = re.search(r'<meta name="agents-build" content="([^"]*)">', text)
    return match.group(1) if match else ""


def _asset_text(assets: dict[str, bytes], name: str) -> str:
    data = assets.get(name)
    if data is None:
        return _MISSING
    return data.decode("utf-8", errors="replace")


def _legacy_parts(text: str) -> tuple[str, str, str, str]:
    """Split the legacy shell into the pieces the split panel replaces."""
    style = _STYLE_RE.search(text)
    script = _SCRIPT_RE.search(text)
    head_end = text.find("</head>")
    style_start = text.find("<style>")
    script_start = text.find("<script>", head_end) if head_end >= 0 else -1
    head = text[:style_start] if style_start >= 0 else ""
    body = (
        text[head_end + len("</head>"):script_start]
        if head_end >= 0 and script_start >= 0
        else ""
    )
    return (
        head.strip("\n"),
        body.strip("\n"),
        style.group(1).strip("\n") if style else "",
        script.group(1).strip("\n") if script else "",
    )


def _shell_parts(text: str) -> tuple[str, str, list[str], str]:
    """Split the split shell into head, body, referenced scripts and link."""
    link = _LINK_RE.search(text)
    link_href = link.group(1) if link else ""
    link_start = link.start() if link else text.find("<link")
    head_end = text.find("</head>")
    script_start = text.find("<script src=", head_end) if head_end >= 0 else -1
    head = text[:link_start] if link_start >= 0 else ""
    body = (
        text[head_end + len("</head>"):script_start]
        if head_end >= 0 and script_start >= 0
        else ""
    )
    srcs = _SCRIPT_SRC_RE.findall(text)
    return head.strip("\n"), body.strip("\n"), srcs, link_href


def _route(path: str, status: int, content_type: str, body: bytes = b"") -> dict:
    return {
        "path": path,
        "status": status,
        "content_type": content_type,
        "bytes": len(body),
        "sha256": _sha256(body) if body else "",
    }


def _routes(
    legacy_html: str,
    shell_html: str,
    raw_legacy: bytes,
    assets: dict[str, bytes],
) -> tuple[list[dict], list[str]]:
    """Compare the responses v1 and v2 would give for the panel routes."""
    v1: list[dict] = []
    v2: list[dict] = []
    differences: list[str] = []
    routes: list[tuple[str, str, str, dict, dict]] = []

    legacy_bytes = legacy_html.encode("utf-8")
    shell_bytes = shell_html.encode("utf-8")
    for path in ("/", "/index.html"):
        v1.append(_route(path, 200, _HTML_TYPE, legacy_bytes))
        v2.append(_route(path, 200, _HTML_TYPE, shell_bytes))
        routes.append((path, "html", "", {}, {}))
    v1.append(_route("/static/index.html", 200, _HTML_TYPE, raw_legacy))
    v2.append(_route("/static/index.html", 404, "application/json"))
    routes.append(("/static/index.html", "legacy_only", "", {}, {}))

    for name in panel_router.asset_names():
        path = f"{_STATIC_PREFIX}{name}"
        data = assets.get(name)
        if data is None:
            v2.append(_route(path, 404, "application/json"))
            differences.append(f"asset_missing:{name}")
        else:
            v2.append(_route(path, 200, panel_router.content_type(name), data))
        v1.append(_route(path, 404, "application/json"))
        routes.append((path, "asset", name, {}, {}))

    for index, (path, kind, name, _a, _b) in enumerate(routes):
        one, two = v1[index], v2[index]
        if kind == "html":
            ok = (
                one["status"] == 200
                and two["status"] == 200
                and one["content_type"] == _HTML_TYPE
                and two["content_type"] == _HTML_TYPE
            )
        elif kind == "legacy_only":
            ok = one["status"] == 200 and two["status"] == 404
        else:
            ok = one["status"] == 404
            if two["status"] == 200:
                ok = ok and two["content_type"] == panel_router.content_type(name)
            else:
                ok = False
        if not ok:
            differences.append(f"route:{path}")
    return v1, v2, differences


def compare_responses(
    legacy_html: str,
    shell_html: str,
    assets: dict[str, bytes],
    *,
    raw_legacy: bytes | None = None,
    stamp: str = "",
) -> dict:
    """Build one keys-and-hashes-only comparison row for the two responses."""
    if raw_legacy is None:
        raw_legacy = legacy_html.encode("utf-8")
    differences: list[str] = []
    legacy_clean = _strip_build(legacy_html)
    shell_clean = _strip_build(shell_html)
    legacy_head, legacy_body, legacy_style, legacy_script = _legacy_parts(legacy_clean)
    shell_head, shell_body, shell_srcs, shell_link = _shell_parts(shell_clean)

    if legacy_head != shell_head:
        differences.append("head")
    if legacy_body != shell_body:
        differences.append("body")
    if shell_link != f"{_STATIC_PREFIX}{_CSS_NAME}":
        differences.append("style_link")
    if legacy_style != _asset_text(assets, _CSS_NAME).strip("\n"):
        differences.append("style")
    js_names = [name for name in panel_router.asset_names() if name != _CSS_NAME]
    expected_srcs = [f"{_STATIC_PREFIX}{name}" for name in js_names]
    if shell_srcs != expected_srcs:
        differences.append("script_srcs")
    joined_js = "".join(_asset_text(assets, name) for name in js_names).strip("\n")
    if legacy_script != joined_js:
        differences.append("script")
    for name in panel_router.asset_names():
        if name not in assets:
            entry = f"asset_missing:{name}"
            if entry not in differences:
                differences.append(entry)

    legacy_stamp = _build_stamp_value(legacy_html)
    shell_stamp = _build_stamp_value(shell_html)
    if stamp:
        stamp_ok = legacy_stamp == stamp and shell_stamp == stamp
    else:
        stamp_ok = legacy_stamp == shell_stamp
    if not stamp_ok:
        differences.append("build_stamp")

    v1_routes, v2_routes, route_differences = _routes(
        legacy_html, shell_html, raw_legacy, assets
    )
    for entry in route_differences:
        if entry not in differences:
            differences.append(entry)

    asset_digest = _sha256(
        json.dumps(
            {name: _sha256(assets[name]) for name in sorted(assets)},
            sort_keys=True,
        )
    )
    assets_bytes = sum(len(data) for data in assets.values())
    return {
        "check": CHECK_NAME,
        "flag": panel_router.flag_mode(),
        "build_stamp": stamp or legacy_stamp,
        "matched": not differences,
        "differences": differences,
        "v1": {
            "sha256": _sha256(legacy_html),
            "bytes": len(legacy_html.encode("utf-8")),
            "raw_sha256": _sha256(raw_legacy),
            "raw_bytes": len(raw_legacy),
            "build_stamp": legacy_stamp,
        },
        "v2": {
            "shell_sha256": _sha256(shell_html),
            "shell_bytes": len(shell_html.encode("utf-8")),
            "asset_count": len(assets),
            "assets_sha256": asset_digest,
            "assets_bytes": assets_bytes,
            "build_stamp": shell_stamp,
        },
        "routes": [
            {"path": one["path"], "v1": one, "v2": two}
            for one, two in zip(v1_routes, v2_routes)
        ],
    }


def build_record(home: Path | str) -> dict:
    """Dual-compute the static v1 and split v2 panel responses for ``home``."""
    from . import web

    path = Path(home)
    stamp = web.build_stamp(path)
    legacy_html = web.index_html(path)
    shell_html = panel_router.shell_html(stamp)
    assets: dict[str, bytes] = {}
    for name in panel_router.asset_names():
        asset = panel_router.asset_path(name)
        if asset is None:
            continue
        try:
            assets[name] = asset.read_bytes()
        except OSError:
            continue
    raw_path = panel_router.STATIC_DIR / "index.html"
    raw_legacy = raw_path.read_bytes() if raw_path.is_file() else legacy_html.encode("utf-8")
    return compare_responses(
        legacy_html,
        shell_html,
        assets,
        raw_legacy=raw_legacy,
        stamp=stamp,
    )


def run(conn, org, settings, now=None) -> dict:
    """Append one shadow comparison row and audit the job result."""
    home = Path(settings.home)
    try:
        record = build_record(home)
    except Exception as exc:  # the canary must never break the scheduler tick
        record = {
            "check": CHECK_NAME,
            "flag": panel_router.flag_mode(),
            "matched": False,
            "differences": ["error"],
            "error": type(exc).__name__,
        }
    logged = shadow.write_record(home, STAGE, record)
    detail = {
        "job": JOB_NAME,
        "stage": STAGE,
        "matched": bool(record.get("matched")),
        "differences": list(record.get("differences") or [])[:LIST_CAP],
        "flag": str(record.get("flag") or ""),
        "logged": bool(logged),
    }
    if record.get("error"):
        detail["error"] = record["error"]
    db.audit(conn, JOB_NAME, "panel.shadow", None, detail)
    return detail
