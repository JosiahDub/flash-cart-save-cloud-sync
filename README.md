# everdrive-sgm-sync

Cross-platform background watcher and CLI tool that auto-detects **EverDrive SD cards** when inserted, scans save games matching EverDrive layouts and custom patterns, and bidirectionally syncs them with **[RetroSaveManager](https://github.com/joeblack2k/RetroSaveManager)** (or delegates to **[SGM-Helper](https://github.com/joeblack2k/SGM-Helper)**).

Zero third-party Python dependencies (Python 3.11+ standard library only).

## Supported EverDrive Layouts (Auto-Detected)

| Cartridge | Detected OS / Save Folders | Save Extensions |
| :--- | :--- | :--- |
| **EverDrive-GB / GB X3/X5/X7** | `GBCSYS/SAVE`, `EDGB/SAVE` | `.srm`, `.sav`, `.rtc`, `.snap` |
| **EverDrive-GBA X5 / Mini / Pro** | `GBASYS/SAVE`, `EDGBA/SAVE`, `EDGBA/gamedata` | `.sav`, `.srm`, `.fla`, `.eep`, `.rtc` |
| **EverDrive-N8 / N8 Pro (NES)** | `EDN8/SAVE`, `EDN8/gamedata`, `EDFC/SAVE` | `.sav`, `.srm`, `.snap` |
| **FXPAK Pro / SD2SNES / Super EverDrive** | `sd2snes/saves`, `SPED/SAVE`, `EDSNES/SAVE` | `.srm`, `.sav`, `.rtc` |
| **Mega EverDrive / Mega EverDrive Pro** | `MEGA/SAVE`, `MEGA/gamedata`, `MEDPRO/SAVE` | `.srm`, `.sav`, `.brm`, `.eep`, `.fla`, `.snap` |
| **EverDrive-64 (v2.5 / v3 / X5 / X7)** | `ED64/SAVE`, `ED64/gamedata` | `.eep`, `.sra`, `.fla`, `.mpk`, `.srm`, `.sav` |
| **Turbo EverDrive / Pro** | `TBED/SAVE`, `TBED/gamedata` | `.brm`, `.sav`, `.srm` |

## Safety Features

- **Verified pre-overwrite backups**: Before any cloud save overwrites an existing save on your SD card, the original save is copied to `<backup_dir>/<timestamp>/<cart_id>/...` and verified by SHA-256.
- **Atomic writes with read-back SHA-256 verification**: Prevents corrupt saves if an SD card reader glitches or is bumped mid-write.
- **3-way sync & conflict protection**: Tracks per-save baselines in `sync_state.json`. If both the SD card and RetroSaveManager changed since last sync, the conflict is reported via `POST /conflicts/report` and your SD card is left untouched by default (`conflict_policy = "report"`).
- **N64 payload-size extension mapping**: Restores N64 saves with EverDrive-native extensions (`512B/2KB -> .eep`, `32KB -> .sra`, `128KB -> .fla`, `768KB -> .mpk`).

## Installation

```bash
pip install -e .
```

Or run directly without installing:

```bash
PYTHONPATH=src python3 -m everdrive_sgm_sync --help
```

## Quick Start

1. **Create a configuration file** (or reuse an existing SGM-Helper `config.ini` via `--sgm-ini`):

   ```bash
   everdrive-sgm-sync init
   ```

   Edit `~/.config/everdrive-sgm-sync/config.toml` to point `url` at your RetroSaveManager server (e.g., `http://192.168.1.10:80`).

2. **Authenticate** (skip if RetroSaveManager runs with `AUTH_MODE=disabled`, or enable "Add helper" auto-enroll in the UI):

   ```bash
   everdrive-sgm-sync login --email you@example.com --app-password YOUR_APP_PASSWORD
   ```

3. **Preview what's on a plugged-in EverDrive SD card**:

   ```bash
   everdrive-sgm-sync scan
   everdrive-sgm-sync sync --dry-run
   ```

   Filter by glob or regex pattern if you only want specific games/extensions:

   ```bash
   everdrive-sgm-sync sync --pattern "Pokemon*" --pattern "*.srm" --dry-run
   everdrive-sgm-sync sync --regex "(Zelda|Metroid)" --dry-run
   ```

4. **Start the background SD card watcher**:

   ```bash
   everdrive-sgm-sync watch
   ```

   Or install it as an OS background service (Linux `systemd --user`, macOS `launchd`, Windows Task Scheduler):

   ```bash
   everdrive-sgm-sync service print
   everdrive-sgm-sync service install
   ```

5. **Inspect or restore pre-overwrite backups**:

   ```bash
   everdrive-sgm-sync backups list
   everdrive-sgm-sync backups restore <SNAPSHOT_ID> /path/to/sd-card
   ```

## Optional SGM-Helper CLI Delegation

If you already run `sgm-windows-helper`, `sgm-steamdeck-helper`, or `sgm-mister-helper` and want the watcher to delegate the sync step to it (while still auto-detecting EverDrive SD cards on insert and taking pre-sync local backups), set `sgm_helper_bin` in `config.toml` or pass `--sgm-helper-bin /path/to/sgm-helper`.
