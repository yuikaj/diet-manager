"""Regression tests for the arithmetic rules that keep drifting.

Every bug found in three review passes had the same shape: no exception, just a
wrong number, discovered months later by reading code. And the same root cause
kept recurring — one rule copied to several call sites, then quietly diverging.
It has happened four times now:

  * gram conversion            3 implementations  → recipe_ings_for_two()
  * inventory availability     3 implementations  → is_available()
  * 调料摄入比例               3 generations      → recipes.condiment_ratio
  * wok occupancy              2 disagreeing halves → wok_minutes()

Each was fixed by collapsing it into one function. Those functions are what this
file pins down, so the next divergence fails here instead of waiting for someone
to read it.

Deliberately hermetic: nutrition lookups are stubbed, so nothing touches
data/diet.db, the nutrition cache, or the USDA/Gemini APIs. A test that writes to
the production cache would be the exact class of silent corruption being guarded
against.

    .venv/bin/python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.inventory_state import HIGH_STOCK_PORTIONS, available_names, is_available
from utils.nutrition_lookup import to_grams
from utils.recommender import _recipe_flags, _validate, wok_minutes
from views.nutrition import (
    _parse_placeholder, _unparsed_lines, compute_fullday, recipe_ings_for_two,
)


# ── Stubs ─────────────────────────────────────────────────────

class _FakeNutrition:
    """Stands in for MealNutrition. kcal = total grams, so a caller's ÷2 (or
    absence of one) shows up directly in the number."""

    def __init__(self, kcal=0.0, missing=None):
        self.kcal = kcal
        self.missing = missing or []


def _fake_calc(ings):
    """Price every ingredient at 1 kcal/g, except names starting with '?',
    which are reported as unpriceable the way an unknown food really is."""
    known = [i for i in ings if not str(i.get("name", "")).startswith("?")]
    missing = [i["name"] for i in ings if str(i.get("name", "")).startswith("?")]
    total = sum(float(i.get("amount") or 0) for i in known)
    return _FakeNutrition(total, missing), None


def _g(name, amount, unit="g"):
    return {"name": name, "amount": amount, "unit": unit, "intake_ratio": 1.0}


class _FullDayCase(unittest.TestCase):
    """Runs compute_fullday with meals skipped and nutrition stubbed, so each
    test sees only the term it is about."""

    def setUp(self):
        patcher = patch.multiple(
            "views.nutrition.engine",
            calc_nutrition_with_breakdown=_fake_calc,
            get_supplements=lambda: {},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def day(self, **kw):
        kw.setdefault("bfst_skip", True)
        kw.setdefault("lunch_skip", True)
        return compute_fullday(**kw)


# ── The gram pipeline ─────────────────────────────────────────

class TestRecipeIngsForTwo(unittest.TestCase):
    """每人摄入 = amount × serving_ratio × (condiment_ratio if 调料 else 1) ÷ 2

    This function returns the cooked-for-two amounts; callers apply the ÷2.
    """

    ROWS = [
        {"name": "五花肉", "amount": 400, "unit": "g", "is_condiment": 0,
         "intake_ratio": 0.1},                       # ← must be ignored
        {"name": "生抽", "amount": 20, "unit": "g", "is_condiment": 1,
         "intake_ratio": 0.1},                       # ← must be ignored
    ]

    def ings(self, **recipe):
        with patch("views.nutrition.engine.get_ingredients", return_value=self.ROWS):
            return {i["name"]: i for i in recipe_ings_for_two("rid", recipe)}

    def test_condiment_ratio_applies_only_to_condiments(self):
        out = self.ings(condiment_ratio=0.2, serving_ratio=1.0)
        self.assertEqual(out["生抽"]["intake_ratio"], 0.2)
        self.assertEqual(out["五花肉"]["intake_ratio"], 1.0)

    def test_serving_ratio_scales_every_amount(self):
        out = self.ings(condiment_ratio=1.0, serving_ratio=0.5)
        self.assertEqual(out["五花肉"]["amount"], 200.0)
        self.assertEqual(out["生抽"]["amount"], 10.0)

    def test_both_knobs_combine_as_documented(self):
        out = self.ings(condiment_ratio=0.2, serving_ratio=0.5)
        # soy sauce actually ingested, per person: 20 × 0.5 × 0.2 ÷ 2 = 1.0 g
        self.assertAlmostEqual(
            out["生抽"]["amount"] * out["生抽"]["intake_ratio"] / 2, 1.0)

    def test_ingredient_intake_ratio_is_not_read(self):
        """The retired per-ingredient column. Reading it as well as
        recipes.condiment_ratio discounted seasoning twice (0.9 → 0.81)."""
        out = self.ings(condiment_ratio=1.0, serving_ratio=1.0)
        self.assertEqual(out["生抽"]["intake_ratio"], 1.0)   # not 0.1
        self.assertEqual(out["五花肉"]["intake_ratio"], 1.0)

    def test_missing_ratios_default_to_one(self):
        out = self.ings()
        self.assertEqual(out["五花肉"]["amount"], 400.0)
        self.assertEqual(out["生抽"]["intake_ratio"], 1.0)


# ── Who gets halved ───────────────────────────────────────────

class TestFullDayHalving(_FullDayCase):
    """The dinner pot is cooked for two; a plate that is already one serving is
    not. Putting a restaurant meal in the shared box records half of it."""

    def test_shared_addons_are_halved(self):
        self.assertEqual(self.day(addon_ings=[_g("莴笋", 100)])["total"]["kcal"], 50.0)

    def test_solo_is_not_halved(self):
        self.assertEqual(self.day(solo_ings=[_g("牛肉面", 100)])["total"]["kcal"], 100.0)

    def test_solo_is_exactly_twice_a_shared_addon(self):
        shared = self.day(addon_ings=[_g("米饭", 500)])["total"]["kcal"]
        solo = self.day(solo_ings=[_g("米饭", 500)])["total"]["kcal"]
        self.assertEqual(solo / shared, 2.0)

    def test_staple_is_per_person_already(self):
        self.assertEqual(self.day(staple_ings=[_g("米饭", 100)])["total"]["kcal"], 100.0)

    def test_placeholder_dishes_share_the_pot(self):
        """plan_ph reached daily_logs only after it was folded into dinner_ings;
        a placeholder-only dinner used to record nothing at all."""
        self.assertEqual(self.day(plan_ph=[_g("乱炖", 300)])["total"]["kcal"], 150.0)

    def test_fruit_is_per_person(self):
        day = self.day(fruits=["苹果", "香蕉"], fruit_g=65)
        self.assertEqual(day["total"]["kcal"], 130.0)

    def test_each_term_is_reported_in_its_own_bucket(self):
        """合计 must equal the per-meal rows; 外食 was missing from the table."""
        day = self.day(addon_ings=[_g("莴笋", 100)], solo_ings=[_g("面", 200)],
                       staple_ings=[_g("米饭", 100)])
        parts = sum(day[k]["kcal"] for k in
                    ("bfst", "fruit", "lunch", "dinner", "solo", "staple"))
        self.assertEqual(parts, day["total"]["kcal"])


class TestFullDaySnacks(_FullDayCase):
    """The fifth bucket. 「晚饭正常吃了、又加了一袋薯片」 used to have nowhere to go
    but the 外食 box, where it counted as dinner. Same rule as 外食 (per person,
    not halved), its own row, nothing to do with the dinner figure."""

    def test_snack_is_not_halved(self):
        """50 g of chips is 50 g eaten, not 25 g."""
        day = self.day(snack_ings=[_g("薯片", 50)])
        self.assertEqual(day["snack"]["kcal"], 50.0)
        self.assertEqual(day["total"]["kcal"], 50.0)

    def test_snack_lands_in_total_and_in_its_own_bucket_only(self):
        day = self.day(solo_ings=[_g("牛肉面", 500)], snack_ings=[_g("薯片", 50)])
        self.assertEqual(day["solo"]["kcal"], 500.0)
        self.assertEqual(day["snack"]["kcal"], 50.0)
        self.assertEqual(day["dinner"]["kcal"], 0.0)
        self.assertEqual(day["total"]["kcal"], 550.0)

    def test_unknown_snack_is_reported_in_missing(self):
        day = self.day(snack_ings=[_g("薯片", 50), _g("?奶茶", 500)])
        self.assertEqual(day["missing"], ["?奶茶"])
        self.assertEqual(day["total"]["kcal"], 50.0)

    def test_snack_ings_are_returned_for_persistence(self):
        day = self.day(snack_ings=[_g("薯片", 50)])
        self.assertEqual([i["name"] for i in day["snack_ings"]], ["薯片"])
        self.assertIn("薯片", day["snapshot"])

    def test_rows_still_add_up_with_snacks(self):
        day = self.day(addon_ings=[_g("莴笋", 100)], solo_ings=[_g("面", 200)],
                       staple_ings=[_g("米饭", 100)], snack_ings=[_g("薯片", 50)])
        parts = sum(day[k]["kcal"] for k in
                    ("bfst", "fruit", "lunch", "dinner", "solo", "staple", "snack"))
        self.assertEqual(parts, day["total"]["kcal"])

    def test_omitting_snack_ings_changes_nothing(self):
        """Regression: every caller that predates the parameter must get the
        exact same dict it got before, field for field, plus an empty bucket."""
        kw = dict(addon_ings=[_g("莴笋", 100)], solo_ings=[_g("面", 200)],
                  staple_ings=[_g("米饭", 100)], fruits=["苹果"], fruit_g=65)
        before = self.day(**kw)
        after = self.day(snack_ings=None, **kw)
        self.assertEqual(before, after)
        self.assertEqual(after["snack_ings"], [])
        self.assertEqual(after["snack"]["kcal"], 0.0)
        # and the fields older callers already read are untouched
        for k in ("total", "bfst", "fruit", "lunch", "dinner", "solo", "staple",
                  "missing", "snapshot", "solo_ings", "addon_ings", "rids"):
            self.assertIn(k, after)


class TestFullDayBookkeeping(_FullDayCase):

    def test_supplements_land_only_in_the_total(self):
        with patch("views.nutrition.engine.get_supplements", lambda: {"kcal": 7.0}):
            day = self.day(staple_ings=[_g("米饭", 100)])
        self.assertEqual(day["total"]["kcal"], 107.0)
        self.assertEqual(day["staple"]["kcal"], 100.0)   # meal itself untouched

    def test_unknown_ingredients_are_reported_not_swallowed(self):
        """They still price at 0 — but silently doing so is how a restaurant
        meal got logged as no calories at all."""
        day = self.day(solo_ings=[_g("?牛肉面", 500)])
        self.assertEqual(day["missing"], ["?牛肉面"])
        self.assertEqual(day["total"]["kcal"], 0.0)

    def test_addons_and_solo_are_returned_for_persistence(self):
        """save_daily_log stores these; without them the day editor reopened
        with empty boxes and re-saving subtracted their calories."""
        day = self.day(addon_ings=[_g("莴笋", 100)], solo_ings=[_g("面", 200)])
        self.assertEqual([i["name"] for i in day["addon_ings"]], ["莴笋"])
        self.assertEqual([i["name"] for i in day["solo_ings"]], ["面"])

    def test_skipped_meal_contributes_nothing(self):
        self.assertEqual(compute_fullday(bfst_skip=True, lunch_skip=True,
                                         )["total"]["kcal"], 0.0)

    def test_empty_custom_list_means_ate_the_usual(self):
        """Documented in compute_fullday's signature: None and [] both mean the
        default meal. Text that parses to nothing therefore records a normal
        breakfast, which is why unparsed lines have to be surfaced."""
        default = compute_fullday(lunch_skip=True)["bfst"]["kcal"]
        empty = compute_fullday(lunch_skip=True, bfst_custom_ings=[])["bfst"]["kcal"]
        self.assertEqual(empty, default)
        self.assertGreater(default, 0.0)


# ── Inventory availability ────────────────────────────────────

class TestIsAvailable(unittest.TestCase):

    def test_quantity_row_follows_its_count(self):
        self.assertTrue(is_available({"item_type": "quantity", "quantity": 2.0}))
        self.assertFalse(is_available({"item_type": "quantity", "quantity": 0.0}))

    def test_boolean_row_follows_in_stock_despite_null_quantity(self):
        """常备免记量 rows carry a NULL quantity. Testing quantity alone made
        every one of them look permanently stocked, so marking 猪肉末 as ⬜ 缺货
        hid it from the picker while the recommender kept suggesting it."""
        out = {"item_type": "boolean", "quantity": None, "in_stock": 0}
        self.assertFalse(is_available(out))
        self.assertTrue(is_available({**out, "in_stock": 1}))

    def test_available_names_spans_every_category(self):
        inv = {
            "leafy_veg": [{"item_type": "quantity", "quantity": 1.0, "name": "黄瓜"},
                          {"item_type": "quantity", "quantity": 0.0, "name": "生菜"}],
            "seasoning": [{"item_type": "boolean", "quantity": None,
                           "in_stock": 1, "name": "葱"}],
            "dry_goods": [{"item_type": "boolean", "quantity": None,
                           "in_stock": 0, "name": "木耳"}],
        }
        self.assertEqual(available_names(inv), {"黄瓜", "葱"})

    def test_high_stock_threshold_is_shared(self):
        """The inventory page said 4 and the recommender said 5 for the same
        「囤了不少」 state."""
        self.assertEqual(HIGH_STOCK_PORTIONS, 4.0)


# ── Wok occupancy ─────────────────────────────────────────────

class TestWokMinutes(unittest.TestCase):

    BRAISE = {"uses_wok": True, "active_time_min": 3, "idle_time_min": 40,
              "cook_time_min": 43, "cooking_method": ["炖"]}
    STIRFRY = {"uses_wok": True, "active_time_min": 12, "idle_time_min": 0,
               "cook_time_min": 12, "cooking_method": ["炒"]}

    def test_only_hands_on_time_counts(self):
        """A 40-minute braise leaves the wok free while it sits. The picker used
        to read cook_time_min here while the validator read active_time_min, so
        the same dish was 'blocking the wok' in one half of the rule and
        harmless in the other."""
        self.assertEqual(wok_minutes(self.BRAISE), 3)
        self.assertEqual(wok_minutes(self.STIRFRY), 12)

    def test_braise_is_light_occupancy(self):
        std, light, _, _ = _recipe_flags(self.BRAISE)
        self.assertFalse(std)
        self.assertTrue(light)

    def test_picker_and_validator_agree(self):
        self.assertEqual(_validate([self.BRAISE, self.STIRFRY], set()), [])
        self.assertTrue(_validate([self.STIRFRY, dict(self.STIRFRY)], set()))


# ── Units and free-text parsing ───────────────────────────────

class TestUnits(unittest.TestCase):

    def test_common_conversions(self):
        self.assertEqual(to_grams(100, "g"), 100)
        self.assertEqual(to_grams(1, "斤"), 500)
        self.assertEqual(to_grams(2, "汤匙"), 30)

    def test_unquantifiable_units_are_none_not_zero(self):
        self.assertIsNone(to_grams(1, "适量"))
        self.assertIsNone(to_grams(1, "碗"))       # unknown unit
        self.assertIsNone(to_grams(None, "g"))


class TestPlaceholderParsing(unittest.TestCase):

    def test_parses_name_amount_unit(self):
        self.assertEqual(
            _parse_placeholder("莴笋 150 g"),
            [{"name": "莴笋", "amount": 150.0, "unit": "g", "intake_ratio": 1.0}])

    def test_unit_defaults_to_grams(self):
        self.assertEqual(_parse_placeholder("蓝莓 100")[0]["unit"], "g")

    def test_lines_without_a_number_are_dropped(self):
        self.assertEqual(_parse_placeholder("牛肉面 一大碗"), [])
        self.assertEqual(_parse_placeholder("牛肉面500g"), [])   # needs a space

    def test_unparsed_lines_names_exactly_what_was_dropped(self):
        """Those boxes are the only way to log a restaurant meal, so a silently
        dropped line means the whole meal is recorded as zero."""
        text = "牛肉面 一大碗\n莴笋 150 g\n\n麻辣烫"
        self.assertEqual(_unparsed_lines(text), ["牛肉面 一大碗", "麻辣烫"])
        self.assertEqual(len(_parse_placeholder(text)), 1)

    def test_blank_and_comment_lines_are_not_flagged(self):
        self.assertEqual(_unparsed_lines("  \n# 备注\n莴笋 150 g"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
