"""
AI Recipe Data Cleaner — structure ingredient grams / steps / meat dimension.

Scope note (this script used to do real damage, so it is spelled out):

  * It writes ONLY the fields it actually understands. `category` is merged, not
    replaced: the model is asked for the 荤素 dimension alone, and the recipe's
    existing 形态 tag (菜肴/主食/…) is preserved. The old version wrote the
    model's answer as a bare string, which wiped 菜肴 — and a recipe with no
    形态 tag is filtered out of dinner recommendations by utils.recommender,
    so cleaned dishes silently stopped ever being suggested.
  * `uses_wok` is left alone. It used to be hardcoded to 0 for every recipe,
    which disabled wok-conflict detection across the whole library.
  * Times are written as active_time_min / idle_time_min (the real columns since
    migration 13) with cook_time_min kept as their sum. Writing only
    cook_time_min left the three disagreeing.
  * Difficulty vocabulary is 简单/中等/繁琐 — "困难" is not a value this app
    understands and scores as 简单 everywhere.

Usage:
    python3.9 scripts/clean_recipes_ai.py --dry-run              # 看会改什么，不写库
    python3.9 scripts/clean_recipes_ai.py --needs-review         # 只洗待补全的
    python3.9 scripts/clean_recipes_ai.py --recipe 红烧肉         # 单菜（名字或 UUID）
    python3.9 scripts/clean_recipes_ai.py --limit 10             # 先小批试
    python3.9 scripts/clean_recipes_ai.py --all                  # 全量（需显式指定）
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 将项目根目录加入路径
sys.path.insert(0, str(Path(__file__).parent.parent))

from google import genai
from google.genai import types

from db.init_db import get_connection
from db.recipes import get_ingredients, get_all_recipes

MODEL = "gemini-flash-lite-latest"

# Must match views/recipes.py — these are the only values the UI, the
# recommender and the category filters recognise.
MEAT_CATS = {"纯蛋白", "半蛋白半素", "纯素"}
FORM_CATS = {"菜肴", "主食", "甜点", "早餐", "饮料", "冷冻", "预制"}
DIFFICULTIES = {"简单", "中等", "繁琐"}


def extract_json(text: str) -> dict:
    """JSON 提取器：处理带有思考过程或 Markdown 标记的返回内容"""
    if not text:
        raise ValueError("AI 返回为空")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if match:
            return json.loads(match.group())
        raise ValueError("无法在 AI 的回复中找到合法的 JSON 块")


def build_prompt(recipe_name: str, raw_ingredients: list, raw_steps: list) -> str:
    ing_str = "\n".join(
        f"- 原文：{i['name']} | 用量：{i.get('amount')} {i.get('unit')}"
        for i in raw_ingredients
    )
    steps_str = "\n".join(f"- {s}" for s in raw_steps)

    return f"""
你是一位拥有 20 年经验的资深大厨和数据专家。请对以下食谱数据进行深度结构化清洗。

【菜名】：{recipe_name}
【原始食材输入】：
{ing_str}
【原始步骤输入】：
{steps_str}

【任务 1：密度感知的精确换算】
请根据食材物理性质换算 amount_g，必须严格执行计算：
- **水/油/奶/生抽/醋/料酒/盐**：1 tsp = 5.0g, 1 tbsp = 15.0g。
- **泡打粉/干酵母/胡椒粉/五香粉/干香料**：1 tsp = 3.0g, 1 tbsp = 9.0g。
- **淀粉/面粉**：1 tsp = 4.0g, 1 tbsp = 12.0g。
- **糖/蜂蜜**：1 tsp = 4.5g, 1 tbsp = 14.0g。
- **其他单位**：1 lb (磅) = 453.6g, 1 cup (杯) = 240.0g, 1盎司(oz) = 28.3g。
- **分数处理**：1/4t = 1.25g (液体) 或 0.75g (轻粉)。

【任务 2：分类与预估】
- **meat_category**：**只能**是 "纯蛋白"、"半蛋白半素"、"纯素" 三者之一。
  纯蛋白 = 主料只有肉/蛋/奶/鱼虾；半蛋白半素 = 荤素同锅；纯素 = 无动物性主料。
  不要输出"荤"、"素"、"荤菜"这类词。
- **active_time_min**：需要持续操作的时间（切菜+翻炒+调味），整数分钟。
- **idle_time_min**：无需看守的等待时间（腌制/炖煮/蒸/发酵），整数分钟；纯快炒填 0。
- **prep_difficulty**：**只能**是 "简单"、"中等"、"繁琐" 三者之一（不要用"困难"）。

【任务 3：步骤重写】
- 格式：动作 + （调料名 0.0g、调料名 0.0g） + 动作。
- **严格禁止**在步骤开头包含"第一步："、"1."等序号。

【输出 JSON 格式】：
{{
  "meat_category": "纯蛋白/半蛋白半素/纯素",
  "active_time_min": 整数,
  "idle_time_min": 整数,
  "prep_difficulty": "简单/中等/繁琐",
  "ingredients": [
    {{"name": "净化后的食材名", "amount_g": 换算后的数字, "is_condiment": true/false}}
  ],
  "revised_steps": ["步骤描述（内嵌调料及克重）..."]
}}
"""


def normalise(ai_data: dict, current_category: list) -> dict:
    """Validate the model's answer and merge it with what the recipe already has.

    Returns a dict of DB-ready values, or raises ValueError if the payload is
    unusable. Rejecting here matters: a half-understood answer written to the
    DB is a silent data corruption, while an exception just skips the recipe.
    """
    ings = ai_data.get("ingredients") or []
    if not ings:
        raise ValueError("AI 未返回任何食材")
    clean_ings = []
    for ing in ings:
        name = (ing.get("name") or "").strip()
        amt = ing.get("amount_g")
        if not name or amt is None:
            raise ValueError(f"食材缺少 name 或 amount_g: {ing!r}")
        clean_ings.append((name, float(amt), 1 if ing.get("is_condiment") else 0))

    meat = (ai_data.get("meat_category") or "").strip()
    if meat not in MEAT_CATS:
        raise ValueError(f"meat_category 非法: {meat!r}（必须是 {'/'.join(sorted(MEAT_CATS))}）")

    # Merge, don't replace: keep the recipe's 形态 tag and anything else it
    # carries, swap only the 荤素 slot.
    new_cat = [meat] + [c for c in current_category if c not in MEAT_CATS]
    if not any(c in FORM_CATS for c in new_cat):
        new_cat.append("菜肴")   # same default as migration step 8

    diff = (ai_data.get("prep_difficulty") or "中等").strip()
    if diff not in DIFFICULTIES:
        diff = "中等"

    active = int(ai_data.get("active_time_min") or 0)
    idle = int(ai_data.get("idle_time_min") or 0)
    if active <= 0:
        active = 30

    return {
        "category": new_cat,
        "prep_difficulty": diff,
        "active_time_min": active,
        "idle_time_min": idle,
        "cook_time_min": active + idle,
        "steps": ai_data.get("revised_steps") or [],
        "ingredients": clean_ings,
    }


def update_recipe_in_db(recipe_id: str, vals: dict) -> None:
    conn = get_connection()
    try:
        # NOTE: uses_wok is deliberately absent — see the module docstring.
        conn.execute(
            """UPDATE recipes SET
                   steps = ?,
                   category = ?,
                   active_time_min = ?,
                   idle_time_min = ?,
                   cook_time_min = ?,
                   prep_difficulty = ?,
                   data_quality = 'complete'
               WHERE id = ?""",
            (
                json.dumps(vals["steps"], ensure_ascii=False),
                json.dumps(vals["category"], ensure_ascii=False),
                vals["active_time_min"],
                vals["idle_time_min"],
                vals["cook_time_min"],
                vals["prep_difficulty"],
                recipe_id,
            ),
        )
        conn.execute("DELETE FROM ingredients WHERE recipe_id = ?", (recipe_id,))
        for name, amount, is_cond in vals["ingredients"]:
            conn.execute(
                """INSERT INTO ingredients (id, recipe_id, name, amount, unit, is_condiment, intake_ratio)
                   VALUES (lower(hex(randomblob(16))), ?, ?, ?, 'g', ?, 1.0)""",
                (recipe_id, name, amount, is_cond),
            )
        conn.commit()
    finally:
        conn.close()


def select_recipes(args) -> list:
    all_recipes = get_all_recipes()
    if args.recipe:
        q = args.recipe
        if re.fullmatch(r'[0-9a-f\-]{36}', q):
            picked = [r for r in all_recipes if r["id"] == q]
        else:
            picked = [r for r in all_recipes if q in r["name"]]
        if not picked:
            print(f"❌ 未找到匹配「{q}」的菜谱")
            sys.exit(1)
        return picked
    if args.needs_review:
        return [r for r in all_recipes if r.get("data_quality") == "needs_review"]
    if args.all:
        return all_recipes
    print("❌ 请指定范围：--recipe <名字|UUID> / --needs-review / --all "
          "（全量重写 200+ 道菜谱，务必先 --dry-run）")
    sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="AI 菜谱结构化清洗")
    ap.add_argument("--recipe", help="菜名（子串）或 UUID")
    ap.add_argument("--needs-review", action="store_true", help="只处理 data_quality=needs_review")
    ap.add_argument("--all", action="store_true", help="全量（危险，先 --dry-run）")
    ap.add_argument("--limit", type=int, help="最多处理几道")
    ap.add_argument("--dry-run", action="store_true", help="只打印会怎么改，不写库")
    args = ap.parse_args()

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("❌ 未找到 GEMINI_API_KEY 环境变量。")
        sys.exit(1)
    client = genai.Client(api_key=api_key)

    targets = select_recipes(args)
    if args.limit:
        targets = targets[:args.limit]

    print(f"🤖 AI 菜谱清洗 (Model: {MODEL}) — {len(targets)} 道"
          f"{'  [DRY RUN]' if args.dry_run else ''}\n")

    success_count = fail_count = 0

    for idx, recipe in enumerate(targets, 1):
        recipe_id, name = recipe["id"], recipe["name"]
        raw_ings = get_ingredients(recipe_id)
        raw_steps = recipe.get("steps", [])

        print(f"[{idx}/{len(targets)}] ⏳ {name}")
        prompt = build_prompt(name, raw_ings, raw_steps)

        try:
            response = None
            for retry in range(3):
                try:
                    response = client.models.generate_content(
                        model=MODEL,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.1,
                        ),
                    )
                    break
                except Exception as e:
                    if "503" in str(e) or "429" in str(e):
                        print(f"    ⚠️ 服务器忙，5秒后重试 ({retry+1}/3)…")
                        time.sleep(5)
                        continue
                    raise

            if not response:
                raise ValueError("API 响应为空")

            vals = normalise(extract_json(response.text), recipe.get("category") or [])

            if args.dry_run:
                print(f"    → 分类 {recipe.get('category')} ⇒ {vals['category']}")
                print(f"    → 时间 {recipe.get('active_time_min')}+{recipe.get('idle_time_min')}"
                      f" ⇒ {vals['active_time_min']}+{vals['idle_time_min']} min"
                      f" · 难度 {vals['prep_difficulty']}"
                      f" · 食材 {len(raw_ings)} ⇒ {len(vals['ingredients'])} 项")
            else:
                update_recipe_in_db(recipe_id, vals)
                print(f"    ✅ {len(vals['ingredients'])} 项食材 · 分类 {vals['category']}")
            success_count += 1

        except Exception as e:
            print(f"    ❌ 跳过（未改动）: {e}")
            fail_count += 1

        time.sleep(0 if args.dry_run else 5)

    print("\n" + "=" * 40)
    print(f"🎉 完毕！成功: {success_count} | 跳过: {fail_count}")


if __name__ == "__main__":
    main()
