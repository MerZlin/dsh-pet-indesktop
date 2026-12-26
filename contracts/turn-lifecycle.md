# G1-7 turn 终态、取消、finalization、预算与撤销契约（turn-lifecycle）

状态：`ready-for-review`。本文件与 `turn-lifecycle.schema.json`、`budget.md`、`fixtures/turn/**` 共同构成 G1-7 契约。它**不描述产品实现状态**，也不代表任何实现已通过：所有"必须"是未来实现要被检查的行为。

架构口径唯一来源是 `docs/plans/5.0-ARCHITECTURE.md` §7.1、§7.5、§7.6、§15.3；反例登记见 `docs/plans/5.0-REGRESSION-ASSETS.md` A-01/A-02/A-04/A-07。本文件只把架构条款落成可机器校验的形式，不新增或修改架构决策；冲突时以 ARCHITECTURE 为准。

---

## 1. 范围与不变量

适用对象：一次 turn 从接受输入到发布终态的全过程——五种终态、离开工具循环的条件、finalization 相位、取消收口、恢复处置、撤销语义。

不覆盖：事件封套与持久化水位（G1-2）、工具 outcome 与权限求值（G1-4）、上下文与 usage 记账表（G1-8）、IPC 帧与取消通道预算（G1-3）、宠物身份与窗口（petcore）。

不变量（任一被违反即契约违例，不是配置项）：

1. **终态只有一个来源。** durable 的 `turn_terminal` 记录是权威；UI 面板/气泡、会话记录、job 记录、headless 回执都是投影，不得各自维护第二份终态。
2. **五态封闭。** `completed | failed | cancelled | budget_exhausted | delivered_unverified`。第五态 `delivered_unverified` 只回答一件事：**答复已交付**。它不证明任务目标达成、不证明事实正确、不证明产物合格，所以既不是 `completed` 的弱化写法，也不是"部分完成/中断"的替身——部分性仍由 `partialResultsRef` + `pendingItems` + 结构化原因码表达。没有第六种状态（W30-N07 裁决，2026-11-17）。
3. **原因结构化。** 终态原因是 `reasonCodes` 数组（code + 可操作 detail），不是一句人话文案；四方必须逐项相同。
4. **离开循环只有五个出口。** 已验证完成 / 已交付但未独立核验 / 明确无法继续 / 用户取消 / 预算熔断；任何非取消出口都必须经过有界 finalization。
5. **取消不调用模型。** 取消分支用已提交事实生成确定性摘要，`modelCallsAfterCancel` 与 `finalizationAttemptsAfterCancel` 是结构零。
6. **合成结果只能给未开始的工具。** 已开始的工具结果必须如实（succeeded/failed/cancelled_quiescent/outcome_unknown）；unknown 不得改写成"没执行"。
7. **取消回执 ≠ 物理静止。** `executionQuiescent` 单独报告；冲突资源租约在静止前不释放。`executionQuiescent=false` 的读法是"**未被证实停止**"，不是"确定还在跑"：`owner_destroy` 那种没人能作证的场景也落在这里，靠 `quiescenceAttested=false` 区分"证明不了"与"证明在跑"。见 C11。
8. **预算是资源治理，不是轮数。** 轮数只有诊断位；见 `budget.md`。
9. **恢复不续跑。** 重启后只能诚实封口或等新提交，不得自行再调模型、再跑工具、重置预算计数。
10. **撤销必须真做或真不做。** 本契约选择"撤销即分叉"（§7），并规定能力探针失败时零入口——不允许按钮占位。

---

## 2. 终态模型与全视图同源（L1–L9）

### 2.1 权威记录与四视图

| 角色 | 载体 | 允许说什么 | 禁止 |
|---|---|---|---|
| 权威 | `turn_terminal` 记录（`terminal` 载荷），随事件 `durable → published` 落盘 | 终态、原因码、退出条件、quiescence、finalization 计数、部分成果引用 | 不得由 UI 先行发布；不得改写已发布记录 |
| 投影 `ui_panel` | 完整面板/气泡 | 同源终态 + 可选人话渲染 + `progressState=ended` | 不得自带终态；不得把失败渲染成成功；不得残留"正在组织回答" |
| 投影 `session_record` | 会话历史 | 同源终态 + 原因码 | 不得只存人话 |
| 投影 `job_record` | job/任务卡 | 同源终态 + `progressState=ended` | 不得停在 running |
| 投影 `headless_receipt` | CLI/headless 回执 | 同源终态 + 原因码 + `exitCode` | 退出码不得与终态矛盾 |

`projectionDigest` = `g1-cjson-v1`（`sort_keys` + 紧凑分隔符 + UTF-8）对 `{turnId, terminalState, reasonCodes}` 的 SHA-256。权威记录写入该摘要，每个投影必须复现同一个摘要（规则 L4/L5）。这样"少一条原因码""换一个终态""只输出人话"都会变成摘要不一致，而不是靠人眼比对。

**`reasonCodes` 的顺序语义：首个在前。** 第 0 项是这一回合**最早观察到**的失败原因，其后各项按加入顺序排列，收口分支自己的那一条排在其后；`completed` / `delivered_unverified` 只有一个允许码，本规则对它们无话可说。顺序是本契约里唯一能承载"第一个错在哪"的位置：`terminalPayload` 封闭（L0），而 `projectionDigest` 覆盖整个数组（L4），所以加一个字段会同时破坏两者，把位置写进数组则不破坏任何一条——L5 的"含顺序"既是投影侧的约束，也已经是生产者侧的全部义务（四份视图都是同一条记录投影出来的）。L3 的按状态封闭注册表**优先于**本规则：首个错不属于**最终状态**注册表时（先 `provider_error`、最后以 `budget_tokens` 收口），终态只写该状态内的码，因为"是什么结束了这一回合"不能被一条更早的错改写。

**因此：`reasonCodes[0]` 是「最先出的错」，不是「这一回合是被什么结束的」。** 两者在多码终态里可以是不同的码，下游**不得**用第 0 项做终态分类、配色或措辞选择——那是把归因信息当成结案信息。要判"怎么收口的"就读 `terminalState` 本身；要在多个码里挑一个代表，就得先声明自己的裁决顺序（本仓产品侧的做法是 `terminal_reason.pick()` 按自己的 `TERMINATION_ORDER` 从**整个数组**里挑，与数组顺序无关）。这条禁令与上段是同一条规则的正面与反面：数组承载的是**时间顺序**，不是**权重顺序**。

五态与退出条件、finalization、原因码注册表是**结构绑定**的（schema `terminalPayload.allOf`），不是文字约定：

| terminalState | loopExit.condition | finalization | 其他结构义务 |
|---|---|---|---|
| `completed` | `verified_complete` | `phaseRequired=true`、`phaseCompleted=true`、attempts 0..3 | `verificationId` 必须非空（规则 L8 还要求它在本场景内解析为 `verified`） |
| `delivered_unverified` | `delivery_without_verification` | `phaseRequired=true`、`phaseCompleted=true`、attempts 0..3 | `verificationId` 必须**显式为 `null`**；只接受 `delivered_without_criteria` 且必须带 `detail`；`quiescence.cancelRequested=false`、`sideEffectUnknown=false`、`executionQuiescent=true`；`budgetSnapshotRef=null`；交付是 `partial:true` 的未验证交付（§2.2） |
| `failed` | `cannot_continue` | 同上 | 每个原因码必须带非空 `detail` |
| `cancelled` | `user_cancel` | `attempts=0`、`phaseRequired=false`、`phaseCompleted=false` | `quiescence.cancelRequested=true` |
| `budget_exhausted` | `budget_triggered` | 同上（必须有界收尾） | `budgetSnapshotRef` 必须非空（规则 L9 要求可拆） |

`quiescence.logicalResultSettled` 在所有终态都是 `true`（结构常量）：能发布终态就说明逻辑轮次已封口。`executionQuiescent` 与 `sideEffectUnknown` 是独立布尔，取消场景里允许 `executionQuiescent=false`。

**关于 `outcome_unknown` 与静止的正交性（与 `permission.md` P52 同一口径）**：`outcome_unknown` 回答"结果是什么"，`executionQuiescent` 回答"执行是否已被证实停止"，两者互不推导。

| 组合 | 含义 | 例子 |
|---|---|---|
| `outcome_unknown` + `executionQuiescent=true` | 进程已结束，但它留下的效果无法归类 | `completed_uncommitted`：写已落盘，提交记录丢了 |
| `outcome_unknown` + `executionQuiescent=false` | 进程还在跑（不可中断），结果与静止都未知 | `started_uncooperative`：外部请求已发出、无法撤回 |
| 结果已知 + `executionQuiescent=false` | **不可表示**：`not_started`/`succeeded`/`failed`/`cancelled_quiescent` 都在结构上钉死 `executionQuiescent=true` | 见规则 C11 |

`executionQuiescent=false` 一律读作"未被证实停止"，因此冲突租约继续持有（C3 的反向由 `leaseReleased=true ⇒ executionQuiescent=true` 兜住，G1-4 `TR10` 兜"后续操作不得抢占"）。

### 2.2 原因码注册表（按状态封闭）

| 状态 | 允许的 code |
|---|---|
| completed | `completed_verified` |
| delivered_unverified | `delivered_without_criteria` |
| failed | `length_limit_exhausted`、`reasoning_only_no_text`、`empty_response`、`finalization_timeout`、`provider_error`、`budget_parent_exhausted`、`stream_idle_timeout`、`verification_failed`、`verification_inconclusive`、`tool_policy_denied`、`context_overflow_unrecoverable`、`side_effect_unknown_unresolved`、`interrupted_by_restart`、`storage_busy`、`internal_error` |
| cancelled | `user_cancelled`、`parent_cancelled`、`owner_destroyed`、`system_timeout`、`side_effect_unknown_unresolved`、`quiescence_pending` |
| budget_exhausted | `budget_tokens`、`budget_wall_clock`、`budget_cost`、`budget_user_limit`、`budget_repeat_fingerprint`、`budget_consecutive_failures`、`budget_no_effective_progress`、`budget_tool_resources` |

注册表是 `enum`：写一个没注册的 code 是结构违例。跨状态借码同样是违例——失败回合带 `completed_verified` 会让所有按 code 匹配的 UI 显示成功（负例 `terminal-same-source.json` / `N-CODE-DRIFT` 的 schema 条目）。

**`storage_busy` 与 `internal_error` 的区别（W7）**：前者是"存储的写锁被别的连接占住、重试预算用完"，后者是"回合自身出了不该出的错"。两者的处置相反：锁冲突是**暂时且可重试**的环境事实，回合必须仍然落成一个可诊断的 `failed` 终态（绝不留在 `open`）；`internal_error` 是要修的缺陷。把锁冲突记成 `internal_error` 会让客户端把"等一会儿再来"读成"这个软件坏了"——H0-VERIFY 之前那次 `database is locked` 之后回合永久 `open`，原因之一就是这条链上没有任何一处把锁冲突与其它存储故障分开。

**`budget_parent_exhausted`** 表示共享父任务请求池在派发前拒绝请求，终态为 `failed`，`detail` 保留拒绝原文。若池账本确认显式请求限额已耗尽，按 `budget_user_limit` 记录预算触发和快照，预算终态为 `budget_exhausted`；provider 故障仍使用 `provider_error`。

**子任务硬截止**：已启动的子回合达到外层墙钟限额，且只读核销后没有未决副作用时，记录 `budget_exhausted` + `budget_wall_clock`，`budgetSnapshotRef` 指向触发快照。`trigger.limit` 为实际生效的毫秒上限，补写等待不计入触发读数。仍有未决副作用时，优先记录 `failed` + `side_effect_unknown_unresolved`，保留待核销项。

**`stream_idle_timeout`** 表示 loop 的流静默看门狗主动截断了静默流。看门狗默认开启（`LoopConfig::stream_idle_enabled = true`），按阶段监测有效帧间隔；模型请求默认不设绝对期限（`MODEL_REQUEST_TIMEOUT_MS = 0`）。合法帧刷新静默时钟，正文、推理内容或工具调用输出出现才进入流中途阶段。适配器自行返回的错误仍按原有路径处理。`detail` 必须写明阶段（首段内容前 / 流中途 / 长思考）、实际静默时长和阈值。流中途一律不重发，`detail` 还须说明已流出的部分保留、被截断流中的工具调用没有执行。

**零输出重发**以本次请求为准。本回合先前已执行的工具不阻止重发，也不会被重放。首段内容前（含首字节前）或长思考阶段发生静默，须确认原请求已停止才可重发。每回合按类别独立计数：这两种静默合计最多重发 5 次，空响应最多 2 次，工具调用格式错误且未执行最多 2 次。每次重发消耗请求预算；存在未知副作用、回合已取消或预算已耗尽时，均禁止重发。

**`verification_failed` 与 `verification_inconclusive` 的区别（D4.5-A8）**：前者是"独立判据**判定过**这次完成声明、并且不成立"——检查跑完了，退出码/摘要/产物与提交写下的判据不符，这是关于**工作**的结论。后者是"**没有任何判据判定过这次工作**"：判据命令不存在、环境不可复现、验证器自身超时/自挂/输出超限（"提交没带判据"这一成因已按 W30-N07 分叉：正常交付的非空答复进 `delivered_unverified`，其余仍留在本码）。两者都仍为 `failed`——第五态 `delivered_unverified` 只收"提交时根本没有声明判据"的正常交付，有判据却无法判定仍留在 `failed · verification_inconclusive`（W30-N07 裁决 §2）——但语义相反：一个说"没做成"，一个说"无法判定"，且都不许被读成 `completed`。`verification_inconclusive` 的终态必须同时具备 `partialResultsRef`（有进展时）与 `pendingItems`（点明缺哪一条判据），交付记录是 `partial: true` 的草稿；它不产生验证 follow-up（无判据可用，模型无从修正）。

**`delivered_unverified` 的适用范围（W30-N07 裁决 §2，这不是解释题）**：只有"提交时**未声明 VerifySpec**、正常生成的非空答复已持久化交付、无取消 / 无预算熔断 / 无执行错误 / 无未决副作用"可以进第五态。**不吞的**：已取消、预算收口、执行错误、未决副作用继续走各自原终态；声明了判据但验证器不可用 / 超时 / 给不出 verdict 仍走 `failed · verification_inconclusive`；判据跑了但失败仍走 `failed · verification_failed`。它不是"部分完成"的替身，也不是兜底——"有文本 / 工具执行过 / 有文件"单独都不是充分条件。资格由**持久化提交里的 VerifySpec**判定，不由模型文本、产物数量或原因码文案推断（裁决 §6）；因此"提交有 spec、terminal 却写 `delivered_without_criteria`"是契约违例，而不只是一个措辞问题。除此之外还有两条记录层的判据同样必须成立（此前只写在 Harness 与写入门里，W30-N07 §3 第 4 行）：同一 turn 必须存在**可解析的非空 answer 交付 blob**，且该 blob 的 `contentDigest` 与读回的正文一致——只有 display 草稿、空白答复或读不回的 `contentRef` 都不算交付。该 turn 也**不能有任何 verification evidence**——存在证据就说明有东西判定过它，此时再写"未核验"与前序判定自相矛盾。交付侧沿用现有 `partial: true` 的未验证交付表示与 `verificationId=null`，**不放宽** `partial: false` 必须有验证引用这道门；`partial` 在这里的含义是"未获验证完成资格"，不是"回答被截断"。

**未声明判据时的有界补选**：实际写入工作区产物且本回合已有 `exec.run` 以退出码 0 完成时，Harness 可给模型一次无工具的补选机会，只能选择这些已执行命令的原始 argv、cwd 与零退出期望；无候选或不匹配仍走上述第五态。候选不是重跑授权，每次独立验证都必须重新经宿主 `ApprovalBroker` 许可，拒绝则不得启动子进程。获批后的验证复用普通 `ProcessVerifier` 与有界 follow-up，验证记录和终态 detail 标明模型补选来源；它只证明该命令的独立退出状态，不是整体或审美质量结论。首次验证被拒回滚为 `delivered_unverified`，已有真实 verdict 后不得用后续拒绝抹掉它。提交已声明 spec 时不进入补选。

### 2.3 headless 退出码（进程级，与 G1-3 的传输错误码分开）

| terminalState | exitCode |
|---|---|
| completed | 0 |
| delivered_unverified | 5 |
| failed | 1 |
| budget_exhausted | 3 |
| cancelled | 4 |

取消与失败分开，是为了让脚本能区分"用户主动停"与"跑挂了"。**5 是"已交付但未核验"，既不是成功也不是失败**：脚本必须按码区分，不能把非零统一读成失败；长驻 stdio 服务的进程退出码与单轮 `TurnReport.exit_code` 是两件事，服务 exit 0 不等于回合完成。传输层错误码（`cursor_expired`、`epoch_changed`、`backpressure` 等）属于 G1-3，不得与这五个进程退出码混用。

### 2.4 规则 L0–L9

| 编号 | 层级 | 内容 | 负例 |
|---|---|---|---|
| L0 | schema | 载荷封闭：`additionalProperties:false`，终态载荷上出现未声明字段即违例 | `terminal-same-source` 的 `tt-extra`（`uiHeadline` 自由文本） |
| L1 | schema | 终态五值封闭；`reasonCodes` 非空、去重；第五态的允许码只有 `delivered_without_criteria`（`completed_verified` 进不了新态） | `terminal-same-source`（`partial` 这个状态名、空数组）；`delivered-unverified`（第五态借 `completed_verified`、写 `aborted` 第六态） |
| L2 | schema | 状态 ↔ `loopExit` / `finalization` / `verificationId` 绑定；completed 必须带验证引用，`delivered_unverified` 必须带**显式 `null`** 验证引用；cancelled 必须 `attempts=0` | `terminal-same-source`（无验证、取消记 1 次 finalization、退出条件错配）；`delivered-unverified`（`verificationId` 非空 / 键缺失、出口错配、`cancelRequested=true`、`sideEffectUnknown=true`、带预算快照引用） |
| L3 | schema | 按状态封闭的原因码注册表（第五态唯一码 `delivered_without_criteria` 必须带非空 `detail`）；failed/cancelled/budget 每条码必须带非空 `detail` | `terminal-same-source`（跨状态借码、缺 detail）；`delivered-unverified`（第五态缺 `detail`） |
| L4 | rule | `projectionDigest` 必须等于 `{turnId, terminalState, reasonCodes}` 的规范化摘要 | fixture 的 `digestVectors` 由检查脚本重算 |
| L5 | rule | 一个 turn 恰好四种视图各一份；四份的 `terminalState`、`reasonCodes`（含顺序）、`projectionDigest`、`sourceEventId`、`turnId` 与权威完全一致 | `N-BAD-DIGEST`、`N-VIEW-DISAGREES-ON-STATE`、`N-MISSING-VIEW`、schema 条目 `prj-nosource` |
| L6 | schema | `ui_panel`/`job_record` 的 `progressState` 必须是 `ended`；`session_record`/`headless_receipt` 是 `not_applicable` | `prj-job-running`（job 停在 running） |
| L7 | rule | `headless_receipt.exitCode` 必须符合 §2.3 表 | `N-EXIT-CODE-CONTRADICTS`（失败却退出 0） |
| L8 | rule | completed 的 `verificationId` 必须在场并解析为 `verified`（与 G1-2 V5 同一条判据的投影侧复述） | `terminal-same-source` 的 verifications 列表 |
| L9 | rule | `budget_exhausted` 的 `budgetSnapshotRef` 必须解析到本场景的预算快照，快照有 trigger，且 trigger 维度映射到终态里存在的预算码；`wrapup.finalizationAttempts` 与终态 attempts 一致 | `terminal-same-source` 的 `S-BUDGET` 与 schema 条目 `tt-budget-noref` |

> L4/L5 的实际价值在于：`prj-bad-code` 这种"schema 全过、语义撒谎"的记录必须被规则抓到。检查脚本对每条规则级负例都断言"过 schema 且被指定规则拒绝"，不是"反正红了"。

---

## 3. finalization 受控相位（F1–F12）

### 3.1 相位边界

finalization 是显式相位，不是"循环自然耗尽"的副作用：

| 项 | 契约 |
|---|---|
| 进入条件 | 非取消出口：`verified_complete`、`delivery_without_verification`、`cannot_continue`、`budget_triggered`（`trigger` 字段如实记录实际发生的机制；本 build 只产出 `length` 与 `budget_wrapup`，见 §3.2） |
| 次数上界 | 每个 turn 最多 **3** 次有界降级/接续（`attemptIndex` ∈ {0,1,2,3}，`finalization.attempts` ≤ 3，schema 双向强制） |
| 时间上界 | 每次尝试必须记录 `bounded.deadlineMs` 和 `bounded.elapsedMs`。`deadlineMs = 0` 表示本次尝试未设绝对期限，仍记录实际耗时，并受请求预算和静默策略约束。`deadlineMs > 0` 时要求 `elapsedMs ≤ deadlineMs`（规则 F7）；超界按 `bounded_timeout` 收口，终态原因为 `finalization_timeout` |
| token 上界 | 每次尝试的 usage 必须落 `metering`（`usageRecorded` 如实为 `true`/`false`；为 `false` 时 `usageSource` 必为 `provider_missing`、数字为 0 并带 `missing.reason`，F9），计入预算账（`budget.md`） |
| 期间禁止 | 不启动工具调用、不写入、不重放 steering（`effects.toolCallsStarted/writes/steeringReplays` 是结构零，F2） |
| 取消分支 | 根本不进 finalization：`cancelled` 的 `finalization.attempts` 是结构零（L2），场景里出现任何 finalization 记录即违例（F8） |

### 3.2 reasoning-only + length 的分类与有界续写（最多三次）

输出触顶必须先分类，再决定是否降级（`finalizationPayload.classification`）：

| classification | 判定条件 | 允许的动作 |
|---|---|---|
| `reasoning_only_length` | `finishReason=length` ∧ `textBlocks=0` ∧ `reasoningBlocks≥1`（schema 强制三元组） | 允许最多三次有界降级/接续 |
| `length_with_text` | `finishReason=length` ∧ `textBlocks≥1` | 允许一次接续 |
| `normal_completion` | `finishReason≠length` 且 `textBlocks≥1` | 不需降级（规则 F12 抓"零正文却声称正常完成"） |
| `provider_error` | 非长度问题 | **禁止**降级（规则 F4） |

**本 build 的 producer 口径（D4.5-A8 清理死声明）**：`trigger` 只由 `length` 与
`budget_wrapup` 产出——本实现只在输出上限与预算收尾两处进入 finalization，其余三个值
（`verified_complete` / `truncated_tool_call` / `cannot_continue`）与 `loopExit.condition`
共用词汇，继续承认但**没有** producer；它们不是待补功能，不要为一个不存在的记录接线。
`classification` 的 `verification_incomplete` 已**撤销**：没有任何代码路径产出它，而它
服务的规则（非长度问题不得降级）由实际产出的 `provider_error` 表达（样例
`N-NEEDLESS-DOWNGRADE` 已改用该值）。

降级的允许与禁止：

| 允许 | 禁止 |
|---|---|
| 关闭 thinking（`kind=disable_reasoning`，且 `request.reasoningEnabled=false`） | 静默提高 `max_tokens`（`maxTokensUnchanged` 是结构常量 `true`，规则 F10 抓"改了值还声明没改"） |
| 对已产出的正文做一次接续（`kind=continuation`） | 新指令、重放 steering、重发工具调用、任何写入（结构零 + F2） |
| 在 `notice` 里向用户说明降级发生 | 把降级说成"用户要求"或隐藏它 |
| 最多三次续写 | 第四次降级（`attemptIndex=4` 结构非法；同一 turn 超过三条降级尝试由规则 F5 抓） |

降级仍失败时的诚实收口：

1. 终态 `failed`，原因码至少含 `length_limit_exhausted`，只返回 reasoning 时同时含 `reasoning_only_no_text`（规则 F6 双向检查：`still_length` 不得配 `completed`；声称 `length_limit_exhausted` 时最后一次尝试必须是 `still_length`/`bounded_timeout`）。
2. 已验证的部分成果写 `partialResultsRef`，未决项写 `pendingItems`——"这一轮没做成"不是终态文案。
3. 四方同码，`detail` 里写明可操作路径（关思考 / 显式提高预算 / 换模型），与 §2.1 的投影纪律一致。

### 3.3 规则 F1–F12

| 编号 | 层级 | 内容 | 负例 |
|---|---|---|---|
| F1 | schema | `attemptIndex` ∈ {0,1,2,3}；0 不得是降级；1..=3 必须是降级；`recovered_text` 必须有正文块 | `finalization-bounded`（非法降级、attempt0 降级、幽灵正文） |
| F2 | schema | 降级不得提高 `max_tokens`（`maxTokensUnchanged` 常量）、不得重放 steering/工具、不得写入；`disable_reasoning` 必须真的关掉思考 | `fa-replaysteering`、`fa-write`、`fa-maxtokensflag`、`fa-thinkingon` |
| F3 | schema | `reasoning_only_length` 的三元组 | `fa-classmismatch` |
| F4 | rule | 只有 `reasoning_only_length`/`length_with_text` 或 `budget_wrapup` 才允许降级 | `N-NEEDLESS-DOWNGRADE` |
| F5 | rule | 每个 turn 至多三次降级/续写；索引必须合法；尝试按时间排序 | `N-SECOND-DOWNGRADE` |
| F6 | rule | 最后一次尝试 `still_length` ⇒ 终态必须 `failed` 且含 `length_limit_exhausted`；不得 `completed` | `N-COMPLETED-WHILE-STILL-LENGTH` |
| F7 | rule | 每次尝试的 `bounded.deadlineMs` 必填；仅在 `deadlineMs > 0` 时校验 `elapsedMs ≤ deadlineMs`（见 §3.1） | `N-UNBOUNDED-FINALIZATION`、`fa-nodeadline` |
| F8 | rule | `cancelled` 的 turn 不得有任何 finalization 尝试 | `N-CANCEL-THEN-FINALIZE` |
| F9 | schema | 每次尝试必须落 `metering`；`usageRecorded=false` 时必须是显式缺失（`usageSource=provider_missing` + 零数字 + `missing.reason`），不得用估算冒充观测 | `fa-unmetered` |
| F10 | rule | 降级不得提高输出预算；`disable_reasoning` 前提是原先开着；请求上限不得超过观测上限 | `N-RAISE-MAX-TOKENS` |
| F11 | rule | 第 0 次仍 `still_length` 且没有降级时，终态必须诚实 | `S-LENGTH-EXHAUSTED` 正例 + F6 负例 |
| F12 | rule | `normal_completion` 必须有正文块 | `S-NORMAL-NO-DOWNGRADE` 正例 |

---

## 4. 取消（C1–C10）

### 4.1 四个状态分开报告

| 状态 | 含义 | 谁能说 |
|---|---|---|
| `cancel_requested` | 取消请求已接收并入账（`requestedAt`/`ackAt`） | 立即：停止流式更新、给用户即时反馈 |
| `logical_result_settled` | 每个 tool call 都有配对结果（含合成），turn 可封口 | 终态可见的前置；**不**证明副作用停止 |
| `execution_quiescent` | 进程/线程/连接真实静止，资源已释放 | 只有实测才置 `true`；未静止前不释放冲突租约 |
| `side_effect_unknown` | 副作用是否发生无法确定 | 标 `unknown` + 进 reconcile，不得谎称未执行 |

### 4.2 取消原因 × 工具状态矩阵（6 状态 × 4 原因 = 24 格）

工具状态（`toolResolutions[].toolState`）：

| 代号 | toolState | 含义 |
|---|---|---|
| A | `not_started` | 从未派发 |
| B | `started_cooperative` | 已开始，可在安全点协作取消 |
| C | `started_uncooperative` + `effectClass=read` | 已开始、不可中断，但无副作用 |
| D | `started_uncooperative` + 有副作用类 | 已开始、不可中断，副作用可能落地 |
| E | `completed_uncommitted` | 副作用已完成、结果未提交 |
| F | `committed_before_cancel` | 结果在取消前已提交 |

每格必须回答五件事：结果怎么记（outcome/pairState/synthetic）、是否静止、是否释放租约、是否需要 reconcile、迟到结果怎么处理。

| 状态 | outcome / pairState / synthetic | 静止 | 释放租约 | reconcile | 迟到结果 |
|---|---|---|---|---|---|
| A | `not_started` / `unpaired_synthetic` / **true** | 平凡真 | 否（从未持有） | 否 | 不适用 |
| B | `cancelled_quiescent` / `paired` / false | 安全点后真 | 是 | 否 | 不适用 |
| C | `cancelled_quiescent` / `paired` / false | 杀进程树后真 | 是 | 否 | 不适用 |
| D | `outcome_unknown` / `audit_only` / false | **恒为假**（结构常量：不可中断且结果未知 ⇒ 无法作证停止） | 否（直到 reconcile） | 是 | `audit_only` |
| E | `outcome_unknown` / `audit_only` / false | **恒为真**（结构常量：工具自己报了完成 ⇒ 进程已结束） | 否（直到 reconcile） | 是 | `audit_only` |
| F | `succeeded`/`failed` / `paired` / false | 真 | 是 | 否 | 不适用 |

**D 格为什么恒为假（第二版新增，结构常量）**：`started_uncooperative` 的工具不接受协作取消，它的停止只能由它自己报告或由一个能观测它的监督者证实；"已发 `kill`／已确认杀树"证明的是**进程树**被要求终止，不是**这个工具**已停并在安全点收手。因此 `started_uncooperative` + `outcome_unknown` + `executionQuiescent=true` 在 schema 里直接不可表达（负例 `cancel:cr-n-uncooperative-quiescent`）。

对照 E 格（`completed_uncommitted`）：工具自己报告了完成，进程确实结束，所以 `outcome_unknown`（效果不可归类）配 `executionQuiescent=true` 是诚实的，而且被结构常量钉死为真。两格合起来给出本契约对"未知 × 静止"的完整说法：**`outcome_unknown` 本身不决定静止；决定静止的是工具状态的可知性**。与 G1-4 `toolOutcome` 的关系见 §4.4 / `A.7` 的 X3/X4 断言（G1-4 允许 unknown 配两种静止值，G1-7 按工具状态收紧成唯一定值）。

原因只改变"能不能等到静止"和"谁来 reconcile"，不改变结果语义。**宽限、强杀、级联三个字段记录的是实际发生的机制，不是原因的期望值**（第三版修正，2026-11-14 收尾裁决）：只有确实启动了宽限计时、确实杀了进程树、确实级联到子 turn 的实现才允许写非零/`true`；纯协作取消（只请求工具停止、从不升级）如实写 `gracefulWindowMs=0`、`forcedTermination=false`、`cascadedChildTurns=0`，并把"没证到停止"留在逐条 `executionQuiescent` 与 `reconcileRequired` 上。旧版把"`user_stop` 必须 ≥1000ms、`owner_destroy`/`system_timeout` 必须已强杀、`parent_cancel` 必须级联 ≥1"写成原因常量，等于逼实现为自己没做过的动作作证；这与"未知副作用不重放、不谎称已停"是同一条纪律。

| 原因 | 宽限窗口 | 强制终止 | 级联子任务 | reconcile owner | 对 D 格的静止 |
|---|---|---|---|---|---|
| `user_stop` | 实际授予值（无宽限计时器 ⇒ `0`；有则 ≥1000ms） | 仅当真的杀了进程树才 `true` | 实际级联数（无子 turn ⇒ `0`） | `current_process` | false：回执已发、进程还在跑，如实报告 |
| `parent_cancel` | 实际授予值（无宽限 ⇒ `0`） | 仅当真的杀了进程树才 `true` | 实际级联数（有子 turn 才 ≥1） | `current_process` | false：级联杀的是子 turn，"不可中断工具是否停了"仍不作证 |
| `owner_destroy` | `0` | 仅当真的杀了进程树才 `true` | 实际级联数（无子 turn ⇒ `0`） | `next_start` | false，且 `quiescenceAttested=false`（连作证机会都没有） |
| `system_timeout` | `0` | 仅当真的杀了进程树才 `true` | 实际级联数（无子 turn ⇒ `0`） | `current_process` | false：杀树回执不等于该工具已作证停止 |

**关于 `owner_destroy` 的静止口径（修正）**：旧版用"把每一条 resolution 的 `executionQuiescent` 都写成 false"来表达"没人能作证"，这会和逐条事实打架——一个 `cancelled_quiescent` 的工具其实已经停了（该值本身在 G1-4 里就蕴含静止），一个 `completed_uncommitted` 的工具进程也早结束了。现在分成两个字段：

| 字段 | 层级 | 回答 |
|---|---|---|
| 每条 resolution 的 `executionQuiescent` | 逐工具 | 这个工具自己是否已被证实停止（诚实记录，不因取消原因改写） |
| `cancel.quiescenceAttested` | 整个 turn | 取消方**是否有机会作证**。`owner_destroy` 恒为 `false`（结构常量）：该作证的进程就是被销毁的那个 |
| `cancel.executionQuiescent` | 整个 turn | `quiescenceAttested && all(各条)`；`quiescenceAttested=false` 时结构上恒为 `false`（保守） |

于是 `owner_destroy` 的记录既不谎称"停了"，也不谎称"还在跑"：它说"我无从作证，因此按未停止处置，资源不释放，交给下次启动对账"。

聚合字段必须与逐条一致（规则 C10）：`cancel.quiescenceAttested=true` 时 `cancel.executionQuiescent = all(各条)`；`quiescenceAttested=false` 时 `cancel.executionQuiescent` 必须为 `false`。`cancel.sideEffectUnknown = any(各条)`。`owner_destroy` 把 reconcile 交给下次启动，是"撒谎 vs 诚实"的分界：宁可写"未核实"，也不能写"未执行"。

### 4.3 取消不调用模型

- `modelCallsAfterCancel` 与 `finalizationAttemptsAfterCancel` 是结构常量 `0`；写 1 直接过不了 schema。
- 收口摘要由**已提交事实**确定性生成：`partialFacts` 必须是字典序规范列表，`partialResultsDigest` = `g1-cjson-v1({turnId, partialFacts})`（规则 C7）。同一事实列表必须得同一摘要；改写事实必须变摘要。
- 摘要只允许转录 `partialFacts` 里的事实，不允许"模型补一句总结"。用户取消 ≠ 系统故障，取消文案写给模型时也要说明这一点，禁止自动重试。

### 4.4 规则 C1–C10

| 编号 | 层级 | 内容 | 负例 |
|---|---|---|---|
| C1 | schema | 取消后零模型调用、零 finalization；摘要是 `deterministic_no_model`；原因属于四类 | `cancel-boundaries`（`n-model`、`n-fin`、`n-summary`、`n-reason`） |
| C2 | schema | 合成结果只能给 `not_started`；`not_started` 只能配 `not_started` outcome；unknown 不得成对 | `n-synth`、`n-notstarted` |
| C3 | schema | `leaseReleased=true` ⇒ `executionQuiescent=true` | `n-lease` |
| C4 | schema | `completed_uncommitted` ⇒ `outcome_unknown` + `audit_only` + `sideEffectUnknown` + `reconcileRequired` | `n-paired`、`n-unknownfalse` |
| C5 | rule | 每个**已派发且有 operation 身份**的 operation 恰好一条 resolution，无缺无重无多。合成结果（未知工具名、`prepare` 失败这类 `unpaired_synthetic`）只有审计价值，不进 `toolResolutions`：它们没有 `tool_call`/intent/descriptor，也就没有可声明的 `effectClass`，不得编造 | `N-MISSING-RESOLUTION`、`N-DUPLICATE-RESOLUTION`、`N-SYNTHETIC-RESOLVED` |
| C6 | schema + rule | 原因 ↔ `requestedBy` 绑定（schema）；原因 ↔ 终态码绑定（rule） | `n-requester`、`N-WRONG-REASON-CODE` |
| C7 | rule | 摘要 = 规范化事实列表摘要，且事实列表字典序 | `N-BAD-SUMMARY` |
| C8 | rule | resolution 不得与取消前的真实状态矛盾（未开始不能写成已开始，已开始不能写成未开始） | `N-NOT-STARTED-LIE` |
| C9 | rule | 宽限/强制/级联三字段只记录**实际发生的机制**（无机制 ⇒ `0`/`false`/`0`，见 §4.2），`reconcileOwner` 按 §4.2 表归属；`owner_destroy` 必须 `quiescenceAttested=false` | `S-CANCEL-*`、`S-CANCEL-COOPERATIVE` 正例、`N-UNATTESTED-QUIESCENT`、`N-FABRICATED-MECHANISM` |
| C10 | rule | 聚合与逐条一致：`quiescenceAttested=true` 时聚合 = `all(各条)`，否则聚合必须为 `false`；`sideEffectUnknown` = `any(各条)`。**空 resolutions 不得靠 `all(空集)=true` 冒充静止**：空数组只有在"本回合没有任何已派发 operation"（durable 日志里没有带 operation 身份的 `tool_call`、也没有执行过工具）时才允许 `executionQuiescent=true`，否则必须为 `false` | `N-AGGREGATE-DISHONEST`、`N-EMPTY-QUIESCENT-LIE` |
| C11 | schema + rule | ①`not_started`/`succeeded`/`failed`/`cancelled_quiescent` ⇒ `executionQuiescent=true`（与 G1-4 `toolOutcome` 同一口径）；②`started_uncooperative` + `outcome_unknown` ⇒ `executionQuiescent=false`；③`completed_uncommitted` + `outcome_unknown` ⇒ `executionQuiescent=true`；④`quiescenceAttested=false` ⇒ `executionQuiescent=false`；⑤`executionQuiescent=true` ⇒ `quiescenceAttested=true`；⑥`owner_destroy` ⇒ `quiescenceAttested=false`。结构层钉常量，规则层再对每条 resolution 复核一遍 | `cancel:cr-n-attest-lie`、`cancel:cr-n-uncooperative-quiescent`（结构）、四个 `S-CANCEL-*` 正例（规则） |

---

## 5. 恢复不续跑（R1–R6）

崩溃/重启后看到的 turn 只能落三种结局：诚实封口（`settle_terminal_only`）、等新提交（`await_new_submission`）、或把结果未知的 operation 交给人工核对（`unknown` + `manual_required`，`reconcileOwner=next_start`）。**没有"自动接着跑"这一档**：恢复自己写 `reconciled` 会封死人工的合法落点（同一状态不可二次迁移）。恢复时**唯一**允许自动关闭的是 `durability.md` U5 那条窄路——只读核验 `matched` 且操作在白名单上，写 `reconcileOwner=current_process` + `evidenceRef` 且**不带** `attestation`；其余一律留给人工入口 `ipc-v1.md` 的 `operation.reconcile`，其结论是 `attestation=user_attested` 的用户自述，不是 `committed`/`verified`（D4.5-A1）。两者在记录与审计里分开（`operation_reconciled_by_evidence` vs `operation_reconciled`），产品面必须能看出区别。

| 规则 | 内容 |
|---|---|
| 恢复时零模型调用（`modelCallsOnRecovery` 结构常量 0） | 死亡螺旋的入口就是"重启后再调一次模型"，结构上不允许出现 |
| 恢复时零工具重跑（`toolRerunsOnRecovery` 结构常量 0） | 与 G1-2 U1 一致：未知副作用不自动重试 |
| 预算计数不重置（`budgetCountersPreserved` 常量 + 规则 B8：逐项单调不减） | 重启不退 token、不退已用降级次数（允许因 reconcile 补齐而增长） |
| 封口必须与终态记录一致（规则 R5） | settlement 的 state/codes 必须等于同 turn 终态；声称 completed 必须有在范围内 `verified` 的验证结果 |
| 已开始的 operation 不得被报成未开始（规则 R6） | 与 G1-2 U2"不谎称未执行"同一条 |
| 新提交才允许新动作（`newSubmissionRequired` 常量） | 用户要继续就再提交一次，形成新的 `submissionId`/`turnId` |

| 编号 | 层级 | 内容 | 负例 |
|---|---|---|---|
| R1 | schema | 恢复零模型调用、零工具重跑、必须新提交、不得允许模型调用 | `recovery-no-resume`（`n-model`、`n-rerun`、`n-nosub`、`n-allowed`、`n-notpreserved`） |
| R2 | rule | 同一 turn 跨重启的 token/尝试计数不下降 | `N-COUNTERS-RESET` |
| R3 | schema + rule | `settle_terminal_only` 必有 settlement；`await_new_submission` 不得已有 settlement | `n-nosettle` |
| R4 | rule | 恢复记录之后不得出现任何模型调用或工具启动 | `N-DEATH-SPIRAL` |
| R5 | rule | settlement 与终态一致；completed 必须有可解析的 `verified` | `N-COMPLETION-WITHOUT-VERIFICATION` |
| R6 | rule | 崩溃前已开始的 operation 不得被报成 `not_started` | `N-NOT-STARTED-LIE` |

---

## 6. 撤销语义裁决（U1–U8）

### 6.1 裁决：实现"撤销即分叉"最小单会话语义

BACKLOG `B-04` 要求二选一。**本契约选择实现**：撤销 = 在父分支上写一条 `branch` 事件，从被撤销 turn 的第一个事件之前分叉出一条新分支；历史只追加，不删除，不改写。理由与影响：

- 事件轨迹只增不改是 G1-2 不变量 5；"删除最后 N 条"会同时破坏轨迹与审计。
- 桌宠场景里撤销是高频操作，代码块/工具结果回溯比"整轮重开"更符合预期（EXECUTION-PLAN G1-7 的建议）。
- fork 语义在 G1-2 的事件封套里已经存在（`payloadBranch.reason=undo`、`forkedAtSequence`），不需要新增事件类目。

不选"明确不支持"这一支，但保留其作为**降级路径**：能力探针失败时零入口（§6.4）。这样"二选一"在发布物上也成立——要么真做，要么彻底不出现。

### 6.2 语义定义

| 项 | 契约 |
|---|---|
| 目标 | `targetTurnId`，其第一个事件的 sequence 为 `targetFirstSequence` |
| 锚点 | `forkedAtSequence = targetFirstSequence - 1`（规则 U4）：分叉点紧贴被撤销 turn 之前 |
| 新分支 | `forkedBranchId ≠ parentBranchId`，新分支 `sequence` 从 1 开始（`newBranchFirstSequence` 结构常量 1） |
| 历史 | `deletedHistory=false`（结构常量）：父分支保留原 turn 全部事件，可回放、可审计 |
| 不重跑 | `rerunTools=false`、`replayedModelCalls=false`（结构常量）；撤销后要继续，必须新提交（`newSubmissionRequired`） |
| 世界状态 | `externalEffectRollbackClaimed=false`（结构常量）：撤销改写对话，不回滚已发生的文件写入/外部调用 |
| 前置门 | `quiescenceGate`：目标 turn 已终态、执行已静止、无挂起审批（三者都是结构常量） |

**显式限制（不是占位）**：`targetFirstSequence` 最小值为 2。分支第一个 turn 之前没有可锚定的事件，因此"撤销该分支的第一个 turn"必须被**拒绝**并给出 `undo_anchor_absent`，而不是伪造一个 `forkedAtSequence=0`。这条限制写进 schema（`minimum: 2`），不是文档里的一句备注。

### 6.3 副作用不可撤销的诚实呈现

`sideEffectBasis` 必须列出被撤销 turn 涉及的操作（`operationId` + `effectClass` + 摘要 + `irreversible`）：

- `irreversibleEffects` 必须等于列表里 `irreversible=true` 的条数（规则 U5）。
- 只要有一条不可逆，就必须 `acknowledgedBy=user` 且 `disclaimerShown=true`——不能悄悄把"改了文件"撤销成"什么都没发生"。
- 撤销后 UI 必须区分"对话回到分叉点"与"磁盘/远端仍是撤销后的样子"。

### 6.4 能力探针与"无入口"规则

`undoCapability` 记录（结构约束，规则 U2/U8）：

| 字段 | 契约 |
|---|---|
| `source` | 结构常量 `capability_probe`：开关来自**可执行探针**，不是编译期常量或市场决策 |
| `probe` | `probeId` + `probeDigest` + `passed` + `checkedAt` |
| `enabled` | 探针通过 ⇒ true；不通过 ⇒ false |
| `uiEntryPoints` | `enabled=false` 时 **必须为空**（`maxItems: 0`）；`enabled=true` 时至少一项 |
| `cliSubcommandPresent` | 与 `enabled` 同步：禁用时不得留下隐藏子命令 |

因此"灰按钮/点了没反应/只在文档里存在"在结构上不可表达：禁用态没有任何入口可挂。规则 U8 另外抓住"探针失败却已经产生 fork 记录"的半成品状态。

### 6.5 规则 U1–U8

| 编号 | 层级 | 内容 | 负例 |
|---|---|---|---|
| U1 | schema | `semantics=undo_as_fork`；不删历史、不重跑工具、不重放模型、不声称回滚外部副作用；必须有探针结果 | `undo-fork`（`n-delete`、`n-rerun`、`n-rollbackclaim`、`n-noprobe`） |
| U2 | schema | 能力开关 ↔ 探针 ↔ UI/CLI 入口三向一致 | `capability:uc-n-noprobe/button/cli` |
| U3 | schema | 前置门三个常量；`targetFirstSequence ≥ 2`（首回合不可撤销） | `n-notquiescent`、`n-pendingapproval`、`n-firstturn` |
| U4 | rule | 锚点 = 目标首序号 − 1；分支不能自己是父；新分支序号从 1 | `N-WRONG-ANCHOR`、`N-SELF-PARENT-BRANCH`、schema 条目 `n-newbranchseq` |
| U5 | rule | 不可逆计数与列表一致；不可逆必须用户确认 + 免责声明 | `N-IRREVERSIBLE-SILENT`、`N-IRREVERSIBLE-COUNT` |
| U6 | rule | 分叉之后不得出现模型调用/工具重跑；撤销记录本身不得重放 | `N-UNDO-CALLS-MODEL` |
| U7 | rule | 分叉点必须落在目标 turn 之前且父分支保留被撤销事件（同一 `forkedAtSequence` 只能分叉一次） | 由 U4 + G1-2 `payloadBranch` 联合判定 |
| U8 | rule | 能力禁用时不得存在 fork 记录；存在 fork 记录必须有通过探针的能力记录 | `N-DISABLED-BUT-FORK-EXISTS` |

> `B-04` 的关闭条件是"二选一写入契约并由 UI/存储测试证明，无占位按钮"。本文件完成"写入契约"这一半；`UI/存储测试证明`属于 G2/G3 的实机证据，本批不声称已取得。

---

## 7. 规则编号总表与层级分工

| 命名空间 | 条数 | schema 强制 | 只能靠规则 | 说明 |
|---|---|---|---|---|
| L（终态同源） | 9 | L1、L2、L3、L6 | L4、L5、L7、L8、L9 | 投影一致性天然是跨记录规则 |
| F（finalization） | 12 | F1、F2、F3、F9 | F4、F5、F6、F7、F8、F10、F11、F12 | 次数/时间/分类跨字段 |
| C（取消） | 10 | C1、C2、C3、C4、C6 半 | C5、C6 半、C7、C8、C9、C10 | 矩阵完整性与聚合一致是跨记录 |
| B（预算） | 11 | B1、B2 | B3–B11 | 见 `budget.md` §9 |
| R（恢复） | 6 | R1、R3 半 | R2、R3 半、R4、R5、R6 | 续跑检测天然是跨记录 |
| U（撤销） | 8 | U1、U2、U3 | U4、U5、U6、U7、U8 | 锚点/计数/入口一致性 |
| X（跨契约） | 2 | — | X1、X2 | X1：本契约 `identity` 字段集与 G1-2 事件封套逐字段相等；X2：终态枚举/原因码正则/`finalizationAttempts` 边界/`completed⇒verificationId`/`cancelled⇒0` 与 `events.schema.json` 一致 |

"schema 过但契约不成立"是这套分层的重点：`prj-bad-code`、`fa-thinkingon` 的规则级负例都实测过 schema，必须由规则抓住。

---

## 8. 与其它契约的一致性

- **G1-1 身份**：每个记录都带 G1-1 作用域的 `identity`，字段集与 `events.schema.json` 的 `eventIdentity` **逐字段相等**（X1）；不新增 ID 种类。
- **G1-2 事件/持久化**：终态记录是 `turn_terminal` 事件载荷的超集（新增 `projectionDigest`、`finalization`、`loopExit`）；`completed⇒verificationId`、`cancelled⇒finalizationAttempts=0`、`reasonCode` 正则、`finalizationAttempts` 上界四项逐条相等（X2）。迟到结果、`outcome_unknown`、`unknown → reconciled` 全部沿用 G1-2 §3。
- **G1-4 工具**：`toolState` 的 `outcome` 取值复用 G1-4/G1-2 的五值枚举（`not_started/succeeded/failed/cancelled_quiescent/outcome_unknown`）；`cancelled_quiescent` 只能在该操作真的静止后使用；写租约释放纪律与 G1-4 的 `sideEffectScope` 一致。
- **G1-8 用量**：finalization 每次尝试的 `metering` 必须与 G1-8 的每请求 usage 账同一条记录，`budget.md` §5.1 只规定"哪部分计入哪个预算维度"。
- **G1-10 阈值**：本契约只固定维度、计价口径、触发顺序和收尾行为；任何数值上限都是候选值，冻结归 G1-10。

---

## 9. 反例：禁止自欺

G0-3 对应条目与本契约的落点：

| G0-3 | 反例 | 本契约的拦截点 |
|---|---|---|
| A-01 | reasoning-only+length 报"这轮没做成" | §3.2 分类表 + F3/F6 + `partialResultsRef`/`pendingItems` |
| A-02 | 面板/会话/job/journal 终态不一致 | §2.1 四视图 + L4/L5/L6 + `prj-bad-code`/`prj-job-running` |
| A-04 | 10/16 轮硬线 + 用量不可拆 | `budget.md` §7 + B1/B5/B11 |
| A-07 | 取消、恢复、副作用不确定 | §4 矩阵 + §5 恢复；C1–C10、R1–R6 |

必须显式拒绝的实现：

1. **把"合成取消结果"说成"工具已静止"。** A 格允许合成，B/C/D/E 格不允许。
2. **UI 收到 aborted 就释放写租约。** `leaseReleased ⇒ executionQuiescent`（C3）。
3. **取消后调一次模型"收尾"。** `modelCallsAfterCancel` 是结构零。
4. **把 unknown 改写成 not_started。** C2/C4 + R6。
5. **用 `completed` 表示"部分完成"，或用 `delivered_unverified` 顶替"部分完成"。** 两者都不是部分性的表达方式：L1 的第五态只证明答复已交付，部分性仍靠 `partialResultsRef` + `pendingItems` + 原因码。
6. **只断言 UI 一处终态。** L5 要求四视图同摘要。
7. **job 卡停在"正在组织回答"。** L6 把 `progressState` 固定为 `ended`。
8. **降级时偷偷把 max_tokens 从 2048 提到 4096。** F2 + F10。
9. **第二次降级。** F5 + schema 上界。
10. **重启后自动续跑，形成死亡螺旋。** R1/R4。
11. **重启后把预算清零。** R2 + B8。
12. **撤销 = 删事件。** U1 + G1-2 只增不改。
13. **撤销按钮存在但只改一个字段。** §6.4 零入口规则 + U8。
14. **把不可逆写入的撤销说成"已回滚"。** §6.3 + U5。
15. **用 mock 生命周期声称取消/恢复已验证。** fixture 是契约样例，不是运行结果；实机证据归 G2/G3/G5。

---

## 10. fixture 索引与机器判据

| 文件 | 覆盖 | 对应章节 |
|---|---|---|
| `fixtures/turn/terminal-same-source.json` | 四态 × 四视图同源；摘要向量；12 条 schema 负例 + 4 条规则负例 | §2 |
| `fixtures/turn/delivered-unverified.json` | 第五态 `delivered_unverified` 单记录合法样本 + 摘要向量；10 条 schema 负例（逐条只改一个语义字段）+ 0 条规则负例——L1/L2/L3 在第五态上全部落在结构层 | §2 |
| `fixtures/turn/finalization-bounded.json` | 有界 finalization、降级成功/失败、正常完成边界、取消不 finalize；10 条 schema 负例 + 6 条规则负例 | §3 |
| `fixtures/turn/cancel-boundaries.json` | 4 原因 × 6 工具状态 = 24 格矩阵；确定性摘要；11 条 schema 负例 + 6 条规则负例 | §4 |
| `fixtures/turn/budget-wrapup.json` | 10 轮有效进展不触发、重复指纹、用户预算收尾、验证优先、重启不重置；10 条 schema 负例 + 7 条规则负例 | `budget.md` |
| `fixtures/turn/recovery-no-resume.json` | 崩溃封口、等新提交、死亡螺旋、计数重置、谎称未执行；6 条 schema 负例 + 4 条规则负例 | §5 |
| `fixtures/turn/undo-fork.json` | 撤销即分叉（两个 turn）、无入口选择、不可逆副作用告知；10 条 schema 负例 + 7 条规则负例 | §6 |

所有 fixture 是 JSON，可被标准库 `json` 解析。`records` 必须全部通过 `turn-lifecycle.schema.json`；`invalidRecords[].rejectLevel="schema"` 必须被 schema 拒绝；`invalidScenarios[].ruleId` 声明的规则必须在给定记录集上真的报错。检查脚本按规则编号逐条断言，见 `evidence/g1/contracts/g1-7-report.md` 的附录。

---

## 11. 版本与回滚

- 契约版本：`schemaVersion="g1-turn-lifecycle-v1"`；fixture 版本：`fixtureVersion="g1-turn-fixture-v1"`。
- 终态枚举、原因码注册表、`finalizationAttempts` 上界、撤销语义四项属于对外语义，改变即递增版本并保留旧 fixture，不就地改口径。第五态 `delivered_unverified`（2026-11-17）按 W30-N07 裁决落地时走的是同一条纪律的另一半：它**新增**一个此前不可表达的值，旧四态记录与旧 fixture 的合法读法逐条保持不变，语义变更由 `crates/pet-types/baseline/contracts-semantic-baseline.json` 的修订记录承担（先声明再生成，不只擦字段）。旧读取器读到新值的表现是"未知枚举值"，不会被误解成某个既有状态，因此发布必须配套升级，版本不兼容时明确拒绝启动该组合，**不得**降译成 `completed`/`failed`。
- 回滚面：契约版本号 + fixture 集合。撤销若在 G2 实施时判定成本过高，唯一允许的降级是"把能力探针固定为 false 并发布零入口"，不是"保留按钮改成 TODO"。

## 修订记录

- 2026-11-10：G1-7 首版，状态 `ready-for-review`。与 `turn-lifecycle.schema.json`、`budget.md`、`fixtures/turn/**` 同步落地；撤销语义裁决为"撤销即分叉 + 无入口降级路径"（B-04 的契约侧一半）。
- 2026-11-17：W30-N07 裁决落地**第五终态 `delivered_unverified`**（`evidence/45/H0-W30-N07-DELIVERED-UNVERIFIED-RULING-2026-11-17.md`）：五态封闭（§1 不变量 2）、第五出口 `delivery_without_verification`（§1 不变量 4、§2.1 表）、原因码注册表新增 `delivered_without_criteria`（§2.2，必须带 `detail`）、退出码新增 5（§2.3）、规则 L1/L2 随五态改写、§3.1 进入条件补第五出口。新态只证明**答复已交付**，不证明目标达成 / 事实正确 / 产物合格；`completed` 继续专指独立验证通过，其 `verificationId` 非空要求与 `completed_verified` 唯一原因码要求**未放宽**。schema 三处（`events` / `turn-lifecycle` / `ipc`）同步扩展同一终态，冻结语义的变更由 `crates/pet-types/baseline/contracts-semantic-baseline.json` 的修订记录登记。
