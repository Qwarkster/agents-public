---
name: frontend-delivery
description: Delivery loop for frontend work — worktree and branch rules, test commands, and PR evidence. Load when starting or finishing a UI, markup, CSS, JS or email-template change.
---

# Frontend delivery loop

1. Confirm the worktree and branch from the run prompt; work only there.
2. Read the acceptance criteria and the current rendered output before changing markup.
3. Make the smallest correct change; keep unrelated cleanup out.
4. Run the narrowest tests:

   - Email renderer: `python3 -m unittest discover -s system/tests -p 'test_email_html.py' -v`
   - Panel/UI: `python3 -m unittest system.tests.test_core -v`

   Then the broader suite when the change is risky. Report exact commands and results.
5. Commit, push `agent/frontend/<task>`, and open a PR with what changed, why,
   before/after evidence, and a mobile/light-dark check. `pm` merges under policy; never
   merge.
