"""Bidirectional save format conversions between EverDrive flashcarts and target destinations.

Handles real hardware <-> emulator save differences verified against EverDrive hardware
manuals, SGM-Helper, and 1Retro's one-saves specification:

1. Nintendo 64 (EverDrive-64 <-> RetroArch / Mupen64Plus / MiSTer):
   - EverDrive-64 stores big-endian (console order) individual chip files:
     * .eep: 512 B (4 Kbit) or 2,048 B (16 Kbit) EEPROM — never byte-swapped
     * .sra: 32,768 B (32 KiB) SRAM — console big-endian on EverDrive
     * .fla: 131,072 B (128 KiB) FlashRAM — console big-endian on EverDrive
     * .mpk: 32,768 B Controller Pak — never byte-swapped
   - Mupen64Plus / Project64 / MiSTer store SRAM and FlashRAM with 32-bit word byte-swap.
   - RetroArch (Mupen64Plus-Next / ParaLLEl N64) stores a combined 296,960-byte (0x48800)
     `.srm` container:
       0x00000..0x00800 (2,048 B)     : EEPROM (4 Kbit in first 512 B)
       0x00800..0x20800 (4 * 32,768 B): Controller Paks port 1..4
       0x20800..0x28800 (32,768 B)    : SRAM (32-bit word-swapped)
       0x28800..0x48800 (131,072 B)   : FlashRAM (32-bit word-swapped)

2. Game Boy / GBC / GBA Real-Time Clock (RTC) footers:
   - EverDrive expects bare power-of-2 SRAM (GB: 2/8/32/64/128 KiB; GBA: 512B/8/32/64/128 KiB).
   - Emulators (mGBA, SameBoy, VBA-M, BGB, MiSTer) append RTC footers:
     * GB/GBC MBC3: 48 bytes (64-bit timestamp) or 44 bytes (legacy 32-bit timestamp)
     * GBA Seiko S-3511A: 16 bytes (mGBA) or 512 bytes (GBA_MiSTer)
   - Stripping the footer on pull to EverDrive prevents corruption and stabilizes hashes;
     stripped footers can be retained separately and re-attached on export if desired.

3. Cartridge extension normalization per target profile:
   - native / everdrive : preserves EverDrive-native extensions (.srm/.sav/.eep/.sra/.fla/.mpk/.brm)
   - retroarch          : .srm (including N64 combined 0x48800 .srm)
   - mister             : .sav (with N64 32-bit word-swapped SRAM/FlashRAM)
   - mupen / standalone : .eep/.sra/.fla/.mpk (32-bit word-swapped SRAM/FlashRAM), .sav/.srm
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


# Valid target format profiles
SAVE_FORMATS = ("native", "everdrive", "retroarch", "mister", "mupen")

# RetroArch N64 combined .srm layout constants (0x48800 = 296,960 bytes)
N64_RA_SRM_SIZE = 0x48800
N64_EEPROM_OFFSET = 0x00000
N64_EEPROM_LEN = 0x00800        # 2,048 bytes (4 Kbit lives in first 512 B)
N64_CPAK_OFFSET = 0x00800
N64_CPAK_SLOT_LEN = 0x08000     # 32,768 bytes per controller pak
N64_CPAK_TOTAL_LEN = 0x20000    # 4 * 32,768 bytes
N64_SRAM_OFFSET = 0x20800
N64_SRAM_LEN = 0x08000          # 32,768 bytes
N64_FLASH_OFFSET = 0x28800
N64_FLASH_LEN = 0x20000         # 131,072 bytes
N64_ERASED_BYTE = 0xFF

# Valid bare SRAM sizes (from 1Retro one-saves spec)
GB_SRAM_SIZES = (2048, 8192, 32768, 65536, 131072)
GBA_SRAM_SIZES = (512, 8192, 32768, 65536, 131072)

GB_RTC_FOOTER_LENS = (48, 44)
GBA_RTC_FOOTER_LENS = (16, 512)


@dataclass
class ConvertedSave:
    data: bytes
    filename: str
    converted: bool
    note: str = ""
    stripped_rtc_footer: bytes | None = None


def swap_words_32(data: bytes) -> bytes:
    """Reverse byte order within every 32-bit word (big-endian <-> host little-endian N64)."""
    if len(data) % 4 != 0:
        padded = data + bytes([N64_ERASED_BYTE] * (4 - (len(data) % 4)))
    else:
        padded = data
    out = bytearray(len(padded))
    for i in range(0, len(padded), 4):
        out[i] = padded[i + 3]
        out[i + 1] = padded[i + 2]
        out[i + 2] = padded[i + 1]
        out[i + 3] = padded[i]
    return bytes(out)


def _is_blank_region(region: bytes) -> bool:
    """Return True if a save region contains only erased (0xFF) or zeroed (0x00) bytes."""
    if not region:
        return True
    first = region[0]
    if first not in (0x00, 0xFF):
        return False
    return all(b == first for b in region)


def detect_n64_chip(filename: str, data: bytes) -> str | None:
    """Identify the N64 save chip type ('eeprom4k', 'eeprom16k', 'sram', 'flash', 'cpak', 'ra_srm')."""
    ext = Path(filename).suffix.lower()
    size = len(data)

    if size == N64_RA_SRM_SIZE:
        return "ra_srm"
    if ext == ".eep" or size == 512:
        return "eeprom4k" if size <= 512 else "eeprom16k"
    if size == 2048:
        return "eeprom16k"
    if ext == ".mpk" or ext == ".cpk":
        return "cpak"
    if ext == ".fla" or size == N64_FLASH_LEN:
        return "flash"
    if ext == ".sra" or size == N64_SRAM_LEN:
        return "sram"
    return None


def strip_rtc_footer(system_slug: str, data: bytes) -> tuple[bytes, bytes | None]:
    """Strip known emulator RTC footers from GB/GBC/GBA saves, returning (bare_sram, footer)."""
    slug = system_slug.lower()
    if slug in ("gameboy", "gb", "gbc"):
        valid_sizes = GB_SRAM_SIZES
        footer_lens = GB_RTC_FOOTER_LENS
    elif slug == "gba":
        valid_sizes = GBA_SRAM_SIZES
        footer_lens = GBA_RTC_FOOTER_LENS
    else:
        return data, None

    size = len(data)
    if size in valid_sizes:
        return data, None

    for flen in footer_lens:
        base_size = size - flen
        if base_size in valid_sizes:
            return data[:base_size], data[base_size:]
    return data, None


def attach_rtc_footer(system_slug: str, sram: bytes, rtc_footer: bytes | None) -> bytes:
    """Re-attach a previously preserved RTC footer if the SRAM is bare."""
    if not rtc_footer:
        return sram
    bare, existing = strip_rtc_footer(system_slug, sram)
    if existing is not None:
        return sram
    return bare + rtc_footer


def everdrive_n64_to_retroarch_srm(
    data: bytes,
    filename: str,
    existing_srm: bytes | None = None,
) -> tuple[bytes, str]:
    """Pack an EverDrive-64 native save into a RetroArch 0x48800 .srm container.

    If `existing_srm` (296,960 bytes) is provided, other regions (such as Controller Paks)
    are preserved while updating only the matching chip region.
    """
    chip = detect_n64_chip(filename, data)
    if chip == "ra_srm":
        return data, "already RetroArch combined .srm"

    if existing_srm is not None and len(existing_srm) == N64_RA_SRM_SIZE:
        buf = bytearray(existing_srm)
    else:
        buf = bytearray([N64_ERASED_BYTE] * N64_RA_SRM_SIZE)

    if chip in ("eeprom4k", "eeprom16k"):
        chunk = data[:N64_EEPROM_LEN]
        buf[N64_EEPROM_OFFSET : N64_EEPROM_OFFSET + N64_EEPROM_LEN] = chunk + bytes(
            [N64_ERASED_BYTE] * (N64_EEPROM_LEN - len(chunk))
        )
        return bytes(buf), f"packed N64 {chip} into RetroArch .srm"

    if chip == "cpak":
        chunk = data[:N64_CPAK_SLOT_LEN]
        buf[N64_CPAK_OFFSET : N64_CPAK_OFFSET + N64_CPAK_SLOT_LEN] = chunk + bytes(
            [N64_ERASED_BYTE] * (N64_CPAK_SLOT_LEN - len(chunk))
        )
        return bytes(buf), "packed N64 Controller Pak (port 1) into RetroArch .srm"

    if chip == "sram":
        padded = data[:N64_SRAM_LEN] + bytes([N64_ERASED_BYTE] * max(0, N64_SRAM_LEN - len(data)))
        swapped = swap_words_32(padded)
        buf[N64_SRAM_OFFSET : N64_SRAM_OFFSET + N64_SRAM_LEN] = swapped
        return bytes(buf), "packed & 32-bit word-swapped N64 SRAM into RetroArch .srm"

    if chip == "flash":
        padded = data[:N64_FLASH_LEN] + bytes([N64_ERASED_BYTE] * max(0, N64_FLASH_LEN - len(data)))
        swapped = swap_words_32(padded)
        buf[N64_FLASH_OFFSET : N64_FLASH_OFFSET + N64_FLASH_LEN] = swapped
        return bytes(buf), "packed & 32-bit word-swapped N64 FlashRAM into RetroArch .srm"

    return data, "unrecognized N64 size; left unconverted"


def retroarch_srm_to_everdrive_n64(
    srm_bytes: bytes,
    stem: str,
    preferred_chip: str | None = None,
) -> tuple[bytes, str, str]:
    """Extract an EverDrive-64 native save from a RetroArch 0x48800 .srm container.

    Returns (native_bytes, extension, note).
    """
    if len(srm_bytes) != N64_RA_SRM_SIZE:
        # Not a RetroArch combined container; handle standalone swapped file instead
        return standalone_n64_to_everdrive(srm_bytes, f"{stem}.sav", preferred_chip=preferred_chip)

    eeprom = srm_bytes[N64_EEPROM_OFFSET : N64_EEPROM_OFFSET + N64_EEPROM_LEN]
    cpak1 = srm_bytes[N64_CPAK_OFFSET : N64_CPAK_OFFSET + N64_CPAK_SLOT_LEN]
    sram = srm_bytes[N64_SRAM_OFFSET : N64_SRAM_OFFSET + N64_SRAM_LEN]
    flash = srm_bytes[N64_FLASH_OFFSET : N64_FLASH_OFFSET + N64_FLASH_LEN]

    chip = preferred_chip
    if chip is None:
        if not _is_blank_region(flash):
            chip = "flash"
        elif not _is_blank_region(sram):
            chip = "sram"
        elif not _is_blank_region(eeprom):
            chip = "eeprom4k" if _is_blank_region(eeprom[512:]) else "eeprom16k"
        elif not _is_blank_region(cpak1):
            chip = "cpak"
        else:
            chip = "eeprom4k"

    if chip == "flash":
        return swap_words_32(flash), ".fla", "extracted & unswapped N64 FlashRAM from RetroArch .srm"
    if chip == "sram":
        return swap_words_32(sram), ".sra", "extracted & unswapped N64 SRAM from RetroArch .srm"
    if chip == "eeprom4k":
        return eeprom[:512], ".eep", "extracted N64 4Kbit EEPROM from RetroArch .srm"
    if chip == "eeprom16k":
        return eeprom, ".eep", "extracted N64 16Kbit EEPROM from RetroArch .srm"
    if chip == "cpak":
        return cpak1, ".mpk", "extracted N64 Controller Pak (port 1) from RetroArch .srm"

    return srm_bytes, ".srm", "left RetroArch .srm unconverted"


def standalone_n64_to_everdrive(
    data: bytes,
    filename: str,
    preferred_chip: str | None = None,
) -> tuple[bytes, str, str]:
    """Convert a standalone emulator / MiSTer N64 save (word-swapped SRAM/FlashRAM) to EverDrive-64."""
    chip = preferred_chip or detect_n64_chip(filename, data)
    if chip == "flash":
        return swap_words_32(data), ".fla", "unswapped 32-bit words for EverDrive-64 FlashRAM"
    if chip == "sram":
        return swap_words_32(data), ".sra", "unswapped 32-bit words for EverDrive-64 SRAM"
    if chip in ("eeprom4k", "eeprom16k"):
        return data, ".eep", "N64 EEPROM (no byte-swap needed)"
    if chip == "cpak":
        return data, ".mpk", "N64 Controller Pak (no byte-swap needed)"
    return data, Path(filename).suffix.lower() or ".srm", "unconverted N64 save"


def everdrive_n64_to_standalone(data: bytes, filename: str, target_profile: str) -> tuple[bytes, str, str]:
    """Convert an EverDrive-64 native save to MiSTer or Mupen64Plus/Project64 word-swapped format."""
    chip = detect_n64_chip(filename, data)
    stem = Path(filename).stem
    if chip == "flash":
        ext = ".fla" if target_profile == "mupen" else ".fla"
        return swap_words_32(data), f"{stem}{ext}", f"word-swapped N64 FlashRAM for {target_profile}"
    if chip == "sram":
        ext = ".sra"
        return swap_words_32(data), f"{stem}{ext}", f"word-swapped N64 SRAM for {target_profile}"
    if chip in ("eeprom4k", "eeprom16k"):
        return data, f"{stem}.eep", f"N64 EEPROM for {target_profile}"
    if chip == "cpak":
        ext = ".cpk" if target_profile == "mister" else ".mpk"
        return data, f"{stem}{ext}", f"N64 Controller Pak for {target_profile}"
    return data, filename, "unconverted N64 save"


def target_extension_for_profile(system_slug: str, target_profile: str, source_ext: str) -> str:
    """Return the preferred save extension for a non-N64 system under `target_profile`."""
    prof = target_profile.lower()
    slug = system_slug.lower()
    if prof in ("native", "everdrive"):
        return source_ext.lower()
    if prof == "retroarch":
        if slug == "sega-cd":
            return ".brm"
        return ".srm"
    if prof == "mister":
        if slug == "sega-cd":
            return ".brm"
        return ".sav"
    if prof == "mupen":
        return source_ext.lower()
    return source_ext.lower()


def convert_from_everdrive(
    data: bytes,
    filename: str,
    system_slug: str,
    target_format: str,
    existing_target_bytes: bytes | None = None,
    preserved_rtc_footer: bytes | None = None,
) -> ConvertedSave:
    """Convert an EverDrive-native save into the format expected by a destination."""
    fmt = target_format.strip().lower() or "native"
    slug = system_slug.strip().lower()
    stem = Path(filename).stem
    src_ext = Path(filename).suffix.lower() or ".sav"

    if fmt in ("native", "everdrive"):
        return ConvertedSave(data=data, filename=filename, converted=False)

    # N64 conversions
    if slug == "n64":
        if fmt == "retroarch":
            packed, note = everdrive_n64_to_retroarch_srm(data, filename, existing_srm=existing_target_bytes)
            return ConvertedSave(data=packed, filename=f"{stem}.srm", converted=(packed != data or src_ext != ".srm"), note=note)
        if fmt in ("mister", "mupen"):
            converted_bytes, out_name, note = everdrive_n64_to_standalone(data, filename, fmt)
            return ConvertedSave(
                data=converted_bytes,
                filename=out_name,
                converted=(converted_bytes != data or out_name != filename),
                note=note,
            )

    # GB / GBC / GBA: optionally re-attach preserved emulator RTC footer if we had one
    out_bytes = data
    note = ""
    converted = False
    if slug in ("gameboy", "gb", "gbc", "gba") and preserved_rtc_footer:
        out_bytes = attach_rtc_footer(slug, data, preserved_rtc_footer)
        if out_bytes != data:
            converted = True
            note = f"re-attached {len(preserved_rtc_footer)}B RTC footer"

    out_ext = target_extension_for_profile(slug, fmt, src_ext)
    out_name = f"{stem}{out_ext}"
    if out_name != filename:
        converted = True
        ext_note = f"mapped {src_ext} -> {out_ext} for {fmt}"
        note = f"{note}; {ext_note}" if note else ext_note

    return ConvertedSave(data=out_bytes, filename=out_name, converted=converted, note=note)


def convert_to_everdrive(
    data: bytes,
    filename: str,
    system_slug: str,
    source_format: str,
    preferred_ext: str | None = None,
    preferred_n64_chip: str | None = None,
) -> ConvertedSave:
    """Convert a save downloaded from a destination back into EverDrive-native format."""
    fmt = source_format.strip().lower() or "native"
    slug = system_slug.strip().lower()
    stem = Path(filename).stem
    src_ext = Path(filename).suffix.lower() or ".sav"

    # Always strip known emulator RTC footers when writing GB/GBC/GBA saves to EverDrive
    stripped_rtc: bytes | None = None
    out_bytes = data
    notes: list[str] = []
    converted = False

    if slug in ("gameboy", "gb", "gbc", "gba"):
        bare, rtc = strip_rtc_footer(slug, out_bytes)
        if rtc is not None:
            out_bytes = bare
            stripped_rtc = rtc
            converted = True
            notes.append(f"stripped {len(rtc)}B emulator RTC footer for EverDrive")

    # N64 conversions
    if slug == "n64":
        if len(out_bytes) == N64_RA_SRM_SIZE:
            native_bytes, ext, note = retroarch_srm_to_everdrive_n64(
                out_bytes, stem, preferred_chip=preferred_n64_chip
            )
            out_ext = preferred_ext or ext
            return ConvertedSave(
                data=native_bytes,
                filename=f"{stem}{out_ext}",
                converted=True,
                note=note,
            )
        if fmt in ("retroarch", "mister", "mupen"):
            native_bytes, ext, note = standalone_n64_to_everdrive(
                out_bytes, filename, preferred_chip=preferred_n64_chip
            )
            out_ext = preferred_ext or ext
            return ConvertedSave(
                data=native_bytes,
                filename=f"{stem}{out_ext}",
                converted=(native_bytes != data or out_ext != src_ext),
                note=note,
            )

    out_ext = preferred_ext or src_ext
    out_name = f"{stem}{out_ext}"
    if out_name != filename:
        converted = True
        notes.append(f"mapped {src_ext} -> {out_ext} for EverDrive")

    return ConvertedSave(
        data=out_bytes,
        filename=out_name,
        converted=converted,
        note="; ".join(notes),
        stripped_rtc_footer=stripped_rtc,
    )
