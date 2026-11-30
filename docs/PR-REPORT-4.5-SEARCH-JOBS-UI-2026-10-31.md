# 4.5.0 收尾：会话全文检索与任务中心真正接到用户入口

> **基线**：`D:/dsh-pet-wt-main`（分支 `main`，HEAD `f999d77a`；工作树带本批之前的未提交改动）
> **日期**：2026-10-31
> **范围**：6 个实现文件（新增 2、接线 3、内核小修 1）+ 2 个新测试文件 + QSS + 本报告 + INDEX
> **取证来源**：`docs/PR-REPORT-SESSION-SEARCH-2026-10-31.md` §五、`docs/PR-REPORT-JOBS-KERNEL-2026-10-31.md` §五

## 一、缺口与落点

两件事上一批都写了内核、**界面对它零引用**：

| 内核 | 现状（改前） | 用户实际体验 |
|---|---|---|
| `pet/assistant/session_search.py::SessionSearcher`（925 行） | 全仓 `grep` 只命中它自己的用例 | 搜索框（`panel.session_query` / `_query_key` / `_session_haystack`）**只过滤标题与 sidecar 的 `preview`**，用户记得的那句话落在正文里就一条也搜不到 |
| `pet/assistant/jobs.py::JobRegistry`（842 行） | 全仓 `grep` 只命中它自己的用例 | 回合在跑的时候界面上没有任何"这件事在跑、能停、跑完去哪看"的地方；「任务记录」页只读 agent timeline 的历史 |

本批只做**接线**，不重造内核、不新造 worker：

1. **全文检索接到历史页的搜索框**：查询跑 worker（可取消 + 令牌丢弃迟到结果），
   结果行带**会话标题 / 角色 / 时间 / 命中片段**，点一条真的切到那条会话。
   没有查询时，会话列表逐像素与从前一致（旧行为一个字未改）。
2. **助手回合在注册表里真登记、真推进、真结算**：「任务记录」页顶部多一块活动任务区
   （状态 / 开始时间 / 当前步骤 / 停止），没有活动任务时**整块隐藏**；停止走既有
   `stop_message`；关窗继续跑的那一轮重开读得回，崩溃留下的孤儿 running 载入即
   「已中断」；B4 的完成通知仍然只有一条。

## 二、修改文件说明

行数由开工前的逐字节快照（`.scratch/assistant-45-search-jobs/*.before`）与 `difflib`
比对得出（`+增 / −删`，括号里是 `wc -l` 前后）。

| 文件 | 增删 | 改了什么 + 为什么 |
|---|---:|---|
| `pet/assistant/search_ui.py` | **+553 / −0**（新增 553 行） | 全文检索的**界面接线**：`SessionSearchController`（去抖一次性定时器 + 每查询一条短命 daemon worker + 令牌 + 取消）+ `SessionSearchResults`（状态行 / 命中行 / 上限自述三块）。为什么要独立模块：`panel.py` 已经 7605 行且无行预算守卫，检索的三种状态、上限自述、行复用、键盘可达都属于"显示层的事"，面板只留三个槽（建一次、查询入口、报告落屏）。**零新色值**：色值/字号/圆角全部走 QSS 既有令牌（有用例扫 Python 侧没有 6 位色值）。 |
| `pet/assistant/jobs_ui.py` | **+348 / −0**（新增 348 行） | 任务中心的**活动任务区**：`JobsStrip`（一行摘要 + 逐行活动任务 + 停止按钮）+ 纯函数文案（`status_text` / `started_text` / `progress_text` / `meta_text` / `row_text` / `outcome_text`）。`is_active()` 只认 `queued` / `running`——终态靠"从活动区消失"表达。停止**不直接碰注册表**：调面板注入的回调（`stop_message`）。零定时器、零线程（有用例扫源码）。 |
| `pet/assistant/panel.py` | **+422 / −4**（7605 → 8023） | ⑦ 处接线（每处都带"为什么在这里"的注释）：① 懒加载槽 4 个（`jobs` / `jobs_ui` / `session_search` / `search_ui`）；② 三个状态槽（`_job_registry` / `_turn_job` / `_session_searcher` + `_search_controller` + `_search_report`）；③ 历史页多一块结果区 + `_start_session_search` / `_on_search_ready` / `_on_search_failed` / `open_search_hit` / `_reveal_message`；④ 任务记录页把数据源与停止入口注入 `TaskLogDrawer`；⑤ `_dispatch_turn` **在 `service.send` 前一行**登记 job，派发失败当场结算；⑥ 三个终态处理器各结算一次（`_on_finished` done / `_on_error` failed / `_on_stopped` cancelled），`stop_message` 里当场结算成「已取消」；⑦ `_on_heavy_ready` 里建注册表（见 §三 的 177 ms 事故）。另外三处小修：`_rebuild_session_rows` 里列表让位/收高、`_sync_search_count` 不再与结果区说两句相反的话、`_release` 关窗收口（取消在途查询 + 结算活动任务 + 释放内存桶）。 |
| `pet/assistant/task_log.py` | **+90 / −5**（1166 → 1251） | 「任务记录」页顶部挂一块 `JobsStrip`（`jobs_provider` / `stop_job` 两个注入面，都没给时行为与从前逐字节一致）；`refresh_jobs()` / `jobs_visible()`；`refresh()` 一起重画活动区；空态判据改成"这一页真的什么都没有"；**页尾松弛位**（`QSpacerItem`，见 §四 第 2 条实测缺陷）。 |
| `pet/assistant/jobs.py` | **+12 / −4**（842 → 850） | **接线暴露的真缺口**：`progress(value=None, note="…")` 一律返回 `False`，于是"总数未知但有当前步骤"的任务**无法**把进度说明推给界面（助手回合正是这个形状：工具链走到哪算哪）。改成 `value=None` + 给了 `note` 时只更新 `note`、`progress` 保持 `None`（不伪造 0/100）；`value` 非法且没有 `note` 时仍然拒绝。既有 57 条用例一条未改、全绿。 |
| `pet/assistant/assistant_styles.qss` | **+129 / −0**（1803 → 1932） | 两段样式：会话全文检索（结果区/状态行/行/标题/元信息/片段/自述）+ 任务中心（活动区/行/状态/停止药丸）。**零新色值**：只写 `__TOKEN__` 占位符；圆角只用 8 / 12；字号全部 ≥12。 |
| `tests/test_assistant_search_wiring.py` | **+602 / −0**（新增 602 行 / **17 条**） | 检索接线：正文命中、中文与大小写、行三段、点开、**心跳咬住 GUI 不被阻塞**、连续输入取消 + 令牌丢迟到结果、worker 无视取消标记也丢、取消不发布半张表、空/纯标点/超长/上限/失败、无查询旧行为不变、无残留线程、两条静态钉子（无偏好键/无轮询/零色值）。 |
| `tests/test_assistant_jobs_ui.py` | **+452 / −0**（新增 452 行 / **14 条**） | 任务中心：派发前已登记、推进 + 只结算一次、失败/停止/派发异常三种终态、记录页见活动任务且空时空块隐藏、终态消失 + 历史刷新一次、停止走唯一入口、属主隔离（不显示也不许停）、关窗可回看、孤儿 running 读成「已中断」、通知只一条、两条静态钉子。 |
| `docs/INDEX.md` | **+2 / −0**（501 → 503：标题下留一行空行 + 一条登记行） | 「PR 报告存档」段首一行。 |
| `docs/PR-REPORT-4.5-SEARCH-JOBS-UI-2026-10-31.md` | 新增 | 本报告。 |

**禁止清单核对**：`pet/chat/**`、`pet/assistant/turn.py`、`pet/assistant/screen.py`、
`pet/config.py`、`pet/chat/models.py`、`pet/chat/service.py` **一字节未改**（本批没有
`git` 写操作）。四个骨架行预算文件（`pet/app.py` / `pet/modern_settings_dialog.py` /
`pet/overlay_shell.py` / `pet/chat/widgets.py`）**一行未动**，`tests/test_architecture.py`
的 `test_c_line_structural_line_budgets` 仍然绿。

### 既有断言：改写 0 处、删除 0 处

本批**没有修改任何既有测试文件**。`tests/test_assistant_panel.py`（174 条）、
`tests/test_assistant_s6.py`、`tests/test_assistant_visual_tokens.py`、
`tests/test_assistant_guards.py`、`tests/test_assistant_jobs.py`、
`tests/test_assistant_session_search.py`、`tests/test_architecture.py`、
`tests/test_pr_report_discipline.py` 全部逐字未改，全绿（原始输出见 §四.4）。

新用例里**唯一**一处"看起来像改写"的地方是**我自己新写的**那条纯标点用例：第一版断言
`head_text() == NO_HIT_TEXT`（"正文里没有命中"），而截图自审发现标题也没命中时这句话会
误导（用户会以为标题被搜过），于是产品侧多了一句 `NO_HIT_AT_ALL_TEXT`（"标题和正文里都没有
命中"）、用例跟着改成两条并列断言。原文 → 新断言 → 理由逐条如下：

| 原文（本批第一版，未提交） | 新断言 | 理由 |
|---|---|---|
| `assert results.head_text() == search_ui.NO_HIT_TEXT` | `assert results.head_text() in (NO_HIT_TEXT, NO_HIT_AT_ALL_TEXT)` + `assert ... == NO_HIT_AT_ALL_TEXT`（标题一条都没命中时） | 两种"没有命中"是两件事：标题有命中而正文没有 ≠ 全都 没有。前者写「正文里没有命中」，后者必须把标题也说出来——否则用户会以为标题被搜过。 |

## 三、性能分析

环境：Windows 11 / Python 3.13.7 / PySide6 6.11.2 / 真磁盘（非 CI、非 mock）。全部数字
来自 `.scratch/assistant-45-search-jobs/perf-probe.py` 与
`.scratch/assistant-45-search-jobs/probe-second-send.py`（命令见 §四）。**估算与实测分开
标注**：凡是标"估算"的就是没量过。

### 3.1 会话全文检索（`session_search` 内核，本批不改算法）

语料：**300 个会话 × 20 条消息 = 6000 条**（每条正文约 60 个中文字），仿真为"用户搜自己
的历史"。查询「番茄钟」（CJK bigram：番茄 / 茄钟）。

| 指标 | 实测 | 说明 |
|---|---:|---|
| 冷态一次查询（缓存空） | **860.2 / 925.0 ms**（两次独立进程） | 300 份会话全部解析；与内核报告 300 会话档 692 ms 同一量级（语料更重） |
| 热态一次查询（缓存命中） | **中位 48.0 ms**，max 96.3 ms（n=20） | 6000 条正文全扫一遍；内核报告 1000 条 2.37 ms 是**更轻的语料**，本批如实记 48 ms |
| 索引占用 | **372,800 字符 / 6000 条**（预算 2,000,000 字符 / 20000 条） | 缓存只影响成本不影响正确性 |
| 首次 open 300 份文件的额外成本 | +3.72 s（cProfile：`_io.open` 3.718 s / 300 次 = **12 ms/份**） | **不是内核成本**：Windows 实时防护在扫刚写出来的文件。探针里先各读一遍排掉它，才是上表那 860 ms |

### 3.2 检索接线的成本

| 指标 | 实测 | 说明 |
|---|---:|---|
| GUI 线程最长一次没跑到事件循环 | **9.96 ms**（心跳 5 ms，n=977 次跳动）；另一次冷态 4.89 s 的查询里 **19.49 ms** | 查询在 worker 上，GUI 只收一份报告。**这条就是"同步实现会阻塞 GUI"的反证**：用例里同样的搜索若同步跑，心跳次数是 0 |
| 一次查询的线程 | 峰值 **2 → 结束 1**（`threading.active_count()`，before 1 / peak 2 / after 1） | 每查询一条短命 daemon；结束之后 `assistant-search*` 一条不剩（有用例钉住） |
| 定时器 | **1 个一次性 `QTimer`**（去抖 180 ms，`setSingleShot(True)`） | 没有常驻轮询、没有周期定时器 |
| 面板打开路径新增 import | `pet.assistant.search_ui` **5.86 ms**（含 `pet.chat.utils` 1.05 ms） | 在历史页构造时一次；面板构造预算 900 ms |
| 每次生效查询的额外开销 | **估算 < 0.3 ms**（线程 start + 一次 hops 信号；线程创建同类实测 132.7 µs，见 `PR-REPORT-UNDO-OFFTHREAD`） | 连续输入被去抖合并成一次，中间那些根本不起线程 |
| 新增磁盘/网络/系统调用 | **0**（内核只读；接线只多一次 `scandir`，那是内核既有行为） | 有既有用例 `test_search_never_writes_anything_not_even_a_sidecar` 逐字节钉住 |

### 3.3 任务注册表（`JobRegistry`，本批不改算法）

| 指标 | 实测（n=50 轮） | 说明 |
|---|---:|---|
| `register` | 中位 **0.10 ms**，max 1.46 ms | 分桶命中时无磁盘 I/O |
| `progress(note=…)` | 中位 **0.013 ms** | 每次步骤播报一次（`_on_activity`），不落盘 |
| `finish`（含一次原子写盘） | 中位 **3.15 ms**，max 7.68 ms | 一次 `mkdir`（只建一次）+ `write_text` + `os.replace` |
| 侧车大小 | **10,170 字节**（50 条记录） | 上限 256 KB |

**每个回合新增的固定成本**：`register`(0.10) + N×`progress`(0.013) + `finish`(3.15) ≈
**3.3 ms + 0.013 ms/步**，落在一轮对话的末尾与步骤播报里（步骤播报本来就带一次控件更新）。

**一次真实事故（照实记录）**：第一版把注册表的懒建留在首次派发里，`pet.assistant.jobs`
的 import 是 **12.8 ms**（连同 `turn_journal` 累计 **27.75 ms**），
`test_first_send_is_instant_on_a_real_display` 当场从"通过"变成 **中位 177.2 ms
（样本 177.2 / 235.3 / 148.9，预算 150 ms）**。改成在 `_on_heavy_ready`（首帧之后、
用户按下发送之前）建一次之后，该用例回到通过。**这就是"红线不是抄的"的具体形状**。

**第二次量测（同一台机器、同一批探针，改前 vs 改后）**：
`probe-second-send.py` 直接插桩 `_register_turn_job` / `_settle_turn_job`：

- 改后：`register` **0.10–0.28 ms** / `settle` **0.003–0.009 ms**；
- 整体第二次 `send_message`：改前 **59.6 / 64.1 / 64.8 / 72.6 ms**、改后
  **54.1 / 60.0 / 76.1 / 123.4 ms**（同一台机器交替跑，**噪声远大于增量**）。

### 3.4 任务中心（活动任务区）的成本

| 指标 | 实测 | 说明 |
|---|---:|---|
| `apply(1 条)`（含建 1 行控件） | **估算 < 1 ms**（未单独量；同页 30 行全量重绘实测 62 ms，摊到 1 行是同量级） | 只在状态变化那一刻调用，不是每帧 |
| 终态后的一次历史刷新 | 沿用既有 `task_log.refresh()`（`load_day` 读盘） | 推到本帧末尾（`singleShot(0)`），收口路径不替它等 |
| 定时器 / 线程 | **0 个 QTimer / 0 条线程**（有用例扫 `jobs_ui.py` 源码） | 事件驱动：注册表 `on_change` 推快照 |

## 四、实机运行记录

环境：Windows 11 / `QT_QPA_PLATFORM=windows`（**真 QPA、真字族**，不是 offscreen）。

### 4.1 命令

```bash
python -m pytest tests/test_assistant_search_wiring.py tests/test_assistant_jobs_ui.py -q
python -m pytest tests/test_assistant_panel.py tests/test_assistant_s6.py \
  tests/test_assistant_task_log_duration.py tests/test_assistant_visual_tokens.py \
  tests/test_assistant_guards.py tests/test_assistant_jobs.py \
  tests/test_assistant_session_search.py tests/test_assistant_jobs_ui.py \
  tests/test_assistant_search_wiring.py tests/test_assistant_delivery_notify.py -q
python -m pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q
python -m pytest tests/test_assistant_mirror.py ... tests/test_assistant_wiring.py -q   # 11 个相邻切面
python -m pytest tests/test_assistant_startup2.py -q
python .scratch/assistant-45-search-jobs/perf-probe.py
python .scratch/assistant-45-search-jobs/probe-second-send.py
QT_QPA_PLATFORM=windows python .scratch/assistant-45-search-jobs/capture.py \
  .scratch/assistant-45-search-jobs/shots
ruff check pet/assistant/{panel,task_log,jobs,search_ui,jobs_ui}.py tests/test_assistant_*wiring.py tests/test_assistant_jobs_ui.py
git diff --check
```

### 4.2 原始输出（逐字）

**先红**（新用例第一次跑，产品侧还没有那两个模块）：

```
$ python -m pytest tests/test_assistant_search_wiring.py tests/test_assistant_jobs_ui.py -x -q
ERROR collecting tests/test_assistant_search_wiring.py
ImportError while importing test module 'D:\dsh-pet-wt-main\tests\test_assistant_search_wiring.py'.
tests\test_assistant_search_wiring.py:37: in <module>
    from pet.assistant import search_ui  # noqa: E402
E   ImportError: cannot import name 'search_ui' from 'pet.assistant'
1 error in 3.36s
```

**后绿**：

```
$ python -m pytest tests/test_assistant_search_wiring.py tests/test_assistant_jobs_ui.py -q
...............................                                          [100%]
31 passed in 12.70s
```

**变异检验（三条接线各自摘掉一次，逐次还原并 `diff -q` 证明逐字节相同）**：

```
# A 摘掉 _on_session_query_changed 里的全文检索入口
13 failed, 4 passed in 37.82s
# B 摘掉 _dispatch_turn 里的 _register_turn_job(plan)
10 failed, 4 passed in 7.13s
# E 摘掉 _on_done 里的令牌判定（只留 _closed）
1 failed, 16 passed in 10.39s   # 恰好是那条"迟到结果按令牌丢弃"的用例
$ diff -q /tmp/panel_mine.py pet/assistant/panel.py && echo BYTE_IDENTICAL
BYTE_IDENTICAL
md5: pet/assistant/panel.py 7e1f3b2375a3593c2fd98cba232b5c22
     pet/assistant/search_ui.py 74483d1e180932b526fbc49422c5f808
```

**验收与相邻切面**：

```
$ python -m pytest tests/test_assistant_panel.py ... tests/test_assistant_delivery_notify.py -q
588 passed in 88.86s (0:01:28)

$ python -m pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q
479 passed in 17.03s

$ python -m pytest tests/test_assistant_mirror.py ... tests/test_assistant_wiring.py -q   # 11 个文件
309 passed, 2 warnings in 82.87s (0:01:22)

# 收尾：两份新用例 + 十个受影响的既有文件 + 架构与交付纪律，一次跑完
$ python -m pytest tests/test_assistant_search_wiring.py tests/test_assistant_jobs_ui.py \
  tests/test_assistant_panel.py tests/test_assistant_s6.py \
  tests/test_assistant_task_log_duration.py tests/test_assistant_visual_tokens.py \
  tests/test_assistant_guards.py tests/test_assistant_jobs.py \
  tests/test_assistant_session_search.py tests/test_assistant_delivery_notify.py \
  tests/test_architecture.py tests/test_pr_report_discipline.py -q
1069 passed in 108.28s (0:01:48)

$ ruff check ...
All checks passed!
$ git diff --check
（只有 core.autocrlf 的 LF→CRLF 警告，无空白错误）
```

**一条本机本来就不稳的既有用例（照实记录，非本批引入）**：

```
$ python -m pytest tests/test_assistant_startup2.py -q
1 failed, 19 passed in 72.29s
FAILED tests/test_assistant_startup2.py::test_second_send_message_is_still_microseconds
E   AssertionError: 第二次 send_message 82.32 ms（预算 60 ms）
```

把 `panel.py` 换回开工前快照（其余文件不动）再跑同一条，**基线也红**：

```
（基线）69.88 ms / 67.39 ms / 通过（三次）
（本批）101.83 / 89.16 / 64.03 ms（三次）
（插桩探针，交替 4+4 次）基线 59.6 / 64.1 / 64.8 / 72.6 ms
                        本批 54.1 / 60.0 / 76.1 / 123.4 ms
```

结论：这条 60 ms 预算在本机当前状态下**本来就在噪声里**（基线最小 59.6 ms），而本批在这条
路径上的增量用插桩量到 **0.10–0.28 ms**（`_register_turn_job`）+ **0.003–0.009 ms**
（`_settle_turn_job`）。`test_first_send_is_instant_on_a_real_display`（真显示、150 ms）
**本批一度因为把 import 留在派发路径上而红（177.2 ms），修好后通过**——那条是本批自己
的账，已记在 §3.3。

### 4.3 截图与逐张自审

`QT_QPA_PLATFORM=windows`、真窗口、三档尺寸（**860×580 / 940×680 / 1200×800**），
15 张 PNG 在 `.scratch/assistant-45-search-jobs/shots/`：

| 前缀 | 状态 |
|---|---|
| `11-search-hits-*` | 历史页 + 正文命中（1 条，列表无命中 → 列表让位） |
| `12-search-none-*` | 历史页 + 无结果（「标题和正文里都没有命中」） |
| `13-search-both-*` | 历史页 + 标题命中 1 条 **且** 正文命中 2 条（两块并排） |
| `21-jobs-active-*` | 任务记录页 + 1 个活动任务（标题 / `15:27 · 🖥️ 正在跑一条命令…` / `运行中` / 停止） |
| `22-jobs-idle-*` | 任务记录页 + 终态之后（活动区消失，空态与从前逐像素一致） |

**逐张看过**（中文全部正常、没有豆腐块、三档都没有横向滚动）。**截图自审查出并修掉的
三处真缺陷**（都不是"看起来不舒服"，是布局事实错误）：

1. **空列表白占半屏**：查询只在正文命中时，标题过滤那一半是空表却仍占 stretch 1，结果被
   推到页面下沿、中间一大片空白。改成"查询非空且列表无行时列表让位"，并按内容高度收高
   （一条标题命中时列表 38px，结果区拿 376px）。
2. **任务记录页被 `QBoxLayout` 平摊**：活动区在场、空态与历史列表都收起时，页面上**没有**
   任何 `stretch=1` 的可见 item，Qt 把余量平摊给每个 `Preferred` item——实测**子标题被拉高
   到 227px、活动任务区被拉高到 227px**，屏上像两段被扯开的布局。加一个页尾松弛位
   （`QSpacerItem`，有内容时 stretch 归 0），实测子标题回到 22px、活动区 71px。
3. **同一句话写两遍**：行内左侧写「运行中 · 15:26 · 正在…」、右端状态格又写「运行中」。
   改成 meta 行只留「时间 · 当前步骤」，状态由右端那一格承担（`row_text()` 仍是全的，
   复制与读屏拿到完整事实）。

### 4.4 另外两条人工确认（自动化不覆盖的部分）

- **点结果真的打开那条会话**：`open_search_hit()` 用 `current_session_id()` 核对，不许
  把"早退"当"打开"（用例 `test_clicking_a_hit_really_opens_that_session` 走的是真
  `select_session`）。
- **关窗继续跑**：忙时关窗只 `hide()`，`active_jobs()` 仍然有那一条；真跑完之后**新面板
  = 新注册表**按磁盘读回终态记录（用例覆盖）。

## 五、没做到 / 不能验证的点

1. **`send_message` 第二次的 60 ms 预算**在本机本来就红（§4.2 已给基线对照），本批在这条
   路径上的增量是 0.1–0.3 ms。要不要调这条预算，需要一次专门测量（本批不允许改那个测试
   文件）。
2. **热态一次查询 48 ms**（6000 条）在"每敲一个字都查"的节奏下靠 180 ms 去抖兜住；如果
   将来把去抖调小，这个数字会直接变成打字延迟。**没有做分页/增量扫描**（内核不在本批
   允许清单）。
3. **超长查询在界面上够不到内核的 200 字上限**：输入框 `setMaxLength(64)` 是既有行为
   （不在允许清单），所以"截断自述"只能由控制器直接驱动来验证（用例如此）。界面上真正
   会撞到的是内核的**结果上限**与**扫描上限**，两条都有自述文案与用例。
4. **进程崩溃时正在跑的那一条**只在**下次载入**时被结算成「已中断」；崩溃当下没有任何
   界面（进程都没了）。孤儿记录**不进活动区**（终态），所以"永远转圈"这条路是结构性
   不存在的，而不是靠定时器兜住。
5. **活动的"进度"是当前步骤，不是百分比**：助手回合的总步数未知，注册表的 `progress`
   字段保持 `None`；`jobs.py` 那 12 行小修就是为了让"只报步骤"合法。要真百分比得先有
   "这一轮总共几步"的事实来源（今天没有，不编）。
6. **没有跑全量 pytest、没有跑 `python -m pet`**（任务书硬约束）。打包版真窗口的观感
   因此没有像素级证据——截图是源码树 + 真 QPA，不是 PyInstaller 包。
7. **`heavy_imports.WARM_TARGETS` 没有加 `pet.assistant.jobs`**（那个文件不在允许清单）：
   改为在 `panel._on_heavy_ready` 里建注册表（同样是"首帧之后"的时机）。如果以后允许改
   `heavy_imports.py`，把它加进 `WARM_TARGETS` 更彻底（预热线程会替它 import）。

## 六、冲突点（别的批次可能踩到）

- **`panel.py` 原来是 LF、`task_log.py` / `jobs_ui.py` 是 CRLF**：本批两次用脚本改写
  `panel.py` 时它被 Windows 文本模式转成了 CRLF（整份 diff 变 7000+ 行才发现）。已用
  字节级替换还原成 LF 并复核（`CRLF=0`）。**下一批改 `panel.py` 前后都该看一眼
  `python -c "print(open(...,'rb').read().count(b'\r\n'))"`**——整份重写会把 review 变成
  一片红。
- **`_on_activity` 的步骤行现在做两件事**（`bubble.add_step` + `_note_turn_job`）：它不再
  是"只上屏"。改这条路径时注意任务中心看到的就是同一行（有意如此，不新造事件总线）。
- **`recent_label` / `session_list` / `rail_empty` 的可见性现在有三个输入**（查询、行数、
  结果区在场）。既有用例全部是"设完文本立刻断言"（同步路径），所以没被改动；新加断言时
  记得结果区是**异步**出现的（180 ms 去抖 + worker）。
- **`tests/test_assistant_guards.py` 的两条闭集守卫**仍然生效：`search_ui.py` /
  `jobs_ui.py` 里**没有** `"assistant"` 字面量（角色名从 `cards.py` 取、命名空间从
  `namespace.py` 取），也没有对 sessions 根做全局枚举（检索域由内核点名）。
- **`jobs.py` 的 `progress()` 语义扩了一点**（`value=None` + `note` 现在会写入说明）：
  任何依赖"`None` 一定返回 False"的调用方要重新看一遍（仓库内没有这样的调用方，57 条
  既有用例全绿）。

## 收口补记（2026-10-31 全量之后）

首次全量暴露：`JobRegistry(on_change=self._on_job_change)` 让
`QWidget → registry → bound method → QWidget` 成环，C++ 已 delete 的 shiboken wrapper
不会被回收，`test_assistant_close_reopen` 的两条内存回落用例变红。修法是在
`jobs.py` 增加通用 `weak_callback(owner, name)`，`panel._create_job_registry()` 传
`jobs_mod.weak_callback(self, "_on_job_change")`；owner 没了回调静默 no-op。两条用例
由红转绿（`2 passed`），全部相关面 586 passed。没有新增常驻对象。
