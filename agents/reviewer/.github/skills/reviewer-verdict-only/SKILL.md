---
name: reviewer-verdict-only
description: Degraded-lane verdict-only review procedure when independent lanes are unhealthy (provider-400 loop). Load when a lead asks for a verdict-only review or the review lane is failing.
---

# Verdict-only fallback (degraded lane)

When independent lanes are unhealthy — the provider-400 `thinking blocks were not passed
back` error killed a review run 2/2 — do not retry a third time. Take the lead's
**verdict-only** request:

- Fresh session, no `--reply-to`, no long tool loop, no suite commands. Read the diff and the
  lead's cited gate logs (green at the PR head, red at the base), then post the marker.
- The first line is still `Verdict: approve <sha>` / `Verdict: request changes <sha>`, posted
  as a `COMMENTED` review (`gh pr review --comment`); formal states remain impossible.
- Say in the verdict that the suite evidence came from the lead's log paths, and name what
  you did not verify.
- Never pass `--reply-to` with your own message when delegating while `agentsctl` copies the
  parent `session_id` (`system/agentsctl/cli.py:520-527`): the child can inherit the live
  session and fail with `SessionInUseError`. Use a fresh send.

This fallback is only for an **optional** review: since 2026-12-05 no project requires a
verdict to merge (`require_review` is `false`; human `msg_179651541884782352f`), and solid
test evidence is the merge gate. The fallback is retired when lanes are healthy again
(ops provider-400 mitigation task `msg_179599509307082c96c`; lineage `agents#952`).
