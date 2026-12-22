---
skill: dead-letter-triage
agent: ops
surface: shared
trigger: Inspect dead-letter messages, group the pattern, classify as transient or contract bug, and requeue or hand off with the cause named. Load when a queue stops draining or an agent's work dies repeatedly.
when-to-load: A message is dead-lettered, an agent is idle while a queue grows, or a repeated failure is reported.
---

Subject: Triage dead-letter messages when a queue stops draining

Body: Inspect dead-letter messages, group the pattern, classify as transient or contract bug, and requeue or hand off with the cause named when an agent's work dies repeatedly.
