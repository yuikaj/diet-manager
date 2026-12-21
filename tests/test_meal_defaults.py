"""utils/meal_defaults — the usual breakfast/lunch, the spoken-component table and
「在常规基础上改」 (decisions §66). Pure: no DB, no streamlit, no network."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import meal_defaults as md  # noqa: E402
from utils.meal_defaults import (  # noqa: E402
    BFST_INGS, LUNCH_INGS, default_ings, describe_vs_default, diff_vs_default,
    modify_meal, resolve_remove,
)


def _ing(name, amount, **extra):
    return {"name": name, "amount": float(amount), "unit": "g", "intake_ratio": 1.0, **extra}


class TestTables(unittest.TestCase):
    def test_engine_re_exports_the_same_objects(self):
        from views.nutrition.engine import _BFST_DETAIL, _BFST_INGS, _LUNCH_DETAIL, _LUNCH_INGS
        self.assertIs(_BFST_INGS, BFST_INGS)
        self.assertIs(_LUNCH_INGS, LUNCH_INGS)
        self.assertIs(_BFST_DETAIL, md.BFST_DETAIL)
        self.assertIs(_LUNCH_DETAIL, md.LUNCH_DETAIL)

    def test_every_component_name_is_in_its_list(self):
        for comps, ings in ((md.BFST_COMPONENTS, BFST_INGS), (md.LUNCH_COMPONENTS, LUNCH_INGS)):
            names = {i["name"] for i in ings}
            for k, lst in comps.items():
                self.assertTrue(set(lst) <= names, (k, lst))
        # and every alias points at a real component
        for meal, table in md._ALIASES.items():
            comps = md.BFST_COMPONENTS if meal == "breakfast" else md.LUNCH_COMPONENTS
            self.assertTrue(set(table.values()) <= set(comps), meal)

    def test_default_ings_is_a_copy(self):
        d = default_ings("breakfast")
        self.assertEqual(d, BFST_INGS)
        d[0]["amount"] = 999
        self.assertNotEqual(BFST_INGS[0]["amount"], 999)


class TestResolveRemove(unittest.TestCase):
    def r(self, word, meal="breakfast"):
        return resolve_remove(meal, word, default_ings(meal))

    def test_ingredient_name_exact(self):
        self.assertEqual(self.r("鸡蛋"), ["鸡蛋"])
        self.assertEqual(self.r("黑咖啡"), ["黑咖啡"])          # the one line, not the component
        self.assertEqual(self.r("牛奶"), ["牛奶"])

    def test_component_and_aliases(self):
        self.assertEqual(self.r("咖啡"), ["黑咖啡", "牛奶"])    # 欧蕾: coffee takes the milk
        self.assertEqual(self.r("拿铁"), ["黑咖啡", "牛奶"])
        self.assertEqual(self.r("欧蕾"), ["黑咖啡", "牛奶"])
        self.assertEqual(len(self.r("粥")), 10)
        self.assertEqual(len(self.r("杂粮粥")), 10)
        self.assertEqual(self.r("蛋"), ["鸡蛋"])
        self.assertEqual(self.r("水煮蛋"), ["鸡蛋"])
        self.assertEqual(self.r("坚果", "lunch"), ["混合坚果"])
        self.assertEqual(self.r("可可", "lunch"), ["牛奶", "可可粉"])

    def test_containment_fallback(self):
        self.assertEqual(self.r("煮的鸡蛋"), ["鸡蛋"])
        self.assertEqual(self.r("燕麦"), ["钢切燕麦"])          # first containing ingredient

    def test_unknown_and_blank(self):
        self.assertEqual(self.r("火星菜"), [])
        self.assertEqual(self.r(""), [])
        self.assertEqual(self.r("  "), [])

    def test_against_a_custom_base(self):
        base = [_ing("包子", 160), _ing("豆浆", 250)]
        self.assertEqual(resolve_remove("breakfast", "豆浆", base), ["豆浆"])
        self.assertEqual(resolve_remove("breakfast", "鸡蛋", base), [])   # not in this base
        self.assertEqual(resolve_remove("breakfast", "咖啡", base), [])


class TestModifyMeal(unittest.TestCase):
    def test_remove_then_add(self):
        ings, removed, un = modify_meal("breakfast", None, ["鸡蛋"], [_ing("盐水鸭", 100)])
        self.assertEqual(removed, ["鸡蛋"])
        self.assertEqual(un, [])
        self.assertEqual([i["name"] for i in ings][-3:], ["牛奶", "黑咖啡", "盐水鸭"])
        self.assertEqual(len(ings), 13)

    def test_add_same_name_replaces(self):
        ings, _, _ = modify_meal("breakfast", None, [], [_ing("鸡蛋", 110, estimated=True)])
        eggs = [i for i in ings if i["name"] == "鸡蛋"]
        self.assertEqual(eggs, [_ing("鸡蛋", 110, estimated=True)])
        self.assertEqual(len(ings), 13)

    def test_unmatched_collected(self):
        ings, removed, un = modify_meal("breakfast", None, ["火星菜", "咖啡"], [])
        self.assertEqual(un, ["火星菜"])
        self.assertEqual(removed, ["黑咖啡", "牛奶"])
        self.assertEqual(len(ings), 11)

    def test_inputs_not_mutated(self):
        base = [_ing("包子", 160)]
        add = [_ing("鸡蛋", 55)]
        modify_meal("breakfast", base, ["包子"], add)
        self.assertEqual(base, [_ing("包子", 160)])
        self.assertEqual(add, [_ing("鸡蛋", 55)])

    def test_remove_all(self):
        ings, removed, _ = modify_meal("lunch", None, ["可可", "坚果"], [])
        self.assertEqual(ings, [])
        self.assertEqual(sorted(removed), sorted(["牛奶", "可可粉", "混合坚果"]))


class TestAuditFixes(unittest.TestCase):
    """§67: compound remove words, duplicate adds, malformed items."""

    def test_compound_remove_words_are_split(self):
        ings, removed, un = modify_meal("breakfast", None, ["粥和鸡蛋"], [])
        self.assertEqual(un, [])
        self.assertEqual(len(removed), 11)
        self.assertEqual([i["name"] for i in ings], ["牛奶", "黑咖啡"])
        ings, removed, un = modify_meal("breakfast", None, ["鸡蛋、咖啡", "火星菜跟牛奶"], [])
        self.assertEqual(sorted(removed), sorted(["鸡蛋", "黑咖啡", "牛奶"]))
        self.assertEqual(un, ["火星菜"])

    def test_two_same_name_adds_sum(self):
        ings, _, _ = modify_meal("breakfast", None, [], [_ing("鸡蛋", 55, estimated=True), _ing("鸡蛋", 55)])
        eggs = [i for i in ings if i["name"] == "鸡蛋"]
        self.assertEqual((eggs[0]["amount"], eggs[0].get("estimated")), (110.0, True))
        self.assertEqual(len(ings), 13)
        ings, _, _ = modify_meal("breakfast", None, [], [_ing("盐水鸭", 50), _ing("盐水鸭", 50)])
        self.assertEqual([i for i in ings if i["name"] == "盐水鸭"][0]["amount"], 100.0)

    def test_malformed_items_do_not_crash_the_diff(self):
        self.assertIsNone(describe_vs_default("breakfast", [{"amount": 60}, None, "x"]))
        ings = default_ings("breakfast") + [{"amount": 60}]
        self.assertEqual(describe_vs_default("breakfast", ings), "常规")
        ings, _, _ = modify_meal("breakfast", [{"amount": 1}] + default_ings("breakfast"), ["鸡蛋"], [])
        self.assertEqual(len(ings), 12)


class TestDiffVsDefault(unittest.TestCase):
    def test_exact_default_is_plain(self):
        self.assertEqual(describe_vs_default("breakfast", default_ings("breakfast")), "常规")
        self.assertEqual(diff_vs_default("lunch", default_ings("lunch")),
                         {"removed": [], "added": [], "changed": []})

    def test_minus_plus_and_changed(self):
        ings, _, _ = modify_meal("breakfast", None, ["鸡蛋"], [_ing("盐水鸭", 100)])
        self.assertEqual(describe_vs_default("breakfast", ings), "常规 − 鸡蛋 + 盐水鸭 100 g")
        ings, _, _ = modify_meal("breakfast", None, [], [_ing("鸡蛋", 110)])
        self.assertEqual(describe_vs_default("breakfast", ings), "常规 改 鸡蛋 110 g")

    def test_whole_components_fold(self):
        ings, _, _ = modify_meal("breakfast", None, ["咖啡"], [])
        self.assertEqual(diff_vs_default("breakfast", ings)["removed"], ["咖啡"])
        ings, _, _ = modify_meal("breakfast", None, ["黑咖啡"], [])
        self.assertEqual(diff_vs_default("breakfast", ings)["removed"], ["黑咖啡"])
        ings, _, _ = modify_meal("breakfast", None, ["粥"], [])
        self.assertIsNone(diff_vs_default("breakfast", ings))     # 3 of 13 left: not 常规±

    def test_something_else_entirely_is_none(self):
        self.assertIsNone(describe_vs_default("breakfast", [_ing("包子", 160), _ing("豆浆", 250)]))
        self.assertIsNone(describe_vs_default("lunch", [_ing("牛肉面", 500)]))
        self.assertIsNone(describe_vs_default("breakfast", []))

    def test_alias_spelling_still_counts_as_present(self):
        from utils.inventory_state import canonical
        ings = default_ings("lunch")
        # whatever canonical() folds, the diff must compare through it
        self.assertEqual(canonical(ings[0]["name"]), canonical("牛奶"))
        self.assertEqual(describe_vs_default("lunch", ings), "常规")


if __name__ == "__main__":
    unittest.main()
