# G1-8 上下文、压缩、cache epoch 与用量契约（context）

状态：`ready-for-review`。本文件与 `context.schema.json`、`fixtures/context/` 共同构成 G1-8 契约。它**不描述产品实现状态**，也不代表任何运行实现已通过；文中的"必须"是未来实现要被检查的行为，不是既有能力。

架构口径唯一来源是 `docs/plans/5.0-ARCHITECTURE.md` §14（provider 与 cache epoch）、§8.1（用量分项入 SQLite）；上游动因见 `docs/research/AI-AGENT-BOOK-K3-NOTES.md` §4.1、`REVIEW-ASTRA-1` §3.3/A09、`REVIEW-ASTRA-2` F08。冲突时以 ARCHITECTURE 为准。本文件只把上述条款落成可机器校验的形态，不新增也不修改架构决策。

依赖关系：`requestIdentity` 复用 G1-1 身份（超集），压缩事件复用 G1-2 `context_compaction`（不新增事件字段），持久化等级复用 G1-2 的 SQLite 基线。本文件不覆盖 IPC 帧格式（G1-3）、权限求值（G1-4）、turn 终态与预算（G1-7）。

---

## 1. 范围与不变量

适用对象：一次模型请求的**投影**（provider 看到什么）、把相邻请求分成可比较窗口的 **cache epoch**、把旧历史换成摘要时的**切点与指针**、请求前的 **token 估算**，以及请求后的**每请求用量账**。

不变量（任一被违反即为契约违例，不是配置项）：

1. **稳定就是字节相等，不是"语义差不多"。** 同一 epoch 内系统提示、工具定义、稳定字段的规范字节必须完全相等；任一字节变化必须有 epoch 承担后果（§3、§4）。
2. **易变事实只在末尾。** 当前时间、任务进度、工作区状态、权限状态、提醒、附件事实一律注入消息之后；写进前缀即违规（P2/P3）。
3. **epoch 由身份与稳定字节界定，不由时间、也不由装配次数界定。** `profileId / sessionId / branchId / provider / model / roleId / contextRevision(稳定) / toolSchema` 加 `stableBytes（systemPrompt、summary、driftGeneration）` 共同决定 epoch，其余任何变化都不得偷偷开新 epoch（E1/E2）。**assembleRevision 不是 epoch 输入**：它每次装配都 +1，只服务于请求/投影的顺序。
4. **同 epoch 严格扩展，跨 epoch 只记损失。** 同 epoch 内消息序列必须是前缀扩展；跨 epoch 的合法失效只记录缓存损失与原因，不是失败（S1/S2/E4/E5）。
5. **禁止整体文本前缀判定。** 判定必须基于结构化消息序列摘要。**禁止整份 JSON startsWith**（即禁止把整份 JSON 字符串做 `startsWith` 比较）：它既会误判合法追加，也会放过截断基准（S3/S5，§5.3）。
6. **压缩不劈 tool 对、有损摘要带无损指针。** 切点必须落在消息对之间，摘要必须能回到原文区间（K1/K2）。
7. **估算不是用量。** token 估算 = provider 基线 + 增量，只用于预算预测；它绝不进入 usage 账，也不替代 provider 报告（T1–T4）。
8. **用量逐请求落账、累计可拆。** 每请求一行（含真实 cached input），累计必须能由行重算；"只有总量没有分项"不是账（L1–L7）。
9. **缓存命中不改变计量。** 命中是计费折扣与观测，不是"输入变小"：`inputTokens` 仍是完整输入，`cachedInputTokens` 只是它的子集（L3/L8）。
10. **权威集合小且显式。** 本契约只允许两张权威表（`usage_request`、`cache_epoch`）；累计是缓存，估算与命中观测不进账（§9）。

---

## 2. 四件必须分开的事

上游四案共同的错误是把"稳定前缀"当成一体化承诺。本契约把四件事拆开，任何一件都不得顶替另一件：

| 事 | 记录 | 判据 | 不成立的推论 |
|---|---|---|---|
| 前缀稳定性 | `request_projection` | 同 epoch 内规范字节相等（P1） | ≠ 缓存命中；≠ 网络只传增量 |
| 缓存失效窗口 | `cache_epoch` + `prefix_assertion` | 身份 + 稳定字节派生 + 跨 epoch 记损失（E1–E5） | ≠ 命中率指标 |
| 上下文预算预测 | `token_estimate` | 基线 + 增量可重算（T1–T4） | ≠ usage；≠ 实际计费 |
| 实际用量 | `usage_request` + `usage_rollup` | 逐请求行可加总（L1–L9） | ≠ 估算；命中不让累计自动下降 |

ARCHITECTURE §14 的原话落成判据：**"稳定前缀只是帮助缓存命中：不保证命中，不等于网络只传增量，更不等于累计 token 自动下降"**。因此 `request_projection.cache.hitReportedByProvider` 只是 provider 上报的观测（可为 `null`），**命中或未命中都不改变任何契约判定**；fixture `structured-prefix-guard.json` 的 `provider-cache-miss-is-not-a-violation` 与 `prefix-stability.json` 的 `cache-hit-is-observation` 就是这两条的反例保护。

---

## 3. 稳定前缀与动态尾部注入

### 3.1 结构

一次请求的投影固定由三段落组成，顺序不可变（`context.schema.json` `$defs.requestProjection`）：

```text
prefix（稳定）:
  systemPrompt.text            系统提示原文（UTF-8，逐字节稳定）
  toolSchemas[]                工具定义，按首次出现位置固定顺序
  stableFields{}               稳定项目约定/人格规则等字符串键值
messages[]                     按 index 递增的有序消息，只带摘要与引用，不带正文
dynamicTail[]                  易变事实，position 恒为 "after_messages"
```

`messages` 与 `dynamicTail` 的区分就是"可变历史"与"易变事实"的区分：前者只能追加（S2），后者每次请求都可以不同。

### 3.2 字节稳定的定义与可重算摘要

稳定 = **同一 epoch 内 prefix 的 `g1-cjson-v1` 规范字节相等**（`sort_keys`、紧凑分隔符 `,` `:`、UTF-8、不转义非 ASCII）。摘要配方（schema 与 fixture 均按此重算，规则 P5/E3）：

| 配方名 | 覆盖对象 | 计算 |
|---|---|---|
| `prefix_digest` | 整段 prefix | `sha256(canon(prefix))`，计算时排除 `prefixDigest` 自身 |
| `system_prompt_digest` | `prefix.systemPrompt` | `sha256(UTF-8(text))` |
| `tool_definition_digest` | `toolSchemas[i]` | `sha256(canon(definition))` |
| `tool_schema_digest` | `toolSchemas[]` | `sha256(canon([{toolName, definitionDigest}, ...]))`，按线序 |
| `message_digest` | `messages[i]` | `sha256(canon({role, contentRef, toolCallId, pairRole}))` |
| `tail_digest` | `dynamicTail[i]` | `sha256(UTF-8(text))` |
| `stable_bytes_digest` | 稳定字节 | `sha256(canon({systemPromptDigest, summaryDigest, driftGeneration}))` |
| `epoch_digest` | 身份 + 稳定字节 | `sha256(canon({identity, stableBytes}))`（见 §4.1） |
| `text_bytes_digest` | blob 内容 | `sha256(UTF-8(text))` |

正文不进投影：消息正文在事件/blob（G1-2），投影只带 `contentRef` 与摘要。这样"前缀比较"不需要搬正文，也无法靠"重写正文再算前缀"蒙混。

### 3.3 规则

| 规则 | 内容 | 结构强制 or 规则级 | fixture |
|---|---|---|---|
| **P1** | 同一 epoch 内相邻请求的稳定前缀（systemPrompt + toolSchemas + stableFields）必须逐字节相等，消息部分必须是上一次的**前缀延长** | 规则级（跨记录） | `prefix-stability.json` `prefix-drift-inside-epoch` |
| **P2** | 易变事实只能出现在 `dynamicTail`，位置必须是 `after_messages` | 结构（`position` 常量；prefix 无该字段且 `additionalProperties:false`） | 同文件两条 `schema` 负例 |
| **P3** | 稳定前缀内不得含时间戳、请求 id、nonce、进度等易变值 | 规则级（值级扫描） | `prefix-stability.json` P3 负例 |
| **P4** | 工具定义固定在首次出现的位置：`orderIndex` 必须等于数组下标，epoch 内不得重排 | 结构（负数/非整数）+ 规则级（顺序一致性） | 两条 P4 负例 |
| **P5** | `prefixDigest` 必须等于按 §3.2 重算的值 | 规则级 | `prefix-stability.json` P5 负例 |

P4 的直接来源是书笔记 §4.1：**新工具/Skill 的完整定义按需加载并固定在其首次出现位置；不每轮重排工具、不重检"最相关示例"**。工具集合真的变了（增删或定义变更）不是"重排一下"，而是 `toolSchema.digest` 变化 → 新 epoch（E1），损失被记在 cacheLoss 里。

**P1 不替代 S1/S2，S1/S2 也不替代 P1。** P1 说的是"同一 epoch 内前缀字节相等"，而"这一次请求的前缀是不是上一次的前缀延长"由 §5 的 `prefix_assertion` 结构化判定：epoch 是**身份**，不是"消息没被改过"的证明。一个 build 把消息摘要塞进 epoch，会让每一次合法追加都换 epoch（历史会从动态尾跨进前缀），这正是 §8.1（设计文档）禁止的；一个 build 只靠 epoch 判断"前缀没变"，会把编辑/删除/重排当成同一缓存域，这是 S2 要抓的。

---

## 4. cache epoch

### 4.1 定义与派生

一个 cache epoch 是**缓存身份**：它回答"这两个请求是不是同一缓存域"，不回答"这两次请求的消息字节是否相同"（后者是 §5 的事）。身份与稳定字节（schema `$defs.epochIdentity` + `$defs.cacheEpoch.stableBytes`；除标 `?` 的三项部署字段外全部必填）：

```text
identity    = { contextRevision(stable), profileId, sessionId, branchId,
                provider, model, roleId,
                toolSchema{toolSchemaId, digest, toolNames},
                connectionId?, endpoint?, endpointDigest? }
stableBytes = { systemPromptDigest, summaryDigest|null, driftGeneration }

digest              = sha256(canon({ identity, stableBytes }))     // derivation.digest
stableBytesDigest   = sha256(canon(stableBytes))                   // derivation.stableBytesDigest
epochId             = "epoch:" + <idRule 位数>hex(digest)           // derivation.idRule 声明是 16 还是 32
```

三个决定，逐条都要能解释：

1. **`contextRevision` 是稳定 revision，不是 assembleRevision。** 每次装配都 `+1` 的计数器只用于请求/投影顺序，进 epoch 就等于每次请求都换域；本契约只认"稳定身份变了才动"的那个数（设计 §8.1）。
2. **profile/session/role 都是身份。** 两个 profile 的同文字请求、两个鱼-school 角色的同文字请求，是两个缓存域：观测层把它们合成一个 epoch，就会用一个角色的命中率描述另一个。`profileId` 因此既是 epoch 输入也是记录主键（E6）。
3. **adapter 是协议，部署才是缓存域。** `provider` 只说明用哪套线上协议（`openai_chat`、`anthropic_messages`…），同一个 adapter 后面可以有多个连接/端点，它们的缓存互不相通（同一模型的两次请求打到两个上游，是两次冷启动）。因此身份里另有 `connectionId`（一条连接 = 一把凭据 + 一个端点）、`endpoint`（规范化后的 `scheme://host[:port]/path`）与 `endpointDigest`（同一份文本**再加上按序排序的 query** 的 sha256）。三个字段在 schema 里是**可选**的，只为让旧记录继续合法：缺席表示"这条记录没有声明部署"，与声明了一个空部署不是一回事，也不得被读成"和任何端点同域"。`endpoint` 的规范化只保留会改变供应商缓存域的部分（scheme/host/port/path，scheme 的默认端口折叠掉），userinfo 与 fragment 一律丢弃、query 只以摘要形式进入身份——URL 里的凭据一个字节都不许进事件。三者任一变化记 `endpoint_switch`：adapter 没变，写 `provider_switch` 会让读者去找一次并不存在的协议切换。
4. **消息字节不在 epoch 里，`driftGeneration` 在。** 历史会随轮次从动态尾跨进稳定前缀，哈希消息会让合法 append 看起来像重建（§8.1）。消息是否只追加由 §5 的断言负责；而当断言发现前缀被**替换**（编辑/删除/重排）时，`driftGeneration` 递增——身份与稳定字节都不变，却必须是一个新域，否则同一 epoch 里会躺着两个不同的前缀。

`epochId` 是**派生值而不是选择值**（E2）：同一身份 + 同一稳定字节永远得到同一 id，任何一项变化必然得到不同 id。这消灭"手动换 epoch 号却忘了换内容"和"内容变了但沿用旧 epoch"两种失误。`idRule` 必须声明实际取了多少位十六进制（16 或 32）：两个写者取不同位数会给同一个 digest 发出不同 id，而 E2 无法把它和派生 bug 区分开。

权限/工具版本变化如何落入身份（不新增字段）：
- 权限**策略文本**变化 → 系统提示字节变化 → `systemPromptDigest` 变（必要时同时 `contextRevision` 递增，`context_revision_bump`）。
- 工具**定义**变化（含权限相关字段、描述、参数） → `toolSchema.digest` 变化（`tool_schema_change`）。
- 受控 finalization 降级导致系统提示或工具集变化 → 相应要素变化，失效原因记 `finalization_downgrade`。

### 4.2 生命周期

| 状态字段 | 开放 epoch | 关闭 epoch |
|---|---|---|
| `closedAt` | `null` | 时间戳 |
| `invalidation` | `null` | `{reason, closedAt, cacheLoss{reason, lostPrefixTokens, recorded:true}}` |

`recorded` 是常量 `true`：**一次没有记录损失的失效就是一次静默换 epoch**，正是 E4 要禁止的东西。

### 4.3 规则

| 规则 | 内容 | 层 | fixture |
|---|---|---|---|
| **E1** | 身份齐备并全部参与派生；任一项变化必须产生新 epoch，未变化不得换 epoch。**assembleRevision（每次装配 +1）不是身份**：把它放进 epoch 就是每次请求都换域 | 结构（必填）+ 规则级（跨记录一致性） | `model-changed-without-epoch-bump`、`role-changed-without-epoch-bump`、`assemble-revision-is-not-an-epoch-input` |
| **E2** | `epochId` 与 `derivation.digest` 必须按 §4.1 重算一致，`derivation.stableBytesDigest` 必须等于 `sha256(canon(stableBytes))`，`epochId` 的位数必须符合 `derivation.idRule` | 规则级 | E2 负例 |
| **E3** | 投影的 `epochIdentity` 必须与它声明的 epoch 记录逐字段相等；`toolSchema.digest` 必须能由该投影自己的工具定义集合重算；`branchId` 必须与 `identity.branchId` 一致 | 规则级 | 两条 E3 负例 |
| **E4** | 跨 epoch 必须有合法失效原因 + 已关闭的旧 epoch + `cacheLoss`；同 epoch 不得带 `cacheLoss`。`content_drift` 不是合法原因：它记的是"前缀被替换"，不是有人做了 switch | 规则级（`cacheLoss.recorded` 常量另在结构层） | `cross-epoch-without-cache-loss`、`cross-epoch-with-old-epoch-open` |
| **E5** | 跨 epoch 的**合法**失效不得判成 `violation`；同 epoch 不得记成 `legal_invalidation` | 规则级 | `legal-invalidation-judged-red`、`same-epoch-laundered-as-legal` |
| **E6** | `cache_epoch.profileId` 既是 epoch 输入也是记录主键：它参与 `epochId` 派生，且必须与引用该 epoch 的投影 `identity.profileId` 一致。两个 profile 的同字节请求不是同一缓存域 | 规则级 | `profile-mismatch-between-projection-and-epoch` |

**合法失效清单**（`invalidation.reason` 枚举）：`compaction`、`branch_fork`、`model_switch`、`provider_switch`、`endpoint_switch`、`role_switch`、`tool_schema_change`、`context_revision_bump`、`finalization_downgrade`。
**非合法原因**：`content_drift` —— 记录被改写/删除/重排导致前缀被替换。它同样会开新 epoch（`driftGeneration` +1），但这一对必须判 `violation` 而不是 `legal_invalidation`：没人做过 switch，是前缀被换掉了。

fixture `epoch-boundaries.json` 对各类给**不判红**的正例；其中 `model-switch-legal` 两侧 prefix 字节完全相同（同一系统提示与工具），仍然因为是另一个 model 而属于 `cross_epoch` 并记 4320 tokens 损失——**字节相同不等于同一 epoch，字节不同也不等于违规**。`role-switch-legal` 同理：同一段话换了角色是另一个域。

---

## 5. 同 epoch 的结构化前缀断言

**记录范围**：`request_projection.messages`（落地为 `prefixRecords`，并带 `recordsComplete: true`）覆盖**本请求真正发出的全部会话记录**，按 wire 顺序——不是只覆盖老到被折叠进稳定前缀的那部分。只记稳定前缀时，产品四轮 recency 窗口下的每次短会话都得到 `prefixRecords=[]`，守卫于是"比较了 0 条"却报"前缀成立"：一条不覆盖所发内容的记录表，无法对所发内容作任何证明。记录只收**会变成消息**的事件（`user_intent`/`model_message`/`tool_call`/`tool_result`）：权限决定、操作迁移、分支与终态是回合事实，不是 prompt 的一部分，计入只会让 `comparedMessages` 报出一个不是消息的数。

**非历史的一次性块**：调用方在装配之后追加的每请求状态（子任务完成结果、在飞子任务坐标）**不是记录**：它没有durable id、每轮按设计重建、下一轮的副本落在会话本轮新增内容之后。因此投影把它单独记在 `injected{tokens,digest,blocks}` 里，**不参与比较**。真实矩阵上正是这块造成"wire 公共前缀截止于上一轮的块起点、每轮损失 36–119 tokens"，而记录表（正确地）仍在延长——两个账各自成立，且不再互相沉默地矛盾。

### 5.1 判定算法（必须照此实现，不得换成文本比较）

```text
输入：previous、current 两条 request_projection（同一 session 的相邻请求；跨 session 不构成相邻对，直接不比较）
1. 若 previous.epochId != current.epochId：
     → epochRelation = cross_epoch
     → 不做消息前缀断言（messagePrefix = null，S4）
     → 取旧 epoch 的 invalidation，写 cacheLoss{reason, lostPrefixTokens, recorded:true}
     → verdict = legal_invalidation（E5），**除非** reason = content_drift：
        那是前缀被替换（编辑/删除/重排），verdict = violation 并在 violations[] 里列出 S2。
        请求照常发出；新 epoch 的 stableBytes.driftGeneration 已 +1，所以后续比较不会跨错域
2. 若同一 epoch 且 previous 携带**至少一条**记录：
     → 比较 systemPrompt 字节、toolSchemas（名称序列 + definitionDigest 序列 + 顺序）、stableFields
     → 逐条比较 messageDigest：previous.messages[i] 必须等于 current.messages[i]（i 从 0 到 len(previous)-1）
     → isPrefix = 全部相等；firstDivergentIndex = 首个不等下标（若 current 更短则 = len(current)）
     → comparedMessages 必须 = len(previous.messages)
     → stableFieldsEqual / toolSchemaOrderEqual 任一为 false，或 isPrefix 为 false ⇒ verdict = violation
       并在 violations[] 里列出 S1（稳定字段）或 S2（消息序列）或两者
2b. 若同一 epoch 但 previous **不能作为完整基准**（一条记录都没有，或 `recordsComplete` 为假——
     即它写于"记录覆盖整个请求"之前，只记了被折叠的那部分）：
     → messagePrefix = null、verdict = not_verified
     → 不写 violations[]、不写 cacheLoss、不动 epoch/driftGeneration
     `referenceComplete` 此时必须为 false（规则 S5）。
     理由：这一刻任何"前缀成立"要么是关于空集的真命题，要么只覆盖了 prompt 的一部分。旧实现在这里给 isPrefix=true + comparedMessages=0 +
     verdict=ok，于是一条**没比较过任何东西**的断言读起来像"已验证"——真实矩阵上每个短会话都是这样
     （`REAL-CACHE-REPORT-2026-11-23.md` §7.5.2：`prefixRecords=[]`/`comparedMessages=0`/`isPrefix=true`）。
     not_verified 既不阻断请求也不换域：它只表示这次没有证据。
3. 禁止任何一步读取序列化后的整份 JSON 文本做 startsWith（S3）
4. 基准不完整（截断/未闭合的 previous）⇒ 不能比较（S5）
5. 断言记录的 isPrefix/comparedMessages/firstDivergentIndex 必须等于重算结果（S6）
```

### 5.2 规则

| 规则 | 内容 | 层 | fixture |
|---|---|---|---|
| **S1** | 同 epoch 内稳定字段失真必须判 `violation` 并列出 S1 | 规则级 | `stable-field-drift-caught-red`（正例：守卫红了）+ `S1` 漏判负例 |
| **S2** | 同 epoch 内消息序列不再前缀扩展（编辑/删除/重排/中间插入）必须判 `violation` 并列出 S2。生产者明知前缀被替换时必须开新域（`stableBytes.driftGeneration` +1）并把这一对记成 `cross_epoch` + `violation` + `cacheLoss{reason:content_drift}`：请求照发，但两个前缀不再被当成同一个缓存 | 规则级 | `edited-message-caught-red`、`middle-insert-missed`、`edited-message-reported-ok`、`replaced-prefix-is-a-violation-and-a-new-domain` |
| **S3** | 判定方法必须是 `structured_message_prefix`；禁止整份 JSON 文本 startsWith | 结构（`bytesStartWithCheckUsed` 常量 false）+ 规则级（`method` 取值） | `byte-starts-with-method` + 一条结构负例 |
| **S4** | 同 epoch 且**比较过至少一条记录**必须断言消息前缀；跨 epoch 不得断言（跨域的分歧下标写在 `violations[]` 里）；previous 无记录时 messagePrefix 必须为 null 且 verdict = `not_verified`（**禁止** `comparedMessages=0` + `isPrefix=true` + `ok`） | 规则级 | `cross-epoch-still-asserts-messages`、`same-epoch-without-message-assertion` |
| **S5** | 用作比较基准的投影必须是完整的；截断基准不能作为前缀依据 | 规则级 | `truncated-basis` |
| **S6** | 断言记账必须等于重算（isPrefix / comparedMessages / firstDivergentIndex） | 规则级 | `is-prefix-claim-lies`、`compared-count-lies` |

注意 S1/S2 的**方向性**：规则违例不是"守卫报了红"，而是"守卫该报红却没报"。断言是**生产者职责**，不是测试职责：每个请求都要比较一次（同一进程内相邻请求），结果随投影一起留给用量记录（§8）。守卫发现前缀被替换时**不得阻断请求**——请求是用户的，缓存是它的代价；要做的是记下来 + 开新域，让后续计量不跨错域。

比较的基准是"本会话上一次请求的投影"，跨 session 不比较（两个会话不是相邻对），跨重启在有持久投影之前不比较（`null` 是"看不到上一次请求"，不是"前缀没问题"）。`structured-prefix-guard.json` 的 `cases` 里 `edited-message-caught-red` 与 `stable-field-drift-caught-red` 是**合法产物**（verdict 就是 `violation` 且列了 S1/S2）——这正是"故意破坏必须红"的正例。

### 5.3 为什么禁止整体文本前缀（两条反例，均可复算）

`structured-prefix-guard.json` 的 `counterexamples`：

| 反例 | previous 字节 | current 字节 | `naiveStartsWith` | 结构化判定 | 说明 |
|---|---|---|---|---|---|
| 合法追加被误判 | `{"messages":[{"c":"a"}]}` | `{"messages":[{"c":"a"},{"c":"b"}]}` | **false** | isPrefix = true | 数组/对象闭合符使合法追加不满足字节前缀（A1 §3.3 原例） |
| 截断基准被误收 | `{"messages":[{"c":"hel` | `{"messages":[{"c":"hello"}]}` | **true** | 不可比较（基准不完整） | 字节上确实"前缀成立"，但它不是完整消息序列，作为依据等于接受一次半帧 |
| 字节不同但跨 epoch | `{"prefix":"same","epoch":"e1"}` | `{"prefix":"same","epoch":"e2"}` | false | 合法失效（cross_epoch） | 字节不相等不是违规证据 |

两条反例说明同一件事：**字节前缀在两个方向上都不可靠**——会把合法追加判红（假阳性），也会把截断基准判绿（假阴性）。因此 `bytesStartWithCheckUsed` 在 schema 里是常量 `false`：写成 `true` 的断言**无法被序列化**。

---

## 6. 压缩：切点、有损摘要与无损指针

压缩事件本身属于 G1-2（`context_compaction`，7 个 payload 字段：`contextRevision / cacheEpoch / reason / summaryRef / eventRange / losslessPointer / splitsToolPair`），本契约**不新增字段**，只补切点规则与它和 epoch 的关系。fixture `compaction-cuts.json` 的 8 个 scenario 事件全部按 `events.schema.json` 校验（另有一条结构负例把 `splitsToolPair` 置 true，被 G1-2 直接拒绝）。

### 6.1 切点定义

```text
cut.atMessageIndex = 被替换区间 [0, atMessageIndex) 后第一条被保留消息的下标
replacedMessageCount 必须 = atMessageIndex
tool pair（同一 toolCallId 的 call 与 result）必须整体落在切点同一侧
```

### 6.2 规则

| 规则 | 内容 | 层 | fixture |
|---|---|---|---|
| **K1** | 切点不得把 `tool_call` 与其配对 `tool_result` 分到两侧；`replacedMessageCount` 必须等于切点下标 | 规则级（G1-2 的 `splitsToolPair:false` 是结构层同义约束） | `K1-cut-splits-first-pair`、`K1-cut-splits-second-pair` |
| **K2** | 有损摘要必须带无损指针：`losslessPointer` 同时有 `eventRangeStart/eventRangeEnd` 与 `rawRef` | 规则级（G1-2 里 `rawRef` 可选，所以这条只能靠规则兜住） | `K2-summary-without-lossless-pointer` |
| **K3** | 事件的 `contextRevision` 必须等于新 epoch 的 revision；`cacheEpoch` 必须是**旧** epoch 的 id；旧 epoch 必须已关闭且失效原因为 `compaction` | 规则级 | `K3-revision-not-bumped`、`K3-old-epoch-reason-not-compaction` |
| **K4** | 摘要的证据范围必须落在它替换的事件范围内（`eventRange.fromSequence ≤ summary.scope.start` 且 `scope.end ≤ toSequence`） | 规则级 | `K4-summary-scope-outside-range` |

`reason`（G1-2 枚举 `manual/budget/overflow/branch`）与 epoch 失效原因（`compaction`）是两套词表，不互相替代：前者说"为什么触发"，后者说"哪个 epoch 结束"。

### 6.3 压缩的五层，与先跑的第 2/3 层（P1-17）

压缩按代价从小到大分五层。**折叠整轮（第 4 层）是唯一会改写稳定头的层**：新摘要 = 新的 `stableBytes.summaryDigest` = 新 epoch，缓存全失效。所以它前面必须有两层便宜的：

| 层 | 做什么 | 代价 | 是否动稳定头 |
|---|---|---|---|
| 2. 噪声丢弃 | 丢工具结果里不承载信息的字节：空行连段、同一行连续重复、开头完全相同的超长同质行、心跳/进度行，以及**同一轮内被后续同类读取取代**的读取正文 | 零模型调用，纯函数 | 否 |
| 3. 消息级微压缩 | 单条过长的工具结果只交付**头 + 尾**，中间省略并给出原文位置 | 零模型调用，纯函数 | 否 |
| 4. 折叠整轮 | 把一段记录换成摘要（§6.1 的切点规则） | 一次模型调用 + 新 epoch | 是 |

两层的判据（实现常量在 `crates/pet-context/src/cheap.rs`，读这段的人：排查"为什么模型没看到某段工具输出"的人、验收这两层的人）：

| 规则 | 阈值 / 权威常量 | 行为 |
|---|---|---|
| 空行段 | `NOISE_BLANK_RUN = 3` | 连续 ≥3 个空行合成 1 个；2 个空行是排版，不动 |
| 重复行 | `NOISE_REPEAT_RUN = 3` | 连续 ≥3 行完全相同 → 只留第一行 |
| 同质长行 | `NOISE_LONG_LINE_CHARS = 160`、`NOISE_PREFIX_CHARS = 60`、`NOISE_HOMOGENEOUS_RUN = 3` | 连续 ≥3 行都 ≥160 字符且前 60 字符相同 → 只留第一行；短行永不按同质丢弃 |
| 心跳/进度行 | `NOISE_PROGRESS_CHARS = 120` | 只报时钟的行（`heartbeat`/`still running`/`progress:`/`eta:` 开头、纯百分比、进度条形状）丢弃；超过 120 字符的同形行视为内容，保留 |
| 被取代的读取 | 只在**同一轮内**生效 | 同一 `toolName` + 同一 `normalizedTarget` 在本轮被后续**成功**读取覆盖，且两者之间有该目标的写操作时**不**丢弃。正文换成一行指针（写清取代它的 `sequence` 与原文 digest），消息本身不删（K1：call 与 result 不拆） |
| 微压缩触发 | `MICRO_COMPACT_TRIGGER_CHARS = 6000` | 纯文本工具结果超过 6000 字符 → 交付头 `3/5` + 尾 `2/5`（`MICRO_COMPACT_HEAD_PARTS/TAIL_PARTS`），中间省略；至少省 `MIN_NOISE_SAVING_BYTES = 200` 才动。`fs.read` / `doc.read` 不做正文噪声清扫，且在交付上限内不做中段省略；超限交付和被取代的读取规则照旧 |
| 微压缩上限 | 交付上限仍是 §7.4 的 24 000 字符；省略标记另占 `MICRO_MARKER_CHARS = 400`（超上限路径为 `DELIVERY_MARKER_CHARS = 128`，与 §7.4 的"上限 + 标记"一致） | 不是截断：标记写清"显示了 N of M 字符"、"省略的是第 A..=B 个字符"、"用 `<参数>=<值>` 继续读"。**参数名和单位都取产生这条结果的工具自己的 schema**（`cheap::Continuation::for_tool`，逐条列在它的文档注释里，值也从工具自己的输出里读）：`web.fetch`/`recall` 写 `offset=`（字节偏移，与它们自己的 `truncated.nextOffset` 同口径），`skill.read` 写 `cursor=`（字节偏移，即上一页的 `nextOffset`），`fs.read` 写 `startLine=`（1-based 行号，数字直接读自答案每行的 `{行号}→` 前缀 —— 从第 500 行起的一页续到 500 几，不是从 1 数起）。**没有可靠游标的工具不写指针**（`fs.list`/`fs.search`/`fs.glob`/`web.search`/`mcp:*` 等，以及正文里没有行号前缀的 `fs.read` 结果），只写省略区间与 recorded output：编一个工具会拒收的 `startChar` 不是"弱一点的指针"，而是让模型白跑一次调用；`doc.read`（0 起 `startChar`/`nextStartChar`）与 `exec.run`（`readBack.nextStartLine`）的游标在它们自己的 JSON 信封里，由 §7.4 的信封拟合与工具摘要承载，本层不重述。标记按详细度依次回退（详细 → 带区间 → 只带区间 → 只报省略量），有指针时优先保住指针 |

不变量：

1. **不动稳定头。** system prompt 与摘要一个字节都不改；两层只在工具结果的正文上工作。用户/模型消息、行序、配对关系都不变 —— 丢掉的是字节，不是消息。
2. **不猜。** 结构化输出（JSON 对象/数组）不做噪声丢弃，也不做中间省略：从 JSON 里删行等于替读者决定哪几行是承重的，剩下的东西已不是它自称的那份文档。带分页信封的结果按 §7.4 的游标走，也不做中间省略（游标本身就是回查入口）。
3. **先记账再丢。** 每一次丢弃都进 `cheap` 账（`pet-context` 的 `CheapAccount`）：哪一类（`blankRuns` / `repeatedLines` / `homogeneousLongLines` / `progressLines` / `supersededReads`）、多少行、多少字节、为什么可丢、被丢内容的第一个例子。账挂在一次装配的状态上；账为空时不写字段。
4. **省的要比记账多。** 丢掉的字节数必须减去"说明这次丢弃的那行提示"的字节数仍 ≥ `MIN_NOISE_SAVING_BYTES`，否则整层不生效（否则这条层会让请求变大）。
5. **一条开关。** `ContextBudget.cheapLayers = false` 同时关掉两层，产出的字节与只有折叠层的构建逐字节相同。默认 `true`。
6. **确定性。** 两层的判定只依赖被记录的事件内容（同一条工具结果、同一轮的事件集合），所以同一段历史重建出同样的字节；一轮永远整轮落在前缀或尾部（切点落在 user intent 之间），因此"今天在尾部、明天进前缀"的一轮不会因为搬家而改写。

### 6.4 摘要的时间维度与回查入口（P1-18）

摘要是有损的，指针不是。摘要产物（`summaryRef` 指向的 blob，由 `pet-context::summary_document` 写出）必须同时给出三件事：

| 字段 | 内容 | 写给谁 |
|---|---|---|
| `timeRange.fromRecordedAt` / `toRecordedAt` | 被折叠记录的 `recordedAt` 最早与最晚值（取自记录本身，不是写摘要的时刻） | 需要把两份摘要排序、或判断"某条事实在另一条之前还是之后"的读者 |
| `sections.*[].origin.sequence` | 每个保留条目来自哪条记录（`sequence`）；来自工具结果时还有 `origin.digest`（`outputRef.digest`）与 `origin.recordedAt` | 想核对摘要有没有胡说的人 |
| `recall` | `fromSequence` / `toSequence`（= `eventRange`）、`timeRange`，以及一句 `how`：怎么用上面这些数字回原文 | 拿到摘要但没拿到对话的人 |

渲染进摘要正文的还有两处：抬头里的 `recorded <from>..=<to>`，以及 `dropped before folding: …`（§6.3 的账：哪几类、多少行、多少字节、为什么可丢）。**账进正文**是因为模型下一次看到的就是这段正文；**指针进 blob** 是因为正文每个字节都在缓存前缀里，不能为了指针把它写长。

回查怎么做（`recall.how` 的展开）：

1. 要整段原文：按 `recall.fromSequence..=recall.toSequence` 从持久日志读事件；`context_compaction` 记录的 `losslessPointer.eventRangeStart/End` 是同一区间，`losslessPointer.rawRef` 就是这段区间事件的 blob（K2）。
2. 要某一条事实的原文：取该条目的 `origin.sequence`，从日志里取那条记录；是工具结果时用 `origin.digest` 从 blob 存储读原始正文。Rust 侧的两个入口是 `pet_context::entry_source(&entry, &events)` 与 `pet_context::entry_blob(&entry, &blobs)`。
3. 摘要由模型写的那部分（`summarySource = model`）：写摘要的请求（`pet_context::summary_request`，规则文本 `SUMMARY_REQUEST_RULE`）要求每条明细带 `sequence`，且**必须落在冻结区间内**；`adopt_semantic_summary` 会校验，越界的答案整份拒收并给理由 —— 否则摘要里会出现任何读者都解析不了的指针。

---

## 7. token 估算：provider 基线 + 增量

### 7.1 形状

```text
baseline = { systemPromptTokens, toolSchemaTokens, protocolOverheadTokens, totalTokens }
increments[] = { source: message | dynamic_tail, index, tokens }
estimatedInputTokens = baseline.totalTokens + Σ increments.tokens
```

基线是**per provider + per model** 的实测/标定值，不是全局常量。fixture `token-estimation.json` 给了两个 provider 的基线（openai-compat 2,100 / anthropic 2,140），同一份系统提示与工具定义得到不同基线，用来钉住"跨 provider 复用基线"是错的。

**`tool_result` 不作为独立 source（修正）。** 旧版枚举里有 `source: "tool_result"`，但投影里没有与它对应的索引空间：工具结果就是 `messages` 里 `pairRole="result"` 的那一条（带 `toolCallId` 与 `messageDigest`），`dynamicTail` 只放"末尾注入的动态事实"。给工具结果再开一个 source，会出现两套索引和两套覆盖判据，而 `T4` 只能校验一套。现在：

- 工具结果按 `source="message"` + 该消息的 `index` 计入（`estimate:t03` / `projection:tok-oai-toolresult` 就是这么算的：第 3 条 `role="tool"`、`pairRole="result"` 的消息单列一条增量）；
- `source="tool_result"` 在结构上写不出来（枚举只剩两值），负例 `estimate:n-toolresult-source` 证明它被拒。

### 7.2 规则

| 规则 | 内容 | 层 | fixture |
|---|---|---|---|
| **T1** | `estimatedInputTokens` = `baseline.totalTokens` + Σ increments | 规则级 | `T1` 负例（差 1） |
| **T1b** | `baseline.totalTokens` = 三个分项之和 | 规则级 | `T1b` 负例 |
| **T2** | 估算的 `provider/model` 必须与所引用投影所属 epoch 的 provider/model 一致 | 规则级 | `T2` 负例（跨 provider 复用） |
| **T3** | 估算不得充当 usage：rollup 只能由 `usage_request` 行派生 | 规则级（`usageSource` 枚举里也没有 estimate，属结构层第二道闸） | `T3` 负例 |
| **T4** | 增量必须逐项覆盖投影的每条消息与每个动态事实（不重不漏）；工具结果按 `pairRole="result"` 的消息计入 `message`，没有第四个来源 | 规则级 + 结构（枚举） | `T4` 负例（漏第 1 条消息）、`estimate:n-toolresult-source`（结构） |

`notUsage: true` 是常量。估算的作用是**请求前的预算预测**（例如判断"这一轮还能不能塞下"），它不是对账依据：对账只认 §8 的 provider 报告。

### 7.3 窗口事实：声明，不是默认值

上下文预算、单次请求的输出上限、压缩阈值全部由模型声明的两个数字派生：

```text
contextWindow     模型能容纳的输入 + 输出的总 token 数
maxOutputTokens   一个回答最多能占多少
```

这两条是**模型事实**，所以没有缺省值。声明源只有三个，优先级从高到低：

| 顺序 | 来源 | 形态 |
|---|---|---|
| 1 | 显式 CLI 覆盖 | `--context-window <tokens> --max-output-tokens <tokens>`，两个必须同时给 |
| 2 | 产品模型配置 | `--model-config <file>`：`{"models": {"<id>": {"contextWindow": N, "maxOutputTokens": M}}}`，只给一半等于没声明 |
| 3 | provider 模型元数据发现 | `GET {base}/models` 里该模型条目（`context_length` / `max_model_len` / `max_context_length` / `top_provider.max_completion_tokens` 等拼写都被投影），或脚本 provider 自己声明的能力 |

三源都没有声明时**拒绝执行**，错误信息必须列出三个来源与声明方式（`pet-providers::resolve` 的 `UndeclaredLimits`）。禁止以任何数字代填：此前的 16 000（上下文）、4 096（provider 侧输出钳制）、1 024（循环缺省输出）、512（CLI 缺省输出）全部移除，因为这四个数字让真实请求既可能撑爆小窗口模型，也可能把一个 128k 模型限制在 4k 的输出内。

派生关系（任一条都不得再引入独立常量）：

- 上下文预算 `ContextBudget { maxTokens, reservedOutputTokens, keepRecentTurns }` = `{ contextWindow, maxOutputTokens（被调用方上限收窄）, 结构性保留轮数 }`；
- 单次请求的 `max_tokens` = `min(声明 maxOutputTokens, 调用方上限, contextWindow − prompt 估算)`；差值为 0 时**拒绝发请求**并报出两个数字（prompt 估算与窗口），不发送一个端点必然拒绝的请求；
- 费用/请求数/墙钟预算是**另外三个独立维度**（`contracts/budget.md`），不由窗口派生，也不替代窗口。

估算口径：按**序列化字节 / 4**（CJK 一字三字节≈一 token，按字符数 ÷4 会把中文低估约三倍），并计入 `reasoning` 文本、`tool_calls` 的名称与参数、`toolCallId`——它们都在端点收到的请求里。

本批不新增 fixture：上述行为由 Rust 测试钉住（`pet-providers` 的来源优先级/非法值/未知模型消息、`pet-context` 的 32k/128k 派生与中文/工具/推理估算、`pet-harness` 的请求 `max_tokens` 与未声明窗口的拒止）。

### 7.4 工具结果的交付页

一条工具结果进入模型前有交付上限（`pet-context` 的 `MAX_TOOL_TEXT_CHARS`，24 000 字符）。它**不是内容上限**：

- 自带分页信封（`text` + `startChar` + `totalChars`，`doc.read` 即此形态）的工具结果，被缩成"同一页的更小一页"：交付文本是原页的前缀，`nextStartChar = startChar + 实际交付字符数`，`chars` 是实际交付数，`totalChars` 仍是整份正文长度，`hasMore` 在还有正文时保持 true。按交付页的游标逐页调用即可取回整份内容——把序列化 JSON 直接截断（旧行为）会让游标指向模型从未读过的位置，并让 `hasMore` 撒谎。
- 不能分页的工具结果按显式标记截断，写明展示了多少、总共有多少；绝不静默丢内容。**标记里的续读指针只在工具真有那个参数时才写**：参数名与单位取工具自己的 schema（`cheap::Continuation::for_tool`），值是工具自己输出里的那个数（`fs.read` 的 `startLine` 读自每行的 `{行号}→` 前缀，`web.fetch`/`recall`/`skill.read` 是已交付字节数），工具没有可靠游标就只写省略区间与 recorded output —— 写一个会被拒收的参数名等于把一次调用变成一次驳回。
- **`exec.run` 的完整输出有一条可回查的路**（P1-7）：输出被截断时（`preview.complete=false`，或某个流没到 EOF），完整捕获会落到工作区内 `<workspace>/.pet-scratch/tool-output/<sha256 前 16 位>.log`——落的是**记录下来的正文**（`stdout` 之后接 `[stderr]` 段，与 `preview` 取窗的那份同源、且已脱敏），不是转义后的 JSON 信封，因为字符游标只有在正文上才有意义。`details.readBack` 给出一份，结果信封顶层的 `readBack` 是**同一块**（模型读到的是 `outputRef` 里的信封，不是摘要，所以路径必须落在信封里并被交付页的头部截断覆盖；摘要里也写明路径与那条可照抄的 `fs.read` 调用）。块内字段：`path` / `bytes` / `sha256` / `nextStartChar` / `nextStartLine` / `continuation`。`fs.read` 不为它开门：`.pet-scratch` 在工作区内，走的是同一道栅栏，没有第二条读路径。
- **`preview.nextStartChar` 现在有消费者**：它是正文字符偏移，落地文件就是正文，`readBack.nextStartLine` 是它落在的行号（行口径与 `fs.read` 相同），`continuation` 即 `{"tool":"fs.read","arguments":{"path":…,"startLine":…}}`。所以取回被省略的那段不需要重跑命令（命令可能有副作用）。`outputRef` 那个 blob 仍是内容寻址字节流，**没有**字节偏移游标：按偏移回查一律走 `readBack.path`。
- **该区有界，且不是工作区垃圾场**：保留期 24 小时（本进程刚落地的文件不按年龄清）、单文件 4 MiB、总量 32 MiB、文件数 64；超限时先丢最旧的，丢掉哪些写在 `readBack.retentionDropped` 与摘要里（点名，不只计数——游标被清掉的模型得能看见这一点）。区内只认 `<16 位小写十六进制>.log` 这一种名字，其它路径（用户自己放在 `.pet-scratch` 里的文件、`.pet-scratch` 之外的一切）一律不读不删；整个区只新增一个点目录。落地发生在子进程收割完之后、第二次工作区扫描之前，因此 `.pet-scratch/` 下的文件会出现在那次扫描的差异里，`exec.run` 把这一段路径从 `workspaceChanges` 的 added/modified 中剔除（它是工具自己的副本，不是命令产出），工作区变更集与"没有文件被添加或修改"的判断不受影响。答案本来就完整的 run 不建这个目录，`details` 与信封里都没有 `readBack`。
- **`fs.read` 的窗口是行，不是字节**：参数只有 `startLine`（1 起，缺省 1）与 `lineCount`（缺省：在本次答案的字节预算内读到文件末尾），答案里每行都带自己的真实行号（`{行号}→{行内容}`，U+2192），`startLine`/`endLine`/`linesReturned`/`totalLines`/`nextStartLine` 与 `continuation` 用的是同一套行口径。因此"还有多少没读"由工具自己用 `nextStartLine` 说清（截断必带 `truncated=true` 与「返回了 N 行（第 a..b 行）、文件共 M 行、继续用 `startLine=b+1`」），交付页的字符上限只是它之上的一道显式钳制，不是分页机制；单行本身长于整份预算时，该行在行内被切开且答案明说"这一行的剩余部分没有行地址"。`offset`/`limit` 这类字节口径已被拒收（错误里指路 `startLine`/`lineCount`），不存在两套窗口词汇。


---

## 8. 每请求 usage 与 SQLite 权威账

### 8.1 一行是什么

`usage_request` 一行 = **一次请求尝试**（`attempt` 从 1 递增，重试各占一行），字段：

| 字段 | 语义 |
|---|---|
| `identity` | 复用 G1-1 身份（profile/instance/epoch/backend/session/branch/turn/request），逐行可定位 |
| `epochId` | 该请求所属 cache epoch，可与 `cache_epoch` 对账 |
| `attempt` | 同一 requestId 的重试序号；`(session,branch,turn,requestId,attempt)` 唯一 |
| `requestKind` | `planner / answer / compaction / finalization`——回答 4.5 的"10 轮规划 + 1 次回答"这类构成 |
| `usageSource` | `provider_reported / provider_stream_final / provider_missing` |
| `accountingBasis` | 常量 `full_input`：cache 命中只减计费，不减输入计量 |
| `inputTokens` / `cachedInputTokens` / `cacheWriteTokens` | 输入总量与其中被 provider 报告为命中的部分（子集）。`cachedInputTokens` 可空：`null` 表示 provider 未报告缓存明细（不得写成 0 冒充"没命中"） |
| `outputTokens` / `reasoningTokens` | 输出总量与其中的推理部分（子集，若 provider 给） |
| `providerRaw` | provider 自己的 usage 对象原文的引用（`blobRef`，字节已 fsync 落盘）或 `null`。本构建不解析的厂商字段（服务档位、各家缓存的写法、下一个端点的推理计数）只有在这里才不会随请求一起消失——账本承载的是**受校验的引用**，不是一个能绕过 schema 的内联对象；`null` 表示 provider 没给对象，不是给了空对象 |
| `totalTokens` | 必须 = `inputTokens + outputTokens`（provider 通行口径，4.5 的 203,688 就是 200,733 + 2,955） |
| `missing` | `usageSource = provider_missing` 时的显式缺失块；可挂一个估算引用，但数字必须是 0 |

**两本账，不要混（修正）。** "一行 = 一次尝试"是行账；"这个请求到底记账了没"是逻辑请求账。两者在同一 `requestId` 上有多次尝试时会分叉：

| 账 | 计数 | 定义 |
|---|---|---|
| 尝试账（attempt ledger） | `rollup.attemptCount` = `derivedFrom` 行数 | 每一次实际发出的尝试各占一行，包括失败/缺失的那些 |
| 逻辑请求账（logical request ledger） | `rollup.requestCount` = 不同 `identity`（去掉 `attempt`）的个数 | 重试成功后，这个请求只算一次 |

完整性判定只看**每个逻辑请求的最后一次尝试**：

- 最后一次 attempt 是 `provider_missing` → 该请求列入 `missingRequestIds`，`usageComplete=false`；
- 早期 attempt 缺失、但同一请求后续 attempt 拿到 provider 数字 → 那些早期 attempt 只进 `supersededAttemptIds`（"缺过但不欠"），**不算未完成**，`usageComplete` 不受影响。
- `missingRequestIds` 里放的是**逻辑 requestId**（`request:...`），不是 `usageId`。旧版放 usageId，导致"重试成功之后累计仍标不完整并把旧 attempt 列进缺失清单"——这正是审查指出的缺陷。

### 8.2 规则

| 规则 | 内容 | 层 | fixture |
|---|---|---|---|
| **L1** | 用量账必须逐请求一行；聚合值不得伪装成 `usage_request` 行 | 结构（`identity.requestId` 必填，聚合行写不出来） | `usage-ledger-203688.json` 结构负例 |
| **L2** | `totalTokens` = `inputTokens + outputTokens` | 规则级 | L2 负例 |
| **L3** | `cachedInputTokens ≤ inputTokens`；`reasoningTokens ≤ outputTokens` | 规则级 | 两条 L3 负例 |
| **L4** | 同一 `(session,branch,turn,request,attempt)` 只能一行；重试必须递增 attempt | 规则级（跨记录） | `duplicate-request-row`、`retry-reuses-attempt` |
| **L5** | rollup 的 `input/cached/output/total` 必须等于其 `derivedFrom` 各行之和 | 规则级（跨记录） | `rollup-does-not-match-rows`；`authoritative:true` 另有结构负例 |
| **L6** | usage 缺失必须显式：`provider_missing` 行的四个数字必须为 0 并带 `missing.reason`（不得拿估算值冒充观测值） | 结构（缺失块必填）+ 规则级（零值） | `usage-missing-and-retry.json` 两条 L6 负例 |
| **L7** | 累计必须可拆：`derivedFrom` 不得为空；`attemptCount` = 派生的行数；`requestCount` = 不同逻辑请求数（`identity` 去掉 `attempt`） | 规则级 | `unsplittable-total`、`attempt-count-wrong` |
| **L8** | 缓存命中不改变输入计量：`inputTokens` 必须等于 provider 报告的完整输入 | 结构（`accountingBasis` 常量）+ 规则级（与观测比对） | `increment-only-input` |
| **L9** | 尝试账与逻辑请求账分开：`missingRequestIds` 只列"最后一次 attempt 仍缺失"的逻辑 `requestId`；被后续成功 attempt 取代的缺失 attempt 只进 `supersededAttemptIds`；`usageComplete ⇔ missingRequestIds 为空` | 规则级（跨记录） | `N-ATTEMPT-LEVEL-MISSING`、`N-COMPLETE-WITH-UNRESOLVED`、`N-UNRESOLVED-NOT-LISTED` |

### 8.3 203,688 类累计必须可拆

4.5 的实机故障（AGENT-LIVE §1.2/§6.2）：一次 25 秒的回合里 **11 次请求**（10 规划 + 1 回答）累计 **203,688 tokens = 输入 200,733 + 输出 2,955**，而 `usage` 侧车只存总量、journal 只有字符数，UI 悬停明细没有"请求数"，用户无法判断这是一次 20 万上下文的请求还是 11 次累计。

`usage-ledger-203688.json` 用 11 行把它拆开：

```text
10 行 planner 输入合计 176,033 + 1 行 answer 输入 24,700 = 200,733
10 行 planner 输出合计    911 + 1 行 answer 输出  2,044 = 2,955
totalTokens = 200,733 + 2,955 = 203,688         （与 4.5 记录逐位相等）
cachedInputTokens = 35,770  是输入的**子集**，不再二次相加
```

三条聚合查询（fixture `aggregationQueries`）就是"可拆"的判据：

```sql
SELECT turnId, COUNT(*), SUM(inputTokens), SUM(cachedInputTokens), SUM(outputTokens), SUM(totalTokens)
  FROM usage_request GROUP BY turnId;
SELECT requestId, requestKind, attempt, inputTokens, cachedInputTokens, outputTokens, totalTokens
  FROM usage_request WHERE turnId='turn:t1' ORDER BY recordedAt;
SELECT SUM(totalTokens)
       - (SELECT totalTokens FROM usage_rollup WHERE scope='turn' AND scopeId='turn:t1') AS drift
  FROM usage_request WHERE turnId='turn:t1';
```

**诚实边界**：4.5 从未记录逐请求 token（这正是缺陷本体）。因此 fixture 的 11 行是**契约演示数据**——行值经算术构造，精确对齐被记录的总量；它不声称复现 4.5 未记录过的逐请求值。真实实现必须记录 provider 报告的每请求值，而不是像本 fixture 一样事后分摊。

### 8.4 与 G1-2 持久化的接口

`usage_request` / `cache_epoch` 行与事件走同一 SQLite 基线（WAL + `synchronous=FULL` + 单写者，见 `durability.md` §3）。额外要求：**一个 turn 的 `turn_terminal` 不得在该 turn 每个请求都"既无 usage 行、也无显式 missing 标记"的情况下宣称完成**——否则累计账会静默缺项，而 L6 只保证了"缺了要说"，这条保证"不许不提"。

---

## 9. B-03：表与记录范围

BACKLOG B-03 的问题是"每请求 usage 与 cache epoch 的 SQLite 表范围"。本契约的回答（schema `$defs.b03Scope`，fixture `b03-table-scope.json`）：

### 9.1 权威表（只此两张）

| 表 | 记录 kind | 唯一键 | 权威 | 可重建 | 写者 |
|---|---|---|---|---|---|
| `usage_request` | `usage_request` | `(profileId, sessionId, branchId, turnId, requestId, attempt)` | 是 | 否 | Harness 服务（唯一写者） |
| `cache_epoch` | `cache_epoch` | `(profileId, epochId)` | 是 | 否 | Harness 服务 |

**为什么 `cache_epoch` 的主键要带 `profileId`（修正，2026-11-22 再修一次）**：一个数据根一个 SQLite，库内多 profile，因此每张表的主键都以 `profileId` 起头。

旧版还进一步写过"`epochId` 派生**不含** `profileId`，两个 profile 可能派生出同一个 id，所以主键才要带 profile"。这条只对了一半：主键确实必须带 `profileId`，但**派生**也必须含它。两个 profile 的相同文字不是同一个缓存域——它们的授权、记忆、工作区可以完全不同，把两次请求记进一个 epoch 等于用一个 profile 的命中率描述另一个。因此 `epochIdentity` 现在含 `profileId`（E1/E6），主键仍是 `(profileId, epochId)`（主键回答"哪条记录"，派生回答"是不是同一缓存域"，两者都要）。

### 9.2 派生表（可丢、可重算）

| 表 | 记录 kind | 唯一键 | 权威 | 可重建 |
|---|---|---|---|---|
| `usage_rollup` | `usage_rollup` | `(profileId, rollupId)` | **否**（常量 false） | **是**（常量 true） |

删掉 `usage_rollup` 不丢任何事实：它是缓存。反过来，把 rollup 当事实来源就等于把"总量"重新变成不可拆的账——正是 4.5 的形态。

### 9.3 明确不在账内（必须显式登记，不得沉默）

| itemId | owner | 理由 |
|---|---|---|
| `projection_body` | 上下文投影 / 事件与 blob | 投影正文在事件与 blob；再建表即第二事实 |
| `provider_cache_hit_claim` | provider 适配层诊断 | 命中是观测，不是经济学事实；进账就会变成可伪造数字 |
| `token_estimate` | 上下文估算器 | 估算不是 usage（T3），只能在 `missing.estimatesRef` 里被引用 |
| `turn_budget_counter` | G1-7 预算 | 预算判据属终态/预算契约，与账单分开 |

`b03Excluded.itemId` 是枚举，**漏登记一项就写不出合法 manifest**（B03-4）。

### 9.4 聚合映射与规则

| 规则 | 内容 | 层 |
|---|---|---|
| **B03-1** | 同一张表不得同时是权威与可重建；`usage_rollup.authoritative` 必须为 false | 结构（记录常量）+ 规则级（manifest 一致性） |
| **B03-2** | 权威表必须有完整唯一键，且每张表主键以 `profileId` 起头：`usage_request` 含 `attempt`，`cache_epoch` = `(profileId, epochId)`，rollup = `(profileId, rollupId)` | 规则级 |
| **B03-3** | 派生 rollup 表必须 `rebuildable=true` | 规则级 |
| **B03-4** | 范围外四项必须逐项登记 | 结构（枚举）+ 规则级（集合完整） |
| **B03-5** | rollup 每个数值/状态字段都必须出现在某条聚合映射里（`R1` 数值与 `attemptCount`、`R2` 完整性与 `supersededAttemptIds`/`missingRequestIds`/`usageComplete`） | 规则级 |

B-03 的关闭条件"契约、schema、分项账单和合法 epoch 变更用例通过"对应四件交付：本文件（契约）、`context.schema.json`（schema）、`usage-ledger-203688.json`（分项账单）、`epoch-boundaries.json`（合法 epoch 变更）。**本批不改 BACKLOG 状态**，是否关闭由 Kimi 核验后决定。

---

## 10. Fixture 索引与规则覆盖

`fixtures/context/` 全部 8 份（每份都有 `caseId/purpose/contractRef/ruleNamespace/rules`，并区分 `records`/`cases`（合法，含"故意破坏被抓"的正例）与 `invalidRecords`/`invalidCases`（违反声明规则）：

| 文件 | 覆盖规则 | 内容 |
|---|---|---|
| `fixtures/context/prefix-stability.json` | P1–P5 | 三条同 epoch 投影：prefix 逐字节相等、tail 完全不同；7 条摘要向量；6 条负例（3 结构 + 3 规则）+ 1 条非法 pair |
| `fixtures/context/epoch-boundaries.json` | E1–E6 | 6 个 epoch + 6 条投影；换模型/换工具/压缩/分叉四条**不判红**的跨 epoch 正例；9 条负例（5 结构 + 4 规则，含 `N-EPOCH-PROFILE-MISMATCH`）+ 4 条非法 pair |
| `fixtures/context/structured-prefix-guard.json` | S1–S6、E4、E5 | 6 条合法断言（含两条"破坏被抓红"）+ 8 条漏判/作弊负例 + 3 条 startsWith 反例；1 条结构负例 |
| `fixtures/context/compaction-cuts.json` | K1–K4 | 8 个 scenario（2 合法切点、6 违规）；事件形状按 G1-2 校验；2 条 blob 摘要向量；3 条结构负例 |
| `fixtures/context/token-estimation.json` | T1、T1b、T2、T3、T4 | 两个 provider 的基线与增量、可重算估算；工具结果按 `pairRole=result` 的消息计入（`estimate:t03`）；5 条规则负例 + 4 条结构负例（含 `estimate:n-toolresult-source`） |
| `fixtures/context/usage-ledger-203688.json` | L1–L8 | 11 行账单精确合计 203,688（cached 35,770 为子集）+ 3 条聚合查询；3 条规则负例、3 条结构负例、4 条跨记录负例 |
| `fixtures/context/usage-missing-and-retry.json` | L4、L6、L7、L9 | 显式缺失 + attempt 递增 + 尝试账/逻辑请求账分离（重试成功后旧 attempt 只进 `supersededAttemptIds`）；5 条规则负例（3×L9、1×L6、1×L7）+ 1 条跨记录负例 + 1 条结构负例 |
| `fixtures/context/b03-table-scope.json` | B03-1…B03-5 | 3 张表（主键均以 `profileId` 起头）、4 项范围外、2 条聚合映射（覆盖 `attemptCount`/`supersededAttemptIds`）；5 条规则负例 + 3 条结构负例 |

合计：51 条正向 artifact（另有 10 条合法 pair、8 个 scenario 内嵌事件）、45 条 `invalidRecords`（22 结构 + 23 规则）、18 条 `invalidCases`、14 条摘要向量、3 条 startsWith 反例。

验收映射（`5.0-ACCEPTANCE.md`）：
- **T4（协议与安全）**"前缀守卫的故意破坏样本与合法 epoch 变更样本"：`structured-prefix-guard.json`（红）+ `epoch-boundaries.json`（不红）。
- **T6（长会话与增量）**"cache epoch 内前缀稳定断言、跨 epoch 记录损失"：`prefix-stability.json` + `epoch-boundaries.json`；`compaction-cuts.json` 提供"压缩后缓存损失"的切点与指针判据。
- **T8（真实 provider）**"真实 cached input 与每请求 usage 分项落账"：`usage-ledger-203688.json` + `usage-missing-and-retry.json`（真实实现须填 provider 报告值，见 §8.3 诚实边界）。

---

## 11. 与 G1-1 / G1-2 的接口

| 接口 | 约定 | 机器检查 |
|---|---|---|
| 身份 | `requestIdentity` 是 G1-1 `identity` 的**超集**：同样 11 个字段名、同样线形状；G1-1 的 6 个必填在这里仍必填，另加 `turnId`/`requestId` 必填 | 解析 `$ref` 后逐字段相等；6 个必填 ⊆ 必填集 |
| 压缩事件 | 只用 G1-2 `context_compaction` 的 7 个 payload 字段，不新增；`splitsToolPair` 在两边都是 `false` | scenario 事件按 `events.schema.json` 校验，payload key 集合严格相等 |
| 规范字节 | 复用 `g1-cjson-v1`（`sort_keys` + 紧凑分隔符 + UTF-8），不另立版本 | `derivation.canonicalizationVersion` 常量 |
| epoch 字段宽度 | `epoch:<16 hex>`（22 字符）必须落在 G1-2 `payload.cacheEpoch` 的 1..128 内 | 长度与正则断言 |
| 持久化 | 两张权威表走 `durability.md` 的 SQLite 基线；本契约不重定义水位 | 文字约束（G1-2 已由 schema 约束） |

---

## 12. 不声称的东西

- **没有产品实现。** 本批只有契约、schema、fixture 与检查脚本；`pet-context`/`pet-store` 尚未实现这些记录，fixture 不代表"实现已通过"。
- **没有真实 provider 证据。** `hitReportedByProvider`、`cachedInputTokens` 的真实取值分布未被采集；T8 需要真实 provider 复核。
- **203,688 的逐请求值不存在。** 4.5 只记录了总量；fixture 的行值是契约演示数据（§8.3 已写明），不是对历史的重建。
- **基线数字不是标定结论。** 2,100 / 2,140 只是让两条基线可区分的示例值；真实基线要按 provider 实测后在 G1-10 之后登记。
- **没有长会话规模证据。** T6 的万级/十万级事件、巨型工具输出未在本批跑过；本批只钉判定口径。
- **`usage_rollup` 的物化方式未定。** 契约只要求"可重建、非权威"，用表、视图还是内存缓存属实现选择。
- **规则在实现前可能仍需收紧。** 若验收发现某条规则在真实 provider 下产生系统性误判（例如 provider 不报 cached input），必须走契约版本变更并记录理由，不得就地放宽。

## 13. 版本与回滚

- 契约版本：`g1-context-v1`（投影 `schemaVersion`）、`g1-epoch-v1`（epoch 记录）、`g1-est-v1`（估算器）、`g1-b03-v1`（账范围）。四者独立演化，不共用一个版本号。
- 冻结前（G1-10 之前）的收紧属于"首次验收前的定稿"，不递增版本；**验收后再改必须递增版本号并保留旧 fixture**。
- 回滚单位：本文件 + `context.schema.json` + `fixtures/context/` 整体；旧 fixture 不删除，作为旧口径证据保留。

## 修订记录

| 日期 | 内容 |
|---|---|
| 2026-11-10 | 初版：P/E/S/K/T/L/B03 七组规则；八份 fixture 含"故意破坏（红）"与"合法失效（不红）"两组；明确 B-03 表/记录范围 |
| 2026-11-10 | 按 Astra 只读审查修正：① `increments.source` 删除 `tool_result`（工具结果是 `pairRole=result` 的消息，按 `message` 计，负例 `estimate:n-toolresult-source`）；② rollup 拆成**尝试账**（`attemptCount`）与**逻辑请求账**（`requestCount`），新增 `supersededAttemptIds`，`missingRequestIds` 改列逻辑 `requestId` 并以"最后一次 attempt"判定完整性（新规则 `L9`，`L6` 收窄到行级）；③ 每张表主键以 `profileId` 起头：`cache_epoch` 新增必填 `profileId` 与键 `(profileId, epochId)`、`usage_rollup` 键 `(profileId, rollupId)`，并补规则 `E6` 与前提说明；④ 聚合映射补 `attemptCount`/`supersededAttemptIds`（B03-5） |
| 2026-12-02 | 补压缩五层里的第 2/3 层与摘要的时间维度：新增 §6.3（噪声丢弃与消息级微压缩的阈值、账、开关、不变量）与 §6.4（`timeRange`、条目级 `origin`、`recall` 回查入口及其用法）。不新增 `context_compaction` 字段（仍只用 G1-2 的 7 个），摘要产物只加可选字段，旧 blob 仍可解析 |
| 2026-11-25 | §7.4 补 `exec.run` 的回查落地（P1-7）：答案被截断时把完整正文落到工作区 `.pet-scratch/tool-output/<sha256 前 16 位>.log`，`details.readBack` 给出路径、`nextStartChar`/`nextStartLine` 与可照抄的 `fs.read` 续读调用——`preview.nextStartChar` 由此有了消费者，按字节偏移回查一律走该路径。该区有界（24 小时保留期、单文件 4 MiB、总量 32 MiB、64 个文件），只清理自己命名的文件，超限时点名被丢掉的落地产物；`.pet-scratch` 下的产物不计入工作区变更集。不新增 `context_compaction` 字段，也不改既有 schema |
