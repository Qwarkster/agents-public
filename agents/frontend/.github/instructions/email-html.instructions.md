---
description: HTML email constraints for the renderer, notifier and outbox.
applyTo: "system/agentsctl/email_*.py,system/agentsctl/outbox.py,system/agentsctl/notifier.py"
---

# HTML email constraints

- Inline CSS only: no external stylesheets, fonts, images or tracking pixels.
- Single column, ≤600px wide.
- The plain-text part must be complete on its own.
- Escape every interpolated value with `html.escape`.
- Never put secrets or raw transcripts in an email body.
