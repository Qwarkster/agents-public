---
name: dead-letter-triage
description: Inspect dead-letter messages, group the pattern, classify as transient or contract bug, and requeue or hand off with the cause named. Load when a queue stops draining or an agent's work dies repeatedly.
when-to-load: A message is dead-lettered, an agent is idle while a queue grows, or a repeated failure is reported.
inputs: Dead-letter listing, failure codes, the affected recipients, related run results.
outputs: A cause statement, a requeue/cancel/handoff decision per message, and a memory note for precedent.
triggers:
  keywords: ["dead-letter", "dead letter", "deadletter", "queue stops draining", "stops draining"]
---

# Dead letter triage

1. List the queue instead of guessing from one failure:

   ```bash
   ./agentsctl ls --state dead --json
   ```

2. Group by recipient and failure code; find the repeat pattern first. One dead
   letter is noise, three with the same code is a defect.
3. Read one message fully: body, `attempts`, `max_attempts`, `not_before`, error
   text. Do not requeue before reading the error.
4. Classify: transient (a provider or IO error) - requeue; contract bug (bad
   result shape, missing path) - task to the owner with the failing evidence;
   duplicate (superseded by a newer message) - cancel with a reason.
5. Requeue with the reason and a realistic `not_before`; never mass-requeue a
   whole recipient without naming the cause.
6. Record the decision in shared memory when it sets a precedent, with the message
   id that supports it.
7. Do not raise priority to clear a backlog; a starved low-priority message is a
   queue-design question for `ops`.

Example: 4 dead letters to `generalist` with `result.json` missing - one
contract task to `resources` with the four message ids, not four requeues.
