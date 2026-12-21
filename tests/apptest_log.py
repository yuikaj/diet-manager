"""AppTest suite for 「📝 饮食记录」 (/log) — decisions §63/§64.

Deliberately NOT named test_*.py: it reads and writes data/diet.db of the
folder it runs in, so run it only on a snapshot copy of the project:

    .venv/bin/python -m unittest tests.apptest_log

Gemini is stubbed at utils.day_parser._call_gemini_json (the delta parser)
and views.log._ai_query_nutrition (the ⚡ AI fill), so nothing goes online.
"""
import json
import sqlite3
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parent.parent / "app.py")
DB = Path(__file__).resolve().parent.parent / "data" / "diet.db"
TODAY = date.today().isoformat()


def _at() -> AppTest:
    # 饮食记录 is the default page, so no _page_hash: calc_md5("log") would select
    # the /log alias page, which hops to "/" on every run and loses widget
    # interactions along the way (decisions §64).
    return AppTest.from_file(APP, default_timeout=180)


def _db():
    c = sqlite3.connect(str(DB))
    c.row_factory = sqlite3.Row
    return c


def _btn(at, key):
    return [b for b in at.button if b.key == key]


def _reset_today():
    """Make the suite re-runnable on the same snapshot: every case assumes
    「today」 has no row and the stub ingredient 测试零食甲 is not in the cache.
    Deletes only what the tests themselves create (§67)."""
    with _db() as c:
        c.execute("delete from daily_logs where date=?", (TODAY,))
        c.execute("delete from nutrition_cache where ingredient_name like '测试%'")
        c.commit()
    lj = DB.parent / "local_nutrition.json"
    if lj.exists():
        data = json.loads(lj.read_text(encoding="utf-8") or "{}")
        gone = [k for k in data if str(k).startswith("测试")]
        if gone:
            for k in gone:
                data.pop(k)
            lj.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class _Reset(unittest.TestCase):
    def setUp(self):
        _reset_today()


def _qty_item():
    with _db() as c:
        r = c.execute("select name, quantity from inventory where item_type='quantity' "
                      "and quantity>=2 order by quantity desc limit 1").fetchone()
    return r["name"], float(r["quantity"])


class LogPageFlow(_Reset):
    """One sentence → card → 记上 → row/blob/stock/流水; a second sentence appends."""

    def test_1_parse_confirm_append(self):
        item, qty = _qty_item()
        raw1 = {"date": None,
                "lunch": {"op": "replace", "items": [{"name": "牛肉面", "grams": 500, "estimated": False}]},
                "snack": {"op": "append", "items": [{"name": "薯片", "grams": 50, "estimated": False}]},
                "dinner": {"op": "append", "plan": False, "recipes": [], "addon": [], "solo": [],
                           "simple": [{"name": item, "portions": 1.0, "extras": [], "estimated": False}],
                           "leftover": []}}
        at = _at(); at.run()
        self.assertEqual([e.value for e in at.exception], [])
        self.assertTrue(any("饮食记录" in t.value for t in at.title))

        with patch("utils.day_parser._call_gemini_json", return_value=raw1):
            at.text_area(key="log_txt").set_value("午餐外食牛肉面 500 克，又吃了一袋薯片 50 克，微波了 1 份" + item)
            at.button(key="log_parse").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        self.assertTrue(_btn(at, "log_ok"), "confirm card missing")
        md = " ".join(m.value for m in at.markdown)
        self.assertTrue("牛肉面" in md and "薯片" in md and item in md)
        caps = " ".join(c.value for c in at.caption)
        self.assertIn("会扣库存", caps)

        with _db() as c:
            before = c.execute("select count(*) from inventory_log").fetchone()[0]
        at.button(key="log_ok").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        with _db() as c:
            log = c.execute("select * from daily_logs where date=?", (TODAY,)).fetchone()
            newq = c.execute("select quantity from inventory where name=?", (item,)).fetchone()[0]
            after = c.execute("select count(*) from inventory_log").fetchone()[0]
            last = c.execute("select reason, note, delta from inventory_log "
                             "order by created_at desc limit 1").fetchone()
        self.assertIsNotNone(log)
        lunch = json.loads(log["lunch"]); blob = json.loads(log["dinner_placeholder"])
        self.assertEqual(lunch["mode"], "custom")
        self.assertEqual(lunch["custom"][0]["name"], "牛肉面")
        self.assertEqual([i["name"] for i in blob["snack_ings"]], ["薯片"])
        self.assertTrue(blob["simple_ings"][0]["deducted"])
        self.assertGreater(float(log["total_kcal"] or 0), 0)
        self.assertEqual(float(newq), qty - 1)
        self.assertEqual(after, before + 1)
        self.assertEqual((last["reason"], last["note"], last["delta"]), ("cook", "简单菜", -1.0))
        self.assertTrue(any("已记到" in s.value for s in at.success))

        # second sentence: snack appends, lunch kept, no second deduction
        raw2 = {"date": None, "snack": {"op": "append",
                                        "items": [{"name": "坚果", "grams": 20, "estimated": True}]}}
        with patch("utils.day_parser._call_gemini_json", return_value=raw2):
            at.text_area(key="log_txt").set_value("饭后吃了一小把坚果")
            at.button(key="log_parse").click().run()
        caps = " ".join(c.value for c in at.caption)
        self.assertNotIn("会扣库存", caps)
        self.assertIn("已有记录", caps)
        at.button(key="log_ok").click().run()
        with _db() as c:
            log = c.execute("select * from daily_logs where date=?", (TODAY,)).fetchone()
            q2 = c.execute("select quantity from inventory where name=?", (item,)).fetchone()[0]
            n2 = c.execute("select count(*) from inventory_log").fetchone()[0]
        blob = json.loads(log["dinner_placeholder"])
        self.assertEqual([i["name"] for i in blob["snack_ings"]], ["薯片", "坚果"])
        self.assertEqual(json.loads(log["lunch"])["custom"][0]["name"], "牛肉面")
        self.assertTrue(blob["simple_ings"][0]["deducted"])
        self.assertEqual(float(q2), qty - 1)
        self.assertEqual(n2, after)

    def test_2_deeplink_and_cancel(self):
        raw = {"date": None, "snack": {"op": "append",
                                       "items": [{"name": "坚果", "grams": 20, "estimated": True}]}}
        at = _at()
        with patch("utils.day_parser._call_gemini_json", return_value=raw):
            at.query_params["t"] = "饭后吃了一小把坚果"
            at.run()
        self.assertTrue(_btn(at, "log_ok"))
        self.assertNotIn("t", at.query_params)
        at.button(key="log_cancel").click().run()
        self.assertFalse(_btn(at, "log_ok"))
        self.assertEqual([e.value for e in at.exception], [])

    def test_5_home_tile_hops_to_inventory(self):
        at = _at(); at.run()
        self.assertEqual(len(_btn(at, "tile_inventory")), 1)
        at.button(key="tile_inventory").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        self.assertTrue(any("库存" in t.value for t in at.title), [t.value for t in at.title])

    def test_3_parse_error_is_visible(self):
        at = _at(); at.run()
        with patch("utils.day_parser._call_gemini_json", side_effect=RuntimeError("quota")):
            at.text_area(key="log_txt").set_value("x")
            at.button(key="log_parse").click().run()
        self.assertTrue(any("解析失败" in e.value for e in at.error))

    def test_4_ai_fill_on_card_recomputes_before_confirm(self):
        raw = {"date": None, "snack": {"op": "append",
                                       "items": [{"name": "测试零食甲", "grams": 100, "estimated": False}]}}
        at = _at(); at.run()
        with patch("utils.day_parser._call_gemini_json", return_value=raw):
            at.text_area(key="log_txt").set_value("又吃了测试零食甲 100 克")
            at.button(key="log_parse").click().run()
        p0 = at.session_state["log_pending"]
        self.assertIn("测试零食甲", p0["res"].get("missing") or [])
        kcal0 = p0["res"]["total"]["kcal"]
        self.assertTrue(_btn(at, "log_ai_fill"))

        rows = [{"name": "测试零食甲", "en_name": "test snack", "source_note": "stub",
                 "confidence": "high", "kcal": 500, "protein": 10, "fat": 20, "carbs": 60,
                 "fiber": 2, "sodium": 300}]
        with patch("views.log._ai_query_nutrition", return_value=rows):
            at.button(key="log_ai_fill").click().run()
        self.assertTrue(_btn(at, "log_ai_commit"), [b.key for b in at.button])
        at.button(key="log_ai_commit").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        p1 = at.session_state["log_pending"]
        self.assertNotIn("测试零食甲", p1["res"].get("missing") or [])
        self.assertGreater(p1["res"]["total"]["kcal"], kcal0 + 400)
        self.assertTrue(any("已入库" in s.value for s in at.success))
        self.assertTrue(_btn(at, "log_ok"), "card should still be there to confirm")
        at.button(key="log_ok").click().run()
        with _db() as c:
            log = c.execute("select total_kcal, dinner_placeholder from daily_logs where date=?",
                            (TODAY,)).fetchone()
        blob = json.loads(log["dinner_placeholder"])
        self.assertTrue(any(i["name"] == "测试零食甲" for i in blob["snack_ings"]))
        self.assertGreater(float(log["total_kcal"]), kcal0 + 400)


if __name__ == "__main__":
    unittest.main()


class LogPageModify(_Reset):
    """「早餐没吃鸡蛋，加了 100 克盐水鸭」: modify = 常规 − 鸡蛋 + 盐水鸭, stored as a
    custom list; the card and 「今天到现在」 say it the short way (decisions §66)."""

    def test_6_modify_breakfast_from_usual(self):
        raw = {"date": None,
               "breakfast": {"op": "modify", "items": [], "remove": ["鸡蛋"],
                             "add": [{"name": "盐水鸭", "grams": 100, "estimated": False}]}}
        at = _at(); at.run()
        with patch("utils.day_parser._call_gemini_json", return_value=raw):
            at.text_area(key="log_txt").set_value("早餐没吃鸡蛋，加了 100 克盐水鸭")
            at.button(key="log_parse").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        self.assertTrue(_btn(at, "log_ok"), "confirm card missing")
        md = " ".join(m.value for m in at.markdown)
        self.assertIn("早餐（常规基础上改）：− 鸡蛋 · + 盐水鸭 100 g", md)

        at.button(key="log_ok").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        with _db() as c:
            log = c.execute("select * from daily_logs where date=?", (TODAY,)).fetchone()
        bf = json.loads(log["breakfast"])
        names = [i["name"] for i in bf["custom"]]
        self.assertEqual(bf["mode"], "custom")
        self.assertNotIn("鸡蛋", names)
        self.assertEqual(names[-3:], ["牛奶", "黑咖啡", "盐水鸭"])
        self.assertEqual(len(names), 13)
        # 「今天到现在」 reads it back as 常规±, not as thirteen lines
        md = " ".join(m.value for m in at.markdown)
        self.assertIn("🌅 早餐：常规 − 鸡蛋 + 盐水鸭 100 g", md)

        # second sentence edits the same custom list: coffee takes the milk with it
        raw2 = {"date": None, "breakfast": {"op": "modify", "remove": ["咖啡"], "add": []}}
        with patch("utils.day_parser._call_gemini_json", return_value=raw2):
            at.text_area(key="log_txt").set_value("早上没喝咖啡")
            at.button(key="log_parse").click().run()
        self.assertTrue(_btn(at, "log_ok"))
        at.button(key="log_ok").click().run()
        self.assertEqual([e.value for e in at.exception], [])
        with _db() as c:
            log = c.execute("select * from daily_logs where date=?", (TODAY,)).fetchone()
        names = [i["name"] for i in json.loads(log["breakfast"])["custom"]]
        self.assertEqual(len(names), 11)
        self.assertTrue("黑咖啡" not in names and "牛奶" not in names and "盐水鸭" in names)
        md = " ".join(m.value for m in at.markdown)
        self.assertIn("🌅 早餐：常规 − 鸡蛋、咖啡 + 盐水鸭 100 g", md)


class LogPageSaveFailure(_Reset):
    """§67 (audit H1): a failed row write must not deduct stock twice on retry."""

    def test_7_failed_save_keeps_card_and_retry_does_not_rededuct(self):
        item, qty = _qty_item()
        raw = {"date": None,
               "dinner": {"op": "append", "plan": False, "recipes": [], "addon": [], "solo": [],
                          "simple": [{"name": item, "portions": 1.0, "extras": [], "estimated": False}],
                          "leftover": []}}
        at = _at(); at.run()
        with patch("utils.day_parser._call_gemini_json", return_value=raw):
            at.text_area(key="log_txt").set_value("微波了 1 份" + item)
            at.button(key="log_parse").click().run()
        self.assertTrue(_btn(at, "log_ok"))
        with _db() as c:
            n0 = c.execute("select count(*) from inventory_log").fetchone()[0]

        with patch("views.log.save_daily_log", side_effect=sqlite3.OperationalError("database is locked")):
            at.button(key="log_ok").click().run()
        self.assertEqual([e.value for e in at.exception], [])          # handled, not a traceback
        errs = " ".join(e.value for e in at.error)
        self.assertIn("没写进去", errs)
        self.assertIn("不会再扣", errs)
        self.assertTrue(_btn(at, "log_ok"), "card must stay for the retry")
        with _db() as c:
            q1 = c.execute("select quantity from inventory where name=?", (item,)).fetchone()[0]
            n1 = c.execute("select count(*) from inventory_log").fetchone()[0]
            row = c.execute("select 1 from daily_logs where date=?", (TODAY,)).fetchone()
        self.assertEqual(float(q1), qty - 1)                            # deducted once
        self.assertEqual(n1, n0 + 1)
        self.assertIsNone(row)                                          # and no row yet
        self.assertTrue(at.session_state["log_pending"]["merged"]["simple_ings"][0]["deducted"])

        at.button(key="log_ok").click().run()                           # retry, real save
        self.assertEqual([e.value for e in at.exception], [])
        self.assertFalse(_btn(at, "log_ok"))
        self.assertFalse(any("没写进去" in e.value for e in at.error))
        with _db() as c:
            q2 = c.execute("select quantity from inventory where name=?", (item,)).fetchone()[0]
            n2 = c.execute("select count(*) from inventory_log").fetchone()[0]
            log = c.execute("select dinner_placeholder from daily_logs where date=?", (TODAY,)).fetchone()
        self.assertEqual(float(q2), qty - 1)                            # still once
        self.assertEqual(n2, n0 + 1)
        self.assertTrue(json.loads(log["dinner_placeholder"])["simple_ings"][0]["deducted"])
        self.assertTrue(any("已记到" in s.value for s in at.success))
