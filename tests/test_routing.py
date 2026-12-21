"""Routing table and old-deep-link handling in app.py (decisions §59).

app.py is a Streamlit script, so importing it would run the app. The pure
pieces we care about — PAGE_SPECS, DEFAULT_SLUG and split_deeplink() — are
plain Python by design; this test lifts just those nodes out with `ast` and
executes them in an empty namespace. No Streamlit, no DB, no network.

The AppTest-based end-to-end checks (page switching, fd_* mirror across pages,
the 菜谱库 → 营养分析 hop) live in tests/apptest_routing.py and are run by hand
on a project copy with a snapshot DB.
"""
import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app.py"
RECIPES = ROOT / "views" / "recipes.py"

_WANTED = {"PAGE_SPECS", "DEFAULT_SLUG", "split_deeplink"}
EXPECTED_SLUGS = ["log", "tonight", "inventory", "recipes", "wishlist",
                  "shopping", "plan", "nutrition", "settings"]


def _load_routing_namespace() -> dict:
    tree = ast.parse(APP.read_text(encoding="utf-8"))
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED:
                keep.append(node)
    found = {n.name if isinstance(n, ast.FunctionDef)
             else n.targets[0].id for n in keep}
    assert found == _WANTED, f"app.py is missing {_WANTED - found}"
    ns: dict = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(APP), "exec"), ns)
    return ns


class PagePathInvariant(unittest.TestCase):
    """§64: the default page is served at "" and the /log alias is the only
    st.Page that spells out url_path="log". Two pages on one pathname is a
    StreamlitAPIException at startup — it took the site down for a minute."""

    def test_only_the_alias_names_log_and_the_default_is_empty(self):
        tree = ast.parse(APP.read_text(encoding="utf-8"))
        consts, ifexps = [], []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "Page":
                for kw in node.keywords:
                    if kw.arg != "url_path":
                        continue
                    if isinstance(kw.value, ast.Constant):
                        consts.append(kw.value.value)
                    elif isinstance(kw.value, ast.IfExp):
                        ifexps.append(kw.value)
        self.assertEqual(consts, ["log"])                       # exactly one literal pathname
        self.assertEqual(len(ifexps), 1)                         # the PAGES comprehension
        body = ifexps[0].body
        self.assertTrue(isinstance(body, ast.Constant) and body.value == "")
        ns = _load_routing_namespace()
        self.assertEqual(ns["DEFAULT_SLUG"], "log")              # the alias reuses the default's slug


class RoutingTableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ns = _load_routing_namespace()
        cls.specs = cls.ns["PAGE_SPECS"]
        cls.slugs = [s for s, _t, _i in cls.specs]

    def test_eight_pages_in_sidebar_order(self):
        self.assertEqual(self.slugs, EXPECTED_SLUGS)

    def test_slugs_are_valid_url_paths(self):
        # st.Page(url_path=...) rejects "/" and blanks; keep slugs ASCII so the
        # phone-shortcut URLs stay typeable.
        for slug in self.slugs:
            self.assertRegex(slug, r"^[a-z][a-z0-9_-]*$")
        self.assertEqual(len(set(self.slugs)), len(self.slugs))

    def test_every_page_has_title_and_icon(self):
        for slug, title, icon in self.specs:
            self.assertTrue(title.strip(), slug)
            self.assertTrue(icon.strip(), slug)

    def test_default_is_log(self):
        self.assertEqual(self.ns["DEFAULT_SLUG"], "log")
        self.assertIn(self.ns["DEFAULT_SLUG"], self.slugs)


class SplitDeeplinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ns = _load_routing_namespace()
        cls.split = staticmethod(ns["split_deeplink"])
        cls.slugs = [s for s, _t, _i in ns["PAGE_SPECS"]]

    def test_page_and_extras_are_separated(self):
        slug, extras = self.split(
            {"page": "nutrition", "log": "早餐外食 牛肉饼"}, self.slugs)
        self.assertEqual(slug, "nutrition")
        self.assertEqual(extras, {"log": "早餐外食 牛肉饼"})

    def test_page_key_never_leaks_into_extras(self):
        _slug, extras = self.split({"page": "wishlist"}, self.slugs)
        self.assertNotIn("page", extras)
        self.assertEqual(extras, {})

    def test_unknown_slug_gives_none_but_keeps_extras(self):
        slug, extras = self.split(
            {"page": "nope", "wish": "https://x"}, self.slugs)
        self.assertIsNone(slug)
        self.assertEqual(extras, {"wish": "https://x"})

    def test_no_page_param(self):
        slug, extras = self.split({"log": "x"}, self.slugs)
        self.assertIsNone(slug)
        self.assertEqual(extras, {"log": "x"})

    def test_input_not_mutated(self):
        params = {"page": "plan", "log": "x"}
        self.split(params, self.slugs)
        self.assertEqual(params, {"page": "plan", "log": "x"})


class CrossViewHopContractTests(unittest.TestCase):
    """Views request a hop with st.session_state["_nav_pending"] = <slug>."""

    def test_recipes_hop_uses_a_known_slug(self):
        src = RECIPES.read_text(encoding="utf-8")
        hops = re.findall(r'_nav_pending"\]\s*=\s*"([^"]+)"', src)
        self.assertTrue(hops, "recipes.py no longer requests a hop")
        slugs = [s for s, _t, _i in _load_routing_namespace()["PAGE_SPECS"]]
        for h in hops:
            self.assertIn(h, slugs)

    def test_old_radio_key_is_gone(self):
        for path in [APP, *sorted((ROOT / "views").rglob("*.py"))]:
            self.assertNotIn("_nav_radio", path.read_text(encoding="utf-8"),
                             str(path))


if __name__ == "__main__":
    unittest.main()
