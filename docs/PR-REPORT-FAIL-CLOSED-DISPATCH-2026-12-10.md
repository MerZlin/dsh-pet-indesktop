# FAIL-CLOSED-DISPATCH-FIX —— 两条执行安全断链的收口

对象：备援批次（原一级批次失败未形成结果）
工作树：`D:/dsh-pet-wt-main`（未提交，按用户指令只在本树落地）
日期：2026-12-10

两条断链都是同一类错误：**"我们不知道"被读成了"什么事都没有"**。

| # | 断链 | 修前后果 | 修后判据 |
|---|---|---|---|
| ① | 计划产物读不懂 → `snapshot` 读成 `off` → `denial_reason` 返回空串 → 放行 | 手改/半截写入/别版本/串会话的计划文件，等于把 `planning` 态的只读闸整体关掉，写/删/执行真的落盘 | `STATE_UNREADABLE` + `damaged`，`may_execute` 一律 `False`；版本/会话不符留 WARNING |
| ② | `HarnessLane` 构造抛异常被吞成 `None` → 面板把"引擎开着但接不上"读成"用户选了旧引擎" | 同一句话交给旧 `ChatService` 执行（另一份会话、另一套工具授权、另一条审计），界面上看不出换了 | `send_lane(...)` 三态：只有 `ENGINE_OFF` 才回落旧引擎；其余**可见失败并中止派发** |

> **归档（2026-12-11）**：本报告由仓库根 `FAIL-CLOSED-DISPATCH-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。「实机运行记录」见 §四（本机真实命令与输出，
> 含真 `pet-harness` 进程），**缺真实桌面点击**。

---

## 一、① 计划模式：读不懂的产物必须 fail-closed

### 修前链路（逐跳可复核）

1. `pet/assistant/plan_mode.py::_read` 把"文件不存在"和"读不懂"都返回 `None`；
2. `snapshot()` / `gate_snapshot()` 见到 `None` 就返回 `PlanSnapshot(path=path)`（`state=off`）；
3. `may_execute(snapshot)` 见 `state == off` 返回 `True`；
4. `denial_reason(snapshot)` 见 `state == off` 返回 `""`；
5. `readonly_gate` → `ToolRegistry.plan_mode_refusal` 见到空串即放行，写/删/执行真的发生；
6. 而且**版本与会话 id 不符是静默的**（一条日志都没有），用户只看到"计划模式好像没了"。

### 修后

- 新增读侧判定 `STATE_UNREADABLE`（**不是**状态机第五态：`STATES` 仍是四态，产物里永远不写它）与
  `PlanSnapshot.damaged`（`DAMAGE_CORRUPT` / `OVERSIZE` / `VERSION` / `SESSION` / `STATE`）。
- `_read` 改成 `(产物, 读不懂的形态)`：文件不存在 → `(None, "")`；读不懂 → `(None, DAMAGE_*)`。
  **两件事实分开返回**是这次修复的结构核心。
- 每一种形态留一条 WARNING（每种形态每份产物一次，`_warn_once`；第 2 次起降 debug，拒绝照旧发生）。
  版本日志写"读到 X / 本模块写的是 1"；会话日志只说"对不上"，**不抄别人的会话 id**。
- `may_execute`：`damaged` 非空一律 `False`（`off` 的语义是"用户没开计划模式"，与"不知道"不是一件事）。
- `denial_reason`：`damaged` 非空给出专用句子——
  「这份计划取不出来（版本对不上）：fs_write 这次没有执行，一个字节都没动——先退出或重进计划模式（/plan）重新写一份，再来动手。」
- `state_of`：读不懂时返回 `STATE_UNREADABLE` 而不是 `off`，所以每一个问"计划模式开着吗"的调用方都看得见。
- 默认引擎（Rust）那条闸也一起关：`harness_lane._payload_extra` 的只读声明加入
  `STATE_UNREADABLE`。产品侧的 `plan_mode_refusal` 到不了 Rust 进程，不声明就等于按"没开"放行。
- **修复路径必须留着**：写侧 `_machine_state(snapshot)` 把坏产物当 `off`，所以 `/plan` 重进、
  提交、作废这些**用户显式动作**仍能落地一次合法产物；读侧读到的又是合法产物，闸门照旧。
  面板 `/plan` 在 `STATE_UNREADABLE` 上走"进入"（`leave` 在一份坏文件上只会说"退出了"却什么都没变，
  用户会以为闸门已经放开）。

---

## 二、② 派发：拿不到接线不许换引擎

### 修前链路

1. `harness_lane.lane_for` 里 `try: HarnessLane(panel) except Exception: return None`；
2. `dispatch_lane_for(panel)` 把"引擎开着"和"构造失败"都返回 `None`；
3. `panel._send_text` 与 `plan_approval._start_approved_plan` 都以 `lane is None` 判定"该走旧引擎"；
4. 于是同一句话（或"按已批准计划开始执行"）被旧 `ChatService` 执行，界面只多一行旧引擎的普通状态。

### 修后

- 新增 `LaneUnavailable` + `_construct_lane`（**唯一**构造点）：建不出来就抛，日志 `exc_info=True`。
- `lane_for` 保留宽容契约（`None` = 不可用），供删除会话/清空/侧栏刷新等"只需要有没有"的调用方继续用。
- 新增 `send_lane(panel) -> (lane, 拒绝理由)`，三种结果分开：
  - `(lane, "")` → 走 Harness；
  - `(None, "")` → 引擎**明确关着**（`ENGINE_OFF`：设置里选的旧引擎、`DSH_PET_ASSISTANT_ENGINE=off`）。**唯一**允许回落旧引擎的情形；
  - `(None, 理由)` → 引擎开着却拿不到接线（构造异常 / 面板已收口）：这一轮不派发。
- 句子只说事实与下一步（状态行是唯一落点）：`LANE_UNAVAILABLE_TEXT` / `LANE_CLOSED_TEXT`。
- 落点两处：
  - `panel._send_text`：拒绝时 `_set_state(..., kind=STATE_FAILED)` + `_stash_draft()` + `return False`
    （`return False` 让队列把这一条**原样放回队首**，不丢消息）；
  - `plan_approval._start_approved_plan`：批准照常落盘，派发拒绝；`_approved_plan_turn` **不记**，
    所以这不是"已派发"，用户再发一句仍能继续。

---

## 三、修改文件说明

只改了 `P` 树内文件；未提交、未推送。

| 文件 | 改了什么 | 为什么 | 行数 |
|---|---|---|---|
| `pet/assistant/plan_mode.py` | 读侧判定 `STATE_UNREADABLE` / `DAMAGE_*` / `PlanSnapshot.damaged`；`_read` 返回 `(产物, 形态)`；`_warn_once`；`may_execute` / `denial_reason` / `state_of` / `snapshot` / `gate_snapshot` 按新事实判；`_machine_state` 供写侧；模块 docstring 第 3 条与 `VERSION` 注释按新行为改写；`__all__` 补新常量 | ① | 1137 → 1271（**+134**） |
| `pet/assistant/harness_lane.py` | `LaneUnavailable`、`_construct_lane`、`send_lane`、`LANE_UNAVAILABLE_TEXT` / `LANE_CLOSED_TEXT`；`lane_for` docstring 讲清"没有 lane 有两种意思"；`_payload_extra` 的只读声明加入 `STATE_UNREADABLE` | ②、①（默认引擎那一层） | 本批**估算 +78**（该文件同时被并行批次在改，`git diff --numstat` 混了两批，**没有可信的净增行数**，见 §六） |
| `pet/assistant/panel.py` | `_send_text` 改用 `send_lane` 并在拒绝时可见失败；`toggle_plan_mode` 把 `STATE_UNREADABLE` 也走"进入"（修复路径） | ②、① | 7977 → 7989（**+12**），预算 8102，余量 113 |
| `pet/assistant/plan_approval.py` | `_start_approved_plan` 改用 `send_lane`，拒绝时落状态行并返回 `(False, 理由)`，不再走 `_dispatch_legacy_approved_plan` | ②（批准执行不双发） | 现 200 行，本批 **+7**（新增分支 + 注释）；该文件在本树是并行批次的**未跟踪**文件，我只动了这一段 |
| `tests/test_assistant_fail_closed_dispatch.py` | **新增** 6 条：构造失败中止派发、`lane_for` 宽容 vs `send_lane` 报因、明确关闭仍走旧引擎、批准只派发一次、构造失败一次都不派发、坏产物仍向引擎声明只读 | ①② | 新增 222 行（7 条用例） |
| `tests/test_assistant_plan_mode.py` | 旧用例 `test_corrupt_or_oversize_artifact_degrades_to_off`（钉住的正是缺陷本身）改为 `test_a_corrupt_or_foreign_artifact_is_unreadable_not_off`：五种形态逐一断言 `STATE_UNREADABLE` + `may_execute False` + 有拒绝句 + WARNING，并断言重进计划模式能修好 | ① | +39 / −5 |
| `tests/test_agent_tools_plan_mode.py` | **新增** `test_a_corrupt_artifact_blocks_the_write_instead_of_unlocking_it`：走真实 `ToolRegistry`，坏文件（损坏/版本/会话）下 `fs_write` 被拒且**没落盘**，`fs_read` 照常 | ① | +42 |

---

## 四、实机运行记录（验证命令 + 真实输出）

### 4.1 先红：新守卫在旧行为下必须是红的

临时把两处旧行为放回（`panel` 用 `dispatch_lane_for`；`plan_mode._read` 把读不懂当没有文件），跑新守卫：

```
FAILED tests/test_assistant_fail_closed_dispatch.py::test_a_broken_lane_aborts_the_send_and_says_so
FAILED tests/test_assistant_fail_closed_dispatch.py::test_an_unreadable_plan_is_still_declared_readonly_to_the_engine
FAILED tests/test_agent_tools_plan_mode.py::test_a_corrupt_artifact_blocks_the_write_instead_of_unlocking_it
FAILED tests/test_assistant_plan_mode.py::test_a_corrupt_or_foreign_artifact_is_unreadable_not_off
4 failed, 4 passed
```

红的那条断言就是缺陷本身：

```
assert service.sent == [], "构造失败时旧引擎仍然收到了这一次发送"
assert snap.state == pm.STATE_UNREADABLE, "corrupt: 'off'"
```

恢复后（文件校验和与修改后一致）：

```
8 passed in 21.13s
```

### 4.2 绿

```
tests/test_assistant_fail_closed_dispatch.py                                       7 passed
tests/test_assistant_plan_mode.py + tests/test_agent_tools_plan_mode.py           59 passed
tests/test_assistant_harness_plan_mode.py + _plan_card.py + _plan_approval.py
  + _plan_context.py + 上面两个                                 首跑 89 passed / 2 failed
  （其中 1 条是环境里的孤儿 harness 抢占命名管道，清掉后转绿；余下 1 条是**既有失败**，见 §六）
tests/test_assistant_panel.py + test_assistant_settings_engine.py
  + test_harness_lane_send_text_callers.py + test_assistant_harness_lifecycle_close.py
                                                                               226 passed in 527.07s
tests/test_assistant_harness_panel.py + _harness_attachments.py
  + _close_confirm_prepare_barrier.py + _harness_execution_rewind.py             36 passed in 80.49s
tests/test_architecture.py -k "line_budget or budget"                            3 passed
tests/test_assistant_harness_plan_mode_e2e.py + test_assistant_harness_wiring.py  28 passed in 46.26s
（真 `pet-harness` 进程：默认引擎的只读声明与派发路径都在这两条里跑）
tests/test_assistant_guards.py + _no_modal_surfaces.py + _terminal_codes.py      219 passed in 100.03s
```

`ruff`：

```
python -m ruff check pet/assistant/plan_mode.py pet/assistant/harness_lane.py \
  pet/assistant/panel.py pet/assistant/plan_approval.py \
  tests/test_assistant_fail_closed_dispatch.py tests/test_assistant_plan_mode.py \
  tests/test_agent_tools_plan_mode.py
All checks passed!
```

结构行预算：`pet/assistant/panel.py` 实测 **7989 / 8102**（余量 113），`plan_mode.py` 无预算。

### 4.3 覆盖到的五个场景（用户点名的）

| 场景 | 用例 | 判据 |
|---|---|---|
| 损坏的计划 | `test_a_corrupt_or_foreign_artifact_is_unreadable_not_off`、`test_a_corrupt_artifact_blocks_the_write_instead_of_unlocking_it` | `state=unreadable`、`may_execute False`、`fs_write` 被拒且文件不存在 |
| 版本不符 | 同上（`DAMAGE_VERSION` 分支 + `"版本不认识" in caplog`） | 同上 + WARNING 留痕 |
| 构造失败 | `test_a_broken_lane_aborts_the_send_and_says_so`、`test_an_approved_plan_is_not_dispatched_at_all_when_the_lane_cannot_be_built` | 旧引擎 `service.sent == []`；状态行 == `LANE_UNAVAILABLE_TEXT`；`kind="failed"`；草稿仍在输入框；无用户气泡 |
| 明确关闭 | `test_the_old_engine_is_only_used_when_it_is_explicitly_selected` | `send_lane == (None, "")` 且旧引擎**确实**收到这一句 |
| 批准执行不双发 | `test_an_approved_plan_dispatches_exactly_once` | `lane.sent` 恰好 1 次、带 `approved_plan`、第二次调用返回「这一份计划已经在执行了」、`service.sent == []` |
| 修得回来 | `test_slash_plan_repairs_an_unreadable_artifact` | `/plan` 一次就把坏产物换成合法产物，`plan_state()` 回到 `planning` |

**实机边界（如实写）**：上表全部在本机 Windows、真实文件与真 `pet-harness.exe` 进程上跑过；
面板侧是 offscreen 下的真 Qt 控件，**没有真实桌面点击、没有截图**。用户可见行为（状态行措辞、
草稿仍在输入框）由控件断言钉住，不是人眼验收。

---

## 五、性能分析（实测，非形容词）

环境：Windows，`QT_QPA_PLATFORM=offscreen`，本机同时有**其他测试套件在跑**（见 §六），所以绝对值偏慢；
下表是**同一进程内交错 A/B**（修前形态 vs 修后实现）的中位数，样本 3000。

| 路径 | 修前 | 修后 | 差 |
|---|---:|---:|---:|
| `gate_snapshot`（健康产物，闸门每次执行侧工具调用都问） | 351.2 µs | 352.2 µs | **+1.0 µs（+0.3%）** |
| `dispatch_lane_for`（已缓存 lane） | 0.90 µs | — | — |
| `send_lane`（已缓存 lane） | — | 0.90 µs | **+0.00 µs** |

- 稳态开销：健康路径**零新增系统调用**（`stat` + 读 + 解析的次序与修前一致，新增的只是同一次解析里的
  两次字符串/成员比较，落在噪声内）。`send_lane` 与 `dispatch_lane_for` 同形（一次 config 读 + 一次属性读）。
- 新增路径只在两种触发下付钱，都不在热路径上：
  - 坏产物：多一次 `_warn_once` 查表（首次一条 WARNING，之后 debug）+ 同一个 `PlanSnapshot` 构造；
  - 构造失败：一次**每个发送一次**的异常构造（本来就是失败路径），加上一条 `log.warning(exc_info=True)`。
- 无新线程、无新定时器、无网络、无磁盘写入；`_WARNED` 是进程级有界 dict（≤64 键，满则清空）。

---

## 六、本树的并行写入与**非本批**的失败（必须知道的事实）

1. **另一条工作流正在同一个工作树上写文件**（本次作业期间观测到
   `pet/assistant/harness_context.py`、`harness_attachments.py`、`harness_session.py`、
   `pet/harness_client/client.py`、`task_tree.py`、`goal_autocontinue.py` 等在 08:22–08:50 之间被改动，
   且本机同时有 `scripts/ci_shards.py` 与多个 pytest 进程在跑）。
   因此：
   - `harness_lane.py` 的 `git diff --numstat` 混了并行批次约百行在途改动，**不能用它核本批行数**；
   - 我在 08:34 备份、08:41 还原过 `harness_lane.py` / `panel.py` 各一次（备份拍于我自己的修改之后，
     校验和已核对一致）。**如果并行批次恰在 08:34–08:41 之间写过这两个文件，那次还原会覆盖它**——
     请按 `git diff` 复核这两处；
   - `plan_approval.py` 在本树是**未跟踪**文件（并行批次的产物），我只改了 `_start_approved_plan` 里的判据。
2. `tests/test_assistant_harness_plan_approval.py::test_awaiting_plan_update_changes_the_version_that_can_be_approved`
   **在本树是既有失败**，与本批无关：把本批四处产品改动全部临时还原后，它**同一条断言、同一种差异**
   （`revision 1 != 2`）照样红。它是一个真 `pet-harness` 端到端用例。
3. 同文件另一条 `test_approved_execution_is_recorded_on_the_planning_branch` 曾因环境里的**孤儿**
   `pet-harness.exe`（pid 40932：release 构建、`--root %TEMP%\tmp4k_8gda9\...`、workspace = Desktop、
   父进程已死；来自另一棵树的一次早期探针）抢占全局 `profile:local` 命名管道而失败
   （`HarnessInstanceMismatch`）。清掉该孤儿进程后它转绿。**任何在这台机器上跑真引擎用例的人都会撞到这件事**，
   所以记在这里。

---

## 七、边界与有意不做（连同理由）

1. **闸门函数自己抛异常仍然 fail-open**（`pet/chat/agent_tools.plan_mode_refusal`，用例
   `test_a_broken_gate_fails_open` 钉着）。理由：那是"引导层坏了"，不是"产物读不懂"；改成 fail-closed
   会让一次读盘异常把用户彻底锁死，而它不属于本批点名的断链。坏文件现在**不再**走这条异常路。
2. **读不懂时态标是收起的**（`plan_card.badge_text` 对未知状态返回空串），所以用户不会看到一枚
   "计划文件读不懂"的徽标。理由：徽标的词表是状态机的四态，为它加第五个词就是给状态机加第五态；
   这次的一致性落在 `/plan` 那一句（"上一份计划产物读不懂（版本或会话对不上），已按新计划重开。"）
   与工具拒绝句上。**这是下一个可做的改进**（给读侧判定单独一枚提示，不动状态机）。
3. **拒绝码沿用 `plan_mode_readonly`**，所以步骤行上那句兜底文案仍是「计划模式里批准前不动手」，
   不会显示"文件读不懂"。理由：新增一个原因码要同时改 `agent_progress.DENIED_CODES`/`DENIED_TEXT`、
   `terminal_reason.TOOL_DENIED_CODES` 以及它们之间的守卫测试，跨到核心层；模型看到的拒绝正文
   （`ToolOutcome.text`）已经是那句指名原因的完整句子。**这是下一个可做的改进**。
4. **读不懂时不注入计划说明**：`render_for_prompt` / `harness_instruction` 对未知状态返回空串，
   所以这一轮模型只会拿到"被拒"的事实和那句拒绝正文，不会拿到"规划中该怎么做"的说明。
   理由：说明段是**状态**的措辞（四态各一段），为"不知道"编一段说明就是替用户猜。
   后果可接受：工具被拒、理由里写清"先退出或重进计划模式"，模型据此回报用户。
5. `_payload_extra` 里 `except Exception` 仍按"本轮不声明"（旧行为）。理由：`panel.plan_state()` 自己
   已经把异常吞成 `off`，这里的 except 是二道保险；把它也改成声明只读，会让任何一次读数抖动变成
   "所有写都被拒"。坏产物现在走的是正常返回值，不经过这里。

---

## 八、整洁自检

- **合并了重复实现**：`plan_mode` 里"读 → 判 state/status"原本有两条路径（`_read`+`_summary` 与
  `snapshot` 各自的判定），现在 `_summary` 直接返回 `PlanSnapshot`，`state_of`/`gate_snapshot` 都从它取；
  读与判只有一处。
- **单一构造点**：`harness_lane._construct_lane` 是该文件里唯一 `HarnessLane(panel)` 的地方，
  `lane_for`/`send_lane` 只决定"失败算什么"，不再各写一遍 try/except。
- **常量收敛**：`DAMAGE_TEXT` 是"读不懂"的措辞唯一出处（日志与拒绝句共用）；
  `LANE_UNAVAILABLE_TEXT` / `LANE_CLOSED_TEXT` 是派发拒绝句的唯一出处。
- **删掉/改正了开始说谎的注释**：`VERSION` 上"fail-soft → 当成 off"、模块 docstring 第 3 条
  "闸门坏掉时放行"（现在区分"函数抛异常"与"产物读不懂"）、`lane_for` 的"引擎关着时 None"。
- **保留的（看到了但**不**动）**：`agent_tools.plan_mode_refusal` 的 fail-open、`plan_card` 的徽标词表、
  `_DENIAL` 的三句模板——三者都属"另一层的既定决策"，理由写在 §七，不为凑整齐而改。

---

## 九、复验命令（逐条可重跑）

```bash
# 本批的守卫（7 条）
QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_fail_closed_dispatch.py -q

# ① 计划模式内核 + 工具闸
QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_plan_mode.py     tests/test_agent_tools_plan_mode.py -q

# ② 派发 / 面板 / 引擎开关 / 计划卡
QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_panel.py     tests/test_assistant_settings_engine.py tests/test_harness_lane_send_text_callers.py     tests/test_assistant_harness_lifecycle_close.py tests/test_assistant_harness_panel.py     tests/test_assistant_harness_attachments.py     tests/test_assistant_close_confirm_prepare_barrier.py     tests/test_assistant_harness_execution_rewind.py -q

# 真 pet-harness（默认引擎的只读声明 + 派发）
QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_harness_plan_mode_e2e.py     tests/test_assistant_harness_wiring.py -q

# 静态
python -m ruff check pet/assistant/plan_mode.py pet/assistant/harness_lane.py     pet/assistant/panel.py pet/assistant/plan_approval.py     tests/test_assistant_fail_closed_dispatch.py tests/test_assistant_plan_mode.py     tests/test_agent_tools_plan_mode.py
QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py -q -k "line_budget or budget"
```

---

# 收口第二轮（2026-12-10 09:00–10:10）

## 十、① `test_awaiting_plan_update_changes_the_version_that_can_be_approved`

### 现在的真实缺陷（不是"与本批无关"）

终态到达时，`HarnessLane._adopt_harness_plan` 用"分支里最新那条 `plan.update` 的
`turn_id` 是不是本轮"来判"这是不是本轮的计划"。**终态先到、投影还没把本轮的
`plan.update` 折进来**时，最新那份仍是上一轮的 ⇒ 判据不成立 ⇒ **直接 `return`**：

* 卡上停在上一版（`revision 1`、`steps V1`），而模型和用户都以为改好了；
* "修订后那一版才是可批准的那一版"正是从这个缺口掉出去的 —— 这就是那条用例的
  `revision 1 != 2`。

修前 4/4 红（08:33–08:47），期间并行批次正在改 `pet/assistant/harness_session.py`
（mtime 08:47:19）——**触发者是那次半落地的改动**（终态与 `plan.update` 的折入次序），
但**把这个瞬时次序放大成永久错版本的，是 adopt 里的静默跳过**。跳过不报、不重读、
不留下任何事实，所以它只在别人的改动恢复后"看起来好了"，缺陷本身一直都在。

### 修法（`pet/assistant/harness_lane.py`）

* `_adopt_harness_plan(turn_id, *, _retry=True)`：本轮的计划还不在投影里时**排一拍
  零延时重读**（`QTimer.singleShot(0, panel, ...)`，一次，不是轮询）——终态那一拍剩下
  的 `changed` 帧正是在同一个事件循环里被折进投影的；
* 重读还不是本轮 ⇒ `_plan_not_this_turn` 留一条 WARNING 并挂常显问题行
  `PROBLEM_PLAN_ADOPT`（"这一轮的计划没能上卡"）——**可见的失败，不是沉默**；
* 关窗/已收口不排重读；`turn_id` 为空的老调用点（`tests/test_assistant_harness_plan_card.py`
  的三条、`test_assistant_plan_limits.py`）行为逐字不变。

### 证据

先红（把 adopt 的静默 `return` 放回去，`tests/test_assistant_harness_plan_card.py`）：

```
FAILED ...::test_a_terminal_that_arrives_before_the_turns_plan_is_reread_once
FAILED ...::test_a_plan_that_never_belongs_to_the_turn_is_named_not_dropped_silently
2 failed, 4 passed
```

恢复后同一文件 **18 passed**；`test_assistant_harness_plan_approval.py` 连跑 **3 轮 × 2 条全绿**
（含本批关心的 `test_awaiting_plan_update_changes_the_version_that_can_be_approved`）。

新增三条用例（`tests/test_assistant_harness_plan_card.py`）：

| 用例 | 钉住什么 |
|---|---|
| `test_a_terminal_that_arrives_before_the_turns_plan_is_reread_once` | 第一拍读到上一轮 → 不采纳、不连读；下一拍重读 → 采纳本轮、`revision 1`、无问题行 |
| `test_a_plan_that_never_belongs_to_the_turn_is_named_not_dropped_silently` | 重读**只一次**（不是轮询）；仍不是本轮 ⇒ WARNING + 常显问题行 |
| `test_the_turns_own_plan_is_adopted_without_a_reread` | 健康路径只读一次（没有多付一拍） |

## 十一、② 08:34–08:41 还原的逐段自审

方法（三条互相独立的证据）：

1. **写入者时间线**：`panel.py` / `harness_lane.py` 的 mtime 停在 08:41:50/08:41:51
   （我的还原），此后**没有任何写者**碰过这两个文件（并行批次后续改的是
   `harness_session.py` 08:47、`task_tree_view.py` 08:49、`goal_autocontinue.py` 08:50）。
   也就是说"08:34 备份 → 08:41 还原"的窗口是唯一风险段。
2. **符号矩阵**（三个被点名的面，逐个 `grep`，全部在位）：
   * 计划批准执行：`_pending_plan_start`（panel:778）→ `_drop_pending_plan_start`
     （plan_approval:121，调用点 panel:6483 / 6861、harness_lane:3001 / 4353）→
     `_start_pending_plan`（plan_approval:169）→ `_set_busy(False)` 的
     `QTimer.singleShot(0, self, self._start_pending_plan)`（panel:3722）；
   * 停止清槽位：`stop_message` → `_drop_pending_plan_start` + `lane.cancel()`；
     `_on_stopped` → 同一处清槽位；`lane.cancel` 只有"引擎受理了"才清（plan_approval:181 的版本复核仍在）；
   * 目标续作：`goal_continue.submit`（panel:1232–1239）、`goal_autocontinue.reconsider/user_message/user_stop`（panel:3176/5617/6478）、
     收口那一拍的 `goal_conversation_card.refresh()`（panel:3689–3691）。
3. **并行批次自己的用例**（他们写的、针对这些面的）：`test_assistant_plan_pending_stop.py`（4）、
   `test_assistant_harness_plan_approval.py`（2）、`test_assistant_goal_*.py`（10 文件）、
   `test_goal_records_product_regressions.py` —— 全绿（数字见 §十二）。

### 审出的两处真问题（已处理）

**(a) `_set_busy` 里同一次收口刷了两次目标条（合并残留）**

```
panel.py:3689   card = getattr(self, "goal_conversation_card", None)
panel.py:3690   if changed and not self._busy and card is not None: card.refresh()   # 旧块（带"usage=2"理由）
panel.py:3698   if changed and not self._busy: self.goal_conversation_card.refresh() # 新块（W9-UX/K6B2/A6/P1-2/P0-3）
```

同一次 `busy → False` 排队两次重读：多一次 `goal.list`、卡片的置灰窗口翻倍。
删掉后一块那一行（保留带理由的前一块），`tests/test_assistant_goal_conversation.py::
test_real_panel_refreshes_on_open_session_switch_and_turn_end` 断言的
`["goal.list"] * 4` 才与实现一致。

**(b) 目标卡的"被动重读"与"动作在飞"共用 `_busy`，收口那一拍会把「签认」吞掉**

实测（`test_submit_review_waits_for_the_person_instead_of_buying_another_turn`，
逐帧 dump）：

```
--- before pump: enabled=False busy=False loading=False timer=True pending=False panel_busy=False
--- after  pump: enabled=True  busy=False loading=False timer=False pending=False panel_busy=False
```

即：收口那一拍排队了一次重读（设计如此，卡片置灰），下一次事件循环就恢复可用；
而用例在"标签已经出现、重读还没落"的那一拍去点，于是 `_button(...)` 拿到的是禁用态的按钮。
这是**用例的同步缺口**，不是产品不响应：产品在重读落盘后立刻可用。

处理：
* 我先改过产品（`refresh()` 不置灰、`_dispatch` 不吞点击），被他们两条**既有契约**用例当场否掉
  —— `assert not widget.isEnabled(), "刷新已排队时不能把会被拒绝的目标按钮显示为可用"`
  与双击用例的 `assert not button.isEnabled(), "第一次点完「继续」必须立刻失效"`。
  **已完整回退**，`refresh()` 恢复"排队即置灰"，`_dispatch` 恢复 `_refresh_timer.isActive()` 闸。
* 只在用例侧补同步：点击前 `_pump(lambda: card.isEnabled(), 10)`（**没有弱化任何断言**）。

三条争议用例连跑 3 轮 **3 passed ×3**；`test_assistant_goal_visibility_queue.py::
test_a_stale_basis_is_retried_from_the_goals_own_settled_turn`（首轮红过一次）单跑与整族均绿。

> 并行批次正在同一时刻改 `goal_conversation_card.py`（09:29 已出现他们自己的
> `_loading` / `_run(passive=True)` / `_apply_loaded` 被动重读拆分）。本批**没有**保留
> 任何针对该文件的语义改动，只留了对 `tests/test_assistant_goal_autocontinue.py` 的那一行
> 同步；若他们重写该用例，请把这一行同步带过去。

## 十二、本轮验证（全部为本机实跑，命令见下）

| 组 | 文件 | 结果 |
|---|---|---|
| goal + stop | `test_assistant_goal_autocontinue/card_regressions/continue_window/conversation/page/rubric_write/start/visibility_queue/waiting_review` + `test_goal_records_product_regressions` + `test_assistant_plan_pending_stop`（11 文件） | **188 passed / 206.89s** |
| plan | `plan_mode`、`agent_tools_plan_mode`、`fail_closed_dispatch`、`harness_plan_mode`、`harness_plan_card`、`harness_plan_approval`、`harness_plan_context`、`plan_pending_stop`、`p0_plan_execute`、`plan_limits`、`plan`、`plan_ui`、`plan_view`、`plan_anchor`、`plan_anchor_notewiring`（15 文件，含真 `pet-harness` 的 `plan_approval`） | **216 passed / 67.36s** |
| panel | `assistant_panel`、`settings_engine`、`harness_lane_send_text_callers`、`harness_lifecycle_close`、`harness_panel`、`harness_attachments`、`close_confirm_prepare_barrier`、`harness_execution_rewind`（8 文件） | **262 passed / 334.32s** |
| 真引擎 | `harness_plan_mode_e2e` + `harness_wiring` | **28 passed / 31.18s** |
| 单点复跑 | 三条争议用例（签认 / 双击继续 / 收口刷新计数）×3 | **3 passed ×3** |

```
python -m ruff check pet/assistant/plan_mode.py pet/assistant/harness_lane.py \
  pet/assistant/panel.py pet/assistant/plan_approval.py \
  pet/assistant/goal_conversation_card.py \
  tests/test_assistant_fail_closed_dispatch.py tests/test_assistant_plan_mode.py \
  tests/test_agent_tools_plan_mode.py tests/test_assistant_harness_plan_card.py \
  tests/test_assistant_goal_autocontinue.py
All checks passed!
```

行数：`panel.py` 7998（预算 8102）、`harness_lane.py` 4672、`plan_mode.py` 1271。

### 仍未验/仍需人复核的

1. `harness_lane.py` / `panel.py` 在 08:34–08:41 之间是否被并行批次写过，**无法用文件系统证明**（mtime 被我的还原覆盖）；
   本轮的替代证据是 §十一 的符号矩阵 + 他们自己的 188/262 条用例全绿。若两批最终要合并，请以
   `git diff` 的语义复核 `_set_busy`、`on_terminal`、`_adopt_harness_plan` 三处。
2. 我在 `tests/test_assistant_goal_autocontinue.py` 补的那一行同步（点击前等卡片可用）属于并行批次的文件，
   若他们重写该用例需要带上，否则那条用例会回到 50% 的时序摇摆（不是产品缺陷）。
3. `goal_conversation_card.py` 由并行批次在 09:29–09:37 之间重写（他们自己的 `_loading` 被动重读拆分）。
   本批**没有**保留任何针对它的语义改动；我一度改过 `refresh()`/`_dispatch`，被他们两条契约用例当场否掉后已完整回退。

---

# 收口第三轮（2026-12-10 独立复验的 5 项）

证据目录：`D:/dsh-pet-4.5/scratch-recover/tmp/plan-accept-ds/`（四个探针 + `panel-group-run2.txt`）。
本批 `TEMP/TMP/TMPDIR=D:/dsh-pet-4.5/scratch-recover/tmp/plan-defect-fix-ds`。
只动 `pet/assistant/harness_lane.py`、`pet/assistant/panel.py`（一处注释）、`tests/`、本文档；
**未碰** `goal_autocontinue.py` / `goal_conversation_card.py`（另一代理在施工），**未碰** H，未提交。

## 十三、F2（中）：没有 `plan.update` 的普通回合被误报"计划没能上卡"

**复现（修前，`probe_noplan.py` 连跑 3 轮，结果一致）**

```
[no-plan-at-all] state=planning problems=['harness_plan_adopt'] adopt_problem=True
[no-plan-at-all] notice='这一轮的计划没能上卡。'
[previous-turn-plan] state=planning problems=['harness_plan_adopt'] adopt_problem=True
LOG WARNING 本轮的计划稿没进投影（本轮 turn-9 / 最新是 （没有计划）），这一轮的计划没有上卡
LOG WARNING 本轮的计划稿没进投影（本轮 turn-9 / 最新是 turn-1），这一轮的计划没有上卡
```

根因：adopt 只拿"分支里最新一份计划的 `turn_id`"跟本轮比，**没有问过"本轮到底写没写计划"**，
于是"本轮没写"和"本轮写了但投影没认领"共用同一条报警路径。

**修法**

* `harness_lane.py:3081` 新增 `_turn_wrote_plan(view)`：只看终态的事实——本轮展示窗口里
  有没有**本轮**的 `plan.update` 工具行（`ToolRow.tool_name == PLAN_TOOL`，行上没写回合 id 时
  按"无法排除"处理）。这是"要不要采纳、丢了要不要报"的唯一证据。
* `harness_lane.py:3072` 终态把这个事实交给采纳：`expects_plan=self._turn_wrote_plan(view)`。
* `harness_lane.py:3102` `_adopt_harness_plan(..., expects_plan: bool = False)`：
  `False`（本轮没写）→ **不重读、不报警、不挂问题行**；`True`（写了但投影还没认领）→
  重读一拍，仍认不出才 WARNING + 常显问题行。
* 采纳一旦开始（`adopting`，`:3127/:3148`），任何失败照旧上报——状态机拒收（例如凭据步骤）
  是已经发生的事实，不受 `expects_plan` 影响（`tests/test_assistant_plan_limits.py` 的第二半就钉这一条）。

**修后**（`probe_noplan.py` ×3）：`problems=[]`、`notice=''`、**没有任何 WARNING**；
`probe_visible_notice.py` 里那条属于本项的假提示消失（该探针另见 §十七 的说明）。

**红/绿**：把 `_plan_not_this_turn` 的 `expects_plan is False` 早退删掉 →
`test_a_turn_without_a_plan_update_is_silent` 红（`1 failed, 10 passed`），恢复后全绿；
真实丢失仍可见：`test_a_plan_the_projection_never_claimed_is_still_named`（WARNING + 问题行）。
新增证据边界用例：`_turn_wrote_plan` 四种行 × `on_terminal` 真的把 `expects_plan=True` 交进去。

## 十四、F3（低）：`close()` 前排进的那一拍重读仍会执行

**复现（修前，`probe_close_reread.py`）**

```
scheduled reads: 1 problems: []
lane._closed: True ...
reads after pump: 2
problems after pump: ['harness_plan_adopt']
PROBLEM_PLAN_ADOPT present: True
LOG WARNING 本轮的计划稿没进投影 ...
```

根因：`_closed` 只在**排新重读**时判过，入口没判——close 之前排进去的那一拍照跑，还写了假问题行。

**修法**：`harness_lane.py:3129` 入口第一句 `if getattr(self, "_closed", False): return`，
`_plan_not_this_turn` 同样先判（`:3174`）。排队回执与"不再排新的"两条都成立。

**修后**（×3）：`reads after pump: 1`、`problems=[]`、无 WARNING。
**红/绿**：删掉入口 guard → `test_a_reread_queued_before_close_does_nothing` 红（`2 = len([1,1])`），恢复后绿。
（该探针用默认 `expects_plan=False` 调用，修后本来就不会排队；真正"排进去再关"的情形由新用例
`expects_plan=True` + `lane.close()` + pump 钉住。）

## 十五、F4（低）：校验移出 `try`，异常会打断 `on_terminal` 尾部

**修法**：把 `_closed` / `_current_session_id()` / `plan_state()` / `plan_snapshot()` 全部收回
`try`（`harness_lane.py:3125` 起，入口 guard 在 `:3129`），`except` 记 WARNING，**只在有证据或已开始采纳时**才挂问题行
（不吞异常、也不掩盖真实计划失败）。

**红/绿**：把校验挪回 `try` 外 → 两条用例红
（`test_adoption_never_raises_even_when_the_panel_cannot_answer`、
`test_the_terminal_tail_still_runs_when_adoption_cannot_read_state`，`2 failed, 9 passed`）；
恢复后绿。后者用真面板 + 真 `on_terminal` 证明：`plan_state` 抛异常时
`goal_autocontinue.terminal` 仍然被调用（终态收口保证回来了）。

`probe_deleted_panel.py` ×3：`no exception escaped`、`reads after delete+pump = 1`。

## 十六、F5（整洁）：注释指向不存在/方向相反的代码

* `panel.py:3686-3688`：原文说"上面那条 `if changed and not self._busy` 会把它跳过"，但那条
  分支在**下面**（队列/计划那一块），上面没有它。改成按当前事实叙述：终态那一拍 `_busy` 还是
  True，任何"忙时不刷"的判据都会跳过目标条，所以在这一拍（`busy → False`）补一次；并点明
  下面那块处理的是队列/计划刷新，不是这条。
* `tests/test_assistant_goal_conversation.py:501-502`：同一处方向的错误（"上面那条…会跳过目标条"），
  改成"任何『忙时不刷』的判据都会跳过"。**只改注释**，不动另一代理正在改的产品逻辑。

## 十七、F6（整洁）：`dispatch_lane_for` 与 `lane_for`/`send_lane` 的两个名字

**先 grep**（全仓 `*.py`，排除 `__pycache__`）：

| 位置 | 引用 |
|---|---|
| `harness_lane.py:1107` | 定义（`engine off ? None : lane_for(panel)`） |
| `panel.py:4395/4438/5162/7834/7941` | 5 处调用（删会话×2、重试、清空、/clear 预检） |
| `tests/test_assistant_settings_engine.py:554-569` | 3 处断言 |
| `tests/test_assistant_fail_closed_dispatch.py:91` | 1 处断言 |
| 其它 | **无**（无 crate/JS/外部调用面） |

判断：它是 `send_lane(panel)[0]` 的**纯投影**（构造/开关判据完全同源），引用面在仓内且只有 8 处 →
**收敛为一个名字**：删掉 `dispatch_lane_for`，5 个调用点改 `send_lane(self)[0]`，
两处测试改断言 `send_lane(...)`（`(None, "")` = 引擎明确关着；`(lane, "")` = 走 Harness）。
`lane_for` 保留它的**不同**契约（只看"有没有"，不看引擎开关），
`tests/test_assistant_settings_engine.py::test_disabling_the_engine_bypasses_an_existing_lane_for_the_next_send`
把这两者一起钉住（关引擎后 `send_lane → (None, "")` 而 `lane_for` 仍返回缓存的那条）。
`test_harness_lane_send_text_callers.py`（派发调用面守卫）全绿。

## 十八、本轮数字

| 组 | 结果 |
|---|---|
| plan 15 文件 | **223 passed / 57.23s** |
| goal + stop 11 文件 | **193 passed / 155.40s** |
| panel 8 文件 | **262 passed / 159.82s** |
| 真引擎 e2e + wiring | **28 passed / 20.71s** |
| `ruff check pet tests`（全仓） | **All checks passed** |

探针（各 3 轮，全部是本机实跑；`TEMP/TMP/TMPDIR` 指向 `plan-defect-fix-ds`）：

| 探针 | 修前 | 修后 ×3 |
|---|---|---|
| `probe_noplan.py` | 两种场景都 `problems=['harness_plan_adopt']` + 两条 WARNING | `problems=[]`、`notice=''`、**无 WARNING** |
| `probe_close_reread.py` | `reads after pump: 2`、`PROBLEM_PLAN_ADOPT present: True` | `reads after pump: 1`、`problems=[]` |
| `probe_deleted_panel.py` | — | `no exception escaped`、`reads after delete+pump = 1`（×3） |
| `probe_visible_notice.py` | 可见行写着「这一轮的计划没能上卡。」 | 该行消失（该探针仍会显示 `harness_background_refresh`，见下） |

> `probe_visible_notice.py` 现在显示的那条是「后台服务状态未更新…」：它是该探针**没有引擎连接**
> 时 `refresh_background_services` 的真实结论，与本批无关（对照实验：同样引擎关闭、**完全不调
> adopt** 的面板，show 之后同样有且只有这一条），不是新冒出来的假提示。

## 十九、diff 自审（本轮改了什么、为什么、没动什么）

| 文件 | 改动 | 行 |
|---|---|---|
| `pet/assistant/harness_lane.py` | `on_terminal` 传终态证据；新增 `_turn_wrote_plan`；`_adopt_harness_plan` 加 `expects_plan` 与入口 `_closed`、把校验收回 `try`、`adopting` 决定失败要不要报；`_plan_not_this_turn` 按证据分三态；删除 `dispatch_lane_for` | 约 +45 / −15 |
| `pet/assistant/panel.py` | 5 处 `dispatch_lane_for(self)` → `send_lane(self)[0]`；`_set_busy` 注释按真实结构改写 | +2 / −1（净） |
| `tests/test_assistant_harness_plan_card.py` | +7 条（F2 ×2、F3 ×1、F4 ×2、终态证据 ×2）；两条既有用例补 `expects_plan=True` | +170 |
| `tests/test_assistant_settings_engine.py` | 断言从 `dispatch_lane_for` 换到 `send_lane`（语义不变：关引擎 → `(None, "")`） | 改 4 行 |
| `tests/test_assistant_fail_closed_dispatch.py` | 同上一处改名 | 改 1 行 |
| `tests/test_assistant_goal_conversation.py` | 只改注释（F5） | 改 2 行 |

**没动**：`goal_autocontinue.py`、`goal_conversation_card.py`（另一代理在施工）、H 树、
任何断言（没有为凑绿删/弱化；唯一放宽的地方是把"没证据也报警"改成"有证据才报警"，那是 F2 的要求，
并且由新增用例反向钉住"真丢失仍可见"）。

**仍有的边界**：`view.tools` 是展示窗口（最近 `MAX_TOOL_ROWS=64` 行）。一轮工具多到把
`plan.update` 挤出窗口、且投影同时丢了那份计划时，本轮会退回"静默跳过"（修前行为），不制造假警报；
该组合没有用例（要造 65 条工具行），写在 `_turn_wrote_plan` 的 docstring 里。
