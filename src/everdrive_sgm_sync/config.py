"""Configuration loading for everdrive-sgm-sync.

Supports:
- Native TOML config (`config.toml`)
- Existing SGM-Helper INI config (`config.ini`) for zero-duplication setup
- Environment variable overrides (`ED_SGM_*`)
"""

from __future__ import annotations

import configparser
import os
import platform
import socket
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_CONFIG_DIR = Path.home() / ".config" / "everdrive-sgm-sync"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "everdrive-sgm-sync"


def default_config_path() -> Path:
    if platform.system() == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "everdrive-sgm-sync" / "config.toml"
    elif platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "everdrive-sgm-sync" / "config.toml"
    return DEFAULT_CONFIG_DIR / "config.toml"


def default_state_dir() -> Path:
    if platform.system() == "Windows":
        local_appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if local_appdata:
            return Path(local_appdata) / "everdrive-sgm-sync" / "state"
    elif platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "everdrive-sgm-sync" / "state"
    return DEFAULT_DATA_DIR / "state"


def default_backup_dir() -> Path:
    return default_state_dir().parent / "backups"


@dataclass
class SyncConfig:
    # RetroSaveManager connection
    server_url: str = "http://127.0.0.1:80"
    route_prefix: str = ""
    email: str = ""
    app_password: str = ""
    token: str = ""
    device_type: str = "everdrive"
    device_name: str = field(default_factory=lambda: f"{socket.gethostname()}-everdrive")
    fingerprint: str = ""
    slot_name: str = "default"
    timeout_seconds: int = 30

    # Local storage
    state_dir: Path = field(default_factory=default_state_dir)
    backup_dir: Path = field(default_factory=default_backup_dir)
    max_backups: int = 25

    # Pattern matching & EverDrive detection
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=lambda: ["*.tmp", "*.bak", ".*"])
    pattern_regex: str = ""
    systems: list[str] = field(default_factory=list)

    # Bidirectional sync options
    bidirectional: bool = True
    restore_missing_saves: bool = True
    restore_only_for_present_roms: bool = True
    conflict_policy: str = "report"  # report | keep_local | keep_cloud | backup_and_pull
    dry_run: bool = False
    force_upload: bool = False
    verify_writes: bool = True

    # Background watcher options
    poll_interval_seconds: float = 3.0
    settle_delay_seconds: float = 2.0
    watch_roots: list[Path] = field(default_factory=list)
    notify: bool = True

    # Optional SGM-Helper CLI bridge
    sgm_helper_bin: str = ""

    @property
    def normalized_server_url(self) -> str:
        url = self.server_url.strip().rstrip("/")
        if url and "://" not in url:
            url = f"http://{url}"
        return url

    @property
    def normalized_route_prefix(self) -> str:
        prefix = self.route_prefix.strip().rstrip("/")
        if not prefix or prefix == "/":
            return ""
        if not prefix.startswith("/"):
            prefix = f"/{prefix}"
        return prefix

    def ensure_fingerprint(self) -> str:
        """Return a stable device fingerprint, persisting one in state_dir if missing."""
        if self.fingerprint.strip():
            return self.fingerprint.strip()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fp_file = self.state_dir / "fingerprint"
        if fp_file.exists():
            stored = fp_file.read_text(encoding="utf-8").strip()
            if stored:
                self.fingerprint = stored
                return stored
        generated = f"ed-{socket.gethostname().lower()}-{uuid.uuid4().hex[:12]}"
        fp_file.write_text(generated + "\n", encoding="utf-8")
        self.fingerprint = generated
        return generated


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def load_sgm_ini(path: Path, cfg: SyncConfig) -> SyncConfig:
    """Import connection settings from an existing SGM-Helper config.ini file."""
    raw = path.read_text(encoding="utf-8")
    # SGM-Helper config.ini has global keys before any [section] header.
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string("[global]\n" + raw)
    g = parser["global"]

    host = _strip_quotes(g.get("URL", ""))
    port = _strip_quotes(g.get("PORT", ""))
    if host:
        if "://" in host:
            cfg.server_url = host
        elif port:
            cfg.server_url = f"http://{host}:{port}"
        else:
            cfg.server_url = f"http://{host}"

    if g.get("ROUTE_PREFIX"):
        cfg.route_prefix = _strip_quotes(g.get("ROUTE_PREFIX", ""))
    if g.get("EMAIL"):
        cfg.email = _strip_quotes(g.get("EMAIL", ""))
    if g.get("APP_PASSWORD"):
        cfg.app_password = _strip_quotes(g.get("APP_PASSWORD", ""))
    if g.get("FORCE_UPLOAD"):
        cfg.force_upload = _parse_bool(_strip_quotes(g.get("FORCE_UPLOAD", "")), cfg.force_upload)
    if g.get("DRY_RUN"):
        cfg.dry_run = _parse_bool(_strip_quotes(g.get("DRY_RUN", "")), cfg.dry_run)
    return cfg


def load_config(config_path: Path | None = None, sgm_ini_path: Path | None = None) -> SyncConfig:
    """Load configuration from TOML, optional SGM-Helper INI, and environment variables."""
    cfg = SyncConfig()

    if sgm_ini_path and sgm_ini_path.exists():
        load_sgm_ini(sgm_ini_path, cfg)

    target = config_path or default_config_path()
    if target.exists():
        if target.suffix.lower() == ".ini":
            load_sgm_ini(target, cfg)
        else:
            with target.open("rb") as fh:
                data = tomllib.load(fh)
            _apply_toml_dict(cfg, data)

    _apply_env_overrides(cfg)
    return cfg


def _apply_toml_dict(cfg: SyncConfig, data: dict[str, Any]) -> None:
    server = data.get("server", {})
    if isinstance(server, dict):
        if "url" in server:
            cfg.server_url = str(server["url"])
        if "route_prefix" in server:
            cfg.route_prefix = str(server["route_prefix"])
        if "email" in server:
            cfg.email = str(server["email"])
        if "app_password" in server:
            cfg.app_password = str(server["app_password"])
        if "token" in server:
            cfg.token = str(server["token"])
        if "device_type" in server:
            cfg.device_type = str(server["device_type"])
        if "device_name" in server:
            cfg.device_name = str(server["device_name"])
        if "fingerprint" in server:
            cfg.fingerprint = str(server["fingerprint"])
        if "slot_name" in server:
            cfg.slot_name = str(server["slot_name"])
        if "timeout_seconds" in server:
            cfg.timeout_seconds = int(server["timeout_seconds"])
        if "sgm_config_ini" in server and server["sgm_config_ini"]:
            ini_path = Path(str(server["sgm_config_ini"])).expanduser()
            if ini_path.exists():
                load_sgm_ini(ini_path, cfg)

    storage = data.get("storage", {})
    if isinstance(storage, dict):
        if "state_dir" in storage:
            cfg.state_dir = Path(str(storage["state_dir"])).expanduser()
        if "backup_dir" in storage:
            cfg.backup_dir = Path(str(storage["backup_dir"])).expanduser()
        if "max_backups" in storage:
            cfg.max_backups = int(storage["max_backups"])

    scanner = data.get("scanner", {})
    if isinstance(scanner, dict):
        if "include_patterns" in scanner:
            cfg.include_patterns = [str(p) for p in scanner["include_patterns"]]
        if "exclude_patterns" in scanner:
            cfg.exclude_patterns = [str(p) for p in scanner["exclude_patterns"]]
        if "pattern_regex" in scanner:
            cfg.pattern_regex = str(scanner["pattern_regex"])
        if "systems" in scanner:
            cfg.systems = [str(s).lower() for s in scanner["systems"]]

    sync = data.get("sync", {})
    if isinstance(sync, dict):
        if "bidirectional" in sync:
            cfg.bidirectional = _parse_bool(sync["bidirectional"], cfg.bidirectional)
        if "restore_missing_saves" in sync:
            cfg.restore_missing_saves = _parse_bool(sync["restore_missing_saves"], cfg.restore_missing_saves)
        if "restore_only_for_present_roms" in sync:
            cfg.restore_only_for_present_roms = _parse_bool(
                sync["restore_only_for_present_roms"], cfg.restore_only_for_present_roms
            )
        if "conflict_policy" in sync:
            cfg.conflict_policy = str(sync["conflict_policy"])
        if "dry_run" in sync:
            cfg.dry_run = _parse_bool(sync["dry_run"], cfg.dry_run)
        if "force_upload" in sync:
            cfg.force_upload = _parse_bool(sync["force_upload"], cfg.force_upload)
        if "verify_writes" in sync:
            cfg.verify_writes = _parse_bool(sync["verify_writes"], cfg.verify_writes)
        if "sgm_helper_bin" in sync:
            cfg.sgm_helper_bin = str(sync["sgm_helper_bin"])

    watcher = data.get("watcher", {})
    if isinstance(watcher, dict):
        if "poll_interval_seconds" in watcher:
            cfg.poll_interval_seconds = float(watcher["poll_interval_seconds"])
        if "settle_delay_seconds" in watcher:
            cfg.settle_delay_seconds = float(watcher["settle_delay_seconds"])
        if "watch_roots" in watcher:
            cfg.watch_roots = [Path(str(p)).expanduser() for p in watcher["watch_roots"]]
        if "notify" in watcher:
            cfg.notify = _parse_bool(watcher["notify"], cfg.notify)


def _apply_env_overrides(cfg: SyncConfig) -> None:
    if os.environ.get("ED_SGM_SERVER_URL"):
        cfg.server_url = os.environ["ED_SGM_SERVER_URL"]
    if os.environ.get("ED_SGM_ROUTE_PREFIX"):
        cfg.route_prefix = os.environ["ED_SGM_ROUTE_PREFIX"]
    if os.environ.get("ED_SGM_EMAIL"):
        cfg.email = os.environ["ED_SGM_EMAIL"]
    if os.environ.get("ED_SGM_APP_PASSWORD"):
        cfg.app_password = os.environ["ED_SGM_APP_PASSWORD"]
    if os.environ.get("ED_SGM_TOKEN"):
        cfg.token = os.environ["ED_SGM_TOKEN"]
    if os.environ.get("ED_SGM_STATE_DIR"):
        cfg.state_dir = Path(os.environ["ED_SGM_STATE_DIR"]).expanduser()
    if os.environ.get("ED_SGM_BACKUP_DIR"):
        cfg.backup_dir = Path(os.environ["ED_SGM_BACKUP_DIR"]).expanduser()
    if os.environ.get("ED_SGM_CONFLICT_POLICY"):
        cfg.conflict_policy = os.environ["ED_SGM_CONFLICT_POLICY"]
    if os.environ.get("ED_SGM_HELPER_BIN"):
        cfg.sgm_helper_bin = os.environ["ED_SGM_HELPER_BIN"]


STARTER_CONFIG_TOML = """\
# everdrive-sgm-sync configuration
# Connects EverDrive SD cards directly to your self-hosted RetroSaveManager backend
# (or optionally delegates to an installed SGM-Helper binary).

[server]
url = "http://192.168.1.10:80"
route_prefix = ""          # Optional API prefix, e.g. "/v1"
email = ""                 # Optional when RetroSaveManager AUTH_MODE=disabled
app_password = ""          # Or run `everdrive-sgm-sync login` to save a token
slot_name = "default"
device_type = "everdrive"
# sgm_config_ini = "/path/to/SGM-Helper/config.ini"  # Optional: reuse existing SGM-Helper config

[storage]
# state_dir = "~/.local/share/everdrive-sgm-sync/state"
# backup_dir = "~/.local/share/everdrive-sgm-sync/backups"
max_backups = 25

[scanner]
# Leave include_patterns empty to sync all saves detected in EverDrive save folders.
# Examples: ["*.srm", "Pokemon*", "Zelda*"]
include_patterns = []
exclude_patterns = ["*.tmp", "*.bak", ".*"]
pattern_regex = ""         # Optional regex matched against relative save path
# Restrict to specific system slugs, or leave empty for all EverDrive models:
# Supported: gameboy, gba, nes, snes, genesis, n64, pcengine
systems = []

[sync]
bidirectional = true
restore_missing_saves = true
restore_only_for_present_roms = true
# Conflict policy: "report" (safest), "keep_local", "keep_cloud", or "backup_and_pull"
conflict_policy = "report"
dry_run = false
force_upload = false
verify_writes = true
# Optional path to an installed sgm-helper binary if you prefer SGM-Helper CLI delegation:
sgm_helper_bin = ""

[watcher]
poll_interval_seconds = 3.0
settle_delay_seconds = 2.0
notify = true
# Optional extra mount parent directories to watch (auto-detects OS removable drives by default):
watch_roots = []
"""


def write_starter_config(target: Path, overwrite: bool = False) -> Path:
    if target.exists() and not overwrite:
        raise FileExistsError(f"Config already exists at {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STARTER_CONFIG_TOML, encoding="utf-8")
    return target
