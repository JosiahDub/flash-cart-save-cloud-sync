"""End-to-end tests against a mock RetroSaveManager HTTP server, watcher, backups, and CLI."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.parse
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from everdrive_sgm_sync.backups import BackupManager
from everdrive_sgm_sync.cli import main as cli_main
from everdrive_sgm_sync.config import SyncConfig
from everdrive_sgm_sync.syncer import sync_card
from everdrive_sgm_sync.watcher import EverDriveWatcher


class MockRetroSaveManagerState:
    """In-memory state backing our mock RetroSaveManager HTTP server."""

    def __init__(self) -> None:
        self.saves_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        self.saves_by_id: dict[str, dict[str, Any]] = {}
        self.rom_catalog: dict[str, dict[str, str]] = {}
        self.conflicts: list[dict[str, Any]] = []
        self.next_id = 1
        self.valid_token = "rsm-test-token-123"

    def put_save(
        self,
        rom_sha1: str,
        slot_name: str,
        filename: str,
        system_slug: str,
        content: bytes,
        display_title: str = "",
    ) -> dict[str, Any]:
        key = (rom_sha1.lower(), slot_name)
        prev = self.saves_by_key.get(key)
        version = (prev["version"] + 1) if prev else 1
        save_id = f"save-{self.next_id}"
        self.next_id += 1
        sha = hashlib.sha256(content).hexdigest()
        record = {
            "id": save_id,
            "romSha1": rom_sha1.lower(),
            "slotName": slot_name,
            "filename": filename,
            "displayTitle": display_title or Path(filename).stem,
            "systemSlug": system_slug,
            "sha256": sha,
            "version": version,
            "fileSize": len(content),
            "bytes": content,
        }
        self.saves_by_key[key] = record
        self.saves_by_id[save_id] = record
        return record


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], tuple[str, bytes] | None]:
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
    msg = BytesParser(policy=email_default_policy).parsebytes(raw_msg)
    fields: dict[str, str] = {}
    file_part: tuple[str, bytes] | None = None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            file_part = (filename, payload)
        elif name:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, file_part


def start_mock_server(state: MockRetroSaveManagerState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            path = parsed.path

            if path == "/auth/me":
                self._send_json(200, {"user": {"email": "player@local"}})
                return

            if path == "/auth/app-passwords/auto-enroll":
                self._send_json(200, {"active": False})
                return

            if path == "/rom/lookup":
                stem = (qs.get("filenameStem") or [""])[0]
                rom = state.rom_catalog.get(stem.lower())
                if rom:
                    self._send_json(200, {"count": 1, "rom": rom})
                else:
                    self._send_json(200, {"count": 0, "rom": None})
                return

            if path == "/save/latest":
                rom_sha1 = (qs.get("romSha1") or [""])[0].lower()
                slot_name = (qs.get("slotName") or ["default"])[0]
                rec = state.saves_by_key.get((rom_sha1, slot_name))
                if not rec:
                    self._send_json(200, {"exists": False})
                else:
                    self._send_json(
                        200,
                        {
                            "exists": True,
                            "id": rec["id"],
                            "sha256": rec["sha256"],
                            "version": rec["version"],
                        },
                    )
                return

            if path == "/saves":
                all_recs = list(state.saves_by_key.values())
                payload = [
                    {
                        "id": r["id"],
                        "filename": r["filename"],
                        "displayTitle": r["displayTitle"],
                        "systemSlug": r["systemSlug"],
                        "sha256": r["sha256"],
                        "version": r["version"],
                        "fileSize": r["fileSize"],
                        "romSha1": r["romSha1"],
                    }
                    for r in all_recs
                ]
                self._send_json(
                    200,
                    {"success": True, "total": len(payload), "limit": 200, "offset": 0, "saves": payload},
                )
                return

            if path == "/saves/download":
                save_id = (qs.get("id") or [""])[0]
                rec = state.saves_by_id.get(save_id)
                if not rec:
                    self._send_json(404, {"error": "not found"})
                    return
                data = rec["bytes"]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_json(404, {"error": f"unhandled GET {path}"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)

            if path == "/auth/token/app-password":
                data = json.loads(body.decode("utf-8"))
                if data.get("appPassword") == "good-pass":
                    self._send_json(200, {"token": state.valid_token})
                else:
                    self._send_json(401, {"error": "invalid credentials"})
                return

            if path == "/saves":
                ct = self.headers.get("Content-Type", "")
                fields, file_part = _parse_multipart(ct, body)
                assert file_part is not None
                filename, content = file_part
                rec = state.put_save(
                    rom_sha1=fields["rom_sha1"],
                    slot_name=fields.get("slotName", "default"),
                    filename=filename,
                    system_slug=fields.get("system", "snes"),
                    content=content,
                )
                self._send_json(
                    200,
                    {"save": {"id": rec["id"], "sha256": rec["sha256"], "version": rec["version"]}},
                )
                return

            if path == "/conflicts/report":
                ct = self.headers.get("Content-Type", "")
                fields, file_part = _parse_multipart(ct, body)
                cid = f"conflict-{len(state.conflicts) + 1}"
                state.conflicts.append({"id": cid, "fields": fields, "has_file": file_part is not None})
                self._send_json(200, {"success": True, "conflictId": cid})
                return

            self._send_json(404, {"error": f"unhandled POST {path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class TestBidirectionalSyncAndWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_state = MockRetroSaveManagerState()
        self.server, self.base_url = start_mock_server(self.mock_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.backup_dir = self.root / "backups"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _make_cfg(self, **overrides: Any) -> SyncConfig:
        cfg = SyncConfig(
            server_url=self.base_url,
            state_dir=self.state_dir,
            backup_dir=self.backup_dir,
            settle_delay_seconds=0.0,
            poll_interval_seconds=0.1,
            notify=False,
        )
        for key, value in overrides.items():
            setattr(cfg, key, value)
        return cfg

    def test_upload_then_cloud_update_creates_verified_backup_and_downloads(self) -> None:
        card = self.root / "SD_SNES"
        (card / "sd2snes" / "saves").mkdir(parents=True)
        (card / "ROMs").mkdir(parents=True)

        rom_bytes = b"SNES-ROM-SUPER-METROID"
        (card / "ROMs" / "Super Metroid.sfc").write_bytes(rom_bytes)
        rom_sha1 = hashlib.sha1(rom_bytes).hexdigest()

        save_path = card / "sd2snes" / "saves" / "Super Metroid.srm"
        save_v1 = b"LOCAL-V1-PROGRESS" * 16
        save_path.write_bytes(save_v1)

        cfg = self._make_cfg()

        # 1. Initial sync uploads v1
        r1 = sync_card(card, cfg)
        self.assertEqual(r1.uploaded, 1)
        self.assertEqual(r1.errors, 0)
        self.assertIn((rom_sha1, "default"), self.mock_state.saves_by_key)

        # 2. Second sync with no changes -> up_to_date
        r2 = sync_card(card, cfg)
        self.assertEqual(r2.up_to_date, 1)
        self.assertEqual(r2.uploaded, 0)
        self.assertEqual(r2.downloaded, 0)

        # 3. Cloud gets a newer save from another device (e.g. MiSTer / Steam Deck)
        save_v2 = b"CLOUD-V2-MISTER-PROGRESS" * 16
        self.mock_state.put_save(rom_sha1, "default", "Super Metroid.srm", "snes", save_v2)

        # 4. Bidirectional sync backs up local v1 first, then writes cloud v2 to SD card
        r3 = sync_card(card, cfg)
        self.assertEqual(r3.downloaded, 1)
        self.assertEqual(r3.backups_created, 1)
        self.assertEqual(save_path.read_bytes(), save_v2)

        # 5. Verify pre-overwrite backup contains exact v1 bytes and can be restored
        bm = BackupManager(self.backup_dir)
        backups = bm.list_backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].backup_path.read_bytes(), save_v1)

        bm.restore_backup(backups[0], card)
        self.assertEqual(save_path.read_bytes(), save_v1)

    def test_conflict_detection_reports_and_leaves_sd_untouched(self) -> None:
        card = self.root / "SD_GB"
        (card / "GBCSYS" / "SAVE").mkdir(parents=True)
        (card / "Pokemon Gold.gbc").write_bytes(b"GBC-ROM-GOLD")
        rom_sha1 = hashlib.sha1(b"GBC-ROM-GOLD").hexdigest()

        save_path = card / "GBCSYS" / "SAVE" / "Pokemon Gold.srm"
        save_path.write_bytes(b"V1-BASE")
        cfg = self._make_cfg(conflict_policy="report")

        # Initial sync establishes baseline
        self.assertEqual(sync_card(card, cfg).uploaded, 1)

        # Both local SD and cloud diverge
        save_path.write_bytes(b"V2-LOCAL-EVERDRIVE")
        self.mock_state.put_save(rom_sha1, "default", "Pokemon Gold.srm", "gameboy", b"V2-CLOUD-ANALOGUE")

        r_conflict = sync_card(card, cfg)
        self.assertEqual(r_conflict.conflicts, 1)
        self.assertEqual(len(self.mock_state.conflicts), 1)
        self.assertEqual(save_path.read_bytes(), b"V2-LOCAL-EVERDRIVE")

        # Switching policy to keep_cloud backs up local and pulls cloud
        cfg_pull = self._make_cfg(conflict_policy="keep_cloud")
        r_pull = sync_card(card, cfg_pull)
        self.assertEqual(r_pull.downloaded, 1)
        self.assertEqual(r_pull.backups_created, 1)
        self.assertEqual(save_path.read_bytes(), b"V2-CLOUD-ANALOGUE")

    def test_cloud_only_restore_pass_uses_everdrive_n64_extensions(self) -> None:
        card = self.root / "SD_N64"
        (card / "ED64" / "SAVE").mkdir(parents=True)
        rom_bytes = b"N64-ROM-OOT"
        (card / "Zelda Ocarina of Time.z64").write_bytes(rom_bytes)
        rom_sha1 = hashlib.sha1(rom_bytes).hexdigest()

        # Cloud has a 32KB N64 SRAM save stored as .srm (e.g. uploaded from RetroArch)
        sram_32k = b"\xAA" * 32_768
        self.mock_state.put_save(rom_sha1, "default", "Zelda Ocarina of Time.srm", "n64", sram_32k)

        # Dry run first must not create the file
        r_dry = sync_card(card, self._make_cfg(dry_run=True))
        self.assertEqual(r_dry.restored, 1)
        self.assertFalse((card / "ED64" / "SAVE" / "Zelda Ocarina of Time.sra").exists())

        # Real sync restores as EverDrive-native .sra (32KB N64 SRAM)
        r_real = sync_card(card, self._make_cfg())
        self.assertEqual(r_real.restored, 1)
        restored_path = card / "ED64" / "SAVE" / "Zelda Ocarina of Time.sra"
        self.assertTrue(restored_path.is_file())
        self.assertEqual(restored_path.read_bytes(), sram_32k)

    def test_watcher_auto_syncs_on_insert_and_resyncs_after_reinsert(self) -> None:
        mounts_dir = self.root / "fake_mounts"
        mounts_dir.mkdir()
        card_path = mounts_dir / "EVERDRIVE_GBA"

        cfg = self._make_cfg(watch_roots=[mounts_dir])
        watcher = EverDriveWatcher(cfg, volume_provider=lambda: [p for p in mounts_dir.iterdir() if p.is_dir()])

        # Poll 1: no SD card inserted
        self.assertEqual(watcher.poll_once(), [])

        # Insert EverDrive-GBA SD card
        (card_path / "GBASYS" / "SAVE").mkdir(parents=True)
        (card_path / "Minish Cap.gba").write_bytes(b"GBA-ROM-MINISH")
        (card_path / "GBASYS" / "SAVE" / "Minish Cap.sav").write_bytes(b"MINISH-SAVE-1")

        # Poll 2: detects card and syncs once
        reports = watcher.poll_once()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].uploaded, 1)

        # Poll 3: card still inserted -> does NOT re-sync
        self.assertEqual(watcher.poll_once(), [])

        # Eject card (unmount)
        ejected = self.root / "ejected_card"
        card_path.rename(ejected)
        self.assertEqual(watcher.poll_once(), [])

        # Modify save on card while in console, then re-insert
        (ejected / "GBASYS" / "SAVE" / "Minish Cap.sav").write_bytes(b"MINISH-SAVE-2")
        ejected.rename(card_path)

        # Poll 5: re-insertion triggers a fresh sync!
        reports2 = watcher.poll_once()
        self.assertEqual(len(reports2), 1)
        self.assertEqual(reports2[0].uploaded, 1)

    def test_sgm_helper_cli_bridge_generates_everdrive_config_and_backups(self) -> None:
        card = self.root / "SD_BRIDGE"
        (card / "EDN8" / "SAVE").mkdir(parents=True)
        (card / "Zelda.nes").write_bytes(b"NES-ROM")
        (card / "EDN8" / "SAVE" / "Zelda.sav").write_bytes(b"NES-SAVE-DATA")

        captured_ini = self.root / "captured.ini"
        fake_helper = self.root / "fake-sgm-helper.sh"
        fake_helper.write_text(
            f"#!/bin/sh\n"
            f'while [ "$#" -gt 0 ]; do\n'
            f'  if [ "$1" = "--config" ]; then cp "$2" "{captured_ini}"; fi\n'
            f"  shift\n"
            f"done\n"
            f'echo "mock sgm-helper ok"\n',
            encoding="utf-8",
        )
        fake_helper.chmod(fake_helper.stat().st_mode | stat.S_IEXEC)

        cfg = self._make_cfg(sgm_helper_bin=str(fake_helper))
        report = sync_card(card, cfg)
        self.assertEqual(report.errors, 0)
        self.assertEqual(report.backups_created, 1)
        ini_text = captured_ini.read_text(encoding="utf-8")
        self.assertIn('PROFILE="everdrive"', ini_text)
        self.assertIn('SYSTEMS="nes"', ini_text)

    def test_cli_end_to_end_login_scan_sync_and_service(self) -> None:
        card = self.root / "SD_CLI"
        (card / "ED64" / "SAVE").mkdir(parents=True)
        self.mock_state.rom_catalog["mario kart 64"] = {
            "sha1": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "md5": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        }
        (card / "ED64" / "SAVE" / "Mario Kart 64.eep").write_bytes(b"\x55" * 512)

        cfg_file = self.root / "cli_config.toml"
        cfg_file.write_text(
            f'[server]\nurl = "{self.base_url}"\n\n'
            f'[storage]\nstate_dir = "{self.state_dir}"\nbackup_dir = "{self.backup_dir}"\n',
            encoding="utf-8",
        )

        self.assertEqual(
            cli_main(["-c", str(cfg_file), "login", "--email", "a@b.com", "--app-password", "good-pass"]),
            0,
        )
        self.assertEqual(cli_main(["-c", str(cfg_file), "scan", str(card), "--json"]), 0)
        self.assertEqual(cli_main(["-c", str(cfg_file), "sync", str(card)]), 0)
        self.assertIn(("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "default"), self.mock_state.saves_by_key)
        self.assertEqual(cli_main(["-c", str(cfg_file), "service", "print"]), 0)


if __name__ == "__main__":
    unittest.main()
