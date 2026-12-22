---
skill: shell-script-hardening
agent: ops
surface: shared
trigger: Harden a bash script with strict mode, quoting, temp-dir traps, preflight checks and a dry-run path. Load before shipping or running a script that deletes, moves or publishes.
when-to-load: A task adds or changes a shell script, or a destructive script must be run once safely.
---

Subject: Harden a bash script before shipping

Body: Add strict mode, quoting, temp-dir traps, preflight checks and a dry-run path before shipping or running a script that deletes, moves or publishes.
