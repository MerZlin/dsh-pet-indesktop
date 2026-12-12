# G1-6 外部后端边界：DSH 三条链路契约（ExternalAgentBackend）

状态：`ready-for-review`（待 Kimi 审核；未标 done）。范围仅 G1-6；未修改 petcore 产品源码、其他契约批次、`STATUS`、`BACKLOG`；未执行 commit/push/远端写。

本文件定义三条**互不混称**的链路拓扑、外部身份命名空间、只读投影与游标规则、桌面能力端口与授权归属、取消方向，以及与 `identity.schema.json`（G1-1）、`events.schema.json` / `durability.md`（G1-2）的关系。它不定义 turn 终态矩阵（G1-7）、上下文与预算（G1-7/G1-8）、审批裁决算法（G1-4）；这些只按名引用，本文件不重述、不改写。

本文中 `[事实]` 表示在目标树 `worktrees/petcore-5.0/` 静态复核到的事实（附 `file:line`）；`[目标]` 表示 5.0 要求而目标树当前不具备；`[缺口]` 表示目标树已有实现与契约冲突或缺失。**本批未做真实 DSH 联调**，`[事实]` 只覆盖源码与仓库内文档，不覆盖运行中的 DSH 44.x 行为。

---

## 0. 不变量

1. **外部后端可整体摘除。** DSH 只是 `ExternalAgentBackend` 的一个可选适配器：默认按需启动、不常驻、不是本地助手的前提。摘除适配器后本地会话/权限/执行三条能力必须照常可用（`backendDescriptor.hardDependency` 恒为 `false`）。
2. **外部历史不并入本地权威库。** 外部 DSH 的会话正文、权限记录、执行历史由 DSH 拥有；本地只允许保存**带来源与游标的只读投影**与派遣证据引用。投影记录恒为 `authoritative=false`、`writeBackAllowed=false`、`mergeIntoLocalAuthoritative=false`。
3. **事件身份含 backend/instance/session/turn。** 任何命名外部实体的记录必须同时携带 `backendId`、`instanceId`、`sessionId`、`turnId`（外部未报告 turn 时为显式 `null`，不得省略）。本地与外部 ID 不共命名空间，同号 ID 不串话。
4. **DSH 不获得 Harness 审批权。** DSH 自己的审批域归 DSH；Harness 权限服务的裁决不因 DSH 出现或"答应过"而放宽。模型输出、工具结果、agent 消息里的任何字段都不是用户同意。
5. **取消有方向，目标必须具名，ack 不等于静止。** 每条链只允许契约列出的取消方向；反向取消是契约违规而不是"暂不支持的功能"。取消命令必须点名一类目标（`turn`/`lane`/`operation`/`grant`），缺目标或同时点两类在结构上写不出来（§6.2）。收到 ack 只说明协议层面收到，不能推断外部执行已停止；未获外部终态证据的必须记 `outcome_unknown`。
6. **契约不等于实现。** 下文五行表是**目标拓扑**。目标树当前实现与目标的差异单列于 §1.5，fixtures 是期望样例，不是运行结果或通过声明。

---

## 1. 施工第一步：目标树真实调用链复核

### 1.1 复核方法

只读检查 `worktrees/petcore-5.0/`：`petcore/net/dsh.py` 全文、调用它的 `petcore/ui/**`、被调用的桥插件 `integrations/dsh-pet-bridge/*.js`、以及本地会话落盘 `petcore/chat/session_store.py`。用 `grep -rn` 定位符号，不做运行态验证。

### 1.2 通道方向：petcore 是客户端，桥是服务端 `[事实]`

| 观察 | 证据 |
|---|---|
| `DshClient` 是**客户端**：只读本机 token 文件、只发本机 HTTP、token 只进请求头 | `petcore/net/dsh.py:1-6`（模块 docstring）、`:66`（`class DshClient`）、`:163-164`（`x-pet-token` 头） |
| 服务端是 DSH 插件 `dsh-pet-bridge` v2，监听回环端口并写 `%APPDATA%/dsh-pet-bridge/pet-channel.json` | `petcore/net/dsh.py:43-46`（`_state_file`）；`integrations/dsh-pet-bridge/index.js:1091`（v2 同进程起通道） |
| 端点归属 DSH 侧：`/pet/ping`、`/pet/events`、`/pet/prompt`、`/pet/answer`、`/pet/cancel`、`/pet/history`、`/pet/approvals`、`/pet/sessions`、`/pet/new` | 桥：`channel.js:809/861/896/912/921/932/990/1007/1014`；客户端方法：`dsh.py:198/216/229/241/244/249/253/258/277` |
| 客户端只接受回环 origin，非 `127.0.0.1/localhost/::1` 直接判不可用，端口与文件声明不一致也判不可用 | `dsh.py:126-134` |

**结论**：`DshClient` 消费 DSH 端点，不是"把 `/pet/*` 翻译成 Kernel API 调用"、也不是"SSE 直接订 Kernel 事件"。任何把本链路写成 petcore 提供服务的描述都是方向写反（REVIEW-ASTRA-1 P0-03 / REVIEW-ASTRA-2 F04 的纠正要求）。

### 1.3 本地一侧的真实消费方 `[事实]`

| 层 | 证据 | 作用 |
|---|---|---|
| 进程级单例 | `petcore/ui/app.py:455`（`self.dsh = DshClient()`） | 一个客户端实例 |
| Qt 适配层 | `petcore/ui/chat/dsh_controller.py:27`（`DshController`，后台线程读 SSE、信号回 GUI） | 线程/信号边界 |
| 进程内共享订阅 | `dsh_controller.py:178`（`DshHub`，单条 SSE 多视图共享）、`:294`（`acquire_persistent`） | 审批不漏收 |
| 会话编排 | `petcore/ui/chat/controller.py:823`（构造 `DshHub`）、`:446`（`_submit_dsh`）、`:454`（`_stop_dsh`） | 发送/停止 |
| 视图 | `petcore/ui/chat/dsh_view.py:411`（`_stop`）、`:272`（停止按钮绑定）、`:338`（`local_history`） | 渲染/本地历史兜底 |

### 1.4 目标树里已存在的投影形态（好的部分）与风险 `[事实]`

- `controller.py:495`（`_persist_dsh_frame`）把 DSH 帧写进本地 `session_store`，并在 `:509` 生成来源键
  `external = "dsh:{bootId}:{conversation}:{seq}:{kind}"`，作为 `external_id` 去重（`petcore/chat/session_store.py:76`）。
  这正是"来源 + 实例 + 会话 + 游标"四元组，可直接作为投影游标键。
- 但本地存储按 `channel` 分桶，`CHANNELS = ("ai", "dsh", "qq")`（`session_store.py:20`），DSH 消息与本地 AI 消息**同库同 schema**，靠 `channel` 字符串区分，`list_sessions(channel="dsh")` 直接当"本地历史"读（`controller.py:418-425`、`dsh_view.py:338-344`）。
- **风险（契约要求）**：只要 `channel="dsh"` 的行进入与权威会话相同的表/schema，就存在"投影被当权威"的第二条读路径。5.0 规定投影必须落在与权威会话**分离的投影区**，读路径显式标注 `authoritative=false`、`stale=...`，并且永不参与本地 turn 派生、永不参与恢复对账。
- `dsh_controller.py:115-118`（boot 变化重置 `_cursor=0`）、`:255-265`（`hello.reset` 时清历史与待审批）已经是"实例变更即游标失效"的正确形状；契约把它升格为强制（§4.3）。

### 1.5 复核结论表（与静态报告/文档对照）

| # | 断言 | 目标树事实 | 结论 |
|---|---|---|---|
| R1 | DSH 通道方向 | 客户端 → 桥端点（§1.2） | 静态报告正确；任何"petcore 提供服务/Kernel 事件"描述作废 |
| R2 | 会话所有权 | 桥维护单条 `lane`（`channel.js:664`、`:807`），`/pet/new` 只是向 DSH 申请新会话（`dsh.py:249`） | 外部会话归 DSH；本地无权威写权 |
| R3 | `turn` 身份 | 帧只有 `seq` 与 `kind`；无 turn 标识 | 投影 `turnId` 必须允许显式 `null`，禁止本地编造 turn 号 |
| R4 | 取消作用域 | `dsh.py:241` `cancel()` 发 `payload={}`；桥取消当前 `lane` 的轮次并清待审批（`channel.js:921-928`），无目标参数 | `[缺口]` 现有取消不可按会话/轮次定位；契约要求带 scope（§6） |
| R5 | 历史可回读范围 | `/pet/history` 的 `sessionId` 与当前 lane 不符时返回 `archived: true` 且空列表（`channel.js:932-936`） | 非当前会话不可回读 → 投影必须允许 `stale_source_gone`，禁止伪造 |
| R6 | 审批归属 | 本地"同意/拒绝"是 `/pet/answer {id, allow}`（`dsh.py:229`），过期返回 `410 expired`（`channel.js:912-919`）；id 属 DSH 审批域 | 审批归 DSH 正确；本地 UI 按钮不是 Harness 授权面 |
| R7 | `pet_control` 落点 | 桥注册 `pet_control` 工具（`channel.js:1076` 起，`:1084` 名称），命令写入 `%APPDATA%/dsh-pet-bridge/dsh-petcmd-<pid>.jsonl`（`:277`、`:281`） | 该链在 DSH 侧只到"文件落盘" |
| R8 | `pet_control` 本地消费方 | `grep -rn "pet_control" --include=*.py petcore` 只命中两处菜单 id（`petcore/ui/menu_layout.py:46`、`petcore/ui/menu_model.py:14` 的 `pet_controls`，与通道无关）；`grep -rn "petcmd" --include=*.py petcore` 零命中；仅 `docs/INTEROP-ARCHITECTURE.md:51` 称 `ai.agent` 消费（那是 4.5 mod，不在本树） | `[缺口]` 桌面动作链在目标树**没有本地监听者、没有本地授权闸**；契约 §2.3/§5 定义必须存在的端口 |
| R9 | token 语义 | token 落在 `%APPDATA%/dsh-pet-bridge/pet-channel.json`，本用户任意进程可读 | token 是**用户级准入**，不是应用级授权（同 REVIEW-ASTRA-2 F14 对 SID ACL 的判断）；不能作为桌面动作授权依据 |

R8 是本批最重要的复核结果：架构文档说的"DSH `pet_control` → petcore 受限桌面能力端口"在目标树里**当前不存在**，只有一条按用户可写的 JSONL 文件通道。文件通道的写者无法认证、无法绑定请求身份，等价于"任何本用户进程都能让宠物说话/播动画"。所以 §2.3 与 §5 把端口与授权写成**必需先行件**，而不是既有能力的描述。

---

## 2. 三条链路拓扑

三条链一律分开定义。"DSH 客户端"不是一条链的名字：链 1 的客户端是本地 UI/CLI，链 2 的客户端是 petcore 的 DSH 适配器，链 3 的调用者是 DSH 内的 agent 工具。UI 可以把三类会话画在同一个面板里，但**统一 UI 数据形状不等于统一数据库**。

### 链 1 — 本地任务：UI/CLI → Harness

本地自有任务：Harness 拥有会话日志、权限与执行；petcore 是客户端兼桌面能力提供者。

| 行 | 内容 |
|---|---|
| 监听者 | Harness 本地服务（每 profile 唯一实例，端点命名含 profile/instance，见 G1-1/G1-5）；接收 submit/cancel/steer/subscribe，不接受外部后端代为提交 |
| 调用者 | petcore UI（灵动岛/助手面板/宠物气泡）、CLI、headless 一次性 run（显式独立 profile） |
| 会话命名空间 | `harness-local`：sessionId / branchId / turnId / sequence 全部由 Harness 铸造，外部 ID 不得直接充当本地 sessionId |
| 权限归属 | `harness`：权限硬守卫与审批裁决在 Harness；petcore 只承载审批 UI（通知 + respond），UI 的"同意"只对目标请求有效，不构成全局放宽 |
| 取消方向 | `client-to-harness`：按 `(origin, turnId)` 定位，一只宠停止自己的任务不得误停另一只；ack/cancel ack、逻辑终态、执行静止分开表述（G1-4/G1-7 定义，本文件不重述） |

不允许的方向：Harness 反向被外部后端取消本地 turn；DSH 侧任何消息取消本地 turn；外部适配器以"本地客户端"身份提交（必须走链 2）。

### 链 2 — 外部任务/派遣：pet-dsh 适配器 → 外部 DSH

外部任务由 DSH 自己拥有会话、权限与执行；肥鱼侧只维护派遣操作身份、证据引用与**带来源/游标的只读状态投影**。

| 行 | 内容 |
|---|---|
| 监听者 | 外部 DSH 的 `dsh-pet-bridge` 插件（回环 HTTP + SSE：`/pet/ping|prompt|answer|cancel|events|history|sessions|new|approvals`）；桥是服务端，端口与 token 由桥自己声明 |
| 调用者 | petcore 适配器 `pet-dsh`：`DshClient`（`petcore/net/dsh.py:66`）经 `DshController`/`DshHub` 调用；派遣工具 `DshDispatch` 走同一适配器 |
| 会话命名空间 | `dsh-external`：外部 sessionId/bootId 由 DSH 铸造，本地包装为 `dsh-session:*` / `dsh-boot:*`；投影另带 `seq` 游标。外部 ID 与本地 `harness-local` ID 永不互相解释 |
| 权限归属 | `dsh`：审批卡、工具许可、执行策略都在 DSH 域内；本地 UI 只把用户答复转达给 DSH 的审批 id。Harness 审批权不因这条链存在而转移，DSH 也不因这条链取得 Harness 审批权 |
| 取消方向 | `adapter-to-dsh`：本地只能对**具名 DSH 目标**发取消（当前桥为 lane 级，契约要求带 session 定位，§6.2）；DSH 无任何端点取消本地 turn；取消 ack 不推断 DSH 内部静止 |

不允许的方向：把 DSH 会话写进本地权威会话库；用本地 sessionId 直接当 DSH `sessionId` 调用；把 `/pet/answer` 的成功回执当成本地权限决定的依据；把 DSH 审批结果回填成 Harness 的 `permission_decision` 事件。

### 链 3 — 桌面动作：DSH `pet_control` → petcore 受限桌面能力端口

DSH 请求桌面动作必须经本地授权与 Qt 线程派发；这条链**不传递任何审批权**。

| 行 | 内容 |
|---|---|
| 监听者 | petcore 受限桌面能力端口。端口的请求/响应形状、能力 id 闭集与 Qt 主线程断言归 **G1-4**（`desktop-capability.md`、`tool.schema.json#/$defs/desktopCapabilityExchange`），本文件不另立第二套字段。`[缺口]` 目标树当前只有桥写入的 `dsh-petcmd-<pid>.jsonl` 文件，无本地监听者（§1.5 R8）；文件通道不得被当作端口 |
| 调用者 | DSH 内的 `pet_control` 工具调用与 `/pet say|play|notify` 斜杠命令（`channel.js:1076` 起）；两者都只是**请求方**，不是授权方 |
| 会话命名空间 | `capability-scoped`：来源身份 = `exchangeId` + `externalRef`(backend/instance/session/turn) + `toolCallId`；动作本身不铸造会话，也不进入任何会话日志 |
| 权限归属 | `petcore-local`：能力 id 闭集与逐 id 授权、授权绑定与失配分类归 G1-4（D11/D12/D16、P20/P26）。本文件只固定来源侧：外部来源决定"谁在要"，不放大权限面，也不取得 Harness 审批权 |
| 取消方向 | `local-revoke-capability`：本地撤销授权只影响**将来**请求，已执行动作不回滚、不追认；DSH 侧取消工具调用只能阻止尚未派发的排队请求，不能撤回已在 Qt 线程执行完的动作 |

不允许的方向：DSH 侧字段（含模型自述"用户已同意"、工具结果里的 `approved=true`）作为授权；`pet_control` 直接调用 Harness 工具/执行器或写 Harness 审批表；把文件通道的追加写当授权凭据；用取消把"已执行"改写成"已取消"。

与 G1-4 的关系：端口本身（能力 id 闭集、`authorization` 字段、`dispatch` 线程断言、`response.status`）由 `desktop-capability.md` 与 `tool.schema.json#/$defs/desktopCapabilityExchange` 定义，G1-4 D28 已明确 DSH `pet_control` 走同一端口、权限面不放大。本文件只在其外侧加一层**来源信封** `desktopCapabilityProvenance`（`exchangeId` + `sourceKind` + 外部来源四元组 + `toolCallId` + 被引用的 exchange），并规定 `sourceKind=legacy_command_file` 的观察永远不能授权：JSONL 行里没有调用者身份，只有时间戳与命令字。两份契约不得各自演化出第二套能力字段或失配码。

### 2.4 禁止方向总表

| 禁止方向 | 判据 | 违规码 |
|---|---|---|
| DSH → Harness 取消本地 turn | 链 2 无此端点 | `cancel_direction_forbidden` |
| DSH `pet_control` → Harness 审批/工具执行 | 链 3 只到桌面能力端口 | `approval_ownership_violation` |
| 外部投影 → 外部产品回写 | 投影 `writeBackAllowed=false` | `projection_writeback_attempt` |
| 外部历史 → 本地权威会话库 | `mergeIntoLocalAuthoritative=false` | `external_history_merge_rejected` |
| 本地 sessionId → 外部 `/pet/*` 调用 | 命名空间不同 | `external_id_collision` |
| 命令/模型字段 → 本地授权 | 授权只由本地用户/策略产生 | `desktop_action_model_claim_ignored` |

---

## 3. 事件身份与 ID 隔离

### 3.1 身份元组

- 引用外部实体的一切记录（投影、派遣、桌面请求、取消）携带 `externalRef`：`backendId`（`dsh:<adapter>`）、`instanceId`（DSH boot id）、`sessionId`（`dsh-session:<raw>`）、`turnId`（`dsh-turn:<raw>` 或显式 `null`）。`turnId` 必填可为 null：外部没有报告轮次身份时，缺字段与 null 语义不同，投影必须写 null 并置 `reason=external_turn_id_absent`。
- `externalRef` **只承载身份，不承载位置**：游标只有一处，就是那条记录自己的 `cursor`（投影行 `projectionRecord.cursor`、附着请求 `projectionAttach.requestedCursor`）。`externalRef.cursor` 这种第二份位置在结构上已被删除（`additionalProperties:false`），因为两份游标迟早会不一致，而"哪个才算"不能靠实现猜。
- 一条记录的身份与位置必须自洽：`projectionRecord.cursor.instanceId` 必须等于同一行 `externalRef.instanceId`（规则 R1）。失配即 `projection_cursor_instance_mismatch` 拒绝——"在实例 A 的会话里看到实例 B 的序号"没有合法解释，去重键和失效判定都无从计算。
- 属于本地 Harness 的事件按 `events.schema.json` 的 `eventIdentity`（`profileId/instanceId/instanceEpoch/backendId/sessionId/branchId`）。**派遣操作是本地操作**：`operationId` 与 branch 归 Harness（`sideEffectScope=system`），外部后端在 payload 的 `externalRef` 里被引用，而不是把外部 backend 当成该事件的 `backendId`。
- 投影记录**不是** Harness 事件：它不进权威事件日志，身份只由 `externalRef + cursor` 组成。

### 3.2 隔离规则

1. 同号字符串在不同命名空间是不同实体：本地 `harness-session:abc` 与 `dsh-session:abc` 互不解释；`backendId` 不同的同号 projection 不得合并、不得互相去重。
2. `cursor.seq` 只在同一 `instanceId` 内单调；跨实例比较无意义，`instanceId` 变化即旧游标全部失效（§4.3）。
3. UI 可以把本地会话与 DSH 会话并列显示，但每条都必须显示来源后端；"统一会话列表"不得产生无 namespace 的 session/turn id。
4. 宠物身份仍归 petcore：`petId` 是 0..128 的路由引用，不因外部后端出现而变成外部实体。

---

## 4. 外部历史：只读投影、游标、不并入本地权威库

### 4.1 允许本地保存什么

只允许三类外部事实：

1. **投影行**：`bodyKind` + 可选脱敏 `body`/`bodyRef` + `contentDigest` + `externalRef` + `cursor` + `observedAt`，恒 `authoritative=false`。
2. **派遣证据引用**：`evidenceRef`（路径 + 摘要 + 字节数）指向落盘的派遣输出；引用本身不含正文。
3. **可观测状态**：`available/unavailable/stale/removed`、握手版本、boot 实例、游标水位。

不允许：把外部正文当本地权威消息写入权威库；以外部正文参与本地恢复对账；以投影重建"外部会话副本"并对用户声称它就是 DSH 的会话历史本体（UI 必须标来源）。

### 4.2 投影写入规则

- 单写者：投影只由 Harness 侧唯一的投影写入者追加；UI/CLI 只读。
- 幂等键：`(backendId, instanceId, sessionId, cursor.seq, bodyKind)`。重复观察同一键 → 不新增行，回原 `recordId`。此处的 `instanceId` 只有一个来源（`externalRef.instanceId` ≡ 行内 `cursor.instanceId`，规则 R1），不存在"两个实例号哪一个算"的问题。
- 游标唯一性：一行一个游标。`externalRef` 不带游标；把游标塞进 `externalRef` 会被结构拒绝（`externalRef.additionalProperties=false`）。`cursor.instanceId` 与 `externalRef.instanceId` 不一致时按规则拒绝（`projection_cursor_instance_mismatch`），不得"取其一继续读"。
- 追加语义：已写入的投影行不可编辑；内容更正必须以新游标新行表达，旧行保留。
- 存储隔离：投影区与权威会话区物理/逻辑分离，读路径显式携带 `authoritative=false`，不得出现在"本地历史"默认查询里（`[缺口]`：目标树 `channel="dsh"` 与本地 AI 会话同库同 schema，见 §1.4）。
- 删除语义：删除本地投影只删本地，绝不对 DSH 发任何写请求（`writeBackAllowed=false`）。

### 4.3 游标与失效（`projectionAttach`）

| 场景 | 判定 | 必做 |
|---|---|---|
| `cursor.instanceId` 与当前实例一致且 `seq` 在可回放窗口内 | `resume` | 从 `seq+1` 续读 |
| `instanceId` 变化（DSH 重启、boot id 变） | `reset_instance_changed` | 旧游标作废，投影保留但标注 new instance 边界，待审批/挂起请求清空（对应目标树 `dsh_controller.py:115-118`、`:255-265`） |
| 请求 `seq` 早于桥可回放窗口（`hello.reset=true`） | `reset_cursor_stale` | 不伪造缺口内容；标记区间不可回读 |
| 源已不可回读（如非当前 lane 的历史返回 `archived:true`，`channel.js:932-936`） | `stale_source_gone` | 投影保留并标 stale，不交叉补写、不从别处"补全" |

游标回退、跨实例复用、用墙钟时间代替 `seq` 一律拒绝。投影读取失败的默认呈现是"未知/已过期"，不是"没有发生过"。

---

## 5. 权限归属

| 权限域 | Owner | 本地侧可做什么 | 明确不可做 |
|---|---|---|---|
| 本地会话提交/工具执行/审批裁决 | Harness（链 1） | 承载审批 UI、转发用户答复到目标请求 | 把一次答复扩大成全局放宽；用 DSH 审批结果替代本地裁决 |
| DSH 会话/工具许可/执行策略 | DSH（链 2） | 展示 DSH 审批卡、把用户答复按审批 id 回传（`/pet/answer`） | 替 DSH 决定；把 DSH 审批当成 Harness 授权；把 `answer` 的 200 回执当外部已执行 |
| 桌面动作授权 | petcore 本地（链 3），端口与逐 id 授权归 G1-4 | 承载能力端口、按来源标记请求、转发用户对具体能力的显式授权 | 接受模型/工具/命令文件自称的同意；让外部后端直接触达执行器；用一次任务级放行扩展成整类能力 |
| 宠物身份/窗口/动画 | petcore | — | 外部后端注册宠物身份或窗口 |

桌面动作授权绑定归 G1-4：`permission.md` P20 要求审批同时绑定规范化目标、目标版本、参数摘要（`argumentsDigest`）、工具实现版本与 `permissionRevision`；P26 的失配闭集（含 `argument_digest_changed`、`revision_changed`、`approval_expired`）是唯一分类源。本文件不再另立第二套绑定字段或失配码。撤销（`local-revoke-capability`）只影响将来请求；无本地登录用户/无可交互桌面时一律 `unavailable`（G1-4 D17），不是静默放行。

---

## 6. 取消语义与方向

### 6.1 方向矩阵

| 发起方 | 目标 | 允许 | 语义 |
|---|---|---|---|
| 本地客户端（UI/CLI） | 本地 Harness turn | 是（链 1） | 按 `(origin, turnId)`；终态与静止由 G1-4/G1-7 定义 |
| 本地适配器 | 具名 DSH 会话/轮次 | 是（链 2） | 只能"请求 DSH 取消其自身轮次"；返回 `external_cancel_claimed` |
| 本地用户 | 桌面能力 grant | 是（链 3） | 只影响将来请求；已执行动作不回滚 |
| 本地用户/客户端 | 未具名的 DSH 通道 | 拒绝（结构层写不出来） | "取消当前通道"这类无目标取消在 `cancelScope` 里无从表达；具名但不被调用方展示的会话按 `cancel_scope_unsupported` 拒绝（§6.2/§6.3） |
| 任何外部后端 | 本地 Harness turn | 拒绝 | `cancel_direction_forbidden` |
| 任何外部后端 | 已派发的桌面动作 | 拒绝 | `cancel_ack_not_stillness`；结果仍是执行过/未知 |

### 6.2 目标必须具名：结构性，不是运行时约定

取消命令的形状由 `cancelScope` 强制：**缺目标字段的取消写不出来**（不是"写出来再拒绝"）。

| `scope.kind` | 必填目标 | 允许共存 | 明确禁止 | 允许的方向 |
|---|---|---|---|---|
| `turn` | `sessionId` + `turnId` | — | `operationId`、`grantId` | `client-to-harness`、`adapter-to-dsh` |
| `lane` | `sessionId` | — | `turnId`、`operationId`、`grantId` | `adapter-to-dsh` |
| `operation` | `operationId` | `sessionId` | `turnId`、`grantId` | `adapter-to-dsh` |
| `grant` | `grantId` | — | `sessionId`、`turnId`、`operationId` | `local-revoke-capability` |

两条推论：

1. 一次取消只能点名**一类**目标。`turn` 与 `operation` 混写、`grant` 与 `turn` 混写都被结构拒绝——否则适配器可以选择性理解，取消范围变成不可判定。
2. 方向决定能点名哪类目标：`local-revoke-capability` 只能是 `grant`，`client-to-harness` 只能是 `turn`。拿链 3 的身份去取消 DSH 轮次，或拿链 1 的方向指向外部通道，都是结构违规（`cancelCommand.allOf`）。

因此 `cancel_scope_unsupported` 只用于**目标具名但调用方管不到**的情形（例如 `lane` 型取消但调用方当前没有展示该会话），不再兼任"目标没写"的兜底。

### 6.3 与目标树现状的差异

`[缺口]` `DshClient.cancel()` 发 `payload={}`（`dsh.py:241`），桥侧直接取消当前 `lane` 的轮次并清待审批（`channel.js:921-928`）。在多视图、多会话场景下这不满足"取消只作用于目标"：

- 桥的 lane 级取消只能对应 `scope.kind=lane` 且**必须显式携带该 lane 的 `sessionId`**，调用方还要能证明自己正在展示该会话（`presentingThatSession=true`）。当前实现两个条件都不满足。
- 目标未具名 → 解析层拒绝；目标具名但会话不被当前订阅持有 → `cancel_scope_unsupported`。两条路径不得退化成"取消当前通道"或"取消别的会话"。
- 适配器改造属 G4-H 施工范围；本契约只固定语义与拒绝条件。fixture `cancel-direction.json` 的 `rejectedScopes` 逐类给出缺目标负例（turn 缺 turnId / turn 缺 sessionId / lane 缺 sessionId / operation 缺 operationId / grant 缺 grantId / 两类混写 / 方向与目标类错配）。

### 6.4 ack 与终态

- `cancelAck` 只表达协议回执（`accepted` / `rejected_stale` / `unsupported_scope` / `transport_lost`）。
- `terminalEffect` 必须区分：`local_turn_terminal`（本地有权威终态）、`external_cancel_claimed`（DSH 声称取消）、`external_state_unknown`（无证据）、`grant_revoked_future_only`。
- 超时/断连不得合成"已取消"。未获 DSH 终态证据的派遣操作终态是 `outcome_unknown`，且**不自动重试**（副作用未知不重放）。
- 同一次取消的重发按 `commandId` 幂等；迟到的外部结果照常入投影，但不得把已记 `outcome_unknown` 的业务结果"改判成功"（入账与判定分离）。

---

## 7. 派遣工具 DshDispatch（链 2 的本地操作）

- 身份：`operationId` 属本地 Harness 操作；`sideEffectScope=system`、`concurrencySafe=false`、有界 `timeoutMs`（默认上限 1h，具体值由配置决定）。
- 非交互：`nonInteractive=true`，一律 deny 语义——需要人工确认的派遣在被派遣侧不得等待本地弹窗，超时不得转成批准。
- 输出必须落证据文件并带 `evidenceRef`（路径 + 摘要 + 字节）；未落盘的输出不是证据（`dispatch_output_not_evidenced`）。
- 所有权与孤儿清扫：判据只允许 `supervised_handle`/`job_object`/`process_creation_time`/`operation_id`；命令行特征仅作诊断，禁止据此杀掉用户自己启动的 DSH。
- 终态：`completed / failed / timed_out / outcome_unknown / cancelled_before_start / unavailable`（`unavailable` 用于适配器缺失）。

---

## 8. 可摘除性与降级

- 适配器缺失/未安装 → 链 2 与链 3 全部返回 `unavailable`；链 1 不受影响（`localChainsAffected=false`、`localSessionMutated=false`）。
- 已存在的投影：`projectionRetained=true` + `projectionMarkedStale=true`；不再刷新，不当作权威，不在 UI 上冒充外部当前状态。
- 摘除动作本身不得删除 DSH 的 profile/token 数据（那是 DSH 的数据，D-01/D-02/D-03 归 G4-H）。
- 无 DSH 时"必须仍能满足产品要求"的证明只能由 G5-4 用真实 DSH 与真实任务集做等价验收得出；本契约不提供、也不宣称该证明。

---

## 9. Golden fixtures

目录 `fixtures/external-backend/`。每份文件顶层为 `caseId` / `purpose` / `input` / `expected`，风格与 G1-1/G1-2 fixtures 一致；`expected` 是**期望行为**，不是运行结果。

| 文件 | 覆盖 |
|---|---|
| `chain-topology.json` | 三条链各 5 行（监听者/调用者/会话命名空间/权限归属/取消方向）齐全，禁止方向已声明 |
| `same-id-isolation.json` | 同号 session/turn/seq 在不同 backend、不同 instance 下互不合并、互不去重 |
| `projection-no-writeback.json` | 投影只读、不反向写外部、不并入权威库、同内容不同 ID 不折叠 |
| `projection-cursor-authority.json` | 一行一个游标：`externalRef` 不带位置、行内 `cursor.instanceId` 必须等于 `externalRef.instanceId`；缺游标/负序号/自称权威/塞第二个游标一律被结构拒绝 |
| `projection-cursor-instance-change.json` | 游标续读、实例变更重置、窗口过期、源不可回读四种 attach 判定 |
| `cancel-direction.json` | 允许/禁止方向、**逐类缺目标负例**（turn/lane/operation/grant + 目标类混写 + 方向错配）、具名但未展示的 lane 被拒、ack≠静止、未知副作用不重试 |
| `unauthorized-desktop-action.json` | 外部来源的桌面请求带 provenance 而非授权：模型/工具自称同意被忽略、gui_takeover 不因任务放行、headless 一律 unavailable、遗留命令文件无调用者身份故被拒 |
| `adapter-removal.json` | 摘除适配器后本地链不受影响、投影保留并标 stale、`unavailable` 语义 |

---

## 10. 机器判据映射

| 判据（EXECUTION-PLAN §G1-6） | 落点 | 检查方式 |
|---|---|---|
| 三链各有五行齐全 | §2 三张五行表 + `chain-topology.json` | 解析 markdown 三节各含 5 个行标签；fixture 三条链每条 5 个键 |
| 外部历史不并入本地权威库 | §0-2、§4.1、schema `mergeIntoLocalAuthoritative: const false` | 断言 schema 常量 + fixture 期望拒绝码 |
| 事件含 backend/instance/session/turn | §3.1、schema `externalRef.required` 四项 | 断言 required 恰含四项且 `turnId` 允许 null |
| 本地只存带来源/游标的只读投影与证据引用 | §4.2、schema `projectionRecord` | 断言三个 `const false/…` 字段与幂等键 |
| 一行只有一个游标（身份与位置分离） | §3.1、§4.2 规则 R1、schema `externalRef`（无 cursor） | 断言 `externalRef` 无 cursor 字段；`projection-cursor-authority.json` 覆盖缺游标/第二个游标/实例错配（`projection_cursor_instance_mismatch`） |
| DSH 不获得 Harness 审批权 | §5、§2.4 | 断言禁止方向表存在 + `approval_ownership_violation` 码在 fixture 被引用 |
| 取消方向 | §6 | 断言方向枚举与 fixture 覆盖允许/禁止 |
| 取消目标必须具名 | §6.2、schema `cancelScope.allOf` | 断言四类 kind 各自必填目标字段、跨类 ID 被禁；`cancel-direction.json` `rejectedScopes` 逐类负例全部被结构拒绝 |
| 取消只在自己链的目标类上 | §6.2、schema `cancelCommand.allOf` | 断言 direction→kind 组合；fixture 里"链 3 撤 turn"与"链 1 指 lane"两条负例被拒 |
| 适配器可整体摘除 | §8 | 断言 `hardDependency: const false` + `localChainsAffected: const false` |
| 真实 DSH 验证归 G5-4 | §11 | 本批未做，报告明确声明 |

---

## 11. 未验证与边界

- **未做真实 DSH 联调**：本批所有 `[事实]` 来自 `worktrees/petcore-5.0/` 的静态源码与仓库文档，没有启动 DSH、没有连桥、没有跑真实审批/取消/派遣。真实机器验证归 G5-4（`EXECUTION-PLAN` §G1-6 判据：G5-4 用真实 DSH 验证）。
- **链 3 端口未实现**：`pet_control` 目前只有桥侧文件落点（`channel.js:277`），5.0 petcore 树无本地消费者；本契约定义的是必须存在的端口与授权语义，不是现状描述。
- **取消作用域未实现**：`dsh.py:241` 无目标参数；改造归 G4-H。
- **投影存储隔离未实现**：目标树以 `channel="dsh"` 与本地会话同库（`session_store.py:20`）；分离改造归 G4-H/G1-2 落地。
- **性能与资源记账**：按整棵进程树比较（petcore + Harness + pytools-host + MCP + DSH），不允许"Rust 案算零、对照案算 DSH 常驻"式对比；具体数字仍待测，本契约不给任何数值承诺。
- 本文件不声称任何产品实现已通过本契约；fixtures 是期望样例。
