"""Phase 4 / 7: USDA-powered nutrition analysis + full-day tracking."""
import json
import os
import re
from datetime import datetime, timedelta
from typing import Optional

import streamlit as st

import pandas as pd

from db.init_db import get_connection
from db.daily_log import save_daily_log, get_recent_logs, get_recent_logs_full
from db.nutrition import (
    get_all_cached_names, get_cached, invalidate_cache, update_cached_nutrients,
)
from db.recipes import get_ingredients, get_recipe
from utils.cache import get_all_recipes_cached as get_all_recipes
from utils.nutrition_lookup import (
    MealNutrition, NutritionPer100g,
    lookup_ingredient, to_grams, calc_nutrition_with_breakdown,
)

# ── Daily Reference Intake — per person / day ─────────────────
# FDA Daily Values, which are all defined against a 2000 kcal reference diet.
_DRI_REFERENCE_KCAL = 2000.0

# Share of daily energy per macro, editable on the ⚙️ 设置 page. Defaults sit
# inside the AMDR bands (protein 10–35%, fat 20–35%, carbs 45–65%) and are
# weighted toward protein: at a calorie deficit, higher protein preserves lean
# mass. kcal/g: protein 4, fat 9, carbs 4.
_MACRO_DEFAULTS = {"protein": 25.0, "fat": 30.0, "carbs": 45.0}
_MACRO_KCAL_PER_G = {"protein": 4.0, "fat": 9.0, "carbs": 4.0}
_MACRO_KEYS = ("protein", "fat", "carbs")
# AHA guidance: saturated fat under 10% of daily energy (7% for heart health).
_SATFAT_ENERGY_LIMIT = 0.10


def get_macro_split() -> dict:
    """Macro energy shares (%) from user_settings, falling back to defaults."""
    try:
        conn = get_connection()
        rows = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM user_settings WHERE key LIKE 'macro_pct_%'"
        ).fetchall()}
        conn.close()
        split = {k: float(rows.get(f"macro_pct_{k}", _MACRO_DEFAULTS[k])) for k in _MACRO_KEYS}
        return split if abs(sum(split.values()) - 100.0) < 0.5 else dict(_MACRO_DEFAULTS)
    except Exception:
        return dict(_MACRO_DEFAULTS)


def save_macro_split(protein_pct: float, fat_pct: float, carbs_pct: float) -> None:
    conn = get_connection()
    try:
        for k, v in (("protein", protein_pct), ("fat", fat_pct), ("carbs", carbs_pct)):
            conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                         (f"macro_pct_{k}", str(float(v))))
        conn.commit()
    finally:
        conn.close()

_DRI = {
    "kcal":       2000.0,   # kcal — generic default; per-user value comes from
                            # user_settings.target_kcal_per_day via _dri()
    "protein":      50.0,   # g   (overridden by user weight × multiplier)
    "fat":          65.0,   # g   = 29% of 2000 kcal — scaled with the target
    "carbs":       300.0,   # g   = 60% of 2000 kcal — scaled with the target
    "sodium":     2300.0,   # mg  (upper limit — not a target)
    "fiber":        25.0,   # g   (adult female recommendation, not energy-scaled)
    "vitc":         90.0,   # mg
    "iron":         10.0,   # mg
    "calcium":    1000.0,   # mg
    "potassium":  4700.0,   # mg
    "vitd":         15.0,   # µg
    "vita":        800.0,   # µg RAE
    "magnesium":   350.0,   # mg
    "zinc":         10.0,   # mg
}

_SODIUM_WARN_PER_PERSON  = 1500.0   # mg — yellow warning (dinner alone)
_SODIUM_LIMIT_PER_PERSON = 2300.0   # mg — red alert


# ── Helpers ───────────────────────────────────────────────────

_SUPPLEMENTS_KEY = "daily_supplements"


def get_supplements() -> dict:
    """Nutrients taken as a daily supplement, added to every day's total.

    Some nutrients are impractical to hit from food alone (vitamin D especially),
    so without this the DRI bars stay permanently red and stop being informative.
    Stored as {nutrient_key: amount_per_day} in the same units as the DRI table.
    """
    try:
        conn = get_connection()
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           (_SUPPLEMENTS_KEY,)).fetchone()
        conn.close()
        return json.loads(row["value"]) if row and row["value"] else {}
    except Exception:
        return {}


def save_supplements(data: dict) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                     (_SUPPLEMENTS_KEY, json.dumps(data, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()


def get_kcal_target() -> float:
    """Per-person daily calorie target from user_settings.

    `target_kcal_per_day` has existed in the seed data since the beginning but
    nothing ever read it — every DRI bar was scored against the hardcoded 2000,
    so the "% 达标" figure ignored the user's actual target entirely.
    """
    try:
        conn = get_connection()
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           ("target_kcal_per_day",)).fetchone()
        conn.close()
        return float(row["value"]) if row and row["value"] else _DRI["kcal"]
    except Exception:
        return _DRI["kcal"]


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


# ── Display components ────────────────────────────────────────

def _bar(label: str, value: float, dri_1p: float, unit: str,
         warn_over: bool = False, warn_at: float = 0.85) -> None:
    """One nutrient progress bar — value and DRI both per-person.

    warn_over marks a ceiling (钠, 饱和脂肪): lower is better, and the reference
    is a limit rather than a goal. warn_at is where the ⚠️ starts. It defaults to
    0.85 for whole-day figures — sitting at 73% of the saturated-fat ceiling is a
    good day, not a near-miss. The dinner-only bars pass a stricter 0.65, where
    the point is that one meal shouldn't consume two thirds of a daily limit.
    """
    if dri_1p > 0:
        pct      = value / dri_1p
        pct_disp = pct * 100
    else:
        pct = pct_disp = 0.0

    # Order matters: the >1.0 case must be tested first, otherwise >0.65 always
    # matches and 🚨 is unreachable — a hard overshoot looked identical to a mild one.
    if not warn_over:
        warn_icon = ""
    elif pct > 1.0:
        warn_icon = " 🚨"
    elif pct > warn_at:
        warn_icon = " ⚠️"
    else:
        warn_icon = " ✅"   # comfortably under a ceiling is a good result, say so

    # Ceilings and targets read identically otherwise, so 73% of the saturated-fat
    # limit looked like "not enough" rather than "well within".
    if warn_over:
        label = f"{label} ↓"

    bc, vc = st.columns([5, 2])
    bc.progress(min(pct, 1.0), text=f"{label}：**{value:.1f} {unit}**{warn_icon}")
    # "% DRI" is wrong wording for a ceiling — it isn't an intake to reach.
    vc.caption(f"{pct_disp:.0f}% 上限" if warn_over else f"{pct_disp:.0f}% DRI/人")


# Editable nutrient fields: update_cached_nutrients() key → (DB column, label).
_FIX_FIELDS = [
    ("kcal", "kcal_per_100g", "热量 kcal"),      ("protein", "protein_per_100g", "蛋白质 g"),
    ("fat", "fat_per_100g", "脂肪 g"),           ("carbs", "carbs_per_100g", "碳水 g"),
    ("sodium", "sodium_per_100g", "钠 mg"),      ("fiber", "fiber_per_100g", "纤维 g"),
    ("vitc", "vitc_per_100g", "维C mg"),         ("iron", "iron_per_100g", "铁 mg"),
    ("calcium", "calcium_per_100g", "钙 mg"),    ("potassium", "potassium_per_100g", "钾 mg"),
    ("vitd", "vitd_per_100g", "维D µg"),         ("vita", "vita_per_100g", "维A µg"),
    ("magnesium", "magnesium_per_100g", "镁 mg"),("zinc", "zinc_per_100g", "锌 mg"),
    ("satfat", "satfat_per_100g", "饱和脂肪 g"),
    ("monofat", "monofat_per_100g", "单不饱和 g"),
    ("polyfat", "polyfat_per_100g", "多不饱和 g"),
]


def _mirror_to_local(name: str, changed: dict, row) -> None:
    """Persist a hand correction to local_nutrition.json as well as the cache.

    The cache (tier 1) shadows local_nutrition.json (tier 2), so an edit made
    only in the cache looks correct right up until that row is invalidated —
    then the lookup falls back to whatever wrong value tier 2 still holds. That
    is how 淀粉 came to sit at 381 kcal in the cache and 488 in the file.

    The whole row is written, not just the edited fields: a partial entry with
    no kcal is treated as "no data" by the tier-2 guard and would be skipped.
    """
    from utils.nutrition_lookup import upsert_local_entry

    def _get(col):
        try:
            v = row[col]
        except (KeyError, IndexError, TypeError):
            return None
        try:
            import pandas as _pd
            if isinstance(v, float) and _pd.isna(v):
                return None
        except Exception:
            pass
        return v

    nutrients = {key: _get(col) for col, key in _COL_TO_KEY.items() if key != "en_name"}
    nutrients.update({k: v for k, v in changed.items() if k != "en_name"})
    if nutrients.get("kcal") is None:
        return   # nothing worth mirroring yet — tier 2 would skip it anyway
    en = changed.get("en_name", _get("en_name"))
    try:
        upsert_local_entry(name, nutrients, en_name=en, source="manual_verified",
                           note="在「🗄️ 食材库」中人工修正")
    except Exception:
        # A failed mirror must not lose the cache write that already succeeded.
        pass


def ingredient_fix_form(names: list, key_prefix: str) -> None:
    """Fix one ingredient's cached nutrition, right where you spotted the problem.

    The 食材营养缓存库 table is a virtualised data_editor: only the visible rows
    exist in the DOM, so Chrome's Ctrl+F can't find anything and hunting a row
    among ~660 is painful. This form takes the handful of ingredients actually on
    screen and edits one of them directly. Values are per 100g, matching the cache.
    """
    names = sorted({n for n in names if n and n not in ("—", "")})
    if not names:
        return

    with st.expander("✏️ 修正某个食材的营养数据（每 100g）", expanded=False):
        sel = st.selectbox("食材", names, key=f"{key_prefix}_sel")
        row = get_cached(sel)
        if not row:
            st.info(f"「{sel}」还不在缓存里——先在「🗄️ 食材营养库 → 🔍 食材查询」查询一次，"
                    "或用该页的「⚡ AI 录入营养数据」补上，之后就能在这里修正。")
            return

        st.caption(f"来源：`{row['source']}`　·　保存后来源标记变为 `manual`")
        en = st.text_input("英文名（可选）", value=row["en_name"] or "",
                           key=f"{key_prefix}_en")

        vals = {}
        cols = st.columns(4)
        for i, (key, db_col, label) in enumerate(_FIX_FIELDS):
            cur = row[db_col]
            vals[key] = cols[i % 4].number_input(
                label, value=float(cur) if cur is not None else 0.0,
                step=0.1, format="%.1f", key=f"{key_prefix}_{key}",
            )

        if st.button("💾 保存修正", type="primary", key=f"{key_prefix}_save"):
            changed = {}
            for key, db_col, _ in _FIX_FIELDS:
                cur, new = row[db_col], vals[key]
                if cur is None:
                    if new != 0.0:            # 0 on an empty field = still empty
                        changed[key] = new
                elif abs(float(cur) - new) > 1e-9:
                    changed[key] = new
            if (en or "").strip() != (row["en_name"] or ""):
                changed["en_name"] = en.strip() or None
            if not changed:
                st.info("没有检测到改动")
            else:
                update_cached_nutrients(sel, changed)
                _mirror_to_local(sel, changed, row)
                st.success(f"✅ 已更新「{sel}」的 {len(changed)} 个字段，下次计算即生效")
                st.rerun()


def _render_fat_breakdown(fat: float, sat: float, mono: float, poly: float,
                          detailed: float, dri: dict, scope: str = "本餐") -> None:
    """Saturated / mono / poly split, stated with how much of the fat it covers.

    Most cached ingredients came from local_nutrition.json, which has no fat
    breakdown, so a bare "饱和 3g" would look like a complete figure when it may
    describe a small slice of the fat. The coverage % keeps that honest.
    All arguments are already per-person.
    """
    if fat <= 0:
        return
    coverage = detailed / fat if fat else 0.0
    if coverage <= 0:
        st.caption(f"🔬 脂肪细分：{scope}食材暂无饱和/不饱和数据"
                   "（可在「🗄️ 食材库」用 ⚡ AI 录入补齐）")
        return

    sat_limit = dri["kcal"] * _SATFAT_ENERGY_LIMIT / 9.0
    # Same ceiling thresholds _bar uses (🚨 over, ⚠️ from 85%, ✅ below). This
    # branch kept its own 0.8 cutoff and returned "" when safe, so staying under
    # the limit — the good outcome — got no feedback at all.
    flag = (" 🚨" if sat > sat_limit
            else " ⚠️" if sat > sat_limit * 0.85
            else " ✅")
    st.caption(
        f"🔬 其中：饱和 ↓ **{sat:.1f} g**{flag} · 单不饱和 {mono:.1f} g · 多不饱和 {poly:.1f} g"
        f"　｜　饱和脂肪日上限约 {sat_limit:.0f} g"
    )
    if coverage < 0.95:
        st.caption(f"　　⚠️ 只有 {coverage*100:.0f}% 的脂肪有细分数据，实际饱和脂肪应高于上面的数字")


def _fat_breakdown(nutr: MealNutrition, pp: float, dri: dict) -> None:
    _render_fat_breakdown(nutr.fat / pp, nutr.satfat / pp, nutr.monofat / pp,
                          nutr.polyfat / pp, nutr.fat_detailed / pp, dri)


def _results(nutr: MealNutrition, breakdown: list) -> None:
    """Render complete nutrition results panel (all values per-person)."""
    p_min_pp, p_max_pp = _protein_target()   # already per-person
    pp = 2.0   # recipes sized for 2 — divide totals to get per-person

    kcal_pp   = nutr.kcal      / pp
    prot_pp   = nutr.protein   / pp
    fat_pp    = nutr.fat       / pp
    carbs_pp  = nutr.carbs     / pp
    sodium_pp = nutr.sodium    / pp
    fiber_pp  = nutr.fiber     / pp
    vitc_pp   = nutr.vitc      / pp
    iron_pp   = nutr.iron      / pp
    cal_pp    = nutr.calcium   / pp
    pot_pp    = nutr.potassium / pp
    vitd_pp   = nutr.vitd      / pp
    vita_pp   = nutr.vita      / pp
    mag_pp    = nutr.magnesium / pp
    zinc_pp   = nutr.zinc      / pp

    # Top metrics (per-person)
    mc = st.columns(4)
    mc[0].metric("热量 / 人",   f"{kcal_pp:.0f} kcal")
    mc[1].metric("蛋白质 / 人", f"{prot_pp:.1f} g")
    mc[2].metric("脂肪 / 人",   f"{fat_pp:.1f} g")
    mc[3].metric("碳水 / 人",   f"{carbs_pp:.1f} g")

    # Protein target
    if prot_pp < p_min_pp:
        st.warning(f"🥩 蛋白质不足：{prot_pp:.1f}g/人，目标 {p_min_pp:.0f}–{p_max_pp:.0f}g（缺口 {p_min_pp-prot_pp:.0f}g）")
    elif prot_pp <= p_max_pp:
        st.success(f"✅ 蛋白质达标：{prot_pp:.1f}g/人（目标 {p_min_pp:.0f}–{p_max_pp:.0f}g）")
    else:
        st.info(f"蛋白质充裕：{prot_pp:.1f}g/人（目标上限 {p_max_pp:.0f}g）")

    if nutr.missing:
        st.warning(
            f"⚠️ {len(nutr.missing)} 种食材未查到数据（已跳过）：**{', '.join(nutr.missing)}**\n\n"
            "→ 可在「🔍 食材查询」或「🗄️ 食材库」标签页修正"
        )

    st.divider()

    # Macro bars
    st.subheader("Macros（每人 / 晚餐）")
    st.caption("与每人每日 DRI 对比（晚餐理想约 35–45%）")
    dri = _dri()
    # All four bars share one source of truth, otherwise the protein bar (body
    # weight based) and the carb/fat bars (energy-share based) disagree about
    # what 100% means and can't all be satisfied at the calorie target.
    _bar("热量",   kcal_pp,  dri["kcal"],    "kcal")
    _bar("蛋白质", prot_pp,  dri["protein"], "g")
    _bar("脂肪",   fat_pp,   dri["fat"],     "g")
    _bar("碳水",   carbs_pp, dri["carbs"],   "g")
    _fat_breakdown(nutr, pp, dri)

    st.divider()

    # Micro bars
    st.subheader("Micros（每人 / 晚餐）")
    # Dinner alone, so the stricter cutoff applies: one meal reaching 65% of the
    # whole day's sodium limit is worth flagging even though it isn't over it.
    _bar("钠",     sodium_pp, dri["sodium"],    "mg", warn_over=True, warn_at=0.65)
    if sodium_pp > _SODIUM_LIMIT_PER_PERSON:
        st.error(f"🚨 钠严重超标：每人 {sodium_pp:.0f}mg，超过全天上限 {_SODIUM_LIMIT_PER_PERSON:.0f}mg！建议减少调料用量或调整菜谱调料摄入比例。")
    elif sodium_pp > _SODIUM_WARN_PER_PERSON:
        st.warning(f"⚠️ 钠偏高：每人 {sodium_pp:.0f}mg，叠加早午餐可能超出全天上限。")

    _bar("膳食纤维", fiber_pp, dri["fiber"],     "g")
    _bar("维生素C",  vitc_pp,  dri["vitc"],      "mg")
    _bar("铁",       iron_pp,  dri["iron"],      "mg")
    _bar("钙",       cal_pp,   dri["calcium"],   "mg")
    _bar("钾",       pot_pp,   dri["potassium"], "mg")
    _bar("维生素D",  vitd_pp,  dri["vitd"],      "µg")
    _bar("维生素A",  vita_pp,  dri["vita"],      "µg")
    _bar("镁",       mag_pp,   dri["magnesium"], "mg")
    _bar("锌",       zinc_pp,  dri["zinc"],      "mg")

    # Ingredient breakdown
    st.divider()
    with st.expander(f"📋 食材明细（{nutr.found} 种成功 · {len(nutr.missing)} 种缺失）"):
        if breakdown:
            st.dataframe(
                breakdown,
                column_config={"USDA": st.column_config.LinkColumn("USDA", display_text="🔗")},
                width="stretch",
                hide_index=True,
            )
            ingredient_fix_form([r["食材"] for r in breakdown], "fixfd")


# ── Tab 1: 菜谱营养计算 ───────────────────────────────────────

def _tab_calc() -> None:
    mode = st.radio(
        "输入方式",
        ["📚 从菜谱库选择", "📅 从今日规划", "✏️ 临时输入食材 (Placeholder)"],
        horizontal=True,
        label_visibility="collapsed",
    )

    ingredients: list = []

    if mode == "📚 从菜谱库选择":
        recipes = get_all_recipes()
        if not recipes:
            st.info(
                "菜谱库为空，请先在「🍳 菜谱库」添加菜谱，"
                "或切换到「临时输入食材」直接输入。"
            )
            return

        opts = {r["name"]: r["id"] for r in recipes}
        sel  = st.multiselect(
            "选择菜谱（可多选，支持今晚全套菜单）",
            list(opts.keys()),
            placeholder="选择今晚要做的菜…",
        )
        if not sel:
            st.caption("选择菜谱后点击「开始计算」")
            return

        for name in sel:
            rid = opts[name]
            ingredients.extend(_recipe_ings(rid))
        calc_label = " + ".join(sel)

    elif mode == "📅 从今日规划":
        rids = st.session_state.get("plan_rids", [])
        if not rids:
            st.info("今日规划为空，请先在「📅 今日规划」页选定菜谱，再回来计算。")
            return
        names: list = []
        for rid in rids:
            recipe = get_recipe(rid)
            if recipe is None:
                continue
            names.append(recipe["name"])
            ingredients.extend(_recipe_ings(rid, recipe))
        if not ingredients:
            st.warning("今日规划中的菜谱未找到食材数据。")
            return
        calc_label = " + ".join(names)
        st.caption(f"已加载今日规划：**{calc_label}**")

    else:  # Placeholder
        st.caption(
            "每行一种食材，格式：`食材名  用量  单位`  \n"
            "示例：`猪五花  300  g`  |  `鸡腿  400  g`  |  `生抽  15  ml`"
        )
        raw = st.text_area(
            "食材列表",
            height=150,
            placeholder="猪五花  300  g\n西蓝花  250  g\n生抽  15  ml\n蚝油  10  g",
            label_visibility="collapsed",
        )
        if not raw.strip():
            return
        ingredients = _parse_placeholder(raw)
        calc_label  = "临时食材输入"
        if not ingredients:
            st.warning("未能解析任何食材，请检查格式：`食材名  数量  单位`（中间用空格分隔）")
            return
        st.caption(f"已解析 {len(ingredients)} 种食材")

    if st.button("🔍 开始计算", type="primary", width="stretch"):
        with st.spinner("正在查询营养数据（首次需联网查询 USDA，后续走本地缓存）…"):
            nutr, bd = calc_nutrition_with_breakdown(ingredients)
        st.session_state["_n_nutr"] = nutr
        st.session_state["_n_bd"]   = bd
        st.session_state["_n_lbl"]  = calc_label

    if "_n_nutr" in st.session_state:
        st.divider()
        st.markdown(f"**菜单**：{st.session_state['_n_lbl']}")
        _results(st.session_state["_n_nutr"], st.session_state["_n_bd"])


# ── Tab 2: 食材快速查询 ───────────────────────────────────────

def _tab_lookup() -> None:
    st.subheader("单项食材营养查询（每 100g）")
    st.caption("支持中文名。命中后自动写入本地 SQLite 缓存，下次离线可用。")

    c1, c2, c3 = st.columns([3, 1, 1])
    ing_input     = c1.text_input(
        "食材名",
        placeholder="如：猪五花 / 西蓝花 / 三文鱼",
        label_visibility="collapsed",
    )
    force_refresh = c2.checkbox(
        "强制刷新",
        help="忽略 SQLite 缓存重新查一次。注意：已在 local_nutrition.json 里人工"
             "校正过的食材仍以该文件为准（它就是用来盖掉 USDA 错误匹配的），"
             "要改这类食材请用下方「🗄️ 食材库」的编辑表格。",
    )
    do_search     = c3.button("查询", width="stretch")

    if do_search and ing_input.strip():
        name = ing_input.strip()
        with st.spinner(f"查询 {name}…"):
            result = lookup_ingredient(name, force_refresh=force_refresh)

        if result is None:
            st.error(
                f"未找到「{name}」。  \n"
                "可能原因：① `ingredient_translations.json` 缺少此食材的英文映射  "
                "② USDA 无此条目  ③ 网络问题  \n"
                "解决：在 `data/ingredient_translations.json` 添加 `\"中文名\": \"english name\"` 映射后重试。"
            )
        else:
            src_label = {
                "usda":           "🌐 USDA FoodData Central",
                "local":          "📄 local_nutrition.json",
                "manual_estimate":"✏️ 手动估算",
            }.get(result.source, f"💾 {result.source}")

            st.success(f"**{name}** — 来源：{src_label}")
            if result.food_name and result.food_name.lower() != name.lower():
                st.caption(f"匹配英文名：{result.food_name}")

            r1 = st.columns(5)
            r1[0].metric("热量",   f"{result.kcal or 0:.1f} kcal")
            r1[1].metric("蛋白质", f"{result.protein or 0:.1f} g")
            r1[2].metric("脂肪",   f"{result.fat or 0:.1f} g")
            r1[3].metric("碳水",   f"{result.carbs or 0:.1f} g")
            r1[4].metric("钠",     f"{result.sodium or 0:.1f} mg")

            r2 = st.columns(5)
            r2[0].metric("膳食纤维", f"{result.fiber or 0:.1f} g")
            r2[1].metric("维生素C",  f"{result.vitc or 0:.1f} mg")
            r2[2].metric("铁",       f"{result.iron or 0:.1f} mg")
            r2[3].metric("钙",       f"{result.calcium or 0:.1f} mg")
            r2[4].metric("钾",       f"{result.potassium or 0:.1f} mg")

            st.caption("以上为每 100g 含量")

            if st.button("🗑️ 清除此缓存"):
                invalidate_cache(name)
                st.success(f"「{name}」缓存已清除，下次查询将重新请求 USDA")
                st.rerun()

    st.divider()
    st.subheader("已缓存食材")
    cached = get_all_cached_names()
    if not cached:
        st.info("暂无缓存。查询食材后自动写入，提升下次速度，支持离线使用。")
        return

    st.caption(f"共 {len(cached)} 种食材（永久有效，无需重复联网）")
    n = 4
    for chunk in [cached[i:i+n] for i in range(0, len(cached), n)]:
        cols = st.columns(n)
        for j, name in enumerate(chunk):
            cols[j].caption(f"• {name}")


# ── Tab 3: 食材库 ─────────────────────────────────────────────

_COL_TO_KEY = {
    "kcal_per_100g":      "kcal",
    "protein_per_100g":   "protein",
    "fat_per_100g":       "fat",
    "carbs_per_100g":     "carbs",
    "sodium_per_100g":    "sodium",
    "fiber_per_100g":     "fiber",
    "vitc_per_100g":      "vitc",
    "iron_per_100g":      "iron",
    "calcium_per_100g":   "calcium",
    "potassium_per_100g": "potassium",
    "vitd_per_100g":      "vitd",
    "vita_per_100g":      "vita",
    "magnesium_per_100g": "magnesium",
    "zinc_per_100g":      "zinc",
    "satfat_per_100g":    "satfat",
    "monofat_per_100g":   "monofat",
    "polyfat_per_100g":   "polyfat",
    "en_name":            "en_name",
}

_COL_LABELS = {
    "ingredient_name":    "食材名",
    "en_name":            "英文名",
    "source":             "来源",
    "kcal_per_100g":      "热量(kcal)",
    "protein_per_100g":   "蛋白质(g)",
    "fat_per_100g":       "脂肪(g)",
    "carbs_per_100g":     "碳水(g)",
    "sodium_per_100g":    "钠(mg)",
    "fiber_per_100g":     "纤维(g)",
    "vitc_per_100g":      "维C(mg)",
    "iron_per_100g":      "铁(mg)",
    "calcium_per_100g":   "钙(mg)",
    "potassium_per_100g": "钾(mg)",
    "vitd_per_100g":      "维D(µg)",
    "vita_per_100g":      "维A(µg)",
    "magnesium_per_100g": "镁(mg)",
    "zinc_per_100g":      "锌(mg)",
    "satfat_per_100g":    "饱和脂肪(g)",
    "monofat_per_100g":   "单不饱和(g)",
    "polyfat_per_100g":   "多不饱和(g)",
}


def _sync_local_to_cache() -> int:
    """Bulk-load all local_nutrition.json entries into nutrition_cache. Returns newly added count."""
    import json as _json
    from config import DATA_DIR
    from db.nutrition import save_to_cache
    local_path = DATA_DIR / "local_nutrition.json"
    try:
        with open(local_path, encoding="utf-8") as f:
            local = _json.load(f)
    except FileNotFoundError:
        return 0
    cached = set(get_all_cached_names())
    count = 0
    _fields = ["kcal", "protein", "fat", "carbs", "sodium", "fiber",
               "vitc", "iron", "calcium", "potassium", "vitd", "vita", "magnesium", "zinc",
               "satfat", "monofat", "polyfat"]
    for name, entry in local.items():
        if name.startswith("_") or name in cached:
            continue
        p = entry.get("per_100g") or {}
        save_to_cache(
            ingredient_name=name,
            en_name=entry.get("en_name"),
            usda_food_id=f"local_{name}",
            nutrients={f: p.get(f) for f in _fields},
            source=entry.get("source") or "local",
        )
        count += 1
    return count


_NUTR_FIELDS = ["kcal", "protein", "fat", "carbs", "sodium", "fiber",
                "vitc", "iron", "calcium", "potassium",
                "vitd", "vita", "magnesium", "zinc",
                "satfat", "monofat", "polyfat"]


def _ai_query_nutrition(raw_input: str, names_mode: bool = True) -> list:
    """Extract per-100g nutrition data from free-form text.

    names_mode=True  → gemini-2.5-flash from its own knowledge (food names only)
    names_mode=False → gemini-flash-lite-latest, parse pasted raw data

    Neither call uses the Google Search tool any more: Google moved search
    grounding out of the free tier (2026-12), so every grounded call came back
    429 RESOURCE_EXHAUSTED regardless of usage while plain model calls kept
    working. Instead the model rates its own confidence per food; a low one is
    shown as ❓ in the preview so the user can look that item up by hand.

    Returns list of dicts: {name, en_name, kcal, ..., zinc, confidence, source_note}.
    """
    from dotenv import load_dotenv
    load_dotenv()
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 未设置")

    from google import genai
    from google.genai import types

    if names_mode:
        task = """【任务】下面是食材/食物名清单（逗号、顿号或换行分隔）。
**不要联网**，凭你自己的营养学知识给出每 100g 可食部的典型营养值：
   1. 以 USDA FoodData Central 或中国食物成分表第 6 版里「新鲜/生/原始」条目的典型值为准
   2. 加工食品（面包、肉松、巧克力、吐司…）按市售常见配方的典型值
   3. 菜名（牛腩面、盖饭…）按常见做法整体平均每 100g 估算
   4. **诚实评估把握**：confidence 填 "high" 表示这是常见食物、你很确定典型值；
      填 "low" 表示你不太确定（地方特产、品牌制品、含义模糊的名字、你只能大致猜）。
      low 时仍然给出最佳估计，用户会自己再去查证。
   5. 完全不知道是什么的名字：所有数值填 null，confidence 填 "low"，source_note 说明原因"""
    else:
        task = """【任务】下面是从网页/书/包装复制来的成分表原文（已含数值）。
直接解析原文里的数值，不要用你自己的知识替换它：
   - 单位换算：千焦→千卡（÷4.184）、毫克↔克 都要对齐到目标单位
   - 原文若没有某营养素的值，填 null
   - 一段原文通常对应一个食材，按食材数返回 JSON 元素
   - confidence 一律填 "high"（数据来自原文）"""

    prompt = f"""你是专业营养数据库编辑。

【用户输入】
{raw_input}

━━━━━━━━━━━━━━━━━━━━━━━━━━
{task}

━━━━━━━━━━━━━━━━━━━━━━━━━━
【输出 JSON 数组】每个元素：
{{
  "name": "**原样照抄输入里的食材名**，不要改写、不要加括号说明、不要换成学名。
           （输入「豆芽」就返回「豆芽」，不要返回「绿豆芽(生)」——这个名字要
             和菜谱里的食材名逐字匹配才能被查到，改了就永远匹配不上。
             品类判断写进 source_note，不要写进 name）",
  "en_name": "English name 或 null",
  "kcal": 数值, "protein": 数值, "fat": 数值, "carbs": 数值,
  "sodium": 数值, "fiber": 数值,
  "vitc": 数值, "iron": 数值, "calcium": 数值, "potassium": 数值,
  "vitd": 数值, "vita": 数值, "magnesium": 数值, "zinc": 数值,
  "satfat": 数值, "monofat": 数值, "polyfat": 数值,
  "confidence": "high" 或 "low",
  "source_note": "依据说明（如 USDA 典型值 / 中国食物成分表 / 市售典型配方 / 解析自原文），low 时写明为什么没把握"
}}

satfat/monofat/polyfat = 饱和/单不饱和/多不饱和脂肪，三者之和应 ≈ fat；确实不知道就填 null，不要猜 0。
单位：protein/fat/carbs/fiber/satfat/monofat/polyfat=g, sodium/vitc/iron/calcium/potassium/magnesium/zinc=mg, vitd/vita=µg, kcal=kcal。
只返回 JSON 数组，不要任何解释文字或 markdown 包裹。
"""
    client = genai.Client(api_key=api_key)
    cfg = types.GenerateContentConfig(
        response_mime_type="application/json",
        temperature=0.1,
    )
    model = "gemini-2.5-flash" if names_mode else "gemini-flash-lite-latest"
    resp = client.models.generate_content(model=model, contents=prompt, config=cfg)
    # resp.text is None when the model produced no text part — most often the
    # answer hit the output limit (17 nutrients × many ingredients is a long
    # JSON), sometimes a safety stop.
    if not resp.text:
        reason = ""
        try:
            reason = str(resp.candidates[0].finish_reason)
        except Exception:
            pass
        raise RuntimeError(
            f"模型没有返回内容（finish_reason={reason or '未知'}）。"
            "食材太多时输出会被截断——请分几次录入，每次 5 种左右。"
        )
    text = resp.text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r"\[.*\]", text, re.DOTALL)
    if m:
        text = m.group(0)
    rows = json.loads(text)
    for row in rows:
        row["confidence"] = "low" if str(row.get("confidence", "high")).lower() == "low" else "high"
    return rows


# ── 待补清单：算过一次就记住，不用背 ──────────────────────────
# Every 全日营养 computation that hits unknown foods adds them here; the 食材库
# AI expander offers them back with one click, and anything that has since
# landed in the cache is pruned. Stored in user_settings so it survives restarts.
_PENDING_KEY = "pending_nutrition_lookups"


def _load_pending() -> dict:
    """{name: {"first": "YYYY-MM-DD", "last": "YYYY-MM-DD", "count": n}}, pruned
    of names that are in the cache by now."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           (_PENDING_KEY,)).fetchone()
    finally:
        conn.close()
    try:
        data = json.loads(row["value"]) if row else {}
    except (json.JSONDecodeError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    cached = set(get_all_cached_names())
    pruned = {k: v for k, v in data.items() if k not in cached}
    if pruned != data:
        _save_pending(pruned)
    return pruned


def _save_pending(data: dict) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                     (_PENDING_KEY, json.dumps(data, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()


def _add_pending(names: list) -> None:
    """Remember unknown foods from a computation (one count per day per name)."""
    names = [n for n in (names or []) if n and n not in ("—", "")]
    if not names:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    data = _load_pending()
    for n in names:
        e = data.get(n) or {"first": today, "last": "", "count": 0}
        if e.get("last") != today:
            e["count"] = int(e.get("count", 0)) + 1
            e["last"] = today
        data[n] = e
    _save_pending(data)


def _ai_nutrition_preview(origin: str, key_prefix: str, after_commit=None) -> bool:
    """Shared preview-and-commit table for AI nutrition rows.

    Renders only when the parked rows (ai_nutr_parsed) were produced by
    `origin` ("library" or "fullday"): both tabs render on every run, so
    without the origin check the same table would appear twice with the same
    widget keys. Returns True when it drew something.
    """
    if "ai_nutr_parsed" not in st.session_state \
            or st.session_state.get("ai_nutr_origin", "library") != origin:
        return False
    from db.nutrition import save_to_cache

    parsed = st.session_state["ai_nutr_parsed"]
    cached_names = set(get_all_cached_names())
    for row in parsed:
        tag = "🟢 覆盖" if row.get("name") in cached_names else "🔵 新建"
        if row.get("confidence") == "low":
            tag = "❓ 没把握 · " + tag
        row["状态"] = tag

    col_order = ["状态", "name", "en_name", "source_note"] + _NUTR_FIELDS
    df = pd.DataFrame(parsed).reindex(columns=col_order)
    n_low = sum(1 for r in parsed if r.get("confidence") == "low")

    st.caption(
        "✏️ 数值可在表格中直接编辑。🟢 = 缓存已存在（将覆盖）；🔵 = 新建条目；"
        "❓ = 模型自己说没把握，**建议你 Google 一下再改数**（source_note 里写了为什么）。"
    )
    if n_low:
        st.info(f"❓ 有 {n_low} 样模型没把握："
                + "、".join(r["name"] for r in parsed if r.get("confidence") == "low")
                + "。先查证再入库，或直接入库之后在「✏️ 修正」里改。")
    edited = st.data_editor(
        df, width="stretch", hide_index=True,
        disabled=["状态", "name", "source_note"],
        num_rows="fixed",
        key=f"{key_prefix}_editor",
    )

    bc1, bc2 = st.columns(2)
    label = "✅ 入库并重新计算" if after_commit else "✅ 入库"
    if bc2.button(label, type="primary", width="stretch", key=f"{key_prefix}_commit"):
        saved, names = 0, []
        for _, row in edited.iterrows():
            name = str(row["name"])
            nutrients = {}
            for k in _NUTR_FIELDS:
                v = row.get(k)
                nutrients[k] = None if v is None or pd.isna(v) else float(v)
            en_name = row.get("en_name")
            if en_name is None or (isinstance(en_name, float) and pd.isna(en_name)):
                en_name = None
            else:
                en_name = str(en_name)
            save_to_cache(
                ingredient_name=name,
                en_name=en_name,
                usda_food_id=f"ai_manual_{name}",
                nutrients=nutrients,
                source="ai_estimate" if str(row.get("状态", "")).startswith("❓") else "ai_manual",
            )
            saved += 1
            names.append(name)
        st.session_state.pop("ai_nutr_parsed", None)
        st.session_state.pop("ai_nutr_origin", None)
        pend = _load_pending()
        for n in names:
            pend.pop(n, None)
        _save_pending(pend)
        st.session_state["ai_nutr_done_msg"] = f"✅ 已入库 {saved} 条食材营养"
        if after_commit:
            after_commit()          # reruns itself
        st.rerun()
    if bc1.button("← 取消", width="stretch", key=f"{key_prefix}_cancel"):
        st.session_state.pop("ai_nutr_parsed", None)
        st.session_state.pop("ai_nutr_origin", None)
        st.rerun()
    return True


def _ai_nutrition_expander() -> None:
    """⚡ AI 录入营养数据 — names or pasted text → Gemini → preview & commit."""
    pending = _load_pending()
    has_state = ("ai_nutr_parsed" in st.session_state
                 or "ai_nutr_error" in st.session_state)
    title = "⚡ AI 录入营养数据（粘贴食材名，模型给出每 100g 典型值；没把握的会标 ❓）"
    if pending:
        title += f"　📌 待补 {len(pending)} 样"
    with st.expander(title, expanded=has_state):
        if msg := st.session_state.pop("ai_nutr_done_msg", None):
            st.success(msg)
        if err := st.session_state.get("ai_nutr_error"):
            st.error(err)
            if st.button("✕ 关闭错误提示", key="ai_nutr_err_dismiss"):
                st.session_state.pop("ai_nutr_error", None)
                st.rerun()

        if _ai_nutrition_preview("library", "ai_nutr"):
            return

        # ── Step 1: text input ────────────────────────────────
        if pending:
            # Names seen as 查不到 in 全日营养; one click puts them in the box.
            # This block must stay ABOVE the radio and the text_area: it writes
            # both widgets' keys, which is only allowed before they are
            # instantiated in this run (CLAUDE.md §35a).
            top = sorted(pending.items(), key=lambda kv: (-kv[1].get("count", 0), kv[0]))
            st.caption("📌 全日营养算过、还没补的：" + "、".join(
                f"{n}×{e.get('count', 1)}" if e.get("count", 1) > 1 else n for n, e in top))
            if st.button("把这些填进下面的输入框", key="ai_nutr_fill_pending"):
                st.session_state["ai_nutr_raw"] = "、".join(n for n, _ in top)
                st.session_state["ai_nutr_mode"] = "🧠 A 模型估算 (仅食材名)"
                st.rerun()

        mode = st.radio(
            "模式",
            ["🧠 A 模型估算 (仅食材名)", "📋 B 解析原文 (已含数值)"],
            horizontal=True, key="ai_nutr_mode",
            help="A 用 gemini-2.5-flash 凭自身知识给典型值，不联网（Google 已把联网搜索改为付费）；"
                 "B 用 gemini-flash-lite-latest 直接解析你粘贴的成分表原文，最准",
        )
        names_mode = mode.startswith("🧠")

        placeholder = ("肉松、面包、巧克力、吐司" if names_mode else
                       "冬瓜 每100g\n"
                       "能量 11kcal · 蛋白质 0.4g · 脂肪 0.2g · 碳水 2.6g\n"
                       "钠 1.8mg · 膳食纤维 0.7g · 钙 12mg · 钾 78mg · 维C 18mg ...")
        raw = st.text_area(
            "输入", height=140, key="ai_nutr_raw",
            placeholder=placeholder, label_visibility="collapsed",
        )
        # No disabled=: the first click after typing would be swallowed (CLAUDE.md §23).
        if st.button("🧠 AI 查询 / 解析", type="primary", width="stretch", key="ai_nutr_go"):
            st.session_state.pop("ai_nutr_error", None)
            if not raw.strip():
                st.session_state["ai_nutr_error"] = "先填点东西再查喵 🐾"
            else:
                with st.spinner("Gemini 正在处理…（约 5-15 秒）"):
                    try:
                        parsed = _ai_query_nutrition(raw.strip(), names_mode=names_mode)
                        if parsed:
                            st.session_state["ai_nutr_parsed"] = parsed
                            st.session_state["ai_nutr_origin"] = "library"
                        else:
                            st.session_state["ai_nutr_error"] = "未解析到任何结果，请检查输入"
                    except Exception as e:
                        st.session_state["ai_nutr_error"] = f"查询失败：{e}"
            st.rerun()


def _nutrition_gaps() -> tuple:
    """Recipe ingredients whose nutrition lookup yields nothing usable.

    Two distinct failure modes, both of which silently understate a meal:
      A. 未收录 — no row in nutrition_cache and no local_nutrition.json entry, so
         lookup_ingredient() returns None and the ingredient is dropped entirely.
      B. 空壳记录 — a cache row exists but kcal/protein/fat/carbs are all 0/NULL,
         so it contributes exactly nothing while *looking* like it resolved.
         Sodium is checked too: 盐/小苏打 legitimately have zero macros but real
         sodium, and flagging those as broken would be noise.

    Each is returned with the number of recipes affected, so the list can be
    worked through by actual impact instead of alphabetically.
    """
    conn = get_connection()
    try:
        used = conn.execute(
            "SELECT name, is_condiment, COUNT(DISTINCT recipe_id) AS n "
            "FROM ingredients GROUP BY name, is_condiment"
        ).fetchall()
        cached = {r["ingredient_name"] for r in
                  conn.execute("SELECT ingredient_name FROM nutrition_cache")}
        hollow = {r["ingredient_name"] for r in conn.execute(
            "SELECT ingredient_name FROM nutrition_cache "
            "WHERE COALESCE(kcal_per_100g,0)=0 AND COALESCE(protein_per_100g,0)=0 "
            "  AND COALESCE(fat_per_100g,0)=0 AND COALESCE(carbs_per_100g,0)=0 "
            "  AND COALESCE(sodium_per_100g,0)=0"
        )}
    finally:
        conn.close()

    from utils.nutrition_lookup import _load_local
    # `_` keys are comments in that JSON, not ingredients.
    local = {k for k in _load_local() if not k.startswith("_")}
    have = cached | local

    absent, empty = [], []
    for r in used:
        item = {"name": r["name"], "recipes": r["n"], "condiment": bool(r["is_condiment"])}
        if r["name"] not in have:
            absent.append(item)
        elif r["name"] in hollow:
            # Flagged regardless of local_nutrition.json: the SQLite cache is
            # tier 1 and shadows it, so a hollow cache row wins even when the
            # JSON holds good values (the 牛排 bug). Excluding "it's in local
            # too" would hide exactly that case.
            empty.append(item)

    key = lambda x: (x["condiment"], -x["recipes"], x["name"])
    return sorted(absent, key=key), sorted(empty, key=key)


# Zero calories here is correct, not a data gap. Exact names only — a suffix rule
# like "ends with 水" would also swallow 糖水/汽水, where a 0 really is an error.
_ZERO_IS_FINE = {
    "水", "清水", "冷水", "开水", "热水", "温水", "冰水", "凉水", "纯净水",
    "饮用水", "泡发用水", "葱姜水", "泡椒水", "适量清水", "适量水", "冰块",
}
# Recipe-import artefacts that aren't ingredients at all (CLAUDE.md 已知问题 1).
_JUNK_PREFIXES = ("步骤", "详见", "比例", "见步骤", "以上", "备注")


def _is_noise(name: str) -> bool:
    return name in _ZERO_IS_FINE or name.startswith(_JUNK_PREFIXES)


def _gap_section(title: str, items: list, note: str) -> None:
    if not items:
        st.success(f"✅ {title}：没有问题")
        return
    mains = [i for i in items if not i["condiment"]]
    conds = [i for i in items if i["condiment"]]
    st.markdown(f"**{title}**　共 {len(items)} 种（主料 {len(mains)} · 调料 {len(conds)}）")
    st.caption(note)
    for group, label in ((mains, "主料"), (conds, "调料")):
        if not group:
            continue
        st.caption(f"— {label} —")
        st.dataframe(
            [{"食材": i["name"], "被几道菜使用": i["recipes"]} for i in group],
            width="stretch", hide_index=True,
        )
    st.caption("复制下面这行，粘到上方「⚡ AI 录入营养数据」即可批量补齐：")
    st.code("、".join(i["name"] for i in mains) or "（无主料需补）", language=None)


def _tab_food_library() -> None:
    st.subheader("本地食材营养缓存库")
    _ai_nutrition_expander()

    with st.expander("🩺 营养数据体检：哪些食材没有营养数据", expanded=False):
        st.caption(
            "菜谱里用到、但查不到营养数据的食材会被**静默跳过**——菜看着算出来了，"
            "实际热量和蛋白质都偏低。按「被几道菜使用」排序，先补影响大的。"
        )
        absent, empty = _nutrition_gaps()
        hide = st.checkbox(
            "隐藏水类和非食材条目", value=True, key="gap_hide_noise",
            help="水/开水这类零卡是正确的；「步骤1」「详见步骤」是菜谱导入时混进来的文本，"
                 "不是真食材。取消勾选可看到完整列表。",
        )
        if hide:
            n_before = len(absent) + len(empty)
            absent = [i for i in absent if not _is_noise(i["name"])]
            empty  = [i for i in empty  if not _is_noise(i["name"])]
            n_hidden = n_before - len(absent) - len(empty)
            if n_hidden:
                st.caption(f"已隐藏 {n_hidden} 条水类/非食材条目")

        _gap_section(
            "① 完全未收录", absent,
            "缓存和 local_nutrition.json 里都没有 → 计算时整个食材被忽略。",
        )
        st.divider()
        _gap_section(
            "② 有记录但是空壳", empty,
            "缓存里有这一条，但热量/蛋白/脂肪/碳水全是 0（且钠也为 0）→ 看起来匹配上了，"
            "实际按 0 计入。盐、小苏打这类本身零卡但含钠的不会出现在这里。",
        )

    st.divider()

    sc1, sc2 = st.columns([3, 1])
    sc1.caption("直接在表格中修改数值，点击「💾 保存修改」写入。来源标记将变为 manual。")
    if sc2.button("🔄 同步 local_nutrition.json", width="stretch",
                  help="将 seed_nutrition_ai.py 新写入的条目批量导入缓存，之后可在表格中编辑"):
        n = _sync_local_to_cache()
        if n:
            st.success(f"✅ 已同步 {n} 条新食材到缓存")
            st.rerun()
        else:
            st.info("local_nutrition.json 中无新条目（已全部同步）")

    conn = get_connection()
    try:
        db_cols = ", ".join(_COL_LABELS.keys())
        rows = conn.execute(
            f"SELECT {db_cols} FROM nutrition_cache ORDER BY ingredient_name"
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        st.info("暂无缓存食材。在「🔍 食材查询」标签页查询后自动写入。")
        return

    orig_df = pd.DataFrame([dict(r) for r in rows])

    # The data_editor below is virtualised — only visible rows are in the DOM, so
    # Chrome's Ctrl+F finds nothing. This filter is the way to locate a row.
    q = st.text_input("🔍 按食材名筛选", key="food_lib_filter",
                      placeholder="输入食材名的一部分，如「牛」「番茄」")
    if q.strip():
        orig_df = orig_df[orig_df["ingredient_name"].str.contains(q.strip(), na=False)]
        st.caption(f"匹配 **{len(orig_df)}** 条")
        if orig_df.empty:
            st.info("没有匹配的食材")
            return
        orig_df = orig_df.reset_index(drop=True)
    else:
        st.caption(f"共 **{len(orig_df)}** 条（表格无法用浏览器搜索，请用上方筛选框定位）")

    display_df = orig_df.rename(columns=_COL_LABELS)

    edited_df = st.data_editor(
        display_df,
        width="stretch",
        hide_index=True,
        disabled=["食材名", "来源"],
        num_rows="fixed",
        key="food_lib_editor",
    )

    rev_labels = {v: k for k, v in _COL_LABELS.items()}

    if st.button("💾 保存修改", type="primary"):
        edited_orig = edited_df.rename(columns=rev_labels)
        saved = 0
        for i in range(len(orig_df)):
            orig_row   = orig_df.iloc[i]
            edited_row = edited_orig.iloc[i]
            changed: dict = {}
            for db_col, key in _COL_TO_KEY.items():
                old = orig_row.get(db_col)
                new = edited_row.get(db_col)
                old_na = old is None or (isinstance(old, float) and pd.isna(old))
                new_na = new is None or (isinstance(new, float) and pd.isna(new))
                if old_na and new_na:
                    continue
                if new != old:
                    changed[key] = None if new_na else new
            if changed:
                nm = str(orig_row["ingredient_name"])
                update_cached_nutrients(nm, changed)
                _mirror_to_local(nm, changed, orig_row)
                saved += 1
        if saved:
            st.success(f"已保存 {saved} 条修改")
            st.rerun()
        else:
            st.info("未检测到任何变更")

    st.divider()
    del_name = st.selectbox(
        "删除食材缓存（操作不可逆）",
        ["（选择食材）"] + list(orig_df["ingredient_name"]),
        label_visibility="visible",
    )
    if del_name != "（选择食材）" and st.button("🗑️ 删除此缓存", type="secondary"):
        invalidate_cache(del_name)
        st.success(f"「{del_name}」缓存已删除，下次查询将重新请求 USDA")
        st.rerun()


# ── Tab 4: 全日营养 (Phase 7) ─────────────────────────────────

_FRUITS_BASE = [
    "苹果", "香蕉", "橙子", "草莓", "葡萄", "蓝莓", "猕猴桃", "西瓜",
    "芒果", "菠萝", "桃子", "樱桃", "梨", "火龙果", "哈密瓜",
    "荔枝", "柚子", "黑莓", "香瓜",
]
_CUSTOM_FRUITS_KEY = "custom_fruits"


def _load_custom_fruits() -> list:
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           (_CUSTOM_FRUITS_KEY,)).fetchone()
    finally:
        conn.close()
    if not row:
        return []
    try:
        return json.loads(row["value"])
    except (json.JSONDecodeError, TypeError):
        return []


def get_fruits_list() -> list:
    """Built-in fruits plus any the user typed in, so additions survive restarts.
    `accept_new_options` alone would only keep a new fruit for that one session."""
    return _FRUITS_BASE + [f for f in _load_custom_fruits() if f not in _FRUITS_BASE]


def remember_new_fruits(selected: list) -> None:
    """Persist fruits typed straight into the multiselect."""
    known = set(get_fruits_list())
    new = [f for f in (selected or []) if f and f not in known]
    if not new:
        return
    custom = _load_custom_fruits() + new
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                     (_CUSTOM_FRUITS_KEY, json.dumps(custom, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()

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


def _meal_card(title: str, ings: list, detail_lines: list) -> None:
    """Default-meal summary, computed from the ingredient list like every other
    meal — no separate hardcoded numbers that can drift from the real data."""
    n, _ = calc_nutrition_with_breakdown(ings)
    with st.expander(title, expanded=False):
        for line in detail_lines:
            st.caption(f"• {line}")
        if n.missing:
            st.warning(f"⚠️ 未查到营养数据（按 0 计）：{'、'.join(n.missing)}")
    c = st.columns(4)
    c[0].metric("热量",   f"{n.kcal:.0f} kcal")
    c[1].metric("蛋白质", f"{n.protein:.1f} g")
    c[2].metric("脂肪",   f"{n.fat:.1f} g")
    c[3].metric("碳水",   f"{n.carbs:.1f} g")
    st.caption(f"钠 {n.sodium:.0f} mg · 纤维 {n.fiber:.1f} g · "
               f"镁 {n.magnesium:.0f} mg · 维A {n.vita:.0f} µg")


# ── 备餐控制台 cross-page persistence ─────────────────────────
# These are widget keys, and Streamlit garbage-collects a widget's state on any
# run where that widget is not rendered. 今日规划 and 营养分析 both render them so
# hopping between those two is safe, but visiting ANY third page (库存, 菜谱库…)
# silently wipes them: the user's 临时加菜 / 主食 / 水果 vanish and the daily
# nutrition log is then saved without that food. Mirroring into plain (non-widget)
# keys makes the values survive; the widgets re-seed from the mirror.
_FD_KEYS = (
    "fd_bfst_skip", "fd_bfst_custom_txt", "fd_lunch_skip", "fd_lunch_custom_txt",
    "fd_staple_choice", "fd_staple_g", "fd_staple_custom_txt",
    "fd_fruits", "fd_fruit_g", "fd_dinner_addons_txt", "fd_dinner_solo_txt",
)


def restore_fd_state() -> None:
    """Re-seed 备餐控制台 keys from the mirror. Must run BEFORE those widgets render."""
    for k in _FD_KEYS:
        mirror = f"_keep_{k}"
        if k not in st.session_state and mirror in st.session_state:
            st.session_state[k] = st.session_state[mirror]


def remember_fd_state() -> None:
    """Mirror current 备餐控制台 values. Run AFTER those widgets render."""
    for k in _FD_KEYS:
        if k in st.session_state:
            st.session_state[f"_keep_{k}"] = st.session_state[k]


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

    staple_ings = []
    if staple_choice == "🍚 白米饭":
        staple_ings = [{"name": "米饭", "amount": float(staple_g), "unit": "g",
                        "intake_ratio": 1.0}]
    elif staple_choice == "✏️ 自定义" and staple_custom_txt:
        staple_ings = _parse_placeholder(staple_custom_txt)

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
        staple_ings=staple_ings,
    )


def compute_fullday(*, bfst_skip=False, bfst_custom_ings=None,
                    lunch_skip=False, lunch_custom_ings=None,
                    fruits=None, fruit_g=65, rids=None, plan_ph=None,
                    addon_ings=None, solo_ings=None, staple_ings=None) -> dict:
    """The arithmetic, on explicit inputs — no session state, no widgets.

    custom_ings=None means "ate the usual"; an empty list means the same. Pass
    skip=True for a meal that did not happen.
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

    total    = _add_nutr(bfst_n, fruit_n, lunch_n, dinner_n, solo_n, staple_n)
    # Daily supplements land on top of everything eaten (see get_supplements).
    supp = get_supplements()
    for k, v in supp.items():
        if k in total:
            total[k] = total[k] + float(v or 0)
    snapshot = list(dict.fromkeys(bfst_names + sel_fruits + lunch_names
                                  + dinner_names + solo_names + staple_names))

    return {
        "total": total, "supplements": supp, "bfst": bfst_n, "fruit": fruit_n,
        "lunch": lunch_n, "dinner": dinner_n, "solo": solo_n, "staple": staple_n,
        "bfst_skip": bfst_skip, "lunch_skip": lunch_skip,
        "bfst_custom_ings": bfst_custom_ings, "lunch_custom_ings": lunch_custom_ings,
        "staple_ings": staple_ings, "solo_ings": solo_ings,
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


def _do_compute_fullday() -> None:
    """UI wrapper: spinner + write to session state + rerun."""
    with st.spinner("计算全日营养…"):
        result = compute_fullday_silent()
    st.session_state["fd_result"] = result
    try:
        _add_pending(result.get("missing"))
    except Exception:
        pass   # bookkeeping only; never block the result
    st.rerun()


# ── 🗣️ 一句话记一天 ─────────────────────────────────────────
# One spoken sentence (typed, or arriving as ?log=… from an iPhone shortcut)
# → Gemini → prefilled 备餐控制台. It ONLY prefills the form; the user still
# reviews and presses 计算 / 保存. Nothing here touches daily_logs.
#
# Widget-key discipline (CLAUDE.md 25): the fd_* keys are widgets rendered
# further down this same tab, so a button handler must not assign to them
# directly. The handler parks the result in a plain key (fd_pending_prefill)
# and reruns; _apply_pending_prefill() then writes the values at the top of
# the next run, before any fd_* widget exists, together with their _keep_
# mirrors — otherwise the next page switch would restore the OLD mirror over
# the prefill.
_DAYLOG_TXT_KEY  = "fd_daylog_txt"
_DAYLOG_FORM_DEFAULTS = {
    "fd_bfst_skip": False, "fd_bfst_custom_txt": "",
    "fd_lunch_skip": False, "fd_lunch_custom_txt": "",
    "fd_fruits": ["苹果", "香蕉", "蓝莓"], "fd_fruit_g": 65,
    "fd_dinner_addons_txt": "", "fd_dinner_solo_txt": "",
    "fd_staple_choice": "🍚 白米饭",
}


def _current_fd_values() -> dict:
    """What the form shows right now (widget value, else mirror, else default)."""
    out = dict(_DAYLOG_FORM_DEFAULTS)
    for k in _FD_KEYS:
        if k in st.session_state:
            out[k] = st.session_state[k]
        elif f"_keep_{k}" in st.session_state:
            out[k] = st.session_state[f"_keep_{k}"]
    return out


def _unknown_foods(parsed: dict) -> list:
    """Meal items from a parsed day that no lookup tier knows (cache or
    local_nutrition.json). USDA is not consulted: that is a network call and
    these are mostly Chinese dish names it would not have anyway."""
    names = []
    for meal in ("breakfast", "lunch", "dinner"):
        for it in (parsed.get(meal) or {}).get("items") or []:
            n = (it.get("name") or "").strip()
            if n and n not in names:
                names.append(n)
    if not names:
        return []
    known = set(get_all_cached_names())
    try:
        from utils.nutrition_lookup import _LOCAL_PATH
        with open(_LOCAL_PATH, encoding="utf-8") as f:
            known |= {k for k in json.load(f) if not k.startswith("_")}
    except Exception:
        pass
    return [n for n in names if n not in known]


def _run_daylog_parse(text: str) -> None:
    """Gemini → plan_prefill → park the result for the next run.

    Errors are stored, not raised: the caller reruns right after, and an
    st.error() drawn now would be thrown away with the rest of this run
    (CLAUDE.md 33d)."""
    from utils.day_parser import parse_day_text, plan_prefill
    st.session_state.pop("fd_daylog_err", None)
    try:
        parsed = parse_day_text(text, get_fruits_list())
        values, diff = plan_prefill(parsed, _current_fd_values())
        unknown = _unknown_foods(parsed)
        if unknown:
            diff.append("⚠️ 不在营养库、计算时会按 0 计：" + "、".join(unknown)
                        + "（点「📊 计算」后可一键让 AI 补）")
    except Exception as e:  # quota, bad JSON, missing key — all land here
        st.session_state["fd_daylog_err"] = f"解析失败：{e}"
        return
    if not values and not diff:
        st.session_state["fd_daylog_err"] = "没解析出任何餐次，换个说法再试一次？"
        return
    st.session_state["fd_pending_prefill"] = {"values": values, "diff": diff}


def _apply_pending_prefill() -> None:
    """Write a parked prefill into the fd_* keys AND their mirrors.
    Must run after restore_fd_state() and before any fd_* widget renders."""
    pend = st.session_state.pop("fd_pending_prefill", None)
    if not pend:
        return
    for k, v in pend["values"].items():
        if k not in _FD_KEYS:       # never let the parser invent keys
            continue
        st.session_state[k] = v
        st.session_state[f"_keep_{k}"] = v
    st.session_state["fd_daylog_diff"] = list(pend["diff"])


def _handle_daylog_query_param() -> bool:
    """?log=<text> from a phone shortcut: seed the text box and parse once.

    Returns True when a parse was just triggered (caller reruns). The handled
    text is remembered so a browser refresh — which re-sends the same URL
    until Streamlit drops the param — doesn't re-parse and re-prefill over
    the user's edits."""
    log = st.query_params.get("log")
    if not log or not log.strip():
        return False
    if st.session_state.get("fd_daylog_handled") == log:
        st.query_params.pop("log", None)
        return False
    st.session_state["fd_daylog_handled"] = log
    st.session_state[_DAYLOG_TXT_KEY] = log      # text_area not yet created this run
    _run_daylog_parse(log)
    st.query_params.pop("log", None)
    return True


def _daylog_expander() -> None:
    has_state = ("fd_daylog_diff" in st.session_state
                 or "fd_daylog_err" in st.session_state)
    with st.expander("🗣️ 一句话记一天（说两句，自动预填下面的表单）", expanded=has_state):
        st.caption("只预填、不保存：解析完请往下核对，再点「📊 计算」和「💾 保存」。"
                   "外食的克重是按常见份量估的。")
        st.text_area(
            "今天吃了什么", key=_DAYLOG_TXT_KEY, height=90, label_visibility="collapsed",
            placeholder=("今天早餐外食，吃了一个牛肉饼和一杯豆浆；午餐 default；"
                         "水果是苹果和蓝莓；晚餐也是外食，一碗牛腩面。\n"
                         "早餐 default，水果香蕉、苹果，晚餐按今日规划。"),
        )
        if st.button("🤖 解析并预填", key="fd_daylog_go", type="primary"):
            txt = (st.session_state.get(_DAYLOG_TXT_KEY) or "").strip()
            if not txt:
                st.session_state["fd_daylog_err"] = "先说点什么再解析喵 🐾"
            else:
                st.session_state.pop("fd_daylog_diff", None)
                with st.spinner("解析中…"):
                    _run_daylog_parse(txt)
            st.rerun()

        if err := st.session_state.get("fd_daylog_err"):
            st.error(err)
            if st.button("✕ 关闭", key="fd_daylog_err_dismiss"):
                st.session_state.pop("fd_daylog_err", None)
                st.rerun()

        if diff := st.session_state.get("fd_daylog_diff"):
            st.success("✅ 已预填，改了这些（往下核对，不对就直接改表单）：")
            st.markdown("\n".join(f"- {line}" for line in diff))
            if st.button("✕ 知道了", key="fd_daylog_diff_dismiss"):
                st.session_state.pop("fd_daylog_diff", None)
                st.rerun()


def _tab_fullday() -> None:
    restore_fd_state()   # values may have been GC'd while the user was on another page
    if _handle_daylog_query_param():
        st.rerun()
    _apply_pending_prefill()   # before ANY fd_* widget below is created
    _daylog_expander()
    st.caption("全日数据均为每人。早午餐可跳过或自定义，晚餐从今日规划导入（÷2 取每人份）。")

    # ── Breakfast ─────────────────────────────────────────────
    st.subheader("🌅 早餐")
    bfst_skip = st.toggle("今日不在家吃早饭", key="fd_bfst_skip")
    if not bfst_skip:
        _meal_card("食材明细（杂粮粥 + 鸡蛋 + 欧蕾）", _BFST_INGS, _BFST_DETAIL)
        with st.expander("✏️ 特殊情况：自定义食材（覆盖默认值）"):
            st.caption("每行 `食材名  数量  单位`，留空则使用默认估算值")
            st.text_area("早餐食材", height=90, key="fd_bfst_custom_txt",
                         label_visibility="collapsed",
                         placeholder="鸡蛋 60 g\n全麦面包 80 g\n花生酱 15 g")

    # ── Fruit picker ──────────────────────────────────────────
    st.subheader("🍎 今日水果")
    st.caption("每日 2–3 种，每种约 60–70g")
    c1, c2 = st.columns([4, 1])
    c1.multiselect("今日水果", get_fruits_list(), default=["苹果", "香蕉", "蓝莓"],
                   key="fd_fruits", label_visibility="collapsed",
                   accept_new_options=True,
                   placeholder="选择或直接输入新水果（会被记住）")
    c2.number_input("每种(g)", min_value=30, max_value=200, value=65, step=5, key="fd_fruit_g")
    remember_new_fruits(st.session_state.get("fd_fruits"))

    # ── Lunch ─────────────────────────────────────────────────
    st.subheader("🕛 午餐")
    lunch_skip = st.toggle("今日不在家吃午饭", key="fd_lunch_skip")
    if not lunch_skip:
        _meal_card("食材明细（高蛋白可可饮 + 坚果）", _LUNCH_INGS, _LUNCH_DETAIL)
        with st.expander("✏️ 特殊情况：自定义食材（覆盖默认值）"):
            st.caption("每行 `食材名  数量  单位`")
            st.text_area("午餐食材", height=80, key="fd_lunch_custom_txt",
                         label_visibility="collapsed",
                         placeholder="沙拉 200 g\n鸡胸肉 150 g\n橄榄油 10 ml")

    # ── Dinner ────────────────────────────────────────────────
    st.subheader("🌙 晚餐菜肴")
    rids = st.session_state.get("plan_rids", [])
    if rids:
        for rid in rids:
            r = get_recipe(rid)
            if not r:
                continue
            serving_pct = int(float(r.get("serving_ratio") or 1.0) * 100)
            st.caption(f"**{r['name']}** ·  个人份量 {serving_pct}%  ·  营养 ÷2 取每人份")
    else:
        st.info("今日规划为空，您也可以在此直接输入临时菜品进行计算。")
        
    with st.expander("➕ 临时加菜 (Add-ons)", expanded=False):
        st.caption("今晚临时往锅里加的配菜（如酸菜鱼里的莴笋片、打个鸡蛋等）。填写 **总克数**，计算时会自动同菜谱一起 ÷ 2 算作每人份。")
        st.text_area(
            "① 两人共用（填总克数，会 ÷2）",
            height=80,
            key="fd_dinner_addons_txt",
            placeholder="莴笋 150 g\n金针菇 100 g\n午餐肉 50 g"
        )
        st.caption("🍽️ 今天在外面吃、或某样只有你吃 → 用下面这栏，填**你自己吃的量**，不会再 ÷2。")
        st.text_area(
            "② 外食 / 只有我吃的（不除以 2）",
            height=80,
            key="fd_dinner_solo_txt",
            placeholder="牛肉面 500 g\n煎饺 6 个"
        )
        _warn_unparsed(("临时加菜", "fd_dinner_addons_txt"),
                       ("外食", "fd_dinner_solo_txt"))

    # ── Dinner staple ─────────────────────────────────────────
    st.subheader("🍚 晚餐主食（每人）")
    st.radio("主食", ["🍚 白米饭", "🚫 不吃主食", "✏️ 自定义"],
             horizontal=True, key="fd_staple_choice", label_visibility="collapsed")
    staple_choice = st.session_state.get("fd_staple_choice", "🍚 白米饭")
    if staple_choice == "🍚 白米饭":
        st.number_input("克数（熟米饭，每人）", min_value=50, max_value=500,
                        value=100, step=10, key="fd_staple_g")
    elif staple_choice == "✏️ 自定义":
        st.text_area("主食食材（每人份）", height=80, key="fd_staple_custom_txt",
                     label_visibility="collapsed",
                     placeholder="意大利面（熟）150 g\n乌冬面（熟）200 g")

    remember_fd_state()   # all 备餐控制台 widgets rendered above — mirror them now

    st.divider()

    # ── Calculate ─────────────────────────────────────────────
    if st.button("📊 计算今日全日营养", type="primary", width="stretch"):
        _do_compute_fullday()

    if "fd_result" not in st.session_state:
        return

    res      = st.session_state["fd_result"]
    total    = res["total"]
    bfst_n   = res["bfst"]
    fruit_n  = res["fruit"]
    lunch_n  = res["lunch"]
    dinner_n = res["dinner"]
    solo_n   = res.get("solo") or {k: 0.0 for k in _NUTR_KEYS}
    staple_n = res["staple"]

    # ── Total summary ─────────────────────────────────────────
    st.subheader("📊 全日合计（每人）")
    mc = st.columns(4)
    mc[0].metric("热量",   f"{total['kcal']:.0f} kcal")
    mc[1].metric("蛋白质", f"{total['protein']:.1f} g")
    mc[2].metric("脂肪",   f"{total['fat']:.1f} g")
    mc[3].metric("碳水",   f"{total['carbs']:.1f} g")

    # Unknown foods were being added as a confident 0 with nothing on screen to
    # say so. Most likely to bite on 外食, whose contents are by definition not
    # in the ingredient library.
    if msg := st.session_state.pop("ai_nutr_done_msg", None):
        st.success(msg + "，已重新计算 👇")
    if miss := res.get("missing"):
        st.warning(
            f"⚠️ 这 {len(miss)} 样在营养库里查不到，上面的合计把它们**按 0 计**了："
            f"**{'、'.join(miss)}**"
        )
        if err := st.session_state.get("fd_ai_err"):
            st.error(err)
        if not _ai_nutrition_preview("fullday", "fd_ai", after_commit=_do_compute_fullday):
            st.caption("模型凭自身知识给每 100g 典型值（不联网），没把握的会标 ❓ 让你自己查；"
                       "入库前你还能改数。已记进「🗄️ 食材库」的待补清单，现在不补也不会忘。")
            if st.button(f"⚡ 用 AI 补这 {len(miss)} 样", key="fd_ai_fill", type="primary"):
                st.session_state.pop("fd_ai_err", None)
                with st.spinner("Gemini 正在估算…（约 5-15 秒）"):
                    try:
                        parsed = _ai_query_nutrition("、".join(miss), names_mode=True)
                        if parsed:
                            st.session_state["ai_nutr_parsed"] = parsed
                            st.session_state["ai_nutr_origin"] = "fullday"
                        else:
                            st.session_state["fd_ai_err"] = "模型没有返回任何条目，换个说法再试？"
                    except Exception as e:
                        st.session_state["fd_ai_err"] = f"AI 估算失败：{e}"
                st.rerun()

    # ── Save ──────────────────────────────────────────────────
    today = datetime.now().strftime("%Y-%m-%d")
    if st.button("💾 保存今日记录", type="primary", width="stretch"):
        save_daily_log(
            today, total,
            res["rids"],
            list(res.get("fruits") or []),
            int(res.get("fruit_g") or 65),
            bfst_skip=res["bfst_skip"],
            bfst_custom_ings=res.get("bfst_custom_ings") or [],
            lunch_skip=res["lunch_skip"],
            lunch_custom_ings=res.get("lunch_custom_ings") or [],
            staple_ings=res.get("staple_ings") or [],
            addon_ings=res.get("addon_ings") or [],
            solo_ings=res.get("solo_ings") or [],
            ingredients_snapshot=res.get("snapshot") or [],
        )
        st.success(f"✅ {today} 记录已保存")

    # ── Per-meal breakdown ────────────────────────────────────
    with st.expander("📋 各餐明细"):
        tbl_keys  = ["kcal", "protein", "fat", "carbs", "sodium", "fiber"]
        tbl_heads = ["热量(kcal)", "蛋白质(g)", "脂肪(g)", "碳水(g)", "钠(mg)", "纤维(g)"]
        rows = []
        for label, d in [
            ("🌅 早餐",    bfst_n),
            ("🍎 水果",    fruit_n),
            ("🕛 午餐",    lunch_n),
            ("🌙 晚餐/人", dinner_n),
            # solo_n is part of `total`; leaving it out of this table meant the
            # rows didn't add up to 合计 and the gap had nowhere to come from.
            ("🍽️ 外食/人", solo_n),
            ("🍚 主食/人", staple_n),
            ("📊 合计",    total),
        ]:
            row = {"餐次": label}
            for k, h in zip(tbl_keys, tbl_heads):
                row[h] = round(float(d.get(k, 0.0)), 1)
            rows.append(row)
        st.dataframe(rows, width="stretch", hide_index=True)

    # ── DRI bars ──────────────────────────────────────────────
    st.divider()
    st.subheader("全日 DRI 达成率（每人）")
    
    prot_dri_1p = _dri()["protein"]   # same target as the 全日营养 bars

    for label, key, unit, warn in [
        ("热量",     "kcal",      "kcal", False),
        ("蛋白质",   "protein",   "g",    False),
        ("脂肪",     "fat",       "g",    False),
        ("碳水",     "carbs",     "g",    False),
        ("钠",       "sodium",    "mg",   True),
        ("膳食纤维", "fiber",     "g",    False),
        ("维生素C",  "vitc",      "mg",   False),
        ("铁",       "iron",      "mg",   False),
        ("钙",       "calcium",   "mg",   False),
        ("钾",       "potassium", "mg",   False),
        ("维生素D",  "vitd",      "µg",   False),
        ("维生素A",  "vita",      "µg",   False),
        ("镁",       "magnesium", "mg",   False),
        ("锌",       "zinc",      "mg",   False),
    ]:
        target = prot_dri_1p if key == "protein" else _dri().get(key, 1.0)
        _bar(label, total.get(key, 0.0), target, unit, warn_over=warn)
        if key == "fat":
            # total[] is already per-person here, so no further division.
            _render_fat_breakdown(
                total.get("fat", 0.0), total.get("satfat", 0.0),
                total.get("monofat", 0.0), total.get("polyfat", 0.0),
                total.get("fat_detailed", 0.0), _dri(), scope="今日",
            )

    # ── AI Nutrition Advisor ───────────────────────────────────
    st.divider()
    try:
        from utils.nutrition_advisor import get_nutrition_advice, calls_remaining
        _advisor_ok = True
    except Exception:
        _advisor_ok = False

    if _advisor_ok:
        remaining = calls_remaining()
        with st.expander(f"🤖 听听 AI 怎么说（今日剩余 {remaining} 次）", expanded=False):
            if remaining <= 0:
                st.info("今日 AI 建议次数已用完，明天再来。")
            else:
                dinner_names = []
                rids_now = st.session_state.get("plan_rids", [])
                for rid in rids_now:
                    r = get_recipe(rid)
                    if r:
                        dinner_names.append(r["name"])
                if st.button("✨ 获取今日营养建议", type="primary", width="stretch",
                             key="ai_advice_btn"):
                    with st.spinner("AI 营养师正在分析…"):
                        advice = get_nutrition_advice(total, dinner_names, _dri())
                    st.session_state["ai_advice"] = advice
                    st.rerun()
                if "ai_advice" in st.session_state:
                    st.markdown(st.session_state["ai_advice"])


# Same 14 nutrients the 全日营养 bars show, so the two views can't disagree —
# daily_logs already stored all of them, the heatmap just wasn't displaying
# 钾/维D/维A/镁/锌. The numeric column is only a fallback: live targets come
# from _dri(), which follows the user's calorie goal and macro split.
# 饱和脂肪 is warn_over (a ceiling, like sodium) rather than a goal to hit.
_HISTORY_DRI = [
    ("kcal",      "热量",   2000, False),
    ("protein",   "蛋白质",   50, False),
    ("fat",       "脂肪",     65, False),
    ("satfat",    "饱和脂肪", 22, True),    # ceiling ≈10% of energy
    ("carbs",     "碳水",    300, False),
    ("sodium",    "钠",     2300, True),   # warn_over → lower is better
    ("fiber",     "纤维",     25, False),
    ("vitc",      "维C",      90, False),
    ("iron",      "铁",       10, False),
    ("calcium",   "钙",     1000, False),
    ("potassium", "钾",     4700, False),
    ("vitd",      "维D",      15, False),
    ("vita",      "维A",     800, False),
    ("magnesium", "镁",      350, False),
    ("zinc",      "锌",       10, False),
]


def _log_meal_sources(log: dict) -> list:
    """Rebuild a logged day's meals as (label, ingredients, divisor) triples.

    Everything needed is already stored: breakfast/lunch mode + custom lists,
    dinner_recipe_ids, dinner_staple, and the fruit list in dinner_placeholder.
    Dinner dishes are cooked for two, hence divisor 2 — same rule as
    compute_fullday_silent, just replayed from the record instead of session state.

    临时加菜 and 外食 are now stored with their amounts in the
    dinner_placeholder blob, so they replay too. Records written before that
    only carry their names in ingredients_snapshot; for those the reconstruction
    still comes out lower than the stored total, and the detail view reports the
    difference rather than quietly showing the smaller number.
    """
    out = []
    for icon, meal, col, default_ings in (("🌅", "早餐", "breakfast", _BFST_INGS),
                                          ("🕛", "午餐", "lunch",     _LUNCH_INGS)):
        raw = log.get(col)
        if not raw:
            # No stored blob at all — genuinely unknown. Falling back to "default"
            # here would invent a breakfast for a day that recorded none.
            continue
        blob = json.loads(raw)
        mode = blob.get("mode", "default")
        if mode == "skip":
            continue
        ings = blob.get("custom") if mode == "custom" else default_ings
        if not ings:
            continue
        # Say which it was. A bare "早餐" tells you nothing you didn't already
        # know — the whole point of opening a day is seeing what was eaten.
        label = f"{icon} {'常规' if mode != 'custom' else '自定义'}{meal}"
        out.append((label, ings, 1.0))

    extra = json.loads(log.get("dinner_placeholder") or "{}")
    fruits, fruit_g = extra.get("fruits") or [], float(extra.get("fruit_g_each") or 65)
    if fruits:
        out.append(("🍎 水果",
                    [{"name": f, "amount": fruit_g, "unit": "g", "intake_ratio": 1.0}
                     for f in fruits], 1.0))

    for rid in json.loads(log.get("dinner_recipe_ids") or "[]"):
        r = get_recipe(rid)
        if r is None:
            continue
        out.append((f"🌙 {r['name']}", recipe_ings_for_two(rid, r), 2.0))

    # Shared with the dishes, so same divisor; 外食 is already a single portion.
    if addons := (extra.get("addon_ings") or []):
        out.append(("➕ 临时加菜", addons, 2.0))
    if solo := (extra.get("solo_ings") or []):
        out.append(("🍽️ 外食 / 只有我吃的", solo, 1.0))

    staple = json.loads(log.get("dinner_staple") or "[]")
    if staple:
        out.append(("🍚 主食", staple, 1.0))
    return out


# Nutrients worth asking "where did this come from?" about, with display units.
# The fat breakdown is listed alongside total fat: "脂肪 62g" rarely tells you
# what to change, while "牛奶贡献了一半的饱和脂肪" does.
_ATTRIB_CHOICES = [
    ("satfat", "饱和脂肪", "g"), ("kcal", "热量", "kcal"), ("protein", "蛋白质", "g"),
    ("fat", "脂肪（总）", "g"), ("monofat", "单不饱和脂肪", "g"),
    ("polyfat", "多不饱和脂肪", "g"),
    ("carbs", "碳水", "g"), ("sodium", "钠", "mg"),
    ("fiber", "膳食纤维", "g"), ("calcium", "钙", "mg"), ("iron", "铁", "mg"),
    ("vitc", "维生素C", "mg"),
    ("vita", "维生素A", "µg"), ("vitd", "维生素D", "µg"),
    ("magnesium", "镁", "mg"), ("zinc", "锌", "mg"), ("potassium", "钾", "mg"),
]
# Shown as DRI bars; the rest of _ATTRIB_CHOICES is attribution-only. 单/多不饱和
# have no target to hit — they are read as a share of total fat, not a goal.
_BAR_SKIP = {"monofat", "polyfat"}


def _attribute_nutrient(sources: list, key: str) -> tuple:
    """Per-ingredient contribution of one nutrient. Returns (rows, total, uncovered).

    `uncovered` lists ingredients carrying the parent nutrient but no data for
    this one — for 饱和脂肪 that is the difference between "you ate little" and
    "we can't see it", which is the whole reason this view exists.
    """
    rows, total, uncovered = [], 0.0, []
    for label, ings, div in sources:
        for ing in ings:
            grams = to_grams(ing.get("amount"), ing.get("unit", "g"))
            if not grams:
                continue
            grams = grams * float(ing.get("intake_ratio", 1.0)) / div
            n = lookup_ingredient(ing["name"])
            if n is None:
                continue
            val = getattr(n, key, None)
            if val is None:
                if (n.fat or 0) > 0 and key in ("satfat", "monofat", "polyfat"):
                    uncovered.append((ing["name"], label, (n.fat or 0) * grams / 100))
                continue
            amount = val * grams / 100.0
            if amount > 0:
                # Condiments land well under 1 g per person after the ÷2; "%.0f"
                # rendered those as "0 g" next to a real sodium figure.
                qty = f"{grams:.0f} g" if grams >= 10 else f"{grams:.1f} g"
                rows.append({"食材": ing["name"], "餐次": label,
                             "用量": qty, "_v": amount})
                total += amount
    rows.sort(key=lambda r: -r["_v"])
    return rows, total, uncovered


def _day_detail(log: dict) -> None:
    """Full breakdown of one logged day."""
    stored = json.loads(log["total_nutrients_json"]) if log.get("total_nutrients_json") else {}
    sources = _log_meal_sources(log)

    if not sources:
        st.info("这条记录没有可还原的餐次明细（可能保存时早午餐都跳过且没有晚餐菜谱）。")

    # One line per meal with its actual contents, instead of a row of bare
    # labels that just repeat the word "早餐".
    for lbl, ings, div in sources:
        names = "、".join(dict.fromkeys(i["name"] for i in ings if i.get("name")))
        share = "　_(整锅，每人 ÷2)_" if div != 1.0 else ""
        st.caption(f"**{lbl}**　{names}{share}")

    mc = st.columns(4)
    mc[0].metric("热量",   f"{stored.get('kcal', 0):.0f} kcal")
    mc[1].metric("蛋白质", f"{stored.get('protein', 0):.1f} g")
    mc[2].metric("脂肪",   f"{stored.get('fat', 0):.1f} g")
    mc[3].metric("碳水",   f"{stored.get('carbs', 0):.1f} g")

    # DRI bars against today's targets, from the stored totals
    dri = _dri()
    with st.expander("📊 当日 DRI 达成率", expanded=False):
        st.caption("对照的是**当前**设置的热量目标与供能比；改设置后这里会跟着变。")
        for key, label, unit in _ATTRIB_CHOICES:
            if key not in stored or key in _BAR_SKIP:
                continue
            target = dri.get(key)
            if key == "satfat":
                target = dri["kcal"] * _SATFAT_ENERGY_LIMIT / 9.0
            if not target:
                continue
            _bar(label, float(stored.get(key) or 0), target, unit,
                 warn_over=key in ("sodium", "satfat"))

    # Where did nutrient X come from?
    st.markdown("**🔍 某个营养素来自哪些食材**")
    opts = [(k, cn, u) for k, cn, u in _ATTRIB_CHOICES if k in stored or not stored]
    sel = st.selectbox(
        "看哪一项", opts, format_func=lambda x: x[1],
        key=f"detail_nutr_{log['date']}", label_visibility="collapsed",
    )
    key, cn, unit = sel
    rows, total, uncovered = _attribute_nutrient(sources, key)
    if not rows:
        st.caption(f"没有食材记录到{cn}。")
        return

    for r in rows:
        r[cn] = f"{r['_v']:.2f} {unit}"
        r["占比"] = f"{100 * r['_v'] / total:.0f}%"
    st.dataframe([{k: v for k, v in r.items() if k != "_v"} for r in rows][:15],
                 width="stretch", hide_index=True)

    saved = float(stored.get(key) or 0)
    st.caption(f"逐食材合计 **{total:.1f} {unit}**　·　保存时记录的是 **{saved:.1f} {unit}**")
    if saved and abs(total - saved) / max(saved, 1e-9) > 0.05:
        why = ("　⚠️ 两者不一致。明细是用**现在**的食材营养库重算的，"
               "而记录里存的是当天保存那一刻的值——中间补过或修正过食材数据就会差。")
        # Only records from before 临时加菜/外食 were stored with their grams
        # (the blob then had no addon_ings key) lose those meals on replay.
        # Newer records rebuild in full, so don't blame them for the gap.
        if "addon_ings" not in json.loads(log.get("dinner_placeholder") or "{}"):
            why += "另外这是早期格式的记录，「临时加菜 / 外食」只留了名字、没留克重，无法还原。"
        st.caption(why)
    if uncovered:
        tot_fat = sum(f for _, _, f in uncovered)
        st.caption(f"　⚠️ 另有 {len(uncovered)} 种食材含脂肪共 {tot_fat:.1f} g 但没有细分数据，"
                   f"未计入上表：{'、'.join(n for n, _, _ in uncovered[:6])}"
                   + ("…" if len(uncovered) > 6 else ""))


def _tab_history() -> None:
    logs = get_recent_logs_full(14)
    if not logs:
        st.info("暂无历史记录。在「🌅 全日营养」标签页计算并点击「💾 保存今日记录」。")
        return

    # ── Recent log table ──────────────────────────────────────
    # "最近 N 天" was wrong: these are the most recent N *records*, which can be
    # scattered over months. Say which it is.
    span = ""
    if len(logs) > 1:
        d0 = datetime.strptime(logs[-1]["date"], "%Y-%m-%d").date()
        d1 = datetime.strptime(logs[0]["date"], "%Y-%m-%d").date()
        span = f"，跨 {(d1 - d0).days + 1} 天"
    st.caption(f"最近 {len(logs)} 次记录{span}")
    tbl_keys  = ["date", "total_kcal", "total_protein", "total_fat", "total_carbs", "total_sodium", "total_fiber"]
    tbl_heads = ["日期", "热量(kcal)", "蛋白质(g)", "脂肪(g)", "碳水(g)", "钠(mg)", "纤维(g)"]
    rows = []
    for log in logs:
        row = {}
        for k, h in zip(tbl_keys, tbl_heads):
            v = log.get(k)
            row[h] = round(float(v), 1) if v is not None and k != "date" else (v or "")
        rows.append(row)
    st.dataframe(rows, width="stretch", hide_index=True)

    if len(logs) >= 3:
        st.divider()
        kcals = [float(l.get("total_kcal") or 0) for l in reversed(logs)]
        prots = [float(l.get("total_protein") or 0) for l in reversed(logs)]
        st.caption("热量趋势（近期）")
        st.line_chart({"热量(kcal)": kcals, "蛋白质×10(g)": [p * 10 for p in prots]})

    # ── 7-day analysis ────────────────────────────────────────
    # An actual calendar window, not logs[:7]. Taking the last seven *records*
    # silently presented months of sporadic logging as "近7日" — with 9 records
    # spread over three months, "近7日" covered 89 days, and "每日平均食材"
    # divided by the number of records rather than the number of days.
    _WINDOW_DAYS = 7
    today = datetime.now().date()
    start = today - timedelta(days=_WINDOW_DAYS - 1)
    recent_7 = [l for l in logs
                if start <= datetime.strptime(l["date"], "%Y-%m-%d").date() <= today]

    st.divider()
    st.subheader(f"🔬 近{_WINDOW_DAYS}日分析")
    st.caption(f"{start:%Y-%m-%d} ~ {today:%Y-%m-%d} 这 {_WINDOW_DAYS} 天里，"
               f"有 **{len(recent_7)}** 天留下了记录。下面的统计只基于这几天。")
    if not recent_7:
        st.info(f"最近 {_WINDOW_DAYS} 天没有记录。上方表格是更早的历史，"
                "可在下方「📖 单日详情」里查看任意一天。")
        _history_detail_picker(logs)
        return

    # Ingredient diversity (only from logs that have snapshot)
    with_snap = [l for l in recent_7 if l.get("ingredients_snapshot")]
    if with_snap:
        all_names:   list = []
        all_fruits:  list = []
        daily_counts: list = []
        known_fruits = set(get_fruits_list())   # includes user-added ones
        for log in with_snap:
            snap = json.loads(log["ingredients_snapshot"])
            all_names.extend(snap)
            all_fruits.extend(s for s in snap if s in known_fruits)
            daily_counts.append(len(snap))

        unique_ings   = list(dict.fromkeys(all_names))
        unique_fruits = list(set(all_fruits))
        avg_per_day   = sum(daily_counts) / len(daily_counts)

        mc = st.columns(3)
        mc[0].metric("食材种类（合计）", f"{len(unique_ings)} 种")
        mc[1].metric("水果种类（合计）", f"{len(unique_fruits)} 种")
        # Per *recorded* day, not per calendar day — averaging over days you
        # never logged would just report how often you forget to save.
        mc[2].metric("每次记录平均食材", f"{avg_per_day:.1f} 种",
                     help=f"分母是有记录的 {len(with_snap)} 天，不是 {_WINDOW_DAYS} 天")

        if unique_ings:
            with st.expander(f"📋 食材清单（{len(unique_ings)} 种）"):
                items = sorted(set(unique_ings))
                n = 5
                for chunk in [items[i:i+n] for i in range(0, len(items), n)]:
                    cols = st.columns(n)
                    for j, name in enumerate(chunk):
                        cols[j].caption(f"• {name}")
    else:
        st.caption("暂无食材快照数据（保存记录时自动生成）")

    # DRI completion heatmap
    st.subheader("📊 DRI 达成率（近7日）")
    
    prot_dri_1p = _dri()["protein"]   # same target as the 全日营养 bars

    dri_rows = []
    for log in reversed(recent_7):
        if log.get("total_nutrients_json"):
            nutr = json.loads(log["total_nutrients_json"])
        else:
            nutr = {k: log.get(f"total_{k}", 0) for k in
                    ("kcal", "protein", "fat", "carbs", "sodium", "fiber")}

        row = {"日期": log["date"]}
        dri_now = _dri()   # kcal from settings; carbs/fat scaled to it
        for key, label, default_dri, warn_over in _HISTORY_DRI:
            # ↓ marks a ceiling, so a column can't be misread as a target missed
            label = f"{label} ↓" if warn_over else label
            # A key absent from the stored snapshot means "not tracked back then",
            # not "zero". Showing 0% would paint 饱和脂肪 green (✅ under the
            # ceiling) for every log saved before that field existed.
            if key not in nutr:
                row[label] = "—"
                continue
            val = float(nutr.get(key) or 0)
            # protein is body-weight based; everything else follows _dri() so the
            # heatmap can't disagree with the bars on the 全日营养 tab.
            actual_dri = prot_dri_1p if key == "protein" else dri_now.get(key, default_dri)
            pct = val / actual_dri * 100 if actual_dri > 0 else 0.0
            
            # Ceilings (钠, 饱和脂肪) were scored with the same 65% cutoff the
            # dinner-only sodium bar uses, so a whole day at 73% of the saturated
            # fat limit came out 🟡 — indistinguishable from "you fell short",
            # which is what 🟡 means in every other column.
            icon = ("✅" if pct < 85 else "🟡" if pct < 100 else "🔴") if warn_over \
                else ("✅" if pct >= 80 else "🟡" if pct >= 50 else "🔴")
            row[label] = f"{icon}{pct:.0f}%"
        dri_rows.append(row)

    st.dataframe(dri_rows, width="stretch", hide_index=True)
    ceilings = "、".join(lbl for _, lbl, _, w in _HISTORY_DRI if w)
    st.caption(
        f"**带 ↓ 的是上限，越低越好**（{ceilings}）：✅ <85% · 🟡 85–99%（接近上限）· 🔴 ≥100%（超标）  \n"
        "其余是目标摄入量：✅ ≥80% · 🟡 50–79% · 🔴 <50%"
    )

    _history_detail_picker(logs)


def _ings_to_text(ings: list) -> str:
    return "\n".join(
        f"{i['name']} {float(i.get('amount') or 0):g} {i.get('unit', 'g')}"
        for i in ings if i.get("name")
    )


_STAPLE_OPTS = ["🍚 白米饭", "🚫 不吃主食", "✏️ 自定义"]


def _day_editor(default_date, logs_by_date: dict) -> None:
    """Record or correct any day's meals.

    Deliberately separate from 🌅 全日营养, which is the console for *today* and
    whose inputs are the live fd_* widgets. Threading a date through that state
    machine would mean editing 8月3日 could silently change today's staple; every
    widget here is namespaced by date instead, and nothing touches fd_* or
    plan_rids.
    """
    from db.daily_log import get_daily_log

    d = st.date_input("日期", value=default_date, key="ed_date",
                      help="选一个已有记录的日子来修改，或选一个空白日子补记")
    iso = d.isoformat()
    log = logs_by_date.get(iso) or get_daily_log(iso) or {}
    K = f"ed_{iso}_"          # date in the key: switching days re-seeds every widget

    st.caption(f"✏️ 正在编辑 **{iso}**" + ("（已有记录，保存将覆盖）" if log else "（还没有记录，将新建）"))
    if iso == datetime.now().strftime("%Y-%m-%d"):
        st.caption("　ℹ️ 这是今天。日常记录建议在「🌅 全日营养」页操作，那里能直接读今日规划的菜单。")

    bf_blob = json.loads(log.get("breakfast") or "{}")
    ln_blob = json.loads(log.get("lunch") or "{}")
    extra   = json.loads(log.get("dinner_placeholder") or "{}")

    def _meal(icon: str, name: str, blob: dict, defaults: list, slug: str) -> tuple:
        mode = blob.get("mode", "default")
        idx  = {"default": 0, "custom": 1, "skip": 2}.get(mode, 0)
        pick = st.radio(f"{icon} {name}", ["常规", "自定义", "没吃"], index=idx,
                        horizontal=True, key=f"{K}{slug}_mode")
        if pick == "没吃":
            return True, None
        if pick == "常规":
            st.caption("　" + "、".join(i["name"] for i in defaults))
            return False, None
        # Prefill with the usual list so "常规 + 多个鸡蛋" is one added line
        # rather than retyping eleven ingredients.
        seed = _ings_to_text(blob.get("custom") or defaults)
        txt = st.text_area(f"{name}食材（每行 `食材名 数量 单位`）", value=seed,
                           height=140, key=f"{K}{slug}_txt")
        return False, _parse_placeholder(txt)

    bf_skip, bf_custom = _meal("🌅", "早餐", bf_blob, _BFST_INGS, "bf")
    ln_skip, ln_custom = _meal("🕛", "午餐", ln_blob, _LUNCH_INGS, "ln")

    st.markdown("**🍎 水果**")
    fc1, fc2 = st.columns([4, 1])
    fruits = fc1.multiselect("水果", get_fruits_list(), default=extra.get("fruits") or [],
                             key=f"{K}fruits", label_visibility="collapsed",
                             accept_new_options=True)
    remember_new_fruits(fruits)
    fruit_g = fc2.number_input("每种(g)", 30, 200, int(extra.get("fruit_g_each") or 65),
                               5, key=f"{K}fruit_g")

    st.markdown("**🌙 晚餐**")
    all_recipes = get_all_recipes()
    by_id = {r["id"]: r for r in all_recipes}
    stored_rids = [r for r in json.loads(log.get("dinner_recipe_ids") or "[]") if r in by_id]
    rids = st.multiselect("菜谱", list(by_id.keys()), default=stored_rids,
                          format_func=lambda i: by_id[i]["name"],
                          key=f"{K}rids", label_visibility="collapsed",
                          placeholder="选当天做的菜…")
    # Prefilled from the record like every other field here. These two were the
    # only ones hardcoded to "" — so editing a day to change, say, the fruit
    # silently recomputed it without that day's add-ons and restaurant meal.
    addon_txt = st.text_area("① 两人共用的临时加菜 —— 填**总克数**，会 ÷2",
                             value=_ings_to_text(extra.get("addon_ings") or []),
                             height=70, key=f"{K}addon",
                             placeholder="莴笋 150 g\n金针菇 100 g")
    solo_txt = st.text_area("② 🍽️ 外食 / 只有我吃的 —— 填**自己吃的量**，不除以 2",
                            value=_ings_to_text(extra.get("solo_ings") or []),
                            height=70, key=f"{K}solo",
                            placeholder="牛肉面 500 g\n煎饺 6 个")
    for lbl, txt in (("临时加菜", addon_txt), ("外食", solo_txt)):
        if dropped := _unparsed_lines(txt):
            st.caption(f"　⚠️ {lbl}有 {len(dropped)} 行读不出数量，会被忽略："
                       f"`{'` `'.join(dropped)}` —— 格式是 `名称 数量 单位`")

    st.markdown("**🍚 主食（每人）**")
    stored_staple = json.loads(log.get("dinner_staple") or "[]")
    if not stored_staple:
        s_idx, s_g = 1, 100
    elif len(stored_staple) == 1 and stored_staple[0].get("name") == "米饭":
        s_idx, s_g = 0, int(float(stored_staple[0].get("amount") or 100))
    else:
        s_idx, s_g = 2, 100
    s_pick = st.radio("主食", _STAPLE_OPTS, index=s_idx, horizontal=True,
                      key=f"{K}staple", label_visibility="collapsed")
    if s_pick == "🍚 白米饭":
        s_g = st.number_input("克数（熟米饭）", 50, 500, s_g, 10, key=f"{K}staple_g")
        staple_ings = [{"name": "米饭", "amount": float(s_g), "unit": "g", "intake_ratio": 1.0}]
    elif s_pick == "✏️ 自定义":
        s_txt = st.text_area("主食食材（每人份）", value=_ings_to_text(stored_staple),
                             height=70, key=f"{K}staple_txt")
        staple_ings = _parse_placeholder(s_txt)
    else:
        staple_ings = []

    if st.button(f"💾 保存到 {iso}", type="primary", width="stretch",
                 key=f"{K}save"):
        res = compute_fullday(
            bfst_skip=bf_skip, bfst_custom_ings=bf_custom,
            lunch_skip=ln_skip, lunch_custom_ings=ln_custom,
            fruits=fruits, fruit_g=int(fruit_g), rids=rids,
            addon_ings=_parse_placeholder(addon_txt) if addon_txt.strip() else [],
            solo_ings=_parse_placeholder(solo_txt) if solo_txt.strip() else [],
            staple_ings=staple_ings,
        )
        save_daily_log(
            iso, res["total"], rids, fruits, int(fruit_g),
            bfst_skip=bf_skip, bfst_custom_ings=bf_custom or [],
            lunch_skip=ln_skip, lunch_custom_ings=ln_custom or [],
            staple_ings=staple_ings,
            addon_ings=res.get("addon_ings") or [],
            solo_ings=res.get("solo_ings") or [],
            ingredients_snapshot=res["snapshot"],
        )
        msg = (f"✅ {iso} 已保存：{res['total']['kcal']:.0f} kcal · "
               f"蛋白质 {res['total']['protein']:.1f}g")
        if res.get("missing"):
            msg += ("\n\n⚠️ 这些名字在营养库里查不到，**按 0 计入**了："
                    f"**{'、'.join(res['missing'])}**　"
                    "（去「🗄️ 食材库 → ⚡ AI 录入营养数据」补上，再回来重存一次）")
        st.session_state["ed_msg"] = msg
        st.rerun()


def _history_detail_picker(logs: list) -> None:
    """Pick any logged day and drill into it."""
    st.divider()
    st.subheader("📖 单日详情")
    by_date = {l["date"]: l for l in logs}

    if msg := st.session_state.pop("ed_msg", None):
        st.success(msg)

    sel = None
    if by_date:
        sel = st.selectbox(
            "选择日期", list(by_date.keys()),
            key="hist_detail_date", label_visibility="collapsed",
        )
        if sel:
            _day_detail(by_date[sel])
    else:
        st.caption("还没有任何记录。")

    with st.expander("✏️ 修改这天 / ➕ 补记某一天", expanded=not by_date):
        default_date = (datetime.strptime(sel, "%Y-%m-%d").date() if sel
                        else datetime.now().date())
        _day_editor(default_date, by_date)


# ── Entry point ───────────────────────────────────────────────

def show() -> None:
    st.title("📊 营养分析")
    st.caption("四级降级查询：SQLite 缓存 → local_nutrition.json → USDA API → 未找到")

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        ["🌅 全日营养", "🍽️ 菜谱营养计算", "🔍 食材查询", "🗄️ 食材库", "📈 历史记录"]
    )
    with tab1:
        _tab_fullday()
    with tab2:
        _tab_calc()
    with tab3:
        _tab_lookup()
    with tab4:
        _tab_food_library()
    with tab5:
        _tab_history()