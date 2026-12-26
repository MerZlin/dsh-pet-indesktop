# 长任务续作 / 停止后计划派发修复（P 侧，2026-12-10）

两个缺陷都在产品侧（`pet/assistant/`），H（`D:/dsh-pet-4.5/worktrees/harness-4.5` 的 Rust 源码）一行未改。

> **归档（2026-12-11）**：本报告由仓库根 `LONGTASK-STOP-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。模板三节齐（§2 修改文件说明、§3 性能分析、§4 实机运行记录）。

## 1. 缺陷与修法

### ① 4000+ 事件的长回合把自动续作锁死

`goal_continue._previous_view` 修前一次读整轮事件（`LIMIT 4001`），`>4000` 直接 `return None`；
自动续作把 `None` 说成「没有可核对的已结算回合」，目标从此不再续作，而这一轮其实**已有终态**。

现在：

- `turns.terminal_event_id` 决定锚点：先 `COUNT(*)` 判页，短回合照旧整轮读；长回合以终态 sequence
  为上限**从尾部倒序分页**读（每页 512 条，最多 4 页，累计窗口 2048 条），插回累积窗口时按正序排列。
- 尾部窗口交给同一个 `SessionProjection.apply_recent`（`max_events` 仍是 4000），内存有界，
  终态在尾部就能拿到终态与它前面那条模型答复。
- 读不到时把**真实原因**交给 `submit`，由它写进目标卡的停因：读库失败/没有已结算回合/没有终态
  分别是三句话，不再是笼统的「没有可核对的已结算回合」。
- 手动「继续」的受理条件不变（`automatic_number == 0 and after_turn is None` 时从不因读不到上一轮而拒绝）。

### ② 停止后已批准计划仍被 `singleShot` 派发

`_pending_plan_start` 只由审批时 `_busy` 分支写入，停止路径没人清；回合收口时 `_set_busy(False)`
仍会 `QTimer.singleShot(0, self._start_pending_plan)`，把用户刚叫停的计划开出去。

现在：

- `PlanApprovalMixin._drop_pending_plan_start()` 是**唯一**的停止出口：清槽位 + 在问题行写一条
  常显说明（`problem_notice.PROBLEM_PLAN_START`）：
  「已批准的计划这次没有自动开始；要执行它，发一句「继续」。」
  明细写明「原本排在收口之后的自动派发被撤掉，批准仍有效，计划版本没有被改写」。
- 三条停止路径都调它：`panel.stop_message()`（早于 `_undo_job`/附件/引擎各分支）、
  `panel._on_stopped()`（引擎侧停止直接送终态的情形）、`harness_lane.cancel()`（目标卡/任务中心
  直接取消）；Harness 终态为 `cancelled` 时再兜一次（不经 `stop_message` 的引擎侧取消）。
- `lane.cancel()` 只在 `turn.cancel()` **被引擎接受之后**才清：取消失败时如实保留槽位，不假装计划已撤。
- 计划产物、`status=approved`、`revision` 一字不动（`revision` 不伪造）；新的一次批准、
  计划真正开始、以及 `revise_plan`/`void_plan` 会撤掉这条说明，避免留着过期的断言。

## 2. 修改文件说明（逐文件）

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `pet/assistant/goal_continue.py` | 新增 `_TAIL_PAGE_EVENTS=512` / `_TAIL_PAGE_LIMIT=4` / `_NO_SETTLED_TURN` / `_NO_TERMINAL`；新增 `_turn_events()`（COUNT 判页 + 终态锚点尾部分页）；`_previous_view(root, goal, *, why=None)` 返回真实原因；`submit` 按 `why` 上屏停因。相对改动前 +82 / −33 行（该文件在本树未纳入 git，按备份逐行 diff 计）。 | ① |
| `pet/assistant/plan_approval.py` | 新增 `PENDING_PLAN_STOPPED` / `PENDING_PLAN_STOPPED_DETAIL` 与 `_drop_pending_plan_start()`；`approve_plan`/`_start_approved_plan` 在批准/真正开始时撤掉旧说明。约 +30 行。 | ② |
| `pet/assistant/problem_notice.py` | 新增问题键 `PROBLEM_PLAN_START = "approved_plan_start"`（+3 行）。 | ② 的可见说明挂在既有问题行上，不新造第三种提示面 |
| `pet/assistant/panel.py` | 4 处接线：import `PROBLEM_PLAN_START`；`stop_message` 在 `hold_queue()` 后清槽位；`_on_stopped` 同样清；`revise_plan`/`void_plan` 成功后撤说明。净 +10 行（文件 7994 / 预算 8102）。 | ② |
| `pet/assistant/harness_lane.py` | 2 处接线：`cancel()` 在引擎接受取消后清槽位；终态 `cancelled` 分支清槽位（`getattr` 保护，替身面板不受影响）。净 +9 行。 | ② |
| `tests/test_assistant_goal_continue_window.py` | 新增 4 条：4000+ 事件且终态在尾部、长回合自动续作真的提交、无终态、手动「继续」不因读不到上一轮被拒。 | ① 的门禁 |
| `tests/test_assistant_plan_pending_stop.py` | 新增 4 条：停止后不派发、只收到 `stopped` 信号也不派发、lane 取消（失败不清/成功清）、正常收口仍派发。 | ② 的门禁 |

边界：没有新增配置键、环境变量、定时器或线程；没有改 `plan_mode` 状态机与任何 H 侧代码。

## 3. 性能分析（实测）

环境：Windows 11，Python 3.13，`QT_QPA_PLATFORM=offscreen`，本机 SSD；样本为合成 store（sqlite，
事件为真实封套形状），每档 10–30 次取中位数。

| 场景 | 修前 | 修后 |
|---|---:|---:|
| 短回合（101 条事件，有终态） | 3.98 ms | 4.41 ms |
| 长回合（4003 条事件，终态在尾部） | 95.15 ms，**返回 None（续作锁死）** | 37.16 ms，返回终态视图 |
| 长回合、无终态 | 95 ms 级，返回 None | 2.02 ms（`turns` 联结不到终态即返回，附真实原因） |

- **稳态开销**：`_previous_view` 只在自动续作/手动继续的一次决定里调用，不在流式路径上；
  短回合多一次 `COUNT(*)`（+0.4 ms 量级），整轮事件解析与投影窗口不变。
- **新增路径成本与触发频率**：仅「本轮事件数 > 4000」时走尾部读——一次 `COUNT(*)` + 一页 512 条
  （只有窗口里缺模型答复时才继续往前翻，最多 4 页）；触发频率等于长回合的续作次数，不是每帧。
- **系统调用/网络/磁盘/线程**：没有新增；仍是同一条只读 sqlite 连接，没有网络、没有线程、没有定时器。
- **内存**：有界。修前长回合先解析 4001 条再丢弃并返回 None；修后投影窗口实测 512 条
  （最坏 4×512=2048，仍小于 `_MAX_TURN_EVENTS=4000`）。测试用 `apply_recent` 监视器钉住了这个上界。
- **停止路径**：一次属性判空（`_pending_plan_start is None` 时零副作用）；只有真的撤掉待派发时才写一条
  问题行。没有可测的稳态成本。

## 4. 实机运行记录

全部在 `D:/dsh-pet-wt-main`（`release/45-final`）+ 已构建的
`D:\dsh-pet-4.5\worktrees\harness-4.5\target\release\pet-harness.exe`（2026-12-10 07:22）上跑：

```
python -m pytest tests/test_assistant_goal_continue_window.py tests/test_assistant_plan_pending_stop.py -q
  → 8 passed
python -m pytest tests/test_assistant_goal_continue_e2e.py tests/test_assistant_harness_plan_mode.py \
    tests/test_assistant_harness_plan_context.py tests/test_assistant_harness_plan_mode_e2e.py -q
  → 32 passed
python -m pytest tests/test_assistant_harness_plan_approval.py tests/test_assistant_harness_plan_card.py -q
  → 8 passed（合法批准仍按计划执行、修订后的版本可批准）
python -m pytest tests/test_assistant_mirror_wiring.py tests/test_assistant_ask_ui.py \
    tests/test_assistant_goal_continue_window.py -q
  → 43 passed（既有 stop_message 路径）
python -m pytest tests/test_assistant_steering_panel.py tests/test_assistant_close_reopen.py -q
  → 66 passed（停止优先于队列 / 关窗）
python -m pytest tests/test_architecture.py tests/test_assistant_problem_notice.py -q
  → 42 passed（行预算、问题行键表）
python -m ruff check pet/assistant/goal_continue.py pet/assistant/plan_approval.py \
    pet/assistant/problem_notice.py pet/assistant/panel.py pet/assistant/harness_lane.py \
    tests/test_assistant_goal_continue_window.py tests/test_assistant_plan_pending_stop.py
  → All checks passed
python -m pytest tests/test_assistant_goal_autocontinue.py -q
  → 40 passed, 1 failed（见 §5，已证明与本批无关）
python -m pytest tests/test_goal_records_product_regressions.py -q
  → 20 passed, 2 failed（见 §5，既有测试与三级等待区脱节）
```

用户可见行为：停止后目标卡显示「已批准的计划这次没有自动开始；要执行它，发一句「继续」。」，
且没有任何新回合被派出；正常收口时仍按已批准计划开出执行回合（测试断言第二次 `service.send`
的最后一条用户消息就是 `APPROVED_PLAN_INSTRUCTION`）。未做手工 GUI 点击（本机自动化即可覆盖
该分支；真实窗口点击属于验收人那一侧）。

## 5. 与本批无关的既有失败（未修，按要求只报告）

1. `tests/test_assistant_goal_autocontinue.py::test_submit_review_waits_for_the_person_instead_of_buying_another_turn`
   ——真引擎下 `goal.update(submit_review)` 之后目标仍读到 `active`/多跑一轮，或卡片缺「签认」。
   **已用改前版本的 `goal_continue.py` 原样回跑，同样失败**（把备份换回去跑一次，再换回新版本），
   所以不是本批引入；H 侧 `waiting_review` 代码与本树产品行为之间的既有问题。
2. `tests/test_goal_records_product_regressions.py::test_overflow_is_visible_and_rechecks_current_records_in_order`
   与 `::test_full_overflow_preserves_queued_goals_and_reports_refusal`：这两条仍按两级等待区
   （`_deferred` + `_overflow`）断言，而 `goal_autocontinue._defer` 现在有第三级 `_unadmitted`，
   填到 67 条时不会触发 `PROBLEM_QUEUE_CAPACITY`。`goal_autocontinue.py` 本批未改。
3. 一次 `tests/test_assistant_harness_plan_approval.py::test_awaiting_plan_update_...` 的失败由
   上一个用例残留的 Harness 实例（instance mismatch）造成，单独重跑即通过，未复现。

## 6. 并发写入提示

本次会话期间，工作树里还有其它文件在变化（`image_ocr.py`、`ocr_cloud.py`、`plan_mode.py`、
`harness_session.py`、`goal_autocontinue.py` 等，均非本批改动）。合并/验收前请先确认本批的
5 个产品文件里这 6 处接线仍在位（`grep -n "_drop_pending_plan_start" pet/assistant/panel.py
pet/assistant/harness_lane.py`；`grep -n "_TAIL_PAGE_EVENTS" pet/assistant/goal_continue.py`）。
未提交任何改动。

## 7. 整洁度自检

- 停止槽位只有一个出口（`_drop_pending_plan_start`），三条停止路径与引擎取消共用，不复制清除逻辑。
- 说明文案与明细各一处常量（`PENDING_PLAN_STOPPED` / `_PENDING_PLAN_STOPPED_DETAIL`），
  问题键只有 `PROBLEM_PLAN_START` 一个来源。
- 尾部页大小与页数上限命名并集中，未在查询里散落数字；`_MAX_TURN_EVENTS` 仍是投影窗口的唯一来源。
- 该清掉的旧说明会随新批准/真正开始/撤回批准一起收起，不留会变成假话的常显文本。
- 看到但未动：`_previous_view` 的 `except` 里仍保留 `log.warning(exc_info=True)`；它与新加的
  `why` 原因并存（日志留堆栈，界面留人话），没有合并——两条读者不同，合并会丢掉其中一边。
