# G1-3 IPC 协议 v1 与背压契约（ipc-v1）

状态：`ready-for-review`。本文件与 `ipc.schema.json`、`fixtures/ipc/` 共同构成 G1-3 契约。它**不描述产品实现状态**，也不代表任何运行实现已通过；所有"必须"是未来实现要被检查的行为，不是既有能力。

架构口径唯一来源是 `docs/plans/5.0-ARCHITECTURE.md` §6（IPC、事件、背压）与 §7.1（取消与静止的分离）；验收口径来源是 `docs/plans/5.0-ACCEPTANCE.md` T5（背压与恢复）与 T4（协议与安全）中与传输有关的部分。本文件只把其中与帧、握手、分流、attach、限额、控制面优先级有关的条款落成可机器校验的形式，不新增或修改架构决策。冲突时以 ARCHITECTURE 为准。

## 1. 范围与不变量

适用对象：`petcore`（GUI/CLI 客户端）与独立 Rust Harness 服务之间的唯一本机通道——Windows named pipe 或 Unix socket 上跑的 **JSON-RPC 2.0 over NDJSON**。

本文不覆盖：事件内容与持久化水位（G1-2 `durability.md`、`events.schema.json`）、工具/权限/审批的语义与二次决策（G1-4）、服务生命周期与启动仲裁的进程语义（G1-5）、turn 终态与预算分类（G1-7）、上下文与 cache epoch（G1-8）。本文只规定这些语义**如何安全地过线**，不重新定义它们。

不变量（任一被违反即为契约违例，不是配置项）：

1. **一帧即一行。** 一个 NDJSON 行必须是一个完整的 JSON 对象；帧计数、帧限额、控制面预留全按 1:1 计账。批处理数组不允许（F3）。
2. **先握手后说话。** 版本、能力、实例身份在第一帧确定；不匹配就明确失败，不静默降级、不 sniffing（H3）。
3. **durable 宁断不丢。** durable 帧永不丢弃、永不乱序；超配额就断链并要求重同步，因为丢一条 durable 帧等于伪造历史（C2）。
4. **可丢的东西必须证明丢了不缺口。** display 帧只能被"覆盖"（supersede），不能凭空消失；diagnostic 帧结构上不携带正文，丢了不可能让答案缺字（C3/C6）。
5. **attach 原子。** 高水位 H 的冻结与订阅注册在同一临界区完成，禁止"先读 history 后订阅"的丢事件窗口（A1）。
6. **旧游标必须明说。** 过旧、被清理、换 epoch、跑到未来，各有明确响应码与重同步要求；成功的空重放是违例（U5）。
7. **限额是分层硬顶。** 单帧/单连接/全服务/全局内存各自独立计账；任何单连接限额都不是 daemon 总预算（B6）。
8. **控制面不被数据饿死。** 取消、审批、响应走预留的控制道，入队代价与积压大小无关（K2）。
9. **ACL 是准入，不是授权。** 同用户 ACL 挡不住同用户进程；端点唯一创建、握手校验与请求级授权都是必需的（E6）。
10. **正文一致性由 durable 事件裁定。** display 是投影，diagnostic 是噪声；重连/重启后正文从 durable 事件重建（C5/C8）。

## 2. 端点、传输与威胁模型

### 2.1 Windows named pipe

- 端点每 profile **只创建一次**：第一个实例带 `FILE_FLAG_FIRST_PIPE_INSTANCE`，第二个**服务进程**创建同名管道必须失败（`ERROR_ACCESS_DENIED`），绝不"加入"已有端点（E1）。这是"端点唯一创建"的可执行含义：名字抢占在服务端被关死，而不是靠客户端自觉。
- 同一端点服务**多个客户端**：GUI、CLI 与 headless 必须能同时 attach 同一服务，因此同一个服务进程会为每个客户端**新增同一管道的实例**（新实例不带 `FILE_FLAG_FIRST_PIPE_INSTANCE`）。`nMaxInstances` 必须 ≥ `maxConnections + 1`（其中一个实例是常驻的待连接监听位），连接配额仍由 `maxConnections` 与 `-32022 connection_quota_exceeded` 执行。**`nMaxInstances = 1` 是把"每 profile 唯一服务"误写成"每 profile 唯一客户端"**，与 §9.1 的 `maxConnections = 6` 直接矛盾，已撤销（见修订记录）。
- DACL 取 deny-by-default，仅授予 `SYSTEM` 与**当前用户 SID**：

```text
D:P(A;;GA;;;SY)(A;;GA;;;S-1-5-21-1004336348-1177238915-682003330-1001)
```

  禁止出现 `WD`（Everyone）/`AU`（Authenticated Users）/`BU`/`IU`/`AN`。`OW`（Owner Rights）不算"当前用户"的替身：它按对象所有者解析，跨 profile 会被错误放大（E2）。
- 必须设置 `PIPE_REJECT_REMOTE_CLIENTS`，且永不设置 `PIPE_ACCEPT_REMOTE_CLIENTS`。**不默认开 TCP/WebSocket**；本契约没有"远程传输"这一形态，schema 里也没有它的形状（E3）。
- 管道名由 profile 身份派生（固定前缀 + `sha256(profileId)` 前 16 hex），不拼接任何用户可控文本（E4）。

### 2.2 Unix socket

- socket 目录 `0700`、socket 文件 `0600`、锁文件 `0600`，且不依赖进程 umask（显式 `chmod` 或 `open` 时给 mode）。
- 连接建立后校验对端凭据（`SO_PEERCRED`：uid/gid/pid），与 socket 文件属主比对；不跟随符号链接（`O_NOFOLLOW`）；陈旧 socket 只在存活探测失败后才 unlink，绝不 unlink 活着的服务（E5）。

### 2.3 威胁模型（如实声明）

| 攻击者 | 被挡住吗 | 靠什么 |
|---|---|---|
| 远程主机 | 是 | `PIPE_REJECT_REMOTE_CLIENTS`；Unix 不监听 TCP |
| 其他本地用户 | 是 | DACL 仅当前用户 SID；Unix 0700/0600 + peer uid 校验 |
| 同用户的其他进程 | **否** | 无从挡住：同用户进程本来就能打开这个管道、读这个运行目录。端点令牌只能挡"误连",挡不住"能读文件的人"（E6/E8） |
| 冒名端点（先建同名管道） | 是 | `FILE_FLAG_FIRST_PIPE_INSTANCE` + 握手校验 `instanceId/instanceEpoch`（E1/E7） |
| 客户端被冒充 | 部分 | 端点令牌 + 请求级授权；不是身份认证体系 |

因此：**ACL 与文件权限是准入控制（谁能连），不是授权（连上能干什么）。** 每个改动状态的方法在握手之后仍需通过会话级授权（G1-4 拥有规则）。把"管道是 owner-only，所以连上的就是用户"写进设计文档，等于给同用户攻击者留门。

端点令牌（可选）：服务启动时把一次性密钥写进仅属主可读的文件，客户端在 `hello.params.endpointToken` 带上。它挡的是"客户端误连到另一个 profile 的端点"和"其他用户"，以及"进程崩溃后残留的旧端点"；它**不挡**能读该文件的同用户进程（E8）。

### 2.4 客户端侧校验（E7）

客户端在发出任何改动状态的方法之前必须核对：

1. `hello` 返回的 `instanceId` 与本 profile 记录的一致；不一致 → `instance_mismatch`，不做任何写操作。
2. `instanceEpoch` 一致；只差 epoch → `epoch_changed`，丢弃本地投影后全量重同步。
3. 启用了端点令牌时提供令牌。

## 3. 帧封装：JSON-RPC 2.0

一帧 = 一个 NDJSON 行 = 一个 JSON 对象，形态是四种之一：请求（`method` + `id`）、成功响应（`id` + `result`）、错误响应（`id` + `error`）、通知（`method`，无 `id`）。方法目录是封闭的：

| 方法 | 用途 | 结果 `kind` |
|---|---|---|
| `hello` | 握手（必须是第一帧） | `hello` |
| `session.submit` | 提交用户输入（G1-1 幂等键） | `submit` |
| `session.attach` | 高水位 attach / 重连 | `attach` |
| `session.detach` | 释放订阅 | `detach` |
| `session.list` | 发现已有会话/分支（有界分页） | `sessionList` |
| `session.compact` | 手动 `/compact`：只压缩当前明确会话/分支，复用自动 compaction 路径 | `sessionCompact` |
| ↳ `session.compact` 的语义 | 参数 `{sessionId, branchId?}`；`sessionId` 必须是 namespaced id、`branchId` 若给也必须是，否则 `-32602`（`data.reason="invalid_session_id"` / `"invalid_branch_id"`）。省略 `branchId` 时会话唯一的当前历史头解析到它（recall/fork 声明指向的新头即使尚无本地事件也算当前头），多个不同历史头返回 `-32602`（`data.reason="branch_required"`，不猜分支）。复用自动 compaction 的切点选择、摘要请求、预算、持久事件与取消语义：只写一条已发布 `context_compaction`（`reason="manual"`），不创建普通 turn，不写用户/模型正文。主回合在跑或分支被占时返回 `-32002`（沿用分支 claim 拒绝，带 `runningTurnId`/`quiescencePending`），不排队；同一分支已在压缩返回结构化 `status="alreadyRunning"`；无历史或无可折叠边界返回 `status="empty"`；取消只停本次且不写压缩记录。成功返回 `sessionCompactResult`（`status="completed"`、`summaryRef`、`eventId`、`sequence`、`contextRevision`、`eventRange`、`summarySource` 等）。 | 规则 |
| `session.sideQuestion` | `/btw` 一次性只读旁路问答（不创建普通 turn，不写主会话 transcript） | `sideQuestion` |
| ↳ `session.sideQuestion` 的语义 | 参数 `{sessionId, branchId?, sideQuestionId?, question}`；`sessionId` 必须是 namespaced id、`question` 去除空白后非空，否则 `-32602`（`data.reason="invalid_session_id"` / `"empty_question"`）；可选 `branchId` 必须 namespaced（`"invalid_branch_id"`），省略时按会话唯一的当前历史头解析（recall/fork 声明指向的新头即使尚无本地事件也解析到它；多个不同历史头 ⇒ `-32602` + `data.reason="branch_required"` + `branches`；无历史的首回合落到默认 `branch:main`），不猜分支。可选 `sideQuestionId` 允许调用方预先生成 id 以便在响应前取消（活跃或保留在最近完成账本中的重复 id ⇒ `-32602` + `"side_question_conflict"`）。若同一身份（`sessionId` + `branchId` + `sideQuestionId`；取消时省略 `branchId` 则对该 session+id 任意分支通配）命中先前未知 id 取消留下的有界预取消 tombstone，prepare 直接得到权威 `cancelled`：不调用 provider、不占 active 容量，结果形状与 `side_question_started` / `side_question_cancelled` 事件语义与正常取消一致，且该 id 记入完成账本使紧随其后的重复 id 仍冲突。快照按 `(sessionId, branchId)` 隔离并以有界 LRU 只保留最近部分（每会话最多 4 个分支、全局最多 64 条）复用最近一次 cache-safe 主模型请求；首回合无快照、目标分支无快照或快照已淘汰时新鲜构建，一次模型响应；任何工具调用都以 `side_question_tools_denied` 拒绝且零副作用；问答不进主 `MessageHistory`/compact/goal/review，`side_question_*` 观测事件始终写到目标分支。并发有界：单连接最多 4 个、整个 harness 最多 8 个在途旁路问答，超限在注册前即以 `-32020 backpressure` 拒绝（`data.reason="side_question_backpressure"`，`data.scope="connection"` / `"harness"`，附 `limit`/`active`），主回合不受影响。返回结构化 `sideQuestionResult`，`status` 为 `completed`/`failed`/`cancelled`，`cache.usedSnapshot` 与 `cache.sourceTurnId` 说明快照来源。 | 规则 |
| `session.sideQuestionCancel` | 只取消一个在途 `/btw` 旁路问答（不动主 turn 或其他旁路） | `sideQuestionCancel` |
| ↳ `session.sideQuestionCancel` 的语义 | 参数 `{sessionId, sideQuestionId, branchId?}`，三个 id 均须 namespaced（否则 `-32602` + `invalid_session_id` / `invalid_side_question_id` / `invalid_branch_id`）。每个在途旁路请求注册独立 `CancelToken`、`(sessionId, branchId)` 归属与进程内 registration generation；只有尚未做出终态决定的请求（Running）可被取消：找到且归属相符 → 触发该 token 并答 `status="cancel_requested"`（重复取消 `alreadyRequested=true`）；一旦做出单一权威终态决定（Finalizing，包括 provider 已决定但最终事件仍等待分支发布门）或已进入有界完成账本 → `status="already_finished"` + `finalStatus`（`completed`/`failed`/`cancelled`），`cancelRequested=false` / `alreadyRequested=false`，既不改变终态也不触发 token，因此不会出现先答 `cancel_requested` 后结果却为 `completed` 的分裂收口。未知/重启后/已淘汰 → 回执仍为 `status="not_found"`，同时记录有界预取消 tombstone（键为 `(sessionId, branchId?, sideQuestionId)`；给出 `branchId` 只作用于该分支，省略则对该 session+id 任意分支通配）；tombstone 被下一次同身份 prepare 一次性消费、按 FIFO 上限淘汰，不会误伤不同 session/branch、不同 registration 或淘汰后的复用。归属不符（session 或给定 branch 不同）⇒ `-32602` + `data.reason="side_question_mismatch"`。连接关闭只按 registration generation 取消该连接自己启动且仍在运行的旁路问答（完成的绑定已移除），不误杀其他连接复用同一可见 `sideQuestionId` 的新请求。被取消的请求以 `status="cancelled"` 结果和 `side_question_cancelled` 事件如实收口。 | 规则 |
| `blob.read` | 读取已被事件引用的内容 | `blob` |
| `event.fetch` | 分页补历史（gap 修复、attach 超限） | `fetch` |
| `approval.respond` | 审批应答（两跳的第二个跳） | `approval` |
| ↳ 应答身份 | `approval.respond` 的 `identity` **必须**同时给出 `sessionId` / `branchId` / `turnId` / `operationId` / `requestId`，五者与 pending 条目自带的作用域**逐项相等**；缺任一维、或任一维不同 ⇒ `-32042 not_attached`，且**不消耗**那条 pending（答复了别人不能把真正的等待者作废）。只凭 `requestId` 应答在 2026-11-14 之后不再被接受（D4.5-A2：旧回合的视图曾在 120 s 窗口内批准新操作）。 | 规则 |
| `operation.reconcile` | 人工核对一件结果未知的 operation（唯一的人工关闭入口） | `reconcile` |
| ↳ 人工核对的身份与语义 | `identity` **必须**同时给出 `sessionId` / `branchId` / `turnId` / `operationId`；不拥有该 operation（另一个回合/分支/会话、未知 id）⇒ `-32042 not_attached`；operation 不是 `unknown`，或已被**不同**的说法关闭 ⇒ `-32002`（`data.reason="not_unknown"` / `"already_reconciled"`）。`reconcileOwner=user` 与 `attestation=user_attested` 是这条方法的常量（机器不能替人作证），`resolvedState` 之外还要有 `note` 或 `evidenceRef`。人工确认只记"用户已核对/我承担确认"：operation 落 `reconciled`，`tool_result` 仍是 `outcome_unknown`/`audit_only`，**不得**读成 `committed`/`verified`，也不得重放原 operation；恢复只收敛到 `unknown`+`manual_required`，不会自动写 `reconciled`（D4.5-A1）。 | 规则 |
| `turn.cancel` | 取消请求 | `cancel` |
| `turn.recall` | 把一条用户消息撤回：停回合 → 等真实静止 → 追加分支切换 | `recall` |
| ↳ `turn.recall` 的身份与所有权 | `identity` **必须**给出 `sessionId` + `branchId` + `turnId`，`turnId` 就是消息所属的那一回合；缺 `turnId` ⇒ `-32602`（`data.reason="identity_turn_missing"`，没有回合就无法做所有权核对），`anchorEventId` 为空 ⇒ `-32602`（`data.reason="anchor_missing"`）。锚点必须属于该 session/branch ⇒ 否则 `-32042 not_attached`（`data.reason="anchor_foreign"`）；不是 `user_intent` ⇒ `-32602`（`anchor_not_a_user_message`）；属于另一回合 ⇒ `-32602`（`anchor_turn_mismatch`）。这些**都在任何停止或写入之前**核对：一个名字不对的撤回不该顺手停掉正在跑的回合。 | 规则 |
| ↳ `turn.recall` 的三步与拒答 | 运行中的回合先经既有 `turn.cancel` 入口停下，然后等**真实** `executionQuiescent`；窗口（服务端策略，默认 5 s）内证不出来 ⇒ 结果 `status="not_quiescent"` + `refusal{reason:"not_quiescent"｜"execution_quiescent_unproven"｜"turn_not_settled"}`，**一条记录都不写**，客户端不得重发，可以稍后重试同一请求。日志再也支持不了这个切点（被保留策略扫掉、或同一切点已有别的头）⇒ `status="anchor_unrecoverable"` + `refusal.reason` 带上存储层自己的机器词。**拒答是结果不是错误码**：只有"身份不拥有"是 fault。 | 规则 |
| ↳ `turn.recall` 的成功形状与幂等 | `status="forked"` 时给 `branchId`（继续用的新分支）、`parentBranchId`、`fromTurnId`、`forkedAtSequence`（继承到的父分支最后一条，`0` 表示"父分支自己被 fork 出来的第 1 条消息"）、`anchor{eventId, sequence, turnId, contentDigest}` 与 `quiescence{cancelRequested, executionQuiescent, waitedMs}`；`refusal` 必为 `null`。新分支 id 是 `(session, 父分支, 锚点, 回合)` 的函数，所以重复请求**命名同一个分支**、只留一条 `branch` 记录（旧分支记录一条不删，继续可审计）。`contentDigest` 指向用户原文 blob，客户端用 `blob.read` 取回正文——本方法**不**代写草稿，也**不**碰任何文件（消息撤回不是文件 `/undo`）。 | 规则 |
| `task.read` | **一个** child 任务的状态 + 它自己的工具行（只读） | `taskRead` |
| ↳ child 的工具行为什么不走父的事件流 | 父回合的流里只有 `task.spawn` / `task.read` / `task.cancel` 三行事实与一句摘要（正文在 `outputRef` 的 blob 里）。child 的逐次工具调用是**它自己会话**的事实，塞进父的流等于替父回合伪造它没做过的调用，并让父的上下文为它付费。所以它有一条独立的只读出口：`task.read` 返回 `toolCalls[{tool, targetKind, target, outcome, errorClass, durationMs}]`——**没有参数正文**（参数是父已授权范围的一部分，不是 child 的传记），`target` 用的是内核自己的 `ToolTarget` 归一化目标。`toolCallsKnown=false` 表示这条答案来自 durable 记录（重启前的 child），此时空列表是"不知道"，不是"它一次都没调"。 | 规则 |
| ↳ `task.read` / `task.cancel` 的身份 | `identity` **必须**给出 `sessionId` + `branchId` + `turnId`，`turnId` 就是**父回合**：child 的所有权是 spawn 时记下的 `(parentTurnId, parentSessionId)`。缺 `turnId` ⇒ `-32602`（`data.reason="identity_turn_missing"`，无法做所有权核对）；child 属于另一个回合 ⇒ `-32042 not_attached`（`data.reason="not_your_child"`）。`operationId`/`requestId` **不要求**：一次读取/停止没有在应答任何 pending operation 或 request，要求它们只会逼客户端编一个服务端无法核对的值（与 `approval.respond` 那种"应答一个具体请求"的五维身份不是同一件事）。 | 规则 |
| `task.cancel` | **单独**停一个 child（不动回合） | `taskCancel` |
| ↳ 拒答是结果，不是错误 | `accepted=false` + `reason` 是业务答案：`already_settled`（已经终态，附 `phaseBefore`/`phase` 与它自己的结果摘要）、`unknown_task`（没有这个 id，此时 `phase="unknown"`，因为没有可报的状态；`settled`/`drained`/`quiescent`/`pending` 全为 false，`processesStillRunning` 为空）。只有"这个身份不拥有这个 child"是 **fault**（`-32042`），因为那是关于调用者的断言，不是关于 child 的事实。受理后 `settled`/`drained`/`quiescent`/`pending` 是四件不同的事：有终态记录 / settlement 已发布 / 它登记的进程此刻一个都证不出还活着 / 记录还没落地；`pending=true` 就是"取消已受理、记录没发布"那条路，此时保留 reservation，`note` 以 `quiescence_pending` 开头并说明是写入被拒还是发布没完成。`drained=false` 但 `pending=false` 是排空超时那条路。 | 规则 |
| ↳ `pending` 为什么在 schema 里 | 一次取消可能**只能**证明到"已请求、未落地"：settlement 的 durable 写入或结果 lane 的发布被拒时，child 仍是非终态、reservation 仍在账上。把这说成 `settled=true` 是伪造终态，所以 `taskCancelResult` 显式声明并**要求** `pending`；`additionalProperties=false` 意味着任何未声明的字段（历史上就是 `pending` 本身）都会让严格消费者失败。`quiescent` 只在终态、已发布、且**收尾时**登记表读不到任何存活进程时为真——终态行里有 survivor 时它必须为 false，`processesStillRunning` 给出那几行。 | 规则 |
| `task.resume` | 续跑**一个已终态**的 child，用它自己的身份 | `taskResume` |
| ↳ `task.resume` 的身份与语义 | 参数是 `{identity, taskId, prompt}`：`identity` 与 `task.read` **同一个**所有权断言（父回合的 `sessionId`+`branchId`+`turnId`；缺 `turnId` ⇒ `-32602` `identity_turn_missing`；不拥有 ⇒ `-32042` `not_your_child`），`prompt` **必填**（没有新指令的续跑就是把同一个 job 再跑一遍）。续的是**那一胎**：同一个 `childSessionId`、同一个角色/模型/连接快照、同一本请求账（`spent_by` 按 task id 记账，续跑不清零）。时间额度按**每次 run** 重新起算（上一轮的取消令牌不复用）。`status` 只有 `running`（现在开跑）与 `queued`（受理、等空闲槽，与任何一次启动同一条 FIFO，**不绕** cap）两种，`queued` 与 `status=="queued"` 是同一件事的两种写法。 | 规则 |
| ↳ 不可续是 fault，不是字段 | 仍在跑/排队（一个 job 不许跑两次）、`unknown`（无法证明副作用没落地）、以及重启后本进程不再持有那一格 —— 一律 `-32602` + `data.reason="not_resumable"` + `data.detail` 说明是哪一条，**不是** `-32603`（那是关于 child 的事实，不是 harness 的故障）。`task.resume` 不创建第二个 child，也不改行里的执行快照：重命名角色或换模型之后再续跑，跑的还是原来那一个。 | 规则 |
| `rewind.read` | 读某回合的可撤销记录（只读，带 `rewindAvailability` 六态） | `rewindRead` |
| `rewind.restore` | 恢复到某次撤销之前的状态；答的是**受理回执**，不是"已恢复完成" | `rewindRestore` |
| ↳ 可用性与过期 | `rewind.read` 顶层带 `rewindAvailability`（`available` / `expired` / `reclaimed` / `not_recorded` / `not_supported` / `unknown`），读者据此分辨"这条记录不存在"与"它被保留期回收了"。`rewind.restore` 对已过期记录答 `-32602` + `data.reason="rewind_expired"`，而不是假装恢复成功。 | 规则 |
| ↳ 分支被占 | 当 `(session, branch)` 上有一个**还没发布 `turn_terminal`** 的回合时，`rewind.restore` 答 `-32002 protocol_violation` + `data.runningTurnId`；上一个回合的副作用没能证明停干净时再带 `data.quiescencePending=true` 与一行 `data.hint`。**已经终态、只是任务收尾还没走完的 claim 不算占用**：那个窗口里 `rewind.restore` 照常受理——判据与 `turn.submit` 同一个（`RunningTurn::settled`），因为"刚看完结果不满意就撤回"正是这个功能的正常用法。同一处还有一条：重复同一个 `mutationId` 答 `duplicate: true`，而残留的**别的**回合的 claim 不算重复。 | 规则 |
| `background.list` | 本会话的后台服务清单（只读；含 ownerScope、保留状态、日志流摘要） | `backgroundList` |
| `background.read` | 读**一个**后台服务的日志流（有序块、可缺块、`blobRef` 可为 null） | `backgroundService` |
| `background.retain` | 把本轮启动的进程提升为会话级（用户的显式承诺，幂等） | `backgroundRetain` |
| `background.stop` | 停一个后台服务（幂等；`duplicate` 说明已经停过） | `backgroundStop` |
| ↳ 后台服务的所有权与保留 | `ownerScope` 是 `turn` 或 `session`：回合级进程在回合结束时按能证明的事实收口，会话级只在用户明确 retain 后跨回合存在。`lifetimeEnforced` / `cancelArmed` 是**必填**字段——"我承诺过会管"与"我真的挂了看门狗"是两件事，读者要能分辨。`background.read` 的 `blobRef` 允许 `null`：日志还在写的时候它不引用任何东西，这**不是**错误，也不该被读成"日志丢了"（缺失用 `missingChunks` / `blobError` 说）。参数是 `{identity, taskId, expectedRevision?}`，**不收** `turnId`：任务 id 自己带作用域，`expectedRevision` 为 `null` 或 `≥ 1`。 | 规则 |
| `lease.acquire` / `.renew` / `.release` / `.status` | 远程租约（G1-5 语义） | `lease` |
| `diagnostics.query` | 计数与队列快照 | `diagnostics` |
| `ping` | 保活与 epoch 探查 | `ping` |
| `server.shutdown` | 优雅停止（owner 才允许） | `shutdown` |

通知（服务端→客户端）：`event`（三类流量）、`approval.request`、`server.notice`。

规则：

- `jsonrpc` 恒为字符串 `"2.0"`（R1）；`id` 是字符串或整数，请求与成功响应上的 `id` 永不为 `null`（`null` 只出现在"无法回显 id 的解析错误"里）（R2）。
- 成功与错误互斥，`error.code` 必须是错误码表里的整数，`error.message` 非空，`error.errorName` 必填且与 `error.code` 按 §12 表一一配对（R3）。
- **业务结果不放错误码**：`late`、`auditOnly`、`truncated`、`quiescent` 都是 `result` 字段。把"turn 已结束"写成 error code 会让客户端重试一次本该只入审计的迟到应答（R4）。
- `params` 必须存在且是对象，不用位置参数数组；结果 `kind` 必须与被应答的方法匹配（R6——schema 管形状，这条规则管配对）。
- 同一连接上，改动状态的方法按到达顺序应答；重试不得让同一改动生效两次（R7）。
- 错误帧的 `error` 是封闭对象：只允许 `code`、`errorName`、`message` 和可选的 `data`（对象）；`errorName` 是 `RpcCode::name()` 的稳定机器名，服务端每个错误帧都会写出，兼容旧客户端时也不省略。
- 响应、`server.notice`、`approval.*` 属于**控制面**，不进数据队列（R8，见 §10）。

### 3.1 历史发现（`session.list`）

重启后本地索引可能丢失，客户端必须能重新发现"这个 profile 下已经有哪些会话/分支"。`session.list` 只做这件事，不代替 `session.attach`（不注册订阅、不重放事件）。

请求参数：`scope{profileId, backendId}` 必填、封闭对象；`cursor`（可选，`null` 从头上开始）；`limit`（可选，1..200，默认 50）。
结果：`{kind:"sessionList", scope, sessions[], nextCursor, hasMore}`。每条 `sessionSummary` 是：

| 字段 | 含义 |
|---|---|
| `sessionId` / `branchId` | 已存在的一对会话/分支标识 |
| `updatedAt` | 该分支最后一条事件的 `recordedAt` |
| `lastSequence` | durable 高水位（最后一条已提交的事件序号） |
| `lastPublishedSequence` | published 高水位；与上者不等表示还有未发布记录，**不是**"回合丢了" |
| `eventCount` | 该分支事件条数 |
| `terminal` | 该分支最近一条**已发布** `turn_terminal` 的 `{turnId, terminalState, recordedAt}`，没有则为 `null` |

规则：

- **P1 作用域**：`scope.profileId` 必须等于本连接所服务的 profile；否则 `-32041 unauthorized`（`data.reason="profile_scope_denied"`），且**不返回任何行**。用"空页"回答越权请求等于暗示"那个 profile 没有会话"。
- **P2 有界与分页**：结果按 `(sessionId, branchId)` 升序；`limit` 是 1..200 的硬上限；`nextCursor` 是上一页最后一条的 `sessionId|branchId`（namespaced id 不含 `|`，分隔无歧义），`nextCursor=null` 当且仅当 `hasMore=false`；翻页不重复、不遗漏。游标不是"两段 namespaced id"或 `limit` 越界时返回 `-32602`（`data.reason="bad_cursor"` / `"limit_out_of_range"`）：伪造游标只能在调用者自己的作用域内移动窗口，无法扩大范围。
- **P3 终态语义**：`terminal=null` 是"该分支还没有终态"，不得读作 completed；`lastSequence` 与 `lastPublishedSequence` 必须分别给出，客户端据此决定 attach 还是 fetch。

### 3.2 内容读取（`blob.read`）

`user_intent` 正文只在 `contentRef` 里，因此必须有一种**只能读到"本 profile 已经引用过的内容"**的读法。

请求参数：`scope{profileId}` 必填；`digest`（`sha256:<64hex>`）必填；`offset`（≥0，默认 0）；`maxBytes`（1..1048576，默认 262144）；`encoding`（`utf8`|`base64`，默认 `utf8`）。
结果：`{kind:"blob", blobId, digest, totalBytes, offset, bytesReturned, complete, nextOffset, encoding, text, base64, hashVerified, utf8BoundaryTrimmed}`。

规则：

- **P4 只读已引用的内容**：服务端必须能在**本 profile 的事件里**找到对该摘要有实际引用（`blobRef.digest`）才允许读。找不到 → `-32602 invalid_params`（`data.reason="blob_not_referenced"`）。方法参数是封闭对象，**没有路径参数**，因此它不是一个文件读取口。
- **P5 先校验再出字节**：读取前重算 sha256 并与地址比对；缺失或不符 → `-32603 internal_error`（`data.storageCode="blob_missing"` 或 `"storage_corrupt"`），绝不返回截断或未校验的正文。结果里 `hashVerified` 恒为 `true`。
- **P6 有界与 UTF-8 边界**：单次响应受 `maxBytes` 与 `maxFrameBytes` 双重约束。`encoding="utf8"` 时：整个内容必须本身是合法 UTF-8（否则 `-32602`，`data.reason="blob_not_utf8"`，`data.hint="retry with encoding=base64"`）；`offset` 必须落在字符边界（否则 `-32602`，`data.reason="offset_not_a_char_boundary"`），结束位置若切在多字节字符中间则回退到上一个字符边界并置 `utf8BoundaryTrimmed=true`；`nextOffset` 指向未读字节，**不丢字节也不产出非法文本**。若回退后一个字节都读不出（`maxBytes` 小于下一个字符的字节数），返回 `-32602`（`data.reason="max_bytes_too_small"`）——空块会让客户端原地空转。`encoding="base64"` 返回精确字节，不做边界修剪。`maxBytes` 本身合法但整帧会超过 `maxFrameBytes` 时返回 `-32602`（`data.reason="max_bytes_exceeds_frame"`，附 `requiredBytes`/`maxFrameBytes`），不下发一帧无法承载的响应。
- `offset ≥ totalBytes` 返回空块（`bytesReturned=0, complete=true, nextOffset=null`）：这是结果不是错误码，客户端不该重试。`offset` 原样回显，因此客户端能看出自己越过了 `totalBytes`。

### 3.3 逐请求用量（`usage.query`）

回合的 token/cache 不是"一个总数"：`contracts/context.md` §8 要求逐请求一行，且缺失报文必须显式。面板、气泡与 headless 都需要在**回合结束后**回答"这一轮花在哪"，而不是让客户端从事件流里再拼一遍（事件流会被保留窗口裁掉，也会被 2000 条重放上限截断）。

请求参数：`identity` 必填；`turnId`（可选；缺省为分支上最新的**已发布**终态）；`limitRows`（1..4096，默认 64）。
结果：`{kind:"usage", turnId, requests[], usageComplete, missingRequestIds[], truncated}`。

- `requests[]` 每行是 events 契约的 `usageBlock`（`requestId`、`attempt`、`usageSource`、`inputTokens`、`cachedInputTokens`、`writeTokens`、`outputTokens`、`epochId`、`cache{prefixEpochUnchanged, previousCachedInputTokens, cachedDelta, hitRate, previousInputTokens, cacheMissTokens, missKind}`、`providerRaw`（blobRef 引用，不是内联对象）、`missing{reason}`、`estimated{estimatorVersion,…}`、`contextComposition{windowTokens, reservedOutputTokens, systemPromptTokens, toolSchemaTokens, toolSchemaBasis, protocolOverheadTokens, prefixTokens, dynamicTailTokens, extraTokens, estimatedInputTokens, measured}`、`requestShape{intent, reasoningEnabled, toolsOffered, shapeChanges}`），顺序即记账顺序。**不返回任何聚合值**：可分解的行才是事实，总数由读者加总（L1）。`contextComposition` 是**可选**的：它把装配器已经收过的那一个估算拆成窗口的几段（形状与语义在 events 契约里声明，不在此处重述），其中 `measured{inputTokens}` 是 provider 自己的报告、有则优先，缺报为 `null` 而不是 0——实测仍只住在 `inputTokens`/`totalTokens`，估算一个字节都不进那两个字段。
- `usageComplete` / `missingRequestIds` 是产生方在写终点时给出的判定（L9），不由本层重新推导——两处各写一遍就是两套真相。
- **P7 按身份授权**：只服务 `identity.sessionId/branchId` 自己的回合。`turnId` 指向别的分支/会话时不返回那一轮的行（`data.reason` 说明），绝不用"最近一轮"顶替。**威胁模型与 `event.fetch` 同一条**：一个端点只服务一个 profile（`hello` 先校验 profile/instance），进程边界由命名管道/DACL 与单写者 lease 保护；因此本方法不额外引入跨 profile 的读口，也不把 `sessionId` 当作 ACL（把它当 ACL 才是 §11 第 7 条那个"管道是 owner-only 所以连上的都是用户"的错误推理）。
- **P8 诚实空与诚实短**：`turnId` 指定的回合没有终态（还在跑）→ `-32602`（`data.runningTurnId` 给出真正在跑的回合）；该回合的终态已被保留窗口裁掉 → `-32602`（`data.oldestAvailableSequence` + `resync`）——用"空列表"回答这两种情形，等于告诉客户端"这一轮没花钱"。
- **P9 有界**：`limitRows` 默认 64、上限 4096（长回合可读完整账本，单次响应仍有界）；被截断时 `truncated=true`，不静默截短。
- **P10 不泄漏凭据**：`providerRaw` 只以 `blobRef` 出现；本方法不内联任何 provider 原始对象，也不返回 argv/env。

## 4. 分帧（NDJSON 的边界在哪）NDJSON 的危险不在 JSON，而在"边界由对端决定"：

- 只接受 UTF-8；BOM 是 `framing_error`，不剥掉当没看见（F1）。
- `\n` 结束一帧；结尾的 `\r` 被剥离；空行与纯空白行**忽略并计数**，不当作错误帧（F2）。是否忽略空白行是明确选择：把它当错误，等于让一个爱写空行的客户端占满响应道。
- **`maxFrameBytes` 在解析之前按累计字节执行**；超限立刻 `frame_too_large` 断链并丢弃后续字节（F4）。先 parse 再量尺寸的实现已经分配了它本想拒绝的对象。
- **`maxParseDepth` 在扫描时增量执行**；文档级 `json.dumps` 之后再数深度的实现不合格（F5）。深度上限对"没有换行的深度炸弹"同样生效——这正是它必须增量而不能靠 `json.loads` 事后检查的原因。
- 非法 UTF-8 → `framing_error` 断链，不做有损解码（F6）。
- 行终止但 JSON 非法 → 一条 `-32700`（`id: null`）后断链（F7）。流位置已经不可信，继续读只是把错误放大。
- 合法 JSON 但不是对象 → `-32600` 后断链（F9）。
- **未终止的行永不执行**：EOF 或 `partialFrameTimeoutMs` 空闲 → `framing_incomplete` 断链（F8）。半帧是分帧 bug 的经典形态，也是"我以为你收到了"的来源。
- 服务端自己的出站帧同样受 `maxFrameBytes` 约束（F12）。超大的 display 帧只能靠 supersede 解决，不能靠把上限调大。
- 终止性错误之后，同一连接上再到达的字节一律忽略（F13）。
- 客户端发来的响应帧若 `id` 从不在飞（F10），入审计不执行；重复使用在飞 `id` 的请求（F11）回 `-32040 duplicate_inflight_id` 且不执行第二次。

## 5. 握手（hello）

客户端第一帧必须是 `hello`（H1），每连接恰好一次（H2）。

请求参数：`protocolVersion`、`minProtocolVersion`、`clientKind`、`clientVersion`、`features[{name, required}]`、`expectInstance{instanceId, instanceEpoch}|null`、`endpointToken|null`、`transport`。

响应结果：`protocolVersion`、`minProtocolVersion`、`maxProtocolVersion`、`instanceId`、`instanceEpoch`、`profileId`、`endpointId`、`endpointMode`、`featuresAccepted`、`featuresRejected[{name, reason, wasRequired}]`、`limits`，以及**实例自述**：`storeRoot`、`workspaceRoot`、`workspaceId`、`backendId`、`connectionId|null`、`serverPid`（后六项自 2026-11-18 起为必需键）。

为什么 `profileId` 不够：管道名是 `pet-harness-<sha256(profileId)>`，**与 root 无关**。同一个 profile 上"另一个 root 的实例"与"我要的那个"在传输层完全同形——2026-11-18 的验收批（H0-W75-G5-LEGACY-14）就是这样静默接上了一个 root 在 Temp、端点是真上游的孤儿实例，三次请求真的发了出去。所以连接建立之后，客户端**必须**拿上表六项与自己交给 `serve` 的启动声明（`--root` / `--workspace` / `--workspace-id` / `--connection-id`，外加它要用的 `backendId`）逐项比对；任何一项不符就**断开并拒绝使用这条连接**，原因里点名"这条连接属于哪个 root / pid / 启动时间"。比对的对象是路径或标识，不是凭据（H12 同一条规则）。

协商与拒绝：

| 情形 | 结果 | 之后 |
|---|---|---|
| 版本区间有交集 | 取双方最高公共版本，成功 | 连接继续 |
| 无交集 | `-32001 version_mismatch`，`data` 带双方区间 | 断链 |
| 必需 feature 未实现 | `-32005 feature_unsupported` | 断链 |
| 可选 feature 未实现 | 成功，`featuresRejected` 里 `wasRequired=false` | 连接继续 |
| 重复 hello | `-32004 hello_already_done` | 断链 |
| 未握手就发别的 | `-32003 hello_required` | 断链 |
| `expectInstance` 不同实例 | `-32051 instance_mismatch` | 断链 |
| 仅 epoch 不同 | `-32012 epoch_changed` | 断链，客户端全量重同步 |
| `helloTimeoutMs` 内没有任何帧 | 无响应直接关闭（`hello_timeout`） | 断开 |

补充：`minProtocolVersion <= protocolVersion` 且两者都形如 `ipc/<major>`（H9）；能力协商不是授权（H10）；`limits` 对那条连接**权威**，服务端照自己的表执行，不管客户端声明什么（H11）；`hello` 结果里没有任何机密，`instanceId` 是标识不是凭据（H12）；`featuresRejected.wasRequired=true` 出现在成功响应里是不可能的——那说明本应失败的握手被降级了（H4）。

## 6. 三类流量与"正文不缺字"

| 类 | 内容 | 可丢性 | 权威性 |
|---|---|---|---|
| `durable` | G1-2 事件封套（原样包裹）、审批对、状态迁移、终态 | **不可丢、不可乱序**；超配额断链 | 唯一事实来源 |
| `display` | 流式正文/思考/工具输出的显示投影 | **只能被覆盖**（supersede） | 非权威；终态时必须与 durable 一致 |
| `diagnostic` | 进度百分比、心跳、诊断日志行 | 可随时丢，丢帧计数上报 | 非权威；结构上没有正文字段 |

### 6.1 display 的覆盖（supersede）算术

display 帧携带 `stream`、`purpose`、`revision`（该 stream 自己的计数器）、`coversFromRevision`、`text`、`textDigest`、`complete`、`droppedSinceLast`。

`stream` 说的是"这是模型回复的哪一半"，`purpose` 说的是"这次请求是被要求做什么的"——两者不能互相推出。一个压缩了自己历史的回合会请模型为被切掉的那段写摘要，那份摘要是要跟压缩切点一起存档的，**不是发给人的消息**；同一条 `assistant_text` 上它和答案逐字节没有区别，所以只有 `purpose` 能分开它们。

- `purpose="answer"`：轮次请求或收尾请求，文本是 agent 自己说的话。
- `purpose="compactionSummary"`：压缩摘要请求，文本不是正文。客户端**不得**把它累加进助手正文，也**不得**拿它跟 durable 正文对账（那本来就不是正文）。
- **缺省即 `answer`**（schema 的 `default`）：这个字段出现之前录下的帧是答案。把缺省读成摘要等于静默丢正文，那是比"摘要混进正文"更坏的错。

- `mode="snapshot"`：`text` 是该 stream 截至 `revision` 的**全量**文本，因此结构上强制 `coversFromRevision=1`（schema 常量）。
- `mode="delta"`：`text` 是 `(coversFromRevision, revision]` 的增量。

服务端可以合并、可以丢帧，但**只有在后续帧把被丢内容重新覆盖时才可以**（C3）：丢掉的帧 `d` 合法，当且仅当存在一个后到的帧 `g`，它比 `d` 新（`g.revision > d.revision`，或同 revision 但 `g.mode="snapshot"`），且 `g.coversFromRevision <= d.revision`。

客户端侧对应规则（C4）：应用一帧要求 `已应用到 + 1 >= coversFromRevision`。出现洞就是 `display_gap_detected`：停止投影、从 durable 补 `event.fetch`，**绝不**把洞两侧的文本直接拼接继续显示。这条规则是"丢帧不得让最终正文缺字"的可执行形式：漏了第 3 段但第 4 段是覆盖式快照 → 无洞、文本完整；漏了第 3 段而第 4 段只是增量 → 报洞并补历史。

### 6.2 最终一致性

- 终态时刻，display 推导出的文本必须等于 durable `model_message` 文本块拼出的文本（C5）。断言不靠人眼，`fixtures/ipc/traffic-classes.json` 里两条文本都由检查脚本逐字节比较。
- `complete=false` 的 display 文本是**草稿**：可以显示，但必须标为草稿，不得被当成 turn 的答案持久化；重启或重同步后草稿丢弃，正文由 durable 事件重建（C8）。
- `diagnostic` 帧**结构上没有 `text` 字段**（`additionalProperties=false`）。这是刻意的：如果可丢帧能携带正文，丢它就必然缺字，规则再严也没用（C6）。
- display 的 `revision` 是独立计数器，永不与 durable `sequence` 比较（C10）。
- 可丢流量的限流必须**同时**限帧数与限字节（C9）。只限 fps 的限流不是背压：`traffic-classes.json` 里那个 20 帧×1 MiB 的场景，只限 fps 会放行 20 MiB/s，而字节预算是 256 KiB/s，差 80 倍。

## 7. 高水位 attach（原子移交）

请求：`session.attach`，参数含 `identity`、`cursor{mode, instanceId, instanceEpoch, sequence}`、`subscription{wantDisplay, streams, wantDiagnostics}`、可选 `guard{replayLimitEvents, replayLimitBytes}`。

响应：`subscriptionId`、`instanceId`、`instanceEpoch`、`highWatermark`(=H)、`replay{fromSequence, toSequence, events, truncated}`、`resumeFrom`(=H+1)、`displaySnapshot|null`、`bufferedBytes`。

流程（服务端）：

1. 进入临界区：读 `H = 该 (session, branch) 已发布的最后 sequence`；读 `≤ H` 的历史；**注册订阅，起点 H+1**；退出临界区。（A1）
2. 发送重放块；之后先冲订阅缓冲区里 `> H` 的事件，再转发实时事件。（A3）
3. 重放块必须覆盖 `(cursor, H]` 的**每一条** durable 事件，连续无洞，`fromSequence/toSequence` 与内容一致。（A2）
4. 重放被截短必须显式（`replay.truncated{reason, continueFromSequence}` 或 客户端 `guard` 限制）；安静地返回一段短历史等同于数据丢失。（A4）

只读历史列表可显式调用 `event.fetch`，设 `canonical: true`，用 `beforeSequence`
（可省略，省略取最新窗口）代替 `fromSequence`。canonical 不接受 `fromSequence` 或
`toSequence`；普通 fetch 不接受 `beforeSequence`，混用返回 `invalid_params`。
它只服务当前 head，返回 `kind: canonicalHistory`、升序 `events`、`nextBeforeSequence`
（最早返回位置；无更早可见记录时为 `null`）以及现有可见性坐标。事件保留原分支归属，
但 canonical 帧的 `sequence` 和 `envelope.sequence` **均为谱系位置**；封套不是原封不动的
持久化封套，不可用于 attach、实时补洞或投影。`visibleThroughSequence` 仍是 head 的分支内
可见性坐标。单页受事件数及帧大小限制；普通 attach 的 `replayBlock` 无 canonical 字段，
普通 fetch 和实时投影继续使用原分支内坐标。

为什么原子不可省：`fixtures/ipc/attach-high-watermark.json` 用同一个发布时间线跑两遍参考模型——原子移交与"先读 history 后订阅"。后者在两次操作之间发布的 13 号事件既不在重放里（> H），也不在缓冲区里（订阅还不存在），而客户端被告知 `resumeFrom=13`。它不是"丢了一条事件"（事件还在库里，`event.fetch` 能补），而是**服务端说了谎**：声称从这里开始，却不从这里开始。

拒绝与边界：

- 重放规模超过 `attachReplayEvents` / `attachReplayBytes` → 订阅**照常注册**，重放停在预算处并在应答里带
  `truncated = {reason: "client_limit" | "byte_budget", continueFromSequence, oldestAvailableSequence}`，
  客户端从 `continueFromSequence` 继续 `event.fetch` 分页（A5）。这是一条有界重放而不是断链：
  客户端拿到的是"分页"，不是"你漏了东西"。
- 重放期间订阅缓冲区超过可靠配额 → `-32020 backpressure`（`reason="buffer_overflow"`）+ 断链 + `resync=full_required`；绝不为了不溢出而丢 durable（A6）。
- 游标大于 H → `-32013 cursor_from_future`，无部分重放（A9）。
- 两个客户端同时 attach → 各自独立的订阅与 H，互不干扰（A8）。
- `H` 是 `(session, branch)` 内的量，不是全局计数器；跨分支借用一个全局 H 会为另一分支凭空重放事件（A12）。
- 允许至少一次投递（A7）：客户端按 `(session, branch, sequence)` 去重；出现 gap 用 `event.fetch` 修，绝不在有洞的状态下渲染。
- `displaySnapshot` 是便利投影，非权威（A10）：attach 时若携带，只是让 UI 立刻有东西可画；正文仍以 durable 为准。

## 8. 游标、保留窗口与 epoch

游标是五元组 `(instanceId, instanceEpoch, sessionId, branchId, sequence)`（U7）。五种结局，各有明确码与客户端动作：

| 情形 | 码 | data | 客户端动作 |
|---|---|---|---|
| 游标在保留窗口内 | 正常增量重放 | — | 继续 |
| 早于保留下限（按时间/条数老化） | `-32010 cursor_expired` | `oldestAvailableSequence`、保留策略 | `resync=full_required`：丢弃投影、从当前 H 重建 |
| 被显式清理（压缩/合并）删掉 | `-32010 cursor_expired`（与低于下限同一个码，`data` 里带 `oldestAvailableSequence`） | `oldestAvailableSequence` | 同上；本 build 不为"显式清理"单列一个码 |
| 上一个 instance epoch 的游标 | `-32012 epoch_changed` | 双方 epoch | 同上；序号跨 epoch 无意义 |
| 游标跑到了未来 | `-32013 cursor_from_future` | 当前 `highWatermark` | 同上；不等待 |

- **不允许**用"成功的空重放"回答上述任何一种（U5）。空重放与"你没有漏东西"在客户端不可区分，这是最容易被写成"看起来对"的伪实现。
- 重同步从服务端当前 H 开始，正文来自 durable 存储而不是某个缓冲区（U6）。
- 清理必须有界（U8）：慢订阅者不能把历史钉住无限久。硬顶之后服务端吊销该订阅并发 `server.notice{kind:"cursor_expired", resync:"full_required"}`，而不是无限保留。
- 清理不得在**同一次 attach 的重放范围内部**造洞（U9）：要么整段可服务，要么明确拒绝。游标 4、下限 8 → 拒绝；游标 7、下限 8 → 正常（8..H 全在）。

## 9. 限额族与全局背压

### 9.1 候选值（**未冻结**）

**每个键都必须有消费者。** 表里剩下的 15 个键各有代码在读、各有自己的超限行为；宣传一个本 build 无法强制的预算，比不宣传它更糟——客户端会按它排期，而服务端守护不了。§9.3 列出被撤销的 11 个键、撤销理由，以及那些资源现在真正靠什么兜住。这条规则由 `cargo run -p xtask -- check` 机械校验（键集 + 数字 + 读取者三项）。

下表的数值是**候选预算**，由 G1-10 冻结后才成为判据；`ipc.schema.json` 的 `limits` 结构、`fixtures/ipc/hello-handshake.json` 的 `limits`、`fixtures/ipc/backpressure-limits.json` 的 `limits` 与本表**必须逐键相同**：四处（本表、schema、握手 fixture、背压 fixture）一致是检查项，不是期望。

| 键 | 候选值 | 作用域 | 超限行为 |
|---|---|---|---|
| `maxFrameBytes` | 16 777 216（16 MiB） | 单帧 | `-32030 frame_too_large` + 断链 |
| `maxParseDepth` | 64 | 单帧 | `-32031 parse_depth_exceeded` + 断链 |
| `maxConnections` | 6 | 实例 | `-32022 connection_quota_exceeded` |
| `maxSessions` | 16 | 实例 | `-32023 session_quota_exceeded` |
| `maxSubscriptionsPerSession` | 4 | 会话 | `-32025 subscription_quota_exceeded` |
| `maxPendingApprovals` | 32 | 实例 | `-32026 approval_quota_exceeded`（turn fail-closed） |
| `reliableQueueFrames` | 4096 | 连接 | `-32020 backpressure`（`durable_overflow`）+ 断链 |
| `droppableBytes` | 4 194 304（4 MiB） | 连接 | 只丢 display/diagnostic（覆盖或丢弃） |
| `attachReplayEvents` | 2000 | 单次 attach | 重放截断到预算，应答带 `truncated.continueFromSequence`（不注册失败、不断链） |
| `attachReplayBytes` | 33 554 432（32 MiB） | 单次 attach | 同上（`truncated.reason = byte_budget`） |
| `maxDisplaySnapshotBytes` | 1 048 576（1 MiB） | 单帧 | 停止快照，改由 durable 重建 |
| `retentionEvents` | 10 000 | 分支 | 清理推进，游标老化 |
| `retentionSeconds` | 604 800（7 天） | 分支 | 同上 |
| `partialFrameTimeoutMs` | 30 000 | 连接 | `framing_incomplete` 断链 |
| `helloTimeoutMs` | 5 000 | 连接 | 无响应断链 |

### 9.2 分层关系（为什么单连接配额不是 daemon 预算）

三层，各自都有顶，而且都真的在读：

1. **单帧**：`maxFrameBytes` / `maxParseDepth`，解析前就判。
2. **单连接**：`reliableQueueFrames`（可靠道是 mpsc 通道，容量按帧计）与 `droppableBytes`（可丢道的字节预算）。
3. **实例配额**：`maxConnections` / `maxSessions` / `maxSubscriptionsPerSession` / `maxPendingApprovals`，各自有码、各自是准入判定。

**没有第四层"全局字节/内存账"。** 上一版的 `globalOutbound*` / `globalMemoryBytes` / `sessionWindowBytes` 从未有消费者，已按 §9.3 撤销。它们本来要挡的场景——6 条连接各自填满可靠道——现在只能被**如实说明**而不被**承诺**：实例最坏情况是 `maxConnections × reliableQueueFrames × maxFrameBytes`，这是一个**陈述数字**，不是运行时上限。要把这个数字变小，正确的做法是调小 `reliableQueueFrames` 或 `maxConnections`，而不是宣传一个不读的全局账。

### 9.3 被撤销的键，以及那些资源靠什么兜住

D4.5-A7 逐键审计（`evidence/45/D4.5-A7-RESOURCE-LIMITS-2026-11-14.md` §2）：下列 11 个键在
`crates/` 里除 `limits.rs` 外**没有任何读取者**，其中 3 个对应的错误码也没有产出路径。撤销它们，
而不是继续宣传：

| 撤销的键 | 撤销理由 | 那个资源现在靠什么兜住 |
|---|---|---|
| `reliableQueueBytes` | 可靠道是 mpsc 通道，按帧计容量；字节数从未被读 | `reliableQueueFrames × maxFrameBytes` |
| `controlReserveBytes` | 控制道是独立通道、固定 64 帧；字节预留从未被读 | 控制道与可靠道是两条不同的通道，数据洪峰占不到控制道的位置 |
| `globalOutboundBytes` / `globalOutboundFrames` | 没有实例级出站账；`QueueStats` 只是诊断读数 | `maxConnections ×` 单连接道，作为**陈述的最坏情况** |
| `globalMemoryBytes` | 没有任何代码测量内存或据此拒绝工作 | 逐帧上限、单连接两条道、exec 捕获上限（每流 1 MiB）、工具输出上限、provider 流上限（单行 8 MiB / 单响应 64 MiB） |
| `maxConnectionSharePercent` | 只喂给一个从未在启动时跑过的配置不变量 | 无——没有全局账就没有份额可算，随它的两个操作数一起撤销 |
| `sessionWindowBytes` | 没有按会话的内存账 | 同上 |
| `diagnosticFramesPerSecond` / `diagnosticBytesPerSecond` | 诊断可丢但没有限速实现 | `droppableBytes`：诊断风暴最多吃掉可丢道 |
| `maxUnconsumedInputs` | 没有入站队列可限：帧循环读一帧、处理完再读下一帧 | 结构本身 |
| `maxInflightRequests` | 有读取者但**永远打不中**：同一连接同一时刻只有一个在飞请求 | 帧循环本身；守卫保留为结构断言（`MAX_INFLIGHT_PER_CONNECTION`），不再对外宣传 |

随之撤销的错误码：`-32021 queue_full`（`global_outbound` 与在飞请求两个来源都不存在了）、
`-32024 memory_budget_exceeded`、`-32040 duplicate_inflight_id`。客户端映射表可以继续认识它们
（旧服务端可能发过），但本 build 不再产出。

### 9.3.1 入站与排队（保留部分）

- 连接/会话/订阅/未决审批各自有码（B5），都不表示"永远等"：无界面时审批超限让 turn **fail-closed**，
  而不是挂在那里等一个不会来的应答。
- 服务端**从不**为同一连接排第二个请求：读一帧 → 处理 → 写结果 → 再读。入站没有队列，也就没有
  入站队列上限要宣传。

### 9.4 控制帧字节上限

控制面帧（响应、取消回执、`approval.request`、`server.notice`、其它短通知）单帧上限 4 KiB，这是一条设计约束，由控制道自己的容量（64 帧）承载：`64 × 4 KiB = 256 KiB`。审批请求里的大对象（命令全文、目标清单）不进控制帧，只带摘要与引用——否则控制面自己会被一条大审批撑爆。

## 10. 控制面优先级（不被大历史流饿死）

三条道：`control`（响应、取消回执、审批、通知）、`reliable`（durable）、`droppable`（display/diagnostic）。

- **入站与出站是两套预算**：出站打满时 `turn.cancel` 仍必须被接收（K1）。拒收"停"是这类设计最常见的破口。
- 取消回执、`approval.request`、审批应答对应的响应、普通响应都进控制道（K2/K3/K4）。入队代价 O(1)：不看数据道积压长度、不扫描队列、不与数据帧共享队头。
- 控制道满了 → `control_overflow` 断链（K5）。丢控制帧比断链更糟：断链后客户端会重连并重投，丢帧则没人知道审批问过。
- 双向公平（K6）：控制优先，但连续 32 个控制帧后至少放行 1 个 durable 帧；否则一个爱发请求的客户端会饿死自己的事件流。durable 依然永不丢弃。
- 审批不能因为断线而丢（K7）：`approval.request` 是 durable 审批对的投递，重连后以同一个 `notificationId` 重投；过期由审批 owner（G1-4）判定，不由传输层判定。
- **诚实边界**：优先级保证的是入队与出队次序。一个从不读 socket 的客户端什么都收不到，任何协议都一样。所以 B10 的"cancel → ack"指标只在**正在读**的客户端上有意义；这条写在这里，避免以后拿"客户端不读"的场景解释指标不达标。

## 11. 反例：禁止自欺

以下每条都是已经出现或极易出现的伪实现：

1. **progress 丢帧不断链，文本永久缺字。** 增量帧被丢而没有后续覆盖，客户端把两段拼起来显示。
2. **30fps 合帧限频不限字节。** 帧数达标、字节爆表；`traffic-classes.json` 用 20 MiB/s 把它算出来。
3. **每连接 32 MiB 被当成 daemon 总预算。** 六条连接 = 192 MiB，全局预算 128 MiB。
4. **"先读 history 后订阅"。** 两次调用之间的发布事件永久缺席，而 `resumeFrom` 声称从 H+1 开始。
5. **过旧游标返回成功空重放。** 客户端以为"没有新东西"。
6. **版本不匹配时猜一把。** 试着按老格式解析，成功就当兼容。
7. **把 SID ACL 当应用级授权。** "管道是 owner-only，所以连上的是用户"。
8. **`hello` 之后不校验实例。** 客户端连到另一个 profile（或**同一个 profile、另一个 root**）的端点并开始写。只比 `profileId` 是不够的：管道名只哈希 profile，root 不参与；必须按 §5 的六项实例自述逐项核对（2026-11-18，H0-W75-G5-LEGACY-14）。
9. **半帧被当成空帧跳过。** 或者先执行再说"没收到新的"。
10. **深度上限在 `json.loads` 之后数。** 拒绝是对的，但内存已经花掉了。
11. **控制回执排在大历史后面。** 用户点了停止，界面 3 秒后才变。
12. **审批走数据道。** 大重放期间审批请求被延迟到过期。
13. **把审批超时算在传输层。** 传输层断言"没收到应答"，而审批 owner 才是判定者。
14. **取消回执里写 `quiescent=true`。** 逻辑终态不等于执行静止（ARCHITECTURE §7.1）。
15. **`error.code` 承载业务结果。** "turn 已结束"变成客户端会重试的错误。
16. **出站帧不受 `maxFrameBytes` 约束。** 服务端成为唯一违反自己分帧规则的一方。

## 12. 错误码

标准 JSON-RPC 码与 `-32000..-32099` 保留段。`ipc.schema.json` 的 `errorCode.enum` 与本表必须**同集合**（检查脚本比对）。

| 码 | `errorName` | 何时 | 连接 |
|---|---|---|---|
| -32700 | `parse_error` | 行内不是合法 JSON | 发一帧后断开 |
| -32600 | `invalid_request` | 合法 JSON 但不是帧 / 基本形状不合法 / 批处理数组 | 通常断开 |
| -32601 | `method_not_found` | 方法不在 ipc/1 目录 | 保持 |
| -32602 | `invalid_params` | 形状对、参数不合法 | 保持 |
| -32603 | `internal_error` | 服务端内部错误 | 视情况 |
| -32001 | `version_mismatch` | 版本区间无交集 | 断开 |
| -32002 | `protocol_violation` | 违反帧序/状态机（如无附着就发状态方法） | 通常断开 |
| -32003 | `hello_required` | 握手前发别的方法 | 断开 |
| -32004 | `hello_already_done` | 第二条 `hello` | 断开 |
| -32005 | `feature_unsupported` | 必需能力缺失 | 断开 |
| -32010 | `cursor_expired` | 游标早于保留下限 / 慢订阅被吊销 | 视情况 |
| -32012 | `epoch_changed` | 游标属于旧 epoch | 断开 |
| -32013 | `cursor_from_future` | 游标大于 H | 保持或断开 |
| -32020 | `backpressure` | 可靠道超限 | 断开（`durable_overflow`） |
| -32022 | `connection_quota_exceeded` | 连接数超限 | 拒绝新连接 |
| -32023 | `session_quota_exceeded` | 会话数超限 | 保持 |
| -32025 | `subscription_quota_exceeded` | 每会话订阅超限 | 保持 |
| -32026 | `approval_quota_exceeded` | 未决审批超限 | 保持（fail-closed） |
| -32030 | `frame_too_large` | 单帧字节超限 | 断开 |
| -32031 | `parse_depth_exceeded` | 解析深度超限 | 断开 |
| -32032 | `framing_error` | UTF-8/BOM/非法 JSON 等分帧错误 | 断开 |
| -32041 | `unauthorized` | 请求级授权拒绝（G1-4 判定） | 保持 |
| -32042 | `not_attached` | 未 attach 就使用会话态方法 | 保持 |
| -32043 | `approval_already_resolved` | 重复应答已闭合的审批 | 保持 |
| -32051 | `instance_mismatch` | 实例身份不符 | 断开 |

本表只列**本 build 会产出**的码；第二列 `errorName` 就是错误帧里的必填 `errorName`，与 `errorCode` 同集合且一一配对。撤销的七个码分两组：`-32021 queue_full`、
`-32024 memory_budget_exceeded`、`-32040 duplicate_inflight_id` 随 §9.3 的键一起撤销；
`-32011 cursor_pruned`、`-32014 attach_overrun`、`-32044 approval_expired`、`-32050 endpoint_denied`
是**从来没有产出路径**的码（前者并入 `cursor_expired`，后者改为有界重放 + 分页；审批过期与端点拒绝对
本 build 而言没有区分出的条件）。没有那条路径，就没有那个码。客户端映射表可以继续认识它们
（旧服务端发过），但服务端不再产出。

`session.list` / `blob.read` **不新增错误码**，复用既有码并按 `data.reason`/`data.storageCode` 区分：跨 profile 的 scope → `-32041`（`profile_scope_denied`）；未被任何事件引用的摘要 → `-32602`（`blob_not_referenced`）；offset 落在多字节字符中间 → `-32602`（`offset_not_a_char_boundary`）；已引用但字节缺失/摘要不符 → `-32603`（`storageCode`）。

## 13. 版本、兼容与回滚

- 协议版本 `ipc/<major>`，v1 为 `ipc/1`。能力靠 feature 列表协商，不靠 minor 版本号，因此没有"猜 minor"的余地。
- 规则：**不匹配就明确失败**。服务端不尝试按旧格式解析（无 sniffing），也不因为客户端声称支持就放宽自己的限额。
- 回滚面：`protocolVersion` 与 `minProtocolVersion` 协商 + 契约版本号递增。降级到不支持的版本是显式错误，不是"尽力兼容"。
- 与其它版本面（store format、tool schema、provider capability）**分开演化**，四条线互不代理。
- 本契约尚未验收，`ipc/1` 仍指"首个待验收版本"；验收之后再改字段语义必须递增版本并保留旧 fixture。

## 14. 机器判据与 fixture 索引

fixture 在 `fixtures/ipc/`。它们表达**期望行为**，不表示任何产品实现已运行或通过。检查脚本是**契约参考模型**（分帧器、投影器、attach 状态机、记账器、队列调度器、游标解析器），不是产品实现；全部以 heredoc 形式运行，原文抄在 `evidence/g1/contracts/g1-3-report.md` 附录里，未入库（写入范围所限）。

| 文件 | 覆盖 | 对应 |
|---|---|---|
| `rpc-envelope.json` | 16 条正帧 + 13 条 schema 负例 + 5 条规则负例 + 帧序正反例；durable 帧内封套**原样**过 G1-2 schema | §3、R1–R7、C7、F10/F11/F13 |
| `hello-handshake.json` | 握手请求/结果、9 个协商情景（含无交集、必需能力缺失、重复握手、提前发方法、实例/epoch 不符、超时无帧）、限额定值表 | §5、H1–H12 |
| `history-api.json` | `session.list` / `blob.read`：分页、跨 profile 拒绝、未引用摘要拒绝、篡改/缺失 blob、UTF-8 边界与 base64 |
| `endpoint-binding.json` | Windows 管道单实例与 SDDL、Unix 0700/0600/对端凭据、威胁模型声明、11 条只违反一条规则的错配 | §2、E1–E9 |
| `framing-limits.json` | 17 条字节流（CRLF、空行、半帧、EOF、空闲超时、BOM、非法 UTF-8、非法 JSON、批处理数组、超长、等长、深度 64/65、无换行深度炸弹、终止后字节）+ 3 条出站帧预算 | §4、F1–F13 |
| `traffic-classes.json` | 三类流量；6 个投递情景（全覆盖、被覆盖的丢帧、未被覆盖的丢帧→报洞、重连只收快照、草稿非终态、重复帧）+ 3 个诊断/限流情景 + durable 溢出 | §6、C1–C10 |
| `attach-high-watermark.json` | 12 个 attach 情景；其中 3 个同时跑**原子**与**朴素**两个参考模型并对比丢事件 | §7、A1–A12 |
| `cursor-epoch.json` | 10 个游标情景（窗口内、老化、清理、旧 epoch、别的实例、未来、慢订阅吊销、清理边界两侧、重同步来源）+ 3 条非法 attach 结果 | §8、U1–U9 |
| `backpressure-limits.json` | 26 项限额定值 + 10 个记账情景 + 4 条配置不变量 | §9、B1–B12 |
| `control-priority.json` | 9 个调度情景（满可靠道下的取消/审批/响应、入站独立、控制道溢出、双向公平、断线重投、大重放中的取消、诊断不上控制道） | §10、K1–K7 |

规则层级对照（哪条是结构、哪条只能靠规则）：

| 编号 | 主题 | 层级 |
|---|---|---|
| E1–E4 | 端点唯一创建（首个实例带 FIRST_PIPE_INSTANCE）、多客户端多实例、DACL 收窄、拒绝远程、名字派生 | 规则（fixture 可判，含 SDDL 解析） |
| E5 | Unix 权限与对端凭据 | 规则 |
| E6/E8 | ACL 非授权、令牌边界 | 规则（声明必须诚实） |
| E7 | 客户端实例校验 | 规则 |
| E9 | 重启可见性 | 规则 |
| F1/F2/F4/F6/F7/F9/F12/F13 | 分帧边界 | 规则（参考分帧器可判） |
| F3 | 批处理拒绝 | schema（数组不是帧） |
| F5 | 深度增量执行 | 规则 |
| F8 | 未终止行不执行 | 规则 |
| F10/F11 | 未知 id 响应、重复在飞 id | 规则 |
| H1/H2/H3/H6/H8 | 握手次序与失败方式 | 规则（参考握手可判） |
| H4/H5/H9/H11 | 能力拒绝、结果完整性、版本形式、限额权威 | schema（`wasRequired` 与 limits 必填） + 规则 H4 |
| H7/H10/H12 | 握手前禁方法、能力非授权、无机密 | 规则 |
| R1/R2/R3/R5/R6（形状） | 封装结构 | schema |
| R4/R6（配对）/R7/R8 | 业务结果不进错误码、kind 配对、顺序、控制面 | 规则 |
| C1/C2/C3（快照常量）/C6（无 text 字段）/C7（sequence 字段存在） | 流量类别与结构 | schema + 规则 |
| C4/C5/C8/C9/C10 | 洞检测、终态一致、草稿、字节限流、计数器独立 | 规则（参考投影器可判） |
| A2/A3/A4（truncated 形状）/A10/A11 | 重放完整性、resumeFrom、截短显式、快照非权威、实例回带 | schema + 规则 |
| A1/A5/A6/A7/A8/A9/A12 | 原子性、超限、溢出、去重、并发、未来游标、分支作用域 | 规则（参考 attach 状态机可判，含原子/朴素对比） |
| U1 | 游标老化 → `cursor_expired` 带可用下限 | 规则 |
| U2 | 显式清理 → `cursor_expired` 带 `oldestAvailableSequence` | 规则 |
| U3 | 跨 epoch / 跨实例 → `epoch_changed` / `instance_mismatch` | 规则 |
| U4 | 游标超过 H → `cursor_from_future` | 规则 |
| U5 | 拒绝不得伪装成成功空重放 | 规则 |
| U6 | 重同步从 durable 存储重建 | 规则 |
| U7 | 游标是五元组，跨 epoch 无意义 | 规则 |
| U8 | 清理有界，慢订阅者被吊销 | 规则 |
| U9 | 清理不得在单次重放范围内部造洞 | 规则 |
| B1 | 每个预算都是硬顶且有自己的码 | 规则 |
| B2 | 帧字节与解析深度在解析前/中执行 | 规则 |
| B3 | 单连接可靠道超限断链 | 规则 |
| B4 | 单连接可丢道超限只丢可丢帧 | 规则 |
| B5 | 单连接份额不得超过全局出站预算的 25% | 规则（配置不变量可算） |
| B6 | 全局出站字节/帧与总内存独立成账 | 规则（记账可算） |
| B7 | 准入先查全局账，拒绝是显式码 | 规则 |
| B8 | 未消费输入超限回 `backpressure` | 规则 |
| B9 | 连接/会话/订阅/审批/在飞各有专码 | schema（limits 必填）+ 规则 |
| B10 | 可丢流量同时限帧与限字节 | 规则 |
| B11 | 控制预留准入时计入，数据道不可占用 | 规则（配置不变量可算） |
| B12 | 数值是候选预算且三处一致 | 规则（三方比对） |
| K1–K7 | 控制面优先级 | 规则（参考调度器可判） |

### 14.1 从契约到验收（T5 / T4）

- **T5「UI 完全不读」**：§9 的可靠道与可丢道分离 + `durable-backlog-over-quota`（断链而非丢帧）+ `backpressure-limits.json` 的全局账。
- **T5「progress 连续丢帧」**：§6.1 的 supersede 算术 + `rev3-dropped-but-superseded`（不断字）与 `rev3-dropped-without-supersede`（报洞）两条对照。
- **T5「历史读取与实时事件并发」**：§7 的原子 attach + `attach-high-watermark.json` 的原子/朴素对照（后者在同一时间线上真的丢 13 号事件）。
- **T5「慢 UI 重复帧/缺帧」**：A7 去重 + `duplicate-frame-ignored`、`live-gap-repaired-by-fetch`。
- **T5「断线中的审批」**：K7 重投 + `approval-survives-disconnect`（同 `notificationId`）。
- **T5「服务换 instance」**：§8 的 `epoch_changed` + `attach-after-restart`、`cursor-from-previous-epoch`。
- **T4「半帧/超长/深嵌套/旧游标/错版本」**：`framing-limits.json` 17 条字节流 + `cursor-epoch.json` + `no-overlap-version`。

数值判据（B5/B10/B11 等）属 `5.0-ACCEPTANCE.md` §1.2 的候选预算，由 G1-10 冻结；本契约只固定**阈值被触发时的行为**，不宣称任何实测数字。

## 15. 与 G1-1 / G1-2 的一致性

- 身份字段逐字段等于 G1-1 `identity.schema.json` 的 `identity`（`profileId/instanceId/instanceEpoch/backendId/sessionId/branchId` 必填，`turnId/requestId/operationId/petId/origin` 可选）；`namespacedId` 正则原样复用，不新增 ID 种类。
- `session.submit` 的结果直接复用 G1-1 `$defs.acceptanceReceipt`（字段名与必填集一致，检查脚本断言字段集相等）；幂等键仍是 `(profileId, backendId, sessionId, branchId, submissionId)`，冲突仍是 `submission_conflict`。IPC 不重复实现接受语义。
- durable 帧**不重定义**事件封套：`params.envelope` 就是 G1-2 事件对象，检查脚本把每条 durable 帧的封套拿去过 `events.schema.json`；`params.sequence` 必须等于 `envelope.sequence`，`params.identity` 必须等于 `envelope.identity`（C7）。
- 审批对、终态、`outcome_unknown` 的语义全在 G1-2/G1-4/G1-7，本契约只负责"能过线且不被饿死"。
- 取消的语义（`cancel_requested` ≠ `execution_quiescent`）来自 ARCHITECTURE §7.1：`cancel` 结果里 `quiescent` 在 schema 中是 `const false`，回执永远不假装静止。

## 16. 本契约不声称的东西

- **没有产品实现，没有实测数字。** fixture 是期望行为；`limits` 是候选预算。所有"≤/≥"都是契约要求，不是测量结果。
- **没有做过真实攻击测试。** SDDL 解析、对端凭据这些是配置契约；"其他用户连不上"必须由 G2/G6 在真实环境验证。
- **Windows 命名管道的拒绝行为只验证了一部分（R2 实测更新）。** 已实测：第二个服务进程创建同名管道的拒绝（`ERROR_ACCESS_DENIED`）、多客户端并发（3 个客户端各自 attach/submit/cancel，其中一个断线不影响其余）、以及端点 DACL 读回后只有 `SYSTEM` + 当前用户 SID。**未实测**：`PIPE_REJECT_REMOTE_CLIENTS` 在真实远程客户端上的拒绝码（需要第二台机器或远程管道名），以及非当前用户的本地账户被拒（需要另一账户会话）。
- **参考模型不是产品实现。** 分帧器/投影器/attach 状态机/记账器/调度器都是为本契约写的对照实现，用来证明规则可判、且反例真的会失败；它们不证明任何产品代码正确。
- **没有覆盖加密传输。** 本机 IPC 不走 TLS；威胁模型里"同用户进程可见"是明写的，不靠加密掩盖。

## 修订记录

- 2026-11-10：G1-3 首版，状态 `ready-for-review`。与 `ipc.schema.json`、`fixtures/ipc/` 9 个 fixture 同步落地。
- 2026-11-10（首轮自检后）：`errorCode` 补 `-32014 attach_overrun` / `-32025` / `-32026`；limits 增 `sessionWindowBytes` 使内存总账可算；`limits` 三方一致性（schema/握手 fixture/背压 fixture）纳入检查。
- 2026-11-10（R2 历史/内容 API，增量修订）：新增两个方法 `session.list`（有界分页发现会话/分支）与 `blob.read`（只读本 profile 已引用内容，校验哈希/大小/UTF-8 边界）。**纯增量**：既有字段、枚举值、limits、错误码一个都没改，旧客户端不受影响；`methodName` 目录与 `resultUnion` 增加两项，故 `contracts/ipc.schema.json` 与冻结语义摘要按流程更新（`contracts-semantic-baseline.json` 的 `ipc` 条目，原因记录在 `revisions`）。对应 fixture：`fixtures/ipc/history-api.json`。
- 2026-11-10（R2 传输收口，最小修订）：撤销 `nMaxInstances = 1`。原文把"端点唯一创建"与"端点只服务一个客户端"混成一条，导致 GUI/CLI/headless 无法同时 attach 同一服务，且与 §9.1 的 `maxConnections = 6` 自相矛盾。现拆成两条：**唯一创建**（首个实例带 `FILE_FLAG_FIRST_PIPE_INSTANCE`，第二个服务进程失败）与**多客户端多实例**（`nMaxInstances ≥ maxConnections + 1`，连接配额仍由 `maxConnections` / `-32022` 执行）。`ipc.schema.json` 与 `limits` 未变，无需重新生成；对应 fixture `fixtures/ipc/endpoint-binding.json` 同步更新（负例从"实例数 > 1"改为"缺 FIRST_PIPE_INSTANCE 标志"）。
- 2026-11-14（D4.5-A7 retention 裁决，数值修订）：`retentionEvents` 的**默认值**从 100 000 降为 **10 000**，`retentionSeconds` 不变（604 800）。依据是 A7 的实测：工作集是 O(保留事件数)，200 回合的默认窗口组在回合 100→200 之间边际 ≈6.6 KB/事件，旧默认对**单分支**就隐含约 0.65 GB，而这个数字从来没有被实测过。**只改默认值**：`Store::prune` 的算法、逐 pass 有界、`retention_floors`/`log_pruned` 审计、未发布/活跃 turn/最新 compaction/blob 引用/读租约的保护、`-32010 cursor_expired` 与 attach 有界重放 + `continueFromSequence` 全部不变；显式声明的窗口（如 100 000）仍是调用方的，不被夹到默认。fixtures（`hello-handshake`/`backpressure-limits`/`cursor-epoch`/`attach-high-watermark`）与 §9.1 表同步；`ipc.schema.json` 只有最小值约束，未变。
- 2026-11-13（D3-G1/G2 缺口收口，增量修订）：①`retentionEvents`/`retentionSeconds` 从"随 hello 广告、无消费者"变成 store 真正执行的保留窗口：`Store::prune` 只删**已发布 + 回合已终态 + 低于该分支最新活跃回合**的记录，逐 pass 有界，删前在同一事务写 `retention_floors` 与 `log_pruned` 审计；游标低于下限时 `-32010` 的 `data` 现在带产生下限的 `retention` 策略（U1 原本就要求，此前只给了 `oldestAvailableSequence`）。②新增只读方法 `usage.query`（§3.3）：`methodName` 目录与 `resultUnion` 各加一项，行形状复用 events 契约的 `usageBlock`（不在此契约重述），返回的行与 `turn_terminal.usage` 同源。纯增量（既有字段/错误码未变），`ipc.schema.json` 与冻结语义摘要按流程更新（`contracts-semantic-baseline.json` 的 `ipc` 条目，原因记录在 `revisions`）。
- 2026-11-23（消息撤回 R1B，纯增量）：新增一个方法 `turn.recall`。产品要"把这条发错的消息拿回来"，必须是一个入口，而不是让客户端自己把 `turn.cancel` 和一次分支切换拼起来——拼得出来的客户端就能在一条执行还没死的分支上 fork。服务端负责三步：停（既有 `turn.cancel` 入口）→ 等真实 `executionQuiescent`（窗口内证不出来就答 `not_quiescent`，一条记录都不写，客户端不得重发）→ 追加 `branch` 记录（append-only，旧记录不删；fork 之后的第一个请求按同一读取器重建"锚点前历史 + 新输入"）。`baselineSource` 那类"看起来像成功"的写法在这里一律不用：`status` 三态 + `refusal{reason, detail}`，成功的字段（新分支、切点、锚点、静止事实）与拒绝的字段互斥，由 schema 的 `if/then` 机械保证。既有的字段、枚举值、limits 与错误码**一个都没改**，也没有新增错误码（身份/所有权复用 `-32602`/`-32042` + `data.reason`）。`methodName` 目录与 `resultUnion` 各加一项，故按流程 `cargo run -p xtask -- generate` 重生成并更新 `crates/pet-types/baseline/contracts-semantic-baseline.json` 的 `ipc` 条目（原因记在 `revisions`）。
- 2026-11-18（H0-W69-D1 子任务两条边界收口，纯增量）：新增两个方法。① `task.read`（只读）：一个 child 任务的状态、两条时间额度、以及**它自己的工具行** `toolCalls[{tool, targetKind, target, outcome, errorClass, durationMs}]`；不带参数正文，因为参数属于父的授权范围而不属于 child 的传记；`toolCallsKnown=false` 表示这条答案只来自 durable 记录。② `task.cancel`（写）：**单独**停一个 child，不动回合；所有权是 spawn 时记下的 `(parentTurnId, parentSessionId)`，跨回合 ⇒ `-32042 not_attached`（`data.reason="not_your_child"`），已终态 ⇒ 结果里的 `accepted=false` + `reason="already_settled"`（附它自己的阶段与结果摘要），未知 id ⇒ `accepted=false` + `reason="unknown_task"`；`drained=false` 是取消超时那条路，此时按能证明的事实落记录并把 `note` 写明。child 的工具行**不**进父的事件流（那是它自己会话的事实）。既有字段、枚举值、错误码、limits 一个都没改，旧客户端不受影响（只是永远不调用这两个方法）；`methodName` 目录与 `resultUnion` 各加两项，故按流程 `cargo run -p xtask -- generate` 重生成并更新`crates/pet-types/baseline/contracts-semantic-baseline.json` 的 `ipc` 条目（原因记在 `revisions`）。
- 2026-11-18（L1/L2 两族方法补表，文档同步；语义摘要未变的补记）：方法表此前漏了 `rewind.read` / `rewind.restore`（L2 撤销恢复）与 `background.list` / `read` / `retain` / `stop`（L1 长驻服务）两族——声明与 `ipc.schema.json` 早就有它们，文档没有，属于"读者按契约写客户端时找不到入口"的缺口，与契约语义无关。同时把三件事写进表里，因为它们都是**已被审计判为"实现高于声明"**的同一类缺陷：① `backgroundServiceView.lifetimeEnforced` / `cancelArmed` 现在是**必填**（承诺与看门狗必须分开说）；② `backgroundStreamView.blobRef` 与 `backgroundPullChunk.blobRef` 允许 `null`（日志还在写时它不引用任何东西，缺失用 `missingChunks` / `blobError` 表达）；③ `background.read` 答 `{kind, service}` 包装、`taskId` 收紧为 `^bg-[0-9]{1,12}$`、`expectedRevision` 为 `null` 或 `≥ 1`。本次只动文档，`contracts/ipc.schema.json` 未重新生成。同批按治理裁决把冻结摘要从 `a134791e…` 晋级到当前的 `707811b5…`：中间两跳（`a134791e…`、`ae1b58f5…`）从未入账，且工作树无 git 历史、任何树或归档都没有它们的 schema 快照，所以那条 `revisions` 记录**明写窗口不可证**、只点名可点名的增量、并披露 19 个方法仍无 `resultUnion` 分支的既有缺口；从该记录起每次晋级都在 `evidence/45/schema-snapshots/` 存档，避免再出现不可证窗口。
- 2026-11-23（AUTO-MODEL Task D，行内容纯增量）：`usage.query` 返回的行多了**可选** `contextComposition`（定义与语义在 events 契约的 `usageBlock` 里，本文件只补枚举与一句用法）。它把每请求已收的那一个 token 估算拆成窗口的几段（系统提示/工具表/信封/稳定头/动态尾/装配外补收）并给出窗口与预留额度，供圆环画分母与分段；`toolSchemaBasis` 用它区分"这张工具表真的发出去了"与"只是装配按完整表计过费"（收尾请求不带工具）。`measured{inputTokens}` 是 provider 自己的报告，有则优先，缺报为 `null`；实测位仍是 `inputTokens`/`totalTokens`，估算不写进它们，也没有新增第二本 token 账。`ipc.schema.json` 未变（行形状本来就是以 `$ref` 引用 events 契约的 `usageBlock`，不在此重述），`events` 契约的冻结摘要按流程更新。

- 2026-11-24（L2 撤回，语义收口）：`rewind.restore` 的分支占用判据与 `turn.submit` 对齐。此前它只比 claim 的 turn id，于是**任何**回合刚发布 `turn_terminal`、任务收尾还没走完的窗口都会答 `-32602 invalid_params` + `branch is busy` —— 而"刚看完结果不满意就撤回"正是撤回唯一自然的使用时机，等于把功能堵在其存在理由上；错误码还把状态冲突说成参数格式错误，界面兜底因此回「请检查助手连接和文件」。同一处第二个缺陷：`running.contains_key(&key)` 见到**任何** claim 就答 `duplicate: true`，于是一个残留 claim 会让一次从未做过的恢复被回"你已经做过了"，文件其实没动。现在：终态已发布的 claim 可被接管（`remove` + 装新 claim，旧任务的 guard 按自己的 turn id 判定，不会误删）；真正在跑的回合答 `-32002` + `runningTurnId` / `quiescencePending` / `hint`；重复只认本 turn 的 claim 或本 turn 已落库。产品侧 `ExecutionRewind` 据此把这两种拒绝说成状态（"这一轮还没结束，暂时不能撤回" / "上一个操作还没确认停稳，稍后再撤回"），不再指向连接。
- 2026-12-10（H-batch：`task.resume` 上线，纯增量）：新增一个方法 `task.resume`（写）：续跑**一个已终态**的 child。方法与参数形状跟 `task.read` 同一套（父回合身份 + `taskId`），另加必填的 `prompt`；返回 `taskResume{taskId,parentTurnId,childSessionId,status:running|queued,queued}`，`childSessionId` 是**原来那个**。不可续（仍在跑/排队、`unknown`、重启后不再持有）一律 `-32602` + `data.reason="not_resumable"`，不是 `-32603`。既有字段、枚举值、limits 与错误码**一个都没改**；`methodName` 目录与 `resultUnion` 各加一项，故按流程 `cargo run -p xtask -- generate` 重生成并更新 `crates/pet-types/baseline/contracts-semantic-baseline.json` 的 `ipc` 条目（原因记在 `revisions`）。
- 2026-12-06（C4 否决来源可见性，文档补记；schema 未变）：`history.memorySources` 的 `authority` 快照补写 `rejectedSources` —— 权威永久拒绝的来源，有界最多 64 项 `{eventId,sequence,branch,reason}`（`reason` 为 `original-mismatch`），不含正文/digest/proof；本页刚核对过的来源排在前面，其余按记录顺序补齐；修复字节不会撤销否决。`authority` 在 schema 中是开放对象，故 `ipc.schema.json` 与冻结语义摘要都无需重新生成；旧客户端忽略未知键，旧权威不返回该字段时客户端按"未知"保守保留候选。本次只动文档。
- 2026-12-06（C4 契约尾部，schema 已变）：`history.memorySources` 增加可选 `eventId`，与 `beforeSequence`/`maxSources` 互斥，按 session/branch/eventId 精确读取一条来源；`serverNoticeNotification` 按 `kind`/`mode` 条件必填：`clear`/`delete`/`recall` 要 `version`、`identity`、`subscriptionId`、`throughSequence`、`historyVersion`，`forget`/`purge` 要 `version`、`identity`、`subscriptionId`、`throughSequence:0`、`factRevision`、`factScope`。既有字段、枚举、上限与错误码未变；冻结摘要晋级到 `5f30a392ffad70acaa86435bdef543eab43e4311f776fc6b9e1fb223a1fb0f14`，快照在 `evidence/45/schema-snapshots/ipc/5bae5977…/`。

- 2026-12-17（Astra #15 用量读取上限，数值修订）：`usage.query` 的 `limitRows` 上限从 64 放宽到 4096（默认仍 64，旧客户端不受影响），`usageResult.requests` 的 `maxItems` 同步为 4096；长回合可读完整账本，单次回复仍有界，`truncated` 语义保持不变。`ipc.schema.json` 与冻结语义摘要按流程更新（`contracts-semantic-baseline.json` 的 `ipc` 条目，原因记录在 `revisions`）。

- 2026-12-18（请求形态遥测，行内容纯增量）：`usage.query` 返回的行（events 契约的 `usageBlock`）多了**可选** `requestShape`：`intent`（原始意图词 `round`/`parent_wrap_up`/`finalization`/`checkpoint`/`summary`，不沿用 `requestKind` 的合并口径）、`reasoningEnabled`/`toolsOffered`（未知为 `null`，例如中断补记没有通信事实）、`shapeChanges`（仅 Round 请求与上一条 Round 行比较 `(reasoningEnabled, toolsOffered)` 的差异：`reasoning_disabled`/`reasoning_enabled`/`tools_withheld`/`tools_restored`；非 Round、无上一条 Round 或任一侧未知时为空数组）。它解释缓存 miss 对应的请求形态，不改变任何既有字段、计量口径或估算位；旧行省略该键或为 `null` 仍校验通过。`ipc.schema.json` 未变（行形状仍 `$ref` events 契约的 `usageBlock`），`events` 契约的冻结摘要按流程更新。
- 2026-12-21（Command Center `/compact`，纯增量）：新增一个方法 `session.compact`，复用自动 compaction 的切点选择、摘要请求、预算、持久 `context_compaction` 事件与取消语义；只写一条已发布 `context_compaction`（`reason="manual"`），不创建普通 turn，不写用户/模型正文。参数 `{sessionId, branchId?}`；省略 `branchId` 时只在会话恰有一个分支时解析，多分支以 `-32602` `data.reason="branch_required"` 拒绝；主回合在跑/分支被占沿用 `-32002` 分支 claim 拒绝（带 `runningTurnId`），同一分支已在压缩返回结构化 `status="alreadyRunning"`，无历史/无可折叠边界返回 `status="empty"`，取消只停本次且不写记录。新增 `sessionCompactResult`（`status`、`summaryRef`、`eventId`、`sequence`、`contextRevision`、`eventRange`、`summarySource`、`detail` 等）；既有字段、枚举值、limits 与错误码未改，`methodName` 目录与 `resultUnion` 各加一项，`ipc.schema.json` 与冻结语义摘要按流程重生成。
- 2026-12-21（rpcError 错误帧字段收口，兼容性修订）：服务器 `RpcFault::to_value()` 一直把 `errorName`（`RpcCode::name()`）写进每个错误帧，但 `rpcError` 的封闭 `error` 对象没有声明它，导致所有真实错误帧过不了 `ipc.schema.json`。现把 `errorName` 声明为必填枚举（与 §12 `errorName` 列、`RpcCode::name()` 同名），并加 `code`→`errorName` 一一配对约束；`error` 仍为封闭对象，只有 `code/errorName/message` 必填与可选 `data` 对象，未放宽任何字段。错误码集合、方法、结果形状与 limits 未改；`rpc-envelope.json`/`hello-handshake.json` 的合法错误帧示例补上 `errorName`，generated schema 与冻结摘要按流程更新。

### Assistant history memory (C4)

- `history.memorySources({identity})` returns `{kind:"historyMemorySources", sources:[{eventId,recordedAt,userTextRef}]}`. It returns at most 48 original UI text references within 512 canonical history events for the named session and branch, constrained to the engine's workspace and assistant scope. Retention, replaced branches, session invalidation and applicable memory archive/forget/purge watermarks exclude older text. A source without original UI provenance is not a candidate. This is a read, not a model call.
- `history.invalidate({identity,mode})` returns `{kind:"historyInvalidated",invalidated:true}` after a durable, session-scoped invalidation. `clear` excludes all records through the committed watermark, but not a later message. `delete` permanently excludes this session from assistant history memory. The old journal remains available as audit evidence; this method is not physical erasure. Running turns cannot be invalidated through this method.

### `scheduleHost.v1` (opt-in, transport only)

`hello.features` opts a connection into the version; it grants no authority over another connection's turns and is not product authentication. Only the connection submitting a new ordinary UI turn can become its recipient. Bind before running the model; enqueue the submit receipt before any host request. No subscription, rewind, child, duplicate start, or reconnect inherits the binding. The default client does not opt in.

`scheduleHost.request` is a single control-lane notification, never a durable event. It carries the full scoped `identity` (including `turnId`, `operationId`, `requestId`), `correlationId`, a server-bound `workspaceId`, `deadline`, and one of `create`, `list`, `cancel` with the matching tool's closed `arguments` object. Deadline is 60 seconds; request frames fit within 4096 bytes. `correlationId` identifies the engine operation independently of connection or epoch; it is not the product's durable idempotency key. The product binds its own instance/store and validates ownership before using its durable key. Tool arguments cannot supply these facts.

The sole recipient returns `scheduleHost.respond({identity, receipt}) → {kind:"scheduleHost", accepted:bool}`. The receipt is a bounded structured object, at most 16384 bytes with its response params, and is not a generic command/result channel. Wrong connection, epoch, turn, operation, or request and late/duplicate replies cannot consume a live request. No retries or host-action replay are permitted. Before delivery, distinguish `no_host`, `not_started`, and `delivery_failed`; after delivery, unresolved mutations are `outcome_unknown` even on timeout or disconnect. A read timeout is `timeout`. A separate trusted adapter may verify a missing receipt but must not resubmit the old operation.

Create requests can include a private `receiptToken`, bound at dispatch to the original profile/backend/workspace/session/branch/turn/operation. The product keeps it with the confirmed task, never in model arguments, response text or audit. `scheduleHost.publishReceipt({receiptToken, receipt})` accepts a closed, body-free receipt over the control connection, including after reconnect. The dedicated store projection is not a journal event. The original scope and task binding must match; a source id and digest replay the same result, while a changed payload or duplicate transition conflicts. A missing, expired or foreign binding refuses; a full projection reports `receipt_limit` and never evicts an unacknowledged item.

`memory.lookupScheduled({mutationId, draft})` is read-only and restricts lookup to scheduled workspace fact additions. It reports only the matching entry id and committed revision, a conflict, or unknown; it never reissues the mutation. To add the confirmed fact, `memory.mutate` accepts a `scheduleBinding` object with `receiptToken` and `taskId`. It checks the persisted create binding, exact confirmed-text digest, source coordinates, registered workspace identity and cancellation on the same writer transaction as the mutation. The first successful addition pins that task to its mutation ID. This is independent of the connection's current conversation workspace. A missing binding in a replacement database refuses rather than recreating one. A control-only stdio process uses the existing store lease, does not assemble a model provider and cannot serve turn methods.

`question.respond` also requires that the answering connection was successfully sent the pending question. Re-attach can deliver the same pending question; this does not change its revision or deadline. Refusal of a non-recipient never consumes it.

A `history.invalidate` boundary applies to the visible transcript, search, ordinary model
history and derived calendar memory for the named session, including its branches. A
clear retains the session identifier and allows newer records; deletion is permanent
for that identifier and rejects new submissions. Audit/raw journal rows and blob
retention are independent; an old blob is not made visible by remaining on disk.
Forget/purge applies to fact memory and its calendar excerpts, not to the ordinary
conversation; use clear to start that conversation's visible history over.

`history.invalidate`, `session.attach`, and `event.fetch` report `visibleThroughSequence` (the retired prefix, not the published high watermark) and `historyVersion`. Attach/fetch read the history rows and those coordinates in the same store snapshot. A `history_invalidated` notice reports the retired prefix as `throughSequence`. A fact-only notice instead reports the committed `factRevision` and the authorized `factScope` (`kind` and `id`). If a history notice cannot enter the reliable lane, the connection closes and the client must reattach.

`history.memorySources` accepts optional positive `maxSources` and exclusive
`beforeSequence`. Supplying either enables pages. Use the returned `nextBeforeSequence`
even for an empty page; null means there is no next window in the bounded reader.
Sequences are logical positions in the selected branch's inherited history. The
engine clamps `maxSources` and echoes the cap. Pages include `sourceBranch` and
an `authority` snapshot: scope, ordinary history floor, applicable fact-memory
change revision and journal row cutoff, retention floors, and the refused sources
described below. Unavailable scopes return an explicit unavailable authority rather
than a usable empty snapshot. These are read-only eligibility hints, not a license to
reconstruct audit originals.

`history.memorySources` also accepts one optional `eventId`, exclusive with
`beforeSequence` and `maxSources`. It reads exactly that registered source in one
writer transaction: the same session, branch lineage, publication, retention,
workspace/persona scope, refusal record and byte verification as a page, but without
enumerating or guessing a sequence. The answer carries at most one source, its
canonical `sequence`, `sourceBranch` and `sourceProof`, plus the same `authority`
snapshot; a coordinate the selected branch does not hold answers with an empty source
list, never with another branch's row or a wider read. This is how a client reaches a
source that is no longer on the head page without a second locator.

Pages also report `authority.rejectedSources`: at most 64 entries
`{eventId, sequence, branch, reason}` (`reason` = `"original-mismatch"`), naming sources
the authority permanently refuses because it read their registered original and the bytes
no longer prove the recorded digest. An entry carries the source's identity only — no
text, digest or proof — and repairing the bytes does not revoke the refusal. The sources
this page itself just re-checked come first (a point lookup or continuation page always
names the row it was asked about); the rest of the bounded window follows, so a head page
that never reads an old row still names it. The field's absence (an older authority)
means the client knows no refusal facts: treat it as unknown and keep cached candidates,
never as "nothing is refused".

Subscribed connections may receive `server.notice` with kind `history_invalidated`,
version 1, the scoped identity, `mode`, and the facts that mode acts on. `mode` is
required. For `clear`, `delete` and `recall`, the notice carries `throughSequence`
and `historyVersion` (the retired visible prefix and the version that orders it).
For `forget` and `purge`, it carries `throughSequence: 0`, the committed
`factRevision`, and the authorized `factScope` (`kind` and `id`); it does not claim a
retired history prefix. A `history_invalidated` notice missing its mode's facts is
malformed and is refused by the schema. The reliable channel orders the notice with
session events. For clear/delete, the sequence retires the visible prefix of that
subscription; recall retires the replaced branch's projection. Forget/purge changes
derived-memory eligibility, not ordinary conversation history. A duplicate or late
notice does not authorize replay or change a turn terminal. Notices contain no message
text or blob references. A reconnect reads current authority, not the list of
notifications this connection missed.
