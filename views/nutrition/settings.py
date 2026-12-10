"""User-tunable nutrition settings kept in `user_settings` (SQLite), plus the
reference constants they build on: the DRI table, macro energy split, calorie
target, daily supplements and the fruit list. No streamlit in this module."""
import json
import logging

from db.init_db import get_connection

_log = logging.getLogger(__name__)

# ── Daily Reference Intake — per person / day ─────────────────
# FDA Daily Values, which are all defined against a 2000 kcal reference diet.
_DRI_REFERENCE_KCAL = 2000.0

# Share of daily energy per macro, editable on the ⚙️ 设置 page. Defaults sit
# inside the AMDR bands (protein 10–35%, fat 20–35%, carbs 45–65%) and are
# weighted toward protein: at a calorie deficit, higher protein preserves lean
# mass. kcal/g: protein 4, fat 9, carbs 4.
_MACRO_DEFAULTS = {"protein": 25.0, "fat": 30.0, "carbs": 45.0}
_MACRO_KCAL_PER_G = {"protein": 4.0, "fat": 9.0, "carbs": 4.0}
_MACRO_KEYS = ("protein", "fat", "carbs")
# AHA guidance: saturated fat under 10% of daily energy (7% for heart health).
_SATFAT_ENERGY_LIMIT = 0.10


def get_macro_split() -> dict:
    """Macro energy shares (%) from user_settings, falling back to defaults."""
    conn = get_connection()
    try:
        rows = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM user_settings WHERE key LIKE 'macro_pct_%'"
        ).fetchall()}
    finally:
        conn.close()
    try:
        split = {k: float(rows.get(f"macro_pct_{k}", _MACRO_DEFAULTS[k])) for k in _MACRO_KEYS}
    except (ValueError, TypeError):
        # Only a non-numeric stored value deserves the default; a DB error now
        # propagates (every other page would be failing too). Logged so a
        # corrupt row gets found instead of being silently re-defaulted forever.
        _log.warning("user_settings.macro_pct_* 不是数字，回退默认值: %r", rows)
        return dict(_MACRO_DEFAULTS)
    return split if abs(sum(split.values()) - 100.0) < 0.5 else dict(_MACRO_DEFAULTS)


def save_macro_split(protein_pct: float, fat_pct: float, carbs_pct: float) -> None:
    conn = get_connection()
    try:
        for k, v in (("protein", protein_pct), ("fat", fat_pct), ("carbs", carbs_pct)):
            conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                         (f"macro_pct_{k}", str(float(v))))
        conn.commit()
    finally:
        conn.close()

_DRI = {
    "kcal":       2000.0,   # kcal — generic default; per-user value comes from
                            # user_settings.target_kcal_per_day via _dri()
    "protein":      50.0,   # g   (overridden by user weight × multiplier)
    "fat":          65.0,   # g   = 29% of 2000 kcal — scaled with the target
    "carbs":       300.0,   # g   = 60% of 2000 kcal — scaled with the target
    "sodium":     2300.0,   # mg  (upper limit — not a target)
    "fiber":        25.0,   # g   (adult female recommendation, not energy-scaled)
    "vitc":         90.0,   # mg
    "iron":         10.0,   # mg
    "calcium":    1000.0,   # mg
    "potassium":  4700.0,   # mg
    "vitd":         15.0,   # µg
    "vita":        800.0,   # µg RAE
    "magnesium":   350.0,   # mg
    "zinc":         10.0,   # mg
}

_SODIUM_WARN_PER_PERSON  = 1500.0   # mg — yellow warning (dinner alone)
_SODIUM_LIMIT_PER_PERSON = 2300.0   # mg — red alert


# ── Helpers ───────────────────────────────────────────────────

_SUPPLEMENTS_KEY = "daily_supplements"


def get_supplements() -> dict:
    """Nutrients taken as a daily supplement, added to every day's total.

    Some nutrients are impractical to hit from food alone (vitamin D especially),
    so without this the DRI bars stay permanently red and stop being informative.
    Stored as {nutrient_key: amount_per_day} in the same units as the DRI table.
    """
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           (_SUPPLEMENTS_KEY,)).fetchone()
    finally:
        conn.close()
    try:
        return json.loads(row["value"]) if row and row["value"] else {}
    except (ValueError, TypeError):
        # Corrupt JSON in the row → computed as 'no supplements', but logged;
        # DB errors propagate (see get_macro_split).
        _log.warning("user_settings.%s 不是合法 JSON，按无补剂计算", _SUPPLEMENTS_KEY)
        return {}


def save_supplements(data: dict) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                     (_SUPPLEMENTS_KEY, json.dumps(data, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()


def get_kcal_target() -> float:
    """Per-person daily calorie target from user_settings.

    `target_kcal_per_day` has existed in the seed data since the beginning but
    nothing ever read it — every DRI bar was scored against the hardcoded 2000,
    so the "% 达标" figure ignored the user's actual target entirely.
    """
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           ("target_kcal_per_day",)).fetchone()
    finally:
        conn.close()
    try:
        return float(row["value"]) if row and row["value"] else _DRI["kcal"]
    except (ValueError, TypeError):
        # Non-numeric target → reference 2000 kcal, logged; DB errors propagate.
        _log.warning("user_settings.target_kcal_per_day 不是数字 (%r)，回退 %s",
                     row["value"], _DRI["kcal"])
        return _DRI["kcal"]


# ── Fruit list (全日营养 picker) ────────────────────────────

_FRUITS_BASE = [
    "苹果", "香蕉", "橙子", "草莓", "葡萄", "蓝莓", "猕猴桃", "西瓜",
    "芒果", "菠萝", "桃子", "樱桃", "梨", "火龙果", "哈密瓜",
    "荔枝", "柚子", "黑莓", "香瓜",
]
_CUSTOM_FRUITS_KEY = "custom_fruits"


def _load_custom_fruits() -> list:
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM user_settings WHERE key=?",
                           (_CUSTOM_FRUITS_KEY,)).fetchone()
    finally:
        conn.close()
    if not row:
        return []
    try:
        return json.loads(row["value"])
    except (json.JSONDecodeError, TypeError):
        return []


def get_fruits_list() -> list:
    """Built-in fruits plus any the user typed in, so additions survive restarts.
    `accept_new_options` alone would only keep a new fruit for that one session."""
    return _FRUITS_BASE + [f for f in _load_custom_fruits() if f not in _FRUITS_BASE]


def remember_new_fruits(selected: list) -> None:
    """Persist fruits typed straight into the multiselect."""
    known = set(get_fruits_list())
    new = [f for f in (selected or []) if f and f not in known]
    if not new:
        return
    custom = _load_custom_fruits() + new
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                     (_CUSTOM_FRUITS_KEY, json.dumps(custom, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
