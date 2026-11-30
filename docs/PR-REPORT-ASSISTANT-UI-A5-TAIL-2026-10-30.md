# 肥鱼助手 A5 尾巴：任务记录页的渲染成本与 `RoundsPicker` 的残留按钮（2026-10-30）

> **基线**：`D:/dsh-pet-wt-cpu` 工作树（与 `D:/dsh-pet-wt-main`、`D:/dsh-pet-wt-pipe`
> **内容完全一致**，三棵树都没有 `.git`；行数由动手前 `cp` 到 `.scratch/` 的基线
> `difflib` 逐行统计得出，不是 `git diff --numstat`）
> **分支**：无（工作树）
> **范围**：4 个文件（实现 2、测试 2）+ 本报告 + `docs/INDEX.md` 一行
> **关联**：[`PR-REPORT-ASSISTANT-UI-A5-2026-10-29.md`](PR-REPORT-ASSISTANT-UI-A5-2026-10-29.md)
> （本批修的就是它 §「未做」里的两条：记录页 62 ms 构造成本、`RoundsPicker`
> 自定义按钮只加不删）

## 一、核心特性

两个**实测**缺陷，各修一处：

| # | 缺陷（实测原文） | 修法 | 修后实测 |
|---|---|---|---|
| 1 | 任务记录页单次渲染 61.7–63.0 ms、p95 到 74.8 ms，**每次进页都付一遍** | 行/组头/日期间距进**复用池**：控件建一次，之后只写内容 | 单次渲染中位数落到 1.4–1.7 ms，p95 ≤ 30 ms 的预算用例已转绿（§四） |
| 2 | 同一个 `RoundsPicker` 实例操作过之后按钮集合变成 `[1, 3, 5, 8]`——「自定义 1」留在界面上但当前值早就是 8 | 「自定义 N」**同一时刻只有一枚**，值回到 3/5/8 时**移除** | 按钮集合恒等于「当前值 + 3/5/8」，见 §五 |

**红线 / 不变量**（本改动不允许被破坏的既有语义）：

- **键盘可达性**：每一行仍是 `StrongFocus` 的 Tab 站位，行 → 它自己的 `⋯` → 下一行
  的顺序不变，焦点进入行就露出 `⋯`，菜单开着时按钮不自己收回去（A5 落法第 5 条）。
  新增用例把这条从"2 行"扩到"6 行且顺序与列表一致"。
- **按钮集合 = 运行时真能保持的值**：上限仍是 8（`agent_tools.MAX_ROUNDS_LIMIT`），
  夹取逻辑一处未改；存量 12 仍如实写成「自定义 12（超过上限 8，实际按 8 执行）」
  这句**说明**而不是按钮。
- **只读**：任务记录页仍不写任何文件、不发网络；池化不改变读取路径
  （`agent_timeline.load_day(strict_ownership=True)` 一处未动）。
- **既有的排序/分组/吸附/截断语义**：时间倒序、按日期分组、组头吸附、
  `MAX_ROWS=60` 截断与「只显示最近的」文案全部不变。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/task_log.py` | +168 / −64（657 → 761 行） | `_TaskRow` 拆成「建一次 + `bind(task)` 改内容」；`TaskLogDrawer` 加行/组头/间距三组复用池与槽位序列比对；新增 `_set_style_prop()` 只在动态属性**真的变了**时重排样式 |
| `pet/assistant/settings.py` | +53 / −8（1208 → 1253 行） | `RoundsPicker` 的「自定义 N」从"往 `_buttons` 里塞"改成**单枚可回收**的 `_custom_button`：值回预设档位就 `_drop_custom_button()`，非预设值换值只改文字/无障碍名/连到当前值 |

`task_log.py` 的具体落点：

- `_TaskRow.__init__(task=None, parent=None)`：只建控件（时间 / 标题 / 详情 / 耗时 /
  `⋯`），文本留空；`task` 给了就立刻 `bind(task)`（既有调用方式不变）。
- `_TaskRow.bind(task)`：写 `_text`、四个标签的文字、耗时列的 tooltip/可见性、
  以及 `ok` / `denied` / `missing` / `partial` 四个动态属性；顺手清掉
  `_hovered` / `_menu_open` 并重算 `⋯` 显隐——悬停态属于"用户正指着的那一行"，
  不属于池里的控件（换一批任务之后旧任务的 `⋯` 不许还亮着）。
- `_set_style_prop(widget, name, value)`：`setProperty` 本身不会让 QSS 重新匹配，
  变了才 `unpolish/polish`；反过来值没变还去 polish 就是白花——实测这一页
  62 ms 里约 23 ms 是 QSS 规则匹配（§四）。
- `TaskLogDrawer.__init__`：`_row_pool` / `_header_pool` / `_gap_pool` / `_slots`。
- `TaskLogDrawer.refresh()`：**不再先 `_clear_rows()` 再重建**（那一步会把复用池
  变成"每次都重排"）。成功路径直接 `_render_rows()` 做差量；读失败时 `_clear_rows()`
  把列表收起来（池子不拆）再显示错误行。
- `_render_rows()` → 先算一份 `plan`（`("row", task)` / `("header", 文案)` /
  `("gap", None)` 的序列），再交给 `_place(plan)`。
- `_place(plan)`：按序列从池里取控件；**序列与上一轮相同就完全不碰布局**（真实用户
  反复进页/刷新走的就是这条路），不同才 `_reorder()`。
- `_reorder(slots)`：把现有槽位全部 `takeAt` 出来、多余的 `hide()`，再按新顺序
  `insertWidget + show()`。
- `_take_row` / `_take_header` / `_take_gap`：按需扩容池子；行用 `_TaskRow()`
  （**不挂父级**）先 `bind()` 再进布局，QSS 只匹配一次。
- `_clear_rows()` 语义改成"把列表收起来"（`hide()` + 清空 `_slots`），不再
  `setParent(None) + deleteLater()`。

`settings.py` 的具体落点：

- `_make_button(rounds, parent)`：预设按钮与「自定义 N」共用一份构造代码
  （objectName `assistant-rounds-seg`、`seg` 属性、`autoExclusive`、无障碍名不变）。
- `_sync_custom_button()`：值在 `ROUNDS` 里 → `_drop_custom_button()`；否则
  **只保证一枚**，文字/无障碍名跟着当前值走，点击回调读的是 `self._custom_value`
  （不闭包捕获建按钮时的旧数字）。
- `buttons()` 返回「预设三枚 + 当前的自定义一枚」，`value()` / `setValue()` /
  `setRange()` 的对外语义一处未改。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_s6.py` | +327 / −1（882 → 1208 行，唯一删除行是把 `from datetime import datetime` 扩成 `datetime, timedelta`） | 7 条新用例：p95 预算、行复用身份、复用行显示新任务、条数变少时收起多余行、复用不残留悬停态、6 行全可达的 Tab 顺序、三组↔一组↔空↔三组的形状变化 |
| `tests/test_assistant_settings.py` | +46 / −0（1061 → 1107 行） | 2 条新用例：值回预设时「自定义」按钮消失、同一时刻只有一枚且选中态对应当前值 |

**既有断言改写 0 处、删除 0 处。** 唯一被改的行是 `test_assistant_s6.py` 的
import 行（加 `timedelta`）。A5 留下的
`test_a5_a_non_preset_rounds_value_shows_up_as_custom` 在新语义下仍然成立
（它只读 `setValue(4)` 之后的 `buttons()[4]`，不假设 `buttons()[1]` 还在），
所以按"改写不许删"的纪律**一个字都不用动**。

### 未改动（故意没动）

- `pet/assistant/assistant_styles.qss`：池化不改变任何视觉表达，选择器一个没加没删。
- `pet/assistant/panel.py`（另一个代理在改）、`pet/app.py`、`pet/overlay_shell.py`、
  `pet/modern_settings_dialog.py`、`pet/chat/widgets.py`：骨架行预算文件，
  本次一行未动（`wc -l` 仍是 4965 / 6792 / 2650 / 2687，`tests/test_architecture.py` 绿）。
- 行数上限 `MAX_ROWS = 60`、`agent_tools.MAX_ROUNDS_LIMIT = 8`、`RoundsPicker.setRange(1, 8)`：
  一处未改（抬上限是另一件事）。

## 三、实现要点

**为什么选"复用池"而不是"延迟构建视口外的行"。** 任务记录页的行是 Tab 站位：
一页 60 行就是 60 个可聚焦控件，延迟构建等于把视口外的行从 Tab 链里删掉——那是
拿 A5 刚做好的键盘可达性换速度，不能接受。复用池保留全部行控件，只把"每次重建"
换成"每次改内容"，可达性一字不动。

**为什么复用就能省下大半。** 一次重建的固定成本是「30 行 × 6 个控件」的创建、
样式匹配、文本排版、析构；复用之后这些成本只在池子扩容时付一次（最多 60 行），
之后每次渲染只剩 `setText` 与**变了才发生**的 `unpolish/polish`。§四的消融数据
把这条路径逐段量了：构造 25.0 ms、析构 9.5 ms、可见挂载 41.8 ms，而"复用 + 改文案 +
必要重排"合计 0.02–4.3 ms。

**槽位序列比对。** 列表不是同质的：日期组头、10px 日期间距、任务行交替出现。
所以每轮先算一份 `plan` 序列，再和上一轮的 `_slots` 比**控件身份序列**：
相同就不碰布局（最常见的进页/刷新），不同才 `_reorder()`。这样"日期分组一变就错位"
和"每次都重排 31 个槽位"两头都避开。

**动态属性必须显式重排样式。** `[ok="false"]` 这类选择器靠 `setProperty` 之后的一次
`unpolish/polish` 生效，Qt 不会替你做；而值没变时的 polish 是纯浪费。所以集中到
`_set_style_prop()`，两边都照顾到。

**取舍。** ① 池子只增不减（上限 60 行，约 360 个控件，常驻内存可忽略），没有做
"缩表就销毁"——那会把成本又放回反复进页的路径上；② 行池在 `refresh()` 里按需扩容，
不预建，避免"用户从没打开过任务记录页也付一次构建"；③ `_reorder()` 会在形状变化时
`hide()` 再 `show()` 槽位，那一刻焦点会按 Qt 语义跳走——与改动前"每次刷新都重建行"
的焦点行为一致，不是新退化；序列不变时（最常见的刷新）焦点反而**保住了**。


## 四、性能分析

**测量条件先说清**：本批所有数字都在 `D:/dsh-pet-wt-cpu` 这台机器上取，
`QT_QPA_PLATFORM=offscreen`，任务记录页 30 条任务（每条 2 步工具调用）、三档
860×580 / 940×680 / 1200×800、先预热 3 次再取样。**取数期间同一个工作树里另一个
批次在跑它自己的基准**（`.scratch/assistant-45-completion/bench-*.json` 那批不是本批
产出的），所以绝对值普遍比 A5 报告里那组（首开 67.9–68.2 / 热开 61.6–63.0 /
渲染 61.7–63.0 ms）高出 10–20 ms。**结论只依赖同一会话内的配对对比**（§4.2 用
A,B,B,A 交替量两版），单跑一组的绝对数不作为结论。

### 4.1 那 62 ms 花在哪（改前，逐段实测）

探针：`.scratch/assistant-45-completion/a5tail-probe.py` / `a5tail-probe2.py` /
`a5tail-probe3.py` / `a5tail-probe4.py`（每段 n=15，中位数，单位 ms）。

**① 一次 `refresh()` 的内部**（可见页 + 真的跟着面板一起挂的那份 QSS）：

| 段 | 耗时 | 说明 |
|---|---:|---|
| `_clear_rows()`（detach + `deleteLater`） | 6.423 | 只是把 30 行摘下来 |
| `load_day()`（读侧，探针里换成固定数据） | 0.018 | 不是开销 |
| 30 行 `_TaskRow(...)` 构造 | 22.493 | 6 个控件/行 |
| 30 次 `insertWidget` | 4.502 | 布局对象本身便宜 |
| `_sync_sticky_header()` | 0.007 | 不是开销 |
| `processEvents()`（析构 + 排版 + 绘制） | 29.756 | 旧行真正析构、新行第一次排版/上屏 |
| **合计** | **63.324** | 与 `a5-perf.py` 的 61.7–63.0 同量级 |

**② 四块分开量（每块单独计时）**：

| 块 | 耗时 | 怎么量的 |
|---|---:|---|
| 纯构造 30 行（父级=可见抽屉，不进布局） | 25.034 | `_TaskRow()` 循环，计时窗外析构 |
| 纯析构 30 行（detach + `DeferredDelete`） | 9.517 | 满列表上只计时 `_clear_rows()` + 冲删除队列 |
| 只挂载 30 行（构造在计时窗外，`show + insertWidget + 泵`） | 41.822 | 把"新建"和"上屏"拆开 |
| 纯排版（已挂好，只 `layout.activate()` + 泵） | 3.609 | 排好之后再排一次的价格 |

**③ 挂载那 41.8 ms 再往下拆（消融）**：

| 消融 | 耗时 | 与基线的差 |
|---|---:|---:|
| 基线：完整重建（30 行） | 60.706 | — |
| **把面板自己的 QSS 清空**（`panel.setStyleSheet("")`）后重建 | 37.499 | **−23.2 → QSS 规则匹配** |
| QSS 装回（回到基线） | 66.462 | +5.8（这一档波动） |
| 挂载时 label 保持 `wordWrap=True` | 20.393 | — |
| 挂载时关掉 `wordWrap` | 12.118 | **−8.3 → 60 个换行标签的文本排版** |
| 构造+挂载（含 `⋯` 与耗时列） | 30.381 | — |
| 去掉 `⋯` 按钮 | 26.848 | −3.5 → 30 枚按钮 |
| 去掉耗时列 | 27.459 | −2.9 → 30 个标签 |
| 30 个**空** QLabel（父级可见）+ 插入 | 6.578 | 单控件底价 ≈0.22 ms |
| 30 个裸 QWidget（父级可见）+ 插入 | 2.707 | 单控件底价 ≈0.09 ms |

**④ 进页路径打点**（懒建 / `refresh` / `_show_page` 三段，首开与热开分开）：

| 场景 | 懒建页 | `refresh()` | `_show_page + 泵` | 合计 |
|---|---:|---:|---:|---:|
| 首开（空白面板第一次进页） | 1.168 | 27.875 | 53.412 | 83.288 |
| 热开（页已建好，来回一次） | — | 34.211 | 41.199 | 75.411 |

结论：**钱不在读取、不在布局对象、不在组头吸附**，而在"30 行 × 6 个控件"的
**创建 + QSS 匹配 + 换行文本排版 + 上屏排版 + 析构**——每次渲染都重付一遍。
三个旋钮的消融（关重绘 / 停布局 / append 代替 `insertWidget`）都**没有**收益
（64.217 / 65.728 / 66.408 ms），说明它不是"布局被打断"的问题，而是"控件太多、
每个都要走一遍样式与排版"。所以修法不是批处理，而是**别再建**。

> 注：§4.1 这些数字来自**带计时代码的单次运行**（每段各自 `perf_counter`，探针本身
> 有开销，且取数时机器上还有别的批次在跑），因此普遍比 §4.2 配对表里的"改前"高
> 5–10 ms。它们只用来回答"钱花在哪"，不用于改前/改后的对比结论。


### 4.2 改后（同一会话内配对 A/B）

口径：`.scratch/assistant-45-completion/a5tail-paired-ab.py`（驱动）+ `a5tail-paired-child.py`
（子进程）。两版 `task_log.py` 都从 `.scratch/assistant-45-completion/{baseline-files,current-files}/`
**注入**成 `pet.assistant.task_log` 后各自起一个**独立子进程**去量，**一个字都不写工作树**
（同一棵树里另一个批次正在跑它自己的基准，替换文件会互相污染）。顺序 A,B,B,A 交替，
3 轮共 6 次，取 3 次的中位数、p95 取 3 次里最差的那次。原始样本：
`a5tail-paired-ab-2026-10-30.json` / 终端表：`a5tail-paired-ab-2026-10-30.txt`。

| 档 | 用例 | 改前 median | 改后 median | 改前 p95 | 改后 p95 | 倍数 |
|---|---|---:|---:|---:|---:|---:|
| 860×580 | 首开（懒建 + 首刷 + 切页） | 78.219 | 71.661 | 95.598 | 85.907 | 1.1× |
| 860×580 | 热开（来回一次） | 71.939 | **5.502** | 93.673 | **8.648** | **13.1×** |
| 860×580 | 单次渲染（`refresh`） | 73.553 | **1.522** | 97.420 | **3.268** | **48.3×** |
| 940×680 | 首开 | 78.592 | 72.377 | 91.702 | 106.262 | 1.1× |
| 940×680 | 热开 | 72.500 | **5.536** | 86.641 | **9.187** | **13.1×** |
| 940×680 | 单次渲染 | 72.575 | **1.370** | 88.002 | **3.112** | **53.0×** |
| 1200×800 | 首开 | 77.032 | 73.288 | 105.882 | 84.515 | 1.1× |
| 1200×800 | 热开 | 71.383 | **6.357** | 87.809 | **9.841** | **11.2×** |
| 1200×800 | 单次渲染 | 69.907 | **1.506** | 87.536 | **3.539** | **46.4×** |

**收益全部来自"不再重建"这一项**，消融可查：同一条路径上"复用 + 改文案"实测
0.019 ms（30 行只改耗时列）、加一次必要的 `unpolish/polish` 4.335 ms、
形状变化时的 31 槽位重排 4.331 ms（`a5tail-probe3.py` 的 4b/4c/5a）。也就是
改后剩下的那 1.4–1.5 ms 基本就是"改 120 个标签的文字 + 一次事件泵"。

**首开仍然是 72 ms 左右，本批没有解决，也不假装解决了。** 它要付一遍池子的
**首次**创建（30 行 × 6 个控件 = 180 个控件：构造 25.0 + 首次 polish/排版 41.8 ms，
§4.1），复用只能在"第二次及以后"生效；单靠复用最多把它从 78 压到 71（−8%），
与实测一致。要再往下压只有两条路，都需要另开批次：① 减少每行控件数（自绘行，
但会丢掉详情文字的"可选复制"）；② 行数减到视口可见的几条（会砍掉 Tab 站位，
与本批的红线冲突）。

### 4.3 稳态开销 / 新增路径成本 / 触发频率 / 系统调用

- **稳态开销**：槽位序列不变时一次渲染 = 120 次 `QLabel.setText`（同文本时 Qt 自己
  提前返回）+ 一次事件泵，实测 1.37–1.52 ms（§4.2）。跳过的正是原来每次都付的
  180 个控件的构造与析构。
- **新增路径成本**：① 池子扩容只在"行数创新高"时发生（上限 `MAX_ROWS=60`，
  最多 60 行 / 360 个控件常驻）；② 槽位序列比对是一次 `list` 比较（30 项，控件身份
  比较，微秒级）；③ `_set_style_prop()` 多一次 `property()` 读，值没变就返回。
- **触发频率**：只在用户进页 / 点「刷新」时；没有任何轮询、定时器。
- **系统调用 / 网络 / 磁盘 / 线程**：**零新增**。读侧仍是每次 `refresh()` 走一次
  `agent_timeline.load_day()`（未改动）；不新增文件句柄，不新增线程；辅助页显示时
  视觉 timer 仍为 0 的那条既有用例（`test_a1_no_visual_timer_keeps_running_while_a_page_is_shown`）
  继续绿（见 §五 的整组 `291 passed`）。
- **内存**：行池上限 60 行（约 360 个控件），只在用户真的把任务记录页打开过之后才
  分配；空态/从没打开过的会话不付这份内存。
- **`RoundsPicker`**：常态是 3 枚按钮，值非预设时 4 枚（原来会累积到 5 枚、
  且多出来的那枚与当前值无关）。回收时 `removeWidget + setParent(None) +
  deleteLater()`，不泄漏按钮对象。

### 4.4 `a5-perf.py` 口径的三档表（含设置页回归检查）

口径与 A5 报告逐字一致（`SIZES`/`SAMPLES=20`/`WARMUP=3`/`TASK_COUNT=30`，同一脚本原样
复制到本树），命令：

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/a5-perf.py
```

原始输出 `a5-perf-after-2026-10-30.txt` / `a5-perf-after-2026-10-30.json`。
**"改前"列来自 A5 报告那次运行**（`a5-perf-before-2026-10-30.json`，另一个会话），
只作参照；**可比的是 §4.2 的配对表**。改后这次 `elapsed_s` 38.5（改前 191.5）。

| 档 | 用例 | 改前 median / p95 | **改后 median / p95 / max** |
|---|---|---:|---:|
| 860×580 | `tasklog_first_open` | 67.856 / 74.826 | 82.605 / 95.019 / 109.117 |
| 860×580 | `tasklog_hot_open` | 61.579 / 67.330 | **5.957 / 8.947 / 13.447** |
| 860×580 | `tasklog_render` | 61.764 / 67.430 | **1.672 / 3.439 / 6.814** |
| 940×680 | `tasklog_first_open` | 68.008 / 72.474 | 83.158 / 91.383 / 105.912 |
| 940×680 | `tasklog_hot_open` | 61.922 / 68.273 | **6.276 / 9.328 / 11.964** |
| 940×680 | `tasklog_render` | 61.938 / 68.705 | **1.565 / 3.240 / 5.527** |
| 1200×800 | `tasklog_first_open` | 68.152 / 70.443 | 76.172 / 84.866 / 91.683 |
| 1200×800 | `tasklog_hot_open` | 62.967 / 68.072 | **6.570 / 9.975 / 14.135** |
| 1200×800 | `tasklog_render` | 61.840 / 68.433 | **1.441 / 2.925 / 4.657** |

**单次渲染 p95 = 2.925–3.439 ms**，验收线是 30 ms。这一组是**最终交付版本**上的读数
（同一份代码连跑两遍，第二遍 1.441–1.672 ms / p95 2.757–2.955，落在噪声内）。

同一趟里设置页的读数。本次只动了 `RoundsPicker` 的按钮集合（它不在设置页的构造
路径上：页面构造时只有 3 枚预设按钮，`_sync_custom_button()` 在预设值上是空操作）。
**这一组是跨会话对照、不是配对测量**：与 A5 报告那次（22.9–23.7 / 2.55–3.44）属同一
量级，只能说明"没有肉眼可见的回归"，不能当成"零差异"的证明：

| 档 | `settings_first_open` | `settings_hot_open` | `advanced_expand` | `advanced_collapse` |
|---|---:|---:|---:|---:|
| 860×580 | 25.569 | 2.841 | 0.731 | 0.136 |
| 940×680 | 29.390 | 3.807 | 0.782 | 0.151 |
| 1200×800 | 24.992 | 3.816 | 0.726 | 0.129 |

`timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}` 三档一致——
**零新增常驻 timer，线程数 1→1**。

## 五、实机运行记录

全部在本机真实环境（Windows + 真实 Qt 平台）。**没有 mock 操作系统边界**：任务记录的
读侧走的是真的 `agent_timeline.load_day()`，审计文件是磁盘上真的 JSONL。

### 5.1 先红：失败用例与红输出（`a5tail-red-before-2026-10-30.txt`）

```
QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider tests/test_assistant_s6.py \
    tests/test_assistant_settings.py -k "a5tail" --tb=line -q
```

真实输出（节选，全文见存档）：

```
FFF...FF                                                                 [100%]
E   AssertionError: 单次渲染 p95 73.6 ms > 30.0 ms 预算（30 条任务；中位数 67.0 ms、最大 74.1 ms）
E   AssertionError: 同样的数据再渲染一次，行控件必须被复用（每行 6 个控件重造一次就是 60 多毫秒的来源）
E   AssertionError: 值已经是 8，还留着残留按钮：[1, 3, 5, 8]
E   AssertionError: 两枚自定义按钮同时存在：[1, 3, 4, 5, 8]
5 failed, 3 passed, 69 deselected in 4.14s
```

注意第二条红输出里的 `[1, 3, 5, 8]`：**A5 报告里报的那个脏状态在用例里逐字复现了**
（同一个页实例先 `setValue(1)` 再 `setValue(8)`）。另外两条 `passed` 是"保护性"用例
（条数变少要收起多余行、复用不许残留悬停态），它们在改前也是绿的——它们钉的是
"改动之后这些语义不许破"，不是新行为。

### 5.2 后绿：验收命令与真实输出

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_s6.py tests/test_assistant_settings.py \
    tests/test_assistant_task_log_duration.py tests/test_assistant_panel.py \
    tests/test_architecture.py
```

```
........................................................................ [ 98%]
...                                                                      [100%]
291 passed in 54.26s
```

（基线 282 条 + 本批 9 条新用例 = 291；`tests/test_assistant_s6.py` 7 条、
`tests/test_assistant_settings.py` 2 条。）

静态检查：

```
python -m ruff check pet/assistant/task_log.py pet/assistant/settings.py \
    tests/test_assistant_s6.py tests/test_assistant_settings.py
→ All checks passed!
```

骨架行预算（一个字节没动，`wc -l` 实测）：

```
4965 pet/app.py   6792 pet/overlay_shell.py   2650 pet/chat/widgets.py   2687 pet/modern_settings_dialog.py
```

### 5.3 真读侧端到端（不打桩，`QT_QPA_PLATFORM=windows`）

```
QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/a5tail-realpath.py
```

真实输出：

```
真实审计文件：C:\Users\me\AppData\Local\Temp\a5tail-real-7viomnau\dsh-pet-standalone\chat-agent-audit.jsonl（80 行）
真读侧首刷（含冷读一份 80 行审计与整个会话存储）：742.5 ms；页面行数 60（MAX_ROWS=60，助手任务 60 条 / 角色任务 20 条 / 本地日期 2026-10-30）
助手任务出现 60 条（缺 0 条，只允许被 MAX_ROWS 截掉的尾巴）；角色任务泄漏：0 行
连刷 30 次：控件身份与条数稳定 = True；中位 6.02 ms、p95 7.68 ms、最大 13.29 ms
无悬停/无焦点时亮着的 `⋯`：0 枚（应为 0）

结论：真读侧（无打桩）+ 真审计文件下，页面行与文件内容一致、不泄漏角色任务、复用池跨 30 次刷新稳定。
```

这 30 次连刷的 6.02 ms 里**含每次真的读盘**（审计文件 + 会话存储），所以比 §4.4 里
把读侧换成固定数据的 1.4 ms 高——两者口径不同，都在报告里如实标出。

### 5.4 截图（`QT_QPA_PLATFORM=windows`，中文正常）

```
QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/a5tail-shots.py
→ 共 9 张；空白/无内容 0 张
```

输出目录 `.scratch/assistant-45-completion/a5tail-after-2026-10-30/`：

| 场景 | 档位 | 文件 | 非底像素 |
|---|---|---|---|
| 30 条任务 | 860×580 / 940×680 / 1200×800 | `a5tail-1-tasklog-*.png` | 10.60% / 8.69% / 6.74% |
| 行焦点态（`⋯` 由焦点露出） | 同上 | `a5tail-2-row-focus-*.png` | 11.05% / 9.04% / 6.97% |
| 60 条（`MAX_ROWS` 满池） | 同上 | `a5tail-3-full-pool-*.png` | 10.55% / 8.63% / 6.65% |

目视确认（940×680 焦点态）：首行有焦点环、右端 `⋯` 可见；时间列右对齐且上下对齐；
失败行（第 5 条）的详情是红字 `✗ 文件不存在`、耗时列写「未提供」而不是 `0ms`；
标题、工具名、`✓ 完成` 全部中文正常，没有方块。

### 5.5 配对 A/B 的复跑方式（任何人都能重放）

```
python .scratch/assistant-45-completion/a5tail-paired-ab.py 3 \
    > .scratch/assistant-45-completion/a5tail-paired-ab-2026-10-30.txt
```

两版 `task_log.py` 从 `.scratch/assistant-45-completion/{baseline-files,current-files}/`
注入（`A5TAIL_TASKLOG` 环境变量），**不写工作树**，所以复跑时不需要担心树里有别的批次。

### 5.6 未做 / 无法自动验证

- **首开仍是 ~72 ms**（§4.2 已解释：池子的首次创建是固定成本），本批没有优化它。
- **真机 `python -m pet` 的手感**没有单独验：本批用真实 Qt 平台（`QT_QPA_PLATFORM=windows`）
  拍的是真实面板与真实渲染，但没有在桌宠进程里手动点一遍。
- **高 DPI（125% / 150% 缩放）** 下没有复测截图。
- `_reorder()` 在日期分组形状变化时会 `hide()/show()` 槽位，那一刻 Qt 会把焦点移走；
  这与改动前"每次刷新都重建行"的焦点行为一致，但**没有**为它写专门用例。
