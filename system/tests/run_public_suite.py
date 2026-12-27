"""Run the full public-mirror test suite.

The public tree is an output-only projection of the private repository.  Every
test discovered here must pass; the one public-mode invariant in
``test_actions_policy`` skips itself visibly, and there is no exclusion list.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def selected_suite() -> unittest.TestSuite:
    loader = unittest.TestLoader()
    return loader.discover(str(HERE), top_level_dir=str(HERE))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    verbosity = 2 if "-v" in argv else 1
    runner = unittest.TextTestRunner(verbosity=verbosity)
    result = runner.run(selected_suite())
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
