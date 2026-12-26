# GOAL-VISIBILITY-QUEUE-FIX

日期：2026-12-10　对象：P = `D:/dsh-pet-wt-main`（分支 `release/45-final`）
H = `D:/dsh-pet-4.5/worktrees/harness-4.5`：**只读、只运行，没有改一个字节**。
未提交（未 `git add` / `git commit`），工作树保持 dirty。

> **归档（2026-12-11）**：本报告由仓库根 `GOAL-VISIBILITY-QUEUE-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。**缺：性能分析（无实测数字）**；
> 实机运行记录只到 offscreen + 真引擎，缺真实桌面隐藏/最小化观察。

---

## 0. 一句话结论

①「隐藏/最小化就不续作」在产品代码里**本来就不存在**：资格判定只看开关与「确认关闭」，
不看向口可见性；本批把这件事用真引擎跑成 4 条可见性用例钉住（隐藏、最小化、连跑两轮、
无需输入、引擎暂停、用户停止），不做代码改动。第二轮另修了卡片自己的状态同步：
被动重读不再置灰/吞点击、不在用户动作的调用栈里重画行（§7.5）。
② 真正会把**最早**那条目标静默挤掉的是「这一轮绑定了哪些目标」的读：它固定 32 条，
第 33 条一到就 `del` 掉第 1 条。现在它有候补一级、满了拒新的那一轮并点名，轮到时照旧去
store 重读；目标自己的等待队列（主 32 + 候补 32 + 「这次没排上」32）三级都不驱逐、
满了点名拒新的那条，另加一条「基准回合过时就按目标自己的已结算回合重试一次」。
第二轮补上第三级的**恢复**：被拒的目标在槽位释放/重开助手/下一轮结算时按 store 当前事实
重读一次再决定（幂等、不复活真实暂停/取消），不再只剩手动「继续」这一条路。

---

## 1. 修改文件说明（改了什么、为什么）

| 文件 | 变更 | 说明 |
|---|---|---|
| `pet/assistant/goal_autocontinue.py` | 修改 | 发现队列的候补一级（不再驱逐最早）；等待部第三级「这次没排上」（可恢复）；`_promote` 收成唯一补位实现；基准过时的重试 |
| `pet/assistant/goal_conversation_card.py` | 修改 | 被动重读与动作分开：重读不置灰、不占 `_busy`、不吞点击；用户动作调用栈里不重画行（`_dispatching`）；受理的手势自己收起卡片 |
| `tests/test_assistant_goal_visibility_queue.py` | 新增（13 条用例） | 可见性 4 条 + 队列/溢出 5 条 + off→on 幂等 1 条 + 被拒目标的恢复 3 条 |
| `AGENTS.md` | 一段改写 | 队列那段从「主队列 32 + 有界候补」改为写清两级各自的原因与「不挤掉最早」，并点名发现队列那一处 |
| `docs/PR-REPORT-GOAL-VISIBILITY-QUEUE-2026-12-10.md` | 新增 | 本报告 |
| `goal_conversation.py` | **未改** | 见 §4：排队原因本来就经既有 `parked_state → _GoalRow(waiting=…)` 上屏，不需要新状态或新字段 |

关键位置（`pet/assistant/goal_autocontinue.py`）：

| 行 | 内容 |
|---|---|
| 54-58 | `_DEFERRED_GOALS = 32`、`_OVERFLOW_GOALS = 32`、候补原因句、候补满的点名通知 |
| 159 | `_parked`：候补里的目标有自己的原因句（开关关着也照说） |
| 275 | `_queue_discovery`：主队列 32 → 候补 32 → 拒新的那一轮（**不再删最早的**） |
| 298 | `_promote_discovery`：腾出位置按先来后到补回，补回的照旧 `_discover` 去 store 重读 |
| 304 | `_discovery_failed`：拒新那条的可见原因（状态行 + 回合 id） |
| 601 | `_defer`：主队列→候补→点名拒掉新的（不驱逐任何已在队里的） |
| 628 | `_promote`：候补升进主队列，记号原样带过去，先 `goal.read` 再决定 |
| 470 | 基准回合过时：`submit` 被拒后按目标自己的已结算回合再试一次 |
| 58-59 / 622-629 | `_REFUSED_GOALS`、`_NOT_QUEUED`：第三级「这次没排上」与它的原因句 |

关键位置（`pet/assistant/goal_conversation_card.py`，第二轮）：

| 行 | 内容 |
|---|---|
| 203 | `_loaded`：被动重读自己的回执通道（不与动作的 `_finished` 混用） |
| 301 | `_run(call, passive=True)`：重读不置灰、不占 `_busy` |
| 322 | `_apply_loaded`：只放 `_loading`，不替在飞的动作放 `_busy` |
| 364 | `_apply_result`：动作收尾才放 `_busy` |
| 376-385 | `_dispatch` / `_dispatching`：不在用户动作的调用栈里重建行 |
| 435 | `_render`：`_dispatching` 期间只排队；可用性按 `_busy`/`_loading` 判 |

---

## 2. ① 隐藏 / 最小化不是续作资格

### 2.1 事实（代码）

- `_admission_enabled`（`:518`）= 开关开着且**不是**「确认关闭」。`eventFilter`（`:177`）
  只把 `QEvent.Close` + `_close_confirmed` 当作停止；`Hide` / `WindowStateChange(minimized)`
  既不清资格，也不落任何闩。
- `_ready`（`:521`）/ `_failed_turn_ready` 判的是「这一拍手上有没有活」：lane 的回合、
  `_busy`、排队数、等回答、附件准备。**没有一项读可见性**。
- `terminal`（lane 收口回调）无条件进 `_after_decision`，`_drain_deferred`（`:676`）也不看窗口。
  `Show` / 非最小化的 `WindowStateChange` 只是「又一次机会」（`_resume`，`:547`），不是前置条件。

所以「等恢复可见才续」在实现上不可能发生；缺的是**证据**，本批补齐。

### 2.2 钉住的用例（`tests/test_assistant_goal_visibility_queue.py`）

| 用例 | 断言 |
|---|---|
| `test_a_hidden_panel_keeps_continuing_without_being_restored[hide]` / `[showMinimized]` | 隐藏/最小化里连跑 **≥2 轮**续作；`lane.pending_question()` 为空（无需输入）；用户气泡仍只有「开始」；结束时仍不可见/仍最小化 |
| `test_a_hidden_panel_obeys_an_engine_pause_and_keeps_the_status` | 隐藏期间引擎 `goal.pause`：`continuations` 仍是 0；恢复可见后卡片出现「已暂停」 |
| `test_a_hidden_panel_keeps_a_user_stop_and_leaves_the_reason` | 隐藏期间按停止：不再买轮，恢复可见后上屏「不再自动续作 / 自动续作已停」 |

「真实暂停/取消仍阻断」两侧都覆盖：引擎侧暂停（不改产品状态）与用户侧停止（`user_stop` 链）。
确认关闭那条旧用例仍在跑（`test_confirmed_close_keeps_only_the_inflight_turn`），没有被改动。

---

## 3. ② 有界队列：谁会挤掉最早的那条

### 3.1 改前的现场（证据）

旧实现（本批改掉的原文）：

```python
def _queue_discovery(self, turn_id, lane, view):
    self._discovery_queue[turn_id] = (lane, view)
    if len(self._discovery_queue) > _SEEN_TURNS:          # 32
        oldest = next(iter(self._discovery_queue))
        del self._discovery_queue[oldest]                 # ← 第 33 条挤掉第 1 条
        ...
        self._binding_failed(oldest, "等待核对的回合已达上限")
```

这就是「第 33 条静默挤掉最早」：最早那一轮绑定过的目标从此不再被排队，只剩一句按**回合**
的诊断。反过来查「目标自己的等待队列」（`_defer`）——它是两级 + 满后点名，本来就不驱逐：
第 33 条进候补并有一句原因。两处一对比，问题落在**发现队列**这一处。

### 3.2 改法

1. **发现队列两级**（`:275`）：主队列 32（持有 `(lane, view)`）→ 候补 32 → 都满时**拒新的那一轮**
   并在状态行点名（`PROBLEM_DISCOVERY_CAPACITY`，带回合 id），已经排着的**一条都不动**。
   候补轮到时走的还是 `_discover` → `goals_bound_to_turn` 去 store 重读，不重放任何旧结果。
2. **补位收成一处**（`:298` `_promote_discovery`，由 `_after_decision` 在每次有机会时调）：
   腾出的位置按先来后到补回，不改变「谁先谁后」。
3. **目标等待队列**保持两级（`:601`），并补两条：
   - `_promote`（`:628`）成为唯一补位实现：`_remove_waiting` 与 `_drain_deferred` 共用；
     顺带修掉一处：`_drain_deferred` 原先在 `stop_reason` 之前先 `if not self._deferred: return`，
     主队列空、候补还有条目时，「这一轮被取消/失败就整批停」根本落不到候补身上
     （现在先处理 `stop_reason`，再补位、再派发）。
   - 候补升上来仍是「先 `goal.read`、再由那张卡决定」；另加 `:470`：主队列那份**基准回合**
     若已过时（等过用户的一轮、用户在那一轮用 `goal.update` 改过目标），`submit` 第一次被拒后
     按目标自己的已结算回合重试一次——那一次什么都没提交，所以不是重放。
4. 原因句：候补 `_QUEUE_FULL` 写明「队列已满，已进候补；排到后会按引擎当前状态重新核对」；
   候补满的通知保留「候补已满 … 点「继续」」这两段既有措辞（既有的
   `test_full_overflow_preserves_queued_goals_and_reports_refusal` 逐字钉着）。

### 3.3 为什么不是「提高上限」

- 主队列仍是 32，候补仍是 32；第 33 条得到的是一句**自己的原因**，不是更大的队列。
- 满的时候行为是「保留已有目标 + 点名拒掉新的」，即**不驱逐**，而不是把 32 改成 64 继续丢。
- 候补不是「排队成功」的假象：它和主队列的区别是「还没轮到」，原因句、卡片标题、
  停用/停止路径都分开。

---

## 4. 为什么没动 `goal_conversation.py`，`goal_conversation_card.py` 又改了什么

排队状态本来就走既有通道上屏：`goal_conversation_card._render` 取
`controller.parked_state(goal_id)`（`goal_conversation_card.py:398`）→ `_GoalRow(waiting=…)`
（`:410`）→ `caption_text()` 用它当标题。`goal_conversation` 只管引擎状态的投影
（`RESUMABLE_STATUSES` / 原因句映射），与排队无关，所以不新增状态、不改投影、不加按钮。

卡片这一轮改的不是排队，而是**它自己的状态同步**：把「后台重读在飞」与「动作在飞」分开
（`_loading` / `_busy` 两件事），并禁止在用户动作的调用栈里重建行。原因见 §7.5 ①：
一个真实的「待你验收」状态在重读期间既点不到、又会被吞掉，看起来像死的。

---

## 5. 测试与结果

环境：Windows / Python 3.13 / PySide6 / 真引擎 `pet-harness.exe`（H 已构建）/
`QT_QPA_PLATFORM` 由 conftest 决定。**跑之前确认没有别的 pytest 在跑**（见 §7）。

```
# 新用例 + 既有产品回归（队列语义）
python -m pytest tests/test_assistant_goal_visibility_queue.py \
                 tests/test_goal_records_product_regressions.py -q -p no:cacheprovider
→ 35 passed in 39.09s

# 全部 goal 相关（10 个文件，含 waiting_review / rubric / start / page / e2e）
python -m pytest tests/test_assistant_goal_autocontinue.py tests/test_assistant_goal_conversation.py \
                 tests/test_assistant_goal_page.py tests/test_assistant_goal_card_regressions.py \
                 tests/test_assistant_goal_continue_e2e.py tests/test_assistant_goal_visibility_queue.py \
                 tests/test_goal_records_product_regressions.py tests/test_assistant_goal_start.py \
                 tests/test_assistant_goal_waiting_review.py tests/test_assistant_goal_rubric_write.py \
                 -q -p no:cacheprovider
→ 188 passed in 186.12s
```

第一轮同一命令是 `184 passed, 1 failed`：那一条既有红灯已在第二轮按产品状态同步修掉（见 §7.5 ①，
断言未改）。现在 goal 相关**全绿**；新文件自身 13 条用例全绿。

### 5.1 先红后绿（两条都实际做过）

| 用例 | 故意退回去的改动 | 结果 |
|---|---|---|
| `test_the_33rd_turn_binding_read_keeps_the_earliest_and_reports_capacity` | 把 `_queue_discovery` 换回「`del` 最早那条」 | **红**：队列首条变成 `turn:q001`（`turn:q000` 被删） |
| `test_a_stale_basis_is_retried_from_the_goals_own_settled_turn` | 去掉 `:470` 的重试 | **红**：那一轮不跑，目标带着「无法自动续作」停住 |

两次都改回后复跑为绿；改动未留在工作树里。

### 5.2 ruff

```
python -m ruff check pet/assistant/goal_autocontinue.py tests/test_assistant_goal_visibility_queue.py
→ All checks passed!
```

---

## 性能分析

**缺：本批没有性能实测数字。** 改动在目标续作的决定路径（队列发现 + 等待部补位），
报告只有测试通过数与总时长（§5），没有单次 `goal.read` / 决定循环的 ms/µs 采样。
不拿「可忽略」顶替数字；可复测入口就是 §5 的两条 pytest 命令。

## 实机运行记录

- **真引擎**：H 已构建的 `pet-harness.exe` 子进程，`QT_QPA_PLATFORM` 由 conftest 决定；
  新用例 + 既有产品回归 **35 passed**、全部 goal 相关 **188 passed**（§5 原始输出）。
- **真实状态文件 / 真磁盘**：目标记录来自真实 store，没有 mock 引擎状态。
- **缺**：真实桌面上的隐藏 / 最小化观察（用例里的隐藏与最小化是 offscreen 下的 Qt 状态），
  以及真人点「继续」「签认」的手势记录。§7 已记同一台机器并发施工导致的两次假红。

## 6. 未做 / 残余

1. ~~既有红灯~~ **已闭合（见 §7.5 ①）**，断言未改。当时的现场记录保留在下面，供追溯：
   原红灯
   `tests/test_assistant_goal_autocontinue.py::test_submit_review_waits_for_the_person_instead_of_buying_another_turn`
   ——改前就红（本批第一次全量基线同样红）。实测原因：点「签认」的那一刻
   `goal_conversation_card.isEnabled() == False`、`_busy == True`（一次 `goal.list` 刷新在飞，
   `refresh()` 先整卡 `setEnabled(False)`），按钮其实已经建出来，但 `_button()` 会过滤 disabled。
   当时的判断是"测试侧少一次等待"；用户要求按产品状态同步修，于是改成了 `_loading` / `_busy`
   分开（见 §7.5）——测试侧一个字没动。
2. 候补的容量数字仍是 32/32：再往上多拆一级没有证据支持，先按现有契约（既有回归用例钉着）
   保持「满了点名拒新的」。
3. 没有新增设置项、没有新开关、没有改 IPC、没有碰 H。

---

## 7. 环境备注（同一台机器上并发施工时的假红）

本批中途遇到两次「goal 用例大面积红」，都不是代码问题，证据与结论记在这里，避免下次误判：

- **另一个 agent 正在改同一个工作树**：`08:41-08:43` 之间 `panel.py`、`harness_lane.py`、
  `ocr_cloud.py`、`image_ocr.py` 被改写；H 的 `pet-harness.exe` 在 `08:27` 被重新构建。
- **两个 pytest 同时跑会串引擎**：H 的端点（named pipe）名只由 profile id 派生，后起的
  连接会挂到别人那一份 `serve` 上，于是出现
  `缺少执行引擎的工作区身份` / `[-32602] goal identity, objective and scope are required`。
- **反证**：同参数单独起引擎（`HarnessAssistant` + 脚本 provider，`--workspace-id
  workspace:goal-e2e`）时 HELLO 的 `workspaceId` 就是 `workspace:goal-e2e`，`goal.create`
  直接 `accepted: true`；把并发的那一份停掉后，原样重跑即恢复全绿。
- 结论：goal 用例要**独占机器**跑（与 `HANDOFF.md` §5.3 同一条纪律）；看到上面两句报错先查
  并发与残留 `pet-harness.exe`，不要当成队列/可见性回归。

---

## 7.5 两项闭合（2026-12-10 第二轮）

### ① `test_submit_review_waits_for_the_person_instead_of_buying_another_turn` 转绿（断言未改）

改的是**产品状态同步**，不是测试：卡片把「后台重读」和「动作在飞」混成了一个 `_busy`。

| 改前 | 改后 |
|---|---|
| `refresh()` → `_load` → `_run()`：`_busy = True` + `setEnabled(False)` | `_run(passive=True)`：只置 `_loading`，**不**置灰、**不**占 `_busy` |
| `_dispatch` 的闸把在读的状态当成"点击已受理"，第二下被静默吞掉 | 闸只认 `_busy`（动作）；重读在飞时点击照常受理 |
| `_render` 顺手放 `_busy`，一次重读的回执可以替在飞的动作"放行" | 放 `_busy` 只在动作通道（`_apply_result`）；`_render` 只按 `_busy`/`_loading` 决定可不可用 |
| 重读回执落在点击调用栈里（`send_text` 的 `_await_prepared` 嵌套跑事件循环）→ 重画行、正在点的按钮被删 | `_dispatching` 期间 `_render` 只排队不重建；`_dispatch` 收尾时补跑 |

顺带修回一条被并发改动弄红的既有用例：`test_a_fast_double_click_on_continue_resumes_and_submits_once`
（第一次点「继续」后按钮必须立刻失效）。现在由「受理的手势自己 `setEnabled(False)`」保证，
而不是靠一次被动重读顺手置灰——后者正是 ① 的病根。断言一个字都没改。

### ② 被拒的目标不再是死路（三级等待部 + 自动重读）

| 改前 | 改后 |
|---|---|
| 候补满 → 只写一条状态行，目标**不留在任何结构里**，从此只能手动「继续」 | 第三级 `_refused`（32 条，有界）记着目标，卡片标题给「暂时没排上」的原因 |

自动机会（都在既有事件上，不新增轮询）：**槽位释放**（`_remove_waiting` → `_promote`）、
**重开助手**（`Show`/`reconsider` → `_after_decision` → `_drain_deferred` → `_promote`）、
**下一轮结算**（`terminal` 同一条链）。`_promote` 现在级联补位（候补→主队列、被拒→候补→主队列），
补上来的照样先 `goal.read`，由读回来的卡决定续不续。

- **幂等**：`goalId` 去重（三级共用一份记号，更新保留位置）；补位即从 `_refused` 移除；
  `_advance_one` 的 `spent == consumed` 互校挡住"已受理未结算"的第二次提交。
- **不复活**：引擎 `paused` / `cancelled` 读完不买轮；用户叫停过的目标留在 `_stop_reasons`，
  `_promote` 会把它们从 `_refused` 里摘掉。
- **不驱逐**：三级都满时仍拒新的那条并点名，已经在队里的目标一条都不动。

新增用例（`tests/test_assistant_goal_visibility_queue.py`）：

| 用例 | 钉住什么 |
|---|---|
| `test_a_refused_goal_is_re_read_and_gets_its_turn_once_a_slot_frees` | 被拒时不读不提交；腾位 + 下一轮结算后**恰好读一次、买一轮** |
| `test_a_refused_goal_the_engine_paused_is_not_revived` | 被拒期间被引擎暂停：升上来照读，但一轮不买 |
| `test_a_refused_goal_gets_one_automatic_turn_after_the_panel_reopens` | 真引擎：重开助手补上那一轮，再重开两次不重复（`attempts` 恒为 2），撞上限后不再买 |

先红后绿（都实做过）：去掉「被拒→候补」的补位 → 三条用例全红；去掉 `_dispatching` 守卫或把重读
改回占 `_busy` → ① 那条与双击那条红。改回后复跑为绿，临时改动未留在工作树里。

### 全量结果（第二轮）

```
python -m pytest tests/test_assistant_goal_autocontinue.py tests/test_assistant_goal_conversation.py                  tests/test_assistant_goal_page.py tests/test_assistant_goal_card_regressions.py                  tests/test_assistant_goal_continue_e2e.py tests/test_assistant_goal_visibility_queue.py                  tests/test_goal_records_product_regressions.py tests/test_assistant_goal_start.py                  tests/test_assistant_goal_waiting_review.py tests/test_assistant_goal_rubric_write.py                  -q -p no:cacheprovider
→ 188 passed in 186.12s
```

新用例 + 既有产品回归：`35 passed`。ruff：`All checks passed!`（`goal_autocontinue.py`、
`goal_conversation_card.py`、`test_assistant_goal_visibility_queue.py`）。

---

## 8. 整洁度自检（AGENTS §18）

- **单一真源**：补位逻辑只剩 `_promote` / `_promote_discovery` 两处（各自一种队列），
  `_remove_waiting` 与 `_drain_deferred` 共用前者；删掉了「`_remove_waiting` 里内联补位」的
  第二份实现。
- **职责边界**：`goal_autocontinue` 只负责「排队/补位/何时问引擎」，原因句仍由它给、卡片只负责上屏。
- **没有靠改上限解决问题**：32 仍是 32；新增的是「候补」这一档状态与其原因，以及「不驱逐」这条规则。
- **合并/清理**：`_QUEUE_FULL` 与候补满通知两句合并语义（原来开关关着时还有第三句「候补已保留」，
  现在候补位置本身就是原因，不再分叉）；`_parked` 从三处早返回收成一处分级。
- **第二轮补的**：卡片的「重读」与「动作」由两个标记（`_loading` / `_busy`）各管一件事，
  不再共用一个 `_busy` 让两种结局互相冒充；重读的收尾走自己的信号（`_loaded`），
  `_busy` 的释放只留在动作那条通道上。
- **看见但故意没动**：`_seen`（`deque(maxlen=32)`）同样有界，但它是**去重**窗口，被淘汰的回合
  再次重放时会被 `_defer` 的目标级去重与 `spent/consumed` 互校挡住，没有「丢目标」的后果；
  改它等于改重放语义，没有证据支持，留原样。
- **第二轮看见但没动**：`_refused` 与候补同为 32。「再往上多一级」同样没有证据，
  而且三级都满时的行为已经是「点名拒新的、不动已在队里的」，再加一级只是把那个瞬间往后推。

---

## 9. 2026-12-10 独立验收后的三处修正（本批）

独立验收（`D:/dsh-pet-4.5/scratch-recover/GOAL-ACCEPT-20261210.md`）指出三处缺陷，逐条复现后
修在 `pet/assistant/goal_autocontinue.py` / `pet/assistant/goal_conversation_card.py`：

1. **被停目标残留等待区 ⇒ `goal.read` 成环**（P1）。`_discovered` 只写停因、不摘队列；
   `_promote` 先级联再过滤，被停目标在过滤前已被搬进上一级；`_drain_deferred` 又只判 `_ready`。
   修法：`_stop` 当场 `_remove_waiting`；`_promote` 第一步 `_drop_stopped()`（级联**之前**）；
   `stop_goal` / `user_stop` 里那两处内联的 `_remove_waiting` 随之删掉（同一件事只留一处）。
2. **被动重读仍整卡置灰、窗口里的点击被吞**（P2）。§7.5 只改了 `_run(passive=True)`，入口
   `refresh()` 仍无条件 `setEnabled(False)`；且 `_dispatch_action` 还留着 `_refresh_timer.isActive()`
   闸。修法：`refresh()` 不置灰也不占 `_busy`；闸只认「你自己那一下在飞」（`_busy`）；
   `_render` 的可用性按 `_busy` + 读取失败判（不再看 `_loading`）。旧用例
   `test_real_panel_refreshes_on_open_session_switch_and_turn_end` 里「刷新已排队时按钮不可用」
   那条断言按新契约**反向**改成「刷新已排队时卡片仍可用」，其余断言未动。
3. **`_apply_extended` 代次变更后 `_busy` 永不复位**（P3）。修法：动作状态改由「代次 + 动作记号」
   一起管——`_begin_action()` 发记号，`_end_action(token)` 只放开**这一次**动作；
   `history_deleted` 释放正在飞的那一次（代次变了，它已经无法再渲染）。旧代次/旧动作的回执
   因此既放不开新动作，也不会重建行。
