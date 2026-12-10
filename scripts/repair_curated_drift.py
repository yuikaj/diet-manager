"""One-off repair: bring local_nutrition.json back in line with hand-corrected
cache rows, and fix a fat breakdown that exceeds its own total.

Background — corrections were applied to the SQLite cache (tier 1) but never
mirrored into local_nutrition.json (tier 2). Tier 1 shadows tier 2, so today the
app shows the right numbers; the day a cache row is invalidated (--clear-cache,
deleting it in 🗄️ 食材库, a fresh clone) the lookup falls back to the stale value
it was corrected away from.

  淀粉    cache 381 kcal (FDC 169698 Cornstarch)  ·  file still 488 (bad match)
  胡萝卜  cache  41 kcal (FDC 170393 Carrots raw) ·  file has no entry at all
  茄子    satfat+mono+poly = 0.497 g against a 0.2 g total — physically impossible;
          the breakdown came from a different USDA entry than the total did.

Going forward `views/nutrition/library._mirror_to_local()` writes both tiers on every
manual edit, so this class of drift can't reopen. Safe to re-run; idempotent.

    .venv/bin/python scripts/repair_curated_drift.py --dry-run
    .venv/bin/python scripts/repair_curated_drift.py
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from db.init_db import get_connection
from db.nutrition import update_cached_nutrients
from utils.nutrition_lookup import upsert_local_entry, _NUTRIENT_KEYS

# USDA "Eggplant, raw" (FDC 169228): total 0.18 g fat, sat 0.034 / mono 0.016 /
# poly 0.076 — the same entry the row's 25 kcal / 0.2 g fat came from, so the
# parts now add up to less than the whole.
_FAT_FIX = {"茄子": {"satfat": 0.034, "monofat": 0.016, "polyfat": 0.076}}

# Names whose cache row is authoritative and should be copied down into tier 2.
_MIRROR = ["淀粉", "胡萝卜", "茄子"]

_COL = {k: f"{k}_per_100g" for k in _NUTRIENT_KEYS}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    # ── 1. Impossible fat breakdowns ────────────────────────────
    conn = get_connection()
    try:
        for name, vals in _FAT_FIX.items():
            row = conn.execute(
                "SELECT fat_per_100g, satfat_per_100g, monofat_per_100g, polyfat_per_100g "
                "FROM nutrition_cache WHERE ingredient_name=?", (name,)).fetchone()
            if not row:
                print(f"  ⏭  {name}: 缓存里没有这条，跳过")
                continue
            before = sum(row[c] or 0 for c in
                         ("satfat_per_100g", "monofat_per_100g", "polyfat_per_100g"))
            after = sum(vals.values())
            print(f"  {name}: 脂肪细分之和 {before:.3f} → {after:.3f} g"
                  f"（总脂肪 {row['fat_per_100g']} g）")
            if not args.dry_run:
                update_cached_nutrients(name, vals, source="manual")
    finally:
        conn.close()

    # ── 2. Mirror authoritative cache rows into tier 2 ──────────
    conn = get_connection()   # reopened so it sees the writes above
    try:
        for name in _MIRROR:
            row = conn.execute(
                "SELECT * FROM nutrition_cache WHERE ingredient_name=?", (name,)).fetchone()
            if not row:
                print(f"  ⏭  {name}: 缓存里没有这条，跳过")
                continue
            keys = row.keys()
            nutrients = {k: row[col] for k, col in _COL.items() if col in keys}
            print(f"  {name}: 写回 local_nutrition.json  "
                  f"kcal={nutrients.get('kcal')}  ({row['en_name']})")
            if not args.dry_run:
                upsert_local_entry(
                    name, nutrients, en_name=row["en_name"], source="manual_verified",
                    note="与 SQLite 缓存中的人工修正保持一致（repair_curated_drift.py）",
                )
    finally:
        conn.close()

    print("\n[DRY RUN] 未写入" if args.dry_run else "\n✅ 完成")


if __name__ == "__main__":
    main()
