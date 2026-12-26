# `/undo` 搬出 GUI 线程 + 状态行文案修正（P11）

> 工作树 `D:/dsh-pet-wt-pipe`（非 git 仓库，增删由 `/tmp` 基线 `diff -u` 数出）。
> 日期 **2026-10-31**。取证依据：`D:/dsh-pet-wt-cpu/.scratch/wave3/P11-UNDO-OFF-THREAD.md`（401 行）。
> 每条结论标 **实测** / **估算** / **引用**。

---

## 一、核心特性

两件已实测的缺陷，本批各给一条机器判据：

1. **`/undo` 把整段恢复跑在 GUI 线程上**：一棵 500 文件目录实测 **2198–2364 ms** 全冻（本批自己量的
   四次：2198 / 2294 / 2312 / 2364 ms，与 `REWIND-DIRS` 的 1971 ms 同量级）。搬后台**不能只加一条
   线程**——内核 `turn_rewind._LOCK`
   是模块级 `RLock`，`restore()` **整段**持有它，所以第二个 `/undo` 会在 GUI 线程上等满第一个的
   时间，冻结只是换个时刻。因此本批做的是**单飞（single-flight）+ 令牌 + 收口欠一次**三层，
   与同一把锁的第二个受害者（回合收口 `settle()`）一起处理。
2. **状态行把目录数成「个文件」**：`restore` 的一条 = 账本里的一个**路径**（`rewind_tree` 的每个
   节点一条，根目录与每个子目录各算一条）。实测旧回执：`撤回了 4 个文件：子目录、空的、笔记.txt 等`
   （3 文件 + 2 子目录 + 1 空目录的树），`撤回了 504 个文件：卷0、卷1、卷2 等`（501 文件 + 3 目录）。
   本批把量词改成**「处」**（= 被还原的路径数，语义如实），**一个字的内核改动都没有**。

**结果**：点「允许」这一个调用在 GUI 线程上从 **2213–2336 ms → 0.37 ms（p50）**；同一场景下
GUI 线程**单次最长阻塞 14.5 / 15.5 / 17.4 ms**（min / p50 / max，n=5）。代价是**多一条短命 daemon
线程**（只在用户按下撤回时存在）与**一次排队信号**，**总时长没变**（撤回本身还是那两秒）——
这一点不许含糊，见 §四。

---

## 二、修改文件说明

> **基线口径**：本树没有 `.git`，增删由 `diff -u` 对 `D:/dsh-pet-wt-cpu` 数出（取证树，本轮开工前与
> 本树一致）。另逐字 md5 核了 12 个"本批未改动"的文件：**11 个 SAME**，1 个（`pet/chat/agent_write.py`）
> DIFF——本批的 `Edit`/`Write` 只落在下面列出的 5 个路径上，那个差异不属于本批，但它说明两棵树在
> **这一处**并不一致，主线合并时值得看一眼。

### 实现

| 文件 | 改动 | 行数 |
|---|---|---:|
| `pet/assistant/panel.py` | `_UndoHop` + `_UNDO_RUNNING_TEXT`、三个字段、`undo_turn` 拆成起手/收尾、`_on_undo_finished`、`_precheck_undo` 加单飞闸、`_finish_turn_rewind` 欠一次 + `_flush_rewind_owed`、`_cancel_command_confirmation` 令牌作废、四处文案 | `7100 → 7215`，`diff -u` **+143 / −28**（**净 +115**，9 个 hunk） |

> 9 个 hunk 逐条：`_UNDO_RUNNING_TEXT` + `_UndoHop`（+19）、三个字段（+10）、`_finish_turn_rewind`
> 的 docstring + 欠一次（+10）、`_flush_rewind_owed`（+14）、`_precheck_undo`（+11）、`undo_turn`
> 拆分 + `_on_undo_finished`（+35）、回执与文案（+5）、`_rewind_names` 的 docstring 换词（净 0）、
> `_cancel_command_confirmation`（+11）。`wc -l` 7100 → 7215 = **+115**，与 `+143 − 28` 逐字对得上。

逐段说明（按代码里的顺序）：

1. **`_UNDO_RUNNING_TEXT` + `_UndoHop`**（`panel.py:462` 一带）——`_UndoHop` 与既有
   `_ConfirmHop` / `_AskUserBridge` 同一形态：**只投递、不判断、不持有面板**。签名是
   `finished = Signal(object, object)`（**两个都是 `object`**：`RestoreReport` 是 dataclass、不是
   `str`；写成 `Signal(object, str)` 再 `emit((report, token))` 只会在跨线程排队时才炸）。载荷顺序
   固定「报告在前、令牌在后」，声明 / `emit` / 槽 / 注释四处逐字一致。连接用**显式**
   `Qt.ConnectionType.QueuedConnection`，不靠 auto 推断（`restore()` 有时几十微秒就结束，
   排队仍然成立，界面不会在撤回的中途重入）。
2. **三个字段**（`panel.py:869` 一带）——`_undo_job`（同时在跑的撤回，**它本身就是单飞闸**）、
   `_undo_seq`（撤回的代，关窗/隐藏 +1 让迟到的报告作废）、`_rewind_owed`（撤回期间结束的回合收口，
   欠一次）。
3. **`undo_turn` 拆成起手 / 收尾**——起手只做：`_busy` 判 → 单飞判 → `_rewind_for(turn)` 装配 →
   起线程 → 返回「正在撤回…」。`sink.restore()` 与整份回执处理全部搬走。`_pending_rewind_turn`
   从原来的 `finally` 里挪到**装配之后立刻清**（确认卡可能已经换了会话，晚清就是把这一轮的 id
   交到下一次撤回手上）。
4. **`_on_undo_finished(report, token)`**——令牌不匹配就**一个字都不上屏**（关窗/隐藏之后迟到的
   报告）；匹配则清 `_undo_job`、收卡上入口、回执上屏（`_set_state`，因为直接调用
   `undo_turn` 的路径没有别人替它上屏）、`_set_problem`（A6 持久问题行语义逐字未变），最后
   `_flush_rewind_owed()`。
5. **`_precheck_undo` 加单飞闸**——挡住的位置在**确认卡之前**（用户**看不到**那张卡，而不是
   "点了才说不行"）。这一条与 `rewind_precheck` 的既有裁决同一个理由：先问一句"确定要撤吗"
   再告诉用户其实办不成，是把确认框当装饰。顺带清掉 `_pending_rewind_turn`（否则用户下一次
   自己敲 `/undo` 会撤到卡上那一轮，而不是"最近一轮"——这是本批新增的出口**新引入**的可达性，
   不是既有缺陷）。
6. **`_finish_turn_rewind` 欠一次 + `_flush_rewind_owed`**——撤回期间回合结束，`close()` →
   `settle()` 会在 GUI 线程上等**同一把锁**。所以先记进 `_rewind_owed` 并返回 0，等撤回做完由
   `_on_undo_finished` 补跑。**触发器是撤回自己的完成信号，不是定时器**（`restore()` 一返回，
   `with _LOCK:` 就结束了，此刻 `settle()` 拿锁零等待）。**零新增 `QTimer`**（实测见 §四）。
7. **`_cancel_command_confirmation` 令牌作废**——`hideEvent` 与 `closeEvent` 都走它，所以关窗与
   隐藏两条路都覆盖。**不 join 那条线程**：`restore()` 是内核动作，半路杀掉会留下"删了一半的
   目录"，比"多跑一会儿"坏得多；线程是 daemon（与 `_ConfirmHop` 的 worker 同一口径）。
8. **四处文案**（`_on_undo_finished` 三处 + `_rewind_names` 的 docstring 一处）：
   `个文件` → `处`、`N 个没动` → `N 处没动`。`_rewind_names` 的语义一字未动（它列的是**路径名**，
   最多三个 + 「等」，与量词无关；目录条目也给一个目录名——这正是"处"能盖住的）。

**不改的地方（逐条点名）**：`/attach` 的「挂上了 N 个文件」（`panel.py:6567/6570`）**是真的文件**；
`rewind_tree.py:325/391` 的两句注释（文件级描述，"别把根目录算成一个文件"，语义正确）；
`turn_rewind.py` **一行未改**（下面的方案取舍见 §七）；`assistant_styles.qss` **一行未改**
（撤回中复用既有 `kind="busy"` 状态样式，**零新色值、零布局动画、零阴影**）。

### 测试

| 文件 | 改动 | 行数 |
|---|---|---:|
| `tests/test_assistant_rewind_offthread.py` | **新增**，8 条红线（活性探针 / 单飞 / 量词 / 500 文件 / 迟到报告 / 欠一次 / 停止 / 直接入口） | `+501` |
| `tests/test_assistant_rewind_ui.py` | 断言改写 3 处 + docstring 2 处 + 1 个 helper；**删除 0 处** | `371 → 387`，`diff -u` **+18 / −2**（净 +16，5 个 hunk） |

**既有断言改写逐条「原文 → 新断言 → 理由」**：

| # | 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|---|
| 1 | `:140` | `assert "撤回了 4 个文件" in panel.state_text()` | `assert _undo_done(panel), panel.state_text()` + `assert "撤回了 4 处" in panel.state_text()` | 量词修正（目录不是文件）+ 回执现在**异步**到达，必须等 worker 回来 |
| 2 | `test_slash_undo_asks_...` 的磁盘断言前 | `_allow(panel)` 之后**立刻**断言 `not (workspace/"报告.md").exists()` | 先 `assert _undo_done(panel)`（预算 5 s 的 `_wait_until`），再断言磁盘 | `_pump_deferred()` 只是三次 `processEvents`，**等不到一条 worker 线程**（旧实现"同步"这条假设不再成立） |
| 3 | `test_slash_undo_explains_an_external_change_...` | `_allow(panel)` 之后直接读 `state = panel.state_text()` | 先 `assert _wait_until(lambda: REASONS[CODE_TARGET_CHANGED] in panel.state_text())`，再读 | 同上（失败分因的回执也是 worker 回来之后才上屏） |
| 4 | `test_the_turn_card_entry_runs_the_same_undo` | `_allow(panel)` 之后立刻 `assert _read(...) == "改前的配置\n"` | 先 `assert _undo_done(panel)` | 同上 |
| 5 | 模块 docstring `:7` | 「并给出「撤回了 N 个文件」」 | 「并给出「撤回了 N 处」」 | 文案修正的说明要跟着改（否则注释描述旧行为） |
| 6 | 模块 docstring 末 | （无） | 加一段「撤回在后台跑 / 每条断言靠 `_wait_until` / 不冻的红线在新文件」 | 本批改了时序契约，读文件的人必须先知道 |

> **预估 vs 实测**：取证 §5 预估"**8 条**既有用例靠同步假设"。实测只需要改 **3 条**+1 处文案：
> `refuses_an_unsettled_turn` 与 `reports_an_evicted_snapshot` 两条被**预检**挡在 restore 之前
> （一个 `STATUS` 都不经过 worker），`cancelled_changes_nothing` 根本没到 restore，
> `says_there_is_nothing_to_undo` / `waits_while_a_turn_is_running` 同理。剩下的 4 条本来就不受
> 影响——预估把"断言磁盘"这件事当成了一个整块，实际只有真跑 restore 的那几条。

**新文件 8 条红线（每条一个机器判据）**：

| # | 用例 | 判据 |
|---|---|---|
| 1 | `test_the_gui_thread_keeps_pumping_while_a_slow_undo_runs` | 桩 `restore`（按住 `_LOCK` sleep 0.6 s）→ GUI 线程 10 ms 定时器的**最大相邻间隔** < 200 ms，且撤回中状态行是「正在撤回…」 |
| 2 | `test_a_second_undo_while_the_first_is_running_does_not_open_a_card` | 第二次 `/undo`：**没有**确认卡、状态行「上一次撤回还没做完…」、这一次调用耗时 < 200 ms（不许等锁）、`restore` 只被调 1 次 |
| 3 | `test_a_directory_undo_counts_places_not_files` | 删 3 文件 + 2 子目录 + 1 空目录 → 回执**不含**"个文件"、含「处」，且目录/文件都真的回来 |
| 4 | `test_a_five_hundred_file_directory_undo_does_not_block_the_gui` | 真实 501 文件目录（`MAX_FILES`=512 以内）：GUI 单次最长阻塞 < 200 ms（旧实现 2198–2364 ms） |
| 5 | `test_hiding_the_panel_drops_a_late_undo_report` | `hide()` 后 `_undo_job is None`、迟到报告**一个字都不上屏**、内核动作照旧做完（`报告.md` 被撤掉） |
| 6 | `test_a_turn_finishing_during_an_undo_is_owed_and_is_settled_afterwards` | 撤回期间 `_finish_turn_rewind` 返回 0 且耗时 < 200 ms、`_rewind_owed` 非空；撤回做完后卡上入口**最终出现**、`list_changes` 全部 `restorable` |
| 7 | `test_stopping_while_an_undo_runs_does_not_abandon_it` | 撤回中敲 `/stop`：`_undo_job` **还在**、状态行**不说**"撤回了"、撤回最终照旧做完（`报告.md` 被撤掉） |
| 8 | `test_undo_turn_reports_the_in_flight_job_and_does_not_restore` | 直接调 `undo_turn`（不经确认卡）也挡住第二次：第一句「正在撤回」、第二句「还没做完」、`restore` 只被调 1 次 |

**活性探针的一处自欺（红轮抓出来的，记录在案）**：第一版 `_GuiLiveness` 只取"相邻两次跳动的
间隔"。如果阻塞发生在**第一次跳动之前**（本次就是：`decided` 排队信号先跑完整个 restore，
定时器还没跳过），间隔表里**一个空档都没有**——旧实现当场装成绿的（`ticks=29 gap=12.1ms`）。
修法是两头各钉一个时间戳（`__enter__`/`__exit__` 各 append 一次），改完立刻红在 **626–628 ms**。
这条不是测试写法的小事：**"不冻"这类红线用错的探针会静默失效**。

### 未改动

`pet/assistant/turn_rewind.py`（1522 行，**一字未动**）、`pet/assistant/assistant_styles.qss`（1803 行，
未动）、`tests/test_assistant_rewind_wiring.py`（384）、`tests/test_assistant_rewind_dirs.py`（507）、
`tests/test_assistant_turn_rewind.py`（510）、`pet/chat/**`、`pet/scheduler/**`、
`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、`pet/chat/widgets.py`、
`pet/modern_settings_dialog.py`、`tests/test_architecture.py`、`tests/test_perf_guards.py`
—— **全部 0 行**。零新增偏好键、零新增设置项、零新增依赖、零新增定时器、零视觉改动。

---

## 三、实现要点（为什么是这个形状）

### 3.1 为什么"只加一条线程"不够

`turn_rewind._LOCK`（`turn_rewind.py:187`）是模块级 `threading.RLock()`，`restore()` 整段在
`with _LOCK:` 里（`:922`）。只把 `restore` 搬后台，第二个 `/undo` 会在 GUI 线程上**等满**第一个
的时间——冻结从"撤回卡 2 秒"变成"点撤回这 2 秒没反应"。所以面板层必须有**单飞**，而且单飞闸
要挡在**确认卡之前**（`_precheck_undo`）与**直接入口处**（`undo_turn`）两个位置。

### 3.2 为什么是"挡住"而不是"排队"

内核第二次 `restore()` 是**幂等**的：`:1164`（`now_state == STATE_ABSENT` → `STATUS_ALREADY`）、
`:1196`（`live_sig == pre_sig` → `STATUS_ALREADY`），`_summarise` 把 `restored == 0` 且无
refused/failed 判成 `ok=True`。所以排队只会让用户多等一个 restore 换一句"已经是改前状态"——
把 2 秒的代价付两次。

### 3.3 同一把锁的第二个受害者：回合收口

`_finish_turn_rewind`（`panel.py:4707`）在回合终态被调三次（`:5710` / `:5841` / `:5899`），里面
`sink.close()` → `settle()` → 同一把 `_LOCK`（`turn_rewind.py:790`）。撤回在后台跑时它会在 GUI
线程上等锁——**这个冻结点是本批自己造出来的**（旧实现里 GUI 线程被 restore 占着，收口根本
不可能并发）。处置是"欠一次"：记进 `_rewind_owed`、返回 0，由撤回的完成信号触发
`_flush_rewind_owed` 补跑。

**代价（如实说）**：这一种情形下 `_finish_turn_rewind` 返回 0 ⇒ 那一轮卡上的「撤回这一轮」
入口**晚出现**，最坏等于一次撤回的时长（500 文件档实测 ≈2.3 s），**不是不出现**（用例 6 钉住
"最终仍出现"）。这比"回合结束时冻 2 秒"好得多，但它是真实的交付差异。

### 3.4 为什么不在 `has_live_work()` 里算上 `_undo_job`

那会让"撤回中关窗"变成"忙时关窗只隐藏"，而 `release_window_when_idle` 只认 QThread worker
（Python 线程不在它的判据里），于是一个隐藏的面板可能等不到下一次释放时机。本批的处置是
**令牌作废 + 不 join 线程**：窗口该收就收，迟到的报告一个字都不上屏。这条属于"改判据会扩大
到生命周期那一层"，刻意没做（见 §七）。

---

## 四、性能分析

环境：Windows 11 / Python 3.13.7 / PySide6 / `QT_QPA_PLATFORM=offscreen`（**离屏**，见 §五为什么）。
本机有实时防护。探针：GUI 线程上 10 ms 间隔的 `QTimer` 记时间戳，量**相邻两次跳动的最大间隔**
（不是平均值——冻住的判据就是"中间那一段什么都没发生"，平均值会被冻住前后密集的跳动摊薄）。

### 4.1 500 文件目录（3 子目录 × 167 = 501 文件）n=5，**实测**

| 指标 | 本批之后 | 本批之前（同一脚本/同一台机器） |
|---|---:|---:|
| **GUI 线程单次最长阻塞** | **14.5 / 15.5 / 17.4 ms**（min / p50 / max） | **2198 / 2294 / 2312 / 2364 ms**（四次独立运行；`REWIND-DIRS` 记 1971 ms） |
| 点「允许」这一个调用的同步耗时 | **0.7 – 2.2 ms** | ≈ 整个 restore（2213–2336 ms） |
| `undo_turn` 起手（GUI 线程，空 restore 的桩） | **p50 371.5 µs / p95 889.4 µs**（n=60） | **≈ 2023 ms**（= 点一下就要等它做完） |
| 撤回总时长（worker，从点允许到回执） | **2213 – 2336 ms** | 2286 – 2364 ms |
| `QTimer` 子对象（`findChildren(QTimer)`） | **6**（与改前**同一个数**，逐档核过：5→5→6→6） | 6 |
| `assistant-*` 残留线程（撤回完成后） | **0** | 0（没有那条线程） |
| 回执 | `撤回了 504 处：卷0、卷1、卷2 等` | `撤回了 504 个文件：卷0、卷1、卷2 等` |

> 逐条原始行（`/tmp/p11-perf.py`，n=5）：
> `fs_delete 1440.8 | settle 27.5 | 点允许 2.2 | 撤完 2230.2 | GUI 最长阻塞 15.1`
> `fs_delete 1447.7 | settle 27.1 | 点允许 0.8 | 撤完 2335.8 | GUI 最长阻塞 15.5`
> `fs_delete 1351.7 | settle 26.5 | 点允许 0.7 | 撤完 2224.5 | GUI 最长阻塞 17.4`
> `fs_delete 1398.5 | settle 25.9 | 点允许 0.7 | 撤完 2239.0 | GUI 最长阻塞 16.1`
> `fs_delete 1465.3 | settle 29.3 | 点允许 0.7 | 撤完 2213.1 | GUI 最长阻塞 14.5`

**代价搬到哪里了（诚实的一句话）**：搬到了**一条短命 daemon 线程**（`assistant-undo`，只在撤回
期间存在）与**一次排队信号**。**总时长没变**（2213–2336 vs 2286–2364 ms，噪声内），本批买到的
只有"这两秒不再冻界面"。一次 `threading.Thread(...).start()` 实测 **132.7 µs**（n=100），
一次 `_UndoHop.finished` 排队投递是 Qt 事件队列的一次投递（`_precheck_undo` 单飞闸的对照：
**0.4 µs**，见 4.3）。

### 4.2 3 文件目录 n=3，**实测**

| 指标 | 本批之后 |
|---|---:|
| 端到端（点允许 → 回执上屏） | **p50 20.7 ms** |
| GUI 线程最长阻塞 | 12.0 / 12.1 / 15.3 ms（**探针分辨率下限**：定时器间隔就是 10 ms，这一档量不出更好） |
| 回执 | `撤回了 3 处：n0.txt、n1.txt、n2.txt` |

**结论**：3 文件那一档（22 ms）搬不搬后台用户都感觉不到，但**没有变慢**——多出来的是
132.7 µs 的线程创建 + 一次排队，落在 20.7 ms 的噪声里。

### 4.3 微基准（n=200，**实测**）

| 项 | 数字 | 说明 |
|---|---:|---|
| `_precheck_undo()`（有在飞撤回） | **0.4 µs** | 单飞闸：一次属性读 + 一句字符串，**不读盘** |
| `_precheck_undo()`（空闲，读盘） | **559.1 µs** | 既有成本（装配 sink + `sink.changes()`），本批未改 |
| 一次 `Thread` 创建 + 回收 | **132.7 µs** | 每按一次撤回一次，不驻留 |
| `time.perf_counter()` 两次（基线噪声） | 0.200 µs | 用来判断上面那些数字的位数 |

### 4.4 逐条回答模板要求

- **稳态开销**：**0**。空闲、打字、开窗、回合运行都没有新增路径——三个字段是三次赋值，
  `_precheck_undo` 的单飞判据是 `is not None`（0.4 µs，且只在用户真敲 `/undo` 时跑）。
- **新增路径成本与触发频率**：撤回起手 **371.5 µs**（每次撤回一次）、一次线程创建
  **132.7 µs**（每次撤回一次）、收口欠一次 **= 一次延迟**（不是额外工作）。**触发频率** =
  用户按 `/undo` 或点卡上「撤回这一轮」的次数。
- **新增系统调用/网络/磁盘**：**0**。`restore()` 的磁盘动作与改动前**逐字节相同**（同一份内核
  代码，只是换了线程）。
- **新增线程**：**+1 条短命 daemon 线程**（`assistant-undo`），只在撤回期间存在，结束即退；
  实测撤回完成后 `assistant-*` 线程数 **0**。
- **新增定时器**：**0**。刻意没用 `QTimer.singleShot` 去轮询"锁放开了没有"（取证 §2.3 给的
  25 × 120 ms 写法）：触发器换成撤回自己的完成信号，`settle()` 拿锁零等待。`findChildren(QTimer)`
  在改前/改后逐档都是 5→5→6→6。
- **内存**：+1 个 `_UndoHop`（QObject，几十字节）+ 一个三键 dict + 一个列表，撤回结束即释放；
  没有任何缓存或累积。

---

## 五、实机运行记录

### 5.1 先红（预实现，存档输出逐字）

复现方式：把 `panel.py` 的六处改动反向打回（补丁脚本 `/tmp/revert-p11.py`），**只改产品代码、
不动测试**，跑最终版测试文件：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_rewind_offthread.py tests/test_assistant_rewind_ui.py
E               AssertionError: GUI 线程被阻塞了 628 ms（预算 200 ms）
E               AssertionError: 第二次不许弹一张注定要取消的卡
E               AssertionError: 目录不是文件，这一句把目录数成了文件：撤回了 4 个文件：子目录、空的、笔记.txt 等
E               AssertionError: GUI 线程单次最长阻塞 2198 ms（预算 200 ms）
E           AssertionError: 卡上入口现在先不给（补跑时再给）
E           AssertionError: 「停止」不许把后台那次撤回扔掉
E           AssertionError: 撤回了 4 个文件：报告.md、配置.txt、归档/旧稿.txt 等
E           assert '正在撤回' in '撤回了 4 个文件：报告.md、配置.txt、归档/旧稿.txt 等'
E           AssertionError: 撤回了 4 个文件：报告.md、配置.txt、归档/旧稿.txt 等
E           assert '撤回了 4 处' in '撤回了 4 个文件：报告.md、配置.txt、归档/旧稿.txt 等'
FAILED tests/test_assistant_rewind_offthread.py::test_the_gui_thread_keeps_pumping_while_a_slow_undo_runs
FAILED tests/test_assistant_rewind_offthread.py::test_a_second_undo_while_the_first_is_running_does_not_open_a_card
FAILED tests/test_assistant_rewind_offthread.py::test_a_directory_undo_counts_places_not_files
FAILED tests/test_assistant_rewind_offthread.py::test_a_five_hundred_file_directory_undo_does_not_block_the_gui
FAILED tests/test_assistant_rewind_offthread.py::test_hiding_the_panel_drops_a_late_undo_report
FAILED tests/test_assistant_rewind_offthread.py::test_a_turn_finishing_during_an_undo_is_owed_and_is_settled_afterwards
FAILED tests/test_assistant_rewind_offthread.py::test_stopping_while_an_undo_runs_does_not_abandon_it
FAILED tests/test_assistant_rewind_offthread.py::test_undo_turn_reports_the_in_flight_job_and_does_not_restore
FAILED tests/test_assistant_rewind_ui.py::test_slash_undo_asks_through_the_exec_confirm_card_and_restores_the_files
9 failed, 11 passed in 27.15s
```

> 第 6 条（欠一次）的红是 `assert 1 == 0`：旧实现里 `_finish_turn_rewind` 照常做完并返回 1。
> 它锁的是**本批新造出来的冻结点**（撤回搬后台之后 `settle()` 才会等锁），不是旧实现的缺陷——
> 这一条如实标注，不当成"旧 bug 被抓"。

### 5.2 后绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_rewind_offthread.py tests/test_assistant_rewind_ui.py
20 passed in 18.48s
```

**验收命令逐字**（本批的六件套，与开工前**条数完全相同**：248）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_rewind_ui.py tests/test_assistant_rewind_wiring.py \
    tests/test_assistant_rewind_dirs.py tests/test_assistant_turn_rewind.py \
    tests/test_assistant_panel.py tests/test_perf_guards.py
248 passed in 114.42s (0:01:54)
```

开工前同一套（两次跑，`67` + `181`）= **248**，逐字相同。

加上新文件的七件套：

```
$ ... tests/test_assistant_rewind_ui.py ... tests/test_perf_guards.py \
    tests/test_assistant_rewind_offthread.py
256 passed in 132.77s (0:02:12)
```

相邻切面（只读，未改）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_ui.py tests/test_assistant_slash_commands.py tests/test_assistant_s6.py
166 passed in 24.08s
```

静态检查：

```
$ python -m ruff check pet/assistant/panel.py tests/test_assistant_rewind_ui.py \
    tests/test_assistant_rewind_offthread.py
All checks passed!
```

### 5.3 用户可见行为（离屏实证，**不是** `python -m pet`）

- **撤回中的状态行**：「正在撤回…（目录大的话要一两秒）」（用例 1 的 `saw_running` 钉住，
  旧实现这一格是"回执已经出现了"）。
- **回执**：`撤回了 504 处：卷0、卷1、卷2 等` / `撤回了 3 处：n0.txt、n1.txt、n2.txt`。
- **连按两次**：第二次**不弹卡**，状态行「上一次撤回还没做完（大目录要一两秒），等它一下」。
- **失败分因**（不改语义，逐条仍走 `turn_rewind.REASONS`）：外部改动 → `REASONS[CODE_TARGET_CHANGED]`；
  快照淘汰 → `REASONS[CODE_EVICTED]`（不弹卡）；未收口 → `REASONS[CODE_UNVERIFIED]`（不弹卡）。
  三条都由 `tests/test_assistant_rewind_ui.py` 的既有用例继续钉住（本批只改了等待形制）。

### 5.4 未跑（如实记录）

- **全量 pytest**：禁止（会争内存把进程跑崩，已发生两次）。本批只跑验收六件套 + 新文件 +
  相邻三切面。
- **`python -m pet`**：禁止。**没有真机截图**——本批零视觉改动（`assistant_styles.qss` 一行未改、
  撤回中复用既有 `kind="busy"`），截图只能证明"中文正常"，那一条由既有 `QT_QPA_PLATFORM=windows`
  截图族覆盖。**离屏**（`QT_QPA_PLATFORM=offscreen`）跑的是真 PySide6 事件循环、真磁盘、真线程，
  与"真机"的差别只在窗口是否真的画在屏上。

### 5.5 变异检验（本批自己动手拆过的地方）

| 变异 | 期望 | 实测 |
|---|---|---|
| 活性探针去掉两头时间戳（退回"只量相邻跳动"） | 旧实现应装成绿的 | ✅ 装绿（`ticks=29 gap=12.1ms`）⇒ 已修 |
| 六处产品改动全部反向打回 | 9 条红 | ✅ `9 failed, 11 passed`（多出的那条是后加的「停止」） |
| 反向打回后再恢复 | 20 条全绿 | ✅ `20 passed` |
| `findChildren(QTimer)` 改前/改后 | 数字相同 | ✅ 5→5→6→6（两档） |

---

## 六、测试与验证

| # | 门 | 结果 |
|---|---|---|
| 1 | 回退界面族 + 新红线族 | **20 passed**（12 既有 + 8 新增） |
| 2 | 内核零回归（`rewind_dirs` / `rewind_wiring` / `turn_rewind`） | 全绿，**条数与改前相同**（内核真的没动） |
| 3 | 验收六件套 | **248 passed**（= 开工前 248，逐字相同） |
| 4 | 七件套（含新文件） | **256 passed** |
| 5 | 相邻三切面（slash_ui / slash_commands / s6） | **166 passed** |
| 5b | 交付证据纪律（本报告的三章节 + INDEX 登记） | `tests/test_pr_report_discipline.py` **443 passed**；与验收六件套合并跑 **691 passed in 117.95s** |
| 6 | `ruff check`（三个改动文件） | **All checks passed!** |
| 7 | 骨架行预算 | `panel.py` 无守卫（7100 → 7215）；`app.py` / `overlay_shell.py` / `chat/widgets.py` / `modern_settings_dialog.py` **一行未动** |
| 8 | 未跑（禁止） | 全量 pytest、`python -m pet` |

---

## 七、已知限制与后续

1. **量词选的是「处」不是「3 个文件 + 3 个目录」（方案 A，取证 §3.2 的裁决）**。要做"文件/目录分开
   数"必须给 `RestoreResult` 加 `is_dir` 并在 5 个构造点填（`rewind_tree` 的单步结果**已经带**
   `kind`），那是动 1522 行、被 17+ 条用例守着的内核。取证文件明确裁定"不做，记进 BACKLOG"；本批
   遵守（`turn_rewind.py` 一字未动）。**这条要进 `D:/dsh-pet-src/.scratch/BACKLOG.md`**——本批的
   允许文件清单里没有它，所以只在这里登记，请下一批或主线顺手落地。
2. **关窗后台线程仍可能在写盘**：不 join（半路杀掉会留下删了一半的目录）。若用户在撤回期间关窗
   并**立刻退出进程**，恢复可能被截断。这是**既有**风险面（关窗时也可能有工具在写盘），本批不新增
   最坏情况，但既然现在这两秒是"看不见的在跑"，它更容易被撞上——**点名在此**。
3. **撤回到一半关窗 → 那一轮快照留在"未收口"**：`_rewind_owed` 在令牌作废时被清空（窗口没了，
   那份账单要碰的卡片也销毁了），此后 `/undo` 会如实说「未收口」。**不猜、不假装收过**。
4. **换会话不清令牌**：`new_session()` 不调 `_cancel_command_confirmation`，所以撤回在后台跑时
   换会话，回执仍会上屏到新会话的状态行。这是刻意的（窗口还在、那一刻的事实仍然为真），
   与"关窗/隐藏"（窗口没了）不是一类。
5. **`has_live_work()` 不算 `_undo_job`**（理由见 §3.4）。后果：撤回中关窗，窗口真的被释放，
   晚到的报告被令牌丢掉；恢复本身由 daemon 线程做完或随进程结束。
6. **入口晚出现**：撤回期间结束的回合，卡上「撤回这一轮」最坏晚 2.3 s 出现（用例 6 钉住"最终出现"）。
7. **零真机截图**：见 §5.4。

---

## 八、风险与回滚

| # | 风险 | 处置 / 判据 |
|---|---|---|
| 1 | 撤回线程与第二次撤回抢同一棵快照目录 | 单飞闸挡在预检与直接入口两处；用例 2/7 断言 `restore` 只被调 1 次 |
| 2 | 冻结点从 `/undo` 挪到回合收口 | 欠一次 + 用例 6（GUI 阻塞 < 200 ms 且入口最终出现） |
| 3 | 迟到报告打到新状态上 | 令牌（`_undo_seq`）+ 用例 5 |
| 4 | 新增定时器被既有"零 timer"断言咬住 | 一个都没加；`findChildren(QTimer)` 改前/改后逐档相同（5→5→6→6） |
| 5 | 文案改动撞上别的批次的断言 | 全仓 `grep -rn "撤回了" pet/ tests/`：只剩 `rewind_tree.py` 两句注释（文件级描述，语义正确）与本批的三个文件 |
| 6 | 与别的批次撞 `panel.py` | 本树 `panel.py` 归本批独占；改动集中在回退区（`_finish_turn_rewind` / `undo_*` / `_cancel_command_confirmation`），**不动** `_handle_command_text` 派发区（与下一个 `/undo` 相关批次冲突面最小） |

**回滚**：把 §二「实现」里那 8 段反向打回即可（补丁已机械验证过：反向 → 8 红，恢复 → 19 绿）。
测试文件是纯新增 + 3 处放宽等待，回滚产品代码后它们会重新红在"异步契约"上，不会静默通过。
