"""Shape-only guard for the agent's ``result.json``.

Only the fields the supervisor cannot work without are fatal:

* ``status`` is a non-empty string in :data:`STATUSES`
* ``summary`` is a non-empty string

Everything else is *lenient*: a malformed optional field does not fail a whole
run. :func:`validate_result` returns only the fatal errors (the caller offers
one repair attempt, then records why the run was rejected).
:func:`shape_warnings` returns the optional-field problems the loader will drop
or coerce; the caller records them as ``result_lint`` reasons and the run keeps
its declared status (human directive 2026-12-04: a hobby project should not
lose a run to a mis-shaped ``artifacts`` entry).

``artifacts``/``questions``/``next_actions``/``memories`` are lists when
present (missing or ``null`` means "use the default"); entries of the wrong
shape are dropped. An entry that is present but lacks ``to``/``type`` would
never enqueue, so it is named in the warnings instead of killing the run.
``recommendation`` is an optional string (the advised answer for a human
decision); a non-string is coerced like ``summary`` and named in the warnings.

SI-087 adds a separate, *warn-only* lint for artifact paths.
:func:`lint_artifacts` reports a ``type: file`` artifact (or any local-path
shaped ``url``/``path``) whose path is missing or outside the run's sandbox
roots only as a ``result_lint: ...`` reason. Status is untouched and no repair
turn is triggered.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .models import inputs_error, normalize_answer

#: SI-239: ``refs.result_schema`` may declare at most this many fields.
SCHEMA_MAX_FIELDS = 12
#: JSON-schema subset: each field maps to one of these type names.
SCHEMA_TYPES = ("string", "number", "boolean", "array", "object")
#: ``refs`` keys the declared result schema may arrive under.
SCHEMA_REF_KEYS = ("result_schema", "resultSchema")

#: ``restarted`` marks a supervisor checkpoint for a run interrupted by a
#: queued restart (the run resumes in the same session from its checkpoint).
STATUSES = ("done", "needs_input", "blocked", "failed", "handoff", "restarted")
LIST_FIELDS = ("artifacts", "questions", "next_actions", "memories")
OBJECT_LISTS = ("artifacts", "next_actions", "memories")
LOCAL_PATH_PREFIXES = ("/", "./", "../", "~/")
PR_URL_RE = re.compile(r"github\.com/([^/\s]+)/([^/\s#?]+)/pull/(\d+)")
MSG_ID_RE = re.compile(r"msg_[0-9a-z]{8,}")
LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
#: Shortest sha prefix treated as naming a commit (git's own default is 7).
SHA_PREFIX = 7

#: SI-127: repo-work ``done`` results must carry a runnable verify command.
#: The policy is advisory until ``enforce_after`` (UTC date), so the rollout
#: can watch the lint for a week before a missing command rejects a run.
VERIFY_POLICY_DEFAULTS = {
    "enabled": True,
    "mode": "advisory",
    "enforce_after": None,
}
VERIFY_ERROR = (
    'verify must name a runnable shell command for a done repo-work result'
)
VERIFY_ADVISORY = "result_lint: done repo-work result has no verify command"


def validate_result(data: Any) -> list[str]:
    """Return the *fatal* shape errors for a parsed result object.

    Only a non-object payload, a missing/unknown ``status`` and a
    missing/empty ``summary`` reject the run. Optional-field problems are
    returned by :func:`shape_warnings` instead, so one malformed artifact or
    action cannot lose the work the run actually did.
    """
    if not isinstance(data, dict):
        return ["result must be a JSON object"]

    errors: list[str] = []

    status = data.get("status")
    if not isinstance(status, str) or not status.strip():
        errors.append("status must be a non-empty string")
    elif status.strip().lower() not in STATUSES:
        errors.append(
            f"status must be one of {', '.join(STATUSES)} (got {status.strip()!r})"
        )

    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        errors.append("summary must be a non-empty string")

    return errors


def _org_config(org) -> dict:
    """The raw org.json mapping for a policy read, best effort."""
    raw = getattr(org, "config", None)
    if isinstance(raw, dict):
        return raw
    source = getattr(org, "source", None)
    if not isinstance(source, (str, Path)):
        return {}
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def verify_policy(org=None, *, today: date | None = None) -> dict:
    """Resolve ``policies.result_verify`` (SI-127).

    Defaults to advisory; ``enforce_after`` (an ISO UTC date) flips the mode
    to enforce once the date is reached, which is the seven-day rollout.
    """
    configured = ((_org_config(org).get("policies") or {}).get("result_verify") or {})
    policy = dict(VERIFY_POLICY_DEFAULTS)
    if isinstance(configured, dict):
        for key in ("enabled", "mode", "enforce_after"):
            if configured.get(key) is not None:
                policy[key] = configured[key]
    policy["enabled"] = bool(policy.get("enabled"))
    mode = "enforce" if str(policy.get("mode") or "").strip().lower() == "enforce" else "advisory"
    raw_due = policy.get("enforce_after")
    if raw_due:
        try:
            due = date.fromisoformat(str(raw_due).strip()[:10])
        except ValueError:
            due = None
        current = today or datetime.now(timezone.utc).date()
        if isinstance(current, datetime):
            current = current.date()
        if due is not None and current >= due:
            mode = "enforce"
    policy["mode"] = mode
    return policy


def verify_command(data: Any) -> str | None:
    """The agent-supplied verify command, accepting ``"cmd"`` or ``{"command"}``."""
    if not isinstance(data, dict):
        return None
    value = data.get("verify")
    if isinstance(value, dict):
        value = value.get("command")
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def verify_cwd(data: Any) -> str | None:
    """The optional explicit cwd for ``verify`` (``verify.cwd`` or ``verify_cwd``)."""
    if not isinstance(data, dict):
        return None
    value = data.get("verify_cwd")
    verify = data.get("verify")
    if isinstance(verify, dict):
        value = verify.get("cwd") or value
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def missing_verify_for_done(data: Any) -> bool:
    """True for a ``done`` result object with no runnable verify command."""
    if not isinstance(data, dict):
        return False
    if str(data.get("status") or "").strip().lower() != "done":
        return False
    return verify_command(data) is None


def verify_required_errors(data: Any, *, repo_work: bool, enforce: bool) -> list[str]:
    """Fatal errors for a ``done`` repo-work result with no runnable verify.

    Non-repo work and non-``done`` statuses are untouched. In advisory mode the
    caller records :data:`VERIFY_ADVISORY` instead of rejecting the result.
    """
    if not repo_work or not enforce:
        return []
    return [VERIFY_ERROR] if missing_verify_for_done(data) else []


def answer_required_errors(data: Any, *, message_type: str | None) -> list[str]:
    """Fatal errors when a done ``question`` result lacks a dedicated answer.

    A genuine question requires a dedicated response; other message types may
    include ``answer`` optionally (implied question in a task). Non-done
    statuses (needs_input/blocked/failed/handoff) are never required to answer.
    """
    if str(message_type or "").strip().lower() != "question":
        return []
    if not isinstance(data, dict):
        return []
    if str(data.get("status") or "").strip().lower() != "done":
        return []
    answer, _warnings = normalize_answer(data.get("answer"))
    if answer is None:
        return [
            "answer is required for a done question result: "
            'add "answer": {"body": "..."}'
        ]
    return []


def verify_advisories(data: Any, *, repo_work: bool, policy: Mapping[str, Any] | None) -> list[str]:
    """Warn-only reasons for a missing verify during the advisory rollout."""
    resolved = policy or VERIFY_POLICY_DEFAULTS
    if not repo_work or not resolved.get("enabled") or resolved.get("mode") == "enforce":
        return []
    return [VERIFY_ADVISORY] if missing_verify_for_done(data) else []


def shape_warnings(data: Any) -> list[str]:
    """Return the warn-only problems with optional fields (never fatal).

    ``AgentResult.from_dict`` already drops or coerces every shape this
    reports, so the run keeps its result; naming the field here keeps the drop
    visible in the audit row and the delivered summary.
    """
    if not isinstance(data, dict):
        return []

    warnings: list[str] = []

    recommendation = data.get("recommendation")
    if recommendation is not None and not isinstance(recommendation, str):
        warnings.append("recommendation must be a string (coerced)")

    _answer, answer_warnings = normalize_answer(data.get("answer"))
    warnings.extend(answer_warnings)

    for field_name in LIST_FIELDS:
        value = data.get(field_name)
        if value is None:
            continue
        if not isinstance(value, list):
            warnings.append(f"{field_name} must be a list of objects (dropped)")
            continue
        for index, item in enumerate(value):
            # The published output contract documents questions as plain
            # strings, so accept both there; the other lists are object lists.
            if field_name in OBJECT_LISTS and not isinstance(item, dict):
                warnings.append(f"{field_name}[{index}] must be an object (dropped)")
            elif field_name == "questions" and not isinstance(item, (str, dict)):
                warnings.append(f"questions[{index}] must be a string (dropped)")

    memories = data.get("memories")
    if isinstance(memories, list):
        from . import memory as memory_store

        for index, item in enumerate(memories):
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            value = item.get("value")
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            problem = memory_store.fact_shape_error(key, value)
            if problem:
                warnings.append(f"memories[{index}]: {problem} (dropped)")

    actions = data.get("next_actions")
    if isinstance(actions, list):
        for index, item in enumerate(actions):
            if not isinstance(item, dict):
                continue
            to = item.get("to")
            kind = item.get("type")
            if not isinstance(to, str) or not to.strip():
                warnings.append(
                    f"next_actions[{index}].to must be a non-empty string (dropped)"
                )
            if not isinstance(kind, str) or not kind.strip():
                warnings.append(
                    f"next_actions[{index}].type must be a non-empty string (dropped)"
                )
            # Chain declarations are optional and additive: absent means the
            # pre-chain behaviour. A wrongly shaped one is named here, and the
            # enqueue pass drops only that action if its preconditions are
            # malformed (unknown msg: id or deadline), never the whole result.
            if "depends_on" in item and not isinstance(item.get("depends_on"), (list, str)):
                warnings.append(
                    f"next_actions[{index}].depends_on must be a list of "
                    "precondition strings (action dropped)"
                )
            depends_on = item.get("depends_on")
            if isinstance(depends_on, list) and any(
                not isinstance(dep, str) or not dep.strip() for dep in depends_on
            ):
                warnings.append(
                    f"next_actions[{index}].depends_on entries must be non-empty "
                    "strings (action dropped)"
                )
            if "depends_on_previous" in item and not isinstance(
                item.get("depends_on_previous"), bool
            ):
                warnings.append(
                    f"next_actions[{index}].depends_on_previous must be true or false "
                    "(action dropped)"
                )
            if "gate_deadline" in item and not isinstance(item.get("gate_deadline"), str):
                warnings.append(
                    f"next_actions[{index}].gate_deadline must be an ISO UTC string "
                    "or auto:+<n><h|d|m> (action dropped)"
                )
            # SI-221: optional typed inputs (<=12 scalar keys, <=2KB JSON).
            # Absent means the action keeps its pre-inputs payload.
            if "inputs" in item:
                problem = inputs_error(item.get("inputs"))
                if problem:
                    warnings.append(
                        f"next_actions[{index}].inputs: {problem} (action dropped)"
                    )

    return warnings


def _artifact_local_path(item: Any) -> str | None:
    """The local path an artifact claims, or None when it is not path-shaped."""
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    for key in ("url", "path"):
        value = item.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if "://" in text:
            continue
        # A ``path`` key is always local; a file artifact's url is local even
        # when written without a leading ``./``.
        if key == "path" or kind == "file" or text.startswith(LOCAL_PATH_PREFIXES):
            stripped = LINE_SUFFIX_RE.sub("", text)
            return stripped or text
    return None


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def lint_artifacts(
    data: Any, *, roots: Iterable[Path | str] = (), base: Path | str | None = None
) -> list[str]:
    """Warn-only reasons for artifacts whose local paths do not resolve.

    ``roots`` are the sandbox directories the run may read (the run workdir
    ``base`` is added as well). Relative paths resolve against every
    sandbox root, so a journal under the home root or an org citation
    resolves even when the run workdir is a project worktree. Without any
    root a relative path cannot be judged and is left alone. Never raises
    and never changes the result: the caller decides how to record the
    reasons.
    """
    if not isinstance(data, dict):
        return []
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, list):
        return []

    base_path: Path | None = None
    if base is not None:
        try:
            base_path = Path(base).expanduser().resolve()
        except (OSError, RuntimeError):
            base_path = None
    root_paths: list[Path] = []
    for raw in roots:
        try:
            resolved = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if resolved not in root_paths:
            root_paths.append(resolved)
    if base_path is not None and base_path not in root_paths:
        root_paths.append(base_path)

    reasons: list[str] = []
    for item in artifacts:
        target = _artifact_local_path(item)
        if target is None:
            continue
        try:
            claimed = Path(target).expanduser()
            if claimed.is_absolute():
                candidates = [claimed.resolve()]
            else:
                if not root_paths:
                    continue
                candidates = [(root / claimed).resolve() for root in root_paths]
        except (OSError, RuntimeError):
            reasons.append(f"result_lint: {target} does not resolve")
            continue
        existing = [path for path in candidates if path.exists()]
        if not existing:
            reasons.append(f"result_lint: {target} does not resolve")
        elif root_paths and not any(
            _is_within(path, root) for path in existing for root in root_paths
        ):
            reasons.append(f"result_lint: {target} is outside the sandbox roots")
    return reasons


def pr_artifact_refs(data: Any) -> list[dict]:
    """The GitHub PRs a result names as artifacts, deduped, in order."""
    artifacts = data.get("artifacts") if isinstance(data, dict) else None
    if not isinstance(artifacts, list):
        return []
    seen: set[tuple[str, int]] = set()
    refs: list[dict] = []
    for item in artifacts:
        if not isinstance(item, dict):
            continue
        for key in ("url", "path"):
            text = item.get(key)
            if not isinstance(text, str):
                continue
            match = PR_URL_RE.search(text)
            if not match:
                continue
            repo = f"{match.group(1)}/{match.group(2)}"
            number = int(match.group(3))
            if (repo.lower(), number) in seen:
                break
            seen.add((repo.lower(), number))
            refs.append({"repo": repo, "number": number})
            break
    return refs


def _text_fields(data: Any) -> list[str]:
    """Every free-text field an ask or an approval citation may live in."""
    if not isinstance(data, dict):
        return []
    texts: list[str] = []
    summary = data.get("summary")
    if isinstance(summary, str):
        texts.append(summary)
    for key in ("questions",):
        value = data.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    texts.append(item)
                elif isinstance(item, dict):
                    texts.extend(str(v) for v in item.values() if isinstance(v, str))
    for key in ("artifacts", "next_actions", "memories"):
        value = data.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    texts.extend(
                        str(v) for v in item.values() if isinstance(v, str)
                    )
    return texts


def _names_sha(text: str, sha: str) -> bool:
    lowered = text.lower()
    return sha[:SHA_PREFIX].lower() in lowered


def missing_deploy_asks(
    data: Any,
    *,
    deploy_targets: Sequence[Mapping[str, Any]] = (),
    pr_facts: Iterable[Mapping[str, Any]] = (),
    human_ids: Iterable[str] = (),
) -> list[dict]:
    """Deploy-branch merges in this result that carry no deploy ask.

    ``deploy_targets`` are ``{"slug", "repo", "branch"}`` rows for the
    projects that must end a merge with a deploy ask (recorded per project as
    ``deploy_branch`` in ``system/config/org.json``). A row with
    ``standing_approval`` true is covered by a standing human approval and
    never produces an ask. ``pr_facts`` are the live ``gh pr view`` readings
    for the PRs the result names as artifacts. A merge is discharged only by
    a ``questions[]`` entry naming the merge sha, by any field citing a human
    message id (``human_ids``) that names the sha, or by a standing-approval
    target. Returns one row per unsatisfied merge.
    """
    if not isinstance(data, dict) or not deploy_targets:
        return []
    by_repo = {
        str(target.get("repo") or "").lower(): target
        for target in deploy_targets
        if target.get("repo") and target.get("branch")
    }
    if not by_repo:
        return []
    texts = _text_fields(data)
    question_texts = [
        item if isinstance(item, str) else " ".join(str(v) for v in item.values())
        for item in (data.get("questions") or [])
        if isinstance(item, (str, dict))
    ] if isinstance(data.get("questions"), list) else []
    approved = {str(one) for one in human_ids}
    missing: list[dict] = []
    for fact in pr_facts:
        repo = str(fact.get("repo") or "").lower()
        target = by_repo.get(repo)
        if target is None:
            continue
        if target.get("standing_approval"):
            continue
        if str(fact.get("state") or "").upper() != "MERGED":
            continue
        if str(fact.get("base") or "") != str(target["branch"]):
            continue
        sha = str(fact.get("sha") or "").strip()
        if len(sha) < SHA_PREFIX:
            continue
        if any(_names_sha(text, sha) for text in question_texts):
            continue
        cited = False
        for text in texts:
            ids = MSG_ID_RE.findall(text)
            if ids and any(one in approved for one in ids) and _names_sha(text, sha):
                cited = True
                break
        if cited:
            continue
        missing.append(
            {
                "slug": str(target.get("slug") or repo),
                "repo": fact.get("repo"),
                "number": fact.get("number"),
                "branch": target["branch"],
                "sha": sha,
            }
        )
    return missing


def lint_deploy_ask(
    data: Any,
    *,
    deploy_targets: Sequence[Mapping[str, str]] = (),
    pr_facts: Iterable[Mapping[str, Any]] = (),
    human_ids: Iterable[str] = (),
) -> list[str]:
    """Warn-only ``result_lint`` reasons for a merge that never asked to deploy."""
    if not isinstance(data, dict) or str(data.get("status") or "").lower() != "done":
        return []
    return [
        deploy_ask_reason(row)
        for row in missing_deploy_asks(
            data,
            deploy_targets=deploy_targets,
            pr_facts=pr_facts,
            human_ids=human_ids,
        )
    ]


def deploy_ask_reason(row: Mapping[str, Any]) -> str:
    """The ``result_lint`` reason for one merge that never asked to deploy."""
    return f"result_lint: deploy ask missing for {row['slug']} {row['sha'][:12]}"


def deploy_ask_question(row: Mapping[str, Any]) -> str:
    """The question a missing deploy ask turns into, naming the tip sha."""
    pr = f" #{row['number']}" if row.get("number") else ""
    return (
        f"Deploy ask missing: this run merged{pr} into {row['branch']} at "
        f"{row['sha']} ({row['slug']}) without asking. Approve deploying "
        f"{row['sha'][:12]}?"
    )


def continue_prompt(reason: str, *, result_path: str, agent: str) -> str:
    """Prompt for the single ``result.pre`` continuation turn (SI-200)."""
    return (
        "The supervisor's pre-finalize result guard rejected your completed "
        f"`result.json` at `{result_path}` and asked you to continue once:\n\n"
        f"{reason}\n\n"
        "Address that feedback in this same run, update `result.json` to the "
        "final contract, and finish. This is the run's only continuation turn: "
        "do not start unrelated work. You are " + agent + "."
    )


def result_schema_from_refs(refs: Any) -> dict | None:
    """The declared ``refs.result_schema`` mapping, or None when absent/invalid.

    A malformed schema is ignored here (it never rejects the run): the declared
    fields are only checked when the schema is a mapping of up to
    :data:`SCHEMA_MAX_FIELDS` known type names.
    """
    if not isinstance(refs, Mapping):
        return None
    for key in SCHEMA_REF_KEYS:
        schema = refs.get(key)
        if schema is None:
            continue
        if not isinstance(schema, Mapping):
            continue
        if len(schema) > SCHEMA_MAX_FIELDS:
            continue
        if any(
            not isinstance(name, str)
            or str(kind or "").strip().lower() not in SCHEMA_TYPES
            for name, kind in schema.items()
        ):
            continue
        return {str(name): str(kind).strip().lower() for name, kind in schema.items()}
    return None


def _match_schema_type(value: Any, kind: str) -> bool:
    """True when ``value`` is of the declared JSON-schema subset type."""
    if kind == "string":
        return isinstance(value, str)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    return True


def schema_errors(data: Any, schema: Any) -> list[str]:
    """Fatal errors for ``refs.result_schema`` (SI-239), one per wrong field.

    Only top-level fields are checked; extra result fields stay allowed, and
    an absent or invalid schema returns no errors (current guard bytes).
    """
    if not isinstance(data, Mapping) or not isinstance(schema, Mapping):
        return []
    errors: list[str] = []
    for name, kind in schema.items():
        if not isinstance(name, str):
            continue
        wanted = str(kind or "").strip().lower()
        if wanted not in SCHEMA_TYPES:
            continue
        if name not in data:
            errors.append(f"{name} is required (missing)")
            continue
        value = data[name]
        if not _match_schema_type(value, wanted):
            errors.append(f"{name} must be a {wanted} (got {type(value).__name__})")
    return errors


def repair_prompt(errors: list[str], *, result_path: str, agent: str) -> str:
    """Prompt for the single repair attempt: rewrite the result, no new work."""
    listed = "\n".join(f"- {error}" for error in errors)
    verify_hint = ""
    if any("verify" in error for error in errors):
        verify_hint = (
            '- "verify": for repo work a done result needs one runnable shell '
            'command the supervisor runs in the worktree, e.g. '
            '"python3 -m unittest system.tests.test_core -v"\n'
        )
    schema_hint = ""
    if any(" is required" in error or " must be a " in error for error in errors):
        schema_hint = (
            '- "refs.result_schema": this task declared required fields; add '
            "each named top-level field with its declared JSON type\n"
        )
    return (
        f"Your `result.json` at `{result_path}` failed the supervisor's shape "
        f"check:\n{listed}\n\n"
        "Rewrite that file once so it matches the required contract:\n"
        f'- "status": one of {", ".join(STATUSES)}\n'
        '- "summary": a non-empty string that stands alone\n'
        '- "artifacts", "questions", "next_actions", "memories": lists '
        "(objects for artifacts/next_actions/memories, strings for questions)\n"
        '- optional "recommendation": a string with the advised answer when a '
        "question is asked (omit it when there is none)\n"
        '- "answer": dedicated question response as {"body": "...", "format": '
        '"markdown"}; REQUIRED for a done question message, optional when '
        "answering an implied question in a task\n"
        '- every next_actions entry needs a non-empty "to" and "type"\n'
        f"{verify_hint}{schema_hint}"
        "- chain fields are optional: \"depends_on\" (list of msg:/pr:/repo:/approval: "
        "preconditions), \"depends_on_previous\": true, \"gate_deadline\" "
        "(ISO UTC or auto:+48h)\n"
        '- optional typed inputs: "inputs" is an object of at most 12 scalar '
        "keys and 2048 bytes of JSON; omit it to keep the action unchanged\n\n"
        "Keep the findings you already produced. Do not start new work, do not "
        "re-run tools, and do not delegate again: only fix the file's shape, "
        "then finish. You are " + agent + "."
    )
