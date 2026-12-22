"""Peer DB snapshot transfer over email (office -> home).

Run with:  python3 -m unittest system.tests.test_snapshot_transfer -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import attachments, cli, db, email_intake, outbox, snapshot  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

OFFICE = "office@example.test"
HOME = "home@example.test"
HUMAN = "human@example.test"


def _write_home(home: Path, env_text: str) -> None:
    (home / "copilot.env").write_text(env_text, encoding="utf-8")
    config = home / "system" / "config" / "org.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
        encoding="utf-8",
    )


class SnapshotTransferTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.office_home = self.base / "office"
        self.home_home = self.base / "home"
        self.office_home.mkdir()
        self.home_home.mkdir()
        _write_home(
            self.office_home,
            "AGENTS_SMTP_HOST=smtp.example.test\n"
            "AGENTS_EMAIL_TO=home@example.test\n"
            f"AGENTS_EMAIL_FROM={OFFICE}\n"
            "AGENTS_LOCATION=office\n"
            f"AGENTS_LOCATION_PEERS=home={HOME}\n",
        )
        _write_home(
            self.home_home,
            "AGENTS_SMTP_HOST=smtp.example.test\n"
            "AGENTS_IMAP_HOST=imap.example.test\n"
            f"AGENTS_IMAP_USER={HOME}\n"
            "AGENTS_IMAP_PASSWORD=secret\n"
            f"AGENTS_EMAIL_TO={HOME}\n"
            f"AGENTS_EMAIL_FROM={HOME}\n"
            f"AGENTS_EMAIL_ALLOWED_SENDERS={HUMAN}\n"
            "AGENTS_LOCATION=home\n"
            f"AGENTS_LOCATION_PEERS=office={OFFICE}\n",
        )
        self.office_settings = Settings.load(self.office_home, env={})
        self.home_settings = Settings.load(self.home_home, env={})
        self.assertTrue(str(self.office_settings.org_config_path).startswith(str(self.office_home)))
        self.assertTrue(str(self.home_settings.org_config_path).startswith(str(self.home_home)))
        self.office_conn = db.connect(self.office_settings.db_path)
        self.home_conn = db.connect(self.home_settings.db_path)
        db.init_db(self.office_conn)
        db.init_db(self.home_conn)
        self.home_org = Org(
            agents={"main": AgentConfig(name="main")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home_settings.org_config_path,
        )

    def tearDown(self) -> None:
        self.office_conn.close()
        self.home_conn.close()
        self._tmp.cleanup()

    def _send(self, payload_name: str, payload: bytes, *, chunk_bytes: int = 1024) -> dict:
        source = self.base / payload_name
        source.write_bytes(payload)
        return snapshot.send(
            self.office_conn,
            self.office_settings,
            source,
            to="home",
            agent="ops",
            chunk_bytes=chunk_bytes,
        )

    def _drain(self) -> list[bytes]:
        sent = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def send_message(self, message):
                sent.append(message.as_bytes())

        with mock.patch.object(outbox.smtplib, "SMTP", return_value=FakeSMTP()):
            result = outbox.drain(self.office_conn, self.office_settings, limit=50)
        self.assertEqual(result["sent"], len(sent))
        return sent

    def _deliver(self, raw_emails: list[bytes], *, authenticated: bool = True) -> list[dict]:
        outcomes = []
        for raw in raw_emails:
            if authenticated:
                raw = (
                    b"Authentication-Results: mx.example.test; dkim=pass spf=pass dmarc=pass\n"
                    + raw
                )
            parsed = email_intake.parse_message(
                raw, settings=self.home_settings, org=self.home_org
            )
            outcomes.append(
                email_intake.ingest(
                    self.home_conn, self.home_settings, self.home_org, parsed
                )
            )
        return outcomes

    def test_chunked_snapshot_round_trips_opaquely(self) -> None:
        payload = b"\x1f\x8b\x08\x00" + bytes(range(256)) * 16  # gzip-like opaque bytes
        result = self._send("upstream-app.dump.gz", payload, chunk_bytes=1024)
        self.assertEqual(result["chunks"], 5)
        self.assertEqual(result["size"], len(payload))
        rows = self.office_conn.execute("SELECT status, kind FROM outbox ORDER BY created_at").fetchall()
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row["status"] == "queued" and row["kind"] == "snapshot" for row in rows))

        sent = self._drain()
        self.assertEqual(len(sent), 6)
        # Deliver out of order: manifest every-where but chunks in reverse first.
        outcomes = self._deliver(list(reversed(sent[1:])) + [sent[0]])
        self.assertTrue(all(item["status"] == "snapshot" for item in outcomes), outcomes)

        stored = self.home_home / "inbox" / "snapshots" / result["snapshot_id"]
        self.assertTrue(stored.is_dir())
        self.assertTrue((stored / "manifest.json").is_file())
        self.assertEqual(list((self.home_home / "inbox").glob("attachments/*/*")), [])
        self.assertEqual(self.home_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.assertEqual(self.home_conn.execute("SELECT COUNT(*) FROM email_attachments").fetchone()[0], 0)

        status = snapshot.status(self.home_settings, result["snapshot_id"])[0]
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["chunks_received"], 5)
        self.assertEqual(status["chunks_total"], 5)

        verified = snapshot.verify(self.home_settings, result["snapshot_id"])
        self.assertTrue(verified["ok"], verified)

        out = self.base / "home" / "materialized.dump.gz"
        materialized = snapshot.materialize(self.home_settings, result["snapshot_id"], out)
        self.assertTrue(materialized["verified"])
        self.assertEqual(out.read_bytes(), payload)
        self.assertEqual(materialized["sha256"], result["sha256"])
        self.assertEqual(
            sorted(path.name for path in (self.base / "home").iterdir()),
            ["copilot.env", "inbox", "materialized.dump.gz", "runtime", "system"],
        )

    def test_missing_chunk_and_tampering_block_materialize(self) -> None:
        payload = b"abcdefgh" * 300
        result = self._send("db.dump", payload, chunk_bytes=1024)
        sent = self._drain()
        outcomes = self._deliver(sent[:-1])  # drop the last chunk
        self.assertTrue(all(item["status"] == "snapshot" for item in outcomes))

        status = snapshot.status(self.home_settings, result["snapshot_id"])[0]
        self.assertEqual(status["state"], "incomplete")
        self.assertEqual(status["missing"], [result["chunks"]])
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.materialize(self.home_settings, result["snapshot_id"], self.base / "out.dump")

        # Deliver the missing chunk, then tamper with a stored chunk's bytes.
        self.assertEqual(self._deliver([sent[-1]])[0]["status"], "snapshot")
        chunk = self.home_home / "inbox" / "snapshots" / result["snapshot_id"] / "chunks" / "chunk-0001.bin"
        raw = bytearray(chunk.read_bytes())
        raw[0] ^= 0xFF
        chunk.write_bytes(bytes(raw))
        self.assertFalse(snapshot.verify(self.home_settings, result["snapshot_id"])["ok"])
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.materialize(self.home_settings, result["snapshot_id"], self.base / "out.dump")
        self.assertFalse((self.base / "out.dump").exists())

    def test_only_authenticated_configured_peer_is_accepted(self) -> None:
        result = self._send("db.dump", b"snapshot-bytes" * 100, chunk_bytes=1024)
        sent = self._drain()
        self.assertTrue(self._deliver(sent[:1], authenticated=False)[0]["status"] == "rejected")

        # A configured, allowlisted human is still not a snapshot peer.
        raw = sent[1].replace(b"From: office@example.test", b"From: human@example.test", 1)
        raw = b"Authentication-Results: mx.example.test; dkim=pass spf=pass dmarc=pass\n" + raw
        parsed = email_intake.parse_message(raw, settings=self.home_settings, org=self.home_org)
        outcome = email_intake.ingest(self.home_conn, self.home_settings, self.home_org, parsed)
        self.assertEqual(outcome["status"], "snapshot_rejected")
        self.assertIn("not a configured peer", outcome["snapshot"]["error"])
        snap_dir = self.home_home / "inbox" / "snapshots" / result["snapshot_id"]
        self.assertFalse((snap_dir / "chunks").exists())
        self.assertEqual(list((self.home_home / "inbox").glob("attachments/*/*")), [])

    def test_corrupt_or_mismatched_part_is_rejected_without_storage(self) -> None:
        from email.message import EmailMessage

        snap_id = db.new_id("snap")
        message = EmailMessage()
        message["From"] = OFFICE
        message["To"] = HOME
        message["Subject"] = f"snapshot {snap_id} chunk 1/1"
        message["Message-ID"] = "<corrupt-chunk@example.test>"
        message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        message.set_content("snapshot body")
        message.add_attachment(
            b"not base64!",
            maintype="text",
            subtype="plain",
            filename=f"agents-snapshot-chunk-{snap_id}-0001.txt",
        )
        parsed = email_intake.parse_message(
            message.as_bytes(), settings=self.home_settings, org=self.home_org
        )
        self.assertEqual(len(parsed["snapshot_parts"]), 1)
        outcome = email_intake.ingest(
            self.home_conn, self.home_settings, self.home_org, parsed
        )
        self.assertEqual(outcome["status"], "snapshot_rejected")
        self.assertFalse((self.home_home / "inbox" / "snapshots" / snap_id).exists())
        self.assertEqual(list((self.home_home / "inbox").glob("attachments/*/*")), [])

    def test_general_human_attachment_rules_are_unchanged(self) -> None:
        # A human .gz attachment is still refused by the general inbound path.
        from email.message import EmailMessage

        message = EmailMessage()
        message["From"] = HUMAN
        message["To"] = HOME
        message["Subject"] = "dump"
        message["Message-ID"] = "<human-dump@example.test>"
        message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        message.set_content("see attached")
        message.add_attachment(b"\x1f\x8bnot a text", maintype="application", subtype="gzip", filename="db.dump.gz")
        parsed = email_intake.parse_message(
            message.as_bytes(), settings=self.home_settings, org=self.home_org
        )
        self.assertEqual(parsed["snapshot_parts"], [])
        outcome = email_intake.ingest(self.home_conn, self.home_settings, self.home_org, parsed)
        self.assertEqual(outcome["status"], "accepted")
        row = self.home_conn.execute("SELECT status, reason FROM email_attachments").fetchone()
        self.assertEqual(row["status"], "rejected")
        self.assertTrue(row["reason"])

    def test_manifest_cross_checks_and_duplicate_chunks(self) -> None:
        payload = b"x" * 2500
        result = self._send("db.dump", payload, chunk_bytes=1024)
        sent = self._drain()
        # Duplicate chunk first (idempotent), then manifest and remaining chunks.
        outcomes = self._deliver([sent[1], sent[1]] + sent[0:1] + sent[2:])
        self.assertTrue(all(item["status"] == "snapshot" for item in outcomes), outcomes)
        self.assertTrue(outcomes[1]["snapshot"]["duplicate"])
        status = snapshot.status(self.home_settings, result["snapshot_id"])[0]
        self.assertEqual(status["state"], "complete")
        out = self.base / "out.dump"
        snapshot.materialize(self.home_settings, result["snapshot_id"], out)
        self.assertEqual(out.read_bytes(), payload)

        # Refuses to overwrite an existing output without --force.
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.materialize(self.home_settings, result["snapshot_id"], out)
        snapshot.materialize(self.home_settings, result["snapshot_id"], out, force=True)
        self.assertEqual(out.read_bytes(), payload)

    def test_budgets_and_chunk_size_bounds(self) -> None:
        self.assertLess(
            len(snapshot._b64_lines(b"\x00" * snapshot.MAX_CHUNK_BYTES))
            + 512,
            attachments.MAX_FILE_BYTES,
        )
        source = self.base / "db.dump"
        source.write_bytes(b"abc")
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.send(
                self.office_conn,
                self.office_settings,
                source,
                to="home",
                chunk_bytes=snapshot.MAX_CHUNK_BYTES + 1,
            )
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.send(
                self.office_conn,
                self.office_settings,
                source,
                to="not-a-peer",
            )
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.send(
                self.office_conn,
                self.office_settings,
                source,
                to=HUMAN,
            )

    def test_prune_removes_only_old_snapshots(self) -> None:
        old = self._send("old.dump", b"old" * 500, chunk_bytes=1024)
        new = self._send("new.dump", b"new" * 500, chunk_bytes=1024)
        self.assertTrue(
            all(item["status"] == "snapshot" for item in self._deliver(self._drain()))
        )
        old_dir = self.home_home / "inbox" / "snapshots" / old["snapshot_id"]
        past = time.time() - 3 * 24 * 3600
        for path in list(old_dir.rglob("*")) + [old_dir]:
            os.utime(path, (past, past))

        dry = snapshot.prune(self.home_settings, days=2, dry_run=True)
        self.assertEqual(dry["snapshots"], 1)
        self.assertTrue(old_dir.is_dir())
        report = snapshot.prune(self.home_settings, days=2)
        self.assertEqual(report["snapshots"], 1)
        self.assertFalse(old_dir.exists())
        self.assertTrue((self.home_home / "inbox" / "snapshots" / new["snapshot_id"]).is_dir())

    def test_cli_send_and_materialize(self) -> None:
        source = self.base / "cli.dump"
        source.write_bytes(b"cli-payload" * 200)
        args = argparse.Namespace(
            home=str(self.office_home),
            snapshot_command="send",
            file=str(source),
            to="home",
            name=None,
            agent="ops",
            chunk_bytes=1024,
            json=True,
        )
        out = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                "AGENTS_SMTP_HOST": "smtp.example.test",
                "AGENTS_EMAIL_TO": HOME,
                "AGENTS_EMAIL_FROM": OFFICE,
                "AGENTS_LOCATION": "office",
                "AGENTS_LOCATION_PEERS": f"home={HOME}",
            },
            clear=True,
        ), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_snapshot(args), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["peer"], "home")

        sent = self._drain()
        self.assertTrue(all(item["status"] == "snapshot" for item in self._deliver(sent)))
        target = self.base / "cli-out.dump"
        args = argparse.Namespace(
            home=str(self.home_home),
            snapshot_command="materialize",
            snapshot_id=result["snapshot_id"],
            out=str(target),
            force=False,
            json=True,
        )
        out = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                "AGENTS_LOCATION": "home",
                "AGENTS_LOCATION_PEERS": f"office={OFFICE}",
            },
            clear=True,
        ), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_snapshot(args), 0)
        self.assertEqual(target.read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
