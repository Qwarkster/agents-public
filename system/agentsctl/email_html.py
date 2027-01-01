"""Rendering for agent notification email (plain text + mobile-first HTML).

The human reads these on a phone, so the HTML part is a single 600px column
with an at-a-glance status badge and clearly separated blocks. Everything the
layout needs is inline CSS: no external stylesheet, fonts, images or tracking
pixels (mobile clients strip them and remote images leak read receipts), and
the small ``<style>`` block is progressive enhancement only (dark palette and
tighter padding at <=600px) — stripping it never breaks structure or contrast
in light mode. The plain-text part is a complete, standalone alternative.

Every interpolated value is escaped. Inputs are untrusted agent output, so all
fields are coerced to strings, clipped, and malformed items are skipped rather
than raising — a broken ``result.json`` must still produce a readable email.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone

from . import mbt

# Bounds keep a runaway result from turning the email into a wall of text.
MAX_SUMMARY_CHARS = 4000
MAX_TEXT_CHARS = 6000
MAX_QUESTIONS = 10
MAX_RECOMMENDATION_CHARS = 1000
MAX_ARTIFACTS = 10
MAX_NOTE_CHARS = 600
MAX_ITEM_CHARS = 1000
MAX_URL_CHARS = 500

# Light-mode colours are inline (the widely supported baseline) and the dark
# palette from system/agentsctl/static/index.html is applied with a
# prefers-color-scheme media block.
STATUS_STYLES: dict[str, dict[str, str]] = {
    "done": {
        "label": "Done",
        "fg": "#116329",
        "bg": "#dafbe1",
        "border": "#aceebb",
        "dark_fg": "#3fb950",
        "dark_bg": "#12261e",
        "dark_border": "#23442c",
    },
    # Terminal but not completed: a report landed and only needs reading.
    # Distinct from "done" on purpose, so the badge does not imply the item
    # closed or that a reply is expected.
    "user_review": {
        "label": "Review",
        "fg": "#8250df",
        "bg": "#f5f0ff",
        "border": "#d8c7ff",
        "dark_fg": "#a371f7",
        "dark_bg": "#221a33",
        "dark_border": "#3d2b5c",
    },
    # A dedicated answer is pending a human read, distinct from review.
    "user_answer": {
        "label": "Answer",
        "fg": "#0969da",
        "bg": "#ddf4ff",
        "border": "#b6e3ff",
        "dark_fg": "#4c9aff",
        "dark_bg": "#0d1f33",
        "dark_border": "#1e3a5f",
    },
    "needs_input": {
        "label": "Needs input",
        "fg": "#9a6700",
        "bg": "#fff8c5",
        "border": "#f2d98c",
        "dark_fg": "#d29922",
        "dark_bg": "#2a2113",
        "dark_border": "#5a4a1c",
    },
    "blocked": {
        "label": "Blocked",
        "fg": "#9a6700",
        "bg": "#fff8c5",
        "border": "#f2d98c",
        "dark_fg": "#d29922",
        "dark_bg": "#2a2113",
        "dark_border": "#5a4a1c",
    },
    "failed": {
        "label": "Failed",
        "fg": "#cf222e",
        "bg": "#ffebe9",
        "border": "#ffc1c0",
        "dark_fg": "#f85149",
        "dark_bg": "#2d1417",
        "dark_border": "#5a2422",
    },
    "report": {
        "label": "Report",
        "fg": "#0969da",
        "bg": "#ddf4ff",
        "border": "#b6e3ff",
        "dark_fg": "#4c9aff",
        "dark_bg": "#0d1f33",
        "dark_border": "#1e3a5f",
    },
    "escalation": {
        "label": "Escalation",
        "fg": "#8250df",
        "bg": "#f5f0ff",
        "border": "#d8c7ff",
        "dark_fg": "#a371f7",
        "dark_bg": "#221a33",
        "dark_border": "#3d2b5c",
    },
}

_DEFAULT_STYLE = STATUS_STYLES["report"]
_SAFE_URL = re.compile(r"^https?://", re.IGNORECASE)


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _clip(value: object, limit: int) -> str:
    text = " ".join(_text(value).split()) if limit <= 200 else _text(value).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _escape(value: object, limit: int = MAX_ITEM_CHARS) -> str:
    return html.escape(_clip(value, limit), quote=True)


def normalize_status(status: object) -> str:
    key = _text(status).strip().lower()
    return key if key in STATUS_STYLES else "report"


def style_for(status: object) -> dict[str, str]:
    return STATUS_STYLES[normalize_status(status)]


def humanize_age(created_at: object, now: datetime | None = None) -> str:
    """'3m ago' for an ISO timestamp; empty string when unparseable."""
    raw = _text(created_at).strip()
    if not raw:
        return ""
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    seconds = max(0, int((now - stamp).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _timestamp(created_at: object) -> str:
    """Absolute stamp in MBT, shown next to the relative age.

    Stored timestamps stay UTC ISO-8601; only this visible label shifts, so an
    email never shows a bare UTC instant to the reader.
    """
    raw = _text(created_at).strip()
    if not raw:
        return ""
    return mbt.mbt_stamp(raw) or _clip(raw, 40)


def _questions(values: object) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    out: list[str] = []
    for value in values:
        text = _clip(value, MAX_ITEM_CHARS)
        if text:
            out.append(text)
        if len(out) >= MAX_QUESTIONS:
            break
    return out


def _artifacts(values: object) -> list[dict[str, str]]:
    if not isinstance(values, (list, tuple)):
        return []
    out: list[dict[str, str]] = []
    for item in values:
        if not isinstance(item, dict):
            # A bare string artifact is still worth showing.
            url = description = ""
            kind = "note"
            raw = _clip(item, MAX_ITEM_CHARS)
            if not raw:
                continue
            description = raw
        else:
            kind = _clip(item.get("type"), 40) or "item"
            url = _clip(item.get("url") or item.get("path"), MAX_URL_CHARS)
            description = _clip(item.get("description"), MAX_ITEM_CHARS)
            if not url and not description:
                continue
        out.append({"type": kind, "url": url, "description": description})
        if len(out) >= MAX_ARTIFACTS:
            break
    return out


def _payload(
    *,
    agent: object = "",
    status: object = "",
    subject: object = "",
    summary: object = "",
    questions: object = None,
    recommendation: object = None,
    artifacts: object = None,
    message_id: object = None,
    action: object = None,
    project: object = None,
    created_at: object = None,
) -> dict[str, object]:
    """Normalise the inputs once so text and HTML render the same fields."""
    key = normalize_status(status)
    ticket = _clip(message_id, 80)
    action_text = _clip(action, MAX_NOTE_CHARS)
    if ticket:
        action_text = action_text.replace("{id}", ticket)
    return {
        "status": key,
        "style": STATUS_STYLES[key],
        "agent": _clip(agent, 80) or "unknown agent",
        "subject": _clip(subject, 200) or "(no subject)",
        "summary": _clip(summary, MAX_SUMMARY_CHARS) or "(no summary)",
        "questions": _questions(questions),
        "recommendation": _clip(recommendation, MAX_RECOMMENDATION_CHARS),
        "artifacts": _artifacts(artifacts),
        "ticket": ticket,
        "action": action_text,
        "project": _clip(project, 80),
        "age": humanize_age(created_at),
        "stamp": _timestamp(created_at),
    }


def render_text(**kwargs: object) -> str:
    """Complete plain-text fallback (what clients without HTML will show)."""
    data = _payload(**kwargs)
    # Preview order: result/status -> subject -> meta -> sender last, so the
    # subject is not clipped behind an "agent sent this" line on mobile.
    lines = [
        f"status: {data['status']}",
        f"subject: {data['subject']}",
    ]
    if data["project"]:
        lines.append(f"project: {data['project']}")
    if data["ticket"]:
        lines.append(f"ticket: {data['ticket']}")
    when = " · ".join(part for part in (data["age"], data["stamp"]) if part)
    if when:
        lines.append(f"when: {when}")
    lines.append(f"agent: {data['agent']}")
    lines += ["", "SUMMARY", str(data["summary"])]
    if data["questions"]:
        lines += ["", "QUESTIONS"]
        lines += [f"{index}. {question}" for index, question in enumerate(data["questions"], 1)]
    if data["recommendation"]:
        lines += ["", "RECOMMENDATION", str(data["recommendation"])]
    if data["artifacts"]:
        lines += ["", "ARTIFACTS"]
        for artifact in data["artifacts"]:
            detail = f"- {artifact['type']}: {artifact['url']}".rstrip()
            if artifact["description"]:
                detail += f" — {artifact['description']}" if artifact["url"] else f" — {artifact['description']}"
            lines.append(detail)
    if data["action"]:
        lines += ["", "NOTE", str(data["action"])]
    text = "\n".join(lines)
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1].rstrip() + "…"
    return text


def _badge_html(data: dict[str, object]) -> str:
    style = data["style"]
    assert isinstance(style, dict)
    return (
        f'<span class="badge st-{_escape(data["status"], 40)}" '
        f'style="display:inline-block;padding:3px 10px;border-radius:999px;'
        f'font-size:12px;font-weight:600;letter-spacing:.3px;'
        f'color:{style["fg"]};background:{style["bg"]};border:1px solid {style["border"]}">'
        f"{_escape(style['label'], 40)}</span>"
    )


def _meta_html(data: dict[str, object]) -> str:
    parts: list[str] = []
    if data["project"]:
        parts.append(
            '<span style="color:#57606a">project</span> '
            f'<strong style="color:#1f2328">{_escape(data["project"], 80)}</strong>'
        )
    if data["ticket"]:
        parts.append(
            '<span style="color:#57606a">ticket</span> '
            f'<code style="font-size:12px;color:#1f2328">{_escape(data["ticket"], 80)}</code>'
        )
    when = " · ".join(part for part in (data["age"], data["stamp"]) if part)
    if when:
        parts.append(f'<span style="color:#57606a">{_escape(when, 80)}</span>')
    if not parts:
        return ""
    return (
        '<div class="meta" style="margin-top:10px;font-size:12px;'
        'line-height:1.6;color:#57606a">' + " &nbsp;·&nbsp; ".join(parts) + "</div>"
    )


def _artifact_html(artifact: dict[str, str]) -> str:
    label = _escape(artifact["type"], 40)
    url = artifact["url"]
    description = artifact["description"]
    pieces = [
        '<li style="margin:0 0 8px;line-height:1.5;word-break:break-word">',
        '<span style="font-size:11px;text-transform:uppercase;letter-spacing:.5px;'
        'color:#57606a">' + label + "</span><br>",
    ]
    if url and _SAFE_URL.match(url):
        pieces.append(
            f'<a class="link" href="{_escape(url, MAX_URL_CHARS)}" '
            'style="color:#0969da;text-decoration:none;word-break:break-all">'
            f"{_escape(url, MAX_URL_CHARS)}</a>"
        )
    elif url:
        pieces.append(f'<code style="font-size:12px">{_escape(url, MAX_URL_CHARS)}</code>')
    if description:
        if url:
            pieces.append("<br>")
        pieces.append(
            '<span style="color:#1f2328;font-size:14px">'
            + _escape(description, MAX_ITEM_CHARS)
            + "</span>"
        )
    pieces.append("</li>")
    return "".join(pieces)


def render_html(**kwargs: object) -> str:
    """Single-column, inline-styled HTML body (max-width 600px)."""
    data = _payload(**kwargs)
    questions = data["questions"]
    artifacts = data["artifacts"]
    assert isinstance(questions, list) and isinstance(artifacts, list)

    blocks: list[str] = []
    blocks.append(
        '<tr><td class="card" style="background:#ffffff;border:1px solid #d0d7de;'
        'border-radius:10px;padding:18px 18px 16px">'
        f'<div style="margin-bottom:10px">{_badge_html(data)}</div>'
        f'<h1 class="title" style="margin:0;font-size:18px;line-height:1.35;'
        f'color:#1f2328;font-weight:600;word-break:break-word">{_escape(data["subject"], 200)}</h1>'
        f"{_meta_html(data)}"
        '<div class="agent-line" style="margin-top:8px;font-size:13px;color:#57606a">'
        f'<strong class="agent" style="color:#1f2328;font-size:14px">{_escape(data["agent"], 80)}</strong>'
        " &nbsp;sent this</div></td></tr>"
    )

    blocks.append('<tr><td style="height:12px;line-height:12px">&nbsp;</td></tr>')
    blocks.append(
        '<tr><td class="card" style="background:#ffffff;border:1px solid #d0d7de;'
        'border-radius:10px;padding:16px 18px">'
        '<div style="font-size:11px;text-transform:uppercase;letter-spacing:.8px;'
        'color:#57606a;font-weight:600;margin-bottom:6px">Summary</div>'
        '<div class="body" style="color:#1f2328;font-size:15px;line-height:1.6;'
        'white-space:pre-wrap;word-break:break-word">' + _escape(data["summary"], MAX_SUMMARY_CHARS) + "</div></td></tr>"
    )

    recommendation = data["recommendation"]
    if questions or recommendation:
        card: list[str] = []
        if questions:
            items = "".join(
                '<li style="margin:0 0 8px;line-height:1.55">' + _escape(question, MAX_ITEM_CHARS) + "</li>"
                for question in questions
            )
            card.append(
                '<ol style="margin:0;padding-left:20px;color:#1f2328;font-size:15px">' + items + "</ol>"
            )
        if recommendation:
            separator = "border-top:1px solid #f2d98c;padding-top:10px;margin-top:10px;" if questions else ""
            card.append(
                '<div style="' + separator + '">'
                '<div style="font-size:11px;text-transform:uppercase;letter-spacing:.8px;'
                'color:#9a6700;font-weight:700;margin-bottom:4px">Recommendation</div>'
                '<div style="color:#1f2328;font-size:15px;line-height:1.55;'
                'white-space:pre-wrap;word-break:break-word">'
                + _escape(recommendation, MAX_RECOMMENDATION_CHARS)
                + "</div></div>"
            )
        title = "Needs your answer" if questions else "Recommendation"
        blocks.append('<tr><td style="height:12px;line-height:12px">&nbsp;</td></tr>')
        blocks.append(
            '<tr><td class="card q" style="background:#fff8c5;border:1px solid #f2d98c;'
            'border-left:4px solid #d29922;border-radius:10px;padding:16px 18px">'
            '<div style="font-size:11px;text-transform:uppercase;letter-spacing:.8px;'
            'color:#9a6700;font-weight:700;margin-bottom:8px">' + title + "</div>"
            + "".join(card) + "</td></tr>"
        )

    if artifacts:
        items_html = "".join(_artifact_html(artifact) for artifact in artifacts)
        blocks.append('<tr><td style="height:12px;line-height:12px">&nbsp;</td></tr>')
        blocks.append(
            '<tr><td class="card" style="background:#ffffff;border:1px solid #d0d7de;'
            'border-radius:10px;padding:16px 18px">'
            '<div style="font-size:11px;text-transform:uppercase;letter-spacing:.8px;'
            'color:#57606a;font-weight:600;margin-bottom:8px">Artifacts</div>'
            f'<ul style="margin:0;padding:0;list-style:none">{items_html}</ul></td></tr>'
        )

    if data["action"]:
        blocks.append('<tr><td style="height:12px;line-height:12px">&nbsp;</td></tr>')
        blocks.append(
            '<tr><td class="note" style="padding:2px 4px;color:#57606a;'
            'font-size:13px;line-height:1.6">' + _escape(data["action"], MAX_NOTE_CHARS) + "</td></tr>"
        )

    blocks.append(
        '<tr><td style="padding:14px 4px 0;color:#8c959f;font-size:11px;line-height:1.6">'
        "Sent by the agents supervisor.</td></tr>"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>{_escape(data["subject"], 200)}</title>
<style>
  /* Progressive enhancement only: every colour, width and spacing the layout
     needs is inline below, so clients that strip <style> lose dark mode and
     tighter phone padding, never structure or readability. */
  body {{ margin:0; padding:0; background:#f6f8fa; }}
  a {{ color:#0969da; }}
  @media (max-width:600px) {{
    .page {{ padding:10px 8px !important; }}
    .card {{ padding:14px 14px 13px !important; border-radius:8px !important; }}
    .title {{ font-size:17px !important; }}
    .body {{ font-size:15px !important; }}
  }}
  @media (prefers-color-scheme: dark) {{
    body, .page {{ background:#0e1116 !important; }}
    .card {{ background:#161b22 !important; border-color:#2a333d !important; }}
    .card.q {{ background:#2a2113 !important; border-color:#5a4a1c !important; }}
    .title, .body, .agent {{ color:#d7dee7 !important; }}
    .meta, .note, .label, .agent-line {{ color:#8b98a5 !important; }}
    .meta span, .label {{ color:#8b98a5 !important; }}
    .link {{ color:#4c9aff !important; }}
    .badge.st-done {{ color:#3fb950 !important; background:#12261e !important; border-color:#23442c !important; }}
    .badge.st-user_review {{ color:#a371f7 !important; background:#221a33 !important; border-color:#3d2b5c !important; }}
    .badge.st-user_answer {{ color:#4c9aff !important; background:#0d1f33 !important; border-color:#1e3a5f !important; }}
    .badge.st-needs_input, .badge.st-blocked {{ color:#d29922 !important; background:#2a2113 !important; border-color:#5a4a1c !important; }}
    .badge.st-failed {{ color:#f85149 !important; background:#2d1417 !important; border-color:#5a2422 !important; }}
    .badge.st-report {{ color:#4c9aff !important; background:#0d1f33 !important; border-color:#1e3a5f !important; }}
    .badge.st-escalation {{ color:#a371f7 !important; background:#221a33 !important; border-color:#3d2b5c !important; }}
  }}
</style>
</head>
<body style="margin:0;padding:0;background:#f6f8fa;-webkit-text-size-adjust:100%;text-size-adjust:100%">
<div class="page" style="background:#f6f8fa;padding:16px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;width:100%">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="border-collapse:collapse;max-width:600px;width:100%;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">
{chr(10).join(blocks)}
</table>
</td></tr>
</table>
</div>
</body>
</html>"""


def render(**kwargs: object) -> tuple[str, str]:
    """Return ``(text, html)`` for one notification."""
    return render_text(**kwargs), render_html(**kwargs)
