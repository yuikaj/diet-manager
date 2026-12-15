"""「🌅 全日营养」tab: today's console (the fd_* widgets), 🗣️ 一句话记一天 prefill,
compute / save, and the inline「⚡ 用 AI 补这 N 样」flow (decisions §10/§53/§54).

AppTest patches `views.nutrition.fullday._ai_query_nutrition` for the ⚡ flow."""
import json
import logging
import sqlite3
from datetime import datetime

import streamlit as st

from db.daily_log import save_daily_log
from db.nutrition import get_all_cached_names
from db.recipes import get_recipe
from utils.nutrition_lookup import calc_nutrition_with_breakdown

from .settings import get_fruits_list, remember_new_fruits
from .state import _FD_KEYS, remember_fd_state, restore_fd_state
from .engine import (
    _BFST_DETAIL, _BFST_INGS, _LUNCH_DETAIL, _LUNCH_INGS, _NUTR_KEYS,
    _dri, _warn_unparsed, compute_fullday_silent,
)
from .calc import _bar, _render_fat_breakdown
from .library import _add_pending, _ai_nutrition_preview, _ai_query_nutrition

_log = logging.getLogger(__name__)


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


def _do_compute_fullday() -> None:
    """UI wrapper: spinner + write to session state + rerun."""
    with st.spinner("计算全日营养…"):
        result = compute_fullday_silent()
    st.session_state["fd_result"] = result
    try:
        _add_pending(result.get("missing"))
    except (sqlite3.Error, ValueError, TypeError):
        # Bookkeeping only (待补清单): a locked DB or a corrupt stored count must
        # not block the result the user just asked for. Logged, so it is findable.
        _log.exception("待补清单记录失败")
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
    "fd_dinner_addons_txt": "", "fd_dinner_solo_txt": "", "fd_snack_txt": "",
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
    for meal in ("breakfast", "lunch", "dinner", "snack"):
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
    except (OSError, ValueError) as e:
        # Unreadable / corrupt local_nutrition.json: this hint list merely
        # over-reports (tier-2-only names show as unknown); the calculation
        # itself is unaffected, so a log line is enough.
        _log.warning("读取 local_nutrition.json 失败，「不在营养库」提示可能偏多: %s", e)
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
        # Gemini/httpx failure types are not enumerable; what matters is that
        # the user sees it (stored for the next run) and the log has the trace.
        _log.exception("一句话记一天解析失败")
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

    # ── Snacks ────────────────────────────────────────────────
    # The fifth bucket. 「晚饭正常吃了、又加了一袋薯片」 had nowhere to go: put in
    # 外食 it read as part of dinner and skewed the dinner attribution. Same
    # rule as 外食 (per person, not ÷2), just its own row and its own blob key.
    with st.expander("🍪 零食 / 加餐（每人份，不 ÷2）", expanded=False):
        st.caption("下午茶、夜宵、饭后又顺手吃的……凡是四餐之外的额外进食都记这里，"
                   "填**你自己吃的量**（看包装营养表直接抄克数最准）。")
        st.text_area(
            "零食 / 加餐",
            height=80,
            key="fd_snack_txt",
            label_visibility="collapsed",
            placeholder="薯片 50 g\n奶茶 500 g",
        )
        _warn_unparsed(("零食", "fd_snack_txt"))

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
    snack_n  = res.get("snack") or {k: 0.0 for k in _NUTR_KEYS}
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
                        # Same Gemini boundary as library.py: stored for the
                        # next run (st.rerun follows), traceback to the log.
                        _log.exception("AI 补营养估算失败")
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
            snack_ings=res.get("snack_ings") or [],
            ingredients_snapshot=res.get("snapshot") or [],
            # simple_ings / leftovers deliberately NOT passed: None keeps what
            # 「随时记一笔」 stored for today (`total` already includes them via
            # compute_fullday_silent). Passing [] here would erase them.
        )
        st.success(f"✅ {today} 记录已保存")

    # ── Per-meal breakdown ────────────────────────────────────
    with st.expander("📋 各餐明细"):
        tbl_keys  = ["kcal", "protein", "fat", "carbs", "sodium", "fiber"]
        tbl_heads = ["热量(kcal)", "蛋白质(g)", "脂肪(g)", "碳水(g)", "钠(mg)", "纤维(g)"]
        rows = []
        meal_rows = [
            ("🌅 早餐",    bfst_n),
            ("🍎 水果",    fruit_n),
            ("🕛 午餐",    lunch_n),
            ("🌙 晚餐/人", dinner_n),
            # solo_n is part of `total`; leaving it out of this table meant the
            # rows didn't add up to 合计 and the gap had nowhere to come from.
            ("🍽️ 外食/人", solo_n),
            ("🍚 主食/人", staple_n),
        ]
        # Snacks are rarer than the fixed rows; only show the row on a day that
        # had any, so the usual table keeps its shape.
        if res.get("snack_ings"):
            meal_rows.append(("🍪 零食/人", snack_n))
        meal_rows.append(("📊 合计", total))
        for label, d in meal_rows:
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
    except ImportError as e:
        # The module has no optional dependency any more (genai is imported
        # lazily inside it), so this only fires on a broken install — say so
        # instead of making the advisor section vanish without a word.
        _advisor_ok = False
        st.warning(f"🤖 AI 营养顾问不可用：{e}")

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
                    st.session_state.pop("ai_advice_err", None)
                    with st.spinner("AI 营养师正在分析…"):
                        try:
                            st.session_state["ai_advice"] = get_nutrition_advice(
                                total, dinner_names, _dri())
                        except Exception as e:
                            # get_nutrition_advice no longer returns a failure
                            # string dressed up as advice; Gemini/httpx errors
                            # land here and are shown after the rerun below.
                            _log.exception("AI 营养建议失败")
                            st.session_state["ai_advice_err"] = f"AI 建议获取失败：{e}"
                    st.rerun()
                if err := st.session_state.get("ai_advice_err"):
                    st.error(err)
                if "ai_advice" in st.session_state:
                    st.markdown(st.session_state["ai_advice"])
