"""Tests for {{slug}}. Run: python3 -m unittest discover -s tests -v"""

import unittest

from {{module}} import greet


class GreetTests(unittest.TestCase):
    def test_default(self) -> None:
        self.assertEqual(greet(), "hello, world")

    def test_named(self) -> None:
        self.assertEqual(greet("agents"), "hello, agents")


if __name__ == "__main__":
    unittest.main()
