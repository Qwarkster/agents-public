---
skill: creators-glb-pipeline
agent: frontend
surface: shared
trigger: Generate deterministic chess-piece GLBs from one JSON spec with the creators chess_set recipe, inspect triangles and bounds, preview offline in <model-viewer>, and record provenance.
when-to-load: A task creates or changes a 3D chess piece or board GLB, needs deterministic SolidCraft exports, or must inspect or validate a GLB before landing.
---

Subject: Build and validate deterministic chess-piece GLBs before landing

Body: For a chess piece or board GLB task, run the creators chess_set recipe twice and compare sha256 hashes, inspect the manifest triangles and bounds, preview offline in the vendored model-viewer, and record the material and provenance hashes.
