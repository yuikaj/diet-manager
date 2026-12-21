"""常规早餐 / 午餐：食材清单、口语组件表，以及「在常规基础上改」的纯函数。

The two fixed meals used to live as constants inside views/nutrition/engine.py.
They moved here so that utils/day_merge.py — which must stay free of streamlit
(decisions §44/§61) — can resolve 「早餐没吃鸡蛋，加了盐水鸭 100g」 against the
usual list without importing the engine (engine imports day_merge, so the other
direction would be a cycle). engine.py re-exports them under the old names;
nothing that reads ``_BFST_INGS`` had to change.

No streamlit, no DB, no network. Only ``utils.inventory_state.canonical`` for
name folding, same as day_merge.
"""
from __future__ import annotations

import re
from typing import Optional

from utils.inventory_state import canonical

# ── 常规清单 ───────────────────────────────────────────────────
# Breakfast / lunch are priced through lookup_ingredient() on these lists, not
# a hand-written nutrient dict. The old dict was a rough PRD-era estimate and
# its micronutrients were badly wrong — vitA 60µg against an actual ~640µg
# (南瓜+红薯 are dense β-carotene sources) and magnesium 80mg against ~270mg
# (火麻仁 alone is 700mg/100g). That single dict was the main reason 维A/镁
# looked permanently deficient on the DRI heatmap.
BFST_INGS = [
    {"name": "干杂豆",   "amount": 35,  "unit": "g", "intake_ratio": 1.0},
    {"name": "钢切燕麦", "amount": 25,  "unit": "g", "intake_ratio": 1.0},
    {"name": "三色藜麦", "amount": 15,  "unit": "g", "intake_ratio": 1.0},
    {"name": "南瓜",     "amount": 40,  "unit": "g", "intake_ratio": 1.0},
    # The second tuber rotates day to day, so it is carried as a third of each
    # rather than as whichever one got written down. This is deliberately wrong
    # on any single day and right across the week — the opposite trade from the
    # old fixed 红薯 40g, which was wrong every day.
    #
    # None of the three is an orange-fleshed sweet potato, and 维A is the whole
    # reason that matters: the 709 µg/100g on 红薯 is β-carotene, which the
    # white-fleshed variety eaten here does not have, the purple one colours with
    # anthocyanin instead, and 山药 carries 7. Writing 红薯 40g credited ~280 µg
    # of 维A a day that was never eaten. What remains comes from 南瓜, 鸡蛋 and —
    # mostly, by sheer volume — the fortified milk.
    {"name": "白芯红薯",   "amount": 13, "unit": "g", "intake_ratio": 1.0},
    {"name": "夏威夷紫薯", "amount": 13, "unit": "g", "intake_ratio": 1.0},
    {"name": "山药",       "amount": 13, "unit": "g", "intake_ratio": 1.0},
    {"name": "奇亚籽",   "amount": 7.5, "unit": "g", "intake_ratio": 1.0},
    {"name": "火麻仁",   "amount": 7.5, "unit": "g", "intake_ratio": 1.0},
    {"name": "燕麦麸皮", "amount": 10,  "unit": "g", "intake_ratio": 1.0},
    {"name": "鸡蛋",     "amount": 60,  "unit": "g", "intake_ratio": 1.0},
    {"name": "牛奶",     "amount": 150, "unit": "g", "intake_ratio": 1.0},
    {"name": "黑咖啡",   "amount": 240, "unit": "g", "intake_ratio": 1.0},
]
BFST_DETAIL = [
    "杂粮粥：干杂豆 35g · 钢切燕麦 25g · 三色藜麦 15g · 南瓜 40g · 块茎 40g（白芯红薯/紫薯/山药轮换，按各 13g 计）"
    " · 奇亚籽 7.5g · 火麻仁 7.5g · 燕麦麸皮 10g",
    "水煮鸡蛋（大）1 个 ~60g",
    "欧蕾：黑咖啡 240ml + 2% 超滤牛奶 150ml",
]

LUNCH_INGS = [
    {"name": "牛奶",       "amount": 300, "unit": "g", "intake_ratio": 1.0},
    {"name": "可可粉",     "amount": 10,  "unit": "g", "intake_ratio": 1.0},
    {"name": "混合坚果",   "amount": 10,  "unit": "g", "intake_ratio": 1.0},
]
LUNCH_DETAIL = [
    "高蛋白可可饮：2% 超滤牛奶 300ml + 未碱化可可粉 10g",
    "混合坚果 10g",
]

# ── 口语组件 ───────────────────────────────────────────────────
# What a sentence calls one thing is several ingredients above. 「没吃鸡蛋」
# is one line; 「没喝粥」 is ten; 「没喝咖啡」 is two, because the coffee is
# always a 欧蕾 — black coffee + milk — and is never drunk black (user's
# decision, 2026-12-21). Keys are the display names; order is largest-first so
# that a diff against the default can fold ten missing lines back into 「杂粮粥」
# before it looks at the singles.
BFST_COMPONENTS = {
    "杂粮粥": ["干杂豆", "钢切燕麦", "三色藜麦", "南瓜", "白芯红薯", "夏威夷紫薯", "山药",
             "奇亚籽", "火麻仁", "燕麦麸皮"],
    "咖啡":   ["黑咖啡", "牛奶"],
    "鸡蛋":   ["鸡蛋"],
    "牛奶":   ["牛奶"],
}
LUNCH_COMPONENTS = {
    "可可饮": ["牛奶", "可可粉"],
    "坚果":   ["混合坚果"],
    "牛奶":   ["牛奶"],
}
# Spoken variants → component key. Ingredient names themselves (黑咖啡, 可可粉)
# are matched directly against the list and deliberately NOT aliased to a
# component, so 「没喝黑咖啡」 removes one line and 「没喝咖啡」 removes two.
_ALIASES = {
    "breakfast": {
        "粥": "杂粮粥", "燕麦粥": "杂粮粥", "杂豆粥": "杂粮粥", "豆粥": "杂粮粥", "八宝粥": "杂粮粥",
        "蛋": "鸡蛋", "水煮蛋": "鸡蛋", "煮蛋": "鸡蛋", "煮鸡蛋": "鸡蛋", "白煮蛋": "鸡蛋",
        "水煮鸡蛋": "鸡蛋", "鸡蛋 1 个": "鸡蛋",
        "拿铁": "咖啡", "欧蕾": "咖啡", "奶咖": "咖啡", "咖啡牛奶": "咖啡", "牛奶咖啡": "咖啡",
        "奶": "牛奶",
    },
    "lunch": {
        "可可": "可可饮", "牛奶可可": "可可饮", "可可奶": "可可饮", "高蛋白可可": "可可饮",
        "高蛋白可可饮": "可可饮", "可可牛奶": "可可饮",
        "混合坚果": "坚果", "坚果仁": "坚果", "一把坚果": "坚果",
        "奶": "牛奶",
    },
}
_MEALS = {
    "breakfast": (BFST_INGS, BFST_COMPONENTS),
    "lunch":     (LUNCH_INGS, LUNCH_COMPONENTS),
}
MEAL_ZH = {"breakfast": "早餐", "lunch": "午餐"}


def default_ings(meal: str) -> list:
    """A fresh copy of the usual list for ``meal`` ("breakfast" | "lunch")."""
    return [dict(i) for i in _MEALS[meal][0]]


def _components(meal: str) -> dict:
    return _MEALS[meal][1]


def resolve_remove(meal: str, word: str, base: list) -> list:
    """One spoken word → the names in ``base`` it stands for (base's own spelling).

    Order: alias table → component key → an ingredient of ``base`` with the
    same canonical name → a component key that contains / is contained in the
    word → likewise for ingredient names. Returns [] when nothing matches; the
    caller turns that into a note rather than guessing.
    """
    w = (word or "").strip()
    if not w:
        return []
    comps = _components(meal)
    base_names = [i["name"] for i in base]
    base_by_canon = {}
    for n in base_names:
        base_by_canon.setdefault(canonical(n), n)

    def _in_base(names) -> list:
        return [base_by_canon[canonical(n)] for n in names if canonical(n) in base_by_canon]

    key = _ALIASES.get(meal, {}).get(w)
    if key is None and w in comps:
        key = w
    if key is not None:
        hit = _in_base(comps[key])
        if hit:
            return hit
    if canonical(w) in base_by_canon:
        return [base_by_canon[canonical(w)]]
    for k, names in comps.items():
        if len(w) >= 2 and (k in w or w in k):
            hit = _in_base(names)
            if hit:
                return hit
    for n in base_names:
        if len(w) >= 2 and (n in w or w in n):
            return [n]
    return []


# 「粥和鸡蛋」「鸡蛋、咖啡」: one remove entry naming two things. Split before
# resolving, or containment matching keeps whichever half it meets first.
_SPLIT = re.compile(r"\s*(?:和|跟|与|及|、|,|，|\+)\s*")


def _split_words(words) -> list:
    out = []
    for w in words or []:
        for part in _SPLIT.split(str(w or "")):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def _sum_same(add: list) -> list:
    """Two 「鸡蛋 55 g」 lines in one `add` are one 110 g line: same-name entries
    add up here, then the replace rule in modify_meal applies once."""
    out: list = []
    for item in add or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        c = canonical(item["name"])
        for k, prev in enumerate(out):
            if canonical(prev["name"]) == c:
                merged = dict(prev)
                merged["amount"] = float(prev.get("amount") or 0) + float(item.get("amount") or 0)
                if item.get("estimated"):
                    merged["estimated"] = True
                out[k] = merged
                break
        else:
            out.append(dict(item))
    return out


def modify_meal(meal: str, base: Optional[list], remove: list, add: list) -> tuple:
    """「在常规（或当前清单）基础上改」: drop what ``remove`` names, then merge ``add``.

    ``base`` None/[] means the usual list. ``add`` items are engine-shaped
    ingredients ({name, amount, unit, intake_ratio[, estimated]}); one whose
    canonical name is already in the list *replaces* that line (「鸡蛋吃了两个」
    → 鸡蛋 110 g, not 60 + 110), otherwise it is appended.

    Returns ``(ings, removed_names, unmatched_words)``. Never mutates inputs.
    """
    ings = [dict(i) for i in (base or default_ings(meal)) if isinstance(i, dict) and i.get("name")]
    start = list(ings)          # resolve every word against the list as it was:
    removed: list = []          # 「咖啡」 then 「牛奶」 is not an unmatched 牛奶
    unmatched: list = []
    for w in _split_words(remove):
        names = resolve_remove(meal, w, start)
        if not names:
            unmatched.append(str(w).strip())
            continue
        for n in names:
            if n not in removed:
                removed.append(n)
        ings = [i for i in ings if i["name"] not in names]
    for item in _sum_same(add):
        c = canonical(item["name"])
        for k, i in enumerate(ings):
            if canonical(i["name"]) == c:
                ings[k] = dict(item)
                break
        else:
            ings.append(dict(item))
    return ings, removed, unmatched


def _fmt_g(x) -> str:
    try:
        return f"{float(x):g}"
    except (TypeError, ValueError):
        return str(x)


def diff_vs_default(meal: str, ings: list) -> Optional[dict]:
    """How a stored custom list differs from the usual one, for display.

    Returns ``{"removed": [names-or-components], "added": [ing], "changed":
    [ing]}`` or None when the list is not 「常规±几样」 — fewer than half of the
    usual ingredients are present — in which case the caller should show the
    whole list as it does today. Whole components fold back into their name
    (ten missing porridge lines → 「杂粮粥」, 黑咖啡+牛奶 → 「咖啡」).
    """
    default = _MEALS[meal][0]
    comps = _components(meal)
    ings = [i for i in (ings or []) if isinstance(i, dict) and i.get("name")]
    cur = {}
    for i in ings:
        cur.setdefault(canonical(i["name"]), i)
    present = [d for d in default if canonical(d["name"]) in cur]
    if len(present) * 2 < len(default):
        return None
    removed_names = [d["name"] for d in default if canonical(d["name"]) not in cur]
    changed = []
    for d in present:
        i = cur[canonical(d["name"])]
        if abs(float(i.get("amount", 0)) - float(d["amount"])) > 0.01:
            changed.append(i)
    default_canon = {canonical(d["name"]) for d in default}
    added = [i for i in ings if canonical(i["name"]) not in default_canon]
    # fold whole components, then list in the order the usual list has them
    # (鸡蛋 before 咖啡, as on the plate), not component-table order
    pos = {d["name"]: k for k, d in enumerate(default)}
    removed: list = []
    left = list(removed_names)
    for k, names in comps.items():
        if len(names) > 1 and all(n in left for n in names):
            removed.append((min(pos[n] for n in names), k))
            left = [n for n in left if n not in names]
    removed += [(pos[n], n) for n in left]
    removed = [name for _, name in sorted(removed)]
    return {"removed": removed, "added": added, "changed": changed}


def describe_vs_default(meal: str, ings: list) -> Optional[str]:
    """「常规 − 鸡蛋 + 盐水鸭 100 g」-style string, or None (show the full list)."""
    d = diff_vs_default(meal, ings)
    if d is None:
        return None
    parts = []
    if d["removed"]:
        parts.append("− " + "、".join(d["removed"]))
    if d["changed"]:
        parts.append("改 " + "、".join(f"{i['name']} {_fmt_g(i['amount'])} g" for i in d["changed"]))
    if d["added"]:
        parts.append("+ " + "、".join(f"{i['name']} {_fmt_g(i['amount'])} g" for i in d["added"]))
    return "常规 " + " ".join(parts) if parts else "常规"
