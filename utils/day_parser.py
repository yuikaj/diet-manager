"""「🗣️ 一句话记一天」— turn one spoken sentence into 备餐控制台 prefill values.

Two halves, deliberately separated:

* ``parse_day_text()``  — the one Gemini call. Free text in, a fixed JSON
  shape out (see ``_PROMPT``). Anything that needs the network lives here.
* ``plan_prefill()``    — a pure function: parsed JSON + the current ``fd_*``
  values → the ``fd_*`` values to write, plus a human-readable 「改了什么」
  list. No streamlit, no I/O, so it is unit-testable and the UI layer stays a
  thin shell.

Design rule (set jointly with the user): the output only PREFILLS the existing
全日营养 form. It never writes ``daily_logs`` — the user still presses
「📊 计算」/「💾 保存」. This app's typical bug is "screen looks fine, stored
number is wrong", and an LLM guess written straight to the DB would be the
worst possible instance of that.

Why 外食 goes to ``fd_dinner_solo_txt`` and not ``fd_dinner_addons_txt``:
addons are "things we added to the shared pot" and get ÷2 like the dishes;
solo is "what I ate, per person" and is NOT halved (CLAUDE.md 42h/i). A bowl
of 牛腩面 eaten at a restaurant is per-person food.

Why 零食 is a fifth section (``snack`` → ``fd_snack_txt``) and not more 外食:
「晚饭按规划，又吃了一袋薯片」 has a normal dinner AND extra food. Pushed into
the 外食 box it would count as dinner and distort the dinner attribution; it
is per-person like 外食 (not halved) but lives in its own bucket.

Output shape (every key present after ``normalize_parsed``)::

    breakfast / lunch : {"mode", "items"}
    fruit             : {"mentioned", "items"}
    dinner            : {"mode", "items", "shared_pot", "staple"}
    snack             : {"mentioned", "items"}

fd_* keys ``plan_prefill`` may write: fd_bfst_skip, fd_bfst_custom_txt,
fd_lunch_skip, fd_lunch_custom_txt, fd_fruits, fd_fruit_g,
fd_dinner_addons_txt, fd_dinner_solo_txt, fd_snack_txt, fd_staple_choice —
all of them members of ``views.nutrition.state._FD_KEYS``.
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import date, datetime, timedelta
from typing import Optional

# ── Shared constants with views/nutrition/engine.py ──────────────────
# Spelled here (not imported) so this module never imports streamlit.
STAPLE_RICE = "🍚 白米饭"
STAPLE_NONE = "🚫 不吃主食"

_MEAL_MODES_BF = ("default", "skip", "custom", "eaten_out", "unchanged")
_DINNER_MODES  = ("plan", "eaten_out", "custom", "skip", "unchanged")
_STAPLE_MODES  = ("rice", "none", "unchanged")

_PROMPT = """你是家庭饮食记录助手。用户用一两句话描述今天吃了什么，请解析成结构化 JSON，
用来**预填**一张全日营养表单（不会直接存库，用户还会检查修改）。

【用户原话】
{raw}

【已知水果名（优先沿用这些写法）】
{fruits}

━━━━━━━━━━━━━━━━━━━━━━━━━━
【语义规则，务必遵守】
1. 五个部分：breakfast / lunch / fruit / dinner / snack。
2. **没有提到的餐次一律 mode="unchanged"**，不要猜 default，不要补空列表。
3. 早餐/午餐 mode：
   - "default"   = 用户说吃了常规/默认/平时那套早餐或午餐（含 "default"、"常规"、"老样子"、"照常"）
   - "skip"      = 明确说没吃 / 不吃 / 跳过
   - "eaten_out" = 在外面吃 / 餐厅 / 买的 / 外卖，或任何非常规的具体食物（牛肉饼、豆浆、三明治…）
   - "custom"    = 在家自己做的、与常规不同的具体食物
   - "unchanged" = 没提到
   eaten_out 和 custom 都要给 items。
4. items 每项 {{"name": 中文食材名或菜名, "grams": 数字, "estimated": true/false}}：
   - 用户说了克数/毫升 → 原样填，estimated=false（1 ml 按 1 g）。
   - 用户只说了"一个 / 一碗 / 一杯 / 一份" → **按常见份量估算克重**，estimated=true。
     参考：一碗面（连汤料）约 500 g；一个包子约 80 g；一个牛肉饼约 150 g；一杯豆浆约 250 g；
     一个鸡蛋约 55 g；一份盖饭约 450 g；一个三明治约 180 g；一个汉堡约 220 g。
     粗略好过不记——宁可估也不要留空。
   - name 用中文，去掉数量词（"一个牛肉饼" → "牛肉饼"）。
5. fruit：提到水果 → mentioned=true，items 列出名字；**没说克数就不要填 grams 字段**（省略它）。
   没提到水果 → mentioned=false，items=[]。
6. dinner mode：
   - "plan"      = 按今日规划 / 照计划 / 做了规划里的菜
   - "eaten_out" = 外食 / 餐厅 / 外卖，items 同第 4 条估克重
   - "custom"    = 在家做了规划外的东西，items 同第 4 条
   - "skip"      = 没吃晚餐
   - "unchanged" = 没提到
   - shared_pot：**只有**用户明确说"做了一锅/一大份两个人一起吃"这类共享语义时才 true，
     否则 false（外食、一碗面、自己吃的 → false）。
   - staple："rice" 吃了米饭；"none" 明确说不吃主食/没吃米饭；没提到 → "unchanged"。
7. snack（零食 / 加餐）：**三餐之外的额外进食**都算——零食、加餐、下午茶、夜宵、宵夜，
   以及"又吃了 / 顺手吃了 / 加了一袋…"这类说法（例如"晚餐按规划，又吃了一袋薯片"：
   晚餐仍是 plan，薯片进 snack，**不要**把它塞进 dinner.items）。
   提到 → mentioned=true，items 规则同第 4 条（用户给了克数就原样填 estimated=false；
   只说"一袋/一杯/一块"就按常见份量估：一袋薯片约 50 g，一杯奶茶约 500 g，一块巧克力约 30 g，
   一个冰淇淋约 100 g，一小把坚果约 20 g）。没提到 → mentioned=false，items=[]。

━━━━━━━━━━━━━━━━━━━━━━━━━━
【输出 JSON】（不含 markdown 包裹，严格按此结构，所有 key 都要出现）
{{
  "breakfast": {{"mode": "eaten_out", "items": [{{"name": "牛肉饼", "grams": 150, "estimated": true}}]}},
  "lunch":     {{"mode": "default", "items": []}},
  "fruit":     {{"mentioned": true, "items": [{{"name": "苹果"}}, {{"name": "蓝莓"}}]}},
  "dinner":    {{"mode": "eaten_out", "items": [{{"name": "牛腩面", "grams": 500, "estimated": true}}],
                "shared_pot": false, "staple": "unchanged"}},
  "snack":     {{"mentioned": true, "items": [{{"name": "薯片", "grams": 50, "estimated": false}}]}}
}}
"""


# ── Gemini call (shared by the whole-day and the delta parser) ─
_MODEL = "gemini-flash-lite-latest"


def _call_gemini_json(prompt: str) -> dict:
    """The one place in this module that talks to Gemini.

    JSON mode, temperature 0.1, **no tools** (decisions §54: a Google Search
    tool on the free tier is an instant 429; the bare model is fine).
    Raises RuntimeError when the key is missing, and lets API / JSON errors
    propagate: the caller shows them on the next run (CLAUDE.md 33d pattern).
    """
    from dotenv import load_dotenv
    load_dotenv()
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 未设置，请在 .env 中配置")

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    body = re.sub(r"^```(?:json)?\s*", "", (resp.text or "").strip())
    body = re.sub(r"\s*```$", "", body)
    return json.loads(body)


def parse_day_text(text: str, known_fruits: Optional[list] = None) -> dict:
    """One Gemini call → normalised dict (see module docstring for the shape)."""
    prompt = _PROMPT.format(raw=text.strip(),
                            fruits="、".join(known_fruits or []) or "（无）")
    return normalize_parsed(_call_gemini_json(prompt))


def normalize_parsed(raw: dict) -> dict:
    """Coerce whatever the model returned into the documented shape.

    Unknown modes fall back to "unchanged" (the safe no-op), missing sections
    are treated as "unchanged", grams are floats or absent.
    """
    if not isinstance(raw, dict):
        raise ValueError("模型没有返回 JSON 对象")

    def _items(lst, keep_missing_grams: bool) -> list:
        out = []
        for it in (lst or []):
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            entry = {"name": name}
            g = it.get("grams")
            if g is not None and g != "":
                try:
                    entry["grams"] = float(g)
                except (TypeError, ValueError):
                    pass
            if "grams" not in entry and not keep_missing_grams:
                # a meal item without any weight is useless to the form;
                # keep it but flag it so the diff can say so
                entry["grams"] = None
            entry["estimated"] = bool(it.get("estimated", True))
            out.append(entry)
        return out

    def _meal(sec, modes, default="unchanged") -> dict:
        sec = sec if isinstance(sec, dict) else {}
        mode = str(sec.get("mode") or default)
        if mode not in modes:
            mode = default
        return {"mode": mode, "items": _items(sec.get("items"), keep_missing_grams=False)}

    bf = _meal(raw.get("breakfast"), _MEAL_MODES_BF)
    lu = _meal(raw.get("lunch"), _MEAL_MODES_BF)

    fr_raw = raw.get("fruit") if isinstance(raw.get("fruit"), dict) else {}
    fr_items = _items(fr_raw.get("items"), keep_missing_grams=True)
    fr = {"mentioned": bool(fr_raw.get("mentioned")) or bool(fr_items), "items": fr_items}

    dn_raw = raw.get("dinner") if isinstance(raw.get("dinner"), dict) else {}
    dn = _meal(dn_raw, _DINNER_MODES)
    dn["shared_pot"] = bool(dn_raw.get("shared_pot", False))
    staple = str(dn_raw.get("staple") or "unchanged")
    dn["staple"] = staple if staple in _STAPLE_MODES else "unchanged"

    # Older prompts had no snack section; a model may also return null for it.
    # Either way: not mentioned, nothing to prefill.
    sn_raw = raw.get("snack") if isinstance(raw.get("snack"), dict) else {}
    sn_items = _items(sn_raw.get("items"), keep_missing_grams=False)
    sn = {"mentioned": bool(sn_raw.get("mentioned")) or bool(sn_items), "items": sn_items}

    return {"breakfast": bf, "lunch": lu, "fruit": fr, "dinner": dn, "snack": sn}


# ── Pure mapping: parsed → fd_* values + diff lines ───────────
def _fmt_g(g) -> str:
    if g is None:
        return "?"
    return f"{g:g}"


def _items_to_txt(items: list) -> str:
    """Lines in the exact format _parse_placeholder() reads: `名字 克数 g`.
    Items with no grams are skipped here (they would be dropped by the parser
    anyway) and called out in the diff instead."""
    return "\n".join(f"{it['name']} {_fmt_g(it['grams'])} g"
                     for it in items if it.get("grams") is not None)


def _items_label(items: list) -> str:
    parts = []
    for it in items:
        s = f"{it['name']} {_fmt_g(it.get('grams'))} g"
        if it.get("grams") is None:
            s = f"{it['name']}（没有克数，未填入）"
        elif it.get("estimated"):
            s += "（估算）"
        parts.append(s)
    return "、".join(parts) if parts else "（无内容）"


def _meal_state_label(skip: bool, custom_txt: str) -> str:
    if skip:
        return "未吃"
    if (custom_txt or "").strip():
        return "自定义：" + "、".join(l.strip() for l in custom_txt.strip().splitlines() if l.strip())
    return "常规"


def _apply_meal(parsed_meal: dict, prefix: str, zh: str,
                current: dict, values: dict, diff: list) -> None:
    mode = parsed_meal["mode"]
    if mode == "unchanged":
        return
    skip_k, txt_k = f"{prefix}_skip", f"{prefix}_custom_txt"
    before = _meal_state_label(bool(current.get(skip_k, False)),
                               str(current.get(txt_k, "") or ""))
    if mode == "skip":
        values[skip_k] = True
        values[txt_k] = ""
        diff.append(f"{zh}：{before} → 未吃" if before != "未吃" else f"{zh}：未吃（未变）")
    elif mode == "default":
        values[skip_k] = False
        values[txt_k] = ""
        diff.append(f"{zh}：{before} → 常规" if before != "常规" else f"{zh}：常规（未变）")
    else:  # custom / eaten_out
        items = parsed_meal["items"]
        values[skip_k] = False
        values[txt_k] = _items_to_txt(items)
        how = "外食" if mode == "eaten_out" else "自定义"
        diff.append(f"{zh}：{before} → {how}：{_items_label(items)}")


def plan_prefill(parsed: dict, current: dict) -> tuple:
    """Map a parsed day onto 备餐控制台 keys.

    Returns ``(values, diff)``:
      values — {fd_key: new_value}; keys absent mean "leave alone"
      diff   — list[str], one Chinese line per change, old → new

    ``current`` holds the present ``fd_*`` values (for the left side of each
    arrow). Missing keys are read as the form's own defaults.
    """
    values: dict = {}
    diff: list = []
    current = current or {}

    _apply_meal(parsed["breakfast"], "fd_bfst", "早餐", current, values, diff)
    _apply_meal(parsed["lunch"], "fd_lunch", "午餐", current, values, diff)

    # ── fruit ──
    fr = parsed["fruit"]
    if fr["mentioned"]:
        names = []
        for it in fr["items"]:
            if it["name"] not in names:
                names.append(it["name"])
        before = "、".join(current.get("fd_fruits") or []) or "（无）"
        if names:
            values["fd_fruits"] = names
            line = f"水果：{before} → {'、'.join(names)}"
            grams = {it.get("grams") for it in fr["items"]}
            grams.discard(None)
            if len(grams) == 1 and all(it.get("grams") is not None for it in fr["items"]):
                g = grams.pop()
                # the widget's own range is 30–200; an out-of-range value
                # would make st.number_input raise on render
                values["fd_fruit_g"] = max(30, min(200, int(round(g))))
                line += f"，每种 {g:g} g"
            diff.append(line)
        else:
            values["fd_fruits"] = []
            diff.append(f"水果：{before} → 没吃水果")

    # ── dinner ──
    dn = parsed["dinner"]
    mode = dn["mode"]
    cur_addons = str(current.get("fd_dinner_addons_txt", "") or "").strip()
    cur_solo = str(current.get("fd_dinner_solo_txt", "") or "").strip()
    if mode == "plan":
        diff.append("晚餐：按今日规划（菜肴来自「📅 今日规划」，这里不改）")
    elif mode == "skip":
        values["fd_dinner_addons_txt"] = ""
        values["fd_dinner_solo_txt"] = ""
        diff.append("晚餐：未吃；临时加菜 / 外食两栏已清空。"
                    "如果「📅 今日规划」里还有菜，请去那边手动移除")
    elif mode in ("eaten_out", "custom"):
        items = dn["items"]
        how = "外食" if mode == "eaten_out" else "自定义"
        if dn["shared_pot"]:
            before = cur_addons.replace("\n", "、") or "（空）"
            values["fd_dinner_addons_txt"] = _items_to_txt(items)
            diff.append(f"晚餐：{how} {_items_label(items)}"
                        f"（两人共用一锅，填总克数、会 ÷2；原临时加菜：{before}）")
        else:
            before = cur_solo.replace("\n", "、") or "（空）"
            values["fd_dinner_solo_txt"] = _items_to_txt(items)
            diff.append(f"晚餐：{how} {_items_label(items)}"
                        f"（按每人份计，不 ÷2；原外食栏：{before}）")
        missing = [it["name"] for it in items if it.get("grams") is None]
        if missing:
            diff.append(f"⚠️ 这些没解析出克数、没有填入：{'、'.join(missing)}，请手动补")

    staple = dn["staple"]
    if staple != "unchanged":
        before = current.get("fd_staple_choice") or STAPLE_RICE
        after = STAPLE_RICE if staple == "rice" else STAPLE_NONE
        if before != after:
            values["fd_staple_choice"] = after
            diff.append(f"主食：{before} → {after}")
        else:
            diff.append(f"主食：{after}（未变）")

    # ── snack ──
    # Older parses carry no "snack" key at all; .get keeps them working.
    sn = parsed.get("snack") or {}
    if sn.get("mentioned"):
        items = sn.get("items") or []
        before = str(current.get("fd_snack_txt", "") or "").strip()
        before = before.replace("\n", "、") or "（空）"
        if items:
            values["fd_snack_txt"] = _items_to_txt(items)
            diff.append(f"零食：{before} → {_items_label(items)}（每人份，不 ÷2）")
            missing = [it["name"] for it in items if it.get("grams") is None]
            if missing:
                diff.append(f"⚠️ 这些零食没解析出克数、没有填入：{'、'.join(missing)}，请手动补")
        else:
            # mentioned but nothing named ("今天没吃零食") — clear the box.
            values["fd_snack_txt"] = ""
            diff.append(f"零食：{before} → 没吃零食")

    return values, diff


# ═════════════════════════════════════════════════════════════════
# 「饮食记录」— incremental (delta) parsing
# ═════════════════════════════════════════════════════════════════
#
# The whole-day parser above describes one day in one go. The delta parser
# describes a CHANGE to one day: which meals the sentence talks about, whether
# it appends to / replaces / skips them, and which day it is about. Sections
# not mentioned are ``op: "keep"`` and the merge engine (utils/day_merge.py)
# leaves them alone. Same Gemini client, same JSON mode, same "prefill only,
# never write the DB" rule.
#
# Output schema (every key present after ``normalize_delta``; field names are
# a contract with ``merge_day`` — do not rename)::
#
#   date       : "YYYY-MM-DD" | None            (None = today)
#   breakfast  : {"op": keep|default|skip|replace|modify, "items": [item],
#                 "remove": [str], "add": [item]}
#   lunch      : same as breakfast
#                 (modify = 在常规基础上改: `remove` are spoken words — 鸡蛋 / 咖啡 /
#                 粥 — resolved against utils.meal_defaults by merge_day; `add` are
#                 items; `items` is only for replace)
#   dinner     : {"op": keep|replace|append, "plan": bool, "recipes": [str],
#                 "addon": [item], "solo": [item],
#                 "simple":   [{"name", "portions", "extras": [item], "estimated"}],
#                 "leftover": [{"dish", "share", "items": [item], "estimated"}]}
#   snack      : {"op": keep|replace|append, "items": [item]}
#   fruits     : {"op": keep|replace, "names": [str], "g_each": number|None}
#   staple     : {"op": keep|replace|skip, "items": [item]}
#   _warnings  : [str]   (normaliser notes for the confirm card; never a reason to abort)
#
#   item = {"name": str, "grams": float, "estimated": bool}
#
# ``simple`` is counted in 份 (portions), not grams — 「微波了 1 份生菜」 is a
# household portion of an inventory item, extras are the condiments added on
# top in grams. ``leftover.share`` is the fraction of the whole (two-person)
# dish eaten; ``items`` are the model's common-sense gram guesses, a fallback
# for when the dish can't be matched to a recipe.

DELTA_PAST_DAYS = 60     # how far back a sentence may refer
MAX_ITEM_G = 5000        # one person, one sitting: anything above is a unit slip (「500 kg」)
MAX_PORTIONS = 20        # 份 of one simple dish
DELTA_FUTURE_DAYS = 7    # 「明天中午打算…」 is allowed, a month ahead is not

_DELTA_OPS = {
    "breakfast": ("keep", "default", "skip", "replace", "modify"),
    "lunch":     ("keep", "default", "skip", "replace", "modify"),
    "dinner":    ("keep", "replace", "append"),
    "snack":     ("keep", "replace", "append"),
    "fruits":    ("keep", "replace"),
    "staple":    ("keep", "replace", "skip"),
}
# op to assume when the model forgot the field but filled the section
_DELTA_INFERRED_OP = {"breakfast": "replace", "lunch": "replace", "dinner": "append",
                      "snack": "append", "fruits": "replace", "staple": "replace"}
_DELTA_ZH = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐",
             "snack": "零食", "fruits": "水果", "staple": "主食"}
_OP_ZH = {"keep": "保持", "default": "照常", "skip": "没吃", "replace": "改成", "append": "追加",
          "modify": "常规基础上改"}

_WEEKDAY_ZH = "一二三四五六日"


def _weekday_zh(d: date) -> str:
    return "周" + _WEEKDAY_ZH[d.weekday()]


# ── date words → absolute date (local fallback, no network) ───
_CN_DIGITS = {"〇": 0, "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_NUM_RE = r"(?:\d{1,2}|[一二两三四五六七八九十]{1,3})"
_RELATIVE_DAYS = {
    "大前天": -3, "前天": -2, "昨天": -1, "昨晚": -1, "昨日": -1,
    "今天": 0, "今晚": 0, "今早": 0, "今日": 0,
    "明天": 1, "明早": 1, "明晚": 1, "明日": 1, "后天": 2,
}
_DATE_WORD_RE = re.compile(
    r"(?P<rel>大前天|前天|昨天|昨晚|昨日|今天|今晚|今早|今日|明天|明早|明晚|明日|后天)"
    r"|(?P<month>" + _NUM_RE + r")\s*月\s*(?P<mday>" + _NUM_RE + r")\s*[日号]"
    r"|(?P<day>" + _NUM_RE + r")\s*[日号]"
    r"|(?P<wprefix>上+|下+)?(?:周|星期|礼拜)(?P<wd>[一二三四五六日天])"
)


def _cn_int(s: str) -> Optional[int]:
    """'12' / '十二' / '二十一' → int; None when it is not a number."""
    s = s.strip()
    if s.isdigit():
        return int(s)
    try:
        if "十" in s:
            tens, _, ones = s.partition("十")
            return (_CN_DIGITS[tens] if tens else 1) * 10 + (_CN_DIGITS[ones] if ones else 0)
        return _CN_DIGITS[s]
    except KeyError:
        return None


def _safe_date(y: int, m: int, d: int) -> Optional[date]:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _pick_in_window(cands: list, today: date) -> Optional[date]:
    """The candidate inside [today-60d, today+7d] closest to today (so 「2 号」
    said on Dec 30 is Jan 2, 「28 号」 said on Dec 2 is Nov 28); when none is
    in the window, the first non-None one, which normalize_delta then warns
    about."""
    lo, hi = today - timedelta(days=DELTA_PAST_DAYS), today + timedelta(days=DELTA_FUTURE_DAYS)
    cands = [c for c in cands if c is not None]
    inside = [c for c in cands if lo <= c <= hi]
    if inside:
        return min(inside, key=lambda c: abs((c - today).days))
    return cands[0] if cands else None


def _local_date_from_text(text: str, today: date) -> Optional[date]:
    """Regex fallback for 「昨天 / 前天 / 明天 / 12 号 / 3 月 5 日 / 周三 / 上周五」.

    The leftmost date word wins. Month-less 「N 号」 means this month unless
    that is more than a week ahead, then last month; 「N 月 N 日」 picks the
    year that lands in the window (so 「12 月 30 号」 said on Jan 2 is last
    year). 「周X」 is the most recent such day, today included; 「上周X」 is
    that weekday of the previous Mon–Sun week.
    """
    m = _DATE_WORD_RE.search(text or "")
    if not m:
        return None
    if m.group("rel"):
        return today + timedelta(days=_RELATIVE_DAYS[m.group("rel")])
    if m.group("month"):
        mo, dd = _cn_int(m.group("month")), _cn_int(m.group("mday"))
        if not mo or not dd or not (1 <= mo <= 12):
            return None
        return _pick_in_window([_safe_date(today.year, mo, dd),
                                _safe_date(today.year - 1, mo, dd),
                                _safe_date(today.year + 1, mo, dd)], today)
    if m.group("day"):
        dd = _cn_int(m.group("day"))
        if not dd:
            return None
        this_m = today.replace(day=1)
        prev_m = (this_m - timedelta(days=1)).replace(day=1)
        next_m = (this_m + timedelta(days=32)).replace(day=1)
        return _pick_in_window([_safe_date(this_m.year, this_m.month, dd),
                                _safe_date(prev_m.year, prev_m.month, dd),
                                _safe_date(next_m.year, next_m.month, dd)], today)
    if m.group("wd"):
        target = 6 if m.group("wd") in "日天" else _WEEKDAY_ZH.index(m.group("wd"))
        prefix = m.group("wprefix") or ""
        if prefix:
            monday = today - timedelta(days=today.weekday())
            weeks = len(prefix) * (-1 if prefix[0] == "上" else 1)
            return monday + timedelta(days=7 * weeks + target)
        return today - timedelta(days=(today.weekday() - target) % 7)
    return None


def _parse_model_date(v) -> Optional[date]:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# ── prompt ────────────────────────────────────────────────────
def _today_block(today: date) -> str:
    lines = [f"今天：{today.isoformat()}（{_weekday_zh(today)}）"]
    for word, k in (("昨天", -1), ("前天", -2), ("大前天", -3), ("明天", 1), ("后天", 2)):
        d = today + timedelta(days=k)
        lines.append(f"{word}：{d.isoformat()}（{_weekday_zh(d)}）")
    lines.append("「周X / 星期X」指最近过去的那一天（今天就是周X 时指今天）：")
    for k in range(7):
        d = today - timedelta(days=k)
        lines.append(f"  {_weekday_zh(d)} = {d.isoformat()}")
    lines.append(f"「N 号」「N 月 N 日」按最近的那一次算（{today.month} 月里说「{today.day} 号」就是今天，"
                 f"说比今天晚一周以上的号数是上个月）。跨年也要算对。")
    return "\n".join(lines)


_DELTA_SKELETON = """{
  "date": "YYYY-MM-DD 或 null",
  "breakfast": {"op": "keep|default|skip|replace|modify", "items": [{"name": "…", "grams": 0, "estimated": true}],
                "remove": ["鸡蛋"], "add": []},
  "lunch":     {"op": "keep|default|skip|replace|modify", "items": [], "remove": [], "add": []},
  "dinner":    {"op": "keep|replace|append", "plan": false, "recipes": ["菜名"],
                "addon": [], "solo": [],
                "simple":   [{"name": "生菜", "portions": 1, "extras": [{"name": "酱油", "grams": 5, "estimated": true}], "estimated": false}],
                "leftover": [{"dish": "鸡", "share": 0.5, "items": [{"name": "鸡肉", "grams": 400, "estimated": true}], "estimated": false}]},
  "snack":     {"op": "keep|replace|append", "items": []},
  "fruits":    {"op": "keep|replace", "names": ["苹果"], "g_each": null},
  "staple":    {"op": "keep|replace|skip", "items": []}
}"""

_DELTA_PROMPT = """你是家庭饮食记录助手。用户随时用一两句话记录「某一天」饮食的**一部分**，像记账一样一笔一笔记，
每句话只说变化的部分。请把这句话解析成一条「增量」JSON：只写用户这句话说到的餐段，没提到的一律 op="keep"。
结果只用于预填一张确认卡，用户会检查后再保存，所以宁可估算并标 estimated=true，也不要留空。

【今天的日期】
[[TODAY_BLOCK]]

【已知水果名（优先沿用这些写法）】
[[FRUITS]]

【最近做过的菜（dinner.recipes 与 leftover.dish 尽量用这里的原名）】
[[RECIPES]]

【库存里的食材叫法（simple.name 与各 item.name 尽量用这里的写法，例如写「干香菇」而不是「香菇」）】
[[INVENTORY]]

【常规早餐 / 常规午餐（「照常」就是这些；「没吃鸡蛋」「没喝咖啡」这类只改其中一样的说法用 modify）】
[[USUAL]]

━━━━━━━━━━━━━━━━━━━━━━━━━━
【规则】
1. date：这句话记的是哪一天，输出 "YYYY-MM-DD"。按上面的日期表把「昨天 / 前天 / 大前天 / 明天 / 周X / 星期X / N 号 / N 月 N 日」
   换算成绝对日期；没说日期就填 null（= 今天）。「明天」用于提前记打算吃的，允许。
2. 六个段：breakfast / lunch / dinner / snack / fruits / staple。**没提到的段 op="keep"**，内容留空，不要猜。
3. op 词表：
   - keep    = 这句话没提到这个段
   - default = 「早饭照常」「午饭跟平时一样」「老样子」→ 只有 breakfast / lunch 用
   - skip    = 「没吃早饭」「中午没吃」「不吃主食」→ breakfast / lunch / staple 用
   - replace = 「改成」「其实是」「换成」，以及**直接陈述吃了什么**（「午餐外食牛肉面」「昨晚吃了剩菜」）
   - modify  = 常规照旧、只动其中一两样 → 只有 breakfast / lunch 用：「早餐没吃鸡蛋」「没喝咖啡」「粥没喝」
     「牛奶换成燕麦奶」「早上多加了 100 克盐水鸭」「鸡蛋吃了两个」「早餐只喝了咖啡」。
     remove 填常规里要去掉的东西，用口语里的叫法即可（"鸡蛋" / "咖啡" / "粥" / "牛奶" / "坚果"）；
     add 填加上的 item；「X 换成 Y」= remove X + add Y，Y 没说克数就沿用 X 的常规克数（estimated=true）；
     「鸡蛋吃了两个」= add 鸡蛋 110 g（同名会覆盖常规那份）；「只喝了咖啡」= remove 其余（"粥"、"鸡蛋"）。
     modify 时 items 留空。整餐没吃是 skip，整餐换成别的是 replace，不要混。
   - append  = 「又吃了」「再加」「还吃了」「另外加了」→ 只有 dinner / snack 用
4. item = {"name", "grams", "estimated"}：用户说了克数/毫升 → 原样填，estimated=false（1 ml 按 1 g）；
   只说「一碗 / 一个 / 一袋」→ 按常见份量估克重，estimated=true（一碗面约 500 g，一个包子约 80 g，一个鸡蛋约 55 g，
   一份盖饭约 450 g，一袋薯片约 50 g，一杯奶茶约 500 g，一块巧克力约 30 g，一小把坚果约 20 g）。name 用中文、去掉数量词。
5. breakfast / lunch 的 items 是本人吃的东西（每人份）。早午餐没有 simple / leftover 格子：中午吃了剩菜或自己随手做的菜，
   就按 items 写（「中午吃了点剩的红烧肉」→ items=[{"name": "红烧肉", "grams": 150, "estimated": true}]），不要给空 items。
6. dinner（五个格子可以同时出现）：
   - plan=true：「按规划」「照菜单做了」「做了今天规划的菜」。此时 recipes 可为空。
   - recipes：做了菜谱库里的菜，按菜名列出，用【最近做过的菜】里的原名。
   - addon：两人共用的临时加菜（「我们又炒了个青菜」），写整道菜的**总克数**，系统会 ÷2。
   - solo：外食、外卖、只有我一个人吃的东西，写**每人份**克数。
   - simple：不值得写菜谱的家常做法——微波一份生菜、拍黄瓜加酱油、水煮蛋、泡面。单位是**份**：
     「1 份」「一根」「一个」→ portions=1，「半份」→ 0.5；用户说了份数 estimated=false，没说就按 1 份估 estimated=true。
     额外加的调料 / 配料（酱油、香油、芝麻、蒜末…）放进 extras，按克估（一勺酱油约 5 g，几滴香油约 2 g，一勺醋约 5 g）。
   - leftover：之前做过的菜剩下来又吃了。dish 是菜名线索（尽量对齐【最近做过的菜】，对不上就用原话里的叫法）；
     share 是吃掉了整道菜（两人份）的几分之几：「半只鸡」→ 0.5（estimated=false），「2 份剩菜」「吃了点剩菜」没说比例 →
     每道按 0.25 估（estimated=true）。items 是你按常识估的这部分里主要食材的克数（estimated=true），引擎对不上菜谱时兜底用。
     「剩菜」「剩饭」「剩的」只是说明是剩下来的，**不是菜名**：「2 份剩菜半只鸡半只鸭」= 两道（鸡 0.5、鸭 0.5），
     不要再加一条 dish="剩菜"；只说「吃了点剩菜」没提具体是什么时才用 dish="剩菜"（share 0.25，estimated=true）。
7. snack：三餐之外的额外进食——零食、加餐、下午茶、夜宵、宵夜，以及「又吃了一袋薯片」这类说法。
   注意「晚餐又加了一个菜」是 dinner append（进 addon 或 simple），不是 snack。
8. fruits：提到水果 → op="replace"，names 列名字（沿用已知水果名）；说了每种多少克填 g_each，没说填 null；「没吃水果」→ names=[]。
9. staple：主食（米饭、面条、馒头）。「不吃主食」「没吃饭」→ skip；「米饭 150 克」→ replace + items；「吃了米饭」→ replace，按一碗约 150 g 估。
10. 一句话里几个段同时出现是常态：「午餐外食牛肉面，又吃了一袋薯片」= lunch replace + snack append，其余 keep。

━━━━━━━━━━━━━━━━━━━━━━━━━━
【例子】（这几个例子假设今天是 [[TODAY]]）

原话：昨天晚上吃了 2 份剩菜半只鸡半只鸭，微波了 1 份生菜，拍黄瓜 1 根加酱油
输出：
{"date": "[[EX1_DATE]]",
 "breakfast": {"op": "keep", "items": []}, "lunch": {"op": "keep", "items": []},
 "dinner": {"op": "replace", "plan": false, "recipes": [], "addon": [], "solo": [],
            "simple": [{"name": "生菜", "portions": 1, "extras": [], "estimated": false},
                       {"name": "黄瓜", "portions": 1, "extras": [{"name": "酱油", "grams": 5, "estimated": true}], "estimated": false}],
            "leftover": [{"dish": "鸡", "share": 0.5, "items": [{"name": "鸡肉", "grams": 400, "estimated": true}], "estimated": false},
                         {"dish": "鸭", "share": 0.5, "items": [{"name": "鸭肉", "grams": 400, "estimated": true}], "estimated": false}]},
 "snack": {"op": "keep", "items": []}, "fruits": {"op": "keep", "names": [], "g_each": null}, "staple": {"op": "keep", "items": []}}

原话：午餐外食牛肉面 500 克，又吃了一袋薯片 50 克
输出：
{"date": null,
 "breakfast": {"op": "keep", "items": []},
 "lunch": {"op": "replace", "items": [{"name": "牛肉面", "grams": 500, "estimated": false}]},
 "dinner": {"op": "keep", "plan": false, "recipes": [], "addon": [], "solo": [], "simple": [], "leftover": []},
 "snack": {"op": "append", "items": [{"name": "薯片", "grams": 50, "estimated": false}]},
 "fruits": {"op": "keep", "names": [], "g_each": null}, "staple": {"op": "keep", "items": []}}

原话：早餐没吃鸡蛋，加了 100 克盐水鸭，咖啡照常喝了
输出：
{"date": null,
 "breakfast": {"op": "modify", "items": [], "remove": ["鸡蛋"],
               "add": [{"name": "盐水鸭", "grams": 100, "estimated": false}]},
 "lunch": {"op": "keep", "items": [], "remove": [], "add": []},
 "dinner": {"op": "keep", "plan": false, "recipes": [], "addon": [], "solo": [], "simple": [], "leftover": []},
 "snack": {"op": "keep", "items": []}, "fruits": {"op": "keep", "names": [], "g_each": null}, "staple": {"op": "keep", "items": []}}

原话：今天没吃早饭，晚餐按规划
输出：
{"date": null,
 "breakfast": {"op": "skip", "items": []}, "lunch": {"op": "keep", "items": []},
 "dinner": {"op": "replace", "plan": true, "recipes": [], "addon": [], "solo": [], "simple": [], "leftover": []},
 "snack": {"op": "keep", "items": []}, "fruits": {"op": "keep", "names": [], "g_each": null}, "staple": {"op": "keep", "items": []}}

━━━━━━━━━━━━━━━━━━━━━━━━━━
【输出 JSON】严格按下面的结构，所有 key 都要出现，不含 markdown 包裹：
[[SKELETON]]

【用户原话】
[[RAW]]
"""


def _usual_block() -> str:
    """常规早午餐, 按口语组件分行, 带克数 — 让模型知道 remove 该叫什么、换东西时沿用多少克。"""
    from utils.meal_defaults import BFST_INGS, LUNCH_INGS, BFST_COMPONENTS, LUNCH_COMPONENTS, MEAL_ZH
    lines = []
    for meal, ings, comps in (("breakfast", BFST_INGS, BFST_COMPONENTS), ("lunch", LUNCH_INGS, LUNCH_COMPONENTS)):
        by_name = {i["name"]: i for i in ings}
        seen: set = set()
        parts = []
        for comp, names in comps.items():
            names = [n for n in names if n in by_name and n not in seen]
            if not names:
                continue
            seen.update(names)
            inner = "、".join(f"{n} {by_name[n]['amount']:g} g" for n in names)
            parts.append(f"「{comp}」= {inner}" if len(names) > 1 or names[0] != comp else f"「{comp}」{by_name[comp]['amount']:g} g")
        lines.append(f"常规{MEAL_ZH[meal]}：" + "；".join(parts))
    return "\n".join(lines)


def _build_delta_prompt(text: str, today: date, known_fruits, recent_recipe_names, inventory_names) -> str:
    def _join(lst):
        return "、".join(str(x) for x in (lst or []) if str(x).strip()) or "（无）"
    return (_DELTA_PROMPT
            .replace("[[TODAY_BLOCK]]", _today_block(today))
            .replace("[[TODAY]]", f"{today.isoformat()}（{_weekday_zh(today)}）")
            .replace("[[EX1_DATE]]", (today - timedelta(days=1)).isoformat())
            .replace("[[FRUITS]]", _join(known_fruits))
            .replace("[[RECIPES]]", _join(recent_recipe_names))
            .replace("[[INVENTORY]]", _join(inventory_names))
            .replace("[[USUAL]]", _usual_block())
            .replace("[[SKELETON]]", _DELTA_SKELETON)
            .replace("[[RAW]]", (text or "").strip()))


def parse_day_delta(text: str, *, today: date, known_fruits: Optional[list] = None,
                    recent_recipe_names: Optional[list] = None,
                    inventory_names: Optional[list] = None) -> dict:
    """One Gemini call → a normalised delta (schema in the section comment).

    ``today`` is passed in (not read from the clock) so the date arithmetic in
    the prompt and in the fallback agree and tests can pin it. Network / JSON
    errors propagate like ``parse_day_text``.
    """
    prompt = _build_delta_prompt(text, today, known_fruits, recent_recipe_names, inventory_names)
    return normalize_delta(_call_gemini_json(prompt), today=today, text=text)


# ── normaliser (pure) ─────────────────────────────────────────
def _num(v) -> Optional[float]:
    """Finite float from a number or a numeric-ish string ('50', '50 g'); else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        m = re.match(r"\s*(-?\d+(?:\.\d+)?)", v)
        if not m:
            return None
        f = float(m.group(1))
    else:
        return None
    return None if (math.isnan(f) or math.isinf(f)) else f


def normalize_delta(raw: dict, *, today: date, text: Optional[str] = None) -> dict:
    """Coerce a model answer into the strict delta schema. Pure, no network.

    * missing / null section, missing or unknown ``op`` → ``keep``
      (unknown op also leaves a ``_warnings`` line — silently ignoring a
      segment is the 「界面正常、数据已错」 shape)
    * section filled but ``op`` missing → the section's natural op
      (replace for meals/fruits/staple, append for dinner/snack) + warning
    * ``date``: unparseable → try the date words in ``text``; outside
      [today-60d, today+7d] → None + warning; equal to today → None
    * item without a positive numeric ``grams`` → dropped + warning;
      ``estimated`` defaults to True (a missing flag means "not vouched for")
    * ``simple.portions`` / ``leftover.share`` not positive → 1.0 / 0.25,
      ``estimated=True``, warning; share > 1 clamped to 1
    * empty names dropped everywhere
    """
    if not isinstance(raw, dict):
        raise ValueError("模型没有返回 JSON 对象")
    warnings: list = []

    def _items(lst, where: str) -> list:
        out = []
        for it in (lst if isinstance(lst, list) else []):
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            g = _num(it.get("grams"))
            if g is None or g <= 0:
                warnings.append(f"{where}：「{name}」没有可用的克数，已忽略")
                continue
            if g > MAX_ITEM_G:
                warnings.append(f"{where}：「{name}」{g:g} g 不像一个人一顿的量（上限 {MAX_ITEM_G} g），已忽略")
                continue
            out.append({"name": name, "grams": g, "estimated": bool(it.get("estimated", True))})
        return out

    def _names(lst) -> list:
        out = []
        for x in (lst if isinstance(lst, list) else []):
            s = str(x or "").strip() if not isinstance(x, dict) else str(x.get("name") or "").strip()
            if s and s not in out:
                out.append(s)
        return out

    def _section(key: str) -> dict:
        sec = raw.get(key)
        return sec if isinstance(sec, dict) else {}

    def _op(sec: dict, key: str, has_content: bool) -> str:
        op = sec.get("op")
        if op is None or str(op).strip() == "":
            if has_content:
                inferred = _DELTA_INFERRED_OP[key]
                warnings.append(f"{_DELTA_ZH[key]}：模型没给 op，按「{_OP_ZH[inferred]}」处理")
                return inferred
            return "keep"
        op = str(op).strip().lower()
        if op not in _DELTA_OPS[key]:
            warnings.append(f"{_DELTA_ZH[key]}：不认识的 op「{op}」，按保持处理")
            return "keep"
        return op

    # ── breakfast / lunch ──
    def _meal(key: str) -> dict:
        sec = _section(key)
        zh = _DELTA_ZH[key]
        items = _items(sec.get("items"), zh)
        remove = _names(sec.get("remove"))
        add = _items(sec.get("add"), zh)
        has_edit = bool(sec.get("remove")) or bool(sec.get("add"))
        if (sec.get("op") in (None, "")) and has_edit and not sec.get("items"):
            # remove/add filled, op forgotten: that is a modify, not a replace
            warnings.append(f"{zh}：模型没给 op，按「{_OP_ZH['modify']}」处理")
            op = "modify"
        else:
            op = _op(sec, key, bool(sec.get("items")) or has_edit)
        if op == "modify":
            # Lenient: things the model put under `items` on a modify are additions.
            add = add + [it for it in items if it not in add]
            items = []
            if not remove and not add:
                warnings.append(f"{zh}：说要在常规上改，但没读出去掉或加上什么，这一餐先不动")
                op = "keep"
        elif op == "replace":
            remove, add = [], []
            if not items:
                # A replace with nothing in it would record the meal as "custom,
                # empty" — i.e. eaten nothing — which is never what was said.
                warnings.append(f"{zh}：说了吃了什么，但没读出一样带克数的食物，这一餐先不动")
                op = "keep"
        else:
            items, remove, add = [], [], []
        return {"op": op, "items": items, "remove": remove, "add": add}

    out: dict = {"date": None, "breakfast": _meal("breakfast"), "lunch": _meal("lunch")}

    # ── dinner ──
    sec = _section("dinner")
    simple = []
    for it in (sec.get("simple") if isinstance(sec.get("simple"), list) else []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        est = bool(it.get("estimated", False))
        p = _num(it.get("portions"))
        if p is None or p <= 0:
            warnings.append(f"简单菜「{name}」没有可用的份数，按 1 份估")
            p, est = 1.0, True
        elif p > MAX_PORTIONS:
            warnings.append(f"简单菜「{name}」{p:g} 份不像一个人一顿的量，按 1 份估")
            p, est = 1.0, True
        simple.append({"name": name, "portions": p,
                       "extras": _items(it.get("extras"), f"简单菜「{name}」的配料"),
                       "estimated": est})
    leftover = []
    for it in (sec.get("leftover") if isinstance(sec.get("leftover"), list) else []):
        if not isinstance(it, dict):
            continue
        dish = str(it.get("dish") or "").strip()
        items = _items(it.get("items"), f"剩菜「{dish or '?'}」")
        if not dish:
            if not items:
                continue
            dish = "剩菜"
            warnings.append("有一道剩菜没有菜名，记为「剩菜」")
        est = bool(it.get("estimated", False))
        s = _num(it.get("share"))
        if s is None or s <= 0:
            warnings.append(f"剩菜「{dish}」没有比例，按 ¼ 估")
            s, est = 0.25, True
        elif s > 1:
            warnings.append(f"剩菜「{dish}」比例 {s:g} 超过整道菜，按整道算")
            s, est = 1.0, True
        leftover.append({"dish": dish, "share": s, "items": items, "estimated": est})
    plan = bool(sec.get("plan", False))
    recipes = _names(sec.get("recipes"))
    addon = _items(sec.get("addon"), "晚餐加菜")
    solo = _items(sec.get("solo"), "晚餐外食")
    has = plan or any(sec.get(k) for k in ("recipes", "addon", "solo", "simple", "leftover"))
    op = _op(sec, "dinner", bool(has))
    if op == "keep":
        plan, recipes, addon, solo, simple, leftover = False, [], [], [], [], []
    out["dinner"] = {"op": op, "plan": plan, "recipes": recipes, "addon": addon,
                     "solo": solo, "simple": simple, "leftover": leftover}

    # ── snack ──
    sec = _section("snack")
    items = _items(sec.get("items"), "零食")
    op = _op(sec, "snack", bool(sec.get("items")))
    out["snack"] = {"op": op, "items": items if op != "keep" else []}

    # ── fruits ──
    sec = _section("fruits")
    names = _names(sec.get("names"))
    g_each = None
    if sec.get("g_each") not in (None, ""):
        g_each = _num(sec.get("g_each"))
        if g_each is None or g_each <= 0:
            warnings.append(f"水果：每种克数「{sec.get('g_each')}」无效，已忽略")
            g_each = None
    op = _op(sec, "fruits", bool(sec.get("names")) or g_each is not None)
    if op == "keep":
        names, g_each = [], None
    out["fruits"] = {"op": op, "names": names, "g_each": g_each}

    # ── staple ──
    sec = _section("staple")
    items = _items(sec.get("items"), "主食")
    op = _op(sec, "staple", bool(sec.get("items")))
    out["staple"] = {"op": op, "items": items if op == "replace" else []}

    # ── date ──
    d = None
    rv = raw.get("date")
    if rv not in (None, "") and str(rv).strip().lower() not in ("null", "none", "今天"):
        d = _parse_model_date(rv)
        if d is None:
            warnings.append(f"日期「{rv}」看不懂，改按原话里的日期词")
    if d is None and text:
        d = _local_date_from_text(text, today)
    if d is not None:
        lo, hi = today - timedelta(days=DELTA_PAST_DAYS), today + timedelta(days=DELTA_FUTURE_DAYS)
        if not (lo <= d <= hi):
            warnings.append(f"日期 {d.isoformat()} 超出可记录范围（最近 {DELTA_PAST_DAYS} 天到未来 "
                            f"{DELTA_FUTURE_DAYS} 天），已按今天处理")
            d = None
        elif d == today:
            d = None
    out["date"] = d.isoformat() if d else None
    out["_warnings"] = warnings
    return out


# ── confirm-card summary (pure) ───────────────────────────────
_FRACTIONS = ((0.25, "¼"), (1 / 3, "⅓"), (0.5, "½"), (2 / 3, "⅔"), (0.75, "¾"))


def _frac(x: float) -> str:
    """0.5 → ½, 1 → 1, 1.5 → 1½, 0.4 → 0.4."""
    whole, rest = int(x), x - int(x)
    if rest < 0.02:
        return str(whole)
    for val, sym in _FRACTIONS:
        if abs(rest - val) < 0.02:
            return (str(whole) if whole else "") + sym
    return f"{x:g}"


def _q(flag: bool) -> str:
    return " ❓" if flag else ""


def _delta_items_str(items: list) -> str:
    if not items:
        return "（无）"
    return "、".join(f"{it['name']} {it['grams']:g} g{_q(it.get('estimated'))}" for it in items)


def _date_line(d, today: date) -> str:
    if not d:
        return f"📅 今天（{today:%m-%d}）"
    d = d if isinstance(d, date) else date.fromisoformat(str(d))
    k = (d - today).days
    rel = {-3: "大前天", -2: "前天", -1: "昨天", 0: "今天", 1: "明天", 2: "后天"}
    if k in rel:
        return f"📅 {rel[k]}（{d:%m-%d}）"
    if -7 < k < 0:
        return f"📅 {_weekday_zh(d)}（{d:%m-%d}）"
    return f"📅 {d:%m-%d}（{_weekday_zh(d)}）"


def describe_delta(delta: dict, *, today: date) -> list:
    """Chinese one-liners for the confirm card: a date line, then one line per
    section that is not ``keep``. Estimated quantities carry ❓."""
    lines = [_date_line(delta.get("date"), today)]

    for key, emoji in (("breakfast", "🌅"), ("lunch", "☀️")):
        sec = delta.get(key) or {}
        op = sec.get("op", "keep")
        if op == "keep":
            continue
        zh = _DELTA_ZH[key]
        if op == "default":
            lines.append(f"{emoji} {zh}（照常）")
        elif op == "skip":
            lines.append(f"{emoji} {zh}（没吃）")
        elif op == "modify":
            bits = []
            if sec.get("remove"):
                bits.append("− " + "、".join(sec["remove"]))
            if sec.get("add"):
                bits.append("+ " + _delta_items_str(sec["add"]))
            lines.append(f"{emoji} {zh}（常规基础上改）：{' · '.join(bits)}")
        else:
            lines.append(f"{emoji} {zh}（改成）：{_delta_items_str(sec.get('items') or [])}")

    dn = delta.get("dinner") or {}
    if dn.get("op", "keep") != "keep":
        parts = []
        if dn.get("plan"):
            parts.append("按规划")
        if dn.get("recipes"):
            parts.append("菜谱 " + "、".join(dn["recipes"]))
        if dn.get("addon"):
            parts.append("加菜(共用) " + _delta_items_str(dn["addon"]))
        if dn.get("solo"):
            parts.append("外食/单份 " + _delta_items_str(dn["solo"]))
        if dn.get("leftover"):
            parts.append("剩菜 " + " · ".join(
                f"{lo['dish']} {_frac(lo['share'])}{_q(lo.get('estimated'))}" for lo in dn["leftover"]))
        if dn.get("simple"):
            bits = []
            for sp in dn["simple"]:
                s = f"{sp['name']} {_frac(sp['portions'])} 份{_q(sp.get('estimated'))}"
                if sp.get("extras"):
                    s += " + " + _delta_items_str(sp["extras"])
                bits.append(s)
            parts.append("简单菜 " + " · ".join(bits))
        lines.append(f"🌙 晚餐（{_OP_ZH[dn['op']]}）：{' · '.join(parts) if parts else '（清空）'}")

    sn = delta.get("snack") or {}
    if sn.get("op", "keep") != "keep":
        lines.append(f"🍪 零食（{_OP_ZH[sn['op']]}）：{_delta_items_str(sn.get('items') or [])}")

    fr = delta.get("fruits") or {}
    if fr.get("op", "keep") != "keep":
        if fr.get("names"):
            s = "、".join(fr["names"])
            if fr.get("g_each"):
                s += f"，各 {fr['g_each']:g} g"
            lines.append(f"🍎 水果（改成）：{s}")
        else:
            lines.append("🍎 水果（改成）：没吃水果")

    stp = delta.get("staple") or {}
    op = stp.get("op", "keep")
    if op == "skip":
        lines.append("🍚 主食（不吃）")
    elif op == "replace":
        lines.append(f"🍚 主食（改成）：{_delta_items_str(stp.get('items') or [])}")

    return lines
