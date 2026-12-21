"""「📈 历史记录」tab: recent-log table, 近7日 DRI heatmap, 单日详情 with
per-ingredient attribution, and the ✏️ 修改 / ➕ 补记 editor (decisions §37/§40)."""
import json
from datetime import datetime, timedelta

import streamlit as st

from db.daily_log import get_recent_logs_full, save_daily_log
from db.recipes import get_recipe
from utils.cache import (
    get_all_recipes_cached as get_all_recipes,
    get_all_inventory_cached as get_all_inventory,
)
from utils.day_merge import day_from_log, describe_extras, expand_leftovers, expand_simple
from utils.meal_defaults import describe_vs_default
from utils.nutrition_lookup import lookup_ingredient, to_grams

from .settings import _SATFAT_ENERGY_LIMIT, get_fruits_list, remember_new_fruits
from .engine import (
    _BFST_INGS, _LUNCH_INGS, _dri, _parse_placeholder, _unparsed_lines,
    compute_fullday, recipe_ings_for_two,
)
from .calc import _bar
from .weekly import render_week_summary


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
        # A custom list that is the usual one give or take a few lines (the
        # 「饮食记录」 modify op stores it that way) reads as 「早餐（常规 − 鸡蛋 +
        # 盐水鸭 100 g）」 rather than as twelve ingredients.
        if mode == "custom":
            short = describe_vs_default(col, ings)
            label = f"{icon} {meal}（{short}）" if short else f"{icon} 自定义{meal}"
        else:
            label = f"{icon} 常规{meal}"
        out.append((label, ings, 1.0))

    # Everything below the two fixed meals is read through day_from_log — the
    # one decoder of the row (utils.day_merge) — so this replay, the editor and
    # the increment merge cannot disagree about what a blob key means.
    day = day_from_log(log)
    fruits, fruit_g = day["fruits"], float(day["fruit_g"])
    if fruits:
        out.append(("🍎 水果",
                    [{"name": f, "amount": fruit_g, "unit": "g", "intake_ratio": 1.0}
                     for f in fruits], 1.0))

    for rid in day["rids"]:
        r = get_recipe(rid)
        if r is None:
            continue
        out.append((f"🌙 {r['name']}", recipe_ings_for_two(rid, r), 2.0))

    # Shared with the dishes, so same divisor; 外食 is already a single portion.
    if addons := day["addon_ings"]:
        out.append(("➕ 临时加菜", addons, 2.0))
    if solo := day["solo_ings"]:
        out.append(("🍽️ 外食 / 只有我吃的", solo, 1.0))
    # Fifth bucket (decisions §58): per person, never halved. Older records
    # simply lack the key, so .get() and nothing else.
    if snack := day["snack_ings"]:
        out.append(("🍪 零食 / 加餐", snack, 1.0))
    # 「饮食记录」 buckets: stored raw, expanded here the same way the engine
    # does (portion_weight_g × 份; recipe-for-two × share). Both per person.
    if simple := day["simple_ings"]:
        out.append(("🥬 简单菜", expand_simple(simple, get_all_inventory()), 1.0))
    if leftovers := day["leftovers"]:
        out.append(("🍲 剩菜", expand_leftovers(leftovers, recipe_ings_for_two), 1.0))

    if staple := day["staple_ings"]:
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

    # 本周小结 first: the payoff for logging every day. Streaks are checked over
    # the same 14 nutrients the heatmap shows, with the same labels.
    render_week_summary(logs, [(k, lbl, w) for k, lbl, _, w in _HISTORY_DRI])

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
    snack_txt = st.text_area("③ 🍪 零食 / 加餐 —— 每人份，不除以 2",
                             value=_ings_to_text(extra.get("snack_ings") or []),
                             height=70, key=f"{K}snack",
                             placeholder="薯片 50 g\n奶茶 500 g")
    for lbl, txt in (("临时加菜", addon_txt), ("外食", solo_txt), ("零食", snack_txt)):
        if dropped := _unparsed_lines(txt):
            st.caption(f"　⚠️ {lbl}有 {len(dropped)} 行读不出数量，会被忽略："
                       f"`{'` `'.join(dropped)}` —— 格式是 `名称 数量 单位`")

    # 简单菜 / 剩菜 logged through 「饮食记录」 have no editor here (they are
    # 份 and shares, not gram lines); they are shown so the day reads whole and
    # passed back untouched on save — dropping them would be the §42g bug.
    stored_day = day_from_log(log)
    if stored_day["simple_ings"] or stored_day["leftovers"]:
        st.caption("　这天还记了：" + describe_extras(stored_day["simple_ings"],
                                                     stored_day["leftovers"])
                   + "　_(饮食记录写入，保存时原样保留)_")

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
            snack_ings=_parse_placeholder(snack_txt) if snack_txt.strip() else [],
            staple_ings=staple_ings,
            simple_ings=expand_simple(stored_day["simple_ings"], get_all_inventory()),
            leftover_ings=expand_leftovers(stored_day["leftovers"], recipe_ings_for_two),
        )
        save_daily_log(
            iso, res["total"], rids, fruits, int(fruit_g),
            bfst_skip=bf_skip, bfst_custom_ings=bf_custom or [],
            lunch_skip=ln_skip, lunch_custom_ings=ln_custom or [],
            staple_ings=staple_ings,
            addon_ings=res.get("addon_ings") or [],
            solo_ings=res.get("solo_ings") or [],
            snack_ings=res.get("snack_ings") or [],
            ingredients_snapshot=res["snapshot"],
            simple_ings=stored_day["simple_ings"],
            leftovers=stored_day["leftovers"],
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
