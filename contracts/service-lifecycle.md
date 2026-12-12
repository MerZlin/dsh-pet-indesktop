# G1-5 服务生命周期与 owner 仲裁契约（service-lifecycle）

状态：`ready-for-review`。本契约由 `service-lifecycle.md`、`service-lifecycle.schema.json` 与 `fixtures/lifecycle/` 下 8 份 fixture 共同构成。它**不描述产品实现状态**，也不代表任何运行实现已通过；文中所有"必须"是未来实现要被检查的行为。

架构口径唯一来源是 `docs/plans/5.0-ARCHITECTURE.md` §1、§2、§5、§12 与 `docs/plans/5.0-SINGLE-TRUTH.md` §0/§1；本文件只把其中的生命周期条款落成可机器校验的形状，不新增或修改架构决策。冲突时以 ARCHITECTURE 为准。身份与接受语义沿用 G1-1（`identity.schema.json`、`submit-acceptance.md`）；持久化与终态语义沿用 G1-2（`durability.md`、`events.schema.json`）。

## 1. 范围与不变量

适用对象：每数据根（profile）唯一的 Harness 服务实例、它的启动仲裁、实例身份与 epoch、客户端的 attach/detach、服务的 stop/settled/close、两种产品模式（桌面绑定 / 后台任务）、远程 lease、以及被该服务监督的子进程树（含 Windows Job Object 归属）。

本文不覆盖：IPC 帧格式、背压与高水位 attach 的传输细节（G1-3）；权限规则求值（G1-4）；turn 终态与预算（G1-7）；上下文与 cache epoch（G1-8）；DSH 三链拓扑（G1-6）；迁移器的导入协议（G0-4）。

不变量（违反即为契约违例，不是配置项）：

1. **一个数据根一个写者。** 每 profile 至多一个未 closed 的服务实例持有权威写权；不存在"两个内核各自拥有同一会话"的合法形态。
2. **服务 owner 只能是服务自身。** 短命 UI、一次性 CLI、岛窗口、编辑器插件都不是 owner；它们只能 attach，退出只能 detach。结构上没有"客户端拥有 profile"这个字段（§2.3）。
3. **attach 不创建服务。** 只有一个经过锁内仲裁的启动者是创建者；其余参与者只能连既有实例，或明确失败。
4. **重启必换 epoch。** epoch 单调递增、不复用；旧游标、旧租约、旧订阅在 epoch 变化后必须显式重附着。
5. **detach ≠ stop。** 客户端断开不改变服务相位；停止是显式动作，且必须走 stop → settled → close，不允许跳过执行静止。
6. **两种模式必须显式。** 桌面绑定是默认；后台常驻必须由用户显式启用，且两种模式都可见、可关闭、有资源预算。默认偷偷常驻与"承诺过的提醒无声消失"都算违例。
7. **归属以受监督创建句柄为准。** 命令行、PID、进程名只是诊断信息，任何终止决策都不得以它们为依据；不属于本服务的进程永不进入本服务的清理范围。
8. **优雅在前，强杀在后。** 强杀只在优雅窗口耗尽后发生，且必须留下超时证据；优雅已成功不得再补一刀。

## 2. 身份与 owner 归属

### 2.1 身份

| 身份 | 作用域 | 说明 |
|---|---|---|
| `profileId` | 一份数据根 | 锁名、端点名、job 名都必须含 `profileId`，不能只按用户 SID 起名（`endpoint.nameContainsProfileId` 结构上强制为 true） |
| `instanceId` | 一次服务进程生命周期 | 与 `instanceEpoch` 一起构成实例身份 |
| `instanceEpoch` | 同一 profile 内单调递增、不复用 | 重启、更新、崩溃恢复都必须递增；`supersedesEpoch` 记录它取代了哪个 epoch |
| `mode` | `desktop_bound` / `background_task` / `isolated_run` | 三种生命周期依据，见 §6 |
| `clientId` | 一次客户端连接所使用的身份 | 不构成 owner，见 §2.3 |

### 2.2 谁是 owner

- 服务的唯一 owner 是**服务自身**：`serviceInstance.ownerKind` 结构上是常量 `service_self`。
- 服务对权威存储的写权由锁 + 端点占用 + 启动握手三重确认（§3.1），不靠"进程名占住了端口"这种推断。
- 后台任务（预约提醒、定时任务）必须挂在某个活着的服务实例上：`backgroundTasks[].ownerInstanceId/ownerInstanceEpoch` 指向实例，`survivesUiExit` 结构上恒为 true。没有活着的 owner 就不许声称"已排程"（§7.6）。

### 2.3 客户端不是 owner

`clientRecord` 的结构里没有所有权字段：只有 `consumerKind`（desktop_ui / cli / headless / island / dsh_bridge / scheduler）、`lifespan`（long_lived / short_lived / one_shot）、`state`、`role`（launcher / attacher / observer）、`attach`、`arbitration`。写一个"客户端拥有 profile"的字段会直接被 `additionalProperties:false` 拒掉（fixture：`concurrent-attach.json` 的 `inv-owns-profile`）。

`lifespan` 与 `role` 的组合是允许的，但**生命周期依据不是它的**：`role:"launcher"` 只表示"这一次是我在锁内启动的"，不表示"服务随我退出"。服务随谁退出由 `lifetimeBoundTo` 决定（§6）。

## 3. 单服务仲裁：三重确认与"检查-启动-再检查"

### 3.1 三重确认

每当有客户端想拿到某 profile 的服务，必须依次确认：

1. **profile 锁**（`lock:"profile_lock"`）：同一 profile 的同一时刻只有一个参与者处于仲裁临界区。
2. **端点占用**：端点（Named Pipe / Unix socket）名含 `profileId`；端点唯一创建 + hello 握手校验。
3. **握手身份**：`hello` 返回 `instanceId`/`instanceEpoch`/`protocolVersion`/`features`；客户端校验 epoch 后才能订阅。

三条中任何一条无法确认，都不得声称"我是这个 profile 的写者"。**管道名占住不等于仲裁成功**：命名管道本身允许多实例，创建成功不构成互斥（本机未能实测这一条，见 §9.7 的边界说明；契约只要求实现把互斥落在锁与握手上，而不是落在"名字被占"）。

### 3.2 仲裁流程：检查 → 启动 → 再检查

```
acquire(profile_lock)
  observedBeforeLock = probe(profile)        # none / active / unknown
  if observedBeforeLock == active:
      attach(握手校验 epoch) → outcome=attach_existing
  else:
      start service → wait hello
      observedAfterLock = probe(profile)     # 必须再检查一次
      if observedAfterLock != active: 启动失败，回收，不得声明自己是写者
      else: outcome=launch, createdService=true
release(profile_lock)
```

`observedBeforeLock` 与 `observedAfterLock` 必须分别记录，因为两者回答的是不同问题：前者说"我看到的是不是空的"，后者说"我启动之后确实只有一个我"。把两者写成一个字段，正是"两个客户端竞相各起一个服务"最容易漏掉的地方。

可机器检查的约束（规则 L4）：

- 一份状态文档里 `createdService=true` 的客户端至多一个；
- `createdService=true` 要求 `observedBeforeLock ∈ {none, unknown}`、`observedAfterLock = active`、`outcome = launch`；
- 其余参与者的 `outcome` 不得是 `launch`；
- `outcome = attach_existing` 要求 `observedAfterLock = active` 且确实存在实例。

### 3.3 撞名：后到者必须带着证据失败

`outcome:"fail_name_collision"` 必须同时给出 `collision` 块：`detected=true`、`existingInstanceId`、`existingInstanceEpoch`、`action:"fail_with_existing_identity"`。也就是说，后到者的错误信息里要能让用户看到"已经有一个 `instance:h-0001` epoch 1 在跑"，而不是一句笼统的失败或静默接管。

- 不允许 takeover：`action` 结构上只能是 `fail_with_existing_identity`；
- 不允许沉默：`outcome=fail_name_collision` 却没有 `collision` 块是结构违规；
- 撞名失败不等同于 attach 失败：前者是"我本想成为写者但被挡回"，后者是"我连上了既有写者"。

### 3.4 第二 profile 与隔离执行

- **第二 profile 是合法的并发写者**：`profile:p-alt` 有自己的 instance、自己的锁名、自己的端点名。单写者是"每 profile"一条，不是全机一条。fixture `instance-collision.json` 的 `doc:second-profile-01` 就是与主 profile 并存且互不干扰的形态。
- **`isolated_run` 不能借用活跃 profile 的数据根**：`mode:"isolated_run"` 要求 `dataRoot.isolated=true`、`lifetimeBoundTo:"invocation"`。在活跃 profile 上启动默认为拒绝（`outcome:"refuse_active_profile"`），除非用户显式 `--attach`。

## 4. 实例 epoch 与失效面

epoch 变化使四类东西失效，且失效方式必须显式，不能静默沿用：

| 失效对象 | 失效后的正确行为 | 错误行为（反例） |
|---|---|---|
| 客户端游标 | 返回 `epoch_changed`，客户端全量重同步后重新 attach | 继续用旧游标读，读者看到空洞 |
| 远程 lease | 旧 lease 置 `released`，`releaseReason:"epoch_change"` | 旧 lease 仍 `active`，两个活体租约并存 |
| 订阅 | 旧订阅断开，客户端重新订阅 | 旧连接继续收事件 |
| 审批挂起 | 随 turn 取消释放 | 旧审批在两个实例里各挂一份 |

规则 L2 检查 epoch 单调性与 `supersedesEpoch` 的自洽（不倒退、不复用、被取代者确实更早启动）；规则 L3 检查客户端游标与租约的 epoch 是否与其指向的实例一致，并禁止"实例已 closed 而租约还 active"。

## 5. 相位：attach/detach 与 stop/settled/close 是两套东西

### 5.1 服务相位状态机

```
none → starting → active → draining → settled → closed
              ↘ settled（启动失败 start_failed）→ closed
active ───────→ settled（force_killed）→ closed
draining ─────→ settled（settle_complete 或 force_killed）→ closed
```

进入 `closed` 的**唯一**通道是 `settled → closed`。启动失败与强杀都不直连 `closed`，它们各自先写出一条到 `settled` 的推进，再由 `settled` 进入 `closed`——三条收口路径共用同一个 `closed` 形状，因此"closed 却没有静止证据"在结构上写不出来（§5.1.1）。

- `active`：接新任务（`acceptingSubmissions=true`，结构强制）。
- `draining`：**拒绝新任务**（`acceptingSubmissions=false`，结构强制），在途任务继续到安全点。
- `settled`：执行真实静止。必须带 `quiescence` 块：`executionQuiescent=true`、`acceptNewWork=false`（两个结构常量），`unknownSideEffects` 如实计数并逐条列在 `unreconciledOperationIds` 里——**静止不等于对账完成**，有未知副作用就照实记，不许为了好看清零。计数与清单必须一致：`unknownSideEffects ≥ 1` 至少列一条，`= 0` 则清单必须为空（结构强制）。进入 `settled` 的那条相位事件必须自带静止证据（`executionQuiescent=true` + `unknownSideEffects`，结构强制）。
- `closed`：只有 `settled` 之后才能进入，且必须带 `settledAt`、`closedAt` 与那份 `quiescence`（静止证据随实例带到底，未知副作用不得被静默清零）。

"settled 但仍在跑"和"closed 但没有静止证据"都不允许被表达出来：前者会被 `executionQuiescent`/`acceptNewWork` 两个常量拒绝，后者会被 `settledAt`/`quiescence` 的必填拒绝。

#### 5.1.1 启动失败与强杀：为什么也必须过 `settled`

`closed` 的含义只有一句：**执行已被确认静止，且那份静止证据被记下来了**。它不表示"走过完整优雅收口"，所以三条路径都以它收口，区别只在 `cause` 与 `quiescence` 里的数字：

| 路径 | 相位事件 | `settledAt` 的含义 | `quiescence` 的诚实写法 |
|---|---|---|---|
| 正常收口 | `active→draining(stop_requested/product_exit/logoff/update_restart/user_stop)` → `draining→settled(settle_complete)` → `settled→closed(graceful_exit)` | 在途任务到安全点、执行真的停了 | 在途期间的副作用已对账或如实列为 unknown |
| 强制终止 | `active\|draining→settled(force_killed)` → `settled→closed(force_killed)` | 进程树被观察到已死的那一刻 | 进程没了 ⇒ 执行静止；但被强杀前没来得及对账的副作用**照实计数**，不许因为"反正进程死了"就写 0 |
| 启动失败 | `starting→settled(start_failed)` → `settled→closed(graceful_exit)` | 失败后的清理结束、确认没有任何东西还在跑 | 启动期间做过的副作用（拉起的子进程、写过的锁/临时文件、预约过的句柄）已核对或列为 unknown；从没做过的保持 0 |

这一条是必要的，不是形式主义：旧写法允许 `starting→closed(start_failed)` 这条直连路径，而 `closed` 又要求 `settledAt`+`quiescence`，于是"启动失败的实例"在契约里**根本无法被表达**（写直连路径就违反结构，补 `quiescence` 又没有对应事件）。两种修法（允许无静止证据的 closed / 要求启动失败也留静止断言）里选后者，因为前者会把"closed 一定有静止证据"这条最有用的不变量打掉。

`start_failed` 的静止断言不要求存在 `active` 或 `draining`：`starting` 是合法起点，`settle_complete` 也不是它的 cause。反过来，"用 `settled` 假装启动成功"同样写不出来——`starting→settled` 只接受 `cause=start_failed`（结构强制）。

### 5.2 attach / detach 是客户端相位

客户端的 `attach.phase`（attached / detached / never_attached）只描述"这条连接还在不在"，与服务的 `phase` 是两条独立的轴：

- 客户端 detach **不改变**服务相位。最后一个客户端 detach 不构成停止理由（规则 L6 的反例就是"最后一个客户端 detach 之后服务直接 closed，且文档里没有任何退出/注销/用户停止/强杀记录"）。
- `attach.phase=attached` 必须 `cursorState=current` 且 `cursorEpoch=instanceEpoch`（结构强制前者为常量，规则 L3 检查后者）。
- 短命客户端（`lifespan` 为 `short_lived`/`one_shot`）可以先 attach 再 detach 并 `state=exited`，服务不受影响。

### 5.3 stop → settled → close 的证据要求

- `active→draining` 只能由 `stop_requested`、`product_exit`、`logoff`、`update_restart`、`user_stop` 之一触发；
- `draining→settled` 的 cause 是 `settle_complete`（正常收口）或 `force_killed`（收口中被强杀）；`active→settled` 只用于 `force_killed`；`starting→settled` 只用于 `start_failed`；
- 上述三条到 `settled` 的推进都必须带 `quiescence`（实例级）与事件级静止证据（`evidence.executionQuiescent=true` + `unknownSideEffects`）；
- `closed` 只有一条入口：`settled→closed`，cause 只能是 `graceful_exit` 或 `force_killed`；
- 最后一条相位事件必须与实例最终 `phase`、`instanceEpoch` 一致（规则 L7 剩下的部分；三元组合本身已由结构强制，见 §12.1 S15）。

## 6. 两种产品模式

### 6.1 两种模式共同的要求

无论哪种模式，服务都必须：`visible=true`、`userStoppable=true`、带 `resourceBudget`（`maxRssMiB`、`maxChildProcesses`、`maxConcurrentSessions`、`maxIdleShutdownMs` 四项必填）。三者都是结构常量/必填字段，不是可选项："偷偷常驻"和"关不掉"在结构上写不出来。

### 6.2 桌面绑定模式（默认）

- `mode:"desktop_bound"`、`enabledBy:"product_default"`、`lifetimeBoundTo ∈ {product_exit, user_logoff}`（结构强制）。
- 随产品**真正退出**而优雅收口：先取消、再拒新、再等收尾、最后终止（§9.6）。
- 会话连续性由权威 store 保证，不靠进程常驻。

### 6.3 后台任务模式（用户显式启用）

- `mode:"background_task"`、`enabledBy:"user_explicit"`、`lifetimeBoundTo:"service"`（结构强制）。"偷偷常驻"在结构上无法表达。
- 由**服务级 owner** 持有，不由任何短命 UI/CLI 充当 owner。
- UI 退出只是 detach：`exit_product` 在后台模式下期望 `servicePhaseAfter=active`、`detachedOnly=true`。
- 已排程的后台任务必须在 `tasksPreserved` 里逐条列出；实例上挂着 `task:reminder-1` 而 `tasksPreserved` 为空 = 提醒无声消失（规则 L9）。

### 6.4 两种模式互不并存

同一 profile 不可能同时"桌面绑定 + 后台常驻"：切换必须走 close（旧实例 settled→closed）→ 启动新实例（epoch+1）。规则 L1 保证同一 profile 至多一个未 closed 实例，于是"两个写者"在结构上无法表达。

## 7. 用户动作语义表

八种动作，八种语义。把它们合并成"退出"就是本契约要修的病。

| 动作 | 桌面绑定模式 | 后台任务模式 | 服务相位（观察值） |
|---|---|---|---|
| `close_window` 关窗 | UI 收起/隐藏，服务继续 | detach 该 UI | `active` |
| `minimize_to_tray` 收托盘 | 服务继续 | detach 该 UI | `active` |
| `exit_presentation` 退出桌面呈现 | 宠物/窗口消失，服务可继续（无任务时按空闲预算回收） | detach | `active` |
| `exit_product` 退出产品 | **服务优雅收口** | **只是 detach，服务继续** | 桌面绑定 `closed` / 后台 `active` |
| `logoff` 注销 | 用户会话结束，服务随之收口 | 服务随之收口（后台任务在下一次登录后由 owner 恢复，不假装存活） | `closed` |
| `sleep` 休眠 | 不关闭；租约进入断线处理 | 同左 | `active` |
| `resume` 唤醒 | 必须重新握手（`handshakeAfterResume=true`，结构强制），旧连接作废 | 同左 | `active` |
| `update_restart` 更新重启 | 优雅收口 → 新实例 epoch+1 | 同左 | 旧 `closed` / 新 `active` |

### 7.1 关窗、托盘、呈现退出都不是退出产品

三者都不允许让服务变成 `closed`（规则 L8）。它们的差别只在 UI 呈现层：关窗=主窗消失，托盘=收进托盘，呈现退出=宠物/浮层消失。把任一个当成"退出产品"会把正在跑的任务顺带杀掉。

### 7.2 退出产品在两种模式下方向相反

- 桌面绑定：`exit_product` ⇒ 服务 `closed`，且 `detachedOnly=false`；
- 后台任务：`exit_product` ⇒ 服务仍 `active`，`detachedOnly=true`，`tasksPreserved` 逐条列出尚存任务。

这是本契约最容易写反的一处：同一个用户动作，在两种模式下期望的相位相反。规则 L8/L9 分别对两侧设卡。

### 7.3 注销

用户会话结束时服务不能假装存活：`logoff` 的观察值必须是 `closed`（规则 L10）。后台任务不因此丢失定义，但它的 owner 已经不在了——恢复必须发生在下一次登录的显式启动时，不是靠一个"看起来还活着"的进程。

### 7.4 休眠与唤醒

- `sleep` 期间：不关闭服务；租约进入断线处理（`state:"disconnected"` 或直接 `released`）。
- `resume` 必须重新握手：`observed.handshakeAfterResume=true`（结构强制）。唤醒后沿用旧连接、旧 lease 继续写，会与"机器睡了几小时而 deadline 早已过去"直接冲突。
- 唤醒后的租约处置：`releaseReason:"sleep_resume_rehandshake"` + 新 leaseId；旧 leaseId 不得复活（§8.5）。

### 7.5 更新重启

更新走与用户停止同一条优雅路径，成功后新实例 `instanceEpoch` 递增、`supersedesEpoch` 指向旧 epoch。更新不得让旧实例在 `closed` 之后继续接受提交（`acceptingSubmissions=false` 结构强制）。

### 7.6 提醒不得无声消失

"承诺过的提醒"是产品承诺，不是 UI 状态。可机器检查的形态是：

- 任务记录必须挂在活着的实例上（`ownerInstanceId/Epoch`）；
- `exit_product` 在后台模式下必须把未完成任务列进 `tasksPreserved`；
- 若实例上存在 `backgroundTasks` 而该动作的 `tasksPreserved` 为空，即为违例（规则 L9）。

## 8. 远程 lease

### 8.1 为什么是远程租约

旧案的 `try_acquire_quiescence()` 是活体对象：持有引用、回调、迭代器。它能被 JSON 化不代表它能跨进程——对象在客户端进程里活着，而真正的互斥发生在服务进程里。定案：租约 = 带 ID、期限、心跳续期、断线释放、状态查询、重新附着的**远程对象**。

### 8.2 字段与状态机

```
granted ──► active ──(心跳超时)──► disconnected ──(宽限期满)──► released
              │                        │
              └────(用户/服务释放)──────┴──► released
```

- `active`：`expiresAt`、`heartbeatIntervalMs`、`graceMs` 必填；`releasedAt`/`releaseReason`/`disconnectedSince` 必须为 null。
- `disconnected`：必须带 `disconnectedSince`。
- `expired` / `released`：必须带 `releasedAt` 与 `releaseReason`（`heartbeat_timeout` / `holder_disconnect` / `server_shutdown` / `epoch_change` / `user_release` / `sleep_resume_rehandshake`）。

### 8.3 期限与续期

`state=active` 必须满足 `expiresAt > renewedAt`：续约必须真正延长 deadline，而不是"把时间戳改新、期限照旧"。规则 L12 检查这一条（反例：`renewedAt` 晚于 `expiresAt` 却仍标 active）。

### 8.4 断线释放必须在宽限期后发生

`disconnected` 的等待时长不得超过 `graceMs`；超过就必须已经 `released`。判定用的观察时刻定义为**文档内除 `expiresAt`/`nextDueAt` 之外的最大时间戳**（deadline 与预约时间不是观察时刻）。

为什么不能无限期停在 `disconnected`：另一个客户端会看到"租约还在别人手里"，于是既不能写也不报告异常，形成僵死。宽限期是给重连留的，不是给遗忘留的。

### 8.5 状态查询与重新附着

- 任何客户端都能查询租约状态（`statusQuery.answerable=true` 结构性要求实现给出答案），返回值必须是四态之一。
- 重新附着必须**换新 leaseId**：`reattach.fromLeaseId` 指向旧租约、`outcome:"new_lease_granted"`、`epochCheck ∈ {matched, epoch_changed}`。
- **旧 leaseId 不得复活**：规则 L11 要求 `leaseId` 唯一、同 (instanceId, holderClientId) 至多一个 active/disconnected 租约。把 released 的 ID 重新置为 active，会让持有旧 ID 的调用方"以为自己又拿到了写权"。

## 9. 进程归属与 Windows Job Object

### 9.1 归属以受监督创建句柄为准

`processAttribution.basis` 只能是 `supervised_handle`（我们自己创建、持有句柄的进程）或 `not_owned`（外部进程，我们没有句柄）。`diagnostics` 里的 `commandLine`、`pid` 可以记录，但 `usedForTermination` 结构上恒为 false：**诊断信息不能出现在终止决策里**。

### 9.2 句柄纪律

- `job.handleHolders` 恰好一个，`holderKind` 只能是 `service_self`：第二个持有者会让 `KILL_ON_JOB_CLOSE` 失效。
- `handleInheritable` 结构上恒为 false。
- `killOnJobClose` 恒为 true；`triggerCondition` 恒为 `last_job_handle_closed`；`parentExitTriggersKill` 恒为 false。

三个常量不是装饰：它们把"父进程退出会杀子进程"这个错误心智模型挡在结构之外。

### 9.3 KILL_ON_JOB_CLOSE 的真实触发条件（本机实测）

本机（Windows 11 10.0.26300，Python 3.13.7 + ctypes）实测三种情形：

| 情形 | 观察 |
|---|---|
| 句柄被复制一份；先关原始句柄 | 成员仍存活 |
| 再关最后一份（复制出的）句柄 | 成员被终止 |
| 监督进程自己退出（它只持有自己那一份句柄） | 成员被终止 |
| 句柄可继承，且被成员自己继承 | 关闭我们持有的句柄后，成员**仍存活**（kill-on-close 没有触发），直到成员自己退出 |

结论：触发条件是"最后一个 job handle 关闭"，而不是"父进程退出"这个事件本身。父进程退出之所以常常有效，是因为它顺带关闭了自己那一份；一旦有第二个持有者（复制句柄、被成员继承），这条链就断了，于是"关掉服务"之后孤儿进程反而活下来。这正是 `handleInheritable=false` + `handleHolders` 恰好一个的由来。

另有一条实测注意：被 job 强杀的进程，`subprocess.poll()` 观测到的退出码是 `0`。**退出码不能作为"被杀"的证据**，必须看监督句柄的时间线与成员是否还有心跳。

### 9.4 创建与纳管竞态

`CreateJobObject` → `SetInformationJobObject` → `CreateProcess` → `AssignProcessToJobObject` 之间存在窗口：成员可能在加入 job 之前就跑起来、甚至已经 fork 出孙进程。要求：

- 先建 job 并设限，再创建成员；成员创建后立即纳管，纳管失败必须终止并重试，不能"先跑起来再说"；
- 纳管前后都要记录成员归属（`membership`），不允许"以为在 job 里"；
- 成员在纳管前派生的子进程不会被追溯纳入，这类成员必须按 `external_untracked` 记账，不得被 kill-on-close 的"清理成功"叙事掩盖。

### 9.5 嵌套与 breakaway

job 可嵌套（`nested:true`），但嵌套不改变"最后一个句柄"的语义，只是把触发点移到嵌套链的最外层。

breakaway 必须显式允许：`breakawayPolicy ∈ {deny, allow_whitelisted}`；`allow_whitelisted` 必须有非空 `breakawayAllowedRoles`，`deny` 时该数组必须为空。任何 `membership:"breakaway_escaped"` 的成员，都要求策略为 `allow_whitelisted` 且其 `role` 在白名单里（规则 L15）。

本机实测：

| 情形 | 观察 |
|---|---|
| job 未允许 breakaway，成员用 `CREATE_BREAKAWAY_FROM_JOB` 起子进程 | 被拒，`WinError 5` |
| job 允许 breakaway（`BREAKAWAY_OK`），成员同样起子进程 | 成功脱离，`IsProcessInJob` 为 false；关闭 job 后该子进程仍存活 |

也就是说，breakaway 不是"子进程想走就能走"：默认拒绝是可靠的，允许之后就会真的留下一批不受 kill-on-close 约束的进程。因此 breakaway 只应给"必须活过服务退出"的极小集合（例如崩溃上报器），并逐条登记。

### 9.6 优雅后强杀

`termination.order` 结构上是 `["graceful","force"]` 且长度恰为 2；`gracefulTimeoutMs`、`gracefulSignal`（`ctrl_break` / `wm_close` / `rpc_stop` / `none`）、`forceApplied`、`evidence{gracefulExited, elapsedMs, forcedMembers}` 必填。

- `forceApplied=true` 要求 `gracefulExited=false`（结构）且 `elapsedMs >= gracefulTimeoutMs`（规则 L14）。
- `forcedMembers` 里的每个 id 都必须是本 job 的 `job_member`（规则 L13）。外部进程、已 breakaway 的进程不得出现在这个列表里。
- 顺序不可颠倒；先杀后请不可表达。

本机实测两种成员：协作的成员在 ~120ms 内以约定退出码退出（优雅成功，不补刀）；不响应的成员在优雅窗口耗尽后被强杀（`elapsedMs` 略大于窗口）。

### 9.7 跨平台与实测边界（不声称的部分）

- Windows Job Object 不存在跨平台等价物：Unix 侧需要进程组 + 会话 + PDEATHSIG 之类的组合，语义不完全等价。本契约不宣称同一套 API 覆盖两端，只要求"归属以受监督句柄为准 + 优雅后强杀 + 不误杀外部进程"这三条在每个平台上各自成立。
- **命名管道同名创建未实测**：本机 `CreateNamedPipeW` 与 `CreateFileW` 对 `\\.\pipe\...` 一律返回 `123 ERROR_INVALID_NAME`（含不存在的管道名），行为异常且原因未查明。因此"管道名被占不构成仲裁"只作为设计要求保留，不写成本机证据。
- **休眠/唤醒未做真机注入**：本机未执行真实休眠—唤醒循环，`sleep`/`resume` 的语义只到契约与 fixture 层。

## 10. 归属判定与禁止误杀

### 10.1 命令行与 PID 只是诊断

本机实测：两个用**完全相同命令行**启动的进程（同一 `python -c "import time;time.sleep(15)"`），只有一个被纳入我们的 job。按命令行匹配会同时命中 2 个，按 job 归属只命中 1 个。PID 还会被复用，因此 `diagnostics.pidReusePossible` 结构上恒为 true。

由此得到两条硬约束：

1. 终止决策只认 `membership:"job_member"` + 受监督句柄；
2. 记录命令行/PID 时，必须同时记录"它不是终止依据"（`usedForTermination=false`），以及可选的更强身份校验（`identityCheck: start_time_plus_image`）。

### 10.2 外部 DSH 永不纳入

用户自己开的 DSH 进程属于用户，不属于肥鱼服务。它在 supervision 账本里的正确身份是 `membership:"external_untracked"` + `basis:"not_owned"` + `createdBy:"external"`。结构上：

- `external_untracked` ⇒ `not_owned`（用 `supervised_handle` 声明一个我们没有句柄的进程即被拒）；
- `job_member` ⇒ `supervised_handle` + `createdBy:"service_self"`（把外部进程写成本 job 成员即被拒）。

规则 L13 再兜一层：终止清单里的任何 id 都必须解析到 `job_member`，否则违例（`external-process-attribution.json` 的 `inv-kill-external-dsh`、`inv-force-dangling-member`）。

### 10.3 清扫与孤儿处置

服务停止或崩溃后，清理顺序必须是：

1. 关闭自己持有的 job 句柄（触发 kill-on-close）→ 等成员退出；
2. 仍存活的成员按 `graceful → force` 逐个处理，且只处理 `job_member`；
3. `external_untracked` 一律不碰，只在报告里列出"我看到了它，但它不是我的"；
4. 任何"按命令行特征扫描并清理"的动作都属于违例，即使它"看起来清理干净了"。

## 11. 反例清单（禁止自欺）

1. 短命 UI/CLI 客户端被当成服务 owner（服务随客户端生命周期，客户端一退出服务就没了，或者反过来客户端退出服务偷偷常驻）。
2. 两个客户端各自启动一个服务（`createdService=true` 出现两次，或启动后不做再检查）。
3. 撞名时静默接管既有实例，或失败但不给既有实例身份。
4. 把"管道名被占住"当作仲裁成功。
5. 重启复用 epoch，旧游标继续读、旧 lease 继续写。
6. 最后一个客户端 detach 就把服务关掉（detach 当成 stop）。
7. `draining`/`starting`/`active` 跳过 `settled` 直接 `closed`（启动失败与强杀也一样）；或用 `settle_complete` 冒充启动失败的 `start_failed`、用 `settled` 假装启动成功；或 `settled` 时声明的未知副作用被悄悄清零。
8. 桌面绑定模式下 `exit_product` 之后服务还活着；后台模式下 `exit_product` 把服务关掉。
9. 用户关宠物后，预约提醒无声消失（`tasksPreserved` 为空却声称仍在后台）。
10. 注销后服务假装存活；休眠唤醒后不重新握手，沿用旧 lease。
11. 租约过期仍标 active；断线超过宽限期不释放；同一个 leaseId 被复活。
12. job handle 可继承 / 有两个持有者，于是 `KILL_ON_JOB_CLOSE` 永远不触发。
13. 依据命令行或 PID 清理进程，误杀用户另开的 DSH。
14. 优雅窗口还没到就强杀；或优雅已经成功又补一刀。
15. 让成员 breakaway 之后仍把它算进 kill-on-close 的"已清理"。

## 12. 机器判据、规则编号与 fixture 索引

### 12.1 规则编号总表

**已由 schema 结构强制（写错就解析不了）**

| 编号 | 结构约束 | 落点 |
|---|---|---|
| S1 | `ownerKind` 只能是 `service_self`；客户端没有所有权字段 | `serviceInstance.ownerKind`、`clientRecord.additionalProperties:false` |
| S2 | 锁名/端点名必须含 profileId | `endpointRef.nameContainsProfileId: const true` |
| S3 | 三种模式各自的 `lifetimeBoundTo` / `enabledBy` / `dataRoot.isolated` 组合 | `serviceInstance.allOf` |
| S4 | `active` ⇔ 接新任务；`draining/settled/closed` ⇒ 不接新任务 | `serviceInstance.allOf` |
| S5 | `settled` 必须带 `quiescence`（`executionQuiescent`/`acceptNewWork` 两常量 + 未知副作用计数与清单一致）；`closed` 必须带那份 `quiescence` 与 `settledAt`+`closedAt` | `quiescence`、`serviceInstance.allOf` |
| S6 | 可见、可关闭、四项资源预算必填 | `visible`/`userStoppable` 常量、`resourceBudget.required` |
| S7 | 撞名必须带 `collision` 且 `action` 只能是 `fail_with_existing_identity` | `arbitration.allOf` |
| S8 | `attached` ⇒ `cursorState=current` 且客户端仍在跑 | `attachRef.allOf`、`clientRecord.allOf` |
| S9 | 租约四态与必填字段的对应关系；`disconnected` 必须带 `disconnectedSince` | `leaseRecord.allOf` |
| S10 | Job 语义常量：`killOnJobClose=true`、`triggerCondition=last_job_handle_closed`、`parentExitTriggersKill=false`、`handleInheritable=false`、恰好一个 `service_self` 持有者 | `jobDiscipline` |
| S11 | 归属依据只能是 `supervised_handle`/`not_owned`，且 `usedForTermination=false`；`job_member`⇒`supervised_handle`+`createdBy=service_self`；`external_untracked`⇒`not_owned`+`createdBy=external` | `processAttribution`、`jobMember.allOf` |
| S12 | 终止顺序恒为 `["graceful","force"]`；`forceApplied=true` ⇒ `gracefulExited=false` | `terminationPlan` |
| S13 | breakaway 白名单与策略的一致性 | `jobDiscipline.allOf` |
| S14 | `resume` 必须 `handshakeAfterResume=true`；后台任务 `survivesUiExit` 恒为 true | `userActionRecord.allOf`、`serviceInstance.backgroundTasks` |
| S15 | 相位推进只允许七个 `(fromPhase,toPhase,cause)` 组合：`none→starting`、`starting→active(start_complete)`、`starting→settled(start_failed)`、`active→draining(stop_requested/product_exit/logoff/update_restart/user_stop)`、`active→settled(force_killed)`、`draining→settled(settle_complete/force_killed)`、`settled→closed(graceful_exit/force_killed)`；其他一律解析失败。`closed` 因此只能来自 `settled`，启动失败与强杀都必须先落一条到 `settled` 的推进 | `phaseEvent.allOf[0]` |
| S16 | 任何 `toPhase=settled` 的相位事件必须自带 `evidence`，且 `executionQuiescent=true`、`unknownSideEffects` 必填（静止断言在事件层也要留证，不只在实例快照里） | `phaseEvent.allOf[1]` |

**只能规则级（schema 看不见跨记录关系）**

| 编号 | 规则 | 对应负例 |
|---|---|---|
| L1 | 每 profile 至多一个未 closed 实例；实例 `profileId` 必须等于文档 profileId | `instance-collision.json` `inv-two-active-instances`、`inv-foreign-profile-instance` |
| L2 | epoch 严格递增、不复用；`supersedesEpoch` 必须更小且被取代者更早启动 | `instance-epoch.json` `inv-epoch-reused`、`inv-epoch-regressed` |
| L3 | 附着客户端 `cursorEpoch=instanceEpoch` 且游标未过期；租约 epoch 必须等于实例 epoch，实例 closed 后不得有活动租约 | `instance-epoch.json` `inv-stale-cursor-attached`、`inv-stale-lease-active` |
| L4 | 锁内检查-启动-再检查；至多一个 `createdService=true` | `concurrent-attach.json` `inv-two-launchers`、`inv-launcher-no-recheck`；`instance-collision.json` `inv-attach-ghost` |
| L5 | 生命周期依据必须存活（桌面绑定需 running 的 desktop_ui；后台必须 user_explicit） | `concurrent-attach.json` `inv-short-lived-orphan` |
| L6 | detach 不等于 stop | `lifecycle-phases.json` `inv-detach-closes-service` |
| L7 | 相位事件链与实例快照一致：每条事件的 `instanceEpoch` 必须是该实例的 epoch，最后一条事件的 `toPhase` 必须等于实例的 `phase`（组合合法性已由 S15 结构强制） | `lifecycle-phases.json` `inv-phase-mismatch`、`inv-event-epoch-mismatch` |
| L8 | 桌面绑定模式的用户动作语义 | `desktop-vs-background.json` `inv-desktop-exit-keeps-service`、`inv-close-window-kills-service` |
| L9 | 后台模式的 detach-only 与任务保留 | `desktop-vs-background.json` `inv-background-exit-closes`、`inv-reminder-silently-lost` |
| L10 | 注销必须收口；休眠不得关闭 | `desktop-vs-background.json` `inv-logoff-pretends-alive` |
| L11 | leaseId 唯一；同持有者至多一个活动租约；已释放的 ID 不得复活 | `remote-lease.json` `inv-two-active-leases`、`inv-lease-id-reused` |
| L12 | 活动租约未过期；断线等待不超过 graceMs | `remote-lease.json` `inv-active-lease-past-deadline`、`inv-disconnect-exceeds-grace` |
| L13 | 终止目标只能是本 job 成员 | `job-object.json` 之外的 `external-process-attribution.json` `inv-kill-external-dsh`、`inv-force-dangling-member` |
| L14 | 强杀只能在优雅超时之后 | `job-object.json` `inv-force-too-early` |
| L15 | breakaway 必须显式允许 | `job-object.json` `inv-breakaway-not-allowed` |

### 12.2 fixture 索引

| 文件 | 覆盖情景 | 正例 | 负例 |
|---|---|---|---|
| `fixtures/lifecycle/concurrent-attach.json` | `GUI_CLI_CONCURRENT_START`、`SHORT_LIVED_CLIENT` | 2 | 6 |
| `fixtures/lifecycle/instance-collision.json` | `INSTANCE_NAME_COLLISION`、`SECOND_PROFILE`、`ISOLATED_RUN_REFUSED` | 4 | 7 |
| `fixtures/lifecycle/instance-epoch.json` | `EPOCH_RESTART`、`STALE_CURSOR_EPOCH_CHANGED`、`LEASE_REATTACH` | 1 | 6 |
| `fixtures/lifecycle/lifecycle-phases.json` | `DETACH_WITHOUT_STOP`、`STOP_SETTLED_CLOSE_SEQUENCE`、`SETTLE_BEFORE_CLOSE_ALL_PATHS` | 6 | 12 |
| `fixtures/lifecycle/desktop-vs-background.json` | `DESKTOP_BINDING_EXIT`、`BACKGROUND_REMINDER`、`SLEEP_RESUME`、`LOGOFF_SEMANTICS` | 4 | 8 |
| `fixtures/lifecycle/remote-lease.json` | `LEASE_EXPIRY_AND_RELEASE`、`LEASE_REATTACH`、`SLEEP_RESUME` | 3 | 7 |
| `fixtures/lifecycle/job-object.json` | `JOB_HANDLE_DISCIPLINE`、`JOB_BREAKAWAY_POLICY`、`GRACEFUL_THEN_FORCE` | 2 | 11 |
| `fixtures/lifecycle/external-process-attribution.json` | `REFUSE_KILL_EXTERNAL_DSH`、`PID_COMMANDLINE_DIAGNOSTIC_ONLY` | 1 | 4 |

负例按 `rejectLevel` 分两层：`schema` 必须被结构拒绝；`rule` 必须过 schema 但违反其声明的规则（且只违反那一条）。

### 12.3 到验收 T1 的映射

`5.0-ACCEPTANCE.md` §2 T1 的必测情景与本契约的对应：

| T1 情景 | 本契约落点 | 本批状态 |
|---|---|---|
| GUI+CLI 并发启动同一数据根 | §3.2、`concurrent-attach.json` | fixture 层覆盖；实机并发启动未做（需 G2 切片） |
| 服务撞名 | §3.3、`instance-collision.json` | fixture 层；实机命名管道未实测（§9.7） |
| 第二 profile | §3.4、`instance-collision.json` | fixture 层 |
| 机器休眠/恢复 | §7.4、§8.5 | fixture 层；未做真机休眠注入（§9.7） |
| GUI 关闭/崩溃后 CLI 继续 | §5.2、`lifecycle-phases.json` | fixture 层 |
| 任何时刻只有一个写者 | §3、L1/L4 | fixture 层；实机 mutex 竞争实测见报告（12 进程 1 胜 11 败） |
| 无重复 harness 进程残留 | §9.3、§9.6 | Job Object 实机实测见报告 |

## 13. 版本与回滚

- 契约版本随 `service-lifecycle.schema.json` 的 `$id` 与本文修订记录一起递增；结构性收紧（新增 const / 必填）视为小版本，语义变更（相位集合、模式语义）视为大版本。
- 回滚目标是"默认模式退回桌面绑定"：把 profile 从 `background_task` 切回 `desktop_bound` 时，必须走 close→启动新实例（epoch+1），不允许在运行中原地改 `mode`（结构上 `mode` 与 `lifetimeBoundTo`/`enabledBy` 的组合是编译期常量）。
- 契约尚未验收；验收后任何修改都必须递增版本并在修订记录里写明，不允许"就地改口径"。

## 修订记录

- 2026-11-10 第一稿（G1-5 交付）：建立身份/mode/相位/租约/Job Object 五组 $defs 与 S1–S14、L1–L15 规则；8 份 fixture、21 个正例、57 个负例（30 结构 / 27 规则）；本机实测四项 Windows 语义（job 最后句柄、继承句柄泄漏、breakaway、优雅后强杀）与两项竞争/归属实验。
