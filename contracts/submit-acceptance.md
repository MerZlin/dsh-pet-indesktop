# G1-1 身份与提交接受语义（契约草案）

状态：`ready-for-review`。本文件与 `identity.schema.json` 是 G1-1 契约；不描述产品实现状态，不代表任何运行实现已通过。

## 1. 身份作用域

| 字段 | 含义与作用域 | 必填时机 / 可复用性 |
|---|---|---|
| `profileId` | 数据根身份；唯一 Harness 服务与权威写入域 | 每个接受请求必填；生命周期内稳定，不复用给另一数据根 |
| `instanceId` | Harness 进程实例身份 | 请求来源必填；每个进程生命周期唯一，退出后不复用 |
| `instanceEpoch` | profile 服务代次 | 请求来源必填；同 profile 单调递增，重启必须更换 |
| `backendId` | 执行来源命名空间，如 `local-harness:...`、`dsh:...` | 请求必填；不同后端 ID 不互相解释或共用命名空间 |
| `sessionId` | backend 下的会话身份 | 提交必填；在其 backend/profile 域唯一且不复用 |
| `branchId` | session 内分支身份 | 提交必填；在 session 内唯一且不复用；sequence 以 session+branch 为域 |
| `turnId` | 一次轮次 | 由接受处理创建/绑定后可选返回；在 session+branch 内唯一且不复用 |
| `requestId` | 一次模型或审批请求 | 存在相应请求时必填；在 instance 生命周期内唯一且不复用 |
| `operationId` | 一次工具/副作用操作的全程身份 | 存在相应操作时必填；在 backend+instance 域唯一且不复用 |
| `submissionId` | 客户端一次提交的幂等身份 | 每个 submit 必填；命名空间由客户端提供，重试必须保持原值；新输入必须分配新值 |

不变量：身份的完整语义由字段和父级作用域共同确定；不得仅按短 ID 跨 profile、backend、session 或 branch 比较。所有字符串 ID 均采用 `namespace:opaque-id` 形式。ID 在所属作用域内不可复用；删除/归档实体不释放其 ID。宠物身份由 petcore 所有，`petId` 仅为 0..128 的可选路由引用，不是 Harness 注册表键；`origin` 是可选来源信息。

提交的必需父链为 `profileId + backendId + sessionId + branchId + submissionId`。`instanceId + instanceEpoch` 标识提交到哪个服务代次；`turnId/requestId/operationId` 仅在相应实体存在時要求。`petId/origin` 可选，不改变去重作用域。

## 2. Canonical payload 与摘要

去重比较的 payload 是 `submission.payload` 的规范化 JSON 值，不包含身份、回执或传输元数据。

规范化规则（版本 `g1-cjson-v1`）：

1. 输入必须是合法 JSON。对象键按 Unicode 码点升序排列；数组保持原顺序。
2. 字符串按 JSON 规则转义；不做 Unicode NFC/NFD 折叠，不裁剪空白，不改写大小写。
3. 数值只接受 JSON 有限数值；规范化为最短十进制表示，`-0` 归为 `0`，整数与等值小数归一（`1.0` 与 `1` 相同）。超出实现可精确表达范围的数值必须拒绝，不得静默舍入。
4. 无效 UTF-8、重复对象键、NaN/Infinity、非 JSON 类型均拒绝。缺字段与 `null` 不等价。
5. 规范化字节为 UTF-8、无 BOM、无空格分隔符。摘要为 `sha256:` + 小写十六进制 SHA-256(canonical bytes)。算法/规则版本必须随记录保存；版本升级不得悄悄重解释既有记录。

`payloadDigest` 由权威接受者按上述规则计算；客户端提交的摘要若存在，只作一致性校验，不作为信任依据。接受记录必须持久保存规范化摘要及其算法版本。

**payload 是声明，不是授权。** 其中每一条被 Harness 消费的字段都必须能指到一条契约：`text` / `context`（这一轮说了什么）、`attachments`（模型自己收到的文件）、`verification`（怎么算做成）、`intentKind`（普通 / 插话 / 命令）、`sourceKind`（这一轮是**谁的路子**提交的：`ui` / `island` / `cli` / `headless` / `dsh` / `scheduler` / `integration`——同一个 Harness 进程可以服务多个入口，所以它不能是进程级配置，见 `events.md` 的 `payloadUserIntent`）、`budgetTopUp`（这一轮允许的追加预算）、`planMode`（这个会话是否处于计划模式——语义见 `permission.md` P11b：它是层 A 的窄化声明，`true` 时写/删/执行一律被拒，`false`/缺省等于没有声明）。**同一个字段名出现在工具参数或模型输出里不构成声明**（P9）；`planMode` 只接受布尔值，其他形态按 `invalid_params` 拒收，不猜方向；`sourceKind` 只接受上面七个数之一，其他字符串按 `invalid_params` 拒收——**不静默回落成 `cli`**，那正是"四类入口全记成一条"的来源。缺省（键不存在）是合法声明，含义是"提交方不声明来路"，此时按服务启动时的默认记录并如实标为默认。

## 3. 去重键、接受回执与冲突

去重键严格为 `(profileId, backendId, sessionId, branchId, submissionId)`。`instanceId/instanceEpoch` 仅作服务来源/审计身份，不改变同一逻辑提交的去重键；跨服务重启后 attach 到同 profile 的提交仍匹配原记录。不同 profile、backend、session 或 branch 的相同 `submissionId` 是不同键。

首次接收：规范化并计算摘要；在权威存储中原子保存去重键、摘要、规范化版本和接受回执（receipt ID、接受序号、时间、status=`accepted`，以及可用时的结果引用）；成功持久化后才返回接受回执。存储失败时不得返回 accepted。

| 已有键 | 新 payload 摘要 | 结果 | 必须保持 |
|---|---|---|---|
| 无 | 任意合法 payload | 新建并持久化接受记录，返回新回执 | 按策略只推进一次 |
| 有 | 与原摘要相同 | 返回原接受回执 | 不新增记录、不重复排队/推进 |
| 有 | 与原摘要不同 | 明确 `submission_conflict` | 原回执/摘要不变；不得覆盖或推进第二份内容 |
| 不同键（包括不同 ID） | 任意合法 payload | 独立接受意图 | 不得因 payload 相同而跨键去重 |

幂等重发返回的是原始接受回执，而不是新生成的回执。对冲突的响应应包含可机器识别的错误码和冲突键定位信息，不回显敏感 payload。不同 ID 的真实输入必须保留为独立意图，后续排队/steering 规则不属于本契约。

## 4. Golden fixture 清单

`fixtures/identity/` 中每个 JSON 文件顶层包含 `caseId`、`purpose`、`input`、`expected`。这些文件是契约样例；`expected` 表达未来实现应有的行为，绝不表示产品实现已运行或通过。

- 同键同 payload 重发：回原回执且不重复推进。
- 同键异 payload 冲突：原记录不变。
- 不同 ID、相同内容：两个独立接受意图。
- 同号 submission ID 在不同 session、branch、backend（及 profile）隔离。
- 空、缺失、格式错误、越界或未知字段拒绝；条件身份缺省边界。
- canonical bytes 与 SHA-256 固定向量、键顺序/数组顺序/数值等值/Unicode 与空白边界。

schema 定义 wire 字段与基本形状；本契约定义跨字段必填条件、规范化/摘要、去重及持久化语义。校验器必须同时遵守二者。

### Original UI text (optional)

An ordinary `sourceKind: "ui"`, `intentKind: "user_message"` submission can
include `context.structured.originalUserText: {"version": 1, "text": ...}`.
The UI supplies this value only from the send gesture's original text snapshot,
without attachments, generated instructions or trimming. Its trimmed text must
match `context.structured.userText`; only the untrimmed UTF-8 bytes are stored in
the referenced blob. Blank text, steering and goal continuations cannot declare
original UI text. The journal retains the existing `contentRef` and adds
`userTextRef`/`userTextVersion` and engine-owned scope when available. Absence is
valid and does not authorize a reader to infer original words from `contentRef`.
