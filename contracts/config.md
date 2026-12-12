# 配置服务契约（`config.*` / `runtime.describe`）

> 状态：**已实装并冻结**（2026-11-16，Lane W14-CONFIG-WIRE）。机器事实来源是
> `crates/pet-types/src/contracts/config.rs`；本文件写的是它**不表达**的那些规则级义务。
> `contracts/config.schema.json` 由 `cargo run -p xtask -- generate` 生成，`xtask check`
> 对任何手改报红。

## 1. 这份契约管什么

`pet-harness run --verify-timeout-ms <n>` 是机器验证命令的唯一 CLI 超时入口，单位为毫秒；
有效范围直接取自 `pet-loop` 的 `MIN_VERIFIER_TIMEOUT_MS..=MAX_VERIFIER_TIMEOUT_MS`（250..=3,600,000）。
指定后 CLI 将该值传入 `PET_VERIFIER_TIMEOUT_MS`，由 `pet-loop::ProcessVerifier` 读取并用于真实验证子进程；
未指定时不写环境变量，由 `pet-loop` 自己的默认值决定。`HarnessConfig` 不重复保存这一事实。

配置是**用户说过的设置**，回合是**真的发生了什么**。两者是不同事实域：

| 事实域 | 权威 | 读者 |
|---|---|---|
| 设置 | `config_documents(namespace, revision, document)` + 幂等 mutation 记录（`pet-store`） | 面板、headless、本契约 |
| 回合 | `pet-store` 的 durable 事件与 operation | 投影、journal、终态 |

设置**不能**被写成一次用户回合，回合**不能**改写设置。唯一写入口是
`pet_harness::config_service::ConfigService`（`config.patch`）；GUI、headless、未来的 ACP
都是它的客户端。

## 2. 五个方法

```text
config.schema()                          -> schemaReply
config.get(namespace)                    -> getPresent | getAbsent
config.validate(namespace, document)     -> validateReply
config.patch(namespace, expectedRevision, patch, mutationId)
                                         -> patchCommitted | patchConflict
runtime.describe(sessionId?)             -> runtimeDescribe
```

### 2.1 丢回执与 CAS 是两个不同的问题

- **回执丢了**（传输失败、客户端超时）：用**同一个** `mutationId` 再发一次。服务端按 id
  查 `config_mutation` 账本，原样回答那一次的结果并标 `replayed: true`。**换一个新 id
  再发就是盲发第二次**，服务端会照它再写一遍——契约禁止客户端这么做，产品侧
  `AiSettingsClient.save_with_receipt_retry` 是这条纪律的实装。
- **CAS 输了**（`expectedRevision` 落后）：服务端回 `patchConflict`，带当前文档、当前
  revision 与逐字段差异；**不写盘**。这不是错误，是答案。面板保留用户草稿、把差异摆在
  旁边，由用户决定"以我的为准"（rebase 到新 revision，换新 mutationId，是一次新请求）
  还是放弃。

`differences` 允许为空：两个写者写了同一个值时，输的那一方草稿已经成立，但 revision 仍然
前进了——它必须重新读一遍再存，否则界面上的基线是过期的。

**`expectedRevision: null` 不是"不做 CAS"。** 它在 `pet-store::ConfigPatchRequest` 上的含义是
"**创建**这个 namespace"：namespace 已经存在时它会答 `config.patch.conflict`。所以任何"再来
一次"的写入都必须先 `config.get` 读当前 revision——这一条是 W14 真进程验收里实测踩到的
（`evidence/45/w14-config-wire/run_config_wire.py` 的 `patch_now` 就是它的写法），不是文档推演。

### 2.2 生效时机（`activation`）

| 情形 | 回执 | 含义 |
|---|---|---|
| 这次保存**拿走**了什么（降档、禁工具、砍预算） | `applied` + `revokeImmediate: true` | 立刻生效，**包括正在跑的那个回合**。旧审批不能覆盖新撤权 |
| 只动 restart-only 路径 | `restart_required` | 下次启动才生效（`restartOnlyPaths` 列出它们） |
| 有回合在跑，且这次是**放宽** | `next_turn` | 下一回合生效：在途回合只保留它开跑时的声明 |
| 其余 | `applied` | 立刻生效 |

"在途回合只保留开跑时的声明"不是文案，是 `pet-loop` 的钳位：派发前读当前 generation，
若比本回合快照更宽则取快照那一档（`crates/pet-loop/src/lib.rs`）。所以收窄**即刻**、放宽
**下一回合**这一对方向由两个不同的执行点保证，不是同一个开关的两次判断。

### 2.3 `runtime.describe` 的四个必含对照

- `digest`：规范序列化摘要，同一个对象也是循环写进每次模型请求审计的那一个。
- `offeredTools` / `withheldTools[{name, reason}]`：请求 `tools` 数组就是前者回查注册表的
  结果，没有第二份名单；`reason` 是 layer-A 规则号，不是替模型编的好听话。
- `approvalMode` vs `permissionMode`：**保存的偏好** vs **这一回合真的在用的**。两个都在，
  面板才能如实说"你的改动下次生效"。
- `interpreterGrant`：当前执行档，或 `unstated`（没人声明过档位——那不是"只读"）。

### 2.4 `execTierByWorkspace` 的键

键 = 本进程**规范化之后**的工作区根，拼写来自 `runtime.describe.workspaceRoot`。客户端写
这个映射时必须用那一个字符串：键不匹配不会报错，而是静默退回文档级的 `execTier`——"按
工作区记住"就变成了"没有记住"。服务端按精确串、再按大小写折叠、再按分隔符归一各查一次
（`stated_tier`），三种写法都能命中，但**拼写仍以 `workspaceRoot` 为准**。

工作区改名/移动 ⇒ 新键，旧条目留着不用（`HARNESS-V2-CAPABILITY-PLAN` §7 U4 已登记）。

### 2.5 持久化权限规则

权限规则继续保存在用户 profile 的 `harness.execution` 文档中，不另设配置文件或存储面：`permissionRules` 是跨项目的用户级数组，`permissionRulesByWorkspace` 是按稳定 `workspaceId` 索引的项目级数组（不得用路径作键）。每条规则包含非空 `source`、`effect`（`deny` / `ask` / `allow`）、精确工具名 `matcher` 和非空 `reason`。规则按 deny > ask > allow 合并，跨层也遵循相同次序，因此项目级 allow 不能放宽用户级 deny；原 `disabledTools`、启动 deny 和 hard guard 仍优先。

`runtime.describe.workspaceId` 显示规则选择使用的启动 ID。未绑定时返回空字符串，只应用用户级规则。

启动时校验已存规则；无文档或无规则字段按空规则处理。校验以主进程启动时的注册表为准；子回合和精简 runner 用同一校验目录，不用自己的可提供工具子集重新解释规则。启动配置移除了规则引用的可选工具时，启动失败并指出无效规则，不把那条规则当作不存在。

新回合读取已提交的最新 revision。已开始回合的授权不得扩大：仅同时存在于回合开始和现行策略的 allow 可用，任一侧的显式 ask 仍需询问，已撤下的工具不会在回合中重新提供。更严的规则在后续派发与执行点生效。若已派发的调用仅靠工具 allow 放行，执行点仍须确认该有效 allow 存在，即使删除它没有新增 deny 或 ask。已启动的副作用不会被撤回。当前工作区的生效规则收窄随保存返回 `applied` / `revokeImmediate: true`（如同时修改启动事实，仍返回 `restart_required`）；纯放宽在有回合运行时返回 `next_turn`。子回合沿用父进程的工作区 ID 和实时规则，但仍受自身工作区及工具子集约束。缺字段、未知字段、未知工具或格式错误拒绝保存或启动；运行期读到非法内容时拒绝派发，不静默跳过。

## 3. 不服务配置的后端

方法名在 ipc/1 目录里，所以**每个**后端都认这五个方法名；不拥有配置的后端（远程租约读者、
测试 stub）一律回 `-32601` 并在 `data.implementedIn` 里写明谁能服务（`pet-harness`）。
这样客户端不必从 `method_not_found` 去猜"这版协议还没有设置"，也拿不到一份编造出来的
文档。实装：`pet-rpc/src/server.rs` 的 `config_port()` 与
`pet-harness/src/lib.rs::HarnessConfigPort`。

## 4. 夹具

`contracts/fixtures/config/` 的五份都是**从真 `pet-harness serve` 抓下来的回执**（抓取脚本
`evidence/45/w14-config-wire/capture_config_wire.py`），只把机器相关的绝对路径换成
`<workspace>` 占位。所以它们钉的是"这个二进制真的这样答"，不是"文档以为它会这样答"。

## 5. 连接文档里的鱼群角色目录（2026-11-22 · F1 Task 1）

设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md` §4.1、
§4.2、§13。实装只有一处：`crates/pet-harness/src/config_service.rs::validate_fish_school`
与同文件的两个模型级校验（`validate_model_pricing` / `validate_model_evaluation`）；守卫
`crates/pet-harness/tests/fish_school_config.rs`。本文写的是它**不表达**的那些规则。

### 5.1 形状

`harness.connections` 的顶层多一个可选键 `fishSchool`：

```json
{"fishSchool": {"enabled": false,
                "roles": [{"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
                           "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
                           "enabled": true, "instructions": ""}]}}
```

`kind` 只能是 `coordinator` / `executor` / `planner` / `reviewer` / `custom`（职责模板，
不是授权）。模型的 `pricing` 与 `evaluation` 都是**可选**子对象，挂在
`connections[].models[]` 上（价格挂在模型而不是角色：两个角色用同一个模型时价格只写一次）。

### 5.2 七条硬规则

1. **主模型只有一个真值。** `assistantModelRef` 仍是唯一真值；`kind=coordinator` 的角色
   可以复述它（面板保存时两处一起写），但**不一致就拒绝**（`coordinator_mismatch`）。
   `assistantModelRef` 为空时主脑角色也只能留空——新开一份 repo 不因为目录而多出一个主模型。
   第二个 `kind=coordinator` 的角色同样拒绝（`duplicate`）。
2. **未知不是 0。** 价格里没写的档位**不出现**（上层读成 unknown）；一块 `pricing` 必须
   至少写一个价，否则它看起来"有价格"却什么都没说。写了价就必须有币种、来源与生效日期，
   否则那个数日后无法核对。
3. **没有证据就没有记录。** `evaluation[]` 的每一条都要有任务（`suite`）、版本、范围、
   `attempts ≥ 1`、`successes ≤ attempts`、测量时间与至少一条非空 `evidenceRefs`；
   `tokens`/`latencyMs`/`cacheHits` 没测就不写（写 0 是"测到 0"，不是"不知道"）。
4. **键集是封闭的。** `fishSchool`、每一条角色、`pricing`、`evaluation[i]` 里的未知键一律
   `unknown_field`：打错一个键不许变成"面板说存了、运行时没看见"的字段。
5. **`roleId` 是机器形状。** ≤40 字符的小写字母/数字与 `- _ . :`，首字符是字母或数字；
   重复即拒。它是主脑 `task.spawn` 选人用的键，不是显示名（显示名在 `name`）。
6. **引用复用既有校验。** 角色的 `modelRef` 走与 `assistantModelRef` 同一个
   `check_ref`：连接或模型不在本次提交的目录里就拒（`unknown_connection` /
   `unknown_model`），引用不完整就 `missing`。角色可以在引用里复述 `protocol`，但它必须
   既在本版适配器表里（`unsupported`），又与那条连接自己声明的协议一致
   （`protocol_mismatch`）——一份文档不能同时说两条线。
7. **先校验后写入，旧文档逐字兼容。** 全部校验在 `store.config_patch` 之前完成：被拒的
   保存不推进 revision、不改文档。没有 `fishSchool` 的旧文档照旧合法，读回来逐字相同
   （不补默认值）；`fishSchool` 为 `null` 或 `{}` 等价于"没配"（关着、没有角色）。

### 5.3 本段不做什么

`fishSchool` **不进** `config.schema` 的字段目录：那一段是面板画控件用的
（`schemaReply.namespaces[].fields`），鱼群页由 F1 Task 3 的独立模块负责。这里只保证
文档能存、能读回、非法输入进不来；角色的 provider 解析、批量 spawn、进度与评测配对属于
F2/F3，Task 1 一个字都没接。

## 6. 连接的认证方式（`connections[].authMode`，2026-11-27）

本机模型（本机上的 OpenAI 兼容引擎）不认凭据：它靠"只在这台机器上监听"来鉴权。给它发一个
`Authorization` 头是两件事里更糟的一件——端点不检查它（噪音），或者**别的**正在监听的东西收下
了它（凭据外泄）。所以"这条连接怎么证明自己"变成连接文档里的一个字段，而不是一个按主机名
猜出来的行为。

### 6.1 形状与两个取值

```json
{"connections": [{"connectionId": "conn:local", "protocol": "openai_chat",
                  "baseUrl": "http://127.0.0.1:11434/v1", "authMode": "none",
                  "models": [{"id": "qwen2.5:7b", "facts": {...}}]}]}
```

- `bearer`（**默认**）：`api_key_env` 点名的那把 key 以 `Authorization: Bearer …` 发出。
  **没有这个字段的旧文档一字不变地就是这一种**——校验器不补默认值，读回来逐字相同
  （与 `fishSchool` 同一条规则）。
- `none`：不读任何环境变量，`GET /models`、流式请求、携带工具结果的那一次请求**都不写**
  任何凭据头。请求体、SSE 解析、工具往返全都不变，缺的只是一个头。

只有两个拼写（大小写与首尾空白无所谓，其它一律拒）。**不四舍五入**：`nnoe` 读成 `bearer`
是把用户刚说"别发"的凭据照发；读成 `none` 是把要用的凭据停掉。

### 6.2 三条硬规则

1. **不按 localhost 猜。** `127.0.0.1` 上同样住着会查 key 的反向代理，隧道另一头的远端引擎
   也可能不要 key。主机名不是关于认证的一句话：方式是文档说的一句话，或者是默认。
2. **不加厂商专用 provider。** `none` 不是 `ollama` 协议：线格式仍是 Chat Completions，
   适配器仍是同一个，多出来的只有一个布尔型事实。加一个 provider 就是给"这条连接说什么线"
   造第二个答案，而缺的并不是协议。
3. **只有 `openai_chat` 认它。** `anthropic_messages` / `gemini_generate_content` /
   `openai_responses` 各有自己的凭据头（`x-api-key`、`x-goog-api-key`、bearer），本版没有
   给它们这个开关。这条事实**只有一份实现**：`pet_providers::NONE_AUTH_PROTOCOLS` 与
   `AuthMode::honoured_by(protocol)`，由三处调用——保存期校验（`unsupported`）、构造期
   （`FactoryError::UnsupportedAuthMode`）、argv 期（`--auth-mode none` 配别的协议或
   `--script`）。三处同向、同一句判据，所以一个错接的 UI 也存不进、跑不起来；将来加第五个
   协议时不会出现"校验放过、启动才拒"的错位（2026-11-28 收口，原先 argv 那处是反向黑名单）。

### 6.3 一个字段，四个接缝

| 接缝 | 拼写 | 实装 |
|---|---|---|
| 连接文档 | `connections[].authMode` | `config_service.rs::validate_connections` 校验；`provider_factory::target_from_document` 读取 |
| 子进程快照 | `authMode`（`ExecSnapshot`） | `tasks/service.rs::exec_snapshot` 经 `provider_factory::frozen_auth_mode` 冻结；`target_from_snapshot` 读回，读不懂就拒绝续跑 |
| 命令行 | `--auth-mode bearer\|none` | `main.rs::auth_mode`（严格解析，**缺值也拒**）→ `ModelTarget::auth_mode` → `provider_for` |
| 描述应答 | `authMode` / `authModeAgreesWithConfiguration` | `config_service.rs::describe_with_turn` 读 `RuntimeFacts.auth_mode`（启动事实）与文档里那条连接（保存值），两者不一致时如实说 false |

四处用的是**同一个词表**（`pet_providers::AuthMode::ALL` 与 `AuthMode::parse`）和**同一条读取
规则**（`AuthMode::from_field` / `auth_mode_of_connection`）：**没有这个字段**才是
`bearer`（旧行/旧文档逐字同义），写下的值必须是一个拼写——**空串是"写下了"，不是"没写"**，
所以文档侧与快照侧一并对空串拒绝（`enum` / `BadAuthMode`），不抹成默认值。

三件容易搞错的细节，都定在这一版：

- **`bearer` 不落盘。** 快照冻结的是解析过的那一句：`bearer`（含"没有这一格"）**不写**
  这个键，`none` 写 `"none"`，读不懂的拼写原样冻结好让续跑拒它。所以带密钥的孩子的行与
  这一格存在之前逐字相同。
- **`--auth-mode` 后面没有值是拒绝，不是默认。** `clap_lite` 无法把"`--auth-mode` 在 argv
  末尾（或紧跟另一个 `--flag`）"与"根本没写这个旗标"分开，两处都记成裸旗标；启动路径因此
  自己判一次，非零退出并说明它需要一个值。
- **保存 `authMode` 不等于"已生效"。** 父进程的认证方式是**启动事实**：
  `provider_and_target` 只在启动时解析一次并据此构造 provider，之后再也不重建。所以
  `connections[].authMode` 的变化按 `restart_required` 回答（`config_service.rs::
  auth_mode_restarts`，按连接 id 与**生效模式**比较：没有这一格与显式 `bearer` 是同一句话；
  启动点名了连接时只比那一条），`restartOnlyPaths` 也把它列出来，面板据此显示"重启后生效"。
  `runtime.describe` 的 `authModeAgreesWithConfiguration` 是这条语义的可见处：它回答"我现在
  真的在用保存的那个方式吗"，而 `modelAgreesWithConfiguration` 只回答模型。

### 6.4 本段不做什么

- **字段目录（面板控件用的那一份）没动。** `authMode` 不进 `schemaReply.namespaces[].fields`，
  `config.schema.json` 里的 `configDocument` 依旧是"命名空间自己决定键"的开放对象：加一个
  顶层控件字段要连同 `schema-manifest.json` 的 `schemaSha256` 一起重算，属于另一批。
  **动的是 `runtimeDescribe` 这一块**：`authMode` 与 `authModeAgreesWithConfiguration` 是它
  上面两个**可选**键，`contracts/config.schema.json` / `contracts/ipc.schema.json` /
  `schema-manifest.json` 已按 `xtask generate` 重新生成，
  `crates/pet-types/baseline/contracts-semantic-baseline.json` 为 `config` 与 `ipc` 各登记
  了一条修订记录（旧/新摘要 + 理由）。两个键都可选，所以忽略它们的旧客户端读到的应答与之前
  逐字节相同。
- 面板那一行、以及面板把 `--auth-mode` 传给子进程的两件事**都已经在产品侧实现**，不在本仓：
  `pet/assistant/ai_settings.py` 的 `ai-settings-auth-mode` 下拉（只有两个拼写，且只有显式
  「不认证」才写进文档，其余情况整格不写），`pet/assistant/harness_session.py` 的
  `AUTH_MODE_FLAG` / `auth_mode_of`（同一条归一与拒绝规则，`none` 的连接不取也不注入密钥，
  argv 只多带 `--auth-mode none`）。这两处**不复制**"只有 `openai_chat` 认 `none`"的协议
  名单：能不能兑现由本仓的校验器与构造器裁决，面板只把服务端的拒绝原样摆出来。
