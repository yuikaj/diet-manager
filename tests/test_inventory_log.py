"""inventory_log 流水：db.inventory.set_quantity() 写、get_inventory_log() 读，
migration 18 幂等（db/init_db.py）。

Runs on a throwaway SQLite file: db.init_db.DB_PATH is pointed at a temp dir
so get_connection() — which every db/ function calls afresh — opens that file.
init_database() seeds the stock inventory rows, which is enough to work with.
Nothing touches data/diet.db.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import db.init_db as init_db  # noqa: E402
from db.inventory import (  # noqa: E402
    LOG_REASONS, add_item, get_inventory_log, set_quantity, toggle_in_stock,
)


class _TempDB(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        p = patch.object(init_db, "DB_PATH", Path(self._tmp.name) / "t.db")
        p.start()
        self.addCleanup(p.stop)
        init_db.init_database()

    def _log(self, since="2000-01-01"):
        return get_inventory_log(since)

    def _qty(self, item_id):
        conn = init_db.get_connection()
        try:
            return conn.execute("SELECT quantity FROM inventory WHERE id=?",
                                (item_id,)).fetchone()[0]
        finally:
            conn.close()


class Migration18(unittest.TestCase):
    def test_table_created_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(init_db, "DB_PATH", Path(d) / "t.db"):
            init_db.init_database()
            init_db.migrate_database()          # second run must be a no-op
            init_db.migrate_database()
            conn = init_db.get_connection()
            try:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(inventory_log)")]
                n = conn.execute("SELECT COUNT(*) FROM inventory_log").fetchone()[0]
            finally:
                conn.close()
        self.assertEqual(cols, ["id", "item_id", "item_name", "delta", "qty_after",
                                "reason", "note", "created_at"])
        self.assertEqual(n, 0)                  # table creation only, no data written


class SetQuantityLogs(_TempDB):
    def test_restock_then_cook_then_waste(self):
        iid = add_item("测试菠菜", "leafy_veg", "quantity")
        set_quantity(iid, 3, reason="restock")
        set_quantity(iid, 1, reason="cook")
        set_quantity(iid, 0, reason="waste", note="  坏了 ")
        rows = self._log()
        self.assertEqual([(r["delta"], r["qty_after"], r["reason"]) for r in rows],
                         [(3.0, 3.0, "restock"), (-2.0, 1.0, "cook"), (-1.0, 0.0, "waste")])
        self.assertEqual([r["item_id"] for r in rows], [iid] * 3)
        self.assertEqual([r["item_name"] for r in rows], ["测试菠菜"] * 3)
        self.assertEqual([r["note"] for r in rows], [None, None, "坏了"])
        self.assertTrue(all(r["created_at"] for r in rows))
        self.assertEqual(self._qty(iid), 0.0)

    def test_default_reason_is_manual(self):
        iid = add_item("x", "other", "quantity")
        set_quantity(iid, 2)
        self.assertEqual(self._log()[0]["reason"], "manual")

    def test_no_change_is_not_logged(self):
        iid = add_item("x", "other", "quantity")
        set_quantity(iid, 2, reason="restock")
        set_quantity(iid, 2)
        set_quantity(iid, 2.0, reason="cook")
        self.assertEqual(len(self._log()), 1)

    def test_delta_is_against_the_stored_value(self):
        # The caller's idea of "current" is irrelevant: delta = new − what was on disk.
        iid = add_item("x", "other", "quantity")
        set_quantity(iid, 5, reason="restock")
        set_quantity(iid, 4, reason="cook")
        self.assertEqual(self._log()[-1]["delta"], -1.0)

    def test_negative_input_clamps_to_zero_and_logs_real_delta(self):
        iid = add_item("x", "other", "quantity")
        set_quantity(iid, 2, reason="restock")
        set_quantity(iid, -3, reason="cook")
        last = self._log()[-1]
        self.assertEqual((last["delta"], last["qty_after"]), (-2.0, 0.0))
        self.assertEqual(self._qty(iid), 0.0)

    def test_unknown_reason_raises_and_writes_nothing(self):
        iid = add_item("x", "other", "quantity")
        with self.assertRaises(ValueError):
            set_quantity(iid, 2, reason="thrown_out")
        self.assertEqual(self._log(), [])
        self.assertEqual(self._qty(iid), 0.0)
        self.assertEqual(set(LOG_REASONS), {"cook", "waste", "restock", "manual"})

    def test_unknown_item_writes_no_log_row(self):
        set_quantity("no-such-id", 2, reason="restock")
        self.assertEqual(self._log(), [])

    def test_toggle_in_stock_is_not_logged(self):
        iid = add_item("葱", "seasoning", "boolean")
        toggle_in_stock(iid, True)
        toggle_in_stock(iid, False)
        self.assertEqual(self._log(), [])

    def test_since_filters_by_created_at_prefix(self):
        iid = add_item("x", "other", "quantity")
        set_quantity(iid, 1, reason="restock")
        self.assertEqual(len(get_inventory_log("2000-01-01")), 1)
        self.assertEqual(len(get_inventory_log("2999-01-01")), 0)


if __name__ == "__main__":
    unittest.main()
