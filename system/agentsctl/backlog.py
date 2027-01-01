"""Read and update the self-improvement backlog in ``org/SELF-IMPROVEMENT.md``.

The backlog is a markdown table that the self-improvement tick edits. Parsing it
here (instead of scraping it ad hoc) gives the CLI and the dashboard one shape:
one dict per item with ``id``, ``area``, ``item``, ``size``, ``status`` and
``notes``.

``set_status`` is the bounded write path: it rewrites the status (and optionally
notes) cell of one existing row in place and leaves every other byte alone.

``add_item`` is the only append path: it adds exactly one new ``ready`` (or
``gated DATE``) row to the end of the table and refuses an id that already exists.

``pending`` is a parked state: it is parseable and writable, but ``next_ready``
never returns it, so the self-improvement tick skips it until someone moves the
row back to ``ready``.
"""

from __future__ import annotations

import re
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

from . import concise

BACKLOG_RELPATH = Path("org") / "SELF-IMPROVEMENT.md"
STATES = ("ready", "pending", "in_progress", "gated", "blocked", "done", "dropped")
# Human directive 2026-12-20 (msg_17978021467096c23b5): keep at least 25
# designed (ready) rows; the guard audits the floor while the freeze is lifted.
READY_FLOOR = 25
CONTRACT_DOC = "docs/behaviour-contract.md"
_CONTRACT_CITATION = re.compile(
    r"(?:docs/)?behaviour-contract\.md\s*\(?\s*(?:§\s*|section\s+|sec\.?\s*|#\s*)(\d+(?:\.\d+)*)",
    re.IGNORECASE,
)
WRITABLE_STATES = ("ready", "pending", "in_progress", "done", "blocked")
SECTION = "## Backlog"
_SEPARATOR = re.compile(r"^\|[\s:|-]+\|$")


class BacklogError(ValueError):
    """A write that cannot be applied to exactly one existing row."""


class BacklogConflictError(BacklogError):
    """The backlog file is unsafe to parse: conflict markers or duplicate ids.

    A conflicted merge leaves both sides of the table on disk. Parsing that text
    would silently count the stale side as extra ``in_progress`` rows and hide
    work from the pipeline guard, so reading or writing fails loudly instead.
    """


_CONFLICT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")


def path_for(home: Path) -> Path:
    return Path(home) / BACKLOG_RELPATH


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _backlog_lines(text: str) -> list[str]:
    lines: list[str] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if not inside:
            if stripped.startswith("## "):
                inside = stripped.lower().startswith(SECTION.lower())
            continue
        if stripped.startswith("## "):
            break
        lines.append(stripped)
    return lines


def _state(status: str) -> str:
    word = re.split(r"[\s:]", status.strip(), maxsplit=1)[0].lower() if status.strip() else ""
    return word if word in STATES else "unknown"


def _parse_rows(text: str) -> list[dict]:
    """Return the backlog rows in file order. Missing columns are empty strings."""
    lines = _backlog_lines(text)
    header: list[str] | None = None
    items: list[dict] = []
    for line in lines:
        if not line.startswith("|"):
            continue
        if header is None:
            header = [cell.lower() for cell in _cells(line)]
            continue
        if _SEPARATOR.match(line.replace(" ", "")):
            continue
        cells = _cells(line)
        if len(cells) < len(header):
            cells += [""] * (len(header) - len(cells))
        row = dict(zip(header, cells))
        status = row.get("status", "")
        items.append(
            {
                "id": row.get("id", ""),
                "area": row.get("area", ""),
                "item": row.get("item", ""),
                "size": row.get("size", ""),
                "status": status,
                "state": _state(status),
                "notes": row.get("notes", ""),
            }
        )
    return items


def conflict_problems(text: str) -> list[str]:
    """Unresolved merge markers and duplicate ids that make the table unsafe."""
    problems: list[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith(_CONFLICT_MARKERS):
            problems.append(f"line {number}: unresolved conflict marker {stripped[:7]!r}")
    counts: dict[str, int] = {}
    for item in _parse_rows(text):
        item_id = item["id"]
        if item_id:
            counts[item_id] = counts.get(item_id, 0) + 1
    for item_id in sorted(counts):
        if counts[item_id] > 1:
            problems.append(f"duplicate id {item_id} ({counts[item_id]} rows)")
    return problems


def parse(text: str) -> list[dict]:
    """Return the backlog rows in file order. Missing columns are empty strings.

    Raises :class:`BacklogConflictError` when the text still carries merge
    conflict markers or repeats an id, so a conflicted backlog can never be
    read as extra rows.
    """
    problems = conflict_problems(text)
    if problems:
        raise BacklogConflictError(
            "backlog is not parseable safely: "
            + "; ".join(problems[:5])
            + " - resolve the conflict or deduplicate the rows first"
        )
    return _parse_rows(text)


def stale_ref(home: Path) -> str | None:
    """Return why the checkout's backlog file is stale against ``origin/main``.

    The guard reads the shared checkout's file; when ``origin/main`` already
    carries a newer ``org/SELF-IMPROVEMENT.md`` (rows closed or added by merged
    PRs), the local rows are stale and ``work has-work --backlog-idle`` must
    not quietly report ``backlog_idle=false`` from them. ``None`` means fresh,
    not a git checkout, or no ``origin/main`` ref is available.
    """
    home = Path(home)
    try:
        completed = subprocess.run(
            [
                "git", "-C", str(home), "rev-list", "--count",
                "HEAD..origin/main", "--", BACKLOG_RELPATH.as_posix(),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    if not raw.isdigit() or int(raw) < 1:
        return None
    count = int(raw)
    return (
        f"org/SELF-IMPROVEMENT.md is {count} commit(s) behind origin/main; "
        "run ./agentsctl update before reading the backlog"
    )


def load(home: Path) -> tuple[Path, list[dict]]:
    path = path_for(home)
    return path, parse(path.read_text(encoding="utf-8"))


def counts(items: list[dict]) -> dict[str, int]:
    totals = {state: 0 for state in STATES}
    for item in items:
        totals[item["state"]] = totals.get(item["state"], 0) + 1
    return totals


def newest_first(items: list[dict]) -> list[dict]:
    """Display helper: reverse of file order, so the newest row is first.

    Presentation only. :func:`parse`, :func:`counts` and :func:`next_ready`
    keep file order, so scheduling still picks the first ``ready`` row on disk.
    """
    return list(reversed(items))


def next_ready(items: list[dict]) -> dict | None:
    """The item the next tick would pick: first ``ready`` row in file order.

    ``pending`` rows are deliberately parked and never picked; promote one to
    ``ready`` to schedule it.
    """
    for item in items:
        if item["state"] == "ready":
            return item
    return None


_CONTRACT_HEADING = re.compile(r"^#{1,6}\s+(\d+(?:\.\d+)*)\.\s+\S")


def contract_citation(item: dict) -> str | None:
    """The ``docs/behaviour-contract.md`` section an SI row cites, if any.

    The section reference must appear in the Item or Notes cell, e.g.
    ``docs/behaviour-contract.md §6`` or ``behaviour-contract.md section 8``.
    A bare filename with no section number does not count.
    """
    for key in ("item", "notes"):
        match = _CONTRACT_CITATION.search(str(item.get(key) or ""))
        if match:
            return f"{CONTRACT_DOC} §{match.group(1)}"
    return None


def contract_citations(item: dict) -> list[str]:
    """Every ``docs/behaviour-contract.md`` section number the row cites."""
    found: list[str] = []
    for key in ("item", "notes"):
        for match in _CONTRACT_CITATION.finditer(str(item.get(key) or "")):
            found.append(match.group(1))
    return found


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def contract_sections(home: Path | str | None = None) -> set[str]:
    """Numbered section headings in ``docs/behaviour-contract.md``.

    Derived from the contract at check time so a new section needs no code
    change. A missing or unreadable file (or one with no numbered headings)
    raises :class:`BacklogError` so callers fail closed.
    """
    root = Path(home) if home is not None else _repo_root()
    path = root / CONTRACT_DOC
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BacklogError(f"cannot read {CONTRACT_DOC} at {path}: {exc}") from exc
    sections = {
        match.group(1)
        for line in text.splitlines()
        if (match := _CONTRACT_HEADING.match(line.strip()))
    }
    if not sections:
        raise BacklogError(f"{CONTRACT_DOC} at {path} has no numbered section headings")
    return sections


def _section_sort_key(section: str) -> tuple[int, ...]:
    return tuple(int(part) for part in section.split("."))


def valid_section_range(sections: set[str]) -> str:
    """Human-readable valid section range, e.g. ``§1-§16``."""
    ordered = sorted(sections, key=_section_sort_key)
    if ordered and all("." not in section for section in ordered):
        numbers = [int(section) for section in ordered]
        if numbers == list(range(numbers[0], numbers[-1] + 1)):
            return f"§{numbers[0]}-§{numbers[-1]}"
    return ", ".join(f"§{section}" for section in ordered)


def invalid_contract_citations(item: dict, sections: set[str]) -> list[str]:
    return [section for section in contract_citations(item) if section not in sections]


def has_contract_citation(item: dict) -> bool:
    return contract_citation(item) is not None


def uncited_contract(items: list[dict]) -> list[dict]:
    """Open rows (not done/dropped) that do not cite a contract section."""
    return [
        item
        for item in items
        if item["state"] not in ("done", "dropped") and not has_contract_citation(item)
    ]


_PR_REF = re.compile(r"(?:PR\s*#?\s*|#)(\d+)\b", re.IGNORECASE)
# A merge/land claim tied to a PR number: "PR #7 merged", "merged as #7",
# "superseded by #7". Prose that merely mentions a PR ("wave gating (PR #228)")
# or reports a failure ("PR #212 failed") is not a supersede claim.
_MERGED_CLAIM = re.compile(
    r"(?:PR\s*)?#(\d+)\s*(?:\([^)]*\)\s*)*(?:is\s+|was\s+|has\s+been\s+)?(?:already\s+)?"
    r"(?:squash[- ]?merged|merged|landed|shipped|squashed)\b"
    r"|(?:squash[- ]?merged|merged|landed|shipped|squashed)\s+(?:as|in|by)\s+(?:PR\s*)?#(\d+)"
    r"|superseded\s+by\s+(?:PR\s*)?#(\d+)",
    re.IGNORECASE,
)
DOCTOR_KINDS = {
    "in_progress": "in_progress_merged",
    "ready": "ready_superseded",
    "pending": "pending_merged_evidence",
}
_GATED_DATE = re.compile(r"\bgated\b[:\s]+(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)


def pr_refs(notes: str) -> list[int]:
    """PR numbers cited in a Notes cell, in first-seen order."""
    numbers: list[int] = []
    for match in _PR_REF.finditer(notes or ""):
        number = int(match.group(1))
        if number not in numbers:
            numbers.append(number)
    return numbers


def merged_claim_refs(notes: str) -> list[int]:
    """PR numbers that the Notes explicitly claim are merged/landed/superseded."""
    numbers: list[int] = []
    for match in _MERGED_CLAIM.finditer(notes or ""):
        for group in match.groups():
            if not group:
                continue
            number = int(group)
            if number not in numbers:
                numbers.append(number)
    return numbers


def gate_date(status: str) -> date | None:
    """The ``YYYY-MM-DD`` date in a ``gated DATE`` status, else ``None``."""
    match = _GATED_DATE.search(status or "")
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


_OWNER = re.compile(r"\bowner[:\s]+([a-z][a-z0-9_-]*)", re.IGNORECASE)
# A PR reference that plausibly belongs to this row: its neighbourhood names a
# branch, head sha or merge. A passing mention such as "(250M after PR #564)"
# is not evidence that #564 is this row's PR.
_PR_HINT = re.compile(r"agent/|\bhead\s+[0-9a-f]{7}|merge|squash|opened|draft", re.IGNORECASE)
SPRINT_PR_WINDOW = 80


def owner_of(notes: str) -> str:
    """Owner named in a Notes cell ("owner ops", "Owner: ops"), else ``""``."""
    match = _OWNER.search(notes or "")
    return match.group(1).lower() if match else ""


def sprint_pr_ref(notes: str) -> int | None:
    """The PR number a row owns, or ``None``.

    Only a reference whose neighbourhood names a branch, head sha or merge
    counts; the first PR cited otherwise is often an unrelated gating PR.
    """
    text = notes or ""
    for match in _PR_REF.finditer(text):
        start = max(0, match.start() - SPRINT_PR_WINDOW)
        end = min(len(text), match.end() + SPRINT_PR_WINDOW)
        if _PR_HINT.search(text[start:end]):
            return int(match.group(1))
    return None


def sprint_report(items: list[dict], ids: list[str], resolve) -> list[dict]:
    """One rollup entry per requested id, in request order.

    ``resolve(pr_number)`` returns ``{"state": ..., "merge_sha": ...}`` or
    ``None`` when the live state cannot be read (no gh, offline, unknown PR);
    ``None`` degrades to ``pr_state="unknown"`` instead of failing. A row that
    is not in the backlog comes back with ``state="missing"`` so a typo is
    visible without a crash. ``merge_sha`` is only reported for a merged PR.
    """
    by_id = {item["id"].upper(): item for item in items}
    entries: list[dict] = []
    for requested in ids:
        key = str(requested).strip()
        if not key:
            continue
        item = by_id.get(key.upper())
        if item is None:
            entries.append(
                {
                    "id": key,
                    "state": "missing",
                    "owner": "",
                    "pr": None,
                    "pr_state": "none",
                    "merge_sha": None,
                }
            )
            continue
        number = sprint_pr_ref(item["notes"])
        pr_state, merge_sha = "none", None
        if number is not None:
            info = resolve(number)
            if not info:
                pr_state = "unknown"
            else:
                pr_state = str(info.get("state") or "").strip().lower() or "unknown"
                if pr_state == "merged":
                    merge_sha = info.get("merge_sha") or None
        entries.append(
            {
                "id": item["id"],
                "state": item["state"],
                "owner": owner_of(item["notes"]),
                "pr": number,
                "pr_state": pr_state,
                "merge_sha": merge_sha,
            }
        )
    return entries


def _as_date(today) -> date:
    if today is None:
        return datetime.now(timezone.utc).date()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    return date.fromisoformat(str(today).strip())


#: Item-text Jaccard at or above which two rows describe the same work.
DUPLICATE_SIMILARITY = 0.9
_ITEM_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_item(text: str) -> str:
    """Item text compared for duplicate rows: lower-case words, no punctuation."""
    return " ".join(_ITEM_TOKEN_RE.findall(str(text or "").lower()))


def item_tokens(text: str) -> frozenset[str]:
    return frozenset(normalize_item(text).split())


def item_similarity(a: str, b: str) -> float:
    """Jaccard overlap of two item texts' normalised words, 0.0 when empty."""
    left, right = item_tokens(a), item_tokens(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _duplicate_findings(items: list[dict]) -> list[dict]:
    """Rows whose normalised item text (Jaccard >= 0.9) repeats an earlier row.

    The first row in file order is the survivor; each later copy is named as
    the duplicate, so a reviewer knows which id to keep and which to merge or
    drop. Transitive copies resolve to the same survivor.
    """
    findings: list[dict] = []
    seen: list[tuple[frozenset[str], str]] = []
    for item in items:
        item_id = str(item.get("id") or "").strip()
        tokens = item_tokens(item.get("item", ""))
        if not item_id or not tokens:
            continue
        survivor_id: str | None = None
        best = 0.0
        for prior_tokens, prior_survivor in seen:
            if prior_survivor == item_id:
                continue
            score = len(tokens & prior_tokens) / len(tokens | prior_tokens)
            if score >= DUPLICATE_SIMILARITY and score > best:
                survivor_id = prior_survivor
                best = score
        if survivor_id is None:
            seen.append((tokens, item_id))
            continue
        seen.append((tokens, survivor_id))
        findings.append(
            {
                "kind": "duplicate_row",
                "id": item_id,
                "state": item["state"],
                "item": item["item"],
                "notes": item["notes"],
                "duplicate": item_id,
                "survivor": survivor_id,
                "duplicate_of": survivor_id,
                "ids": [survivor_id, item_id],
                "similarity": round(best, 4),
                "message": (
                    f"{item_id} duplicates {survivor_id} - keep {survivor_id} as the "
                    f"survivor and drop or merge {item_id}"
                ),
            }
        )
    return findings


def _gate_findings(item: dict, cutoff: date) -> list[dict]:
    """Stale ``gated DATE`` rows: the gate date passed or cannot be parsed."""
    gate = gate_date(item["status"])
    if gate is None:
        message = (
            f"{item['id']} is gated but the status has no YYYY-MM-DD date - "
            "the gate can no longer be evaluated; add a date or move the row"
        )
        kind = "gated_undated"
    elif gate < cutoff:
        message = (
            f"{item['id']} is gated until {gate.isoformat()} but that date has passed - "
            "re-check the gate and either release the row or move the gate"
        )
        kind = "gated_date_passed"
    else:
        return []
    return [
        {
            "kind": kind,
            "id": item["id"],
            "state": item["state"],
            "item": item["item"],
            "gate": gate.isoformat() if gate else None,
            "notes": item["notes"],
            "message": message,
        }
    ]


_VERIFY_CLAUSE = re.compile(
    r"\bVerify:\s*(.+?)(?=\s+(?:Nearest|Deps|Accept(?:ance)?|Cites|Measured|Owner|Ticket|"
    r"Evidence|Historical|Residual|Dispatched|Cap|PR\s*#|done\s+\d{4})\b|$)",
    re.IGNORECASE,
)
_UNITTEST_COMMAND = re.compile(r"python3(?:\.\d+)?\s+-m\s+unittest\s+([^`;|]+)")
_MODULE_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\.[A-Za-z0-9_]+$")


def verify_modules(notes: str) -> list[str]:
    """Unittest module names named by ``Verify:`` clauses in a Notes cell."""
    modules: list[str] = []
    for clause in _VERIFY_CLAUSE.finditer(notes or ""):
        for command in _UNITTEST_COMMAND.finditer(clause.group(1)):
            for raw in command.group(1).split():
                token = raw.strip("`.,;)")
                if token.startswith("-"):
                    continue
                if not _MODULE_TOKEN.match(token):
                    break
                if token not in modules:
                    modules.append(token)
    return modules


def _module_exists(home: Path, module: str) -> bool:
    base = Path(home).joinpath(*module.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _verify_findings(items: list[dict], home: Path) -> list[dict]:
    findings: list[dict] = []
    for item in items:
        if item["state"] != "ready":
            continue
        missing = [module for module in verify_modules(item["notes"]) if not _module_exists(home, module)]
        if not missing:
            continue
        names = ", ".join(missing)
        verb = "does" if len(missing) == 1 else "do"
        findings.append(
            {
                "kind": "ready_missing_verify",
                "id": item["id"],
                "state": item["state"],
                "item": item["item"],
                "notes": item["notes"],
                "module": missing[0],
                "modules": missing,
                "message": (
                    f"{item['id']} is ready but Verify module {names} {verb} not exist - "
                    "add the test or fix the Verify command"
                ),
            }
        )
    return findings


def _contract_findings(items: list[dict], home: Path | None = None) -> list[dict]:
    findings: list[dict] = []
    cited = [
        item
        for item in items
        if item["state"] not in ("done", "dropped") and contract_citations(item)
    ]
    sections: set[str] | None = None
    contract_error: str | None = None
    if cited:
        try:
            sections = contract_sections(home)
        except BacklogError as exc:
            contract_error = str(exc)
    for item in items:
        if item["state"] in ("done", "dropped"):
            continue
        if not contract_citations(item):
            findings.append(
                {
                    "kind": "missing_contract_citation",
                    "id": item["id"],
                    "state": item["state"],
                    "item": item["item"],
                    "notes": item["notes"],
                    "message": (
                        f"{item['id']} does not cite a {CONTRACT_DOC} section in Item or "
                        f"Notes - add e.g. '{CONTRACT_DOC} §6'"
                    ),
                }
            )
            continue
        if contract_error is not None:
            findings.append(
                {
                    "kind": "invalid_contract_citation",
                    "id": item["id"],
                    "state": item["state"],
                    "item": item["item"],
                    "notes": item["notes"],
                    "message": (
                        f"{item['id']} cites {CONTRACT_DOC} but the contract could not be "
                        f"read to validate it: {contract_error}"
                    ),
                }
            )
            continue
        invalid = invalid_contract_citations(item, sections or set())
        if not invalid:
            continue
        cited_text = ", ".join(f"§{section}" for section in invalid)
        findings.append(
            {
                "kind": "invalid_contract_citation",
                "id": item["id"],
                "state": item["state"],
                "item": item["item"],
                "notes": item["notes"],
                "section": invalid[0],
                "message": (
                    f"{item['id']} cites {CONTRACT_DOC} {cited_text} which does not exist - "
                    f"valid sections are {valid_section_range(sections or set())}"
                ),
            }
        )
    return findings


def doctor(items: list[dict], resolve, today=None, home: Path | None = None) -> dict:
    """Report backlog drift without writing anything.

    ``resolve(pr_number)`` returns ``"MERGED"``/``"OPEN"``/``"CLOSED"`` or
    ``None`` when the state cannot be read (no gh, offline, unknown PR). A
    ``None`` is recorded as ``unchecked`` and never raises.

    An ``in_progress`` row is checked for every PR its Notes cite: one that is
    merged means the row should already be done. ``ready`` and ``pending`` rows
    are checked only for refs their Notes claim as merged/landed/superseded, so
    a passing mention of a merged PR (a gating decision, a prior incident) is
    not reported as drift. Only rows whose Notes cite at least one such PR are
    examined.

    A ``gated DATE`` row is reported when ``DATE`` is earlier than ``today``
    (UTC unless given) or when the status carries no readable date, so a park
    whose gate has passed cannot hide behind a stale status. Gate findings are
    advisory: nothing is written.

    Two rows whose normalised item text overlaps at Jaccard
    :data:`DUPLICATE_SIMILARITY` (0.9) or more are reported as a duplicate
    pair: both ids and the earlier surviving id are named.

    A ``ready`` row whose Notes carry a ``Verify: python3 -m unittest ...``
    command naming a module that does not resolve under ``home`` (the repo
    root; cwd when omitted) is reported, so a row cannot be scheduled with a
    test that does not exist yet. Rows without a unittest Verify command are
    not checked.

    Every open row (not ``done``/``dropped``) must cite a
    ``docs/behaviour-contract.md`` section in its Item or Notes cell; an
    uncited row is reported as ``missing_contract_citation``. A cited section
    that does not exist among the contract's numbered headings (or a contract
    that cannot be read) is reported as ``invalid_contract_citation``.
    """
    cutoff = _as_date(today)
    findings: list[dict] = []
    unchecked: list[dict] = []
    for item in items:
        if item["state"] == "gated":
            findings.extend(_gate_findings(item, cutoff))
            continue
        kind = DOCTOR_KINDS.get(item["state"])
        if not kind:
            continue
        refs = (
            pr_refs(item["notes"])
            if item["state"] == "in_progress"
            else merged_claim_refs(item["notes"])
        )
        merged = None
        for number in refs:
            state = resolve(number)
            if state is None:
                unchecked.append({"id": item["id"], "state": item["state"], "pr": number})
                continue
            if str(state).strip().upper() == "MERGED":
                merged = number
                break
        if merged is None:
            continue
        if item["state"] == "in_progress":
            message = f"{item['id']} is in_progress but PR #{merged} is merged - mark it done"
        elif item["state"] == "ready":
            message = f"{item['id']} is ready but PR #{merged} is already merged - drop or rewrite it"
        else:
            message = f"{item['id']} is pending but PR #{merged} is already merged - drop or rewrite it"
        findings.append(
            {
                "kind": kind,
                "id": item["id"],
                "state": item["state"],
                "item": item["item"],
                "pr": merged,
                "pr_state": "MERGED",
                "notes": item["notes"],
                "message": message,
            }
        )
    findings.extend(_duplicate_findings(items))
    root = Path(home) if home is not None else Path.cwd()
    findings.extend(_verify_findings(items, root))
    findings.extend(_contract_findings(items, root))
    return {"findings": findings, "unchecked": unchecked}


def _status_text(state: str, today: str | None) -> str:
    if state == "done":
        day = today or datetime.now(timezone.utc).date().isoformat()
        return f"done {day}"
    return state


def _content_cells(line: str) -> tuple[list[str], bool]:
    """Split a table row into inner cells, preserving whether it has a trailing pipe."""
    body = line[1:]
    trailing = body.endswith("|")
    if trailing:
        body = body[:-1]
    return body.split("|"), trailing


def set_status(
    text: str,
    item_id: str,
    state: str,
    note: str | None = None,
    today: str | None = None,
) -> str:
    """Return ``text`` with one backlog row's status (and notes) replaced.

    The row must already exist. Only the cells of that row change; line count,
    row order, column layout and every other row are preserved. ``done`` is
    written as ``done YYYY-MM-DD`` (UTC unless ``today`` is given) to match the
    file's convention. Raises :class:`BacklogError` when the row is missing or
    ambiguous, or the state is not writable.
    """
    problems = conflict_problems(text)
    if problems:
        raise BacklogConflictError(
            "backlog is not parseable safely: "
            + "; ".join(problems[:5])
            + " - resolve the conflict or deduplicate the rows first"
        )
    state = (state or "").strip()
    if state not in WRITABLE_STATES:
        raise BacklogError(f"unknown state {state!r}; choose from {', '.join(WRITABLE_STATES)}")
    item_id = (item_id or "").strip()
    if not item_id:
        raise BacklogError("a backlog id is required")
    if note is not None:
        if "|" in note:
            raise BacklogError("notes cannot contain '|' (it would split the table row)")
        note = " ".join(note.splitlines()).strip()

    lines = text.splitlines(keepends=True)
    inside = False
    columns: dict[str, int] | None = None
    match_at = -1
    for index, raw in enumerate(lines):
        stripped = raw.rstrip("\r\n").strip()
        if stripped.startswith("## "):
            inside = stripped.lower().startswith(SECTION.lower())
            continue
        if not inside or not stripped.startswith("|") or _SEPARATOR.match(stripped.replace(" ", "")):
            continue
        cells, _ = _content_cells(stripped)
        if columns is None:
            names = [cell.strip().lower() for cell in cells]
            if "id" in names and "status" in names:
                columns = {name: pos for pos, name in enumerate(names)}
            continue
        id_col = columns["id"]
        if id_col >= len(cells) or cells[id_col].strip() != item_id:
            continue
        if match_at >= 0:
            raise BacklogError(f"backlog id {item_id!r} appears more than once")
        match_at = index

    if columns is None:
        raise BacklogError(f"no backlog table found under {SECTION!r}")
    if note is not None and "notes" not in columns:
        raise BacklogError("backlog table has no notes column")
    if match_at < 0:
        raise BacklogError(
            f"unknown id {item_id!r}; run ./agentsctl backlog to list ids"
        )

    raw = lines[match_at]
    ending = raw[len(raw.rstrip("\r\n")):]
    cells, trailing = _content_cells(raw.rstrip("\r\n").strip())
    if len(cells) < len(columns):
        raise BacklogError(
            f"backlog row {item_id!r} has {len(cells)} cells but the header has {len(columns)}"
        )
    cells[columns["status"]] = f" {_status_text(state, today)} "
    if note is not None:
        cells[columns["notes"]] = f" {note} "
    rebuilt = "|" + "|".join(cells) + ("|" if trailing else "")
    lines[match_at] = rebuilt + ending
    return "".join(lines)


_GATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _cell(value: str, name: str, *, allow_empty: bool = False) -> str:
    text = " ".join((value or "").splitlines()).strip()
    if not text and not allow_empty:
        raise BacklogError(f"{name} is required")
    if "|" in text:
        raise BacklogError(f"{name} cannot contain '|' (it would split the table row)")
    return text


def add_item(
    text: str,
    item_id: str,
    area: str,
    item: str,
    size: str,
    gate: str | None = None,
    note: str | None = None,
    home: Path | str | None = None,
) -> str:
    """Return ``text`` with one new row appended to the backlog table.

    The row is written as ``ready``, or ``gated YYYY-MM-DD`` when ``gate`` is
    given. Every other byte of the file is preserved. Raises
    :class:`BacklogError` when the id already exists, the table has no matching
    column, a value cannot live in a table cell, or the row's
    ``docs/behaviour-contract.md`` citation is missing or names a section the
    contract does not have.
    """
    problems = conflict_problems(text)
    if problems:
        raise BacklogConflictError(
            "backlog is not parseable safely: "
            + "; ".join(problems[:5])
            + " - resolve the conflict or deduplicate the rows first"
        )
    item_id = _cell(item_id, "id")
    values = {
        "id": item_id,
        "area": _cell(area, "area"),
        "item": _cell(item, "item"),
        "size": _cell(size, "size"),
        "status": "ready",
        "notes": _cell(note, "note", allow_empty=True),
    }
    if gate is not None:
        gate = _cell(gate, "gate")
        if not _GATE.match(gate):
            raise BacklogError(f"gate {gate!r} is not a YYYY-MM-DD date")
        values["status"] = f"gated {gate}"

    lines = text.splitlines(keepends=True)
    inside = False
    names: list[str] | None = None
    last_table_at = -1
    for index, raw in enumerate(lines):
        stripped = raw.rstrip("\r\n").strip()
        if stripped.startswith("## "):
            inside = stripped.lower().startswith(SECTION.lower())
            continue
        if not inside or not stripped.startswith("|"):
            continue
        if names is None:
            candidate = [cell.strip().lower() for cell in _cells(stripped)]
            if "id" not in candidate or "status" not in candidate:
                continue
            names = candidate
            last_table_at = index
            continue
        if _SEPARATOR.match(stripped.replace(" ", "")):
            last_table_at = index
            continue
        cells = _cells(stripped)
        if len(cells) > names.index("id") and cells[names.index("id")] == item_id:
            raise BacklogError(f"backlog id {item_id!r} already exists")
        last_table_at = index

    if names is None:
        raise BacklogError(f"no backlog table found under {SECTION!r}")
    missing = [column for column in values if column not in names]
    if missing:
        raise BacklogError(f"backlog table has no {', '.join(missing)} column(s)")
    row_item = {"item": values["item"], "notes": values["notes"]}
    if not has_contract_citation(row_item):
        raise BacklogError(
            f"{item_id} must cite a {CONTRACT_DOC} section in the Item or Notes cell "
            f"(e.g. '{CONTRACT_DOC} §6')"
        )
    try:
        sections = contract_sections(home)
    except BacklogError as exc:
        raise BacklogError(
            f"{item_id} contract citation cannot be validated: {exc}"
        ) from exc
    invalid = invalid_contract_citations(row_item, sections)
    if invalid:
        cited = ", ".join(f"§{section}" for section in invalid)
        raise BacklogError(
            f"{item_id} cites {CONTRACT_DOC} {cited} which does not exist - "
            f"valid sections are {valid_section_range(sections)}"
        )

    last = lines[last_table_at]
    if last.endswith("\r\n"):
        ending = "\r\n"
    elif last.endswith("\n"):
        ending = "\n"
    else:
        ending = ""
    row = "| " + " | ".join(values.get(name, "") for name in names) + " |"
    lines.insert(last_table_at + 1, row + ending)
    return "".join(lines)


# Track 0 org.json usage audit (option C, msg_17979008016207e7298):
# every top-level key of system/config/org.json is classified as ``read`` (a
# code path consumes it, with the files that name it), ``unread`` (no consumer:
# delete in Track 1) or ``local_override`` (a host-local AGENTS_ORG_CONFIG
# value replaces or disables it; documented, not deleted). The audit is static
# and read-only: it never edits org.json.
ORG_CONFIG_CALLERS = {
    "web": "agentsctl web (deploy.web_bind, Systemd unit template) + restart against the panel",
    "outbox": "outbox.web_ui_recipients (outbox.py:121) — recipients for `--to web`",
    "workspace": "workspace.extra_dirs grants (runner.resolve_extra_dirs, checkout_guard.py:274)",
    "disk": "diskmon.load_config (diskmon.py:105) + `agentsctl disk` thresholds",
    "hooks": "agentsctl hook runner (hooks.py:984 HookRunner fires message.start/tool.pre/tool.post/tool.fail/run.end)",
    "tool_guards": "system/hooks/guard-tool.py:392 `_load_rules` (every tool.pre decision)",
    "stop_policy": "stop_policy.config_for (stop_policy.py:111, supervisor.py:115, turn_budget_preflight.py:128)",
    "deviation": "config.py:1823-1840 + deviation.py:2215 (deviation workflow max_reopens)",
    "limits": "context budget, per-verb caps, WIP checkpoints, prompt limits (prompts.py, runner.py, selfcheck.py, task_budget.py)",
    "spend": "metrics.configure_peak_window / peak-window deferral (cli.py:8742, cli.py:8969, metrics.py:222) + cache_hit_warn_delta_pp",
    "provider_lanes": "Org.load consent allowlist (config.py:1438-1467); providers.py names it",
    "agents": "Org.load AgentConfig map (config.py:1339-1388) — every run, prompt, guard uses agents.<name>",
    "projects": "Org.load ProjectConfig map + project-scoped inbox/dispatch (config.py:1600-1625, project.py)",
    "locations": "location.load + scheduler site windows (scheduler.py:224, routing.py, supervisor.py:472, config.py:1911)",
    "schedules": "schedule_store.load_schedules (system/config/schedules.json, legacy inline fallback) + scheduler.seed/fire_due (scheduler.py:295, 417) + `agentsctl schedules` + web backlog",
    "prompt": "prompts.build_prompt memory/journal/notes/skills/repo-map budgets (prompts.py:114-280)",
    "memory": "memory.py human_answers/journals + prompts.py:3067 + supervisor.py:709 (journal_digest_days)",
    "retention": "gc.load_policy (gc.py:66-85)",
    "policies": "result_guard.verify_policy (result_guard.py:112), delegation_budget.py:54, chain_guard.py:65",
    "external_callers": "ingress.validate_registry (ingress.py:129) + external ingress auth",
    "sendwork": "preflight.review_claim/review_trigger (preflight.py:305,323) + low_power (low_power.py:51)",
    "pr_events": "pr_events.is_enabled/dedupe_seconds/handle_event (pr_events.py:65,84) + Org.pr_events (config.py:1355,1958,2082) + web webhook dispatch (web.py:736,1646-1672)",
}

ORG_CONFIG_CONSUMERS = dict(ORG_CONFIG_CALLERS)

# Keys whose values a host-local ``AGENTS_ORG_CONFIG`` file replaces or turns
# off instead of using the shipped value (system/config/README.md "Site registry
# override"); the audit reports them as ``local_override`` so the rewrite does
# not delete a shipped default that a site overrides.
ORG_CONFIG_LOCAL_OVERRIDES = {
    "schedules": "the schedule store (system/config/schedules.json or the sibling of AGENTS_ORG_CONFIG, or AGENTS_SCHEDULES_CONFIG) replaces the whole schedules list; office disables sched_self_improvement there (legacy inline overlay still loads)",
    "projects": "office replaces the project list in ~/.config/agents/org.office.json (agents-local, upstream-app, showcase-local), no merge",
    "agents": "office overlay replaces the agents block (org/ROSTER.md:36)",
}

# Top-level keys the loader reads with no fallback default: a missing (or
# wrong-typed) key refuses to load instead of defaulting. The audit lists them
# as ``read_with_no_default``; defaults in the config with no reader are the
# ``unread`` rows and are listed as ``defaults_with_no_reader``.
ORG_CONFIG_READ_WITHOUT_DEFAULT = {
    "agents": "Org.load requires a non-empty object; missing raises ConfigError",
}


def org_config_audit(config: dict, *, consumers: dict | None = None, overrides: dict | None = None) -> dict:
    """Classify every top-level ``org.json`` key as read / unread / local_override.

    Zero unclassified keys is the Track 0 acceptance measure. Unknown keys are
    reported as ``unread`` (no consumer) so a new key added during the rewrite
    fails the audit visibly instead of slipping through: the audit is a guard on
    the freeze, not a report of intent. ``read_with_no_default`` names the keys
    the loader reads without a fallback default and ``defaults_with_no_reader``
    lists shipped defaults with no reader.
    """
    if not isinstance(config, dict):
        raise ValueError("org.json must be a JSON object")
    consumers = ORG_CONFIG_CONSUMERS if consumers is None else consumers
    overrides = ORG_CONFIG_LOCAL_OVERRIDES if overrides is None else overrides
    rows: list[dict] = []
    for key in config:
        if key in overrides:
            rows.append(
                {
                    "key": key,
                    "class": "local_override",
                    "caller": overrides[key],
                }
            )
        elif key in consumers:
            rows.append(
                {
                    "key": key,
                    "class": "read",
                    "caller": consumers[key],
                }
            )
        else:
            rows.append({"key": key, "class": "unread", "caller": "no consumer: delete in Track 1"})
    counts = {"read": 0, "unread": 0, "local_override": 0}
    for row in rows:
        counts[row["class"]] += 1
    return {
        "ok": counts["unread"] == 0,
        "counts": counts,
        "unread": counts["unread"],
        "read_with_no_default": sorted(ORG_CONFIG_READ_WITHOUT_DEFAULT),
        "defaults_with_no_reader": [
            row["key"] for row in rows if row["class"] == "unread"
        ],
        "keys": rows,
        "total": len(rows),
    }


def render_org_config_audit(report: dict) -> str:
    lines = []
    for row in report["keys"]:
        lines.append(f"{row['key']:18} {row['class']:14} {row['caller']}")
    lines.append("")
    lines.append(
        f"read={report['counts']['read']} unread={report['counts']['unread']} "
        f"local_override={report['counts']['local_override']}"
    )
    no_default = report.get("read_with_no_default") or []
    no_reader = report.get("defaults_with_no_reader") or []
    lines.append("read with no default: " + (", ".join(no_default) or "(none)"))
    lines.append("defaults with no reader: " + (", ".join(no_reader) or "(none)"))
    return "\n".join(lines)


def _concise_notes(notes: str, limit: int = 40) -> str:
    """Clip notes but always keep cited PR refs: they are how an agent acts."""
    clipped = concise.short(notes, limit)
    refs = re.findall(r"(?:PR\s*#|#)\d+", notes or "")
    missing = [ref for ref in dict.fromkeys(refs) if ref not in clipped]
    return " ".join([clipped, *missing]).strip()


def render_rows(
    items: list[dict],
    totals: dict[str, int],
    upcoming: dict | None = None,
    path: Path | None = None,
    concise_mode: bool = False,
) -> str:
    """Render a backlog listing; ``concise_mode`` keeps only actionable fields."""
    if concise_mode:
        lines = [
            concise.line(
                [
                    item["id"],
                    item["state"],
                    item["size"],
                    concise.short(item["item"], 60),
                    _concise_notes(item["notes"]),
                ]
            )
            for item in items
        ]
        summary = "  ".join(
            f"{state}={totals[state]}" for state in STATES if totals[state]
        )
        if summary:
            lines.append(summary)
        if upcoming:
            lines.append(concise.hint(f"{upcoming['id']} {concise.short(upcoming['item'], 60)}"))
        return "\n".join(lines) if lines else "(no backlog items)"
    if not items:
        return "(no backlog items)"
    rows = [
        [
            item["id"],
            item["state"],
            item["size"],
            concise.short(item["item"], 60),
            concise.short(item["notes"], 40),
        ]
        for item in items
    ]
    lines = [str(path), "", concise.table(rows, ["id", "status", "size", "item", "notes"]), ""]
    lines.append("  ".join(f"{state}={totals[state]}" for state in STATES if totals[state]))
    if upcoming:
        lines.append(f"next ready: {upcoming['id']} {upcoming['item']}")
    return "\n".join(lines)
