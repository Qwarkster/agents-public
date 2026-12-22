---
name: godot
description: Godot 4 project work — project layout, .tscn/UID/inheritance safety, headless import/parse-check/boot/test/export commands and verification. Load before editing any .gd, .tscn, .tres, project.godot or export_presets.cfg.
---

# Godot delivery loop (headless)

One lane: GDScript plus `.tscn`/`.tres` resources, verified with `godot --headless` and a
cited log. The editor GUI, MCP servers and asset sourcing are out of scope.

## 0. Entry check

```sh
godot --version            # must print 4.7.2.stable
```

`godot` is ops' wrapper (engine under `~/Applications/godot-4.7.2`, `XDG_DATA_HOME`
pinned there). If it does not resolve, or prints another version, stop and report to
`ops` — never download, unzip or install the engine or export templates into a worktree.

## 1. Project layout

```
project.godot          # project settings: name, main scene, autoloads, input map
export_presets.cfg     # export targets; no signing secrets in it
scenes/*.tscn          # text scenes
scripts/*.gd           # GDScript
tests/*.gd             # in-engine test runner(s)
*.uid                  # per-script UID sidecars (Godot 4.4+) — commit them
.godot/                # import cache — gitignored, never committed
```

- `.gitignore` must cover `.godot/` and export output (`build/`, `*.x86_64`, `*.pck`).
- Commit `*.uid` sidecars. Deleting or regenerating one breaks every `uid://` reference
  that points at it.
- Paths inside `project.godot`, `.tscn` and `.tres` are `res://` or `user://`. An absolute
  host path (`/home/...`) is a defect even when it happens to load.

## 2. Editing `.tscn` safely

```ini
[gd_scene load_steps=3 format=3 uid="uid://b1abc"]
[ext_resource type="Script" uid="uid://c7xyz" path="res://scripts/player.gd" id="1_abc"]
[node name="Player" type="CharacterBody2D"]
script = ExtResource("1_abc")
[connection signal="body_entered" from="." to="." method="_on_body_entered"]
```

- `id=` strings must be unique and match every `ExtResource("…")` / `SubResource("…")`.
  A renamed id is a broken scene, not a warning.
- Do not invent or hand-edit `uid=` values. If you cannot compute the real UID, drop the
  `uid=` attribute and let Godot resolve by path on the next `--import`.
- `load_steps` must be at least the real resource count. Leave it alone on leaf-property
  edits; a wrong count can truncate the file when Godot re-saves it.
- `parent="."` is the scene root; `parent="Body/Sprite"` is relative and must be declared
  earlier in the same file — file order matters.
- Never hand-write a new scene deeper than a flat node tree. Build it with a headless
  script (`PackedScene.pack(root)` + `ResourceSaver.save(packed, "res://scenes/x.tscn")`),
  then commit the generated file.

## 3. Inheritance and node paths

- Scene inheritance is a root node with `instance=ExtResource("…")` plus overrides only.
  A second root node means it is a different scene, not an inherited one.
- Renaming or re-parenting a node breaks every `$Path`, `get_node("…")`, `%UniqueName` and
  `[connection … from=/to=]` that names it. `grep -rn` the old path first, then update all
  references in the same commit.
- `%Name` resolves only when the node sets `unique_name_in_owner = true`, and only inside
  the scene that owns the instance — it does not cross inheritance boundaries.
- `@onready var x := $A/B` runs at `_ready`; a parent that re-parents or frees nodes in its
  own `_ready` runs first. Bind with `connect`/`call_deferred` instead of assuming order.
- Do not drop `index=` overrides under a `Control`/`Container` unless the draw/child order
  is meant to change.

## 4. Resources (`.tres`)

- Keep `script = ExtResource(…)` and property names identical to the exported variables;
  renaming an exported property silently drops its saved value.
- A new exported property needs a default so existing `.tres` files still load.

## 5. Headless commands (run from the project root)

```sh
godot --version                                     # expect 4.7.2.stable
godot --headless --import                           # import assets; exits non-zero on broken imports
godot --headless --check-only --script res://scripts/player.gd   # parse one script
godot --headless --quit                             # boot main scene + autoloads, then exit
godot --headless --script res://tests/run_tests.gd  # in-engine test runner
godot --headless --export-release "Linux" build/game.x86_64      # preset + templates required
```

Parse every changed script (paths are relative to the project root; adjust if the project
sits in a repo subdirectory):

```sh
git diff --name-only origin/main -- '*.gd' | sed 's|^|res://|' | while read -r f; do
  godot --headless --check-only --script "$f" || exit 1
done
```

- `--check-only` parses only; it does not catch missing node paths. Always pair it with the
  `--quit` boot check, but read its log rather than its exit code: Godot 4.7 still exits 0
  when a `$Node` path is missing or the main-scene script fails to parse, and the failure
  appears only as an `ERROR` / `SCRIPT ERROR` line. Treat any such line as a failure.
- If the log shows ALSA/audio init failures, add `--audio-driver Dummy`; it is noise, but
  the flag keeps the log readable and the exit code honest.
- Tests: prefer a plain `SceneTree` runner (`extends SceneTree`, `quit(0)`/`quit(1)`) over
  adding GUT/gdUnit4; a new addon is a dependency decision, not a task detail. If the
  project already vendors GUT or gdUnit4, use it and run its headless CLI.
- `--export-release` is a release check: `export_presets.cfg` must exist and templates must
  be installed by ops. Never commit the build output or signing keys.

## 6. Verification contract for a Godot PR

Cite these in the PR body, all taken at the PR head:

- `godot --version` line.
- `--import` exit code.
- `--check-only` over every changed `.gd`, exit code.
- `--quit` boot log, exit code, and no `SCRIPT ERROR` / `ERROR: Condition` line
  attributable to the change.
- Test command, pass/fail counts and exit code. With no covering test, name the scripted
  check that substitutes for it.
- Visual claims are **not** headless-verifiable. Do not assert a look/feel result from a
  headless run; mark it unverified and let the reviewer or owner check it in an editor.

## 7. Do not

- Do not commit `.godot/`, export builds, `.import` (Godot 3 legacy), signing keys or
  `export_credentials.cfg`.
- Do not hand-edit `uid://` values, `[connection]` blocks whose `method` does not exist, or
  a `load_steps` you have not counted.
- Do not add autoloads that touch the network, a new addon, or an MCP/editor path in a task
  that did not ask for it.
- Do not repair a parse error by deleting the failing node or resource; find the reference.
- Do not run the interactive editor; every check is a headless command with a cited log.
- Do not merge; the project lead merges under policy.

## 8. Hand off

- Engine, wrapper, templates or `XDG_DATA_HOME` problems → `ops`.
- Independent review → `reviewer` (Godot checklist in its capability sheet).
- Merge → project lead (`pm`).
