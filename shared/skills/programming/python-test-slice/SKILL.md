---
name: python-test-slice
description: Add one focused unittest to an existing Python test file and run only that slice before the full suite. Load when a fix needs a regression test or the suite is too slow to iterate.
when-to-load: A Python change needs a regression test, or you want a fast targeted loop before a broad suite run.
inputs: Target module path, the behaviour to pin, the repo test directory.
outputs: A new or extended test case, the exact commands run, and their pass/fail summary lines.
triggers:
  keywords: ["unittest", "unit test", "regression test", "test slice", "targeted test"]
paths:
  - "**/tests/**/*.py"
  - "**/test_*.py"
---

# Python test slice

1. Find the nearest existing test file and extend it; do not add a new file or a
   new test framework.

   ```bash
   ls system/tests | grep -i <area>
   grep -n "def test_" system/tests/test_<area>.py | head
   ```

2. Write one test that fails before your change and passes after. Pin observable
   behaviour, not private call order or log text.
3. Iterate on that single case:

   ```bash
   python3 -m unittest system.tests.test_<area>.Test<Class>.test_<case> -v
   ```

4. Run the file, then the directory when the change is risky:

   ```bash
   python3 -m unittest system.tests.test_<area> -v
   ```

5. Paste the command and the `OK`/`FAILED` line in the PR body. A skipped test is
   not evidence: state the skip count instead of claiming a pass.
6. Never weaken an assertion to make a red test green, and do not add tests only
   to raise a coverage number.

Example: `system/tests/test_prompt_skills.py` gains
`test_index_line_per_skill`; the single-case run and the file run both end in `OK`.
