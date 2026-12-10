"""「🍽️ 菜谱营养计算」and「🔍 食材查询」tabs, plus the DRI progress-bar components
(`_bar`, `_render_fat_breakdown`) that 全日营养 and 历史记录 reuse (decisions §39)."""
import streamlit as st

from db.nutrition import get_all_cached_names, invalidate_cache
from db.recipes import get_recipe
from utils.cache import get_all_recipes_cached as get_all_recipes
from utils.nutrition_lookup import (
    MealNutrition, lookup_ingredient, calc_nutrition_with_breakdown,
)

from .settings import _SATFAT_ENERGY_LIMIT, _SODIUM_LIMIT_PER_PERSON, _SODIUM_WARN_PER_PERSON
from .engine import _dri, _parse_placeholder, _protein_target, _recipe_ings
from .library import ingredient_fix_form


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
