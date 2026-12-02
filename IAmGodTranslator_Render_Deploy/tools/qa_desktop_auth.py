"""Test the Desktop administrator session against the real website over isolated TLS."""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch

import uvicorn
from fastapi import HTTPException
from fastapi.responses import RedirectResponse

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT.parent / "GodTranslator_Desktop_Companion")]
from desktop_companion.packs import build_pack
from desktop_companion.paths import app_paths
from desktop_companion.storage import CompanionStore
from desktop_companion.sync import SyncManager
from desktop_companion.ui_app import DesktopCompanionApp
from desktop_companion.website_api import WebsiteClient, WebsiteError
from qa_v11_rc2_postgres_auth import TEST_AUTH_SECRET, TEST_USERS, test_token

PASSWORD = "synthetic-local-auth-password"
NOVEL = "desktop-auth-fixture"
BODY = "Synthetic administrator sign-in fixture, chapter one."


def expect_error(operation, message, status=None):
    try:
        operation()
    except (WebsiteError, ValueError) as error:
        assert message.casefold() in str(error).casefold(), str(error)
        if status is not None:
            assert error.status == status
    else:
        raise AssertionError(f"Expected rejection containing {message}")


@contextmanager
def fixture(folder):
    if os.environ.get("DATABASE_URL"):
        raise RuntimeError("Desktop auth verification requires isolated SQLite.")
    certificate, key = folder / "localhost.pem", folder / "localhost.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
         "-keyout", str(key), "-out", str(certificate)],
        check=True, capture_output=True,
    )
    with patch.dict(os.environ, {
        "GT_SQLITE_PATH": str(folder / "site.sqlite"), "AUTH_ENABLED": "false", "APP_ENV": "ci",
        "ADMIN_PASSWORD": PASSWORD, "ADMIN_SESSION_SECRET": secrets.token_hex(32),
        "GT_TEST_AUTH_SECRET": TEST_AUTH_SECRET, "GT_TEST_AUTH_ENABLED": "1",
        "GT_TEST_AUTH_ALLOWED_USER_IDS": TEST_USERS["admin"][0], "TRANSLATION_AUTOSTART": "false",
        "REQUESTS_CA_BUNDLE": str(certificate),
    }):
        from app import main
        app = main.app
        main.database.initialize()
        main.database.ensure_user_profile(*TEST_USERS["admin"])
        calls = {"login": 0, "logout": 0, "redirect_target": 0, "public_cookie": 0}

        @app.middleware("http")
        async def monitor(request, call_next):
            name = {"/api/admin/login": "login", "/api/admin/logout": "logout"}.get(request.url.path)
            if name:
                calls[name] += 1
            if request.url.path == "/api/desktop/health" and (request.cookies or request.headers.get("authorization")):
                calls["public_cookie"] += 1
            return await call_next(request)

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            base = f"https://127.0.0.1:{port}"
            alternate = f"https://localhost:{port}"

            @app.get("/fixture/redirect")
            def redirect():
                return RedirectResponse(alternate + "/fixture/target")

            @app.get("/fixture/target")
            def redirect_target():
                calls["redirect_target"] += 1
                return {"ok": True}

            @app.get("/fixture/denied")
            def denied():
                raise HTTPException(403, "fixture")

            server = uvicorn.Server(uvicorn.Config(
                app, log_level="warning", ssl_keyfile=str(key), ssl_certfile=str(certificate),
            ))
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(.025)
                assert server.started, "TLS fixture failed to start"
                yield main, base, alternate, calls
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive(), "TLS fixture did not shut down"


def verify_ui_actions(sync, upload):
    # Exercise controller callbacks on the real Sync manager without a GUI.
    desktop = DesktopCompanionApp.__new__(DesktopCompanionApp)
    desktop.sync = sync
    desktop.remember_website = lambda: sync.profile()
    with patch("desktop_companion.ui_app.messagebox.askyesno", return_value=False) as prompt:
        desktop.execute_upload_action(upload.id)
        assert prompt.call_count == 1
        assert sync.require_upload(upload.id).status == "previewed"
    desktop.sign_in_active = False
    desktop.root = object()
    with patch("desktop_companion.ui_app.simpledialog.askstring", return_value=None) as password:
        desktop.sign_in_admin()
        assert password.call_args.kwargs["show"] == "*"


def verify_login_races(sync, base, alternate):
    for transition in (lambda: sync.save_profile(alternate), sync.sign_out):
        sync.save_profile(base)
        ready, release = Event(), Event()

        def delayed(self, password):
            ready.set()
            assert release.wait(5)
            return {"authenticated": True, "role": "admin"}

        errors = []

        def sign_in():
            try:
                sync.sign_in_admin(PASSWORD, expected_url=base)
            except WebsiteError as error:
                errors.append(str(error))

        with patch.object(WebsiteClient, "login_admin", delayed):
            thread = Thread(target=sign_in)
            thread.start()
            assert ready.wait(5)
            try:
                transition()
            finally:
                release.set()
                thread.join(timeout=5)
        assert not thread.is_alive() and errors and "changed" in errors[0]
        assert sync.profile().last_auth != "Administrator authenticated"


def verify_missing_admin_bindings(main, base, folder):
    with patch.dict(os.environ, {"ADMIN_PASSWORD": "", "ADMIN_SESSION_SECRET": ""}), \
         patch.object(main, "ADMIN_PASSWORD_SECRET_FILE", str(folder / "absent-password")), \
         patch.object(main, "ADMIN_SESSION_SECRET_FILE", str(folder / "absent-signing-key")):
        client = WebsiteClient(base)
        assert client.desktop_health()["ok"]
        expect_error(lambda: client.login_admin(PASSWORD), "HTTP 503", 503)
        expect_error(client.desktop_auth_check, "HTTP 401", 401)
        assert main.session_signature(int(time.time())) is None, "Missing inputs must disable session signing"


def run():
    report = {}
    with tempfile.TemporaryDirectory(prefix="iagt-desktop-auth-") as temp:
        folder = Path(temp)
        paths = app_paths(folder / "Desktop")
        store = CompanionStore(paths)
        sync = SyncManager(store)
        with fixture(folder) as (main, base, alternate, calls):
            verify_missing_admin_bindings(main, base, folder)
            calls["login"] = 0
            sync.save_profile(base)
            assert sync.test_connection()["ok"] and sync.profile().last_auth == "Sign in required"
            expect_error(sync.sync_status, "HTTP 401", 401)
            assert sync.profile().last_health == "Healthy"
            expect_error(lambda: sync.sign_in_admin("", expected_url=base), "Enter the website")
            assert calls["login"] == 0
            expect_error(lambda: sync.sign_in_admin("synthetic-rejected", expected_url=base), "rejected", 401)
            assert calls["login"] == 1
            with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": ""}):
                expect_error(lambda: sync.sign_in_admin(PASSWORD, expected_url=base), "certificate verification")
            with patch("requests.sessions.get_netrc_auth", return_value=("ambient", "unused")) as netrc:
                sync.sign_in_admin(PASSWORD, expected_url=base)
                assert sync.sync_status()["ok"]
                netrc.assert_not_called()
            client = sync.client()
            assert not client.auth_token and client._admin_cookie is not None
            cookie_value = client._admin_cookie.value
            assert sync.profile().last_auth == "Administrator authenticated"
            assert sync.auth_check()["authenticated"] and sync.sync_status()["ok"]
            assert sync.test_connection()["ok"] and calls["public_cookie"] == 0
            assert sync.client() is client and sync.profile().last_auth == "Administrator authenticated"
            sync.save_profile(base)
            assert sync.client() is client
            assert SyncManager(store).profile().last_auth == "Sign in required"
            assert PASSWORD not in repr(client) and cookie_value not in repr(client)

            source = folder / "synthetic"
            source.mkdir()
            (source / "0001.txt").write_text(BODY + "\n", encoding="utf-8")
            pack = build_pack(source, paths.packs_dir, NOVEL, "Desktop Auth Fixture", "english")
            upload = sync.queue_upload(pack.path, NOVEL, "english")
            expect_error(lambda: sync.execute_upload(upload.id), "Preview this pack")
            preview = sync.preview_upload(upload.id)
            assert preview.preview["estimated_import"]["would_import"] == 1
            verify_ui_actions(sync, upload)
            assert not any(n["id"] == NOVEL for n in client._get_json("/api/novels")["novels"])
            imported = sync.execute_upload(upload.id)
            assert imported.status == "imported" and imported.result["summary"]["imported"] == 1
            assert client._get_json(f"/api/novels/{NOVEL}/chapters/1/english")["text"].strip() == BODY

            expect_error(lambda: client._get_json("/fixture/redirect"), "redirect refused", 307)
            assert calls["redirect_target"] == 0
            with patch.object(main, "SESSION_TTL_SECONDS", -1):
                expect_error(sync.sync_status, "HTTP 401", 401)
            assert "Authentication expired" in sync.profile().last_auth and client._admin_cookie is None
            sync.sign_in_admin(PASSWORD, expected_url=base)
            old = sync.client()
            sync.save_profile(alternate)
            assert old._admin_cookie is None and sync.profile().last_auth == "Sign in required"
            expect_error(sync.sync_status, "HTTP 401", 401)

            sync.sign_in_admin(PASSWORD, expected_url=alternate)
            sync.sign_out()
            assert calls["logout"] == 1 and sync.profile().last_auth == "Signed out"
            expect_error(sync.auth_check, "HTTP 401", 401)
            sync.sign_in_admin(PASSWORD, expected_url=alternate)
            denied = sync.client()
            expect_error(lambda: sync._protected(denied, denied._get_json, "/fixture/denied"), "HTTP 403", 403)
            assert "Access denied" in sync.profile().last_auth and denied._admin_cookie is None
            sync.sign_in_admin(PASSWORD, expected_url=alternate)
            delayed_client = sync.client()
            authenticated, denied_now = Event(), Event()
            stale_results = []

            def late_check():
                try:
                    sync.auth_check()
                except WebsiteError as error:
                    stale_results.append(str(error))

            def delayed_check():
                payload = delayed_client._get_json("/api/desktop/auth/check")
                authenticated.set()
                assert denied_now.wait(5)
                return payload

            with patch.object(delayed_client, "desktop_auth_check", delayed_check):
                late = Thread(target=late_check)
                late.start()
                assert authenticated.wait(5)
                try:
                    expect_error(lambda: sync._protected(delayed_client, delayed_client._get_json, "/fixture/denied"), "HTTP 403", 403)
                finally:
                    denied_now.set()
                    late.join(timeout=5)
            assert stale_results and "changed" in stale_results[0]
            assert "Access denied" in sync.profile().last_auth
            sync.sign_in_admin(PASSWORD, expected_url=alternate)
            old_client = sync.client()
            with patch.object(old_client, "_request", side_effect=WebsiteError("Could not reach the website")):
                expect_error(sync.sign_out, "could not reach")
            assert old_client._admin_cookie is None and sync.profile().last_auth == "Signed out"
            verify_login_races(sync, base, alternate)

            user, email, _ = TEST_USERS["admin"]
            bearer = test_token(user, email)
            sync.save_profile(base, bearer)
            assert sync.auth_check()["authenticated"] and sync.sync_status()["ok"]
            sync.sign_out()
            expect_error(sync.sync_status, "HTTP 401", 401)
            assert sync.require_upload(upload.id).status == "imported"
            failed = sync.queue_upload(pack.path, NOVEL, "english")
            expect_error(lambda: sync.preview_upload(failed.id), "HTTP 401", 401)
            sync.queue_upload(pack.path, NOVEL, "english")
            sync.sign_in_admin(PASSWORD, expected_url=base)
            assert sorted(item.status for item in store.uploads()) == ["failed", "imported", "queued"]
            store.append_log("Website reachable. Administrator session cleared.")
            for path in paths.root.rglob("*"):
                if path.suffix in {".json", ".log"} and path.is_file():
                    content = path.read_text(encoding="utf-8")
                    assert all(secret not in content for secret in (PASSWORD, cookie_value, bearer, "synthetic-rejected"))
            report.update(tls_password_login="PASS", wrong_and_missing_password="PASS", authenticated_sync="PASS",
                          missing_admin_bindings_fail_closed="PASS",
                          verified_tls="PASS", cookie_preview_execute_and_reader="PASS", explicit_import_confirmation="PASS",
                          expired_and_denied="PASS", logout="PASS", hostname_change_and_races="PASS",
                          redirects="PASS", memory_only_and_bearer_compatibility="PASS", saved_uploads="PASS",
                          stale_success_suppressed="PASS", logout_while_unreachable="PASS")

        sync.save_profile(base)
        expect_error(lambda: sync.sign_in_admin(PASSWORD, expected_url=base), "could not reach")
        for remote in ("http://example.invalid", "http://server.local", "http://100.64.1.1", "http://127.0.0.1"):
            expect_error(lambda: WebsiteClient(remote).login_admin(PASSWORD), "HTTPS")
        expect_error(lambda: WebsiteClient("http://server.local").desktop_health(), "HTTPS")
        expect_error(lambda: WebsiteClient("https://name:password@example.invalid"), "must not include credentials")
        report.update(unreachable="PASS", insecure_http_rejected="PASS", credential_url_rejected="PASS")
    return report


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
