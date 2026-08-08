"""
4-tier nutrition lookup:
  1. SQLite cache (nutrition_cache table)
  2. local_nutrition.json (hand-curated fallback)
  3. USDA FoodData Central API
  4. None (unknown — caller decides how to handle)
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import requests

from config import DATA_DIR, USDA_API_KEY
from db.nutrition import get_cached, save_to_cache

_TRANSLATIONS_PATH = DATA_DIR / "ingredient_translations.json"
_LOCAL_PATH = DATA_DIR / "local_nutrition.json"

_translations: Optional[dict] = None
_local_db: Optional[dict] = None

USDA_SEARCH_URL = "https://api.nal.usda.gov/fdc/v1/foods/search"

# USDA nutrient IDs we care about.
# SR Legacy foods use 1008 for energy; Foundation Foods use 2047/2048.
# Priority for kcal: 1008 > 2047 > 2048
_KCAL_IDS = (1008, 2047, 2048)
_NUTRIENT_ID_MAP = {
    1003: "protein",
    1004: "fat",
    1005: "carbs",
    1093: "sodium",
    1079: "fiber",
    1162: "vitc",
    1089: "iron",
    1087: "calcium",
    1092: "potassium",
    1110: "vitd",
    1106: "vita",
    1090: "magnesium",
    1095: "zinc",
    # Fat breakdown. USDA reports these only for some foods; absent → stays None,
    # which the UI renders as "—" instead of a misleading 0.
    1258: "satfat",     # saturated
    1292: "monofat",    # monounsaturated
    1293: "polyfat",    # polyunsaturated
}

# Single source of truth for "which nutrients exist", used by every tier so a
# new nutrient can't be added to one path and forgotten in another.
_NUTRIENT_KEYS = ("kcal",) + tuple(_NUTRIENT_ID_MAP.values())

# Unit → grams conversion (approx)
UNIT_TO_G: dict = {
    "g": 1.0,
    "克": 1.0,
    "ml": 1.0,
    "毫升": 1.0,
    "kg": 1000.0,
    "千克": 1000.0,
    "汤匙": 15.0,
    "大匙": 15.0,
    "茶匙": 5.0,
    "小匙": 5.0,
    "勺": 10.0,
    "杯": 240.0,
    "片": 20.0,        # rough estimate per slice
    "个": 100.0,       # generic piece ≈ 100g
    "颗": 5.0,
    "根": 80.0,
    "条": 100.0,
    "块": 50.0,
    "把": 100.0,
    "斤": 500.0,
    "两": 50.0,
    "适量": None,      # unquantifiable
    "少许": None,
}


@dataclass
class NutritionPer100g:
    kcal: Optional[float] = None
    protein: Optional[float] = None
    fat: Optional[float] = None
    carbs: Optional[float] = None
    sodium: Optional[float] = None
    fiber: Optional[float] = None
    vitc: Optional[float] = None
    iron: Optional[float] = None
    calcium: Optional[float] = None
    potassium: Optional[float] = None
    vitd: Optional[float] = None
    vita: Optional[float] = None
    magnesium: Optional[float] = None
    zinc: Optional[float] = None
    satfat: Optional[float] = None
    monofat: Optional[float] = None
    polyfat: Optional[float] = None
    source: str = "unknown"
    food_name: str = ""
    usda_url: str = ""


@dataclass
class MealNutrition:
    kcal: float = 0.0
    protein: float = 0.0
    fat: float = 0.0
    carbs: float = 0.0
    sodium: float = 0.0
    fiber: float = 0.0
    vitc: float = 0.0
    iron: float = 0.0
    calcium: float = 0.0
    potassium: float = 0.0
    vitd: float = 0.0
    vita: float = 0.0
    magnesium: float = 0.0
    zinc: float = 0.0
    satfat: float = 0.0
    monofat: float = 0.0
    polyfat: float = 0.0
    # Grams of total fat contributed by ingredients that actually carry a
    # breakdown. Without it, "饱和 3g" next to "总脂肪 40g" reads as a real ratio
    # when it may just mean most ingredients have no saturated-fat data.
    fat_detailed: float = 0.0
    found: int = 0
    missing: list = field(default_factory=list)


def _load_translations() -> dict:
    global _translations
    if _translations is None:
        try:
            with open(_TRANSLATIONS_PATH, encoding="utf-8") as f:
                raw = json.load(f)
            _translations = {k: v for k, v in raw.items() if not k.startswith("_")}
        except FileNotFoundError:
            _translations = {}
    return _translations


def _load_local() -> dict:
    global _local_db
    if _local_db is None:
        try:
            with open(_LOCAL_PATH, encoding="utf-8") as f:
                raw = json.load(f)
            _local_db = {k: v for k, v in raw.items() if not k.startswith("_")}
        except FileNotFoundError:
            _local_db = {}
    return _local_db


def upsert_local_entry(name: str, nutrients: dict, *, en_name: Optional[str] = None,
                       source: str = "manual_verified", note: str = "") -> None:
    """Write a curated entry into local_nutrition.json (tier 2), merging fields.

    Why a hand correction has to land in BOTH tiers: the SQLite cache is tier 1
    and shadows this file, so editing only the cache looks right until something
    invalidates that row — then the lookup falls through to the stale tier-2
    value. 淀粉 drifted exactly that way (cache 381 kcal, file still the old
    488 from a bad USDA match), and would have silently reverted the day the
    cache was cleared.

    Only keys present in `nutrients` are touched; existing fields are kept, so
    this never blanks data it wasn't given.
    """
    try:
        with open(_LOCAL_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = {"_comment": "Local nutrition fallback. All values per 100g."}

    entry = raw.get(name)
    if not isinstance(entry, dict):
        entry = {"en_name": "", "per_100g": {}, "source": source, "note": ""}
    per = dict(entry.get("per_100g") or {})
    for k in _NUTRIENT_KEYS:
        if k in nutrients:
            v = nutrients[k]
            per[k] = float(v) if v is not None else None
    entry["per_100g"] = per
    if en_name:
        entry["en_name"] = en_name
    entry["source"] = source
    if note:
        entry["note"] = note
    raw[name] = entry

    ordered = {}
    if "_comment" in raw:
        ordered["_comment"] = raw["_comment"]
    for k in sorted(raw):
        if not k.startswith("_"):
            ordered[k] = raw[k]
    with open(_LOCAL_PATH, "w", encoding="utf-8") as f:
        json.dump(ordered, f, ensure_ascii=False, indent=2)

    global _local_db
    _local_db = None   # force a reload on next lookup


def _row_to_nutrition(row: dict) -> NutritionPer100g:
    fdc_id = row.get("usda_food_id", "")
    usda_url = (
        f"https://fdc.nal.usda.gov/food-details/{fdc_id}/nutrients"
        if fdc_id and str(fdc_id).isdigit()
        else ""
    )
    return NutritionPer100g(
        kcal=row.get("kcal_per_100g"),
        protein=row.get("protein_per_100g"),
        fat=row.get("fat_per_100g"),
        carbs=row.get("carbs_per_100g"),
        sodium=row.get("sodium_per_100g"),
        fiber=row.get("fiber_per_100g"),
        vitc=row.get("vitc_per_100g"),
        iron=row.get("iron_per_100g"),
        calcium=row.get("calcium_per_100g"),
        potassium=row.get("potassium_per_100g"),
        vitd=row.get("vitd_per_100g"),
        vita=row.get("vita_per_100g"),
        magnesium=row.get("magnesium_per_100g"),
        zinc=row.get("zinc_per_100g"),
        satfat=row.get("satfat_per_100g"),
        monofat=row.get("monofat_per_100g"),
        polyfat=row.get("polyfat_per_100g"),
        source=row.get("source", "cache"),
        food_name=row.get("en_name") or row.get("ingredient_name", ""),
        usda_url=usda_url,
    )


def _fetch_usda(en_query: str) -> Optional[tuple[str, str, dict]]:
    """Query USDA API. Returns (food_id, description, nutrients_dict) or None."""
    if not USDA_API_KEY:
        return None
    try:
        resp = requests.get(
            USDA_SEARCH_URL,
            params={
                "query": en_query,
                "api_key": USDA_API_KEY,
                "pageSize": 5,
                "dataType": "Foundation,SR Legacy",
            },
            timeout=8,
        )
        resp.raise_for_status()
        # ValueError too: an error page or a truncated body makes .json() raise,
        # which would otherwise escape and take down whichever page is computing.
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None

    foods = data.get("foods", [])
    if not foods:
        return None

    food = foods[0]
    food_id = str(food.get("fdcId", "usda_unknown"))
    description = food.get("description", en_query)

    # Collect nutrients: handle SR Legacy (1008) vs Foundation (2047/2048) energy IDs
    kcal_candidates: dict = {}
    nutrients: dict = {}
    for nutrient in food.get("foodNutrients", []):
        nid = nutrient.get("nutrientId")
        val = nutrient.get("value")
        if val is None:
            continue
        if nid in _KCAL_IDS:
            kcal_candidates[nid] = float(val)
        elif nid in _NUTRIENT_ID_MAP:
            nutrients[_NUTRIENT_ID_MAP[nid]] = float(val)

    # Pick kcal with priority: 1008 > 2047 > 2048
    for kid in _KCAL_IDS:
        if kid in kcal_candidates:
            nutrients["kcal"] = kcal_candidates[kid]
            break

    return food_id, description, nutrients


def lookup_ingredient(
    name: str, force_refresh: bool = False
) -> Optional[NutritionPer100g]:
    """
    Return NutritionPer100g for `name` using 4-tier lookup.
    Returns None if all tiers fail.
    """
    # Tier 1: SQLite cache
    if not force_refresh:
        row = get_cached(name)
        if row:
            return _row_to_nutrition(row)

    # Tier 2: local_nutrition.json — deliberately NOT skipped by force_refresh.
    # This file is the hand-curated correction layer that sits above USDA
    # precisely because USDA's top hit is sometimes the wrong food (番茄 matches
    # "Tomato powder" at 302 kcal against the real 18; 胡萝卜 matched "Carrot,
    # dehydrated" at 341 against 41). Letting force_refresh fall through to USDA
    # would overwrite those corrections with the very values they were written to
    # fix. force_refresh only bypasses the SQLite cache; to change a curated
    # entry, edit local_nutrition.json or use 「🗄️ 食材库」's edit table.
    local = _load_local()
    if name in local and (local[name].get("per_100g") or {}).get("kcal") is not None:
        # The kcal guard mirrors tier 3's. seed_nutrition_ai.py used to write an
        # entry even when the model answered null for every field, and a hollow
        # entry here is worse than no entry: it shadows USDA permanently *and*
        # gets copied into the tier-1 cache, so the ingredient reads as "found"
        # while contributing exactly zero to every meal it appears in. Skipping
        # it lets tier 3 try, and leaves it visible in the missing-data warnings.
        entry = local[name]
        p = entry["per_100g"]
        # Every nutrient the JSON can carry, listed once. Spelling them out field
        # by field is what let vitd/vita/magnesium/zinc silently go missing here
        # for months: they were absent from both the object and the cache write,
        # so a tier-2 hit wrote a lossy row into tier 1 — which then shadows this
        # branch forever, making the loss permanent rather than a re-read away.
        nutrients = {k: p.get(k) for k in _NUTRIENT_KEYS}
        n = NutritionPer100g(
            **nutrients,
            source=entry.get("source") or "local",
            food_name=entry.get("en_name", name),
        )
        save_to_cache(
            ingredient_name=name,
            en_name=entry.get("en_name"),
            usda_food_id=f"local_{name}",
            nutrients=nutrients,
            source=entry.get("source") or "local",
        )
        return n

    # Tier 3: USDA API
    translations = _load_translations()
    en_query = translations.get(name, name)  # fallback: use Chinese name directly
    result = _fetch_usda(en_query)
    if result:
        food_id, description, nutrients = result
        # A search hit whose top result carries no energy figure is not a usable
        # match — caching it would write an all-zero row that tier 1 then serves
        # forever, so the ingredient counts as "found" (no missing-data warning)
        # while contributing exactly nothing to every meal it appears in. Fall
        # through to tier 4 instead, leaving it visibly unresolved and retryable.
        if nutrients.get("kcal") is None:
            return None
        n = NutritionPer100g(
            **{k: nutrients.get(k) for k in _NUTRIENT_KEYS},
            source="usda",
            food_name=description,
            usda_url=f"https://fdc.nal.usda.gov/food-details/{food_id}/nutrients",
        )
        save_to_cache(
            ingredient_name=name,
            en_name=description,
            usda_food_id=food_id,
            nutrients=nutrients,
            source="usda",
        )
        return n

    # Tier 4: not found
    return None


def to_grams(amount: Optional[float], unit: str) -> Optional[float]:
    """Convert amount+unit to grams. Returns None for unquantifiable units."""
    if amount is None:
        return None
    factor = UNIT_TO_G.get(unit)
    if factor is None:
        return None
    return amount * factor


def calc_nutrition(ingredients: list[dict]) -> MealNutrition:
    """
    Calculate total nutrition for a list of ingredient dicts.
    Each dict must have keys: name (str), amount (float|None), unit (str).
    Returns MealNutrition with per-meal totals.
    """
    result = MealNutrition()

    for ing in ingredients:
        name = ing.get("name", "").strip()
        if not name:
            continue

        grams = to_grams(ing.get("amount"), ing.get("unit", "g"))
        if grams is None or grams <= 0:
            result.missing.append(name)
            continue

        n = lookup_ingredient(name)
        if n is None:
            result.missing.append(name)
            continue

        intake_ratio = float(ing.get("intake_ratio", 1.0))
        scale = grams / 100.0 * intake_ratio
        result.kcal      += (n.kcal      or 0) * scale
        result.protein   += (n.protein   or 0) * scale
        result.fat       += (n.fat       or 0) * scale
        result.carbs     += (n.carbs     or 0) * scale
        result.sodium    += (n.sodium    or 0) * scale
        result.fiber     += (n.fiber     or 0) * scale
        result.vitc      += (n.vitc      or 0) * scale
        result.iron      += (n.iron      or 0) * scale
        result.calcium   += (n.calcium   or 0) * scale
        result.potassium += (n.potassium or 0) * scale
        result.vitd      += (n.vitd      or 0) * scale
        result.vita      += (n.vita      or 0) * scale
        result.magnesium += (n.magnesium or 0) * scale
        result.zinc      += (n.zinc      or 0) * scale
        # Only accumulate the breakdown when the ingredient actually has it, and
        # track how much fat that covers, so the UI can say how complete it is.
        if n.satfat is not None or n.monofat is not None or n.polyfat is not None:
            result.satfat   += (n.satfat   or 0) * scale
            result.monofat  += (n.monofat  or 0) * scale
            result.polyfat  += (n.polyfat  or 0) * scale
            result.fat_detailed += (n.fat or 0) * scale
        result.found += 1

    return result


def calc_nutrition_with_breakdown(ingredients: list) -> tuple:
    """
    Like calc_nutrition but also returns per-ingredient breakdown rows for display.
    Returns (MealNutrition, list[dict]).
    Each dict: 食材, 用量, 热量, 蛋白质, 脂肪, 碳水, 钠, source
    """
    total = MealNutrition()
    rows  = []

    for ing in ingredients:
        name = (ing.get("name") or "").strip()
        if not name:
            continue
        raw_amt = ing.get("amount")
        unit    = ing.get("unit", "g")
        grams   = to_grams(raw_amt, unit)
        ir      = float(ing.get("intake_ratio", 1.0))

        if grams is None or grams <= 0:
            total.missing.append(name)
            rows.append({"食材": name, "用量": f"{raw_amt} {unit}", "热量": "—",
                         "蛋白质": "—", "脂肪": "—", "碳水": "—", "钠": "—",
                         "来源": "⚠️ 无法换算", "USDA": ""})
            continue

        n = lookup_ingredient(name)
        if n is None:
            total.missing.append(name)
            rows.append({"食材": name, "用量": f"{grams:.0f}g", "热量": "—",
                         "蛋白质": "—", "脂肪": "—", "碳水": "—", "钠": "—",
                         "来源": "❌ 未找到", "USDA": ""})
            continue

        scale = grams / 100.0 * ir
        total.kcal      += (n.kcal      or 0) * scale
        total.protein   += (n.protein   or 0) * scale
        total.fat       += (n.fat       or 0) * scale
        total.carbs     += (n.carbs     or 0) * scale
        total.sodium    += (n.sodium    or 0) * scale
        total.fiber     += (n.fiber     or 0) * scale
        total.vitc      += (n.vitc      or 0) * scale
        total.iron      += (n.iron      or 0) * scale
        total.calcium   += (n.calcium   or 0) * scale
        total.potassium += (n.potassium or 0) * scale
        total.vitd      += (n.vitd      or 0) * scale
        total.vita      += (n.vita      or 0) * scale
        total.magnesium += (n.magnesium or 0) * scale
        total.zinc      += (n.zinc      or 0) * scale
        # Only accumulate the breakdown when the ingredient actually has it, and
        # track how much fat that covers, so the UI can say how complete it is.
        if n.satfat is not None or n.monofat is not None or n.polyfat is not None:
            total.satfat   += (n.satfat   or 0) * scale
            total.monofat  += (n.monofat  or 0) * scale
            total.polyfat  += (n.polyfat  or 0) * scale
            total.fat_detailed += (n.fat or 0) * scale
        total.found += 1

        ir_label = f" ×{ir:.0%}" if ir < 1.0 else ""
        rows.append({
            "食材":  name,
            "用量":  f"{grams:.0f}g{ir_label}",
            "热量":  f"{(n.kcal or 0)*scale:.0f} kcal",
            "蛋白质": f"{(n.protein or 0)*scale:.1f}g",
            "脂肪":  f"{(n.fat or 0)*scale:.1f}g",
            "碳水":  f"{(n.carbs or 0)*scale:.1f}g",
            "钠":    f"{(n.sodium or 0)*scale:.0f}mg",
            "来源":  n.source,
            "USDA": n.usda_url,
        })

    return total, rows
