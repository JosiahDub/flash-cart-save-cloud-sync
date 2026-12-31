"""Unit tests for EverDrive auto-detection, pattern filtering, ROM matching, and config loading."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from everdrive_sgm_sync.config import load_config, write_starter_config
from everdrive_sgm_sync.everdrive import (
    detect_everdrive_carts,
    preferred_everdrive_extension,
    scan_everdrive_saves,
)


class TestEverDriveScanner(unittest.TestCase):
    def test_auto_detects_all_major_everdrive_layouts(self) -> None:
        cases = [
            ("GBCSYS/SAVE/Pokemon Crystal.srm", "Pokemon Crystal.gbc", "everdrive-gb", "gameboy"),
            ("EDGB/SAVE/Links Awakening.srm", "Links Awakening.gb", "everdrive-gb", "gameboy"),
            ("GBASYS/SAVE/Metroid Fusion.sav", "Metroid Fusion.gba", "everdrive-gba", "gba"),
            ("edgba/gamedata/Golden Sun/save.sav", "Golden Sun.gba", "everdrive-gba", "gba"),
            ("EDN8/gamedata/Zelda.sav", "Zelda.nes", "everdrive-n8", "nes"),
            ("sd2snes/saves/Chrono Trigger.srm", "Chrono Trigger.sfc", "fxpak-snes", "snes"),
            ("MEGA/SAVE/Sonic 3.srm", "Sonic 3.md", "mega-everdrive", "genesis"),
            ("MEGA/SAVE/Lunar.brm", "Lunar.cue", "mega-everdrive", "sega-cd"),
            ("ED64/SAVE/Super Mario 64.eep", "Super Mario 64.z64", "everdrive-64", "n64"),
            ("TBED/SAVE/Neutopia.brm", "Neutopia.pce", "turbo-everdrive", "pcengine"),
        ]
        for save_rel, rom_rel, expected_cart, expected_sys in cases:
            with self.subTest(save_rel=save_rel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                save_file = root / save_rel
                save_file.parent.mkdir(parents=True, exist_ok=True)
                save_file.write_bytes(b"\x01\x02\x03\x04" * 64)

                rom_file = root / "ROMs" / rom_rel
                rom_file.parent.mkdir(parents=True, exist_ok=True)
                rom_file.write_bytes(b"ROMDATA-" + rom_rel.encode())

                carts, saves, _ = scan_everdrive_saves(root)
                self.assertEqual(len(carts), 1)
                self.assertEqual(carts[0].profile.cart_id, expected_cart)
                self.assertEqual(len(saves), 1)
                self.assertEqual(saves[0].system_slug, expected_sys)
                self.assertIsNotNone(saves[0].rom)
                assert saves[0].rom is not None
                self.assertEqual(saves[0].rom.path, rom_file)

    def test_pattern_glob_and_regex_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save_dir = root / "sd2snes" / "saves"
            save_dir.mkdir(parents=True)
            for name in ("Chrono Trigger.srm", "Super Metroid.srm", "EarthBound.sav", "debug.tmp"):
                (save_dir / name).write_bytes(b"SAVE-" + name.encode())

            _, saves_glob, _ = scan_everdrive_saves(
                root,
                include_patterns=["*Metroid*", "*.sav"],
                exclude_patterns=["*.tmp"],
            )
            self.assertEqual(
                sorted(s.path.name for s in saves_glob),
                ["EarthBound.sav", "Super Metroid.srm"],
            )

            _, saves_regex, _ = scan_everdrive_saves(
                root,
                exclude_patterns=["*.tmp"],
                pattern_regex=r"chrono|earthbound",
            )
            self.assertEqual(
                sorted(s.path.name for s in saves_regex),
                ["Chrono Trigger.srm", "EarthBound.sav"],
            )

    def test_n64_payload_size_extension_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ED64" / "SAVE").mkdir(parents=True)
            cart = detect_everdrive_carts(root)[0]

            self.assertEqual(preferred_everdrive_extension(cart, "n64", payload_size=512), ".eep")
            self.assertEqual(preferred_everdrive_extension(cart, "n64", payload_size=2048), ".eep")
            self.assertEqual(preferred_everdrive_extension(cart, "n64", payload_size=32_768), ".sra")
            self.assertEqual(preferred_everdrive_extension(cart, "n64", payload_size=131_072), ".fla")
            self.assertEqual(preferred_everdrive_extension(cart, "n64", payload_size=786_432), ".mpk")

    def test_config_loads_toml_and_sgm_helper_ini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sgm_ini = tmp_path / "config.ini"
            sgm_ini.write_text(
                'URL="10.0.0.50"\nPORT="8085"\nROUTE_PREFIX="/v1"\nEMAIL="retro@local"\nAPP_PASSWORD="secret"\n',
                encoding="utf-8",
            )
            cfg = load_config(config_path=sgm_ini)
            self.assertEqual(cfg.normalized_server_url, "http://10.0.0.50:8085")
            self.assertEqual(cfg.normalized_route_prefix, "/v1")
            self.assertEqual(cfg.email, "retro@local")
            self.assertEqual(cfg.app_password, "secret")

            toml_path = tmp_path / "config.toml"
            write_starter_config(toml_path)
            cfg2 = load_config(config_path=toml_path)
            self.assertEqual(cfg2.conflict_policy, "report")
            self.assertTrue(cfg2.bidirectional)


if __name__ == "__main__":
    unittest.main()
