from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import logging
import math
import os
import random
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

try:
    from starlette.middleware.gzip import GZipMiddleware
except ModuleNotFoundError:
    GZipMiddleware = None

from app.db import Database, PLATFORM_BACKUP_TABLE_NAMES, TranslationLaunchConflict
from app import native_auth, owner_auth
from app.translation_quality import InvalidTranslation, output_problem, NEW_MODELS, STANDARD_PRICES, build_prompt_payload, guidance_snapshot, model_pricing, request_limits, token_cost
from app.content_import import payload_from_uploads
from app.acquisition import ExecutionStrategy, FixtureNovelAdapter, RateLimitPolicy
from app.recovery import parse_uploads, recovery_request, recovery_diagnostic, reference_diagnostic


VERSION = "11.6.2"
DESKTOP_API_VERSION = "11.6.2"
ROOT = Path(__file__).resolve().parents[1]
FRONTEND_BUILD_ID = (ROOT / "config/frontend_build_id").read_text(encoding="ascii").strip()
BUILD_MARKER = os.getenv("IAGT_BUILD_MARKER") or FRONTEND_BUILD_ID
ADMIN_PASSWORD_SECRET_FILE = "/run/secrets/admin_password"
ADMIN_SESSION_SECRET_FILE = "/run/secrets/admin_session_secret"
OWNER_OPENAI_KEY_FILE = "/run/secrets/iagt_openai_api_key"
SESSION_COOKIE = "gt_admin_session"
SESSION_TTL_SECONDS = 60 * 60 * 12
LOGGER = logging.getLogger(__name__)
DISABLED_ACCOUNT_ROLES = {"disabled", "expired", "removed", "revoked"}

if isinstance(StaticFiles, type):
    class VersionedStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope: dict[str, Any]) -> Response:
            response = await super().get_response(path, scope)
            normalized = path.replace("\\", "/")
            if normalized.startswith("vendor/"):
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
            else:
                response.headers.setdefault("Cache-Control", "public, max-age=300, stale-while-revalidate=86400")
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            return response
else:
    VersionedStaticFiles = StaticFiles


app = FastAPI(title="GodTranslator", version=VERSION)
if GZipMiddleware is not None:
    app.add_middleware(GZipMiddleware, minimum_size=1024)
app.mount("/static", VersionedStaticFiles(directory=ROOT / "static"), name="static")
database = Database()
BACKUP_BATCH_SIZE = max(10, min(1000, int(os.getenv("PLATFORM_BACKUP_BATCH_SIZE") or "100")))
BACKUP_WORKERS: dict[str, threading.Thread] = {}


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def audit_event(event_type: str, **kwargs: Any) -> None:
    try:
        database.record_audit_event(event_type, **kwargs)
    except Exception as exc:
        LOGGER.warning("audit event skipped event_type=%s error_type=%s", event_type, exc.__class__.__name__)


class TranslationRunner:
    def __init__(self, store: Database) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._worker_condition = threading.Condition()
        self._active_workers = 0
        self._circuit_until = 0.0

    def start_existing(self) -> None:
        for job_id in self.store.runnable_translation_job_ids():
            self.start(job_id)

    def active(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._threads

    def start(self, job_id: str, mock: bool = False, *, owner_approved: bool = False) -> bool:
        if native_auth.mode() == "owner":
            if not owner_approved or mock:
                return False
        elif not mock and (os.getenv("TRANSLATION_AUTOSTART") or "true").lower() in {"0", "false", "no"}:
            return False
        with self._lock:
            if job_id in self._threads:
                return False
            thread = threading.Thread(target=self._run_thread, args=(job_id, mock), name=f"gt-translation-{job_id[:8]}", daemon=True)
            self._threads[job_id] = thread
            try:
                thread.start()
            except Exception:
                self._threads.pop(job_id)
                raise
            return True

    def _run_thread(self, job_id: str, mock: bool) -> None:
        try:
            asyncio.run(self._run_job(job_id, mock))
        finally:
            with self._lock:
                current = threading.current_thread()
                if self._threads.get(job_id) is current:
                    self._threads.pop(job_id, None)

    async def _run_job(self, job_id: str, mock: bool) -> None:
        job = self.store.translation_job(job_id) or {}
        concurrency = translation_concurrency(job.get("settings") or {})
        workers = [asyncio.create_task(self._worker(job_id, mock)) for _ in range(concurrency)]
        await asyncio.gather(*workers)
        await asyncio.to_thread(self.store.refresh_translation_job, job_id)

    async def _worker(self, job_id: str, mock: bool) -> None:
        worker_id = f"{threading.get_ident()}-{uuid.uuid4().hex[:8]}"
        while True:
            await self._respect_circuit_breaker()
            await asyncio.to_thread(self._acquire_global_slot)
            retry_pause = 0.0
            try:
                claim = await asyncio.to_thread(self.store.claim_translation_item, job_id, worker_id, translation_lease_seconds())
                if claim.get("status") == "race_lost":
                    continue
                if claim.get("status") != "claimed":
                    return
                item_id = int(claim["item_id"])
                metrics = dict(claim.get("metrics") or {})
                if claim.get("skip_error"):
                    await asyncio.to_thread(
                        self.store.finish_translation_item,
                        job_id,
                        item_id,
                        worker_id,
                        None,
                        None,
                        str(claim["skip_error"]),
                        metrics,
                    )
                    continue
                stop = asyncio.Event()
                heartbeat = asyncio.create_task(self._heartbeat(job_id, item_id, worker_id, stop))
                try:
                    provider_started = time.perf_counter()
                    if mock:
                        result = await fake_translator_async(claim["original_text"], claim.get("reference_text"), claim["settings"])
                    else:
                        async def begin_provider_attempt() -> None:
                            started = await asyncio.to_thread(
                                self.store.mark_translation_provider_started, job_id, item_id, worker_id,
                            )
                            if not started:
                                raise RuntimeError("Claim stopped before provider submission.")

                        result = await openai_translator_async(
                            claim["original_text"], claim.get("reference_text"), claim["settings"],
                            before_submit=begin_provider_attempt,
                        )
                    metrics.setdefault("provider_wait_seconds", time.perf_counter() - provider_started)
                    await asyncio.to_thread(
                        self.store.finish_translation_item,
                        job_id,
                        item_id,
                        worker_id,
                        result,
                        None,
                        None,
                        metrics,
                    )
                except InvalidTranslation as exc:
                    metrics["provider_finished_at"] = utc_now()
                    metrics["provider_wait_seconds"] = time.perf_counter() - provider_started
                    await asyncio.to_thread(self.store.finish_translation_item, job_id, item_id, worker_id,
                                            exc.usage, metrics=metrics)
                except Exception as exc:
                    metrics.setdefault("provider_wait_seconds", time.perf_counter() - provider_started)
                    # A direct 4xx rejection is distinguishable from a transport
                    # timeout, server failure, or an invalid result after submission.
                    status = getattr(exc, "status_code", None)
                    if not mock and status in {400, 401, 403, 404, 422, 429}:
                        metrics["provider_finished_at"] = utc_now()
                    if status == 429:
                        retry_pause = provider_backoff_seconds(exc)
                        metrics["retry_delay_seconds"] = retry_pause
                        self._open_circuit(retry_pause)
                    await asyncio.to_thread(
                        self.store.finish_translation_item,
                        job_id,
                        item_id,
                        worker_id,
                        None,
                        compact_exception(exc),
                        None,
                        metrics,
                    )
                finally:
                    stop.set()
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
            finally:
                self._release_global_slot()
            if retry_pause:
                await self._respect_circuit_breaker()

    async def _heartbeat(self, job_id: str, item_id: int, worker_id: str, stop: asyncio.Event) -> None:
        interval = max(10, min(60, translation_lease_seconds() // 4))
        while not stop.is_set():
            await asyncio.sleep(interval)
            if stop.is_set():
                return
            ok = await asyncio.to_thread(self.store.heartbeat_translation_item, job_id, item_id, worker_id, translation_lease_seconds())
            if not ok:
                return

    async def _respect_circuit_breaker(self) -> None:
        remaining = self._circuit_until - time.time()
        if remaining > 0:
            await asyncio.sleep(min(remaining, 120))

    def _open_circuit(self, seconds: float) -> None:
        with self._lock:
            self._circuit_until = max(self._circuit_until, time.time() + min(300, max(1, seconds)))

    def _acquire_global_slot(self) -> None:
        with self._worker_condition:
            while self._active_workers >= translation_global_concurrency_limit():
                self._worker_condition.wait(timeout=1.0)
            self._active_workers += 1

    def _release_global_slot(self) -> None:
        with self._worker_condition:
            self._active_workers = max(0, self._active_workers - 1)
            self._worker_condition.notify_all()


translation_runner = TranslationRunner(database)


@dataclass(frozen=True)
class RequestUser:
    user_id: str
    email: str | None
    role: str
    display_name: str | None = None
    avatar_url: str | None = None


@app.on_event("startup")
def startup() -> None:
    mode = native_auth.mode()
    native = mode == "native"
    if mode == "owner":
        if (not owner_auth.LISTENER_ACTIVE or not native_auth.enabled()
                or os.getenv("TRANSLATION_AUTOSTART") != "false"):
            raise RuntimeError("Owner mode requires the peer-checked listener and disabled translation autostart")
        owner = owner_auth.configuration()
        if database.config.backend != "postgres" or not owner_auth.existing_profile(database, owner):
            raise RuntimeError("The approved owner UUID is absent or disabled in this PostgreSQL schema")
        app.state.private_owner = owner
        # Owner cutover starts from the qualified existing library. No content
        # backfill, interrupted-job rewrite or automatic execution on this path.
        owner_auth.initialize(database, owner)
        return
    if native:
        native_auth.origin()
        if database.config.backend != "postgres":
            raise RuntimeError("Native authentication requires PostgreSQL")
    database.initialize()
    if native:
        native_auth.initialize(database)
    database.mark_interrupted_jobs()
    translation_runner.start_existing()


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    page = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    if native_auth.mode() == "owner":
        page = page.replace("<body>", '<body data-private-owner="true">', 1)
    return HTMLResponse(
        page,
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/auth/callback", response_class=HTMLResponse)
def auth_callback() -> HTMLResponse:
    return index()


@app.get("/healthz")
def healthz() -> dict[str, object]:
    return health()


@app.get("/manifest.webmanifest")
def web_manifest() -> Response:
    return Response(
        (ROOT / "config" / "manifest.webmanifest").read_bytes(),
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sw.js")
def service_worker() -> Response:
    if native_auth.mode() == "owner":
        # Replace older app-shell workers. New private data always requires live authentication.
        script = """
        self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
        self.addEventListener('activate', event => event.waitUntil((async () => {
          for (const key of await caches.keys()) {
            if (key.startsWith('iagt-app-shell-')) await caches.delete(key);
          }
          await self.clients.claim();
        })()));
        """
        return Response(script, media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})
    return Response(
        (ROOT / "static" / "sw.js").read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, must-revalidate", "Service-Worker-Allowed": "/"},
    )


async def platform_cache_headers(request: Request, call_next: Any) -> Response:
    path = request.url.path
    private = native_auth.mode() == "owner"
    if private:
        owner = getattr(request.app.state, "private_owner", None)
        if not owner or not owner_auth.admissible(request, owner):
            return JSONResponse({"detail": "private_owner_required"}, status_code=403,
                                headers={"Cache-Control": "private, no-store"})
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not owner_auth.valid_write(request, owner):
            return JSONResponse({"detail": "origin_not_allowed"}, status_code=403,
                                headers={"Cache-Control": "private, no-store"})
        request.state.owner_profile = await run_in_threadpool(owner_auth.existing_profile, database, owner)
        if not request.state.owner_profile:
            return JSONResponse({"detail": "private_owner_required"}, status_code=403,
                                headers={"Cache-Control": "private, no-store"})
    if (request.method not in {"GET", "HEAD", "OPTIONS"} and path.startswith("/api/")
            and native_auth.mode() == "native"
            and (path in {"/api/auth/login", "/api/auth/logout", "/api/admin/login", "/api/admin/logout"}
                 or request.cookies.get(native_auth.cookie_name()) or request.cookies.get(SESSION_COOKIE))
            and request.headers.get("origin") != native_auth.origin()):
        return JSONResponse({"detail": "origin_not_allowed"}, status_code=403,
                            headers={"Cache-Control": "no-store"})
    response = await call_next(request)
    if private:
        response.headers["Cache-Control"] = "private, no-store"
    if path == "/healthz" or path.startswith("/api/") or path.startswith("/auth/"):
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


if hasattr(app, "middleware"):
    app.middleware("http")(platform_cache_headers)


@app.get("/api/health")
def health() -> dict[str, object]:
    try:
        reachable = database.ping()
    except Exception as exc:
        return {
            "ok": False,
            "version": VERSION,
            "build_marker": BUILD_MARKER,
            "frontend_build_id": FRONTEND_BUILD_ID,
            "deployment_id": os.getenv("IAGT_DEPLOYMENT_ID"),
            "deployment_source_commit": os.getenv("RENDER_GIT_COMMIT"),
            "database": "unreachable",
            "schema": database.config.schema,
            "error": exc.__class__.__name__,
        }
    return {
        "ok": True,
        "version": VERSION,
        "build_marker": BUILD_MARKER,
        "frontend_build_id": FRONTEND_BUILD_ID,
        "deployment_id": os.getenv("IAGT_DEPLOYMENT_ID"),
        "deployment_source_commit": os.getenv("RENDER_GIT_COMMIT"),
        "database": "reachable" if reachable else "unreachable",
        "schema": database.config.schema,
    }


@app.get("/api/desktop/health")
def desktop_health() -> dict[str, object]:
    base = health()
    return {
        **base,
        "desktop_api": DESKTOP_API_VERSION,
        "auth": {
            "mode": "admin_session_or_supabase_bearer",
            "passwords_accepted_by_desktop_api": False,
            "recommended_storage": "desktop_device_authorization_token",
            "current_desktop_client_storage": "memory_only_manual_bearer_token",
        },
        "sync_states": [
            "Connected",
            "Disconnected",
            "Uploading",
            "Downloading",
            "Pending",
            "Conflicts",
            "Queued",
        ],
        "supports": [
            "connection_test",
            "desktop_auth_check",
            "pack_preview",
            "pack_execute",
            "sync_status",
            "import_history",
            "recovery_request",
            "version_compatibility",
            "desktop_device_auth_design",
        ],
    }


@app.post("/api/admin/login")
def admin_login(request: Request, response: Response, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
    if native_auth.mode() == "owner":
        raise HTTPException(404, detail="account_sign_in_unavailable")
    expected = runtime_secret("ADMIN_PASSWORD", ADMIN_PASSWORD_SECRET_FILE)
    if not expected:
        raise HTTPException(status_code=503, detail="admin_password_not_configured")
    local = native_auth.mode() == "native"
    if local:
        try:
            native_auth.throttle(database, "admin-password", request.client.host if request.client else "unknown")
        except native_auth.AuthLimited as error:
            raise HTTPException(429, detail="authentication_temporarily_limited", headers={"Retry-After": "60"}) from error
    password = str(payload.get("password") or "")
    if not hmac.compare_digest(password.encode("utf-8", "surrogatepass"), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid_admin_password")
    token = native_auth.issue_admin(database, admin_session_secret(), SESSION_TTL_SECONDS) if local else sign_session(int(time.time()))
    if token is None:
        raise HTTPException(status_code=503, detail="admin_password_not_configured")
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=native_auth.origin().startswith("https://") if local else request.url.scheme == "https",
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
    )
    audit_event("admin_login", actor_role="admin", target_type="admin_session", summary="Admin session created")
    return {"ok": True, "admin": True}


@app.post("/api/admin/logout")
def admin_logout(request: Request, response: Response) -> dict[str, object]:
    if native_auth.mode() == "owner":
        raise HTTPException(404, detail="account_sign_in_unavailable")
    if native_auth.mode() == "native":
        native_auth.admin_session(database, request.cookies.get(SESSION_COOKIE), admin_session_secret(), revoke=True)
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/admin/session")
def admin_session(request: Request) -> dict[str, object]:
    account = account_user(request)
    emergency_admin = valid_admin_cookie(request)
    effective_role = "admin" if emergency_admin else (account.role if account else "guest")
    return {
        "ok": True,
        "admin": is_admin_request(request),
        "role": effective_role,
        "account_role": account.role if account else "guest",
        "emergency_admin": emergency_admin,
    }


@app.get("/api/auth/config")
def auth_config() -> dict[str, object]:
    if native_auth.mode() == "owner":
        return {"ok": True, "mode": "owner", "configured": True, "providers": {"email": False, "google": False}}
    if native_auth.mode() == "native":
        return {"ok": True, "mode": "native", "configured": native_auth.enabled(),
                "providers": {"email": native_auth.enabled(), "google": False}}
    url = os.getenv("SUPABASE_URL") or ""
    key = os.getenv("SUPABASE_PUBLISHABLE_KEY") or os.getenv("SUPABASE_ANON_KEY") or ""
    enabled = (os.getenv("AUTH_ENABLED") or "true").lower() not in {"0", "false", "no"}
    configured = bool(enabled and url and key)
    return {
        "ok": True,
        "mode": "supabase",
        "configured": configured,
        "supabase_url": url if configured else "",
        "supabase_publishable_key": key if configured else "",
        "redirect_url": os.getenv("SUPABASE_AUTH_REDIRECT_URL") or "/auth/callback",
        "providers": {"email": configured, "google": configured},
    }


@app.post("/api/auth/login")
async def native_login(request: Request, response: Response) -> dict[str, bool]:
    if native_auth.mode() != "native" or not native_auth.enabled():
        raise HTTPException(404, detail="account_sign_in_unavailable")
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) + len(body) > 4096:
            raise HTTPException(413, detail="credentials_too_large")
        body.extend(chunk)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, detail="invalid_credentials") from None
    if (not isinstance(payload, dict) or set(payload) != {"login", "password"}
            or not all(isinstance(payload[key], str) for key in payload)):
        raise HTTPException(400, detail="invalid_credentials")
    try:
        token = await run_in_threadpool(native_auth.sign_in, database, payload["login"], payload["password"],
                                        request.client.host if request.client else "unknown")
    except native_auth.AuthLimited:
        raise HTTPException(429, detail="authentication_temporarily_limited", headers={"Retry-After": "60"}) from None
    except native_auth.AuthDenied:
        raise HTTPException(401, detail="invalid_credentials") from None
    except Exception:
        LOGGER.error("Local account sign-in unavailable")
        raise HTTPException(503, detail="account_sign_in_unavailable") from None
    response.set_cookie(native_auth.cookie_name(), token, httponly=True, samesite="strict",
                        secure=native_auth.origin().startswith("https://"), max_age=native_auth.SESSION_SECONDS)
    return {"ok": True}


@app.put("/api/owner/admin")
def owner_admin_mode(request: Request, response: Response, payload: dict[str, Any] = Body(...)) -> dict[str, bool]:
    if native_auth.mode() != "owner":
        raise HTTPException(404, detail="owner_mode_unavailable")
    user = require_user(request)
    if set(payload) != {"active"} or type(payload["active"]) is not bool:
        raise HTTPException(400, detail="invalid_admin_mode")
    active = payload["active"]
    token = owner_auth.set_admin(database, request.app.state.private_owner, request.cookies.get(owner_auth.COOKIE), active)
    if token:
        response.set_cookie(owner_auth.COOKIE, token, httponly=True, secure=True, samesite="strict",
                            max_age=owner_auth.ADMIN_SECONDS)
    else:
        response.delete_cookie(owner_auth.COOKIE, httponly=True, secure=True, samesite="strict")
    audit_event("owner_admin_enabled" if active else "owner_admin_disabled", actor_role="owner",
                target_type="admin_session", target_id=user.user_id, summary="Owner changed administrator mode")
    return {"ok": True, "admin": active}


@app.post("/api/auth/logout")
def native_logout(request: Request, response: Response) -> dict[str, bool]:
    if native_auth.mode() != "native":
        raise HTTPException(404, detail="account_sign_in_unavailable")
    name = native_auth.cookie_name()
    native_auth.sign_out(database, request.cookies.get(name))
    response.delete_cookie(name, secure=native_auth.origin().startswith("https://"), httponly=True, samesite="strict")
    return {"ok": True}


@app.get("/api/account/me")
def account_me(request: Request) -> dict[str, object]:
    user = account_user(request)
    if not user:
        return {"ok": True, "authenticated": False, "role": "guest", "auth": auth_config()}
    if native_auth.mode() in {"native", "owner"}:
        profile = database.user_profile(user.user_id) or {}
    else:
        profile = database.ensure_user_profile(user.user_id, user.email, user.role, user.display_name, user.avatar_url)
    display = sanitize_profile(profile)
    if native_auth.mode() == "owner":
        display.update(role=user.role, email=None, avatar_url=None)
    return {
        "ok": True,
        "authenticated": True,
        "user": display,
        "preferences": database.user_preferences(user.user_id),
    }


@app.put("/api/account/preferences")
def save_account_preferences(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="account_required")
    preferences = payload.get("preferences") if isinstance(payload.get("preferences"), dict) else payload
    saved = database.save_user_preferences(user.user_id, preferences)
    return {"ok": True, "preferences": saved}


@app.get("/api/account/home")
def account_home(request: Request) -> dict[str, object]:
    user = require_user(request)
    return {
        "ok": True,
        "continue_reading": visible_reading_progress(request, user, database.reading_progress(user.user_id)),
        "history": database.reading_history(user.user_id, limit=10),
        "bookmarks": database.bookmarks(user.user_id),
        "favorites": database.favorites(user.user_id),
    }


def visible_reading_progress(
    request: Request, user: RequestUser, progress: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if progress and progress["source"] == "reference" and not can_access_reference_progress(request, user):
        return {key: value for key, value in progress.items() if key != "locator"}
    return progress


def can_access_reference_progress(request: Request, user: RequestUser) -> bool:
    return user.role in {"translator", "admin"} or valid_admin_cookie(request)


@app.get("/api/account/progress")
def account_reading_progress(request: Request, novel_id: str = Query(..., min_length=1)) -> dict[str, object]:
    user = require_user(request)
    progress = visible_reading_progress(request, user, database.reading_progress(user.user_id, novel_id))
    return {"ok": True, "account_id": user.user_id, "progress": progress}


@app.put("/api/account/progress")
def save_reading_progress(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
    user = require_user(request)
    if "expected_account_id" in payload and payload["expected_account_id"] != user.user_id:
        raise HTTPException(status_code=409, detail="reading_progress_account_changed")
    source = str(payload.get("source") or "ai")
    if source == "reference" and not can_access_reference_progress(request, user):
        raise HTTPException(status_code=401, detail="translator_required")
    progress = database.save_reading_progress(
        user.user_id,
        str(payload.get("novel_id") or ""),
        int(payload.get("chapter_number") or 0),
        source,
        float(payload.get("scroll_percent") or 0),
        payload.get("locator"),
    )
    return {"ok": True, "progress": progress}


@app.get("/api/account/history")
def account_history(request: Request) -> dict[str, object]:
    user = require_user(request)
    return {"ok": True, "history": database.reading_history(user.user_id, limit=100)}


@app.delete("/api/account/history")
def clear_account_history(request: Request) -> dict[str, object]:
    user = require_user(request)
    database.clear_reading_history(user.user_id)
    return {"ok": True}


@app.get("/api/account/bookmarks")
def account_bookmarks(request: Request) -> dict[str, object]:
    user = require_user(request)
    return {"ok": True, "bookmarks": database.bookmarks(user.user_id)}


@app.put("/api/account/bookmarks")
def save_account_bookmark(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
    user = require_user(request)
    bookmark = database.save_bookmark(
        user.user_id,
        str(payload.get("novel_id") or ""),
        int(payload.get("chapter_number") or 0),
        str(payload.get("note") or ""),
    )
    return {"ok": True, "bookmark": bookmark}


@app.delete("/api/account/bookmarks/{novel_id}/{chapter_number}")
def delete_account_bookmark(novel_id: str, chapter_number: int, request: Request) -> dict[str, object]:
    user = require_user(request)
    database.delete_bookmark(user.user_id, novel_id, chapter_number)
    return {"ok": True}


@app.get("/api/account/favorites")
def account_favorites(request: Request) -> dict[str, object]:
    user = require_user(request)
    return {"ok": True, "favorites": database.favorites(user.user_id)}


@app.put("/api/account/favorites/{novel_id}")
def set_account_favorite(novel_id: str, request: Request, payload: dict[str, Any] = Body(default={})) -> dict[str, object]:
    user = require_user(request)
    return {"ok": True, "favorite": database.set_favorite(user.user_id, novel_id, bool(payload.get("favorite", True)))}


def require_admin(request: Request) -> None:
    if not is_admin_request(request):
        raise HTTPException(status_code=401, detail="admin_required")


def require_translator(request: Request) -> None:
    user = current_user(request)
    if not user or user.role not in {"translator", "admin"}:
        raise HTTPException(status_code=401, detail="translator_required")


def require_user(request: Request) -> RequestUser:
    user = account_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="account_required")
    return user


def is_admin_request(request: Request) -> bool:
    if valid_admin_cookie(request):
        return True
    user = account_user(request)
    return bool(user and user.role == "admin")


def sign_session(timestamp: int) -> str | None:
    signature = session_signature(timestamp)
    return f"{timestamp}.{signature}" if signature is not None else None


def session_signature(timestamp: int) -> str | None:
    secret = admin_session_secret()
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), str(timestamp).encode("utf-8"), hashlib.sha256).hexdigest()


def admin_session_secret() -> str:
    return (
        runtime_secret("ADMIN_SESSION_SECRET", ADMIN_SESSION_SECRET_FILE)
        or runtime_secret("ADMIN_PASSWORD", ADMIN_PASSWORD_SECRET_FILE)
    )


def runtime_secret(env_name: str, file_path: str) -> str:
    value = os.getenv(env_name)
    if value:
        return value
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            return handle.read().rstrip("\r\n")
    except OSError:
        return ""


def current_user(request: Request) -> RequestUser | None:
    if native_auth.mode() == "owner":
        return account_user(request)
    if valid_admin_cookie(request):
        return RequestUser(user_id="admin-password", email=None, role="admin", display_name="Admin")
    return account_user(request)


def account_user(request: Request) -> RequestUser | None:
    if native_auth.mode() == "owner":
        profile = getattr(request.state, "owner_profile", None)
        if not profile:
            return None
        return RequestUser(user_id=profile["user_id"], email=None, role="admin" if valid_admin_cookie(request) else "user",
                           display_name=profile.get("display_name"), avatar_url=None)
    if native_auth.mode() == "native":
        if not native_auth.enabled():
            return None
        if not hasattr(request.state, "native_account"):
            profile = native_auth.user(database, request.cookies.get(native_auth.cookie_name()))
            request.state.native_account = RequestUser(
                user_id=profile["user_id"], email=profile.get("email"), role=profile["role"],
                display_name=profile.get("display_name"), avatar_url=profile.get("avatar_url"),
            ) if profile else None
        return request.state.native_account
    token = bearer_token(request)
    if token:
        supabase_user = validate_supabase_token(token)
        if supabase_user:
            email = supabase_user.get("email")
            role = role_for_email(email)
            profile = database.ensure_user_profile(
                str(supabase_user["id"]),
                email,
                role,
                supabase_user.get("user_metadata", {}).get("name") or supabase_user.get("user_metadata", {}).get("full_name"),
                supabase_user.get("user_metadata", {}).get("avatar_url"),
            )
            if profile_role_disabled(profile):
                return None
            return RequestUser(
                user_id=str(profile["user_id"]),
                email=profile.get("email"),
                role=role_for_profile(profile, email),
                display_name=profile.get("display_name"),
                avatar_url=profile.get("avatar_url"),
            )
    return None


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    if not header.lower().startswith("bearer "):
        return None
    return header.split(" ", 1)[1].strip() or None


def validate_supabase_token(token: str) -> dict[str, Any] | None:
    test_user = validate_test_auth_token(token)
    if test_user is not None:
        return test_user
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = os.getenv("SUPABASE_PUBLISHABLE_KEY") or os.getenv("SUPABASE_ANON_KEY") or ""
    if not url or not key:
        return None
    request = urllib.request.Request(
        f"{url}/auth/v1/user",
        headers={"apikey": key, "Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError):
        return None


def validate_test_auth_token(token: str) -> dict[str, Any] | None:
    if not test_auth_enabled():
        return None
    secret = os.getenv("GT_TEST_AUTH_SECRET") or ""
    if len(secret) < 16:
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "gtqa1":
        return None
    signed = parts[1].encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(parts[2], expected):
        return None
    try:
        payload = json.loads(base64_url_decode(parts[1]).decode("utf-8"))
    except Exception:
        return None
    expires_at = int(payload.get("exp") or 0)
    if not expires_at or expires_at < int(time.time()):
        return None
    user_id = str(payload.get("sub") or "")
    if not user_id:
        return None
    allowed = {item.strip() for item in (os.getenv("GT_TEST_AUTH_ALLOWED_USER_IDS") or "").split(",") if item.strip()}
    if allowed and user_id not in allowed:
        return None
    email = str(payload.get("email") or "")
    return {
        "id": user_id,
        "email": email or None,
        "user_metadata": {
            "name": payload.get("name") or email,
            "full_name": payload.get("name") or email,
            "avatar_url": None,
        },
    }


def test_auth_enabled() -> bool:
    enabled = (os.getenv("GT_TEST_AUTH_ENABLED") or "").lower() in {"1", "true", "yes"}
    if not enabled:
        return False
    app_env = (os.getenv("APP_ENV") or os.getenv("ENV") or "").lower()
    if app_env in {"prod", "production"}:
        return False
    return True


def base64_url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + padding).encode("utf-8"))


def valid_admin_cookie(request: Request) -> bool:
    if native_auth.mode() == "owner":
        if not getattr(request.state, "owner_profile", None):
            return False
        if not hasattr(request.state, "owner_admin"):
            request.state.owner_admin = owner_auth.elevated(database, request.app.state.private_owner,
                                                           request.cookies.get(owner_auth.COOKIE))
        return request.state.owner_admin
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return False
    if native_auth.mode() == "native":
        if not hasattr(request.state, "native_admin"):
            request.state.native_admin = native_auth.admin_session(database, token, admin_session_secret())
        return request.state.native_admin
    try:
        timestamp_text, signature = token.split(".", 1)
        timestamp = int(timestamp_text)
    except Exception:
        return False
    if time.time() - timestamp > SESSION_TTL_SECONDS:
        return False
    expected = session_signature(timestamp)
    return expected is not None and signature.isascii() and hmac.compare_digest(signature, expected)


def role_for_email(email: str | None) -> str:
    admin_emails = {item.strip().lower() for item in (os.getenv("ADMIN_EMAILS") or "").split(",") if item.strip()}
    if email and email.lower() in admin_emails:
        return "admin"
    return "user"


def role_for_profile(profile: dict[str, Any], email: str | None) -> str:
    if role_for_email(email) == "admin":
        return "admin"
    role = str(profile.get("role") or "user").lower()
    return role if role in {"user", "translator", "admin"} else "user"


def profile_role_disabled(profile: dict[str, Any]) -> bool:
    return str(profile.get("role") or "").lower() in DISABLED_ACCOUNT_ROLES


def sanitize_profile(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": profile.get("user_id"),
        "email": profile.get("email"),
        "display_name": profile.get("display_name"),
        "avatar_url": profile.get("avatar_url"),
        "preferred_language": profile.get("preferred_language"),
        "role": profile.get("role") or "user",
        "created_at": profile.get("created_at"),
        "updated_at": profile.get("updated_at"),
    }


def can_view_reference(request: Request) -> bool:
    user = current_user(request)
    return bool(user and user.role in {"translator", "admin"})


def scrub_reference_metadata(novel: dict[str, Any], request: Request) -> dict[str, Any]:
    if can_view_reference(request):
        return novel
    scrubbed = dict(novel)
    for key in ("reference_count", "reference_source_url", "reference_target_start", "reference_target_end"):
        scrubbed.pop(key, None)
    metadata = scrubbed.get("metadata")
    if isinstance(metadata, dict):
        metadata = dict(metadata)
        metadata.pop("reference_target_start", None)
        metadata.pop("reference_target_end", None)
        scrubbed["metadata"] = metadata
    return scrubbed


@app.get("/api/novels")
def list_novels(request: Request) -> dict[str, object]:
    return {"ok": True, "novels": [scrub_reference_metadata(novel, request) for novel in database.novels()]}


@app.post("/api/novels")
def create_novel(payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    novel_id = slugify(payload.get("id") or payload.get("title") or "")
    if not novel_id:
        raise HTTPException(status_code=400, detail="novel_id_required")
    return {"ok": True, "novel": database.save_novel_metadata(novel_id, payload)}


@app.patch("/api/novels/{novel_id}")
def update_novel(novel_id: str, payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    current = database.novel(novel_id)
    if current is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    merged = {**current, **payload}
    return {"ok": True, "novel": database.save_novel_metadata(novel_id, merged)}


@app.post("/api/admin/content/import/preview")
def preview_content_import(payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    return database.content_import_preview(payload)


@app.post("/api/admin/content/import/execute")
def execute_content_import(payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    result = database.apply_content_import_payload(payload)
    audit_event(
        "import_execute",
        actor_role="admin",
        target_type="content_import",
        target_id=str(result.get("job_id") or payload.get("novel_id") or ""),
        summary="Content import executed",
        metadata={"result": result.get("summary") or {}, "overwrite": bool((payload.get("options") or {}).get("overwrite_existing"))},
    )
    return result


@app.post("/api/admin/content/import/preview-pack")
async def preview_content_pack(
    files: list[UploadFile] = File(...),
    novel_id: str | None = Query(None),
    novel_title: str | None = Query(None),
    author: str | None = Query(None),
    source_url: str | None = Query(None),
    content_type: str | None = Query(None),
    edition_type: str | None = Query(None),
    _: None = Depends(require_admin),
) -> dict[str, object]:
    payloads: list[tuple[str, bytes]] = []
    for upload in files:
        payloads.append((upload.filename or "upload.zip", await upload.read()))
    payload = payload_from_uploads(
        payloads,
        {
            "novel_id": novel_id or "",
            "novel": {
                "title": novel_title or "",
                "author": author or "",
                "source_url": source_url or "",
            },
            "content_type": content_type or "",
            "edition_type": edition_type or ("AI" if str(content_type or "").lower() == "ai" else "Imported"),
        },
    )
    preview = database.content_import_preview(payload)
    return {**preview, "pack_warnings": payload.get("warnings", [])}


@app.post("/api/admin/content/import/execute-pack")
async def execute_content_pack(
    files: list[UploadFile] = File(...),
    novel_id: str | None = Query(None),
    novel_title: str | None = Query(None),
    author: str | None = Query(None),
    source_url: str | None = Query(None),
    content_type: str | None = Query(None),
    edition_type: str | None = Query(None),
    overwrite_existing: bool = Query(False),
    dry_run: bool = Query(False),
    _: None = Depends(require_admin),
) -> dict[str, object]:
    payloads: list[tuple[str, bytes]] = []
    for upload in files:
        payloads.append((upload.filename or "upload.zip", await upload.read()))
    payload = payload_from_uploads(
        payloads,
        {
            "novel_id": novel_id or "",
            "novel": {
                "title": novel_title or "",
                "author": author or "",
                "source_url": source_url or "",
            },
            "content_type": content_type or "",
            "edition_type": edition_type or ("AI" if str(content_type or "").lower() == "ai" else "Imported"),
            "options": {
                "overwrite_existing": overwrite_existing,
                "skip_existing": not overwrite_existing,
                "add_missing": not overwrite_existing,
                "dry_run": dry_run,
                "merge_metadata": True,
                "import_titles": True,
            },
        },
    )
    result = database.apply_content_import_payload(payload)
    audit_event(
        "import_execute",
        actor_role="admin",
        target_type="desktop_pack" if source_url else "content_pack",
        target_id=str(result.get("job_id") or novel_id or ""),
        summary="Content pack import executed",
        metadata={"result": result.get("summary") or {}, "overwrite": overwrite_existing, "dry_run": dry_run},
    )
    return {**result, "pack_warnings": payload.get("warnings", [])}


@app.get("/api/desktop/auth/check")
def desktop_auth_check(request: Request, _: None = Depends(require_admin)) -> dict[str, object]:
    user = current_user(request)
    return {
        "ok": True,
        "authenticated": True,
        "role": user.role if user else "admin",
        "version": VERSION,
        "desktop_api": DESKTOP_API_VERSION,
        "auth": {
            "method": "admin_session_or_supabase_bearer",
            "password_received": False,
        },
    }


@app.get("/api/desktop/sync/status")
def desktop_sync_status(novel_id: str | None = None, _: None = Depends(require_admin)) -> dict[str, object]:
    overview = database.admin_overview()
    novel = database.novel(novel_id) if novel_id else None
    missing = database.missing_data(novel_id) if novel_id and novel else None
    imports = database.import_jobs(novel_id=novel_id, limit=10)
    return {
        "ok": True,
        "version": VERSION,
        "desktop_api": DESKTOP_API_VERSION,
        "schema": database.config.schema,
        "overview": overview,
        "novel": novel,
        "missing": missing,
        "recent_imports": imports,
        "sync": {
            "state": "Connected",
            "desktop_api": DESKTOP_API_VERSION,
            "website_version": VERSION,
            "pack_preview": "/api/desktop/import/preview-pack",
            "pack_execute": "/api/desktop/import/execute-pack",
            "import_history": "/api/desktop/import-history",
            "recovery_request": "/api/novels/{novel_id}/recovery/request",
            "auth": "Use an Admin session cookie or Supabase bearer token. Do not send or store an Admin password in Desktop Companion.",
        },
    }


@app.get("/api/desktop/import-history")
def desktop_import_history(novel_id: str | None = None, limit: int = 20, _: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "jobs": database.import_jobs(novel_id=novel_id, limit=max(1, min(int(limit or 20), 100)))}


@app.post("/api/desktop/import/preview-pack")
async def desktop_preview_content_pack(
    files: list[UploadFile] = File(...),
    novel_id: str | None = Query(None),
    novel_title: str | None = Query(None),
    author: str | None = Query(None),
    source_url: str | None = Query(None),
    content_type: str | None = Query(None),
    edition_type: str | None = Query(None),
    _: None = Depends(require_admin),
) -> dict[str, object]:
    return await preview_content_pack(
        files=files,
        novel_id=novel_id,
        novel_title=novel_title,
        author=author,
        source_url=source_url,
        content_type=content_type,
        edition_type=edition_type,
    )


@app.post("/api/desktop/import/execute-pack")
async def desktop_execute_content_pack(
    files: list[UploadFile] = File(...),
    novel_id: str | None = Query(None),
    novel_title: str | None = Query(None),
    author: str | None = Query(None),
    source_url: str | None = Query(None),
    content_type: str | None = Query(None),
    edition_type: str | None = Query(None),
    overwrite_existing: bool = Query(False),
    dry_run: bool = Query(False),
    _: None = Depends(require_admin),
) -> dict[str, object]:
    return await execute_content_pack(
        files=files,
        novel_id=novel_id,
        novel_title=novel_title,
        author=author,
        source_url=source_url,
        content_type=content_type,
        edition_type=edition_type,
        overwrite_existing=overwrite_existing,
        dry_run=dry_run,
    )


def coverage_chapters_from_payload(payload: dict[str, Any] | None) -> list[int] | None:
    if not payload:
        return None
    chapters = payload.get("chapter_numbers")
    if chapters is None:
        chapters = payload.get("chapters")
    if isinstance(chapters, list):
        values: list[int] = []
        for value in chapters:
            try:
                chapter = int(value)
            except (TypeError, ValueError):
                continue
            if chapter > 0 and chapter not in values:
                values.append(chapter)
        return values
    if isinstance(chapters, str) and chapters.strip():
        return parse_specific_chapters(chapters)["chapters"]
    return None


@app.get("/api/admin/content/editions/{novel_id}")
def list_english_editions(novel_id: str, chapter_number: int | None = None, _: None = Depends(require_admin)) -> dict[str, object]:
    if database.novel(novel_id) is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    return {"ok": True, "novel_id": novel_id, "editions": database.english_editions(novel_id, chapter_number=chapter_number)}


@app.post("/api/admin/content/editions/{novel_id}/{chapter_number}/default")
def set_default_english_edition(novel_id: str, chapter_number: int, payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    try:
        result = database.set_default_english_edition(novel_id, chapter_number, str(payload.get("edition_key") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit_event(
        "english_active_edition_selected",
        actor_role="admin",
        target_type="chapter_edition",
        target_id=f"{novel_id}:{chapter_number}:{result['edition_key']}",
        summary="Active English edition selected",
        metadata={"novel_id": novel_id, "chapter_number": chapter_number, "edition_key": result["edition_key"]},
    )
    return {"ok": True, **result}


@app.get("/api/admin/novels/{novel_id}/english-coverage/preview")
def english_coverage_preview_get(novel_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    try:
        preview = database.english_coverage_preview(novel_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit_event(
        "english_coverage_preview_generated",
        actor_role="admin",
        target_type="novel",
        target_id=novel_id,
        summary="English coverage preview generated",
        metadata={
            "novel_id": novel_id,
            "policy": preview["policy"],
            "existing_english": preview["existing_english"],
            "reference_fill": preview["reference_fill"],
            "translation_from_original": preview["translation_from_original"],
            "blocked": preview["blocked"],
        },
    )
    return preview


@app.post("/api/admin/novels/{novel_id}/english-coverage/preview")
def english_coverage_preview_post(novel_id: str, payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object]:
    try:
        preview = database.english_coverage_preview(
            novel_id,
            chapters=coverage_chapters_from_payload(payload),
            policy=payload.get("policy"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit_event(
        "english_coverage_preview_generated",
        actor_role="admin",
        target_type="novel",
        target_id=novel_id,
        summary="English coverage preview generated",
        metadata={
            "novel_id": novel_id,
            "policy": preview["policy"],
            "existing_english": preview["existing_english"],
            "reference_fill": preview["reference_fill"],
            "translation_from_original": preview["translation_from_original"],
            "blocked": preview["blocked"],
        },
    )
    return preview


@app.post("/api/admin/novels/{novel_id}/english-coverage/policy")
def update_english_coverage_policy(novel_id: str, payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    previous = database.novel(novel_id)
    try:
        result = database.set_english_coverage_policy(novel_id, str(payload.get("policy") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_event(
        "english_coverage_policy_changed",
        actor_role="admin",
        target_type="novel",
        target_id=novel_id,
        summary="English coverage policy changed",
        metadata={
            "novel_id": novel_id,
            "previous_policy": (previous or {}).get("english_coverage_policy"),
            "new_policy": result["english_coverage_policy"],
        },
    )
    return {"ok": True, **result}


@app.post("/api/admin/novels/{novel_id}/english-coverage/apply-reference")
def apply_reference_coverage(novel_id: str, payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object]:
    audit_event(
        "english_reference_promotion_started",
        actor_role="admin",
        target_type="novel",
        target_id=novel_id,
        summary="Reference promotion started",
        metadata={"novel_id": novel_id, "chapters": coverage_chapters_from_payload(payload) or "all"},
    )
    try:
        result = database.apply_reference_coverage(novel_id, chapters=coverage_chapters_from_payload(payload), actor="admin")
    except Exception as exc:
        audit_event(
            "english_reference_promotion_failed",
            actor_role="admin",
            target_type="novel",
            target_id=novel_id,
            summary="Reference promotion failed",
            metadata={"novel_id": novel_id, "error_type": exc.__class__.__name__},
        )
        raise
    audit_event(
        "english_reference_promotion_completed",
        actor_role="admin",
        target_type="novel",
        target_id=novel_id,
        summary="Reference promotion completed",
        metadata={
            "novel_id": novel_id,
            "promoted_count": result["promoted_count"],
            "promoted_chapters": result["promoted_chapters"],
            "duplicate_editions_avoided": result["duplicate_editions_avoided"],
            "openai_call_count": 0,
        },
    )
    return result


@app.post("/api/admin/novels/{novel_id}/english-coverage/create-translation-job")
def create_coverage_translation_job(novel_id: str, payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object]:
    try:
        preview = database.english_coverage_preview(novel_id, chapters=coverage_chapters_from_payload(payload))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise translation_launch_storage_error(exc) from exc
    chapters = preview["chapters"]["translation_from_original"]
    if not chapters:
        raise HTTPException(status_code=400, detail="no_ai_translation_required")
    settings = {**payload, "selection_mode": "specific", "chapters": ",".join(str(chapter) for chapter in chapters)}
    job = persist_translation_launch(novel_id, chapters, {
        **settings, "only_untranslated": True,
        "_selection_diagnostics": {"mode": "coverage-plan", "selected_count": len(chapters), "server_side_selection": True},
    })
    audit_event(
        "english_coverage_translation_job_created",
        actor_role="admin",
        target_type="translation_job",
        target_id=str(job["id"]),
        summary="Translation job created from English coverage plan",
        metadata={"novel_id": novel_id, "chapter_count": len(chapters), "coverage_policy": preview["policy"], "job_id": str(job["id"])},
    )
    return {**translation_launch_response(job), "coverage_plan": preview}


@app.post("/api/novels/{novel_id}/archive")
def archive_novel(novel_id: str, payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "novel": database.archive_novel(novel_id, bool(payload.get("archived", True)))}


@app.get("/api/novels/{novel_id}")
def get_novel(request: Request, novel_id: str) -> dict[str, object]:
    novel = database.novel(novel_id)
    if novel is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    counts = database.verification_counts(novel_id)
    if not can_view_reference(request):
        counts = {key: value for key, value in counts.items() if key != "reference"}
    return {"ok": True, "novel": scrub_reference_metadata(novel, request), "counts": counts}


@app.get("/api/models")
def model_registry() -> dict[str, object]:
    configured = (os.getenv("OPENAI_MODEL_REGISTRY") or "").split(",")
    models = []
    for model in dict.fromkeys([*STANDARD_PRICES, *(item.strip() for item in configured if item.strip())]):
        try:
            pricing = model_pricing(model)
        except ValueError:
            pricing = None
        models.append({"id": model, "display_name": model, "enabled": pricing is not None, "pricing": pricing})
    return {"ok": True, "models": models}


@app.get("/api/translation/novels/{novel_id}/guidance")
def get_translation_guidance(novel_id: str, _: None = Depends(require_translator)) -> dict[str, Any]:
    try:
        return database.translation_guidance(novel_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/translation/novels/{novel_id}/guidance")
def update_translation_guidance(novel_id: str, payload: dict[str, Any] = Body(...),
                                _: None = Depends(require_translator)) -> dict[str, Any]:
    try:
        return database.save_translation_guidance(novel_id, payload.get("glossary"), payload.get("style_guide"),
                                                  payload.get("glossary_json"), payload.get("defaults"))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/translation/novels/{novel_id}/guidance-preview/{chapter_number}")
def preview_translation_guidance(novel_id: str, chapter_number: int, response: Response,
                                 payload: dict[str, Any] = Body(default={}),
                                 _: None = Depends(require_translator)) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    original = database.chapter_text(novel_id, chapter_number, "original")
    if not original["ok"]:
        raise HTTPException(404, "This chapter has no Original text.")
    try:
        saved = database.translation_guidance(novel_id)
        snapshot = guidance_snapshot(payload.get("glossary", saved["glossary"]),
                                     payload.get("style_guide", saved["style_guide"]),
                                     payload.get("glossary_json", saved["glossary_json"]))
        reference = (database.chapter_text(novel_id, chapter_number, "reference")["text"]
                     if payload.get("use_reference", True) else None)
        previous = (database.previous_translation_context(novel_id, chapter_number)
                    if payload.get("use_previous_original") is True else "")
        built = build_prompt_payload(original["text"], reference, {
            **snapshot, "chapter_number": chapter_number, "previous_original": previous,
        })
        model = payload.get("model") or (database.novel(novel_id) or {}).get("model") or "gpt-4o-mini"
        _, reservation = request_limits(built, model_pricing(model), model)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"chapter_number": chapter_number, "instructions": built["instructions"],
            "guidance": built["guidance"], "uses_reference": bool(reference), "uses_previous_original": bool(previous),
            "guidance_version": snapshot["guidance_version"], "budget_reservation": reservation}


@app.get("/api/novels/{novel_id}/library")
def library(
    request: Request,
    novel_id: str,
    limit: int = Query(100, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    search: str = "",
    view: str = "all",
) -> dict[str, object]:
    payload = database.library(novel_id, limit=limit, offset=offset, search=search, view=view)
    if payload["novel"] is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    counts = database.library_counts(novel_id)
    if not can_view_reference(request):
        payload["novel"] = scrub_reference_metadata(payload["novel"], request)
        for chapter in payload["chapters"]:
            chapter.pop("has_reference", None)
        counts.pop("reference_readable", None)
    return {"ok": True, **payload, "counts": counts}


@app.get("/api/novels/{novel_id}/chapters/{chapter_number}/{mode}")
def chapter_text(request: Request, novel_id: str, chapter_number: int, mode: str) -> dict[str, object]:
    if mode not in {"original", "reference", "english", "ai"}:
        raise HTTPException(status_code=404, detail="chapter_mode_not_found")
    if mode == "reference":
        require_translator(request)
    payload = database.chapter_text(novel_id, chapter_number, mode)
    if mode in {"english", "ai"} and not can_view_reference(request):
        payload.pop("edition", None)
    return payload


@app.get("/api/novels/{novel_id}/compare/{chapter_number}")
def compare_chapter(novel_id: str, chapter_number: int, _: None = Depends(require_translator)) -> dict[str, object]:
    return {
        "ok": True,
        "novel_id": novel_id,
        "chapter_number": chapter_number,
        "original": database.chapter_text(novel_id, chapter_number, "original"),
        "reference": database.chapter_text(novel_id, chapter_number, "reference"),
        "english": database.chapter_text(novel_id, chapter_number, "english"),
        "ai": database.chapter_text(novel_id, chapter_number, "ai"),
    }


@app.post("/api/translation/estimate")
def translation_estimate(payload: dict[str, Any] = Body(...), _: None = Depends(require_translator)) -> dict[str, object]:
    novel_id = payload.get("novel_id") or default_novel_id()
    selection = translation_selection(novel_id, payload)
    try:
        return database.estimate_translation(novel_id, selection["chapters"], {**payload, "_selection_diagnostics": selection["diagnostics"]})
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/translation/jobs")
def create_translation_job(payload: dict[str, Any] = Body(...), _: None = Depends(require_translator)) -> dict[str, object]:
    try:
        novel_id = payload.get("novel_id") or default_novel_id()
        selection = translation_selection(novel_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise translation_launch_storage_error(exc) from exc
    job = persist_translation_launch(novel_id, selection["chapters"], {**payload, "_selection_diagnostics": selection["diagnostics"]})
    audit_event(
        "translation_job_create",
        actor_role="translator",
        target_type="translation_job",
        target_id=str(job["id"]),
        summary="Translation job created",
        metadata={"novel_id": novel_id, "chapter_count": len(selection["chapters"]), "selection": selection["diagnostics"], "model": payload.get("model")},
    )
    return translation_launch_response(job)


def persist_translation_launch(novel_id: str, chapters: list[int], settings: dict[str, Any]) -> dict[str, Any]:
    try:
        return database.create_translation_job(novel_id, chapters, settings, validate_launch=True)
    except TranslationLaunchConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise translation_launch_storage_error(exc) from exc


def translation_launch_storage_error(exc: Exception) -> HTTPException:
    sqlstate = getattr(exc, "sqlstate", None)
    LOGGER.error("Translation launch failed error_type=%s sqlstate=%s", exc.__class__.__name__, sqlstate)
    constraint = getattr(getattr(exc, "diag", None), "constraint_name", None)
    if sqlstate == "23505" and constraint == "translation_job_items_pkey":
        return HTTPException(status_code=503, detail="Translation queue item ID collision. Ask the operator to check restored database sequences.")
    if sqlstate == "42501":
        return HTTPException(status_code=503, detail="Translation queue storage permissions are incomplete. Ask the operator to verify database grants.")
    if isinstance(sqlstate, str) and sqlstate.startswith("08"):
        return HTTPException(status_code=503, detail="Translation queue storage is unreachable. Check database connectivity before retrying.")
    if sqlstate in {"42703", "42P01", "42P10"}:
        return HTTPException(status_code=503, detail="Translation queue schema is incompatible. Ask the operator to check the translation queue schema.")
    return HTTPException(status_code=500, detail="The translation job could not be saved. Check the job list before retrying.")


def translation_launch_response(job: dict[str, Any]) -> dict[str, Any]:
    response = {"ok": True, "job": job}
    if job["status"] in {"queued", "running"}:
        try:
            translation_runner.start(str(job["id"]))
        except Exception as exc:
            LOGGER.error("Saved translation job could not start job_id=%s error_type=%s", job["id"], exc.__class__.__name__)
            response["scheduler_warning"] = "Job saved. The scheduler could not start; use Resume to try again."
    return response


@app.get("/api/translation/jobs")
def list_translation_jobs(novel_id: str | None = None, _: None = Depends(require_translator)) -> dict[str, object]:
    return {"ok": True, "jobs": database.translation_jobs(novel_id=novel_id)}


@app.get("/api/translation/jobs/{job_id}")
def get_translation_job(job_id: str, _: None = Depends(require_translator)) -> dict[str, object]:
    job = database.translation_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="translation_job_not_found")
    return {"ok": True, "job": job}


@app.get("/api/translation/jobs/{job_id}/editions")
def list_job_editions(job_id: uuid.UUID, limit: int = Query(100, ge=1, le=100),
                      offset: int = Query(0, ge=0), _: None = Depends(require_translator)) -> dict[str, Any]:
    try:
        return database.translation_job_editions(str(job_id), limit, offset)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/translation/jobs/{job_id}/editions/{chapter_number}")
def review_job_edition(job_id: uuid.UUID, chapter_number: int, _: None = Depends(require_translator)) -> dict[str, Any]:
    try:
        return database.translation_job_edition(str(job_id), chapter_number)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/translation/jobs/{job_id}/pause")
def pause_translation_job(job_id: str, _: None = Depends(require_translator)) -> dict[str, object]:
    allowed = ("queued", "running") if native_auth.mode() == "owner" else ()
    return {"ok": True, "job": database.set_job_status(job_id, "paused", allowed_statuses=allowed)}


@app.post("/api/translation/jobs/{job_id}/resume")
def resume_translation_job(job_id: str, _: None = Depends(require_translator)) -> dict[str, object]:
    if native_auth.mode() == "owner":
        ensure_owner_worker_idle(job_id)
        job = database.set_job_status(job_id, "queued", allowed_statuses=("paused",))
    else:
        job = database.set_job_status(job_id, "queued")
        translation_runner.start(job_id)
    return {"ok": True, "job": job}


@app.post("/api/translation/jobs/{job_id}/stop")
def stop_translation_job(job_id: str, _: None = Depends(require_translator)) -> dict[str, object]:
    return {"ok": True, "job": database.set_job_status(job_id, "cancelled")}


@app.post("/api/translation/jobs/{job_id}/retry-failed")
def retry_failed(job_id: str, _: None = Depends(require_translator)) -> dict[str, object]:
    if native_auth.mode() == "owner":
        ensure_owner_worker_idle(job_id)
        job = database.retry_failed_items(job_id, failed_only=True)
    else:
        job = database.retry_failed_items(job_id)
        translation_runner.start(job_id)
    return {"ok": True, "job": job}


def ensure_owner_worker_idle(job_id: str) -> None:
    if translation_runner.active(job_id):
        raise HTTPException(409, "A translation worker is still active for this job. Refresh the job and try again.")


@app.post("/api/translation/jobs/{job_id}/run-next")
def run_next_translation(job_id: str, mock: bool = Query(False), approval: dict[str, Any] = Body(default={}),
                         _: None = Depends(require_translator)) -> dict[str, object]:
    if native_auth.mode() != "owner":
        translation_runner.start(job_id, mock=mock)
        return {"ok": True, "job": database.translation_job(job_id) or {"id": job_id}}

    if mock or approval.get("approve_spend") is not True:
        raise HTTPException(400, "Confirm provider spending for this job before running it.")
    try:
        job_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(404, "translation_job_not_found") from exc
    job = database.translation_job(job_id)
    if job is None:
        raise HTTPException(404, "translation_job_not_found")
    if job["status"] not in {"queued", "running"}:
        raise HTTPException(409, "Only a queued or interrupted translation job can be run.")
    if job["settings"].get("bounded_budget") is not True or any(
        cap is None or not math.isfinite(cap) or cap <= 0
        for cap in (job["max_total_budget"], job["max_per_chapter_budget"])
    ):
        raise HTTPException(409, "Set a finite total and per-chapter budget by creating a new job.")
    if any(type(approval.get(name)) not in (int, float) or approval[name] != job[name]
           for name in ("max_total_budget", "max_per_chapter_budget")):
        raise HTTPException(409, "Budget confirmation does not match the job. Refresh and confirm the current limits.")
    if not owner_openai_key():
        raise HTTPException(503, "The protected OpenAI credential is unavailable. Ask the operator to check the staging secret mount.")
    try:
        started = translation_runner.start(job_id, owner_approved=True)
    except Exception as exc:
        LOGGER.error("Owner translation scheduler unavailable job_id=%s error_type=%s", job_id, exc.__class__.__name__)
        raise HTTPException(503, "The translation worker could not start. The saved job remains available.") from exc
    if not started:
        raise HTTPException(409, "Translation is already running for this job.")
    return {"ok": True, "started": True, "job": job}


@app.get("/api/novels/{novel_id}/recovery/reference")
def reference_recovery_diagnostic(novel_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    if database.novel(novel_id) is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    return {"ok": True, **reference_diagnostic(database, novel_id)}


@app.get("/api/novels/{novel_id}/recovery/diagnostic/{target_mode}")
def generic_recovery_diagnostic(novel_id: str, target_mode: str, _: None = Depends(require_admin)) -> dict[str, object]:
    if database.novel(novel_id) is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    if target_mode not in {"original", "reference", "english"}:
        raise HTTPException(status_code=404, detail="recovery_mode_not_found")
    return {"ok": True, **recovery_diagnostic(database, novel_id, target_mode)}


@app.get("/api/novels/{novel_id}/recovery/request")
def download_recovery_request(
    novel_id: str,
    source_url: str = Query(""),
    chapter_url_template: str = Query(""),
    target_mode: str = Query("reference"),
    _: None = Depends(require_admin),
) -> JSONResponse:
    novel = database.novel(novel_id)
    if novel is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    if target_mode not in {"original", "reference", "english"}:
        raise HTTPException(status_code=404, detail="recovery_mode_not_found")
    source_url = source_url or str(novel.get("reference_source_url") or novel.get("source_url") or "")
    payload = recovery_request(database, novel_id, source_url=source_url, chapter_url_template=chapter_url_template, target_mode=target_mode)
    return JSONResponse(payload, headers={"Content-Disposition": f'attachment; filename="{novel_id}-{target_mode}-recovery-request.json"'})


@app.post("/api/novels/{novel_id}/recovery/preview")
async def preview_reference_import(novel_id: str, files: list[UploadFile] = File(...), target_mode: str = Query("reference"), _: None = Depends(require_admin)) -> dict[str, object]:
    if database.novel(novel_id) is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    if target_mode not in {"original", "reference", "english"}:
        raise HTTPException(status_code=404, detail="recovery_mode_not_found")
    payloads: list[tuple[str, bytes]] = []
    for upload in files:
        payloads.append((upload.filename or "upload.txt", await upload.read()))
    return parse_uploads(payloads, novel_id, database, target_mode=target_mode)


@app.get("/api/import-jobs/{job_id}")
def get_import_job(job_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    job = database.import_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="import_job_not_found")
    return {"ok": True, "job": job}


@app.get("/api/import-jobs")
def list_import_jobs(novel_id: str | None = None, limit: int = 20, _: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "jobs": database.import_jobs(novel_id=novel_id, limit=max(1, min(int(limit or 20), 100)))}


@app.post("/api/novels/{novel_id}/recovery/import/{job_id}")
def apply_reference_import(novel_id: str, job_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    job = database.import_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="import_job_not_found")
    if job["novel_id"] != novel_id:
        raise HTTPException(status_code=400, detail="import_job_novel_mismatch")
    result = database.apply_import_job(job_id)
    audit_event(
        "recovery_apply",
        actor_role="admin",
        target_type="import_job",
        target_id=job_id,
        summary="Recovery import applied",
        metadata={"novel_id": novel_id, "result": result.get("summary") or {}},
    )
    return result


@app.get("/api/admin/overview")
def admin_overview(_: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "overview": database.admin_overview()}


@app.get("/api/admin/acquisition/sources")
def admin_acquisition_sources(_: None = Depends(require_admin)) -> dict[str, object]:
    fixture = FixtureNovelAdapter()
    planned = [
        {
            "source": fixture.name,
            "display_name": fixture.display_name,
            "status": "fixture_only",
            "execution_strategy": fixture.execution_strategy.value,
            "allowed_hosts": list(fixture.allowed_hosts),
            "rate_limit_policy": fixture.rate_limit_policy.__dict__,
            "server_execution": True,
            "desktop_execution": True,
        },
        {
            "source": "novelfire",
            "display_name": "NovelFire / NovelPhoenix",
            "status": "desktop_active_server_research",
            "execution_strategy": ExecutionStrategy.DESKTOP_ONLY.value,
            "allowed_hosts": [],
            "rate_limit_policy": RateLimitPolicy().__dict__,
            "server_execution": False,
            "desktop_execution": True,
        },
    ]
    return {
        "ok": True,
        "contract": {
            "states": [
                "PENDING",
                "VALIDATING",
                "DISCOVERING",
                "DOWNLOADING",
                "NORMALIZING",
                "READY_FOR_IMPORT",
                "COMPLETED",
                "PARTIAL",
                "FAILED",
                "CANCELLED",
                "DESKTOP_REQUIRED",
            ],
            "strategies": ["HTTP", "PLAYWRIGHT", "DESKTOP_ONLY"],
            "canonical_flow": ["Acquire", "Normalize", "Validate", "Hash", "Stage/Pack", "Preview Import", "Execute Import"],
        },
        "sources": planned,
        "live_fetching_enabled": False,
    }


@app.get("/api/admin/db-health")
def admin_db_health(_: None = Depends(require_admin)) -> dict[str, object]:
    inspection = database.inspect_schema()
    return {"ok": True, "health": {"reachable": database.ping(), "schema": database.config.schema, **inspection}}


@app.get("/api/admin/missing/{novel_id}")
def admin_missing(novel_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "missing": database.missing_data(novel_id)}


@app.get("/api/admin/users")
def admin_users(_: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "users": [sanitize_profile(user) for user in database.users()]}


@app.get("/api/admin/translation/performance")
def admin_translation_performance(novel_id: str | None = None, _: None = Depends(require_admin)) -> dict[str, object]:
    diagnostics = database.translation_performance_diagnostics(novel_id=novel_id)
    diagnostics["runtime"] = {
        "global_worker_cap": translation_global_concurrency_limit(),
        "default_concurrency": bounded_int(os.getenv("TRANSLATION_DEFAULT_CONCURRENCY"), 3, 1, 4),
        "lease_seconds": translation_lease_seconds(),
        "benchmark_enabled": benchmark_enabled(),
        "scheduler_location": "FastAPI web process",
    }
    return diagnostics


@app.post("/api/admin/translation/benchmark/estimate")
def admin_translation_benchmark_estimate(payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object]:
    if not benchmark_enabled():
        return {
            "ok": False,
            "enabled": False,
            "detail": "controlled_benchmark_disabled",
            "message": "Set TRANSLATION_BENCHMARK_ENABLED=true before running a real provider benchmark.",
        }
    novel_id = str(payload.get("novel_id") or default_novel_id())
    chapters = selected_chapters(novel_id, payload)
    if len(chapters) > 5:
        raise HTTPException(status_code=400, detail="benchmark_sample_limit_5")
    settings = {**payload, "only_untranslated": bool(payload.get("only_untranslated", True))}
    estimate = database.estimate_translation(novel_id, chapters, settings)
    return {
        "ok": True,
        "enabled": True,
        "dry_run": True,
        "overwrite_existing_ai": False,
        "estimate": estimate,
        "message": "Dry-run only. Running a real benchmark requires a separate explicit action and is not implemented in normal QA.",
    }


@app.get("/api/novels/{novel_id}/backup")
def export_backup(novel_id: str, _: None = Depends(require_admin)) -> StreamingResponse:
    payload = database.backup_payload(novel_id)
    if payload["novel"] is None:
        raise HTTPException(status_code=404, detail="novel_not_found")
    memory = io.BytesIO()
    with zipfile.ZipFile(memory, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"format": "godtranslator-v10-backup", "version": VERSION, "novel_id": novel_id}, ensure_ascii=False, indent=2))
        zf.writestr(f"novels/{novel_id}/backup.json", json.dumps(payload, ensure_ascii=False, indent=2))
    memory.seek(0)
    return StreamingResponse(memory, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{novel_id}-v10-backup.zip"'})


@app.get("/api/admin/backups/manifest", response_model=None)
def platform_backup_manifest(_: None = Depends(require_admin)) -> dict[str, object] | JSONResponse:
    try:
        payload = database.platform_backup_manifest_summary()
        manifest = payload.get("manifest") if isinstance(payload, dict) else None
        if isinstance(manifest, dict):
            payload["manifest"] = backup_manifest_with_jobs(manifest)
        return payload
    except Exception as exc:
        return backup_error_response(
            "table_counts",
            "backup_manifest_failed",
            "Backup manifest could not be loaded.",
            exc,
        )

@app.get("/api/admin/backups/jobs")
def list_backup_jobs(limit: int = 20, _: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "jobs": database.backup_jobs(limit=limit)}


@app.post("/api/admin/backups/jobs", response_model=None)
def create_backup_job(payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object] | JSONResponse:
    try:
        active = active_backup_job()
        if active:
            return JSONResponse(
                status_code=429,
                content={
                    "ok": False,
                    "error": {
                        "code": "backup_already_running",
                        "message": "A full backup is already queued or running.",
                        "stage": "backup_job",
                    },
                    "message": "A full backup is already queued or running.",
                    "stage": "backup_job",
                    "job": active,
                },
            )
        destination = str(payload.get("destination") or ("supabase" if bool(payload.get("store", True)) else "local"))
        job = database.create_backup_job(destination=destination, safe_mode=bool(payload.get("safe_mode", True)))
        if bool(payload.get("start", True)):
            start_backup_worker(str(job["id"]), store=bool(payload.get("store", True)))
        return JSONResponse(status_code=202, content={"ok": True, "job": database.backup_job(str(job["id"])) or job})
    except Exception as exc:
        return backup_error_response("queue_backup_job", "backup_job_queue_failed", "Backup job could not be queued.", exc)


@app.get("/api/admin/backups/jobs/{job_id}", response_model=None)
def get_backup_job(job_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    job = database.backup_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="backup_job_not_found")
    return {"ok": True, "job": job}


@app.post("/api/admin/backups/jobs/{job_id}/cancel")
def cancel_backup_job(job_id: str, _: None = Depends(require_admin)) -> dict[str, object]:
    try:
        return {"ok": True, "job": database.cancel_backup_job(job_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/admin/audit-events")
def list_audit_events(limit: int = 50, _: None = Depends(require_admin)) -> dict[str, object]:
    return {"ok": True, "events": database.audit_events(limit=limit)}


@app.get("/api/admin/backups/download", response_model=None)
def download_platform_backup(job_id: str | None = Query(default=None), _: None = Depends(require_admin)) -> StreamingResponse | JSONResponse:
    job = database.backup_job(job_id) if job_id else latest_completed_backup_job()
    if not job:
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": {
                    "code": "backup_not_ready",
                    "message": "Create a background backup first. Download is available after the job completes.",
                    "stage": "download_ready",
                },
                "message": "Create a background backup first. Download is available after the job completes.",
                "stage": "download_ready",
            },
        )
    if job.get("status") != "completed":
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": {
                    "code": "backup_not_complete",
                    "message": "Backup download is available only after the job completes.",
                    "stage": "download_ready",
                },
                "message": "Backup download is available only after the job completes.",
                "stage": "download_ready",
                "job": job,
            },
        )
    file_path = Path(str(job.get("file_path") or ""))
    if not file_path.exists() or not file_path.is_file():
        return JSONResponse(
            status_code=410,
            content={
                "ok": False,
                "error": {
                    "code": "backup_file_missing",
                    "message": "The completed backup file is no longer available on this instance.",
                    "stage": "download_file",
                },
                "message": "The completed backup file is no longer available on this instance.",
                "stage": "download_file",
            },
        )
    return StreamingResponse(
        iter_backup_file(file_path),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{file_path.name}"',
            "Content-Length": str(file_path.stat().st_size),
            "X-Backup-Job-Id": str(job.get("id") or ""),
            "X-Backup-Sha256": str(job.get("sha256") or ""),
        },
    )


@app.post("/api/admin/backups/create", response_model=None)
def create_platform_backup(payload: dict[str, Any] = Body(default={}), _: None = Depends(require_admin)) -> dict[str, object] | JSONResponse:
    return create_backup_job(payload, _)


@app.post("/api/admin/backups/restore-preview")
def preview_platform_restore(payload: dict[str, Any] = Body(...), _: None = Depends(require_admin)) -> dict[str, object]:
    mode = str(payload.get("mode") or "add-missing")
    backup = payload.get("backup") if isinstance(payload.get("backup"), dict) else payload
    return database.restore_preview(backup, mode=mode)


def start_backup_worker(job_id: str, store: bool = True) -> None:
    existing = BACKUP_WORKERS.get(job_id)
    if existing and existing.is_alive():
        return
    thread = threading.Thread(target=run_platform_backup_job, args=(job_id, store), name=f"gt-backup-{job_id[:8]}", daemon=True)
    BACKUP_WORKERS[job_id] = thread
    thread.start()


def run_platform_backup_job(job_id: str, store: bool = True) -> None:
    started_at = utc_now()
    database.update_backup_job(job_id, status="running", started_at=started_at, storage_json={"status": "streaming"})
    output_path = backup_work_dir() / f"godtranslator-v10-platform-backup-job-{job_id}.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    size_bytes = 0
    processed_rows = 0
    completed_tables = 0
    try:
        summary = database.platform_backup_manifest_summary()["manifest"]
        manifest = {
            **summary,
            "format_version": "godtranslator-v10-platform-backup.v1",
            "kind": "full_platform_backup",
            "backup_job_id": job_id,
            "writer": "background_bounded_json_writer",
            "batch_size": BACKUP_BATCH_SIZE,
            "counts_snapshot": "pre_stream_aggregate",
            "counts_consistency": "Manifest counts are captured before bounded row streaming; volatile telemetry tables may change during backup generation.",
            "sha256": None,
            "size_bytes": None,
            "checksum_available": False,
        }

        def write(handle: Any, text: str) -> None:
            nonlocal size_bytes
            data = text.encode("utf-8")
            handle.write(data)
            hasher.update(data)
            size_bytes += len(data)

        with output_path.open("wb") as handle:
            write(handle, '{"ok":true,"manifest":')
            write(handle, json.dumps(manifest, ensure_ascii=False, default=str))
            write(handle, ',"tables":{')
            for table_index, table_name in enumerate(PLATFORM_BACKUP_TABLE_NAMES):
                job = database.backup_job(job_id)
                if job and job.get("cancel_requested"):
                    database.update_backup_job(
                        job_id,
                        status="cancelled",
                        current_table=table_name,
                        completed_tables=completed_tables,
                        processed_rows=processed_rows,
                        size_bytes=size_bytes,
                        file_path=str(output_path),
                        storage_json={"status": "cancelled", "path": str(output_path)},
                        finished_at=utc_now(),
                    )
                    audit_event("backup_cancelled", actor_role="admin", target_type="backup_job", target_id=job_id, summary="Backup job cancelled")
                    return
                if table_index:
                    write(handle, ",")
                write(handle, json.dumps(table_name))
                write(handle, ":[")
                database.update_backup_job(job_id, current_table=table_name, completed_tables=completed_tables, processed_rows=processed_rows, size_bytes=size_bytes)
                first_row = True
                try:
                    for batch in database.iter_platform_backup_rows(table_name, batch_size=BACKUP_BATCH_SIZE):
                        for row in batch:
                            if not first_row:
                                write(handle, ",")
                            write(handle, json.dumps(row, ensure_ascii=False, default=str))
                            first_row = False
                            processed_rows += 1
                        database.update_backup_job(job_id, processed_rows=processed_rows, size_bytes=size_bytes)
                except Exception as exc:
                    LOGGER.warning("backup table skipped table=%s error_type=%s", table_name, exc.__class__.__name__)
                    if not first_row:
                        write(handle, ",")
                    write(handle, json.dumps({"_backup_error": exc.__class__.__name__}, ensure_ascii=False))
                    first_row = False
                    processed_rows += 1
                    database.update_backup_job(job_id, processed_rows=processed_rows, size_bytes=size_bytes)
                write(handle, "]")
                completed_tables += 1
                database.update_backup_job(job_id, current_table=table_name, completed_tables=completed_tables, processed_rows=processed_rows, size_bytes=size_bytes)
            write(handle, "}}")

        sha256 = hasher.hexdigest()
        storage = {"status": "local", "path": str(output_path)}
        job = database.backup_job(job_id)
        if store and job and job.get("destination") == "supabase":
            storage = store_platform_backup_file(output_path, output_path.name)
        database.update_backup_job(
            job_id,
            status="completed",
            completed_tables=completed_tables,
            processed_rows=processed_rows,
            size_bytes=size_bytes,
            sha256=sha256,
            file_path=str(output_path),
            storage_json=storage,
            finished_at=utc_now(),
        )
        audit_event(
            "backup_creation",
            actor_role="admin",
            target_type="backup_job",
            target_id=job_id,
            summary="Backup job completed",
            metadata={"size_bytes": size_bytes, "sha256": sha256[:16], "storage": storage.get("status")},
        )
    except Exception as exc:
        LOGGER.warning("backup job failed id=%s error_type=%s", job_id, exc.__class__.__name__)
        database.update_backup_job(
            job_id,
            status="failed",
            error=exc.__class__.__name__,
            size_bytes=size_bytes,
            file_path=str(output_path),
            storage_json={"status": "failed"},
            finished_at=utc_now(),
        )
        audit_event("backup_failed", actor_role="admin", target_type="backup_job", target_id=job_id, summary="Backup job failed", metadata={"error_type": exc.__class__.__name__})


def complete_platform_backup_payload() -> dict[str, Any]:
    raise RuntimeError("synchronous_full_platform_backup_disabled")


def backup_error_response(stage: str, code: str, message: str, exc: Exception, status_code: int = 500) -> JSONResponse:
    LOGGER.warning("backup endpoint failed at stage=%s code=%s error_type=%s", stage, code, exc.__class__.__name__)
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "error": {"code": code, "message": message, "stage": stage},
            "message": message,
            "stage": stage,
        },
    )


def platform_backup_filename(payload: dict[str, Any]) -> str:
    created = str(payload.get("manifest", {}).get("created_at") or utc_filename_time())
    stamp = "".join(ch if ch.isdigit() else "-" for ch in created).strip("-")[:19].replace("--", "-")
    return f"godtranslator-v10-platform-backup-{stamp}.json"


def utc_filename_time() -> str:
    return time.strftime("%Y-%m-%dT%H-%M-%SZ", time.gmtime())


def active_backup_job() -> dict[str, Any] | None:
    try:
        for job in database.backup_jobs(limit=25):
            if job.get("status") in {"queued", "running"}:
                return job
    except Exception as exc:
        LOGGER.warning("active backup lookup failed error_type=%s", exc.__class__.__name__)
    return None


def latest_completed_backup_job() -> dict[str, Any] | None:
    try:
        for job in database.backup_jobs(limit=50):
            file_path = Path(str(job.get("file_path") or ""))
            if job.get("status") == "completed" and file_path.exists() and file_path.is_file():
                return {**job, "download_ready": True}
    except Exception as exc:
        LOGGER.warning("completed backup lookup failed error_type=%s", exc.__class__.__name__)
    return None


def backup_manifest_with_jobs(manifest: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(manifest)
    try:
        jobs = database.backup_jobs(limit=20)
    except Exception as exc:
        LOGGER.warning("backup job metadata unavailable error_type=%s", exc.__class__.__name__)
        jobs = []
    active = next((job for job in jobs if job.get("status") in {"queued", "running"}), None)
    latest = next((job for job in jobs if job.get("status") == "completed"), None)
    enriched["active_backup_job"] = active
    enriched["backup_job_count"] = len(jobs)
    if latest:
        file_path = Path(str(latest.get("file_path") or ""))
        download_ready = file_path.exists() and file_path.is_file()
        enriched["latest_full_backup"] = {
            "available": True,
            "job_id": latest.get("id"),
            "created_at": latest.get("created_at"),
            "completed_at": latest.get("finished_at"),
            "filename": file_path.name if file_path else None,
            "size_bytes": latest.get("size_bytes"),
            "sha256": latest.get("sha256"),
            "checksum_available": bool(latest.get("sha256")),
            "storage": latest.get("storage") or {"status": "unknown"},
            "download_url": f"/api/admin/backups/download?job_id={latest.get('id')}" if download_ready else None,
        }
        enriched["actual_size_bytes"] = latest.get("size_bytes")
        enriched["size_bytes"] = latest.get("size_bytes")
        enriched["sha256"] = latest.get("sha256")
        enriched["checksum_available"] = bool(latest.get("sha256"))
    else:
        enriched["latest_full_backup"] = {
            "available": False,
            "source": "persistent_backup_jobs",
            "message": "Start an explicit background backup to calculate full backup size and checksum.",
        }
        enriched["actual_size_bytes"] = None
        enriched["size_bytes"] = None
        enriched["sha256"] = None
        enriched["checksum_available"] = False
    return enriched


def backup_work_dir() -> Path:
    configured = os.getenv("GT_BACKUP_WORK_DIR")
    if configured:
        return Path(configured)
    if database.config.backend == "sqlite" and database.config.url and database.config.url != ":memory:":
        return Path(database.config.url).parent / "backups"
    return Path(tempfile.gettempdir()) / "godtranslator-backups"


def iter_backup_file(path: Path) -> Any:
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                return
            yield chunk


def store_platform_backup_file(path: Path, filename: str) -> dict[str, object]:
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_BACKUP_SERVICE_KEY") or ""
    bucket = os.getenv("SUPABASE_BACKUP_BUCKET") or "godtranslator-backups"
    if not url or not service_key:
        return {"status": "not_configured", "location": None, "path": str(path)}
    object_path = f"platform/{filename}"
    try:
        with path.open("rb") as handle:
            request = urllib.request.Request(
                f"{url}/storage/v1/object/{bucket}/{object_path}",
                data=handle,
                headers={
                    "Authorization": f"Bearer {service_key}",
                    "apikey": service_key,
                    "Content-Type": "application/json",
                    "Content-Length": str(path.stat().st_size),
                    "x-upsert": "false",
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=120) as response:
                response.read()
        return {"status": "stored", "bucket": bucket, "path": object_path}
    except urllib.error.HTTPError as exc:
        return {"status": "failed", "error": f"storage_http_{exc.code}", "bucket": bucket, "path": object_path}
    except urllib.error.URLError:
        return {"status": "failed", "error": "storage_unreachable", "bucket": bucket, "path": object_path}
    except Exception as exc:
        return {"status": "failed", "error": exc.__class__.__name__, "bucket": bucket, "path": object_path}


def store_platform_backup(raw: bytes, filename: str) -> dict[str, object]:
    raise RuntimeError("synchronous_full_platform_backup_storage_disabled")


def translation_selection(novel_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    selection_mode = str(payload.get("selection_mode") or "").lower()
    if selection_mode == "entire-novel":
        payload["only_untranslated"] = False
    only_untranslated = bool(payload.get("only_untranslated", True))
    if payload.get("all_untranslated") or selection_mode in {"all-untranslated", "entire-novel"}:
        chapters = database.all_untranslated_chapters(novel_id, limit=None, only_untranslated=only_untranslated)
        inventory = database.translation_inventory_summary(novel_id)
        return {
            "chapters": chapters,
            "diagnostics": {
                "mode": selection_mode if selection_mode == "entire-novel" else "all-untranslated",
                "requested": "all",
                "server_side_selection": True,
                "selected_count": len(chapters),
                "total_chapters": inventory["total_chapters"],
                "available_eligible_count": inventory["available_eligible_count"],
                "missing_original_count": inventory["missing_original_count"],
                "already_translated_count": inventory["already_translated_count"],
                "duplicates_removed": 0,
                "duplicate_chapters": [],
                "invalid_tokens": [],
                "invalid_chapter_numbers": [],
            },
        }
    if selection_mode == "next-untranslated":
        count_value = str(payload.get("next_count") or payload.get("next_count_mode") or "25").lower()
        if count_value == "all":
            chapters = database.all_untranslated_chapters(novel_id, limit=None, only_untranslated=only_untranslated)
            requested: int | str = "all"
        else:
            count = bounded_int(payload.get("next_count"), 25, 1, 5000)
            chapters = database.all_untranslated_chapters(novel_id, limit=count, only_untranslated=only_untranslated)
            requested = count
        inventory = database.translation_inventory_summary(novel_id)
        return {
            "chapters": chapters,
            "diagnostics": {
                "mode": "next-untranslated",
                "requested": requested,
                "server_side_selection": True,
                "selected_count": len(chapters),
                "total_chapters": inventory["total_chapters"],
                "available_eligible_count": inventory["available_eligible_count"],
                "duplicates_removed": 0,
                "duplicate_chapters": [],
                "invalid_tokens": [],
                "invalid_chapter_numbers": [],
            },
        }
    payload["selection_mode"] = "specific"
    parsed = parse_specific_chapters(str(payload.get("chapters") or ""))
    return {
        "chapters": parsed["chapters"],
        "diagnostics": {
            "mode": "specific",
            "server_side_selection": False,
            **parsed,
        },
    }


def selected_chapters(novel_id: str, payload: dict[str, Any]) -> list[int]:
    return translation_selection(novel_id, payload)["chapters"]


def parse_specific_chapters(text: str) -> dict[str, Any]:
    text = str(text or "").strip()
    chapters: list[int] = []
    seen: set[int] = set()
    duplicate_chapters: set[int] = set()
    invalid_tokens: list[str] = []
    if not text:
        return {"chapters": [], "duplicates_removed": 0, "duplicate_chapters": [], "invalid_tokens": []}
    raw_count = 0
    for part in [chunk.strip() for chunk in text.split(",") if chunk.strip()]:
        if "-" in part:
            pieces = [piece.strip() for piece in part.split("-", 1)]
            if len(pieces) != 2 or not all(piece.isdigit() for piece in pieces):
                invalid_tokens.append(part)
                continue
            start, end = int(pieces[0]), int(pieces[1])
            if start <= 0 or end <= 0:
                invalid_tokens.append(part)
                continue
            values = range(min(start, end), max(start, end) + 1)
        elif part.isdigit() and int(part) > 0:
            values = [int(part)]
        else:
            invalid_tokens.append(part)
            continue
        for chapter in values:
            raw_count += 1
            if chapter in seen:
                duplicate_chapters.add(chapter)
                continue
            seen.add(chapter)
            chapters.append(chapter)
    return {
        "chapters": sorted(chapters),
        "raw_selected_count": raw_count,
        "duplicates_removed": raw_count - len(seen),
        "duplicate_chapters": sorted(duplicate_chapters),
        "invalid_tokens": invalid_tokens,
    }

def default_novel_id() -> str:
    novels = database.novels()
    if not novels:
        raise HTTPException(status_code=400, detail="novel_id_required")
    return str(novels[0]["id"])


def fake_translator(original: str, reference: str | None, settings: dict[str, Any]) -> dict[str, Any]:
    prefix = "Mock translation"
    reference_note = "\n\n[Reference guidance available.]" if reference else ""
    text = f"{prefix}\n\n{original.strip()}{reference_note}"
    return {"text": text, "input_tokens": max(1, (len(original) + len(reference or "")) // 4), "output_tokens": max(1, len(text) // 5), "actual_cost": 0.0}


async def fake_translator_async(original: str, reference: str | None, settings: dict[str, Any]) -> dict[str, Any]:
    prompt_started = time.perf_counter()
    payload = build_prompt_payload(original, reference, settings)
    prompt_build_seconds = time.perf_counter() - prompt_started
    provider_started_at = datetime.now(UTC).isoformat()
    provider_started = time.perf_counter()
    await asyncio.sleep(float(settings.get("mock_provider_delay_seconds") or 0))
    provider_wait_seconds = time.perf_counter() - provider_started
    provider_finished_at = datetime.now(UTC).isoformat()
    result = fake_translator(original, reference, settings)
    result["metrics"] = {
        **payload["metrics"],
        "prompt_build_seconds": prompt_build_seconds,
        "provider_wait_seconds": provider_wait_seconds,
        "provider_started_at": provider_started_at,
        "provider_finished_at": provider_finished_at,
    }
    return result


_async_openai_client: Any | None = None
_async_openai_key: str | None = None
_openai_client: Any | None = None
_openai_key: str | None = None


def translation_concurrency(settings: dict[str, Any]) -> int:
    default = bounded_int(os.getenv("TRANSLATION_DEFAULT_CONCURRENCY"), 3, 1, 4)
    global_max = translation_global_concurrency_limit()
    per_job_max = bounded_int(settings.get("max_workers"), default, 1, global_max)
    requested = settings.get("concurrency") or settings.get("max_concurrency") or default
    return bounded_int(requested, default, 1, per_job_max)


def translation_global_concurrency_limit() -> int:
    return bounded_int(os.getenv("TRANSLATION_MAX_CONCURRENCY"), 8, 1, 24)


def translation_lease_seconds() -> int:
    return bounded_int(os.getenv("TRANSLATION_ITEM_LEASE_SECONDS"), 900, 120, 3600)


def provider_timeout_seconds(settings: dict[str, Any]) -> int:
    return bounded_int(settings.get("provider_timeout_seconds"), 180, 30, 600)


def benchmark_enabled() -> bool:
    return (os.getenv("TRANSLATION_BENCHMARK_ENABLED") or "").lower() in {"1", "true", "yes"}


def bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def async_openai_client() -> Any:
    global _async_openai_client, _async_openai_key
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")
    if _async_openai_client is None or _async_openai_key != api_key:
        from openai import AsyncOpenAI

        _async_openai_client = AsyncOpenAI(api_key=api_key, max_retries=0)
        _async_openai_key = api_key
    return _async_openai_client


def owner_openai_key() -> str:
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(OWNER_OPENAI_KEY_FILE, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027 or info.st_size > 4096:
                return ""
            data = handle.read(4097)
            if len(data) > 4096:
                return ""
            key = data.decode("ascii").rstrip("\r\n")
    except (OSError, UnicodeError):
        return ""
    return key if key and key.isprintable() and not any(char.isspace() for char in key) else ""


def openai_client() -> Any:
    global _openai_client, _openai_key
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")
    if _openai_client is None or _openai_key != api_key:
        from openai import OpenAI

        _openai_client = OpenAI(api_key=api_key, max_retries=0)
        _openai_key = api_key
    return _openai_client


def translation_request(original: str, reference: str | None, settings: dict[str, Any]) -> tuple[dict, dict, dict]:
    model = settings.get("model") or os.getenv("OPENAI_MODEL") or "gpt-4o-mini"
    rates = settings.get("pricing") if settings.get("bounded_budget") else None
    rates = rates or model_pricing(model)
    payload = build_prompt_payload(original, reference, settings)
    if payload["guidance"]["conflicts"]:
        raise ValueError("Resolve glossary conflicts in the chapter preview before submission.")
    output_limit, reservation = request_limits(payload, rates, model)
    reserved = settings.get("item_budget_reservation")
    if reserved is not None and reservation > reserved:
        raise ValueError("Source or reference grew beyond the chapter's budget reservation. Estimate a new job.")
    request = {"model": model, "input": payload["prompt"], "max_output_tokens": output_limit,
               "service_tier": "default", "store": False}
    if model in NEW_MODELS:
        request["reasoning"] = {"effort": "low"}
    return request, rates, payload["metrics"]


def translation_provider_result(response: Any, rates: dict[str, Any], original="") -> dict[str, Any]:
    text = getattr(response, "output_text", None) or ""
    usage = getattr(response, "usage", None)
    if not all(type(getattr(usage, field, None)) is int and getattr(usage, field) >= 0
               for field in ("input_tokens", "output_tokens")):
        raise ValueError("Missing provider usage. Reconcile before resubmitting.")
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    details = getattr(usage, "input_tokens_details", None)
    cached = min(input_tokens, int(getattr(details, "cached_tokens", 0) or 0))
    written = min(input_tokens - cached, int(getattr(details, "cache_write_tokens", 0) or 0))
    cost = token_cost(input_tokens - cached - written, output_tokens, rates["input"], rates["output"])
    cost += token_cost(cached, 0, rates["cached_input"], 0) + token_cost(written, 0, rates["cache_write"], 0)
    charge = {"input_tokens": input_tokens, "output_tokens": output_tokens, "actual_cost": round(cost, 8)}
    def field(item, key):
        return item.get(key) if isinstance(item, dict) else getattr(item, key, None)
    output = getattr(response, "output", None) or []
    if any(field(part, "type") == "refusal" or field(part, "refusal")
           for message in output for part in [message, *(field(message, "content") or [])]):
        problem = "provider_refusal"
    elif getattr(response, "status", None) != "completed":
        problem = "truncated_translation"
    else:
        problem = output_problem(text, original)
    if problem:
        raise InvalidTranslation(problem, {**charge, "rejected": problem})
    return {"text": text, **charge}


async def openai_translator_async(
    original: str, reference: str | None, settings: dict[str, Any], *, before_submit=None,
) -> dict[str, Any]:
    prompt_started = time.perf_counter()
    request, pricing, metrics = translation_request(original, reference, settings)
    prompt_build_seconds = time.perf_counter() - prompt_started
    provider_started_at = datetime.now(UTC).isoformat()
    provider_started = time.perf_counter()
    timeout = provider_timeout_seconds(settings)
    if native_auth.mode() == "owner":
        from openai import AsyncOpenAI

        key = owner_openai_key()
        if not key:
            raise RuntimeError("Translation provider unavailable")
        async with AsyncOpenAI(api_key=key, base_url="https://api.openai.com/v1", max_retries=0) as client:
            if before_submit is not None:
                await before_submit()
            response = await asyncio.wait_for(client.responses.create(**request), timeout=timeout)
    else:
        client = async_openai_client()
        if before_submit is not None:
            await before_submit()
        response = await asyncio.wait_for(client.responses.create(**request), timeout=timeout)
    result = translation_provider_result(response, pricing, original)
    result["metrics"] = {
        **metrics,
        "prompt_build_seconds": prompt_build_seconds,
        "provider_wait_seconds": time.perf_counter() - provider_started,
        "provider_started_at": provider_started_at,
        "provider_finished_at": datetime.now(UTC).isoformat(),
    }
    return result


def retryable_provider_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    status = status or getattr(response, "status_code", None)
    name = exc.__class__.__name__.lower()
    return status in {429, 500, 502, 503, 504} or "timeout" in name or "rate" in name


def provider_backoff_seconds(exc: Exception) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    retry_after = None
    if hasattr(headers, "get"):
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
    try:
        if retry_after:
            return max(1.0, min(120.0, float(retry_after)))
    except (TypeError, ValueError):
        pass
    return random.uniform(1.5, 4.0)


def compact_exception(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    status = status or getattr(response, "status_code", None)
    prefix = f"{exc.__class__.__name__}"
    if isinstance(status, int):
        prefix += f" {status}"
    if native_auth.mode() == "owner":
        return prefix
    return f"{prefix}: {str(exc) or exc.__class__.__name__}"[:800]


def openai_translator(original: str, reference: str | None, settings: dict[str, Any]) -> dict[str, Any]:
    request, pricing, _ = translation_request(original, reference, settings)
    return translation_provider_result(openai_client().responses.create(**request), pricing, original)


def build_prompt(original: str, reference: str | None, settings: dict[str, Any]) -> str:
    return str(build_prompt_payload(original, reference, settings)["prompt"])


def slugify(value: str) -> str:
    slug = re_sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:80]


def re_sub(pattern: str, replacement: str, value: str) -> str:
    import re

    return re.sub(pattern, replacement, value)
