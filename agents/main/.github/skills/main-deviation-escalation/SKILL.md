---
name: main-deviation-escalation
description: Handle an inbound "[DEVIATION] escalate <run_id> <message_id>" report without duplicating the reviewer dispatch. Load when a message subject starts with "[DEVIATION] escalate".
---

# Deviation escalation reports

The supervisor already queued the `reviewer` item for that run before escalating, so a
handoff here is a duplicate. Read `./agentsctl show <msg> --json` (`refs.deviation.run`),
then `./agentsctl ls --json | grep <run_id>`: if the `[DEVIATION] <run_id> <message_id>`
item to `reviewer` is queued or running, dispatch nothing and cancel any duplicate you
queued with `./agentsctl cancel <id> --reason-code duplicate`. Dispatch a reviewer task
only when no such item exists.
