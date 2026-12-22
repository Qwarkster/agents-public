---
name: shell-script-hardening
description: Harden a bash script with strict mode, quoting, temp-dir traps, preflight checks and a dry-run path. Load before shipping or running a script that deletes, moves or publishes.
when-to-load: A task adds or changes a shell script, or a destructive script must be run once safely.
inputs: Script path, what it mutates, the tools it calls.
outputs: Hardened script, `bash -n`/shellcheck result, and the dry-run then real-run output.
triggers:
  keywords: ["shell script", "bash script", "shellcheck", "strict mode", "dry-run"]
paths:
  - "**/*.sh"
  - "**/*.bash"
---

# Shell script hardening

1. Start with strict mode and no word splitting surprises:

   ```bash
   set -euo pipefail
   IFS=$'\n\t'
   ```

2. Quote every expansion: `"$var"`, `"$@"`, `"${arr[@]}"`. Never `$*` or bare
   `$var` in a path, test or command argument.
3. Use a trapped temp dir for intermediates:

   ```bash
   tmp=$(mktemp -d "${TMPDIR:-/tmp}/<name>.XXXXXX"); trap 'rm -rf "$tmp"' EXIT
   ```

4. Preflight the tools and inputs, and name what is missing:

   ```bash
   command -v git >/dev/null || { echo "git missing" >&2; exit 2; }
   : "${TARGET:?TARGET must be set}"
   ```

5. Add `--dry-run` that prints each mutating command instead of running it, and
   run the dry run first every time.
6. Validate statically, then run the real path on a harmless input:

   ```bash
   bash -n <script>.sh
   shellcheck <script>.sh || true   # report findings, fix the ones you touched
   ```

7. Never `rm -rf` a variable that could be empty, and never publish, push or
   delete outside the task's own branch or directory.

Example: `./scripts/clean.sh --dry-run` prints three commands, `bash -n` passes,
and the real run against `$TMPDIR/fixture` exits 0.
