"""搜索词清理、图标升级、本地引擎兜底与严格匹配测试。"""
import io
import json
import os
import pickle
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import library
import scraper

ROOT = Path(__file__).resolve().parent.parent


def _png_bytes(size, color, mode="RGBA"):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def _noisy_png_bytes(size, alpha=255):
    """生成不可过度压缩的图片，确保字节密度通过 pick_hero / pick_fallback_hero 检查。"""
    w, h = size
    raw = bytearray(os.urandom(w * h * 4))
    raw[3::4] = bytes([alpha]) * (w * h)
    img = Image.frombytes("RGBA", (w, h), bytes(raw))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class SearchTitleTests(unittest.TestCase):
    def test_explicit_trailing_versions_are_removed(self):
        for name in ("Summer Memories_v1.20260503b", "Summer Memories v1.2.3",
                     "Summer Memories-Ver.1.2 beta2", "Summer Memories version 1.2.3",
                     "Summer Memories【v1.2.3】", "Summer Memories (Version 1.2)",
                     "Summer Memories_v1.2.3-PC", "Summer Memories_版本：1.2.3",
                     "サマー・メモリーズ！_v1.20260503b"):
            with self.subTest(name=name):
                expected = "サマー・メモリーズ！" if name.startswith("サマー") else "Summer Memories"
                self.assertEqual(scraper.search_title(name), expected)

    def test_pack_prefixes_and_release_suffixes_are_removed(self):
        cases = {
            "PC-Autumn Story": "Autumn Story",
            "[PC] Autumn Story": "Autumn Story",
            "【汉化】Autumn Story": "Autumn Story",
            "DEMO-2048 V1.0Autumn Story": "Autumn Story",
            "Star Quest - dev": "Star Quest",
            "Star Quest (Full Version)": "Star Quest",
            "Winter Harbor-P-0.50P1Complete": "Winter Harbor",
            "Summer Memories v1.2 (Full Version)": "Summer Memories",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(scraper.search_title(raw), expected)

    def test_title_numbers_and_internal_versions_are_preserved(self):
        for name in ("Summer Memories 2", "Summer Memories 1.23", "Summer Memories 2026",
                     "Summer Memories v1.2 Deluxe", "Summer Memories Verbatim", "v1.2.3",
                     "Summer Memories (1.2)", "Summer Memories 2: A New Start",
                     "PC Building Simulator", "Autumn Story Demo"):
            with self.subTest(name=name):
                self.assertEqual(scraper.search_title(name), name)

    def test_search_candidates_include_exe_stem_and_safe_fallbacks(self):
        game = {"name": "DEMO-2048 V1.0Autumn Story", "exe": "Autumn Story (v.1.00) .exe"}
        self.assertEqual(scraper.search_candidates(game, {"name": None}), ["Autumn Story"])

        game2 = {"name": "Star Quest-Chapter1Day1to12", "exe": "StarQuest.exe"}
        self.assertEqual(
            scraper.search_candidates(game2, {"name": None, "alt_name": "Star Quest"}),
            ["Star Quest-Chapter1Day1to12", "Star Quest"],
        )

        game3 = {"name": "星辰物语 v1.0.10 ✦外传✦", "exe": "Game.exe"}
        self.assertEqual(scraper.search_candidates(game3, {"name": None}), ["星辰物语 v1.0.10 ✦外传✦", "星辰物语"])

        game4 = {"name": "星辰物语1.05", "exe": "nw.exe"}
        self.assertEqual(scraper.search_candidates(game4, {"name": None}), ["星辰物语1.05", "星辰物语"])

    def test_search_cleans_query_for_all_sources(self):
        sources = {"steam": Mock(return_value=[]), "dlsite": Mock(return_value=[])}
        with patch.dict(scraper.SEARCHERS, sources, clear=True):
            self.assertEqual(scraper.search("Summer Memories_v1.20260503b"), ([], []))
        for source in sources.values():
            source.assert_called_once_with("Summer Memories")

    def test_links_are_recognized_before_removing_suffixes(self):
        url = "https://example-studio.itch.io/summer-memories-v1-2"
        with patch.object(scraper, "lookup_link", return_value=([], [])) as lookup, \
             patch.object(scraper, "search_title", side_effect=AssertionError("官网链接不能按文件名清理")):
            scraper.search(url)
        lookup.assert_called_once_with("itch", url)

    def test_exact_match_ignores_local_version_but_rejects_other_games(self):
        result = {"source": "dlsite", "id": "RJ12345678", "title": "Summer Memories 2", "alt": ""}
        self.assertIs(scraper.exact_match("Summer Memories 2_v1.20260503b", [result]), result)
        self.assertIsNone(scraper.exact_match("Summer Memories_v1.20260503b", [result]))
        self.assertIsNone(scraper.exact_match("Summer", [result]))

    def test_exact_match_retains_source_priority_and_punctuation_rules(self):
        results = [{"source": source, "id": "example", "title": "サマー・メモリーズ!", "alt": ""}
                   for source in ("dlsite", "steam")]
        self.assertEqual(scraper.exact_match("サマー・メモリーズ！_v1.2.3", results)["source"], "steam")

    def test_automatic_scrape_uses_clean_title_and_accepts_official_match(self):
        game = {"id": 1, "name": "Summer Memories_v1.20260503b", "missing": 0, "is_wishlist": 0,
                "meta_source": "", "meta_id": "", "developer": "", "scrape_status": "unmatched", "exe": "Game.exe"}
        local = {"name": game["name"], "alt_name": "", "developer": "", "hero": None, "logo": None, "icon": None}
        hit = {"source": "dlsite", "id": "RJ12345678", "title": "Summer Memories", "alt": ""}
        details = Mock(return_value={**hit})
        with patch.object(scraper.library, "get_game", return_value=game), \
             patch.object(scraper, "local_for", return_value=(local, None)), \
             patch.object(scraper, "find_dlsite_code", return_value=None), \
             patch.object(scraper, "search", return_value=([hit], [])) as search, \
             patch.dict(scraper.DETAILS, {"dlsite": details}), \
             patch.object(scraper, "apply", return_value={"game_id": 1}) as apply:
            message, reachable = scraper.auto_scrape(1)
        search.assert_called_once_with("Summer Memories", developer="")
        details.assert_called_once_with("RJ12345678")
        self.assertEqual(apply.call_args.args[1]["title"], "Summer Memories")
        self.assertTrue(reachable)
        self.assertIn("DLsite", message)

    def test_automatic_scrape_falls_back_to_exe_stem_candidate(self):
        game = {"id": 2, "name": "UnrelatedPackTag", "missing": 0, "is_wishlist": 0,
                "meta_source": "", "meta_id": "", "developer": "", "scrape_status": "unmatched",
                "exe": "WinterHarbor.exe"}
        local = {"name": None, "alt_name": "", "developer": "", "hero": None, "logo": None, "icon": None}
        hit = {"source": "steam", "id": "999999", "title": "Winter Harbor", "alt": ""}

        def fake_search(term, developer=""):
            return ([hit], []) if term == "Winter Harbor" else ([], [])

        with patch.object(scraper.library, "get_game", return_value=game), \
             patch.object(scraper, "local_for", return_value=(local, None)), \
             patch.object(scraper, "find_dlsite_code", return_value=None), \
             patch.object(scraper, "search", side_effect=fake_search) as search, \
             patch.dict(scraper.DETAILS, {"steam": Mock(return_value={**hit})}), \
             patch.object(scraper, "apply", return_value={"game_id": 2}) as apply:
            message, reachable = scraper.auto_scrape(2)
        self.assertEqual([c.args[0] for c in search.call_args_list], ["UnrelatedPackTag", "Winter Harbor"])
        self.assertEqual(apply.call_args.args[1]["title"], "Winter Harbor")
        self.assertTrue(reachable)
        self.assertIn("Steam", message)


class LocalIconAndArtFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_base = ROOT / "tmp"
        cls.created_temp_base = not cls.temp_base.exists()
        cls.temp_base.mkdir(exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        if cls.created_temp_base:
            try:
                cls.temp_base.rmdir()
            except OSError:
                pass

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="scraper-local-", dir=self.temp_base)
        self.root = Path(self.temporary.name)
        self.covers = self.root / "data" / "covers"
        self.covers.mkdir(parents=True)
        library._engine_icon_cache.clear()

    def tearDown(self):
        library._engine_icon_cache.clear()
        self.temporary.cleanup()

    def test_detect_engine_recognizes_embedded_godot_pck(self):
        folder = self.root / "AutumnStory"
        folder.mkdir()
        exe = folder / "AutumnStory.exe"
        pck_body = b"GDPC" + struct.pack("<IIII", 2, 4, 2, 1) + b"\x00" * 64
        exe.write_bytes(b"MZ" + b"\x00" * 64 + pck_body + struct.pack("<Q4s", len(pck_body), b"GDPC"))

        plain_folder = self.root / "PlainApp"
        plain_folder.mkdir()
        (plain_folder / "PlainApp.exe").write_bytes(b"MZ" + b"\x00" * 128)

        files, dirs = library._files_and_dirs(folder)
        self.assertEqual(library.detect_engine(folder, files, dirs), ("Godot", ["AutumnStory.exe"]))
        p_files, p_dirs = library._files_and_dirs(plain_folder)
        self.assertEqual(library.detect_engine(plain_folder, p_files, p_dirs), ("", []))

    def test_pick_local_icon_upgrades_engine_default_to_game_icon_and_keeps_custom_exe(self):
        # 构造一张充当引擎默认图标的 64x64 纯色图，并用它的像素指纹模拟默认图标。
        default_img = Image.new("RGBA", (64, 64), (10, 20, 30, 255))
        default_hash = library._icon_pixel_hash(default_img)
        custom_exe_img = Image.new("RGBA", (64, 64), (200, 50, 50, 255))
        game_icon_bytes = _png_bytes((128, 128), (40, 180, 90, 255))

        rpg_dir = self.root / "StarQuest"
        (rpg_dir / "www" / "icon").mkdir(parents=True)
        (rpg_dir / "www" / "icon" / "icon.png").write_bytes(game_icon_bytes)
        (rpg_dir / "Game.exe").write_bytes(b"MZ")

        def write_default_exe_icon(_exe, out_path):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            default_img.save(out_path, "PNG")
            return True

        def write_custom_exe_icon(_exe, out_path):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            custom_exe_img.save(out_path, "PNG")
            return True

        with patch.object(library, "COVER_DIR", self.covers), \
             patch.object(library, "ENGINE_ICON_HASHES", frozenset({default_hash})):
            # 1) exe 是引擎默认图标时，应改用 www/icon/icon.png 存成 game-icon
            with patch.object(library, "extract_icon", side_effect=write_default_exe_icon):
                chosen = library.pick_local_icon(10, rpg_dir, "Game.exe", "RPG Maker MV/MZ")
            self.assertEqual(chosen, "10-game-icon.png")
            self.assertFalse(library.is_engine_icon(chosen))

            # 2) exe 已有自定义图标时，应保留 exe 图标
            with patch.object(library, "extract_icon", side_effect=write_custom_exe_icon):
                chosen_custom = library.pick_local_icon(11, rpg_dir, "Game.exe", "RPG Maker MV/MZ")
            self.assertEqual(chosen_custom, "11-icon.png")
            self.assertFalse(library.is_engine_icon(chosen_custom))

            # 3) 如果 icon/icon.png 本身也是引擎默认图标，则拒绝升级，仍标记为默认图标
            default_img.save(rpg_dir / "www" / "icon" / "icon.png", "PNG")
            with patch.object(library, "extract_icon", side_effect=write_default_exe_icon):
                chosen_still_default = library.pick_local_icon(12, rpg_dir, "Game.exe", "RPG Maker MV/MZ")
            self.assertEqual(chosen_still_default, "12-icon.png")
            self.assertTrue(library.is_engine_icon(chosen_still_default))

    def test_rpgmaker_titles2_picks_opaque_background_and_transparent_logo(self):
        folder = self.root / "StarQuestRPG"
        (folder / "www" / "data").mkdir(parents=True)
        (folder / "www" / "img" / "titles2").mkdir(parents=True)
        (folder / "www" / "data" / "System.json").write_text(
            json.dumps({"gameTitle": "Star Quest", "hasEncryptedImages": False}),
            encoding="utf-8",
        )
        # 透明叠加层体积更大也不应被当成背景图
        (folder / "www" / "img" / "titles2" / "Title_Overlay.png").write_bytes(_noisy_png_bytes((1280, 720), alpha=0))
        (folder / "www" / "img" / "titles2" / "Background.png").write_bytes(_noisy_png_bytes((1280, 720), alpha=255))
        (folder / "www" / "img" / "titles2" / "Logo_1.png").write_bytes(_png_bytes((600, 200), (255, 255, 255, 0)))

        game = {"path": str(folder), "platform": "PC", "engine": "RPG Maker MV/MZ", "exe": "Game.exe"}
        with patch.object(library, "ROOT", self.root):
            info = scraper.local_info(game)
        self.assertEqual(info["name"], "Star Quest")
        self.assertIsNotNone(info["hero"])
        self.assertEqual(info["hero"].size, (1280, 720))
        self.assertGreaterEqual(scraper.opaque_ratio(info["hero"]), 0.95)
        self.assertIsNotNone(info["logo"])

    def test_renpy_reads_options_and_rpa_window_icon_and_fallback_hero(self):
        folder = self.root / "WinterHarbor"
        (folder / "renpy").mkdir(parents=True)
        game_dir = folder / "game"
        game_dir.mkdir()
        (game_dir / "options.rpy").write_text(
            'define config.name = _("Winter Harbor")\n'
            'define build.name = "WinterHarbor"\n'
            'define config.window_icon = "gui/window_icon.png"\n',
            encoding="utf-8",
        )
        # 把 window_icon 与一张无关键词的横版不透明实景图、一张透明立绘都打包进 .rpa
        icon_bytes = _png_bytes((128, 128), (90, 120, 220, 255))
        sprite_bytes = _noisy_png_bytes((1200, 720), alpha=0)
        scene_bytes = _noisy_png_bytes((1000, 600), alpha=255)
        offset = 34
        payload = icon_bytes + sprite_bytes + scene_bytes
        index = {
            "gui/window_icon.png": [(offset, len(icon_bytes), b"")],
            "images/cg_overlay.png": [(offset + len(icon_bytes), len(sprite_bytes), b"")],
            "images/harbor_scene.png": [(offset + len(icon_bytes) + len(sprite_bytes), len(scene_bytes), b"")],
        }
        compressed_index = zlib.compress(pickle.dumps(index))
        index_offset = offset + len(payload)
        (game_dir / "archive.rpa").write_bytes(
            f"RPA-3.0 {index_offset:016x} {0:08x}\n".encode("ascii") + payload + compressed_index
        )

        game = {"path": str(folder), "platform": "PC", "engine": "Ren'Py", "exe": "WinterHarbor.exe"}
        with patch.object(library, "ROOT", self.root):
            info = scraper.local_info(game)
        self.assertEqual(info["name"], "Winter Harbor")
        self.assertEqual(info["alt_name"], "Winter Harbor")
        self.assertIsNotNone(info["icon"])
        self.assertEqual(info["icon"].size, (128, 128))
        self.assertIsNotNone(info["hero"])
        self.assertEqual(info["hero"].size, (1000, 600))

    def test_godot_ignores_addon_logo_and_uses_opaque_landscape_fallback(self):
        folder = self.root / "GodotHarbor"
        folder.mkdir()
        exe = folder / "GodotHarbor.exe"
        # 构造一个最小 Godot v2 单文件内嵌 PCK：含 project.binary、一个 addons 插件 logo、一张透明横图和一张不透明实景图
        project_val = struct.pack("<II", 4, len(b"Godot Harbor")) + b"Godot Harbor"
        project_bin = (
            b"ECFG" + struct.pack("<I", 1)
            + struct.pack("<I", len(b"application/config/name")) + b"application/config/name"
            + struct.pack("<I", len(project_val)) + project_val
        )

        def make_ctex(w, h, png_bytes):
            return b"GST2" + struct.pack("<III", 1, w, h) + b"\x00" * 16 + png_bytes

        addon_logo = make_ctex(512, 512, _png_bytes((512, 512), (255, 0, 0, 0)))
        fog_layer = make_ctex(1280, 720, _noisy_png_bytes((1280, 720), alpha=0))
        scene_bg = make_ctex(1280, 720, _noisy_png_bytes((1280, 720), alpha=255))

        items = [
            ("project.binary", project_bin),
            ("addons/demo_plugin/plugin_logo.png.import", b"[remap]"),
            (".godot/imported/plugin_logo.png-0123456789abcdef0123456789abcdef.ctex", addon_logo),
            (".godot/imported/fog_layer.png-0123456789abcdef0123456789abcdef.ctex", fog_layer),
            (".godot/imported/harbor_bg.png-0123456789abcdef0123456789abcdef.ctex", scene_bg),
        ]
        header = b"GDPC" + struct.pack("<IIIIIIQ", 2, 4, 2, 1, 0, 0, 0)  # placeholder
        # fmt=2: magic(4) + fmt(4) + ver(12) + flags(4) + base(8) + reserved(64) + count(4)
        dir_entries = bytearray()
        # 计算目录长度以确定 data_base
        entry_len = sum(4 + len(("res://" + name).encode("utf-8")) + 16 + 16 + 4 for name, _ in items)
        data_base = 4 + 4 + 12 + 4 + 8 + 64 + 4 + entry_len
        cursor = 0
        blob = bytearray()
        for name, data in items:
            raw_name = ("res://" + name).encode("utf-8")
            dir_entries += struct.pack("<I", len(raw_name)) + raw_name
            dir_entries += struct.pack("<QQ", cursor, len(data)) + b"\x00" * 16 + struct.pack("<I", 0)
            blob += data
            cursor += len(data)
        pck_body = (
            b"GDPC" + struct.pack("<IIII", 2, 4, 2, 1)
            + struct.pack("<IQ", 0, data_base)
            + b"\x00" * 64
            + struct.pack("<I", len(items))
            + bytes(dir_entries) + bytes(blob)
        )
        exe.write_bytes(b"MZ" + b"\x00" * 64 + pck_body + struct.pack("<Q4s", len(pck_body), b"GDPC"))

        game = {"path": str(folder), "platform": "PC", "engine": "Godot", "exe": "GodotHarbor.exe"}
        with patch.object(library, "ROOT", self.root):
            info = scraper.local_info(game)
        self.assertEqual(info["name"], "Godot Harbor")
        self.assertIsNone(info["logo"])
        self.assertIsNotNone(info["hero"])
        self.assertEqual(info["hero"].size, (1280, 720))
        self.assertGreaterEqual(scraper.opaque_ratio(info["hero"]), 0.95)

