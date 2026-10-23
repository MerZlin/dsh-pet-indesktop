# PR 报告：确认面与调度器的「低打扰」五项修复

> **基线**：`c49ca57e`（merge: exec/scheduler 低打扰修复进 main，4.5.0）；改动提交 `9256c787`
> 收尾提交 `cd9ece2b`（测试收尾补丁）、`4a6385b2` / `bddaf84d`（只清末尾空行）
> **分支**：`feat/agent-notice-quiet`　**日期**：2026-10-24
> **范围**：12 个文件（实现 6、测试 6）——`git show 9256c787 --numstat`
> **关联**：[`AGENT-ACCEPTANCE.md`](AGENT-ACCEPTANCE.md)、[`PR-REPORT-AGENT-ACCEPTANCE-2026-10-24.md`](PR-REPORT-AGENT-ACCEPTANCE-2026-10-24.md)
> （本批的 T6 抑制与来源行正是验收场景 `A-SCHED-03`/`A-SCHED-01` 依赖的呈现面边界）

**一句话摘要**：Agent 与定时任务在「用户没空、不想被打断」时的五个打扰点收口——免打扰/全屏下不再弹执行确认卡、确认卡上写明「这条是定时任务要做的」、创建确认按「真弹出来过」计数（连拒 3 次后不再弹）、人走了的定时任务进错过清单、在途确认期间的心跳从 10 Hz 降到 0.2 Hz。

## 一、核心特性

这一批不是新功能，是五个「会打扰用户 / 会自己空转」的既有缺陷。五项各自解决什么：

| # | 项 | 改前 | 改后 |
|---|---|---|---|
| 1 | T6 死开关 | `_default_broker()` 没接 `surface_provider`，免打扰/全屏期间照样弹执行确认卡 | 接上 `quiet_mode` 的唯一判据；抑制期间一次执行请求按 `no_surface` 收尾（不扣预算、不写账本、零执行） |
| 2 | 定时来源行 | 确认卡只写「要执行什么」，用户不知道这条是定时任务到点触发的 | `Submission.source_note` 经可信端进 `ConfirmPresentation.source_lines`，卡上多一行 `来源：…`；模型参数包进不来 |
| 3 | 创建确认预算 | `_note_confirm` 在「允许之后」才 +1，于是连拒 3 次后每次仍显示「没允许过」，可以无限弹卡 | 计数挪到调用确认面**之前**（展示即计数）；拒绝/超时不退还，`no_surface`（没展示）退还 |
| 4 | 错过清单 | 人走了导致的撤回只在审计里留一行，用户看不到；执行时无人的结局没有摘要 | `withdraw_pending` 按撤回原因补 `withdrawn_absent` 记录；`_finish_occurrence` 对「A2 executed/ok 且执行时无人」补一条带结果摘要的记录 |
| 5 | 在途确认空转 | `rearm()` 把 `now` 塞进候选，被 `MIN_ARM_MS` 钳成 100 ms，10 Hz 每拍 replan 一次 + 取一遍在场快照 | 在途分支改 `now + 5s`（`_PENDING_REARM_S = 5`），事件驱动撤回路径不变 |

**红线 / 不变量**：

1. **`surface_provider` 不是授权通道**。它只回答「要不要弹卡」；`True` 只意味着「可以弹」，之后仍要一次真实点击，回执还要绑定展示的那份摘要。
2. **读免打扰状态失败按「可展示」**（显示层 fail-open）。读不到状态不能变成整体拒绝——那是把一次读取故障变成一次静默的少授权。
3. **`source_note` 只走可信端**。`exec_tool` 只转发 recipe/params，模型参数包里塞不进来源行；来源行不进 digest、不进审计，授权绑定不变。
4. **`no_surface` 不扣预算、不写账本、零执行**（v2 §2.3.2 T6 原口径），本轮不放松。
5. **事件驱动的撤回路径保留**。5s 只是兜底；`on_presence_change` 仍即时撤回。

**哪些事件被降级/合并**（这是本批的实质，不是描述）：

| 事件 | 处理 |
|---|---|
| 抑制期间的执行请求 | 降级为 `denied / denied_no_surface`，不产生确认卡、不产生执行 |
| 定时来源行 | 只进确认卡的展示区块，**不进** digest / 审计（不进证据链） |
| 人走了的撤回 | 归并成 `denied / withdrawn_absent`（用户关开关与取消任务**不**计：那是明确意图，不是"人走了"） |
| 错过清单文案 | 复用既有 `_note_missed` / `defer` 机制，**不新增 toast** |
| 在途确认心跳 | 从 10 Hz 降到 0.2 Hz（频率降级，语义不变） |

## 二、修改文件说明

`git show 9256c787 --numstat`（实现 6、测试 6）：

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/exec_runtime.py` | +42 / −3 | `_quiet_suppressed()`：判据复用 `quiet_mode.shared_quiet_state().suppression_active(also_on_fullscreen=…)`（与调度器在场快照同一口径，不另起探测器）；`_surface_available()` 读状态失败按可展示；`_default_broker()` 接上 `surface_provider` |
| `pet/scheduler/service.py` | +77 / −10 | `rearm()` 在途分支 `now` → `now + timedelta(seconds=_PENDING_REARM_S)`，并加 `_PENDING_REARM_S = 5`；`_note_confirm` / `_refund_confirm` 的「展示即计数」口径（`create_task` 里计数提前到确认面之前，`no_surface` 退还）；`withdraw_pending` 按原因补 `withdrawn_absent` / `withdrawn_task_cancelled` 记录；`_finish_occurrence` 补「执行时无人」的结果摘要 |
| `pet/agent_exec/coordinator.py` | +22 / −0 | `Submission.source_note` 字段 + 构造时校验（必须是 `str`、必须单行、`SOURCE_NOTE_LIMIT` 上限）；`_Live` 把它带进 `ConfirmPresentation.source_lines` |
| `pet/chat/exec_confirm.py` | +15 / −0 | `ExecConfirmDialog` 在标题下方以纯文本 + 既有 `sanitize_display` 渲染 `来源：…` |
| `pet/agent_exec/confirm.py` | +8 / −1 | `ConfirmPresentation.source_lines` 承载来源行 |
| `pet/scheduler/actions.py` | +24 / −1 | `source_note_for()`：从**已确认的任务标题 + 原定时刻**生成来源行；模型侧不可写入 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_agent_exec_runtime.py` | +118 / −0 | T6 抑制（抑制期间 `no_surface`、零执行、不扣预算）、读状态失败 fail-open、来源行进卡不进审计 |
| `tests/test_scheduler_service.py` | +140 / −0 | `test_p2_5_a_pending_confirmation_is_polled_at_five_seconds`（断言 `armed_delay_ms() >= 5000`）、创建确认「展示即计数」、连拒 3 次后零弹卡、`no_surface` 退还、错过清单 `withdrawn_absent`、「执行时无人」摘要 |
| `tests/test_agent_exec_coordinator.py` | +51 / −0 | `source_note` 校验（单行 / 上限 / 类型）与落到 `ConfirmPresentation.source_lines` |
| `tests/test_agent_exec_confirm_ui.py` | +28 / −0 | 卡上渲染 `来源：…`、走 `sanitize_display` |
| `tests/test_scheduler_tools.py` | +37 / −0 | 创建确认预算与来源行的工具面 |
| `tests/test_agent_exec_tool.py` | +20 / −0 | 执行工具侧的来源行不透传 |

### 未改动（有意）

`pet/quiet_mode.py`（抑制判据的**唯一出处**，本批只调用不修改）、`pet/scheduler/engine.py`（到期算术）、`pet/chat/agent_write.py`、确认卡的授权与回执绑定。

## 三、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/personal-agent/probe_quiet_rearm.py`
（探针是本地脚手架，`.scratch/` 按 `.gitignore:71` 不入库；核心逻辑见本节末，可用 20 行重建）
环境：Windows 11 / CPython 3.13.7 / 同一台机器 / 2026-10-24，n=2000 次热循环取中位数。

探针装配一个真实 `SchedulerService`（真 `rearm()` / 真 `replan_now()` / 真在场快照），
用 `StubCoordinator(block=True)` 制造一个真实的在途确认，然后量三件事：

实测输出（未删行）：

```
armed_delay_ms          = 5000
replan_now  median      = 28.4 us  (n=2000)
rearm       median      = 9.7 us  (n=2000)
per_beat    median      = 38.1 us  (replan + rearm)
新实现 (5s)                          5000 ms/拍  唤醒   12.0 次/min  CPU    0.457 ms/min
旧实现 (MIN_ARM_MS 钳 100ms)           100 ms/拍  唤醒  600.0 次/min  CPU   22.860 ms/min
```

| 指标 | 实测 | 归属 |
|---|---|---|
| 在途确认期间排出的下一拍间隔 | **5000 ms** | 新增（旧为 100 ms） |
| 单次 `replan_now()` | **28.4 µs**（中位） | 既有（每拍本来就要 replan） |
| 单次 `rearm()` | **9.7 µs**（中位） | 既有 |
| 单拍成本（replan + rearm） | **38.1 µs** | 既有路径，本批只改触发频率 |
| 在途空转唤醒次数 | **600 → 12 次/min**（÷50） | 本批 |
| 在途空转 CPU（算术） | **22.86 → 0.457 ms/min**（÷50） | 本批 |

**唤醒次数怎么来的**：一拍间隔由 `armed_delay_ms` 决定，`60_000 / 间隔` 即每分钟唤醒数。
5s 是**实测**排出来的（`armed_delay_ms() == 5000`，上面第一行）；100 ms 是旧实现的
`candidates.append(now)` 被 `MIN_ARM_MS = 100`（`pet/scheduler/model.py:75`）钳出来的下限，
由旧代码逐行核对得出（`git show 9256c787^:pet/scheduler/service.py` 的 `rearm()`）。
唤醒次数与 CPU 两行是**算术**（间隔 × 每拍成本），不是 CPU 采样。

**未做 CPU 实测（明确）**：本轮**没有**采集进程级 CPU 占用率（没有 perf/WPA/`psutil` 采样器），
所以「在途确认期间肥鱼进程 CPU 掉到多少 %」这个数字**本报告不声称**。上面 0.457 ms/min
是「每拍耗时 × 拍数」的乘积，能说明量级与比例（÷50），不能当 CPU 占用率读。

**结论**：

1. **稳态开销没有增加**：本批只把在途分支的间隔从 100 ms 改成 5000 ms，没有新增调用点。不在途时（绝大多数时间）`_pending` 为空，这条分支根本不执行，唤醒行为一个字都没变。
2. **新增路径的绝对成本**：0（没有新增代码路径，只有常量与提前的一次计数）。计数 `_note_confirm` 是一次字典自增 + 超过 32 条时裁掉最老的 16 条，纳秒级。
3. **没有引入新的系统调用 / 网络 / 磁盘 / 线程**。T6 判定读的是进程内 `quiet_mode` 共享状态，不轮询、不磁盘。
4. **内存没有增长**：`_turn_confirms` 有界（超过 32 条裁到 16 条），`source_note` 是每次提交一个短字符串。
5. **样本口径**：探针里只有 1 条已到期任务 + 1 个在途确认。真实用户任务更多时 `replan_now()` 会随任务数线性上升，但**新旧的比值仍是 50×**（差异完全来自拍数，与每拍成本无关）。

**重建探针的核心 20 行**（不需要仓库里的那个文件）：

```python
from tests.scheduler_harness import Harness, StubCoordinator, exec_action
from pet.scheduler import timeline
coord = StubCoordinator(block=True)
h = Harness(tmp_path, coordinator=coord, spawn="threads")
task = h.add_task(kind="at", action=exec_action())
h.clock.moment = timeline.parse_iso_utc(task["schedule"]["at_utc"]) + timedelta(seconds=2)
h.service.replan_now()          # 进入在途确认
h.service.rearm()
print(h.service.armed_delay_ms())   # 5000
```

## 四、实机运行记录

全部在本机真实环境（Windows 11、真 `pytest`、真 Qt offscreen）跑过。

**1）在改动提交处量「当时的聚焦数」**（临时 worktree，`git worktree add /tmp/wt-quiet 9256c787`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_exec_runtime.py tests/test_agent_exec_coordinator.py \
    tests/test_agent_exec_confirm_ui.py tests/test_agent_exec_tool.py \
    tests/test_scheduler_service.py tests/test_scheduler_tools.py
161 passed, 1 error in 24.34s
```

那 1 个 error 就是 `tests/test_agent_exec_runtime.py::test_p1_2_a_broken_quiet_read_stays_showable`
的**收尾**失败（用例本身 `1 passed`）：

```
>       quiet_mode.reset_shared_quiet_state()
E       RuntimeError: 读不到免打扰状态
tests\test_agent_exec_runtime.py:243: RuntimeError
```

原因是该用例临时把 `shared_quiet_state` 换成 `_boom`，但恢复补丁的时机落在 autouse 清理
夹具之后，于是收尾时又调到了 `_boom`。**这正是收尾提交 `cd9ece2b`（「免打扰异常用例收尾前
恢复补丁」）修掉的那一条**——它把注入改成 `monkeypatch.context()` 作用域。所以 `161 passed`
这个数是**实测**的，且它自带一个已知的收尾缺陷，修完才干净。

**2）当前 HEAD 上重跑同一组**（`b6814039`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_exec_runtime.py tests/test_agent_exec_coordinator.py \
    tests/test_agent_exec_confirm_ui.py tests/test_agent_exec_tool.py \
    tests/test_scheduler_service.py tests/test_scheduler_tools.py
167 passed in 23.45s
```

`167 = 161 + 1（那个 error 转正）+ 5（`tests/test_scheduler_tools.py` 后来从 19 个用例增到
21 个，参数化后多收 5 条）`。**没有失败、没有跳过。**

**3）交付证据纪律门（本轮基线，未加新报告时）**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_pr_report_discipline.py
247 passed in 3.16s
```

**4）行为侧确认（离屏 Qt，非人工点击）**：上面 167 条里，与五项一一对应的断言是
`test_p2_5_a_pending_confirmation_is_polled_at_five_seconds`（`armed_delay_ms() >= 5000`）、
T6 抑制期间 `no_surface` + 零执行 + 不扣预算、读状态失败 fail-open、来源行进卡不进审计、
连拒 3 次后第 4 次零弹卡零落盘。这些是**机制级**证据。

**5）没做到的（如实）**：

- **免打扰/全屏下的真机视觉未验**：离屏用例只断言 `surface_available()` 的返回值，没有人真的在开着免打扰的桌面上看「卡不弹」。
- **确认卡上 `来源：…` 的实际排版未验**：没有截图，长标题的截断行为只看过代码里的 `sanitize_display`。
- **进程级 CPU 未采样**：见 §三，本轮明确不做。
- **「人走了」的 5s 兜底延迟未实机计时**：事件驱动撤回仍即时，但「拔人后最坏 5s 才被定时发现」这一条只有单测覆盖，没有真机掐表。

## 五、如实登记（未验 / 已知局限）

1. **CPU 占用率未实测**。本报告只有「每拍 38.1 µs × 拍数」的算术，没有 CPU profile。要看真实 CPU 曲线需要另配采样器，本轮没做。
2. **在途确认的定时发现最坏晚 5s**。这是设计取舍：事件驱动路径（`on_presence_change`）仍即时撤回，5s 只是兜底。若将来有人把 `_PENDING_REARM_S` 调大，最先坏掉的是「人走了多久被发现」这条语义。
3. **`source_note` 只覆盖定时任务**。用户当场的请求没有来源行（它本来就看得见是谁在要）。
4. **抑制判据复用 `quiet_mode`，不独立探测**。所以「免打扰/全屏」的口径跟着 `quiet_mode` 走，改动那边会同时影响这里——这是有意的单一真值，不是耦合。
5. **`withdrawn_absent` 只对「人走了」计**。用户关开关、用户取消任务都不进错过清单：那是明确意图，不该变成一条「你错过了」。这条边界若被误改，用户会觉得在挨骂。
6. **本报告不含 GUI 截图**，也没有真实人工点过确认卡。

## 六、风险与回滚

- **影响面**：`pet/chat/exec_runtime.py`（确认框装配）、`pet/agent_exec/confirm.py` + `coordinator.py`（呈现结构）、`pet/chat/exec_confirm.py`（卡渲染）、`pet/scheduler/service.py` + `actions.py`（心跳与计数）。**不新增配置键、不迁移数据、不改授权绑定。**
- **风险**：
  - 主要风险是 T6 抑制把「该弹的卡」也抑制掉。缓解：判据只有 `quiet_mode` 一个来源，且读状态失败按可展示（fail-open）；抑制期间的结局如实记 `no_surface`，不是静默消失。
  - 次要风险是创建确认计数提前后，`no_surface`（窗口建不出来）会多占一次预算——已由 `_refund_confirm` 退还，且只退「确实没展示」这一种。
- **回滚**：
  - 整支回退：`git revert -m 1 c49ca57e`。
  - 只回退五项实现：`git revert 9256c787`。**注意**：`9256c787` 自带那个收尾缺陷，若回退实现却保留 `cd9ece2b`，那条约会退回「`1 passed, 1 error`」状态；两者要一起回退或一起保留。
  - 无落盘残留：不新增配置文件、不改 `state` 结构、不写新审计事件名（`withdrawn_absent` 是既有事件的新 code）。回退后旧版本读得懂现有数据。

## 七、数字出处（本报告每个数字的来源）

| 数字 | 值 | 来源 |
|---|---|---|
| `armed_delay_ms`（在途） | 5000 ms | **实测**：`.scratch/personal-agent/probe_quiet_rearm.py` |
| `replan_now()` / `rearm()` / 单拍 | 28.4 / 9.7 / 38.1 µs | **实测**：同上，n=2000 中位 |
| 唤醒 12 vs 600 次/min | — | **算术**（60000 ÷ 间隔），间隔 5000 实测 / 100 见 `model.py:75` |
| CPU 0.457 vs 22.86 ms/min | — | **算术**（拍数 × 单拍成本），**不是** CPU 采样 |
| 161 passed / 1 error | — | **实测**：worktree `9256c787` 上跑六文件 |
| 167 passed | — | **实测**：`b6814039` 上跑同六文件 |
| 247 passed | — | **实测**：`tests/test_pr_report_discipline.py` 基线 |
| `_PENDING_REARM_S = 5` / `MIN_ARM_MS = 100` / `MAX_SCHEDULE_CONFIRMS_PER_TURN = 3` | — | 代码：`pet/scheduler/service.py:48`、`pet/scheduler/model.py:75,79` |
| 进程级 CPU 占用率 | — | **未做 CPU 实测**（本轮没有采样器） |
| 真机免打扰视觉 / 卡上排版 / 5s 延迟掐表 | — | **未验** |
