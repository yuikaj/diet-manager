"""The `except Exception` audit (decisions §60): the narrowed branches.

Each wide catch that used to turn a real error into a default value now either
names the exception it handles, or lets the error propagate so the UI reports
it. These tests pin the *new* contracts, one per site class:

  * a corrupt stored value falls back AND is logged (settings / advisor)
  * a DB error is no longer hidden behind a default (settings / plan._cooked_today)
  * a failed per-row insert is named in the message, not skipped (shopping)
  * helpers that used to swallow now raise so the caller can report
    (semantic_search.delete_recipe, nutrition_advisor.get_nutrition_advice)

Hermetic: every DB call goes to a throw-away sqlite file; nothing touches
data/diet.db or the network.

    .venv/bin/python -m unittest tests.test_except_narrowing -v
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import utils.nutrition_advisor as advisor
import utils.semantic_search as sem
from views import plan, shopping
from views.nutrition import settings


class _TempDB:
    """A real sqlite file with a `user_settings` table; `connect()` mimics
    db.init_db.get_connection (Row factory), one connection per call."""

    def __init__(self, with_settings=True):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        if with_settings:
            c = sqlite3.connect(self.path)
            c.execute("CREATE TABLE user_settings (key TEXT PRIMARY KEY, value TEXT)")
            c.commit()
            c.close()

    def put(self, key, value):
        c = sqlite3.connect(self.path)
        c.execute("INSERT OR REPLACE INTO user_settings VALUES (?, ?)", (key, value))
        c.commit()
        c.close()

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def cleanup(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass


# ── views/nutrition/settings.py ───────────────────────────────

class SettingsFallbacks(unittest.TestCase):
    def setUp(self):
        self.db = _TempDB()
        self.addCleanup(self.db.cleanup)
        p = patch("views.nutrition.settings.get_connection", self.db.connect)
        p.start()
        self.addCleanup(p.stop)

    def test_macro_split_corrupt_value_defaults_and_logs(self):
        self.db.put("macro_pct_protein", "lots")
        with self.assertLogs("views.nutrition.settings", level="WARNING") as cm:
            self.assertEqual(settings.get_macro_split(), settings._MACRO_DEFAULTS)
        self.assertIn("macro_pct_", cm.output[0])

    def test_macro_split_valid_value_is_used(self):
        for k, v in (("protein", "30"), ("fat", "30"), ("carbs", "40")):
            self.db.put(f"macro_pct_{k}", v)
        self.assertEqual(settings.get_macro_split(),
                         {"protein": 30.0, "fat": 30.0, "carbs": 40.0})

    def test_supplements_corrupt_json_is_empty_and_logged(self):
        self.db.put(settings._SUPPLEMENTS_KEY, "{not json")
        with self.assertLogs("views.nutrition.settings", level="WARNING"):
            self.assertEqual(settings.get_supplements(), {})

    def test_kcal_target_corrupt_value_defaults_and_logs(self):
        self.db.put("target_kcal_per_day", "two thousand")
        with self.assertLogs("views.nutrition.settings", level="WARNING"):
            self.assertEqual(settings.get_kcal_target(), settings._DRI["kcal"])

    def test_db_error_is_no_longer_hidden(self):
        broken = _TempDB(with_settings=False)      # no user_settings table at all
        self.addCleanup(broken.cleanup)
        with patch("views.nutrition.settings.get_connection", broken.connect):
            with self.assertRaises(sqlite3.OperationalError):
                settings.get_macro_split()
            with self.assertRaises(sqlite3.OperationalError):
                settings.get_supplements()
            with self.assertRaises(sqlite3.OperationalError):
                settings.get_kcal_target()


# ── utils/nutrition_advisor.py ────────────────────────────────

class AdvisorContracts(unittest.TestCase):
    def setUp(self):
        self.db = _TempDB()
        self.addCleanup(self.db.cleanup)
        p = patch("utils.nutrition_advisor.get_connection", self.db.connect)
        p.start()
        self.addCleanup(p.stop)

    def test_corrupt_call_record_resets_and_logs(self):
        self.db.put(advisor._SETTING_KEY, "<<garbage>>")
        with self.assertLogs("utils.nutrition_advisor", level="WARNING"):
            self.assertEqual(advisor._load_call_record(), {"date": "", "count": 0})
        self.assertEqual(advisor.calls_remaining(), advisor._DAILY_LIMIT)

    def test_missing_table_propagates(self):
        broken = _TempDB(with_settings=False)
        self.addCleanup(broken.cleanup)
        with patch("utils.nutrition_advisor.get_connection", broken.connect):
            with self.assertRaises(sqlite3.OperationalError):
                advisor._load_call_record()

    def test_missing_api_key_raises_instead_of_fake_advice(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
        with patch.dict(os.environ, env, clear=True), \
             patch("utils.nutrition_advisor.calls_remaining", return_value=3):
            with self.assertRaises(RuntimeError):
                advisor.get_nutrition_advice({}, [], {})

    def test_rate_limited_still_returns_none(self):
        with patch("utils.nutrition_advisor.calls_remaining", return_value=0):
            self.assertIsNone(advisor.get_nutrition_advice({}, [], {}))


# ── views/plan.py::_cooked_today ──────────────────────────────

class CookedTodayGuard(unittest.TestCase):
    def test_db_error_propagates_instead_of_disarming_guard(self):
        broken = _TempDB(with_settings=False)    # no recipes table
        self.addCleanup(broken.cleanup)
        with patch("views.plan.get_connection", broken.connect):
            with self.assertRaises(sqlite3.OperationalError):
                plan._cooked_today()

    def test_reads_todays_rows(self):
        db = _TempDB(with_settings=False)
        self.addCleanup(db.cleanup)
        c = sqlite3.connect(db.path)
        c.execute("CREATE TABLE recipes (id TEXT, last_cooked TEXT)")
        c.execute("INSERT INTO recipes VALUES ('a', datetime('now','localtime'))")
        c.execute("INSERT INTO recipes VALUES ('b', '2000-01-01 12:00:00')")
        c.commit(); c.close()
        with patch("views.plan.get_connection", db.connect):
            self.assertEqual(plan._cooked_today(), ["a"])


# ── views/shopping.py::_commit_to_inventory ───────────────────

class ShoppingCommitNamesFailures(unittest.TestCase):
    def test_failed_insert_is_named_not_dropped(self):
        parsed = [
            {"name": "新菜A", "category": "leafy_veg", "item_type": "quantity"},
            {"name": "新菜B", "category": "leafy_veg", "item_type": "quantity"},
        ]

        def fake_add_item(name, *a, **kw):
            if name == "新菜B":
                raise sqlite3.IntegrityError("UNIQUE constraint failed")
            return "id-" + name

        with patch("utils.cache.get_all_inventory_cached", return_value={}), \
             patch("utils.cache.set_quantity") as set_q, \
             patch("utils.cache.toggle_in_stock"), \
             patch("utils.cache.add_item", side_effect=fake_add_item), \
             patch("views.inventory._ai_parse_inventory", return_value=parsed), \
             patch("views.inventory.default_portion_g", return_value=100.0), \
             self.assertLogs("views.shopping", level="ERROR"):
            ok, msg = shopping._commit_to_inventory([("新菜A", 2.0), ("新菜B", 1.0)])

        self.assertTrue(ok)                       # A was written; the list may clear
        self.assertIn("新建 1 项", msg)
        self.assertIn("⚠️", msg)
        self.assertIn("新菜B", msg)               # the skipped one is named
        set_q.assert_called_once_with("id-新菜A", 2.0, reason="restock")

    def test_inventory_read_failure_is_reported(self):
        with patch("utils.cache.get_all_inventory_cached",
                   side_effect=sqlite3.OperationalError("locked")), \
             self.assertLogs("views.shopping", level="ERROR"):
            ok, msg = shopping._commit_to_inventory([("x", 1.0)])
        self.assertFalse(ok)
        self.assertIn("读取库存失败", msg)


# ── utils/semantic_search.py ──────────────────────────────────

class SemanticSearchHelpers(unittest.TestCase):
    def test_delete_recipe_propagates(self):
        with patch("utils.semantic_search._get_collection",
                   side_effect=RuntimeError("chroma down")):
            with self.assertRaises(RuntimeError):
                sem.delete_recipe("rid-1")

    def test_indexed_count_logs_and_returns_zero(self):
        with patch("utils.semantic_search._get_collection",
                   side_effect=RuntimeError("chroma down")), \
             self.assertLogs("utils.semantic_search", level="ERROR"):
            self.assertEqual(sem.get_indexed_count(), 0)


if __name__ == "__main__":
    unittest.main()
