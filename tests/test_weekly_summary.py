"""「📆 本周小结」的纯函数 summarize_week()（views/nutrition/weekly.py）。

Hermetic: plain dicts in, dict out; no DB, no streamlit widgets (the module
imports streamlit but the function under test never calls it).
"""
import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from views.nutrition.weekly import (  # noqa: E402
    STREAK_MIN_DAYS, summarize_week, week_start_of,
)

DRI = {"kcal": 2000.0, "protein": 100.0, "sodium": 2300.0, "fiber": 25.0,
       "satfat": 22.0}
KCAL = 1800.0
NUTRIENTS = [("protein", "蛋白质", False), ("sodium", "钠", True),
             ("satfat", "饱和脂肪", True)]

WED = date(2026, 12, 9)        # a Wednesday; its Monday is 12-07


def _log(d, rids=None, solo=False, **nutr):
    """One daily_logs row. Only the nutrients given are stored (NULL otherwise)."""
    ph = {"fruits": [], "addon_ings": [],
          "solo_ings": [{"name": "牛肉面", "amount": 500.0, "unit": "g"}] if solo else []}
    return {
        "date": d.isoformat(),
        "total_kcal": nutr.get("kcal"), "total_protein": nutr.get("protein"),
        "total_fat": None, "total_carbs": None,
        "total_sodium": nutr.get("sodium"), "total_fiber": nutr.get("fiber"),
        "total_nutrients_json": json.dumps(nutr) if nutr else None,
        "dinner_recipe_ids": json.dumps(rids or []),
        "dinner_placeholder": json.dumps(ph),
    }


def _inv(day, name, delta, reason):
    return {"created_at": f"{day.isoformat()} 19:00:00", "item_name": name,
            "delta": delta, "qty_after": 0.0, "reason": reason}


def _summ(logs, inv=(), today=WED, nutrients=NUTRIENTS):
    return summarize_week(list(logs), list(inv), today, KCAL, DRI, nutrients)


class WeekWindow(unittest.TestCase):
    def test_week_starts_monday(self):
        self.assertEqual(week_start_of(WED), date(2026, 12, 7))
        self.assertEqual(week_start_of(date(2026, 12, 13)), date(2026, 12, 7))  # Sunday
        self.assertEqual(week_start_of(date(2026, 12, 7)), date(2026, 12, 7))   # Monday

    def test_zero_days_returns_only_header(self):
        # Last week's records do not count; the renderer shows one sentence.
        s = _summ([_log(WED - timedelta(days=7), kcal=1900)])
        self.assertEqual(s["days_logged"], 0)
        self.assertEqual(s["days_in_week"], 7)
        self.assertEqual(s["next_reset"], date(2026, 12, 14))
        self.assertNotIn("averages", s)
        self.assertNotIn("waste", s)

    def test_monday_only_counts_today(self):
        mon = date(2026, 12, 7)
        logs = [_log(mon, kcal=1800), _log(mon - timedelta(days=1), kcal=1800),
                _log(mon - timedelta(days=2), kcal=1800)]
        s = _summ(logs, today=mon)
        self.assertEqual(s["days_logged"], 1)
        self.assertEqual(s["week_start"], mon)

    def test_future_dated_rows_are_ignored(self):
        s = _summ([_log(WED, kcal=1800), _log(WED + timedelta(days=1), kcal=1800)])
        self.assertEqual(s["days_logged"], 1)


class Averages(unittest.TestCase):
    def test_one_day(self):
        s = _summ([_log(WED, kcal=1500, protein=80, sodium=2000, fiber=20)])
        self.assertEqual(s["days_logged"], 1)
        by = {a["key"]: a for a in s["averages"]}
        self.assertEqual(set(by), {"kcal", "protein", "sodium", "fiber"})
        self.assertEqual(by["kcal"]["avg"], 1500)
        self.assertEqual(by["kcal"]["target"], KCAL)          # kcal_target, not DRI
        self.assertEqual(by["protein"]["target"], 100.0)
        self.assertTrue(by["sodium"]["warn_over"])
        self.assertFalse(by["protein"]["warn_over"])

    def test_seven_days_average_and_counts(self):
        mon = date(2026, 12, 7)
        sun = mon + timedelta(days=6)
        logs = [_log(mon + timedelta(days=i), kcal=1000 + 100 * i, protein=90)
                for i in range(7)]
        s = _summ(logs, today=sun)
        self.assertEqual(s["days_logged"], 7)
        by = {a["key"]: a for a in s["averages"]}
        self.assertAlmostEqual(by["kcal"]["avg"], 1300.0)
        self.assertEqual(by["kcal"]["n"], 7)
        self.assertNotIn("sodium", by)                      # never recorded → no row
        self.assertNotIn("fiber", by)

    def test_missing_values_shrink_the_denominator_not_the_sum(self):
        # NULL is "not recorded", not 0: the average is over the days that have it.
        logs = [_log(WED, kcal=2000, fiber=30),
                _log(WED - timedelta(days=1), kcal=1000)]
        by = {a["key"]: a for a in _summ(logs)["averages"]}
        self.assertEqual(by["kcal"]["avg"], 1500)
        self.assertEqual(by["fiber"]["avg"], 30)
        self.assertEqual(by["fiber"]["n"], 1)

    def test_input_order_does_not_matter(self):
        logs = [_log(WED - timedelta(days=i), kcal=1800) for i in range(3)]
        a = _summ(logs)["averages"]
        b = _summ(list(reversed(logs)))["averages"]
        self.assertEqual(a, b)


def _days(values, key="protein", end=WED, **extra):
    """Consecutive calendar days ending today, oldest first, with `key` = value."""
    n = len(values)
    out = []
    for i, v in enumerate(values):
        nutr = {"kcal": 1800, **extra}
        nutr[key] = v
        out.append(_log(end - timedelta(days=n - 1 - i), **nutr))
    return out


class Streaks(unittest.TestCase):
    def _streak(self, logs, key):
        return next((x for x in _summ(logs)["streaks"] if x["key"] == key), None)

    def test_exactly_three_low_days_reports(self):
        sk = self._streak(_days([70, 60, 79]), "protein")       # all < 80% of 100
        self.assertIsNotNone(sk)
        self.assertEqual((sk["n"], sk["kind"], sk["label"]), (3, "low", "蛋白质"))
        self.assertTrue(sk["consecutive_days"])
        self.assertEqual(STREAK_MIN_DAYS, 3)

    def test_two_low_days_do_not_report(self):
        self.assertIsNone(self._streak(_days([70, 60]), "protein"))

    def test_eighty_percent_is_not_low(self):
        self.assertIsNone(self._streak(_days([80, 80, 80]), "protein"))

    def test_good_day_in_between_resets_the_count(self):
        # low low low | fine | low low  → trailing streak is 2 → nothing
        self.assertIsNone(self._streak(_days([50, 50, 50, 90, 50, 50]), "protein"))
        # ... and once a third low day lands it reports 3, not 6
        sk = self._streak(_days([50, 50, 50, 90, 50, 50, 50]), "protein")
        self.assertEqual(sk["n"], 3)

    def test_missing_value_breaks_the_streak(self):
        # Day without protein data between two low days: unknown ≠ low.
        logs = _days([50, 50], end=WED - timedelta(days=2)) \
            + [_log(WED - timedelta(days=1), kcal=1800)] \
            + _days([50], end=WED)
        self.assertIsNone(self._streak(logs, "protein"))

    def test_streak_counts_records_before_this_week_too(self):
        # Mon..Wed low this week plus last Sunday low: 4, crossing the week line.
        sk = self._streak(_days([50, 50, 50, 50]), "protein")
        self.assertEqual(sk["n"], 4)

    def test_only_last_seven_records_are_looked_at(self):
        sk = self._streak(_days([50] * 10), "protein")
        self.assertEqual(sk["n"], 7)

    def test_gap_in_dates_is_flagged_not_called_days(self):
        logs = [_log(WED, kcal=1800, protein=50),
                _log(WED - timedelta(days=1), kcal=1800, protein=50),
                _log(WED - timedelta(days=5), kcal=1800, protein=50)]
        sk = self._streak(logs, "protein")
        self.assertEqual(sk["n"], 3)
        self.assertFalse(sk["consecutive_days"])

    def test_ceiling_reports_high_not_low(self):
        # sodium over 2300 three days running → 🔺; under it, never 🔻
        sk = self._streak(_days([2300, 2500, 3000], key="sodium"), "sodium")
        self.assertEqual((sk["n"], sk["kind"]), (3, "high"))
        self.assertIsNone(self._streak(_days([100, 100, 100], key="sodium"), "sodium"))

    def test_ceiling_just_under_limit_is_fine(self):
        self.assertIsNone(self._streak(_days([2299, 2299, 2299], key="sodium"), "sodium"))

    def test_satfat_ceiling_uses_passed_dri(self):
        sk = self._streak(_days([22, 30, 25], key="satfat"), "satfat")
        self.assertEqual(sk["kind"], "high")

    def test_kcal_target_overrides_dri_for_kcal_streak(self):
        # 1500 is 75% of the 2000 DRI but 83% of the 1800 target → not low.
        logs = _days([1500, 1500, 1500], key="kcal")
        s = summarize_week(logs, [], WED, KCAL, DRI, [("kcal", "热量", False)])
        self.assertEqual(s["streaks"], [])
        s = summarize_week(logs, [], WED, 2000.0, DRI, [("kcal", "热量", False)])
        self.assertEqual(s["streaks"][0]["n"], 3)

    def test_nutrient_without_target_is_skipped(self):
        s = summarize_week(_days([0, 0, 0], key="vitx"), [], WED, KCAL, DRI,
                           [("vitx", "维X", False)])
        self.assertEqual(s["streaks"], [])


class CookedVsOut(unittest.TestCase):
    def test_counts_and_top_recipes(self):
        logs = [_log(WED, rids=["a", "b"], kcal=1),
                _log(WED - timedelta(days=1), rids=["a", "c"], kcal=1),
                _log(WED - timedelta(days=2), solo=True, kcal=1)]
        s = _summ(logs)
        self.assertEqual(s["cooked_days"], 2)
        self.assertEqual(s["ate_out_days"], 1)
        self.assertEqual(s["top_recipes"], [("a", 2)])     # only dishes that repeated
        self.assertEqual(s["distinct_recipes"], 3)

    def test_no_repeats_means_no_top_list(self):
        logs = [_log(WED, rids=["a", "b"], kcal=1),
                _log(WED - timedelta(days=1), rids=["c"], kcal=1)]
        s = _summ(logs)
        self.assertEqual(s["top_recipes"], [])
        self.assertEqual(s["distinct_recipes"], 3)

    def test_top_list_is_capped_at_three(self):
        logs = [_log(WED - timedelta(days=i), rids=["a", "b", "c", "d"], kcal=1)
                for i in range(2)]
        self.assertEqual(len(_summ(logs)["top_recipes"]), 3)

    def test_both_cooked_and_ate_out_same_day(self):
        s = _summ([_log(WED, rids=["a"], solo=True, kcal=1)])
        self.assertEqual((s["cooked_days"], s["ate_out_days"]), (1, 1))

    def test_blank_blobs(self):
        log = _log(WED, kcal=1)
        log["dinner_recipe_ids"] = None
        log["dinner_placeholder"] = None
        s = _summ([log])
        self.assertEqual((s["cooked_days"], s["ate_out_days"], s["top_recipes"]), (0, 0, []))
        self.assertEqual(s["distinct_recipes"], 0)


class InventoryFlow(unittest.TestCase):
    def test_waste_and_cook_aggregate_by_name(self):
        inv = [_inv(WED, "菠菜", -2.0, "waste"), _inv(WED, "菠菜", -1.0, "waste"),
               _inv(WED, "豆腐", -1.0, "waste"),
               _inv(WED, "鸡腿", -2.0, "cook"), _inv(WED, "鸡腿", -1.0, "cook"),
               _inv(WED, "青椒", -1.0, "cook"), _inv(WED, "葱", -0.5, "cook"),
               _inv(WED, "蒜", -0.5, "cook")]
        s = _summ([_log(WED, kcal=1)], inv)
        self.assertEqual(s["waste"], [("菠菜", 3.0), ("豆腐", 1.0)])
        self.assertEqual(s["waste_total"], 4.0)
        self.assertEqual(s["cook_top"][0], ("鸡腿", 3.0))
        self.assertEqual(len(s["cook_top"]), 3)

    def test_manual_restock_and_positive_rows_are_ignored(self):
        inv = [_inv(WED, "菠菜", -2.0, "manual"), _inv(WED, "菠菜", 3.0, "restock"),
               _inv(WED, "菠菜", 2.0, "waste")]      # a positive "waste" is nonsense; skip
        s = _summ([_log(WED, kcal=1)], inv)
        self.assertEqual(s["waste"], [])
        self.assertEqual(s["waste_total"], 0.0)
        self.assertEqual(s["cook_top"], [])

    def test_last_week_rows_are_filtered_even_if_passed_in(self):
        inv = [_inv(WED - timedelta(days=7), "菠菜", -2.0, "waste")]
        self.assertEqual(_summ([_log(WED, kcal=1)], inv)["waste"], [])

    def test_no_flow_when_no_week_logs(self):
        # Zero logged days short-circuits everything, waste lines included.
        s = _summ([], [_inv(WED, "菠菜", -2.0, "waste")])
        self.assertNotIn("waste", s)


if __name__ == "__main__":
    unittest.main()
