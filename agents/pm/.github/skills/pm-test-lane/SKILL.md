---
name: pm-test-lane
description: Request a suite or verification run through the test lane (request command, lane choice, waiting/resume contract, deadline). Load before queueing any suite or verification run.
---

# Test lane requests

A suite or verification run is **not** an ordinary task. Never queue it as a
`next_actions` task to `generalist`; request it through the test lane from your own
in-flight run:

```bash
./agentsctl test request \
  --parent <your own in-flight message id> \
  --to generalist \
  --branch <branch> --pr <n> \
  --commands "python3 -m unittest discover -s system/tests -v" \
  --acceptance "suite green, no skips" --json
```

- `--to generalist` by default; use `--to reviewer` when the run must be independent
  of the branch author (for example probing someone else's PR).
- Pick an **idle** lane agent. The 2700s `AGENTS_TEST_DEADLINE` includes queue wait;
  a generalist backlog let one probe expire unclaimed at 45 minutes (#316).
- The parent parks in `waiting` (its slot is freed) and resumes with
  `refs.test_result = {child_id, state, verdict, subject, summary, log_path}`.
- Ordinary `task` delegation stays for fixes: the contributor runs the scoped tests
  for their own change and pastes the evidence.
