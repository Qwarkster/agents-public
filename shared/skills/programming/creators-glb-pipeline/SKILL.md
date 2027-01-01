---
name: creators-glb-pipeline
description: Generate deterministic chess-piece GLBs from one JSON spec with the creators chess_set recipe, inspect triangles and bounds, preview offline in <model-viewer>, and record provenance.
when-to-load: A task creates or changes a 3D chess piece or board GLB, needs deterministic SolidCraft exports, or must inspect or validate a GLB before landing.
inputs: Qwarkster/creators checkout with the installed SolidCraft 0.72.1 AppImage; a piece/board JSON spec; an output dir outside the repo.
outputs: Per-piece/board GLBs plus manifest.json (sha256, bytes, triangles, bounds_m, material, checks) and hashes recorded in the project's notes/ART.md and assets/provenance.json.
triggers:
  keywords: ["glb", "chess set", "solidcraft", "profile_to_model", "creators recipe", "model-viewer"]
provenance: msg_1798582216457b82644; proven at creators a5d3870 (2026-12-30)
---
# Creators GLB pipeline

Source of truth: Qwarkster/creators `README.md` (recipes + offline gallery viewer),
`recipes/README.md`, `recipes/chess_set/README.md`; `profile_to_model`/`model_glb` cover
single-profile/multi-body and boolean-cut cases. Never hand-edit GLBs or other recipes.

## One deterministic command
```sh
cd ~/projects/creators
for n in 1 2; do python3 recipes/chess_set/generate.py \
  --spec recipes/chess_set/specs/tempo-monolith.json --out /tmp/chess$n; done
sha256sum /tmp/chess1/pieces/pawn.glb /tmp/chess2/pieces/pawn.glb
```
Both runs exit 0 and print `0e808964be24010055b081b677bed27a7f121f37a003e5f62f5b3759193d4082`;
the same spec in two dirs is byte-identical (`recipes/chess_set/README.md:88`). For one
piece keep only that `pieces` entry in a spec copy (output `pieces/<name>.glb`); exit codes
0 ok, 2 bad spec, 3 SolidCraft missing, 4 engine/GLB failure.

## Spec, inspect, preview, provenance
- Spec (`recipes/chess_set/README.md`): `revolve` profiles, `extrude` silhouettes,
  `additions`/`cuts`, `plinth`, board `frame`/`surface`; material per set or per body.
  Knight: flat extruded silhouette + plinth (784 tris), not a sculpted head
  (`recipes/chess_set/README.md:74`).
- Inspect: `recipes/chess_set/generate.py:526` `inspect_glb` measures world-space
  triangles, vertices, Y-up bounds and base orientation, then writes `manifest.json`
  with per-output `sha256/bytes/triangles/bounds_m/material` and `totals.checks`
  (`all_ok`):
  `python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["totals"])' OUT/manifest.json`
- Offline preview: creators vendors `<model-viewer>` 4.4.0
  (`gallery/vendor/model-viewer.min.js`, `gallery/app.js:9-44`, `README.md:122`). Serve
  the checkout (`python3 -m http.server 8000`) and open `/gallery/` or a local page with
  `<model-viewer src="pieces/pawn.glb" camera-controls>`; no remote CDN. `gallery/app.js`
  pins the viewer material matte for multi-texture models.
- Provenance: `manifest.json` is the machine-readable manifest (tool version, spec,
  hashes, tris, bbox, material, checks). Copy hashes, tool version, spec and commit into
  the project's `notes/ART.md` and `assets/provenance.json`; never invent hashes.
- Material/colour: set `material.color` (`#RRGGBB`), `metallic` 0.0, `roughness` 0.4-0.6,
  `dielectric_ior` 1.5 in the spec; one material per piece, no textures v1. Per-side tint
  (Alabaster `#F4EFE4` r 0.55, Basalt `#1D242C` r 0.42) is applied at runtime on shared
  geometries/materials, not duplicated GLBs; a colour change alters sha256 even when
  geometry is identical (`recipes/tests/test_chess_set.py`).

## Budgets, precedent and tests
TowerRPG A5 precedent (`agents/researcher/artifacts/towerrpg-a5-asset-optimisation-plan-2026-12-28.md`,
memory `towerrpg.a5-step5-verdict`): gate tris/bytes/hashes in a manifest and add
LOD/meshopt only when payload exceeds budget. Chess set contract: <=10k tris per piece,
<=2 MB set (6 pieces 697,896 B / 21,640 tris). Run
`python3 -m unittest recipes.tests.test_chess_set -v` (16 tests OK). Proven run 2026-12-30
on creators a5d3870: two runs identical, `manifest.json`
`e5c5ce630cd5a78763dee75900e3aa9c361069b7d7b7d348558bed4880064e9d`, `totals.all_ok=true`.
