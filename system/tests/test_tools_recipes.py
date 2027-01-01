"""SI-050 tool-recipe catalog: index contract and advisory lint tests.

Run with:  python3 -m unittest system.tests.test_tools_recipes -v
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, tools  # noqa: E402


def _capture(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class CatalogTests(unittest.TestCase):
    def test_checked_in_catalog_is_valid_and_seeded(self) -> None:
        recipes = tools.load_recipes()
        self.assertGreaterEqual(len(recipes), 10)
        ids = [recipe["id"] for recipe in recipes]
        self.assertEqual(len(ids), len(set(ids)))
        for recipe in recipes:
            for field in tools.REQUIRED_FIELDS:
                self.assertTrue(recipe[field].strip(), f"{recipe['id']} missing {field}")
            self.assertIn("when", recipe)
            self.assertNotIn("\n", recipe["when"], "when-to-use must be one line")
            self.assertNotIn("\n", recipe["command"], "one command per recipe")

    def test_index_renders_every_recipe_with_one_command(self) -> None:
        recipes = tools.load_recipes()
        text = tools.render_index(recipes)
        for recipe in recipes:
            self.assertIn(recipe["id"], text)
            self.assertIn(recipe["command"], text)
        payload = tools.index_payload(recipes)
        self.assertEqual(payload["count"], len(recipes))
        self.assertEqual(payload["version"], tools.CATALOG_VERSION)

    def test_area_filter(self) -> None:
        recipes = tools.load_recipes()
        payload = tools.index_payload(recipes, "email")
        self.assertTrue(payload["recipes"])
        self.assertTrue(all(r["area"] == "email" for r in payload["recipes"]))
        self.assertEqual(tools.render_index(recipes, "no-such-area"), "no recipes in area no-such-area")

    def test_invalid_catalogs_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases = {
                "bad-json.json": "{not json",
                "bad-version.json": json.dumps({"version": 9, "recipes": []}),
                "empty.json": json.dumps({"version": 1, "recipes": []}),
                "missing.json": json.dumps(
                    {"version": 1, "recipes": [{"id": "x", "area": "a", "when": "w"}]}
                ),
                "dupe.json": json.dumps(
                    {
                        "version": 1,
                        "recipes": [
                            {"id": "x", "area": "a", "when": "w", "command": "c",
                             "output": "o", "source": "s"},
                            {"id": "x", "area": "a", "when": "w", "command": "c",
                             "output": "o", "source": "s"},
                        ],
                    }
                ),
            }
            for name, body in cases.items():
                path = base / name
                path.write_text(body, encoding="utf-8")
                with self.assertRaises(tools.RecipeError, msg=name):
                    tools.load_recipes(path)

    def test_missing_catalog_is_a_recipe_error(self) -> None:
        with self.assertRaises(tools.RecipeError):
            tools.load_recipes("/nonexistent/tool_recipes.json")


class CheatSheetTests(unittest.TestCase):
    def test_cheat_sheet_recipes_are_catalogued(self) -> None:
        recipes = tools.load_recipes()
        ids = {recipe["id"] for recipe in recipes}
        for rid in (
            "finish",
            "backlog-add",
            "outbox-send",
            "worktree-private",
            "artifact-add",
            "artifact-deliver",
        ):
            self.assertIn(rid, ids)
        commands = tools.cheat_sheet(recipes)
        by_id = {recipe["id"]: recipe for recipe in recipes}
        self.assertLessEqual(len(commands), 10)
        self.assertEqual(
            commands,
            [by_id[rid]["command"] for rid in tools.CHEAT_SHEET_RECIPE_IDS],
        )

    def test_every_cheat_sheet_command_exists_in_cli_ref(self) -> None:
        commands = tools.cheat_sheet(tools.load_recipes())
        self.assertTrue(commands)
        ref = (
            Path(__file__).resolve().parents[2] / "docs" / "cli-ref.md"
        ).read_text(encoding="utf-8")
        rows = {}
        for line in ref.splitlines():
            if line.startswith("| `"):
                cells = [cell.strip() for cell in line.split("|")]
                if len(cells) >= 3 and cells[1].startswith("`"):
                    rows[cells[1].strip("`")] = line
        for command in commands:
            self.assertTrue(command.startswith("./agentsctl "), command)
            parts = command.split()
            verb = parts[1]
            self.assertIn(verb, rows, f"cli-ref has no {verb} row for {command}")
            if len(parts) > 2 and not parts[2].startswith("-"):
                sub = parts[2]
                self.assertIn(
                    f"`{sub}`",
                    rows[verb],
                    f"cli-ref missing {verb} {sub} for {command}",
                )


class LintTests(unittest.TestCase):
    def test_flags_scriptlet_where_a_recipe_exists(self) -> None:
        findings = tools.lint_text(
            "use `gh pr list --json number,title` to check status", tools.load_recipes()
        )
        self.assertEqual([finding["recipe"] for finding in findings], ["pr-status"])
        self.assertIn("./agentsctl pr status", findings[0]["suggested"])

    def test_does_not_flag_the_catalogued_command(self) -> None:
        text = "run `./agentsctl pr status --project agents --json` and add `SI-050`"
        self.assertEqual(tools.lint_text(text, tools.load_recipes()), [])

    def test_plain_prose_is_ignored(self) -> None:
        self.assertEqual(tools.lint_text("gh pr list is a thing", tools.load_recipes()), [])

    def test_reports_per_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handoff = root / "result.json"
            handoff.write_text(
                json.dumps(
                    {
                        "summary": "checked `gh pr checks 42`",
                        "next_actions": [{"body": "then `git worktree add ../x`"}],
                    }
                ),
                encoding="utf-8",
            )
            report = tools.lint_paths([str(handoff)], root)
            self.assertFalse(report["clean"])
            self.assertEqual(report["count"], 2)
            recipes = {finding["recipe"] for finding in report["findings"]}
            self.assertEqual(recipes, {"pr-status", "worktree-ensure"})
            self.assertTrue(all(finding["file"] == str(handoff) for finding in report["findings"]))
            self.assertIn("advisory", tools.render_lint(report))

    def test_clean_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "handoff.md").write_text("use ./agentsctl digest --json", encoding="utf-8")
            report = tools.lint_paths([str(root)], root)
            self.assertTrue(report["clean"])
            self.assertEqual(report["count"], 0)
            self.assertIn("clean", tools.render_lint(report))


class CliTests(unittest.TestCase):
    def test_tools_index_json_is_read_only_and_needs_no_home(self) -> None:
        code, out, err = _capture(["tools", "index", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertGreaterEqual(payload["count"], 10)
        self.assertIn("recipes", payload)

    def test_tools_index_text_and_area(self) -> None:
        code, out, err = _capture(["tools", "index", "--area", "email"])
        self.assertEqual(code, 0, err)
        self.assertIn("outbox-loopback", out)
        self.assertNotIn("pr-status", out)

    def test_lint_is_advisory_by_default_and_strict_opts_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            handoff = Path(tmp) / "handoff.txt"
            handoff.write_text("ran `gh pr view 7 --json state`", encoding="utf-8")
            code, out, _ = _capture(["tools", "lint", "--path", str(handoff)])
            self.assertEqual(code, 0)
            self.assertIn("advisory", out)
            code, out, _ = _capture(["tools", "lint", "--path", str(handoff), "--strict", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["count"], 1)

    def test_lint_exits_zero_when_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            handoff = Path(tmp) / "handoff.txt"
            handoff.write_text("ran ./agentsctl digest --json", encoding="utf-8")
            code, out, _ = _capture(["tools", "lint", "--path", str(handoff), "--strict"])
            self.assertEqual(code, 0)
            self.assertIn("clean", out)

    def test_bad_catalog_path_exits_two(self) -> None:
        code, _, err = _capture(["tools", "index", "--catalog", "/nonexistent/x.json"])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)


if __name__ == "__main__":
    unittest.main()
