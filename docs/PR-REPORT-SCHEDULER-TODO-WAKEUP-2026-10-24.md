# 调度器接回待办后的真实唤醒、no-chat 变体的确认面依赖方向（2026-10-24）

> **基线**：`1a719ed2`（`docs: 补齐审查修复报告索引与结构预算余量`）
> **分支**：`fix/45-scheduler-todo-nonchat`　**日期**：2026-10-24
> **范围**：10 个文件（实现 5 改 + 1 新建、测试 3 改 + 1 新建，另加本文档）
> **关联**：[调度器工具面契约补齐](PR-REPORT-SCHEDULER-CONTRACT-2026-10-24.md)
> （上一批把"关开关交还待办 tick"补齐，本批修的是**反方向**：重新接管之后的唤醒）、
> [确认卡的父窗归一](PR-REPORT-SCHEDULER-CONFIRM-PARENT-2026-10-24.md)、
> [no-chat 变体的 chat 声明与可用性判据](PR-REPORT-NONCHAT-MANIFEST-2026-10-24.md)

## 一、核心特性

两个缺陷，一个共同点是"**看起来接管了 / 看起来能导入，实际什么都不会发生**"。

| # | 缺陷 | 用户看到什么 | 修法 |
|---|---|---|---|
| A | 待办 tick 由谁推进没有唯一真值；重新接管后也没有重新排表 | 面板里关掉再打开「启用定时任务」→ 待办到点**不提醒**，界面上没有任何提示；默认关启动的用户打开开关后，调度器拿不到待办（它还自己跑自己的 30s 表） | 装配层建立**唯一归属状态机**（`TodoTickOwner`），输入只有事实、输出只有结论；`TodoSource` 新增 `next_fire()`，`rearm()` 把"下一档待办到点"算作候选；`attach_todo_source()` 成功后补一拍 + 重排 |
| B | `pet/scheduler/create_confirm.py` 顶层 `import ..chat.exec_confirm` | no-chat 打包变体（PyInstaller `--exclude-module pet.chat`）里**定时任务的创建/取消永远失败**（永远 `no_surface`），产物与源码树行为不一致 | 把确认面的通用 UI 零件（`widget_parent` / `_GuardedButton` / `sanitize_display` / `BIDI_CONTROLS`）搬进 `pet/confirm_ui.py`（不在 `pet.chat` 下），`create_confirm` 依赖新模块，`exec_confirm` 继续 re-export 旧名 |

顺手修：任务面板保存失败模态框正文里的 Markdown 星号（`QMessageBox` 不渲染 Markdown，
用户看到的是 `**磁盘上**` 原文）。

**红线 / 不变量**：

- 接管与否**只有一个结论**（`todo_tick_owner`），不再靠两个布尔互相猜；
- 任何时刻**恰好一套 tick**：不会两套同时推进，也不会一套都没有；
- 接管失败 / 体检不过 / 迁移冲突一律回退待办自己的 30s 表（"没人 tick"比"两套都跑"更糟，
  沿用 v3 D1 的既有取舍）；
- 待办的触发语义（提前档 / 正点档 / 宽限窗 / 出窗静默盖戳 / once 归档）逐位不变：
  `next_fire()` 只回答"下一次该醒的时刻"，不参与判定；
- 归一化 / 真实点击判定 / 纯文本清洗**仍然只有一处实现**（`pet/confirm_ui.py`）；
- 零新增配置键、零新增线程、零新增网络 / 系统调用；不改 `roleplay_state.py`、
  `compaction.py`、`prompt.py`、`chat/widgets.py`、`app.py`、构建脚本与行数预算。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/services/scheduler.py` | +130 / −61 | **待办 tick 归属状态机**。① 新增 `TodoTickOwner`（`absent`/`todo`/`scheduler`）与只读属性 `todo_tick_owner`；② `assemble_scheduler()` 初始化 `_pending_todo_source`（**谁**是这个进程的待办服务，与总开关无关）与 `_todo_tick_owner`（**现在**归谁）；③ 新增 `_scheduler_running()`（对象在 ≠ 表在跑）、`_todo_tick_desired()`（唯一判据）、`_apply_todo_tick_state()`（唯一落地口，并记下实际归属）；④ `attach_todo_tick_source()` 无条件登记源，返回值改成**当下结论**（真接管成功才是 `True`），旧实现是"以后会接管"的预测——预测型返回值会让两套表都停着；⑤ `_attach_pending_todo_source()` 改成返回 bool，失败**不再清空** `_pending_todo_source`（清了就变成下次无法接管）；⑥ `_sync_scheduler_service()` 关闭分支先停内核、再走状态机交还、最后才释放对象（面板开着时摘源要落在活着的服务上），并且"wanted 但服务建不出来"也走交还（旧实现直接 `return`，谁都不 tick）；⑦ `release_todo_tick()` / `on_scheduler_toggled()` 都只是状态机的入口 |
| `pet/scheduler/service.py` | +44 / −7 | 接管即唤醒。① `attach_todo_source()` 成功之后 `_tick_todo_source(now)`（接管这一刻窗内还没交付的那一档当场交付）+ `rearm()`（`_started` 时）；② `rearm()` 新增待办候选：`self._todo_source` 在场时把 `next_fire(now)` 并入候选集，**不并入库就等于接管成功后表直接停**；③ `replan_now()` 里内联的 `_todo_source.tick` 抽成 `_tick_todo_source()`，与 ① 共用一份（两处各写一份就是两套错误处理）；④ 新增 `_todo_next_fire()`（算不出来只少一个唤醒点，不许炸掉重排） |
| `pet/scheduler/todo_adapter.py` | +75 / −4 | 唤醒时刻的唯一算法。① 新增 `TodoSource.next_fire(now)`：返回**严格晚于 now** 的下一次到点（把"已经到点"塞回来会得到 `now`，被 `MIN_ARM_MS` 钳成 100ms 一拍忙等）；② 新增 `_upcoming_fires()` 看**两天**——`pet.todo.reminder._fire_datetimes` 只回答"现在该判哪一次 occurrence"，"今天 08:00 那一档已过"的条目在那里拿不到未来时刻，只按它算会得到零候选 → 表停 → **明天也不响**（本轮实测踩到）；③ 新增 `_local_naive()`，`tick()` 与 `next_fire()` 共用一次时区换算 |
| `pet/confirm_ui.py` | +95（新） | 确认面的通用 UI 零件：`BIDI_CONTROLS`、`sanitize_display`、`widget_parent`、`_GuardedButton`，代码逐字节搬自 `pet.chat.exec_confirm`（含全部注释里的纪律说明），只依赖 Qt。落在 `pet/` 顶层：依赖方向是"确认面 → 通用零件"，不是"定时任务 → chat" |
| `pet/chat/exec_confirm.py` | +3 / −70 | 四个符号改为从 `..confirm_ui` import 回来，`__all__` 不变（旧名仍是本模块 API，保兼容）。本模块其余行为零改动 |
| `pet/scheduler/create_confirm.py` | +4 / −2 | 顶层依赖从 `..chat.exec_confirm` 换成 `..confirm_ui`；模块 docstring 写出这条纪律（no-chat 变体里否则永远 `no_surface`） |
| `pet/scheduler/panel.py` | +6 / −2 | 保存失败模态框正文去掉 Markdown 星号（`**磁盘上**` → `磁盘上`），docstring 写明 `QMessageBox` 是纯文本控件 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_scheduler_todo.py` | +312 / −4 | 新增 P2-A 段：用**真装配族**（`TodoAssembly` + `SchedulerAssembly`）+ 真 `TodoReminderService` + 真 `SchedulerService`（只注入墙钟）覆盖四种状态——启动即开 / 启动关（含面板里打开）/ 开→关 / 关→开，另加"四态总表"（任意时刻恰好一套 tick）、"今天那一档已过仍要留着明天的唤醒点"、`next_fire` 的纯函数判据（daily 看两天、once 只看自己那天、提前档 5 分钟）。唤醒用真 `QTimer` + 真事件循环验证（时钟只比到点早 1 秒，不用等 30s）。旧 P2 三条按真面板顺序（**先落盘、再动内核**）补上配置翻转 |
| `tests/test_scheduler_no_chat_confirm.py` | +185（新） | 缺陷 B：子进程用 `sys.meta_path` 屏蔽 `pet.chat`，断言 `pet.scheduler.create_confirm` 仍能导入、`QWidget`/`QObject` 父窗下都能建卡、`runtime.build_service()` 的 `confirmer` 不是 `None`、`sys.modules` 里零 `pet.chat`；静态守卫"`create_confirm.py` 顶层不许 import `pet.chat`"；chat 变体不变（四名 re-export 且与 `pet.confirm_ui` **同一对象**，清洗/真实按下判定行为照旧） |
| `tests/test_scheduler_panel.py` | +16 / −0 | 保存失败模态框正文是纯文本（含 `磁盘上`、不含 `**`） |

### 未改动（故意）

`pet/app.py`（骨架，`open_scheduler_panel` / `_scheduler_panel_finished` 一行未动）、
`pet/services/todo.py`、`pet/todo/reminder.py`（`start_own_tick` / `stop` 原样复用）、
`pet/scheduler/runtime.py`（`build_service` 的接线一字未改）、
`roleplay_state.py` / `compaction.py` / `prompt.py` / `chat/widgets.py`、三份构建脚本、
行数预算常量。

## 三、实现要点

### A. 为什么必须是状态机

改动前，"待办 tick 归谁"有两处各自记录：服务上的 `_todo_source`（挂着没有）与装配层
的 `_pending_todo_source`（"这是谁的 tick"，但**只在总开关为真时才写**）。两者在三条
路径上说不同的话：

| 路径 | 改动前 | 结果 |
|---|---|---|
| 启动即开 | `start()`（replan/rearm，此时源还摘着）→ 通知接管 → 挂源 + 停待办表 | 表已停、源刚挂 ⇒ **零唤醒**，待办到点不响 |
| 启动关 → 面板打开 | 待办 `start()` 时 `wanted` 为假 → 不登记源 | 面板打开开关后 **无源可接管**，待办自己那张表还在跑 |
| 关 → 开 | 同第一行 | 同第一行（表停、源挂） |

现在只有两个字段：`_pending_todo_source`（**谁**，与开关无关）与 `_todo_tick_owner`
（**现在**归谁）。后者永远由 `_todo_tick_desired()` 现算（事实：总开关 + `service.started`
+ 实现期回退开关 `owns_todo_tick`），由 `_apply_todo_tick_state()` 落地并记下**实际**
归属（接管失败时结论是 `todo`，不是"以为接管了"）。面板、配置同步、待办服务启动三条
路径都汇到这一个口，`release_todo_tick()` / `on_scheduler_toggled()` 只是它的别名。

`attach_todo_tick_source()` 的返回值也改成"当下的结论"：旧实现返回"以后会接管"的预测，
待办服务据此停掉自己的 30s 表，而接管方可能根本没把表排上——那正是"两套都停着"的
形态。改后返回值只可能是"现在真的接管成功"，其余情况待办自己跑表。

### B. 唤醒靠"候选集"而不是新增表

`rearm()` 的语义是"按最早的下一个候选时刻排单次表，没有候选就停表"（空转期零唤醒，
S3）。待办成为数据源之后，"下一档待办到点"必须**也是一个候选**，否则接管成功那一刻
（调度器自己没有任务、也没有在途确认）候选集为空 → `timer.stop()` → 谁都不推进待办。

`TodoSource.next_fire(now)` 只回答"下一次该醒的时刻"：

- 只返回**严格晚于 now** 的时刻。把"已经到点"塞回候选会得到 `now`，被 `MIN_ARM_MS`
  钳成 100ms 一拍（同 `_PENDING_REARM_S` 那条注释里的历史事故）；
- **daily 看两天**：今天那一档可能已经过去，而它明天还要响——只按
  `_fire_datetimes`（回答"现在该判哪一次 occurrence"）算会得到零候选，表停，明天也不响。
  这一条是本轮实测踩到的（见 §五 探针 2）；
- once 只看自己那天；越过自己那天就没有下一次（不许拿"明天"顶替）；
- 触发时刻与 `advance_todo_state` 同源（提前档 = 正点档 − `lead_minutes`），不新造判定。

接管那一拍的动作顺序：`attach_todo_source()` → 迁移盖戳 → **立刻 tick 一次**（窗内还没
交付的那一档当场交付）→ `rearm()`（把下一次到点排上）→ 装配层 `todo.stop()`。三步
之间没有事件循环，所以不存在"两边都不跑"或"两边都跑"的窗口。

### C. 依赖方向：确认面 → 通用零件

`widget_parent` / `_GuardedButton` / `sanitize_display` 原先住在 `pet.chat.exec_confirm`，
于是 `create_confirm` 顶层 `import pet.chat`：no-chat 变体里 `runtime.build_service()`
那次 import 抛 `ModuleNotFoundError`，被 `except` 吞成 `confirmer = None`，`create_task`
/ 取消一律 `no_surface`。搬到 `pet/confirm_ui.py` 之后依赖方向是"两个确认面 → 通用零件"，
两个包互不 import；`exec_confirm` 继续 re-export 旧名（测试断言两边是**同一个对象**，
所以"这扇门拦了、那扇门忘了"的形态仍然不可能出现）。

## 四、性能分析

**方法（可复现）**：取样脚本 `%TEMP%\bench_batch.py`（同目录另存，内容见下）；
环境 Windows 11 / Python 3.13.8 / PySide6（本机），`QT_QPA_PLATFORM=offscreen`，
`timeit.repeat(number=n, repeat=5)` 取**最优**值。

| 指标 | 实测 | 归属 |
|---|---|---|
| `TodoSource.next_fire`（1 条待办） | **8.76 µs/次**（n=2000） | 新增，每次 `rearm()` 一次 |
| `TodoSource.next_fire`（5 条待办） | **21.56 µs/次**（n=2000） | 同上 |
| `TodoSource.next_fire`（100 条待办，条目上限） | **330.50 µs/次**（n=2000） | 同上（最坏） |
| `replan_now()+rearm()`（0 任务 / 5 条待办 / 一个 tick） | **139.22 µs/次**（n=500，含 `next_fire` 的 21.6 µs） | 热路径（≤60s 一拍） |
| 状态机落到 `scheduler`（真接管：建源 + 迁移 + 一拍 + 重排 + 落盘） | **3082.90 µs/次**（n=200，5 条待办） | 新增，一次开关点击一次 |
| 状态机落到 `todo`（摘源 + 起表） | **1.34 µs/次**（n=200） | 同上 |
| `pet.confirm_ui` 冷导入 | **232.3 ms**（中位，n=5，独立进程） | 新增模块（大头是 PySide6） |
| `pet.chat.exec_confirm` 冷导入（改动前 `create_confirm` 拖进来的链） | **434.5 ms**（中位，n=5） | 对照 |
| `pet.scheduler.create_confirm` 冷导入（改动后） | **286.0 ms**（中位，n=5） | 变**轻**（不再拖 `pet.chat` + `agent_exec`） |

**结论（逐条）**：

1. **稳态开销**：每拍（≤60s 一次，见第 2 条）多出 `next_fire()` 的 8.76–330.50 µs，
   即 139.22 µs 的整拍里约 15%（5 条待办）；按 60s 一拍折算 **0.0002% CPU**（139 µs / 60 s）。
   `attach_todo_source` 成功后多一拍 `tick` + 一次 `rearm`，与既有 tick 同量级。
2. **新增路径成本与频率**：状态机一次 1.34 µs（交还）～3.08 ms（真接管，其中含
   `TodoSource` 构造、盖戳迁移与两次落盘），**一次开关点击一次**。唤醒频率：接管前
   调度器"只有待办"的形态下候选集为空 → 表停（**零唤醒，也零交付**，这正是缺陷）；
   接管后**每个候选存在期间 ≤ 1 拍 / `MAX_REARM_MS`（60s）**——与"有定时任务"的既有
   形态完全同一档，没有新增唤醒上限（`MAX_REARM_MS` 未改）。没有候选时仍然**零唤醒**。
3. **系统调用 / 网络 / 磁盘 / 线程**：零新增。每拍不变（一次 `replan` + 一次待办 tick；
   待办 tick 只在条目变化时落盘，沿用 `set_items` 的既有语义）；没有新线程、没有新
   timer（仍是同一个 `QTimer`）、没有新网络。
4. **内存 / 缓存**：零增长。状态机只多两个字段（一个引用 + 一个枚举）；`next_fire`
   不建缓存；`pet/confirm_ui` 只是把已有代码换了个文件（净新增 0 逻辑行）。

## 五、实机运行记录

全部证据来自**本机真环境**（Windows 11、真 PySide6、offscreen 平台；真 `QApplication`、
真 `QTimer`、真事件循环、真 `TodoReminderService`/`SchedulerService`/`TodoStore`/落盘）。
探针脚本不进仓库：`%TEMP%\probe_a.py`（缺陷 A 四态）、`%TEMP%\probe_b.py`（缺陷 B）。

### 1. 缺陷 A 的现场复现（改动**前**，原样输出）

```
$ python %TEMP%\probe_a.py
1 startup-on      : todo_timer=False scheduler_timer=False armed_ms=0 attached=True  pending_source=True
1 bubbles: 0                     ← 接管成功、表却停着：待办到点不响
2 startup-off     : todo_timer=True  scheduler_timer=None  armed_ms=None attached=None pending_source=False
2 after-enable    : todo_timer=True  scheduler_timer=False armed_ms=0    attached=False pending_source=False
2 bubbles: 0                     ← 面板里打开开关：无源可接管，两套表并存
3 after-disable   : todo_timer=True  scheduler_timer=False armed_ms=0    attached=False pending_source=True
4 after-reenable  : todo_timer=False scheduler_timer=False armed_ms=0    attached=True  pending_source=True
4 bubbles: 0                     ← 关→开之后没有任何人在跑表
```

### 2. 同一个探针（改动**后**）

```
1 startup-on      : owner='scheduler' todo_timer=False scheduler_timer=True armed_ms=1000 attached=True pending_source=True
1 bubbles: 1                     ← 排到下一次到点（1000ms），到点响一次
2 startup-off     : owner='todo'      todo_timer=True  scheduler_timer=None armed_ms=None attached=None pending_source=True
2 after-enable    : owner='scheduler' todo_timer=False scheduler_timer=True armed_ms=1000 attached=True pending_source=True
2 bubbles: 1                     ← 关机启动的用户打开开关后也真的接管+唤醒
3 after-disable   : owner='todo'      todo_timer=True  scheduler_timer=False armed_ms=0    attached=False pending_source=True
4 after-reenable  : owner='scheduler' todo_timer=False scheduler_timer=True armed_ms=1000 attached=True pending_source=True
4 bubbles: 1
```

**同一探针顺手抓到的第二个缺陷**（本轮新增回归的来历）：把待办时间设成"今天已经过了"，
`next_fire` 第一版只按 `_fire_datetimes` 算，得到零候选：

```
SchedulerService.replan_now+rearm（0 任务 / 5 条待办）：armed_ms: 0  timer active: False
```

即"今天这一档已过 → 表停 → 明天那一档永远不响"。改成看两天后：

```
armed_ms: 60000  timer active: True
```

### 3. 缺陷 B 的现场复现（改动**前**，原样 traceback）

```
$ python %TEMP%\probe_b.py     # sys.meta_path 屏蔽 pet.chat，然后 import create_confirm
  File "D:\dsh-pet-wt-fix-schedtodo\pet\scheduler\create_confirm.py", line 39, in <module>
    from ..chat.exec_confirm import _GuardedButton, sanitize_display, widget_parent
  File "C:\Users\me\AppData\Local\Temp\probe_b.py", line 11, in find_spec
    raise ImportError("no-chat build: %s is excluded" % name)
ImportError: no-chat build: pet.chat is excluded
```

改动后同一命令：`OK: <function widget_parent at 0x…>`。子进程里进一步断言了
`runtime.build_service()` 的 `confirmer` 不是 `None`、`QWidget`/`QObject` 父窗都能建卡，
这两条已固化成 `tests/test_scheduler_no_chat_confirm.py`。

### 4. 用户可见行为的确认（面板文案）

跑 `tests/test_scheduler_panel.py::test_the_save_failure_warning_is_plain_text`（捕获
`QMessageBox.warning` 的实参）确认正文从

`任务是否运行跟着**磁盘上**的开关走（不是这一格勾选），所以这次改动没有生效。`

变成

`任务是否运行跟着磁盘上的开关走（不是这一格勾选），所以这次改动没有生效。`

### 5. 无法自动验证 / 未验

- **真可见窗口**：本机全程 offscreen，没有起可见窗口、没有人工点过确认卡与面板；
  "到点响一次"的证据是 fake win 的 `show_bubble` 计数 + 真 `QTimer` 回调，不是肉眼看气泡。
- **no-chat 产物的真实运行**：证据是子进程屏蔽 `pet.chat` 的等价条件 + 静态守卫，
  **没有真 PyInstaller `--exclude-module pet.chat` 构建**（按指令构建不在本批范围）。
- **30s 表的真实 tick**：回归只断言 `QTimer.isActive()` 与"接管后排到 1000ms 并真响一次"，
  没有等 30s 观察待办自己的表跑一拍（按指令不真等 30s）。
- 全量 pytest 未跑（按指令只跑聚焦族）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/` | **All checks passed** |
| 编译 | `python -m py_compile`（8 个实现文件 + 3 个测试文件） | 通过 |
| 调度器族 | `pytest -q tests/test_scheduler_{engine,model,panel,runtime,service,timeline,todo,tools}.py tests/test_scheduler_no_chat_confirm.py` | **235 passed**（16.1 s） |
| 待办 / 确认面族 | `pytest -q tests/test_todo_reminder.py tests/test_confirm_surface_parent.py tests/test_agent_exec_confirm_ui.py` | **74 passed**（5.3 s） |
| 架构 / 报告纪律 | `pytest -q tests/test_architecture.py tests/test_pr_report_discipline.py` | **306 passed**（5.7 s） |
| 功能模块守卫 | `pytest -q tests/test_feature_modules_gating.py tests/test_feature_gate_guards.py tests/test_module_manifest.py` | **291 passed**（42.8 s） |
| 本批合计 | 上面 11 个文件 + 架构/纪律（一条命令） | **600 passed**（24.4 s） |

**先红后绿**：新增 P2-A 五条 + `next_fire` 两条在改动前是
`AttributeError: '_TickHost' object has no attribute 'todo_tick_owner'`
（状态机不存在）；`tests/test_scheduler_no_chat_confirm.py` 在改动前收集期即
`ImportError: cannot import name 'confirm_ui' from 'pet'`，子进程那一条对应的现场
traceback 见 §五-3。

**消融（逐条回退，证明断言能区分新旧实现）**：

| 回退的东西 | 结果 |
|---|---|
| `rearm()` 不再把待办下一次到点并入候选 | **4 failed / 1 passed**（三条唤醒 + 四态总表） |
| `attach_todo_source()` 不再补一拍 + 重排 | **4 failed / 1 passed**（同上） |
| `attach_todo_tick_source()` 恢复"总开关关着就不登记源" | **1 failed**（启动关→面板打开那条，`todo` vs `absent`） |
| `next_fire()` 退回只按 `_fire_datetimes`（daily 只看今天） | **2 failed**（"今天那一档已过仍要留唤醒点" + `next_fire` 纯函数判据：`assert (None is not None)`） |
| `create_confirm` 顶层改回 `..chat.exec_confirm` | **2 failed**（子进程 no-chat + 静态守卫） |
| 面板正文改回 `**磁盘上**` | **1 failed**（纯文本断言） |

## 七、已知限制与后续

1. ~~**「待办提醒关了、调度器还挂着旧源」是既有缺陷，本批没动**~~ → **已在第二轮修掉，
   见 §九**：`_sync_todo_service()` 关闭时只 `todo_service.stop()` 并把
   `self.todo_service` 置空、**没有通知调度器摘源**，于是已接管的 `TodoSource` 仍攥着
   那个对象、`_prefs` 仍是关之前的快照——用户关掉「待办提醒」后，到点仍会收到提醒
   （探针实测 `bubbles=1`，连条目戳都被旧源写到盘上）。
2. **≤60s 一拍的轮询**：接管后只要存在候选（含下一档待办），表就按 `MAX_REARM_MS`
   上限睡（与既有"有定时任务"同档）。`MAX_REARM_MS` 是 §2.3.3 防自旋/时钟回拨的既有
   常量，本批不改；要更长睡眠得先解决时钟回拨的重新对齐问题。
3. `next_fire` 的最坏成本随条目数线性（100 条 = 330 µs/拍）。条目上限 `TODO_ITEMS_LIMIT`
   = 100，故上限可算；若将来放宽上限或改成"每分钟都要算"，需要按 item 预计算缓存。
4. **真机可见行为未验**（见 §五-5）：气泡上屏、面板文案、确认卡点击都只有 offscreen
   证据。建议合入前由主代理在真机上点一次「关开关 → 重新打开 → 等下一次待办到点」。
5. 未跑全量 pytest（按指令）。

## 八、风险与回滚

- **影响面**：调度器装配层与其服务（`pet/services/scheduler.py`、`pet/scheduler/`），
  待办的 tick 归属；确认面依赖方向（`pet/confirm_ui.py` 新文件 + 两个确认面各一行
  import）；面板一句文案。`app.py` 与其它服务族零改动。
- **没有新增配置键、没有迁移、没有落盘格式变化**：状态全部在内存里，重启后按事实重算。
- **回滚**：`git revert` 后无残留状态——`todo_items.json` 的 `fired_*_slot` 一直没被删
  （回退路径依赖它），`scheduler-state` 的 `__todo__` 盖戳是既有形态；唯一的行为回退是
  "重新接管后表停"的老缺陷回来（`tests/test_scheduler_todo.py` 的 P2-A 段会立刻变红）。

## 九、第二轮：待办提醒关掉后，已接管的源必须退役

> 本批（§一～§八）收尾时登记为"已知未修"的第 1 条，本轮单独修掉。
> **基线** `c313b845`（本批次第一轮）。

### 9.1 缺陷与现场复现

`_sync_todo_service()` 关掉「待办提醒」时只 `todo_service.stop()` + 置空，
**不通知调度器**。已接管的 `TodoSource` 仍攥着那个对象，它的 `_prefs` 是关之前的快照
（`enabled=True`）⇒ 调度器每一拍照旧按旧快照催条目、发提醒；更糟的是 `TodoSource.tick`
还会 `set_items()` 把条目戳写回**同一个** `todo_items.json`。面板开着时更隐蔽：对象被
保留（`todo_service` 仍是它），连"登记的源还是不是宿主上那个对象"都判不出它不该跑了。

探针（`%TEMP%\probe_c.py`，真装配族 + 真服务 + 真 QTimer，改动**前**）：

```
--- 服务释放（无面板） ---
关之前: owner=scheduler  scheduler_source=True  armed_ms=1000
关之后: owner=scheduler  scheduler_source=True  todo_service=False  timer_active=False
到点后（两拍 replan）: bubbles=1 notifies=0 条目戳='2026-10-24T09:57#due'
--- 面板开着（对象保留） ---
关之前: owner=scheduler  scheduler_source=True  armed_ms=1000
关之后: owner=scheduler  scheduler_source=True  todo_service=True  timer_active=False
到点后（两拍 replan）: bubbles=1 notifies=0 条目戳='2026-10-24T09:57#due'
```

两扇门都漏：气泡照发、条目戳照写（`owner` 还停在 `scheduler`，归属与事实不符）。

### 9.2 修法（仍然只有一条真值）

退役由**待办族自己声明**，与它启动时的 `attach_todo_tick_source()` 对称——只有待办族
知道"我这一族被关了"；调度器去读它的配置判据（`_todo_wanted`）就是造第二个真值。

| 文件 | 增删 | 改动 |
|---|---|---|
| `pet/services/todo.py` | +13 / −1 | `_sync_todo_service()` 关闭分支：`stop()` 之后、置空之前，调 `self.retire_todo_tick_source(released)`（鸭子类型 + 异常隔离，同 `attach_todo_tick_source` 的既有形态）。面板开着（对象保留）与对象被释放**两条子路径都经过这里** |
| `pet/services/scheduler.py` | +37 / −7 | ① 新增 `retire_todo_tick_source(todo_service=None)`：清掉登记的源 → 走状态机；带对象参数防错配（退役的不是当前登记的那个就忽略，重新开启时可能已换新对象）；② `_apply_todo_tick_state()` 的 `absent` 分支补上**摘源**（只摘、不起待办的表——源已退役，起表等于让关掉的提醒继续跑）；③ 抽出 `_detach_todo_source(reason)`，`_release_todo_source()` 复用它 |
| `pet/scheduler/service.py` | +5 / −0 | `detach_todo_source()` 与 `attach_todo_source()` 对称：摘源同样**改了排表候选集**，`_started` 时 `rearm()`。不重排会留下一个"没人要的唤醒"（表本来只为那一档待办排的，本来就该停） |
| `tests/test_scheduler_todo.py` | +94 / −0 | 三条 P2-B 用例（见 9.3） |

没有新增布尔：`_pending_todo_source = None` **就是**既有的"没有源"表示，退役只是
把它清掉再让状态机重新落地；没有"事后 refresh"，也没有一条绕过状态机的旁路。

### 9.3 红→绿与消融

先红（缺陷现场，`pytest -k p2b`）：

```
AssertionError: 没有待办服务在跑，归属只能是 absent
assert 'scheduler' == 'absent'          ← 3 failed（三条 P2-B）
```

三条用例覆盖的真路径（全部用 `_boot` 的真装配链 `_sync_todo_service` +
`_sync_scheduler_service`，不含 sleep）：

1. `test_p2b_turning_todo_reminders_off_retires_the_scheduler_source`：接管 → 关掉待办
   提醒 → `owner=absent`、`_todo_source is None`、调度器零唤醒、服务对象释放、
   **时钟推过到点后两拍 `replan_now()` 零交付**、条目戳仍是 `None`；再戳一次
   `_sync_scheduler_service()` 也不许把旧源捡回来；
2. `test_p2b_turning_them_back_on_rebuilds_the_source_and_resumes`：重新开启 → 重建服务
   对象（不是旧的）、重新接管、待办不再自己跑表、调度器表在跑，且关掉期间到点的那一档
   在重新开启时补上（与旧 30s 表 `start()` 的补发同口径）**只发一次**；
3. `test_p2b_the_panel_open_door_also_retires_the_source`：面板开着（对象保留）这一扇门
   同样摘源、同样不交付。

消融（逐条回退，全部还原并复跑绿）：

| 回退的东西 | 结果 |
|---|---|
| `_sync_todo_service()` 不再调 `retire_todo_tick_source()` | **3 failed**（三条 P2-B，回到缺陷现场） |
| `absent` 分支只清登记、不摘源 | **3 failed**（`_todo_source is None` 直接红） |
| `detach_todo_source()` 不重排 | **1 failed**（摘源后留下一个没人要的唤醒：`timer.isActive()` 仍为 True） |

### 9.4 实测与验证

探针（改动**后**，同一条命令）：

```
--- 服务释放（无面板） ---
关之前: owner=scheduler  scheduler_source=True  armed_ms=1000
关之后: owner=absent     scheduler_source=False todo_service=False  timer_active=False
到点后（两拍 replan）: bubbles=0 notifies=0 条目戳=None
--- 面板开着（对象保留） ---
关之前: owner=scheduler  scheduler_source=True  armed_ms=1000
关之后: owner=absent     scheduler_source=False todo_service=True   timer_active=False
到点后（两拍 replan）: bubbles=0 notifies=0 条目戳=None
```

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/` | **All checks passed** |
| 编译 | `python -m py_compile`（3 个实现文件 + 1 个测试文件） | 通过 |
| 调度器族 + 待办族 | `pytest -q tests/test_scheduler_{engine,model,panel,runtime,service,timeline,todo,tools}.py tests/test_scheduler_no_chat_confirm.py tests/test_todo_reminder.py` | **293 passed**（19.9 s） |
| 模块守卫 | `pytest -q tests/test_feature_modules_gating.py tests/test_feature_gate_guards.py` | **213 passed**（43.6 s） |
| 架构 / 报告纪律 / 确认面 | `pytest -q tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_confirm_surface_parent.py` | **310 passed**（6.4 s） |

**开销**：退役路径 = 一次 `detach_todo_source()`（`fall_back` 标记 + 一次 `rearm()`）+
状态机一次落地，量级与 §四 的"状态机落到 `todo`（1.34 µs）"同档，**一次开关点击一次**；
摘源后的 `rearm()` 通常是"零候选 → 停表"，不新增唤醒。零新增线程 / 系统调用 / 磁盘写。

### 9.5 本轮未验 / 遗留

- 真可见窗口与真机点击仍未验（同 §五-5）；证据全部是 offscreen 下的真 `QApplication`
  + 真服务 + 真 `QTimer`。
- 全量 pytest 未跑（按指令）。
- 一条**日志文案**的既有偏差本轮没动：`TodoSource.fall_back()` 的 warning 是
  `待办提醒回退为独立 30s tick（原因：…）`，退役路径（原因 `todo_source_absent`）其实
  没有任何表被起回来——这行字复用了 v3 起的模板，本轮未改（改它要动
  `tests/test_scheduler_todo.py` 里断言"回退"的旧用例）。诊断时以 reason token 为准。
  → **已在第三轮修掉，见 §10.6**。

## 十、第三轮：空态接管之后新增的待办必须立即可唤醒

> 本轮修第三轮审查（astra）确认的 P2：**调度器空态接管后，用户新增一条未来待办，
> 没有唤醒通知，仍然零 tick**——保存成功、面板显示"下一条"，到点什么都不响。
> **基线** `93459ced`。同时把上一轮 ds 指出的 P3 日志文案漂移一并登记并修掉（§10.6）。

### 10.1 缺陷与现场复现

复现链（三处各自的"看起来对"叠成一次静默漏提醒）：

1. 定时任务开着、**没有任何 schedule 任务**、没有在途确认、待办为空（或没有未来候选）
   → 接管**成功**（`todo_tick_owner == "scheduler"`），但 `TodoSource.next_fire()` 返回
   `None` ⇒ `rearm()` 零候选 ⇒ `timer.stop()`（零唤醒，这是空态该有的行为）；
2. 装配层认定接管成功，于是 `todo_service.stop()`——待办自己的 30s 表也停了；
3. 用户在待办面板里新增一条未来待办：`TodoReminderService.set_items()` 只落盘并更新
   `_items`，**没有通知任何人**；面板只 `reload_items()` 刷新列表。于是**没有任何人在跑表**。

探针（`%TEMP%\probe_p2c.py`：真装配族 + 真 `TodoReminderService`/`SchedulerService`/
`TodoStore` + 真 `QTimer`，只注入墙钟；改动**前**原样输出）：

```
=== 空态接管 → 新增一条未来待办 ===
1 空态接管后            : owner=scheduler todo_timer=False sched_timer=False armed_ms=     0 bubbles=0
2 set_items(...)        : True | rearm 次数=0
2 新增待办之后          : owner=scheduler todo_timer=False sched_timer=False armed_ms=     0 bubbles=0
3 到点(10:15)后泵事件    : 有提醒=False bubbles=0
4 再复算两拍            : bubbles=1（不许双发）        ← 手动 replan 才发出来：数据在、唤醒不在

=== 宽限窗内新增（正点档刚过 2 分钟） ===
2 窗内新增之后          : owner=scheduler todo_timer=False sched_timer=False armed_ms=     0
3 下一次唤醒            : armed_ms=0 (MAX_REARM_MS=60000 ⇒ 明天的正点档)
```

`rearm 次数=0` 就是缺陷本体：条目变了，排表没变。第 3 步泵了 3 秒事件循环也没有提醒
（表根本没起来）；第 4 步手动 `replan_now()` 才发出那一条——**数据一直在，缺的只是唤醒**。

### 10.2 修法：待办只报"我变了"，谁在跑表由装配方接

依赖方向不动：待办族**不 import 调度器**，它只多一个通知口；接线在调度侧的适配器
（`TodoSource`，由装配层构造）里完成，落地到调度器的**唯一**唤醒重算方法。

| 层 | 动作 |
|---|---|
| `TodoReminderService`（待办） | 新增 `set_change_notify(hook)`：装配方注入"条目被用户改了"的回调（`callable` 或 `None`）。`set_items()` 落盘并提交内存态之后叫一声——**只有 `notify=True` 时叫** |
| `TodoSource`（适配器） | 构造时把 `self._on_items_changed` 装到待办服务上；回退/退役时摘掉（`fall_back`）。`_on_items_changed` 转成 `scheduler.on_todo_source_changed()`，`_owns` 为假时不叫（那时表归待办自己） |
| `SchedulerService`（调度器） | 新增 `on_todo_source_changed()`：与 `attach_todo_source()` 成功路径**同一套动作**——先补一拍 `_tick_todo_source(now)`（窗内已到点的那一档当场交付），再 `rearm()`（下一次到点必须重新成为唤醒点）。`_started` 为假或没有源时直接返回 |

`set_items(notify=...)` 这个形参是必需的，不是方便开关：`TodoSource.tick()` **自己也会
写条目**（盖戳回写）。带通知写回就是「通知 → 重排 → tick → 盖戳 → 通知」的自我递归，
所以 `tick()` 里写的是 `set_items(new_items, notify=False)`——盖戳不是用户可见变化。

修后同一探针：

```
=== 空态接管 → 新增一条未来待办 ===
1 空态接管后            : owner=scheduler todo_timer=False sched_timer=False armed_ms=     0 bubbles=0
2 set_items(...)        : True | rearm 次数=1
2 新增待办之后          : owner=scheduler todo_timer=False sched_timer=True  armed_ms=  1000 bubbles=0
3 到点(10:15)后泵事件    : 有提醒=True bubbles=1
4 再复算两拍            : bubbles=1（不许双发）

=== 宽限窗内新增（正点档刚过 2 分钟） ===
2 窗内新增之后          : owner=scheduler todo_timer=False sched_timer=True  armed_ms= 60000 bubbles=1
3 下一次唤醒            : armed_ms=60000 (MAX_REARM_MS=60000 ⇒ 明天的正点档)

=== 交还之后改条目（消融方向） ===
1 关掉调度器之后         : owner=todo      todo_timer=True  sched_timer=False armed_ms=     0
2 改条目后 rearm 次数    : 0 （调度器不该被叫醒）
```

### 10.3 修改文件说明

`git diff --numstat`（相对基线 `93459ced`）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/todo/reminder.py` | +34 / −1 | `TodoReminderService` 多一个通知口字段与 `set_change_notify()` / `_notify_items_changed()`；`set_items()` 新增 `notify` 形参并在提交内存态后叫一声。docstring 写清"为什么必须有通知口"与"盖戳不是用户可见变化"。**不 import 调度器** |
| `pet/scheduler/todo_adapter.py` | +40 / −3 | `TodoSource.__init__` 装通知口、新增 `_on_items_changed()`（`_owns` 为假不叫、没有 `on_todo_source_changed` 不叫）；`tick()` 的盖戳写回改成 `set_items(..., notify=False)`；`fall_back()` 摘掉通知口，并把那句**文案漂移**改准（§10.6） |
| `pet/scheduler/service.py` | +16 / −0 | 新增 `on_todo_source_changed()`：补一拍 + 重排（与接管成功路径同一套动作，含"为什么两件事都要"的注释） |
| `tests/test_scheduler_todo.py` | +178 / −1 | P2-C 段 5 条用例（见 §10.4），`_boot()` 增加 `items=` 形参以支持空态接管 |
| `docs/PR-REPORT-SCHEDULER-TODO-WAKEUP-2026-10-24.md` | 本节 + §9.5 标注 | 第三轮记录；§9.5 的 P3 文案条目标注"已在第三轮修掉" |

**刻意未动**：`pet/services/todo.py`（退役/交还链路一行未改——它已经在调
`retire_todo_tick_source`）、`pet/services/scheduler.py`（状态机没变，接管成功与失败
的判据没变）、`pet/todo/panel.py`（面板不需要知道调度器：通知落在 `set_items` 这一层，
所以**新增/编辑/停用/删除/清空与"将来任何新的保存入口"**都自动覆盖，将来加一个
"批量导入"也不会漏）、`pet/app.py`、`roleplay_state.py` / `compaction.py` / `prompt.py`
/ `chat/widgets.py`、overlay、settings、构建脚本、行数预算常量、`pet/scheduler/runtime.py`。

零新增配置键、零新增线程、零新增 timer（仍是同一个 `QTimer`）、零新增网络/系统调用。

### 10.4 红→绿

先红（改动前，`pytest -q tests/test_scheduler_todo.py -k p2c`）：

```
>       assert service.timer.isActive() is True, "新增待办之后必须有人真的会醒来"
E       AssertionError: 新增待办之后必须有人真的会醒来
E       assert False is True
...
>       assert len(rearms) == 1
E       assert 0 == 1
2 failed, 1 passed
```

（第三条 `test_p2c_the_internal_stamp_write_does_not_trigger_another_rearm` 在改动前是
**空过**的——没有接线自然没有递归；它的作用是给修法上锁，见消融 B。）

五条用例（全部真装配链，只注入墙钟，无 sleep 猜时序）：

1. `test_p2c_adding_a_future_todo_after_an_empty_takeover_wakes_the_scheduler`：空态接管
   （断言 `sched_timer` 停着 = 现场）→ `set_items` 一条未来待办 → 表在 1 秒后到点上排好、
   待办自己的表仍停着 → 真事件循环里**准时响一次**、复算两拍不双发；
2. `test_p2c_add_edit_disable_delete_and_clear_each_rearm_once`：新增 / 再加一条（更晚的，
   不许把唤醒推后）/ 停用最近那条（按上限睡、不是停表）/ 重新启用 / 编辑时间 / 删除 /
   清空——**每一步恰好一次重排**，排到的时刻逐条断言，全程零气泡、待办自己的表全程停着；
3. `test_p2c_a_todo_added_inside_the_grace_window_is_delivered_at_once`：宽限窗内新增
   当场交付并盖戳，下一次唤醒是明天的正点档，复算不双发；
4. `test_p2c_the_internal_stamp_write_does_not_trigger_another_rearm`：tick 盖戳的写回
   **不触发**重排（`rearms == []`），盖戳照常落盘；
5. `test_p2c_after_handing_the_tick_back_item_changes_do_not_wake_the_scheduler`：消融
   方向——交还之后改条目不许把调度器叫醒（否则就是两套表的前奏）。

### 10.5 消融（逐条回退实现，全部还原并复跑绿）

| 回退的东西 | 结果 |
|---|---|
| `TodoSource.__init__` 不装通知口（= 缺陷现场） | **3 failed**（第 1/2/3 条） |
| `tick()` 的盖戳写回去掉 `notify=False` | **1 failed**（第 4 条：`assert [True] == []`，多出一次重排） |
| `on_todo_source_changed()` 只重排、不补那一拍 | **1 failed**（第 3 条：窗内那一档交不出去） |
| `on_todo_source_changed()` 只补拍、不重排 | **3 failed**（第 1/2/3 条：表没排上） |

### 10.6 顺手修掉的 P3：`fall_back()` 的日志文案漂移

上一轮 §9.5 登记的那条：warning 写的是
`待办提醒回退为独立 30s tick（原因：…）`，但**退役**路径（`todo_source_absent`，用户
关掉待办提醒）其实没有任何表被起回来——`fall_back()` 本身不起表，起不起由装配层按
归属决定（交还 → `start_own_tick()`；退役 → 谁都不起）。

改成（探针里的真实一行）：

```
待办提醒不再由调度器接管（回退原因：scheduler_disabled）；30s 表要不要起由装配层决定
```

只改这一句 + 它的 docstring；`tests/test_scheduler_todo.py` 里断言"回退"字样的旧用例
仍然绿（`回退原因` 保留了原 token）。

### 10.7 性能分析（实测）

**方法（可复现）**：`%TEMP%\bench_p2c.py`（不进仓库）；Windows 11 / Python 3.13.8 /
真 PySide6，`QT_QPA_PLATFORM=offscreen`；`timeit.repeat(number=300, repeat=5)` 取**最优**值。

| 指标 | 0 条 | 5 条 | 100 条（条目上限） |
|---|---:|---:|---:|
| `on_todo_source_changed()`（补一拍 + 重排，新增路径） | **10.04 µs** | **91.05 µs** | **1354.37 µs** |
| `set_items()`（`notify=True`，含原子落盘） | **1445.08 µs** | **1842.74 µs** | **4054.96 µs** |
| `set_items()`（`notify=False`，含原子落盘） | 1392.59 µs | 1595.21 µs | 2714.54 µs |
| 纯内存态对照（`save=False, notify=False`） | 0.29 µs | 20.71 µs | 403.14 µs |

**结论（逐条）**：

1. **稳态开销**：**零**。这条通知只在用户改条目时发生，不参与任何周期路径；`rearm()`
   的候选集、`MAX_REARM_MS`、每拍成本（139 µs 量级，见 §四）一字未变。
2. **新增路径成本与频率**：一次用户保存 = 一次 `on_todo_source_changed()`，
   10.04 µs（0 条）～1354.37 µs（100 条上限），叠在**既有**的一次原子落盘（1.4–4.1 ms，
   本批没有改动落盘路径）之上，即不到一次保存耗时的 1/3（100 条最坏）。频率 =
   用户点一次保存一次；面板一次点击的 js 级差别不构成体感差异。
3. **系统调用 / 磁盘写 / 线程**：零新增。实测一次"新增待办"仍只有 **1 次**
   `TodoStore.save`（`set_items` 自己那一次；补拍的 `tick` 因为盖戳未变不写盘），
   到点那一拍仍是 1 次（盖戳写回，与改动前同）。没有新线程、没有新 timer、没有新网络。
4. **内存**：零增长（待办服务多一个字段、`TodoSource` 多一个方法，无缓存）。

### 10.8 测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/` | **All checks passed** |
| 编译 | `python -m py_compile`（3 个实现文件 + 1 个测试文件） | 通过 |
| 待办 / 调度器单一内核 | `pytest -q tests/test_scheduler_todo.py` | **26 passed**（6.6 s） |
| 待办提醒族 | `pytest -q tests/test_todo_reminder.py` | **55 passed**（5.0 s） |
| 调度器族 | `pytest -q tests/test_scheduler_{engine,model,panel,runtime,service,timeline,tools}.py tests/test_scheduler_no_chat_confirm.py` | **217 passed**（13.2 s） |
| 架构 / 报告纪律 | `pytest -q tests/test_architecture.py tests/test_pr_report_discipline.py` | **306 passed**（7.4 s） |

### 10.9 本轮未验 / 已知未修

- **真可见窗口仍未验**（同 §五-5）：证据全部是 offscreen 下的真 `QApplication` + 真服务
  + 真 `QTimer` + fake win 的 `show_bubble` 计数，不是肉眼看气泡。
- 全量 pytest 未跑（按指令只跑聚焦族）。
- **同类但未修（登记为 P3）**：设置页改「提前量」（`todo_reminder_lead_minutes`）经
  `_sync_todo_service()` → `apply_config()` 落在**正在运行**的服务上时，同样不重排——
  下一档唤醒点会比新的提前档晚。它属于**偏好**变更而不是条目变更，本轮按要求不扩散；
  修法同构（在 `apply_config` 之后走一次 `on_todo_source_changed()`），需要先确认
  启动期 `apply_config`（此时还没有源、没有钩子）不会被顺带触发。
- **本节的 `on_todo_source_changed()` 在挂起期间会绕过"挂起 = 不派发"的不变量**（第四轮
  审查指出：锁屏时改条目不只会当场交付，还会把戳盖掉，恢复后连 catchup 都没有那一条）。
  已在 §十一 修掉。

## 十一、第四轮：挂起期间的条目变更只重排，不当场交付

> 第四轮审查（ds）指出的 P3：`on_todo_source_changed()`（§10.2 新增）只看 `_started` /
> `_todo_source`，**锁屏/挂起期间**改一条已经进窗的待办也会当场补一拍、把戳盖掉——
> 绕过了"挂起 = 不派发、恢复后按 catchup 补"的既有不变量。**基线** `cc3933dc`。

### 11.1 缺陷与现场复现

`on_presence_change(True)` 的语义是明确的（§2.3.4 第二行）：撤在途确认、停表、**不派发
任何新动作**；恢复时 `replan_now(catchup=True)` 按宽限窗补一次。第三轮新增的通知路径
把"补一拍"无条件放在了 `_started` 之后，于是挂起期间改条目会：

1. 当场交付（屏幕锁着，提醒发给了没在看的人——恢复后也看不到了）；
2. 把 `fired_due_slot` / 调度器 `__todo__` 的 occurrence 盖掉 ⇒ 恢复时 catchup 认为
   "这一档已经发过"，那一条就彻底没了。

探针（`%TEMP%\probe_p2d.py`：真装配族 + 真服务 + 真 `TodoStore` + 真 `QTimer`，只注入
墙钟；改动**前**原样输出，`stamp=` 是条目上的 `fired_due_slot`）：

```
=== A 挂起期间新增一条已经在窗内的待办（正点档过了 2 分钟）===
1 装配后            : sched_timer=False armed_ms=     0 suspended=False bubbles= 0 stamp=None
2 锁屏后            : sched_timer=False armed_ms=     0 suspended=True  bubbles= 0 stamp=None
3 set_items(...)    : True
4 挂起期间改条目      : sched_timer=False armed_ms=     0 suspended=True  bubbles= 1 stamp=2026-10-24T10:32#due
5 恢复后            : sched_timer=True  armed_ms= 60000 suspended=False bubbles= 1 stamp=2026-10-24T10:32#due
```

第 4 行就是缺陷本体：`suspended=True` 却 `bubbles=1`、戳已经盖上；到第 5 行恢复时
没有任何东西可补（"恢复后按 catchup 补"这条路径被提前消费掉了）。

### 11.2 修法（一行守卫，非挂起路径逐字节不变）

```python
        if not self._started or self._todo_source is None:
            return
        if not self._suspended:
            self._tick_todo_source(self._now())
        self.rearm()
```

- 挂起时**只走 `rearm()`**：`_suspended` 下 `rearm()` 保持停表（§2.3.3 的既有分支），
  也就是"保留唤醒决定"——不做任何交付、不写任何戳；
- 补发仍然只发生在既有两条路径：恢复的 `replan_now(catchup=True)`，或恢复后的下一次
  tick；宽限窗外的到点照旧按 `catchup` 语义处理（本批不碰）；
- 非挂起时执行的就是第三轮那两行，一个字没动。

修后同一探针：

```
2 锁屏后            : sched_timer=False armed_ms=     0 suspended=True  bubbles= 0 stamp=None
3 set_items(...)    : True
4 挂起期间改条目      : sched_timer=False armed_ms=     0 suspended=True  bubbles= 0 stamp=None
5 恢复后            : sched_timer=True  armed_ms= 60000 suspended=False bubbles= 1 stamp=2026-10-24T10:32#due
6 再复算两拍         : sched_timer=True  armed_ms= 60000 suspended=False bubbles= 1 stamp=2026-10-24T10:32#due
```

挂起期间零交付零盖戳；恢复后**恰好补发一次**，复算两拍不双发。未来档的形态（探针 B）：

```
1 锁屏后            : sched_timer=False armed_ms=     0 suspended=True  bubbles= 0 stamp=None
3 挂起期间改条目      : sched_timer=False armed_ms=     0 suspended=True  bubbles= 0 stamp=None
4 恢复后            : sched_timer=True  armed_ms=  1000 suspended=False bubbles= 0 stamp=None
5 到点(10:37)泵事件 : 有提醒=True
6 到点之后           : sched_timer=True  armed_ms= 60000 suspended=False bubbles= 1 stamp=2026-10-24T10:37#due
```

### 11.3 修改文件说明

`git diff --numstat`（相对 `cc3933dc`）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/scheduler/service.py` | +8 / −1 | `on_todo_source_changed()` 的补拍加 `if not self._suspended:` 守卫；docstring 补出"为什么挂起不补拍"与"补发仍在既有两条路径" |
| `tests/test_scheduler_todo.py` | +60 / −0 | P2-D 两条用例（§11.4） |
| `docs/PR-REPORT-SCHEDULER-TODO-WAKEUP-2026-10-24.md` | 本节 + §10.9 指针 | 第四轮记录 |
| `docs/INDEX.md` | 1 行 | 既有条目的后续轮次摘要补上第四轮 |

**只动了 `pet/scheduler/service.py`**：`pet/todo/reminder.py`、`pet/scheduler/todo_adapter.py`、
`pet/services/{todo,scheduler}.py`、`pet/todo/panel.py`、`app.py`、overlay / settings /
构建脚本、行数预算常量一行未碰。零新增配置键、线程、timer、网络/系统调用。

### 11.4 红→绿

先红（改动前，`pytest -q tests/test_scheduler_todo.py -k p2d`）：

```
>       assert host.win.bubbles == [], "挂起期间不许当场交付（挂起 = 不派发）"
E       AssertionError: 挂起期间不许当场交付（挂起 = 不派发）
E       assert ['⏰ 待办提醒：站会（10:30）'] == []
1 failed, 1 passed
```

两条用例：

1. `test_p2d_a_change_while_suspended_waits_for_resume`：挂起 → 新增一条**已经在宽限窗内**
   的待办 → 零气泡、`fired_due_slot is None`、表停着（挂起期间不排表）→ 恢复 → **恰好一条**、
   戳写回、表排到下一次；复算两拍仍是一条。这一条是缺陷的红点。
2. `test_p2d_a_future_todo_added_while_suspended_keeps_its_wakeup`：挂起 → 新增一条**未来**
   待办 → 零气泡、表停 → 恢复 → 不提前发、排到 ≈1000ms（正是那条待办的到点）→ 真事件循环里
   到点响一次、复算两拍不双发。这一条在改动前也是绿的（未来档本来就不在窗内），它的作用是
   把"恢复后仍然只发一次、且不提前发"钉死，防止修法改成"挂起时干脆不重排"或"恢复时补两拍"。

### 11.5 消融

| 回退的东西 | 结果 |
|---|---|
| 守卫改回无条件补拍（= 缺陷现场） | **1 failed**（第 1 条：挂起期间 `bubbles=1`） |
| 挂起时直接 `return`（不 `rearm()`） | 全绿——见 11.6 的诚实说明 |

### 11.6 诚实说明：挂起期间的 `rearm()` 在当前状态机里是 no-op

`on_presence_change(True)` 已经把表停了，挂起期间没有任何路径能把表重新排上，所以
"挂起时 `rearm()`"与"挂起时直接 return"在当前实现里**行为不可区分**，没有测试能区分
它们。保留 `rearm()` 的理由是它让这条通知**只有一条出口**（永远经过 `rearm()` 的既有
判据，包括 `_suspended` / `_degraded` / 候选集），将来若"挂起时保留已排的唤醒"落地，
这里不用再改一次。这一条按"不可观测"登记，不当成有测试背书的结论。

### 11.7 性能分析（实测）

**方法**：同 §10.7（`%TEMP%\bench_p2c.py`，`timeit.repeat(number=300, repeat=5)` 取最优）。

| 指标 | 0 条 | 5 条 | 100 条（条目上限） |
|---|---:|---:|---:|
| `on_todo_source_changed()`（本轮改动后） | **10.16 µs** | **92.02 µs** | **1308.73 µs** |
| 同一函数（第三轮，改动前） | 10.04 µs | 91.05 µs | 1354.37 µs |

1. **稳态开销**：**零**。新代码是一次属性读取（`self._suspended`），且只在用户保存条目
   这条非周期路径上执行；周期路径（`_on_tick` / `replan_now` / `rearm`）一行未动。
2. **新增路径成本与频率**：与第三轮同档（差异在取样噪声内，**没有可测出的增量**）；
   频率 = 一次用户保存一次。
3. **系统调用 / 磁盘 / 线程**：零新增。挂起期间实际**少**了一次 `tick`（不读条目、
   不写盘），所以这条路径的磁盘写从"可能 1 次盖戳写回"变成 0 次。
4. **内存**：零增长（没有新字段）。

### 11.8 测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/` | **All checks passed** |
| 编译 | `python -m py_compile pet/scheduler/service.py tests/test_scheduler_todo.py` | 通过 |
| 待办 / 单一内核 | `pytest -q tests/test_scheduler_todo.py` | **28 passed**（7.9 s） |
| 待办提醒族 | `pytest -q tests/test_todo_reminder.py` | **55 passed** |
| 两族合并 | `pytest -q tests/test_scheduler_todo.py tests/test_todo_reminder.py` | **83 passed**（10.2 s） |
| 调度器族 | `pytest -q tests/test_scheduler_{engine,model,panel,runtime,service,timeline,tools}.py tests/test_scheduler_no_chat_confirm.py` | **217 passed** |
| 架构 / 报告纪律 | `pytest -q tests/test_architecture.py tests/test_pr_report_discipline.py` | **306 passed** |
| 调度器族 + 架构/纪律合并 | 一条命令 | **523 passed**（17.3 s） |

### 11.9 本轮未验 / 相邻观察

- **真可见窗口 / 真锁屏仍未验**：证据是 offscreen 下的真 `QApplication` + 真服务 +
  真 `QTimer` + `on_presence_change()` 注入面（`session_watcher` 的同一入口），不是真的
  锁屏再点面板（锁屏时点不到面板——这也是本缺陷更现实的入口：设置页保存、外部写入、
  以及将来任何非面板的保存路径都会经过 `set_items`）。
- 全量 pytest 未跑（按指令）。
- **相邻观察（未修，登记）**：`attach_todo_source()` 成功后的那一拍同样不看 `_suspended`。
  接管发生在锁屏期间（例如锁屏时通过对话/工具改了开关）时，它也会当场交付并盖戳，绕过
  同一条不变量。它与本轮的缺陷**同族但不同入口**，且属于第三轮之前的既有行为；本轮
  按要求只改 `on_todo_source_changed()` 不扩散。修法同构（`_suspended` 时不补拍，
  交给恢复时的 catchup），但需要先确认"接管那一刻窗内那一档"在挂起场景下的期望语义
  （接管文档写的是"那一档本来就该响"）。
