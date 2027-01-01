#!/usr/bin/env python3
"""Deny-with-reason tool guard for the ``tool.pre`` hook (SI-085).

Reads one hook event as JSON on stdin. Rules live in ``system/config/org.json``
under the optional top-level ``tool_guards`` object::

    "tool_guards": {
      "deny_git_in_org_root": ["commit", "checkout", "switch"],
      "deny_force_push": true,
      "deny_pr_merge_non_lead": true,
      "deny_pr_self_review": true,
      "deny_outbound_secrets": true,
      "deny_copilot_env_write": true,
      "deny_create_existing_path": true,
      "deny_kill_non_numeric_pid": true,
      "deny_send_operator": true,
      "deny_shadowed_program": false,
      "lead_agents": ["main", "pm"]
    }

A denied call prints one JSON object to stdout and exits 0::

    {"deny": true, "rule": "deny_git_in_org_root",
     "reason": "git commit is forbidden in the shared checkout"}

The runner turns that into a ``tool.denied`` trace event and hands the reason to
the agent as the tool error. ``rule`` is the stable id this decision used, so
``agentsctl metrics`` can group denials without parsing the reason text (SI-099).
Anything else is an allow: the guard prints nothing and exits 0. Every failure
path (missing config, bad stdin, unexpected tool shape) also exits 0, because a
crashed guard must never block an org run by default. Configure the hook entry
with ``on_failure: "block"`` (SI-165) to make a non-zero exit, timeout or
unparsable stdout deny the tool call with the hook error as its reason.

``tool_guards.hints`` optionally maps a rule id to one line of guidance that is
appended to that rule's reason as ``<reason> (hint: ...)``. A rule with no hint
(no ``hints`` key, or no entry for it) emits exactly the pre-SI-099 reason::

    "tool_guards": {
      "deny_force_push": true,
      "hints": {"deny_force_push": "open a new branch instead of rewriting one"}
    }

Rule scope:
  * git commit/checkout/switch run *in the shared checkout* (any target equal to
    or nested under the org root, via the run cwd, ``cd``, ``git -C``, or a
    symlink to the root). Nested checkouts with their own ``.git`` (private
    worktrees) are allowed, so agents can still commit their own branch.
  * any ``git push`` carrying ``--force``, ``-f`` or ``--force-with-lease``.
  * merging a pull request from an agent outside ``lead_agents`` (merges belong
    to the lead under project policy). ``gh pr merge`` is one route; the
    ``gh api`` REST merge endpoint (``.../pulls/<n>/merge``) and the GraphQL
    ``mergePullRequest`` mutation are matched too, so a non-lead cannot merge
    by switching subcommands.
  * ``gh pr review`` carrying ``--approve`` (``-a``) or ``--request-changes``
    (``-r``): every agent authenticates as the PR author, so GitHub rejects those
    states with HTTP 422. The reason names the working replacement
    (``--comment`` with a ``Verdict:`` marker) so the agent never reports it as
    a blocked approval.
  * a shell write into ``copilot.env`` (redirect, ``tee``, ``cp``/``mv``/``install``,
    in-place ``sed``/``perl``, ``dd of=``, ``rm``). That file selects the CLI for
    every lane; ``write(copilot.env)`` is a ``--deny-tool`` rule and a redirect
    never goes through it (2026-12-04). Reads stay allowed. An interpreter can
    still write the file -- this is a tripwire for the shell routes, not a
    filesystem boundary.
  * a ``create`` call whose target path already exists (SI-110): the file is
    there, so the whole tool call would fail and burn a turn. The reason names
    ``edit``; a new path is allowed, and so is any other edit tool. The run's
    own ``result.json`` (the event's ``result_path``) is a pre-created
    supervisor checkpoint (SI-070/SI-197): its denial uses
    ``deny_create_result_checkpoint`` and names the checkpoint explicitly.
  * a bash read verb (SI-172, SI-186): ``sed -n``, ``grep``, ``tail``,
    ``head`` and ``cat`` on a shell/bash tool. When SI-171's per-verb cap is
    active (``tool_guards.read_cap_bytes`` > 0 and the verb's
    ``limits.context_max_bytes_by_verb`` entry is not 0), a safe, parseable
    read is allowed through and the guard returns a ``guard_routed`` decision
    (``deny: false``) so the trace and metrics record the route and the
    SI-171 cap returns bounded head/tail with a spill. Unsafe or unparseable
    forms, and a disabled cap, keep the existing ``deny_bash_read`` denial
    with its one-line ``view``/``view_range`` hint. ``deny_bash_read: false``
    turns the guard off; ``tool_guards.allow_bash_read: true`` or
    ``AGENTS_ALLOW_BASH_READ=1`` is the deliberate broad-read escape.
    In-place ``sed -i``, write redirects and non-read commands are untouched.
  * a ``kill`` whose operand is not a numeric PID (SI-112): ``kill $PID``,
    ``kill $(pgrep -f x)`` and job specs (``%1``) expand at run time and can
    signal the wrong process. The reason asks for a numeric PID. A literal
    number, with or without signal flags, passes.
  * a bare shell program name whose PATH resolution lands inside an
    agent-writable tree (the checkout, ``.venv/bin``, ``node_modules/.bin``,
    ``~/.local/bin``) or outside trusted system directories (SI-248), unless
    the file identity is pinned in ``tool_guards.witnessed_programs``. Off by
    default: ``deny_shadowed_program`` is ``false``/absent (current allow),
    ``"warning"`` (warning-audit: allow and trace the rule and resolved path
    only, never env values) or ``true``/``"enforce"`` (deny). Explicit
    relative/absolute paths, shell builtins and non-enumerable forms keep the
    existing rules. ``trusted_program_dirs`` overrides the trusted system
    directories; ``witnessed_programs`` pins a path to its sha256 digest.
  * ``agentsctl send --operator`` or ``--from human`` from an agent shell
    (SI-104): the operator marker is human-only, because it certifies a human
    answer and closes a question gate. Only the human keyboard or the panel
    answer endpoint may set it; agents send as ``--from <agent>``. The panel
    endpoint enqueues in-process and is not touched. Disable with
    ``tool_guards.deny_send_operator: false``.
  * ``agentsctl guard approve --operator`` from an agent shell (SI-245): the
    operator marker on one-shot approval is human-only, so an agent may not
    approve its own blocked call. Disable with
    ``tool_guards.deny_guard_approve: false``.
  * a denied call also writes a best-effort pending record
    ``runtime/approvals/<message_id>/pending-<rule>.json`` (tool, canonical
    args digest, rule, ts, run id). The human runs ``agentsctl guard approve
    <message-id> --rule <rule> --operator`` to turn that pending entry into a
    one-use token; a retried call with the same rule and args digest consumes
    the token atomically and is allowed with a ``guard_approved`` decision.
    Expired, malformed or mismatched tokens never allow a call, and no token
    keeps the ordinary denial. State lives only under ``runtime/approvals``.
  * an outbound write whose content carries a high-confidence secret shape: the
    added lines of a ``git commit`` diff (staged, plus unstaged under ``-a``),
    the ``--body``/``--body-file`` of ``gh pr create``/``gh pr edit``, and the
    body of ``./agentsctl outbox send``. Shapes are ``ghp_``/``github_pat_``
    GitHub tokens, ``sk-`` OpenAI keys, ``AKIA``/``ASIA`` AWS keys and
    upper-case PASS-family environment assignments. The reason names the class only and
    never echoes the secret; a false positive is a one-line disable with
    ``tool_guards.deny_outbound_secrets: false``.

Global options are skipped before the subcommand is read, so ``git -c k=v commit``
and ``gh --repo o/r pr merge`` are matched like their bare forms.

The org root defaults to this hook's cwd (the runner runs hooks there) and can
be pinned with ``AGENTS_ORG_ROOT``. Stdlib only, no network.

The legacy rule engine (``evaluate`` and its helpers) lives in
:mod:`agentsctl.guard_legacy` after the Track 4 Step 1b pre-split; this
hook is the stdin/stdout adapter and keeps rule loading, approval side
effects and the ``AGENTS_GUARD_ENGINE_V2`` router until the retirement PR.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

_SYSTEM_DIR = Path(__file__).resolve().parents[1]
if str(_SYSTEM_DIR) not in sys.path:
    sys.path.insert(0, str(_SYSTEM_DIR))

from agentsctl import guard_legacy  # noqa: E402
from agentsctl.guard_legacy import (  # noqa: E402
    DEFAULTS,
    RULE_BASH_READ,
    RULE_GUARD_APPROVE,
    RULE_HINTS,
    RULE_SHADOWED_PROGRAM,
    SHADOWED_PROGRAM_MODES,
    _org_root,
)


RULE_GUARD_APPROVED = "guard_approved"
APPROVALS_DIRNAME = "approvals"


def _config_path() -> Path:
    configured = (os.environ.get("AGENTS_ORG_CONFIG") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"


def _apply_expansion_profile(rules: dict) -> dict:
    """Apply the opt-in shadow expansion profile caps; baseline on any error."""
    try:
        system_dir = Path(__file__).resolve().parents[1]
        if str(system_dir) not in sys.path:
            sys.path.insert(0, str(system_dir))
        from agentsctl import expansion_profile

        return expansion_profile.effective_tool_guards(rules)
    except Exception:
        return rules


def _load_rules() -> dict:
    rules = dict(DEFAULTS)
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _apply_expansion_profile(rules)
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
    return _apply_expansion_profile(rules)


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


def _approval_root(rules: dict) -> Path | None:
    root = _org_root(rules)
    if not root:
        return None
    return Path(root) / "runtime" / APPROVALS_DIRNAME


def _approval_message_dir(base: Path, message_id: str) -> Path | None:
    if (
        not message_id
        or message_id in {".", ".."}
        or "/" in message_id
        or "\\" in message_id
    ):
        return None
    return base / message_id


def _rule_filename(rule: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", rule)


def _approval_digest(event: dict) -> str:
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


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_pending(event: dict, decision: dict, rules: dict) -> None:
    """Best-effort pending record for a denied call (SI-245). Never raises."""
    try:
        rule = str(decision.get("rule") or "").strip()
        message_id = str(event.get("message_id") or "").strip()
        if not rule or not message_id or rule == RULE_GUARD_APPROVE:
            return
        base = _approval_root(rules)
        if base is None:
            return
        folder = _approval_message_dir(base, message_id)
        if folder is None:
            return
        digest = _approval_digest(event)
        folder.mkdir(parents=True, exist_ok=True)
        record = {
            "message_id": message_id,
            "run_id": str(event.get("run_id") or ""),
            "tool": str(event.get("tool") or ""),
            "rule": rule,
            "args_digest": digest,
            "digest": digest,
            "ts": _utc_now(),
        }
        target = folder / f"pending-{_rule_filename(rule)}.json"
        temp = folder / f".{target.name}.{os.getpid()}.tmp"
        temp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        os.replace(temp, target)
    except Exception:
        return


def _token_expired(token: dict, now: float) -> bool:
    expires = token.get("expires_ts")
    if isinstance(expires, (int, float)) and not isinstance(expires, bool):
        if float(expires) <= now:
            return True
    raw = token.get("expires_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if float(raw) <= now:
            return True
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = time.strptime(raw.strip(), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
        if calendar.timegm(parsed) <= now:
            return True
    return False


def _consume_approval(event: dict, decision: dict, rules: dict) -> dict | None:
    """Consume one matching active token; None leaves the call denied."""
    try:
        rule = str(decision.get("rule") or "").strip()
        message_id = str(event.get("message_id") or "").strip()
        if not rule or not message_id or rule == RULE_GUARD_APPROVE:
            return None
        base = _approval_root(rules)
        if base is None:
            return None
        folder = _approval_message_dir(base, message_id)
        if folder is None or not folder.is_dir():
            return None
        digest = _approval_digest(event)
        now = time.time()
        for path in sorted(folder.glob("token-*.json")):
            try:
                token = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if not isinstance(token, dict):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if _token_expired(token, now):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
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
            claimed = path.with_name(
                f".{path.name}.claimed-{os.getpid()}-{time.time_ns()}"
            )
            try:
                os.replace(path, claimed)
            except OSError:
                continue
            try:
                claimed.unlink()
            except OSError:
                pass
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
    except Exception:
        return None


def evaluate(event: dict) -> dict | None:
    """Legacy guard decision; the engine lives in :mod:`agentsctl.guard_legacy`."""
    return guard_legacy.evaluate(event, _load_rules)


ROUTER_FLAG = "AGENTS_GUARD_ENGINE_V2"
ROUTER_MODES = frozenset(
    {"shadow", "audit", "warn", "warning", "on", "true", "1", "yes", "enforce"}
)
ROUTER_ON_MODES = frozenset({"on", "true", "1", "yes", "enforce"})


def _record_router_fallback(event: dict, exc: BaseException) -> None:
    """Best-effort on-mode fallback receipt; never raises or changes the answer."""
    try:
        from agentsctl import shadow

        root = (os.environ.get("AGENTS_ORG_ROOT") or "").strip() or os.getcwd()
        shadow.record_router_fallback(
            root or None,
            router="guard",
            shadow_stage="guard_engine_v2",
            error=type(exc).__name__,
            agent=str(event.get("agent") or ""),
        )
    except Exception:
        return


def _routed_evaluate(event: dict) -> dict | None:
    """Default-off router flag: off keeps this guard as the only decider."""
    raw = (os.environ.get(ROUTER_FLAG) or "").strip().lower()
    if raw not in ROUTER_MODES:
        return evaluate(event)
    cache: list[dict | None] = []

    def legacy(_event: dict) -> dict | None:
        if not cache:
            cache.append(evaluate(event))
        return cache[0]

    try:
        system_dir = Path(__file__).resolve().parents[1]
        if str(system_dir) not in sys.path:
            sys.path.insert(0, str(system_dir))
        from agentsctl import guard_router

        return guard_router.decide(event, legacy)
    except Exception as exc:
        if raw in ROUTER_ON_MODES:
            _record_router_fallback(event, exc)
        return legacy(event)


def main() -> None:
    try:
        event = json.loads(sys.stdin.read() or "{}")
        if not isinstance(event, dict):
            return
        decision = _routed_evaluate(event)
        if decision is not None:
            if decision.get("deny") and not decision.get("routed"):
                rules = _load_rules()
                approved = _consume_approval(event, decision, rules)
                if approved is not None:
                    print(json.dumps(approved, ensure_ascii=False))
                    return
                _write_pending(event, decision, rules)
            print(json.dumps(decision, ensure_ascii=False))
    except Exception:
        return


if __name__ == "__main__":
    main()
