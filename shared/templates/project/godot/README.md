# {{slug}}

{{purpose}}

## Stack

Godot 4.7-stable with GDScript and the `gl_compatibility` renderer. No C#, no
binary art or audio in the repository, and no GitHub Actions: the org bans
workflows, so `tools/verify.sh` is the gate.

## Commands

The template is seeded with mode 0644, so run the script through `bash` instead
of relying on the executable bit:

```bash
bash tools/verify.sh            # import + parse every .gd + tests (the gate)
bash tools/verify.sh --check    # parse only
bash tools/verify.sh --export   # the gate plus a Linux release build
```

`verify.sh` imports only when the project contains importable assets (images,
audio, fonts, models); scripts and scenes need no import, and the test step loads
`main.tscn`. It finds Godot through `$GODOT_BIN`, then
`$HOME/Applications/godot-4.7.2/bin/godot`, then `godot` on `PATH`, and pins
`XDG_DATA_HOME` under the install so it never writes `~/.local/share`. It never
downloads anything and needs no display.

Run one test file or a filtered subset directly:

```bash
godot --headless --script res://tests/run_tests.gd --seed=1234 --filter=smoke
```

## Controls

Placeholder until gameplay lands. The template already declares these InputMap
actions in `project.godot`: `move_left`, `move_right`, `soft_drop`, `hard_drop`,
`rotate_cw`, `rotate_ccw`, `hold`, `pause`, `restart`.

## Layout

- `main.tscn` — a single root node; build the rest of the tree in code.
- `src/main.gd` — starter scene script.
- `src/core/` — pure, engine-free game logic; the tests' target.
- `tests/run_tests.gd` — headless runner (`--seed`, `--filter`, exit 1 on failure).
- `tests/test_smoke.gd` — scene, InputMap and determinism smoke tests.
- `tools/verify.sh` — the local gate.
- `notes/INTAKE.md` — what this project is, why it exists and its policy.

## Determinism

Same seed plus the same inputs must produce the same state twice in a row. Keep
the engine RNG, `Time` and frame deltas out of `src/core/`; use your own seeded
generator and a fixed-tick `step(input)` so a scripted replay matches a live run.

## Conventions

See `AGENTS.md`. Work happens on `agent/<agent>/<task>` branches and lands through a
pull request; `main` is protected.
