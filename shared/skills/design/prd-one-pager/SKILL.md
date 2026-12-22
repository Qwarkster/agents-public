---
name: prd-one-pager
description: Turn a vague or chatty request into a one-page brief with verbatim ask, goals, non-goals, flow and acceptance checks. Load before designing a feature or answering a request you must scope.
when-to-load: A request is vague, large or contested, or a deliverable needs an agreed scope before work starts.
inputs: The requester's message, the current behaviour, the constraint that must hold.
outputs: A one-page brief with verbatim ask, 1-3 goals, non-goals, main flow, acceptance, open questions with defaults.
triggers:
  keywords: ["one-page brief", "one-pager", "prd", "scope the request"]
---

# PRD one-pager

1. Quote the requester's sentence verbatim at the top. Do not paraphrase the ask.
2. Goals: 1-3 outcomes, each testable by someone who did not write it. "The panel
   shows the queue depth" is a goal; "better UX" is not.
3. Non-goals: say what this will not do. The non-goal list is what keeps it one
   page and stops scope growth later.
4. Flow: 3-5 steps on the main path, plus the one failure path that matters.
5. Acceptance: 2-4 checks a person can run or look at, each with the evidence
   named (a command, a page, a log line).
6. Open questions: list each decision and the default you would take without an
   answer, so work can start.
7. No solution design, no estimates, no roadmap. One page, ASCII only, no secrets.

Example: a "show deferred queue items" brief - goals (deferred count visible, age
shown), non-goals (no retry button, no history), acceptance ("deferred badge on
the panel shows count and oldest age").

Template:

```text
Ask:      "<verbatim sentence>"
Goals:    1. ...  2. ...  3. ...
Non-goals: ...
Flow:     ... -> ... -> ...
Accept:   ... (evidence: ...)
Open:     ... (default: ...)
```
