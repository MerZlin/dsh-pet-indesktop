# Personal Agent v3 定时任务调度器（2026-10-23）

> **基线**：`c83ec6cc`（merge: agent v2 受控执行器进 main，4.5.0 总装）
> **分支**：`feat/agent-v3-scheduler`　**日期**：2026-10-23
> **范围**：22 个文件（新增 13 个 `pet/scheduler/*`、8 个测试文件；改 9 个既有文件）
> **关联**：`.scratch/personal-agent/SPEC-v3-scheduler.md`（DRAFT 0.1）、
> `SPEC-v2-controlled-exec.md`（v2 分级/审计/回合口径的来源）

## 一、核心特性

桌面宠物第一次能"到点做一件事"：一次性 / 延迟 / 周期三种计划，对话里由模型提交**结构化**
draft，用户在确认卡上点创建才落盘。到点时按 v2 的分级执行——**只读**（L0）可以无人在场
静默跑，**写工作区 / 执行配方**必须人当场在并按 v2 既有规则确认；无人时根本不建请求。

用户可见的变化：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 三种计划 | `at`（绝对时刻）/ `after`（延迟秒数）/ `every`（周期秒数或"每天 09:00"墙钟锚点），存 UTC 瞬时 + 本地锚点原件 |
| 2 | 四类动作 | `notify`（纯提醒，走既有 气泡/免打扰暂存/系统通知 链）、L0 工具（只读，可无人）、L1 工具（写，必须人在场）、v2 配方执行（每次到点弹确认） |
| 3 | 创建/取消必过确认卡 | 卡上有标题、计划 + **未来 3 次触发时刻**、动作与参数摘要、条件、分级、无人策略、40 秒倒计时；取消不可逆所以同样过卡，暂停/恢复不过卡 |
| 4 | 任务面板 | 列表（计划/下次/上次结果/状态）+ 暂停·恢复·取消·查看历史 + 总开关 + 暂停全部 + 打开数据目录 + 诚实边界一行 |
| 5 | 可查的结局 | 每次触发一条 `occurrence_end`（22 个封闭结局码）；失败/结果未知/自动暂停在面板带角标，且有一条气泡或暂存 |
| 6 | 单一调度内核 | 既有的"待办提醒 30s 表"并入同一内核（待办成为数据源），两套"错过补偿"语义从此只有一套 |

**红线 / 不变量**（实现里逐条有落点与用例）：

- **INV-1 只收紧不放松**：定时来源不改变任何动作的 tier 与确认次数；`origin=scheduler`
  的回合确认预算 = 1（v2 增补 V2），且**永不**继承上一次批准。
- **INV-2 一个 occurrence 恰一条终态**：重入只记 `scheduler_anomaly/already_terminal`。
- **INV-3 不算不落盘**：先写 `state`（A3/A4 走 fsync）+ 盖戳，落盘失败则**零执行**。
- **INV-4 静默只给 L0 只读**：A3/A4 在无人/无呈现面时**不派发**（不是"提交后被拒"）。
- **INV-5 调度器不思考**：不调模型、不联网、不看文件内容；`model/timeline/policy/engine`
  零 Qt，架构测试同时断言"不 import 任何 provider 模块"。

## 二、修改文件说明

### 实现（新增）

| 文件 | 行数 | 改动意图 |
|---|---|---|
| `pet/scheduler/__init__.py` | +48 | 只导出纯逻辑层；Qt 模块按需 import，保证零 Qt 环境可 `import pet.scheduler` |
| `pet/scheduler/model.py` | +594 | task/state 数据形状、schema 与上限校验（`build_task`）、全部代码常量（D16）、拒绝族清单 |
| `pet/scheduler/timeline.py` | +433 | 到期计算、`next_planned_after`（严格 > now）、occurrence key、未来 N 次、DST 缺位/重复规则、`DueScan` |
| `pet/scheduler/policy.py` | +233 | 动作 → A1..A4 行、`is_silent_eligible`、外发门槛、`catchup` 默认值、在场布尔、卡片/面板文案 |
| `pet/scheduler/engine.py` | +488 | `replan()` 纯函数、v2 终态→occurrence 结局归并表、条件求值、`apply_end` 计数与自动暂停 |
| `pet/scheduler/audit.py` | +167 | 事件 schema（信封固定键 + 专属字段允许列表 + 表外终态拒写 + 密钥类字段禁写） |
| `pet/scheduler/store.py` | +220 | 三文件读写、原子替换、分级 fsync（A3/A4 才 fsync）、审计 2×1 MiB 轮转 |
| `pet/scheduler/service.py` | +1274 | 单 QTimer、rearm、三条入口、派发编排、撤回、崩溃恢复、面板快照、创建协议、待办数据源接口 |
| `pet/scheduler/actions.py` | +245 | 三类动作适配器：notify 同步、tool/exec 走短命 worker 线程、结局回 GUI 线程 |
| `pet/scheduler/todo_adapter.py` | +221 | 待办 → 数据源、旧槽位→key 迁移、回退开关（env + 冲突/解析失败自动回退） |
| `pet/scheduler/tools.py` | +317 | `schedule_create/list/cancel/pause/resume` 五条工具面 + 拒绝族提示语 |
| `pet/scheduler/create_confirm.py` | +310 | 创建/取消确认卡（Qt）；复用 v2 的"真实点击"守卫 |
| `pet/scheduler/panel.py` | +249 | 任务面板：列表 + 操作 + 总开关 + 历史 + 诚实边界 |
| `pet/scheduler/runtime.py` | +195 | 进程级装配：在场四源取用、工具面最小注册表、确认面注入 |

### 实现（修改既有文件，逐处说明为什么）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/agent_exec/coordinator.py` | +16 / −0 | 新增**只读**观测 `in_flight_of_origin(origin)`：撤回要在"确认等待中"拿到自己的 `request_id`，而 `submit()` 要到终态才返回（v2 增补 V3 的落地前提）。不改任何状态机与信封 |
| `pet/app.py` | +159 / −0 | `_scheduler_wanted/_ensure/_sync`、`attach_todo_tick_source`（D1 接管与交还）、`_on_suspend_changed`（legacy 拓扑的挂起回调）、`open_scheduler_panel`、退出时 `stop()`。**合流后**：这 7 个判据/生命周期方法在 `pet/services/scheduler.py`（`SchedulerAssembly`，C 线口径），`app.py` 只留 `open_scheduler_panel` / `_scheduler_panel_finished` 与各处的接线点 |
| `pet/chat/agent_tools.py` | +37 / −0 | 挂载 `schedule_*`（关着也挂：否则模型只撞"未知工具"，用户拿不到"请先在面板开启"这条可行动提示） |
| `pet/config.py` | +8 / −0 | 唯一配置键 `scheduler_enabled`（默认 `False`）：默认值 dict + reload 白名单 + `set()` 归一化三处 |
| `pet/todo/reminder.py` | +18 / −0 | `start()` 先问调度器是否接管（接管则不起 30s 表）；新增 `start_own_tick()` 供回退/交还；**旧 tick 语义一行未动** |
| `pet/overlay_shell.py` | +14 / −0 | overlay 拓扑的挂起回调转发给同一进程的调度器（两种拓扑拿到同一个入口） |
| `pet/context_menus/registry.py` | +12 / −1 | 右键菜单「定时任务」入口（标题/图标/spec 三处登记） |
| `pet/menu_templates/modern-default-v1.json` | +1 / −0 | 默认布局里给该入口一个位置（tools 段，待办提醒之后） |
| `pet/sprite_menu_facade.py` | +5 / −0 | overlay 侧 facade 暴露 `on_open_scheduler_panel`（菜单可用性判定要求它可调用） |

### 测试

| 文件 | 行数 | 覆盖 |
|---|---|---|
| `tests/test_scheduler_timeline.py` | +240 | 时间算术穷举、occurrence key、DST 缺位/重复、严格 > now、展示文案 |
| `tests/test_scheduler_engine.py` | +403 | S1/S2/S4/S5/S7/S9/S17 的判定面（纯函数，注入 now/Présence） |
| `tests/test_scheduler_service.py` | +434 | S1/S3/S6/S7/S8/S9/S10/S14/S16（真 Qt 事件循环 + 真线程 + 真落盘） |
| `tests/test_scheduler_tools.py` | +348 | S11/S12/S15（拒绝族逐条、注入防护、取消即刻生效） |
| `tests/test_scheduler_todo.py` | +224 | S13（迁移、不重复投递、回退开关、冲突回退） |
| `tests/test_scheduler_model.py` | +235 | schema 正反例、上限、工具能力表漂移守卫、文案纪律、常量冻结 |
| `tests/test_scheduler_panel.py` | +150 | 面板行/操作、确认卡默认焦点与 Enter/Space、跨线程确认往返 |
| `tests/scheduler_harness.py` | +294 | 公共夹具（不收集）：可注入时钟、呈现/确认/协调器替身、**确定性收尾**（停表 + join + delete） |
| `tests/test_architecture.py` | +46 / −0 | 纯逻辑层零 Qt 断言 + "不 import provider" 断言 |
| `tests/test_config_schema.py` | +7 / −0 | 新键进快照 + 进 `MUST_DEFAULT_OFF`（默认关双重钉住） |
| `tests/test_menu_layout.py` | +7 / −0 | 默认布局的期望菜单项（新入口） |
| `tests/test_feature_modules_gating.py` | +5 / −0 | 新菜单动作按"核心能力"登记（理由见代码注释） |

### 未改动（避免评审误以为漏了）

- `pet/agent_exec/{audit,confirm,executor,request,schema,policy,recipes}.py` 一行未动：
  v3 只用到 v2 的公开面（`submit` / `request_cancel` / `request_turn_supersede`）。
- `pet/modern_settings_dialog.py` 零新增行（D15：开关在面板，不在设置页）。
- `pet/quiet_mode.py` / `pet/window_alerts.py` / `pet/vision.py` / `pet/session_watcher.py`
  一行未动：在场三源全部只读转发（D8）。

## 三、实现要点

### 模块分层（`pet/scheduler/`）

`model`（数据与校验）/ `timeline`（时间）/ `policy`（分级派生）/ `engine`（`replan` 纯函数）
四个模块**零 Qt**，因此"什么时候该做什么"的判定全部能在没有窗口、没有真实时钟的进程里
复算——这也是 S1/S2/S4/S5/S7/S9/S17 能做到确定性的原因。`store`/`audit`/`todo_adapter`
是 I/O 与迁移（同样零 Qt）；`service`/`panel`/`create_confirm` 才碰 Qt。

### 调度形状

- **单 QTimer、单次触发、动态重排**：`rearm()` 取所有启用任务的下一个计划时刻，`delay_ms`
  钳进 `[100, 60000]`。**没有任务时不 `start()`**（零唤醒）。到期点必须先在 `replan_now()`
  里处置并推进，`next_planned_after` 严格大于 now——这是防自旋的唯一保证。
- **三条入口汇成一束**：启动 / 挂起恢复 / 任务集变化 → `replan_now()` → `rearm()`。挂起时
  不派发、撤回在途确认、停表。
- **先落盘再执行**：`fired[]`（key）+ `dispatched[]`（在途）+ 审计 `occurrence_dispatched`
  写成功之后才派发；A3/A4 的这次写盘 `fsync`，A1/A2 只原子替换（刻意的弱持久化：
  提醒重复一次无害，而每条提醒都 fsync 会把写盘推高一个量级）。
- **`catchup` 只作用于"补偿"**：正常 tick 给 `catchup_slack_s = MAX_REARM_MS/1000`，启动/
  恢复的补偿 replan 给 0。落在 slack 内的到期点按准时派发（Qt 定时器永远不会零误差回调），
  超出 slack 的才按 `catchup` 决定补不补——否则 A3/A4 类动作永远等不到"准时"那一次。
- **撤回用 v2 的既有入口**：`request_cancel(request_id, "cancelled")` → v2 终态
  `denied/cancelled_before_start` → occurrence 归并成 `denied/withdrawn_absent`。确认等待中
  每一拍（≤60s）重算一次在场，所以"人走了"最迟一分钟被发现并撤回，而不是等 60s 过期。
- **崩溃恢复不重跑**：`dispatched[]` 里没有对应 `last_end` 的条目一律补
  `outcome_unknown/crash_after_dispatch`；有 `last_end` 的只清条目。恢复不读审计。

### 与 v2 的接线（不改信封）

定时回合 `turn_uid = "sched-<occurrence_key>"`、`session_id="scheduler"`、
`origin="scheduler"`、`character=task.character`。每个 occurrence 一个新回合：不借用户回合
（用户随手一句话不会撕掉待确认的定时任务），也不用上一个定时回合（预算/指纹账本不结转）。
关联键是 `request_id`：v2 审计说"执行事实"，调度器审计说"触发事实"，面板做 join。

`submit()` **是阻塞的**（确认等待 + 执行等待），所以 `ExecAction` 在一条短命 worker 线程里
调用它、结局经 queued signal 回 GUI 线程写 state/审计。调度器本身不 join、不等待、不新增
常驻线程（`threading.active_count()` 实测增量 0）。

## 四、性能分析

**方法（可复现）**：
`QT_QPA_PLATFORM=offscreen python D:/dsh-pet-src/.scratch/scheduler_budget_probe.py`
（§2.12 九项）与 `..._probe2.py`（空闲 CPU / 唤醒频率，含无调度器的负对照）。
环境：Windows / Python 3.13 / PySide6（本机工作树 `D:/dsh-pet-wt-v3`），50 任务样本，
replan 采样 1000 次，唤醒采样 60s 与 130s 两个窗口。

| 指标 | 实测 | 归属 |
|---|---|---|
| 线程数增量（装配） | **0** | 新增 |
| QTimer 数量 / 无任务时 active | **1** / `false` | 新增 |
| 无任务 60s 唤醒次数 | **0** | 新增（硬断言） |
| 有任务 130s 唤醒次数 | **2**（≤1 次/分钟；重排上限 `MAX_REARM_MS=60000`，实测 `armed_delay_ms=60000`） | 新增 |
| 空闲 CPU（130s，含 `QTest.qWait` 泵事件） | **0.4531 s**；无调度器负对照 60s = **0.1875 s**（线性折算 130s≈0.406 s）⇒ 调度器增量 ≈ **+0.047 s / 130 s = +0.036% 单核** | 新增 |
| 空转 10 次 replan 的 state 写盘次数 | **0** | 新增（硬断言） |
| replan（50 任务）P50 / P95 / max | **0.310 / 0.359 / 0.509 ms** | 新增（目标 P95 < 5 ms） |
| `scheduler-tasks.json`（50 任务） | **33,125 B**（上限 64 KiB） | 新增 |
| `scheduler-state.json`（50 任务） | **11,709 B**（上限 256 KiB） | 新增 |
| 审计轮转（4000 条 ≈380B 事件） | 单文件 **383,091 B**，轮转件 1,048,238 B（上限 1,048,576 B） | 新增 |
| 内存增量（50 任务装配 + 首拍） | tracemalloc **144,340 B**（上限 2 MiB） | 新增 |
| 模型调用 / 网络请求 | **0**（架构断言：调度器模块不 import provider） | 新增 |

**结论**（逐条）：

1. **稳态开销**：无任务时零唤醒、零写盘；有任务时按 60s 上限重排（实测 130s 两拍），
   每拍是一次 O(≤50) 纯内存复算（P95 0.36 ms）——稳态可忽略但**有确定的数字**。
2. **新增路径的绝对成本**：一次 occurrence 处置 = 1 次 state 原子替换（A1/A2）或 2 次带
   fsync 的替换（A3/A4）+ 1~2 行审计追加 + 一次动作派发。触发频率由用户创建的计划决定，
   最坏 20 个 5 分钟周期任务 = 5760 次/天（spec §2.9.2 已写明该上界）。
3. **新增的系统调用/网络/线程**：无网络、无常驻线程；io 只有上面那些文件，`datetime.now()`
   每拍一次。A3/A4 的 fsync 是新增的系统调用，仅在真正派发副作用动作时发生。
4. **内存与缓存**：50 任务装配 + 首拍 144 KB；无跨拍增长的缓存（审计尾读只读不缓存，
   面板每次 `snapshot()` 重新生成行）。
5. **负对照说明**：`QTest.qWait` 自己就要泵事件，所以"空闲 CPU"的绝对值里绝大部分是
   测试框架的开销（无调度器 0.31% 单核/60s）；有意义的数字是与它相减后的增量
   （+0.036% 单核，含 2 次 replan 与 2 次重排）。

## 五、实机运行记录

本机（Windows，工作树 `D:/dsh-pet-wt-v3`，Python 3.13，`QT_QPA_PLATFORM=offscreen`）真实跑过：

- **聚焦验收套（spec §4.2 的落点）**：
  `python -m pytest tests/test_scheduler*.py tests/test_todo_reminder.py tests/test_agent_exec_*.py tests/test_config_schema.py tests/test_architecture.py -q` →
  `839 passed, 1 skipped in 74.38s`（1 skip 是 suite 里既有的条件跳过）。
- **菜单/门控族（本次改动波及面）**：
  `pytest tests/test_menu_layout.py tests/test_feature_modules_gating.py tests/test_sprite_menu_parity.py -q`
  → 全绿（`176 + 90 + parity` 项）；默认布局里出现「定时任务」入口，overlay facade 与
  legacy 菜单逐项一致。
- **资源预算**：见 §四，全部为真机探针输出（脚本留在
  `D:/dsh-pet-src/.scratch/scheduler_budget_probe.py`、`..._probe2.py`）。
- **确认卡与面板的真实构建**：`tests/test_scheduler_panel.py` 在 offscreen 平台真实构造
  `SchedulerPanel` 与 `ScheduleConfirmDialog`，断言默认焦点在"取消"、`Enter`/`Space` 不产生
  允许、跨线程 `confirm()` 往返（worker 线程等待 → GUI 线程点"取消" → 返回 `deny`）。

**无法自动验证、需要人眼的能力**（如实用探针替代结论，不用沉默代替）：

1. **真机上"到点真的弹出确认卡"的观感**（位置/抢焦点/多宠归属）：本机跑的是 offscreen，
   没有真实桌面会话；可验证的部分（卡的内容、焦点顺序、超时、按钮守卫）已由用例覆盖，
   无法验证的是"在 1920×1080 双屏上不遮挡、不抢焦点"这类实机表现。
2. **真实挂起/恢复**：`session_watcher` 的 `on_suspend_change` 是注入面，用例用桩注入
   （spec §4.1 要求"不依赖真实挂起"）；真睡眠一次的行为未在本批次实测。
3. **宠物任务入口的角标**：`badge_count()` 已实现并由用例断言数值，但**尚未挂到某个真实的
   HUD 部件**（见 §七）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests` | 干净 |
| 聚焦验收 | `pytest tests/test_scheduler*.py tests/test_todo_reminder.py tests/test_agent_exec_*.py tests/test_config_schema.py tests/test_architecture.py -q` | **839 passed, 1 skipped**（74.4 s） |
| 与 todo 的合并回归 | `pytest tests/test_todo_reminder.py -q` | 55 passed，**断言零改动** |
| 菜单/门控族 | `pytest tests/test_menu_layout.py tests/test_feature_modules_gating.py tests/test_sprite_menu_parity.py -q` | 全绿 |
| 架构红线 | `tests/test_architecture.py` | 20 passed（含两条新的 scheduler 断言） |
| 资源预算硬断言 | `tests/test_scheduler_service.py -k s14 or s3` | 通过（线程 0 / timer 1 / 空转零唤醒 / 空转零写盘） |
| 全量套件 | `python -m pytest -q` | **未跑**——见 §七的登记（本批次按要求只跑聚焦套 + 受影响族） |

## 七、已知限制与后续

1. **角标只到 API，未挂 HUD**：`SchedulerService.badge_count()` 与面板行徽标已实现并有用例
   （D17 的"面板可见"这一面成立），但"宠物身上的任务入口显示数字角标"这一层没有接：
   入口是右键菜单项，菜单项本身不带动态角标，而给 sprite 加 HUD 部件属于呈现层的独立改动。
   已登记为后续项；当前失败仍有三处可见（气泡一次 + 面板行"上次：失败（工具报错）" +
   行徽标 `!` + 审计）。
2. **面板"现在执行"按钮未实现**（spec §6.3-6 给了方向：只在 paused/finished/skipped 行提供，
   点击走**用户当前回合**的普通请求）。本批次没做：它需要"用户回合"上下文（当前交互窗口的
   turn_uid），而面板是进程级无回合的入口；草率实现恰好会变成"补发定时回合"这个 spec 明确
   禁止的后门。跳过清单里的条目仍可查（面板历史行），不做按钮。
3. **定时任务的工具面只挂 `fs_*` / `web_*` / `fs_write` 三族**（**2026-10-24 已部分修复**：
   `memory_remember` 现在按任务 character 装配，见
   [`PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md`](PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md)）。
   屏幕工具仍不在这一面里（需要 GUI 抓屏通道注入）。声明了这些动作的任务到点会记
   `failed/tool_error`（面板可见），不会静默。
4. **`state` 文件缺失的判定**：**建第一条任务时就落一份空态 state 文件**（`create_task`），
   因此"tasks 存在而 state 缺失"只可能是真被删——按"损坏"处理（全部 paused + 面板提示），
   因为"被删"与"损坏"在可观测层面不可区分，两者的正确方向都是停（§2.2.4）。全新安装
   （两个文件都不存在）按空态启动，不会被误判成损坏。
5. **`task_paused` 的 reason 用封闭集合**：定义级失败（v2 硬拒绝 → `failed/exec_failed`
   并自动暂停）在审计里记 `reason=fail_streak`——spec §2.8.2 的 reason 允许列表里没有
   "definition_invalid"，加一个会破坏封闭集合；`fail_streak` 语义上是"它坏了"的同一族。
6. **POSIX**：没有 `WM_POWERBROADCAST`，`on_suspend_change` 不会被调用，因此
   `presence.suspended` 恒 `False`（显式降级：不崩、也不假装有）——挂起恢复补偿在 POSIX
   不保证（spec §4.3-5 已写明）。
7. **全量套件未在本批次跑**：按 AGENTS「Run the full suite …or the final accumulated branch
   before merge」这一条，合并前仍需一次 `python -m pytest -q`（本批次只跑了聚焦套 + 受
   本次改动波及的菜单/门控/todo 族，见 §六）。

## 八、风险与回滚

- **影响面**：新增 `pet/scheduler/`（默认关闭，`scheduler_enabled=False` 时不构造服务、
  不建 timer）；改既有 9 个文件都是**追加式**（新增方法/新增分支），既有的 todo 30s 表在
  调度器未接管时逐位不变，`tests/test_todo_reminder.py` 断言零改动可证。
- **配置迁移**：只新增 1 个键 `scheduler_enabled`（默认 `False`）；旧配置没有该键 →
  归一化后为 `False`，不报错、不写回。
- **落盘数据**：`scheduler-tasks/-state/-audit[-<instance_id>].json*` 三个新文件。回滚
  （`git revert`）后这些文件会被忽略（没有代码读它们），不会影响启动；用户确认要清时
  删掉即可（面板"打开数据文件位置"指的就是这个目录）。
- **单点风险**：待办提醒的 tick 从"自己的 30s 表"变成"调度器的 tick 驱动"。接管失败、
  items 解析失败、迁移冲突三种情况都自动回退到旧 30s 表（并有 `log.warning`）；调度器被
  关掉时把表交还（`start_own_tick()`），避免"没人 tick"这种比"两套都跑"更糟的失效模式。
