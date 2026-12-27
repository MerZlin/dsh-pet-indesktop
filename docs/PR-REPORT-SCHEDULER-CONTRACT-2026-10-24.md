# 调度器/Prompt/面板五处契约缺陷（2026-10-24）

> **基线**：`ca64cc39`（main，4.5.0 C 线骨架行数预算之后）
> **分支**：`fix/45-scheduler-contract`　**日期**：2026-10-24
> **范围**：12 个文件（实现 7、测试 5），另加本文档
> **关联**：[Personal Agent v3 定时任务调度器](PR-REPORT-AGENT-V3-SCHEDULER-2026-10-23.md)、
> [聊天工具入参契约的共同入口](PR-REPORT-CHAT-ARGS-CONTRACT-R4-2026-10-24.md)、
> [定时任务联网工具与播报守卫](PR-REPORT-SCHEDULER-WEB-GUARD-2026-10-24.md)

## 一、核心特性

五项都是「组件各自正确、接缝处没接上」的缺陷：能力都在代码里，但**用户看不到、或者看到的是假的**。
本批只补接缝，不扩能力、不改 data/schema 版本、不新增配置键、不新增工具权限。

| # | 缺陷 | 用户看到的样子 | 修法 |
|---|---|---|---|
| 1 | planner 提示词没有 `schedule_*` 组 | 用户说「每天十点提醒我」，模型当闲聊答掉——五条定时工具从 v3 起就挂着，提示词从没提过它们 | 按现有分组风格补一组触发指引，只在注册表**真挂着** schedule 工具时出现 |
| 2 | `schedule_*` 被拒/超时零审计 | 用户问「你不是答应提醒我吗」，磁盘上只有沉默：无法区分「模型没建」与「用户拒了卡」 | 复用 v3 自己的 `scheduler_anomaly` 通道，记原因码 + 操作名 + 决定类别；正文一个字都不记 |
| 3 | 面板总开关保存失败静默 | 面板显示「已开启」、当次也真的跑，重启后任务一条都不跑 | 先落盘再动内核；落不下去就回退界面 + 内存值，并弹一次明确的「保存失败」 |
| 4 | 面板关总开关后待办 tick 不交还 | 面板里关掉定时任务之后，待办提醒**静默停摆**（调度器不 tick 了，待办自己的 30s 表也没人起回来） | 面板路径与配置路径统一走同一个交还口；重新打开时再接管，避免两套表 |
| 5 | `exec_shell` 把非 dict 的 `params` 折成 `{}` | 模型按位置给了数组参数，实际按缺省值跑，卡上还显示一次正常执行 | `ToolError`（`tool_args_type`）+ 明确文案，与 `fs_write` 的严格口径一致 |

**红线 / 不变量**（本批不允许被破坏）：

- 拒绝族仍然**零持久意图写入**：`scheduler-tasks*.json` 与 state 文件一个字节都不变（§2.7.4）；
- 拒绝**不扣**确认预算、**不弹**卡、**不承诺重试**（提示语逐字未改，`hint_for` 只被复用）；
- 审计里没有正文：标题、记忆正文、路径、配方参数一个都不进（见 §三-2 的三道闸）；
- 待办 tick 任何时候**只有一个驱动者**（§2.10 单一内核）：关的时候交还、开的时候接管；
- `params` 缺省/`null` 仍等于「没有参数」（`py_version` 这类无参配方不受影响）。

## 二、修改文件说明

`git diff --numstat`（基线 `ca64cc39`）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_tools.py` | +11 / −0 | 新增 `_SCHEDULE_TOOL_NAMES`（五个名字，**不** import 调度器：提示词模块不该为了五个名字依赖装配层）；`planner_prompt` 在 `exec_shell` 之后、动作红线之前插一组 schedule 指引（触发条件 + 五条工具 + 「时间给结构化值」+ 「没创建成功不许说已安排」） |
| `pet/scheduler/service.py` | +118 / −13 | ① `note_reject()`：失败审计的唯一入口（`scheduler_anomaly` + `code` + `detail`），三个 token 过白名单形状；② `create_task` 的**每个**失败分支改走 `_reject()`，并把 `denied_by_user` 细分成 `card_denied` / `card_timeout`；③ `cancel_task`/`pause_task`/`resume_task` 的落盘失败补审计；④ 新增 `detach_todo_source()`（与 `attach_todo_source` 对称，`fall_back` + 置 None）；⑤ `on_enabled_changed()` 两个方向都通知装配层（`on_toggle` 钩子，异常只记日志） |
| `pet/scheduler/tools.py` | +50 / −26 | 新增 `_failed(op, code, task_id, decision)` 收口：给模型可行动提示 **并** 留一条最小失败审计；`_forbidden(op)` 带上操作名；五条 handler 的失败分支统一走它（create 的失败由服务侧记，不重复写） |
| `pet/scheduler/panel.py` | +50 / −6 | `_on_enabled_toggled` 改成「先落盘、再动内核」：`_persist()`（`save()` 返回 `False` 与抛异常同结论）→ 失败则 `_revert_toggle()`（界面 + 内存值一起退回）+ `_warn_save_failed()`（`QMessageBox.warning`，带配置文件路径） |
| `pet/services/scheduler.py` | +39 / −3 | ① 新增 `release_todo_tick()`（关闭路径的唯一交还口）与 `on_scheduler_toggled(enabled)`（开关双向回调）；② `_release_todo_source()` 现在**同时**摘源与起表，且**保留** `_pending_todo_source`（"这是谁的 tick"的记忆）；③ `_attach_pending_todo_source()` 接管成功后停掉待办自己的表 |
| `pet/scheduler/runtime.py` | +4 / −0 | `build_service()` 注入 `on_toggle=getattr(app, "on_scheduler_toggled", None)`——面板只调 `on_enabled_changed()`，这条接线必须在装配层 |
| `pet/chat/agent_exec_tool.py` | +19 / −5 | 非 dict 的 `params` → `ToolError(code="tool_args_type")`，不提交、不贴卡、不执行；模块 docstring 同步写清「唯一允许抛的异常是 `ToolError`」 |
| `tests/test_scheduler_tools.py` | +142 / −0 | 6 条：硬拒绝一行最小审计且无正文 / 拒绝与超时能区分 / no_surface 与 store_blocked / 取消暂停恢复的拒绝带 task_id 摘要 / origin 拒绝 / 成功路径不产生拒绝行 / token 白名单（正文形态一个都落不下来） |
| `tests/test_scheduler_panel.py` | +90 / −0 | 3 条：`save()` 返回 `False` 回退界面且不启动内核 / `save()` 抛异常同结论 / 保存成功时三者一致且不问用户 |
| `tests/test_scheduler_todo.py` | +89 / −0 | 3 条：面板关开关交还待办 tick（并断言调度器已摘源）/ 重新打开时再次接管（单一内核）/ 配置路径的关闭分支结论一致 |
| `tests/test_agent_tools.py` | +42 / −0 | 2 条：挂上 schedule 组时指引出现、没挂时一个字不提 / 只挂网络工具时不出现空组 |
| `tests/test_agent_exec_tool.py` | +48 / −0 | 2 条：数组 `params` 被拒（不提交、不弹卡、零执行事件）/ 缺省与 `null` 仍是「没有参数」 |
| `docs/PR-REPORT-SCHEDULER-CONTRACT-2026-10-24.md` | 新增 | 本文档 |

**未改动（看起来相关但故意没动）**：`pet/app.py`（装配顺序没变，`assemble_scheduler` / `_sync_scheduler_service` 的调用点原样）、
`pet/scheduler/audit.py`（**没有**新增事件类型，复用 `scheduler_anomaly` 的 `code`/`detail` 两个既有字段，信封 `v=1` 与字段允许列表一字未改）、
`pet/scheduler/store.py`（审计追加路径原样，仍只 flush 不 fsync）、`pet/scheduler/model.py`（原因码封闭集合原样）、
`pet/todo/reminder.py`（`start_own_tick` / `stop` 原样复用）、`roleplay_state.py`、`compaction.py`、`prompt.py`、`widgets.py`、`create_confirm.py`、`exec_confirm.py` 与构建脚本。

## 三、实现要点

### 1. planner 提示词：按挂载生成，不按习惯宣传

分组判定沿用既有形态 `if names & _SCHEDULE_TOOL_NAMES:`——没有 schedule 工具时**一个字符都不加**
（这是 2026-10-21 实机探针定下的纪律：宣传未挂载的工具会让模型白撞一轮）。名字集合刻意在本模块
写死而不是 `from ..scheduler.tools import TOOL_NAMES`：提示词模块的导入失败会拖垮整条对话路径，
而调度器模块缺失（或装配异常）时 `_scheduler_tools()` 已经会返回 `[]`。

### 2. 失败审计：三道闸，两张表分开算

- **落点复用**：`scheduler_anomaly`（`EVENT_FIELDS` 里只有 `detail` 一个专属字段）+ 信封的 `code`。
  没有新事件、没有新文件、没有 schema 版本变更——三种失败面（拒绝 / 超时 / 落盘失败）都能承载，
  所以本次**不需要**停下来重做审计通道。
- **闸一（形状）**：`_reject_token`（`\A[a-z][a-z0-9_]{0,31}\Z`）与 `_reject_task_id`
  （`uuid4().hex` 形状）。`note_reject` 是唯一能把拒绝写进审计的口，非形状的一律降级成
  `rejected` / `unknown_reject` / 空——模型给的标题与记忆正文因此没有通道。
- **闸二（schema）**：`audit.build_event` 原有的字段名禁令（`*_KEY`/`token`/`draft`/`stdout`…）
  与 400 字符上限，越界直接抛 `AuditSchemaError` → 记日志、不写盘（不静默降级）。
- **闸三（决定权归属）**：只在**知道决定**的那一层写。`create_task` 知道卡是 deny 还是 expired，
  所以 create 的失败由服务写一次；取消卡的 `no_surface`/超时发生在工具层，所以那两条由
  `tools._failed` 写；`store_blocked` 由 `cancel_task`/`pause_task`/`resume_task` 自己写。
  每个失败**恰好一行**，不会双写（`test_card_denial_and_timeout_are_audited_once_with_their_kind`）。
- **两张表分开算**：§2.7.4 的「零落盘」指**持久意图**（任务定义 + 运行态），审计是事实记录。
  `test_a_hard_reject_leaves_one_minimal_audit_row_and_no_body` 同时钉住这两件事：审计有一行、
  `scheduler-tasks*.json` 不存在、`tasks() == []`。

### 3. 面板总开关：顺序就是语义

`_persist()` 返回「盘上真的变了没有」，只有真变了才 `on_enabled_changed()`。失败时
`_revert_toggle()` 把**界面与内存值**一起退回——只退界面的话，下一次任意保存都会把
`config.data` 里那个没落盘成功的新值悄悄带上，等于延迟实现同一个 bug。

### 4. 待办 tick：交还和接管必须成对

`_release_todo_source()` 现在做两件事：`service.detach_todo_source()`（`TodoSource.fall_back("scheduler_disabled")`
+ `_todo_source = None`）+ `todo_service.start_own_tick()`。**只做后一件**会留下一条更隐蔽的双表路径：
用户重新打开开关时调度器 timer 恢复、`_todo_source` 还在、待办自己的表也被叫起来。所以：

| 动作 | 调度器 tick | 待办自己的 30s 表 |
|---|---|---|
| 接管成功 | 驱动 | 停（新增：`_attach_pending_todo_source()` 成功后 `todo.stop()`） |
| 关闭（面板/配置两条路径） | 摘源 + 停表 | 起 |
| 重新打开 | 重新接管 | 停 |

`_pending_todo_source` 从「挂着」的标记改成「这是谁的 tick」的记忆（不再在释放时清空），
`_sync_scheduler_service` 关闭分支与面板路径都走 `release_todo_tick()` 同一个口。

### 5. `exec_shell` 的参数形状

`params is not None and not isinstance(params, dict)` → `ToolError`。为什么不是笼统的
`tool_exception`：注册表把 `ToolError` 翻成「失败结果 + 原因码」，模型下一轮能自我纠正，而这
一次**协调器根本没被调用**（零请求、零确认卡、零执行事件）。通用层 `args_contract_problem`
故意只硬拦 `None`（见 `PR-REPORT-CHAT-ARGS-CONTRACT-R4-2026-10-24.md`），所以这条形状必须由
工具自己判——它比通用层更清楚「数组在这里意味着什么」。

## 四、性能分析

**方法（可复现）**：本机 Windows 10 / Python 3.13.7 / PySide6 offscreen，
`python .scratch/bench_contract2.py`、`.scratch/bench_contract3.py`（一次性测量脚本，未入库；
测量函数是中位数 + p95，n 见表）；受影响的都是低频路径（一次用户决定、一次开关点击），
没有一个在 tick 热路径上。

| 指标 | 实测（中位 / p95） | 归属 |
|---|---|---|
| `_reject_token` 形状校验 | **0.4 µs / 0.4 µs**（n=2000） | 新增，每次拒绝 2~3 次调用 |
| `note_reject()` 全链路（真 JSONL 追加，只 flush） | **727.6 µs / 914.2 µs**（n=500） | 新增**路径**，既有成本的同一条追加（对照组见下行） |
| 对照：既有 `_audit(EVENT_ANOMALY)` | 731.9 µs / 959.0 µs（n=500） | 既有热路径基线 |
| 一条失败审计的落盘体积 | **267 B/行** | 新增 |
| `planner_prompt()`（无 schedule 组） | 1.8 µs / 2.7 µs（n=1000） | 既有 |
| `planner_prompt()`（有 schedule 组） | **2.4 µs / 2.5 µs**（n=1000，+229 字符） | 新增 |
| `release_todo_tick()`（摘源 + 起表，表已活跃时 start 是空转） | **1.1 µs / 1.5 µs**（n=200） | 新增，一次开关点击一次 |
| `on_scheduler_toggled(True)`（重建 `TodoSource` + precheck 读 items + migrate） | **75.5 µs / 112.8 µs**（n=200） | 新增，一次开关点击一次 |
| `exec_shell` 拒绝非 dict params（含异常抛出/捕获） | **1.2 µs**（n=2000） | 新增，只在违规调用上付 |
| `exec_shell` 正常提交路径（stub 协调器） | 2.3 µs（n=2000） | 既有（对照） |

**结论**：

1. **稳态开销**：调度器 tick、待办 tick、工具执行的成功路径**零变化**——拒绝审计只在拒绝上付，
   提示词只在一次 planner 请求里多 229 字符（≈0.6 µs 本地构造）。
2. **新增路径的绝对成本与触发频率**：一次拒绝 = 1 行 JSONL（267 B，727 µs，其中 99.95% 是
   Windows 上的 `open/write/flush`，与既有 `task_created`/`task_paused` 同一代码路径、同一量级）；
   触发频率 = 用户/模型每次失败的 `schedule_*` 调用，**不随任务数或 tick 频率增长**。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：没有新类型——只是既有的审计追加多几条记录；
   一次开关点击多一次 `QTimer.stop()`（1.1 µs）与一次 75.5 µs 的重新接管（含一次 items 文件读取，
   与启动时那一次同一个函数）。**没有**新线程、新 QTimer、新网络。
4. **内存与缓存**：零新增缓存；`note_reject` 不持有任何引用；`_REJECT_TOKEN` 两个正则模块级编译一次。

## 五、实机运行记录

本机真实环境（Windows 10 + Python 3.13.7，真 `QApplication`（offscreen）+ 真 `SchedulerService` +
真 `scheduler-audit.jsonl` 落盘）。**没有**起可见窗口、没有接真模型/真端点。

**① 提示词真的多了那一组（真 `scheduler_tools()` 造的真 `ToolSpec`）**

```
$ python -c "…planner_prompt(ToolRegistry(scheduler_tools(service_provider=lambda: None)))…"
- 用户**明确**要求「到点提醒我」「明天/每天/每周某时做某事」这类定时安排，或要你看/取消/暂停/恢复已经排好的定时任务
  → schedule_create（时间给结构化值：ISO8601 时刻、延迟秒数或周期，不认「明天下午」这种自然语言）
  / schedule_list / schedule_cancel / schedule_pause / schedule_resume；创建与取消都要用户点确认卡才生效，
  没创建成功就不要说「已经安排好了」；
```

**② 一次被拒的创建：磁盘上到底有什么（真文件、真 harness 服务）**

```
$ python -c "…handler({'title': '', 'action': {'class':'notify','text':'私密正文不该进审计'}, …})…"
code = schema_invalid
tasks file exists = False
audit: {"v": 1, "event": "scheduler_anomaly", "ts_wall": "2026-10-23T12:00:00Z", "ts_mono": 67584.174,
        "task_id": null, "occurrence_key": null, "occurrence_utc_iso": null, "character": null,
        "status": null, "code": "schema_invalid", "detail": "schedule_create"}
```

标题与提醒正文都不在（`私密正文不该进审计` 一次都没落盘），任务定义文件根本没被创建。

**③ 边界与失败路径**：`save()` 返回 `False` 与抛 `OSError("disk full")` 两条失败路径都由用例
驱动真 `SchedulerPanel`（真 `QCheckBox.setChecked` → 真 `toggled` 信号），断言勾选框回到 `False`、
内存值回到 `False`、`service.started is False`；提示框用替身接住（见 §七 未验）。

**④ 无法自动验证的能力**：真模型会不会因为这段提示词而更多使用 `schedule_*`，只能由真端点回答
——本批**没有**发过任何模型请求（探针替代物：提示词文本本身 + 工具 schema 已挂载）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `ruff check`（12 个改动文件） | **All checks passed**（ruff 0.16.6） |
| 语法 | `python -m py_compile`（12 文件） | 通过 |
| 调度器族 | `pytest -q tests/test_scheduler_{engine,model,panel,runtime,service,timeline,todo,tools}.py` | **223 passed**（12.5 s） |
| 工具提示词族 | `pytest -q tests/test_agent_tools.py tests/test_agent_tools_loop.py` | **66 passed / 1 skipped** |
| 执行器族（17 文件） | `pytest -q tests/test_agent_exec_*.py` | **562 passed / 1 skipped** |
| 架构红线 | `pytest -q tests/test_architecture.py` | **21 passed** |
| 报告纪律 | `pytest -q tests/test_pr_report_discipline.py` | **279 passed** |
| 上述族合并跑 | 12 文件（调度器 8 + 工具 2 + 架构 + 报告纪律） | **590 passed / 1 skipped**（23.5 s） |
| 全量 | `python -m pytest -q` | **未跑**（按指令只跑上述定向族） |

**先红后绿（逐条，红都是修前跑出来的）**：

| # | 红（修前） | 绿（修后） | 消融（把机制关掉后重跑） |
|---|---|---|---|
| 1 | `test_planner_prompt_advertises_the_schedule_group_only_when_mounted` → `AssertionError`（提示词里没有 `schedule_create`） | 4 passed | `_SCHEDULE_TOOL_NAMES = frozenset()` → 该用例再次红，空组用例仍绿 |
| 2 | 5 条新用例全红（`_anomalies(harness) == []`） | 50 passed | `SchedulerService.note_reject = lambda *a, **k: False` → 5 红，成功路径那条仍绿 |
| 3 | 旧实现下 2 条红（勾选框停在 True）／新实现的 2 条失败路径红 | 8 passed | 把 `_on_enabled_toggled` 换回旧实现 → 2 红（失败路径），成功路径仍绿 |
| 4 | 3 条全红（`reminder._timer.isActive() is False`） | 11 passed | `_notify_toggle = lambda self, e: None` → 面板两条红，配置路径那条仍绿 |
| 5 | `test_array_params_are_refused_instead_of_silently_dropped` → `DID NOT RAISE ToolError` | 13 passed | `git stash push -- pet/chat/agent_exec_tool.py` 后重跑 → 同一用例再次红 |

## 七、已知限制与后续

- **调度器不存在时没有失败审计**：`service is None`（模块缺失、未开启且未构造）这条路径只给提示、
  不落审计——没有 store 就没有落点。这是诚实边界，不是漏记；`schedule_list` 的同类拒绝同理。
- **`no_surface` 只记一行、不区分原因**：卡建不出来（无 GUI/免打扰）与确认面缺失在审计里都是
  `no_surface`；要分开得给 `Presence` 加原因码，超出本批范围。
- **面板提示框没有在可见窗口里人工点过**：用例用替身接住 `QMessageBox.warning`（离屏 `exec` 会阻塞，
  与既有面板用例同款处理）；真机可见窗口、真实 DPI 未验。
- **真模型行为未验**：提示词改动只证明「文本与挂载条件正确」，不证明模型真的会更常用定时任务。
- **`_pending_todo_source` 语义变了**（释放时保留）：若有第三方代码把它当「是否挂着」的标记读，
  会读错——本仓 grep 只有 `pet/services/scheduler.py` 三处，已全部改成本方法内使用。
- **失败审计会随拒绝次数增长**：与既有审计同一个文件、同一个轮转策略（`AUDIT_MAX_BYTES`），
  不新增第二个文件。
- **旁观到的既有 flake（与本批无关，未修）**：`tests/test_chat_roleplay_state.py` 在本机跑
  全套件时偶发红——一次是 `test_save_roleplay_only_touches_the_roleplay_key`，复跑时另一次是
  `test_malformed_state_block_keeps_the_old_state[只有摘要…]`，失败差异是 `started_at` 相差 1 秒
  （跨秒边界），单跑与随后三次整文件重跑全绿；本批未改该文件、未改 `roleplay_state`/`compaction`。

## 八、风险与回滚

- 影响面：对话侧提示词（一段）、调度器工具失败面（审计 + 提示语不变）、面板总开关、
  待办 tick 归属、`exec_shell` 的参数形状。
- 配置与数据：**无**新增配置键、**无** data/schema 版本变更、**无** 状态迁移；
  旧的 `scheduler-audit.jsonl` 与新行可混读（同一 schema，`scheduler_anomaly` 本来就有）。
- 回滚：`git revert` 本提交即可，无残留状态；已写下的 `scheduler_anomaly` 行对旧代码无害
  （旧 `history()` 只是按 `task_id` 过滤，拒绝行 `task_id` 为空，不会出现在任务历史里）。
- 已知行为变化（有意）：面板里关掉总开关后，待办提醒改由自己的 30s 表驱动（**恢复提醒**，不再静默），
  重新打开时又回到调度器单表；`exec_shell` 收到数组参数从「静默执行」变成「明确拒绝」。
