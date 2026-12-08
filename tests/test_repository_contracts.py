"""核对独立入口、页面资源、登录窗口与公开格式之间的约定。"""
import ast
import inspect
import io
import json
import pickle
import runpy
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch
from urllib.parse import parse_qs, urlsplit

import auto_extract
import cecold
import itch_account


ROOT = Path(__file__).resolve().parents[1]


class PageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.assets.append(values["src"])
        if tag == "link" and "stylesheet" in values.get("rel", "").split():
            self.assets.append(values["href"])


class RepositoryContracts(unittest.TestCase):
    def test_extractor_has_no_imports_from_the_application(self):
        modules = {p.stem for p in ROOT.glob("*.py")} - {"auto_extract"}
        syntax = ast.parse((ROOT / "auto_extract.py").read_text("utf-8"))
        imports = set()
        for node in ast.walk(syntax):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        self.assertFalse(modules & imports, sorted(modules & imports))

    def test_rendered_themes_load_versioned_assets(self):
        from fastapi.testclient import TestClient
        import game_manager as manager

        with TestClient(manager.app, base_url="http://localhost") as client:
            for theme in manager.THEMES:
                with self.subTest(theme=theme), patch.object(manager, "load_config", return_value={"theme": theme}):
                    response = client.get("/")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Cache-Control"], "no-cache")
                    self.assertIn(f'data-theme="{theme}"', response.text)
                    self.assertIn(manager.TOKEN, response.text)
                    parser = PageAssets()
                    parser.feed(response.text)
                    self.assertTrue(parser.assets)
                    for url in parser.assets:
                        parts = urlsplit(url)
                        if parts.netloc or parts.scheme:
                            continue
                        self.assertRegex(parse_qs(parts.query).get("v", [""])[0], r"^\d+$")
                        asset = client.get(url)
                        self.assertEqual(asset.status_code, 200, url)
                        self.assertEqual(asset.headers["Cache-Control"], "no-cache")

    def test_local_host_and_api_token(self):
        from fastapi.testclient import TestClient
        import game_manager as manager

        with TestClient(manager.app, base_url="http://127.0.0.1") as client:
            self.assertEqual(client.get("/healthz", headers={"Host": "example.invalid"}).status_code, 403)
            for headers in ({}, {"X-Token": "example"}):
                self.assertEqual(client.get("/api/__probe__", headers=headers).status_code, 403)
            response = client.get("/api/__probe__", headers={"X-Token": manager.TOKEN})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_remote_login_window_has_no_local_bridge(self):
        import webview

        host = MagicMock()
        account = itch_account.ItchAccount(host, MagicMock(), MagicMock())
        signature = inspect.signature(webview.create_window)
        with patch.object(webview, "create_window") as create:
            self.assertIs(account.get_window(), create.return_value)
            args, kwargs = create.call_args
            # 将位置参数和具名参数还原成同一签名，避免漏掉位置传入的桥接对象。
            bound = signature.bind(*args, **kwargs)
            self.assertIsNone(bound.arguments.get("js_api"))

    def test_cold_format_matches_reader_limits_and_layout(self):
        spec = json.loads((ROOT / "docs/cecold-format.json").read_text("utf8"))
        layout = {entry["part"]: entry for entry in spec["layout"]}
        self.assertEqual(layout["header"]["struct"], cecold.HEADER.format)
        self.assertEqual(layout["footer"]["struct"], cecold.FOOTER.format)
        self.assertEqual(bytes.fromhex(layout["header"]["magic_hex"]), cecold.MAGIC)
        self.assertEqual(layout["footer"]["magic"].encode("ascii"), cecold.END_MAGIC)
        self.assertEqual(layout["index"]["maximum_decoded_bytes"], cecold.MAX_INDEX)
        tools = runpy.run_path(str(ROOT / "packaging/fetch_cold_codecs.py"))["TOOLS"]
        for item, section, url_key in (("packPNG.exe", "png_tools", "windows_executable"),
                                       ("jxl.zip", "jpeg_xl_tools", "windows_archive")):
            self.assertEqual(tools[item], (spec[section][url_key], spec[section]["sha256"]))
        for key, value in {"block_bytes": cecold.MAX_BLOCK, "objects": cecold.MAX_FILES,
                           "chunks": cecold.MAX_FILES, "files_and_directories": cecold.MAX_FILES,
                           "png_pixels_exclusive_maximum": cecold.MAX_PNG_PIXELS,
                           "png_batch_pixels": cecold.PNG_BATCH_PIXELS, "png_batch_files": cecold.PNG_BATCH_FILES,
                           "png_parallel_pixel_budget": cecold.PNG_ACTIVE_PIXELS}.items():
            self.assertEqual(spec["limits"][key], value, key)

    def test_download_sources_cannot_contain_outputs_or_be_inside_them(self):
        for key in ("games_dir", "android_dir"):
            for output in ("in", "in/out", "."):
                with self.subTest(key=key, output=output), self.assertRaises(ValueError):
                    auto_extract.validate_layout({"download_dirs": ["in"], key: output})
        auto_extract.validate_layout({"download_dirs": ["in"], "games_dir": "pc", "android_dir": "mobile"})

    def test_webview_is_accessed_inside_ui_callback(self):
        from game_manager import Shell

        window = MagicMock()
        host = MagicMock(window=window)
        native = MagicMock()
        core = native.browser.webview.CoreWebView2
        core.Settings.IsNonClientRegionSupportEnabled = False
        type(window).native = PropertyMock(side_effect=AssertionError("在窗口线程外访问了 native"))

        def dispatch(callback):
            with patch.object(type(window), "native", new_callable=PropertyMock, return_value=native):
                callback()

        host.on_ui_thread.side_effect = dispatch
        Shell.on_loaded(host)
        host.on_ui_thread.assert_called_once()
        self.assertTrue(core.Settings.IsNonClientRegionSupportEnabled)
        self.assertFalse(core.Profile.IsPasswordAutosaveEnabled)
        self.assertFalse(core.Profile.IsGeneralAutofillEnabled)

    def test_drop_transmits_only_complete_paths(self):
        from game_manager import Shell

        host = MagicMock()
        path = r'Z:\示例\Summer'
        Shell.on_drop(host, {"dataTransfer": {"files": [{"name": "only-name"}, {"pywebviewFullPath": path}]}})
        host.window.evaluate_js.assert_called_once_with(f"window.importDropped({json.dumps([path])})")

    def test_game_archive_index_accepts_data_and_rejects_class_objects(self):
        import scraper

        for protocol in (2, pickle.HIGHEST_PROTOCOL):
            index = {b"example": [(10, 20)]}
            self.assertEqual(scraper._BasicTypesOnly(io.BytesIO(pickle.dumps(index, protocol))).load(), index)
            with self.assertRaises(pickle.UnpicklingError):
                scraper._BasicTypesOnly(io.BytesIO(pickle.dumps(Path, protocol))).load()

    def test_wishlist_and_cleared_records_stay_out_of_automatic_refresh(self):
        import library
        import wishlist

        base = ROOT / "tmp"
        if not base.exists():
            base.mkdir()
            self.addCleanup(base.rmdir)
        with tempfile.TemporaryDirectory(dir=base) as folder, patch.object(library, "DB_PATH", Path(folder) / "library.db"):
            library.init_db()
            wish, _ = wishlist.create({"source": "example", "id": "1", "title": "Summer"})
            with library.connect() as conn:
                ids = [conn.execute("INSERT INTO games(path,name,added_at,scrape_status) VALUES(?,?,?,?)",
                                    (state, "Summer", "today", state)).lastrowid for state in ("error", "cleared")]
            self.assertEqual(library.unmatched_games(), [ids[0]])
            self.assertNotIn(wish, library.unprocessed_games())
            with self.assertRaises(ValueError):
                library.delete_game_files(wish)
            self.assertTrue(library.get_game(wish)["is_wishlist"])
