# 决策与踩坑记录（decisions.md）

这是「喵喵亭」（diet-manager）按时间顺序的决策与踩坑记录。编号沿用原 `CLAUDE.md` 的「第 N 条」，
所以旧提交信息、代码注释里的「见第 N 条」仍能在这里按 §N 找到；物理顺序按编号排，不再按写入时间。

每条只留**结论 + 为什么**，排查过程、实测数字的推导和重复叙述已删，但保留会影响今后改动的具体数字
（阈值、默认值、覆盖率结论）和「别踩回去」的警告。日常规则本身在 `CLAUDE.md`「硬规则」一节，
这里是它们的出处。

Phase 1–8（项目初始化 → 库存 → 菜谱库 → USDA 营养引擎 → 今日规划 → 语义搜索 → 全日营养 → PDF）均已完成（2026-08）。

---

### 1. 导入管线（爬虫 + Gemini 批量清洗）已退役（2026-08）

下厨房加强反爬后爬虫放弃；用户另行下载菜谱，再用 `scripts/clean_recipes_ai.py`（Gemini Flash，JSON 模式）
清洗入库，该阶段已结束。`scripts/scrape_xiachufang.py`、`scripts/clean_recipes_ai.py` 及 requirements 里注释掉的
beautifulsoup4/lxml 已一并删除，要找请查 git 历史。

- 爬虫留着的实际代价是持续散播错误约定：7 条带 `荤菜` 分类的菜谱来自它（全系统认的是
  `纯蛋白/半蛋白半素/纯素`）。那 7 条已删除，正文导出到 `retired_recipes_2026-08-08.md`（gitignored），用户手动重录。
- 批量清洗的职责已由菜谱库「⚡ AI 入库」（`views/recipes._view_ai_onboard`）在录入当时完成；清完后 `needs_review` 只剩 2 条。
- **别复活这两个脚本。** 将来要批量改存量菜谱就写新的，并遵守 §42f 的教训：category **合并**不覆盖（否则形态维度被抹，
  菜永久退出晚餐推荐）、写 `active_time_min`/`idle_time_min` 而不只写 `cook_time_min`、难度词表 `简单/中等/繁琐`、
  默认 `--dry-run` + 范围过滤。

### 2. Phase 6 实现顺序后移

Phase 7/8 先于 Phase 6 完成。Phase 6 后补齐：`utils/semantic_search.py`（ChromaDB 语义搜索）+
`utils/nutrition_advisor.py`（Gemini 营养顾问，3 次/天）+ `scripts/build_recipe_embeddings.py`（一次性建索引）。

### 3. 营养查询：3 层查询 + 1 层兜底

SQLite cache → `local_nutrition.json` → USDA API → `None`（"unknown — caller decides"，调用方据此进 `missing` 警告）。
早期文档把第 4 层写成「用户自定义」，其实那是**写入**入口（🗄️ 食材库人工修正 → `_mirror_to_local`/`upsert_local_entry`），
写的是第 1、2 层，不是独立查询 tier。

- `scripts/seed_nutrition_ai.py`：Gemini + Google Search grounding 批量填充，支持 `--recipe`/`--ingredient`/`--manual-update`
- USDA `fdcId` 存入缓存，食材明细表显示可点击 🔗 方便核验
- `local_nutrition.json` 已修正 USDA 错配（冬瓜、番茄）并补常见食材（鸡蛋等）

### 4. 调料摄入比例改为 per-recipe

原 PRD 的全局 25% 滑块 → 每道菜独立字段 `condiment_ratio`，默认 1.0。设置页全局滑块已移除（设置页内联在 `app.py`）。

- 原 migration step 7 那条无条件 `UPDATE … WHERE condiment_ratio=0.25` 每次启动都把用户选的 25% 打回 100%，已整段删除（§42a）。
- `data/diet.db` 里该列 **DEFAULT 实际是 0.25**（列建得比 step 4 的 ALTER 早）；应用层写入总是显式带值，只有裸 INSERT 会踩到。

### 5. 分类体系重构

原分类混用荤素与形态维度。重构为：**荤素维度**（可留空，用于推荐器食材多样性）+ **形态维度**（单选）
`菜肴/主食/甜点/早餐/饮料/冷冻/预制`。「汤」「凉拌」从 category 迁到 `cooking_method`。Migration step 8 全量迁移（当时 246 条，现 262 条）。
晚餐推荐器仅从 `菜肴` + `主食` 取菜（`_DINNER_CATS`）。

荤素维度的代码词表是 `纯蛋白/半蛋白半素/纯素`（`CATEGORIES_MEAT`、`recommender._REQUIRED_CATS`），本条早期写的「荤/素/荤素」
从未是代码认的值，§42b 修过一次 prompt 漂移。

### 6. 晚餐结构化推荐

从纯随机升级为 slot 填充：目标 1 凉拌 + 2 热菜 + 1 汤，凉拌/汤各尽力填 1，不足用热菜补位。荤素分层策略只作用于热菜池（`cat_pools_hot`）。

易坏食材权重：每个 `+1.5`（原 `+3.0` 过强），单菜累计封顶 `+3.0`。原「必须覆盖所有易坏食材」硬约束**已移除**
（单一易坏库存如只有黄瓜会 100% 出现），现为 2-pass（仅 disjoint 约束），易坏覆盖纯靠 score。实测黄瓜出现率 100% → 40%。
卡片仍显示 🔴 覆盖易坏 / ⚠️ 未覆盖作软提示。

### 7. PDF 打印排版

**正面**餐厅菜单风格：每道菜 ◆ 中文名（15pt）→ 英文名（10pt）→ 诗意简介（9pt 灰，zh_desc 优先 en_desc 兜底）；
顺序凉拌 → 热菜 → 汤。底部 bottom-up 绘制完整 14 种营养素摘要块。
**背面** 2×2 执行卡，底部「Mise en place」分两节：主料（`is_condiment == False`）/ 调料（True），各去重；footer 1.5 inch。
菜谱加三字段 `en_name`/`en_desc`/`zh_desc`（migration step 9），`scripts/gen_recipe_descriptions.py` 批量生成（batch 12，sleep 12s）。

### 8. 库存五分类 + 份数模型

分类：**叶菜/时令** `leafy_veg`（按份，默认 500g/份）、**蛋白/冷库** `protein`（按份，默认 300g/份，含冷冻预制）、
**调味** `seasoning` / **干货** `dry_goods` / **其他** `other` 布尔有货/缺货；原 `staple_veg` 迁为 `other`（migration step 10）。

- `quantity` 存**份数**不是克数（UI 显示 `X 份`）；`portion_weight_g` 每份克重；`is_frozen` 冷冻标记
- 编辑用 `number_input` 直接键入，± 步进 1 份；顶部 metric「X 份 · 约 Y 天份」（按 1kg 叶菜/天、0.6kg 蛋白/天）
- 叶菜/蛋白 tab 内混合两种模式：主区按份 + 「🛒 常备免记量区」（葱、鸡蛋这类布尔项）；`_add_mixed_form` 用 `is_staple` 复选框选类型
- 份数填充条 `_portion_bar`（封顶 10 dots，超出加 `+`）；按状态分组 `_group_by_status` → 🔴 易坏 / 🟠 囤货 / 🟢 正常 / 🔘 已用完；
  shopping 模式保留扁平列表
- **正在编辑的行不跳组**（2026-12-07）：写回份数时把该行钉在当前组（`st.session_state["inv_group_pin"]`，`{id: (组key, 最后操作时间)}`），
  行尾 `→ 🟢` 提示归向；`_PIN_TTL_S = 30` 秒无操作后归位。`_group_by_status` 返回 `(key, emoji, label, items)`。
  测试 `tests/test_inventory_grouping.py`
- 删除移入折叠 expander（2026-12-08 起再加 `st.popover` 二次确认，§49）

### 9. 今日规划「仅显示可做的菜」

手动选菜区 toggle：所有主料（非调料）均有货才显示。严格逻辑：未录入库存的食材 = 无货。单次 SQL 取全部菜谱主料，避免 N+1。

### 10. 全日营养追踪升级

- 早/午餐：保留默认值 + 「今日不在家」skip toggle + 自定义食材 expander（按行输入覆盖默认）
- 晚餐主食：🍚 白米饭（默认 100g）/ 🚫 不吃 / ✏️ 自定义，独立于菜肴计算
- 晚餐临时加菜 `fd_dinner_addons_txt`：`食材名 克数 单位` 逐行，**填总克数**，与菜肴一起 ÷2；nutrition.py 与 plan.py 备餐控制台共用同一 key
- 保存按钮 primary 蓝，置于结果上方
- 7 日分析：食材多样性 + DRI 热力图（15 种营养素 ✅🟡🔴，见 §30/§39）
- DB 列 `dinner_staple`/`ingredients_snapshot`/`total_nutrients_json`（migration step 11）

### 11. AI 菜谱快速入库

菜谱库「⚡ AI 入库」三步：粘贴原文 → Gemini 解析（步骤内嵌食材克重、单位换算、分类判断、双语描述）→ 预览 → 入库 + 建 ChromaDB 索引
→ 触发营养查询，缺失食材给 CLI 补充提示。同时生成 `en_name`/`zh_desc`/`en_desc`。2026-12-08 起可先编辑再入库（§48b）。

### 11a. AI 库存批量录入

库存页「⚡ AI 批量录入」：自由文本（「黄瓜3份 羊肉两份 半份生菜 一包冻虾仁」）→ `gemini-flash-lite-latest` 输出 JSON
（name/portions/category/item_type/is_perishable，支持中文数字）→ 预览可调分类和份数 → 🟢 累加（已存在则加份数/切 in_stock）
/ 🔵 新建（AI 推断分类 + 易坏 + 默认 portion_weight_g）。同名食材的 `existing` 快照要在写入后同步更新（§25）。

### 11b. AI 营养数据批量录入

食材库 tab「⚡ AI 录入营养数据」：粘贴食材名或原文成分表，prompt 自动识别两种模式——
A) 仅食材名 → `gemini-2.5-flash` + `Tool(google_search=...)` 联网查 USDA / 中国食物成分表（flash-lite 不支持工具；配额 25 RPD，频率低够用）；
B) 原文数据 → 直接解析，不联网。预览 `st.data_editor` 14 项 + en_name + source_note，🟢 已缓存覆盖 / 🔵 新建 →
`save_to_cache(source="ai_manual", usda_food_id=f"ai_manual_{name}")`。用途：在 UI 内修 seed 脚本填错的数据（如 USDA 把冬瓜匹配成冬瓜糖）。

### 12. 个人摄入份量 `serving_ratio`

每道菜 `serving_ratio`（migration step 12，默认 1.0）：编辑页滑块 0–100% 步进 5%，新建默认 100%。
`食材克重 × serving_ratio ÷ 2 = 每人实际摄入`。场景：大份汤只喝一小碗、共享菜只取小份。

### 13. 烹饪时间拆分（实操 + 等待）

`active_time_min`（切菜、翻炒等需看守）+ `idle_time_min`（腌制、炖煮、蒸制等待），`cook_time_min` 自动 = 两者之和（向后兼容）。
炒锅冲突判断用实操时间（炖 40min 期间锅是空的）——当年只改了一半，§35c 最终统一为 `wok_minutes()`。
Migration step 13：存量 `active_time_min = cook_time_min`，`idle_time_min = 0`。AI 入库 prompt 要求输出两字段。

### 14. 菜系联动 + 强搭配

`cuisine` 字段 + `pairing_ids` JSON 数组（migration step 14）。推荐器 `_dynamic_boost` 实时重算：同菜系 ×2.5；匹配任一已选菜的
`pairing_ids` 时 +5.0。`_combo_stats` 输出 `dominant_cuisine` → 卡片「🍱 菜系联动」徽章。选菜界面菜系下拉过滤 + 「💡 推荐搭配」
面板一键添加；详情页显示菜系徽章和可点击的搭配卡片。

### 14a. 单菜时间预算过滤

`recommend(max_single_dish_min=)` 过滤总时长（active + idle，wall-clock）超预算的菜；plan.py `number_input` 默认 90，范围 15–300 步进 15。
2026-12-08 起手选列表也按它过滤（§49）。

### 15. PDF 营养 JIT 化 + 跨页备餐控制台

原痛点：打印 PDF 前必须先去营养页点「计算全日营养」，否则 PDF 用过期数据。三层重构：

- `views/nutrition.py`：`compute_fullday_silent()` 纯计算无 UI 副作用；`_do_compute_fullday()` 瘦包装（spinner + 写 state + rerun）
- `get_pdf_nutrition_dict()` JIT 调 silent 计算并转 PDF 格式；`_print_pdf` 删掉 ~60 行双分支估算改为单行调用
- `views/plan.py`「🎛️ 备餐控制台」expander 复用与 nutrition.py **完全相同的 widget key**（`fd_staple_choice`/`fd_fruits`/
  `fd_dinner_addons_txt`…），靠 key 机制跨页双向绑定。跨页镜像的坑见 §25

### 15a. 确认扣减自动保存营养记录

`_section_confirm` 的确认按钮处理器开头先 `compute_fullday_silent()` + `save_daily_log()`，**再**扣库存
（silent compute 读 `plan_rids`，必须在清空前调）。营养保存失败只 warning，不阻断扣减。2026-12-08 起打印也写这条记录（§47）。

### 16. PRD 未涉及的小功能

菜谱库「🗄️ 食材营养库」直跳（`_nav_pending` 跨页跳转机制）；食材库「🔄 同步 local_nutrition.json」把 seed 新写入的条目导入 SQLite
缓存（跳过已缓存的名字）；菜谱库语义搜索 expander（含索引初始化按钮）；全日营养页 AI 建议 expander（3 次/天按日重置）。

### 16a. 购物清单模块 `views/shopping.py`

适配「看超市广告而不是看菜谱买菜」的习惯：多店并排 `text_area`（每行最多 3 店），一行一项，`,` 或双空格分隔备注；
单 JSON blob 存 `user_settings.shopping_list`，textarea 变更即自动保存。跨店分析：总需求 N 项、「📍 覆盖最多」、「🔄 多家店都列入」。
「⚡ AI 解析 WeChat 文本」（`gemini-flash-lite-latest`，无 grounding）拆店拆项后**累加**到现有清单。
采购完成 → 📦 入库：已有食材直接累加/设有货（无 AI），新食材批量传 `views.inventory._ai_parse_inventory()` 分类；
完成后清空该店并 bump textarea 版本计数器。

- **textarea 程序化清空用 per-store 版本计数器**（`shop_text_{store}__v{ver}`，bump 后强制 re-init from `value=`），直接 pop key 不够可靠

### 16b. 食愿之书 `views/wishlist.py`

`user_settings.wishlist` JSON list，每项 `{id, recipe_id, notes, target_date, added_at}`。状态徽章按当前库存实时算 🟢 可做 /
🔴 缺料（列出缺什么），过期日期红色删除线；顶部汇总 + 「缺料汇总」code 块。三处集成：推荐器 `_score(wishlist_ids=)`
今天/过期/无日期的 +5.0（同 pairing 强度；未来日期不参与）；plan.py picker ⭐ 标记；确认扣减后 `remove_by_recipe_ids(rids)` 自动消书。
排序：过期/今天 → 无日期 → 未来。交互重做与自定义心愿见 §23。

### 17. 缓存层 `utils/cache.py`

两处卡顿主因：① `init_database()` 曾每次 rerun 都跑（建表 + 全部 migration 检查）→ `@st.cache_resource` 全进程一次；
② `get_all_recipes()`/`get_all_inventory()`/`get_all_ingredients_grouped()` 零缓存高频全表读 → `@st.cache_data`
（inventory TTL 15s，recipes/ingredients 30s），写操作包装为「写后自动 `.clear()`」。db/ 层保持无 streamlit 依赖，缓存统一放
`utils/cache.py`，视图和推荐器都从这里导入。顺带装 `watchdog` 消除轮询警告。

### 18. 上线：Cloudflare Tunnel + Access + launchd

自建 Mac 常驻而非免费 PaaS：后者的临时磁盘与本地 sentence-transformers 模型 + ChromaDB + 需要持久写入的 SQLite 天生不合。

- 域名 `<your-domain>`，访问 `diet.<your-domain>`。`cloudflared` 装在 `~/.local/bin`（CLT 太旧 brew 编译失败，用 GitHub Releases
  预编译 darwin-amd64），命名 tunnel `diet-manager`（`~/.cloudflared/config.yml`，ingress → `http://localhost:8501`）
- launchd 两个 LaunchAgent：`com.dietmanager.streamlit`（`streamlit run app.py --server.headless true --server.port 8501
  --server.address 127.0.0.1 --server.fileWatcherType none`）和 `com.dietmanager.cloudflared`，`RunAtLoad` + `KeepAlive`。
  改代码后 `launchctl kickstart -k gui/$(id -u)/com.dietmanager.streamlit` 才生效
- **`--server.address 127.0.0.1` 是安全要求**：Streamlit 默认绑 `*:8501`，同一 WiFi 任何设备都能直连绕过 Cloudflare Access，
  而应用层密码门已关。cloudflared 从本机 localhost 连，回环绑定不影响访问。实测局域网连接被拒、域名正常
- 认证：Cloudflare Access One-Time PIN（邮箱验证码），Policy 白名单两个家庭成员邮箱，Session 30 天。坑：Application Domain 的
  Subdomain 字段只填 `diet`（填完整域名会被拼成 `diet.<your-domain>.<your-domain>`）；Authentication 关掉 "Accept all identity
  providers" 只勾 One-Time PIN
- `.env` 的 `APP_ACCESS_PASSWORD` 置空即跳过应用层密码，`_check_password()` 代码保留作兜底；主题 `.streamlit/config.toml`（暖橘/奶油白）

### 19. 手机端适配

`initial_sidebar_state="auto"`；`app.py` 注入 `@media (max-width: 640px)` CSS：触控目标放大、`input/textarea/select` 字号锁 16px
（防 iOS 聚焦缩放）、`h1`~`h4` 按层级缩放 + `word-break: keep-all`（防「今夜のおすすめ」假名连写被拆行）；宽表格 `overflow-x: auto`。

- **坑**：`st.columns()` 在 ≤640px 强制纵向堆叠，调列宽无效。同一行不换行的紧凑列表用
  `st.container(horizontal=True, horizontal_alignment="distribute")`（Streamlit 1.50，真 flexbox，`distribute` ≈ `space-between`），
  见 `views/wishlist.py`

### 20. 🍽️ 今夜のおすすめ `views/tonight.py`

家人只读视图（走 Access 邮箱验证码即可），默认首页（`app.py` `PAGES` 第一项）。数据来自 `views/plan.py` **手动**发布的
`user_settings.today_menu`（JSON blob 含日期戳，`get_today_menu()` 跨天失效）——刻意不实时同步，避免家人看到选菜反复横跳。

- 2026-08-10 起发布与扣减合并为一个「📢 发布菜单并扣减库存」：点击**立即发布**，随后展开份数微调；「← 取消扣减」只回退扣减，菜单不撤
- **营养口径必须与 nutrition.py 一致**：晚餐 = (菜肴 + 占位菜 + 临时加菜) ÷ 2 + 主食（主食按每人份记，不 ÷2）。初版漏主食和加菜
  低了 27%。`publish_today_menu()` 发布时把 `staple_ings`/`addon_ings` 从 `fd_*` 快照进 blob（不在渲染时读 session state），
  家人看到的数字不随事后改控制台漂移；老格式 blob 有兜底

### 21. 喵喵亭品牌化

项目/UI 主题改为「喵喵亭」（域名谐音）。吉祥物喵喵实为博美犬，🐾/喵语气词纯走可爱风。
素材 `assets/mimi/`（**已加入 `.gitignore`**）：`favicon.png`、`avatar.jpg`、`hero_tonight.jpg`、`pool_*.jpg`（10 张）。
侧边栏头像用 `st.container` + base64 内联 `<img>` 圆形裁切（`.mimi-avatar-wrap` 固定 `box-sizing: content-box` + `overflow: hidden`）。
「今日份喵喵」按**日期哈希**选图（同一天同一张，次日换；不用 `random`）。`_mimi_asset()`/`_mimi_img_tag()` 素材缺失时降级
（favicon 退回 🐈），裸克隆也能跑。

### 22. 今日规划确认后保留菜单，按菜追踪扣减（结论）

确认扣减后 `plan_rids`/`plan_ph` 不清空（否则没法再打印/发布）。「整单是否完成」不能用一个 bool（确认后再加一道菜永远扣不了），
改为 `plan_deducted`（list[str]）记录今天已扣的 recipe ID，`pending = rids - deducted`：

- `pending` 非空 → 确认按钮「新增了 N 道菜，确认并扣减」，`_compute_deductions`/`mark_cooked`/消书只作用于 pending
- `pending` 空且 `deducted` 非空 → 「已确认」面板 + 「🆕 开始新一轮规划」；判空用 `if not rids and not deducted`（只判 `rids` 会卡死）
- **跨午夜 `_init` 整体重置** `_RIDS`/`_PH`/`_CONFIRM`：只清 `plan_deducted` 会让昨晚菜单被二次扣减、`mark_cooked` 重打时间戳、
  且 `save_daily_log(今天, 昨天的 rids)` 覆盖今天的营养记录
- **`plan_deducted` 从 DB 补种**（`_cooked_today()`，`date(last_cooked)=今天`）：刷新/第二个标签页/重启都会让 session state 归零，
  而扣减是永久写入；`mark_cooked` 和扣减在同一 handler，`last_cooked` 是可靠凭据
- 已扣的菜显示 `✓ 已扣库存`；分批确认时已确认菜品的主料算 `covered`，后续批次默认 0 并标「今天已扣过」，使分批与一次性确认结果一致
  （扣减按食材去重，确认按菜品，粒度不同）
- 纯「✏️ 临时占位菜」也能确认：`plan_ph` 并入 dinner_ings（÷2），`plan_ph_done` 存签名判断是否已记录
- `_start_new_round()` 清 `plan_deduct_*` widget key 和 `plan_ph_raw`，**不清 `plan_deducted`**；撤回家人菜单只在已发布的正是本单时才撤
- 防厌倦提示跳过 `deducted` 中的菜；确认结果存 `plan_confirm_msg` 由下一次 render 显示（`st.rerun()` 会丢当前 run 输出）
- 「🥕 仅显示可做的晚餐」默认开启

### 23. 食愿之书交互重做 + 自定义心愿（结论）

`multiselect` 在手机上体验差 → 两段式：暂存区（可移除、统一填日期/备注）+ 可折叠浏览列表
（`st.container(horizontal=True, horizontal_alignment="distribute")`）。自定义心愿（菜谱库未收录）：暂存里 `"custom:"` 前缀，
写入时 `recipe_id: None` + `custom_name`；下游 `get_active_wishlist_recipe_ids()`、`_summary_metrics()`、plan.py `wishlist_rids`、
`_list_view()` 都加了 `recipe_id` 为空的跳过。

四个别改回去的坑：① 暂存移除按钮 key 用**列表下标**不用内容（同名自定义输两次触发 `StreamlitDuplicateElementKey`，整页从那行起停止渲染），
加入前先查重；② 自定义条目按 `custom_name` 单独去重；③ 保存结果存 `wish_stage_msg` 下一轮显示，浏览列表把已在书中的标灰「已在书中」+ 禁用 ＋；
④ 「＋ 记下」不用 `disabled=not text.strip()`（输入要失焦 rerun 才到服务端，第一次点击总落在禁用态被吞），改在 handler 里校验。

局限：自定义条目无食材清单，不参与推荐加权与确认后自动消书；正式录入菜谱后要手动换成真菜谱条目。

### 24. iCloud 自动备份

**已废弃（2026-08）**：iCloud 账号层 `ManagedAccountRestricted`，备份改走 git，见 §31；`scripts/backup_to_icloud.py` 仍是 launchd
（`com.dietmanager.backup`，每天 03:00）的入口，内部顺带调 `backup_to_git`。

### 25. 缓存层与 widget 状态的两类静默陷阱

- **`st.number_input(value=..., key=固定key)` + 「不同就写回」会回滚别处的写入**：key 已存在时 Streamlit 忽略 `value=`，控件返回自己持有的旧值，
  `if new_qty != qty: set_quantity()` 反而把旧值写回 DB。实测：库存 3 份 → 规划页扣成 2 → 库存页随便点一下 → 回到 3，而 `plan_deducted`
  认为已扣。修法：DB 值编进 key（`edit_{id}_{qty}`），值一变就重建控件。**所有「读 DB → 渲染 widget → 不同就写回」都要这样**
- **widget key 会被 Streamlit 回收**：某次 run 没渲染它就被删。备餐控制台 `fd_*` 在今日规划 ↔ 营养分析互跳没事，但**途经任意第三个页面
  （库存/菜谱库…）就清零**且无提示，确认扣减时 `compute_fullday_silent()` 读到空值。现用 `restore_fd_state()`/`remember_fd_state()`
  （`views/nutrition.py`）镜像到普通 key，渲染前恢复、渲染后记录
- 菜谱写操作（create/update/delete/mark_cooked）统一走 `utils/cache.py` 的自动失效包装，**不要从 `db.recipes` 直接导入这四个函数**
- AI 批量录入同名食材：`existing` 快照写入后同步更新、新建后登记进 `existing`（否则 3+3+2 得 5 且建两条）

### 26. 营养目标个人化：热量 / 供能比例 / 补剂（⚙️ 设置）

- `target_kcal_per_day`（现 **1700**）曾是死设置，所有 DRI 条都在比 `_DRI` 写死的 2000。现 `get_kcal_target()` → `_dri()` 统一分发
  （营养面板 / 7 日热力图 / AI 建议三处共用）
- 只改热量会让各条 DRI 互相打架（FDA 标签值预设 2000 kcal：1700 下碳水 300g 永远达不了标）；各自按固定比例缩放也不行（标签假设蛋白只占 10%）。
  最终三大营养素**统一由供能比例推导**（`get_macro_split()`，存 `macro_pct_*`，构造上合计必为 100%）：蛋白 25% / 脂肪 30% / 碳水 45%
  （AMDR 内），设置页可调，合计 ≠100% 不让保存
- 蛋白质曾有两套目标（判定行用「体重×系数」全日值比一顿晚餐，进度条用能量占比），同屏矛盾。2026-08-10 补完：`_DINNER_PROTEIN_SHARE`、
  `_protein_target()` 都定义在 `views/nutrition.py`，plan.py import 同一函数；晚餐目标 = 全日 × 35–45%（当前 37.2–47.8 g/人）
- 每日补剂 `get_supplements()`/`daily_supplements`（维D/钙/铁）自动加进全日合计，否则维D 条永远红、失去预警意义

### 27. 脂肪细分（饱和 / 单不饱和 / 多不饱和）

Migration step 15 加 `satfat/monofat/polyfat_per_100g`，贯通 USDA 抓取（营养素 ID 1258/1292/1293）、缓存读写、AI 录入、手动修正表单、
缓存库表格、营养面板、历史热力图。

- **缺数据保持 NULL 而不是 0**：界面靠「是否 NULL」判断有无细分数据；`MealNutrition.fat_detailed` 记录「有细分数据的那部分脂肪克数」，
  据此显示覆盖率——否则「饱和 0.3g」出现在 22g 脂肪旁会被当成真实比例
- 饱和脂肪按**上限**判色（像钠），上限 = 热量目标 × 10% ÷ 9（AHA）
- 回填两条路：`scripts/backfill_fat_detail.py` 按 USDA ID（**只覆盖 37 条**——`usda_food_id` 里 614 条是 `local_` 前缀，不是真 FDC ID）；
  `scripts/ai_fill_fat_detail.py` 按脂肪贡献量排序用 Gemini 补，前 46 种把加权覆盖率 16% → 83%

### 28. 默认早午餐拆掉硬编码字典，改走营养引擎

`_BFST_BASE`/`_LUNCH_BASE` 估算字典宏量尚可（早餐 580 vs 596）但微量离谱：维A 低估 **10.7 倍**、镁 3.4 倍（南瓜/红薯的 β-胡萝卜素、
火麻仁的镁没算进去）。**这是「维A/镁常年 🔴」的主因。** 改为 `_BFST_INGS`/`_LUNCH_INGS` 真实食材清单走 `calc_nutrition_with_breakdown()`，
补录 9 种缺失配料。**任何预先算好的营养数字都会悄悄失真，能走引擎就别写死。**

- 2026-08-10：早餐第二块茎改为轮换三种（白芯红薯 / 夏威夷紫薯 / 山药）各 13g——**任何单日都是错的，整周是对的**，用户定的取舍。
  三种都不含 β-胡萝卜素，原 `红薯 709 µg/100g` 每天虚记约 280 µg 维A（早+午 从 94% DRI 降到 83%，是本来就没吃进嘴的部分）
- ⚠️ `紫薯`、`白芯红薯` 维A 为 NULL，**别填 0 也别抄红薯**：紫薯那条是 seed 脚本整条抄的橙肉红薯（vitA 709 全部相同）；`白芯红薯` 从 `红薯`
  复制后清空 vita 建的；`红薯` 条目保留橙肉数据给以后做菜用
- 维A 实际来源（早+午 662 µg）：牛奶 450g **46%** > 南瓜 40g 23% > 鸡蛋 60g 19%——强化牛奶靠体量赢。改早午餐配方前先看构成表，别凭密度直觉

### 29. 营养数据体检 + 微量营养素回填

🗄️ 食材库顶部「🩺 营养数据体检」报两类**静默失效**：① 缓存和 local json 都没有 → 计算时整个食材被忽略；② 缓存有但热量/蛋白/脂肪/碳水全 0
**且钠也为 0** → 按 0 计入。判据必须带「钠也为 0」，否则盐、小苏打误报；**不能因 local json 有数据就不报**——缓存是 tier 1 会 shadow 它
（「牛排」坑）。按被几道菜使用排序，默认隐藏水类和 `步骤1`/`详见步骤` 噪音。
`scripts/ai_fill_micronutrients.py` 按用量排序回填，维A/镁/锌加权覆盖率 ~50% → ~86%。

### 30. 其它交互改进

- 推荐区每道菜 ＋ 按钮，可跨两个套餐挑菜；widget key **必须带套餐序号**（同一菜可能同时出现在两个套餐，撞 key 整页停止渲染）
- `ingredient_fix_form`：食材明细下方直接改营养，下拉只列当前明细的食材。缓存库 `data_editor` 虚拟滚动，Chrome Ctrl+F 搜不到，补了名称筛选框
- 水果 `multiselect(accept_new_options=True)` + `user_settings.custom_fruits` 持久化（只靠 `accept_new_options` 只能维持当前会话）
- 食用油统一为牛油果油：改**数据层**不改菜谱——8 个泛称（油/食用油/烹饪油/热油/炸油/无味油/植物油/牛油果油）的值换成牛油果油；
  橄榄油/芝麻油/猪油/黄油等有特定风味用途的不动
- 历史 DRI 热力图 9 → 15 项（钾/维D/维A/镁/锌白存了几个月）；老记录缺字段显示「—」不是 0%

### 31. 备份：GitHub 私有仓库 `diet-manager-data`（`scripts/backup_to_git.py`）

iCloud 链路是账号层问题（CloudKit `Code=20 ManagedAccountRestricted`，家庭共享账号查不到配额）治不好。改推**文本 SQL dump**：
二进制 .db 一年涨 ~133MB，文本每天只增几 KB、一年约 5–10MB，还能在网页看 diff。

- **DB 必须用 sqlite3 在线备份 API `Connection.backup()` 取一致快照，不能 `shutil.copy2`**：WAL 模式下已提交事务可能还在 `diet.db-wal`
  没合并进主文件，直接 copy 会**静默丢数据**（实测过，恢复时才发现）。backup API 自己处理加锁和 WAL
- 不备份 `data/chroma/`（语义索引，可用 `build_recipe_embeddings.py` 重建的派生数据）
- **没有独立 LaunchAgent**：macOS Ventura 后台项目审批会拦新 agent（`posix_spawn` → `Operation not permitted`，exit 78），
  并进已获批的 `com.dietmanager.backup`（`StartCalendarInterval` 每天 03:00），一个任务干两件事
- 任一目标失败 `osascript display notification` 弹 macOS 横幅（§49）；`logs/backup.log` 有记录。恢复方法见数据仓库 README

### 32. Gemini 模型可用性（2026-08 实测）

`gemini-2.0-flash` 免费额度被收回，API 返回 `limit: 0`（彻底不可用）。可用：`gemini-flash-lite-latest` ✅、`gemini-2.5-flash` ✅、
`gemini-flash-latest` ✅；`gemini-2.5-flash-lite` 404。App 内 AI 功能（AI 入库/AI 录入/库存解析/购物清单解析）用 `gemini-flash-lite-latest`，
营养顾问用 `gemini-2.5-flash`（25 RPD + 应用层 3 次/天）。新写脚本别再用 2.0-flash。

### 33. 第一轮冷审查：克重口径统一 + 三处静默算错（2026-08）

**a. 「调料摄入比例」三代实现只留最后一代**

| 代 | 载体 | 处置 |
|---|---|---|
| 一代 | `user_settings.condiment_intake_ratio`（全局 25% 滑块） | migration 16 删除，不再种 |
| 二代 | `ingredients.intake_ratio`（per-食材） | 列保留，migration 16 归一为 1.0，**代码不读不写** |
| 三代 | `recipes.condiment_ratio`（per-菜） | 当前唯一在用 |

二代曾复活：AI 入库 prompt 照 `ingredients` 表列清单写输出格式，把废弃列抄进了 JSON schema，Gemini 把同一个 0.9 同时写进两处，
plan.py/tonight.py 早就存在的 `base_ratio * cond_r` 立刻双重打折（0.81），nutrition.py 只乘一次 → **规划页钠与 `daily_logs` 差 10%**。
**教训：废弃字段要删列 + 删乘法 + 记文档一起做。** 2026-08-10 又应验一次：`scripts/seed_recipes.py` 食材元组第 4 位一直往废弃列写
35 处 `0.25` 和 5 处 `0.5`，现恒写 1.0 并标 RETIRED。

**b. 唯一克重口径入口 `recipe_ings_for_two()`**（`views/nutrition.py`）：

```
每人摄入 = amount × serving_ratio × (condiment_ratio if 调料 else 1) ÷ 2
```

原 plan.py / tonight.py / nutrition.py 两 tab 四份实现三种算法；「🍽️ 菜谱营养计算」tab 曾完全没乘 `serving_ratio`（差 2.9 倍）。
**以后新页面算营养直接用它。**

**c. NULL 语义**：tier-2 分支曾逐字段手写漏 `vitd/vita/magnesium/zinc`，并把残缺写进 tier-1 缓存（缓存 shadow json，丢失**永久**，
同步按钮也救不回）。现两处共用 `_NUTRIENT_KEYS`。USDA 命中但 `kcal is None` 不再写缓存（否则全 0 行"查到了"却贡献 0）。
存量 70 条用 `scripts/repair_local_cache_micros.py` 修（只填 NULL 不覆盖）。

**d. AI 报错被 `st.rerun()` 吞**：`views/inventory.py`、`views/recipes.py` 改为存 session_state 下一轮显示并自动展开 expander
（与 `ai_nutr_error` 同款）。

**e.** `compute_fullday_silent()` 把 `fruits`/`fruit_g` 一并返回，保存用返回值不重读 widget（否则算完再改水果会对不上）。

### 34. 库存「每份克重」从无入口到逐项可设（2026-08）

`portion_weight_g` 曾无任何 UI 可改，值取决于创建路径：手动「➕ 添加」200g（吃 `add_item()` 默认）、AI/购物清单 500/300g、
顶部 metric 按 500/300 算 → 叶菜 36 项里 35 项是 200g，**天数估算系统性高估 2.5 倍**（蛋白 1.5 倍）。

- `_PORTION_DEFAULT_G` 单一常量 + `default_portion_g()`，三处调用点统一
- 添加表单加「每份克重」输入，按分类预填；「⚖️ 每份克重」expander（叶菜/蛋白各一）逐项调，key 带当前值（§25）
- metric 改 `Σ(份数 × 该项 portion_weight_g)`
- 存量**不批量归一**：一份多重因食材而异（一根黄瓜 vs 一斤青菜）

同批：`_bar()` 🚨 分支原不可达（`>0.65` 先匹配），改先判 `>1.0`；`add_item()` 按份条目 `unit` 写 `'份'`；`_fetch_usda()` except 补
`ValueError`（USDA 返回 HTML 时 `.json()` 抛异常打崩页面）；购物清单入库对 AI `category` 白名单校验（越界值没有 tab 渲染，买了等于没买）；
删 `db/daily_log.py` 的 `_BFST_DEFAULTS`/`_LUNCH_DEFAULTS` 死代码（105 行，正是 §28 那组错误估算值）。

### 35. 第二轮冷审查：推荐器 / 食愿之书 / 购物清单（2026-08）

**a. 添加超市抛异常**：`text_input` 建好后再给同一 key 赋值清空 → `SessionState.__setitem__` 守卫抛（AppTest 复现），而 `_save` 已执行
（"红框报错但店建好了"）。改 version counter（`shop_new_store__v{ver}`，bump 的是普通 key）。**`__delitem__` 没有这个守卫**，
`st.session_state.pop()` 安全，别照着改成赋值。

**b. `utils/inventory_state.py`**：「这个食材有货吗」曾三份实现，推荐器那份 `(q is None) or (q > 0)` 把布尔项（`quantity` 恒 NULL）
不管 `in_stock` 一律判有货——推荐器和「仅显示可做的菜」对同一道菜给出相反答案。现 `is_available()`/`available_names()`/
`HIGH_STOCK_PORTIONS`（统一为 4，原推荐器 5 库存页 4）四处共用。`_score` 的 `high_stock` 加权补 +3.0 封顶。

**c. 炖菜不算占锅**：`_recipe_flags()` 用 `cook_time_min`，`_validate()`/`_wok_violations()` 用 `active_time_min`，同一规则两半矛盾。
统一走 `wok_minutes()`（只看实操）。§13 当年只改了一半。

**d. 入库失败重试重复累加**：`_commit_to_inventory()` 原先累加已有食材再调 AI，AI 失败前半段已写入。现分类先做，成功才写。

**e. 其它**：「🗑️ 清空全部」二次确认标记改为读取即清除、只对下一次 run 有效；`buys` 同名项累加而非覆盖；删店延后到全部读完再 `_save`；
AI 解析建店按 casefold 归并。

### 36. 只扫「一级食材」的微量营养素回填（2026-08）

按菜谱累计克重加权，主料占 62%，补齐主料后总覆盖率可达 92–96%，所以不做仪表盘、只补主料。`scripts/ai_fill_micronutrients.py` 三处改动：

**a. prompt 区分「确实不含 → 0」与「无法确定 → null」**：旧 prompt 两者都填 null，而缺口里绝大部分是蔬菜的维D（番茄维D 真的是 0），
结果**一条都补不进**。UI 靠这个区分「确实没吃到」和「没有数据」。

**b. 默认只补主料**（flag 叫 `--all-ingredients`，加上才连调料；没有 `--mains-only`）：调料经 condiment_ratio 折扣后摄入占比小，配额不划算。

**c. 噪音过滤**：「配菜」「食材」「步骤1」不再消耗配额。

结果（前值取自备份快照）：维A 86.3 → 92.1%、维D 62.8 → 88.7%、镁 85.0 → 90.8%、锌 84.5 → 90.9%。

顺带修三条热量级 USDA 错配：胡萝卜 341 → 41（Carrot, dehydrated → FDC 170393，影响 11 道菜，「手抓饭」单道多算 1200 kcal）、
红枣干 79 → 281（FDC 168152）、干辣椒 40 → 281（FDC 169396）；翻译 `carrot` → `carrots raw`。干裙带菜可疑但查不到更好的值就不动。

**坑（重要）**：我曾把 `force_refresh` 改成连 `local_nutrition.json` 一起跳过，番茄立刻刷成 Tomato powder（302 kcal vs 18）。
**`local_nutrition.json` 正是凌驾于 USDA 之上的人工修正层**，绕过它等于作废所有人工修正。已回退：force_refresh 只跳过 SQLite 缓存，
要改人工校正过的食材请用「🗄️ 食材库」。

### 37. 「近7日分析」名不副实 + 单日详情页（2026-08）

**a. `logs[:7]` 是「最近 7 条记录」不是「近 7 日」**：实测 7 条跨 89 天。改为最近 7 自然日内的记录，标题注明「X 天里有 N 天记录」；
平均值分母仍是**有记录的天数**（否则算的是"多久忘记保存一次"），指标名改「每次记录平均食材」。顶部表改「最近 N 次记录，跨 X 天」。

**b. 新增「📖 单日详情」**：当天餐次构成、DRI 条、某营养素来自哪些食材（`_log_meal_sources` + `_attribute_nutrient`）。
`get_recent_logs_full()` 原没 SELECT `breakfast`/`lunch`/`dinner_recipe_ids`/`dinner_staple`/`dinner_placeholder`，已补；
缺 blob 时跳过而不是 fallback 成默认早餐（否则给跳过早餐的日子凭空补一顿）。还原口径校验：2026-08-07 逐食材合计与记录值完全一致；
差异 >5% 时提示「明细是用现在的食材库重算的」。

**c.** 用它查出当天饱和脂肪牛奶占 51%（引出 §38）。

### 38. 「牛奶」是全脂 + 脂肪细分自相矛盾（2026-08）

**a. `牛奶` 存的是 `Milk, whole, 3.25%`，实际喝的是 2% 超滤**（说明文字早写着"2% 超滤"，但食材名只是「牛奶」）。按标签（每 240ml）重录，
ml:g 按 1:1 ÷2.4（密度差 3% 在噪音内）：

| 每 100 | 全脂（旧） | 2%超滤（新） |
|---|---|---|
| 热量 | 61 | 54.2 |
| 蛋白质 | 3.15 | **5.42** |
| 总脂肪 | 3.27 | 2.50 |
| 饱和脂肪 | 1.90 | **1.25** |
| 钙 | 280 | 178.8 |
| 维D | 0.10 | **1.25** |

超滤奶蛋白高 ~50%、糖低一半，**不能只改脂肪**。单/多不饱和标签没给 → NULL。`local_nutrition.json` 一并改，否则清缓存退回全脂。

**b. 细分之和 > 总脂肪**（淡奶油、五花肉/猪梅肉、猪颈肉、肥牛、牛肋排）：细分与总脂来自不同 USDA 条目（`ai_fill_fat_detail.py` 按名字查，
不校验同源）。按各自 `en_name` 整条重取，4-9-4 反推对得上。**改这类数据要整条覆盖，不要只改关心的字段**——只改脂肪曾把猪颈肉变成
「259 kcal + 12.4g 脂肪」。

**c. `淀粉` 488 → 381 kcal**：翻译缺失，`corn start` 匹配到无麸质面包卷。补 `淀粉/玉米淀粉 → cornstarch`。

**d. 不可靠判据，别再用**：「4×蛋白 + 9×脂肪 + 4×碳水 ≈ 热量」批量扫出 69 条，绝大多数误报（清酒的酒精、八角的膳食纤维、泡打粉的矿物质）。
只做单条复核。

**e.** 单日详情 `_ATTRIB_CHOICES` 加单/多不饱和，`_BAR_SKIP` 让它们只参与归因、不画 DRI 条。

### 39. 上限型营养素的判色被当成目标型（2026-08）

用户问「饱和脂肪 73% 是黄色，难道要吃到 100%？」——UI 的错。三处成因：`_bar` 的 ⚠️ 阈值 65% 来自「晚餐单顿钠」语境；上限型低于阈值时
返回空字符串没有 ✅；图例只提了钠。

修：上限型判色 **✅ <85% · 🟡 85–99%（接近上限）· 🔴 ≥100%**；`_bar(warn_at=)` 默认 0.85（全日），`_results` 的晚餐钠仍传 0.65；
列名/标签加 `↓`（`饱和脂肪 ↓`、`钠 ↓`），文案改 `% 上限`；图例从 `_HISTORY_DRI` 自动生成。2026-08-10 补 `_render_fat_breakdown`
（同一页另一处旧阈值 + 空字符串）对齐三档。

**教训**：同一个 `warn_over` 布尔量用在「单顿 vs 全日」两种语境，阈值只有一个。加参数时问一句"默认值在所有调用点都成立吗"。

### 40. 单日详情：餐次标签 + 补记/修改任意一天（2026-08）

**a.** 餐次标签改为每餐一行列出实际食材并区分常规/自定义（原「🌅 早餐 · 🕛 午餐 · 🍎 水果」毫无信息量）。

**b. `compute_fullday(**explicit)`** 承载全部算术，`compute_fullday_silent()` 退化为「读 session state → 调它」的适配器，
单日详情编辑器不必再抄一份口径。回归：重算 2026-08-07 蛋白 123.3g、饱和 13.7g，与归因完全一致。

**c. 「✏️ 修改这天 / ➕ 补记某一天」**：`save_daily_log` 的日期不再硬编码 `now()`。**刻意不做进「🌅 全日营养」页**——那是「今天的控制台」，
再加日期维度会让已出过多次问题的状态机多担一层。编辑器每个控件 key 带日期（`ed_{iso}_bf_mode`），不碰 `fd_*`/`plan_rids`。
自定义早午餐预填常规清单。保存 = 用**当前**食材库重算 + 覆盖那天。

**d.** 确认扣减检测到当天已有记录时提示「营养记录已更新（覆盖今日原有记录）」。

**e. 外食**：晚餐「临时加菜」÷2，外食填「牛肉面 500g」只记 250g。现拆两栏——① 两人共用的临时加菜（填总克数，÷2）
② 🍽️ 外食 / 只有我吃的（不 ÷2，`solo_ings`，与 `staple_ings` 同级）。全日营养控制台同加一栏；`fd_dinner_solo_txt` 纳入 `_FD_KEYS`。
验证：500g 米饭 ① 325 kcal ② 650 kcal。

### 41. 已知但暂不处理

已并入 `CLAUDE.md`「已知问题」（`calc_nutrition()` 的 `intake_ratio` 入参与废弃列同名、微量营养素无覆盖率指标）。

### 42. 第三轮冷审查：启动时自毁的 migration、写入脚本、外食贯通（2026-08）

**a. migration 里无守卫的 UPDATE 业务数据**：step 7 `SET condiment_ratio=1.0 WHERE condiment_ratio=0.25` 每次启动把用户选的 25%
打回 100%（库里 0.2/0.3/0.15 各若干，**唯独 0.25 是 0 条**）→ 已删；step 3 方向反了（`份→g`，让 §34 的修复从未生效）→ 改为 `→'份'`。
**教训：migration 里 UPDATE 业务数据要问「这个值用户会不会自己选」；一次性清洗写完就删。**
仍剩三条无守卫但自限于目标值的：step 3（`unit→'份'`）、step 10（`staple_veg→other`）、step 16（`intake_ratio→1.0` + 删 `condiment_intake_ratio`）。

**编号坑**：最大编号 **17**；**7 已空缺**（实际 16 步）；物理顺序 ≠ 编号（10 在 14 后、5 在 10 后、6 在 15 后），且 **step 6 的守卫用的是
step 9 循环遗留的 `cols`**，挪顺序就坏。文档未记录的三步：step 2（`recipes.category` 字符串 → JSON array）、step 5（`nutrition_cache` 加
vitd/vita/magnesium/zinc）、step 6（`recipes.steps`）。

**b. AI 入库 prompt 的荤素词表**曾输出 `荤/素/荤素`，系统认 `纯蛋白/半蛋白半素/纯素`，这类值进不了 `cat_pools_hot` 任何桶。已对齐。
连带：编辑菜谱不再静默删不认识的分类（存 `rf_cat_other` 原样带回 + 「🧹 清除旧分类」按钮）。

**c. 两层漂移**：§36/§38 修错配只改了缓存（淀粉 json 仍 488，胡萝卜 json 没条目），清一次缓存就退回。"json 一并改"的纪律只在牛奶那次执行了。
根治：`utils/nutrition_lookup.upsert_local_entry()`，食材库两个人工修正入口（`ingredient_fix_form`、缓存库 `data_editor`）同时写两层
（`views/nutrition._mirror_to_local`）。存量用 `scripts/repair_curated_drift.py`（幂等）。同批修最后一条细分 > 总脂：茄子 0.497 → 0.126（FDC 169228）。

**d. 空壳守卫**：tier 3 有 `kcal is None → None`，但写入方和 tier 2 没有，66 条全 null 条目（含筋头巴脑、鸡脆骨、腊肉）永久遮蔽 USDA。
三条写入路径都补（`--manual-update` 2026-08-10 补，它原本也不走 `_is_protected`），命中 `sys.exit(1)`。存量由 🩺 体检列出。

**e. `--force` 保护**：`seed_nutrition_ai.py` 整条替换不看 source，27 条 `manual_verified`/`product_label` 都在射程内。现受保护，
覆盖需显式 `--overwrite-manual`。

**f. `clean_recipes_ai.py`**（现已删除，教训见 §1）：category 裸字符串抹掉形态维度 → 永久退出晚餐推荐；`uses_wok` 硬编码 0；只写 `cook_time_min`；
难度「困难」vs 系统「繁琐」（校验永不触发）；无过滤一跑全量。

**g. 「✏️ 修改这天」曾抹掉加菜/外食**：`save_daily_log()` 没这两个参数，只以名字进 `ingredients_snapshot`，编辑器硬编码 `value=""`，
"改一下水果"就永久减掉那天的加菜热量。现带克重存进 `dinner_placeholder` blob（复用列无 migration），编辑器预填、单日详情可还原。

**h. 未知食材静默按 0 计**，而外食天生全是未知食材（「牛肉面 500 g」整顿 0 kcal 无提示）。`compute_fullday()` 现收集并返回 `missing`，
全日营养页 / 单日详情保存 / 确认扣减三处报；`_unparsed_lines()` 列出读不出的行（`牛肉面 一大碗`、`牛肉面500g` 少空格）。

**i. 外食贯通**：备餐控制台补 `fd_dinner_solo_txt`，「📋 各餐明细」补外食行。

**j. seed 脚本按克数写份数**（"600 份西兰花"）：`seed_recipes.py` `DEMO_INVENTORY` 按 `portion_weight_g` 折算，`seed_missing_inventory.py` 写 1 份。

**k.** 删除菜谱调 `_sem_delete` 清 ChromaDB（原 import 了从未调用）。

**l. 应用层鉴权是死的**：`APP_ACCESS_PASSWORD` 空 → 无条件放行；应用不验 `Cf-Access-Jwt-Assertion`，Access 被停用或域名配错时 tunnel 照常转发。
新增**可选**校验：`.env` 填 `CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_AUD` 即按 Cloudflare 公钥验签名/aud/exp（**只检查 header 存在没用**——
Access 关掉后边缘不再覆盖客户端自带的头）。依赖 `pyjwt[crypto]`。两者留空则跳过（当前状态，侧边栏提示已按用户要求移除）。
副作用：开启后 `127.0.0.1:8501` 本机直连和 AppTest 会被拒。

### 43. `data_quality` 退役（migration 17，真删列）

**已从 `recipes` 删除，不要加回。** 手工标签（`complete/needs_review/estimated`）没有任何计算读它；唯一消费者 `seed_missing_inventory.py`
比的 `"mock"` 根本不在 UI 词表里。AI 入库硬编码 `needs_review`、清除是手动 → **自动置位、手动清除的字段必然趋向全是默认值**：
退役时 260 complete / 2 needs_review（且标错，克重全齐）/ 0 estimated。它想表达的东西现在是**测量**出来的（🩺 体检 + `compute_fullday()`
的 `missing`）。真 DROP 而非留列：`intake_ratio` 留列的结果是被 prompt 捡回（§33a）。本机 sqlite 3.49 支持 `DROP COLUMN`；
schema、`db/recipes.py`、`get_all_recipes()` 参数、`utils/cache.py` 签名、菜谱库筛选/徽章/详情（7 列→6 列）/表单、两个 seed 脚本一并清除。

### 44. 算术口径回归测试 `tests/test_nutrition_math.py`

三轮审查里**每个 bug 同一个形状**：不抛异常、只算错数、几个月后才发现；根因反复是一条规则复制多处后漂移：

| 漂移的规则 | 曾有几份 | 收敛到 |
|---|---|---|
| 克重转换 | 3 | `recipe_ings_for_two()` |
| 库存可用性 | 3 | `is_available()` |
| 调料摄入比例 | 3 代 | `recipes.condiment_ratio` |
| 占锅判定 | 2 处矛盾 | `wok_minutes()` |

测试钉住这些函数：stdlib `unittest`，完全 hermetic（stub 营养查询，不碰 `data/diet.db`、不写缓存、不联网——往生产缓存写东西正是要防的污染）。

Mutation 验证：9 个历史 bug 逐个注入 `git checkout-index` 副本，9/9 变红。**先确认基线绿、且跑的是自己的测试**——第一次因 `tests/`
未提交没被导出，`unittest discover` 从 site-packages 捞到第三方测试，每个 mutation 都假阳性"被抓到"。

### 45. 库存页搜索框：先查有没有，没有就地加（2026-08-11）

痛点「检索之后所有东西都 unfold 了」的根因是这页**没有搜索框**：只能 Chrome Ctrl+F，而 Streamlit 把五个 tab 全渲染进 DOM（CSS 隐藏），
expander 是 `<details>`，一搜五个 tab 的匹配块全展开；命中还可能在没打开的 tab 里；添加入口在 36 项列表之后。

`_quick_find()`（tabs 上方）跨五类子串匹配：命中 → 显示「在 🥬 叶菜/时令 · 3 份 · 🔴易坏」，按份的就地 ±、布尔的就地切换；
未命中 → 当场添加表单（名字预填，选调味/干货/其他时份数/克重字段收起）。添加后**不清搜索词**，同一 rerun 变为命中态即确认。
刻意**不用 `st.form`**（分类选择要能重绘字段）；加减用按钮不用 `number_input`（绕开 §25 写回陷阱）。
副产品：暴露了「洋葱」在 `other` 和 `leafy_veg` 各一条的跨 tab 重复。

### 46. 虾类口径统一：称重的是带壳还是虾肉（2026-08-22）

北极虾按 `USDA 175180 shrimp, cooked`（纯虾肉）计，实际称的是带壳带头整只，蛋白虚高一倍多。根因是七个名字
（`虾/白虾/鲜虾/带头虾/有头虾/虾仁/北极虾`）各自被 USDA 匹配到三种口径（纯虾肉 85/20.1、保水 71/13.6、熟虾 99/24）。

现在只有两个口径，两层都写、`source=manual_verified`（受 `--force` 保护）：

| 名字 | 口径 | kcal | 蛋白 |
|---|---|---|---|
| `虾仁` | 去壳虾肉，称重即可食部 | 85.0 | 20.1 |
| `有头虾` | **带壳带头整虾称重** × 55% 可食部 | 46.8 | 11.1 |
| `北极虾` | 带壳带头 × 45%（小虾头占比大，用户定）；预煮，基准 175180 | 44.6 | 10.8 |

基准 USDA 175179 (SR Legacy NDB 15270) raw；维D/维A 该条目没有，借自 174210；纤维/维C 填 **0（确实不含）** 不是 NULL（§36a）。
菜谱名按步骤原文归并：`带头虾/鲜虾/白虾` → `有头虾`，4 处 `虾` → `虾仁`（副产品：那三道菜在「仅显示可做的菜」里不再永远缺料）。
**别名条目没删，是重新指向带壳口径**——删了之后 AI 入库/USDA 自动匹配撞上「虾」又会解析回纯虾肉（§33a 翻版）。
**待确认**：`虾仁` 按未保水算；若配料表有"水 + 磷酸盐 + 盐"应整条换 174210（71 kcal / 蛋白 13.6 / 钠 566），**不能只改钠**。
历史 `daily_logs` 不变，「📖 单日详情 → ✏️ 修改这天」保存一次会重算。

### 47. 打印菜单即记录营养 + 一批交互小修（2026-12-08）

12-07 打印了菜单、做了饭，`daily_logs` 没那天——营养记录只在确认扣减那一步写（§15a）。打印就是"今晚吃什么已定"的时刻，
所以 `_print_pdf` 现在也写 `daily_logs`，与确认按钮共用 `views/plan.py:_save_today_nutrition(rids, fd=None)`，用**同一份**
`compute_fullday_silent()` 结果（`get_pdf_nutrition_dict(fd)` 接受传入的 fd），纸上的营养块与记录不可能不一致。
当天已有记录时提示「营养记录已更新（覆盖今日原有记录）」；打印后再确认会再覆盖一次（后者更新，预期行为）。

同批小修：库存「➕ 添加条目」默认 **1 份**（0 份会落进「已用完」）；库存 **± 不再二次 rerun**（写库后直接按新值画这一行；顶部四个 metric
用 `st.container()` 占位、末尾 `_render_metrics(get_all_inventory())` 填充）；食愿之书「📖 卷宗」改横向 container 不拆行；
单日详情 ">5% 差异" 文案只对 `dinner_placeholder` 无 `addon_ings` key 的早期记录说"加菜无法还原"；
62 处 `use_container_width=True/False` → `width="stretch"/"content"`（Streamlit 1.50 弃用警告，2025-12-31 后移除）。

验证方式：`streamlit.testing.v1.AppTest` 跑在 scratchpad 里的项目副本上（`Connection.backup()` 取 DB 快照，`open_pdf`/
`generate_daily_menu_pdf` 打桩），八个页面全部渲染无异常。

### 48. 用量框显示小数、AI 入库先编辑、PDF 可下载（2026-12-08）

**a. 菜谱表单「用量」框曾把一切显示成整克**：`_ingredient_slot` 的 `format="%.0f"` + `step=10.0`。`ingredients.amount` 是 REAL，
2323 行里 263 行是小数（¼ 茶匙盐 = 1.25 g）。现 `format="%g"`，步进按「调料」勾选定（0.5 g / 10 g）。量级：盐差 0.5 g ≈ 每人 97 mg 钠
（约日上限 4%）；**更大的钠误差源**是 18 行 0 g 的食材、未收录按 0 计的食材、`condiment_ratio` 的估计。

⚠️ **步进一变 Streamlit 就当成新控件，不接手同 key 的旧值**——勾「调料」那行用量直接归 0。修法：建控件前
`st.session_state[k] = st.session_state[k]` 重赋一次（官方"保住 keyed widget 状态"那招）。

**b. ⚡ AI 入库第 ② 步「✏️ 先编辑再入库」**：`_prefill_form(rid)` 拆为取数 + `_fill_form(recipe, ings)`，解析结果直接装进编辑表单
（`rf_from_ai=True`）；保存走 create 后回到 AI 流程第 ③ 步，「← 返回」回到解析预览（`ai_ob_*` 还在 session）。

**c. PDF 跟着服务器走**：`generate_daily_menu_pdf` 写到运行 app 那台 Mac 的 `~/Downloads` 并在那台打开；用户有两台电脑。
现把字节存 `st.session_state["plan_pdf"]`（≈75 KB，带日期），当天显示「⬇️ 下载 PDF」。服务器端 `open` 保留。

### 49. 另一台电脑的只读审计（2026-12-08）落地情况

| 审计项 | 核实 | 处置 |
|---|---|---|
| 库存「🗑️ 删除条目」一点就删 | 属实 | `st.popover` 内才是「🗑️ 确认删除」（`_delete_popover`，key 按 `item['id']`） |
| 设置页显示服务器绝对路径 | 属实（`DB_PATH` caption 带账户名） | 显示 `DB_PATH.relative_to(DB_PATH.parents[1])` → `data/diet.db` |
| 公开仓库写死 `/Users/<name>/…` | 仅 `scripts/seed_missing_inventory.py` | 改 `Path(__file__).resolve().parents[1]`；全仓 `*.py` 已无绝对路径 |
| 「⏰ 单菜上限」只影响推荐器 | 属实 | 手选列表也按 `cook_time_min` 过滤，显示「已隐藏 N 道…调高上限即可见」 |
| 备份失败无提醒 | 部分属实（有日志无人看） | 任一目标失败 `osascript display notification` |
| `main` 停在 08-08、落后 21 提交 | 属实；**线上跑的是 `fix/audit-2026-08-10`**（launchd `WorkingDirectory` 指向仓库 HEAD） | 未合并，等用户决定 |
| Cloudflare HSTS / Access policy | 后台操作 | 用户在 Cloudflare 后台处理 |
| Vega `Infinite extent` ×4 | 隐藏 tab 里 `st.line_chart` 以 0 宽渲染 | 不改，不影响显示 |
| 重复菜谱「白灼西蓝花/西兰花」（`9e1e5e01…`/`27ad1fe8…`）、时长异常、四道缺荤素 | 属实 | 数据问题，用户说暂不急 |

### 50 及以后

新条目从 **§50** 起按编号追加，沿用「标题（日期）→ 结论 + 为什么 → 别踩回去的警告」格式，日期写绝对日期。

### 50. 深链入口 `?page=<slug>`（2026-12-08）

`app.py` 在 `_nav_radio` 还没建立时读 `st.query_params["page"]`（slug 是 `PAGES` 的值，如 `nutrition`/`wishlist`），只在首次加载生效，之后侧边栏照常。各页面自己读自己的额外参数（`?log=`、`?wish=`），处理完 `st.query_params.pop(...)`，否则刷新页面会再触发一次。为什么：iOS 快捷指令只能打开一个 URL；Cloudflare Access 的 cookie 30 天有效，所以从快捷指令进来不用每次登录。

### 51. 扣库存逻辑进回归测试 + 锁依赖版本（2026-12-08）

`tests/test_plan_deduction.py`（28 个）覆盖 `_compute_deductions`/`_main_ingredient_names`/`_ph_signature`/`_save_today_nutrition`，11 处 mutation 全部被抓到；全量 67 个。要点：
- `_compute_deductions` 只返回 `current_qty`，「默认扣 `min(1, current)`」和「covered 默认 0」住在 `_section_confirm` 的 UI 循环里；若日后搬进函数，测试可直接断言。
- `_save_today_nutrition` 在函数体内 `from db.daily_log import ...`，所以要 patch `db.daily_log` 模块属性，patch `views.plan` 无效。
- `requirements.lock` 是生产 venv 的冻结快照（`streamlit==1.50.0`、`google-genai==1.47.0`、`chromadb==0.6.3`），重装用 `pip install -r requirements.lock`。venv 由 uv 管理、没有 pip 模块，重新生成用 `uv pip freeze --python .venv/bin/python`。

### 52. 食愿之书：缺料一键进购物清单 + 小红书链接收藏（2026-12-08）

- 往某店清单追加的唯一入口是 `views.shopping.add_items_to_store(store, names)`：按条目名 casefold 去重（备注不参与），追加后 bump 该店 textarea 版本；没有店时自动建「默认」。`views.wishlist` 顶层 import `views.shopping` 安全（后者顶层不 import 任何 view）。
- 条目多了可选 `link`，老记录没有该 key，读取一律 `.get`。自定义心愿的链接在 `wish_stage_links` 侧表，暂存列表保持 `list[str]`，别改成 dict。
- `?wish=<分享文本>` 只预填菜名/链接/备注三个输入框，不直接保存；预填在控件创建前写 session_state，`wish_share` 标记只写一次，「＋ 记下」或「✕ 忽略」时 pop URL 参数。
- `parse_share_text()` 是纯函数（4 个 doctest）。真实小红书分享文本形如「46 【标题 - 作者 | 小红书 - …】 😆 code 😆 http://xhslink.com/…，复制本条信息…」，链接后紧贴中文标点无空格，URL 正则因此排除 CJK 和中文标点；菜名会带「 - 作者」后缀，留给用户手改。只存链接不抓页面：小红书要登录且有反爬，菜谱也没有精确克重。
- 快捷指令模板：`https://<站点>/?page=wishlist&wish=<URL编码的分享文本>`。

### 53. 一句话记一天（2026-12-08）

`utils/day_parser.py` 两半分离：`parse_day_text()` 是唯一联网点（`gemini-flash-lite-latest`，JSON mode，temperature 0.1），`plan_prefill(parsed, current) -> (values, diff)` 纯函数无 streamlit。输出**只预填**全日营养表单，绝不写 `daily_logs`：这个 app 的典型 bug 是界面正常、存的数不对，LLM 猜的值直接落库是最坏的那种。
- Prompt 语义：没提到的餐 = `unchanged`（禁止猜 default）；外食只说「一碗/一个」时按常见份量估克重并标 `estimated`；水果没说克数不输出 grams；`shared_pot` 只在明说「一锅两个人吃」时 true。`normalize_parsed()` 把未知 mode 兜回 `unchanged`。
- 外食进 `fd_dinner_solo_txt`（每人份不 ÷2，§42h/i），`shared_pot` 才进 `fd_dinner_addons_txt`。晚餐 `skip` 不动 `plan_rids`，对照里提示去今日规划手动移除。`fd_fruit_g` 预填前钳在 30–200，否则 `number_input` 渲染抛错。
- **§25 的又一实例**：按钮 handler 把结果存 `fd_pending_prefill` 后 rerun；`_apply_pending_prefill()` 在 `_tab_fullday` 开头、`restore_fd_state()` 之后、任何 `fd_*` 控件之前写值，**必须同时写 `_keep_fd_*` 镜像**，否则下次切页回来旧镜像盖掉预填。
- `?log=` 用 `fd_daylog_handled` 记住已处理文本，处理后 pop；刷新不重解析。报错走 `fd_daylog_err` 下一轮显示（§33d），对照列表存 `fd_daylog_diff` 直到「✕ 知道了」。
- 已知限制：外食克重是估的；「牛腩面」这类菜名多半不在营养库，按 0 计并列在「⚠️ 查不到」里，要去食材库 AI 录入补。
- 测试打桩点：`utils.day_parser.parse_day_text`（调用时才 import，patch 模块属性即可）；USDA 用 `utils.nutrition_lookup._fetch_usda`。
- 快捷指令模板：`https://<站点>/?page=nutrition&log=<URL编码文本>`（听写 → URL 编码 → 打开 URL）。

### 54. AI 营养录入不再联网 + 「查不到」就地补、就地重算 + 待补清单（2026-12-09）

- **Google Search grounding 已从 Gemini 免费层拿掉**：带搜索工具的调用一律 429 RESOURCE_EXHAUSTED（错误里没有任何配额字段，等于配额为零），不带工具的同一模型正常。官方文档现在写搜索按次计费、Gemini 3+ 每月 5000 次免费但要绑账单。所以 `_ai_query_nutrition()` 的 A 模式改为 `gemini-2.5-flash` 凭自身知识给每 100g 典型值，prompt 要求模型对每样食物给 `confidence: high/low`，low 时仍给最佳估计并在 `source_note` 说明原因；预览表里标 ❓，提示用户自己 Google 后改数，入库时 source 记 `ai_estimate`（high 的仍是 `ai_manual`）。实测「肉松、面包、巧克力、吐司、牛腩面」全部 high 且数值合理，编造的「阿婆家的秘制酱」正确判 low 且全 null。若将来绑了账单想恢复联网，只需在 names 模式的 config 里加回 `tools=[types.Tool(google_search=...)]`。
- **就地补**：全日营养结果区的「查不到」warning 下有「⚡ 用 AI 补这 N 样」，直接把缺失名字喂给同一个函数，预览表就地展开，按钮是「✅ 入库并重新计算」，入库后自动调 `_do_compute_fullday()`。预览/入库逻辑收在 `_ai_nutrition_preview(origin, key_prefix, after_commit)`，食材库 tab 和全日 tab 共用；**origin 判断不能去掉**：`st.tabs` 的所有 tab 每轮都渲染，没有它同一张表会在两个 tab 各画一次、widget key 重复。
- **待补清单**：`user_settings.pending_nutrition_lookups`（`{name: {first, last, count}}`），`_do_compute_fullday()` 每次把 `missing` 记进去（同名每天只计一次），`_load_pending()` 读的时候自动剔除已进缓存的名字，入库也会 pop。食材库 AI expander 标题显示「📌 待补 N 样」，一键填进输入框。**填入按钮必须放在 radio 和 text_area 之前**：它同时写两个控件的 key，放在后面会抛「cannot be modified after the widget is instantiated」（§35a，AppTest 抓到的）。
- 「一句话记一天」的对照列表末尾现在会提前列出「不在营养库」的食物名（查缓存 + `local_nutrition.json`，不查 USDA）。
- 测试提示：AppTest 的 `at.get("data_editor")` 拿不到 data_editor 元素，验证表格存在要靠它承载的按钮能点、入库结果落库。
- 顺带发现：「肉松」「吐司」其实在 `local_nutrition.json` 里，`lookup_ingredient` 能查到；用户那天报的查不到可能是名字形式不同（如「肉松面包」）。

### 55. 食材同义词表：比对走规范名、显示用原名（2026-12-09）

菜谱食材名和库存名是精确字符串比对，「猪五花」/「五花肉」、「西兰花」/「西蓝花」在四个比对点都被判成缺料。量化（DB 快照）：库存 202 个名字、菜谱主料 346 个名字；精确匹配 177，**39 个只是写法不同**，130 个真对不上（牛奶、排骨、猪颈肉、蒜…库存根本没有行）。晚餐「仅显示可做的菜」从 52 → 55 道。
- 比对只住在 `utils/inventory_state.py`：`canonical(name)`（去空格 + 查 `data/ingredient_aliases.json`，查不到原样返回）、`same_ingredient(a, b)`，`available_names()` 同时含库存原名与规范名。四个比对点 `plan._can_make`、`plan._compute_deductions`、`wishlist._missing_ingredients`、`recommender` 选菜池/易坏/囤货加权全部比 `canonical(菜谱名)`；**view 里不许再写一份归一**（§33b/§44 延伸）。显示、缺料清单、购物清单仍用菜谱原名。
- 别名表 `{"规范名": [别名…]}`，规范名用库存的写法；只收确定同物的 28 组，宁漏勿错：错配会让「仅显示可做的菜」放出做不了的菜、让缺料清单漏项。规范名永不作为别名键，避免链式折叠。
- 扣减回退规则：精确名优先；规范名本身的行优先于折叠到它的行（葱 优先于 香葱）；按 item id 去重（同一顿「五花肉」+「猪五花」只扣一次）；`covered` 也走规范名。
- 维护：先跑 `scripts/report_ingredient_aliases.py --dry-run` 看候选对，不凭记忆加。**待用户定的 33 对**（香菇→干香菇、鸡腿→鸡腿肉、排骨→猪小排/猪大排、猪颈肉→猪梅肉、咸蛋黄→咸蛋、豆腐干→香干、蟹肉→蟹肉棒、牛肋排、大葱→葱、荷包蛋/蛋黄→鸡蛋、芋泥→芋头，及黄鱼/鱼片/高汤/豌豆/玉米/粉条/辣椒/甜椒/紫菜/冬笋/腊肉/鳝丝/羊肩排/辛拉面/龙岗鸡/意面 等二选一）未动。菜谱里「五花肉/猪梅肉」这类斜杠「任一即可」别名表表达不了，要改菜谱。库存自身的重复行（土豆/洋葱/白菜 跨分类；海米/虾皮；葱/香葱/葱花；姜/生姜）也未动。
- 库存页 `_quick_find` 搜别名会提示「在库存里叫「X」」并列出规范名的行。
- 测试 fixture 里 quantity 行的 `in_stock` 要写 `None`（真实 DB 98 行全是 NULL），写 1 会让 0 份的行被判有货。`tests/test_inventory_grouping.py` 新增 19 个，全量 86。

### 56. `views/nutrition.py` 拆成包（2026-12-09）

2620 行单文件 → `views/nutrition/` 7 个子模块（settings / state / engine / calc / library / fullday / history）+ `__init__.py` 重导出，纯移动：88 个顶层定义用 `ast.get_source_segment` 逐字比对一致，差额全是 import 头和 docstring。
- 外部 `from views.nutrition import X` 全部经 `__init__.py`，调用方（`app.py`、`views/plan.py`、`views/tonight.py`）一行未改。
- **测试 patch 必须打到名字实际所在的子模块**（`views.nutrition.engine.get_ingredients`、`views.nutrition.engine.get_supplements`），patch 包属性不会被函数的全局查找看到；不要为旧路径在 `__init__` 里做代理函数。AppTest 的「⚡ 用 AI 补」流程打桩点是 `views.nutrition.fullday._ai_query_nutrition`。
- 依赖方向：settings / state / library ← engine ← calc ← fullday / history，不要反向 import。`_mirror_to_local` 与 `_COL_TO_KEY` 同住 `library.py`（它读的是食材库表的列映射）。
- `git mv` 钉不住历史：改名识别按内容相似度，`-M` 把 `library.py` 认作改名目标；追历史用 `git log --follow -M20%` 或直接看拆分前的 commit `bcebcf9^`。
- 验证手法可复用：ast 源段逐字比对 + symtable 未定义名检查，比肉眼对 diff 可靠。

### 57. 库存流水 `inventory_log` + 历史 tab「📆 本周小结」（2026-12-09）

库存只存当前份数，3 → 0 看不出是做菜用掉还是扔掉；每周小结要分这两件事，所以先加流水。
- **Migration 18** 只建表 `inventory_log(id, item_id, item_name, delta, qty_after, reason, note, created_at)` + 索引，不 UPDATE 业务数据（§42a）。编号到 18。
- 唯一写入口 `db.inventory.set_quantity(item_id, qty, *, reason="manual", note=None)`：同一连接里先读 DB 旧值再写，delta 按 DB 值算、不信调用方手里的 current（§25 同理），差值 0 不记。`reason` 闭合词表 `cook / waste / restock / manual`，词表外抛 ValueError 且不写任何东西；自由文本会把「做菜」「cook」「cooked」拆成三桶没法汇总。`utils/cache.py` 的包装透传。`toggle_in_stock` 不记（布尔常备品没份数）。调用方：今日规划确认扣减 `cook`；采购入库、新建条目初始份数、AI 批量录入 `restock`；库存页 ±1 和改数 `manual`。
- 「🗑️ 扔掉」是份数型条目行内的 popover（`_waste_popover`），与 number_input 同放一个 horizontal container；扔几份默认全部、可选原因；number_input 的 key 带 DB 当前值。**删除条目 ≠ 扔掉**：删除只删行，不说明食物去哪了。
- 本周小结 `views/nutrition/weekly.py`：纯函数 `summarize_week(logs, inv_log, today, kcal_target, dri, nutrients)` + `render_week_summary()`，`_tab_history()` 开头调用。每行「有数据才显示」，NULL 不当 0；周一起算按本地日期；0 天时只显示一句话。平均 vs 目标用现有 `_bar()` 口径（钠走上限判色，§39）。
- 连续偏低预警按「最近 7 条记录」从最新往回数（<80% 连续 ≥3 条；上限型 ≥100% 连续 ≥3 条），正常日或缺值即中断；日期不连续时措辞改为「最近 N 次记录都」，不说「连续 N 天」。营养素列表来自 `_HISTORY_DRI`，与热力图同 14 项同标签。这关闭了原「待优化方向」第 2 条。
- 「最常做」只在有菜重复（≥2 次）时列名字，否则 top 3 是任意挑选，改说「做了 N 道不同的菜，没有重样」。
- 测试：`tests/test_inventory_log.py`（15，临时文件 DB 跑真实 schema + migration，验证幂等）、`tests/test_weekly_summary.py`（25）；全量 126。
- 踩坑：在 Python 里 `importlib.reload(config)` 后再 reload `db.init_db` 跑 migration，`get_connection()` 可能仍指向旧 `DB_PATH`，看起来像「表没建」；验证 migration 要像生产一样 `cd 副本 && .venv/bin/python db/init_db.py`。

### 58. 全日营养第五桶「🍪 零食 / 加餐」`snack_ings`（2026-12-09）

「晚餐正常 + 又吃了一袋薯片」以前只能塞进外食框，会被读成晚餐、搞乱晚餐归因。
- 零食完全照 `solo_ings` 做：每人份不 ÷2、自由文本、结果表独立一行、blob 独立 key `snack_ings`。不进 PDF 的 `dinner_kcal`（PDF 是晚餐菜单），只经 total 进 `total_*`。
- `compute_fullday(..., snack_ings=None)` 向后兼容，回归测试断言不传时整个结果字典逐字段相等。`compute_fullday_silent()` 读 `fd_snack_txt`。
- `save_daily_log(..., snack_ings=None)` 写进 `dinner_placeholder` blob，**无 migration**；老记录没这个 key，读取一律 `.get`。
- 解析器 prompt 第 7 条：零食、加餐、下午茶、夜宵、「又吃了」「顺手吃了」→ snack；用户给克数就 `estimated=false`；snack 段缺失或 null 一律 `mentioned=false`；晚餐 `plan` 时晚餐两栏不动。`plan_prefill` 预填 `fd_snack_txt` 并出一行 diff。
- **新增任何 `fd_*` key 要同步五处**：`_FD_KEYS`、`_DAYLOG_FORM_DEFAULTS`、`plan_prefill` 映射、`save_daily_log` 参数、`history.py` 的 `_log_meal_sources` 回放 + `_day_editor` 编辑框。少一处就是 §42g 那种「存了总量、丢了清单」的 bug——这次 S8 落地时 `history.py`/`plan.py` 正被 S7 改，由主 session 事后补上（`_log_meal_sources` 加「🍪 零食 / 加餐」divisor 1.0；`_day_editor` 加第 ③ 框并传 compute/save；`plan.py` 备餐控制台加同 key 框，`_save_today_nutrition` 传 `snack_ings`）。
- 测试：`tests/test_day_parser.py`（17，纯函数 normalize/plan_prefill）、`test_nutrition_math.py` +6 引擎用例。

### 59. `st.navigation` 原生多页路由，每页真实 URL（2026-12-09）

单页 + 侧栏 radio 时整个站只有一个 URL，手机上后退/右滑直接退出站点。
- `st.navigation([st.Page(callable, url_path=slug, ...)], position="hidden")`，slug 即路径（`/inventory`、`/nutrition`…）；`tonight` 是默认页，Streamlit 规定 default 页 url_path 恒为空，固定在 `/`。浏览器后退/前进与 iPhone 右滑在站内生效。
- 侧栏用 `position="hidden"` + 品牌区下自绘 `st.page_link`：原生导航永远画在侧栏最顶，会把「喵喵亭」品牌区挤到导航下面（两种都起服务截图比过）。
- **`st.switch_page` 会清空 query string**（源码 `execution_control.py` `qp.clear()`，AppTest 实测一致）。旧深链 `/?page=<slug>&log=…` 由 app.py 在 `st.navigation()` 之后处理：pop `page`，其余参数存 `session_state["_deeplink_params"]`，`switch_page`；下一轮在 `pg.run()` 前写回 `st.query_params`，各页自己的 `?log=`/`?wish=` 读取逻辑不动。新快捷指令直接用 `/<slug>?log=`、`/wishlist?wish=`。
- 跨页跳转约定：视图写 `st.session_state["_nav_pending"] = <slug>` + `st.rerun()`，不 import app.py；app.py 在 navigation 之后 `st.switch_page(PAGES[slug])`。`_nav_radio` 已删。设置页原样搬进 `_page_settings()`。
- 切页仍会 GC 当页 widget key，`fd_*` 的 `restore_fd_state/remember_fd_state` 镜像在 `st.navigation` 下照旧必要（AppTest 实证）。Cloudflare Access 不用改，所有路径同一 host，`_check_cf_access` 在 navigation 之前每页都先过。
- **AppTest 与 callable 页**：`at.switch_page()` 只认脚本文件；切页用 `at._page_hash = calc_md5(url_path)` 再 `run()`（正是 `StreamlitPage._script_hash` 的算法）。`?page=` 重定向在 AppTest 里能完成一次跳转，但 AppTest 不会更新自己的 `_page_hash`，**下一次 `.run()` 会回到默认页**——冒烟脚本里设 `?page=` 的同时必须也设 `_page_hash`，否则「点按钮后 run」其实点在首页上，表现为落库断言静默失败。
- 侧栏元素数随 `assets/mimi`（gitignored）有无而变，测试只数 8 个 page_link 不数整栏。
- 测试：`tests/test_routing.py`（11，用 `ast` 从 app.py 抽 `PAGE_SPECS`/`split_deeplink` 纯函数，不起 Streamlit）；`tests/apptest_routing.py`（4，故意不带 `test_` 前缀，要读 `data/diet.db`，只在带快照库的副本上 `-m unittest tests.apptest_routing`）。全量 unittest 160。
- 合并重启后待人工验：iPhone Safari 右滑；旧快捷指令 `/?page=nutrition&log=…`；新格式 `/nutrition?log=…`、`/wishlist?wish=…`。

### 59a. 库存页「📜 一页展开」开关（2026-12-10）

五个分类 tab 里只有当前 tab 可见，其余四个在 DOM 里但 `display:none`，浏览器的「查找」（Ctrl+F）搜不到隐藏文本——想知道「香菇在哪个分类、还有几份」得挨个点 tab。
- 「🛒 购物模式」旁加 toggle `inv_one_page`：开着时五个 `_tab_*` 按同一顺序直接画在页面上、之间 `st.divider()`，不用 `st.tabs`；关着时照旧 tab。两种模式调用的是同一组渲染函数，widget key 不变，切换不丢输入。
- 顶部 `_quick_find` 搜索框仍是首选（能就地添加），一页展开是给「我就想用浏览器查找」的场景；两个开关同放一个 horizontal container（§19）。
- 没做成持久设置：默认 tab 更省滚动，想展开时点一下即可。

### 60. `except Exception` 审计：34 处 → 15 处，余下每处带日志和理由（2026-12-10）

审计报告最后一项：裸 `except Exception` 把真实错误吞成默认值，表现为「界面正常、数据已错」或「按钮像死了」。逐处三选一处置：窄化 15、改为报错 7、保留宽捕获 12（都补了 `logging.exception` + 注释）。
- **用户操作型失败一律可见**：紧跟 `st.rerun()` 的存 `st.session_state` 下一轮 `st.error`（§22/§23/§33d），否则直接 `st.error`；不许 `pass`、不许返回正常样子的默认值、不许把错误伪装成内容字符串（营养顾问原来返回「[AI建议获取失败]」当建议渲染）。
- **宽捕获只许三种地方**，且必须带 `logging.exception()` + 「吞掉因为 X、后果是 Y」注释：① 第三方异常族不可枚举的 UI 边界（Gemini / httpx / chromadb）；② fail-closed 的鉴权门（`_check_cf_access`，ImportError 和 `jwt.PyJWTError` 先点名）；③ 已落库之后的 handler 尾段（如今日规划确认后消食愿之书，raise 会跳过 `_DEDUCTED` 更新导致二次扣减）。
- **DB 读失败不许默认值**：`sqlite3.Error` 直接传播；只对「存的值坏了」（坏 JSON、类型错）回退并 `logging.warning`。`_cooked_today` 原来 DB 错误返回 [] 等于解除当日二次扣减守卫（§22）。
- **日志走 stdlib** `logging.getLogger(__name__)`；`app.py` 顶部 `logging.basicConfig(level=WARNING, 带时间戳)`——Streamlit 自己的 logger 不 propagate，root 原来只有裸 lastResort handler，views/utils 里的 `logging.exception` 到不了 `logs/streamlit.err.log` 的时间戳格式。
- **两层同写失败必须报**：`_mirror_to_local` 写 json 失败原来 pass，正是 §42c 的漂移来源；现在存 session_state，渲染 `ingredient_fix_form` 的页面（营养分析、今日规划）顶部调用 `show_mirror_error()`。新增这类页面要记得调。
- 购物清单入库 `add_item` 失败原来 `continue`，条目消失且清单被清空；现在点名「⚠️ 未能新建：X」，其余已写入项不回滚。
- 测试：`tests/test_except_narrowing.py`（15），全量 175。
- 顺带发现：`PingFang.ttc` 在 reportlab 下一直注册失败，生产 PDF 实际用的是候选表里的 STHeiti Light，之前静默；现在每次启动日志有一条 WARNING。字体候选顺序未动，列入「已知问题」。

### 61. 「随时记一笔」引擎：一天是可增量编辑的 dict，`merge_day` 套增量（2026-12-15）

「晚上记一整天」要等晚饭吃完才能记，最容易忘和拖；改成像 MyFitnessPal 那样随时记今天/昨天/明天，每句话只说变化的部分。
- 一天 = `utils/day_merge.py` 的 `empty_day()` dict，键即 `compute_fullday` 关键字；`day_from_log(log)` 是 `daily_logs` 行的**唯一解码器**，`history.py` 的回放和编辑器已改走它。懒创建：第一次往某天写时早午餐 default、晚餐空、主食不吃；没记过的天仍是「没记录」。
- `merge_day(day, delta, *, recipes_by_name, recent_recipes, plan_rids)` 套 `{op}` 增量：keep / default / skip / replace / append；缺失或未知 op 一律 keep；不改入参，返回值带 `notes`（没匹配到的菜名等），`to_compute_kwargs` 去掉它。
- 两个新桶**原始存储**在 `dinner_placeholder` blob（无 migration）：**简单菜** `simple_ings=[{name, portions, extras, deducted}]` 按份记，克重取库存同名条目（`canonical()` 折叠）的 `portion_weight_g`，扣库存走 `set_quantity(reason="cook", note="简单菜")` 且只扣一次（`deducted` 标记，§22 同理），库存里没有的不扣并提示；**剩菜** `leftovers=[{dish, share, recipe_id|None, items}]` 按最近 7 天 `last_cooked` 的菜谱两人份 × share，不扣库存（做的那天扣过），匹配不到用模型估的 items 兜底。两者每人份不 ÷2，不进 PDF `dinner_kcal`。
- `save_daily_log` 的不对称规则：这两个参数 **None = 保留库里的、[] = 清空**；其余参数仍是 None → []。原因：今日规划「确认扣减」、全日营养「保存」、历史「修改这天」三条整行 upsert 路径从未在控件里持有这两桶，白天记的简单菜不能被晚上的保存抹掉。`compute_fullday_silent` 经 `stored_extra_ings(date)` 把它们读回展开，total 才不少算。
- 已知限制：对已扣过库存的晚餐做 replace 会丢条目但退不回份数；UI 应在确认前说明。
- 测试 `tests/test_day_merge.py`（42）。

### 62. 增量解析器 `parse_day_delta`：日期 / 餐别 op / 份 vs 克（2026-12-15）

- 解析器分两种：整天 `parse_day_text`（全日营养 tab 仍在用）与增量 `parse_day_delta(text, *, today, known_fruits, recent_recipe_names, inventory_names)`；共用 `_call_gemini_json`（`gemini-flash-lite-latest`、JSON mode、temperature 0.1、无 tools，§54），测试打桩点就是它。
- op 词表固定六种并按段限制：早午餐 keep/default/skip/replace，晚餐/零食 keep/replace/append，水果 keep/replace，主食 keep/replace/skip。「直接陈述吃了什么」= replace，「又/再/还/另外」才是 append，「照常」= default，「没吃」= skip。
- 简单菜按**份**不按克（「1 根」「1 个」= 1 份），调料进 extras 按克估；剩菜 share 是整道两人份菜的几分之几（「半只鸡」0.5；「2 份剩菜」没说比例时每道 0.25 并 estimated）；items/extras 的克数只是兜底，恒 estimated。这是「份 vs 克」两套单位并存的来源。
- 日期：`today` 由调用方传入（不读时钟），prompt 里给星期表和相对日期表，few-shot 日期按 today 动态生成；窗口 [today−60d, today+7d]，null = 今天；超范围改今天并 `_warnings`。模型没给日期时 `normalize_delta(raw, today=, text=)` 用正则兜底（今天/昨天/前天/明天/N 号/N 月 N 日/周X/上周X，中文数字可），「N 号」取窗口内最近的那个月，跨年正确。已知误判「一周三次」会读成周三。
- `normalize_delta` 不抛错只写 `_warnings`（永远存在）；缺 op 推断（早午餐/水果/主食 replace，晚餐/零食 append）并 warning；克数非法的 item 丢弃并 warning；`simple`/`leftover` 条目带 `estimated`。`describe_delta` 给确认卡出中文行，估算量带 ❓，keep 段不出现。
- 测试 `tests/test_day_delta.py`（62）；真实 Gemini 三句 few-shot 和四句新话第一轮全对。

### 63. 「📝 记一笔」页 `/log`：解析 → 确认卡 → 扣库存 → 存（2026-12-15）

- 新页 `views/log.py`，slug `log`，侧栏第二位。顶部「昨天 / 今天 / 明天 / 其他」chip，一个输入框，「🧠 解析」；句子里自带的日期优先于 chip。快捷指令 URL：`/log?t=<文字>`（处理完 pop，刷新不重解析）。
- 固定流程：`parse_day_delta → day_from_log(get_daily_log) → merge_day → compute_fullday(**to_compute_kwargs) → 确认卡 → deduct_simple → save_daily_log`。**确认前绝不写库**，§53 的规则没破：模型只填，人来点。确认卡列 `describe_delta` 行、`notes`、`_warnings`、「记上时会扣库存：…」、这天记上后的合计、不在营养库的名字。
- 确认时 `save_daily_log(..., simple_ings=new_simple, leftovers=merged["leftovers"])` 显式传列表（不是 None），因为这条路径手里就是完整的两桶。
- 「按规划」的 rids：当天取 session 的 `plan_rids`，没有则取已发布的 `today_menu`；非当天为空。
- 页面下半是这天「目前记了」的一览（经 `day_from_log`）和热量/蛋白质条。逐项修改仍走历史 tab 的「修改这天」；改某一餐再说一句「午餐改成…」即可。
- 踩坑：确认后清空输入框不能在同一轮写 `log_txt`（控件已实例化，§35a），用 `log_clear_txt` 标记在下一轮建控件前清。`get_all_inventory_cached()` 返回按分类分组的 dict，不是列表；`day_merge` 的函数两种都收，给解析器的名字列表要先摊平。
- 验证：`unittest` 279 全绿；AppTest 在快照库上 21 项（解析→卡→确认→行/blob/库存/流水→第二句追加不重复扣→`?t=`→放弃→报错可见）全过。
- 上线后真机两处补丁：①「剩菜」「剩的」只是修饰词不是菜名，「2 份剩菜半只鸡」= 一道（鸡 0.5），prompt 已写明；②早午餐没有 simple/leftover 格子，「中午吃了点剩菜」让模型按克估进 items；replace 却没读出任何带克数的食物时 normalize 改 keep 并 warning（原来会记成「自定义、空」= 什么都没吃）。

### 64. 记一笔成为首页；确认卡上就地「⚡ 用 AI 补」再重算（2026-12-20）

- **首页改为 `/` = 记一笔**（`DEFAULT_SLUG="log"`），侧栏也排第一；家人只读的「今夜のおすすめ」挪到 `/tonight`。理由：手机上的习惯是「打开站点、说一句」，多一次点侧栏就是摩擦。快捷指令用 `https://diet.<域名>/?t=<文字>`，旧的 `/log?t=` 也通。
- **踩坑：默认页仍占着它的 url_path**。默认页只在 `/` 被前端命中，`/log` 会弹「Page not found」再跑主页；但 `st.Page(default=True, url_path="log")` 在服务端仍注册了 pathname `log`，再加一个 url_path="log" 的别名页直接 `StreamlitAPIException: Multiple Pages specified with URL pathname log`（上线 1 分钟即回滚）。正解：默认页 `url_path=""`，别名页 `_alias_log`（url_path="log"，在 `st.navigation` 列表里、不进侧栏）把 query string 存进 `_deeplink_params` 再 `switch_page` 到 `/`。
- AppTest：默认页不要设 `_page_hash`（`calc_md5("")` 和不设等价）；`calc_md5("log")` 现在选中的是别名页，每次 `run()` 都会再跳一次、丢控件交互，`apptest_log.py` 因此不设 hash。`apptest_routing.py` 的 `_go("log")` 经别名跳转后标题正确，保持不变。
- 确认卡上「不在营养库」的名字旁边直接给「⚡ 用 AI 补这 N 样，再记」：复用 `library._ai_query_nutrition` + `_ai_nutrition_preview("log", "log_ai", after_commit=_recompute_pending)`。入库后 `_recompute_pending()` 只对停着的 merged day 重算 `compute_fullday`（merge 不变，只是查表变了），卡上的合计和缺失列表更新，然后用户再决定记不记。origin 仍判断，防止别的页停着的预览表跑到这页来。
- UI：日期用 `st.segmented_control`；卡上两个 `st.metric`（kcal / 蛋白质，副标题是占目标的百分比）；「目前记了」用带边框容器。
- 测试：`tests/apptest_log.py`（4 个流程用例：解析→记上→追加、`?t=` 与放弃、解析失败可见、AI 补后重算再记）。和 `apptest_routing.py` 一样只在快照副本上跑。
- **改名（2026-12-20 当天）**：「记一笔」改叫「📝 饮食记录」（语音转文字总成「记忆笔」，用户觉得别扭；备选「随手记」「吃了啥」）。只改标题、侧栏和注释，slug `log`、路径 `/` 与 `/log`、所有 key 不变；本文档前面各条沿用旧称。
- **首页顶部大按钮（同日）**：手机上侧栏是收起的，去库存/菜谱库要先点汉堡菜单。首页标题下加一排 `st.button`（📦 库存 / 🍳 菜谱库 / 📅 今日规划 / 📊 营养分析），点了写 `_nav_pending` 由 app.py `switch_page`；容器 `key="home_tiles"` 用 `.st-key-home_tiles` 注 CSS 放大，`max-width:640px` 时每个 `flex:1 1 42%` 排成 2×2。没用 `st.tabs` 装整页：tab 每轮全渲染、重页面拖慢「说一句」，也没有自己的 URL。`apptest_log.py` 加了 tile 跳转用例。
- 上线后把第三个按钮从「今晚吃啥」换成「📅 今日规划」：自己每天真正打开的是今日规划，今夜のおすすめ是给家人看的，侧栏里照样能进；仍保持 4 个，手机 2×2 正好。

### 65. 手机 Chrome 显示「N」而不是喵喵头像（2026-12-20）

- 现象：手机 Chrome 的标签页缩略图 / 历史 / 加到主屏幕显示一个字母 N。那是 Chrome 的占位 monogram，取主域名 `nyannyantei.us` 的首字母。
- 原因：`st.set_page_config(page_icon=…)` 是前端连上 websocket 之后用 JS 换的；首次 HTML 里写死的是 Streamlit 自带 `./favicon.png` 与 `<title>Streamlit</title>`。移动端这些界面只认首次 HTML 声明的、足够大的图标，于是退回字母。
- 修法：`scripts/patch_streamlit_static.py` 直接改 `.venv` 里 Streamlit 的 `static/favicon.png`（换成 `assets/mimi/favicon.png`，256×256，原图留作 `favicon.streamlit.png`）和 `static/index.html`（加 `icon`/`apple-touch-icon`/`apple-mobile-web-app-title`，title 改喵喵亭；幂等，标记 `<!-- mimi-icon -->`）。**升级 Streamlit 后要重跑**。手机端 Chrome 图标缓存很顽固，可能要清该站点数据或重新加主屏幕。
- **iPhone 加主屏幕仍是「喵」字（同日）**：页面标题对了、图标还是字母，说明图标那次请求没带 Access 的 cookie（系统另开的请求），拿到的是登录页。处理：Cloudflare Access 新建应用「diet icon bypass」，目标 `diet.nyannyantei.us/mimi-icon.png`，策略「mimi-icon public」= Bypass / Everyone。只公开这一张图；`curl -I` 验证图标 200 image/png、首页仍 302 到登录。以后换图标名字要同步改这个应用的路径。

### 66. 「饮食记录」早午餐可以在常规基础上改（2026-12-21）

- 需求：常规早餐是 13 样（杂粮粥 10 样 + 鸡蛋 + 牛奶 + 黑咖啡），但偶尔少吃一样、换一样、多加一样（「今天没吃鸡蛋，加了 100 克盐水鸭」）。原来早午餐只有 keep / default / skip / replace 四种 op，这句话只能按 replace 处理，粥和咖啡都丢了。
- 解析：breakfast / lunch 加第五种 op `modify`，字段 `remove: [口语词]` + `add: [item]`，`items` 留空。prompt 里新增【常规早餐 / 常规午餐】块（按口语组件分行、带克数，由 `_usual_block()` 从表生成），让模型知道 remove 该叫什么、「X 换成 Y」沿用 X 的克数、「鸡蛋吃了两个」= add 鸡蛋 110 g（同名覆盖）。模型只给 remove/add 没给 op → 推断为 modify；modify 下误填 items 当 add；remove 和 add 都空 → keep + 警告。
- 口语组件表 `utils/meal_defaults.py`：`BFST_COMPONENTS`（杂粮粥 = 10 样、咖啡 = 黑咖啡 + 牛奶、鸡蛋、牛奶）、`LUNCH_COMPONENTS`（可可饮 = 牛奶 + 可可粉、坚果），加别名（粥/拿铁/欧蕾/蛋/水煮蛋…）。**「没喝咖啡」连牛奶一起去**：她的咖啡必定是欧蕾，用户 2026-12-21 定的。说「黑咖啡」只去那一行（食材名精确匹配优先于组件）。匹配顺序：别名 → 组件名 → `canonical()` 同名食材 → 包含关系。匹配不到不猜，写进 notes「早餐里没有「X」，没法去掉」。
- 合并 `merge_day`：底子 = 当天已有的自定义清单（有就改那份，「早餐吃了包子」之后「还加了个蛋」），否则常规；之前记为没吃也按常规起、留 note。结果**存成普通自定义清单**（`mode: custom`），不新增 mode：DB、`save_daily_log`、`day_from_log`、历史回放一行没改。全去掉 → 记为没吃。remove 全部对不上且没有 add → 这餐不动。
- 显示：确认卡「🌅 早餐（常规基础上改）：− 鸡蛋 · + 盐水鸭 100 g」（`describe_delta`）；首页「目前记了」和历史记录对着常规做差显示（`describe_vs_default`：「常规 − 鸡蛋 + 盐水鸭 100 g」，整个组件都没了折回组件名，按常规顺序排），常规里不到一半在时才退回列整张清单。
- 搬家：`_BFST_INGS/_LUNCH_INGS/_BFST_DETAIL/_LUNCH_DETAIL` 从 `views/nutrition/engine.py` 搬到 `utils/meal_defaults.py`（纯模块），engine 原名再导出——`day_merge` 不能 import engine（engine import 了 day_merge，会循环，而且 day_merge 不许碰 streamlit）。
- 测试：`tests/test_meal_defaults.py`（18）、`test_day_delta.py` +10（含第四个 few-shot 例子）、`test_day_merge.py` +9；全量 316。`apptest_log.py` 加第 6 个用例（修改常规 → 存成 13 样自定义 → 再说「没喝咖啡」在那份上继续改成 11 样，首页摘要显示 常规 − 鸡蛋、咖啡 + 盐水鸭）。线上真调 Gemini 两句：「早餐没吃鸡蛋，加了 100 克盐水鸭，咖啡照常喝了」「早上粥没喝，鸡蛋吃了两个，牛奶换成燕麦奶」都解析对（后者 − 粥、牛奶 · + 鸡蛋 110 g、燕麦奶 150 g ❓）。
- 没做：「一句话记一天」（全日营养 tab 的旧入口）不认 modify，照旧。

### 67. 盲审（2026-12-21）：一次不知情 agent 对 §61–§66 的全面审计及修复

- 做法：派一个没有本会话上下文的 agent，只给代码、CLAUDE.md 和 decisions §61–§66，要求所有发现用脚本复现、猜测与实锤分开写。它用 20k 次 fuzz 过了 `normalize_delta → merge_day → to_compute_kwargs → describe_vs_default` 全链路（零异常），AppTest 在快照副本上跑。值得定期再来一次。
- **高危（已复现）保存失败重复扣库存**：`_confirm` 先扣库存再写行，中间没兜底；写行报错时卡片留在屏幕上、状态仍是未扣，再点就扣第二遍（副本复现 3 → 2 → 1）。修：扣完立刻把带 `deducted` 标记的清单存回 `_PENDING`，写行包在 `except sqlite3.Error` 里给 `st.error`（说清库存已扣、再点只补写记录），重试只写行。没有反过来先写行：那样失败时会留一条「已记但没扣」的行，而且仍要第二次写。AppTest 第 7 个用例打桩 `save_daily_log` 抛错验证。
- **中：菜名子串匹配配错了看不见**：「半只鸡」会配到最近做过的「清炒鸡毛菜」，卡片只显示「剩菜 鸡 ½」。修两处：(1) 匹配偏好——原话包含菜名（「半只白切鸡」）最优；菜名包含原话时**以原话结尾**的优先（菜名以主料结尾：鸡 → 白切鸡 / 椰子鸡，不是鸡毛菜），再按最近做过 / 最短；(2) 配到的菜名和原话不同就进 notes 上卡片（「剩菜「鸡」按「白切鸡」算」「「鸡毛菜」记为菜谱「清炒鸡毛菜」」）。单字菜名本质上有歧义，最后一道关是人看卡片。
- **中：「昨天晚餐按规划」清空晚餐**：非当天没有可按的规划，replace + plan 把 rids 置空且不提示。修：plan 为真但没有规划时留 note、rids 保持原样（replace 的其他格子照旧替换）。
- **中：AppTest 套件不能重复跑**：同一份快照第二次跑失败 3 个（今天的行、`测试零食甲` 残留）。修：`_reset_today()` 在每个用例 setUp 删 `daily_logs` 当天行、`nutrition_cache` 与 `local_nutrition.json` 里 `测试*` 条目。只删测试自己造的东西。
- 顺手修的小项：item 克数上限 `MAX_ITEM_G=5000`、简单菜 `MAX_PORTIONS=20`（超了丢弃/按 1 份并警告）；remove 里「粥和鸡蛋」按 和/跟/与/及/、/, 拆开再匹配，且对着原清单匹配（「咖啡」之后再说「牛奶」不算没匹配）；同一次 add 里同名相加再覆盖（两条鸡蛋 55 = 110）；`describe_vs_default`/`modify_meal` 跳过没 name 的条目；`expand_leftovers` 菜谱被删（返回空表）时退回模型估的 items；`fruit_g_each: 0` 不再读成 65；replace 掉已扣库存的简单菜时 note「不会退回」（§61 留的坑）；记上后缺营养的提示指向卡片上的「⚡ 用 AI 补」；`merge_day` docstring 写明输入必须是 `normalize_delta` 的输出；`test_routing.py` 用 ast 钉死「默认页 url_path 为空、只有别名页写 log」（§64 那次上线即崩没有回归测试）；`apptest_routing.py` 文档字符串改掉过期的 `calc_md5("log")` 说法。
- 审计确认无误的部分（不用再查）：`save_daily_log` 的 None/[] 五处调用；`deduct_simple` 正常路径单次扣减；每人份 / 两人份算术；modify 各边界；日期换算含跨月跨年与周 X；`views/log.py` 对照 CLAUDE.md 的 Streamlit 状态规则；路由与别名页；`127.0.0.1` 绑定与 tunnel；静态图标补丁幂等、无注入；Access 免登录只放一张图；日志里没有 key。
- 没修（设计层面）：全日营养页「先计算 → 手机上记一笔 → 再保存」会存下陈旧的合计（计算时读的 `stored_extra_ings`，保存时不重算）；`?t=` 同一文本在同一会话内第二次被忽略。Gemini prompt 里库存 / 菜谱名是原样插入的，家庭自用、且结果经确认卡，风险低，记一笔。
- 全量 unittest 329；AppTest 11（log 7 + routing 4），同一快照连跑两遍都过。
