---
skill: visual-a11y-qa-run
agent: frontend
surface: shared
trigger: Local headless-Chromium visual and accessibility QA - one command starts the app, captures screenshots at desktop/mobile light and dark, runs vendored axe and fails on serious/critical findings, remote requests or console errors.
when-to-load: A UI, CSS, template or interaction change needs screenshots, axe evidence, keyboard/focus checks or baseline comparison before review or merge.
---

Subject: Run headless Chromium visual and accessibility QA before review

Body: For a UI, CSS, template or interaction change, run the local visual qa harness with playwright-core, cached chromium_headless_shell-1148 and vendored axe to capture desktop/mobile screenshots, baseline diffs and accessibility evidence with zero serious critical findings, remote requests or console errors before merge.
