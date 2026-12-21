"""📝 饮食记录 — log any day, one sentence at a time (decisions §61–63).

The 全日营养 console assumes you sit down in the evening and fill in the whole
day. This page is the other habit: say what just happened — 「午餐外食牛肉面
500 克」, 「又吃了一袋薯片」, 「昨晚吃了 2 份剩菜半只鸡」 — and only that
part of the day changes. The flow is fixed:

    parse_day_delta → merge_day → compute_fullday → [confirm card] → deduct_simple → save_daily_log

Nothing is written before the confirm button (§53's rule for LLM output
still holds: the model fills in, the user commits). The confirm step is also
the only place 简单菜 take stock out of the inventory, once, guarded by the
`deducted` flag (§61).
"""
import logging
import sqlite3
from datetime import date, timedelta

import streamlit as st

from db.daily_log import get_daily_log, save_daily_log
from db.recipes import get_recent_cooked
from utils.cache import get_all_inventory_cached, get_all_recipes_cached
from utils.day_merge import (
    day_from_log, deduct_simple, describe_extras, merge_day, to_compute_kwargs,
)
from utils.day_parser import describe_delta, parse_day_delta
from utils.meal_defaults import describe_vs_default
from views.nutrition import (
    compute_fullday, get_fruits_list, get_kcal_target, recipe_ings_for_two,
)
from views.nutrition.engine import _dri
from views.nutrition.calc import _bar
from views.nutrition.library import _ai_nutrition_preview, _ai_query_nutrition

_TXT     = "log_txt"          # the sentence box
_PENDING = "log_pending"      # parsed + merged, waiting for the confirm button
_MSG     = "log_msg"          # what the last confirm did (shown after the rerun)
_ERR     = "log_err"          # parse failure (shown after the rerun, §33d)
_HANDLED = "log_t_handled"    # last ?t= we acted on, so a refresh doesn't re-parse
_DATE    = "log_date_pick"
_CLEAR   = "log_clear_txt"    # set by confirm; honoured before the text_area is built

_DATE_CHIPS = ("昨天", "今天", "明天", "其他")
_AI_ERR  = "log_ai_err"       # ⚡ 用 AI 补 failure, shown next run


def _chip_date(pick: str, other) -> date:
    today = date.today()
    return {"昨天": today - timedelta(days=1), "今天": today,
            "明天": today + timedelta(days=1)}.get(pick, other or today)


def _flat(inventory) -> list:
    """get_all_inventory_cached() groups rows by category; the parser wants names."""
    if isinstance(inventory, dict):
        return [r for rows in inventory.values() for r in rows]
    return list(inventory or [])


def _plan_rids_for(d: date) -> list:
    """「按规划」 means today's console selection, or the published menu."""
    if d != date.today():
        return []
    rids = list(st.session_state.get("plan_rids") or [])
    if rids:
        return rids
    from views.tonight import get_today_menu
    return list((get_today_menu() or {}).get("recipe_ids") or [])


def _run_parse(text: str, chip_date: date) -> None:
    """Gemini → merge → compute, parked for the next run. Errors are parked too:
    the caller reruns right after, so anything drawn now would be lost (§33d)."""
    st.session_state.pop(_ERR, None)
    st.session_state.pop(_PENDING, None)
    today = date.today()
    recipes = get_all_recipes_cached()
    inventory = get_all_inventory_cached()
    recent = get_recent_cooked(7)
    try:
        delta = parse_day_delta(
            text, today=today, known_fruits=get_fruits_list(),
            recent_recipe_names=[r["name"] for r in recent],
            inventory_names=[i["name"] for i in _flat(inventory)],
        )
    except Exception as e:  # Gemini / httpx / JSON: the family is not enumerable
        import logging
        logging.getLogger(__name__).exception("饮食记录解析失败")
        st.session_state[_ERR] = f"解析失败：{e}"
        return
    # The sentence's own date wins; otherwise the chip the user picked.
    d = date.fromisoformat(delta["date"]) if delta.get("date") else chip_date
    day = day_from_log(get_daily_log(d.isoformat()))
    merged = merge_day(day, delta, recipes_by_name={r["name"]: r for r in recipes},
                       recent_recipes=recent, plan_rids=_plan_rids_for(d))
    res = compute_fullday(**to_compute_kwargs(
        merged, inventory=inventory, recipe_ings_for_two_fn=recipe_ings_for_two))
    st.session_state[_PENDING] = {
        "date": d.isoformat(), "text": text, "delta": delta,
        "merged": merged, "res": res,
        "existed": bool(get_daily_log(d.isoformat())),
    }


def _recompute_pending() -> None:
    """After 「⚡ 用 AI 补」 wrote new rows to the nutrition cache, price the
    parked day again so the card's total and missing list reflect them. The
    merged day itself is unchanged — only the lookups behind it are."""
    p = st.session_state.get(_PENDING)
    if not p:
        return
    p["res"] = compute_fullday(**to_compute_kwargs(
        p["merged"], inventory=get_all_inventory_cached(),
        recipe_ings_for_two_fn=recipe_ings_for_two))
    st.session_state[_PENDING] = p


def _missing_block(p: dict) -> None:
    """The 「不在营养库」 part of the card: name them, offer the same ⚡ AI fill
    the 全日营养 tab has, and recompute before the user decides to 记上."""
    if msg := st.session_state.pop("ai_nutr_done_msg", None):
        st.success(msg + "，合计已重算 👇")
    miss = p["res"].get("missing") or []
    if not miss:
        return
    st.warning(f"⚠️ 这 {len(miss)} 样不在营养库，上面的合计把它们**按 0 计**了：**{'、'.join(miss)}**")
    if err := st.session_state.get(_AI_ERR):
        st.error(err)
    # origin "log": st.tabs is not involved here, but the preview still keys
    # on origin so a table parked by another page never shows up on this one.
    if _ai_nutrition_preview("log", "log_ai", after_commit=_recompute_pending):
        return
    if st.button(f"⚡ 用 AI 补这 {len(miss)} 样，再记", key="log_ai_fill", width="stretch"):
        st.session_state.pop(_AI_ERR, None)
        with st.spinner("Gemini 正在估算…（约 5-15 秒）"):
            try:
                parsed = _ai_query_nutrition("、".join(miss), names_mode=True)
                if parsed:
                    st.session_state["ai_nutr_parsed"] = parsed
                    st.session_state["ai_nutr_origin"] = "log"
                else:
                    st.session_state[_AI_ERR] = "模型没有返回任何条目，换个说法再试？"
            except Exception as e:  # Gemini boundary, same as fullday.py; traceback to the log
                import logging
                logging.getLogger(__name__).exception("饮食记录 AI 补营养失败")
                st.session_state[_AI_ERR] = f"AI 估算失败：{e}"
        st.rerun()


def _confirm(p: dict) -> None:
    """The one write: stock first (flags `deducted`), then the row.

    The two writes are not atomic, so the post-deduction list is parked back
    into `_PENDING` *before* the row is written. If `save_daily_log` raises,
    the card stays up carrying `deducted: True` for what already left the
    shelf, and the retry only writes the row. Without that, a failed save
    re-deducted on the next click — the 「只扣一次」 invariant (§22/§61) broken
    from the other side, with stock gone and no row to show for it (§67).
    """
    merged, res, iso = p["merged"], p["res"], p["date"]
    new_simple, lines = deduct_simple(merged["simple_ings"], get_all_inventory_cached())
    merged["simple_ings"] = new_simple
    lines = list(p.get("deduct_lines") or []) + lines      # a retry adds nothing new
    p["deduct_lines"] = lines
    st.session_state[_PENDING] = p
    try:
        save_daily_log(
            iso, res["total"], merged["rids"], merged["fruits"], int(merged["fruit_g"]),
            bfst_skip=merged["bfst_skip"], bfst_custom_ings=merged["bfst_custom_ings"],
            lunch_skip=merged["lunch_skip"], lunch_custom_ings=merged["lunch_custom_ings"],
            staple_ings=merged["staple_ings"], addon_ings=merged["addon_ings"],
            solo_ings=merged["solo_ings"], snack_ings=merged["snack_ings"],
            ingredients_snapshot=res["snapshot"],
            simple_ings=new_simple, leftovers=merged["leftovers"],   # lists, never None here
        )
    except sqlite3.Error as e:
        # User-facing failure (§60): say what did and did not happen, keep the
        # card so the retry is one tap, and promise it will not deduct again.
        logging.getLogger(__name__).exception("饮食记录 保存失败")
        done = f"库存已经扣了（{'；'.join(lines)}），" if lines else ""
        st.session_state[_ERR] = (f"这天的记录没写进去：{e}。{done}"
                                  "再点一次「✅ 记上」只会补写记录，不会再扣库存。")
        return
    st.session_state.pop(_ERR, None)
    t = res["total"]
    msg = [f"✅ 已记到 {iso}：{t.get('kcal', 0):.0f} kcal · 蛋白质 {t.get('protein', 0):.0f} g"]
    msg += [f"📦 {l}" for l in lines]
    if miss := res.get("missing"):
        msg.append("⚠️ 不在营养库、按 0 计：" + "、".join(miss)
                   + "（下次解析时点卡片上的「⚡ 用 AI 补」，或去「营养分析 → 食材库」补）")
    st.session_state[_MSG] = msg
    st.session_state.pop(_PENDING, None)
    # The text_area already exists this run, so its key can't be written now
    # (§35a); clear it at the top of the next run, before the widget is built.
    st.session_state[_CLEAR] = True


def _handle_query_param(chip_date: date) -> bool:
    """`/log?t=<text>` from a phone shortcut: parse once, then drop the param."""
    t = st.query_params.get("t")
    if not t or not t.strip():
        return False
    if st.session_state.get(_HANDLED) == t:
        st.query_params.pop("t", None)
        return False
    st.session_state[_HANDLED] = t
    st.session_state[_TXT] = t          # text_area not yet created this run
    _run_parse(t, chip_date)
    st.query_params.pop("t", None)
    return True


def _confirm_card(p: dict) -> None:
    today = date.today()
    lines = describe_delta(p["delta"], today=today)
    with st.container(border=True):
        st.markdown("#### 看一眼，对就记上")
        st.markdown("  \n".join(lines))
        notes = [f"ℹ️ {n}" for n in p["merged"].get("notes") or []]
        notes += [f"⚠️ {w}" for w in p["delta"].get("_warnings") or []]
        if any("❓" in l for l in lines):
            notes.append("❓ = 模型估的量；不准就改一下原话再解析")
        owed = [s for s in p["merged"]["simple_ings"] if not s.get("deducted")]
        if owed:
            notes.append("📦 记上时会扣库存：" + " · ".join(
                f"{s['name']} {float(s.get('portions') or 0):g} 份" for s in owed))
        if p["existed"]:
            notes.append("📅 这天已有记录，只改上面提到的部分")
        if notes:
            st.caption("  \n".join(notes))

        t = p["res"]["total"]
        m1, m2 = st.columns(2)
        m1.metric("记上后这天", f"{t.get('kcal', 0):.0f} kcal",
                  f"{t.get('kcal', 0) / max(get_kcal_target(), 1):.0%} 目标", delta_color="off")
        m2.metric("蛋白质", f"{t.get('protein', 0):.0f} g",
                  f"{t.get('protein', 0) / max(_dri().get('protein', 0), 1):.0%} 目标", delta_color="off")
        _missing_block(p)

        c1, c2 = st.columns([2, 1])
        if c1.button("✅ 记上", type="primary", width="stretch", key="log_ok"):
            _confirm(p)
            st.rerun()
        if c2.button("✖️ 放弃", width="stretch", key="log_cancel"):
            for k in (_PENDING, "ai_nutr_parsed", "ai_nutr_origin", _AI_ERR, _ERR):
                st.session_state.pop(k, None)
            st.rerun()


def _meal_line(label: str, skip: bool, custom: list, meal: str) -> str:
    if skip:
        return f"{label}：没吃"
    if custom:
        # 「常规 − 鸡蛋 + 盐水鸭 100 g」 when it is the usual list give or take a
        # few lines; the whole list only when it is really something else.
        short = describe_vs_default(meal, custom)
        if short:
            return f"{label}：{short}"
        return f"{label}：" + "、".join(f"{i.get('name')} {float(i.get('amount') or 0):g} g" for i in custom)
    return f"{label}：常规"


def _day_so_far(d: date) -> None:
    """What the chosen day holds right now, so you see what a sentence adds to."""
    iso = d.isoformat()
    log = get_daily_log(iso)
    box = st.container(border=True)
    box.markdown(f"#### 📅 {iso} 目前记了")
    if not log:
        box.caption("这天还没有记录。写一条就会以「早午餐常规」为底建起来。")
        return
    day = day_from_log(log)
    recipes = {r["id"]: r["name"] for r in get_all_recipes_cached()}
    lines = [_meal_line("🌅 早餐", day["bfst_skip"], day["bfst_custom_ings"], "breakfast"),
             _meal_line("☀️ 午餐", day["lunch_skip"], day["lunch_custom_ings"], "lunch")]
    if day["fruits"]:
        lines.append(f"🍎 水果：{'、'.join(day['fruits'])}（各 {day['fruit_g']:g} g）")
    dinner = [recipes.get(r, "?") for r in day["rids"]]
    dinner += [f"加菜 {i.get('name')} {float(i.get('amount') or 0):g} g" for i in day["addon_ings"]]
    dinner += [f"外食 {i.get('name')} {float(i.get('amount') or 0):g} g" for i in day["solo_ings"]]
    extras = describe_extras(day["simple_ings"], day["leftovers"])
    if extras:
        dinner.append(extras)
    lines.append("🌙 晚餐：" + ("、".join(dinner) if dinner else "还没记"))
    if day["staple_ings"]:
        lines.append("🍚 主食：" + "、".join(
            f"{i.get('name')} {float(i.get('amount') or 0):g} g" for i in day["staple_ings"]))
    if day["snack_ings"]:
        lines.append("🍪 零食：" + "、".join(
            f"{i.get('name')} {float(i.get('amount') or 0):g} g" for i in day["snack_ings"]))
    box.markdown("  \n".join(lines))
    kcal, prot = float(log.get("total_kcal") or 0), float(log.get("total_protein") or 0)
    with box:
        _bar("热量", kcal, get_kcal_target(), "kcal")
        _bar("蛋白质", prot, _dri().get("protein", 0), "g")
    box.caption("要改某一餐，再写一条「午餐改成…」；逐项修改走「营养分析 → 历史记录 → 修改这天」。")


# Home-page tiles: (slug in app.py PAGES, label). The sidebar is collapsed on a
# phone, so the other pages people actually open get a big button up top.
_TILES = (("inventory", "📦 库存"), ("recipes", "🍳 菜谱库"),
          ("plan", "📅 今日规划"), ("nutrition", "📊 营养分析"))
_TILE_CSS = """<style>
.st-key-home_tiles button{min-height:4.2rem;font-size:1.15rem;font-weight:600;}
/* phone: a 2×2 grid instead of 3+1 wrapping */
@media (max-width: 640px){.st-key-home_tiles > .stElementContainer{flex:1 1 42%;}}
</style>"""


def _home_tiles() -> None:
    st.markdown(_TILE_CSS, unsafe_allow_html=True)
    with st.container(horizontal=True, horizontal_alignment="distribute", key="home_tiles"):
        for slug, label in _TILES:
            if st.button(label, key=f"tile_{slug}", width="stretch"):
                st.session_state["_nav_pending"] = slug   # app.py switches page
                st.rerun()


def show() -> None:
    st.title("📝 饮食记录")
    _home_tiles()
    st.caption("写下吃了什么、哪一餐、哪一天。没提到的餐不动，早午餐默认常规。")

    # Day picker first: the sentence may name a day itself and will win.
    # st.radio, not st.segmented_control: AppTest 1.50 mis-handles the latter's
    # single-select value (iterates the string), and radio reads fine on a phone.
    pick = st.radio("哪天", _DATE_CHIPS, index=1, horizontal=True, key=_DATE,
                    label_visibility="collapsed")
    other = None
    if pick == "其他":
        other = st.date_input("日期", value=date.today(), key="log_date_other")
    chip_date = _chip_date(pick, other)

    if _handle_query_param(chip_date):
        st.rerun()
    if st.session_state.pop(_CLEAR, False):
        st.session_state[_TXT] = ""

    if msg := st.session_state.pop(_MSG, None):
        for m in msg:
            st.success(m) if m.startswith("✅") else st.caption(m)
    if err := st.session_state.get(_ERR):
        st.error(err)

    txt = st.text_area("记录", key=_TXT, height=90,
                       placeholder="午餐外食牛肉面 500 克，又吃了一袋薯片 50 克\n"
                                   "昨晚吃了 2 份剩菜半只鸡，微波了 1 份生菜，拍黄瓜 1 根加酱油")
    if st.button("解析", type="primary", width="stretch", key="log_parse"):
        if txt.strip():
            _run_parse(txt, chip_date)
            st.rerun()

    if p := st.session_state.get(_PENDING):
        _confirm_card(p)

    st.divider()
    _day_so_far(date.fromisoformat(p["date"]) if (p := st.session_state.get(_PENDING)) else chip_date)
