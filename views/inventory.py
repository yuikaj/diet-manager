import json
import logging
import os
import re
import time

import streamlit as st
from utils.cache import (
    get_all_inventory_cached as get_all_inventory,
    toggle_in_stock, set_quantity, add_item, delete_item,
    toggle_perishable, set_portion_weight,
)
# Shared with the recommender, which gives overstocked vegetables a mild boost —
# the two used to disagree (4 here, 5 there) about what counts as 囤货.
from utils.inventory_state import HIGH_STOCK_PORTIONS, canonical

_INV_CATEGORIES = ["leafy_veg", "protein", "seasoning", "dry_goods", "other"]

# Starting point for a new item's 每份克重, by category. Only a prefill — the
# real weight varies per item (一根黄瓜 vs 一斤青菜), so the add form and the
# ⚖️ 每份克重 panel both let you override it. Single definition on purpose:
# this used to be duplicated across the add form (which silently used the
# db-layer default of 200 for everything), the AI importer and the shopping
# list, so how much "1 份" weighed depended on which screen created the row.
_PORTION_DEFAULT_G = {"leafy_veg": 500.0, "protein": 300.0}
_PORTION_FALLBACK_G = 200.0


def default_portion_g(category: str) -> float:
    return _PORTION_DEFAULT_G.get(category, _PORTION_FALLBACK_G)
_INV_CAT_LABELS = {
    "leafy_veg": "🥬 叶菜/时令",
    "protein":   "🥩 蛋白/冷库",
    "seasoning": "🧂 调味",
    "dry_goods": "🏺 干货",
    "other":     "📦 其他",
}

_QTY_COLS_NORMAL   = [4.0, 2.4]                # [status+name+grams | number_input + 🗑️]
_QTY_COLS_SHOPPING = [3.0, 1.5, 2.2, 1.2]
_BAR_DOTS = 10


def _dot(qty: float) -> str:
    if qty <= 0: return "🔘"
    if qty >= HIGH_STOCK_PORTIONS: return "🟠"
    return "🟢"


def _portion_bar(qty: float) -> str:
    """Visual fill bar: ●●●○○○○○○○ — caps at _BAR_DOTS, '+' suffix for overflow."""
    filled   = min(int(qty), _BAR_DOTS)
    empty    = max(0, _BAR_DOTS - filled)
    overflow = "+" if qty > _BAR_DOTS else ""
    return "●" * filled + "○" * empty + overflow


# Status groups, in display order. The key is what gets pinned (below).
_GROUPS = [
    ("perish",  "🔴", "易坏优先消耗"),
    ("stocked", "🟠", f"囤货较多（≥{HIGH_STOCK_PORTIONS:g} 份）"),
    ("normal",  "🟢", "正常库存"),
    ("empty",   "🔘", "已用完"),
]
_GROUP_EMOJI = {k: e for k, e, _ in _GROUPS}


def _status_key(item: dict) -> str:
    qty = item.get("quantity") or 0
    if qty <= 0:                     return "empty"
    if item.get("is_perishable"):    return "perish"
    if qty >= HIGH_STOCK_PORTIONS:   return "stocked"
    return "normal"


# A row you are editing stays in the group you found it in. Regrouping on every
# click meant a freshly added item (0 份, bottom of 已用完) jumped up into 正常库存
# on the first ＋, so adding 3 took one click plus two hunts for where the row
# went. Pins live in session_state as {item_id: (group_key, last_touch)} and
# lapse once you've left the row alone for a while: the next interaction then
# lets it settle where its count says it belongs.
_PIN_KEY = "inv_group_pin"
_PIN_TTL_S = 30.0


def _pins() -> dict:
    return st.session_state.setdefault(_PIN_KEY, {})


def _expire_pins(now: float = None) -> None:
    now = time.time() if now is None else now
    pins = _pins()
    for iid in [i for i, (_, ts) in pins.items() if now - ts > _PIN_TTL_S]:
        del pins[iid]


def _pin_row(item_id: int, group_key: str, now: float = None) -> None:
    """Keep this row in `group_key` (the group it is displayed in right now)."""
    now = time.time() if now is None else now
    pins = _pins()
    key = pins[item_id][0] if item_id in pins else group_key
    pins[item_id] = (key, now)


def _group_by_status(items: list) -> list:
    """Split items into status-based groups.
    Returns ordered list of (group_key, emoji, label, items)."""
    pins = _pins()
    buckets: dict = {k: [] for k, _, _ in _GROUPS}
    for item in items:
        key = pins[item["id"]][0] if item["id"] in pins else _status_key(item)
        buckets[key].append(item)
    return [(k, e, label, buckets[k]) for k, e, label in _GROUPS if buckets[k]]


# ─── Boolean item renderer ────────────────────────────────────

def _render_bool_items(items: list) -> None:
    """3-column grid of toggle buttons. Notes shown as hover tooltip."""
    cols = st.columns(3)
    for i, item in enumerate(items):
        in_stock = bool(item.get("in_stock"))
        icon = "🟢" if in_stock else "⬜"
        with cols[i % 3]:
            if st.button(
                f"{icon}  {item['name']}",
                key=f"toggle_{item['id']}",
                help=item.get("notes") or None,
                width="stretch",
            ):
                toggle_in_stock(item["id"], not in_stock)
                st.rerun()


# ─── Portion (Unit) item renderer ───────────────────────────

def _render_portion_item(item: dict, shopping_mode: bool, step_qty: int = 1,
                         group_key: str = "") -> None:
    qty = float(item.get("quantity") or 0)
    badge = "🔴 " if item.get("is_perishable") else ""
    name = f"{badge}{item['name']}"
    dot = _dot(qty)

    if shopping_mode:
        c1, c2, c3, c4 = st.columns(_QTY_COLS_SHOPPING)
        c1.write(name)
        c2.write(f"**{int(qty)} 份**")
        add_qty = c3.number_input(
            "购入份数",
            min_value=0,
            value=step_qty,
            step=step_qty,
            key=f"add_{item['id']}",
            label_visibility="collapsed",
        )
        if c4.button("录入", key=f"save_{item['id']}", type="primary", width="stretch"):
            if add_qty > 0:
                set_quantity(item["id"], qty + add_qty, reason="restock")
                st.rerun()
    else:
        c1, c2 = st.columns(_QTY_COLS_NORMAL)

        # The DB value is part of the widget key on purpose. Streamlit drops
        # `value=` once a key exists, so with a fixed key this widget would keep
        # serving whatever it last held in THIS session — and the write-on-diff
        # below would then push that stale number back into the DB, silently
        # reverting a deduction made from 今日规划 in another tab/device (or any
        # out-of-process write). Folding qty into the key mints a new widget
        # whenever the stored value changes, so it always re-inits from the DB.
        # number_input and the 🗑️ popover share one horizontal container so
        # they stay on a single line on a phone, where st.columns stack (§19).
        ctrl = c2.container(horizontal=True, horizontal_alignment="distribute")
        new_qty = ctrl.number_input(
            label=f"qty_{item['id']}",
            min_value=0.0,
            value=qty,
            step=float(step_qty),
            key=f"edit_{item['id']}_{qty}",
            label_visibility="collapsed",
        )
        if new_qty != qty:
            if group_key:
                _pin_row(item["id"], group_key)
            set_quantity(item["id"], new_qty)
            # No st.rerun() here. The ± click already cost one full run; a
            # second one re-rendered 36 rows just to refresh this line and the
            # top metrics. Instead the row is drawn from new_qty below, and
            # show() fills the metrics after the tabs from a fresh read. Next
            # run the key above re-mints from the DB value anyway.
        _waste_popover(ctrl, item, new_qty)

        portion_g = float(item.get("portion_weight_g") or 0)
        grams = int(new_qty * portion_g)
        bar   = _portion_bar(new_qty)
        # No leading dot — the group header already conveys status. Except for a
        # pinned row that has outgrown its group: show where it will settle.
        actual = _status_key({**item, "quantity": new_qty})
        moved = (f"　:gray[→ {_GROUP_EMOJI[actual]}]"
                 if group_key and actual != group_key else "")
        c1.markdown(
            f"{name}　`{bar}`　**{new_qty:.0f} 份**　_≈ {grams} g_{moved}"
        )


def _waste_popover(col, item: dict, cur: float) -> None:
    """🗑️ opens a popover that throws away N 份 and logs it as `waste`.

    This is the only way the inventory_log can tell 扔掉 from 做菜用掉 — a ±
    click on the row is written as `manual` and a 今日规划 deduction as `cook`,
    so food that went bad and was clicked down to 0 used to look exactly like
    food that was eaten. Not the same as ✕ 删除条目, which removes the row
    itself and says nothing about where the food went.
    """
    if cur <= 0:
        return
    with col.popover("🗑️", help="扔掉（过期 / 坏了），会记入库存流水"):
        st.caption(f"扔掉「{item['name']}」几份？现有 {cur:.0f} 份。")
        # The current count is part of the key (§25): once a deduction lands
        # from elsewhere, a stale default would offer to throw away more than
        # there is.
        n = st.number_input("扔掉几份", min_value=1.0, max_value=float(cur),
                            value=float(cur), step=1.0,
                            key=f"waste_n_{item['id']}_{cur}")
        note = st.text_input("原因（可选）", placeholder="过期 / 坏了",
                             key=f"waste_note_{item['id']}")
        if st.button("确认扔掉", key=f"waste_ok_{item['id']}", type="primary"):
            set_quantity(item["id"], cur - float(n), reason="waste", note=note)
            st.session_state.pop(f"waste_note_{item['id']}", None)
            st.rerun()


def _qty_headers(shopping_mode: bool) -> None:
    if shopping_mode:
        c1, c2, c3, c4 = st.columns(_QTY_COLS_SHOPPING)
        c1.caption("名称")
        c2.caption("当前")
        c3.caption("购入份数")
        c4.caption("确认")
    else:
        c1, c2 = st.columns(_QTY_COLS_NORMAL)
        c1.caption("名称 · 份数 · 约克重")
        c2.caption("编辑 · 🗑️ 扔掉")

# ... (其余 Add/Delete 表单函数保持不变) ...

def _find_hits(data: dict, q: str) -> list:
    """Substring match across all five categories. Returns [(category, item)]."""
    q = q.casefold()
    return [(cat, item) for cat in _INV_CATEGORIES
            for item in data.get(cat, [])
            if q in (item.get("name") or "").casefold()]


def _find_add_form(name: str) -> None:
    """Add the thing you just searched for, without hunting for the right tab.

    Deliberately not an st.form: the category selector has to redraw the fields
    below it (份数/每份克重 mean nothing for a 调味 row), and inside a form nothing
    reacts until submit.
    """
    st.caption(f"库存里没有「{name}」。要现在添加吗：")
    cat = st.selectbox("分类", _INV_CATEGORIES, key="inv_find_cat",
                       format_func=lambda c: _INV_CAT_LABELS[c])
    by_portion = cat in ("leafy_veg", "protein")

    qty = portion_g = 0.0
    is_perishable = is_frozen = is_staple = False
    if by_portion:
        c1, c2 = st.columns(2)
        qty = c1.number_input("初始份数", min_value=0, value=1, step=1,
                              key="inv_find_qty")
        portion_g = c2.number_input(
            "每份约几克", min_value=1.0, max_value=5000.0,
            value=default_portion_g(cat), step=50.0, key="inv_find_pw",
            help="一份大概多重。之后可在该分类的「⚖️ 每份克重」里随时改。")
        k1, k2, k3 = st.columns(3)
        is_perishable = k1.checkbox("易坏 🔴", key="inv_find_perish")
        is_frozen     = k2.checkbox("冷冻",    key="inv_find_frozen")
        is_staple     = k3.checkbox("常备免记量", key="inv_find_staple",
                                    help="像葱、鸡蛋这类永远有的，只记有货/缺货，不数份数")
    notes = st.text_input("备注（可选）", key="inv_find_notes")

    if st.button(f"➕ 添加「{name}」", type="primary", key="inv_find_add"):
        item_type = "quantity" if (by_portion and not is_staple) else "boolean"
        new_id = add_item(name, cat, item_type,
                          is_perishable=is_perishable, is_frozen=is_frozen,
                          portion_weight_g=float(portion_g) if by_portion
                          else default_portion_g(cat),
                          notes=notes or None)
        if item_type == "quantity" and qty > 0:
            set_quantity(new_id, float(qty), reason="restock")
        # The search box keeps its text, so the rerun lands on the hit branch —
        # "✅ 在 🥬 叶菜 · 1 份" is the confirmation, no toast needed.
        st.rerun()


def _quick_find(data: dict) -> None:
    """Search-and-add, above the tabs.

    The page had no search at all, so checking whether something was already in
    stock meant Ctrl+F. Streamlit renders all five tabs into the DOM and expanders
    are <details>, so the browser's find expands every matching fold across tabs
    at once and the hit may sit in a tab you aren't looking at. Searching here
    covers all five categories and says which tab the row lives in.
    """
    q = st.text_input(
        "🔍 找找看有没有", key="inv_find_q", label_visibility="collapsed",
        placeholder="🔍 找找看库存里有没有 —— 输入食材名，比如「茄子」")
    q = (q or "").strip()
    if not q:
        return

    hits = _find_hits(data, q)
    # 「猪五花」 typed here should find the 「五花肉」 row, and say which name the
    # inventory uses so the next search (and the next recipe) can match it.
    canon = canonical(q)
    if canon != q:
        seen = {id(it) for _, it in hits}
        hits += [(c, it) for c, it in _find_hits(data, canon) if id(it) not in seen]
    with st.container(border=True):
        if canon != q:
            st.caption(f"「{q}」在库存里叫「{canon}」")
        if not hits:
            _find_add_form(q)
            return
        for cat, item in hits:
            where = _INV_CAT_LABELS[cat]
            c1, c2 = st.columns([3.2, 2.2])
            if item.get("item_type") == "quantity":
                qty = item.get("quantity") or 0
                flag = " · 🔴易坏" if item.get("is_perishable") else ""
                c1.markdown(f"**{item['name']}**　:gray[在 {where} · {qty:.0f} 份]{flag}")
                b1, b2, _ = c2.columns([1, 1, 1.4])
                if b1.button("－", key=f"find_dec_{item['id']}"):
                    set_quantity(item["id"], max(0.0, qty - 1))
                    st.rerun()
                if b2.button("＋", key=f"find_inc_{item['id']}", type="primary"):
                    set_quantity(item["id"], qty + 1)
                    st.rerun()
            else:
                on = bool(item.get("in_stock"))
                c1.markdown(f"**{item['name']}**　:gray[在 {where} · "
                            f"{'✅ 有货' if on else '⬜ 缺货'}]")
                if c2.button("标为缺货" if on else "标为有货",
                             key=f"find_tog_{item['id']}",
                             type="secondary" if on else "primary"):
                    toggle_in_stock(item["id"], not on)
                    st.rerun()
        st.caption("没找到想要的？换个说法再搜——名称是子串匹配。")


def _add_bool_form(category: str) -> None:
    with st.expander("➕ 添加条目"):
        with st.form(key=f"add_bool_{category}"):
            name = st.text_input("名称")
            notes = st.text_input("备注（可选）")
            if st.form_submit_button("添加") and name.strip():
                add_item(name.strip(), category, "boolean", notes=notes or None)
                st.rerun()

def _add_mixed_form(category: str) -> None:
    with st.expander("➕ 添加条目"):
        with st.form(key=f"add_mixed_{category}"):
            name = st.text_input("名称")
            is_staple = st.checkbox("🛒 标记为「常备免记量食材」")
            col1, col2 = st.columns(2)
            is_perishable = col1.checkbox("易坏 🔴")
            is_frozen = col2.checkbox("冷冻")
            qc1, qc2 = st.columns(2)
            # 1, not 0: you add an item because you just bought it. At 0 it
            # landed in 已用完 and needed one more click to become real stock.
            init_qty = qc1.number_input("初始份数", min_value=0, value=1, step=1)
            # Was missing entirely, so every hand-added item silently took the
            # db-layer default of 200g regardless of category — 35 of 36 叶菜 rows
            # ended up at 200g while the page's 天数 estimate assumed 500g.
            portion_g = qc2.number_input(
                "每份约几克", min_value=1.0, max_value=5000.0,
                value=default_portion_g(category), step=50.0,
                help="一份大概多重。之后可在「⚖️ 每份克重」里随时改。",
            )
            notes = st.text_input("备注")
            if st.form_submit_button("添加") and name.strip():
                item_type = "boolean" if is_staple else "quantity"
                new_id = add_item(name.strip(), category, item_type,
                                  is_perishable=is_perishable, is_frozen=is_frozen,
                                  portion_weight_g=float(portion_g),
                                  notes=notes or None)
                if item_type == "quantity" and init_qty > 0:
                    set_quantity(new_id, float(init_qty), reason="restock")
                st.rerun()


def _portion_weight_form(items: list) -> None:
    """Set 每份克重 per item — the only place this is editable.

    Before this existed the value could only be changed by hand-written SQL, so
    whatever the creating code path happened to pass stuck forever.
    """
    qty_items = [i for i in items if i.get("item_type") == "quantity"]
    if not qty_items:
        return
    with st.expander("⚖️ 每份克重（各食材独立设置）"):
        st.caption("「1 份」对每种食材的实际重量。影响每行的 ≈克重 和页面顶部的「约 X 天份」估算。")
        for item in qty_items:
            cur = float(item.get("portion_weight_g") or _PORTION_FALLBACK_G)
            c1, c2 = st.columns([3, 2])
            c1.write(f"**{item['name']}**")
            # Current DB value folded into the key: Streamlit ignores `value=`
            # once a key exists, so a fixed key would keep serving this session's
            # stale number and the write-on-diff below would push it back into
            # the DB, reverting edits made elsewhere (CLAUDE.md 第 25 条).
            new = c2.number_input(
                "每份克重", min_value=1.0, max_value=5000.0, value=cur, step=50.0,
                key=f"pw_{item['id']}_{cur:g}", label_visibility="collapsed",
            )
            if new != cur:
                set_portion_weight(item["id"], new)
                st.rerun()

def _delete_popover(col, item: dict, key_prefix: str) -> None:
    """✕ opens a popover with the real delete button. One click used to delete
    outright (the expander was the only guard), and a slip in a 36-row list is
    easy; 购物清单's 清空全部 already asks twice, this matches it."""
    with col.popover("✕", help="删除此条目"):
        st.caption(f"删除「{item['name']}」？库存记录会一起消失，不可撤销。")
        if st.button("🗑️ 确认删除", key=f"{key_prefix}_{item['id']}", type="primary"):
            delete_item(item["id"])
            st.rerun()


def _delete_mixed_form(items: list) -> None:
    with st.expander("🗑️ 删除条目"):
        if not items:
            st.caption("暂无条目")
            return
        for item in items:
            c1, c2 = st.columns([6, 1])
            badge = "🔴 " if item.get("is_perishable") else ""
            type_icon = "🛒 " if item.get("item_type") == "boolean" else "📦 "
            label = f"{badge}{type_icon}{item['name']}"
            c1.markdown(label)
            _delete_popover(c2, item, "del_mixed")

def _delete_bool_form(items: list) -> None:
    with st.expander("🗑️ 删除条目"):
        if not items:
            st.caption("暂无条目")
            return
        for item in items:
            c1, c2 = st.columns([6, 1])
            c1.markdown(item["name"])
            _delete_popover(c2, item, "del_bool")

# ─── Tab renderers ────────────────────────────────────────────

def _render_portion_groups(items: list, shopping_mode: bool) -> None:
    """Grouped display in normal mode (易坏 / 囤货 / 正常 / 已用完);
    flat list in shopping mode (so you can scan & add in original order)."""
    if not items:
        return
    if shopping_mode:
        _qty_headers(shopping_mode)
        for item in items:
            _render_portion_item(item, shopping_mode)
        return
    _qty_headers(shopping_mode)
    for key, emoji, label, group in _group_by_status(items):
        st.markdown(f"**{emoji} {label}**  <span style='color:gray; font-size:0.85em'>· {len(group)} 项</span>",
                    unsafe_allow_html=True)
        for item in group:
            _render_portion_item(item, shopping_mode, group_key=key)


def _tab_leafy(leafy_qty: list, leafy_bool: list, shopping_mode: bool) -> None:
    st.subheader("🥬 叶菜 / 时令蔬菜")
    _render_portion_groups(leafy_qty, shopping_mode)
    st.divider()
    st.markdown("##### 🛒 常备免记量区")
    if leafy_bool:
        _render_bool_items(leafy_bool)
    _add_mixed_form("leafy_veg")
    _portion_weight_form(leafy_qty)
    _delete_mixed_form(leafy_qty + leafy_bool)


def _tab_protein(prot_qty: list, prot_bool: list, shopping_mode: bool) -> None:
    st.subheader("🥩 蛋白 / 冷库")
    _render_portion_groups(prot_qty, shopping_mode)
    st.divider()
    st.markdown("##### 🛒 常备免记量区")
    if prot_bool:
        _render_bool_items(prot_bool)
    _add_mixed_form("protein")
    _portion_weight_form(prot_qty)
    _delete_mixed_form(prot_qty + prot_bool)

def _tab_seasoning(seasoning: list) -> None:
    st.subheader("🧂 调味 / 香料")
    if seasoning:
        _render_bool_items(seasoning)
    _add_bool_form("seasoning")
    _delete_bool_form(seasoning)

def _tab_dry(dry: list) -> None:
    st.subheader("🏺 干货柜")
    if dry:
        _render_bool_items(dry)
    _add_bool_form("dry_goods")
    _delete_bool_form(dry)

def _tab_other(other: list) -> None:
    st.subheader("📦 其他")
    if other:
        _render_bool_items(other)
    _add_bool_form("other")
    _delete_bool_form(other)

# ─── AI bulk inventory entry ──────────────────────────────────

_AI_INV_PROMPT = """你是家庭厨房库存助手。把以下自由文本解析为结构化库存条目。

【用户输入】：
{raw}

━━━━━━━━━━━━━━━━━━━━━━━━━━
【任务】
对每个食材，输出：
- name：清洗后的标准中文名（去掉数量词，保留品类，如"黄瓜"、"羊肉片"、"秋葵"）
- portions：份数（整数或 0.5 步长的浮点数；"两份"=2，"半份"=0.5，"一包"=1）
- category：从 `leafy_veg`（叶菜/时令蔬菜/根茎瓜茄）、`protein`（肉/蛋/水产/豆制品/冷冻预制）、`seasoning`（液体调料/酱料/香料）、`dry_goods`（米面豆/坚果/干货）、`other`（其他）中选一个
- item_type：`quantity`（按份记录，蔬菜/蛋白默认）或 `boolean`（常备免记量，调料/干货默认）
- is_perishable：true（叶菜、生肉、活海鲜易坏）/ false（冷冻、根茎、调料、干货）

【中文数字对照】一=1 两/二=2 三=3 四=4 五=5 六=6 七=7 八=8 九=9 十=10 半=0.5

━━━━━━━━━━━━━━━━━━━━━━━━━━
【输出 JSON】（不含 markdown 包裹）：
{{
  "items": [
    {{"name": "黄瓜", "portions": 3, "category": "leafy_veg", "item_type": "quantity", "is_perishable": true}},
    {{"name": "羊肉", "portions": 2, "category": "protein", "item_type": "quantity", "is_perishable": false}}
  ]
}}
"""


def _ai_parse_inventory(raw: str) -> list:
    """Call Gemini, return list of parsed item dicts."""
    from dotenv import load_dotenv
    load_dotenv()
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 未设置，请在 .env 中配置")

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model="gemini-flash-lite-latest",
        contents=_AI_INV_PROMPT.format(raw=raw),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.2,
        ),
    )
    text = re.sub(r"^```(?:json)?\s*", "", resp.text.strip())
    text = re.sub(r"\s*```$", "", text)
    parsed = json.loads(text)
    return parsed.get("items", [])


def _ai_inventory_expander() -> None:
    """⚡ AI 批量录入 — paste free-form text, Gemini parses, preview & commit."""
    # Open the panel when there's a result or an error to show, so a failure
    # isn't hidden behind a collapsed expander.
    has_state = ("ai_inv_parsed" in st.session_state
                 or "ai_inv_err" in st.session_state)
    with st.expander("⚡ AI 批量录入（粘贴自然语言，自动解析入库）", expanded=has_state):
        msg = st.session_state.pop("ai_inv_msg", None)
        if msg:
            st.success(msg)

        if err := st.session_state.get("ai_inv_err"):
            st.error(err)
            if st.button("✕ 关闭错误提示", key="ai_inv_err_dismiss"):
                st.session_state.pop("ai_inv_err", None)
                st.rerun()

        # Step 2: preview & commit
        if "ai_inv_parsed" in st.session_state:
            parsed = st.session_state["ai_inv_parsed"]
            inv    = get_all_inventory()
            # Build name → existing item lookup across all categories
            existing: dict = {}
            for cat_items in inv.values():
                for item in cat_items:
                    existing[item["name"]] = item

            st.caption("✏️ 可调整分类/份数。绿色 = 库存已存在（将累加份数）；蓝色 = 新建条目。")

            for i, item in enumerate(parsed):
                ex = existing.get(item["name"])
                c1, c2, c3, c4 = st.columns([2.5, 1, 1.5, 1])

                # Show existing badge
                tag = "🟢 累加" if ex else "🔵 新建"
                c1.write(f"{tag}  **{item['name']}**")

                # Editable portions
                portions = c2.number_input(
                    "份", min_value=0.0, value=float(item.get("portions", 1)),
                    step=0.5, key=f"aip_qty_{i}", label_visibility="collapsed",
                )

                # Category — locked if existing item, editable if new
                if ex:
                    c3.caption(f"_{_INV_CAT_LABELS.get(ex['category'], ex['category'])}_")
                    cat = ex["category"]
                else:
                    default_cat = item.get("category", "other")
                    cat = c3.selectbox(
                        "分类", _INV_CATEGORIES,
                        index=_INV_CATEGORIES.index(default_cat) if default_cat in _INV_CATEGORIES else 4,
                        format_func=lambda x: _INV_CAT_LABELS[x],
                        key=f"aip_cat_{i}", label_visibility="collapsed",
                    )

                # Perishable toggle (new items only)
                if ex:
                    c4.caption("🔴 易坏" if ex.get("is_perishable") else "—")
                else:
                    c4.checkbox("🔴 易坏", value=bool(item.get("is_perishable")),
                                key=f"aip_per_{i}")

                # Stash resolved values back
                parsed[i]["_resolved_cat"] = cat
                parsed[i]["_resolved_qty"] = portions

            st.divider()
            bc1, bc2 = st.columns(2)
            if bc2.button("✅ 确认入库", type="primary", width="stretch"):
                added, updated = 0, 0
                for i, item in enumerate(parsed):
                    name      = item["name"]
                    portions  = float(item.get("_resolved_qty") or 0)
                    cat       = item.get("_resolved_cat", "other")
                    item_type = item.get("item_type", "quantity")
                    ex        = existing.get(name)

                    if ex:
                        if ex.get("item_type") == "quantity":
                            cur = float(ex.get("quantity") or 0)
                            set_quantity(ex["id"], cur + portions, reason="restock")
                            # Keep the snapshot in sync: `existing` is built once
                            # before the loop, so if the same name appears twice in
                            # one batch (user typed it twice, or Gemini normalised
                            # two phrasings to one name) the second pass would read
                            # the pre-write value and overwrite instead of add.
                            ex["quantity"] = cur + portions
                        else:
                            toggle_in_stock(ex["id"], True)
                        updated += 1
                    else:
                        is_per = bool(st.session_state.get(f"aip_per_{i}", item.get("is_perishable")))
                        new_id = add_item(
                            name, cat, item_type,
                            is_perishable=is_per,
                            portion_weight_g=default_portion_g(cat),
                        )
                        if item_type == "quantity" and portions > 0:
                            set_quantity(new_id, portions, reason="restock")
                        elif item_type == "boolean":
                            toggle_in_stock(new_id, True)
                        # Register it so a duplicate name later in the same batch
                        # accumulates onto this row instead of creating a second one.
                        existing[name] = {"id": new_id, "item_type": item_type,
                                          "quantity": portions}
                        added += 1

                st.session_state.pop("ai_inv_parsed", None)
                # Carried across the rerun below, which discards anything rendered
                # in this run — otherwise the user never sees the result.
                st.session_state["ai_inv_msg"] = f"✅ 入库完成：新建 {added} 项 · 累加 {updated} 项"
                st.rerun()

            if bc1.button("← 重新输入", width="stretch"):
                st.session_state.pop("ai_inv_parsed", None)
                st.rerun()
            return

        # Step 1: text input
        raw = st.text_area(
            "粘贴库存文字",
            height=120,
            key="ai_inv_raw",
            placeholder="例如：黄瓜3份 羊肉两份 秋葵2份 半份生菜 一包冻虾仁",
            label_visibility="collapsed",
        )
        if st.button("🤖 AI 解析", type="primary", width="stretch",
                     disabled=not raw.strip()):
            st.session_state.pop("ai_inv_err", None)
            with st.spinner("Gemini 正在解析…"):
                try:
                    items = _ai_parse_inventory(raw.strip())
                    if items:
                        st.session_state["ai_inv_parsed"] = items
                    else:
                        st.session_state["ai_inv_err"] = "未解析到任何条目，请检查输入"
                except Exception as e:
                    # Stashed, not rendered: the st.rerun() below throws away
                    # everything drawn in this run, so a plain st.error() here
                    # would make a quota/JSON failure look like a dead button.
                    # Gemini boundary, kept wide; traceback to the log.
                    logging.getLogger(__name__).exception("库存 AI 解析失败")
                    st.session_state["ai_inv_err"] = f"解析失败：{e}"
            st.rerun()


# ─── Entry point ──────────────────────────────────────────────

def _split(data: dict) -> dict:
    """Per-tab lists. Groups handle priority; only alpha-sort within so each
    group is readable. Boolean lists put in-stock first."""
    def _by_type(cat: str, kind: str) -> list:
        rows = [x for x in data.get(cat, []) if x.get("item_type") == kind]
        if kind == "quantity":
            return sorted(rows, key=lambda x: x["name"])
        return sorted(rows, key=lambda x: (not x.get("in_stock"), x["name"]))

    def _bools(cat: str) -> list:
        return sorted(data.get(cat, []), key=lambda x: (not x.get("in_stock"), x["name"]))

    return {
        "leafy_qty":  _by_type("leafy_veg", "quantity"),
        "leafy_bool": _by_type("leafy_veg", "boolean"),
        "prot_qty":   _by_type("protein", "quantity"),
        "prot_bool":  _by_type("protein", "boolean"),
        "dry":        _bools("dry_goods"),
        "seasoning":  _bools("seasoning"),
        "other":      _bools("other"),
    }


def _render_metrics(data: dict) -> None:
    s = _split(data)
    leafy_qty, prot_qty = s["leafy_qty"], s["prot_qty"]
    leafy_portions = sum(i.get("quantity") or 0 for i in leafy_qty)
    prot_portions = sum(i.get("quantity") or 0 for i in prot_qty)

    # Weigh each item by its own portion_weight_g. Multiplying the portion count
    # by a flat 500/300 assumed every row matched the category default, which
    # almost none do — 叶菜 was reading 2.5× high, 蛋白 1.5× high.
    def _kg(items: list) -> float:
        return sum((i.get("quantity") or 0) * (i.get("portion_weight_g") or _PORTION_FALLBACK_G)
                   for i in items) / 1000.0

    leafy_kg, prot_kg = _kg(leafy_qty), _kg(prot_qty)
    leafy_days, prot_days = int(leafy_kg / 1.0), int(prot_kg / 0.6)
    urgent = [i for i in leafy_qty if i.get("is_perishable") and (i.get("quantity") or 0) > 0]
    urgent += [i for i in s["leafy_bool"] if i.get("is_perishable") and i.get("in_stock")]
    all_bools = s["leafy_bool"] + s["prot_bool"] + s["seasoning"] + s["dry"] + s["other"]
    bool_in, bool_tot = sum(1 for i in all_bools if i.get("in_stock")), len(all_bools)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("叶菜/时令", f"{leafy_portions:.0f} 份", delta=f"约 {leafy_days} 天份", delta_color="off")
    c2.metric("蛋白冷库", f"{prot_portions:.0f} 份", delta=f"约 {prot_days} 天份", delta_color="off")
    c3.metric("常备/干货", f"{bool_in} / {bool_tot} 有货")
    c4.metric("🔴 易坏优先", f"{len(urgent)} 种", delta="需优先" if urgent else None, delta_color="inverse")


def show() -> None:
    st.title("📦 库存管理")
    _expire_pins()
    data = get_all_inventory()
    s = _split(data)
    leafy_qty, leafy_bool = s["leafy_qty"], s["leafy_bool"]
    prot_qty, prot_bool   = s["prot_qty"], s["prot_bool"]
    dry, seasoning, other = s["dry"], s["seasoning"], s["other"]

    # Reserved here, filled after the tabs: a ± on a row writes the DB mid-run
    # without a rerun (see _render_portion_item), so the totals are computed
    # from a read taken once every tab has rendered. That read is the cached
    # one unless something was written, in which case the write cleared it.
    metrics_slot = st.container()

    _quick_find(data)
    _ai_inventory_expander()

    # Both switches on one line so they stay side by side on a phone (§19).
    row = st.container(horizontal=True, horizontal_alignment="distribute")
    shopping_mode = row.toggle("🛒 购物模式")
    # st.tabs keeps the four inactive tabs in the DOM but hidden, and the
    # browser's find (Ctrl+F / 查找) skips hidden text — so "where is 香菇?"
    # meant clicking through five tabs. This lays every category out on one
    # page under a heading instead, so one find hits it wherever it lives.
    one_page = row.toggle("📜 一页展开", key="inv_one_page",
                          help="五个分类按顺序排在同一页上，浏览器的「查找」能搜到全部库存")
    st.divider()
    sections = [("🥬 叶菜",  lambda: _tab_leafy(leafy_qty, leafy_bool, shopping_mode)),
                ("🥩 蛋白",  lambda: _tab_protein(prot_qty, prot_bool, shopping_mode)),
                ("🧂 调味",  lambda: _tab_seasoning(seasoning)),
                ("🏺 干货",  lambda: _tab_dry(dry)),
                ("📦 其他",  lambda: _tab_other(other))]
    if one_page:
        # Each _tab_* draws its own heading, so only a rule between them.
        for i, (_, render) in enumerate(sections):
            if i:
                st.divider()
            render()
    else:
        for tab, (_, render) in zip(st.tabs([lbl for lbl, _ in sections]), sections):
            with tab:
                render()

    with metrics_slot:
        _render_metrics(get_all_inventory())
