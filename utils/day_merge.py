"""「饮食记录」的引擎层：把一天的记录当成一个可增量修改的 dict。

Why this module exists
----------------------
全日营养 was built for one sitting: at night you set every widget, press 计算,
press 保存, and the whole row is written at once. 「一句话记一天」(§53) kept that
shape — one sentence described the whole day. Logging as you go
(「中午吃了碗面」 at noon, 「晚上按规划」 at 8pm) needs the opposite: each
sentence names only what changed, and everything else must stay as it was.

So a day is modelled as one plain dict — `empty_day()` — whose keys ARE the
keyword arguments of `views.nutrition.engine.compute_fullday`, plus two new
buckets (`simple_ings`, `leftovers`) that are stored raw and expanded only at
compute time. `day_from_log()` restores that dict from a `daily_logs` row,
`merge_day()` applies one parsed increment, `to_compute_kwargs()` turns it back
into what the engine wants. Storage stays what it was: the same row, the same
`dinner_placeholder` blob with two more keys, no migration.

Pure on purpose (decisions §44/§53): nothing here imports streamlit, reads
session state or writes the DB. The only exceptions sit at the very bottom of
the file (`stored_extra_buckets` reads one row, `deduct_simple` writes stock
through `utils.cache`) and are kept out of the pure part so the rest can be
unit-tested without a Streamlit runtime.

Two per-person buckets, no ÷2 (same rule as `solo_ings`/`snack_ings`, §33b):

* 简单菜 `simple_ings` — a dish not worth a recipe card (微波一份生菜, 拍黄瓜).
  Logged in 份 against the inventory row of the same name, so its grams are
  `portion_weight_g × portions` — the one number the inventory already knows
  — and it is deducted from stock exactly like 确认扣减 (`reason="cook"`).
* 剩菜 `leftovers` — part of a dish cooked earlier this week. Priced as that
  recipe's *two-person* ingredient list × `share` (eating half of yesterday's
  鸡 means half of what the pot held, which is already the per-person figure
  for a share of 0.5). Not deducted: the ingredients left the fridge the day
  the dish was cooked.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Callable, Optional

from utils.inventory_state import canonical
from utils.meal_defaults import MEAL_ZH, modify_meal

# Fallback grams for one 份 of a simple dish whose name is not in the inventory
# at all (so there is no row, no category, no portion_weight_g to go by).
UNKNOWN_PORTION_G = 100.0

# Keys of a day dict, in a fixed order so two days compare predictably.
DAY_KEYS = (
    "bfst_skip", "bfst_custom_ings", "lunch_skip", "lunch_custom_ings",
    "fruits", "fruit_g", "rids", "addon_ings", "solo_ings", "snack_ings",
    "staple_ings", "simple_ings", "leftovers",
)

_MEAL_OPS   = {"keep", "default", "skip", "replace", "modify"}
_DINNER_OPS = {"keep", "replace", "append"}
_SNACK_OPS  = {"keep", "replace", "append"}
_FRUIT_OPS  = {"keep", "replace"}
_STAPLE_OPS = {"keep", "replace", "skip"}


# ── The day dict ─────────────────────────────────────────────

def empty_day() -> dict:
    """The day that gets created the first time anything is logged for a date.

    Defaults are the ones the 全日营养 console starts from: 早餐/午餐 = 常规
    (not skipped, no custom list), 晚餐 empty, 主食 不吃 (empty list — the
    console's 白米饭 default is a widget default, not a fact about the day),
    水果 none at 65 g. A date that was never written stays 「没记录」; this is
    only what the first increment is applied on top of.
    """
    return {
        "bfst_skip": False, "bfst_custom_ings": [],
        "lunch_skip": False, "lunch_custom_ings": [],
        "fruits": [], "fruit_g": 65,
        "rids": [],
        "addon_ings": [], "solo_ings": [], "snack_ings": [],
        "staple_ings": [],
        "simple_ings": [], "leftovers": [],
    }


def _loads(raw, default):
    if not raw:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def day_from_log(log: Optional[dict]) -> dict:
    """Rebuild the day dict from a `daily_logs` row (what `get_daily_log` returns).

    Column → key mapping is exactly what `save_daily_log` writes:
      breakfast / lunch        {"mode": default|custom|skip, "custom": [ing]}
      dinner_recipe_ids        [rid]
      dinner_staple            [ing]
      dinner_placeholder       {fruits, fruit_g_each, addon_ings, solo_ings,
                                snack_ings, simple_ings, leftovers}
    A missing breakfast/lunch blob reads as 常规 — the console's own default —
    and every blob key is `.get()`: rows written before snack_ings (§58) or
    before this module simply lack the keys. `None` (no row) gives `empty_day()`.
    """
    day = empty_day()
    if not log:
        return day
    for col, skip_key, custom_key in (("breakfast", "bfst_skip", "bfst_custom_ings"),
                                      ("lunch", "lunch_skip", "lunch_custom_ings")):
        blob = _loads(log.get(col), {}) or {}
        mode = blob.get("mode", "default")
        day[skip_key] = mode == "skip"
        day[custom_key] = list(blob.get("custom") or []) if mode == "custom" else []

    extra = _loads(log.get("dinner_placeholder"), {}) or {}
    day["fruits"]  = list(extra.get("fruits") or [])
    raw_g = extra.get("fruit_g_each")
    try:
        day["fruit_g"] = 65 if raw_g in (None, "") else int(float(raw_g))
    except (TypeError, ValueError):
        day["fruit_g"] = 65
    day["addon_ings"]  = list(extra.get("addon_ings") or [])
    day["solo_ings"]   = list(extra.get("solo_ings") or [])
    day["snack_ings"]  = list(extra.get("snack_ings") or [])
    day["simple_ings"] = [dict(s) for s in (extra.get("simple_ings") or [])]
    day["leftovers"]   = [dict(l) for l in (extra.get("leftovers") or [])]

    day["rids"]        = list(_loads(log.get("dinner_recipe_ids"), []) or [])
    day["staple_ings"] = list(_loads(log.get("dinner_staple"), []) or [])
    return day


# ── Item shapes ──────────────────────────────────────────────

def _to_ing(item: Optional[dict]) -> Optional[dict]:
    """Parser item {name, grams, estimated} → engine ingredient
    {name, amount, unit:"g", intake_ratio:1.0}. Already-shaped ingredients
    (with `amount`) pass through. Items without a usable name or a positive
    weight are dropped: a 0 g line would price at 0 and look recorded."""
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    raw = item.get("grams", item.get("amount"))
    try:
        amount = float(raw)
    except (TypeError, ValueError):
        return None
    if amount <= 0:
        return None
    out = {"name": name, "amount": amount,
           "unit": str(item.get("unit") or "g"), "intake_ratio": 1.0}
    if item.get("estimated"):
        out["estimated"] = True
    return out


def _to_ings(items) -> list:
    return [ing for ing in (_to_ing(i) for i in (items or [])) if ing]


def _to_item(item: Optional[dict]) -> Optional[dict]:
    """Normalise one parser item for storage: {name, grams, estimated}.
    Accepts engine-shaped ingredients too, so re-storing what came out of
    `day_from_log` is lossless."""
    ing = _to_ing(item)
    if ing is None:
        return None
    return {"name": ing["name"], "grams": ing["amount"],
            "estimated": bool(item.get("estimated"))}


def _to_items(items) -> list:
    return [it for it in (_to_item(i) for i in (items or [])) if it]


# ── Name matching ────────────────────────────────────────────

def match_recipe_name_str(query: str, recipes_by_name: dict) -> Optional[str]:
    """The recipe *name* a spoken dish resolves to (see `match_recipe_name`).

    Exact name first; then recipes whose name contains the words
    (「鸡毛菜」→「清炒鸡毛菜」) — among those, one that *ends* with the words
    beats one that merely contains them, because a dish name ends with its
    main ingredient (「鸡」→「白切鸡」, not 「清炒鸡毛菜」), then the shortest;
    then the words containing a recipe name, longest name first (it covers
    most of what was said). None when nothing fits. Callers show the resolved
    name on the confirm card when it differs from what was said (§67)."""
    q = (query or "").strip()
    if not q:
        return None
    if q in recipes_by_name:
        return q
    hits = [n for n in recipes_by_name if n and q in n]
    if hits:
        return min(hits, key=lambda n: (not n.endswith(q), len(n)))
    hits = [n for n in recipes_by_name if n and n in q]
    if hits:
        return max(hits, key=len)
    return None


def match_recipe_name(query: str, recipes_by_name: dict) -> Optional[str]:
    """Recipe id for a dish named in speech; `match_recipe_name_str` picks it."""
    name = match_recipe_name_str(query, recipes_by_name)
    return None if name is None else _rid(recipes_by_name[name])


def _rid(v) -> Optional[str]:
    if isinstance(v, dict):
        return v.get("id")
    return v


def _parse_dt(s) -> datetime:
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return datetime.min


def match_recent_recipe(dish: str, recent_recipes: list) -> Optional[dict]:
    """The recently cooked recipe a leftover refers to. `dish` is whatever the
    sentence said (「鸡」「半只鸭」「白切鸡」).

    Order: the dish *contains* a recipe name (「半只白切鸡」→ 白切鸡; longest
    name, then most recent) → the recipe name contains the dish — a name that
    ends with it first (「鸡」→ 白切鸡 / 椰子鸡 before 清炒鸡毛菜, dish names end
    with the main ingredient), then the most recently cooked, because 「剩菜」
    almost always means last night's pot. The match is shown on the confirm
    card (§67): a one-character dish word is genuinely ambiguous and the
    person, not this function, has the last word.
    """
    d = (dish or "").strip()
    if not d:
        return None
    recent = [r for r in (recent_recipes or []) if r.get("name")]
    covered = [r for r in recent if r["name"] in d]
    if covered:
        return max(covered, key=lambda r: (len(r["name"]), _parse_dt(r.get("last_cooked"))))
    hits = [r for r in recent if d in r["name"]]
    if not hits:
        return None
    return max(hits, key=lambda r: (r["name"].endswith(d), _parse_dt(r.get("last_cooked"))))


# ── Merge ────────────────────────────────────────────────────

def _op(section: Optional[dict], allowed: set) -> str:
    """The section's op, with anything missing or unknown read as `keep`:
    an increment that does not mention a meal must leave it alone (§53)."""
    if not isinstance(section, dict):
        return "keep"
    op = str(section.get("op") or "keep")
    return op if op in allowed else "keep"


def _merge_simple(existing: list, incoming: list) -> list:
    """Append simple dishes, folding a same-name entry into one row with the
    portions summed — but only into a row that has NOT been deducted yet. A
    deducted row is closed: its stock is already gone, and `deduct_simple`
    skips it, so adding portions to it would never reach the inventory."""
    out = [dict(s) for s in existing]
    for new in incoming:
        target = next((s for s in out
                       if not s.get("deducted")
                       and canonical(s.get("name")) == canonical(new.get("name"))), None)
        if target is None:
            out.append(new)
        else:
            target["portions"] = float(target.get("portions") or 0) + float(new.get("portions") or 0)
            target["extras"] = list(target.get("extras") or []) + list(new.get("extras") or [])
    return out


def _simple_entries(raw: list) -> list:
    out = []
    for s in raw or []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        try:
            portions = float(s.get("portions") if s.get("portions") is not None else 1.0)
        except (TypeError, ValueError):
            portions = 1.0
        if portions <= 0:
            continue
        out.append({"name": name, "portions": portions,
                    "extras": _to_items(s.get("extras")),
                    "deducted": bool(s.get("deducted", False))})
    return out


def _leftover_entries(raw: list, recent_recipes: list, notes: list) -> list:
    out = []
    for l in raw or []:
        if not isinstance(l, dict):
            continue
        dish = str(l.get("dish") or "").strip()
        try:
            share = float(l.get("share") if l.get("share") is not None else 0.5)
        except (TypeError, ValueError):
            share = 0.5
        if share <= 0:
            continue
        hit = match_recent_recipe(dish, recent_recipes)
        items = _to_items(l.get("items"))
        if hit is None and not items:
            notes.append(f"剩菜「{dish or '?'}」没对上最近 7 天做过的菜，也没有食材估算，按 0 计")
        elif hit is None:
            notes.append(f"剩菜「{dish}」没对上最近 7 天做过的菜，用估算的食材克数")
        elif hit.get("name") != dish:
            # Substring matching is how 「半只鸡」 finds 白切鸡 — and how it could
            # find 清炒鸡毛菜. Always say which pot it was priced as.
            notes.append(f"剩菜「{dish}」按「{hit['name']}」算")
        out.append({"dish": dish or (hit or {}).get("name") or "",
                    "share": share,
                    "recipe_id": hit.get("id") if hit else None,
                    "items": items})
    return out


def merge_day(day: dict, delta: dict, *, recipes_by_name: dict,
              recent_recipes: list, plan_rids: list) -> dict:
    """Apply one parsed increment to a day and return the new day.

    Never mutates `day`. Section ops:
      keep     — section untouched (also the reading of a missing/unknown op)
      default  — 早/午餐 back to 常规
      skip     — meal not eaten (主食: nothing)
      replace  — the section is now exactly what the sentence says
      append   — added on top (晚餐 / 零食 only)
      modify   — 早/午餐 only: the usual list (or the day's current custom
                 list) minus `remove` plus `add`, resolved by
                 utils.meal_defaults.modify_meal; stored as a plain custom
                 list, so nothing downstream learns a new mode

    Dinner `recipes` are names, resolved against `recipes_by_name`
    ({name: recipe dict or id}); `plan: true` folds `plan_rids` in. Leftovers
    are resolved against `recent_recipes` (see `match_recent_recipe`). Simple
    dishes are stored with `deducted: False` so the confirm step knows what is
    still owed to the inventory.

    Diagnostics (a dish name that matched nothing, a leftover with no recipe
    and no items) go to the returned dict's `"notes"` list; `to_compute_kwargs`
    strips it, so the dict is still one `**` away from `compute_fullday`.

    `delta` must be `normalize_delta` output (every section a dict with the
    documented keys and list fields); raw model JSON is not coerced here.

    `replace` on a dinner whose simple dishes were already deducted drops the
    entries but cannot give the stock back; a note says so before confirming.
    """
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in day.items()}
    for k, v in empty_day().items():
        out.setdefault(k, v)
    notes: list = []
    delta = delta or {}

    # 早餐 / 午餐
    for sec, skip_key, custom_key in (("breakfast", "bfst_skip", "bfst_custom_ings"),
                                      ("lunch", "lunch_skip", "lunch_custom_ings")):
        section = delta.get(sec)
        op = _op(section, _MEAL_OPS)
        if op == "default":
            out[skip_key], out[custom_key] = False, []
        elif op == "skip":
            out[skip_key], out[custom_key] = True, []
        elif op == "replace":
            out[skip_key], out[custom_key] = False, _to_ings(section.get("items"))
        elif op == "modify":
            zh = MEAL_ZH[sec]
            # Base: what the day already says this meal was. A custom list is
            # edited in place (「早餐吃了包子」 then 「还加了个蛋」); 常规 or 没吃
            # start from the usual list — 「其实喝了咖啡」 after 「没吃早饭」 is
            # 常规 minus the rest, not a meal of one coffee.
            base = out[custom_key] if (out[custom_key] and not out[skip_key]) else None
            if out[skip_key]:
                notes.append(f"{zh}之前记为没吃，这次按常规基础上改")
            ings, removed, unmatched = modify_meal(
                sec, base, section.get("remove") or [], _to_ings(section.get("add")))
            for w in unmatched:
                notes.append(f"{zh}里没有「{w}」，没法去掉")
            if not removed and not _to_ings(section.get("add")):
                continue                      # nothing resolved: leave the meal as it was
            if not ings:
                notes.append(f"{zh}的东西全去掉了，记为没吃")
                out[skip_key], out[custom_key] = True, []
            else:
                out[skip_key], out[custom_key] = False, ings

    # 晚餐
    dsec = delta.get("dinner")
    dop = _op(dsec, _DINNER_OPS)
    if dop in ("replace", "append"):
        plan_wanted = bool(dsec.get("plan"))
        plan_empty = plan_wanted and not plan_rids
        if plan_empty:
            # 「昨天晚餐按规划」: there is no plan to follow for another day (or
            # today's menu is not out yet). Say so and keep what the day has,
            # instead of quietly replacing dinner with nothing.
            notes.append("没有可按的规划（不是今天，或今天还没发布菜单），晚餐菜谱保持原样")
        rids: list = list(out["rids"]) if (dop == "append" or plan_empty) else []
        if plan_wanted:
            rids.extend(r for r in (plan_rids or []) if r not in rids)
        for name in dsec.get("recipes") or []:
            mname = match_recipe_name_str(name, recipes_by_name)
            rid = None if mname is None else _rid(recipes_by_name[mname])
            if rid is None:
                notes.append(f"菜谱库里没找到「{name}」，没记进晚餐")
                continue
            if mname != name:
                notes.append(f"「{name}」记为菜谱「{mname}」")
            if rid not in rids:
                rids.append(rid)
        addon = _to_ings(dsec.get("addon"))
        solo = _to_ings(dsec.get("solo"))
        simple = _simple_entries(dsec.get("simple"))
        leftover = _leftover_entries(dsec.get("leftover"), recent_recipes, notes)
        out["rids"] = rids
        if dop == "replace":
            gone = [s.get("name") for s in out["simple_ings"] if s.get("deducted")]
            if gone:
                notes.append("之前记的简单菜「" + "、".join(str(g) for g in gone)
                             + "」已经扣过库存，这次换掉不会退回")
            out["addon_ings"], out["solo_ings"] = addon, solo
            out["simple_ings"] = _merge_simple([], simple)
            out["leftovers"] = leftover
        else:
            out["addon_ings"] = list(out["addon_ings"]) + addon
            out["solo_ings"] = list(out["solo_ings"]) + solo
            out["simple_ings"] = _merge_simple(out["simple_ings"], simple)
            out["leftovers"] = list(out["leftovers"]) + leftover

    # 零食
    ssec = delta.get("snack")
    sop = _op(ssec, _SNACK_OPS)
    if sop == "replace":
        out["snack_ings"] = _to_ings(ssec.get("items"))
    elif sop == "append":
        out["snack_ings"] = list(out["snack_ings"]) + _to_ings(ssec.get("items"))

    # 水果
    fsec = delta.get("fruits")
    if _op(fsec, _FRUIT_OPS) == "replace":
        out["fruits"] = [str(n).strip() for n in (fsec.get("names") or []) if str(n).strip()]
        g = fsec.get("g_each")
        if g is not None:
            try:
                out["fruit_g"] = int(max(30, min(200, float(g))))
            except (TypeError, ValueError):
                pass

    # 主食
    tsec = delta.get("staple")
    top = _op(tsec, _STAPLE_OPS)
    if top == "skip":
        out["staple_ings"] = []
    elif top == "replace":
        out["staple_ings"] = _to_ings(tsec.get("items"))

    out["notes"] = notes
    return out


# ── Expansion to engine ingredients ──────────────────────────

def _iter_inventory(inventory) -> list:
    """Accept both `get_all_inventory()`'s {category: [row]} and a flat list."""
    if isinstance(inventory, dict):
        rows = []
        for items in inventory.values():
            rows.extend(items or [])
        return rows
    return list(inventory or [])


def _inventory_by_canonical(inventory) -> dict:
    """{canonical name: row}. Exact spellings are registered first so a row
    spelled as the 规范名 beats one that merely folds onto it (§55)."""
    rows = _iter_inventory(inventory)
    by: dict = {}
    for item in rows:
        by.setdefault((item.get("name") or "").strip(), item)
    for item in rows:
        by.setdefault(canonical(item.get("name")), item)
    return by


def _portion_g(row: Optional[dict]) -> tuple:
    """(grams per 份, estimated?) for an inventory row — None → the unknown-name fallback."""
    if row is None:
        return UNKNOWN_PORTION_G, True
    g = row.get("portion_weight_g")
    try:
        g = float(g) if g is not None else 0.0
    except (TypeError, ValueError):
        g = 0.0
    if g > 0:
        return g, False
    from db.inventory import default_portion_g   # no streamlit in db/
    return float(default_portion_g(row.get("category") or "")), True


def expand_simple(simple_ings: list, inventory) -> list:
    """Simple dishes → per-person engine ingredients, ready for compute_fullday.

    Each entry becomes `{name, amount: portion_weight_g × portions, unit: "g",
    intake_ratio: 1.0}` using the inventory row of the same (canonical) name —
    the one place the app already knows how much 「1 份」 of that thing weighs
    (§34) — followed by its `extras` (the soy sauce on the 拍黄瓜). A name the
    inventory has never seen gets `UNKNOWN_PORTION_G` per 份 and is flagged
    `estimated: True`; a row without a weight gets its category default, also
    flagged. Per person as eaten: no ÷2 (§33b).
    """
    by = _inventory_by_canonical(inventory)
    out = []
    for s in simple_ings or []:
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        try:
            portions = float(s.get("portions") or 0)
        except (TypeError, ValueError):
            portions = 0.0
        if portions > 0:
            row = by.get(name) or by.get(canonical(name))
            g, est = _portion_g(row)
            ing = {"name": name, "amount": g * portions, "unit": "g", "intake_ratio": 1.0}
            if est:
                ing["estimated"] = True
            out.append(ing)
        out.extend(_to_ings(s.get("extras")))
    return out


def expand_leftovers(leftovers: list,
                     recipe_ings_for_two_fn: Callable[[str], list]) -> list:
    """Leftovers → per-person engine ingredients.

    With a `recipe_id`: that recipe's cooked-for-two list (`recipe_ings_for_two`,
    the single gram pipeline, §33b) with every amount × `share`. The pot was
    for two, so share = 0.5 is one person's half — already per person, hence
    no further ÷2. Without a recipe the model's `items` stand in as they are.
    """
    out = []
    for l in leftovers or []:
        try:
            share = float(l.get("share") or 0)
        except (TypeError, ValueError):
            share = 0.0
        rid = l.get("recipe_id")
        ings = (recipe_ings_for_two_fn(rid) or []) if (rid and share > 0) else []
        if ings:
            for ing in ings:
                scaled = dict(ing)
                scaled["amount"] = float(ing.get("amount") or 0) * share
                out.append(scaled)
        else:
            # No recipe, or the recipe was deleted since (its list comes back
            # empty): the model's own gram guesses are better than a silent 0.
            out.extend(_to_ings(l.get("items")))
    return out


def to_compute_kwargs(day: dict, *, inventory,
                      recipe_ings_for_two_fn: Callable[[str], list]) -> dict:
    """The `compute_fullday(**kwargs)` for a day: raw buckets expanded, notes dropped."""
    kw = {k: day.get(k, v) for k, v in empty_day().items()
          if k not in ("simple_ings", "leftovers")}
    kw["simple_ings"] = expand_simple(day.get("simple_ings") or [], inventory)
    kw["leftover_ings"] = expand_leftovers(day.get("leftovers") or [], recipe_ings_for_two_fn)
    return kw


def describe_extras(simple_ings: list, leftovers: list) -> str:
    """One caption line for the two raw buckets: 「简单菜 生菜 1 份 · 剩菜 鸡 ½」."""
    parts = []
    for s in simple_ings or []:
        p = float(s.get("portions") or 0)
        parts.append(f"简单菜 {s.get('name')} {p:g} 份" + ("" if s.get("deducted") else "（未扣库存）"))
    for l in leftovers or []:
        share = float(l.get("share") or 0)
        frac = {0.5: "½", 0.25: "¼", 0.75: "¾", 1.0: "1"}.get(share, f"{share:g}")
        parts.append(f"剩菜 {l.get('dish')} {frac}")
    return " · ".join(parts)


# ── The non-pure tail: one DB read, one stock write ──────────
# Kept below everything else and imported lazily, so the functions above stay
# importable and testable with neither a DB file nor a Streamlit runtime.

def stored_extra_buckets(date: str) -> tuple:
    """(simple_ings, leftovers) already stored for `date`, or ([], []).

    Every whole-row save of a day (今日规划 确认扣减 / 打印, 全日营养 保存,
    单日详情 编辑) must fold these into the total it computes, or a 简单菜
    logged at noon is silently missing from the evening's total while its
    entry survives in the blob — the row would disagree with itself.
    """
    from db.daily_log import get_daily_log
    day = day_from_log(get_daily_log(date))
    return day["simple_ings"], day["leftovers"]


def deduct_simple(simple_ings: list, inventory, *,
                  set_quantity_fn: Optional[Callable] = None) -> tuple:
    """Take the not-yet-deducted simple dishes out of stock. Returns
    (new simple_ings with `deducted` updated, lines for the UI).

    Runs once, at confirm time, on the merged list; a row flagged `deducted`
    is never touched again, so re-saving or recomputing the day cannot deduct
    twice (the same guard 今日规划 keeps in `plan_deducted`, §22). Each
    deduction goes through `set_quantity(..., reason="cook", note="简单菜")`
    so it shows in 本周小结 as cooking, not waste (§57). A 份数 row is reduced
    by `portions`, floored at 0; a 常备 (boolean) row has no count to reduce
    and is marked done; a name the inventory lacks is left `deducted: False`
    and reported, so the user can add the item and confirm again.

    `set_quantity_fn` defaults to `utils.cache.set_quantity` (invalidates the
    inventory cache) and is injectable for tests.
    """
    if set_quantity_fn is None:
        from utils.cache import set_quantity as set_quantity_fn  # streamlit-side wrapper
    by = _inventory_by_canonical(inventory)
    out, lines = [], []
    for s in simple_ings or []:
        s = dict(s)
        if s.get("deducted"):
            out.append(s)
            continue
        name = str(s.get("name") or "").strip()
        portions = float(s.get("portions") or 0)
        row = by.get(name) or by.get(canonical(name))
        if row is None:
            lines.append(f"库存里没有「{name}」，没扣")
        elif row.get("item_type") == "quantity":
            cur = float(row.get("quantity") or 0)
            new = max(0.0, cur - portions)
            set_quantity_fn(row["id"], new, reason="cook", note="简单菜")
            s["deducted"] = True
            lines.append(f"「{row.get('name') or name}」{cur:g} → {new:g} 份")
        else:
            s["deducted"] = True
            lines.append(f"「{row.get('name') or name}」是常备品，不记份数")
        out.append(s)
    return out, lines
