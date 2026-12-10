"""「🗣️ 一句话记一天」: the pure half of utils/day_parser.py (decisions §53).

normalize_parsed() and plan_prefill() take parsed JSON in and hand fd_* values
out; nothing here calls Gemini or streamlit. These pin down (a) the snack
section's fallbacks for parses that predate it, (b) what the three kinds of
snack sentence prefill, and (c) the three worked examples from the §53 report,
which had been checked by hand but never written down as tests.

    .venv/bin/python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.day_parser import STAPLE_NONE, STAPLE_RICE, normalize_parsed, plan_prefill


def _it(name, grams=None, estimated=True):
    d = {"name": name, "estimated": estimated}
    if grams is not None:
        d["grams"] = grams
    return d


# Shape of the form before any prefill — mirrors fullday._DAYLOG_FORM_DEFAULTS.
_FORM = {
    "fd_bfst_skip": False, "fd_bfst_custom_txt": "",
    "fd_lunch_skip": False, "fd_lunch_custom_txt": "",
    "fd_fruits": ["苹果", "香蕉", "蓝莓"], "fd_fruit_g": 65,
    "fd_dinner_addons_txt": "", "fd_dinner_solo_txt": "", "fd_snack_txt": "",
    "fd_staple_choice": STAPLE_RICE,
}

_UNCHANGED = {"breakfast": {"mode": "unchanged"}, "lunch": {"mode": "unchanged"},
              "fruit": {"mentioned": False, "items": []},
              "dinner": {"mode": "unchanged"}}


def _joined(diff):
    return "\n".join(diff)


# ── normalize_parsed: snack fallbacks ─────────────────────────

class TestNormalizeSnack(unittest.TestCase):

    def test_missing_snack_section_means_not_mentioned(self):
        """A parse from before the section existed must still normalise."""
        out = normalize_parsed(dict(_UNCHANGED))
        self.assertEqual(out["snack"], {"mentioned": False, "items": []})

    def test_null_snack_means_not_mentioned(self):
        out = normalize_parsed(dict(_UNCHANGED, snack=None))
        self.assertEqual(out["snack"], {"mentioned": False, "items": []})

    def test_snack_items_imply_mentioned(self):
        out = normalize_parsed(dict(_UNCHANGED, snack={"items": [_it("薯片", 50, False)]}))
        self.assertTrue(out["snack"]["mentioned"])
        self.assertEqual(out["snack"]["items"],
                         [{"name": "薯片", "grams": 50.0, "estimated": False}])

    def test_snack_item_without_grams_is_kept_and_flagged(self):
        out = normalize_parsed(dict(_UNCHANGED, snack={"mentioned": True, "items": [_it("饼干")]}))
        self.assertEqual(out["snack"]["items"], [{"name": "饼干", "grams": None, "estimated": True}])

    def test_every_section_present(self):
        out = normalize_parsed({})
        self.assertEqual(set(out), {"breakfast", "lunch", "fruit", "dinner", "snack"})
        for sec in ("breakfast", "lunch", "dinner"):
            self.assertEqual(out[sec]["mode"], "unchanged")


# ── plan_prefill: snacks ──────────────────────────────────────

class TestPrefillSnack(unittest.TestCase):

    def test_snack_only(self):
        """「又吃了一袋薯片 50 克和一杯奶茶 500 克」 with nothing else said."""
        parsed = normalize_parsed(dict(_UNCHANGED, snack={
            "mentioned": True,
            "items": [_it("薯片", 50, False), _it("奶茶", 500, False)]}))
        values, diff = plan_prefill(parsed, _FORM)
        self.assertEqual(values, {"fd_snack_txt": "薯片 50 g\n奶茶 500 g"})
        self.assertEqual(len(diff), 1)
        self.assertTrue(diff[0].startswith("零食："))
        self.assertIn("薯片 50 g、奶茶 500 g", diff[0])
        self.assertNotIn("估算", diff[0])        # user gave the grams

    def test_dinner_plan_plus_snack(self):
        """「晚餐按规划，又吃了一袋薯片」: dinner stays plan, chips go to snack,
        and the two dinner boxes are left alone."""
        parsed = normalize_parsed(dict(
            _UNCHANGED,
            dinner={"mode": "plan", "items": [], "shared_pot": False, "staple": "unchanged"},
            snack={"mentioned": True, "items": [_it("薯片", 50, True)]}))
        current = dict(_FORM, fd_dinner_solo_txt="牛肉面 500 g")
        values, diff = plan_prefill(parsed, current)
        self.assertEqual(values, {"fd_snack_txt": "薯片 50 g"})
        self.assertNotIn("fd_dinner_solo_txt", values)
        self.assertNotIn("fd_dinner_addons_txt", values)
        self.assertTrue(any(l.startswith("晚餐：按今日规划") for l in diff))
        snack_line = [l for l in diff if l.startswith("零食：")][0]
        self.assertIn("薯片 50 g（估算）", snack_line)
        self.assertIn("（空） →", snack_line)

    def test_snack_not_mentioned_leaves_box_alone(self):
        parsed = normalize_parsed(dict(_UNCHANGED, fruit={"mentioned": True, "items": [{"name": "苹果"}]}))
        current = dict(_FORM, fd_snack_txt="瓜子 30 g")
        values, diff = plan_prefill(parsed, current)
        self.assertNotIn("fd_snack_txt", values)
        self.assertFalse(any(l.startswith("零食：") for l in diff))

    def test_snack_without_grams_is_called_out_not_filled(self):
        parsed = normalize_parsed(dict(_UNCHANGED, snack={
            "mentioned": True, "items": [_it("薯片", 50, False), _it("饼干")]}))
        values, diff = plan_prefill(parsed, _FORM)
        self.assertEqual(values["fd_snack_txt"], "薯片 50 g")
        self.assertTrue(any("饼干" in l and "没解析出克数" in l for l in diff))

    def test_snack_diff_shows_previous_box_content(self):
        parsed = normalize_parsed(dict(_UNCHANGED, snack={
            "mentioned": True, "items": [_it("薯片", 50, False)]}))
        values, diff = plan_prefill(parsed, dict(_FORM, fd_snack_txt="瓜子 30 g\n杏仁 20 g"))
        self.assertIn("瓜子 30 g、杏仁 20 g → 薯片 50 g", diff[0])

    def test_explicit_no_snack_clears_box(self):
        parsed = normalize_parsed(dict(_UNCHANGED, snack={"mentioned": True, "items": []}))
        values, diff = plan_prefill(parsed, dict(_FORM, fd_snack_txt="瓜子 30 g"))
        self.assertEqual(values, {"fd_snack_txt": ""})
        self.assertIn("没吃零食", diff[0])

    def test_legacy_parse_without_snack_key(self):
        """plan_prefill on a dict that never went through normalize_parsed and
        has no snack key (e.g. an old pinned fixture) must not raise."""
        parsed = {"breakfast": {"mode": "unchanged", "items": []},
                  "lunch": {"mode": "unchanged", "items": []},
                  "fruit": {"mentioned": False, "items": []},
                  "dinner": {"mode": "plan", "items": [], "shared_pot": False, "staple": "unchanged"}}
        values, diff = plan_prefill(parsed, _FORM)
        self.assertEqual(values, {})
        self.assertEqual(len(diff), 1)


# ── The three §53 worked examples ─────────────────────────────

class TestPrefillSection53Examples(unittest.TestCase):

    def test_eaten_out_breakfast_default_lunch_fruit_eaten_out_dinner(self):
        """「早餐外食，一个牛肉饼和一杯豆浆；午餐 default；水果苹果和蓝莓；
        晚餐外食，一碗牛腩面」"""
        parsed = normalize_parsed({
            "breakfast": {"mode": "eaten_out",
                          "items": [_it("牛肉饼", 150), _it("豆浆", 250)]},
            "lunch": {"mode": "default", "items": []},
            "fruit": {"mentioned": True, "items": [{"name": "苹果"}, {"name": "蓝莓"}]},
            "dinner": {"mode": "eaten_out", "items": [_it("牛腩面", 500)],
                       "shared_pot": False, "staple": "unchanged"},
        })
        values, diff = plan_prefill(parsed, _FORM)
        self.assertEqual(values, {
            "fd_bfst_skip": False, "fd_bfst_custom_txt": "牛肉饼 150 g\n豆浆 250 g",
            "fd_lunch_skip": False, "fd_lunch_custom_txt": "",
            "fd_fruits": ["苹果", "蓝莓"],
            "fd_dinner_solo_txt": "牛腩面 500 g",
        })
        # not touched: fruit grams (none given), addons, staple, snack
        for k in ("fd_fruit_g", "fd_dinner_addons_txt", "fd_staple_choice", "fd_snack_txt"):
            self.assertNotIn(k, values)
        joined = _joined(diff)
        self.assertIn("早餐：常规 → 外食：牛肉饼 150 g（估算）、豆浆 250 g（估算）", joined)
        self.assertIn("午餐：常规（未变）", joined)
        self.assertIn("水果：苹果、香蕉、蓝莓 → 苹果、蓝莓", joined)
        self.assertIn("晚餐：外食 牛腩面 500 g（估算）（按每人份计，不 ÷2；原外食栏：（空））", joined)

    def test_fruit_only(self):
        """「水果是香蕉和草莓，各 80 克」 — fruit list and grams, nothing else."""
        parsed = normalize_parsed(dict(_UNCHANGED, fruit={
            "mentioned": True,
            "items": [{"name": "香蕉", "grams": 80}, {"name": "草莓", "grams": 80}]}))
        values, diff = plan_prefill(parsed, _FORM)
        self.assertEqual(values, {"fd_fruits": ["香蕉", "草莓"], "fd_fruit_g": 80})
        self.assertEqual(diff, ["水果：苹果、香蕉、蓝莓 → 香蕉、草莓，每种 80 g"])

    def test_fruit_grams_are_clamped_to_widget_range(self):
        parsed = normalize_parsed(dict(_UNCHANGED, fruit={
            "mentioned": True, "items": [{"name": "西瓜", "grams": 400}]}))
        values, _ = plan_prefill(parsed, _FORM)
        self.assertEqual(values["fd_fruit_g"], 200)

    def test_dinner_skipped_no_staple(self):
        """「晚餐没吃，不吃主食」 — both dinner boxes cleared, staple → 不吃主食,
        plan_rids deliberately left alone (the diff says to clear 今日规划 by hand)."""
        parsed = normalize_parsed(dict(_UNCHANGED, dinner={
            "mode": "skip", "items": [], "shared_pot": False, "staple": "none"}))
        current = dict(_FORM, fd_dinner_addons_txt="莴笋 100 g", fd_dinner_solo_txt="牛肉面 500 g")
        values, diff = plan_prefill(parsed, current)
        self.assertEqual(values, {
            "fd_dinner_addons_txt": "", "fd_dinner_solo_txt": "",
            "fd_staple_choice": STAPLE_NONE,
        })
        joined = _joined(diff)
        self.assertIn("晚餐：未吃", joined)
        self.assertIn("今日规划", joined)
        self.assertIn(f"主食：{STAPLE_RICE} → {STAPLE_NONE}", joined)

    def test_shared_pot_goes_to_addons(self):
        parsed = normalize_parsed(dict(_UNCHANGED, dinner={
            "mode": "custom", "items": [_it("火锅", 1200)], "shared_pot": True, "staple": "rice"}))
        values, diff = plan_prefill(parsed, _FORM)
        self.assertEqual(values, {"fd_dinner_addons_txt": "火锅 1200 g"})
        self.assertIn("会 ÷2", _joined(diff))
        self.assertIn(f"主食：{STAPLE_RICE}（未变）", _joined(diff))


if __name__ == "__main__":
    unittest.main()
