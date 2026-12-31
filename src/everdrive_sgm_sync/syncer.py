"""Multi-destination bidirectional sync orchestrator for EverDrive SD cards."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .backups import BackupManager
from .client import RetroSaveManagerClient
from .config import DestinationConfig, SyncConfig
from .destinations import (
    RetroSaveManagerDestination,
    RtcSidecarStore,
    SaveDestination,
    SyncAction,
    SyncContext,
    SyncReport,
    SyncStateStore,
    create_destination,
)
from .everdrive import scan_everdrive_saves

__all__ = [
    "SyncAction",
    "SyncReport",
    "SyncStateStore",
    "sync_card",
    "sync_card_all",
]


def sync_card_all(
    card_root: Path,
    cfg: SyncConfig,
    destination_names: list[str] | None = None,
    destination_instances: list[SaveDestination] | None = None,
) -> list[SyncReport]:
    """Scan an EverDrive SD card and sync it across all enabled (or selected) destinations.

    Re-scans the SD card between destinations whenever an earlier destination writes or
    restores a save so subsequent destinations see the updated SD card state.
    """
    fingerprint = cfg.ensure_fingerprint()
    state = SyncStateStore(cfg.state_dir)
    backups = BackupManager(cfg.backup_dir, max_backups=cfg.max_backups)
    rtc_store = RtcSidecarStore(cfg.state_dir)
    snapshot_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    if destination_instances is not None:
        destinations = list(destination_instances)
    else:
        dest_cfgs: list[DestinationConfig] = cfg.resolved_destinations(selected_names=destination_names)
        destinations = [create_destination(dcfg, cfg) for dcfg in dest_cfgs]

    if not destinations:
        return []

    carts, saves, rom_indexes = scan_everdrive_saves(
        card_root=card_root,
        include_patterns=cfg.include_patterns,
        exclude_patterns=cfg.exclude_patterns,
        pattern_regex=cfg.pattern_regex,
        allowed_systems=cfg.systems,
    )

    reports: list[SyncReport] = []
    for idx, dest in enumerate(destinations):
        # If an earlier destination updated the SD card, refresh our scan before the next destination
        if idx > 0 and reports and (reports[-1].downloaded > 0 or reports[-1].restored > 0) and not cfg.dry_run:
            carts, saves, rom_indexes = scan_everdrive_saves(
                card_root=card_root,
                include_patterns=cfg.include_patterns,
                exclude_patterns=cfg.exclude_patterns,
                pattern_regex=cfg.pattern_regex,
                allowed_systems=cfg.systems,
            )

        ctx = SyncContext(
            cfg=cfg,
            dest_cfg=dest.dest_cfg,
            state=state,
            backups=backups,
            rtc_store=rtc_store,
            fingerprint=fingerprint,
            snapshot_id=snapshot_id,
        )
        report = dest.sync(card_root, carts, saves, rom_indexes, ctx)
        reports.append(report)

    if not cfg.dry_run:
        state.save()
    return reports


def sync_card(
    card_root: Path,
    cfg: SyncConfig,
    client: RetroSaveManagerClient | None = None,
    destination_name: str | None = None,
) -> SyncReport:
    """Backwards-compatible single-destination sync entry point."""
    dest_cfgs = cfg.resolved_destinations(selected_names=[destination_name] if destination_name else None)
    if not dest_cfgs:
        return SyncReport(card_root=str(card_root), dry_run=cfg.dry_run)

    first = dest_cfgs[0]
    if client is not None and first.dest_type.lower() in ("retrosavemanager", "rsm", "sgm", "sgm-helper"):
        dest_instance: SaveDestination = RetroSaveManagerDestination(first, cfg, client=client)
        reports = sync_card_all(card_root, cfg, destination_instances=[dest_instance])
    else:
        reports = sync_card_all(card_root, cfg, destination_names=[first.name])
    return reports[0]
