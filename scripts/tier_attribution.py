"""Report which tier of the 4-tier nutrition lookup actually resolved each
ingredient, and how much work the offline curated layer takes off the USDA API.

Why not just `GROUP BY source` — the obvious query is wrong
-----------------------------------------------------------
`nutrition_cache.source` records *where a number ultimately came from*, not
*which tier produced it*. Tier 2 passes the curated file's own `source` straight
through (`nutrition_lookup.py`: `source=entry.get("source") or "local"`), so a
row curated from USDA data by hand is stored as `source='usda'` despite the API
never being called for it. Reporting that column as a tier breakdown credits the
offline layer's work to the network layer.

The reliable signal is `usda_food_id`, which each tier stamps differently on the
way in:

    local_<name>   tier 2 wrote it  (local_nutrition.json)
    <digits>       tier 3 wrote it  (USDA fdcId)
    other prefixes seeded directly by scripts/UI, never through lookup_ingredient

Those two columns disagree on purpose, and the disagreement is measurable — the
report prints it.

What this measures, and what it does NOT
----------------------------------------
This is *first-resolution attribution*: which tier resolved an ingredient the
first time anyone asked for it. It is NOT a runtime hit rate. Tiers 2 and 3 both
call `save_to_cache()` on success, so once the cache is warm every subsequent
lookup is a tier-1 hit by construction. Instrumenting the live path and replaying
the ingredient list would therefore report ~100% tier 1 — a measurement of how
warm the cache is, not of how the layering performs. The useful question is the
cold one: when a new ingredient shows up, who resolves it?

Read-only. Safe to re-run.

    .venv/bin/python scripts/tier_attribution.py
    .venv/bin/python scripts/tier_attribution.py --json
"""
import argparse
import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent.parent / "data" / "diet.db"

# Attribution is driven entirely by how each tier stamps usda_food_id on write.
TIER_CASE = """
    CASE
        WHEN c.usda_food_id IS NULL          THEN 'unresolved'
        WHEN c.usda_food_id LIKE 'local\\_%' ESCAPE '\\' THEN 'tier2_local_json'
        WHEN c.usda_food_id GLOB '[0-9]*'    THEN 'tier3_usda_api'
        ELSE 'seeded_direct'
    END
"""

LABELS = {
    "tier2_local_json": "tier 2  local_nutrition.json（离线策展）",
    "tier3_usda_api":   "tier 3  USDA FoodData Central API（网络）",
    "seeded_direct":    "seeded  脚本/UI 直写，未经 lookup 路径",
    "unresolved":       "未解析  不在缓存里（没查过，或四层都没命中）",
}
ORDER = ["tier2_local_json", "tier3_usda_api", "seeded_direct", "unresolved"]


def _connect() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise SystemExit(f"找不到数据库：{DB_PATH}")
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _attribution(conn: sqlite3.Connection) -> dict:
    """Tier breakdown over the ingredients actually used by recipes.

    The denominator is distinct ingredient *names*, not ingredient rows: the
    2317 rows are recipe line items and the same食材 appears in many recipes,
    so counting rows would weight common staples many times over and answer a
    different question than "how many distinct foods can the system resolve".
    """
    rows = conn.execute(f"""
        WITH used AS (
            SELECT DISTINCT TRIM(name) AS nm FROM ingredients
            WHERE TRIM(COALESCE(name, '')) <> ''
        )
        SELECT {TIER_CASE} AS tier, COUNT(*) AS n
        FROM used LEFT JOIN nutrition_cache c ON c.ingredient_name = used.nm
        GROUP BY tier
    """).fetchall()
    return {r["tier"]: r["n"] for r in rows}


def _source_mismatch(conn: sqlite3.Connection) -> dict:
    """Rows stored as source='usda' that tier 2 actually resolved offline.

    This is the concrete size of the trap described in the module docstring.
    """
    row = conn.execute("""
        SELECT
            SUM(source = 'usda') AS labelled_usda,
            SUM(source = 'usda' AND usda_food_id LIKE 'local\\_%' ESCAPE '\\')
                AS labelled_usda_but_tier2,
            SUM(usda_food_id GLOB '[0-9]*') AS real_api_rows
        FROM nutrition_cache
    """).fetchone()
    return {
        "labelled_source_usda": row["labelled_usda"] or 0,
        "actually_resolved_by_tier2": row["labelled_usda_but_tier2"] or 0,
        "rows_with_real_fdc_id": row["real_api_rows"] or 0,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()

    conn = _connect()
    try:
        attribution = _attribution(conn)
        mismatch = _source_mismatch(conn)
        cache_rows = conn.execute("SELECT COUNT(*) FROM nutrition_cache").fetchone()[0]
    finally:
        conn.close()

    total = sum(attribution.values())
    resolved = total - attribution.get("unresolved", 0)
    # Coverage counts anything the system can answer for, however it got there;
    # the tier split below is what says who did the work.
    coverage_pct = round(100.0 * resolved / total, 1) if total else 0.0
    # Share of *lookup-resolved* ingredients that needed the network. Seeded and
    # unresolved rows are excluded: neither went through the tiered path, so
    # leaving them in the denominator would understate the API's real share.
    via_lookup = attribution.get("tier2_local_json", 0) + attribution.get("tier3_usda_api", 0)
    api_share = (round(100.0 * attribution.get("tier3_usda_api", 0) / via_lookup, 1)
                 if via_lookup else 0.0)

    if args.json:
        print(json.dumps({
            "distinct_ingredients_used": total,
            "resolved": resolved,
            "coverage_pct": coverage_pct,
            "attribution": attribution,
            "api_share_of_lookup_resolved_pct": api_share,
            "cache_rows_total": cache_rows,
            "source_column_mismatch": mismatch,
            "caveat": "first-resolution attribution, not a runtime hit rate",
        }, ensure_ascii=False, indent=2))
        return

    print(f"\n配方实际用到的不重复食材：{total}")
    print(f"可解析：{resolved}／{total}（{coverage_pct}%）\n")
    print("首次由哪一层解析：")
    for key in ORDER:
        n = attribution.get(key, 0)
        if not n:
            continue
        print(f"  {LABELS[key]:<44} {n:>4}  {100.0 * n / total:>5.1f}%")

    print(f"\n经四层路径解析的 {via_lookup} 个食材里，只有 {api_share}% 需要打 USDA API。")

    print("\n—— source 字段为什么不能当层级用 ——")
    print(f"  标着 source='usda' 的行：{mismatch['labelled_source_usda']}")
    print(f"  其中实为 tier 2 离线解析：{mismatch['actually_resolved_by_tier2']}")
    print(f"  真正带 USDA fdcId 的行：  {mismatch['rows_with_real_fdc_id']}"
          f"（缓存共 {cache_rows} 行）")

    print("\n⚠️  这是「首次解析归因」，不是运行时命中率。tier 2/3 命中后都会回填缓存，")
    print("    所以稳态下每次查询都命中 tier 1。此处回答的是冷启动问题：")
    print("    一个新食材出现时，是谁解析出来的。\n")


if __name__ == "__main__":
    main()
