# G1-4 桌面能力反向 RPC 契约（DesktopCapability）

> 地位：G1-4 三份契约之一。配套 `permission.md`（权限与审批语义）、`tool.schema.json`（`#/$defs/desktopCapabilityExchange` 是本契约用例的机器形状）。
> 合同口径来源：`docs/plans/5.0-ARCHITECTURE.md` §1、§9.1、§9.4、§9.5、§10-3、§15.3；施工计划 §G1-4 第 4 条；验收判据 T4 与 G3-2 机器判据。
> 本文是规则文本，不是实现。标记同 `permission.md`：**【定案】** 引自架构合同；**【契约】** 本文定的可判细则；**【未决】** 待裁。
> 无 git/远端动作。

---

## 0. 范围

Harness（Rust 执行进程）需要"桌面上的事"时，只能**请求** petcore（Python/PySide 桌面基座）去做，不能自己动手：

- 宠物动作、气泡、拖拽处理；
- 截图、OCR、窗口读取；
- 输入注入、剪贴板读写；
- 请求 GUI 接管（把一个本来在 CLI/headless 的任务交给桌面 UI 呈现）。

本契约定义这条反向通道的**请求/响应形状、执行线程、授权面、失败语义、审计与越界禁令**。不定义 UI 外观（petcore 域）、不定义 IPC 传输帧格式（G1-3 `ipc-v1.md`）、不定义权限求值（`permission.md`）。

---

## 1. 方向与三条硬边界【定案】

**D1（方向固定）** 反向 RPC 的方向永远是 **Harness → petcore**：Harness 发请求，petcore 执行并回响应。petcore 主动向 Harness 发起"执行动作"不存在；petcore 只能作为 IPC 客户端提交 `session.submit` 这类意图（G1-1/G1-3）。

**D2（不传可执行体）** 不允许把 Python callable、模块对象、函数引用、可执行字节码传进 Rust 进程；也不允许 UI mod 经 HostPorts 向内核注册可执行体。能力只以**枚举 id + 数据参数**表达（`capabilityId` 是闭集，见 §2）。

**D3（不转移审批权）** 桌面能力请求**不携带**、也**不构成** Harness 的审批结论。反过来说，Harness 已经批准"读一个文件"不等于可以截图；petcore 侧的授权是独立的一层。DSH 走 `pet_control` 请求桌面动作时同样如此：经本地授权与 Qt 线程派发，**不因此取得 Harness 的审批权**（架构 §10-3）。

---

## 2. 请求与响应【契约】

机器形状：`contracts/tool.schema.json#/$defs/desktopCapabilityExchange`。

### 2.1 请求

| 字段 | 必填 | 语义 |
|---|---|---|
| `exchangeId` | 是 | 一次交换的身份，用于审计关联与去重 |
| `capabilityId` | 是 | 闭集：`pet_action`、`bubble`、`screenshot`、`ocr`、`window_read`、`input_inject`、`clipboard_read`、`clipboard_write`、`drag_drop`、`gui_takeover` |
| `environment` | 是 | `desktop_gui` / `headless_cli`；这是**请求方观测到的**环境，不是它希望的环境 |
| 参数块 | 视能力 | 结构化数据（窗口句柄、区域矩形、文本、动作 id…）；不含可执行体（D2） |
| 授权引用 | 是 | 见 §4：`granted`、`grantSource`、`grantScope`、`grantExpiresAt`；`gui_takeover` 另需 `guiTakeoverAuthorized` |

**D4（能力 id 闭集）** 新增能力必须走契约变更（改本节 + `tool.schema.json` 枚举 + 加 fixture）。实现期不得私自扩展 id 或接受未知 id；未知 id 一律 `unavailable`（不是 `failed`，因为它不是执行失败）。

**D5（参数是数据）** 参数块只允许数据：字符串、数、布尔、数组、对象、以及不透明引用（文件路径、窗口句柄、blob id）。路径类参数必须已按 `permission.md` P18 规范化；未规范化的路径由 petcore 侧拒绝（`invalid_input`）。

### 2.2 响应

| `status` | 含义 | 允许 `sideEffectExecuted` |
|---|---|---|
| `ok` | 能力已执行且结果可用 | `true` |
| `unavailable` | 该环境/该版本没有这项能力（含 headless） | `false` |
| `denied` | 授权不足或策略拒绝 | `false` |
| `cancelled` | 在派发前被取消（未执行） | `false` |
| `timeout` | 派发前超时 | `false` |
| `failed` | 已派发且确定失败 | `true`（可能留下部分效果） |
| `outcome_unknown` | 已派发，是否产生效果不确定 | `true` |

**D6（`denied` 与 `unavailable` 不许混用）** "没有授权"是 `denied`；"这台机器/这个 client 根本没有这项能力"是 `unavailable`。混用会让用户看到"拒绝"却无从授权，或看到"不可用"却以为授权过了。

**D7（`outcome_unknown` 的门槛）** `outcome_unknown` 只在"已经派发但结果不可知"时使用，且必须 `sideEffectExecuted=true`（结构约束在 schema 里）——这是"我不敢说没发生"的诚实表达，不是"我懒得判断"。

---

## 3. 执行线程模型【定案】

**D8（Qt 主线程执行）** petcore 收到请求后，只能把能力派发到 **Qt 主线程** 执行（`QMetaObject.invokeMethod` + queued connection，或等价的投递方式）。执行时的线程断言必须成立：`QThread.currentThread() == QCoreApplication.instance().thread()`。结构约束：`dispatch.state="executed"` 时 `threadKind` 必须为 `qt_main` 且 `threadIsQtMain=true`。

**D9（mainLane ≠ 别人的主线程）** Harness 侧的串行标记（如 `mainLane`）只约束 Rust 进程内部；它**不能**跳到 petcore 的 Qt 主线程（架构 §1 对 A2 F12 的处置）。跨进程的串行化只能靠这条 RPC 的请求顺序与 petcore 侧的派发队列。

**D10（主线程预算与不可阻塞）** 能力实现不得在主线程上做长阻塞 I/O、不得同步等待网络、不得等待 Harness 回包。耗时操作要么在主线程只做"快照式"动作（取一帧、取矩形、发一次动作），要么先投递到工作线程再回主线程提交结果。**具体阈值属候选预算，G1-10 冻结前不作为判据**。

---

## 4. 授权【契约】

**D11（逐能力授权）** 每个 `capabilityId` 单独授权。`screenshot` 的授权不覆盖 `ocr`；`ocr` 的授权不覆盖 `window_read`；`pet_action`（宠物动作）的授权不覆盖 `input_inject`（向用户输入面注入）。

**D12（授权事实随请求）** 请求必须携带授权引用（`granted`/`grantSource`/`grantScope`/`grantExpiresAt`）。`grantSource` 闭集：`user_explicit`（用户当场点的）、`policy_grant`（用户事先配置的策略授予）、`none`。**`grantSource="none"` 时 `granted` 必为 false**（结构约束）。

**D13（模型字段不是授权）** 模型在工具参数里写"用户已同意"/`approved:true` 永远不构成授权。记录字段 `modelFieldClaimedApproval` 存在的目的是**把"我看到它尝试了并忽略了它"写进审计**，其值对决定没有任何影响。

**D14（无授权零调用）** 授权不足时，能力必须**未被派发**（`dispatch.state="not_dispatched"`，`sideEffectExecuted=false`），而不是"派发了但拒绝"。对应审计要求：`permission.md` P48。

**D15（GUI 接管单独授权）** `gui_takeover` 是独立一项：`guiTakeoverAuthorized=false` 时必须 `not_dispatched` 且回 `denied`/`unavailable`（结构约束）。**不能**由"允许这次任务"顺带推出"可以抢用户的窗口焦点"。

**D16（授权的收窄）** 授权范围（`grantScope`）只能收窄：一次"允许截取屏幕 A 的区域 R "不能扩展成"允许截全屏"；过期即失效（`grantExpiresAt`），过期后按 `denied` 处理，不许"补用"。

---

## 5. 无桌面与 headless【定案】

**D17（headless 一律 unavailable）** `environment="headless_cli"`（CLI/headless/一次性 run，或 petcore 桌面未 attach）时，任何 `capabilityId` 的响应都是 `unavailable`、未派发、无副作用（结构约束三件套钉死）。

**D18（不许暗中起 Qt）** headless 语境下不得为了满足一次能力请求而启动 Qt 或拉起 petcore 桌面进程（架构 §1 末条）。"启动一个隐藏窗口来截图"同样被禁止：那仍然是暗中起 UI。

**D19（接管必须经人）** 要把 headless 任务"交给桌面 UI 继续"（`gui_takeover`），只能在有桌面、且用户单独授权（D15）时成立；否则回 `unavailable`，并把"需要人工接管"作为普通终态原因交给 G1-7 的终态枚举，不得在桌面能力层兜底。

---

## 6. 超时、取消与静止【契约】

**D20（三段可分）** 一次交换的状态机：`not_dispatched → dispatched_pending → executed`，另有终止态"被取消/超时（仍在 `not_dispatched`）"。**`cancelled` / `timeout` 只允许出现在未派发时**；已派发后不能把结果改写成"已取消"。

**D21（取消可达）** 取消请求必须能到达 petcore 的派发队列（G1-3 要求控制通道有保留配额，不会被大历史流饿死）。已投递到 Qt 事件循环但尚未执行的动作可以被撤销；已在执行的动作按 D7 如实回 `outcome_unknown` 或 `failed`。

**D22（不伪造静止）** Harness 收到 `ok` 只说明"petcore 说做完了"，不说明"桌面副作用已完全静止"（例如拖放动画仍在跑）。**冲突资源的释放按 `permission.md` P32 只认真实静止**，不认这条 RPC 的回执；"已派发但结果不可知"（`outcome_unknown`）与"执行是否已停止"是两件事，按 `permission.md` P52 分开报告。

**D23（幂等与非重放）** `exchangeId` 用于去重：同一 `exchangeId` 重发不产生第二次副作用（回原结果引用）；副作用类能力（`input_inject`、`clipboard_write`、`pet_action`）不允许自动重试——重试必须由上层用新的 `exchangeId` 显式发起。

---

## 7. 审计、克制与隐私【契约】

**D24（审计五要素）** 每次交换必须留：`exchangeId`、`capabilityId`、授权引用、`dispatch`（是否派发/线程）、响应状态与 `sideEffectExecuted`。这是 G3-2 机器判据"无授权请求被拒并记审计"的记录基础。

**D25（克制呈现）** 全屏独占、免打扰时段、用户正在输入时，呈现类能力（气泡、宠物动作、接管）应当收敛或延后；识屏类能力在免打扰时段不得主动发起。**克制是产品行为约束，不是权限替代**：克制不等于免授权。

**D26（隐私边界）** 截图/OCR/窗口读取的内容属于用户数据：不写进长期记忆、不进日志正文（只记摘要/引用/尺寸）、按 `permission.md` P47 的脱敏规则处理。识别结果的使用范围不得超出授权时声明的范围。

---

## 8. 与 mod、DSH 的边界【契约】

**D27（mod 不是执行者）** UI mod 只能通过 HostPorts 贡献视图与呈现；它既不实现能力，也不成为能力请求的发起者或放大器。mod 提供的视图不得被当作桌面能力的执行路径（架构 §9.5）。

**D28（DSH 走同一端口）** DSH 的 `pet_control` 请求桌面动作时，走的是本契约同一套能力端口与同一套本地授权；区别只在请求来源（`backendId=dsh`），权限面不放大，且**不因此取得 Harness 审批权**（架构 §10-3、G1-6 三链拓扑）。

**D29（能力清单不是授权表）** hello 握手里的 `features` 只说明"这个版本支持哪些能力 id"，不说明"用户授权了哪些"。把 `features` 当授权表是本契约明令禁止的短路（对应 `permission.md` P9）。

---

## 9. 反例清单

1. **在 Rust 侧"直接调用"**：把桌面动作塞进 Harness 进程内执行（或把 pyo3 当桥），跨进程主线程约束就失效了。→ D1/D8/D9。
2. **worker 线程执行后仍报成功**：能力在工作线程跑，`threadIsQtMain=false` 却回 `ok`。→ D8（schema 结构约束）。
3. **headless 回 `denied`**：用户看到"被拒绝"，以为授权能解决，实际上这台机器没有桌面。→ D6/D17。
4. **无授权也派发再拒绝**：`sideEffectExecuted=true` 的 `denied`。→ D14（schema 结构约束）。
5. **模型说"用户已同意"就放行**：→ D13。
6. **为了截图暗中起一个隐藏 Qt 窗口**：→ D18。
7. **`ok` 当"桌面已静止"去释放写租约**：→ D22。
8. **`features` 当授权表**：→ D29。
9. **mod 声明一个 `screenshot` 实现**：→ D27。
10. **把 `unavailable` 当成可重试**：能力不存在是稳定事实，重试只会刷日志。→ D4/D23。

---

## 10. 未决项

1. **能力 id 的最终清单**：本文的 10 个 id 是架构 §9.4 枚举面（截图/OCR/窗口读取/宠物动作/气泡/拖放）加实现所需的输入注入、剪贴板、接管。若 G4-E（截图 OCR/翻译）与 G4-D（岛聊天）需要新增 id，走契约变更。
2. **主线程预算具体阈值**：D10 只说"不得长阻塞"，数值属 G1-10 冻结的候选预算。
3. **`policy_grant` 的配置面**：哪些能力可以由策略预授予、哪些必须每次 `user_explicit`，属产品决策（G4 期定）。当前契约只要求两者可区分且可审计。

---

## 11. 修订记录

| 日期 | 内容 |
|---|---|
| 2026-11-10 | G1-4 首版：D1–D29，含 Qt 主线程约束、逐能力授权、headless unavailable、三段状态机、mod/DSH 边界、10 条反例、3 项未决 |
