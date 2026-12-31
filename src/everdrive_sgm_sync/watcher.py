"""Cross-platform background watcher that auto-syncs EverDrive SD cards on insert."""

from __future__ import annotations

import contextlib
import ctypes
import getpass
import logging
import os
import platform
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable

from .client import RetroSaveManagerClient
from .config import SyncConfig
from .destinations import RetroSaveManagerDestination, SaveDestination
from .everdrive import detect_everdrive_carts
from .syncer import SyncReport, sync_card_all

logger = logging.getLogger(__name__)

DRIVE_REMOVABLE = 2


def discover_candidate_volumes(watch_roots: list[Path] | None = None) -> list[Path]:
    """Return currently mounted candidate removable volumes across Linux, macOS, and Windows."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen:
            return
        if path.is_dir():
            seen.add(resolved)
            candidates.append(path)

    # 1. Explicit user-configured watch roots (each child directory is treated as a mounted volume,
    #    and the root itself is also checked in case it's directly an SD card mount point)
    for root in watch_roots or []:
        if not root.is_dir():
            continue
        if detect_everdrive_carts(root):
            _add(root)
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    _add(child)
        except OSError:
            continue

    # If watch_roots were explicitly provided and the caller doesn't want OS drives mixed in,
    # we still discover OS drives unless ED_SGM_ONLY_WATCH_ROOTS=1.
    if watch_roots and os.environ.get("ED_SGM_ONLY_WATCH_ROOTS") == "1":
        return candidates

    system = platform.system()
    if system == "Linux":
        _discover_linux_volumes(_add)
    elif system == "Darwin":
        _discover_macos_volumes(_add)
    elif system == "Windows":
        _discover_windows_volumes(_add)

    return candidates


def _discover_linux_volumes(add_fn: Callable[[Path], None]) -> None:
    user = getpass.getuser()
    mount_parents = [
        Path("/run/media") / user,
        Path("/media") / user,
        Path("/media"),
        Path("/mnt"),
    ]
    for parent in mount_parents:
        if not parent.is_dir():
            continue
        try:
            for child in sorted(parent.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    add_fn(child)
        except OSError:
            continue

    # Also inspect /proc/mounts for removable FAT/exFAT filesystems mounted elsewhere
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.is_file():
        try:
            for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                device, mountpoint, fstype = parts[0], parts[1], parts[2]
                if fstype.lower() not in ("vfat", "exfat", "msdos", "fat32", "fuseblk", "ntfs", "ntfs3"):
                    continue
                if not device.startswith("/dev/"):
                    continue
                # Decode octal escapes like \040 for spaces in /proc/mounts
                decoded = mountpoint.encode("utf-8").decode("unicode_escape")
                mp = Path(decoded)
                if mp.parts[:2] in (("/", "boot"), ("/", "efi")):
                    continue
                add_fn(mp)
        except OSError:
            pass


def _discover_macos_volumes(add_fn: Callable[[Path], None]) -> None:
    volumes = Path("/Volumes")
    if not volumes.is_dir():
        return
    try:
        for child in sorted(volumes.iterdir()):
            if child.name.startswith("."):
                continue
            try:
                if child.is_symlink() and child.resolve() == Path("/"):
                    continue
            except OSError:
                continue
            if child.is_dir():
                add_fn(child)
    except OSError:
        pass


def _discover_windows_volumes(add_fn: Callable[[Path], None]) -> None:
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        bitmask = kernel32.GetLogicalDrives()
        for idx in range(26):
            if not (bitmask & (1 << idx)):
                continue
            letter = chr(ord("A") + idx)
            drive = f"{letter}:\\"
            drive_type = kernel32.GetDriveTypeW(drive)
            if drive_type == DRIVE_REMOVABLE:
                add_fn(Path(drive))
    except Exception:
        pass


def send_notification(title: str, message: str) -> None:
    """Best-effort cross-platform desktop notification."""
    system = platform.system()
    try:
        if system == "Linux" and shutil.which("notify-send"):
            subprocess.run(
                ["notify-send", "-a", "everdrive-sgm-sync", title, message],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        elif system == "Darwin" and shutil.which("osascript"):
            safe_title = title.replace('"', '\\"')
            safe_msg = message.replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        elif system == "Windows" and shutil.which("powershell"):
            safe_title = title.replace("'", "''")
            safe_msg = message.replace("'", "''")
            ps_script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] > $null; "
                "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
                "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                f"$tpl.SelectSingleNode('//text[@id=1]').InnerText = '{safe_title}'; "
                f"$tpl.SelectSingleNode('//text[@id=2]').InnerText = '{safe_msg}'; "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl); "
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('EverDrive SGM Sync').Show($toast)"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
    except Exception:
        pass


@contextlib.contextmanager
def sync_lock(state_dir: Path):
    """Advisory lockfile preventing overlapping syncs on the same machine."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "sync.lock"
    fd = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        os.close(fd)
        fd = None
        yield True
    except FileExistsError:
        # Check if lockfile is stale (> 10 minutes old)
        try:
            age = time.time() - lock_path.stat().st_mtime
            if age > 600:
                lock_path.unlink(missing_ok=True)
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
                os.close(fd)
                fd = None
                yield True
                return
        except OSError:
            pass
        yield False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if lock_path.exists():
            try:
                pid_text = lock_path.read_text(encoding="utf-8").strip()
                if pid_text == str(os.getpid()):
                    lock_path.unlink(missing_ok=True)
            except OSError:
                pass


class EverDriveWatcher:
    """Polls for newly inserted EverDrive SD cards and triggers bidirectional sync once per insertion."""

    def __init__(
        self,
        cfg: SyncConfig,
        client: RetroSaveManagerClient | None = None,
        on_report: Callable[[SyncReport], None] | None = None,
        volume_provider: Callable[[], list[Path]] | None = None,
        destination_names: list[str] | None = None,
        destination_instances: list[SaveDestination] | None = None,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.on_report = on_report
        self.destination_names = destination_names
        self.destination_instances = destination_instances
        self._volume_provider = volume_provider or (lambda: discover_candidate_volumes(cfg.watch_roots))
        self._synced_mounts: set[Path] = set()
        self._stop_requested = False

    def stop(self) -> None:
        self._stop_requested = True

    def poll_once(self) -> list[SyncReport]:
        """Run one detection & sync cycle; returns reports for any newly inserted EverDrive cards."""
        current_volumes = self._volume_provider()
        current_resolved = {self._norm(v): v for v in current_volumes}

        # Clear ejected volumes so re-inserting the same SD card later triggers a fresh sync
        ejected = [m for m in self._synced_mounts if m not in current_resolved]
        for m in ejected:
            logger.info("EverDrive SD card unmounted: %s", m)
            self._synced_mounts.discard(m)

        reports: list[SyncReport] = []
        for norm_path, vol_path in current_resolved.items():
            if norm_path in self._synced_mounts:
                continue

            carts = detect_everdrive_carts(vol_path, allowed_systems=self.cfg.systems)
            if not carts:
                continue

            cart_names = ", ".join(c.profile.display_name for c in carts)
            logger.info("Detected EverDrive SD card at %s (%s)", vol_path, cart_names)

            if self.cfg.settle_delay_seconds > 0:
                time.sleep(self.cfg.settle_delay_seconds)
                if not vol_path.is_dir():
                    logger.warning("Volume disappeared during settle delay: %s", vol_path)
                    continue

            if self.cfg.notify:
                send_notification("EverDrive Detected", f"Syncing {cart_names} at {vol_path}...")

            with sync_lock(self.cfg.state_dir) as acquired:
                if not acquired:
                    logger.warning("Another sync is already in progress; will retry %s on next poll", vol_path)
                    continue
                if self.destination_instances is not None:
                    card_reports = sync_card_all(
                        vol_path, self.cfg, destination_instances=self.destination_instances
                    )
                elif self.client is not None:
                    first = self.cfg.resolved_destinations(self.destination_names)[0]
                    card_reports = sync_card_all(
                        vol_path,
                        self.cfg,
                        destination_instances=[RetroSaveManagerDestination(first, self.cfg, client=self.client)],
                    )
                else:
                    card_reports = sync_card_all(
                        vol_path, self.cfg, destination_names=self.destination_names
                    )

            self._synced_mounts.add(norm_path)
            for report in card_reports:
                reports.append(report)
                logger.info("%s", report.summary_line())
                if self.cfg.notify:
                    send_notification("EverDrive Sync Complete", report.summary_line())
                if self.on_report:
                    self.on_report(report)

        return reports

    def run_forever(self, max_cycles: int | None = None) -> list[SyncReport]:
        """Continuously watch for EverDrive SD card insertions until stopped or max_cycles reached."""
        all_reports: list[SyncReport] = []

        def _handle_signal(signum: int, _frame: object) -> None:
            logger.info("Received signal %s; shutting down watcher...", signum)
            self._stop_requested = True

        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        try:
            if platform.system() != "Windows":
                signal.signal(signal.SIGINT, _handle_signal)
                signal.signal(signal.SIGTERM, _handle_signal)
            else:
                signal.signal(signal.SIGINT, _handle_signal)
        except ValueError:
            prev_int = prev_term = None

        cycles = 0
        dest_names = ", ".join(
            d.name for d in self.cfg.resolved_destinations(selected_names=self.destination_names)
        )
        logger.info(
            "Watching for EverDrive SD cards every %.1fs (destinations=%s)",
            self.cfg.poll_interval_seconds,
            dest_names or "none",
        )
        try:
            while not self._stop_requested:
                all_reports.extend(self.poll_once())
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                time.sleep(max(0.1, self.cfg.poll_interval_seconds))
        finally:
            if prev_int is not None:
                signal.signal(signal.SIGINT, prev_int)
            if prev_term is not None:
                signal.signal(signal.SIGTERM, prev_term)
        return all_reports

    @staticmethod
    def _norm(path: Path) -> Path:
        try:
            return path.resolve()
        except OSError:
            return path
