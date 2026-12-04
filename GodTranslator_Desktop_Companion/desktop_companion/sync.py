from __future__ import annotations

import hashlib
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any
import webbrowser

from . import APP_VERSION
from .models import UploadJob, WebsiteConnectionProfile, new_id, normalize_website_base_url, utc_now
from .storage import CompanionStore
from .packs import validate_pack
from .website_api import WebsiteClient, WebsiteError


class SyncManager:
    def __init__(self, store: CompanionStore) -> None:
        self.store = store
        self._upload_lock = threading.Lock()
        self._session_lock = threading.RLock()
        self._client = WebsiteClient(store.connection_profiles()[0].base_url)
        self._auth_status = "Sign in required"

    def profile(self) -> WebsiteConnectionProfile:
        with self._session_lock:
            if self._client.session_expired():
                self._client.clear_session()
                self._client = WebsiteClient(self._client.base_url)
                self._auth_status = "Authentication expired. Sign in as Admin."
            profile = self.store.connection_profiles()[0]
            profile.auth_token = self._client.auth_token
            profile.last_auth = self._auth_status
            return profile

    def save_profile(self, base_url: str, auth_token: str | None = None) -> WebsiteConnectionProfile:
        with self._session_lock:
            current = self.profile()
            url = normalize_website_base_url(base_url or current.base_url)
            changed = url != current.base_url
            if changed or auth_token is not None:
                self._client.clear_session()
                self._client = WebsiteClient(url, (auth_token or "").strip())
                self._auth_status = "Sign in required" if auth_token is None else "Bearer token entered. Check authentication."
            updated = WebsiteConnectionProfile(name=current.name, base_url=url) if changed else current
            self._save_public_profile(updated)
            return self.profile()

    def _save_public_profile(self, profile: WebsiteConnectionProfile) -> None:
        self.store.save_connection_profiles([replace(profile, auth_token="", last_auth="Sign in required")])

    def client(self) -> WebsiteClient:
        with self._session_lock:
            self.profile()
            return self._client

    def sign_in_admin(self, password: str | None, *, expected_url: str) -> None:
        with self._session_lock:
            original = self._client
            if original.base_url != expected_url:
                raise WebsiteError("Website changed. Sign in again for the new destination.")
            original.clear_session()
            original = WebsiteClient(expected_url)
            self._client = original
            candidate = WebsiteClient(expected_url)
            self._auth_status = "Signing in..."
        try:
            result = candidate.login_admin(password)
        except Exception:
            with self._session_lock:
                if self._client is original:
                    original.clear_session()
                    self._auth_status = "Sign-in failed. Try Sign in as Admin again."
            raise
        finally:
            del password
        with self._session_lock:
            if self._client is not original:
                candidate.clear_session()
                raise WebsiteError("Website or session changed. Sign in again.")
            original.clear_session()
            self._client = candidate
            self._auth_status = "Administrator authenticated"
            self._record_api_state(candidate, result)

    def sign_out(self) -> None:
        with self._session_lock:
            old = self._client
            self._client = WebsiteClient(old.base_url)
            self._auth_status = "Signed out"
        # The website expires its cookie for this client. Local state was
        # already cleared so a network failure cannot retain the session.
        old.logout_admin()

    def _record_api_state(self, client: WebsiteClient, payload: dict[str, Any], **changes) -> None:
        with self._session_lock:
            if client is not self._client:
                return
            profile = self.profile()
            profile.website_version = str(payload.get("version") or profile.website_version)
            profile.desktop_api_version = str(payload.get("desktop_api") or profile.desktop_api_version)
            self._save_public_profile(replace(profile, **changes))

    def _protected(self, client: WebsiteClient, operation, *args, **kwargs) -> dict[str, Any]:
        try:
            return operation(*args, **kwargs)
        except WebsiteError as error:
            with self._session_lock:
                if client is self._client and error.status in {401, 403}:
                    was_authenticated = self._auth_status.startswith("Administrator authenticated")
                    client.clear_session()
                    self._client = WebsiteClient(client.base_url)
                    if error.status == 403:
                        self._auth_status = "Access denied. Verify administrator permissions."
                    elif not self._auth_status.startswith("Authentication expired"):
                        self._auth_status = ("Authentication expired. Sign in as Admin." if was_authenticated
                                             else "Sign in required. Select Sign in as Admin.")
            raise

    def test_connection(self) -> dict[str, Any]:
        client = self.client()
        try:
            payload = WebsiteClient(client.base_url).desktop_health()
        except WebsiteError:
            self._record_api_state(client, {}, last_health="Unreachable")
            raise
        self._record_api_state(client, payload, last_health="Healthy" if payload.get("ok") else "Needs attention")
        return payload

    def auth_check(self) -> dict[str, Any]:
        client = self.client()
        payload = self._protected(client, client.desktop_auth_check)
        with self._session_lock:
            if self._client is not client:
                raise WebsiteError("Website or session changed. Check authentication again.")
            self._auth_status = ("Administrator authenticated" if payload.get("authenticated") is True and payload.get("role") == "admin"
                                 else "Sign in required")
            self._record_api_state(client, payload)
        return payload

    def sync_status(self, novel_id: str = "") -> dict[str, Any]:
        client = self.client()
        payload = self._protected(client, client.sync_status, novel_id=novel_id)
        if payload.get("ok"):
            self._record_api_state(client, payload, last_sync_at=utc_now())
        return payload

    def queue_upload(self, pack_path: Path, novel_id: str, content_type: str = "original", *,
                     expected_url: str | None = None) -> UploadJob:
        profile = self.profile()
        if expected_url and normalize_website_base_url(expected_url) != profile.base_url:
            raise ValueError("This download belongs to a different website. Select its recorded website in Sync first.")
        upload = UploadJob(
            id=new_id("upload"),
            pack_path=str(pack_path),
            novel_id=novel_id,
            content_type=content_type,
            website_url=profile.base_url,
            last_activity="Queued for preview",
        )
        return self.store.upsert_upload(upload)

    def preview_upload(self, upload_id: str) -> UploadJob:
        with self._upload_lock:
            upload = self.require_upload(upload_id)
            if upload.status in {"previewing", "uploading", "imported"}:
                raise ValueError("This upload is already in progress or imported.")
            upload.status = "previewing"
            upload.preview = {}
            self.store.upsert_upload(upload)
        upload.progress_percent = 0
        upload.error = ""
        upload.last_activity = "Preview upload started"
        self.store.upsert_upload(upload)

        def progress(value: int) -> None:
            upload.progress_percent = value
            upload.last_activity = f"Uploading preview {value}%"
            self.store.upsert_upload(upload)

        try:
            client = self.client()
            if client.base_url != upload.website_url:
                raise ValueError("Website changed. Queue a new preview for the current website.")
            pack = Path(upload.pack_path)
            validate_pack(pack)
            digest = pack_digest(pack)
            payload = self._protected(client, client.preview_content_pack,
                Path(upload.pack_path),
                novel_id=upload.novel_id,
                content_type=upload.content_type,
                progress=progress,
                expected_sha256=digest,
            )
            if not payload.get("ok") or payload.get("can_execute") is False or pack_digest(pack) != digest:
                raise ValueError("The preview failed or the pack changed. Build and preview it again.")
            upload.preview = {**payload, "local_pack_sha256": digest}
            upload.status = "previewed"
            upload.progress_percent = 100
            upload.last_activity = "Preview ready"
            return self.store.upsert_upload(upload)
        except Exception as exc:
            upload.status = "failed"
            upload.error = str(exc)
            upload.last_activity = "Preview failed"
            self.store.upsert_upload(upload)
            raise

    def execute_upload(self, upload_id: str) -> UploadJob:
        with self._upload_lock:
            upload = self.require_upload(upload_id)
            if upload.status != "previewed" or not upload.preview.get("local_pack_sha256"):
                raise ValueError("Preview this pack successfully before executing the import.")
            client = self.client()
            if client.base_url != upload.website_url:
                raise ValueError("Website changed. Queue a new preview for the current website.")
            if pack_digest(Path(upload.pack_path)) != upload.preview["local_pack_sha256"]:
                raise ValueError("Pack changed since preview. Preview the current pack before importing.")
            upload.status = "uploading"
            self.store.upsert_upload(upload)
        upload.progress_percent = 0
        upload.error = ""
        upload.last_activity = "Import upload started"
        self.store.upsert_upload(upload)

        def progress(value: int) -> None:
            upload.progress_percent = value
            upload.last_activity = f"Uploading import {value}%"
            self.store.upsert_upload(upload)

        try:
            payload = self._protected(client, client.execute_content_pack,
                Path(upload.pack_path),
                novel_id=upload.novel_id,
                content_type=upload.content_type,
                progress=progress,
                expected_sha256=upload.preview["local_pack_sha256"],
            )
            upload.result = payload
            upload.status = "imported" if payload.get("ok") else "failed"
            upload.progress_percent = 100
            upload.last_activity = "Imported" if payload.get("ok") else "Import failed"
            if not payload.get("ok"):
                upload.error = str(payload.get("errors") or payload.get("detail") or "Import failed")
            return self.store.upsert_upload(upload)
        except Exception as exc:
            upload.status = "failed"
            upload.error = str(exc)
            upload.last_activity = "Import failed"
            self.store.upsert_upload(upload)
            raise

    def retry_upload(self, upload_id: str) -> UploadJob:
        upload = self.require_upload(upload_id)
        if upload.status != "failed":
            return upload
        upload.status = "queued"
        upload.error = ""
        upload.progress_percent = 0
        upload.last_activity = "Retry queued"
        return self.store.upsert_upload(upload)

    def open_imported_novel(self, novel_id: str) -> None:
        webbrowser.open(self.client().novel_url(novel_id))

    def center_snapshot(self) -> dict[str, Any]:
        profile = self.profile()
        uploads = self.store.uploads()
        pending_statuses = {"queued", "previewing", "previewed", "uploading"}
        connected = profile.last_health == "Healthy"
        return {
            "connected_website": profile.base_url,
            "connection_health": profile.last_health,
            "connection_state": "Connected" if connected else "Disconnected",
            "desktop_version": APP_VERSION,
            "website_version": profile.website_version or "Unknown",
            "desktop_api_version": profile.desktop_api_version or "Unknown",
            "version_compatible": version_compatible(APP_VERSION, profile.desktop_api_version),
            "last_auth": profile.last_auth,
            "auth_design": "Sign in using the website administrator password. Sessions and optional bearer tokens are kept in memory only.",
            "token_storage": profile.token_storage,
            "last_sync": profile.last_sync_at or "Never",
            "pending_uploads": len([item for item in uploads if item.status in pending_statuses]),
            "failed_uploads": len([item for item in uploads if item.status == "failed"]),
            "queued_uploads": len([item for item in uploads if item.status == "queued"]),
            "uploading": len([item for item in uploads if item.status in {"previewing", "uploading"}]),
            "recent_imports": [item.to_dict() for item in uploads[:10]],
        }

    def require_upload(self, upload_id: str) -> UploadJob:
        upload = self.store.upload(upload_id)
        if upload is None:
            raise ValueError(f"Upload not found: {upload_id}")
        return upload


def pack_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def version_compatible(desktop_version: str, desktop_api_version: str) -> bool:
    if not desktop_api_version or desktop_api_version == "Unknown":
        return False
    return str(desktop_version).split(".", 1)[0] == str(desktop_api_version).split(".", 1)[0]
