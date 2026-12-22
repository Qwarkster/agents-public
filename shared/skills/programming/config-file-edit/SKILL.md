---
name: config-file-edit
description: Edit JSON, TOML or YAML config with a backup, a parser validation and a semantic diff check. Load before changing any tracked config file or one a running process reads.
when-to-load: A task changes a JSON/TOML/YAML config value, or a config edit must not change unrelated keys.
inputs: Config path, the intended key/value change, the loader that reads it.
outputs: A minimal edit, a parser validation command and result, and a diff limited to the intended key.
triggers:
  keywords: ["config file", "config value", "json config", "toml config", "yaml config"]
paths:
  - "system/config/**/*.json"
  - "**/*.toml"
  - "**/*.yaml"
  - "**/*.yml"
---

# Config file edit

1. Read the file and the loader that consumes the key; do not edit a key that no
   code reads (check with grep before adding it).
2. Back it up outside the repo: `cp <file> "${TMPDIR:-/tmp}/<name>.bak"`.
3. Make the smallest textual edit. Keep key order, indentation and comment style;
   do not reformat or re-sort the file.
4. Validate with the real parser, not with grep:

   ```bash
   python3 -c 'import json,sys;json.load(open(sys.argv[1]))' <file>
   python3 -c 'import tomllib,sys;tomllib.load(open(sys.argv[1],"rb"))' <file>.toml
   ```

5. Check for semantic drift: `git diff --stat` plus `git diff <file>` must show
   only the intended key. A rewritten file means redo the edit.
6. Never add or print a secret, token or credential; a value that must stay out of
   the repo is not a config edit at all.
7. When a live process reads the file, name the reload path (next tick, restart)
   in the PR body instead of assuming the change took effect.

Example: `prompt.project_notes_bytes` 2000 -> 1200, `json.load` exits 0, and the
diff shows one changed line.
