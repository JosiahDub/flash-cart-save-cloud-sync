"""Zero-dependency WebDAV client and reusable WebDAV save destination.

Supports:
- Any WebDAV retro save endpoint (including 1Retro WebDAV, RomM WebDAV, Nextcloud, etc.)
- Bidirectional 3-way sync with automatic save format conversion (EverDrive <-> RetroArch/MiSTer/Mupen/Native)
- Verified pre-overwrite local SD card backups and atomic writes
"""

from __future__ import annotations

import base64
import logging
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .. import __version__
from ..backups import atomic_write_verified
from ..converters import (
    convert_from_everdrive,
    convert_to_everdrive,
    detect_n64_chip,
)
from ..everdrive import (
    DetectedCart,
    DiscoveredSave,
    RomMatch,
    matches_patterns,
    normalize_stem,
    preferred_everdrive_extension,
    sha256_bytes,
)
from .base import SaveDestination, SyncAction, SyncContext, SyncReport, SyncStateStore

logger = logging.getLogger(__name__)


class WebDavError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"WebDAV HTTP {status}: {message}")
        self.status = status


@dataclass
class RemoteWebDavFile:
    rel_path: str
    size: int | None = None
    etag: str | None = None
    is_dir: bool = False


class WebDavClient:
    """Minimal RFC 4918 WebDAV client built purely on Python's urllib."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        token: str = "",
        timeout_seconds: int = 30,
    ) -> None:
        url = base_url.strip().rstrip("/")
        if url and "://" not in url:
            url = f"https://{url}"
        self.base_url = url
        self.username = username
        self.password = password
        self.token = token
        self.timeout_seconds = timeout_seconds
        self.user_agent = f"everdrive-sgm-sync/{__version__}"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": self.user_agent}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif self.username or self.password:
            creds = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        if extra:
            headers.update(extra)
        return headers

    def _url(self, rel_path: str) -> str:
        clean = rel_path.strip("/")
        if not clean:
            return f"{self.base_url}/"
        encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in clean.split("/"))
        return f"{self.base_url}/{encoded}"

    def _request(
        self,
        method: str,
        rel_path: str,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        url = self._url(rel_path)
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(extra_headers),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read()
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                err_body = exc.read()
            except OSError:
                pass
            raise WebDavError(exc.code, f"{exc.reason} {err_body.decode('utf-8', errors='replace')[:200]}") from exc
        except urllib.error.URLError as exc:
            raise WebDavError(0, f"connection error: {exc.reason}") from exc

    def ensure_dir(self, rel_dir: str) -> None:
        clean = rel_dir.strip("/")
        if not clean:
            return
        parts = clean.split("/")
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            try:
                self._request("MKCOL", cur)
            except WebDavError as exc:
                # 405 Method Not Allowed / 301 / 409 already exists
                if exc.status not in (405, 301, 409):
                    raise

    def get_file(self, rel_path: str) -> bytes | None:
        try:
            _, _, data = self._request("GET", rel_path)
            return data
        except WebDavError as exc:
            if exc.status == 404:
                return None
            raise

    def put_file(self, rel_path: str, data: bytes) -> None:
        parent = "/".join(rel_path.strip("/").split("/")[:-1])
        if parent:
            self.ensure_dir(parent)
        self._request("PUT", rel_path, body=data, extra_headers={"Content-Type": "application/octet-stream"})

    def list_dir(self, rel_dir: str = "", depth: str = "1") -> list[RemoteWebDavFile]:
        propfind_body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:"><d:prop>'
            "<d:resourcetype/><d:getcontentlength/><d:getetag/>"
            "</d:prop></d:propfind>"
        ).encode("utf-8")
        try:
            _, _, raw = self._request(
                "PROPFIND",
                rel_dir,
                body=propfind_body,
                extra_headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"},
            )
        except WebDavError as exc:
            if exc.status == 404:
                return []
            raise

        base_path = urllib.parse.urlparse(self.base_url).path.rstrip("/")
        req_prefix = f"{base_path}/{rel_dir.strip('/')}".rstrip("/") if rel_dir.strip("/") else base_path

        items: list[RemoteWebDavFile] = []
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return []

        for response in root.findall(".//{DAV:}response"):
            href_el = response.find("{DAV:}href")
            if href_el is None or not href_el.text:
                continue
            href_path = urllib.parse.unquote(urllib.parse.urlparse(href_el.text).path).rstrip("/")
            if href_path == req_prefix:
                continue
            if base_path and href_path.startswith(base_path + "/"):
                rel = href_path[len(base_path) + 1 :]
            else:
                rel = href_path.lstrip("/")

            is_dir = response.find(".//{DAV:}collection") is not None
            len_el = response.find(".//{DAV:}getcontentlength")
            etag_el = response.find(".//{DAV:}getetag")
            size = int(len_el.text) if (len_el is not None and len_el.text and len_el.text.isdigit()) else None
            etag = etag_el.text.strip('"') if (etag_el is not None and etag_el.text) else None
            items.append(RemoteWebDavFile(rel_path=rel, size=size, etag=etag, is_dir=is_dir))
        return items


class WebDavDestination(SaveDestination):
    """Bidirectional 3-way save sync over WebDAV with format conversion and pre-overwrite backups."""

    def __init__(self, dest_cfg, global_cfg, client: WebDavClient | None = None) -> None:
        super().__init__(dest_cfg, global_cfg)
        self._injected_client = client

    def _client(self) -> WebDavClient:
        if self._injected_client is not None:
            return self._injected_client
        return WebDavClient(
            base_url=self.dest_cfg.normalized_url,
            username=self.dest_cfg.username or self.dest_cfg.email,
            password=self.dest_cfg.password or self.dest_cfg.app_password,
            token=self.dest_cfg.token,
            timeout_seconds=self.dest_cfg.timeout_seconds,
        )

    def _remote_dir_for_system(self, system_slug: str) -> str:
        root = self.dest_cfg.remote_root.strip("/")
        if root:
            return f"{root}/{system_slug}"
        return f"saves/{system_slug}"

    def sync(
        self,
        card_root: Path,
        carts: list[DetectedCart],
        saves: list[DiscoveredSave],
        rom_indexes: dict[str, dict[str, RomMatch]],
        ctx: SyncContext,
    ) -> SyncReport:
        dav = self._client()
        dcfg = self.dest_cfg
        save_format = dcfg.effective_save_format
        report = SyncReport(
            card_root=str(card_root),
            destination_name=self.name,
            destination_type=self.dest_type,
            carts_detected=[c.profile.display_name for c in carts],
            dry_run=ctx.cfg.dry_run,
        )
        if not carts:
            return report

        allowed = {s.lower() for s in dcfg.systems} if dcfg.systems else set()
        synced_remote_paths: set[str] = set()
        synced_stems_by_cart: dict[str, set[str]] = {c.profile.cart_id: set() for c in carts}

        # --- Pass 1: Local EverDrive saves -> WebDAV ---
        for save in saves:
            if allowed and save.system_slug.lower() not in allowed:
                continue
            synced_stems_by_cart.setdefault(save.cart.profile.cart_id, set()).add(normalize_stem(save.game_stem))
            try:
                local_raw = save.path.read_bytes()
                rtc_footer = (
                    ctx.rtc_store.load_footer(self.name, save.system_slug, save.game_stem)
                    if dcfg.preserve_rtc_footer
                    else None
                )
                probe_conv = convert_from_everdrive(
                    local_raw,
                    save.path.name,
                    save.system_slug,
                    target_format=save_format,
                    preserved_rtc_footer=rtc_footer,
                )
                remote_rel = f"{self._remote_dir_for_system(save.system_slug)}/{probe_conv.filename}"
                synced_remote_paths.add(remote_rel.lower())

                remote_bytes = dav.get_file(remote_rel)

                # Re-convert with existing remote RetroArch .srm if merging N64 slots
                if remote_bytes is not None and save.system_slug == "n64" and save_format == "retroarch":
                    converted_out = convert_from_everdrive(
                        local_raw,
                        save.path.name,
                        save.system_slug,
                        target_format=save_format,
                        existing_target_bytes=remote_bytes,
                        preserved_rtc_footer=rtc_footer,
                    )
                else:
                    converted_out = probe_conv

                state_key = SyncStateStore.key_for(
                    save.game_stem, dcfg.slot_name, save.system_slug, destination_name=self.name
                )
                baseline = ctx.state.get(state_key)
                base_local = (baseline.get("local_sha256") or baseline.get("sha256")) if baseline else None
                base_remote = baseline.get("remote_sha256") if baseline else None

                local_sha = save.sha256
                remote_sha = sha256_bytes(remote_bytes) if remote_bytes is not None else None
                out_sha = sha256_bytes(converted_out.data)

                # Case 1: Not on remote yet -> Upload
                if remote_bytes is None:
                    if ctx.cfg.dry_run:
                        report.uploaded += 1
                        if converted_out.converted:
                            report.conversions += 1
                        report.actions.append(
                            SyncAction(
                                "uploaded",
                                save.rel_path,
                                save.system_slug,
                                f"-> {remote_rel} (dry-run){'; ' + converted_out.note if converted_out.note else ''}",
                                converted=converted_out.converted,
                                destination=self.name,
                            )
                        )
                        continue
                    dav.put_file(remote_rel, converted_out.data)
                    ctx.state.put(
                        state_key,
                        local_sha256=local_sha,
                        remote_sha256=out_sha,
                        slot_name=dcfg.slot_name,
                        system_slug=save.system_slug,
                        rel_path=save.rel_path,
                        destination_name=self.name,
                    )
                    report.uploaded += 1
                    if converted_out.converted:
                        report.conversions += 1
                    report.actions.append(
                        SyncAction(
                            "uploaded",
                            save.rel_path,
                            save.system_slug,
                            f"-> {remote_rel}{'; ' + converted_out.note if converted_out.note else ''}",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                    continue

                # Case 2: Converted bytes match remote -> Up to date
                if out_sha == remote_sha:
                    if not ctx.cfg.dry_run:
                        ctx.state.put(
                            state_key,
                            local_sha256=local_sha,
                            remote_sha256=remote_sha,
                            slot_name=dcfg.slot_name,
                            system_slug=save.system_slug,
                            rel_path=save.rel_path,
                            destination_name=self.name,
                        )
                    report.up_to_date += 1
                    report.actions.append(
                        SyncAction("up_to_date", save.rel_path, save.system_slug, "matches remote", destination=self.name)
                    )
                    continue

                # Case 3: Force upload OR only local changed since baseline -> Upload
                if dcfg.force_upload or (base_remote == remote_sha and base_local != local_sha):
                    if ctx.cfg.dry_run:
                        report.uploaded += 1
                        if converted_out.converted:
                            report.conversions += 1
                        report.actions.append(
                            SyncAction(
                                "uploaded",
                                save.rel_path,
                                save.system_slug,
                                f"local newer -> {remote_rel} (dry-run)",
                                converted=converted_out.converted,
                                destination=self.name,
                            )
                        )
                        continue
                    dav.put_file(remote_rel, converted_out.data)
                    ctx.state.put(
                        state_key,
                        local_sha256=local_sha,
                        remote_sha256=out_sha,
                        slot_name=dcfg.slot_name,
                        system_slug=save.system_slug,
                        rel_path=save.rel_path,
                        destination_name=self.name,
                    )
                    report.uploaded += 1
                    if converted_out.converted:
                        report.conversions += 1
                    report.actions.append(
                        SyncAction(
                            "uploaded",
                            save.rel_path,
                            save.system_slug,
                            f"updated {remote_rel}{'; ' + converted_out.note if converted_out.note else ''}",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                    continue

                # Case 4: Only remote changed since baseline -> Backup local, convert to EverDrive, & write
                if dcfg.bidirectional and base_local == local_sha and base_remote != remote_sha:
                    self._apply_remote_to_sd(
                        remote_bytes=remote_bytes,
                        remote_rel=remote_rel,
                        save=save,
                        save_format=save_format,
                        card_root=card_root,
                        state_key=state_key,
                        ctx=ctx,
                        report=report,
                        reason="webdav-cloud-update",
                    )
                    continue

                # Case 5: Conflict
                policy = dcfg.conflict_policy.lower()
                if ctx.cfg.dry_run:
                    report.conflicts += 1
                    report.actions.append(
                        SyncAction(
                            "conflict",
                            save.rel_path,
                            save.system_slug,
                            f"local != remote (policy={policy}, dry-run)",
                            destination=self.name,
                        )
                    )
                    continue

                if policy == "keep_local":
                    dav.put_file(remote_rel, converted_out.data)
                    ctx.state.put(
                        state_key,
                        local_sha256=local_sha,
                        remote_sha256=out_sha,
                        slot_name=dcfg.slot_name,
                        system_slug=save.system_slug,
                        rel_path=save.rel_path,
                        destination_name=self.name,
                    )
                    report.uploaded += 1
                    if converted_out.converted:
                        report.conversions += 1
                    report.actions.append(
                        SyncAction(
                            "uploaded",
                            save.rel_path,
                            save.system_slug,
                            "conflict resolved: keep_local",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                elif policy in ("keep_cloud", "backup_and_pull"):
                    self._apply_remote_to_sd(
                        remote_bytes=remote_bytes,
                        remote_rel=remote_rel,
                        save=save,
                        save_format=save_format,
                        card_root=card_root,
                        state_key=state_key,
                        ctx=ctx,
                        report=report,
                        reason=f"webdav-conflict-{policy}",
                    )
                else:
                    report.conflicts += 1
                    report.actions.append(
                        SyncAction(
                            "conflict",
                            save.rel_path,
                            save.system_slug,
                            f"diverged from {remote_rel}; SD card untouched (policy=report)",
                            destination=self.name,
                        )
                    )

            except Exception as exc:
                report.errors += 1
                report.actions.append(
                    SyncAction("error", save.rel_path, save.system_slug, str(exc), destination=self.name)
                )
                logger.exception("WebDAV sync error for %s", save.rel_path)

        # --- Pass 2: Restore remote-only saves back to SD card ---
        if dcfg.bidirectional and dcfg.restore_missing_saves:
            self._restore_missing_from_webdav(
                dav=dav,
                carts=carts,
                rom_indexes=rom_indexes,
                synced_remote_paths=synced_remote_paths,
                synced_stems_by_cart=synced_stems_by_cart,
                allowed=allowed,
                ctx=ctx,
                report=report,
            )

        return report

    def _apply_remote_to_sd(
        self,
        remote_bytes: bytes,
        remote_rel: str,
        save: DiscoveredSave,
        save_format: str,
        card_root: Path,
        state_key: str,
        ctx: SyncContext,
        report: SyncReport,
        reason: str,
    ) -> None:
        preferred_chip = detect_n64_chip(save.path.name, save.path.read_bytes()) if save.system_slug == "n64" else None
        converted_in = convert_to_everdrive(
            remote_bytes,
            Path(remote_rel).name,
            save.system_slug,
            source_format=save_format,
            preferred_ext=save.path.suffix.lower(),
            preferred_n64_chip=preferred_chip,
        )
        if ctx.cfg.dry_run:
            report.downloaded += 1
            report.backups_created += 1
            if converted_in.converted:
                report.conversions += 1
            report.actions.append(
                SyncAction(
                    "downloaded",
                    save.rel_path,
                    save.system_slug,
                    f"<- {remote_rel} (dry-run){'; ' + converted_in.note if converted_in.note else ''}",
                    converted=converted_in.converted,
                    destination=self.name,
                )
            )
            return

        backup_entry = ctx.backups.create_backup(
            source_file=save.path,
            card_root=card_root,
            cart_id=save.cart.profile.cart_id,
            reason=reason,
            snapshot_id=ctx.snapshot_id,
        )
        report.backups_created += 1

        written_sha = atomic_write_verified(save.path, converted_in.data, verify=ctx.cfg.verify_writes)
        if converted_in.stripped_rtc_footer and self.dest_cfg.preserve_rtc_footer:
            ctx.rtc_store.save_footer(self.name, save.system_slug, save.game_stem, converted_in.stripped_rtc_footer)

        ctx.state.put(
            state_key,
            local_sha256=written_sha,
            remote_sha256=sha256_bytes(remote_bytes),
            slot_name=self.dest_cfg.slot_name,
            system_slug=save.system_slug,
            rel_path=save.rel_path,
            destination_name=self.name,
        )
        report.downloaded += 1
        if converted_in.converted:
            report.conversions += 1
        report.actions.append(
            SyncAction(
                "downloaded",
                save.rel_path,
                save.system_slug,
                f"pulled {remote_rel}{'; ' + converted_in.note if converted_in.note else ''}",
                backup_path=str(backup_entry.backup_path),
                converted=converted_in.converted,
                destination=self.name,
            )
        )

    def _restore_missing_from_webdav(
        self,
        dav: WebDavClient,
        carts: list[DetectedCart],
        rom_indexes: dict[str, dict[str, RomMatch]],
        synced_remote_paths: set[str],
        synced_stems_by_cart: dict[str, set[str]],
        allowed: set[str],
        ctx: SyncContext,
        report: SyncReport,
    ) -> None:
        dcfg = self.dest_cfg
        save_format = dcfg.effective_save_format

        for cart in carts:
            systems_to_check = [cart.profile.system_slug]
            if cart.profile.cart_id == "mega-everdrive":
                systems_to_check.extend(["master-system", "game-gear", "sega-cd", "sega-32x"])

            rom_index = rom_indexes.get(cart.profile.cart_id, {})

            for system_slug in systems_to_check:
                if allowed and system_slug not in allowed:
                    continue
                remote_dir = self._remote_dir_for_system(system_slug)
                try:
                    entries = dav.list_dir(remote_dir, depth="1")
                except WebDavError as exc:
                    logger.warning("Could not list WebDAV dir %s: %s", remote_dir, exc)
                    continue

                for item in entries:
                    if item.is_dir or item.rel_path.lower() in synced_remote_paths:
                        continue
                    remote_name = Path(item.rel_path).name
                    stem = Path(remote_name).stem
                    norm_stem = normalize_stem(stem)
                    if norm_stem in synced_stems_by_cart.get(cart.profile.cart_id, set()):
                        continue

                    matched_rom = rom_index.get(norm_stem)
                    if dcfg.restore_only_for_present_roms and matched_rom is None:
                        continue

                    target_stem = matched_rom.stem if matched_rom else stem
                    try:
                        remote_bytes = dav.get_file(item.rel_path)
                        if remote_bytes is None:
                            continue
                        converted_in = convert_to_everdrive(
                            remote_bytes,
                            remote_name,
                            system_slug,
                            source_format=save_format,
                        )
                        ext = preferred_everdrive_extension(
                            cart,
                            system_slug,
                            payload_size=len(converted_in.data),
                        )
                        if system_slug == "n64" and converted_in.converted and Path(converted_in.filename).suffix:
                            ext = Path(converted_in.filename).suffix.lower()

                        target_path = cart.primary_save_dir / f"{target_stem}{ext}"
                        rel_path = target_path.relative_to(cart.card_root).as_posix()
                        if not matches_patterns(
                            rel_path,
                            target_path.name,
                            include_patterns=ctx.cfg.include_patterns,
                            exclude_patterns=ctx.cfg.exclude_patterns,
                            pattern_regex=ctx.cfg.pattern_regex,
                        ):
                            continue
                        if target_path.exists():
                            continue

                        if ctx.cfg.dry_run:
                            report.restored += 1
                            if converted_in.converted:
                                report.conversions += 1
                            report.actions.append(
                                SyncAction(
                                    "restored",
                                    rel_path,
                                    system_slug,
                                    f"<- {item.rel_path} (dry-run)",
                                    converted=converted_in.converted,
                                    destination=self.name,
                                )
                            )
                            continue

                        written_sha = atomic_write_verified(
                            target_path, converted_in.data, verify=ctx.cfg.verify_writes
                        )
                        if converted_in.stripped_rtc_footer and dcfg.preserve_rtc_footer:
                            ctx.rtc_store.save_footer(
                                self.name, system_slug, target_stem, converted_in.stripped_rtc_footer
                            )

                        state_key = SyncStateStore.key_for(
                            target_stem, dcfg.slot_name, system_slug, destination_name=self.name
                        )
                        ctx.state.put(
                            state_key,
                            local_sha256=written_sha,
                            remote_sha256=sha256_bytes(remote_bytes),
                            slot_name=dcfg.slot_name,
                            system_slug=system_slug,
                            rel_path=rel_path,
                            destination_name=self.name,
                        )
                        synced_stems_by_cart.setdefault(cart.profile.cart_id, set()).add(norm_stem)
                        report.restored += 1
                        if converted_in.converted:
                            report.conversions += 1
                        report.actions.append(
                            SyncAction(
                                "restored",
                                rel_path,
                                system_slug,
                                f"restored from {item.rel_path}{'; ' + converted_in.note if converted_in.note else ''}",
                                converted=converted_in.converted,
                                destination=self.name,
                            )
                        )
                    except Exception as exc:
                        report.errors += 1
                        report.actions.append(
                            SyncAction("error", item.rel_path, system_slug, str(exc), destination=self.name)
                        )
                        logger.exception("WebDAV restore error for %s", item.rel_path)
