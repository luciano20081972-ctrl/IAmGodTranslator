"""Rehearse the qualified runtime and rollout checks against an isolated PostgreSQL 18 fixture."""
from contextlib import contextmanager
import importlib.util
import os
import secrets
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid

import psycopg
from psycopg import sql
import requests

DIRECTORY = Path(__file__).resolve().parents[1]
APP = DIRECTORY.parents[1] / "IAmGodTranslator_Render_Deploy"
spec = importlib.util.spec_from_file_location("operator", DIRECTORY / "go-live.py")
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)
sys.path.insert(0, str(APP))
from app.db import Database


@contextmanager
def server(env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app",
                                    "--host", "127.0.0.1", "--port", str(port),
                                    "--no-access-log"], cwd=APP, env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read().decode())
                try:
                    if requests.get(base + "/api/desktop/health", timeout=1).json()["ok"]:
                        break
                except requests.RequestException:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("Runtime did not start")
            yield base
        finally:
            process.terminate()
            process.wait(timeout=15)


def main():
    url = os.environ["IAGT_AUTH_FIXTURE_DSN"]
    parsed = urlsplit(url)
    assert parsed.hostname == "127.0.0.1" and parsed.path == "/iagt_auth_fixture"
    schema = f"operator_{uuid.uuid4().hex}"
    app_role = f"role_{uuid.uuid4().hex}"
    fixture_password = secrets.token_urlsafe(24)
    with psycopg.connect(url, autocommit=True) as setup:
        setup.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(app_role), sql.Literal(fixture_password)))
        setup.execute(sql.SQL("GRANT CREATE ON DATABASE iagt_auth_fixture TO {}").format(sql.Identifier(app_role)))
    app_url = parsed._replace(netloc=f"{app_role}:{fixture_password}@{parsed.hostname}:{parsed.port}").geturl()
    os.environ["DB_SCHEMA"] = schema
    db = Database(app_url)
    assert db.config.backend == "postgres"
    db.initialize()
    db.save_novel_metadata("fixture-library", {"title": "Fixture Library"})
    db.upsert_chapter("fixture-library", 1, "Chapter One", "Fixture original", None, "Fixture translation")
    with db.connect() as conn:
        version = conn.execute("SHOW server_version").fetchone()["server_version"]
        assert version.startswith("18.")
    with psycopg.connect(url) as admin:
        identity = admin.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
    operator.pg_check({"postgres": {"container_id": os.environ["IAGT_AUTH_FIXTURE_CONTAINER"],
                                     "system_id": identity, "database": parsed.path[1:], "schema": schema, "app_role": app_role}})
    operator.pg_dsn(app_url, {"hostname": parsed.hostname, "port": parsed.port, "database": parsed.path[1:],
                          "schema": schema, "app_role": app_role}, schema)
    try:
        operator.pg_dsn(app_url, {"hostname": parsed.hostname, "port": parsed.port, "database": "wrong",
                              "schema": schema, "app_role": app_role}, schema)
    except operator.Stop:
        pass
    else:
        raise AssertionError("Wrong database was accepted")

    with tempfile.TemporaryDirectory() as files:
        root = Path(files)
        password = "quiet-fir orchard harbor"
        (root / "fixture-password").write_text(password + "\n")
        (root / "fixture-session").write_text("fixture signing material\n")
        # Exact application source, with only secret path constants pointed at
        # isolated files. Compose's entrypoint loading is checked separately.
        script = root / "phase_a_fixture.py"
        script.write_text("from app import main\n"
                          f"main.ADMIN_PASSWORD_SECRET_FILE = {str(root / 'fixture-password')!r}\n"
                          f"main.ADMIN_SESSION_SECRET_FILE = {str(root / 'fixture-session')!r}\n"
                          "app = main.app\n")
        environment = {**os.environ, "DATABASE_URL": app_url, "TRANSLATION_AUTOSTART": "false",
                       "PYTHONPATH": os.pathsep.join([str(root), str(APP)])}
        for name in ("ADMIN_PASSWORD", "ADMIN_SESSION_SECRET"):
            environment.pop(name, None)
        # Uvicorn launcher targets the shallow fixture adapter.
        original = subprocess.Popen
        def from_files(args, *pos, **options):
            return original([("phase_a_fixture:app" if item == "app.main:app" else item) for item in args],
                            *pos, **options)
        from unittest.mock import patch
        with patch.object(subprocess, "Popen", side_effect=from_files), server(environment) as base, requests.Session() as client:
            assert client.get(base + "/api/admin/users", timeout=5).status_code == 401
            assert client.post(base + "/api/admin/login", json={"password":"wrong"}, timeout=5).status_code == 401
            good = client.post(base + "/api/admin/login", json={"password":password}, timeout=5)
            assert good.ok and "HttpOnly" in good.headers["Set-Cookie"]
            assert client.get(base + "/api/admin/session", timeout=5).json()["admin"]
            assert client.get(base + "/api/admin/users", timeout=5).ok
            assert client.get(base + "/api/novels", timeout=5).json()["novels"][0]["id"] == "fixture-library"
            assert client.post(base + "/api/admin/logout", timeout=5).ok
            assert client.get(base + "/api/admin/users", timeout=5).status_code == 401
            (root / "fixture-password").unlink()
            assert client.get(base + "/api/desktop/health", timeout=5).ok
            assert client.post(base + "/api/admin/login", json={"password":password}, timeout=5).status_code == 503
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        conn.execute(sql.SQL("REVOKE CREATE ON DATABASE iagt_auth_fixture FROM {}").format(sql.Identifier(app_role)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(app_role)))
    print("PASS PostgreSQL 18 and homelab_admin identity, local file secrets, admin login/session/logout, wrong-password and protected-route denial, healthy warm without password reproduces 503")


if __name__ == "__main__":
    main()
