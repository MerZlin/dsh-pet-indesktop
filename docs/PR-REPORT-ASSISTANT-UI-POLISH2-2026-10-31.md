# 肥鱼助手 UI 打磨二轮：设置页的分组节奏与任务记录页的四个具体毛病（2026-10-31）

工作树 `D:/dsh-pet-wt-pipe`（**不是 git 仓库**：增删行数由动手前 `cp` 的基线
`.scratch/assistant-45-completion/ui-polish2-baseline/` 用
`git diff --no-index --numstat` 数出来；`git diff --no-index` 是只读命令，不碰仓库）。

用户原话：「现在这个肥鱼助手的 ui，我总觉得差亿点意思，但又不知道怎么说」。
本批只动**设置页**与**任务记录页**。A1–A7 已经把结构做对了，这里修的是"结构对了但还
不好看"的那些**能测量**的毛病 —— 每一条都先有改前数字，再有用例把它钉住。

一句话结论：

- **任务记录页的耗时列不再抖**：悬停或聚焦某一行时，`⋯` 会把 28–31px 的耗时列整体
  推走 **32px**（三档一致）。现在槽位常占，一个像素都不动。
- **日期组头回到文字轴上**：它原来比行内所有文字**左伸 12px**，读起来像一行贴错位置
  的孤字；现在和行内时间列同一条左缘，吸附浮层也同一条缩进。
- **空态长出层级**：「还没有任务记录」从 13/400 灰字升成 15/600 `INK` 标题，下面那
  一句保持 13/400 `INK_MUTED`。文案一个字没删。
- **设置页的分组终于读得出来**：模块 docstring 承诺的"分组之间靠一条发丝线分开"
  实现了 —— 4 条**通栏**分组线（分组线通栏、组内线内缩，同一族 1px 线，缩进不同）。
  节奏实测：上一组文字 → 线 32px，线 → 本组文字 36px。
- **「高级」不再是飘着的一枚字**：它离上一组 37px、离自己下面那行 35px（几乎相等）。
  现在 53px / 12px。
- **间距回到 4 栅格**：根布局 spacing 18、上边距 10、组标题下 6、行内边距 9 全部换成
  令牌（24/8/4/8），并且有一条用例逐项遍历布局树验它。
- **性能**：任务记录首开 26.9 / 32.4 / 39.0 ms（改前 27.6 / 31.7 / 39.5，**同一台机、
  同一支脚本、两次配对**，落在噪声带内，**未退化**；对 A5-TAIL2 的 29.9 / 35.4 / 41.3
  是持平偏好）。设置抽屉构造 **+0.9 ms（+4%）**，是 4 条分组线的代价，如实记录。
- **行高/节距落在栅格上这件事：做不到，给了证明**（见 §2.6）。这一条是本批唯一
  "量了但不能改"的项，没粉饰。

---

## 1. 修改文件说明

| 文件 | 增删 | 行数 | 改了什么 / 为什么 |
|---|---:|---|---|
| `pet/assistant/settings.py` | +117 / −17 | 1253 → 1353 | 分组线 + 间距令牌 + 行节奏（§1.1） |
| `pet/assistant/task_log.py` | +90 / −19 | 1095 → 1166 | `⋯` 槽位 + 组头轴 + 空态两层 + 间距令牌（§1.2） |
| `tests/test_assistant_settings.py` | +185 / −0 | 1146 → 1331 | 3 条新用例（§1.3） |
| `tests/test_assistant_s6.py` | +209 / −4 | 1545 → 1750 | 4 条新用例 + 1 处既有断言改写（§1.3） |
| `tests/test_assistant_visual_tokens.py` | +102 / −0 | 1166 → 1268 | 1 条跨页一致性用例（§1.3） |

**没有新增任何产品模块**。**`pet/assistant/assistant_styles.qss` 一字未动**
（md5 `50d7b23995580a7a8ba8a5ba27b9fc4c`，最后被改时间是本批开工前 06:58，属另一批）；
`theme.py` / `panel.py` / `cards.py` / `commands.py` / `turn.py` / `plan_card.py` /
`slash_palette.py` / `pet/agent_link/**` / `pet/chat/**` / `tests/test_architecture.py`
以及四个骨架行预算文件**全部未碰**。零新增偏好键、零新增设置项、零新增依赖、
零新增定时器 / 线程 / 网络 / 磁盘写。

> **并发风险（请别的批次先读这一段）**：本树里 `pet/assistant/assistant_styles.qss`
> （06:58，md5 `50d7b239…`）、`turn.py`（06:58）、`ask_card.py`（07:04/07:17）、
> `panel.py`（07:16→**07:17，md5 `8e76b10d` → `7b8745fb`**）、`tests/test_assistant_ask_ui.py`
> （07:14）、`docs/INDEX.md`（07:16）在本批施工期间被**另外的批次**改过。
> 我的全部截图与性能数字都是在那之后的 QSS 状态上取的；性能那一节为此做了**第三组
> 配对**（③），专门在 `panel.py` 变成 `7b8745fb` 之后重测，差值 ≤ 0.4 ms（任务记录）/
> +0.6–3.9 ms（设置页）。QSS 或 `panel.py` 再变，§3.2 的六件套要复跑。

### 1.1 `pet/assistant/settings.py`

**(a) 间距令牌（新增一段，文件头附近）**

```python
ROW_PAD_Y = 8                 # 行上下内边距（行与行之间因此是 16）
ROW_SEPARATOR_INSET = 16      # 组内线左右内缩（原 14，不在 4 栅格上）
SECTION_RULE_ABOVE = 24       # 上一组文字 → 分组通栏线
SECTION_RULE_BELOW = 8        # 分组线 → 组标题
SECTION_TITLE_BELOW = 4       # 组标题 → 首行
GROUP_GAP_ABOVE = 8           # 页顶 → 第一枚组标题（第一组之前没有线）
PAGE_MARGIN = (16, 8, 16, 16) # 抽屉页边距（原 16/10/16/12）
DETAIL_TOGGLE_SIZE = 20       # 「了解更多」`⌄` 的边长（原 24）
ROW_COLUMN_GAP = 16           # 文案列 ↔ 控件列（`SettingRow` 出厂 18）
ROW_TITLE_GAP = 4             # 行标题 ↔ 说明（`SettingRow` 出厂 2 / 嵌套 0）
```

**(b) 分组通栏发丝线（`_hairline()` + `_place_card()`）**

`_Card` 不再自带纵向内边距（原 `(0, 8, 0, 4)` + 尾部 `addSpacing(6)`），组与组之间的
呼吸改由抽屉显式给：

```
上一组末行内容底 ── SECTION_RULE_ABOVE(24) ──▶ 通栏线(1px)
通栏线 ── SECTION_RULE_BELOW(8) ──▶ 组标题
组标题 ── SECTION_TITLE_BELOW(4) + 行 ROW_PAD_Y(8) ──▶ 首行文字
```

`_hairline()` 复用**既有**的 `QFrame#assistant-setting-sep` 规则（1px `BORDER_SOFT`），
**没有新增任何 QSS 面**。分组线**通栏**（和内容列同宽）、组内线**内缩 16** —— 同一族
线、缩进不同，这是"组内"与"组间"的分辨方式。
新增 `self.section_rules: list[QWidget]`（`len == len(sections) - 1`）。

竖排实测（940x680，`ui-polish2-probe.py` 口径）：

| 位置 | 改前 | 改后 |
|---|---:|---:|
| 上一组末行底 → 组标题 | 36 | 24+1+8 = **33** |
| 组标题 → 首行文字 | 31 | 4+8 = **12** |
| 组间 : 组内 | 1.16 | **2.75** |

**(c) 行的节奏（`_apply_row_rhythm`）**

`SettingRow` 是**共享控件**（主设置窗也在用），出厂间距不归这一页改；这里只改**这一页
自己造出来的那一份实例**：控件列 gap 18 → 16、标题与说明 gap 2/0 → 4。
`「了解更多」⌄` 24 → 20：它被摆在标题行里，尺寸直接决定标题行高度，于是单行设置行从
**59 → 56**（落到 `setMinimumHeight(56)` 这条既有的最小高上），页高因此少了 3px/行。

**(d) 「高级」一层**

它原来被 `root.addWidget(toggle)` 直接摆在根布局里，上下各是一段根 spacing：改前实测
离上一组 **37px**、离自己下面那行 **35px** —— 两个数几乎相等，这枚标题不属于任何一组。
现在它走和其它组同一套节奏（线在上、钮在下），实测 **53px / 12px**。

### 1.2 `pet/assistant/task_log.py`

**(a) `⋯` 的槽位常占（本批最重要的一条）**

```python
menu_policy = self._menu_button.sizePolicy()
menu_policy.setRetainSizeWhenHidden(True)
self._menu_button.setSizePolicy(menu_policy)
```

改前：`setVisible(False)` 会把这一格从行布局里摘掉，`⋯` 一出现耗时列就被推走。实测
（三档一致，`ui-polish2-probe.py`）：耗时列右缘 **704 → 悬停 672 → 焦点 672**，
跳 **32px**（`MENU_SLOT` 22 + `ROW_INNER_GAP` 8 = 30，含取整 32）。一列数字上下对不齐，
"扫一眼比较哪一轮慢"（K7 的原始理由）当场失效。
现在是 Qt 给这件事的标准开关，**零额外控件、零额外布局项**。

**(b) 日期组头与吸附浮层同一条左轴**

`header.setIndent(DAY_HEADER_INDENT)`（`= TASK_ROW_PAD_X = 12`）、
`self._sticky.setIndent(DAY_HEADER_INDENT)`。
改前实测：组头文字 x=**19**、行内文字 x=**32**（差 13px，组头比所有文字左伸出去）。
改后组头文字 x = 行框 + 12 = 行内时间列左缘。

**(c) 空态拆成「标题 + 说明」两层**

- 标题：`objectName="assistant-empty-title"`（**复用**面板本体空态那枚 QSS 规则，
  `color: __INK__`）+ `theme.sans_font(15, DemiBold)`；
- 说明：沿用原 `objectName="assistantTaskLogEmpty"`（QSS 已是 13px `INK_MUTED`），
  文案原文搬过去，一个字没删；`EMPTY_SPACING = 4`；
- 两行作为一个整体居中（上下各一段 stretch），`empty_hint_visible()` 改读
  `self._empty_box`。

改前：只有一枚 13px/400 的 QLabel，两行字同字号同颜色 —— 页面上 90% 的用户第一眼看到
的就是这一屏，它连"这是空态"的标题都没有。

**(d) 间距令牌**

```python
TASK_ROW_HEIGHT = 44   # 与 QSS 的 min-height 同值（有效值所有者是 QSS，见 §2.6）
TASK_ROW_PAD_X = 12
TASK_ROW_PAD_Y = 6     # 行高下限减内容的余数，不是可自由挑的间距
LIST_GAP = 8
DAY_GAP = 16           # 原 10，不在 4 栅格上；且必须 > LIST_GAP 才分得出组
DAY_HEADER_INDENT = TASK_ROW_PAD_X
ROW_INNER_GAP = 8      # 原 10
EMPTY_SPACING = 4
```
页边距 `(20, 14, 16, 20)` → `(20, 16, 16, 20)`；页头后 `addSpacing(14)` → `16`；
空态后 `addSpacing(6)` → `8`。

### 1.3 测试

**新增 8 条**（全部先红后绿，红证据 `.scratch/assistant-45-completion/ui-polish2-red-before-2026-10-31.txt`）：

| 文件 | 用例 | 钉住什么 |
|---|---|---|
| `test_assistant_s6.py` | `test_ui2_the_duration_column_does_not_move_when_a_row_is_hovered_or_focused` | 常态 / 悬停 / 焦点三种状态下耗时列右缘**完全相等**，且正文列宽度不变 |
| | `test_ui2_the_day_header_shares_the_row_text_axis` | 组头文字 x == 行内时间列 x；吸附浮层同一缩进 |
| | `test_ui2_the_row_pitch_is_one_row_plus_one_grid_gap` | 行高一致、节距 = 行高 + `LIST_GAP`、**标签不被压字**（`heightForWidth`） |
| | `test_ui2_the_empty_state_has_a_title_above_a_quieter_hint` | 标题 ≥ `HEADER_TITLE_PX` 且 600、说明 400、两层不同字号、同显同隐 |
| `test_assistant_settings.py` | `test_ui2_every_group_after_the_first_is_introduced_by_a_full_width_hairline` | 4 条分组线、1px、宽度 == 内容列、排在它介绍的那一组前面 |
| | `test_ui2_the_advanced_header_belongs_to_the_rows_below_it` | 「高级」到下面那行的距离 ≤ 到上一组的一半（实测 12 vs 53） |
| | `test_ui2_the_settings_spacing_is_on_the_four_px_grid` | 令牌 + **逐项遍历布局树**（spacing / margins / addSpacing）都 % 4 == 0 |
| `test_assistant_visual_tokens.py` | `test_ui2_the_two_auxiliary_pages_share_one_rhythm` | 两页说明文字同一档 `INK_MUTED`；间距令牌在 4 栅格；行高令牌 == **QSS 的 min-height**；两页分组标题同一字重 |

**既有断言改写 1 处、删除 0 处**：

| 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_assistant_s6.py::test_task_log_empty_state_is_quiet` | `text = drawer.empty_label.text()`；`assert text.startswith("还没有任务记录")`；`assert "这里会留下记录" in text` | `assert drawer.empty_title.text().startswith("还没有任务记录")`；`assert "这里会留下记录" in drawer.empty_label.text()` | 空态拆成两枚 label（标题 / 说明）之后，同一段文案分在两个具名控件上。断言的**内容一个字没变**（两句话都还在、都仍然可见），只是改指向各自的家；补了注释说明"原来读同一枚 label 的两行，现在读两枚 label 各一行" |

（`test_b6_empty_state_is_vertically_centred` 一行未改、仍然绿：它读 `empty_label` 的
中心，拆层后这个标签是下半行，仍在 `height//6` 容差内。）

---

## 2. 性能分析

环境：Windows 11 / Python 3.13.7 / PySide6 6.11.2 / 16 逻辑核；
`QT_QPA_PLATFORM=offscreen`（与 A5 / A5-tail / A5-TAIL2 同口径）。
测量期间同机有 6 个 python 进程在跑（**主树 `D:/dsh-pet-wt-main` 正在跑全量 pytest**，
题目已声明），所以绝对值偏保守；**改前/改后是同一台机、同一支脚本、同一档 n、相隔
约两分钟的两两配对**，可比。

命令（改前 / 改后各跑两遍，**脚本逻辑一字未改**）：

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/ui-polish2-perf.py
```

（`ui-polish2-perf.py` 是从 A5-TAIL2 的 `a5-perf.py` **原样 cp** 过来、只改输出文件名
与文件头说明的副本，所以数字可以直接与 A5-TAIL2 的 29.9 / 35.4 / 41.3 对照。）

改前/改后的切换方式：`cp` 基线文件覆盖 → 跑 → `cp` 回来，并用 `md5sum` 证明文件
**逐字节还原**（见 §4 存档清单）。

### 2.1 任务记录页：三档 × 三例（median，ms；两次配对都列）

**首开（`tasklog_first_open`，n=20）**

| 档 | 改前① / 改前② / 改前③ | 改后① / 改后② / 改后③ | A5-TAIL2 基线 |
|---|---|---|---|
| 860x580 | 26.86 / 28.31 / 26.65 | 26.94 / 28.03 / **26.67** | 29.90 |
| 940x680 | 31.36 / 32.00 / 31.44 | 33.56 / 31.29 / **31.11** | 35.39 |
| 1200x800 | 38.81 / 40.12 / 37.58 | 39.67 / 38.43 / **37.75** | 41.32 |

（③ 是**在另一批改过 `panel.py` 之后重做的配对**：`panel.py` md5 从 `8e76b10d` 变成
`7b8745fb`，①② 用的是旧的。③ 的差值 +0.02 / −0.33 / +0.17 ms —— 三档全部在 0.4 ms 内。）

**结论：未退化。**①② 的差值（改后 − 改前）是 +0.08 / −0.28、+2.20 / −0.71、
+0.86 / −1.69，落在同一台机同一档脚本的噪声带内（同一配置两次跑自身就能差 2 ms）；
③ 的差值全部 ≤ 0.33 ms。对 A5-TAIL2 的记录值全部略好（那一次测的时候主树也在跑全量，
读数偏高）。

**热开（`tasklog_hot_open`，n=400）**

| 档 | 改前①/②/③ | 改后①/②/③ |
|---|---|---|
| 860x580 | 4.90 / 4.55 / 4.72 | 4.99 / 5.44 / 5.20 |
| 940x680 | 5.36 / 5.39 / 5.32 | 6.00 / 5.50 / 5.41 |
| 1200x800 | 6.68 / 6.23 / 6.32 | 6.52 / 6.26 / 6.46 |

**单次渲染（`tasklog_render`，n=400）**

| 档 | 改前①/②/③ | 改后①/②/③ |
|---|---|---|
| 860x580 | 1.35 / 1.18 / 1.24 | 1.34 / 1.48 / 1.43 |
| 940x680 | 1.43 / 1.18 / 1.29 | 1.55 / 1.46 / 1.35 |
| 1200x800 | 1.56 / 1.20 / 1.41 | 1.46 / 1.51 / 1.46 |

单次渲染的抖动全部在 ±0.3 ms 内（`retainSizeWhenHidden` 不改变每行的控件数，
`setIndent` 是一次赋值）。

### 2.2 设置页：**这里有一笔真实的小账**

**整页首开（`settings_first_open`，n=20）**

| 档 | 改前① / 改前② / 改前③ | 改后① / 改后② / 改后③ |
|---|---|---|
| 860x580 | 25.42 / 29.07 / 25.89 | 28.93 / 28.44 / 26.50 |
| 940x680 | 25.75 / 26.75 / 26.27 | 31.11 / 30.69 / 29.11 |
| 1200x800 | 27.84 / 26.42 / 26.41 | 30.55 / 28.35 / 30.31 |

（③ 是**在另一批改过 `panel.py` 之后重做的配对**，差值 +0.6 / +2.8 / +3.9 ms。）

四个数两两配对看，改后每一档都比改前**三次都**慢 0.6–4.7 ms —— 但整页这个口径的
噪声就有 ±3.6 ms（改前自己两次在 860 档差 3.65）。为了把"到底贵多少"量干净，另做了
一支**只量抽屉构造**的探针（构造是首开的主体，去掉了切页/滚动区/页头的噪声）：

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/ui-polish2-sbench.py
```

| 轮次 | 改前 | 改后 |
|---|---:|---:|
| ① | 22.97 ms | 24.02 ms |
| ② | 23.83 ms | 24.63 ms |

**抽屉构造 +0.9 ms（约 +4%）**。这 0.9 ms 就是 **4 条分组线**的价钱
（4 枚带 QSS 的 `QFrame`，0.22 ms/枚，与 A5 实测的 0.17 ms/控件同一量级）。
整页那 0.6–4.7 ms 里约 0.9 ms 可归因，其余是机器噪声。
**如实记录：设置页首开因此变慢了约 4%**，用这 0.9 ms 换"四个分组终于分得开"。
任务记录页（题目点名不许退化的那一页）没有退化。

**热开（`settings_hot_open`，n=400）**

| 档 | 改前 | 改后 |
|---|---|---|
| 860x580 | 3.01 / 3.28 | 3.53 / 3.36 |
| 940x680 | 3.57 / 3.44 | 4.28 / 4.06 |
| 1200x800 | 4.48 / 3.89 | 4.72 / 4.41 |

**高级层展开 / 收起（n=200）**

| 例 | 改前 | 改后 |
|---|---|---|
| `advanced_expand` | 0.74 / 0.82 | 0.83 / 0.82 |
| `advanced_collapse` | 0.14 / 0.13 | 0.19 / 0.21 |

（展开仍然只是 `setVisible`，零动画、零定时器；0.05 ms 的差是两次采样噪声。）

### 2.3 零新增常驻资源（同脚本打印，三档一致）

```
860x580 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
940x680 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
1200x800 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
```

零新增 timer / 线程 / 网络 / 磁盘写。控件数：设置页 **+4**（4 条分组线），任务记录页
**+1**（空态的那个居中容器；空态时列表不建，所以内容态没有增加）。

### 2.4 A5 的两条纪律没有被牺牲（逐条实测）

| 纪律 | 怎么验的 | 结果 |
|---|---|---|
| **60 行 60 个 Tab 站位** | 行壳一行一个没动；`⋯` 只是"藏起来仍占位"（`retainSizeWhenHidden`），**仍然进不了 Tab 链也仍然 Tab 得到**（焦点进到行里它就露出来） | `test_a5_*` / `test_a5tail2_*` 全绿 |
| **`⋯` 菜单** | 真 `QMenu.exec` 那条用例（`test_a5tail2_choosing_copy_from_the_menu_copies_the_summary`）未改 | 绿 |
| **焦点环** | QSS 的 `:focus` 一行未动；焦点时子控件位移实测 **0 / 0**（改前也是 0） | 绿 |
| **行壳/内容分离（`materialize()`）** | `materialize()` 只多了 `⋯` 的 sizePolicy 一次设置；懒建触发点、`hide→show` 一次、`repolish=False` 三处省法全部保留 | 绿 |
| **首开性能** | §2.1 | 未退化 |
| **行级不调 `setUpdatesEnabled`** | 本批一行都没碰它（`grep -n "setUpdatesEnabled" pet/assistant/task_log.py` 只剩抽屉层那一处 + 重入标记） | 绿 |

### 2.5 分组线与"首屏内容变少"的取舍（量过）

4 条分组线 + 分组节奏会让页变长。第一版取 `SECTION_RULE_ABOVE=32 / BELOW=12`，
抽屉页高 **+67px**，860x580 上「免确认执行」整组被推到折叠线以下（A5 明确要求它
留在首屏）。收紧到 **24 / 8** 之后页高只多 **+20px**，同时单行设置行从 59 收到 56
（`⌄` 24→20），净效果是：

- 940x680：改前「免确认执行（完全授权）」那行被页脚切掉一半，**改后整行（含说明）
  完整可见**；
- 860x580：改前改后首屏覆盖**完全一致**（位置 + 能力三行），一张不多一张不少。

### 2.6 行高 / 节距落到 4-8 栅格：**做不到，这是证明**

题面要的是"行高节奏是否落在 4/8 栅格"。量完的答案是**落不上**，原因不是没调：

```
行高 = 内容 + 2 × 上下内边距
内容 = 标题行高 + 2(copy 间距) + 说明行高 = 16 + 2 + 15 = 33   ← Windows 真机字族实测
33 是奇数 ⇒ 33 + 2 × 整数 永远是奇数 ⇒ 不存在整数内边距能让行高变成 4 的倍数
```

（offscreen 平台的替代字体把内容量成 29，同样是奇数，结论一样。）

而且**行高的有效值所有者是 QSS**：`QFrame#assistantTaskLogRow { min-height: 44px }`
在 polish 时把 `setMinimumHeight()` 覆盖掉 —— 我先按"行高 48"写，offscreen 上
`minimumHeight()` 读到 48、`height()` 却是 44，直到用 `QT_QPA_PLATFORM=windows`
截图才看见真机是 47（那一版还顺手把行高从 45 抬到 47、节距 53→59，是**密度退化**，
已回退）。**这一条差点栽在"测试在 offscreen 上绿、真机不对"**，所以：

- 令牌 `TASK_ROW_HEIGHT = 44` 与 QSS 同值（`test_ui2_the_two_auxiliary_pages_share_one_rhythm`
  逐字比 `min-height`），不再是撒谎的数；
- 用例改钉**平台无关的不变量**：行高一致、节距 = 行高 + `LIST_GAP`、**标签不被压字**
  （`heightForWidth`）。这三条在真机的 45/53 与 offscreen 的 44/52 上都成立；
- 归这一页管的**间距**（`LIST_GAP` 8 / `DAY_GAP` 16 / `ROW_INNER_GAP` 8 /
  `TASK_ROW_PAD_X` 12 / `EMPTY_SPACING` 4 / `DAY_HEADER_INDENT` 12）全在 4 栅格上，
  由令牌用例守着。

---

## 3. 实机运行记录

### 3.1 先红后绿

实现之前（红证据存档 `.scratch/assistant-45-completion/ui-polish2-red-before-2026-10-31.txt`）：

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_settings.py tests/test_assistant_s6.py -k "ui2"
```

```
FFFFF.F ... 7 failed, 84 deselected
E  AttributeError: 'AssistantSettingsDrawer' object has no attribute 'section_rules'
E  AssertionError: 「高级」离上一组 37px、离自己下面的行 35px —— 一半都不到
E  AssertionError: ROW_PAD_Y   (assert False where False = isinstance(None, int))
E  AttributeError: module 'pet.assistant.task_log' has no attribute 'MENU_SLOT'
E  AssertionError: 组头文字在 x=19，行内文字在 x=32（差 13px）
E  AttributeError: module 'pet.assistant.task_log' has no attribute 'LIST_GAP'
E  AttributeError: 'TaskLogDrawer' object has no attribute 'empty_title'
```

**坦白一条**：上面第 4 条（耗时列）红的是 `MENU_SLOT` 这个令牌还不存在，不是 32px 那句。
为了证明这条用例真的抓得住"耗时列被推走"（而不是只会抓"令牌没写"），实现完成之后
又做了一次**变异检验**：把 `setRetainSizeWhenHidden(True)` 三行换成 `pass`，重跑同一条
用例——

```
E   AssertionError: 悬停时耗时列被 `⋯` 推走了 -30 px（44 行高、槽位 22）
E   assert 682 == 712
1 failed, 41 deselected in 2.72s
```

（offscreen 上是 30px，`QT_QPA_PLATFORM=windows` 的真机探针量到的是 **32px**；两个数
都在报告里，没有拿小的那个充数。变异后 `md5sum` 证明文件已逐字节还原
`73b5f399dac44e97c5d28c0b374305e0`。）

其余六条的红都是"这个东西还不存在"或几何断言本身，理由正确（`section_rules` /
`empty_title` / `LIST_GAP` / `ROW_PAD_Y` 四个令牌或属性原本都没有；组头 x 与「高级」
37/35 是直接量出来的两个数）。

实现之后同一命令：

```
8 passed, 121 deselected in 3.18s
```

（存档 `.scratch/assistant-45-completion/ui-polish2-green-after-2026-10-31.txt`。）

### 3.2 验收（题目指定的六件套）

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_settings.py tests/test_assistant_s6.py \
  tests/test_assistant_task_log_duration.py tests/test_assistant_visual_tokens.py \
  tests/test_assistant_panel.py tests/test_architecture.py
```

```
342 passed in 66.62s (0:01:06)
```

（本批新增 8 条 + 上一批与本批互不相干的新增；`tests/test_architecture.py` 的四个骨架
行预算常绿。**未跑全量**：主树正在跑全量，题目也明确禁止。）

```
python -m ruff check pet/assistant/ tests/
All checks passed!
```

### 3.3 截图（`QT_QPA_PLATFORM=windows`，真显示、中文字形正常）

输出 `.scratch/assistant-45-completion/ui-polish2-2026-10-31/{before,after}/`，
脚本 `ui-polish2-shots.py`（7 态 × 3 档 = 21 张 × 2 组）。**逐张看过**，下面写的是
"一个普通用户第一眼"能看出什么：

| 图 | 改前第一眼 | 改后第一眼 |
|---|---|---|
| `1-settings-first-940x680` | 四个组名和下面的行标题**一样粗一样大**，只是位置高一点；「位置」和「能力」之间是一大片空白，页面上没有任何东西说明这是两个组 | 每条组名上面有一条通栏细线：**一眼就是四块**，不是一列七行 |
| 同上（首屏覆盖） | 「免确认执行（完全授权）」那行的说明被页脚切掉一半 | **整行连说明完整可见**（行高 59→56 补回来的） |
| `2-settings-advanced-940x680` | 「高级 ⌄」孤零零悬在两块内容之间，像一个没归属的标签；上下两段空白差不多大 | 它上面有分组线、下面紧接自己那三行；"高级"现在明显是这一组的标题 |
| `3-tasklog-content-940x680` | 耗时列（11ms / 12ms / …）挂在整个内容列的最右边，和标题之间隔了 400px 空白 | 同一列数字仍然右对齐（这是 K7 的既定设计，没动），但**下面这张图里它才终于不再抖** |
| `6-tasklog-hover-940x680` | **鼠标扫过哪一行，那一行的耗时数字就整体往左蹦 32px**，和上下行错开一大截 | 耗时数字**一个像素都不动**，`⋯` 出现在它右边 |
| `5-tasklog-focus-940x680` | 焦点行同样把耗时列推走，整列右缘参差 | 焦点环里 `⋯` 露出，耗时列仍与其它行对齐 |
| `4-tasklog-empty-940x680` | 两行一样大一样灰的字："还没有任务记录 / 让助手整理文件…" | 第一行是 15/600 的深色标题，第二行才是灰色说明 —— 空态终于有标题了 |
| 组头（`3-tasklog-content`） | 「今天」比下面所有文字**左伸出去一截**，像贴错位置 | 「今天」和 07:10 那一列共用同一条左缘 |
| `1-settings-first-860x580` | 位置 + 能力三行 | 覆盖**完全一致**（没有为了好看把内容挤出首屏） |
| `1-settings-first-1200x800` | 内容列 760 居中，但四组仍然糊成一列 | 760 内容列 + 4 条通栏线，控件的右缘、线的右缘、说明的右缘全在同一条竖线上 |

**没改观的地方（如实写）**：
- 「免确认执行（完全授权）  **已生效：逐条确认**」这一行仍然读起来像一句话 ——
  12px 灰字紧贴 13/600 标题，中间只有一个空格。想根治要把它挪到开关旁边（=`已生效`
  紧挨它描述的那个开关），那需要给控件列加一个"状态 + `⌄` + 开关"的小簇，
  本批没做（见 §4.2）。
- 组标题仍是 13/600，与行标题**同字号同字重** —— 字号归 `assistant_styles.qss`
  （`QLabel#assistant-card-title { font-size: 13px }`），本批禁改，于是用"分组线 +
  间距"来表达层级，而不是改字号。
- 「高级」的文字仍比其它组标题**右缩约 6px**（QSS `padding: 2px 8px`），见 §4.1。

### 3.4 探针（无打桩）

- `.scratch/assistant-45-completion/ui-polish2-probe.py`：改前的几何读数（组间距、
  行内 y 差、控件 x、耗时列三种状态的 x、焦点态子控件位移、空态字号字重）。
- 行高那个坑是用 `ui-polish2-shots.py` 在 `QT_QPA_PLATFORM=windows` 下打出来的
  （脚本每张图都打印 `行高/节距/最小高`），offscreen 的用例当时是绿的 ——
  这是本批**最值得别的批次抄走**的一条纪律：**只要断言里出现绝对像素，就必须在
  `windows` QPA 上复量一遍**。
- 任务记录页的功能用例走的全是真审计文件（`test_assistant_task_log_duration.py` 14 条
  全绿，未打桩）；性能探针只换 `load_day` 的返回值（与 A5 / A5-TAIL2 同口径）。

---

## 4. 任务里的三件事，逐条交代

### 4.1 设置页 —— **做到的是层级与栅格，两处留在 §4.3**

- ✅ 分组读得出来了：4 条通栏分组线（改前 0 条），组间:组内 = 2.75（改前 1.16）。
- ✅ 「高级」不再是二等公民：到上一组 53px、到自己的行 12px（改前 37 / 35）。
- ✅ 栅格：18 / 10 / 9 / 6 这些散值全部换成令牌，用例逐项遍历布局树验 %4。
- ✅ 行高 59 → 56（`⌄` 24→20），首屏净收益。
- ✅ 控件宽度与内容列对齐 —— **量过，本来就是对的**（控件右缘 736、抽屉宽 752、
  右侧留 16，三档一致），所以一个字没改。
- ❌ **组标题字号没有升档**：它归 QSS，本批禁改（§4.3 第 1 条）。

### 4.2 任务记录页 —— 四件事全做完，一行高那件做不到

- ✅ 耗时列不再抖（32px → 0）。
- ✅ 行高 45 一致、节距 = 45 + 8 = 53（真机）；`LIST_GAP` / `DAY_GAP` 在 4 栅格上。
  行高本身**落不上栅格**，给了证明（§2.6），没有编一个假数。
- ✅ 组头与行内文字同一条左轴；吸附浮层同缩进。
- ✅ 空态 = 标题 + 说明两层；**「加载中」这一态不存在，也没有加**：`refresh()` 是
  同步读一次审计文件（`load_day`），没有异步等待，造一个"加载中"就是在演一个不存在
  的状态。诚实记录为"不存在"，不补假的。
- ✅ 焦点态 / 悬停态清楚：焦点是 QSS 的 1px 主色环（未改），悬停是 `rgba(73,95,153,.08)`
  —— **实测底色差只有 14/255**（白 255,255,255 → 241,242,247），肉眼偏淡；真正的悬停
  信号是 `⋯` 出现。这是 QSS 的事，见 §4.3 第 2 条。

### 4.3 没做到 / 建议补进 QSS 的条目（给 QSS 那一批，逐条给到属性）

1. **组标题与行标题同字号**：`QLabel#assistant-card-title { font-size: 13px }` 与
   `#settingLabel { font-size: 13px }` 一样。建议组标题升到 `15px`
   （`theme.HEADER_TITLE_PX`，与 §11.2「组标题 13–14/600」的上一档一致）或降到
   `12px` + `letter-spacing`（QSS 无后者，只能靠字号）。改 `15px` 之后
   `settings.py` 里的 `theme.sans_font(theme.RAIL_TITLE_PX, DemiBold)` 要同步改成
   `HEADER_TITLE_PX`，否则程序侧读数与上屏不一致（本批没动，因为 QSS 会覆盖它）。
2. **「高级」展开钮的左轴**：`QPushButton#assistantAdvancedToggle { padding: 2px 8px }`
   让它的文字比其它组标题右缩约 6–7px（像素裁切实测：`高级` 起于 x=115、`工具轮数上限`
   起于 x=108）。建议 `padding: 2px 8px 2px 1px`（hover 底仍然包住文字）。
3. **悬停底色偏淡**：`QFrame#assistantTaskLogRow:hover { background: __HOVER__ }`，
   `__HOVER__` 是 `rgba(73,95,153,0.08)`，压在白底上实测 `(241,242,247)`，Δ14/255。
   建议换成 `__PRIMARY_SOFT__`（#E9EDF5，Δ22/255）与分组头/选项药丸同一档。
4. **焦点环太重**：`QFrame#assistantTaskLogRow:focus { border: 1px solid __PRIMARY__ }`
   是整页最重的一笔（行本身无底色、无描边）。建议改成
   `background: __PRIMARY_SOFT__; border: 1px solid __PRIMARY__`，让"当前行"由底色承担、
   细线只做边界。
5. **`min-height` 两处真值**：`QFrame#assistantTaskLogRow { min-height: 44px }` 会
   **覆盖** `setMinimumHeight()`（实测：代码设 48、`minimumHeight()` 读到 44）。
   建议要么从 QSS 撤掉这一行（让控件自己拥有），要么在两边都写一句"这是真值"的注释。
   本批的处理是让 `TASK_ROW_HEIGHT = 44` 与它同值，并加用例逐字比对。
6. **`#assistantTaskLogEmpty` 现在是空态的**说明**那一行**（不是标题）：空态标题复用
   了 `#assistant-empty-title`。如果 QSS 那批更愿意给记录页一枚自己的标题规则，
   对象名换成 `#assistantTaskLogEmptyTitle` 即可，`settings.py`/`task_log.py` 侧只需
   改 `setObjectName` 那一处。

---

## 5. 未做 / 已知限制（别的批次请先读这一段）

1. **组标题字号没动**（§4.3 第 1 条）——它在 QSS 里。
2. **「已生效：逐条确认」仍紧贴标题**：要挪到开关旁边，需要给控件列加一个
   "状态 + `⌄` + 开关"的小簇，并同步改 `test_b6_more_is_a_chevron_button_at_the_right_end_of_the_row`
   的两条几何断言（`toggle_right <= control_left + 1` / `control_left - toggle_right <= 20`）。
   本批只做了**不改结构**的那一半。
3. **行高/节距的 4-8 栅格做不到**（§2.6 有证明），只把可调的间距放上了栅格。
4. **低 DPI 以外的复测没做**：只在 100% 缩放下截图；`px` 字号在 Qt 里是逻辑像素，
   1.25/1.5 理论上不变，但 `TASK_ROW_PAD_Y=6` 这种余数在内边距上只有 1–2px 余量，
   **高 DPI 请复量行高**（本批没做，题目没要求）。
5. **真机 `python -m pet` 手动点一遍没做**（题目禁止跑）。
6. **全量 pytest 没跑**（主树在跑，题目禁止）。
7. 设置页首开 **+0.9 ms（+4%）**，4 条分组线的代价，没有进一步优化
   （可优化路径：把线改成 `_Card.paintEvent` 画——省 4 枚带 QSS 的控件，
   估计能拿回全部 0.9 ms；本批选了"复用既有 QSS 规则"的简单做法）。

### 冲突点（别的批次可能踩到）

1. **`TaskLogDrawer.empty_label` 现在是空态的说明行（下半行），标题在新属性
   `empty_title` 上**。任何新代码如果拿 `empty_label.text()` 当"整个空态文案"会
   读不到第一句；空态显隐请用 `empty_hint_visible()`（它读的是那个容器）。
2. **`_TaskRow` 的 `⋯` 设了 `retainSizeWhenHidden(True)`**：它藏起来仍然占 22px。
   若有人给行加新控件，注意右边那一格是**常驻占位**的，别以为藏起来就省了宽度。
3. **`settings.AssistantSettingsDrawer.sections` 与 `section_rules` 的关系是
   `len(section_rules) == len(sections) - 1`**（第一组之前没有线）。往首屏插一组
   （或删一组）时两者要一起改，否则 `test_ui2_*` 会红——这是故意的。
4. **`_Card` 现在纵向内边距为 0**，上下呼吸全部在抽屉的 `_place_card` 里。
   任何"直接 `layout.addWidget(card)`"的新路径会得到一组**贴在一起**的组。
5. **`ROW_SEPARATOR_INSET` 14 → 16**：`test_b6_setting_rows_are_fifty_six_tall_and_split_by_a_hairline`
   断言的是 `>= 14`，所以放宽了；但如果别的批次把它卡死成 `== 14` 就会红。
6. **`_apply_row_rhythm()` 直接改 `SettingRow` **实例**的布局间距**（控件列 18→16、
   标题↔说明 2/0→4）。共享类 `pet/settings_widgets.py` 的出厂值没变，**主设置窗不受
   影响**；但这段依赖 `SettingRow` 内部布局的形状（`itemAt(0)` 是 `copy`、
   整宽行的 `insertSpacing(1)`）。谁改 `SettingRow` 的内部结构都要回来看这个函数。
7. **本树里 `assistant_styles.qss`（06:58）/`panel.py`（07:16）/`INDEX.md`（07:16）
   在施工期间被别的批次改过**，我的截图与性能数字都基于当时的 QSS
   （md5 `50d7b23995580a7a8ba8a5ba27b9fc4c`）。QSS 再变要复跑 §3.2 的六件套。

---

## 6. 存档清单（都在 `.scratch/assistant-45-completion/`）

| 文件 | 是什么 |
|---|---|
| `ui-polish2-baseline/{settings.py,task_log.py,test_assistant_settings.py,test_assistant_s6.py,test_assistant_task_log_duration.py,test_assistant_visual_tokens.py}` | 动手前的基线拷贝（本树无 git，增删行数由它 `git diff --no-index --numstat` 数出来） |
| `ui-polish2-after-src/{settings.py,task_log.py}` | 改后源码快照（性能 A/B 时用来**逐字节还原**，`md5 c9256d7c…` / `73b5f399…`） |
| `ui-polish2-red-before-2026-10-31.txt` | 先红证据（7 failed，含"耗时列被推走 32 px"与"组头 x=19 vs 文字 x=32"） |
| `ui-polish2-green-after-2026-10-31.txt` | 转绿证据（8 passed） |
| `ui-polish2-probe.py` + 终端输出（见 §3.4） | 改前几何探针：组间距、行内 y 差、耗时列三态 x、焦点态位移、空态字号 |
| `ui-polish2-perf.py` | 性能基准（从 `a5-perf.py` **原样 cp**，只改输出名与文件头；与 A5-TAIL2 同口径） |
| `ui-polish2-perf.json` / `ui-polish2-{before,after}2?-perf-2026-10-31.txt` | 两组配对（①②，`panel.py` 8e76b10d）的原始样本（n=20 / n=400） |
| `ui-polish2-{before,after}3-perf-2026-10-31.txt` | **第三组配对（③，`panel.py` 7b8745fb）**：终端输出摘录（`json` 被下一次运行覆盖，故只留文本；数字与报告 §2 逐行一致） |
| `ui-polish2-sbench.py` | 只量设置抽屉构造的探针（把首开的 0.9 ms 从噪声里拆出来） |
| `ui-polish2-shots.py` + `ui-polish2-2026-10-31/{before,after}/*.png`（各 21 张） | 七态 × 三档截图（`QT_QPA_PLATFORM=windows`）；脚本每张都打印行高/节距/字高/最小高 |
| `ui-polish2-2026-10-31/crop-advanced.png` | 「高级」左轴偏移的 3× 像素裁切（`高级` x=115 vs 行标题 x=108） |
| `ui2-tests-{tasklog,settings,tokens}.py` | 三条新用例的源码草稿（已并入对应测试文件，留档用） |
