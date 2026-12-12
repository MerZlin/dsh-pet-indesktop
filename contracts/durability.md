# G1-2 持久化与提交语义契约（durability）

状态：`ready-for-review`。本文件与 `events.schema.json`、`verification.schema.json` 及 `fixtures/events/`、`fixtures/verification/` 共同构成 G1-2 契约。它**不描述产品实现状态**，也不代表任何运行实现已通过；所有"必须"是未来实现要被检查的行为，不是既有能力。

架构口径唯一来源是 `docs/plans/5.0-ARCHITECTURE.md` §6.3、§7.2、§7.3、§8、§15.1、§15.2；本文件只把其中与事件、持久化、验证有关的条款落成可机器校验的形式，不新增或修改架构决策。冲突时以 ARCHITECTURE 为准。

## 1. 范围与不变量

适用对象：每 profile 唯一的 Harness 服务所拥有的权威存储（SQLite）、其旁挂 blob 目录、提交接受记录、以及"任务算不算完成"的验证结果记录。

本文不覆盖：IPC 帧格式与背压（G1-3）、权限规则求值细节（G1-4）、服务生命周期与 lease 仲裁的进程语义（G1-5）、turn 终态与预算的完整分类（G1-7）、上下文与 cache epoch（G1-8）、迁移器的导入协议（G0-4 / §15.1）。

不变量（任一被违反即为契约违例，不是配置项）：

1. **单一权威。** 每 profile 至多一个写者写权威存储；JSONL、UI 气泡、job 卡片、岛投影、诊断快照、缓存都不是第二事实库。JSONL 只是导出/交换格式。
2. **先落盘后可见。** 事件进入订阅者视野（`published`）之前必须已经是 `durable`。UI 永不显示未落盘的幻影状态。
3. **副作用前先持久化意图。** 任何有副作用的操作，其 `intent` 与 `authorized` 必须在副作用开始之前持久化（执行前 barrier）。这消灭"工具已改文件、崩溃后日志不知道曾派发"的窗口。
4. **未知不等于未执行。** `outcome_unknown` 不自动重试、不谎称没发生。恢复走 reconcile，不支持核实的标记为需要人工核实。
5. **只增不改。** 事件轨迹只追加；撤销/回溯写分支事件，不改写已提交记录。**唯一允许的物理删除**是声明过的保留窗口（`retentionEvents`/`retentionSeconds`）按 §6.1 口径做的有界回收：它必须与"删到哪"的水位行、以及一条 `log_pruned` 审计在**同一个写事务**里落下，只能动已 `published`、所属 turn 已结算、且超出窗口的记录，水位只前进不回退。除此之外任何删除已提交历史行的路径都是契约违例，"为了腾空间"删除未经声明窗口与审计的记录按 §6.1 论处。回收水位如何被读侧看到，见 §6.1。
6. **失败必须分类。** 磁盘满、写入失败、坏尾、中段损坏是四种不同情形，各有明确行为；不得用"跳过所有坏行"伪装成功恢复。
7. **完成由独立验证封口。** 模型可以提出完成，不能批准自己完成（§8）。
8. **流式显示不是事件。** display snapshot / progress 是传输层帧，不进入本契约的事件分类，也不写入权威日志。
9. **接受记录与事件是两条记录。** 回执的持久化不蕴含事件已提交，事件的缺失也不蕴含提交被拒。任何一方都不得用对方的状态替代自己的状态（§2）。

## 2. 两类记录，两套生命周期

初版把"接受记录已落盘"和"事件已 durable"揉进同一个三段水位 `accepted → durable → published`，结果同一份文档对同一件事给出两种说法，而且事件封套根本无法表达"回执在盘上、事件还没提交"。本版把它们拆成**两条互不替代的记录**：

| 记录 | 权威位置 | 生命周期 | 谁在崩溃时保护它 |
|---|---|---|---|
| **提交接受记录**（submission acceptance record） | Harness 接受存储；wire 形状由 G1-1 `identity.schema.json` `$defs.acceptanceReceipt` 固定，本契约不重新定义字段 | `accepted → admitted`（§2.1） | 回执先落盘、再回 ack；事件缺失不判为丢失 |
| **事件**（authoritative event） | 权威 SQLite 事件日志 | `durable → published`（§2.2） | 事务提交 + FULL fsync；落盘后才可见 |

两条记录靠三样东西对应：`(sessionId, branchId, submissionId)` 去重键、`payloadDigest`、以及事件 `payload.acceptanceReceiptRef` 指向 `receiptId`。**一条记录的任何状态都不代表另一条的状态**：

- 回执持久化 ≠ 事件已提交。事件缺失是"尚未提交"的唯一表示，不是损坏、不是丢失、也不是拒绝。
- 事件存在 ≠ 回执存在。事件带不存在的回执引用，等于绕过接受语义直接写日志（规则 A4）。
- 事件**没有** `accepted` 阶段。存在过的事件一定已经提交；把接受进度记成事件水位，正是本次要修掉的混用。

### 2.1 提交接受记录：`accepted → admitted`

| 状态 | 含义 | 进入条件 | 该状态允许对外说什么 |
|---|---|---|---|
| `accepted` | 完整去重键 `{profileId, backendId, sessionId, branchId, submissionId}` + 规范化 `payloadDigest`（`g1-cjson-v1`）+ `acceptedSequence` + `acceptedAt` 已持久化 | 接受事务 `COMMIT` 成功（回执自身 durable） | 只能回接受回执。不得声称已执行、不得出现在 history/订阅流、不得据此推进 turn |
| `admitted` | 对应的 `user_intent` 事件已 durable | 该事件与记录**同作用域同 submissionId**、类目为 `user_intent`、且 `payloadDigest` 与回执一致 | 可以按"输入已入账"处理；事件是否 `published` 仍未定 |

去重键必须**写在记录上**，不能从配对事件反推：事件可能根本不存在（A3），也可能落在别处（A5）。反过来，配对事件的核对不能只看"有个事件 id 对上了"，必须同时核对作用域、submissionId、类目、回执引用与摘要五项。

不变量（fixture `submission-acceptance-vs-event.json` 与规则 A1–A6、崩溃点 C6/C7 覆盖）：

1. **先回执后 ack。** accept-ack 之前回执必须已持久化；不允许"先应答、稍后补回执"。
2. **`accepted` 但未 `admitted` 是合法的持久状态**（规则 A3）。崩溃后按回执重放：同键同 payload 幂等、不重复推进，事件缺失不作为证据说明提交被拒。
3. **`admitted` 必须有账可查**（规则 A1）。回执声称已入账而日志里没有对应事件，是必须报错的方向。
4. **`admitted` 事件的摘要必须等于回执摘要**（规则 A2）。同键异 payload 是 `submission_conflict`，不得借此催生第二条 intent 事件。
5. **事件的回执引用必须可解析**（规则 A4）。
6. **配对事件必须同作用域同 submissionId**（规则 A5）：`identity` 的 `profileId/backendId/sessionId/branchId` 四项与 `dedupKey` 全等，`payload.submissionId` 等于 `dedupKey.submissionId`。同一 submissionId 出现在别的 session/branch 上是另一条提交，不是这条的入账。
7. **配对事件必须是 `user_intent`**（规则 A6）。别的类目即使作用域吻合，也不是这条提交的入账凭据。
8. **回执一旦返回就不撤回**。后续事件提交失败（含磁盘满）不能让客户端手里的回执变成"没被接受"。

`acceptedSequence` 与事件的 `sequence` 是两个计数器，都只在各自作用域内比较。

### 2.2 事件水位：`durable → published`

事件只有两段，且**两段都由结构强制**（`events.schema.json` `$defs.watermark`）：

```text
{ "stage": "durable"|"published",
  "durableAt": <timestamp>,          # 必有：记录存在即已提交
  "publishedAt": <timestamp>|null,   # durable 段必须为 null
  "durableCommit": { "transactionId", "storeKind":"sqlite-wal", "synchronous":"FULL", "fsyncScope":"process_kill"|"power_loss" } }
```

- `stage=durable` ⇒ `publishedAt` 必须为 `null`。这挡住"先可见后提交"的回退。
- `stage=published` ⇒ `publishedAt` 必须是时间戳。这挡住跳过 durable 直接可见。
- `durableAt` 与 `durableCommit` 在两段都必填，`storeKind`、`synchronous` 是常量。`durableAt=null`、缺 `durableCommit`、`synchronous=NORMAL` 都是结构违例，不再是"文档约定"。
- 时间序（规则 W2）：`durableAt ≤ publishedAt`，相等合法（同一批次提交并发布）。
- 同一 `(sessionId, branchId)` 内 `sequence` 严格递增，不重复、不回退；跨分支不共享计数器。
- 事件封套**不存** `acceptedAt`。回执的接受时间属于回执记录；事件里出现接受时间戳就是把两条记录又混回去。

### 2.3 提交点表（谁在什么时候可以说什么）

| 提交点 | 必须先发生的持久化 | 允许的对外应答 | 崩溃在此点之后恢复时必须看到 |
|---|---|---|---|
| 接受应答（accept ack） | 提交接受记录处于 `accepted` | 接受回执（去重键 + 摘要 + `acceptedSequence`） | 回执存在；同键重发回原回执；`user_intent` 事件可以不存在 |
| 副作用放行（execute barrier） | `operation.intent` + `authorized` 事件已 `durable` | 无（内部放行） | intent/authorized 存在；`started` 可能存在也可能不存在 |
| 工具结果发布 | `tool_result` 事件已 `published` | 结果对订阅者可见 | 结果事件存在；不得出现"已改文件但无 result"以外的第三种状态 |
| turn 终态发布 | `turn_terminal` 事件已 `published` | 终态与结构化原因码 | 终态存在；迟到结果按 `audit_only` 入账，不推进已结束 turn |
| 完成通告 | `verification_evidence` + `delivery`（`published`，且 delivery 引用 `verdict=verified` 的结果） | "完成" | 独立验证记录可查；模型自报不算数 |
| 取消裁决发布（D4.5-A6） | `cancel_resolution` 事件已 `published`（19 字段 `cancelPayload`，按 `identity.turnId` 关联回合） | 逐工具 resolution、事实摘要与静止作证 | 记录存在；它按设计**晚于** `turn_terminal` 发布（逻辑封口在前、物理静止作证在后），读方不得把它当成迟到事件丢弃，也不得把它读成"回合没取消" |

纯 UI 增量（流式正文显示、进度百分比、心跳）可以合帧、可以不逐条 fsync，但它们**不是事件**，丢了不触发任何恢复动作，且最终正文永远从权威事件重建（架构 §6.3）。

## 3. 副作用事务协议与 unknown 语义

### 3.1 状态机

`events.schema.json` 的 `operation_transition` 事件承载每一步。状态与合法迁移（规则 O1 逐条断言，`operation-state-machine.json` 定义 O1–O4）：

```text
none ──► intent ──► authorized ──► started ──┬──► observed ──► committed ──► reconciled
                                               ├──► committed (直接观察)
                                               └──► unknown ──► reconciled
```

| 迁移 | 允许条件 | 持久化要求 |
|---|---|---|
| `none → intent` | 工具调用被调度 | 与 `tool_call` 同事务；`intentDigest` 必填 |
| `intent → authorized` | 权限决定已产生（含审批证据） | 与 `permission_decision` 同事务；`authorizationDigest` 必填 |
| `authorized → started` | 即将触碰外部世界 | 必须在副作用开始**之前**提交（执行前 barrier） |
| `started → observed` / `started → committed` | 观察到了真实结果 | `tool_result` 的 `outcome ∈ {succeeded, failed, cancelled_quiescent}` |
| `started → unknown` | 结果不可判定（进程被杀、远端无应答、超时无幂等键） | 恢复路径写入；**不得**同时写 `outcome=not_started`；同时声明 `reconcile.method=manual_required`、`reconcileOwner=next_start`、`resolvedState=unknown`（**只是声明谁欠这个决定，不是关闭**，D4.5-A1） |
| `unknown → reconciled` | reconcile 判定完成/未执行 | `reconcile.method` 与 `resolvedState` 必填（结构强制：规则 O2）；`method=manual_required` 时**必须**带 `attestation=user_attested`、`reconcileOwner=user` 与 `note`/`evidenceRef`（结构强制，D4.5-A1：机器不得替人关闭 manual_required）；`method ∈ {file_version_check, idempotency_key_lookup}` 时**必须**带 `evidenceRef`、`resolvedState ≠ unknown`、`reconcileOwner ≠ user` 且**不得**带 `attestation`（结构强制，D4.5-A1 机器证据：机器只能关它真的读到并判定的那一档） |
| `observed → committed` | 结果已确认落定 | — |

禁止的迁移（出现即契约违例）：从 `none` 直接到 `started`（跳过 intent/authorized）；`unknown → started`（未核实就重跑）；`committed → started`（同一 `operationId` 二次执行）；任何 `→ none`（不改写历史）；在已 `committed` 的 `operationId` 上追加第二条 `paired` 结果（迟到结果只能是 `audit_only`）。

### 3.2 unknown 的五条硬规则

1. **U1 不自动重试。** 恢复看到 `started` 而无结果，只能进入 `unknown`，然后 reconcile。重试必须是一次新的 `operationId` 与新的 `intent`，且要有明确的上层决策（用户或策略），不能由恢复逻辑自行发起。
2. **U2 不谎称未执行。** `outcome=outcome_unknown` 的记录不得被改写成 `not_started`，也不得在 UI/会话/job/headless 任一处呈现为"没执行过"。
3. **U3 reconcile 要么有证据，要么显式人工。** 文件类用版本/摘要校验；支持幂等键的外部接口用 operation key 查询；都不支持的 `method=manual_required`、`resolvedState=unknown`，并在产物中明示需要人工核实。证据可以否定结论，也可以读不到：本仓三种回答分开记（`matched` / `mismatched` / `inconclusive` / `missing`，见 U5），**"读不到"不是"不符合"**。
4. **U4 恢复不替人关闭。** 恢复只把 `started` 转成 `unknown`（连同 `manual_required`/`next_start` 的欠账声明）并封口 turn，**从不**自己写 `attestation=user_attested`；因为同一状态不可二次迁移，恢复若先关闭，人工事后就没有合法落点。人工入口是 `ipc-v1.md` 的 `operation.reconcile`：绑定 session/branch/turn/operation，记录 `resolvedState` + 人的说明/证据 + `reconcileOwner=user` + `attestation=user_attested`。人工确认表示"用户已核对/我承担确认"，**不得**呈现为 `committed`/`verified`，也不得重放原 operation（`unknown → started` 仍禁止）。同一 operation 的同一说法重复提交幂等，不同说法是冲突而不是更新。
5. **U5 机器证据只能关它证明得了的那一档（D4.5-A1 机器证据接线）。** 恢复在同一趟里对每个 `started` operation 先做一次**只读核验**（`crates/pet-loop/src/evidence.rs`），四种回答各记一条审计：`matched`（存在且相符）、`mismatched`（存在但不符）、`inconclusive`（存在但读不到：IO/权限/不是普通文件/durable 行解不开）、`missing`（根本没有可读的证据）。**只有 `matched` 且该 (tool, effectClass) 在白名单上**才允许由机器关闭（`pet_loop::reconcile::reconcile_with_evidence`），其余一律停在 `unknown`/`manual_required`。两条判据：① `file_version_check` —— 目标仍是**意图时记录的那一版** ⇒ `resolvedState=not_executed`；变成别的字节则**既不是** `not_executed` 也**不是** `committed`（本仓只记录 pre-write 一版，见 UR-FILE 第三行）⇒ `manual_required`；② `idempotency_key_lookup` —— durable 日志里已有该 `operationId` 的成功结算记录 ⇒ `resolvedState=committed`（日志是**权威**、行只是投影，`§3.1`）。机器关闭的写法恒为 `reconcileOwner=current_process` + `evidenceRef` 必填 + `attestation` **为空**，审计落独立 kind `operation_reconciled_by_evidence`，与人工的 `operation_reconciled` 分开；结算记录用 `machineReconciled` 与 `pendingItems` 分别点明"机器关的"和"人还欠的"。白名单只读（`fs.read`/`doc.read`/`fs.list`/`fs.search`/`fs.glob`），写入/执行类不在其上——"字节变了"推不出"是这次操作写的"，不许把推断写成证据。

### 3.3 迟到结果

`tool_result.lateNotice=true` 时必须 `pairState=audit_only`（规则 O3，**已由 schema 强制**）：按 `operationId` 入审计/对账存储，不推进已结束 turn，不另造第二份模型配对结果。UI 与审计视图必须能看到"已结束 turn 之后核实的副作用事实"。`outcome=outcome_unknown` 同样不得为 `pairState=paired`（规则 O4，**已由 schema 强制**）。

### 3.4 目标版本与审批绑定（TOCTOU）

`tool_call.target` 必须能区分三种目标状态，否则后续审批无从绑定、执行点也无从复核：

| `versionState` | 含义 | `targetVersion` |
|---|---|---|
| `present` | 目标存在且已观测到当前版本 | 必须是 `sha256:` 摘要（schema 强制） |
| `absent` | 目标不存在（新建文件/目录） | `null` |
| `unknown` | 无法观测（不可读、远端、竞态） | `null`，且该操作不得被当作可安全覆盖 |

`effectClass ∈ {write, delete}` 时 `versionState` 必填（schema 强制）；`read`/`network`/`execute`/`desktop` 可省略。`permission_decision.targetBinding.targetVersion` 必须与 dispatch 时观测到的值一致，执行点复核不一致即拒绝——这条把审批时看到的目标与真正被写的目标绑在同一个版本号上，是 G1-4 实现 TOCTOU 防护的输入。

## 4. SQLite 权威存储基线

权威存储是单文件 SQLite（每 profile 一份），路径随 `profileId` 隔离。以下为**工程基线**，是实现必须满足的条件，不是性能结论（连接数、page cache、热窗口的具体数值属于 G1-10 冻结项与 §6.5 全局内存总账）。

| 项 | 契约 |
|---|---|
| 日志模式 | `journal_mode=WAL`，创建后校验实际生效值；不生效即拒开（不得静默退回 DELETE） |
| 同步级别 | `synchronous=FULL`；提交返回即代表事务日志已按 FULL 语义刷盘 |
| checkpoint | 移出提交路径：写方批次发布后执行 PASSIVE checkpoint；不在每次 COMMIT 里做 FULL/TRUNCATE，避免把 checkpoint 抖动算进提交延迟 |
| 写连接 | 全进程**一条**写连接（写走阻塞线程池串行化）；读用只读连接池 |
| 单写者 | 每 profile 一个独占 lease；第二个进程要么 attach 既有服务，要么明确失败，不得各写一份库 |
| 长查询 | 可取消：progress handler 挂取消令牌，避免只读长查询拖死写方 |
| JSONL | **仅**导出/交换（分享、脱敏、benchmark 输入）。带 `protocolVersion/minProtocolVersion` 头。任何"JSONL 是权威"的实现违反 §1 不变量 1 |
| 校验 | 打开时 `PRAGMA quick_check`；失败按 §6 分类，不静默重建 |

### 4.1 独占 lease

- lease 是文件锁 + 内容（`profileId`、`instanceId`、`instanceEpoch`、pid、起始时间、进程可执行指纹）。锁的获取成功是"我是唯一写者"的唯一判据；PID 存活探测只作诊断。
- 同 profile 第二个写者：明确返回 `lease_held`（含 holder 的 `instanceId/instanceEpoch` 与诊断信息），不排队、不接管、不"稍后偷偷重试直到成功"。
- lease 随进程死亡释放（OS 文件锁语义），但**已提交的 `instanceEpoch` 不回收**：重附着必须用新 epoch，旧游标/旧订阅一律 `epoch_changed`（G1-3 负责应答码，本契约只要求 epoch 单向递增并落盘）。
- lease 文件与库文件同目录，路径含 `profileId`（不能只靠用户 SID 区分）。

### 4.2 format marker 与版本闸

- 库内保存 `format_version`（整数）与 `format_marker` 行，同时库旁保存可读的 `store-format.json`（`formatVersion`、`minReaderVersion`、`writtenBy`、`writtenAt`、`upgradeChain`）。
- **单向升级**：`v_n → v_{n+1}` 只允许向前。升级前必须做备份 + manifest（版本、相对路径、字节数/摘要、对象计数），失败原子切换（见 §4.3）。
- **不识版本拒开**：遇到 `format_version` 高于本程序支持上界、或低于支持下界（不回退），一律拒开，并在库旁写 `store-open-failure.md`：拒绝原因、看到的版本、本程序支持的版本区间、数据原样保留声明、可执行的人工处置建议。**不得**尝试"尽力打开"、不得迁移半个库、不得删除或重建库。
- 旧版本程序打开已迁移的新库：只读或拒开，绝不能写。这条与 `5.0-SINGLE-TRUTH.md` §0-8 一致。
- 版本不匹配的**读**同样拒开（不做字段级尽力解析），因为"只加字段"与单向升级不足以保证语义可回退。

### 4.3 升级与备份

```text
1. 取得 lease（唯一写者）
2. 校验 quick_check + format_version
3. 备份库与 blob manifest → 写 manifest.json（含逐项 sha256 与对象计数）
4. 在临时库上执行升级 + 升级后自检（计数、抽样 digest、状态机合法性）
5. 原子替换（同目录 rename）+ 更新 format_marker/store-format.json
6. 释放 lease
任意步骤失败：保留旧库与备份，写 store-open-failure.md，拒绝以半升级状态提供服务
```

回滚方案与升级同构：只允许"用备份整体替换"或"只读导出"，不允许把新库反向改写成旧 schema（G0-4 §0-8）。

## 5. blob 生命周期

大内容（工具完整输出、附件、长正文、摘要原文、opaque 签名材料）落在 `blobs/<sha256>`，事件只存引用（`blobRef`）。

| 阶段 | 契约 |
|---|---|
| 落地 | 写临时文件 → `fsync` → 以内容寻址名 `rename` → `fsync` 目录项；全部成功后才允许把 `blobRef` 连同 `durability="fsynced"` 写入事件 |
| 引用提交 | 引用与事件同事务提交。**不存在**"事件先提交、blob 后补"的路径 |
| 未验证 | `durability` 在事件里是常量 `fsynced`（**schema 强制**）。`unverified` 只属于提交前的暂存记录，而那些记录不是事件 |
| 可达性 | `reachable` 在事件里是常量 `true`（**schema 强制**）：引用是在字节落地后才提交的，所以提交记录只能断言可达。运行期发现 blob 缺失走 `blob_missing` 显式错误 + 审计记录，**不改写事件字段**（记录不可变） |
| GC | 只回收"没有任何 reachable 引用"的 blob；收集前必须与权威库做一次完整引用扫描（含分支、审计、导出的 pin 清单）；不按时间年龄单判；回收动作写审计记录 |
| 导出 | JSONL 导出必须内联 blob 或以 manifest 指明外部位置；导出物不得引用导出那一刻不存在的 blob |
| 冲突 | 内容寻址天然幂等：同 sha256 重复落地不产生第二份文件；不同内容不同名，不存在覆盖 |

## 6. 四类失败：分别定义，不得一律跳过

这四类失败的恢复行为**不同**。任何"扫描全库、坏记录就跳过、然后报成功"的实现违反 §1 不变量 6。

### 6.1 磁盘满（ENOSPC）

- 写事务失败。**不得**回滚后假装接受；不得扩写任何"降级成功"状态。
- 只有两种落点，取决于哪一次写入失败：**接受记录提交**失败 ⇒ 不存在接受记录、不返回 ack；**事件提交**失败 ⇒ 接受记录留在 `accepted`（回执已 durable、客户端手里已有），`admittedEventId` 仍为 null。两种情形必须能在恢复后相互区分。
- 对外：拒绝新的提交（明确 `storage_full`），已有订阅可继续读，UI 显示可诊断的存储错误。
- 恢复：释放空间后，`accepted` 但未 `admitted` 的提交按接受回执重放（同键同 payload 幂等，不重复推进），**不是**丢弃；已返回的回执不撤回。
- blob 落地遇 ENOSPC：临时文件删除、引用不提交、事件不发布。
- 禁止：删库/重建库/静默丢弃最旧记录来腾空间；保留窗口的清理必须是策略性动作并留审计。
- **回收水位怎么被读侧看到。** 回收把"删到哪"写进按 `(sessionId, branchId)` 一行、与删除同事务提交的水位表 `retention_floors`（`floorSequence` = 已删的最新 `sequence`，`prunedRows` = 累计删掉的行数，`auditId` = 最后一次回收的审计行，`policy` = 当时生效的窗口），删除明细另落一条 `kind=log_pruned` 的审计（`reason="policy_retention"`，含按分支的 `prunedRows`/`floorSequence`）。读侧只从这两处就能回答三个问题，不必对 `sequence` 上的空洞做推断：最早还能读到哪一条（`floorSequence + 1`；游标落在水位之下必须得到 `cursor_expired`，而不是"什么都没漏"的空重放）、一共被拿走多少、拿走的依据是哪条策略。水位行与删除同事务意味着它**不可能**滞后于删除：库里的洞一定有水位解释，水位解释的洞一定真的存在。

### 6.2 写入失败（I/O 错误、只读介质、权限、fsync 返回错误）

- 与磁盘满区分：这不是空间问题，重试没有意义。
- 事务失败 ⇒ 记录不进入 `durable`；接受回执若已发出则必须能被后续恢复核出（回执记录与事件记录分离持久化，避免"回执在、事件丢"变成无声损失）。
- 服务进入明确的降级态：只读服务 + 持续可诊断的错误（不得在降级态继续接受写入然后丢掉）。
- fsync 失败等同写入失败，绝不当成功返回。这一条是 `process_kill` 与 `power_loss` 两级承诺的分界：**只有 fsync 成功才允许声称掉电后仍在**。
- 禁止：把失败包成"稍后重试"然后返回 accepted；禁止降级到"内存队列"后对客户端声称 durable。

### 6.3 坏尾（tail corruption）

- 定义：SQLite 文件末尾出现不完整/不可解析的页（典型成因：断电在提交中途）。WAL 模式下表现为 `-wal` 尾部残帧。
- 行为：**允许**丢弃尾部不完整帧并继续打开，但必须满足全部三条：(a) 丢弃长度有上界（不超过一个未提交事务批次，且不越过最后一个已提交事务的边界）；(b) 丢弃动作写入恢复审计（丢弃字节数、最后成功 `transactionId`、最后 `sequence`）；(c) 恢复后 `sequence` 连续性检查通过——若丢弃跨越了任何已 `published` 记录的边界，则**升级为** §6.4 处理，不得仅截断。
- 禁止：把截断当作"正常启动"隐藏；禁止在截断后继续以同一 `instanceEpoch` 对外发布而不告知重附着。

### 6.4 中段损坏（mid-log corruption）

- 定义：已提交区域内部出现不可读/校验失败的对象。三种形状必须分开报告，不得统一成"坏行"：**行级**（事件行无法解码或行校验不符，MC1/MC3）、**页级**（SQLite 页自身校验或结构检查失败，`PRAGMA quick_check` 在解码任何行之前就能判定，MC4）、**blob 级**（内容与内容地址不符，库能打开，读该 blob 时报错，MC2）。
- 行为：**不得截断、不得跳过、不得重建**。服务进入 `storage_corrupt`：
  - 拒绝对外提供该 session/branch 的写入与新发布；
  - 已确认完好的部分允许只读导出（带 `corruptRange` 标注），供人工处置；
  - 写 `store-open-failure.md`（损坏位置、受影响 `session/branch/sequence` 区间、已完好区间、备份位置、下一步建议）；
  - 恢复只能来自备份或人工修复，**不允许**"自动跳过坏记录 + 继续运行"。
- 分界判据（可机器检查）：损坏点 ≤ 最后一个已 `published` 记录的边界 ⇒ 中段损坏；严格位于该边界之后 ⇒ 坏尾。这个判定必须由代码计算并写入恢复审计，不能靠"打开成功与否"倒推。

### 6.5 失败矩阵（供实现与 fixture 对齐）

| 情形 | 已接受未 admitted 的提交（回执在、事件未提交） | 权威存储可用性 | 对外错误 | 允许的自动动作 |
|---|---|---|---|---|
| 磁盘满 | 回执保留为 `accepted`，待重放 | 只读 | `storage_full` | 拒绝新写；不自动删数据 |
| 写锁被占（另一个连接持有 WAL 写锁） | 回执保留为 `accepted`，等锁释放后继续 | 可写（数据未受损） | `storage_busy` | **有界退避重试**（`busy_timeout` 5 s × 3 次，中间退避 50/150 ms）；预算用尽后必须落成可诊断的 `failed` 终态，**绝不留下 `open` 回合** |
| 写失败 | 回执保留为 `accepted`，需人工修复介质 | 只读降级 | `storage_io_error` | 只诊断，不重试写 |

> `storage_busy` 与 `storage_io_error` 分开的理由（W7 实测）：前者是**别人的锁**，数据一个字节都没坏，重试是正确动作；后者是**介质**问题，重试只会把一次可诊断的失败变成一串。两者混为一个码时，"等一会儿再来"被读成"这块盘坏了"。
>
> 另一条实测事实：`busy_timeout` 只对**已经开始取写锁**的语句生效。事务用 `BEGIN DEFERRED` 开启时，事务里的**第一条写**是"读→写升级"，SQLite 对它**不调用 busy handler**，于是锁被占时立刻返回 `SQLITE_BUSY`（实测 194–222 µs，对照 autocommit 写实测 5 046 ms）。本项目的写事务因此统一用 `BEGIN IMMEDIATE`（与上游 `dim`/`zcode` 一致），否则"已经设了 busy_timeout"与"busy_timeout 生效"是两件事。
| 坏尾 | 按最后成功 `transactionId` 重放 | 可写（已截尾并审计） | 无（正常启动 + 恢复审计可见） | 截断尾部不完整帧 |
| 中段损坏 | 回执保留为 `accepted` | 拒写、只读导出 | `storage_corrupt` | 无（人工/备份恢复） |

## 7. 崩溃点枚举（fixture 与 G2 fuzz 必须逐点覆盖）

八类崩溃点，每个都必须在"外部真实状态"与"日志记录"两端都被核对，而不是只检查事件成对。

| # | 崩溃点 | 崩溃前已持久化 | 允许出现的外部状态 | 恢复后的必需断言 |
|---|---|---|---|---|
| C1 | `intent` commit **之前** | 无 | 无副作用（barrier 未过） | 无 `started`；可安全重新调度；不得凭空出现 intent |
| C2 | `intent` commit **之后**、副作用**之前** | `intent`（+`authorized`） | 无副作用 | 记录为 `intent`/`authorized` 未 `started`；**不得**标记 unknown；可重新走授权 |
| C3 | 工具执行**开始前**（`started` 已写） | `intent`/`authorized`/`started` | 无副作用 | 出现 `started` 无结果 ⇒ 转 `unknown` 并声明 `manual_required`；证据只读核验相符且在白名单上时按 U5 由机器 reconcile 为 `not_executed`，否则由人工入口按 U4 记录（**恢复自己不写** `attestation=user_attested`） |
| C4 | 工具执行**中/完成后**、`result` commit **前** | `intent`/`authorized`/`started` | **副作用可能已发生** | 转 `unknown` + `manual_required`；人工入口用目标版本/摘要/说明核实（`attestation=user_attested`）；**不自动重跑**；不得记录 `not_started`；`tool_result` 保持 `outcome_unknown`/`audit_only` |
| C5 | `result` commit **之后**、`published` **之前** | result 已 durable | 副作用已发生 | 恢复后 result 变为 `published`；不得出现第二条 result |
| C6 | 接受应答（ack）**之前** | 接受记录 `accepted`（回执 durable）；`user_intent` 事件**可以还不存在** | 客户端未收到回执 | 同键重发回原回执；不得产生第二次推进；事件缺失是"未提交"的正常表示，不得伪造事件 |
| C7 | 接受应答（ack）**之后** | 接受记录 `accepted`（可能已 `admitted`）；事件可能有也可能没有 | 客户端已收到回执 | 同键重发幂等；**不得**因"客户端可能没收到"而重复执行；事件缺失时按回执重放并只产生一条 admitted 事件 |
| C8 | turn 终态**发布后**收到迟到结果 | 终态已 published | 副作用已发生 | 迟到结果 `lateNotice=true` + `pairState=audit_only`；不推进已结束 turn、不造第二份配对结果 |

C6/C7 属于**接受记录**，不属于事件水位；对应的完整配对语义见 `fixtures/events/submission-acceptance-vs-event.json`。

崩溃点之间还有两个必须单独覆盖的复合窗口，它们不是"随机的 kill"能等价替代的：

- **副作用已完成但结果尚未提交**（C4 的持久形态，不是瞬时形态）：必须用"真实执行 → 阻断提交 → 重启"来构造，不能靠随机 kill 撞运气。
- **`intent` 已提交但工具从未启动**（C2 的持久形态）：必须证明恢复后**没有**把它当成 unknown，也没有把它当成已执行。

### 7.1 kill 进程 ≠ 断电测试

- `kill`/`TerminateProcess` 只证明进程级崩溃恢复；SQLite 的 `synchronous=FULL` 承诺针对掉电，`kill` 无法证伪也可能无法证实它。
- 断言级别必须分开记录：`fsyncScope: "process_kill"` 与 `fsyncScope: "power_loss"`。fixture 与报告不得用前者冒充后者。
- 断电类证据只能来自：真实断电/虚拟机强制断电/存储层故障注入/VFS 层丢弃未 fsync 写入的注入器。这类证据缺失时必须写"未实测"，不得写成已验证。
- 反面检查同样必要：如果一个实现在 `kill` 下就丢已确认写入，那么它必然不满足掉电级承诺——`kill` 测试可以用来**否定**，不能用来**证明**掉电安全。

## 8. VerificationResult：完成由独立证据封口

契约落地在 `verification.schema.json`。

| 要素 | 契约 |
|---|---|
| 独立证据类型 | `command_output`/`exit_code`/`test_report`/`file_state`/`file_digest`/`process_state`/`environment_snapshot`/`human_attestation`。**没有** `self_report` 这一类型 |
| 命令/文件/环境引用 | 每条证据必带 `reference`（`command.argv`+`cwd`，或 `path`/`uri`/`attestation`）、`digest`、`capturedAt`；`refType` 必须真的携带它命名的引用（schema 强制）。顶层 `environment` 必带 `environmentRef/os/arch/runtimeVersion/workingDir`，可带 `recipeRef` |
| 退出码/摘要 | 命令类证据（`command_output`/`exit_code`）必须显式给出 `exitCode`（可为 `null`，schema 强制）；`summary` 与 `confirms`（`present/absent/pass/fail/match/mismatch`）表达结论方向 |
| 验证者与时间 | `verifier`（`kind`/`verifierId`/`independence`/`implementationVersion`/`ranAt`/`actorRef`）与顶层 `verifiedAt`。`actorRef` 记录被验证者，使"验证器就是行为者"可被发现 |
| 独立性 | `independence ∈ {self, same_process, separate_process, separate_host, human}`；`verified` 只允许后三者。`self`/`same_process` 不足以封口 |
| 模型自报 | `selfReportUsedAsEvidence` 恒为 `false`（schema 里是 `const`），`claim.claimedBy="model"` 只是提议。规则 V1/V2 保证：`verified` 必须有 ≥1 条机器可核证据，且验证者与证据都独立 |
| 无法机器验证 | `verdict="manual_required"` **当且仅当**存在 `manualRequired {reason, requiredRole, instructions, acceptedArtifacts}`——两个方向都由 schema 强制（规则 V3/V4）。**本 build 无 producer（D4.5-A8 显式标注）**：没有人工验证入口，人工 rubric 不得批准完成，所以这条位置保留、语义不实现；不要把它当待补功能接线 |
| 失败/证据不足 | `failed`（证据证明未达成）与 `inconclusive`（证据不足以判定）必须分开，不能合并成"再试一次" |

### 8.1 可机器检查的规则编号

`verification.schema.json` 只能强制单条记录内部的结构；跨字段、跨记录的语义以规则编号固定下来，fixture 的每个负例都带 `ruleId`，检查脚本逐条断言（`rejectLevel="schema"` 必须被 schema 拒绝，`rejectLevel="rule"` 必须 schema 通过但规则判定失败）：

| 规则 | 层级 | 内容 | 负例 |
|---|---|---|---|
| V1 | rule | `verdict=verified` 需要 ≥1 条 `independence ∈ {separate_process, separate_host, human}` 且 `confirms ∈ {present, pass, match}` 的证据 | `model-self-report-rejected`（全 same_process）、`insufficient-evidence`（唯一的独立证据 `confirms=fail`） |
| V2 | rule | `verdict=verified` 需要 `verifier.independence` 属于同一独立集合；`self`/`same_process` 永不封口 | `model-self-report-rejected`（verifier.independence=self） |
| V3 | **schema** | `verdict=manual_required` ⇒ 必须有 `manualRequired` 块 | `manual-required`（缺块） |
| V4 | **schema** | 有 `manualRequired` 块 ⇒ `verdict` 必须是 `manual_required` | `manual-required`（同时写 `verified`） |
| V5 | 混合 | 结构部分：`turn_terminal.terminalState=completed` 与 `partial=false` 的 `delivery` 必须带非空 namespaced `verificationId`（**schema 强制**）。规则部分（跨记录）：被引用的结果必须存在且 `verdict=verified` | 结构：`event-envelope-cases` 两条；规则：`event-envelope-cases` 三条（引用 failed / manual_required / 不存在） |
| V6 | **schema** | `terminalState=cancelled` ⇒ `finalizationAttempts` 必须存在且为 0 | `event-envelope-cases`（取消却记 1 次） |
| V7 | rule | `kind=human_attestation` ⇒ `independence=human`：机器独立性不能冒充人工背书 | `insufficient-evidence` |

schema 侧另有三条结构强制（不再是文字承诺）：命令类证据必须显式给出 `exitCode`；`evidenceReference.refType` 必须真的带有它命名的那种引用；`selfReportUsedAsEvidence` 恒为 `const false`。

## 9. 与 G1-1 的一致性

- 身份字段完全复用 `identity.schema.json` 的作用域与命名形式（`namespace:opaque-id`）；事件封套的 `identity` 是其**子集加上 `sequence`**，不新增 ID 种类。检查脚本断言事件 `identity` 的必填集与可选集**逐字段等于** G1-1。
- 接受记录直接复用 G1-1 的 `$defs.acceptanceReceipt`，本契约**不重新定义**它的字段，只在其上叠加 §2.1 的 `accepted → admitted` 生命周期（生命周期字段不在 G1-1 的 wire 形状里）。
- `user_intent` 事件必须引用 G1-1 的接受回执（`acceptanceReceiptRef`，schema 强制必填）与规范化摘要（`payloadDigest` + `canonicalizationVersion="g1-cjson-v1"`）。没有回执引用的 `user_intent` 视为契约违例：它意味着有人绕过接受语义直接写事件；回执引用不可解析见规则 A4。
- 幂等：接受记录处于 `accepted` 等价于 G1-1 的"接受记录已持久化"。同键同 payload 重发 → 原回执；同键异 payload → `submission_conflict`。本契约不改变去重键 `(profileId, backendId, sessionId, branchId, submissionId)`。
- `acceptedSequence` 与事件的 `sequence` 不是同一个计数器：前者是接受记录的序号，后者是 `(sessionId, branchId)` 内事件序号。两者都不跨作用域比较。

## 10. 反例：禁止自欺

以下每一条都是已经出现过或极容易出现的伪实现，必须在实现与测试中被显式拒绝：

1. **工具已改文件，崩溃后日志不知道曾派发。** 只有 turn 结束才持久化 tool intent。
2. **turn 结束才持久化 intent。** 等价于没有执行前 barrier。
3. **"跳过所有坏行"伪装成功恢复。** 把中段损坏当作可跳过的脏数据。
4. **kill 进程测试冒充断电测试。** 用 `terminate` 的绿勾声称 `synchronous=FULL` 的掉电承诺已成立。
5. **先 commit 引用、后落 blob。** 崩溃后得到"事件在、内容没了"的悬空引用。
6. **blob 缺失静默省略。** 读不到就当空内容继续，用户看到的是看似正常的残缺输出。
7. **`outcome_unknown` 写成 `not_started`。** 或者在恢复时把 `started` 直接当失败重跑。
8. **未知结果自动重试。** 尤其对 shell、邮件、上传、外部 DSH 任务，产生二次副作用。
9. **JSONL 当权威。** 或让 JSONL 与 SQLite 成为"必须同时成功的双写者"。
10. **把 `synchronous=NORMAL` 的实现说成掉电安全。** WAL + FULL 才是本契约基线；NORMAL 在掉电下可能丢已提交事务。
11. **两阶段提交只做一半。** 记录 durable 后立刻可被 history 读到（published），中间没有发布批次的概念。
12. **模型自报当验证。** 或者在 `claim.claimedBy="model"` 时用 `human_attestation` 拼出 `verified`。
13. **把 `manual_required` 写成 `verified` 加备注。**
14. **Kill 后 `sequence` 断裂却继续以同 `instanceEpoch` 发布。**
15. **用"最新库能打开"证明"旧版本会拒开新库"。** 后者必须单独测（T10 升级/回滚）。
16. **用回执持久化冒充事件已提交。** 客户端拿到 ack 就被当作"输入已入账"，重启后既不补事件也不报错。
17. **把接受进度记成事件水位。** 给事件一个 `accepted` 阶段或一个 `acceptedAt` 字段，于是"回执在、事件未提交"只能靠脑补。
18. **回执缺失却补一条 intent 事件。** 为了让状态机对齐而伪造接受记录，比丢失更难查。
19. **引用一个 failed / manual_required / 不存在的验证结果当作完成。** 只验"引用非空"不验"引用指向什么"。

## 11. 机器判据与 fixture 索引

所有 fixture 在 `fixtures/events/` 与 `fixtures/verification/`。它们表达**期望行为**，不表示任何产品实现已运行或通过。

| 文件 | 覆盖 | 对应本文 |
|---|---|---|
| `fixtures/events/submission-acceptance-vs-event.json` | 接受记录 `accepted → admitted` 与事件 `durable → published` 的配对：每条记录显式带完整去重键；回执在而事件缺失合法、admitted 必须有账、摘要漂移、回执引用悬空、事件落在别的 session/branch/submissionId、类目不是 `user_intent`；含 C6/C7 恢复口径 | §2.1、§7 |
| `fixtures/events/watermark-ladder.json` | 事件两段水位：段位与时戳一致（结构）、回退与跳级负例、时间序 W2 | §2.2 |
| `fixtures/events/crash-points.json` | C1–C8 八类崩溃点的恢复期望（含两个持久复合窗口） | §7 |
| `fixtures/events/operation-state-machine.json` | 合法/非法迁移（O1）、reconcile 必带块（O2）、lateNotice 与 unknown 不得 paired（O3/O4）、unknown 五条硬规则 | §3 |
| `fixtures/events/bad-tail.json` | 坏尾：允许截断的三条件、越界必须升级为中段损坏 | §6.3 |
| `fixtures/events/mid-log-corruption.json` | 中段损坏三种形状：行级 MC1/MC3、blob 级 MC2、页级 MC4；拒写、只读导出、不得跳过坏行 | §6.4 |
| `fixtures/events/disk-write-failure.json` | DF1 打在接受记录提交、DF2 打在事件提交；磁盘满 vs 写失败/fsync 失败互不合并，回执一律保留 | §6.1、§6.2 |
| `fixtures/events/blob-reachability.json` | 先落地后提交引用；`durability`/`reachable` 在事件中是常量（B1/B2）；缺失即 `blob_missing`；GC 可达性 | §5 |
| `fixtures/events/unknown-recovery.json` | `started` 无结果 → unknown → reconcile 三路（文件/幂等键/人工），含机器证据的四态与白名单（U5） | §3.2 |
| `fixtures/events/event-envelope-cases.json` | 11 类事件的正例与 schema 负例（含 opaque 签名、压缩不劈 tool 对、终态无验证、验证引用指向 failed/manual/不存在） | §2.2、§3.3、§8 |
| `fixtures/verification/verified-independent.json` | 独立进程证据封口（正例） | §8 |
| `fixtures/verification/model-self-report-rejected.json` | 模型自报被独立探针推翻时的诚实 `failed`，以及自报试图变成 `verified` 的四种失败路径（schema 两条 + V1/V2） | §8 |
| `fixtures/verification/manual-required.json` | `manual_required` 与 `manualRequired` 的双向结构约束（V3/V4）与空 instructions | §8 |
| `fixtures/verification/insufficient-evidence.json` | `failed` 与 `inconclusive` 的区分，`same_process`/`self` 不封口，`exitCode`/`refType` 结构负例 | §8 |

`fixtures/*` 全部为 JSON，可被标准库 `json` 解析；其中 `validEvents`/`validResults`/`validPairings` 必须通过对应 schema（配对还要通过 G1-1 的 receipt schema），`invalidEvents`/`invalidResults`/`invalidPairings` 必须被对应 schema 或规则拒绝，并各自带上被违反的规则 id（检查脚本会断言这一点）。

负例一律带 `rejectLevel` 与 `ruleId` 两个字段，用来区分拒绝层级：

- `rejectLevel="schema"`：记录本身结构非法，`events.schema.json` / `verification.schema.json` 必须拒绝它；
- `rejectLevel="rule"`：记录结构合法，但违反语义规则，schema 不得拒绝它——这正是"schema 通过 ≠ 契约成立"的可执行证据。

### 11.1 规则编号总表（哪条是结构、哪条只能靠规则）

| 编号 | 主题 | 层级 | 说明 |
|---|---|---|---|
| W1 | 事件段位与时戳一致 | schema | durable ⇒ `publishedAt=null`；published ⇒ `publishedAt` 为时间戳 |
| W2 | 事件时间序 | rule | `durableAt ≤ publishedAt` |
| A1 | admitted 必须有账 | rule | 回执 admitted 而日志无对应事件 |
| A2 | admitted 事件摘要 = 回执摘要 | rule | 同键异 payload 不得催生第二条事件 |
| A3 | accepted 无事件合法 | 正向断言 | 不得判为损坏或丢失 |
| A4 | 回执引用可解析 | rule | `acceptanceReceiptRef` 指向不存在的回执 |
| A5 | 配对事件同作用域同 submissionId | rule | 事件落在别的 session / 别的 branch / 别的 submissionId |
| A6 | 配对事件必须是 user_intent | rule | 作用域吻合但类目是 model_message |
| O1 | 迁移对合法 | rule | 状态对属于允许集合 |
| O2 | reconcile 必带块 | schema | `toState=reconciled` ⇒ 必须有 `reconcile` |
| O3 | 迟到结果只入审计 | schema | `lateNotice=true` ⇒ `pairState=audit_only` |
| O4 | 未知终态不得成对 | schema | `outcome_unknown` ⇒ `pairState=audit_only` |
| U1–U5 | unknown 五条硬规则 | rule | 不自动重试、不谎称未执行、reconcile 要有证据或人工、恢复不替人关闭（人工入口与 `attestation=user_attested`）、机器证据只关它证明得了的那一档（四态分开记、白名单、`reconcileOwner=current_process` 且无 attestation） |
| V1–V7 | 验证封口 | 见 §8.1 | V3/V4/V6/V5 结构部分由 schema 强制 |
| B1 | 事件只能引 fsynced 的 blob | schema | `durability` 常量 |
| B2 | 事件只能断言可达 | schema | `reachable` 常量 |
| C1–C8 | 崩溃点 | 判据 | 每个点两端核对，见 §7 |

### 11.2 从契约到验收的映射

- **T2（副作用恢复）**：§7 的八个崩溃点 + §6 的四类失败 + §3.2 的四条硬规则。G2 的 fuzz 必须按 C1–C8 分类统计，不能只报"随机 kill N 次全绿"。
- **T9（真实任务完成）**：§8 的 `verified` 判据；`claim.claimedBy=model` 永远不足以封口；`completed` 终态必须引用一条 `verdict=verified` 且**存在**的 VerificationResult。
- **T10（升级/回滚）**：§4.2 的 format marker 拒开 + `store-open-failure.md`；"旧版打开新库"必须单独取证据。
- **验收 T1 场景 1（幂等）**：§2.1 的接受记录状态机与 A1–A4；"回执在、事件未提交"必须被当作合法状态而不是损坏。

## 12. 版本与回滚

- 事件契约版本：`schemaVersion="g1-events-v1"`。新增事件类别或改字段语义 ⇒ 递增版本，旧 fixture 保留，不就地改口径。
- 验证契约版本：`g1-verification-v1`。
- 存储格式版本由 `format_version` + `format_marker` 承载，与契约版本不是同一编号；升级走 §4.3。
- 回滚面：契约版本号递增 + 升级前备份/manifest。回滚不得把新库反向改写成旧 schema（G0-4 §0-8）。
- 本契约尚未被验收，因此 `g1-events-v1` / `g1-verification-v1` 仍指"首个待验收版本"；本批对 schema 的收紧（见修订记录）发生在首次验收之前，不构成就地改口径。验收之后再变字段语义，必须递增版本并保留旧 fixture。

## 修订记录

- 2026-11-10：G1-2 首版，状态 `ready-for-review`。与 `events.schema.json`、`verification.schema.json` 同步落地。
- 2026-11-10（第二稿）：补齐 `fixtures/events/event-envelope-cases.json` 与 `fixtures/verification/` 四个 fixture；新增 §3.4 目标版本语义与 §8.1 规则编号表；把三处文字承诺改由 schema 强制（`target.versionState`、命令类证据必须有 `exitCode`、`refType` 必须携带它命名的引用）；补 `operation-state-machine.json` 的 O1–O4 定义。
- 2026-11-10（第三稿，Astra 审查后）：
  - **拆记录**：§2 由三段水位改为"提交接受记录 `accepted → admitted`"与"事件 `durable → published`"两条记录（§2.1/§2.2），新增 §2.3 提交点表；事件封套删除 `acceptedAt` 与 `accepted` 阶段；新增 fixture `submission-acceptance-vs-event.json` 与规则 A1–A4；C6/C7、DF1/DF2、§6.1/§6.2/§6.5 的口径同步改写。
  - **结构强制**：事件段位与时戳一致（W1）、`durableCommit` 必填且 FULL、`toState=reconciled` 必带 `reconcile`（O2）、`lateNotice`/`outcome_unknown` 只能 `audit_only`（O3/O4）、`completed` 必须带 `verificationId`、`cancelled` 必须 `finalizationAttempts=0`（V6）、非部分 `delivery` 必须带 `verificationId`、`manual_required ⇔ manualRequired`（V3/V4）、事件内 `blobRef.durability` 恒为 `fsynced`、`reachable` 恒为 `true`（B1/B2）。
  - **规则级补齐**：V5 拆成"结构：引用非空"+"规则：引用必须解析到 verified"三条负例（failed / manual_required / 不存在）；新增 §11.1 规则编号总表标注层级；中段损坏补页级场景 MC4 并区分行级/页级/blob 级。
- 2026-11-25：**只说清保留窗口的物理回收**（台账 P1-21）。§1 不变量 5 原文"不物理删除历史"与 §6.1"保留窗口的清理必须是策略性动作并留审计"自相矛盾：后者已经承认回收合法，前者把合法路径一并判成违例，实现按 §6.1 做（删除 + 水位行 + 审计同事务）反而被自己的引用条款指为违例。本版把不变量 5 收窄到它真正要守的东西——不改写、不静默删除——并把唯一的物理删除例外连同它的三个条件（声明窗口、同事务水位+审计、只动已 published 已结算且超出窗口的记录）写进不变量；§6.1 补"回收水位怎么被读侧看到"，点明水位表 `retention_floors` 与 `log_pruned` 审计三问可答：最早可读序列、累计拿走多少、依据哪条策略。不改任何字段语义，不递增契约版本。
