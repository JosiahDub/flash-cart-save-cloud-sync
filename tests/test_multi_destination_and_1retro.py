"""End-to-end tests for 1Retro (CLI, WebDAV, folder) and simultaneous multi-destination sync."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from everdrive_sgm_sync.backups import BackupManager
from everdrive_sgm_sync.cli import main as cli_main
from everdrive_sgm_sync.config import DestinationConfig, SyncConfig, load_config
from everdrive_sgm_sync.converters import (
    N64_RA_SRM_SIZE,
    N64_SRAM_LEN,
    convert_from_everdrive,
)
from everdrive_sgm_sync.syncer import sync_card_all
from everdrive_sgm_sync.watcher import EverDriveWatcher

from test_sync_and_watcher import MockRetroSaveManagerState, start_mock_server


def start_mock_webdav_server(
    username: str = "retro",
    password: str = "pass123",
) -> tuple[ThreadingHTTPServer, str, dict[str, bytes]]:
    files: dict[str, bytes] = {}
    expected_auth = "Basic " + base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")

    class WebDavHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _check_auth(self) -> bool:
            if self.headers.get("Authorization") != expected_auth:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="1Retro"')
                self.end_headers()
                return False
            return True

        def _rel_path(self) -> str:
            return urllib.parse.unquote(urllib.parse.urlparse(self.path).path).strip("/")

        def do_MKCOL(self) -> None:
            if not self._check_auth():
                return
            self.send_response(201)
            self.end_headers()

        def do_PUT(self) -> None:
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            files[self._rel_path()] = body
            self.send_response(201)
            self.end_headers()

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            rel = self._rel_path()
            if rel not in files:
                self.send_response(404)
                self.end_headers()
                return
            data = files[rel]
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_PROPFIND(self) -> None:
            if not self._check_auth():
                return
            prefix = self._rel_path()
            entries = []
            for path, data in sorted(files.items()):
                if prefix and not path.startswith(prefix + "/"):
                    continue
                rel_child = path[len(prefix) + 1 :] if prefix else path
                if "/" in rel_child:
                    continue
                encoded = "/" + "/".join(urllib.parse.quote(p) for p in path.split("/"))
                entries.append(
                    f"<d:response><d:href>{encoded}</d:href>"
                    f"<d:propstat><d:prop>"
                    f"<d:getcontentlength>{len(data)}</d:getcontentlength>"
                    f"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                )
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<d:multistatus xmlns:d="DAV:">' + "".join(entries) + "</d:multistatus>"
            ).encode("utf-8")
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(xml)))
            self.end_headers()
            self.wfile.write(xml)

    server = ThreadingHTTPServer(("127.0.0.1", 0), WebDavHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", files


class TestOneRetroAndMultiDestination(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.backup_dir = self.root / "backups"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_1retro_cli_mode_converts_n64_and_gb_rtc_bidirectionally(self) -> None:
        card = self.root / "SD_COMBO"
        (card / "ED64" / "SAVE").mkdir(parents=True)
        (card / "GBCSYS" / "SAVE").mkdir(parents=True)
        (card / "Ocarina.z64").write_bytes(b"N64-ROM")
        (card / "Majora.z64").write_bytes(b"N64-MAJORA")
        (card / "Pokemon Crystal.gbc").write_bytes(b"GBC-CRYSTAL")

        # Initial EverDrive-64 32KB SRAM save + GB 32KB SRAM save
        n64_v1 = b"\x12\x34\x56\x78" * (N64_SRAM_LEN // 4)
        n64_save = card / "ED64" / "SAVE" / "Ocarina.sra"
        n64_save.write_bytes(n64_v1)

        gb_v1 = b"\x22" * 32768
        gb_save = card / "GBCSYS" / "SAVE" / "Pokemon Crystal.srm"
        gb_save.write_bytes(gb_v1)

        staging = self.root / "1retro_staging"
        cloud_dir = self.root / "1retro_mock_cloud"
        cloud_dir.mkdir()

        # Fake `1retro` CLI script: copies staged saves to mock cloud, and if a cloud file
        # has a `.pull` marker file next to it, simulates 1Retro downloading newer cloud saves.
        fake_cli = self.root / "fake-1retro.py"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import os, shutil, sys\n"
            "from pathlib import Path\n"
            "staging = Path(os.environ['ONE_RETRO_STAGING_DIR'])\n"
            f"cloud = Path({str(cloud_dir)!r})\n"
            "saves_root = staging / 'saves'\n"
            "if saves_root.is_dir():\n"
            "    for f in saves_root.rglob('*'):\n"
            "        if f.is_file():\n"
            "            rel = f.relative_to(saves_root)\n"
            "            dst = cloud / rel\n"
            "            dst.parent.mkdir(parents=True, exist_ok=True)\n"
            "            if not (cloud / (str(rel) + '.incoming')).exists():\n"
            "                shutil.copy2(f, dst)\n"
            "for inc in cloud.rglob('*.incoming'):\n"
            "    rel = Path(str(inc.relative_to(cloud))[:-len('.incoming')])\n"
            "    target = saves_root / rel\n"
            "    target.parent.mkdir(parents=True, exist_ok=True)\n"
            "    shutil.copy2(inc, target)\n"
            "    inc.unlink()\n"
            "print('1retro sync ok')\n",
            encoding="utf-8",
        )
        fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IEXEC)

        dest = DestinationConfig(
            name="my-1retro",
            dest_type="1retro",
            mode="cli",
            save_format="retroarch",
            cli_bin=str(fake_cli),
            cli_args=["sync"],
            staging_dir=str(staging),
        )
        cfg = SyncConfig(
            state_dir=self.state_dir,
            backup_dir=self.backup_dir,
            destinations=[dest],
            notify=False,
        )

        # 1. First sync: converts EverDrive N64 .sra -> RetroArch 0x48800 .srm + uploads both
        reports1 = sync_card_all(card, cfg)
        self.assertEqual(len(reports1), 1)
        self.assertEqual(reports1[0].uploaded, 2)
        self.assertEqual(reports1[0].conversions, 1)  # N64 .sra -> .srm

        ra_n64_cloud = cloud_dir / "Mupen64Plus-Next" / "Ocarina.srm"
        self.assertTrue(ra_n64_cloud.is_file())
        self.assertEqual(len(ra_n64_cloud.read_bytes()), N64_RA_SRM_SIZE)
        # Verify ROM symlink was created in staging for 1Retro ROM hashing
        self.assertTrue((staging / "roms" / "n64" / "Ocarina.z64").exists())

        # 2. Simulate newer saves arriving from 1Retro cloud (played on RetroArch/handheld):
        #    - Updated Ocarina.srm (RetroArch 0x48800 container)
        #    - Updated Pokemon Crystal.srm with 48-byte MBC3 RTC footer appended!
        #    - Brand-new cloud-only Majora.srm (RetroArch 0x48800 container with 32KB SRAM)
        n64_v2_native = b"\xAA\xBB\xCC\xDD" * (N64_SRAM_LEN // 4)
        n64_v2_ra = convert_from_everdrive(n64_v2_native, "Ocarina.sra", "n64", "retroarch").data
        (cloud_dir / "Mupen64Plus-Next" / "Ocarina.srm.incoming").write_bytes(n64_v2_ra)

        gb_v2_bare = b"\x88" * 32768
        mbc3_rtc = b"\x44" * 48
        (cloud_dir / "Gambatte" / "Pokemon Crystal.srm.incoming").write_bytes(gb_v2_bare + mbc3_rtc)

        majora_native = b"\xDE\xAD\xBE\xEF" * (N64_SRAM_LEN // 4)
        majora_ra = convert_from_everdrive(majora_native, "Majora.sra", "n64", "retroarch").data
        (cloud_dir / "Mupen64Plus-Next" / "Majora.srm.incoming").write_bytes(majora_ra)

        # 3. Second sync pulls both updates (creating verified pre-overwrite backups!) + restores Majora.sra
        reports2 = sync_card_all(card, cfg)
        r2 = reports2[0]
        self.assertEqual(r2.downloaded, 2)
        self.assertEqual(r2.restored, 1)
        self.assertEqual(r2.backups_created, 2)
        self.assertEqual(r2.errors, 0)

        # Verify N64 save was extracted & unswapped back to EverDrive native .sra
        self.assertEqual(n64_save.read_bytes(), n64_v2_native)
        # Verify GB save had its 48-byte RTC footer stripped to exact 32KB bare SRAM
        self.assertEqual(gb_save.read_bytes(), gb_v2_bare)
        # Verify cloud-only Majora save was restored as EverDrive-native .sra
        majora_sd = card / "ED64" / "SAVE" / "Majora.sra"
        self.assertTrue(majora_sd.is_file())
        self.assertEqual(majora_sd.read_bytes(), majora_native)

        # Verify pre-overwrite backups hold original v1 bytes
        bm = BackupManager(self.backup_dir)
        bkp_by_rel = {b.original_rel_path: b.backup_path.read_bytes() for b in bm.list_backups()}
        self.assertEqual(bkp_by_rel["ED64/SAVE/Ocarina.sra"], n64_v1)
        self.assertEqual(bkp_by_rel["GBCSYS/SAVE/Pokemon Crystal.srm"], gb_v1)

    def test_1retro_webdav_mode_full_cycle(self) -> None:
        dav_server, dav_url, remote_files = start_mock_webdav_server()
        try:
            card = self.root / "SD_DAV"
            (card / "ED64" / "SAVE").mkdir(parents=True)
            (card / "Mario64.z64").write_bytes(b"N64-SM64")
            (card / "WaveRace.z64").write_bytes(b"N64-WR")

            eep_v1 = bytes(range(256)) * 2  # 512B 4Kbit EEPROM
            eep_path = card / "ED64" / "SAVE" / "Mario64.eep"
            eep_path.write_bytes(eep_v1)

            # Pre-seed a cloud-only RetroArch .srm for WaveRace on WebDAV
            wr_native = b"\x5A\xA5\x3C\xC3" * (N64_SRAM_LEN // 4)
            remote_files["saves/n64/WaveRace.srm"] = convert_from_everdrive(
                wr_native, "WaveRace.sra", "n64", "retroarch"
            ).data

            dest = DestinationConfig(
                name="1retro-dav",
                dest_type="1retro",
                mode="webdav",
                url=dav_url,
                username="retro",
                password="pass123",
                remote_root="saves",
                save_format="retroarch",
            )
            cfg = SyncConfig(
                state_dir=self.state_dir,
                backup_dir=self.backup_dir,
                destinations=[dest],
                notify=False,
            )

            # Sync 1: uploads Mario64 as RetroArch .srm AND restores WaveRace.sra
            r1 = sync_card_all(card, cfg)[0]
            self.assertEqual(r1.uploaded, 1)
            self.assertEqual(r1.restored, 1)
            self.assertEqual(r1.errors, 0)
            self.assertIn("saves/n64/Mario64.srm", remote_files)
            self.assertEqual(len(remote_files["saves/n64/Mario64.srm"]), N64_RA_SRM_SIZE)
            self.assertEqual((card / "ED64" / "SAVE" / "WaveRace.sra").read_bytes(), wr_native)

            # Sync 2: cloud updates Mario64.srm -> backs up local .eep and pulls updated bytes
            eep_v2 = bytes(reversed(range(256))) * 2
            remote_files["saves/n64/Mario64.srm"] = convert_from_everdrive(
                eep_v2, "Mario64.eep", "n64", "retroarch"
            ).data
            r2 = sync_card_all(card, cfg)[0]
            self.assertEqual(r2.downloaded, 1)
            self.assertEqual(r2.backups_created, 1)
            self.assertEqual(eep_path.read_bytes(), eep_v2)
        finally:
            dav_server.shutdown()
            dav_server.server_close()

    def test_simultaneous_multi_destination_rsm_and_1retro_folder_via_watcher_and_cli(self) -> None:
        rsm_state = MockRetroSaveManagerState()
        rsm_server, rsm_url = start_mock_server(rsm_state)
        try:
            mounts = self.root / "mounts"
            mounts.mkdir()
            card = mounts / "SD_MULTI"
            (card / "sd2snes" / "saves").mkdir(parents=True)
            rom_bytes = b"SNES-CHRONO-TRIGGER"
            (card / "Chrono Trigger.sfc").write_bytes(rom_bytes)
            rom_sha1 = hashlib.sha1(rom_bytes).hexdigest()

            save_path = card / "sd2snes" / "saves" / "Chrono Trigger.srm"
            save_path.write_bytes(b"CHRONO-V1" * 16)

            one_retro_folder = self.root / "1retro_desktop_folder"

            cfg_file = self.root / "multi.toml"
            cfg_file.write_text(
                f'[storage]\nstate_dir = "{self.state_dir}"\nbackup_dir = "{self.backup_dir}"\n\n'
                f'[[destinations]]\nname = "homelab-rsm"\ntype = "retrosavemanager"\n'
                f'url = "{rsm_url}"\nsave_format = "native"\n\n'
                f'[[destinations]]\nname = "desktop-1retro"\ntype = "1retro"\n'
                f'mode = "folder"\nstaging_dir = "{one_retro_folder}"\nsave_format = "mister"\n',
                encoding="utf-8",
            )

            cfg = load_config(config_path=cfg_file)
            cfg.settle_delay_seconds = 0.0
            cfg.notify = False

            # Watcher detects card and syncs to BOTH RetroSaveManager AND 1Retro Desktop folder!
            watcher = EverDriveWatcher(cfg, volume_provider=lambda: [card])
            reports = watcher.poll_once()
            self.assertEqual(len(reports), 2)
            self.assertEqual([r.destination_name for r in reports], ["homelab-rsm", "desktop-1retro"])
            self.assertEqual(reports[0].uploaded, 1)
            self.assertEqual(reports[1].uploaded, 1)

            # RetroSaveManager received native .srm
            self.assertIn((rom_sha1, "default"), rsm_state.saves_by_key)
            # 1Retro folder received MiSTer-formatted .sav under saves/SNES/
            mister_save = one_retro_folder / "saves" / "SNES" / "Chrono Trigger.sav"
            self.assertTrue(mister_save.is_file())
            self.assertEqual(mister_save.read_bytes(), b"CHRONO-V1" * 16)

            # Verify CLI `destinations --json`, single-destination `-d`, and `convert` commands
            self.assertEqual(cli_main(["-c", str(cfg_file), "destinations", "--json"]), 0)
            self.assertEqual(cli_main(["-c", str(cfg_file), "sync", str(card), "-d", "desktop-1retro"]), 0)

            out_conv = self.root / "converted.sav"
            self.assertEqual(
                cli_main(
                    [
                        "convert",
                        str(save_path),
                        "--system",
                        "snes",
                        "--from",
                        "everdrive",
                        "--to",
                        "mister",
                        "-o",
                        str(out_conv),
                    ]
                ),
                0,
            )
            self.assertTrue(out_conv.is_file())
        finally:
            rsm_server.shutdown()
            rsm_server.server_close()


if __name__ == "__main__":
    unittest.main()
