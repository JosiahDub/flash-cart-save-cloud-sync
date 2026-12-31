"""Unit tests for EverDrive <-> RetroArch / MiSTer / Mupen save format conversions."""

from __future__ import annotations

import unittest

from everdrive_sgm_sync.converters import (
    N64_CPAK_OFFSET,
    N64_CPAK_SLOT_LEN,
    N64_EEPROM_OFFSET,
    N64_FLASH_LEN,
    N64_FLASH_OFFSET,
    N64_RA_SRM_SIZE,
    N64_SRAM_LEN,
    N64_SRAM_OFFSET,
    attach_rtc_footer,
    convert_from_everdrive,
    convert_to_everdrive,
    strip_rtc_footer,
    swap_words_32,
)


class TestSaveConverters(unittest.TestCase):
    def test_n64_sram_everdrive_to_retroarch_and_back_lossless(self) -> None:
        # EverDrive-64 32KB SRAM in big-endian console word order
        native_sram = (b"\x12\x34\x56\x78" * (N64_SRAM_LEN // 4))
        out = convert_from_everdrive(native_sram, "Ocarina of Time.sra", "n64", target_format="retroarch")
        self.assertTrue(out.converted)
        self.assertEqual(out.filename, "Ocarina of Time.srm")
        self.assertEqual(len(out.data), N64_RA_SRM_SIZE)

        # Verify 32-bit word byte-swap inside RetroArch SRAM region
        ra_sram_slice = out.data[N64_SRAM_OFFSET : N64_SRAM_OFFSET + 4]
        self.assertEqual(ra_sram_slice, b"\x78\x56\x34\x12")

        # Round-trip back to EverDrive-64
        back = convert_to_everdrive(out.data, out.filename, "n64", source_format="retroarch")
        self.assertTrue(back.converted)
        self.assertEqual(back.filename, "Ocarina of Time.sra")
        self.assertEqual(back.data, native_sram)

    def test_n64_flashram_and_eeprom_round_trip(self) -> None:
        # 128KB FlashRAM (swapped)
        native_fla = (b"\xAA\xBB\xCC\xDD" * (N64_FLASH_LEN // 4))
        ra_fla = convert_from_everdrive(native_fla, "Majora.fla", "n64", target_format="retroarch")
        self.assertEqual(len(ra_fla.data), N64_RA_SRM_SIZE)
        self.assertEqual(ra_fla.data[N64_FLASH_OFFSET : N64_FLASH_OFFSET + 4], b"\xDD\xCC\xBB\xAA")
        back_fla = convert_to_everdrive(ra_fla.data, "Majora.srm", "n64", source_format="retroarch")
        self.assertEqual(back_fla.filename, "Majora.fla")
        self.assertEqual(back_fla.data, native_fla)

        # 512B 4Kbit EEPROM (NOT byte-swapped)
        native_eep = bytes(range(256)) * 2
        ra_eep = convert_from_everdrive(native_eep, "Super Mario 64.eep", "n64", target_format="retroarch")
        self.assertEqual(ra_eep.data[N64_EEPROM_OFFSET : N64_EEPROM_OFFSET + 512], native_eep)
        back_eep = convert_to_everdrive(ra_eep.data, "Super Mario 64.srm", "n64", source_format="retroarch")
        self.assertEqual(back_eep.filename, "Super Mario 64.eep")
        self.assertEqual(back_eep.data, native_eep)

    def test_n64_retroarch_merge_preserves_existing_controller_pak(self) -> None:
        # Existing RetroArch .srm has Controller Pak data in port 1
        cpak_data = b"\x42" * N64_CPAK_SLOT_LEN
        existing = bytearray([0xFF] * N64_RA_SRM_SIZE)
        existing[N64_CPAK_OFFSET : N64_CPAK_OFFSET + N64_CPAK_SLOT_LEN] = cpak_data

        native_sram = b"\x01\x02\x03\x04" * (N64_SRAM_LEN // 4)
        merged = convert_from_everdrive(
            native_sram,
            "Zelda.sra",
            "n64",
            target_format="retroarch",
            existing_target_bytes=bytes(existing),
        )
        # Controller Pak data must survive untouched alongside updated SRAM
        self.assertEqual(
            merged.data[N64_CPAK_OFFSET : N64_CPAK_OFFSET + N64_CPAK_SLOT_LEN],
            cpak_data,
        )
        self.assertEqual(
            merged.data[N64_SRAM_OFFSET : N64_SRAM_OFFSET + N64_SRAM_LEN],
            swap_words_32(native_sram),
        )

    def test_n64_mister_and_mupen_word_swap(self) -> None:
        native_sram = b"\x11\x22\x33\x44" * (N64_SRAM_LEN // 4)
        mister = convert_from_everdrive(native_sram, "F-Zero X.sra", "n64", target_format="mister")
        self.assertEqual(mister.data[:4], b"\x44\x33\x22\x11")
        back = convert_to_everdrive(mister.data, mister.filename, "n64", source_format="mister")
        self.assertEqual(back.data, native_sram)
        self.assertEqual(back.filename, "F-Zero X.sra")

    def test_gb_and_gba_rtc_footer_stripping_and_reattach(self) -> None:
        # GB 32KB SRAM + 48-byte MBC3 RTC footer
        gb_sram = b"\x33" * 32768
        mbc3_footer = b"\x99" * 48
        bare, footer = strip_rtc_footer("gameboy", gb_sram + mbc3_footer)
        self.assertEqual(bare, gb_sram)
        self.assertEqual(footer, mbc3_footer)
        self.assertEqual(attach_rtc_footer("gameboy", bare, footer), gb_sram + mbc3_footer)

        # GBA 128KB Flash + 16-byte mGBA S-3511A footer
        gba_sram = b"\x77" * 131072
        mgba_rtc = b"\x12" * 16
        res = convert_to_everdrive(gba_sram + mgba_rtc, "Pokemon Emerald.srm", "gba", source_format="retroarch", preferred_ext=".sav")
        self.assertEqual(res.data, gba_sram)
        self.assertEqual(res.stripped_rtc_footer, mgba_rtc)
        self.assertEqual(res.filename, "Pokemon Emerald.sav")

        # GBA 128KB Flash + 512-byte MiSTer RTC footer
        mister_rtc = b"\x55" * 512
        bare_m, rtc_m = strip_rtc_footer("gba", gba_sram + mister_rtc)
        self.assertEqual(bare_m, gba_sram)
        self.assertEqual(rtc_m, mister_rtc)

        # Export back to RetroArch with preserved RTC footer
        exported = convert_from_everdrive(
            gba_sram,
            "Pokemon Emerald.sav",
            "gba",
            target_format="retroarch",
            preserved_rtc_footer=mgba_rtc,
        )
        self.assertEqual(exported.filename, "Pokemon Emerald.srm")
        self.assertEqual(exported.data, gba_sram + mgba_rtc)


if __name__ == "__main__":
    unittest.main()
