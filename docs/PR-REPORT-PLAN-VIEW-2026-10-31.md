# P6：TODO 面板——账本数据齐全，现在看得见了（2026-10-31）

- 工作树：`D:/dsh-pet-wt-pipe`（本树 `pet/assistant/panel.py` 由本批独占）
- 性质：**纯显示层**。内核（`pet/assistant/plan.py`）一行未改，面板只多 38 行接线
- 对标依据：`D:/dsh-pet-wt-main/.scratch/assistant-45-completion/HARNESS-GAP-2026-10-31.md` §P0-2
  「账本数据齐全……但界面只有一行活动播报」
- 没有新增偏好键、没有设置项、没有布局动画、没有阴影、没有定时器、没有新线程

一句话：`todo_write` 一直在写账本，用户却看不到清单。本批新增一个**只读视图**
（`pet/assistant/plan_view.py`），在底栏状态行（那一行活动播报）下方给出一行 12px 摘要，
点开是逐行清单（状态 + 正文）；账本为空/损坏时整个控件收起，一个像素都不占。

---

## 修改文件说明

本树**不是 git 仓库**（`ls -d .git` 无输出），增删行数由开工前基线的 `diff -u` 数出；
基线取 `D:/dsh-pet-wt-main` 的同名文件（本轮开工前三树内容一致，改前逐字节核对：
`pet/assistant/plan.py`、`pet/assistant/plan_card.py` 与本树 `diff -q` **identical**）。

| 文件（绝对路径） | 性质 | 增/删 | 行数 |
|---|---|---:|---|
| `D:/dsh-pet-wt-pipe/pet/assistant/plan_view.py` | **新增**（视图全部逻辑） | +478 / −0 | 0 → 478 |
| `D:/dsh-pet-wt-pipe/pet/assistant/panel.py` | 接线（4 处） | **+38 / −0** | 6970 → 7008 |
| `D:/dsh-pet-wt-pipe/pet/assistant/assistant_styles.qss` | 新增「任务账本（P6）」段 | +73 / −0 | 1717 → 1790 |
| `D:/dsh-pet-wt-pipe/tests/test_assistant_plan_view.py` | **新增**（12 条用例） | +328 / −0 | 0 → 328 |
| `D:/dsh-pet-wt-pipe/docs/PR-REPORT-PLAN-VIEW-2026-10-31.md` | 本报告 | 新增 | — |
| `D:/dsh-pet-wt-pipe/docs/INDEX.md` | 「PR 报告存档」登记一行 | +1 / −0 | — |

**一行未改**（任务禁改 + 只读）：`pet/assistant/plan.py`（`diff -q` identical）、
`pet/assistant/plan_card.py`（identical）、`pet/assistant/cards.py`、`pet/assistant/theme.py`、
`pet/assistant/task_log.py`、`settings.py`、`ask_card.py`、`commands.py`、`turn.py`、
`slash_palette.py`、`pet/chat/**`、`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、
`pet/modern_settings_dialog.py`、`pet/chat/widgets.py`、`tests/test_architecture.py`。

### 1.1 逐文件「改了什么 + 为什么」

#### `pet/assistant/plan_view.py`（新，478 行）

只读视图，**不持有账本**：每次 `apply(items)` 都按传进来的条目重画，所以「磁盘上有什么」
与「屏上写着什么」永远是同一件事（界面读的就是 `todo_write` 写下的那条记录，
`plan.load_items` 是同一个函数）。

- **纯函数面**（可单独测，零 Qt）：`status_mark` / `status_label` / `row_line` /
  `visible_rows` / `summary_text` / `hidden_line`。摘要那一段字直接拼 `plan.detail_line(items)`
  ——活动播报行用的是**同一份口径**，两处不同就是"同一件事在屏上被说成两句不同的话"。
- **控件面**：`PlanTodoView`（`QFrame`）= 摘要按钮（`QPushButton`，22px 命中区、无描边）
  + 正文（`QFrame#assistant-todo-body` 里一个**有高度上限**的滚动区）。
- **三态**：空/坏/读不到 → 整个控件 `setVisible(False)`（**没有**"暂无待办"这种占位文案）；
  正常 → 一行摘要 + 展开后的逐行清单，默认收起；超多 → 最多画 `MAX_VIEW_ROWS`（= 账本上限
  12）行，多出来的折成「还有 N 项未显示」，正文高度另由 `MAX_BODY_HEIGHT` 封顶（见 §2.3）。
- **幂等**：`apply()` 先算签名 `((状态, 正文)…, 隐藏数)`，没变就**一次控件操作都不做**
  （`return False`）；行控件是**池子**，行数没变只改字。
- **零动画零定时器**：状态换了就换字与动态属性（`status` / `expanded`），`unpolish/polish`
  一次；没有 `QPropertyAnimation`、没有 `QTimer`、不挂阴影效果。
- **畸形条目不炸界面**：`_row_of()` 对非 dict / 未知状态 / 空正文一律返回 `None`
  （这一行不画），所以 `apply()` 是公开入口也安全。

#### `pet/assistant/panel.py`（+38 / −0，四处）

1. **+3**：`plan_view_mod = heavy_imports.lazy_module("pet.assistant.plan_view")` —— 与
   `plan_card_mod` / `ask_card_mod` 同一条口径：打开助手时不需要它，构造期那一次"有没有账本"
   才真的 import（`test_perf_guards` 的模块面结构断言照旧绿）。
2. **+8**：底栏 `bottom_layout` 里 `addWidget` 一次 + 一次构造期刷新。挂在**状态行之后**，
   即那一行活动播报的**下方**；账本为空时控件自己收起，空态底栏与从前逐像素一致（§3.3 截图）。
3. **+23**：`_refresh_todo_view()`（读盘 + 兜异常 + `apply`）+ 在 `_refresh_plan_ui()` 末尾
   加一行调用。选这个时机的理由：`_refresh_plan_ui()` 已经被**回合收口**、**每次配置发布**、
   **换会话/重开面板**各调一次，正是"该重算旁路事实"的那几个时刻——不必再造第二套时机表。
4. **+4**：`_on_activity()` 的步骤行分支里加一行 `self._refresh_todo_view()`。
   `todo_write` 的播报行一到，账本**已经写完**（工具 handler 里先落盘、播报层拿到的才是
   结果行），所以这是"事件沿用既有播报通道"的那一处，**没有新造事件总线**。

**为什么面板里只有 38 行**：面板 7008 行且没有行预算守卫，排版/三态/高度上限/可访问名
全部落在新模块；面板只回答"建一次、挂上去、什么时候重算"。

#### `pet/assistant/assistant_styles.qss`（+73 / −0）

新增「任务账本（P6）」段，9 条规则，全部只用既有 `__TOKEN__` 占位符（无新色值、无新圆角、
无小于 12px 的字号、无 `image:`）：

- `QPushButton#assistant-todo-entry`：文字按钮（`transparent` / 无描边 / 左对齐 / 12px `INK_MUTED`），
  悬停与展开态抬到 `PRIMARY_DEEP`。**不做药丸**——细头里已经有一枚计划模式态标，底栏再摆
  一枚就成了"两个并列的状态牌"。
- `QFrame#assistant-todo-body`：只有一条 `border-top: 1px solid __BORDER_SOFT__`（细线分隔），
  无底色、无圆角、无阴影。
- `QScrollArea#assistant-todo-scroll` / `QWidget#assistant-todo-rows`：透明（底栏是白底，
  滚动区的默认底色会多出一块浅灰"整面色块"——第一版截图就是这个毛病，已改）。
- `QLabel#assistant-todo-status`：12px，三态靠**字色**（待办 `INK_MUTED` / 进行中 `PRIMARY_DEEP` /
  完成 `SUCCESS`）；`QLabel#assistant-todo-text`：14px `INK`，完成项退到 `INK_MUTED`。
- `QLabel#assistant-todo-more`：「还有 N 项未显示」那一句，12px `INK_MUTED`。

#### `tests/test_assistant_plan_view.py`（新，12 条）

五条红线各一条 + 变形各一条（见 §1.2）。既有断言**改写 0 处、删除 0 处**（本批没有动任何
既有测试文件）。

### 1.2 红线 → 用例对照

| 红线（任务原文） | 用例 | 断言怎么证明它 |
|---|---|---|
| 账本 3 条 → 三行可读文案 + 状态 | `test_the_panel_lists_three_ledger_items_with_their_status` | `row_texts() == ["· 待办 · …", "→ 进行中 · …", "✓ 完成 · …"]`，且摘要含 `共 3 项 / 进行中「…」/ 待办 1 / 完成 1`；另断言控件真的在 `_bottom_layout` 里（不是浮层、不是第二套播报） |
| `todo_write` 之后清单跟着变 | `test_a_real_todo_write_makes_the_view_follow_the_ledger` | 走**真工具** `plan.make_todo_tool(...).handler({"items": …})` 写盘 + 走**真播报通道** `service.activity.emit` → `panel._on_activity`，连做三次替换式更新（3 条 → 2 条 → 1 条）逐次断言行文案与计数，并断言展开态在刷新之间保持 |
| 空账本安静空态 | `test_an_empty_ledger_stays_quiet` | 无账本时 `isHidden()` / `summary()==""` / `entry_text()==""`；从 3 条清空（`todo_write` 传空列表）之后回到收起且展开态复位；显式断言屏上**没有**"暂无待办"这类占位文案 |
| 坏账本不抛 | `test_a_broken_ledger_never_raises_and_stays_quiet`（4 组参数：半截 JSON / 未知版本 / items 非列表 / 条目类型全错）+ `test_malformed_rows_are_skipped_instead_of_crashing_the_view` | 磁盘写坏内容 → `refresh_status()` 不抛、清单收起、输入区照常可用；视图自身闸另测（畸形条目只影响"这一行画不画"，全非法时安静收起，`apply([])` 幂等返回 `False`） |
| 展开/收起不影响既有播报行与 A6 问题行 | `test_expanding_does_not_touch_the_state_line_or_the_problem_row` | 状态行「正在处理…」、A6 问题行「草稿没存下来…」、`_problems` 字典、两者的 hidden 态、步骤行 `更新任务账本` 在反复展开/收起之后**逐项不变** |
| （超多） | `test_a_long_ledger_says_how_many_rows_are_not_shown` / `test_a_hand_edited_over_long_ledger_is_capped_by_the_reader` | 20 条直接喂视图 → 画 12 行 + 「还有 8 项未显示」，缩回 3 条后那一句消失；磁盘被手写 20 条 → 读侧截到 12 条、画满 12 行不抛 |
| （纯函数面） | `test_the_pure_projection_keeps_the_ledger_order_and_counts` | 顺序即账本顺序（不按状态重排）、摘要是 `待办清单 · ` + `plan.detail_line` 的**逐字**拼接、三个状态标记互不相同、未知状态不编状态名 |

### 1.3 先红后绿（红输出存档）

先写用例 → 面板接线**临时摘掉**（`cp` 备份后按块删除四处改动，删完 `wc -l` 6970+1）→ 跑用例：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_plan_view.py
...
E           AttributeError: 'AssistantPanel' object has no attribute 'todo_view'
tests\test_assistant_plan_view.py:302: AttributeError
=========================== short test summary info ===========================
FAILED tests/test_assistant_plan_view.py::test_the_panel_lists_three_ledger_items_with_their_status
FAILED tests/test_assistant_plan_view.py::test_a_real_todo_write_makes_the_view_follow_the_ledger
FAILED tests/test_assistant_plan_view.py::test_an_empty_ledger_stays_quiet - ...
FAILED tests/test_assistant_plan_view.py::test_a_broken_ledger_never_raises_and_stays_quiet[...]（4 组）
FAILED tests/test_assistant_plan_view.py::test_malformed_rows_are_skipped_instead_of_crashing_the_view
FAILED tests/test_assistant_plan_view.py::test_expanding_does_not_touch_the_state_line_or_the_problem_row
FAILED tests/test_assistant_plan_view.py::test_a_long_ledger_says_how_many_rows_are_not_shown
FAILED tests/test_assistant_plan_view.py::test_a_hand_edited_over_long_ledger_is_capped_by_the_reader
11 failed, 1 passed in 4.74s
```

唯一绿的是纯函数那条（`test_the_pure_projection_keeps_the_ledger_order_and_counts`：它只测
`plan_view` 的纯函数，不经过面板）——**这正是它该有的行为**，也说明这 11 条红不是"文件没写完"，
而是"面板没接线"。还原之后：

```
$ md5sum pet/assistant/panel.py /tmp/p6/panel_new.py
b5b1b55c8044d44836d2b4509c1d1ff4 *pet/assistant/panel.py
b5b1b55c8044d44836d2b4509c1d1ff4 */tmp/p6/panel_new.py     ← 逐字节相同
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_plan_view.py
12 passed in 4.67s
```

---

## 性能分析

**环境**：Windows 11 / Python 3.13 / PySide6 / `QT_QPA_PLATFORM=offscreen`（GUI 逻辑，无绘制）；
所有数字是**实测**（本机同一时段，主树没有跑全量）。脚本存档 `/tmp/p6/perf_p6.py`、
`/tmp/p6/perf_construct_p6.py`、`/tmp/p6/construct_3.py`（工作树外，零写入）。

### 2.1 新增路径的实测成本

| 路径 | 触发频率 | 实测中位 | p95 | n |
|---|---|---:|---:|---:|
| 渲染一份 **12 条**账本（签名每次都变 = 12 行全部改字 + repolish，最坏情况） | 每次 `todo_write` | **2.22 ms** | 3.17 | 200 |
| **展开/收起**一次 | 用户点击 | **0.34 ms** | 0.58 | 500 |
| 3 条账本首绘（账本从空变 3 条） | 第一次有账本 | **1.86 ms** | 3.04 | 300 |
| `_refresh_todo_view()` **账本没变**（= 每来一条播报行的常态成本：一次 stat+读盘+比签名） | 每个步骤行 | **0.42 ms** | 1.29 | 300 |
| `apply([])` 空账本（每回合收口都会走一次） | 每回合 | **0.0007 ms** | 0.0007 | 300 |
| **面板构造期新增的那一笔**（建控件 + 一次空账本 apply） | 打开面板一次 | **0.35 ms** | 0.71 | 200 |
| 同上但账本已存在（3 行控件 + 摘要字） | 重开会话 | **1.23 ms** | 2.20 | 200 |

### 2.2 面板构造耗时（硬闸 ≤700 ms）没有退化

`tests/test_perf_guards.py::test_opening_the_assistant_stays_under_the_construct_budget`
的同一口径（3 个**全新解释器**各构造一次，取中位）**实测 168.3 / 167.4 / 179.5 → 中位 168.3 ms**
（`/tmp/p6/construct_3.py`），闸门 700 ms（余量 4.2×）。往回的参考值：`STARTUP-2` 报告的
配对中位 155.0 ms；构造期新增的**可测那一笔只有 0.35 ms**（§2.1 最后两行），其余落在噪声里。

### 2.3 一条必须写清的性能-布局耦合（本批**发现并修掉**的真缺陷）

第一版把 12 行直接摊在布局里，`QT_QPA_PLATFORM=windows` 实测：

```
940x680  rows=12  view_h=295  panel_h=680
860x580  rows=12  view_h=295  panel_h=711   ← 窗口被撑到 711，theme.WINDOW_MINIMUM 失效
```

根因是空态那条既有机制：`_sync_composer_lift()` 把消息栈按欢迎块高度**封顶**，于是页的最小
高度 = 欢迎块 + 底栏；底栏再长 131px，860×580 就顶不回去了（这正是文件里那句"真机首轮就是
被顶到 597"的同一类事故）。修法：正文装进滚动区，高度 = min(内容高度, `MAX_BODY_HEIGHT`=132px)
—— **不拿窗口尺寸换清单长度**。修后实测：

```
940x680  size=(940, 680)  minHint_h=383  view_h=167  scroll_h=132  scrollbar=True  composer_bottom=602
860x580  size=(860, 580)  minHint_h=383  view_h=167  scroll_h=132  scrollbar=True  composer_bottom=550
1180x760 size=(1180,760)  minHint_h=383  view_h=167  scroll_h=132  scrollbar=True  composer_bottom=642
"先展开 12 行再缩到 860×580" → size=(860, 580)（不再被撑大）
```

顺带记两个踩过的坑（都写进代码注释了，避免下一个人再踩）：
1. `QScrollArea.setSizeAdjustPolicy(AdjustToContents)` **不会**随内容变化重算（实测 3 行 80px →
   12 行仍是 80px），所以高度自己算（每行正文的 `heightForWidth` + 行距）。
2. 本控件的 `resizeEvent` **早于**子控件重新布局，那一刻视口还是旧宽度（首帧把 3 行算成 132px）；
   改成在滚动区上装 `eventFilter` 收 `QEvent.Resize`，那才是"宽度已经定了"的那一刻。

### 2.4 稳态开销 / 新增系统调用 / 内存

- **稳态**：没有任何常驻 cost —— 账本为空时控件 `setVisible(False)`、`apply()` 直接返回
  `False`（0.0007 ms）；没有定时器（`QTimer` 0 个）、没有新线程（面板线程数不变）、没有网络。
- **新增系统调用/磁盘**：每来一个**步骤行**多一次 `stat` + 一次小 JSON 读（账本 ≤16 KB，
  常态 1 KB 上下），实测合计 **0.42 ms**（含 JSON 解析）；回合收口的 `_refresh_plan_ui()`
  本来就已读一次计划快照，本批**多读一个文件**（不做合并读盘：两份事实互不依赖，合并只会把
  两个失败面绑在一起）。
- **内存**：最多 12 个行控件（池化复用，行数不增就不新建）+ 1 个滚动区；账本清空只改字与
  隐藏，不销毁重建。
- **重绘**：`unpolish/polish` 只在**状态真的变了**的那几行上做；展开/收起只切 `setVisible`，
  没有动画、没有重排整页。

---

## 实机运行记录

**环境**：本机 Windows，真 `QApplication`（`QT_QPA_PLATFORM=windows`，真中文字形；offscreen
没有中文字体，截图会是方块）。脚本存档 `/tmp/p6/shots_p6.py`、`D:/tmp/p6/shots12_p6.py`、
`D:/tmp/p6/shots_msg_p6.py`；图在 `D:/tmp/p6/shots/`（工作树外，零写入）。

### 3.1 验收命令（真实输出关键行）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_plan_view.py tests/test_assistant_plan_ui.py \
    tests/test_assistant_panel.py tests/test_perf_guards.py
........................................................................ [ 35%]
........................................................................ [ 70%]
............................................................             [100%]
204 passed in 65.25s (0:01:05)          ← 基线 192 条全绿（开工前实测）+ 本批 12 条
（最后一次改动只有 docstring，收工前复跑同一条命令：204 passed in 64.69s）
```

加上样式/守卫/相邻切面（QSS 是本批改的文件之一，必须一起过）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_plan_view.py tests/test_assistant_plan_ui.py tests/test_assistant_panel.py \
    tests/test_perf_guards.py tests/test_assistant_visual_tokens.py tests/test_assistant_guards.py
289 passed in 79.51s (0:01:19)

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_architecture.py
21 passed in 4.79s
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_visual_tokens.py tests/test_assistant_guards.py tests/test_assistant_plan.py \
    tests/test_assistant_plan_anchor.py tests/test_chat_agent_progress.py
214 passed in 32.30s
$ python -m ruff check pet/assistant/plan_view.py pet/assistant/panel.py tests/test_assistant_plan_view.py
All checks passed!
```

未跑全量（任务禁止）：受影响的路径已由上面四组覆盖（面板全部用例、计划模式 UI、账本内核、
性能闸门、QSS 令牌守卫、骨架行预算）。

### 3.2 三态 × 三档截图（逐张看过）

`panel.grab()` 存 PNG，**九张 + 两张补充**，逐张阅读：

| 文件（`D:/tmp/p6/shots/`） | 看到了什么 |
|---|---|
| `empty-940x680.png` / `empty-860x580.png` / `empty-wide-1180x760.png` | 底栏**完全没有**清单痕迹：输入框直接贴在状态行下面，与没有这个功能时逐像素一致（账本为空 → 控件 `setVisible(False)`） |
| `collapsed-*.png`（三档） | 只有一行 12px 灰字：`待办清单 · 共 3 项 · 进行中「整理这周的会议纪要，顺便核对上周的两条待办」· 待办 1 · 完成 1 ▸`，紧贴输入框上方，不抢眼 |
| `expanded-*.png`（三档） | 那行灰字变成 `▾`，上方多出三行：`· 待办 把三份截图按日期归档` / `→ 进行中 整理这周的会议纪要…` / `✓ 完成 读一遍现有实现`，三行之上一条 1px 发丝线；中文正常、无方块、无灰底块、860 档不挤（空态仍完整、输入框仍在底部） |
| `twelve-expanded-940x680.png` / `twelve-expanded-860x580.png` | 写满 12 条时正文高 132px（6 行可见）+ 右侧 8px 细滚动条，摘要写 `共 12 项 · 进行中「第 1 件事…」· 待办 9 · 完成 2`；**窗口仍是 680 / 580**（没有被撑大，§2.3 的缺陷已修） |
| `messages-collapsed-940x680.png` / `messages-expanded-940x680.png` | 有消息时：气泡 → 状态行「● 完成 … 本轮 未提供」→ 清单（展开态 3 行）→ 摘要 → 输入框。位置关系正是"活动播报行的下方" |

### 3.3 真机/交互确认

- **可发现但不喧宾夺主**：没有账本时零占位（`empty-*` 与 collapsed 的差别就是输入框上移了
  exactly 摘要那一行的高度）；有账本时只有一行 12px 灰字，鼠标悬停抬到 `PRIMARY_DEEP`，
  手型光标 + tooltip「展开任务清单（助手用 todo_write 记的账本）」。
- **展开方向**：清单往**上**长（摘要贴着输入框），所以展开不会把输入框往下推。
- **渲染小坑（看过截图才发现）**：第一版状态标记用 `○ / ◐`，12px 下几何形状回落到一支更小的
  字体——`○` 只剩一个几乎看不见的灰点、`◐` 像一颗小石子。改用 `cards._STEP_GLYPHS` 闭集里的
  `· / → / ✓`（中性 / 正在走 / 完成），截图复看后才达到"一眼看出三行状态"。

### 3.4 边界（本批没做 / 已知残留）

- **没跑全量 pytest**（任务明令禁止，主树同时在跑）；没跑 `python -m pet`（禁止）。
- **额度上的诚实说明**：清单正文高度上限 132px 是**布局约束算出来的**（§2.3），不是美学数字；
  代价是 12 条账本一次只看得到 6 行、要看其余 6 行得滚。这是"窗口最小高度"与"清单长度"
  之间必须二选一时选了前者——修法另一支（把清单做成浮层，像斜杠候选面板那样）动的是另一套
  交互面（点外关闭、z 序、Esc），超出"薄接线"的边界，留给后续批次评估。
- **`todo_write` 被拒（`plan_too_many` 等）时清单不变**：账本没写成功 → 磁盘没变 → 清单也不变
  （这是对的：界面只说磁盘事实）；拒绝原因仍走既有播报行。
- **不跨会话泄漏**：清单读的是当前会话的账本路径（`_current_session_id()`），换会话时
  `_load_session()` 会重算；没有会话 id 时按空账本处理。
- **别的批次可能踩到的冲突点**：① `pet/assistant/panel.py` 的 `_on_activity` 步骤行分支里
  多了一行调用（本树由本批独占，合到主树时这一处容易和"播报名册/ask_user"批次撞行）；
  ② `_refresh_plan_ui()` 末尾多了一行（计划模式/桌宠镜像批次也在这一节改过）；
  ③ `assistant_styles.qss` 末尾新增一段（「等你回答」段之后），别的批次若也追加段落要合并；
  ④ `panel.py` 行数 6970 → **7008**（无预算守卫，但 `docs/HANDOFF.md` 记录的行数台账会漂）。
