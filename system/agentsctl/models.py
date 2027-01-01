"""Envelope and result models.

Deliberately dependency-free: the supervisor must start on a stock Python 3.10+
interpreter with no install step.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import db

MESSAGE_TYPES = ("task", "question", "answer", "report", "review_request", "escalation", "artifact")
PRIORITIES = {"low": 0, "normal": 1, "high": 2, "urgent": 3}
# "inherited" keeps the pre-existing rule (human-originated work only);
# "all" mails every terminal transition of the message's thread.
NOTIFY_MODES = ("inherited", "all")
MESSAGE_STATES = (
    "queued",
    "claimed",
    "running",
    "paused",
    "done",
    "user_review",
    "user_answer",
    "needs_input",
    "failed",
    "dead",
    "cancelled",
)
RESULT_STATUSES = ("done", "needs_input", "blocked", "failed", "restarted")
# A successful run of these message types is not silently "done": the human
# asked for a report, so it parks in ``user_review`` until acknowledged (panel
# Done / ``agentsctl acknowledge``). A dedicated answer (required for a
# ``question`` message, optional when an agent answers an implied question in a
# task) parks in ``user_answer`` until marked read (``POST
# /api/messages/<id>/answer/read`` / ``agentsctl acknowledge``).
USER_REVIEW_TYPES = ("report",)
USER_ANSWER_TYPES = ("question",)
ANSWER_FORMATS = ("markdown", "text")
ANSWER_MAX_CHARS = 16000
ANSWER_KEY_POINTS_MAX = 10


class ValidationError(ValueError):
    """Raised when an envelope or result is malformed."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def _coerce_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [_coerce_str(item) for item in value]
    return [_coerce_str(value)]


def _coerce_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def normalize_answer(value: Any) -> tuple[dict | None, list[str]]:
    """Return ``(answer, warnings)`` for a result's dedicated ``answer`` field.

    Canonical shape is ``{"body": str, "format": "markdown"|"text",
    "key_points": [str, ...]}``; a bare non-empty string is accepted as
    ``{"body": ..., "format": "markdown"}``. Absent/empty returns ``(None, [])``;
    a malformed value is dropped with a warning, like the other optional result
    fields (``result_guard.shape_warnings`` names the problem).
    """
    if value is None:
        return None, []
    if isinstance(value, str):
        body = value.strip()
        if not body:
            return None, []
        return {"body": body[:ANSWER_MAX_CHARS], "format": "markdown"}, []
    if not isinstance(value, dict):
        return None, ["answer must be an object with a non-empty body (or a string)"]
    body = value.get("body")
    if not isinstance(body, str) or not body.strip():
        return None, ["answer.body must be a non-empty string"]
    warnings: list[str] = []
    fmt = value.get("format", "markdown")
    if not isinstance(fmt, str) or fmt.strip().lower() not in ANSWER_FORMATS:
        warnings.append("answer.format must be 'markdown' or 'text' (using markdown)")
        fmt = "markdown"
    else:
        fmt = fmt.strip().lower()
    answer: dict[str, Any] = {"body": body.strip()[:ANSWER_MAX_CHARS], "format": fmt}
    points = value.get("key_points")
    if points is not None:
        if not isinstance(points, list):
            warnings.append("answer.key_points must be a list of strings (dropped)")
        else:
            clean = [
                item.strip()
                for item in points
                if isinstance(item, str) and item.strip()
            ]
            if len(clean) != len(points):
                warnings.append(
                    "answer.key_points entries must be non-empty strings (others dropped)"
                )
            if clean:
                answer["key_points"] = clean[:ANSWER_KEY_POINTS_MAX]
    return answer, warnings


@dataclass
class Envelope:
    to: str
    sender: str = "human"
    type: str = "task"
    subject: str = ""
    body: str = ""
    id: str = ""
    root_id: str | None = None
    reply_to: str | None = None
    cc: list[str] = field(default_factory=list)
    project: str | None = None
    priority: str = "normal"
    deadline: str | None = None
    ttl_seconds: int | None = None
    idempotency_key: str | None = None
    refs: dict = field(default_factory=dict)
    expects_reply: bool = False
    session_id: str | None = None
    lane: str | None = None
    parent_id: str | None = None
    notify_email: str = "inherited"
    max_attempts: int = 2
    created_at: str = ""

    def validate(self) -> None:
        _require(bool(self.to and self.to.strip()), "'to' is required")
        _require(bool(self.sender and self.sender.strip()), "'from' is required")
        _require(self.type in MESSAGE_TYPES, f"'type' must be one of {', '.join(MESSAGE_TYPES)}")
        _require(self.priority in PRIORITIES, f"'priority' must be one of {', '.join(PRIORITIES)}")
        _require(isinstance(self.body, str), "'body' must be a string")
        _require(isinstance(self.refs, dict), "'refs' must be an object")
        _require(isinstance(self.cc, list), "'cc' must be a list")
        _require(
            self.notify_email in NOTIFY_MODES,
            f"'notify_email' must be one of {', '.join(NOTIFY_MODES)}",
        )
        _require(isinstance(self.max_attempts, int) and self.max_attempts >= 1, "'max_attempts' must be >= 1")
        if self.ttl_seconds is not None:
            _require(isinstance(self.ttl_seconds, int) and self.ttl_seconds > 0, "'ttl' must be positive")

    def finalize(self) -> "Envelope":
        """Fill ids and defaults. Safe to call once, right before enqueue."""
        if not self.id:
            self.id = db.new_id("msg")
        if not self.root_id:
            self.root_id = self.id
        if not self.created_at:
            self.created_at = db.iso()
        self.subject = self.subject.strip() or "(no subject)"
        return self

    @classmethod
    def from_dict(cls, data: dict, *, sender: str | None = None) -> "Envelope":
        if not isinstance(data, dict):
            raise ValidationError("envelope must be an object")
        env = cls(
            to=_coerce_str(data.get("to")).strip(),
            sender=_coerce_str(data.get("from", sender or "human")).strip(),
            type=_coerce_str(data.get("type"), "task").strip().lower(),
            subject=_coerce_str(data.get("subject")),
            body=_coerce_str(data.get("body")),
            id=_coerce_str(data.get("id")),
            root_id=_coerce_str(data.get("root_id")) or None,
            reply_to=_coerce_str(data.get("reply_to")) or None,
            cc=_coerce_str_list(data.get("cc")),
            project=_coerce_str(data.get("project")) or None,
            priority=_coerce_str(data.get("priority"), "normal").strip().lower(),
            deadline=_coerce_str(data.get("deadline")) or None,
            ttl_seconds=data.get("ttl_seconds"),
            idempotency_key=_coerce_str(data.get("idempotency_key")) or None,
            refs=_coerce_dict(data.get("refs")),
            expects_reply=bool(data.get("expects_reply", False)),
            session_id=_coerce_str(data.get("session_id")) or None,
            lane=_coerce_str(data.get("lane")) or None,
            parent_id=_coerce_str(data.get("parent_id")) or None,
            notify_email=_coerce_str(data.get("notify_email"), "inherited").strip().lower(),
            max_attempts=int(data.get("max_attempts", 2)),
            created_at=_coerce_str(data.get("created_at")),
        )
        env.validate()
        return env

    @classmethod
    def from_row(cls, row) -> "Envelope":
        return cls(
            to=row["recipient"],
            sender=row["sender"],
            type=row["type"],
            subject=row["subject"],
            body=row["body"],
            id=row["id"],
            root_id=row["root_id"],
            reply_to=row["reply_to"],
            cc=db.loads(row["cc_json"], []),
            project=row["project"],
            priority=_priority_name(row["priority"]),
            idempotency_key=row["idempotency_key"],
            refs=db.loads(row["refs_json"], {}),
            expects_reply=bool(row["expects_reply"]),
            session_id=row["session_id"],
            lane=row["lane"] if "lane" in row.keys() else None,
            parent_id=row["parent_id"] if "parent_id" in row.keys() else None,
            notify_email=(row["notify_email"] or "inherited"),
            max_attempts=row["max_attempts"],
            created_at=row["created_at"],
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "root_id": self.root_id,
            "reply_to": self.reply_to,
            "from": self.sender,
            "to": self.to,
            "cc": self.cc,
            "type": self.type,
            "project": self.project,
            "priority": self.priority,
            "subject": self.subject,
            "body": self.body,
            "refs": self.refs,
            "idempotency_key": self.idempotency_key,
            "expects_reply": self.expects_reply,
            "session_id": self.session_id,
            "lane": self.lane,
            "parent_id": self.parent_id,
            "notify_email": self.notify_email,
            "max_attempts": self.max_attempts,
            "created_at": self.created_at,
        }


def _priority_name(value: int) -> str:
    for name, number in PRIORITIES.items():
        if number == int(value):
            return name
    return "normal"


def _normalize_priority(value: object) -> str:
    """Map a named or numeric priority to its name; unknown values -> normal.

    The run prompt used to render the raw database integer (``2``), so models
    copied it into delegated actions and ``Envelope.validate`` rejected the
    whole action. Numbers 0-3 map through ``_priority_name``; anything outside
    that range degrades to ``normal`` instead of dropping the delegation.
    """
    if value is None or isinstance(value, bool):
        return "normal"
    if isinstance(value, int):
        return _priority_name(value)
    text = str(value).strip().lower()
    if text in PRIORITIES:
        return text
    try:
        return _priority_name(int(text))
    except (TypeError, ValueError):
        return "normal"


#: SI-221: typed handoff inputs carried in a next_action and stored in
#: ``refs["inputs"]``. Keys are scalars (str/int/float/bool), so the payload
#: stays machine-readable and bounded in the child prompt.
INPUTS_KEY = "inputs"
INPUTS_MAX_KEYS = 12
INPUTS_MAX_BYTES = 2048


def inputs_error(value: object) -> str | None:
    """First problem with a ``next_action`` ``inputs`` object, or None.

    Omitted (``None``) is valid: the action keeps its pre-inputs payload.
    A present value must be an object of at most 12 scalar keys whose JSON
    encoding is at most 2KB. The message names the limit only, never the values.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        return "inputs must be an object of scalar values"
    if len(value) > INPUTS_MAX_KEYS:
        return f"inputs has {len(value)} keys; at most {INPUTS_MAX_KEYS} allowed"
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            return "inputs keys must be non-empty strings"
        if isinstance(item, (dict, list, tuple, set)):
            return f"inputs[{key}] must be a scalar (string, number or boolean)"
        if isinstance(item, float) and (item != item or item in (float("inf"), float("-inf"))):
            return f"inputs[{key}] must be a finite number"
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return "inputs must be JSON-serialisable scalars"
    size = len(encoded.encode("utf-8"))
    if size > INPUTS_MAX_BYTES:
        return f"inputs is {size} bytes; at most {INPUTS_MAX_BYTES} bytes allowed"
    return None


def _chain_field_error(item: dict) -> str | None:
    """First wrongly shaped chain declaration in one next_action, or None.

    ``result_guard`` warns that such an action is dropped; this marker makes the
    enqueue pass actually drop it. Without it the loader silently discarded the
    field and the action was enqueued ungated while the warning claimed
    ``(action dropped)``.
    """
    if "depends_on" in item:
        value = item.get("depends_on")
        if not isinstance(value, (list, str)):
            return "depends_on must be a list of precondition strings"
        if isinstance(value, list) and any(
            not isinstance(dep, str) or not dep.strip() for dep in value
        ):
            return "depends_on entries must be non-empty strings"
    if "depends_on_previous" in item and not isinstance(
        item.get("depends_on_previous"), bool
    ):
        return "depends_on_previous must be true or false"
    if "gate_deadline" in item and not isinstance(item.get("gate_deadline"), str):
        return "gate_deadline must be an ISO UTC string or auto:+<n><h|d|m>"
    return None


@dataclass
class AgentResult:
    status: str = "done"
    summary: str = ""
    artifacts: list[dict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    # Optional advised answer for a human decision; absent keeps the old shape.
    recommendation: str | None = None
    # Dedicated question response (required for a done ``question`` message;
    # optional when an agent answers an implied question in a task). Absent
    # keeps the old result shape byte-identical.
    answer: dict | None = None
    next_actions: list[dict] = field(default_factory=list)
    memories: list[dict] = field(default_factory=list)
    # SI-084: supervisor-written acceptance outcome; absent unless configured.
    acceptance: dict | None = None
    # SI-127: agent-supplied verify command and the supervisor's recorded run.
    verify: str | None = None
    # Optional explicit cwd for the verify command (for work outside the org root).
    verify_cwd: str | None = None
    verify_result: dict | None = None
    # Last transcript activity (turn/tool/error) retained on a failed run.
    last_activity: dict | None = None
    # Supervisor-written: next_actions that were refused and not enqueued.
    # Absent on a clean run so the result keeps its previous shape.
    delegation_failures: list[dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "AgentResult":
        if not isinstance(data, dict):
            raise ValidationError("result must be an object")
        status = _coerce_str(data.get("status"), "done").strip().lower()
        if status not in RESULT_STATUSES:
            status = "needs_input" if data.get("questions") else "done"

        artifacts: list[dict] = []
        for item in _as_dict_list(data.get("artifacts")):
            artifact = {
                "type": _coerce_str(item.get("type"), "note"),
                "url": _coerce_str(item.get("url")) or _coerce_str(item.get("path")),
                "description": _coerce_str(item.get("description")),
            }
            if artifact["url"] or artifact["description"]:
                artifacts.append(artifact)

        actions: list[dict] = []
        for item in _as_dict_list(data.get("next_actions")):
            to = _coerce_str(item.get("to")).strip()
            subject = _coerce_str(item.get("subject")).strip()
            if not to or not subject:
                continue
            depends_on = item.get("depends_on")
            if isinstance(depends_on, str):
                depends_on = [depends_on]
            if not isinstance(depends_on, list):
                depends_on = []
            depends_on = [
                str(dep).strip() for dep in depends_on if str(dep).strip()
            ]
            action = {
                "to": to,
                "type": _coerce_str(item.get("type"), "task").strip().lower(),
                "subject": subject,
                "body": _coerce_str(item.get("body")),
                "project": _coerce_str(item.get("project")) or None,
                "priority": _normalize_priority(item.get("priority")),
                "idempotency_key": _coerce_str(item.get("idempotency_key")).strip() or None,
                "estimate": item.get("estimate") if isinstance(item.get("estimate"), dict) else None,
            }
            category = _coerce_str(item.get("category")).strip().lower()
            if category:
                action["category"] = category
            # Chain declarations (docs/gating.md). Kept out of the action when
            # absent, so a pre-chain result round-trips byte-identically.
            invalid_gate = _chain_field_error(item)
            if invalid_gate:
                action["invalid_gate"] = invalid_gate
            if depends_on:
                action["depends_on"] = depends_on
            if item.get("depends_on_previous") is True:
                action["depends_on_previous"] = True
            gate_deadline = _coerce_str(item.get("gate_deadline")).strip()
            if gate_deadline:
                action["gate_deadline"] = gate_deadline
            # SI-221: optional typed inputs. Absent stays out of the action so
            # an action without inputs round-trips byte-identically.
            if "inputs" in item:
                inputs = item.get("inputs")
                inputs_problem = inputs_error(inputs)
                if inputs_problem:
                    action["invalid_inputs"] = inputs_problem
                elif isinstance(inputs, dict):
                    action["inputs"] = dict(inputs)
            actions.append(action)

        memories: list[dict] = []
        for item in _as_dict_list(data.get("memories")):
            key = _coerce_str(item.get("key")).strip()
            value = _coerce_str(item.get("value")).strip()
            if not key or not value:
                continue
            memories.append(
                {
                    "key": key,
                    "value": value,
                    "scope": "shared" if _coerce_str(item.get("scope")).strip().lower() == "shared" else "agent",
                    "confidence": float(item.get("confidence", 0.7) or 0.7),
                    # R7: optional TTL for a time-scoped fact.
                    "expires_at": _coerce_str(item.get("expires_at")).strip() or None,
                }
            )

        verify_raw = data.get("verify")
        verify_cwd = data.get("verify_cwd")
        if isinstance(verify_raw, dict):
            verify_cwd = verify_raw.get("cwd") or verify_cwd
            verify_raw = verify_raw.get("command")
        verify = _coerce_str(verify_raw).strip() or None
        verify_cwd = _coerce_str(verify_cwd).strip() or None
        verify_result = data.get("verify_result")
        if not isinstance(verify_result, dict):
            verify_result = None
        last_activity = data.get("last_activity")
        if not isinstance(last_activity, dict) or not last_activity:
            last_activity = None

        recommendation = _coerce_str(data.get("recommendation")).strip()[:8000]
        answer, _answer_warnings = normalize_answer(data.get("answer"))
        delegation_failures = _as_dict_list(data.get("delegation_failures"))

        return cls(
            status=status,
            summary=_coerce_str(data.get("summary")).strip()[:8000],
            artifacts=artifacts,
            questions=_coerce_str_list(data.get("questions")),
            recommendation=recommendation or None,
            answer=answer,
            next_actions=actions,
            memories=memories,
            verify=verify,
            verify_cwd=verify_cwd,
            verify_result=verify_result,
            last_activity=last_activity,
            delegation_failures=delegation_failures,
        )

    @classmethod
    def from_text(cls, text: str, *, status: str = "done") -> "AgentResult":
        for candidate in reversed(_json_candidates(text)):
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and ({"status", "summary"} & set(parsed)):
                try:
                    return cls.from_dict(parsed)
                except ValidationError:
                    continue
        return cls(status=status, summary=(text or "").strip()[:8000])

    def to_dict(self) -> dict:
        data = {
            "status": self.status,
            "summary": self.summary,
            "artifacts": self.artifacts,
            "questions": self.questions,
            "next_actions": self.next_actions,
            "memories": self.memories,
        }
        # Optional advised answer: only present when supplied, so a result
        # without one stays byte-identical to the pre-recommendation contract.
        if self.recommendation:
            data["recommendation"] = self.recommendation
        # Dedicated answer: only present when supplied, so a result without one
        # stays byte-identical to the pre-answer contract.
        if self.answer:
            data["answer"] = self.answer
        # SI-084: only a configured-and-run acceptance adds a key, so an
        # unconfigured run keeps its exact previous payload.
        if self.acceptance:
            data["acceptance"] = self.acceptance
        # SI-127: same rule for verify; absent unless the run supplied/ran it.
        if self.verify:
            data["verify"] = self.verify
        if self.verify_cwd:
            data["verify_cwd"] = self.verify_cwd
        if self.verify_result:
            data["verify_result"] = self.verify_result
        # Last transcript activity is kept only when recorded (failed runs), so
        # a normal result stays byte-identical.
        if self.last_activity:
            data["last_activity"] = self.last_activity
        # Supervisor-written refusal record: only present when a delegation
        # was dropped, so a clean result stays byte-identical.
        if self.delegation_failures:
            data["delegation_failures"] = self.delegation_failures
        return data


def _as_dict_list(value: Any) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, dict)]
    return []


def _json_candidates(text: str) -> list[str]:
    """Return fenced JSON blocks, then balanced top-level objects."""
    if not text:
        return []
    candidates: list[str] = []
    fence = "```"
    position = 0
    while True:
        start = text.find(fence, position)
        if start == -1:
            break
        end = text.find(fence, start + len(fence))
        if end == -1:
            break
        block = text[start + len(fence) : end]
        if block.lstrip().lower().startswith("json"):
            block = block.lstrip()[4:]
        candidates.append(block.strip())
        position = end + len(fence)

    depth = 0
    in_string = False
    escape = False
    start_index: int | None = None
    for index, char in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start_index = index
            depth += 1
        elif char == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start_index is not None:
                    candidates.append(text[start_index : index + 1])
                    start_index = None
    return candidates
