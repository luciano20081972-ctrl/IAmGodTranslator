"""Synthetic PostgreSQL 18, recovery and Chromium qualification for native IAGT auth."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import native_auth
from app.db import Database

PASSWORD = "lantern orchard velvet moss"
RESET = "meadow silver pocket breeze"


@contextmanager
def server(url, schema):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, IAGT_AUTH_MODE="native", IAGT_AUTH_ORIGIN=base, DB_SCHEMA=schema,
               AUTH_ENABLED="true", APP_ENV="test", TRANSLATION_AUTOSTART="false",
               ADMIN_PASSWORD="fixture emergency passphrase", ADMIN_SESSION_SECRET="fixture signing secret",
               SUPABASE_URL="https://should-never-be-contacted.invalid", SUPABASE_PUBLISHABLE_KEY="fixture",
               GT_TEST_AUTH_ENABLED="false")
    env["DATABASE_URL"] = url
    # Deny outbound connects in the application process, including any urllib,
    # SDK or provider fallback. Existing local DB and loopback are permitted.
    source = """
import sys
def audit(event, args):
    if ((event == 'socket.connect' and isinstance(args[1], tuple) and args[1][0] not in ('127.0.0.1', '::1'))
        or (event == 'socket.getaddrinfo' and args[0] not in (None, '127.0.0.1', '::1', 'localhost'))):
        raise AssertionError('External connect attempted by the application')
sys.addaudithook(audit)
import uvicorn
uvicorn.run('app.main:app', host='127.0.0.1', port=int(sys.argv[1]), access_log=False)
"""
    with tempfile.TemporaryFile() as logfile:
        process = subprocess.Popen([sys.executable, "-c", source, str(port)], env=env, cwd=ROOT,
                                   stdout=logfile, stderr=logfile)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise AssertionError("Native server exited before startup")
                try:
                    if requests.get(base + "/api/desktop/health", timeout=1).json()["ok"]:
                        break
                except requests.RequestException:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("Native runtime did not start")
            yield base
            logfile.seek(0)
            assert b"External connect attempted" not in logfile.read()
        except BaseException:
            logfile.seek(0)
            sys.stderr.write(logfile.read().decode(errors="replace"))
            raise
        finally:
            process.terminate()
            process.wait(timeout=15)


def table_fingerprint(db, names):
    with db.connect() as conn:
        state = []
        for name in names:
            rows = conn.execute(f"SELECT * FROM {db.table(name)}").fetchall()
            state.append(sorted(json.dumps(dict(row), default=str, sort_keys=True) for row in rows))
        return hashlib.sha256(json.dumps(state).encode()).hexdigest()


def browser_test(base, executable, user):
    with sync_playwright() as playwright, playwright.chromium.launch(executable_path=executable, args=["--no-sandbox"]) as browser:
        for width in (1280, 390):
            external = []
            with browser.new_context(viewport={"width":width,"height":850}, service_workers="block") as context:
                def only_self(route):
                    if route.request.url.startswith(base + "/"):
                        route.continue_()
                    else:
                        external.append(urlsplit(route.request.url).hostname)
                        route.abort()
                context.route("**/*", only_self)
                page = context.new_page()
                page.goto(base + "/#/settings/account")
                login = page.get_by_label("Login", exact=True)
                expect(login).to_be_visible()
                expect(page.get_by_role("button", name="Continue with Google")).to_have_count(0)
                login.fill(user)
                page.locator("#authPassword").fill(PASSWORD)
                page.get_by_role("button", name="Sign In", exact=True).click()
                expect(page.get_by_role("button", name="Sign Out")).to_be_visible()
                page.reload()
                expect(page.get_by_role("button", name="Sign Out")).to_be_visible()
                bookmarks = page.locator('a[href="#/bookmarks"]').first
                expect(bookmarks).to_be_visible()
                bookmarks.click()
                expect(page).to_have_url(base + "/#/bookmarks")
                page.goto(base + "/#/settings/account")
                page.get_by_role("button", name="Sign Out").click()
                expect(page.get_by_label("Login", exact=True)).to_be_visible()
                assert not external
    print("PASS 1280px and 390px online-to-private sign-in, session reload, Bookmarks navigation and logout; no external browser request")


def exercise_api(base, db, user):
    # Freeze the application's schema identity for all API assertions.
    origin = {"Origin":base}
    payload = {"login":"fixture-reader","password":PASSWORD}
    with requests.Session() as client:
        client.headers.update(origin)
        assert client.get(base + "/api/auth/config", timeout=5).json()["mode"] == "native"
        assert not client.get(base + "/api/account/me", headers={"Authorization":"Bearer legacy-fixture-token"},
                              timeout=5).json()["authenticated"]
        assert client.post(base + "/api/auth/login", headers={"Origin":"https://outside.invalid"},
                           json=payload, timeout=5).status_code == 403
        assert client.post(base + "/api/auth/login", json={**payload,"password":"wrong"}, timeout=5).status_code == 401
        assert client.post(base + "/api/auth/login", data=b"x"*4097, timeout=5).status_code == 413
        good = client.post(base + "/api/auth/login", json=payload, timeout=5)
        assert good.ok and "HttpOnly" in good.headers["Set-Cookie"] and "SameSite=strict" in good.headers["Set-Cookie"]
        token = client.cookies[native_auth.LOCAL_COOKIE]
        assert client.get(base + "/api/account/me",timeout=5).json()["user"]["user_id"] == user
        assert client.get(base + "/api/account/bookmarks",timeout=5).json()["bookmarks"][0]["chapter_number"] == 1
        assert client.get(base + "/api/admin/users",timeout=5).status_code == 401
        assert client.put(base + "/api/account/preferences", headers={"Origin":"null"}, json={"theme":"dark"},
                          timeout=5).status_code == 403
        assert client.post(base + "/api/auth/logout",timeout=5).ok
        assert not client.get(base + "/api/account/me",cookies={native_auth.LOCAL_COOKIE:token},timeout=5).json()["authenticated"]
        assert client.post(base + "/api/auth/login",json=payload,timeout=5).ok
        with db.connect() as conn:
            conn.execute(f'UPDATE {db.table("local_auth_sessions")} SET expires_at = 0 WHERE user_id = ?', (user,))
        assert not client.get(base + "/api/account/me",timeout=5).json()["authenticated"]
        assert client.post(base + "/api/auth/login",json=payload,timeout=5).ok
        native_auth.enroll(db, user, "fixture-reader", RESET, reset=True)
        assert not client.get(base + "/api/account/me",timeout=5).json()["authenticated"]
        assert client.post(base + "/api/auth/login",json=payload,timeout=5).status_code == 401
        assert client.post(base + "/api/auth/login",json={**payload,"password":RESET},timeout=5).ok
        assert client.post(base + "/api/admin/login",json={"password":"bad"},timeout=5).status_code == 401
        assert client.post(base + "/api/admin/login",json={"password":"fixture emergency passphrase"},timeout=5).ok
        admin_token = client.cookies["gt_admin_session"]
        assert client.get(base + "/api/admin/users",timeout=5).ok
        assert client.post(base + "/api/admin/logout",timeout=5).ok
        assert client.get(base + "/api/admin/users",cookies={"gt_admin_session":admin_token},timeout=5).status_code == 401
        # Seed the upcoming minute bucket directly. All real API attempts hit
        # the atomic guard; no slow loop or wall-clock-minute flake is needed.
        slot = int(hashlib.sha256(b"fixture-reader").hexdigest()[:8],16) % 4096
        with db.connect() as conn:
            conn.execute(f'DELETE FROM {db.table("local_auth_limits")} WHERE bucket = ?', (f"account:{slot}",))
            conn.execute(f'INSERT INTO {db.table("local_auth_limits")} VALUES (?, ?, ?)',
                         (f"account:{slot}", int(time.time())//60, 10))
        assert client.post(base + "/api/auth/login",json=payload,timeout=5).status_code == 429
    print("PASS local credentials, cross-origin rejection, legacy bearer isolation, role denial, password reset, expiry, 429, protected admin access and revocation")


def restore_fixture(url, schema, container, expected, names, user):
    database = f"iagt_auth_restore_{uuid4().hex}"
    shell = ["docker", "exec", "-i", container]
    dump = subprocess.check_output([*shell, "pg_dump", "-U", "postgres", "-d", "iagt_auth_fixture", "-n", schema])
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(f'CREATE DATABASE "{database}"')
        try:
            subprocess.run([*shell, "psql", "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1", "-q"],
                           input=dump, check=True)
            restored_url = make_conninfo(url, dbname=database)
            recovered = Database(restored_url)
            assert table_fingerprint(recovered, names) == expected
            assert recovered.user_profile(user)["user_id"] == user
            recovered.initialize()
            assert table_fingerprint(recovered, names) == expected
        finally:
            connection.execute(f'DROP DATABASE "{database}"')
    print("PASS PostgreSQL 18 logical restore preserved chapter/edition/identity/bookmark/progress checksums")


def main():
    url = os.environ["IAGT_AUTH_FIXTURE_DSN"]
    container = os.environ["IAGT_AUTH_FIXTURE_CONTAINER"]
    parsed = urlsplit(url)
    assert parsed.hostname == "127.0.0.1" and parsed.path == "/iagt_auth_fixture"
    assert len(container) == 64 and all(c in "0123456789abcdef" for c in container)
    # Validate that both the host DSN and Docker commands target the same fixture.
    inside = subprocess.check_output(["docker","exec",container,"psql","-U","postgres","-At",
                                      "-d","iagt_auth_fixture","-c",
                                      "SELECT system_identifier::text FROM pg_control_system()"], text=True).strip()
    with psycopg.connect(url, autocommit=True) as connection:
        assert connection.info.server_version >= 180000 and connection.info.server_version < 190000
        assert connection.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0] == inside
    schema = f"native_{uuid4().hex}"
    os.environ.update(DB_SCHEMA=schema, IAGT_AUTH_ORIGIN="http://127.0.0.1", APP_ENV="test")
    role = f"app_{uuid4().hex}"
    passphrase = secrets.token_urlsafe(24)
    with psycopg.connect(url, autocommit=True) as setup:
        setup.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role),sql.Literal(passphrase)))
        setup.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(sql.Identifier(schema),sql.Identifier(role)))
        permissions = setup.execute("SELECT has_database_privilege(%s, current_database(), 'CREATE')",
                                    (role,)).fetchone()
        assert permissions == (False,)
    app_url = make_conninfo(url, user=role, password=passphrase)
    db = Database(app_url)
    user = str(uuid4())
    names = ["novels","chapters","chapter_editions","user_profiles","bookmarks","reading_progress"]
    try:
        db.initialize()
        db.ensure_user_profile(user, "native-fixture@example.invalid")
        db.save_novel_metadata("fixture-library", {"title":"Fixture Library"})
        db.upsert_chapter("fixture-library", 1, "Chapter 1", "Original fixture", "Reference fixture", "Translated fixture")
        db.save_bookmark(user,"fixture-library",1)
        db.save_reading_progress(user,"fixture-library",1,"english",50)
        job = db.create_translation_job("fixture-library", [1], {"model":"gpt-6-luna"})
        expected = table_fingerprint(db,names)
        native_auth.initialize(db)
        native_auth.initialize(db)
        native_auth.enroll(db,user,"fixture-reader",PASSWORD)
        assert table_fingerprint(db,names) == expected
        with server(app_url,schema) as base:
            browser_test(base,os.environ["IAGT_AUTH_FIXTURE_CHROMIUM"],"fixture-reader")
            exercise_api(base,db,user)
            assert db.translation_job(str(job["id"]))["status"] == "queued"
        assert table_fingerprint(db,names) == expected
        restore_fixture(url,schema,container,expected,names,user)
        print("PASS native scope, unchanged content, no automatic translation, and PostgreSQL role/ownership compatibility")
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
            connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


if __name__ == "__main__":
    main()
