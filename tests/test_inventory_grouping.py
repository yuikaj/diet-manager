"""库存页状态分组：正在编辑的行不跳组（views/inventory.py）。

Hermetic: st.session_state is swapped for a plain dict, nothing touches the DB.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.inventory_state import HIGH_STOCK_PORTIONS
from views import inventory as inv


def _item(iid, qty, perishable=False):
    return {"id": iid, "name": f"i{iid}", "quantity": qty, "is_perishable": perishable}


def _placement(items):
    """{item_id: group_key} as _group_by_status would render it."""
    return {it["id"]: key for key, _, _, group in inv._group_by_status(items) for it in group}


class StatusKey(unittest.TestCase):
    def test_four_states(self):
        self.assertEqual(inv._status_key(_item(1, 0)), "empty")
        self.assertEqual(inv._status_key(_item(1, 0, perishable=True)), "empty")
        self.assertEqual(inv._status_key(_item(1, 1, perishable=True)), "perish")
        self.assertEqual(inv._status_key(_item(1, HIGH_STOCK_PORTIONS)), "stocked")
        self.assertEqual(inv._status_key(_item(1, HIGH_STOCK_PORTIONS - 1)), "normal")

    def test_groups_in_display_order_without_empties(self):
        with patch.object(inv.st, "session_state", {}):
            out = inv._group_by_status([_item(1, 0), _item(2, 2)])
        self.assertEqual([k for k, _, _, _ in out], ["normal", "empty"])


class StickyGroup(unittest.TestCase):
    def setUp(self):
        self._patch = patch.object(inv.st, "session_state", {})
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_unpinned_row_follows_its_count(self):
        self.assertEqual(_placement([_item(7, 0)])[7], "empty")
        self.assertEqual(_placement([_item(7, 1)])[7], "normal")

    def test_pinned_row_stays_put_while_being_edited(self):
        # Fresh item in 已用完; user clicks ＋ three times in a row.
        inv._pin_row(7, "empty", now=100.0)
        self.assertEqual(_placement([_item(7, 1)])[7], "empty")
        inv._pin_row(7, "empty", now=101.0)
        self.assertEqual(_placement([_item(7, 2)])[7], "empty")
        inv._pin_row(7, "empty", now=102.0)
        self.assertEqual(_placement([_item(7, 3)])[7], "empty")

    def test_pin_keeps_original_group_not_latest(self):
        # Re-pinning while already pinned must not re-anchor to the current group.
        inv._pin_row(7, "empty", now=100.0)
        inv._pin_row(7, "normal", now=101.0)
        self.assertEqual(inv._pins()[7][0], "empty")

    def test_pin_lapses_after_ttl_and_row_settles(self):
        inv._pin_row(7, "empty", now=100.0)
        inv._expire_pins(now=100.0 + inv._PIN_TTL_S)       # exactly at TTL: still pinned
        self.assertEqual(_placement([_item(7, 3)])[7], "empty")
        inv._expire_pins(now=100.0 + inv._PIN_TTL_S + 1)   # past it: settles
        self.assertEqual(_placement([_item(7, 3)])[7], "normal")

    def test_each_click_refreshes_the_clock(self):
        inv._pin_row(7, "empty", now=100.0)
        inv._pin_row(7, "empty", now=125.0)
        inv._expire_pins(now=140.0)                        # 40s since first, 15s since last
        self.assertIn(7, inv._pins())

    def test_pins_are_per_item(self):
        inv._pin_row(7, "empty", now=100.0)
        placed = _placement([_item(7, 2), _item(8, 2)])
        self.assertEqual(placed[7], "empty")
        self.assertEqual(placed[8], "normal")


if __name__ == "__main__":
    unittest.main()
