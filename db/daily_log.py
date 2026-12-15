"""CRUD for daily_logs.

The old `_BFST_DEFAULTS` / `_LUNCH_DEFAULTS` estimate dicts and the
get/update_default_preset() helpers that read them are gone. Those were the
PRD-era hardcoded breakfast/lunch numbers whose micronutrients were badly wrong
(维A 60µg against a real ~630µg, 镁 80mg against ~275mg) — the main reason those
two nutrients looked permanently deficient. 早午餐 now goes through the nutrition
engine from the real ingredient lists in views/nutrition/engine.py (_BFST_INGS /
_LUNCH_INGS), so it tracks the ingredient database as that improves. Nothing
called these any more; leaving them here was an invitation to wire the wrong
numbers back in. The meal_presets table itself is untouched.
"""
import json
import uuid
from typing import Optional
from db.init_db import get_connection

# ── Daily logs ────────────────────────────────────────────────

def save_daily_log(
    date: str,
    total: dict,
    dinner_rids: list,
    fruit_names: list,
    fruit_g: int,
    *,
    bfst_skip: bool = False,
    bfst_custom_ings: list = None,
    lunch_skip: bool = False,
    lunch_custom_ings: list = None,
    staple_ings: list = None,
    addon_ings: list = None,
    solo_ings: list = None,
    snack_ings: list = None,
    ingredients_snapshot: list = None,
    simple_ings: list = None,
    leftovers: list = None,
) -> None:
    """Upsert today's nutrition log.

    addon_ings (两人共用的临时加菜, halved), solo_ings (外食/只有我吃的, not
    halved) and snack_ings (零食/加餐, not halved, independent of dinner) ride
    along in the dinner_placeholder blob next to the fruit list. Records
    written before snack_ings existed simply lack the key: readers must .get().
    They used to reach the log only as bare names inside ingredients_snapshot,
    with their grams dropped — so 单日详情 could not rebuild them, and re-saving
    a day through the editor recomputed it without them and silently subtracted
    their calories.

    simple_ings / leftovers (「随时记一笔」, utils.day_merge) are stored RAW —
    `{name, portions, extras, deducted}` and `{dish, share, recipe_id, items}`
    — not as expanded ingredients, so a day can be re-expanded against the
    current inventory weights and so `deducted` survives. They follow a
    different None rule from every other argument: **None keeps whatever the
    row already holds, only [] clears.** The other three save paths (今日规划
    确认/打印, 全日营养 保存, 单日详情 编辑) upsert the whole row from widgets
    that never held these two buckets; with the usual "None → []" a 简单菜
    logged at noon would be erased by the evening's save.
    """
    conn = get_connection()
    try:
        bfst_mode  = "skip" if bfst_skip else ("custom" if bfst_custom_ings else "default")
        lunch_mode = "skip" if lunch_skip else ("custom" if lunch_custom_ings else "default")
        breakfast_json = json.dumps({"mode": bfst_mode,  "custom": bfst_custom_ings  or []}, ensure_ascii=False)
        lunch_json     = json.dumps({"mode": lunch_mode, "custom": lunch_custom_ings or []}, ensure_ascii=False)
        existing = conn.execute(
            "SELECT id, dinner_placeholder FROM daily_logs WHERE date=?", (date,)
        ).fetchone()

        if simple_ings is None or leftovers is None:
            try:
                prev = json.loads((existing["dinner_placeholder"] if existing else None) or "{}")
            except ValueError:
                prev = {}
            if simple_ings is None:
                simple_ings = prev.get("simple_ings") or []
            if leftovers is None:
                leftovers = prev.get("leftovers") or []

        extra_json     = json.dumps({
            "fruits": fruit_names,
            "fruit_g_each": fruit_g,
            "addon_ings": addon_ings or [],
            "solo_ings": solo_ings or [],
            "snack_ings": snack_ings or [],
            "simple_ings": simple_ings,
            "leftovers": leftovers,
        }, ensure_ascii=False)

        fields = dict(
            breakfast=breakfast_json,
            lunch=lunch_json,
            dinner_recipe_ids=json.dumps(dinner_rids, ensure_ascii=False),
            dinner_placeholder=extra_json,
            dinner_staple=json.dumps(staple_ings or [], ensure_ascii=False),
            ingredients_snapshot=json.dumps(ingredients_snapshot or [], ensure_ascii=False),
            total_nutrients_json=json.dumps(total, ensure_ascii=False),
            total_kcal=float(total.get("kcal", 0)),
            total_protein=float(total.get("protein", 0)),
            total_fat=float(total.get("fat", 0)),
            total_carbs=float(total.get("carbs", 0)),
            total_sodium=float(total.get("sodium", 0)),
            total_fiber=float(total.get("fiber", 0)),
        )

        if existing:
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(
                f"UPDATE daily_logs SET {sets} WHERE date=?",
                list(fields.values()) + [date],
            )
        else:
            fields["id"]   = str(uuid.uuid4())
            fields["date"] = date
            cols = ", ".join(fields.keys())
            vals = ", ".join("?" for _ in fields)
            conn.execute(
                f"INSERT INTO daily_logs ({cols}) VALUES ({vals})",
                list(fields.values()),
            )
        conn.commit()
    finally:
        conn.close()


def get_daily_log(date: str) -> Optional[dict]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM daily_logs WHERE date=?", (date,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_recent_logs(n: int = 14) -> list:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT date, total_kcal, total_protein, total_fat, total_carbs, total_sodium, total_fiber "
            "FROM daily_logs ORDER BY date DESC LIMIT ?",
            (n,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_recent_logs_full(n: int = 14) -> list:
    """Recent logs with everything needed to rebuild a day's meals.

    The meal columns (breakfast / lunch / dinner_recipe_ids / dinner_staple /
    dinner_placeholder) used to be left out. That was invisible while the caller
    only drew charts, but the 单日详情 view reconstructs meals from them — and a
    missing `breakfast` column reads as "mode: default", so a day where breakfast
    was skipped would be shown, and attributed, as if it had been eaten.
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT date, total_kcal, total_protein, total_fat, total_carbs, "
            "total_sodium, total_fiber, total_nutrients_json, ingredients_snapshot, "
            "breakfast, lunch, dinner_recipe_ids, dinner_staple, dinner_placeholder "
            "FROM daily_logs ORDER BY date DESC LIMIT ?",
            (n,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
