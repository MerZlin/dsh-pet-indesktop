# PR 报告：肥鱼助手 A5 —— 设置三区、高级层与记录页键盘可达（2026-10-29）

批次：`DS-UNIFIED-ROADMAP-2026-10-29.md` §5 的 A5「设置与记录」——三区与高级层；轮数只显示
真实可选值（去掉会被夹到 8 的 12）；删除失效记忆入口；记录菜单可键盘到达。

本批最关键的一条不是新控件，而是**一个此前没人核过的谎**：设置页那个「12」按钮从来不是可选
项。运行时上限是 `pet/chat/agent_tools.py:73` 的 `MAX_ROUNDS_LIMIT = 8`，设置页自己
`setRange(1, 8)`，所以 `setValue(12)` 被夹成 8 —— 用户按下去看到的是"我选了 12"，实际一直
按 8 跑。A5 把 12 从按钮集合里删掉，并在存量值超出范围时**写一句说明而不是给一个假按钮**。

证据目录 `.scratch/assistant-45-completion/`：`a5-red-before-2026-10-29.txt`（先红）、
`a5-acceptance-2026-10-29.txt`（后绿）、`a5-perf.json` / `a5-perf.py`（性能）、
`a5-ablation.py`（归因）、`a5-after-2026-10-29/`（39 张真机截图 + `meta.json`）、
`a5-widgets.py` / `a5-smoke.py` / `a5-tab-probe.py`（结构与键盘探针）。

## 1. 三区 + 高级层的最终形态（本批的"面"）

首屏四张卡 + 一层「高级」（默认收起）。行清单直接对着代码核过（`settings.py::_build`
第 643–740 行）：

| 卡（`GROUP_TITLES` 顺序） | 行键 | 控件 | 默认 |
|---|---|---|---|
| 位置 | `chat_agent_write_root` | `QLineEdit`（stacked） | 桌面 |
| 能力（恰好三行） | `chat_agent_tools` | `_AccentToggle` | 开 |
| | `chat_agent_write_enabled` | `_AccentToggle` | 开 |
| | `chat_agent_exec` | `_AccentToggle` | 开 |
| 免确认执行（即时生效） | `chat_agent_exec_trust_mode` | `_AccentToggle` + 行标题右端常显 `trust_state_label` | 关（逐条确认） |
| 表达 | `assistant_persona` | `QPlainTextEdit`（stacked，92px） | 空 |
| **高级**（`titled=False`，默认收起） | `chat_agent_tool_rounds` | `RoundsPicker`（3 / 5 / 8） | 5 |
| | `chat_agent_fs_roots` | `QLineEdit`（stacked） | 空 |
| | `chat_agent_exec_status` | 「查看」按钮（只读入口） | — |

实测（`a5-widgets.py`，offscreen，本次复跑）：

```
settings: sections = 5 ['位置', '能力', '免确认执行（即时生效）', '表达', '高级']
settings: SettingRow 实例 = 9
settings: QWidget 子控件总数 = 168
settings: 行键 = ['assistant_persona', 'chat_agent_exec', 'chat_agent_exec_status',
                  'chat_agent_exec_trust_mode', 'chat_agent_fs_roots',
                  'chat_agent_tool_rounds', 'chat_agent_tools',
                  'chat_agent_write_enabled', 'chat_agent_write_root']
tasklog: QWidget 子控件总数 = 17
```

`_Card` 加了 `titled=False`：高级层的"标题"是一枚**在卡外面**的可点展开钮（`高级 ⌄`），
收起时整张卡连标题一起消失，卡内不再重复一枚静态组名；`title()` 仍返回真名（分组真值只有
一份，视觉上不多一行重复文字）。

### 「没有新增任何偏好键」的对账

不是"我觉得没加"，是把两个真值元组与 HEAD 逐字比：

```
$ python - <<'EOF'   # 从 git show HEAD:pet/assistant/settings.py 与工作树各抽整块比对
FORM_KEYS: HEAD==working? True  (len 205 vs 205)
PERMISSION_KEYS: HEAD==working? True  (len 334 vs 334)
EOF
```

- `PERMISSION_KEYS` 7 键（`chat_agent_tools` / `chat_agent_tool_rounds` /
  `chat_agent_fs_roots` / `chat_agent_write_enabled` / `chat_agent_write_root` /
  `chat_agent_exec` / `chat_agent_exec_trust_mode`）**逐字未动**；
- `FORM_KEYS` 7 键（上面去掉 `exec_trust_mode`、加上 `assistant_persona`）**逐字未动**；
- 9 个行键 = `PERMISSION_KEYS` 7 + `assistant_persona` + 只读入口 `chat_agent_exec_status`
  —— 全部落在原来那两个元组里，**没有一个新键**；
- 高级层的展开态**不落盘**：`set_advanced_open()` 只写 `_advanced_open` 与
  `setVisible`，不写 `Config`、不算改动（`test_a5_the_advanced_layer_is_not_a_preference_and_holds_no_extra_keys`
  用 `cfg` 前后快照钉住）；收起不是丢弃——控件仍在、值照旧参与草稿
  （`test_a5_a_draft_in_the_advanced_layer_survives_the_page`）。

### 记忆组整组删除

`memory_note` 控件、`assistant_memory` 行键、`QLabel#assistantMemoryNote` 选择器全部消失
（`grep -rE "memory_note|assistantMemoryNote|assistant_memory" pet/assistant/` 现在只剩
**1 处命中**：`settings.py:16` 模块 docstring 那句「`assistant_memory` 类控件也不许加」——
它是这条规则的**声明**，不是控件也不是键；`assistant_styles.qss` 0 命中，旧选择器已删）。
删的理由不是"丑"，是**它指向的入口已经不存在**：那句
"记忆沿用对话的记忆开关（桌面设置 → AI 与对话 → 记忆）"在 `pet/chat/ai_settings_page.py`
的批 10C W4 之后就已经是死路（该文件注释写明"设置页不再有任何记忆入口"），A5 把整句话和
整个记忆组一起删掉——不再教用户走一条不存在的路。人设卡里那条重复的「任务记录」行同样撤掉，
`task_log_requested` 信号与页实例**保留**（它是页面之间唯一的"我要去记录页"接缝，删掉等于
把 `open_task_log` 的拥有权改到面板菜单里，那是另一件事）。

## 2. 修改文件说明

行数统计口径必须先说清：**这棵树没有逐批提交**，R1-A 的 A1–A5 全是同一份未提交工作树，
`git diff HEAD --numstat` 得到的是整条线的累计值（settings.py +263/−135、task_log.py
+185/−12、assistant_styles.qss +395/−190）。下表里的"A5 增删"是把 `git diff -U0` 的每个
hunk 拿出来**按内容归属**后相加：K4C 的工具标签、K7 的耗时列、K6B2 的关窗改名、10C W4 的
记忆入口撤除都不算在 A5 头上。

| 文件 | A5 增删（本批） | 规模 | 改了什么 / 为什么 |
|---|---:|---|---|
| `pet/assistant/settings.py` | **+261 / −133**（净 +128） | 1080 → **1208** | ① 三区 + 免确认单独一组（`GROUP_TITLES` 从"能力/位置/人设/记忆"改成"位置/能力/免确认执行（即时生效）/表达"）；② `ADVANCED_TITLE` + `advanced_toggle` + `advanced_card`（`titled=False`）+ `advanced_open()` / `set_advanced_open()` / `_on_advanced_toggled()`；③ `RoundsPicker.ROUNDS` `(3,5,8,12)`→`(3,5,8)`，新增 `_stored` / `overflow_label` / `overflow_note()` / `_sync_overflow_note()` / `_label_for()`（非预设值写「自定义 N」），`refresh()` 与草稿回填不再自己夹取（夹取只有 `_maximum` 一处）；④ 门禁组常显 `trust_state_label` + `_render_trust_state()`（读**已落盘**档位；`_render_status()` 与 `refresh_trust_toggle()` 各调一次，所以构造 / 重开 / 授权写盘成功都会让那句说明跟着走）；⑤ 删记忆组与那句失效引导、删人设卡里的「任务记录」行；⑥ `_Card` 改"发丝线分组"（`titled` 参数、`RAIL_TITLE_PX`、无第二层瓦片），行高 52→56、root spacing 12→18、页脚 spacing 10→12；⑦ `__all__` 补 `ADVANCED_TITLE` / `TRUST_STATE_CONFIRM` / `TRUST_STATE_ALWAYS` |
| `pet/assistant/task_log.py` | **+69 / −7**（净 +62） | 595 → **657** | ① `_TaskRow` 加 `setFocusPolicy(StrongFocus)`——`⋯` 平时藏着，藏着的控件进不了 Tab 链，所以键盘用户唯一的到达方式就是"先到这一行，按钮才出现"；② `focusInEvent` / `focusOutEvent` / `eventFilter`（收 `⋯` 自己的 FocusIn/Out）+ `_sync_menu_visibility()` + `_focus_inside()`：显隐理由从"只悬停"改成"悬停 / 焦点在本行内 / 菜单正开着"；③ `_menu_open` 与 `_show_menu` 的 `try/finally`——`QMenu.exec()` 会拿走焦点，这期间按钮不许自己收回去，否则菜单关掉之后焦点回不到一枚已经藏起来的按钮；④ `subtitle` 的 objectName `assistant-drawer-summary` → `assistant-page-summary`（抽屉在 A1 已撤，这行现在是任务记录**页**的副标题） |
| `pet/assistant/assistant_styles.qss` | **+48 / −11**（净 +37） | 1399 → **1436** | ① 新增 `QPushButton#assistantAdvancedToggle`（+ hover/focus）、`QLabel#assistantTrustState`、`QLabel#assistantRoundsOverflow`、`QFrame#assistantTaskLogRow:focus`（键盘焦点框——它同时是"这一行是当前行"的唯一视觉凭据）；② `QFrame#assistant-settings-card` 去掉浅色瓦片与圆角（`background: transparent`、删 `border-radius`），组与组靠标题/间距/发丝线分开；③ `QLabel#assistant-drawer-summary` → `#assistant-page-summary`；④ 删孤儿选择器 `QLabel#assistantMemoryNote`、`QPushButton#assistantTaskLogBtn`（+ hover）——控件都没了，留着就是死选择器。色值全部取自既有令牌，没引入新刻度 |
| `tests/test_assistant_settings.py` | **+322 / −17** | → 1061 | 新增 12 条 A5 用例（`test_a5_*`），改写 3 条既有用例（见下表） |
| `tests/test_assistant_s6.py` | **+198 / −0** | → 882 | 新增 7 条 A5 用例：行菜单在焦点上出现 / 焦点行的按钮不因鼠标离开消失 / 真实 Tab 链 行→`⋯`→下一行 / Space 能从键盘打开菜单 / 读取失败不装空态 / 截断写出"只显示最近的" / 副标题用页面语义名且 QSS 无孤儿 |
| `tests/test_assistant_panel.py` | **+42 / −2** | → 5616 | 新增 1 条（`test_a5_the_task_log_page_survives_losing_its_second_row_entry`，+35）；改写「轮数按钮集合」断言（+6/−1、+1/−1） |
| `tests/test_agent_timeline_dialog.py` | **+16 / −8** | → 394 | `test_settings_row_lives_in_the_assistant_drawer` 改成"助手侧没有这一行"的两侧对账（AI 设置页仍然没有） |
| `tests/test_settings_copy_lint.py` | **+15 / −11** | → 256 | `test_agent_timeline_row_passes_lint_without_whitelist` → `..._is_gone_and_still_needs_no_whitelist`：行没了，但"不许加白名单"的守卫留在检查面上 |
| `tests/test_assistant_memory_extract.py` | **+13 / −4** | → 436 | `test_settings_drawer_explains_the_memory_behaviour` → `..._has_no_memory_surface_at_all`：从"有一句说明"改成"没有控件、没有卡片、没有那句失效引导" |
| `docs/PR-REPORT-ASSISTANT-UI-A5-2026-10-29.md` | 新增 | — | 本报告 |
| `docs/INDEX.md` | +1 行 | — | 按新文档入场规则在「PR 报告存档」登记一行 |

未新增产品文件、未删除产品文件。`tools/assistant_ui_shot.py` **本批一行未改**
（`git diff HEAD -- tools/assistant_ui_shot.py` = 0 个 hunk；截图能力沿用 A1 之后的版本）。

### 被改写的既有断言（7 条，「原文 → 新断言 → 理由」）

| 用例 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_drawer_has_the_two_entry_buttons` → **`test_drawer_has_the_recipe_status_entry`** | `assert drawer.rows["chat_agent_timeline"] is not None`（同时钉「两个入口」） | `for key in RETIRED_AGENT_ROWS: assert key not in drawer.rows`（`RETIRED_AGENT_ROWS = ("chat_agent_timeline",)`），另保留 `drawer.rows["chat_agent_exec_status"] is not None` | 人设卡里那条只是**重复导航**，A5 撤掉；任务记录入口只剩顶栏「更多 › 任务记录」，页实例与信号都还在 |
| `test_drawer_copy_does_not_leak_markdown_emphasis` | `texts.append(drawer.memory_note.text())` | `texts.append(drawer.trust_state_label.text())` | `memory_note` 整组删除；同一用例要扫的"其他静态文案"换成免确认组的档位行（新文案同样要过 markdown 强调检查） |
| `test_drawer_groups_its_rows_into_four_white_cards` → **`test_drawer_groups_its_rows_into_titled_cards`** | `assert drawer.section_titles() == list(GROUP_TITLES)`（四张卡：能力/位置/人设/记忆） | `assert drawer.section_titles() == [*GROUP_TITLES, ADVANCED_TITLE]`，并补 `section_titles()[:4] == ["位置","能力","免确认执行（即时生效）","表达"]` | 四张卡改三区 + 免确认组，高级层是第五张（默认收起）；顺序按阅读顺序改由"位置"开头 |
| `test_b6_setting_rows_are_fifty_two_tall_and_split_by_a_hairline` → **`..._fifty_six_...`** | `assert row.minimumHeight() == 52` | `assert row.minimumHeight() == 56` | 第四版行高 56（组标题 + 说明 + 控件仍放得下）；与 root spacing 18、发丝线一起构成新的疏密。发丝线本身（1px `BORDER_SOFT`、左右内缩 14）一个字没动 |
| `test_b6_the_footer_puts_the_unsaved_note...` | `assert layout.spacing() == 10` | `assert layout.spacing() == 12` | 页脚红字与保存栏拉开间距（第四版整体节奏），警告不再像按钮的注释 |
| `test_rounds_are_a_segmented_picker_that_still_saves_the_number` | `assert sorted(picker.buttons()) == [3, 5, 8, 12]` | `assert sorted(picker.buttons()) == [3, 5, 8]` | 运行时上限 8（`MAX_ROUNDS_LIMIT`，设置页 `setRange(1, 8)`），12 从来选不中——留一个按下去就变成 8 的按钮是在骗人。**落盘语义不变**（仍是数字、默认 5、`save()` 后 `Config` 读到 8），这几条断言逐字保留 |
| `test_settings_row_lives_in_the_assistant_drawer` | `row = drawer.findChild(SettingRow, "settingRow_chat_agent_timeline")`；`assert row is not None` | `assert drawer.findChild(object, "settingRow_chat_agent_timeline") is None` | 助手侧那一行撤掉；用例仍**两侧对账**（AI 设置页也没有），"搬家搬到一半"的守卫保留 |

另有两条用例**改名 + 改写**（不改名会名不副实）：
`test_agent_timeline_row_passes_lint_without_whitelist` →
`test_agent_timeline_row_is_gone_and_still_needs_no_whitelist`（`next(row for ... "chat_agent_timeline")`
→ `assert drawer.findChild(object, f"settingRow_{key}") is None` + `assert key not in _ROW_WHITELIST`）；
`test_settings_drawer_explains_the_memory_behaviour` → `test_settings_drawer_has_no_memory_surface_at_all`
（`assert "记忆" in joined`／`assert "对话" in joined and "开关" in joined` → `assert "记忆" not in joined`／
`assert "AI 与对话" not in joined`／`assert "assistant_memory" not in drawer.rows`／
`assert "记忆" not in drawer.section_titles()`）。

**没有删除任何用例。** 20 条新增用例逐条可查（`grep -c "def test_a5_"`：settings 12、s6 7、panel 1）。

## 3. 性能分析

环境 Windows / Python 3.13.7 / PySide6 6.11.2 / `QT_QPA_PLATFORM=offscreen`。探针
`.scratch/assistant-45-completion/a5-perf.py`，原始样本 `a5-perf.json`。三档窗口
860×580 / 940×680 / 1200×800；每档**外层 20 个全新面板**，每个面板内预热 3 次后再采
（所以"首开"n=20、"热开"n=400、"展开/收起"各 n=200）；表里是 中位 / p95 / 极大值（ms）。

**设置页（五张卡，高级层的行也照旧建出来、只是不可见）**

| 路径 | 860×580 | 940×680 | 1200×800 |
|---|---|---|---|
| 首开（含懒建） n=20 | **22.889** / 26.391 / 26.435 | **23.013** / 28.807 / 36.813 | **23.694** / 25.301 / 26.352 |
| 热开（进页+返回） n=400 | **2.551** / 4.741 / 8.422 | **2.890** / 5.561 / 8.857 | **3.437** / 6.144 / 11.483 |
| 高级层展开 n=200 | **0.670** / 3.448 / 5.258 | **0.700** / 4.044 / 7.858 | **0.680** / 4.503 / 9.093 |
| 高级层收起 n=200 | **0.098** / 0.383 / 1.971 | **0.128** / 0.561 / 2.161 | **0.106** / 0.477 / 1.589 |

**任务记录页（30 条任务 / 60 步）**

| 路径 | 860×580 | 940×680 | 1200×800 |
|---|---|---|---|
| 首开 n=20 | **67.856** / 74.826 / 77.613 | **68.008** / 72.474 / 72.909 | **68.152** / 70.443 / 74.280 |
| 热开 n=400 | **61.579** / 67.330 / 75.158 | **61.922** / 68.273 / 151.935 | **62.967** / 68.072 / 83.202 |
| `refresh()` n=400 | **61.764** / 67.430 / 103.654 | **61.938** / 68.705 / 99.911 | **61.840** / 68.433 / 84.373 |

逐条回答 AGENTS.md 要求的四个问题：

1. **稳态开销**：设置页热开 2.55–3.44 ms、记录页热开 61.6–63.0 ms —— 两者都是**用户动作上
   的路径**（点一次进页），不是每帧/每回合路径。A5 没有给任何"每次都会跑"的路径加东西：
   `_sync_menu_visibility()` 只在悬停/焦点/菜单三件事上被调，`refresh()` 里没有新增调用。
2. **新增路径成本与触发频率**：高级层展开 **0.67–0.70 ms**（p95 3.4–4.5），收起
   **0.10–0.13 ms**（p95 0.38–0.56）——纯 `setVisible`，零动画，只在用户点「高级」时付一次。
   记录页的键盘部分（焦点事件 → 一次 `setVisible`）比它更便宜：`setFocusPolicy` 本身是
   0.67 µs/次（见下），`_focus_inside()` 只问一次 `QApplication.focusWidget()` 与
   `isAncestorOf()`，都是 O(深度)。
3. **系统调用 / 网络 / 磁盘 / 线程**：**0 新增**。设置页与记录页都是读配置 + 建控件，不发
   网络、不写盘（除用户点「保存」/ 授权那一拍，那是既有路径）。实测（本次补测，inline
   探针，940×680）：
   ```
   threads before/after: 1 1
   panel timers: [('-', 120, False), ('-', 300, False), ('-', 90, False), ('-', 100, False)]
   settings drawer timers: []
   tasklog page timers: []
   ```
   即：**设置页 0 个 `QTimer`、任务记录页 0 个 `QTimer`**；面板上那 4 个不是 A5 加的
   （A5 一行未改 `panel.py`；120/300/90/100ms，且都未在跑）。`a5-perf.json` 里每个尺寸的
   `threads` 也是 `{"before": 1, "after": 1}`。（注：该 JSON 的两段测量写同一个 `timers`
   键，最后只留下记录页的 `page_timers: []`，设置页那一段被覆盖，所以上面这一组是我另跑
   一次补的实测。）
4. **内存**：新增 4 个状态字段（`AssistantSettingsDrawer._advanced_open`、
   `RoundsPicker._stored`、`RoundsPicker.overflow_label`、`_TaskRow._menu_open`）+ 3 个新
   控件（`trust_state_label`、`advanced_toggle`、`advanced_card`），其余是常量字符串
   （`ADVANCED_TITLE` / `TRUST_STATE_*`）。**行数 11 → 9（净 −2）**：出的是记忆那 1 行与
   人设卡里的「任务记录」1 行，一个都没新增；其余 9 行全部原地保留，其中 3 行（轮数 /
   额外可读目录 / 配方与执行状态）搬进高级层。不随回合增长。

**归因（`.scratch/assistant-45-completion/a5-ablation.py`，n=50、预热 5）**

```
rows = 30
row_build_x30      : {'n': 50, 'median_ms': 14.447, 'max_ms': 22.268}
refresh_total      : {'n': 50, 'median_ms': 18.196, 'max_ms': 26.589}
focus_policy_x1000 : {'n': 50, 'median_ms': 0.669, 'max_ms': 0.911}
```

两个读数要分开看：这个探针的 `refresh_total` 是**未上屏**的 drawer（没有 `show()`、只
`processEvents()` 一次）＝18.20 ms，而且它的行只有 1 个工具（perf 那边是 2 个）；上表
61.6–63.0 ms 是**真实显示中的面板**（含布局与滚动吸附）。两者口径不同，**只用来做内部
归因，不能与上表相减**。它回答的是"62 ms 的结构长什么样"：在未上屏口径里 **30 个
`_TaskRow` 的构造占 14.45 ms（79%）**，读盘与挂载只占剩下 3.75 ms —— 所以 A5 在记录页上
没有优化这块（也不该由 A5 优化，K7 的耗时列与行构造才是那 14 ms 的来源），只是**别让它变差**：
新增的焦点策略是 **0.669 ms / 1000 次 = 0.67 µs/次**，一页 30 行＝**0.02 ms/整页**。

## 4. 实机运行记录

**后绿（执行者收口全量，`a5-acceptance-2026-10-29.txt` 原文）**

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    <R1-A 收口清单>
........................................................................ [  6%]
…（15 行进度点略）
.................................................................       [100%]
1113 passed in 145.64s (0:02:25)
```

改动前同一条命令是 **1100 passed**（执行记录值，本次未复跑）。这里有一个**对不上的数**
必须写明而不是糊过去：新增 20 条用例、改写 7 条（改写不改变计数），按算术应是 **+20**，
实测只有 **+13**。可能的解释是两次数出来的文件清单不同（基线是本批改动前的同一条命令，
但**两份记录的文件清单都没有落盘**，`a5-acceptance-2026-10-29.txt` 只有进度点与
summary），我没有办法在不动全量的前提下复算——所以**不做解释，只登记矛盾**：
**1113 = 实测原文**，**1100 = 上游记录**，两个数都按原样引用，谁也不拿来推另一个。

**先红（`a5-red-before-2026-10-29.txt`，23 failed / 243 passed in 54.33s）**

```
FAILED tests/test_assistant_settings.py::test_drawer_has_the_recipe_status_entry
FAILED tests/test_assistant_settings.py::test_drawer_copy_does_not_leak_markdown_emphasis
FAILED tests/test_assistant_settings.py::test_drawer_groups_its_rows_into_titled_cards
FAILED tests/test_assistant_settings.py::test_a5_the_first_screen_is_three_zones_plus_the_trust_group
FAILED …::test_a5_the_advanced_layer_starts_collapsed_and_reveals_its_rows
FAILED …::test_a5_the_capability_zone_keeps_only_the_three_master_rows
FAILED …::test_a5_the_expression_zone_drops_the_duplicate_task_log_navigation
FAILED …::test_a5_the_memory_group_is_gone_and_leaves_no_stale_pointer
FAILED …::test_a5_the_trust_group_always_states_the_effective_tier
FAILED …::test_a5_a_failed_trust_write_keeps_the_state_line_honest
FAILED …::test_a5_the_rounds_buttons_are_only_the_values_runtime_can_keep
FAILED …::test_a5_a_non_preset_rounds_value_shows_up_as_custom
FAILED …::test_a5_an_out_of_range_stored_rounds_value_is_shown_honestly
FAILED …::test_a5_the_advanced_layer_is_not_a_preference_and_holds_no_extra_keys
FAILED tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover
FAILED …::test_a5_the_focused_row_keeps_its_menu_button_when_the_mouse_leaves
FAILED …::test_a5_the_row_menu_opens_from_the_keyboard
FAILED …::test_a5_the_subtitle_is_named_for_the_page_not_the_retired_drawer
FAILED tests/test_assistant_panel.py::test_a5_the_task_log_page_survives_losing_its_second_row_entry
FAILED tests/test_assistant_panel.py::test_rounds_are_a_segmented_picker_that_still_saves_the_number
FAILED tests/test_agent_timeline_dialog.py::test_settings_row_lives_in_the_assistant_drawer
FAILED tests/test_settings_copy_lint.py::test_agent_timeline_row_is_gone_and_still_needs_no_whitelist
FAILED tests/test_assistant_memory_extract.py::test_settings_drawer_has_no_memory_surface_at_all
23 failed, 243 passed in 54.33s
```

典型失败原文（逐条都能对上"产品还没改"）：

```
E   ImportError: cannot import name 'ADVANCED_TITLE' from 'pet.assistant.settings'
E   AssertionError: assert ['能力', '位置', '人设', '记忆'] == ['位置', '能力', …, '表达', '高级']
E     At index 0 diff: '能力' != '位置'      Right contains one more item: '高级'
E   AttributeError: 'AssistantSettingsDrawer' object has no attribute 'trust_state_label'
E   AssertionError: assert '记忆' not in ['能力', '位置', '人设', '记忆']
E   AssertionError: (3, 5, 8, 12)
E   assert (3, 5, 8, 12) == (3, 5, 8)
E   assert 'chat_agent_timeline' not in {'chat_agent_tools': <…_AccentToggle…>, …}
```

**本次补测的聚焦复跑（主树，`QT_QPA_PLATFORM=offscreen`，主树当时另有全量在跑）**

```
$ python -m pytest -q -p no:cacheprovider tests/test_assistant_settings.py \
    tests/test_agent_timeline_dialog.py tests/test_settings_copy_lint.py \
    tests/test_assistant_memory_extract.py
77 passed in 12.53s

$ python -m pytest -q -p no:cacheprovider tests/test_assistant_s6.py -k "a5 or task_log or tasklog"
13 passed, 13 deselected in 2.01s

$ python -m pytest -q -p no:cacheprovider tests/test_assistant_panel.py -k "a5 or rounds or segmented"
3 passed, 171 deselected in 3.19s
```

（第三条命中的是 `test_a5_the_task_log_page_survives_losing_its_second_row_entry`、
`test_rounds_are_a_segmented_picker_that_still_saves_the_number`、
`test_b2_exhausted_rounds_never_shows_a_bare_completion`——最后一条是既有用例，被 `rounds`
这个词带进来的，顺带证明轮数相关路径都在绿。）

**先红里"没红"的四条，据实登记**：20 条新增用例里有 4 条没出现在红记录中——
`test_a5_a_draft_in_the_advanced_layer_survives_the_page`（草稿在高级层里改了一半再收起，
值仍在；这条钉的是既有草稿机制，从构造上就该是绿的）、
`test_a5_tab_walks_from_a_row_into_its_own_menu_button`、
`test_a5_a_read_failure_is_never_dressed_up_as_an_empty_state`、
`test_a5_a_truncated_day_says_the_list_is_only_the_recent_ones`（后两条钉的是 `task_log`
早有的读失败/截断行为，是守卫）。红记录本身没有时间戳，`tab_walks` 按代码必须先有可聚焦的
行才可能通过，所以**不下"它当时就该红"的结论**，只把事实写在这里。

**真实键盘链（`a5-tab-probe.py` 原文，本次复跑）**

```
tab 链：
   ('QScrollArea', 'assistantTaskLogScroll')
   ('_TaskRow', 'assistantTaskLogRow')
   ('QPushButton', 'assistantTaskLogMenu')      ← 行后面紧跟着的就是它自己的 `⋯`
   ('_TaskRow', 'assistantTaskLogRow')
   ('QPushButton', 'assistantTaskLogMenu')
   ('_TaskRow', 'assistantTaskLogRow')
   ('QPushButton', 'assistantTaskLogMenu')
   ('QPushButton', 'assistantTaskLogRefresh')
第一行的 ⋯ 可见： False                        ← 焦点已经离开那一行，按钮正确收回
```

这是**真实 Tab 键**走出来的（`QTest.keyClick(Tab)` → `QApplication.focusWidget()`），不是
`setFocus()` 走捷径。

**轮数三态（`a5-smoke.py` 原文，本次复跑）**

```
titles: ['位置', '能力', '免确认执行（即时生效）', '表达', '高级']
advanced open: False hidden: True
trust: 已生效：逐条确认
picker: [3, 5, 8] 5 ''
after open: True False True
custom: [1, 3, 5, 8] ['3', '5', '8', '自定义 1'] 1 ''
clamped: [1, 3, 5, 8] 8 '自定义 12（超过上限 8，实际按 8 执行）'
```

三态都在：① 默认可选 3/5/8，无说明；② 存量 1（范围内非预设）长出「自定义 1」按钮，读回来
仍是 1；③ 存量 12（超范围）夹到 8，并写「自定义 12（超过上限 8，实际按 8 执行）」——
**这一段是说明文字，不是按钮**（`overflow_label` 是 `QLabel`，不可点）。

**三档真机截图**：`.scratch/assistant-45-completion/a5-after-2026-10-29/`
（39/39 张 + `meta.json`，`QT_QPA_PLATFORM=windows`，70.2s）。`meta.json` 记录：屏幕
`H27T22S` 2560×1440、`device_pixel_ratio 1.0`、`QFont().family() = Microsoft YaHei UI`、
`QFontInfo(sans).family() = Microsoft YaHei UI`、`mono = Consolas`、`inFont_zh_on_sans: true`。
13 个状态（empty / single / running / long / fail-steps / fail-nosteps / stop / history /
settings / settings-advanced / tasklog / attach / confirm）× 3 档尺寸 = 39 张；其中
`confirm` 那 3 张是确认框本身（实测 520×323），其余 36 张是窗口尺寸。

本次亲眼复核两张（940×680）：`ai-settings-940x680.png` —— 首屏只有 位置 / 能力 /
免确认执行（即时生效）三组可见，免确认行标题右端常显「已生效：逐条确认」，页脚粘着
「保存 / 撤销改动」；`ai-settings-advanced-940x680.png` —— 「表达」之后是 `高级 ⌃`（展开
态），下面依次是工具轮数上限（分段 **3 / 5 / 8**，5 选中，**没有 12**）、额外可读目录、
配方与执行状态（「查看」）。中文全部正常字形，无方块。

**截图日志里的两条无关噪声，记录以免误判**：① 每次抓图都打一条
`助手摘要调度失败（已跳过）` + `AttributeError: '_FakeService' object has no attribute
'provider'`（`panel.py:4195`）——这是截图桩 `_FakeService` 缺 `provider` 属性，A5 没动
`panel.py`，与产品无关，39 张图全部正常产出；② `工作区已改动（… → …）但执行器的工作区在
本次进程内固定` 是既有的如实提示。

**同目录的 `a5-full-suite.log` 不是绿证据**：它 782 行、**没有 summary 行**，结尾是
faulthandler 的全线程转储，当时的当前线程停在
`tests/test_proactive.py:1427 in test_self_talk_yields_to_important_bubble`。它是另一次被
中断的全量尝试，与 A5 无关（A5 不碰 `pet/proactive`、不碰线程）；本批的绿证据只有
`a5-acceptance-2026-10-29.txt`。

**已知 flake**：`test_fix_completed_queued_then_stop_still_keeps_the_supplement` 在 CPU 争用
下会翻转（单跑必过），A1/A3/A4 报告均记录过，本批同样把它当噪声而不是产品缺陷。

## 5. 本批没做到的事（如实登记）

1. **12 的夹取上限仍是 8**。本批只把"按下去会被夹成 8 的按钮"从集合里去掉，并在存量超范围
   时写一句说明；把上限抬到 12 要改 `agent_tools` 的循环与每回合预算，是另一件事（而且直接
   抬上限会让现有的存量 12 变成"真的跑 12 轮"，不是 UI 批能决定的）。
2. **「自定义 N」按钮一旦长出来就不会收回**。`RoundsPicker.setValue()` 只 `_add_button`、
   从不删按钮：同一页实例里先 `setValue(1)` 再 `setValue(12)`，按钮集合是 `[1, 3, 5, 8]`
   （`a5-smoke.py` 实测），那个「自定义 1」会留到页面销毁为止。这是**既有行为**（旧版同样
   只加不减），A5 没动它；后果是"用户存过一个非预设值、之后又改回 5，界面上仍挂着一个再也
   选不中的自定义档位"。要根治需要在 `ROUNDS` 之外的按钮上做增删（重建按钮段），属独立一刀。
3. **高级层的展开态不落盘**（有意）：每次进页都收起，常改轮数的用户每次要多点一下。真要记
   住需要一个"界面态"存储点（不是偏好键），本批不引入。
4. **键盘可达只覆盖到"打开菜单"**：行 → `⋯` → Space 打开菜单有真实用例；菜单里选「复制摘要」
   那一步用的是 `QMenu` 自带键盘支持，没有专门用例钉住（`test_a5_the_row_menu_opens_from_the_keyboard`
   故意把 `build_menu` 换成桩，只钉"菜单真的被打开过一次 + 开着时按钮不收回"）。
5. **`pet/chat/ai_settings_page.py` 里 `chat_memory_*` 控件对象仍然存在**（10C W4 起不进布局、
   不可见、只为把用户旧值原样写回）。A5 只删掉助手侧那句指向它的**失效引导**，没动那个文件。
6. **未验证**：125% / 150% 缩放与放大字体（本机 DPR=1.0 / 96dpi，只测三档窗口尺寸）；暗色
   （助手没有暗色分支）；混合 DPI 双屏；真实输入法下的 Tab 顺序。
7. **记录页 62 ms 的构造成本没优化**（30 行 ≈14.4 ms + 上屏布局），归因已给出，属 K7/后续批次。
8. 本报告只写 `docs/` 下两个文件（本报告 + `INDEX.md` 一行），**没有动任何产品代码或测试**；
   批次实现与测试的落地是 A5 执行者与主线在 2026-10-29/30 完成的。
