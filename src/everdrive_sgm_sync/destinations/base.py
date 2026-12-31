"""Base abstractions, shared state stores, and report types for sync destinations."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..backups import BackupManager
from ..everdrive import DetectedCart, DiscoveredSave, RomMatch

if TYPE_CHECKING:
    from ..config import DestinationConfig, SyncConfig


@dataclass
class SyncAction:
    action: str  # uploaded | downloaded | restored | conflict | up_to_date | skipped | error
    rel_path: str
    system_slug: str
    detail: str = ""
    backup_path: str | None = None
    converted: bool = False
    destination: str = ""


@dataclass
class SyncReport:
    card_root: str
    destination_name: str = "default"
    destination_type: str = "retrosavemanager"
    carts_detected: list[str] = field(default_factory=list)
    uploaded: int = 0
    downloaded: int = 0
    restored: int = 0
    conflicts: int = 0
    up_to_date: int = 0
    skipped: int = 0
    errors: int = 0
    backups_created: int = 0
    conversions: int = 0
    dry_run: bool = False
    actions: list[SyncAction] = field(default_factory=list)

    def summary_line(self) -> str:
        prefix = "[DRY-RUN] " if self.dry_run else ""
        carts = ", ".join(self.carts_detected) if self.carts_detected else "none"
        conv = f", {self.conversions} converted" if self.conversions else ""
        return (
            f"{prefix}[{self.destination_name}:{self.destination_type}] EverDrive sync ({carts}): "
            f"{self.uploaded} uploaded, {self.downloaded} downloaded, "
            f"{self.restored} restored, {self.up_to_date} up-to-date, "
            f"{self.conflicts} conflicts, {self.backups_created} backups{conv}, "
            f"{self.skipped} skipped, {self.errors} errors"
        )


class SyncStateStore:
    """Persists per-destination, per-save baselines for 3-way bidirectional sync."""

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
    def key_for(
        item_id: str,
        slot_name: str,
        system_slug: str,
        destination_name: str = "default",
    ) -> str:
        return f"{destination_name.lower()}:{system_slug.lower()}:{item_id.lower()}:{slot_name}"

    def get(self, key: str, legacy_key: str | None = None) -> dict[str, Any] | None:
        if key in self._data:
            return self._data[key]
        if legacy_key and legacy_key in self._data:
            return self._data[legacy_key]
        return None

    def put(
        self,
        key: str,
        local_sha256: str,
        remote_sha256: str | None = None,
        rom_sha1: str = "",
        slot_name: str = "default",
        system_slug: str = "",
        save_id: str | None = None,
        version: int | None = None,
        rel_path: str = "",
        destination_name: str = "default",
        extra: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "sha256": local_sha256,
            "local_sha256": local_sha256,
            "remote_sha256": remote_sha256 or local_sha256,
            "rom_sha1": rom_sha1,
            "slot_name": slot_name,
            "system_slug": system_slug,
            "save_id": save_id,
            "version": version,
            "rel_path": rel_path,
            "destination": destination_name,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            entry.update(extra)
        self._data[key] = entry


class RtcSidecarStore:
    """Stores stripped emulator RTC footers locally so GB/GBC/GBA round-trips stay lossless."""

    def __init__(self, state_dir: Path) -> None:
        self.root = state_dir / "rtc_footers"

    def _path_for(self, destination_name: str, system_slug: str, game_stem: str) -> Path:
        digest = hashlib.sha256(f"{destination_name}:{system_slug}:{game_stem.lower()}".encode("utf-8")).hexdigest()[:24]
        return self.root / f"{digest}.rtc"

    def save_footer(self, destination_name: str, system_slug: str, game_stem: str, footer: bytes) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._path_for(destination_name, system_slug, game_stem).write_bytes(footer)

    def load_footer(self, destination_name: str, system_slug: str, game_stem: str) -> bytes | None:
        path = self._path_for(destination_name, system_slug, game_stem)
        if not path.is_file():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None


@dataclass
class SyncContext:
    cfg: SyncConfig
    dest_cfg: DestinationConfig
    state: SyncStateStore
    backups: BackupManager
    rtc_store: RtcSidecarStore
    fingerprint: str
    snapshot_id: str


class SaveDestination(ABC):
    """Abstract base class implemented by all cloud/local retro save sync destinations."""

    def __init__(self, dest_cfg: DestinationConfig, global_cfg: SyncConfig) -> None:
        self.dest_cfg = dest_cfg
        self.global_cfg = global_cfg

    @property
    def name(self) -> str:
        return self.dest_cfg.name

    @property
    def dest_type(self) -> str:
        return self.dest_cfg.dest_type

    @abstractmethod
    def sync(
        self,
        card_root: Path,
        carts: list[DetectedCart],
        saves: list[DiscoveredSave],
        rom_indexes: dict[str, dict[str, RomMatch]],
        ctx: SyncContext,
    ) -> SyncReport:
        """Execute bidirectional sync for a single mounted EverDrive SD card."""

    def describe(self) -> str:
        fmt = self.dest_cfg.save_format
        return f"{self.name} ({self.dest_type}, format={fmt})"
