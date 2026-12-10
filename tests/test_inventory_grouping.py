"""库存页状态分组：正在编辑的行不跳组（views/inventory.py）；食材别名归一（utils/inventory_state.py）。

Hermetic: st.session_state is swapped for a plain dict, the alias table is swapped
for a fixed dict (so data/ingredient_aliases.json's contents never decide a test),
and nothing touches the DB.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import inventory_state
from utils.inventory_state import (
    HIGH_STOCK_PORTIONS, available_names, canonical, same_ingredient,
)
from views import inventory as inv
from views import plan, wishlist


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


# ── Ingredient aliases ────────────────────────────────────────
#
# Recipes and inventory are matched by name; 「猪五花」 vs 「五花肉」 used to read as
# 缺料 at every compare point. The fold lives in inventory_state.canonical() only.

_TABLE = {"猪五花": "五花肉", "西兰花": "西蓝花", "小葱": "葱", "香葱": "葱", "egg": "鸡蛋"}


def _qty(iid, name, qty, cat="protein"):
    # Quantity rows carry no in_stock flag; availability is quantity > 0 alone.
    return {"id": iid, "name": name, "item_type": "quantity", "quantity": qty,
            "in_stock": None, "category": cat}


def _bool(iid, name, in_stock=1, cat="other"):
    return {"id": iid, "name": name, "item_type": "boolean", "quantity": None,
            "in_stock": in_stock, "category": cat}


class _AliasCase(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(inventory_state, "_ALIASES", dict(_TABLE))
        patcher.start()
        self.addCleanup(patcher.stop)


class Canonical(_AliasCase):
    def test_alias_folds_to_canonical(self):
        self.assertEqual(canonical("猪五花"), "五花肉")
        self.assertEqual(canonical("西兰花"), "西蓝花")

    def test_canonical_is_fixed_point(self):
        self.assertEqual(canonical("五花肉"), "五花肉")
        self.assertEqual(canonical("葱"), "葱")

    def test_unknown_name_returned_as_is(self):
        self.assertEqual(canonical("牛奶"), "牛奶")

    def test_whitespace_is_trimmed_before_lookup(self):
        self.assertEqual(canonical(" 猪五花 "), "五花肉")
        self.assertEqual(canonical("\u3000牛奶 "), "牛奶")
        self.assertEqual(canonical(""), "")
        self.assertEqual(canonical(None), "")

    def test_ascii_alias_is_case_insensitive(self):
        self.assertEqual(canonical("Egg"), "鸡蛋")

    def test_same_ingredient(self):
        self.assertTrue(same_ingredient("猪五花", "五花肉"))
        self.assertTrue(same_ingredient("小葱", "香葱"))
        self.assertFalse(same_ingredient("五花肉", "猪梅肉"))


class AliasTableLoading(unittest.TestCase):
    def test_missing_file_is_empty_table(self):
        self.assertEqual(inventory_state._load_alias_map(Path("/nonexistent/aliases.json")), {})

    def test_file_shape_is_canonical_to_alias_list(self):
        import json, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"五花肉": [" 猪五花 ", "五花肉"], "葱": ["小葱"], "坏": "不是列表"}, f, ensure_ascii=False)
        table = inventory_state._load_alias_map(Path(f.name))
        self.assertEqual(table["猪五花"], "五花肉")
        self.assertEqual(table["小葱"], "葱")
        self.assertNotIn("五花肉", table, "a 规范名 never appears as an alias key")
        self.assertNotIn("坏", table)

    def test_shipped_table_has_no_chains(self):
        # The real data file: every 规范名 must be a fixed point of canonical(),
        # otherwise alias → 规范名 → something else would depend on lookup order.
        table = inventory_state._load_alias_map()
        self.assertTrue(table, "data/ingredient_aliases.json should load non-empty")
        for alias, canon in table.items():
            self.assertNotIn(canon, table, f"{canon} is both a 规范名 and an alias")


class AvailableNamesCarriesBothSpellings(_AliasCase):
    def test_in_stock_row_adds_own_name_and_canonical(self):
        inv_dict = {
            "protein":   [_qty(1, "猪五花", 2.0)],
            "other":     [_bool(2, "香葱")],
            "leafy_veg": [_qty(3, "西蓝花", 0.0, cat="leafy_veg")],
        }
        self.assertEqual(available_names(inv_dict), {"猪五花", "五花肉", "香葱", "葱"})

    def test_out_of_stock_alias_row_adds_nothing(self):
        inv_dict = {"other": [_bool(2, "香葱", in_stock=0)]}
        self.assertEqual(available_names(inv_dict), set())


class PlanCanMakeThroughAliases(_AliasCase):
    _INV = {
        "protein":   [_qty(1, "猪五花", 2.0)],
        "leafy_veg": [_qty(3, "西蓝花", 1.0, cat="leafy_veg")],
        "other":     [_bool(2, "香葱")],
    }

    def test_recipe_spelling_differs_from_inventory(self):
        available = plan._build_avail_set(self._INV)
        main_ings = {"r": ["五花肉", "西兰花", "小葱"]}
        self.assertTrue(plan._can_make("r", main_ings, available))

    def test_still_missing_when_the_row_is_empty(self):
        inv_dict = {**self._INV, "leafy_veg": [_qty(3, "西蓝花", 0.0, cat="leafy_veg")]}
        available = plan._build_avail_set(inv_dict)
        self.assertFalse(plan._can_make("r", {"r": ["五花肉", "西兰花"]}, available))

    def test_unknown_name_is_still_exact_match(self):
        available = plan._build_avail_set(self._INV)
        self.assertFalse(plan._can_make("r", {"r": ["五花肉", "牛奶"]}, available))


class PlanDeductionThroughAliases(_AliasCase):
    _RECIPES = {
        "r_belly":  [{"name": "五花肉", "amount": 200.0, "unit": "g", "is_condiment": False}],
        "r_belly2": [{"name": "猪五花", "amount": 100.0, "unit": "g", "is_condiment": False},
                     {"name": "小葱", "amount": 5.0, "unit": "g", "is_condiment": False}],
    }
    _INV = {
        "protein": [_qty(1, "猪五花", 2.0)],
        "other":   [_bool(2, "香葱")],
        "leafy_veg": [], "seasoning": [], "dry_goods": [],
    }

    def setUp(self):
        super().setUp()
        patcher = patch.multiple(
            plan,
            get_ingredients=lambda rid: list(self._RECIPES[rid]),
            get_all_inventory=lambda: self._INV,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_alias_deducts_from_the_inventory_row(self):
        deductions, used_booleans, unmatched = plan._compute_deductions(["r_belly"])
        self.assertEqual(unmatched, [])
        self.assertEqual([(r["name"], r["item_id"]) for r in deductions], [("五花肉", 1)])

    def test_two_spellings_in_one_dinner_deduct_once(self):
        deductions, used_booleans, unmatched = plan._compute_deductions(["r_belly", "r_belly2"])
        self.assertEqual([r["item_id"] for r in deductions], [1])
        self.assertEqual(used_booleans, ["小葱"])
        self.assertEqual(unmatched, [])

    def test_covered_is_judged_through_aliases(self):
        covered = plan._main_ingredient_names(["r_belly"])          # {"五花肉"}
        deductions, _, _ = plan._compute_deductions(["r_belly2"], covered)
        self.assertTrue(deductions[0]["covered"])


class WishlistMissingThroughAliases(_AliasCase):
    _ALL_INGS = {"r": [
        {"name": "西兰花", "is_condiment": 0},
        {"name": "猪五花", "is_condiment": 0},
        {"name": "牛奶",   "is_condiment": 0},
        {"name": "盐",     "is_condiment": 1},
    ]}

    def test_only_truly_missing_is_listed_in_recipe_spelling(self):
        avail = available_names({
            "protein":   [_qty(1, "五花肉", 1.0)],
            "leafy_veg": [_qty(3, "西蓝花", 1.0, cat="leafy_veg")],
        })
        self.assertEqual(wishlist._missing_ingredients("r", self._ALL_INGS, avail), ["牛奶"])

    def test_empty_row_is_missing_under_its_recipe_name(self):
        avail = available_names({"protein": [_qty(1, "五花肉", 1.0)]})
        self.assertEqual(wishlist._missing_ingredients("r", self._ALL_INGS, avail), ["西兰花", "牛奶"])


if __name__ == "__main__":
    unittest.main()
