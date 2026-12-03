"""Private PostgreSQL credentials and revocable first-party sessions."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from urllib.parse import urlsplit

from app.db import Database, utc_now

COOKIE = "__Host-iagt_account"
LOCAL_COOKIE = "iagt_local_account"
SESSION_SECONDS = 8 * 60 * 60
DISABLED_ROLES = {"disabled", "expired", "removed", "revoked"}
LOGIN = r"[a-z0-9][a-z0-9@._+\-]{2,159}"
HASH_FORMAT = r"1\$([0-9a-f]{32})\$([0-9a-f]{64})"
DUMMY = "1$" + "0" * 32 + "$" + "0" * 64


class AuthDenied(Exception):
    pass


class AuthLimited(AuthDenied):
    pass


def mode() -> str:
    value = os.getenv("IAGT_AUTH_MODE", "supabase")
    if value not in {"supabase", "native", "owner"}:
        raise RuntimeError("IAGT_AUTH_MODE must be owner, native or supabase")
    return value


def enabled() -> bool:
    return os.getenv("AUTH_ENABLED", "true").lower() not in {"0", "false", "no"}


def origin() -> str:
    value = os.getenv("IAGT_AUTH_ORIGIN", "")
    parsed = urlsplit(value)
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    production = (os.getenv("APP_ENV") or os.getenv("ENV") or "").lower() in {"production", "prod"}
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or value != f"{parsed.scheme}://{parsed.netloc}" or parsed.port == 0
            or "*" in value or (parsed.scheme != "https"
                                 and not (parsed.scheme == "http" and loopback and not production))):
        raise RuntimeError("IAGT_AUTH_ORIGIN must be one exact HTTPS origin")
    return value


def cookie_name() -> str:
    return COOKIE if origin().startswith("https://") else LOCAL_COOKIE


def initialize(db: Database) -> None:
    if db.config.backend != "postgres":
        raise RuntimeError("Native authentication requires PostgreSQL")
    origin()
    profile = db.table("user_profiles")
    credential = db.table("local_auth_credentials")
    session = db.table("local_auth_sessions")
    limits = db.table("local_auth_limits")
    admin = db.table("local_admin_sessions")
    with db.connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(130611, 5)")
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {credential} (
            user_id TEXT PRIMARY KEY REFERENCES {profile}(user_id) ON DELETE CASCADE,
            login TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
            version BIGINT NOT NULL CHECK (version > 0)
        )""")
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {session} (
            digest TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES {credential}(user_id) ON DELETE CASCADE,
            credential_version BIGINT NOT NULL, expires_at BIGINT NOT NULL,
            issued_at BIGINT NOT NULL
        )""")
        conn.execute(f"""CREATE INDEX IF NOT EXISTS local_auth_sessions_owner
            ON {session} (user_id, issued_at DESC)""")
        conn.execute(f"""CREATE INDEX IF NOT EXISTS local_auth_sessions_expiration
            ON {session} (expires_at)""")
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {limits} (
            bucket TEXT PRIMARY KEY, minute BIGINT NOT NULL, attempts INTEGER NOT NULL
        )""")
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {admin} (
            digest TEXT PRIMARY KEY, expires_at BIGINT NOT NULL
        )""")
        for table in (credential, session, limits, admin):
            conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
            for role in ("anon", "authenticated", "service_role"):
                if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = ?", (role,)).fetchone():
                    conn.execute(f"REVOKE ALL ON {table} FROM {role}")


def normalize_login(value: str) -> str:
    login = value.strip().lower()
    if not re.fullmatch(LOGIN, login):
        raise AuthDenied("Invalid credentials or session")
    return login


def valid_password(password: str, minimum: int) -> bool:
    try:
        return minimum <= len(password) <= 128 and len(password.encode("utf-8")) <= 512 and "\x00" not in password
    except UnicodeError:
        return False


def password_digest(password: str, salt: bytes) -> bytes:
    # OWASP scrypt alternative to Argon2id, using one fixed stored format.
    return hashlib.scrypt(password.encode(), salt=salt, n=2**16, r=8, p=2, dklen=32, maxmem=96 * 1024 * 1024)


def verify_password(encoded: str, password: str) -> bool:
    fields = re.fullmatch(HASH_FORMAT, encoded)
    salt, expected = fields.groups() if fields else ("0" * 32, "0" * 64)
    matches = hmac.compare_digest(password_digest(password, bytes.fromhex(salt)), bytes.fromhex(expected))
    return bool(fields and matches)


def hash_slot(conn) -> None:
    for slot in range(2):
        if conn.execute("SELECT pg_try_advisory_xact_lock(130611, ?) AS held", (slot,)).fetchone()["held"]:
            return
    raise AuthLimited("Authentication temporarily limited")


def throttle(db: Database, login: str, source: str) -> None:
    def slot(value: str) -> int:
        return int(hashlib.sha256(value.encode()).hexdigest()[:8], 16) % 4096

    table = db.table("local_auth_limits")
    minute = int(time.time()) // 60
    with db.connect() as conn:
        for bucket, limit in (("global", 60), (f"account:{slot(login)}", 10), (f"source:{slot(source)}", 30)):
            charged = conn.execute(
                f"""INSERT INTO {table} AS rate (bucket, minute, attempts) VALUES (?, ?, 1)
                    ON CONFLICT(bucket) DO UPDATE SET minute = excluded.minute,
                    attempts = CASE WHEN rate.minute = excluded.minute THEN rate.attempts + 1 ELSE 1 END
                    WHERE rate.minute <> excluded.minute OR rate.attempts < ?
                    RETURNING attempts""", (bucket, minute, limit)).fetchone()
            if not charged:
                raise AuthLimited("Authentication temporarily limited")


def enroll(db: Database, user_id: str, login: str, password: str, *, reset: bool = False,
           verified_email: str | None = None) -> None:
    login = normalize_login(login)
    if not valid_password(password, 15):
        raise AuthDenied("Use a passphrase of 15 to 128 characters")
    profile = db.table("user_profiles")
    credentials = db.table("local_auth_credentials")
    sessions = db.table("local_auth_sessions")
    with db.connect() as conn:
        hash_slot(conn)
        salt = secrets.token_bytes(16)
        encoded = f"1${salt.hex()}${password_digest(password, salt).hex()}"
        user = conn.execute(f"SELECT role FROM {profile} WHERE user_id = ? FOR UPDATE", (user_id,)).fetchone()
        if verified_email is not None:
            if user or reset or not re.fullmatch(r"[^\s@]{1,128}@[^\s@]{1,128}", verified_email):
                raise AuthDenied("Import only an explicitly verified missing identity")
            # Explicit external UUID import only. Never find or link a user by email.
            now = utc_now()
            conn.execute(f"""INSERT INTO {profile} (user_id, email, role, created_at, updated_at)
                          VALUES (?, ?, 'user', ?, ?)""", (user_id, verified_email, now, now))
            user = {"role": "user"}
        if not user or user["role"] in DISABLED_ROLES:
            raise AuthDenied("Select an existing enabled profile")
        row = conn.execute(f"SELECT version FROM {credentials} WHERE user_id = ?", (user_id,)).fetchone()
        if bool(row) != reset:
            raise AuthDenied("Use --reset only for an enrolled profile")
        if reset:
            conn.execute(f"""UPDATE {credentials} SET login = ?, password_hash = ?, version = version + 1
                          WHERE user_id = ?""", (login, encoded, user_id))
            conn.execute(f"DELETE FROM {sessions} WHERE user_id = ?", (user_id,))
        else:
            conn.execute(f"INSERT INTO {credentials} VALUES (?, ?, ?, 1)", (user_id, login, encoded))


def token_digest(token: str | None) -> str | None:
    if token and re.fullmatch(r"[A-Za-z0-9_\-]{43}", token):
        return hashlib.sha256(token.encode()).hexdigest()
    return None


def sign_in(db: Database, login: str, password: str, source: str) -> str:
    login = normalize_login(login)
    if not valid_password(password, 1):
        raise AuthDenied("Invalid credentials or session")
    throttle(db, login, source)
    credentials = db.table("local_auth_credentials")
    profiles = db.table("user_profiles")
    sessions = db.table("local_auth_sessions")
    with db.connect() as conn:
        hash_slot(conn)
        row = conn.execute(f"SELECT * FROM {credentials} WHERE login = ?", (login,)).fetchone()
        valid = verify_password(row["password_hash"] if row else DUMMY, password)
        if not valid or not row:
            raise AuthDenied("Invalid credentials or session")
        profile = conn.execute(f"SELECT role FROM {profiles} WHERE user_id = ? FOR UPDATE", (row["user_id"],)).fetchone()
        current = conn.execute(f"SELECT version FROM {credentials} WHERE user_id = ?", (row["user_id"],)).fetchone()
        if not profile or profile["role"] in DISABLED_ROLES or not current or current["version"] != row["version"]:
            raise AuthDenied("Invalid credentials or session")
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        conn.execute(f"DELETE FROM {sessions} WHERE expires_at <= ?", (now,))
        conn.execute(f"""DELETE FROM {sessions} WHERE digest IN (
            SELECT digest FROM {sessions} WHERE user_id = ? ORDER BY issued_at DESC, digest OFFSET 9
        )""", (row["user_id"],))
        conn.execute(f"INSERT INTO {sessions} VALUES (?, ?, ?, ?, ?)",
                     (token_digest(token), row["user_id"], row["version"], now + SESSION_SECONDS, now))
        return token


def user(db: Database, token: str | None) -> dict | None:
    digest = token_digest(token)
    if not digest:
        return None
    with db.connect() as conn:
        row = conn.execute(f"""SELECT p.* FROM {db.table("local_auth_sessions")} s
            JOIN {db.table("local_auth_credentials")} c
                ON s.user_id = c.user_id AND s.credential_version = c.version
            JOIN {db.table("user_profiles")} p ON p.user_id = s.user_id
            WHERE s.digest = ? AND s.expires_at > ?""", (digest, int(time.time()))).fetchone()
    return dict(row) if row and row["role"] not in DISABLED_ROLES else None


def sign_out(db: Database, token: str | None) -> None:
    digest = token_digest(token)
    if digest:
        with db.connect() as conn:
            conn.execute(f"DELETE FROM {db.table('local_auth_sessions')} WHERE digest = ?", (digest,))


def admin_digest(token: str | None, key: str) -> str | None:
    if key and token_digest(token):
        return hmac.new(key.encode(), token.encode(), hashlib.sha256).hexdigest()
    return None


def issue_admin(db: Database, key: str, duration: int) -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    table = db.table("local_admin_sessions")
    with db.connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(130611, 4)")
        conn.execute(f"DELETE FROM {table} WHERE expires_at <= ?", (now,))
        conn.execute(f"""DELETE FROM {table} WHERE digest IN (
            SELECT digest FROM {table} ORDER BY expires_at DESC, digest OFFSET 9
        )""")
        conn.execute(f"INSERT INTO {table} VALUES (?, ?)", (admin_digest(token, key), now + duration))
    return token


def admin_session(db: Database, token: str | None, key: str, *, revoke: bool = False) -> bool:
    digest = admin_digest(token, key)
    if not digest:
        return False
    table = db.table("local_admin_sessions")
    with db.connect() as conn:
        if revoke:
            conn.execute(f"DELETE FROM {table} WHERE digest = ?", (digest,))
            return False
        return conn.execute(f"SELECT 1 FROM {table} WHERE digest = ? AND expires_at > ?",
                            (digest, int(time.time()))).fetchone() is not None
