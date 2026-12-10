"""Shared readings of the inventory dict — one definition each, on purpose.

"Is this ingredient available?" was implemented three times (今日规划的可做菜过滤、
食愿之书的缺料判断、推荐器的选菜池) and the recommender's copy disagreed with the
other two: it treated the 常备免记量 rows (item_type='boolean', whose `quantity`
is always NULL) as permanently in stock, ignoring their in_stock flag entirely.
Marking 猪肉末 as ⬜ 缺货 hid it from the picker while the recommender kept
suggesting dishes that needed it.

Same class of bug as the three generations of 调料摄入比例: a rule duplicated
across call sites drifts silently. Import from here instead of re-deriving.

"Is this the same ingredient?" lives here too. Recipes and inventory are matched
by name, and 「猪五花」/「五花肉」 or 「西兰花」/「西蓝花」 used to read as 缺料 at
every compare point. `canonical()` folds known aliases (data/ingredient_aliases.json,
{规范名: [别名…]}, 规范名 spelled the way the inventory spells it) onto one name;
every compare point compares `canonical(recipe_name)` against `available_names()`,
which carries both the inventory's own spelling and its canonical form. Do not
re-implement the normalisation in a view.
"""
import json
from pathlib import Path

# A 份 count at or above this reads as "囤了不少" — shown as 🟠 in the inventory
# list and given a mild recommendation boost. One number, two consumers.
HIGH_STOCK_PORTIONS = 4.0

ALIAS_PATH = Path(__file__).resolve().parent.parent / "data" / "ingredient_aliases.json"


def _load_alias_map(path: Path = ALIAS_PATH) -> dict:
    """{alias: 规范名} from the {规范名: [alias, …]} file; {} when it is missing or broken.

    Keys are stored both as written and casefolded so 「Egg」/「egg」 both land.
    A 规范名 is never an alias of something else: the first spelling wins, which
    keeps the map from forming chains.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict = {}
    for canon, aliases in data.items():
        canon = str(canon).strip()
        if not canon or not isinstance(aliases, (list, tuple)):
            continue
        for alias in aliases:
            alias = str(alias).strip()
            if not alias or alias == canon:
                continue
            out.setdefault(alias, canon)
            out.setdefault(alias.casefold(), canon)
    for canon in list(out.values()):
        out.pop(canon, None)  # a 规范名 maps to itself, whatever another entry says
    return out


_ALIASES: dict = _load_alias_map()


def canonical(name) -> str:
    """The inventory's spelling of an ingredient name: trimmed, alias-folded.

    Unknown names come back trimmed but otherwise untouched, so callers can
    always display the recipe's original wording and only *compare* this.
    """
    n = (name or "").strip()
    if not n:
        return n
    return _ALIASES.get(n) or _ALIASES.get(n.casefold()) or n


def same_ingredient(a, b) -> bool:
    """True when two spellings name the same ingredient (「猪五花」 vs 「五花肉」)."""
    return canonical(a) == canonical(b)


def is_available(item: dict) -> bool:
    """True when this inventory row can be cooked with right now.

    Two storage models share the table:
      item_type='quantity' — tracked in 份; available while quantity > 0
      item_type='boolean'  — 常备免记量 (葱, 鸡蛋…); available while in_stock
    A boolean row's `quantity` is NULL, so testing quantity alone silently makes
    every 常备 item look permanently stocked.
    """
    return (item.get("quantity") or 0) > 0 or bool(item.get("in_stock"))


def available_names(inv: dict) -> set:
    """Names of every ingredient currently in stock, across all five categories.

    Each in-stock row contributes its own spelling *and* its canonical name, so
    `canonical(recipe_name) in available_names(inv)` is the one test every
    compare point uses, and a plain `name in …` still hits for exact spellings.
    """
    out: set = set()
    for items in inv.values():
        for item in items:
            if is_available(item):
                name = item["name"]
                out.add(name)
                out.add(canonical(name))
    return out
