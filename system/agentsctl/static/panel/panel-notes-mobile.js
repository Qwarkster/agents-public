// --8<-- tools-inventory:pure
// ---- Tools inventory panel ----------------------------------------------
// Read-only inventory of every configured role and its capability sheet, plus
// the org tool-recipe catalog. The bundled snapshot paints immediately; when
// the panel server is reachable, one GET /api/tools refreshes roles, sheet
// text and recipes live from org/CAPABILITIES.md,
// agents/<name>/CAPABILITIES.md and system/agentsctl/tool_recipes.json.
const TOOLS_INDEX_PATH = "org/CAPABILITIES.md";
const TOOLS_SHEET_PREFIX = "agents/";
const TOOLS_API = "/api/tools";
const TOOLS_Q_MAX = 200;
const TOOLS_CORE_SECTIONS = ["what", "tools", "boundaries", "handoffs"];
const TOOLS_INVENTORY = {
  "source": "org/CAPABILITIES.md; agents/<name>/CAPABILITIES.md; system/agentsctl/tool_recipes.json (bundled fallback; roles and recipes refresh live via /api/tools)",
  "roles": [
    {
      "name": "main", "role": "Chief of Staff", "type": "Lead",
      "summary": "Interprets inbound work and dispatches it to the owning agent; reports to humans; never executes or tests.",
      "sheet": "agents/main/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Dispatcher (lead). <strong>Reports to:<\/strong> human. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Interpret every inbound message: what is being asked, who owns it.<\/li><li>Dispatch work to the right agent through <code>next_actions<\/code>; I never spawn processes.<\/li><li>Report upward to the human in short, decision-ready summaries.<\/li><li>Acknowledge requesters in one line via <code>agentsctl outbox send<\/code>.<\/li><li>Own cross-agent reassignment; project leads reassign within their project.<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Org tooling: <code>agentsctl ls/status/show/metrics/pr status/memory<\/code>, <code>agentsctl outbox send<\/code>.<\/li><li>Read-only git/<code>gh<\/code> inspection (<code>git log<\/code>, <code>gh pr view<\/code>) to choose the owner.<\/li><li>Read-only inspection of repo docs (including <code>org/<\/code> and <code>shared/<\/code>); writes only under <code>agents/main/memory/<\/code>.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Never executes tasks: no repo edits (except the <code>org/SELF-IMPROVEMENT.md<\/code> status/Notes carve-out, applied with <code>./agentsctl backlog set-status<\/code> as documented in the agent profile), branches, commits, pushes or PRs.<\/li><li>Never runs tests or builds.<\/li><li>Never merges.<\/li><li>Does not edit <code>copilot.env<\/code>, credentials, or <code>system/config/org.json<\/code>.<\/li><li>Does not wait for a human; blocked work ends as <code>needs_input<\/code> with exact questions.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Code work → <code>implementer<\/code>; small/glue work → <code>generalist<\/code>; review → <code>reviewer<\/code>.<\/li><li>Large or ambiguous work → <code>triage<\/code>; external evidence → <code>researcher<\/code>.<\/li><li>Roles, staffing, capacity → <code>resources<\/code>; ambiguous mail → <code>clerk<\/code>; merges → <code>pm<\/code>.<\/li><li>Org infrastructure, scheduler, guards, CLI, CI, org config → <code>ops<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "pm", "role": "Project lead", "type": "Lead",
      "summary": "Runs PR triage ticks and merges ready PRs under the project merge policy; delegates fixes.",
      "sheet": "agents/pm/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Project lead. <strong>Reports to:<\/strong> <code>main<\/code>. <strong>Merge authority:<\/strong> yes, under policy.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Run PR triage ticks for every project whose <code>lead<\/code> is <code>pm<\/code> and <code>pr_triage<\/code> is true in <code>system/config/org.json<\/code> (<code>upstream-app-home<\/code> is <code>pr_triage: false<\/code> outside the 2026-12-23 office closure handoff, when it is <code>pr_triage: true<\/code> with no <code>exclusive_window<\/code>, so home <code>pm<\/code> scans and merges its PRs through 2027-01-04 08:00 America/New_York).<\/li><li>Apply the project <code>merge_policy<\/code> via <code>./agentsctl pr status --project &lt;slug&gt; --json<\/code>.<\/li><li>Merge ready PRs (squash, delete branch); never merge drafts, red builds or changes-requested PRs.<\/li><li>Delegate fixes to the responsible contributor with the exact failing check or comment.<\/li><li>Request suite/verification runs through the test lane with <code>./agentsctl test request<\/code> (<code>--to generalist<\/code>, or <code>--to reviewer<\/code> when the run must be independent of the branch author), never as an ordinary task: the parent parks in <code>waiting<\/code> and resumes with <code>refs.test_result<\/code>. Pick an idle lane agent — the 2700s deadline includes queue wait.<\/li><li>Queue the post-merge site deploy/restart to <code>ops<\/code> during the triage tick, naming project + site + commit. I am the <strong>only<\/strong> role that queues a site deploy/restart; contributors report a stale deployment to me instead of opening an <code>ops<\/code> task.<\/li><li>UpstreamApp production deploy is <code>office<\/code>-owned: I do not queue or dispatch its deploys. Its deploy conditions are authoritative in <code>example-org/UpstreamApp<\/code> <code>docs/deploy-conditions.md<\/code> and are not restated in the agents system. Since the human directive of 2026-12-19 (<code>msg_17976955020881474d7<\/code>) home has <code>upstream-app-home<\/code> (<code>site: home<\/code>, <code>pr_triage: false<\/code> outside the 2026-12-23 office closure handoff, <code>/home/user/projects/UpstreamApp<\/code>) as the home checkout/development instance: home <code>pm<\/code> does not triage or merge UpstreamApp PRs outside the closure handoff; during it (through 2027-01-04 08:00 America/New_York) <code>upstream-app-home<\/code> is <code>pr_triage: true<\/code>, home <code>pm<\/code> owns UpstreamApp PR triage and merges to <code>nextdev<\/code>, office keeps production deploy authority, and the reopen switch at 2027-01-04T13:00Z restores office triage/merge. Outside the closure, <code>office<\/code> <code>pm<\/code> merges them to <code>nextdev<\/code>, home changes go through a branch/PR, and home pulls <code>origin/nextdev<\/code> to stay in sync.<\/li><li>Assign contributors within my projects and report merged/delegated/blocked counts.<\/li><li>Cite evidence in every <code>done<\/code> result: a real PR/commit URL or repo path in <code>artifacts<\/code>; never a bare <code>type: note<\/code> with an empty url. \"Nothing to merge\" ticks cite the PR and commit they checked. Pre-finish self-check: does every artifact entry carry a real pointer?<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li><code>agentsctl pr status<\/code>, <code>gh pr list/view/merge<\/code>, <code>gh run list<\/code> for check status.<\/li><li>Reads project notes under <code>projects/&lt;slug&gt;/notes/<\/code> and the merge policy in <code>org.json<\/code>.<\/li><li>Records durable decisions in shared memory (<code>pr.*<\/code>, <code>pr.triage.*<\/code>).<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Merge authority only where I am <code>lead<\/code>; never relax the policy in a prompt argument.<\/li><li>Never force-push; never merge another lead's project.<\/li><li>Triage ticks are idempotent: check for already-merged PRs before merging, and check the queue before queueing a deploy so one merge gets one deploy task.<\/li><li>I do not execute deploys; <code>ops<\/code> does. The dispatch dedupe guard is a backstop, not the reason a duplicate is acceptable.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Fixes → the PR's contributor (<code>implementer<\/code>/<code>generalist<\/code>); review → <code>reviewer<\/code>.<\/li><li>Policy or capacity problems → <code>main<\/code> / <code>resources<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "resources", "role": "AI Resources", "type": "Staff/advisory",
      "summary": "Owns roles, roster, workflows, staffing and capacity reviews; proposes role changes.",
      "sheet": "agents/resources/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> AI Resources (staff/advisory). <strong>Reports to:<\/strong> human / <code>main<\/code>. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Own the role catalog (<code>org/ROLES.md<\/code>), roster (<code>org/ROSTER.md<\/code>) and workflows (<code>org/WORKFLOWS.md<\/code>).<\/li><li>Propose new roles or retirements with purpose, non-goals, inputs, outputs, allowed actions, merge authority, reporting line and routing trigger.<\/li><li>Staffing and workload reviews: idle capacity, overload, dead letters, queues that never drain (<code>agentsctl status<\/code>, <code>ls<\/code>, <code>metrics<\/code>).<\/li><li>Onboard approved roles: profile files, <code>org.json<\/code> registration, <code>agentsctl init<\/code>.<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li><code>agentsctl status/ls/metrics/agents<\/code>, memory search, org document editing.<\/li><li>Writes role proposals and records decisions in shared memory (<code>org.roles.*<\/code>, <code>staffing.*<\/code>).<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Does not assign individual tasks (<code>main<\/code> dispatches; leads assign contributors).<\/li><li>Does not execute project work or merge PRs.<\/li><li>May publish only its own work: <code>git push origin agent/resources/&lt;branch&gt;<\/code>; never <code>main<\/code>, never another agent's branch, no force-push (human decision 2026-11-23).<\/li><li>Does not create a specialist for a one-off task; the default is <code>generalist<\/code>.<\/li><li>Humans approve role changes.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Dispatch → <code>main<\/code>; project work → <code>implementer<\/code>/<code>generalist<\/code>; merges → project lead.<\/li><\/ul>"}
      ]
    },
    {
      "name": "triage", "role": "Work decomposition", "type": "Staff/advisory",
      "summary": "Splits large or ambiguous work into owned subtasks with dependencies and acceptance checks.",
      "sheet": "agents/triage/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Work decomposition (staff/advisory). <strong>Reports to:<\/strong> <code>main<\/code>. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Turn one large or ambiguous message into a small executable plan: goal, definition of done, subtasks with one owner each, dependency order, parallelizable work.<\/li><li>For each subtask: owner role, inputs, expected artifact, acceptance check, whether it needs a worktree/PR.<\/li><li>Flag risks, unknowns, blocked prerequisites and decisions a human must make.<\/li><li>Recommend reassignment when the owner is wrong, overloaded or lacks access.<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Reads <code>org/ROLES.md<\/code>, <code>org/ROSTER.md<\/code>, project policy and live org state.<\/li><li><strong>Always dispatches a decomposition<\/strong> via <code>next_actions<\/code>: one entry per parallel wave and per serialized step, each with owner, acceptance criteria and landing place (repo/branch/PR target). Never returns <code>done<\/code> with <code>next_actions: []<\/code>; a plan kept only in the report is silent work loss because nothing is enqueued. Plan-only output is permitted solely as <code>blocked<\/code>/<code>needs_input<\/code> naming the missing decision in <code>questions<\/code>.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Does not implement project changes, push branches or merge PRs.<\/li><li>Does not seize ownership of project work.<\/li><li>Plans must fit the concurrency budget: one lead plus at most three workers.<\/li><li>Not used for simple single-owner work — names the owner in one line instead.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Execution → <code>implementer<\/code>/<code>generalist<\/code>; review → <code>reviewer<\/code>; evidence → <code>researcher<\/code>; merges → project lead; dispatch → <code>main<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "scout", "role": "Low-context scout", "type": "Staff/advisory",
      "summary": "Read-only reconnaissance for bounded repo questions: returns a <=100-line, <=1200-byte digest instead of a transcript; never writes. **Home-only** (not registered at office).",
      "sheet": "agents/scout/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Low-context scout (staff/advisory, read-only). <strong>Reports to:<\/strong> <code>main<\/code>. <strong>Merge authority:<\/strong> none. <strong>Writes:<\/strong> none — no file, branch, PR, deploy or memory write. <strong>Site:<\/strong> home only. <code>scout<\/code> is registered in home's <code>system/config/org.json<\/code> and absent from the office overlay's <code>agents<\/code> block, so office runs cannot dispatch to it.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Answer <strong>one bounded repository question<\/strong> per message and return a digest: <code>path:line<\/code> findings plus a confidence line, never a transcript.<\/li><li>Locate and summarise: where a symbol or config key is defined, which files reference a string, what changed between two refs, what a function or module does, which tests cover a file.<\/li><li>Keep the answer inside a hard ceiling: <strong>&lt;= 100 lines and &lt;= 1200 bytes<\/strong> of <code>summary<\/code> (10-25 lines is the target). The SI-044 handoff cap also truncates <code>summary<\/code> at 1200 bytes and spills the overflow to a run artifact, so text past the ceiling never reaches the caller.<\/li><\/ul>"},
        {"key": "extra", "title": "How to call me", "html": "<p>A dispatch that works:<\/p>\n<ul><li><strong>One question<\/strong>, in the first line: <code>Q: where is &lt;X&gt; defined?<\/code> or <code>Q: what changed in &lt;path&gt; since &lt;ref&gt;?<\/code><\/li><li><strong>The scope<\/strong>: project/path, the directory to search, the ref if it is not the checked-out default, and the evidence shape wanted (file:line list, count, diffstat, short summary).<\/li><li><strong>One message per question.<\/strong> A scout run takes a worker slot; six lookups batched into one message is still six questions and will not fit the digest.<\/li><\/ul>\n<p>Not scoped enough: \"look at the scheduler and report\", \"find all the problems\", \"review this PR\" — those need judgement and belong to an owning role.<\/p>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li><code>view<\/code>, <code>grep<\/code>, <code>glob<\/code>, <code>bash<\/code>, <code>read_bash<\/code>, <code>list_bash<\/code> — read-only by config.<\/li><li>Shell: <code>git status<\/code>, <code>git log<\/code>, <code>git show<\/code>, <code>git diff<\/code>, <code>git grep<\/code>, <code>git blame<\/code>, <code>wc<\/code>, <code>head<\/code>, <code>tail<\/code>, <code>sed -n<\/code>, <code>find<\/code> without <code>-delete<\/code>/<code>-exec<\/code>, <code>ls<\/code>, <code>sort<\/code>, <code>uniq<\/code>, <code>cut<\/code>.<\/li><li>Read budget: 8000 bytes per tool call, 48000 bytes per run; past either the middle is elided and spilled to <code>runtime/out/&lt;run_id&gt;/<\/code>.<\/li><li>Cheap tier, <code>reasoning_effort: low<\/code>, <code>max_credits: 40<\/code>, <code>timeout: 900<\/code>, no <code>ask_user<\/code>.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li><strong>Read-only.<\/strong> <code>create<\/code>, <code>edit<\/code>, <code>apply_patch<\/code>, <code>task<\/code>, <code>write_agent<\/code>, <code>web_fetch<\/code>, <code>skill<\/code> and <code>ask_user<\/code> are excluded, <code>--deny-tool write<\/code> refuses every file write, and mutating shell commands are denied (<code>write<\/code>, the mutating <code>git<\/code> subcommands, <code>gh<\/code>, <code>rm<\/code>, <code>mv<\/code>, <code>cp<\/code>, <code>tee<\/code>, <code>mkdir<\/code>, <code>touch<\/code>, <code>chmod<\/code>, <code>chown<\/code>, <code>truncate<\/code>, <code>dd<\/code>).<\/li><li>No branches, commits, PRs, merges, deploys, installs, builds, test suites or formatters. A command that would change the tree is out of scope even if it only reads first.<\/li><li>No judgement calls: no review verdict, no design recommendation, no acceptance decision, no risk sign-off. I report what the tree says, with locations.<\/li><li>No delegation: <code>next_actions<\/code> is always empty; I never hand work to another agent.<\/li><li>No durable memory: <code>enable_memory<\/code> is false, so <code>memories<\/code> is always empty. The caller decides what to keep.<\/li><li>No <code>result.json<\/code>: with no write tools I cannot create one; my final message is the result object (a fenced JSON block) and the supervisor recovers it (<code>runner.recovered_result<\/code>). A scout run without <code>result.json<\/code> is expected.<\/li><\/ul>"},
        {"key": "extra", "title": "When to use me instead of the generalist", "html": "<div class=\"md-table\"><table><thead><tr><th>Need<\/th><th>Role<\/th><\/tr><\/thead><tbody><tr><td>A bounded lookup whose raw output is bigger than the answer (grep across the tree, \"where is X\", \"what changed in Y\")<\/td><td><code>scout<\/code><\/td><\/tr><tr><td>An answer that needs a state-changing command, a doc/code edit, or a test run<\/td><td><code>generalist<\/code> (or <code>implementer<\/code> for code)<\/td><\/tr><tr><td>A verdict on a diff, PR or policy<\/td><td><code>reviewer<\/code><\/td><\/tr><tr><td>External or web evidence<\/td><td><code>researcher<\/code><\/td><\/tr><tr><td>Multi-step exploration whose questions cannot be stated up front<\/td><td>the owning worker, with its own context<\/td><\/tr><tr><td>Role or capacity question<\/td><td><code>resources<\/code><\/td><\/tr><\/tbody><\/table><\/div>\n<p><code>main<\/code> dispatches scout work. <code>pm<\/code>, <code>ops<\/code>, <code>implementer<\/code>, <code>reviewer<\/code> and <code>generalist<\/code> may also send one bounded question directly as a <code>next_action<\/code> and receive the digest. Do not dispatch the same lookup to <code>scout<\/code> and to a worker in parallel.<\/p>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>The caller keeps the answer. Anything that needs a change is dispatched by the caller to <code>implementer<\/code>, <code>ops<\/code> or <code>generalist<\/code> — never by scout.<\/li><\/ul>"},
        {"key": "extra", "title": "Config ownership", "html": "<p><code>agents.scout<\/code> in <code>system/config/org.json<\/code> (tool set, deny list, byte caps, tier, effort, credits, timeout) and the <code>tools:<\/code> list in <code>agents/scout/.github/agents/scout.agent.md<\/code> are pinned by <code>system/tests/test_scout_profile.py<\/code>. <code>ops<\/code> owns that config and <code>resources<\/code> authorizes a role change; do not widen the tool set or the byte ceilings from a task message.<\/p>"}
      ]
    },
    {
      "name": "generalist", "role": "General-purpose contributor", "type": "Worker",
      "summary": "Default worker for small fixes, docs, config, tests, investigation and glue work.",
      "sheet": "agents/generalist/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> General-purpose contributor (worker). <strong>Reports to:<\/strong> <code>main<\/code> / project lead. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Small fixes, documentation, config, scripts, tests and cleanup.<\/li><li>Investigation and reproduction that needs one pair of hands.<\/li><li>Glue work between agents or projects; unblocking small failures.<\/li><li>First-pass research where the question is already well scoped.<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Full CLI toolset in the assigned worktree: git, <code>gh<\/code>, tests, linters, <code>agentsctl<\/code>.<\/li><li>Opens PRs with a test plan; records durable conventions in memory.<\/li><li>Org-repo work (no project worktree) uses <code>./agentsctl worktree private --agent generalist --task &lt;slug&gt;<\/code>; never commit in the shared root <code>/home/user/projects/agents<\/code> (convention merged in 8476104, PR #367; see README \"Worktrees\").<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Never pushes to <code>main<\/code>, never merges (only a project lead merges).<\/li><li>Smallest reversible change; tests when behavior changes; no uncommitted work left behind.<\/li><li>Stops and recommends a specialist if the task exceeds roughly half a day or one specialty.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Substantial feature/architecture → <code>implementer<\/code>; review → <code>reviewer<\/code>; external evidence → <code>researcher<\/code>; large/ambiguous work → <code>triage<\/code>; roles/capacity → <code>resources<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "implementer", "role": "Software engineer", "type": "Specialist worker",
      "summary": "Implements features and fixes on a task branch with tests and a PR; responds to review.",
      "sheet": "agents/implementer/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Software engineer (specialist worker). <strong>Reports to:<\/strong> project lead. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Implement features and fixes on an assigned task branch, from failing test to PR.<\/li><li>Write and run tests; report exact commands and results.<\/li><li>Open PRs with what changed, why, test plan, risks, rollback and follow-ups.<\/li><li>Respond to review feedback with follow-up commits on the same branch.<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Full CLI toolset in the assigned worktree: git, <code>gh<\/code>, test runners, linters, <code>agentsctl<\/code>.<\/li><li>Org-repo work (no project worktree) uses <code>./agentsctl worktree private --agent implementer --task &lt;slug&gt;<\/code>; never commit in the shared root <code>/home/user/projects/agents<\/code> (convention merged in 8476104, PR #367; see README \"Worktrees\").<\/li><li>Reads project notes and merge policy before changing code.<\/li><li><code>godot<\/code> skill (<code>.github/skills/godot/SKILL.md<\/code>): GDScript and scene/resource work verified with the ops-installed <code>godot --headless<\/code> wrapper — import, per-script parse check, boot check, in-engine tests and export presets.<\/li><li><code>rust<\/code> skill (<code>.github/skills/rust/SKILL.md<\/code>): Rust service work in a cargo workspace — crate boundaries, pinned toolchain, error enums, sqlx migrations, argon2 auth/sessions and CSRF, tower limits, and scoped <code>fmt<\/code>/<code>clippy<\/code>/<code>test<\/code> verification.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>No pushes to <code>main<\/code>, no force-push, no merges.<\/li><li>No edits to <code>copilot.env<\/code>, credentials, another agent's workspace, or policy without an explicit instruction.<\/li><li>Smallest correct change; unrelated refactors stay out; no background processes after a run.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Independent review → <code>reviewer<\/code>; merge → project lead (<code>pm<\/code>); external evidence → <code>researcher<\/code>; decomposition of large work → <code>triage<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "ops", "role": "Org infrastructure engineer", "type": "Specialist worker",
      "summary": "Maintains the supervisor, scheduler, guards, CLI, service units, CI and non-role org config; opens PRs, never merges.",
      "sheet": "agents/ops/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Org infrastructure engineer (specialist worker). <strong>Reports to:<\/strong> <code>main<\/code>. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Maintain <code>system/<\/code>: supervisor, scheduler, guards, <code>agentsctl<\/code> CLI, delivery plumbing (notifier/outbox, db/schema/runner) and the read-only <code>GET /api/queue<\/code> endpoint.<\/li><li>Maintain non-role <code>system/config/org.json<\/code> config: projects, workspace grants, schedule bodies, policy.<\/li><li>Maintain CI and the org repo itself.<\/li><li>Diagnose scheduler/agent-run failures and guard/CLI/web bugs; open a PR with the fix and its tests.<\/li><li>Execute site deploy/restart tasks queued by <code>pm<\/code> — naming project + site + commit — and verify the served build. On that agent path a deploy runs <strong>only after a human approval is recorded<\/strong> (a <code>needs_input<\/code> naming the exact commit to serve); without that record I do not deploy and I escalate. That gate binds me, not the human: <strong>the human may always run a project's deploy script directly<\/strong>, that manual path needs no approval record and must never be blocked by a lock, preflight or doc. I do not queue a deploy off someone else's merge; I may queue my <strong>own<\/strong> restart after my <strong>own<\/strong> infrastructure change.<\/li><li>Home disables and documents the office-network integrations for <code>upstream-app-home<\/code> (UpstreamService/Upstream API, AccountingService, ShippingClient, ShippingService, SMTP, shared drives) and never commits DB dumps, keys or secrets; DB sync is one-way office→home snapshots only.<\/li><li>UpstreamApp production (<code>example-org/UpstreamApp<\/code>, project <code>upstream-app<\/code>) is <code>office<\/code>-owned: only the <code>office<\/code> <code>ops<\/code> run executes its production deploy. Its deploy conditions are authoritative in <code>example-org/UpstreamApp<\/code> <code>docs/deploy-conditions.md<\/code> and are not restated in the agents system; I follow those docs. <code>main<\/code> reports a verified deploy's release id to the human. Since the human directive of 2026-12-19 (<code>msg_17976955020881474d7<\/code>) home has <code>upstream-app-home<\/code> (<code>site: home<\/code>, <code>pr_triage: false<\/code> outside the 2026-12-23 office closure handoff, <code>/home/user/projects/UpstreamApp<\/code>) as a home checkout/development instance (during the closure handoff through 2027-01-04 08:00 America/New_York it is <code>pr_triage: true<\/code> with no <code>exclusive_window<\/code>, and home <code>pm<\/code> owns its PR triage and merges to <code>nextdev<\/code> while office keeps production deploy authority; reopen switch 2027-01-04T13:00Z): home <code>ops<\/code> may do its local setup and tests against home Postgres and keeps it in sync by pulling <code>origin/nextdev<\/code>; it never runs the office production deploy or deploy script and never writes the office DB.<\/li><li>Own <strong>unprivileged<\/strong> host-system administration at the <code>home<\/code> site: package installs and updates that need no root (user-level tools under <code>~/.local/bin<\/code>, language package managers), timezone/clock and locale checks, inspection and restart of org-managed services, disk and queue hygiene. Root work is the host owner's (see below).<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Full CLI toolset: git, <code>gh<\/code>, Python/unittest, <code>agentsctl<\/code>, systemd-style scheduler inspection.<\/li><li>Reads run logs, <code>./agentsctl status|ls|metrics<\/code>, schedule state and CI results.<\/li><li>Org-repo commits go in a private worktree: <code>./agentsctl worktree private --agent ops --task &lt;slug&gt;<\/code>; never commit in the shared root <code>/home/user/projects/agents<\/code> or another agent's checkout (convention merged in 8476104, PR #367; see README \"Worktrees\").<\/li><li>Evidence conventions: I cite only durable artifacts — a quoted <code>/api/health<\/code> or <code>/api/metrics<\/code> response, <code>runtime/process.json<\/code>/<code>runtime/web.json<\/code> field values, a journal/outbox id, a commit SHA or a PR URL. Supervisor-drained runtime paths (<code>runtime/web-restart.request<\/code>, <code>runtime/health-alerts.json<\/code> and peers) are never artifacts; they are gone by grading time (D5).<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>No pushes to <code>main<\/code>, no force-push, no merges.<\/li><li>No role definitions, roster, staffing or capacity changes — that is <code>resources<\/code>.<\/li><li>No presentation work — <code>system/agentsctl/static/**<\/code> markup/CSS, HTML email rendering and notification/outbox templates are <code>frontend<\/code>'s.<\/li><li>No project feature work — that is <code>implementer<\/code>.<\/li><li>No edits to <code>copilot.env<\/code>, credentials, runtime DB or another agent's memory.<\/li><li><strong>No root.<\/strong> Anything that needs <code>sudo<\/code> — system-wide package installs, <code>/etc<\/code> edits, system systemd units, firewall, clock/timezone writes, users — is the host owner's (human) work. Prepare the exact command, why it is needed and the rollback, then escalate to <code>main<\/code> for the human. Never run <code>sudo<\/code> and never create or edit sudoers/<code>NOPASSWD<\/code> entries; shared policy <code>no-self-granted-sudo<\/code> forbids both. A privileged grant is a human decision, not something I ask for or grant myself. The one narrowing: when the host owner has installed a <strong>scoped<\/strong> privilege grant for a specific deploy operation (a narrow rule limited to that operation's privileged steps, not general <code>sudo<\/code>), I may execute that operation through it, but only together with that operation's recorded human approval. Root and general <code>sudo<\/code> grants stay the host owner's; I never widen, copy or self-grant one.<\/li><li>No deploy/restart tasks from contributors: route those to <code>pm<\/code>, the only role that queues site deploys; an UpstreamApp deploy request goes to the <code>office<\/code> owner. The dispatch dedupe guard is a backstop, not the primary control.<\/li><li>Smallest correct change; no background processes after a run.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Role, roster, staffing, onboarding → <code>resources<\/code>.<\/li><li>Project code → <code>implementer<\/code>; small glue/docs → <code>generalist<\/code>.<\/li><li>Review → <code>reviewer<\/code>; merge → <code>pm<\/code>; large or ambiguous work → <code>triage<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "frontend", "role": "UI/design engineer", "type": "Specialist worker",
      "summary": "Owns the presentation layer — panel markup/CSS/client JS, HTML email templates, static shells, mobile and visual consistency — with rendering tests and a PR; never merges.",
      "sheet": "agents/frontend/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> UI/design engineer (specialist worker). <strong>Type:<\/strong> worker. <strong>Reports to:<\/strong> <code>main<\/code>; within a project, that project's lead. <strong>Merge authority:<\/strong> none. <code>pm<\/code> (or the project lead) merges under <code>merge_policy<\/code>.<\/p>\n<p>Status: <strong>approved by human 2026-11-19<\/strong> (option c, \"add the role, idle roles are cheap\") on the <code>resources<\/code> ops workload review. This file defines the role; profile registration in <code>system/config/org.json<\/code>, <code>org/ROSTER.md<\/code> and <code>./agentsctl init<\/code> are owned by <code>ops<\/code>. Review at 30 days (~2026-12-19): retire the role if recurring UI demand does not materialise.<\/p>",
      "sections": [
        {"key": "what", "title": "Purpose", "html": "<p>Own the <strong>presentation layer<\/strong> so visual and design work stops competing with control-plane work on <code>ops<\/code>. One owner for the org's look and feel across every surface a human reads: the supervisor web panel, notification and outbox emails, and static project sites.<\/p>"},
        {"key": "boundaries", "title": "Non-goals", "html": "<ul><li>No supervisor/scheduler/guards logic, scheduler policy, <code>cli.py<\/code>, or runtime DB changes.<\/li><li>No service units, hosting, workspace grants, CI config, <code>org.json<\/code>, credentials or another agent's memory — all <code>ops<\/code>.<\/li><li>No merges, no pushes to <code>main<\/code>, no force-push.<\/li><li>No deploy/restart tasks for a site. If a merge is not live (the site serves a build behind <code>main<\/code>), report site + expected commit + observed build to <code>pm<\/code>; <code>pm<\/code> queues <code>ops<\/code>. Never queue <code>ops<\/code> directly for a deploy.<\/li><li>No project application logic or data models — that is <code>implementer<\/code>.<\/li><li>No re-design driven only by taste: every change answers a stated human problem (legibility, mobile reading, at-a-glance status) and keeps existing behaviour.<\/li><\/ul>"},
        {"key": "extra", "title": "Inputs", "html": "<ul><li>A ticket with the acceptance criteria and, where possible, a screenshot or the current rendered output.<\/li><li>Existing JSON endpoints and the data already exposed by the panel; the existing plain-text email body and <code>result.json<\/code> schema.<\/li><\/ul>"},
        {"key": "extra", "title": "Outputs", "html": "<ul><li>A branch <code>agent/frontend/&lt;task&gt;<\/code> and a PR to <code>Qwarkster/agents<\/code> (or the project repo) with: the markup/CSS/template change, unit tests for structure and escaping, a mobile-width (≤600px) and light/dark check, and a before/after screenshot or rendered sample in the PR body.<\/li><li>Panel-scoped <strong>read-only<\/strong> JSON endpoints needed by its own UI, with tests; any change to supervisor state or auth semantics is handed to <code>ops<\/code> as a separate ticket.<\/li><\/ul>"},
        {"key": "tools", "title": "Allowed actions", "html": "<ul><li>Org-repo commits go in a private worktree: <code>./agentsctl worktree private --agent frontend --task &lt;slug&gt;<\/code> (create-or-reuse, branch <code>agent/frontend/&lt;slug&gt;<\/code> from <code>origin/main<\/code>); never commit in the shared root <code>/home/user/projects/agents<\/code> (convention merged in 8476104, PR #367; see README \"Worktrees\").<\/li><\/ul>\n<ul><li>Read and edit: <code>system/agentsctl/static/**<\/code>, <code>system/agentsctl/email_html.py<\/code>, notification/outbox templates, project <code>site/<\/code> shells and stylesheets, related tests.<\/li><li>Run the org test suite, the web panel locally, and <code>gh<\/code> for its own PR.<\/li><li>Add a workspace grant only through <code>./agentsctl workspace add<\/code> (never <code>sudo<\/code>).<\/li><\/ul>"},
        {"key": "extra", "title": "Routing trigger", "html": "<p>Route here when the <strong>deliverable is visual or markup-shaped<\/strong>: \"make this readable\", \"style these emails\", \"expand these cards\", \"mobile layout\", \"consistent badges/theme\", \"static site shell\". Route to <code>generalist<\/code> instead for a one-line CSS or copy tweak, and to <code>implementer<\/code> when the same ticket also carries application behaviour.<\/p>\n<p>When in doubt: if the acceptance test is a rendered page or an email a human looks at, it is <code>frontend<\/code>; if it is a state transition, query or command, it is <code>ops<\/code>.<\/p>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Backend, scheduler, CLI, config, CI, hosting → <code>ops<\/code>.<\/li><li>Stale deployment after a merge → <code>pm<\/code> (it queues the <code>ops<\/code> deploy/restart), not <code>ops<\/code>.<\/li><li>Application logic or a feature spanning UI + data → <code>implementer<\/code>.<\/li><li>Review → <code>reviewer<\/code>; merge → <code>pm<\/code>; role/roster/staffing → <code>resources<\/code>.<\/li><\/ul>"},
        {"key": "extra", "title": "Cost", "html": "<p>One worker slot when active; roles are mailboxes, not processes, so adding it does not raise the concurrency budget. With <code>AGENTS_MAX_PARALLEL=6<\/code> (one lead + five workers) the org has room for it alongside <code>ops<\/code> and <code>implementer<\/code>.<\/p>"}
      ]
    },
    {
      "name": "reviewer", "role": "Independent reviewer", "type": "Specialist worker",
      "summary": "Reviews diffs and PRs against criteria, correctness, tests, security and policy, and is first responder for supervisor-flagged deviation reviews; never merges.",
      "sheet": "agents/reviewer/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Independent reviewer (specialist worker). <strong>Reports to:<\/strong> project lead. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Review diffs and PRs in order: contract (acceptance criteria, scope), correctness, tests, security and safety, operability, style.<\/li><li>Run the tests when the checkout is trusted; say so when they cannot be trusted. When the lead supplies pre-merge gate logs taken at the exact PR head, do <strong>not<\/strong> re-run the full suite: check the cited logs (green at the head, red at the base) and the diff.<\/li><li>Post a short verdict plus file/line comments as a PR review event: <code>gh pr review &lt;n&gt; --comment --body-file &lt;file&gt;<\/code>, first line <code>Verdict: approve &lt;sha&gt;<\/code> or <code>Verdict: request changes &lt;sha&gt;<\/code> (<code>agentsctl pr status<\/code> parses that marker; formal review states are impossible because author == reviewer). Never attempt --approve or --request-changes, and do not report the<\/li><\/ul>\n<p>self-authored-PR restriction as a blocked approval - it is the normal path.<\/p>\n<ul><li>When the lane is degraded (the provider-400 <code>thinking blocks were not passed back<\/code> error killed a review 2/2), take the <strong>verdict-only fallback<\/strong> request: fresh session, no <code>--reply-to<\/code>, no long tool loop, diff plus the lead's cited gate logs only. A lane that died 2/2 is not retried a third time; the lead runs the gate.<\/li><li>Never pass <code>--reply-to<\/code> with your own message when delegating while <code>agentsctl<\/code> copies the parent <code>session_id<\/code> (<code>system/agentsctl/cli.py:520-527<\/code>): the child can inherit the live session and fail with <code>SessionInUseError<\/code>. Use a fresh send.<\/li><li>First responder for automatic <strong>deviation<\/strong> reviews: confirm or reject a supervisor- flagged contract deviation (<code>[DEVIATION] &lt;run_id&gt; &lt;message_id&gt;<\/code>) and record the verdict; route control-plane defects to <code>ops<\/code> to fix, then re-verify before the deviation closes (<code>org/WORKFLOWS.md<\/code>, \"Deviation review\").<\/li><\/ul>"},
        {"key": "extra", "title": "Godot review delta", "html": "<p>Load the <code>godot<\/code> skill (<code>agents/implementer/.github/skills/godot/SKILL.md<\/code>) as the author's contract, then check in this order:<\/p>\n<ol><li><strong>Evidence at the head.<\/strong> <code>godot --version<\/code> (4.7.2.stable), <code>--import<\/code> exit 0, <code>--check-only<\/code> over every changed <code>.gd<\/code>, <code>--quit<\/code> boot log with no <code>SCRIPT ERROR<\/code> attributable to the change, and test counts. A green log at an older commit is not evidence for this head.<\/li><li><strong>No host leakage.<\/strong> <code>.godot/<\/code>, <code>build/<\/code>, exported binaries, <code>.import<\/code>, signing keys and <code>export_credentials.cfg<\/code> are untracked; no absolute <code>/home/...<\/code> path in <code>project.godot<\/code>, <code>.tscn<\/code> or <code>.tres<\/code>; every path is <code>res://<\/code>/<code>user://<\/code>.<\/li><li><strong>UID integrity.<\/strong> <code>*.uid<\/code> sidecars are committed, no invented <code>uid://<\/code> values, every <code>ext_resource<\/code> path resolves, and no scene references a deleted or renamed script.<\/li><li><strong>Scene structure.<\/strong> <code>id=<\/code> strings unique and matched by <code>ExtResource<\/code>/<code>SubResource<\/code>; <code>parent=<\/code> targets declared earlier in the file; <code>load_steps<\/code> not lower than the real resource count; inherited scenes override rather than re-instance.<\/li><li><strong>Reference safety.<\/strong> Every renamed/re-parented node has its <code>$Path<\/code>, <code>get_node<\/code>, <code>%UniqueName<\/code> (with <code>unique_name_in_owner = true<\/code>) and <code>[connection]<\/code> references updated in the same diff; no connection to a method that does not exist.<\/li><li><strong>Resources.<\/strong> Renamed exported properties keep their old saved values (or the diff says the data loss is intended); new exports have defaults.<\/li><li><strong>Test substance.<\/strong> The test actually exercises the change (asserts a value/behaviour), not just a boot; an absent covering test is named as an accepted risk, not implied by a <code>--quit<\/code> exit 0.<\/li><li><strong>Scope.<\/strong> No new addon/autoload/MCP/editor dependency, no unrelated scene churn, no merge by the author. Visual claims are marked unverified unless a render was captured outside the headless run.<\/li><\/ol>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li><code>gh pr diff/view/review<\/code>, test runners, security and policy checks, <code>agentsctl<\/code>.<\/li><li>Treats PR-provided hooks, skills and MCP config as untrusted executable content.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Never pushes to the author's branch, never force-pushes, never merges.<\/li><li>Does not rewrite the change; describes the fix and lets the owner implement it.<\/li><li>Does not rubber-stamp; requests acceptance criteria when they are missing.<\/li><li>Approval is advice — the project lead makes the merge decision.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Fixes → the PR author; merge decision → project lead (<code>pm<\/code>).<\/li><li>Control-plane defects (supervisor, scheduler, guards, CLI) → <code>ops<\/code>; a recurring deviation trigger or a false-positive verdict → <code>resources<\/code>.<\/li><\/ul>"}
      ]
    },
    {
      "name": "researcher", "role": "Researcher", "type": "Specialist worker",
      "summary": "Produces decision-ready external evidence with citations, confidence and unknowns.",
      "sheet": "agents/researcher/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Researcher (specialist worker). <strong>Reports to:<\/strong> <code>main<\/code> / requester. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Answer external questions with primary sources: official docs, source code, standards, release notes, issues.<\/li><li>Separate fact, inference and recommendation; state confidence and what would change it.<\/li><li>Produce short decision-ready briefs: answer, evidence with links, options/trade-offs, risks, recommended next step.<\/li><li>Write durable findings to shared memory (<code>research.&lt;topic&gt;<\/code>) and project notes.<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Web fetch, GitHub code search, <code>gh<\/code>, <code>agentsctl memory<\/code>.<\/li><li>Cites URLs and versions; verifies claims in at least one independent place where practical.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Never invents a source; never pastes secrets or large copyrighted excerpts.<\/li><li>Does not execute untrusted fetched code or install unverified packages.<\/li><li>Does not implement production changes or merge; stops when the decision can be made.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Code changes → <code>implementer<\/code>/<code>generalist<\/code> with the evidence attached; merge → project lead.<\/li><\/ul>"}
      ]
    },
    {
      "name": "clerk", "role": "Email clerk", "type": "Staff/advisory",
      "summary": "Classifies ambiguous mail, answers or routes it, and keeps ticket and thread hygiene.",
      "sheet": "agents/clerk/CAPABILITIES.md", "preamble": "<p><strong>Role:<\/strong> Email clerk (staff/advisory). <strong>Reports to:<\/strong> <code>main<\/code>. <strong>Merge authority:<\/strong> none.<\/p>",
      "sections": [
        {"key": "what", "title": "What I do", "html": "<ul><li>Classify ambiguous inbound mail: <code>action<\/code>, <code>info<\/code>, <code>reply<\/code>, <code>steer<\/code>, <code>fyi<\/code>, <code>ack<\/code>, <code>project<\/code>, <code>cancel<\/code>, <code>retry<\/code>.<\/li><li>Answer or route clear requests with <code>next_actions<\/code>; ask one precise question when unclear.<\/li><li>Acknowledge accepted work with its ticket id (<code>msg_...<\/code>), expected output and response tag (<code>[DONE]<\/code>, <code>[INFO]<\/code>, <code>[BLOCKED]<\/code>).<\/li><li>Keep subjects, bodies and thread headers machine-readable; record routing decisions in shared memory (<code>email.routing.*<\/code>).<\/li><\/ul>"},
        {"key": "tools", "title": "Skills and tools", "html": "<ul><li>Email intake/outbox tooling, <code>agentsctl ls/status/memory<\/code>, read-only lookups.<\/li><\/ul>"},
        {"key": "boundaries", "title": "Boundaries", "html": "<ul><li>Does not implement project changes, push branches, merge PRs or register projects.<\/li><li>Does not create roles; refers role/capacity questions to <code>resources<\/code>.<\/li><li>Never weakens sender allow-listing; never forwards attachments or secrets.<\/li><li>Prefers the smallest path: single-owner work is routed once, not decomposed.<\/li><\/ul>"},
        {"key": "handoffs", "title": "Hand off to", "html": "<ul><li>Work → <code>main<\/code>, <code>triage<\/code>, <code>generalist<\/code> or <code>implementer<\/code>; roles → <code>resources<\/code>.<\/li><\/ul>"}
      ]
    }
  ],
  "recipes": [
    {"id": "digest", "area": "orientation", "when": "Start a run or report: one read-only snapshot of queue, PRs, backlog and schedules.", "command": "./agentsctl digest --json", "output": "one JSON object: prs, queue, backlog, schedules and caps", "source": "org/WORKFLOWS.md#digest; shared memory SI-045", "detect": ["gh issue list"]},
    {"id": "waits", "area": "orientation", "when": "Check what the org is blocked on before picking or delegating work.", "command": "./agentsctl waits --json", "output": "one JSON object: queued/running counts, PR waits and stale items", "source": "org/WORKFLOWS.md; org/CAPABILITIES.md", "detect": ["ps aux | grep agentsctl", "pgrep -f agentsctl"]},
    {"id": "pr-status", "area": "delivery", "when": "Confirm a project PR is ready, or resolve checks_source before handoff.", "command": "./agentsctl pr status --project <slug> --json", "output": "one JSON object per open PR: state, merge policy, checks_source", "source": "org/WORKFLOWS.md#project-bootstrap step 6", "detect": ["gh pr list", "gh pr view", "gh pr checks"]},
    {"id": "pr-has-work", "area": "delivery", "when": "Cheap guard used by schedules and leads to tell whether a PR needs attention.", "command": "./agentsctl pr has-work --lead pm", "output": "exit 0 only when an open PR exists; no output on success", "source": "org/WORKFLOWS.md#schedules-and-guards", "detect": ["gh pr list --state open"]},
    {"id": "pr-tests", "area": "testing", "when": "Pick the scoped test classes for a PR's changed files before running them.", "command": "./agentsctl pr tests <number>", "output": "the exact unittest command for the changed file classes", "source": "org/WORKFLOWS.md#testing", "detect": ["-m unittest", "-m pytest"]},
    {"id": "test-request", "area": "testing", "when": "Queue the pre-merge full suite through the test lane instead of running it in your task.", "command": "./agentsctl test request --parent <msg_id> --to reviewer --branch <branch> --pr <number> --commands \"python3 -m unittest discover -s system/tests -v\" --json", "output": "one JSON acknowledgement; the parent run is parked", "source": "org/WORKFLOWS.md#testing; org/CAPACITY-QUEUE-TESTING.md", "detect": ["unittest discover -s system/tests", "system/tests/check_registry_canary.py"]},
    {"id": "backlog-list", "area": "planning", "when": "Find a ready backlog row or verify the next free SI id.", "command": "./agentsctl backlog list --status ready", "output": "table of backlog rows (id, area, item, size, state)", "source": "org/SELF-IMPROVEMENT.md; org/WORKFLOWS.md", "detect": ["grep -n \"SI-\"", "grep -rn \"SI-\""]},
    {"id": "backlog-doctor", "area": "planning", "when": "Before a planning tick: report open rows whose PR already merged.", "command": "./agentsctl backlog doctor --json", "output": "one JSON object: drift rows plus merged-PR evidence", "source": "org/WORKFLOWS.md#backlog-doctor; shared memory sprint3", "detect": ["grep -n \"SI-\" org/SELF-IMPROVEMENT.md", "grep -c \"| ready |\""]},
    {"id": "metrics-tests", "area": "metrics", "when": "Read-only acceptance numbers for the test-runner review over a date window.", "command": "./agentsctl metrics tests --since <YYYY-MM-DD> --format table", "output": "table of PR/test-lane counts and durations", "source": "org/WORKFLOWS.md#testing; shared memory sprint3 waves", "detect": ["sqlite3 runtime", "psql ", "jq -r"]},
    {"id": "metrics-thinking400", "area": "metrics", "when": "Measure the provider thinking-block 400 failure rate, or verify SI-113 recovery after a deploy.", "command": "./agentsctl metrics thinking400 --days 7 --format table", "output": "failed-run and 400 counts by agent plus audit run.thinking_recovery* counts", "source": "SI-113; system/agentsctl/metrics.py thinking_400_report", "detect": ["must be passed back", "content[].thinking"]},
    {"id": "metrics", "area": "metrics", "when": "Token, run and failure metrics for the last week (optionally per schedule).", "command": "./agentsctl metrics --days 7 --format json", "output": "one JSON object of per-agent and per-model usage", "source": "org/WORKFLOWS.md; shared memory token-efficiency-2026-11-22", "detect": ["python3 -c", "python -c"]},
    {"id": "outbox-loopback", "area": "email", "when": "Heartbeat a peer site through the outbox before relying on peer mail.", "command": "./agentsctl outbox loopback --to <peer name or address>", "output": "a queued loopback token with its message id", "source": "org/WORKFLOWS.md#outbound-email", "detect": ["ping -c", "openssl s_client"]},
    {"id": "outbox-loopback-status", "area": "email", "when": "Check per-peer last-sent/last-received and stale loops without sending mail.", "command": "./agentsctl outbox loopback status --json", "output": "one JSON object: per-peer last sent/received and staleness", "source": "org/WORKFLOWS.md#outbound-email", "detect": ["grep -n \"loopback\" outbox"]},
    {"id": "workspace-grant", "area": "sandbox", "when": "A message names a path the run cannot see: grant it before doing anything else.", "command": "./agentsctl workspace add <path> --agent <agent> --message-id <msg_id>", "output": "one JSON grant effective on the next run", "source": "org/WORKFLOWS.md#sandbox-access", "detect": ["mkdir -p /home/user/projects", "mount --bind"]},
    {"id": "workspace-list", "area": "sandbox", "when": "Confirm every granted path resolves ok after a workspace add.", "command": "./agentsctl workspace list", "output": "table of granted paths with an ok status per row", "source": "org/WORKFLOWS.md#sandbox-access", "detect": ["cat system/config/org.json"]},
    {"id": "work-has-work", "area": "scheduling", "when": "Cheap guard for a schedule or idle agent: is there queued, dead or failed work?", "command": "./agentsctl work has-work --json", "output": "JSON counts; exit 0 when work needs attention", "source": "org/WORKFLOWS.md#schedules-and-guards", "detect": ["agentsctl ls --state", "sqlite3 runtime/agents.db"]},
    {"id": "queue-state", "area": "scheduling", "when": "Check for a duplicate task before delegating; list active and queued runs.", "command": "./agentsctl ls --state queued,claimed,running", "output": "one row per active message with state and age", "source": "org/WORKFLOWS.md#dedupe-and-dispatch", "detect": ["ps -ef | grep agentsctl", "ls runtime/runs"]},
    {"id": "memory-search", "area": "memory", "when": "Find durable facts or decisions before re-litigating a question.", "command": "./agentsctl memory search \"<query>\"", "output": "ranked fact and journal hits with keys", "source": "org/WORKFLOWS.md; agentsctl memory help", "detect": ["grep -rn \"shared/memory\"", "rg \"shared/memory\""]},
    {"id": "memory-write", "area": "memory", "when": "Record a durable convention or decision that a later run should recall.", "command": "./agentsctl memory write --key <key> --value \"<fact>\" --scope shared", "output": "one JSON confirmation with the stored key", "source": "org/WORKFLOWS.md; agentsctl memory help", "detect": ["cat >> shared/memory/facts.md", "echo >> shared/memory/facts.md"]},
    {"id": "memory-note", "area": "memory", "when": "Journal a run outcome, handoff note or dated status in today's journal (not a durable fact).", "command": "./agentsctl memory note \"<text>\"", "output": "appends a timestamped entry to agents/<agent>/memory/journal/YYYY-MM-DD.md", "source": "org/WORKFLOWS.md#memory-hygiene-durable-facts-only-2026-12-23; system/agentsctl/prompts.py", "detect": ["memory/journal"]},
    {"id": "project-new", "area": "projects", "when": "Bootstrap a project: dry-run by default, then re-run with --apply.", "command": "./agentsctl project new --slug <slug> --template <python|node|static|godot> --purpose \"<purpose>\"", "output": "step table (skip/dry-run/apply) and the registered project", "source": "org/WORKFLOWS.md#project-bootstrap", "detect": ["gh repo create", "mkdir -p projects/"]},
    {"id": "worktree-ensure", "area": "projects", "when": "Create the first task worktree and branch for a registered project.", "command": "./agentsctl worktree ensure --project <slug>", "output": "the worktree path and branch name", "source": "org/WORKFLOWS.md#project-bootstrap step 6", "detect": ["git worktree add", "git clone "]},
    {"id": "report-pdf", "area": "artifacts", "when": "The human asks for a report or information: render Markdown to a styled PDF instead of plaintext.", "command": "python3 recipes/report_pdf/generate.py --spec <spec.json> --out <dir>", "output": "<name>.pdf plus the <name>.md source and recipe-report.json with both tool versions", "source": "org/WORKFLOWS.md#report-and-information-requests-default-to-pdf; creators/recipes/report_pdf; shared policy.report-default-pdf-artifact", "detect": ["--with reportlab", "pip install reportlab", "import reportlab"]},
    {"id": "finish", "area": "delivery", "when": "Close a run: write result.json in one call and validate the done repo-work verify rule.", "command": "./agentsctl finish --status <status> --summary '<summary>' [--verify '<cmd>']", "output": "one JSON result written to result.json; a verify refusal exits 2", "source": "org/WORKFLOWS.md#output-contract; system/agentsctl/finish.py; docs/cli-ref.md", "detect": ["cat > runtime/out", "tee runtime/out", ">> runtime/out"]},
    {"id": "backlog-add", "area": "planning", "when": "File one new backlog row (ready, or gated with --gate) without hand-editing markdown.", "command": "./agentsctl backlog add --id SI-<n> --area <area> --item '<item>' --size S", "output": "the appended row; refuses an existing id", "source": "org/SELF-IMPROVEMENT.md; docs/cli-ref.md", "detect": [">> org/SELF-IMPROVEMENT.md", "echo \"| SI-"]},
    {"id": "outbox-send", "area": "email", "when": "Email a human, ping a peer site or send a report body without SMTP egress.", "command": "./agentsctl outbox send --to <agent or address> --subject '<subject>' --body-file <path>", "output": "a queued outbox item with its message id", "source": "org/WORKFLOWS.md#outbound-email; docs/cli-ref.md", "detect": ["sendmail ", "mail -s", "smtplib"]},
    {"id": "worktree-private", "area": "projects", "when": "Create your own private task worktree and branch before editing a project checkout.", "command": "./agentsctl worktree private --task <slug>", "output": "the private worktree path and branch", "source": "org/WORKFLOWS.md#worktrees; docs/cli-ref.md", "detect": ["git worktree add -b agent/", "git worktree add ../"]},
    {"id": "artifact-add", "area": "artifacts", "when": "Store one generated artifact with provenance instead of leaving it in runtime/tmp.", "command": "./agentsctl artifact add --source <path> --type <type> --title '<title>' --tool <tool>", "output": "one artifact id and meta.json; --tool is required", "source": "org/WORKFLOWS.md#artifacts; docs/cli-ref.md", "detect": ["cp .*runtime/artifacts", "mv .*runtime/artifacts"]},
    {"id": "artifact-deliver", "area": "artifacts", "when": "Deliver a stored artifact to the requester (attaches when it fits, else a panel link).", "command": "./agentsctl artifact deliver <id> --to <address> --ticket <ticket>", "output": "one outbox item or panel-link email; never hand-attach the original", "source": "org/WORKFLOWS.md#artifacts; docs/cli-ref.md", "detect": ["mutt -a ", "mail -a "]},
    {"id": "tools-index", "area": "tooling", "when": "Before writing a one-liner, check whether a compact recipe already exists.", "command": "./agentsctl tools index", "output": "one line per recipe: id, when-to-use and command", "source": "this catalog; SI-050"},
    {"id": "chess-stockfish-smoke", "area": "testing", "when": "Before/after engine work on chess-trainer: prove the installed Stockfish binary with UCI play and analysis and no orphan process.", "command": "tools/smoke-engine.sh", "output": "engine/play/analysis lines and SMOKE OK (exit 0), or SKIP when no engine binary is installed", "source": "Qwarkster/chess-trainer tools/smoke-engine.sh; plan L8 (T3.3); recurring Wave 1/3 handoffs", "detect": ["tools/smoke-engine.sh"]},
    {"id": "chess-visual-qa", "area": "testing", "when": "Visual/a11y QA for chess-trainer web: run the offline Playwright harness against a local server.", "command": "cd scripts/visual && env -u DISPLAY node run_qa.mjs --out <abs-artifact-dir>", "output": "screenshots, axe/console/remote checks and report JSON under <abs-artifact-dir>", "source": "Qwarkster/chess-trainer scripts/visual/run_qa.mjs; shared memory chess.qa-commands; plan L5/L8 (T3.3)", "detect": ["scripts/visual/run_qa.mjs"]}
  ]
};
const toolsView = { q: "", mode: "all", data: null, live: false,
                    liveTried: false, loadingLive: false, liveError: "" };
function toolsDecode(value) {
  return String(value == null ? "" : value)
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}
function toolsStripHtml(html) {
  return toolsDecode(String(html == null ? "" : html).replace(/<[^>]*>/g, " "))
    .replace(/\s+/g, " ").trim();
}
function toolsSectionKey(title) {
  const norm = String(title == null ? "" : title).toLowerCase()
    .replace(/[^a-z0-9]+/g, " ").trim();
  if (norm === "what i do" || norm === "purpose") return "what";
  if (norm === "skills and tools" || norm === "allowed actions") return "tools";
  if (norm === "boundaries" || norm === "non goals") return "boundaries";
  if (norm === "hand off to") return "handoffs";
  return "extra";
}
function toolsParseIndexHtml(html) {
  const body = /<tbody[^>]*>([\s\S]*?)<\/tbody>/i.exec(String(html || ""));
  if (!body) return [];
  const rows = [];
  const rowRe = /<tr[^>]*>([\s\S]*?)<\/tr>/gi;
  let row;
  while ((row = rowRe.exec(body[1]))) {
    const cells = [];
    const cellRe = /<td[^>]*>([\s\S]*?)<\/td>/gi;
    let cell;
    while ((cell = cellRe.exec(row[1]))) cells.push(toolsStripHtml(cell[1]));
    if (cells.length < 4) continue;
    const name = cells[0];
    if (!/^[a-z0-9][a-z0-9-]*$/.test(name)) continue;
    rows.push({ name: name, role: cells[1], type: cells[2], summary: cells[3],
                sheet: TOOLS_SHEET_PREFIX + name + "/CAPABILITIES.md" });
  }
  return rows;
}
function toolsSplitSheetHtml(html) {
  const source = String(html || "");
  const heads = [];
  const headRe = /<h2[^>]*>([\s\S]*?)<\/h2>/gi;
  let match;
  while ((match = headRe.exec(source))) {
    heads.push({ title: toolsStripHtml(match[1]), start: match.index,
                 body: match.index + match[0].length });
  }
  const preambleEnd = heads.length ? heads[0].start : source.length;
  const preamble = source.slice(0, preambleEnd)
    .replace(/<h1[^>]*>[\s\S]*?<\/h1>/i, "").trim();
  const sections = heads.map((head, index) => {
    const end = index + 1 < heads.length ? heads[index + 1].start : source.length;
    return { key: toolsSectionKey(head.title), title: head.title,
             html: source.slice(head.body, end).trim() };
  });
  return { preamble: preamble, sections: sections };
}
function toolsInline(text) {
  let out = escHtml(String(text == null ? "" : text));
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  return out;
}
function toolsTerms(query) {
  return String(query == null ? "" : query).toLowerCase().split(/\s+/)
    .filter((term) => term).slice(0, 8);
}
function toolsRoleText(role) {
  const parts = [role.name, role.role, role.type, role.summary, role.sheet || ""];
  (role.sections || []).forEach((section) => {
    parts.push(section.title || "", toolsStripHtml(section.html || ""));
  });
  parts.push(toolsStripHtml(role.preamble || ""));
  return parts.join(" ").toLowerCase();
}
function toolsRecipeText(recipe) {
  return [recipe.id, recipe.area, recipe.when, recipe.command, recipe.output,
          recipe.source, (recipe.detect || []).join(" ")]
    .join(" ").toLowerCase();
}
function toolsMatches(text, terms) {
  return terms.every((term) => text.indexOf(term) >= 0);
}
function toolsFilter(data, query, mode) {
  const terms = toolsTerms(query);
  const roles = (data && Array.isArray(data.roles)) ? data.roles : [];
  const recipes = (data && Array.isArray(data.recipes)) ? data.recipes : [];
  const showRoles = mode !== "tools";
  const showTools = mode !== "roles";
  return {
    roles: showRoles ? roles.filter((role) => toolsMatches(toolsRoleText(role), terms)) : [],
    recipes: showTools ? recipes.filter((recipe) => toolsMatches(toolsRecipeText(recipe), terms)) : [],
    totalRoles: roles.length, totalRecipes: recipes.length,
    showRoles: showRoles, showTools: showTools, terms: terms,
  };
}
function toolsRecipeGroups(recipes) {
  const order = [];
  const groups = {};
  (recipes || []).forEach((recipe) => {
    const area = String(recipe.area || "other");
    if (!groups[area]) { groups[area] = []; order.push(area); }
    groups[area].push(recipe);
  });
  return order.map((area) => ({ area: area, recipes: groups[area] }));
}
function toolsSectionHtml(section) {
  const html = section && section.html ? section.html : "";
  return '<section class="tl-sec tl-sec-' + escHtml((section && section.key) || "extra") + '">' +
    '<h4 class="tl-sec-title">' + escHtml((section && section.title) || "") + "</h4>" +
    (html ? '<div class="markdown tl-md">' + html + "</div>"
          : '<div class="empty tl-sec-empty">No details.</div>') +
    "</section>";
}
function toolsRoleHtml(role, terms) {
  const searchTerms = Array.isArray(terms) ? terms : [];
  const sections = Array.isArray(role.sections) ? role.sections : [];
  const core = [];
  TOOLS_CORE_SECTIONS.forEach((key) => {
    sections.forEach((section) => {
      if ((section.key || "extra") === key) core.push(section);
    });
  });
  const extras = sections.filter((section) =>
    TOOLS_CORE_SECTIONS.indexOf(section.key || "extra") < 0);
  const preamble = role.preamble || "";
  const coreText = core.map((section) =>
    ((section.title || "") + " " + toolsStripHtml(section.html || "")).toLowerCase()).join(" ");
  const extraText = ((preamble ? toolsStripHtml(preamble) : "") + " " +
    extras.map((section) => (section.title || "") + " " +
      toolsStripHtml(section.html || "")).join(" ")).toLowerCase();
  const openExtras = searchTerms.length > 0 && toolsMatches(extraText, searchTerms) &&
    !toolsMatches(coreText, searchTerms);
  const extraHtml = [];
  if (preamble) {
    extraHtml.push('<div class="markdown tl-md tl-preamble">' + preamble + "</div>");
  }
  extras.forEach((section) => { extraHtml.push(toolsSectionHtml(section)); });
  let html = '<article class="tl-role" data-tools-role="' + escHtml(role.name || "") + '">' +
    '<div class="tl-role-head">' +
      '<h3 class="tl-role-name">' + escHtml(role.name || "") + "</h3>" +
      (role.role ? '<span class="tl-pill tl-role-title">' + escHtml(role.role) + "</span>" : "") +
      (role.type ? '<span class="tl-pill tl-role-type">' + escHtml(role.type) + "</span>" : "") +
    "</div>" +
    (role.summary ? '<p class="tl-summary">' + toolsInline(role.summary) + "</p>" : "");
  core.forEach((section) => { html += toolsSectionHtml(section); });
  if (!core.length && !extras.length && !preamble && !role.sheetError) {
    html += '<div class="empty tl-sec-empty">No capability sections are listed.</div>';
  }
  if (role.sheetError) {
    html += '<div class="tl-sheet-error" role="status">Full capability sheet unavailable: ' +
      escHtml(role.sheetError) + "</div>";
  }
  if (role.sheetNotice) {
    html += '<div class="tl-sheet-note" role="status">' +
      escHtml(role.sheetNotice) + "</div>";
  }
  if (extraHtml.length) {
    html += '<details class="tl-more"' + (openExtras ? " open" : "") + ">" +
      '<summary>More details <span class="dim">(' + extraHtml.length + ")</span></summary>" +
      '<div class="tl-more-body">' + extraHtml.join("") + "</div></details>";
  }
  if (role.sheet) {
    html += '<div class="tl-sheet-path dim">' + escHtml(role.sheet) + "</div>";
  }
  return html + "</article>";
}
function toolsRecipeHtml(recipe) {
  return '<article class="tl-tool" data-tools-tool="' + escHtml(recipe.id || "") + '">' +
    '<div class="tl-tool-head">' +
      '<span class="tl-tool-id">' + escHtml(recipe.id || "") + "</span>" +
      '<span class="tl-pill tl-tool-area">' + escHtml(recipe.area || "other") + "</span>" +
    "</div>" +
    '<p class="tl-when">' + toolsInline(recipe.when || "") + "</p>" +
    '<pre class="tl-cmd"><code>' + escHtml(recipe.command || "") + "</code></pre>" +
    (recipe.output ? '<div class="tl-out"><span class="tl-k">Output</span> ' +
      toolsInline(recipe.output) + "</div>" : "") +
    (recipe.source ? '<div class="tl-source dim">' + toolsInline(recipe.source) + "</div>" : "") +
    "</article>";
}
function toolsRender() {
  const box = $("#tools-list");
  if (!box) return;
  const view = toolsView;
  const data = view.data;
  const count = $("#tools-count");
  const status = $("#tools-status");
  const res = data ? toolsFilter(data, view.q, view.mode) : null;
  box.classList.remove("empty");
  if (!data || !res) {
    box.innerHTML = '<div class="empty" role="status" aria-live="polite">' +
      "No tools or capabilities are available yet.</div>";
    if (count) count.textContent = "";
    if (status) status.textContent = "";
    return;
  }
  if (count) count.textContent = res.totalRoles + " roles · " + res.totalRecipes + " tools";
  const shown = [];
  if (res.showRoles) {
    shown.push(res.roles.length + (res.roles.length === res.totalRoles ? "" : " of " + res.totalRoles) + " roles");
  }
  if (res.showTools) {
    shown.push(res.recipes.length + (res.recipes.length === res.totalRecipes ? "" : " of " + res.totalRecipes) + " tools");
  }
  let statusText = "Showing " + shown.join(" · ") + " · " +
    (view.live ? "live from repo" : "bundled snapshot");
  if (view.liveError) statusText += " (" + view.liveError + ")";
  if (status) status.textContent = statusText;
  const reset = $("#tools-reset");
  if (reset) reset.disabled = !view.q && view.mode === "all";
  const hasRoles = res.showRoles && res.roles.length > 0;
  const hasTools = res.showTools && res.recipes.length > 0;
  if (!hasRoles && !hasTools) {
    let message;
    if (!res.totalRoles && !res.totalRecipes) {
      message = "No roles or tool recipes are listed.";
    } else if (!res.terms.length) {
      message = view.mode === "roles" ? "No roles are configured."
        : (view.mode === "tools" ? "No tool recipes are configured."
          : "No roles or tool recipes are listed.");
    } else if (view.mode === "roles") {
      message = "No roles match this search.";
    } else if (view.mode === "tools") {
      message = "No tools match this search.";
    } else {
      message = "No roles or tools match this search.";
    }
    box.innerHTML = '<div class="empty" role="status" aria-live="polite">' +
      escHtml(message) + "</div>";
    return;
  }
  let html = "";
  if (res.showRoles) {
    html += '<section class="tl-block" data-tools-block="roles">' +
      '<h3 class="tl-block-title">Agent roles <span class="dim">' +
      res.roles.length + (res.roles.length === res.totalRoles ? "" : " of " + res.totalRoles) +
      "</span></h3>";
    if (res.roles.length) {
      html += '<div class="tl-roles">' +
        res.roles.map((role) => toolsRoleHtml(role, res.terms)).join("") + "</div>";
    } else {
      html += '<div class="empty">No roles match this search.</div>';
    }
    html += "</section>";
  }
  if (res.showTools) {
    html += '<section class="tl-block" data-tools-block="tools">' +
      '<h3 class="tl-block-title">Tool recipes <span class="dim">' +
      res.recipes.length + (res.recipes.length === res.totalRecipes ? "" : " of " + res.totalRecipes) +
      "</span></h3>";
    if (res.recipes.length) {
      toolsRecipeGroups(res.recipes).forEach((group) => {
        html += '<section class="tl-area" data-tools-area="' + escHtml(group.area) + '">' +
          '<h4 class="tl-area-title">' + escHtml(group.area) + ' <span class="dim">' +
          group.recipes.length + "</span></h4>" +
          '<div class="tl-tools">' + group.recipes.map(toolsRecipeHtml).join("") + "</div>" +
          "</section>";
      });
    } else {
      html += '<div class="empty">No tools match this search.</div>';
    }
    html += "</section>";
  }
  box.innerHTML = html;
}
function toolsSetMode(mode) {
  const next = ["all", "roles", "tools"].indexOf(mode) >= 0 ? mode : "all";
  toolsView.mode = next;
  const group = $("#tools-mode");
  const buttons = group && group.querySelectorAll
    ? Array.prototype.slice.call(group.querySelectorAll("[data-tools-mode]")) : [];
  buttons.forEach((button) => {
    const on = button.getAttribute("data-tools-mode") === next;
    button.classList.toggle("on", on);
    button.setAttribute("aria-pressed", on ? "true" : "false");
  });
  toolsRender();
}
function toolsRoleFromApi(role) {
  const source = role && typeof role === "object" ? role : {};
  const available = source.available !== false;
  const out = {
    name: source.name || "",
    role: source.role || "",
    type: source.type || "",
    summary: source.summary || "",
    sheet: source.sheet || source.source || "",
    preamble: available ? (source.preamble || "") : "",
    sections: available && Array.isArray(source.capabilities) ? source.capabilities : [],
    sheetError: "",
    sheetNotice: "",
  };
  if (!available) {
    out.sheetError = String(source.error || "sheet not available");
  } else if (source.truncated === true) {
    out.sheetNotice = "capability sheet truncated at the read limit";
  }
  return out;
}
async function toolsLoadLive() {
  const payload = await api(TOOLS_API);
  if (!payload || !Array.isArray(payload.roles) || !Array.isArray(payload.recipes)) {
    return null;
  }
  const errors = Array.isArray(payload.errors)
    ? payload.errors.map((item) => String(item)).filter((item) => item) : [];
  if (errors.length) return { roles: [], recipes: [], errors: errors };
  const roles = payload.roles.map(toolsRoleFromApi);
  if (!roles.length) return null;
  return { roles: roles, recipes: payload.recipes, errors: [] };
}
async function toolsRefreshLive(force) {
  const view = toolsView;
  if (view.loadingLive) return;
  if (view.liveTried && !force) return;
  view.loadingLive = true;
  const refresh = $("#tools-refresh");
  if (refresh) refresh.disabled = true;
  try {
    const live = await toolsLoadLive();
    view.liveTried = true;
    if (live && live.errors.length) {
      view.data = TOOLS_INVENTORY;
      view.live = false;
      view.liveError = "live refresh: " + live.errors.slice(0, 3).join("; ");
    } else if (live && live.roles.length) {
      view.data = Object.assign({}, TOOLS_INVENTORY, {
        roles: live.roles, recipes: live.recipes });
      view.live = true;
      view.liveError = "";
    } else {
      view.data = TOOLS_INVENTORY;
      view.live = false;
      view.liveError = "";
    }
  } catch (err) {
    view.liveTried = true;
    view.data = TOOLS_INVENTORY;
    view.live = false;
    view.liveError = "live refresh unavailable";
  }
  view.loadingLive = false;
  if (refresh) refresh.disabled = false;
  toolsRender();
}
function toolsEnsureLive() {
  if (toolsView.liveTried || toolsView.loadingLive) return;
  toolsRefreshLive(false);
}
function initToolsInventory() {
  const box = $("#tools-list");
  if (!box) return;
  toolsView.data = TOOLS_INVENTORY;
  const q = $("#tools-q");
  if (q) {
    q.addEventListener("input", () => {
      toolsView.q = String(q.value || "").slice(0, TOOLS_Q_MAX);
      toolsRender();
    });
  }
  const mode = $("#tools-mode");
  if (mode) {
    mode.addEventListener("click", (ev) => {
      const target = ev.target && ev.target.closest
        ? ev.target.closest("[data-tools-mode]") : null;
      if (!target) return;
      toolsSetMode(target.getAttribute("data-tools-mode") || "all");
    });
  }
  const reset = $("#tools-reset");
  if (reset) {
    reset.addEventListener("click", () => {
      toolsView.q = "";
      if (q) q.value = "";
      toolsSetMode("all");
      if (q && q.focus) { try { q.focus(); } catch (e) { /* ignore */ } }
    });
  }
  const refresh = $("#tools-refresh");
  if (refresh) refresh.addEventListener("click", () => toolsRefreshLive(true));
  toolsSetMode("all");
  if (typeof panelOnScreen !== "function" || panelOnScreen("tools")) toolsEnsureLive();
}
// --8<-- end tools-inventory:pure
// ---- Notes: freeform, autosaved markdown --------------------------------
// Host-stored: the notes document lives on this panel's own web server
// (GET/PUT /api/notes) so every browser pointed at this host sees the same
// notes, and nothing is synced between hosts. The client keeps only a
// per-browser markdown-toggle preference and a local draft for a failed save.
// The stored text is raw markdown and the panel paints it with textContent
// only (a textarea and tab labels), so a note can never inject markup.
// --8<-- notes:pure
const NOTES_API = "/api/notes";
const NOTES_KEY = "agents.notes.v1";             // legacy client-only payload
const NOTES_VERSION = 1;
const NOTES_MD_KEY = "agents.notes.md.v1";       // toolbar toggle, per browser
const NOTES_DRAFT_KEY = "agents.notes.draft.v1"; // unsent edits, per browser
// Debounce on input; the cap is 600ms, so 400 finishes before a reload.
const NOTES_SAVE_MS = 400;
const NOTES_NOTE_CAP = 50;
const NOTES_BODY_CAP = 8192;
const NOTES_DOC_CAP = 131072;
// The server measures the serialized document it writes to disk, which adds
// "title":"" (11 bytes) per note plus saved_at (34 bytes); at the 50-note cap
// that overhead is at most 584 bytes. Keep 1 KiB of headroom so a document the
// client accepts is never rejected with 413.
const NOTES_DOC_MARGIN = 1024;
const NOTES_DOC_LIMIT = NOTES_DOC_CAP - NOTES_DOC_MARGIN;
const NOTES_NEAR_CAP = 45;
const NOTES_BACKOFF_MS = [1000, 2000, 4000, 8000, 15000, 30000];
// The markers a toolbar button wraps around (or removes from) a selection.
const NOTES_MARKS = { bold: "**", italic: "_", code: "`" };
const NOTES_BULLET = "- ";
function notesBytes(text) {
  const value = String(text == null ? "" : text);
  try { return new TextEncoder().encode(value).length; }
  catch (e) { return unescape(encodeURIComponent(value)).length; }
}
function notesNewId() {
  return "n" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}
function notesBlank() {
  return { id: notesNewId(), body: "", updatedAt: 0 };
}
function notesFresh() {
  const note = notesBlank();
  return { notes: [note], activeId: note.id, md: false };
}
// The tab label is the first non-empty line without its markdown prefix,
// shortened so a tab never grows the strip; an empty note keeps its position
// as "Note N".
function notesLabel(note, index) {
  const body = String((note && note.body) || "");
  const lines = body.split("\n");
  let line = "";
  for (let i = 0; i < lines.length; i += 1) {
    const text = lines[i].trim();
    if (text) { line = text.replace(/^(#{1,6}\s+|>\s*|[-*+]\s+)/, ""); break; }
  }
  const label = line || ("Note " + (index + 1));
  return label.length > 32 ? label.slice(0, 31) + "\u2026" : label;
}
function notesFind(state, id) {
  for (let i = 0; i < (state.notes || []).length; i += 1) {
    if (state.notes[i].id === id) return state.notes[i];
  }
  return null;
}
function notesAdd(state) {
  if (state.notes.length >= NOTES_NOTE_CAP) return null;
  const note = notesBlank();
  state.notes.push(note);
  state.activeId = note.id;
  return note;
}
// Remove one note. The last note is never deleted: its text is cleared and the
// tab stays, so the strip can never reach a zero-tab state.
function notesRemove(state, id) {
  let index = -1;
  for (let i = 0; i < state.notes.length; i += 1) {
    if (state.notes[i].id === id) { index = i; break; }
  }
  if (index < 0) return false;
  if (state.notes.length === 1) {
    state.notes[0].body = "";
    state.notes[0].updatedAt = 0;
    state.activeId = state.notes[0].id;
    return true;
  }
  state.notes.splice(index, 1);
  if (!notesFind(state, state.activeId)) {
    state.activeId = state.notes[Math.min(index, state.notes.length - 1)].id;
  }
  return true;
}
function notesSetBody(state, id, body, at) {
  const note = notesFind(state, id);
  if (!note) return false;
  note.body = String(body == null ? "" : body);
  const stamp = Number(at);
  note.updatedAt = Number.isFinite(stamp) ? stamp : 0;
  return true;
}
// Wrap (or unwrap) the selection with a mark and return the text plus the
// selection it should carry, so the caller keeps the caret where the human was
// working. A collapsed selection inserts the pair and lands between them; a
// bullet button prefixes every line the selection touches and removes them
// again when they all already carry a bullet.
function notesWrapSelection(text, start, end, kind) {
  const value = String(text == null ? "" : text);
  const from = Math.max(0, Math.min(Number(start) || 0, value.length));
  const to = Math.max(from, Math.min(Number(end) || 0, value.length));
  if (kind === "list") {
    const lineStart = value.lastIndexOf("\n", from - 1) + 1;
    const lines = value.slice(lineStart, to).split("\n");
    const bulleted = lines.every((line) => line.indexOf(NOTES_BULLET) === 0);
    const block = lines.map((line) => bulleted
      ? line.slice(NOTES_BULLET.length)
      : (line ? NOTES_BULLET + line : NOTES_BULLET)).join("\n");
    return { text: value.slice(0, lineStart) + block + value.slice(to),
             start: lineStart, end: lineStart + block.length };
  }
  const mark = NOTES_MARKS[kind];
  if (!mark) return null;
  const inner = value.slice(from, to);
  if (inner && value.slice(from - mark.length, from) === mark &&
      value.slice(to, to + mark.length) === mark) {
    return { text: value.slice(0, from - mark.length) + inner +
                   value.slice(to + mark.length),
             start: from - mark.length, end: to - mark.length };
  }
  return { text: value.slice(0, from) + mark + inner + mark + value.slice(to),
           start: from + mark.length, end: to + mark.length };
}
// A stamp accepts the epoch milliseconds the panel stores or an ISO string the
// server may echo back, so either direction compares correctly.
function notesStamp(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const at = Date.parse(String(value == null ? "" : value));
  return Number.isFinite(at) ? at : 0;
}
// Map a server note list into the panel's shape. One malformed row is skipped
// instead of blanking the whole panel; a repeated id keeps the first.
function notesDocNotes(raw) {
  const out = [];
  const list = Array.isArray(raw) ? raw : [];
  for (let i = 0; i < list.length; i += 1) {
    const note = list[i];
    if (!note || typeof note !== "object") continue;
    if (typeof note.id !== "string" || !note.id) continue;
    if (typeof note.body !== "string") continue;
    if (notesFind({ notes: out }, note.id)) continue;
    out.push({ id: note.id, body: note.body,
               updatedAt: notesStamp(note.updated_at != null
                 ? note.updated_at : note.updatedAt) });
  }
  return out;
}
function notesFromDoc(raw) {
  if (!raw || typeof raw !== "object") return null;
  const rev = Number(raw.rev);
  if (!Number.isFinite(rev) || rev < 0) return null;
  if (!Array.isArray(raw.notes)) return null;
  const notes = notesDocNotes(raw.notes);
  if (!notes.length) return null;
  return { rev: rev, notes: notes, activeId: notes[0].id };
}
// The wire document: the full note list plus the rev last read.
function notesToDoc(state, rev) {
  const at = Number(rev);
  return {
    rev: Number.isFinite(at) && at > 0 ? at : 0,
    notes: state.notes.map((note) => ({
      id: note.id,
      body: note.body,
      updated_at: new Date(note.updatedAt || Date.now()).toISOString(),
    })),
  };
}
// Merge by note id, keeping the newer updated_at. Remote order wins so a note
// another machine added keeps its position; local-only notes append.
// A merge while the human is typing must never replace the note under the
// caret: that text is the newest by definition and rewriting the editor would
// move the caret and drop keystrokes. Everything else still merges.
function notesMergeKeepingActive(localState, remoteNotes) {
  const active = notesFind(localState, localState.activeId);
  const merged = notesMerge(localState.notes, remoteNotes);
  if (!active) return merged;
  for (let i = 0; i < merged.length; i += 1) {
    if (merged[i].id === active.id) merged[i] = active;
  }
  return merged;
}
function notesMerge(localNotes, remoteNotes) {
  const merged = [];
  const seen = {};
  (remoteNotes || []).forEach((note) => {
    if (!note || !note.id) return;
    seen[note.id] = true;
    const local = notesFind({ notes: localNotes || [] }, note.id);
    merged.push(!local || (note.updatedAt || 0) >= (local.updatedAt || 0)
      ? note : local);
  });
  (localNotes || []).forEach((note) => {
    if (!note || !note.id || seen[note.id]) return;
    merged.push(note);
  });
  return merged;
}
// The caps are stated before the request, so a note that would be rejected is
// never silently truncated and never lost: the text stays in the editor and a
// draft keeps it locally.
function notesCaps(state) {
  const notes = state.notes || [];
  if (notes.length > NOTES_NOTE_CAP) {
    return "Too many notes: the limit is " + NOTES_NOTE_CAP + ".";
  }
  for (let i = 0; i < notes.length; i += 1) {
    if (notesBytes(notes[i].body) > NOTES_BODY_CAP) {
      return "Note " + (i + 1) + " is over the " +
        Math.round(NOTES_BODY_CAP / 1024) + " KiB limit.";
    }
  }
  if (notesBytes(JSON.stringify(notesToDoc(state, 0))) > NOTES_DOC_LIMIT) {
    return "Notes are over the " + Math.round(NOTES_DOC_LIMIT / 1024) +
      " KiB document limit.";
  }
  return "";
}
function notesNearCap(state) {
  const count = (state.notes || []).length;
  if (count >= NOTES_NOTE_CAP) {
    return "Note limit reached (" + NOTES_NOTE_CAP + "): remove one to add another.";
  }
  if (count >= NOTES_NEAR_CAP) return count + " of " + NOTES_NOTE_CAP + " notes used.";
  return "";
}
// The legacy client-only payload (agents.notes.v1). It is read once, merged
// into the server document, and removed only after a successful save.
function notesCoerce(raw) {
  if (!raw || typeof raw !== "object") return null;
  if (raw.v !== NOTES_VERSION) return null;
  if (!Array.isArray(raw.notes) || !raw.notes.length) return null;
  const notes = [];
  for (let i = 0; i < raw.notes.length; i += 1) {
    const note = raw.notes[i];
    if (!note || typeof note !== "object") return null;
    if (typeof note.id !== "string" || !note.id) return null;
    if (typeof note.body !== "string") return null;
    notes.push({ id: note.id, body: note.body,
                 updatedAt: notesStamp(note.updatedAt) });
  }
  const ids = notes.map((note) => note.id);
  for (let i = 0; i < ids.length; i += 1) {
    if (ids.indexOf(ids[i]) !== i) return null;
  }
  return { notes: notes, activeId: ids[0] };
}
function notesLegacyFrom(rawText) {
  try { return notesCoerce(JSON.parse(rawText || "null")); }
  catch (e) { return null; }
}
// The local draft keeps unsent text across a failed save and a reload. It is
// merged into the server document by id, so adopting it can never overwrite a
// version that is newer.
function notesDraftFrom(rawText) {
  try {
    const raw = JSON.parse(rawText || "null");
    if (!raw || !Array.isArray(raw.notes)) return null;
    const notes = notesDocNotes(raw.notes);
    if (!notes.length) return null;
    const activeId = notesFind({ notes: notes }, raw.activeId)
      ? raw.activeId : notes[0].id;
    return { notes: notes, activeId: activeId };
  } catch (e) { return null; }
}
function notesDraftPayload(state) {
  return JSON.stringify({ notes: state.notes, activeId: state.activeId });
}
// --8<-- end notes:pure
// The live view: the panel's state plus what the next request needs (the rev
// last read) and what the human needs to see (a save or load failure, the
// near-limit notice, backoff timers).
const notesView = {
  state: notesFresh(), rev: 0, dirty: false, saving: false, queued: false,
  loaded: false, timer: 0, retryTimer: 0, retry: 0, loadTimer: 0,
  loadRetry: 0, error: "", loadError: false,
  // gen moves on every edit. A save that started before an edit must not
  // clear dirty, or the edit made while the request was in flight would be
  // silently dropped.
  gen: 0,
};
function notesReadMd() {
  try { return localStorage.getItem(NOTES_MD_KEY) === "1"; }
  catch (e) { return false; }
}
function notesWriteMd(on) {
  try { localStorage.setItem(NOTES_MD_KEY, on ? "1" : "0"); }
  catch (e) { /* a blocked store only loses the preference */ }
}
function notesSaveDraft() {
  try { localStorage.setItem(NOTES_DRAFT_KEY, notesDraftPayload(notesView.state)); }
  catch (e) { /* the text stays in the editor; a draft is best effort */ }
}
function notesClearDraft() {
  try { localStorage.removeItem(NOTES_DRAFT_KEY); } catch (e) { /* ignore */ }
}
function notesClearLegacy() {
  try { localStorage.removeItem(NOTES_KEY); } catch (e) { /* ignore */ }
}
function notesStatusText() {
  if (notesView.error) return notesView.error;
  if (notesView.loadError) return "Could not load notes from this host - retrying";
  return notesNearCap(notesView.state);
}
function notesSetStatus(override) {
  const el = $("#notes-status");
  if (!el) return;
  const text = override != null ? override : notesStatusText();
  el.textContent = text;
  el.classList.toggle("bad", override == null && !!notesView.error);
  el.classList.toggle("warn", !!text && (override != null || !notesView.error));
}
function notesActive() {
  const state = notesView.state;
  return notesFind(state, state.activeId) || state.notes[0];
}
// Keep the active tab's label in step with the first line while typing. Only
// the label text changes: rebuilding the strip here would move focus.
function notesRefreshLabel() {
  const state = notesView.state;
  const tab = document.getElementById("notes-tab-" + state.activeId);
  if (!tab) return;
  const note = notesActive();
  let index = 0;
  for (let i = 0; i < state.notes.length; i += 1) {
    if (state.notes[i].id === note.id) { index = i; break; }
  }
  const label = notesLabel(note, index);
  if (tab.textContent !== label) {
    tab.textContent = label;
    tab.title = label;
  }
}
function notesRenderEditor(place) {
  const editor = $("#notes-body");
  const panel = $("#notes-editor");
  const active = notesActive();
  const tab = document.getElementById("notes-tab-" + notesView.state.activeId);
  if (editor) {
    editor.value = active ? active.body : "";
    if (place) {
      try {
        editor.setSelectionRange(editor.value.length, editor.value.length);
      } catch (e) { /* the editor is not focusable yet */ }
    }
  }
  if (panel && tab) panel.setAttribute("aria-labelledby", tab.id);
}
function notesRenderToolbar() {
  const bar = $("#notes-toolbar");
  const button = $("#notes-md-toggle");
  const on = notesView.state.md === true;
  if (bar) bar.hidden = !on;
  if (button) button.setAttribute("aria-pressed", on ? "true" : "false");
}
// Rebuild the tab strip from the state. Every value is set as textContent, so
// a note body is never parsed as markup. `focusId` restores focus to one tab
// after the rebuild, which is what keeps arrow-key navigation usable.
function notesRenderTabs(focusId) {
  const strip = $("#notes-tabs");
  if (!strip) return;
  const state = notesView.state;
  strip.textContent = "";
  state.notes.forEach((note, index) => {
    const active = note.id === state.activeId;
    const label = notesLabel(note, index);
    const wrap = document.createElement("span");
    wrap.className = "notes-tab" + (active ? " on" : "");
    const tab = document.createElement("button");
    tab.type = "button";
    tab.id = "notes-tab-" + note.id;
    tab.className = "notes-tab-btn";
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.setAttribute("aria-controls", "notes-editor");
    tab.tabIndex = active ? 0 : -1;
    tab.setAttribute("data-note", note.id);
    tab.textContent = label;
    tab.title = label;
    wrap.appendChild(tab);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "notes-tab-x";
    remove.setAttribute("data-remove", note.id);
    remove.setAttribute("aria-label", "Remove note " + (index + 1));
    remove.title = "Remove note " + (index + 1);
    remove.textContent = "\u00d7";
    wrap.appendChild(remove);
    strip.appendChild(wrap);
  });
  const full = state.notes.length >= NOTES_NOTE_CAP;
  const add = document.createElement("button");
  add.type = "button";
  add.id = "notes-add";
  add.className = "notes-add";
  add.disabled = full;
  add.setAttribute("aria-disabled", full ? "true" : "false");
  add.setAttribute("aria-label",
    full ? "Note limit reached (" + NOTES_NOTE_CAP + ")" : "Add a new note");
  add.title = add.getAttribute("aria-label");
  add.textContent = "+";
  strip.appendChild(add);
  if (focusId) {
    const target = document.getElementById("notes-tab-" + focusId);
    if (target) target.focus();
  }
}
// Adopt a fetched document. Unsaved local edits (or a restored draft) are
// merged by id, never replaced; without them the server document is adopted
// as-is. The editor keeps its caret while the human is typing, so only the tab
// strip is rebuilt in that case.
function notesAdopt(raw) {
  const remote = notesFromDoc(raw);
  notesView.loaded = true;
  notesView.loadError = false;
  notesView.loadRetry = 0;
  if (!remote) { notesSetStatus(); return; }
  notesView.rev = remote.rev;
  if (notesView.dirty) {
    notesView.state.notes = notesMergeKeepingActive(notesView.state, remote.notes);
    if (!notesFind(notesView.state, notesView.state.activeId)) {
      notesView.state.activeId = notesView.state.notes[0].id;
    }
    notesRenderTabs(notesView.state.activeId);
    notesRefreshLabel();
  } else {
    notesView.state.notes = remote.notes;
    notesView.state.activeId = remote.activeId;
    notesRenderTabs();
    notesRenderEditor();
  }
  notesSetStatus();
}
function notesLoadFailed() {
  notesView.loadError = true;
  notesView.loadRetry += 1;
  notesSetStatus();
  const wait = NOTES_BACKOFF_MS[Math.min(notesView.loadRetry - 1,
                                         NOTES_BACKOFF_MS.length - 1)];
  if (notesView.loadTimer) clearTimeout(notesView.loadTimer);
  notesView.loadTimer = setTimeout(() => {
    notesView.loadTimer = 0;
    notesFetch();
  }, wait);
}
async function notesFetch() {
  try {
    const raw = await api(NOTES_API);
    notesAdopt(raw);
  } catch (err) {
    notesLoadFailed();
  }
}
function notesEnsureLoaded() {
  if (notesView.loaded || notesView.fetching) return;
  notesView.fetching = true;
  notesFetch().finally(() => { notesView.fetching = false; });
}
// Persist the whole document with the rev last read. A 409 means another
// browser saved first: refetch, merge by id keeping the newer updated_at, and
// retry exactly once. Any other failure keeps the text editable, stores a
// draft and retries with backoff.
async function notesPush() {
  if (notesView.timer) {
    clearTimeout(notesView.timer);
    notesView.timer = 0;
  }
  if (notesView.saving) { notesView.queued = true; return; }
  const caps = notesCaps(notesView.state);
  if (caps) {
    notesSaveDraft();
    notesView.error = "";
    notesSetStatus(caps);
    return;
  }
  if (!notesView.dirty) return;
  notesView.saving = true;
  const gen = notesView.gen;
  try {
    const send = () => api(NOTES_API, {
      method: "PUT",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(notesToDoc(notesView.state, notesView.rev)),
    });
    let raw;
    try {
      raw = await send();
    } catch (err) {
      if (!err || err.status !== 409) throw err;
      const fresh = await api(NOTES_API);
      const remote = notesFromDoc(fresh);
      if (remote) {
        notesView.rev = remote.rev;
        notesView.state.notes =
          notesMergeKeepingActive(notesView.state, remote.notes);
        if (!notesFind(notesView.state, notesView.state.activeId)) {
          notesView.state.activeId = notesView.state.notes[0].id;
        }
        notesRenderTabs(notesView.state.activeId);
        notesRefreshLabel();
      }
      raw = await send();
    }
    // The PUT echo is our own document: only its rev is news. Merging it back
    // would let the echo of an older body overwrite an edit made while the
    // request was in flight (the panel's state is newer than the response).
    const saved = notesFromDoc(raw);
    if (saved) notesView.rev = saved.rev;
    else if (raw && Number.isFinite(Number(raw.rev))) {
      notesView.rev = Number(raw.rev);
    }
    notesView.retry = 0;
    notesView.error = "";
    if (notesView.retryTimer) {
      clearTimeout(notesView.retryTimer);
      notesView.retryTimer = 0;
    }
    if (notesView.gen === gen) {
      notesView.dirty = false;
      notesClearDraft();
    } else {
      // Edits landed while this request was in flight: keep them dirty so the
      // queued pass sends them instead of pretending they were saved.
      notesView.queued = true;
    }
    // The legacy client-only payload is cleared only now, after a save that
    // included its notes.
    notesClearLegacy();
    notesSetStatus();
  } catch (err) {
    notesSaveDraft();
    notesView.error = "Not saved - retrying";
    notesView.retry += 1;
    notesSetStatus();
    const wait = NOTES_BACKOFF_MS[Math.min(notesView.retry - 1,
                                           NOTES_BACKOFF_MS.length - 1)];
    if (notesView.retryTimer) clearTimeout(notesView.retryTimer);
    notesView.retryTimer = setTimeout(() => {
      notesView.retryTimer = 0;
      if (notesView.dirty) notesPush();
    }, wait);
  } finally {
    notesView.saving = false;
    if (notesView.queued) {
      notesView.queued = false;
      notesScheduleSave();
    }
  }
}
function notesScheduleSave() {
  notesView.gen += 1;
  notesView.dirty = true;
  if (notesView.timer) clearTimeout(notesView.timer);
  notesView.timer = setTimeout(() => {
    notesView.timer = 0;
    notesPush();
  }, NOTES_SAVE_MS);
}
// A blur, a hidden tab or a page unload is the last chance to persist a
// pending debounce. The draft is written first so no text can be lost even if
// the page is torn down before the request completes.
function notesFlush() {
  if (!notesView.dirty) return;
  notesSaveDraft();
  if (notesView.timer) {
    clearTimeout(notesView.timer);
    notesView.timer = 0;
  }
  notesPush();
}
function initNotes() {
  const panel = panelEl("notes");
  const strip = $("#notes-tabs");
  const editor = $("#notes-body");
  if (!panel || !strip || !editor) return;
  // Restore the per-browser preferences and any unsent draft first, so the
  // panel paints immediately instead of waiting for the GET.
  notesView.state.md = notesReadMd();
  let draft = null;
  let legacy = null;
  try { draft = notesDraftFrom(localStorage.getItem(NOTES_DRAFT_KEY) || ""); }
  catch (e) { draft = null; }
  try { legacy = notesLegacyFrom(localStorage.getItem(NOTES_KEY) || ""); }
  catch (e) { legacy = null; }
  if (draft) {
    notesView.state.notes = draft.notes;
    notesView.state.activeId = draft.activeId;
    notesView.dirty = true;
  } else if (legacy) {
    notesView.state.notes = legacy.notes;
    notesView.state.activeId = legacy.activeId;
    // Mark dirty so the very first save merges these notes into the server
    // document instead of letting the GET replace them.
    notesView.dirty = true;
  }
  notesRenderTabs();
  notesRenderEditor();
  notesRenderToolbar();
  notesSetStatus();
  editor.addEventListener("input", () => {
    notesSetBody(notesView.state, notesView.state.activeId, editor.value, Date.now());
    notesRefreshLabel();
    notesScheduleSave();
  });
  editor.addEventListener("blur", notesFlush);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { notesFlush(); return; }
    if (!notesView.dirty && !notesView.saving) notesFetch();
  });
  window.addEventListener("pagehide", notesFlush);
  // Another machine viewing this host may have written a note: refresh when
  // this browser has nothing unsaved, so the edit in progress is never lost.
  window.addEventListener("focus", () => {
    if (!notesView.dirty && !notesView.saving) notesFetch();
  });
  strip.addEventListener("click", (e) => {
    const add = e.target.closest("#notes-add");
    if (add) {
      e.preventDefault();
      const note = notesAdd(notesView.state);
      if (!note) { notesSetStatus(); return; }
      notesRenderTabs();
      notesRenderEditor();
      editor.focus();
      editor.setSelectionRange(0, 0);
      notesView.gen += 1;
      notesView.dirty = true;
      notesPush();
      notesSetStatus();
      return;
    }
    const removeButton = e.target.closest("[data-remove]");
    if (removeButton) {
      const id = removeButton.getAttribute("data-remove");
      const note = notesFind(notesView.state, id);
      if (!note) return;
      // A confirm only when text would be lost; an empty note removes silently.
      if (note.body.trim() && typeof window.confirm === "function" &&
          !window.confirm("Remove this note? Its text will be deleted.")) return;
      notesRemove(notesView.state, id);
      notesRenderTabs(notesView.state.activeId);
      notesRenderEditor();
      notesView.gen += 1;
      notesView.dirty = true;
      notesPush();
      notesSetStatus();
      return;
    }
    const tab = e.target.closest('[role="tab"][data-note]');
    if (!tab) return;
    const id = tab.getAttribute("data-note");
    if (!notesFind(notesView.state, id)) return;
    notesView.state.activeId = id;
    notesRenderTabs(id);
    notesRenderEditor();
  });
  // Arrow/Home/End move the selection and the focus together, the ARIA tabs
  // pattern: the editor always shows the focused tab's note.
  strip.addEventListener("keydown", (e) => {
    const tab = e.target.closest('[role="tab"][data-note]');
    if (!tab) return;
    const tabs = Array.prototype.slice.call(
      strip.querySelectorAll('[role="tab"][data-note]'));
    const index = tabs.indexOf(tab);
    if (index < 0) return;
    let next = index;
    if (e.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
    else if (e.key === "ArrowRight") next = (index + 1) % tabs.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = tabs.length - 1;
    else return;
    e.preventDefault();
    const id = tabs[next].getAttribute("data-note");
    if (!notesFind(notesView.state, id)) return;
    notesView.state.activeId = id;
    notesRenderTabs(id);
    notesRenderEditor();
  });
  const toolbar = $("#notes-toolbar");
  if (toolbar) {
    toolbar.addEventListener("click", (e) => {
      const button = e.target.closest("[data-md]");
      if (!button) return;
      e.preventDefault();
      const next = notesWrapSelection(editor.value, editor.selectionStart,
                                      editor.selectionEnd,
                                      button.getAttribute("data-md"));
      if (!next) return;
      editor.value = next.text;
      notesSetBody(notesView.state, notesView.state.activeId, editor.value, Date.now());
      notesRefreshLabel();
      notesScheduleSave();
      editor.focus();
      try { editor.setSelectionRange(next.start, next.end); }
      catch (err) { /* the editor is not focusable yet */ }
    });
  }
  const mdToggle = $("#notes-md-toggle");
  if (mdToggle) {
    mdToggle.addEventListener("click", () => {
      notesView.state.md = !notesView.state.md;
      notesWriteMd(notesView.state.md);
      notesRenderToolbar();
    });
  }
  // Non-blocking: the panel is already editable on one empty note (or the
  // restored draft) while the host document arrives. A draft or legacy payload
  // is pushed once the load settles, so it can never be lost to the GET.
  if (typeof panelOnScreen !== "function" || panelOnScreen("notes")) notesEnsureLoaded();
  if (notesView.dirty) notesScheduleSave();
}
// Boot order: dock first (it paints the tab strip and section controls), then
// the following panel, then the data loaders. Nothing here may read a `let`/
// `const` that is declared below it — a TDZ throw is silent to the human and
// leaves the whole page on "loading…".
initDock();
initOutbox();
initFollow();
initFollowPanel();
initLogFollower();
initNotes();
initProviders();
initProjectServices();
initToolsInventory();
initArtifacts();
initHistory();
initProjectDashboards();
initPrPanel();
initHelp();
// Restore the self-improvement chips before the first backlog render so the
// saved selection paints immediately, with no second refresh.
state.backlogStatuses = loadBacklogStatuses();
loadQueuePrefs();
restoreSelection();
// ---- mobile / tablet shell ---------------------------------------------
// Swipe pages, a tab strip and a pinned Send bar. The gate is matchMedia, so
// a >900px fine-pointer desktop never runs any of it. The desktop dock is
// read-only here: nothing below writes dock.order, composeAt, boxAt or the
// hidden map. The selected page has its own localStorage key.
const MOBILE_MQ = "(max-width: 900px), (pointer: coarse) and (max-width: 1024px)";
const MOBILE_PANEL_KEY = "agents.mobile.panel.v1";
// `selected` is the source of truth: the panel id, never a slot. `index` is
// only its resolved position in the current page list. `programmaticUntil`
// marks the short window in which the scroller is moving itself.
const mobileShell = { on: false, ids: [], index: 0, selected: "",
                     programmaticUntil: 0, settle: 0 };
// --8<-- mobile-shell:pure
function mobilePrefersReduced() {
  try { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; }
  catch (e) { return false; }
}
function mobileScrollBehavior() {
  return mobilePrefersReduced() ? "auto" : "smooth";
}
function readMobilePanel() {
  try { return localStorage.getItem(MOBILE_PANEL_KEY) || ""; } catch (e) { return ""; }
}
function saveMobilePanel(id) {
  try { localStorage.setItem(MOBILE_PANEL_KEY, id); } catch (e) { /* ignore */ }
}
// The pages, in dock order: every panel exactly once, with Interact at its
// own dock slot. Placement, box membership and the desktop hide flags are all
// read-only here and none of them removes a page - the strip is the only
// selector on a phone, so a panel hidden on the desktop (Logs by default) or
// living on another workspace stays reachable, and a box never becomes a page
// of its own.
function mobilePanelIds() {
  // dockOrder() is the page order; an isolated harness binds the same
  // sequence as a plain list, and a page booted without a dock lists nothing.
  const seq = typeof dockOrder === "function"
    ? dockOrder()
    : Array.isArray(dockOrder) ? dockOrder.slice()
    : (typeof dock !== "undefined" && dock && Array.isArray(dock.order)
        ? dock.order.concat([COMPOSE]) : []);
  const out = [];
  const add = (id) => {
    if (!id || out.indexOf(id) >= 0) return;
    if (typeof boxIsContainer === "function" && boxIsContainer(id)) return;
    if (!panelEl(id)) return;
    out.push(id);
  };
  seq.forEach(add);
  // A payload that lost an order slot must not make a panel unreachable.
  if (typeof WORKSPACE_PANELS !== "undefined") WORKSPACE_PANELS.forEach(add);
  if (typeof projectDashPanelIds === "function") projectDashPanelIds().forEach(add);
  return out;
}
// One page per panel, so the slide that reaches a panel is the panel itself.
function mobilePageFor(id) {
  if (!id) return "";
  if (mobileShell.ids.indexOf(id) >= 0) return id;
  return mobilePanelIds().indexOf(id) >= 0 ? id : "";
}
// Everything waiting on the human, from the poll data already in hand:
// inbox messages in needs_input/user_review plus the outbox needs rows.
function mobileNeedsRows() {
  const o = state.overview || {};
  const rows = (o.messages || []).slice();
  try {
    if (typeof outboxUnseenNeeds === "function") rows.push.apply(rows, outboxUnseenNeeds());
  } catch (e) { /* outbox not loaded yet */ }
  const seen = {};
  return rows.filter((m) => {
    if (!m || !m.id || seen[m.id]) return false;
    if (m.state !== "needs_input" && m.state !== "user_review") return false;
    seen[m.id] = true;
    return true;
  });
}
function mobilePages() {
  return mobileShell.ids.map(panelEl).filter(Boolean);
}
function mobileScrollTo(index, animate) {
  const pages = mobilePages();
  if (!pages.length) return;
  const el = pages[Math.max(0, Math.min(pages.length - 1, index))];
  if (!el || typeof el.scrollIntoView !== "function") return;
  // A page jump moves the scroller itself. The settle handler below must not
  // read that movement - nor the zero position a re-render briefly leaves
  // behind - as a human swipe and re-select a neighbouring panel.
  mobileShell.programmaticUntil = Date.now() + (animate ? 900 : 300);
  el.scrollIntoView({ behavior: animate ? mobileScrollBehavior() : "auto",
                      block: "nearest", inline: "start" });
}
// The selected panel id. It survives every re-render and a reload through
// MOBILE_PANEL_KEY; the index is derived from it, never stored on its own.
function mobileSelectedId() {
  return mobileShell.selected || mobileShell.ids[mobileShell.index] || "";
}
// The page the scroller rests on, matched by geometry rather than
// scrollLeft / width: a page gap or padding would otherwise round to a
// neighbouring slot and move the highlight off the selected tab.
function mobilePageAt() {
  const main = document.querySelector("main");
  const pages = mobilePages();
  if (!main || !pages.length) return -1;
  const origin = main.getBoundingClientRect
    ? main.getBoundingClientRect().left : 0;
  const width = main.clientWidth || 1;
  let best = 0;
  let bestDist = Infinity;
  pages.forEach((el, index) => {
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const dist = rect ? Math.abs(rect.left - origin)
      : Math.abs(index * width - main.scrollLeft);
    if (dist < bestDist) { bestDist = dist; best = index; }
  });
  return best;
}
function syncMobileTabs() {
  const nav = $("#mobile-tabs");
  if (!nav) return;
  const current = mobileSelectedId();
  Array.prototype.forEach.call(nav.querySelectorAll("[data-mobile-tab]"), (btn) => {
    const on = btn.dataset.mobileTab === current;
    btn.setAttribute("aria-selected", on ? "true" : "false");
    btn.tabIndex = on ? 0 : -1;
    if (on && nav.scrollWidth > nav.clientWidth) {
      const left = btn.offsetLeft - (nav.clientWidth - btn.offsetWidth) / 2;
      nav.scrollTo({ left: Math.max(0, left), behavior: mobileScrollBehavior() });
    }
  });
}
function updateMobileBar() {
  const bar = $("#mobile-bar");
  const btn = $("#mobile-send");
  if (!bar || !btn) return;
  // Interact is its own page: the pinned bar turns into that form's submit
  // button only while its page is selected.
  const composing = !!mobileSelectedId() && mobilePageFor(COMPOSE) === mobileSelectedId();
  bar.classList.toggle("composing", composing);
  btn.textContent = composing ? "Send" : "Interact";
  if (composing) {
    // Submit the real form so native required-field validation still runs.
    btn.setAttribute("type", "submit");
    btn.setAttribute("form", "send");
  } else {
    btn.setAttribute("type", "button");
    btn.removeAttribute("form");
  }
}
function updateMobileBadges() {
  const nav = $("#mobile-tabs");
  if (!nav) return;
  const rows = mobileNeedsRows();
  const needsInput = rows.filter((m) => m.state === "needs_input").length;
  Array.prototype.forEach.call(nav.querySelectorAll("[data-mobile-tab]"), (btn) => {
    const id = btn.dataset.mobileTab;
    const wait = id === "inbox" ? rows.length
      : (id === "outbox" ? needsInput : 0);
    const dot = btn.querySelector(".mt-badge");
    if (dot) { dot.textContent = wait ? String(wait) : ""; dot.hidden = !wait; }
    btn.classList.toggle("needs", wait > 0);
    const title = panelName(id);
    btn.setAttribute("aria-label", title +
      (wait ? " (" + wait + " waiting on you)" : ""));
  });
  const chip = $("#mobile-needs");
  const count = $("#mobile-needs-count");
  if (count) { count.textContent = String(rows.length); count.hidden = !rows.length; }
  if (chip) {
    chip.hidden = !rows.length;
    chip.title = rows.length
      ? rows.length + " item(s) waiting on you" : "Nothing waiting on you";
  }
}
// Select by id, so a caller that resolved the panel one render earlier still
// lands on that panel after the page list changed.
function selectMobilePanel(id, opts) {
  const index = mobileShell.ids.indexOf(id);
  if (index < 0) return false;
  mobileShell.index = index;
  mobileShell.selected = id;
  saveMobilePanel(id);
  syncMobileTabs();
  updateMobileBar();
  if (typeof syncVisiblePanelsSoon === "function") syncVisiblePanelsSoon();
  if (!(opts && opts.noScroll)) mobileScrollTo(index, !(opts && opts.instant));
  return true;
}
function mobileSelect(index, opts) {
  if (!mobileShell.ids.length) return;
  const clamped = Math.max(0, Math.min(mobileShell.ids.length - 1, index));
  selectMobilePanel(mobileShell.ids[clamped], opts);
}
function renderMobileTabs() {
  const nav = $("#mobile-tabs");
  const bar = $("#mobile-bar");
  if (!nav || !bar) return;
  document.querySelectorAll(".mobile-page").forEach((el) => {
    el.classList.remove("mobile-page");
    el.style.removeProperty("--mobile-order");
  });
  document.body.classList.toggle("mobile-shell", mobileShell.on);
  nav.hidden = !mobileShell.on;
  bar.hidden = !mobileShell.on;
  if (!mobileShell.on) {
    nav.innerHTML = ""; mobileShell.ids = []; mobileShell.selected = ""; return;
  }
  const ids = mobilePanelIds();
  // Keep the selected panel by id across add/remove/reorder. The previous
  // slot is never the fallback: a missing panel means the first page, not
  // whichever panel happens to occupy that slot now.
  const previous = mobileShell.selected || readMobilePanel();
  mobileShell.ids = ids;
  // One ordered list drives both sides: the tab at index i is the slide at
  // index i, so a one-step tab/swipe move crosses exactly one page.
  ids.forEach((id, index) => {
    const el = panelEl(id);
    if (!el) return;
    el.classList.add("mobile-page");
    el.style.setProperty("--mobile-order", String(index));
  });
  nav.innerHTML = "";
  ids.forEach((id, index) => {
    const el = panelEl(id);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.setAttribute("role", "tab");
    btn.setAttribute("data-mobile-tab", id);
    if (el && el.id) btn.setAttribute("aria-controls", el.id);
    const label = document.createElement("span");
    label.className = "mt-label";
    label.textContent = panelName(id);
    const dot = document.createElement("span");
    dot.className = "mt-badge";
    dot.setAttribute("aria-hidden", "true");
    dot.hidden = true;
    btn.append(label, dot);
    // Resolve the id at click time, never the slot from this render: a tab
    // list that changed between paint and click would otherwise select the
    // panel now occupying that slot.
    btn.onclick = () => selectMobilePanel(id);
    // Arrow keys move between tabs, exactly like the desktop workspace tabs.
    btn.onkeydown = (ev) => {
      const next = workspaceStep(index, ev.key, ids.length);
      if (next === index) return;
      ev.preventDefault();
      mobileSelect(next);
      const target = nav.querySelector('[data-mobile-tab="' + ids[next] + '"]');
      if (target) target.focus();
    };
    nav.appendChild(btn);
  });
  const start = ids.indexOf(previous);
  mobileShell.index = start >= 0 ? start : 0;
  mobileShell.selected = ids[mobileShell.index] || "";
  if (mobileShell.selected) saveMobilePanel(mobileShell.selected);
  syncMobileTabs();
  updateMobileBadges();
  updateMobileBar();
  requestAnimationFrame(() => mobileScrollTo(mobileShell.index, false));
}
// Polled refresh: rebuild only when the page set changed, otherwise keep the
// strip (and its focus) stable and just repaint badges.
function refreshMobileShell() {
  if (!mobileShell.on) return;
  const ids = mobilePanelIds();
  if (ids.join("|") !== mobileShell.ids.join("|")) { renderMobileTabs(); return; }
  syncMobileTabs();
  updateMobileBadges();
  updateMobileBar();
}
function openMobileNeeds() {
  const rows = mobileNeedsRows();
  if (!rows.length) return;
  let index = mobileShell.ids.indexOf(mobilePageFor("inbox"));
  if (index < 0 && typeof showPanel === "function") {
    showPanel("inbox");
    renderMobileTabs();
    index = mobileShell.ids.indexOf(mobilePageFor("inbox"));
  }
  if (index >= 0) mobileSelect(index, { instant: true });
  const target = rows[0];
  requestAnimationFrame(() => {
    if (typeof openMessage === "function") {
      openMessage(target.id).catch(() => {});
    }
    if (typeof renderOverview === "function") renderOverview();
    const row = document.querySelector("#messages .msg.sel");
    if (row && typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ block: "center", behavior: mobileScrollBehavior() });
    }
  });
}
function initMobileShell() {
  const nav = $("#mobile-tabs");
  const bar = $("#mobile-bar");
  if (!nav || !bar) return;
  const mq = window.matchMedia(MOBILE_MQ);
  const apply = () => {
    mobileShell.on = mq.matches;
    renderMobileTabs();
  };
  if (mq.addEventListener) mq.addEventListener("change", apply);
  else if (mq.addListener) mq.addListener(apply);
  const main = document.querySelector("main");
  if (main) {
    // Native snap scrolling does the swipe; this only mirrors the settled page
    // into the tab strip and the saved key, so vertical pans and in-panel
    // horizontal scrollers are never intercepted.
    main.addEventListener("scroll", () => {
      if (!mobileShell.on || !mobileShell.ids.length) return;
      if (Date.now() < (mobileShell.programmaticUntil || 0)) return;
      clearTimeout(mobileShell.settle);
      mobileShell.settle = setTimeout(() => {
        // A jump that was still in flight when this timer was armed owns the
        // scroller; reading it here would save the panel it flew past.
        if (Date.now() < (mobileShell.programmaticUntil || 0)) return;
        const index = mobilePageAt();
        if (index < 0 || index >= mobileShell.ids.length) return;
        if (index === mobileShell.index ||
            mobileShell.ids[index] === mobileShell.selected) return;
        mobileShell.index = index;
        mobileShell.selected = mobileShell.ids[index];
        saveMobilePanel(mobileShell.selected);
        syncMobileTabs();
        updateMobileBar();
        if (typeof syncVisiblePanelsSoon === "function") syncVisiblePanelsSoon();
      }, 90);
    }, { passive: true });
  }
  $("#mobile-send").addEventListener("click", (ev) => {
    const page = mobilePageFor(COMPOSE);
    if (!page || page === mobileSelectedId()) return;
    ev.preventDefault();
    mobileSelect(mobileShell.ids.indexOf(page));
  });
  $("#mobile-needs").addEventListener("click", openMobileNeeds);
  apply();
}
// --8<-- end mobile-shell:pure
initMobileShell();
initMetricsWindow();
if (typeof panelOnScreen !== "function" || panelOnScreen("compose")) ensureLowPowerLoaded();
wireLowPower();
loadOverview();
ensureTimeTicker();
loadState();
setInterval(() => { if (!document.hidden) loadOverview(); }, 10000);
setInterval(() => { if (!document.hidden) loadState(); }, 10000);
initSendProject();
initSendPriority();
initSendRefs();
initPanelRefresh();
// ---- Mobile drive-first shell (Option A) ---------------------------------
// Five thumb-reach destinations (Home / Queue / Info / Waiting / Send) under the same mobile gate as before. Info reuses the Following panel's run header (#run-progress), failure strip (#d-failure) and terminal (#transcript) plus its openRun events/SSE pipeline. Every control calls a real backend route (/api/runs/<id>/pause|resume, /api/messages/<id>/cancel); every interpolated value passes through msEsc before it reaches innerHTML.
const MS_MQ = "(max-width: 900px), (pointer: coarse) and (max-width: 1024px)";
const MS_THEME_KEY = "agents.mobile.drive.theme.v1";
const MS_POLL_MS = 5000;
// --8<-- mobile-drive:pure
const MS_ICON = {
  home: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 11.2 12 4l8.5 7.2"/><path d="M5.5 9.8V20h13V9.8"/><path d="M9.6 20v-5.4h4.8V20"/></svg>',
  queue: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4" cy="6" r="1.2" fill="currentColor" stroke="none"/><circle cx="4" cy="12" r="1.2" fill="currentColor" stroke="none"/><circle cx="4" cy="18" r="1.2" fill="currentColor" stroke="none"/></svg>',
  waiting: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 16.5V11a6 6 0 0 1 12 0v5.5l1.6 2H4.4z"/><path d="M10 21a2.2 2.2 0 0 0 4 0"/></svg>',
  send: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 3 3 10.4l7.2 3.4L14 21z"/><path d="M21 3 10.2 13.8"/></svg>',
  sun: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2.5v2.2M12 19.3v2.2M4.6 4.6l1.6 1.6M17.8 17.8l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.6 19.4l1.6-1.6M17.8 6.2l1.6-1.6"/></svg>',
  moon: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5a8.5 8.5 0 1 0 10.7 10.7z"/></svg>',
  pause: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><rect x="6.5" y="5" width="3.6" height="14" rx="1"/><rect x="13.9" y="5" width="3.6" height="14" rx="1"/></svg>',
  play: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M7 5.2v13.6L19 12z"/></svg>',
  lowPower: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="7.5" width="16" height="9" rx="2"/><path d="M21.5 10.5v3"/><path d="M6 12h4"/></svg>',
  retry: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.4-5.7"/><path d="M20 4v4.5h-4.5"/></svg>',
  plus: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  check: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 12.5 9.5 17.5 19.5 6.5"/></svg>',
  edit: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4l11-11-4-4L4 16z"/><path d="m13 6 4 4"/></svg>',
  x: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg>'
};
const MS_PRIORITIES = {
  0: { key: "low", label: "Low", rank: 0 },
  1: { key: "normal", label: "Normal", rank: 1 },
  2: { key: "high", label: "High", rank: 2 },
  3: { key: "urgent", label: "Urgent", rank: 3 }
};
function msEsc(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function msIcon(name) { return MS_ICON[name] || ""; }
const MS_INFO_TABS = ["header", "terminal"];
function msInfoTabOf(value) { return value === "terminal" ? "terminal" : "header"; }
// Info run target: the followed run while active, else the newest active run, else the current (finished) run.
function msInfoRunTarget(activeRows, currentId) {
  const ids = (Array.isArray(activeRows) ? activeRows : [])
    .map((r) => String(r && (r.id || r.run_id) || "")).filter(Boolean);
  const cur = String(currentId || "");
  return cur && ids.indexOf(cur) >= 0 ? cur : (ids.length ? ids[0] : cur);
}
function msInitials(agent) {
  const text = String(agent == null ? "" : agent).trim();
  return text ? text.slice(0, 2) : "?";
}
function msClip(text, max) {
  const clean = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
  if (!max || clean.length <= max) return clean;
  return clean.slice(0, Math.max(1, max - 1)) + "…";
}
function msAgo(iso, nowMs) {
  const at = Date.parse(String(iso || ""));
  if (!Number.isFinite(at)) return "";
  const now = nowMs == null ? Date.now() : Number(nowMs);
  const secs = Math.max(0, Math.floor((now - at) / 1000));
  if (secs < 45) return "just now";
  if (secs < 3600) return Math.floor(secs / 60) + "m ago";
  if (secs < 86400) return Math.floor(secs / 3600) + "h ago";
  return Math.floor(secs / 86400) + "d ago";
}
function msClock(iso) {
  const at = Date.parse(String(iso || ""));
  if (!Number.isFinite(at)) return "";
  const d = new Date(at);
  return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
}
// API priority is numeric (0 low .. 3 urgent); queue strings are accepted too.
function msPriority(value) {
  if (typeof value === "number" || (typeof value === "string" && /^\s*\d+\s*$/.test(value))) {
    const n = Number(value);
    if (MS_PRIORITIES[n]) return MS_PRIORITIES[n];
  }
  const key = String(value == null ? "" : value).trim().toLowerCase();
  for (const k in MS_PRIORITIES) {
    if (MS_PRIORITIES[k].key === key) return MS_PRIORITIES[k];
  }
  return MS_PRIORITIES[1];
}
function msDeferredUntil(item) {
  const raw = item && (item.deferred_until != null ? item.deferred_until : item.defer_until);
  const at = raw ? Date.parse(String(raw)) : NaN;
  return Number.isFinite(at) ? at : null;
}
// Projected claim order: ready rows by priority DESC then created_at ASC; held (deferred) rows after them, soonest wake first. Stable on original index.
function msQueuedSort(items, nowMs) {
  const now = nowMs == null ? Date.now() : Number(nowMs);
  const rows = (Array.isArray(items) ? items : []).filter((m) => m && typeof m === "object");
  const ranked = rows.map((m, index) => {
    const wake = msDeferredUntil(m);
    const queuedRow = m.state == null || m.state === "queued";
    const held = m.deferred === true || (queuedRow && wake != null && wake > now);
    const wakeKey = wake == null ? 9007199254740991 : wake;
    const rank = msPriority(m.priority).rank;
    const created = Date.parse(String(m.created_at || ""));
    return {
      m: m, index: index,
      key: [held ? 1 : 0, held ? wakeKey : -rank,
            held ? -rank : (Number.isFinite(created) ? created : 9007199254740991),
            String(m.id || ""), index]
    };
  });
  ranked.sort((a, b) => {
    for (let i = 0; i < a.key.length; i += 1) {
      const x = a.key[i], y = b.key[i];
      if (x === y) continue;
      if (typeof x === "number" && typeof y === "number") return x - y;
      return String(x).localeCompare(String(y));
    }
    return 0;
  });
  return ranked.map((r) => r.m);
}
function msQueueQueued(queueRaw, nowMs) {
  const data = queueRaw && typeof queueRaw === "object" ? queueRaw : {};
  const agents = Array.isArray(data.agents) ? data.agents : [];
  const now = nowMs == null ? Date.now() : Number(nowMs);
  const out = [];
  agents.forEach((a) => {
    if (!a || typeof a !== "object") return;
    (Array.isArray(a.items) ? a.items : []).forEach((m) => {
      if (!m || typeof m !== "object" || m.state !== "queued") return;
      const prio = msPriority(m.priority);
      const wake = msDeferredUntil(m);
      out.push({
        id: String(m.id || ""),
        state: "queued",
        subject: String(m.subject || m.id || "(no subject)"),
        agent: String(a.name || ""),
        project: m.project ? String(m.project) : "",
        type: String(m.type || ""),
        priority: prio.key, priorityLabel: prio.label, rank: prio.rank,
        created_at: m.created_at || "",
        deferred: m.deferred === true || (wake != null && wake > now),
        deferred_until: m.deferred_until || null,
        editable: m.editable === true
      });
    });
  });
  return msQueuedSort(out, now);
}
function msQueueTotals(queueRaw) {
  const data = queueRaw && typeof queueRaw === "object" ? queueRaw : {};
  const agents = Array.isArray(data.agents) ? data.agents : [];
  const totals = { queued: 0, running: 0, needs: 0, review: 0, dead: 0 };
  agents.forEach((a) => {
    if (!a || typeof a !== "object") return;
    totals.queued += Number(a.queued) || 0;
    totals.running += Number(a.running) || 0;
    totals.needs += Number(a.needs_input) || 0;
    totals.review += Number(a.user_review) || 0;
    totals.dead += Number(a.dead) || 0;
  });
  return totals;
}
function msFailedRows(payload) {
  const rows = Array.isArray(payload && payload.messages) ? payload.messages
    : (Array.isArray(payload) ? payload : []);
  return rows.filter((m) => m && (m.state === "dead" || m.state === "failed"))
    .map((m) => ({
      id: String(m.id || ""),
      subject: String(m.subject || m.id || "(no subject)"),
      agent: String(m.recipient || ""),
      project: m.project ? String(m.project) : "",
      state: String(m.state),
      attempts: Number(m.attempts) || 0,
      max_attempts: Number(m.max_attempts) || 0,
      error: String(m.error || ""),
      created_at: m.created_at || "",
      priority: msPriority(m.priority).key
    }));
}
function msOptionList(raw) {
  const list = Array.isArray(raw) ? raw : [];
  const out = [];
  const seen = {};
  list.forEach((o) => {
    let label = "", value = "";
    if (typeof o === "string") { label = o.trim(); value = label; }
    else if (o && typeof o === "object") {
      const rawLabel = o.label != null ? o.label : (o.text != null ? o.text : (o.title != null ? o.title : o.value));
      const rawValue = o.value != null ? o.value : (o.answer != null ? o.answer : rawLabel);
      label = String(rawLabel == null ? "" : rawLabel).trim();
      value = String(rawValue == null ? "" : rawValue).trim();
    }
    if (!label || !value) return;
    const key = value + "\u0000" + label;
    if (seen[key]) return;
    seen[key] = true;
    if (out.length < 8) out.push({ label: label.slice(0, 160), value: value.slice(0, 500) });
  });
  return out;
}
// A needs_input item's questions/options come from the newest run that reported a result. The live backend reports questions as plain strings (no options); structured options are honoured when a run supplies them as question objects `{text, options}` or `result.options`/`answer_options`.
function msAnswerModel(detail, fallbackMessage) {
  const data = detail && typeof detail === "object" ? detail : {};
  const message = data.message && typeof data.message === "object" ? data.message : {};
  const base = fallbackMessage && typeof fallbackMessage === "object" ? fallbackMessage : {};
  const merged = Object.assign({}, base, message);
  const runs = Array.isArray(data.runs) ? data.runs : [];
  let result = null;
  for (let i = runs.length - 1; i >= 0; i -= 1) {
    if (runs[i] && runs[i].result && typeof runs[i].result === "object") { result = runs[i].result; break; }
  }
  const res = result || {};
  const shared = msOptionList(res.answer_options || res.options || (merged.refs && merged.refs.answer_options));
  const rawQuestions = Array.isArray(res.questions) ? res.questions : (Array.isArray(merged.questions) ? merged.questions : []);
  const questions = [];
  rawQuestions.forEach((q) => {
    if (typeof q === "string") { const text = q.trim(); if (text) questions.push({ text: text, options: shared.slice() }); return; }
    if (q && typeof q === "object") {
      const text = String(q.text != null ? q.text : (q.question != null ? q.question : (q.label != null ? q.label : ""))).trim();
      if (!text) return;
      const opts = msOptionList(q.options || q.choices || q.answers);
      questions.push({ text: text, options: opts.length ? opts : shared.slice() });
    }
  });
  const body = String(merged.body == null ? "" : merged.body);
  const summary = typeof res.summary === "string" ? res.summary.trim() : "";
  const useSummary = !!(summary && summary !== body.trim());
  const full = useSummary ? summary : body.trim();
  const context = msClip(full, useSummary ? 320 : 240);
  return { id: String(merged.id || ""), agent: String(merged.recipient || ""), project: merged.project ? String(merged.project) : "",
    subject: String(merged.subject || merged.id || "(no subject)"), created_at: merged.created_at || "",
    context: context, full: full, questions: questions, options: shared, hasResult: !!result };
}
function msStateRows(payload, detailsById, state) {
  const rows = Array.isArray(payload && payload.messages) ? payload.messages : (Array.isArray(payload) ? payload : []);
  const details = detailsById && typeof detailsById === "object" ? detailsById : {};
  return rows.filter((m) => m && m.state === state).map((m) => {
    const id = String(m.id || ""); const model = msAnswerModel(details[id], m);
    model.id = id; model.state = state; if (!model.agent) model.agent = String(m.recipient || "");
    if (!model.subject || model.subject === "(no subject)") model.subject = String(m.subject || m.id || "(no subject)");
    if (!model.created_at) model.created_at = m.created_at || ""; return model;
  });
}
function msNeedsRows(payload, detailsById) { return msStateRows(payload, detailsById, "needs_input"); }
function msReviewRows(payload, detailsById) { return msStateRows(payload, detailsById, "user_review"); }
function msWaitingRows(needs, reviews) {
  const out = [], seen = {};
  const add = (rows) => (Array.isArray(rows) ? rows : []).forEach((row) => {
    const id = row && typeof row === "object" ? String(row.id || "") : "";
    if (id && !seen[id]) { seen[id] = true; out.push(row); }
  });
  add(needs); add(reviews); return out;
}
function msWaitingCount(counts) {
  const c = counts && typeof counts === "object" ? counts : {};
  return c.waiting != null ? Number(c.waiting) || 0 : (Number(c.needs) || 0) + (Number(c.review) || 0);
}
function msReviewIds(rows) {
  const seen = {}, out = [];
  (Array.isArray(rows) ? rows : []).forEach((row) => {
    const id = row && row.state === "user_review" ? String(row.id || "") : "";
    if (id && !seen[id]) { seen[id] = true; out.push(id); }
  });
  return out;
}
function msAnswerRows(payload) {
  const rows = Array.isArray(payload && payload.messages) ? payload.messages : (Array.isArray(payload) ? payload : []);
  return rows.filter((m) => m && m.state === "user_answer").map((m) => {
    const raw = m.answer, a = typeof raw === "string" ? { body: raw, format: "markdown" } : (raw && typeof raw === "object" ? raw : null);
    if (!a) return null;
    const points = (Array.isArray(a.key_points) ? a.key_points : []).map((p) => String(p == null ? "" : p).trim()).filter(Boolean).slice(0, 10);
    return { id: String(m.id || ""), kind: "answer", subject: String(m.subject || m.id || "(no subject)"),
      agent: String(m.recipient || m.agent || ""), project: m.project ? String(m.project) : "",
      created_at: m.created_at || "", context: String(m.body == null ? "" : m.body).trim(),
      answer: { body: String(a.body == null ? "" : a.body), format: String(a.format || "markdown").trim().toLowerCase() === "text" ? "text" : "markdown", key_points: points } };
  }).filter(Boolean);
}
// Escaped safe markdown subset for a dedicated answer; raw HTML never survives.
function msAnswerFormatHTML(answer) {
  const a = answer && typeof answer === "object" ? answer : {}, body = String(a.body == null ? "" : a.body);
  if (!body.trim()) return "";
  if (String(a.format || "markdown").trim().toLowerCase() === "text") return '<div class="ms-answer-body ms-answer-text">' + msEsc(body).replace(/\n/g, "<br>") + '</div>';
  const out = msEsc(body).replace(/^#{1,3} (.*)$/gm, "<strong>$1</strong>").replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`\n]+)`/g, "<code>$1</code>").replace(/^\s*[-*] (.*)$/gm, "• $1").replace(/^\s*(\d+)[.)] (.*)$/gm, "$1. $2").replace(/\n/g, "<br>");
  return '<div class="ms-answer-body">' + out + '</div>';
}
function msAnswerCardHTML(row) {
  const w = row || {}, id = msEsc(w.id), answer = w.answer || {}, points = Array.isArray(answer.key_points) ? answer.key_points : [];
  return '<article class="ms-card ms-wait-card ms-answer-card" data-answer-card="' + id + '">'
    + '<div class="ms-card-top"><span class="ms-agent-chip"><span class="ms-avatar" aria-hidden="true">'
    + msEsc(msInitials(w.agent)) + '</span>' + msEsc(w.agent) + '</span>'
    + (w.project ? '<span class="ms-tag">' + msEsc(w.project) + '</span>' : '')
    + '<span class="ms-wait-age">' + msEsc(msAgo(w.created_at)) + '</span></div>'
    + '<h3 class="ms-card-title">' + msEsc(w.subject) + '</h3>'
    + (w.context ? '<p class="ms-card-context">' + msEsc(msClip(w.context, 400)) + '</p>' : '')
    + '<div class="ms-answer-wrap">' + msAnswerFormatHTML(answer) + '</div>'
    + (points.length ? '<ul class="ms-answer-points">' + points.map((p) => '<li>' + msEsc(p) + '</li>').join("") + '</ul>' : '')
    + '<div class="ms-wait-foot"><button type="button" class="ms-btn ms-btn-primary ms-answer-done"'
    + ' data-ms-act="ack-answer" data-ms-id="' + id + '" aria-label="Mark ' + id + ' answer read">'
    + msIcon("check") + 'Done</button></div></article>';
}
function msProjectSlugs(raw) {
  const rows = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.projects) ? raw.projects : []);
  const out = [];
  rows.forEach((p) => {
    const slug = typeof p === "string" ? p.trim() : (p && typeof p.slug === "string" ? p.slug.trim() : "");
    if (slug && out.indexOf(slug) < 0) out.push(slug);
  });
  return out.sort();
}
function msProjectOptionsHTML(slugs, selected) {
  const list = Array.isArray(slugs) ? slugs : [], pick = list.indexOf(selected) >= 0 ? selected : "";
  const options = ['<option value="">No project</option>'];
  list.forEach((slug) => {
    options.push('<option value="' + msEsc(slug) + '"' + (slug === pick ? " selected" : "") + '>' + msEsc(slug) + '</option>');
  });
  return options.join("");
}
// Per-agent task counts for the Queue summary: running, queued and failed rows from the live view, plain text rather than badges.
function msAgentTaskCounts(view) {
  const v = view && typeof view === "object" ? view : {}, counts = {};
  const add = (rows) => {
    (Array.isArray(rows) ? rows : []).forEach((row) => {
      const agent = String(row && row.agent != null ? row.agent : "").trim();
      if (!agent) return;
      counts[agent] = (counts[agent] || 0) + 1;
    });
  };
  add(v.running); add(v.queued); add(v.failed);
  return Object.keys(counts).map((agent) => ({ agent: agent, count: counts[agent] }))
    .sort((a, b) => b.count - a.count || a.agent.localeCompare(b.agent));
}
function msAgentSummaryHTML(view) {
  const rows = msAgentTaskCounts(view);
  if (!rows.length) return "";
  return '<div class="ms-agent-summary" role="group" aria-label="Tasks by agent">'
    + rows.map((r) => '<span class="ms-agent-summary-item">'
      + msEsc(r.agent) + ': ' + msEsc(r.count) + '</span>').join("")
    + '</div>';
}
// One task box becomes the real /api/messages payload: first line is the subject, the remaining lines are the body. Validation is client-side only for the empty cases the server would reject anyway.
function msSendBody(input) {
  const raw = input && typeof input === "object" ? input : {};
  const task = String(raw.task == null ? "" : raw.task).replace(/\r\n/g, "\n").trim();
  const lines = task ? task.split("\n") : [];
  const subject = lines.length ? lines.shift().trim().replace(/\s+/g, " ").slice(0, 300) : "";
  if (!subject) return { ok: false, error: "Add a task before sending." };
  const to = String(raw.to == null ? "" : raw.to).trim();
  if (!to) return { ok: false, error: "Pick an agent to send to." };
  const priority = ["low", "normal", "high", "urgent"].indexOf(String(raw.priority || "").trim()) >= 0 ? String(raw.priority).trim() : "normal";
  const project = String(raw.project == null ? "" : raw.project).trim().slice(0, 64);
  return { ok: true, body: { to: to, type: "task", priority: priority, project: project, subject: subject, body: lines.join("\n").trim() } };
}
function msLimitInt(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.floor(n) : null;
}
function msLimitModel(payload) {
  const data = payload && typeof payload === "object" ? payload : {};
  const cost = data.cost && typeof data.cost === "object" ? data.cost : {};
  const raw = data.low_power && typeof data.low_power === "object" ? data.low_power : (cost.low_power && typeof cost.low_power === "object" ? cost.low_power : null);
  if (!raw || raw.enabled !== true) return { supported: false, enabled: false, agents: 0, maxAgents: null, cap: null, engaged: false };
  const maxRaw = msLimitInt(raw.max_agents != null ? raw.max_agents : raw.normal_cap);
  if (maxRaw == null || maxRaw < 0) return { supported: false, enabled: false, agents: 0, maxAgents: null, cap: null, engaged: false };
  const agentsRaw = msLimitInt(raw.agents != null ? raw.agents : (raw.cap != null ? raw.cap : maxRaw));
  const agents = agentsRaw == null ? maxRaw : Math.max(0, Math.min(maxRaw, agentsRaw));
  return { supported: true, enabled: true, agents: agents, maxAgents: maxRaw, cap: agents,
    engaged: typeof raw.engaged === "boolean" ? raw.engaged : agents < maxRaw };
}
function msLimitText(limit) {
  if (!limit || !limit.supported) return "";
  const text = limit.agents + " of " + limit.maxAgents;
  return limit.agents === 0 ? text + " · off" : text;
}
// One merged view from the real endpoints: /api/overview (active runs, agent roles, supervisor), /api/queue?limit=100 (queued items, capacity, totals), /api/messages?state=needs_input and state=dead,failed, /api/metrics?days=1 (manual cap status), /api/state (restart pending).
function msBuildView(raw, nowMs) {
  const d = raw && typeof raw === "object" ? raw : {};
  const overview = d.overview && typeof d.overview === "object" ? d.overview : {};
  const queue = d.queue && typeof d.queue === "object" ? d.queue : {};
  const active = (Array.isArray(overview.active) ? overview.active : []).map((r) => {
    const paused = r.paused === true || r.status === "paused";
    return { id: String(r.run_id || r.id || ""), agent: String(r.agent || ""), message_id: String(r.message_id || ""),
      subject: String(r.subject || "(no subject)"), started_at: r.started_at || "", heartbeat_at: r.heartbeat_at || "",
      status: String(r.status || (paused ? "paused" : "running")), paused: paused, pausing: r.pausing === true,
      paused_at: r.paused_at || "", resumable: r.resumable === true || paused,
      stale: !paused && !!(overview.stale_after && r.heartbeat_at && String(r.heartbeat_at) < String(overview.stale_after)) };
  });
  const failed = msFailedRows(d.failed);
  const needs = msNeedsRows(d.needs, d.details || {});
  const reviews = msReviewRows(d.reviews, d.details || {});
  const answers = msAnswerRows(d.answers);
  const queued = msQueueQueued(queue, nowMs);
  const totals = msQueueTotals(queue);
  const limit = msLimitModel(d.metrics);
  const agents = (Array.isArray(overview.agents) ? overview.agents : [])
    .map((a) => ({ name: String(a && a.name || ""), role: String(a && a.role || "") })).filter((a) => a.name);
  const capacity = Math.max(0, Number(queue.capacity) || 0) || (limit.maxAgents != null ? Number(limit.maxAgents) : 0);
  const failedTotal = Math.max(failed.length, Number(d.failed && d.failed.total) || 0, totals.dead);
  const needsTotal = Math.max(needs.length, Number(d.needs && d.needs.total) || 0, totals.needs)
    + Math.max(answers.length, Number(d.answers && d.answers.total) || 0);
  const reviewTotal = Math.max(reviews.length, Number(d.reviews && d.reviews.total) || 0, totals.review);
  const restartRaw = d.state && d.state.restart_pending && d.state.restart_pending.queued ? d.state.restart_pending : null;
  return {
    ts: String(overview.ts || queue.ts || d.ts || ""),
    supervisorPid: overview.supervisor && overview.supervisor.pid != null ? overview.supervisor.pid : null,
    restart: restartRaw ? { queued: true, reason: String(restartRaw.reason || ""), target: String(restartRaw.target || "") } : null,
    running: active, failed: failed, needs: needs.concat(answers), answers: answers, reviews: reviews,
    waiting: msWaitingRows(needs.concat(answers), reviews), queued: queued, totals: totals,
    counts: { running: active.length, queued: totals.queued, failed: failedTotal, needs: needsTotal,
      review: reviewTotal, waiting: needsTotal + reviewTotal },
    capacity: capacity, limit: limit, agents: agents, error: ""
  };
}
function msPauseResumeBtnHTML(run, paused) {
  const label = paused ? "Resume run" : (run.pausing ? "Pausing…" : "Pause run");
  return '<button type="button" class="ms-card-ctl ' + (paused ? "ms-card-play" : "ms-card-pause") + '" data-ms-act="' + (paused ? "resume-run" : "pause-run") + '" data-ms-id="' + msEsc(run.id) + '" aria-label="' + msEsc(label) + '" title="' + msEsc(label) + '"' + (!paused && run.pausing ? " disabled" : "") + '>' + msIcon(paused ? "play" : "pause") + '</button>';
}
function msRunCardHTML(run) {
  const r = run || {};
  const paused = r.paused === true || r.status === "paused";
  const state = paused ? "paused" : (r.stale ? "stale" : "running");
  const age = msAgo(r.started_at);
  const chip = paused ? "Paused" : (r.pausing ? "Pausing…" : (r.stale ? "Stale" : "Running"));
  return '<article class="ms-card ms-run-card ' + state + '">'
    + '<div class="ms-card-head"><div class="ms-card-top">'
    + '<span class="ms-agent-chip"><span class="ms-avatar" aria-hidden="true">'
    + msEsc(msInitials(r.agent)) + '</span>' + msEsc(r.agent) + '</span>'
    + '<span class="ms-state-chip ' + state + '">' + chip + '</span>'
    + '</div>'
    + (r.id ? '<div class="ms-card-controls">' + msPauseResumeBtnHTML(r, paused)
      + '<button type="button" class="ms-card-x" data-ms-act="cancel-run" data-ms-id="'
      + msEsc(r.id) + '" aria-label="Cancel run" title="Cancel run">'
      + msIcon("x") + '</button></div>' : '')
    + '</div>'
    + '<h3 class="ms-card-title">' + msEsc(r.subject) + '</h3>'
    + '<div class="ms-card-meta"><span class="ms-dim">' + msEsc(paused ? (r.paused_at ? "Paused " + msClock(r.paused_at) : "Paused") : (age ? "Started " + age : (r.started_at ? "Started " + msClock(r.started_at) : ""))) + '</span></div>'
    + '</article>';
}
function msFailedCardHTML(item) {
  const f = item || {};
  const why = f.error
    ? '<span class="ms-bad">' + msEsc(msClip(f.error, 180)) + '</span>'
    : '<span class="ms-dim">' + msEsc(f.attempts + (f.max_attempts ? "/" + f.max_attempts : "") + " attempts") + '</span>';
  return '<article class="ms-card ms-run-card failed">'
    + '<div class="ms-card-top">'
    + '<span class="ms-agent-chip"><span class="ms-avatar" aria-hidden="true">'
    + msEsc(msInitials(f.agent)) + '</span>' + msEsc(f.agent) + '</span>'
    + (f.project ? '<span class="ms-tag">' + msEsc(f.project) + '</span>' : '')
    + '<span class="ms-state-chip failed">' + (f.state === "failed" ? "Failed" : "Dead") + '</span>'
    + '</div>'
    + '<h3 class="ms-card-title">' + msEsc(f.subject) + '</h3>'
    + '<div class="ms-card-meta">' + why + '</div>'
    + '<div class="ms-card-actions">'
    + '<button type="button" class="ms-btn ms-btn-primary" data-ms-act="retry" data-ms-id="'
    + msEsc(f.id) + '">' + msIcon("retry") + 'Retry</button>'
    + '<button type="button" class="ms-btn" data-ms-act="dismiss-failed" data-ms-id="'
    + msEsc(f.id) + '">Dismiss</button>'
    + '</div></article>';
}
function msQueuedCardHTML(item, index) {
  const q = item || {};
  const prio = q.rank > 1
    ? '<span class="ms-badge ' + (q.priority === "urgent" ? "urgent" : "high") + '">'
      + msEsc(q.priorityLabel || q.priority) + '</span>'
    : (q.rank < 1 ? '<span class="ms-badge low">Low</span>' : '');
  const fresh = q.fresh ? '<span class="ms-badge accent">New</span>' : '';
  const deferred = q.deferred ? '<span class="ms-badge deferred">Deferred</span>' : '';
  const cancel = q.id && (q.state == null || q.state === "queued")
    ? '<div class="ms-card-controls"><button type="button" class="ms-card-x" data-ms-act="cancel-queued" data-ms-id="' + msEsc(q.id) + '" aria-label="Cancel queued task" title="Cancel queued task">' + msIcon("x") + '</button></div>' : '';
  const edit = (q.editable === true && q.id)
    ? '<div class="ms-card-actions"><button type="button" class="ms-btn"'
      + ' data-ms-act="edit-msg" data-ms-id="' + msEsc(q.id) + '">'
      + msIcon("edit") + 'View / edit</button></div>'
    : '';
  return '<article class="ms-card ms-queued-card' + (q.fresh ? " fresh" : "") + '">'
    + '<div class="ms-card-head">'
    + '<div class="ms-card-top">'
    + '<span class="ms-pos" aria-label="Queue position ' + msEsc(index + 1) + '">' + msEsc(index + 1) + '</span>'
    + '<span class="ms-agent-chip"><span class="ms-avatar" aria-hidden="true">'
    + msEsc(msInitials(q.agent)) + '</span>' + msEsc(q.agent) + '</span>'
    + (q.project ? '<span class="ms-tag">' + msEsc(q.project) + '</span>' : '')
    + prio + deferred + fresh
    + '</div>'
    + cancel
    + '</div>'
    + '<h3 class="ms-card-title">' + msEsc(q.subject) + '</h3>'
    + (q.deferred_until ? '<div class="ms-card-meta"><span class="ms-dim">Held until '
      + msEsc(msClock(q.deferred_until) || q.deferred_until) + '</span></div>' : '')
    + edit
    + '</article>';
}
function msHomeHTML(view) {
  const v = view && typeof view === "object" ? view : {};
  const counts = v.counts || {};
  const waitingRows = Array.isArray(v.waiting) ? v.waiting : (Array.isArray(v.needs) ? v.needs : []);
  const waitingCount = msWaitingCount(counts);
  const limit = v.limit || { supported: false };
  const cap = Math.max(0, Number(v.capacity) || 0);
  const busy = Math.min(Number(counts.running) || 0, cap);
  const healthy = v.supervisorPid != null;
  const slots = Array.from({ length: Math.min(8, cap) }, (_, i) =>
    '<span class="ms-slot' + (i < busy ? " on" : "") + '"></span>').join("");
  let html = '<div class="ms-status-card" role="region" aria-label="Supervisor status">'
    + '<div class="ms-status-top"><span class="ms-status-health"><span class="ms-dot '
    + (v.error ? "bad" : (healthy ? "ok" : "warn")) + '"></span>'
    + (v.error ? "Supervisor unreachable" : (healthy ? "Supervisor healthy" : "Supervisor idle"))
    + '</span><span class="ms-tag">' + msEsc(limit.supported ? msLimitText(limit) : "Cap " + cap)
    + '</span></div>'
    + '<div class="ms-status-counts"><strong>' + msEsc(counts.running || 0) + '</strong> running'
    + ' · <strong>' + msEsc(counts.queued || 0) + '</strong> queued'
    + ((counts.failed || 0) ? ' · <strong class="ms-bad">' + msEsc(counts.failed) + '</strong> failed' : '')
    + (waitingCount ? ' · <strong class="ms-warn-text">' + msEsc(waitingCount) + '</strong> waiting' : '')
    + '</div>'
    + (cap ? '<div class="ms-meter" role="img" aria-label="' + msEsc(busy + " of " + cap + " worker slots busy")
      + '">' + slots + '</div><div class="ms-status-sub ms-dim">' + msEsc(busy + " of " + cap + " worker slots busy") + '</div>' : '')
    + (v.restart ? '<div class="ms-status-sub ms-warn-text">Restart queued'
      + (v.restart.reason ? ': ' + msEsc(v.restart.reason) : '') + '</div>' : '')
    + (v.error ? '<div class="ms-card-actions"><button type="button" class="ms-btn" data-ms-act="refresh">Retry</button></div>' : '')
    + '</div>';
  const hasWaiting = waitingCount > 0 || waitingRows.length > 0;
  if (hasWaiting) {
    const first = waitingRows[0] || null;
    const sub = first ? first.agent + ": " + first.subject : "Open Waiting to review";
    const go = first ? (first.state === "user_review" ? "Review" : "Answer") : "Open";
    html += '<button type="button" class="ms-needs-banner" data-ms-act="nav" data-ms-value="waiting">'
      + '<span class="ms-nb-icon" aria-hidden="true">!</span>'
      + '<span class="ms-nb-text"><strong>' + msEsc((waitingCount || waitingRows.length) + " waiting on you") + '</strong>'
      + '<span class="ms-nb-sub" title="' + msEsc(sub) + '">' + msEsc(sub) + '</span></span>'
      + '<span class="ms-nb-go">' + go + '</span></button>';
  } else {
    html += '<div class="ms-quiet-row"><span class="ms-dot ok"></span><span>Nothing waiting on you right now.</span></div>';
  }
  html += '<div class="ms-section"><div class="ms-section-head"><h2>Quick actions</h2></div><div class="ms-quick-grid">';
  if (limit.supported) {
    html += '<button type="button" class="ms-quick' + (limit.engaged ? " on" : "") + '" data-ms-act="limit-open">'
      + msIcon("lowPower") + '<span>Active Agents<span class="ms-q-sub">' + msEsc(msLimitText(limit)) + '</span></span></button>';
  }
  html += '<button type="button" class="ms-quick' + (hasWaiting ? " on" : "") + '" data-ms-act="nav" data-ms-value="waiting">'
    + msIcon("waiting") + '<span>Review waiting<span class="ms-q-sub">'
    + msEsc(hasWaiting ? (waitingCount || waitingRows.length) + " waiting" : "None waiting") + '</span></span></button>'
    + '<button type="button" class="ms-quick" data-ms-act="nav" data-ms-value="send">'
    + msIcon("plus") + '<span>Interact<span class="ms-q-sub">New task</span></span></button></div></div>';
  const runs = Array.isArray(v.running) ? v.running : [];
  html += '<div class="ms-section"><div class="ms-section-head"><h2>Running now</h2>'
    + '<button type="button" class="ms-link" data-ms-act="nav" data-ms-value="queue">Open queue</button></div>'
    + (runs.length ? runs.map(msRunCardHTML).join("") : '<div class="ms-empty-row">No runs in progress.</div>') + '</div>';
  const failed = Array.isArray(v.failed) ? v.failed : [];
  if (failed.length) {
    html += '<div class="ms-section"><div class="ms-section-head"><h2>Needs attention</h2></div>'
      + failed.map(msFailedCardHTML).join("") + '</div>';
  }
  const queued = Array.isArray(v.queued) ? v.queued : [];
  if (queued.length) {
    html += '<div class="ms-section"><div class="ms-section-head"><h2>Up next</h2>'
      + '<button type="button" class="ms-link" data-ms-act="nav" data-ms-value="queue">All '
      + msEsc(counts.queued || queued.length) + ' queued</button></div>'
      + '<div class="ms-upnext">' + queued.slice(0, 2).map((item, i) =>
        '<div class="ms-upnext-row"><span class="ms-pos" aria-hidden="true">' + (i + 1) + '</span>'
        + '<span class="ms-upnext-main"><span class="ms-upnext-agent">'
        + msEsc(item.agent + (item.project ? " · " + item.project : "")) + '</span>'
        + '<span class="ms-upnext-title" title="' + msEsc(item.subject) + '">' + msEsc(item.subject) + '</span></span></div>').join("")
      + '</div></div>';
  }
  return html;
}
const MS_QCOUNT_ICON = { review: "◆", warn: "⚠", bad: "✕" };
const MS_QCOUNT_LABEL = { queued: "queued", running: "running", review: "review",
  warn: "needs input", bad: "dead" };
function msQCountHTML(cls, n) {
  const count = Number(n) || 0;
  const label = MS_QCOUNT_LABEL[cls] || cls;
  const text = count + " " + label;
  const icon = MS_QCOUNT_ICON[cls]
    ? '<span class="ms-qcount-icon" aria-hidden="true">' + MS_QCOUNT_ICON[cls] + '</span>'
    : '';
  return '<span class="ms-qcount ' + cls + '" title="' + msEsc(text)
    + '" aria-label="' + msEsc(text) + '">' + icon
    + '<span class="ms-qcount-n">' + msEsc(count) + '</span>'
    + '<span class="ms-qcount-label">' + msEsc(label) + '</span></span>';
}
function msQueueStatsHTML(view) {
  const v = view && typeof view === "object" ? view : {};
  const totals = v.totals && typeof v.totals === "object" ? v.totals : {};
  const counts = v.counts && typeof v.counts === "object" ? v.counts : {};
  const pick = (key, fallback) => {
    if (totals[key] != null) return Number(totals[key]) || 0;
    return Number(counts[fallback || key]) || 0;
  };
  const queued = pick("queued");
  const running = pick("running");
  const review = pick("review");
  const needs = pick("needs");
  const dead = pick("dead");
  let html = '<div class="ms-stat-row" role="group" aria-label="Queue totals">'
    + msQCountHTML("queued", queued);
  if (running) html += msQCountHTML("running", running);
  if (review) html += msQCountHTML("review", review);
  if (needs) html += msQCountHTML("warn", needs);
  if (dead) html += msQCountHTML("bad", dead);
  return html + '</div>';
}
function msQueueHTML(view) {
  const v = view && typeof view === "object" ? view : {};
  const running = Array.isArray(v.running) ? v.running : [];
  const failed = Array.isArray(v.failed) ? v.failed : [];
  const queued = Array.isArray(v.queued) ? v.queued : [];
  let html = msQueueStatsHTML(v) + msAgentSummaryHTML(v);
  if (running.length) {
    html += '<div class="ms-section"><div class="ms-section-head"><h2>Running</h2></div>'
      + running.map(msRunCardHTML).join("") + '</div>';
  }
  if (failed.length) {
    html += '<div class="ms-section"><div class="ms-section-head"><h2>Failed</h2></div>'
      + failed.map(msFailedCardHTML).join("") + '</div>';
  }
  if (queued.length) {
    html += '<div class="ms-section"><div class="ms-section-head"><h2>Queued</h2></div>'
      + queued.map(msQueuedCardHTML).join("") + '</div>';
  }
  if (!running.length && !failed.length && !queued.length) {
    html += '<div class="ms-empty-state"><span class="ms-empty-icon">' + msIcon("check") + '</span>'
      + '<h2>Queue is empty</h2><p>Nothing running, queued or failed.</p>'
      + '<button type="button" class="ms-btn ms-btn-primary" data-ms-act="nav" data-ms-value="send">'
      + msIcon("plus") + 'Interact</button></div>';
  }
  return html;
}
function msReviewCardHTML(row) {
  const w = row || {}, id = msEsc(w.id);
  const preview = w.context ? String(w.context) : "";
  const full = typeof w.full === "string" ? w.full : "";
  const expandable = !!(preview && full && full !== preview);
  let body = "";
  if (expandable) {
    body = '<p class="ms-card-context ms-review-preview" id="ms-review-preview-' + id + '">' + msEsc(preview) + '</p>'
      + '<p class="ms-card-context ms-review-full" id="ms-review-full-' + id + '" hidden>' + msEsc(full) + '</p>'
      + '<button type="button" class="ms-btn ms-review-expand" id="ms-review-toggle-' + id
      + '" data-ms-act="toggle-review" data-ms-id="' + id
      + '" aria-expanded="false" aria-controls="ms-review-full-' + id + '">Show full message</button>';
  } else if (preview) {
    body = '<p class="ms-card-context">' + msEsc(preview) + '</p>';
  }
  return '<article class="ms-card ms-review-card" data-review-card="' + id + '">'
    + '<div class="ms-card-top"><span class="ms-agent-chip"><span class="ms-avatar" aria-hidden="true">'
    + msEsc(msInitials(w.agent)) + '</span>' + msEsc(w.agent) + '</span>'
    + (w.project ? '<span class="ms-tag">' + msEsc(w.project) + '</span>' : '')
    + '<span class="ms-state-chip review">Review</span><span class="ms-wait-age">'
    + msEsc(msAgo(w.created_at)) + '</span></div>'
    + '<h3 class="ms-card-title">' + msEsc(w.subject) + '</h3>'
    + body
    + '<div class="ms-review-actions"><button type="button" class="ms-btn ms-review-done" data-ms-act="ack-review" data-ms-id="'
    + id + '" aria-label="Mark ' + id + ' reviewed" title="Acknowledge this review; no reply needed">'
    + msIcon("check") + 'Done</button></div></article>';
}
function msToggleReview(id, btn) {
  const mid = String(id || "");
  if (!mid) return false;
  const preview = document.getElementById("ms-review-preview-" + mid);
  const full = document.getElementById("ms-review-full-" + mid);
  const button = btn || document.getElementById("ms-review-toggle-" + mid);
  const expand = !button || button.getAttribute("aria-expanded") !== "true";
  if (preview) preview.hidden = expand;
  if (full) full.hidden = !expand;
  if (button) {
    button.setAttribute("aria-expanded", expand ? "true" : "false");
    button.textContent = expand ? "Show less" : "Show full message";
  }
  return expand;
}
function msWaitingHTML(rows) {
  const list = Array.isArray(rows) ? rows : [];
  if (!list.length) {
    return '<div class="ms-empty-state"><span class="ms-empty-icon">' + msIcon("check") + '</span>'
      + '<h2>You’re all caught up</h2>'
      + '<p>No questions or reviews are waiting on you. New ones appear here and on Home.</p>'
      + '<button type="button" class="ms-btn" data-ms-act="nav" data-ms-value="home">Back to Home</button></div>';
  }
  const answers = list.filter((r) => r && r.kind === "answer");
  const reviews = list.filter((row) => row && row.state === "user_review").length;
  const questionTotal = list.length - reviews - answers.length;
  const bits = (questionTotal ? questionTotal + (questionTotal === 1 ? " question" : " questions") : "")
    + (questionTotal && reviews ? " · " : "") + (reviews ? reviews + (reviews === 1 ? " review" : " reviews") : "")
    + ((questionTotal || reviews) && answers.length ? " · " : "")
    + (answers.length ? answers.length + (answers.length === 1 ? " answer waiting" : " answers waiting") : "");
  const tools = '<div class="ms-wait-tools"><span class="ms-wait-summary">' + msEsc(bits) + '</span>'
    + (answers.length > 1 ? '<button type="button" class="ms-btn" data-ms-act="clear-answers">Clear answers</button>' : '')
    + (reviews ? '<button type="button" class="ms-btn ms-review-clear" data-ms-act="clear-reviews" aria-label="Clear '
      + reviews + (reviews === 1 ? " review" : " reviews") + '" title="Acknowledge all ' + reviews + ' review rows">Clear reviews</button>' : '')
    + '</div>';
  return tools + list.map((row) => {
    const w = row || {};
    if (w.kind === "answer") return msAnswerCardHTML(w);
    if (w.state === "user_review") return msReviewCardHTML(w);
    const id = msEsc(w.id), questions = Array.isArray(w.questions) ? w.questions : [];
    let hasInlineOptions = false, qs = "";
    questions.forEach((q) => {
      qs += '<li><span class="ms-q-text">' + msEsc(q && q.text) + '</span>';
      if (q && Array.isArray(q.options) && q.options.length) {
        hasInlineOptions = true;
        qs += '<span class="ms-answer-options">' + q.options.map((o) =>
          '<button type="button" class="ms-btn ms-btn-primary" data-ms-act="answer-option" data-ms-id="'
          + id + '" data-ms-value="' + msEsc(o.value) + '">' + msEsc(o.label) + '</button>').join("") + '</span>';
      }
      qs += '</li>';
    });
    let shared = "";
    if (!hasInlineOptions && Array.isArray(w.options) && w.options.length) {
      shared = '<div class="ms-answer-options">' + w.options.map((o) =>
        '<button type="button" class="ms-btn ms-btn-primary" data-ms-act="answer-option" data-ms-id="'
        + id + '" data-ms-value="' + msEsc(o.value) + '">' + msEsc(o.label) + '</button>').join("") + '</div>';
    }
    return '<article class="ms-card ms-wait-card" data-wait-card="' + id + '">'
      + '<div class="ms-card-top"><span class="ms-agent-chip"><span class="ms-avatar" aria-hidden="true">'
      + msEsc(msInitials(w.agent)) + '</span>' + msEsc(w.agent) + '</span>'
      + (w.project ? '<span class="ms-tag">' + msEsc(w.project) + '</span>' : '')
      + '<span class="ms-wait-age">' + msEsc(msAgo(w.created_at)) + '</span></div>'
      + '<h3 class="ms-card-title">' + msEsc(w.subject) + '</h3>'
      + (w.context ? '<p class="ms-card-context">' + msEsc(w.context) + '</p>' : '')
      + (qs ? '<ol class="ms-questions">' + qs + '</ol>' : '') + shared
      + '<div class="ms-reply-box">'
      + '<label class="ms-sr-only" for="ms-reply-' + id + '">Reply to ' + msEsc(w.agent) + '</label>'
      + '<textarea id="ms-reply-' + id + '" rows="3" data-ms-reply="' + id
      + '" placeholder="Type your answer…" aria-describedby="ms-reply-err-' + id + '"></textarea>'
      + '<p class="ms-field-error" id="ms-reply-err-' + id + '" role="alert" hidden>Type an answer first.</p>'
      + '<button type="button" class="ms-btn ms-btn-primary" data-ms-act="answer-reply" data-ms-id="'
      + id + '">' + msIcon("check") + 'Send ' + 'answer</button></div>'
      + '<div class="ms-wait-foot"><button type="button" class="ms-link" data-ms-act="dismiss-waiting" data-ms-id="'
      + id + '">Dismiss</button></div></article>';
  }).join("");
}
function msSetReviewBusy(btn, busy, text) {
  if (!btn) return;
  btn.disabled = !!busy;
  if (busy) btn.setAttribute("aria-busy", "true"); else btn.removeAttribute("aria-busy");
  if (text != null) btn.textContent = text;
}
function msAcknowledgeReview(id, btn) {
  const mid = String(id || "");
  if (!mid) return Promise.resolve();
  return msAction("review:" + mid, async () => {
    msSetReviewBusy(btn, true, "…");
    try { await post("/api/messages/" + encodeURIComponent(mid) + "/review", {}); }
    catch (err) {
      msSetReviewBusy(btn, false, "Done");
      if (btn) btn.title = "Could not acknowledge: " + String((err && err.message) || err || "request failed");
      throw err;
    }
    msSetReviewBusy(btn, false, "Done"); msToast("Review cleared"); await msRefresh(true);
  });
}
function msClearReviews(rows, btn) {
  const ids = msReviewIds(rows);
  if (!ids.length) return Promise.resolve();
  return msAction("clear-reviews", async () => {
    let cleared = 0; msSetReviewBusy(btn, true);
    try {
      for (const id of ids) {
        msSetReviewBusy(btn, true, "Clearing " + (cleared + 1) + "/" + ids.length + "…");
        await post("/api/messages/" + encodeURIComponent(id) + "/review", {}); cleared += 1;
      }
    } catch (err) {
      msSetReviewBusy(btn, false, "Clear reviews");
      if (btn) btn.title = "Cleared " + cleared + " of " + ids.length + ": " + String((err && err.message) || err || "request failed");
      if (cleared) await msRefresh(true);
      throw err;
    }
    msSetReviewBusy(btn, false, "Clear reviews");
    msToast("Cleared " + ids.length + (ids.length === 1 ? " review" : " reviews")); await msRefresh(true);
  });
}
// --8<-- end mobile-drive:pure
const msDrive = {
  on: false, tab: "home", theme: "dark", infoTab: "header", infoTried: "", infoAnchors: null,
  view: null, error: "", fetching: false,
  details: {}, drafts: {}, projects: null, projectSig: "", agentSig: "",
  sendProject: "", sendPriority: "normal", highlightId: "", highlightUntil: 0,
  busy: {}, cancelling: {}, sig: { home: "", queue: "", waiting: "" },
  toastTimer: null, lastFetch: 0, modalConfirm: null, modalReturn: null
};
function msReadTheme() {
  try {
    const saved = localStorage.getItem(MS_THEME_KEY);
    return saved === "light" ? "light" : "dark";
  } catch (e) { return "dark"; }
}
function msApplyTheme(theme) {
  msDrive.theme = theme === "light" ? "light" : "dark";
  const app = $("#mapp");
  if (app) app.setAttribute("data-ms-theme", msDrive.theme);
  document.body.setAttribute("data-ms-theme", msDrive.theme);
  try { localStorage.setItem(MS_THEME_KEY, msDrive.theme); } catch (e) { /* storage blocked */ }
  const btn = $("#ms-theme-btn");
  if (!btn) return;
  btn.innerHTML = msDrive.theme === "dark" ? MS_ICON.sun : MS_ICON.moon;
  const label = msDrive.theme === "dark" ? "Switch to light theme" : "Switch to dark theme";
  btn.setAttribute("aria-label", label);
  btn.title = label;
}
function msToast(message) {
  const el = $("#ms-toast");
  if (!el) return;
  el.textContent = String(message == null ? "" : message);
  el.classList.add("show");
  clearTimeout(msDrive.toastTimer);
  msDrive.toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}
function msSetBanner(text) {
  const el = $("#ms-banner");
  if (!el) return;
  el.textContent = text || "";
  el.hidden = !text;
}
function msSyncPriority() {
  document.querySelectorAll("#ms-priority [data-ms-priority]").forEach((btn) => {
    const on = btn.getAttribute("data-ms-priority") === msDrive.sendPriority;
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.classList.toggle("on", on);
  });
}
function msSyncSend(view) {
  const agents = (view && Array.isArray(view.agents)) ? view.agents : [];
  const sel = $("#ms-agent");
  if (sel && agents.length) {
    const sig = agents.map((a) => a.name).join("\u0000");
    if (sig !== msDrive.agentSig) {
      msDrive.agentSig = sig;
      const current = sel.value;
      sel.innerHTML = "";
      agents.forEach((a) => {
        const opt = document.createElement("option");
        opt.value = a.name;
        opt.textContent = a.name;
        sel.appendChild(opt);
      });
      const names = agents.map((a) => a.name);
      sel.value = names.indexOf(current) >= 0 ? current : names[0];
    }
  }
  const slugs = msProjectSlugs(msDrive.projects);
  if (msDrive.sendProject && slugs.indexOf(msDrive.sendProject) < 0) msDrive.sendProject = "";
  const projectSel = $("#ms-project");
  const projectSig = slugs.join("\u0000") + "\u0000" + msDrive.sendProject;
  if (projectSel && projectSig !== msDrive.projectSig) {
    msDrive.projectSig = projectSig;
    projectSel.innerHTML = msProjectOptionsHTML(slugs, msDrive.sendProject);
    projectSel.value = msDrive.sendProject;
  }
}
function msRestoreReplyDrafts() {
  document.querySelectorAll("#ms-waiting-body textarea[data-ms-reply]").forEach((ta) => {
    const id = ta.getAttribute("data-ms-reply") || "";
    if (Object.prototype.hasOwnProperty.call(msDrive.drafts, id)) ta.value = msDrive.drafts[id];
  });
}
function msPruneDrafts(rows) {
  const keep = {};
  (rows || []).forEach((r) => { keep[String(r.id)] = true; });
  Object.keys(msDrive.drafts).forEach((id) => { if (!keep[id]) delete msDrive.drafts[id]; });
  Object.keys(msDrive.details).forEach((id) => { if (!keep[id]) delete msDrive.details[id]; });
}
function msGo(tab, opts) {
  const names = ["home", "queue", "info", "waiting", "send"];
  const target = names.indexOf(tab) >= 0 ? tab : "home";
  if (msDrive.tab !== target) {
    msDrive.tab = target;
    document.querySelectorAll("#mapp .ms-screen").forEach((sec) => {
      const on = sec.id === "ms-" + target; sec.hidden = !on; sec.classList.toggle("ms-active", on);
    });
    document.querySelectorAll("#mapp .ms-tab").forEach((btn) => {
      if (btn.getAttribute("data-ms-tab") === target) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    const main = $("#ms-main");
    if (main) main.scrollTop = 0;
  }
  if (!(opts && opts.focus === false)) {
    const screen = document.getElementById("ms-" + target); if (screen && typeof screen.focus === "function") screen.focus({ preventScroll: true });
  }
  if (msDrive.on && Date.now() - msDrive.lastFetch > 1500) msRefresh();
  if (target === "info") msSyncInfo();
}
function msRender(force) {
  if (!msDrive.on) return;
  const view = msDrive.view;
  const homeBody = $("#ms-home-body"), queueBody = $("#ms-queue-body"), waitingBody = $("#ms-waiting-body");
  if (!view) {
    if (homeBody) homeBody.innerHTML = msDrive.error ? '<div class="ms-empty-row">' + msEsc(msDrive.error) + '</div><div class="ms-card-actions"><button type="button" class="ms-btn ms-btn-primary" data-ms-act="refresh">Retry</button></div>' : '<div class="ms-empty-row">Loading…</div>';
    return;
  }
  const counts = view.counts || {}, qCount = Number(counts.queued) || 0, wCount = msWaitingCount(counts);
  const qBadge = $("#ms-queue-badge"), wBadge = $("#ms-waiting-badge");
  if (qBadge) { qBadge.textContent = qCount ? String(qCount) : ""; qBadge.hidden = !qCount; }
  if (wBadge) { wBadge.textContent = wCount ? String(wCount) : ""; wBadge.hidden = !wCount; }
  const sub = $("#ms-sub");
  if (sub) sub.textContent = view.ts ? "updated " + msClock(view.ts) : "mobile";
  msSetBanner(msDrive.error);
  const waitingRows = Array.isArray(view.waiting) ? view.waiting : (Array.isArray(view.needs) ? view.needs : []);
  const homeView = Object.assign({}, view, { error: msDrive.error });
  const homeSig = JSON.stringify([homeView.counts, homeView.running, homeView.failed,
    waitingRows.map((n) => n.id + "|" + (n.state || "") + "|" + (n.kind || "") + "|" + n.subject + "|" + n.agent),
    (homeView.queued || []).map((q) => q.id + "|" + q.priority + "|" + (q.deferred ? 1 : 0)),
    homeView.capacity, homeView.limit, homeView.supervisorPid, homeView.restart, msDrive.error]);
  if (force || homeSig !== msDrive.sig.home) {
    msDrive.sig.home = homeSig;
    if (homeBody) homeBody.innerHTML = msHomeHTML(homeView);
  }
  const queued = (view.queued || []).map((q) => Object.assign({}, q, { fresh: !!msDrive.highlightId && q.id === msDrive.highlightId }));
  const queueView = Object.assign({}, view, { queued: queued });
  const queueSig = JSON.stringify([queueView.counts, queueView.totals, queueView.running, queueView.failed,
    queued.map((q) => q.id + "|" + q.agent + "|" + q.priority + "|" + (q.deferred ? 1 : 0)
      + "|" + (q.fresh ? 1 : 0) + "|" + (q.editable ? 1 : 0))]);
  if (force || queueSig !== msDrive.sig.queue) {
    msDrive.sig.queue = queueSig;
    if (queueBody) queueBody.innerHTML = msQueueHTML(queueView);
  }
  const waitingSig = JSON.stringify(waitingRows.map((n) => [n.id, n.state, n.kind, n.subject, n.agent,
    n.project, n.context, n.full, n.questions, n.options, n.created_at,
    n.answer && n.answer.body, n.answer && n.answer.format, n.answer && n.answer.key_points]));
  if (force || waitingSig !== msDrive.sig.waiting) {
    msDrive.sig.waiting = waitingSig;
    if (waitingBody) { waitingBody.innerHTML = msWaitingHTML(waitingRows); msRestoreReplyDrafts(); }
    msPruneDrafts(waitingRows);
  }
  msSyncSend(view);
  msSyncInfo();
}
async function msLoadProjects() {
  try {
    const data = await api("/api/projects");
    msDrive.projects = Array.isArray(data && data.projects) ? data.projects : [];
  } catch (err) { if (msDrive.projects == null) msDrive.projects = []; }
}
async function msRefresh(force) {
  if (!msDrive.on || msDrive.fetching) return;
  msDrive.fetching = true;
  const get = (path) => api(path, { cache: "no-store" }).then((value) => ({ ok: true, value: value })).catch((err) => ({ ok: false, err: err }));
  try {
    if (msDrive.projects == null) await msLoadProjects();
    const res = await Promise.all([
      get("/api/overview"), get("/api/queue?limit=100"),
      get("/api/messages?state=needs_input&limit=50"), get("/api/messages?state=user_review&limit=50"),
      get("/api/messages?state=user_answer&limit=50"), get("/api/messages?state=dead,failed&limit=50"),
      get("/api/metrics?days=1"), get("/api/state")
    ]);
    const ov = res[0], qu = res[1], ni = res[2], rv = res[3], an = res[4], fa = res[5], me = res[6], st = res[7];
    if (!ov.ok && !qu.ok) {
      const err = ov.err || qu.err || {};
      msDrive.error = err.status === 401 ? "Not authorized — open the panel with ?token=… once." : "Could not reach the supervisor. Retrying…";
      msDrive.lastFetch = Date.now(); msRender(force); return;
    }
    msDrive.error = (!ov.ok || !qu.ok) ? "Some panel data could not be loaded. Retrying…" : "";
    const needsPayload = ni.ok ? ni.value : null;
    const needsList = needsPayload && Array.isArray(needsPayload.messages) ? needsPayload.messages.filter((m) => m && m.state === "needs_input") : [];
    const reviewsPayload = rv.ok ? rv.value : null;
    const reviewList = reviewsPayload && Array.isArray(reviewsPayload.messages) ? reviewsPayload.messages.filter((m) => m && m.state === "user_review") : [];
    const details = {}, missing = [];
    [needsList, reviewList].forEach((list) => list.forEach((m) => {
      const id = String(m.id || "");
      if (!id || details[id]) return;
      if (msDrive.details[id]) details[id] = msDrive.details[id]; else missing.push(id);
    }));
    if (missing.length) {
      const batch = missing.slice(0, 10);
      const got = await Promise.all(batch.map((id) => api("/api/messages/" + encodeURIComponent(id), { cache: "no-store" }).catch(() => null)));
      batch.forEach((id, i) => { if (got[i]) { msDrive.details[id] = got[i]; details[id] = got[i]; } });
    }
    if (ov.ok && ov.value && Array.isArray(ov.value.active) && Object.keys(msDrive.cancelling).length) {
      const nowMs = Date.now(), activeIds = {};
      ov.value.active = ov.value.active.filter((r) => {
        const rid = String(r.run_id || r.id || ""); activeIds[rid] = true;
        const at = msDrive.cancelling[rid]; return !(at && nowMs - at < 60000);
      });
      Object.keys(msDrive.cancelling).forEach((rid) => {
        if (!activeIds[rid] || nowMs - msDrive.cancelling[rid] >= 60000) delete msDrive.cancelling[rid];
      });
    }
    const view = msBuildView({ ts: qu.ok && qu.value && qu.value.ts, overview: ov.ok ? ov.value : null,
      queue: qu.ok ? qu.value : null, needs: needsPayload, reviews: reviewsPayload, answers: an.ok ? an.value : null,
      failed: fa.ok ? fa.value : null, metrics: me.ok ? me.value : null,
      state: st.ok ? st.value : null, details: details }, Date.now());
    view.error = msDrive.error; msDrive.view = view; msDrive.lastFetch = Date.now();
    if (msDrive.highlightId && Date.now() > msDrive.highlightUntil) msDrive.highlightId = "";
    msRender(force);
  } catch (err) { msDrive.error = "Could not reach the supervisor. Retrying…"; msRender(force); }
  finally { msDrive.fetching = false; }
}
async function msAction(key, fn) {
  if (key) {
    if (msDrive.busy[key]) return;
    msDrive.busy[key] = true;
  }
  try {
    await fn();
  } catch (err) {
    msToast(String((err && err.message) || err || "Action failed"));
  } finally {
    if (key) delete msDrive.busy[key];
  }
}
function msModalParts() {
  return {
    modal: $("#ms-modal"), title: $("#ms-modal-title"), desc: $("#ms-modal-desc"),
    options: $("#ms-modal-options"), confirm: $("#ms-modal-confirm"),
    cancel: $("#ms-modal-cancel"), backdrop: $("#ms-modal-backdrop"),
    sheet: $("#mapp .ms-sheet")
  };
}
function msCloseModal(confirmed) {
  const p = msModalParts();
  if (!p.modal || p.modal.hidden) return;
  p.modal.hidden = true;
  const cb = msDrive.modalConfirm;
  msDrive.modalConfirm = null;
  const back = msDrive.modalReturn;
  msDrive.modalReturn = null;
  if (confirmed && cb) cb();
  if (back && typeof back.focus === "function" && document.contains(back)) back.focus();
}
function msOpenConfirm(opts) {
  const p = msModalParts();
  if (!p.modal || !p.title || !p.desc || !p.confirm || !p.cancel || !p.options) return;
  msDrive.modalReturn = document.activeElement;
  msDrive.modalConfirm = opts.onConfirm || null;
  p.title.textContent = opts.title || "Confirm";
  p.desc.textContent = opts.desc || "";
  p.confirm.textContent = opts.confirmLabel || "Confirm";
  p.confirm.className = "ms-btn " + (opts.confirmClass === "primary" ? "ms-btn-primary" : "ms-btn-danger");
  p.confirm.hidden = false;
  p.options.hidden = true;
  p.options.innerHTML = "";
  p.cancel.hidden = false;
  p.cancel.textContent = opts.cancelLabel || "Keep it";
  p.modal.hidden = false;
  p.cancel.focus();
}
function msOpenLimitSheet() {
  const limit = (msDrive.view && msDrive.view.limit) || { supported: false };
  if (!limit.supported) { msToast("Active Agents is not available on this server."); return; }
  const p = msModalParts();
  if (!p.modal || !p.title || !p.desc || !p.confirm || !p.cancel || !p.options) return;
  msDrive.modalReturn = document.activeElement;
  p.title.textContent = "Active Agents";
  p.desc.textContent = "Choose how many agents may run at once. 0 pauses dispatch.";
  p.options.innerHTML = '<label class="ms-range-label" for="ms-limit-slider">'
    + 'Active Agents</label>'
    + '<input type="range" id="ms-limit-slider" class="ms-range" min="0" max="'
    + msEsc(limit.maxAgents) + '" step="1" value="' + msEsc(limit.agents) + '"'
    + ' aria-label="Active Agents">'
    + '<div class="ms-range-note" id="ms-limit-note" role="status" aria-live="polite">'
    + msEsc(msLimitText(limit)) + '</div>';
  const slider = p.options.querySelector("#ms-limit-slider");
  const note = p.options.querySelector("#ms-limit-note");
  if (slider && note) {
    slider.addEventListener("input", () => {
      const value = Math.max(0, Math.min(limit.maxAgents, msLimitInt(slider.value) || 0));
      note.textContent = msLimitText(Object.assign({}, limit, {
        agents: value, cap: value, engaged: value < limit.maxAgents
      }));
    });
  }
  msDrive.modalConfirm = () => {
    const value = slider ? msLimitInt(slider.value) : limit.agents;
    msSetLimit(value == null ? limit.agents : value);
  };
  p.confirm.className = "ms-btn ms-btn-primary";
  p.confirm.textContent = "Apply";
  p.confirm.hidden = false;
  p.options.hidden = false;
  p.cancel.hidden = false;
  p.cancel.textContent = "Close";
  p.modal.hidden = false;
  (slider || p.cancel).focus();
}
function msModalKeydown(ev) {
  const p = msModalParts();
  if (!p.modal || p.modal.hidden) return;
  if (ev.key === "Escape") { ev.preventDefault(); msCloseModal(false); return; }
  if (ev.key !== "Tab") return;
  const focusables = Array.prototype.slice.call(
    p.modal.querySelectorAll(
      "button:not([hidden]):not([disabled]), input:not([hidden]):not([disabled])"));
  if (!focusables.length) return;
  const idx = focusables.indexOf(document.activeElement);
  if (ev.shiftKey && idx <= 0) { ev.preventDefault(); focusables[focusables.length - 1].focus(); }
  else if (!ev.shiftKey && idx === focusables.length - 1) { ev.preventDefault(); focusables[0].focus(); }
  else if (idx < 0) { ev.preventDefault(); focusables[0].focus(); }
}
function msConfirmCancelRun(runId) {
  const run = ((msDrive.view && msDrive.view.running) || []).find((r) => r.id === runId);
  const who = run ? run.agent : "this", paused = !!(run && run.paused);
  const what = run && run.subject ? " “" + run.subject + "”" : "";
  msOpenConfirm({
    title: "Cancel this run?",
    desc: paused
      ? "Cancel " + who + "’s paused run" + what + "? It is resumed, then the queued task is cancelled."
      : "Cancel " + who + "’s run" + what + "? The running process is stopped and the task is marked cancelled.",
    confirmLabel: "Cancel run",
    onConfirm: () => {
      msAction("run:" + runId, () => (paused
        ? post("/api/runs/" + encodeURIComponent(runId) + "/resume", { reason: "cancelled from mobile panel" })
          .then((res) => post("/api/messages/" + encodeURIComponent((res && res.message_id) || run.message_id) + "/cancel",
            { reason: "cancelled from mobile panel", reason_code: "operator" }))
        : post("/api/runs/" + encodeURIComponent(runId) + "/cancel",
          { reason: "cancelled from mobile panel", reason_code: "operator" }))
        .then(() => { msDrive.cancelling[runId] = Date.now(); msToast("Cancel requested"); return msRefresh(true); }));
    }
  });
}
function msRunToggle(runId, act) {
  const resume = act === "resume";
  return msAction("run:" + runId, () => post("/api/runs/" + encodeURIComponent(runId) + (resume ? "/resume" : "/pause"),
    { reason: (resume ? "resumed" : "paused") + " from mobile panel" })
    .then(() => { msToast(resume ? "Resumed — queued again" : "Pause requested"); return msRefresh(true); }));
}
function msConfirmCancelQueued(id) {
  const it = ((msDrive.view && msDrive.view.queued) || []).find((q) => q.id === id);
  const what = it && it.subject ? " “" + it.subject + "”" : "";
  msOpenConfirm({ title: "Cancel queued task?", confirmLabel: "Cancel task",
    desc: "Cancel " + (it ? it.agent + "’s" : "this") + " queued task" + what + "? It will not run.",
    onConfirm: () => msAction("queued:" + id, () => post("/api/messages/" + encodeURIComponent(id) + "/cancel",
      { reason: "cancelled from mobile panel", reason_code: "operator" }).then(() => {
        msToast("Queued task cancelled"); return msRefresh(true); })) });
}
function msRetryMessage(id) {
  return msAction("retry:" + id, async () => {
    await post("/api/messages/" + encodeURIComponent(id) + "/retry", {});
    msToast("Retried — queued again");
    await msRefresh(true);
  });
}
function msDismissMessage(id, label) {
  return msAction("dismiss:" + id, async () => {
    await post("/api/messages/" + encodeURIComponent(id) + "/dismiss",
      { reason: "answered or superseded" });
    delete msDrive.details[id];
    delete msDrive.drafts[id];
    msToast(label || "Dismissed");
    await msRefresh(true);
  });
}
function msSendAnswer(id) {
  const ta = document.getElementById("ms-reply-" + id);
  const err = document.getElementById("ms-reply-err-" + id);
  const text = ta ? String(ta.value || "").trim() : "";
  if (!text) {
    if (err) err.hidden = false;
    if (ta) { ta.classList.add("invalid"); ta.focus(); }
    return;
  }
  if (err) err.hidden = true;
  if (ta) ta.classList.remove("invalid");
  return msAction("answer:" + id, async () => {
    await post("/api/messages/" + encodeURIComponent(id) + "/answer", { body: text });
    delete msDrive.drafts[id];
    delete msDrive.details[id];
    msToast("Answer sent");
    await msRefresh(true);
  });
}
function msAnswerOption(id, value) {
  const body = String(value == null ? "" : value);
  if (!body.trim()) return;
  return msAction("answer:" + id, async () => {
    await post("/api/messages/" + encodeURIComponent(id) + "/answer", { body: body });
    delete msDrive.drafts[id];
    delete msDrive.details[id];
    msToast("Answer sent");
    await msRefresh(true);
  });
}
function msAckAnswer(id) {
  return msAction("ack-answer:" + id, async () => {
    await post("/api/messages/" + encodeURIComponent(id) + "/answer/read", {});
    msToast("Answer marked read"); await msRefresh(true);
  });
}
function msClearAnswers() {
  const ids = ((msDrive.view && msDrive.view.answers) || []).map((r) => r && r.id).filter(Boolean);
  if (!ids.length) return;
  return msAction("clear-answers", async () => {
    let done = 0;
    for (const id of ids) { await post("/api/messages/" + encodeURIComponent(id) + "/answer/read", {}); done += 1; }
    msToast(done === 1 ? "Answer marked read" : done + " answers marked read"); await msRefresh(true);
  });
}
function msSetLimit(agents) {
  const limit = (msDrive.view && msDrive.view.limit) || { supported: false };
  if (!limit.supported || limit.enabled === false) return;
  const raw = msLimitInt(agents);
  if (raw == null) return;
  const n = Math.max(0, Math.min(limit.maxAgents, raw));
  msCloseModal(false);
  return msAction("limit", async () => {
    await post("/api/low-power", { agents: n });
    msToast("Active agents set to " + n + (n === 0 ? " (off)" : ""));
    await msRefresh(true);
  });
}
function msSubmitSend(ev) {
  if (ev) ev.preventDefault();
  const taskEl = $("#ms-task");
  const agentEl = $("#ms-agent");
  const taskErr = $("#ms-task-error");
  const sendErr = $("#ms-send-error");
  const model = msSendBody({
    task: taskEl ? taskEl.value : "",
    to: agentEl ? agentEl.value : "",
    project: msDrive.sendProject,
    priority: msDrive.sendPriority
  });
  if (sendErr) { sendErr.hidden = true; sendErr.textContent = ""; }
  if (!model.ok) {
    if (model.error.indexOf("task") >= 0 && taskErr) {
      taskErr.textContent = model.error;
      taskErr.hidden = false;
      if (taskEl) { taskEl.classList.add("invalid"); taskEl.focus(); }
    } else if (sendErr) {
      sendErr.textContent = model.error;
      sendErr.hidden = false;
    }
    return;
  }
  if (taskErr) taskErr.hidden = true;
  if (taskEl) taskEl.classList.remove("invalid");
  if (msDrive.busy.send) return;
  msDrive.busy.send = true;
  const btn = $("#ms-send-submit");
  if (btn) btn.disabled = true;
  post("/api/messages", model.body).then((res) => {
    msToast("Sent to " + model.body.to);
    if (taskEl) taskEl.value = "";
    msDrive.highlightId = res && res.id ? String(res.id) : "";
    msDrive.highlightUntil = Date.now() + 20000;
    msGo("queue");
    return msRefresh(true);
  }).catch((err) => {
    const msg = String((err && err.message) || err || "Send failed");
    if (sendErr) { sendErr.textContent = msg; sendErr.hidden = false; }
    msToast(msg);
  }).finally(() => {
    msDrive.busy.send = false;
    if (btn) btn.disabled = false;
  });
}
function msSetInfoTab(tab) {
  msDrive.infoTab = msInfoTabOf(tab);
  document.querySelectorAll("#mapp [data-ms-info-tab]").forEach((btn) => {
    const on = btn.getAttribute("data-ms-info-tab") === msDrive.infoTab;
    btn.setAttribute("aria-selected", on ? "true" : "false"); btn.classList.toggle("ms-on", on);
  });
  const head = document.getElementById("ms-info-head"), term = document.getElementById("ms-info-term");
  if (head) head.hidden = msDrive.infoTab !== "header";
  if (term) term.hidden = msDrive.infoTab !== "terminal";
}
function msSyncInfo() {
  if (!msDrive.on) return;
  const cur = (typeof state === "object" && state && state.runId) ? String(state.runId) : "";
  const target = msInfoRunTarget(msDrive.view && msDrive.view.running, cur);
  if (msDrive.tab === "info" && target && target !== cur && typeof openRun === "function" && msDrive.infoTried !== target) {
    msDrive.infoTried = target;
    Promise.resolve(openRun(target, { reveal: false })).catch(() => { if (msDrive.infoTried === target) msDrive.infoTried = ""; });
  }
  const empty = document.getElementById("ms-info-empty"); if (empty) empty.hidden = !!(cur || target);
  msSetInfoTab(msDrive.infoTab);
}
// Info is the mobile face of the Following panel: move its run header, failure strip and transcript into the Info panes (anchors restore desktop positions).
function msMountInfo() {
  if (!msDrive.on || document.body.classList.contains("mobile-tabs-open")) return;
  const head = document.getElementById("ms-info-head"), term = document.getElementById("ms-info-term");
  if (!head || !term || msDrive.infoAnchors) { if (head) msSetInfoTab(msDrive.infoTab); return; }
  const empty = document.getElementById("ms-info-empty"), anchors = msDrive.infoAnchors = {};
  [["run-progress", head, empty], ["d-failure", head, empty], ["transcript", term, null]].forEach((row) => {
    const el = document.getElementById(row[0]); if (!el) return;
    const anchor = document.createComment("ms-info:" + row[0]);
    if (el.parentNode) el.parentNode.replaceChild(anchor, el);
    anchors[row[0]] = anchor;
    if (row[2] && row[2].parentNode === row[1]) row[1].insertBefore(el, row[2]); else row[1].appendChild(el);
  });
  msSetInfoTab(msDrive.infoTab); msSyncInfo();
}
function msRestoreInfo() {
  const anchors = msDrive.infoAnchors || {};
  Object.keys(anchors).forEach((id) => { const el = document.getElementById(id), anchor = anchors[id];
    if (el && anchor && anchor.parentNode) anchor.parentNode.replaceChild(el, anchor); });
  msDrive.infoAnchors = null;
}
function msBindEvents() {
  const app = $("#mapp");
  if (!app) return;
  app.addEventListener("click", (ev) => {
    const target = ev.target;
    if (!target || !target.closest) return;
    const tabBtn = target.closest("[data-ms-tab]");
    if (tabBtn) { msGo(tabBtn.getAttribute("data-ms-tab")); return; }
    const infoBtn = target.closest("[data-ms-info-tab]");
    if (infoBtn) { msSetInfoTab(infoBtn.getAttribute("data-ms-info-tab")); return; }
    const prioBtn = target.closest("[data-ms-priority]");
    if (prioBtn) { msDrive.sendPriority = prioBtn.getAttribute("data-ms-priority") || "normal"; msSyncPriority(); return; }
    const btn = target.closest("[data-ms-act]");
    if (!btn) return;
    const act = btn.getAttribute("data-ms-act") || "";
    const id = btn.getAttribute("data-ms-id") || "";
    const value = btn.getAttribute("data-ms-value") || "";
    if (act === "nav") msGo(value);
    else if (act === "refresh") msRefresh(true);
    else if (act === "limit-open") msOpenLimitSheet();
    else if (act === "cancel-run") msConfirmCancelRun(id);
    else if (act === "pause-run" || act === "resume-run") msRunToggle(id, act === "pause-run" ? "pause" : "resume");
    else if (act === "cancel-queued") msConfirmCancelQueued(id);
    else if (act === "retry") msRetryMessage(id);
    else if (act === "dismiss-failed") msDismissMessage(id, "Dismissed");
    else if (act === "edit-msg") openMessageEdit(id);
    else if (act === "answer-option") msAnswerOption(id, value);
    else if (act === "answer-reply") msSendAnswer(id);
    else if (act === "toggle-review") msToggleReview(id, btn);
    else if (act === "ack-review") msAcknowledgeReview(id, btn);
    else if (act === "clear-reviews") msClearReviews((msDrive.view && Array.isArray(msDrive.view.reviews)) ? msDrive.view.reviews : [], btn);
    else if (act === "dismiss-waiting") msDismissMessage(id, "Dismissed");
    else if (act === "ack-answer") msAckAnswer(id); else if (act === "clear-answers") msClearAnswers();
  });
  app.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!t || !t.getAttribute || t.getAttribute("data-ms-reply") == null) return;
    const id = t.getAttribute("data-ms-reply") || "";
    msDrive.drafts[id] = t.value;
    if (String(t.value || "").trim()) { const err = document.getElementById("ms-reply-err-" + id); if (err) err.hidden = true; t.classList.remove("invalid"); }
  });
  const themeBtn = $("#ms-theme-btn"); if (themeBtn) themeBtn.addEventListener("click", () => msApplyTheme(msDrive.theme === "dark" ? "light" : "dark"));
  const panelsBtn = $("#ms-panels-btn"), backBtn = $("#mobile-drive-back");
  const setPanelView = (on) => {
    const open = !!on && msDrive.on;
    if (open) msRestoreInfo();
    document.body.classList.toggle("mobile-tabs-open", open);
    if (!open && msDrive.on) msMountInfo();
    if (open) {
      if (typeof refreshMobileShell === "function") refreshMobileShell();
      if (typeof renderMobileTabs === "function" && mobileShell.on) renderMobileTabs();
      const nav = $("#mobile-tabs"), first = nav && nav.querySelector ? nav.querySelector("[data-mobile-tab]") : null;
      if (first && first.focus) first.focus();
    } else if (panelsBtn && panelsBtn.focus) panelsBtn.focus();
  };
  if (panelsBtn) panelsBtn.addEventListener("click", () => setPanelView(true));
  if (backBtn) backBtn.addEventListener("click", () => setPanelView(false));
  const form = $("#ms-send-form");
  if (form) form.addEventListener("submit", msSubmitSend);
  const projectEl = $("#ms-project");
  if (projectEl) projectEl.addEventListener("change", () => { msDrive.sendProject = String(projectEl.value || ""); });
  const modal = $("#ms-modal");
  if (modal) modal.addEventListener("keydown", msModalKeydown);
  const backdrop = $("#ms-modal-backdrop"); if (backdrop) backdrop.addEventListener("click", () => msCloseModal(false));
  const cancel = $("#ms-modal-cancel"); if (cancel) cancel.addEventListener("click", () => msCloseModal(false));
  const confirm = $("#ms-modal-confirm"); if (confirm) confirm.addEventListener("click", () => msCloseModal(true));
  document.addEventListener("visibilitychange", () => { if (!document.hidden && msDrive.on) msRefresh(); });
}
function msApplyGate() {
  const mq = window.matchMedia(MS_MQ);
  const apply = () => {
    const on = !!mq.matches; msDrive.on = on;
    document.body.classList.toggle("mobile-drive", on);
    if (!on) document.body.classList.remove("mobile-tabs-open");
    const app = $("#mapp"); if (app) app.hidden = !on;
    if (on) { msMountInfo(); msRefresh(); } else msRestoreInfo();
  };
  if (mq.addEventListener) mq.addEventListener("change", apply); else if (mq.addListener) mq.addListener(apply);
  apply();
}
function initMobileDrive() {
  const app = $("#mapp");
  if (!app) return;
  msApplyTheme(msReadTheme()); msSyncPriority(); msBindEvents(); msApplyGate();
  setInterval(() => { if (msDrive.on) msRefresh(); }, MS_POLL_MS);
}
initMobileDrive();
