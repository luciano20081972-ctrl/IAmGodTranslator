from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from http.cookiejar import Cookie
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from .models import default_website_url, normalize_website_base_url
from .packs import MAX_PACK_BYTES


ADMIN_COOKIE = "gt_admin_session"
OWNER_COOKIE = "__Host-iagt_owner_admin"


class WebsiteError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class WebsiteClient:
    base_url: str = ""
    auth_token: str = field(default="", repr=False)
    timeout: int = 20
    _admin_cookie: Cookie | None = field(default=None, init=False, repr=False)
    _admin_origin: str = field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        self.base_url = normalize_website_base_url(self.base_url or os.getenv("GT_WEBSITE_URL") or default_website_url())

    def clear_session(self) -> None:
        self._admin_cookie = None
        self._admin_origin = ""
        self.auth_token = ""

    def session_expired(self) -> bool:
        cookie = self._admin_cookie
        return cookie is not None and cookie.is_expired()

    def login_admin(self, password: str | None) -> dict[str, Any]:
        if not self.base_url.startswith("https://"):
            raise WebsiteError("Administrator password sign-in requires a trusted HTTPS website URL.")
        if password == "":
            raise WebsiteError("Enter the website administrator password.")
        self.clear_session()
        try:
            login = (self._request("PUT", "/api/owner/admin", json={"active": True}, capture_owner_cookie=True)
                     if password is None else self._request("POST", "/api/admin/login", json={"password": password},
                                                            capture_admin_cookie=True))
        except WebsiteError as error:
            if error.status == 401:
                raise WebsiteError("The website rejected the administrator password.", 401) from None
            raise
        finally:
            del password
        try:
            if login.get("admin") is not True or self._admin_cookie is None:
                raise WebsiteError("The website did not issue an administrator session cookie.")
            result = self.desktop_auth_check()
            if result.get("authenticated") is not True or result.get("role") != "admin":
                raise WebsiteError("The website did not confirm administrator access.")
            return result
        except Exception:
            self.clear_session()
            raise

    def logout_admin(self) -> None:
        try:
            if self._admin_cookie is not None and self._admin_origin == self.base_url:
                if self._admin_cookie.name == OWNER_COOKIE:
                    self._request("PUT", "/api/owner/admin", json={"active": False})
                else:
                    self._request("POST", "/api/admin/logout")
        finally:
            self.clear_session()

    def _request(self, method: str, path: str, *, capture_admin_cookie: bool = False, capture_owner_cookie: bool = False, **options) -> dict[str, Any]:
        origin = self.base_url
        endpoint = urlsplit(origin)
        if endpoint.scheme != "https" and endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise WebsiteError("Use HTTPS for remote website connections.")
        headers = {"Accept": "application/json"}
        if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            headers["Origin"] = f"{endpoint.scheme}://{endpoint.netloc}"
            headers["X-IAGT-Owner-Intent"] = "1"
        cookies = {}
        cookie, token = self._admin_cookie, self.auth_token
        if cookie is not None and self._admin_origin == origin and endpoint.scheme == "https" and not cookie.is_expired():
            cookies[cookie.name] = cookie.value
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with requests.request(
                method, origin + path, headers=headers, cookies=cookies,
                allow_redirects=False, timeout=options.pop("timeout", self.timeout), stream=True,
                # Explicit credentials are already in headers and cookies. An
                # auth callable prevents Requests from sourcing ambient netrc.
                auth=lambda prepared: prepared, **options,
            ) as response:
                status = response.status_code
                if 300 <= status < 400:
                    raise WebsiteError("Website redirect refused. Enter the final HTTPS website URL.", status)
                if status == 401:
                    raise WebsiteError("Website authorization failed (HTTP 401). Sign in as Admin and retry.", status)
                if status == 403:
                    raise WebsiteError("Website denied administrator access (HTTP 403). Verify the account permissions.", status)
                if not 200 <= status < 300:
                    raise WebsiteError(f"Website request failed (HTTP {status}).", status)
                body = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_PACK_BYTES:
                        raise WebsiteError("Website response exceeded the size limit.")
                try:
                    result = json.loads(body)
                except ValueError:
                    raise WebsiteError("Website did not return valid JSON.") from None
                if not isinstance(result, dict):
                    raise WebsiteError("Website did not return a JSON object.")
                if capture_admin_cookie or capture_owner_cookie:
                    expected_cookie = OWNER_COOKIE if capture_owner_cookie else ADMIN_COOKIE
                    cookie = next((cookie for cookie in response.cookies if cookie.name == expected_cookie
                                   and cookie.value and not cookie.is_expired()), None)
                    if cookie is not None:
                        self._admin_cookie = cookie
                        self._admin_origin = origin
                return result
        except requests.exceptions.SSLError:
            raise WebsiteError("Website HTTPS certificate verification failed. Verify the URL and certificate.") from None
        except requests.exceptions.Timeout:
            raise WebsiteError("Website request timed out. Check the connection and retry.") from None
        except requests.exceptions.RequestException:
            raise WebsiteError("Could not reach the website. Check the URL and your network connection.") from None

    def _get_json(self, path: str) -> dict[str, Any]:
        return self._request("GET", path)

    def test_connection(self) -> dict[str, Any]:
        return self._get_json("/api/health")

    def desktop_health(self) -> dict[str, Any]:
        return self._get_json("/api/desktop/health")

    def admin_session(self) -> dict[str, Any]:
        return self._get_json("/api/admin/session")

    def desktop_auth_check(self) -> dict[str, Any]:
        return self._get_json("/api/desktop/auth/check")

    def sync_status(self, novel_id: str = "") -> dict[str, Any]:
        suffix = f"?novel_id={quote(novel_id)}" if novel_id else ""
        return self._get_json(f"/api/desktop/sync/status{suffix}")

    def import_history(self, novel_id: str = "", limit: int = 20) -> dict[str, Any]:
        params = f"?limit={int(limit)}"
        if novel_id:
            params += f"&novel_id={quote(novel_id)}"
        return self._get_json(f"/api/desktop/import-history{params}")

    def preview_content_pack(
        self,
        pack_path: Path,
        novel_id: str = "",
        content_type: str = "",
        novel_title: str = "",
        progress: Any | None = None,
        expected_sha256: str = "",
    ) -> dict[str, Any]:
        return self._upload_pack(
            "/api/desktop/import/preview-pack",
            pack_path,
            novel_id=novel_id,
            content_type=content_type,
            novel_title=novel_title,
            progress=progress,
            expected_sha256=expected_sha256,
        )

    def execute_content_pack(
        self,
        pack_path: Path,
        novel_id: str = "",
        content_type: str = "",
        novel_title: str = "",
        overwrite_existing: bool = False,
        dry_run: bool = False,
        progress: Any | None = None,
        expected_sha256: str = "",
    ) -> dict[str, Any]:
        return self._upload_pack(
            "/api/desktop/import/execute-pack",
            pack_path,
            novel_id=novel_id,
            content_type=content_type,
            novel_title=novel_title,
            overwrite_existing=overwrite_existing,
            dry_run=dry_run,
            progress=progress,
            expected_sha256=expected_sha256,
        )

    def preview_recovery_pack(self, novel_id: str, pack_path: Path) -> dict[str, Any]:
        with pack_path.open("rb") as handle:
            reader = ProgressReader(handle, pack_path.stat().st_size)
            return self._request("POST", f"/api/novels/{quote(novel_id)}/recovery/preview",
                                 files={"files": (pack_path.name, reader, "application/zip")},
                                 timeout=max(self.timeout, 60))

    def apply_recovery_import(self, novel_id: str, job_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/novels/{quote(novel_id)}/recovery/import/{quote(job_id)}")

    def novel_url(self, novel_id: str) -> str:
        return f"{self.base_url.rstrip('/')}/#/novel/{quote(novel_id)}"

    def _upload_pack(
        self,
        path: str,
        pack_path: Path,
        **params: Any,
    ) -> dict[str, Any]:
        pack_path = Path(pack_path)
        query = urlencode({key: value for key, value in params.items() if key not in {"progress", "expected_sha256"} and value not in {None, ""}})
        if query:
            path += f"?{query}"
        progress = params.get("progress")
        with pack_path.open("rb") as handle:
            reader = ProgressReader(handle, pack_path.stat().st_size, progress, params.get("expected_sha256", ""))
            result = self._request("POST", path, files={"files": (pack_path.name, reader, "application/zip")},
                                   timeout=max(self.timeout, 120))
        if progress:
            progress(100)
        return result


class ProgressReader:
    def __init__(self, handle: Any, total: int, callback: Any | None = None, expected_sha256: str = "") -> None:
        self.handle = handle
        self.total = max(1, total)
        self.callback = callback
        self.sent = 0
        self.expected_sha256 = expected_sha256

    def read(self, size: int = -1) -> bytes:
        chunk = self.handle.read(MAX_PACK_BYTES + 1 if size == -1 else size)
        if self.sent + len(chunk) > MAX_PACK_BYTES:
            raise ValueError("Pack exceeds the 64 MiB transfer limit.")
        # requests reads each multipart file in one call before sending.
        if self.expected_sha256 and (size != -1 or hashlib.sha256(chunk).hexdigest() != self.expected_sha256):
            raise ValueError("Pack changed before transfer. Preview the current pack again.")
        self.sent += len(chunk)
        if self.callback:
            self.callback(min(99, round(self.sent / self.total * 100)))
        return chunk

    def __len__(self) -> int:
        return self.total


def quote(value: str) -> str:
    from urllib.parse import quote as url_quote

    return url_quote(str(value), safe="")


def urlencode(values: dict[str, Any]) -> str:
    from urllib.parse import urlencode as url_encode

    return url_encode(values)
