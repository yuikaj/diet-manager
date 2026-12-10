"""「📆 本周小结」at the top of the 历史记录 tab.

Two layers on purpose: `summarize_week()` is a pure function over plain dicts
(no streamlit, no DB) so its rules are unit-testable; `render_week_summary()`
fetches and draws. Every line is shown only when there is data behind it — a
week with no 扔掉 shows no waste line rather than "扔掉了 0 份", and a nutrient
nobody recorded is absent rather than 0 (CLAUDE.md: NULL is not zero).
"""
import json
from collections import Counter
from datetime import date, datetime, timedelta

import streamlit as st

from db.inventory import get_inventory_log
from db.recipes import get_recipe

from .settings import get_kcal_target
from .engine import _dri
from .calc import _bar

# Average-vs-target rows, in display order. 钠 is a ceiling: `_bar` draws it with
# the whole-day warn_at (0.85) and the ↓ marker, same as the 全日营养 tab (§39).
WEEK_AVG_NUTRIENTS = [
    ("kcal",    "热量",   "kcal", False),
    ("protein", "蛋白质", "g",    False),
    ("sodium",  "钠",     "mg",   True),
    ("fiber",   "纤维",   "g",    False),
]

# Streak thresholds. Goals: a day under 80% DRI counts as low (same cutoff the
# heatmap paints 🟡/🔴). Ceilings go the other way: at or over 100% counts as high.
LOW_PCT = 0.80
HIGH_PCT = 1.00
STREAK_MIN_DAYS = 3
STREAK_WINDOW = 7       # most recent records considered, not limited to this week


def _log_date(log: dict) -> date:
    return datetime.strptime(log["date"], "%Y-%m-%d").date()


def _nutrients_of(log: dict) -> dict:
    """Stored nutrients for one record. Keys missing from the snapshot are
    genuinely unknown and stay absent — never filled with 0."""
    raw = log.get("total_nutrients_json")
    data = {}
    if raw:
        try:
            data = json.loads(raw) or {}
        except (TypeError, ValueError):
            data = {}
    out = {k: float(v) for k, v in data.items() if v is not None}
    for k in ("kcal", "protein", "fat", "carbs", "sodium", "fiber"):
        if k not in out and log.get(f"total_{k}") is not None:
            out[k] = float(log[f"total_{k}"])
    return out


def week_start_of(today: date) -> date:
    """Monday of the week containing `today` (ISO weeks, local calendar)."""
    return today - timedelta(days=today.weekday())


def _trailing_streaks(logs_recent: list, nutrients: list, dri: dict) -> list:
    """Nutrients whose most recent records are all low (goals) / high (ceilings).

    `logs_recent` is chronological. The count runs back from the latest record
    and stops at the first record that is fine or has no value for the key, so
    a good day in between resets it. Only streaks of STREAK_MIN_DAYS+ are
    returned.
    """
    out = []
    for key, label, warn_over in nutrients:
        target = float(dri.get(key) or 0)
        if target <= 0:
            continue
        n = 0
        dates = []
        for log in reversed(logs_recent):
            val = _nutrients_of(log).get(key)
            if val is None:
                break
            pct = val / target
            bad = (pct >= HIGH_PCT) if warn_over else (pct < LOW_PCT)
            if not bad:
                break
            n += 1
            dates.append(_log_date(log))
        if n >= STREAK_MIN_DAYS:
            dates.sort()
            consecutive = all((b - a).days == 1 for a, b in zip(dates, dates[1:]))
            out.append({"key": key, "label": label, "n": n,
                        "kind": "high" if warn_over else "low",
                        "consecutive_days": consecutive})
    return out


def summarize_week(logs: list, inv_log: list, today: date,
                   kcal_target: float, dri: dict, nutrients: list = None) -> dict:
    """Pure summary of this week's records (Monday..today) plus recent streaks.

    logs      daily_logs rows (any order) with date / total_* / total_nutrients_json /
              dinner_recipe_ids / dinner_placeholder
    inv_log   inventory_log rows (created_at, item_name, delta, reason)
    nutrients [(key, label, warn_over)] checked for streaks; defaults to the
              four WEEK_AVG_NUTRIENTS keys
    Returns a dict the renderer only reads; a key is absent (or empty) when
    there is no data for it.
    """
    start = week_start_of(today)
    logs = sorted(logs, key=lambda l: l["date"])
    week = [l for l in logs if start <= _log_date(l) <= today]
    out = {
        "week_start": start,
        "today": today,
        "next_reset": start + timedelta(days=7),
        "days_logged": len(week),
        "days_in_week": 7,
    }
    if not week:
        return out

    # ── averages vs target: only over records that have the value ──
    targets = dict(dri)
    targets["kcal"] = float(kcal_target)
    averages = []
    for key, label, unit, warn_over in WEEK_AVG_NUTRIENTS:
        vals = [v for v in (_nutrients_of(l).get(key) for l in week) if v is not None]
        target = float(targets.get(key) or 0)
        if not vals or target <= 0:
            continue
        averages.append({"key": key, "label": label, "unit": unit,
                         "warn_over": warn_over, "n": len(vals),
                         "avg": sum(vals) / len(vals), "target": target})
    out["averages"] = averages

    # ── streaks over the last STREAK_WINDOW records (not limited to the week) ──
    spec = nutrients if nutrients is not None else \
        [(k, lbl, w) for k, lbl, _, w in WEEK_AVG_NUTRIENTS]
    out["streaks"] = _trailing_streaks(logs[-STREAK_WINDOW:], spec, targets)

    # ── cooked vs ate out ──
    # Same two reads _log_meal_sources does on the stored blobs: a non-empty
    # dinner_recipe_ids means we cooked, solo_ings in dinner_placeholder means 外食.
    cooked = ate_out = 0
    recipe_counter: Counter = Counter()
    for l in week:
        rids = json.loads(l.get("dinner_recipe_ids") or "[]")
        if rids:
            cooked += 1
            recipe_counter.update(rids)
        extra = json.loads(l.get("dinner_placeholder") or "{}")
        if extra.get("solo_ings"):
            ate_out += 1
    out["cooked_days"] = cooked
    out["ate_out_days"] = ate_out
    out["distinct_recipes"] = len(recipe_counter)
    # "最常做" only means something once a dish repeats; with every dish at ×1
    # the top three would be an arbitrary pick, so they are left out and the
    # renderer just says how many different dishes there were.
    out["top_recipes"] = [(rid, n) for rid, n in recipe_counter.most_common(3) if n >= 2]

    # ── inventory flow this week ──
    waste: Counter = Counter()
    cook: Counter = Counter()
    start_iso = start.isoformat()
    for row in inv_log:
        if (row.get("created_at") or "")[:10] < start_iso:
            continue
        delta = float(row.get("delta") or 0)
        if delta >= 0:
            continue
        name = row.get("item_name") or "？"
        if row.get("reason") == "waste":
            waste[name] += -delta
        elif row.get("reason") == "cook":
            cook[name] += -delta
    out["waste"] = waste.most_common()          # [(item_name, 份)]
    out["waste_total"] = float(sum(waste.values()))
    out["cook_top"] = cook.most_common(3)
    return out


# ── Rendering ─────────────────────────────────────────────────

def _fmt_portions(x: float) -> str:
    return f"{x:g}"


def render_week_summary(logs: list, nutrients: list) -> None:
    """Draw the 本周小结 box. Read-only: no buttons, nothing written."""
    today = datetime.now().date()
    start = week_start_of(today)
    inv_log = get_inventory_log(start.isoformat())
    s = summarize_week(logs, inv_log, today, get_kcal_target(), _dri(), nutrients)

    with st.container(border=True):
        st.markdown(f"**📆 本周小结**　:gray[{start:%m-%d} 起]")
        if not s["days_logged"]:
            st.caption("本周还没记录，去「🌅 全日营养」说两句就记好了。")
            return

        n = s["days_logged"]
        st.markdown(f"本周记录了 **{n}/{s['days_in_week']}** 天")

        if s.get("averages"):
            st.caption(f"这 {n} 天的平均摄入 vs 目标（每人每天）")
            for a in s["averages"]:
                label = a["label"] if a["n"] == n else f"{a['label']}（{a['n']} 天有数）"
                _bar(label, a["avg"], a["target"], a["unit"], warn_over=a["warn_over"])

        for sk in s.get("streaks") or []:
            span = f"已连续 {sk['n']} 天" if sk["consecutive_days"] else f"最近 {sk['n']} 次记录都"
            if sk["kind"] == "low":
                st.markdown(f"🔻 **{sk['label']}** {span}偏低（<{LOW_PCT:.0%} 目标）")
            else:
                st.markdown(f"🔺 **{sk['label']}** {span}超上限")

        parts = []
        if s.get("cooked_days"):
            parts.append(f"🍳 做饭 {s['cooked_days']} 天")
        if s.get("ate_out_days"):
            parts.append(f"🍽️ 外食 {s['ate_out_days']} 天")
        if parts:
            st.markdown("　·　".join(parts))

        if s.get("top_recipes"):
            names = []
            for rid, times in s["top_recipes"]:
                r = get_recipe(rid)
                if r is not None:
                    names.append(f"{r['name']}×{times}")
            if names:
                joined = "、".join(names)
                st.markdown(f"🥘 最常做：{joined}　:gray[共 {s['distinct_recipes']} 道不同的菜]")
        elif s.get("distinct_recipes"):
            st.markdown(f"🥘 本周做了 {s['distinct_recipes']} 道不同的菜，没有重样")

        if s.get("waste"):
            items = "、".join(f"{name}×{_fmt_portions(p)}" for name, p in s["waste"])
            st.markdown(f"🗑️ 扔掉了 {_fmt_portions(s['waste_total'])} 份：{items}")
        if s.get("cook_top"):
            items = "、".join(f"{name}×{_fmt_portions(p)}" for name, p in s["cook_top"])
            st.markdown(f"🔪 做菜用掉最多：{items}")

        st.caption(f"下周一（{s['next_reset']:%m-%d}）归零")
