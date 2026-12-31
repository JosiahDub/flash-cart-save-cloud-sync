"""EverDrive SD card layout auto-detection, pattern matching, and ROM indexing.

Supports all major Krikzz EverDrive / FXPAK Pro folder conventions (case-insensitive,
matching FAT32/exFAT SD cards):
- EverDrive-GB / GB X3/X5/X7 (`GBCSYS/SAVE`, `EDGB/SAVE`)
- EverDrive-GBA X5 / Mini / Pro (`GBASYS/SAVE`, `EDGBA/SAVE`, `EDGBA/gamedata`)
- EverDrive-N8 / N8 Pro (`EDN8/SAVE`, `EDN8/gamedata`, `EDFC/SAVE`)
- FXPAK Pro / SD2SNES / Super EverDrive (`sd2snes/saves`, `SPED/SAVE`, `EDSNES/SAVE`)
- Mega EverDrive / Mega EverDrive Pro (`MEGA/SAVE`, `MEGA/gamedata`)
- EverDrive-64 v2.5 / v3 / X5 / X7 (`ED64/SAVE`, `ED64/gamedata`)
- Turbo EverDrive / Pro (`TBED/SAVE`, `TBED/gamedata`)
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class EverDriveProfile:
    cart_id: str
    display_name: str
    system_slug: str
    os_dirs: tuple[str, ...]
    save_subdirs: tuple[str, ...]
    save_extensions: tuple[str, ...]
    rom_extensions: tuple[str, ...]
    default_save_ext: str
    nested_gamedata: bool = False


EVERDRIVE_PROFILES: tuple[EverDriveProfile, ...] = (
    EverDriveProfile(
        cart_id="everdrive-gb",
        display_name="EverDrive-GB / GB X-Series",
        system_slug="gameboy",
        os_dirs=("GBCSYS", "EDGB"),
        save_subdirs=("SAVE", "SAVES"),
        save_extensions=(".srm", ".sav", ".rtc", ".snap"),
        rom_extensions=(".gb", ".gbc"),
        default_save_ext=".srm",
    ),
    EverDriveProfile(
        cart_id="everdrive-gba",
        display_name="EverDrive-GBA X5 / Mini / Pro",
        system_slug="gba",
        os_dirs=("GBASYS", "EDGBA"),
        save_subdirs=("SAVE", "SAVES", "gamedata"),
        save_extensions=(".sav", ".srm", ".fla", ".eep", ".rtc"),
        rom_extensions=(".gba",),
        default_save_ext=".sav",
        nested_gamedata=True,
    ),
    EverDriveProfile(
        cart_id="everdrive-n8",
        display_name="EverDrive-N8 / N8 Pro (NES/Famicom)",
        system_slug="nes",
        os_dirs=("EDN8", "EDFC"),
        save_subdirs=("SAVE", "SAVES", "gamedata"),
        save_extensions=(".sav", ".srm", ".snap"),
        rom_extensions=(".nes", ".fds", ".unf"),
        default_save_ext=".sav",
        nested_gamedata=True,
    ),
    EverDriveProfile(
        cart_id="fxpak-snes",
        display_name="FXPAK Pro / SD2SNES / Super EverDrive",
        system_slug="snes",
        os_dirs=("sd2snes", "SPED", "EDSNES"),
        save_subdirs=("saves", "SAVE", "SAVES"),
        save_extensions=(".srm", ".sav", ".rtc"),
        rom_extensions=(".sfc", ".smc", ".bs"),
        default_save_ext=".srm",
    ),
    EverDriveProfile(
        cart_id="mega-everdrive",
        display_name="Mega EverDrive / Mega EverDrive Pro",
        system_slug="genesis",
        os_dirs=("MEGA", "MEDPRO"),
        save_subdirs=("SAVE", "SAVES", "gamedata"),
        save_extensions=(".srm", ".sav", ".brm", ".eep", ".fla", ".snap"),
        rom_extensions=(".md", ".gen", ".smd", ".bin", ".sms", ".32x", ".cue", ".chd"),
        default_save_ext=".srm",
        nested_gamedata=True,
    ),
    EverDriveProfile(
        cart_id="everdrive-64",
        display_name="EverDrive-64 (v2.5 / v3 / X5 / X7)",
        system_slug="n64",
        os_dirs=("ED64",),
        save_subdirs=("SAVE", "SAVES", "gamedata"),
        save_extensions=(".eep", ".sra", ".fla", ".mpk", ".srm", ".sav"),
        rom_extensions=(".z64", ".n64", ".v64"),
        default_save_ext=".srm",
        nested_gamedata=True,
    ),
    EverDriveProfile(
        cart_id="turbo-everdrive",
        display_name="Turbo EverDrive / Pro",
        system_slug="pcengine",
        os_dirs=("TBED",),
        save_subdirs=("SAVE", "SAVES", "gamedata"),
        save_extensions=(".brm", ".sav", ".srm"),
        rom_extensions=(".pce", ".sgx", ".cue"),
        default_save_ext=".brm",
        nested_gamedata=True,
    ),
)

# Extensions treated as auxiliary rather than primary cartridge SRAM saves when pairing
AUXILIARY_SAVE_EXTENSIONS = frozenset({".rtc", ".snap"})

# ROM subfolder / extension hints for multi-system carts like Mega EverDrive Pro
SEGA_EXT_TO_SYSTEM = {
    ".sms": "master-system",
    ".gg": "game-gear",
    ".32x": "sega-32x",
    ".cue": "sega-cd",
    ".chd": "sega-cd",
    ".iso": "sega-cd",
}


@dataclass
class DetectedCart:
    profile: EverDriveProfile
    card_root: Path
    os_dir: Path
    save_dirs: list[Path]

    @property
    def primary_save_dir(self) -> Path:
        if self.save_dirs:
            return self.save_dirs[0]
        # Default fallback save dir inside os_dir if card hasn't written a save yet
        return self.os_dir / self.profile.save_subdirs[0]


@dataclass
class RomMatch:
    path: Path
    stem: str
    system_slug: str
    _sha1: str | None = field(default=None, repr=False)
    _md5: str | None = field(default=None, repr=False)

    def hashes(self) -> tuple[str, str]:
        if self._sha1 is None or self._md5 is None:
            sha1 = hashlib.sha1()
            md5 = hashlib.md5()
            with self.path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    sha1.update(chunk)
                    md5.update(chunk)
            self._sha1 = sha1.hexdigest()
            self._md5 = md5.hexdigest()
        return self._sha1, self._md5


@dataclass
class DiscoveredSave:
    path: Path
    rel_path: str
    cart: DetectedCart
    system_slug: str
    game_stem: str
    size_bytes: int
    sha256: str
    rom: RomMatch | None = None

    @property
    def is_auxiliary(self) -> bool:
        return self.path.suffix.lower() in AUXILIARY_SAVE_EXTENSIONS


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_stem(name: str) -> str:
    """Normalize a ROM or save stem for resilient case-insensitive matching."""
    cleaned = name.strip().lower()
    # Strip trailing extension if present (e.g. `Game.gba.sav` -> `Game`)
    for rom_ext in (
        ".gb", ".gbc", ".gba", ".nes", ".fds", ".sfc", ".smc",
        ".md", ".gen", ".smd", ".bin", ".sms", ".32x", ".z64", ".n64", ".v64", ".pce",
    ):
        if cleaned.endswith(rom_ext):
            cleaned = cleaned[: -len(rom_ext)]
            break
    return re.sub(r"\s+", " ", cleaned)


def _find_child_ci(parent: Path, candidates: Iterable[str]) -> list[Path]:
    """Find subdirectories matching candidate names case-insensitively."""
    if not parent.is_dir():
        return []
    wanted = {c.lower(): idx for idx, c in enumerate(candidates)}
    found: list[tuple[int, Path]] = []
    try:
        entries = list(parent.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.is_dir():
            key = entry.name.lower()
            if key in wanted:
                found.append((wanted[key], entry))
    found.sort(key=lambda item: item[0])
    return [p for _, p in found]


def detect_everdrive_carts(card_root: Path, allowed_systems: list[str] | None = None) -> list[DetectedCart]:
    """Inspect a mounted volume root and return all detected EverDrive layouts."""
    if not card_root.is_dir():
        return []

    allowed = {s.strip().lower() for s in (allowed_systems or []) if s.strip()}
    detected: list[DetectedCart] = []

    for profile in EVERDRIVE_PROFILES:
        if allowed and profile.system_slug not in allowed:
            continue
        os_matches = _find_child_ci(card_root, profile.os_dirs)
        if not os_matches:
            continue
        for os_dir in os_matches:
            save_dirs = _find_child_ci(os_dir, profile.save_subdirs)
            detected.append(
                DetectedCart(
                    profile=profile,
                    card_root=card_root,
                    os_dir=os_dir,
                    save_dirs=save_dirs,
                )
            )
    return detected


def index_roms(card_root: Path, cart: DetectedCart) -> dict[str, RomMatch]:
    """Scan the SD card for ROMs belonging to `cart`, keyed by normalized stem."""
    rom_exts = {e.lower() for e in cart.profile.rom_extensions}
    os_dir_names = {d.lower() for p in EVERDRIVE_PROFILES for d in p.os_dirs}
    index: dict[str, RomMatch] = {}

    for root, dirs, files in os.walk(card_root):
        root_path = Path(root)
        # Skip EverDrive OS folders and hidden metadata dirs (.Spotlight-V100, System Volume Information, etc.)
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and d.lower() not in os_dir_names
            and d.lower() != "system volume information"
        ]
        for filename in files:
            if filename.startswith("."):
                continue
            file_path = root_path / filename
            ext = file_path.suffix.lower()
            if ext not in rom_exts:
                continue
            system_slug = cart.profile.system_slug
            if cart.profile.cart_id == "mega-everdrive" and ext in SEGA_EXT_TO_SYSTEM:
                system_slug = SEGA_EXT_TO_SYSTEM[ext]
            key = normalize_stem(file_path.stem)
            if key and key not in index:
                index[key] = RomMatch(path=file_path, stem=file_path.stem, system_slug=system_slug)
    return index


def _extract_game_stem(save_path: Path, save_dir: Path, nested_gamedata: bool) -> str:
    """Derive the game stem from a save file path, supporting both flat SAVE/ and nested gamedata/."""
    stem = save_path.stem
    # EverDrive Pro carts sometimes store `gamedata/<Game Name>/save.sav` or `bram.srm`
    generic_names = {"save", "sram", "bram", "eeprom", "flash", "backup", "cart", "battery"}
    if nested_gamedata and stem.lower() in generic_names and save_path.parent != save_dir:
        return save_path.parent.name
    # Handle double extensions like `Super Mario World.sfc.srm`
    for rom_ext in (
        ".gb", ".gbc", ".gba", ".nes", ".fds", ".sfc", ".smc",
        ".md", ".gen", ".smd", ".bin", ".sms", ".32x", ".z64", ".n64", ".v64", ".pce",
    ):
        if stem.lower().endswith(rom_ext):
            return stem[: -len(rom_ext)]
    return stem


def matches_patterns(
    rel_path: str,
    filename: str,
    include_patterns: list[str] | None = None,
    exclude_patterns: list[str] | None = None,
    pattern_regex: str = "",
) -> bool:
    """Return True if the save path matches user-configured include/exclude globs and regex."""
    rel_posix = rel_path.replace("\\", "/")

    for pattern in exclude_patterns or []:
        if fnmatch.fnmatch(filename, pattern) or fnmatch.fnmatch(rel_posix, pattern):
            return False

    if include_patterns:
        matched = any(
            fnmatch.fnmatch(filename, pattern)
            or fnmatch.fnmatch(rel_posix, pattern)
            or fnmatch.fnmatch(filename.lower(), pattern.lower())
            or fnmatch.fnmatch(rel_posix.lower(), pattern.lower())
            for pattern in include_patterns
        )
        if not matched:
            return False

    if pattern_regex:
        if not re.search(pattern_regex, rel_posix, flags=re.IGNORECASE):
            return False

    return True


def scan_everdrive_saves(
    card_root: Path,
    include_patterns: list[str] | None = None,
    exclude_patterns: list[str] | None = None,
    pattern_regex: str = "",
    allowed_systems: list[str] | None = None,
    include_auxiliary: bool = False,
) -> tuple[list[DetectedCart], list[DiscoveredSave], dict[str, dict[str, RomMatch]]]:
    """Auto-detect EverDrive carts on `card_root` and discover all matching save files.

    Returns:
        (detected_carts, discovered_saves, rom_indexes_by_cart_id)
    """
    carts = detect_everdrive_carts(card_root, allowed_systems=allowed_systems)
    saves: list[DiscoveredSave] = []
    rom_indexes: dict[str, dict[str, RomMatch]] = {}

    for cart in carts:
        rom_index = index_roms(card_root, cart)
        rom_indexes[cart.profile.cart_id] = rom_index
        valid_exts = {e.lower() for e in cart.profile.save_extensions}

        seen_paths: set[Path] = set()
        for save_dir in cart.save_dirs:
            if not save_dir.is_dir():
                continue
            for root, dirs, files in os.walk(save_dir):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for filename in sorted(files):
                    if filename.startswith("."):
                        continue
                    file_path = Path(root) / filename
                    if file_path in seen_paths:
                        continue
                    ext = file_path.suffix.lower()
                    if ext not in valid_exts:
                        continue
                    if not include_auxiliary and ext in AUXILIARY_SAVE_EXTENSIONS:
                        continue

                    rel_path = file_path.relative_to(card_root).as_posix()
                    if not matches_patterns(
                        rel_path,
                        filename,
                        include_patterns=include_patterns,
                        exclude_patterns=exclude_patterns,
                        pattern_regex=pattern_regex,
                    ):
                        continue

                    seen_paths.add(file_path)
                    game_stem = _extract_game_stem(file_path, save_dir, cart.profile.nested_gamedata)
                    rom_match = rom_index.get(normalize_stem(game_stem))
                    system_slug = rom_match.system_slug if rom_match else cart.profile.system_slug
                    if ext == ".brm" and cart.profile.cart_id == "mega-everdrive":
                        system_slug = "sega-cd"

                    stat = file_path.stat()
                    saves.append(
                        DiscoveredSave(
                            path=file_path,
                            rel_path=rel_path,
                            cart=cart,
                            system_slug=system_slug,
                            game_stem=game_stem,
                            size_bytes=stat.st_size,
                            sha256=sha256_file(file_path),
                            rom=rom_match,
                        )
                    )

    return carts, saves, rom_indexes


def preferred_everdrive_extension(
    cart: DetectedCart,
    system_slug: str,
    payload_size: int | None = None,
    existing_path: Path | None = None,
) -> str:
    """Choose the EverDrive-native save extension for restores, matching SGM-Helper rules."""
    if existing_path is not None and existing_path.suffix:
        return existing_path.suffix.lower()

    slug = system_slug.lower()
    if slug == "n64" and payload_size is not None:
        if payload_size in (512, 2048):
            return ".eep"
        if payload_size == 32_768:
            return ".sra"
        if payload_size == 131_072:
            return ".fla"
        if payload_size == 786_432:
            return ".mpk"

    if slug == "sega-cd":
        return ".brm"

    return cart.profile.default_save_ext


def runtime_profile_for_system(system_slug: str) -> str | None:
    """Return the RetroSaveManager runtimeProfile string for the EverDrive profile."""
    slug = system_slug.lower()
    mapping = {
        "n64": "n64/everdrive",
        "snes": "snes/snes9x",
        "genesis": "genesis/retroarch-genesis-plus-gx",
        "master-system": "master-system/retroarch-genesis-plus-gx",
        "sega-cd": "sega-cd/retroarch-genesis-plus-gx",
        "sega-32x": "sega-32x/retroarch-picodrive",
    }
    return mapping.get(slug)
