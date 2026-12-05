"""Isolated PG18 + real Unix peer credentials + HTTPS browser rehearsal."""
from contextlib import contextmanager
import ctypes
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.db import Database
from app.owner_server import process_start

LOGIN = "owner@example.invalid"
HOST = "owner.fixture.ts.net"


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def proxy(directory):
    # Synthetic peer only. The production launcher pins the actual systemd
    # service PID and start time, and never launches this fixture.
    assert ctypes.CDLL(None).prctl(15, b"tailscaled", 0, 0, 0) == 0

    class Proxy(http.server.BaseHTTPRequestHandler):
        def forward(self):
            case = self.headers.get("X-Fixture-Case")
            identity = "visitor@example.invalid" if case in {"visitor", "spoofed"} else LOGIN
            # Tailscale Serve uses http://localhost for Unix socket requests.
            entries = {"Host": "localhost", "X-Forwarded-Host": self.headers["Host"], "X-Forwarded-Proto": "https",
                       "X-Forwarded-For": "100.101.102.103", "Tailscale-User-Login": identity}
            if case in {"missing", "tagged"}:
                entries.pop("Tailscale-User-Login")
            if case == "funnel":
                entries["Tailscale-Funnel-Request"] = "?1"
            if case == "insecure":
                entries["X-Forwarded-Proto"] = "http"
            if case == "wrong-backend-host":
                entries["Host"] = "alternate.invalid"
            if case == "backend-host-with-port":
                entries["Host"] = "localhost:8444"
            if case == "external-backend-host":
                entries["Host"] = self.headers["Host"]
            if case == "wrong-forwarded-host":
                entries["X-Forwarded-Host"] = "alternate.invalid"
            if case == "wrong-forwarded-port":
                entries["X-Forwarded-Host"] = HOST if self.headers["Host"].endswith(":8444") else f"{HOST}:8444"
            if case == "alternate":
                entries["X-Forwarded-For"] = "192.168.0.18"
            if case == "underscore":
                entries["Tailscale_User_Login"] = LOGIN
            connection = UnixHTTP(str(directory / "socket" / "app.sock"))
            try:
                connection.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
                for key, value in entries.items():
                    connection.putheader(key, value)
                if case == "ambiguous":
                    connection.putheader("Tailscale-User-Login", LOGIN)
                if case == "duplicate-forwarded-host":
                    connection.putheader("X-Forwarded-Host", entries["X-Forwarded-Host"])
                if case == "duplicate-backend-host":
                    connection.putheader("Host", entries["Host"])
                for header in ("Origin", "X-IAGT-Owner-Intent", "Content-Type", "Cookie", "Authorization"):
                    for value in self.headers.get_all(header, []):
                        connection.putheader(header, value)
                count = int(self.headers.get("Content-Length", 0))
                connection.putheader("Content-Length", str(count))
                connection.endheaders(self.rfile.read(count) if count else None)
                response = connection.getresponse()
                data = response.read()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in {"transfer-encoding", "connection", "date", "server", "content-length"}:
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ssl.SSLEOFError):
                        pass
            finally:
                connection.close()

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = forward

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "cert.pem", directory / "key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    port_file = directory / "port.tmp"
    port_file.write_text(str(server.server_port))
    port_file.replace(directory / "port")
    server.serve_forever()


def wait_for(process, ready):
    for _ in range(150):
        if process.poll() is not None:
            raise RuntimeError(f"Fixture process stopped with {process.returncode}")
        if ready():
            return
        time.sleep(0.05)
    raise RuntimeError("Fixture startup timed out")


def listening(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    return True


def fingerprint(db):
    tables = ("novels", "chapters", "chapter_editions", "user_profiles", "user_preferences",
              "bookmarks", "reading_progress")
    with db.connect() as connection:
        values = [sorted(json.dumps(dict(row), default=str, sort_keys=True)
                         for row in connection.execute(f"SELECT * FROM {db.table(table)}").fetchall())
                  for table in tables]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def api_tests(directory, port, origin, user_id, db):
    origin_header = {"Origin":origin,"X-IAGT-Owner-Intent":"1"}
    external_port = urlsplit(origin).port or 443
    # Keep the public authority while connecting to an unprivileged fixture port.
    def call(path, method="GET", *, headers=None, body=None):
        args = ["curl","--silent","--show-error","--noproxy","*","--connect-to",f"{HOST}:{external_port}:127.0.0.1:{port}",
                "--cacert",str(directory/"cert.pem"),"-i","-X",method,origin+path]
        for key,value in (headers or {}).items():
            args.extend(("-H",f"{key}: {value}"))
        if body is not None:
            args.extend(("-H","Content-Type: application/json","--data-binary",json.dumps(body)))
        out=subprocess.check_output(args).decode()
        headers_out, _, payload=out.partition("\r\n\r\n")
        return int(headers_out.split()[1]), headers_out, payload

    status, _, payload = call("/api/desktop/health")
    assert status == 200, f"Serve Unix health on HTTPS port {external_port} returned {status}: {payload}"
    assert json.loads(payload)["ok"] is True
    for case in ("visitor","spoofed","tagged","missing","ambiguous","underscore","funnel","insecure","alternate",
                 "wrong-backend-host","backend-host-with-port","external-backend-host","wrong-forwarded-host",
                 "wrong-forwarded-port","duplicate-forwarded-host"):
        supplied={"X-Fixture-Case":case, "Tailscale-User-Login":LOGIN}
        assert call("/api/novels",headers=supplied)[0] == 403, case
        assert call("/static/app.js",headers=supplied)[0] == 403, case
    # h11 rejects multiple Host fields before the request reaches the application.
    assert call("/api/desktop/health", headers={"X-Fixture-Case":"duplicate-backend-host"})[0] == 400
    bare=UnixHTTP(str(directory/"socket"/"app.sock"))
    try:
        bare.request("GET","/api/novels",headers={"Host":"localhost","Tailscale-User-Login":LOGIN,
                     "X-Forwarded-Host":urlsplit(origin).netloc, "X-Forwarded-For":"100.101.102.103","X-Forwarded-Proto":"https"})
        bare.getresponse()
    except (ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected):
        pass
    else:
        raise AssertionError("Same-UID alternate Unix peer was accepted")
    finally:
        bare.close()
    code, headers, body=call("/api/account/me")
    assert code==200 and "no-store" in headers.lower()
    assert json.loads(body)["user"]["user_id"]==user_id and json.loads(body)["user"]["role"]=="user"
    assert call("/api/admin/users")[0]==401
    assert call("/api/translation/estimate","POST",headers=origin_header,body={})[0]==401
    for path in ("/api/admin/login","/api/auth/login","/api/admin/logout","/api/auth/logout"):
        assert call(path,"POST",headers=origin_header,body={"password":"fixture"} if path.endswith("login") else None)[0]==404
    for rejected in ({}, {"Origin":origin}, {"X-IAGT-Owner-Intent":"1"}, {**origin_header,"Origin":"https://evil.invalid"}):
        assert call("/api/owner/admin","PUT",headers=rejected,body={"active":True})[0]==403
    status, headers, _=call("/api/owner/admin","PUT",headers=origin_header,body={"active":True})
    assert status==200
    cookie_line=next(line for line in headers.splitlines() if line.lower().startswith("set-cookie: "))
    assert all(flag in cookie_line for flag in ("__Host-iagt_owner_admin=", "HttpOnly","Secure","SameSite=strict"))
    cookie=cookie_line.split(": ",1)[1].split(";",1)[0]
    admin={**origin_header,"Cookie":cookie}
    assert call("/api/admin/users",headers=admin)[0]==200
    assert call("/api/admin/users",headers={**admin,"X-Fixture-Case":"visitor"})[0]==403
    assert call("/api/owner/admin","PUT",headers=admin,body={"active":False})[0]==200
    assert call("/api/admin/users",headers=admin)[0]==401
    status, headers, _=call("/api/owner/admin","PUT",headers=origin_header,body={"active":True})
    assert status==200
    cookie=next(line for line in headers.splitlines() if line.lower().startswith("set-cookie: ")).split(": ",1)[1].split(";",1)[0]
    with db.connect() as connection:
        connection.execute(f"UPDATE {db.table('owner_admin_sessions')} SET expires_at = 0")
    assert call("/api/admin/users",headers={"Cookie":cookie})[0]==401
    assert call("/api/novels/owner-fixture/chapters/1/reference")[0]==401
    print(f"PASS Serve Unix health on HTTPS port {external_port}, exact and unique authorities, owner identity, "
          "socket peer, alternate proxy, spoofing, CSRF, admin revocation, expiry and legacy/native denial")


def browsers(origin, port, chromium, job_id):
    with sync_playwright() as manager, manager.chromium.launch(executable_path=chromium, args=[
        "--no-sandbox","--no-proxy-server",f"--host-resolver-rules=MAP {HOST} 127.0.0.1:{port}",
    ]) as browser:
        for width in (1280,390):
            with browser.new_context(viewport={"width":width,"height":850},ignore_https_errors=True) as context:
                outside=[]
                def block(route):
                    if route.request.url.startswith(origin+"/"):
                        route.continue_()
                    else:
                        outside.append(urlsplit(route.request.url).hostname)
                        route.abort()
                context.route("**/*",block)
                page=context.new_page()
                errors=[]
                page.on("pageerror",lambda e:errors.append(str(e)))
                page.goto(origin+"/#/account")
                switch=page.get_by_role("button",name="Administrator mode",exact=True).first
                expect(switch).to_have_attribute("aria-pressed","false")
                expect(page.locator("input[type=password], input[type=email]")).to_have_count(0)
                switch.press("Space")
                expect(switch).to_have_attribute("aria-pressed","true")
                page.reload()
                expect(switch).to_have_attribute("aria-pressed","true")
                page.goto(origin+f"/#/jobs/{job_id}")
                run_translation=page.get_by_role("button",name="Run translation",exact=True).first
                expect(run_translation).to_be_visible()
                run_translation.press("Enter")
                spending=page.get_by_role("dialog",name="Run translation with OpenAI?")
                expect(spending).to_contain_text("Maximum total USD 0.05, maximum per chapter USD 0.01")
                cancel=spending.get_by_role("button",name="Cancel")
                expect(cancel).to_be_focused()
                cancel.press("Escape")
                expect(spending).to_have_count(0)
                expect(run_translation).to_be_focused()
                run_translation.press("Enter")
                spending.get_by_role("button",name="Approve and run").press("Enter")
                expect(page.get_by_text("The protected OpenAI credential is unavailable.",exact=False)).to_be_visible()
                page.goto(origin+"/#/admin")
                expect(page.get_by_role("button",name="Exit Admin Mode",exact=True).last).to_be_visible()
                page.get_by_role("button",name="Exit Admin Mode",exact=True).last.click()
                expect(page.get_by_role("button",name="Enable administrator mode")).to_be_visible()
                page.goto(origin+"/#/reader/owner-fixture/1/english")
                expect(page.get_by_text("Prior translation fixture", exact=False).first).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                assert not outside and not errors
    print(f"PASS 1280px and 390px Chromium at {origin}, keyboard elevation and spending confirmation, missing credential, reload, exit and unboxed Reader path")


def run():
    url = os.environ["IAGT_AUTH_FIXTURE_DSN"]
    assert urlsplit(url).hostname == "127.0.0.1" and urlsplit(url).path == "/iagt_auth_fixture"
    with psycopg.connect(url) as conn:
        assert 180000 <= conn.info.server_version < 190000
    schema=f"private_owner_{uuid4().hex}"
    os.environ["DB_SCHEMA"]=schema
    db=Database(url)
    user_id=str(uuid4())
    db.initialize()
    db.ensure_user_profile(user_id,"preserved@example.invalid","admin","Fixture Owner")
    db.save_novel_metadata("owner-fixture",{"title":"Owner Library","cover_url":"/static/icons/dark-hour-icon.svg"})
    db.upsert_chapter("owner-fixture",1,"One","Original fixture","Reference fixture","Prior translation fixture")
    db.save_user_preferences(user_id,{"accent":"red","readerTone":"paper"})
    db.save_bookmark(user_id,"owner-fixture",1)
    db.save_reading_progress(user_id,"owner-fixture",1,"english",42)
    pending=db.create_translation_job("owner-fixture",[1],{"model":"gpt-6-luna","only_untranslated":False,
                                                         "max_total_budget":0.05,"max_per_chapter_budget":0.01})
    before=fingerprint(db)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"socket").mkdir(mode=0o700)
            allow=root/"allow.json"
            allow.write_text(json.dumps({"login":LOGIN,"user_id":user_id}))
            allow.chmod(0o600)
            subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1","-subj",f"/CN={HOST}",
                            "-addext",f"subjectAltName=DNS:{HOST}","-keyout",str(root/"key.pem"),"-out",str(root/"cert.pem")],
                           check=True,capture_output=True)
            for origin in (f"https://{HOST}", f"https://{HOST}:8444"):
                with fixture_process(root, allow, schema, url, origin) as port:
                    api_tests(root,port,origin,user_id,db)
                    browsers(origin,port,os.environ["IAGT_AUTH_FIXTURE_CHROMIUM"],pending["id"])
                    assert db.translation_job(str(pending["id"]))["status"]=="queued"
                    assert db.translation_job(str(pending["id"]))["items"][0]["attempts"]==0
                    assert fingerprint(db)==before
    finally:
        with psycopg.connect(url,autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
    print("PASS PG18 existing UUID, chapters/editions, cover reference, bookmarks, progress and preferences unchanged; paid work remains queued")


@contextmanager
def fixture_process(root, allow, schema, url, origin):
    port_file=root/"port"
    port_file.unlink(missing_ok=True)
    child=subprocess.Popen([sys.executable,__file__,"--proxy",str(root)],cwd=ROOT)
    app=None
    try:
        wait_for(child,port_file.exists)
        port=int(port_file.read_text())
        env={**os.environ,"DATABASE_URL":url,"DB_SCHEMA":schema,"IAGT_AUTH_MODE":"owner","AUTH_ENABLED":"true",
             "TRANSLATION_AUTOSTART":"false","IAGT_OWNER_ORIGIN":origin,"IAGT_OWNER_ALLOWLIST":str(allow),
             "IAGT_OWNER_SOCKET":str(root/"socket"/"app.sock"),"IAGT_SERVE_PID":str(child.pid),
             "IAGT_SERVE_START_TICKS":str(process_start(child.pid)),"IAGT_SERVE_UID":str(os.getuid())}
        with tempfile.TemporaryFile() as log:
            app=subprocess.Popen([sys.executable,"-m","app.owner_server"],env=env,cwd=ROOT,stdout=log,stderr=log)
            try:
                wait_for(app,lambda: listening(root/"socket"/"app.sock"))
                yield port
            except BaseException:
                log.seek(0)
                sys.stderr.write(log.read().decode(errors="replace"))
                raise
    finally:
        for process in (app,child):
            if process is not None:
                process.terminate()
                process.wait(timeout=12)


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[1]=="--proxy":
        proxy(Path(sys.argv[2]))
    else:
        run()
