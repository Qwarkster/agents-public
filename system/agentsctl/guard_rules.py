"""Rule engine for the ``tool.pre`` guard (Track 3 guard engine v2).

A small, table-driven rule engine for the guard: each rule in
:data:`RULES` is a named check with a stable rule id, the ``org.json``
``tool_guards`` config key that controls it, its matcher, its denial reason
and the ``docs/behaviour-contract.md`` sec 3 citation it encodes.
:data:`MECHANISMS` names the contract mechanisms that are not deny rules:
read routing and one-shot approval are pure lookup/matching here, while hook
lifecycle and settle-parent belong to their own hooks and stay out of this
module.

:func:`evaluate` is side-effect-free: given a tool call plus rules/config it
returns the same decision object the current guard
``system/hooks/guard-tool.py`` returns (``None`` to allow, or
``{"deny": true/false, "rule": ..., "reason": ...}``) with the same config
from ``tool_guards`` in ``system/config/org.json`` and the same defaults.
It never writes files, records events, writes pending approvals or consumes
an approval token; the host guard keeps those side effects.

This engine is wired only behind the default-off router flag
``AGENTS_GUARD_ENGINE_V2`` (``off`` by default, ``shadow`` for a host-day
comparison, ``on`` to route). The differential harness
(``system/tests/test_guard_differential.py``) compares it with the current
guard on the recorded corpus ``runtime/corpus/guard.jsonl``.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

DEFAULTS = {
    "deny_git_in_org_root": ["commit", "checkout", "switch"],
    "deny_force_push": True,
    "deny_pr_merge_non_lead": True,
    "deny_pr_self_review": True,
    "deny_outbound_secrets": True,
    "deny_copilot_env_write": True,
    "deny_create_existing_path": True,
    "deny_kill_non_numeric_pid": True,
    "deny_bash_read": True,
    "deny_send_operator": True,
    "deny_guard_approve": True,
    "deny_shadowed_program": False,
    "lead_agents": ["main", "pm"],
}

PR_SELF_REVIEW_REASON = (
    "PRs are authored by the same GitHub account as the reviewer, so"
    " --approve/--request-changes is rejected (HTTP 422). Re-run as: gh pr review"
    " <n> --comment --body-file <file> with a first line 'Verdict: approve <sha>'"
    " or 'Verdict: request changes <sha>'; agentsctl pr status parses that marker."
    " This denial is expected, not a blocker - continue with --comment."
)

# Stable rule ids. They are emitted on every denial and grouped by metrics.
RULE_GIT_IN_ORG_ROOT = "deny_git_in_org_root"
RULE_FORCE_PUSH = "deny_force_push"
RULE_PR_MERGE = "deny_pr_merge_non_lead"
RULE_PR_SELF_REVIEW = "deny_pr_self_review"
RULE_OUTBOUND_SECRETS = "deny_outbound_secrets"
RULE_COPILOT_ENV = "deny_copilot_env_write"
RULE_CREATE_EXISTING_PATH = "deny_create_existing_path"
RULE_CREATE_RESULT_CHECKPOINT = "deny_create_result_checkpoint"
RULE_KILL_NON_NUMERIC_PID = "deny_kill_non_numeric_pid"
RULE_BASH_READ = "deny_bash_read"
RULE_SEND_OPERATOR = "deny_send_operator"
SEND_OPERATOR_REASON = (
    "deny_send_operator: agentsctl send --operator / --from human is"
    " human-only: the operator marker certifies a human answer and closes a"
    " question gate, so an agent shell may not set it. Send as --from <agent>,"
    " or ask the human to answer from the panel"
)
RULE_GUARD_APPROVE = "deny_guard_approve"
GUARD_APPROVE_REASON = (
    "deny_guard_approve: agentsctl guard approve --operator is human-only:"
    " the operator marker on one-shot approval is human-only, so an agent"
    " shell may not approve its own blocked call; ask the human at the"
    " keyboard to run guard approve"
)
FORCE_PUSH_REASON = (
    "force-push is forbidden: it can rewrite a shared branch; any --force,"
    " --force-with-lease, -f or a leading '+' force refspec such as"
    " +HEAD:refs/heads/x is denied. Use a merge commit instead:"
    " `git merge origin/main` into your branch and push without force"
    " (shared memory key org.force-push-forbidden-use-merge-commit)"
)
RULE_BASH_READ_REASON = "deny_bash_read"
RULE_GUARD_ROUTED = "guard_routed"
RULE_GUARD_APPROVED = "guard_approved"
RULE_SHADOWED_PROGRAM = "deny_shadowed_program"
ROUTE_CAPPED = "capped"
RULE_HINTS = "hints"
APPROVALS_DIRNAME = "approvals"
DEFAULT_TRUSTED_PROGRAM_DIRS = (
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
    "/usr/local/bin",
)
SHADOWED_PROGRAM_MODES = {"off": "", "false": "", "warning": "warning",
                          "warn": "warning", "audit": "warning",
                          "enforce": "enforce", "true": "enforce",
                          "deny": "enforce"}
BARE_PROGRAM = re.compile(r"^[A-Za-z0-9_+.-]+$")
ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHELL_BUILTINS = frozenset(
    {
        ":", ".", "[", "alias", "bg", "bind", "break", "builtin", "case",
        "cd", "command", "compgen", "complete", "continue", "declare",
        "dirs", "disown", "do", "done", "echo", "elif", "else", "enable",
        "esac", "eval", "exec", "exit", "export", "false", "fc", "fg", "fi",
        "for", "function", "getopts", "hash", "help", "history", "if", "in",
        "jobs", "kill", "let", "local", "logout", "popd", "printf", "pushd",
        "pwd", "read", "readonly", "return", "select", "set", "shift",
        "shopt", "source", "suspend", "test", "then", "time", "times",
        "trap", "true", "type", "typeset", "ulimit", "umask", "unalias",
        "unset", "until", "wait", "while", "!",
    }
)
SHELL_PREFIX_WORDS = frozenset({"then", "elif", "else", "do", "while",
                               "until", "!", "if", "time", "nohup"})
SHELL_WRAPPERS = frozenset({"command", "builtin", "exec", "env"})

# SI-172: bash file-read verbs that run unbounded. Denied at tool.pre with a
# one-line view/grep hint unless the escape is configured; a capped wrapper or
# the SI-171 per-verb cap is the in-process alternative.
READ_VERBS = frozenset(
    {"sed", "grep", "egrep", "fgrep", "rg", "ripgrep", "ag", "ack", "cat",
     "head", "tail", "nl"}
)
BASH_TOOLS = frozenset({"shell", "bash", "run"})
ALLOW_BASH_READ_ENV = "AGENTS_ALLOW_BASH_READ"
# Override the SI-171 cap size the hint names, so the hint is accurate.
DEFAULT_READ_CAP_BYTES = 4_000

# Tools whose contract is "make a new file". ``edit``/``write``/``apply_patch``
# are deliberately absent: they are the correct verb for an existing path.
CREATE_TOOL_NAMES = frozenset({"create", "create_file"})
PATH_ARGUMENT_KEYS = ("file_path", "filePath", "path", "target_file", "filename", "file")

# Shell separators, longest forms first. ``&`` and ``\n`` are boundaries too: a
# background job and the next line are separate commands, exactly like ``;``.
SEPARATOR_RUNS = ("&&", "||", ";", "|", "&", "\n")
PULL_MERGE_PATH = re.compile(r"/pulls/[0-9]+/merge(?:$|[?#])")
MERGE_MUTATION = re.compile(r"\bmergePullRequest\b")
GH_API_FIELD_OPTS = {"-f", "-F", "--field", "--raw-field"}
# ``--input`` takes a file (or ``-`` for stdin) holding the whole request body,
# e.g. the GraphQL payload, so it must be read like any other field value.
GH_API_INPUT_OPTS = {"--input"}
# Shell expansions a ``gh api graphql`` body may hide behind: command and
# parameter substitution, backtick quoting, and a bare ``$NAME``
# (``Q=...; gh api graphql -f query=$Q``). shlex keeps them literal, so a
# non-lead segment carrying one is denied: the merge text only exists after the
# shell expands it.
SHELL_EXPANSION = re.compile(r"\$\(|\$\{|\$[A-Za-z_@*!#?0-9]|`")

# High-confidence secret shapes. Only the class name is ever reported; the
# matched text stays inside this process so a denial cannot echo the secret.
SECRET_SHAPES: tuple[tuple[str, re.Pattern], ...] = (
    ("github token shape", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("github fine-grained token shape", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("openai api key shape", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}")),
    ("aws access key shape", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
)
# ``NAME=value`` with an upper-case PASS-family env name (``DB_PASS=``,
# ``AGENTS_SMTP_PASSWORD=``). Only ``=`` counts: prose like "PASS: 200" is not an
# assignment. Values that read as documentation (placeholders, code, paths) are
# skipped by ``_secretish_value`` so the rule stays high-confidence.
#
# The lookbehind anchors a name to the start of a whitespace-delimited token.
# Without it the engine retried the name class at every offset of a long
# ``[A-Za-z0-9_.-]`` run, which made the scan quadratic: a 30k ``x`` run with a
# hidden ``DB_PASS=`` at the end blew the 5s hook timeout, and a timed-out hook
# reads as ALLOW. The anchor makes every failed attempt O(1), so the scan is
# linear and a hidden assignment is found in milliseconds.
PASSWORD_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])"
    r"(?P<name>[A-Za-z0-9_.-]*(?:pass(?:word|wd)?))"
    r"=(?P<value>[^\s'\",;)]{4,})"
)
PLACEHOLDER_WORDS = frozenset(
    {
        "password",
        "passwd",
        "changeme",
        "change",
        "replace",
        "example",
        "your",
        "placeholder",
        "redacted",
        "dummy",
        "sample",
        "fake",
        "secret",
        "todo",
        "tbd",
    }
)
GIT_VALUE_OPTS = {
    "-c",
    "--namespace",
    "--super-prefix",
    "--config-env",
}
GIT_PATH_OPTS = {"-C", "--git-dir", "--work-tree"}
GH_VALUE_OPTS = {"-R", "--repo", "--hostname"}
SEQUENTIAL_SEPARATORS = {"&&", "||", ";", "\n"}
BODY_FLAGS = {"--body", "-b"}
BODY_FILE_FLAGS = {"--body-file", "-F"}
# ``gh pr create`` shorthands. pflag parses a cluster left to right and a
# value-taking shorthand consumes the rest of the token as its value, so
# ``-fHfeature`` is ``-f`` then ``-H feature``. ``-d``/``-f``/``-w`` are
# booleans; every other shorthand takes a value.
GH_PR_VALUE_SHORTS = {"a", "B", "b", "F", "H", "l", "m", "p", "r", "T", "t"}
# pflag's ``strconv.ParseBool`` false spellings, lowercased.
FALSE_VALUES = {"false", "0", "f", "no", "off"}
# Whole budget for the ``--fill`` commit scan, across every git call it makes.
# The hook itself times out at 5s and a timed-out hook reads as allow.
FILL_SCAN_SECONDS = 3.0
PR_FILL_FLAGS = {"--fill", "--fill-first", "--fill-verbose", "-f"}
# Bodies above this many bytes are refused rather than truncated: a partial
# scan would let a secret past the cut reach the outbound text.
MAX_BODY_BYTES = 1_000_000
COPILOT_ENV = "copilot.env"
# A redirect whose target is the env file: ``> copilot.env``, ``2>>copilot.env``,
# ``>& copilot.env``, ``1>&copilot.env``, ``>|copilot.env``.
# The trailing boundary keeps ``copilot.env.example`` and ``copilot.env.md`` out.
_COPILOT_ENV_REDIRECT = re.compile(
    r">(?:>|[&|])?\s*[\"']?[^\s\"';|&]*copilot\.env(?![\w.-])"
)
# Writers that rewrite every file argument.
_ALL_ARG_WRITERS = frozenset({"tee", "touch", "truncate", "rm"})
# Writers that only rewrite in place, with ``-i``/``--in-place``.
_IN_PLACE_WRITERS = frozenset({"sed", "perl"})
KILL_NAME = "kill"
KILL_VALUE_OPTS = {"-s", "--signal", "-n"}
KILL_REDIRECT_OPS = {
    "<", ">", ">>", "<<", "2>", "2>>", "1>", "1>>", "&>", "&>>", ">|", "2>|",
}

def _config_path() -> Path:
    configured = (os.environ.get("AGENTS_ORG_CONFIG") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"


def _text_segments(text: str):
    """Yield ``(chunk, separator_before)`` pairs over the raw command text.

    Segmentation is quoting-aware: a separator inside a quoted string is part of
    that argument, so ``git commit -m "fix a & b" -a`` is one command and
    ``git push origin "a&b" --force`` keeps its ``--force`` in the same segment.
    A backslash-escaped separator is literal too.
    """
    start = 0
    separator: str | None = None
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
            elif char == quote:
                quote = ""
                index += 1
            else:
                index += 1
            continue
        if char in "\"'":
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        found = next(
            (run for run in SEPARATOR_RUNS if text.startswith(run, index)), None
        )
        if found is None:
            index += 1
            continue
        yield text[start:index], separator
        separator = found
        index += len(found)
        start = index
    yield text[start:], separator

# ``gh pr merge`` is not the only merge route. The REST endpoint and the GraphQL
# mutation merge a PR just as well, so they carry the same rule.
PULL_MERGE_PATH = re.compile(r"/pulls/[0-9]+/merge(?:$|[?#])")
MERGE_MUTATION = re.compile(r"\bmergePullRequest\b")
GH_API_FIELD_OPTS = {"-f", "-F", "--field", "--raw-field"}
# ``--input`` takes a file (or ``-`` for stdin) holding the whole request body,
# e.g. the GraphQL payload, so it must be read like any other field value.
GH_API_INPUT_OPTS = {"--input"}
# Shell expansions a ``gh api graphql`` body may hide behind: command and
# parameter substitution, backtick quoting, and a bare ``$NAME``
# (``Q=...; gh api graphql -f query=$Q``). shlex keeps them literal, so a
# non-lead segment carrying one is denied: the merge text only exists after the
# shell expands it.
SHELL_EXPANSION = re.compile(r"\$\(|\$\{|\$[A-Za-z_@*!#?0-9]|`")

# High-confidence secret shapes. Only the class name is ever reported; the
# matched text stays inside this process so a denial cannot echo the secret.
SECRET_SHAPES: tuple[tuple[str, re.Pattern], ...] = (
    ("github token shape", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("github fine-grained token shape", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("openai api key shape", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}")),
    ("aws access key shape", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
)
# ``NAME=value`` with an upper-case PASS-family env name (``DB_PASS=``,
# ``AGENTS_SMTP_PASSWORD=``). Only ``=`` counts: prose like "PASS: 200" is not an
# assignment. Values that read as documentation (placeholders, code, paths) are
# skipped by ``_secretish_value`` so the rule stays high-confidence.
#
# The lookbehind anchors a name to the start of a whitespace-delimited token.
# Without it the engine retried the name class at every offset of a long
# ``[A-Za-z0-9_.-]`` run, which made the scan quadratic: a 30k ``x`` run with a
# hidden ``DB_PASS=`` at the end blew the 5s hook timeout, and a timed-out hook
# reads as ALLOW. The anchor makes every failed attempt O(1), so the scan is
# linear and a hidden assignment is found in milliseconds.
PASSWORD_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])"
    r"(?P<name>[A-Za-z0-9_.-]*(?:pass(?:word|wd)?))"
    r"=(?P<value>[^\s'\",;)]{4,})"
)
PLACEHOLDER_WORDS = frozenset(
    {
        "password",
        "passwd",
        "changeme",
        "change",
        "replace",
        "example",
        "your",
        "placeholder",
        "redacted",
        "dummy",
        "sample",
        "fake",
        "secret",
        "todo",
        "tbd",
    }
)


def _secretish_value(value: str) -> bool:
    """True when ``value`` looks like a real password, not documentation of one."""
    text = value.strip().strip("'\"").lower()
    if len(text) < 6 or text[0] in "$<{%*-./":
        return False
    if "." in text or "/" in text:
        return False
    # Whole-token match, not substring: ``secretHunter2`` is a real password,
    # while ``replace-with-app-password`` is documentation.
    tokens = re.findall(r"[a-z0-9]+", text)
    return not any(token in PLACEHOLDER_WORDS for token in tokens)


def _secret_class(text: str) -> str:
    """Name of the first high-confidence secret shape in ``text``, or ""."""
    if not text:
        return ""
    for klass, pattern in SECRET_SHAPES:
        if pattern.search(text):
            return klass
    for match in PASSWORD_ASSIGNMENT.finditer(text):
        if not any(char.isupper() for char in match.group("name")):
            continue
        if _secretish_value(match.group("value")):
            return "password assignment shape"
    return ""


def _apply_expansion_profile(rules: dict, env: dict | None = None) -> dict:
    """Apply the opt-in shadow expansion profile caps; baseline on any error.

    Mirrors ``system/hooks/guard-tool.py`` ``_load_rules`` so both guards
    build identical effective rules when ``AGENTS_EXPANSION_PROFILE`` is set.
    """
    try:
        from . import expansion_profile

        return expansion_profile.effective_tool_guards(rules, env)
    except Exception:
        return rules


def rules_from_config(config: dict | None, env: dict | None = None) -> dict:
    """Pure build of the tool-guard rules from a parsed org.json object.

    Missing or malformed values fall back to :data:`DEFAULTS`, exactly like
    the guard's file reader; this function never touches the filesystem. The
    named shadow expansion profile is applied like the host guard so the v2
    engine and ``guard-tool.py`` decide on the same effective caps.
    """
    rules = dict(DEFAULTS)
    data = config if isinstance(config, dict) else {}
    raw = data.get("tool_guards")
    if isinstance(raw, dict):
        if isinstance(raw.get("deny_git_in_org_root"), list):
            rules["deny_git_in_org_root"] = [
                str(item) for item in raw["deny_git_in_org_root"] if isinstance(item, str)
            ]
        for key in (
            "deny_force_push",
            "deny_pr_merge_non_lead",
            "deny_pr_self_review",
            "deny_outbound_secrets",
            "deny_copilot_env_write",
            "deny_create_existing_path",
            "deny_kill_non_numeric_pid",
            "deny_bash_read",
            "deny_send_operator",
            "deny_guard_approve",
        ):
            if isinstance(raw.get(key), bool):
                rules[key] = raw[key]
        if isinstance(raw.get("allow_bash_read"), bool):
            rules["allow_bash_read"] = raw["allow_bash_read"]
        if isinstance(raw.get("bash_read_verbs"), list):
            rules["bash_read_verbs"] = [
                str(item).strip()
                for item in raw["bash_read_verbs"]
                if isinstance(item, str) and item.strip()
            ]
        if isinstance(raw.get("read_cap_bytes"), int) and not isinstance(
            raw.get("read_cap_bytes"), bool
        ):
            rules["read_cap_bytes"] = max(0, raw["read_cap_bytes"])
        if isinstance(raw.get(RULE_BASH_READ), bool):
            rules[RULE_BASH_READ] = raw[RULE_BASH_READ]
        shadow_mode = raw.get(RULE_SHADOWED_PROGRAM)
        if isinstance(shadow_mode, bool):
            rules[RULE_SHADOWED_PROGRAM] = shadow_mode
        elif isinstance(shadow_mode, str):
            rules[RULE_SHADOWED_PROGRAM] = (
                SHADOWED_PROGRAM_MODES.get(shadow_mode.strip().lower(), False)
                or False
            )
        if isinstance(raw.get("trusted_program_dirs"), list):
            rules["trusted_program_dirs"] = [
                str(item).strip()
                for item in raw["trusted_program_dirs"]
                if isinstance(item, str) and item.strip()
            ]
        if "witnessed_programs" in raw:
            rules["witnessed_programs"] = _parse_witnessed_programs(
                raw.get("witnessed_programs")
            )
        if isinstance(raw.get("lead_agents"), list):
            rules["lead_agents"] = [
                str(item).strip()
                for item in raw["lead_agents"]
                if isinstance(item, str) and item.strip()
            ]
        if isinstance(raw.get("org_root"), str) and raw["org_root"].strip():
            rules["org_root"] = raw["org_root"].strip()
        if isinstance(raw.get(RULE_HINTS), dict):
            rules[RULE_HINTS] = {
                str(key): value
                for key, value in raw[RULE_HINTS].items()
                if isinstance(value, str) and value.strip()
            }
    limits = data.get("limits")
    if isinstance(limits, dict):
        verb_caps = limits.get("context_max_bytes_by_verb")
        if isinstance(verb_caps, dict):
            caps = {}
            for key, value in verb_caps.items():
                if (
                    isinstance(key, str)
                    and key.strip()
                    and isinstance(value, int)
                    and not isinstance(value, bool)
                ):
                    caps[key.strip()] = max(0, value)
            rules["verb_caps"] = caps
    return _apply_expansion_profile(rules, env)


def _load_rules() -> dict:
    """Read org.json once and build the rules through :func:`rules_from_config`."""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _apply_expansion_profile(dict(DEFAULTS))
    return rules_from_config(data)


def _hint(rules: dict, rule: str) -> str:
    """One line of guidance configured for ``rule``, or "" when unset."""
    hints = rules.get(RULE_HINTS)
    if not isinstance(hints, dict):
        return ""
    value = hints.get(rule)
    return " ".join(value.split()) if isinstance(value, str) else ""


def _denial(rules: dict, rule: str, reason: str, hint: str = "") -> dict:
    """The denial object for ``rule``; a configured hint is appended as one line."""
    hint = _hint(rules, rule) or hint
    return {
        "deny": True,
        "rule": rule,
        "reason": f"{reason} (hint: {hint})" if hint else reason,
    }


def _org_root(rules: dict) -> str:
    for candidate in (
        (os.environ.get("AGENTS_ORG_ROOT") or "").strip(),
        str(rules.get("org_root") or "").strip(),
        os.getcwd(),
    ):
        if candidate:
            return os.path.normpath(os.path.abspath(os.path.expanduser(candidate)))
    return ""


def _command_text(event: dict) -> str:
    arguments = event.get("arguments")
    if isinstance(arguments, str):
        return arguments
    if isinstance(arguments, dict):
        command = arguments.get("command")
        if command is None:
            command = arguments.get("cmd")
        if isinstance(command, str) and command.strip():
            return command
        return ""
    return ""


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=False)
    except ValueError:
        return segment.split()


def _same_dir(path: str, root: str) -> bool:
    """True when ``path`` is the org root or a directory inside that same checkout.

    A path deeper than ``root`` counts too (``cd system && git commit`` still
    commits to the shared checkout), unless a ``.git`` marker is found between it
    and the root: then it is a private worktree or a nested clone, which agents
    may commit in. ``realpath`` so a symlinked org root is still recognised.
    """
    if not path or not root:
        return False
    target = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    real_root = os.path.realpath(root)
    if target == real_root:
        return True
    if not target.startswith(real_root + os.sep):
        return False
    current = target
    while current != real_root and current.startswith(real_root + os.sep):
        if os.path.exists(os.path.join(current, ".git")):
            return False
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return True


def _shadowed_program_mode(rules: dict) -> str:
    """The SI-248 mode: "", "warning" (audit only) or "enforce"."""
    raw = rules.get(RULE_SHADOWED_PROGRAM, False)
    if isinstance(raw, bool):
        return "enforce" if raw else ""
    return SHADOWED_PROGRAM_MODES.get(str(raw or "").strip().lower(), "")


def _sha256_pin(value) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    if len(text) == 64 and all(ch in "0123456789abcdef" for ch in text):
        return text
    return ""


def _pin_path(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return os.path.realpath(os.path.abspath(os.path.expanduser(text)))


def _parse_witnessed_programs(raw) -> dict:
    """Normalize ``tool_guards.witnessed_programs`` into pinned file identities.

    Accepts ``{path: sha256}``, ``{sha256: path}``, ``{"path": ..., "sha256": ...}``
    or a list of those, plus a bare sha256 pin that matches any resolved file.
    Entries without a valid sha256 digest are ignored (fail-open).
    """
    paths: dict[str, set[str]] = {}
    hashes: set[str] = set()

    def add(path: str, value) -> None:
        digest = _sha256_pin(value)
        if not digest:
            return
        if not path:
            hashes.add(digest)
            return
        paths.setdefault(_pin_path(path), set()).add(digest)

    def add_text(text: str) -> None:
        text = text.strip()
        if not text:
            return
        if "=" in text:
            left, right = text.split("=", 1)
            if _sha256_pin(left) and not _sha256_pin(right):
                add(right, left)
            else:
                add(left, right)
            return
        if any(ch.isspace() for ch in text):
            first, second = text.split(None, 1)
            if _sha256_pin(first) and not _sha256_pin(second):
                add(second, first)
            else:
                add(first, second)
            return
        add("", text)

    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(key, str):
                continue
            if isinstance(value, dict):
                add(str(value.get("path") or key), value.get("sha256") or "")
            elif _sha256_pin(key) and isinstance(value, str) and not _sha256_pin(value):
                add(value, key)
            else:
                add(key, value)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                add(str(item.get("path") or ""), item.get("sha256") or item.get("hash") or "")
            elif isinstance(item, str):
                add_text(item)
    return {"paths": paths, "hashes": hashes}


def _resolve_bare_program(name: str, cwd: str) -> str:
    """Resolve ``name`` against the run's PATH; "" when not found (SI-248)."""
    raw_path = os.environ.get("PATH", "")
    if not raw_path.strip():
        return ""
    entries: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        entry = os.path.expanduser(entry)
        if not os.path.isabs(entry):
            entry = os.path.join(cwd or os.getcwd(), entry)
        entries.append(entry)
    found = shutil.which(name, path=os.pathsep.join(entries))
    if not found:
        return ""
    return os.path.realpath(os.path.abspath(found))


def _within(path: str, root: str) -> bool:
    if not path or not root:
        return False
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _trusted_program_dirs(rules: dict) -> list[str]:
    raw = rules.get("trusted_program_dirs")
    values = raw if isinstance(raw, list) else list(DEFAULT_TRUSTED_PROGRAM_DIRS)
    dirs: list[str] = []
    for value in values:
        if isinstance(value, str) and value.strip():
            dirs.append(
                os.path.realpath(
                    os.path.abspath(os.path.expanduser(value.strip()))
                )
            )
    return dirs


def _in_writable_program_tree(path: str, rules: dict, cwd: str) -> bool:
    """True when ``path`` is inside a checkout or an agent-writable bin dir."""
    home = os.path.realpath(os.path.abspath(os.path.expanduser("~")))
    if _within(path, os.path.join(home, ".local", "bin")):
        return True
    parts = path.split(os.sep)
    for index in range(len(parts) - 1):
        if parts[index] == ".venv" and parts[index + 1] == "bin":
            return True
        if parts[index] == "node_modules" and parts[index + 1] == ".bin":
            return True
    roots: list[str] = []
    org_root = _org_root(rules)
    if org_root:
        roots.append(os.path.realpath(org_root))
    if cwd:
        roots.append(
            os.path.realpath(os.path.abspath(os.path.expanduser(cwd)))
        )
    for root in roots:
        if _within(path, root):
            return True
    parent = os.path.dirname(path)
    while parent:
        marker = os.path.join(parent, ".git")
        if os.path.isfile(marker) or (
            os.path.isdir(marker)
            and os.path.exists(os.path.join(marker, "HEAD"))
        ):
            return True
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            break
        parent = next_parent
    return False


def _file_sha256(path: str) -> str:
    try:
        hasher = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return ""


def _shadowed_program_pinned(path: str, rules: dict) -> bool:
    pins = rules.get("witnessed_programs")
    if not isinstance(pins, dict):
        return False
    paths = pins.get("paths")
    hashes = pins.get("hashes")
    candidates: set[str] = set()
    if isinstance(hashes, set):
        candidates.update(hashes)
    if isinstance(paths, dict):
        pinned = paths.get(path)
        if isinstance(pinned, set):
            candidates.update(pinned)
    if not candidates:
        return False
    digest = _file_sha256(path)
    return bool(digest and digest in candidates)


def _bare_program_name(segment: str) -> str:
    """The bare program token at the head of one shell segment, or ""."""
    tokens = _tokens(segment.strip())
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token:
            index += 1
            continue
        if ENV_ASSIGNMENT.match(token):
            index += 1
            continue
        if token in SHELL_PREFIX_WORDS:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                if (
                    tokens[index] in {"-u", "--unset", "-C", "--chdir"}
                    and index + 1 < len(tokens)
                ):
                    index += 2
                else:
                    index += 1
            continue
        if token in SHELL_WRAPPERS:
            index += 1
            while index < len(tokens):
                nxt = tokens[index]
                if ENV_ASSIGNMENT.match(nxt):
                    index += 1
                    continue
                if (
                    nxt
                    in {
                        "-u", "--unset", "-C", "--chdir", "-S",
                        "--split-string", "-a",
                    }
                    and index + 1 < len(tokens)
                ):
                    index += 2
                    continue
                if nxt.startswith("-"):
                    index += 1
                    continue
                break
            continue
        return token
    return ""


def _is_bare_program_token(token: str) -> bool:
    if not token or "/" in token or "\\" in token:
        return False
    if token.startswith("~"):
        return False
    if token in SHELL_BUILTINS:
        return False
    return bool(BARE_PROGRAM.match(token))


def _shadowed_program_decision(text: str, rules: dict, cwd: str) -> dict | None:
    """SI-248: deny/audit a bare program shadowed by PATH resolution."""
    mode = _shadowed_program_mode(rules)
    if not mode:
        return None
    trusted = _trusted_program_dirs(rules)
    for segment, _separator in _text_segments(text):
        program = _bare_program_name(segment)
        if not _is_bare_program_token(program):
            continue
        resolved = _resolve_bare_program(program, cwd)
        if not resolved:
            continue
        in_trusted = any(_within(resolved, directory) for directory in trusted)
        if in_trusted and not _in_writable_program_tree(resolved, rules, cwd):
            continue
        if _shadowed_program_pinned(resolved, rules):
            continue
        reason = (
            f"bare program {program!r} resolves to {resolved}, which is inside"
            " an agent-writable tree or outside trusted system directories and"
            " its file identity is not pinned in tool_guards.witnessed_programs;"
            " call the trusted absolute path or pin the witnessed file"
        )
        if mode == "warning":
            return {
                "deny": False,
                "rule": RULE_SHADOWED_PROGRAM,
                "routed": True,
                "warning": True,
                "route": "warning",
                "resolved_path": resolved,
                "reason": f"shadowed-program audit (warning only): {reason}",
            }
        decision = _denial(rules, RULE_SHADOWED_PROGRAM, reason)
        decision["resolved_path"] = resolved
        return decision
    return None


GIT_VALUE_OPTS = {
    "-c",
    "--namespace",
    "--super-prefix",
    "--config-env",
}
GIT_PATH_OPTS = {"-C", "--git-dir", "--work-tree"}
GH_VALUE_OPTS = {"-R", "--repo", "--hostname"}


def _git_target(args: list[str], current: str) -> tuple[str, str, list[str]]:
    """Resolve ``(git_dir, subcommand, rest)`` across git's global options.

    ``git -c user.name=x commit`` and ``git --work-tree=... commit`` must resolve
    to ``commit``; the value of a flag must never be mistaken for a subcommand.
    ``-C``/``--git-dir``/``--work-tree`` also retarget the checkout being judged.
    """
    git_dir = current
    index = 0
    while index < len(args):
        token = args[index]
        if token.startswith("-") and token != "-":
            name, sep, inline = token.partition("=")
            if name in GIT_PATH_OPTS:
                if sep:
                    value, step = inline, 1
                elif index + 1 < len(args):
                    value, step = args[index + 1], 2
                else:
                    index += 1
                    continue
                resolved = (
                    value
                    if os.path.isabs(os.path.expanduser(value))
                    else os.path.join(git_dir or ".", value)
                )
                if name == "--git-dir":
                    resolved = os.path.normpath(resolved)
                    if os.path.basename(resolved) == ".git":
                        resolved = os.path.dirname(resolved)
                git_dir = resolved
                index += step
                continue
            index += 2 if name in GIT_VALUE_OPTS and not sep else 1
            continue
        return git_dir, token, args[index + 1 :]
    return git_dir, "", []


def _git_diff(git_dir: str, cached: bool) -> str:
    """Unified-0 diff text of ``git_dir``; "" when git is absent or refuses.

    ``--no-ext-diff``/``--no-textconv`` keep a configured diff driver from
    running: the guard reads committed content, not whatever a repo config wants
    to execute.
    """
    args = [
        "git",
        "-C",
        os.path.abspath(os.path.expanduser(git_dir or ".")),
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
    ]
    if cached:
        args.append("--cached")
    try:
        proc = subprocess.run(
            args, capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout[:4_000_000] if proc.returncode == 0 else ""


def _added_lines(diff: str) -> str:
    return "\n".join(
        line
        for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def _commit_all(tokens: list[str]) -> bool:
    for token in tokens:
        if token in {"-a", "--all"}:
            return True
        if token.startswith("-") and not token.startswith("--") and "a" in token[1:]:
            return True
    return False


def _commit_added_text(git_dir: str, rest: list[str]) -> str:
    """Added lines a ``git commit`` would record (``-a`` also commits the worktree)."""
    text = _added_lines(_git_diff(git_dir, cached=True))
    if _commit_all(rest):
        text = text + "\n" + _added_lines(_git_diff(git_dir, cached=False))
    return text


def _sub_words(tokens: list[str], value_opts: set[str]) -> list[str]:
    """First two non-flag tokens after the program, skipping global options."""
    words: list[str] = []
    index = 1
    while index < len(tokens) and len(words) < 2:
        token = tokens[index]
        if token.startswith("-") and token != "-":
            name = _resolve_long_flag(token.split("=", 1)[0], value_opts)
            index += 2 if name in value_opts and "=" not in token else 1
            continue
        words.append(token)
        index += 1
    return words


def _gh_words(tokens: list[str]) -> list[str]:
    """First two non-flag tokens after ``gh``, skipping global options."""
    return _sub_words(tokens, GH_VALUE_OPTS)


# A ``cd`` only carries into the next command across sequential separators. A
# pipeline element or a background job runs in a subshell, so ``cd X | cmd``
# runs ``cmd`` in the original cwd. A newline ends one command line and starts
# the next in the same shell, so it carries the directory over.
SEQUENTIAL_SEPARATORS = {"&&", "||", ";", "\n"}
BODY_FLAGS = {"--body", "-b"}
BODY_FILE_FLAGS = {"--body-file", "-F"}
# ``gh pr create`` shorthands. pflag parses a cluster left to right and a
# value-taking shorthand consumes the rest of the token as its value, so
# ``-fHfeature`` is ``-f`` then ``-H feature``. ``-d``/``-f``/``-w`` are
# booleans; every other shorthand takes a value.
GH_PR_VALUE_SHORTS = {"a", "B", "b", "F", "H", "l", "m", "p", "r", "T", "t"}
# pflag's ``strconv.ParseBool`` false spellings, lowercased.
FALSE_VALUES = {"false", "0", "f", "no", "off"}
# Whole budget for the ``--fill`` commit scan, across every git call it makes.
# The hook itself times out at 5s and a timed-out hook reads as allow.
FILL_SCAN_SECONDS = 3.0
PR_FILL_FLAGS = {"--fill", "--fill-first", "--fill-verbose", "-f"}
# Bodies above this many bytes are refused rather than truncated: a partial
# scan would let a secret past the cut reach the outbound text.
MAX_BODY_BYTES = 1_000_000
AGENTCTL_VALUE_OPTS = {
    "--home",
    "--agent",
    "--to",
    "--subject",
    "--reply-to",
    "--in-reply-to",
    "--attach",
}

AGENTCTL_GLOBAL_VALUE_OPTS = {"--home"}
SEND_OPERATOR_VALUE_FLAGS = {
    "--to",
    "--from",
    "--type",
    "--subject",
    "--body",
    "--body-file",
    "--project",
    "--priority",
    "--reply-to",
    "--root-id",
    "--idempotency-key",
    "--max-attempts",
    "--runner",
    "--pr",
    "--sha",
    "--depends-on",
    "--gate-deadline",
    "--gate-slack",
}
SEND_OPERATOR_BOOL_FLAGS = {
    "--operator",
    "--expects-reply",
    "--force",
    "--allow-ack",
    "--allow-local",
    "--run",
    "--json",
}
SEND_OPERATOR_FLAGS = SEND_OPERATOR_VALUE_FLAGS | SEND_OPERATOR_BOOL_FLAGS


def _resolve_body_path(path: str, cwd: str) -> str:
    """Expand ``$TMPDIR``/``$HOME`` and resolve ``path`` like the shell does."""
    if not path:
        return ""
    if path == "-":
        return "-"
    for name in ("TMPDIR", "HOME"):
        value = os.environ.get(name) or ""
        if value:
            path = path.replace("${" + name + "}", value).replace("$" + name, value)
    resolved = os.path.expanduser(path)
    if not os.path.isabs(resolved) and cwd:
        resolved = os.path.join(cwd, resolved)
    return os.path.normpath(resolved)


def _shell_words(line: str) -> list[str]:
    """Shell-word split with punctuation, so redirects tokenize cleanly."""
    try:
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return line.split()


def _redirect_target(words: list[str]) -> str:
    """File a redirect (or ``tee``) writes on one header line, or ""."""
    target = ""
    for index, word in enumerate(words):
        if word in {">", ">>", ">|"} and index + 1 < len(words):
            candidate = words[index + 1]
            if candidate and not candidate.startswith("&"):
                target = candidate
    if target:
        return target
    for index, word in enumerate(words):
        if os.path.basename(word) == "tee":
            for candidate in words[index + 1:]:
                if candidate in {"<<", "&&", "||", ";", "|", "&"}:
                    break
                if not candidate.startswith("-"):
                    return candidate
    return ""


def _heredoc_delimiter(text: str) -> str:
    """Delimiter of the first heredoc in ``text``, or ""."""
    match = re.search(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1", text)
    return match.group(2) if match else ""


def _same_command_bodies(
    text: str, cwd: str
) -> tuple[dict[str, str], dict[str, str]]:
    """Inline bodies written in the same command, keyed by path and delimiter.

    ``cat > f <<EOF ... EOF`` (or ``cat <<EOF > f``, ``tee f <<EOF``) in the
    same command as the send is inspected instead of failing closed because
    the pre-hook ran before the shell created ``f``. Simple ``echo``/``printf``
    redirects are scanned too. The second map keeps heredoc bodies for
    ``--body-file -`` (stdin) in the segment carrying the heredoc.
    """
    by_path: dict[str, str] = {}
    by_delim: dict[str, str] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        words = _shell_words(line)
        heredoc_at = -1
        for pos, word in enumerate(words):
            if word == "<<" and pos + 1 < len(words):
                heredoc_at = pos
                break
        if heredoc_at >= 0:
            delim = words[heredoc_at + 1]
            strip_tabs = False
            if delim.startswith("-") and len(delim) > 1:
                strip_tabs = True
                delim = delim[1:]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", delim):
                index += 1
                continue
            body_lines: list[str] = []
            end = index + 1
            while end < len(lines):
                candidate = lines[end].lstrip("\t") if strip_tabs else lines[end]
                if candidate == delim:
                    break
                body_lines.append(lines[end])
                end += 1
            body = "\n".join(body_lines)
            if body_lines:
                body += "\n"
            by_delim.setdefault(delim, body)
            target = _redirect_target(words)
            if target and target != "/dev/null":
                by_path[_resolve_body_path(target, cwd)] = body
            index = end + 1 if end < len(lines) else len(lines)
            continue
        target = _redirect_target(words)
        if target and target != "/dev/null" and words:
            head = os.path.basename(words[0])
            if head in {"echo", "printf"}:
                active: list[str] = []
                for word in words[1:]:
                    if word in {">", ">>", ">|", "&&", "||", ";", "|", "&"}:
                        break
                    active.append(word)
                by_path[_resolve_body_path(target, cwd)] = " ".join(active)
        index += 1
    return by_path, by_delim


def _read_body_file(
    path: str, cwd: str, inline: dict[str, str] | None = None
) -> str | None:
    """Text of ``path``; ``None`` when it cannot be inspected.

    ``""`` is a genuinely empty path, ``-`` (stdin), an unreadable file, a file
    larger than ``MAX_BODY_BYTES`` and a non-regular file such as ``/dev/stdin``
    or a FIFO all yield ``None`` so a caller that must stay fail-closed can deny
    instead of treating unread content as an empty, harmless body. Refusing a
    too-large file keeps the scan from truncating, and refusing non-regular
    files keeps opening a FIFO from blocking the hook. ``inline`` holds bodies
    the same command writes to ``path`` via heredoc/redirect before the shell
    has run, so those are inspected from the command text itself.
    """
    if not path:
        return ""
    if path == "-":
        return None
    resolved = _resolve_body_path(path, cwd)
    if inline and resolved in inline:
        return inline[resolved]
    if not os.path.isfile(resolved):
        return None
    try:
        with open(resolved, "rb") as handle:
            raw = handle.read(MAX_BODY_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_BODY_BYTES:
        return None
    return raw.decode("utf-8", errors="replace")


def _body_value_for(
    path: str,
    cwd: str,
    inline: dict[str, str] | None = None,
    stdin_body: str | None = None,
) -> tuple[str | None, str]:
    """``(body, resolved path)`` for one body-file flag value."""
    if path == "-" and stdin_body is not None:
        return (None if "\x00" in stdin_body else stdin_body, "-")
    resolved = _resolve_body_path(path, cwd)
    body = _read_body_file(path, cwd, inline)
    return (None if body is None or "\x00" in body else body, resolved)


def _resolve_long_flag(name: str, flags: set[str]) -> str:
    """Canonical flag for an unambiguous long-option prefix.

    ``argparse`` accepts unique prefixes (``--body-f`` resolves to
    ``--body-file``), so the guard must resolve the same way or an abbreviated
    flag would carry a body past the scanner. An ambiguous prefix is left alone:
    the CLI rejects it, so no body is sent.
    """
    if name in flags or not name.startswith("--") or len(name) < 3:
        return name
    matches = [flag for flag in flags if flag.startswith(name)]
    return matches[0] if len(matches) == 1 else name


def _flag_value(token: str, flags: set[str]) -> tuple[bool, str | None]:
    """``(matched, value)`` for ``token`` against ``flags``.

    ``value`` is ``None`` when the flag is bare and its value is the next token.
    A long flag takes ``--flag value``, ``--flag=value`` or an unambiguous
    prefix (``--body-f``); a short flag also takes pflag's attached form
    (``-btext``, ``-Fpath``), which ``gh`` accepts and which would otherwise
    carry a body past the scanner unscanned.
    """
    name, sep, inline = token.partition("=")
    name = _resolve_long_flag(name, flags)
    if sep and name in flags:
        return True, inline
    if not sep and name in flags:
        return True, None
    for flag in flags:
        if (
            not flag.startswith("--")
            and token.startswith(flag)
            and len(token) > len(flag)
        ):
            return True, token[len(flag):]
    return False, None


def _body_values(
    segment: list[str],
    cwd: str,
    inline: dict[str, str] | None = None,
    stdin_body: str | None = None,
) -> list[tuple[str | None, str]]:
    """``(text, path)`` for each body passed through ``--body``/``--body-file``.

    Attached short-flag values (``-btext``, ``-Fpath``) count, matching how
    ``gh`` parses them, and so does a body shorthand inside a pflag cluster
    (``-fb <body>`` is ``-f`` then ``-b <body>``, ``-dF <file>`` is ``-d`` then
    ``-F <file>``). ``None`` marks a named body this process could not inspect:
    an unreadable or non-regular file, stdin (``-``), or binary content. The
    caller denies so an outbound body is never sent unscanned. ``path`` is the
    resolved file path (``-`` for stdin, "" for inline ``--body``).
    """
    values: list[tuple[str | None, str]] = []
    index = 1
    while index < len(segment):
        token = segment[index]
        matched, attached = _flag_value(token, BODY_FLAGS)
        if matched:
            if attached is not None:
                values.append((attached, ""))
                index += 1
            else:
                if index + 1 < len(segment):
                    values.append((segment[index + 1], ""))
                index += 2
            continue
        matched, attached = _flag_value(token, BODY_FILE_FLAGS)
        if matched:
            if attached is not None:
                path, index = attached, index + 1
            else:
                path = segment[index + 1] if index + 1 < len(segment) else ""
                index += 2
            values.append(_body_value_for(path, cwd, inline, stdin_body))
            continue
        cluster = _shorthand_cluster(token)
        if cluster:
            takes_next = False
            for letter, attached in cluster:
                if letter not in {"b", "F"}:
                    continue
                if letter == "b":
                    if attached is not None:
                        values.append((attached, ""))
                    else:
                        takes_next = True
                        values.append(
                            (segment[index + 1] if index + 1 < len(segment) else "", "")
                        )
                else:
                    path = attached
                    if path is None:
                        takes_next = True
                        path = segment[index + 1] if index + 1 < len(segment) else ""
                    values.append(_body_value_for(path, cwd, inline, stdin_body))
                # pflag's value shorthand ends the cluster: later letters are
                # part of the value, not flags.
                break
            index += 2 if takes_next else 1
            continue
        index += 1
    return values


def _shorthand_cluster(token: str) -> list[tuple[str, str | None]]:
    """``(letter, attached value)`` pairs for a ``-abc`` cluster, left to right.

    Matches pflag, including its ``=`` forms: after a shorthand, ``=value`` is
    that shorthand's value and ends the cluster, so ``-fb=text`` is ``-f`` then
    ``-b text`` and ``-dF=/tmp/body.md`` is ``-d`` then ``-F /tmp/body.md``.
    A value-taking shorthand (``GH_PR_VALUE_SHORTS``) without an ``=`` consumes
    the rest of the token as its value, so ``-fHfeature`` is ``-f`` then
    ``-H feature``. ``-bwhat_f`` is a single ``-b`` with the value ``what_f``.

    ``attached`` is ``None`` when the value is the next token, which is also
    the case for a bare boolean. A ``--long`` flag and ``-`` alone are not
    clusters and yield nothing.
    """
    if not token.startswith("-") or token.startswith("--") or token == "-":
        return []
    parts: list[tuple[str, str | None]] = []
    chars = token[1:]
    while chars:
        letter = chars[0]
        rest = chars[1:]
        if rest.startswith("="):
            parts.append((letter, rest[1:]))
            break
        if letter in GH_PR_VALUE_SHORTS:
            parts.append((letter, rest or None))
            break
        parts.append((letter, None))
        chars = rest
    return parts


def _pr_fill_requested(tokens: list[str]) -> bool:
    """True when ``gh pr create`` derives title/body from commit messages."""
    for token in tokens:
        name, sep, value = token.partition("=")
        if name in PR_FILL_FLAGS:
            if sep and value.strip().lower() in FALSE_VALUES:
                continue
            return True
        for letter, attached in _shorthand_cluster(token):
            if letter != "f":
                continue
            if attached is not None and attached.strip().lower() in FALSE_VALUES:
                continue
            return True
    return False


def _git_output(
    git_dir: str, *args: str, deadline: float | None = None
) -> str | None:
    """Stdout of a read-only git command, or ``None`` when it cannot run.

    The timeout stays under the hook budget so a slow command returns ``None``
    (deny) instead of letting the hook time out, which the runtime reads as
    allow. ``deadline`` (a ``time.monotonic()`` value) bounds the whole scan,
    not one call: each call gets only the time left, and an exhausted deadline
    returns ``None`` without running git. ``errors="replace"`` keeps a
    non-UTF-8 commit message from raising.
    """
    timeout: float = 4.0
    if deadline is not None:
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            return None
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                os.path.abspath(os.path.expanduser(git_dir or ".")),
                *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _pr_flag_value(tokens: list[str], long_name: str, short: str) -> str:
    """Value of ``long_name``/``short`` in a ``gh pr create`` segment, or ``""``."""
    letter = short.lstrip("-")
    index = 1
    while index < len(tokens):
        token = tokens[index]
        name, sep, inline = token.partition("=")
        if name in {long_name, short}:
            if sep:
                return inline
            return tokens[index + 1] if index + 1 < len(tokens) else ""
        for found, attached in _shorthand_cluster(token):
            if found != letter:
                continue
            if attached is not None:
                return attached
            return tokens[index + 1] if index + 1 < len(tokens) else ""
        index += 1
    return ""


def _resolve_base(git_dir: str, base: str, deadline: float | None = None) -> str:
    """A locally resolvable ref for ``base``; prefer the remote-tracking one."""
    if not base:
        return ""
    candidates = [base] if base.startswith("origin/") else [f"origin/{base}", base]
    for ref in candidates:
        if _git_output(
            git_dir,
            "rev-parse",
            "--verify",
            "--quiet",
            f"{ref}^{{commit}}",
            deadline=deadline,
        ):
            return ref
    return ""


def _resolve_head(git_dir: str, head: str, deadline: float | None = None) -> str:
    """A locally resolvable commit for ``--head`` (which may be ``owner:branch``)."""
    branch = head.split(":", 1)[-1]
    for ref in (f"refs/heads/{branch}", branch, f"origin/{branch}"):
        if _git_output(
            git_dir,
            "rev-parse",
            "--verify",
            "--quiet",
            f"{ref}^{{commit}}",
            deadline=deadline,
        ):
            return ref
    return ""


def _fill_body(
    tokens: list[str], cwd: str, deadline: float | None = None
) -> str | None:
    """Commit messages ``gh pr create --fill*`` can turn into the PR body.

    ``None`` means the range could not be established or read: the caller denies
    rather than let a commit message reach the PR body unscanned. The whole
    resolution runs under one deadline: the per-call cap alone let a git that is
    slow but under it run the hook past its timeout, which reads as allow.
    ``evaluate`` passes one deadline for the whole event so a command with
    several fill segments cannot spend the budget once per segment.
    """
    if deadline is None:
        deadline = time.monotonic() + FILL_SCAN_SECONDS
    git_dir = os.path.abspath(os.path.expanduser(cwd or "."))
    explicit_base = _pr_flag_value(tokens, "--base", "-B")
    if explicit_base:
        base = _resolve_base(git_dir, explicit_base, deadline)
        if not base:
            return None
    else:
        default = (
            _git_output(
                git_dir,
                "symbolic-ref",
                "--quiet",
                "--short",
                "refs/remotes/origin/HEAD",
                deadline=deadline,
            )
            or ""
        ).strip()
        base = _resolve_base(git_dir, default, deadline)
        if not base:
            for candidate in ("origin/main", "origin/master", "main", "master"):
                base = _resolve_base(git_dir, candidate, deadline)
                if base:
                    break
        if not base:
            return None
    explicit_head = _pr_flag_value(tokens, "--head", "-H")
    if explicit_head:
        head = _resolve_head(git_dir, explicit_head, deadline)
        if not head:
            return None
    else:
        head = "HEAD"
    text = _git_output(
        git_dir, "log", "--format=%B", f"{base}..{head}", deadline=deadline
    )
    if text is None or len(text) > 4_000_000:
        return None
    return text


def _outbound_uninspectable_reason(label: str, path: str) -> str:
    detail = f" at {path}" if path and path != "-" else ""
    return (
        f"{label} could not be inspected{detail}: the body source was absent"
        " or unreadable at pre-hook time; refusing to send a body that was"
        " not scanned for secrets. Write the body in a separate bash call"
        " under $TMPDIR (runtime/tmp), not /tmp, then send it"
    )


def _outbound_bodies(
    segment: list[str],
    cwd: str,
    deadline: float | None = None,
    inline: dict[str, str] | None = None,
    stdin_body: str | None = None,
) -> list[tuple[str, str | None, str]]:
    """``(label, text, path)`` for each outbound body in one shell segment.

    ``text`` is ``None`` when the body source could not be inspected.
    ``deadline`` is the caller's budget for any ``--fill`` commit read.
    """
    head = os.path.basename(segment[0]) if segment else ""
    if head == "gh":
        words = _gh_words(segment)
        if words not in (["pr", "create"], ["pr", "edit"]):
            return []
        bodies = [
            ("pull request body", text, path)
            for text, path in _body_values(segment, cwd, inline, stdin_body)
        ]
        if words == ["pr", "create"] and _pr_fill_requested(segment):
            bodies.append(
                (
                    "pull request body (commit message)",
                    _fill_body(segment, cwd, deadline),
                    "",
                )
            )
        return bodies
    if head == "agentsctl":
        if _sub_words(segment, AGENTCTL_VALUE_OPTS) != ["outbox", "send"]:
            return []
        return [
            ("outbound mail body", text, path)
            for text, path in _body_values(segment, cwd, inline, stdin_body)
        ]
    return []


def _agentsctl_command(tokens: list[str]) -> tuple[str, list[str]]:
    """First non-flag token after ``agentsctl`` and the remaining arguments."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("-") and token != "-":
            name = _resolve_long_flag(
                token.partition("=")[0], AGENTCTL_GLOBAL_VALUE_OPTS
            )
            index += (
                2
                if name in AGENTCTL_GLOBAL_VALUE_OPTS and "=" not in token
                else 1
            )
            continue
        return token, tokens[index + 1:]
    return "", []


def _send_operator_denial(tokens: list[str], rules: dict) -> dict | None:
    """Deny ``agentsctl send`` carrying the human-only operator marker."""
    subcommand, rest = _agentsctl_command(tokens)
    if subcommand != "send":
        return None
    has_operator = False
    sender = ""
    index = 0
    while index < len(rest):
        token = rest[index]
        index += 1
        if token == "--":
            break
        if not token.startswith("-") or token == "-":
            continue
        name = _resolve_long_flag(token.partition("=")[0], SEND_OPERATOR_FLAGS)
        if name == "--operator":
            has_operator = True
            continue
        if name == "--from":
            if "=" in token:
                sender = token.partition("=")[2]
            else:
                sender = rest[index] if index < len(rest) else ""
                index += 1
            continue
        if name in SEND_OPERATOR_VALUE_FLAGS and "=" not in token:
            index += 1
    if not has_operator and sender.strip().lower() != "human":
        return None
    return _denial(rules, RULE_SEND_OPERATOR, SEND_OPERATOR_REASON)


def _guard_approve_denial(tokens: list[str], rules: dict) -> dict | None:
    """Deny an agent shell invoking ``agentsctl guard approve`` (SI-245)."""
    subcommand, rest = _agentsctl_command(tokens)
    if subcommand != "guard":
        return None
    for token in rest:
        if token == "--":
            break
        if token.startswith("-") and token != "-":
            continue
        if token == "approve":
            return _denial(rules, RULE_GUARD_APPROVE, GUARD_APPROVE_REASON)
        return None
    return None


def _outbound_secret(
    text: str, cwd: str, deadline: float | None = None
) -> tuple[str, str | None, str] | None:
    """``(label, secret class, path)`` for the first outbound body with a secret.

    ``klass`` is ``None`` when a body source could not be inspected: a real
    secret still wins, otherwise the body is denied rather than sent unscanned
    and ``path`` names the resolved file that was absent or unreadable at
    pre-hook time. A body written to the same path by a heredoc/redirect in the
    same command is inspected from the command text. ``deadline`` bounds every
    ``--fill`` git read this scan triggers, so several fill segments cannot
    each spend a full budget past the hook timeout.
    """
    inline, by_delim = _same_command_bodies(text, cwd)
    uninspectable: tuple[str, str] | None = None
    current = cwd
    for chunk, separator in _text_segments(text):
        if separator is not None and separator not in SEQUENTIAL_SEPARATORS:
            # ``cd X | cmd`` and ``cd X & cmd`` run ``cmd`` in a subshell, in the
            # original cwd; only ``;``/``&&``/``||``/newline carry the directory
            # over. Segmenting on text, not shlex tokens, keeps quoted
            # separators and attached ones (``a;b``) from hiding a command.
            current = cwd
        segment = _tokens(chunk.strip())
        if not segment:
            continue
        if os.path.basename(segment[0]) == "cd" and len(segment) > 1:
            target = os.path.expanduser(segment[1])
            current = (
                target
                if os.path.isabs(target)
                else os.path.join(current or ".", target)
            )
            continue
        delim = _heredoc_delimiter(chunk)
        stdin_body = by_delim.get(delim) if delim else None
        for label, body, path in _outbound_bodies(
            segment, current, deadline, inline, stdin_body
        ):
            if body is None:
                if uninspectable is None:
                    uninspectable = (label, path)
                continue
            klass = _secret_class(body)
            if klass:
                return label, klass, path
    if uninspectable is not None:
        return uninspectable[0], None, uninspectable[1]
    return None


def _force_push(tokens: list[str]) -> bool:
    for token in tokens:
        if token in {"--force", "-f"} or token.startswith("--force-with-lease"):
            return True
        # A leading '+' refspec (``git push origin +HEAD:refs/heads/x``) forces
        # the same way --force does.
        if token.startswith("+") and len(token) > 1:
            return True
        if token.startswith("-") and not token.startswith("--") and "f" in token[1:]:
            return True
    return False


#: The host env file that selects the CLI for every lane. ``write(copilot.env)``
#: is a ``--deny-tool`` rule, which a shell redirect does not go through.
COPILOT_ENV = "copilot.env"
# A redirect whose target is the env file: ``> copilot.env``, ``2>>copilot.env``,
# ``>& copilot.env``, ``1>&copilot.env``, ``>|copilot.env``.
# The trailing boundary keeps ``copilot.env.example`` and ``copilot.env.md`` out.
_COPILOT_ENV_REDIRECT = re.compile(
    r">(?:>|[&|])?\s*[\"']?[^\s\"';|&]*copilot\.env(?![\w.-])"
)
# Writers that rewrite every file argument.
_ALL_ARG_WRITERS = frozenset({"tee", "touch", "truncate", "rm"})
# Writers that only rewrite in place, with ``-i``/``--in-place``.
_IN_PLACE_WRITERS = frozenset({"sed", "perl"})


def _is_copilot_env(path: str) -> bool:
    """True when ``path`` names the env file itself, not a near name."""
    return os.path.basename(path.strip("\"'")) == COPILOT_ENV


def _target_directory(args: list[str]) -> str | None:
    """The ``-t``/``--target-directory`` value of ``cp``/``mv``/``ln``/``install``."""
    for index, arg in enumerate(args):
        if arg in {"-t", "--target-directory"} and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--target-directory="):
            return arg.split("=", 1)[1]
        if arg.startswith("-t") and len(arg) > 2 and not arg.startswith("--"):
            return arg[2:]
    return None


def _in_place(arg: str, name: str = "") -> bool:
    """True for ``-i``, ``-i.bak``, ``-pi``, ``--in-place`` and ``--in-place=...``.

    Perl's ``-M``/``-m``/``-I``/``-e``/``-E`` take the rest of the token as
    their argument, so an ``i`` inside one (``-MList::Util``) is not in-place.
    """
    if arg == "--in-place" or arg.startswith("--in-place="):
        return True
    if not arg.startswith("-") or arg.startswith("--"):
        return False
    # ``-i.bak``/``-pi.bak``: the optional suffix follows the first dot.
    cluster = arg[1:].split(".", 1)[0]
    if name == "perl":
        for index, char in enumerate(cluster):
            if char in "mMIeE":
                cluster = cluster[:index]
                break
    return "i" in cluster


def _copilot_env_write(text: str, rules: dict) -> str | None:
    """How ``text`` rewrites copilot.env, or None when it only reads it.

    Deliberately narrow: reads (``cat``, ``grep``, ``cp copilot.env /tmp/x``) are
    allowed, writes are denied. An interpreter (``python3 -c`` with ``open()``)
    can still write the file; this is a tripwire for the shell routes, not a
    filesystem boundary.
    """
    if not rules.get(RULE_COPILOT_ENV, True):
        return None
    previous = ""
    for segment, separator in _text_segments(text):
        # ``>&``/``>|`` split into a trailing ``>`` plus an ``&``/``|``
        # separator, so rejoin the operator before testing the redirect.
        probe = segment
        if separator in {"&", "|"} and previous.endswith(">"):
            probe = previous[-1] + separator + segment
        previous = segment
        if COPILOT_ENV not in probe:
            continue
        if _COPILOT_ENV_REDIRECT.search(probe):
            return "shell redirect"
        tokens = _tokens(segment.strip())
        for index, token in enumerate(tokens):
            name = os.path.basename(token.strip("\"'"))
            args = tokens[index + 1 :]
            positionals = [arg for arg in args if not arg.startswith("-")]
            if name in _ALL_ARG_WRITERS and any(
                _is_copilot_env(arg) for arg in positionals
            ):
                return name
            if name in {"cp", "mv", "ln", "install"}:
                target_dir = _target_directory(args)
                destination = (
                    target_dir
                    if target_dir is not None
                    else (positionals[-1] if positionals else None)
                )
                if destination is not None and _is_copilot_env(destination):
                    return name
                # ``mv copilot.env /tmp/x`` removes the file as surely as it
                # rewrites a destination.
                if name == "mv" and any(_is_copilot_env(arg) for arg in positionals):
                    return name
            if name in _IN_PLACE_WRITERS and any(
                _in_place(arg, name) for arg in args
            ):
                if any(_is_copilot_env(arg) for arg in positionals):
                    return f"{name} -i"
            if name == "dd" and any(
                arg.startswith("of=") and _is_copilot_env(arg.split("=", 1)[1])
                for arg in args
            ):
                return "dd"
    return None


KILL_NAME = "kill"
KILL_VALUE_OPTS = {"-s", "--signal", "-n"}
KILL_REDIRECT_OPS = {
    "<", ">", ">>", "<<", "2>", "2>>", "1>", "1>>", "&>", "&>>", ">|", "2>|",
}


PID_ASSIGNMENT = re.compile(
    r"(?:^|[;&|({\n])\s*(?:export\s+|local\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?:[\"']?\$![\"']?|"
    r"[\"']?\$\(\s*cat\b[^)]*\)[\"']?|"
    r"[\"']?`\s*cat\b[^`]*`[\"']?)"
)
VAR_REFERENCE = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")


def _merge_substitutions(tokens: list[str]) -> list[str]:
    """Re-join ``$(cat file)`` / backtick substitutions split by shlex."""
    merged: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("$(") and token.count("(") > token.count(")"):
            buf = token
            index += 1
            while index < len(tokens) and buf.count("(") > buf.count(")"):
                buf += " " + tokens[index]
                index += 1
            merged.append(buf)
            continue
        if token.startswith("`") and token.count("`") % 2 == 1:
            buf = token
            index += 1
            while index < len(tokens) and buf.count("`") % 2 == 1:
                buf += " " + tokens[index]
                index += 1
            merged.append(buf)
            continue
        merged.append(token)
        index += 1
    return merged


def _pidfile_substitution(operand: str) -> bool:
    text = operand.strip()
    if text.startswith("$(") and text.endswith(")"):
        inner = text[2:-1].strip()
    elif text.startswith("`") and text.endswith("`"):
        inner = text[1:-1].strip()
    else:
        return False
    tokens = _tokens(inner)
    return bool(tokens) and os.path.basename(tokens[0]) == "cat" and len(tokens) >= 2


def _pid_assigned_vars(text: str) -> set[str]:
    """Variables assigned earlier in the script from ``$!`` or ``$(cat file)``."""
    return {match.group(1) for match in PID_ASSIGNMENT.finditer(text)}


def _kill_reason(shown: str) -> str:
    return (
        f"kill operand {shown!r} is not a numeric PID; the shell expands it"
        " at run time and can signal the wrong process. Capture the numeric"
        " PID in a separate call (e.g. pgrep -f ... or write/read a pidfile),"
        " then run kill <numeric-pid>; in one compound script assign it first"
        " (pid=$! or pid=$(cat <pidfile>)) so the guard can verify it"
    )


def _kill_bad_operand(
    tokens: list[str], allowed_vars: set[str] | None = None
) -> str:
    """First non-numeric ``kill`` operand in ``tokens``, or "" when all numeric."""
    args = tokens[1:]
    operands: list[str] = []
    index = 0
    options_done = False
    while index < len(args):
        token = args[index]
        index += 1
        if not options_done and token == "--":
            options_done = True
            continue
        if not options_done and token.startswith("-") and token != "-":
            name = token.split("=", 1)[0]
            if name in KILL_VALUE_OPTS and "=" not in token:
                index += 1
            continue
        if token in KILL_REDIRECT_OPS:
            index += 1
            continue
        if "<" in token or ">" in token:
            continue
        operands.append(token)
    allowed = allowed_vars or set()
    for operand in operands:
        if operand.isdigit():
            continue
        ref = VAR_REFERENCE.match(operand)
        if ref and (ref.group(1) or ref.group(2)) in allowed:
            continue
        if _pidfile_substitution(operand):
            continue
        return operand
    return ""


def _kill_preflight(text: str) -> str:
    """Offending ``kill`` operand anywhere in ``text``, or "" when clean."""
    allowed = _pid_assigned_vars(text)
    for chunk, _separator in _text_segments(text):
        tokens = _merge_substitutions(_tokens(chunk.strip()))
        if not tokens:
            continue
        if os.path.basename(tokens[0]) != KILL_NAME:
            continue
        bad = _kill_bad_operand(tokens, allowed)
        if bad:
            return bad
    return ""


def _event_path(event: dict) -> str:
    """Target path of a create-like call, resolved against the event cwd."""
    arguments = event.get("arguments")
    if not isinstance(arguments, dict):
        return ""
    path = ""
    for key in PATH_ARGUMENT_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            path = value.strip()
            break
    if not path:
        return ""
    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        cwd = str(event.get("cwd") or "").strip() or os.getcwd()
        expanded = os.path.join(cwd, expanded)
    return os.path.normpath(expanded)


def _own_result_path(event: dict) -> str:
    """The run's own result.json path from the event, normalized, or ``""``."""
    raw = event.get("result_path")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded):
        cwd = str(event.get("cwd") or "").strip() or os.getcwd()
        expanded = os.path.join(cwd, expanded)
    return os.path.normpath(expanded)


def _create_existing_path_denial(event: dict, rules: dict) -> dict | None:
    """Deny a ``create`` whose target already exists, naming ``edit`` (SI-110).

    ``create`` is the new-file verb; on an existing path it fails after a turn
    is spent, which was 83.5% of failed tool calls in the SI-110 evidence. The
    check is a preflight against the filesystem at call time: a path that does
    not exist (or cannot be resolved) is allowed, and every other tool is
    untouched. It is a deterrent, not a race-free boundary.

    The run's own ``result.json`` is a supervisor checkpoint created before the
    first turn (SI-070), so its denial carries its own rule and a checkpoint
    guidance reason instead of looking like an ordinary existing-file clash.
    """
    if not rules.get(RULE_CREATE_EXISTING_PATH, True):
        return None
    path = _event_path(event)
    if not path or not os.path.lexists(path):
        return None
    shown = path if len(path) <= 200 else path[:197] + "..."
    if path == _own_result_path(event):
        return _denial(
            rules,
            RULE_CREATE_RESULT_CHECKPOINT,
            f"create targets {shown!r}, this run's own result.json; the supervisor"
            " pre-created it as the result checkpoint and it already exists. Write"
            " your final result with edit (create is for a new path)",
        )
    return _denial(
        rules,
        RULE_CREATE_EXISTING_PATH,
        f"create targets {shown!r}, which already exists; use edit to change an"
        " existing file (create is for a new path)",
    )


def _bash_read_verb(segment: str, rules: dict) -> str:
    """Return the offending read verb label for one bash segment, or ``""``."""
    tokens = _tokens(segment.strip())
    if not tokens:
        return ""
    # Skip leading env assignments and ``cd`` prefixes.
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if "=" in token and not token.startswith("-") and token.split("=", 1)[0].isidentifier():
            index += 1
            continue
        if token == "cd":
            index += 2
            continue
        if token in {"export", "set", "true", "source", "."}:
            index += 1
            continue
        break
    if index >= len(tokens):
        return ""
    program = os.path.basename(tokens[index]) or tokens[index]
    args = tokens[index + 1 :]
    if program not in READ_VERBS:
        return ""
    if program == "sed" and any(
        arg == "--in-place"
        or arg.startswith("--in-place=")
        or (arg.startswith("-") and not arg.startswith("--") and "i" in arg[1:].split(".", 1)[0])
        for arg in args
    ):
        return ""
    if any(arg in {">", ">>", "&>", ">|", "1>", "2>"} for arg in args):
        return ""
    if program == "sed":
        quiet = any(
            arg in {"--quiet", "--silent"}
            or (arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:])
            for arg in args
        )
        return "sed -n" if quiet else "sed"
    if program in {"grep", "egrep", "fgrep", "rg", "ripgrep"}:
        recursive = any(
            arg in {"-r", "-R", "--recursive"}
            or (arg.startswith("-") and not arg.startswith("--") and
                any(ch in arg[1:] for ch in ("r", "R")))
            for arg in args
        )
        return f"{program} -rn" if recursive else program
    return program


def _bash_read_allowed(rules: dict) -> bool:
    """Honor config ``allow_bash_read`` or the ``AGENTS_ALLOW_BASH_READ`` env."""
    if rules.get("allow_bash_read", False):
        return True
    raw = (os.environ.get(ALLOW_BASH_READ_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _bash_read_parseable(segment: str) -> bool:
    """True when shell quoting parses cleanly; unsafe forms stay denied."""
    try:
        shlex.split(segment.strip(), comments=False)
    except ValueError:
        return False
    return True


def _effective_read_cap(rules: dict, verb: str) -> int:
    """The SI-171 cap for ``verb``, or 0 when the capped route is off."""
    raw = rules.get("read_cap_bytes", DEFAULT_READ_CAP_BYTES)
    try:
        cap = int(raw or 0)
    except (TypeError, ValueError):
        cap = DEFAULT_READ_CAP_BYTES
    if cap <= 0:
        return 0
    caps = rules.get("verb_caps")
    if not isinstance(caps, dict):
        return cap
    candidates = [verb]
    if verb.endswith(" -rn"):
        candidates.append(verb[:-4])
    if verb == "ripgrep":
        candidates.append("rg")
    for candidate in candidates:
        if candidate in caps:
            return int(caps[candidate] or 0)
    return cap


def _bash_read_route(segment: str, rules: dict) -> dict | None:
    """The capped route for a safe bash read (SI-186), or None."""
    if not rules.get("deny_bash_read", True) or _bash_read_allowed(rules):
        return None
    if not _bash_read_parseable(segment):
        return None
    verb = _bash_read_verb(segment, rules)
    if not verb:
        return None
    cap = _effective_read_cap(rules, verb)
    if cap <= 0:
        return None
    return {"verb": verb, "cap": cap}


def _bash_read_denial(
    segment: str, rules: dict, cwd: str
) -> dict | None:
    """Deny a bash read verb with a one-line view/grep hint (SI-172)."""
    if not rules.get("deny_bash_read", True) or _bash_read_allowed(rules):
        return None
    verb = _bash_read_verb(segment, rules)
    if not verb:
        return None
    cap = _effective_read_cap(rules, verb)
    if cap <= 0:
        cap = DEFAULT_READ_CAP_BYTES
    hint = (
        f"use the view tool with view_range for the slice you need"
        f" (SI-171 caps bash reads at {cap} bytes per verb with a spill);"
        f" for text search use grep -n on the file;"
        f" pass tool_guards.allow_bash_read=true (or"
        f" {ALLOW_BASH_READ_ENV}=1) only for a deliberate broad read"
    )
    reason = (
        f"bash read verb {verb!r} is denied before it runs: broad"
        " sed/grep/tail/head/cat results dominate tool output;"
        " the SI-126 view nudge and SI-171 cap are post-tool only."
    )
    return _denial(rules, RULE_BASH_READ, reason, hint)


def _at_file_text(token: str, cwd: str) -> str | None:
    """Body text for an ``@file`` / ``name=@file`` token; ``None`` if unreadable."""
    name, sep, value = token.partition("=")
    if sep:
        if value.startswith("@") and len(value) > 1:
            body = _read_body_file(value[1:], cwd)
            return None if body is None else name + "=" + body
        return token
    if token.startswith("@") and len(token) > 1:
        return _read_body_file(token[1:], cwd)
    return token


def _gh_api_graphql(tokens: list[str]) -> bool:
    """True for ``gh api ... graphql`` whatever method flag precedes it."""
    if _gh_words(tokens)[:1] != ["api"]:
        return False
    return any(token == "graphql" for token in tokens[1:])


def _gh_api_endpoint(tokens: list[str]) -> str:
    """First positional endpoint after ``gh api`` and its value flags, or ""."""
    try:
        api_at = tokens.index("api")
    except ValueError:
        return ""
    value_opts = (
        GH_API_FIELD_OPTS
        | GH_API_INPUT_OPTS
        | {
            "-X", "--method", "-H", "--header", "--hostname", "-q", "--jq",
            "-t", "--template", "--cache", "--preview", "-R", "--repo",
            "--type",
        }
    )
    index = api_at + 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.startswith("-") and token != "-":
            name, sep, _value = token.partition("=")
            if name in value_opts and not sep:
                index += 1
            continue
        if token == "graphql":
            return "graphql"
        return token
    return ""


def _gh_api_merge(tokens: list[str], cwd: str, segment: str = "") -> str:
    """Endpoint/trigger when a ``gh api`` call can merge a PR, else "".

    Covers the REST route ``PUT /repos/{owner}/{repo}/pulls/{n}/merge`` and the
    GraphQL ``mergePullRequest`` mutation. The endpoint/query is inspected
    first: a non-merge endpoint (a PR body ``PATCH`` or a branch-protection
    ``PUT``) is allowed even when its ``--input``/field body is uninspectable.
    Only a call that can be a merge fails closed on an unreadable body, and the
    returned trigger names that endpoint so the denial can cite it.
    """
    if _gh_words(tokens)[:1] != ["api"]:
        return ""
    graphql = _gh_api_graphql(tokens)
    if graphql and SHELL_EXPANSION.search(segment):
        return "graphql (shell-expanded query)"
    endpoint = _gh_api_endpoint(tokens)
    if not graphql and endpoint:
        if PULL_MERGE_PATH.search(endpoint) or re.search(
            r"/pulls/[^/?#]+/merge(?:$|[?#])", endpoint
        ):
            return endpoint
        if not SHELL_EXPANSION.search(endpoint):
            return ""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        name, sep, inline = token.partition("=")
        if name in GH_API_INPUT_OPTS:
            if not sep:
                inline = tokens[index] if index < len(tokens) else ""
                index += 1
            body = _read_body_file(inline, cwd)
            if body is None:
                return endpoint or "gh api --input (unreadable body)"
            token = body
        elif name in GH_API_FIELD_OPTS:
            if not sep:
                token = tokens[index] if index < len(tokens) else ""
                index += 1
            else:
                token = inline
            token = _at_file_text(token, cwd)
            if token is None:
                return endpoint or "gh api field (unreadable body)"
        else:
            token = _at_file_text(token, cwd)
            if token is None:
                return endpoint or "gh api (unreadable body)"
        if PULL_MERGE_PATH.search(token) or MERGE_MUTATION.search(token):
            if MERGE_MUTATION.search(token):
                return f"{endpoint or 'graphql'} mergePullRequest".strip()
            return endpoint or token
    return ""


def _pr_merge_endpoint(tokens: list[str], cwd: str, segment: str = "") -> str:
    """Endpoint/trigger for a PR merge command, or "" when it is not one."""
    if _gh_words(tokens)[:2] == ["pr", "merge"]:
        return "gh pr merge"
    return _gh_api_merge(tokens, cwd, segment)


def _deny_pr_merge(
    tokens: list[str], event: dict, rules: dict, cwd: str, segment: str = ""
) -> bool:
    if not rules.get("deny_pr_merge_non_lead", True):
        return False
    if not _pr_merge_endpoint(tokens, cwd, segment):
        return False
    agent = str(event.get("agent") or "").strip()
    return agent not in rules.get("lead_agents", [])


# `gh pr review` boolean flags: -a/--approve and -r/--request-changes fail on a
# self-authored PR; both accept `--flag=false` through pflag.
PR_REVIEW_STATE_FLAGS = {"--approve", "--request-changes", "-a", "-r"}


def _pr_self_review_flag(tokens: list[str]) -> bool:
    """True when a ``gh pr review`` call asks for a formal approve/changes state."""
    if _gh_words(tokens)[:2] != ["pr", "review"]:
        return False
    for token in tokens:
        if not token.startswith("-") or token == "-":
            continue
        name, sep, value = token.partition("=")
        if name in PR_REVIEW_STATE_FLAGS:
            if sep and value.strip().lower() in {"false", "0", "no", "off"}:
                continue
            return True
        if not token.startswith("--") and any(
            short in token[1:] for short in ("a", "r")
        ):
            return True
    return False


def _deny_pr_self_review(tokens: list[str], rules: dict) -> bool:
    return bool(rules.get("deny_pr_self_review", True)) and _pr_self_review_flag(tokens)


def _pr_merge_reason(event: dict, rules: dict, endpoint: str = "") -> str:
    agent = str(event.get("agent") or "supervisor")
    leads = ", ".join(rules.get("lead_agents", [])) or "the lead agent"
    via = f" via {endpoint}" if endpoint and endpoint != "gh pr merge" else ""
    return (
        f"agent {agent!r} may not merge a pull request{via} (lead agents:"
        f" {leads}); open the PR and hand it to the lead"
    )


CONTRACT_SEC3 = "docs/behaviour-contract.md sec 3 Guard rules"


class Rule:
    """One named guard rule: stable id, config key, matcher and reason."""

    __slots__ = ("rule", "contract", "check", "config_key", "matcher", "reason")

    def __init__(
        self,
        rule: str,
        contract: str,
        check,
        *,
        config_key: str = "",
        reason: str = "",
    ):
        self.rule = rule
        self.contract = contract
        self.check = check
        self.config_key = config_key or f"tool_guards.{rule}"
        self.matcher = check
        self.reason = reason


def _rule_create_existing(event: dict, rules: dict) -> dict | None:
    """Contract sec 3: ``deny_create_existing_path`` (SI-110)."""
    if str(event.get("tool") or "") not in CREATE_TOOL_NAMES:
        return None
    return _create_existing_path_denial(event, rules)


def _rule_create_result_checkpoint(event: dict, rules: dict) -> dict | None:
    """Contract sec 3: result.json checkpoint variant (SI-070/SI-197)."""
    if str(event.get("tool") or "") not in CREATE_TOOL_NAMES:
        return None
    denial = _create_existing_path_denial(event, rules)
    if denial is None or denial.get("rule") != RULE_CREATE_RESULT_CHECKPOINT:
        return None
    return denial


def _rule_kill_non_numeric_pid(text: str, rules: dict) -> dict | None:
    """Contract sec 3: ``deny_kill_non_numeric_pid`` (SI-112)."""
    if not rules.get(RULE_KILL_NON_NUMERIC_PID, True):
        return None
    bad_pid = _kill_preflight(text)
    if not bad_pid:
        return None
    shown = bad_pid if len(bad_pid) <= 80 else bad_pid[:77] + "..."
    return _denial(
        rules,
        RULE_KILL_NON_NUMERIC_PID,
        _kill_reason(shown),
    )


def _rule_copilot_env_write(text: str, rules: dict) -> dict | None:
    """Contract sec 3: ``deny_copilot_env_write`` (PR #1119)."""
    writer = _copilot_env_write(text, rules)
    if not writer:
        return None
    return _denial(
        rules,
        RULE_COPILOT_ENV,
        f"{writer} into copilot.env is forbidden: the file selects the CLI"
        " for every lane and the write(copilot.env) --deny-tool rule does not"
        " cover shell redirection. Selection is operator-only: ask the"
        " operator to change it, or for a policy change",
    )


def _rule_shadowed_program(
    text: str, rules: dict, current: str
) -> dict | None:
    """Contract sec 3: ``deny_shadowed_program`` (SI-248, default off)."""
    return _shadowed_program_decision(text, rules, current)


def _rule_bash_read(
    text: str, rules: dict, current: str
) -> tuple[dict | None, list[dict]]:
    """Contract sec 3: ``deny_bash_read`` / read routing (SI-171/172/186)."""
    routed: list[dict] = []
    if not rules.get("deny_bash_read", True):
        return None, routed
    for segment, _separator in _text_segments(text):
        route = _bash_read_route(segment, rules)
        if route is not None:
            routed.append(route)
            continue
        bash_read = _bash_read_denial(segment, rules, current)
        if bash_read is not None:
            return bash_read, routed
    return None, routed


def _rule_send_operator(text: str, rules: dict) -> dict | None:
    """Contract sec 3: ``deny_send_operator`` (SI-104)."""
    if not rules.get(RULE_SEND_OPERATOR, True):
        return None
    for segment, _separator in _text_segments(text):
        tokens = _tokens(segment.strip())
        if not tokens:
            continue
        head = tokens[0]
        if head != "agentsctl" and not head.endswith("/agentsctl"):
            continue
        denial = _send_operator_denial(tokens, rules)
        if denial is not None:
            return denial
    return None


def _rule_guard_approve(text: str, rules: dict) -> dict | None:
    """Contract sec 3: ``deny_guard_approve`` (SI-245)."""
    if not rules.get(RULE_GUARD_APPROVE, True):
        return None
    for segment, _separator in _text_segments(text):
        tokens = _tokens(segment.strip())
        if not tokens:
            continue
        head = tokens[0]
        if head != "agentsctl" and not head.endswith("/agentsctl"):
            continue
        denial = _guard_approve_denial(tokens, rules)
        if denial is not None:
            return denial
    return None


def _rule_outbound_secrets(text: str, rules: dict, current: str) -> dict | None:
    """Contract sec 3: ``deny_outbound_secrets`` (SI-100)."""
    if not rules.get("deny_outbound_secrets", True):
        return None
    outbound = _outbound_secret(text, current, time.monotonic() + FILL_SCAN_SECONDS)
    if outbound is None:
        return None
    label, klass, path = outbound
    if klass is None:
        return _denial(
            rules,
            RULE_OUTBOUND_SECRETS,
            _outbound_uninspectable_reason(label, path),
        )
    return _denial(rules, RULE_OUTBOUND_SECRETS, f"{label} carries a {klass}")


def _rule_git_and_gh(
    text: str, event: dict, rules: dict, current: str, root: str
) -> dict | None:
    """Contract sec 3: git in org root, force push, commit secrets, gh PR rules."""
    for segment, separator in _text_segments(text):
        if separator is not None and separator not in SEQUENTIAL_SEPARATORS:
            # A pipeline element or background job runs in a subshell, so a
            # ``cd`` before it does not apply to it.
            current = str(event.get("cwd") or "")
        tokens = _tokens(segment.strip())
        if not tokens:
            continue
        head = tokens[0]
        if head == "cd" and len(tokens) > 1:
            target = tokens[1]
            current = (
                target
                if os.path.isabs(os.path.expanduser(target))
                else os.path.join(current or ".", target)
            )
            continue
        if head != "git" and not head.endswith("/git"):
            if head != "gh" and not head.endswith("/gh"):
                continue
            endpoint = _pr_merge_endpoint(tokens, current, segment)
            if endpoint and _deny_pr_merge(tokens, event, rules, current, segment):
                return _denial(
                    rules, RULE_PR_MERGE, _pr_merge_reason(event, rules, endpoint)
                )
            if _deny_pr_self_review(tokens, rules):
                return _denial(rules, RULE_PR_SELF_REVIEW, PR_SELF_REVIEW_REASON)
            continue

        args = tokens[1:]
        git_dir, subcommand, rest = _git_target(args, current)
        if not subcommand:
            continue
        if (
            rules.get("deny_force_push", True)
            and subcommand == "push"
            and _force_push(rest)
        ):
            return _denial(
                rules,
                RULE_FORCE_PUSH,
                FORCE_PUSH_REASON,
            )
        if subcommand in rules.get("deny_git_in_org_root", []) and _same_dir(
            git_dir, root
        ):
            return _denial(
                rules,
                RULE_GIT_IN_ORG_ROOT,
                f"git {subcommand} is forbidden in the org root ({root});"
                " create a private worktree with `./agentsctl worktree private` first",
            )
        if subcommand == "commit" and rules.get("deny_outbound_secrets", True):
            klass = _secret_class(_commit_added_text(git_dir, rest))
            if klass:
                return _denial(
                    rules,
                    RULE_OUTBOUND_SECRETS,
                    f"staged commit diff carries a {klass}",
                )
    return None


def _no_git_gh_rule(rule_id: str, text: str, event: dict, rules: dict, current: str, root: str):
    """Rule-specific wrapper for the metadata table (evaluate uses the ordered scan)."""
    for segment, separator in _text_segments(text):
        if separator is not None and separator not in SEQUENTIAL_SEPARATORS:
            current = str(event.get("cwd") or "")
        tokens = _tokens(segment.strip())
        if not tokens:
            continue
        head = tokens[0]
        if head == "cd" and len(tokens) > 1:
            target = tokens[1]
            current = (
                target
                if os.path.isabs(os.path.expanduser(target))
                else os.path.join(current or ".", target)
            )
            continue
        if head != "gh" and not head.endswith("/gh"):
            if head != "git" and not head.endswith("/git"):
                continue
            args = tokens[1:]
            git_dir, subcommand, rest = _git_target(args, current)
            if not subcommand:
                continue
            if rule_id == "deny_force_push" and (
                rules.get("deny_force_push", True)
                and subcommand == "push"
                and _force_push(rest)
            ):
                return _denial(
                    rules, RULE_FORCE_PUSH,
                    FORCE_PUSH_REASON,
                )
            if rule_id == "deny_git_in_org_root" and (
                subcommand in rules.get("deny_git_in_org_root", [])
                and _same_dir(git_dir, root)
            ):
                return _denial(
                    rules, RULE_GIT_IN_ORG_ROOT,
                    f"git {subcommand} is forbidden in the org root ({root});"
                    " create a private worktree with `./agentsctl worktree private` first",
                )
            continue
        if rule_id == "deny_pr_merge_non_lead":
            endpoint = _pr_merge_endpoint(tokens, current, segment)
            if endpoint and _deny_pr_merge(
                tokens, event, rules, current, segment
            ):
                return _denial(
                    rules, RULE_PR_MERGE, _pr_merge_reason(event, rules, endpoint)
                )
        if rule_id == "deny_pr_self_review" and _deny_pr_self_review(tokens, rules):
            return _denial(rules, RULE_PR_SELF_REVIEW, PR_SELF_REVIEW_REASON)
    return None


def _rule(rule_id: str, check, config_key: str, reason: str, cite: str) -> Rule:
    return Rule(
        rule_id,
        f"{CONTRACT_SEC3} ({cite})",
        check,
        config_key=config_key,
        reason=reason,
    )


PRE_BASH_RULES = (
    _rule(
        RULE_KILL_NON_NUMERIC_PID,
        lambda event, text, rules, current, root: _rule_kill_non_numeric_pid(
            text, rules
        ),
        "tool_guards.deny_kill_non_numeric_pid",
        "kill operand is not a numeric PID; capture the numeric PID in a"
        " separate call (e.g. pgrep -f ... or write/read a pidfile) and"
        " pass the number, or assign it in the same script (pid=$! or"
        " pid=$(cat <pidfile>))",
        "deny_kill_non_numeric_pid, SI-112",
    ),
    _rule(
        RULE_COPILOT_ENV,
        lambda event, text, rules, current, root: _rule_copilot_env_write(
            text, rules
        ),
        "tool_guards.deny_copilot_env_write",
        "writes into copilot.env are forbidden; selection is operator-only",
        "deny_copilot_env_write, PR #1119",
    ),
    _rule(
        RULE_SHADOWED_PROGRAM,
        lambda event, text, rules, current, root: _rule_shadowed_program(
            text, rules, current
        ),
        "tool_guards.deny_shadowed_program"
        " (witnessed_programs, trusted_program_dirs)",
        "bare program resolves inside an agent-writable tree or outside"
        " trusted system dirs and is not pinned in witnessed_programs",
        "deny_shadowed_program, SI-248",
    ),
)

POST_BASH_READ_RULES = (
    _rule(
        RULE_SEND_OPERATOR,
        lambda event, text, rules, current, root: _rule_send_operator(
            text, rules
        ),
        "tool_guards.deny_send_operator",
        SEND_OPERATOR_REASON,
        "deny_send_operator, SI-104",
    ),
    _rule(
        RULE_GUARD_APPROVE,
        lambda event, text, rules, current, root: _rule_guard_approve(
            text, rules
        ),
        "tool_guards.deny_guard_approve",
        GUARD_APPROVE_REASON,
        "deny_guard_approve, SI-245",
    ),
)

RULES = (
    _rule(
        RULE_CREATE_EXISTING_PATH,
        _rule_create_existing,
        "tool_guards.deny_create_existing_path",
        "create targets an existing path; use edit to change an existing"
        " file (create is for a new path)",
        "deny_create_existing_path, SI-110",
    ),
    _rule(
        RULE_CREATE_RESULT_CHECKPOINT,
        _rule_create_result_checkpoint,
        "tool_guards.deny_create_existing_path",
        "create targets this run's own pre-created result.json checkpoint;"
        " write the final result with edit",
        "deny_create_existing_path; checkpoint rule deny_create_result_checkpoint, SI-070/SI-197",
    ),
    *PRE_BASH_RULES,
    _rule(
        RULE_BASH_READ,
        lambda event, text, rules, current, root: _rule_bash_read(
            text, rules, current
        )[0],
        "tool_guards.deny_bash_read"
        " (read_cap_bytes, bash_read_verbs, allow_bash_read)",
        "bash read verb is denied before it runs; use view with view_range"
        " or grep -n, or the SI-171 capped route",
        "deny_bash_read, SI-171/SI-172/SI-186",
    ),
    *POST_BASH_READ_RULES,
    _rule(
        RULE_OUTBOUND_SECRETS,
        lambda event, text, rules, current, root: _rule_outbound_secrets(
            text, rules, current
        ),
        "tool_guards.deny_outbound_secrets",
        "outbound body carries a token-shaped secret",
        "deny_outbound_secrets, SI-100",
    ),
    _rule(
        RULE_FORCE_PUSH,
        lambda event, text, rules, current, root: _no_git_gh_rule(
            RULE_FORCE_PUSH, text, event, rules, current, root
        ),
        "tool_guards.deny_force_push",
        FORCE_PUSH_REASON,
        "deny_force_push, SI-085",
    ),
    _rule(
        RULE_GIT_IN_ORG_ROOT,
        lambda event, text, rules, current, root: _no_git_gh_rule(
            RULE_GIT_IN_ORG_ROOT, text, event, rules, current, root
        ),
        "tool_guards.deny_git_in_org_root",
        "git commit/checkout/switch is forbidden in the org root;"
        " create a private worktree first",
        "deny_git_in_org_root, SI-085",
    ),
    _rule(
        RULE_PR_MERGE,
        lambda event, text, rules, current, root: _no_git_gh_rule(
            RULE_PR_MERGE, text, event, rules, current, root
        ),
        "tool_guards.deny_pr_merge_non_lead (plus lead_agents)",
        "non-lead agent may not merge a pull request; open the PR and"
        " hand it to the lead",
        "deny_pr_merge_non_lead, SI-085",
    ),
    _rule(
        RULE_PR_SELF_REVIEW,
        lambda event, text, rules, current, root: _no_git_gh_rule(
            RULE_PR_SELF_REVIEW, text, event, rules, current, root
        ),
        "tool_guards.deny_pr_self_review",
        PR_SELF_REVIEW_REASON,
        "deny_pr_self_review, PR #1001",
    ),
)

def approval_digest(event: dict) -> str:
    """Canonical args digest used by one-shot operator approval tokens."""
    arguments = event.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            pass
    elif arguments is None:
        arguments = {}
    try:
        blob = json.dumps(
            arguments,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
    except Exception:
        blob = repr(arguments)
    digest = hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()
    return f"sha256:{digest}"


def _approval_token_expired(token: dict, now: float) -> bool:
    expires = token.get("expires_ts")
    if isinstance(expires, (int, float)) and not isinstance(expires, bool):
        return float(expires) <= now
    raw = token.get("expires_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) <= now
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = time.strptime(raw.strip(), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
        return calendar.timegm(parsed) <= now
    return False


def approval_decision(
    event: dict,
    decision: dict,
    tokens: list[dict],
    now: float | None = None,
) -> dict | None:
    """Pure one-shot approval match: never consumes or deletes the token.

    The host guard owns the atomic claim of a matching ``token-*.json``; this
    function only answers which decision a set of already-loaded tokens yields.
    """
    rule = str(decision.get("rule") or "").strip()
    message_id = str(event.get("message_id") or "").strip()
    if not rule or not message_id or rule == RULE_GUARD_APPROVE:
        return None
    digest = approval_digest(event)
    moment = time.time() if now is None else now
    for token in tokens or []:
        if not isinstance(token, dict):
            continue
        if _approval_token_expired(token, moment):
            continue
        token_rule = str(token.get("rule") or "").strip()
        token_digests = [
            str(token.get(key) or "").strip()
            for key in ("args_digest", "digest")
            if str(token.get(key) or "").strip()
        ]
        if (
            token_rule != rule
            or not token_digests
            or any(value != digest for value in token_digests)
        ):
            continue
        return {
            "deny": False,
            "rule": RULE_GUARD_APPROVED,
            "guard_approved": True,
            "approved": True,
            "approval_rule": rule,
            "message_id": message_id,
            "reason": f"one-shot operator approval consumed for {rule}",
        }
    return None


MECHANISMS = (
    {
        "mechanism": "read_routing",
        "rule": RULE_GUARD_ROUTED,
        "config_key": "tool_guards.deny_bash_read"
        " (read_cap_bytes, bash_read_verbs, allow_bash_read)",
        "matcher": _bash_read_route,
        "reason": (
            "bash read verb is routed to the SI-171 per-verb cap with a"
            " head/tail spill instead of denying"
        ),
        "contract": "docs/behaviour-contract.md sec 3 Read routing"
        " (SI-171, SI-186)",
        "handled_by_engine": True,
        "owner": "system/agentsctl/guard_rules.py",
    },
    {
        "mechanism": "one_shot_approval",
        "rule": RULE_GUARD_APPROVED,
        "config_key": "tool_guards.deny_guard_approve"
        " (approval tokens live under runtime/approvals)",
        "matcher": approval_decision,
        "reason": (
            "a matching unexpired operator token allows one denied call with"
            " rule guard_approved; the host guard consumes it atomically"
        ),
        "contract": "docs/behaviour-contract.md sec 3 One-shot approval"
        " (SI-245)",
        "handled_by_engine": True,
        "owner": "system/hooks/guard-tool.py (token consume),"
        " guard_rules.approval_decision (pure match)",
    },
    {
        "mechanism": "hook_lifecycle",
        "rule": None,
        "config_key": "hooks (not tool_guards)",
        "matcher": "system/agentsctl/hooks.py:HOOK_EVENTS",
        "reason": (
            "not a guard deny rule: hooks receive event JSON on stdin with a"
            " timeout and deny only on exit 0 or on_failure: block"
        ),
        "contract": "docs/behaviour-contract.md sec 3 Hook lifecycle"
        " (SI-016, SI-165, SI-220, SI-243)",
        "handled_by_engine": False,
        "owner": "system/agentsctl/hooks.py",
    },
    {
        "mechanism": "settle_parent",
        "rule": None,
        "config_key": "hooks.run.end (not tool_guards)",
        "matcher": "system/hooks/settle-parent.py",
        "reason": (
            "not a guard deny rule: the first run.end hook settles a"
            " needs_input parent when a human reply answers it"
        ),
        "contract": "docs/behaviour-contract.md sec 3 Run end settles"
        " completed parents automatically (human 2026-12-18"
        " msg_179756154729129b774)",
        "handled_by_engine": False,
        "owner": "system/hooks/settle-parent.py",
    },
)


def evaluate(
    event: dict,
    rules: dict | None = None,
    config: dict | None = None,
) -> dict | None:
    """Side-effect-free decision for ``event`` given rules or parsed config.

    Returns ``None`` to allow or the JSON denial/route decision object. It
    never writes files, records events, writes pending approvals or consumes
    an approval token; the current host guard keeps those side effects.
    """
    if rules is None:
        rules = rules_from_config(config) if config is not None else _load_rules()
    tool = str(event.get("tool") or "")
    create = _rule_create_existing(event, rules)
    if create is not None:
        return create
    text = _command_text(event)
    if not text.strip():
        return None
    if (
        "git" not in text
        and "gh" not in text
        and "agentsctl" not in text
        and tool not in {"shell", "bash", "run"}
    ):
        return None
    root = _org_root(rules)
    current = str(event.get("cwd") or "")
    routed: list[dict] = []
    if tool in {"shell", "bash", "run"}:
        for rule in PRE_BASH_RULES:
            decision = rule.check(event, text, rules, current, root)
            if decision is not None:
                return decision
        bash_read, routed = _rule_bash_read(text, rules, current)
        if bash_read is not None:
            return bash_read
        for rule in POST_BASH_READ_RULES:
            decision = rule.check(event, text, rules, current, root)
            if decision is not None:
                return decision
    outbound = _rule_outbound_secrets(text, rules, current)
    if outbound is not None:
        return outbound
    git_decision = _rule_git_and_gh(text, event, rules, current, root)
    if git_decision is not None:
        return git_decision
    if routed:
        first = routed[0]
        verbs_text = ", ".join(item["verb"] for item in routed)
        reason = (
            f"bash read verb {verbs_text} routed to the SI-171 per-verb cap"
            f" ({first['cap']} bytes with a head/tail spill) instead of denying"
        )
        decision = {
            "deny": False,
            "rule": RULE_GUARD_ROUTED,
            "routed": True,
            "guard_routed": True,
            "route": ROUTE_CAPPED,
            "verb": first["verb"],
            "cap": first["cap"],
            "reason": reason,
        }
        if len(routed) > 1:
            decision["verbs"] = [item["verb"] for item in routed]
        return decision
    return None
