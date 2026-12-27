"""Phase 3 tailscale peer transport: config, HTTP ingress and outbox delivery.

Run with:  python3 -m unittest system.tests.test_tailscale_transport -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, outbox, snapshot, tailscale, web  # noqa: E402
from agentsctl.config import AgentConfig, ConfigError, Org, Settings  # noqa: E402

SECRET = "peer-secret-value"
PEER = "laptop"


def _org(home: Path) -> Org:
    return Org(
        agents={
            "main": AgentConfig(name="main"),
            "ops": AgentConfig(name="ops"),
        },
        projects={},
        schedules=[],
        defaults={},
        source=home / "system" / "config" / "org.json",
    )


def _settings(home: Path, env_text: str) -> Settings:
    (home / "copilot.env").write_text(env_text, encoding="utf-8")
    config = home / "system" / "config" / "org.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"agents": {"main": {"role": "Chief of Staff"}, "ops": {"role": "Ops"}}, "projects": {}, "schedules": []}),
        encoding="utf-8",
    )
    return Settings.load(home, env={})


class TailscaleConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rejects_public_or_unspecified_bind(self) -> None:
        for host in ("0.0.0.0", "192.168.1.10", "8.8.8.8", "example.com"):
            settings = Settings(
                home=self.home,
                file_env={},
                env={
                    "AGENTS_TRANSPORT_TAILSCALE": "on",
                    "AGENTS_TAILSCALE_BIND": host,
                },
            )
            with self.assertRaises(ConfigError, msg=host):
                tailscale.bind(settings)

    def test_valid_loopback_or_tailnet_peers_only(self) -> None:
        settings = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_TRANSPORT_TAILSCALE": "on",
                "AGENTS_TAILSCALE_BIND": "127.0.0.1",
                "AGENTS_TAILSCALE_PORT": "8789",
                "AGENTS_TRANSPORT_PEERS": "laptop=100.64.0.11,office=100.64.0.10",
                "AGENTS_PEER_SECRET_LAPTOP": "a",
                "AGENTS_PEER_SECRET_OFFICE": "b",
            },
        )
        report = tailscale.config(settings)
        self.assertTrue(report["enabled"])
        self.assertTrue(report["loopback"])
        self.assertEqual([item["name"] for item in report["peers"]], ["laptop", "office"])
        self.assertEqual(report["missing_secrets"], [])
        # A public peer address is rejected, not silently ignored.
        bad = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_TRANSPORT_TAILSCALE": "on",
                "AGENTS_TRANSPORT_PEERS": "office=203.0.113.5",
            },
        )
        with self.assertRaises(ConfigError):
            tailscale.load_peers(bad)

    def test_off_is_disabled_and_doctor_shows_it_optional(self) -> None:
        settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_TRANSPORT_TAILSCALE": "off"}
        )
        self.assertFalse(tailscale.enabled(settings))
        report = tailscale.describe(settings)
        self.assertFalse(report["enabled"])


class TailscaleEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_TRANSPORT_TAILSCALE": "on",
                "AGENTS_TAILSCALE_PORT": "8789",
                "AGENTS_TAILSCALE_BIND": "127.0.0.1",
                "AGENTS_TRANSPORT_PEERS": "laptop=127.0.0.1",
                "AGENTS_PEER_SECRET_LAPTOP": SECRET,
            },
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = _org(self.home)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def serve(self, settings=None, org=None) -> str:
        settings = settings or self.settings
        bound = type(
            "BoundHandler",
            (web.Handler,),
            {"settings": settings, "org": org or self.org},
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(self, base: str, path: str, payload, *, peer=PEER, secret=SECRET, extra=None):
        data = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
        headers = {"Content-Type": "application/json"}
        if peer is not None:
            headers["X-Agents-Peer"] = peer
        if secret is not None:
            headers["X-Agents-Peer-Secret"] = secret
        if extra:
            headers.update(extra)
        request = Request(base + path, data=data, headers=headers, method="POST")
        try:
            with self._opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def payload(self, **overrides):
        data = {
            "envelope_version": "0",
            "caller_task_id": "task-1",
            "agent": "ops",
            "task_class": "task",
            "subject": "tailnet hello",
            "body": "please run the check",
        }
        data.update(overrides)
        return data

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    def test_wrong_or_missing_secret_is_401_and_writes_nothing(self) -> None:
        base = self.serve()
        for secret in (None, "", "wrong-secret"):
            status, body = self.post(base, "/api/peer/messages", self.payload(), secret=secret)
            self.assertEqual(status, 401, (secret, body))
        status, body = self.post(base, "/api/peer/messages", self.payload(), peer="unknown")
        self.assertEqual(status, 401, body)
        self.assertEqual(self.count(), 0)

    def test_disabled_peer_is_403(self) -> None:
        settings = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_TRANSPORT_TAILSCALE": "on",
                "AGENTS_TAILSCALE_PORT": "8789",
                "AGENTS_TAILSCALE_BIND": "127.0.0.1",
                "AGENTS_TRANSPORT_PEERS": "laptop=127.0.0.1",
                "AGENTS_PEER_SECRET_LAPTOP": SECRET,
                "AGENTS_PEER_ENABLED_LAPTOP": "off",
            },
        )
        base = self.serve(settings=settings)
        status, body = self.post(base, "/api/peer/messages", self.payload())
        self.assertEqual(status, 403, body)
        self.assertEqual(self.count(), 0)

    def test_ingress_enqueues_once_and_replay_is_200(self) -> None:
        # No SMTP/IMAP configuration anywhere in settings: the laptop path must
        # not depend on email.
        base = self.serve()
        status, body = self.post(base, "/api/peer/messages", self.payload())
        self.assertEqual(status, 202, body)
        self.assertFalse(body["idempotent_replay"])
        self.assertEqual(body["transport"], "tailscale")
        self.assertEqual(self.count(), 1)
        row = self.conn.execute("SELECT * FROM messages").fetchone()
        self.assertEqual(row["recipient"], "ops")
        self.assertEqual(row["sender"], "peer:laptop")
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["peer"]["id"], "laptop")
        self.assertEqual(refs["transport"], "tailscale")

        replay_status, replay = self.post(base, "/api/peer/messages", self.payload())
        self.assertEqual(replay_status, 200, replay)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["task_id"], body["task_id"])
        self.assertEqual(self.count(), 1)

        conflict_status, conflict = self.post(
            base, "/api/peer/messages", self.payload(body="a different ask")
        )
        self.assertEqual(conflict_status, 409, conflict)
        self.assertEqual(conflict["error"]["code"], "idempotency_conflict")
        self.assertEqual(self.count(), 1)

    def test_chunked_snapshot_is_stored_opaquely_and_verifies(self) -> None:
        base = self.serve()
        payload = b"\x1f\x8b\x08\x00" + bytes(range(256)) * 12
        chunk_size = 1024
        chunks = [payload[pos:pos + chunk_size] for pos in range(0, len(payload), chunk_size)]
        snapshot_id = db.new_id("snap")
        manifest = {
            "format": snapshot.FORMAT,
            "snapshot_id": snapshot_id,
            "source_site": PEER,
            "filename": "db.dump.gz",
            "size": len(payload),
            "sha256": __import__("hashlib").sha256(payload).hexdigest(),
            "chunk_size": chunk_size,
            "chunks": [
                {
                    "index": position,
                    "size": len(raw),
                    "sha256": __import__("hashlib").sha256(raw).hexdigest(),
                }
                for position, raw in enumerate(chunks, 1)
            ],
            "created_at": db.iso(),
        }
        raw_manifest = json.dumps(manifest).encode("utf-8")
        status, body = self.post(
            base,
            "/api/peer/chunks",
            raw_manifest,
            extra={
                tailscale.HEADER_PART: "manifest",
                tailscale.HEADER_KIND: "snapshot",
                tailscale.HEADER_SNAPSHOT: snapshot_id,
            },
        )
        self.assertEqual(status, 202, body)
        # Duplicate manifest replays 200.
        status, body = self.post(
            base,
            "/api/peer/chunks",
            raw_manifest,
            extra={
                tailscale.HEADER_PART: "manifest",
                tailscale.HEADER_KIND: "snapshot",
                tailscale.HEADER_SNAPSHOT: snapshot_id,
            },
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["duplicate"])

        # Deliver chunks out of order as raw bytes with a sha256 manifest.
        for position, raw in reversed(list(enumerate(chunks, 1))):
            digest = __import__("hashlib").sha256(raw).hexdigest()
            status, body = self.post(
                base,
                "/api/peer/chunks",
                raw,
                extra={
                    tailscale.HEADER_PART: "chunk",
                    tailscale.HEADER_KIND: "snapshot",
                    tailscale.HEADER_SNAPSHOT: snapshot_id,
                    tailscale.HEADER_INDEX: str(position),
                    tailscale.HEADER_TOTAL: str(len(chunks)),
                    tailscale.HEADER_SIZE: str(len(raw)),
                    tailscale.HEADER_SHA256: digest,
                },
            )
            self.assertEqual(status, 202, (position, body))
        # Same chunk again is 200 (duplicate), conflict on same index is 409.
        raw = chunks[0]
        digest = __import__("hashlib").sha256(raw).hexdigest()
        status, body = self.post(
            base,
            "/api/peer/chunks",
            raw,
            extra={
                tailscale.HEADER_PART: "chunk",
                tailscale.HEADER_KIND: "snapshot",
                tailscale.HEADER_SNAPSHOT: snapshot_id,
                tailscale.HEADER_INDEX: "1",
                tailscale.HEADER_TOTAL: str(len(chunks)),
                tailscale.HEADER_SIZE: str(len(raw)),
                tailscale.HEADER_SHA256: digest,
            },
        )
        self.assertEqual(status, 200, body)
        status, body = self.post(
            base,
            "/api/peer/chunks",
            b"different",
            extra={
                tailscale.HEADER_PART: "chunk",
                tailscale.HEADER_KIND: "snapshot",
                tailscale.HEADER_SNAPSHOT: snapshot_id,
                tailscale.HEADER_INDEX: "1",
                tailscale.HEADER_TOTAL: str(len(chunks)),
                tailscale.HEADER_SIZE: "9",
                tailscale.HEADER_SHA256: __import__("hashlib").sha256(b"different").hexdigest(),
            },
        )
        self.assertEqual(status, 409, body)

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        store = self.home / "inbox" / "snapshots" / snapshot_id
        self.assertTrue((store / "manifest.json").is_file())
        self.assertTrue(snapshot.verify(self.settings, snapshot_id)["ok"])
        target = self.home / "materialized.dump.gz"
        result = snapshot.materialize(self.settings, snapshot_id, target)
        self.assertTrue(result["verified"])
        self.assertEqual(target.read_bytes(), payload)
        self.assertFalse(list((self.home / "inbox").glob("attachments/*/*")))


class TailscaleOutboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.sender_home = self.base / "laptop"
        self.receiver_home = self.base / "office"
        self.sender_home.mkdir()
        self.receiver_home.mkdir()
        self._servers: list[ThreadingHTTPServer] = []

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        for conn in getattr(self, "_conns", []):
            conn.close()
        self._tmp.cleanup()

    def start_receiver(self, port: int = 0) -> tuple[str, int]:
        settings = _settings(
            self.receiver_home,
            "AGENTS_LOCATION=office\n"
            "AGENTS_TRANSPORT_TAILSCALE=on\n"
            "AGENTS_TAILSCALE_BIND=127.0.0.1\n"
            "AGENTS_TAILSCALE_PORT=8789\n"
            "AGENTS_TRANSPORT_PEERS=laptop=127.0.0.1\n"
            f"AGENTS_PEER_SECRET_LAPTOP={SECRET}\n",
        )
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self._conns = [conn]
        org = _org(self.receiver_home)
        bound = type("BoundHandler", (tailscale.PeerHandler,), {"settings": settings, "org": org})
        httpd = ThreadingHTTPServer(("127.0.0.1", port), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        self.receiver_settings = settings
        self.receiver_conn = conn
        return f"http://127.0.0.1:{httpd.server_address[1]}", httpd.server_address[1]

    def sender_settings(self, port: int | None) -> Settings:
        peers = f"office=127.0.0.1:{port}" if port else "office=8500"
        settings = _settings(
            self.sender_home,
            "AGENTS_LOCATION=laptop\n"
            "AGENTS_TRANSPORT_TAILSCALE=on\n"
            "AGENTS_TAILSCALE_BIND=127.0.0.1\n"
            "AGENTS_TAILSCALE_PORT=8789\n"
            f"AGENTS_TRANSPORT_PEERS={peers}\n"
            f"AGENTS_PEER_SECRET_OFFICE={SECRET}\n"
            "AGENTS_TRANSPORT_POLICY=tailscale,email\n",
        )
        settings.ensure_dirs()
        return settings

    def test_offline_peer_stays_visible_in_outbox_then_delivers(self) -> None:
        # Reserve a loopback port and close it, so the peer is unreachable.
        import socket

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        settings = self.sender_settings(port)
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self._conns = [conn]
        item = outbox.enqueue(
            conn,
            settings,
            kind="reply",
            agent="ops",
            subject="hello",
            body="body",
            to=["office"],
            transport="tailscale",
        )
        self.assertIsNotNone(item)
        self.assertEqual(item.transport, "tailscale")
        result = outbox.drain(conn, settings)
        self.assertEqual(result["failed"], 1)
        row = conn.execute("SELECT * FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["attempts"], 1)
        self.assertTrue(row["error"])
        self.assertIsNotNone(row["next_attempt_at"])

        # Visible in `outbox status`/`list` with transport recorded.
        args = argparse.Namespace(
            home=str(self.sender_home), outbox_command="status", json=True
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.cmd_outbox(args), 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["tailscale"]["outbox"]["queued_tailscale"][0]["peer"], "office")
        self.assertEqual(payload["transports"]["tailscale"]["queued"], 1)

        args = argparse.Namespace(
            home=str(self.sender_home), outbox_command="list", status=None, limit=20, json=True
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.cmd_outbox(args), 0)
        listed = json.loads(buffer.getvalue())
        self.assertEqual(listed[0]["transport"], "tailscale")

        # Bring the peer online on the same port and drain the queued row.
        _, bound_port = self.start_receiver(port)
        self.assertEqual(bound_port, port)
        conn.execute("UPDATE outbox SET next_attempt_at = NULL WHERE id = ?", (item.id,))
        result = outbox.drain(conn, settings)
        self.assertEqual(result["sent"], 1)
        row = conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "sent")
        count = self.receiver_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertEqual(count, 1)

    def test_chunked_snapshot_round_trips_over_tailscale(self) -> None:
        _, port = self.start_receiver()
        settings = self.sender_settings(port)
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self._conns.append(conn)
        source = self.base / "upstream.dump.gz"
        payload = b"\x1f\x8b\x08\x00" + bytes(range(256)) * 8
        source.write_bytes(payload)
        result = snapshot.send(
            conn,
            settings,
            source,
            to="office",
            agent="ops",
            chunk_bytes=1024,
            transport="tailscale",
        )
        self.assertEqual(result["transport"], "tailscale")
        self.assertGreater(result["chunks"], 1)
        rows = conn.execute("SELECT transport FROM outbox").fetchall()
        self.assertTrue(all(row["transport"] == "tailscale" for row in rows))
        drained = outbox.drain(conn, settings, limit=100)
        self.assertEqual(drained["failed"], 0)
        self.assertEqual(drained["sent"], len(rows))
        status = snapshot.status(self.receiver_settings, result["snapshot_id"])[0]
        self.assertEqual(status["state"], "complete")
        out = self.receiver_home / "materialized.dump.gz"
        materialized = snapshot.materialize(
            self.receiver_settings, result["snapshot_id"], out
        )
        self.assertTrue(materialized["verified"])
        self.assertEqual(out.read_bytes(), payload)


    def test_chunked_file_is_stored_opaquely_under_attachments(self) -> None:
        _, port = self.start_receiver()
        settings = self.sender_settings(port)
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self._conns.append(conn)
        source = self.base / "payload.bin"
        raw = bytes(range(256)) * 5
        source.write_bytes(raw)
        result = tailscale.send_chunks(
            conn,
            settings,
            source,
            to="office",
            kind="file",
            agent="ops",
            chunk_bytes=1024,
        )
        self.assertEqual(result["transport"], "tailscale")
        drained = outbox.drain(conn, settings, limit=100)
        self.assertEqual(drained["failed"], 0)
        directory = self.receiver_home / "inbox" / "attachments" / result["snapshot_id"]
        self.assertTrue((directory / "manifest.json").is_file())
        stored = b"".join(
            path.read_bytes()
            for path in sorted((directory / "chunks").glob("*.bin"))
        )
        self.assertEqual(stored, raw)
        # Never extracted or placed under a sender-supplied executable name.
        self.assertFalse(any(path.suffix in {".sh", ".py", ".exe"} for path in directory.rglob("*")))


if __name__ == "__main__":
    unittest.main()
