"""「🗄️ 食材库」tab: the nutrition_cache editing table, the hand-fix form
(`ingredient_fix_form` + `_mirror_to_local`, both tiers), AI 营养录入
(`_ai_query_nutrition` → `_ai_nutrition_preview` → commit), the 待补清单 and the
data-gap check (decisions §36/§42c/§54)."""
import json
import logging
import os
import re
from datetime import datetime

import streamlit as st

import pandas as pd

from db.init_db import get_connection
from db.nutrition import (
    get_all_cached_names, get_cached, invalidate_cache, update_cached_nutrients,
)

_log = logging.getLogger(__name__)
_MIRROR_ERR_KEY = "nutr_mirror_err"   # parked _mirror_to_local failure → show_mirror_error()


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
        # pandas is a hard import at module top and isna() on a float cannot
        # raise, so the former try/except around this was dead code.
        if isinstance(v, float) and pd.isna(v):
            return None
        return v

    nutrients = {key: _get(col) for col, key in _COL_TO_KEY.items() if key != "en_name"}
    nutrients.update({k: v for k, v in changed.items() if k != "en_name"})
    if nutrients.get("kcal") is None:
        return   # nothing worth mirroring yet — tier 2 would skip it anyway
    en = changed.get("en_name", _get("en_name"))
    try:
        upsert_local_entry(name, nutrients, en_name=en, source="manual_verified",
                           note="在「🗄️ 食材库」中人工修正")
    except (OSError, ValueError) as e:
        # The cache write already succeeded and must stand, but a silent miss
        # here is exactly the tier drift of decisions §42c (cache says X, json
        # still says Y, and the file wins once the cache row is cleared). Both
        # callers st.rerun() right after, so the error is parked for
        # show_mirror_error() on the next run.
        _log.exception("local_nutrition.json 镜像写入失败: %s", name)
        st.session_state[_MIRROR_ERR_KEY] = (
            f"⚠️ 「{name}」已写入缓存，但 local_nutrition.json 镜像失败：{e}　"
            "两层现在不一致，请修复后重新保存一次（decisions §42c）。")


def show_mirror_error() -> None:
    """Surface a parked _mirror_to_local failure. Call once near the top of any
    page that renders ingredient_fix_form or the 食材库 editor."""
    if err := st.session_state.pop(_MIRROR_ERR_KEY, None):
        st.error(err)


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
        except (IndexError, AttributeError, TypeError):
            pass   # no candidates at all — the RuntimeError below still fires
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
                        # Gemini boundary: SDK/httpx/JSON failure types are not
                        # enumerable; the user sees it after the rerun, the log
                        # gets the traceback.
                        _log.exception("AI 营养查询失败")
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
