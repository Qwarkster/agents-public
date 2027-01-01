# Org config keys

## `prompt.preflight_bytes`

Non-negative integer byte budget, default `1200` when the key is absent (shipped
`1200`). Caps the volatile `# Preflight context` prompt block, which carries the
message's project checkout/worktree paths, the queue counts for
`needs_input,dead,queued`, a cached open/ready PR count for the message's
project (from `runtime/pr-status.json`, written by `agentsctl pr status`;
omitted when absent), and a `<=10`-line CLI recipe cheat-sheet read from
`system/agentsctl/tool_recipes.json`. No GitHub call runs during prompt
assembly. Over-budget content is truncated deterministically at a UTF-8
boundary with a `… (truncated)` marker; `0` omits the block. The same budget is
passed to the prompt builder v2 composer so `AGENTS_PROMPT_BUILDER_V2` off/on
stay byte-identical. The `prompt.assembled` trace/meta records
`preflight_bytes` and `preflight_cap`.

## `memory.journal_digest_days`

Integer, default `0` (off; unset behaves like `0`).

Journals whose ISO-named day is older than this many days collapse into one
derived digest entry per agent-day for search/prompt selection. The entry keeps
the source date and reports as `key=journal.<day>`. Digests are cached next to
the journal in `digests.json` and rebuilt only when the source file's mtime or
size changes; raw journal markdown is never rewritten or deleted.

Digesting is wired into automatic memory gardening, so a value such as `7`
rolls journals older than a week on the next garden pass. Durable outcomes
still promote as facts through the garden consensus path.

## `stop_policy.notice_in_prompt`

Boolean, default `false`.

Job-mode runs (the default runner) read one prompt on stdin and the runner then
closes the pipe, so the mid-run `session.warning` events that announce the turn
budget (`stop_policy.turn_budget`, warned at N-2 turns) and the loop guard never
reach the model. Those events are recorded with `delivery="trace_only"` so
triage can tell "warned" from "told"; only the ACP runner can inject a notice
(`delivery="steer"`). With this key on, `prompts.build_prompt` appends a short
`# Limits` block naming both caps, which is the notice a job-mode run actually
receives. It sits in the volatile prompt tail, after the cache breakpoint, so
the cache-stable prefix and its hit rate are unchanged. The
`prompt.assembled` trace line records `limits_bytes`,
`limits_turn_budget` and `limits_repeat_calls` when the block was delivered.

Precedence: this key, then `AGENTS_STOP_NOTICE_IN_PROMPT`; only `1`/`true`
enable it, so a typo cannot switch it on silently. Turning it off restores the
previous prompt bytes.

## Site registry override (`AGENTS_ORG_CONFIG`)

The shipped `org.json` is the **default registry** (what home loads). A host that
sets `AGENTS_ORG_CONFIG` in `copilot.env` loads that file instead — it *replaces*
the shipped `agents` and `projects` blocks, there is no merge. Schedules live in
their own store: the shipped `system/config/schedules.json`, or the sibling
`schedules.json` of the effective org config (`AGENTS_SCHEDULES_CONFIG` names
another path). A legacy inline `schedules` block in the org config is still read
when no sibling store exists, which keeps older host overlays loading; a host
schedule store replaces the whole list, so office disables
`sched_self_improvement` there.

Consequences for PR triage:

- `agentsctl pr status --project <slug>` resolves slugs against the **effective**
  registry, not this file. On office that is
  `~/.config/agents/org.office.json` (`agents-local`, `upstream-app`,
  `showcase-local`); the seven
  home projects in this file (`creators`, `circuits`, `snake`, `showcase`,
  `breakout`, `lunar-lander`, `retro-weather`) are not unknown or retired — they
  are simply not registered at office, so home remains the site that triages them.
- To check the source of truth before triaging, read the override path rather
  than this file:

  ```bash
  grep AGENTS_ORG_CONFIG copilot.env
  python3 -c 'import json,os; d=json.load(open(os.environ.get("AGENTS_ORG_CONFIG") or "system/config/org.json")); print(sorted(d["projects"]))'
  ```

- Registering a project on a site whose checkout does not exist there makes
  `pr status` fall back to the org root checkout (reported explicitly as of
  #534), so only add a project to a site registry when that host can check it out.

## Host-local project repo overrides (`AGENTS_PROJECT_REPOS`)

After the public-conversion privacy scrub the tracked `projects.*.repo` values
are placeholders (`example-org/<slug>`). The real private `owner/name` must not
return to the tracked registry, so a host restores its real repos in a
host-local map instead:

```json
{"minecraft": "owner/minecraft", "delve": "owner/delve"}
```

- Default path: `<org home>/runtime/config/project-repos.json`, which is
  gitignored runtime state. `AGENTS_PROJECT_REPOS` in `copilot.env` (or the
  ambient environment) points at another file; a relative value resolves
  against the org home.
- `Org.load` applies the map after parsing `projects`, so `pr status`,
  `pr has-work`, the scheduler, the panel and the supervisor all see the real
  repos. The tracked `org.json` stays scrubbed and site-neutral.
- Only a blank or `example-org/<slug>` placeholder repo is replaced: a real
  repo already named in the tracked registry stays, so the map never silently
  retargets a project the registry registers explicitly. An unknown slug is
  ignored with a warning, so a host map that gained a project before its
  tracked registry entry deployed cannot fail `Org.load` (and a scheduler
  job); a malformed file or a value that is not `owner/name` still fails
  `Org.load` loudly.
- Missing file means no override; the tracked registry stays authoritative.

## Site-owned projects: `path` and `workspace.extra_dirs`

A project whose `site` is another host (`"site": "office"`) must not carry a
local `path` in this file, because the shipped registry is what home loads:
`workdir()` would resolve a checkout home cannot see, and `pr status`/worktree
would report or fall back on a phantom directory. Leave `path` unset for
another site's project; that site's `AGENTS_ORG_CONFIG` registry supplies its
own checkout path. (`upstream-app` is the production entry at office; since the
human directive of 2026-12-19 the home checkout is the separate
`upstream-app-home` entry, site `home`, `path` `../UpstreamApp`, per
`msg_17976955020881474d7`, which supersedes the 2026-11-23 office-only
test/no-home directive. During the 2026-12-23 office closure handoff
(`msg_17980365864835d08da`) home owns OT-Python PR triage and merges to
`nextdev`, so the entry has `pr_triage: true`, no `exclusive_window`, and lead
`pm`; a host's `runtime/config/project-repos.json` restores the real
`Qwarkster/OT-Python` repo behind the scrubbed placeholder, and the real home
checkout is supplied by a host alias or site-local registry so the scrubbed
directory name never returns to tracked config.)

**Checkout-relative paths keep this file site-neutral.** A relative project
`path`, `workspace.extra_dirs` entry, `disk.roots` entry or `disk.project_root`
resolves against the org home (the checkout root), so the shipped registry uses
`../<slug>` / `..` instead of a host-absolute path such as `/home/user/...`.
Do not add host-absolute home paths to tracked config; put them in a site
registry (`AGENTS_ORG_CONFIG`) or host-local environment override instead.
`build_cache` paths may use `~` and are expanded per host.
A project inferred from message text never attaches the org repo itself and
never fail-fasts on a missing checkout: org-tooling mail addressed to `ops` or
`main` runs in the org root even when a project checkout path is broken. An
explicit `project` dispatch still runs the missing-checkout preflight.

For the same reason `workspace.extra_dirs` lists only directories that exist on
the host loading this file. It is host-global, not per caller, so a grant for
another site's checkout is an empty, misleading sandbox permission — drop it
rather than leaving a placeholder.

## `mcp_config` and the managed MCP policy

`agents.<name>.mcp_config` is passed to the CLI as
`--additional-mcp-config @<path>` (`runner._mcp_args`). Two things must both be
true for the lane to see those tools, and only one of them is under our control:

1. the config path resolves and the server starts (ours), and
2. the managed Copilot policy allows the server (not ours).

On this host (office, office-host) every non-builtin server is rejected. The run
log records it once at session start:

```json
{"type":"session.warning","data":{"warningType":"mcp","message":"2 MCP servers were blocked by policy: 'browser-use', 'upstream_lookup' (Could not verify server against any configured registry)"}}
```

The server name appearing in that message proves the wiring worked — the config
was read and the name reached the policy check; the server process never starts,
so none of its tools enter the tool surface. Restarting the supervisor or
changing the release does not affect it. Measured 2026-11-27 on build `8c997d3`
(run `run_1795789761885a9edaa`, `agents.upstream_search` → `upstream_lookup`), and the same
block hits `browser-use` in ~676 earlier runs.

Diagnosis rule: if a lane's expected MCP tools are missing but the block-list
message names them, stop — it is policy, not a stale build, a relative-path
bug or a broken server. Verify the server itself with a direct stdio handshake
(`system/tests/test_upstream_lookup_mcp.py` does exactly that); a handshake passing
does **not** mean the lane gets the tools.

Before concluding that policy is the block, check the entitlement cache: a
stale `~/.cache/copilot/copilot-user-cache.json` can hold
`subscription_ended=true` / `is_mcp_enabled=false` and make the CLI report the
organization-policy denial even when no policy exists. On 2026-11-27 that stale
cache was the **root cause**; deleting it (keyed `v1:<token-sha>`) makes the next
entitlement fetch return `monthly_subscriber_quota` / `is_mcp_enabled=true` and
the server attaches. Clearing it does not by itself make a *headless* lane usable
— that needs tool pre-approval (below). The `404: no configured policy` and
`fetch skipped: no authenticated GitHub host available` lines are informational
and are not gates.

Only an administrator can allow a server in the org/enterprise MCP registry
(`copilot` docs, *MCP Servers → Organization policy*), and that is only relevant
if a live policy fetch *succeeds* and a server is still refused. Even with a
server attached, a headless lane needs each MCP tool pre-approved (`--allow-tool
<server>(<tool>)` or `<server>`); without it every call returns `Permission
denied because no interactive user response was available`. Until a lane has
that pre-approval, a lane that needs deterministic lookups on this host must get
them another way: the caller performs the lookup and passes results in the
prompt, or the lane reaches an endpoint with the allowed `url` tool.

## Pre-approving MCP tools for a headless lane

Once the managed policy allows the server (2026-11-27, after the entitlement
cache was cleared) the tools attach, but a `-p` run still cannot answer a
permission prompt: `copilot help permissions` states that non-interactive runs
deny "tool requests that no allow rule (or `--assisted-approval`) approves", and
the failure reads `Permission denied because no interactive user response was
available`. The rule syntax for an MCP tool is `<server>(<tool>)`, using the
`mcpServers` key from the config file (`upstream_lookup`), not the display name
(`upstream_lookup-record_last_order`) and not `SERVER_INFO.name` (`upstream-lookup`).

The form is a per-tool rule in the lane's `allow` list
(`agents.upstream_search.allow` in the office site registry carries the four
`upstream_lookup(<tool>)` entries after the coarse `read`/`url` grants).
`runner._permission_args` forwards each `allow`
entry verbatim as `--allow-tool <rule>`, so the grant is config-only. An earlier
revision also repeated the same four rules in `agents.<name>.extra_args`; that
block was redundant (argv carried each rule twice) and was removed — do not
re-add it. Deny rules still win over these allow rules either way. The
supervisor reloads `org.json` when its mtime changes
(`supervisor.reload_org_if_changed`), so no restart is needed; a private worktree
edit does not touch the live file.

**The lane is office-only.** Home's tracked `system/config/org.json` registers
neither `agents.upstream_search` nor `external_callers.upstream-app`, and
`system/config/upstream_search_mcp.json` is not tracked at home (removed 2026-11-29,
incident `incident.private-data-in-home-repo-2026-11-29`). That is unchanged
by the 2026-12-19 home directive, which adds only the `upstream-app-home`
development checkout entry. The block above therefore lives only in the office
site registry, which replaces the shipped config instead of merging with it
(`AGENTS_ORG_CONFIG`, `~/.config/agents/org.office.json` on office).

Proof: run `run_17957948595000e6d52` (msg_179579485732153104d) executed
`upstream_lookup-record_last_order('<redacted>')` headlessly and returned SO <redacted> for
*<redacted>* (id <redacted>; *<redacted>*, id <redacted>, also matches). Values
are redacted because the run touched real UpstreamService data.

## Per-lane CLI version trial (`agents.<name>.cli_version`)

`system/config/copilot-version.txt` is one global pin, checked by
`./agentsctl health` and CI (`system/tools/check_cli_pin.py`). The pin does not
select a binary: with no lane the runner launches `Settings.copilot_bin` —
`AGENTS_COPILOT_BIN` when set, otherwise `copilot` on `PATH` — and the launcher
resolves its payload from the shared `~/.cache/copilot/pkg` cache, where a newer
payload wins. The pin is therefore a reviewed **trailing record** of what the
fleet runs: a newer payload reports `ok` with a note to refresh the pin, and only
a host *older* than the pin fails `cli_version`. Refresh it by bumping the pin in
a reviewed PR; a bounded A/B trial can instead name a version on one agent:

```json
"ops": { "cli_version": "1.0.118-2" }
```

`runner.cli_bin` resolves that lane to
`<versions root>/<version>/node_modules/.bin/copilot`, where the versions root
is `<org home>/runtime/cli` unless `AGENTS_CLI_VERSIONS_DIR` overrides it. The
install is one npm prefix per version, so nothing is replaced and no lane can
drift:

```bash
npm install --prefix "$HOME/projects/agents/runtime/cli/1.0.118-2" \
  --no-audit --no-fund @github/copilot@1.0.118-2
```

Every agent without `cli_version` keeps the host launcher
(`AGENTS_COPILOT_BIN`, else `copilot` on `PATH`), so adding one lane does not
change the rest of the fleet and removing the key reverts to that launcher. A
missing install is **not** a silent
fallback: the lane's runs fail with `copilot binary not found: <path>`, and
`./agentsctl health` reports a failed `cli-lanes` check naming the install
command. That is deliberate — measuring a trial on the old build would corrupt
the comparison.

Revert is config-only: remove the `cli_version` key from that agent, reload
(`./agentsctl update` on a host that follows main, or wait for the supervisor's
mtime reload) and confirm `agentsctl health` shows `cli-lanes ok ... no per-lane
CLI override`. The installed version directory can stay for a later trial or be
removed with `rm -rf <versions root>/<version>`.

Installed versions under the versions root are pruned automatically by
`./agentsctl prune` (and the supervisor's daily retention cycle): only the pinned
current version plus the newest `retention.cli_versions.keep_previous` installs
(default 3) are kept. A version named by any agent's `cli_version` is always kept
and the prune report warns when it falls outside that window. Override the keep
count with `retention.cli_versions.keep_previous` in org.json or the
`AGENTS_CLI_KEEP_PREVIOUS` env var (`0` keeps only the pin and agent pins).
Use `./agentsctl prune --dry-run --json` to see the planned `cli_versions`
removals without deleting anything.

CI (`system/tools/check_cli_pin.py`) validates that every override is a version
string; the global pin stays a stable `X.Y.Z`.

## `disk`

Host disk monitoring defaults merged with the `AGENTS_DISK_*` environment variables:

```json
"disk": {
  "roots": [".."],
  "warn_free_percent": 20, "warn_free_gib": 20,
  "fail_free_percent": 10, "fail_free_gib": 10,
  "project_root": "..",
  "entry_cap_gib": 50,
  "growth_ratio": 0.5, "growth_delta_gib": 10, "growth_min_gib": 0.0625,
  "max_depth": 4, "top": 5, "scan_min_interval_s": 21600
}
```

Relative `roots` / `project_root` values resolve against the org home, like
project paths. `roots` feeds the cheap `statvfs` check in `./agentsctl health` (and
`./agentsctl disk space`): warn below either warn threshold, fail below either
fail threshold, with the stricter of percent or absolute GiB winning. The
`project_root` scan runs only in the zero-LLM maintenance tick (or explicit
`./agentsctl disk growth --force`): it measures immediate children and
`*.worktrees` / `*-worktrees` children to `max_depth`, stores the sample in
`runtime/disk-monitor.json`, and flags consumers at or above `entry_cap_gib` or
growing by `growth_ratio` (with at least `growth_min_gib` delta) or
`growth_delta_gib` since the previous sample. Alerts go through
`notifier.alert_once` and include the top offenders; keys stay stable while the
severity and offender set are unchanged so steady state does not re-alert.

## `sched_plan_tick` and project plans

Project plans are plan markdown documents in registered project checkouts whose
active/inactive/ignored state lives in the site-local `runtime/plans.json`
store (atomic temp-file + `os.replace`; discovered plans default to `inactive`).
Discovery: `PLAN.md`/`PLANS.md`/`ROADMAP.md` at the project root or under
`docs/`; any markdown directly under `docs/plans/` or `plans/`; and root or
`docs/` markdown whose filename carries a `plan`/`plans`/`roadmap` token.
Humans pin/ignore plans with `./agentsctl plan register` and
`./agentsctl plan set <plan-id> --state active|inactive|ignored` (or `plan
ignore`). The dashboard reads/writes them through `GET /api/projects/plans`
and same-origin `POST /api/projects/plans/state` with body
`{"plan": "<project>:<path>", "state": "active"|"inactive"|"ignored"}`.

`sched_plan_tick` (`system/config/schedules.json`) is the 20m `pm` `Plan tick`
(guard `./agentsctl plan has-work --lead pm --skip-queued`) that ensures every
active plan has a covering queued/claimed/running task (deferred/gated queued
tasks count) or creates/revives the next task to advance it; inactive and
ignored plans are ignored. The guard exits 0 only when an active plan is
uncovered and skips while a plan-tick task is in flight; every evaluation audits
`plan.has_work`, and `./agentsctl plan record` writes `plan.tick.record` plus a
`runtime/usage/plan_tick.jsonl` metrics line for each handled plan.

## `pr_events` (event-driven PR triage)

```json
"pr_events": { "enabled": true, "dedupe_seconds": 300 }
```

A PR submission event (`opened`, `reopened`, `synchronize`,
`ready_for_review`) starts the next merge-process step promptly instead of
waiting up to 20m for `sched_pr_triage` (`every: 20m`, guard
`./agentsctl pr has-work --lead pm --skip-queued`, which skips a slot while `pm`
already has a queued or running PR-triage task for this site). The scheduled
tick stays enabled as the fallback backstop; `"enabled": false` turns only the
event trigger off and leaves the tick in place.

Entry points:

```bash
# GitHub pull_request webhook payload (X-GitHub-Event: pull_request)
./agentsctl pr event --payload-file event.json --json

# Flat form for a local caller or script
./agentsctl pr event --project <slug> --pr <n> --action opened --sha <sha> \
  --repo <owner/name> --url <url> --json
```

The HTTP panel exposes the same handler at `POST /api/pr/events` (aliases
`/api/pr-events`, `/api/github/events`). A GitHub delivery authenticates with
`X-Hub-Signature-256` using `GITHUB_WEBHOOK_SECRET` (or
`AGENTS_PR_EVENT_SECRET`); a loopback caller or a valid panel token is also
accepted. Missing or invalid credentials are `401`.

Dispatch rules:

- The recipient is `pm`; projects whose `lead` is set to another agent,
  projects with `pr_triage: false` and projects owned by another site are skipped.
- One event enqueues one `task` (category `triage`, sender `pr-event`) whose
  body names `./agentsctl pr status --project <slug> --json`. The event never
  evaluates readiness or merges: pm still merges only what the unchanged merge
  policy allows (no auto-merge bypass).
- Dedupe: an exact `X-GitHub-Delivery` id replays its stored idempotency key;
  an in-flight task for the same PR, or an in-flight broad triage task covering
  the project (including the scheduled tick), absorbs the event; a finished
  triage task naming the same project/PR within `dedupe_seconds` absorbs it.
  A recently finished broad tick is not counted, so a newly opened PR is not
  made to wait for the next 20m backstop tick.
- Rolling out the wording to `org/WORKFLOWS.md` is owned by `resources`; this
  file documents the system-side knob only.
