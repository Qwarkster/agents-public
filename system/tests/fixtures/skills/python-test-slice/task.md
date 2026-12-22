---
skill: python-test-slice
agent: implementer
surface: shared
trigger: Add one focused unittest to an existing Python test file and run only that slice before the full suite. Load when a fix needs a regression test or the suite is too slow to iterate.
when-to-load: A Python change needs a regression test, or you want a fast targeted loop before a broad suite run.
---

Subject: Add a focused Python regression unittest

Body: Add one focused unittest to an existing Python test file and run only that slice before the full suite, because the fix needs a regression test and the suite is too slow to iterate.
