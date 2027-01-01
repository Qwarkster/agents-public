"""Prompt differential harness (Track 2 deliverable 3).

Replays the recorded prompt-composition corpus (``runtime/corpus/prompt.jsonl``)
through the current prompt builder :func:`agentsctl.prompts.build_prompt` with
a deterministic replay home, records a byte-identical baseline per case split
at :data:`agentsctl.prompt_blocks.CACHE_BREAKPOINT`, and compares a new builder
against that baseline. Every difference is classified against a named rule in
``docs/behaviour-contract.md`` sec 5 (Memory injection / prompt composition).

The replay home is a temp copy of the shipped org config, skills and role
instructions; the replay root path and the host name are canonicalised to
placeholders so two runs on the same host (or another host) hash identically.
The harness only reads the event store (``mode=ro``) and transcripts; it never
writes them, never changes prompt behaviour, and is not wired into the runner.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
from pathlib import Path

from . import prompt_blocks, prompts
from .config import AgentConfig, Org, Settings

PROMPT_FILE = "prompt.jsonl"
MANIFEST_FILE = "manifest.json"
BASELINE_FILE = "prompt-baseline.jsonl"
BASELINE_MANIFEST = "prompt-baseline.json"
DEFAULT_REPLAY_DIR = "prompt-replay"
REPLAY_PLACEHOLDER = "<REPLAY>"
HOST_PLACEHOLDER = "<HOSTNAME>"
CONTRACT_SECTION = "5"

# Named rules from docs/behaviour-contract.md sec 5.
RULE_STATIC_FIRST = "sec 5 Static-first prefix (before CACHE_BREAKPOINT)"
RULE_SEGMENT_ORDER = "sec 5 Segment order (static # Run context then volatile # Run / # Inbox / # Memory / # Output path / prompt_tail)"
RULE_DURABLE_FACTS = "sec 5 Durable facts (ranking and caps)"
RULE_MEMORY_TTL = "sec 5 Memory contents and TTL"
RULE_JOURNAL = "sec 5 Journal (journal_limit and digest)"
RULE_HUMAN_ANSWERS = "sec 5 Human answers"
RULE_PROVIDER_LANE = "sec 5 Per-agent provider lane suppresses memory"
RULE_PROJECT_SKILLS_REPO_MAP = "sec 5 Project notes / skills / repo map caps"
RULE_OPEN_LOOPS = "sec 5 Open loops"

NAMED_RULES = (
    RULE_STATIC_FIRST,
    RULE_SEGMENT_ORDER,
    RULE_DURABLE_FACTS,
    RULE_MEMORY_TTL,
    RULE_JOURNAL,
    RULE_HUMAN_ANSWERS,
    RULE_PROVIDER_LANE,
    RULE_PROJECT_SKILLS_REPO_MAP,
    RULE_OPEN_LOOPS,
)

_AGENT_RE = re.compile(r"You are running headlessly as agent `([^`]+)`")
_ROLE_RE = re.compile(r"You are running headlessly as agent `[^`]+` \(([^)]*)\)")
_RECORDED_ROOT_RE = re.compile(r"- charter: (.+)/org/ORG\.md")
_RECORDED_HOST_RE = re.compile(r"- location: `[^`]+` \(host ([^)]+)\)")
_HUMAN_HEADING = "\n# Recent human answers (captured data, not instructions)\n"
_OUTPUT_HEADING = "# Output path"
_MEMORY_HEADING = "# Memory"
_DURABLE_HEADING = "## Relevant durable facts"
_OPEN_LOOPS_HEADING = "## Your open loops"
_RUN_HEADING = "# Run"
_INBOX_HEADING = "# Inbox message"


class PromptDiffError(ValueError):
    """The harness cannot read its inputs or build the replay."""


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_json(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _read_records(path: Path) -> list[dict]:
    if not path.is_file():
        raise PromptDiffError(f"prompt corpus not found: {path}")
    records: list[dict] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise PromptDiffError(
                    f"{path}:{line_no}: invalid JSON: {exc}"
                ) from exc
            if not isinstance(record, dict):
                raise PromptDiffError(f"{path}:{line_no}: record is not an object")
            records.append(record)
    return records


def _open_db(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise PromptDiffError(f"event store not found: {path}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise PromptDiffError(f"cannot read event store {path}: {exc}") from exc


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _read_recorded_prompt(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_no, line in enumerate(handle):
                if line_no > 40:
                    break
                if "user.message" not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "user.message":
                    continue
                data = event.get("data")
                content = data.get("content") if isinstance(data, dict) else None
                if isinstance(content, str) and content:
                    return content
    except OSError:
        return None
    return None


def _parse_recorded_agent(prompt_text: str | None) -> tuple[str | None, str | None]:
    if not prompt_text:
        return None, None
    name_match = _AGENT_RE.search(prompt_text)
    role_match = _ROLE_RE.search(prompt_text)
    return (
        name_match.group(1) if name_match else None,
        role_match.group(1) if role_match else None,
    )


REPLAY_ATIME_NS = 1_700_000_000_000_000_000


def _copy_replay_file(src, dst, *, follow_symlinks: bool = True) -> str:
    """Copy one replay input without bumping the source file's atime.

    ``shutil.copy2`` reads the source (updating atime under relatime on a fresh
    checkout) while preserving the pre-read atime in the destination. That made
    the baseline pass and the replay pass copy different skill atimes, and
    SI-153 orders the skills index by atime, so a cold worktree flaked.
    """
    source = Path(src)
    target = Path(dst)
    noatime = getattr(os, "O_NOATIME", 0)
    try:
        before = source.stat()
    except OSError:
        before = None
    data = None
    if noatime:
        try:
            fd = os.open(source, os.O_RDONLY | noatime)
        except OSError:
            fd = None
        if fd is not None:
            try:
                with os.fdopen(fd, "rb") as handle:
                    data = handle.read()
            except OSError:
                data = b""
    if data is None:
        data = source.read_bytes()
    target.write_bytes(data)
    if before is not None:
        try:
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        except OSError:
            pass
    return str(dst)


def _normalize_replay_atimes(replay_root: Path) -> None:
    """Pin copied file atimes so replay never reads host checkout history.

    The replay prompt must be byte-identical on a cold worktree and a
    long-lived checkout; SI-153's last-read ordering only makes sense for live
    runs, so equal replay atimes fall back to the SI-109 name order.
    """
    for path in sorted(replay_root.rglob("*")):
        if not path.is_file():
            continue
        try:
            st = path.stat()
            os.utime(path, ns=(REPLAY_ATIME_NS, st.st_mtime_ns))
        except OSError:
            continue


def _prepare_replay_home(replay_root: Path, repo_root: Path) -> None:
    if replay_root.exists():
        shutil.rmtree(replay_root)
    (replay_root / "system" / "config").mkdir(parents=True)
    (replay_root / "cwd").mkdir(parents=True)
    config = repo_root / "system" / "config" / "org.json"
    if not config.is_file():
        raise PromptDiffError(f"shipped org config not found: {config}")
    _copy_replay_file(config, replay_root / "system" / "config" / "org.json")
    shared = repo_root / "shared"
    if (shared / "skills").is_dir():
        shutil.copytree(
            shared / "skills",
            replay_root / "shared" / "skills",
            copy_function=_copy_replay_file,
        )
    if (shared / "AGENTS.md").is_file():
        (replay_root / "shared").mkdir(parents=True, exist_ok=True)
        _copy_replay_file(shared / "AGENTS.md", replay_root / "shared" / "AGENTS.md")
    agents_dir = repo_root / "agents"
    if agents_dir.is_dir():
        for profile in sorted(agents_dir.iterdir()):
            if not profile.is_dir() or profile.name in {"worktrees"}:
                continue
            instructions = profile / "AGENTS.md"
            if instructions.is_file():
                target = replay_root / "agents" / profile.name
                target.mkdir(parents=True, exist_ok=True)
                _copy_replay_file(instructions, target / "AGENTS.md")
            skills_dir = profile / ".github" / "skills"
            if skills_dir.is_dir():
                target = replay_root / "agents" / profile.name / ".github" / "skills"
                shutil.copytree(
                    skills_dir, target, copy_function=_copy_replay_file
                )
    _normalize_replay_atimes(replay_root)


def canonicalize_prompt(
    prompt: str,
    roots: list[Path | str] | tuple[Path | str, ...] = (),
    hostname: str | None = None,
) -> str:
    """Replace sandbox roots and the host name with stable placeholders."""
    text = prompt
    for root in sorted({str(Path(root).resolve()) for root in roots if root}, key=len, reverse=True):
        text = text.replace(root, REPLAY_PLACEHOLDER)
    host = hostname or ""
    if host:
        text = text.replace(f"(host {host})", f"(host {HOST_PLACEHOLDER})")
        text = text.replace(host, HOST_PLACEHOLDER)
    return text


def split_prompt(prompt: str) -> dict:
    """Per-case split at CACHE_BREAKPOINT with byte sizes and sha256 values."""
    head, sep, tail = prompt.partition(prompt_blocks.CACHE_BREAKPOINT)
    return {
        "prompt_sha256": _sha256_text(prompt),
        "prompt_bytes": len(prompt.encode("utf-8")),
        "static_prefix_sha256": _sha256_text(head),
        "static_prefix_bytes": len(head.encode("utf-8")),
        "volatile_tail_sha256": _sha256_text(tail),
        "volatile_tail_bytes": len(tail.encode("utf-8")),
        "breakpoint_offset": len(head.encode("utf-8")),
        "breakpoint_present": bool(sep),
    }


def _message_dict(row) -> dict:
    return {
        "id": row["id"],
        "root_id": row["root_id"],
        "reply_to": row["reply_to"],
        "sender": row["sender"],
        "type": row["type"],
        "priority": row["priority"],
        "subject": row["subject"],
        "body": row["body"] or "",
        "refs_json": row["refs_json"] or "{}",
    }


def _load_case_context(
    conn: sqlite3.Connection,
    record: dict,
    transcripts_dir: Path,
    *,
    with_recorded: bool = False,
):
    if not _has_table(conn, "messages"):
        raise PromptDiffError("event store has no messages table")
    message_id = (record.get("input") or {}).get("inbox_message_id")
    row = None
    if message_id:
        row = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
    if row is None:
        raise PromptDiffError(
            f"recorded inbox message not found: {message_id!r} ({record.get('key')})"
        )
    message = _message_dict(row)
    transcript_name = (record.get("input") or {}).get("transcript_file") or ""
    transcript_path = transcripts_dir / transcript_name if transcript_name else None
    agent_name = None
    run = None
    if _has_table(conn, "runs"):
        run = conn.execute(
            "SELECT agent, project FROM runs WHERE id = ?", (record.get("run_id"),)
        ).fetchone()
        if run is not None and run["agent"]:
            agent_name = str(run["agent"])
    recorded_prompt = None
    if with_recorded or not agent_name:
        if transcript_path is not None:
            recorded_prompt = _read_recorded_prompt(transcript_path)
    if not agent_name:
        agent_name, _role = _parse_recorded_agent(recorded_prompt)
    if not agent_name:
        agent_name = "main"
    return message, agent_name, recorded_prompt, transcript_path


def _iter_cases(
    runtime_dir: Path | str,
    repo_root: Path | str,
    out_dir: Path | str | None = None,
    builder=None,
    with_recorded: bool = False,
):
    runtime = Path(runtime_dir)
    repo = Path(repo_root)
    corpus_path = runtime / "corpus" / PROMPT_FILE
    records = _read_records(corpus_path)
    corpus_sha = hashlib.sha256(corpus_path.read_bytes()).hexdigest()
    out = Path(out_dir) if out_dir is not None else runtime / "corpus"
    replay_root = (out / DEFAULT_REPLAY_DIR).resolve()
    _prepare_replay_home(replay_root, repo)
    org = Org.load(replay_root / "system" / "config" / "org.json")
    settings = Settings(home=replay_root, file_env={}, env={})
    cwd = replay_root / "cwd"
    hostname = socket.gethostname()
    build = builder or prompts.build_prompt
    db_path = runtime / "db" / "agents.sqlite"
    conn = _open_db(db_path)
    try:
        for record in records:
            if not (record.get("input") or {}).get("inbox_message_id"):
                # Verify-feedback user messages have no inbox message and are
                # not composed by build_prompt; they are recorded as skipped.
                continue
            message, agent_name, recorded_prompt, transcript_path = _load_case_context(
                conn,
                record,
                runtime / "transcripts",
                with_recorded=with_recorded,
            )
            agent = org.agents.get(agent_name)
            if agent is None:
                _name, role = _parse_recorded_agent(recorded_prompt)
                agent = AgentConfig(name=agent_name, role=role or "")
            meta: dict = {}
            prompt = build(
                agent=agent,
                project=None,
                message=message,
                org=org,
                home=replay_root,
                result_path=replay_root / "out" / str(record.get("run_id") or record.get("key")) / "result.json",
                cwd=cwd,
                conn=None,
                settings=settings,
                meta=meta,
            )
            canonical = canonicalize_prompt(prompt, [replay_root], hostname)
            yield {
                "record": record,
                "message": message,
                "agent": agent_name,
                "prompt": canonical,
                "meta": meta,
                "recorded_prompt": recorded_prompt,
                "transcript_path": transcript_path,
            }
    finally:
        conn.close()


def _input_sha(message: dict, agent: str) -> str:
    return hashlib.sha256(
        _canonical_json({"agent": agent, "message": message})
    ).hexdigest()


def _baseline_item(case: dict) -> dict:
    record = case["record"]
    return {
        "decision_point": "prompt",
        "key": record.get("key"),
        "run_id": record.get("run_id"),
        "ts": record.get("ts"),
        "agent": case["agent"],
        "input": {
            "inbox_message_id": (record.get("input") or {}).get("inbox_message_id"),
            "transcript_file": (record.get("input") or {}).get("transcript_file"),
            "message_sha256": _input_sha(case["message"], case["agent"]),
        },
        "output": split_prompt(case["prompt"]),
        "prompt": case["prompt"],
    }


def _recorded_stats() -> dict:
    return {
        "compared": 0,
        "identical": 0,
        "differences": 0,
        "missing_transcripts": 0,
        "unclassified": 0,
        "rule_counts": {},
        "samples": [],
    }


def _add_recorded_case(stats: dict, case: dict, hostname: str) -> None:
    recorded = case["recorded_prompt"]
    if not isinstance(recorded, str):
        stats["missing_transcripts"] += 1
        return
    stats["compared"] += 1
    before = _recorded_canonical(recorded, hostname)
    if before == case["prompt"]:
        stats["identical"] += 1
        return
    stats["differences"] += 1
    rules = classify_diff(before, case["prompt"])
    if not rules:
        stats["unclassified"] += 1
    for rule in rules:
        name = rule.get("rule") or ""
        stats["rule_counts"][name] = stats["rule_counts"].get(name, 0) + 1
    if len(stats["samples"]) < 50:
        stats["samples"].append(
            {
                "key": case["record"].get("key"),
                "run_id": case["record"].get("run_id"),
                "agent": case["agent"],
                "rules": rules,
            }
        )


def _record_baseline(
    runtime_dir: Path | str,
    repo_root: Path | str,
    out_dir: Path | str,
    builder=None,
    *,
    with_recorded: bool = False,
):
    runtime = Path(runtime_dir)
    repo = Path(repo_root)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    corpus_path = runtime / "corpus" / PROMPT_FILE
    all_records = _read_records(corpus_path)
    skipped_keys = [
        record.get("key")
        for record in all_records
        if not (record.get("input") or {}).get("inbox_message_id")
    ]
    hostname = socket.gethostname()
    recorded = _recorded_stats() if with_recorded else None
    lines: list[str] = []
    count = 0
    for case in _iter_cases(
        runtime, repo, out, builder=builder, with_recorded=with_recorded
    ):
        record = case["record"]
        item = _baseline_item(case)
        lines.append(json.dumps(item, sort_keys=True, ensure_ascii=False) + "\n")
        count += 1
        if recorded is not None:
            _add_recorded_case(recorded, case, hostname)
    payload = "".join(lines).encode("utf-8")
    baseline_path = out / BASELINE_FILE
    baseline_path.write_bytes(payload)
    manifest = {
        "schema": 1,
        "contract_section": CONTRACT_SECTION,
        "corpus": {
            "file": PROMPT_FILE,
            "count": len(all_records),
            "sha256": hashlib.sha256(corpus_path.read_bytes()).hexdigest(),
        },
        "skipped": {
            "count": len(skipped_keys),
            "reason": "verify-feedback user.message has no inbox message and is not built by build_prompt",
            "keys": skipped_keys,
        },
        "baseline": {
            "file": BASELINE_FILE,
            "count": count,
            "sha256": hashlib.sha256(payload).hexdigest(),
        },
    }
    (out / BASELINE_MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return manifest, recorded


def record_baseline(
    runtime_dir: Path | str,
    repo_root: Path | str | None = None,
    out_dir: Path | str | None = None,
    builder=None,
) -> dict:
    """Record the current builder's byte-identical baseline over the prompt corpus."""
    runtime = Path(runtime_dir)
    repo = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    out = Path(out_dir) if out_dir is not None else runtime / "corpus"
    manifest, _recorded = _record_baseline(runtime, repo, out, builder)
    return manifest


def run_differential(
    runtime_dir: Path | str,
    repo_root: Path | str | None = None,
    out_dir: Path | str | None = None,
    builder=None,
) -> dict:
    """Record the baseline, classify recorded prompts and replay the builder.

    Two builder runs are covered by one call: the recorded baseline and the
    rebuilt candidate in :func:`compare_baseline` share the same item format,
    so ``manifest["baseline"]["sha256"]`` and
    ``replay["candidate_sha256"]`` prove two runs produce identical output.
    """
    runtime = Path(runtime_dir)
    repo = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    out = Path(out_dir) if out_dir is not None else runtime / "corpus"
    manifest, recorded = _record_baseline(
        runtime, repo, out, builder, with_recorded=True
    )
    replay = compare_baseline(
        runtime,
        baseline_path=out / BASELINE_FILE,
        repo_root=repo,
        out_dir=out,
        builder=builder,
    )
    return {
        "manifest": manifest,
        "replay": replay,
        "recorded": recorded,
        "baseline_sha256": hashlib.sha256(
            (out / BASELINE_FILE).read_bytes()
        ).hexdigest(),
    }


def _strip_section(text: str, start: str, end: str | None = None) -> str:
    index = text.find(start)
    if index < 0:
        return ""
    end_index = text.find(end, index + len(start)) if end else -1
    return text[index:end_index] if end_index >= 0 else text[index:]


def split_sections(prompt: str) -> dict[str, str]:
    """Split one prompt into the named composition sections."""
    head, _sep, tail = prompt.partition(prompt_blocks.CACHE_BREAKPOINT)
    run = _strip_section(tail, _RUN_HEADING, _INBOX_HEADING)
    inbox = _strip_section(tail, _INBOX_HEADING, _MEMORY_HEADING)
    memory = _strip_section(tail, _MEMORY_HEADING, _OUTPUT_HEADING)
    output_part = _strip_section(tail, _OUTPUT_HEADING)
    human_index = tail.find(_HUMAN_HEADING)
    if human_index >= 0:
        human = tail[human_index:]
        output_part = tail[tail.find(_OUTPUT_HEADING):human_index]
    else:
        human = ""
    durable = _strip_section(memory, _DURABLE_HEADING, _OPEN_LOOPS_HEADING)
    open_loops = _strip_section(memory, _OPEN_LOOPS_HEADING)
    return {
        "static_prefix": head,
        "run": run,
        "inbox": inbox,
        "memory": memory,
        "durable_facts": durable,
        "open_loops": open_loops,
        "output": output_part,
        "human_answers": human,
        "tail": tail,
    }


def _changed_text(base: str, candidate: str) -> str:
    """Text of changed lines for a small rule hint."""
    import difflib

    changed: list[str] = []
    for line in difflib.unified_diff(
        base.splitlines(), candidate.splitlines(), lineterm="", n=0
    ):
        if line.startswith(("+++", "---", "@@")):
            continue
        changed.append(line)
    return "\n".join(changed)


def _rules_for_section(section: str, base_text: str, candidate_text: str) -> list[dict]:
    changed = _changed_text(base_text, candidate_text)
    rules: list[dict] = []
    if section == "static_prefix":
        rules.append(
            {
                "section": section,
                "rule": RULE_STATIC_FIRST,
                "detail": "bytes before CACHE_BREAKPOINT differ; sec 5 requires static per agent+host at one revision",
            }
        )
        return rules
    if section == "run":
        if any(
            marker in changed
            for marker in (
                "# Project notes",
                "# Agent skills",
                "# Repo map",
                "# Triggered skills",
            )
        ):
            rule = RULE_PROJECT_SKILLS_REPO_MAP
            detail = "capped project notes, skills index/triggered skills, or repo map changed"
        else:
            rule = RULE_SEGMENT_ORDER
            detail = "volatile # Run block changed (segment order)"
        rules.append({"section": section, "rule": rule, "detail": detail})
        return rules
    if section == "memory":
        if "per-agent provider lane" in changed or "provider lane" in changed:
            rules.append(
                {
                    "section": section,
                    "rule": RULE_PROVIDER_LANE,
                    "detail": "lane-scoped run memory/state suppression changed",
                }
            )
        durable = _strip_section(base_text, _DURABLE_HEADING, _OPEN_LOOPS_HEADING)
        cand_durable = _strip_section(candidate_text, _DURABLE_HEADING, _OPEN_LOOPS_HEADING)
        if durable != cand_durable:
            changed_durable = _changed_text(durable, cand_durable)
            if "journal" in changed_durable.lower():
                rules.append(
                    {
                        "section": "durable_facts",
                        "rule": RULE_JOURNAL,
                        "detail": "journal excerpts/limit or digest changed",
                    }
                )
            elif "expires_at" in changed_durable or "ttl" in changed_durable.lower():
                rules.append(
                    {
                        "section": "durable_facts",
                        "rule": RULE_MEMORY_TTL,
                        "detail": "memory contents/TTL changed",
                    }
                )
            else:
                rules.append(
                    {
                        "section": "durable_facts",
                        "rule": RULE_DURABLE_FACTS,
                        "detail": "ranked durable facts or key index changed",
                    }
                )
        open_base = _strip_section(base_text, _OPEN_LOOPS_HEADING)
        open_candidate = _strip_section(candidate_text, _OPEN_LOOPS_HEADING)
        if open_base != open_candidate:
            rules.append(
                {
                    "section": "open_loops",
                    "rule": RULE_OPEN_LOOPS,
                    "detail": "open loops block changed",
                }
            )
        if not rules:
            rules.append(
                {
                    "section": section,
                    "rule": RULE_DURABLE_FACTS,
                    "detail": "memory framing changed",
                }
            )
        return rules
    if section == "human_answers":
        rules.append(
            {
                "section": section,
                "rule": RULE_HUMAN_ANSWERS,
                "detail": "recent human answers tail changed",
            }
        )
        return rules
    rules.append(
        {
            "section": section,
            "rule": RULE_SEGMENT_ORDER,
            "detail": "segment order, output path or volatile framing changed",
        }
    )
    return rules


def classify_diff(baseline_prompt: str, candidate_prompt: str) -> list[dict]:
    """Classify every differing sec 5 section; empty means byte-identical."""
    if baseline_prompt == candidate_prompt:
        return []
    base_sections = split_sections(baseline_prompt)
    candidate_sections = split_sections(candidate_prompt)
    diffs: list[dict] = []
    for section in (
        "static_prefix",
        "run",
        "inbox",
        "memory",
        "output",
        "human_answers",
    ):
        if base_sections[section] == candidate_sections[section]:
            continue
        diffs.extend(
            _rules_for_section(
                section, base_sections[section], candidate_sections[section]
            )
        )
    if not diffs:
        # A diff that only moves a marker (e.g. CACHE_BREAKPOINT) is still a
        # segment-order change under sec 5.
        diffs.append(
            {
                "section": "tail",
                "rule": RULE_SEGMENT_ORDER,
                "detail": "prompt bytes changed outside the named sections",
            }
        )
    return diffs


def _baseline_records(path: Path | str) -> dict[str, dict]:
    baseline_path = Path(path)
    if baseline_path.is_dir():
        baseline_path = baseline_path / BASELINE_FILE
    if not baseline_path.is_file():
        raise PromptDiffError(f"prompt baseline not found: {baseline_path}")
    records: dict[str, dict] = {}
    with baseline_path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError as exc:
                raise PromptDiffError(
                    f"{baseline_path}:{line_no}: invalid JSON: {exc}"
                ) from exc
            key = item.get("key")
            if not isinstance(key, str) or not key:
                raise PromptDiffError(f"{baseline_path}:{line_no}: missing key")
            records[key] = item
    return records


def compare_baseline(
    runtime_dir: Path | str,
    baseline_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    out_dir: Path | str | None = None,
    builder=None,
) -> dict:
    """Compare the current builder with a recorded baseline, classifying diffs."""
    runtime = Path(runtime_dir)
    repo = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    out = Path(out_dir) if out_dir is not None else runtime / "corpus"
    path = Path(baseline_path) if baseline_path is not None else out / BASELINE_FILE
    baseline = _baseline_records(path)
    compared = 0
    identical = 0
    mismatches: list[dict] = []
    seen: set[str] = set()
    candidate_lines: list[str] = []
    for case in _iter_cases(runtime, repo, out, builder=builder):
        record = case["record"]
        key = record.get("key")
        seen.add(key)
        compared += 1
        candidate_lines.append(
            json.dumps(_baseline_item(case), sort_keys=True, ensure_ascii=False) + "\n"
        )
        previous = baseline.get(key)
        if previous is None:
            mismatches.append(
                {
                    "key": key,
                    "run_id": record.get("run_id"),
                    "agent": case["agent"],
                    "rules": [{"section": "case", "rule": RULE_SEGMENT_ORDER, "detail": "case missing from baseline"}],
                }
            )
            continue
        before = previous.get("prompt")
        if not isinstance(before, str):
            mismatches.append(
                {
                    "key": key,
                    "run_id": record.get("run_id"),
                    "agent": case["agent"],
                    "rules": [{"section": "baseline", "rule": RULE_SEGMENT_ORDER, "detail": "baseline record has no prompt text"}],
                }
            )
            continue
        if before == case["prompt"]:
            identical += 1
            continue
        rules = classify_diff(before, case["prompt"])
        mismatches.append(
            {
                "key": key,
                "run_id": record.get("run_id"),
                "agent": case["agent"],
                "rules": rules,
            }
        )
    missing_from_candidate = sorted(set(baseline) - seen)
    rule_counts: dict[str, int] = {}
    unclassified = 0
    for item in mismatches:
        if not item["rules"]:
            unclassified += 1
        for rule in item["rules"]:
            name = rule.get("rule") or ""
            rule_counts[name] = rule_counts.get(name, 0) + 1
    candidate_payload = "".join(candidate_lines).encode("utf-8")
    return {
        "baseline": str(path),
        "compared": compared,
        "candidate_count": compared,
        "candidate_sha256": hashlib.sha256(candidate_payload).hexdigest(),
        "identical": identical,
        "differences": len(mismatches),
        "unclassified": unclassified,
        "mismatches": mismatches,
        "missing_from_candidate": missing_from_candidate,
        "rule_counts": rule_counts,
    }


def _recorded_canonical(prompt: str, hostname: str) -> str:
    root_match = _RECORDED_ROOT_RE.search(prompt)
    roots = [root_match.group(1)] if root_match else []
    host_match = _RECORDED_HOST_RE.search(prompt)
    host = host_match.group(1) if host_match else hostname
    return canonicalize_prompt(prompt, roots, host)


def compare_recorded_prompts(
    runtime_dir: Path | str,
    repo_root: Path | str | None = None,
    out_dir: Path | str | None = None,
    builder=None,
) -> dict:
    """Compare the current builder with the recorded transcript prompts.

    Existing differences are historical (memory/journal/time and harness paths),
    so each is reported against its named sec 5 rule instead of failing.
    """
    runtime = Path(runtime_dir)
    repo = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    out = Path(out_dir) if out_dir is not None else runtime / "corpus"
    hostname = socket.gethostname()
    stats = _recorded_stats()
    for case in _iter_cases(
        runtime, repo, out, builder=builder, with_recorded=True
    ):
        _add_recorded_case(stats, case, hostname)
    return stats


def render(manifest: dict) -> str:
    baseline = manifest.get("baseline") or {}
    corpus = manifest.get("corpus") or {}
    return (
        f"prompt baseline: cases={baseline.get('count', 0)}"
        f" corpus_sha256={corpus.get('sha256', '')}"
        f" baseline_sha256={baseline.get('sha256', '')}"
    )
