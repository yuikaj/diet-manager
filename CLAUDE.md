# 喵喵亭（diet-manager）

家庭饮食管理 Streamlit 应用（Python 3.9 / SQLite / Streamlit 1.50）：库存、菜谱库、晚餐推荐、全日营养追踪、PDF 菜单、家人只读视图。
PRD：`diet_system_PRD.md`（实现前读对应 Phase）。**历史决策与踩坑记录见 `docs/decisions.md`（§N 沿用旧「第 N 条」编号），改动相关模块前先查那里对应条目。**

---

## 硬规则

格式：规则 — 为什么 — 详见 decisions §N。

### 部署与数据安全
- Streamlit 必须绑 `--server.address 127.0.0.1`，别去掉 — 默认绑 `*:8501`，同一 WiFi 任何设备都能绕过 Cloudflare Access 直连，应用层无鉴权 — §18
- DB 备份只用 sqlite3 `Connection.backup()`，不用 `shutil` — WAL 模式下直接 copy 会静默丢已提交数据 — §31。iCloud 已不可用，备份走私有 git 仓库 `diet-manager-data` — §24/§31
- migration 里不放无守卫的 UPDATE 业务数据 — step 7 曾每次启动把用户选的 25% 调料比例打回 100% — §42a。编号到 17、7 空缺、物理顺序 ≠ 编号，step 6 的守卫借用 step 9 的 `cols`，别挪顺序
- 废弃字段「删列 + 删乘法 + 记文档」一起做 — 留着的列会被下一个照表结构写 prompt 的人捡回来 — §33a/§43。`data_quality` 已删不要加回；`ingredients.intake_ratio` 已废弃不读不写
- 不要复活爬虫/批量清洗脚本 — 批量改菜谱要写新的：category 合并不覆盖、写 active/idle、难度词表 `简单/中等/繁琐`、带 `--dry-run` — §1/§42f

### 营养数据
- 五个口径单一入口不许复制：`recipe_ings_for_two()`、`is_available()/available_names()`、`canonical()`（食材同义词折叠，比对走规范名、显示用原名）、`wok_minutes()`、`recipes.condiment_ratio` — 每条规则复制到多处后都漂移过 — §33b/§35b/§35c/§44/§55
- 缺数据存 NULL 不存 0；确实不含才填 0 — UI 靠 NULL 区分「没吃到」和「没数据」 — §27/§36a
- `local_nutrition.json` 是人工修正层、凌驾 USDA；改人工数据必须 SQLite 缓存 + json 两层同时写（`_mirror_to_local`/`upsert_local_entry`） — 缓存 shadow json，只改一层清缓存就退回 — §36/§42c。`source=manual_verified/product_label` 受 `--force` 保护 — §42e
- 改营养数据整条覆盖，不只改一个字段 — 细分与总量来自不同条目会自相矛盾 — §38b。「4-9-4 反推」只做单条复核，不批量用 — §38d
- 分类词表：荤素 `纯蛋白/半蛋白半素/纯素`（可空）+ 形态 `菜肴/主食/甜点/早餐/饮料/冷冻/预制`；晚餐推荐只取 `菜肴/主食` — 词表外的值进不了任何桶也筛不出来 — §5/§42b
- 上限型营养素（钠、饱和脂肪）判色 ✅ <85% / 🟡 85–99% / 🔴 ≥100%；`_bar(warn_at=)` 单顿 0.65、全日 0.85 — 73% 显示 🟡 会被读成「没吃够」 — §39
- 现役 Gemini：app 内 `gemini-flash-lite-latest`，营养顾问与 AI 营养估算 `gemini-2.5-flash`；`gemini-2.0-flash` 已不可用 — §32。**不要给任何调用加 Google Search 工具**：免费层一开搜索就 429，模型本身不受影响 — §54

### Streamlit 状态
- 「读 DB → 渲染 widget → 不同就写回」必须把 DB 值编进 key — key 已存在时 `value=` 被忽略，旧值会覆盖 DB 新值 — §25
- `fd_*` 控件用 `restore_fd_state()/remember_fd_state()` 镜像 — 途经第三个页面 key 被回收就清零 — §25
- `st.rerun()` 丢掉当前 run 的输出，结果/报错存 session_state 下一轮显示 — §22/§23/§33d
- 不给已实例化的 widget key 赋值，用 version counter；`pop` 安全 — §35a。`disabled=not text.strip()` 会吞第一次点击 — §23。改 `number_input` 的 `step` 会重建控件丢值，建控件前先 `st.session_state[k] = st.session_state[k]` — §48a
- 窄屏 `st.columns` 会堆叠，同一行用 `st.container(horizontal=True, horizontal_alignment="distribute")` — §19
- 不写裸 `except Exception` 吞错：用户操作型失败必须 `st.error`（紧跟 rerun 的存 session_state），DB 读失败让 `sqlite3.Error` 传播，宽捕获只许 Gemini/chroma 边界、鉴权门、已落库后的尾段，且带 `logging.exception` + 理由注释 — 吞掉的错误表现为「界面正常、数据已错」 — §60

### 规划流程
- 发布菜单与扣减库存是同一个按钮；打印和确认都写当日营养记录（`_save_today_nutrition`） — §20/§47
- `plan_deducted` 从 `last_cooked` 补种，跨午夜整体重置 — session state 撑不住刷新/重启，而扣减是永久写入 — §22

### 深链与 AI 预填
- 每页有真实路径 `/<slug>`（`st.navigation`，slug 见 `app.py` `PAGE_SPECS`）；各页自己读 `?log=`/`?wish=`，处理完必须 `st.query_params.pop()`，否则刷新再触发；`/?page=<slug>&…` 旧格式由 app.py 重定向（`st.switch_page` 会清空 query string，其余参数经 `_deeplink_params` 搬运） — §50/§59
- 「一句话记一天」和「小红书收藏」的解析结果**只预填表单，绝不直接写库**；「饮食记录」的解析结果**经确认卡才写库** — LLM 猜的值落库是「界面正常、数据已错」的最坏形态 — §52/§53/§63
- 「饮食记录」固定流程 `parse_day_delta → day_from_log → merge_day → compute_fullday → 确认 → deduct_simple → save_daily_log`；简单菜只在确认时扣库存一次（`deducted` 标记）；扣完先把带标记的清单存回 `_PENDING` 再写行，写行失败卡片留着、重试不再扣 — §67；`save_daily_log` 的 `simple_ings`/`leftovers` **None = 保留库里的、[] = 清空**，整行保存路径不要传 [] — §61/§63
- 「饮食记录」早午餐的 `modify`（「没吃鸡蛋」「牛奶换成燕麦奶」）= 当天已有的自定义清单或常规 − remove + add，结果**存成普通自定义清单**，不新增 mode；常规清单与口语组件表（粥 / 鸡蛋 / 咖啡 = 黑咖啡 + 牛奶，一起去）只在 `utils/meal_defaults.py`，engine 的 `_BFST_INGS` 等只是再导出 — §66
- 预填 `fd_*` 必须经 `fd_pending_prefill` → rerun → 在 `restore_fd_state()` 之后、控件创建之前写值并同步 `_keep_fd_*` 镜像 — §53
- 新增 `fd_*` 桶要同步五处：`_FD_KEYS`、`_DAYLOG_FORM_DEFAULTS`、`plan_prefill`、`save_daily_log`、`history.py` 回放+编辑框 — 少一处就是「存了总量、丢了清单」 — §58
- 往购物清单追加只走 `views.shopping.add_items_to_store()`（casefold 去重 + bump 版本） — §52
- AI 营养预览表只经 `_ai_nutrition_preview(origin, …)` 画，origin 判断不能去掉（`st.tabs` 全部 tab 每轮都渲染，否则同 key 画两次） — §54

### 测试
- `.venv/bin/python -m unittest discover -s tests`，改营养/库存/推荐/扣减逻辑后必跑 — §44。做 mutation 验证先确认基线绿、且跑的是自己的测试
- UI 流程用 `streamlit.testing.v1.AppTest` 跑在项目副本上（`Connection.backup()` 取 DB 快照，打桩 `open_pdf`/`generate_daily_menu_pdf`） — §47/§48。切页用 `at._page_hash = calc_md5(slug)`；`?page=` 重定向后 AppTest 不更新 `_page_hash`，下一次 `run()` 会回首页 — §59

---

## 运行环境

- Python 3.9，**一律用项目虚拟环境 `.venv/bin/python`**（生产 launchd 跑的也是它）。系统 `python` 是 2.7；brew 的 `python3.9` 的 `sqlite3` 模块已坏（缺 `/usr/local/opt/sqlite/lib/libsqlite3.0.dylib`，`import sqlite3` 直接失败，2026-12 实测），别再拿它跑任何东西
- 启动：`.venv/bin/python -m streamlit run app.py`
- DB：`data/diet.db`，通过 `.venv/bin/python db/init_db.py` 初始化（幂等）
- 首次使用语义搜索：`.venv/bin/python scripts/build_recipe_embeddings.py`（或在菜谱库 UI 点击初始化按钮）
- **改动营养/库存/推荐相关逻辑后请跑**：`.venv/bin/python -m unittest discover -s tests`（不碰数据库也不联网）

## 生产环境（这台 Mac 24 小时常驻，decisions §18）

- 线上地址：`https://diet.<your-domain>`（Cloudflare Access 邮箱验证码登录）；线上跑的是主 checkout 当前检出的分支（launchd `WorkingDirectory`），不一定是 `main`
- **改完代码后不会自动生效**，必须重启 launchd 管理的进程：`launchctl kickstart -k gui/$(id -u)/com.dietmanager.streamlit`
- 查日志排障：`logs/streamlit.err.log`（应用报错）、`logs/cloudflared.err.log`（tunnel 连接问题）、`logs/backup.log`（每日备份）
- 确认服务状态：`launchctl list | grep dietmanager`（状态码非 0 说明进程刚崩溃过）
- **升级 Streamlit 后重跑** `.venv/bin/python scripts/patch_streamlit_static.py`：把喵喵头像和「喵喵亭」写进 Streamlit 自带的 `static/index.html`，否则手机 Chrome 只显示字母 N — decisions §65

---

## 关键文件速查

| 路径 | 说明 |
|------|------|
| `app.py` | `st.navigation` 多页路由，默认页 `log`（`/`），slug 即路径（`/tonight`、`/inventory`、`/nutrition`…）；`_nav_pending`=slug 跨页跳转；`/?page=` 旧深链重定向；设置页 `_page_settings()` 在此（decisions §59） |
| `db/init_db.py` | SQLite schema 初始化（幂等），含 migration（编号到 **18**，7 空缺，编号与物理顺序不一致，decisions §42a/§57） |
| `db/recipes.py` | 菜谱/食材 CRUD，含 `condiment_ratio`、`serving_ratio`、`en_name`/`en_desc`/`zh_desc` |
| `db/inventory.py` | 库存 CRUD，含 `portion_weight_g`、`is_frozen`、`is_perishable`；`set_quantity(…, reason=cook/waste/restock/manual)` 是份数唯一写入口，写 `inventory_log` 流水（decisions §57） |
| `db/daily_log.py` | 每日记录 CRUD，含 `dinner_staple`、`ingredients_snapshot`、`total_nutrients_json`；blob 两桶 `simple_ings`/`leftovers` None 保留 [] 清空（decisions §61） |
| `utils/cache.py` | `st.cache_data`/`st.cache_resource` 缓存层，包 `get_all_recipes`/`get_all_inventory`/`get_all_ingredients_grouped` 及写操作自动失效（decisions §17/§25） |
| `utils/nutrition_lookup.py` | 3 层 + 兜底营养查询核心，`calc_nutrition_with_breakdown` 返回含 USDA 链接的明细（decisions §3/§33c） |
| `utils/recommender.py` | 加权随机推荐器，2-pass + slot 填充（1凉拌+2热菜+1汤）；占锅判定 `wok_minutes()`（decisions §6/§35） |
| `utils/inventory_state.py` | 库存可用性单一判据（`is_available`/`available_names`/`HIGH_STOCK_PORTIONS`）+ 食材同义词 `canonical()`/`same_ingredient()`，表在 `data/ingredient_aliases.json`，四处共用（decisions §35b/§55） |
| `scripts/report_ingredient_aliases.py` | 只读：菜谱主料 vs 库存名的匹配报告，列候选别名对，加别名前先跑它（decisions §55） |
| `utils/day_parser.py` | 整天解析 `parse_day_text()`/`plan_prefill()`（全日营养 tab，§53/§58）+ 增量解析 `parse_day_delta()`/`normalize_delta()`/`describe_delta()`（饮食记录，§62；早午餐 `modify` op，§66）；共用 `_call_gemini_json`，模块唯一联网点 |
| `utils/meal_defaults.py` | 常规早餐 / 午餐清单（原 engine `_BFST_INGS` 等，engine 再导出）、口语组件表与别名、`modify_meal()`（常规 − remove + add）、`describe_vs_default()`（「常规 − 鸡蛋 + 盐水鸭 100 g」）；纯模块（decisions §66） |
| `utils/day_merge.py` | 一天作为可增量编辑的 dict：`empty_day`/`day_from_log`（daily_logs 行唯一解码器）/`merge_day`/`to_compute_kwargs`/`expand_simple`/`expand_leftovers`；尾部非纯 `stored_extra_buckets`/`deduct_simple`（decisions §61） |
| `views/log.py` | 「📝 饮食记录」**默认首页 `/`**（`/log` 也通）：顶部 4 个大按钮入口（`_TILES`，经 `_nav_pending` 跳页）、日期 chip + 一句话 + 确认卡（含「⚡ 用 AI 补」就地补营养再重算），早午餐可「在常规基础上改」，`?t=` 快捷指令（decisions §63/§64/§66） |
| `utils/semantic_search.py` | ChromaDB 语义搜索，`paraphrase-multilingual-MiniLM-L12-v2`，持久化于 `./data/chroma` |
| `utils/nutrition_advisor.py` | Gemini 营养顾问，3次/天限制存于 `user_settings` |
| `utils/pdf_generator.py` | reportlab PDF 生成，PingFang 中文字体，餐厅菜单风格正面（decisions §7） |
| `views/tonight.py` | 「🍽️ 今夜のおすすめ」只读家人视图（`/tonight`），读 `views/plan.py` 发布的 `today_menu`（decisions §20） |
| `views/plan.py` | 今日规划 UI：「仅显示可做的菜」过滤（默认开启）、确认扣减后菜单保留、发布与扣减同一按钮、`_save_today_nutrition`（decisions §22/§47） |
| `views/inventory.py` | 库存 UI，5 分类 tab，购物模式，份数/常备布尔混合模式，顶部 `_quick_find` 搜索并就地添加，「📜 一页展开」把五个分类平铺以便浏览器查找，行内「🗑️ 扔掉」popover 记 `waste` 流水（decisions §8/§45/§57/§59a） |
| `views/recipes.py` | 菜谱库 UI，含 AI 入库（`_view_ai_onboard`，可先编辑再入库）、语义搜索、CRUD 表单（decisions §11/§48） |
| `views/nutrition/` | 「📊 营养分析」包（原 2600 行单文件拆成 7 个子模块）；外部 `from views.nutrition import X` 一律走 `__init__.py` 重导出；**测试要 patch 名字实际所在的子模块**（如 `views.nutrition.engine.get_ingredients`），patch 包属性无效 |
| `views/nutrition/settings.py` | 读写 `user_settings`：`get_kcal_target`/`get_macro_split`/`save_macro_split`/`_MACRO_KCAL_PER_G`/`get_supplements`/`save_supplements`/水果列表 `get_fruits_list`/`remember_new_fruits`，以及 `_DRI` 参考表与钠/饱和脂肪常量；不 import streamlit |
| `views/nutrition/state.py` | 备餐控制台跨页键 `_FD_KEYS` + `restore_fd_state()`/`remember_fd_state()`（decisions §25） |
| `views/nutrition/engine.py` | 纯口径与计算：`recipe_ings_for_two()`、`_parse_placeholder`/`_unparsed_lines`/`_warn_unparsed`、`_dri()`/`_protein_target()`、默认早午餐 `_BFST_INGS`/`_LUNCH_INGS`、`compute_fullday()`/`compute_fullday_silent()`/`get_pdf_nutrition_dict()`（decisions §33b/§40b/§44） |
| `views/nutrition/calc.py` | 「🍽️ 菜谱营养计算」「🔍 食材查询」两个 tab + 共用进度条 `_bar()`/`_render_fat_breakdown()`（上限型判色，decisions §39） |
| `views/nutrition/library.py` | 「🗄️ 食材库」tab：缓存表编辑、`ingredient_fix_form`/`_mirror_to_local`（两层同写）、AI 录入 `_ai_query_nutrition`→`_ai_nutrition_preview(origin,…)`、待补清单 `_load_pending/_save_pending/_add_pending`、体检 `_nutrition_gaps`（decisions §36/§42c/§54） |
| `views/nutrition/fullday.py` | 「🌅 全日营养」tab：「🗣️ 一句话记一天」预填（`_daylog_*`/`_apply_pending_prefill`/`_handle_daylog_query_param`）、早午餐 skip/自定义、主食、外食、零食第五桶 `fd_snack_txt`、`_do_compute_fullday`、结果区「⚡ 用 AI 补这 N 样」（decisions §10/§53/§54/§58） |
| `views/nutrition/history.py` | 「📈 历史记录」tab：7 日 DRI 热力图、单日详情 `_day_detail`（营养素归因）、`_day_editor` 补记/修改（decisions §37/§40） |
| `views/nutrition/weekly.py` | 「📆 本周小结」：纯函数 `summarize_week()` + `render_week_summary()`，记录天数、均值 vs 目标、连续偏低预警、做饭 vs 外食、扔掉/用掉（decisions §57） |
| `views/wishlist.py` | 食愿之书 UI，暂存区+浏览列表选菜，自定义心愿带 `link`，`?wish=` 小红书分享预填，缺料一键进购物清单（decisions §16b/§23/§52） |
| `views/shopping.py` | 购物清单：多店并排、AI 解析、采购入库（decisions §16a） |
| `assets/mimi/` | 吉祥物照片素材，`.gitignore` 排除（decisions §21） |
| `.streamlit/config.toml` | Streamlit 自定义主题（暖橘配色） |
| `~/.cloudflared/config.yml` | 命名 tunnel `diet-manager` 配置（Mac 本机全局路径，不在仓库内） |
| `~/Library/LaunchAgents/com.dietmanager.*.plist` | launchd 常驻服务定义（decisions §18/§31） |
| `data/local_nutrition.json` | 手工/AI 维护的营养数据，优先于 USDA API |
| `data/ingredient_translations.json` | 中文→英文食材翻译，用于 USDA 查询 |
| `data/chroma/` | ChromaDB 持久化目录（recipes 集合，cosine 距离） |
| `scripts/seed_nutrition_ai.py` | Gemini 批量填充营养数据，`--manual-update --data "..."`；`manual_verified` 受 `--force` 保护（decisions §42e） |
| `scripts/gen_recipe_descriptions.py` | Gemini 批量生成 en_name/en_desc/zh_desc，`--recipe`/`--force`/`--dry-run` |
| `scripts/build_recipe_embeddings.py` | 一次性建立 ChromaDB 索引（全量菜谱） |
| `scripts/backup_to_icloud.py` | launchd 每日备份入口，内部顺带调 backup_to_git（decisions §24/§31） |
| `scripts/backup_to_git.py` | 每日推送文本 SQL dump 到私有仓库 diet-manager-data（decisions §31） |
| `scripts/backfill_fat_detail.py` | 按 USDA ID 回填脂肪细分（仅带真实 FDC ID 的条目） |
| `scripts/ai_fill_fat_detail.py` | Gemini 按脂肪贡献量排序补细分，`--top 46` 覆盖 80% 摄入 |
| `scripts/ai_fill_micronutrients.py` | Gemini 按用量排序补维A/镁/锌等，`--nutrient vita --top 40`（decisions §36） |
| `scripts/patch_streamlit_static.py` | 改 `.venv` 里 Streamlit 的静态 favicon/index.html 为喵喵亭图标与标题，幂等，升级 Streamlit 后重跑（decisions §65） |
| `scripts/repair_curated_drift.py` | 把缓存里的人工修正写回 `local_nutrition.json`，幂等（decisions §42c） |
| `tests/test_nutrition_math.py` | 算术口径回归测试（decisions §44） |
| `tests/test_inventory_grouping.py` | 库存分组/可用性判据/同义词折叠测试（decisions §55） |
| `tests/test_plan_deduction.py` | 今日规划扣减与营养记录逻辑测试，28 个（decisions §51） |
| `tests/test_inventory_log.py` | 库存流水：reason 词表、delta 按 DB 旧值、migration 18 幂等（decisions §57） |
| `tests/test_weekly_summary.py` | 本周小结纯函数：0/1/7 天、连续偏低边界、周一起算（decisions §57） |
| `tests/test_day_parser.py` | 一句话记一天 normalize/plan_prefill 纯函数，含 snack（decisions §58） |
| `tests/test_day_delta.py` | 增量解析 normalize/日期兜底/describe/modify/克数上限，74 个（decisions §62/§66/§67） |
| `tests/test_meal_defaults.py` | 口语词→食材解析、modify_meal、对常规做差显示、连词拆分/同名相加，21 个（decisions §66/§67） |
| `tests/test_day_merge.py` | merge_day 各 op、简单菜/剩菜展开、deducted、save 的 None/[] 规则、菜名匹配偏好与配到的菜名提示，58 个（decisions §61/§67） |
| `tests/test_routing.py` | 路由纯函数 `PAGE_SPECS`/`split_deeplink`，用 ast 抽取不起 Streamlit；另用 ast 钉死「默认页 url_path 为空、只有别名页写 `log`」（decisions §59/§64/§67） |
| `tests/apptest_routing.py` | AppTest 路由套件，无 `test_` 前缀、读 DB，只在快照副本上手动跑（decisions §59） |
| `tests/apptest_log.py` | AppTest 饮食记录流程套件（解析→记上→追加、深链、报错、AI 补重算、tile 跳转、常规基础上改、保存失败不重复扣），每个用例 setUp 清掉「今天」的行与 `测试*` 食材，同一份快照可重复跑；仍只在快照副本上跑（decisions §64/§66/§67） |
| `tests/test_except_narrowing.py` | 异常窄化契约：坏值回退、DB 错传播、入库失败点名（decisions §60） |

---

## 待优化方向（未实现，按优先级）

1. **购物清单生成**：计划菜谱主料需求 vs 当前库存的缺口清单，按叶菜/蛋白/干货分组；数据已齐，缺 UI 和汇总逻辑。
3. **双语界面切换（备用）**：`st.session_state["lang"]` + `STRINGS` 字典，工作量在提取全部 UI 字符串。
4. **品类冷却**：近期连续吃「虾类」则自动降低相关菜推荐权重，强制轮换。
5. **Cloudflare Access 令牌校验**：代码已就绪（`app.py:_check_cf_access`），`.env` 填 `CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_AUD` 即启用；副作用是本机直连和 AppTest 会被拒 — decisions §42l。

## 已知问题 / 待决策

1. **食材名不规范**（「各种海鲜」「适量」）出现在 seed 脚本缺失列表中，查询无意义；可在 `scripts/seed_nutrition_ai.py` 的 `_collect_missing` 加过滤词。
2. **Gemini 模型**：`scripts/seed_nutrition_ai.py` 若仍写 `gemini-2.0-flash` 需改（decisions §32）。
4. **en_name/en_desc 覆盖率**：部分菜谱可能因配额未生成；`gen_recipe_descriptions.py --dry-run` 查缺口，`--force` 重生成。
5. **serving_ratio 存量**：全部 1.0，按实际食用习惯在编辑页逐条调整。
6. **语义搜索偏离**：「清淡一些」类模糊描述会偏移；短期用 cuisine/tag 硬过滤。
7. **微量营养素约 14% 用量未覆盖**（脂肪细分 83%）：继续补 `ai_fill_micronutrients.py --nutrient vita,magnesium,zinc --top 150`。这些百分比是一次性人工测算，代码无对应实现；
   `fat_detailed` 提示的是当次摄入的即时值，不是全库口径。维D 覆盖仅 27%，由补剂设置兜底。
10. **数据层小漂移**（不影响计算，会误导核对）：胡萝卜缓存 `usda_food_id=170500` 而 en_name 写 170393；红枣干 168152 vs json note 168151；牛奶 json note 仍写 whole milk；
    `db/nutrition.py` 的 `_FIELDS` 是缺脂肪细分的陈旧列表（零引用）；`_row_to_nutrition` 读路径未走 `_NUTRIENT_KEYS`；`calc_nutrition()` 的入参 `intake_ratio` 与已废弃的 DB 列同名（它是计算层参数）。
11. **`USAGE.md`** 仍称默认早午餐来自 `_BFST_BASE`/`_LUNCH_BASE`，这两个常量已不存在（decisions §28）。
12. **PDF 中文字体**：`PingFang.ttc` 在 reportlab 下注册一直失败，实际用 STHeiti Light，启动日志每次一条 WARNING；要么换候选顺序要么换 .ttf（decisions §60）。
