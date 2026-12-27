# Tools inventory API contract (`GET /api/tools`)

Read-only JSON inventory backing the web panel's Tools view. `GET /api/capabilities`
is an alias for the same handler. It is gated by the same panel auth as every other
`GET /api/*` endpoint (loopback is trusted; LAN peers need the panel token).

## Sources

Assembled per request from checked-in files only (re-read on every request, no cache):

| Source | Path | Notes |
|---|---|---|
| Role index | `org/CAPABILITIES.md` | Markdown table: Agent, Role, Type, Summary, Full sheet |
| Capability sheets | `agents/<name>/CAPABILITIES.md` | Canonical path built from the validated agent name; symlinks and traversal are refused |
| Tool recipes | `system/agentsctl/tool_recipes.json` | Same validated catalog as `./agentsctl tools index --json` |

No database, runtime state, git, environment or credential files are read. Markdown is
rendered with the same closed-set renderer as `/api/project-doc` (raw HTML is escaped).

## Query

`GET /api/tools[?area=<recipe-area>]`

`area` filters recipes exactly like `./agentsctl tools index --area <area> --json`; roles are
unaffected. An unknown area returns `count: 0` and `recipes: []`.

## Response

Top-level keys are stable even when a source is missing or invalid:

```json
{
  "ok": true,
  "api_version": 1,
  "version": 1,
  "source": "org/CAPABILITIES.md; agents/<name>/CAPABILITIES.md; system/agentsctl/tool_recipes.json",
  "sources": {
    "index": "org/CAPABILITIES.md",
    "sheets": "agents/<name>/CAPABILITIES.md",
    "recipes": "system/agentsctl/tool_recipes.json"
  },
  "area": null,
  "count": 24,
  "role_count": 12,
  "roles": [
    {
      "name": "ops",
      "role": "Org infrastructure engineer",
      "type": "Specialist worker",
      "summary": "Maintains ...",
      "sheet": "agents/ops/CAPABILITIES.md",
      "source": "agents/ops/CAPABILITIES.md",
      "available": true,
      "truncated": false,
      "error": "",
      "preamble": "<p><strong>Role:</strong> ...</p>",
      "capabilities": [
        {"key": "what", "title": "What I do", "html": "<ul>...</ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul>...</ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul>...</ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul>...</ul>"}
      ]
    }
  ],
  "recipes": [
    {
      "id": "digest",
      "area": "orientation",
      "when": "Start a run or report: ...",
      "command": "./agentsctl digest --json",
      "output": "one JSON object: ...",
      "source": "org/WORKFLOWS.md#digest; shared memory SI-045",
      "detect": ["gh issue list"]
    }
  ],
  "errors": []
}
```

- `version`, `area`, `count` and `recipes` mirror `./agentsctl tools index --json`;
  `count` is the number of selected recipes. `role_count` is the number of role rows.
- Each role's `capabilities` is a list of rendered level-2 sheet sections. `key` is one of
  `what` (What I do / Purpose), `tools` (Skills and tools / Allowed actions), `boundaries`
  (Boundaries / Non-goals), `handoffs` (Hand off to) or `extra`. `preamble` is the rendered
  sheet text before the first level-2 heading, without its title `<h1>`.
- A missing or rejected sheet keeps the role row with `available: false`, `error` naming the
  sheet path, empty `preamble` and `capabilities: []`.
- `errors` lists source-level problems (`org/CAPABILITIES.md` missing/unparseable or the
  recipe catalog missing/invalid); the endpoint still returns `200` with the remaining
  sources and the same keys. Per-role sheet problems stay on the role row.
- Sheet text is capped by the project-doc read limit (`truncated: true` when hit).

## Frontend mapping

The Tools panel can replace its 13 `/api/project-doc` calls plus bundled recipe snapshot
with one `GET /api/tools` request:

- role metadata `name`, `role`, `type`, `summary`, `sheet` matches the bundled snapshot;
- `capabilities` replaces the panel's `sections` array (`key`/`title`/`html` identical);
- `preamble` matches the sheet preamble; `available === false` maps to the panel's
  sheet-error state using `error`;
- `recipes` is the live tool-recipe catalog, including `detect`.

## Tests

```bash
python3 -m unittest system.tests.test_web_tools -v
```
