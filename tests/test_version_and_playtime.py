"""版本号自动提取（本地多引擎 + 官网多平台）与游玩时长管理/统计测试。"""
import json
import struct
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import auto_extract
import game_manager
import library
import scraper
import wishlist


def _build_ecfg(entries):
    buf = bytearray(b"ECFG")
    buf += struct.pack("<I", len(entries))
    for key, val in entries.items():
        kb = key.encode("utf-8")
        vb = val.encode("utf-8")
        vchunk = struct.pack("<II", 4, len(vb)) + vb
        buf += struct.pack("<I", len(kb)) + kb
        buf += struct.pack("<I", len(vchunk)) + vchunk
    return bytes(buf)


def _build_minimal_pck(files):
    # Godot PCK format 2 (unencrypted)
    header = bytearray()
    header += b"GDPC"
    header += struct.pack("<IIII", 2, 4, 2, 0)  # fmt=2, engine 4.2.0
    flags = 0
    # 先构造目录拿到总长度
    dir_entries = bytearray()
    payload = bytearray()
    for name, data in files.items():
        nb = name.encode("utf-8")
        offset = len(payload)
        dir_entries += struct.pack("<I", len(nb)) + nb
        dir_entries += struct.pack("<QQ", offset, len(data))
        dir_entries += b"\x00" * 16  # md5
        dir_entries += struct.pack("<I", 0)  # entry flags
        payload += data
    base = 4 + 16 + 12 + 64 + 4 + len(dir_entries)
    header += struct.pack("<IQ", flags, base)
    header += b"\x00" * 64
    header += struct.pack("<I", len(files))
    return bytes(header + dir_entries + payload)


def _build_minimal_axml(version_name):
    # 构造极简 Android Binary XML：仅包含字符串池 + manifest START_TAG（带 versionName 属性）
    strings = ["manifest", "versionName", version_name]
    pool_data = bytearray()
    offsets = []
    for s in strings:
        offsets.append(len(pool_data))
        enc = s.encode("utf-16le")
        pool_data += struct.pack("<H", len(s)) + enc + b"\x00\x00"
    while len(pool_data) % 4:
        pool_data += b"\x00"
    strings_start = 28 + len(strings) * 4
    sp_size = strings_start + len(pool_data)
    sp_chunk = struct.pack(
        "<HHIIIIIII",
        0x0001, 28, sp_size,
        len(strings), 0, 0, strings_start, 0, 0,
    )
    # 修正 header：StringPool header 为 28 字节（type:2, hdr:2, size:4, strCount:4, styleCount:4, flags:4, strStart:4, styleStart:4）
    sp_chunk = struct.pack("<HHI", 0x0001, 28, sp_size) + struct.pack("<IIIII", len(strings), 0, 0, strings_start, 0)
    for off in offsets:
        sp_chunk += struct.pack("<I", off)
    sp_chunk += pool_data

    # START_TAG chunk: 36 bytes header/ext + 1 attribute (20 bytes) = 56 bytes
    start_tag = bytearray()
    start_tag += struct.pack("<HHI", 0x0102, 16, 56)
    start_tag += struct.pack("<II", 1, 0xFFFFFFFF)  # line, comment
    start_tag += struct.pack("<II", 0xFFFFFFFF, 0)  # ns, name="manifest" (idx 0)
    start_tag += struct.pack("<HHHHHH", 20, 20, 1, 0, 0, 0)  # attrStart, attrSize, attrCount=1
    # attr: ns=-1, name=1("versionName"), rawValue=2(version_name), size=8, res0=0, type=3(STRING), data=2
    start_tag += struct.pack("<IIIHBBI", 0xFFFFFFFF, 1, 2, 8, 0, 3, 2)

    total = 8 + len(sp_chunk) + len(start_tag)
    return struct.pack("<HHI", 0x0003, 8, total) + bytes(sp_chunk) + bytes(start_tag)


class LocalVersionTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "tmp"
        if not base.exists():
            base.mkdir()
            self.addCleanup(base.rmdir)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))

    def test_parse_name_and_extract_version_patterns(self):
        cases = [
            ("SummerMemories-1.5.2-pc", "Summer Memories", "1.5.2"),
            ("星月物语1.05", "星月物语", "1.05"),
            ("星月物语[Ver.1.2.3-beta2]", "星月物语", "1.2.3-beta2"),
            ("FZGAME-2996 V1.0Life with the tribe", "FZGAME-2996 V1.0Life with the tribe", "1.0"),
            ("FutariuumsGate-P-0.50P1Complete-market", "Futariuums Gate-P-0.50P1Complete", "0.50"),
            ("R6V2.18LW", "R6V2.18LW", "2.18"),
            ("Game_v1.20260503b", "Game", "1.20260503b"),
            ("MyGame_2025.05.01", "My Game 2025.05.01", ""),
            ("Solo Journey 35-Year-Old", "Solo Journey 35-Year-Old", ""),
        ]
        for raw, expected_name, expected_ver in cases:
            with self.subTest(raw=raw):
                name, ver = library.parse_name(raw)
                self.assertEqual(ver, expected_ver)
                if expected_name:
                    self.assertEqual(name, expected_name)

    def test_renpy_options_version(self):
        game_dir = self.folder / "StarStory"
        (game_dir / "renpy").mkdir(parents=True)
        (game_dir / "game").mkdir(parents=True)
        (game_dir / "StarStory.exe").write_bytes(b"MZ")
        (game_dir / "StarStory.py").write_text("", encoding="utf-8")
        (game_dir / "game" / "options.rpy").write_text(
            'define config.name = _("Star Story")\ndefine config.version = "v0.8.4"\n',
            encoding="utf-8",
        )
        info = library.detect_game(game_dir)
        self.assertEqual(info["engine"], "Ren'Py")
        self.assertEqual(info["version"], "0.8.4")

    def test_rpgmaker_system_and_package_version(self):
        game_dir = self.folder / "MoonQuest"
        (game_dir / "www" / "js").mkdir(parents=True)
        (game_dir / "www" / "data").mkdir(parents=True)
        (game_dir / "Game.exe").write_bytes(b"MZ")
        (game_dir / "www" / "js" / "rpg_core.js").write_text("", encoding="utf-8")
        (game_dir / "www" / "data" / "System.json").write_text(
            json.dumps({"gameTitle": "月之物语 v1.0.10"}), encoding="utf-8"
        )
        info = library.detect_game(game_dir)
        self.assertEqual(info["engine"], "RPG Maker MV/MZ")
        self.assertEqual(info["version"], "1.0.10")

    def test_godot_pck_version(self):
        game_dir = self.folder / "CloudGarden"
        game_dir.mkdir()
        (game_dir / "CloudGarden.exe").write_bytes(b"MZ")
        ecfg = _build_ecfg({"application/config/name": "Cloud Garden", "application/config/version": "0.9.3"})
        (game_dir / "CloudGarden.pck").write_bytes(_build_minimal_pck({"project.binary": ecfg}))
        info = library.detect_game(game_dir)
        self.assertEqual(info["engine"], "Godot")
        self.assertEqual(info["version"], "0.9.3")

    def test_unity_globalgamemanagers_version(self):
        game_dir = self.folder / "SkyArena"
        data_dir = game_dir / "SkyArena_Data"
        data_dir.mkdir(parents=True)
        (game_dir / "UnityPlayer.dll").write_bytes(b"MZ")
        (game_dir / "SkyArena.exe").write_bytes(b"MZ")
        (data_dir / "app.info").write_text("DemoStudio\nSkyArena\n", encoding="utf-8")

        def pack_str(s):
            b = s.encode("utf-8")
            pad = (4 - (len(b) % 4)) % 4
            return struct.pack("<I", len(b)) + b + b"\x00" * pad

        # 头部带 Unity 引擎版本号（不能误判），productName 后 3 个相邻版本串末尾为 bundleVersion
        blob = b"6000.0.63f1\x00" + b"\x00" * 64 + pack_str("SkyArena") + b"\x00" * 64
        blob += pack_str("1.0") + pack_str("1.0") + pack_str("1.4.2")
        (data_dir / "globalgamemanagers").write_bytes(blob)
        info = library.detect_game(game_dir)
        self.assertEqual(info["engine"], "Unity")
        self.assertEqual(info["version"], "1.4.2")

    def test_apk_manifest_version(self):
        apk = self.folder / "PocketQuest.apk"
        with zipfile.ZipFile(apk, "w") as zf:
            zf.writestr("AndroidManifest.xml", _build_minimal_axml("2.3.5"))
        info = library.apk_entry(apk)
        self.assertEqual(info["version"], "2.3.5")

    def test_publish_game_preserves_archive_version_in_source_name(self):
        staging = self.folder / "staging"
        inner = staging / "DreamIsland"
        inner.mkdir(parents=True)
        (inner / "Dream.exe").write_bytes(b"MZ")
        (inner / "helper.dll").write_bytes(b"MZ")
        dest = self.folder / "games"
        published = auto_extract.publish_game(staging, dest, title="DreamIsland_v1.8.2")
        info = library.detect_game(published)
        self.assertEqual(info["name"], "Dream Island")
        self.assertEqual(info["version"], "1.8.2")

    def test_scan_backfills_blank_version_and_respects_lock(self):
        db = self.folder / "library.db"
        games_dir = self.folder / "games"
        game_dir = games_dir / "StarVillage"
        (game_dir / "renpy").mkdir(parents=True)
        (game_dir / "game").mkdir(parents=True)
        (game_dir / "StarVillage.exe").write_bytes(b"MZ")
        (game_dir / "StarVillage.py").write_text("", encoding="utf-8")
        with patch.object(library, "DB_PATH", db), patch.object(library, "COVER_DIR", self.folder / "covers"), \
                patch.object(library, "watch_roots", return_value=([games_dir], 3)):
            library.init_db()
            library.scan()
            gid = library.list_games()[0]["id"]
            self.assertEqual(library.get_game(gid)["version"], "")
            # 补上内部版本后刷新自动回填
            (game_dir / "game" / "options.rpy").write_text('define config.version = "0.6.1"\n', encoding="utf-8")
            library.scan()
            self.assertEqual(library.get_game(gid)["version"], "0.6.1")
            # 手动清空后锁定，扫描不会再次覆盖
            library.update_game(gid, {"version": ""})
            library.scan()
            self.assertEqual(library.get_game(gid)["version"], "")
            self.assertEqual(library.get_game(gid)["version_locked"], 1)


class OnlineVersionTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "tmp"
        if not base.exists():
            base.mkdir()
            self.addCleanup(base.rmdir)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))
        self.enterContext(patch.object(library, "DB_PATH", self.folder / "library.db"))
        library.init_db()

    def test_version_fields_picks_highest_and_ignores_system_versions(self):
        desc = "Requirements: Windows 10.0, DirectX 11.0.\nLatest version: v1.4.2\nPrevious: 1.3.0"
        res = scraper.version_fields("Sample Quest", desc)
        self.assertEqual(res["online_version"], "1.4.2")
        self.assertEqual(res["version_evidence"], "官网说明")

    def test_itch_uploads_prefer_non_demo_highest_version(self):
        page = (
            '<div class="upload_name">SampleQuest-Demo-0.2-win.zip</div>'
            '<div class="upload_name">SampleQuest-1.5.1-win.zip</div>'
            '<div class="upload_name">SampleQuest-1.5.1-mac.zip</div>'
            '<div class="upload_name">SampleQuest-1.4.0-win.zip</div>'
        )
        res = scraper.version_fields("Sample Quest", "", page)
        self.assertEqual(res["online_version"], "1.5.1")
        self.assertEqual(res["version_evidence"], "官网下载文件名")

        display_page = (
            '<div class="upload_name">StarQuest V.07.5a - PC</div>'
            '<div class="upload_name">StarQuest v.07.5a - Linux</div>'
        )
        res2 = scraper.version_fields("Star Quest", "", display_page)
        self.assertEqual(res2["online_version"], "07.5a")
        self.assertEqual(res2["version_evidence"], "官网下载文件名")

    def test_itch_devlog_fallback_version(self):
        page = '<section class="devlogs"><a href="/sample/devlog/12345/update">Release Update v0.9.5 - New Chapter!</a></section>'
        self.assertEqual(scraper.itch_devlog_versions(page), ["0.9.5"])

    def test_dlsite_update_section_version(self):
        page = '<div class="version_up"><p>2026/05/01 Ver.1.02 修正</p><p>2026/06/10 Ver.1.08 追加剧情</p></div>'
        vers = scraper.dlsite_page_versions(page)
        self.assertEqual(scraper._pick_version(vers), "1.08")

    def test_steam_news_versions(self):
        fake_news = {
            "appnews": {
                "newsitems": [
                    {"title": "Weekend Community Spotlight"},
                    {"title": "Patch 1.3.4 - Balance & Bug Fixes"},
                    {"title": "Update 1.2.0 Released"},
                ]
            }
        }
        with patch.object(scraper, "get_json", return_value=fake_news):
            self.assertEqual(scraper.steam_news_versions("12345"), ["1.3.4"])

    def test_local_matched_game_tracks_online_version_comparison(self):
        with library.connect() as conn:
            gid = conn.execute(
                "INSERT INTO games(path, name, version, meta_source, meta_id, added_at)"
                " VALUES ('games/demo', 'Demo Quest', '1.0.0', 'itch', 'https://a.itch.io/demo', '2026-12-01 10:00:00')"
            ).lastrowid
        wishlist.record_version(gid, "1.2.0", "官网下载文件名")
        games = wishlist.decorate(library.list_games())
        self.assertEqual(games[0]["latest_version"], "1.2.0")
        self.assertEqual(games[0]["version_comparison"], "newer")


class PlaytimeAndStatsApiTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "tmp"
        if not base.exists():
            base.mkdir()
            self.addCleanup(base.rmdir)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))
        self.enterContext(patch.object(library, "DB_PATH", self.folder / "library.db"))
        self.enterContext(patch.object(library, "COVER_DIR", self.folder / "covers"))
        library.init_db()
        game_manager.lock_all_group_sessions()
        self.client = TestClient(game_manager.app, base_url="http://127.0.0.1")
        self.headers = {"X-Token": game_manager.TOKEN}

        with library.connect() as conn:
            self.pc_id = conn.execute(
                "INSERT INTO games(path, name, version, platform, added_at)"
                " VALUES ('games/pc1', '星河旅人', '1.2', 'PC', '2026-12-01 10:00:00')"
            ).lastrowid
            self.apk_id = conn.execute(
                "INSERT INTO games(path, name, version, platform, added_at)"
                " VALUES ('android/a1.apk', '口袋星语', '2.0', '安卓', '2026-12-01 10:00:00')"
            ).lastrowid
            self.wish_id = conn.execute(
                "INSERT INTO games(path, name, is_wishlist, wishlisted_at, meta_source, meta_id, added_at)"
                " VALUES ('_wishlist/w1', '云端物语', 1, '2026-12-01 10:00:00', 'steam', '999', '2026-12-01 10:00:00')"
            ).lastrowid
            self.secret_id = conn.execute(
                "INSERT INTO games(path, name, version, platform, added_at)"
                " VALUES ('games/secret1', '私密日记', '1.0', 'PC', '2026-12-01 10:00:00')"
            ).lastrowid

    def test_manual_session_crud_and_validation(self):
        now = datetime.now().replace(microsecond=0)
        start_str = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        # 安卓游戏也能手动补录
        resp = self.client.post(
            f"/api/games/{self.apk_id}/sessions",
            json={"started_at": start_str, "seconds": 3600, "note": "手机上推完序章"},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200)
        sid = resp.json()["session"]["id"]
        self.assertEqual(resp.json()["session"]["source"], "manual")
        self.assertEqual(resp.json()["session"]["version"], "2.0")
        self.assertEqual(resp.json()["summary"]["total_seconds"], 3600)

        # 愿望单不允许补录
        wish_resp = self.client.post(
            f"/api/games/{self.wish_id}/sessions",
            json={"started_at": start_str, "seconds": 600},
            headers=self.headers,
        )
        self.assertEqual(wish_resp.status_code, 400)

        # 修改时长和备注
        patch_resp = self.client.patch(
            f"/api/games/{self.apk_id}/sessions/{sid}",
            json={"seconds": 1800, "note": "修正挂机"},
            headers=self.headers,
        )
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.json()["session"]["seconds"], 1800)
        self.assertEqual(patch_resp.json()["session"]["note"], "修正挂机")
        self.assertEqual(patch_resp.json()["summary"]["total_seconds"], 1800)

        # 删除记录
        del_resp = self.client.delete(f"/api/games/{self.apk_id}/sessions/{sid}", headers=self.headers)
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()["summary"]["total_seconds"], 0)

    def test_active_session_cannot_be_edited_or_deleted(self):
        active_sid = library.start_session(self.pc_id, "1.2")
        p = self.client.patch(
            f"/api/games/{self.pc_id}/sessions/{active_sid}",
            json={"seconds": 120},
            headers=self.headers,
        )
        self.assertEqual(p.status_code, 400)
        d = self.client.delete(f"/api/games/{self.pc_id}/sessions/{active_sid}", headers=self.headers)
        self.assertEqual(d.status_code, 400)

    def test_stats_aggregation_and_hidden_group_isolation(self):
        # 创建一个隐藏分组并放入 secret_id
        grp_resp = self.client.post(
            "/api/groups",
            json={"name": "私人收藏", "hidden": True, "password": "secret-pass"},
            headers=self.headers,
        )
        self.assertEqual(grp_resp.status_code, 200)
        gid = grp_resp.json()["id"]
        move_resp = self.client.put(f"/api/games/{self.secret_id}/group", json={"group_id": gid}, headers=self.headers)
        self.assertEqual(move_resp.status_code, 200)

        today_str = datetime.now().replace(hour=20, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
        yesterday_str = (datetime.now() - timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")

        library.add_manual_session(self.pc_id, today_str, 5400, "主线")
        library.add_manual_session(self.pc_id, yesterday_str, 1800, "支线")
        library.add_manual_session(self.secret_id, today_str, 9000, "隐藏游戏游玩")

        # 锁定隐藏分组后查询统计：不得包含隐藏游戏的 9000 秒
        self.client.post("/api/groups/lock", headers=self.headers)
        locked_stats = self.client.get("/api/stats", headers=self.headers).json()
        self.assertEqual(locked_stats["summary"]["today_seconds"], 5400)
        self.assertEqual(locked_stats["summary"]["total_seconds"], 7200)
        self.assertEqual(locked_stats["summary"]["streak_days"], 2)
        self.assertEqual(len(locked_stats["days_14"]), 14)
        self.assertEqual(len(locked_stats["days_30"]), 30)
        self.assertTrue(len(locked_stats["heatmap"]) >= 106)
        self.assertEqual([r["id"] for r in locked_stats["rankings"]["all"]], [self.pc_id])
        self.assertNotIn(self.secret_id, [r["game_id"] for r in locked_stats["recent"]])

        # 解锁隐藏分组后：统计立刻包含隐藏游戏
        unlock = self.client.post("/api/groups/unlock", json={"password": "secret-pass"}, headers=self.headers)
        self.assertEqual(unlock.status_code, 200)
        unlocked_stats = self.client.get("/api/stats", headers=self.headers).json()
        self.assertEqual(unlocked_stats["summary"]["today_seconds"], 14400)
        self.assertEqual(unlocked_stats["summary"]["total_seconds"], 16200)
        self.assertEqual(unlocked_stats["rankings"]["all"][0]["id"], self.secret_id)


if __name__ == "__main__":
    unittest.main()
