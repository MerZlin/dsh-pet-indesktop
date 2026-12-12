# G1-7 预算契约（budget）

状态：`ready-for-review`。本文件与 `turn-lifecycle.schema.json` 的 `budgetPayload`、`fixtures/turn/budget-wrapup.json` 共同构成预算契约。**不描述实现状态，也不含任何已冻结的阈值数字**：所有数值上限都是候选值，冻结归 G1-10（`5.0-ACCEPTANCE.md` §1.2/§1.3）。

架构口径唯一来源：`docs/plans/5.0-ARCHITECTURE.md` §7.6；书笔记 §3.5；反例登记 `docs/plans/5.0-REGRESSION-ASSETS.md` A-04。

---

## 1. 范围与不变量

适用对象：一次 turn 的预算计量、触发与收尾。

不变量：

1. **预算不是轮数。** 没有任何"10 轮/16 轮"位置：`rounds` 只有诊断字段，`productRoundCap` 结构上只能是 `null`，`isTerminalTrigger` 结构上只能是 `false`，`trigger.dimension` 的枚举里根本没有 `rounds`。
2. **每个维度都要有出处。** `limitProvenance ∈ {product_default, user_setting, policy_frozen, unmetered}`。"未计量"必须显式写 `unmetered`，不允许用 0 或无穷大冒充默认值。
3. **计量来自 durable 事件投影**（`scope.source` 结构常量）：预算快照是可重算的投影，不是内存里另一个计数器。
4. **触发后先收尾，再终态。** 收尾是有界 finalization：不启动新工具、不吞掉已有答案、保留已验证成果与未决项。
5. **已验证完成优先于预算。** 验证已通过时不得用 `budget_exhausted` 覆盖 `completed`。
6. **重启不重置。** token、已用降级次数、失败计数都从事件重算；重启不退预算。
7. **可拆。** 每个 token 数字必须能按请求拆开；"只有总量没有分项"和"拿单请求数字当累计"都是违例。

---

## 2. 维度总表

`budgetPayload.dimensions` 是**封闭集合**（缺任何一维都是结构违例）：

| 维度 | 单位（结构常量） | `observed` 是什么 | `limit` 是什么 | 触发含义 |
|---|---|---|---|---|
| `effective_progress` | `steps` | **连续无进展步数**（stall），不是成功步数 | 允许的最大连续无进展步数 | 长时间没有新证据/新状态/验证通过 |
| `repeat_fingerprint` | `repeats` | 最长重复指纹的重复次数 | 允许的最大重复次数 | 同一工具+参数+结果无变化地刷 |
| `consecutive_failures` | `failures` | 某一失败分类的连续次数（`byClass` 分列） | 允许的最大连续失败 | 同一条恢复路径反复失败 |
| `tokens` | `tokens` | 累计 input+output（含 cached input 分项） | 累计 token 预算 | 累计用量超预算 |
| `wall_clock` | `milliseconds` | 单调时钟累计（扣审批等待与休眠） | 墙钟预算 | 超时 |
| `cost` | `micro_usd` | 按定价版本算出的累计费用 | 费用预算 | 超费用 |
| `user_budget` | `tokens` | 用户设定口径下的已用量 | 用户显式设定的上限（`revision` 必填） | 用户自己的预算到顶 |
| `tool_resources` | `operations` | 并发在飞操作数（`inflightOperations`） | 并发上界 | 工具资源耗尽/堆积 |

> `effective_progress` 的语义是**停滞计数**，这一点在 schema 的 `dimEffectiveProgress.description` 里写明，并由 fixture `S-TEN-ROUNDS-NOT-A-LIMIT` 固定：10 个不同文件的有效读取 = `observed=0`（没有停滞），而不是 `observed=10`。这是"10 轮硬线"最容易被重新引入的地方，所以用命名+单位+fixture 三重钉住。

---

## 3. 有效进展的判定

`progress.effectiveSteps` 与 `progress.effectiveProgressKinds` 记录**正向**进展，`effective_progress` 维度记录**停滞**，两者互补：

| 算有效进展 | 不算有效进展 |
|---|---|
| 新证据（新文件、新目录、新外部事实） | 同一工具 + 规范化参数 + 结果摘要三者都无变化的重读 |
| 新状态（操作从 intent→started→committed 等真实迁移） | 只改了措辞的重复解释 |
| 文件摘要变化（`file_digest_changed`） | 只重排了上下文、没有新事实 |
| 测试/验证结果变化（含从 fail→pass、pass→fail） | 心跳、进度百分比、纯诊断事件 |
| 独立验证通过（`verification_passed`） | 模型自称"我已经完成了" |

`stepsSinceLastProgress` 必须与 `effective_progress.observed` 语义一致（同一停滞计数），`lastProgressAt` 为空表示本 turn 从未产生过有效进展。

## 4. 重复指纹

指纹 = `toolName + argumentsDigest + resultDigest` 三元组（规范化参数摘要与结果摘要都用 G1-1 的 `g1-cjson-v1`）。

| 契约 | 说明 |
|---|---|
| 只有**只读**工具允许计入重复折叠 | `repeatFingerprints[].` 只登记读类调用；写/删/执行/网络/桌面永远不进这个列表（规则 B9） |
| 三元组完全一致才折叠 | 参数不同、结果不同即不同指纹；"同一个文件读两次但内容变了"是不同的指纹 |
| 重复永不增加有效进展 | `countedAsProgress` 结构常量 `false`；重复计数进 `repeat_fingerprint.observed` |
| 显示可折叠，记账不可折叠 | UI 可以合并重复条目，但每次调用仍各有一条 `tool_result`；折叠显示不得让 `observed` 变小 |
| 折叠不得吞掉写工具 | 写工具重复出现是"在原地打转"的证据，必须暴露而不是隐藏（A-04 对抗反例） |

## 5. 连续失败分类计数

`consecutive_failures.byClass` 分四类，各自独立计数、各自独立重置：

| 分类 | 来源 | 重置条件 |
|---|---|---|
| `provider_error` | provider 适配层错误分类（限流/网络/协议/鉴权/截断） | 同类请求成功一次 |
| `tool_failure` | 工具 outcome=failed | 同工具成功一次 |
| `permission_denied` | 权限决定为 deny / 审批超时 | 该 operation 换参数后成功 |
| `verification_failure` | VerificationResult verdict=failed | 同任务验证通过一次 |

不允许"一个全局失败计数器"：把权限拒绝和网络限流混在一个数里，会让预算在完全不同的根因上误触发。`consecutive_failures.observed` 取各分类里的最大值，并在 `byClass` 里保留分项。

## 6. 各维度细则

### 6.1 tokens（累计，可拆）

- `observed = breakdown.inputTokens + breakdown.outputTokens`（规则 B11）；`cachedInputTokens ≤ inputTokens` 且单独列出（缓存命中的输入仍然是输入，只是计费不同）。
- `breakdown.requests` 必须 ≥ 1，且等于本次 turn 实际发出的请求数（含 finalization 的每一次尝试）。
- 被计量时 `breakdown` 是**必填**（schema 条件强制）：这正是"203,688 不可解释"的反面。
- 单请求数字不得当作累计（负例 `N-SINGLE-REQUEST-AS-TOTAL`：`observed=18400` 而分项和为 203,688）。
- 与 G1-8 的边界：G1-8 规定每请求 usage 的落账表与 cache epoch；本契约只规定"哪些字段计入哪个预算维度"。

### 6.2 wall_clock（单调，扣等待）

- `clock.source` 结构常量 `monotonic`：用挂钟时间会被系统时间调整和休眠打乱。
- `approvalWaitMs` 与 `suspendedMs` 必须单列并从预算扣除：用户去开会不该把预算烧掉，休眠醒来不该立刻超时。
- `observed` 是扣除后的有效执行时间。

### 6.3 cost（定价版本绑定）

- `costBasis ∈ {measured, estimated, unknown}`；`pricingRevision` 记录用了哪版价目。
- 定价未知时**不得报 0**：必须 `costBasis=unknown` 且该维度 `unmetered`（规则 B10）。把未知费用写成 0 会让"费用预算"永远不触发。

### 6.4 user_budget（显式、可审计、不可静默放宽）

- `limitProvenance=user_setting` 时必须带 `revision ≥ 1`（结构强制）与 `setAt`/`setBy`。
- 用户预算只能由用户动作改变；循环、模型、插件都不能在运行中放宽它。放宽必须是一条新的 `budget_snapshot`（新 revision）且对用户可见。
- 已判 `budget_exhausted` 的 turn 不因事后放宽而改写成 `completed`；要重跑就是新的 `submissionId`/`turnId`。

### 6.5 tool_resources（并发与溢出）

- `inflightOperations` 是当前在飞操作数；`spilledOutputBytes` 是已 spill 到 blob 的工具输出字节数（与 G1-2 blob 生命周期一致）。
- 该维度耗尽表现为"排队/拒绝新调用"，不是"静默丢弃输出"。

## 7. 不设轮数硬线

| 做法 | 判定 |
|---|---|
| `rounds.turnRounds` 记录实际轮数 | 允许（诊断用） |
| 按 `turnRounds ≥ 10/16` 结束 turn | **禁止**：`trigger.dimension` 枚举没有 `rounds`，`isTerminalTrigger` 常量 `false`，`productRoundCap` 常量 `null` |
| 用户显式设定"最多 N 轮" | 允许，但必须走 `user_budget`（`revision`+`setAt`+`setBy`）并可见；不得伪装成产品默认 |
| 达到 10 轮但仍有有效进展 | 必须继续（fixture `S-TEN-ROUNDS-NOT-A-LIMIT`：10 轮、10 个有效进展、`trigger=null`） |
| 达到 10 轮且资料已足够 | 走"已验证完成"，不是预算收口 |

规则 B5 在 schema 之外再抓一次：`turnRounds ≥ 10` 且没有任何维度 exhausted 的 snapshot 不得带 trigger。

## 8. 触发与有界收尾

顺序固定，不得颠倒：

1. **判定**：任一维度 `state=exhausted` 才可触发；`trigger.observed` 必须等于该维度的 `observed`（规则 B4）。
2. **记账**：先写 `budget_snapshot`（含 trigger、维度、wrapup 计划），再进入收尾——顺序反过来就会出现"已经收尾但账上看不出为什么"。
3. **收尾**（`wrapup`）：`bounded=true`、`noNewToolCalls=true`、`answerDropped=false`（三个结构常量），`finalizationAttempts ≤ 1`，`preservedProgressRef` 指向已验证成果 blob，`pendingItems` 列出未做项。
4. **终态**：`budget_exhausted` + 预算码，`budgetSnapshotRef` 指向第 2 步的快照。`partialResultsRef` 在没有有效进展时可以为 `null`，但只要有进展就必须保留（规则 B6）。
5. **例外**：第 1 步之前验证已通过 ⇒ 终态必须是 `completed`，预算事实照实记录（规则 B7、fixture `S-VERIFIED-COMPLETION-WINS`）。

收尾期间的行为约束与 `turn-lifecycle.md` §3.1 相同：不启动工具、不写入、不重放 steering；收尾失败（例如又一次 length）按 §3.2 的分类继续，仍然最多一次降级。

## 9. 恢复与持久

- 预算快照是 durable 事件投影（`scope.source` 常量），`scope.restartCount` 记录本 turn 期间重启次数。
- 重启后重算的计数**不得下降**（规则 B8）：`tokens.observed`、`tokens.breakdown.requests`、`cost.observed`、`effective_progress.observed`、`rounds.turnRounds` 五项逐项单调不减。**允许增加**：崩溃时还没落盘的那一条 usage 会在重启后由 reconcile 补齐，计数因此变大是诚实结果，不是"重置后重算"。
  - 反例只有一种：某项比崩溃前小（`N-RESTART-RESETS-COUNTERS`，整体回落；`N-RESTART-RESETS-ROUNDS`，只有轮数回落而其他项增长）。
  - 正例有两种：完全相等（`S-RESTART-KEEPS-COUNTERS`），以及合法增长（`S-RESTART-LEGAL-INCREASE`：tokens 100000→103100、requests 5→6）。
  - 旧版把 B8 写成"必须完全相等"，那会把上面这条合法增长判成违规，也和本节"不得下降"的措辞自相矛盾；已改为逐项单调不减。
- 已消耗的 finalization 降级次数不因重启退还（`resume.counters.attemptsAfterRestart ≥ attemptsBeforeRestart`）。

## 10. 可观测与可拆

审计/设置面板至少能看到：每个维度的 `observed / limit / provenance / state`、触发维度与触发时值、`wrapup` 是否保留了成果、`pendingItems`、以及 `tokens.breakdown` 的逐请求分解。UI 可以折叠显示，但不得只显示一个总数——A-04 的"203,688 无法解释"就是只有总数没有分项的后果。

## 11. 规则 B1–B11

| 编号 | 层级 | 内容 | 负例 |
|---|---|---|---|
| B1 | schema | 八个维度齐全、封闭；`rounds` 只有诊断位（`productRoundCap=null`、`isTerminalTrigger=false`）；`trigger.dimension` 枚举无 `rounds` | `budget-wrapup`（`x-rounds-trigger`、`x-roundcap`、`x-rounds-terminal`、`x-missingdim`） |
| B2 | schema | `unmetered` ⇔ `limit=null` 且 `state=unmetered`；计量维度必须有数值 `limit`；`user_setting` 必须带 `revision ≥ 1` | `x-unmetered-limit`、`x-userrev` |
| B3 | rule | `state` 必须与 `observed`/`limit` 比较一致（`observed ≥ limit` ⇔ `exhausted`） | `N-STATE-MISMATCH` |
| B4 | rule | 触发维度必须真的 exhausted，`trigger.observed` 等于维度 `observed`；预算终态的码必须由触发维度映射而来 | `N-TRIGGER-NOT-EXHAUSTED` |
| B5 | rule | 10 轮以上且无 exhausted 维度时不得有 trigger；轮数不得作为触发者 | `S-TEN-ROUNDS-NOT-A-LIMIT` 正例 |
| B6 | rule | 预算终态必须有收尾、必须保留已验证成果（有进展时 `partialResultsRef` 非空）、`wrapup.finalizationAttempts` 与终态一致 | `N-BUDGET-SWALLOWS-ANSWER` |
| B7 | rule | 验证已通过时不得判 `budget_exhausted` | `N-VERIFICATION-LOSES-TO-BUDGET` |
| B8 | rule | 同一 turn 跨重启的计数逐项单调不减（允许因 reconcile 补齐而增长，禁止任何一项下降） | `N-RESTART-RESETS-COUNTERS`、`N-RESTART-RESETS-ROUNDS`；正例 `S-RESTART-KEEPS-COUNTERS`、`S-RESTART-LEGAL-INCREASE` |
| B9 | rule | 重复指纹由 `scenario.calls` 重算：只有 ≥2 次的只读三元组可登记、`countedAsProgress` 恒 false、写类工具不得被折叠 | `S-REPEAT-FINGERPRINT` 正例 |
| B10 | rule | 费用未计量时不得报 0 或 `measured`；计量时 `costBasis` 必须是 `measured`/`estimated` | `N-COST-UNKNOWN-AS-ZERO` |
| B11 | rule | `tokens.observed = input+output`，`cached ≤ input`，`requests ≥ 1` | `N-SINGLE-REQUEST-AS-TOTAL` |

B2 目前只有结构强制（没有独立规则函数）；这一点在报告里如实标注，不把"schema 管了"说成"规则也验了"。

## 12. fixture 索引

| 文件 | 覆盖 | 正例 / 负例 |
|---|---|---|
| `fixtures/turn/budget-wrapup.json` | 10 轮有效进展不触发、重复指纹折叠、用户预算收尾、验证优先、重启不重置（含合法增长）、单请求冒充累计、费用未知报零 | 6 场景 / 8 规则负例 / 10 schema 负例 |

`budget-wrapup.json` 的 `scenarios[].calls` 是 B9 重算重复指纹的输入；`scenarios[].verifications` 是 B7 判定"验证已通过"的输入。

## 13. 反例：禁止自欺

1. **"达到 10 轮就收口"**——用轮数当预算，吞掉还能继续的进展。
2. **把 `effective_progress` 当成功步数**——10 轮有效进展被读成 10 次超限。
3. **重复折叠把不同参数/变化结果也算重复**——把真实进展折叠掉。
4. **写工具重复折叠**——掩盖"在原地改同一个文件"的失败模式。
5. **全局失败计数**——权限拒绝和网络限流混在一起误触发。
6. **只有累计 token 没有分项**——无法解释 203,688。
7. **拿单请求 token 当累计**——预算永不触发。
8. **费用未知报 0**——费用维度形同废纸。
9. **墙钟不扣审批等待与休眠**——用户开会/机器睡一觉回来任务就被判超时。
10. **触发后不保留成果**——预算收口变成"这一轮没做成"。
11. **收尾期间继续起工具**——"收尾"成了第二段执行。
12. **重启清空预算**——无限重试通道。
13. **事后放宽用户预算并把已终态的 turn 改回 completed**——改写历史掩盖预算事实。
14. **用 mock 生命周期声称预算行为已验证**——fixture 是契约样例，实机证据归 G2/G5。

## 14. 与 G1-8 / G1-10 的边界

- **G1-8**：持有每请求 usage 落账（含真实 cached input）与 cache epoch；本契约规定预算维度怎么用这些数字，不重复定义表结构。
- **G1-10**：冻结所有具体阈值（token/墙钟/费用/并发上限），并签署环境卡。本文件一律不给数字：fixture 里的 `200000`、`1800000`、`500000` 等只是**样例值**，用于表达比较关系，不构成产品默认值，也不得被引用为已冻结预算。
- **G2**：`pet-loop` 实现本契约；`S-*` 场景是 golden 期望，不是 G2 已完成。

## 修订记录

- 2026-11-10：G1-7 首版，状态 `ready-for-review`。与 `turn-lifecycle.schema.json` 的 `budgetPayload`、`fixtures/turn/budget-wrapup.json` 同步落地。
