"""SI-013 `agentsctl outbox loopback` contract tests.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tests build throwaway homes. On a live host the ambient environment carries
# AGENTS_* overrides (AGENTS_ORG_CONFIG names the real registry, AGENTS_LOCATION
# the real site), and CLI entry points re-read them, so a fixture would write
# over the running org's config instead of its own. Drop them before any test
# runs; tests inject the overrides they need explicitly.
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, email_intake, loopback, outbox  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402

PEER = "office@example.test"
# Same shape as ``db.new_id("ping")``: 13 millisecond digits + 6 hex.
PING_TOKEN = "ping_1795178124752abcdef"



class OutboxLoopbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "copilot.env").write_text(
            "AGENTS_SMTP_HOST=smtp.example.test\n"
            "AGENTS_EMAIL_TO=agents@example.test\n"
            "AGENTS_EMAIL_FROM=home@example.test\n"
            "AGENTS_LOCATION=home\n"
            "AGENTS_LOCATION_PEERS=office=office@example.test\n",
            encoding="utf-8",
        )
        self.settings = Settings.load(self.home, env={})
        self.settings.ensure_dirs()
        config = self.settings.org_config_path
        # Ambient overrides must never redirect a throwaway fixture at the live
        # config; a clobbered live registry takes the whole org offline.
        self.assertTrue(str(config).startswith(str(self.home)), config)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"agents": {"ops": {"role": "Ops"}}}), encoding="utf-8")
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def cli(self, **overrides) -> tuple[int, str]:
        args = argparse.Namespace(
            home=str(self.home),
            outbox_command="loopback",
            loopback_command=None,
            to=PEER,
            agent="ops",
            json=False,
        )
        for key, value in overrides.items():
            setattr(args, key, value)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_outbox(args)
        return code, buffer.getvalue()

    def audit_actions(self) -> list[str]:
        return [
            row["action"]
            for row in self.conn.execute("SELECT action FROM audit ORDER BY id")
        ]

    def seed_event(self, action: str, at: str, message_id: str) -> None:
        """Insert a dated loopback ledger row; ``db.audit`` stamps now()."""
        stamp = "sent_at" if action == loopback.SENT_ACTION else "received_at"
        detail = {"peer": PEER, "message_id": message_id, stamp: at}
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO audit(ts, actor, action, target, detail_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (at, "outbox", action, PEER, json.dumps(detail)),
            )

    def test_ping_enqueues_mail_and_records_attempt(self) -> None:
        code, output = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("queued loopback ping", output)

        ping = self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'loopback'"
        ).fetchone()
        self.assertIsNotNone(ping)
        self.assertEqual(ping["recipients"], PEER)
        self.assertTrue(ping["subject"].startswith("[loopback] home ping "))

        row = self.conn.execute(
            "SELECT * FROM audit WHERE action = ?", (loopback.SENT_ACTION,)
        ).fetchone()
        self.assertIsNotNone(row)
        detail = json.loads(row["detail_json"])
        self.assertEqual(detail["peer"], PEER)
        self.assertEqual(detail["message_id"], ping["message_id"])
        self.assertEqual(detail["status"], "queued")
        self.assertTrue(detail["sent_at"])

    def test_ping_survives_subject_tagging_on_the_wire(self) -> None:
        self.cli()
        row = self.conn.execute("SELECT * FROM outbox WHERE kind = 'loopback'").fetchone()
        item = outbox._row_to_item(row)
        message = outbox._build(item, outbox.load_email_config(self.settings), "home")
        self.assertEqual(message["Subject"], f"[agents] [home] {item.subject}")
        # The peer strips the two routing tags only, so the ping stays a ping.
        inbound = email_intake._clean_subject(message["Subject"])
        self.assertTrue(inbound.startswith("[loopback] "))
        self.assertEqual(loopback.subject_kind(inbound), loopback.PING_WORD)

    def test_ping_requires_peer_address(self) -> None:
        with self.assertRaises(cli.ConfigError):
            self.cli(to=None)

    def test_ping_resolves_configured_peer_name(self) -> None:
        code, output = self.cli(to="office")
        self.assertEqual(code, 0)
        self.assertIn("queued loopback ping", output)
        ping = self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'loopback'"
        ).fetchone()
        self.assertEqual(ping["recipients"], PEER)
        row = self.conn.execute(
            "SELECT * FROM audit WHERE action = ?", (loopback.SENT_ACTION,)
        ).fetchone()
        detail = json.loads(row["detail_json"])
        self.assertEqual(row["target"], PEER)
        self.assertEqual(detail["peer"], PEER)

    def test_ping_rejects_unknown_peer_name(self) -> None:
        with self.assertRaises(cli.ConfigError):
            self.cli(to="nowhere")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0
        )

    def test_shipped_loopback_schedule_resolves_configured_peer(self) -> None:
        shipped = Path(__file__).resolve().parents[2] / "system" / "config" / "schedules.json"
        schedules = json.loads(shipped.read_text(encoding="utf-8"))
        spec = next(
            item
            for item in schedules
            if item.get("id") == "sched_ops_loopback_weekly"
        )
        self.assertIn("--to office", spec["body"])
        self.assertNotIn("office@example.com", spec["body"])
        code, _ = self.cli(to="office")
        self.assertEqual(code, 0)
        ping = self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'loopback'"
        ).fetchone()
        self.assertEqual(ping["recipients"], PEER)

    def test_stale_reporting_ignores_unconfigured_peer(self) -> None:
        bogus = "office@example.com"
        sent_at = db.iso_shift(-3 * 3600)
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO audit(ts, actor, action, target, detail_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    sent_at,
                    "outbox",
                    loopback.SENT_ACTION,
                    bogus,
                    json.dumps(
                        {"peer": bogus, "message_id": "<bogus@x>", "sent_at": sent_at}
                    ),
                ),
            )
        loopback.record_receipt(
            self.conn,
            peer=PEER,
            message_id="<real-receipt@x>",
            subject="[loopback] office ping ping_real",
            received_at=db.iso(),
        )
        code, output = self.cli(loopback_command="status", json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual([item["peer"] for item in payload["peers"]], [PEER])
        self.assertTrue(payload["peers"][0]["healthy"])
        raw = loopback.status(self.conn)["peers"]
        self.assertEqual([item["peer"] for item in raw], [bogus, PEER])
        self.assertTrue(raw[0]["stale"])
        self.assertTrue(raw[1]["healthy"])
        self.assertEqual(self.reports_to_main(), [])

        code, output = self.status_cmd(json=True)
        self.assertEqual(code, 0)
        status = json.loads(output)
        self.assertEqual(status["stale_loopback"], [])
        self.assertEqual(
            [item["peer"] for item in status["loopback"]["peers"]], [PEER]
        )

    def test_receipt_recorded_only_for_ping_subject(self) -> None:
        self.assertIsNone(
            loopback.record_receipt(
                self.conn, peer=PEER, message_id="<plain@x>", subject="weekly report"
            )
        )
        receipt = loopback.record_receipt(
            self.conn,
            peer=PEER,
            message_id="<ping@x>",
            subject="[loopback] office ping ping_123",
        )
        self.assertIsNotNone(receipt)
        # The same Message-ID is idempotent.
        loopback.record_receipt(
            self.conn,
            peer=PEER,
            message_id="<ping@x>",
            subject="[loopback] office ping ping_123",
        )
        self.assertEqual(self.audit_actions().count(loopback.RECEIVED_ACTION), 1)

    def test_status_healthy_after_round_trip(self) -> None:
        self.cli()
        loopback.record_receipt(
            self.conn,
            peer=PEER,
            message_id="<ping-back@x>",
            subject="[loopback] office ping ping_123",
        )
        report = loopback.status(self.conn)
        entry = report["peers"][0]
        self.assertEqual(entry["peer"], PEER)
        self.assertIsNotNone(entry["last_sent"])
        self.assertIsNotNone(entry["last_received"])
        self.assertTrue(entry["healthy"])
        self.assertFalse(entry["stale"])

    def test_status_stale_when_receipt_is_over_seven_days_old(self) -> None:
        self.cli()
        loopback.record_receipt(
            self.conn,
            peer=PEER,
            message_id="<old@x>",
            subject="[loopback] office ping ping_old",
            received_at="2026-01-01T00:00:00Z",
        )
        entry = loopback.status(self.conn)["peers"][0]
        self.assertFalse(entry["healthy"])
        self.assertTrue(entry["stale"])

    def test_status_stale_when_last_send_and_receipt_are_over_seven_days_old(self) -> None:
        # An unanswered send older than the window still counts as stale.
        self.seed_event(
            loopback.RECEIVED_ACTION, db.iso_shift(-12 * 86400), "<old-receipt@x>"
        )
        self.seed_event(loopback.SENT_ACTION, db.iso_shift(-10 * 86400), "<old-send@x>")
        entry = loopback.status(self.conn)["peers"][0]
        self.assertFalse(entry["healthy"])
        self.assertTrue(entry["stale"])

    def test_status_healthy_when_fresh_receipt_is_followed_by_a_new_ping(self) -> None:
        """A ping queued after a good receipt must not flip the peer stale."""
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-20T11:59:00Z", "<receipt@x>")
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T12:00:00Z", "<ping@x>")
        entry = loopback.status(self.conn, now="2026-11-20T12:00:00Z")["peers"][0]
        self.assertEqual(entry["last_sent"], "2026-11-20T12:00:00Z")
        self.assertEqual(entry["last_received"], "2026-11-20T11:59:00Z")
        self.assertTrue(entry["healthy"])
        self.assertFalse(entry["stale"])

    def test_status_healthy_when_send_is_still_inside_the_grace_window(self) -> None:
        """Send 60s after a receipt: the round trip is in flight, not broken."""
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-20T11:59:00Z", "<receipt@x>")
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T12:00:00Z", "<ping@x>")
        now = "2026-11-20T12:01:00Z"
        entry = loopback.status(self.conn, now=now)["peers"][0]
        self.assertTrue(entry["healthy"])
        self.assertFalse(entry["stale"])
        self.assertEqual(loopback.stale_peers(self.conn, now=now), [])

    def test_status_stale_when_unanswered_send_outlives_the_grace_window(self) -> None:
        """A send older than the grace window with no receipt is a failure."""
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T11:00:00Z", "<ping@x>")
        now = "2026-11-20T12:11:00Z"
        entry = loopback.status(self.conn, now=now)["peers"][0]
        self.assertFalse(entry["healthy"])
        self.assertTrue(entry["stale"])
        self.assertEqual(
            [item["peer"] for item in loopback.stale_peers(self.conn, now=now)],
            [PEER],
        )

    def test_status_healthy_for_the_reported_live_pair(self) -> None:
        """12:17:06Z send after a 12:00:44Z receipt is inside grace, not stale."""
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-20T12:00:44Z", "<receipt@x>")
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T12:17:06Z", "<ping@x>")
        entry = loopback.status(self.conn, now="2026-11-20T12:20:00Z")["peers"][0]
        self.assertTrue(entry["healthy"])
        self.assertFalse(entry["stale"])

    def test_status_stale_when_later_send_outlives_grace_despite_fresh_receipt(
        self,
    ) -> None:
        """A fresh receipt does not excuse a send unanswered past the grace window."""
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-20T06:00:00Z", "<receipt@x>")
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T08:00:00Z", "<ping@x>")
        entry = loopback.status(self.conn, now="2026-11-20T12:00:00Z")["peers"][0]
        self.assertFalse(entry["healthy"])
        self.assertTrue(entry["stale"])

    def test_status_stale_with_no_receipt_at_all(self) -> None:
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T12:00:00Z", "<ping@x>")
        entry = loopback.status(self.conn, now="2026-11-20T12:30:00Z")["peers"][0]
        self.assertIsNone(entry["last_received"])
        self.assertFalse(entry["healthy"])
        self.assertTrue(entry["stale"])

    def test_status_grace_window_is_configurable(self) -> None:
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-20T06:00:00Z", "<receipt@x>")
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T08:00:00Z", "<ping@x>")
        wide = loopback.status(
            self.conn, now="2026-11-20T12:00:00Z", grace_minutes=300
        )["peers"][0]
        self.assertTrue(wide["healthy"])
        narrow = loopback.status(
            self.conn, now="2026-11-20T12:00:00Z", grace_minutes=30
        )["peers"][0]
        self.assertTrue(narrow["stale"])

    def test_configured_grace_reads_env(self) -> None:
        self.assertEqual(loopback.configured_grace(self.settings), 60)
        self.settings.env["AGENTS_LOOPBACK_GRACE_MINUTES"] = "180"
        self.assertEqual(loopback.configured_grace(self.settings), 180)

    def test_status_stale_when_receipt_ages_out_behind_a_newer_send(self) -> None:
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-10T12:00:00Z", "<receipt@x>")
        self.seed_event(loopback.SENT_ACTION, "2026-11-20T11:59:00Z", "<ping@x>")
        entry = loopback.status(self.conn, now="2026-11-20T12:00:00Z")["peers"][0]
        self.assertFalse(entry["healthy"])
        self.assertTrue(entry["stale"])

    def test_status_healthy_when_old_send_was_already_answered(self) -> None:
        """An old send is answered by any later receipt, not just a newer one."""
        self.seed_event(loopback.SENT_ACTION, "2026-11-10T12:00:00Z", "<ping@x>")
        self.seed_event(loopback.RECEIVED_ACTION, "2026-11-20T11:59:00Z", "<receipt@x>")
        entry = loopback.status(self.conn, now="2026-11-20T12:00:00Z")["peers"][0]
        self.assertTrue(entry["healthy"])
        self.assertFalse(entry["stale"])

    def test_json_shape_is_stable(self) -> None:
        self.cli()
        code, output = self.cli(loopback_command="status", json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(set(payload), {"stale_days", "grace_minutes", "peers"})
        self.assertEqual(payload["stale_days"], 7)
        self.assertEqual(payload["grace_minutes"], 60)
        self.assertEqual(len(payload["peers"]), 1)
        self.assertEqual(
            set(payload["peers"][0]),
            {
                "peer",
                "last_sent",
                "last_sent_message_id",
                "last_received",
                "last_received_message_id",
                "healthy",
                "stale",
            },
        )

    def status_cmd(self, **overrides) -> tuple[int, str]:
        args = argparse.Namespace(home=str(self.home), json=False)
        for key, value in overrides.items():
            setattr(args, key, value)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_status(args)
        return code, buffer.getvalue()

    def reports_to_main(self) -> list:
        return self.conn.execute(
            "SELECT * FROM messages WHERE recipient = 'main' AND type = 'report'"
        ).fetchall()

    def test_fresh_loopback_raises_no_line_and_no_message(self) -> None:
        self.cli()
        loopback.record_receipt(
            self.conn,
            peer=PEER,
            message_id="<ping-back@x>",
            subject="[loopback] office ping ping_123",
        )
        code, output = self.status_cmd()
        self.assertEqual(code, 0)
        self.assertNotIn("loopback STALE", output)
        code, output = self.status_cmd(json=True)
        payload = json.loads(output)
        self.assertEqual(payload["stale_loopback"], [])
        self.assertEqual(self.reports_to_main(), [])

    def test_stale_peer_raises_one_report_and_status_surfaces_it(self) -> None:
        # No receipt inside the window: a real stale episode.
        self.seed_event(
            loopback.RECEIVED_ACTION, db.iso_shift(-12 * 86400), "<old-receipt@x>"
        )
        self.seed_event(loopback.SENT_ACTION, db.iso_shift(-10 * 86400), "<old-send@x>")
        code, output = self.cli(loopback_command="status", json=True)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["peers"][0]["stale"])
        reports = self.reports_to_main()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["sender"], "ops")
        self.assertIn(PEER, reports[0]["subject"])

        # Re-running the check while nothing changed must not spam main.
        self.cli(loopback_command="status", json=True)
        self.status_cmd()
        self.status_cmd(json=True)
        self.assertEqual(len(self.reports_to_main()), 1)

        code, output = self.status_cmd()
        self.assertIn("loopback STALE", output)
        code, output = self.status_cmd(json=True)
        payload = json.loads(output)
        self.assertEqual([item["peer"] for item in payload["stale_loopback"]], [PEER])

        # A new ping starts a new episode, so the alert re-arms.
        self.cli()
        self.cli(loopback_command="status", json=True)
        self.assertEqual(len(self.reports_to_main()), 2)

    def intake_settings(self) -> Settings:
        return Settings(
            home=self.home,
            file_env={
                "AGENTS_IMAP_HOST": "imap.example.test",
                "AGENTS_SMTP_HOST": "smtp.example.test",
                "AGENTS_SMTP_USER": "home@example.test",
                "AGENTS_SMTP_PASSWORD": "secret",
                "AGENTS_EMAIL_TO": "agents@example.test",
                "AGENTS_EMAIL_FROM": "home@example.test",
                "AGENTS_LOCATION": "home",
                "AGENTS_LOCATION_PEERS": "office=office@example.test",
            },
            env={},
        )

    def ingest_mail(self, settings: Settings, parsed: dict) -> dict:
        return email_intake.ingest(
            self.conn, settings, Org.load(self.settings.org_config_path), parsed
        )

    def inbound(self, **overrides) -> dict:
        parsed = {
            "message_id": "<peer-ping@x>",
            "sender": PEER,
            "target": "main",
            "subject": "[loopback] office ping ping_abc",
            "kind": "action",
            "expects_reply": False,
            "auto_submitted": "",
            "auth_ok": True,
            "references": [],
            "in_reply_to": "",
            "type": "task",
            "project": None,
            "priority": "normal",
            "origin_site": None,
            "attachments": [],
            "received_at": "2026-11-20T00:00:00Z",
            "body": "ping",
            "subject_raw": "[loopback] office ping ping_abc",
        }
        parsed.update(overrides)
        return parsed

    def test_intake_records_arrival_without_queueing_work(self) -> None:
        settings = self.intake_settings()
        config = email_intake.load_config(settings)
        self.assertIsNotNone(config)
        result = self.ingest_mail(settings, self.inbound())
        self.assertEqual(result["status"], "loopback")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0
        )
        entry = loopback.status(self.conn)["peers"][0]
        self.assertEqual(entry["last_received"], "2026-11-20T00:00:00Z")

    def test_cleaned_subject_still_counts_as_loopback(self) -> None:
        """_clean_subject strips [loopback], so detection must use the raw subject."""
        settings = self.intake_settings()
        raw = EmailMessage()
        raw["From"] = PEER
        raw["To"] = "agents@example.test"
        raw["Subject"] = "[loopback] office receipt ping_abc"
        raw["Message-ID"] = "<peer-receipt@x>"
        raw["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        raw.set_content("Loopback receipt.")
        parsed = email_intake.parse_message(
            raw.as_bytes(), settings=settings, org=Org.load(self.settings.org_config_path)
        )
        self.assertNotIn("[loopback]", parsed["subject"])

        result = self.ingest_mail(settings, parsed)

        self.assertEqual(result["status"], "loopback")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        entry = loopback.status(self.conn)["peers"][0]
        self.assertEqual(entry["last_received"], parsed["received_at"])
        self.assertEqual(entry["last_received_message_id"], "<peer-receipt@x>")
        self.assertIsNone(result["echo"])

    def test_intake_answers_ping_with_receipt(self) -> None:
        settings = self.intake_settings()
        result = self.ingest_mail(settings, self.inbound())
        echo = self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'loopback'"
        ).fetchone()
        self.assertIsNotNone(echo)
        self.assertEqual(result["echo"], echo["id"])
        self.assertEqual(echo["recipients"], PEER)
        self.assertEqual(echo["subject"], "[loopback] home receipt ping_abc")
        self.assertEqual(echo["in_reply_to"], "<peer-ping@x>")
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = ?", (loopback.ECHOED_ACTION,)
            ).fetchone()
        )

    def test_intake_detects_ping_kept_behind_routing_tags(self) -> None:
        """The wire subject carries the routing tags in front of [loopback]."""
        settings = self.intake_settings()
        result = self.ingest_mail(
            settings,
            self.inbound(
                subject="[loopback] office ping ping_abc",
                subject_raw="[agents] [office] [loopback] office ping ping_abc",
            ),
        )
        self.assertEqual(result["status"], "loopback")
        self.assertEqual(result["echo"] is not None, True)
        entry = loopback.status(self.conn)["peers"][0]
        self.assertEqual(entry["last_received"], "2026-11-20T00:00:00Z")

    def test_intake_detects_bare_site_ping_subject(self) -> None:
        """A peer that drops [loopback] still sends '<site> ping <token>'."""
        settings = self.intake_settings()
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-bare@x>",
                subject=f"office ping {PING_TOKEN}",
                subject_raw=f"office ping {PING_TOKEN}",
            ),
        )
        self.assertEqual(result["status"], "loopback")
        self.assertIsNotNone(result["echo"])
        entry = loopback.status(self.conn)["peers"][0]
        self.assertEqual(entry["last_received"], "2026-11-20T00:00:00Z")

    def test_intake_detects_ping_on_first_body_line(self) -> None:
        settings = self.intake_settings()
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-body@x>",
                subject="office check-in",
                subject_raw="office check-in",
                body=f"[loopback] office ping {PING_TOKEN}\n\nrest of the mail",
            ),
        )
        self.assertEqual(result["status"], "loopback")
        self.assertIsNotNone(result["echo"])

    def test_intake_detects_first_body_line_case_insensitively(self) -> None:
        """Prefix matching is case-insensitive, so the body line must be too."""
        settings = self.intake_settings()
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-body-case@x>",
                subject="office check-in",
                subject_raw="office check-in",
                body=f"[Loopback] office ping {PING_TOKEN}\n\nrest of the mail",
            ),
        )
        self.assertEqual(result["status"], "loopback")
        self.assertIsNotNone(result["echo"])

    def test_intake_ignores_ordinary_site_ping_subject(self) -> None:
        """'office ping check' is ordinary mail, not a synthetic token ping."""
        settings = self.intake_settings()
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-ordinary@x>",
                subject="office ping check",
                subject_raw="office ping check",
                body="could you check the office link?",
            ),
        )
        self.assertNotEqual(result["status"], "loopback")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = ?", (loopback.RECEIVED_ACTION,)
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind = 'loopback'").fetchone()[0],
            0,
        )

    def test_intake_does_not_echo_a_bare_receipt(self) -> None:
        settings = self.intake_settings()
        subject = f"office receipt {PING_TOKEN}"
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-bare-receipt@x>",
                subject=subject,
                subject_raw=subject,
            ),
        )
        self.assertEqual(result["status"], "loopback")
        self.assertIsNone(result["echo"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = ?", (loopback.RECEIVED_ACTION,)
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind = 'loopback'").fetchone()[0],
            0,
        )

    def test_site_subject_re_accepts_generated_tokens(self) -> None:
        """The bare-subject pattern must track db.new_id('ping') exactly."""
        token = db.new_id("ping")
        self.assertIsNotNone(loopback.SITE_SUBJECT_RE.match(f"office ping {token}"))
        self.assertIsNotNone(loopback.SITE_SUBJECT_RE.match(f"office receipt {token}"))
        self.assertIsNone(loopback.SITE_SUBJECT_RE.match("office ping ping_pong"))

    def test_intake_ignores_loopback_mention_mid_body(self) -> None:
        settings = self.intake_settings()
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-mention@x>",
                subject="office check-in",
                subject_raw="office check-in",
                body=f"hello\n[loopback] office ping {PING_TOKEN}",
                in_reply_to="",
            ),
        )
        self.assertNotEqual(result["status"], "loopback")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = ?", (loopback.RECEIVED_ACTION,)
            ).fetchone()[0],
            0,
        )

    def test_reingest_same_message_id_is_idempotent(self) -> None:
        settings = self.intake_settings()
        parsed = self.inbound()
        self.ingest_mail(settings, parsed)
        self.ingest_mail(settings, parsed)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_messages").fetchone()[0], 1
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM audit WHERE action = ?", (loopback.RECEIVED_ACTION,)
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind = 'loopback'").fetchone()[0],
            1,
        )

    def test_intake_keeps_wire_message_id(self) -> None:
        settings = self.intake_settings()
        raw = EmailMessage()
        raw["From"] = PEER
        raw["To"] = "agents@example.test"
        raw["Subject"] = f"office ping {PING_TOKEN}"
        raw["Message-ID"] = "<peer-wire-id@x>"
        raw["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        raw.set_content("Loopback ping.")
        parsed = email_intake.parse_message(
            raw.as_bytes(), settings=settings, org=Org.load(self.settings.org_config_path)
        )
        self.assertEqual(parsed["message_id"], "<peer-wire-id@x>")

        self.ingest_mail(settings, parsed)
        stored = self.conn.execute(
            "SELECT message_id, status FROM email_messages"
        ).fetchone()
        self.assertEqual(stored["message_id"], "<peer-wire-id@x>")
        entry = loopback.status(self.conn)["peers"][0]
        self.assertEqual(entry["last_received_message_id"], "<peer-wire-id@x>")

    def test_intake_does_not_echo_a_receipt(self) -> None:
        settings = self.intake_settings()
        subject = "[loopback] office receipt ping_abc"
        result = self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-receipt@x>",
                subject=subject,
                subject_raw=subject,
            ),
        )
        self.assertEqual(result["status"], "loopback")
        self.assertIsNone(result["echo"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0
        )

    def test_ping_round_trip_is_healthy_once_the_peer_echoes(self) -> None:
        self.cli()
        ping = self.conn.execute("SELECT * FROM outbox WHERE kind = 'loopback'").fetchone()
        # No receipt has ever arrived, so the peer is not yet healthy.
        self.assertTrue(loopback.status(self.conn)["peers"][0]["stale"])
        subject = loopback.receipt_subject(loopback.subject_token(ping["subject"]), "office")
        settings = self.intake_settings()
        self.ingest_mail(
            settings,
            self.inbound(
                message_id="<peer-receipt@x>",
                subject=subject,
                subject_raw=subject,
                received_at=db.iso(),
            ),
        )
        entry = loopback.status(self.conn)["peers"][0]
        self.assertTrue(entry["healthy"])
        self.assertFalse(entry["stale"])


if __name__ == "__main__":
    unittest.main()
