---
skill: inbox-task-intake
agent: main
surface: shared
trigger: Read an inbox task fully, restate its deliverable, check decisions and claims, then write result.json once. Load at the start of every task message.
when-to-load: A run receives a task message, or a request's scope is unclear before any work starts.
---

Subject: Read this inbox task and write result.json

Body: At the start of every task message, read the inbox task fully, restate its deliverable, check decisions and claims, then write result.json once.
