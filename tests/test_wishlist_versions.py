"""官网刷新、手动填写和本地记录共用的版本保存约定。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import library
import wishlist


class WishlistVersionTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "tmp"
        if not base.exists():
            base.mkdir()
            self.addCleanup(base.rmdir)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=base))
        self.enterContext(patch.object(library, "DB_PATH", Path(folder) / "library.db"))
        library.init_db()
        self.game, _ = wishlist.create({"source": "example", "id": "1", "title": "Summer"}, "1")
        wishlist.record_version(self.game, "2", "官网说明")

    def row(self, game_id=None):
        with library.connect() as conn:
            return dict(conn.execute("SELECT * FROM games WHERE id=?", (game_id or self.game,)).fetchone())

    def assert_previous(self):
        row = self.row()
        self.assertEqual((row["latest_version"], row["version_evidence"]), ("2", "官网说明"))

    def test_unmarked_version_keeps_evidence(self):
        wishlist.record_version(self.game, "")
        self.assert_previous()

    def test_failed_refresh_keeps_evidence(self):
        wishlist.record_version(self.game, None, status="error")
        self.assert_previous()

    def test_whitespace_with_unrelated_evidence(self):
        wishlist.record_version(self.game, "  ", "只写了检查日期")
        self.assert_previous()

    def test_empty_checks_update_time_and_status(self):
        for time, state in (("2030-01-01", "unknown"), ("2030-01-02", "error")):
            with patch.object(library, "now_str", return_value=time):
                wishlist.record_version(self.game, "", status=None if state == "unknown" else state)
            row = self.row()
            self.assertEqual((row["version_checked_at"], row["version_status"]), (time, state))

    def test_success_replaces_current_evidence_and_limits_length(self):
        wishlist.record_version(self.game, "3", "新" * 350)
        row = self.row()
        self.assertEqual((row["latest_version"], row["version_evidence"], row["version_status"]),
                         ("3", "新" * 300, "found"))

    def test_no_duplicate_history(self):
        for version in ("2", "", "3", "3"):
            wishlist.record_version(self.game, version, "新出处")
        entries = json.loads(self.row()["version_history"])
        self.assertEqual([(e["version"], e["evidence"]) for e in entries], [("2", "官网说明"), ("3", "新出处")])

    def test_manual_version_keeps_baseline(self):
        wishlist.record_version(self.game, "3", "手动填写", "manual")
        row = self.row()
        self.assertEqual((row["version_status"], row["wish_version"], row["latest_version"]), ("manual", "1", "3"))

    def test_unrelated_games_are_untouched(self):
        with library.connect() as conn:
            local = conn.execute("INSERT INTO games(path,name,added_at) VALUES('games/example','Summer','today')").lastrowid
        before = self.row(local)
        wishlist.record_version(local, "9", "官网")
        wishlist.record_version(local + 100, "9", "官网")
        self.assertEqual(self.row(local), before)
        with library.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM games").fetchone()[0], 2)
