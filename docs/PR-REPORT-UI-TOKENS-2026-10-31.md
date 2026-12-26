# 界面令牌六条：把「说不清哪里丑」落成 QSS（2026-10-31）

工作树 `D:/dsh-pet-wt-pipe`（**不是 git 仓库**：增删行数由动手前 `cp` 的基线
`.scratch/assistant-45-completion/ui-tokens-baseline/` 用
`git diff --no-index --numstat` 数出来；`git diff --no-index` 是只读命令）。

**基线**：上一批 `docs/PR-REPORT-ASSISTANT-UI-POLISH2-2026-10-31.md`（它把"差亿点意思"
量成了数字，但六条修法全在 QSS 里、当时被禁改）。本批只做它 §4.3 那六条。
**范围**：4 个文件（QSS 1、实现 1、测试 2）。
**关联**：POLISH2 报告 §4.3；`pet/assistant/theme.py`（令牌真源）。

一句话结论：

- **组标题不再和行标题一个字号**：13 → 15（行标题仍 13），组名终于比它下面第一行
  标题高一档；`settings.py` 里读字号的令牌同步换成 `HEADER_TITLE_PX`，程序读数与
  上屏同一个数。
- **「高级」回到组标题那条左轴**：`padding-left` 8 → 1，钮内文字偏移 **9px → 2px**，
  它和别的组标题的左缘差 **9px → 2px**（剩下 2px = 1px 内边距 + 1px 边框）。
- **悬停看得见了**：行悬停底色 Δ14/255 → **Δ22/255**（`(241,242,247)` → `(233,237,245)`，
  三档一致）。
- **焦点行有底色了**：改前只有 1px 主色线、行内 12px 处**无任何底色**；现在
  `PRIMARY_SOFT` 铺底 + 细线做边界，焦点环仍是 `(73,95,153)`。
- **两处语义写清了**：`min-height` 的**真值是 QSS**（`TASK_ROW_HEIGHT` 只是同值读数），
  `#assistantTaskLogEmpty` 是空态的**说明**行（标题是另一枚 `assistant-empty-title`）。
- **首屏覆盖没有退化**：860×580 与改前**逐行一致**；940×680 的「免确认执行」整行
  连说明仍在首屏内（这一条差点栽掉，见 §2.2 的中间态实测）。
- **代价**：设置抽屉构造 **+0.86 ms**（三对配对的中位，+1.7%…+3.3%，与同批噪声同量级）；
  悬停重绘反而**便宜了 0.09 ms**（不透明底色比 8% alpha 混合快），焦点重绘 **+0.05 ms**。

---

## 1. 修改文件说明

| 文件 | 增删 | 行数 | 改了什么 / 为什么 |
|---|---:|---|---|
| `pet/assistant/assistant_styles.qss` | +35 / −8 | 1690 → 1717 | 六条里的 1–4 与 5/6 的**注释**（§1.1） |
| `pet/assistant/settings.py` | +17 / −5 | 1353 → 1365 | 组标题字体令牌同步 + 页码节奏补偿（§1.2） |
| `tests/test_assistant_visual_tokens.py` | +207 / −1 | 1268 → 1474 | 6 条新用例（§1.3） |
| `tests/test_assistant_settings.py` | +37 / −3 | 1331 → 1365 | 1 条新用例 + 1 处既有断言改写（§1.3） |

**没有新增产品模块、没有新增颜色令牌、没有新增偏好键、没有新增设置项、没有新增
依赖、没有新增阴影 / 动画 / 定时器 / 线程 / 网络 / 磁盘写。** `theme.py`、
`panel.py`、`turn.py`、`cards.py`、`commands.py`、`plan_card.py`、`ask_card.py`、
`slash_palette.py`、`task_log.py`、`pet/agent_link/**`、`pet/overlay_shell.py`、
`pet/chat/**`、`tests/test_architecture.py` 与四个骨架行预算文件**一字未动**。

### 1.1 `pet/assistant/assistant_styles.qss`

**(1) 组标题字号 13 → 15**

```css
QLabel#assistant-card-title { color: __INK__; font-size: 15px; font-weight: 600; }
```

15 就是 `theme.HEADER_TITLE_PX`（不是新数字），行标题 `#settingLabel` 仍是 13 ——
差一档。改前两者同为 13/600，组名和它下面第一行标题平起平坐，层级只能靠分组线说。

**同一角色的另一处也一起改了（本批唯一一处"超出六条字面"的改动，理由写在下面）**：
`QPushButton#assistantAdvancedToggle { font-size: 13px → 15px }`。这枚钮**就是高级一层的
组标题**——`settings.py` 的原注释写着「高级一层的"组标题"就是这枚展开钮：它必须和其它
组的标题走同一套节奏」，`_Card` 对它是 `titled=False`（卡内不显示静态组名）。只把
`QLabel` 升到 15 而把这枚钮留在 13，等于凭空造出一个"比别的组标题小一档的组标题"。

**(2) 「高级」左内边距 8 → 1**

```css
QPushButton#assistantAdvancedToggle { padding: 2px 8px → 2px 8px 2px 1px; }
```

改前它的文字被右推 9px（= `padding-left` 8 + 边框 1），比其它组标题右缩出去一截。
右内边距留 8 是为了 hover 的底色仍然包住文字（POLISH2 §4.3 第 2 条给的就是这个值）。

**(3) 行悬停底色 `__HOVER__` → `__PRIMARY_SOFT__`**

改前 `rgba(73,95,153,0.08)` 压在白底上实测 `(241,242,247)`、Δ14/255 —— 肉眼几乎
看不出，"鼠标底下是哪一行"全靠 `⋯` 出现；`PRIMARY_SOFT`（#E9EDF5）Δ22/255，与分组头、
选项药丸同一档。**用的是既有令牌，没有新增颜色。**

**(4) 焦点行加底色**

```css
QFrame#assistantTaskLogRow:focus { background: __PRIMARY_SOFT__; border: 1px solid __PRIMARY__; }
```

改前只有那 1px 主色线（整页最重的一笔），而行本身既无底色也无描边 —— 只有框、没有块。
现在"当前行"由底色承担，细线只做边界。**行高与内边距一个像素没动**（`min-height: 44px`
与 `TASK_ROW_HEIGHT = 44` 都还在），所以焦点态子控件位移仍是 **0 / 0**（新增的
`background` 不参与布局）。

**(5) `min-height` 的真值写明**

`QFrame#assistantTaskLogRow` 那条规则的注释里写清：**QSS 是所有者**（polish 时覆盖
`setMinimumHeight()`，实测代码设 48、`minimumHeight()` 读回 44），
`task_log.TASK_ROW_HEIGHT` 只是与它同值的读数令牌，改一侧必须同时改另一侧。
（`task_log.py` 侧本来就有同义注释，但它不在本批允许清单里；**真值这一侧在 QSS 里，
所以写在 QSS 里**，这也是题面给的"二选一"。）

**(6) `#assistantTaskLogEmpty` 的语义写明**

选的是"语义（说明行）"这一支，不新增 `#assistantTaskLogEmptyTitle`：
空态标题今天复用面板本体的 `#assistant-empty-title`（`INK`，字号由
`task_log.EMPTY_TITLE_PX` 给），说明行是 `#assistantTaskLogEmpty`（13px `INK_MUTED`）。
换成新对象名要改 `task_log.py` 的 `setObjectName` —— 那个文件本批禁改，所以按题面
另一支走：把两个 objectName 各自的角色写进 QSS 注释，并由用例钉住（§1.3 第 6 条）。

### 1.2 `pet/assistant/settings.py`

**(a) 组标题字体令牌同步（题面点名的"否则程序读数与上屏不一致"）**

```python
theme.sans_font(theme.RAIL_TITLE_PX → theme.HEADER_TITLE_PX, QFont.Weight.DemiBold)
```

`RAIL_TITLE_PX`（13）是**侧栏会话标题**那一档，`chrome.py:460` 仍在用，本批没动它；
`HEADER_TITLE_PX`（15）才是组标题该读的令牌。

**(b) 节奏补偿：`SECTION_TITLE_BELOW` 4 → 0（这一条是为了守住"首屏覆盖不许退化"）**

字号 +2 让组标题那枚 label 从 16 高长到 **19** 高（Windows 真机字族实测）：四张带标题的卡
各 +3px、高级那枚展开钮 +3px，合计 **+15px 页高**。实测这个"中间态"把 **940×680 上的
「免确认执行（完全授权）」整行挤到折叠线以下 4px**（改前它整行连说明完整可见，
证据 `.scratch/assistant-45-completion/ui3-coverage-interim-titlebelow4.txt`，页高 766）。

这 3px 的账从**标题自己的下间距**里出（`SECTION_TITLE_BELOW` 4 → 0）：

| 量 | 改前 | 中间态(4) | 现在(0) |
|---|---:|---:|---:|
| 设置页页高（windows QPA） | 751 | 766 | **746** |
| 860×580 「免确认执行」余量 | −95（被切） | −104 | **−92（被切，同改前）** |
| 940×680 「免确认执行」余量 | **+5（完整可见）** | −4（**被切，退化**） | **+8（完整可见）** |
| 1200×800 | 全部可见 | 全部可见 | 全部可见 |

选它而不是缩页顶留白（`GROUP_GAP_ABOVE` / `PAGE_MARGIN`）的理由：字号变大 → 它下面的
间距该收紧，这是排版的常规补偿；而"组标题到本组首行"正是这一个间距表达的关系。
页高因此比改前**少 5px**，三档首屏覆盖**逐行与改前一致**。

### 1.3 测试

**新增 7 条**（全部先红后绿，红证据 `.scratch/assistant-45-completion/ui3-red-before-2026-10-31.txt`）：

| 文件 | 用例 | 钉住什么 |
|---|---|---|
| `test_assistant_visual_tokens.py` | `test_ui3_the_group_title_reads_one_size_above_the_row_title` | `#assistant-card-title` 的 `font-size` == `theme.HEADER_TITLE_PX`(15)，且严格大于 `#settingLabel`(13)；高级钮同档 |
| | `test_ui3_the_advanced_toggle_text_starts_on_the_group_title_axis` | `padding` == `2px 8px 2px 1px`；**真面板**里 `SE_PushButtonContents.left()` == 2（改前 9），钮内文字与组标题左缘差 ≤ 2 |
| | `test_ui3_the_row_hover_is_the_primary_soft_tier_not_an_eight_percent_wash` | 声明 == `PRIMARY_SOFT`；**真行壳上屏取像素** == `(233,237,245,255)`；Δ22 逐数断言 |
| | `test_ui3_the_focused_row_carries_a_background_under_its_ring` | `:focus` 有 `background: PRIMARY_SOFT` + `border: 1px solid PRIMARY`；常态行仍 `transparent` |
| | `test_ui3_the_row_min_height_owner_is_declared_in_the_qss` | 规则头上的注释含「真值 / TASK_ROW_HEIGHT / min-height」，且 `min-height` == `TASK_ROW_HEIGHT` |
| | `test_ui3_the_empty_state_names_the_description_and_the_title` | `#assistantTaskLogEmpty` 注释写明是「说明」；说明 13px `INK_MUTED`、标题 `INK`；两枚 label 的 objectName 各归其位、字号不同 |
| `test_assistant_settings.py` | `test_ui3_the_card_title_font_is_the_header_title_token` | **不挂样式表**地建抽屉 → 读到的就是代码侧的值，必须 == `HEADER_TITLE_PX`（QSS 覆盖会掩盖 13/15 的分歧，所以必须这样测） |

**既有断言改写 1 处、删除 0 处**：

| 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_assistant_settings.py::test_b6_group_titles_are_ink_thirteen_semibold` → 改名 `test_b6_group_titles_are_ink_and_semibold` | `assert font.pixelSize() == 13, font.pixelSize()` | `assert font.pixelSize() == theme.HEADER_TITLE_PX, font.pixelSize()` | B6 证的是"组标题不是主蓝小字"：**颜色（`INK`）与字重（600）两条判据一个字没动**，13 只是当时的字号快照；字升到 15 之后快照失效。函数名里的 `thirteen` 同步去掉——名字不该撒谎 |

（同一条用例的 `assert not card.graphicsEffect()` 保留：本批零阴影。）

---

## 2. 性能分析

环境：Windows 11 / Python 3.13.7 / PySide6 6.11.2 / 16 逻辑核；`QT_QPA_PLATFORM=offscreen`
（与 POLISH2 / A5 同口径；几何量另在 `QT_QPA_PLATFORM=windows` 上复量）。测量期间同机
有 python 进程在跑（**主树 `D:/dsh-pet-wt-main` 正在跑全量 pytest**，题目已声明），
绝对值偏保守；**改前/改后是同一台机、同一支脚本、同一档 n、交替跑的配对**。

### 2.1 设置抽屉构造（本批唯一的"该变贵"的地方）

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/ui-polish2-sbench.py
```

（`ui-polish2-sbench.py` 是上一批的探针，**原样使用、一字未改**，所以数字与 POLISH2 表同源。）

| 配对 | 改前 | 改后 | Δ |
|---|---:|---:|---:|
| ① | 25.96 ms | 26.40 ms | **+0.43** |
| ② | 25.33 ms | 27.28 ms | **+1.94** |
| ③（严格交替跑） | 27.86 ms | 28.72 ms | **+0.86** |

测量顺序如实写：改后连跑两轮（26.40 / 27.28）、改前连跑两轮（25.96 / 25.33），①②是这两组
按位置配的对；③是**当轮交替**跑的（先改后、立刻改前），它是对配对方法本身的交叉验证。
三对的符号一致（改后都更贵）。

**中位 +0.86 ms（+1.7%…+3.3%）**。代价来源就一处：4 枚组标题 label 从 13px 度量到 15px
（含 1 枚展开钮），以及一次 `addSpacing` 从 4 变 0（更便宜）。绝对水平在三对之间自己
就漂了 2.5 ms（改前 25.33 → 27.86），所以这个差值只能说到"与噪声同量级、方向一致"，
**不吹它是精确值**。

### 2.2 整页七个口径（`ui3-perf.py`，从 `ui-polish2-perf.py` 原样 cp，只改输出名与文件头）

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/ui3-perf.py
```

n=20（首开类）/ n=400（热开、渲染）；中位数（ms）：

| 用例 | 档 | 改前 | 改后① | 改后② | Δ① / Δ② |
|---|---|---:|---:|---:|---:|
| `settings_first_open` | 860 | 29.24 | 29.73 | 33.12 | +0.49 / +3.88 |
| | 940 | 31.30 | 31.26 | 28.17 | −0.04 / −3.13 |
| | 1200 | 31.01 | 32.79 | 33.31 | +1.78 / +2.30 |
| `settings_hot_open` | 860/940/1200 | 3.86 / 4.57 / 5.21 | 3.91 / 4.51 / 5.52 | 4.16 / 3.75 / 5.19 | ≤ ±0.82 |
| `advanced_expand` | 三档 | 0.85 / 0.88 / 0.90 | 0.87 / 0.86 / 0.94 | 0.90 / 0.84 / 0.92 | ≤ ±0.05 |
| `advanced_collapse` | 三档 | 0.19 / 0.21 / 0.23 | 0.21 / 0.21 / 0.23 | 0.23 / 0.18 / 0.22 | ≤ ±0.04 |
| `tasklog_first_open` | 860 | 31.36 | 27.12 | 26.98 | −4.24 / −4.38 |
| | 940 | 33.61 | 34.88 | 32.58 | +1.27 / −1.03 |
| | 1200 | 44.88 | 40.64 | 42.35 | −4.24 / −2.54 |
| `tasklog_hot_open` | 三档 | 6.09 / 6.23 / 7.31 | 5.46 / 6.43 / 6.98 | 5.52 / 5.56 / 7.16 | ≤ ±0.68 |
| `tasklog_render` | 三档 | 1.58 / 1.56 / 1.61 | 1.52 / 1.69 / 1.68 | 1.50 / 1.46 / 1.68 | ≤ ±0.13 |

**结论：任务记录页没有退化**（首开反而略好，但那 4 ms 是机器噪声——本批没碰它的布局，
只换了两个颜色）。设置页整页那 3–4 ms 与 §2.1 的 +0.86 ms 同源，其余是噪声
（同一配置两次自己差 3.9 ms，见 860 档 Δ① 与 Δ② 的符号相反）。

### 2.3 零新增常驻资源（同脚本打印，三档一致）

```
860x580 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
940x680 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
1200x800 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
```

零新增 timer / 线程 / 网络 / 磁盘写；控件数**一个没多**（本批只改声明与一处 spacing）。

### 2.4 单行重绘成本（新底色贵不贵）

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/ui3-paint.py
```

一条真行壳（`_TaskRow`）+ 上屏样式表，`grab()` = 一次完整重绘，700×120、每态 n=200、
两对交替：

| 态 | 改前（两对） | 改后（两对） | 结论 |
|---|---|---:|---|
| 常态 | 0.078 / 0.100 | 0.111 / 0.113 | 同档（无底色） |
| 悬停 | 0.214 / 0.193 | 0.119 / 0.112 | **快 0.09 ms**：不透明填充比 8% alpha 混合便宜 |
| 焦点 | 0.098 / 0.082 | 0.123 / 0.151 | **慢 0.04–0.07 ms**：多了一次铺底 |
| 悬停+焦点 | 0.209 / 0.194 | 0.104 / 0.137 | 快 0.07–0.09 ms |

这是 700×120（84 000 px）的面积；真行是 700×45，成本约 1/2.7 → 焦点态**每次约 +0.02 ms**。
触发频率：只在**悬停/焦点变化**时重绘一次，不是每帧。

---

## 3. 实机运行记录

### 3.1 先红后绿

实现之前（红证据 `.scratch/assistant-45-completion/ui3-red-before-2026-10-31.txt`）：

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_visual_tokens.py tests/test_assistant_settings.py -k "ui3"
```

```
7 failed, 87 deselected in 3.41s
E  AssertionError: 13px                     （第 1 条：组标题字号）
E  AssertionError: 2px 8px                  （第 2 条：高级钮内边距）
E  AssertionError: rgba(73, 95, 153, 0.08)  （第 3 条：悬停底色）
E  AssertionError: None == '#E9EDF5'        （第 4 条：焦点无底色）
E  AssertionError: '真值' in '/* 行**没有瓦片底色**…'（第 5 条：min-height 真值注释）
E  AssertionError: '说明' in '/* K7：合计耗时列…'      （第 6 条：空态语义注释）
E  AssertionError: ('位置', 13, 15)                    （第 1 条另一半：代码侧令牌）
```

实现之后同一命令：

```
7 passed, 87 deselected in 3.38s
```

（存档 `.scratch/assistant-45-completion/ui3-green-after-2026-10-31.txt`。）

**变异检验 3/3 咬住**（每次都只改一处，证明用例之间**互相独立**、不是一条用例替另一条兜底）：

| 变异 | 结果 |
|---|---|
| 悬停底色改回 `__HOVER__`（只这一处） | `1 failed, 5 passed` —— 只有第 3 条红 |
| `padding` 改回 `2px 8px`（只这一处） | `1 failed, 5 passed` —— 只有第 2 条红（存档 `ui3-mutation-padding-2026-10-31.txt`） |
| `settings.py` 换回 `RAIL_TITLE_PX`（只这一处） | `1 failed, 49 deselected` —— 只有代码侧那条红（存档 `ui3-mutation-code-title-token-2026-10-31.txt`） |

三次变异之后都用 `cp` 从 `ui-tokens-after-src/` 还原，`md5sum` 证明逐字节回到
`0d45a9d6…`（settings.py）/ `276df5dc…`（qss）。

### 3.2 验收

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_visual_tokens.py tests/test_assistant_settings.py \
  tests/test_assistant_s6.py tests/test_perf_guards.py
```

```
143 passed in 28.54s
```

相邻切面（面板 / 记录页功能 / 样式守卫 / 骨架行预算）：

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_panel.py tests/test_assistant_task_log_duration.py \
  tests/test_assistant_guards.py tests/test_architecture.py
```

```
253 passed in 67.33s
```

```
python -m ruff check pet/assistant/ tests/
All checks passed!
```

**未跑全量**：主树正在跑全量，题目禁止。

### 3.3 真机几何复量（`QT_QPA_PLATFORM=windows`，本仓硬纪律）

```
QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/ui3-probe.py <before|after>
```

三档一致（store：`ui-tokens-before-2026-10-31/probe.txt` / `ui3-probe-after-2026-10-31.txt`）：

| 读数 | 改前 | 改后 |
|---|---:|---:|
| 组标题字号 / 字高 / label 高 | 13 / 16 / 16 | **15 / 19 / 19** |
| 行标题字号（`#settingLabel`） | 13 | 13（没动） |
| 上一组末行底 → 组标题 | 33 | 33（没动） |
| 组标题 → 本组首行文字 | 28 | **27** |
| 组标题文字 x / 高级钮文字 x | 16 / 25（差 **9**） | 16 / 18（差 **2**） |
| 高级钮内文字偏移 / 钮高 | 9 / 23 | **2 / 26** |
| 记录页行高 / 节距 / 最小高 | 45 / 53 / 44 | **45 / 53 / 44（没动）** |
| 行悬停底色（压白后） | `(241,242,247)` Δ14 | **`(233,237,245)` Δ22** |
| 行焦点底色（压白后） | 无（transparent） | **`(233,237,245)` Δ22** |
| 焦点环像素 | `(73,95,153)` | `(73,95,153)`（没动） |

首屏覆盖（`ui3-coverage.py`，逐行"整行连说明完整可见"）：

```
改前  page=751   860: 位置+能力三行  940: +免确认执行(余量 +5)   1200: 同前
改后  page=746   860: 位置+能力三行  940: +免确认执行(余量 +8)   1200: 同前
```

**860×580 档覆盖与改前逐行一致**（题目点名的这一档）；940×680 那行仍然整行可见
（余量从 +5 变 +8，因为页高少了 5px）；中间态 −4 的反面证据留在 §1.2 与
`ui3-coverage-interim-titlebelow4.txt`。

### 3.4 截图（`QT_QPA_PLATFORM=windows`，真显示、中文字形正常）

```
QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/ui3-shots.py <before|after>
```

输出 `.scratch/assistant-45-completion/ui-tokens-shots-2026-10-31/{before,after}/`，
**五态 × 三档 = 15 张 × 2 组 = 30 张**，脚本每张都打印几何读数
（日志 `ui3-shots-{before,after}-2026-10-31.log`）。**逐张看过**，一个普通用户第一眼能
看出什么：

| 图 | 改前第一眼 | 改后第一眼 |
|---|---|---|
| `1-settings-first-940x680` | 「位置 / 能力 / 免确认执行」和下面的「写入目录 / 允许助手干活」**一样大一样粗**，只是位置高一点 | 组名**明显大一号**，一眼是四块，不是一列七行 |
| 同上（首屏覆盖） | 「免确认执行（完全授权）」整行连说明**完整可见** | **仍然完整可见**（页高 −5px 补回了字号的账） |
| `2-settings-advanced-940x680` | 「高级 ⌃」比上面的「表达」**小一档、右缩一截**，像另一类东西 | 「高级 ⌃」与「表达」**同字号、同左缘**，就是这一组的标题 |
| `5-tasklog-focus-940x680` | 焦点行只有一圈**细蓝框**，行里还是白底 | 焦点行是**一片浅灰蓝的块** + 一圈细框；`⋯` 露出；耗时列一个像素没动 |
| `3-tasklog-content-940x680` | 行悬停看不出底色（只有 `⋯` 出现） | 悬停行有浅灰蓝底（数值证据见 §3.3 的 Δ22） |
| `4-tasklog-empty-860x580` | 标题 15/600 深色 + 说明 13 灰（上一批的形状） | **一个字没改**（本批只把语义写进 QSS 注释） |
| `1-settings-first-860x580` | 位置 + 能力三行 | 覆盖**完全一致** |

**没改观 / 仍然存在的问题（如实写）**：组标题从 13 长到 15 之后，它与"上一组末行"的
距离仍是 33px、与"自己下面第一行"变成 27px —— 前者更大是对的（分组线在那儿），但
`27px` 已经是这枚字号下能接受的下限，再升字号就必须动 `SECTION_RULE_ABOVE`（会破坏
"组名属于下面那一组"的几何关系，用例 `test_ui2_the_advanced_header_belongs_to_the_rows_below_it`
钉的就是这条）。

---

## 4. 六条逐条交代

| # | 条目 | 状态 | 证据 |
|---|---|---|---|
| 1 | 组标题 13 → 15 + `RAIL_TITLE_PX → HEADER_TITLE_PX` | ✅ | §3.3 表（13/16/16 → 15/19/19）；用例 x2（QSS 侧 + 代码侧） |
| 2 | `#assistantAdvancedToggle` padding `2px 8px` → `2px 8px 2px 1px` | ✅ | 钮内偏移 9 → **2**、与组标题左缘差 9 → **2** |
| 3 | 悬停 `__HOVER__` → `__PRIMARY_SOFT__` | ✅ | Δ14 → **Δ22**（`(241,242,247)` → `(233,237,245)`），三档一致 |
| 4 | `:focus` 加 `background: __PRIMARY_SOFT__` | ✅ | 焦点取样点 transparent → `(233,237,245)`；焦点环不变 |
| 5 | `min-height` 与 `TASK_ROW_HEIGHT` 谁是真值 | ✅（写在 QSS 侧） | 规则头注释 + 用例逐字比对两处数值 |
| 6 | `#assistantTaskLogEmpty` 语义 | ✅（选"说明行"这一支） | 注释写明两层角色 + 用例钉 objectName/字号/颜色 |

**额外两步（不在六条字面里，单列出来请复核）**：

1. `#assistantAdvancedToggle` 字号 13 → 15（理由见 §1.1 第 1 条：它是高级一层的组标题，
   `settings.py` 的注释要求"和其它组标题走同一套节奏"）。
2. `SECTION_TITLE_BELOW` 4 → 0（理由见 §1.2(b)：不加这一步，940×680 的「免确认执行」
   会被挤出首屏 4px = 首屏覆盖退化）。

---

## 5. 未做 / 已知限制（别的批次请先读这一段）

1. **`#assistantTaskLogEmptyTitle` 没有新增**：题面给了"语义"和"新对象名"两支，本批选前者，
   因为换对象名要改 `task_log.py`（禁改）。将来若要换，QSS 那三行随 `setObjectName` 一起搬，
   并同步改 `test_ui3_the_empty_state_names_the_description_and_the_title`。
2. **高 DPI 没复测**（只在 100% 缩放下截图与量几何）。15px 逻辑像素在 1.25/1.5 下应当
   等比放大，但 §1.2 的"页高 −5px"是在 100% 下配平的，**高 DPI 请复量首屏覆盖**。
3. **`min-height` 的两处真值只做了"注释 + 同值断言"**，没有把 QSS 那一行撤掉让控件自己
   拥有（题面给的二选一，撤掉会改变真机行高 45 → 代码里设的 44，等于隐性改密度）。
4. **设置页首开 +0.86 ms 没有进一步优化**（可优化路径：把 4 枚组标题的 QSS `font-size`
   换成 `setFont` 一处令牌并撤掉 QSS 那条 —— 但 QSS 才是上屏真值，撤掉它会让"程序侧
   与上屏一致"这件事反过来失效；本批选了"两处同一个令牌"的简单做法）。
5. **真机 `python -m pet` 手动点一遍没做**（题目禁止跑）、**全量 pytest 没跑**（主树在跑）。
6. **悬停/焦点底色的对比度没有单独断言**：`tests/test_assistant_visual_tokens.py::test_intended_text_pairs_meet_contrast`
   里有 `(INK_MUTED, SIDEBAR_SOFT)`，但**没有** `(INK_MUTED, PRIMARY_SOFT)` 这一对；
   本批没加（加了对现在这套颜色会红），而是**如实记录**：悬停/焦点行里的次要灰字
   （时间列、工具行）对比度 `theme.contrast_ratio("#667085", "#E9EDF5") = **4.24**`，
   比白底的 4.97 低，**低于 4.5 的准入线**；正文 `INK` 在 `PRIMARY_SOFT` 上是
   `12.01 → 10.24`，仍然远超 7。**这是本批引入的一处真实退让**，修法二选一：
   悬停/焦点态把次要字改用 `INK`（要新增一条 `:hover QLabel#assistantTaskLogTime` 一类
   的派生规则），或把底色再调浅（要新令牌）；两者都超出六条，留给下一批。
   实测方式：`python -c "from pet.assistant import theme; print(theme.contrast_ratio('#667085','#E9EDF5'))"`。

### 冲突点（别的批次可能踩到）

1. **`#assistantAdvancedToggle` 现在是 15px**（与组标题同档）。任何按 13px 写死几何
   （钮高 23、文字右缩 8）的断言/截图都要改；钮高实测 23 → **26**。
2. **`SECTION_TITLE_BELOW` 现在是 0**。`test_ui2_the_advanced_header_belongs_to_the_rows_below_it`
   的"到下面那行的距离"实测 12 → 8（判据是 `below * 2 <= above`，余量还很大）。
   谁若把它当"标题下必须留 4px"来用，先读 §1.2(b) 的三档覆盖表。
3. **组标题字号 15 会在 860×580 上再挤掉一行**：本批是用 `SECTION_TITLE_BELOW` 4 → 0
   配平的（页高 751 → 746）。**任何再往首屏加东西的批次，先跑 `ui3-coverage.py`**。
4. **`test_b6_group_titles_are_ink_thirteen_semibold` 已改名
   `test_b6_group_titles_are_ink_and_semibold`**（`thirteen` 不再成立）。按旧名 grep
   会找不到。
5. **`theme.RAIL_TITLE_PX`（13）仍然是侧栏会话标题那一档**（`chrome.py:460`），本批没动；
   组标题改用 `HEADER_TITLE_PX`（15）。两个令牌不要再互换。
6. **`.scratch/assistant-45-completion/ui3-*.py` 是本批探针**（probe / coverage / shots /
   perf / paint），不参与测试收集；它们**故意不改**任何产品代码，只在换文件做 A/B 时
   用 `cp` + `md5sum` 自证还原。

---

## 6. 存档清单（都在 `.scratch/assistant-45-completion/`）

| 文件 | 是什么 |
|---|---|
| `ui-tokens-baseline/{assistant_styles.qss,settings.py,test_assistant_visual_tokens.py,test_assistant_settings.py}` | 动手前的基线拷贝（增删行数由它 `git diff --no-index --numstat` 数出） |
| `ui-tokens-after-src/{assistant_styles.qss,settings.py}` | 改后源码快照（A/B 与变异检验后用它逐字节还原：`276df5dc…` / `0d45a9d6…`） |
| `ui3-red-before-2026-10-31.txt` / `ui3-green-after-2026-10-31.txt` | 先红（7 failed）/ 转绿（7 passed） |
| `ui3-mutation-padding-2026-10-31.txt` / `ui3-mutation-code-title-token-2026-10-31.txt` | 两次单点变异（各只红一条） |
| `ui3-probe.py` + `ui-tokens-before-2026-10-31/probe.txt` + `ui3-probe-after-2026-10-31.txt` | 真机（windows QPA）几何/底色读数：三档 × 设置页/记录页 |
| `ui3-coverage.py` + `ui3-coverage-{before,after}-2026-10-31.txt` / `ui3-coverage-interim-titlebelow4.txt` | 首屏覆盖逐行余量（751 / 746 / 766 三个状态） |
| `ui3-shots.py` + `ui-tokens-shots-2026-10-31/{before,after}/*.png`（各 15 张）+ `ui3-shots-{before,after}-2026-10-31.log` | 五态 × 三档截图，每张都打印几何 |
| `ui3-perf.py`（从 `ui-polish2-perf.py` 原样 cp）+ `ui3-after-perf-2026-10-31.json` / `ui3-{before,after2}-perf-2026-10-31.txt` | 七个口径 × 三档的配对样本 |
| `ui3-{before,after}-sbench-2026-10-31.txt` + `ui3-paint-pairs-2026-10-31.txt` | 抽屉构造三对配对 / 单行重绘两对配对 |
| `ui3-acceptance-2026-10-31.txt` | 验收四件套输出（143 passed） |
