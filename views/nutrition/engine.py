"""Nutrition engine: the single gram pipeline (`recipe_ings_for_two`), DRI targets
(`_dri`), free-text ingredient parsing, and the full-day arithmetic.
`compute_fullday()` is pure (explicit inputs); `compute_fullday_silent()` is the
session-state adapter on top of it (decisions §33b/§40b/§44).

Tests patch names on THIS module (`views.nutrition.engine.get_ingredients`,
`.get_supplements`, `.calc_nutrition_with_breakdown`)."""
import re
from typing import Optional

import streamlit as st

from datetime import datetime

from db.inventory import get_all_inventory
from db.recipes import get_ingredients, get_recipe
from utils.day_merge import expand_leftovers, expand_simple, stored_extra_buckets
from utils.nutrition_lookup import calc_nutrition_with_breakdown

from .settings import (
    _DRI, _MACRO_KCAL_PER_G, _SATFAT_ENERGY_LIMIT,
    get_kcal_target, get_macro_split, get_supplements,
)
from .state import restore_fd_state


def _dri() -> dict:
    """DRI targets derived from the user's calorie goal and body weight.

    The three macros come from the configured energy split, so they always add
    up to exactly the calorie target. The FDA label values can't be used as-is:
    they assume 60/29/10 (carb/fat/protein), which both overshoots carbs and
    badly undershoots protein for anyone active.

    Vitamins, minerals and the sodium ceiling are absolute amounts and don't
    scale with how much you eat.
    """
    d = dict(_DRI)
    kcal = get_kcal_target()
    d["kcal"] = kcal
    for k, pct in get_macro_split().items():
        d[k] = kcal * (pct / 100.0) / _MACRO_KCAL_PER_G[k]
    d["satfat"] = kcal * _SATFAT_ENERGY_LIMIT / 9.0   # ceiling, not a goal
    return d


# Share of the daily protein target that dinner is expected to cover. Defined
# here and imported by 今日规划 — while each page kept its own copy, they scored
# the same meal against unrelated targets.
_DINNER_PROTEIN_SHARE = (0.35, 0.45)


def _protein_target() -> tuple:
    """(min, max) dinner protein for ONE person, as a slice of the daily target.

    This used to be (weight_a + weight_b) × 1.2–1.5 — a whole-day figure for two
    people derived from body weight — while the bar rendered a few lines below it
    already used _dri()["protein"] (energy-share based). At the current settings
    those two read 72–90 g and 106 g, so a 95 g/人 dinner was called 充裕 by the
    line and shown at 89% by the bar on the same screen.
    """
    daily_1p = _dri()["protein"]
    lo, hi = _DINNER_PROTEIN_SHARE
    return daily_1p * lo, daily_1p * hi


def _parse_placeholder(text: str) -> list:
    """Parse free-form text into ingredient dicts.
    Accepted format (one per line):  食材名  数量  [单位]
    """
    result = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r'^(.+?)\s+([\d.]+)\s*([a-zA-Z一-鿿]+)?', line)
        if not m:
            continue
        name = m.group(1).strip()
        try:
            amount = float(m.group(2))
        except ValueError:
            continue
        unit = (m.group(3) or "g").strip()
        result.append({"name": name, "amount": amount, "unit": unit, "intake_ratio": 1.0})
    return result


def _unparsed_lines(text: str) -> list:
    """Lines _parse_placeholder will silently drop.

    It needs a number to work with, so 「牛肉面 一大碗」 and 「牛肉面500g」 (no
    space) both vanish without a trace. Worth showing: these boxes are the only
    way to record a restaurant meal, and a dropped line means the whole meal is
    logged as zero calories.
    """
    out = []
    for line in (text or "").strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.match(r'^(.+?)\s+([\d.]+)\s*([a-zA-Z一-鿿]+)?', line):
            out.append(line)
    return out


def _warn_unparsed(*pairs) -> None:
    """Caption any lines the given free-text widgets will drop. pairs: (标签, key)."""
    for label, key in pairs:
        if dropped := _unparsed_lines(st.session_state.get(key, "")):
            st.caption(f"　⚠️ {label}有 {len(dropped)} 行读不出数量，会被忽略："
                       f"`{'` `'.join(dropped)}` —— 格式是 `名称 数量 单位`")


def recipe_ings_for_two(recipe_id: str, recipe: Optional[dict] = None) -> list:
    """A recipe's ingredients as *cooked-for-two* amounts, ready for calc_nutrition.

    The single source of truth for the gram pipeline. Callers still divide the
    resulting nutrition by 2 to get a per-person figure:

        每人摄入 = amount × serving_ratio × (condiment_ratio if 调料 else 1) ÷ 2

    Three knobs, each with a distinct job:
      serving_ratio   — per recipe: how much of the pot this meal actually eats
                        (a 4-serving 红烧肉 stretched over two dinners → 0.5)
      condiment_ratio — per recipe: how much of the seasoning is really ingested
                        (you don't drink all the braising soy sauce)
      ÷ 2             — two people share it

    Deliberately ignores `ingredients.intake_ratio`. That column predates
    `recipes.condiment_ratio` (migration step 1 vs step 4) and expresses the same
    idea per-ingredient; multiplying both discounts the seasoning twice. It is
    kept at 1.0 everywhere and no longer read.
    """
    if recipe is None:
        recipe = get_recipe(recipe_id) or {}
    cond_r    = float(recipe.get("condiment_ratio") or 1.0)
    serving_r = float(recipe.get("serving_ratio")   or 1.0)
    return [
        {
            "name":         ing["name"],
            "amount":       float(ing.get("amount") or 0) * serving_r,
            "unit":         ing.get("unit", "g"),
            "intake_ratio": cond_r if ing.get("is_condiment") else 1.0,
        }
        for ing in get_ingredients(recipe_id)
    ]


# Short alias used inside this module.
_recipe_ings = recipe_ings_for_two

# Per-person fixed nutrition — default breakfast (PRD estimate)
# Default breakfast/lunch as real ingredient lists rather than a hardcoded
# nutrient dict. The old dict was a rough PRD-era estimate and its micronutrients
# were badly wrong — vitA 60µg against an actual ~640µg (南瓜+红薯 are dense
# β-carotene sources) and magnesium 80mg against ~270mg (火麻仁 alone is
# 700mg/100g). That single dict was the main reason 维A/镁 looked permanently
# deficient on the DRI heatmap. Going through lookup_ingredient() instead means
# these track the ingredient database as it improves, and show up in 食材明细.
_BFST_INGS = [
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
_BFST_DETAIL = [
    "杂粮粥：干杂豆 35g · 钢切燕麦 25g · 三色藜麦 15g · 南瓜 40g · 块茎 40g（白芯红薯/紫薯/山药轮换，按各 13g 计）"
    " · 奇亚籽 7.5g · 火麻仁 7.5g · 燕麦麸皮 10g",
    "水煮鸡蛋（大）1 个 ~60g",
    "欧蕾：黑咖啡 240ml + 2% 超滤牛奶 150ml",
]

_LUNCH_INGS = [
    {"name": "牛奶",       "amount": 300, "unit": "g", "intake_ratio": 1.0},
    {"name": "可可粉",     "amount": 10,  "unit": "g", "intake_ratio": 1.0},
    {"name": "混合坚果",   "amount": 10,  "unit": "g", "intake_ratio": 1.0},
]
_LUNCH_DETAIL = [
    "高蛋白可可饮：2% 超滤牛奶 300ml + 未碱化可可粉 10g",
    "混合坚果 10g",
]

_NUTR_KEYS = [
    "kcal", "protein", "fat", "carbs", "sodium", "fiber",
    "vitc", "iron", "calcium", "potassium", "vitd", "vita", "magnesium", "zinc",
    # Fat breakdown. `fat_detailed` is not a nutrient — it's how many grams of
    # the total fat came from ingredients that actually have a breakdown, so the
    # UI can say how complete the saturated-fat figure is instead of implying
    # it covers the whole meal.
    "satfat", "monofat", "polyfat", "fat_detailed",
]


def _add_nutr(*sources) -> dict:
    """Sum nutrition dicts / MealNutrition objects into a plain dict."""
    total = {k: 0.0 for k in _NUTR_KEYS}
    for src in sources:
        for k in _NUTR_KEYS:
            v = src.get(k) if isinstance(src, dict) else getattr(src, k, 0.0)
            total[k] += float(v or 0)
    return total


def compute_fullday_silent() -> dict:
    """Full-day nutrition from the live 备餐控制台 widgets.

    A thin adapter: it reads session state, then hands explicit values to
    compute_fullday(). Anything that needs to score a day it isn't currently
    holding in widgets — the 单日详情 editor, a backfill — calls compute_fullday()
    directly, so there is exactly one implementation of the arithmetic.
    """
    restore_fd_state()   # the控制台 widgets may have been GC'd by a page switch

    bfst_skip         = st.session_state.get("fd_bfst_skip", False)
    bfst_custom_txt   = st.session_state.get("fd_bfst_custom_txt", "").strip()
    lunch_skip        = st.session_state.get("fd_lunch_skip", False)
    lunch_custom_txt  = st.session_state.get("fd_lunch_custom_txt", "").strip()
    staple_choice     = st.session_state.get("fd_staple_choice", "🍚 白米饭")
    staple_g          = int(st.session_state.get("fd_staple_g", 100))
    staple_custom_txt = st.session_state.get("fd_staple_custom_txt", "").strip()
    dinner_addons_txt = st.session_state.get("fd_dinner_addons_txt", "").strip()
    dinner_solo_txt   = st.session_state.get("fd_dinner_solo_txt", "").strip()
    snack_txt         = st.session_state.get("fd_snack_txt", "").strip()

    staple_ings = []
    if staple_choice == "🍚 白米饭":
        staple_ings = [{"name": "米饭", "amount": float(staple_g), "unit": "g",
                        "intake_ratio": 1.0}]
    elif staple_choice == "✏️ 自定义" and staple_custom_txt:
        staple_ings = _parse_placeholder(staple_custom_txt)

    # 简单菜 / 剩菜 logged for today through 「随时记一笔」 live only in the
    # stored row (no widget holds them), so they are read back here: every
    # whole-row save that goes through this adapter would otherwise compute a
    # total without them while save_daily_log(None) keeps their entries.
    simple_ings, leftover_ings = stored_extra_ings(datetime.now().strftime("%Y-%m-%d"))

    return compute_fullday(
        bfst_skip=bfst_skip,
        bfst_custom_ings=_parse_placeholder(bfst_custom_txt) if bfst_custom_txt else None,
        lunch_skip=lunch_skip,
        lunch_custom_ings=_parse_placeholder(lunch_custom_txt) if lunch_custom_txt else None,
        fruits=list(st.session_state.get("fd_fruits", [])),
        fruit_g=int(st.session_state.get("fd_fruit_g", 65)),
        rids=list(st.session_state.get("plan_rids", [])),
        # 「✏️ 临时占位菜」from 今日规划 — cooked for two like the dishes, so it
        # joins dinner_ings and is halved with them.
        plan_ph=list(st.session_state.get("plan_ph", [])),
        addon_ings=_parse_placeholder(dinner_addons_txt) if dinner_addons_txt else [],
        solo_ings=_parse_placeholder(dinner_solo_txt) if dinner_solo_txt else [],
        snack_ings=_parse_placeholder(snack_txt) if snack_txt else [],
        staple_ings=staple_ings,
        simple_ings=simple_ings,
        leftover_ings=leftover_ings,
    )


def stored_extra_ings(date: str) -> tuple:
    """The 简单菜 / 剩菜 stored for `date`, already expanded to per-person
    ingredients: (simple_ings, leftover_ings) for compute_fullday.

    One helper so the three whole-row save paths (今日规划, 全日营养 保存,
    单日详情 编辑) expand them identically — through the inventory's
    portion_weight_g and recipe_ings_for_two, the same two gram sources
    everything else uses (§33b/§34).
    """
    raw_simple, raw_left = stored_extra_buckets(date)
    if not raw_simple and not raw_left:
        return [], []
    return (expand_simple(raw_simple, get_all_inventory()) if raw_simple else [],
            expand_leftovers(raw_left, recipe_ings_for_two) if raw_left else [])


def compute_fullday(*, bfst_skip=False, bfst_custom_ings=None,
                    lunch_skip=False, lunch_custom_ings=None,
                    fruits=None, fruit_g=65, rids=None, plan_ph=None,
                    addon_ings=None, solo_ings=None, staple_ings=None,
                    snack_ings=None, simple_ings=None, leftover_ings=None) -> dict:
    """The arithmetic, on explicit inputs — no session state, no widgets.

    custom_ings=None means "ate the usual"; an empty list means the same. Pass
    skip=True for a meal that did not happen.

    snack_ings is the fifth bucket: 零食 / 加餐 eaten outside the four meals
    (a bag of chips after dinner, afternoon tea, 夜宵). Same shape and same
    rule as solo_ings — per person, never halved — but kept apart from dinner
    so that neither the dinner row nor the PDF's dinner figure absorbs it.

    simple_ings / leftover_ings are the 「随时记一笔」 buckets, ALREADY expanded
    to per-person ingredients by utils.day_merge (expand_simple /
    expand_leftovers): 简单菜 is portion_weight_g × 份, 剩菜 is a cooked-for-two
    recipe × share. Per person, never halved here — a leftover's share has
    done the dividing. Omit both and the result is field-for-field what it
    was before they existed.
    """
    zero = {k: 0.0 for k in _NUTR_KEYS}
    # Ingredients no tier could price. Every branch below throws away the
    # breakdown, so without collecting this an unknown food is added as a
    # confident 0 with nothing on screen to say so — and 外食 is, by
    # construction, made of foods the ingredient library has never seen.
    missing: list = []

    def _calc(ings):
        n, _ = calc_nutrition_with_breakdown(ings)
        missing.extend(m for m in (n.missing or []) if m not in missing)
        return n

    sel_fruits  = list(fruits or [])
    rids        = list(rids or [])
    plan_ph     = list(plan_ph or [])
    addon_ings  = list(addon_ings or [])
    # Dinner eaten alone or out: already a single portion, so it must NOT be
    # halved the way a shared pot is. Putting a restaurant meal in addon_ings
    # would silently record half of it.
    solo_ings   = list(solo_ings or [])
    snack_ings  = list(snack_ings or [])
    simple_ings   = list(simple_ings or [])
    leftover_ings = list(leftover_ings or [])
    staple_ings = list(staple_ings or [])
    bfst_custom_ings  = list(bfst_custom_ings or [])
    lunch_custom_ings = list(lunch_custom_ings or [])

    # ── Breakfast ─────────────────────────────────────────────
    if bfst_skip:
        bfst_n, bfst_names = dict(zero), []
    elif bfst_custom_ings:
        bn = _calc(bfst_custom_ings)
        bfst_n     = {k: getattr(bn, k, 0.0) for k in _NUTR_KEYS}
        bfst_names = [i["name"] for i in bfst_custom_ings]
    else:
        bn = _calc(_BFST_INGS)
        bfst_n     = {k: getattr(bn, k, 0.0) for k in _NUTR_KEYS}
        bfst_names = [i["name"] for i in _BFST_INGS]

    # ── Lunch ─────────────────────────────────────────────────
    if lunch_skip:
        lunch_n, lunch_names = dict(zero), []
    elif lunch_custom_ings:
        ln = _calc(lunch_custom_ings)
        lunch_n     = {k: getattr(ln, k, 0.0) for k in _NUTR_KEYS}
        lunch_names = [i["name"] for i in lunch_custom_ings]
    else:
        ln = _calc(_LUNCH_INGS)
        lunch_n     = {k: getattr(ln, k, 0.0) for k in _NUTR_KEYS}
        lunch_names = [i["name"] for i in _LUNCH_INGS]

    # ── Fruit ─────────────────────────────────────────────────
    fruit_n = dict(zero)
    if sel_fruits:
        fruit_ings = [{"name": f, "amount": float(fruit_g), "unit": "g", "intake_ratio": 1.0}
                      for f in sel_fruits]
        fn = _calc(fruit_ings)
        fruit_n = {k: getattr(fn, k, 0.0) for k in _NUTR_KEYS}

    # ── Dinner (÷2 per person, then ×serving_ratio) ──────────
    dinner_n, dinner_names = dict(zero), []
    if rids or addon_ings or plan_ph:
        dinner_ings = []
        if plan_ph:
            dinner_ings.extend(plan_ph)
            dinner_names.extend([i["name"] for i in plan_ph if i.get("name")])
        if rids:
            for rid in rids:
                r = get_recipe(rid)
                if r is None:
                    continue
                dinner_ings.extend(_recipe_ings(rid, r))
                dinner_names.extend(
                    ing["name"] for ing in get_ingredients(rid)
                    if not ing.get("is_condiment")
                )

        if addon_ings:
            dinner_ings.extend(addon_ings)
            dinner_names.extend([i["name"] for i in addon_ings])

        if dinner_ings:
            dn = _calc(dinner_ings)
            dinner_n = {k: getattr(dn, k, 0.0) / 2.0 for k in _NUTR_KEYS}

    # ── Dinner staple (per person, not ÷2) ───────────────────
    solo_n, solo_names = dict(zero), []
    if solo_ings:
        so = _calc(solo_ings)
        solo_n     = {k: getattr(so, k, 0.0) for k in _NUTR_KEYS}
        solo_names = [i["name"] for i in solo_ings]

    staple_n, staple_names = dict(zero), []
    if staple_ings:
        sn = _calc(staple_ings)
        staple_n     = {k: getattr(sn, k, 0.0) for k in _NUTR_KEYS}
        staple_names = [i["name"] for i in staple_ings]

    # ── Snacks (per person, not ÷2; nothing to do with dinner) ──
    snack_n, snack_names = dict(zero), []
    if snack_ings:
        kn = _calc(snack_ings)
        snack_n     = {k: getattr(kn, k, 0.0) for k in _NUTR_KEYS}
        snack_names = [i["name"] for i in snack_ings]

    # ── 简单菜 / 剩菜 (per person, not ÷2; see docstring) ─────
    simple_n, simple_names = dict(zero), []
    if simple_ings:
        sm = _calc(simple_ings)
        simple_n     = {k: getattr(sm, k, 0.0) for k in _NUTR_KEYS}
        simple_names = [i["name"] for i in simple_ings]

    leftover_n, leftover_names = dict(zero), []
    if leftover_ings:
        lf = _calc(leftover_ings)
        leftover_n     = {k: getattr(lf, k, 0.0) for k in _NUTR_KEYS}
        leftover_names = [i["name"] for i in leftover_ings]

    total    = _add_nutr(bfst_n, fruit_n, lunch_n, dinner_n, solo_n, staple_n, snack_n,
                         simple_n, leftover_n)
    # Daily supplements land on top of everything eaten (see get_supplements).
    supp = get_supplements()
    for k, v in supp.items():
        if k in total:
            total[k] = total[k] + float(v or 0)
    snapshot = list(dict.fromkeys(bfst_names + sel_fruits + lunch_names
                                  + dinner_names + solo_names + staple_names
                                  + snack_names + simple_names + leftover_names))

    return {
        "total": total, "supplements": supp, "bfst": bfst_n, "fruit": fruit_n,
        "lunch": lunch_n, "dinner": dinner_n, "solo": solo_n, "staple": staple_n,
        "snack": snack_n, "simple": simple_n, "leftover": leftover_n,
        "bfst_skip": bfst_skip, "lunch_skip": lunch_skip,
        "bfst_custom_ings": bfst_custom_ings, "lunch_custom_ings": lunch_custom_ings,
        "staple_ings": staple_ings, "solo_ings": solo_ings, "snack_ings": snack_ings,
        "simple_ings": simple_ings, "leftover_ings": leftover_ings,
        "addon_ings": addon_ings, "plan_ph": plan_ph,
        # Names that priced at zero because no tier knew them. Surfaced by the
        # callers rather than swallowed — see _calc above.
        "missing": missing,
        "snapshot": snapshot, "rids": rids,
        # Carried in the result so save_daily_log() records the fruit that this
        # total was actually computed from. Reading the widgets again at save
        # time let a fruit changed after 计算 land in the log while its calories
        # did not — the stored total and the stored fruit list disagreed.
        "fruits": sel_fruits, "fruit_g": fruit_g,
    }


def get_pdf_nutrition_dict(fd: dict = None) -> dict:
    """Build the nutr dict expected by `generate_daily_menu_pdf`.

    Without `fd`, pulls live session state via `compute_fullday_silent` —
    meaning whatever staple / fruit / dinner-addon settings the user has set
    (on either the plan page's control center or the 全日营养 tab) flow
    straight through. Pass an `fd` you already computed when the same numbers
    also go elsewhere (the print button logs the day from them), so the PDF
    and the record cannot disagree.
    """
    if fd is None:
        fd = compute_fullday_silent()
    t  = fd["total"]
    return {
        "breakfast_kcal":    fd["bfst"]["kcal"] + fd["lunch"]["kcal"] + fd["fruit"]["kcal"],
        "breakfast_protein": fd["bfst"]["protein"] + fd["lunch"]["protein"] + fd["fruit"]["protein"],
        "lunch_kcal":        0,   # combined into breakfast row in PDF layout
        "lunch_protein":     0,
        # Deliberately without fd["snack"], fd["simple"] or fd["leftover"]: the
        # PDF is a menu of tonight's dishes, and 零食 / 简单菜 / 剩菜 are not
        # that. All three still reach the total_* rows below through t.
        "dinner_kcal":       fd["dinner"]["kcal"]    + fd["solo"]["kcal"]    + fd["staple"]["kcal"],
        "dinner_protein":    fd["dinner"]["protein"] + fd["solo"]["protein"] + fd["staple"]["protein"],
        "total_kcal":        t["kcal"],
        "total_protein":     t["protein"],
        "total_fat":         t["fat"],
        "total_carbs":       t["carbs"],
        "total_sodium":      t["sodium"],
        "total_fiber":       t["fiber"],
        "total_calcium":     t["calcium"],
        "total_iron":        t["iron"],
        "total_vitc":        t["vitc"],
        "total_potassium":   t["potassium"],
        "total_vitd":        t["vitd"],
        "total_vita":        t["vita"],
        "total_magnesium":   t["magnesium"],
        "total_zinc":        t["zinc"],
    }
