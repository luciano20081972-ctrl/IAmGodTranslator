"""Exercise the loaded image, including a replacement against retained disposable PG18 data."""

from contextlib import contextmanager
import ctypes
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import psycopg

sys.path.insert(0, "/app")
from app.db import Database
from app.owner_server import process_start

DSN = "postgresql://postgres@/iagt_auth_fixture?host=/run/fixture-postgres"
ORIGIN = "https://artifact-fixture.tailnet.ts.net"
AUTHORITY = "artifact-fixture.tailnet.ts.net"
LOGIN = "artifact@example.invalid"
ACCOUNT = "11111111-1111-4111-8111-111111111111"
NOVEL = "artifact-fixture"


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(5)
        self.sock.connect(self.path)


def request(path, endpoint, method="GET", body=None, cookie=None):
    connection = UnixHTTP(path)
    headers = {"X-Forwarded-Host": AUTHORITY, "X-Forwarded-Proto": "https",
               "X-Forwarded-For": "100.64.0.10", "Tailscale-User-Login": LOGIN,
               "Origin": ORIGIN, "X-IAGT-Owner-Intent": "1"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    try:
        connection.request(method, endpoint, json.dumps(body) if body is not None else None, headers)
        reply = connection.getresponse()
        return reply.status, json.loads(reply.read()), reply.getheader("Set-Cookie")
    finally:
        connection.close()


def healthy(status, health, commit, build):
    return (status == 200 and health["ok"] is True and health["database"] == "reachable"
            and health["deployment_source_commit"] == commit and health["frontend_build_id"] == build)


def probe(path, commit, build, job):
    # Synthetic kernel-identified Serve peer within a network-isolated fixture.
    assert ctypes.CDLL(None).prctl(15, b"tailscaled", 0, 0, 0) == 0
    print("ready", flush=True)
    assert sys.stdin.readline().strip() == "check"
    status, health, _ = request(path, "/api/desktop/health")
    assert healthy(status, health, commit, build), (status, health)
    assert not healthy(status, health, "f" * 40, build), "wrong release passed health verification"
    assert not healthy(503, health, commit, build), "failed HTTP health accepted"
    status, account, _ = request(path, "/api/account/me")
    assert status == 200 and account["user"]["user_id"] == ACCOUNT
    assert request(path, "/api/admin/users")[0] == 401
    status, _, cookie = request(path, "/api/owner/admin", "PUT", {"active": True})
    assert status == 200 and cookie
    cookie = cookie.split(";", 1)[0]
    assert request(path, "/api/admin/users", cookie=cookie)[0] == 200
    path_job = f"/api/translation/jobs/{job}"
    status, payload, _ = request(path, path_job, cookie=cookie)
    assert status == 200 and payload["job"]["status"] == "queued"
    assert len(payload["job"]["items"]) == 1 and payload["job"]["items"][0]["attempts"] == 0
    approval = {"approve_spend": True, "max_total_budget": 0.05, "max_per_chapter_budget": 0.01}
    status, error, _ = request(path, path_job + "/run-next", "POST", approval, cookie)
    assert status == 503 and "protected OpenAI credential" in error["detail"]
    assert request(path, "/api/owner/admin", "PUT", {"active": False}, cookie)[0] == 200
    assert request(path, "/api/admin/users", cookie=cookie)[0] == 401


@contextmanager
def process(args, **options):
    child = subprocess.Popen(args, **options)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def wait_for_postgres():
    for _ in range(60):
        try:
            with psycopg.connect(DSN, connect_timeout=1) as conn:
                assert 180000 <= conn.info.server_version < 190000
                if conn.execute("SHOW listen_addresses").fetchone()[0]:
                    return
        except psycopg.OperationalError:
            pass
        time.sleep(0.5)
    raise RuntimeError("Disposable PostgreSQL 18 fixture is unavailable")


def observe(root, commit, build, job, db_env):
    path = root / "app.sock"
    args = [sys.executable, __file__, "--probe", str(path), commit, build, job]
    with process(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as peer:
        assert peer.stdout.readline().strip() == "ready"
        env = dict(db_env, RENDER_GIT_COMMIT=commit, IAGT_AUTH_MODE="owner", AUTH_ENABLED="true",
                   IAGT_OWNER_ORIGIN=ORIGIN, IAGT_OWNER_ALLOWLIST=str(root / "owner.json"),
                   IAGT_OWNER_SOCKET=str(path), IAGT_SERVE_PID=str(peer.pid),
                   IAGT_SERVE_START_TICKS=str(process_start(peer.pid)), IAGT_SERVE_UID=str(os.getuid()))
        with process([sys.executable, "-m", "app.owner_server"], env=env) as server:
            for _ in range(120):
                assert server.poll() is None, "Loaded image owner server stopped"
                with socket.socket(socket.AF_UNIX) as ready:
                    try:
                        ready.connect(str(path))
                    except (FileNotFoundError, ConnectionRefusedError):
                        pass
                    else:
                        break
                time.sleep(0.05)
            else:
                raise RuntimeError("Loaded image owner server did not create its socket")
            try:
                request(path, "/api/desktop/health")
            except (ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected):
                pass
            else:
                raise AssertionError("Untrusted Unix peer reached the owner image")
            peer.stdin.write("check\n")
            peer.stdin.flush()
            assert peer.wait(timeout=20) == 0


def rehearse(commit, build):
    assert os.getuid() == 10000 and {name for _, name in socket.if_nameindex()} == {"lo"}
    assert os.environ["TRANSLATION_AUTOSTART"] == "false"
    assert not os.getenv("OPENAI_API_KEY") and not Path("/run/secrets/iagt_openai_api_key").exists()
    wait_for_postgres()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        allow = root / "owner.json"
        allow.write_text(json.dumps({"login": LOGIN, "user_id": ACCOUNT}), encoding="ascii")
        allow.chmod(0o600)
        os.environ["DB_SCHEMA"] = "artifact_fixture"
        db = Database(DSN)
        db.initialize()
        db.ensure_user_profile(ACCOUNT, LOGIN, "admin", "Synthetic owner")
        db.save_novel_metadata(NOVEL, {"title": "Artifact fixture"})
        db.upsert_chapter(NOVEL, 1, "Chapter 1", "Original fixture", None, "Existing English fixture", "gpt-4o-mini")
        job = db.create_translation_job(NOVEL, [1], {"only_untranslated": False, "model": "gpt-6-luna",
                                        "max_total_budget": 0.05, "max_per_chapter_budget": 0.01})
        job_id = str(job["id"])
        english = db.chapter_text(NOVEL, 1, "english")
        db_env = dict(os.environ, DATABASE_URL=DSN)
        for extra in ([], ["--check-sequences"]):
            result = subprocess.check_output([sys.executable, "tools/prepare_translation_queue.py", *extra], env=db_env)
            assert json.loads(result)["ok"] is True
        observe(root, "0" * 40, build, job_id, db_env)
        observe(root, commit, build, job_id, db_env)
        after = db.translation_job(job_id)
        assert after["status"] == "queued" and after["actual_cost"] == 0 and after["items"][0]["attempts"] == 0
        assert db.chapter_text(NOVEL, 1, "english") == english
    print("PASS imported Linux amd64 image, isolated PG18 replacement, queue and sequence preflight, owner ingress, failed health and credential controls, retained edition and zero attempts")


if __name__ == "__main__":
    if sys.argv[1] == "--probe":
        probe(*sys.argv[2:])
    else:
        rehearse(*sys.argv[1:])
