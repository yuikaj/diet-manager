"""CRUD operations for inventory and prepared foods tables."""
import uuid
from typing import Optional
from db.init_db import get_connection


# Starting point for a new item's 每份克重, by category. Only a prefill — the
# real weight varies per item (一根黄瓜 vs 一斤青菜), so the add form and the
# ⚖️ 每份克重 panel both let you override it. Single definition on purpose:
# this used to be duplicated across the add form (which silently used the
# db-layer default of 200 for everything), the AI importer and the shopping
# list, so how much "1 份" weighed depended on which screen created the row.
# Lives in db/ (not views/) so utils.day_merge can price a 简单菜 whose row has
# no weight without importing streamlit.
_PORTION_DEFAULT_G = {"leafy_veg": 500.0, "protein": 300.0}
_PORTION_FALLBACK_G = 200.0


def default_portion_g(category: str) -> float:
    return _PORTION_DEFAULT_G.get(category, _PORTION_FALLBACK_G)


# ─── Inventory ────────────────────────────────────────────────

def get_all_inventory() -> dict:
    """Return {category: [row_dict, ...]} sorted by name within each category."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM inventory ORDER BY category, name"
    ).fetchall()
    conn.close()

    result: dict = {}
    for row in rows:
        cat = row["category"]
        result.setdefault(cat, []).append(dict(row))
    return result


def toggle_in_stock(item_id: str, value: bool) -> None:
    conn = get_connection()
    conn.execute(
        "UPDATE inventory SET in_stock=?, updated_at=datetime('now','localtime') WHERE id=?",
        (1 if value else 0, item_id),
    )
    conn.commit()
    conn.close()


# Why a quantity changed. Fixed vocabulary on purpose: the weekly summary groups
# by it, and a free-text reason would split "做菜" / "cook" / "cooked" into three
# buckets nobody can total. Keep it to these four.
#   cook     今日规划 确认扣减
#   waste    库存页「🗑️ 扔掉」（过期 / 坏了）
#   restock  采购入库、新建条目的初始份数、购物清单入库
#   manual   库存页 ±1 / 直接改数（默认）
LOG_REASONS = ("cook", "waste", "restock", "manual")


def set_quantity(item_id: str, quantity: float, *,
                 reason: str = "manual", note: Optional[str] = None) -> None:
    """Set a 份数 item's quantity and record the change in inventory_log.

    The old value is read in the same connection right before the write, so the
    logged delta is against what was actually on disk — not against whatever
    stale number the caller's widget happened to hold (decisions §25). A write
    that changes nothing is not logged.
    """
    if reason not in LOG_REASONS:
        raise ValueError(f"inventory_log reason must be one of {LOG_REASONS}, got {reason!r}")
    new_qty = max(0.0, float(quantity))
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT name, quantity FROM inventory WHERE id=?", (item_id,)
        ).fetchone()
        conn.execute(
            "UPDATE inventory SET quantity=?, updated_at=datetime('now','localtime') WHERE id=?",
            (new_qty, item_id),
        )
        if row is not None:
            old_qty = float(row["quantity"] or 0.0)
            delta = new_qty - old_qty
            if abs(delta) > 1e-9:
                conn.execute(
                    """INSERT INTO inventory_log
                       (id, item_id, item_name, delta, qty_after, reason, note)
                       VALUES (?,?,?,?,?,?,?)""",
                    (str(uuid.uuid4()), item_id, row["name"], delta, new_qty,
                     reason, (note or "").strip() or None),
                )
        conn.commit()
    finally:
        conn.close()


def get_inventory_log(since: str) -> list:
    """inventory_log rows with created_at >= `since` (YYYY-MM-DD or full
    timestamp, local time), oldest first."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, item_id, item_name, delta, qty_after, reason, note, created_at "
            "FROM inventory_log WHERE created_at >= ? ORDER BY created_at",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_item(
    name: str,
    category: str,
    item_type: str,
    *,
    is_perishable: bool = False,
    is_frozen: bool = False,
    portion_weight_g: float = 200,
    notes: Optional[str] = None,
) -> str:
    item_id = str(uuid.uuid4())
    in_stock = 0 if item_type == "boolean" else None
    quantity = 0.0 if item_type == "quantity" else None
    # `quantity` counts 份, not grams (grams come from portion_weight_g), so the
    # unit label has to say 份 — matching the column default and every UI string.
    unit = "份" if item_type == "quantity" else None
    conn = get_connection()
    conn.execute(
        """INSERT INTO inventory
           (id, name, category, item_type, in_stock, quantity, unit,
            is_perishable, is_frozen, portion_weight_g, notes)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (item_id, name, category, item_type, in_stock, quantity, unit,
         1 if is_perishable else 0, 1 if is_frozen else 0, portion_weight_g, notes),
    )
    conn.commit()
    conn.close()
    return item_id


def delete_item(item_id: str) -> None:
    conn = get_connection()
    conn.execute("DELETE FROM inventory WHERE id=?", (item_id,))
    conn.commit()
    conn.close()


def set_portion_weight(item_id: str, grams: float) -> None:
    """How many grams one 份 of this item weighs.

    Varies a lot per item (一根黄瓜 vs 一斤青菜 vs 整条鱼), so it is set per row
    rather than derived from the category. Feeds the ≈Xg label on each row and
    the 天数 estimate at the top of the page.
    """
    conn = get_connection()
    conn.execute(
        "UPDATE inventory SET portion_weight_g=?, updated_at=datetime('now','localtime') WHERE id=?",
        (max(1.0, float(grams)), item_id),
    )
    conn.commit()
    conn.close()


def toggle_perishable(item_id: str, value: bool) -> None:
    conn = get_connection()
    conn.execute(
        "UPDATE inventory SET is_perishable=? WHERE id=?",
        (1 if value else 0, item_id),
    )
    conn.commit()
    conn.close()


# ─── Prepared foods ───────────────────────────────────────────

def get_all_prepared_foods() -> list:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM prepared_foods ORDER BY name"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_prepared_food(
    name: str,
    *,
    brand: Optional[str] = None,
    inventory_count: int = 1,
    is_frozen: bool = True,
) -> str:
    pf_id = str(uuid.uuid4())
    conn = get_connection()
    conn.execute(
        """INSERT INTO prepared_foods (id, name, brand, inventory_count, is_frozen)
           VALUES (?,?,?,?,?)""",
        (pf_id, name, brand, inventory_count, 1 if is_frozen else 0),
    )
    conn.commit()
    conn.close()
    return pf_id


def update_prepared_count(pf_id: str, count: int) -> None:
    conn = get_connection()
    conn.execute(
        "UPDATE prepared_foods SET inventory_count=? WHERE id=?",
        (max(0, count), pf_id),
    )
    conn.commit()
    conn.close()


def delete_prepared_food(pf_id: str) -> None:
    conn = get_connection()
    conn.execute("DELETE FROM prepared_foods WHERE id=?", (pf_id,))
    conn.commit()
    conn.close()
