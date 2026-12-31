# flash-cart-save-cloud-sync (`everdrive-sgm-sync`)

Cross-platform background watcher and CLI that auto-detects **EverDrive SD cards** on insert, matches save games against EverDrive folder layouts and custom patterns, converts save formats automatically where needed, and bidirectionally syncs across **multiple cloud/self-hosted destinations**.

Zero third-party Python dependencies (Python 3.11+ standard library only).

## Supported Destinations

You can enable **one or multiple destinations simultaneously** in `config.toml` (each destination tracks its own 3-way sync baseline and format conversion profile):

| Destination Type | Modes | Default Save Format | Notes |
| :--- | :--- | :--- | :--- |
| **`retrosavemanager`** | Direct REST API or `sgm-helper` CLI bridge | `native` | Connects to self-hosted [RetroSaveManager](https://github.com/joeblack2k/RetroSaveManager) (`emulatorProfile=everdrive`); can import an existing [SGM-Helper](https://github.com/joeblack2k/SGM-Helper) `config.ini`. |
| **`1retro`** | `cli` (`1retro` CLI), `webdav`, or `folder` (1Retro Desktop app) | `retroarch` | Connects to [1Retro](https://1retro.com) via the official `1retro` CLI, 1Retro WebDAV, or a folder watched by the 1Retro Desktop menu-bar app, with automatic EverDrive ↔ emulator save conversion. |
| **`webdav`** | Direct HTTP/HTTPS WebDAV (`PROPFIND`/`MKCOL`/`GET`/`PUT`) | `retroarch` | Works with any generic WebDAV retro save server (RomM WebDAV, Nextcloud, etc.). |

## Automatic Save Format Conversions

Each destination chooses a `save_format` profile (`native`, `everdrive`, `retroarch`, `mister`, or `mupen`). Conversions run automatically in both directions (and manually via `everdrive-sgm-sync convert`):

| System | EverDrive Native | Target Conversion (`retroarch` / `mister` / `mupen`) |
| :--- | :--- | :--- |
| **Nintendo 64 (EverDrive-64)** | Console big-endian individual files: `.eep` (512B/2KB), `.sra` (32KB), `.fla` (128KB), `.mpk` (32KB) | **`retroarch`**: packs/extracts combined `0x48800` (296,960 B) `.srm` with 32-bit word-swap on SRAM & FlashRAM (preserving existing Controller Pak slots on merge).<br>**`mister` / `mupen`**: 32-bit word-swapped `.sra`/`.fla` + unswapped `.eep`/`.cpk`/`.mpk`. |
| **GB / GBC / GBA** | Bare power-of-2 SRAM (`.srm` / `.sav`) | Automatically strips appended emulator RTC footers (44B/48B GB MBC3, 16B mGBA S-3511A, 512B GBA_MiSTer) when writing back to EverDrive, and stores stripped RTC footers locally in `state_dir/rtc_footers/` so round-trips back to emulators preserve clock state. |
| **SNES / NES / Genesis / Sega CD / PC Engine** | `.srm`, `.sav`, `.brm` | Normalizes extensions per destination profile (`.srm` for `retroarch`, `.sav` for `mister`, `.brm` preserved for Sega CD). |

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

- **Verified pre-overwrite backups**: Before any destination overwrites a save on your SD card, the original file is copied to `<backup_dir>/<timestamp>/<cart_id>/...` and verified by SHA-256.
- **Atomic writes with read-back SHA-256 verification**: Prevents corrupted saves if a card reader glitches mid-write.
- **Per-destination 3-way conflict detection**: Each destination maintains its own baseline in `sync_state.json`. If both the SD card and a destination changed since last sync, conflicts are reported and the SD card is left untouched by default (`conflict_policy = "report"`).

## Quick Start

```bash
# 1. Generate a multi-destination config.toml
PYTHONPATH=src python3 -m everdrive_sgm_sync init

# 2. Inspect configured destinations
PYTHONPATH=src python3 -m everdrive_sgm_sync destinations

# 3. Authenticate with a destination
PYTHONPATH=src python3 -m everdrive_sgm_sync login -d homelab-rsm --email you@example.com --app-password YOUR_PASS
PYTHONPATH=src python3 -m everdrive_sgm_sync login -d my-1retro

# 4. Preview a plugged-in EverDrive SD card
PYTHONPATH=src python3 -m everdrive_sgm_sync scan
PYTHONPATH=src python3 -m everdrive_sgm_sync sync --dry-run

# 5. Sync to all enabled destinations (or target just one)
PYTHONPATH=src python3 -m everdrive_sgm_sync sync
PYTHONPATH=src python3 -m everdrive_sgm_sync sync -d my-1retro

# 6. Run or install the background SD card watcher
PYTHONPATH=src python3 -m everdrive_sgm_sync watch
PYTHONPATH=src python3 -m everdrive_sgm_sync service install

# 7. Manually convert a single save file
PYTHONPATH=src python3 -m everdrive_sgm_sync convert "Ocarina.sra" --system n64 --from everdrive --to retroarch -o "Ocarina.srm"
```

## Example Multi-Destination `config.toml`

```toml
[[destinations]]
name = "homelab-rsm"
type = "retrosavemanager"
enabled = true
url = "http://192.168.1.10:80"
save_format = "native"

[[destinations]]
name = "my-1retro"
type = "1retro"
enabled = true
mode = "cli"               # "cli" | "webdav" | "folder"
save_format = "retroarch"  # converts N64 .eep/.sra/.fla <-> RetroArch .srm + strips GB/GBA RTC
cli_bin = "1retro"
cli_args = ["sync"]
```

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
