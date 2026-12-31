"""Bidirectional sync engine between EverDrive SD cards and RetroSaveManager / SGM-Helper."""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .backups import BackupManager, atomic_write_verified
from .client import ApiError, RetroSaveManagerClient, load_auth_token, save_auth_token
from .config import SyncConfig
from .everdrive import (
    DetectedCart,
    DiscoveredSave,
    RomMatch,
    matches_patterns,
    normalize_stem,
    preferred_everdrive_extension,
    runtime_profile_for_system,
    scan_everdrive_saves,
    sha256_bytes,
)

logger = logging.getLogger(__name__)


@dataclass
class SyncAction:
    action: str  # uploaded | downloaded | restored | conflict | up_to_date | skipped | error
    rel_path: str
    system_slug: str
    detail: str = ""
    backup_path: str | None = None


@dataclass
class SyncReport:
    card_root: str
    carts_detected: list[str] = field(default_factory=list)
    uploaded: int = 0
    downloaded: int = 0
    restored: int = 0
    conflicts: int = 0
    up_to_date: int = 0
    skipped: int = 0
    errors: int = 0
    backups_created: int = 0
    dry_run: bool = False
    actions: list[SyncAction] = field(default_factory=list)

    def summary_line(self) -> str:
        prefix = "[DRY-RUN] " if self.dry_run else ""
        carts = ", ".join(self.carts_detected) if self.carts_detected else "none"
        return (
            f"{prefix}EverDrive sync ({carts}): "
            f"{self.uploaded} uploaded, {self.downloaded} downloaded, "
            f"{self.restored} restored, {self.up_to_date} up-to-date, "
            f"{self.conflicts} conflicts, {self.backups_created} backups, "
            f"{self.skipped} skipped, {self.errors} errors"
        )


class SyncStateStore:
    """Persists per-save sync baselines so 3-way bidirectional sync can detect conflicts."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_path = state_dir / "sync_state.json"
        self._data: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            self._data = {}
            return
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            self._data = loaded if isinstance(loaded, dict) else {}
        except (OSError, json.JSONDecodeError):
            self._data = {}

    def save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    @staticmethod
    def key_for(rom_sha1: str, slot_name: str, system_slug: str) -> str:
        return f"{system_slug.lower()}:{rom_sha1.lower()}:{slot_name}"

    def get(self, key: str) -> dict[str, Any] | None:
        return self._data.get(key)

    def put(
        self,
        key: str,
        sha256: str,
        rom_sha1: str,
        slot_name: str,
        system_slug: str,
        save_id: str | None = None,
        version: int | None = None,
        rel_path: str = "",
    ) -> None:
        self._data[key] = {
            "sha256": sha256,
            "rom_sha1": rom_sha1,
            "slot_name": slot_name,
            "system_slug": system_slug,
            "save_id": save_id,
            "version": version,
            "rel_path": rel_path,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }


def build_client(cfg: SyncConfig, fingerprint: str) -> RetroSaveManagerClient:
    token = cfg.token.strip() or load_auth_token(cfg.state_dir) or ""
    client = RetroSaveManagerClient(
        base_url=cfg.normalized_server_url,
        route_prefix=cfg.normalized_route_prefix,
        token=token or None,
        app_password=cfg.app_password or None,
        timeout_seconds=cfg.timeout_seconds,
    )

    # Attempt SGM-Helper auto-enroll if we have no token and no app password
    if not client.token and not client.app_password:
        enrolled = client.try_auto_enroll(
            device_name=cfg.device_name,
            device_type=cfg.device_type,
            fingerprint=fingerprint,
            systems=cfg.systems or ["gameboy", "gba", "nes", "snes", "genesis", "n64"],
        )
        if enrolled:
            save_auth_token(cfg.state_dir, enrolled, email=cfg.email)
            logger.info("Auto-enrolled helper device with RetroSaveManager")
    return client


def _resolve_rom_hashes(
    save: DiscoveredSave,
    client: RetroSaveManagerClient,
    rom_hash_cache: dict[str, tuple[str, str]],
) -> tuple[str | None, str | None]:
    """Match SGM-Helper resolution order: backend /rom/lookup first, then local SD ROM hash."""
    cache_key = f"{save.system_slug}:{normalize_stem(save.game_stem)}"
    if cache_key in rom_hash_cache:
        return rom_hash_cache[cache_key]

    lookup = client.lookup_rom(save.game_stem)
    if lookup.sha1:
        rom_hash_cache[cache_key] = (lookup.sha1, lookup.md5 or "")
        return lookup.sha1, lookup.md5

    if save.rom is not None:
        sha1, md5 = save.rom.hashes()
        rom_hash_cache[cache_key] = (sha1, md5)
        return sha1, md5

    return None, None


def _download_with_backup(
    client: RetroSaveManagerClient,
    backups: BackupManager,
    cfg: SyncConfig,
    fingerprint: str,
    save_id: str,
    target_path: Path,
    card_root: Path,
    cart_id: str,
    runtime_profile: str | None,
    snapshot_id: str,
    reason: str,
) -> tuple[str, str | None]:
    """Download cloud save bytes, back up existing local file first, then atomically write."""
    data = client.download_save(
        save_id=save_id,
        device_type=cfg.device_type,
        fingerprint=fingerprint,
        runtime_profile=runtime_profile,
    )
    backup_path_str: str | None = None
    if target_path.exists():
        entry = backups.create_backup(
            source_file=target_path,
            card_root=card_root,
            cart_id=cart_id,
            reason=reason,
            snapshot_id=snapshot_id,
        )
        backup_path_str = str(entry.backup_path)
    written_sha = atomic_write_verified(target_path, data, verify=cfg.verify_writes)
    return written_sha, backup_path_str


def sync_card(
    card_root: Path,
    cfg: SyncConfig,
    client: RetroSaveManagerClient | None = None,
) -> SyncReport:
    """Scan an EverDrive SD card and bidirectionally sync all matching saves."""
    if cfg.sgm_helper_bin.strip():
        return sync_card_via_sgm_helper(card_root, cfg)

    fingerprint = cfg.ensure_fingerprint()
    api = client or build_client(cfg, fingerprint)
    state = SyncStateStore(cfg.state_dir)
    backups = BackupManager(cfg.backup_dir, max_backups=cfg.max_backups)
    snapshot_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    carts, saves, rom_indexes = scan_everdrive_saves(
        card_root=card_root,
        include_patterns=cfg.include_patterns,
        exclude_patterns=cfg.exclude_patterns,
        pattern_regex=cfg.pattern_regex,
        allowed_systems=cfg.systems,
    )

    report = SyncReport(
        card_root=str(card_root),
        carts_detected=[c.profile.display_name for c in carts],
        dry_run=cfg.dry_run,
    )
    if not carts:
        return report

    rom_hash_cache: dict[str, tuple[str, str]] = {}
    synced_rom_sha1s: set[str] = set()
    synced_stems_by_cart: dict[str, set[str]] = {c.profile.cart_id: set() for c in carts}

    # --- Pass 1: Local SD card saves -> bidirectional sync ---
    for save in saves:
        synced_stems_by_cart[save.cart.profile.cart_id].add(normalize_stem(save.game_stem))
        try:
            rom_sha1, rom_md5 = _resolve_rom_hashes(save, api, rom_hash_cache)
            if not rom_sha1:
                report.skipped += 1
                report.actions.append(
                    SyncAction(
                        action="skipped",
                        rel_path=save.rel_path,
                        system_slug=save.system_slug,
                        detail=f"No matching ROM on SD card or in RetroSaveManager for '{save.game_stem}'",
                    )
                )
                continue

            synced_rom_sha1s.add(rom_sha1.lower())
            runtime_profile = runtime_profile_for_system(save.system_slug)
            state_key = SyncStateStore.key_for(rom_sha1, cfg.slot_name, save.system_slug)
            baseline = state.get(state_key)
            baseline_sha = baseline.get("sha256") if baseline else None

            latest = api.latest_save(
                rom_sha1=rom_sha1,
                slot_name=cfg.slot_name,
                device_type=cfg.device_type,
                fingerprint=fingerprint,
                runtime_profile=runtime_profile,
                filename=save.path.name,
                system_slug=save.system_slug,
                display_title=save.game_stem,
            )

            local_sha = save.sha256
            cloud_sha = (latest.sha256 or "").lower() or None

            # Case 1: Cloud has no save yet -> Upload local
            if not latest.exists or not cloud_sha:
                if cfg.dry_run:
                    report.uploaded += 1
                    report.actions.append(
                        SyncAction("uploaded", save.rel_path, save.system_slug, "new save (dry-run)")
                    )
                    continue
                res = api.upload_save(
                    filename=save.path.name,
                    content=save.path.read_bytes(),
                    rom_sha1=rom_sha1,
                    rom_md5=rom_md5,
                    slot_name=cfg.slot_name,
                    device_type=cfg.device_type,
                    fingerprint=fingerprint,
                    system_slug=save.system_slug,
                    runtime_profile=runtime_profile,
                )
                state.put(
                    state_key,
                    sha256=local_sha,
                    rom_sha1=rom_sha1,
                    slot_name=cfg.slot_name,
                    system_slug=save.system_slug,
                    save_id=res.save_id,
                    version=res.version,
                    rel_path=save.rel_path,
                )
                report.uploaded += 1
                report.actions.append(
                    SyncAction("uploaded", save.rel_path, save.system_slug, f"v{res.version or 1}")
                )
                continue

            # Case 2: Identical bytes -> Up to date
            if local_sha.lower() == cloud_sha:
                if not cfg.dry_run:
                    state.put(
                        state_key,
                        sha256=local_sha,
                        rom_sha1=rom_sha1,
                        slot_name=cfg.slot_name,
                        system_slug=save.system_slug,
                        save_id=latest.save_id,
                        version=latest.version,
                        rel_path=save.rel_path,
                    )
                report.up_to_date += 1
                report.actions.append(
                    SyncAction("up_to_date", save.rel_path, save.system_slug, "hash matches cloud")
                )
                continue

            # Case 3: Force upload override
            if cfg.force_upload:
                if cfg.dry_run:
                    report.uploaded += 1
                    report.actions.append(
                        SyncAction("uploaded", save.rel_path, save.system_slug, "force upload (dry-run)")
                    )
                    continue
                res = api.upload_save(
                    filename=save.path.name,
                    content=save.path.read_bytes(),
                    rom_sha1=rom_sha1,
                    rom_md5=rom_md5,
                    slot_name=cfg.slot_name,
                    device_type=cfg.device_type,
                    fingerprint=fingerprint,
                    system_slug=save.system_slug,
                    runtime_profile=runtime_profile,
                )
                state.put(
                    state_key,
                    sha256=local_sha,
                    rom_sha1=rom_sha1,
                    slot_name=cfg.slot_name,
                    system_slug=save.system_slug,
                    save_id=res.save_id,
                    version=res.version,
                    rel_path=save.rel_path,
                )
                report.uploaded += 1
                report.actions.append(
                    SyncAction("uploaded", save.rel_path, save.system_slug, "force uploaded")
                )
                continue

            # Case 4: Only local changed since last sync -> Upload
            if baseline_sha and baseline_sha.lower() == cloud_sha and local_sha.lower() != baseline_sha.lower():
                if cfg.dry_run:
                    report.uploaded += 1
                    report.actions.append(
                        SyncAction("uploaded", save.rel_path, save.system_slug, "local newer (dry-run)")
                    )
                    continue
                res = api.upload_save(
                    filename=save.path.name,
                    content=save.path.read_bytes(),
                    rom_sha1=rom_sha1,
                    rom_md5=rom_md5,
                    slot_name=cfg.slot_name,
                    device_type=cfg.device_type,
                    fingerprint=fingerprint,
                    system_slug=save.system_slug,
                    runtime_profile=runtime_profile,
                )
                state.put(
                    state_key,
                    sha256=local_sha,
                    rom_sha1=rom_sha1,
                    slot_name=cfg.slot_name,
                    system_slug=save.system_slug,
                    save_id=res.save_id,
                    version=res.version,
                    rel_path=save.rel_path,
                )
                report.uploaded += 1
                report.actions.append(
                    SyncAction("uploaded", save.rel_path, save.system_slug, f"updated to v{res.version or '?'}")
                )
                continue

            # Case 5: Only cloud changed since last sync -> Backup local & Download
            if (
                cfg.bidirectional
                and baseline_sha
                and baseline_sha.lower() == local_sha.lower()
                and cloud_sha != baseline_sha.lower()
                and latest.save_id
            ):
                if cfg.dry_run:
                    report.downloaded += 1
                    report.backups_created += 1
                    report.actions.append(
                        SyncAction(
                            "downloaded",
                            save.rel_path,
                            save.system_slug,
                            "cloud newer; would back up local then download (dry-run)",
                        )
                    )
                    continue
                written_sha, backup_path = _download_with_backup(
                    client=api,
                    backups=backups,
                    cfg=cfg,
                    fingerprint=fingerprint,
                    save_id=latest.save_id,
                    target_path=save.path,
                    card_root=card_root,
                    cart_id=save.cart.profile.cart_id,
                    runtime_profile=runtime_profile,
                    snapshot_id=snapshot_id,
                    reason="cloud-update",
                )
                if backup_path:
                    report.backups_created += 1
                state.put(
                    state_key,
                    sha256=written_sha,
                    rom_sha1=rom_sha1,
                    slot_name=cfg.slot_name,
                    system_slug=save.system_slug,
                    save_id=latest.save_id,
                    version=latest.version,
                    rel_path=save.rel_path,
                )
                report.downloaded += 1
                report.actions.append(
                    SyncAction(
                        "downloaded",
                        save.rel_path,
                        save.system_slug,
                        f"pulled cloud v{latest.version or '?'}",
                        backup_path=backup_path,
                    )
                )
                continue

            # Case 6: Both changed OR first sync with differing local/cloud hashes -> Conflict
            policy = cfg.conflict_policy.strip().lower()
            if cfg.dry_run:
                report.conflicts += 1
                report.actions.append(
                    SyncAction(
                        "conflict",
                        save.rel_path,
                        save.system_slug,
                        f"local != cloud (policy={policy}, dry-run)",
                    )
                )
                continue

            if policy == "keep_local":
                res = api.upload_save(
                    filename=save.path.name,
                    content=save.path.read_bytes(),
                    rom_sha1=rom_sha1,
                    rom_md5=rom_md5,
                    slot_name=cfg.slot_name,
                    device_type=cfg.device_type,
                    fingerprint=fingerprint,
                    system_slug=save.system_slug,
                    runtime_profile=runtime_profile,
                )
                state.put(
                    state_key,
                    sha256=local_sha,
                    rom_sha1=rom_sha1,
                    slot_name=cfg.slot_name,
                    system_slug=save.system_slug,
                    save_id=res.save_id,
                    version=res.version,
                    rel_path=save.rel_path,
                )
                report.uploaded += 1
                report.actions.append(
                    SyncAction("uploaded", save.rel_path, save.system_slug, "conflict resolved: keep_local")
                )
            elif policy in ("keep_cloud", "backup_and_pull") and latest.save_id:
                if policy == "backup_and_pull":
                    try:
                        api.conflict_report(
                            filename=save.path.name,
                            content=save.path.read_bytes(),
                            rom_sha1=rom_sha1,
                            slot_name=cfg.slot_name,
                            local_sha256=local_sha,
                            cloud_sha256=cloud_sha,
                            device_name=cfg.device_name,
                            device_type=cfg.device_type,
                            fingerprint=fingerprint,
                            runtime_profile=runtime_profile,
                        )
                    except ApiError as exc:
                        logger.warning("Conflict report failed before pull for %s: %s", save.rel_path, exc)

                written_sha, backup_path = _download_with_backup(
                    client=api,
                    backups=backups,
                    cfg=cfg,
                    fingerprint=fingerprint,
                    save_id=latest.save_id,
                    target_path=save.path,
                    card_root=card_root,
                    cart_id=save.cart.profile.cart_id,
                    runtime_profile=runtime_profile,
                    snapshot_id=snapshot_id,
                    reason=f"conflict-{policy}",
                )
                if backup_path:
                    report.backups_created += 1
                state.put(
                    state_key,
                    sha256=written_sha,
                    rom_sha1=rom_sha1,
                    slot_name=cfg.slot_name,
                    system_slug=save.system_slug,
                    save_id=latest.save_id,
                    version=latest.version,
                    rel_path=save.rel_path,
                )
                report.downloaded += 1
                report.actions.append(
                    SyncAction(
                        "downloaded",
                        save.rel_path,
                        save.system_slug,
                        f"conflict resolved: {policy}",
                        backup_path=backup_path,
                    )
                )
            else:
                # Default safest policy: report conflict to RetroSaveManager and leave SD untouched
                conflict_id: str | None = None
                try:
                    conflict_id = api.conflict_report(
                        filename=save.path.name,
                        content=save.path.read_bytes(),
                        rom_sha1=rom_sha1,
                        slot_name=cfg.slot_name,
                        local_sha256=local_sha,
                        cloud_sha256=cloud_sha,
                        device_name=cfg.device_name,
                        device_type=cfg.device_type,
                        fingerprint=fingerprint,
                        runtime_profile=runtime_profile,
                    )
                except ApiError as exc:
                    logger.warning("Failed to report conflict for %s: %s", save.rel_path, exc)
                report.conflicts += 1
                report.actions.append(
                    SyncAction(
                        "conflict",
                        save.rel_path,
                        save.system_slug,
                        f"reported conflict (id={conflict_id or 'local'}); SD card untouched",
                    )
                )

        except Exception as exc:
            report.errors += 1
            report.actions.append(
                SyncAction("error", save.rel_path, save.system_slug, str(exc))
            )
            logger.exception("Error syncing %s", save.rel_path)

    # --- Pass 2: Cloud-only restore pass (pull cloud saves missing from the SD card) ---
    if cfg.bidirectional and cfg.restore_missing_saves:
        _restore_missing_cloud_saves(
            api=api,
            cfg=cfg,
            fingerprint=fingerprint,
            carts=carts,
            rom_indexes=rom_indexes,
            synced_rom_sha1s=synced_rom_sha1s,
            synced_stems_by_cart=synced_stems_by_cart,
            state=state,
            report=report,
        )

    if not cfg.dry_run:
        state.save()
    return report


def _restore_missing_cloud_saves(
    api: RetroSaveManagerClient,
    cfg: SyncConfig,
    fingerprint: str,
    carts: list[DetectedCart],
    rom_indexes: dict[str, dict[str, RomMatch]],
    synced_rom_sha1s: set[str],
    synced_stems_by_cart: dict[str, set[str]],
    state: SyncStateStore,
    report: SyncReport,
) -> None:
    try:
        cloud_saves = api.list_all_saves()
    except ApiError as exc:
        logger.warning("Could not list cloud saves for restore pass: %s", exc)
        return

    # Map system slugs to detected carts on this SD card
    carts_by_system: dict[str, DetectedCart] = {}
    for cart in carts:
        carts_by_system[cart.profile.system_slug] = cart
        if cart.profile.cart_id == "mega-everdrive":
            for extra_sys in ("master-system", "game-gear", "sega-cd", "sega-32x"):
                carts_by_system.setdefault(extra_sys, cart)

    # Index SD card ROMs by SHA-1 as well for exact matching
    rom_by_sha1: dict[str, tuple[DetectedCart, RomMatch]] = {}
    for cart in carts:
        for rom in rom_indexes.get(cart.profile.cart_id, {}).values():
            try:
                sha1, _ = rom.hashes()
                rom_by_sha1[sha1.lower()] = (cart, rom)
            except OSError:
                continue

    for cs in cloud_saves:
        if cs.rom_sha1 and cs.rom_sha1.lower() in synced_rom_sha1s:
            continue

        matched_cart: DetectedCart | None = None
        matched_rom: RomMatch | None = None

        if cs.rom_sha1 and cs.rom_sha1.lower() in rom_by_sha1:
            matched_cart, matched_rom = rom_by_sha1[cs.rom_sha1.lower()]
        elif cs.system_slug in carts_by_system:
            matched_cart = carts_by_system[cs.system_slug]
            stem_candidate = Path(cs.filename).stem if cs.filename else cs.display_title
            matched_rom = rom_indexes.get(matched_cart.profile.cart_id, {}).get(
                normalize_stem(stem_candidate)
            )

        if matched_cart is None:
            continue

        if cfg.restore_only_for_present_roms and matched_rom is None:
            continue

        target_stem = matched_rom.stem if matched_rom else (Path(cs.filename).stem or cs.display_title)
        if not target_stem:
            continue
        if normalize_stem(target_stem) in synced_stems_by_cart.get(matched_cart.profile.cart_id, set()):
            continue

        effective_system = matched_rom.system_slug if matched_rom else (cs.system_slug or matched_cart.profile.system_slug)
        runtime_profile = runtime_profile_for_system(effective_system)

        try:
            if cfg.dry_run:
                ext = preferred_everdrive_extension(
                    matched_cart, effective_system, payload_size=cs.file_size
                )
                target_path = matched_cart.primary_save_dir / f"{target_stem}{ext}"
                rel_path = target_path.relative_to(matched_cart.card_root).as_posix()
                if not matches_patterns(
                    rel_path,
                    target_path.name,
                    include_patterns=cfg.include_patterns,
                    exclude_patterns=cfg.exclude_patterns,
                    pattern_regex=cfg.pattern_regex,
                ):
                    continue
                report.restored += 1
                report.actions.append(
                    SyncAction("restored", rel_path, effective_system, "cloud-only save (dry-run)")
                )
                continue

            data = api.download_save(
                save_id=cs.save_id,
                device_type=cfg.device_type,
                fingerprint=fingerprint,
                runtime_profile=runtime_profile,
            )
            ext = preferred_everdrive_extension(
                matched_cart, effective_system, payload_size=len(data)
            )
            target_path = matched_cart.primary_save_dir / f"{target_stem}{ext}"
            rel_path = target_path.relative_to(matched_cart.card_root).as_posix()
            if not matches_patterns(
                rel_path,
                target_path.name,
                include_patterns=cfg.include_patterns,
                exclude_patterns=cfg.exclude_patterns,
                pattern_regex=cfg.pattern_regex,
            ):
                continue

            # Safety guard: never overwrite an existing file during cloud-only restore
            if target_path.exists():
                continue

            written_sha = atomic_write_verified(target_path, data, verify=cfg.verify_writes)
            rom_sha1 = cs.rom_sha1 or (matched_rom.hashes()[0] if matched_rom else sha256_bytes(target_stem.encode()))
            state_key = SyncStateStore.key_for(rom_sha1, cfg.slot_name, effective_system)
            state.put(
                state_key,
                sha256=written_sha,
                rom_sha1=rom_sha1,
                slot_name=cfg.slot_name,
                system_slug=effective_system,
                save_id=cs.save_id,
                version=cs.version,
                rel_path=rel_path,
            )
            synced_stems_by_cart.setdefault(matched_cart.profile.cart_id, set()).add(normalize_stem(target_stem))
            report.restored += 1
            report.actions.append(
                SyncAction("restored", rel_path, effective_system, f"restored from cloud ({len(data)} bytes)")
            )
        except Exception as exc:
            report.errors += 1
            report.actions.append(
                SyncAction("error", cs.filename or cs.display_title, effective_system, str(exc))
            )
            logger.exception("Error restoring cloud save %s", cs.save_id)


def sync_card_via_sgm_helper(card_root: Path, cfg: SyncConfig) -> SyncReport:
    """Delegate syncing to an installed SGM-Helper binary with pre-sync SD card backups.

    Generates an ephemeral `config.ini` containing `[source.<cart_id>]` entries with
    `PROFILE="everdrive"` pointing at the auto-detected EverDrive SD card save dirs,
    backs up all matched saves first, then invokes `<sgm_helper_bin> sync`.
    """
    carts, saves, _ = scan_everdrive_saves(
        card_root=card_root,
        include_patterns=cfg.include_patterns,
        exclude_patterns=cfg.exclude_patterns,
        pattern_regex=cfg.pattern_regex,
        allowed_systems=cfg.systems,
    )
    report = SyncReport(
        card_root=str(card_root),
        carts_detected=[c.profile.display_name for c in carts],
        dry_run=cfg.dry_run,
    )
    if not carts:
        return report

    backups = BackupManager(cfg.backup_dir, max_backups=cfg.max_backups)
    snapshot_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if not cfg.dry_run:
        for save in saves:
            backups.create_backup(
                source_file=save.path,
                card_root=card_root,
                cart_id=save.cart.profile.cart_id,
                reason="pre-sgm-helper-sync",
                snapshot_id=snapshot_id,
            )
            report.backups_created += 1

    parsed = urllib.parse.urlparse(cfg.normalized_server_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    ini_lines = [
        f'URL="{host}"',
        f'PORT="{port}"',
        f'EMAIL="{cfg.email}"',
        f'APP_PASSWORD="{cfg.app_password}"',
        f'STATE_DIR="{cfg.state_dir}"',
        f'FORCE_UPLOAD="{"true" if cfg.force_upload else "false"}"',
        f'DRY_RUN="{"true" if cfg.dry_run else "false"}"',
        f'ROUTE_PREFIX="{cfg.normalized_route_prefix}"',
        "",
    ]
    for cart in carts:
        section_id = cart.profile.cart_id.replace("-", "_")
        save_dir = cart.primary_save_dir
        systems = cart.profile.system_slug
        if cart.profile.cart_id == "mega-everdrive":
            systems = "genesis,master-system,game-gear,sega-cd,sega-32x"
        ini_lines.extend(
            [
                f"[source.{section_id}]",
                f'LABEL="{cart.profile.display_name}"',
                'KIND="custom"',
                'PROFILE="everdrive"',
                f'SAVE_PATH="{save_dir}"',
                f'ROM_PATH="{card_root}"',
                'RECURSIVE="true"',
                f'SYSTEMS="{systems}"',
                'CREATE_MISSING_SYSTEM_DIRS="false"',
                'MANAGED="false"',
                'ORIGIN="manual"',
                "",
            ]
        )

    with tempfile.TemporaryDirectory(prefix="everdrive-sgm-") as tmp_dir:
        tmp_ini = Path(tmp_dir) / "config.ini"
        tmp_ini.write_text("\n".join(ini_lines), encoding="utf-8")
        cmd = [cfg.sgm_helper_bin, "--config", str(tmp_ini), "sync"]
        if cfg.dry_run:
            cmd.append("--dry-run")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            report.errors += 1
            report.actions.append(
                SyncAction(
                    action="error",
                    rel_path=str(card_root),
                    system_slug="everdrive",
                    detail=f"sgm-helper exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}",
                )
            )
        else:
            report.actions.append(
                SyncAction(
                    action="up_to_date",
                    rel_path=str(card_root),
                    system_slug="everdrive",
                    detail=f"sgm-helper sync succeeded: {proc.stdout.strip()[:400]}",
                )
            )
    return report
