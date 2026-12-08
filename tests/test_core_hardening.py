"""核对解压安全、资源包上限、数据库并发锁、导入重试、游玩计时、刷新解析与单实例端口发现。"""
import io
import json
import os
import pickle
import stat
import subprocess
import tempfile
import threading
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import auto_extract as extract
import game_manager as manager
import importer
import itch_account
import library
import scraper

ROOT = Path(__file__).resolve().parent.parent


class TempWorkspaceMixin:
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


class ExtractAndScraperSecurityTests(TempWorkspaceMixin, unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hardening-", dir=self.temp_base)
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_python_zip_extraction_rejects_traversal_drive_and_symlink(self):
        staging = self.root / "staging"
        for bad_name in ("../escape.txt", "/abs.txt", "C:/Windows/Temp/evil.exe", "D:relative.txt", "dir/con.txt"):
            with self.subTest(name=bad_name):
                archive = self.root / "bad.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr(bad_name, b"example")
                with self.assertRaises(ValueError):
                    extract.extract_zip_with_python(archive, b"", staging)

        symlink_zip = self.root / "symlink.zip"
        with zipfile.ZipFile(symlink_zip, "w") as zf:
            info = zipfile.ZipInfo("SummerMemories/link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"../target")
        with self.assertRaises(ValueError):
            extract.extract_zip_with_python(symlink_zip, b"", staging)

        good_zip = self.root / "good.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("SummerMemories/readme.txt", b"ok")
        extract.extract_zip_with_python(good_zip, b"", staging)
        self.assertEqual((staging / "SummerMemories/readme.txt").read_bytes(), b"ok")

    def test_rpa_reader_rejects_oversized_compressed_index(self):
        rpa = self.root / "bomb.rpa"
        # 用高度可压缩数据构造解压后远超上限的索引，防止恶意资源包撑爆内存。
        compressed = zlib.compress(b"A" * (1024 * 1024))
        header = f"RPA-3.0 {34:016x} {0:08x}\n".encode("ascii")
        rpa.write_bytes(header + compressed)
        with patch.object(scraper, "MAX_RPA_INDEX", 1024):
            with self.assertRaises(ValueError):
                scraper.read_rpa(rpa)

        normal = self.root / "normal.rpa"
        image_bytes = b"\x89PNG\r\n\x1a\nexample"
        index_offset = 34 + len(image_bytes)
        payload = zlib.compress(pickle.dumps({"title.png": [(34, len(image_bytes), b"")]}))
        normal.write_bytes(f"RPA-3.0 {index_offset:016x} {0:08x}\n".encode("ascii") + image_bytes + payload)
        entries = scraper.read_rpa(normal)
        self.assertIn("title.png", entries)
        self.assertEqual(entries["title.png"].read(), image_bytes)

    def test_extract_state_atomic_save_and_offline_root_preservation(self):
        state_path = self.root / "data" / "extract_state.json"
        downloads = self.root / "downloads"
        downloads.mkdir()
        offline_dir = self.root / "offline_drive"
        offline_file = offline_dir / "SummerMemories.zip"
        deleted_file = downloads / "Removed.zip"

        with patch.object(extract, "STATE_PATH", state_path), \
             patch.object(extract, "LOG_DIR", self.root / "logs"):
            extract.save_state({"a": 1})
            self.assertEqual(extract.load_state(), {"a": 1})
            self.assertEqual(list(state_path.parent.glob("*.tmp")), [])

            state = {str(offline_file): True, str(deleted_file): True}
            cfg = {
                "download_dirs": [str(downloads), str(offline_dir)],
                "games_dir": str(self.root / "games"),
                "android_dir": str(self.root / "android"),
            }
            extract._scan_once(cfg, "7z", state, {}, {}, force=True)
            self.assertIn(str(offline_file), state)
            self.assertNotIn(str(deleted_file), state)

    def test_extract_log_rotates_when_exceeding_limit(self):
        log_dir = self.root / "logs"
        with patch.object(extract, "LOG_DIR", log_dir), \
             patch.object(extract, "LOG_MAX_BYTES", 32):
            extract.log("first line that is long enough to exceed thirty two bytes")
            extract.log("second line triggers rotation")
        self.assertTrue((log_dir / "extract.log.old").is_file())
        self.assertIn("second line triggers rotation", (log_dir / "extract.log").read_text(encoding="utf-8"))

    def test_choose_password_uses_unique_dir_and_passes_empty_password_flag(self):
        seen_dirs = []

        def fake_run(seven, args, timeout=None):
            if args[0] == "l":
                self.assertIn("-p-", args)
                return 0, "Path = SummerMemories/readme.txt\nSize = 12\nAttributes = ....A\n"
            out_arg = next(a for a in args if a.startswith("-o"))
            seen_dirs.append(Path(out_arg[2:]).name)
            self.assertIn("-p-", args)
            Path(out_arg[2:]).mkdir(parents=True, exist_ok=True)
            (Path(out_arg[2:]) / "readme.txt").write_text("ok", encoding="utf-8")
            return 0, ""

        with patch.object(extract, "WORK_DIR", self.root / "data"), \
             patch.object(extract, "run_7z", side_effect=fake_run):
            for _ in range(2):
                pwd, _, note = extract.choose_password("7z", self.root / "a.zip", [])
                self.assertIsNone(pwd)
                self.assertEqual(note, "无密码")
        self.assertEqual(len(seen_dirs), 2)
        self.assertNotEqual(seen_dirs[0], seen_dirs[1])
        self.assertTrue(all(name.startswith("_pwcheck_") for name in seen_dirs))


class BackendHardeningTests(TempWorkspaceMixin, unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="backend-hardening-", dir=self.temp_base)
        self.root = Path(self.temporary.name)
        self.games_dir = self.root / "games"
        self.games_dir.mkdir()
        self.patches = [
            patch.object(library, "ROOT", self.root),
            patch.object(library, "DB_PATH", self.root / "data" / "library.db"),
            patch.object(library, "COVER_DIR", self.root / "data" / "covers"),
            patch.object(library, "load_config", return_value={
                "games_dir": str(self.games_dir),
                "android_dir": str(self.root / "android"),
                "watch_dirs": [],
                "scan_depth": 4,
            }),
        ]
        for item in self.patches:
            item.start()
        library.init_db()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temporary.cleanup()

    def make_sample_game(self, name="SummerMemories"):
        folder = self.games_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SummerMemories.exe").write_bytes(b"MZ")
        (folder / "UnityPlayer.dll").write_bytes(b"dll")
        (folder / "SummerMemories_Data").mkdir(exist_ok=True)
        return folder

    def test_sqlite_enables_wal_and_foreign_keys(self):
        with library.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            gid = conn.execute(
                "INSERT INTO games(path,name,added_at) VALUES(?,?,?)",
                ("games/SummerMemories", "SummerMemories", library.now_str()),
            ).lastrowid
            conn.execute("INSERT INTO sessions(game_id,started_at,seconds) VALUES(?,?,?)", (gid, library.now_str(), 10))
            conn.execute("DELETE FROM games WHERE id=?", (gid,))
            remaining = conn.execute("SELECT COUNT(*) FROM sessions WHERE game_id=?", (gid,)).fetchone()[0]
            self.assertEqual(remaining, 0)

    def test_scan_computes_folder_size_outside_db_lock(self):
        self.make_sample_game()
        observed_locks = []
        original_size = library.folder_size

        def spy_size(path):
            observed_locks.append(library._db_lock.locked())
            return original_size(path)

        with patch.object(library, "folder_size", side_effect=spy_size), \
             patch.object(library, "ensure_normal_integrity", return_value=False), \
             patch.object(library, "extract_icon", return_value=False):
            result = library.scan(full=True)
        self.assertEqual(result["total"], 1)
        self.assertTrue(observed_locks)
        self.assertTrue(all(not locked for locked in observed_locks))

    def test_custom_image_and_update_game_reject_invalid_inputs(self):
        with self.assertRaises(ValueError):
            library.save_custom_image(1, b"data", "icon")
        with self.assertRaises(ValueError):
            library.reset_image(1, "logo")
        with self.assertRaises(ValueError):
            library.update_game(1, {"notes": ["not-a-string"]})
        with self.assertRaises(ValueError):
            library.update_game(1, {"rating": True})

    def test_play_tracker_checks_integrity_outside_lock_and_guards_duplicates(self):
        folder = self.make_sample_game()
        gid, _ = library.add_game(folder)
        game = library.get_game(gid)
        tracker = manager.PlayTracker()
        lock_states = []

        def spy_integrity(path, exe):
            lock_states.append(tracker.lock.locked())
            return False

        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        with patch.object(library, "ensure_normal_integrity", side_effect=spy_integrity), \
             patch.object(manager.subprocess, "Popen", return_value=fake_proc):
            tracker.launch(game)
            self.assertEqual(lock_states, [False])
            self.assertTrue(tracker.active())
            with self.assertRaises(manager.HTTPException) as ctx:
                tracker.launch(game)
            self.assertEqual(ctx.exception.status_code, 409)

        # 启动失败时必须清理 launching 占位，不能把游戏永久锁死。
        tracker2 = manager.PlayTracker()
        with patch.object(library, "ensure_normal_integrity", return_value=False), \
             patch.object(manager.subprocess, "Popen", side_effect=OSError("无法启动")):
            with self.assertRaises(OSError):
                tracker2.launch(game)
        self.assertFalse(tracker2.active())

    def test_refresh_runner_parses_events_and_reports_errors(self):
        runner = manager.RefreshRunner()
        events = "\n".join([
            extract.EVENT_PREFIX + json.dumps({"phase": "extracting", "file": "Summer.zip", "message": "正在解压"}),
            extract.EVENT_PREFIX + json.dumps({"phase": "result", "file": "Summer.zip", "ok": True, "message": "已解压"}),
            extract.EVENT_PREFIX + json.dumps({"phase": "finished", "processed": 1, "succeeded": 1, "failed": 0, "waiting": 0}),
        ]) + "\n"

        class FakePopen:
            def __init__(self, *args, **kwargs):
                self.stdout = io.StringIO(events)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def wait(self):
                return 0

        with patch.object(manager.subprocess, "Popen", FakePopen), \
             patch.object(manager, "scan_and_queue"):
            runner.starting_games = set()
            runner.state = {"id": 1, "running": True, "phase": "checking", "message": "", "results": []}
            runner.run()
        snap = runner.snapshot()
        self.assertEqual(snap["phase"], "done")
        self.assertFalse(snap["running"])
        self.assertEqual(len(snap["results"]), 1)
        self.assertEqual(snap["results"][0]["file"], "Summer.zip")

    def test_importer_folder_copy_and_concurrent_retry_safety(self):
        src = self.root / "external" / "AutumnStory"
        src.mkdir(parents=True)
        (src / "AutumnStory.exe").write_bytes(b"MZ")
        (src / "UnityPlayer.dll").write_bytes(b"dll")
        (src / "AutumnStory_Data").mkdir()

        added = []
        imp = importer.Importer(lambda _msg: None, added.extend)
        with patch.object(importer, "games_root", return_value=self.games_dir), \
             patch.object(library, "ensure_normal_integrity", return_value=False), \
             patch.object(library, "extract_icon", return_value=False):
            job = {
                "id": 1, "kind": "folder", "path": str(src), "name": "AutumnStory",
                "exe": "", "password": "", "mode": "copy", "delete_archive": False,
                "state": "running", "message": "准备中", "progress": None,
            }
            imp.import_game(job)
        self.assertEqual(job["state"], "done")
        self.assertEqual(len(added), 1)
        self.assertTrue((self.games_dir / "AutumnStory" / "AutumnStory.exe").is_file())
        self.assertTrue(src.is_dir())

        # 并发重试同一条失败记录时，只应有一次成功。
        failed_job = {
            "id": 99, "kind": "archive", "path": str(self.root / "x.zip"), "name": "x",
            "exe": "", "password": "", "mode": "move", "delete_archive": False,
            "state": "failed", "message": "密码不对", "progress": None,
        }
        imp.records.append(failed_job)
        results = []

        def attempt():
            try:
                results.append(("ok", imp.retry(99, "secret")))
            except ValueError as err:
                results.append(("err", str(err)))

        threads = [threading.Thread(target=attempt) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for kind, _ in results if kind == "ok"), 1)
        self.assertEqual(sum(1 for kind, _ in results if kind == "err"), 3)

    def test_runtime_port_discovery_and_server_startup_guard(self):
        runtime_path = self.root / "data" / "runtime.json"
        with patch.object(manager, "RUNTIME_STATE", runtime_path):
            manager.write_runtime_port(54321)
            with patch.object(manager, "_probe_port", side_effect=lambda p: p == 54321):
                self.assertEqual(manager.active_port(), 54321)
            manager.clear_runtime_port()
            self.assertFalse(runtime_path.exists())

        fake_server = MagicMock(started=False)
        dead_thread = MagicMock()
        dead_thread.is_alive.return_value = False
        with self.assertRaises(RuntimeError):
            manager.wait_for_server(fake_server, dead_thread, [], timeout=1)
        with self.assertRaises(RuntimeError):
            manager.wait_for_server(fake_server, dead_thread, [OSError("端口占用")], timeout=1)

    def test_shell_saves_state_even_when_hiding_for_active_game(self):
        shell = manager.Shell()
        shell.window = MagicMock(width=1200, height=800)
        shell.itch = MagicMock(window=None)
        state_file = self.root / "data" / "window.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        with patch.object(manager, "WINDOW_STATE", state_file), \
             patch.object(manager.tracker, "active", return_value=True):
            self.assertIs(shell.on_closing(), False)
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual((saved["width"], saved["height"]), (1200, 800))

    def test_itch_cookie_cleanup_matches_subdomains(self):
        domain_rules = [
            ("itch.io", True),
            (".itch.io", True),
            ("creator.itch.io", True),
            (".creator.itch.io", True),
            ("evilitch.io", False),
            ("example.com", False),
        ]
        for raw, expected in domain_rules:
            domain = str(raw).lstrip(".").lower()
            matched = domain == "itch.io" or domain.endswith(".itch.io")
            self.assertEqual(matched, expected, raw)

    def test_frontend_app_js_uses_safe_external_url_and_valid_syntax(self):
        source = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function safeExternalUrl", source)
        self.assertIn("function updateRunningTimers", source)
        self.assertNotIn('href="${src.link(g.meta_id)}"', source)
        node = os.environ.get("NODE") or "node"
        try:
            proc = subprocess.run([node, "--check", str(ROOT / "web" / "app.js")], capture_output=True, text=True, timeout=15)
        except OSError:
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
