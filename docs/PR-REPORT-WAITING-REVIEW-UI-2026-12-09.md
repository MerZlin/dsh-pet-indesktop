# H 的 `waiting_review` 在 P 侧接回：修前红 / 修后绿

- 施工对象：P = `D:/dsh-pet-wt-main`（产品侧 Qt 界面）。
- H = `D:/dsh-pet-4.5/worktrees/harness-4.5`，**只读、只运行**：没有改一个字节，没有
  `cargo build`，没有提交。
- P 未提交（调用方要求），未新增设置页、未新增开关、未改 IPC 协议、未新增状态。
- 环境：Windows / Python 3.13.7 / PySide6 6.11.2 / ruff 0.16.6 / `QT_QPA_PLATFORM=offscreen`。
  真引擎用例使用 H 已构建的 `target/debug/pet-harness.exe`（mtime 11:43 晚于
  `goals/fold.rs`、`goals/rpc.rs` 的 11:38，即包含 `waiting_review` 的那一版）。

> **归档（2026-12-11）**：本报告由仓库根 `WAITING-REVIEW-UI-FIX.md` 移入 `docs/`（正文无日期，
> 文件名日期取文件 mtime 2026-12-09）；索引登记见 `docs/INDEX.md`「PR 报告存档」。
> 修改文件说明见 §3，性能分析见 §7；**实机运行记录只到 offscreen + 真引擎**，缺真实桌面点击。

---

## 0. 一句话结论

引擎早就有了 `waiting_review`，产品侧三张状态映射里一张都没有它：卡片被过滤掉、用户
看不到，更签不了。本批在同一份映射里接回这一档：**待你验收**的标题与原因、默认展开的
真实签认入口、只有真实点击才发 `goal.attestManual`、签认后由引擎记 `completed`；自动
续作仍只认 `active`，没有把它当 active / paused / completed 的任何一档。

---

## 1. H 的语义（只读证据）

`crates/pet-harness/src/goals/fold.rs:696-708`（`WaitingReview` 分支）与
`crates/pet-harness/src/goals/rpc.rs:309`（签认只能落在被判过的那一回合/那棵树上）：

| `goal.update(submit_review)` 收口时 | 状态 | decision | 谁能完成 |
|---|---|---|---|
| 机器判据全过，且**没有** manual 判据 | `completed` | `complete` | 引擎 |
| 机器判据全过，只剩 manual | `waiting_review` | `ask_user` | 只有本人 `goal.attestManual` |
| 任一机器判据没过 | `active` | `continue` | 继续工作，不完成、不进验收 |
| 模型 `clear` / `pause` | `cancelled` / `paused` | — | 取消 / 暂停 ≠ 完成 |

`service.rs:292` 说明部分签认后仍留在 `waiting_review`；全部签认后写 `Completed`。
`GoalDecision::is_terminal` 把 `ask_user` 算作终态（`fold.rs:55-65`）——所以这一档天生
“停下来等人”，不是可自动续作的 active。

---

## 2. 修前缺口（为什么用户看不到 / 签不了）

1. **卡片根本不上屏。** `goal_conversation.RESUMABLE_STATUSES` 只有
   `{active, paused, waiting_user, blocked}`，`GoalConversation.cards()` 用它过滤列表；
   `waiting_review` 被静默丢掉。真引擎 e2e 在旧映射下实测 `_labels(panel) == []`
   （见 §4.2）。
2. **状态会印成英文。** `goal_page.STATUS_LABELS` 与
   `goal_conversation_card.STATUS_TITLES` 都没有这一档，兜底会原样印 `waiting_review`。
3. **原因句不准确。** 引擎的 `nextAction` 是
   `manual acceptance requires an explicit user attestation; work submitted for review`；
   旧的片段表只命中前半句，卡片只会说「人工核对不算机器验证。」——既没有“待你验收”，
   也没有“工作已提交验收”。
4. **提案闸会挡住签认。** `goal_attest.manual_targets` 在
   `consumedTurns > 0 && completionProposals == 0` 时加 `proposal_pending`。这个闸是给
   `waiting_user`（模型还没提完成）用的；`waiting_review` 本身就是引擎“已提交验收”，
   记录里的提案数一旦落后，就会把一个引擎点名等签认的入口拒绝掉。
5. **签认入口收在折叠区。** 判据区默认收起，签认按钮和说明框都藏在「展开判据」后面。

---

## 3. 修改文件说明（逐文件：改了什么 + 为什么）

> 说明：这个工作树在接手前已是脏工作树（`goal_page.py` / `goal_attest.py` 等有别人的
> 未提交改动），所以 `git diff --numstat` 不能归因到本批；下面按**本批实际改动的片段**
> 记账。

### 3.1 `pet/assistant/goal_conversation.py`（+15 / 改写 2 处）

- `RESUMABLE_STATUSES` 加入 `waiting_review`，并写明理由：它同样是停止态，只是停的原因
  是人还没签认；**自动续作只认 `active`，不靠这张表**（避免下一个人拿这张表去驱动续作）。
- 新增 `WAITING_REVIEW_REASON` 常量（唯一一句原因）：
  「工作已提交验收：机器判据都满足了，只剩你要核对的人工判据；你签认后目标才会完成。」
- `_project` 先判 `waiting_review` 用上面那句；`active` 清空原因、其余照旧。
- 顺手修正两处已过时的注释（“可续作那三档” → 四档；「待你核对」→「待你核对 / 待你验收」）。

### 3.2 `pet/assistant/goal_conversation_card.py`（+6 行）

- `STATUS_TITLES["waiting_review"] = "待你验收"` → 标题 `待你验收：<目标原话>`。
- `_GoalRow` 对 `waiting_review` **默认展开判据区**：签认入口就在里面，收着等于让人先猜
  哪个按钮（展开状态仍是用户可切的，`_render` 也会保留用户的选择）。
- 主布局的待办行在 `waiting_review` 下写「待你验收：<判据原话>」，不再写「待你核对」。

### 3.3 `pet/assistant/goal_page.py`（+1 行）

- `STATUS_LABELS["waiting_review"] = "待你验收"`，让这张状态表继续与 Rust `GoalStatus`
  保持闭集对应（`active/paused/waiting_user/waiting_review/blocked/completed/cancelled`）。

### 3.4 `pet/assistant/goal_attest.py`（+4 行）

- 提案闸豁免 `waiting_review`：引擎已经说“工作已提交验收”，不再拿
  `completionProposals` 二次拒绝（闸仍对 `waiting_user` 生效）。
- `recorded_text` 增加 `waiting_review` 回执：部分签认后写「目标仍在等你验收其余判据。」

### 3.5 测试

- 新增 `tests/test_assistant_goal_waiting_review.py`（7 条）：投影、标题/原因措辞、
  状态表闭集、读列表/重画不代签、真实点击才发且参数正确、签认后才 completed、
  提案数落后时仍可签、自动续作不触发。
- `tests/test_assistant_goal_autocontinue.py` 新增 1 条**真引擎 e2e**：
  建目标 → 「继续」→ 续作回合写产物并 `submit_review` → 停在 `waiting_review` →
  不再买一轮 → 点「签认」→ `completed`。
- `tests/test_assistant_goal_conversation.py` 的措辞闭集、`tests/test_assistant_goal_card_regressions.py`
  的「继续按钮与提示句同进同退」两条基准用例把 `waiting_review` 纳入（防止下一轮再漂）。

### 3.6 明确没做的事

- 没有新增设置页（`settings_host.CATEGORIES` 不动），没有新增开关。
- 没有改 H，没有改 IPC 契约，没有伪造字段。
- 没有把 `waiting_review` 塞进 `active` 的自动续作判据；`goal_autocontinue` 一行没改。

---

## 4. 修前红 / 修后绿

### 4.1 修前红：新用例在实现前（当时文件名里有一条后来改名为
`test_the_status_table_stays_a_closed_set_matching_rust`）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_goal_waiting_review.py -q
FAILED tests/test_assistant_goal_waiting_review.py::test_waiting_review_is_projected_as_waiting_for_acceptance
FAILED tests/test_assistant_goal_waiting_review.py::test_the_status_label_is_the_closed_set_plus_waiting_review
FAILED tests/test_assistant_goal_waiting_review.py::test_reading_and_redrawing_never_attests_for_the_user
FAILED tests/test_assistant_goal_waiting_review.py::test_a_real_click_sends_the_attestation_and_only_then_is_the_goal_completed
FAILED tests/test_assistant_goal_waiting_review.py::test_attestation_is_still_offered_when_the_record_lags_on_completion_proposals
FAILED tests/test_assistant_goal_waiting_review.py::test_the_review_sentence_never_borrows_the_paused_or_done_words
6 failed, 1 passed in 3.91s
```

关键原文（节选）：

```
E   AssertionError: 引擎已经说「工作已提交验收」，缺提案数不是拒绝签认的理由：现在缺 ('proposal_pending',)
E       IndexError: tuple index out of range        # cards() 过滤掉了 waiting_review，一条都不剩
```

唯一通过的那条是自动续作守护用例（§5.4），它在修前就是绿的——这是有意保留的基线，
不是本批的修复项。

### 4.2 修前红：真引擎 e2e + 旧状态映射

产品文件不动，用一个仓外的 pytest 插件在 `pytest_configure` 里只把三张表的
`waiting_review` 摘掉（模拟修前映射）：

```
$ PYTHONPATH=C:/Users/me/AppData/Local/Temp/wrfix QT_QPA_PLATFORM=offscreen \
  python -m pytest tests/test_assistant_goal_autocontinue.py -q -k submit_review -p revert_plugin
...
>       assert _pump(lambda: any(text.startswith("待你验收：") for text in _labels(panel)), 20), (_labels(panel))
E       AssertionError: []
E       assert False
FAILED tests/test_assistant_goal_autocontinue.py::test_submit_review_waits_for_the_person_instead_of_buying_another_turn
1 failed, 38 deselected in 25.67s
```

`_labels(panel) == []` 就是用户看到的“引擎在等人，界面什么都没有”。
同一次失败里，`record["budgetSpent"]["continuations"] == 1` 与 `lane.turn is None`
的断言**已经通过**：旧代码的自动续作判据（`status == "active"`）本来就不会续这一档——
本批要守住的是它别被接进来的新映射带歪。

### 4.3 修后绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_goal_waiting_review.py \
    tests/test_assistant_goal_conversation.py \
    tests/test_assistant_goal_card_regressions.py \
    tests/test_assistant_goal_page.py -q
97 passed in 7.87s

$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_goal_autocontinue.py tests/test_assistant_goal_continue_e2e.py \
    tests/test_assistant_goal_rubric_write.py tests/test_assistant_goal_start.py \
    tests/test_goal_records_product_regressions.py \
    tests/test_scheduler_goal_action.py tests/test_scheduler_goal_class.py \
    tests/test_scheduler_goal_submit.py -q
102 passed in 108.28s (0:01:48)

$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_goal_autocontinue.py -q -k submit_review
1 passed, 38 deselected in 5.82s

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py -q
26 passed in 14.68s

$ ruff check pet/assistant/goal_page.py pet/assistant/goal_conversation.py \
    pet/assistant/goal_conversation_card.py pet/assistant/goal_attest.py \
    tests/test_assistant_goal_waiting_review.py tests/test_assistant_goal_conversation.py \
    tests/test_assistant_goal_card_regressions.py tests/test_assistant_goal_autocontinue.py
All checks passed!
```

本轮 goal 相关合计 **199 条通过（97 + 102）**，加架构守卫 26 条、ruff 全绿。

---

## 5. 验收点逐条对照（证据在哪）

### 5.1 状态投影：看得见、说得准

- `waiting_review` 进入 `GoalConversation.cards()`；标题 `待你验收：<目标原话>`
  （`tests/test_assistant_goal_waiting_review.py::test_waiting_review_is_projected_as_waiting_for_acceptance`）。
- 状态表 `STATUS_LABELS` 与 Rust `GoalStatus` 六档 + `waiting_review` 对等
  （`test_the_status_table_stays_a_closed_set_matching_rust`）。
- 原因句只由 `WAITING_REVIEW_REASON` 一处产出；修后断言含“工作已提交验收”“签认”，
  且不含“未在运行，可继续 / 已暂停 / 目标已完成 / waiting_review”。

### 5.2 签认：真实入口，签认后才 completed

- 卡片默认展开，说明框与「签认」按钮直接可见（同上文件的 click 用例先断言
  `note.isVisible()`）。
- 点击后恰好一次 `goal.attestManual`，参数取自卡片本身：
  `criterionId`、`attempt`、判据行 `turnId`、`workspaceDigest`、五维身份 + `instanceEpoch`、
  `confirmationText`、`expectedRevision`、`mutationId`；没有替用户编任何一维。
- 回复 `completed` 后卡片才出现 `目标已完成：…`；同一次失败/刷新不会重发
  （`count("goal.attestManual") == 1`）。
- 真引擎 e2e 里签认前 `status == "waiting_review"`，签认后 `status == "completed"`。

### 5.3 非人工手势不发送

- 连续两次 `refresh`（各读一次 `goal.list`）后断言没有 `goal.attestManual`，也没有
  `goal.resume` / `goal.pause`（`test_reading_and_redrawing_never_attests_for_the_user`）。
- 真引擎 e2e 中签认调用只在 `_button(panel, "签认").click()` 之后出现。
- 代码路径上 `GoalPage.attest` 仍只有一个调用点：`GoalConversation.attest` ←
  `_GoalRow` 的按钮 `clicked`（无定时器、无迟到回调自动调用）。

### 5.4 自动续作不触发回归

- 判据仍是 `goal_autocontinue._advance_one` 的
  `goal.status == "active" and goal.decision in ("continue", "replan")`，本批一行没改。
- 单元守护：`test_waiting_review_does_not_buy_another_automatic_turn`（构造真实
  `GoalAutocontinue`，注入 `waiting_review` 卡，断言 `submit` 未被调用）。
- 真引擎 e2e：停住后 `budgetSpent.continuations == 1`、`lane.turn is None`，
  脚本里预备的“不应提交”那一轮从未被消费。

### 5.5 不新增设置页

`settings_host.CATEGORIES`、`ai_settings_entry` 均未改；本批只动对话里的目标条与判据层。

---

## 实机运行记录

- **真引擎**：H 已构建的 `target/debug/pet-harness.exe` 子进程，`QT_QPA_PLATFORM=offscreen`；
  修前真引擎 e2e **1 failed / 38 deselected**、旧映射下 `_labels(panel) == []`，修后 **1 passed**（§4.2/§4.3）。
- **本机真跑**：97 passed / 7.87s、102 passed / 108.28s、架构 26 passed / 14.68s（§4.3 原始输出）。
- **缺**：真实桌面点击「签认」与真实窗口目视（全部为 offscreen 下的真 Qt 控件 + 真引擎）；
  §6 未验项已列。

## 6. 未验项（如实列出）

1. **未做真机 GUI 截图**：所有界面断言都在 `offscreen` 下跑；视觉位置/间距没有肉眼复核。
2. **`waiting_review` + 暂停按钮的语义未单独设计**：H 的 `goal.pause` 只拒 completed /
   cancelled（`rpc.rs:648-658`），所以这张卡沿用了其它停止态的「暂停」。真按下去会把
   验收请求变成 paused；这是用户可恢复的选择，但本批没有为它写 e2e，也没有改这一行的
   行为。
3. **`waiting_review` + 显式预算耗尽的组合未测**：H 的 fold 先判 over_budget 再进验收分支
   （`fold.rs:660` 起），正常不会同时出现；`GoalCard.exhausted_limits` 的分支没有专门用例。
4. **多 manual 判据“部分签认后仍 waiting_review”的 UI 只测了回执文案**
   （`goal_attest.recorded_text`），没有跑真引擎两轮签认。
5. **`goal.submitWindow` 这条“窗口回合提交验收”的路**没有产品入口（4.5 不提供定时目标
   创建入口），未验证其后的卡片刷新。
6. **e2e 依赖已构建的 H 二进制**：`tests/test_assistant_goal_autocontinue.py` 的模块级
   skip 是既有约定；在没有该二进制的机器上，这 1 条 e2e 会整族跳过（单元守护不受影响）。
7. **没有跑全量 pytest**：本批只动目标条/判据层，未改协议、持久化、生命周期与平台分派；
   按 P 仓库 `AGENTS.md` 的闸门规则跑了全部 goal 相关族 + 架构守卫，其余域未跑。

---

## 7. 性能分析（成本实测，不是形容词）

- 新增运行期工作：每张卡片多一次字符串比较；每张卡多一次 `dict.get`（`STATUS_LABELS` /
  `STATUS_TITLES` 查表）。没有新增定时器、线程、文件、网络或系统调用。
- 新增测试耗时：新文件 7 条 3.45s；goal 相关 199 条合计约 116s（97 条 7.87s + 102 条
  108.28s）；真引擎单条 e2e 5.82s。
- 内存：没有新增缓存或全局表；`WAITING_REVIEW_REASON` 是一个常量。

---

## 8. 整洁度自检

- **单一映射**：状态只加在三张既有表里（`STATUS_LABELS` / `STATUS_TITLES` /
  `RESUMABLE_STATUSES`），没有第二份“可见状态”清单；原因句只有一个常量。
- **修掉过时注释**：`goal_conversation.py` 里“可续作那三档”已改成实际四档，
  「待你核对」改成「待你核对 / 待你验收」；新注释说明“自动续作只认 active，不靠这张表”。
- **没有为行数打工**：没有触碰任何有行数预算的骨架文件；没有合并语句/删注释来腾行。
- **刻意留下**：`waiting_review` 仍显示「继续」「暂停」两个用户动作（H 的 `goal.resume` /
  `goal.pause` 都接受这一档；工作区在验收后被改动时，`resume` 是引擎侧唯一的重做路线），
  没有为它新造动作或新开关。
- **没有清掉的部分**：`goal_page.py` 与 `goal_attest.py` 里别人的未提交改动一行未动；
  只在本批需要的位置插入/改写了句子。

---

## 9. 改动文件清单

产品（4）：

- `pet/assistant/goal_conversation.py`
- `pet/assistant/goal_conversation_card.py`
- `pet/assistant/goal_page.py`
- `pet/assistant/goal_attest.py`

测试（4）：

- `tests/test_assistant_goal_waiting_review.py`（新增）
- `tests/test_assistant_goal_autocontinue.py`（+1 e2e）
- `tests/test_assistant_goal_conversation.py`（措辞闭集 + 1 档）
- `tests/test_assistant_goal_card_regressions.py`（继续按钮基准 + 1 档）

本报告：`docs/PR-REPORT-WAITING-REVIEW-UI-2026-12-09.md`。

没有 git 提交（按要求）。
