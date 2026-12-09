"""今日规划的扣库存逻辑（views/plan.py）。

The confirm flow is the one place where the UI can say "✅ 已确认" while the
numbers underneath are wrong: deductions are keyed by *ingredient* (a set) while
confirmation is keyed by *dish*, so the same dinner must come out the same whether
two dishes are confirmed together or one after the other (CLAUDE.md 第 22 条).
Nothing here raises when it drifts — it just deducts the wrong amount of 毛豆, or
logs a day with the wrong fd — so these rules get pinned instead of trusted.

Hermetic: `get_ingredients` / `get_all_inventory` / `compute_fullday_silent` are
replaced on the `views.plan` module, and `db.daily_log`'s two functions are
replaced on *that* module (they are imported inside `_save_today_nutrition`, so the
attribute lookup happens at call time). Nothing touches data/diet.db, the nutrition
cache, or the network.

    .venv/bin/python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import db.daily_log as daily_log
from views import plan


# ── Fixtures ──────────────────────────────────────────────────

def _ing(name, condiment=False):
    return {"name": name, "amount": 100.0, "unit": "g", "is_condiment": condiment}


# recipe_id → ingredient rows, the shape get_ingredients() returns.
_RECIPES = {
    "r_edamame_pork": [_ing("毛豆"), _ing("猪肉末"), _ing("生抽", condiment=True)],
    "r_edamame_tofu": [_ing("毛豆"), _ing("豆腐"), _ing("葱"), _ing("盐", condiment=True)],
    "r_shrimp":       [_ing("有头虾"), _ing("姜", condiment=True)],
    "r_leftover":     [_ing("黄瓜")],
}


def _qty(iid, name, qty, cat="leafy_veg"):
    return {"id": iid, "name": name, "item_type": "quantity", "quantity": qty,
            "in_stock": 1, "category": cat}


def _bool(iid, name, in_stock=1, cat="other"):
    return {"id": iid, "name": name, "item_type": "boolean", "quantity": None,
            "in_stock": in_stock, "category": cat}


# get_all_inventory() shape: {category: [item, ...]}. 有头虾 is deliberately absent.
_INVENTORY = {
    "leafy_veg": [_qty(1, "毛豆", 3.0), _qty(4, "黄瓜", 0.5)],
    "protein":   [_qty(2, "猪肉末", 2.0, cat="protein"), _qty(3, "豆腐", 1.0, cat="protein")],
    "seasoning": [_bool(10, "生抽", cat="seasoning"), _bool(11, "盐", cat="seasoning")],
    "dry_goods": [],
    "other":     [_bool(12, "葱")],
}


def _fake_get_ingredients(rid):
    return list(_RECIPES[rid])


class _PlanCase(unittest.TestCase):
    def setUp(self):
        patcher = patch.multiple(
            plan,
            get_ingredients=_fake_get_ingredients,
            get_all_inventory=lambda: _INVENTORY,
        )
        patcher.start()
        self.addCleanup(patcher.stop)


# ── _main_ingredient_names ────────────────────────────────────

class MainIngredientNames(_PlanCase):
    def test_condiments_are_excluded(self):
        names = plan._main_ingredient_names(["r_edamame_pork"])
        self.assertEqual(names, {"毛豆", "猪肉末"})
        self.assertNotIn("生抽", names)

    def test_shared_ingredient_appears_once(self):
        names = plan._main_ingredient_names(["r_edamame_pork", "r_edamame_tofu"])
        self.assertIsInstance(names, set)
        self.assertEqual(names, {"毛豆", "猪肉末", "豆腐", "葱"})

    def test_empty_menu(self):
        self.assertEqual(plan._main_ingredient_names([]), set())


# ── _compute_deductions ───────────────────────────────────────

def _by_name(rows):
    return {r["name"]: r for r in rows}


class ComputeDeductions(_PlanCase):
    def test_shared_ingredient_is_one_row(self):
        deductions, _, _ = plan._compute_deductions(["r_edamame_pork", "r_edamame_tofu"])
        names = [r["name"] for r in deductions]
        self.assertEqual(names.count("毛豆"), 1, "毛豆 is in both dishes but must be deducted once")
        self.assertEqual(set(names), {"毛豆", "猪肉末", "豆腐"})

    def test_row_carries_item_id_and_current_qty(self):
        deductions, _, _ = plan._compute_deductions(["r_edamame_pork"])
        rows = _by_name(deductions)
        self.assertEqual(rows["毛豆"]["item_id"], 1)
        self.assertEqual(rows["毛豆"]["current_qty"], 3.0)
        self.assertEqual(rows["猪肉末"]["item_id"], 2)
        self.assertEqual(rows["猪肉末"]["current_qty"], 2.0)

    def test_nothing_covered_by_default(self):
        deductions, _, _ = plan._compute_deductions(["r_edamame_pork", "r_edamame_tofu"])
        self.assertFalse(any(r["covered"] for r in deductions))
        # The UI's default is min(1, current) when not covered: every row here
        # has ≥1 份 in stock, so each defaults to deducting exactly 1 份.
        for r in deductions:
            self.assertEqual(min(1.0, r["current_qty"]), 1.0)

    def test_covered_ingredients_are_flagged(self):
        # Batch 1 confirmed r_edamame_pork; now r_edamame_tofu is added. 毛豆 was
        # already deducted today, so it must come back flagged (UI defaults it to 0),
        # while 豆腐 — new today — must not.
        covered = plan._main_ingredient_names(["r_edamame_pork"])
        deductions, _, _ = plan._compute_deductions(["r_edamame_tofu"], covered)
        rows = _by_name(deductions)
        self.assertTrue(rows["毛豆"]["covered"])
        self.assertFalse(rows["豆腐"]["covered"])

    def test_two_batches_equal_one_batch(self):
        """The 第 22 条 invariant: confirming A then B deducts the same ingredients
        the same number of times as confirming A+B at once."""
        def default_deduct(row):
            return 0.0 if row["covered"] else min(1.0, row["current_qty"])

        together, _, _ = plan._compute_deductions(["r_edamame_pork", "r_edamame_tofu"])
        one_shot = {r["name"]: default_deduct(r) for r in together}

        first, _, _ = plan._compute_deductions(["r_edamame_pork"])
        covered = plan._main_ingredient_names(["r_edamame_pork"])
        second, _, _ = plan._compute_deductions(["r_edamame_tofu"], covered)
        in_batches: dict = {}
        for r in first + second:
            in_batches[r["name"]] = in_batches.get(r["name"], 0.0) + default_deduct(r)

        self.assertEqual(in_batches, one_shot)
        self.assertEqual(in_batches["毛豆"], 1.0)

    def test_boolean_items_go_to_used_booleans(self):
        deductions, used_booleans, unmatched = plan._compute_deductions(["r_edamame_tofu"])
        self.assertIn("葱", used_booleans)
        self.assertNotIn("葱", [r["name"] for r in deductions])
        self.assertNotIn("葱", unmatched)
        # 常备 items are matched by name regardless of which tab they live in.
        self.assertEqual(used_booleans, ["葱"])

    def test_condiments_never_reach_the_panel(self):
        deductions, used_booleans, unmatched = plan._compute_deductions(
            ["r_edamame_pork", "r_edamame_tofu", "r_shrimp"])
        everything = [r["name"] for r in deductions] + used_booleans + unmatched
        for cond in ("生抽", "盐", "姜"):
            self.assertNotIn(cond, everything)

    def test_main_not_in_inventory_is_unmatched(self):
        deductions, used_booleans, unmatched = plan._compute_deductions(["r_shrimp"])
        self.assertEqual(unmatched, ["有头虾"])
        self.assertEqual(deductions, [])
        self.assertEqual(used_booleans, [])

    def test_half_portion_left_reports_half(self):
        # The confirm panel defaults to min(1, current) rather than 1: a leftover
        # 0.5 份 must be reported as 0.5 so the default flow can actually use it up
        # instead of leaving it in stock forever (still counting as 有货).
        deductions, _, _ = plan._compute_deductions(["r_leftover"])
        rows = _by_name(deductions)
        self.assertEqual(rows["黄瓜"]["current_qty"], 0.5)
        self.assertEqual(min(1.0, rows["黄瓜"]["current_qty"]), 0.5)

    def test_null_quantity_on_quantity_row_reads_as_zero(self):
        inv = {"leafy_veg": [{"id": 9, "name": "黄瓜", "item_type": "quantity",
                              "quantity": None, "in_stock": 1}]}
        with patch.object(plan, "get_all_inventory", lambda: inv):
            deductions, _, _ = plan._compute_deductions(["r_leftover"])
        self.assertEqual(deductions[0]["current_qty"], 0.0)
        self.assertIsInstance(deductions[0]["current_qty"], float)

    def test_empty_pending_is_empty_everywhere(self):
        self.assertEqual(plan._compute_deductions([]), ([], [], []))


# ── _ph_signature ─────────────────────────────────────────────

class PlaceholderSignature(unittest.TestCase):
    def test_key_order_does_not_matter(self):
        a = [{"name": "黄瓜", "amount": 100.0, "unit": "g"}]
        b = [{"unit": "g", "amount": 100.0, "name": "黄瓜"}]
        self.assertEqual(plan._ph_signature(a), plan._ph_signature(b))

    def test_content_change_changes_signature(self):
        base = [{"name": "黄瓜", "amount": 100.0, "unit": "g"}]
        self.assertNotEqual(plan._ph_signature(base),
                            plan._ph_signature([{"name": "黄瓜", "amount": 150.0, "unit": "g"}]))
        self.assertNotEqual(plan._ph_signature(base),
                            plan._ph_signature([{"name": "青瓜", "amount": 100.0, "unit": "g"}]))
        self.assertNotEqual(plan._ph_signature(base), plan._ph_signature(base + base))

    def test_item_order_matters(self):
        # Placeholder rows are a list the user typed in order; reordering is a
        # different set as far as "already logged" goes, and the signature must
        # not collapse it (json.dumps keeps list order).
        a = [{"name": "黄瓜", "amount": 100.0}, {"name": "番茄", "amount": 50.0}]
        self.assertNotEqual(plan._ph_signature(a), plan._ph_signature(list(reversed(a))))

    def test_empty_list_is_stable_and_a_string(self):
        self.assertIsInstance(plan._ph_signature([]), str)
        self.assertEqual(plan._ph_signature([]), plan._ph_signature([]))

    def test_chinese_survives_unescaped(self):
        # ensure_ascii=False — otherwise the signature is unreadable in session state
        # dumps and any debug output.
        self.assertIn("黄瓜", plan._ph_signature([{"name": "黄瓜"}]))


# ── _save_today_nutrition ─────────────────────────────────────

def _fd(**over):
    fd = {
        "total": {"kcal": 1234.0},
        "fruits": ["苹果"],
        "fruit_g": 80,
        "bfst_skip": False,
        "bfst_custom_ings": [],
        "lunch_skip": True,
        "lunch_custom_ings": [],
        "staple_ings": [{"name": "白米饭", "amount": 100.0, "unit": "g"}],
        "addon_ings": [],
        "solo_ings": [],
        "snapshot": ["毛豆", "猪肉末"],
        "missing": [],
    }
    fd.update(over)
    return fd


class SaveTodayNutrition(unittest.TestCase):
    def setUp(self):
        self.save = MagicMock(name="save_daily_log")
        self.get = MagicMock(name="get_daily_log", return_value=None)
        p = patch.multiple(daily_log, save_daily_log=self.save, get_daily_log=self.get)
        p.start()
        self.addCleanup(p.stop)
        # If the caller passes fd, the live session state must never be consulted:
        # compute_fullday_silent reads plan_rids / fd_* widgets, and the PDF path
        # has already computed exactly the fd it printed.
        self.silent = MagicMock(name="compute_fullday_silent",
                                side_effect=AssertionError("compute_fullday_silent must not be called"))
        q = patch.object(plan, "compute_fullday_silent", self.silent)
        q.start()
        self.addCleanup(q.stop)

    def test_first_record_of_the_day(self):
        msg = plan._save_today_nutrition(["r_edamame_pork"], _fd())
        self.assertIn("营养已记录", msg)
        self.assertNotIn("覆盖", msg)
        self.assertNotIn("⚠️", msg)
        self.save.assert_called_once()

    def test_existing_record_reports_overwrite(self):
        self.get.return_value = {"date": "today", "kcal": 1.0}
        msg = plan._save_today_nutrition(["r_edamame_pork"], _fd())
        self.assertIn("覆盖今日原有记录", msg)
        self.assertNotIn(" · 营养已记录", msg)
        self.save.assert_called_once()

    def test_missing_ingredients_are_named(self):
        msg = plan._save_today_nutrition(["r_shrimp"], _fd(missing=["牛肉面", "有头虾"]))
        self.assertIn("按 0 计入的未知食材", msg)
        self.assertIn("牛肉面", msg)
        self.assertIn("有头虾", msg)
        # Still saved — the warning rides along, it does not block the log.
        self.save.assert_called_once()

    def test_no_missing_means_no_warning(self):
        msg = plan._save_today_nutrition(["r_shrimp"], _fd(missing=[]))
        self.assertNotIn("未知食材", msg)

    def test_save_failure_is_reported_not_raised(self):
        self.save.side_effect = RuntimeError("disk is full")
        try:
            msg = plan._save_today_nutrition(["r_edamame_pork"], _fd())
        except Exception as e:  # pragma: no cover — the assertion below is the point
            self.fail(f"_save_today_nutrition raised {e!r}; it must never block 扣减/打印")
        self.assertIn("营养记录失败", msg)
        self.assertIn("disk is full", msg)

    def test_lookup_failure_is_reported_not_raised(self):
        self.get.side_effect = RuntimeError("locked")
        msg = plan._save_today_nutrition(["r_edamame_pork"], _fd())
        self.assertIn("营养记录失败", msg)
        self.save.assert_not_called()

    def test_passed_fd_is_used_verbatim(self):
        fd = _fd(total={"kcal": 999.0}, fruits=["蓝莓", "香蕉"], fruit_g=120,
                 staple_ings=[{"name": "白米饭", "amount": 150.0, "unit": "g"}],
                 addon_ings=[{"name": "莴笋", "amount": 200.0, "unit": "g"}],
                 solo_ings=[{"name": "牛肉面", "amount": 500.0, "unit": "g"}],
                 snapshot=["a", "b"], bfst_skip=True, lunch_skip=False,
                 bfst_custom_ings=[{"name": "鸡蛋", "amount": 60.0, "unit": "g"}])
        rids = ["r_edamame_pork", "r_shrimp"]
        plan._save_today_nutrition(rids, fd)

        self.silent.assert_not_called()
        args, kw = self.save.call_args
        today, total, saved_rids, fruits, fruit_g = args
        self.assertRegex(today, r"^\d{4}-\d{2}-\d{2}$")
        self.assertIs(total, fd["total"])
        self.assertEqual(saved_rids, rids)
        self.assertEqual(fruits, ["蓝莓", "香蕉"])
        self.assertEqual(fruit_g, 120)
        self.assertEqual(kw["staple_ings"], fd["staple_ings"])
        self.assertEqual(kw["addon_ings"], fd["addon_ings"])
        self.assertEqual(kw["solo_ings"], fd["solo_ings"])
        self.assertEqual(kw["ingredients_snapshot"], ["a", "b"])
        self.assertTrue(kw["bfst_skip"])
        self.assertFalse(kw["lunch_skip"])
        self.assertEqual(kw["bfst_custom_ings"], fd["bfst_custom_ings"])
        self.assertEqual(kw["lunch_custom_ings"], [])

    def test_fruit_g_falls_back_to_65_when_absent(self):
        fd = _fd()
        del fd["fruit_g"]
        plan._save_today_nutrition(["r_shrimp"], fd)
        self.assertEqual(self.save.call_args.args[4], 65)

    def test_without_fd_the_live_state_is_computed(self):
        self.silent.side_effect = None
        self.silent.return_value = _fd(total={"kcal": 42.0})
        msg = plan._save_today_nutrition(["r_shrimp"])
        self.silent.assert_called_once_with()
        self.assertIs(self.save.call_args.args[1], self.silent.return_value["total"])
        self.assertIn("营养已记录", msg)


if __name__ == "__main__":
    unittest.main()
