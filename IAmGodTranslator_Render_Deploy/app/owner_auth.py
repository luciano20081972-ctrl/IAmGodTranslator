"""Single-owner identity and scoped administrator sessions for Tailscale Serve."""
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import urlsplit
from uuid import UUID

from app import native_auth

COOKIE = "__Host-iagt_owner_admin"
CSRF_HEADER = "X-IAGT-Owner-Intent"
ADMIN_SECONDS = 30 * 60
TAILNETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
PEER_EXTENSION = "iagt.trusted_tailscaled"
LISTENER_ACTIVE = False


@dataclass(frozen=True)
class Owner:
    origin: str
    host: str
    login: str
    user_id: str

    @property
    def binding(self):
        return hashlib.sha256(f"{self.origin}\n{self.login}\n{self.user_id}".encode()).hexdigest()


def unique_object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate allowlist key")
    return values


def configuration() -> Owner:
    origin = os.environ.get("IAGT_OWNER_ORIGIN", "")
    url = urlsplit(origin)
    if (not url.hostname or not re.fullmatch(r"[a-z0-9][a-z0-9.-]+\.ts\.net", url.hostname)
            or origin != f"https://{url.netloc}" or url.username is not None or url.password is not None
            or url.netloc != url.hostname + (f":{url.port}" if url.port is not None else "") or url.port == 0):
        raise RuntimeError("Set one exact HTTPS Tailscale Serve origin")
    path = Path(os.environ.get("IAGT_OWNER_ALLOWLIST", ""))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096 or info.st_mode & 0o007:
            raise RuntimeError("Use a protected owner allowlist file")
        data = json.loads(stream.read(4097), object_pairs_hook=unique_object)
    if not isinstance(data, dict) or set(data) != {"login", "user_id"}:
        raise RuntimeError("The allowlist must select one login and existing UUID")
    login, user_id = data["login"], data["user_id"]
    if (not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+_~^/=-]+@[A-Za-z0-9.-]+", login)
            or len(login) > 254 or str(UUID(user_id)) != user_id):
        raise RuntimeError("Invalid owner identity mapping")
    return Owner(origin, url.netloc, login, user_id)


def admissible(request, owner: Owner) -> bool:
    if request.scope.get(PEER_EXTENSION) is not True:
        return False
    headers = request.headers
    # Serve's Unix proxy sends Host: localhost and forwards the public authority separately.
    expected = {"host": "localhost", "x-forwarded-host": owner.host,
                "x-forwarded-proto": "https", "tailscale-user-login": owner.login}
    if (any(headers.getlist(key) != [value] for key, value in expected.items())
            or "tailscale-funnel-request" in headers
            or any("_" in key and key.replace("_", "-") in {*expected, "x-forwarded-for", "tailscale-funnel-request"}
                   for key in headers)):
        return False
    forwarded = headers.getlist("x-forwarded-for")
    if len(forwarded) != 1:
        return False
    try:
        address = ipaddress.ip_address(forwarded[0])
    except ValueError:
        return False
    return any(address in network for network in TAILNETS)


def valid_write(request, owner: Owner) -> bool:
    return (request.headers.getlist("origin") == [owner.origin]
            and request.headers.getlist(CSRF_HEADER) == ["1"])


def existing_profile(db, owner):
    profile = db.user_profile(owner.user_id)
    if profile and profile["role"] in {"user", "translator", "admin"}:
        return profile
    return None


def initialize(db, owner):
    if db.config.backend != "postgres" or not existing_profile(db, owner):
        raise RuntimeError("Owner mode requires an existing enabled UUID in the approved PostgreSQL schema")
    table = db.table("owner_admin_sessions")
    with db.connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(130611, 6)")
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            digest TEXT PRIMARY KEY, owner_binding TEXT NOT NULL, expires_at BIGINT NOT NULL
        )""")
        conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        conn.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
        for role in ("anon", "authenticated", "service_role"):
            if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = ?", (role,)).fetchone():
                conn.execute(f"REVOKE ALL ON {table} FROM {role}")


def elevated(db, owner, token):
    digest = native_auth.token_digest(token)
    if not digest:
        return False
    with db.connect() as conn:
        return conn.execute(f"""SELECT 1 FROM {db.table('owner_admin_sessions')}
            WHERE digest = ? AND owner_binding = ? AND expires_at > ?""",
            (digest, owner.binding, int(time.time()))).fetchone() is not None


def set_admin(db, owner, old, active):
    now = int(time.time())
    token = secrets.token_urlsafe(32) if active else None
    table = db.table("owner_admin_sessions")
    with db.connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(130611, 6)")
        conn.execute(f"DELETE FROM {table} WHERE digest = ? AND owner_binding = ?",
                     (native_auth.token_digest(old), owner.binding))
        if active:
            conn.execute(f"DELETE FROM {table} WHERE expires_at <= ? OR owner_binding <> ?", (now, owner.binding))
            conn.execute(f"""DELETE FROM {table} WHERE digest IN (
                SELECT digest FROM {table} ORDER BY expires_at DESC, digest OFFSET 7
            )""")
            conn.execute(f"INSERT INTO {table} VALUES (?, ?, ?)",
                         (native_auth.token_digest(token), owner.binding, now + ADMIN_SECONDS))
    return token
