---
name: reviewer-deviation
description: Review another run's result shape for an inbound [DEVIATION] item (evidence re-check, verdict key, enqueue outcome). Load when an inbox item subject starts with [DEVIATION].
---

# Deviation review

An inbound `[DEVIATION] <run_id> <message_id>` item is a review of another run's result
shape, not a PR. The contract is `org/WORKFLOWS.md` § *Deviation review*; this section
only states what it means for you:

1. Re-verify the cited evidence yourself: `./agentsctl show <message> --json`, the run's
   `result.json`, the PR/commit it cites, and the guard on `origin/main`. The guard the
   supervisor loaded can be older than `main`, so a fix merged after the run finalized does
   not clear that run's deviation on its own.
2. Record `Review: defect` or `Review: no defect` under `deviation.<run_id>.verdict`, plus
   a journal entry.
3. Always enqueue the outcome in `next_actions` — a verdict alone is not the deliverable.
   On `no defect`, the contract bug goes to `resources` (or `ops` for the control plane)
   and the closing report goes to `main`.
4. Never self-close: leave the ledger entry open until the fix is merged or verified, and
   name the commit or restart id that closes it. Ending `done` with `next_actions: []`
   while the deviation is open is the D1 defect itself.
