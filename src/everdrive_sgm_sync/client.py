"""Zero-dependency HTTP client for the RetroSaveManager / SGM-Helper API.

Implements the exact compatibility routes documented in joeblack2k/RetroSaveManager
and joeblack2k/SGM-Helper:
- POST /auth/token/app-password (app-password exchange & auto-provision)
- GET  /auth/app-passwords/auto-enroll
- GET  /auth/me
- GET  /rom/lookup
- GET  /save/latest
- GET  /saves
- POST /saves (multipart upload)
- GET  /saves/download
- GET  /conflicts/check
- POST /conflicts/report (multipart)
"""

from __future__ import annotations

import json
import mimetypes
import platform
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str, body: str = "") -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


@dataclass
class LatestSaveResponse:
    exists: bool
    sha256: str | None = None
    version: int | None = None
    save_id: str | None = None


@dataclass
class RomLookupResult:
    sha1: str | None = None
    md5: str | None = None


@dataclass
class UploadSaveResult:
    save_id: str | None = None
    sha256: str | None = None
    version: int | None = None


@dataclass
class CloudSaveSummary:
    save_id: str
    filename: str
    display_title: str
    system_slug: str
    sha256: str | None = None
    version: int | None = None
    file_size: int | None = None
    rom_sha1: str | None = None
    rom_md5: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ConflictCheckResult:
    exists: bool
    conflict_id: str | None = None
    cloud_sha256: str | None = None
    cloud_version: int | None = None
    cloud_save_id: str | None = None


def _encode_multipart(
    fields: list[tuple[str, str]],
    file_field: tuple[str, str, bytes],
) -> tuple[bytes, str]:
    boundary = f"----EverDriveSGMSync{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for key, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")

    field_name, filename, content = file_field
    safe_filename = filename.replace('"', "_")
    content_type = mimetypes.guess_type(safe_filename)[0] or "application/octet-stream"
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_filename}"\r\n'.encode("utf-8")
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    chunks.append(content)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))

    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _runtime_target_pairs(
    runtime_profile: str | None,
    emulator_profile: str = "everdrive",
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if runtime_profile:
        pairs.append(("runtimeProfile", runtime_profile))
        pairs.append(("runtime_profile", runtime_profile))
    if emulator_profile:
        pairs.append(("emulatorProfile", emulator_profile))
        pairs.append(("emulator_profile", emulator_profile))
    return pairs


class RetroSaveManagerClient:
    def __init__(
        self,
        base_url: str,
        route_prefix: str = "",
        token: str | None = None,
        app_password: str | None = None,
        timeout_seconds: int = 30,
    ) -> None:
        url = base_url.strip().rstrip("/")
        if url and "://" not in url:
            url = f"http://{url}"
        self.base_url = url
        prefix = route_prefix.strip().rstrip("/")
        if prefix == "/":
            prefix = ""
        elif prefix and not prefix.startswith("/"):
            prefix = f"/{prefix}"
        self.route_prefix = prefix
        self.token = token.strip() if token else None
        self.app_password = app_password.strip() if app_password else None
        self.timeout_seconds = timeout_seconds
        self.user_agent = f"everdrive-sgm-sync/{__version__} SGM-Helper"

    def _url(self, path: str, query: list[tuple[str, str]] | None = None) -> str:
        norm = path if path.startswith("/") else f"/{path}"
        full = f"{self.base_url}{self.route_prefix}{norm}"
        if query:
            full = f"{full}?{urllib.parse.urlencode(query)}"
        return full

    def _headers(self, extra: dict[str, str] | None = None, csrf: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.app_password:
            headers["X-RSM-App-Password"] = self.app_password
        if csrf:
            headers["X-CSRF-Protection"] = "1"
        if extra:
            headers.update(extra)
        return headers

    def _request_raw(
        self,
        method: str,
        path: str,
        query: list[tuple[str, str]] | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        csrf: bool = False,
    ) -> bytes:
        url = self._url(path, query=query)
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(extra=headers, csrf=csrf),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
            except OSError:
                pass
            raise ApiError(exc.code, exc.reason or "request failed", body=err_body) from exc
        except urllib.error.URLError as exc:
            raise ApiError(0, f"connection error: {exc.reason}") from exc

    def _request_json(
        self,
        method: str,
        path: str,
        query: list[tuple[str, str]] | None = None,
        json_body: dict[str, Any] | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        csrf: bool = False,
    ) -> dict[str, Any]:
        req_headers = dict(headers or {})
        payload = body
        if json_body is not None:
            payload = json.dumps(json_body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        raw = self._request_raw(
            method,
            path,
            query=query,
            body=payload,
            headers=req_headers,
            csrf=csrf,
        )
        if not raw.strip():
            return {}
        return json.loads(raw.decode("utf-8"))

    # --- Auth ---

    def auth_me(self) -> dict[str, Any]:
        return self._request_json("GET", "/auth/me")

    def login_app_password(self, email: str, app_password: str) -> str:
        data = self._request_json(
            "POST",
            "/auth/token/app-password",
            json_body={"email": email, "appPassword": app_password},
            csrf=True,
        )
        token = data.get("token") or data.get("plainTextKey") or data.get("plainTextToken") or ""
        if not token:
            raise ApiError(500, "Backend returned no token from /auth/token/app-password")
        self.token = str(token)
        return self.token

    def try_auto_enroll(self, device_name: str, device_type: str, fingerprint: str, systems: list[str]) -> str | None:
        """Attempt SGM-Helper auto-enroll when the backend 'Add helper' gate is open."""
        try:
            status = self._request_json("GET", "/auth/app-passwords/auto-enroll")
        except ApiError:
            return None
        if not status.get("active"):
            return None

        payload = {
            "name": device_name,
            "deviceType": device_type,
            "fingerprint": fingerprint,
            "hostname": socket.gethostname(),
            "helperName": "everdrive-sgm-sync",
            "helperVersion": __version__,
            "platform": platform.system().lower(),
            "systems": systems,
        }
        data = self._request_json("POST", "/auth/token/app-password", json_body=payload, csrf=True)
        token = data.get("token") or data.get("plainTextKey") or data.get("plainTextToken") or ""
        if token:
            self.token = str(token)
            return self.token
        return None

    # --- ROM & Save Operations ---

    def lookup_rom(self, filename_stem: str) -> RomLookupResult:
        try:
            data = self._request_json("GET", "/rom/lookup", query=[("filenameStem", filename_stem)])
        except ApiError:
            return RomLookupResult()
        rom = data.get("rom") or {}
        if not isinstance(rom, dict):
            return RomLookupResult()
        return RomLookupResult(sha1=rom.get("sha1"), md5=rom.get("md5"))

    def latest_save(
        self,
        rom_sha1: str,
        slot_name: str,
        device_type: str,
        fingerprint: str,
        runtime_profile: str | None = None,
        filename: str | None = None,
        system_slug: str | None = None,
        display_title: str | None = None,
    ) -> LatestSaveResponse:
        query: list[tuple[str, str]] = [
            ("romSha1", rom_sha1),
            ("slotName", slot_name),
            ("device_type", device_type),
            ("fingerprint", fingerprint),
        ]
        query.extend(_runtime_target_pairs(runtime_profile))
        if filename:
            query.append(("filename", filename))
        if system_slug:
            query.append(("system", system_slug))
        if display_title:
            query.append(("displayTitle", display_title))

        data = self._request_json("GET", "/save/latest", query=query)
        return LatestSaveResponse(
            exists=bool(data.get("exists", False)),
            sha256=data.get("sha256"),
            version=data.get("version"),
            save_id=data.get("id"),
        )

    def upload_save(
        self,
        filename: str,
        content: bytes,
        rom_sha1: str,
        slot_name: str,
        device_type: str,
        fingerprint: str,
        rom_md5: str | None = None,
        system_slug: str | None = None,
        runtime_profile: str | None = None,
    ) -> UploadSaveResult:
        fields: list[tuple[str, str]] = [
            ("rom_sha1", rom_sha1),
            ("slotName", slot_name),
            ("device_type", device_type),
            ("fingerprint", fingerprint),
        ]
        if rom_md5:
            fields.append(("rom_md5", rom_md5))
        if self.app_password:
            fields.append(("app_password", self.app_password))
        if system_slug:
            fields.append(("system", system_slug))
        fields.extend(_runtime_target_pairs(runtime_profile))

        body, content_type = _encode_multipart(fields, ("file", filename, content))
        data = self._request_json(
            "POST",
            "/saves",
            body=body,
            headers={"Content-Type": content_type},
            csrf=True,
        )
        save_obj = data.get("save") if isinstance(data.get("save"), dict) else data
        return UploadSaveResult(
            save_id=save_obj.get("id") if isinstance(save_obj, dict) else None,
            sha256=save_obj.get("sha256") if isinstance(save_obj, dict) else None,
            version=save_obj.get("version") if isinstance(save_obj, dict) else None,
        )

    def list_saves(self, limit: int = 200, offset: int = 0) -> tuple[list[CloudSaveSummary], int]:
        data = self._request_json("GET", "/saves", query=[("limit", str(limit)), ("offset", str(offset))])
        raw_saves = data.get("saves") or []
        total = int(data.get("total", len(raw_saves)))
        items: list[CloudSaveSummary] = []
        for entry in raw_saves:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            game = entry.get("game") if isinstance(entry.get("game"), dict) else {}
            sys_obj = game.get("system") if isinstance(game.get("system"), dict) else {}
            system_slug = (entry.get("systemSlug") or sys_obj.get("slug") or "").strip().lower()
            display_title = (
                entry.get("displayTitle")
                or game.get("displayTitle")
                or game.get("name")
                or entry.get("filename")
                or ""
            ).strip()
            items.append(
                CloudSaveSummary(
                    save_id=str(entry["id"]),
                    filename=str(entry.get("filename") or ""),
                    display_title=display_title,
                    system_slug=system_slug,
                    sha256=entry.get("sha256"),
                    version=entry.get("version"),
                    file_size=entry.get("fileSize") or entry.get("latestSizeBytes"),
                    rom_sha1=entry.get("romSha1"),
                    rom_md5=entry.get("romMd5"),
                    raw=entry,
                )
            )
        return items, total

    def list_all_saves(self, page_size: int = 200) -> list[CloudSaveSummary]:
        all_saves: list[CloudSaveSummary] = []
        offset = 0
        while True:
            page, total = self.list_saves(limit=page_size, offset=offset)
            all_saves.extend(page)
            offset += len(page)
            if not page or offset >= total:
                break
        return all_saves

    def download_save(
        self,
        save_id: str,
        device_type: str,
        fingerprint: str,
        runtime_profile: str | None = None,
    ) -> bytes:
        query: list[tuple[str, str]] = [
            ("id", save_id),
            ("device_type", device_type),
            ("fingerprint", fingerprint),
        ]
        query.extend(_runtime_target_pairs(runtime_profile))
        return self._request_raw("GET", "/saves/download", query=query, headers={"Accept": "*/*"})

    def conflict_check(
        self,
        rom_sha1: str,
        slot_name: str,
        device_type: str,
        fingerprint: str,
        runtime_profile: str | None = None,
    ) -> ConflictCheckResult:
        query: list[tuple[str, str]] = [
            ("romSha1", rom_sha1),
            ("slotName", slot_name),
            ("device_type", device_type),
            ("fingerprint", fingerprint),
        ]
        query.extend(_runtime_target_pairs(runtime_profile))
        data = self._request_json("GET", "/conflicts/check", query=query)
        return ConflictCheckResult(
            exists=bool(data.get("exists", False)),
            conflict_id=data.get("conflictId"),
            cloud_sha256=data.get("cloudSha256"),
            cloud_version=data.get("cloudVersion"),
            cloud_save_id=data.get("cloudSaveId"),
        )

    def conflict_report(
        self,
        filename: str,
        content: bytes,
        rom_sha1: str,
        slot_name: str,
        local_sha256: str,
        cloud_sha256: str,
        device_name: str,
        device_type: str,
        fingerprint: str,
        runtime_profile: str | None = None,
    ) -> str | None:
        fields: list[tuple[str, str]] = [
            ("romSha1", rom_sha1),
            ("slotName", slot_name),
            ("localSha256", local_sha256),
            ("cloudSha256", cloud_sha256),
            ("deviceName", device_name),
            ("device_type", device_type),
            ("fingerprint", fingerprint),
        ]
        if self.app_password:
            fields.append(("app_password", self.app_password))
        fields.extend(_runtime_target_pairs(runtime_profile))

        body, content_type = _encode_multipart(fields, ("file", filename, content))
        data = self._request_json(
            "POST",
            "/conflicts/report",
            body=body,
            headers={"Content-Type": content_type},
            csrf=True,
        )
        conflict_id = data.get("conflictId")
        return str(conflict_id) if conflict_id else None


def _auth_file_path(state_dir: Path, destination_name: str | None = None) -> Path:
    if not destination_name or destination_name == "default":
        return state_dir / "auth.json"
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in destination_name)
    return state_dir / f"auth.{safe}.json"


def save_auth_token(
    state_dir: Path,
    token: str,
    email: str = "",
    destination_name: str | None = None,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    auth_path = _auth_file_path(state_dir, destination_name)
    auth_path.write_text(
        json.dumps({"token": token, "email": email, "destination": destination_name or "default"}, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        auth_path.chmod(0o600)
    except OSError:
        pass
    return auth_path


def load_auth_token(state_dir: Path, destination_name: str | None = None) -> str | None:
    candidates = [_auth_file_path(state_dir, destination_name)]
    legacy = state_dir / "auth.json"
    if legacy not in candidates:
        candidates.append(legacy)
    for auth_path in candidates:
        if not auth_path.exists():
            continue
        try:
            data = json.loads(auth_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        token = data.get("token")
        if token:
            return str(token).strip()
    return None
