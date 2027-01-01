---
name: visual-a11y-qa-run
description: Local headless-Chromium visual and accessibility QA - one command starts the app, captures screenshots at desktop/mobile light and dark, runs vendored axe and fails on serious/critical findings, remote requests or console errors.
when-to-load: A UI, CSS, template or interaction change needs screenshots, axe evidence, keyboard/focus checks or baseline comparison before review or merge.
inputs: Project checkout with a local dev server command and health URL; Node 18+; playwright-core 1.49.1; cached chromium_headless_shell-1148 or CHROMIUM_EXECUTABLE; vendored axe-core.
outputs: report.json summary (ok, states/statesPassed, functional/functionalPassed, axeSerious/axeCritical, consoleErrors, remoteRequests), screenshots + baseline.json, exit 0/1.
triggers:
  keywords: ["visual qa", "a11y qa", "headless chromium", "axe", "screenshots", "accessibility"]
provenance: msg_1798582216457b82644; proven at chess-trainer 2a6286e5a154f09a853b10b3672a862f95992797 (2026-12-30)
---
# Visual and accessibility QA run

Local UI evidence; complements `agents/frontend/.github/skills/frontend-delivery/SKILL.md`
without restating it. Precedent: TowerRPG
`agents/frontend/artifacts/towerrpg-a11y-exit-2026-12-29/pr-body.md`, memory `towerrpg.hud-test-harness`.

## One command (harness starts the local server)
```sh
cd scripts/visual && env -u DISPLAY node run_qa.mjs --out <artifact-dir>
```
- `scripts/visual/package.json` pins `playwright-core` 1.49.1; missing `node_modules` runs
  `npm install --prefix scripts/visual --no-save --no-package-lock`.
- Chromium: `CHROMIUM_EXECUTABLE` or cached
  `~/.cache/ms-playwright/chromium_headless_shell-1148/chrome-linux/headless_shell`
  (`scripts/visual/run_qa.mjs:67`); launch unsets `DISPLAY` and adds `--no-sandbox`
  `--disable-dev-shm-usage --enable-unsafe-swiftshader --use-angle=swiftshader` for WebGL2.
- Server: `startServer` (`scripts/visual/run_qa.mjs:122`) spawns
  `python3 -m server.app --host 127.0.0.1 --port <free>` with temp `CHESS_DATA_DIR`,
  polls `/healthz` up to 15 s and stops in `finally`; `--port N` pins the port. For another
  app/existing dev server, swap in its dev command or poll its URL; same health-wait + cleanup.
- Flags: `--out DIR` (default `scripts/visual/out`, gitignored), `--update-baseline`,
  `--strict-baseline`, `--port N`, `--keep-server` (`scripts/visual/run_qa.mjs:31`).

## Evidence format and gate
- `report.json` (`schema: tempo.visual-qa.report.v1`, `run_qa.mjs:1004`) has `environment`,
  `states[]`, `functional[]`, `baseline`, `summary`; `screenshots/<state>.png` + sha256/bytes
  fill `report.json`; `baseline.json` (`tempo.visual-qa.baseline.v1`) holds current hashes.
  Compare `identical/changed/added/removed` with `scripts/visual/baseline.json`;
  `--strict-baseline` fails on any diff (3D SwiftShader pixels can vary - state it).
- Matrix: 1600x1000 + 390x844 light/dark + reduced-motion; add 320x568, forced-colors and
  200% zoom states in `STATES`/`acceptance.json` for UI changes (cited head `run_qa.mjs:171-191`
  covers 1600x1000, 390x844 and reduced-motion).
- Gate: exit 0, `summary.ok=true`, states/functional all passed, `axeSerious=0`,
  `axeCritical=0` (or documented allowlist, e.g. TowerRPG `label-content-name-mismatch`),
  `consoleErrors=0`, `pageErrors=0`, `remoteRequests=[]`, no horizontal overflow
  (`scripts/visual/run_qa.mjs:456-482`). axe runs locally from `scripts/visual/vendor/axe.min.js`
  via `page.addScriptTag` (`run_qa.mjs:206`); no remote fonts/images/scripts. PR evidence:
  command, exit code, summary line, report path + sha256, screenshot dir, baseline diff, allowlist.

## Proven run (chess-trainer 2a6286e)
```sh
cd scripts/visual && env -u DISPLAY node run_qa.mjs --out /home/user/projects/agents/agents/generalist/artifacts/chess-trainer-wave1-closeout/qa
```
Exit 0; `"ok": true`, states 15/15, functional 6/6, screenshots 15, `axeSerious: 0`,
`axeCritical: 0`, `axeModerate: 0`, `axeMinor: 0`, `consoleErrors: 0`, `pageErrors: 0`,
`remoteRequests: []` (report: `agents/generalist/artifacts/chess-trainer-wave1-closeout/qa/report.json`).

## Pitfalls
- `--out` resolves against project ROOT (`run_qa.mjs:45`); use an absolute path outside it. Never
  commit `out/` or `node_modules/`; no raw logs/secrets. A failed state writes `<state>-error.png` and exits 1; fix the app or state/allowlist, never drop axe.
