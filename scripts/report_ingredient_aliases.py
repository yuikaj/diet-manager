"""Which recipe ingredient names fail to match an inventory row, and why.

Recipe 主料 and inventory rows are matched by name. The match goes through
`utils.inventory_state.canonical()`, which folds known aliases
(`data/ingredient_aliases.json`) onto the inventory's own spelling — but any
name not in that table still has to match character for character, so 「猪五花」
vs 「五花肉」 or 「西兰花」 vs 「西蓝花」 silently reads as 缺料 in 今日规划,
食愿之书 and the recommender.

This script is read-only (there is nothing to write; `--dry-run` is accepted for
the convention). It prints:

  1. 候选对 — unmatched recipe names that a crude normalisation (whitespace,
     ASCII/fullwidth parentheses, 蓝/兰 variants, 猪/牛/鸡/干/鲜 prefixes,
     丝/末/碎/段/片 suffixes, substring containment) lands on an inventory row.
     These are *suggestions* for a human to confirm, not facts.
  2. 没对上 — unmatched names nothing lands on.

Names already covered by the alias table are listed separately so the table's
coverage can be checked after editing it.

    .venv/bin/python scripts/report_ingredient_aliases.py --dry-run [--db data/diet.db]
"""
import argparse
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils.inventory_state import canonical  # noqa: E402

_PREFIXES = ("黑猪", "新鲜", "猪", "牛", "鸡", "干", "鲜", "生", "老", "大", "小")
_SUFFIXES = ("丝", "末", "碎", "段", "片", "花", "粒", "丁", "块", "条", "肉", "仁")
_VARIANTS = {"兰": "蓝", "西红柿": "番茄", "包菜": "卷心菜"}


def _norm(name: str) -> str:
    """Crude spelling normalisation used only to *suggest* pairs."""
    n = re.sub(r"\s+", "", name)
    n = n.replace("（", "(").replace("）", ")")
    n = re.sub(r"\(.*?\)", "", n)
    for a, b in _VARIANTS.items():
        n = n.replace(a, b)
    return n


def _variants(name: str) -> set:
    """All the cheap re-spellings of a normalised name worth comparing."""
    out = {name}
    for p in _PREFIXES:
        if name.startswith(p) and len(name) > len(p) + 1:
            out.add(name[len(p):])
    for s in _SUFFIXES:
        if name.endswith(s) and len(name) > len(s) + 1:
            out.add(name[:-len(s)])
    return out


def _load(db_path: Path):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    inv = [r[0] for r in conn.execute("SELECT name FROM inventory")]
    mains = Counter(
        r[0] for r in conn.execute(
            "SELECT name FROM ingredients WHERE is_condiment = 0"))
    conn.close()
    return inv, mains


def _suggest(name: str, inv_names: list) -> list:
    """Inventory rows the crude normalisation lands `name` on, with the rule."""
    n = _norm(name)
    hits = []
    inv_norm = {iv: _norm(iv) for iv in inv_names}
    for iv, ivn in inv_norm.items():
        if not ivn:
            continue
        if ivn == n:
            hits.append((iv, "同形"))
        elif _variants(n) & _variants(ivn):
            hits.append((iv, "前后缀"))
        elif len(n) >= 2 and len(ivn) >= 2 and (n in ivn or ivn in n):
            hits.append((iv, "包含"))
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=str(ROOT / "data" / "diet.db"))
    ap.add_argument("--dry-run", action="store_true",
                    help="accepted for convention; the script never writes")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"DB not found: {db_path}", file=sys.stderr)
        return 2

    inv_names, mains = _load(db_path)
    inv_set = set(inv_names)
    inv_canon = inv_set | {canonical(n) for n in inv_set}

    exact, via_alias, unmatched = [], [], []
    for name, cnt in mains.most_common():
        if name in inv_set:
            exact.append(name)
        elif canonical(name) in inv_canon:
            via_alias.append((name, cnt, canonical(name)))
        else:
            unmatched.append((name, cnt))

    print(f"inventory rows: {len(inv_set)}   distinct 主料 names: {len(mains)}   "
          f"occurrences: {sum(mains.values())}")
    print(f"exact match: {len(exact)}   via alias table: {len(via_alias)}   "
          f"unmatched: {len(unmatched)} ({sum(c for _, c in unmatched)} occurrences)\n")

    if via_alias:
        print("## 已由别名表覆盖")
        print("| 菜谱名 | 次数 | 规范名 |")
        print("|---|---|---|")
        for name, cnt, canon in via_alias:
            print(f"| {name} | {cnt} | {canon} |")
        print()

    candidates, nothing = [], []
    for name, cnt in unmatched:
        hits = _suggest(name, inv_names)
        (candidates if hits else nothing).append((name, cnt, hits))

    print("## 候选对（归一后撞上库存项，待人工确认）")
    print("| 菜谱名 | 次数 | 候选库存项 | 规则 |")
    print("|---|---|---|---|")
    for name, cnt, hits in candidates:
        cells = "、".join(f"{iv}" for iv, _ in hits)
        rules = "、".join(sorted({rule for _, rule in hits}))
        print(f"| {name} | {cnt} | {cells} | {rules} |")
    print()

    print("## 没对上（库存里没有相近条目）")
    print("| 菜谱名 | 次数 |")
    print("|---|---|")
    for name, cnt, _ in nothing:
        print(f"| {name} | {cnt} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
