"""OS background service unit generators and installers (systemd, launchd, Windows Task Scheduler)."""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path


def _exec_command(config_path: Path | None) -> list[str]:
    exe = shutil.which("everdrive-sgm-sync")
    if exe:
        cmd = [exe]
    else:
        cmd = [sys.executable, "-m", "everdrive_sgm_sync"]
    if config_path:
        cmd.extend(["--config", str(config_path)])
    cmd.append("watch")
    return cmd


def render_systemd_unit(config_path: Path | None = None) -> str:
    cmd = " ".join(f'"{part}"' if " " in part else part for part in _exec_command(config_path))
    return f"""[Unit]
Description=EverDrive SD Card RetroSaveManager Sync Watcher
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={cmd}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def render_launchd_plist(config_path: Path | None = None) -> str:
    args_xml = "\n".join(f"        <string>{part}</string>" for part in _exec_command(config_path))
    log_dir = Path.home() / "Library" / "Logs" / "everdrive-sgm-sync"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.everdrive.sgm.sync</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log_dir}/stdout.log</string>
    <key>StandardErrorPath</key>
    <string>{log_dir}/stderr.log</string>
</dict>
</plist>
"""


def render_windows_task_command(config_path: Path | None = None) -> str:
    cmd = " ".join(f'"{part}"' for part in _exec_command(config_path))
    return (
        'schtasks /Create /TN "EverDriveSGMSync" /SC ONLOGON /RL LIMITED /F '
        f'/TR "{cmd}"'
    )


def render_service_for_current_os(config_path: Path | None = None) -> tuple[str, str]:
    system = platform.system()
    if system == "Linux":
        return "systemd", render_systemd_unit(config_path)
    if system == "Darwin":
        return "launchd", render_launchd_plist(config_path)
    return "windows-schtasks", render_windows_task_command(config_path)


def install_service(config_path: Path | None = None) -> str:
    system = platform.system()
    if system == "Linux":
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_path = unit_dir / "everdrive-sgm-sync.service"
        unit_path.write_text(render_systemd_unit(config_path), encoding="utf-8")
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            subprocess.run(["systemctl", "--user", "enable", "--now", "everdrive-sgm-sync.service"], check=False)
        return f"Installed systemd user service at {unit_path}"

    if system == "Darwin":
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        log_dir = Path.home() / "Library" / "Logs" / "everdrive-sgm-sync"
        log_dir.mkdir(parents=True, exist_ok=True)
        plist_path = plist_dir / "com.everdrive.sgm.sync.plist"
        plist_path.write_text(render_launchd_plist(config_path), encoding="utf-8")
        if shutil.which("launchctl"):
            subprocess.run(["launchctl", "unload", str(plist_path)], check=False)
            subprocess.run(["launchctl", "load", "-w", str(plist_path)], check=False)
        return f"Installed launchd agent at {plist_path}"

    if system == "Windows":
        cmd = _exec_command(config_path)
        tr = " ".join(f'"{p}"' for p in cmd)
        subprocess.run(
            ["schtasks", "/Create", "/TN", "EverDriveSGMSync", "/SC", "ONLOGON", "/RL", "LIMITED", "/F", "/TR", tr],
            check=True,
        )
        return "Installed Windows Scheduled Task 'EverDriveSGMSync' (runs at logon)"

    raise RuntimeError(f"Unsupported OS for service install: {system}")
