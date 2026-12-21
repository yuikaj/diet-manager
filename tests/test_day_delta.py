"""「饮食记录」: the pure half of the delta parser in utils/day_parser.py.

normalize_delta() / describe_delta() / the local date-word fallback take model
JSON in and hand the strict delta schema out; nothing here calls Gemini. The
one test that touches parse_day_delta patches the Gemini client and checks the
prompt contents and that no tools are attached (decisions §54).

    .venv/bin/python -m unittest tests.test_day_delta -v
"""
import json
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import day_parser as dp
from utils.day_parser import (DELTA_FUTURE_DAYS, DELTA_PAST_DAYS, describe_delta,
                              normalize_delta, parse_day_delta)

T = date(2026, 12, 15)          # a Tuesday


def _it(name, grams, estimated=False):
    return {"name": name, "grams": grams, "estimated": estimated}


def _keep_all(**over):
    """A fully-keep delta, with sections overridden by keyword."""
    d = {
        "date": None,
        "breakfast": {"op": "keep", "items": [], "remove": [], "add": []},
        "lunch": {"op": "keep", "items": [], "remove": [], "add": []},
        "dinner": {"op": "keep", "plan": False, "recipes": [], "addon": [], "solo": [],
                   "simple": [], "leftover": []},
        "snack": {"op": "keep", "items": []},
        "fruits": {"op": "keep", "names": [], "g_each": None},
        "staple": {"op": "keep", "items": []},
        "_warnings": [],
    }
    for k in ("breakfast", "lunch"):
        if k in over:                       # tests may still write the short form
            over[k] = {"items": [], "remove": [], "add": [], **over[k]}
    d.update(over)
    return d


# ── normalize_delta: shape and op fallbacks ────────────────────

class TestNormalizeShape(unittest.TestCase):

    def test_empty_dict_is_all_keep_today(self):
        self.assertEqual(normalize_delta({}, today=T), _keep_all())

    def test_every_key_present_and_nothing_else(self):
        out = normalize_delta({}, today=T)
        self.assertEqual(set(out), {"date", "breakfast", "lunch", "dinner", "snack",
                                    "fruits", "staple", "_warnings"})
        self.assertEqual(set(out["dinner"]), {"op", "plan", "recipes", "addon", "solo",
                                              "simple", "leftover"})

    def test_non_dict_raises(self):
        with self.assertRaises(ValueError):
            normalize_delta(["not", "a", "dict"], today=T)

    def test_null_and_non_dict_sections_are_keep(self):
        out = normalize_delta({"breakfast": None, "dinner": "plan", "fruits": 3}, today=T)
        self.assertEqual(out, _keep_all())

    def test_unknown_op_falls_back_to_keep_with_warning(self):
        out = normalize_delta({"lunch": {"op": "eaten_out", "items": [_it("面", 500)]}}, today=T)
        self.assertEqual(out["lunch"], {"op": "keep", "items": [], "remove": [], "add": []})
        self.assertTrue(any("eaten_out" in w for w in out["_warnings"]))

    def test_op_not_allowed_for_that_section_is_keep(self):
        """append exists, but not for breakfast; skip exists, but not for dinner."""
        out = normalize_delta({"breakfast": {"op": "append", "items": [_it("蛋", 55)]},
                               "dinner": {"op": "skip"}}, today=T)
        self.assertEqual(out["breakfast"]["op"], "keep")
        self.assertEqual(out["dinner"]["op"], "keep")
        self.assertEqual(len(out["_warnings"]), 2)

    def test_op_is_case_and_space_insensitive(self):
        out = normalize_delta({"breakfast": {"op": " Skip "}}, today=T)
        self.assertEqual(out["breakfast"]["op"], "skip")

    def test_missing_op_with_content_is_inferred(self):
        out = normalize_delta({
            "lunch": {"items": [_it("面", 500)]},
            "dinner": {"solo": [_it("披萨", 300)]},
            "snack": {"items": [_it("薯片", 50)]},
            "fruits": {"names": ["苹果"]},
            "staple": {"items": [_it("米饭", 150)]},
        }, today=T)
        self.assertEqual(out["lunch"]["op"], "replace")
        self.assertEqual(out["dinner"]["op"], "append")
        self.assertEqual(out["snack"]["op"], "append")
        self.assertEqual(out["fruits"]["op"], "replace")
        self.assertEqual(out["staple"]["op"], "replace")
        self.assertEqual(len(out["_warnings"]), 5)

    def test_missing_op_without_content_is_silent_keep(self):
        out = normalize_delta({"lunch": {"items": []}, "dinner": {"plan": False}}, today=T)
        self.assertEqual(out, _keep_all())

    def test_keep_wipes_stray_content(self):
        out = normalize_delta({"dinner": {"op": "keep", "plan": True, "recipes": ["x"],
                                          "solo": [_it("a", 1)]},
                               "fruits": {"op": "keep", "names": ["苹果"], "g_each": 80},
                               "snack": {"op": "keep", "items": [_it("a", 1)]}}, today=T)
        self.assertEqual(out, _keep_all())


# ── normalize_delta: items ─────────────────────────────────────

class TestNormalizeItems(unittest.TestCase):

    def test_non_numeric_grams_item_dropped_with_warning(self):
        out = normalize_delta({"snack": {"op": "append",
                                         "items": [_it("薯片", "一袋"), _it("奶茶", None), _it("瓜子", 30)]}},
                              today=T)
        self.assertEqual(out["snack"]["items"], [_it("瓜子", 30.0)])
        self.assertEqual(len(out["_warnings"]), 2)
        self.assertTrue(all("没有可用的克数" in w for w in out["_warnings"]))

    def test_numeric_string_grams_are_coerced(self):
        out = normalize_delta({"snack": {"op": "append", "items": [_it("薯片", "50 g")]}}, today=T)
        self.assertEqual(out["snack"]["items"], [_it("薯片", 50.0)])

    def test_non_positive_grams_dropped(self):
        out = normalize_delta({"snack": {"op": "append", "items": [_it("a", 0), _it("b", -5)]}}, today=T)
        self.assertEqual(out["snack"]["items"], [])
        self.assertEqual(len(out["_warnings"]), 2)

    def test_estimated_defaults_to_true_and_is_boolified(self):
        out = normalize_delta({"snack": {"op": "append",
                                         "items": [{"name": "a", "grams": 1},
                                                   {"name": "b", "grams": 1, "estimated": 0}]}}, today=T)
        self.assertEqual([it["estimated"] for it in out["snack"]["items"]], [True, False])

    def test_empty_names_and_non_dict_items_dropped(self):
        out = normalize_delta({"snack": {"op": "append",
                                         "items": ["薯片", {"name": "  ", "grams": 5}, _it("瓜子", 30)]}},
                              today=T)
        self.assertEqual(out["snack"]["items"], [_it("瓜子", 30.0)])
        self.assertEqual(out["_warnings"], [])

    def test_replace_meal_with_no_usable_items_falls_back_to_keep_and_warns(self):
        # An empty replace would record the meal as "custom, nothing" — eaten
        # nothing — which is never what was said; leave the meal alone instead.
        out = normalize_delta({"lunch": {"op": "replace", "items": [_it("面", "多")]}}, today=T)
        self.assertEqual(out["lunch"], {"op": "keep", "items": [], "remove": [], "add": []})
        self.assertTrue(any("没读出一样带克数" in w for w in out["_warnings"]))


# ── normalize_delta: dinner sub-buckets ────────────────────────

class TestNormalizeModify(unittest.TestCase):
    """modify = 在常规基础上改: `remove` words + `add` items, `items` empty."""

    def test_modify_keeps_remove_and_add(self):
        out = normalize_delta({"breakfast": {"op": "modify", "remove": ["鸡蛋", " ", "鸡蛋"],
                                             "add": [_it("盐水鸭", 100)]}}, today=T)
        self.assertEqual(out["breakfast"], {"op": "modify", "items": [],
                                            "remove": ["鸡蛋"], "add": [_it("盐水鸭", 100.0)]})
        self.assertEqual(out["_warnings"], [])

    def test_remove_and_add_are_wiped_on_other_ops(self):
        out = normalize_delta({"breakfast": {"op": "replace", "items": [_it("包子", 160)],
                                             "remove": ["鸡蛋"], "add": [_it("x", 1)]},
                               "lunch": {"op": "skip", "remove": ["坚果"]}}, today=T)
        self.assertEqual(out["breakfast"], {"op": "replace", "items": [_it("包子", 160.0)],
                                            "remove": [], "add": []})
        self.assertEqual(out["lunch"], {"op": "skip", "items": [], "remove": [], "add": []})

    def test_items_on_a_modify_count_as_additions(self):
        out = normalize_delta({"lunch": {"op": "modify", "remove": ["坚果"],
                                         "items": [_it("鸡胸", 100)]}}, today=T)
        self.assertEqual(out["lunch"], {"op": "modify", "items": [], "remove": ["坚果"],
                                        "add": [_it("鸡胸", 100.0)]})

    def test_missing_op_with_only_remove_or_add_is_modify(self):
        out = normalize_delta({"breakfast": {"remove": ["咖啡"]}}, today=T)
        self.assertEqual(out["breakfast"]["op"], "modify")
        self.assertEqual(out["breakfast"]["remove"], ["咖啡"])
        self.assertIn("早餐：模型没给 op，按「常规基础上改」处理", out["_warnings"])
        out = normalize_delta({"lunch": {"add": [_it("鸡胸", 100)]}}, today=T)
        self.assertEqual(out["lunch"]["op"], "modify")

    def test_missing_op_with_items_is_still_replace(self):
        out = normalize_delta({"breakfast": {"items": [_it("包子", 160)]}}, today=T)
        self.assertEqual(out["breakfast"]["op"], "replace")

    def test_modify_with_nothing_usable_falls_back_to_keep(self):
        out = normalize_delta({"breakfast": {"op": "modify", "remove": [],
                                             "add": [{"name": "鸭", "grams": None}]}}, today=T)
        self.assertEqual(out["breakfast"], {"op": "keep", "items": [], "remove": [], "add": []})
        self.assertTrue(any("先不动" in w for w in out["_warnings"]))

    def test_modify_not_allowed_on_other_sections(self):
        out = normalize_delta({"snack": {"op": "modify", "items": [_it("薯片", 50)]}}, today=T)
        self.assertEqual(out["snack"]["op"], "keep")

    def test_describe_modify(self):
        d = _keep_all(breakfast={"op": "modify", "remove": ["鸡蛋", "咖啡"],
                                 "add": [_it("盐水鸭", 100.0), _it("燕麦奶", 150.0, True)]})
        self.assertEqual(describe_delta(d, today=T)[1],
                         "🌅 早餐（常规基础上改）：− 鸡蛋、咖啡 · + 盐水鸭 100 g、燕麦奶 150 g ❓")
        d = _keep_all(lunch={"op": "modify", "remove": ["坚果"], "add": []})
        self.assertEqual(describe_delta(d, today=T)[1], "☀️ 午餐（常规基础上改）：− 坚果")

    def test_prompt_lists_the_usual_meals(self):
        p = dp._build_delta_prompt("早餐没吃鸡蛋", T, [], [], [])
        for needle in ("常规早餐：", "「咖啡」= 黑咖啡 240 g、牛奶 150 g", "「鸡蛋」60 g",
                       "常规午餐：", "「坚果」= 混合坚果 10 g", '"op": "modify"', "modify  ="):
            self.assertIn(needle, p)

    def test_few_shot_modify_example(self):
        """「早餐没吃鸡蛋，加了 100 克盐水鸭，咖啡照常喝了」"""
        model = {"date": None,
                 "breakfast": {"op": "modify", "items": [], "remove": ["鸡蛋"],
                               "add": [{"name": "盐水鸭", "grams": 100, "estimated": False}]},
                 "lunch": {"op": "keep", "items": [], "remove": [], "add": []},
                 "dinner": {"op": "keep", "plan": False, "recipes": [], "addon": [], "solo": [],
                            "simple": [], "leftover": []},
                 "snack": {"op": "keep", "items": []},
                 "fruits": {"op": "keep", "names": [], "g_each": None},
                 "staple": {"op": "keep", "items": []}}
        out = normalize_delta(model, today=T, text="早餐没吃鸡蛋，加了 100 克盐水鸭，咖啡照常喝了")
        self.assertEqual(out, _keep_all(breakfast={"op": "modify", "remove": ["鸡蛋"],
                                                   "add": [_it("盐水鸭", 100.0)]}))
        self.assertEqual(describe_delta(out, today=T),
                         ["📅 今天（12-15）", "🌅 早餐（常规基础上改）：− 鸡蛋 · + 盐水鸭 100 g"])


class TestUpperBounds(unittest.TestCase):
    """§67: a unit slip (「500 kg」) must not reach the card as a confident total."""

    def test_item_over_cap_is_dropped_with_warning(self):
        out = normalize_delta({"snack": {"op": "append", "items": [_it("薯片", 50), _it("蛋糕", 50000)]}}, today=T)
        self.assertEqual(out["snack"]["items"], [_it("薯片", 50.0)])
        self.assertTrue(any("蛋糕" in w and "上限" in w for w in out["_warnings"]))
        out = normalize_delta({"lunch": {"op": "replace", "items": [_it("面", 5000)]}}, today=T)
        self.assertEqual(out["lunch"]["items"], [_it("面", 5000.0)])       # the cap itself is allowed

    def test_portions_over_cap_become_one_estimated(self):
        out = normalize_delta({"dinner": {"op": "append", "simple": [
            {"name": "生菜", "portions": 99, "estimated": False}]}}, today=T)
        sp = out["dinner"]["simple"][0]
        self.assertEqual((sp["portions"], sp["estimated"]), (1.0, True))
        self.assertTrue(any("生菜" in w and "99" in w for w in out["_warnings"]))


class TestNormalizeDinner(unittest.TestCase):

    def test_simple_portions_fallback(self):
        out = normalize_delta({"dinner": {"op": "append", "simple": [
            {"name": "生菜", "portions": 0, "extras": []},
            {"name": "黄瓜", "portions": "半", "extras": []},
            {"name": "蛋", "portions": 0.5, "extras": [], "estimated": False},
            {"name": "", "portions": 1},
        ]}}, today=T)
        sp = out["dinner"]["simple"]
        self.assertEqual([s["name"] for s in sp], ["生菜", "黄瓜", "蛋"])
        self.assertEqual([(s["portions"], s["estimated"]) for s in sp],
                         [(1.0, True), (1.0, True), (0.5, False)])
        self.assertEqual(len(out["_warnings"]), 2)

    def test_simple_extras_are_items(self):
        out = normalize_delta({"dinner": {"op": "append", "simple": [
            {"name": "黄瓜", "portions": 1, "estimated": False,
             "extras": [_it("酱油", 5, True), _it("香油", "几滴")]}]}}, today=T)
        self.assertEqual(out["dinner"]["simple"][0]["extras"], [_it("酱油", 5.0, True)])
        self.assertTrue(any("香油" in w for w in out["_warnings"]))

    def test_leftover_share_fallbacks(self):
        out = normalize_delta({"dinner": {"op": "append", "leftover": [
            {"dish": "鸡", "share": 0.5, "items": [], "estimated": False},
            {"dish": "鸭", "share": None, "items": []},
            {"dish": "鱼", "share": 2, "items": []},
            {"dish": "", "share": 0.5, "items": []},
            {"dish": "", "share": 0.5, "items": [_it("肉", 100, True)]},
        ]}}, today=T)
        lo = out["dinner"]["leftover"]
        self.assertEqual([(l["dish"], l["share"], l["estimated"]) for l in lo],
                         [("鸡", 0.5, False), ("鸭", 0.25, True), ("鱼", 1.0, True), ("剩菜", 0.5, False)])
        self.assertEqual(lo[3]["items"], [_it("肉", 100.0, True)])
        self.assertEqual(len(out["_warnings"]), 3)

    def test_recipes_deduped_and_cleaned(self):
        out = normalize_delta({"dinner": {"op": "replace", "plan": 1,
                                          "recipes": ["红烧鸡", " ", "红烧鸡", None, {"name": "炒青菜"}]}},
                              today=T)
        self.assertEqual(out["dinner"]["plan"], True)
        self.assertEqual(out["dinner"]["recipes"], ["红烧鸡", "炒青菜"])


# ── normalize_delta: fruits / staple ───────────────────────────

class TestNormalizeFruitsStaple(unittest.TestCase):

    def test_fruits_replace_with_grams(self):
        out = normalize_delta({"fruits": {"op": "replace", "names": ["苹果", "蓝莓", "苹果"], "g_each": "80"}},
                              today=T)
        self.assertEqual(out["fruits"], {"op": "replace", "names": ["苹果", "蓝莓"], "g_each": 80.0})

    def test_fruits_replace_empty_means_none_eaten(self):
        out = normalize_delta({"fruits": {"op": "replace", "names": [], "g_each": None}}, today=T)
        self.assertEqual(out["fruits"], {"op": "replace", "names": [], "g_each": None})
        self.assertEqual(out["_warnings"], [])

    def test_fruits_bad_g_each_dropped_with_warning(self):
        out = normalize_delta({"fruits": {"op": "replace", "names": ["苹果"], "g_each": "一些"}}, today=T)
        self.assertIsNone(out["fruits"]["g_each"])
        self.assertEqual(len(out["_warnings"]), 1)

    def test_staple_skip_clears_items(self):
        out = normalize_delta({"staple": {"op": "skip", "items": [_it("米饭", 150)]}}, today=T)
        self.assertEqual(out["staple"], {"op": "skip", "items": []})

    def test_staple_replace(self):
        out = normalize_delta({"staple": {"op": "replace", "items": [_it("米饭", 150, True)]}}, today=T)
        self.assertEqual(out["staple"], {"op": "replace", "items": [_it("米饭", 150.0, True)]})


# ── date: model value, window, local fallback ──────────────────

class TestDate(unittest.TestCase):

    def _d(self, raw_date, text=None, today=T):
        return normalize_delta({"date": raw_date}, today=today, text=text)

    def test_model_iso_date_inside_window_kept(self):
        self.assertEqual(self._d("2026-12-14")["date"], "2026-12-14")

    def test_model_date_equal_to_today_becomes_none(self):
        out = self._d("2026-12-15")
        self.assertIsNone(out["date"])
        self.assertEqual(out["_warnings"], [])

    def test_other_formats_accepted(self):
        self.assertEqual(self._d("2026/12/13")["date"], "2026-12-13")
        self.assertEqual(self._d("2026年12月13日")["date"], "2026-12-13")

    def test_tomorrow_allowed(self):
        self.assertEqual(self._d("2026-12-16")["date"], "2026-12-16")

    def test_window_edges(self):
        self.assertEqual(self._d("2026-10-16")["date"], "2026-10-16")   # today-60
        self.assertEqual(self._d("2026-12-22")["date"], "2026-12-22")   # today+7
        self.assertEqual(DELTA_PAST_DAYS, 60)
        self.assertEqual(DELTA_FUTURE_DAYS, 7)

    def test_out_of_window_is_none_with_warning(self):
        for s in ("2026-10-15", "2026-12-23", "2025-12-14"):
            out = self._d(s)
            self.assertIsNone(out["date"], s)
            self.assertEqual(len(out["_warnings"]), 1, s)
            self.assertIn("超出可记录范围", out["_warnings"][0])

    def test_garbage_model_date_warns_then_uses_text(self):
        out = self._d("昨天", text="昨天晚上吃了剩菜")
        self.assertEqual(out["date"], "2026-12-14")
        self.assertEqual(len(out["_warnings"]), 1)
        self.assertIn("看不懂", out["_warnings"][0])

    def test_null_strings_mean_today(self):
        for v in (None, "", "null", "今天"):
            self.assertIsNone(self._d(v)["date"], repr(v))

    def test_local_fallback_relative_words(self):
        cases = {"昨天晚上吃了面": "2026-12-14", "前天中午": "2026-12-13", "大前天": "2026-12-12",
                 "明天中午打算吃面": "2026-12-16", "后天": "2026-12-17", "昨晚": "2026-12-14"}
        for text, want in cases.items():
            self.assertEqual(self._d(None, text=text)["date"], want, text)

    def test_local_fallback_today_word_is_none(self):
        out = self._d(None, text="今天没吃早饭")
        self.assertIsNone(out["date"])
        self.assertEqual(out["_warnings"], [])

    def test_local_fallback_no_date_word(self):
        out = self._d(None, text="午餐外食牛肉面 500 克")
        self.assertIsNone(out["date"])
        self.assertEqual(out["_warnings"], [])

    def test_local_day_of_month(self):
        self.assertEqual(self._d(None, text="12 号晚上吃了火锅")["date"], "2026-12-12")
        self.assertEqual(self._d(None, text="十二号晚上")["date"], "2026-12-12")
        self.assertEqual(self._d(None, text="15 号中午")["date"], None)          # today

    def test_local_day_of_month_crosses_into_last_month(self):
        """Said on Dec 2, 「28 号」 is Nov 28, not Dec 28."""
        out = self._d(None, text="28 号吃了火锅", today=date(2026, 12, 2))
        self.assertEqual(out["date"], "2026-11-28")

    def test_local_day_of_month_crosses_into_next_month_for_tomorrow(self):
        out = self._d(None, text="2 号中午打算吃面", today=date(2026, 12, 30))
        self.assertEqual(out["date"], "2027-01-02")

    def test_local_month_day(self):
        self.assertEqual(self._d(None, text="12 月 1 日晚上")["date"], "2026-12-01")
        self.assertEqual(self._d(None, text="十一月三十号")["date"], "2026-11-30")

    def test_local_month_day_crosses_year(self):
        out = self._d(None, text="12 月 30 号晚上吃了火锅", today=date(2027, 1, 2))
        self.assertEqual(out["date"], "2026-12-30")
        out = self._d(None, text="1 月 3 号打算", today=date(2026, 12, 30))
        self.assertEqual(out["date"], "2027-01-03")

    def test_local_month_day_out_of_window_warns(self):
        out = self._d(None, text="9 月 1 号吃的")
        self.assertIsNone(out["date"])
        self.assertEqual(len(out["_warnings"]), 1)

    def test_local_weekday_is_most_recent_past(self):
        # T is a Tuesday
        self.assertEqual(self._d(None, text="周一晚上")["date"], "2026-12-14")
        self.assertEqual(self._d(None, text="星期三")["date"], "2026-12-09")
        self.assertEqual(self._d(None, text="周日")["date"], "2026-12-13")
        self.assertEqual(self._d(None, text="礼拜天")["date"], "2026-12-13")
        self.assertIsNone(self._d(None, text="周二中午")["date"])     # same weekday = today

    def test_local_last_and_next_week(self):
        self.assertEqual(self._d(None, text="上周三")["date"], "2026-12-09")
        self.assertEqual(self._d(None, text="上周二")["date"], "2026-12-08")
        self.assertEqual(self._d(None, text="下周一")["date"], "2026-12-21")

    def test_model_date_wins_over_text(self):
        out = self._d("2026-12-13", text="昨天")
        self.assertEqual(out["date"], "2026-12-13")


# ── describe_delta ─────────────────────────────────────────────

class TestDescribe(unittest.TestCase):

    def test_keep_only_is_just_the_date_line(self):
        self.assertEqual(describe_delta(_keep_all(), today=T), ["📅 今天（12-15）"])

    def test_date_labels(self):
        self.assertEqual(describe_delta(_keep_all(date="2026-12-14"), today=T)[0], "📅 昨天（12-14）")
        self.assertEqual(describe_delta(_keep_all(date="2026-12-13"), today=T)[0], "📅 前天（12-13）")
        self.assertEqual(describe_delta(_keep_all(date="2026-12-16"), today=T)[0], "📅 明天（12-16）")
        self.assertEqual(describe_delta(_keep_all(date="2026-12-10"), today=T)[0], "📅 周四（12-10）")
        self.assertEqual(describe_delta(_keep_all(date="2026-12-01"), today=T)[0], "📅 12-01（周二）")

    def test_meals_and_staple(self):
        d = _keep_all(breakfast={"op": "skip", "items": []},
                      lunch={"op": "replace", "items": [_it("牛肉面", 500.0)]},
                      staple={"op": "skip", "items": []})
        self.assertEqual(describe_delta(d, today=T),
                         ["📅 今天（12-15）", "🌅 早餐（没吃）", "☀️ 午餐（改成）：牛肉面 500 g", "🍚 主食（不吃）"])
        d = _keep_all(breakfast={"op": "default", "items": []},
                      staple={"op": "replace", "items": [_it("米饭", 150.0, True)]})
        self.assertEqual(describe_delta(d, today=T)[1:], ["🌅 早餐（照常）", "🍚 主食（改成）：米饭 150 g ❓"])

    def test_estimated_gets_question_mark(self):
        d = _keep_all(snack={"op": "append", "items": [_it("薯片", 50.0), _it("奶茶", 500.0, True)]})
        self.assertEqual(describe_delta(d, today=T)[1], "🍪 零食（追加）：薯片 50 g、奶茶 500 g ❓")

    def test_dinner_leftover_and_simple(self):
        d = _keep_all(date="2026-12-14", dinner={
            "op": "append", "plan": False, "recipes": [], "addon": [], "solo": [],
            "simple": [{"name": "生菜", "portions": 1.0, "extras": [], "estimated": False},
                       {"name": "黄瓜", "portions": 1.0, "estimated": False,
                        "extras": [_it("酱油", 5.0, True)]}],
            "leftover": [{"dish": "鸡", "share": 0.5, "items": [], "estimated": False},
                         {"dish": "鸭", "share": 0.25, "items": [], "estimated": True}]})
        self.assertEqual(describe_delta(d, today=T), [
            "📅 昨天（12-14）",
            "🌙 晚餐（追加）：剩菜 鸡 ½ · 鸭 ¼ ❓ · 简单菜 生菜 1 份 · 黄瓜 1 份 + 酱油 5 g ❓",
        ])

    def test_dinner_plan_recipes_addon_solo(self):
        d = _keep_all(dinner={"op": "replace", "plan": True, "recipes": ["红烧鸡", "炒青菜"],
                              "addon": [_it("豆腐", 300.0, True)], "solo": [_it("煎蛋", 55.0)],
                              "simple": [], "leftover": []})
        self.assertEqual(describe_delta(d, today=T)[1],
                         "🌙 晚餐（改成）：按规划 · 菜谱 红烧鸡、炒青菜 · 加菜(共用) 豆腐 300 g ❓ · 外食/单份 煎蛋 55 g")

    def test_dinner_replace_with_nothing_is_cleared(self):
        d = _keep_all(dinner={"op": "replace", "plan": False, "recipes": [], "addon": [], "solo": [],
                              "simple": [], "leftover": []})
        self.assertEqual(describe_delta(d, today=T)[1], "🌙 晚餐（改成）：（清空）")

    def test_fruits(self):
        d = _keep_all(fruits={"op": "replace", "names": ["苹果", "蓝莓"], "g_each": 80.0})
        self.assertEqual(describe_delta(d, today=T)[1], "🍎 水果（改成）：苹果、蓝莓，各 80 g")
        d = _keep_all(fruits={"op": "replace", "names": [], "g_each": None})
        self.assertEqual(describe_delta(d, today=T)[1], "🍎 水果（改成）：没吃水果")

    def test_fractions(self):
        self.assertEqual([dp._frac(x) for x in (0.25, 1 / 3, 0.5, 2 / 3, 0.75, 1, 1.5, 2, 0.4)],
                         ["¼", "⅓", "½", "⅔", "¾", "1", "1½", "2", "0.4"])


# ── the three few-shot sentences, as the model should answer them ──

class TestFewShotExamples(unittest.TestCase):

    def test_leftover_and_simple_yesterday(self):
        """「昨天晚上吃了 2 份剩菜半只鸡半只鸭，微波了 1 份生菜，拍黄瓜 1 根加酱油」"""
        model = {
            "date": "2026-12-14",
            "breakfast": {"op": "keep", "items": []}, "lunch": {"op": "keep", "items": []},
            "dinner": {"op": "replace", "plan": False, "recipes": [], "addon": [], "solo": [],
                       "simple": [{"name": "生菜", "portions": 1, "extras": [], "estimated": False},
                                  {"name": "黄瓜", "portions": 1, "estimated": False,
                                   "extras": [{"name": "酱油", "grams": 5, "estimated": True}]}],
                       "leftover": [{"dish": "鸡", "share": 0.5, "estimated": False,
                                     "items": [{"name": "鸡肉", "grams": 400, "estimated": True}]},
                                    {"dish": "鸭", "share": 0.5, "estimated": False,
                                     "items": [{"name": "鸭肉", "grams": 400, "estimated": True}]}]},
            "snack": {"op": "keep", "items": []},
            "fruits": {"op": "keep", "names": [], "g_each": None},
            "staple": {"op": "keep", "items": []},
        }
        out = normalize_delta(model, today=T, text="昨天晚上吃了 2 份剩菜半只鸡半只鸭，微波了 1 份生菜，拍黄瓜 1 根加酱油")
        self.assertEqual(out, _keep_all(date="2026-12-14", dinner={
            "op": "replace", "plan": False, "recipes": [], "addon": [], "solo": [],
            "simple": [{"name": "生菜", "portions": 1.0, "extras": [], "estimated": False},
                       {"name": "黄瓜", "portions": 1.0, "extras": [_it("酱油", 5.0, True)], "estimated": False}],
            "leftover": [{"dish": "鸡", "share": 0.5, "items": [_it("鸡肉", 400.0, True)], "estimated": False},
                         {"dish": "鸭", "share": 0.5, "items": [_it("鸭肉", 400.0, True)], "estimated": False}],
        }))
        self.assertEqual(describe_delta(out, today=T), [
            "📅 昨天（12-14）",
            "🌙 晚餐（改成）：剩菜 鸡 ½ · 鸭 ½ · 简单菜 生菜 1 份 · 黄瓜 1 份 + 酱油 5 g ❓",
        ])

    def test_lunch_out_plus_snack(self):
        """「午餐外食牛肉面 500 克，又吃了一袋薯片 50 克」"""
        model = {
            "date": None,
            "breakfast": {"op": "keep", "items": []},
            "lunch": {"op": "replace", "items": [{"name": "牛肉面", "grams": 500, "estimated": False}]},
            "dinner": {"op": "keep", "plan": False, "recipes": [], "addon": [], "solo": [],
                       "simple": [], "leftover": []},
            "snack": {"op": "append", "items": [{"name": "薯片", "grams": 50, "estimated": False}]},
            "fruits": {"op": "keep", "names": [], "g_each": None},
            "staple": {"op": "keep", "items": []},
        }
        out = normalize_delta(model, today=T, text="午餐外食牛肉面 500 克，又吃了一袋薯片 50 克")
        self.assertEqual(out, _keep_all(
            lunch={"op": "replace", "items": [_it("牛肉面", 500.0)]},
            snack={"op": "append", "items": [_it("薯片", 50.0)]}))
        self.assertEqual(describe_delta(out, today=T),
                         ["📅 今天（12-15）", "☀️ 午餐（改成）：牛肉面 500 g", "🍪 零食（追加）：薯片 50 g"])

    def test_skip_breakfast_dinner_plan(self):
        """「今天没吃早饭，晚餐按规划」"""
        model = {
            "date": "2026-12-15",
            "breakfast": {"op": "skip", "items": []}, "lunch": {"op": "keep", "items": []},
            "dinner": {"op": "replace", "plan": True, "recipes": [], "addon": [], "solo": [],
                       "simple": [], "leftover": []},
            "snack": {"op": "keep", "items": []},
            "fruits": {"op": "keep", "names": [], "g_each": None},
            "staple": {"op": "keep", "items": []},
        }
        out = normalize_delta(model, today=T, text="今天没吃早饭，晚餐按规划")
        self.assertEqual(out, _keep_all(
            breakfast={"op": "skip", "items": []},
            dinner={"op": "replace", "plan": True, "recipes": [], "addon": [], "solo": [],
                    "simple": [], "leftover": []}))
        self.assertEqual(describe_delta(out, today=T),
                         ["📅 今天（12-15）", "🌅 早餐（没吃）", "🌙 晚餐（改成）：按规划"])


# ── parse_day_delta: prompt contents and the Gemini call shape ──

class TestParseDayDelta(unittest.TestCase):

    def test_prompt_carries_context_and_result_is_normalised(self):
        seen = {}

        def fake(prompt):
            seen["prompt"] = prompt
            return {"date": None, "snack": {"op": "append", "items": [_it("薯片", 50)]}}

        with mock.patch.object(dp, "_call_gemini_json", side_effect=fake):
            out = parse_day_delta("昨晚又吃了一袋薯片 50 克", today=T, known_fruits=["苹果", "蓝莓"],
                                  recent_recipe_names=["红烧鸡"], inventory_names=["干香菇"])
        p = seen["prompt"]
        for needle in ("2026-12-15（周二）", "昨天：2026-12-14（周一）", "明天：2026-12-16（周三）",
                       "苹果、蓝莓", "红烧鸡", "干香菇", "昨晚又吃了一袋薯片 50 克",
                       '"date": "2026-12-14"'):          # few-shot 1 uses the real yesterday
            self.assertIn(needle, p)
        self.assertNotIn("[[", p)                           # every placeholder filled
        # the model said date null, the text says 昨晚 → local fallback kicks in
        self.assertEqual(out["date"], "2026-12-14")
        self.assertEqual(out["snack"], {"op": "append", "items": [_it("薯片", 50.0)]})
        self.assertEqual(out["_warnings"], [])

    def test_empty_lists_render_as_none_marker(self):
        p = dp._build_delta_prompt("x", T, None, [], ["", " "])
        self.assertEqual(p.count("（无）"), 3)

    def test_gemini_call_is_json_mode_without_tools(self):
        """decisions §54: no tools on the free tier; model per CLAUDE.md."""
        fake_resp = mock.Mock(text='```json\n{"date": null}\n```')
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}), \
             mock.patch("google.genai.Client") as client_cls:
            client_cls.return_value.models.generate_content.return_value = fake_resp
            out = parse_day_delta("今天没吃早饭", today=T)
            kwargs = client_cls.return_value.models.generate_content.call_args.kwargs
        self.assertEqual(kwargs["model"], "gemini-flash-lite-latest")
        cfg = kwargs["config"]
        self.assertEqual(cfg.response_mime_type, "application/json")
        self.assertIsNone(getattr(cfg, "tools", None))
        self.assertEqual(out["breakfast"]["op"], "keep")    # the fake answer said nothing about it

    def test_missing_key_raises_runtime_error(self):
        env = {k: v for k, v in dict(__import__("os").environ).items()
               if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
        with mock.patch.dict("os.environ", env, clear=True), \
             mock.patch("dotenv.load_dotenv", return_value=False):
            with self.assertRaises(RuntimeError):
                parse_day_delta("x", today=T)

    def test_old_parser_still_uses_the_shared_call(self):
        with mock.patch.object(dp, "_call_gemini_json", return_value={"snack": {"items": [_it("薯片", 50)]}}):
            out = dp.parse_day_text("又吃了一袋薯片 50 克")
        self.assertEqual(out["snack"], {"mentioned": True, "items": [_it("薯片", 50.0)]})
        self.assertEqual(out["dinner"]["mode"], "unchanged")


if __name__ == "__main__":
    unittest.main()
