"""End-to-end routing checks with streamlit.testing.v1.AppTest (decisions §59).

NOT picked up by `unittest discover -s tests` on purpose (file name has no
`test_` prefix): it renders every page against data/diet.db. Run it on a
project copy / worktree whose data/diet.db is a sqlite3 Connection.backup()
snapshot, never on the production checkout:

    .venv/bin/python -m unittest tests.apptest_routing

How pages are selected: AppTest.switch_page() only accepts script *files*,
and our pages are callables, so we set the private `_page_hash` to
calc_md5(<url_path>) — exactly what st.Page computes for its _script_hash —
before run(). The default page is served at "/" (url_path ""), so for it
set nothing: calc_md5("log") now selects the /log alias page, which hops
to "/" on every run (decisions §64; apptest_log.py relies on this too).
"""
import unittest
from pathlib import Path
from unittest import mock

from streamlit.testing.v1 import AppTest
from streamlit.util import calc_md5

APP = str(Path(__file__).resolve().parent.parent / "app.py")
SLUGS = ["log", "tonight", "inventory", "recipes", "wishlist",
         "shopping", "plan", "nutrition", "settings"]
TIMEOUT = 60


def _at() -> AppTest:
    return AppTest.from_file(APP, default_timeout=TIMEOUT)


def _go(at: AppTest, slug: str) -> AppTest:
    at._page_hash = calc_md5(slug)
    return at.run()


def _titles(at: AppTest):
    return [t.value for t in at.title]


def _ss(at: AppTest, key: str):
    try:
        return at.session_state[key]
    except Exception:
        return None


class RenderEveryPage(unittest.TestCase):
    def test_all_pages_render_without_exception(self):
        for slug in SLUGS:
            with self.subTest(slug=slug):
                at = _go(_at(), slug)
                self.assertEqual([e.value for e in at.exception], [])
                self.assertTrue(_titles(at), slug)
                # our own 8 page links, drawn under the brand block. Count only
                # them: the brand block itself has more elements when the
                # gitignored assets/mimi photos are present than when they are not.
                links = [e for e in at.sidebar if type(e).__name__ == "UnknownElement"]
                self.assertEqual(len(links), 9)


class OldDeepLinkRedirect(unittest.TestCase):
    def test_page_param_redirects_and_keeps_log(self):
        from utils.day_parser import normalize_parsed
        fake = normalize_parsed({"breakfast": {
            "mode": "eaten_out", "items": [{"name": "牛肉饼", "grams": 150}]}})
        with mock.patch("utils.day_parser.parse_day_text", return_value=fake) as m:
            at = _at()
            at.query_params["page"] = "nutrition"
            at.query_params["log"] = "早餐外食 牛肉饼"
            at.run()
        self.assertEqual([e.value for e in at.exception], [])
        self.assertIn("📊 营养分析", _titles(at))
        self.assertEqual(m.call_count, 1)
        self.assertIn("牛肉饼", _ss(at, "fd_bfst_custom_txt") or "")
        # both params consumed: refresh must not re-trigger (decisions §50)
        self.assertEqual(dict(at.query_params), {})


class FdMirrorAcrossPages(unittest.TestCase):
    def test_dinner_solo_text_survives_a_detour(self):
        at = _go(_at(), "nutrition")
        ta = [t for t in at.text_area if t.key == "fd_dinner_solo_txt"]
        self.assertEqual(len(ta), 1)
        ta[0].input("牛肉面 500 g").run()
        _go(at, "inventory")       # page change GCs fd_* widget state
        _go(at, "nutrition")
        ta = [t for t in at.text_area if t.key == "fd_dinner_solo_txt"]
        self.assertEqual(ta[0].value, "牛肉面 500 g")
        self.assertEqual(_ss(at, "fd_dinner_solo_txt"), "牛肉面 500 g")


class RecipesToNutritionHop(unittest.TestCase):
    def test_button_lands_on_nutrition(self):
        at = _go(_at(), "recipes")
        btn = [b for b in at.button if "食材营养库" in b.label]
        self.assertEqual(len(btn), 1)
        btn[0].click().run()
        self.assertEqual([e.value for e in at.exception], [])
        self.assertIn("📊 营养分析", _titles(at))
        self.assertIsNone(_ss(at, "_nav_pending"))


if __name__ == "__main__":
    unittest.main()
