"""Configuration loading for multi-destination EverDrive save syncing.

Supports:
- Multi-destination TOML config (`[[destinations]]`) for RetroSaveManager, 1Retro, and WebDAV
- Legacy single-server `[server]` TOML config (backwards-compatible)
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
class DestinationConfig:
    """Configuration for a single cloud/local retro save sync destination."""

    name: str
    dest_type: str = "retrosavemanager"  # retrosavemanager | 1retro | webdav
    enabled: bool = True

    # Save format conversion profile: "" (auto), "native", "everdrive", "retroarch", "mister", "mupen"
    save_format: str = ""
    preserve_rtc_footer: bool = True

    # Per-destination sync overrides
    systems: list[str] = field(default_factory=list)
    bidirectional: bool = True
    restore_missing_saves: bool = True
    restore_only_for_present_roms: bool = True
    conflict_policy: str = "report"  # report | keep_local | keep_cloud | backup_and_pull
    force_upload: bool = False
    slot_name: str = "default"
    timeout_seconds: int = 30

    # Connection details (RetroSaveManager / WebDAV)
    url: str = ""
    route_prefix: str = ""
    email: str = ""
    app_password: str = ""
    token: str = ""
    username: str = ""
    password: str = ""
    device_type: str = "everdrive"
    device_name: str = ""
    sgm_helper_bin: str = ""

    # 1Retro-specific options (mode = "cli" | "webdav" | "folder")
    mode: str = "cli"
    cli_bin: str = "1retro"
    cli_args: list[str] = field(default_factory=list)
    staging_dir: str = ""
    staging_layout: str = ""  # "" (auto from save_format), "retroarch", "mister", "system"
    link_roms: bool = True

    # WebDAV remote directory root
    remote_root: str = "saves"

    @property
    def normalized_url(self) -> str:
        raw = self.url.strip().rstrip("/")
        if raw and "://" not in raw:
            scheme = "https" if self.dest_type.lower() in ("1retro", "webdav") else "http"
            raw = f"{scheme}://{raw}"
        return raw

    @property
    def normalized_route_prefix(self) -> str:
        prefix = self.route_prefix.strip().rstrip("/")
        if not prefix or prefix == "/":
            return ""
        if not prefix.startswith("/"):
            prefix = f"/{prefix}"
        return prefix

    @property
    def effective_save_format(self) -> str:
        fmt = self.save_format.strip().lower()
        if fmt:
            return fmt
        kind = self.dest_type.strip().lower()
        if kind in ("1retro", "oneretro", "one-retro", "webdav"):
            return "retroarch"
        return "native"


@dataclass
class SyncConfig:
    # Default / legacy single-server RetroSaveManager fields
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

    # Global sync defaults (inherited by destinations unless overridden)
    bidirectional: bool = True
    restore_missing_saves: bool = True
    restore_only_for_present_roms: bool = True
    conflict_policy: str = "report"
    dry_run: bool = False
    force_upload: bool = False
    verify_writes: bool = True
    save_format: str = ""

    # Background watcher options
    poll_interval_seconds: float = 3.0
    settle_delay_seconds: float = 2.0
    watch_roots: list[Path] = field(default_factory=list)
    notify: bool = True

    # Optional legacy SGM-Helper CLI bridge
    sgm_helper_bin: str = ""

    # Multi-destination list
    destinations: list[DestinationConfig] = field(default_factory=list)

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

    def default_destination(self) -> DestinationConfig:
        """Build a backwards-compatible default RetroSaveManager destination from top-level fields."""
        return DestinationConfig(
            name="default",
            dest_type="retrosavemanager",
            enabled=True,
            save_format=self.save_format or "native",
            systems=list(self.systems),
            bidirectional=self.bidirectional,
            restore_missing_saves=self.restore_missing_saves,
            restore_only_for_present_roms=self.restore_only_for_present_roms,
            conflict_policy=self.conflict_policy,
            force_upload=self.force_upload,
            slot_name=self.slot_name,
            timeout_seconds=self.timeout_seconds,
            url=self.server_url,
            route_prefix=self.route_prefix,
            email=self.email,
            app_password=self.app_password,
            token=self.token,
            device_type=self.device_type,
            device_name=self.device_name,
            sgm_helper_bin=self.sgm_helper_bin,
        )

    def resolved_destinations(self, selected_names: list[str] | None = None) -> list[DestinationConfig]:
        """Return the active list of destinations (falling back to default RetroSaveManager)."""
        pool = list(self.destinations) if self.destinations else [self.default_destination()]
        if selected_names:
            wanted = {n.strip().lower() for n in selected_names if n.strip()}
            matched = [d for d in pool if d.name.lower() in wanted]
            found_names = {d.name.lower() for d in matched}
            missing = sorted(wanted - found_names)
            if missing:
                available = ", ".join(d.name for d in pool) or "none"
                raise ValueError(
                    f"Unknown destination(s): {', '.join(missing)}. Configured destinations: {available}"
                )
            return matched
        return [d for d in pool if d.enabled]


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


def _parse_destination_entry(entry: dict[str, Any], cfg: SyncConfig, index: int) -> DestinationConfig:
    dest_type = str(entry.get("type", "retrosavemanager")).strip().lower()
    name = str(entry.get("name") or f"{dest_type}-{index + 1}").strip()

    dcfg = DestinationConfig(
        name=name,
        dest_type=dest_type,
        enabled=_parse_bool(entry.get("enabled", True), True),
        save_format=str(entry.get("save_format", cfg.save_format)),
        preserve_rtc_footer=_parse_bool(entry.get("preserve_rtc_footer", True), True),
        systems=[str(s).lower() for s in entry.get("systems", cfg.systems)],
        bidirectional=_parse_bool(entry.get("bidirectional", cfg.bidirectional), cfg.bidirectional),
        restore_missing_saves=_parse_bool(
            entry.get("restore_missing_saves", cfg.restore_missing_saves), cfg.restore_missing_saves
        ),
        restore_only_for_present_roms=_parse_bool(
            entry.get("restore_only_for_present_roms", cfg.restore_only_for_present_roms),
            cfg.restore_only_for_present_roms,
        ),
        conflict_policy=str(entry.get("conflict_policy", cfg.conflict_policy)),
        force_upload=_parse_bool(entry.get("force_upload", cfg.force_upload), cfg.force_upload),
        slot_name=str(entry.get("slot_name", cfg.slot_name)),
        timeout_seconds=int(entry.get("timeout_seconds", cfg.timeout_seconds)),
        url=str(entry.get("url", "")),
        route_prefix=str(entry.get("route_prefix", "")),
        email=str(entry.get("email", "")),
        app_password=str(entry.get("app_password", "")),
        token=str(entry.get("token", "")),
        username=str(entry.get("username", "")),
        password=str(entry.get("password", "")),
        device_type=str(entry.get("device_type", cfg.device_type)),
        device_name=str(entry.get("device_name", cfg.device_name)),
        sgm_helper_bin=str(entry.get("sgm_helper_bin", "")),
        mode=str(entry.get("mode", "cli")),
        cli_bin=str(entry.get("cli_bin", "1retro")),
        cli_args=[str(a) for a in entry.get("cli_args", [])],
        staging_dir=str(entry.get("staging_dir", "")),
        staging_layout=str(entry.get("staging_layout", "")),
        link_roms=_parse_bool(entry.get("link_roms", True), True),
        remote_root=str(entry.get("remote_root", "saves")),
    )

    # Optional: import RetroSaveManager connection fields from an SGM-Helper config.ini
    if entry.get("sgm_config_ini"):
        ini_path = Path(str(entry["sgm_config_ini"])).expanduser()
        if ini_path.exists():
            tmp = SyncConfig()
            load_sgm_ini(ini_path, tmp)
            if not dcfg.url:
                dcfg.url = tmp.server_url
            if not dcfg.route_prefix:
                dcfg.route_prefix = tmp.route_prefix
            if not dcfg.email:
                dcfg.email = tmp.email
            if not dcfg.app_password:
                dcfg.app_password = tmp.app_password

    return dcfg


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
        if "save_format" in sync:
            cfg.save_format = str(sync["save_format"])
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

    # Multi-destination array: [[destinations]]
    raw_dests = data.get("destinations", [])
    if isinstance(raw_dests, list) and raw_dests:
        cfg.destinations = [
            _parse_destination_entry(item, cfg, idx)
            for idx, item in enumerate(raw_dests)
            if isinstance(item, dict)
        ]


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
# flash-cart-save-cloud-sync configuration
# Sync EverDrive SD cards to one or more cloud/self-hosted retro save destinations
# with automatic save format conversions and verified pre-overwrite backups.

[storage]
# state_dir = "~/.local/share/everdrive-sgm-sync/state"
# backup_dir = "~/.local/share/everdrive-sgm-sync/backups"
max_backups = 25

[scanner]
# Leave include_patterns empty to sync all saves in detected EverDrive save folders.
# Examples: ["*.srm", "Pokemon*", "Zelda*"]
include_patterns = []
exclude_patterns = ["*.tmp", "*.bak", ".*"]
pattern_regex = ""         # Optional regex matched against relative save path
# Restrict to specific systems or leave empty for all EverDrive models:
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

[watcher]
poll_interval_seconds = 3.0
settle_delay_seconds = 2.0
notify = true
watch_roots = []

# ==============================================================================
# Destinations — enable one or multiple destinations simultaneously!
# Each destination tracks its own 3-way sync state and save format conversion.
#
# Supported save_format values:
#   "native"    : EverDrive-native bytes & extensions (.eep/.sra/.fla/.srm/.sav)
#   "retroarch" : RetroArch .srm (packs/extracts N64 0x48800 .srm + 32-bit word swap)
#   "mister"    : MiSTer .sav (32-bit word-swapped N64 SRAM/FlashRAM)
#   "mupen"     : Standalone N64 word-swapped .eep/.sra/.fla/.mpk
# ==============================================================================

[[destinations]]
name = "homelab-rsm"
type = "retrosavemanager"
enabled = true
url = "http://192.168.1.10:80"
route_prefix = ""
email = ""
app_password = ""
slot_name = "default"
save_format = "native"     # RetroSaveManager converts server-side via emulatorProfile=everdrive
# sgm_config_ini = "/path/to/SGM-Helper/config.ini"
# sgm_helper_bin = "/path/to/sgm-windows-helper"

[[destinations]]
name = "my-1retro"
type = "1retro"
enabled = false            # Flip to true once 1Retro is configured!
# Mode options:
#   "cli"    : stages converted saves into staging_dir and runs `1retro sync`
#   "webdav" : syncs directly to your 1Retro WebDAV URL (no CLI binary required)
#   "folder" : syncs with a local folder watched by the 1Retro Desktop menu-bar app
mode = "cli"
save_format = "retroarch"  # Converts N64 .eep/.sra/.fla <-> RetroArch .srm + strips GB/GBA RTC footers
preserve_rtc_footer = true
cli_bin = "1retro"
cli_args = ["sync"]
# staging_dir = "~/.local/share/everdrive-sgm-sync/1retro/my-1retro"
# staging_layout = "retroarch"  # "retroarch" | "mister" | "system"
link_roms = true

# Example 1Retro WebDAV destination:
# [[destinations]]
# name = "1retro-webdav"
# type = "1retro"
# enabled = false
# mode = "webdav"
# url = "https://webdav.1retro.com"
# username = "you@example.com"
# password = "your-webdav-password"
# remote_root = "saves"
# save_format = "retroarch"
"""


def write_starter_config(target: Path, overwrite: bool = False) -> Path:
    if target.exists() and not overwrite:
        raise FileExistsError(f"Config already exists at {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STARTER_CONFIG_TOML, encoding="utf-8")
    return target
