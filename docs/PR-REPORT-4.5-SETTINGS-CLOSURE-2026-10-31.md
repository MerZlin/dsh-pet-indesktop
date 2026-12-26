# PR 报告：4.5.0 两处设置闭环（周期气泡朗读 / 两个节日死开关）

> **基线**：`D:/dsh-pet-wt-main`（本工作树无 `.git`，逐文件 `diff -u` 统计，见 §二）
> **分支**：`dsh-pet-wt-pipe`　**日期**：2026-10-31
> **范围**：11 个实现文件、5 个既有测试文件改写、2 个新测试文件、1 份新文档 + `INDEX.md` 登记一行
> **关联**：issue #347（周期气泡朗读的运行时接线）、`docs/SETTINGS-CHANGE-GATES.md`（设置准入/准出与死开关纪律）

## 一、核心特性

两处「设置面与运行时对不上」的收口，方向相反：

| # | 设置项 | 改动前 | 改动后 |
|---|---|---|---|
| A | `self_talk_periodic_speak`（周期气泡朗读） | 运行时代码**读它**（`pet/voice/self_talk.py:78,612`），但键不在出厂默认、不在 reload 白名单、不在每宠键集、设置页没有入口 ⇒ 用户打不开、手改一次下次启动被丢掉 | 真正的单一设置：出厂默认**关**、每宠作用域（与「点击台词朗读」同族）、reload/重启都保持；「互动 · 自言自语」标签里**一行**开关（voice 模块未激活时不出现，与点击朗读同一条既有规则） |
| B | `festival_reminder_animation` / `festival_birthday` | 设置页有可见控件与保存写回，**运行时零读点**（`pet/features.py` 自己写着"死开关"） | 撤掉可见承诺：控件、行、「你的生日」整卡与组描述、保存写回全部删除；**键、出厂默认、reload 白名单一个不删**，旧用户的值原样留在盘上 |

**为什么 B 不选择"顺手接线"**（两条都写在本报告与代码注释里）：

- 「节日动画」要新增一张「节日 → 动作名」映射表（`pet/festival/` 全包没有这种映射，角色素材
  里只有 `中秋赏月吃月饼` 这类个别片段）、每天一次的播放状态、一条新的可视化行为；
- 「我的生日」要新增一条绕过三个分类开关的提醒路径（现有 `normalize_festival_config` /
  `festivals_on` 里根本没有生日这一支），还要回答 2 月 29 日在平年怎么办。

两者都是**节日新功能**，超出"死开关收口"的范围，且第二批承诺无法覆盖 60 余条节日规则中的
大多数 ⇒ 按 GATES 的纪律走"撤掉可见承诺、保留配置兼容"这一半。

**红线 / 不变量**（本改动不允许被破坏）：

1. 每宠键的唯一真值是档案（`config-slot-N.json`）：`Config.save()` 仍把每宠键从全局
   payload 里剔除，`self_talk_periodic_speak` 不会在 `config.json` 里出现（§四 第 3 行实测）。
2. 撤掉的两键**不写回**：`FestivalSettingsPage.apply_to_config` 不再碰它们（写了就等于按
   界面状态盖回用户关掉的值）。
3. 周期朗读的让路次序不变：开关 → 静音/免打扰 → 通道忙，且**不排队**；关着时零朗读。
4. `modern_settings_dialog.py` 行数预算 **2690 不抬高**（实测 2687 → **2689**）。

## 二、修改文件说明

行数为与基线 `D:/dsh-pet-wt-main` 逐文件 `diff -u` 的增/删统计（本树无 `.git`，
口径与 `git diff --numstat` 一致：只数 `+`/`-` 内容行，不含 `+++`/`---` 头）。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/config.py` | +11 / −4 | ① `_initial_data()` 加 `"self_talk_periodic_speak": False`（默认关，理由写在行上注释里：周期气泡 20–60 秒一拍，默认开等于持续打扰）；② `_normalize_pet_profile_values()` 加一行 `_bool_or_default` 归一（与 `self_talk_speak_enabled` 同行同口径，手写 `"false"`/`1` 不会被当成开）；③ `reload()` 读回白名单加该键——**少了这一行，新 `Config` 就永远读不回磁盘上的值**，正是本次缺陷的根因；④ 节日两键的默认值注释改为实情（原文写着「见 festival_animations」，**那个模块并不存在**） |
| `pet/pet_profiles.py` | +2 / −1 | `PER_PET_SETTING_KEYS` 加 `"self_talk_periodic_speak"`（每宠，与点击朗读同族：台词内容是每宠的）。`overlay_spawn_state.PER_SLOT_SETTING_KEYS` 是它的派生集（`-= {'collision_enabled'}`），因此 overlay 逐宠取源自动生效，不需要第二个键集 |
| `pet/voice/module.toml` | +4 / −2 | 声明键表加该键（`module_manifest` 要求声明与 `features.STATIC_FEATURES` 逐字段一致，顺序也必须同）；头部注释由「点击朗读四键」改为「自言自语五键」 |
| `pet/features.py` | +5 / −2 | ① voice 的 `config_keys` 同位置加该键（与 module.toml 逐字段对账）；② 节日模块注释由「既有死开关…仍如实登记，停用时要连行一起藏」改为实情：两键是**配置兼容键**（无运行时读点、无设置行） |
| `pet/settings_pet_controls.py` | +8 / −0 | 建 `host.self_talk_periodic_speak_check`（`ToggleSwitch`，初值读配置）。控件**无条件创建**、行按模块激活与否挂出——与 `click_self_talk_speak_check` 完全同构 |
| `pet/settings_interaction.py` | +39 / −20 | `build_self_talk_rows()` 改成"先建两行、条件追加朗读行、再 extend 其余"的既有写法：新行只在 `feature_activation.is_active("voice")` 时出现，位置紧跟「气泡自言自语」（先有气泡才谈念这一拍）。文案写明"默认关闭 / 免打扰期间不出声，气泡照旧" |
| `pet/modern_settings_dialog.py` | +5 / −3 | ① `_update_self_talk_controls()` 的依赖行元组加 `self_talk_periodic_speak`（随「气泡自言自语」显隐，与最短/最长间隔同一条规则，**不新增行**）；② `_write_config()` 的 voice 分支加一行写回（该文件 2687 → **2689** 行，预算 2690 未动）；③ 两处 docstring/注释同步（"两键"→"三键"、"节奏项"含朗读） |
| `pet/festival/settings.py` | +27 / −48 | B 的主体：删 `animation_check` / `birthday_edit` 两个控件、两条设置行、「你的生日」整卡、`apply_to_config` 与 `refresh_from_config` 里各两行读写。模块 docstring 重写：只读写 11 键，并写明两个兼容键的现状与"为什么不是顺手接线" |
| `pet/festival/settings_panel.py` | +1 / −1 | 文档里的分组标题清单去掉「生日」（`build_domain_page` 本来就会跳过空组，代码零改动） |
| `pet/festival/module.toml` | +3 / −2 | 声明注释改为实情（两键仍登记在键表里，因为这就是本模块的配置面；但无控件、无读点） |
| `pet/settings_page_guide.py` | +1 / −2 | 删「你的生日」的组描述（组已不存在，防腐烂用例会红）；「怎么提醒」的描述去掉"播动画"（那个承诺已撤） |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_self_talk_periodic_setting.py`（**新增**） | +303 / −0 | 15 例：默认关 + 键真的在 `_initial_data()`；每宠作用域（两个键集都含它、全局保存不把它写进 `config.json`）；`SlotRoutedConfig` 保存 → **全新 Config**（= 重启）读回；`reload()` 跟上磁盘（两个方向）；5 组脏值归一；设置行只有一行开关、落在自言自语标签、随「气泡自言自语」显隐、voice 未激活时不出现、保存两个方向都写回；运行时关着零朗读 + 开着念同一句（正反对照） |
| `tests/test_festival_dead_settings.py`（**新增**） | +254 / −0 | 8 例：两个无效控件（行 + 控件对象）都不存在；「你的生日」卡与组描述一起消失、`SECTION_GUIDE` 无过期条目；保存不再写这两个键（其余 11 键照旧）；**反方向守卫**：剩下 9 项平铺行每一条都真有运行时读点；3 组历史值（正常 / 脏值 / 显式 null）+ 设置页保存后磁盘字节不变 + 重启再读一致；键与默认值的兼容契约 |
| `tests/test_config_schema.py` | +7 / −0 | 白名单键集快照加 `self_talk_periodic_speak`；变更记录补一条（含"两条可见入口撤除、键集快照不变"的理由）。**断言强度未变**（仍是精确集合相等） |
| `tests/test_festival_settings_layout.py` | +23 / −16 | 见下表逐条 |
| `tests/test_settings_page_guide.py` | +6 / −6 | 见下表逐条 |
| `tests/test_menu_layout.py` | +3 / −2 | 见下表逐条 |
| `tests/test_desktop_pet_features.py` | +3 / −2 | 见下表逐条 |

### 既有断言改写逐条说明（**没有删任何断言，只改事实**）

| 位置 | 原文 | 现文 | 理由 |
|---|---|---|---|
| `test_festival_settings_layout.FLAT_KEYS` | 含 `festival_reminder_animation` / `festival_birthday` | 去掉两项 | 这两行已撤除；清单仍逐条钉"哪些行平铺可见"，只是行集合随产品事实变化 |
| 同上 `SECTION_TITLES` | `("何时提醒","提醒哪些日子","怎么提醒","你的生日","少用项")` | 去掉「你的生日」 | 该卡只有一行（生日），行撤了卡也撤；`build_domain_page` 本就会跳过空组，留着断言等于钉一个不存在的空卡 |
| 同上 `CONFIG_KEYS` | 13 键 | 11 键 | 写回白名单跟着产品走：没有控件就不写回（否则按残留控件值盖回用户关掉的值） |
| 同上 `test_apply_writes_exactly_the_same_thirteen_keys` | 函数名 thirteen | 改名 `…same_eleven_keys` + docstring 记录变更理由 | 断言本体（写回顺序精确相等）一字未动 |
| 同上 `test_controls_and_round_trip_are_unchanged` | 用 `birthday_edit` 当"改脏再回滚"样本 | 改用 `speak_check` + `times_edit` | 样本控件撤除了，但用例要钉的是"apply 写回 + refresh 回滚"这条路径，换同路径上的另一个控件，断言强度不变（改为三项值都验） |
| `test_settings_page_guide.test_voice_and_festival_domains_split_into_groups` | 卡片标题含「你的生日」、行归属表含该卡与两键 | 去掉这三处 | 同上：钉的是"每张卡的每一行都在"，撤掉的卡与行不再存在 |
| `test_menu_layout.test_voice_domain_owns_only_tts_rows` | 精确相等的分组标题清单含「你的生日」 | 去掉该项（仍是**精确相等**） | 同上；顺序断言保持逐条可比 |
| `test_desktop_pet_features.test_modern_settings_panel_uses_sidebar_and_includes_ai_settings` | `issubset` 清单含「你的生日」 | 去掉该项 | 同上 |
| `test_config_schema`（两份快照） | — | 只**新增**该键 | 这是本批新增的持久键，快照必须跟上；节日两键仍留在快照里（键未删） |

### 先红后绿

| 阶段 | 命令 | 结果 |
|---|---|---|
| A 红 | `pytest -q tests/test_self_talk_periodic_setting.py`（实现前） | **12 failed / 3 passed**：`KeyError`-级的 `_initial_data` 缺键、`PER_PET` 不含该键、新的 `Config` 读回 `False`、`reload` 丢值、`AttributeError: 'ModernSettingsDialog' object has no attribute 'self_talk_periodic_speak_check'`、行不存在。3 条绿的是运行时守卫（关着零朗读 / 开着念同一句 / voice 未激活时无行——最后一条在实现前是空过的，实现后才成为真判据） |
| A 绿 | 同上（实现后） | **15 passed** |
| B 红 | `pytest -q tests/test_festival_dead_settings.py`（实现前） | **6 failed / 2 passed**：两个无效行/控件仍存在、「你的生日」卡仍在、「怎么提醒」描述还写着播动画、保存仍写这两键、可见行数仍是 11（应 9）、脏值被设置页强制转型（`"yes"` → `True`、`12345` → `"12345"`）。2 条绿的是"键与默认值仍兼容"这一半（本批刻意不删键） |
| B 绿 | 同上（实现后） | **8 passed** |

## 三、性能分析

环境：Windows 11 / Python 3.13.7 / PySide6（offscreen）/ 空闲机器；命令都是
`QT_QPA_PLATFORM=offscreen python - <<'PY' … PY`，样本量写在每行里。

| 测量 | 命令/口径 | 数字 |
|---|---|---|
| `Config.reload()` 全量往返（160 键主配置） | n=200，同一实例反复 `reload()` | 中位 **2.381 ms**（p10 2.065 / p90 3.328 / min 1.863 / max 155.035）——成本由目录锁 + `json.loads` + 三方合并构成 |
| 本批在该路径上新增的工作 | `_bool_or_default` 单次 n=200 000 | **0.274 µs/次**，每次 reload/构造各 **1 次** ⇒ 对 2.381 ms 的往返是 **≈0.011%**（其余新增只有一次 dict 查表与白名单元组里多一个字面量） |
| 每宠保存往返（`SlotRoutedConfig.save()`，含新键） | n=20，真档案文件 | 中位 **3.58 ms**（一次目录锁 + 一次原子替换；多一个键的成本是 dict 里多一项） |
| 真实设置对话框构造 | n=7，`ModernSettingsDialog(Config(tmp), include_ai=True)` | 基线中位 **1059.8 ms** → 本批 **1070.2 ms**（+10.4 ms，**在噪声内**：基线 1014–1088、本批 1042–1149） |
| 结构差（确定性，替代噪声里的时序） | `findChildren(SettingRow)` | 基线 **270 行** → 本批 **269 行**（撤 2 行 + 加 1 行 = **净 −1 行**）；单行边际成本实测 **约 0.82 ms** ⇒ 预期净变化 ≈ −0.8 ms（≈ −0.08%） |
| 节日设置页构造（撤 2 行 + 1 个空组） | n=30 | 基线中位 **9.615 ms** → 本批 **8.633 ms**（**−0.98 ms / −10.2%**） |

逐条回答交付纪律要求的四问：

1. **稳态开销**：运行期读点**没有变**（`pet/voice/self_talk.py` 一行没改，仍是每次周期一拍
   `cfg.get()` 一次）。新增的稳态成本 = 配置表里多一个布尔键（≈80 字节）+
   设置页多一行控件（对话框构造期 ≈0.82 ms，关闭即释放）。
2. **新增路径成本与触发频率**：新增路径只有两条——① 配置 reload/构造时多一次
   `_bool_or_default`（0.274 µs，触发频率 = reload 次数，通常每次设置保存 1 次）；
   ② 设置页构造时多构造一行（0.82 ms，触发频率 = 打开设置页）。零新增热路径。
3. **有无新的系统调用 / 网络 / 磁盘 / 线程**：**无**。改动只增加：一个配置键、一行
   `ToggleSwitch`、一次 `config.set()` 写回、一次白名单元组字面量；读写仍是原有的
   目录锁 + 原子替换，没有新增任何文件、端口、`QTimer` 或线程（`diff` 里没有
   `QTimer`/`threading`/`Thread` 的新增行；本批也没有新的 `import` 之外的模块依赖）。
4. **内存有无增长**：一个布尔键（≈80 字节/进程）+ 设置页一行控件（对话框关闭即析构）。
   另外**减少**了两行控件与一个空卡片。

## 四、实机运行记录

### 1. 端到端探针（真实文件 / 真实路由 / 真实 Config，offscreen Qt）

命令：`cd /d/dsh-pet-wt-pipe && QT_QPA_PLATFORM=offscreen python - <<'PY' …`（脚本内容 = 用
`SlotRoutedConfig` 建 slot-1 设置面 → 构造真实 `ModernSettingsDialog` → 勾选 → `_write_config()`
→ 读盘 → 新建一份每宠配置面 → 走运行时闸门）。

```
1) 行存在: True | 默认勾选: False
2) 保存: True
3) 档案值: True | 主配置有该键: False
4) 运行期 periodic_speak_enabled: True | 让路原因: ''
5) 朗读送入: True ['今天也要认真工作呀。']
```

读法：第 1 行 = 默认关且行在；第 3 行 = 值落进**每宠档案**、没有落进主配置（单真值）；
第 4/5 行 = 重启后那只宠的配置面读回 True，周期那一拍把这一句送进音频通道。

### 2. 结构差实测（同一脚本在两棵树上跑）

```
[BASELINE] rows = 270 | has periodic row: False | animation row: True  | birthday row: True
[NEW]      rows = 269 | has periodic row: True  | animation row: False | birthday row: False
```

### 3. 聚焦回归（17 个文件，`QT_QPA_PLATFORM=offscreen … -p no:cacheprovider`）

```
$ cd /d/dsh-pet-wt-pipe && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_self_talk_periodic_setting.py tests/test_festival_dead_settings.py \
    tests/test_festival_settings_layout.py tests/test_config_schema.py \
    tests/test_settings_interaction_tabs.py tests/test_settings_default_marks.py \
    tests/test_settings_copy_lint.py tests/test_architecture.py tests/test_pet_profiles.py \
    tests/test_settings_slot_config_route.py tests/test_self_talk_periodic_speak.py \
    tests/test_click_self_talk_speech.py tests/test_festival.py tests/test_settings_ia_first_cut.py \
    tests/test_settings_compat_layering.py tests/test_settings_pet_tabs.py \
    tests/test_settings_search_aliases.py
........................................................................ [ 16%]
........................................................................ [ 32%]
........................................................................ [ 48%]
........................................................................ [ 64%]
........................................................................ [ 81%]
........................................................................ [ 97%]
............                                                             [100%]
444 passed in 246.84s (0:04:06)
```

另有两条夹具在不同的对话框形态下断言分组标题，单独跑过：

```
$ … pytest -q tests/test_menu_layout.py::test_voice_domain_owns_only_tts_rows \
              "tests/test_desktop_pet_features.py::test_modern_settings_panel_uses_sidebar_and_includes_ai_settings"
2 passed
```

`tests/test_pr_report_discipline.py`（本报告的三个必备章节 + `INDEX.md` 登记）+ 两条分组标题夹具：

```
$ … pytest -q tests/test_pr_report_discipline.py \
              tests/test_menu_layout.py::test_voice_domain_owns_only_tts_rows \
              "tests/test_desktop_pet_features.py::test_modern_settings_panel_uses_sidebar_and_includes_ai_settings"
........................................................................ [ 15%]
…
........................................................................ [ 95%]
...................                                                      [100%]
451 passed in 15.63s
```

### 4. ruff 与 diff 卫生

```
$ cd /d/dsh-pet-wt-pipe && python -m ruff check pet tests/test_self_talk_periodic_setting.py tests/test_festival_dead_settings.py
All checks passed!
```

`git diff --check` 语义（本树无 `.git`，用 `git diff --no-index --check <基线> <本树>` 逐文件）：

```
（16 个改动文件 + 2 个新文件，全部无输出 = 无行尾空白 / 无冲突标记）
```

### 5. 未能自动验证的部分（照实登记）

- **真实 GUI 目视**：本批未截图、未用 `windows` 平台插件做几何断言；新行沿用既有
  `SettingRow` + `ToggleSwitch`（无新控件类型、无新 QSS），显隐走既有依赖机制，
  但"在 800×560 与 1.5 倍字体下这一行是否换行/裁切"**没有实机截图证据**。
- **真实出声**：`speak_periodic_self_talk` 的落点是宿主注入桥 `on_self_talk_speak`
  （= `AppShell.speak_self_talk`），本批用替身计数验证"送进去了"，**没有真实合成与播放**；
  合成后端是否可用与本次改动无关（同点击朗读）。
- 全量 `pytest` 与 `python -m pet` 按本批约束**未执行**。

## 五、未做点与边界

1. 没有给「周期气泡朗读」增加任何第二层旋钮（语速/音色/音量仍归音频通道，归属唯一）。
2. 没有把两个节日兼容键从 `Config` 里删除，也没有迁移清除它们的历史值——撤的只是
   可见入口；`reset_to_defaults()` 仍会把它们归回默认（这是 reset 的既有语义）。
3. `floor`：`festival_reminder_animation` / `festival_birthday` 现在**既无控件也无读点**，
   等于"仓库里没有任何用户能改变的路径"。若将来要做节日动画或生日提醒，应作为**新功能**
   走 GATES 的准入（映射表 / 日期口径 / 素材可用性先定死），而不是把这两键原地复活。
4. `self_talk_periodic_speak` 的每宠作用域意味着全局 `config.json` 里不会出现它；
   若某条运维脚本按全局键读它，会读不到——这是每宠键的既有口径，不是本批新增约束。
5. **本批未改但应跟进的（都在允许清单之外，故按纪律不动）**：
   - `docs/SETTINGS-CHANGE-GATES.md` 的「变更记录」缺本批一条（新增 1 键 + 撤 2 个可见入口
     属该文件的适用面，但那不在本批允许修改的文件里）；
   - `AGENTS.md` 的结构行预算表里 `pet/modern_settings_dialog.py` 仍写「实测 2687」，
     本批实测 **2689**（预算 2690 未变）；
   - `pet/config.py:1567` 那句「生日进『动态节日』…（见 festival_animations）」指向一个
     **不存在的模块**——本批已把这段注释改成实情（`config.py` 在允许清单内）。
