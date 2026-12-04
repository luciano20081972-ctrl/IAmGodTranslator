"""Exercise the Desktop Companion against disposable PostgreSQL and the owner HTTPS boundary."""

from copy import copy
import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import socket
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg

from qa_downloader_e2e import BODY, CHAPTERS, acquire, expect_failure
from qa_private_owner import HOST, LOGIN, fixture_process, Database
from desktop_companion.sync import SyncManager
from desktop_companion.ui_app import DesktopCompanionApp
from desktop_companion.website_api import WebsiteClient, WebsiteError


def authenticate(app):
    app.sign_in_active = False
    app.events = Queue()
    app.remember_website = app.sync.profile
    with patch("desktop_companion.ui_app.simpledialog.askstring") as prompt:
        app.sign_in_admin(owner=True)
        assert app.events.get(timeout=10).startswith("Administrator authenticated.")
        prompt.assert_not_called()
    assert app.sync.auth_check()["role"] == "admin"


def cross_boundary(db, folder, port, origin, store, pack, expected_commit):
    chapter_url = "/api/novels/dl-r1-fixture/chapters"
    target_novel = "dl-r1-fixture"
    first = "Existing English edition from the isolated restore."
    sync = SyncManager(store)
    sync.save_profile(origin)
    ui = DesktopCompanionApp.__new__(DesktopCompanionApp)
    ui.sync = sync
    db.save_novel_metadata(target_novel, {"title": "Synthetic Library"})
    db.upsert_chapter(target_novel, 1, "Existing fixture chapter", "Synthetic original.", None, first, "gpt-4o-mini")
    editions_before = db.english_editions(target_novel, 1)
    resolver = socket.getaddrinfo
    alias = "wrong.fixture.ts.net"

    def resolve(host, service, *args, **kwargs):
        assert host in {HOST, alias, "127.0.0.1"}, f"Fixture refused host {host}"
        return resolver("127.0.0.1", port, *args, **kwargs) if host in {HOST, alias} else resolver(host, service, *args, **kwargs)

    with patch.object(socket, "getaddrinfo", resolve), patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
        with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": ""}):
            expect_failure(sync.test_connection, "certificate verification failed")
        with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": str(folder / "cert.pem")}):
            expect_failure(lambda: WebsiteClient(f"https://{alias}:8444").desktop_health(), "certificate verification failed")
            health = sync.test_connection()
            assert health["ok"] and health["database"] == "reachable"
            assert health["deployment_source_commit"] == expected_commit
            assert health["frontend_build_id"] == (Path(__file__).resolve().parents[1] / "config/frontend_build_id").read_text().strip()
            expect_failure(sync.auth_check, "HTTP 401")
            authenticate(ui)

            upload = sync.queue_upload(pack, target_novel, "english", expected_url=origin)
            expect_failure(lambda: sync.execute_upload(upload.id), "Preview this pack")
            preview = sync.preview_upload(upload.id)
            assert preview.preview["estimated_import"]["would_import"] == 2, preview.preview
            assert db.chapter_text(target_novel, 2, "english")["status"] != "ok"
            other = f"https://{HOST}:9444"
            sync.save_profile(other)
            expect_failure(lambda: sync.execute_upload(upload.id), "Website changed")
            assert db.chapter_text(target_novel, 2, "english")["status"] != "ok"
            sync.save_profile(origin)
            authenticate(ui)
            imported = sync.execute_upload(upload.id)
            assert imported.status == "imported", imported.result
            assert imported.result["summary"]["imported"] == 2, imported.result
            assert db.english_editions(target_novel, 1) == editions_before
            duplicate = sync.queue_upload(pack, target_novel, "english", expected_url=origin)
            assert sync.preview_upload(duplicate.id).preview["estimated_import"]["would_import"] == 0
            assert sync.execute_upload(duplicate.id).result["summary"]["imported"] == 0
            assert db.english_editions(target_novel, 1) == editions_before
            assert db.chapter_text(target_novel, 1, "original")["text"] == "Synthetic original."
            reader_hashes = {}
            for number in CHAPTERS:
                chapter = sync.client()._get_json(f"{chapter_url}/{number}/english")
                assert chapter["text"].strip() == (first if number == 1 else BODY[number].strip())
                reader_hashes[number] = hashlib.sha256(chapter["text"].encode()).hexdigest()

            revoked = copy(sync.client())
            sync.sign_out()
            expect_failure(revoked.desktop_auth_check, "HTTP 401")
            expect_failure(sync.sync_status, "HTTP 401")
            after_logout = sync.queue_upload(pack, target_novel, "english", expected_url=origin)
            expect_failure(lambda: sync.preview_upload(after_logout.id), "HTTP 401")
            assert sync.require_upload(after_logout.id).status == "failed"
            assert store.connection_profiles()[0].auth_token == ""
            return {"status": "PASS", "https_port": 8444, "verified_release": expected_commit,
                    "certificate_trust_and_name_negatives": "PASS", "unauthenticated_health_vs_admin": "PASS",
                    "owner_elevation_no_prompt": "PASS", "preview": preview.preview["estimated_import"],
                    "destination_switch_blocked": "PASS", "first_import": imported.result["summary"],
                    "duplicate_import": {"imported": 0}, "preserved_reader_edition_sha256": reader_hashes,
                    "revoked_cookie_and_sync_denied": "PASS"}


def main():
    url = os.environ["IAGT_AUTH_FIXTURE_DSN"]
    expected_commit = os.environ["RENDER_GIT_COMMIT"]
    assert urlsplit(url).hostname == "127.0.0.1" and urlsplit(url).path == "/iagt_auth_fixture"
    assert len(expected_commit) == 40
    schema = f"desktop_owner_{uuid4().hex}"
    os.environ["DB_SCHEMA"] = schema
    with psycopg.connect(url) as conn:
        assert 180000 <= conn.info.server_version < 190000
    db = Database(url)
    db.initialize()
    try:
        user_id = str(uuid4())
        db.ensure_user_profile(user_id, "preserved@example.invalid", "admin", "Synthetic Owner")
        with TemporaryDirectory(prefix="iagt-owner-desktop-") as tmp:
            folder = Path(tmp)
            report = {}
            store, pack = acquire(folder, report)
            (folder / "socket").mkdir(mode=0o700)
            allow = folder / "allow.json"
            allow.write_text(json.dumps({"login": LOGIN, "user_id": user_id}))
            allow.chmod(0o600)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
                            "-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem")],
                           check=True, capture_output=True)
            origin = f"https://{HOST}:8444"
            with fixture_process(folder, allow, schema, url, origin) as port:
                report["private_owner_import"] = cross_boundary(db, folder, port, origin, store, pack, expected_commit)
            print(json.dumps(report, indent=2, sort_keys=True))
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


if __name__ == "__main__":
    main()
