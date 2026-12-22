---
name: doc-page-structure
description: Structure a repo doc page with a standalone summary, evidence as path:line, limits and follow-ups. Load before writing or restructuring a note, report or reference page in this repo.
when-to-load: A note, report, runbook or reference page is being written, split or reviewed for readability.
inputs: Audience, decision or fact to record, evidence paths and commands.
outputs: A doc page with status/owner header, summary, sections, cited evidence and follow-ups.
triggers:
  keywords: ["doc page", "doc-page", "reference page", "documentation page", "runbook"]
---

# Doc page structure

1. Title names the decision or fact, not the task ("Turn budgets: 4 workers",
   not "Work on budgets").
2. Header: status (proposal, current, historical), owner role, date. A superseded
   page gets a HISTORICAL banner instead of silent edits.
3. Summary: 2-3 lines that stand alone; a reader who stops here still knows the
   answer.
4. Sections: context, what changed or is proposed, evidence, limits. Add a section
   only when it carries a different question.
5. Evidence as `path:line` or a command plus its result line. Never paste raw tool
   output; a reader can open the path.
6. Limits and follow-ups: what this does not cover, and who owns the next step.
   Do not duplicate a sibling note; link it.
7. ASCII only, no secrets, credentials or customer data. Under ~120 lines; split
   at the second topic rather than growing a grab bag.

Example: `agents/resources/notes/skills-library-2026-12-15.md` - status line,
3-line summary, sections for layout and token cost, a gap list with owners.
