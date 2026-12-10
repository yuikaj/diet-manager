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
import os
import re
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


# ── Gemini call ───────────────────────────────────────────────
def parse_day_text(text: str, known_fruits: Optional[list] = None) -> dict:
    """One Gemini call → normalised dict (see module docstring for the shape).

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
        model="gemini-flash-lite-latest",
        contents=_PROMPT.format(raw=text.strip(),
                                fruits="、".join(known_fruits or []) or "（无）"),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    body = re.sub(r"^```(?:json)?\s*", "", (resp.text or "").strip())
    body = re.sub(r"\s*```$", "", body)
    return normalize_parsed(json.loads(body))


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
