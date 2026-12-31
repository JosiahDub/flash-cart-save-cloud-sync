"""1Retro cloud save destination adapter (CLI, WebDAV, and Desktop-folder modes).

Connects EverDrive SD cards to 1Retro (https://1retro.com) via any of three modes:
1. `cli` (default): Converts EverDrive saves into a local 1Retro-compatible staging tree
   (RetroArch core layout, MiSTer layout, or flat system layout), invokes the official
   `1retro` CLI (`1retro sync`), then converts any cloud-updated or cloud-only saves back
   to EverDrive-native format with verified pre-overwrite backups.
2. `webdav`: Syncs directly against 1Retro's WebDAV endpoint (pure stdlib HTTP/WebDAV)
   with full 3-way sync, format conversion, and pre-overwrite backups.
3. `folder`: Bridges directly with a local save directory watched by the 1Retro Desktop
   menu-bar app (full 3-way sync + format conversion + pre-overwrite backups, no CLI needed).
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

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
    sha256_file,
)
from .base import SaveDestination, SyncAction, SyncContext, SyncReport, SyncStateStore
from .webdav import WebDavClient, WebDavDestination

logger = logging.getLogger(__name__)

# Folder naming per layout so 1Retro auto-detects every system and emulator core cleanly
RETROARCH_CORE_DIRS: dict[str, str] = {
    "gameboy": "Gambatte",
    "gba": "mGBA",
    "nes": "Mesen",
    "snes": "Snes9x",
    "genesis": "Genesis Plus GX",
    "master-system": "Genesis Plus GX",
    "game-gear": "Genesis Plus GX",
    "sega-cd": "Genesis Plus GX",
    "sega-32x": "PicoDrive",
    "n64": "Mupen64Plus-Next",
    "pcengine": "Beetle PCE",
}

MISTER_SYSTEM_DIRS: dict[str, str] = {
    "gameboy": "GAMEBOY",
    "gba": "GBA",
    "nes": "NES",
    "snes": "SNES",
    "genesis": "Genesis",
    "master-system": "SMS",
    "game-gear": "SMS",
    "sega-cd": "MegaCD",
    "sega-32x": "S32X",
    "n64": "N64",
    "pcengine": "TGFX16",
}


class OneRetroDestination(SaveDestination):
    """Bidirectional sync adapter for 1Retro supporting `cli`, `webdav`, and `folder` modes."""

    def __init__(self, dest_cfg, global_cfg, webdav_client: WebDavClient | None = None) -> None:
        super().__init__(dest_cfg, global_cfg)
        self._webdav_client = webdav_client

    @property
    def mode(self) -> str:
        return (self.dest_cfg.mode or "cli").strip().lower()

    def describe(self) -> str:
        return f"{self.name} (1retro/{self.mode}, format={self.dest_cfg.effective_save_format})"

    def _staging_root(self, ctx: SyncContext) -> Path:
        if self.dest_cfg.staging_dir:
            return Path(self.dest_cfg.staging_dir).expanduser()
        return ctx.cfg.state_dir / "1retro" / self.name

    def _save_subdir_for_system(self, staging_root: Path, system_slug: str) -> Path:
        layout = (self.dest_cfg.staging_layout or "").strip().lower()
        fmt = self.dest_cfg.effective_save_format
        if not layout:
            if fmt == "retroarch":
                layout = "retroarch"
            elif fmt == "mister":
                layout = "mister"
            else:
                layout = "system"

        slug = system_slug.lower()
        if layout == "retroarch":
            core_dir = RETROARCH_CORE_DIRS.get(slug, slug)
            return staging_root / "saves" / core_dir
        if layout == "mister":
            mister_dir = MISTER_SYSTEM_DIRS.get(slug, slug.upper())
            return staging_root / "saves" / mister_dir
        return staging_root / "saves" / slug

    def _link_roms_to_staging(
        self,
        staging_root: Path,
        carts: list[DetectedCart],
        rom_indexes: dict[str, dict[str, RomMatch]],
    ) -> None:
        """Create best-effort ROM symlinks in `<staging>/roms/<system>/` for 1Retro ROM hashing."""
        if not self.dest_cfg.link_roms:
            return
        for cart in carts:
            rom_index = rom_indexes.get(cart.profile.cart_id, {})
            for rom in rom_index.values():
                rom_dir = staging_root / "roms" / rom.system_slug
                rom_dir.mkdir(parents=True, exist_ok=True)
                link_path = rom_dir / rom.path.name
                try:
                    if link_path.is_symlink():
                        if link_path.resolve() == rom.path.resolve():
                            continue
                        link_path.unlink()
                    elif link_path.exists():
                        continue
                    os.symlink(rom.path, link_path)
                except OSError:
                    # Windows without symlink privileges or read-only target: skip silently
                    return

    def sync(
        self,
        card_root: Path,
        carts: list[DetectedCart],
        saves: list[DiscoveredSave],
        rom_indexes: dict[str, dict[str, RomMatch]],
        ctx: SyncContext,
    ) -> SyncReport:
        if self.mode == "webdav":
            dav_dest = WebDavDestination(self.dest_cfg, self.global_cfg, client=self._webdav_client)
            report = dav_dest.sync(card_root, carts, saves, rom_indexes, ctx)
            report.destination_type = "1retro:webdav"
            return report

        return self._sync_staged(card_root, carts, saves, rom_indexes, ctx)

    def _sync_staged(
        self,
        card_root: Path,
        carts: list[DetectedCart],
        saves: list[DiscoveredSave],
        rom_indexes: dict[str, dict[str, RomMatch]],
        ctx: SyncContext,
    ) -> SyncReport:
        dcfg = self.dest_cfg
        save_format = dcfg.effective_save_format
        staging_root = self._staging_root(ctx)
        allowed = {s.lower() for s in dcfg.systems} if dcfg.systems else set()

        report = SyncReport(
            card_root=str(card_root),
            destination_name=self.name,
            destination_type=f"1retro:{self.mode}",
            carts_detected=[c.profile.display_name for c in carts],
            dry_run=ctx.cfg.dry_run,
        )
        if not carts:
            return report

        if not ctx.cfg.dry_run:
            staging_root.mkdir(parents=True, exist_ok=True)
            self._link_roms_to_staging(staging_root, carts, rom_indexes)

        # Track each SD save's mapped staging path and pre-CLI state
        staged_map: list[tuple[DiscoveredSave, Path, str, str | None, str | None]] = []
        handled_staging_paths: set[Path] = set()
        synced_stems_by_cart: dict[str, set[str]] = {c.profile.cart_id: set() for c in carts}

        # --- Phase A: EverDrive SD -> 1Retro staging (push local-only changes) ---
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
                probe = convert_from_everdrive(
                    local_raw,
                    save.path.name,
                    save.system_slug,
                    target_format=save_format,
                    preserved_rtc_footer=rtc_footer,
                )
                stage_dir = self._save_subdir_for_system(staging_root, save.system_slug)
                stage_path = stage_dir / probe.filename
                handled_staging_paths.add(stage_path.resolve() if stage_path.exists() else stage_path)

                existing_stage_bytes = stage_path.read_bytes() if stage_path.is_file() else None
                if existing_stage_bytes is not None and save.system_slug == "n64" and save_format == "retroarch":
                    converted_out = convert_from_everdrive(
                        local_raw,
                        save.path.name,
                        save.system_slug,
                        target_format=save_format,
                        existing_target_bytes=existing_stage_bytes,
                        preserved_rtc_footer=rtc_footer,
                    )
                else:
                    converted_out = probe

                state_key = SyncStateStore.key_for(
                    save.game_stem, dcfg.slot_name, save.system_slug, destination_name=self.name
                )
                baseline = ctx.state.get(state_key)
                base_local = (baseline.get("local_sha256") or baseline.get("sha256")) if baseline else None
                base_stage = baseline.get("remote_sha256") if baseline else None

                local_sha = save.sha256
                out_sha = sha256_bytes(converted_out.data)
                pre_stage_sha = sha256_bytes(existing_stage_bytes) if existing_stage_bytes is not None else None

                pushed_to_stage = False
                if existing_stage_bytes is None:
                    # Brand-new save not in staging yet -> write converted save into staging
                    if not ctx.cfg.dry_run:
                        atomic_write_verified(stage_path, converted_out.data, verify=ctx.cfg.verify_writes)
                    pushed_to_stage = True
                    pre_stage_sha = out_sha
                    report.uploaded += 1
                    if converted_out.converted:
                        report.conversions += 1
                    report.actions.append(
                        SyncAction(
                            "uploaded",
                            save.rel_path,
                            save.system_slug,
                            f"staged for 1Retro ({stage_path.name})"
                            f"{'; ' + converted_out.note if converted_out.note else ''}"
                            f"{' (dry-run)' if ctx.cfg.dry_run else ''}",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                elif out_sha == pre_stage_sha:
                    # Already matches staging before CLI run
                    pass
                elif dcfg.force_upload or (base_stage == pre_stage_sha and base_local != local_sha):
                    # Only SD card changed since last sync -> update staging
                    if not ctx.cfg.dry_run:
                        atomic_write_verified(stage_path, converted_out.data, verify=ctx.cfg.verify_writes)
                    pushed_to_stage = True
                    pre_stage_sha = out_sha
                    report.uploaded += 1
                    if converted_out.converted:
                        report.conversions += 1
                    report.actions.append(
                        SyncAction(
                            "uploaded",
                            save.rel_path,
                            save.system_slug,
                            f"updated 1Retro staging ({stage_path.name})"
                            f"{'; ' + converted_out.note if converted_out.note else ''}"
                            f"{' (dry-run)' if ctx.cfg.dry_run else ''}",
                            converted=converted_out.converted,
                            destination=self.name,
                        )
                    )
                elif base_local == local_sha and base_stage != pre_stage_sha:
                    # Staging already has a newer save from 1Retro (e.g. Desktop app or prior pull)
                    # Handled in Phase C below!
                    pass
                else:
                    # Conflict between SD card and existing staging file before CLI sync
                    policy = dcfg.conflict_policy.lower()
                    if policy == "keep_local":
                        if not ctx.cfg.dry_run:
                            atomic_write_verified(stage_path, converted_out.data, verify=ctx.cfg.verify_writes)
                        pushed_to_stage = True
                        pre_stage_sha = out_sha
                        report.uploaded += 1
                        if converted_out.converted:
                            report.conversions += 1
                        report.actions.append(
                            SyncAction(
                                "uploaded",
                                save.rel_path,
                                save.system_slug,
                                "conflict resolved: keep_local -> staged for 1Retro",
                                converted=converted_out.converted,
                                destination=self.name,
                            )
                        )
                    elif policy in ("keep_cloud", "backup_and_pull"):
                        # Let Phase C pull staging back to SD with backup
                        pass
                    else:
                        report.conflicts += 1
                        report.actions.append(
                            SyncAction(
                                "conflict",
                                save.rel_path,
                                save.system_slug,
                                f"diverged from 1Retro staging ({stage_path.name}); SD card untouched",
                                destination=self.name,
                            )
                        )
                        continue

                staged_map.append((save, stage_path, state_key, pre_stage_sha, "pushed" if pushed_to_stage else "existing"))
            except Exception as exc:
                report.errors += 1
                report.actions.append(
                    SyncAction("error", save.rel_path, save.system_slug, str(exc), destination=self.name)
                )
                logger.exception("1Retro staging error for %s", save.rel_path)

        # --- Phase B: Invoke `1retro` CLI (only in `cli` mode and non-dry-run) ---
        if self.mode == "cli":
            if ctx.cfg.dry_run:
                logger.info("[DRY-RUN] Would run 1Retro CLI sync in %s", staging_root)
            else:
                cli_ok, cli_err = self._run_one_retro_cli(staging_root)
                if not cli_ok:
                    report.errors += 1
                    report.actions.append(
                        SyncAction(
                            "error",
                            str(staging_root),
                            "1retro",
                            cli_err,
                            destination=self.name,
                        )
                    )
                    return report

        # --- Phase C: 1Retro staging -> EverDrive SD (pull cloud updates & new saves) ---
        for save, stage_path, state_key, pre_stage_sha, phase_a_status in staged_map:
            try:
                if not stage_path.is_file():
                    if phase_a_status == "existing":
                        report.up_to_date += 1
                    continue

                post_stage_bytes = stage_path.read_bytes()
                post_stage_sha = sha256_bytes(post_stage_bytes)

                # Determine whether staging changed (either before Phase B in folder mode or during CLI sync)
                baseline = ctx.state.get(state_key)
                base_local = (baseline.get("local_sha256") or baseline.get("sha256")) if baseline else None
                base_stage = baseline.get("remote_sha256") if baseline else None

                local_sha = save.sha256
                stage_changed_during_cli = pre_stage_sha is not None and post_stage_sha != pre_stage_sha
                stage_newer_before_cli = (
                    phase_a_status == "existing"
                    and (
                        (base_local == local_sha and base_stage != post_stage_sha)
                        or (dcfg.conflict_policy.lower() in ("keep_cloud", "backup_and_pull") and base_stage != post_stage_sha)
                    )
                )

                should_pull = dcfg.bidirectional and (stage_changed_during_cli or stage_newer_before_cli)

                if should_pull:
                    preferred_chip = (
                        detect_n64_chip(save.path.name, save.path.read_bytes()) if save.system_slug == "n64" else None
                    )
                    converted_in = convert_to_everdrive(
                        post_stage_bytes,
                        stage_path.name,
                        save.system_slug,
                        source_format=save_format,
                        preferred_ext=save.path.suffix.lower(),
                        preferred_n64_chip=preferred_chip,
                    )
                    if sha256_bytes(converted_in.data) == local_sha:
                        # Content is identical after conversion (e.g. only RTC timestamp changed!)
                        if not ctx.cfg.dry_run:
                            if converted_in.stripped_rtc_footer and dcfg.preserve_rtc_footer:
                                ctx.rtc_store.save_footer(
                                    self.name, save.system_slug, save.game_stem, converted_in.stripped_rtc_footer
                                )
                            ctx.state.put(
                                state_key,
                                local_sha256=local_sha,
                                remote_sha256=post_stage_sha,
                                slot_name=dcfg.slot_name,
                                system_slug=save.system_slug,
                                rel_path=save.rel_path,
                                destination_name=self.name,
                            )
                        if phase_a_status != "pushed":
                            report.up_to_date += 1
                            report.actions.append(
                                SyncAction(
                                    "up_to_date",
                                    save.rel_path,
                                    save.system_slug,
                                    "matches 1Retro after conversion",
                                    destination=self.name,
                                )
                            )
                        continue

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
                                f"<- 1Retro ({stage_path.name}) (dry-run)"
                                f"{'; ' + converted_in.note if converted_in.note else ''}",
                                converted=converted_in.converted,
                                destination=self.name,
                            )
                        )
                        continue

                    backup_entry = ctx.backups.create_backup(
                        source_file=save.path,
                        card_root=card_root,
                        cart_id=save.cart.profile.cart_id,
                        reason="1retro-cloud-update",
                        snapshot_id=ctx.snapshot_id,
                    )
                    report.backups_created += 1

                    written_sha = atomic_write_verified(save.path, converted_in.data, verify=ctx.cfg.verify_writes)
                    if converted_in.stripped_rtc_footer and dcfg.preserve_rtc_footer:
                        ctx.rtc_store.save_footer(
                            self.name, save.system_slug, save.game_stem, converted_in.stripped_rtc_footer
                        )
                    ctx.state.put(
                        state_key,
                        local_sha256=written_sha,
                        remote_sha256=post_stage_sha,
                        slot_name=dcfg.slot_name,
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
                            f"pulled from 1Retro ({stage_path.name})"
                            f"{'; ' + converted_in.note if converted_in.note else ''}",
                            backup_path=str(backup_entry.backup_path),
                            converted=converted_in.converted,
                            destination=self.name,
                        )
                    )
                else:
                    # Baseline update for pushed or unchanged saves
                    if not ctx.cfg.dry_run:
                        ctx.state.put(
                            state_key,
                            local_sha256=local_sha,
                            remote_sha256=post_stage_sha,
                            slot_name=dcfg.slot_name,
                            system_slug=save.system_slug,
                            rel_path=save.rel_path,
                            destination_name=self.name,
                        )
                    if phase_a_status != "pushed":
                        report.up_to_date += 1
                        report.actions.append(
                            SyncAction(
                                "up_to_date",
                                save.rel_path,
                                save.system_slug,
                                "in sync with 1Retro",
                                destination=self.name,
                            )
                        )
            except Exception as exc:
                report.errors += 1
                report.actions.append(
                    SyncAction("error", save.rel_path, save.system_slug, str(exc), destination=self.name)
                )
                logger.exception("1Retro pull error for %s", save.rel_path)

        # --- Phase D: Restore cloud-only saves from 1Retro staging onto the SD card ---
        if dcfg.bidirectional and dcfg.restore_missing_saves:
            self._restore_missing_from_staging(
                staging_root=staging_root,
                carts=carts,
                rom_indexes=rom_indexes,
                handled_staging_paths=handled_staging_paths,
                synced_stems_by_cart=synced_stems_by_cart,
                allowed=allowed,
                ctx=ctx,
                report=report,
            )

        return report

    def _run_one_retro_cli(self, staging_root: Path) -> tuple[bool, str]:
        dcfg = self.dest_cfg
        cli_bin = dcfg.cli_bin.strip() or "1retro"
        extra_args = list(dcfg.cli_args) if dcfg.cli_args else ["sync"]
        cmd = [cli_bin, *extra_args]
        env = dict(os.environ)
        env["ONE_RETRO_STAGING_DIR"] = str(staging_root)
        env["ONE_RETRO_SAVES_DIR"] = str(staging_root / "saves")
        env["ONE_RETRO_ROMS_DIR"] = str(staging_root / "roms")
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(staging_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=max(60, dcfg.timeout_seconds * 4),
            )
        except FileNotFoundError:
            return False, (
                f"1Retro CLI binary '{cli_bin}' not found on PATH. "
                "Download it from https://1retro.com/downloads/ or set cli_bin / use mode='webdav' or mode='folder'."
            )
        except subprocess.TimeoutExpired:
            return False, f"1Retro CLI command timed out: {' '.join(cmd)}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:400]
            return False, f"1Retro CLI exited {proc.returncode}: {detail}"
        logger.debug("1Retro CLI output: %s", proc.stdout.strip()[:400])
        return True, ""

    def _restore_missing_from_staging(
        self,
        staging_root: Path,
        carts: list[DetectedCart],
        rom_indexes: dict[str, dict[str, RomMatch]],
        handled_staging_paths: set[Path],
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
                stage_dir = self._save_subdir_for_system(staging_root, system_slug)
                if not stage_dir.is_dir():
                    continue
                for stage_file in sorted(stage_dir.iterdir()):
                    if not stage_file.is_file() or stage_file.name.startswith("."):
                        continue
                    resolved = stage_file.resolve()
                    if resolved in handled_staging_paths or stage_file in handled_staging_paths:
                        continue
                    if stage_file.suffix.lower() not in (".srm", ".sav", ".eep", ".sra", ".fla", ".mpk", ".cpk", ".brm"):
                        continue

                    stem = stage_file.stem
                    norm_stem = normalize_stem(stem)
                    if norm_stem in synced_stems_by_cart.get(cart.profile.cart_id, set()):
                        continue

                    matched_rom = rom_index.get(norm_stem)
                    if dcfg.restore_only_for_present_roms and matched_rom is None:
                        continue

                    target_stem = matched_rom.stem if matched_rom else stem
                    try:
                        raw_stage = stage_file.read_bytes()
                        converted_in = convert_to_everdrive(
                            raw_stage,
                            stage_file.name,
                            system_slug,
                            source_format=save_format,
                        )
                        ext = preferred_everdrive_extension(
                            cart, system_slug, payload_size=len(converted_in.data)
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
                                    f"<- 1Retro ({stage_file.name}) (dry-run)",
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
                            remote_sha256=sha256_file(stage_file),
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
                                f"restored from 1Retro ({stage_file.name})"
                                f"{'; ' + converted_in.note if converted_in.note else ''}",
                                converted=converted_in.converted,
                                destination=self.name,
                            )
                        )
                    except Exception as exc:
                        report.errors += 1
                        report.actions.append(
                            SyncAction("error", stage_file.name, system_slug, str(exc), destination=self.name)
                        )
                        logger.exception("1Retro restore error for %s", stage_file)
