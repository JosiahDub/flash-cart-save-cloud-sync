"""Pre-overwrite backup manager with SHA-256 verification and retention pruning."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .everdrive import sha256_file


@dataclass
class BackupEntry:
    snapshot_id: str
    backup_path: Path
    original_rel_path: str
    cart_id: str
    sha256: str
    created_at: str


class BackupManager:
    """Creates verified timestamped backups of SD card saves before overwriting them."""

    def __init__(self, backup_root: Path, max_backups: int = 25) -> None:
        self.backup_root = backup_root
        self.max_backups = max(1, max_backups)

    def create_backup(
        self,
        source_file: Path,
        card_root: Path,
        cart_id: str,
        reason: str = "pre-overwrite",
        snapshot_id: str | None = None,
    ) -> BackupEntry:
        """Copy `source_file` into a timestamped backup directory and verify its SHA-256."""
        if not source_file.is_file():
            raise FileNotFoundError(f"Cannot back up missing file: {source_file}")

        now = datetime.now(timezone.utc)
        snap = snapshot_id or now.strftime("%Y%m%dT%H%M%SZ")
        rel_path = source_file.relative_to(card_root).as_posix()
        dest = self.backup_root / snap / cart_id / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)

        expected_hash = sha256_file(source_file)
        shutil.copy2(source_file, dest)
        actual_hash = sha256_file(dest)
        if actual_hash != expected_hash:
            dest.unlink(missing_ok=True)
            raise IOError(
                f"Backup verification failed for {source_file}: expected {expected_hash}, got {actual_hash}"
            )

        manifest_path = self.backup_root / snap / "manifest.json"
        entries = []
        if manifest_path.exists():
            try:
                entries = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                entries = []

        record = {
            "snapshot_id": snap,
            "cart_id": cart_id,
            "original_rel_path": rel_path,
            "backup_rel_path": dest.relative_to(self.backup_root).as_posix(),
            "sha256": expected_hash,
            "reason": reason,
            "created_at": now.isoformat(),
        }
        entries.append(record)
        manifest_path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")

        self.prune_old_snapshots()
        return BackupEntry(
            snapshot_id=snap,
            backup_path=dest,
            original_rel_path=rel_path,
            cart_id=cart_id,
            sha256=expected_hash,
            created_at=now.isoformat(),
        )

    def prune_old_snapshots(self) -> int:
        """Keep only the newest `max_backups` snapshot directories."""
        if not self.backup_root.is_dir():
            return 0
        snapshots = sorted(
            [p for p in self.backup_root.iterdir() if p.is_dir() and not p.name.startswith(".")],
            key=lambda p: p.name,
            reverse=True,
        )
        removed = 0
        for stale in snapshots[self.max_backups :]:
            shutil.rmtree(stale, ignore_errors=True)
            removed += 1
        return removed

    def list_backups(self) -> list[BackupEntry]:
        if not self.backup_root.is_dir():
            return []
        result: list[BackupEntry] = []
        for snap_dir in sorted(self.backup_root.iterdir(), key=lambda p: p.name, reverse=True):
            if not snap_dir.is_dir():
                continue
            manifest_path = snap_dir / "manifest.json"
            if not manifest_path.exists():
                continue
            try:
                records = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for rec in records:
                bpath = self.backup_root / rec.get("backup_rel_path", "")
                if bpath.is_file():
                    result.append(
                        BackupEntry(
                            snapshot_id=rec.get("snapshot_id", snap_dir.name),
                            backup_path=bpath,
                            original_rel_path=rec.get("original_rel_path", ""),
                            cart_id=rec.get("cart_id", ""),
                            sha256=rec.get("sha256", ""),
                            created_at=rec.get("created_at", ""),
                        )
                    )
        return result

    def restore_backup(self, backup_entry: BackupEntry, target_card_root: Path) -> Path:
        """Restore a backed-up save atomically back to the target SD card."""
        dest = target_card_root / backup_entry.original_rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = backup_entry.backup_path.read_bytes()
        atomic_write_verified(dest, data, verify=True)
        return dest


def atomic_write_verified(target: Path, data: bytes, verify: bool = True) -> str:
    """Write `data` to `target` atomically via temp file + fsync + replace, verifying SHA-256."""
    import hashlib

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    expected = hashlib.sha256(data).hexdigest()
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if verify:
        actual = sha256_file(target)
        if actual != expected:
            raise IOError(
                f"Write verification failed for {target}: expected SHA-256 {expected}, got {actual}"
            )
    return expected
