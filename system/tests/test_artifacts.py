"""Artifact control plane: intake, store round-trip, delivery fallback, HTTP.

Run with:  python3 -m unittest system.tests.test_artifacts -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from email.message import EmailMessage
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import artifacts, db, email_intake, outbox, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402

AGENTS = {"generalist": {"role": "Generalist"}, "main": {"role": "Lead"}, "frontend": {"role": "UI"}}
EMAIL_ENV = {
    "AGENTS_SMTP_HOST": "smtp.gmail.com",
    "AGENTS_SMTP_USER": "agents@example.com",
    "AGENTS_SMTP_PASSWORD": "app-password",
    "AGENTS_EMAIL_FROM": "agents@example.com",
    "AGENTS_EMAIL_TO": "human@example.com",
}


class ArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env=dict(EMAIL_ENV), env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"agents": AGENTS, "projects": {}, "schedules": []}), encoding="utf-8")
        self.org = Org.load(path)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()
        self._tmp.cleanup()

    def _source(self, name: str = "poster.png", payload: bytes = b"PNGDATA" * 100) -> Path:
        path = self.home / name
        path.write_bytes(payload)
        return path

    def _add(self, **overrides) -> dict:
        kwargs = {
            "home": self.home,
            "source": self._source(),
            "artifact_type": "image",
            "title": "Celadon desk poster",
            "prompt": "calm celadon glaze",
            "tool": "vectorcraft",
            "command": "python3 recipes/vector_image.py",
            "requester": "human@example.com",
            "retention": "save",
            "slug": "celadon-desk-poster",
        }
        kwargs.update(overrides)
        return artifacts.add(**kwargs)

    # -- intake ----------------------------------------------------------
    def _mail(self, subject: str, body: str) -> EmailMessage:
        message = EmailMessage()
        message["From"] = "human@example.com"
        message["To"] = "agents@example.com"
        message["Subject"] = subject
        message["Message-ID"] = "<artifact-request@example.test>"
        message["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        message.set_content(body)
        return message

    def test_artifact_subject_is_an_action_routed_to_generalist(self) -> None:
        raw = self._mail(
            "[ARTIFACT] Celadon desk poster",
            "type: artifact\nretention: save\n\nWhat: a calm celadon poster\nFormat: png\n",
        ).as_bytes()
        parsed = email_intake.parse_message(raw, settings=self.settings, org=self.org)
        self.assertEqual(parsed["kind"], "action")
        self.assertEqual(parsed["type"], "artifact")
        self.assertEqual(parsed["target"], "generalist")
        self.assertTrue(parsed["expects_reply"])
        # A human request is auto-ACKed: no suppression reason.
        self.assertIsNone(email_intake._ack_suppression(parsed))

    def test_agent_line_still_overrides_artifact_route(self) -> None:
        raw = self._mail(
            "[ARTIFACT] Celadon desk poster",
            "type: artifact\nagent: frontend\n\nWhat: a poster\n",
        ).as_bytes()
        parsed = email_intake.parse_message(raw, settings=self.settings, org=self.org)
        self.assertEqual(parsed["type"], "artifact")
        self.assertEqual(parsed["target"], "frontend")

    def test_parse_request_requires_what_and_applies_defaults(self) -> None:
        parsed = artifacts.parse_request("What: a poster\nStyle: muted\n")
        self.assertEqual(parsed["missing"], [])
        self.assertEqual(parsed["retention"], "save")
        self.assertEqual(parsed["image_long_edge"], 2048)
        self.assertEqual(parsed["document_page"], "A4")
        self.assertEqual(parsed["revision_limit"], 1)
        self.assertEqual(artifacts.parse_request("Format: png")["missing"], ["what"])

    # -- store -----------------------------------------------------------
    def test_add_list_show_roundtrip_preserves_sha256_and_size(self) -> None:
        meta = self._add()
        self.assertRegex(meta["id"], artifacts.ARTIFACT_ID_RE)
        source = self._source()
        expected_sha, expected_size = artifacts.sha256_file(source)
        self.assertEqual(meta["sha256"], expected_sha)
        self.assertEqual(meta["size"], expected_size)
        stored = json.loads((Path(meta["_dir"]) / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["sha256"], expected_sha)
        self.assertEqual(stored["size"], expected_size)
        listing = artifacts.list_artifacts(self.home)
        self.assertEqual(listing["counts"]["total"], 1)
        self.assertEqual(listing["counts"]["image"], 1)
        self.assertEqual(listing["items"][0]["sha256"], expected_sha)
        self.assertEqual(artifacts.detail(self.home, meta["id"])["size"], expected_size)

    def test_unknown_and_traversal_ids_are_rejected(self) -> None:
        self._add()
        for candidate in (
            "../../../etc/passwd",
            "art-20261121-zzzzzz",
            "art-2026112-abcdef",
            "",
        ):
            self.assertIsNone(artifacts.find(self.home, candidate))
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.detail(self.home, "../meta")

    def test_add_writes_only_valid_meta_and_rejects_over_limit(self) -> None:
        with mock.patch.object(artifacts, "MAX_ARTIFACT_BYTES", 10):
            with self.assertRaises(artifacts.ArtifactError):
                self._add()
        self.assertEqual(artifacts.iter_artifacts(self.home), [])

    # -- provenance ------------------------------------------------------
    def test_add_rejects_a_blank_tool(self) -> None:
        for blank in ("", "   "):
            with self.assertRaises(artifacts.ArtifactError) as raised:
                self._add(tool=blank)
            self.assertIn("--tool", str(raised.exception))
        # A rejected add writes nothing, so the store stays empty.
        self.assertEqual(artifacts.iter_artifacts(self.home), [])
        self.assertEqual(list((self.home / "shared" / "artifacts").glob("*/*/meta.json")), [])

    def test_annotate_rewrites_only_provenance(self) -> None:
        meta = self._add(retention="once", artifact_id="art-20260101-abcdef")
        before = artifacts.detail(self.home, meta["id"])
        updated = artifacts.annotate(
            self.home,
            meta["id"],
            tool="ReportLab 4.0",
            command="python3 recipes/report.py",
        )
        self.assertEqual(updated["tool"], "ReportLab 4.0")
        self.assertEqual(updated["command"], "python3 recipes/report.py")
        self.assertTrue(updated["annotated_at"])
        for key in (
            "sha256", "size", "files", "file", "expires_at", "retention",
            "archived", "created_at", "title", "mime", "prompt",
        ):
            self.assertEqual(updated[key], before[key], key)
        # ``show`` and ``list --json`` both reflect the correction.
        self.assertEqual(artifacts.detail(self.home, meta["id"])["tool"], "ReportLab 4.0")
        item = artifacts.list_artifacts(self.home)["items"][0]
        self.assertEqual(item["tool"], "ReportLab 4.0")
        # The stored meta.json is the rewritten one, with no private keys leaked.
        stored = json.loads((Path(meta["_dir"]) / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["tool"], "ReportLab 4.0")
        self.assertEqual(stored["sha256"], before["sha256"])
        self.assertEqual(stored["expires_at"], before["expires_at"])
        self.assertNotIn("_dir", stored)
        # The payload itself is untouched.
        self.assertEqual(
            artifacts.sha256_file(artifacts.primary_file(meta)),
            (before["sha256"], before["size"]),
        )

    def test_annotate_needs_a_field_a_value_and_a_known_id(self) -> None:
        meta = self._add()
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.annotate(self.home, meta["id"])
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.annotate(self.home, meta["id"], tool="   ")
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.annotate(self.home, "art-20260101-abcdef", tool="x")
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.annotate(self.home, meta["id"], thumbnail=self.home / "nope.png")
        bad = self.home / "thumb.txt"
        bad.write_text("not an image")
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.annotate(self.home, meta["id"], thumbnail=bad)
        big = self.home / "big.png"
        big.write_bytes(b"toolarge")
        with mock.patch.object(artifacts, "THUMBNAIL_SERVE_BYTES", 4):
            with self.assertRaises(artifacts.ArtifactError):
                artifacts.annotate(self.home, meta["id"], thumbnail=big)
        self.assertIsNone(artifacts.thumbnail_file(artifacts.detail(self.home, meta["id"])))
        self.assertEqual(artifacts.detail(self.home, meta["id"])["tool"], "vectorcraft")

    def test_annotate_attaches_and_replaces_a_thumbnail_in_place(self) -> None:
        source = self.home / "report.pdf"
        source.write_bytes(b"%PDF-1.4\n" + b"0" * 32)
        meta = artifacts.add(
            home=self.home,
            source=source,
            artifact_type="document",
            title="Quarterly report",
            tool="reportlab",
            slug="quarterly-report",
        )
        before = artifacts.detail(self.home, meta["id"])
        thumb = self.home / "page-1.png"
        thumb.write_bytes(b"PAGEONE" * 10)
        updated = artifacts.annotate(self.home, meta["id"], thumbnail=thumb)
        self.assertEqual(updated["thumbnail"], "thumbnail.png")
        self.assertIn("thumbnail.png", updated["files"])
        self.assertEqual(updated["file"], before["file"])
        self.assertEqual(updated["sha256"], before["sha256"])
        self.assertEqual(updated["size"], before["size"])
        self.assertEqual(updated["archived"], before["archived"])
        self.assertTrue(updated["annotated_at"])
        stored_thumb = artifacts.thumbnail_file(updated)
        self.assertIsNotNone(stored_thumb)
        self.assertEqual(stored_thumb.read_bytes(), b"PAGEONE" * 10)
        # The endpoint serves the added image, and the original bytes still download.
        base = self._serve()
        response = self._opener.open(f"{base}/api/artifacts/{meta['id']}/thumbnail", timeout=5)
        self.assertEqual(response.headers["Content-Type"], "image/png")
        self.assertEqual(response.read(), b"PAGEONE" * 10)
        download = self._opener.open(f"{base}/api/artifacts/{meta['id']}/download", timeout=5)
        self.assertEqual(download.read(), source.read_bytes())
        # A later call replaces the image without duplicating the file name.
        thumb2 = self.home / "page-1b.png"
        thumb2.write_bytes(b"PAGETWO" * 9)
        updated = artifacts.annotate(self.home, meta["id"], thumbnail=thumb2)
        self.assertEqual(updated["files"].count("thumbnail.png"), 1)
        self.assertEqual(artifacts.thumbnail_file(updated).read_bytes(), b"PAGETWO" * 9)
        # Provenance can be annotated in the same audited call.
        updated = artifacts.annotate(
            self.home, meta["id"], tool="PDFCraft", command="pdftoppm -f 1 -singlefile"
        )
        self.assertEqual(updated["tool"], "PDFCraft")
        self.assertEqual(updated["thumbnail"], "thumbnail.png")
        self.assertEqual(updated["sha256"], before["sha256"])

    # -- delivery --------------------------------------------------------
    def test_deliver_within_budget_attaches_the_file(self) -> None:
        meta = self._add()
        with mock.patch.object(outbox, "enqueue", return_value=mock.Mock(id="out_1")) as enqueue:
            result = artifacts.deliver(self.conn, self.settings, meta["id"], to=["human@example.com"], ticket="msg_1")
        kwargs = enqueue.call_args.kwargs
        self.assertEqual(result["mode"], "attachment")
        self.assertEqual(len(kwargs["attachments"]), 1)
        self.assertTrue(kwargs["subject"].startswith("[DONE] msg_1"))
        self.assertIn("compositional", kwargs["body"])

    def test_deliver_over_budget_falls_back_to_link_and_thumbnail(self) -> None:
        thumb = self._source("thumb.png", b"small")
        meta = self._add(thumbnail=thumb)
        with mock.patch.object(outbox, "MAX_ATTACHMENT_BYTES", 10), \
                mock.patch.object(outbox, "MAX_ATTACHMENTS_TOTAL_BYTES", 10), \
                mock.patch.object(outbox, "enqueue", return_value=mock.Mock(id="out_2")) as enqueue:
            result = artifacts.deliver(self.conn, self.settings, meta["id"], to=["human@example.com"], ticket="msg_2")
        kwargs = enqueue.call_args.kwargs
        self.assertEqual(result["mode"], "link")
        # The original is never attached when it does not fit; only the thumbnail is.
        self.assertEqual([Path(item).name for item in kwargs["attachments"]], ["thumbnail.png"])
        self.assertIn(f"#artifacts/{meta['id']}", kwargs["body"])
        self.assertIn("sha256", kwargs["body"])

    def test_deliver_unknown_artifact_is_blocked_not_dropped(self) -> None:
        with self.assertRaises(artifacts.ArtifactError):
            artifacts.deliver(self.conn, self.settings, "art-20260101-abcdef")

    # -- HTTP ------------------------------------------------------------
    def _serve(self) -> str:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def test_artifacts_endpoint_shape(self) -> None:
        meta = self._add()
        base = self._serve()
        payload = json.loads(self._opener.open(f"{base}/api/artifacts?limit=5&type=image", timeout=5).read())
        self.assertEqual(set(payload), {"generated_at", "items", "counts", "next"})
        self.assertEqual(payload["counts"]["total"], 1)
        item = payload["items"][0]
        self.assertEqual(
            set(item),
            {
                "id", "title", "type", "mime", "size", "created_at", "requester", "tool",
                "sha256", "thumbnail_url", "download_url", "retained_until", "archived",
                "base",
            },
        )
        self.assertEqual(item["download_url"], f"/api/artifacts/{meta['id']}/download")

    def test_archive_endpoint_moves_artifacts_between_collections(self) -> None:
        meta = self._add()
        base = self._serve()

        def flip(archived: bool) -> dict:
            req = Request(
                f"{base}/api/artifacts/{meta['id']}/archive",
                data=json.dumps({"archived": archived}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            return json.loads(self._opener.open(req, timeout=5).read())

        body = flip(True)
        self.assertEqual(body["id"], meta["id"])
        self.assertTrue(body["archived"])
        self.assertTrue(body["archived_at"])
        inbox = json.loads(self._opener.open(f"{base}/api/artifacts", timeout=5).read())
        self.assertEqual(inbox["items"], [])
        self.assertEqual((inbox["counts"]["inbox"], inbox["counts"]["archived"]), (0, 1))
        archive = json.loads(
            self._opener.open(f"{base}/api/artifacts?archived=1", timeout=5).read()
        )
        self.assertEqual([row["id"] for row in archive["items"]], [meta["id"]])
        self.assertTrue(archive["items"][0]["archived"])
        self.assertEqual(archive["counts"]["total"], 1)
        # Unarchive returns it to the default collection and clears the stamp.
        body = flip(False)
        self.assertFalse(body["archived"])
        self.assertIsNone(body["archived_at"])
        inbox = json.loads(self._opener.open(f"{base}/api/artifacts", timeout=5).read())
        self.assertEqual([row["id"] for row in inbox["items"]], [meta["id"]])
        # Unknown ids are a 404, never a silent write.
        req = Request(f"{base}/api/artifacts/art-20260101-abcdef/archive",
                      data=b'{"archived": true}',
                      headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(HTTPError) as raised:
            self._opener.open(req, timeout=5)
        self.assertEqual(raised.exception.code, 404)

    def test_download_and_thumbnail_headers_and_errors(self) -> None:
        meta = self._add()
        base = self._serve()
        response = self._opener.open(f"{base}/api/artifacts/{meta['id']}/download", timeout=5)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual(response.read(), b"PNGDATA" * 100)
        # No stored thumbnail: the original image is served when small enough.
        thumb = self._opener.open(f"{base}/api/artifacts/{meta['id']}/thumbnail", timeout=5)
        self.assertEqual(thumb.headers["X-Content-Type-Options"], "nosniff")
        for missing in ("art-20260101-abcdef", "not-an-id"):
            with self.assertRaises(HTTPError) as caught:
                self._opener.open(f"{base}/api/artifacts/{missing}/download", timeout=5)
            self.assertEqual(caught.exception.code, 404)

    def test_thumbnail_serves_image_mime_not_artifact_mime(self) -> None:
        source = self.home / "report.pdf"
        source.write_bytes(b"%PDF-1.4\n" + b"0" * 16)
        thumb = self.home / "thumb-src.png"
        thumb.write_bytes(b"PNGDATA" * 4)
        meta = artifacts.add(
            home=self.home,
            source=source,
            artifact_type="document",
            title="Quarterly report",
            tool="reportlab",
            thumbnail=thumb,
            slug="quarterly-report",
        )
        self.assertEqual(meta["mime"], "application/pdf")
        base = self._serve()
        response = self._opener.open(f"{base}/api/artifacts/{meta['id']}/thumbnail", timeout=5)
        # The thumbnail bytes are a PNG; the artifact's own mime must not win.
        self.assertEqual(response.headers["Content-Type"], "image/png")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.read(), b"PNGDATA" * 4)

    def test_expired_download_is_gone(self) -> None:
        meta = self._add(retention="once")
        self.conn.execute("UPDATE messages SET state = 'done'")
        with mock.patch.object(artifacts, "is_expired", return_value=True):
            base = self._serve()
            with self.assertRaises(HTTPError) as caught:
                self._opener.open(f"{base}/api/artifacts/{meta['id']}/download", timeout=5)
        self.assertEqual(caught.exception.code, 410)

    # -- prune -----------------------------------------------------------
    def test_prune_removes_expired_once_artifacts(self) -> None:
        meta = self._add(retention="once", artifact_id="art-20200101-abcdef")
        with mock.patch.object(artifacts, "is_expired", return_value=True):
            report = artifacts.prune(self.home, self.conn)
        self.assertEqual([item["id"] for item in report["removed"]], [meta["id"]])
        self.assertEqual(artifacts.iter_artifacts(self.home), [])


if __name__ == "__main__":
    unittest.main()
