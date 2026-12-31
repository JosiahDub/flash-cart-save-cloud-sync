"""Command-line interface for everdrive-sgm-sync."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
from pathlib import Path

from . import __version__
from .backups import BackupManager
from .client import ApiError, RetroSaveManagerClient, save_auth_token
from .config import SyncConfig, default_config_path, load_config, write_starter_config
from .everdrive import detect_everdrive_carts, scan_everdrive_saves
from .service import install_service, render_service_for_current_os
from .syncer import sync_card
from .watcher import EverDriveWatcher, discover_candidate_volumes


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _apply_cli_overrides(cfg: SyncConfig, args: argparse.Namespace) -> SyncConfig:
    if getattr(args, "server", None):
        cfg.server_url = args.server
    if getattr(args, "route_prefix", None) is not None:
        cfg.route_prefix = args.route_prefix
    if getattr(args, "pattern", None):
        cfg.include_patterns = list(args.pattern)
    if getattr(args, "exclude", None):
        cfg.exclude_patterns = list(args.exclude)
    if getattr(args, "regex", None):
        cfg.pattern_regex = args.regex
    if getattr(args, "systems", None):
        cfg.systems = [s.strip().lower() for s in args.systems.split(",") if s.strip()]
    if getattr(args, "dry_run", False):
        cfg.dry_run = True
    if getattr(args, "force_upload", False):
        cfg.force_upload = True
    if getattr(args, "one_way", False):
        cfg.bidirectional = False
    if getattr(args, "conflict_policy", None):
        cfg.conflict_policy = args.conflict_policy
    if getattr(args, "sgm_helper_bin", None):
        cfg.sgm_helper_bin = args.sgm_helper_bin
    if getattr(args, "poll_interval", None) is not None:
        cfg.poll_interval_seconds = args.poll_interval
    if getattr(args, "no_notify", False):
        cfg.notify = False
    if getattr(args, "watch_root", None):
        cfg.watch_roots = [Path(p).expanduser() for p in args.watch_root]
    return cfg


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.config).expanduser() if args.config else default_config_path()
    try:
        written = write_starter_config(target, overwrite=args.force)
    except FileExistsError as exc:
        print(f"Error: {exc} (use --force to overwrite)", file=sys.stderr)
        return 1
    print(f"Wrote starter configuration to {written}")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    cfg = _apply_cli_overrides(
        load_config(
            config_path=Path(args.config).expanduser() if args.config else None,
            sgm_ini_path=Path(args.sgm_ini).expanduser() if args.sgm_ini else None,
        ),
        args,
    )
    email = args.email or cfg.email or input("RetroSaveManager email: ").strip()
    app_password = args.app_password or cfg.app_password or getpass.getpass("App password: ").strip()
    client = RetroSaveManagerClient(
        base_url=cfg.normalized_server_url,
        route_prefix=cfg.normalized_route_prefix,
        timeout_seconds=cfg.timeout_seconds,
    )
    try:
        token = client.login_app_password(email, app_password)
    except ApiError as exc:
        print(f"Login failed: {exc}", file=sys.stderr)
        return 1
    auth_path = save_auth_token(cfg.state_dir, token, email=email)
    print(f"Authenticated successfully. Token saved to {auth_path}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = _apply_cli_overrides(
        load_config(
            config_path=Path(args.config).expanduser() if args.config else None,
            sgm_ini_path=Path(args.sgm_ini).expanduser() if args.sgm_ini else None,
        ),
        args,
    )
    targets = [Path(args.path).expanduser()] if args.path else discover_candidate_volumes(cfg.watch_roots)
    if not targets:
        print("No removable volumes found.")
        return 0

    results = []
    for root in targets:
        carts, saves, rom_indexes = scan_everdrive_saves(
            card_root=root,
            include_patterns=cfg.include_patterns,
            exclude_patterns=cfg.exclude_patterns,
            pattern_regex=cfg.pattern_regex,
            allowed_systems=cfg.systems,
        )
        if not carts:
            continue
        results.append(
            {
                "card_root": str(root),
                "carts": [
                    {
                        "cart_id": c.profile.cart_id,
                        "name": c.profile.display_name,
                        "system": c.profile.system_slug,
                        "os_dir": str(c.os_dir),
                        "save_dirs": [str(d) for d in c.save_dirs],
                        "roms_indexed": len(rom_indexes.get(c.profile.cart_id, {})),
                    }
                    for c in carts
                ],
                "saves": [
                    {
                        "rel_path": s.rel_path,
                        "system": s.system_slug,
                        "game_stem": s.game_stem,
                        "size_bytes": s.size_bytes,
                        "sha256": s.sha256,
                        "rom_matched": str(s.rom.path) if s.rom else None,
                    }
                    for s in saves
                ],
            }
        )

    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    if not results:
        print("No EverDrive SD cards detected.")
        return 0

    for entry in results:
        print(f"SD Card: {entry['card_root']}")
        for cart in entry["carts"]:
            print(f"  Cart: {cart['name']} [{cart['system']}] (ROMs indexed: {cart['roms_indexed']})")
            for sd in cart["save_dirs"]:
                print(f"    Save dir: {sd}")
        print(f"  Matched saves ({len(entry['saves'])}):")
        for s in entry["saves"]:
            rom_tag = "ROM matched" if s["rom_matched"] else "no local ROM (will use /rom/lookup)"
            print(f"    - {s['rel_path']} [{s['system']}, {s['size_bytes']} B, {rom_tag}]")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = _apply_cli_overrides(
        load_config(
            config_path=Path(args.config).expanduser() if args.config else None,
            sgm_ini_path=Path(args.sgm_ini).expanduser() if args.sgm_ini else None,
        ),
        args,
    )
    if args.path:
        targets = [Path(args.path).expanduser()]
    else:
        targets = [
            v for v in discover_candidate_volumes(cfg.watch_roots)
            if detect_everdrive_carts(v, allowed_systems=cfg.systems)
        ]

    if not targets:
        print("No EverDrive SD cards detected.")
        return 0

    exit_code = 0
    for root in targets:
        report = sync_card(root, cfg)
        print(report.summary_line())
        for action in report.actions:
            extra = f" ({action.detail})" if action.detail else ""
            bkp = f" [backup: {action.backup_path}]" if action.backup_path else ""
            print(f"  [{action.action.upper():10}] {action.rel_path}{extra}{bkp}")
        if report.errors > 0:
            exit_code = 1
    return exit_code


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = _apply_cli_overrides(
        load_config(
            config_path=Path(args.config).expanduser() if args.config else None,
            sgm_ini_path=Path(args.sgm_ini).expanduser() if args.sgm_ini else None,
        ),
        args,
    )
    watcher = EverDriveWatcher(cfg)
    watcher.run_forever(max_cycles=args.max_cycles)
    return 0


def cmd_backups(args: argparse.Namespace) -> int:
    cfg = load_config(
        config_path=Path(args.config).expanduser() if args.config else None,
        sgm_ini_path=Path(args.sgm_ini).expanduser() if args.sgm_ini else None,
    )
    bm = BackupManager(cfg.backup_dir, max_backups=cfg.max_backups)
    entries = bm.list_backups()

    if args.backup_cmd == "list":
        if not entries:
            print(f"No backups found in {cfg.backup_dir}")
            return 0
        for idx, entry in enumerate(entries, start=1):
            print(
                f"{idx:3}. [{entry.snapshot_id}] ({entry.cart_id}) {entry.original_rel_path} "
                f"sha256={entry.sha256[:12]}..."
            )
        return 0

    if args.backup_cmd == "restore":
        matches = [
            e for e in entries
            if e.snapshot_id == args.snapshot
            and (not args.file or args.file in e.original_rel_path)
        ]
        if not matches:
            print(f"No backup entries found for snapshot '{args.snapshot}'", file=sys.stderr)
            return 1
        card_root = Path(args.target).expanduser()
        for entry in matches:
            restored = bm.restore_backup(entry, card_root)
            print(f"Restored {restored} (from {entry.snapshot_id})")
        return 0
    return 1


def cmd_service(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    if args.service_cmd == "print":
        kind, text = render_service_for_current_os(cfg_path if cfg_path.exists() else None)
        print(f"# Target service type: {kind}\n")
        print(text)
        return 0
    if args.service_cmd == "install":
        msg = install_service(cfg_path if cfg_path.exists() else None)
        print(msg)
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="everdrive-sgm-sync",
        description="Auto-detect EverDrive SD cards, match save patterns, and sync with RetroSaveManager / SGM-Helper.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", help="Path to config.toml (or SGM-Helper config.ini)")
    parser.add_argument("--sgm-ini", help="Path to an existing SGM-Helper config.ini to import server settings from")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Write a starter config.toml file")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")
    p_init.set_defaults(func=cmd_init)

    # login
    p_login = sub.add_parser("login", help="Authenticate with RetroSaveManager using email + app password")
    p_login.add_argument("--server", help="RetroSaveManager server URL (e.g. http://192.168.1.10:80)")
    p_login.add_argument("--route-prefix", help="Optional API route prefix (e.g. /v1)")
    p_login.add_argument("--email", help="Account email")
    p_login.add_argument("--app-password", help="RetroSaveManager app password")
    p_login.set_defaults(func=cmd_login)

    # Shared scanner flags
    def add_scanner_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--pattern", action="append", help="Glob pattern to include (repeatable, e.g. '*.srm' 'Pokemon*')")
        p.add_argument("--exclude", action="append", help="Glob pattern to exclude (repeatable)")
        p.add_argument("--regex", help="Regex matched against relative save path")
        p.add_argument("--systems", help="Comma-separated system slugs to include (e.g. n64,snes,gba)")

    # scan
    p_scan = sub.add_parser("scan", help="Scan an SD card (or all mounted removable drives) for EverDrive saves")
    p_scan.add_argument("path", nargs="?", help="Optional SD card mount path (auto-detects all removable drives if omitted)")
    p_scan.add_argument("--json", action="store_true", help="Output scan results as JSON")
    add_scanner_flags(p_scan)
    p_scan.set_defaults(func=cmd_scan)

    # sync
    p_sync = sub.add_parser("sync", help="Run a one-shot bidirectional sync for an EverDrive SD card")
    p_sync.add_argument("path", nargs="?", help="Optional SD card mount path (auto-detects if omitted)")
    p_sync.add_argument("--server", help="RetroSaveManager server URL")
    p_sync.add_argument("--route-prefix", help="Optional API route prefix")
    p_sync.add_argument("--dry-run", action="store_true", help="Simulate sync without modifying SD card or server")
    p_sync.add_argument("--force-upload", action="store_true", help="Always upload local SD card saves")
    p_sync.add_argument("--one-way", action="store_true", help="Upload only (disable cloud-to-SD downloads)")
    p_sync.add_argument(
        "--conflict-policy",
        choices=["report", "keep_local", "keep_cloud", "backup_and_pull"],
        help="How to handle save conflicts",
    )
    p_sync.add_argument("--sgm-helper-bin", help="Delegate sync to an installed SGM-Helper binary")
    add_scanner_flags(p_sync)
    p_sync.set_defaults(func=cmd_sync)

    # watch
    p_watch = sub.add_parser("watch", help="Run background watcher that auto-syncs EverDrive SD cards on insert")
    p_watch.add_argument("--server", help="RetroSaveManager server URL")
    p_watch.add_argument("--route-prefix", help="Optional API route prefix")
    p_watch.add_argument("--dry-run", action="store_true", help="Simulate syncs without writing")
    p_watch.add_argument("--poll-interval", type=float, help="Seconds between drive polls (default: 3.0)")
    p_watch.add_argument("--watch-root", action="append", help="Extra directory containing mounted SD cards to watch")
    p_watch.add_argument("--no-notify", action="store_true", help="Disable desktop notifications")
    p_watch.add_argument("--max-cycles", type=int, help="Stop after N poll cycles (useful for testing)")
    p_watch.add_argument(
        "--conflict-policy",
        choices=["report", "keep_local", "keep_cloud", "backup_and_pull"],
        help="How to handle save conflicts",
    )
    p_watch.add_argument("--sgm-helper-bin", help="Delegate sync to an installed SGM-Helper binary")
    add_scanner_flags(p_watch)
    p_watch.set_defaults(func=cmd_watch)

    # backups
    p_bkp = sub.add_parser("backups", help="Inspect or restore pre-overwrite local SD card save backups")
    bkp_sub = p_bkp.add_subparsers(dest="backup_cmd", required=True)
    bkp_sub.add_parser("list", help="List available pre-overwrite save backups")
    p_bkp_restore = bkp_sub.add_parser("restore", help="Restore a backed-up snapshot onto an SD card")
    p_bkp_restore.add_argument("snapshot", help="Snapshot ID (e.g. 20261231T163000Z)")
    p_bkp_restore.add_argument("target", help="Mounted EverDrive SD card root path")
    p_bkp_restore.add_argument("--file", help="Optional substring filter to restore only one save file")
    p_bkp.set_defaults(func=cmd_backups)

    # service
    p_svc = sub.add_parser("service", help="Print or install background OS service (systemd / launchd / Windows)")
    svc_sub = p_svc.add_subparsers(dest="service_cmd", required=True)
    svc_sub.add_parser("print", help="Print the service definition for the current OS")
    svc_sub.add_parser("install", help="Install and enable the background watcher service for the current OS")
    p_svc.set_defaults(func=cmd_service)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
