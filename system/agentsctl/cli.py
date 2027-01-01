"""agentsctl — operate the agent org."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import artifacts, attachments as attachments_store, attribution, backlog as backlog_store, backup, backup_area, canary_slot, freeze as freeze_store, body_trim, chain_guard, corpus as corpus_store, corpus_harness as corpus_harness_store, ctx as ctx_store, branches as branch_store, branch_hygiene, briefs as briefs_store, checkout_guard, claims as claims_store, cleanup as cleanup_store, concise, db, deploy as deploy_mod, deviation, email_intake, equivalence, eval_suite, finish as finish_store, gates, join as join_store, external, gc as gc_store, inbox, ingress, location, loopback as loopback_store, mbt, memory as memory_store, metrics, metrics_router, metrics_shared, notifier, org_cap, outbox, overlap, plans as plans_store, pr_cache, pr_events, preflight, prompt_blocks, prompts, project as project_store, project_report, project_setup, repeats as repeats_store, restart as restart_mod, retention, routing, runner, schedule_store, scheduler, settle as settle_mod, shadow, skills as skills_store, snapshot as snapshot_store, stop_policy, tailscale, tools as tools_store, trace as trace_store, track4_onweek, untrusted, update as update_mod, wave as wave_store, worktree as worktree_store
from .config import ConfigError, LEAD_ROLE_MARKER, Org, Settings, office_registry_drift, profile_frontmatter_issue, skill_frontmatter_issues, update_json_atomic
from .inbox import Mailbox
from .models import MESSAGE_TYPES, PRIORITIES, Envelope, ValidationError
from .review_verdict import (
    comment_verdict,
    review_verdict,
    review_verdict_detail,
    verdict_head_sha,
    verdict_head_state,
)
from .supervisor import Supervisor


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _settings(args) -> Settings:
    settings = Settings.load(Path(args.home) if getattr(args, "home", None) else None)
    if getattr(args, "full_output", False):
        env = dict(settings.env)
        env["AGENTS_CONTEXT_FULL_OUTPUT"] = "1"
        settings = Settings(home=settings.home, file_env=settings.file_env, env=env)
    return settings


def _open(args):
    settings = _settings(args)
    org = Org.load(settings.org_config_path)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_db(conn, fast=True)
    db.register_agents(conn, org, settings.home)
    db.register_projects(conn, org)
    return settings, org, conn, Mailbox(settings.mail_dir)


def _table(rows: list[list[str]], headers: list[str]) -> str:
    if not rows:
        return "(empty)"
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(str(cell)))
    lines = ["  ".join(str(header).ljust(widths[i]) for i, header in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def _indent(text: str, prefix: str) -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def _short(value: str | None, limit: int = 60) -> str:
    if not value:
        return ""
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _json_out(payload) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def _location_name(settings) -> str:
    try:
        return location.load(settings).name
    except location.LocationError:
        return location.DEFAULT_LOCATION



def _projects_summary(org) -> str:
    if not org.projects:
        return "(none)"
    parts = []
    for slug in sorted(org.projects):
        project = org.projects[slug]
        owner = project.site or "local"
        scope = project.scope
        parts.append(f"{slug} (owner={owner}, scope={scope})")
    return ", ".join(parts)


def cmd_init(args) -> int:
    settings, org, conn, _ = _open(args)
    created: list[str] = []
    for agent in org.agents.values():
        profile = agent.profile_dir(settings.home)
        for path in (
            profile / ".github" / "agents",
            profile / ".github" / "skills",
            profile / "memory" / "journal",
        ):
            if not path.exists():
                path.mkdir(parents=True, exist_ok=True)
                created.append(str(path))
        facts = profile / "memory" / "facts.md"
        if not facts.exists():
            facts.write_text(f"# {agent.name} — durable facts\n", encoding="utf-8")
            created.append(str(facts))
        state = profile / "memory" / "state.json"
        if not state.exists():
            state.write_text(
                json.dumps({"agent": agent.name, "open_loops": [], "current_focus": ""}, indent=2) + "\n",
                encoding="utf-8",
            )
            created.append(str(state))
    scheduler.seed(conn, org, location=_location_name(settings))

    print(f"org home: {settings.home}")
    print(f"database: {settings.db_path}")
    print(f"agents:   {', '.join(sorted(org.agents))}")
    print(f"projects: {_projects_summary(org)}")
    print(f"schedules: {len(org.schedules)} configured")
    if created:
        print(f"created {len(created)} paths")

    missing = [a.name for a in org.agents.values() if not a.profile_file(settings.home).is_file()]
    if missing:
        print(f"\nwarning: missing agent profile file for: {', '.join(missing)}")
        for name in missing:
            print(f"  expected {org.agents[name].profile_file(settings.home)}")

    report = deploy_mod.check(settings, org)
    bind = report["bind"]
    try:
        unit_path, changed = deploy_mod.write_rendered_unit(settings, org)
    except ConfigError as exc:
        print(f"\ndeploy: cannot render panel unit: {exc}")
    else:
        state = "written" if changed else "unchanged"
        print(f"\ndeploy: panel bind {bind['host']}:{bind['port']} ({state}) {unit_path}")
    if not bind["loopback"]:
        print(
            f"warning: web bind {bind['host']}:{bind['port']} exposes the panel beyond loopback "
            "(system/config/org.json web.host); confirm this is the reviewed value"
        )
    if report["dropins"]:
        print("\nwarning: existing drop-in differs from templates (init left it untouched):")
        for item in report["dropins"]:
            print(f"  {deploy_mod.describe_dropin(item)}")
        print("  replace it with system/config/org.json web.host/web.port, then re-run ./agentsctl init")

    print("\nnext:")
    print("  agentsctl send --to main --operator --subject 'Say hello' --body 'Reply with a one-line greeting.' --run")
    print("  agentsctl daemon")
    conn.close()
    return 0 if not missing else 1


def _copilot_check(settings: Settings, env: dict[str, str]) -> tuple[bool, str, bool, bool]:
    """Probe the copilot launcher; return (ok, detail, critical, warning).

    A ``FileNotFoundError`` is a warning, not a critical failure, on the host as
    well as inside a run sandbox: the supervisor launches the CLI itself, so a
    launcher missing from ``PATH`` (host ``home`` carries only a dangling
    ``/usr/local/bin/copilot`` symlink) does not stop runs. Set
    ``AGENTSCTL_REQUIRE_COPILOT=1`` to make absence critical again. A launcher
    that starts but exits non-zero stays critical either way.
    """
    copilot = settings.copilot_bin
    try:
        completed = subprocess.run(
            [copilot, "--version"], capture_output=True, text=True, timeout=25, env=env
        )
        if completed.returncode == 0:
            output = (completed.stdout or completed.stderr).strip()
            return True, (output.splitlines()[0] if output else "?"), True, False
        output = (completed.stdout or completed.stderr).strip()
        return False, (output.splitlines()[0] if output else f"{copilot} exited {completed.returncode}"), True, False
    except FileNotFoundError as exc:
        detail = str(exc)
        required = (settings.get("AGENTSCTL_REQUIRE_COPILOT") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        if required:
            return False, detail, True, False
        where = "run sandbox" if env.get("AGENTS_AGENT") else "host PATH"
        launcher = Path(copilot)
        suffix = (
            "the supervisor launches the CLI, so runs still work — "
            "set AGENTS_COPILOT_BIN if they do not"
        )
        if launcher.is_symlink():
            detail = f"launcher not on {where} (dangling {copilot}; {suffix})"
        else:
            detail = f"launcher not on {where} ({copilot}; {suffix})"
        return False, detail, False, True
    except (subprocess.SubprocessError, OSError) as exc:
        return False, str(exc), True, False


def _skill_label(path: Path) -> str:
    """``<profile>/<skill>`` for a ``<profile>/.github/skills/<skill>/SKILL.md``."""
    parts = path.parts
    if len(parts) >= 5 and parts[-4:-2] == (".github", "skills"):
        return f"{Path(*parts[:-4]).name}/{parts[-2]}"
    return path.parent.name


def _skill_body_check(org: Org, home: Path) -> tuple[bool, str]:
    """Skill bodies over ``skill_bytes`` (SI-148): the index line is enough."""
    cap = prompt_blocks._skill_body_limit(org)
    oversized = prompt_blocks.oversized_skill_bodies(
        [agent.profile_dir(home) for agent in org.agents.values()], cap
    )
    if not oversized:
        return True, f"none over {cap} B"
    labels = [f"{_skill_label(path)} {size} B" for path, size in oversized[:3]]
    detail = f"{len(oversized)} over {cap} B: " + ", ".join(labels)
    if len(oversized) > len(labels):
        detail += f" (+{len(oversized) - len(labels)} more)"
    return False, detail


def cmd_config(args) -> int:
    settings = _settings(args)
    path = Path(args.file) if getattr(args, "file", None) else settings.org_config_path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"no org config at {path}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"error: {path}: invalid JSON: {exc}", file=sys.stderr)
        return 2
    report = backlog_store.org_config_audit(data)
    report["path"] = str(path)
    try:
        freeze_info = freeze_store.read(settings.home)
    except freeze_store.FreezeError as exc:
        print(f"error: freeze: {exc}", file=sys.stderr)
        return 2
    report["freeze"] = freeze_info["active"]
    report["freeze_source"] = freeze_info["source"]
    report["freeze_resume"] = freeze_info["resume"]
    # Typed loader check: shipped org.json and the effective (host) config.
    shipped = settings.home / "system" / "config" / "org.json"
    candidates = [("host", path)]
    if shipped.resolve() != path.resolve():
        candidates.insert(0, ("shipped", shipped))
    loads = []
    for label, candidate in candidates:
        try:
            org = Org.load(candidate)
        except ConfigError as exc:
            loads.append(
                {"label": label, "path": str(candidate), "ok": False, "error": str(exc)}
            )
        else:
            store = schedule_store.store_path(candidate)
            loads.append(
                {
                    "label": label,
                    "path": str(candidate),
                    "ok": True,
                    "agents": len(org.agents),
                    "projects": len(org.projects),
                    "schedules": len(org.schedules),
                    "schedule_store": str(store),
                }
            )
    report["load"] = loads
    report["load_ok"] = all(item["ok"] for item in loads)
    report["ok"] = bool(report["ok"]) and report["load_ok"]
    store_path = schedule_store.store_path(path)
    report["schedule_store"] = {
        "path": str(store_path),
        "exists": store_path.is_file(),
        "schedules": len(schedule_store.load_raw_schedules(path)),
    }
    if getattr(args, "json", False) or getattr(args, "format", None) == "json":
        _json_out(report)
    else:
        print(f"{path}\n")
        print(backlog_store.render_org_config_audit(report))
        for item in loads:
            if item["ok"]:
                print(
                    f"load {item['label']}: ok ({item['agents']} agents, "
                    f"{item['projects']} projects, {item['schedules']} schedules) "
                    f"{item['schedule_store']}"
                )
            else:
                print(f"load {item['label']}: error: {item['error']}")
    return 0 if report["ok"] else 1


def cmd_doctor(args) -> int:
    settings = Settings.load(Path(args.home) if getattr(args, "home", None) else None)
    checks: list[tuple[str, bool, str, bool]] = []  # name, ok, detail, critical
    warnings: list[str] = []

    checks.append(("home", settings.home.is_dir(), str(settings.home), True))
    try:
        root_strays = checkout_guard.root_strays(settings.home)
    except Exception as exc:  # read-only probe must never break doctor
        checks.append(("root strays", True, f"skipped: probe error: {exc}", False))
    else:
        if root_strays is None:
            checks.append(("root strays", True, "skipped: not a git checkout", False))
        else:
            checks.append(
                (
                    "root strays",
                    not root_strays,
                    "none"
                    if not root_strays
                    else f"{len(root_strays)} untracked path(s): {', '.join(root_strays[:5])}; "
                    f"{checkout_guard.STRAY_OUTPUT_REMEDY}",
                    False,
                )
            )
    env = settings.subprocess_env()
    copilot_ok, copilot_detail, copilot_critical, copilot_warning = _copilot_check(settings, env)
    checks.append(("copilot", copilot_ok, copilot_detail, copilot_critical))
    if copilot_warning:
        warnings.append(f"copilot: {copilot_detail}")

    try:
        org = Org.load(settings.org_config_path)
        checks.append(("org config", True, f"{settings.org_config_path} ({len(org.agents)} agents)", True))
    except ConfigError as exc:
        org = None
        checks.append(("org config", False, str(exc), True))

    try:
        drift = stop_policy.turn_budget_drift(settings)
    except Exception as exc:  # read-only probe must never break doctor
        checks.append(("turn budget", False, f"probe error: {exc}", False))
    else:
        if drift is None:
            checks.append(
                (
                    "turn budget",
                    True,
                    f"loaded matches stop_policy.turn_budget ({stop_policy.turn_budget_for(settings)})",
                    False,
                )
            )
        else:
            detail = (
                f"loaded turn_budget {drift['loaded']} differs from "
                f"stop_policy.turn_budget {drift['configured']}"
            )
            if drift.get("source"):
                detail += f" ({drift['source']})"
            checks.append(("turn budget", False, detail, False))

    provider_keys = [
        "COPILOT_PROVIDER_TYPE",
        "COPILOT_PROVIDER_BASE_URL",
        "COPILOT_PROVIDER_API_KEY",
        "COPILOT_MODEL",
    ]
    missing = [key for key in provider_keys if not env.get(key)]
    key_value = env.get("COPILOT_PROVIDER_API_KEY") or ""
    masked = f"(set, {len(key_value)} chars)" if key_value else "(missing)"
    checks.append(
        (
            "provider",
            not missing,
            f"model={env.get('COPILOT_MODEL') or '(none)'} key={masked}"
            + (f" missing={','.join(missing)}" if missing else ""),
            True,
        )
    )

    env_file = settings.home / "copilot.env"
    if env_file.is_file():
        mode = stat.S_IMODE(env_file.stat().st_mode)
        ok = not (mode & 0o077)
        checks.append(("copilot.env perms", ok, oct(mode), False))
    else:
        checks.append(("copilot.env perms", False, "copilot.env missing", False))

    try:
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn, fast=True)
        conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        checks.append(("database", True, str(settings.db_path), True))
    except Exception as exc:
        conn = None
        checks.append(("database", False, str(exc), True))

    if conn is not None:
        try:
            stranded = gates.deadlocked(conn)
        except sqlite3.Error as exc:
            checks.append(("queued gates", False, f"probe error: {exc}", False))
        else:
            checks.append(
                (
                    "queued gates",
                    not stranded,
                    "no queued message is gated on a terminal blocker"
                    if not stranded
                    else "; ".join(
                        f"{item['id']} on {item['blockers'][0]['reason']}"
                        for item in stranded
                    ),
                    False,
                )
            )

    if org is not None:
        profiles_ok = True
        details = []
        for agent in org.agents.values():
            path = agent.profile_file(settings.home)
            issue = profile_frontmatter_issue(path) if path.is_file() else "missing"
            profiles_ok = profiles_ok and issue is None
            details.append(f"{agent.name}:{'ok' if issue is None else issue}")
        checks.append(("agent profiles", profiles_ok, ", ".join(details), False))
        skill_ok, skill_detail = _skill_body_check(org, settings.home)
        checks.append(("skill bodies", skill_ok, skill_detail, False))
        skill_files = sorted(
            path
            for agent in org.agents.values()
            for path in agent.profile_dir(settings.home)
            .joinpath(".github", "skills")
            .glob("*/SKILL.md")
            if path.is_file()
        )
        skill_issues = skill_frontmatter_issues(skill_files)
        checks.append(
            (
                "skill frontmatter",
                not skill_issues,
                f"{len(skill_files)} skills ok" if not skill_issues else "; ".join(skill_issues),
                True,
            )
        )
        workspace_dirs = runner.resolve_extra_dirs(settings, org)
        missing_dirs = [
            raw
            for raw in org.extra_dirs
            if _workspace_path(raw, settings.home) not in workspace_dirs
        ]
        shipped_registry = settings.home / "system" / "config" / "org.json"
        try:
            drift = office_registry_drift(settings.org_config_path, shipped_registry)
        except Exception as exc:
            checks.append(("office registry", False, f"probe error: {exc}", False))
        else:
            checks.append(
                (
                    "office registry",
                    not drift,
                    "matches shipped site allowlist"
                    if not drift
                    else "projects not assigned to office: " + ", ".join(drift),
                    False,
                )
            )
        checks.append(
            (
                "workspace dirs",
                not missing_dirs,
                (", ".join(str(path) for path in workspace_dirs) or "(none)")
                + (f" missing={','.join(missing_dirs)}" if missing_dirs else ""),
                False,
            )
        )
        missing_projects = []
        for slug in sorted(org.projects):
            configured = org.projects[slug].workdir(settings.home)
            if configured is not None and not configured.is_dir():
                missing_projects.append(f"{slug}={configured}")
        checks.append(
            (
                "project paths",
                not missing_projects,
                (
                    f"{len(org.projects)} project path(s) ok"
                    if not missing_projects
                    else "missing=" + ",".join(missing_projects)
                ),
                False,
            )
        )
    checks.append(
        (
            "sandbox host",
            runner.sandbox_available(),
            "ready" if runner.sandbox_available() else "missing prerequisites (bwrap/slirp4netns/tun)",
            False,
        )
    )

    email = None
    try:
        from .notifier import load_email_config

        email = load_email_config(settings)
    except Exception:
        email = None
    checks.append(
        (
            "email",
            email is not None,
            f"{email.host}:{email.port} -> {','.join(email.recipients)}" if email else "not configured (optional)",
            False,
        )
    )

    site = location.describe(settings)
    checks.append(
        (
            "location",
            site.get("configured", False),
            (
                f"{site['location']} on {site['hostname']} "
                f"peers={','.join(site['peers']) or '(none)'}"
                if site.get("configured")
                else site.get("error", "invalid")
            ),
            False,
        )
    )

    try:
        peer_report = tailscale.describe(settings, conn if conn is not None else None)
    except Exception as exc:  # read-only probe must never break doctor
        peer_report = {
            "configured": False,
            "enabled": tailscale.enabled(settings),
            "error": str(exc),
        }
    if not peer_report.get("enabled"):
        checks.append(("peer transport", True, "off (optional)", False))
    else:
        peer_ok = bool(peer_report.get("configured")) and not peer_report.get(
            "missing_secrets"
        )
        if peer_report.get("error"):
            peer_detail = peer_report["error"]
        else:
            names = ",".join(item["name"] for item in peer_report.get("peers") or []) or "(none)"
            peer_detail = (
                f"{peer_report.get('bind')}:{peer_report.get('port')} peers={names}"
                + (
                    f" missing_secrets={','.join(peer_report['missing_secrets'])}"
                    if peer_report.get("missing_secrets")
                    else ""
                )
            )
        checks.append(("peer transport", peer_ok, peer_detail, False))

    intake = email_intake.describe(settings)
    checks.append(
        (
            "email intake",
            intake.get("configured", False),
            (
                f"{intake.get('host')}:{intake.get('port')} {intake.get('mailbox')} "
                f"-> {intake.get('default_agent')}"
                if intake.get("configured")
                else "not configured (optional)"
            ),
            False,
        )
    )
    if intake.get("configured") and intake.get("peer_senders") and not intake.get("require_auth"):
        checks.append(
            (
                "email auth",
                False,
                "peer sites configured but AGENTS_EMAIL_REQUIRE_AUTH is off; "
                "peer mail is still authenticated, other senders are not",
                False,
            )
        )

    deploy_report = deploy_mod.check(settings, org)
    bind = deploy_report["bind"]
    checks.append(
        (
            "web bind",
            bind["loopback"],
            f"{bind['host']}:{bind['port']}"
            + ("" if bind["loopback"] else " (beyond loopback; reviewed in system/config/org.json)"),
            False,
        )
    )
    checks.append(
        (
            "deploy drop-ins",
            deploy_report["ok"],
            ", ".join(deploy_mod.describe_dropin(item) for item in deploy_report["dropins"])
            or "none",
            False,
        )
    )

    for binary in ("git", "gh"):
        path = shutil.which(binary)
        checks.append((binary, path is not None, path or "missing", binary == "git"))

    if shutil.which("gh"):
        try:
            completed = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=20)
            checks.append(("gh auth", completed.returncode == 0, "authenticated" if completed.returncode == 0 else "not authenticated", False))
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append(("gh auth", False, str(exc), False))

    as_json = bool(getattr(args, "json", False))
    rows = []
    for name, ok, detail, critical in checks:
        mark = "ok  " if ok else ("FAIL" if critical else "warn")
        rows.append([mark, name, _short(detail, 90)])
    if not as_json:
        print(_table(rows, ["", "check", "detail"]))

    if conn is not None:
        rows = []
        for row in conn.execute(
            "SELECT id, agent, next_run, enabled FROM schedules ORDER BY agent, next_run"
        ).fetchall():
            rows.append(
                [row["id"], row["agent"], mbt.mbt_short(row["next_run"]) or "-", "yes" if row["enabled"] else "no"]
            )
        if rows and not as_json:
            print("\nschedules:")
            print(_table(rows, ["id", "agent", "next run (MBT)", "enabled"]))
        conn.close()

    critical_failures = [name for name, ok, _, critical in checks if critical and not ok]
    if as_json:
        print(
            json.dumps(
                {
                    "ok": not critical_failures,
                    "checks": [
                        {"name": name, "ok": ok, "detail": detail, "critical": critical}
                        for name, ok, detail, critical in checks
                    ],
                    "warnings": warnings,
                    "critical_failures": critical_failures,
                }
            )
        )
        return 1 if critical_failures else 0
    if critical_failures:
        print(f"\ncritical failures: {', '.join(critical_failures)}")
        return 1
    return 0


def cmd_wave(args) -> int:
    settings, org, conn, mailbox = _open(args)
    try:
        if args.wave_command == "status":
            rows = wave_store.wave_status(conn, args.key)
            if args.json:
                _json_out(rows)
            else:
                print(f"{args.key}: {len(rows)} item row(s)")
                for row in rows:
                    print(f"  {row['id']:<8} {row['state']:<9} kickoff={row['kickoff']} root={row['root_id']}")
            return 0

        if args.to not in org.agents:
            raise ConfigError(f"unknown recipient {args.to!r}")
        items = wave_store.load_items(args.items)
        if not items:
            raise ConfigError("wave has no items")
        dropped = {} if args.no_dedupe else wave_store.find_claimed(conn, args.to, items)
        kept = [item for item in items if item["id"] not in dropped]
        body = wave_store.build_body(
            sprint=args.sprint,
            wave=args.wave,
            owner=args.to,
            repo=args.repo,
            slug=args.project or "-",
            policy=args.policy,
            items=kept,
            dropped=dropped,
        )
        key = args.idempotency_key or f"sprint-{args.sprint}-wave-{args.wave}"
        subject = args.subject or (
            f"Sprint {args.sprint} wave {args.wave}: {len(kept)} items "
            f"({', '.join(item['id'] for item in kept)})"
        )
        envelope = Envelope.from_dict(
            {
                "to": args.to,
                "from": args.sender,
                "type": "task",
                "subject": subject,
                "body": body,
                "project": args.project,
                "priority": args.priority,
                "idempotency_key": key,
                "refs": {"wave": key, "items": [item["id"] for item in kept], "dropped": dropped},
            }
        )
        message_id = inbox.enqueue(conn, envelope, mailbox, list(org.agents), org=org)
        for item in kept:
            claims_store.record(conn, envelope, wave_store.item_fingerprint(args.to, item))
        payload = {"id": message_id, "key": key, "items": [item["id"] for item in kept], "dropped": dropped}
        if args.json:
            _json_out(payload)
        else:
            print(f"queued wave {key} as {message_id} -> {args.to} ({len(kept)} items)")
            for item_id, peer in dropped.items():
                print(f"  code=duplicate {item_id} already claimed by {peer} (advisory, stray wins)")
        return 0
    finally:
        conn.close()


def cmd_send(args) -> int:
    sending_as_human = str(args.sender or "").strip().lower() == "human"
    # The sender column is metadata, not a credential: any agent shell can run
    # this CLI. A message may only claim ``human`` with the explicit operator
    # flag, which stamps refs.operator -- the marker a needs_input gate requires.
    if sending_as_human and not args.operator:
        raise ConfigError(
            "sending as 'human' needs --operator (the human is at the keyboard); "
            "agents must pass --from <agent>"
        )
    if args.operator and not sending_as_human:
        raise ConfigError("--operator is only valid with --from human")
    settings, org, conn, mailbox = _open(args)
    if args.to not in org.agents:
        raise ConfigError(f"unknown recipient {args.to!r}; known: {', '.join(sorted(org.agents))}")

    body = args.body or ""
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    if body == "-":
        body = sys.stdin.read()

    reply_to = args.reply_to
    root_id = args.root_id
    session_id = None
    project = args.project
    if reply_to:
        parent = conn.execute("SELECT * FROM messages WHERE id = ?", (reply_to,)).fetchone()
        if parent is None:
            raise ConfigError(f"reply target not found: {reply_to}")
        root_id = root_id or parent["root_id"]
        # A stored session id belongs to the agent run that owned the parent
        # message. Resuming it from a different agent's process fails with
        # SessionInUseError, so carry it only when the reply stays with the
        # same owner; the thread identity always carries over.
        if parent["recipient"] == args.to:
            session_id = parent["session_id"]
        project = project or parent["project"]

    # A form that leaves `project` empty must not cost the message its tag: the
    # subject/body paths and the PR's repository are enough to name it. Ambiguous
    # evidence names nothing, and a reply that inherited its parent's project is
    # already tagged. Resolve before routing so a redirect uses the inferred project.
    inferred = False
    if not project:
        found = attribution.Resolver(org, settings.home).resolve(
            subject=args.subject,
            body=body,
            refs={"pr": args.pr, "head_sha": args.sha},
        )
        if found.project:
            project = found.project
            inferred = True

    route = routing.classify(
        org,
        project_slug=project,
        subject=args.subject,
        body=body,
        site=location.load(settings).name,
    )
    if route.redirect and not args.allow_local:
        peer = location.load(settings).peer_address(route.peer) if route.peer else None
        requester = args.sender or "main"
        redirect_id = None
        if peer:
            item = outbox.enqueue(
                conn,
                settings,
                kind="hook",
                agent=requester,
                to=[peer],
                subject=routing.redirect_subject(args.subject),
                body=routing.redirect_body(
                    subject=args.subject,
                    body=body,
                    requester=requester,
                    site=location.load(settings).name,
                    message_id=reply_to,
                    project=route.project or "agents",
                    repo=route.repo,
                    owner=route.owner or "home",
                ),
                idempotency_key=args.idempotency_key,
            )
            redirect_id = getattr(item, "id", None) if item is not None else None
        ack = routing.ack_body(
            subject=args.subject,
            owner=route.owner or "owner",
            local_site=location.load(settings).name,
        )
        outbox.enqueue(
            conn,
            settings,
            kind="note",
            agent=requester,
            subject=f"Re: {args.subject}",
            body=ack,
            idempotency_key=f"ack:{args.idempotency_key or args.subject}",
        )
        conn.close()
        payload = {
            "redirected": True,
            **route.to_dict(),
            "peer_address": peer,
            "redirect_outbox_id": redirect_id,
        }
        if args.json:
            _json_out(payload)
        else:
            print(
                f"redirected: {route.project} is owned by {route.owner}; queued "
                f"{routing.REDIRECT_SUBJECT_PREFIX} for {route.peer or 'owner'} (no local dispatch)"
            )
        return 0

    refs = {"runner": args.runner} if args.runner and args.runner != "job" else {}
    if inferred:
        refs[attribution.SOURCE_KEY] = attribution.SOURCE_INFERRED
    if args.sha:
        refs["head_sha"] = args.sha
    if args.pr is not None:
        refs["pr"] = args.pr
    if getattr(args, "depends_on", None):
        try:
            refs["depends_on"] = gates.validate_deps(
                conn,
                gates.normalize_deps(args.depends_on),
                subject=args.subject,
                body=body,
                project=project,
            )
        except ValueError as exc:
            conn.close()
            raise ConfigError(str(exc)) from exc
    gate_deadline = getattr(args, "gate_deadline", None)
    gate_slack = getattr(args, "gate_slack", None)
    gate_slack = gate_slack if isinstance(gate_slack, str) else None
    gate_deadline = gate_deadline if isinstance(gate_deadline, str) else None
    if gate_deadline and gate_slack:
        conn.close()
        raise ConfigError("pass --gate-deadline or --gate-slack, not both")
    if gate_slack:
        try:
            refs["gate_deadline"] = gates.slack_deadline(gate_slack)
        except ValueError as exc:
            conn.close()
            raise ConfigError(str(exc)) from exc
    if gate_deadline:
        try:
            refs["gate_deadline"] = gates.validate_deadline(gate_deadline)
        except ValueError as exc:
            conn.close()
            raise ConfigError(
                f"--gate-deadline must be ISO UTC or auto:+<n><h|d|m>: {gate_deadline}"
            ) from exc
    if args.operator:
        refs[untrusted.OPERATOR_KEY] = untrusted.operator_marker(source="cli")
    key = preflight.equivalence_key(args.subject, refs, project, body)
    if key is not None:
        duplicate = preflight.find_duplicate_open(conn, key)
        if duplicate is not None and not args.force:
            print(
                f"duplicate: {duplicate} is open for {key['project'] or 'no project'} "
                f"#{key['pr']} @ {key['sha'] or 'head'} ({key['action']}); "
                "reply to it or pass --force",
                file=sys.stderr,
            )
            conn.close()
            return 3
    if args.type == "report" and not args.allow_ack:
        warning = preflight.ack_warning(conn, reply_to, body, refs)
        if warning:
            print(f"warn: {warning}", file=sys.stderr)

    # 2026-12-02 (#1100 cascade): bound how deep a reply chain may grow before
    # it is a chain of work about work. `--force` is the sender's acceptance.
    chain = chain_guard.verdict(
        conn,
        sender=args.sender or "human",
        msg_type=args.type,
        reply_to=reply_to,
        chain_policy=chain_guard.policy(org),
    )
    if not chain["allowed"] and not args.force:
        print(f"refused: {chain['detail']}", file=sys.stderr)
        if args.json:
            _json_out({**chain, "subject": args.subject, "to": args.to})
        conn.close()
        return 5

    envelope = Envelope.from_dict(
        {
            "to": args.to,
            "from": args.sender,
            "type": args.type,
            "subject": args.subject,
            "body": body,
            "project": project,
            "priority": args.priority,
            "reply_to": reply_to,
            "root_id": root_id,
            "idempotency_key": args.idempotency_key,
            "max_attempts": args.max_attempts or settings.max_attempts,
            "expects_reply": args.expects_reply,
            "session_id": session_id,
            "refs": refs,
        }
    )
    message_id = inbox.enqueue(conn, envelope, mailbox, list(org.agents), org=org)
    row = conn.execute(
        "SELECT state, cancel_detail FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    conn.close()

    detail = db.loads(row["cancel_detail"], {}) if row is not None else {}
    detail = detail if isinstance(detail, dict) else {}
    if row is not None and row["state"] == "cancelled" and detail.get("code") == "duplicate":
        # W9: the same recipient, subject and body was already sent inside the
        # dispatch dedupe window. Saying "queued" here would hide the drop.
        of = detail.get("of") or "an earlier copy"
        print(
            f"duplicate: {message_id} not queued (same recipient, subject and body as "
            f"{of}); change the text or wait out the window",
            file=sys.stderr,
        )
        if args.json:
            _json_out({**envelope.to_dict(), "id": message_id, "state": "cancelled", "duplicate_of": of})
        return 3

    if row is not None and row["state"] == "cancelled" and detail.get("code") == "review_claim":
        # S6: the head already carries a verdict, or the PR is already settled.
        ref = f"{detail.get('repo') or 'this repo'}#{detail.get('pr')}"
        if detail.get("refusal") in ("merged", "closed"):
            print(
                f"review_claim: {message_id} not queued ({ref} is "
                f"{detail['refusal']} @ {detail.get('sha') or 'head'}); "
                "merged or closed code needs no review",
                file=sys.stderr,
            )
        else:
            print(
                f"review_claim: {message_id} not queued ({ref} @ {detail.get('sha') or 'head'} "
                f"already has a verdict ({detail.get('verdict') or 'review'})); "
                "a moved head is a new review",
                file=sys.stderr,
            )
        if args.json:
            _json_out({
                **envelope.to_dict(),
                "id": message_id,
                "state": "cancelled",
                "review_claim": detail,
            })
        return 3

    if row is not None and row["state"] == "cancelled" and detail.get("code") == "review_trigger":
        # Review targeting: a reviewer run needs a stated trigger, and a
        # routine slice merge does not get one.
        print(
            f"review_trigger: {message_id} not queued (no trigger cited); state a risk "
            f"class ({', '.join(detail.get('risks') or [])}) or a human request, or merge "
            "on the PR body's test evidence",
            file=sys.stderr,
        )
        if args.json:
            _json_out({
                **envelope.to_dict(),
                "id": message_id,
                "state": "cancelled",
                "review_trigger": detail,
            })
        return 3

    if row is not None and row["state"] == "cancelled" and detail.get("code") == "turn_budget":
        # SI-134: the stated scope cannot fit in one run, so the task is
        # refused before dispatch and the sender splits it deliberately.
        print(
            f"turn_budget: {message_id} not queued ({detail.get('text') or 'stated scope exceeds the turn budget'})",
            file=sys.stderr,
        )
        if args.json:
            _json_out({
                **envelope.to_dict(),
                "id": message_id,
                "state": "cancelled",
                "turn_budget": detail,
            })
        return 3

    payload = {**envelope.to_dict(), "id": message_id}
    if not args.json:
        print(f"queued {message_id} -> {args.to} ({args.type})")

    summary = None
    if args.run:
        supervisor = Supervisor(settings, org)
        try:
            with supervisor.lock() as acquired:
                if not acquired:
                    print("another supervisor is running; message queued for it", file=sys.stderr)
                else:
                    summary = supervisor.run_once()
        finally:
            supervisor.close()
        if summary is not None and not args.json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))

    if args.json:
        _json_out({**payload, "run": summary})
    return 0


def cmd_submit(args) -> int:
    """External-caller ingress: thin wrapper over the same enqueue path as send."""
    settings, org, conn, mailbox = _open(args)
    try:
        if args.payload_file:
            payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ConfigError("--payload-file must contain a JSON object")
        else:
            body = args.body or ""
            if args.body_file:
                body = Path(args.body_file).read_text(encoding="utf-8")
            refs = json.loads(args.refs_json) if args.refs_json else {}
            payload = {
                "envelope_version": "0",
                "caller": args.caller,
                "caller_task_id": args.caller_task_id,
                "agent": args.agent,
                "task_class": args.task_class,
                "subject": args.subject,
                "body": body,
                "refs": refs,
                "expects_reply": args.expects_reply,
            }
            if args.project:
                payload["project"] = args.project
            if args.priority:
                payload["priority"] = args.priority
            if args.deadline_seconds is not None:
                payload["deadline_seconds"] = args.deadline_seconds
            if args.thread_id:
                payload["thread_id"] = args.thread_id
        key = preflight.equivalence_key(
            payload.get("subject"), payload.get("refs") or {}, payload.get("project")
        )
        if key is not None and not getattr(args, "force", False):
            duplicate = preflight.find_duplicate_open(conn, key)
            if duplicate is not None:
                print(
                    f"duplicate: {duplicate} is open for {key['project'] or 'no project'} "
                    f"#{key['pr']} @ {key['sha'] or 'head'} ({key['action']})",
                    file=sys.stderr,
                )
                return 3
        try:
            result, status = ingress.submit(
                conn,
                settings,
                org,
                payload,
                mailbox,
                presented_secret=args.secret,
                remote=args.remote,
            )
        except ingress.CallerError as exc:
            if args.json:
                _json_out({**exc.to_dict(), "status": exc.status})
            else:
                print(f"rejected ({exc.status} {exc.code}): {exc.message}", file=sys.stderr)
            return 2
    finally:
        conn.close()
    if args.json:
        _json_out({**result, "status": status})
    else:
        print(f"{'replayed' if result.get('idempotent_replay') else 'queued'} {result['task_id']} -> {payload.get('agent') or payload.get('to')}")
    return 0


def _project_repo(org, project: str | None) -> str | None:
    projects = getattr(org, "projects", None) or {}
    cfg = projects.get(project or "agents")
    return getattr(cfg, "repo", None)


def cmd_preflight(args) -> int:
    """Report whether a message or PR dispatch is redundant. Never enqueues."""
    guard_only = args.pr is not None and not (args.to and args.subject)
    if not guard_only and not (args.to and args.subject):
        print("error: pass --to and --subject, or --pr for the stale guard", file=sys.stderr)
        return 1
    try:
        _, org, conn, _ = _open(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        if guard_only:
            result = preflight.pr_guard(
                args.pr, args.repo or _project_repo(org, args.project), args.sha
            )
            if not result["available"]:
                warning = result.get("warning") or "gh unavailable"
                if args.json:
                    _json_out({"pr": args.pr, "guard": "unknown", "offline": True, "warning": warning})
                else:
                    print(f"warn (offline): could not read PR #{args.pr}: {warning}")
                return 0
            detail = (
                f"#{args.pr} state={result.get('state')} "
                f"head={result.get('head_sha')} expected={args.sha or 'any'}"
            )
            if result["stale"]:
                if result["merged"]:
                    reason = "merged"
                elif result.get("state") in ("MERGED", "CLOSED"):
                    reason = "closed"
                else:
                    reason = "head-mismatch"
                if args.json:
                    _json_out({**result, "guard": "stale", "reason": reason, "detail": detail})
                else:
                    print(f"stale ({reason}): {detail}")
                return 4
            if args.json:
                _json_out({**result, "guard": "fresh"})
            else:
                print(f"fresh: {detail}")
            return 0
        if args.to not in org.agents:
            print(
                f"error: unknown recipient {args.to!r}; known: {', '.join(sorted(org.agents))}",
                file=sys.stderr,
            )
            return 1
        refs = {key: value for key, value in (
            ("head_sha", args.sha),
            ("action", args.action),
        ) if value}
        if args.repo is None:
            args.repo = _project_repo(org, args.project)
        try:
            rejection = preflight.check(
                conn,
                args.to,
                args.subject,
                args.body or "",
                root_id=args.root_id,
                pr=args.pr,
                repo=args.repo,
                project=args.project,
                refs=refs,
                action=args.action,
            )
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if rejection is not None:
            db.audit(
                conn,
                "preflight",
                "message.preflight_rejected",
                args.to,
                {
                    "to": args.to,
                    "subject": args.subject,
                    "reason": rejection["reason"],
                    "by": "preflight",
                },
            )
            if args.json:
                _json_out({
                    "to": args.to,
                    "subject": args.subject,
                    "noop": True,
                    **rejection,
                })
            else:
                print(f"no-op ({rejection['reason']}): {rejection['detail']}")
            return 3
        if args.json:
            _json_out({
                "to": args.to,
                "subject": args.subject,
                "noop": False,
                "reason": None,
                "detail": None,
            })
        else:
            print(f"new work: {args.to} {args.subject!r}")
        return 0
    finally:
        conn.close()


def cmd_deviation(args) -> int:
    _, org, conn, mailbox = _open(args)
    command = getattr(args, "deviation_command", None) or "list"
    try:
        if command == "close":
            updated = deviation.close(conn, args.id, args.verdict)
            if updated is None:
                print(f"unknown deviation {args.id}", file=sys.stderr)
                conn.close()
                return 1
        elif command == "sweep":
            updated = deviation.sweep(conn, org, mailbox)
        else:
            updated = deviation.list_open(conn)
        if getattr(args, "json", False):
            _json_out(updated)
        elif command == "close":
            print(f"closed {updated['run_id']} — {updated['verdict']}")
        elif command == "sweep":
            print(
                f"retroactive opened: {len(updated['retroactive'])}; "
                f"escalated: {', '.join(updated['escalated']) or 'none'}"
            )
        else:
            if not updated:
                print("no open deviations")
            for row in updated:
                print(
                    f"{mbt.mbt_stamp(row['created_at'])} {row['trigger']} {row['run_id']} "
                    f"{row['message_id']} {row['agent']} ({row['declared_status']}) "
                    f"ticks={row['ticks']} — {row['observed']}"
                    + (f" [{row['note']}]" if row.get("note") else "")
                )
    finally:
        if command != "close" or updated is not None:
            pass
        conn.close()
    return 0


def _messages_payload(rows) -> list[dict]:
    """Row dicts plus the resolved project source, a stable read contract."""
    payload = [db.row_to_dict(row) for row in rows]
    for item in payload:
        refs = db.loads(item.get("refs_json"), {})
        item["project_source"] = attribution.source_of(item.get("project"), refs)
    return payload


def cmd_ls(args) -> int:
    _, _, conn, _ = _open(args)
    query = "SELECT * FROM messages WHERE 1=1"
    params: list = []
    if args.agent:
        query += " AND recipient = ?"
        params.append(args.agent)
    if getattr(args, "project", None):
        # Per-project view: only the exact slug, never an untagged row.
        query += " AND project = ?"
        params.append(args.project)
    if args.state:
        states = [state.strip() for state in args.state.split(",") if state.strip()]
        if "deviation" in states:
            # A deviation item is a normal task message; the state is derived
            # from the open row in the deviations table, not from messages.state.
            deviation.ensure_schema(conn)
            clauses = ["d.state = 'open'"]
            extra: list = []
            if args.agent:
                clauses.append("m.recipient = ?")
                extra.append(args.agent)
            if getattr(args, "project", None):
                clauses.append("m.project = ?")
                extra.append(args.project)
            rows = conn.execute(
                "SELECT m.* FROM messages m JOIN deviations d ON d.message_id = m.id"
                " WHERE " + " AND ".join(clauses) +
                " GROUP BY m.id ORDER BY m.created_at DESC LIMIT ?",
                [*extra, args.limit],
            ).fetchall()
            if args.json:
                _json_out(_messages_payload(rows))
                conn.close()
                return 0
            detailed = inbox.render_messages(rows)
            if concise.enabled(args):
                compact = inbox.render_messages(rows, concise_mode=True)
                concise.record_call("ls", detailed, compact, args=args, conn=conn, concise_mode=True)
                print(compact)
            else:
                concise.record_call("ls", detailed, detailed, args=args, conn=conn, concise_mode=False)
                print(detailed)
            conn.close()
            return 0
        query += f" AND state IN ({','.join('?' for _ in states)})"
        params.extend(states)
    if getattr(args, "category", None):
        categories = [item.strip() for item in args.category.split(",") if item.strip()]
        query += f" AND category IN ({','.join('?' for _ in categories)})"
        params.extend(categories)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(args.limit)
    rows = conn.execute(query, params).fetchall()
    gated = {}
    for row in rows:
        deps = gates.deps_for(row)
        if deps and not gates.is_released(row):
            gated[row["id"]] = {
                "on": deps,
                "deadline": gates.deadline_label(row),
            }
    if args.json:
        payload = _messages_payload(rows)
        for item in payload:
            if item["id"] in gated:
                item["gate"] = gated[item["id"]]
        _json_out(payload)
        conn.close()
        return 0
    detailed = inbox.render_messages(rows)
    if concise.enabled(args):
        compact = inbox.render_messages(rows, concise_mode=True)
        concise.record_call("ls", detailed, compact, args=args, conn=conn, concise_mode=True)
        print(compact)
    else:
        concise.record_call("ls", detailed, detailed, args=args, conn=conn, concise_mode=False)
        print(detailed)
    for message_id, gate in gated.items():
        print(f"gated: {message_id} on {', '.join(gate['on'])} (deadline {gate['deadline']})")
    conn.close()
    return 0


def _write_payload_bytes(conn, task_id: str) -> None:
    """Emit the canonical payload verbatim so poll and callback bytes match."""
    sys.stdout.buffer.write(external.payload_bytes(conn, task_id))
    sys.stdout.flush()


def cmd_result(args) -> int:
    """Canonical poll surface: the same bytes a callback would deliver."""
    _, _, conn, _ = _open(args)
    row = conn.execute("SELECT id FROM messages WHERE id = ? OR id LIKE ?", (args.id, args.id + "%")).fetchone()
    if row is None:
        print(inbox.unknown_message(args.id), file=sys.stderr)
        conn.close()
        return 1
    try:
        _write_payload_bytes(conn, row["id"])
    finally:
        conn.close()
    return 0


def cmd_finish(args) -> int:
    """One-call finish: write result.json edit-safely with verify validation (P2).

    Merge-writes the current result/checkpoint because the supervisor can
    refresh the checkpoint between a view and an edit. File and JSON inputs
    (``--summary-file``, ``--next-action-file``, ``--from-json`` /
    ``--result-file``) avoid shell quoting, omitting ``--summary`` keeps the
    existing summary, and ``--verify-only`` updates only the verify fields of
    an existing result.
    """
    settings, org, conn, _mailbox = _open(args)
    try:
        agent_name = (
            getattr(args, "agent", None) or settings.get("AGENTS_AGENT") or "main"
        ).strip()
        if agent_name not in org.agents:
            raise ConfigError(f"unknown agent: {agent_name}")
        try:
            result_path = finish_store.resolve_result_path(
                settings,
                result=getattr(args, "result", None),
                run_id=getattr(args, "run", None),
            )
            artifacts = [
                finish_store.parse_artifact(raw) for raw in (args.artifact or [])
            ]
            outbox_items = [
                finish_store.parse_outbox(raw) for raw in (args.outbox or [])
            ]
            for item in outbox_items:
                item["to"] = outbox.resolve_recipients(settings, item["to"])
            memories = [
                finish_store.parse_memory(raw) for raw in (args.memory or [])
            ]
            json_fields = finish_store.parse_result_files(
                list(getattr(args, "from_json", None) or [])
            )
            next_actions = list(json_fields.pop("next_actions", []) or [])
            next_actions += [
                finish_store.parse_next_action(raw) for raw in (args.next_action or [])
            ]
            for path in getattr(args, "next_action_file", None) or []:
                next_actions.extend(finish_store.parse_next_action_file(path))
            summary_parts = list(args.summary or [])
            for path in getattr(args, "summary_file", None) or []:
                summary_parts.append(
                    finish_store.read_text_file(path, label="--summary-file")
                )
        except finish_store.FinishError as exc:
            raise ConfigError(str(exc)) from exc
        summary = "\n".join(summary_parts) if summary_parts else None
        verify_only = bool(getattr(args, "verify_only", False))
        fields = dict(json_fields)
        if getattr(args, "status", None) is not None:
            fields["status"] = args.status
        if summary is not None:
            fields["summary"] = summary
        if getattr(args, "verify", None) is not None:
            fields["verify"] = args.verify
        if getattr(args, "verify_cwd", None) is not None:
            fields["verify_cwd"] = args.verify_cwd
        for key, extra in (
            ("artifacts", artifacts),
            ("questions", list(getattr(args, "question", None) or [])),
            ("next_actions", next_actions),
            ("memories", memories),
        ):
            if extra:
                fields[key] = [*list(fields.get(key) or []), *extra]
        if getattr(args, "recommendation", None) is not None:
            fields["recommendation"] = args.recommendation
        verify_cwd = fields.get("verify_cwd")
        repo_work = finish_store.detection_repo_work(
            Path(getattr(args, "cwd", None) or Path.cwd()), verify_cwd
        )
        try:
            report = finish_store.finish(
                settings=settings,
                org=org,
                conn=conn,
                agent_name=agent_name,
                result_path=result_path,
                fields=fields,
                repo_work=repo_work,
                journal=list(getattr(args, "journal", None) or []),
                outbox_items=outbox_items,
                verify_only=verify_only,
            )
        except finish_store.FinishError as exc:
            raise ConfigError(str(exc)) from exc
        if args.json:
            _json_out(report)
        elif report["ok"]:
            print(f"wrote {report['path']}")
            for warning in report["warnings"]:
                print(f"warning: {warning}")
            for path in report["journal"]:
                print(f"journaled to {path}")
            for item_id in report["outbox"]:
                print(f"queued outbox {item_id}")
        else:
            print(f"not written: {report['path']}", file=sys.stderr)
            for error in report["errors"]:
                print(f"error: {error}", file=sys.stderr)
            print(
                "fix and rerun; a done result in any git checkout (the org root"
                " counts) needs --verify '<runnable shell command>'",
                file=sys.stderr,
            )
        return 0 if report["ok"] else 2
    finally:
        conn.close()


def agent_show_payload(org: Org, name: str, home: Path) -> dict | None:
    """One agent's resolved config for ``show <agent>``; None when not an agent.

    Messages stay the primary id space: the caller tries a message first and
    falls back here, so an exact agent name resolves while `show msg_...` keeps
    its meaning.
    """
    agent = org.agents.get(name)
    if agent is None:
        return None
    profile = agent.profile_file(home)
    issue = profile_frontmatter_issue(profile) if profile.is_file() else "missing"
    return {
        "agent": agent.name,
        "role": agent.role,
        "description": agent.description,
        "profile": str(agent.profile_dir(home)),
        "profile_file": str(profile),
        "profile_ok": issue is None,
        "profile_issue": issue,
        "agent_id": agent.agent_name,
        "model": agent.model,
        "tier": agent.tier,
        "reasoning_effort": agent.reasoning_effort,
        "allow": list(agent.allow),
        "deny": list(agent.deny),
        "available_tools": list(agent.available_tools),
        "excluded_tools": list(agent.excluded_tools),
        "context_max_bytes": agent.context_max_bytes,
        "context_max_bytes_per_tool": agent.context_max_bytes_per_tool,
        "enabled": agent.enabled,
    }


def _cap_label(value: int | None) -> str:
    if value is None:
        return "unset"
    return "0 (disabled)" if value == 0 else str(value)


def render_agent_show(payload: dict) -> str:
    tools = ", ".join(payload["available_tools"]) or "all"
    excluded = ", ".join(payload["excluded_tools"]) or "-"
    caps = (
        f"{_cap_label(payload['context_max_bytes'])} B/run, "
        f"{_cap_label(payload['context_max_bytes_per_tool'])} B/tool"
    )
    return "\n".join(
        [
            f"{payload['agent']}  [agent]  {payload['role']}",
            f"description: {payload['description']}",
            f"profile: {payload['profile']} ({'ok' if payload['profile_ok'] else payload['profile_issue']})",
            f"id: {payload['agent_id']}  model: {payload['model'] or 'default'}  "
            f"tier: {payload['tier']}  effort: {payload['reasoning_effort'] or '-'}",
            f"allow: {', '.join(payload['allow']) or '-'}",
            f"deny: {', '.join(payload['deny']) or '-'}",
            f"tools: {tools}  excluded: {excluded}",
            f"context: {caps}",
            f"enabled: {'yes' if payload['enabled'] else 'no'}",
        ]
    )


def cmd_show(args) -> int:
    settings, org, conn, _ = _open(args)
    row = conn.execute("SELECT * FROM messages WHERE id = ? OR id LIKE ?", (args.id, args.id + "%")).fetchone()
    if row is None:
        agent_payload = agent_show_payload(org, args.id, settings.home)
        if agent_payload is not None:
            if getattr(args, "payload", False):
                print(f"{args.id} is an agent, not a message; use --json", file=sys.stderr)
                conn.close()
                return 2
            if args.json:
                _json_out(agent_payload)
            else:
                print(render_agent_show(agent_payload))
            conn.close()
            return 0
        print(inbox.unknown_message(args.id), file=sys.stderr)
        conn.close()
        return 1
    if getattr(args, "payload", False):
        try:
            _write_payload_bytes(conn, row["id"])
        finally:
            conn.close()
        return 0
    payload = db.row_to_dict(row)
    payload["cc"] = db.loads(payload.pop("cc_json", "[]"), [])
    payload["refs"] = db.loads(payload.pop("refs_json", "{}"), {})
    payload["project_source"] = attribution.source_of(payload.get("project"), payload["refs"])
    runs = []
    for run_row in conn.execute(
        "SELECT * FROM runs WHERE message_id = ? ORDER BY started_at", (row["id"],)
    ).fetchall():
        run = db.row_to_dict(run_row)
        run["result"] = db.loads(run.pop("result_json", None), None)
        run["tokens"] = db.loads(run.pop("tokens_json", None), {})
        runs.append(run)
    payload["runs"] = runs
    gate = gates.verdict(conn, row)
    if gate["state"] != "none":
        payload["gate"] = {
            key: value for key, value in gate.items() if key != "results"
        }
    events = conn.execute("SELECT COUNT(*) AS n FROM events WHERE run_id IN (SELECT id FROM runs WHERE message_id = ?)", (row["id"],)).fetchone()
    payload["event_count"] = int(events["n"])
    traces = None
    if args.trace:
        traces = [
            {"run_id": run["id"], "entries": trace_store.read_trace(settings.runtime_dir, run["id"])}
            for run in runs
        ]
        payload["trace"] = traces
    if args.json:
        _json_out(payload)
    elif concise.enabled(args):
        compact = inbox.render_show(
            payload, runs, payload["event_count"], concise_mode=True, body_text=payload["body"] or ""
        )
        concise.record_call(
            "show",
            json.dumps(payload, ensure_ascii=False, default=str),
            compact,
            args=args,
            conn=conn,
            concise_mode=True,
        )
        print(compact)
    else:
        print(f"{payload['id']}  [{payload['state']}]  {payload['type']} -> {payload['recipient']}")
        print(
            f"from: {payload['sender']}  project: {payload['project'] or '-'}"
            f" ({payload['project_source'] or 'untagged'})  priority: {payload['priority']}"
        )
        print(f"subject: {payload['subject']}")
        print(f"thread: {payload['root_id']}  reply_to: {payload['reply_to'] or '-'}")
        print(f"attempts: {payload['attempts']}/{payload['max_attempts']}  session: {payload['session_id'] or '-'}")
        if payload["state"] == "queued" and payload.get("not_before") and payload["not_before"] > db.iso():
            print(
                f"deferred: until {payload['not_before']}"
                f" ({inbox.defer_reason(payload['refs'])})"
            )
        if gate["state"] != "none":
            if gate["state"] in {"gated", "escalate"}:
                print(f"gate: {gate['state']} on {gates.describe(gate)} (deadline {gate['deadline']})")
            elif gate["state"] == "released":
                by = f" by {gate['overridden_by']}" if gate.get("overridden_by") else ""
                print(f"gate: released at {gate['released_at']}{by} (was on {', '.join(gate['deps'])})")
            elif gate["state"] == "ready":
                print(f"gate: ready to release (on {', '.join(gate['deps'])})")
        if payload["last_error"]:
            print(f"last error: {payload['last_error']}")
        stored_body = payload["body"] or ""
        if getattr(args, "full_body", False):
            print("\nbody (stored, untouched):\n" + (stored_body or "(empty)"))
        else:
            injected, body_stats = body_trim.trim_body(stored_body, message_id=payload["id"])
            if body_stats["message_trimmed"]:
                print(
                    f"\nbody (prompt-injected view; {body_stats['message_stripped_bytes']} bytes trimmed,"
                    " --full-body for the stored body):\n" + injected
                )
            else:
                print("\nbody:\n" + (stored_body or "(empty)"))
        if runs:
            print("\nruns:")
            table = []
            for run in runs:
                tokens = run["tokens"] or {}
                table.append(
                    [
                        run["id"],
                        run["status"],
                        str(run["exit_code"]),
                        f"{tokens.get('inputTokens', 0)}/{tokens.get('outputTokens', 0)}",
                        mbt.mbt_stamp(run["started_at"]) or "-",
                        run["error"] or "",
                    ]
                )
            print(_table(table, ["run", "status", "exit", "in/out", "started (MBT)", "error"]))
            last = runs[-1]
            if last["result"]:
                failure_lines = inbox.delegation_failure_lines(last["result"])
                if failure_lines:
                    print("\ndelegation failures (not enqueued):")
                    for line in failure_lines:
                        print(f"  {line}")
                print("\nresult:")
                print(json.dumps(last["result"], indent=2, ensure_ascii=False))
            if last.get("transcript_path"):
                print(f"\ntranscript: {last['transcript_path']}")
        print(f"\nevents: {payload['event_count']}")
        if traces is not None:
            print("\ntrace:")
            if not traces:
                print("  no trace recorded (message has no runs)")
            for item in traces:
                print(f"  run {item['run_id']}:")
                entries = item["entries"]
                if not entries:
                    print("    no trace recorded")
                    continue
                rows = []
                for entry in entries:
                    duration = entry.get("duration_ms")
                    detail = str(entry.get("args_digest") or "-")
                    if str(entry.get("step") or "").startswith("hook."):
                        output = " ".join(
                            str(entry.get(key) or "").strip()
                            for key in ("stdout", "stderr")
                            if str(entry.get(key) or "").strip()
                        )
                        detail = f"exit={entry.get('exit_code')}"
                        if output:
                            detail += " " + output[:160].replace("\n", " ")
                    elif str(entry.get("step") or "") == trace_store.VERIFY_STEP:
                        # SI-157: the verify receipt line: exit code,
                        # duration and the first failing line, never the
                        # output tail in full.
                        detail = f"exit={entry.get('exit_code')}"
                        failing = str(entry.get("first_failing_line") or "")
                        if failing:
                            detail += " " + failing[:160].replace("\n", " ")
                    elif str(entry.get("step") or "") == trace_store.MODEL_FALLBACK_STEP:
                        # SI-194: name both models and the switch reason.
                        detail = (
                            f"{entry.get('failed_model') or 'default'}"
                            f" -> {entry.get('model') or 'default'}"
                        )
                        reason = str(entry.get("reason") or "")
                        if reason:
                            detail += " " + reason[:160].replace("\n", " ")
                    rows.append(
                        [
                            str(entry.get("ts") or "-"),
                            str(entry.get("step") or "-"),
                            str(entry.get("tool") or "-"),
                            str(entry.get("status") or "-"),
                            f"{duration}ms" if duration is not None else "-",
                            detail,
                        ]
                    )
                print(_indent(_table(rows, ["ts", "step", "tool", "status", "duration", "args"]), "    "))
            # SI-157: one verify summary line per run, so a run with no
            # verify command says ``none`` instead of printing nothing.
            print("\nverify:")
            for item in traces:
                receipts = [
                    entry
                    for entry in item["entries"]
                    if str(entry.get("step") or "") == trace_store.VERIFY_STEP
                ]
                if not receipts:
                    print(f"  run {item['run_id']}: none")
                    continue
                for receipt in receipts:
                    duration = receipt.get("duration_ms")
                    text = f"  run {item['run_id']}: exit={receipt.get('exit_code')}"
                    if duration is not None:
                        text += f"  duration={duration}ms"
                    failing = str(receipt.get("first_failing_line") or "")
                    if failing:
                        text += f"  {failing[:160]}"
                    print(text)
    conn.close()
    return 0


# ---------------------------------------------------------------------------
# stale agent branches (SI-042): surface work that fell out of the PR loop
# ---------------------------------------------------------------------------

STALE_BRANCH_AGE_SECONDS = 24 * 60 * 60
STALE_BRANCH_PR_LIMIT = 200


def _branch_age(seconds: int) -> str:
    days = seconds // 86400
    if days >= 1:
        return f"{days}d"
    hours = seconds // 3600
    return f"{hours}h" if hours >= 1 else "<1h"


def _git_stdout(repo: Path, args: list[str]) -> str | None:
    try:
        completed = worktree_store.git(repo, args)
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def _parse_ahead_behind(value: str) -> tuple[int | None, int | None]:
    parts = value.split()
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    return None, None


def _agent_branch_refs(repo: Path) -> dict[str, dict]:
    """Local and origin ``agent/*`` branches with tip, timestamp and counts.

    The ``ahead-behind`` atom computes divergence for every ref inside the one
    git process. Spawning ``rev-list`` per branch made ``status`` scale with
    the branch pile (hundreds of refs) and time out the updater's check.
    """
    out = _git_stdout(
        repo,
        [
            "for-each-ref",
            "--format=%(refname:short)%09%(committerdate:unix)%09%(objectname)%09%(ahead-behind:origin/main)",
            "refs/heads/agent",
            "refs/remotes/origin/agent",
        ],
    )
    rich = out is not None
    if out is None:
        # origin/main is missing or git predates the atom: still list the refs
        # and let the caller fall back to per-branch rev-list for counts.
        out = _git_stdout(
            repo,
            [
                "for-each-ref",
                "--format=%(refname:short)%09%(committerdate:unix)",
                "refs/heads/agent",
                "refs/remotes/origin/agent",
            ],
        )
    if out is None:
        return {}
    refs: dict[str, dict] = {}
    for line in out.splitlines():
        fields = line.split("\t")
        name = fields[0].strip() if fields else ""
        if not name:
            continue
        stamp = fields[1] if len(fields) > 1 else ""
        sha = fields[2].strip() if rich and len(fields) > 2 else ""
        remote = name.startswith("origin/")
        branch = name[len("origin/"):] if remote else name
        record = refs.setdefault(
            branch,
            {
                "local": False,
                "remote": False,
                "timestamp": None,
                "local_sha": None,
                "remote_sha": None,
                "ahead": None,
                "behind": None,
                "counts_known": False,
            },
        )
        record["remote" if remote else "local"] = True
        if sha:
            record["remote_sha" if remote else "local_sha"] = sha
        if rich and len(fields) > 3:
            ahead, behind = _parse_ahead_behind(fields[3])
            if ahead is not None and behind is not None:
                # The local tip is authoritative; origin lags unpushed commits.
                if not remote or not record["counts_known"]:
                    record["ahead"] = ahead
                    record["behind"] = behind
                    record["counts_known"] = True
        try:
            timestamp = int(stamp.strip())
        except ValueError:
            continue
        # A local branch is authoritative for "last commit": remote-only refs
        # can lag behind an unpushed commit.
        if not remote or record["timestamp"] is None:
            record["timestamp"] = timestamp
    return refs


def _worktree_map(repo: Path) -> dict[str, str]:
    paths: dict[str, str] = {}
    for entry in worktree_store.list_worktrees(repo):
        branch = entry.get("branch")
        path = entry.get("path")
        if branch and path:
            paths[branch] = path
    return paths


def _pr_head_states(project) -> dict[str, str] | None:
    """Head ref -> state for one repo, or None when gh cannot answer."""
    if not project.repo:
        return {}
    prs = _gh_json_optional(
        [
            "pr",
            "list",
            "-R",
            project.repo,
            "--state",
            "all",
            "--json",
            "headRefName,state",
            "--limit",
            str(STALE_BRANCH_PR_LIMIT),
        ]
    )
    if prs is None:
        return None
    return {
        str(pr.get("headRefName")): str(pr.get("state") or "").upper()
        for pr in prs
        if pr.get("headRefName")
    }


def _stale_branches_snapshot(
    projects, home: Path, *, include_prs: bool = True, now: int | None = None
) -> dict:
    """Flag agent branches older than 24h with no PR and no live worktree.

    One ``gh pr list --state all`` call per repository answers both "open" and
    "merged" without a second round trip. When gh is unavailable the PR fact is
    unknown, so nothing is flagged for that repository and ``gh_unavailable`` is
    set; status never fails because of it.
    """
    now = int(time.time()) if now is None else int(now)
    branches: list[dict] = []
    checked: list[str] = []
    gh_unavailable = False
    census: dict[str, dict] = {}
    # Projects can share a checkout and a repo (e.g. showcase-local): fetch
    # each repository's refs, worktrees and PR states once per snapshot.
    refs_cache: dict[str, dict] = {}
    worktrees_cache: dict[str, dict[str, str]] = {}
    pr_cache: dict[str, dict[str, str] | None] = {}
    for slug in sorted(projects):
        project = projects[slug]
        repo = project.repo_path(home)
        if repo is None or not repo.is_dir():
            continue
        root = worktree_store.repo_root(repo)
        if root is None:
            continue
        cache_key = str(root)
        if cache_key not in refs_cache:
            refs_cache[cache_key] = _agent_branch_refs(root)
        refs = refs_cache[cache_key]
        if not refs:
            continue
        checked.append(slug)
        if not include_prs:
            pr_states = None
        elif project.repo:
            if project.repo not in pr_cache:
                pr_cache[project.repo] = _pr_head_states(project)
            pr_states = pr_cache[project.repo]
            if pr_states is None:
                gh_unavailable = True
                continue
        else:
            pr_states = {}
        if cache_key not in worktrees_cache:
            worktrees_cache[cache_key] = _worktree_map(root)
        worktrees = worktrees_cache[cache_key]
        totals = {
            "agent_refs": len(refs),
            "local_refs": sum(1 for name in refs if refs[name]["local"]),
            "fresh": 0,
            "worktree_held": 0,
            "pr_open_or_merged": 0,
            "flagged": 0,
        }
        census[slug] = totals
        for branch in sorted(refs):
            record = refs[branch]
            timestamp = record["timestamp"]
            if timestamp is None:
                continue
            age = now - timestamp
            if age < STALE_BRANCH_AGE_SECONDS:
                totals["fresh"] += 1
                continue
            worktree = worktrees.get(branch)
            # A branch checked out in a live worktree is active work, not stale.
            # A registered but missing path is a dead worktree and still flags.
            if worktree and Path(worktree).is_dir():
                totals["worktree_held"] += 1
                continue
            if pr_states is None or pr_states.get(branch) in ("OPEN", "MERGED", "open", "merged"):
                totals["pr_open_or_merged"] += 1
                continue
            totals["flagged"] += 1
            local_ref = f"refs/heads/{branch}" if record["local"] else f"refs/remotes/origin/{branch}"
            ahead = record["ahead"]
            behind = record["behind"]
            if ahead is None or behind is None:
                counts = _git_stdout(
                    root, ["rev-list", "--left-right", "--count", f"origin/main...{local_ref}"]
                )
                if counts:
                    parts = counts.split()
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        behind, ahead = int(parts[0]), int(parts[1])
            unpushed = 0 if record["remote"] else None
            if record["local"]:
                if not record["remote"]:
                    # Same base as ``ahead`` above: origin/main.
                    unpushed = ahead if ahead is not None else None
                elif record["local_sha"] and record["local_sha"] == record["remote_sha"]:
                    unpushed = 0
                else:
                    base = f"refs/remotes/origin/{branch}"
                    raw = _git_stdout(root, ["rev-list", "--count", f"{base}..refs/heads/{branch}"])
                    if raw and raw.isdigit():
                        unpushed = int(raw)
            branches.append(
                {
                    "branch": branch,
                    "project": slug,
                    "repo": project.repo,
                    "age": _branch_age(age),
                    "age_seconds": age,
                    "last_commit": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp)),
                    "ahead": ahead,
                    "behind": behind,
                    "unpushed": unpushed,
                    "worktree": worktree,
                    "remote": record["remote"],
                }
            )
    branches.sort(key=lambda item: item["age_seconds"], reverse=True)
    totals = {
        "agent_refs": sum(item["agent_refs"] for item in census.values()),
        "local_refs": sum(item["local_refs"] for item in census.values()),
        "fresh": sum(item["fresh"] for item in census.values()),
        "worktree_held": sum(item["worktree_held"] for item in census.values()),
        "pr_open_or_merged": sum(item["pr_open_or_merged"] for item in census.values()),
        "flagged": len(branches),
    }
    return {
        "branches": branches,
        "count": len(branches),
        "checked_projects": checked,
        "gh_unavailable": gh_unavailable,
        "threshold_hours": STALE_BRANCH_AGE_SECONDS // 3600,
        "census": {"totals": totals, "projects": census},
    }


def _gated_snapshot(conn) -> list[dict]:
    """Queued messages held by a declared gate, named without evaluating it.

    ``status`` stays local: it reports the declaration and deadline, not the
    live ``gh`` answer, so a status tick never blocks on the network.
    """
    rows = conn.execute(
        "SELECT id, recipient, refs_json, created_at FROM messages"
        " WHERE state = 'queued'"
        " AND COALESCE(json_array_length(refs_json, '$.depends_on'), 0) > 0"
        " AND json_extract(refs_json, '$.gate_released_at') IS NULL"
        " ORDER BY created_at"
    ).fetchall()
    return [
        {
            "id": row["id"],
            "agent": row["recipient"],
            "on": gates.deps_for(row),
            "deadline": gates.deadline_label(row),
        }
        for row in rows
    ]


CHAIN_LINK_KEYS = {
    "to",
    "type",
    "subject",
    "body",
    "project",
    "priority",
    "gate",
    "gate_deadline",
    "depends_on",
    "depends_on_previous",
}


CHAIN_FILE_KEYS = {"links", "idempotency_key"}


def _load_chain_file(path: str) -> tuple[list, str | None]:
    """Read the chain file: a link list, or ``{"links": [...], "idempotency_key": ...}``."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read chain file {path}: {exc}") from exc
    key = None
    if isinstance(data, dict):
        unknown = sorted(set(data) - CHAIN_FILE_KEYS)
        if unknown:
            raise ConfigError(f"chain file has unknown key(s) {', '.join(unknown)}")
        links = data.get("links")
        raw_key = data.get("idempotency_key")
        if raw_key is not None:
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ConfigError("chain file idempotency_key must be a non-empty string")
            key = raw_key.strip()
    else:
        links = data
    if not isinstance(links, list) or not links:
        raise ConfigError("chain file must be a non-empty list of links (or {\"links\": [...]})")
    return links, key


def _chain_content_key(links: list) -> str:
    """Deterministic key for one chain file: a re-run replays, never duplicates."""
    canonical = json.dumps(links, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"chain-{digest}"


def _chain_existing_links(conn, link_keys: list[str]) -> dict[str, object]:
    """Rows already carrying this chain's per-link idempotency keys."""
    existing: dict[str, object] = {}
    for key in link_keys:
        row = conn.execute(
            "SELECT id, recipient, type, subject, state, cancel_reason, refs_json"
            " FROM messages WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if row is not None:
            existing[key] = row
    return existing


def _dep_message_id(dep: str) -> str | None:
    if dep.startswith("msg:"):
        return dep[len("msg:"):]
    if dep.startswith("msg_"):
        return dep
    return None


def _chain_plan(
    conn, org, links: list, default_project: str | None = None
) -> tuple[list[str], list[dict]]:
    """Validate every link and resolve it without creating a row."""
    errors: list[str] = []
    resolved: list[dict] = []
    for index, item in enumerate(links):
        where = f"link[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        unknown = sorted(set(item) - CHAIN_LINK_KEYS)
        if unknown:
            errors.append(f"{where}: unknown key(s) {', '.join(unknown)}")
        to = str(item.get("to") or "").strip()
        subject = str(item.get("subject") or "").strip()
        if not to:
            errors.append(f"{where}: to is required")
        elif to not in org.agents:
            errors.append(f"{where}: unknown recipient {to!r}")
        if not subject:
            errors.append(f"{where}: subject is required")
        kind = str(item.get("type") or "task").strip().lower()
        if kind not in MESSAGE_TYPES:
            errors.append(f"{where}: type must be one of {', '.join(MESSAGE_TYPES)}")
        priority = str(item.get("priority") or "normal").strip().lower()
        if priority not in PRIORITIES:
            errors.append(f"{where}: priority must be one of {', '.join(PRIORITIES)}")
        gate = item.get("gate")
        if gate is not None and gate != "previous":
            errors.append(f"{where}: gate must be \"previous\" when present")
        raw_previous = item.get("depends_on_previous", False)
        if not isinstance(raw_previous, bool):
            errors.append(f"{where}: depends_on_previous must be true or false")
            raw_previous = False
        depends_on_previous = raw_previous or gate == "previous"
        if depends_on_previous and index == 0:
            errors.append(
                f"{where}: depends_on_previous has no preceding link "
                "(a chain head cannot gate on another link)"
            )
        link_project = str(item.get("project") or "").strip() or default_project
        try:
            deps = gates.normalize_deps(item.get("depends_on"))
            if deps:
                gates.validate_deps(
                    conn,
                    deps,
                    subject=subject,
                    body=str(item.get("body") or ""),
                    project=link_project,
                )
        except ValueError as exc:
            errors.append(f"{where}: {exc}")
            deps = []
        deadline = None
        if item.get("gate_deadline"):
            try:
                deadline = gates.validate_deadline(item.get("gate_deadline"))
            except ValueError as exc:
                errors.append(f"{where}: {exc}")
        resolved.append(
            {
                "to": to,
                "type": kind,
                "subject": subject,
                "body": str(item.get("body") or ""),
                "project": str(item.get("project") or "").strip() or None,
                "priority": priority,
                "depends_on": deps,
                "depends_on_previous": depends_on_previous,
                "gate_deadline": deadline,
            }
        )
    return errors, resolved


def _chain_link_rows(conn, row) -> list:
    """Order the chain containing ``row`` by walking message preconditions."""
    seen = {row["id"]}
    chain = [row]
    current = row
    while True:
        predecessor = None
        for dep in gates.deps_for(current):
            message_id = _dep_message_id(dep)
            if not message_id or message_id in seen:
                continue
            candidate = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            if candidate is not None:
                predecessor = candidate
                break
        if predecessor is None:
            break
        seen.add(predecessor["id"])
        chain.insert(0, predecessor)
        current = predecessor
    current = chain[-1]
    while True:
        successor = None
        for candidate in conn.execute(
            "SELECT * FROM messages WHERE state != 'cancelled' ORDER BY created_at"
        ).fetchall():
            if candidate["id"] in seen:
                continue
            if any(_dep_message_id(dep) == current["id"] for dep in gates.deps_for(candidate)):
                successor = candidate
                break
        if successor is None:
            break
        seen.add(successor["id"])
        chain.append(successor)
        current = successor
    return chain


def cmd_chain(args) -> int:
    settings, org, conn, _mailbox = _open(args)
    action = args.chain_action
    if action in {"plan", "apply"}:
        try:
            links, file_key = _load_chain_file(args.file)
        except ConfigError as exc:
            conn.close()
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        errors, resolved = _chain_plan(
            conn, org, links, default_project=getattr(args, "project", None)
        )
        if errors:
            for error in errors:
                print(f"error: {error}", file=sys.stderr)
            print(f"refused: {len(errors)} problem(s) in {args.file}; nothing created", file=sys.stderr)
            conn.close()
            return 2
        if action == "plan":
            conn.close()
            if args.json:
                _json_out({"links": resolved})
            else:
                print(f"chain plan: {len(resolved)} link(s) valid")
                for index, link in enumerate(resolved, start=1):
                    gate = ""
                    if link["depends_on_previous"]:
                        gate = " gate=previous"
                    elif link["depends_on"]:
                        gate = f" gate={','.join(link['depends_on'])}"
                    deadline = (
                        f" deadline={link['gate_deadline']}" if link["gate_deadline"] else ""
                    )
                    print(
                        f"{index}. {link['type']} -> {link['to']}: "
                        f"{link['subject']}{gate}{deadline}"
                    )
            return 0
        sender = args.sender or "main"
        head_id = db.new_id("msg")
        key = (args.idempotency_key or file_key or _chain_content_key(links)).strip()
        link_keys = [f"{key}#{index + 1}" for index in range(len(resolved))]
        existing = _chain_existing_links(conn, link_keys)
        live = {k: row for k, row in existing.items() if row["state"] != "cancelled"}
        if live:
            if len(live) != len(link_keys):
                conn.close()
                print(
                    f"refused: chain key {key} is partly applied "
                    f"({len(live)} of {len(link_keys)} link(s) exist); "
                    "cancel the leftovers or use a new idempotency key",
                    file=sys.stderr,
                )
                return 1
            if any(gates.refs_of(row).get(gates.CHAIN_APPLY_KEY) for row in live.values()):
                conn.close()
                print(
                    f"refused: chain key {key} was applied but its commit did not "
                    "finish; cancel its links before retrying",
                    file=sys.stderr,
                )
                return 1
            ids = [live[k]["id"] for k in link_keys]
            conn.close()
            if args.json:
                _json_out(
                    {
                        "head": ids[0],
                        "replayed": True,
                        "idempotency_key": key,
                        "links": [
                            {
                                "index": index + 1,
                                "id": live[k]["id"],
                                "to": live[k]["recipient"],
                                "type": live[k]["type"],
                                "subject": live[k]["subject"],
                            }
                            for index, k in enumerate(link_keys)
                        ],
                    }
                )
            else:
                print(
                    f"chain {ids[0]}: already applied as {len(ids)} link(s) "
                    f"(idempotency key {key}); nothing created"
                )
                for index, message_id in enumerate(ids, start=1):
                    print(f"{index}. {message_id}")
            return 0
        if existing:
            # Only rows this chain's own failed apply cancelled are reusable;
            # a chain someone cancelled deliberately must not be resurrected by
            # re-running the same file.
            foreign = [
                row for row in existing.values()
                if not str(row["cancel_reason"] or "").startswith("chain ")
            ]
            if foreign:
                conn.close()
                print(
                    f"refused: chain key {key} was already applied and {foreign[0]['id']} "
                    f"was cancelled ({foreign[0]['cancel_reason'] or 'no reason'}); "
                    "use a new idempotency key to create it again",
                    file=sys.stderr,
                )
                return 1
            with db.transaction(conn):
                conn.executemany(
                    "UPDATE messages SET idempotency_key = NULL WHERE id = ?",
                    [(row["id"],) for row in existing.values()],
                )
        created: list[str] = []
        failure = None
        previous_id = None
        for index, link in enumerate(resolved):
            deps = list(link["depends_on"])
            if link["depends_on_previous"]:
                if previous_id is None:
                    failure = (
                        f"link[{index}] not created: depends_on_previous has no "
                        "preceding link"
                    )
                    break
                deps.insert(0, f"msg:{previous_id}")
            try:
                gates.validate_deps(
                    conn,
                    deps,
                    subject=link["subject"],
                    body=str(link.get("body") or ""),
                    project=link["project"] or getattr(args, "project", None),
                )
            except ValueError as exc:
                failure = f"link[{index}] not created: {exc}"
                break
            # Born stamped as an in-flight chain apply: the supervisor cannot
            # claim the head while later links are still being created. The real
            # deps and deadline are written for every link in one transaction
            # below, which is the cross-link commit.
            refs = {gates.CHAIN_APPLY_KEY: head_id}
            envelope = Envelope.from_dict(
                {
                    "id": head_id if index == 0 else "",
                    "to": link["to"],
                    "from": sender,
                    "type": link["type"],
                    "subject": link["subject"],
                    "body": link["body"],
                    "project": link["project"] or args.project,
                    "priority": link["priority"],
                    "root_id": head_id,
                    "refs": refs,
                    "idempotency_key": link_keys[index],
                    "expects_reply": link["type"] in {"task", "question", "review_request"},
                }
            )
            try:
                message_id = inbox.enqueue(conn, envelope, _mailbox, list(org.agents), org=org)
            except (ValidationError, ValueError) as exc:
                failure = f"link[{index}] not created: {exc}"
                break
            except Exception as exc:  # noqa: BLE001 - roll back the whole chain
                failure = f"link[{index}] not created: {type(exc).__name__}: {exc}"
                break
            row = conn.execute(
                "SELECT state, cancel_reason FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            if row is not None and row["state"] == "cancelled":
                failure = (
                    f"link[{index}] was cancelled at enqueue: "
                    f"{row['cancel_reason'] or 'duplicate'}"
                )
                break
            created.append(message_id)
            previous_id = message_id
        if failure is None:
            try:
                now_ts = db.iso()
                with db.transaction(conn):
                    for index, message_id in enumerate(created):
                        link = resolved[index]
                        row = conn.execute(
                            "SELECT state, refs_json FROM messages WHERE id = ?",
                            (message_id,),
                        ).fetchone()
                        if row is None or row["state"] != "queued":
                            raise ValueError(
                                f"link[{index}] {message_id} left the queue during apply "
                                f"(state={row['state'] if row is not None else 'missing'})"
                            )
                        refs = gates.refs_of(row)
                        refs.pop(gates.CHAIN_APPLY_KEY, None)
                        deps = list(link["depends_on"])
                        if link["depends_on_previous"]:
                            deps.insert(0, f"msg:{created[index - 1]}")
                        if deps:
                            refs["depends_on"] = deps
                        else:
                            refs.pop("depends_on", None)
                        if link["gate_deadline"]:
                            refs["gate_deadline"] = link["gate_deadline"]
                        updated = conn.execute(
                            "UPDATE messages SET refs_json = ?, updated_at = ?"
                            " WHERE id = ? AND state = 'queued'",
                            (db.dumps(refs), now_ts, message_id),
                        )
                        if updated.rowcount != 1:
                            raise ValueError(
                                f"link[{index}] {message_id} left the queue during apply"
                            )
            except (ValueError, sqlite3.Error) as exc:
                failure = f"chain commit failed: {exc}"
        if failure is not None:
            cancelled = []
            survived = []
            with db.transaction(conn):
                for message_id in created:
                    row = conn.execute(
                        "SELECT state FROM messages WHERE id = ?", (message_id,)
                    ).fetchone()
                    if row is None or row["state"] == "cancelled":
                        continue
                    if row["state"] not in {"queued", "claimed", "running"}:
                        survived.append(f"{message_id} ({row['state']})")
                        continue
                    inbox.set_state(
                        conn,
                        message_id,
                        "cancelled",
                        reason=f"chain apply failed: {failure}",
                        code="unspecified",
                        detail={"chain_head": head_id},
                        actor=sender,
                    )
                    # Free the key so fixing the file and re-running the same
                    # chain is possible; the cancelled row keeps the reason.
                    conn.execute(
                        "UPDATE messages SET idempotency_key = NULL WHERE id = ?",
                        (message_id,),
                    )
                    cancelled.append(message_id)
            conn.close()
            print(f"refused: {failure}", file=sys.stderr)
            if cancelled:
                print(
                    f"cancelled {len(cancelled)} link(s) created by this attempt: "
                    f"{', '.join(cancelled)}",
                    file=sys.stderr,
                )
            if survived:
                print(
                    f"warning: {len(survived)} link(s) could not be cancelled: "
                    f"{', '.join(survived)}",
                    file=sys.stderr,
                )
            return 1
        conn.close()
        if args.json:
            _json_out(
                {
                    "head": head_id,
                    "idempotency_key": key,
                    "links": [
                        {"index": index + 1, "id": message_id, "to": link["to"],
                         "type": link["type"], "subject": link["subject"],
                         "gate": (["previous"] if link["depends_on_previous"] else [])
                         + link["depends_on"]}
                        for index, (message_id, link) in enumerate(zip(created, resolved))
                    ],
                }
            )
        else:
            print(f"chain {head_id}: {len(created)} link(s) created (idempotency key {key})")
            for index, message_id in enumerate(created, start=1):
                print(f"{index}. {message_id}")
        return 0
    # show
    row = conn.execute(
        "SELECT * FROM messages WHERE id = ? OR id LIKE ? ORDER BY created_at LIMIT 1",
        (args.id, args.id + "%"),
    ).fetchone()
    if row is None:
        conn.close()
        print(f"unknown message: {args.id}", file=sys.stderr)
        return 1
    chain = _chain_link_rows(conn, row)
    if args.json:
        payload = []
        for index, item in enumerate(chain, start=1):
            gate = gates.verdict(conn, item)
            payload.append(
                {
                    "index": index,
                    "id": item["id"],
                    "to": item["recipient"],
                    "type": item["type"],
                    "subject": item["subject"],
                    "state": item["state"],
                    "gate": gate["state"],
                    "on": gate["deps"],
                    "blockers": gate["blockers"],
                    "deadline": gate["deadline"],
                }
            )
        conn.close()
        _json_out({"head": chain[0]["id"], "links": payload})
        return 0
    print(f"chain: {len(chain)} link(s), head {chain[0]['id']}")
    for index, item in enumerate(chain, start=1):
        print(
            f"{index}. {item['id']} [{item['state']}] {item['type']} -> "
            f"{item['recipient']}: {item['subject']}"
        )
        gate = gates.verdict(conn, item)
        if gate["state"] == "none":
            print("   gate: none")
        elif gate["state"] in {"gated", "escalate"}:
            print(f"   gate: {gate['state']} on {gates.describe(gate)} (deadline {gate['deadline']})")
        else:
            print(f"   gate: {gate['state']} (on {', '.join(gate['deps'])}; deadline {gate['deadline']})")
    conn.close()
    return 0


def cmd_ungate(args) -> int:
    settings, org, conn, _ = _open(args)
    row = conn.execute(
        "SELECT * FROM messages WHERE id = ? OR id LIKE ?", (args.id, args.id + "%")
    ).fetchone()
    if row is None:
        print(f"unknown message: {args.id}", file=sys.stderr)
        conn.close()
        return 1
    actor = (args.actor or "human").strip() or "human"
    allowed = {"human", "main", row["recipient"], row["sender"]}
    if actor not in allowed:
        print(
            f"refused: {actor} may not ungate {row['id']} "
            f"(allowed: human, main, {row['recipient']}, {row['sender']})",
            file=sys.stderr,
        )
        conn.close()
        return 4
    try:
        result = gates.override(conn, row["id"], actor, args.reason)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        conn.close()
        return 4
    conn.close()
    if getattr(args, "json", False):
        _json_out(result)
    else:
        print(
            f"released {result['id']} (was gated on {', '.join(result['deps'])}); "
            f"by {result['actor']}: {args.reason}"
        )
    return 0


def cmd_status(args) -> int:
    settings, org, conn, mailbox = _open(args)
    supervisor = Supervisor(settings, org)
    try:
        snapshot = supervisor.snapshot(conn)
    finally:
        supervisor.close()
    today = db.utcnow().strftime("%Y-%m-%d")
    rows = []
    for agent in snapshot["agents"]:
        messages = agent["messages"]
        rows.append(
            [
                agent["name"],
                agent["role"],
                agent["state"],
                str(messages.get("queued", 0)),
                str(messages.get("running", 0) + messages.get("claimed", 0)),
                str(messages.get("waiting", 0)),
                str(messages.get("needs_input", 0)),
                str(messages.get("dead", 0)),
            ]
        )

    runs_payload = []
    total_in = total_out = 0
    for row in conn.execute(
        "SELECT id, agent, status, exit_code, tokens_json, started_at FROM runs ORDER BY started_at DESC LIMIT 8"
    ).fetchall():
        tokens = db.loads(row["tokens_json"], {}) or {}
        if row["started_at"].startswith(today):
            total_in += int(tokens.get("inputTokens", 0) or 0)
            total_out += int(tokens.get("outputTokens", 0) or 0)
        runs_payload.append(
            {
                "id": row["id"],
                "agent": row["agent"],
                "status": row["status"],
                "exit_code": row["exit_code"],
                "tokens": f"{tokens.get('inputTokens', 0)}/{tokens.get('outputTokens', 0)}",
                "started_at": row["started_at"],
            }
        )

    location_name = _location_name(settings)
    location_plan = scheduler.plan(org, location_name)
    plan_states = {row["id"]: row["state"] for row in location_plan["schedules"]}
    parked = 0
    if not location_plan["open"]:
        parked = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE state = 'queued'"
                " AND sender = 'scheduler'"
                " AND COALESCE(json_extract(refs_json, '$.outside_window'), 0) != 1"
            ).fetchone()["n"]
        )
    schedules = [
        {
            "id": row["id"],
            "agent": row["agent"],
            "next_run": row["next_run"],
            "enabled": bool(row["enabled"]),
            "state": plan_states.get(row["id"], "disabled" if not row["enabled"] else "scheduled"),
        }
        for row in conn.execute(
            "SELECT id, agent, next_run, enabled FROM schedules ORDER BY next_run"
        ).fetchall()
    ]

    loopback_grace = loopback_store.configured_grace(settings)
    loopback_report = loopback_store.status(
        conn,
        grace_minutes=loopback_grace,
        configured_peers=loopback_store.configured_peer_addresses(settings),
    )
    stale_loopback = [item for item in loopback_report["peers"] if item["stale"]]
    if stale_loopback:
        loopback_store.alert_stale(
            conn,
            settings,
            mailbox=mailbox,
            agents=list(org.agents),
            org=org,
            grace_minutes=loopback_grace,
        )

    stale_branches = _stale_branches_snapshot(
        org.projects,
        settings.home,
        include_prs=not getattr(args, "no_prs", False),
    )
    deviation_counts = deviation.open_breakdown(conn)
    deviation_open = deviation_counts["open"]
    # The listing is the ledger's open set, capped only by how many are open,
    # so the printed count and the printed rows cannot drift apart.
    deviations = deviation.recent(conn, limit=deviation_open)
    gated = _gated_snapshot(conn)
    deferred = inbox.deferred_queued(conn)

    if getattr(args, "json", False) or getattr(args, "format", None) == "json":
        _json_out(
            {
                "agents": rows,
                "message_counts": snapshot["message_counts"],
                "gated": gated,
                "deferred": deferred,
                "deferred_count": len(deferred),
                "agent_message_counts": {agent["name"]: dict(agent["messages"]) for agent in snapshot["agents"]},
                "runs": runs_payload,
                "today": {"input_tokens": total_in, "output_tokens": total_out},
                "schedules": schedules,
                "location": {
                    "name": location_name,
                    "window": location_plan["window"],
                    "open": location_plan["open"],
                    "next_open": location_plan["next_open"],
                    "parked": parked,
                },
                "loopback": loopback_report,
                "stale_loopback": [
                    {"peer": item["peer"], "last_sent": item["last_sent"], "last_received": item["last_received"]}
                    for item in stale_loopback
                ],
                "stale_branches": stale_branches,
                "deviations": {
                    "open": deviation_open,
                    "review_owed": deviation_counts["review_owed"],
                    "fix_pending": deviation_counts["fix_pending"],
                    "flag": deviation_counts["review_owed"] > 0,
                    "recent": deviations,
                },
            }
        )
        conn.close()
        return 0

    detailed_lines = [
        _table(rows, ["agent", "role", "state", "queued", "running", "waiting", "needs", "dead"]),
        "\nmessages: " + ", ".join(f"{state}={count}" for state, count in sorted(snapshot["message_counts"].items())),
    ]
    if deferred:
        detailed_lines.append(f"deferred: {len(deferred)} queued message(s) held until not_before")
        for item in deferred:
            detailed_lines.append(
                f"  {item['id']} -> {item['agent']} deferred until {item['deferred_until']}"
                f" ({item['defer_reason']}) {concise.short(item['subject'], 50)}"
            )
    if gated:
        detailed_lines.append(f"gated: {len(gated)} message(s)")
        for item in gated:
            detailed_lines.append(
                f"  {item['id']} -> {item['agent']} gated on {', '.join(item['on'])}"
                f" (deadline {item['deadline']})"
            )

    if runs_payload:
        detailed_lines.append("\nrecent runs:")
        detailed_lines.append(
            _table(
                [
                    [r["id"], r["agent"], r["status"], str(r["exit_code"]), r["tokens"], mbt.mbt_stamp(r["started_at"]) or "-"]
                    for r in runs_payload
                ],
                ["run", "agent", "status", "exit", "in/out", "started (MBT)"],
            )
        )
        detailed_lines.append(f"\ntoday: input={total_in} output={total_out} tokens")

    detailed_lines.append(
        f"\nlocation: {location_name} — window {_window_line(location_plan)}"
        f" ({'open' if location_plan['open'] else 'asleep'})"
    )
    if location_plan["next_open"]:
        detailed_lines.append(f"window opens: {mbt.mbt_stamp(location_plan['next_open']) or '-'}")
    if parked:
        detailed_lines.append(f"parked: {parked} scheduled message(s) waiting for the window")

    deviation_detail = ""
    if deviation_counts["review_owed"] or deviation_counts["fix_pending"]:
        parts = []
        if deviation_counts["review_owed"]:
            parts.append(f"{deviation_counts['review_owed']} review owed")
        if deviation_counts["fix_pending"]:
            parts.append(f"{deviation_counts['fix_pending']} fix pending")
        deviation_detail = " (" + ", ".join(parts) + ")"
    detailed_lines.append(f"\ndeviations: {deviation_open} open{deviation_detail}")
    if deviations:
        detailed_lines.append("\nrun-contract deviations:")
        for item in deviations:
            detail = item["detail"]
            detailed_lines.append(f"  {item['ts']} {item['agent']} {item['message']} — {detail.get('kind', '?')}")

    if schedules:
        detailed_lines.append("\nschedules:")
        detailed_lines.append(
            _table(
                [
                    [r["id"], r["agent"], r["state"], mbt.mbt_short(r["next_run"]) or "-", "yes" if r["enabled"] else "no"]
                    for r in schedules
                ],
                ["id", "agent", "state", "next (MBT)", "on"],
            )
        )

    for item in stale_loopback:
        detailed_lines.append(
            f"\nloopback STALE: {item['peer']} (last sent {item['last_sent'] or '-'}, "
            f"last received {item['last_received'] or '-'}) — weekly ping not returning"
        )

    census_totals = stale_branches.get("census", {}).get("totals", {})
    if census_totals.get("local_refs"):
        hidden = (
            f"  hidden: {census_totals['worktree_held']} checked out in a worktree, "
            f"{census_totals['pr_open_or_merged']} with an OPEN/MERGED PR, "
            f"{census_totals['fresh']} younger than {stale_branches['threshold_hours']}h"
        )
        detailed_lines.append(
            f"\nstale agent branches — PR-triage subset (no PR, "
            f">{stale_branches['threshold_hours']}h, not checked out): "
            f"{stale_branches['count']} of {census_totals['local_refs']} local agent/** ref(s)"
        )
        detailed_lines.append(hidden)
        detailed_lines.append("  full census: ./agentsctl branch census")
    if stale_branches["branches"]:
        multi_repo = len(stale_branches["checked_projects"]) > 1
        for item in stale_branches["branches"]:
            ahead = item["ahead"] if item["ahead"] is not None else "?"
            behind = item["behind"] if item["behind"] is not None else "?"
            unpushed = item["unpushed"] if item["unpushed"] is not None else "?"
            label = f"{item['project']}:{item['branch']}" if multi_repo else item["branch"]
            detailed_lines.append(
                f"  {label}  {item['age']}  +{ahead}/-{behind}"
                f"  unpushed={unpushed}  worktree={item['worktree'] or 'no worktree'}"
                f"  last commit {mbt.mbt_stamp(item['last_commit']) or '-'}"
            )
    if stale_branches["gh_unavailable"]:
        detailed_lines.append("\nstale branches: gh unavailable — PR state unknown, nothing flagged")

    detailed_text = "\n".join(detailed_lines)
    if concise.enabled(args):
        concise_lines = []
        for agent in snapshot["agents"]:
            messages = agent["messages"]
            concise_lines.append(
                concise.record(
                    agent=agent["name"],
                    role=agent["role"],
                    state=agent["state"],
                    queued=messages.get("queued", 0),
                    running=messages.get("running", 0) + messages.get("claimed", 0),
                    waiting=messages.get("waiting", 0),
                    needs=messages.get("needs_input", 0),
                    dead=messages.get("dead", 0),
                )
            )
        concise_lines.append(
            "messages: " + " ".join(f"{state}={count}" for state, count in sorted(snapshot["message_counts"].items()))
        )
        if deferred:
            concise_lines.append(concise.record(deferred=len(deferred)))
        if gated:
            concise_lines.append(concise.record(gated=len(gated)))
        concise_lines.append(
            concise.record(
                recent_runs=len(runs_payload),
                today_in=total_in,
                today_out=total_out,
                location=location_name,
                window="open" if location_plan["open"] else "asleep",
                parked=parked,
                deviations=deviation_open,
                stale_loopback=len(stale_loopback),
                stale_branches=stale_branches["count"],
            )
        )
        concise_lines.append(concise.hint("./agentsctl status --full"))
        concise_text = "\n".join(concise_lines)
        concise.record_call("status", detailed_text, concise_text, args=args, conn=conn, concise_mode=True)
        print(concise_text)
    else:
        concise.record_call("status", detailed_text, detailed_text, args=args, conn=conn, concise_mode=False)
        print(detailed_text)
    conn.close()
    return 0


# ---------------------------------------------------------------------------
# cheap read-only report (SI-028): no inbox row, no run row, no model call
# ---------------------------------------------------------------------------

WAITS_STATES = ("queued", "running", "needs_input", "dead", "failed")


def _clip_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[: limit - 3].decode("utf-8", errors="ignore") + "..."


def _waits_snapshot(settings: Settings, org: Org, conn, *, include_prs: bool = True) -> dict:
    """Queue, PR and loopback facts in one read-only pass.

    ``running`` also counts claimed/waiting messages: they occupy a slot even
    though the run has not started. ``blocked`` means someone must act
    (needs_input, dead letters, or a stale peer round trip); a failed run is
    retryable and does not block. Nothing here writes a message or run row.
    """
    counts = inbox.counts(conn)
    states = {state: int(counts.get(state, 0)) for state in WAITS_STATES}
    states["running"] += int(counts.get("claimed", 0)) + int(counts.get("waiting", 0))

    stale = loopback_store.stale_peers(
        conn,
        grace_minutes=loopback_store.configured_grace(settings),
        configured_peers=loopback_store.configured_peer_addresses(settings),
    )
    stale_loopbacks = [
        {
            "peer": item["peer"],
            "last_sent": item.get("last_sent"),
            "last_received": item.get("last_received"),
        }
        for item in stale
    ]

    repos: list[dict] = []
    if include_prs:
        seen: set[str] = set()
        for slug in sorted(org.projects):
            project = org.projects[slug]
            if not project.repo or project.repo in seen:
                continue
            seen.add(project.repo)
            prs = _gh_json_optional(
                [
                    "pr",
                    "list",
                    "-R",
                    project.repo,
                    "--state",
                    "open",
                    "--json",
                    "number,title,url",
                    "--limit",
                    "50",
                ]
            )
            repos.append(
                {
                    "project": slug,
                    "repo": project.repo,
                    "open": len(prs) if prs is not None else None,
                    "prs": prs or [],
                    "unreadable": prs is None,
                }
            )

    open_prs = sum(item["open"] for item in repos if item["open"] is not None)
    return {
        **states,
        "open_prs": open_prs,
        "repos": repos,
        "open_prs_unreadable": any(item["unreadable"] for item in repos),
        "stale_loopbacks": stale_loopbacks,
        "stale_loopback_count": len(stale_loopbacks),
        "blocked": bool(states["needs_input"] or states["dead"] or stale_loopbacks),
    }


def _brief_line(payload: dict) -> str:
    """One line, always under 500 bytes, covering every waits fact."""
    line = (
        f"q={payload['queued']} run={payload['running']} needs={payload['needs_input']} "
        f"dead={payload['dead']} failed={payload['failed']} prs={payload['open_prs']} "
        f"stale={payload['stale_loopback_count']}"
    )
    if payload["blocked"]:
        line += " BLOCKED"
    return _clip_bytes(line, 480)


def cmd_waits(args) -> int:
    settings, org, conn, _ = _open(args)
    try:
        payload = _waits_snapshot(
            settings, org, conn, include_prs=not getattr(args, "no_prs", False)
        )
    finally:
        conn.close()

    if getattr(args, "json", False):
        _json_out(payload)
    else:
        print(_brief_line(payload))
        for item in payload["stale_loopbacks"]:
            print(
                f"loopback STALE: {item['peer']} (last sent {item['last_sent'] or '-'}, "
                f"last received {item['last_received'] or '-'})"
            )
        for item in payload["repos"]:
            if item["unreadable"]:
                print(f"{item['repo']}: open PRs unreadable (gh not usable)")

    fail_on = getattr(args, "fail_on", None)
    if fail_on == "blocked" and payload["blocked"]:
        return 1
    if fail_on == "failed" and payload["failed"]:
        return 1
    if fail_on == "prs" and payload["open_prs"]:
        return 1
    return 0


# ---------------------------------------------------------------------------
# digest (SI-045): one bounded cross-queue brief, zero model calls
# ---------------------------------------------------------------------------

DIGEST_DEFAULT_BYTES = 4000
DIGEST_MIN_BYTES = 400
DIGEST_INBOX_LIMIT = 5
DIGEST_PR_LIMIT = 5
DIGEST_SCHEDULE_LIMIT = 5
DIGEST_BACKLOG_LIMIT = 10


def _digest_prs(settings: Settings, org: Org, conn, *, include_prs: bool) -> dict:
    """Open PRs via the same read path as ``waits``/``report status``."""
    snapshot = _waits_snapshot(settings, org, conn, include_prs=include_prs)
    repos = [
        {
            "project": item["project"],
            "repo": item["repo"],
            "open": item["open"],
            "unreadable": item["unreadable"],
        }
        for item in snapshot["repos"]
    ]
    prs: list[dict] = []
    for item in snapshot["repos"]:
        for pr in item["prs"]:
            prs.append(
                {
                    "number": pr.get("number"),
                    "title": pr.get("title") or "",
                    "url": pr.get("url") or "",
                    "repo": item["repo"],
                }
            )
    return {
        "open": snapshot["open_prs"],
        "unreadable": snapshot["open_prs_unreadable"],
        "repos": repos,
        "total": len(prs),
        "items": prs[:DIGEST_PR_LIMIT],
    }


def _digest_schedules(settings: Settings, org: Org, conn, agent: str) -> dict:
    """Due/next schedules for the agent, or the org's next ones when it has none."""
    name = _location_name(settings)
    plan = scheduler.plan(org, name)
    states = {row["id"]: row["state"] for row in plan["schedules"]}
    rows = conn.execute(
        "SELECT id, agent, next_run, enabled FROM schedules ORDER BY next_run"
    ).fetchall()
    mine = [row for row in rows if row["agent"] == agent]
    chosen = mine or [row for row in rows if row["enabled"]]
    due = 0
    items = []
    for row in chosen:
        state = states.get(row["id"], "disabled" if not row["enabled"] else "scheduled")
        if state == "due":
            due += 1
        items.append(
            {
                "id": row["id"],
                "agent": row["agent"],
                "state": state,
                "next_run": row["next_run"],
                "enabled": bool(row["enabled"]),
            }
        )
    return {
        "location": name,
        "window_open": bool(plan["open"]),
        "next_open": plan["next_open"],
        "due": due,
        "total": len(items),
        "scope": "agent" if mine else "org",
        "items": items[:DIGEST_SCHEDULE_LIMIT],
    }


def _digest_backlog(settings: Settings, args) -> dict:
    """Backlog counts and blocked rows from the same parse as ``backlog list``."""
    path = Path(args.file) if getattr(args, "file", None) else backlog_store.path_for(settings.home)
    try:
        items = backlog_store.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            "path": str(path),
            "missing": True,
            "counts": {state: 0 for state in backlog_store.STATES},
            "blocked": 0,
            "next_ready": None,
            "items": [],
        }
    except backlog_store.BacklogError as exc:
        return {
            "path": str(path),
            "missing": False,
            "error": f"backlog: {exc}",
            "counts": {state: 0 for state in backlog_store.STATES},
            "blocked": 0,
            "next_ready": None,
            "items": [],
        }
    totals = backlog_store.counts(items)
    blocked = [item for item in items if item["state"] == "blocked"]
    return {
        "path": str(path),
        "missing": False,
        "counts": totals,
        "blocked": len(blocked),
        "next_ready": backlog_store.next_ready(items),
        "items": [
            {
                "id": item["id"],
                "state": item["state"],
                "size": item["size"],
                "item": item["item"],
                "notes": item["notes"],
            }
            for item in backlog_store.newest_first(blocked)[:DIGEST_BACKLOG_LIMIT]
        ],
    }


DIGEST_PROJECT_LIMIT = DIGEST_INBOX_LIMIT


def _digest_last_merged(repo: str) -> dict:
    """Most recent merged PR for one repo, or an unreadable marker."""
    prs = _gh_json_optional(
        [
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "merged",
            "--json",
            "number,title,url,mergedAt",
            "--limit",
            "1",
        ]
    )
    if prs is None:
        return {"unreadable": True, "pr": None}
    if not prs:
        return {"unreadable": False, "pr": None}
    pr = prs[0] if isinstance(prs[0], dict) else {}
    return {
        "unreadable": False,
        "pr": {
            "number": pr.get("number"),
            "title": pr.get("title") or "",
            "url": pr.get("url") or "",
            "merged_at": pr.get("mergedAt") or "",
        },
    }


def _digest_notes(project, home: Path) -> dict | None:
    """The project notes index path and its first content line (SI-086)."""
    workdir = project.workdir(Path(home))
    if workdir is None:
        return None
    notes_dir = workdir / "notes"
    if not notes_dir.is_dir():
        return None
    index = prompt_blocks._notes_index_file(notes_dir)
    if index is None:
        return None
    try:
        text = index.read_bytes()[:4096].decode("utf-8", errors="ignore")
    except OSError:
        return None
    line = ""
    for raw in text.splitlines():
        if raw.strip():
            line = raw.strip()
            break
    try:
        rel = index.relative_to(workdir).as_posix()
    except ValueError:
        rel = str(index)
    return {"path": rel, "line": line}


def _digest_task_project(resolver, org: Org, row) -> str | None:
    """Registered project a task names, explicit or attributed, else None."""
    refs = db.loads(row["refs_json"], {})
    found = resolver.resolve(
        subject=row["subject"] or "",
        body=row["body"] or "",
        refs=refs if isinstance(refs, dict) else {},
        branch=row["branch"],
        worktree=row["worktree"],
        project=row["project"],
    )
    if found.ambiguous or not found.project:
        return None
    return found.project if found.project in org.projects else None


def _digest_projects(
    settings: Settings,
    org: Org,
    slugs: list[str],
    prs: dict,
    *,
    include_prs: bool,
) -> list[dict]:
    """Project lines for the inbox projects: open PRs, last merged, notes."""
    by_project = {item.get("project"): item for item in prs.get("repos", [])}
    by_repo: dict[str, dict] = {}
    for item in prs.get("repos", []):
        if item.get("repo") and item["repo"] not in by_repo:
            by_repo[item["repo"]] = item
    merged_cache: dict[str, dict] = {}
    entries: list[dict] = []
    for slug in slugs[:DIGEST_PROJECT_LIMIT]:
        project = org.projects.get(slug)
        if project is None:
            continue
        repo = project.repo
        open_item = by_project.get(slug) or (by_repo.get(repo) if repo else None)
        open_count = open_item.get("open") if open_item is not None else None
        open_unreadable = bool(open_item.get("unreadable")) if open_item is not None else False
        last = None
        merged_unreadable = False
        if include_prs and repo:
            cached = merged_cache.get(repo)
            if cached is None:
                cached = _digest_last_merged(repo)
                merged_cache[repo] = cached
            last = cached["pr"]
            merged_unreadable = bool(cached["unreadable"])
        entries.append(
            {
                "slug": slug,
                "repo": repo or None,
                "open": open_count,
                "open_unreadable": open_unreadable,
                "last_merged": last,
                "last_merged_unreadable": merged_unreadable,
                "notes": _digest_notes(project, settings.home),
                "prs_checked": include_prs,
            }
        )
    return entries


def _digest_payload(settings: Settings, org: Org, conn, args) -> dict:
    agent = (args.agent or settings.get("AGENTS_AGENT") or "main").strip()
    supervisor = Supervisor(settings, org)
    try:
        org_counts = dict(supervisor.snapshot(conn)["message_counts"])
    finally:
        supervisor.close()

    agent_counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT state, COUNT(*) AS n FROM messages WHERE recipient = ? GROUP BY state", (agent,)
    ).fetchall():
        agent_counts[row["state"]] = int(row["n"])
    top = conn.execute(
        "SELECT id, state, type, subject, created_at, project, body, refs_json,"
        " branch, worktree FROM messages"
        " WHERE recipient = ? AND state IN ('queued', 'needs_input', 'dead')"
        " ORDER BY CASE state WHEN 'queued' THEN 0 WHEN 'needs_input' THEN 1 ELSE 2 END,"
        " created_at DESC LIMIT ?",
        (agent, DIGEST_INBOX_LIMIT),
    ).fetchall()
    resolver = attribution.Resolver(org, settings.home)
    inbox_items = []
    named_projects: list[str] = []
    for row in top:
        item = {
            "id": row["id"],
            "state": row["state"],
            "type": row["type"],
            "subject": row["subject"],
            "created_at": row["created_at"],
        }
        slug = _digest_task_project(resolver, org, row)
        if slug:
            item["project"] = slug
            if slug not in named_projects:
                named_projects.append(slug)
        inbox_items.append(item)

    include_prs = not getattr(args, "no_prs", False)
    prs = _digest_prs(settings, org, conn, include_prs=include_prs)
    payload = {
        "agent": agent,
        "generated_at": db.iso(),
        "advisory": "digest is a brief; `agentsctl show <msg>` is the source for a chosen item",
        "counts": {"inbox": agent_counts, "org": org_counts},
        "inbox": {
            "counts": agent_counts,
            "queued": int(agent_counts.get("queued", 0)),
            "needs_input": int(agent_counts.get("needs_input", 0)),
            "dead": int(agent_counts.get("dead", 0)),
            "running": int(agent_counts.get("running", 0) + agent_counts.get("claimed", 0)),
            "items": inbox_items,
        },
        "prs": prs,
        "schedules": _digest_schedules(settings, org, conn, agent),
        "backlog": _digest_backlog(settings, args),
    }
    if named_projects:
        payload["projects"] = _digest_projects(
            settings, org, named_projects, prs, include_prs=include_prs
        )
    payload["counts"]["open_prs"] = payload["prs"]["open"]
    payload["counts"]["blocked_backlog"] = payload["backlog"]["blocked"]
    payload["counts"]["due_schedules"] = payload["schedules"]["due"]
    return payload


def _digest_project_line(entry: dict) -> str:
    """One project line: open PRs, last merged PR and the notes index line."""
    open_count = entry.get("open")
    open_label = "?" if open_count is None else str(open_count)
    last = entry.get("last_merged")
    if last:
        merged = f"last merged #{last.get('number')} {_short(last.get('title'), 50)}".rstrip()
    elif entry.get("last_merged_unreadable"):
        merged = "last merged unreadable"
    elif not entry.get("prs_checked"):
        merged = "last merged ?"
    else:
        merged = "last merged none"
    notes = entry.get("notes")
    if notes:
        notes_label = f"notes={notes['path']}"
        if notes.get("line"):
            notes_label += f": {_short(notes['line'], 60)}"
    else:
        notes_label = "notes=-"
    return (
        f"   project {entry.get('slug')}  open={open_label}"
        f"  {merged}  {notes_label}"
    )


def _digest_text(payload: dict, limit: int) -> tuple[str, int]:
    lines = [
        f"digest {payload['agent']}  {mbt.mbt_stamp(payload['generated_at']) or '-'}  (advisory; agentsctl show <msg> for one item)",
        "",
        "1) inbox  " + " ".join(f"{key}={value}" for key, value in sorted(payload["inbox"]["counts"].items())),
    ]
    inbox_items = payload["inbox"]["items"]
    if any(item.get("project") for item in inbox_items):
        by_slug = {entry["slug"]: entry for entry in payload.get("projects", [])}
        order: list[str] = []
        grouped: dict[str, list[dict]] = {}
        plain: list[dict] = []
        for item in inbox_items:
            slug = item.get("project")
            if slug:
                if slug not in grouped:
                    grouped[slug] = []
                    order.append(slug)
                grouped[slug].append(item)
            else:
                plain.append(item)
        for slug in order:
            entry = by_slug.get(slug) or {"slug": slug}
            lines.append(_digest_project_line(entry))
            for item in grouped[slug]:
                lines.append(
                    f"      {item['id']}  {item['state']}  {item['type']}"
                    f"  {_short(item['subject'], 80)}"
                )
        for item in plain:
            lines.append(
                f"   {item['id']}  {item['state']}  {item['type']}"
                f"  {_short(item['subject'], 80)}"
            )
    else:
        for item in inbox_items:
            lines.append(
                f"   {item['id']}  {item['state']}  {item['type']}"
                f"  {_short(item['subject'], 80)}"
            )
    if not inbox_items:
        lines.append("   (nothing queued)")

    prs = payload["prs"]
    open_label = "unreadable" if prs["unreadable"] else str(prs["open"])
    lines += ["", f"2) open PRs  {open_label} in {len(prs['repos'])} repo(s), {prs['total']} shown"]
    for pr in prs["items"]:
        lines.append(f"   #{pr['number']}  {_short(pr['title'], 70)}  {pr['url']}")
    if not prs["items"]:
        lines.append("   (none)")

    schedules = payload["schedules"]
    lines += [
        "",
        f"3) schedules  due={schedules['due']} shown={len(schedules['items'])}/{schedules['total']}"
        f"  site={schedules['location']} ({'open' if schedules['window_open'] else 'asleep'}"
        + (f", next open {mbt.mbt_stamp(schedules['next_open'])}" if schedules["next_open"] else "")
        + ")",
    ]
    for item in schedules["items"]:
        lines.append(
            f"   {item['id']}  {item['agent']}  {item['state']}  {mbt.mbt_short(item['next_run']) or '-'}"
        )
    if not schedules["items"]:
        lines.append("   (none)")

    backlog_payload = payload["backlog"]
    counts_line = " ".join(
        f"{state}={value}" for state, value in backlog_payload["counts"].items() if value
    )
    lines += ["", f"4) blocked backlog  {backlog_payload['blocked']}" + (f"  ({counts_line})" if counts_line else "")]
    for item in backlog_payload["items"]:
        lines.append(f"   {item['id']}  {item['state']}  {item['size']}  {_short(item['item'], 70)}")
    if not backlog_payload["items"]:
        lines.append("   (none)")
    if backlog_payload["next_ready"]:
        ready = backlog_payload["next_ready"]
        lines.append(f"   next ready: {ready['id']} {_short(ready['item'], 60)}")

    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, 0
    marker = f"\n[digest truncated: {{omitted}} bytes omitted; raise --max-bytes for the rest]\n"
    reserve = len(marker.format(omitted=len(raw)).encode("utf-8"))
    kept = raw[: max(0, limit - reserve)].decode("utf-8", errors="ignore")
    omitted = len(raw) - len(kept.encode("utf-8"))
    return kept + marker.format(omitted=omitted), omitted


def _digest_json(payload: dict, limit: int) -> tuple[str, int]:
    """Drop list items (never counts) until the JSON document fits."""
    lists = [
        (payload["backlog"], "items"),
        (payload["prs"], "items"),
        (payload["inbox"], "items"),
        (payload["schedules"], "items"),
    ]
    if "projects" in payload:
        lists.append((payload, "projects"))
    omitted = 0
    while True:
        payload["truncated"] = omitted > 0
        if omitted:
            payload["omitted_items"] = omitted
            payload["truncation_marker"] = (
                f"[digest truncated: {omitted} item(s) omitted; raise --max-bytes for the rest]"
            )
        text = json.dumps(payload, ensure_ascii=False) + "\n"
        size = len(text.encode("utf-8"))
        if size <= limit:
            return text, omitted
        longest = max(lists, key=lambda pair: len(pair[0][pair[1]]))
        if not longest[0][longest[1]]:
            # Lists are exhausted: keep counts (never dropped) and the marker.
            slim = {
                "agent": payload["agent"],
                "generated_at": payload["generated_at"],
                "advisory": payload["advisory"],
                "counts": payload["counts"],
                "truncated": True,
                "omitted_items": omitted,
                "truncation_marker": (
                    f"[digest truncated: {omitted} item(s) omitted; raise --max-bytes for the rest]"
                ),
            }
            return json.dumps(slim, ensure_ascii=False) + "\n", omitted
        longest[0][longest[1]].pop()
        omitted += 1


def cmd_digest(args) -> int:
    """One bounded, zero-model cross-queue brief (SI-045).

    Composes the read paths behind ``status``/``waits`` (inbox and PRs),
    ``schedules`` and ``backlog list``. It writes no rows and adds no read
    verb; ``agentsctl show <msg>`` stays the source for a chosen item.
    """
    settings, org, conn, _ = _open(args)
    try:
        agent = (args.agent or settings.get("AGENTS_AGENT") or "main").strip()
        if agent not in org.agents:
            raise ConfigError(
                f"unknown agent {agent!r}; known: {', '.join(sorted(org.agents)) or '(none)'}"
            )
        args.agent = agent
        payload = _digest_payload(settings, org, conn, args)
    finally:
        conn.close()

    limit = max(
        DIGEST_MIN_BYTES, int(getattr(args, "max_bytes", DIGEST_DEFAULT_BYTES) or DIGEST_DEFAULT_BYTES)
    )
    if getattr(args, "json", False):
        text, _ = _digest_json(payload, limit)
    else:
        text, _ = _digest_text(payload, limit)
    sys.stdout.write(text)
    return 0


def cmd_report(args) -> int:
    command = args.report_command

    if command is None:
        project = getattr(args, "project", None)
        if not project:
            raise ConfigError(
                "report needs a subcommand or --project <slug> "
                "(use report status, thread, pr, sprint or --project <slug>)"
            )
        settings, org, conn, _ = _open(args)
        try:
            payload = project_report.build_brief(
                settings,
                org,
                conn,
                project,
                gh_json=_gh_json_optional,
            )
        finally:
            conn.close()
        if getattr(args, "json", False):
            _json_out({key: value for key, value in payload.items() if key != "lines"})
        else:
            print(payload["text"], end="")
        return 0

    if command == "status":
        settings, org, conn, _ = _open(args)
        try:
            payload = _waits_snapshot(
                settings, org, conn, include_prs=not getattr(args, "no_prs", False)
            )
        finally:
            conn.close()
        if getattr(args, "json", False):
            _json_out(payload)
        elif getattr(args, "brief", False):
            print(_brief_line(payload))
        else:
            print(_brief_line(payload))
            for item in payload["repos"]:
                state = "unreadable" if item["unreadable"] else str(item["open"])
                print(f"{item['project']} {item['repo']}: {state} open PR(s)")
            for item in payload["stale_loopbacks"]:
                print(
                    f"loopback STALE: {item['peer']} (last sent {item['last_sent'] or '-'}, "
                    f"last received {item['last_received'] or '-'})"
                )
        return 0

    if command == "thread":
        _, _, conn, _ = _open(args)
        try:
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ? OR id LIKE ?",
                (args.id, args.id + "%"),
            ).fetchone()
            if row is None:
                print(f"message not found: {args.id}", file=sys.stderr)
                return 1
            root = row["root_id"] or row["id"]
            # Tolerate rows enqueued directly with reply_to but no root_id:
            # walk up to the thread root, then match both links.
            while row["reply_to"] and not row["root_id"]:
                parent = conn.execute(
                    "SELECT id, root_id, reply_to FROM messages WHERE id = ?",
                    (row["reply_to"],),
                ).fetchone()
                if parent is None:
                    break
                root = parent["root_id"] or parent["id"]
                row = parent
            rows = conn.execute(
                "SELECT id, root_id, state, recipient, sender, type, subject, created_at "
                "FROM messages WHERE id = ? OR root_id = ? OR reply_to = ? "
                # rowid is insertion order: ids are msg_<ms><random>, so id
                # ordering is random between rows sharing a created_at.
                "ORDER BY created_at, rowid",
                (root, root, root),
            ).fetchall()
        finally:
            conn.close()
        if getattr(args, "json", False):
            _json_out([db.row_to_dict(item) for item in rows])
            return 0
        table = [
            [
                item["id"],
                item["state"],
                item["recipient"],
                item["sender"],
                item["type"],
                _short(item["subject"], 50),
                item["created_at"],
            ]
            for item in rows
        ]
        print(_table(table, ["id", "state", "to", "from", "type", "subject", "created"]))
        return 0

    if command == "sprint":
        settings = _settings(args)
        path = (
            Path(args.file)
            if getattr(args, "file", None)
            else backlog_store.path_for(settings.home)
        )
        ids = [part.strip() for part in (args.ids or "").split(",") if part.strip()]
        if not ids:
            print(
                "error: --ids needs at least one id, e.g. --ids SI-075,SI-076",
                file=sys.stderr,
            )
            return 2
        try:
            items = backlog_store.parse(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            print(f"no backlog file at {path}", file=sys.stderr)
            return 1
        except backlog_store.BacklogError as exc:
            print(f"error: backlog: {exc}", file=sys.stderr)
            return 2
        cache: dict[int, dict | None] = {}

        def resolve(number: int):
            if number not in cache:
                cache[number] = _gh_pr_merge_state(number, settings.home)
            return cache[number]

        rows = backlog_store.sprint_report(items, ids, resolve)
        if getattr(args, "json", False):
            _json_out(rows)
            return 0
        table = [
            [
                row["id"],
                row["state"],
                row["owner"] or "-",
                "-" if row["pr"] is None else f"#{row['pr']}",
                row["pr_state"],
                (row["merge_sha"] or "-")[:12],
            ]
            for row in rows
        ]
        print(_table(table, ["id", "state", "owner", "pr", "pr_state", "merge_sha"]))
        return 0

    if command == "pr":
        _, org, conn, _ = _open(args)
        try:
            project = org.project(args.project) if args.project else None
            if args.project and project is None:
                raise ConfigError(
                    f"unknown project {args.project!r}; known: "
                    f"{', '.join(sorted(org.projects)) or '(none)'}"
                )
            repo = args.repo or (project.repo if project else None)
            if not repo:
                raise ConfigError("provide --repo or configure repo for the project")
            try:
                data = _gh_json(
                    [
                        "pr",
                        "view",
                        str(args.number),
                        "-R",
                        repo,
                        "--json",
                        "number,title,state,isDraft,mergeable,reviewDecision,"
                        "statusCheckRollup,headRefName,baseRefName,url,updatedAt",
                    ]
                )
            except RuntimeError as exc:
                raise ConfigError(str(exc)) from exc
        finally:
            conn.close()
        pr = data[0] if data else {}
        payload = {
            "repo": repo,
            "number": pr.get("number", args.number),
            "title": pr.get("title") or "",
            "state": (pr.get("state") or "").upper(),
            "draft": bool(pr.get("isDraft")),
            "mergeable": (pr.get("mergeable") or "").upper() or "UNKNOWN",
            "review": (pr.get("reviewDecision") or "").upper() or "NONE",
            "checks": rollup_state(pr.get("statusCheckRollup")),
            "branch": pr.get("headRefName") or "",
            "base": pr.get("baseRefName") or "",
            "url": pr.get("url") or "",
            "updated_at": pr.get("updatedAt") or "",
        }
        if getattr(args, "json", False):
            _json_out(payload)
            return 0
        draft = " draft" if payload["draft"] else ""
        print(
            f"#{payload['number']}{draft} {payload['state']} {_short(payload['title'], 60)}"
        )
        print(
            f"checks={payload['checks']} review={payload['review'].lower()} "
            f"mergeable={payload['mergeable']} {payload['branch']}->{payload['base']}"
        )
        if payload["url"]:
            print(payload["url"])
        return 0

    raise ConfigError(f"unknown report command: {command}")


def _log_tail(log_path: str | None, tail_bytes: int = 8192) -> str:
    """Last ``tail_bytes`` of a run log, or "" when it is absent/unreadable."""
    if not log_path:
        return ""
    try:
        path = Path(log_path)
        if not path.is_file():
            return ""
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - tail_bytes))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _last_log_line(log_path: str | None, tail_bytes: int = 8192) -> str:
    """Last non-empty line of a run log, or "" when it is absent/unreadable."""
    for line in reversed(_log_tail(log_path, tail_bytes).splitlines()):
        text = line.strip()
        if text:
            return text
    return ""


# CI triage (SI-043): a red job log names its failing tests, but the ids are
# buried in thousands of lines. These patterns read them from the tail we
# already fetch for the last error line, so no new log download is needed.
_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+([^\s(]+)")
_PYTEST_FAIL_RE = re.compile(r"^(?:FAILED|ERROR)\s+([^\s]+)")
_LAST_GREEN_RE = re.compile(r"last[ _-]green(?:[ _-]commit)?\s*[:=]\s*([0-9a-fA-F]{7,40})", re.I)
_CI_REPO_RE = re.compile(r"GITHUB_REPOSITORY\s*[:=]\s*([\w.-]+/[\w.-]+)")
_CI_BRANCH_RE = re.compile(r"GITHUB_(?:HEAD_REF|REF_NAME)\s*[:=]\s*([\w./-]+)")
TRIAGE_TEST_LIMIT = 8


def parse_ci_log_tail(text: str) -> dict:
    """Failing test ids and CI context from a job-log tail.

    Understands unittest (``FAIL: test_x (mod.Class.test_x)``), pytest
    (``FAILED path::test_x``) and a ``last_green=<sha>`` marker. Branch hints
    come from the Actions environment block, when the log carries one.
    """
    tests: list[str] = []
    repo = branch = None
    last_green = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        match = _UNITTEST_FAIL_RE.match(line) or _PYTEST_FAIL_RE.match(line)
        if match:
            test_id = match.group(1).rstrip(":,.")
            if test_id and test_id not in tests:
                tests.append(test_id)
            continue
        if last_green is None:
            marker = _LAST_GREEN_RE.search(line)
            if marker:
                last_green = marker.group(1).lower()
        if repo is None:
            found = _CI_REPO_RE.search(line)
            if found:
                repo = found.group(1)
        if branch is None:
            found = _CI_BRANCH_RE.search(line)
            if found:
                branch = found.group(1)
    return {
        "tests": tests[:TRIAGE_TEST_LIMIT],
        "repo": repo,
        "branch": branch,
        "last_green": last_green,
    }


def last_green_commit(repo: str, branch: str) -> str | None:
    """Newest completed green Actions run head on ``branch``, or None.

    Advisory only: an unreadable gh (no token, blocked egress) yields None
    instead of failing the runs listing.
    """
    runs = _gh_json_optional(
        ["run", "list", "-R", repo, "--branch", branch, "--limit", "50", "--json", "headSha,status,conclusion"]
    )
    for run in runs or []:
        if str(run.get("status") or "").upper() != "COMPLETED":
            continue
        if str(run.get("conclusion") or "").upper() != "SUCCESS":
            continue
        sha = full_sha(run.get("headSha"))
        if sha:
            return sha
    return None


def ci_run_triage(log_path: str | None, cache: dict | None = None) -> dict:
    """``{"tests": [...], "last_green": sha}`` for a failed run, else ``{}``.

    Only a log that names a failing test triggers the branch lookup, so a
    green log costs nothing and adds nothing to the run listing.
    """
    info = parse_ci_log_tail(_log_tail(log_path))
    if not info["tests"]:
        return {}
    result: dict = {"tests": info["tests"]}
    green = info["last_green"]
    if green is None and info["repo"] and info["branch"]:
        cache = {} if cache is None else cache
        key = (info["repo"], info["branch"])
        if key not in cache:
            cache[key] = last_green_commit(info["repo"], info["branch"])
        green = cache[key]
    if green:
        result["last_green"] = green
    return result


def _triage_cell(item: dict) -> str:
    """One table cell: ``test=<id> last_green=<sha>`` or "-" when green/clean."""
    parts = []
    if item.get("tests"):
        parts.append("test=" + ",".join(item["tests"]))
    if item.get("last_green"):
        parts.append("last_green=" + item["last_green"])
    return " ".join(parts) or "-"


def cmd_runs(args) -> int:
    _, _, conn, _ = _open(args)
    try:
        query = (
            "SELECT id, agent, status, exit_code, stop_cause, error, log_path,"
            " transcript_path, started_at, loop_guard_json"
            " FROM runs WHERE 1=1"
        )
        params: list = []
        if getattr(args, "failed", False):
            query += " AND status = 'failed'"
        if getattr(args, "agent", None):
            query += " AND agent = ?"
            params.append(args.agent)
        query += " ORDER BY started_at DESC LIMIT ?"
        params.append(max(1, int(getattr(args, "limit", 20) or 20)))
        rows = conn.execute(query, params).fetchall()
        payload = []
        green_cache: dict = {}
        for row in rows:
            error_line = _last_log_line(row["log_path"]) or (row["error"] or "").strip() or "-"
            loop_guard = db.loads(row["loop_guard_json"], None)
            if isinstance(loop_guard, dict) and loop_guard.get("kind") == "no_progress":
                error_line = (
                    f"{error_line} [no_progress x{loop_guard.get('repeat_count', '?')}, "
                    f"{loop_guard.get('distinct_calls', '?')} distinct calls]"
                )
            elif isinstance(loop_guard, dict) and loop_guard.get("signature"):
                error_line = (
                    f"{error_line} [signature {loop_guard['signature']} "
                    f"x{loop_guard.get('repeat_count', '?')}]"
                )
            triage = ci_run_triage(row["log_path"], green_cache) if row["status"] == "failed" else {}
            error_class = metrics.classify_error(row["error"])
            if row["status"] == "failed":
                # runs.error is a truncated stdout mirror, so a provider
                # thinking-block 400 arrives as a bare exit code. The
                # session.error event names the rejection; surface it beside
                # the exit code without changing the metrics taxonomy.
                cause = runner.run_session_error(conn, row["id"], row["transcript_path"])
                if not cause and runner.is_thinking_400(error_line):
                    cause = error_line
                if cause:
                    if runner.is_thinking_400(cause):
                        error_class = "thinking_400"
                    if cause not in error_line:
                        error_line = f"{error_line} | {cause}"
            payload.append(
                {
                    "id": row["id"],
                    "agent": row["agent"],
                    "status": row["status"],
                    "exit_code": row["exit_code"],
                    "stop_cause": row["stop_cause"],
                    "error": error_line,
                    "loop_guard": loop_guard if isinstance(loop_guard, dict) else None,
                    "error_class": error_class,
                    "tests": triage.get("tests", []),
                    "last_green": triage.get("last_green"),
                    "started_at": row["started_at"],
                }
            )
    finally:
        conn.close()

    if getattr(args, "json", False):
        _json_out(payload)
        return 0
    if not payload:
        print("no failed runs" if getattr(args, "failed", False) else "no runs")
        return 0
    table = [
        [
            item["id"],
            item["agent"],
            item["status"],
            "-" if item["exit_code"] is None else str(item["exit_code"]),
            item["stop_cause"] or "-",
            item["error_class"],
            _short(item["error"], 120),
            _triage_cell(item),
            mbt.mbt_stamp(item["started_at"]) or "-",
        ]
        for item in payload
    ]
    detailed_lines = [
        _table(
            table,
            [
                "run",
                "agent",
                "status",
                "exit",
                "stop_cause",
                "class",
                "last error",
                "triage",
                "started (MBT)",
            ],
        )
    ]
    counts = {cause: 0 for cause in stop_policy.STOP_CAUSES}
    for item in payload:
        if item["stop_cause"] in counts:
            counts[item["stop_cause"]] += 1
    if any(counts.values()):
        split = " ".join(f"{cause}={counts[cause]}" for cause in stop_policy.STOP_CAUSES)
        detailed_lines.append(f"\nstop causes: {split}")
    detailed = "\n".join(detailed_lines)
    if concise.enabled(args):
        compact_lines = [
            concise.line(
                [
                    item["id"],
                    item["agent"],
                    item["status"],
                    "-" if item["exit_code"] is None else str(item["exit_code"]),
                    item["stop_cause"] or "-",
                    item["error_class"],
                    concise.short(item["error"], 80),
                ]
            )
            for item in payload
        ]
        if any(counts.values()):
            compact_lines.append(
                "stop causes: " + " ".join(f"{cause}={counts[cause]}" for cause in stop_policy.STOP_CAUSES)
            )
        compact_lines.append(concise.hint("./agentsctl runs --full"))
        compact = "\n".join(compact_lines)
        concise.record_call("runs", detailed, compact, args=args, concise_mode=True)
        print(compact)
    else:
        concise.record_call("runs", detailed, detailed, args=args, concise_mode=False)
        print(detailed)
    return 0


EXPLAIN_TOOL_STEPS = ("tool.start", "tool.complete")
EXPLAIN_ENTRY_KEYS = ("ts", "seq", "step", "tool", "status", "duration_ms", "detail")
EXPLAIN_RESERVED_KEYS = {"ts", "run_id", "message_id", "seq", "step", "status"}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _explain_tool_row(start: dict | None, complete: dict | None) -> dict:
    anchor = start or complete or {}
    duration = (complete or {}).get("duration_ms")
    return {
        "ts": anchor.get("ts"),
        "seq": anchor.get("seq"),
        "step": "tool",
        "tool": str((start or complete or {}).get("tool") or "tool"),
        "status": str((complete or {}).get("status") or ("started" if start else "unknown")),
        "duration_ms": float(duration) if _is_number(duration) else None,
        "detail": None,
        "_started": (start or {}).get("ts"),
        "_ended": (complete or {}).get("ts"),
    }


def _explain_tool_rows(entries: list[dict]) -> list[dict]:
    """One row per tool call, pairing ``tool.start`` with ``tool.complete``.

    A call that never completed (killed run, truncated trace) keeps its start
    row with status ``started`` and an unknown duration; a complete without a
    matching start is still shown. The duration is only what the trace
    recorded on the complete line, never an inference.
    """
    groups: dict[str, dict[str, list[dict]]] = {}
    for entry in entries:
        step = entry.get("step")
        if step not in EXPLAIN_TOOL_STEPS:
            continue
        key = str(entry.get("call_id") or entry.get("tool") or "tool")
        group = groups.setdefault(key, {"starts": [], "completes": []})
        bucket = "starts" if step == "tool.start" else "completes"
        group[bucket].append(entry)
    rows = []
    for group in groups.values():
        starts, completes = group["starts"], group["completes"]
        for index, start in enumerate(starts):
            complete = completes[index] if index < len(completes) else None
            rows.append(_explain_tool_row(start, complete))
        for complete in completes[len(starts) :]:
            rows.append(_explain_tool_row(None, complete))
    return rows


def _explain_compact_rows(entries: list[dict]) -> list[dict]:
    """One row per compaction event present in the trace."""
    rows = []
    for entry in entries:
        step = str(entry.get("step") or "")
        if "compact" not in step.lower():
            continue
        detail = []
        for key in sorted(entry):
            if key in EXPLAIN_RESERVED_KEYS or key.startswith("_"):
                continue
            value = entry[key]
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                detail.append(f"{key}={_short(str(value), 60)}")
        rows.append(
            {
                "ts": entry.get("ts"),
                "seq": entry.get("seq"),
                "step": step,
                "tool": None,
                "status": str(entry.get("status") or "ok"),
                "duration_ms": (
                    float(entry["duration_ms"]) if _is_number(entry.get("duration_ms")) else None
                ),
                "detail": " ".join(detail) or None,
            }
        )
    return rows


def _explain_setup_rows(entries: list[dict]) -> list[dict]:
    """One row per project-setup preflight line (SI-096)."""
    rows = []
    for entry in entries:
        step = str(entry.get("step") or "")
        if step not in ("setup.preflight", "setup.command"):
            continue
        duration = entry.get("duration_ms")
        if step == "setup.preflight":
            detail = " ".join(
                [
                    f"project={entry.get('project') or '-'}",
                    f"checkout={_short(str(entry.get('checkout') or '-'), 80)}",
                    f"reason={entry.get('reason') or '-'}",
                    f"commands={entry.get('command_count', 0)}",
                ]
            )
            tool = None
        else:
            output = str(entry.get("output") or "").strip().splitlines()
            detail = f"exit={entry.get('exit_code')}"
            if output:
                detail += f"  {_short(output[-1], 100)}"
            tool = str(entry.get("tool") or "")
        rows.append(
            {
                "ts": entry.get("ts"),
                "seq": entry.get("seq"),
                "step": step,
                "tool": tool,
                "status": str(entry.get("status") or "unknown"),
                "duration_ms": float(duration) if _is_number(duration) else None,
                "detail": detail,
            }
        )
    return rows


def _explain_verify_rows(entries: list[dict]) -> list[dict]:
    """One row per recorded verify receipt (SI-157)."""
    rows = []
    for entry in entries:
        if str(entry.get("step") or "") != trace_store.VERIFY_STEP:
            continue
        detail = f"exit={entry.get('exit_code')}"
        failing = str(entry.get("first_failing_line") or "")
        if failing:
            detail += f" {_short(failing, 100)}"
        rows.append(
            {
                "ts": entry.get("ts"),
                "seq": entry.get("seq"),
                "step": trace_store.VERIFY_STEP,
                "tool": str(entry.get("tool") or ""),
                "status": str(entry.get("status") or "ok"),
                "duration_ms": (
                    float(entry["duration_ms"]) if _is_number(entry.get("duration_ms")) else None
                ),
                "detail": detail,
            }
        )
    return rows


def _explain_model_fallback_rows(entries: list[dict]) -> list[dict]:
    """One row per fallback-model switch (SI-194)."""
    rows = []
    for entry in entries:
        if str(entry.get("step") or "") != trace_store.MODEL_FALLBACK_STEP:
            continue
        detail = (
            f"{entry.get('failed_model') or 'default'}"
            f" -> {entry.get('model') or 'default'}"
        )
        reason = str(entry.get("reason") or "")
        if reason:
            detail += f" {_short(reason, 100)}"
        rows.append(
            {
                "ts": entry.get("ts"),
                "seq": entry.get("seq"),
                "step": trace_store.MODEL_FALLBACK_STEP,
                "tool": None,
                "status": str(entry.get("status") or "applied"),
                "duration_ms": (
                    float(entry["duration_ms"])
                    if _is_number(entry.get("duration_ms"))
                    else None
                ),
                "detail": detail,
            }
        )
    return rows


def _explain_wip_rows(entries: list[dict]) -> list[dict]:
    """One row per WIP checkpoint commit (SI-098)."""
    rows = []
    for entry in entries:
        if str(entry.get("step") or "") != "wip.checkpoint":
            continue
        detail = " ".join(
            [
                f"commit={_short(str(entry.get('commit') or '-'), 12)}",
                f"files={entry.get('files', '-')}",
                f"branch={_short(str(entry.get('branch') or '-'), 60)}",
            ]
        )
        rows.append(
            {
                "ts": entry.get("ts"),
                "seq": entry.get("seq"),
                "step": "wip.checkpoint",
                "tool": None,
                "status": str(entry.get("status") or "ok"),
                "duration_ms": None,
                "detail": detail,
            }
        )
    return rows


def _explain_sort_key(row: dict):
    ts = row.get("ts")
    seq = row.get("seq")
    return (
        ts if isinstance(ts, str) else "",
        seq if isinstance(seq, int) and not isinstance(seq, bool) else 0,
    )


def _explain_payload(settings, row, error_line: str) -> dict:
    present, entries = trace_store.read_trace_status(settings.runtime_dir, row["id"])
    timeline = [
        {
            "ts": row["started_at"],
            "seq": 0,
            "step": "run.start",
            "tool": None,
            "status": None,
            "duration_ms": None,
            "detail": f"agent={row['agent']} message={row['message_id']}",
        }
    ]
    events = (
        _explain_tool_rows(entries)
        + _explain_compact_rows(entries)
        + _explain_setup_rows(entries)
        + _explain_wip_rows(entries)
        + _explain_model_fallback_rows(entries)
        + _explain_verify_rows(entries)
    )
    timeline.extend(sorted(events, key=_explain_sort_key))
    timeline.append(
        {
            "ts": None,
            "seq": None,
            "step": "run.stop",
            "tool": None,
            "status": row["status"],
            "duration_ms": None,
            "detail": (
                f"stop_cause={row['stop_cause'] or '-'}"
                f" exit={'-' if row['exit_code'] is None else row['exit_code']}"
                f" status={row['status']}"
            ),
        }
    )
    if error_line:
        timeline.append(
            {
                "ts": None,
                "seq": None,
                "step": "run.error",
                "tool": None,
                "status": row["status"],
                "duration_ms": None,
                "detail": error_line,
            }
        )
    return {
        "id": row["id"],
        "agent": row["agent"],
        "message_id": row["message_id"],
        "started_at": row["started_at"],
        "status": row["status"],
        "exit_code": row["exit_code"],
        "stop_cause": row["stop_cause"],
        "error": error_line or None,
        "timeline": timeline,
        "trace_present": present,
    }


def _public_explain(payload: dict) -> dict:
    """``--json`` view: the same keys for every run, trace or not."""
    view = {key: value for key, value in payload.items() if key != "timeline"}
    view["timeline"] = [
        {key: item.get(key) for key in EXPLAIN_ENTRY_KEYS} for item in payload["timeline"]
    ]
    return view


def _explain_time(value) -> str:
    return value if isinstance(value, str) and value.strip() else "-"


def _explain_detail(item: dict) -> str:
    step = item["step"]
    if step == "tool":
        started = _explain_time(item.get("_started")) if item.get("_started") else "-"
        ended = _explain_time(item.get("_ended"))
        duration = item.get("duration_ms")
        duration_cell = f"{duration:g}ms" if _is_number(duration) else "-"
        return f"{item['tool']}  {item['status']}  {duration_cell}  {started} -> {ended}"
    if step == "run.start":
        return f"{item['detail']}  started_at={item['ts'] or '-'}"
    if step == "setup.command":
        duration = item.get("duration_ms")
        duration_cell = f"{duration:g}ms" if _is_number(duration) else "-"
        return f"{item['tool']}  {item['status']}  {duration_cell}  {item['detail'] or '-'}"
    return f"{item['detail'] or '-'}"


def cmd_runs_explain(args) -> int:
    # Read-only: skip register_agents/projects and ensure_dirs so the command
    # neither writes rows nor creates directories.
    settings = _settings(args)
    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn, fast=True)
        row = conn.execute(
            "SELECT id, message_id, agent, status, exit_code, stop_cause, error, log_path,"
            " started_at FROM runs WHERE id = ? OR id LIKE ? ORDER BY started_at DESC LIMIT 1",
            (args.run_id, args.run_id + "%"),
        ).fetchone()
        if row is None:
            print(f"no run found for {args.run_id}", file=sys.stderr)
            return 1
        error_line = (row["error"] or "").strip()
        if not error_line and row["status"] != "completed":
            # A green run's log ends with the result JSON, which is not an error.
            error_line = _last_log_line(row["log_path"])
        payload = _explain_payload(settings, row, error_line)
    finally:
        conn.close()
    if getattr(args, "json", False):
        _json_out(_public_explain(payload))
        return 0
    rows = [[item["step"], _explain_detail(item)] for item in payload["timeline"]]
    print(_table(rows, ["step", "detail"]))
    if not payload["trace_present"]:
        missing = trace_store.trace_path(settings.runtime_dir, row["id"])
        print(f"\nno trace: {missing} (run summary only)")
    return 0


def _runs_tree_payload(conn: sqlite3.Connection, root_arg: str) -> dict | None:
    root_row = conn.execute(
        "SELECT root_id FROM messages WHERE id = ? OR root_id = ?"
        " ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, created_at LIMIT 1",
        (root_arg, root_arg, root_arg),
    ).fetchone()
    if root_row is None:
        return None
    root_id = str(root_row["root_id"] or root_arg)
    message_count = int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE root_id = ?", (root_id,)
        ).fetchone()["n"]
    )
    rows = conn.execute(
        "SELECT r.id AS run_id, r.message_id AS message_id, r.agent AS agent,"
        " r.status AS status, r.error AS error, r.tokens_json AS tokens_json,"
        " r.started_at AS started_at, r.ended_at AS ended_at"
        " FROM messages m JOIN runs r ON r.message_id = m.id"
        " WHERE m.root_id = ?"
        " ORDER BY COALESCE(r.started_at, '') ASC,"
        " COALESCE(m.created_at, '') ASC, r.id ASC",
        (root_id,),
    ).fetchall()
    runs = []
    by_state: dict[str, int] = {}
    by_failure_class: dict[str, int] = {}
    total_tokens = 0
    total_input = 0
    total_output = 0
    total_usd = 0.0
    for row in rows:
        tokens = db.loads(row["tokens_json"], {}) or {}
        part = metrics.token_split(tokens)
        usd = metrics.usage_cost(
            tokens, basis=metrics.cost_basis(row["started_at"])
        )["usd"]
        state = str(row["status"] or "unknown")
        failure_class = (
            metrics.classify_error(row["error"]) if state == "failed" else None
        )
        by_state[state] = by_state.get(state, 0) + 1
        if failure_class:
            by_failure_class[failure_class] = (
                by_failure_class.get(failure_class, 0) + 1
            )
        total_tokens += part["total"]
        total_input += part["input"]
        total_output += part["output"]
        total_usd += usd
        runs.append(
            {
                "id": row["run_id"],
                "message_id": row["message_id"],
                "agent": str(row["agent"] or ""),
                "state": state,
                "status": state,
                "tokens": part["total"],
                "input_tokens": part["input"],
                "output_tokens": part["output"],
                "est_usd": round(usd, 6),
                "failure_class": failure_class,
                "error": (row["error"] or "").strip() or None,
                "started_at": row["started_at"],
                "ended_at": row["ended_at"],
            }
        )
    totals = {
        "messages": message_count,
        "runs": len(runs),
        "tokens": total_tokens,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "est_usd": round(total_usd, 6),
        "failed": by_state.get("failed", 0),
        "by_state": dict(sorted(by_state.items())),
        "by_failure_class": dict(sorted(by_failure_class.items())),
    }
    return {
        "root_id": root_id,
        "messages": message_count,
        "runs": runs,
        "totals": totals,
    }


def cmd_runs_tree(args) -> int:
    # Read-only: skip register_agents/projects and ensure_dirs so the command
    # neither writes rows nor creates directories.
    settings = _settings(args)
    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn, fast=True)
        payload = _runs_tree_payload(conn, args.root_id)
    finally:
        conn.close()
    if payload is None:
        print(f"no root found for {args.root_id}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        _json_out(payload)
        return 0
    table = [
        [
            item["id"],
            item["agent"],
            item["state"],
            str(item["tokens"]),
            f"{item['est_usd']:.6f}",
            item["failure_class"] or "-",
        ]
        for item in payload["runs"]
    ]
    print(_table(table, ["run", "agent", "state", "tokens", "est_usd", "failure_class"]))
    totals = payload["totals"]
    line = (
        f"root {payload['root_id']}: messages={totals['messages']}"
        f" runs={totals['runs']} tokens={totals['tokens']}"
        f" est_usd={totals['est_usd']:.6f} failed={totals['failed']}"
    )
    if totals["by_failure_class"]:
        split = " ".join(
            f"{name}={count}"
            for name, count in totals["by_failure_class"].items()
        )
        line += f" by_failure_class=[{split}]"
    print(line)
    return 0


def _latest_wip_checkpoint(entries: list[dict]) -> dict | None:
    for entry in reversed(entries):
        if str(entry.get("step") or "") != "wip.checkpoint":
            continue
        if str(entry.get("commit") or "").strip():
            return entry
    return None


def _run_private_worktree(settings, conn, row, checkpoint: dict) -> Path | None:
    candidates: list[str] = []
    if row["workdir"]:
        candidates.append(str(row["workdir"]))
    if row["message_id"]:
        message = conn.execute(
            "SELECT worktree FROM messages WHERE id = ?", (row["message_id"],)
        ).fetchone()
        if message is not None and message["worktree"]:
            candidates.append(str(message["worktree"]))
    for candidate in candidates:
        root = worktree_store.private_checkout(settings, candidate)
        if root is not None:
            return root
    branch = str(checkpoint.get("branch") or "")
    match = re.match(r"^agent/([^/]+)/([^/]+)$", branch)
    if match:
        candidate = worktree_store.private_path(settings, match.group(1), match.group(2))
        root = worktree_store.private_checkout(settings, candidate)
        if root is not None:
            return root
    return None


def _restore_relative_path(root: Path, raw: str | None) -> str | None:
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        raise ConfigError("--path must not be empty")
    try:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        relative = candidate.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        raise ConfigError(f"path is outside the run's private worktree: {value}") from None
    if relative in ("", "."):
        raise ConfigError(f"--path must name a file inside the private worktree: {value}")
    return relative


def cmd_runs_restore(args) -> int:
    settings = _settings(args)
    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn, fast=True)
        row = conn.execute(
            "SELECT id, message_id, workdir FROM runs WHERE id = ? OR id LIKE ?"
            " ORDER BY started_at DESC LIMIT 1",
            (args.run_id, args.run_id + "%"),
        ).fetchone()
        if row is None:
            print(f"no run found for {args.run_id}", file=sys.stderr)
            return 1
        run_id = row["id"]
        checkpoint = _latest_wip_checkpoint(
            trace_store.read_trace(settings.runtime_dir, run_id)
        )
        if checkpoint is None:
            print(f"no wip checkpoint for run {run_id}", file=sys.stderr)
            return 1
        root = _run_private_worktree(settings, conn, row, checkpoint)
    finally:
        conn.close()
    if root is None:
        print(f"run {run_id} has no private worktree", file=sys.stderr)
        return 1
    try:
        relative = _restore_relative_path(root, getattr(args, "path", None))
        result = worktree_store.restore_checkpoint(
            root, str(checkpoint.get("commit") or ""), relative, apply=bool(args.apply)
        )
    except (ConfigError, worktree_store.WorktreeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.apply:
        target = relative or "all files"
        print(f"restored {target} from {result['commit']} in {root}")
        return 0
    print(f"checkpoint {result['commit']} in {root}")
    if result["diff"]:
        sys.stdout.write(result["diff"])
        if not result["diff"].endswith("\n"):
            sys.stdout.write("\n")
    else:
        print("(no differences)")
    return 0


def cmd_runs_answer(args) -> int:
    settings = _settings(args)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_db(conn, fast=True)
    try:
        payload = runner.answer_run(conn, args.run_id, args.text)
    except runner.AnswerError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        conn.close()
    if getattr(args, "json", False):
        _json_out(payload)
        return 0
    print(payload["summary"])
    return 0


def cmd_logs(args) -> int:
    _, _, conn, _ = _open(args)
    row = conn.execute(
        "SELECT * FROM runs WHERE id = ? OR id LIKE ? OR message_id = ? ORDER BY started_at DESC LIMIT 1",
        (args.id, args.id + "%", args.id),
    ).fetchone()
    if row is None:
        print(f"no run found for {args.id}", file=sys.stderr)
        conn.close()
        return 1
    path = Path(row["transcript_path"] or "")
    if not path.is_file():
        path = Path(row["log_path"] or "")
    if not path.is_file():
        print(f"transcript missing: {path}", file=sys.stderr)
        conn.close()
        return 1
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.lines :]:
        print(line)
    conn.close()
    return 0


def cmd_retry(args) -> int:
    _, _, conn, _ = _open(args)
    row = conn.execute("SELECT * FROM messages WHERE id = ? OR id LIKE ?", (args.id, args.id + "%")).fetchone()
    if row is None:
        print(f"message not found: {args.id}", file=sys.stderr)
        conn.close()
        return 1
    if row["state"] == "waiting":
        inbox.cancel_wait(conn, row["id"], reason="retry cleared waiting state")
    fresh = args.fresh
    if not fresh and not args.resume and runner.last_attempt_thinking_400(conn, row["id"]):
        fresh = True
        print(
            f"{row['id']} last attempt died on the provider thinking-block 400;"
            " retrying fresh (use --resume to keep the stored session)",
            file=sys.stderr,
        )
    inbox.requeue(conn, row["id"], fresh_session=fresh)
    print(f"requeued {row['id']} -> {row['recipient']} (fresh_session={fresh})")
    if args.run:
        settings = _settings(args)
        org = Org.load(settings.org_config_path)
        supervisor = Supervisor(settings, org)
        try:
            with supervisor.lock() as acquired:
                if not acquired:
                    print("another supervisor is running; message queued for it", file=sys.stderr)
                else:
                    print(json.dumps(supervisor.run_once(), indent=2))
        finally:
            supervisor.close()
            conn.close()
        return 0
    conn.close()
    return 0


def _cancel_args(args) -> tuple[str | None, str | None]:
    """Split a cancel/dismiss invocation into (free text, enum code)."""
    code = getattr(args, "reason_code", None)
    if code:
        code = inbox.validate_cancel_code(code)
    reason = (getattr(args, "reason", None) or "").strip() or None
    return reason, code


def cmd_cancel(args) -> int:
    try:
        reason, code = _cancel_args(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if reason is None and code is None:
        # The built-in default is the enum value, so the default path is reported.
        reason, code = "operator", "operator"
    reason = reason or code
    settings = _settings(args)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_db(conn, fast=True)
    mailbox = Mailbox(settings.mail_dir)
    row = conn.execute("SELECT * FROM messages WHERE id = ? OR id LIKE ?", (args.id, args.id + "%")).fetchone()
    if row is None:
        print(f"message not found: {args.id}", file=sys.stderr)
        conn.close()
        return 1
    if row["state"] in {"done", "cancelled", "dead", "failed", "needs_input"}:
        print(f"{row['id']} is already {row['state']}")
        conn.close()
        return 0

    run = conn.execute(
        "SELECT id, pid FROM runs WHERE message_id = ? AND status = 'running' ORDER BY started_at DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    signalled = False
    if run is not None and run["pid"]:
        try:
            runner.terminate_process(int(run["pid"]))
            signalled = True
        except OSError as exc:
            print(f"cannot signal pid {run['pid']}: {exc}", file=sys.stderr)
    if run is not None:
        conn.execute(
            "UPDATE steering SET state = 'dropped' WHERE run_id = ? AND state IN ('pending', 'delivering')",
            (run["id"],),
        )
    inbox.set_state(
        conn, row["id"], "cancelled", mailbox=mailbox, actor="cli",
        reason=reason, code=code,
    )
    db.audit(
        conn,
        "cli",
        "message.cancelled",
        row["id"],
        {
            "run": run["id"] if run is not None else None,
            "pid": run["pid"] if run is not None else None,
            "reason": reason,
            "code": code,
        },
    )
    print(
        f"cancelled {row['id']} -> {row['recipient']}"
        + (f" (run {run['id']}, signal {'sent' if signalled else 'not sent'})" if run is not None else "")
    )
    conn.close()
    return 0


def cmd_dismiss(args) -> int:
    """Close needs_input/dead messages that no longer need an answer.

    The human answers a question once; every other copy of it (retries, standups
    that re-asked, superseded reports) should leave the needs_input queue.
    """
    try:
        reason, code = _cancel_args(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if reason is None and code is None:
        reason, code = "answered", "answered"
    reason = reason or code
    settings = _settings(args)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_db(conn, fast=True)
    mailbox = Mailbox(settings.mail_dir)
    closable = {"needs_input", "dead", "failed"}
    if args.all:
        rows = conn.execute(
            f"SELECT id, state FROM messages WHERE state IN ({','.join('?' for _ in closable)})",
            tuple(closable),
        ).fetchall()
    else:
        rows = []
        for raw in args.ids:
            row = conn.execute("SELECT id, state FROM messages WHERE id = ? OR id LIKE ?", (raw, raw + "%")).fetchone()
            if row is None:
                print(f"message not found: {raw}", file=sys.stderr)
                continue
            rows.append(row)
    dismissed = 0
    for row in rows:
        if row["state"] not in closable:
            print(f"{row['id']} is {row['state']}; only needs_input/dead/failed can be dismissed", file=sys.stderr)
            continue
        inbox.set_state(
            conn, row["id"], "cancelled", mailbox=mailbox, actor="cli",
            reason=reason, code=code,
        )
        db.audit(
            conn, "cli", "message.dismissed", row["id"],
            {"reason": reason, "code": code, "from": row["state"]},
        )
        dismissed += 1
    conn.commit()
    print(f"dismissed {dismissed} message(s)")
    conn.close()
    return 0


def cmd_acknowledge(args) -> int:
    """Acknowledge ``user_review`` reports or mark ``user_answer`` answers read.

    Idempotent by design: acknowledging an already-done message succeeds
    without touching it, so a repeat invocation or a double panel click is
    harmless. No reply text is collected; this is not the needs_input path.
    """
    settings = _settings(args)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_db(conn, fast=True)
    mailbox = Mailbox(settings.mail_dir)
    acknowledged = 0
    for raw in args.ids:
        row = conn.execute(
            "SELECT id, state FROM messages WHERE id = ? OR id LIKE ?", (raw, raw + "%")
        ).fetchone()
        if row is None:
            print(f"message not found: {raw}", file=sys.stderr)
            continue
        if row["state"] == "done":
            print(f"{row['id']} already done")
            continue
        if row["state"] == "user_answer":
            inbox.set_state(
                conn, row["id"], "done", mailbox=mailbox, actor="cli", reason="answer read",
            )
            db.audit(
                conn, "cli", "message.answer_read", row["id"], {"from": "user_answer"},
            )
            acknowledged += 1
            print(f"marked answer read {row['id']} -> done")
            continue
        if row["state"] != "user_review":
            print(
                f"{row['id']} is {row['state']}; only user_review/user_answer can be acknowledged",
                file=sys.stderr,
            )
            continue
        inbox.set_state(
            conn, row["id"], "done", mailbox=mailbox, actor="cli", reason="reviewed",
        )
        db.audit(conn, "cli", "message.reviewed", row["id"], {"from": "user_review"})
        acknowledged += 1
        print(f"acknowledged {row['id']} -> done")
    conn.commit()
    print(f"acknowledged {acknowledged} message(s)")
    conn.close()
    return 0


def cmd_brief(args) -> int:
    try:
        text = briefs_store.get(args.key, max_bytes=args.max_bytes)
    except briefs_store.BriefError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        _json_out({"key": args.key, "bytes": len(text.encode("utf-8")), "text": text})
    else:
        sys.stdout.write(briefs_store.render(args.key, text, concise_mode=concise.enabled(args)))
    return 0


def cmd_claims(args) -> int:
    settings = _settings(args)
    conn = db.connect(settings.db_path)
    try:
        items = claims_store.recent(
            conn, live_only=not getattr(args, "all", False), limit=getattr(args, "limit", 100)
        )
    finally:
        conn.close()
    if getattr(args, "json", False):
        _json_out({"mode": claims_store.claim_mode(), "live_only": not getattr(args, "all", False), "claims": items})
        return 0
    print(f"mode={claims_store.claim_mode()} claims={len(items)}")
    for item in items:
        runs = ",".join(run["id"] for run in item["runs"]) or "-"
        target = item["target"] or {}
        ref = target.get("ref") or target.get("sha") or "-"
        print(
            f"{item['claim_id']} {item['fingerprint'][:12]} {item['state']:8} "
            f"{item['recipient']:12} {item['message_id']} target={ref} runs={runs}"
        )
    return 0


def cmd_schedules(args) -> int:
    settings, org, conn, _ = _open(args)
    projected = getattr(args, "location", None)
    name = projected or _location_name(settings)
    if projected:
        report = scheduler.plan(org, name)
        if args.json:
            _json_out(report)
        else:
            print(f"location: {name}  window: {_window_line(report)}")
            print(f"open now: {'yes' if report['open'] else 'no'}"
                  + (f"  next open: {mbt.mbt_stamp(report['next_open'])}" if report["next_open"] else ""))
            print(_table(
                [
                    [row["id"], row["agent"], row["location"] or "-", row["state"],
                     mbt.mbt_short(row["next_run"]) or "-"]
                    for row in report["schedules"]
                ],
                ["id", "agent", "site", "state", "next (MBT)"],
            ))
        conn.close()
        return 0
    scheduler.seed(conn, org, location=name)
    rows = conn.execute("SELECT * FROM schedules ORDER BY next_run").fetchall()
    states = {row["id"]: row["state"] for row in scheduler.plan(org, name)["schedules"]}
    if args.json:
        payload = []
        for row in rows:
            item = db.row_to_dict(row)
            item["state"] = states.get(row["id"], "scheduled" if row["enabled"] else "disabled")
            payload.append(item)
        _json_out(payload)
    else:
        table = []
        for row in rows:
            spec = db.loads(row["spec_json"], {}) or {}
            table.append(
                [
                    row["id"],
                    row["agent"],
                    spec.get("location") or "-",
                    states.get(row["id"], "-"),
                    mbt.mbt_short(row["next_run"]) or "-",
                    mbt.mbt_short(row["last_run"]) or "-",
                    "yes" if row["enabled"] else "no",
                ]
            )
        print(f"location: {name}")
        print(_table(table, ["id", "agent", "site", "state", "next (MBT)", "last (MBT)", "on"]))
    conn.close()
    return 0


def _window_line(report: dict) -> str:
    window = report["window"]
    if window.get("always_on"):
        return "always on"
    return (
        f"{window['days'][0]}-{window['days'][-1]} "
        f"{mbt.mbt_window(window['start'], window['end'], window.get('tz'))}"
        + ("" if not window.get("stay_awake") else " (stay_awake)")
    )


def cmd_agents(args) -> int:
    settings, org, conn, _ = _open(args)
    rows = []
    for agent in org.agents.values():
        path = agent.profile_file(settings.home)
        issue = profile_frontmatter_issue(path) if path.is_file() else "missing"
        rows.append(
            [
                agent.name,
                agent.role,
                "ok" if issue is None else f"BAD ({issue})",
                agent.agent_name,
                ",".join(agent.allow) or "-",
                ",".join(agent.deny) or "-",
            ]
        )
    if args.json:
        _json_out([db.row_to_dict(row) for row in conn.execute("SELECT * FROM agents ORDER BY name")])
    else:
        print(_table(rows, ["agent", "role", "profile", "agent id", "allow", "deny"]))
    conn.close()
    return 0


def cmd_snapshot(args) -> int:
    settings = _settings(args)
    command = args.snapshot_command
    try:
        if command == "send":
            settings.ensure_dirs()
            conn = db.connect(settings.db_path)
            try:
                db.init_db(conn, fast=True)
                result = snapshot_store.send(
                    conn,
                    settings,
                    args.file,
                    to=args.to,
                    agent=args.agent or settings.get("AGENTS_AGENT") or "ops",
                    name=args.name,
                    chunk_bytes=args.chunk_bytes,
                )
            finally:
                conn.close()
            if args.json:
                _json_out(result)
            else:
                print(
                    f"queued snapshot {result['snapshot_id']} -> {result['peer']} "
                    f"({result['filename']}, {result['size']} bytes, "
                    f"{result['chunks']} chunk(s), sha256 {result['sha256']})"
                )
            return 0
        if command == "status":
            rows = snapshot_store.status(settings, args.snapshot_id)
            if args.json:
                _json_out(rows[0] if args.snapshot_id else rows)
            elif not rows:
                print("no snapshots stored")
            else:
                table = []
                for row in rows:
                    table.append(
                        [
                            row["snapshot_id"],
                            row["state"],
                            f"{row['chunks_received']}/{row['chunks_total'] or '?'}",
                            row["filename"] or "-",
                            row["size"] if row["size"] is not None else "-",
                        ]
                    )
                print(_table(table, ["snapshot", "state", "chunks", "file", "bytes"]))
            return 0
        if command == "verify":
            result = snapshot_store.verify(settings, args.snapshot_id)
            if args.json:
                _json_out(result)
            else:
                state = "ok" if result["ok"] else "FAILED"
                print(
                    f"{state} {result['snapshot_id']}: "
                    f"{result['chunks_received']}/{result['chunks_total']} chunk(s), "
                    f"missing={result['missing']} mismatched={result['mismatched']}"
                )
            return 0 if result["ok"] else 1
        if command == "materialize":
            result = snapshot_store.materialize(
                settings, args.snapshot_id, args.out, force=args.force
            )
            if args.json:
                _json_out(result)
            else:
                print(
                    f"materialized {result['snapshot_id']} -> {result['path']} "
                    f"({result['size']} bytes, sha256 {result['sha256']})"
                )
            return 0
        if command == "prune":
            report = snapshot_store.prune(
                settings, days=args.days, dry_run=args.dry_run
            )
            if not args.dry_run:
                conn = db.connect(settings.db_path)
                try:
                    db.init_db(conn, fast=True)
                    with db.transaction(conn):
                        db.audit(conn, "cli", "snapshot.prune", None, report)
                finally:
                    conn.close()
            if args.json:
                _json_out(report)
            else:
                verb = "would remove" if args.dry_run else "removed"
                print(
                    f"{verb} {report['snapshots']} snapshot(s), "
                    f"{report['files']} file(s) ({report['bytes'] / 1024:.1f} KiB) "
                    f"older than {report['cutoff']}"
                )
            return 0
        raise ConfigError(f"unknown snapshot command: {command}")
    except (snapshot_store.SnapshotError, ConfigError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def cmd_attachment(args) -> int:
    settings = _settings(args)
    command = args.attachment_command
    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn, fast=True)
        if command == "list":
            rows = attachments_store.list_for(conn, args.message_id)
            if args.json:
                _json_out(rows)
            else:
                for row in rows:
                    detail = row["stored_path"] or f"rejected: {row['reason']}"
                    print(f"{row['status']}\t{row['filename']}\t{row['mime'] or '-'}\t{row['size']}\t{detail}")
            return 0
        rows = [row for row in attachments_store.list_for(conn, args.message_id)
                if row["status"] == "accepted" and row["stored_path"]]
        if not rows:
            print(f"no stored attachments for {args.message_id}", file=sys.stderr)
            return 1
        for row in rows:
            print(row["stored_path"])
        return 0
    finally:
        conn.close()


def _workspace_path(raw: str, home: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = home / path
    return path.resolve()


def cmd_workspace(args) -> int:
    settings = _settings(args)
    org = Org.load(settings.org_config_path)
    command = args.workspace_command
    if command == "list":
        resolved = runner.resolve_extra_dirs(settings, org)
        if args.json:
            _json_out(
                {
                    "configured": org.extra_dirs,
                    "resolved": [str(path) for path in resolved],
                }
            )
        else:
            rows = [
                [raw, "ok" if _workspace_path(raw, settings.home) in resolved else "missing"]
                for raw in org.extra_dirs
            ]
            if not rows:
                print("(none)")
            else:
                print(_table(rows, ["configured path", "status"]))
        return 0

    target = _workspace_path(args.path, settings.home)
    if command == "add" and not target.is_dir():
        # A requested location that does not exist yet is a grant for later, not
        # an error: create it so the next run can actually use it.
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"cannot create directory {target}: {exc}", file=sys.stderr)
            return 2
        print(f"created {target}")

    applied: dict[str, list[str]] = {}

    def mutate(data: dict) -> None:
        workspace = data.setdefault("workspace", {})
        dirs = [str(item) for item in (workspace.get("extra_dirs") or [])]
        applied["before"] = list(dirs)
        if command == "add":
            if str(target) not in dirs:
                dirs.append(str(target))
        elif command == "remove":
            dirs = [
                item
                for item in dirs
                if _workspace_path(item, settings.home) != target and item != args.path
            ]
        workspace["extra_dirs"] = dirs
        applied["dirs"] = dirs

    update_json_atomic(org.source, mutate)
    before = applied["before"]
    dirs = applied["dirs"]
    if dirs != before:
        # Audit trail: who widened or narrowed the sandbox, and for which request.
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        try:
            db.init_db(conn, fast=True)
            db.audit(
                conn,
                getattr(args, "agent", None) or settings.get("AGENTS_AGENT") or "main",
                "workspace.granted" if command == "add" else "workspace.revoked",
                str(target),
                {
                    "path": str(target),
                    "message_id": getattr(args, "message_id", None),
                    "extra_dirs": dirs,
                },
            )
            conn.commit()
        finally:
            conn.close()
    print(f"workspace dirs: {', '.join(dirs) or '(none)'}")
    return 0


def _doctor_project(settings, org, slug: str | None):
    """Run setup for one project or every project that configures it."""
    if slug:
        project = org.projects.get(slug)
        if project is None:
            raise ConfigError(f"unknown project {slug!r}")
        targets = [project]
    else:
        targets = [item for item in org.projects.values() if project_setup.commands_for(item)]
    results = []
    for project in targets:
        checkout = project.workdir(settings.home)
        commands = project_setup.commands_for(project)
        if checkout is None:
            results.append(
                project_setup.SetupResult(
                    project=project.slug,
                    checkout="",
                    commands=commands,
                    status="failed" if commands else "none",
                    error=f"project {project.slug!r} has no path configured" if commands else None,
                )
            )
            continue
        results.append(project_setup.run_setup(settings, project, checkout, force=True))
    return results


def cmd_project_doctor(args, settings, org) -> int:
    results = _doctor_project(settings, org, args.project)
    ok = all(result.status in ("none", "ran") for result in results)
    if args.json:
        _json_out({"ok": ok, "projects": [result.as_dict() for result in results]})
        return 0 if ok else 1
    if not results:
        print("no project has setup commands configured")
        return 0
    for result in results:
        if result.status == "none":
            print(f"{result.project}: no setup configured")
        elif result.failed:
            print(f"{result.project}: FAILED  {result.error}")
            for step in result.steps:
                print(f"  {step.status:<7} {step.command}  exit={step.exit_code}")
        else:
            print(
                f"{result.project}: ran {len(result.steps)} command(s)"
                f" in {result.duration_ms:g}ms  ({result.checkout})"
            )
    return 0 if ok else 1


def cmd_project_backfill(args) -> int:
    """Infer, apply or revert missing message-project tags (one transaction)."""
    if args.apply and args.revert_inferred:
        raise ConfigError("pass --apply or --revert-inferred, not both")
    if args.dry_run and (args.apply or args.revert_inferred):
        raise ConfigError("--dry-run is the default; drop it to write")
    limit = getattr(args, "limit", None)
    if limit is not None and limit < 1:
        raise ConfigError("--limit must be positive")
    settings, org, conn, _ = _open(args)
    try:
        report = attribution.run(
            conn,
            settings,
            org,
            apply=args.apply,
            revert=args.revert_inferred,
            limit=limit,
        )
    finally:
        conn.close()
    if args.json:
        _json_out(report.as_dict())
    else:
        print(attribution.format_report(report))
    return 0


def cmd_project_retag(args) -> int:
    """Re-tag named messages to one registered project (audited, revertable)."""
    if args.apply and args.revert:
        raise ConfigError("pass --apply or --revert, not both")
    settings, org, conn, _ = _open(args)
    try:
        if args.project not in org.projects:
            raise ConfigError(
                f"unknown project {args.project!r}; known: {', '.join(sorted(org.projects))}"
            )
        report = attribution.retag(
            conn,
            settings,
            project=args.project,
            message_ids=args.message_ids,
            apply=args.apply,
            revert=args.revert,
            reason=getattr(args, "reason", "") or "",
        )
    finally:
        conn.close()
    if args.json:
        _json_out(report.as_dict())
    else:
        print(attribution.format_retag(report))
    return 0


def cmd_project(args) -> int:
    settings = _settings(args)
    org = Org.load(settings.org_config_path)
    if args.project_command == "doctor":
        return cmd_project_doctor(args, settings, org)
    if args.project_command == "backfill":
        return cmd_project_backfill(args)
    if args.project_command == "retag":
        return cmd_project_retag(args)
    if args.project_command != "new":
        raise ConfigError(f"unknown project command: {args.project_command}")
    plan = project_store.build_plan(
        settings,
        org,
        slug=args.slug,
        template=args.template,
        private=not args.public,
        purpose=args.purpose,
        owner=args.owner,
        projects_dir=Path(args.projects_dir) if args.projects_dir else None,
    )
    if not args.apply:
        if args.json:
            _json_out({"apply": False, **plan.as_dict()})
        else:
            print(project_store.format_plan(plan, apply=False))
        return 0

    if plan.changes and not project_store.gh_available():
        raise ConfigError("gh is not installed; cannot create the GitHub repository")
    executed = project_store.apply_plan(settings, org, plan)
    if args.json:
        _json_out(
            {
                "apply": True,
                "slug": plan.slug,
                "repo": plan.repo,
                "path": str(plan.path),
                "executed": [step.as_dict() for step in executed],
                "verification": plan.verification,
            }
        )
        return 0
    if not executed:
        print(f"project {plan.slug} is already bootstrapped; nothing to do")
    else:
        for step in executed:
            print(f"  {step.status:<7} {step.name:<11} {step.detail}")
    print("\nverify:")
    for command in plan.verification:
        print(f"  {command}")
    return 0


def cmd_tick(args) -> int:
    settings, org, conn, _ = _open(args)
    conn.close()
    supervisor = Supervisor(settings, org)
    try:
        with supervisor.lock() as acquired:
            if not acquired:
                print("another supervisor is running", file=sys.stderr)
                return 3
            summary = supervisor.run_once()
    finally:
        supervisor.close()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


BAD_CHECKS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
GOOD_CHECKS = {"SUCCESS", "NEUTRAL", "SKIPPED"}

# `agentsctl ci wait` exit codes: the triage tick reads these, not stdout.
CI_EXIT = {"success": 0, "failure": 1, "timeout": 2, "unavailable": 3, "no-checks": 1, "pending": 2, "bad-commit": 1}

PR_FIELDS = (
    "number,title,author,isDraft,mergeable,reviewDecision,statusCheckRollup,"
    "url,headRefName,headRefOid,baseRefName,createdAt,updatedAt,body,reviews"
)
# statusCheckRollup needs checks:read/statuses:read; tokens without those scopes
# 403 on the whole query, so retry without it and read Actions runs instead.
PR_FIELDS_NO_ROLLUP = (
    "number,title,author,isDraft,mergeable,reviewDecision,"
    "url,headRefName,baseRefName,createdAt,updatedAt,headRefOid,body,reviews"
)
ROLLUP_DENIED = "statusCheckRollup"

# Which test classes cover which source paths. Keep in sync with the test
# modules; a path with no entry forces a full run.
TEST_MAP = (
    ("system/agentsctl/inbox.py", ("InboxTests",)),
    ("system/agentsctl/scheduler.py", ("SchedulerTests",)),
    ("system/agentsctl/models.py", ("EnvelopeTests", "ResultTests")),
    ("system/agentsctl/memory.py", ("MemoryTests",)),
    ("system/agentsctl/retention.py", ("RetentionTests",)),
    ("system/agentsctl/gc.py", ("GcTests", "RetentionSafetyTests")),
    ("system/agentsctl/backup.py", ("BackupTests",)),
    ("system/agentsctl/notifier.py", ("NotifierTests",)),
    ("system/agentsctl/metrics.py", ("MetricsTests", "CostTests")),
    ("system/agentsctl/outbox.py", ("OutboxTests",)),
    ("system/agentsctl/snapshot.py", ("SnapshotTransferTests",)),
    ("system/agentsctl/email_intake.py", ("EmailIntakeTests", "SubjectHygieneTests")),
    ("system/agentsctl/subject.py", ("SubjectHygieneTests",)),
    ("system/agentsctl/email_info.py", ("EmailIntakeTests",)),
    ("system/agentsctl/worktree.py", ("WorktreeTests",)),
    ("system/agentsctl/acp_pool.py", ("AcpPoolTests",)),
    ("system/agentsctl/acp.py", ("AcpPoolTests",)),
    ("system/agentsctl/steering.py", ("SteeringTests",)),
    ("system/agentsctl/project.py", ("ProjectNewTests",)),
    ("system/agentsctl/restart.py", ("RestartTests",)),
    ("system/agentsctl/update.py", ("UpdateTests",)),
    ("system/agentsctl/runner.py", ("RunLimitTests", "RunFinishTests", "HandoffTests", "SubjectHygieneTests")),
    ("system/agentsctl/supervisor.py", ("RunFinishTests", "SchedulerTests", "RestartTests")),
    ("system/agentsctl/cli.py", ("CommandTests", "PrStatusChecksTests", "PrStatusProjectSlugTests", "PrTriageFlagTests", "MergeGuardTests", "CiWaitTests", "WebUiFollowTests", "UpdateTests", "SelfImprovementBacklogTests", "PrOverlapVerbTests")),
    ("system/agentsctl/backlog.py", ("SelfImprovementBacklogTests",)),
    ("system/agentsctl/overlap.py", ("PrIntentOverlapTests", "PrOverlapVerbTests")),
    ("system/agentsctl/web.py", ("WebUiFollowTests",)),
    ("system/agentsctl/tui.py", ("LayoutPersistenceTests", "RenderTests", "LayoutKeyTests", "CursesAdapterTests", "HarnessTests")),
    (
        "system/agentsctl/tui_data.py",
        (
            "NormalizeQueueTests",
            "NormalizeAgentsTests",
            "NormalizeRunsTests",
            "NormalizeStatusTests",
            "NormalizeMetricsHealthTests",
            "NormalizeBacklogTests",
            "DecodeResultTests",
            "CollectorTests",
            "TransportTests",
            "ReadOnlyGuardTests",
        ),
    ),
    ("system/tests/test_core.py", ("CommandTests", "PrStatusChecksTests", "PrStatusProjectSlugTests", "WebUiFollowTests")),
)
# Mapping a source path to its test module; all other TEST_MAP classes live in
# system/tests/test_core.py.
TEST_MODULES = {
    "system/agentsctl/tui.py": "system.tests.test_tui",
    "system/agentsctl/tui_data.py": "system.tests.test_tui_data",
    "system/agentsctl/snapshot.py": "system.tests.test_snapshot_transfer",
}
FULL_TEST_COMMAND = "python3 -m unittest discover -s system/tests -v"
SCOPED_TEST_COMMAND = "python3 -m unittest {classes}"


def _gh_json(args: list[str]):
    completed = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"gh exited with {completed.returncode}")
    try:
        data = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh returned invalid JSON: {exc}") from exc
    return data if isinstance(data, list) else [data]


def _gh_json_optional(args: list[str]):
    """Like _gh_json but returns None when gh cannot answer (auth, offline, timeout)."""
    try:
        return _gh_json(args)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None


def _gh_pr_merge_state(number: int, cwd: Path) -> dict | None:
    """PR state plus merge commit from ``gh pr view``, or None when unreadable.

    Like :func:`_gh_pr_state`, offline, an unauthenticated gh, a missing binary
    and an unknown PR number all collapse to None so ``report sprint`` can
    report ``pr_state="unknown"`` instead of failing the whole rollup.
    """
    try:
        completed = subprocess.run(
            ["gh", "pr", "view", str(number), "--json", "state,mergeCommit"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(cwd),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        data = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    state = str(data.get("state") or "").strip()
    if not state:
        return None
    merge = data.get("mergeCommit")
    sha = merge.get("oid") if isinstance(merge, dict) else None
    return {"state": state, "merge_sha": sha or None}


def _gh_pr_state(number: int, cwd: Path) -> str | None:
    """The PR state from ``gh pr view``, or None when it cannot be read.

    Offline, an unauthenticated gh, a missing binary and an unknown PR number
    all collapse to None: backlog doctor reports those as unchecked.
    """
    try:
        completed = subprocess.run(
            ["gh", "pr", "view", str(number), "--json", "state", "-q", ".state"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(cwd),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    state = (completed.stdout or "").strip().upper()
    return state or None


SHA_CHARS = set("0123456789abcdef")


def full_sha(value) -> str | None:
    """Return a normalized 40-char commit SHA, or None for anything else.

    A truncated or typo'd SHA must never be used to look up runs: ``gh run
    list --commit`` answers "no runs" for both "this commit has no CI" and
    "this string is not a commit", and the two answers demand opposite
    reactions. Callers treat None as unreadable, which require_ci blocks on.
    """
    text = str(value or "").strip().lower()
    if len(text) != 40 or not set(text) <= SHA_CHARS:
        return None
    return text


def runs_rollup(repo: str, branch: str, head_sha: str):
    """Build a statusCheckRollup-shaped list from Actions runs on the head SHA."""
    sha = full_sha(head_sha)
    if sha is None:
        # Without an exact head SHA every run on the branch would count,
        # including a stale green one from an earlier push. Fail closed.
        return None
    runs = _gh_json_optional(
        ["run", "list", "-R", repo, "--branch", branch, "--limit", "20", "--json", "conclusion,status,headSha,name"]
    )
    if runs is None:
        return None
    rollup = []
    for run in runs:
        if str(run.get("headSha") or "").lower() != sha:
            continue
        status = str(run.get("status") or "").upper()
        conclusion = str(run.get("conclusion") or "").upper()
        if status and status != "COMPLETED":
            rollup.append({"name": run.get("name") or "", "status": status, "conclusion": ""})
        else:
            rollup.append({"name": run.get("name") or "", "status": status, "conclusion": conclusion})
    return rollup


def fetch_prs(repo: str, args) -> tuple[list[dict], str]:
    """List PRs with a checks rollup, degrading gracefully without checks:read."""
    gh_args = ["pr", "list", "-R", repo, "--json", PR_FIELDS, "--limit", str(args.limit), "--state", args.state]
    if args.base:
        gh_args += ["--base", args.base]
    if args.search:
        gh_args += ["--search", args.search]
    try:
        return _gh_json(gh_args), "rollup"
    except RuntimeError as exc:
        if ROLLUP_DENIED not in str(exc):
            raise
    gh_args = ["pr", "list", "-R", repo, "--json", PR_FIELDS_NO_ROLLUP, "--limit", str(args.limit), "--state", args.state]
    if args.base:
        gh_args += ["--base", args.base]
    if args.search:
        gh_args += ["--search", args.search]
    prs = _gh_json(gh_args)
    source = "runs"
    for pr in prs:
        rollup = runs_rollup(repo, pr.get("headRefName") or "", pr.get("headRefOid") or "")
        if rollup is None:
            source = "unavailable"
            rollup = []
        pr["statusCheckRollup"] = rollup
    return prs, source


def fetch_pr_paths(repo: str, number) -> set:
    """Changed paths for one PR; empty when unreadable (overlap is advisory)."""
    if not number:
        return set()
    data = _gh_json_optional(["pr", "view", str(number), "-R", repo, "--json", "files"])
    files = data[0].get("files") if data else []
    return overlap.changed_paths(files)


OVERLAP_FIELDS = "number,title,url,headRefName,state"


def _overlap_entry(pr: dict, paths=None) -> dict:
    """Fingerprint one PR for the advisory overlap verb."""
    return {
        "number": pr.get("number"),
        "title": pr.get("title") or "",
        "url": pr.get("url") or "",
        "branch": pr.get("headRefName") or "",
        "state": pr.get("state") or "",
        "paths": set(paths) if paths is not None else overlap.changed_paths(pr.get("files")),
    }


def overlap_entries(repo: str, numbers: list[int], limit: int = 50) -> tuple[list[dict], list[int]]:
    """PR fingerprints for explicit numbers, or all open ``agent/*`` PRs.

    Returns ``(entries, skipped)``; a number gh cannot read is skipped because
    the report is advisory.
    """
    if numbers:
        entries = []
        skipped = []
        for number in numbers:
            data = _gh_json_optional(
                ["pr", "view", str(number), "-R", repo, "--json", f"{OVERLAP_FIELDS},files"]
            )
            if not data:
                skipped.append(number)
                continue
            entries.append(_overlap_entry(data[0]))
        return entries, skipped
    prs = _gh_json(
        ["pr", "list", "-R", repo, "--state", "open", "--limit", str(limit), "--json", OVERLAP_FIELDS]
    )
    return (
        [
            _overlap_entry(pr, fetch_pr_paths(repo, pr.get("number")))
            for pr in prs
            if str(pr.get("headRefName") or "").startswith("agent/")
        ],
        [],
    )


def rollup_state(rollup) -> str:
    if not rollup:
        return "none"
    states = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        state = str(item.get("conclusion") or item.get("state") or item.get("status") or "").upper()
        if state:
            states.append(state)
    if not states:
        # Unparseable rollup entries are not evidence of a green build.
        return "none"
    if any(state in BAD_CHECKS for state in states):
        return "failure"
    if any(state not in GOOD_CHECKS and state not in BAD_CHECKS for state in states):
        return "pending"
    return "success"


def ci_wait(repo: str, number: int, timeout: float, interval: float = 15.0, *,
            sleep=time.sleep, clock=time.monotonic) -> dict:
    """Poll a PR's Actions runs until they settle, time out, or are unreadable."""
    pr = _gh_json(["pr", "view", str(number), "-R", repo, "--json", "number,state,headRefOid,headRefName,url"])
    head = pr[0] if pr else {}
    head_sha = head.get("headRefOid") or ""
    branch = head.get("headRefName") or ""
    result = {
        "repo": repo,
        "number": head.get("number") or number,
        "url": head.get("url") or "",
        "head_sha": head_sha,
        "branch": branch,
        "timeout": timeout,
        "attempts": 0,
    }
    deadline = clock() + max(0.0, timeout)
    while True:
        result["attempts"] += 1
        try:
            rollup = runs_rollup(repo, branch, head_sha)
        except RuntimeError:
            rollup = None
        if rollup is None:
            result["state"] = "unavailable"
            result["detail"] = "cannot read Actions runs (gh egress blocked or token scope)"
            return result
        checks = rollup_state(rollup)
        if checks == "success":
            result.update(state="success", checks=rollup)
            return result
        if checks == "failure":
            result.update(state="failure", checks=rollup)
            return result
        if clock() >= deadline:
            # An empty rollup is a different answer from "still running": the
            # workflow may never trigger for this head SHA.
            result.update(state="timeout" if checks == "pending" else "no-checks", checks=rollup)
            return result
        sleep(max(1.0, interval))


def verify_commit(repo: str, commit: str) -> dict:
    """Fail-closed check that an exact commit has a completed green CI run.

    This is the post-merge counterpart to ``ci wait``: a merged commit reaches
    main with no pull_request event, so only its push run proves the tree was
    tested. A malformed SHA is reported as such instead of "no runs".
    """
    result = {"repo": repo, "commit": str(commit or ""), "runs": []}
    sha = full_sha(commit)
    if sha is None:
        result.update(state="bad-commit", detail="not a 40-character commit SHA")
        return result
    result["commit"] = sha
    runs = _gh_json_optional(
        ["run", "list", "-R", repo, "--commit", sha, "--limit", "20", "--json", "conclusion,status,name,event,headBranch"]
    )
    if runs is None:
        result.update(state="unavailable", detail="cannot read Actions runs (gh egress blocked or token scope)")
        return result
    for run in runs:
        result["runs"].append(
            {
                "name": run.get("name") or "",
                "event": run.get("event") or "",
                "branch": run.get("headBranch") or "",
                "status": str(run.get("status") or "").upper(),
                "conclusion": str(run.get("conclusion") or "").upper(),
            }
        )
    checks = rollup_state(result["runs"])
    result["state"] = {"success": "success", "failure": "failure", "pending": "pending"}.get(checks, "no-checks")
    if result["state"] == "no-checks":
        result["detail"] = "no workflow run exists for this commit"
    return result


def cmd_deploy(args) -> int:
    settings = _settings(args)
    command = getattr(args, "deploy_command", "check")
    config_error = None
    try:
        org = Org.load(settings.org_config_path)
    except ConfigError as exc:
        org = None
        config_error = str(exc)

    if command == "status":
        report = deploy_mod.status(settings, org)
    elif command == "release":
        report = deploy_mod.create_release(settings, getattr(args, "ref", "HEAD"))
    elif command == "apply":
        report = deploy_mod.apply(
            settings,
            getattr(args, "ref", "origin/main"),
            timeout=getattr(args, "timeout", deploy_mod.GATE_TIMEOUT_S),
            rollback_on_failure=not getattr(args, "no_rollback", False),
        )
    elif command == "gate":
        report = deploy_mod.gate(
            settings,
            timeout=getattr(args, "timeout", deploy_mod.GATE_TIMEOUT_S),
            rollback_on_failure=not getattr(args, "no_rollback", False),
        )
    elif command == "list":
        report = {
            "ok": True,
            "releases": deploy_mod.list_releases(settings),
            "active": deploy_mod.active_release(settings),
            "previous": deploy_mod.load_state(settings).get("previous"),
            "stage2_ready": deploy_mod.stage2_ready(settings),
        }
    elif command == "activate":
        report = deploy_mod.activate(settings, args.sha)
    elif command == "rollback":
        report = deploy_mod.rollback(settings, getattr(args, "sha", None))
    elif command == "gc":
        report = deploy_mod.gc(settings, getattr(args, "keep", deploy_mod.DEFAULT_KEEP))
    else:
        report = deploy_mod.check(settings, org)
        bind = report["bind"]
        if config_error is not None:
            report["ok"] = False
            report["error"] = config_error
        if command == "render" and config_error is None:
            path, changed = deploy_mod.write_rendered_unit(settings, org)
            report["rendered"] = {"path": str(path), "changed": changed}

    if getattr(args, "json", False):
        _json_out(report)
        return 0 if report.get("ok") else 1

    if command == "status":
        unit = report["unit"]
        checkout = report["checkout"]
        current = report["current"]
        print(f"unit:       {unit['path'] or '(not found)'}")
        print(f"ExecStart:  {unit['ExecStart'] or '(none)'}")
        print(f"build:      checkout {report['build']}")
        branch = checkout.get("branch") or "?"
        head = (checkout.get("head") or "?")[:12]
        origin = (checkout.get("origin") or "?")[:12]
        ahead, behind = checkout.get("ahead"), checkout.get("behind")
        print(f"checkout:   {branch} {head} (origin {origin}, ahead {ahead}, behind {behind}, "
              f"dirty {checkout.get('dirty')})")
        print(f"supervisor: pid {report['supervisor']['pid']} "
              f"({'running' if report['supervisor']['running'] else 'not running'})")
        print(f"current:    {'-> ' + str(current['target']) if current['target'] else '(none)'}"
              f"  stage2 {'ready' if current['stage2_ready'] else 'not installed'}")
        released = report.get("release") or {}
        print(f"released:   activated {str(released.get('activated') or '(none)')[:12]}"
              f"  running {str(released.get('running') or released.get('running_build') or '(unknown)')[:12]}"
              f"  checkout {str(released.get('checkout') or '?')[:12]}")
        drift_reasons = [reason for reason in released.get("reasons") or []
                         if not reason.startswith("stage2-not-installed")]
        print(f"release drift: {'DRIFT: ' + '; '.join(drift_reasons) if drift_reasons else 'none'}"
              f"{'  (stage2 not installed)' if released.get('reasons') and not released.get('activated') else ''}")
        print(f"releases:   {report['releases']['count']} retained")
        pending = report["restart_pending"]
        print(f"restart:    {'pending: ' + pending['reason'] if pending else 'none queued'}")
        tick = report["last_update_tick"]
        print(f"last tick:  {tick['last_line'] or '(no update.log)'}")
        gate = report.get("pending_gate")
        if gate:
            print(f"gate:       pending {gate['release'][:12]} "
                  f"(previous {str(gate.get('previous'))[:12]}, deadline {gate.get('deadline')})")
        else:
            print("gate:       none pending")
        applied = report.get("apply")
        if applied:
            verdict = "passed" if applied.get("passed") else "NOT passed"
            print(f"apply:      {applied.get('status')} ({verdict}) "
                  f"release {str(applied.get('release'))[:12]}")
            if applied.get("status") in {"deferred", "deferred-expired"}:
                print(f"            {applied.get('defer_reason') or 'deferred'}; "
                      f"defer expires {mbt.mbt_stamp(applied.get('defer_expires_at')) or '?'}")
                print("            resume with ./agentsctl deploy gate")
        blocked = report.get("blocked")
        if blocked:
            print(f"blocked:    {blocked[:12]} (health gate failed and was rolled back)")
        print(f"drop-ins:   {'none' if not report['drift']['dropins'] else str(len(report['drift']['dropins'])) + ' untracked (drift)'}")
        return 0 if report.get("ok") else 1
    if command == "list":
        print(f"stage2: {'ready' if report['stage2_ready'] else 'not installed'}")
        print(f"active: {report['active'] or '(none)'}  previous: {report['previous'] or '(none)'}")
        if not report["releases"]:
            print("releases: none (run ./agentsctl deploy release)")
        for item in report["releases"]:
            print(f"  {item['name'][:12]}  {mbt.mbt_stamp(item.get('created_at')) or '?'}  {item['status']}")
        return 0
    if command in {"release", "activate", "rollback", "gc", "apply", "gate"}:
        if report.get("ok"):
            print(f"deploy {command}: ok")
            for key in ("release", "sha", "path", "previous", "note", "removed",
                        "health_gate", "passed", "status"):
                if key in report:
                    print(f"  {key}: {report[key]}")
        else:
            print(f"deploy {command}: refused")
            print(f"  {report.get('error')}")
        for check in report.get("checks", []):
            print(f"  {check['name']}: {'ok' if check['ok'] else 'FAIL'} ({check['detail'][:200]})")
        return 0 if report.get("ok") else 1

    bind = report["bind"]
    if config_error is not None:
        print(f"config:     {config_error}")
    print(f"panel bind: {bind['host']}:{bind['port']}" + ("" if bind["loopback"] else "  (beyond loopback)"))
    print(f"unit dirs:  {', '.join(report['unit_dirs'])}")
    if report["dropins"]:
        print(f"drop-ins:   {len(report['dropins'])} untracked (drift)")
        for item in report["dropins"]:
            print(f"  {deploy_mod.describe_dropin(item)}")
    else:
        print("drop-ins:   none")
    if "rendered" in report:
        state = "written" if report["rendered"]["changed"] else "unchanged"
        print(f"rendered:   {report['rendered']['path']} ({state})")
    return 0 if report["ok"] else 1


def cmd_ci(args) -> int:
    _, org, conn, _ = _open(args)
    try:
        project = org.project(args.project) if args.project else None
        if args.project and project is None:
            raise ConfigError(
                f"unknown project {args.project!r}; known: {', '.join(sorted(org.projects)) or '(none)'}"
            )
        repo = args.repo or (project.repo if project else None)
        if not repo:
            raise ConfigError("provide --repo or configure repo for the project")
    finally:
        conn.close()
    if getattr(args, "ci_command", "wait") == "verify":
        result = verify_commit(repo, args.commit)
        code = CI_EXIT.get(result["state"], 3)
        result["exit"] = code
        if args.json:
            _json_out(result)
        else:
            label = result["state"] + f" ({len(result['runs'])} run(s))"
            print(f"{result['commit']} {label}")
            if result.get("detail"):
                print(f"  {result['detail']}")
        return code
    result = ci_wait(repo, args.number, args.timeout, args.interval)
    code = CI_EXIT.get(result["state"], 3)
    result["exit"] = code
    if args.json:
        _json_out(result)
    else:
        names = ", ".join(sorted({item.get("name") or "" for item in result.get("checks") or []}))
        label = f"{result['state']}" + (f" ({names})" if names else "")
        print(f"#{result['number']} {label} after {result['attempts']} poll(s)")
        if result.get("detail"):
            print(f"  {result['detail']}")
    return code


def cmd_eval(args) -> int:
    try:
        report = eval_suite.run_suite(
            args.suite, seed=args.seed, trials=args.trials
        )
    except eval_suite.EvalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        _json_out(report)
    else:
        rows = [
            [
                role,
                str(stats["tasks"]),
                f"{stats['successes']}/{stats['trials']}",
                _pct(stats["pass^1"]),
                _pct(stats["pass^4"]),
            ]
            for role, stats in report["by_role"].items()
        ]
        print(_table(rows, ["role", "tasks", "trials", "pass^1", "pass^4"]))
        print(
            f"\nsuite {report['suite']} seed {report['seed']} trials {report['trials']}:"
            f" pass^1={_pct(report['pass^1'])} pass^4={_pct(report['pass^4'])}"
        )
    return 0 if report["ok"] or args.allow_failures else 1


def _pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def cmd_test(args) -> int:
    _, org, conn, mailbox = _open(args)
    try:
        if args.to not in org.agents:
            raise ConfigError(f"unknown agent {args.to!r}; known: {', '.join(sorted(org.agents))}")
        parent = conn.execute(
            "SELECT * FROM messages WHERE id = ? OR id LIKE ?", (args.parent, args.parent + "%")
        ).fetchone()
        if parent is None:
            print(f"message not found: {args.parent}", file=sys.stderr)
            return 1
        refs = {
            "branch": args.branch,
            "pr": args.pr,
            "commands": args.commands,
            "acceptance": args.acceptance,
        }
        refs = {key: value for key, value in refs.items() if value not in (None, "", [])}
        try:
            child = inbox.queue_test_request(
                conn,
                parent_id=parent["id"],
                to=args.to,
                sender=parent["recipient"],
                subject=args.subject or f"run tests for {parent['id']}",
                body=args.body or "Run the suite for the parked parent and report the outcome.",
                refs=refs,
                mailbox=mailbox,
                agents=list(org.agents),
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        payload = {"parent": parent["id"], "child": child, "to": args.to, "lane": "test"}
        if args.json:
            _json_out(payload)
        else:
            print(f"parked {parent['id']} as waiting; test child {child} -> {args.to}")
        return 0
    finally:
        conn.close()


TEST_COMMAND_RE = re.compile(
    r"(?im)^\s*(?:[-*+]\s+)?(?:[`>]\s*)*(?:\$\s*)?(?:.*\b(?:python3?\s+-m\s+unittest|"
    r"unittest\s+discover|pytest|"
    r"npm\s+(?:run\s+)?test|go\s+test|cargo\s+test|node\s+--test|make\s+test|"
    r"(?:ba|z|k)?sh\s+-n|shellcheck|bats|(?:ba)?sh\s+\S+\.sh)\b"
    # A repo script run directly (``./tools/verify.sh --fast``; delve's suite
    # entry point) is evidence with or without an explicit interpreter. The
    # prefix tolerates a pasted code span or list bullet; the lookahead tolerates
    # the closing backtick.
    r"|(?:[^\n;&|]*(?:&&|\|\||[;|])\s*)?(?:[A-Za-z_]\w*=\S*\s+)*"
    r"(?:\.{1,2}/|/)?(?:[\w.@+-]+/)+[\w.@+-]+\.sh(?=\s|$|[`]))"
)
TEST_RESULT_RE = re.compile(
    r"(?im)\b(?:ran\s+\d+\s+tests?|tests?\s+passed|all\s+tests\s+pass|\d+\s+passed|"
    r"pass(?:ed)?|ok|exit\s+(?:code\s+)?0|rc\s*=?\s*0|no\s+issues?)\b"
)


def local_test_evidence(body) -> bool:
    """True when the PR body pastes a local test command and its result line."""
    if not isinstance(body, str) or not body.strip():
        return False
    return bool(TEST_COMMAND_RE.search(body) and TEST_RESULT_RE.search(body))


# Readiness defaults for a registered project whose registry entry has no
# ``merge_policy`` block: CI advisory, no review requirement (the single-account
# repo cannot approve its own PR, so ``require_review`` would block every merge),
# no lead approval. Draft, mergeability, a changes-requested verdict and a
# head-mismatched approval still block. Single-sourced so an empty block cannot
# mean something different per call site.
DEFAULT_MERGE_POLICY = {
    "require_ci": False,
    "require_review": False,
    "require_lead_approval": False,
}


# Review verdict parsing lives in review_verdict.py so pr status and the S6
# dispatch claim guard read the same governing verdict.
def evaluate_pr(pr: dict, policy: dict) -> tuple[bool, list[str]]:
    """Policy readiness for normal work.

    CI gating is per project: with ``require_ci`` true the head SHA's checks must be
    green, and a failing, pending or absent run blocks the merge. With it false
    Actions stays advisory and the local test evidence in the PR body is the gate,
    so a missing or failing run never looks like a conflict or an unready PR.

    ``require_review`` blocks on an empty verdict (``review none``), never on a
    missing APPROVAL: a single-account repo cannot approve its own PR. Keep it
    paired with ``require_lead_approval: false``.

    A verdict that names a sha is head-bound: an approval for an older head does
    not make the current head ready, because commits pushed after the review are
    unreviewed (a sha-less verdict stays unbound, as before). A head-mismatched
    verdict is void, so it cannot override a verdict given for the current head;
    latest-verdict-wins applies among head-matching reviews only.
    """
    reasons: list[str] = []
    if pr.get("isDraft"):
        reasons.append("draft")
    mergeable = str(pr.get("mergeable") or "").upper()
    if mergeable and mergeable != "MERGEABLE":
        reasons.append(f"mergeable={mergeable.lower()}")
    if policy.get("require_ci", False):
        checks = rollup_state(pr.get("statusCheckRollup"))
        if checks == "failure":
            reasons.append("ci failure")
        elif checks == "pending":
            reasons.append("ci pending")
        elif checks != "success":
            reasons.append("no ci checks")
    elif not local_test_evidence(pr.get("body")):
        reasons.append("no local test evidence")
    verdict, verdict_sha = review_verdict_detail(pr)
    if verdict == "CHANGES_REQUESTED":
        reasons.append("changes requested")
    if verdict == "APPROVED":
        head_state = verdict_head_state(pr)
        if head_state == "older":
            reasons.append(f"approval is for an older head {verdict_sha}")
        elif head_state == "unknown":
            reasons.append(f"approval is for head {verdict_sha} but the PR head is unknown")
    if policy.get("require_review", False) and verdict == "NONE":
        # A single-account repo cannot produce an APPROVED review of its own
        # PR, so the gate requires *a* verdict, never a positive one (P2).
        reasons.append("review none")
    if policy.get("require_lead_approval", False) and verdict != "APPROVED":
        reasons.append(f"review {verdict.lower() if verdict != 'NONE' else 'none'}")
    return (not reasons), reasons


def pr_test_plan(pr: dict) -> dict:
    """Map a PR's changed files to the test classes that cover them.

    Contributors run only the classes their change touches; the full suite is
    reserved for the lead's pre-merge gate. Unmapped files fall back to the
    full suite so a change can never silently skip its tests.
    """
    files = []
    for entry in pr.get("files") or []:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if path:
            files.append(str(path))
    classes: list[str] = []
    selectors: list[str] = []
    unmapped: list[str] = []
    for path in files:
        matched = [
            (TEST_MODULES.get(prefix, "system.tests.test_core"), cls)
            for prefix, names in TEST_MAP
            if path.startswith(prefix)
            for cls in names
        ]
        if not matched:
            unmapped.append(path)
            continue
        for module, cls in matched:
            if cls not in classes:
                classes.append(cls)
            selector = f"{module}.{cls}"
            if selector not in selectors:
                selectors.append(selector)
    if unmapped or not files:
        return {
            "files": files,
            "classes": [],
            "unmapped": unmapped,
            "scope": "full",
            "command": FULL_TEST_COMMAND,
            "reason": "no changed files" if not files else "unmapped files: " + ", ".join(unmapped),
        }
    return {
        "files": files,
        "classes": classes,
        "unmapped": [],
        "scope": "scoped",
        "command": SCOPED_TEST_COMMAND.format(classes=" ".join(selectors)),
        "reason": "changed files map to " + ", ".join(classes),
    }


# A has-work guard must see every open PR: a limit of 1 once hid a ready PR
# behind another open one in the same repo. 100 is gh's maximum page for one call.
OPEN_PR_SCAN_LIMIT = 100


def _open_prs(repo: str, limit: int = OPEN_PR_SCAN_LIMIT) -> list[dict]:
    """Every open PR for ``repo`` in one cheap gh call, capped at one page."""
    return _gh_json(
        ["pr", "list", "-R", repo, "--state", "open", "--json", "number,title,url", "--limit", str(limit)]
    )


# ``state`` is read too, so a merged or closed PR cannot pass the guard on a
# stale-but-ready payload.
GUARD_MERGE_FIELDS = PR_FIELDS + ",state,files,changedFiles"
# Same checks:read degradation as fetch_prs: a token without those scopes 403s
# on the whole query, so retry without the rollup and read Actions runs instead.
GUARD_MERGE_FIELDS_NO_ROLLUP = PR_FIELDS_NO_ROLLUP + ",state,files,changedFiles"

#: W6's recorded-exception key. ``resources`` writes it, but it grants nothing by
#: default: a value that names this PR at this head lets an over-cap process merge
#: through only while the retired gate is re-enabled with
#: ``AGENTSCTL_ORG_TOOLING_CAP_GATE=1``. With the gate off (the default since the
#: 2026-12-05 retirement) the key is inert and no merge needs it.
CAP_EXCEPTION_KEY = "staffing.org-tooling-cap-exception"
CAP_EXCEPTION_CHARS = 6000
#: Shortest head prefix accepted in an exception value (GitHub's own abbreviation).
CAP_EXCEPTION_HEAD_CHARS = 7
#: Machine-readable refusal block: a line whose first word (after an optional
#: list marker) is ``REFUSED``. It is a hard deny for the PR it names and no
#: later grant line in the same value or key lifts it (#1097/#1099: a refusal
#: was followed by an over-cap merge because only grant text was read).
CAP_REFUSED_MARKER = "REFUSED"
_REFUSED_LINE_RE = re.compile(r"^\s*(?:[-*+>]\s+)?REFUSED\b(.*)$", re.IGNORECASE)
#: One facts line for the exception key, so every appended entry is read rather
#: than only the row ``memory_store.page`` happens to return.
_CAP_FACT_LINE_RE = re.compile(
    # The key must be exact. `[—-]` also matches the ASCII hyphen of a longer
    # key, so on 2026-12-05 `...-exception-retro-r6-17-...` was read as a grant
    # and allowed #1145 over the W6 cap. `(?![-\w])` makes a prefix key fail
    # rather than become the separator plus the start of the value.
    r"^\s*-\s*\[[^\]]*\]\s*"
    + re.escape(CAP_EXCEPTION_KEY)
    + r"(?![-\w])\s*[—-]\s*(?P<value>.+)$"
)

#: Per-run pre-merge attribution record written by ``guard merge``.
MERGE_INTENT_FILENAME = "merge-intent.jsonl"

#: Commit-status context that the 2026-12-02 human decision (msg_179618524576850d2bb,
#: option B) makes required on the org repo's ``main``. Only a passing
#: ``agentsctl guard merge`` posts it: ``success`` on an allow, ``failure`` on a
#: refusal. Absence is the fail-closed case — a caller that skips the guard posts
#: nothing and GitHub holds the merge at "Expected — Waiting for status to be
#: reported". Nothing else in the org posts this context.
GUARD_STATUS_CONTEXT = "guard/org-tooling-cap"
#: GitHub truncates a commit-status description at 140 characters.
GUARD_STATUS_DESC_MAX = 140


def _guard_merge_rows(repo: str, number: int) -> tuple[list[dict], str]:
    """Return the PR payload plus whether it carries a checks rollup."""
    try:
        rows = _gh_json(["pr", "view", str(number), "-R", repo, "--json", GUARD_MERGE_FIELDS])
        return rows, "rollup"
    except RuntimeError as exc:
        if ROLLUP_DENIED not in str(exc):
            raise
    rows = _gh_json(
        ["pr", "view", str(number), "-R", repo, "--json", GUARD_MERGE_FIELDS_NO_ROLLUP]
    )
    for row in rows:
        head = row.get("headRefName") or ""
        row["statusCheckRollup"] = runs_rollup(repo, head, row.get("headRefOid") or "") or []
    return rows, "runs"


def caller_is_lead(org: Org, project, caller: str) -> tuple[bool, str]:
    """Whether ``caller`` may merge into ``project`` under ROLES.md rule 10.

    The configured project lead always may; an agent whose ``role`` names a lead
    (``"Project lead"``) may too, so a re-staffed lead does not need a code
    change. Everyone else is refused, including an unconfigured caller.

    This is the *narrower* of the two identity checks: ``system/hooks/guard-tool.py``
    still refuses ``gh pr merge`` for any caller outside
    ``tool_guards.lead_agents``. A project lead that is not in that list passes
    here and is then denied by the hook, so every project ``lead`` must also
    appear in ``tool_guards.lead_agents``; see ``system/GUARDS.md``.
    """
    agent = org.agents.get(caller) if caller else None
    if agent is None:
        return False, f"caller {caller or '(none)'} is not a configured agent"
    if project.lead and caller == project.lead:
        return True, f"{caller} is the configured lead for {project.slug}"
    if LEAD_ROLE_MARKER in (agent.role or "").lower():
        return True, f"{caller} holds a lead role ({agent.role})"
    return False, (
        f"{caller} is not a lead for {project.slug} (lead={project.lead or '(none)'}); "
        "only a lead merges under policy"
    )


def _guard_refusal(args, payload: dict, reason: str) -> int:
    payload["reason"] = reason
    if getattr(args, "json", False):
        _json_out(payload)
    else:
        print(f"refused: {reason}", file=sys.stderr)
    return 1


def _post_guard_status(repo: str | None, sha: str | None, state: str, description: str) -> dict:
    """POST one ``guard/org-tooling-cap`` commit status. Never raises.

    ``state`` must be ``success`` or ``failure``; anything else returns without
    a gh call, so a typo cannot post an accidental pass. A gh failure is
    reported as ``posted=False`` plus ``error``; the caller decides what that
    means, and an allow whose success status did not land becomes a refusal
    (the merge would be blocked by the missing required check anyway).
    """
    sha = (sha or "").strip()
    outcome = {"context": GUARD_STATUS_CONTEXT, "state": state, "sha": sha, "posted": False}
    if state not in ("success", "failure"):
        outcome["error"] = f"refusing to post unknown status state {state!r}"
        return outcome
    if not repo or not sha:
        outcome["error"] = "no repo or head sha to attach the status to"
        return outcome
    text = " ".join(str(description or "").split()) or f"{GUARD_STATUS_CONTEXT} {state}"
    if len(text) > GUARD_STATUS_DESC_MAX:
        text = text[: GUARD_STATUS_DESC_MAX - 3].rstrip() + "..."
    try:
        rows = _gh_json(
            [
                "api",
                "-X",
                "POST",
                f"repos/{repo}/statuses/{sha}",
                "-f",
                f"state={state}",
                "-f",
                f"context={GUARD_STATUS_CONTEXT}",
                "-f",
                f"description={text}",
            ]
        )
    except RuntimeError as exc:
        outcome["error"] = str(exc)
        return outcome
    row = rows[0] if rows else {}
    outcome["posted"] = True
    outcome["id"] = row.get("id") if isinstance(row, dict) else None
    return outcome


def _guard_status_description(number, payload: dict, reason: str) -> str:
    head = (payload.get("head") or "?").strip()[:12]
    return f"PR #{number} at {head}: {reason}"


def _record_guard_status(payload: dict, outcome: dict) -> None:
    """Report the posting outcome inside ``cap``.

    The human decision allows exactly one ``--json`` change: the cap block may
    say whether a status was posted. Every other output key stays unchanged.
    """
    cap = payload.get("cap")
    if isinstance(cap, dict):
        cap["status_context"] = outcome.get("context")
        cap["status_state"] = outcome.get("state")
        cap["status_posted"] = bool(outcome.get("posted"))
        if outcome.get("error"):
            cap["status_error"] = outcome["error"]


def _guard_failure_status(org, number: int, payload: dict, reason: str) -> dict | None:
    """Post ``failure`` for a refusal, or None when there is nothing to block.

    Only the org repo carries the required context, and only an open PR with a
    readable head can be blocked by a status. A refusal before the head is read
    (non-lead, unreadable PR) or on a non-open PR posts nothing: the caller was
    already refused and there is no commit whose check should turn red.
    """
    repo = (payload.get("repo") or "").strip()
    if not repo or repo != _org_repo(org):
        return None
    if (payload.get("state") or "").upper() != "OPEN" or not (payload.get("head") or "").strip():
        return None
    return _post_guard_status(
        repo, payload.get("head"), "failure", _guard_status_description(number, payload, reason)
    )


def _guard_success_status(org, number: int, payload: dict) -> dict | None:
    """Post ``success`` for an allow, or None when the project is not the org repo."""
    repo = (payload.get("repo") or "").strip()
    if not repo or repo != _org_repo(org):
        return None
    return _post_guard_status(
        repo,
        payload.get("head"),
        "success",
        _guard_status_description(number, payload, payload.get("reason") or "allowed"),
    )


def _guard_refuse_with_status(args, org, payload: dict, reason: str) -> int:
    """Refuse the merge and post ``failure`` so GitHub keeps it blocked."""
    outcome = _guard_failure_status(org, args.pr, payload, reason)
    if outcome is not None:
        _record_guard_status(payload, outcome)
    return _guard_refusal(args, payload, reason)


def _refused_blocks(value: str) -> list[str]:
    """Split a fact value into ``REFUSED`` blocks (header line plus continuations).

    A block starts at a line whose first word is ``REFUSED`` and ends at a blank
    line, the next memory entry (``- [``), or the next header. The PR scope is
    read from the block text, so a bare ``REFUSED`` header with the PR number on
    its next line counts too.
    """
    blocks: list[str] = []
    current: list[str] | None = None
    for line in (value or "").splitlines():
        if _REFUSED_LINE_RE.match(line):
            if current is not None:
                blocks.append("\n".join(current))
            current = [line]
            continue
        if current is None:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith(("- [", "#")):
            blocks.append("\n".join(current))
            current = None
        else:
            current.append(line)
    if current is not None:
        blocks.append("\n".join(current))
    return blocks


def _cap_exception_values(conn, settings, org, caller: str) -> list[str]:
    """Every recorded value for the exception key, de-duplicated.

    ``memory_store.page`` returns one row, but ``append_fact`` adds each write as
    a *new* facts line: reading a single value is how a later ``REFUSED`` entry
    stayed invisible behind an earlier grant. Collect the page, every shared DB
    row and every matching shared facts line instead. Raises on a read error so
    the caller can fail closed rather than treat an unreadable key as no
    exception.
    """
    if not caller:
        return []
    profile = org.agent(caller).profile_dir(settings.home)
    values: list[str] = []
    item = memory_store.page(
        conn,
        settings.home,
        profile,
        caller,
        CAP_EXCEPTION_KEY,
        scope="shared",
        max_chars=CAP_EXCEPTION_CHARS,
    )
    if item:
        # ``page`` falls back to a substring key match ("exact, then normalized,
        # then substring"), so a longer `...-exception-<something>` key is
        # returned for this lookup. Only the exact key is the exception
        # (#1145, 2026-12-05: a retro key granted an over-cap merge this way).
        if str(item.get("key") or "").strip() == CAP_EXCEPTION_KEY:
            values.append(str(item.get("value") or ""))
    fact_lines = memory_store.read_facts(settings.home, "shared", profile).splitlines()
    index = 0
    while index < len(fact_lines):
        match = _CAP_FACT_LINE_RE.match(fact_lines[index])
        index += 1
        if not match:
            continue
        # A hand-written markdown fact may wrap its value onto continuation
        # lines (GUARDS.md documents "a header plus continuation lines"). Read
        # them through the next entry, heading or blank line, or a REFUSED with
        # the PR named below it reads as an exception with no PR (2026-12-02
        # review of #1101: exit 0, allowed=true on that form).
        parts = [match.group("value")]
        while index < len(fact_lines):
            candidate = fact_lines[index]
            stripped = candidate.lstrip()
            if not stripped or stripped.startswith(("- [", "#")):
                break
            parts.append(candidate.strip())
            index += 1
        # Join with a newline, not a space: ``_refused_blocks`` defines a block by
        # a line whose first word is REFUSED, so flattening the continuation
        # would laundered a REFUSED appended below an existing grant entry.
        values.append("\n".join(part for part in parts if part).strip())
    for row in conn.execute(
        "SELECT value FROM memories WHERE key = ? AND scope = 'shared'",
        (CAP_EXCEPTION_KEY,),
    ).fetchall():
        values.append(str(row["value"] or ""))
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            unique.append(text)
    return unique


def _cap_exception_state(conn, settings, org, caller: str, number: int, head: str) -> dict:
    """Whether ``staffing.org-tooling-cap-exception`` allows or refuses this PR.

    An exception is PR- and head-scoped (``org/WORKFLOWS.md`` rule 6: "an
    unreviewed head or a one-line fix is not an exception"), so a grant only
    counts when one entry carries this PR number *and* the current head SHA. Any
    ``REFUSED`` block naming this PR is a hard deny and outranks every grant
    line. Reading the key fails closed: an unreadable key is never an allow.
    This helper is only reached when the retired cap gate is opted back in with
    ``AGENTSCTL_ORG_TOOLING_CAP_GATE=1``; with the gate off the key is inert and
    no merge needs it.
    """
    state = {
        "key": CAP_EXCEPTION_KEY,
        "present": False,
        "names_pr": False,
        "head_bound": False,
        "refused": False,
        "refused_blocks": 0,
    }
    if not caller:
        return state
    try:
        values = _cap_exception_values(conn, settings, org, caller)
    except Exception as exc:  # noqa: BLE001 — a memory error must not allow a merge
        state["error"] = str(exc)
        return state
    if not values:
        return state
    pr_ref = re.compile(rf"(?:#|/pull/){int(number)}(?!\d)")
    head_prefix = (head[:CAP_EXCEPTION_HEAD_CHARS] if head else "").lower()
    state["present"] = True
    state["names_pr"] = any(pr_ref.search(value) for value in values)
    state["head_bound"] = bool(head_prefix) and any(
        pr_ref.search(value) and head_prefix in value.lower() for value in values
    )
    refused = [
        block
        for block in _refused_blocks("\n\n".join(values))
        if pr_ref.search(block)
    ]
    state["refused"] = bool(refused)
    state["refused_blocks"] = len(refused)
    return state


def _active_run_id(conn, agent: str) -> str:
    """The caller's live run id, or ``""`` when no run row is running."""
    if not agent:
        return ""
    try:
        row = conn.execute(
            "SELECT id FROM runs WHERE agent = ? AND status = 'running' "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (agent,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    return str(row["id"]) if row else ""


def _record_merge_intent(settings, conn, payload: dict, caller: str) -> dict:
    """Append the pre-merge intent line so a shared-token merge is attributable.

    Every agent run authenticates as the same GitHub account, so ``gh`` records
    only that account as the merge actor; the 2026-12-02 #1099 merge needed a
    transcript search to attribute to a run. This line is written *before* the
    caller's ``gh pr merge`` and names the live run, the requesting agent and the
    head the gate checked. It lands in the run's artifact directory; when no run
    row is live the line goes to ``runtime/out/_merge-intent/<day>.jsonl``
    rather than into another agent's memory. A write failure refuses the merge:
    an unattributable merge is what this record exists to prevent.
    """
    from . import expansion_profile

    run_id = _active_run_id(conn, caller)
    record = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": "merge-intent",
        "run_id": run_id or None,
        "agent": caller or None,
        "repo": payload.get("repo"),
        "pr": payload.get("pr"),
        "head": payload.get("head") or "",
        "base": payload.get("base") or "",
        "expansion_profile": expansion_profile.label(),
    }
    if run_id:
        path = Path(settings.out_dir) / run_id / MERGE_INTENT_FILENAME
    else:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = Path(settings.out_dir) / "_merge-intent" / f"{day}.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        return {"recorded": False, "error": f"cannot record the merge-intent line at {path}: {exc}"}
    return {"recorded": True, "path": str(path), "run_id": run_id or None}


def _guard_cap_gate(conn, settings, org, pr: dict, payload: dict, caller: str) -> tuple[bool, str]:
    """W6 over-cap gate for ``guard merge``: (allowed, reason).

    Rule 6 capped *process* merges at 12/day and 60/rolling-7d; exceeding either
    needed a human approval recorded under ``staffing.org-tooling-cap-exception``
    naming the PR. **The cap is retired as of 2026-12-05** (human
    ``msg_179651541884782352f``), so enforcement is off by default and this gate
    allows every merge with ``cap.enforced=false`` recorded. Opting the gate back
    in (``AGENTSCTL_ORG_TOOLING_CAP_GATE=1``) restores the old behaviour verbatim,
    including the fail-closed cases below; a product merge is never counted.
    """
    repo = payload.get("repo")
    org_repo = _org_repo(org)
    if not repo or repo != org_repo:
        # The cap is measured on the org repo only; other repos have no count.
        payload["cap"] = {"applies": False, "reason": f"cap is measured on {org_repo}"}
        return True, ""
    if not org_cap.cap_enforced():
        # Human decision 2026-12-05 (msg_179651541884782352f): the merge cap is
        # retired. The counter still reports in pr status/metrics, but a merge is
        # never refused for volume; nothing is read here.
        payload["cap"] = {
            "applies": True,
            "repo": repo,
            "enforced": False,
            "reason": "W6 cap retired 2026-12-05 (human msg_179651541884782352f)",
        }
        return True, ""
    # Live count, not the 600 s cache: this runs immediately before a merge and a
    # burst inside one TTL window would each read the pre-merge count.
    tooling = _org_tooling_cap(settings, org, repo, refresh=True)
    if tooling is None:
        payload["cap"] = {"applies": True, "disabled": True}
        return True, ""
    cap = {
        "applies": True,
        "repo": repo,
        "org_tooling": tooling.get("org_tooling"),
        "limits": tooling.get("limits"),
        "over": tooling.get("over"),
        "since": tooling.get("since"),
        "source": tooling.get("source"),
        "error": tooling.get("error"),
        "classification": None,
        "exception": None,
    }
    payload["cap"] = cap
    if tooling.get("error"):
        return False, (
            f"cannot read the W6 cap for {repo}: {tooling['error']} — the over-cap "
            f"check is the reason this gate exists; retry when gh answers"
        )
    over = tooling.get("over") or {}
    windows = [name for name in ("day", "week") if over.get(name)]
    paths = org_cap.pr_paths(pr)
    if not paths:
        cap["classification"] = "unknown"
        if not windows:
            return True, ""
        return False, (
            f"W6 cap is over ({tooling.get('org_tooling')}/{org_cap.CAP_PER_WEEK} 7d) and "
            f"PR #{pr.get('number')} cannot be classified as process or product "
            f"(gh listed no files, or more than {org_cap.MAX_LISTED_FILES}); "
            "review the path list by hand and record a staffing exception"
        )
    process = org_cap.is_org_tooling_pr(pr)
    cap["classification"] = "process" if process else "product"
    if not windows or not process:
        return True, ""
    state = _cap_exception_state(
        conn, settings, org, caller, int(pr.get("number") or 0), str(pr.get("headRefOid") or "")
    )
    cap["exception"] = state
    if state.get("error"):
        return False, (
            f"cannot read {CAP_EXCEPTION_KEY}: {state['error']} — an unreadable exception "
            "key fails closed; retry when memory answers"
        )
    if state["refused"]:
        return False, (
            f"W6 cap: {CAP_EXCEPTION_KEY} carries a {CAP_REFUSED_MARKER} block for "
            f"#{pr.get('number')} ({state['refused_blocks']} block(s)); a {CAP_REFUSED_MARKER} "
            "marker is a hard deny and no later grant line or appositive text lifts it — "
            "clear the marker under a new human decision before merging"
        )
    if state["present"] and state["names_pr"] and state["head_bound"]:
        return True, f"over-cap process merge allowed by {CAP_EXCEPTION_KEY} naming this PR at this head"
    counted = tooling.get("org_tooling")
    limits = tooling.get("limits") or {}
    window_text = " and ".join(
        f"over.{name} ({counted}/{limits.get('per_week' if name == 'week' else 'per_day')})"
        for name in windows
    )
    missing = []
    if not state["present"]:
        missing.append(f"no {CAP_EXCEPTION_KEY} entry")
    else:
        if not state["names_pr"]:
            missing.append(f"it does not name #{pr.get('number')}")
        if not state["head_bound"]:
            missing.append(f"it is not bound to head {(str(pr.get('headRefOid') or '') or '?')[:12]}")
    return False, (
        f"W6 cap: org-tooling merges are {window_text} and PR #{pr.get('number')} changes "
        f"only org-tooling paths, so merging it is a process merge over the cap; "
        f"{'; '.join(missing)}. Unblock: resources records the human approval under "
        f"{CAP_EXCEPTION_KEY} naming #{pr.get('number')} at this head"
    )


def cmd_guard_merge(args) -> int:
    """Exit 0 only when a lead may merge this PR right now.

    Two checks, both live in this call. Readiness is ``gh pr view`` plus the
    same :func:`evaluate_pr` that ``pr status`` uses, so a merge cannot ride a
    verdict or policy that has since changed. **The cap is retired as of
    2026-12-05** (human ``msg_179651541884782352f``): enforcement is opt-in, so by
    default no merge is refused for volume and the gate records
    ``cap.enforced=false``. When an operator opts back in with
    ``AGENTSCTL_ORG_TOOLING_CAP_GATE=1``, the W6 cap gate refuses a *process*
    merge while org-tooling merges are over 12/day or 60/rolling-7d unless
    ``staffing.org-tooling-cap-exception`` names this PR at this head
    (D-1078/#1099: ``ready=true`` was read as the whole gate and 412/60 was
    merged through); with the gate off that exception key is inert. An allow also
    appends a merge-intent line (run id, requesting agent, PR head) to the run's
    artifact path before the caller's ``gh pr merge``, so a shared-token merge
    stays attributable after the fact.

    On the org repo it also posts the ``guard/org-tooling-cap`` commit status:
    ``success`` on an allow, ``failure`` on a refusal, both on the head SHA the
    check read. That context is a required status on ``main`` once a human
    enables protection, so a caller that skips this command posts nothing and
    the merge stays blocked at "Expected — Waiting for status to be reported".
    A success status that cannot be posted is reported as a refusal: the merge
    would be blocked by the missing check anyway. Exit codes: 0 allowed,
    1 refused, 2 usage or unknown project.

    ``--agent`` is self-asserted: it is the caller's own claim, not an
    authenticated identity, and the hook that reads it trusts ``$AGENTS_AGENT``
    the same way. The gate stops accidental merges, not a determined bypasser.
    """
    settings, org, conn, _ = _open(args)
    try:
        project = org.project(args.project)
        if project is None:
            raise ConfigError(
                f"unknown project {args.project!r}; known: {', '.join(sorted(org.projects)) or '(none)'}"
            )
        caller = (args.agent or settings.get("AGENTS_AGENT") or "").strip()
        lead_ok, lead_reason = caller_is_lead(org, project, caller)
        payload = {
            "project": project.slug,
            "repo": project.repo,
            "pr": args.pr,
            "caller": caller or None,
            "lead": project.lead,
            "allowed": False,
        }
        if not lead_ok:
            return _guard_refuse_with_status(args, org, payload, lead_reason)
        if not project.repo:
            return _guard_refuse_with_status(
                args, org, payload, f"project {project.slug} has no repo configured"
            )
        try:
            rows, _ = _guard_merge_rows(project.repo, args.pr)
        except RuntimeError as exc:
            return _guard_refuse_with_status(
                args, org, payload, f"cannot read PR #{args.pr} in {project.repo}: {exc}"
            )
        pr = rows[0]
        state = (pr.get("state") or "").upper()
        payload.update(
            {
                "head": pr.get("headRefOid") or "",
                "base": pr.get("baseRefName") or "",
                "state": state,
                "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        if state != "OPEN":
            return _guard_refuse_with_status(
                args, org, payload, f"PR #{args.pr} is {state.lower() or 'not open'}, not an open PR"
            )
        policy = project.merge_policy or DEFAULT_MERGE_POLICY
        ready, reasons = evaluate_pr(pr, policy)
        payload["ready"] = ready
        payload["reasons"] = reasons
        if not ready:
            return _guard_refuse_with_status(
                args,
                org,
                payload,
                f"pr status reports ready=false for PR #{args.pr}: " + ", ".join(reasons),
            )
        payload["allowed"] = True
        payload["reason"] = f"{lead_reason}; ready=true at check time"
        cap_ok, cap_reason = _guard_cap_gate(conn, settings, org, pr, payload, caller)
        if not cap_ok:
            payload["allowed"] = False
            return _guard_refuse_with_status(args, org, payload, cap_reason)
        if cap_reason:
            payload["reason"] = f"{payload['reason']}; {cap_reason}"
        status = _guard_success_status(org, args.pr, payload)
        if status is not None:
            _record_guard_status(payload, status)
            if not status.get("posted"):
                payload["allowed"] = False
                return _guard_refuse_with_status(
                    args,
                    org,
                    payload,
                    f"allowed by policy but cannot post the {GUARD_STATUS_CONTEXT} success "
                    f"status on {(payload.get('head') or '?')[:12]}: {status.get('error')}",
                )
        intent = _record_merge_intent(settings, conn, payload, caller)
        payload["merge_intent"] = intent
        if not intent.get("recorded"):
            payload["allowed"] = False
            return _guard_refuse_with_status(
                args, org, payload, intent.get("error") or "cannot record merge intent"
            )
        if args.json:
            _json_out(payload)
        else:
            head = (payload["head"] or "?")[:12]
            print(f"allowed: merge PR #{args.pr} ({head}) in {project.repo} — {payload['reason']}")
        return 0
    finally:
        conn.close()


GUARD_APPROVE_DEFAULT_TTL = 600


def _guard_approval_rule_name(rule: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", rule)


def cmd_guard_approve(args) -> int:
    """Turn one pending guard denial into a one-use approval token (SI-245).

    Human-only: requires ``--operator`` (the operator marker is human-only, and
    an agent shell running this command is denied by guard-tool). Reads
    ``runtime/approvals/<message-id>/pending-<rule>.json`` and writes
    ``token-<rule>.json`` inheriting the pending record's rule and canonical
    args digest, with an expiry ``--ttl-seconds`` (default 600) later.
    guard-tool consumes one matching token atomically on the retried call and
    records ``guard.approved``; expired or mismatched tokens never allow a
    call. State lives only under ``runtime/approvals``. Exit codes: 0 token
    active, 1 no usable pending record, 2 usage or missing --operator.
    """
    if not getattr(args, "operator", False):
        print(
            "error: agentsctl guard approve needs --operator"
            " (the human is at the keyboard); agent shells are denied",
            file=sys.stderr,
        )
        return 2
    message_id = str(getattr(args, "message_id", "") or "").strip()
    rule = str(getattr(args, "rule", "") or "").strip()
    if (
        not message_id
        or message_id in {".", ".."}
        or "/" in message_id
        or "\\" in message_id
    ):
        print(f"error: invalid message id {message_id!r}", file=sys.stderr)
        return 2
    if not rule or "/" in rule or "\\" in rule:
        print(f"error: invalid guard rule {rule!r}", file=sys.stderr)
        return 2
    ttl = getattr(args, "ttl_seconds", GUARD_APPROVE_DEFAULT_TTL)
    if ttl is None:
        ttl = GUARD_APPROVE_DEFAULT_TTL
    try:
        ttl_seconds = int(ttl)
    except (TypeError, ValueError):
        print("error: --ttl-seconds must be an integer", file=sys.stderr)
        return 2
    settings = _settings(args)
    runtime_dir = settings.runtime_dir
    if not getattr(args, "home", None):
        org_root = (settings.get("AGENTS_ORG_ROOT") or "").strip()
        if org_root:
            runtime_dir = Path(org_root).expanduser().resolve() / "runtime"
    folder = runtime_dir / "approvals" / message_id
    safe_rule = _guard_approval_rule_name(rule)
    pending = folder / f"pending-{safe_rule}.json"
    if not pending.is_file():
        print(
            f"error: no pending guard denial for {message_id} rule {rule}"
            f" (expected {pending})",
            file=sys.stderr,
        )
        return 1
    try:
        record = json.loads(pending.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"error: unreadable pending record {pending}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(record, dict) or str(record.get("rule") or "").strip() != rule:
        print(f"error: pending record {pending} does not match rule {rule}", file=sys.stderr)
        return 1
    digest = str(record.get("args_digest") or record.get("digest") or "").strip()
    if not digest:
        print(f"error: pending record {pending} has no args digest", file=sys.stderr)
        return 1
    now = time.time()
    expires = now + ttl_seconds
    token = {
        "message_id": message_id,
        "rule": rule,
        "tool": str(record.get("tool") or ""),
        "args_digest": digest,
        "digest": digest,
        "run_id": str(record.get("run_id") or ""),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "ttl_seconds": ttl_seconds,
        "expires_ts": expires,
        "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)),
        "operator": True,
    }
    target = folder / f"token-{safe_rule}.json"
    temp = folder / f".{target.name}.{os.getpid()}.tmp"
    temp.write_text(json.dumps(token, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, target)
    try:
        pending.unlink()
    except OSError:
        pass
    payload = {
        "approved": True,
        "message_id": message_id,
        "rule": rule,
        "token": str(target),
        "args_digest": digest,
        "expires_at": token["expires_at"],
        "ttl_seconds": ttl_seconds,
    }
    if getattr(args, "json", False):
        _json_out(payload)
    else:
        print(
            f"approved one-shot {rule} call for {message_id} until"
            f" {token['expires_at']} ({ttl_seconds}s); token: {target}"
        )
    return 0


def cmd_work(args) -> int:
    _settings_obj, _org, conn, mailbox = _open(args)
    try:
        if args.work_command == "has-work":
            states = ("queued", "needs_input", "dead", "failed")
            counts = inbox.counts(conn)
            selected = {state: int(counts.get(state, 0)) for state in states}
            # A queued row whose gate names a cancelled/failed blocker will
            # never release on its own: count it apart from ordinary queued
            # work so a standup sees the stall instead of a healthy queue
            # (2026-12-12: wave-4 batches 4/5 and 5/5 sat behind a cancelled
            # 3/5 and only a manual row read found it).
            stranded = gates.deadlocked(conn)
            ordinary_queued = max(0, selected["queued"] - len(stranded))
            selected["queued"] = ordinary_queued
            work = any(selected.values()) or bool(stranded)
            # needs_input rows are already in the human's queue: a caller must
            # never raise the same gate a second time. Split them out so a
            # scheduled tick can tell "nothing new, only open gates" apart.
            attention = ordinary_queued + selected["dead"] + selected["failed"] + len(stranded)
            open_gates = [
                {"id": row["id"], "created_at": row["created_at"], "subject": row["subject"]}
                for row in conn.execute(
                    """
                    SELECT id, created_at, subject FROM messages
                    WHERE state = 'needs_input'
                    ORDER BY created_at ASC, id ASC
                    """
                ).fetchall()
            ]
            only_open_gates = attention == 0 and bool(open_gates)
            agent_idle = None
            idle_agent = getattr(args, "idle_agent", None)
            if idle_agent:
                busy = conn.execute(
                    "SELECT 1 FROM messages WHERE recipient = ? AND state IN ('queued', 'running') LIMIT 1",
                    (idle_agent,),
                ).fetchone()
                agent_idle = busy is None
                work = work and agent_idle
            # --agent is the self-driven variant: the tick is due whenever the
            # agent itself is idle, regardless of what the rest of the org is
            # doing. Used by the self-improvement loop.
            agent_free = None
            agent = getattr(args, "agent", None)
            if agent:
                busy = conn.execute(
                    "SELECT 1 FROM messages WHERE recipient = ? AND state IN ('queued', 'running') LIMIT 1",
                    (agent,),
                ).fetchone()
                agent_free = busy is None
                work = agent_free
            # --backlog-idle is the self-improvement pipeline guard: the tick
            # is skipped once --backlog-max-in-progress (default 1: single
            # flight) org/SELF-IMPROVEMENT.md rows are in_progress.
            backlog_idle = None
            backlog_in_progress: list[str] = []
            backlog_max = None
            freeze_info: dict | None = None
            backlog_max_in_progress = getattr(args, "backlog_max_in_progress", None)
            if backlog_max_in_progress is not None and backlog_max_in_progress < 1:
                raise ConfigError("--backlog-max-in-progress must be at least 1")
            if getattr(args, "backlog_idle", False) or backlog_max_in_progress is not None:
                backlog_max = backlog_max_in_progress or 1
                path = backlog_store.path_for(_settings_obj.home)
                backlog_error: str | None = None
                try:
                    items = backlog_store.parse(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    items = []
                except backlog_store.BacklogError as exc:
                    backlog_error = str(exc)
                    items = []
                except OSError as exc:
                    backlog_error = f"cannot read {path}: {exc}"
                    items = []
                if backlog_error is None:
                    stale = backlog_store.stale_ref(_settings_obj.home)
                    if stale:
                        backlog_error = stale
                if backlog_error is not None:
                    # A conflicted, duplicated or stale backlog must fail as a
                    # visible error: a quiet backlog_idle=false here would skip
                    # the self-improvement tick while nothing is really in flight.
                    message = f"backlog: {backlog_error}"
                    print(f"error: {message}", file=sys.stderr)
                    if args.json:
                        _json_out(
                            {
                                "work": False,
                                "error": message,
                                "backlog_error": backlog_error,
                            }
                        )
                    return 2
                backlog_in_progress = [
                    item["id"] for item in items if item["state"] == "in_progress"
                ]
                backlog_idle = len(backlog_in_progress) < backlog_max
                freeze_error: str | None = None
                try:
                    freeze_info = freeze_store.read(_settings_obj.home)
                except freeze_store.FreezeError as exc:
                    freeze_error = str(exc)
                    freeze_info = None
                if freeze_error is not None:
                    # A malformed freeze state must fail visibly: a quiet
                    # inactive read would resume SI feature picking during the
                    # deliberate rewrite-phase pause.
                    message = f"freeze: {freeze_error}"
                    print(f"error: {message}", file=sys.stderr)
                    if args.json:
                        _json_out(
                            {
                                "work": False,
                                "error": message,
                                "freeze_error": freeze_error,
                            }
                        )
                    return 2
                freeze_active = bool(freeze_info and freeze_info["active"])
                schedule_problems = schedule_store.self_improvement_cadence_problems(
                    _settings_obj.org_config_path
                )
                if schedule_problems:
                    # The self-improvement guard must not fire when the tick is
                    # disabled or off the human-requested 15m cadence. A config
                    # drift is a hard error (exit 2), not a silent skip.
                    schedule_error = "; ".join(schedule_problems)
                    message = f"schedule: {schedule_error}"
                    print(f"error: {message}", file=sys.stderr)
                    if args.json:
                        _json_out(
                            {
                                "work": False,
                                "error": message,
                                "schedule_error": schedule_error,
                            }
                        )
                    return 2
                backlog_ready = sum(1 for item in items if item["state"] == "ready")
                ready_floor_ok = backlog_ready >= backlog_store.READY_FLOOR
                ready_floor_waived = freeze_active
                ready_floor_warning: str | None = None
                if not freeze_active and not ready_floor_ok:
                    ready_floor_warning = (
                        f"backlog has {backlog_ready} ready row(s), below the "
                        f"{backlog_store.READY_FLOOR}-ready floor (org/SELF-IMPROVEMENT.md); "
                        "the tick must refill via researcher -> ops backlog add"
                    )
                uncited_contract = [
                    item["id"] for item in backlog_store.uncited_contract(items)
                ]
                # During the freeze the tick dispatches a rewrite slice, not an
                # SI feature row: the pipeline depth cap applies to SI picks
                # only, so 3 finishing rows must not park the rewrite tick.
                work = work and (backlog_idle or freeze_active)
            if args.json:
                payload = {
                    "work": work,
                    "states": selected,
                    "attention": attention,
                    "open_gates": open_gates,
                    "only_open_gates": only_open_gates,
                    "stranded": stranded,
                    "stranded_count": len(stranded),
                    "chains": gates.deadlocked_chains(conn, stranded=stranded),
                }
                if idle_agent:
                    payload.update({"idle_agent": idle_agent, "agent_idle": agent_idle})
                if agent:
                    payload.update({"agent": agent, "agent_free": agent_free})
                if backlog_idle is not None:
                    payload.update(
                        {
                            "backlog_idle": backlog_idle,
                            "backlog_in_progress": backlog_in_progress,
                            "backlog_max_in_progress": backlog_max,
                            "backlog_ready": backlog_ready,
                            "backlog_ready_floor": backlog_store.READY_FLOOR,
                            "backlog_ready_floor_ok": ready_floor_ok,
                            "backlog_ready_floor_waived": ready_floor_waived,
                            "backlog_uncited_contract": uncited_contract,
                            "backlog_uncited_contract_count": len(uncited_contract),
                        }
                    )
                    if ready_floor_warning:
                        payload["backlog_ready_floor_warning"] = ready_floor_warning
                if freeze_info is not None:
                    payload.update(
                        {
                            "rewrite_freeze": freeze_active,
                            "rewrite_freeze_mode": freeze_info["mode"],
                            "rewrite_freeze_decision": freeze_info["decision"],
                            "rewrite_freeze_resume": freeze_info["resume"],
                            "rewrite_freeze_since": freeze_info["since"],
                            "rewrite_freeze_source": freeze_info["source"],
                        }
                    )
                    if freeze_active:
                        payload["rewrite_freeze_next"] = (
                            "dispatch a rewrite slice from the parked pending rows "
                            "(Track 3) or the Track 3 map instead of a feature row"
                        )
                _json_out(payload)
            else:
                line = "work: " + ", ".join(f"{key}={value}" for key, value in selected.items())
                line += f", only_open_gates={str(only_open_gates).lower()}"
                detail = "; ".join(
                    f"{item['id']} on {item['blockers'][0]['reason']}" for item in stranded
                )
                line += f", stranded={len(stranded)}" + (f" ({detail})" if detail else "")
                if idle_agent:
                    line += f", agent_idle={str(agent_idle).lower()}"
                if agent:
                    line += f", agent={agent}, agent_free={str(agent_free).lower()}"
                if backlog_idle is not None:
                    line += (
                        f", backlog_idle={str(backlog_idle).lower()}"
                        f", backlog_max_in_progress={backlog_max}"
                    )
                    if backlog_in_progress:
                        line += f" (in_progress: {', '.join(backlog_in_progress)})"
                    line += f", backlog_ready={backlog_ready}/{backlog_store.READY_FLOOR}"
                    if ready_floor_waived:
                        line += " (floor waived: rewrite freeze)"
                    elif not ready_floor_ok:
                        line += " (below_floor)"
                    line += f", backlog_uncited_contract={len(uncited_contract)}"
                if freeze_info is not None:
                    line += f", rewrite_freeze={str(freeze_active).lower()}"
                    if freeze_active:
                        line += (
                            f" (mode={freeze_info['mode']},"
                            f" decision={freeze_info['decision']},"
                            f" resume={freeze_info['resume']})"
                        )
                print(line)
            return 0 if work else 1
        if args.work_command == "doctor":
            stranded = gates.deadlocked(conn, evaluate_remote=True)
            chains = gates.deadlocked_chains(conn, stranded=stranded)
            if getattr(args, "json", False):
                rows_payload = [
                    row for chain in chains for row in chain["rows"]
                ]
                _json_out(
                    {
                        "ok": not stranded,
                        "stranded": stranded,
                        "count": len(stranded),
                        "chains": chains,
                        "rows": rows_payload,
                    }
                )
            elif not stranded:
                print("gates: no queued message is gated on a terminal blocker")
            else:
                rows = [
                    [
                        row["id"],
                        row["recipient"] or "-",
                        row["reason"] or "",
                        _short(row["subject"] or "", 70),
                    ]
                    for chain in chains
                    for row in chain["rows"]
                ]
                print(_table(rows, ["message", "recipient", "blocker", "subject"]))
                roots = "; ".join(
                    f"root {chain['root']} ({chain['root_state']}): "
                    f"{chain['root_reason']} [{chain['descendant_count']} queued descendant(s)]"
                    for chain in chains
                )
                print(
                    f"deadlocked: {len(stranded)} queued message(s) can never release "
                    f"as gated; {roots}; fix or re-dispatch the named blocker "
                    "(or use `agentsctl work retry-root <root>`)"
                )
            return 1 if stranded else 0
        if args.work_command == "retry-root":
            target = (getattr(args, "id", None) or "").strip()
            if not target:
                print("retry-root needs a root message id", file=sys.stderr)
                return 2
            matches = conn.execute(
                "SELECT * FROM messages WHERE id = ? OR id LIKE ? ORDER BY id",
                (target, target + "%"),
            ).fetchall()
            exact = [row for row in matches if row["id"] == target]
            if exact:
                row = exact[0]
            elif len(matches) == 1:
                row = matches[0]
            elif len(matches) > 1:
                print(
                    f"ambiguous message id prefix {target}: "
                    + ", ".join(item["id"] for item in matches[:5]),
                    file=sys.stderr,
                )
                return 1
            else:
                print(f"message not found: {target}", file=sys.stderr)
                return 1
            stranded = gates.deadlocked(conn)
            chains = gates.deadlocked_chains(conn, stranded=stranded)
            chain = next((item for item in chains if item["root"] == row["id"]), None)
            if chain is None:
                if row["state"] == "queued":
                    detail = "is queued, not a terminal chain root"
                elif row["state"] == "done":
                    detail = "is done, not a terminal chain root"
                else:
                    detail = "is not the root of a deadlocked queued chain"
                print(
                    f"cannot retry-root {row['id']}: {detail}",
                    file=sys.stderr,
                )
                return 1
            if row["state"] not in gates.TERMINAL_MESSAGE_STATES:
                print(
                    f"cannot retry-root {row['id']}: state {row['state']} "
                    "is not terminal",
                    file=sys.stderr,
                )
                return 1
            from_state = row["state"]
            attempts = row["attempts"]
            if not inbox.requeue(conn, row["id"]):
                print(f"message not found: {row['id']}", file=sys.stderr)
                return 1
            db.audit(
                conn,
                "cli",
                "work.retry_root",
                row["id"],
                {
                    "from_state": from_state,
                    "root": row["id"],
                    "root_reason": chain.get("root_reason"),
                    "attempts": attempts,
                    "descendants": list(chain.get("descendants") or []),
                    "descendant_count": chain.get("descendant_count", 0),
                },
            )
            payload = {
                "ok": True,
                "id": row["id"],
                "root": row["id"],
                "from_state": from_state,
                "state": "queued",
                "root_reason": chain.get("root_reason"),
                "descendants": list(chain.get("descendants") or []),
                "descendant_count": chain.get("descendant_count", 0),
                "audit": "work.retry_root",
            }
            if getattr(args, "json", False):
                _json_out(payload)
            else:
                print(
                    f"requeued root {row['id']} (was {from_state}); "
                    f"{payload['descendant_count']} queued descendant(s) stay "
                    "gated until it completes"
                )
            return 0
        if args.work_command == "clean-completed":
            apply = bool(getattr(args, "apply", False))
            report = settle_mod.clean_completed(
                conn,
                org=_org,
                mailbox=mailbox,
                apply=apply,
                actor="cli",
            )
            if getattr(args, "json", False):
                _json_out(report)
            else:
                verb = "dismissed" if apply else "would dismiss"
                print(
                    f"{'apply' if apply else 'dry run'}: {report['would_cancel_count']} "
                    f"message(s) {verb} as obsolete, {report['unclear_count']} unclear "
                    "left untouched"
                )
                for item in report["cancelled"] if apply else report["would_cancel"]:
                    print(f"  {item['id']} ({item['state']}): {item['reason']}")
                if report["unclear"]:
                    print("unclear:")
                    for item in report["unclear"]:
                        print(f"  {item['id']} ({item['state']}): {item['reason']}")
            return 0
        if args.work_command == "join":
            info = join_store.status(conn, args.parent)
            if info is None:
                print(f"no message {args.parent}", file=sys.stderr)
                return 1
            if getattr(args, "json", False):
                _json_out(info)
                return 0
            rows = [
                [child["id"], child["recipient"], child["state"], child["subject"],
                 ", ".join(child["artifacts"]) or "-"]
                for child in info["children"]
            ]
            print(
                f"parent {info['parent']} -> {info['recipient']} join={info['join']} "
                f"complete={str(info['complete']).lower()} rollup={info['rollup'] or '-'}"
            )
            print(_table(rows, ["id", "recipient", "state", "subject", "artifacts"]))
            return 0
        if args.work_command == "coalesce":
            rows = conn.execute(
                """
                SELECT id, type, project, body, state, created_at
                FROM messages
                WHERE state = 'queued'
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
            latest: dict[str, str] = {}
            cancelled: list[dict] = []
            for row in rows:
                target = inbox.restart_target(row["body"], row["project"])
                if target is None:
                    continue
                key = inbox.target_key(target)
                peer = latest.get(key)
                if peer is not None:
                    inbox.set_state(
                        conn,
                        peer,
                        "cancelled",
                        reason=f"superseded by {row['id']}",
                        code="superseded",
                        actor="supervisor",
                    )
                    db.audit(
                        conn,
                        "supervisor",
                        "message.target_superseded",
                        peer,
                        {"by": row["id"], "target": target},
                    )
                    cancelled.append({"id": peer, "superseded_by": row["id"], "target": target})
                latest[key] = row["id"]
            if args.json:
                _json_out({"cancelled": cancelled, "targets": sorted(latest)})
            else:
                if not cancelled:
                    print("coalesce: no duplicate targets queued")
                for item in cancelled:
                    print(
                        f"cancelled {item['id']} (superseded by {item['superseded_by']}) "
                        f"{item['target']['project'] or 'project'}:{item['target']['site']} "
                        f"at {item['target']['sha']}"
                    )
            return 0
        raise ConfigError(f"unknown work command: {args.work_command}")
    finally:
        conn.close()


def _checkout_root(project, settings) -> tuple[Path, str | None]:
    """Tree whose branch/HEAD ``pr status`` reports, plus any fallback reason.

    Regression (2026-11-23): reading the process cwd made every project report
    the agents repo checkout instead of ``projects.<slug>.path``. When the
    declared path is absent on this host (for example a project owned by another
    site) the agents checkout is still used, but the caller must say so: silently
    reporting the agents HEAD can mask that project's real PR state.
    """
    if project is not None and project.path:
        candidate = project.workdir(settings.home) or Path(project.path).expanduser()
        if candidate.is_dir():
            return candidate, None
        site = project.site or "this host"
        return settings.home, (
            f"project {project.slug} declares checkout {candidate} on site "
            f"{site!r}, which is absent on this host; pr status reports the "
            f"agents checkout ({settings.home}) instead"
        )
    return settings.home, None


def _org_repo(org) -> str | None:
    """Repo the W6 merge cap is measured on: the ``agents`` project."""
    project = org.projects.get("agents") if org is not None else None
    return getattr(project, "repo", None) if project is not None else None


def _org_tooling_cap(settings, org, repo: str | None, *, refresh: bool = False) -> dict | None:
    """W6 counter for ``repo``: None when disabled or not the org repo.

    A ``gh`` failure is reported as an ``error`` field, never raised: the cap
    is advisory context and must not break ``pr status`` or ``metrics``.
    """
    if not repo or repo != _org_repo(org) or not org_cap.enabled():
        return None
    cache_path = Path(settings.home) / "runtime" / "cache" / "org-tooling-prs.json"
    try:
        return org_cap.report(repo, gh_json=_gh_json, cache_path=cache_path, refresh=refresh)
    except (RuntimeError, OSError) as exc:
        return {"repo": repo, "error": str(exc)}


def _repo_key(repo: str | None) -> str:
    """Case- and suffix-insensitive ``owner/name`` key for registry matching."""
    return (repo or "").strip().removesuffix(".git").lower()


def _status_project(org, project, repo: str | None):
    """The project whose merge policy governs ``pr status``.

    ``--repo`` used to leave the project unresolved, so readiness fell back to a
    permissive default and an unreviewed PR read ready=true while the same PR
    was blocked under ``--project`` (D-1080 class). Resolve the repo to its
    registered project, and refuse when that is ambiguous or unknown: a merge
    gate must never substitute a policy the project never chose.
    """
    if project is not None:
        if repo and not project.repo:
            raise ConfigError(
                f"project {project.slug!r} has no repo configured; drop --repo"
            )
        if repo and _repo_key(repo) != _repo_key(project.repo):
            raise ConfigError(
                f"project {project.slug!r} owns {project.repo!r}, not {repo!r}; "
                "drop --repo or pass the matching --project"
            )
        return project
    known = ", ".join(sorted(org.projects)) or "(none)"
    if not repo:
        raise ConfigError(f"pr status needs --project or --repo; known projects: {known}")
    matches = [
        candidate
        for candidate in org.projects.values()
        if candidate.repo and _repo_key(candidate.repo) == _repo_key(repo)
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ConfigError(
            f"unknown project for repo {repo!r}; pass --project <slug> (known: {known})"
        )
    slugs = ", ".join(sorted(candidate.slug for candidate in matches))
    raise ConfigError(f"repo {repo!r} matches several projects ({slugs}); pass --project")


def _audit_plan_state(conn, actor: str, result: dict, action: str = "plan.state.set") -> None:
    plan = result.get("plan") or {}
    db.audit(
        conn,
        actor,
        action,
        plan.get("id"),
        {
            "plan": plan.get("id"),
            "project": plan.get("project"),
            "path": plan.get("path"),
            "state": plan.get("state"),
            "previous_state": result.get("previous_state"),
            "updated_by": plan.get("updated_by"),
        },
    )
    conn.commit()


def _print_plan_record(result: dict) -> None:
    plan = result["plan"]
    source = "registered" if plan.get("registered") else ("discovered" if plan.get("discovered") else "stored")
    print(
        f"{plan['id']}  state={plan['state']}  source={source}"
        + ("  (missing)" if not plan.get("exists") else "")
    )


def cmd_plan(args) -> int:
    settings, org, conn, _ = _open(args)
    try:
        command = args.plan_command
        actor = getattr(args, "by", None) or "cli"
        if command == "list":
            payload = plans_store.list_payload(org, settings, project=getattr(args, "project", None))
            if getattr(args, "json", False):
                _json_out(payload)
            else:
                rows = [
                    [
                        item["id"],
                        item["state"],
                        "registered" if item["registered"] else ("discovered" if item["discovered"] else "stored"),
                        "yes" if item["exists"] else "no",
                        item["title"],
                    ]
                    for item in payload["plans"]
                ]
                print(_table(rows, ["plan", "state", "source", "exists", "title"]))
                counts = payload["counts"]
                print(
                    f"active={counts.get('active', 0)} inactive={counts.get('inactive', 0)} "
                    f"ignored={counts.get('ignored', 0)}"
                )
            return 0
        if command in ("set", "ignore"):
            state = args.state if command == "set" else "ignored"
            result = plans_store.set_state(
                org,
                settings,
                args.plan_id,
                state,
                updated_by=actor,
                note=getattr(args, "note", None),
            )
            _audit_plan_state(conn, actor, result)
            if getattr(args, "json", False):
                _json_out(result)
            else:
                _print_plan_record(result)
            return 0
        if command == "register":
            result = plans_store.register_plan(
                org,
                settings,
                args.project,
                args.path,
                state=getattr(args, "state", None),
                updated_by=actor,
                note=getattr(args, "note", None),
            )
            plan = result["plan"]
            db.audit(
                conn,
                actor,
                "plan.register",
                plan["id"],
                {
                    "plan": plan["id"],
                    "project": plan["project"],
                    "path": plan["path"],
                    "state": plan["state"],
                    "registered": True,
                },
            )
            conn.commit()
            if getattr(args, "json", False):
                _json_out(result)
            else:
                _print_plan_record(result)
            return 0
        if command == "has-work":
            payload = plans_store.evaluate_guard(
                org,
                settings,
                conn,
                project=getattr(args, "project", None),
                lead=getattr(args, "lead", None),
                skip_queued=bool(getattr(args, "skip_queued", False)),
            )
            plans_store.record_guard_audit(conn, payload)
            if getattr(args, "json", False):
                _json_out(payload)
            else:
                if payload.get("skipped"):
                    tick = payload.get("tick") or {}
                    print(
                        f"skipped: {payload['skipped']} ({tick.get('state')} task "
                        f"{tick.get('id')}); active={payload['active']} "
                        f"uncovered={len(payload['uncovered'])}"
                    )
                else:
                    print(
                        f"active={payload['active']} covered={payload['covered']} "
                        f"uncovered={len(payload['uncovered'])}"
                    )
                for item in payload["uncovered"]:
                    print(f"  uncovered: {item['id']}")
            return 0 if payload["work"] else 1
        if command == "record":
            record_actor = (
                getattr(args, "agent", None)
                or os.environ.get("AGENTS_AGENT")
                or "cli"
            )
            result = plans_store.record_tick(
                org,
                settings,
                conn,
                tick=args.tick,
                plan=args.plan_id,
                status=args.status,
                created=getattr(args, "created", None) or [],
                note=getattr(args, "note", None),
                agent=record_actor,
            )
            if getattr(args, "json", False):
                _json_out(result)
            else:
                record = result["record"]
                print(
                    f"recorded {record['status']} for {record['plan']} "
                    f"tick={record['tick']} metrics={result['metrics_file']}"
                )
            return 0
        raise ConfigError(f"unknown plan command: {command}")
    finally:
        conn.close()


def cmd_pr(args) -> int:
    settings, org, conn, mailbox = _open(args)
    if args.pr_command in ("event", "submitted"):
        try:
            payload = {}
            payload_file = getattr(args, "payload_file", None)
            if payload_file:
                try:
                    payload = json.loads(Path(payload_file).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise ConfigError(f"cannot read --payload-file: {exc}") from exc
                if not isinstance(payload, dict):
                    raise ConfigError("--payload-file must contain a JSON object")
            options = {}
            for key, attr in (
                ("event", "github_event"),
                ("delivery_id", "delivery_id"),
                ("project", "project"),
                ("number", "number"),
                ("action", "action"),
                ("sha", "sha"),
                ("repo", "repo"),
                ("url", "url"),
                ("title", "title"),
            ):
                value = getattr(args, attr, None)
                if value is not None:
                    options[key] = value
            result = pr_events.handle_event(
                conn, settings, org, payload, mailbox=mailbox, **options
            )
        finally:
            conn.close()
        if getattr(args, "json", False):
            _json_out(result)
        elif result.get("dispatched"):
            print(
                f"queued {result['task_id']} -> {result['recipient']} "
                f"({result['project']}#{result['pr']} {result['action']})"
            )
        elif result.get("status") == "deduped":
            print(
                f"deduped ({result.get('reason')}): {result.get('duplicate_of')} "
                f"for {result.get('project')}#{result.get('pr')} {result.get('action')}"
            )
        else:
            print(
                f"{result.get('status', 'ignored')} ({result.get('reason')}): "
                f"{result.get('project')}#{result.get('pr')} {result.get('action')}"
            )
        return 0
    if args.pr_command == "has-work":
        if args.repo:
            repos = [("repo", args.repo)]
        elif args.project:
            project = org.project(args.project)
            if project is None:
                raise ConfigError(
                    f"unknown project {args.project!r}; known: {', '.join(sorted(org.projects)) or '(none)'}"
                )
            if not project.pr_triage:
                conn.close()
                if args.json:
                    _json_out(
                        {
                            "work": False,
                            "repos": [],
                            "project": project.slug,
                            "out_of_scope": True,
                        }
                    )
                else:
                    print(f"{project.slug}: not PR-triaged (pr_triage=false)")
                return 1
            if not project.repo:
                raise ConfigError(f"project {args.project!r} has no repo configured")
            repos = [(project.slug, project.repo)]
        elif args.lead:
            # A lead's scheduled tick runs once per site: it may only see projects
            # owned by the caller's site. An office-owned project (e.g. upstream-app)
            # is still registered at home for maintenance reads, but triage there
            # belongs to the office tick.
            site = location.load(settings).name
            now = datetime.now(timezone.utc)
            repos = [
                (project.slug, project.repo)
                for project in org.projects.values()
                if project.lead == args.lead and project.repo
                and routing.owner_at(org, project, now=now) in (None, site)
            ]
        else:
            raise ConfigError("has-work needs --project, --lead or --repo")
        if getattr(args, "skip_queued", False):
            if not args.lead:
                raise ConfigError("--skip-queued needs --lead")
            busy = pr_events.in_flight_triage(
                conn, args.lead, projects={slug for slug, _ in repos}
            )
            if busy is not None:
                conn.close()
                if args.json:
                    _json_out(
                        {
                            "work": False,
                            "repos": [],
                            "lead": args.lead,
                            "skipped": "in-flight-triage",
                            "triage": {
                                "id": busy["id"],
                                "state": busy["state"],
                                "subject": busy["subject"],
                                "project": busy["project"],
                            },
                        }
                    )
                else:
                    print(
                        f"{args.lead}: {busy['state']} triage task {busy['id']} "
                        "already in flight; skipping"
                    )
                return 1
        results = []
        try:
            for slug, repo in repos:
                prs = _open_prs(repo)
                results.append({"project": slug, "repo": repo, "open": len(prs), "prs": prs})
        finally:
            conn.close()
        work = any(item["open"] for item in results)
        if args.json:
            _json_out({"work": work, "repos": results})
        else:
            for item in results:
                print(f"{item['project']}: {item['open']} open PR(s) in {item['repo']}")
        return 0 if work else 1

    project = org.project(args.project) if args.project else None
    if args.project and project is None:
        raise ConfigError(f"unknown project {args.project!r}; known: {', '.join(sorted(org.projects)) or '(none)'}")
    if args.pr_command == "status":
        project = _status_project(org, project, args.repo)
        # Report the resolved slug, so --repo and --project yield the same payload.
        args.project = project.slug
        # _status_project matched --repo case/suffix-insensitively; use the
        # registry spelling so the gh -R argument, the JSON ``repo`` and the W6
        # cap check all agree instead of passing a form gh cannot resolve.
        args.repo = project.repo
    if args.pr_command == "status" and not project.pr_triage:
        conn.close()
        if args.json:
            _json_out({"project": project.slug, "repo": None, "prs": [], "out_of_scope": True})
        else:
            print(f"{project.slug}: not PR-triaged (pr_triage=false)")
        return 0
    repo = args.repo or (project.repo if project else None)
    if not repo:
        raise ConfigError("provide --repo or configure repo for the project")
    if args.pr_command == "tests":
        try:
            pr = _gh_json(["pr", "view", str(args.number), "-R", repo, "--json", "number,title,files"])
        finally:
            conn.close()
        plan = pr_test_plan(pr[0] if pr else {})
        if args.json:
            _json_out({"repo": repo, "number": args.number, **plan})
        else:
            print(f"#{args.number} {_short(pr[0].get('title') if pr else '', 60)}")
            print(f"scope: {plan['scope']} ({plan['reason']})")
            print(plan["command"])
        return 0
    if args.pr_command == "overlap":
        numbers = [int(number) for number in getattr(args, "numbers", []) or []]
        entries, skipped = overlap_entries(repo, numbers, getattr(args, "limit", 50))
        pairs = overlap.find_pairs(entries)
        conn.close()
        if args.json:
            payload = {
                "repo": repo,
                "project": args.project,
                "advisory": True,
                "prs": [
                    {
                        "number": entry["number"],
                        "title": entry["title"],
                        "branch": entry["branch"],
                        "url": entry["url"],
                        "changed_paths": sorted(entry["paths"]),
                    }
                    for entry in entries
                ],
                "pairs": pairs,
            }
            if skipped:
                payload["skipped"] = skipped
            if pairs:
                payload["warnings"] = overlap.pair_warnings(pairs)
            _json_out(payload)
            return 0
        if skipped:
            print(f"warning: could not read PR(s) {', '.join(f'#{n}' for n in skipped)}", file=sys.stderr)
        if not pairs:
            print(f"no overlapping pull requests in {repo}")
            return 0
        table = [
            [
                f"#{pair['prs'][0]} #{pair['prs'][1]}",
                " <> ".join(_short(branch, 30) for branch in pair["branches"]),
                ", ".join(pair["shared_paths"]),
                pair["recommendation"],
            ]
            for pair in pairs
        ]
        print(_table(table, ["prs", "branches", "shared paths", "recommendation"]))
        print("\nadvisory only: overlapping PRs never block a merge or change pr status readiness")
        return 0

    policy = dict(project.merge_policy or DEFAULT_MERGE_POLICY)

    fetch = settings.get_bool("AGENTS_CHECKOUT_FETCH", True)
    # Policy is read from the org checkout that owns system/config/org.json; the
    # checkout block describes the project's own tree.
    policy_stale = checkout_guard.inspect_policy(settings.home, fetch=fetch)
    checkout_root, checkout_fallback = _checkout_root(project, settings)
    stale = policy_stale if checkout_root == settings.home else checkout_guard.inspect(checkout_root, fetch=fetch)

    raw, checks_source = fetch_prs(repo, args)
    overlap_map: dict = {}
    if args.pr_command == "status" and len(raw) > 1:
        entries = [
            {
                "number": pr.get("number"),
                "title": pr.get("title") or "",
                "url": pr.get("url") or "",
                "paths": fetch_pr_paths(repo, pr.get("number")),
            }
            for pr in raw
            if pr.get("number") is not None
        ]
        overlap_map = overlap.find_overlaps(entries)
    equivalence_cache: dict = {}
    rows = []
    for pr in raw:
        ready, reasons = evaluate_pr(pr, policy)
        author = (pr.get("author") or {}).get("login") or "?"
        verdict, verdict_sha = review_verdict_detail(pr)
        # A PR that replays content already in the base branch is not ready:
        # merging it is a no-op at best and duplicate bookkeeping at worst.
        # Skipped when the declared checkout is absent (checkout_fallback), so
        # a stale fallback tree can never produce a false equivalence.
        equivalent_state, equivalent_of = equivalence.STATE_UNKNOWN, []
        if args.pr_command == "status" and checkout_fallback is None:
            base_branch = pr.get("baseRefName") or ""
            head_branch = pr.get("headRefName") or ""
            equivalent_state, equivalent_of = equivalence.state_for_pr(
                checkout_root,
                base_refs=(f"origin/{base_branch}" if base_branch else None, base_branch),
                head_refs=(
                    pr.get("headRefOid"),
                    head_branch,
                    f"origin/{head_branch}" if head_branch else None,
                ),
                history_cache=equivalence_cache,
            )
        if equivalent_state == equivalence.STATE_EQUIVALENT and equivalent_of:
            ready = False
            reasons = [*reasons, f"already merged as {equivalent_of[0]} (patch-id match)"]
        rows.append(
            {
                "number": pr.get("number"),
                "title": pr.get("title") or "",
                "author": author,
                "branch": pr.get("headRefName") or "",
                "base": pr.get("baseRefName") or "",
                "draft": bool(pr.get("isDraft")),
                "mergeable": (pr.get("mergeable") or "").upper() or "UNKNOWN",
                "checks": rollup_state(pr.get("statusCheckRollup")),
                "checks_advisory": not policy.get("require_ci", False),
                "checks_source": checks_source,
                "review": (pr.get("reviewDecision") or "").upper() or "NONE",
                "review_verdict": verdict,
                "review_verdict_sha": verdict_sha,
                "review_verdict_head": verdict_head_state(pr),
                "ready": ready,
                "reasons": reasons,
                "merge_content_state": equivalent_state,
                "already_merged_equivalent": equivalent_state == equivalence.STATE_EQUIVALENT,
                "equivalent_of": equivalent_of,
                "url": pr.get("url") or "",
                "updated_at": pr.get("updatedAt") or "",
                "overlaps": overlap_map.get(pr.get("number"), []),
            }
        )
    if (
        args.pr_command == "status"
        and project is not None
        and getattr(args, "state", "open") == "open"
    ):
        # P3: a local open-PR snapshot for prompt preflight (best effort, no
        # error escapes into pr status output).
        pr_cache.write_project_summary(settings, project.slug, repo, rows)
    conn.close()

    # W6: the rolling org-tooling merge count, so the cap is read not judged.
    tooling_cap = (
        _org_tooling_cap(
            settings, org, _org_repo(org), refresh=getattr(args, "refresh", False)
        )
        if args.pr_command == "status"
        else None
    )

    warnings = []
    if checkout_fallback:
        warnings.append(checkout_fallback)
    warnings += list((stale or {}).get("warnings", []))
    if stale is not policy_stale:
        project_warning = checkout_guard.behind_warning(stale, path=checkout_root)
        if project_warning:
            warnings.append(project_warning)
        if policy_stale is not None:
            warnings += [warning for warning in policy_stale.get("warnings", []) if warning not in warnings]
    warnings += overlap.warnings(overlap_map)
    if args.json:
        payload = {
            "repo": repo,
            "project": args.project,
            "policy": policy,
            "checks_source": checks_source,
            "prs": rows,
        }
        if stale is not None or checkout_fallback:
            checkout_payload = {
                "path": str(checkout_root),
                "declared_path": project.path if project is not None else None,
                "declared_site": project.site if project is not None else None,
                "fallback": checkout_fallback is not None,
                "fallback_reason": checkout_fallback,
            }
            if stale is not None:
                checkout_payload.update(
                    {
                        "branch": stale["branch"],
                        "head": stale["head"],
                        "origin_main": stale["origin_main"],
                        "behind": stale["behind"],
                        "ahead": stale["ahead"],
                        # config_differs always describes the org policy checkout
                        # (settings.home), even when the reported tree is a project.
                        "config_differs": bool((policy_stale or {}).get("config_differs")),
                    }
                )
            payload["checkout"] = checkout_payload
        if warnings:
            payload["warnings"] = warnings
        if tooling_cap is not None:
            payload["org_tooling"] = tooling_cap
        _json_out(payload)
        return 0
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if not rows:
        print(f"no open pull requests in {repo}")
        if tooling_cap is not None:
            print(org_cap.render_line(tooling_cap))
        return 0
    table = [
        [
            f"#{row['number']}",
            _short(row["title"], 46),
            row["author"],
            row["checks"],
            row["review"].lower(),
            "yes" if row["ready"] else "no",
            ", ".join(row["reasons"]),
            ", ".join(f"#{item['number']}" for item in row["overlaps"]),
        ]
        for row in rows
    ]
    ready = [row for row in rows if row["ready"]]
    detailed_lines = [
        _table(table, ["pr", "title", "author", "checks", "review", "ready", "blocked by", "overlaps"])
    ]
    if policy.get("require_ci", False):
        detailed_lines.append("\nchecks are required for this project: readiness needs a green Actions run on the head SHA")
    else:
        detailed_lines.append("\nchecks are advisory for this project; readiness needs local test evidence in the PR body")
    if checks_source != "rollup":
        detailed_lines.append(f"\nchecks source: {checks_source} (statusCheckRollup unreadable; using Actions runs on head SHA)")
    detailed_lines.append(f"\n{len(ready)}/{len(rows)} ready under policy: {json.dumps(policy, ensure_ascii=False)}")
    for row in ready:
        detailed_lines.append(f"  ready: #{row['number']} {row['title']} ({row['url']})")
    for row in rows:
        if row["already_merged_equivalent"]:
            detailed_lines.append(
                f"  already merged: #{row['number']} patch-id matches "
                f"{', '.join(row['equivalent_of'])} in {row['base']}"
            )
    if tooling_cap is not None:
        detailed_lines.append(org_cap.render_line(tooling_cap))
    detailed = "\n".join(detailed_lines)
    if concise.enabled(args):
        compact_lines = [
            concise.line(
                [
                    f"#{row['number']}",
                    "ready" if row["ready"] else "blocked",
                    concise.short(row["title"], 50),
                    row["branch"],
                    row["checks"],
                    row["review"].lower(),
                    "; ".join(row["reasons"]),
                    ",".join(f"#{item['number']}" for item in row["overlaps"]),
                ]
            )
            for row in rows
        ]
        compact_lines.append(
            concise.record(
                ready=len(ready),
                total=len(rows),
                policy=json.dumps(policy, ensure_ascii=False),
                repo=repo,
            )
        )
        compact_lines.append(concise.hint(f"./agentsctl pr status --repo {repo} --full"))
        compact = "\n".join(compact_lines)
        concise.record_call("pr", detailed, compact, args=args, concise_mode=True)
        print(compact)
    else:
        concise.record_call("pr", detailed, detailed, args=args, concise_mode=False)
        print(detailed)
    return 0


def _branch_repo(args) -> Path:
    if getattr(args, "repo", None):
        return Path(args.repo)
    return Path(_settings(args).home)


def _branch_census(args) -> branch_store.Census:
    try:
        return branch_store.census(
            _branch_repo(args),
            args.base,
            workers=getattr(args, "workers", branch_store.DEFAULT_WORKERS),
        )
    except branch_store.BranchError as exc:
        raise ConfigError(str(exc)) from exc


def _branch_summary_table(summary: dict) -> str:
    headers = ["role", "total", *branch_store.VERDICTS, "held", "safe_unheld"]
    rows = []
    for role in sorted(summary["by_role"]):
        bucket = summary["by_role"][role]
        verdicts = bucket["verdicts"]
        rows.append(
            [
                role,
                str(sum(verdicts.values())),
                *[str(verdicts[name]) for name in branch_store.VERDICTS],
                str(bucket["held"]),
                str(
                    sum(
                        verdicts[name] for name in branch_store.SAFE_VERDICTS
                    )
                ),
            ]
        )
    rows.append(
        [
            "ALL",
            str(summary["total"]),
            *[str(summary["by_verdict"][name]) for name in branch_store.VERDICTS],
            str(summary["held"]),
            str(summary["safe_unheld"]),
        ]
    )
    return _table(rows, headers)


def cmd_branch(args) -> int:
    """Census local ``agent/**`` refs, or prune the provably-safe unheld set."""
    census = _branch_census(args)
    roles = args.role or []
    # The census counts every ref, held ones included: hiding them is exactly
    # the reporting gap that let this pile grow.
    report = census.as_dict(roles=roles)
    if args.branch_command == "census":
        if args.json:
            _json_out(report)
            return 0
        print(f"repo {census.repo}  base {census.base} ({census.base_sha[:7]})")
        print(
            f"{report['summary']['total']} local agent/** ref(s); "
            f"{report['summary']['held']} registered to a worktree (held)"
        )
        print()
        print(_branch_summary_table(report["summary"]))
        unique = report["unique"]
        if unique:
            limit = args.limit if args.limit and args.limit > 0 else len(unique)
            print()
            print(f"unique (need an owner verdict): {len(unique)}")
            for row in unique[:limit]:
                print(f"  {row['ref']}  {row['sha'][:8]}  ahead={row['ahead']}")
            if limit < len(unique):
                print(f"  ... {len(unique) - limit} more")
        return 0

    rows = census.select(roles, safe_only=True, held=False)
    result = branch_store.prune(census.repo, rows, apply=bool(args.apply))
    payload = {
        **report,
        **result,
        "dry_run": not args.apply,
        "plan_count": len(rows),
    }
    if args.json:
        _json_out(payload)
    else:
        verb = "deleted" if args.apply else "would delete"
        print(
            f"{verb} {len(result['deleted'])} of {len(rows)} safe unheld ref(s) "
            f"in {census.repo} against base {census.base} ({census.base_sha[:7]})"
        )
        print(_branch_summary_table(report["summary"]))
        limit = args.limit if args.limit and args.limit > 0 else 60
        for row in result["deleted"][:limit]:
            print(f"  {row['ref']}  {row['sha'][:8]}  {row['verdict']}")
        if limit < len(result["deleted"]):
            print(f"  ... {len(result['deleted']) - limit} more (use --json for the full list)")
        if result["refused"]:
            print()
            print(f"refused {len(result['refused'])} ref(s):")
            for row in result["refused"][:10]:
                print(f"  {row['ref']}: {row['reason']}")
        if not args.apply:
            print()
            print("dry run: nothing deleted; pass --apply to delete the plan above")
    return 0


def cmd_branch_stale(args) -> int:
    """Audit remote ``origin`` heads and delete only proven-safe ``agent/*`` refs.

    Read-only by default: lists every remote head with its evidence class and
    action. ``--apply`` deletes only ``delete-*`` classes with
    ``git push origin --delete`` (never a force-push, never a history rewrite).
    """
    settings = _settings(args)
    repo = Path(args.repo).expanduser() if getattr(args, "repo", None) else Path(settings.home)
    try:
        result = branch_hygiene.hygiene(
            repo,
            remote=args.remote,
            base=args.base,
            repo_slug=getattr(args, "repo_slug", None),
            apply=bool(args.apply),
        )
    except branch_hygiene.HygieneError as exc:
        raise ConfigError(str(exc)) from exc
    if args.json:
        _json_out(result)
        return 0
    verb = "deleted" if args.apply else "would delete"
    print(
        f"audited {result['summary']['heads']} remote head(s) on {result['repo']} "
        f"({result['remote']}/{result['base']} {result['base_sha'][:7]})"
    )
    print(f"{verb} {result['summary']['to_delete']}; retained {result['summary']['retained']}")
    for note in result.get("notes") or []:
        print(f"note: {note}")
    rows = result["deleted"] if args.apply else [
        row for row in result["heads"] if row.get("delete")
    ]
    if not rows:
        print("nothing to delete")
    else:
        print()
        print("deleted:" if args.apply else "plan:")
        for row in rows:
            print(f"  {row['ref']}  {row['sha'][:8]}  {row['action']}  {row['detail']}")
    kept = [row for row in result["heads"] if not row.get("delete")]
    if kept:
        print()
        print("retained:")
        for row in kept:
            print(f"  {row['ref']}  {row['sha'][:8]}  {row['action']}  {row['detail']}")
    if result["refused"]:
        print()
        print("refused:")
        for row in result["refused"][:20]:
            print(f"  {row['ref']}: {row['reason']}")
    return 0


def cmd_worktree(args) -> int:
    settings, org, conn, _ = _open(args)
    command = args.worktree_command

    if command == "inventory":
        repo = worktree_store.repo_root(Path(args.repo).expanduser() if args.repo else settings.home)
        if repo is None:
            raise RuntimeError(f"not a git repository: {args.repo or settings.home}")
        roots = [Path(item).expanduser() for item in args.root] or worktree_store.default_inventory_roots(repo)
        report = worktree_store.inventory(repo, roots, args.match)
        if args.json:
            _json_out(report)
        else:
            table = [
                [
                    entry["kind"],
                    _short(entry["branch"] or "(detached)", 32),
                    entry["head"],
                    str(entry["dirty"]),
                    str(entry["stashes"]),
                    str(len(entry["matches"])),
                    entry["path"],
                ]
                for entry in report["entries"]
            ]
            print(_table(table, ["kind", "branch", "head", "dirty", "stash", "matches", "path"]))
            summary = report["summary"]
            print()
            print(
                f"{summary['total']} checkouts: {summary['worktrees']} worktree, "
                f"{summary['clones']} clone; {summary['dirty']} dirty; "
                f"{summary['with_matches']} with matches"
            )
        conn.close()
        return 0

    if command == "report":
        repo = worktree_store.repo_root(
            Path(args.repo).expanduser() if args.repo else settings.home
        )
        if repo is None:
            raise RuntimeError(f"not a git repository: {args.repo or settings.home}")
        report = worktree_store.sweep_report(settings, org, repo=repo, conn=conn)
        if args.json:
            _json_out(report)
        else:
            table = [
                [
                    entry["age_bucket"],
                    entry["agent"],
                    entry["project"] or "-",
                    entry["scope"],
                    str(entry["bytes"]),
                    "yes" if entry["live"] else "no",
                    entry["path"],
                ]
                for entry in report["entries"]
            ]
            print(
                _table(
                    table,
                    ["age", "agent", "project", "scope", "bytes", "live", "path"],
                )
            )
            print()
            age_rows = [
                [age, str(row["count"]), str(row["bytes"])]
                for age, row in report["by_age"].items()
            ]
            print(_table(age_rows, ["age", "count", "bytes"]))
            print()
            agent_rows = [
                [agent, str(row["count"]), str(row["bytes"]), str(row["live"])]
                for agent, row in sorted(report["by_agent"].items())
            ]
            print(_table(agent_rows, ["agent", "count", "bytes", "live"]))
            summary = report["summary"]
            print()
            print(
                f"dry run: {summary['worktrees']} worktrees, {summary['bytes']} bytes; "
                f"{summary['live']} live; nothing removed"
            )
        conn.close()
        return 0

    if command == "scrub-clones":
        repo = worktree_store.repo_root(Path(args.repo).expanduser() if args.repo else settings.home)
        if repo is None:
            raise RuntimeError(f"not a git repository: {args.repo or settings.home}")
        if args.root:
            roots = [Path(item).expanduser() for item in args.root]
        elif args.all_agents:
            roots = worktree_store.default_inventory_roots(repo)
        else:
            agent = (args.agent or settings.get("AGENTS_AGENT") or "main").strip()
            roots = worktree_store.owner_roots(repo, agent)
        if getattr(args, "shared", False):
            shared = worktree_store.shared_root(repo)
            if shared.is_dir() and shared not in roots:
                roots = [*roots, shared]
        report = worktree_store.scrub_clones(
            repo,
            roots,
            quarantine=Path(args.quarantine).expanduser() if args.quarantine else None,
            apply=args.apply,
            remote=not args.no_remote,
        )
        if args.json:
            _json_out(report)
        else:
            table = [
                [
                    row["verdict"],
                    row["name"],
                    (row["head"] or "")[:10],
                    str(row["dirty"]),
                    (row.get("origin_ref") or (row["refs"][0] if row.get("refs") else ""))[:40],
                ]
                for row in report["rows"]
            ]
            print(_table(table, ["verdict", "clone", "head", "dirty", "proving ref"]))
            summary = report["summary"]
            print()
            print(
                f"{summary['scanned']} clones: {summary['reachable']} reachable, "
                f"{summary['bundled']} bundle, {summary['skipped_dirty']} skip-dirty, "
                f"{summary['failed']} failed; {summary['removed']} removed"
            )
            print(f"quarantine: {report['quarantine']}")
            guard = report["origin_guard"]
            if not guard["repo_origin"]:
                print(f"origin guard: repo has no origin; clones must match {guard['expected'][0]}")
            if not args.apply:
                print()
                print("dry run: nothing removed; pass --apply to bundle and delete")
        conn.close()
        return 0

    if command == "list":
        clauses = ["worktree IS NOT NULL"]
        params: list = []
        if args.project:
            clauses.append("project = ?")
            params.append(args.project)
        rows = conn.execute(
            f"SELECT id, state, recipient, project, subject, branch, worktree, updated_at "
            f"FROM messages WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC",
            params,
        ).fetchall()
        if args.json:
            _json_out([{**db.row_to_dict(row), "exists": Path(row["worktree"]).is_dir()} for row in rows])
        else:
            table = [
                [
                    row["id"],
                    row["state"],
                    row["recipient"],
                    _short(row["branch"] or "", 34),
                    "yes" if Path(row["worktree"]).is_dir() else "MISSING",
                    str(row["worktree"]),
                ]
                for row in rows
            ]
            print(_table(table, ["message", "state", "agent", "branch", "exists", "path"]))
        conn.close()
        return 0

    if command == "remove":
        row = conn.execute("SELECT * FROM messages WHERE id = ? OR id LIKE ?", (args.id, args.id + "%")).fetchone()
        if row is None:
            raise LookupError(f"message not found: {args.id}")
        if not row["worktree"]:
            raise RuntimeError(f"message {row['id']} has no worktree")
        project = org.project(row["project"])
        repo = None
        if project is not None and project.path:
            repo = worktree_store.repo_root(project.workdir(settings.home) or settings.home)
        if repo is None:
            raise RuntimeError(f"cannot resolve repository for project {row['project']!r}")
        if args.queue:
            item = cleanup_store.request(
                settings,
                row["worktree"],
                repo=repo,
                branch=row["branch"],
                delete_branch=args.branch,
                expect_tip=args.expect_tip,
                message_id=row["id"],
                reason="agentsctl worktree remove --queue",
                discard_dirty=args.discard_dirty,
            )
            db.audit(conn, "human", "worktree.queued", row["id"], {"branch": row["branch"], "path": row["worktree"]})
            print(f"queued removal of {row['worktree']} (branch {row['branch'] or '-'}): {item['request_file']}")
            conn.close()
            return 0
        try:
            worktree_store.remove(repo, Path(row["worktree"]), row["branch"], delete_branch=args.branch)
        except worktree_store.WorktreeError as exc:
            if not cleanup_store.sandbox_blocked(str(exc)):
                raise
            item = cleanup_store.request(
                settings,
                row["worktree"],
                repo=repo,
                branch=row["branch"],
                delete_branch=args.branch,
                expect_tip=args.expect_tip,
                message_id=row["id"],
                reason=f"sandbox blocked worktree removal: {exc}",
                discard_dirty=args.discard_dirty,
            )
            db.audit(conn, "human", "worktree.queued", row["id"], {"branch": row["branch"], "path": row["worktree"], "error": str(exc)})
            print(
                f"queued removal of {row['worktree']} (branch {row['branch'] or '-'}): {item['request_file']}"
            )
            print("the sandbox cannot write .git/worktrees; the supervisor performs it between runs")
            conn.close()
            return 0
        conn.execute(
            "UPDATE messages SET worktree = NULL, branch = NULL, updated_at = ? WHERE id = ?",
            (db.iso(), row["id"]),
        )
        db.audit(conn, "human", "worktree.removed", row["id"], {"branch": row["branch"], "path": row["worktree"]})
        print(f"removed worktree {row['worktree']} (branch {row['branch'] or '-'})")
        conn.close()
        return 0

    if command in ("request", "requests"):
        if command == "requests":
            items = cleanup_store.load(settings)
            if args.status:
                items = [item for item in items if item.get("status") == args.status]
            if args.json:
                _json_out(items)
            else:
                rows = [
                    [
                        item.get("status", "-"),
                        (item.get("requested_at") or "-")[:19],
                        item.get("requested_by") or "-",
                        _short(item.get("branch") or "-", 34),
                        item.get("path", "-"),
                        _short(item.get("detail") or "", 48),
                    ]
                    for item in items
                ]
                print(_table(rows, ["status", "requested", "by", "branch", "path", "detail"]))
                counts = {name: sum(1 for item in items if item.get("status") == name) for name in cleanup_store.STATUSES}
                print(" ".join(f"{name}={count}" for name, count in counts.items()))
            conn.close()
            return 0
        if not args.path:
            raise ConfigError("worktree request needs --path")
        item = cleanup_store.request(
            settings,
            args.path,
            repo=args.repo,
            branch=args.branch,
            delete_branch=args.delete_branch,
            expect_tip=args.expect_tip,
            by=args.by,
            reason=args.reason,
            discard_dirty=args.discard_dirty,
        )
        db.audit(conn, args.by or "human", "worktree.queued", item["path"], {"branch": item.get("branch"), "request": item["request_file"]})
        if args.json:
            _json_out(item)
        else:
            print(f"queued {item['path']} (branch {item.get('branch') or '-'}): {item['request_file']}")
            print("the supervisor performs the removal between runs, outside the run sandbox")
        conn.close()
        return 0

    if command == "ensure":
        project = org.project(args.project)
        if project is None:
            raise ConfigError(
                f"unknown project {args.project!r}; known: {', '.join(sorted(org.projects)) or '(none)'}"
            )
        if not project.path:
            raise ConfigError(f"project {args.project!r} has no path configured")
        repo = worktree_store.repo_root(project.workdir(settings.home) or settings.home)
        if repo is None:
            raise ConfigError(f"project {args.project!r} path is not a git repository")
        branch = args.branch or f"agent/{args.agent or 'main'}/bootstrap"
        path = worktree_store.root_dir(settings, project, repo) / branch.replace("/", "-")
        if path.is_dir() and worktree_store._registered(repo, path):
            print(f"worktree exists: {path} (branch {branch})")
            conn.close()
            return 0
        path.parent.mkdir(parents=True, exist_ok=True)
        if worktree_store.branch_exists(repo, branch):
            completed = worktree_store.git(repo, ["worktree", "add", str(path), branch])
        else:
            base = args.base or project.worktree_base or "HEAD"
            if worktree_store.git(repo, ["rev-parse", "--verify", base]).returncode != 0:
                raise ConfigError(f"base ref does not exist: {base}")
            completed = worktree_store.git(repo, ["worktree", "add", "-b", branch, str(path), base])
        if completed.returncode != 0:
            raise ConfigError(completed.stderr.strip() or "git worktree add failed")
        worktree_store.ensure_git_identity(path)
        db.audit(conn, args.agent or "main", "worktree.ensured", None, {"project": project.slug, "branch": branch, "path": str(path)})
        print(f"worktree ready: {path} (branch {branch})")
        conn.close()
        return 0

    if command == "private":
        owner = args.agent or "ops"
        try:
            info = worktree_store.private(settings, owner, args.task, base=args.base)
        except worktree_store.WorktreeError as exc:
            raise ConfigError(str(exc)) from exc
        worktree_store.record_active_run(conn, owner, info.path, info.branch)
        verb = "created" if info.created else "exists"
        if info.mode == "clone":
            reason = (
                "org repo is shallow, so no shared-objects clone"
                if info.clone_kind == "plain"
                else ".git/worktrees is read-only here"
            )
            print(f"worktree {verb}: {info.path} (branch {info.branch}) [clone: {reason}]")
        else:
            print(f"worktree {verb}: {info.path} (branch {info.branch})")
        conn.close()
        return 0

    if command == "sweep":
        linger = None
        if getattr(args, "linger_seconds", None) is not None:
            linger = max(0, int(args.linger_seconds))
        report = worktree_store.sweep_completed(
            conn,
            settings,
            org,
            linger_seconds=linger,
            limit=int(getattr(args, "limit", 0) or 0),
            dry_run=bool(getattr(args, "dry_run", False)),
            discard_dirty=bool(getattr(args, "discard_dirty", False)),
            keep_branches=bool(getattr(args, "keep_branches", False)),
            project=getattr(args, "project", None),
        )
        if getattr(args, "json", False):
            _json_out(report)
        else:
            if not report["items"]:
                print(
                    f"no terminal worktrees to sweep "
                    f"({report['live_skipped']} live skipped, {report['lingered']} lingered)"
                )
            for item in report["items"]:
                extra = f" reclaimed={item.get('reclaimed_bytes', 0)}B" if item.get("reclaimed_bytes") else ""
                print(f"{item['action']}: {item['path']} [{item['state']}]{extra}")
            verb = "would queue" if report.get("queue_preview") else "queued"
            print(
                f"{verb} {report.get('queue_preview', report['queued'])} removal(s); "
                f"purged build output from {report['purged']} worktree(s) "
                f"({report['purged_bytes']} B); {report['dirty_kept']} dirty kept"
            )
        if not getattr(args, "dry_run", False):
            db.audit(conn, args.by or "ops", "worktree.swept", None, {
                key: value for key, value in report.items() if key != "items"
            })
        conn.close()
        return 0

    if command == "prune" and getattr(args, "merged", False):
        try:
            age = (
                worktree_store.parse_age(args.older_than)
                if args.older_than
                else timedelta(days=args.days)
            )
        except worktree_store.WorktreeError as exc:
            raise ConfigError(str(exc)) from exc
        apply = bool(args.apply) and not args.dry_run
        repo = worktree_store.repo_root(settings.home) or settings.home
        report = worktree_store.prune_private(repo, age, apply=apply, agent=args.agent)
        queued = []
        if apply:
            # The run sandbox cannot write .git/worktrees; hand those to the
            # supervisor instead of reporting them as plain skips.
            for item in report["skipped"]:
                if not cleanup_store.sandbox_blocked(item.get("reason")):
                    continue
                queued.append(
                    cleanup_store.request(
                        settings,
                        item["path"],
                        repo=report["repo"],
                        branch=item["branch"],
                        delete_branch=bool(args.branch),
                        reason=f"sandbox blocked prune: {item.get('reason', '')}",
                    )
                )
        for item in report["pruned"]:
            db.audit(
                conn,
                args.agent or "ops",
                "worktree.pruned",
                item["path"],
                {
                    "branch": item["branch"],
                    "pr": item["pr"],
                    "merge_sha": item["merge_sha"],
                    "age_days": item["age_days"],
                    "agent": item["agent"],
                    "task": item["task"],
                },
            )
        if args.json:
            _json_out(report)
        else:
            rows = [
                [
                    item["status"],
                    f"{item['age_days']}d",
                    item["branch"] or "-",
                    f"#{item['pr']}" if item["pr"] else "-",
                    (item["merge_sha"] or "-")[:8],
                    str(Path(item["path"]).relative_to(report["repo"])),
                    item["reason"],
                ]
                for item in report["candidates"]
            ]
            print(
                _table(
                    rows,
                    ["status", "age", "branch", "pr", "merge", "path", "note"],
                )
            )
            count = len(report["pruned"]) if apply else len(report["prunable"])
            verb = "pruned" if apply else "would prune"
            print(
                f"{verb} {count} of {len(report['candidates'])} private worktree(s) "
                f"older than {worktree_store.format_age(age)} in {report['repo']}"
            )
            if queued:
                print(
                    f"queued {len(queued)} of them for the supervisor (sandbox cannot write .git/worktrees)"
                )
        conn.close()
        return 0

    if command == "prune":
        cutoff = db.iso(db.utcnow() - timedelta(days=args.days))
        rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE worktree IS NOT NULL AND updated_at < ?
              AND state IN ('done', 'needs_input', 'dead', 'failed', 'cancelled')
            ORDER BY updated_at
            """,
            (cutoff,),
        ).fetchall()
        removed = 0
        queued = 0
        for row in rows:
            project = org.project(row["project"])
            repo = None
            if project is not None and project.path:
                repo = worktree_store.repo_root(project.workdir(settings.home) or settings.home)
            if repo is None:
                continue
            if args.dry_run:
                print(f"would remove {row['worktree']} ({row['branch'] or '-'})")
                removed += 1
                continue
            try:
                worktree_store.remove(repo, Path(row["worktree"]), row["branch"], delete_branch=args.branch)
            except worktree_store.WorktreeError as exc:
                if cleanup_store.sandbox_blocked(str(exc)):
                    cleanup_store.request(
                        settings,
                        row["worktree"],
                        repo=repo,
                        branch=row["branch"],
                        delete_branch=args.branch,
                        message_id=row["id"],
                        reason=f"sandbox blocked worktree prune: {exc}",
                    )
                    print(f"queued {row['id']} for the supervisor", file=sys.stderr)
                    queued += 1
                else:
                    print(f"skip {row['id']}: {exc}", file=sys.stderr)
                continue
            conn.execute(
                "UPDATE messages SET worktree = NULL, branch = NULL, updated_at = ? WHERE id = ?",
                (db.iso(), row["id"]),
            )
            removed += 1
        print(f"{'would remove' if args.dry_run else 'removed'} {removed} worktree(s)")
        if queued:
            print(f"queued {queued} for the supervisor (sandbox cannot write .git/worktrees)")
        conn.close()
        return 0

    raise ConfigError(f"unknown worktree command: {command}")


def cmd_memory(args) -> int:
    settings, org, conn, _ = _open(args)
    command = args.memory_command

    if command == "garden":
        profiles = {
            name: candidate.profile_dir(settings.home)
            for name, candidate in org.agents.items()
            if args.agent is None or name == args.agent
        }
        if args.agent is not None and args.agent not in profiles:
            raise ConfigError(f"unknown agent {args.agent}; known: {', '.join(org.agents)}")
        report = memory_store.garden(
            conn,
            settings.home,
            profiles,
            min_agents=args.min_agents,
            dry_run=args.dry_run,
            journal_digest_days=int((org.memory or {}).get("journal_digest_days", 0)),
            journal_rotate_days=int(
                (org.memory or {}).get(
                    "journal_rotate_days", memory_store.JOURNAL_ROTATE_DAYS
                )
            ),
        )
        if not args.dry_run:
            db.audit(conn, args.agent or "memory-gardener", "memory.garden", None, report)
        if args.json:
            _json_out(report)
        elif args.dry_run:
            print(
                f"dry run: would scan {report['scanned']} fact(s), merge "
                f"{report['merged_keys']} duplicate key(s), delete {report['deleted']} row(s), "
                f"promote {len(report['promoted'])} shared fact(s), compact "
                f"{report['compacted']} markdown line(s), rotate "
                f"{report['rotation']['rotated']} journal day(s)"
            )
            for item in report["promoted"]:
                print(f"  promote: {item['key']} (from {', '.join(item['agents'])})")
        else:
            print(
                f"scanned {report['scanned']} fact(s); merged {report['merged_keys']} duplicate "
                f"key(s), deleted {report['deleted']} row(s), promoted {len(report['promoted'])} "
                f"shared fact(s), compacted {report['compacted']} markdown line(s), "
                f"rotated {report['rotation']['rotated']} journal day(s) to gzip "
                f"({report['rotation']['bytes_before']} -> {report['rotation']['bytes_after']} B)"
            )
            for item in report["promoted"]:
                print(f"  promote: {item['key']} (from {', '.join(item['agents'])})")
        for warning in report["warnings"]:
            where = warning.get("path") or f"{warning.get('rows')} rows"
            print(f"  warning: {warning['kind']} {where} > {warning['limit']}")
        conn.close()
        return 0

    agent = org.agent(args.agent)
    profile = agent.profile_dir(settings.home)

    if command == "search":
        results = memory_store.search(
            conn,
            settings.home,
            profile,
            agent.name,
            args.query,
            limit=args.limit,
            scope=args.scope,
            digest_days=int((org.memory or {}).get("journal_digest_days", 0)),
        )
        if any(org.shadow_stage(name) for name in shadow.MEMORY_STAGES):
            shadow.record_memory_search(
                settings.home,
                agent.name,
                results,
                source="memory_search",
            )
        if args.json:
            _json_out(results)
        else:
            used = concise.enabled(args)
            detailed = memory_store.render_search(results, concise_mode=False)
            compact = memory_store.render_search(results, concise_mode=used)
            concise.record_call(
                "memory", detailed, compact, args=args, conn=conn, concise_mode=used
            )
            print(compact)

    elif command == "write":
        shape_error = memory_store.fact_shape_error(args.key, args.value)
        if shape_error:
            raise ConfigError(shape_error)
        scope, owner = memory_store.normalize_scope(args.scope, agent.name)
        try:
            expires_at = memory_store.normalize_expires_at(args.expires_at)
        except ValueError as exc:
            raise ConfigError(str(exc))
        if args.ttl_days is not None:
            if expires_at is not None:
                raise ConfigError("use either --expires-at or --ttl-days, not both")
            if args.ttl_days < 1:
                raise ConfigError("--ttl-days must be at least 1")
            expires_at = memory_store.expires_after_days(args.ttl_days)
        expiry_supplied = args.expires_at is not None or args.ttl_days is not None
        if expires_at is None and not expiry_supplied:
            expires_at = memory_store.default_expires_at(args.key)
            if expires_at is None:
                expires_at = memory_store.status_default_expires_at(args.key)
        memory_store.upsert(
            conn,
            scope=scope,
            owner=owner,
            key=args.key,
            value=args.value,
            confidence=args.confidence,
            source_message="cli",
            expires_at=expires_at,
            default_expiry=not expiry_supplied,
        )
        memory_store.append_fact(settings.home, scope, profile, args.key, args.value, source="cli")
        suffix = f" (expires {expires_at})" if expires_at else ""
        print(f"wrote {scope} memory: {args.key}{suffix}")

    elif command == "forget":
        try:
            report = memory_store.forget(
                conn,
                settings.home,
                profile,
                agent.name,
                args.key,
                scope=args.scope,
            )
        except ValueError as exc:
            raise ConfigError(str(exc))
        if args.json:
            _json_out(report)
        elif not report["deleted"] and not report["removed_lines"]:
            print(memory_store.unknown_fact(args.key), file=sys.stderr)
            conn.close()
            return 1
        else:
            print(
                f"forgot {report['scope']} memory: {report['key']} "
                f"({report['deleted']} row(s), {report['removed_lines']} markdown line(s))"
            )

    elif command == "note":
        text = " ".join(args.text).strip()
        path = memory_store.journal_append(profile, memory_store.journal_note_entry(text), source="cli")
        print(f"journaled to {path}")

    elif command == "context":
        items = memory_store.select_context(
            conn,
            settings.home,
            profile,
            agent.name,
            args.query,
            limit=args.limit,
            char_limit=args.chars,
            digest_days=int((org.memory or {}).get("journal_digest_days", 0)),
            journal_limit=prompt_blocks._context_journal_limit(org),
        )
        if args.json:
            _json_out(items)
        elif not items:
            print("no context selected")
        else:
            for item in items:
                print(item["display"])

    elif command == "keys":
        items = memory_store.fact_index(conn, settings.home, profile, agent.name, limit=args.limit)
        if args.json:
            _json_out(items)
        else:
            used = concise.enabled(args)
            detailed = memory_store.render_keys(items, concise_mode=False)
            compact = memory_store.render_keys(items, concise_mode=used)
            concise.record_call(
                "memory", detailed, compact, args=args, conn=conn, concise_mode=used
            )
            print(compact)

    elif command == "page":
        item = memory_store.page(
            conn, settings.home, profile, agent.name, args.key, max_chars=args.max_chars
        )
        if item is None:
            print(
                memory_store.unknown_fact(args.key),
                file=sys.stderr,
            )
            conn.close()
            return 1
        if args.json:
            _json_out(item)
        else:
            print(item["value"])

    elif command == "facts":
        text = memory_store.read_facts(settings.home, args.scope, profile)
        print(text.rstrip() or "(no facts)")

    elif command == "state":
        if args.set_focus is None and not args.add_loop and not args.close_loop and not args.json:
            state = memory_store.read_state(profile)
            _json_out(state)
        else:
            state = memory_store.update_state(
                profile,
                current_focus=args.set_focus,
                add_loops=args.add_loop,
                close_loops=args.close_loop,
                agent=agent.name,
            )
            _json_out(state)
    else:  # pragma: no cover - argparse enforces the choices
        raise ConfigError(f"unknown memory command: {command}")

    conn.close()
    return 0


def cmd_artifact(args) -> int:
    settings, _org, conn, _ = _open(args)
    command = args.artifact_command
    try:
        if command == "add":
            meta = artifacts.add(
                settings.home,
                source=args.source,
                artifact_type=args.type,
                title=args.title,
                prompt=args.prompt or "",
                tool=args.tool or "",
                command=args.command or "",
                requester=args.requester or "",
                retention=args.retention,
                thumbnail=args.thumbnail,
                slug=args.slug,
                artifact_id=args.id,
            )
            if args.json:
                _json_out({key: meta.get(key) for key in (
                    "id", "slug", "title", "type", "mime", "created_at", "sha256", "size",
                    "retention", "expires_at", "files", "tool",
                )})
            else:
                print(f"{meta['id']}  {meta['type']}  {meta['size']} bytes  sha256={meta['sha256']}")
                print(meta["_dir"])
        elif command == "list":
            payload = artifacts.list_artifacts(
                settings.home, limit=args.limit, cursor=args.cursor, artifact_type=args.type, query=args.q
            )
            if args.json:
                _json_out(payload)
            else:
                rows = [
                    [item["id"], item["type"], str(item["size"]), item["created_at"], item["title"][:50]]
                    for item in payload["items"]
                ]
                print(_table(rows, ["id", "type", "bytes", "created", "title"]))
                print(f"{payload['counts']['total']} artifact(s); next={payload['next'] or '-'}")
        elif command == "show":
            _json_out(artifacts.detail(settings.home, args.id))
            return 0
        elif command == "annotate":
            meta = artifacts.annotate(
                settings.home,
                args.id,
                tool=args.tool,
                command=args.command,
                thumbnail=args.thumbnail,
            )
            if args.json:
                _json_out({key: meta.get(key) for key in (
                    "id", "tool", "command", "thumbnail", "sha256", "size", "annotated_at",
                )})
            else:
                print(
                    f"{meta['id']}  tool={meta['tool'] or '-'}  "
                    f"command={meta['command'] or '-'}  "
                    f"thumbnail={meta.get('thumbnail') or '-'}  "
                    f"annotated_at={meta['annotated_at']}"
                )
        elif command == "deliver":
            try:
                result = artifacts.deliver(
                    conn,
                    settings,
                    args.id,
                    to=[item.strip() for item in (args.to or "").split(",") if item.strip()] or None,
                    ticket=args.ticket,
                    agent=args.agent,
                )
            except artifacts.ArtifactError as exc:
                print(f"[BLOCKED] {args.ticket or args.id} {exc}")
                return 1
            if args.json:
                _json_out(result)
            else:
                print(
                    f"queued {result['outbox_id']} ({result['mode']}; "
                    f"attachments={','.join(result['attachments']) or 'none'})"
                )
        elif command == "prune":
            report = artifacts.prune(
                settings.home, conn, budget=args.budget, dry_run=args.dry_run
            )
            if args.json:
                _json_out(report)
            else:
                verb = "would remove" if args.dry_run else "removed"
                print(
                    f"{verb} {len(report['removed'])} artifact(s), freed {report['freed']} bytes; "
                    f"{report['remaining_bytes']}/{report['budget']} bytes retained"
                )
        else:  # pragma: no cover - argparse guards this
            raise ConfigError(f"unknown artifact command: {command}")
    except artifacts.ArtifactError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_prune(args) -> int:
    settings, _org, conn, _ = _open(args)
    days = args.days if args.days is not None else settings.retention_days
    if days <= 0:
        print("retention is disabled (set AGENTS_RETENTION_DAYS or pass --days)", file=sys.stderr)
        conn.close()
        return 2
    report = retention.prune(
        conn,
        settings,
        days=days,
        events_days=args.events_days if args.events_days is not None else settings.events_retention_days,
        transcripts_days=(
            args.transcripts_days
            if args.transcripts_days is not None
            else settings.transcripts_retention_days
        ),
        dry_run=args.dry_run,
        vacuum=args.vacuum,
        protected=gc_store.protected_paths(conn, settings)[0],
    )
    report["artifacts"] = artifacts.prune(
        settings.home, conn, dry_run=args.dry_run
    )
    if not args.dry_run:
        db.audit(conn, "cli", "retention.prune", None, report)
    if args.json:
        _json_out(report)
    else:
        verb = "would remove" if args.dry_run else "removed"
        print(
            f"{verb} {report['messages']} message(s), {report['runs']} run(s), "
            f"{report['events']} event(s), {report['events_expired']} expired event(s), "
            f"{report['events_noise']} historical delta event(s), "
            f"{report['steering']} steering row(s), "
            f"{report['audit']} audit row(s), {report['email']} email mapping(s), "
            f"{report['files']} file(s) ({report['bytes'] / 1024:.1f} KiB) "
            f"older than {report['cutoff']} (events {report['events_days']}d, "
            f"transcripts {report['transcripts_days']}d); "
            f"{len(report['skipped'])} live/referenced path(s) skipped"
        )
        snapshot_report = report.get("snapshots") or {}
        if snapshot_report:
            print(
                f"snapshots: {verb} {snapshot_report['snapshots']} snapshot(s), "
                f"{snapshot_report['files']} file(s) "
                f"({snapshot_report['bytes'] / 1024:.1f} KiB)"
            )
        cli_report = report.get("cli_versions") or {}
        if cli_report.get("root"):
            planned = cli_report.get("would_remove") or []
            changed = cli_report.get("removed") or []
            count = len(planned) if args.dry_run else len(changed)
            freed = cli_report.get("would_free_bytes" if args.dry_run else "freed_bytes", 0)
            print(
                f"  cli versions: kept {len(cli_report.get('kept') or [])} "
                f"({', '.join(cli_report.get('kept') or []) or 'none'}); "
                f"{verb} {count} version(s) ({freed / (1024 * 1024):.1f} MiB)"
            )
            for warning in cli_report.get("warnings") or []:
                print(f"  warning: {warning}")
            for error in cli_report.get("errors") or []:
                print(f"  error: {error}", file=sys.stderr)
        artifact_report = report["artifacts"]
        print(
            f"  artifacts: {len(artifact_report['removed'])} removed, "
            f"{artifact_report['freed']} bytes freed, "
            f"{artifact_report['remaining_bytes']}/{artifact_report['budget']} retained"
        )
        for error in report["errors"]:
            print(f"  error: {error}", file=sys.stderr)
        if args.vacuum and not args.dry_run:
            print("database vacuumed")
    conn.close()
    return 0


def cmd_gc(args) -> int:
    """Report or reclaim runtime evidence, refusing anything still referenced."""
    settings, _org, conn, _ = _open(args)
    # ``--list`` is a reporting mode: it never deletes, even without ``--dry-run``.
    dry_run = bool(args.dry_run or args.list)
    report = gc_store.collect(
        conn,
        settings,
        dry_run=dry_run,
        open_refs=args.offline_refs if args.offline_refs else None,
    )
    if not dry_run:
        db.audit(conn, "cli", "retention.gc", None, {
            "total_bytes": report["total_bytes"],
            "categories": report["categories"],
            "skipped_count": report["skipped_count"],
        })
    if args.json:
        _json_out(report)
    else:
        verb = "would reclaim" if dry_run else "reclaimed"
        rows = [
            [
                name,
                _human_bytes(bucket["bytes"]),
                str(bucket["files"]),
                str(bucket["removed"]),
            ]
            for name, bucket in report["categories"].items()
        ]
        rows.append(["total", _human_bytes(report["total_bytes"]), str(report["total_files"]), ""])
        print(f"{verb} {_human_bytes(report['total_bytes'])} across {report['total_files']} item(s)")
        print(_table(rows, ["category", "bytes", "items", "removed"]))
        reasons: dict[str, int] = {}
        for item in report["skipped"]:
            reasons[item["reason"]] = reasons.get(item["reason"], 0) + 1
        if reasons:
            print("skipped: " + ", ".join(f"{name}={count}" for name, count in sorted(reasons.items())))
        if args.list:
            items = [
                [
                    item["path"],
                    item["category"],
                    _human_bytes(item["bytes"]),
                    f"{item['age_days']:.1f}",
                    item["reason"],
                ]
                for item in report["would_remove"]
            ]
            print()
            print(f"would remove {len(items)} item(s):")
            print(_table(items, ["path", "category", "bytes", "age_days", "reason"]))
        for error in report["errors"]:
            print(f"  error: {error}", file=sys.stderr)
    conn.close()
    return 0


def _human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def cmd_disk(args) -> int:
    """Report disk health/growth, temp/cache file hotspots or reclaim the trigram cache."""
    from . import diskhygiene, diskmon

    if args.disk_command == "space":
        settings = _settings(args)
        report = diskmon.space_report(settings)
        if args.json:
            _json_out(report)
        else:
            print(f"disk space: {report.get('status')} - {diskmon.describe_space(report)}")
        return 0 if report.get("ok") or report.get("status") == "warn" else 1
    if args.disk_command == "growth":
        settings = _settings(args)
        report = diskmon.growth_report(settings, force=args.force)
        if args.json:
            _json_out(report)
        else:
            print(f"disk growth: {report.get('status')} - {diskmon.describe_growth(report)}")
            for row in report.get("anomalies", []):
                print(
                    f"  anomaly {row['name']}: {diskmon._human_bytes(float(row['bytes']))}"
                    f" delta={diskmon._human_bytes(float(row.get('delta_bytes') or 0))}"
                )
            for row in report.get("top", []):
                print(f"  top {row['name']}: {diskmon._human_bytes(float(row['bytes']))}")
        return 0 if report.get("ok") else 1
    max_bytes = max(1, args.max_file_mib) * diskhygiene.MIB
    if args.disk_command == "prune":
        result = diskhygiene.prune(
            apply=args.apply, max_bytes=max_bytes, stale_hours=args.stale_hours
        )
        if args.json:
            _json_out(result)
        else:
            verb = "reclaimed" if args.apply else "would reclaim"
            print(
                f"{verb} {_human_bytes(result['reclaimed_bytes'])} from {result['index']}"
            )
            for item in result["removed"]:
                label = "removed" if args.apply else "dry-run"
                print(
                    f"  {label} {_human_bytes(item['bytes'])} "
                    f"{item['path']} ({item['reason']})"
                )
            for item in result["kept"]:
                print(
                    f"  kept {_human_bytes(item['bytes'])} "
                    f"{item['path']} ({item['reason']})"
                )
        return 0
    report = diskhygiene.scan(args.root or None, max_bytes=max_bytes)
    if args.json:
        _json_out(report)
    else:
        print(f"scanned {', '.join(report['roots'])}; cap {_human_bytes(max_bytes)}")
        if report["count"]:
            print(
                f"{report['count']} file(s) at or above the cap, "
                f"{_human_bytes(report['total_bytes'])} total"
            )
            for item in report["files"]:
                print(f"  {_human_bytes(item['bytes'])}  {item['mtime']}  {item['path']}")
        else:
            print("no hotspot files")
        for error in report["errors"]:
            print(f"  error: {error}", file=sys.stderr)
    return 0


def cmd_backup(args) -> int:
    settings = _settings(args)
    command = args.backup_command
    if command == "create":
        result = backup.create(
            settings, destination=Path(args.out) if args.out else None
        )
        if args.json:
            _json_out(result)
        else:
            print(
                f"backup written: {result['path']} "
                f"({result['files']} file(s), {result['bytes'] / 1024:.1f} KiB)"
            )
    elif command == "list":
        result = backup.list_backups(settings)
        if args.json:
            _json_out(result)
        elif not result:
            print("(no backups)")
        else:
            for item in result:
                print(f"{mbt.mbt_stamp(item['created_at'])}  {item['bytes'] / 1024:8.1f} KiB  {item['path']}")
    elif command == "restore":
        archive = Path(args.archive)
        if args.in_place:
            result = backup.restore_in_place(settings, archive, force=args.force)
        else:
            if not args.target:
                raise ConfigError("restore needs --target DIR or --in-place")
            result = backup.extract(archive, Path(args.target))
        if args.json:
            _json_out(result)
        else:
            print(f"restored {result.get('files', '')} file(s) -> {result.get('target', settings.home)}")
    elif command == "check":
        result = backup_area.check(
            settings,
            max_age_hours=args.max_age_hours,
            project=args.project,
            root_override=args.root,
        )
        if args.json:
            _json_out(result)
        else:
            print(f"backup root: {result['root']} (max age {result['max_age_hours']:g}h)")
            if not result["exists"]:
                print(f"  ({result.get('reason', 'backup root missing')})")
            elif not result["projects"]:
                print("  (no project backups)")
            for row in result["projects"]:
                latest = row.get("latest")
                if not latest:
                    print(f"  {row['project']:<24} MISSING  no backups")
                    continue
                state = "FRESH" if latest["fresh"] else "STALE"
                print(
                    f"  {row['project']:<24} {state:<6} {latest['age_hours']:7.1f}h  "
                    f"{latest['bytes'] / 1048576:9.1f} MiB  {latest['name']}"
                )
        return 0 if result["ok"] else 1
    elif command == "prune":
        result = backup_area.prune(
            settings,
            project=args.project,
            keep=args.keep,
            apply=args.apply,
            root_override=args.root,
        )
        if args.json:
            _json_out(result)
        else:
            mode = "APPLIED" if result["apply"] else "DRY-RUN"
            print(f"backup prune {mode}: root={result['root']} keep={result['keep']}")
            verb = "removed" if result["apply"] else "would remove"
            for row in result["projects"]:
                for entry in row["removed"]:
                    print(
                        f"  {verb} [{row['project']}] {entry['name']} "
                        f"({entry['bytes'] / 1048576:.1f} MiB, {entry['reason']})"
                    )
            suffix = "" if result["apply"] else " (dry-run; pass --apply to delete)"
            print(f"{result['removed']} entr(ies), {result['bytes_removed'] / 1048576:.1f} MiB{suffix}")
            for error in result["errors"]:
                print(f"  error: {error}", file=sys.stderr)
        return 0 if not result["errors"] else 1
    elif command == "put":
        result = backup_area.put(
            settings,
            args.project,
            args.source,
            name=args.name,
            move=args.move,
            keep=args.keep,
            dry_run=args.dry_run,
            root_override=args.root,
        )
        if args.json:
            _json_out(result)
        else:
            mode = "would store" if result["dry_run"] else "stored"
            print(f"{mode}: {result['destination']} (project {result['project']})")
            pruned = result.get("pruned") or {}
            if pruned:
                print(f"  pruned {pruned.get('removed', 0)} entr(ies), "
                      f"{pruned.get('bytes_removed', 0) / 1048576:.1f} MiB")
        return 0 if not result.get("errors") else 1
    elif command == "migrate":
        result = backup_area.migrate(settings, apply=args.apply, root_override=args.root)
        if args.json:
            _json_out(result)
        else:
            mode = "APPLIED" if result["apply"] else "DRY-RUN"
            print(f"backup migrate {mode}: root={result['root']}")
            for action in result["actions"]:
                if action["action"] == "adopt_directory":
                    print(
                        f"  {action['action']} [{action['project']}] {action['source']} -> "
                        f"{action['target']} ({action['entries']} entr(ies), "
                        f"{action['bytes'] / 1048576:.1f} MiB)"
                    )
                else:
                    print(
                        f"  {action['action']} [{action['project']}] {action['source']} -> "
                        f"{action['target']}"
                    )
            for error in result["errors"]:
                print(f"  error: {error}", file=sys.stderr)
        return 0 if not result["errors"] else 1
    else:  # pragma: no cover - argparse enforces the choices
        raise ConfigError(f"unknown backup command: {command}")
    return 0


def _resolve_recipients(settings, values: list[str]) -> list[str]:
    """Expand ``--to office``/``--to web`` the way ``outbox send`` always has.

    Resolution lives in :mod:`outbox` so every enqueue path shares it.
    """
    return outbox.resolve_recipients(settings, values)


def cmd_location(args) -> int:
    settings = _settings(args)
    info = location.describe(settings)
    if args.json:
        _json_out(info)
        return 0 if info.get("configured") else 1
    if not info.get("configured"):
        print(f"invalid location: {info.get('error')}", file=sys.stderr)
        return 1
    print(f"location: {info['location']}")
    print(f"hostname: {info['hostname']}")
    print(f"address: {info['address'] or '(not configured)'}")
    if info["peers"]:
        for name, address in info["peers"].items():
            print(f"peer: {name} -> {address}")
    else:
        print("peers: (none configured; set AGENTS_LOCATION_PEERS=name=address@example.com)")
    return 0


def cmd_notify(args) -> int:
    settings = _settings(args)
    command = args.notify_command
    if command == "status":
        info = notifier.describe(settings)
        if args.json:
            _json_out(info)
        else:
            print(f"configured: {'yes' if info['configured'] else 'no'}")
            if info["missing"]:
                print(f"missing: {', '.join(info['missing'])}")
            if info["configured"]:
                print(f"host: {info['host']}:{info['port']}")
                print(f"sender: {info['sender']}")
                print(f"recipients: {', '.join(info['recipients'])}")
                print(f"events: {', '.join(info['events'])}")
    elif command == "test":
        ok = notifier.notify(
            settings,
            "report",
            "agentsctl notification test",
            "This is a test notification from agentsctl.\n",
            force=True,
        )
        if args.json:
            _json_out({"sent": ok})
        else:
            print("sent" if ok else "not sent (configure SMTP or check the log)")
        return 0 if ok else 1
    else:  # pragma: no cover - argparse enforces the choices
        raise ConfigError(f"unknown notify command: {command}")
    return 0


def cmd_outbox(args) -> int:
    settings, org, conn, mailbox = _open(args)
    command = args.outbox_command
    try:
        if command == "list":
            items = outbox.list_items(conn, status=args.status, limit=args.limit)
            if args.json:
                _json_out([item.__dict__ for item in items])
            else:
                rows = [
                    [
                        item.id,
                        item.status,
                        item.kind,
                        item.transport,
                        item.agent,
                        item.subject[:60],
                        str(item.attempts),
                    ]
                    for item in items
                ]
                detailed = _table(
                    rows, ["id", "status", "kind", "transport", "agent", "subject", "tries"]
                )
                if concise.enabled(args):
                    compact_lines = [
                        concise.line(
                            [
                                item.id,
                                item.status,
                                item.kind,
                                item.transport,
                                item.agent,
                                concise.short(item.subject, 60),
                                str(item.attempts),
                            ]
                        )
                        for item in items
                    ]
                    compact = "\n".join(compact_lines) if compact_lines else "(empty)"
                    concise.record_call("outbox", detailed, compact, args=args, conn=conn, concise_mode=True)
                    print(compact)
                else:
                    concise.record_call("outbox", detailed, detailed, args=args, conn=conn, concise_mode=False)
                    print(detailed)
        elif command == "send":
            agent = (args.agent or settings.get("AGENTS_AGENT") or "main").strip()
            if agent not in org.agents:
                raise ConfigError(f"unknown agent: {agent}")
            body = args.body
            if args.body_file:
                body = Path(args.body_file).read_text(encoding="utf-8")
            if not (body or "").strip():
                raise ConfigError("message body is required (--body or --body-file)")
            transport = (getattr(args, "transport", None) or "email").strip().lower()
            if transport not in ("email", "tailscale"):
                raise ConfigError(f"unknown transport {transport!r}")
            to = [item.strip() for item in (args.to or "").split(",") if item.strip()]
            if transport == "email":
                to = _resolve_recipients(settings, to)
            root_id = None
            in_reply_to = args.in_reply_to
            references = [args.in_reply_to] if args.in_reply_to else None
            if args.reply_to:
                parent = conn.execute(
                    "SELECT root_id FROM messages WHERE id = ?", (args.reply_to,)
                ).fetchone()
                if parent is None:
                    raise ConfigError(f"reply target not found: {args.reply_to}")
                root_id = parent["root_id"] or args.reply_to
                if not in_reply_to:
                    # Thread on the mail that carried the parent message so the
                    # reply lands in the recipient's client as a real reply.
                    sent = conn.execute(
                        "SELECT message_id FROM email_messages "
                        "WHERE agent_message_id = ? ORDER BY created_at DESC LIMIT 1",
                        (args.reply_to,),
                    ).fetchone()
                    if sent is not None:
                        in_reply_to = sent["message_id"]
                        references = [in_reply_to]
            attachments = [item.strip() for item in (getattr(args, "attach", None) or []) if item.strip()]
            try:
                item = outbox.enqueue(
                    conn,
                    settings,
                    kind="reply",
                    agent=agent,
                    subject=args.subject,
                    body=body,
                    to=to or None,
                    agent_message_id=args.reply_to,
                    root_id=root_id,
                    in_reply_to=in_reply_to,
                    references=references,
                    attachments=attachments,
                    transport=transport,
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
            if item is None:
                if transport == "tailscale":
                    raise ConfigError("could not queue tailscale message (check --to peer)")
                raise ConfigError("email is not configured (AGENTS_SMTP_HOST / AGENTS_EMAIL_TO)")
            lint = outbox.lint_subject(args.subject)
            if args.json:
                payload = dict(item.__dict__)
                payload["subject_lint"] = lint
                _json_out(payload)
            else:
                print(f"queued {item.id} -> {', '.join(item.recipients)} (delivered by the supervisor)")
                if not lint["ok"]:
                    print("subject lint: " + "; ".join(lint["reasons"]), file=sys.stderr)
        elif command == "retry":
            item = outbox.retry(conn, settings, args.id)
            if item is None:
                print(f"outbox item not found: {args.id}", file=sys.stderr)
                return 1
            print(f"requeued {item.id}")
        elif command == "cancel":
            if not outbox.cancel(conn, args.id):
                print(f"cannot cancel {args.id} (missing or already sent)", file=sys.stderr)
                return 1
            print(f"cancelled {args.id}")
        elif command == "drain":
            result = outbox.drain(conn, settings, limit=args.limit)
            if args.json:
                _json_out(result)
            else:
                print(f"sent={result['sent']} failed={result['failed']}")
        elif command == "loopback":
            if args.loopback_command == "status":
                loopback_grace = loopback_store.configured_grace(settings)
                report = loopback_store.status(
                    conn,
                    grace_minutes=loopback_grace,
                    configured_peers=loopback_store.configured_peer_addresses(settings),
                )
                loopback_store.alert_stale(
                    conn,
                    settings,
                    mailbox=mailbox,
                    agents=list(org.agents),
                    org=org,
                    grace_minutes=loopback_grace,
                )
                if args.json:
                    _json_out(report)
                else:
                    rows = [
                        [
                            item["peer"],
                            item["last_sent"] or "-",
                            item["last_received"] or "-",
                            "healthy" if item["healthy"] else "stale",
                        ]
                        for item in report["peers"]
                    ]
                    print(_table(rows, ["peer", "last sent", "last received", "round trip"]))
                    if not rows:
                        print("no loopback peers recorded yet")
                return 0
            if not args.to:
                raise ConfigError("outbox loopback needs --to <peer name or address> (or `loopback status`)")
            try:
                result = loopback_store.send_ping(
                    conn,
                    settings,
                    args.to,
                    agent=(args.agent or settings.get("AGENTS_AGENT") or "ops").strip(),
                )
            except loopback_store.LoopbackError as exc:
                raise ConfigError(str(exc)) from exc
            if args.json:
                _json_out(result)
            else:
                print(f"queued loopback ping {result['outbox_id']} -> {result['peer']} (delivered by the supervisor)")
        elif command == "status":
            info = outbox.describe(settings)
            counts = {
                row["status"]: row["n"]
                for row in conn.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status")
            }
            by_transport: dict[str, dict[str, int]] = {}
            for row in conn.execute(
                "SELECT transport, status, COUNT(*) AS n FROM outbox GROUP BY transport, status"
            ):
                by_transport.setdefault(row["transport"] or "email", {})[row["status"]] = row["n"]
            info["counts"] = counts
            info["transports"] = by_transport
            info["tailscale"] = tailscale.describe(settings, conn)
            if args.json:
                _json_out(info)
            else:
                print(f"configured: {'yes' if info['configured'] else 'no'}")
                print(f"default recipients: {', '.join(info['default_recipients']) or '(none)'}")
                print(f"queue: {counts or '(empty)'}")
                if by_transport:
                    print(
                        "transports: "
                        + ", ".join(
                            f"{name}={sum(statuses.values())}"
                            for name, statuses in sorted(by_transport.items())
                        )
                    )
                peer_info = info["tailscale"]
                if peer_info.get("enabled"):
                    peers = ", ".join(
                        f"{item['name']}={item['address']}:{item['port']}"
                        for item in peer_info.get("peers") or []
                    ) or "(none)"
                    print(f"tailscale: {peer_info.get('bind')}:{peer_info.get('port')} peers={peers}")
                    queued = (peer_info.get("outbox") or {}).get("queued_tailscale") or []
                    if queued:
                        print(f"tailscale queued: {len(queued)} (visible; never silently dropped)")
                        for item in queued:
                            print(
                                f"  {item['id']} -> {item['peer']} attempts={item['attempts']} "
                                f"next={item['next_attempt_at'] or '-'} error={item['error'] or '-'}"
                            )
                else:
                    print("tailscale: off")
        else:  # pragma: no cover - argparse enforces the choices
            raise ConfigError(f"unknown outbox command: {command}")
    finally:
        conn.close()
    return 0


def cmd_metrics(args) -> int:
    settings, org, conn, _ = _open(args)
    reconcile = None
    try:
        selected_project = metrics.project_filter(getattr(args, "project", None))
        if (
            selected_project is not None
            and selected_project != metrics.UNTAGGED_PROJECT
            and selected_project not in org.projects
        ):
            known = ", ".join(sorted(org.projects)) or "(none)"
            print(
                f"error: unknown project {getattr(args, 'project')!r}; known: {known}"
                f" (registry: {settings.org_config_path})",
                file=sys.stderr,
            )
            return 2
        metrics.configure_peak_window(getattr(org, "peak_window", None))
        data = metrics_router.snapshot(
            conn,
            home=settings.home,
            days=args.days,
            schedules=args.schedules,
            project=selected_project,
        )
        if getattr(args, "reconcile_tool_failures", False):
            run_ids = metrics.scoped_run_ids(conn, data["since"], selected_project)
            reconcile = metrics.tool_failure_reconciliation(
                conn, data["since"], run_ids=run_ids
            )
            data["tool_failure_reconciliation"] = reconcile
    finally:
        conn.close()
    # W6: same counter as ``pr status``, so a metrics read answers the cap too.
    tooling_cap = _org_tooling_cap(
        settings, org, _org_repo(org), refresh=getattr(args, "refresh", False)
    )
    if tooling_cap is not None:
        data["org_tooling"] = tooling_cap
    if args.format == "prometheus":
        print(metrics_shared.render_prometheus(data), end="")
        if tooling_cap is not None:
            print(org_cap.render_prometheus(tooling_cap), end="")
        if reconcile is not None:
            for line in metrics.render_tool_failure_reconciliation(reconcile).splitlines():
                print(f"# {line}")
    elif concise.enabled(args):
        compact = metrics.render_concise(data)
        if reconcile is not None:
            compact += "\n" + metrics.render_tool_failure_reconciliation(reconcile)
        detailed = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        concise.record_call("metrics", detailed, compact, args=args, concise_mode=True)
        print(compact)
    elif args.format == "table":
        print(metrics.render_table(data))
        if tooling_cap is not None:
            print()
            print(org_cap.render_line(tooling_cap))
        if reconcile is not None:
            print()
            print(metrics.render_tool_failure_reconciliation(reconcile))
    else:
        _json_out(data)
    return 0


def cmd_metrics_tests(args) -> int:
    """Read-only acceptance metrics for the 2026-11-28 test-runner review."""
    from datetime import datetime, timezone

    settings = _settings(args)
    org = Org.load(settings.org_config_path)
    since = args.since
    until = args.until
    if not until:
        start = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
        until = (start + timedelta(days=args.days)).date().isoformat()
    projects = [
        {"slug": slug, "repo": project.repo}
        for slug, project in org.projects.items()
        if not args.project or slug in args.project
    ]
    # mode=ro is the guarantee: this command never takes a write lock or
    # migrates, so it is safe to run against a live supervisor DB.
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        data = metrics.tests_report(
            conn, since=since, until=until, projects=projects, use_gh=not args.no_gh
        )
    finally:
        conn.close()
    if args.format == "json":
        _json_out(data)
    else:
        print(metrics.render_tests_report(data))
    return 0


def cmd_metrics_thinking_400(args) -> int:
    """Read-only: failed runs that died on the provider thinking-block 400 (SI-113)."""
    settings = _settings(args)
    # mode=ro keeps a measurement safe to run against the live supervisor DB.
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        data = metrics.thinking_400_report(conn, days=args.days)
    finally:
        conn.close()
    if args.format == "json":
        _json_out(data)
    else:
        print(metrics.render_thinking_400(data))
    return 0


def cmd_metrics_verify(args) -> int:
    """Read-only: verify failures in the window, naming attempts=1 run ids (SI-203)."""
    settings = _settings(args)
    # mode=ro keeps a measurement safe to run against the live supervisor DB.
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        data = metrics.verify_failure_report(conn, days=args.days)
    finally:
        conn.close()
    if args.format == "json":
        _json_out(data)
    else:
        print(metrics.render_verify_failures(data))
    return 0


def cmd_metrics_shadow(args) -> int:
    """Read-only: would-change and later-recall report for shadow stages (SI-247)."""
    settings = _settings(args)
    stage = str(getattr(args, "stage", "") or "").strip()
    all_stages = bool(getattr(args, "all", False))
    if not stage and not all_stages:
        print("error: --stage is required", file=sys.stderr)
        return 2
    stages = list(shadow.KNOWN_STAGES) if all_stages else [stage]
    conn = None
    try:
        if settings.db_path.exists():
            conn = sqlite3.connect(
                f"file:{settings.db_path}?mode=ro", uri=True, timeout=5
            )
            conn.row_factory = sqlite3.Row
        reports = [
            metrics.shadow_report(
                settings.home,
                name,
                since=getattr(args, "since", metrics.SHADOW_DEFAULT_SINCE),
                conn=conn,
            )
            for name in stages
        ]
    finally:
        if conn is not None:
            conn.close()
    if getattr(args, "json", False):
        _json_out(reports if all_stages else reports[0])
    else:
        print(
            "\n\n".join(metrics.render_shadow_report(data) for data in reports)
        )
    return 0


def cmd_metrics_budget(args) -> int:
    settings, org, conn, _ = _open(args)
    escalated = None
    try:
        agent = getattr(args, "agent", None)
        result = metrics.budget_check(
            conn,
            schedule=getattr(args, "schedule", None),
            agent=agent,
            max_tokens=args.max_tokens,
            days=args.days,
            warn_at=getattr(args, "warn_at", metrics.DEFAULT_BUDGET_WARN_AT),
            known_agents=set(org.agents) if agent is not None else None,
            override_tokens=getattr(args, "override_tokens", None),
        )
        if getattr(args, "escalate", False) and result.get("band") in {"warning", "over"}:
            override = int(getattr(args, "override_tokens", 0) or result["override_cap"])
            subject, body = metrics.budget_escalation(result, override_tokens=override)
            schedule_id = result.get("schedule")
            sender = agent or next(
                (
                    spec.get("agent", "main")
                    for spec in org.schedules
                    if spec.get("id") == schedule_id
                ),
                "main",
            )
            # One escalation per scope and day: overlapping due slots must not
            # flood the human with the same measured numbers.
            key = (
                f"budget:{result.get('schedule') or result.get('agent')}:"
                f"{result['days']}d:{result['band']}:{db.utcnow().strftime('%Y-%m-%d')}"
            )
            escalated = outbox.enqueue(
                conn,
                settings,
                kind="escalation",
                agent=sender,
                subject=subject,
                body=body,
                idempotency_key=key,
            )
            result["escalation"] = {
                "queued": escalated is not None,
                "item": escalated.id if escalated is not None else None,
                "override_tokens": override,
            }
            if escalated is None:
                print(
                    "warning: budget escalation not queued (email is not configured)",
                    file=sys.stderr,
                )
    finally:
        conn.close()
    if args.json:
        _json_out(result)
    else:
        print(result["reason"])
        print(
            "est. USD ${:.4f} ({} {} basis; informational, tokens remain the cap)".format(
                float(result.get("est_usd", 0.0)),
                result.get("cost_model", metrics.FLASH_MODEL),
                result.get("cost_basis", "off_peak"),
            )
        )
    if result.get("error"):
        return 2
    return 1 if result["over_budget"] else 0


def cmd_metrics_cache(args) -> int:
    """Cache hit ratio per schedule/agent plus top-N miss runs (warn-only)."""
    _settings_obj, org, conn, _ = _open(args)
    try:
        metrics.configure_peak_window(getattr(org, "peak_window", None))
        override = getattr(args, "warn_delta_pp", None)
        data = metrics.cache_attribution(
            conn,
            days=args.days,
            top=args.top,
            warn_delta_pp=override
            if override is not None
            else getattr(org, "cache_hit_warn_delta_pp", None),
            miss_report=getattr(args, "miss_report", False),
        )
    finally:
        conn.close()
    if args.json:
        _json_out(data)
    else:
        print(metrics.render_cache_report(data))
    return 0


def cmd_context_report(args) -> int:
    _settings_obj, _org, conn, _ = _open(args)
    try:
        data = metrics.context_report(
            conn, last=args.last, by_tool=bool(getattr(args, "by_tool", False))
        )
    finally:
        conn.close()
    if args.format == "table":
        print(metrics.render_context_report(data))
    else:
        _json_out(data)
    return 0


def cmd_ctx(args) -> int:
    """Bounded file digest or tail for worker handoffs (SI-035).

    Both verbs are read-only and print at most ``--max-bytes``: the worker cites
    the path and line range instead of re-injecting raw tool output into the
    parent context. A bad path is one stderr line and exit 1, never a traceback.
    """
    command = getattr(args, "ctx_command", None) or "digest"
    path = Path(str(getattr(args, "path", "") or "")).expanduser()
    view_range = None
    raw_range = getattr(args, "view_range", None)
    if command == "digest" and raw_range:
        match = re.fullmatch(r"\s*(\d+)\s*[-:,]\s*(\d+)\s*", str(raw_range))
        if not match:
            print(f"error: invalid view range: {raw_range}", file=sys.stderr)
            return 2
        view_range = (int(match.group(1)), int(match.group(2)))
    try:
        if command == "tail":
            snippet = ctx_store.tail(
                path,
                lines=int(getattr(args, "lines", ctx_store.TAIL_DEFAULT_LINES)),
                max_bytes=int(getattr(args, "max_bytes", ctx_store.TAIL_DEFAULT_BYTES)),
            )
        else:
            snippet = ctx_store.digest(
                path,
                max_bytes=int(getattr(args, "max_bytes", ctx_store.DIGEST_MAX_BYTES)),
                max_lines=int(getattr(args, "max_lines", ctx_store.DIGEST_MAX_LINES)),
                view_range=view_range,
            )
    except FileNotFoundError:
        print(f"error: no such file: {path}", file=sys.stderr)
        return 1
    except IsADirectoryError:
        print(f"error: not a regular file: {path}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: cannot read {path}: {exc.strerror or exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        sys.stdout.write(snippet.to_json())
    else:
        sys.stdout.write(snippet.text)
    return 0


def cmd_tools(args) -> int:
    """Read-only recipe catalog index and advisory handoff lint (SI-050)."""
    command = getattr(args, "tools_command", None) or "index"
    if command == "repeats":
        runtime = getattr(args, "runtime", None) or str(_settings(args).runtime_dir)
        lengths = tuple(
            int(part) for part in str(getattr(args, "lengths", "2,3,4")).split(",") if part.strip()
        ) or repeats_store.DEFAULT_LENGTHS
        payload = repeats_store.mine(
            runtime,
            days=int(getattr(args, "days", repeats_store.DEFAULT_DAYS)),
            min_runs=int(getattr(args, "min_runs", repeats_store.DEFAULT_MIN_RUNS)),
            lengths=lengths,
            top=int(getattr(args, "top", repeats_store.DEFAULT_TOP)),
        )
        if getattr(args, "json", False):
            _json_out(payload)
        else:
            print(repeats_store.render(payload))
        return 0
    try:
        recipes = tools_store.load_recipes(getattr(args, "catalog", None))
    except tools_store.RecipeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if command == "lint":
        report = tools_store.lint_paths(
            list(getattr(args, "path", None) or []), Path.cwd(), recipes=recipes
        )
        if getattr(args, "json", False):
            _json_out(report)
        else:
            print(tools_store.render_lint(report))
        # Advisory: findings never fail the run unless --strict is asked for.
        return 1 if report["findings"] and getattr(args, "strict", False) else 0
    area = getattr(args, "area", None)
    if getattr(args, "json", False):
        payload = tools_store.index_payload(recipes, area)
        _json_out(payload)
    else:
        print(tools_store.render_index(recipes, area))
    return 0


def cmd_corpus(args) -> int:
    """Read-only decision-point corpus extractor for the differential harness."""
    settings = _settings(args)
    runtime = getattr(args, "runtime", None) or str(settings.runtime_dir)
    out = getattr(args, "out", None)
    try:
        manifest = corpus_store.extract(
            runtime,
            out_dir=out,
            days=int(getattr(args, "days", corpus_store.DEFAULT_DAYS)),
        )
    except corpus_store.CorpusError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        _json_out(manifest)
    else:
        print(corpus_store.render(manifest))
    return 0


def cmd_corpus_verify(args) -> int:
    """Run all three differentials over the fresh corpus; fail, never skip."""
    settings = _settings(args)
    runtime = getattr(args, "runtime", None) or str(settings.runtime_dir)
    try:
        now = corpus_harness_store.parse_now(getattr(args, "now", None))
        report = corpus_harness_store.run_harness(
            runtime,
            now=now,
            max_age_days=getattr(args, "max_age_days", None),
        )
    except (corpus_store.CorpusError, corpus_harness_store.HarnessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        _json_out(report)
    else:
        print(corpus_harness_store.render(report))
    return 0 if report["ok"] else 1


def cmd_skills(args) -> int:
    """Lint the shared on-demand skills catalog and its org/SKILLS.md index."""
    settings = _settings(args)
    report = skills_store.lint(settings.home)
    if getattr(args, "json", False):
        _json_out(report)
    else:
        print(skills_store.render(report))
    return 0 if report["ok"] else 1


def cmd_track4(args) -> int:
    """Verify the Track 4 on-week gate (zero-LLM; exit non-zero on drift/pre-eligibility)."""
    settings = _settings(args)
    raw_now = getattr(args, "now", None)
    if raw_now:
        try:
            now = datetime.fromisoformat(str(raw_now).replace("Z", "+00:00"))
        except ValueError as exc:
            print(f"error: invalid --now value: {raw_now!r}", file=sys.stderr)
            return 2
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
    else:
        now = db.utcnow()
    report = track4_onweek.verify(
        settings.home,
        now=now,
        schedules_path=schedule_store.store_path(settings.org_config_path),
        org_config_path=settings.org_config_path,
    )
    if getattr(args, "json", False):
        _json_out(report)
    else:
        print(track4_onweek.render(report))
    return 0 if report["ok"] else 1


def cmd_canary_slot(args) -> int:
    """Gate-day canary quarter-hour slot guard (read-only, zero-LLM)."""
    raw_now = getattr(args, "now", None)
    try:
        now = canary_slot.as_utc(raw_now) if raw_now else canary_slot.utcnow()
    except ValueError as exc:
        print(f"error: invalid --now value: {raw_now!r}: {exc}", file=sys.stderr)
        return 2
    command = getattr(args, "canary_slot_command", None) or "status"
    if command == "clear":
        span = float(getattr(args, "span", 0) or 0)
        overlap = canary_slot.operation_overlap(now, span_seconds=span)
        payload = {
            "ok": overlap is None,
            "command": "clear",
            "span_seconds": span,
            **canary_slot.describe(now),
        }
        if overlap is not None:
            payload["overlap_window_start"] = canary_slot.iso(overlap[0])
            payload["overlap_window_end"] = canary_slot.iso(overlap[1])
        if getattr(args, "json", False):
            _json_out(payload)
        elif overlap is not None:
            print(
                f"canary-slot: guarded window {canary_slot.iso(overlap[0])}.."
                f"{canary_slot.iso(overlap[1])} overlaps [now, now+{span:g}s]; "
                f"gate is pre-close until {canary_slot.CANARY_WINDOW_END}"
            )
        return 0 if overlap is None else 1
    payload = {"command": "status", **canary_slot.describe(now)}
    if getattr(args, "json", False):
        _json_out(payload)
    else:
        state = (
            "guarded"
            if payload["in_guarded_window"]
            else ("pre-close-clear" if payload["active"] else "inactive")
        )
        print(
            f"canary-slot: {state}; now={payload['now']}; "
            f"gate_pre_close_end={canary_slot.CANARY_WINDOW_END}; "
            f"next_window={payload['next_window_start'] or 'none'}.."
            f"{payload['next_window_end'] or 'none'}"
        )
    return 0


def _backlog_path(args) -> Path:
    settings = _settings(args)
    return Path(args.file) if args.file else backlog_store.path_for(settings.home)


def _add_backlog_options(parser, *, subcommand: bool = False, filter_status: bool = True, output: bool = True) -> None:
    """Add the shared backlog options to the main parser or one of its subparsers.

    Subparser copies default to ``argparse.SUPPRESS``: argparse copies the
    subparser namespace over the parent one, so a real default here would
    overwrite ``backlog --file X list`` with the default path.
    """
    default = argparse.SUPPRESS if subcommand else None
    parser.add_argument(
        "--file", default=default, help="backlog markdown file (default: org/SELF-IMPROVEMENT.md)"
    )
    if filter_status:
        parser.add_argument(
            "--status",
            default=default,
            help="comma-separated states to show: "
            + ",".join(backlog_store.STATES)
            + " (`pending` is parked and never picked by the tick)",
        )
    if output:
        parser.add_argument(
            "--format",
            choices=["table", "json", "concise"],
            default=argparse.SUPPRESS if subcommand else None,
            help="output format (default: table; concise when AGENTS_CONCISE=1); --format table restores the detailed table",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS if subcommand else False,
            help="shorthand for --format json",
        )


def cmd_backlog(args) -> int:
    path = _backlog_path(args)
    try:
        items = backlog_store.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"no backlog file at {path}", file=sys.stderr)
        return 1
    except backlog_store.BacklogError as exc:
        print(f"error: backlog: {exc}", file=sys.stderr)
        return 2
    if args.status:
        wanted = {state.strip().lower() for state in args.status.split(",") if state.strip()}
        items = [item for item in items if item["state"] in wanted]
    # Display is newest-first; counts/next_ready stay on file order so the tick
    # still picks the first ready row on disk.
    totals = backlog_store.counts(items)
    upcoming = backlog_store.next_ready(items)
    display_items = backlog_store.newest_first(items)
    if getattr(args, "json", False) or args.format == "json":
        _json_out(
            {
                "path": str(path),
                "counts": totals,
                "next_ready": upcoming,
                "items": display_items,
            }
        )
        return 0
    if not items:
        print("(no backlog items)")
        return 0
    detailed = backlog_store.render_rows(display_items, totals, upcoming, path)
    if concise.enabled(args):
        compact = backlog_store.render_rows(display_items, totals, upcoming, concise_mode=True)
        concise.record_call("backlog", detailed, compact, args=args, concise_mode=True)
        print(compact)
        return 0
    concise.record_call("backlog", detailed, detailed, args=args, concise_mode=False)
    print(detailed)
    return 0


def cmd_backlog_set_status(args) -> int:
    path = _backlog_path(args)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"no backlog file at {path}", file=sys.stderr)
        return 1
    try:
        updated = backlog_store.set_status(text, args.id, args.state, note=args.note)
    except backlog_store.BacklogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if updated != text:
        path.write_text(updated, encoding="utf-8")
    item = next(row for row in backlog_store.parse(updated) if row["id"] == args.id.strip())
    if getattr(args, "json", False):
        _json_out({"path": str(path), "item": item})
    else:
        print(f"{item['id']}: {item['status']}  ({path})")
    return 0


def cmd_backlog_add(args) -> int:
    path = _backlog_path(args)
    settings = _settings(args)
    try:
        refusal = freeze_store.backlog_add_refusal(
            settings.home, allow=bool(getattr(args, "allow_during_freeze", False))
        )
    except freeze_store.FreezeError as exc:
        print(f"error: freeze: {exc}", file=sys.stderr)
        return 2
    if refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"no backlog file at {path}", file=sys.stderr)
        return 1
    repo_home = path.parent.parent if path.parent.name == "org" else settings.home
    try:
        updated = backlog_store.add_item(
            text,
            args.id,
            args.area,
            args.item,
            args.size,
            gate=args.gate,
            note=args.note,
            home=repo_home,
        )
    except backlog_store.BacklogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    path.write_text(updated, encoding="utf-8")
    item = next(row for row in backlog_store.parse(updated) if row["id"] == args.id.strip())
    if getattr(args, "json", False):
        _json_out({"path": str(path), "item": item})
    else:
        print(f"{item['id']}: {item['status']}  ({path})")
    return 0


def cmd_backlog_doctor(args) -> int:
    settings = _settings(args)
    path = Path(args.file) if args.file else backlog_store.path_for(settings.home)
    try:
        items = backlog_store.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"no backlog file at {path}", file=sys.stderr)
        return 1
    except backlog_store.BacklogError as exc:
        message = f"backlog: {exc}"
        if getattr(args, "json", False) or getattr(args, "format", "table") == "json":
            _json_out(
                {
                    "path": str(path),
                    "ok": False,
                    "findings": [],
                    "unchecked": [],
                    "error": message,
                }
            )
        else:
            print(f"error: {message}", file=sys.stderr)
        return 2
    cache: dict[int, str | None] = {}

    def resolve(number: int):
        if number not in cache:
            cache[number] = _gh_pr_state(number, settings.home)
        return cache[number]

    # Verify modules resolve under the checkout that owns the backlog file,
    # so --file pointed at a worktree does not check the shared root.
    repo_home = path.parent.parent if path.parent.name == "org" else settings.home
    report = backlog_store.doctor(items, resolve, home=repo_home)
    findings = report["findings"]
    if getattr(args, "json", False) or getattr(args, "format", "table") == "json":
        _json_out({"path": str(path), "ok": not findings, **report})
    else:
        print(f"{path}\n")
        if not findings:
            print("no backlog drift found")
        else:
            for finding in findings:
                print(finding["message"])
            print(f"\n{len(findings)} finding(s)")
        if report["unchecked"]:
            skipped = ", ".join(f"{row['id']} #{row['pr']}" for row in report["unchecked"])
            print(f"unchecked PR state (gh unavailable or unknown): {skipped}")
    return 1 if findings else 0


def cmd_email(args) -> int:
    settings = _settings(args)
    command = args.email_command
    if command == "status":
        info = email_intake.describe(settings)
        if args.json:
            _json_out(info)
        else:
            print(f"configured: {'yes' if info['configured'] else 'no'}")
            if info.get("missing"):
                print(f"missing: {', '.join(info['missing'])}")
            if info["configured"]:
                print(f"host: {info['host']}:{info['port']}")
                print(f"user: {info['user']}")
                print(f"mailbox: {info['mailbox']} -> {info['processed']}")
                print(f"default agent: {info['default_agent']}")
                print(f"lead agent (replies): {info['lead_agent']}")
                print(f"clerk agent: {info.get('clerk_agent')}")
                print(f"allowed senders: {', '.join(info['allowed_senders']) or '(none)'}")
                print(f"poll: every {info['poll_seconds']}s, max {info['max_per_poll']} per pass")
                print(f"authentication required: {'yes' if info.get('require_auth') else 'no'}")
    elif command == "summary":
        _settings_obj, _org, conn, _ = _open(args)
        try:
            data = email_intake.summary(conn, settings)
        finally:
            conn.close()
        if args.json:
            _json_out(data)
        else:
            print(f"last poll: {data['last_poll'] or '(never)'}")
            print(f"email: {data['email_counts']}")
            print(f"outbox: {data['outbox_counts']}")
            for item in data["recent"][:10]:
                print(f"  [{item['status']}] {item['sender']}: {item['subject']}")
    elif command == "poll":
        _settings_obj, org, conn, mailbox = _open(args)
        try:
            result = email_intake.poll(
                conn,
                settings,
                org,
                mailbox,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        except email_intake.EmailIntakeError as exc:
            conn.close()
            raise ConfigError(str(exc)) from exc
        if not args.dry_run and result.get("scanned"):
            summary = {key: value for key, value in result.items() if key != "items"}
            db.audit(conn, "cli", "email.poll", None, summary)
        if args.json:
            _json_out(result)
        else:
            print(
                f"{'would process' if args.dry_run else 'processed'} {result['scanned']} email(s): "
                f"accepted={result['accepted']} answered={result['answered']} "
                f"rejected={result['rejected']} ignored={result['ignored']} failed={result['failed']}"
            )
            for item in result["items"]:
                target = item.get("target") or "-"
                subject = (item.get("subject") or "")[:70]
                print(f"  [{item['status']}] {target}: {subject}")
        conn.close()
    else:  # pragma: no cover - argparse enforces the choices
        raise ConfigError(f"unknown email command: {command}")
    return 0


def cmd_peer(args) -> int:
    settings = _settings(args)
    command = getattr(args, "peer_command", None) or "status"
    if command == "status":
        conn = db.connect(settings.db_path)
        try:
            db.init_db(conn, fast=True)
            report = tailscale.describe(settings, conn)
        finally:
            conn.close()
        if getattr(args, "json", False):
            _json_out(report)
        else:
            if not report.get("enabled"):
                print("peer transport: off")
            elif report.get("error"):
                print(f"peer transport: invalid ({report['error']})")
            else:
                print(f"bind: {report['bind']}:{report['port']}")
                for item in report["peers"]:
                    secret = "set" if item["secret_set"] else f"missing ({item['secret_env']})"
                    state = "enabled" if item["enabled"] else "disabled"
                    print(f"peer: {item['name']} {item['address']}:{item['port']} {state} secret={secret}")
                queued = (report.get("outbox") or {}).get("queued_tailscale") or []
                for item in queued:
                    print(
                        f"queued: {item['id']} -> {item['peer']} attempts={item['attempts']} "
                        f"error={item['error'] or '-'}"
                    )
        return 0
    if command == "serve":
        if not tailscale.enabled(settings):
            raise ConfigError(
                "tailscale transport is disabled (set AGENTS_TRANSPORT_TAILSCALE=on)"
            )
        _, org, conn, _ = _open(args)
        conn.close()
        return tailscale.serve(settings, org, host=args.host, port=args.port)
    raise ConfigError(f"unknown peer command: {command}")


def cmd_web(args) -> int:
    settings, org, conn, _ = _open(args)
    conn.close()
    from .web import serve

    return serve(settings, org, host=args.host, port=args.port)


def cmd_update(args) -> int:
    settings = _settings(args)
    try:
        report = update_mod.update(settings, strict=args.strict, restart=not args.no_restart)
    except update_mod.UpdateError as exc:
        for path in exc.paths:
            print(f"update: dirty path: {path}", file=sys.stderr)
        print(f"update: {exc}", file=sys.stderr)
        return exc.exit_code
    if getattr(args, "check_cli", False):
        # The pinned CLI builds the provider requests we cannot fix in-repo, so
        # the update tick is where a newer stable release must surface.
        report["copilot_cli"] = update_mod.cli_release_report(
            update_mod.pinned_cli_version(settings.home)
        )
    update_mod.print_report(report, json_output=args.json)
    return 0


def cmd_health(args) -> int:
    """Local health probe: exit 0 healthy, 1 unhealthy, 2 probe error.

    Read-only by default so any uptime monitor can poll it; ``--fix`` applies
    the safe repairs (expected branch, stale pid/lock, panel start/restart).
    """
    settings = _settings(args)
    from . import selfcheck

    if getattr(args, "liveness", False):
        try:
            report = selfcheck.liveness_report(settings)
        except Exception as exc:  # the report must answer with a reason, not a traceback
            print(f"liveness probe error: {exc}", file=sys.stderr)
            return 2
        if getattr(args, "json", False):
            print(json.dumps(report, sort_keys=True))
        else:
            selfcheck.print_liveness(report)
        return 0 if report["ok"] else 1

    fix = bool(getattr(args, "fix", False))
    try:
        report = selfcheck.verify(
            settings,
            fix=fix,
            probe_panel=not getattr(args, "no_panel", False),
            announce=fix,
        )
    except Exception as exc:  # the probe must answer with a reason, not a traceback
        print(f"health probe error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(report, sort_keys=True))
    else:
        selfcheck.print_report(report)
    return 0 if report["ok"] else 1


def cmd_watchdog(args) -> int:
    """Host-side crash-loop detector: inspect, then repair or roll back once.

    Exit 0 when healthy/no action (also while holding after an action), 1 when
    a crash loop was detected and remediated (or a dry run would remediate),
    2 when remediation failed or escalated (including a down-supervisor alert),
    3 when the probe itself errored.
    """
    settings = _settings(args)
    from . import watchdog as watchdog_mod

    try:
        report = watchdog_mod.check_and_remediate(
            settings,
            dry_run=bool(getattr(args, "dry_run", False)),
            allow_rollback=not bool(getattr(args, "no_rollback", False)),
            threshold=getattr(args, "threshold", None),
            window=getattr(args, "window", None),
        )
    except Exception as exc:  # the timer must log a reason, not a traceback
        print(f"watchdog probe error: {exc}", file=sys.stderr)
        return 3
    if getattr(args, "json", False):
        _json_out(report)
    else:
        unit = report.get("unit") or {}
        restarts = f"NRestarts={unit.get('nrestarts')}" if "nrestarts" in unit else "no systemd unit"
        age = report.get("tick_age_s")
        print(f"state:   {report.get('state')}  (cause={report.get('cause')}, "
              f"{restarts}, tick_age={int(age) if age is not None else '?'}s, "
              f"restarts_delta=+{report.get('restart_delta')}, "
              f"crash_markers={report.get('crash_markers')})")
        action = report.get("action")
        if action:
            print(f"action:  {action.get('kind')} ok={action.get('ok')}"
                  f"{' - ' + action['detail'] if action.get('detail') else ''}")
            start = action.get("start")
            if start:
                print(f"start:   ok={start.get('ok')} {start.get('detail') or ''}")
        if report.get("detail"):
            print(f"detail:  {report['detail']}")
    if report.get("state") == "crashloop":
        action = report.get("action") or {}
        if action.get("kind") == "hold":
            return 0
        return 1 if report.get("ok") else 2
    if report.get("alerted"):
        return 2
    return 0


def cmd_panel_drift(args) -> int:
    """Report whether the served panel matches origin/main.

    Exit 0 in sync, 1 drift (the merged page is not live), 2 probe error,
    3 cannot verify (no git checkout / no origin/main).
    """
    settings = _settings(args)
    from . import panel_drift

    try:
        report = panel_drift.check(settings, fetch=not args.no_fetch)
    except Exception as exc:  # a probe must answer with a reason, not a traceback
        print(f"panel-drift probe error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(panel_drift.format_report(report))
    return {"in_sync": 0, "behind": 1}.get(report["status"], 3)


def cmd_restart(args) -> int:
    settings = _settings(args)
    if args.restart_command == "status":
        info = restart_mod.describe(settings)
        if info.get("requested_age_s") is not None:
            info["requested_age"] = restart_mod.format_age(info["requested_age_s"])
        rows = [[key, str(value)] for key, value in info.items()]
        print(_table(rows, ["field", "value"]))
        if info["running"] is True:
            return 0
        # "unknown"/"unknown_due_to_sandbox" (lock held, pid unreadable) must not
        # read as an outage
        return 3 if str(info.get("state", "")).startswith("unknown") else 1
    if args.restart_command == "pending":
        info = restart_mod.pending(settings)
        if getattr(args, "json", False):
            print(json.dumps(info or {"requested": False}, sort_keys=True))
        elif info is None:
            print("no restart requested")
        else:
            age = restart_mod.format_age(info["age_s"])
            print(
                f"restart requested by {info['requested_by']} {age} ago: "
                f"{info['reason']} ({info['asks']} asks folded in)"
            )
        return 0 if info else 1
    if args.restart_command == "request":
        before = restart_mod.pending(settings)
        path = restart_mod.request(settings, args.reason or "", by=getattr(args, "by", None))
        info = restart_mod.pending(settings) or {}
        if before is not None:
            age = restart_mod.format_age(before["age_s"])
            print(
                f"already requested {age} ago by {before['requested_by']}: {before['reason']} "
                f"({info.get('asks', 0)} asks folded in; the supervisor performs it between runs)"
            )
        else:
            print(
                f"restart requested: {path} (by {info.get('requested_by', 'unknown')}; "
                "the supervisor performs it between runs)"
            )
        return 0
    if os.environ.get("AGENTS_AGENT"):
        print(
            "refusing to restart from inside an agent run: the supervisor owns this process. "
            "Use './agentsctl restart --request' to queue it.",
            file=sys.stderr,
        )
        return 2
    try:
        report = restart_mod.restart(settings, timeout=args.timeout)
    except RuntimeError as exc:
        print(f"restart failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, default=str))
    return 0


def cmd_daemon(args) -> int:
    settings, org, conn, _ = _open(args)
    conn.close()
    supervisor = Supervisor(settings, org)

    def handle(signum, _frame):
        print(f"\nreceived signal {signum}; stopping", file=sys.stderr)
        # SI-070: checkpoint in-flight runs before the process exits so a run
        # killed by SIGTERM still leaves a parseable result.json.
        try:
            stop_cause = (
                stop_policy.EXTERNAL_SIGTERM if signum in (signal.SIGTERM, signal.SIGINT) else None
            )
            restart_queued = restart_mod.pending(settings) is not None
            runner.checkpoint_active_runs(
                "restart_signal" if restart_queued else f"stop_signal_{signum}",
                stop_cause=stop_policy.RESTART if restart_queued else stop_cause,
                status="restarted" if restart_queued else "failed",
            )
        except Exception:
            pass
        supervisor.stop()

    signal.signal(signal.SIGINT, handle)
    signal.signal(signal.SIGTERM, handle)
    try:
        with supervisor.lock() as acquired:
            if not acquired:
                print(
                    f"another supervisor already holds {settings.runtime_dir / 'supervisor.lock'}",
                    file=sys.stderr,
                )
                return 3
            if not restart_mod.panel_supervised_by_unit(os.getpid()):
                # No unit serves the panel (bare-process backend, or a
                # unit-managed supervisor whose host never installed/enabled
                # agentsctl-web.service): make it match this checkout (start it
                # when down, restart when stale).
                try:
                    panel = restart_mod.ensure_web(settings)
                except Exception as exc:  # a panel problem must not stop the daemon
                    panel = {"web": f"failed:{exc}"}
                print(
                    f"[{db.iso()}] web panel: {panel.get('web')} "
                    f"build={restart_mod.build_id(settings)}",
                    file=sys.stderr,
                )
            supervisor.run_forever()
    finally:
        supervisor.close()
    if supervisor.respawn_requested:
        # the lock is released here, so the replacement can take it; without
        # this the process backend would stay down until a human restarts it
        try:
            report = restart_mod.respawn(settings)
        except RuntimeError as exc:
            print(f"[{db.iso()}] supervisor respawn failed: {exc}", file=sys.stderr)
            return 1
        print(
            f"[{db.iso()}] supervisor handed off: old pid={os.getpid()} -> "
            f"new pid={report['pid']} build={report['build']}",
            file=sys.stderr,
        )
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentsctl", description="Operate the autonomous agent org.")
    parser.add_argument("--home", help="org home directory (default: AGENTS_HOME or repo root)")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create runtime dirs, seed agents and schedules")
    init.set_defaults(func=cmd_init)

    doctor = sub.add_parser("doctor", help="check host, config and provider readiness")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(func=cmd_doctor)

    wave = sub.add_parser("wave", help="coalesced sprint wave kickoff (SI-057)")
    wave_sub = wave.add_subparsers(dest="wave_command", required=True)
    wave_send = wave_sub.add_parser("send", help="enqueue one kickoff envelope for N items")
    wave_send.add_argument("--to", required=True)
    wave_send.add_argument("--from", dest="sender", default="pm")
    wave_send.add_argument("--sprint", type=int, required=True)
    wave_send.add_argument("--wave", type=int, required=True)
    wave_send.add_argument("--items", required=True, help="JSON file: [{id,seq,title,acceptance,deps,goal}]")
    wave_send.add_argument("--repo", default="Qwarkster/agents")
    wave_send.add_argument("--project")
    wave_send.add_argument("--policy", default="org.ci-advisory-not-gating")
    wave_send.add_argument("--priority", default="normal", choices=list(PRIORITIES))
    wave_send.add_argument("--subject")
    wave_send.add_argument("--idempotency-key")
    wave_send.add_argument("--no-dedupe", action="store_true", help="skip the advisory SI-049 lookup")
    wave_send.add_argument("--json", action="store_true")
    wave_send.set_defaults(func=cmd_wave)
    wave_status = wave_sub.add_parser("status", help="one row per item id for a wave key")
    wave_status.add_argument("--key", required=True, help="e.g. sprint-3-wave-2")
    wave_status.add_argument("--json", action="store_true")
    wave_status.set_defaults(func=cmd_wave)

    send = sub.add_parser("send", help="enqueue an inbox message")
    send.add_argument("--to", required=True)
    send.add_argument("--from", dest="sender", default="human")
    send.add_argument(
        "--operator",
        action="store_true",
        help="the human is sending (required with --from human); stamps refs.operator",
    )
    send.add_argument("--type", default="task", choices=MESSAGE_TYPES)
    send.add_argument("--subject", required=True)
    send.add_argument("--body", default="")
    send.add_argument("--body-file")
    send.add_argument("--project")
    send.add_argument("--priority", default="normal", choices=list(PRIORITIES))
    send.add_argument("--reply-to")
    send.add_argument("--root-id")
    send.add_argument("--idempotency-key")
    send.add_argument("--max-attempts", type=int, default=None)
    send.add_argument("--expects-reply", action="store_true")
    send.add_argument("--runner", choices=["job", "acp"], default="job", help="execution mode override")
    send.add_argument("--pr", type=int, help="PR number for the R2 equivalence check")
    send.add_argument("--sha", help="head sha for the R2 equivalence check")
    send.add_argument(
        "--depends-on",
        action="append",
        default=None,
        metavar="PRECONDITION",
        help=(
            "hold the message until a prerequisite is met; repeatable. Kind is "
            "msg:<id>, pr:<n>|pr:<owner/repo>#<n>, repo:<owner/name> or approval:<key> "
            "(docs/gating.md)"
        ),
    )
    send.add_argument(
        "--gate-deadline",
        help=(
            "ISO UTC deadline for the gated message (default created_at + 24h), or "
            "auto:+48h to anchor it to the gate's release (docs/gating.md)"
        ),
    )
    send.add_argument(
        "--gate-slack",
        metavar="SLACK",
        help="release-anchored deadline shorthand: 48h, +48h or 2d (same as auto:+48h)",
    )
    send.add_argument("--force", action="store_true", help="send despite an equivalent open task")
    send.add_argument(
        "--allow-ack",
        action="store_true",
        help="suppress the R7c warning for a report with no state delta",
    )
    send.add_argument(
        "--allow-local",
        action="store_true",
        help="keep a maintenance-only project's request local (local install/panel/read carve-out)",
    )
    send.add_argument("--run", action="store_true", help="run the queue once after enqueuing")
    send.add_argument("--json", action="store_true")
    send.set_defaults(func=cmd_send)

    submit = sub.add_parser(
        "submit",
        help="authenticated external-caller ingress (contract v0 WS1)",
    )
    submit.add_argument("--caller", required=True, help="caller id from org.json external_callers")
    submit.add_argument("--caller-task-id", required=True, help="caller's idempotency key")
    submit.add_argument("--to", "--agent", dest="agent", required=True)
    submit.add_argument("--task-class", "--type", dest="task_class", default="task", choices=ingress.TASK_CLASSES)
    submit.add_argument("--subject", required=True)
    submit.add_argument("--body", default="")
    submit.add_argument("--body-file")
    submit.add_argument("--payload-file", help="full envelope JSON; other flags are ignored")
    submit.add_argument("--project")
    submit.add_argument("--priority", default="normal", choices=list(PRIORITIES))
    submit.add_argument("--refs-json", help="caller metadata object (callback/wait/correlation_id)")
    submit.add_argument("--deadline-seconds", type=int)
    submit.add_argument(
        "--thread-id",
        help="continue an existing thread (maps to the envelope thread_id; ignored with --payload-file)",
    )
    submit.add_argument("--expects-reply", action="store_true")
    submit.add_argument("--secret", help="caller secret (prefer the *_SECRET env var)")
    submit.add_argument("--remote", default="cli")
    submit.add_argument("--force", action="store_true", help="submit despite an equivalent open task")
    submit.add_argument("--json", action="store_true")
    submit.set_defaults(func=cmd_submit)

    preflight_parser = sub.add_parser(
        "preflight",
        help="check whether a message is a no-op or a PR dispatch is stale",
        description=(
            "Two modes. Message mode (--to/--subject) reports redundant mail. "
            "Stale-guard mode (--pr alone) re-reads live PR state. "
            "Exit codes: 0 = new work / PR fresh (or gh unavailable: warn and "
            "exit 0), 1 = usage/config error, 3 = redundant (duplicate open task "
            "or settled duplicate; the conflicting message id is printed), "
            "4 = stale PR (merged/closed or head mismatch; the live sha is named)."
        ),
    )
    preflight_parser.add_argument("--to", help="message mode: recipient")
    preflight_parser.add_argument("--subject", help="message mode: subject line")
    preflight_parser.add_argument("--body", default="")
    preflight_parser.add_argument("--root-id")
    preflight_parser.add_argument("--pr", type=int)
    preflight_parser.add_argument("--repo", help="defaults to the project's repo")
    preflight_parser.add_argument("--project")
    preflight_parser.add_argument("--sha", help="head sha to compare in the stale guard")
    preflight_parser.add_argument("--action", choices=list(preflight.ACTION_CLASSES))
    preflight_parser.add_argument("--json", action="store_true")
    preflight_parser.set_defaults(func=cmd_preflight)

    dev = sub.add_parser("deviation", help="inspect and close deviation reviews")
    dev_sub = dev.add_subparsers(dest="deviation_command")
    dev_list = dev_sub.add_parser("list", help="open deviation reviews")
    dev_list.add_argument("--json", action="store_true")
    dev_list.set_defaults(func=cmd_deviation, deviation_command="list")
    dev_close = dev_sub.add_parser("close", help="record a verdict and close one review")
    dev_close.add_argument("id", help="deviation id, run id or run id prefix")
    dev_close.add_argument("verdict", help="'Review: defect' or 'Review: no defect' plus a line of why")
    dev_close.add_argument("--json", action="store_true")
    dev_close.set_defaults(func=cmd_deviation, deviation_command="close")
    dev_sweep = dev_sub.add_parser("sweep", help="open retroactive cases and escalate overdue reviews")
    dev_sweep.add_argument("--json", action="store_true")
    dev_sweep.set_defaults(func=cmd_deviation, deviation_command="sweep")
    dev.set_defaults(func=cmd_deviation, deviation_command="list")

    ls = sub.add_parser("ls", aliases=["inbox"], help="list messages")
    ls.add_argument("--agent")
    ls.add_argument("--state")
    ls.add_argument("--category", help="human, standup, triage, work, report, other")
    ls.add_argument("--project", help="only messages tagged with this project slug")
    ls.add_argument("--limit", type=int, default=20)
    ls.add_argument("--json", action="store_true")
    concise.add_flag(ls, verb="ls")
    ls.set_defaults(func=cmd_ls)

    show = sub.add_parser(
        "show",
        help="show one message with runs and result, or one agent and its profile",
    )
    show.add_argument("id", help="message id (prefix ok) or an exact agent name")
    show_view = show.add_mutually_exclusive_group()
    show_view.add_argument("--json", action="store_true")
    show_view.add_argument(
        "--payload",
        action="store_true",
        help="print the canonical payload bytes (identical to a callback body); mutually exclusive with --json",
    )
    show.add_argument("--trace", action="store_true", help="include the per-run tool call trace")
    show.add_argument("--full-body",
        action="store_true",
        help="print the untouched stored body (default shows the prompt-injected view)",
    )
    concise.add_flag(show, verb="show")
    show.set_defaults(func=cmd_show)

    result = sub.add_parser(
        "result",
        help="print the canonical external payload bytes for one task (poll == callback)",
    )
    result.add_argument("id")
    result.set_defaults(func=cmd_result)

    finish = sub.add_parser(
        "finish",
        help="one-call edit-safe result.json writer with done repo-work verify validation",
        description=(
            "Merge result fields into the run's result.json. The supervisor may"
            " refresh the checkpoint between a view and an edit, so finish"
            " merge-writes the current file instead of replacing it. Omitting"
            " --summary keeps the existing summary (use --verify-only to update"
            " only verify fields)."
        ),
    )
    finish.add_argument("--result", help="path to result.json (default: AGENTS_RUN_ID out dir)")
    finish.add_argument("--run", help="run id (default: AGENTS_RUN_ID)")
    finish.add_argument("--agent", help="agent name (default: AGENTS_AGENT or main)")
    finish.add_argument(
        "--status",
        choices=["done", "needs_input", "blocked", "failed", "handoff"],
        help="result status (required unless --from-json/--verify-only supplies it)",
    )
    finish.add_argument("--summary", action="append", help="result summary (repeatable)")
    finish.add_argument(
        "--summary-file",
        action="append",
        default=[],
        help="read the result summary from a file ('-' for stdin), repeatable",
    )
    finish.add_argument(
        "--from-json",
        "--result-file",
        dest="from_json",
        action="append",
        default=[],
        help="merge a JSON result object from a file ('-' for stdin), repeatable",
    )
    finish.add_argument(
        "--verify-only",
        action="store_true",
        help="update only verify/verify-cwd fields on an existing result.json",
    )
    finish.add_argument(
        "--verify",
        help="runnable shell command required for a done repo-work result",
    )
    finish.add_argument("--verify-cwd", help="explicit cwd for the verify command")
    finish.add_argument(
        "--artifact",
        action="append",
        default=[],
        help="type|url|description (or url) repeatable",
    )
    finish.add_argument("--question", action="append", default=[], help="human question repeatable")
    finish.add_argument("--recommendation", help="advised answer for a human decision")
    finish.add_argument(
        "--next-action",
        action="append",
        default=[],
        help="next_actions entry as a JSON object, repeatable",
    )
    finish.add_argument(
        "--next-action-file",
        action="append",
        default=[],
        help="read next_actions from a JSON object/array file ('-' for stdin), repeatable",
    )
    finish.add_argument(
        "--memory",
        action="append",
        default=[],
        help="durable fact key=value, repeatable",
    )
    finish.add_argument(
        "--journal",
        action="append",
        default=[],
        help="append a journal note in the same call, repeatable",
    )
    finish.add_argument(
        "--outbox",
        action="append",
        default=[],
        help="queue outbound mail as 'to|subject|body', repeatable",
    )
    finish.add_argument("--json", action="store_true")
    finish.set_defaults(func=cmd_finish)

    status = sub.add_parser("status", help="agents, queues and costs")
    status.add_argument("--json", action="store_true")
    status.add_argument("--no-prs", action="store_true", help="skip gh calls when checking stale branches")
    status.add_argument(
        "--format",
        choices=["table", "json", "concise"],
        default=None,
        help="output format (default: table; concise when AGENTS_CONCISE=1); --format table restores the detailed table",
    )
    concise.add_flag(status, verb="status")
    status.set_defaults(func=cmd_status)

    ungate = sub.add_parser(
        "ungate",
        help="release a gated queued message by hand (audited)",
        description=(
            "Override a declared depends_on gate. Allowed for human, main, the "
            "message's recipient or its sender; docs/gating.md."
        ),
    )
    ungate.add_argument("id", help="message id (prefix ok)")
    ungate.add_argument("--as", dest="actor", default="human", help="actor recorded in the audit row")
    ungate.add_argument("--reason", required=True, help="why the precondition is being waived")
    ungate.add_argument("--json", action="store_true")
    ungate.set_defaults(func=cmd_ungate)

    chain = sub.add_parser(
        "chain",
        help="plan, apply or show a chain of gated messages (docs/gating.md)",
        description=(
            "A chain is N messages created in one act, each link gated on the "
            "previous link's msg id. `plan` validates a file and creates nothing; "
            "`apply` creates every link in order and cancels the rows it created "
            "if any link fails; `show` prints the ordered chain from any link id."
        ),
    )
    chain_sub = chain.add_subparsers(dest="chain_action", required=True)
    chain_plan = chain_sub.add_parser("plan", help="validate a chain file; create nothing")
    chain_plan.add_argument("--file", required=True, help="JSON list of links")
    chain_plan.add_argument("--json", action="store_true")
    chain_plan.set_defaults(func=cmd_chain)
    chain_apply = chain_sub.add_parser("apply", help="create every link in order or none")
    chain_apply.add_argument("--file", required=True, help="JSON list of links")
    chain_apply.add_argument("--project", help="default project for links that omit one")
    chain_apply.add_argument("--from", dest="sender", default="main", help="sender recorded on every link")
    chain_apply.add_argument(
        "--idempotency-key",
        help=(
            "replay key for the whole chain; a re-run with the same key creates "
            "nothing (default: a hash of the chain file)"
        ),
    )
    chain_apply.add_argument("--json", action="store_true")
    chain_apply.set_defaults(func=cmd_chain)
    chain_show = chain_sub.add_parser("show", help="ordered chain containing one link")
    chain_show.add_argument("id", help="any link's message id (prefix ok)")
    chain_show.add_argument("--json", action="store_true")
    chain_show.set_defaults(func=cmd_chain)

    waits = sub.add_parser(
        "waits", help="zero-model snapshot: queues, open PRs and stale loopbacks"
    )
    waits.add_argument("--json", action="store_true")
    waits.add_argument("--no-prs", action="store_true", help="skip gh calls for open PRs")
    waits.add_argument(
        "--fail-on",
        choices=["blocked", "failed", "prs"],
        help="exit 1 when the named condition holds (blocked = needs_input/dead/stale)",
    )
    waits.set_defaults(func=cmd_waits)

    digest = sub.add_parser(
        "digest",
        help="one bounded cross-queue brief for one agent (read-only, no model call)",
        description=(
            "Compose the existing read paths into one brief: (1) inbox counts and top "
            "queued items, (2) open PRs, (3) due/next schedules, (4) blocked backlog rows. "
            "Advisory only: `agentsctl show <msg>` stays the source for a chosen item. "
            "Read-only; writes no rows and calls no model."
        ),
    )
    digest.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    digest.add_argument("--json", action="store_true")
    digest.add_argument(
        "--max-bytes",
        type=int,
        default=DIGEST_DEFAULT_BYTES,
        help=(
            f"cap the printed brief in bytes (default: {DIGEST_DEFAULT_BYTES}, "
            f"minimum {DIGEST_MIN_BYTES} so counts still fit); truncation is marked"
        ),
    )
    digest.add_argument("--no-prs", action="store_true", help="skip gh calls for open PRs")
    digest.add_argument("--file", help="backlog markdown file (default: org/SELF-IMPROVEMENT.md)")
    digest.set_defaults(func=cmd_digest)

    report = sub.add_parser(
        "report",
        help="cheap read-only briefings",
        description=(
            "Cheap read-only briefings. Use `report --project <slug>` for one "
            "bounded project brief (registry line, last merged PR, open PRs, "
            "7d spend and the notes index line) or a subcommand such as "
            "`report status`."
        ),
    )
    report.add_argument(
        "--project",
        help="one bounded brief for a registered project slug",
    )
    report.add_argument("--json", action="store_true", help="JSON for --project")
    report.set_defaults(func=cmd_report)
    report_sub = report.add_subparsers(dest="report_command")
    report_status = report_sub.add_parser("status", help="queues, PRs and loopbacks")
    report_status.add_argument("--brief", action="store_true", help="one line, under 500 bytes")
    report_status.add_argument("--json", action="store_true")
    report_status.add_argument("--no-prs", action="store_true", help="skip gh calls for open PRs")
    report_status.set_defaults(func=cmd_report)
    report_thread = report_sub.add_parser("thread", help="one message and its replies")
    report_thread.add_argument("id")
    report_thread.add_argument("--json", action="store_true")
    report_thread.set_defaults(func=cmd_report)
    report_pr = report_sub.add_parser("pr", help="one pull request with checks")
    report_pr.add_argument("number", type=int)
    report_pr.add_argument("--repo", help="owner/name")
    report_pr.add_argument("--project")
    report_pr.add_argument("--json", action="store_true")
    report_pr.set_defaults(func=cmd_report)
    report_sprint = report_sub.add_parser(
        "sprint", help="one row per sprint id with live PR state (zero model calls)"
    )
    report_sprint.add_argument(
        "--ids", required=True, help="comma-separated backlog ids, e.g. SI-075,SI-076"
    )
    report_sprint.add_argument("--file", help="backlog file (default: org/SELF-IMPROVEMENT.md)")
    report_sprint.add_argument("--json", action="store_true")
    report_sprint.set_defaults(func=cmd_report)

    runs = sub.add_parser(
        "runs",
        help="list runs, optionally only failed ones",
        description=(
            "List runs. With --failed, a log tail that names failing tests"
            " (FAIL:/ERROR:) adds a triage column: test=<id> plus the newest green"
            " Actions commit on the log's branch (last_green=<sha>). Green runs"
            " report nothing extra."
        ),
    )
    runs.add_argument("--failed", action="store_true", help="only runs whose status is failed")
    runs.add_argument("--agent")
    runs.add_argument("--limit", type=int, default=20)
    runs.add_argument("--json", action="store_true")
    concise.add_flag(runs, verb="runs")
    runs.set_defaults(func=cmd_runs)
    runs_sub = runs.add_subparsers(dest="runs_command")
    runs_answer = runs_sub.add_parser(
        "answer",
        help="requeue a needs_input run with an answer, resuming its session",
        description=(
            "Requeue a needs_input run with --text as the answer. The stored native"
            " session is resumed so prior context survives; if the session is gone a"
            " fresh run is enqueued and the fallback reason is recorded in the audit"
            " row and the summary."
        ),
    )
    runs_answer.add_argument("run_id")
    runs_answer.add_argument("--text", required=True, help="the answer to the paused question")
    runs_answer.add_argument("--json", action="store_true")
    runs_answer.set_defaults(func=cmd_runs_answer)
    runs_tree = runs_sub.add_parser(
        "tree",
        help="one root task's messages and runs with totals (read-only)",
        description=(
            "Walk messages.root_id for a root task and list each run once in"
            " order with its agent, state, total tokens, estimated USD and"
            " failure class, followed by root totals. --json emits the same"
            " fields."
        ),
    )
    runs_tree.add_argument("root_id", help="root message id of a task thread")
    runs_tree.add_argument("--json", action="store_true")
    runs_tree.set_defaults(func=cmd_runs_tree)
    runs_explain = runs_sub.add_parser(
        "explain",
        help="one ordered timeline for a single run (read-only)",
        description=(
            "Print one ordered timeline for a run: start row, each tool call"
            " (start->complete, status, recorded duration), any compaction event,"
            " then stop cause, exit code and the terminal error line. Built"
            " read-only from the runs row and runtime/runs/<id>/events.jsonl;"
            " a run without a trace prints the summary plus a 'no trace' marker."
        ),
    )
    runs_explain.add_argument("run_id", help="run id (a unique prefix also works)")
    runs_explain.add_argument("--json", action="store_true")
    runs_explain.set_defaults(func=cmd_runs_explain)
    runs_restore = runs_sub.add_parser(
        "restore",
        help="dry-run or restore files from a run's latest WIP checkpoint",
        description=(
            "Show the diff from the latest wip.checkpoint commit recorded in a"
            " run's trace to its private worktree, or with --apply restore those"
            " files from the checkpoint. --path limits the diff and restore to"
            " one path; without --apply the worktree is left unchanged."
        ),
    )
    runs_restore.add_argument("run_id", help="run id (a unique prefix also works)")
    runs_restore.add_argument("--path", help="only restore this file in the private worktree")
    runs_restore.add_argument(
        "--apply", action="store_true", help="restore the files (default: dry-run diff only)"
    )
    runs_restore.set_defaults(func=cmd_runs_restore)

    logs = sub.add_parser("logs", help="tail a run transcript")
    logs.add_argument("id")
    logs.add_argument("--lines", type=int, default=40)
    logs.set_defaults(func=cmd_logs)

    retry = sub.add_parser("retry", help="requeue a failed or dead message")
    retry.add_argument("id")
    session = retry.add_mutually_exclusive_group()
    session.add_argument("--fresh", action="store_true", help="start a new conversation session")
    session.add_argument(
        "--resume",
        action="store_true",
        help="keep the stored session even when the last attempt died on the thinking-block 400",
    )
    retry.add_argument("--run", action="store_true")
    retry.set_defaults(func=cmd_retry)

    dismiss = sub.add_parser("dismiss", help="close needs_input/dead messages that need no answer")
    dismiss.add_argument("ids", nargs="*")
    dismiss.add_argument("--all", action="store_true", help="dismiss every needs_input/dead/failed message")
    dismiss.add_argument("--reason", help="free-text detail (default: answered)")
    dismiss.add_argument(
        "--reason-code", choices=list(inbox.CANCEL_CODES),
        help="controlled cancellation code (default: answered)",
    )
    dismiss.set_defaults(func=cmd_dismiss)

    ack = sub.add_parser(
        "acknowledge", aliases=["ack"],
        help="close user_review reports or mark user_answer answers read (idempotent)",
    )
    ack.add_argument("ids", nargs="+")
    ack.set_defaults(func=cmd_acknowledge)

    cancel = sub.add_parser("cancel", help="cancel a queued or running message")
    cancel.add_argument("id")
    cancel.add_argument("--reason", help="why the message is cancelled (default: operator)")
    cancel.add_argument(
        "--reason-code", choices=list(inbox.CANCEL_CODES),
        help="controlled cancellation code (default: operator)",
    )
    cancel.set_defaults(func=cmd_cancel)

    claims_cmd = sub.add_parser(
        "claims", help="list live intent claims and the runs they produced (SI-049)"
    )
    claims_cmd.add_argument("--json", action="store_true")
    claims_cmd.add_argument("--all", action="store_true", help="include finished/released claims")
    claims_cmd.add_argument("--limit", type=int, default=100)
    claims_cmd.set_defaults(func=cmd_claims)

    brief_cmd = sub.add_parser("brief", help="fetch a named org brief by key (SI-053)")
    brief_sub = brief_cmd.add_subparsers(dest="brief_command", required=True)
    brief_get = brief_sub.add_parser("get", help="print one checked-in brief")
    brief_get.add_argument("key")
    brief_get.add_argument("--max-bytes", type=int, default=None)
    brief_get.add_argument("--json", action="store_true")
    concise.add_flag(brief_get, verb="brief get", help_text="accepted for symmetry; a brief is returned whole")
    brief_get.set_defaults(func=cmd_brief)

    schedules = sub.add_parser("schedules", help="list schedules")
    schedules.add_argument("--json", action="store_true")
    schedules.add_argument(
        "--location",
        help="dry-run the projected schedule for a site (e.g. office) from this host",
    )
    schedules.set_defaults(func=cmd_schedules)

    agents = sub.add_parser("agents", help="list agents and their profiles")
    agents.add_argument("--json", action="store_true")
    agents.set_defaults(func=cmd_agents)

    attachment = sub.add_parser(
        "attachment", help="list or locate attachments received by email"
    )
    attachment_sub = attachment.add_subparsers(dest="attachment_command", required=True)
    attachment_list = attachment_sub.add_parser("list", help="show attachment metadata for a message-id")
    attachment_list.add_argument("message_id")
    attachment_list.add_argument("--json", action="store_true")
    attachment_list.set_defaults(func=cmd_attachment)
    attachment_path = attachment_sub.add_parser(
        "path", help="print stored paths for a message-id (one per line)"
    )
    attachment_path.add_argument("message_id")
    attachment_path.set_defaults(func=cmd_attachment)

    snapshot = sub.add_parser(
        "snapshot", help="send, verify and materialize peer DB snapshots over email"
    )
    snapshot_sub = snapshot.add_subparsers(dest="snapshot_command", required=True)
    snapshot_send = snapshot_sub.add_parser(
        "send", help="chunk and queue a snapshot for a configured peer"
    )
    snapshot_send.add_argument("--file", required=True, dest="file", help="snapshot file to transfer")
    snapshot_send.add_argument("--to", required=True, help="configured peer location name or address")
    snapshot_send.add_argument("--name", help="filename recorded in the manifest")
    snapshot_send.add_argument("--agent", help="sending agent (default: AGENTS_AGENT or ops)")
    snapshot_send.add_argument(
        "--chunk-bytes",
        type=int,
        default=None,
        help=f"raw bytes per chunk ({snapshot_store.MIN_CHUNK_BYTES}-{snapshot_store.MAX_CHUNK_BYTES})",
    )
    snapshot_send.add_argument("--json", action="store_true")
    snapshot_send.set_defaults(func=cmd_snapshot)
    snapshot_status = snapshot_sub.add_parser(
        "status", help="list received snapshots (incomplete or complete)"
    )
    snapshot_status.add_argument("snapshot_id", nargs="?")
    snapshot_status.add_argument("--json", action="store_true")
    snapshot_status.set_defaults(func=cmd_snapshot)
    snapshot_verify = snapshot_sub.add_parser(
        "verify", help="rehash every chunk and the whole snapshot against its manifest"
    )
    snapshot_verify.add_argument("snapshot_id")
    snapshot_verify.add_argument("--json", action="store_true")
    snapshot_verify.set_defaults(func=cmd_snapshot)
    snapshot_materialize = snapshot_sub.add_parser(
        "materialize", help="verify and write the snapshot to an explicit output file"
    )
    snapshot_materialize.add_argument("snapshot_id")
    snapshot_materialize.add_argument("--out", required=True, help="output file (never auto-restored)")
    snapshot_materialize.add_argument("--force", action="store_true", help="overwrite an existing output")
    snapshot_materialize.add_argument("--json", action="store_true")
    snapshot_materialize.set_defaults(func=cmd_snapshot)
    snapshot_prune = snapshot_sub.add_parser(
        "prune", help="remove old stored snapshots from inbox/snapshots"
    )
    snapshot_prune.add_argument("--days", type=int, default=30)
    snapshot_prune.add_argument("--dry-run", action="store_true")
    snapshot_prune.add_argument("--json", action="store_true")
    snapshot_prune.set_defaults(func=cmd_snapshot)

    workspace = sub.add_parser("workspace", help="manage sandbox access to sibling directories")
    workspace_sub = workspace.add_subparsers(dest="workspace_command", required=True)
    workspace_list = workspace_sub.add_parser("list", help="show configured and resolvable paths")
    workspace_list.add_argument("--json", action="store_true")
    workspace_list.set_defaults(func=cmd_workspace)
    workspace_add = workspace_sub.add_parser("add", help="grant read/write access to a directory")
    workspace_add.add_argument("path")
    workspace_add.add_argument("--agent", help="agent making the request (default: AGENTS_AGENT or main)")
    workspace_add.add_argument("--message-id", help="inbox message that requested the grant")
    workspace_add.set_defaults(func=cmd_workspace)
    workspace_remove = workspace_sub.add_parser("remove", help="revoke a directory grant")
    workspace_remove.add_argument("path")
    workspace_remove.add_argument("--agent", help="agent making the request (default: AGENTS_AGENT or main)")
    workspace_remove.add_argument("--message-id", help="inbox message that requested the revocation")
    workspace_remove.set_defaults(func=cmd_workspace)

    tick = sub.add_parser("tick", help="process due work once and exit")
    tick.add_argument(
        "--full-output",
        action="store_true",
        help="disable delta-only repeated command output for this tick (SI-175)",
    )
    tick.set_defaults(func=cmd_tick)

    daemon = sub.add_parser("daemon", help="run the supervisor until stopped")
    daemon.add_argument(
        "--full-output",
        action="store_true",
        help="disable delta-only repeated command output for this supervisor (SI-175)",
    )
    daemon.set_defaults(func=cmd_daemon)

    update_parser = sub.add_parser(
        "update", help="fast-forward main, refresh deps, rebuild+activate the release and queue a restart"
    )
    update_parser.add_argument(
        "--strict", action="store_true", help="refuse any dirty path, including agent memory and org/ bookkeeping"
    )
    update_parser.add_argument(
        "--no-restart", action="store_true", help="do not queue a supervisor restart"
    )
    update_parser.add_argument("--json", action="store_true", help="print one JSON object (scheduled use)")
    update_parser.add_argument(
        "--check-cli",
        action="store_true",
        help="also compare the pinned Copilot CLI with the newest published stable release",
    )
    update_parser.set_defaults(func=cmd_update)

    restart = sub.add_parser("restart", help="restart the supervisor (systemd unit or bare daemon)")
    restart_sub = restart.add_subparsers(dest="restart_command")
    restart_sub.add_parser("status", help="show how the supervisor is running")
    restart_pending = restart_sub.add_parser(
        "pending", help="print the queued restart request; exit 1 when none is pending"
    )
    restart_pending.add_argument("--json", action="store_true", help="machine-readable result for agents")
    restart_request = restart_sub.add_parser("request", help="queue a restart for the supervisor to perform")
    restart_request.add_argument("--reason", default="", help="why the restart is needed")
    restart_request.add_argument("--by", default=None, help="agent name recorded as requester (default: $AGENTS_AGENT)")
    restart.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for the old daemon to exit")
    restart.set_defaults(func=cmd_restart, restart_command=None)

    config_parser = sub.add_parser("config", help="inspect org.json usage (read-only audit)")
    config_parser.add_argument("--file", help="org.json path (default: configured org config)")
    config_parser.add_argument(
        "--format", choices=["table", "json"], default="table", help="output format"
    )
    config_parser.add_argument("--json", action="store_true", help="shorthand for --format json")
    config_parser.set_defaults(func=cmd_config)

    health = sub.add_parser(
        "health",
        aliases=["selfcheck"],
        help="post-restart self-check and local health probe (exit 0 healthy, 1 unhealthy)",
    )
    health.add_argument("--json", action="store_true", help="one machine-readable object for monitors")
    health.add_argument(
        "--fix", action="store_true", help="apply safe repairs (expected branch, stale pid/lock, panel)"
    )
    health.add_argument("--no-panel", dest="no_panel", action="store_true", help="skip the UI HTTP probe")
    health.add_argument(
        "--liveness",
        action="store_true",
        help="report 7-day nonzero counts for the prompt knobs (exit 1 on an inert knob)",
    )
    health.set_defaults(func=cmd_health)

    watchdog = sub.add_parser(
        "watchdog",
        help="host-side crash-loop detector: repair checkout drift or roll back a bad release",
    )
    watchdog.add_argument("--json", action="store_true", help="one machine-readable object")
    watchdog.add_argument("--dry-run", action="store_true",
                          help="detect and report without repairing, rolling back or alerting")
    watchdog.add_argument("--no-rollback", action="store_true",
                          help="repair checkout drift but never roll back a release")
    watchdog.add_argument("--threshold", type=int, default=None,
                          help="restarts within the window that count as a loop")
    watchdog.add_argument("--window", type=float, default=None,
                          help="sampling window in seconds")
    watchdog.set_defaults(func=cmd_watchdog)

    drift = sub.add_parser(
        "panel-drift",
        help="compare the served static panel to origin/main (exit 1 on drift)",
    )
    drift.add_argument("--json", action="store_true", help="one machine-readable object")
    drift.add_argument(
        "--no-fetch", action="store_true", help="compare with the last known origin/main"
    )
    drift.set_defaults(func=cmd_panel_drift)

    deploy = sub.add_parser("deploy", help="read-only status, immutable releases and rollback")
    deploy.add_argument("--json", action="store_true")
    deploy_sub = deploy.add_subparsers(dest="deploy_command")
    # SUPPRESS so a subcommand parse does not overwrite the parent --json (#55 class).
    deploy_check = deploy_sub.add_parser(
        "check", help="read-only: list untracked agentsctl*.service.d drop-ins"
    )
    deploy_check.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_status = deploy_sub.add_parser(
        "status", help="read-only: unit, checkout, releases, tick and drift"
    )
    deploy_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_release = deploy_sub.add_parser(
        "release", help="export a tracked-code snapshot into runtime/releases/<sha>/"
    )
    deploy_release.add_argument("ref", nargs="?", default="HEAD")
    deploy_release.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_list = deploy_sub.add_parser("list", help="retained releases")
    deploy_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_activate = deploy_sub.add_parser(
        "activate", help="point current at a release and queue a restart (needs Stage 2)"
    )
    deploy_activate.add_argument("sha")
    deploy_activate.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_rollback = deploy_sub.add_parser(
        "rollback", help="return to the retained previous-good release only"
    )
    deploy_rollback.add_argument("sha", nargs="?")
    deploy_rollback.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_gc = deploy_sub.add_parser("gc", help="delete old releases, never active or previous")
    deploy_gc.add_argument("--keep", type=int, default=deploy_mod.DEFAULT_KEEP)
    deploy_gc.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_apply = deploy_sub.add_parser(
        "apply", help="human-only: release, activate, health-gate and roll back on failure"
    )
    deploy_apply.add_argument("ref", nargs="?", default="origin/main")
    deploy_apply.add_argument("--timeout", type=float, default=deploy_mod.GATE_TIMEOUT_S)
    deploy_apply.add_argument("--no-rollback", action="store_true",
                              help="leave a failed release active instead of rolling back")
    deploy_apply.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_gate = deploy_sub.add_parser(
        "gate", help="human-only: finish a deferred health gate; rolls back on failure"
    )
    deploy_gate.add_argument("--timeout", type=float, default=deploy_mod.GATE_TIMEOUT_S)
    deploy_gate.add_argument("--no-rollback", action="store_true")
    deploy_gate.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy_render = deploy_sub.add_parser("render", help="render the panel unit with the reviewed bind")
    deploy_render.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    deploy.set_defaults(func=cmd_deploy, deploy_command="check")

    peer = sub.add_parser("peer", help="tailscale peer transport (status/serve)")
    peer_sub = peer.add_subparsers(dest="peer_command", required=True)
    peer_status = peer_sub.add_parser("status", help="show peer transport config and queued rows")
    peer_status.add_argument("--json", action="store_true")
    peer_status.set_defaults(func=cmd_peer)
    peer_serve = peer_sub.add_parser("serve", help="listen on the tailscale peer endpoint")
    peer_serve.add_argument("--host", help="bind host (tailscale IP or loopback)")
    peer_serve.add_argument("--port", type=int, help="bind port (default: AGENTS_TAILSCALE_PORT)")
    peer_serve.set_defaults(func=cmd_peer)

    web = sub.add_parser("web", help="serve the dashboard, JSON API and event stream")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8787)
    web.set_defaults(func=cmd_web)

    artifact = sub.add_parser("artifact", help="one-off artifact store: add, list, show, deliver")
    artifact_sub = artifact.add_subparsers(dest="artifact_command", required=True)
    artifact_add = artifact_sub.add_parser("add", help="store one artifact and write meta.json")
    artifact_add.add_argument("--source", required=True)
    artifact_add.add_argument("--type", required=True, choices=artifacts.ARTIFACT_TYPES)
    artifact_add.add_argument("--title", required=True)
    artifact_add.add_argument("--prompt", default="")
    artifact_add.add_argument(
        "--tool",
        required=True,
        help=(
            "creation toolchain that produced the file (required, e.g. ReportLab,"
            " vectorcraft, the agent file-write tool)"
        ),
    )
    artifact_add.add_argument("--command", default="")
    artifact_add.add_argument("--requester", default="")
    artifact_add.add_argument("--retention", default="save", choices=artifacts.RETENTIONS)
    artifact_add.add_argument("--thumbnail")
    artifact_add.add_argument("--slug")
    artifact_add.add_argument("--id")
    artifact_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    artifact_list = artifact_sub.add_parser("list", help="list retained artifacts")
    artifact_list.add_argument("--limit", type=int, default=24)
    artifact_list.add_argument("--cursor")
    artifact_list.add_argument("--type", choices=artifacts.ARTIFACT_TYPES)
    artifact_list.add_argument("--q")
    artifact_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    artifact_show = artifact_sub.add_parser("show", help="print one meta.json")
    artifact_show.add_argument("id")
    artifact_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    artifact_annotate = artifact_sub.add_parser(
        "annotate",
        help="correct the recorded tool/command or attach a thumbnail to an existing artifact (audited)",
        description=(
            "Rewrite only the provenance fields tool and/or command of one"
            " meta.json, or copy in a preview image named thumbnail<suffix>,"
            " through the atomic writer, stamping annotated_at."
            " The primary file, sha256, size, expiry and the archived flag are"
            " preserved; never hand-edit store files."
        ),
    )
    artifact_annotate.add_argument("id")
    artifact_annotate.add_argument("--tool", help="creation toolchain (must be non-empty)")
    artifact_annotate.add_argument("--command", help="command or invocation that produced it")
    artifact_annotate.add_argument(
        "--thumbnail",
        help="preview image to copy in as thumbnail<suffix> (png/jpg/jpeg/gif/webp/svg)",
    )
    artifact_annotate.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    artifact_deliver = artifact_sub.add_parser("deliver", help="email one artifact (wraps outbox send)")
    artifact_deliver.add_argument("id")
    artifact_deliver.add_argument("--to")
    artifact_deliver.add_argument("--ticket")
    artifact_deliver.add_argument("--agent", default="generalist")
    artifact_deliver.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    artifact_prune = artifact_sub.add_parser("prune", help="remove expired artifacts and enforce budget")
    artifact_prune.add_argument("--budget", type=int, default=artifacts.TOTAL_BUDGET_BYTES)
    artifact_prune.add_argument("--dry-run", action="store_true")
    artifact_prune.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    artifact.set_defaults(func=cmd_artifact, json=False)

    prune = sub.add_parser("prune", help="delete old finished messages, runs and runtime files")
    prune.add_argument("--days", type=int, default=None, help="retention window (default: AGENTS_RETENTION_DAYS)")
    prune.add_argument("--events-days", type=int, default=None, help="event retention window (default: AGENTS_EVENTS_RETENTION_DAYS)")
    prune.add_argument("--transcripts-days", type=int, default=None, help="transcript/log/output window (default: AGENTS_TRANSCRIPTS_RETENTION_DAYS)")
    prune.add_argument("--dry-run", action="store_true")
    prune.add_argument("--vacuum", action="store_true")
    prune.add_argument("--json", action="store_true")
    prune.set_defaults(func=cmd_prune)

    gc_parser = sub.add_parser("gc", help="report or reclaim runtime evidence, never referenced files")
    gc_parser.add_argument("--dry-run", action="store_true", help="report only; delete nothing")
    gc_parser.add_argument("--list", action="store_true", help="print every item a dry run would delete; deletes nothing")
    gc_parser.add_argument("--json", action="store_true")
    gc_parser.add_argument("--offline-refs", default="", help="extra open-PR/branch text that must be protected")
    gc_parser.set_defaults(func=cmd_gc)

    disk_parser = sub.add_parser(
        "disk", help="report temp/cache file hotspots or reclaim the trigram cache"
    )
    disk_sub = disk_parser.add_subparsers(dest="disk_command", required=True)
    disk_report = disk_sub.add_parser(
        "report", help="flag single files at or above the size cap"
    )
    disk_report.add_argument(
        "--root",
        action="append",
        default=[],
        help="root to scan (repeatable; default: ~/.cache/copilot and /tmp)",
    )
    disk_report.add_argument("--max-file-mib", type=int, default=1024)
    disk_report.add_argument("--json", action="store_true")
    disk_report.set_defaults(func=cmd_disk)
    disk_prune = disk_sub.add_parser(
        "prune", help="reclaim retired trigram generations and a stale over-cap index"
    )
    disk_prune.add_argument(
        "--apply", action="store_true", help="delete; without it the run is a dry run"
    )
    disk_prune.add_argument("--max-file-mib", type=int, default=1024)
    disk_prune.add_argument("--stale-hours", type=int, default=24)
    disk_prune.add_argument("--json", action="store_true")
    disk_prune.set_defaults(func=cmd_disk)
    disk_space = disk_sub.add_parser(
        "space", help="report free/total space for configured disk roots"
    )
    disk_space.add_argument("--json", action="store_true")
    disk_space.set_defaults(func=cmd_disk)
    disk_growth = disk_sub.add_parser(
        "growth", help="measure project dirs and flag size/growth anomalies"
    )
    disk_growth.add_argument(
        "--force", action="store_true", help="scan even inside the sample interval"
    )
    disk_growth.add_argument("--json", action="store_true")
    disk_growth.set_defaults(func=cmd_disk)

    backups = sub.add_parser("backup", help="create, list and restore durable-state backups")
    backup_sub = backups.add_subparsers(dest="backup_command", required=True)
    backup_create = backup_sub.add_parser("create", help="write a backup archive")
    backup_create.add_argument("--out", help="archive path (default: runtime/backups/agents-<ts>.tar.gz)")
    backup_create.add_argument("--json", action="store_true")
    backup_create.set_defaults(func=cmd_backup)
    backup_list = backup_sub.add_parser("list", help="list local backups")
    backup_list.add_argument("--json", action="store_true")
    backup_list.set_defaults(func=cmd_backup)
    backup_restore = backup_sub.add_parser("restore", help="extract or install a backup")
    backup_restore.add_argument("archive")
    backup_restore.add_argument("--target", help="extract into this directory")
    backup_restore.add_argument("--in-place", action="store_true", help="replace live state (stop the supervisor first)")
    backup_restore.add_argument("--force", action="store_true", help="required with --in-place")
    backup_restore.add_argument("--json", action="store_true")
    backup_restore.set_defaults(func=cmd_backup)
    backup_check = backup_sub.add_parser(
        "check", help="list the latest backup per project in the common area and its freshness"
    )
    backup_check.add_argument("--project", help="check one project slug")
    backup_check.add_argument("--max-age-hours", type=float, help="freshness threshold (default 36)")
    backup_check.add_argument("--root", help="backup root (default runtime/backups or $AGENTS_BACKUP_ROOT)")
    backup_check.add_argument("--json", action="store_true")
    backup_check.set_defaults(func=cmd_backup)
    backup_prune = backup_sub.add_parser(
        "prune",
        help="keep the newest backups per series and remove stale sidecars (dry-run unless --apply)",
    )
    backup_prune.add_argument("--project", help="prune one project slug")
    backup_prune.add_argument("--keep", type=int, help="newest backups to keep per series (default 2)")
    backup_prune.add_argument("--apply", action="store_true", help="delete; without it this is a dry-run")
    backup_prune.add_argument("--root", help="backup root override")
    backup_prune.add_argument("--json", action="store_true")
    backup_prune.set_defaults(func=cmd_backup)
    backup_put = backup_sub.add_parser(
        "put", help="store a backup file/dir in the common area and prune old ones"
    )
    backup_put.add_argument("project")
    backup_put.add_argument("source")
    backup_put.add_argument("--name", help="name inside the project backup dir (default: basename)")
    backup_put.add_argument("--move", action="store_true", help="move instead of copy")
    backup_put.add_argument("--keep", type=int, help="newest backups to keep per series (default 2)")
    backup_put.add_argument("--dry-run", action="store_true")
    backup_put.add_argument("--root", help="backup root override")
    backup_put.add_argument("--json", action="store_true")
    backup_put.set_defaults(func=cmd_backup)
    backup_migrate = backup_sub.add_parser(
        "migrate",
        help="move scattered legacy backup locations into the common area (dry-run unless --apply)",
    )
    backup_migrate.add_argument("--apply", action="store_true", help="apply the moves; without it this is a dry-run")
    backup_migrate.add_argument("--root", help="backup root override")
    backup_migrate.add_argument("--json", action="store_true")
    backup_migrate.set_defaults(func=cmd_backup)

    location_parser = sub.add_parser("location", help="show this host's location and peer sites")
    location_parser.add_argument("--json", action="store_true")
    location_parser.set_defaults(func=cmd_location)

    notify = sub.add_parser("notify", help="inspect or test email notifications")
    notify_sub = notify.add_subparsers(dest="notify_command", required=True)
    notify_status = notify_sub.add_parser("status", help="show non-secret SMTP configuration")
    notify_status.add_argument("--json", action="store_true")
    notify_status.set_defaults(func=cmd_notify)
    notify_test = notify_sub.add_parser("test", help="send a test email")
    notify_test.add_argument("--json", action="store_true")
    notify_test.set_defaults(func=cmd_notify)

    outbox_parser = sub.add_parser("outbox", help="queue, inspect and deliver outbound email")
    outbox_sub = outbox_parser.add_subparsers(dest="outbox_command", required=True)
    outbox_status = outbox_sub.add_parser("status", help="show outbox configuration and queue counts")
    concise.add_flag(outbox_status, verb="outbox status")
    outbox_status.add_argument("--json", action="store_true")
    outbox_status.set_defaults(func=cmd_outbox)
    outbox_list = outbox_sub.add_parser("list", help="list queued and sent mail")
    outbox_list.add_argument("--status", help="comma-separated: queued,sending,sent,failed,cancelled")
    outbox_list.add_argument("--limit", type=int, default=50)
    outbox_list.add_argument("--json", action="store_true")
    concise.add_flag(outbox_list, verb="outbox list")
    outbox_list.set_defaults(func=cmd_outbox)
    outbox_send = outbox_sub.add_parser("send", help="queue an email (agents have no SMTP egress)")
    outbox_send.add_argument("--agent", help="sending agent (default: AGENTS_AGENT or main)")
    outbox_send.add_argument(
        "--to",
        help="comma-separated recipients or peer location names (default: AGENTS_EMAIL_TO)",
    )
    outbox_send.add_argument("--subject", required=True)
    outbox_send.add_argument("--body")
    outbox_send.add_argument("--body-file")
    outbox_send.add_argument("--reply-to", help="agent message id this answers; threads the reply")
    outbox_send.add_argument("--in-reply-to", help="Message-ID being answered")
    outbox_send.add_argument(
        "--attach",
        action="append",
        metavar="PATH",
        help="file to attach (repeatable); copied into the outbox at queue time",
    )
    outbox_send.add_argument(
        "--transport",
        choices=["email", "tailscale"],
        default="email",
        help="delivery transport (default: email)",
    )
    outbox_send.add_argument("--json", action="store_true")
    outbox_send.set_defaults(func=cmd_outbox)
    outbox_retry = outbox_sub.add_parser("retry", help="requeue a failed item")
    outbox_retry.add_argument("id")
    outbox_retry.set_defaults(func=cmd_outbox)
    outbox_cancel = outbox_sub.add_parser("cancel", help="cancel a queued item")
    outbox_cancel.add_argument("id")
    outbox_cancel.set_defaults(func=cmd_outbox)
    outbox_loopback = outbox_sub.add_parser(
        "loopback", help="send a peer loopback ping, or `loopback status` for round-trip health"
    )
    outbox_loopback.add_argument(
        "loopback_command",
        nargs="?",
        choices=["status"],
        help="status: report last-sent/last-received per peer",
    )
    outbox_loopback.add_argument("--to", help="configured peer location name or email address to ping")
    outbox_loopback.add_argument("--agent", help="sending agent (default: AGENTS_AGENT or ops)")
    outbox_loopback.add_argument("--json", action="store_true")
    outbox_loopback.set_defaults(func=cmd_outbox)
    outbox_drain = outbox_sub.add_parser("drain", help="deliver queued mail now (host only)")
    outbox_drain.add_argument("--limit", type=int, default=20)
    outbox_drain.add_argument("--json", action="store_true")
    outbox_drain.set_defaults(func=cmd_outbox)

    metric = sub.add_parser(
        "metrics",
        help=(
            "print operational metrics; tokens stay the unit, with est. USD "
            f"from the {metrics.FLASH_MODEL} price table"
        ),
    )
    metric.add_argument("--days", type=int, default=7)
    metric.add_argument(
        "--project",
        help="select task rows for one project slug; 'untagged' selects project-less rows",
    )
    metric.add_argument(
        "--format",
        choices=["json", "prometheus", "table", "concise"],
        default=None,
        help="output format (default: json); --format table restores the detailed table",
    )
    metric.add_argument(
        "--refresh",
        action="store_true",
        help="re-query merged org-tooling PRs instead of reusing the cached list",
    )
    concise.add_flag(metric, verb="metrics")
    metric.add_argument("--schedules", action="store_true", help="include per-schedule run cost (JSON output only)")
    metric.add_argument(
        "--reconcile-tool-failures",
        action="store_true",
        help=(
            "print the tool.fail hook-row count, the DB paired failed-call count "
            "and the single counted unit for the window"
        ),
    )
    metric.set_defaults(func=cmd_metrics)
    metric_sub = metric.add_subparsers(dest="metrics_command")
    metric_shadow = metric_sub.add_parser(
        "shadow",
        help="would-change/miss report for one shadow prompt/memory stage (SI-247)",
    )
    metric_shadow.add_argument(
        "--stage",
        help=(
            "shadow stage name: "
            + ", ".join(shadow.KNOWN_STAGES)
        ),
    )
    metric_shadow.add_argument(
        "--all",
        action="store_true",
        help="report every known shadow stage",
    )
    metric_shadow.add_argument(
        "--since",
        default=metrics.SHADOW_DEFAULT_SINCE,
        help=f"window start, e.g. 14d or 7d (default: {metrics.SHADOW_DEFAULT_SINCE})",
    )
    metric_shadow.add_argument("--json", action="store_true")
    metric_shadow.set_defaults(func=cmd_metrics_shadow)
    metric_budget = metric_sub.add_parser(
        "budget", help="guard: exit nonzero when a schedule's or agent's token spend exceeds a cap"
    )
    budget_target = metric_budget.add_mutually_exclusive_group(required=True)
    budget_target.add_argument("--schedule", help="schedule id from org.json")
    budget_target.add_argument("--agent", help="agent name from org.json")
    metric_budget.add_argument(
        "--max-tokens",
        type=int,
        default=metrics.DEFAULT_BUDGET_TOKENS,
        help=(
            "token cap for the window (default: "
            f"{metrics.DEFAULT_BUDGET_TOKENS}); override per schedule in its "
            "org.json guard"
        ),
    )
    metric_budget.add_argument(
        "--days",
        type=int,
        default=metrics.DEFAULT_BUDGET_DAYS,
        help=f"window in days (default: {metrics.DEFAULT_BUDGET_DAYS})",
    )
    metric_budget.add_argument(
        "--warn-at",
        type=float,
        default=metrics.DEFAULT_BUDGET_WARN_AT,
        help=(
            "fraction of the cap that starts the warning band "
            f"(default: {metrics.DEFAULT_BUDGET_WARN_AT}); ticks still run there"
        ),
    )
    metric_budget.add_argument(
        "--escalate",
        action="store_true",
        help="queue a needs_input email when in the warning band or over the cap",
    )
    metric_budget.add_argument(
        "--override-tokens",
        type=int,
        help="recommended override cap quoted in the escalation (default: 2x --max-tokens)",
    )
    metric_budget.add_argument("--json", action="store_true")
    metric_budget.set_defaults(func=cmd_metrics_budget)
    metric_tests = metric_sub.add_parser(
        "tests", help="read-only acceptance metrics for the 2026-11-28 test-runner review"
    )
    metric_tests.add_argument("--since", default="2026-11-21", help="window start date (default: 2026-11-21)")
    metric_tests.add_argument("--until", help="exclusive end date (default: since + --days)")
    metric_tests.add_argument("--days", type=int, default=2, help="window length when --until is omitted")
    metric_tests.add_argument("--project", action="append", help="limit PR metrics to one project slug (repeatable)")
    metric_tests.add_argument("--no-gh", action="store_true", help="skip PR/merge metrics (offline)")
    metric_tests.add_argument("--format", choices=["json", "table"], default="table")
    metric_tests.set_defaults(func=cmd_metrics_tests)
    metric_cache = metric_sub.add_parser(
        "cache",
        help="cache hit ratio per schedule and agent with top-N miss runs (warn-only)",
    )
    metric_cache.add_argument(
        "--window-days",
        "--days",
        dest="days",
        type=int,
        default=7,
        help="window in days (default: 7)",
    )
    metric_cache.add_argument(
        "--top",
        type=int,
        default=metrics.DEFAULT_CACHE_TOP_RUNS,
        help=f"number of worst runs to list (default: {metrics.DEFAULT_CACHE_TOP_RUNS})",
    )
    metric_cache.add_argument(
        "--warn-delta-pp",
        type=float,
        help=(
            "points below the window average that trigger a warning "
            f"(default: {metrics.DEFAULT_CACHE_HIT_WARN_DELTA_PP} or"
            " spend.cache_hit_warn_delta_pp)"
        ),
    )
    metric_cache.add_argument(
        "--miss-report",
        action="store_true",
        help=(
            "join the top miss runs to prompt_cache_prefix_change contributions"
            " and tool output, and print the miss-token share per cause"
        ),
    )
    metric_cache.add_argument("--json", action="store_true")
    metric_cache.set_defaults(func=cmd_metrics_cache)
    metric_thinking = metric_sub.add_parser(
        "thinking400",
        help=(
            "failed runs that died on the provider thinking-block 400, with the "
            "SI-113 recovery counts (read-only)"
        ),
        description=(
            "Count failed runs in an exact now-N*24h window whose runs.error or a "
            "session.error event carries the provider thinking-block 400, broken down "
            "by agent, plus the audit run.thinking_recovery* counts. Read-only."
        ),
    )
    metric_thinking.add_argument(
        "--days",
        type=int,
        default=metrics.THINKING_400_DEFAULT_DAYS,
        help=f"window in days (default: {metrics.THINKING_400_DEFAULT_DAYS})",
    )
    metric_thinking.add_argument("--format", choices=["json", "table"], default="table")
    metric_thinking.set_defaults(func=cmd_metrics_thinking_400)
    metric_verify = metric_sub.add_parser(
        "verify",
        help=(
            "failed result.verify commands in the window, including run ids "
            "whose verify failed with attempts=1 (read-only)"
        ),
    )
    metric_verify.add_argument(
        "--days",
        type=int,
        default=metrics.VERIFY_DEFAULT_DAYS,
        help=f"window in days (default: {metrics.VERIFY_DEFAULT_DAYS})",
    )
    metric_verify.add_argument("--format", choices=["json", "table"], default="table")
    metric_verify.set_defaults(func=cmd_metrics_verify)

    context_parser = sub.add_parser("context", help="inspect per-tool and per-run tool-output budgets")
    context_sub = context_parser.add_subparsers(dest="context_command")
    context_report = context_sub.add_parser(
        "report", help="recent runs where tool output was capped, elided or deduped"
    )
    context_report.add_argument("--last", type=int, default=20, help="number of runs (default: 20)")
    context_report.add_argument(
        "--by-tool",
        action="store_true",
        help="list the top 10 tools/verbs by kept tool-result bytes",
    )
    context_report.add_argument("--format", choices=["json", "table"], default="table")
    context_report.set_defaults(func=cmd_context_report)
    context_parser.set_defaults(func=cmd_context_report)

    ctx_parser = sub.add_parser(
        "ctx", help="bounded file digest or tail for worker handoffs (SI-035)"
    )
    ctx_sub = ctx_parser.add_subparsers(dest="ctx_command", required=True)
    ctx_digest = ctx_sub.add_parser(
        "digest",
        help="head+tail digest of one file (default <=100 lines and <=1200 bytes)",
        description=(
            "Print a bounded digest of one file: the head and the tail inside the scout "
            "digest budget (SI-033: <=100 lines and <=1200 bytes by default), with the "
            "elided byte and line range and the full path named. Use it instead of "
            "pasting a large read into a handoff. Read-only."
        ),
    )
    ctx_digest.add_argument("--path", required=True, help="file to digest")
    ctx_digest.add_argument(
        "--max-bytes",
        type=int,
        default=ctx_store.DIGEST_MAX_BYTES,
        help=f"byte cap for the printed digest (default: {ctx_store.DIGEST_MAX_BYTES})",
    )
    ctx_digest.add_argument(
        "--max-lines",
        type=int,
        default=ctx_store.DIGEST_MAX_LINES,
        help=f"line cap for the printed digest (default: {ctx_store.DIGEST_MAX_LINES})",
    )
    ctx_digest.add_argument(
        "--view-range",
        "--range",
        dest="view_range",
        metavar="START-END",
        help=(
            "1-based inclusive line slice (for example 1-20); prints only those "
            "lines instead of a digest"
        ),
    )
    ctx_digest.add_argument("--json", action="store_true", help="digest plus its figures as JSON")
    ctx_digest.set_defaults(func=cmd_ctx)
    ctx_tail = ctx_sub.add_parser(
        "tail",
        help="last N lines of one file, byte-capped (default 50 lines, 4000 bytes)",
        description=(
            "Print the last N lines of one file within a byte cap, with the line range and "
            "the full path named. Use it for a test or deploy log whose failure is at the "
            "end. Read-only."
        ),
    )
    ctx_tail.add_argument("--path", required=True, help="file to tail")
    ctx_tail.add_argument(
        "--lines",
        type=int,
        default=ctx_store.TAIL_DEFAULT_LINES,
        help=f"number of trailing lines (default: {ctx_store.TAIL_DEFAULT_LINES})",
    )
    ctx_tail.add_argument(
        "--max-bytes",
        type=int,
        default=ctx_store.TAIL_DEFAULT_BYTES,
        help=f"byte cap for the printed tail (default: {ctx_store.TAIL_DEFAULT_BYTES})",
    )
    ctx_tail.add_argument("--json", action="store_true", help="tail plus its figures as JSON")
    ctx_tail.set_defaults(func=cmd_ctx)

    tools_parser = sub.add_parser(
        "tools", help="tool-recipe catalog: read-only index and advisory handoff lint"
    )
    tools_sub = tools_parser.add_subparsers(dest="tools_command")
    tools_index = tools_sub.add_parser("index", help="print the preferred command per task")
    tools_index.add_argument("--area", help="only recipes in this area")
    tools_index.add_argument("--catalog", help="alternate catalog JSON path (default: bundled)")
    tools_index.add_argument("--json", action="store_true")
    tools_index.set_defaults(func=cmd_tools, tools_command="index")
    tools_lint = tools_sub.add_parser(
        "lint", help="advisory: flag handoff scriptlets that re-invent a catalogued recipe"
    )
    tools_lint.add_argument(
        "--path", action="append", help="handoff file or directory (repeatable; default: runtime results and journals)"
    )
    tools_lint.add_argument("--catalog", help="alternate catalog JSON path (default: bundled)")
    tools_lint.add_argument("--json", action="store_true")
    tools_lint.add_argument(
        "--strict", action="store_true", help="exit 1 when findings exist (default: advisory, always 0)"
    )
    tools_lint.set_defaults(func=cmd_tools, tools_command="lint")
    tools_repeats = tools_sub.add_parser(
        "repeats", help="mine repeated tool sequences across runs (read-only, zero-LLM)"
    )
    tools_repeats.add_argument(
        "--days", type=int, default=repeats_store.DEFAULT_DAYS, help="corpus window (default 7)"
    )
    tools_repeats.add_argument(
        "--min-runs", type=int, default=repeats_store.DEFAULT_MIN_RUNS,
        help="only clusters touching at least this many runs (default 10)",
    )
    tools_repeats.add_argument(
        "--lengths", default="2,3,4", help="comma-separated sequence lengths (default 2,3,4)"
    )
    tools_repeats.add_argument(
        "--top", type=int, default=repeats_store.DEFAULT_TOP, help="clusters to report (default 10)"
    )
    tools_repeats.add_argument("--runtime", help="alternate runtime dir (default: configured)")
    tools_repeats.add_argument("--json", action="store_true")
    tools_repeats.set_defaults(func=cmd_tools, tools_command="repeats")
    tools_parser.set_defaults(func=cmd_tools, tools_command="index", json=False, area=None, catalog=None)

    corpus_parser = sub.add_parser(
        "corpus", help="read-only decision-point corpus extractor for the differential harness"
    )
    corpus_sub = corpus_parser.add_subparsers(dest="corpus_command", required=True)
    corpus_extract = corpus_sub.add_parser(
        "extract", help="write per-decision-point JSONL corpora and manifest"
    )
    corpus_extract.add_argument(
        "--days", type=int, default=corpus_store.DEFAULT_DAYS,
        help=f"window in days, at least {corpus_store.MIN_DAYS} (default {corpus_store.DEFAULT_DAYS})",
    )
    corpus_extract.add_argument("--runtime", help="alternate runtime dir (default: configured)")
    corpus_extract.add_argument(
        "--out", help="corpus output dir (default: <runtime>/corpus)"
    )
    corpus_extract.add_argument("--json", action="store_true", help="print the manifest as JSON")
    corpus_extract.set_defaults(func=cmd_corpus)
    corpus_verify = corpus_sub.add_parser(
        "verify",
        help="run all three differentials over the fresh corpus; fail on any difference or stale/missing manifest",
    )
    corpus_verify.add_argument("--runtime", help="alternate runtime dir (default: configured)")
    corpus_verify.add_argument(
        "--max-age-days",
        type=int,
        default=None,
        help="fail when the newest corpus window end is older than this many days (default: window_days + 1)",
    )
    corpus_verify.add_argument(
        "--now", help="override the current UTC time (ISO-8601) for the freshness check"
    )
    corpus_verify.add_argument("--json", action="store_true", help="print the harness report as JSON")
    corpus_verify.set_defaults(func=cmd_corpus_verify)
    corpus_parser.set_defaults(func=cmd_corpus)

    track4_parser = sub.add_parser(
        "track4", help="Track 4 on-week gate checks (read-only, zero-LLM)"
    )
    track4_sub = track4_parser.add_subparsers(dest="track4_command", required=True)
    track4_onweek = track4_sub.add_parser(
        "onweek",
        help="verify the five v2 flags, post-flip canaries, shadow-log stasis and expansion dependency",
    )
    track4_onweek.add_argument(
        "--now", help="override the current UTC time (ISO-8601) for eligibility checks"
    )
    track4_onweek.add_argument("--json", action="store_true", help="print the report as JSON")
    track4_onweek.set_defaults(func=cmd_track4)
    track4_parser.set_defaults(func=cmd_track4, track4_command="onweek", json=False)

    canary_slot_parser = sub.add_parser(
        "canary-slot", help="gate-day canary quarter-hour slot guard (read-only, zero-LLM)"
    )
    canary_slot_sub = canary_slot_parser.add_subparsers(
        dest="canary_slot_command", required=True
    )
    canary_slot_status = canary_slot_sub.add_parser(
        "status", help="show whether now is inside a guarded quarter-hour window"
    )
    canary_slot_status.add_argument(
        "--now", help="override the current UTC time (ISO-8601)"
    )
    canary_slot_status.add_argument("--json", action="store_true", help="print JSON")
    canary_slot_status.set_defaults(func=cmd_canary_slot)
    canary_slot_clear = canary_slot_sub.add_parser(
        "clear",
        help="exit 0 when [now, now+span] overlaps no guarded window, 1 otherwise",
    )
    canary_slot_clear.add_argument(
        "--span",
        type=float,
        default=0.0,
        help="seconds the guarded operation may run (default 0)",
    )
    canary_slot_clear.add_argument(
        "--now", help="override the current UTC time (ISO-8601)"
    )
    canary_slot_clear.add_argument("--json", action="store_true", help="print JSON")
    canary_slot_clear.set_defaults(func=cmd_canary_slot)
    canary_slot_parser.set_defaults(
        func=cmd_canary_slot, canary_slot_command="status", json=False
    )

    skills_parser = sub.add_parser(
        "skills", help="lint the shared on-demand skills catalog against org/SKILLS.md"
    )
    skills_sub = skills_parser.add_subparsers(dest="skills_command", required=True)
    skills_lint = skills_sub.add_parser(
        "lint", help="check shared skill files, frontmatter, cap and catalog rows"
    )
    skills_lint.add_argument("--json", action="store_true")
    skills_lint.set_defaults(func=cmd_skills)
    skills_parser.set_defaults(func=cmd_skills, json=False)

    backlog_parser = sub.add_parser("backlog", help="show or update the self-improvement backlog")
    _add_backlog_options(backlog_parser)
    concise.add_flag(backlog_parser, verb="backlog")
    backlog_parser.set_defaults(func=cmd_backlog)
    backlog_sub = backlog_parser.add_subparsers(dest="backlog_command")

    backlog_list = backlog_sub.add_parser("list", help="list backlog rows")
    _add_backlog_options(backlog_list, subcommand=True)
    backlog_list.set_defaults(func=cmd_backlog)

    backlog_set = backlog_sub.add_parser(
        "set-status", help="update one existing backlog row in place (never adds rows)"
    )
    _add_backlog_options(backlog_set, subcommand=True, filter_status=False, output=False)
    backlog_set.add_argument("--id", required=True, help="existing row id, e.g. SI-008")
    backlog_set.add_argument(
        "--state",
        required=True,
        choices=list(backlog_store.WRITABLE_STATES),
        help="new state (done is written as 'done YYYY-MM-DD')",
    )
    backlog_set.add_argument("--note", help="replace the Notes cell (default: leave it unchanged)")
    backlog_set.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print the updated row as JSON"
    )
    backlog_set.set_defaults(func=cmd_backlog_set_status)

    backlog_add = backlog_sub.add_parser(
        "add", help="append one new backlog row (refuses an existing id)"
    )
    _add_backlog_options(backlog_add, subcommand=True, filter_status=False, output=False)
    backlog_add.add_argument("--id", required=True, help="new row id, e.g. SI-009")
    backlog_add.add_argument("--area", required=True, help="area cell, e.g. tooling")
    backlog_add.add_argument("--item", required=True, help="one-line item description")
    backlog_add.add_argument("--size", required=True, help="size cell, e.g. S")
    backlog_add.add_argument(
        "--gate", metavar="YYYY-MM-DD", help="write 'gated DATE' instead of 'ready'"
    )
    backlog_add.add_argument("--note", help="Notes cell (default: empty)")
    backlog_add.add_argument(
        "--allow-during-freeze",
        dest="allow_during_freeze",
        action="store_true",
        help="append a row while the rewrite-phase freeze is active (explicit human Track 3 slice)",
    )
    backlog_add.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print the new row as JSON"
    )
    backlog_add.set_defaults(func=cmd_backlog_add)

    backlog_doctor = backlog_sub.add_parser(
        "doctor",
        help=(
            "report backlog drift (read-only: stale gates, merged PRs behind open "
            "rows, duplicate item rows)"
        ),
    )
    _add_backlog_options(backlog_doctor, subcommand=True, filter_status=False, output=True)
    backlog_doctor.set_defaults(func=cmd_backlog_doctor)

    guard = sub.add_parser("guard", help="pre-action checks for steps that cannot be undone")
    guard_sub = guard.add_subparsers(dest="guard_command", required=True)
    guard_merge = guard_sub.add_parser(
        "merge",
        help="exit 0 only when a lead may merge the PR now (ready=true, read live)",
        description=(
            "Pre-merge gate. Refuses unless the caller is the project's configured "
            "lead (or holds a lead role) and 'pr status' readiness for that PR is "
            "ready=true at this call: the PR is open, mergeable, satisfies the "
            "project's merge policy and carries local test evidence. Readiness is "
            "re-read from GitHub on every call, never taken from a cached report, "
            "so run it immediately before 'gh pr merge'. The W6 cap is retired by "
            "default (2026-12-05): volume never refuses a merge and "
            "'staffing.org-tooling-cap-exception' is inert. Only with "
            "AGENTSCTL_ORG_TOOLING_CAP_GATE=1 does it refuse an over-cap process "
            "merge in the org repo (12/day, 60/rolling 7d) unless that key names "
            "the PR at its current head. Exit 0 allowed, 1 refused, "
            "2 usage or unknown project. It cannot intercept a merge started by "
            "another path (a direct gh merge or the web UI); only a server-side "
            "branch protection rule covers those."
        ),
    )
    guard_merge.add_argument("project", help="project slug from system/config/org.json")
    guard_merge.add_argument("--pr", type=int, required=True, help="pull request number")
    guard_merge.add_argument("--agent", help="caller (default: $AGENTS_AGENT)")
    guard_merge.add_argument("--json", action="store_true")
    guard_merge.set_defaults(func=cmd_guard_merge)

    guard_approve = guard_sub.add_parser(
        "approve",
        help="turn one pending guard denial into a one-use approval token (SI-245)",
        description=(
            "Human-only one-shot approval for a guard denial (SI-245). Reads "
            "runtime/approvals/<message-id>/pending-<rule>.json and writes "
            "token-<rule>.json, which guard-tool matches by rule plus canonical "
            "args digest, consumes atomically and records as guard.approved. "
            "Expired or mismatched tokens never allow a call; with no token the "
            "guard keeps its normal denial. Requires --operator (the human is at "
            "the keyboard); agent shells invoking guard approve are denied. "
            "Exit 0 approved, 1 no usable pending record, 2 usage."
        ),
    )
    guard_approve.add_argument(
        "message_id", help="message id from the denied hook payload"
    )
    guard_approve.add_argument(
        "--rule", required=True, help="guard rule id, e.g. deny_force_push"
    )
    guard_approve.add_argument(
        "--operator",
        action="store_true",
        help="the human is approving (required; human-only)",
    )
    guard_approve.add_argument(
        "--ttl-seconds",
        type=int,
        default=GUARD_APPROVE_DEFAULT_TTL,
        help=f"token lifetime in seconds (default {GUARD_APPROVE_DEFAULT_TTL})",
    )
    guard_approve.add_argument("--json", action="store_true")
    guard_approve.set_defaults(func=cmd_guard_approve)

    work = sub.add_parser("work", help="cheap org work checks for schedule guards")
    work_sub = work.add_subparsers(dest="work_command", required=True)
    work_has = work_sub.add_parser("has-work", help="exit 0 when queue/blockers need attention")
    work_has.add_argument("--json", action="store_true")
    work_has.add_argument(
        "--idle-agent",
        metavar="AGENT",
        help="also require this agent to have no queued or running message",
    )
    work_has.add_argument(
        "--agent",
        metavar="AGENT",
        help="exit 0 whenever this agent is idle, ignoring the rest of the org (self-driven ticks)",
    )
    work_has.add_argument(
        "--backlog-idle",
        action="store_true",
        help=(
            "also require fewer than --backlog-max-in-progress "
            "org/SELF-IMPROVEMENT.md rows to be in_progress "
            "(default 1, single-flight self-improvement tick)"
        ),
    )
    work_has.add_argument(
        "--backlog-max-in-progress",
        type=int,
        metavar="N",
        help=(
            "pipeline depth for --backlog-idle: exit 0 while fewer than N "
            "org/SELF-IMPROVEMENT.md rows are in_progress (default 1, "
            "single-flight; implies --backlog-idle)"
        ),
    )
    work_has.set_defaults(func=cmd_work)

    work_doctor = work_sub.add_parser(
        "doctor",
        help="report queued messages whose gate can never release "
        "(walks queued blockers recursively; also asks gh about pr:/repo: blockers)",
    )
    work_doctor.add_argument("--json", action="store_true")
    work_doctor.set_defaults(func=cmd_work)

    work_retry_root = work_sub.add_parser(
        "retry-root",
        help="requeue the terminal root of a deadlocked gated chain once (audited)",
        description=(
            "Requeue only the terminal root message of a deadlocked gated chain, "
            "once, and record a work.retry_root audit row. Intermediate queued "
            "messages are left untouched and release when the root completes; "
            "non-root, healthy or invalid targets are refused."
        ),
    )
    work_retry_root.add_argument("id", help="root message id (a unique prefix also works)")
    work_retry_root.add_argument("--json", action="store_true")
    work_retry_root.set_defaults(func=cmd_work)

    work_clean = work_sub.add_parser(
        "clean-completed",
        help="dismiss dead/failed messages whose linked run is done or cited PR is MERGED",
        description=(
            "Deterministic auto-settle pass: a dead/failed message is dismissed with "
            "reason_code=obsolete when its latest linked run finished done with a durable "
            "artifact, or every PR it cites is MERGED. Dry-run by default; rows without "
            "evidence or with an open/unknown PR are listed as unclear and left alone."
        ),
    )
    work_clean.add_argument(
        "--apply",
        action="store_true",
        help="cancel matched messages (default is a dry-run report)",
    )
    work_clean.add_argument("--json", action="store_true")
    work_clean.set_defaults(func=cmd_work)

    work_join = work_sub.add_parser(
        "join", help="show a parent's fan-in state and its one roll-up report"
    )
    work_join.add_argument("--parent", required=True, help="parent message id")
    work_join.add_argument("--json", action="store_true")
    work_join.set_defaults(func=cmd_work)

    work_coalesce = work_sub.add_parser(
        "coalesce", help="cancel queued tasks that repeat the same deploy target"
    )
    work_coalesce.add_argument("--json", action="store_true")
    work_coalesce.set_defaults(func=cmd_work)

    email = sub.add_parser("email", help="inspect or poll the inbound email channel")
    email_sub = email.add_subparsers(dest="email_command", required=True)
    email_status = email_sub.add_parser("status", help="show non-secret IMAP configuration")
    email_status.add_argument("--json", action="store_true")
    email_status.set_defaults(func=cmd_email)
    email_summary = email_sub.add_parser("summary", help="show email and outbox state")
    email_summary.add_argument("--json", action="store_true")
    email_summary.set_defaults(func=cmd_email)
    email_poll = email_sub.add_parser("poll", help="process unread inbox email once")
    email_poll.add_argument("--limit", type=int)
    email_poll.add_argument("--dry-run", action="store_true")
    email_poll.add_argument("--json", action="store_true")
    email_poll.set_defaults(func=cmd_email)

    worktree = sub.add_parser("worktree", help="manage per-task git worktrees")
    worktree_sub = worktree.add_subparsers(dest="worktree_command", required=True)

    wt_list = worktree_sub.add_parser("list", help="list task worktrees")
    wt_list.add_argument("--project")
    wt_list.add_argument("--json", action="store_true")
    wt_list.set_defaults(func=cmd_worktree)

    wt_inventory = worktree_sub.add_parser(
        "inventory", help="list every checkout, including standalone clones"
    )
    wt_inventory.add_argument(
        "--repo", help="repository to enumerate registered worktrees for (default: the org root)"
    )
    wt_inventory.add_argument(
        "--root",
        action="append",
        default=[],
        help="extra checkout directory to scan (repeatable; registered worktrees are always included)",
    )
    wt_inventory.add_argument(
        "--match",
        action="append",
        default=[],
        help="report files matching a glob relative to each checkout (repeatable)",
    )
    wt_inventory.add_argument("--json", action="store_true")
    wt_inventory.set_defaults(func=cmd_worktree)

    wt_scrub = worktree_sub.add_parser(
        "scrub-clones",
        help="drain standalone clone checkouts: rm reachable tips, bundle the rest",
    )
    wt_scrub.add_argument(
        "--repo",
        help="repository whose clones to drain: inventory roots and origin match (default: the org root)",
    )
    wt_scrub.add_argument(
        "--root",
        action="append",
        default=[],
        help="checkout directory to scan (repeatable; default: --agent's own worktrees only)",
    )
    wt_scrub.add_argument(
        "--agent",
        help="agent whose worktrees to drain (default: $AGENTS_AGENT, else main)",
    )
    wt_scrub.add_argument(
        "--all-agents",
        action="store_true",
        help="scan every agents/*/worktrees root instead of just --agent's",
    )
    wt_scrub.add_argument(
        "--shared",
        action="store_true",
        help="also scan the shared <repo>.worktrees root (opt-in; not in the default scope)",
    )
    wt_scrub.add_argument(
        "--quarantine",
        help="quarantine directory (default: <repo>/../.<repo>-clone-quarantine)",
    )
    wt_scrub.add_argument(
        "--no-remote",
        action="store_true",
        help="skip the live `git ls-remote origin` check (heads, refs/pull/*/head, tags); local refs only (more bundles)",
    )
    wt_scrub.add_argument(
        "--apply", action="store_true", help="bundle and delete; without it this is a dry run"
    )
    wt_scrub.add_argument("--json", action="store_true")
    wt_scrub.set_defaults(func=cmd_worktree)

    wt_remove = worktree_sub.add_parser("remove", help="remove one task worktree")
    wt_remove.add_argument("id")
    wt_remove.add_argument("--branch", action="store_true", help="also delete the local branch")
    wt_remove.add_argument(
        "--queue",
        action="store_true",
        help="queue the removal for the supervisor instead of doing it now",
    )
    wt_remove.add_argument(
        "--expect-tip",
        metavar="SHA",
        help="branch tip you verified is landed; authorizes the supervisor's git branch -D",
    )
    wt_remove.add_argument(
        "--discard-dirty",
        action="store_true",
        help="with --queue, discard uncommitted changes after the supervisor saves a 0600 patch",
    )
    wt_remove.set_defaults(func=cmd_worktree)

    wt_request = worktree_sub.add_parser(
        "request", help="queue a worktree removal for the supervisor (works inside the sandbox)"
    )
    wt_request.add_argument("--path", required=True, help="worktree path to remove")
    wt_request.add_argument("--repo", help="repository the worktree belongs to")
    wt_request.add_argument("--branch", help="branch to delete with the worktree")
    wt_request.add_argument("--delete-branch", action="store_true", help="delete the branch too")
    wt_request.add_argument(
        "--expect-tip",
        metavar="SHA",
        help="tip you verified is landed; allows git branch -D after checking the tip is unchanged",
    )
    wt_request.add_argument("--reason", default="", help="why this cleanup is wanted")
    wt_request.add_argument(
        "--discard-dirty",
        action="store_true",
        help="discard uncommitted changes; the supervisor saves a 0600 patch first",
    )
    wt_request.add_argument("--by", help="requester name (defaults to AGENTS_AGENT)")
    wt_request.add_argument("--json", action="store_true")
    wt_request.set_defaults(func=cmd_worktree)

    wt_requests = worktree_sub.add_parser("requests", help="show queued worktree cleanups")
    wt_requests.add_argument("--status", choices=["queued", "done", "refused", "failed"])
    wt_requests.add_argument("--json", action="store_true")
    wt_requests.set_defaults(func=cmd_worktree)

    wt_sweep = worktree_sub.add_parser(
        "sweep",
        help="reclaim terminal messages' worktrees: purge build output and queue removal",
    )
    wt_sweep.add_argument(
        "--linger-seconds",
        type=int,
        help="skip worktrees completed less than this many seconds ago (default 1800)",
    )
    wt_sweep.add_argument("--limit", type=int, default=0, help="queue at most N removals")
    wt_sweep.add_argument("--dry-run", action="store_true", help="report without changing anything")
    wt_sweep.add_argument(
        "--discard-dirty",
        action="store_true",
        help="also queue dirty worktrees; the supervisor saves a 0600 patch first",
    )
    wt_sweep.add_argument("--keep-branches", action="store_true", help="never delete branches")
    wt_sweep.add_argument("--project", help="only sweep worktrees of this project slug")
    wt_sweep.add_argument("--by", help="actor name for the audit row (defaults to ops)")
    wt_sweep.add_argument("--json", action="store_true")
    wt_sweep.set_defaults(func=cmd_worktree)

    wt_report = worktree_sub.add_parser(
        "report",
        help="dry-run sweep report: worktree counts and bytes by age and per agent",
    )
    wt_report.add_argument(
        "--repo",
        help="repository to report worktrees for (default: the org root)",
    )
    wt_report.add_argument("--json", action="store_true")
    wt_report.set_defaults(func=cmd_worktree)

    wt_prune = worktree_sub.add_parser("prune", help="remove worktrees for finished, old messages")
    wt_prune.add_argument("--days", type=int, default=7)
    wt_prune.add_argument("--branch", action="store_true", help="also delete local branches")
    wt_prune.add_argument("--dry-run", action="store_true")
    wt_prune.add_argument(
        "--merged",
        action="store_true",
        help="prune private agents/<agent>/worktrees worktrees whose PR merged (dry-run by default)",
    )
    wt_prune.add_argument("--older-than", metavar="AGE", help="minimum age such as 3d, 12h or 2w")
    wt_prune.add_argument("--apply", action="store_true", help="delete instead of reporting")
    wt_prune.add_argument("--agent", help="limit --merged pruning to one agent")
    wt_prune.add_argument("--json", action="store_true")
    wt_prune.set_defaults(func=cmd_worktree)

    wt_ensure = worktree_sub.add_parser("ensure", help="create a worktree/branch for a project (bootstrap)")
    wt_ensure.add_argument("--project", required=True)
    wt_ensure.add_argument("--agent", default="main")
    wt_ensure.add_argument("--branch")
    wt_ensure.add_argument("--base")
    wt_ensure.set_defaults(func=cmd_worktree)

    wt_private = worktree_sub.add_parser(
        "private", help="create a run-owned worktree under agents/<agent>/worktrees/<task>"
    )
    wt_private.add_argument("--task", required=True)
    wt_private.add_argument("--agent", default="ops")
    wt_private.add_argument("--base", default="origin/main")
    wt_private.set_defaults(func=cmd_worktree)

    branch = sub.add_parser(
        "branch", help="census local agent/** refs or prune the provably-safe pile"
    )
    branch_sub = branch.add_subparsers(dest="branch_command", required=True)

    def _branch_args(parser) -> None:
        parser.add_argument("--repo", help="repository path (default: the org root)")
        parser.add_argument("--base", default=branch_store.DEFAULT_BASE)
        parser.add_argument(
            "--role", action="append", help="only agent/<role>/** refs (repeatable)"
        )
        parser.add_argument("--limit", type=int, default=0, help="cap printed rows")
        parser.add_argument("--workers", type=int, default=branch_store.DEFAULT_WORKERS)
        parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=cmd_branch)

    branch_census = branch_sub.add_parser(
        "census", help="classify every local agent/** ref against the base branch"
    )
    _branch_args(branch_census)
    branch_prune = branch_sub.add_parser(
        "prune", help="delete safe, unheld refs (dry run unless --apply)"
    )
    _branch_args(branch_prune)
    branch_prune.add_argument(
        "--apply", action="store_true", help="delete instead of listing the plan"
    )
    branch_stale = branch_sub.add_parser(
        "stale",
        help="audit remote origin heads and delete only proven-safe agent/* refs",
    )
    branch_stale.add_argument("--repo", help="repository path (default: the org root)")
    branch_stale.add_argument("--remote", default=branch_hygiene.DEFAULT_REMOTE)
    branch_stale.add_argument("--base", default=branch_hygiene.DEFAULT_BASE)
    branch_stale.add_argument("--repo-slug", help="owner/name for the GitHub API (default: from origin)")
    branch_stale.add_argument("--apply", action="store_true", help="delete instead of listing the plan")
    branch_stale.add_argument("--json", action="store_true")
    branch_stale.set_defaults(func=cmd_branch_stale)

    project = sub.add_parser("project", help="bootstrap a new project from a stack template")
    project_sub = project.add_subparsers(dest="project_command", required=True)
    project_new = project_sub.add_parser("new", help="scaffold, create the repo, register policy and grant")
    project_new.add_argument("--slug", required=True)
    project_new.add_argument("--template", default=project_store.DEFAULT_TEMPLATE, choices=project_store.TEMPLATES)
    project_new.add_argument("--private", action="store_true", default=True, help="private repo (default)")
    project_new.add_argument("--public", action="store_true", help="create a public repo instead")
    project_new.add_argument("--purpose", help="one-line purpose used in README and the repo description")
    project_new.add_argument("--owner", default=project_store.DEFAULT_OWNER)
    project_new.add_argument("--projects-dir", help="parent directory for the checkout (default: the org's parent)")
    project_new.add_argument("--apply", action="store_true", help="execute; without it the command is a dry run")
    project_new.add_argument("--json", action="store_true")
    project_new.set_defaults(func=cmd_project)

    project_doctor = project_sub.add_parser(
        "doctor", help="run each project's configured setup commands (bypasses the stamp)"
    )
    project_doctor.add_argument("--project", help="one project slug (default: every project with setup)")
    project_doctor.add_argument("--json", action="store_true")
    project_doctor.set_defaults(func=cmd_project)

    project_backfill = project_sub.add_parser(
        "backfill",
        help="infer missing message projects from paths, refs, branch and worktree",
        description=(
            "Resolve each untagged message's project from deterministic signals: "
            "subject/body paths, the refs repository (PR URL, owner/repo), the "
            "branch name and the worktree. Explicit tags are never touched, and "
            "ambiguous or conflicting evidence stays untagged and is counted. "
            "Dry run unless --apply (one transaction, audit row per message, DB "
            "snapshot first); --revert-inferred undoes a previous apply."
        ),
    )
    project_backfill.add_argument(
        "--apply", action="store_true", help="write the inferred tags in one transaction"
    )
    project_backfill.add_argument(
        "--revert-inferred", action="store_true", help="undo a previous --apply from its audit rows"
    )
    project_backfill.add_argument(
        "--dry-run", action="store_true", help="print the plan only (default)"
    )
    project_backfill.add_argument("--limit", type=int, help="scan at most N messages")
    project_backfill.add_argument("--json", action="store_true")
    project_backfill.set_defaults(func=cmd_project)

    project_retag = project_sub.add_parser(
        "retag",
        help="audited re-tag of named messages to one project (dry run unless --apply)",
        description=(
            "Move specific messages to one registered project, recording an audit "
            "row per change and a DB snapshot before writing. Dry run by default; "
            "--revert undoes the latest retag toward that project while the row "
            "still carries it, and a hand edit after the retag wins."
        ),
    )
    project_retag.add_argument("message_ids", nargs="+", help="message ids to re-tag")
    project_retag.add_argument("--project", required=True, help="target project slug")
    project_retag.add_argument(
        "--reason", default="", help="why the rows are moved (recorded in the audit detail)"
    )
    project_retag.add_argument("--apply", action="store_true", help="write the new tags")
    project_retag.add_argument(
        "--revert", action="store_true", help="undo the latest retag toward this project"
    )
    project_retag.add_argument("--json", action="store_true")
    project_retag.set_defaults(func=cmd_project)

    memory = sub.add_parser("memory", help="search and write agent memory")
    memory_sub = memory.add_subparsers(dest="memory_command", required=True)

    search = memory_sub.add_parser("search", help="search facts and journals")
    search.add_argument("query")
    search.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    search.add_argument("--scope", default="auto", choices=["auto", "agent", "shared"])
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--json", action="store_true")
    concise.add_flag(search, verb="memory search")
    search.set_defaults(func=cmd_memory)

    write = memory_sub.add_parser("write", help="write a durable fact")
    write.add_argument("--key", required=True)
    write.add_argument("--value", required=True)
    write.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    write.add_argument("--scope", default="agent", choices=["agent", "shared"])
    write.add_argument("--confidence", type=float, default=0.7)
    write.add_argument(
        "--expires-at",
        help="TTL for a time-scoped fact: YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ",
    )
    write.add_argument(
        "--ttl-days",
        type=int,
        help="expire this fact N days from now (garden deletes it unless still cited)",
    )
    write.set_defaults(func=cmd_memory)

    forget = memory_sub.add_parser(
        "forget", help="retract a fact from the DB and facts.md mirrors"
    )
    forget.add_argument("--key", required=True)
    forget.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    forget.add_argument("--scope", default="auto", choices=["auto", "agent", "shared"])
    forget.add_argument("--json", action="store_true")
    forget.set_defaults(func=cmd_memory)

    note = memory_sub.add_parser("note", help="append to today's journal")
    note.add_argument("text", nargs="+")
    note.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    note.set_defaults(func=cmd_memory)

    facts = memory_sub.add_parser("facts", help="print the facts file")
    facts.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    facts.add_argument("--scope", default="agent", choices=["agent", "shared"])
    facts.set_defaults(func=cmd_memory)

    keys = memory_sub.add_parser("keys", help="list facts as key plus one-line summary")
    keys.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    keys.add_argument("--limit", type=int, default=60)
    keys.add_argument("--json", action="store_true")
    concise.add_flag(keys, verb="memory keys")
    keys.set_defaults(func=cmd_memory)

    page = memory_sub.add_parser("page", help="print one full fact by key")
    page.add_argument("--key", required=True)
    page.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    page.add_argument("--max-chars", type=int, default=2000)
    page.add_argument("--json", action="store_true")
    page.set_defaults(func=cmd_memory)

    context = memory_sub.add_parser("context", help="show facts selected for a message query")
    context.add_argument("query")
    context.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    context.add_argument("--limit", type=int, default=12)
    context.add_argument("--chars", type=int, default=4000)
    context.add_argument("--json", action="store_true")
    context.set_defaults(func=cmd_memory)

    garden = memory_sub.add_parser("garden", help="dedupe facts, promote consensus, compact markdown")
    garden.add_argument("--agent", help="restrict to one agent (default: every configured agent)")
    garden.add_argument("--min-agents", type=int, default=2)
    garden.add_argument("--dry-run", action="store_true")
    garden.add_argument("--json", action="store_true")
    garden.set_defaults(func=cmd_memory)

    state = memory_sub.add_parser("state", help="read or update open loops and focus")
    state.add_argument("--agent", default=os.environ.get("AGENTS_AGENT", "main"))
    state.add_argument("--set-focus")
    state.add_argument("--add-loop", action="append", default=[])
    state.add_argument("--close-loop", action="append", default=[])
    state.add_argument("--json", action="store_true")
    state.set_defaults(func=cmd_memory)

    pr = sub.add_parser("pr", help="inspect pull requests against project policy")
    pr_sub = pr.add_subparsers(dest="pr_command", required=True)
    pr_has = pr_sub.add_parser("has-work", help="exit 0 when open PRs exist (schedule guard)")
    pr_has.add_argument("--project")
    pr_has.add_argument("--lead")
    pr_has.add_argument("--repo", help="owner/name")
    pr_has.add_argument(
        "--skip-queued",
        action="store_true",
        help=(
            "with --lead, exit 1 while that lead already has a queued, claimed "
            "or running PR triage task (tick or PR-event) for this site"
        ),
    )
    pr_has.add_argument("--json", action="store_true")
    pr_has.set_defaults(func=cmd_pr)
    pr_event = pr_sub.add_parser(
        "event",
        aliases=["submitted"],
        help=(
            "handle a PR submission event (opened/reopened/synchronize/"
            "ready_for_review) and enqueue pm triage promptly"
        ),
        description=(
            "Start the next merge-process step promptly instead of waiting "
            "up to 20m for the sched_pr_triage tick. Dedupes against an "
            "in-flight or recent triage task for the same PR/project. Merge "
            "policy is unchanged: pm still evaluates readiness with "
            "'agentsctl pr status --project <slug> --json' and merges only "
            "what policy allows."
        ),
    )
    pr_event.add_argument(
        "--payload-file",
        help="GitHub pull_request webhook JSON, or {project, pr, action, sha, repo, url, title}",
    )
    pr_event.add_argument("--project")
    pr_event.add_argument("--pr", "--number", dest="number", type=int)
    pr_event.add_argument(
        "--action", help="opened, reopened, synchronize or ready_for_review"
    )
    pr_event.add_argument("--sha", help="PR head commit sha")
    pr_event.add_argument("--repo", help="owner/name")
    pr_event.add_argument("--url", help="PR html URL")
    pr_event.add_argument("--title")
    pr_event.add_argument("--event", dest="github_event", help="GitHub event name (default pull_request)")
    pr_event.add_argument("--delivery-id", help="X-GitHub-Delivery id for idempotent replays")
    pr_event.add_argument("--json", action="store_true")
    pr_event.set_defaults(func=cmd_pr)
    pr_status = pr_sub.add_parser(
        "status",
        help="list PRs and evaluate merge readiness",
        description=(
            "List PRs and evaluate merge readiness. Each PR also carries an "
            "advisory 'overlaps' field (paths plus title intent) for other open "
            "PRs in the repo; overlaps never change 'ready'."
        ),
    )
    pr_status.add_argument("--project")
    pr_status.add_argument(
        "--repo",
        help="repository (owner/name); resolved to its project so merge policy applies",
    )
    pr_status.add_argument("--limit", type=int, default=20)
    pr_status.add_argument("--state", default="open", choices=["open", "closed", "merged", "all"])
    pr_status.add_argument("--base")
    pr_status.add_argument("--search")
    pr_status.add_argument("--json", action="store_true")
    pr_status.add_argument(
        "--refresh",
        action="store_true",
        help="re-query merged org-tooling PRs instead of reusing the cached list",
    )
    concise.add_flag(pr_status, verb="pr status")
    pr_status.set_defaults(func=cmd_pr)
    pr_overlap = pr_sub.add_parser(
        "overlap",
        help="report PRs whose changed paths and title intent overlap (advisory)",
        description=(
            "Report overlapping pairs of pull requests. A pair is listed when the "
            "two PRs change at least one path in common and their titles share "
            "meaningful intent words. The recommendation is advisory: merge the "
            "lower-numbered PR and retire the other. This never blocks a merge "
            "and never changes 'pr status' readiness. With no PR numbers, all "
            "open agent/* PRs in the project repo are examined."
        ),
    )
    pr_overlap.add_argument("numbers", nargs="*", type=int, help="explicit PR numbers (default: open agent PRs)")
    pr_overlap.add_argument("--project")
    pr_overlap.add_argument("--repo", help="override repository (owner/name)")
    pr_overlap.add_argument("--limit", type=int, default=50)
    pr_overlap.add_argument("--json", action="store_true")
    pr_overlap.set_defaults(func=cmd_pr)
    pr_tests = pr_sub.add_parser("tests", help="show the scoped test command for a PR's changed files")
    pr_tests.add_argument("number", type=int)
    pr_tests.add_argument("--repo", help="override repository (owner/name)")
    pr_tests.add_argument("--project")
    pr_tests.add_argument("--json", action="store_true")
    pr_tests.set_defaults(func=cmd_pr)

    plan = sub.add_parser(
        "plan",
        help="list project plan documents and set active/inactive state",
    )
    plan_sub = plan.add_subparsers(dest="plan_command", required=True)
    plan_list = plan_sub.add_parser(
        "list", help="list plan documents for registered projects"
    )
    plan_list.add_argument("--project", help="restrict to one registered project slug")
    plan_list.add_argument("--json", action="store_true")
    plan_list.set_defaults(func=cmd_plan)
    plan_set = plan_sub.add_parser(
        "set",
        help="set a plan active, inactive or ignored (persisted in runtime/plans.json)",
    )
    plan_set.add_argument("plan_id", help="plan id '<project>:<relative-path>'")
    plan_set.add_argument("--state", required=True, choices=list(plans_store.STATES))
    plan_set.add_argument("--note")
    plan_set.add_argument("--by", help="actor recorded in the audit row (default: cli)")
    plan_set.add_argument("--json", action="store_true")
    plan_set.set_defaults(func=cmd_plan)
    plan_ignore = plan_sub.add_parser(
        "ignore", help="ignore a discovered plan (sets state=ignored)"
    )
    plan_ignore.add_argument("plan_id", help="plan id '<project>:<relative-path>'")
    plan_ignore.add_argument("--note")
    plan_ignore.add_argument("--by", help="actor recorded in the audit row (default: cli)")
    plan_ignore.add_argument("--json", action="store_true")
    plan_ignore.set_defaults(func=cmd_plan)
    plan_register = plan_sub.add_parser(
        "register", help="pin one existing markdown doc as a plan (discovery override)"
    )
    plan_register.add_argument("--project", required=True)
    plan_register.add_argument("--path", required=True, help="checkout-relative markdown doc path")
    plan_register.add_argument("--state", choices=list(plans_store.STATES))
    plan_register.add_argument("--note")
    plan_register.add_argument("--by", help="actor recorded in the audit row (default: cli)")
    plan_register.add_argument("--json", action="store_true")
    plan_register.set_defaults(func=cmd_plan)
    plan_has = plan_sub.add_parser(
        "has-work",
        help=(
            "exit 0 only when an active plan lacks a covering task "
            "(plan-tick schedule guard)"
        ),
    )
    plan_has.add_argument("--project", help="restrict to one registered project slug")
    plan_has.add_argument("--lead", help="restrict to projects led by this agent on this site")
    plan_has.add_argument(
        "--skip-queued",
        action="store_true",
        help=(
            "exit 1 while a plan-tick task (Plan tick / refs.schedule_id="
            f"{plans_store.PLAN_TICK_SCHEDULE_ID}) is queued, claimed or running"
        ),
    )
    plan_has.add_argument("--json", action="store_true")
    plan_has.set_defaults(func=cmd_plan)
    plan_record = plan_sub.add_parser(
        "record",
        help="record plan-tick run and task-creation evidence (audit + metrics JSONL)",
    )
    plan_record.add_argument("--tick", required=True, help="message id of the plan-tick task")
    plan_record.add_argument("--plan", dest="plan_id", required=True, help="plan id")
    plan_record.add_argument("--status", required=True, choices=list(plans_store.RECORD_STATUSES))
    plan_record.add_argument(
        "--created",
        action="append",
        default=[],
        help="message id of a task created or revived for this plan (repeatable)",
    )
    plan_record.add_argument("--note")
    plan_record.add_argument("--agent", help="actor recorded (default: AGENTS_AGENT or cli)")
    plan_record.add_argument("--json", action="store_true")
    plan_record.set_defaults(func=cmd_plan)

    ci = sub.add_parser("ci", help="poll CI checks for a pull request")
    ci_sub = ci.add_subparsers(dest="ci_command", required=True)
    ci_wait_parser = ci_sub.add_parser(
        "wait", help="wait for checks; exit 0 ok, 1 failure, 2 timeout, 3 unreadable"
    )
    ci_wait_parser.add_argument("number", type=int)
    ci_wait_parser.add_argument("--repo", help="owner/name")
    ci_wait_parser.add_argument("--project")
    ci_wait_parser.add_argument("--timeout", type=float, default=900.0)
    ci_wait_parser.add_argument("--interval", type=float, default=15.0)
    ci_wait_parser.add_argument("--json", action="store_true")
    ci_wait_parser.set_defaults(func=cmd_ci)

    ci_verify_parser = ci_sub.add_parser(
        "verify", help="require a completed green run on an exact commit SHA"
    )
    ci_verify_parser.add_argument("--commit", required=True, help="full 40-character SHA")
    ci_verify_parser.add_argument("--repo", help="owner/name")
    ci_verify_parser.add_argument("--project")
    ci_verify_parser.add_argument("--json", action="store_true")
    ci_verify_parser.set_defaults(func=cmd_ci, number=None, timeout=0.0, interval=0.0)

    eval_parser = sub.add_parser(
        "eval", help="org eval suites with pass^k (SI-133, SI-152)"
    )
    eval_sub = eval_parser.add_subparsers(dest="eval_command", required=True)
    eval_run = eval_sub.add_parser(
        "run",
        help="run a suite and report pass^1 and pass^4 per role",
    )
    eval_run.add_argument(
        "--suite",
        default=eval_suite.SUITE_NAME,
        choices=list(eval_suite.SUITE_NAMES),
        help="suite to run: canonical or skills (default: canonical)",
    )
    eval_run.add_argument(
        "--seed",
        type=int,
        default=eval_suite.BASE_SEED,
        help=f"base seed; trial i uses seed+i (default: {eval_suite.BASE_SEED})",
    )
    eval_run.add_argument(
        "--trials",
        type=int,
        default=eval_suite.TRIALS,
        help=f"trials per task; pass^4 needs at least 4 (default: {eval_suite.TRIALS})",
    )
    eval_run.add_argument(
        "--allow-failures",
        action="store_true",
        help="exit 0 even when pass^1 or pass^4 is below 1.0",
    )
    eval_run.add_argument("--json", action="store_true")
    eval_run.set_defaults(func=cmd_eval)

    test = sub.add_parser("test", help="test-lane routing (lane='test')")
    test_sub = test.add_subparsers(dest="test_command", required=True)
    test_req = test_sub.add_parser(
        "request", help="enqueue a test run and park the parent (frees its slot)"
    )
    test_req.add_argument("--parent", required=True, help="message id to park")
    test_req.add_argument("--to", required=True, help="idle agent that runs the suite")
    test_req.add_argument("--subject", default="")
    test_req.add_argument("--body", default="")
    test_req.add_argument("--branch")
    test_req.add_argument("--pr", type=int)
    test_req.add_argument("--commands", action="append", default=[])
    test_req.add_argument("--acceptance", default="")
    test_req.add_argument("--json", action="store_true")
    test_req.set_defaults(func=cmd_test)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, ValidationError, plans_store.PlanError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
