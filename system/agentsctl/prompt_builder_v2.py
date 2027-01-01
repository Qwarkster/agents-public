"""Prompt builder v2: pure named-block composition with explicit budgets.

Track 3 phase 3 rebuilds the prompt composer behind a default-off router flag
(``AGENTS_PROMPT_BUILDER_V2``). The legacy builder in
:mod:`agentsctl.prompts` stays the default and its composition is untouched;
this module is the pure candidate it can route to.

The prompt is composed from named blocks in contract section 5 order:

* ``static_run_context`` - the static ``# Run context`` prefix before
  :data:`agentsctl.prompt_blocks.CACHE_BREAKPOINT`
* ``volatile_run`` - the volatile ``# Run`` block
* ``inbox_message`` - the ``# Inbox message`` block
* ``preflight_context`` - bounded local dispatch context and CLI recipe
  cheat-sheet (no network call)
* ``memory`` - the ``# Memory`` block (durable facts + open loops)
* ``output_path`` - the ``# Output path`` block
* ``message_tail`` - the ``message.start`` hook tail and captured human answers

Every block has an explicit byte budget in :data:`DEFAULT_BUDGETS`. An
over-budget block is truncated deterministically at a UTF-8 boundary and the
block name is reported in :class:`PromptResult`; the shipped budgets sit above
every block measured on ``runtime/corpus/prompt.jsonl`` (see
``docs/behaviour-contract.md`` section 5), so the default prompt stays
byte-identical. The composer performs no I/O, touches no event store or
transcript, and never reads or writes configuration.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .prompt_blocks import CACHE_BREAKPOINT, OUTPUT_PATH_FINISH_NOTE

BLOCK_STATIC_RUN_CONTEXT = "static_run_context"
BLOCK_VOLATILE_RUN = "volatile_run"
BLOCK_INBOX_MESSAGE = "inbox_message"
BLOCK_PREFLIGHT_CONTEXT = "preflight_context"
BLOCK_MEMORY = "memory"
BLOCK_OUTPUT_PATH = "output_path"
BLOCK_MESSAGE_TAIL = "message_tail"
BLOCK_NAMES = (
    BLOCK_STATIC_RUN_CONTEXT,
    BLOCK_VOLATILE_RUN,
    BLOCK_INBOX_MESSAGE,
    BLOCK_PREFLIGHT_CONTEXT,
    BLOCK_MEMORY,
    BLOCK_OUTPUT_PATH,
    BLOCK_MESSAGE_TAIL,
)

# Deliberate per-block byte budgets, measured on runtime/corpus/prompt.jsonl
# (2026-12-23, 1,903 composed cases): static <= 9,246 B, volatile Run <= 5,291 B,
# inbox <= 16,161 B, memory <= 153 B (replay home), output <= 351 B. Real runs
# also carry memory values/index (4,000/600 chars), open loops (2,000 chars) and
# human answers / message.start tail, so the memory and tail caps are higher.
# The preflight block is a fixed small dispatch snapshot + 10-line CLI
# cheat-sheet capped by prompt.preflight_bytes (default 1,200 B).
DEFAULT_BUDGETS: dict[str, int] = {
    BLOCK_STATIC_RUN_CONTEXT: 16_384,
    BLOCK_VOLATILE_RUN: 8_192,
    BLOCK_INBOX_MESSAGE: 24_576,
    BLOCK_PREFLIGHT_CONTEXT: 1_200,
    BLOCK_MEMORY: 16_384,
    BLOCK_OUTPUT_PATH: 1_024,
    BLOCK_MESSAGE_TAIL: 8_192,
}

TRUNCATION_MARKER = "\n… (truncated)"

# One compact line in the 1200-byte preflight block; the full wording lives in
# agents/*/AGENTS.md, shared skills, docs/cli-ref.md and the output contract.
PREFLIGHT_NOTES_LINE = (
    "- /tmp private per call: $TMPDIR/runtime/tmp or agents/<agent>/artifacts/;"
    " --body-file separately; no --force/+ push (merge origin/main);"
    " finish first; reviewer push denied (gh api)."
)


@dataclass(frozen=True)
class PromptBlocks:
    """The named blocks the prompt is composed from, before budgeting."""

    static_run_context: str = ""
    volatile_run: str = ""
    inbox_message: str = ""
    preflight_context: str = ""
    memory: str = ""
    output_path: str = ""
    message_tail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            BLOCK_STATIC_RUN_CONTEXT: self.static_run_context,
            BLOCK_VOLATILE_RUN: self.volatile_run,
            BLOCK_INBOX_MESSAGE: self.inbox_message,
            BLOCK_PREFLIGHT_CONTEXT: self.preflight_context,
            BLOCK_MEMORY: self.memory,
            BLOCK_OUTPUT_PATH: self.output_path,
            BLOCK_MESSAGE_TAIL: self.message_tail,
        }


@dataclass(frozen=True)
class Budgets:
    """Explicit byte budgets for each named prompt block."""

    static_run_context: int = DEFAULT_BUDGETS[BLOCK_STATIC_RUN_CONTEXT]
    volatile_run: int = DEFAULT_BUDGETS[BLOCK_VOLATILE_RUN]
    inbox_message: int = DEFAULT_BUDGETS[BLOCK_INBOX_MESSAGE]
    preflight_context: int = DEFAULT_BUDGETS[BLOCK_PREFLIGHT_CONTEXT]
    memory: int = DEFAULT_BUDGETS[BLOCK_MEMORY]
    output_path: int = DEFAULT_BUDGETS[BLOCK_OUTPUT_PATH]
    message_tail: int = DEFAULT_BUDGETS[BLOCK_MESSAGE_TAIL]

    def as_dict(self) -> dict[str, int]:
        return {
            BLOCK_STATIC_RUN_CONTEXT: self.static_run_context,
            BLOCK_VOLATILE_RUN: self.volatile_run,
            BLOCK_INBOX_MESSAGE: self.inbox_message,
            BLOCK_PREFLIGHT_CONTEXT: self.preflight_context,
            BLOCK_MEMORY: self.memory,
            BLOCK_OUTPUT_PATH: self.output_path,
            BLOCK_MESSAGE_TAIL: self.message_tail,
        }


@dataclass(frozen=True)
class PromptResult:
    """Composed prompt plus per-block accounting for shadow comparisons."""

    text: str
    blocks: dict[str, str] = field(default_factory=dict)
    budgets: dict[str, int] = field(default_factory=dict)
    truncated: tuple[str, ...] = ()


def _truncate_bytes(text: str, limit: int) -> tuple[str, bool]:
    """Return ``(text, truncated)`` with UTF-8 bytes <= ``limit``."""
    data = text.encode("utf-8")
    if limit <= 0:
        return "", bool(data)
    if len(data) <= limit:
        return text, False
    marker = TRUNCATION_MARKER.encode("utf-8")
    if limit <= len(marker):
        return data[:limit].decode("utf-8", errors="ignore"), True
    head = data[: limit - len(marker)].decode("utf-8", errors="ignore").rstrip()
    return head + TRUNCATION_MARKER, True


def render_volatile_run(
    *,
    project_block: str,
    cwd,
    worktree,
    profile_dir,
    home,
    extra_block: str,
    location_block: str,
    agent_name: str,
    message_id: str,
    root_id: str,
    reply_to: str | None,
    repo_work_block: str,
    policy_block: str,
    limits_block: str,
    task_budget_block: str,
    notes_block: str,
    repo_map_block: str,
    skills_block: str,
    triggered_block: str,
) -> str:
    """Render the volatile ``# Run`` block (contract section 5 order)."""
    worktree_path = worktree.path if worktree is not None else "(none)"
    branch = worktree.branch if worktree is not None else "(none)"
    return (
        "\n# Run\n\n"
        f"- project: {project_block}\n"
        f"- working directory: {cwd}\n"
        f"- git worktree: {worktree_path}\n"
        f"- branch: {branch}\n"
        f"- your workspace: {profile_dir}\n"
        f"- org root: {home}\n"
        f"- extra sandbox dirs: {extra_block}{location_block}\n"
        "- sandbox rule: if the request names a location you cannot see, run\n"
        f"  `./agentsctl workspace add <path> --agent {agent_name} --message-id {message_id}`,\n"
        "  confirm with `./agentsctl workspace list`, report the grant (\"effective next run\"), and\n"
        "  continue the task in this run. A missing path is a grant question first, an absence\n"
        "  question second. Never use sudo or copy files to dodge the sandbox.\n"
        f"- message id: {message_id}\n"
        f"- thread (root_id): {root_id}\n"
        f"- reply_to: {reply_to or '(none)'}\n"
        f"{repo_work_block}{policy_block}{limits_block}{task_budget_block}"
        f"{notes_block}{repo_map_block}{skills_block}{triggered_block}\n"
    )


def render_inbox_message(
    *,
    sender,
    message_type,
    priority,
    subject_display,
    refs_block: str,
    body_markup: str,
    inputs_block: str,
    artifact_block: str,
    handoff_block: str,
    history_block: str,
    referenced_block: str = "",
) -> str:
    """Render the ``# Inbox message`` block."""
    return (
        "# Inbox message\n\n"
        f"- from: {sender}\n"
        f"- type: {message_type}\n"
        f"- priority: {priority}\n"
        f"- subject: {subject_display}{refs_block}{referenced_block}\n\n"
        f"{body_markup}\n"
        f"{inputs_block}{artifact_block}\n"
        f"{handoff_block}{history_block}\n"
    )


def render_preflight_context(
    *,
    project_slug: str | None = None,
    checkout_path: str | None = None,
    worktree_path: str | None = None,
    queue_counts: dict[str, int] | None = None,
    pr_summary: dict | None = None,
    cheat_sheet: tuple[str, ...] | list[str] = (),
    cap: int | None = None,
) -> str:
    """Render the bounded ``# Preflight context`` block.

    Every input is gathered locally before this pure renderer runs: the
    project checkout and run worktree paths, queue state counts, the cached
    open-PR snapshot for the message's project and the CLI recipe cheat-sheet
    read from ``tool_recipes.json``. Missing inputs are omitted rather than
    guessed. The block is truncated deterministically at a UTF-8 boundary to
    ``cap`` bytes (default :data:`DEFAULT_BUDGETS[BLOCK_PREFLIGHT_CONTEXT]`).
    """
    limit = DEFAULT_BUDGETS[BLOCK_PREFLIGHT_CONTEXT] if cap is None else int(cap)
    if limit <= 0:
        return ""
    lines: list[str] = []
    if checkout_path:
        lines.append(f"- checkout: {checkout_path}")
    if worktree_path:
        lines.append(f"- worktree: {worktree_path}")
    if queue_counts is not None:
        parts = [
            f"{state}={int(queue_counts.get(state, 0) or 0)}"
            for state in ("needs_input", "dead", "queued")
        ]
        lines.append("- queue: " + " ".join(parts))
    if isinstance(pr_summary, dict) and "open" in pr_summary:
        open_n = int(pr_summary.get("open") or 0)
        ready_n = int(pr_summary.get("ready") or 0)
        label = project_slug or str(pr_summary.get("project") or "project")
        cached_at = str(pr_summary.get("fetched_at") or "")[:20]
        suffix = f" (cached {cached_at})" if cached_at else ""
        lines.append(f"- open PRs ({label}): {open_n} open, {ready_n} ready{suffix}")
    commands = [str(cmd).strip() for cmd in cheat_sheet if str(cmd).strip()]
    if commands:
        lines.append(
            "- CLI recipes (`./agentsctl tools index`; flags `docs/cli-ref.md`):"
        )
        lines.extend(f"  {command}" for command in commands[:10])
    lines.append(PREFLIGHT_NOTES_LINE)
    if not lines:
        return ""
    body = "# Preflight context\n\n" + "\n".join(lines) + "\n\n"
    if len(body.encode("utf-8")) <= limit:
        return body
    truncated = _truncate_bytes(body.rstrip("\n"), limit)[0]
    if len((truncated + "\n").encode("utf-8")) <= limit:
        truncated += "\n"
    return truncated


def render_memory(*, memory_block: str, profile_dir, state: str) -> str:
    """Render the ``# Memory`` block (durable facts + open loops)."""
    return (
        "# Memory\n\n"
        "## Relevant durable facts (selected agent + shared memory)\n"
        f"{memory_block}\n\n"
        f"## Your open loops ({profile_dir / 'memory' / 'state.json'})\n"
        f"{state or '(none)'}\n\n"
    )


def render_output_path(*, result_path) -> str:
    """Render the ``# Output path`` block."""
    return (
        "# Output path\n\n"
        "Write exactly one JSON object to this path:\n\n"
        f"    {result_path}\n\n"
        "`result.json` already exists as this run's checkpoint: use `./agentsctl finish` first —\n"
        "it merge-writes the checkpoint safely. Manual `edit` is the fallback (it can race with\n"
        "supervisor checkpoint refreshes and fail with \"No match found\"); use `edit`, not `create` -\n"
        "`create` fails on an existing file.\n"
        f"{OUTPUT_PATH_FINISH_NOTE}\n"
    )


def compose(
    blocks: PromptBlocks,
    budgets: Budgets | dict[str, int] | None = None,
) -> PromptResult:
    """Compose the prompt from named blocks, applying explicit byte budgets.

    The join is the legacy order and separator: the static prefix, then
    :data:`CACHE_BREAKPOINT`, then the volatile blocks and tail. Pure: no I/O.
    """
    if budgets is None:
        limits = Budgets().as_dict()
    elif isinstance(budgets, Budgets):
        limits = budgets.as_dict()
    else:
        limits = Budgets(**{name: int(budgets.get(name, default)) for name, default in DEFAULT_BUDGETS.items()}).as_dict()

    rendered: dict[str, str] = {}
    truncated: list[str] = []
    for name, text in blocks.as_dict().items():
        rendered[name], was_truncated = _truncate_bytes(text, limits[name])
        if was_truncated:
            truncated.append(name)

    text = (
        rendered[BLOCK_STATIC_RUN_CONTEXT]
        + "\n"
        + CACHE_BREAKPOINT
        + "\n"
        + rendered[BLOCK_VOLATILE_RUN]
        + rendered[BLOCK_INBOX_MESSAGE]
        + rendered[BLOCK_PREFLIGHT_CONTEXT]
        + rendered[BLOCK_MEMORY]
        + rendered[BLOCK_OUTPUT_PATH]
        + rendered[BLOCK_MESSAGE_TAIL]
    )
    return PromptResult(
        text=text,
        blocks=rendered,
        budgets=dict(limits),
        truncated=tuple(truncated),
    )
