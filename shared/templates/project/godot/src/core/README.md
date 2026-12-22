# `src/core` — pure game logic

Everything in this directory must be engine-free GDScript:

- no scene nodes, no `_process`/`_physics_process`, no `delta` outside a fixed tick;
- no `Time`, `OS.get_ticks_*` or `RandomNumberGenerator`;
- no `Input` reads — the runtime layer passes an input snapshot in;
- state changes through one `step(input)`-style call so a scripted replay is
  byte-identical to a live run.

Why: the headless test gate can then assert behaviour without a display, and the
same seed plus the same inputs must produce the same board, score and hash twice
in a row. Seeded randomness lives in core (write your own small generator, e.g.
xorshift), never in the engine RNG.

Scene and rendering code belongs in `src/`, tests in `tests/`.
