"""RetroSaveManager / SGM-Helper destination adapter."""

from __future__ import annotations

import logging
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

from ..backups import atomic_write_verified
from ..client import ApiError, RetroSaveManagerClient, load_auth_token, save_auth_token
from ..converters import convert_from_everdrive, convert_to_everdrive, detect_n64_chip
from ..everdrive import (
    DetectedCart,
    DiscoveredSave,
    RomMatch,
    matches_patterns,
    normalize_stem,
    preferred_everdrive_extension,
    runtime_profile_for_system,
    sha256_bytes,
)
from .base import SaveDestination, SyncAction, SyncContext, SyncReport, SyncStateStore

logger = logging.getLogger(__name__)


class RetroSaveManagerDestination(SaveDestination):
    """Syncs EverDrive saves with a self-hosted RetroSaveManager server (or SGM-Helper CLI)."""

    def __init__(self, dest_cfg, global_cfg, client: RetroSaveManagerClient | None = None) -> None:
        super().__init__(dest_cfg, global_cfg)
        self._injected_client = client

    def _build_client(self, ctx: SyncContext) -> RetroSaveManagerClient:
        if self._injected_client is not None:
            return self._injected_client
        dcfg = self.dest_cfg
        token = dcfg.token.strip() or load_auth_token(ctx.cfg.state_dir, destination_name=self.name) or ""
        client = RetroSaveManagerClient(
            base_url=dcfg.normalized_url,
            route_prefix=dcfg.normalized_route_prefix,
            token=token or None,
            app_password=dcfg.app_password or None,
            timeout_seconds=dcfg.timeout_seconds,
        )
        if not client.token and not client.app_password:
            enrolled = client.try_auto_enroll(
                device_name=dcfg.device_name or ctx.cfg.device_name,
                device_type=dcfg.device_type or ctx.cfg.device_type,
                fingerprint=ctx.fingerprint,
                systems=dcfg.systems or ctx.cfg.systems or ["gameboy", "gba", "nes", "snes", "genesis", "n64"],
            )
            if enrolled:
                save_auth_token(ctx.cfg.state_dir, enrolled, email=dcfg.email, destination_name=self.name)
                logger.info("Auto-enrolled helper device with RetroSaveManager (%s)", self.name)
        return client

    def sync(
        self,
        card_root: Path,
        carts: list[DetectedCart],
        saves: list[DiscoveredSave],
        rom_indexes: dict[str, dict[str, RomMatch]],
        ctx: SyncContext,
    ) -> SyncReport:
        if self.dest_cfg.sgm_helper_bin.strip():
            return self._sync_via_sgm_helper(card_root, carts, saves, ctx)

        api = self._build_client(ctx)
        dcfg = self.dest_cfg
        save_format = dcfg.effective_save_format
        device_type = dcfg.device_type or ctx.cfg.device_type
        device_name = dcfg.device_name or ctx.cfg.device_name
        allowed = {s.lower() for s in dcfg.systems} if dcfg.systems else set()

        report = SyncReport(
            card_root=str(card_root),
            destination_name=self.name,
            destination_type=self.dest_type,
            carts_detected=[c.profile.display_name for c in carts],
            dry_run=ctx.cfg.dry_run,
        )
        if not carts:
            return report

        rom_hash_cache: dict[str, tuple[str, str]] = {}
        synced_rom_sha1s: set[str] = set()
        synced_stems_by_cart: dict[str, set[str]] = {c.profile.cart_id: set() for c in carts}

        # --- Pass 1: Local SD card saves -> bidirectional sync ---
        for save in saves:
            if allowed and save.system_slug.lower() not in allowed:
                continue
            synced_stems_by_cart.setdefault(save.cart.profile.cart_id, set()).add(normalize_stem(save.game_stem))
            try:
                rom_sha1, rom_md5 = self._resolve_rom_hashes(save, api, rom_hash_cache)
                if not rom_sha1:
                    report.skipped += 1
                    report.actions.append(
                        SyncAction(
                            action="skipped",
                            rel_path=save.rel_path,
                            system_slug=save.system_slug,
                            detail=f"No matching ROM on SD card or in RetroSaveManager for '{save.game_stem}'",
                            destination=self.name,
                        )
                    )
                    continue

                synced_rom_sha1s.add(rom_sha1.lower())
                runtime_profile = runtime_profile_for_system(save.system_slug)
                state_key = SyncStateStore.key_for(
                    rom_sha1, dcfg.slot_name, save.system_slug, destination_name=self.name
                )
                legacy_key = f"{save.system_slug.lower()}:{rom_sha1.lower()}:{dcfg.slot_name}"
                baseline = ctx.state.get(state_key, legacy_key=legacy_key)
                baseline_local = (baseline.get("local_sha256") or baseline.get("sha256")) if baseline else None
                baseline_remote = (baseline.get("remote_sha256") or baseline.get("sha256")) if baseline else None

                local_raw = save.path.read_bytes()
                rtc_footer = (
                    ctx.rtc_store.load_footer(self.name, save.system_slug, save.game_stem)
                    if dcfg.preserve_rtc_footer
                    else None
                )
                converted_out = convert_from_everdrive(
                    local_raw,
                    save.path.name,
                    save.system_slug,
                    target_format=save_format,
                    preserved_rtc_footer=rtc_footer,
                )

                latest = api.latest_save(
                    rom_sha1=rom_sha1,
                    slot_name=dcfg.slot_name,
                    device_type=device_type,
                    fingerprint=ctx.fingerprint,
                    runtime_profile=runtime_profile,
                    filename=converted_out.filename,
                    system_slug=save.system_slug,
                    display_title=save.game_stem,
                )

                local_sha = save.sha256
                upload_sha = sha256_bytes(converted_out.data)
                cloud_sha = (latest.sha256 or "").lower() or None

                # Case 1: Cloud has no save yet -> Upload
                if not latest.exists or not cloud_sha:
                    if ctx.cfg.dry_run:
                        report.uploaded += 1
                        if converted_out.converted:
                            report.conversions += 1
                        report.actions.append(
                            SyncAction(
                                "uploaded",
                                save.rel_path,
                                save.system_slug,
                                f"new save (dry-run){'; ' + converted_out.note if converted_out.note else ''}",
                                converted=converted_out.converted,
                                destination=self.name,
                            )
                        )
                        continue
                    res = api.upload_save(
                        filename=converted_out.filename,
                        content=converted_out.data,
                        rom_sha1=rom_sha1,
                        rom_md5=rom_md5,
                        slot_name=dcfg.slot_name,
                        device_type=device_type,
                        fingerprint=ctx.fingerprint,
                        system_slug=save.system_slug,
                        runtime_profile=runtime_profile,
                    )
                    ctx.state.put(
                        state_key,
                        local_sha256=local_sha,
                        remote_sha256=res.sha256 or upload_sha,
                        rom_sha1=rom_sha1,
                        slot_name=dcfg.slot_name,
                        system_slug=save.system_slug,
                        save_id=res.save_id,
                        version=res.version,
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
                            f"v{res.version or 1}{'; ' + converted_out.note if converted_out.note else ''}",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                    continue

                # Case 2: Identical bytes -> Up to date
                if upload_sha.lower() == cloud_sha:
                    if not ctx.cfg.dry_run:
                        ctx.state.put(
                            state_key,
                            local_sha256=local_sha,
                            remote_sha256=cloud_sha,
                            rom_sha1=rom_sha1,
                            slot_name=dcfg.slot_name,
                            system_slug=save.system_slug,
                            save_id=latest.save_id,
                            version=latest.version,
                            rel_path=save.rel_path,
                            destination_name=self.name,
                        )
                    report.up_to_date += 1
                    report.actions.append(
                        SyncAction(
                            "up_to_date",
                            save.rel_path,
                            save.system_slug,
                            "hash matches cloud",
                            destination=self.name,
                        )
                    )
                    continue

                # Case 3: Force upload OR only local changed -> Upload
                if dcfg.force_upload or (
                    baseline_remote
                    and baseline_remote.lower() == cloud_sha
                    and baseline_local
                    and local_sha.lower() != baseline_local.lower()
                ):
                    if ctx.cfg.dry_run:
                        report.uploaded += 1
                        if converted_out.converted:
                            report.conversions += 1
                        report.actions.append(
                            SyncAction(
                                "uploaded",
                                save.rel_path,
                                save.system_slug,
                                "local newer (dry-run)",
                                converted=converted_out.converted,
                                destination=self.name,
                            )
                        )
                        continue
                    res = api.upload_save(
                        filename=converted_out.filename,
                        content=converted_out.data,
                        rom_sha1=rom_sha1,
                        rom_md5=rom_md5,
                        slot_name=dcfg.slot_name,
                        device_type=device_type,
                        fingerprint=ctx.fingerprint,
                        system_slug=save.system_slug,
                        runtime_profile=runtime_profile,
                    )
                    ctx.state.put(
                        state_key,
                        local_sha256=local_sha,
                        remote_sha256=res.sha256 or upload_sha,
                        rom_sha1=rom_sha1,
                        slot_name=dcfg.slot_name,
                        system_slug=save.system_slug,
                        save_id=res.save_id,
                        version=res.version,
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
                            f"updated to v{res.version or '?'}{'; ' + converted_out.note if converted_out.note else ''}",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                    continue

                # Case 4: Only cloud changed -> Backup local & Download
                if (
                    dcfg.bidirectional
                    and baseline_local
                    and baseline_local.lower() == local_sha.lower()
                    and baseline_remote
                    and cloud_sha != baseline_remote.lower()
                    and latest.save_id
                ):
                    self._download_and_apply(
                        api=api,
                        save=save,
                        rom_sha1=rom_sha1,
                        save_id=latest.save_id,
                        version=latest.version,
                        runtime_profile=runtime_profile,
                        save_format=save_format,
                        device_type=device_type,
                        card_root=card_root,
                        state_key=state_key,
                        ctx=ctx,
                        report=report,
                        reason="cloud-update",
                    )
                    continue

                # Case 5: Conflict
                policy = dcfg.conflict_policy.strip().lower()
                if ctx.cfg.dry_run:
                    report.conflicts += 1
                    report.actions.append(
                        SyncAction(
                            "conflict",
                            save.rel_path,
                            save.system_slug,
                            f"local != cloud (policy={policy}, dry-run)",
                            destination=self.name,
                        )
                    )
                    continue

                if policy == "keep_local":
                    res = api.upload_save(
                        filename=converted_out.filename,
                        content=converted_out.data,
                        rom_sha1=rom_sha1,
                        rom_md5=rom_md5,
                        slot_name=dcfg.slot_name,
                        device_type=device_type,
                        fingerprint=ctx.fingerprint,
                        system_slug=save.system_slug,
                        runtime_profile=runtime_profile,
                    )
                    ctx.state.put(
                        state_key,
                        local_sha256=local_sha,
                        remote_sha256=res.sha256 or upload_sha,
                        rom_sha1=rom_sha1,
                        slot_name=dcfg.slot_name,
                        system_slug=save.system_slug,
                        save_id=res.save_id,
                        version=res.version,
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
                elif policy in ("keep_cloud", "backup_and_pull") and latest.save_id:
                    if policy == "backup_and_pull":
                        try:
                            api.conflict_report(
                                filename=converted_out.filename,
                                content=converted_out.data,
                                rom_sha1=rom_sha1,
                                slot_name=dcfg.slot_name,
                                local_sha256=upload_sha,
                                cloud_sha256=cloud_sha,
                                device_name=device_name,
                                device_type=device_type,
                                fingerprint=ctx.fingerprint,
                                runtime_profile=runtime_profile,
                            )
                        except ApiError as exc:
                            logger.warning("Conflict report failed before pull for %s: %s", save.rel_path, exc)

                    self._download_and_apply(
                        api=api,
                        save=save,
                        rom_sha1=rom_sha1,
                        save_id=latest.save_id,
                        version=latest.version,
                        runtime_profile=runtime_profile,
                        save_format=save_format,
                        device_type=device_type,
                        card_root=card_root,
                        state_key=state_key,
                        ctx=ctx,
                        report=report,
                        reason=f"conflict-{policy}",
                    )
                else:
                    conflict_id: str | None = None
                    try:
                        conflict_id = api.conflict_report(
                            filename=converted_out.filename,
                            content=converted_out.data,
                            rom_sha1=rom_sha1,
                            slot_name=dcfg.slot_name,
                            local_sha256=upload_sha,
                            cloud_sha256=cloud_sha,
                            device_name=device_name,
                            device_type=device_type,
                            fingerprint=ctx.fingerprint,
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
                            destination=self.name,
                        )
                    )

            except Exception as exc:
                report.errors += 1
                report.actions.append(
                    SyncAction("error", save.rel_path, save.system_slug, str(exc), destination=self.name)
                )
                logger.exception("Error syncing %s to %s", save.rel_path, self.name)

        # --- Pass 2: Cloud-only restore pass ---
        if dcfg.bidirectional and dcfg.restore_missing_saves:
            self._restore_missing_cloud_saves(
                api=api,
                carts=carts,
                rom_indexes=rom_indexes,
                synced_rom_sha1s=synced_rom_sha1s,
                synced_stems_by_cart=synced_stems_by_cart,
                allowed=allowed,
                ctx=ctx,
                report=report,
            )

        return report

    def _resolve_rom_hashes(
        self,
        save: DiscoveredSave,
        client: RetroSaveManagerClient,
        rom_hash_cache: dict[str, tuple[str, str]],
    ) -> tuple[str | None, str | None]:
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

    def _download_and_apply(
        self,
        api: RetroSaveManagerClient,
        save: DiscoveredSave,
        rom_sha1: str,
        save_id: str,
        version: int | None,
        runtime_profile: str | None,
        save_format: str,
        device_type: str,
        card_root: Path,
        state_key: str,
        ctx: SyncContext,
        report: SyncReport,
        reason: str,
    ) -> None:
        if ctx.cfg.dry_run:
            report.downloaded += 1
            report.backups_created += 1
            report.actions.append(
                SyncAction(
                    "downloaded",
                    save.rel_path,
                    save.system_slug,
                    "cloud newer; would back up local then download (dry-run)",
                    destination=self.name,
                )
            )
            return

        raw_cloud = api.download_save(
            save_id=save_id,
            device_type=device_type,
            fingerprint=ctx.fingerprint,
            runtime_profile=runtime_profile,
        )
        preferred_chip = detect_n64_chip(save.path.name, save.path.read_bytes()) if save.system_slug == "n64" else None
        converted_in = convert_to_everdrive(
            raw_cloud,
            save.path.name,
            save.system_slug,
            source_format=save_format,
            preferred_ext=save.path.suffix.lower(),
            preferred_n64_chip=preferred_chip,
        )

        backup_path: str | None = None
        if save.path.exists():
            entry = ctx.backups.create_backup(
                source_file=save.path,
                card_root=card_root,
                cart_id=save.cart.profile.cart_id,
                reason=reason,
                snapshot_id=ctx.snapshot_id,
            )
            backup_path = str(entry.backup_path)
            report.backups_created += 1

        written_sha = atomic_write_verified(save.path, converted_in.data, verify=ctx.cfg.verify_writes)
        if converted_in.stripped_rtc_footer and self.dest_cfg.preserve_rtc_footer:
            ctx.rtc_store.save_footer(self.name, save.system_slug, save.game_stem, converted_in.stripped_rtc_footer)

        ctx.state.put(
            state_key,
            local_sha256=written_sha,
            remote_sha256=sha256_bytes(raw_cloud),
            rom_sha1=rom_sha1,
            slot_name=self.dest_cfg.slot_name,
            system_slug=save.system_slug,
            save_id=save_id,
            version=version,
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
                f"pulled cloud v{version or '?'}{'; ' + converted_in.note if converted_in.note else ''}",
                backup_path=backup_path,
                converted=converted_in.converted,
                destination=self.name,
            )
        )

    def _restore_missing_cloud_saves(
        self,
        api: RetroSaveManagerClient,
        carts: list[DetectedCart],
        rom_indexes: dict[str, dict[str, RomMatch]],
        synced_rom_sha1s: set[str],
        synced_stems_by_cart: dict[str, set[str]],
        allowed: set[str],
        ctx: SyncContext,
        report: SyncReport,
    ) -> None:
        dcfg = self.dest_cfg
        save_format = dcfg.effective_save_format
        device_type = dcfg.device_type or ctx.cfg.device_type

        try:
            cloud_saves = api.list_all_saves()
        except ApiError as exc:
            logger.warning("Could not list cloud saves for restore pass (%s): %s", self.name, exc)
            return

        carts_by_system: dict[str, DetectedCart] = {}
        for cart in carts:
            carts_by_system[cart.profile.system_slug] = cart
            if cart.profile.cart_id == "mega-everdrive":
                for extra_sys in ("master-system", "game-gear", "sega-cd", "sega-32x"):
                    carts_by_system.setdefault(extra_sys, cart)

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
            if dcfg.restore_only_for_present_roms and matched_rom is None:
                continue

            effective_system = matched_rom.system_slug if matched_rom else (cs.system_slug or matched_cart.profile.system_slug)
            if allowed and effective_system.lower() not in allowed:
                continue

            target_stem = matched_rom.stem if matched_rom else (Path(cs.filename).stem or cs.display_title)
            if not target_stem:
                continue
            if normalize_stem(target_stem) in synced_stems_by_cart.get(matched_cart.profile.cart_id, set()):
                continue

            runtime_profile = runtime_profile_for_system(effective_system)

            try:
                if ctx.cfg.dry_run:
                    ext = preferred_everdrive_extension(
                        matched_cart, effective_system, payload_size=cs.file_size
                    )
                    target_path = matched_cart.primary_save_dir / f"{target_stem}{ext}"
                    rel_path = target_path.relative_to(matched_cart.card_root).as_posix()
                    if not matches_patterns(
                        rel_path,
                        target_path.name,
                        include_patterns=ctx.cfg.include_patterns,
                        exclude_patterns=ctx.cfg.exclude_patterns,
                        pattern_regex=ctx.cfg.pattern_regex,
                    ):
                        continue
                    report.restored += 1
                    report.actions.append(
                        SyncAction(
                            "restored",
                            rel_path,
                            effective_system,
                            "cloud-only save (dry-run)",
                            destination=self.name,
                        )
                    )
                    continue

                raw_cloud = api.download_save(
                    save_id=cs.save_id,
                    device_type=device_type,
                    fingerprint=ctx.fingerprint,
                    runtime_profile=runtime_profile,
                )
                converted_in = convert_to_everdrive(
                    raw_cloud,
                    cs.filename or f"{target_stem}.sav",
                    effective_system,
                    source_format=save_format,
                )
                ext = preferred_everdrive_extension(
                    matched_cart, effective_system, payload_size=len(converted_in.data)
                )
                if effective_system == "n64" and converted_in.converted and Path(converted_in.filename).suffix:
                    ext = Path(converted_in.filename).suffix.lower()

                target_path = matched_cart.primary_save_dir / f"{target_stem}{ext}"
                rel_path = target_path.relative_to(matched_cart.card_root).as_posix()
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

                written_sha = atomic_write_verified(target_path, converted_in.data, verify=ctx.cfg.verify_writes)
                if converted_in.stripped_rtc_footer and dcfg.preserve_rtc_footer:
                    ctx.rtc_store.save_footer(
                        self.name, effective_system, target_stem, converted_in.stripped_rtc_footer
                    )
                rom_sha1 = cs.rom_sha1 or (matched_rom.hashes()[0] if matched_rom else sha256_bytes(target_stem.encode()))
                state_key = SyncStateStore.key_for(
                    rom_sha1, dcfg.slot_name, effective_system, destination_name=self.name
                )
                ctx.state.put(
                    state_key,
                    local_sha256=written_sha,
                    remote_sha256=sha256_bytes(raw_cloud),
                    rom_sha1=rom_sha1,
                    slot_name=dcfg.slot_name,
                    system_slug=effective_system,
                    save_id=cs.save_id,
                    version=cs.version,
                    rel_path=rel_path,
                    destination_name=self.name,
                )
                synced_stems_by_cart.setdefault(matched_cart.profile.cart_id, set()).add(normalize_stem(target_stem))
                report.restored += 1
                if converted_in.converted:
                    report.conversions += 1
                report.actions.append(
                    SyncAction(
                        "restored",
                        rel_path,
                        effective_system,
                        f"restored from cloud ({len(converted_in.data)} bytes)"
                        f"{'; ' + converted_in.note if converted_in.note else ''}",
                        converted=converted_in.converted,
                        destination=self.name,
                    )
                )
            except Exception as exc:
                report.errors += 1
                report.actions.append(
                    SyncAction("error", cs.filename or cs.display_title, effective_system, str(exc), destination=self.name)
                )
                logger.exception("Error restoring cloud save %s from %s", cs.save_id, self.name)

    def _sync_via_sgm_helper(
        self,
        card_root: Path,
        carts: list[DetectedCart],
        saves: list[DiscoveredSave],
        ctx: SyncContext,
    ) -> SyncReport:
        dcfg = self.dest_cfg
        report = SyncReport(
            card_root=str(card_root),
            destination_name=self.name,
            destination_type=self.dest_type,
            carts_detected=[c.profile.display_name for c in carts],
            dry_run=ctx.cfg.dry_run,
        )
        if not carts:
            return report

        if not ctx.cfg.dry_run:
            for save in saves:
                ctx.backups.create_backup(
                    source_file=save.path,
                    card_root=card_root,
                    cart_id=save.cart.profile.cart_id,
                    reason="pre-sgm-helper-sync",
                    snapshot_id=ctx.snapshot_id,
                )
                report.backups_created += 1

        parsed = urllib.parse.urlparse(dcfg.normalized_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        ini_lines = [
            f'URL="{host}"',
            f'PORT="{port}"',
            f'EMAIL="{dcfg.email}"',
            f'APP_PASSWORD="{dcfg.app_password}"',
            f'STATE_DIR="{ctx.cfg.state_dir}"',
            f'FORCE_UPLOAD="{"true" if dcfg.force_upload else "false"}"',
            f'DRY_RUN="{"true" if ctx.cfg.dry_run else "false"}"',
            f'ROUTE_PREFIX="{dcfg.normalized_route_prefix}"',
            "",
        ]
        for cart in carts:
            section_id = cart.profile.cart_id.replace("-", "_")
            systems = cart.profile.system_slug
            if cart.profile.cart_id == "mega-everdrive":
                systems = "genesis,master-system,game-gear,sega-cd,sega-32x"
            ini_lines.extend(
                [
                    f"[source.{section_id}]",
                    f'LABEL="{cart.profile.display_name}"',
                    'KIND="custom"',
                    'PROFILE="everdrive"',
                    f'SAVE_PATH="{cart.primary_save_dir}"',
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
            cmd = [dcfg.sgm_helper_bin, "--config", str(tmp_ini), "sync"]
            if ctx.cfg.dry_run:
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
                        destination=self.name,
                    )
                )
            else:
                report.actions.append(
                    SyncAction(
                        action="up_to_date",
                        rel_path=str(card_root),
                        system_slug="everdrive",
                        detail=f"sgm-helper sync succeeded: {proc.stdout.strip()[:400]}",
                        destination=self.name,
                    )
                )
        return report
