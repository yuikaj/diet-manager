"""「饮食记录」引擎层 utils/day_merge.py + the storage rule it depends on.

What is pinned and why:
  * the day dict round-trips through daily_logs (day_from_log ∘ save == id),
    because every save path upserts the whole row and a key that does not
    survive the trip is silently dropped from every later total (§42g shape);
  * each merge op (keep / default / skip / replace / append) does only its
    own thing — an increment must not touch what it did not mention (§53);
  * save_daily_log(simple_ings=None) keeps the stored bucket and [] clears it,
    the one asymmetry that lets 今日规划 / 全日营养 save over a day without
    erasing what was logged at noon;
  * compute_fullday without the two new arguments is field-for-field what it
    was, and with them the per-person rule holds (no ÷2).

Hermetic: nutrition is stubbed at views.nutrition.engine, the DB is a temp
file (db.init_db.DB_PATH patched, real schema + migrations), stock writes go
to a fake set_quantity. Nothing touches data/diet.db.
"""
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import db.init_db as init_db  # noqa: E402
from db.daily_log import get_daily_log, save_daily_log  # noqa: E402
from utils import day_merge as dm  # noqa: E402
from utils.day_merge import (  # noqa: E402
    DAY_KEYS, UNKNOWN_PORTION_G, day_from_log, deduct_simple, describe_extras,
    empty_day, expand_leftovers, expand_simple, match_recent_recipe,
    match_recipe_name, merge_day, stored_extra_buckets, to_compute_kwargs,
)


# ── Fixtures ──────────────────────────────────────────────────

def _item(name, grams, estimated=False):
    return {"name": name, "grams": grams, "estimated": estimated}


def _ing(name, amount):
    return {"name": name, "amount": float(amount), "unit": "g", "intake_ratio": 1.0}


RECIPES_BY_NAME = {
    "清炒鸡毛菜": {"id": "r_jmc", "name": "清炒鸡毛菜"},
    "蟹粉豆腐":   {"id": "r_xf",  "name": "蟹粉豆腐"},
    "白切鸡":     {"id": "r_bqj", "name": "白切鸡"},
    "酱鸭":       {"id": "r_jy",  "name": "酱鸭"},
}
RECENT = [
    {"id": "r_bqj", "name": "白切鸡", "last_cooked": "2026-12-14 18:00:00"},
    {"id": "r_jy",  "name": "酱鸭",   "last_cooked": "2026-12-12 18:00:00"},
    {"id": "r_old", "name": "辣子鸡", "last_cooked": "2026-12-15 12:00:00"},
]
INVENTORY = {
    "leafy_veg": [
        {"id": "i_sc", "name": "生菜", "category": "leafy_veg", "item_type": "quantity",
         "quantity": 3.0, "in_stock": None, "portion_weight_g": 250.0},
        {"id": "i_hg", "name": "黄瓜", "category": "leafy_veg", "item_type": "quantity",
         "quantity": 1.0, "in_stock": None, "portion_weight_g": None},
    ],
    "other": [
        {"id": "i_egg", "name": "鸡蛋", "category": "other", "item_type": "boolean",
         "quantity": None, "in_stock": 1, "portion_weight_g": 60.0},
    ],
}


def _merge(day, delta, plan_rids=None):
    return merge_day(day, delta, recipes_by_name=RECIPES_BY_NAME,
                     recent_recipes=RECENT, plan_rids=plan_rids or [])


def _strip(day):
    return {k: v for k, v in day.items() if k != "notes"}


class _TempDB(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        p = patch.object(init_db, "DB_PATH", Path(self._tmp.name) / "t.db")
        p.start()
        self.addCleanup(p.stop)
        init_db.init_database()

    def _blob(self, date):
        return json.loads(get_daily_log(date)["dinner_placeholder"])


# ── empty_day / day_from_log ──────────────────────────────────

class TestDayDict(unittest.TestCase):
    def test_empty_day_has_exactly_the_documented_keys(self):
        self.assertEqual(tuple(empty_day().keys()), DAY_KEYS)
        d = empty_day()
        self.assertFalse(d["bfst_skip"]); self.assertFalse(d["lunch_skip"])
        self.assertEqual(d["staple_ings"], [])          # 主食不吃
        self.assertEqual((d["fruits"], d["fruit_g"]), ([], 65))

    def test_no_row_is_the_empty_day(self):
        self.assertEqual(day_from_log(None), empty_day())
        self.assertEqual(day_from_log({}), empty_day())

    def test_old_row_without_new_keys_reads_as_empty_buckets(self):
        log = {"breakfast": json.dumps({"mode": "skip", "custom": []}),
               "lunch": json.dumps({"mode": "custom", "custom": [_ing("面", 300)]}),
               "dinner_recipe_ids": json.dumps(["r1"]),
               "dinner_staple": json.dumps([_ing("米饭", 100)]),
               "dinner_placeholder": json.dumps({"fruits": ["苹果"], "fruit_g_each": 80,
                                                 "addon_ings": [], "solo_ings": []})}
        d = day_from_log(log)
        self.assertTrue(d["bfst_skip"])
        self.assertEqual(d["lunch_custom_ings"], [_ing("面", 300)])
        self.assertEqual(d["rids"], ["r1"])
        self.assertEqual((d["fruits"], d["fruit_g"]), (["苹果"], 80))
        self.assertEqual(d["snack_ings"], [])
        self.assertEqual(d["simple_ings"], [])
        self.assertEqual(d["leftovers"], [])

    def test_missing_meal_blob_reads_as_default(self):
        d = day_from_log({"dinner_placeholder": None})
        self.assertFalse(d["bfst_skip"]); self.assertEqual(d["bfst_custom_ings"], [])


class TestRoundTrip(_TempDB):
    def test_save_then_restore_is_identity(self):
        day = empty_day()
        day.update(bfst_skip=True, lunch_custom_ings=[_ing("面", 300)],
                   fruits=["橙子"], fruit_g=120, rids=["r1", "r2"],
                   addon_ings=[_ing("莴笋", 150)], solo_ings=[_ing("牛肉面", 500)],
                   snack_ings=[_ing("薯片", 50)], staple_ings=[_ing("米饭", 100)],
                   simple_ings=[{"name": "生菜", "portions": 1.0,
                                 "extras": [_item("生抽", 5)], "deducted": True}],
                   leftovers=[{"dish": "鸡", "share": 0.5, "recipe_id": "r_bqj",
                               "items": []}])
        save_daily_log("2026-12-15", {"kcal": 1}, day["rids"], day["fruits"], day["fruit_g"],
                       bfst_skip=day["bfst_skip"], bfst_custom_ings=day["bfst_custom_ings"],
                       lunch_skip=day["lunch_skip"], lunch_custom_ings=day["lunch_custom_ings"],
                       staple_ings=day["staple_ings"], addon_ings=day["addon_ings"],
                       solo_ings=day["solo_ings"], snack_ings=day["snack_ings"],
                       simple_ings=day["simple_ings"], leftovers=day["leftovers"])
        self.assertEqual(day_from_log(get_daily_log("2026-12-15")), day)

    def test_stored_extra_buckets_reads_the_row(self):
        self.assertEqual(stored_extra_buckets("2026-01-01"), ([], []))
        s = [{"name": "生菜", "portions": 2.0, "extras": [], "deducted": False}]
        save_daily_log("2026-01-01", {}, [], [], 65, simple_ings=s, leftovers=[])
        self.assertEqual(stored_extra_buckets("2026-01-01"), (s, []))


# ── save_daily_log: None keeps, [] clears ─────────────────────

class TestSavePreservesBuckets(_TempDB):
    S = [{"name": "生菜", "portions": 1.0, "extras": [], "deducted": True}]
    L = [{"dish": "鸡", "share": 0.5, "recipe_id": "r_bqj", "items": []}]

    def test_none_keeps_what_the_row_holds(self):
        save_daily_log("2026-12-15", {}, [], [], 65, simple_ings=self.S, leftovers=self.L)
        # the evening whole-row save, exactly as plan.py / fullday.py call it
        save_daily_log("2026-12-15", {"kcal": 1800}, ["r1"], ["苹果"], 65,
                       snack_ings=[_ing("薯片", 50)])
        blob = self._blob("2026-12-15")
        self.assertEqual(blob["simple_ings"], self.S)
        self.assertEqual(blob["leftovers"], self.L)
        self.assertEqual(blob["snack_ings"], [_ing("薯片", 50)])   # the rest still overwritten
        self.assertEqual(get_daily_log("2026-12-15")["total_kcal"], 1800)

    def test_empty_list_clears(self):
        save_daily_log("2026-12-15", {}, [], [], 65, simple_ings=self.S, leftovers=self.L)
        save_daily_log("2026-12-15", {}, [], [], 65, simple_ings=[], leftovers=None)
        blob = self._blob("2026-12-15")
        self.assertEqual(blob["simple_ings"], [])
        self.assertEqual(blob["leftovers"], self.L)                 # None → kept

    def test_fresh_row_with_none_stores_empty_lists(self):
        save_daily_log("2026-12-16", {}, [], [], 65)
        blob = self._blob("2026-12-16")
        self.assertEqual((blob["simple_ings"], blob["leftovers"]), ([], []))


# ── merge_day ops ─────────────────────────────────────────────

class TestMergeOps(unittest.TestCase):
    def setUp(self):
        self.day = empty_day()
        self.day.update(bfst_skip=True, lunch_custom_ings=[_ing("面", 300)],
                        fruits=["苹果"], rids=["r_xf"], solo_ings=[_ing("饺子", 200)],
                        snack_ings=[_ing("薯片", 50)], staple_ings=[_ing("米饭", 100)])

    def test_empty_delta_changes_nothing(self):
        self.assertEqual(_strip(_merge(self.day, {})), self.day)
        self.assertEqual(_strip(_merge(self.day, {"breakfast": {"op": "keep"},
                                                  "dinner": {"op": "keep"}})), self.day)

    def test_missing_or_unknown_op_is_keep(self):
        out = _merge(self.day, {"lunch": {"items": [_item("x", 1)]},
                                "dinner": {"op": "teleport"}})
        self.assertEqual(_strip(out), self.day)

    def test_does_not_mutate_input(self):
        before = json.dumps(self.day, sort_keys=True)
        _merge(self.day, {"dinner": {"op": "append", "solo": [_item("面", 100)]}})
        self.assertEqual(json.dumps(self.day, sort_keys=True), before)

    def test_default_returns_a_meal_to_usual(self):
        out = _merge(self.day, {"breakfast": {"op": "default"}, "lunch": {"op": "default"}})
        self.assertEqual((out["bfst_skip"], out["bfst_custom_ings"]), (False, []))
        self.assertEqual((out["lunch_skip"], out["lunch_custom_ings"]), (False, []))

    def test_skip_marks_meal_not_eaten_and_empties_staple(self):
        out = _merge(self.day, {"lunch": {"op": "skip"}, "staple": {"op": "skip"}})
        self.assertEqual((out["lunch_skip"], out["lunch_custom_ings"]), (True, []))
        self.assertEqual(out["staple_ings"], [])
        self.assertTrue(out["bfst_skip"])            # untouched

    def test_replace_meal_converts_items_to_ingredients(self):
        out = _merge(self.day, {"breakfast": {"op": "replace",
                                              "items": [_item("牛肉饼", 150, True), _item("", 9),
                                                        {"name": "空", "grams": None}]}})
        self.assertFalse(out["bfst_skip"])
        self.assertEqual(out["bfst_custom_ings"],
                         [{"name": "牛肉饼", "amount": 150.0, "unit": "g",
                           "intake_ratio": 1.0, "estimated": True}])

    def test_snack_replace_and_append(self):
        rep = _merge(self.day, {"snack": {"op": "replace", "items": [_item("奶茶", 500)]}})
        self.assertEqual([i["name"] for i in rep["snack_ings"]], ["奶茶"])
        app = _merge(self.day, {"snack": {"op": "append", "items": [_item("奶茶", 500)]}})
        self.assertEqual([i["name"] for i in app["snack_ings"]], ["薯片", "奶茶"])

    def test_fruits_replace_with_and_without_grams(self):
        out = _merge(self.day, {"fruits": {"op": "replace", "names": ["橙子", " 蓝莓 "], "g_each": None}})
        self.assertEqual((out["fruits"], out["fruit_g"]), (["橙子", "蓝莓"], 65))
        out = _merge(self.day, {"fruits": {"op": "replace", "names": ["橙子"], "g_each": 1000}})
        self.assertEqual(out["fruit_g"], 200)           # clamped to the widget's range (§53)

    def test_staple_replace(self):
        out = _merge(self.day, {"staple": {"op": "replace", "items": [_item("馒头", 120)]}})
        self.assertEqual(out["staple_ings"], [_ing("馒头", 120)])


class TestMergeModify(unittest.TestCase):
    """modify: usual list (or the current custom one) minus `remove` plus `add`."""

    def _names(self, out, key="bfst_custom_ings"):
        return [i["name"] for i in out[key]]

    def test_modify_from_usual_removes_and_adds(self):
        out = _merge(empty_day(), {"breakfast": {"op": "modify", "remove": ["鸡蛋"],
                                                 "add": [_item("盐水鸭", 100)]}})
        self.assertFalse(out["bfst_skip"])
        names = self._names(out)
        self.assertNotIn("鸡蛋", names)
        self.assertEqual(names[-3:], ["牛奶", "黑咖啡", "盐水鸭"])
        self.assertEqual(len(names), 13)                    # 13 − 1 + 1
        self.assertEqual(out["bfst_custom_ings"][-1],
                         {"name": "盐水鸭", "amount": 100.0, "unit": "g", "intake_ratio": 1.0})
        self.assertEqual(out["notes"], [])

    def test_coffee_takes_the_milk_with_it(self):
        out = _merge(empty_day(), {"breakfast": {"op": "modify", "remove": ["咖啡"]}})
        names = self._names(out)
        self.assertNotIn("黑咖啡", names)
        self.assertNotIn("牛奶", names)
        self.assertEqual(len(names), 11)

    def test_modify_edits_an_existing_custom_list(self):
        day = dict(empty_day(), bfst_custom_ings=[_ing("包子", 160), _ing("豆浆", 250)])
        out = _merge(day, {"breakfast": {"op": "modify", "remove": ["豆浆"],
                                         "add": [_item("鸡蛋", 55, True)]}})
        self.assertEqual(self._names(out), ["包子", "鸡蛋"])
        self.assertTrue(out["bfst_custom_ings"][1]["estimated"])

    def test_modify_after_skip_starts_from_usual_and_notes_it(self):
        day = dict(empty_day(), bfst_skip=True)
        out = _merge(day, {"breakfast": {"op": "modify", "remove": ["粥", "鸡蛋"]}})
        self.assertFalse(out["bfst_skip"])
        self.assertEqual(self._names(out), ["牛奶", "黑咖啡"])
        self.assertTrue(any("之前记为没吃" in n for n in out["notes"]))

    def test_same_name_add_replaces_the_usual_amount(self):
        out = _merge(empty_day(), {"breakfast": {"op": "modify", "add": [_item("鸡蛋", 110)]}})
        eggs = [i for i in out["bfst_custom_ings"] if i["name"] == "鸡蛋"]
        self.assertEqual([e["amount"] for e in eggs], [110.0])
        self.assertEqual(len(out["bfst_custom_ings"]), 13)

    def test_unmatched_remove_is_a_note_not_a_change(self):
        out = _merge(empty_day(), {"breakfast": {"op": "modify", "remove": ["火星菜"]}})
        self.assertEqual(_strip(out), empty_day())          # nothing resolved → untouched
        self.assertEqual(out["notes"], ["早餐里没有「火星菜」，没法去掉"])
        out = _merge(empty_day(), {"lunch": {"op": "modify", "remove": ["火星菜", "坚果"]}})
        self.assertEqual(self._names(out, "lunch_custom_ings"), ["牛奶", "可可粉"])
        self.assertEqual(out["notes"], ["午餐里没有「火星菜」，没法去掉"])

    def test_removing_everything_is_a_skip(self):
        out = _merge(empty_day(), {"lunch": {"op": "modify", "remove": ["可可", "坚果"]}})
        self.assertEqual((out["lunch_skip"], out["lunch_custom_ings"]), (True, []))
        self.assertTrue(any("全去掉了" in n for n in out["notes"]))

    def test_modify_does_not_touch_the_other_meal(self):
        day = dict(empty_day(), lunch_skip=True)
        out = _merge(day, {"breakfast": {"op": "modify", "remove": ["鸡蛋"]}})
        self.assertTrue(out["lunch_skip"])

    def test_modify_result_round_trips_through_the_row(self):
        """Stored as a plain custom list: day_from_log reads it back unchanged."""
        from utils.day_merge import day_from_log
        out = _merge(empty_day(), {"breakfast": {"op": "modify", "remove": ["鸡蛋"],
                                                 "add": [_item("盐水鸭", 100)]}})
        blob = json.dumps({"mode": "custom", "custom": out["bfst_custom_ings"]})
        back = day_from_log({"breakfast": blob})
        self.assertEqual(back["bfst_custom_ings"], out["bfst_custom_ings"])
        self.assertFalse(back["bfst_skip"])


class TestMergeDinner(unittest.TestCase):
    def test_replace_resolves_names_and_plan(self):
        day = empty_day(); day["rids"] = ["r_xf"]; day["solo_ings"] = [_ing("旧", 1)]
        out = _merge(day, {"dinner": {"op": "replace", "plan": True,
                                      "recipes": ["鸡毛菜", "白切鸡", "不存在的菜"],
                                      "solo": [_item("面", 200)]}},
                     plan_rids=["p1", "r_jmc"])
        self.assertEqual(out["rids"], ["p1", "r_jmc", "r_bqj"])   # plan first, no dupes
        self.assertEqual(out["solo_ings"], [_ing("面", 200)])
        self.assertEqual(out["addon_ings"], [])
        self.assertTrue(any("不存在的菜" in n for n in out["notes"]))

    def test_append_keeps_existing_and_adds(self):
        day = empty_day(); day["rids"] = ["r_xf"]; day["addon_ings"] = [_ing("莴笋", 100)]
        out = _merge(day, {"dinner": {"op": "append", "recipes": ["蟹粉豆腐", "酱鸭"],
                                      "addon": [_item("金针菇", 100)]}})
        self.assertEqual(out["rids"], ["r_xf", "r_jy"])
        self.assertEqual([i["name"] for i in out["addon_ings"]], ["莴笋", "金针菇"])

    def test_simple_entries_are_stored_raw_and_undeducted(self):
        out = _merge(empty_day(), {"dinner": {"op": "append", "simple": [
            {"name": "生菜", "portions": 1, "extras": [_item("蚝油", 10)]},
            {"name": "黄瓜"}]}})
        self.assertEqual(out["simple_ings"], [
            {"name": "生菜", "portions": 1.0, "extras": [_item("蚝油", 10)], "deducted": False},
            {"name": "黄瓜", "portions": 1.0, "extras": [], "deducted": False}])

    def test_same_name_simple_merges_portions_unless_already_deducted(self):
        day = empty_day()
        day["simple_ings"] = [{"name": "生菜", "portions": 1.0, "extras": [], "deducted": False}]
        out = _merge(day, {"dinner": {"op": "append", "simple": [{"name": "生菜", "portions": 0.5}]}})
        self.assertEqual([(s["name"], s["portions"]) for s in out["simple_ings"]], [("生菜", 1.5)])
        # a deducted row is closed: new portions must become a new (undeducted) row
        day["simple_ings"][0]["deducted"] = True
        out = _merge(day, {"dinner": {"op": "append", "simple": [{"name": "生菜", "portions": 0.5}]}})
        self.assertEqual([(s["portions"], s["deducted"]) for s in out["simple_ings"]],
                         [(1.0, True), (0.5, False)])

    def test_leftover_matches_most_recent_recipe(self):
        out = _merge(empty_day(), {"dinner": {"op": "append", "leftover": [
            {"dish": "鸡", "share": 0.5, "items": [_item("鸡肉", 150, True)]}]}})
        lo = out["leftovers"][0]
        self.assertEqual(lo["recipe_id"], "r_old")      # 辣子鸡 cooked after 白切鸡
        self.assertEqual((lo["dish"], lo["share"]), ("鸡", 0.5))
        self.assertEqual(lo["items"], [_item("鸡肉", 150, True)])
        self.assertEqual(out["notes"], ["剩菜「鸡」按「辣子鸡」算"])   # the match is shown (§67)

    def test_leftover_without_match_keeps_items_and_notes(self):
        out = _merge(empty_day(), {"dinner": {"op": "append", "leftover": [
            {"dish": "红烧肉", "share": 0.5, "items": [_item("五花肉", 100, True)]},
            {"dish": "汤", "share": 1}]}})
        self.assertEqual([l["recipe_id"] for l in out["leftovers"]], [None, None])
        self.assertEqual(len(out["notes"]), 2)
        self.assertIn("按 0 计", out["notes"][1])

    def test_replace_drops_old_simple_and_leftovers(self):
        day = empty_day()
        day["simple_ings"] = [{"name": "生菜", "portions": 1.0, "extras": [], "deducted": True}]
        day["leftovers"] = [{"dish": "鸡", "share": 0.5, "recipe_id": "r_bqj", "items": []}]
        out = _merge(day, {"dinner": {"op": "replace", "recipes": ["酱鸭"]}})
        self.assertEqual((out["rids"], out["simple_ings"], out["leftovers"]), (["r_jy"], [], []))


class TestAuditFixes(unittest.TestCase):
    """§67: what the blind audit found in the merge layer."""

    def test_recipe_name_prefers_main_ingredient_ending(self):
        from utils.day_merge import match_recipe_name_str
        book = {"清炒鸡毛菜": "r1", "白切鸡": "r2", "椰子鸡": "r3", "鸡蛋羹": "r4"}
        self.assertEqual(match_recipe_name_str("鸡", book), "白切鸡")        # ends with 鸡, shortest
        self.assertEqual(match_recipe_name_str("鸡毛菜", book), "清炒鸡毛菜")
        self.assertEqual(match_recipe_name_str("半只白切鸡", book), "白切鸡")   # name inside the words
        self.assertEqual(match_recipe_name(" 鸡 ", book), "r2")
        self.assertIsNone(match_recipe_name_str("鱼", book))

    def test_recent_recipe_prefers_name_inside_dish_then_ending(self):
        recent = [{"id": "a", "name": "清炒鸡毛菜", "last_cooked": "2026-12-16 18:00:00"},
                  {"id": "b", "name": "白切鸡",     "last_cooked": "2026-12-14 18:00:00"},
                  {"id": "c", "name": "椰子鸡",     "last_cooked": "2026-12-15 18:00:00"}]
        self.assertEqual(match_recent_recipe("鸡", recent)["id"], "c")        # ends with 鸡, newest
        self.assertEqual(match_recent_recipe("半只白切鸡", recent)["id"], "b")
        self.assertEqual(match_recent_recipe("鸡毛菜", recent)["id"], "a")
        self.assertIsNone(match_recent_recipe("鸭", recent))

    def test_resolved_dinner_names_are_noted(self):
        out = _merge(empty_day(), {"dinner": {"op": "append", "recipes": ["鸡毛菜", "白切鸡"]}})
        self.assertEqual(out["rids"], ["r_jmc", "r_bqj"])
        self.assertEqual(out["notes"], ["「鸡毛菜」记为菜谱「清炒鸡毛菜」"])

    def test_plan_without_plan_rids_keeps_dinner_and_notes(self):
        day = dict(empty_day(), rids=["r_xf"], solo_ings=[_ing("饺子", 200)])
        out = _merge(day, {"dinner": {"op": "replace", "plan": True}}, plan_rids=[])
        self.assertEqual(out["rids"], ["r_xf"])
        self.assertEqual(out["solo_ings"], [])                 # the replace still replaces the rest
        self.assertTrue(any("没有可按的规划" in n for n in out["notes"]))
        out = _merge(day, {"dinner": {"op": "replace", "plan": True}}, plan_rids=["r_bqj"])
        self.assertEqual(out["rids"], ["r_bqj"])
        self.assertEqual(out["notes"], [])

    def test_replace_over_deducted_simple_is_noted(self):
        day = dict(empty_day(), simple_ings=[{"name": "生菜", "portions": 1.0, "extras": [],
                                              "estimated": False, "deducted": True}])
        out = _merge(day, {"dinner": {"op": "replace", "solo": [_item("面", 300)]}})
        self.assertEqual(out["simple_ings"], [])
        self.assertTrue(any("生菜" in n and "不会退回" in n for n in out["notes"]))
        out = _merge(empty_day(), {"dinner": {"op": "replace", "solo": [_item("面", 300)]}})
        self.assertEqual(out["notes"], [])

    def test_deleted_recipe_falls_back_to_items(self):
        lo = [{"dish": "鸡", "share": 0.5, "recipe_id": "r_gone", "items": [_item("鸡肉", 150, True)]}]
        self.assertEqual([i["name"] for i in expand_leftovers(lo, lambda rid: [])], ["鸡肉"])
        self.assertEqual(expand_leftovers(lo, lambda rid: [_ing("鸡", 800)])[0]["amount"], 400.0)

    def test_fruit_g_zero_is_zero(self):
        from utils.day_merge import day_from_log
        self.assertEqual(day_from_log({"dinner_placeholder": json.dumps({"fruit_g_each": 0})})["fruit_g"], 0)
        self.assertEqual(day_from_log({"dinner_placeholder": json.dumps({})})["fruit_g"], 65)


class TestNameMatching(unittest.TestCase):
    def test_exact_then_contains_then_contained(self):
        self.assertEqual(match_recipe_name("白切鸡", RECIPES_BY_NAME), "r_bqj")
        self.assertEqual(match_recipe_name("鸡毛菜", RECIPES_BY_NAME), "r_jmc")
        self.assertEqual(match_recipe_name("今晚的蟹粉豆腐很好吃", RECIPES_BY_NAME), "r_xf")
        self.assertIsNone(match_recipe_name("红烧肉", RECIPES_BY_NAME))
        self.assertIsNone(match_recipe_name("", RECIPES_BY_NAME))

    def test_values_may_be_ids(self):
        self.assertEqual(match_recipe_name("a", {"a": "id_a"}), "id_a")

    def test_recent_recipe_prefers_latest_cooked(self):
        self.assertEqual(match_recent_recipe("鸡", RECENT)["id"], "r_old")
        self.assertEqual(match_recent_recipe("半只酱鸭", RECENT)["id"], "r_jy")
        self.assertIsNone(match_recent_recipe("鱼", RECENT))


# ── expansion ─────────────────────────────────────────────────

class TestExpandSimple(unittest.TestCase):
    def test_uses_inventory_portion_weight_times_portions(self):
        out = expand_simple([{"name": "生菜", "portions": 2, "extras": [_item("蚝油", 10)]}], INVENTORY)
        self.assertEqual(out, [_ing("生菜", 500), _ing("蚝油", 10)])
        self.assertNotIn("estimated", out[0])

    def test_row_without_weight_falls_back_to_category_default_and_flags(self):
        from db.inventory import default_portion_g
        out = expand_simple([{"name": "黄瓜", "portions": 1}], INVENTORY)
        self.assertEqual(out[0]["amount"], default_portion_g("leafy_veg"))
        self.assertTrue(out[0]["estimated"])

    def test_unknown_name_gets_fallback_grams_and_flag(self):
        out = expand_simple([{"name": "火星菜", "portions": 1.5}], INVENTORY)
        self.assertEqual(out[0]["amount"], UNKNOWN_PORTION_G * 1.5)
        self.assertTrue(out[0]["estimated"])

    def test_alias_folds_onto_inventory_row(self):
        with patch.object(dm, "canonical", lambda n: "生菜" if (n or "").strip() in ("生菜", "莴苣叶") else (n or "").strip()):
            out = expand_simple([{"name": "莴苣叶", "portions": 1}], INVENTORY)
        self.assertEqual(out[0]["amount"], 250.0)
        self.assertEqual(out[0]["name"], "莴苣叶")   # display keeps the spoken name (§55)

    def test_accepts_flat_list_inventory(self):
        flat = [r for rows in INVENTORY.values() for r in rows]
        self.assertEqual(expand_simple([{"name": "生菜", "portions": 1}], flat), [_ing("生菜", 250)])


class TestExpandLeftovers(unittest.TestCase):
    def test_recipe_for_two_times_share(self):
        fn = lambda rid: [_ing("鸡", 1000), {"name": "盐", "amount": 10.0, "unit": "g", "intake_ratio": 0.25}]
        out = expand_leftovers([{"dish": "鸡", "share": 0.5, "recipe_id": "r", "items": [_item("x", 1)]}], fn)
        self.assertEqual(out[0], _ing("鸡", 500))
        self.assertEqual(out[1]["amount"], 5.0)
        self.assertEqual(out[1]["intake_ratio"], 0.25)   # condiment ratio carried through
        self.assertEqual(len(out), 2)                     # items ignored once a recipe matched

    def test_without_recipe_uses_items(self):
        out = expand_leftovers([{"dish": "汤", "share": 1, "recipe_id": None,
                                 "items": [_item("冬瓜", 200, True)]}], lambda rid: [])
        self.assertEqual(out[0]["name"], "冬瓜"); self.assertEqual(out[0]["amount"], 200.0)

    def test_to_compute_kwargs_matches_compute_fullday_signature(self):
        from views.nutrition.engine import compute_fullday
        day = empty_day()
        day["simple_ings"] = [{"name": "生菜", "portions": 1, "extras": [], "deducted": False}]
        day["leftovers"] = [{"dish": "鸡", "share": 0.5, "recipe_id": "r", "items": []}]
        day["notes"] = ["x"]
        kw = to_compute_kwargs(day, inventory=INVENTORY, recipe_ings_for_two_fn=lambda r: [_ing("鸡", 800)])
        accepted = set(inspect.signature(compute_fullday).parameters)
        self.assertTrue(set(kw) <= accepted, set(kw) - accepted)
        self.assertNotIn("notes", kw)
        self.assertEqual(kw["simple_ings"], [_ing("生菜", 250)])
        self.assertEqual(kw["leftover_ings"], [_ing("鸡", 400)])

    def test_describe_extras(self):
        s = describe_extras([{"name": "生菜", "portions": 1, "deducted": True},
                             {"name": "黄瓜", "portions": 2, "deducted": False}],
                            [{"dish": "鸡", "share": 0.5}])
        self.assertEqual(s, "简单菜 生菜 1 份 · 简单菜 黄瓜 2 份（未扣库存） · 剩菜 鸡 ½")


# ── deduction ─────────────────────────────────────────────────

class TestDeductSimple(unittest.TestCase):
    def test_deducts_once_and_marks(self):
        calls = []
        fake = lambda iid, qty, *, reason, note: calls.append((iid, qty, reason, note))
        simple = [{"name": "生菜", "portions": 1.0, "extras": [], "deducted": False},
                  {"name": "黄瓜", "portions": 2.0, "extras": [], "deducted": True},
                  {"name": "鸡蛋", "portions": 1.0, "extras": [], "deducted": False},
                  {"name": "火星菜", "portions": 1.0, "extras": [], "deducted": False}]
        out, lines = deduct_simple(simple, INVENTORY, set_quantity_fn=fake)
        self.assertEqual(calls, [("i_sc", 2.0, "cook", "简单菜")])      # 黄瓜 skipped, 鸡蛋 boolean
        self.assertEqual([s["deducted"] for s in out], [True, True, True, False])
        self.assertEqual(simple[0]["deducted"], False)                   # input untouched
        self.assertTrue(any("火星菜" in l and "没扣" in l for l in lines))
        self.assertTrue(any("常备" in l for l in lines))
        # second pass: nothing left to deduct except the unmatched one
        calls.clear()
        out2, lines2 = deduct_simple(out, INVENTORY, set_quantity_fn=fake)
        self.assertEqual(calls, [])
        self.assertEqual(out2, out)
        self.assertEqual(len(lines2), 1)

    def test_floors_at_zero(self):
        calls = []
        fake = lambda iid, qty, *, reason, note: calls.append(qty)
        deduct_simple([{"name": "黄瓜", "portions": 5, "extras": [], "deducted": False}],
                      INVENTORY, set_quantity_fn=fake)
        self.assertEqual(calls, [0.0])


# ── engine ────────────────────────────────────────────────────

class _FakeN:
    def __init__(self, kcal=0.0, missing=None):
        self.kcal = kcal; self.missing = missing or []


def _fake_calc(ings):
    known = [i for i in ings if not str(i.get("name", "")).startswith("?")]
    missing = [i["name"] for i in ings if str(i.get("name", "")).startswith("?")]
    return _FakeN(sum(float(i.get("amount") or 0) for i in known), missing), None


class TestEngineBuckets(unittest.TestCase):
    def setUp(self):
        p = patch.multiple("views.nutrition.engine",
                           calc_nutrition_with_breakdown=_fake_calc, get_supplements=lambda: {})
        p.start(); self.addCleanup(p.stop)
        from views.nutrition.engine import compute_fullday
        self.compute = compute_fullday

    def _base(self, **kw):
        kw.setdefault("bfst_skip", True); kw.setdefault("lunch_skip", True)
        return self.compute(**kw)

    def test_omitting_both_new_args_changes_nothing(self):
        a = self._base(fruits=["苹果"], fruit_g=65, solo_ings=[_ing("面", 200)],
                       snack_ings=[_ing("薯片", 50)], staple_ings=[_ing("米饭", 100)])
        b = self._base(fruits=["苹果"], fruit_g=65, solo_ings=[_ing("面", 200)],
                       snack_ings=[_ing("薯片", 50)], staple_ings=[_ing("米饭", 100)],
                       simple_ings=None, leftover_ings=None)
        c = self._base(fruits=["苹果"], fruit_g=65, solo_ings=[_ing("面", 200)],
                       snack_ings=[_ing("薯片", 50)], staple_ings=[_ing("米饭", 100)],
                       simple_ings=[], leftover_ings=[])
        self.assertEqual(a, b); self.assertEqual(a, c)
        self.assertEqual(a["simple"]["kcal"], 0.0); self.assertEqual(a["leftover"]["kcal"], 0.0)
        self.assertEqual((a["simple_ings"], a["leftover_ings"]), ([], []))
        self.assertEqual(a["total"]["kcal"], 65 + 200 + 50 + 100)

    def test_new_buckets_are_per_person_and_land_in_total_only_once(self):
        r = self._base(simple_ings=[_ing("生菜", 250)], leftover_ings=[_ing("鸡", 400), _ing("?神秘", 10)])
        self.assertEqual(r["simple"]["kcal"], 250.0)        # not halved
        self.assertEqual(r["leftover"]["kcal"], 400.0)
        self.assertEqual(r["dinner"]["kcal"], 0.0)          # not dinner
        self.assertEqual(r["total"]["kcal"], 650.0)
        self.assertEqual(r["missing"], ["?神秘"])
        self.assertEqual(r["snapshot"], ["生菜", "鸡", "?神秘"])

    def test_pdf_dinner_figure_excludes_them(self):
        from views.nutrition.engine import get_pdf_nutrition_dict
        r = self._base(simple_ings=[_ing("生菜", 250)], leftover_ings=[_ing("鸡", 400)],
                       staple_ings=[_ing("米饭", 100)])
        pdf = get_pdf_nutrition_dict(r)
        self.assertEqual(pdf["dinner_kcal"], 100.0)
        self.assertEqual(pdf["total_kcal"], 750.0)


if __name__ == "__main__":
    unittest.main()
