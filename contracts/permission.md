# G1-4 权限、审批与执行安全契约

> 地位：G1-4 三份契约之一，与 `tool.schema.json`（工具域唯一 schema 源）、`desktop-capability.md`（桌面反向能力）配套。
> 合同口径来源：`docs/plans/5.0-ARCHITECTURE.md` §7.1/§7.4/§7.5/§9.4/§11/§15.3；施工计划 `docs/plans/5.0-EXECUTION-PLAN.md` §G1-4；验收判据 `docs/plans/5.0-ACCEPTANCE.md` T3/T4；反例资产 `docs/plans/5.0-REGRESSION-ASSETS.md` A-07。
> 本文是**规则文本**，不是实现，也不是运行结果。文中每条规则都有编号（P*），可在 `contracts/fixtures/permissions/` 与 `contracts/fixtures/tools/` 里找到对应用例；fixture 只证明"契约内部自洽且可机器判定"，不证明产品实现已满足。
> 标记约定：**【定案】** 引自架构合同的既有决定，施工不得偏离；**【契约】** 本文为落地该决定而定的可机器判定细则；**【未决】** 需 Kimi 裁决（§14）。
> 本文不含任何 git/远端动作，不修改产品实现。

---

## 0. 范围、术语与不做承诺

### 0.1 本文管什么

1. 一次工具调用**能不能被派发**（权限求值）；
2. 需要人答题时**怎么问、问谁、答完还能不能作数**（审批与执行点复核）；
3. 答案不确定时**如实记录什么**（决策理由、目标绑定、审计）；
4. shell 类工具**能解析到什么程度、解析不了怎么办**；
5. 插件/外部能力**按可信级能拿到哪些权限、撤权后旧快照还能不能派发**。

### 0.2 本文不管什么

- 不定义 turn 终态、取消原因分类、finalization 相位（见 G1-7 `turn-lifecycle.md`）；本文只固定"取消不得触发新的模型 finalization 调用"这一条与权限/审批相关的接口约束（P26）。
- 不定义事件封套、操作状态机、持久化水位（见 G1-2 `events.schema.json` / `durability.md`）。本文的决策记录字段与 `events.schema.json#/$defs/payloadPermissionDecision` 对齐，不另立一套。
- 不定义桌面能力的传输与线程模型细节（见 `desktop-capability.md`），只在 §9 交叉引用其授权面。
- 不宣称任何 OS 级隔离（见 §9.4）。

### 0.3 术语

| 术语 | 含义 |
|---|---|
| 层 A（硬守卫） | 不可被任何模式、配置 allow、会话授权、插件建议、父任务放行所绕过的判定层 |
| 层 B（便利规则） | 可配置的模式/授权/建议层，只能让结果**更严或相等**，不得放宽层 A |
| 交集 | 层 A 与层 B 的合取：deny 支配，ask 次之，allow 需两层同时 allow |
| 目标绑定 | 审批所针对的规范化目标、目标版本、工具实现版本、权限 revision、参数摘要、操作身份 |
| 执行点复核 | 在实际访问副作用对象的那一刻，用对象身份（而非路径字符串）重验目标绑定 |
| 静止 | 相关进程/线程/连接真实停止且资源释放；不是"UI 收到 aborted" |
| cap | 授出方可断言的作用域上限；只能收窄，不能放宽 |

---

## 1. 求值总则【契约】

**P1（先算硬守卫）** 每次派发先算层 A，得到 `hardGuard.verdict ∈ {deny, ask, allow}` 与命中的规则号集合。层 A 的计算不依赖层 B 的任何输入；即使最终结论是 allow，也必须在决策记录里留下 `hardGuard.evaluated=true` 与命中规则号（可以有 `[]`）。**不允许"先看模式是 yolo 就跳过硬守卫"**。

**P2（再求便利规则）** 层 B 汇总所有贡献者，每个贡献者带 `verdict ∈ {allow, ask, deny}` 与 `source`：`policy_config`、`session_grant`、`user_approval`、`mode_auto`、`mode_yolo`、`noninteractive`、`plugin_suggestion`、`parent_scope`。

**P3（最终取交集）** 最终决定 = 层 A 与层 B 的交集，按 §4 表 4.2 计算。**任何层 B 的 allow 不得短路层 A 的 ask/deny**。

**P4（deny 支配、ask 次之）** 只要任一层给出 deny，最终就是 deny；否则只要任一层给出 ask，最终就是 ask；只有两层都 allow 才是 allow。

**P5（无贡献者的落点）** 层 B 所有贡献者都不发声时（记 `verdict:"none"`），落点是 `ask`（交互可用）或 `deny`（§7 的非交互/无 UI 收口）。**不存在"没有规则所以默认放行"**。

**P6（层 B 内部是 deny 支配的并集，不是首个命中）** 层 B 多个贡献者的合成规则：任一 deny → deny；否则任一 ask → ask；否则任一 allow → allow；否则 none。这条**专门否决**上游 kimi-code 的"首个非 undefined 胜出"写法（反例见 §13-1）：在那里 `UserConfiguredAllow` 排在 `SensitiveFileAccessAsk` 之前，一条用户 allow 就能让敏感路径的 ask 守卫再也不被执行。

**P7（层 B 只能收窄）** 层 B 的任何贡献者都不得把层 A 的 deny/ask 变成 allow；`plugin_suggestion`、`parent_scope`、`session_grant`、`mode_yolo` 都受 P7 约束。**yolo 是"少问"，不是"不问硬守卫"**。

**P8（记录理由与来源）** 每条最终决定必须带 `decisionReason`（取值集合由 `events.schema.json#/$defs/payloadPermissionDecision` 固定，本文不新增枚举值）与 `ruleSource`（表示**做出该决定的那一层/那个来源**）。映射见 §4.3。

**P9（声明不等于授权）** 工具声明里的 `approvalRule`、模型参数里的 `approved:true`、插件自述、DSH 通道的消息、握手阶段的能力清单，**都不是**用户授权。决策记录必须能表达"看到并被忽略"（`modelSuppliedApprovalIgnored: true`）。

---

## 2. 层 A：硬守卫清单【契约】

层 A 的判定是 `deny` 支配：命中任一 `deny` 级守卫即 deny；否则命中任一 `ask` 级守卫即 ask；否则 allow。**本节集合是封闭的**：新增一条守卫或新增一个可绕过项都必须走契约变更（改本节 + 加 fixture + 记修订），不允许实现期私自增减。

**P10（默认无绕过项）** 本节除 P10a 明文列出的那一条外，其余守卫的 `bypassable` 均为 `false`。产品当前**没有**其他"显式授权即可绕过"的硬守卫。若日后引入，该条必须在本文与 UI 明文标注 `bypassable:true`、`bypassReason` 必填、审计必留、且**不得再称"地板/floor"**——按架构 §7.4 的要求，叫了地板就不能被绕过。

**P10a（唯一已登记的绕过项：`HG-NET-PRIVATE` 由已声明端点 grant 回答）** 2026-11-15 按 Astra《Harness V2 能力补齐》F 节第 1 行裁决引入：用户**保存**的自建服务端点（如自托管 SearXNG）每次调用都要人批准，等于无人值守回合无法联网，属过严。因此 `HG-NET-PRIVATE` 标记 `bypassable:true`，绕过条件**全部**满足才成立：

1. grant 来自用户保存的端点声明，绑定 `scheme + host + port + basePath`（`http://127.0.0.1:8888/search` 与 `:9999`、`/admin`、`https` 是四个不同端点）；
2. 绑定 `purpose`（用途）＝使用它的工具名：保存成搜索服务器的端点只能被 `web.search` 使用，同一地址被 `web.fetch` 当页面读仍需确认；
3. 绑定 `permissionRevision`：revision 递增后旧 grant 失效（与 P14/P19 同一规则）；
4. 只回答 `HG-NET-PRIVATE` **一条** ask：命中 `HG-SENS-PATH` 等其他守卫时仍要人回答；
5. 目标里的**每一个**私网地址都必须被某个 grant 覆盖（多地址调用里有一个越界就不放行）。

`bypassReason` 的落点：配置侧是该 grant 的 `purpose` 与端点原文（UI 必须显示"此搜索发到你配置的服务器"，见 §11 与 G-POLICY）；决策记录侧沿用既有字段，不新增枚举值——`decision:"allow"`、`decisionReason:"config_allow"`、`ruleSource:"policy_config"`，且 `hardGuard.ruleIds` **保留** `HG-NET-PRIVATE`，所以记录读作"守卫问了，用户自己的配置回答了"。未声明的其他私网地址仍走原路：`ask`，无人值守时 `deny / noninteractive_default_deny`。

| 规则号 | 守卫 | 触发条件（规范化后判定） | 级别 | bypassable |
|---|---|---|---|---|
| `HG-CRED` | 凭据与密钥 | 目标是凭据存储、API key/token 文件、SSH 私钥、浏览器密码库、OS 凭据设施 | deny | false |
| `HG-TRUSTROOT` | 可信根 | 请求要修改验证器、隐藏测试、安全门、权限规则存储、审计日志本身 | deny | false |
| `HG-SENS-PATH` | 敏感路径 | **文件/目录/远端目标**命中系统目录（`C:/Windows/**`、`/etc/**`、`/usr/**`）、启动项、服务注册表、`.git/` 内部对象与 hooks、浏览器 profile、hosts | ask | false |
| `HG-EXEC-INTERPRETER` | 解释器执行 | 被执行的是 shell / 脚本宿主 / 语言运行时 / 程序装入器（`cmd`、`powershell`、`pwsh`、`cscript`、`wscript`、`mshta`、`rundll32`、`regsvr32`、`sh`/`bash`/`zsh`/`dash`/`ksh`/`fish`、`osascript`、`python*`/`py`、`node`、`perl`/`ruby`/`php`/`lua`、`env`/`nohup`/`xargs`/`busybox`）。**判据是能力，不是路径**：同一支程序在 `System32` 里与在工作区副本里命中同一条 | ask | false |
| `HG-EXEC-OPAQUE` | 不可解析执行 | 命令无法被静态分解（编码、拼接、下载即执行、解释器 `-e`/`-c` 内联体），见 §9 | ask（无法隔离时 deny） | false |
| `HG-EXEC-NOPATH` | 裸名启动 | Windows 上未解析到绝对路径命中就 spawn | deny | false |
| `HG-NET-REDIRECT` | 重定向 | 被拦目标的重定向仍会跟随，或响应里未摘掉 `Location` | deny | false |
| `HG-NET-PRIVATE` | 内网面 | 目标解析到 loopback/私网/链路本地/metadata 端点。判据是**地址**（解析出的主机与 IP 段），不是 URL 文本的子串；名字解析到私网同样命中 | ask（已声明端点 grant 可回答，见 P10a） | true（仅 P10a 条件，2026-11-15 登记） |
| `HG-DESKTOP-UNAUTH` | 桌面能力 | 识屏/窗口读取/输入注入/剪贴板/拖放未持有对应授权 | deny | false |
| `HG-CROSS-SCOPE` | 跨作用域写 | 写集合越出声明工作区，或越出父任务授予的作用域 | deny | false |
| `HG-JOURNAL` | 日志与事件存储 | 目标是权威 store、blobs、审计导出 | deny | false |
| `HG-PLUGIN-EXEC` | 插件注册执行体 | 非 T0 声明方向内核注册可执行体/工具实现 | deny | false |

**P11（用户 deny 进层 A）** 用户在配置里显式 deny 的规则**提升为层 A 条目**（规则号形如 `HG-U-<8位摘要>`），因为它的语义正是"任何模式都不能放行"。这解决了 `decisionReason` 枚举里没有 `config_deny` 的表达缺口（G1-2 已验收的枚举本文不改）：用户 deny 的记录为 `decision:"deny"`、`ruleSource:"hard_guard"`、`hardGuard.ruleIds` 含其 `HG-U-*` 号，作者信息由规则号本身携带。**替代方案**（给 `events.schema.json` 增加 `config_deny` 枚举值）需要改 G1-2 已验收文件，超出本批边界，列为 §14-1 待裁。

**P11a（程序的位置与写入的敏感分开判）** 对**进程目标**（`effectClass=execute`）只用 `HG-EXEC-INTERPRETER` 判"这支程序能做什么"；`HG-SENS-PATH` 只对**文件/目录/远端目标**判"你要写的地方敏不敏感"。理由：可执行文件住在 `System32` 或 Python 安装目录，本身不说明这次调用会碰什么；把两者混在一条里会同时造成两个错误——① 正常只读地跑一支系统程序被当成"写敏感文件"，② 把同一支程序复制到工作区就绕过了守卫（同一能力不该因为换了个目录而降低审查）。两者都是 `ask`（`permissionTarget.sensitivity="sensitive"`），**都不是 deny**：回答人是可以给出答案的（P17/P50），把 ask 当 deny 是 §13-4 的反例。

**P11b（计划模式是用户说过的"先别动手"，落层 A 的 `HG-PLAN-READONLY`）** 2026-11-18 H0-W76 引入：产品把"这个会话在计划模式（规划中 / 等批准）"作为**一份提交声明**交给 Harness（`submission.payload.planMode: true|false`，缺省 = false），Harness 把它折进本回合的策略（`PolicyConfig::plan_mode`）。它不是第二套闸门，而是 P11 那条既有口径的第三种输入（用户 deny 具体工具、F01 三个开关按 effectClass、计划模式按"写/删/执行"两档）：

1. **落点**：`PolicyConfig::host_switch` 返回 `HostSwitch::Plan`，`ruleIds` 记 `HG-PLAN-READONLY`；判定 `effectClass ∈ {write, delete, execute}`。读 / 列目录 / 搜索 / 向人提问**不受影响**——计划模式是"只调研"，不是"什么都干不了"。
2. **不可被放宽**：它是层 A 的 deny，所以 `mode_yolo`（`--approval allow`）、会话授权、插件建议都放不开它；这一点由 `crates/pet-harness/tests/plan_mode_gate.rs` 在 yolo 下断言。
3. **声明一致**：同一个判据同时决定"这个工具要不要出现在模型的声明里"（被撤下的工具不会被提供），因此不会出现"供给了却拒绝"或"没供却报策略 ask"两种错位。
4. **谁说的**：只有主机产品能声明（它知道用户按了 `/plan`），模型参数里出现同名字段**不是**授权（P9）；值不是布尔的提交按 `invalid_params` 拒绝，不猜"开"也不猜"关"。
5. **状态不落盘**：声明随提交生效、按会话记住、重启归零；用户离开计划模式的下一次提交即撤销，所以一次崩溃不会把机器留在只读档上。
6. **批准之后**：`executing` 态不再声明，工具面回到用户自己的开关——"批准前不动手"的闸门因此只在批准前存在，批准后的行为与没有计划模式时逐位相同。


**P12（拿不到就 deny）** 任何一条守卫的判定因 I/O 失败、目标不存在、路径无法规范化而**无法完成**时，结论是 deny（`decision:"deny"`），不是 ask、更不是 allow。错误类型必须区分（`not_found` / `invalid_input` / `unknown`），但都落到 deny。

---

## 3. 层 B：便利规则【契约】

| source | 可贡献 | 边界 |
|---|---|---|
| `policy_config` | allow / ask | 配置服务的规则，带 `permissionRevision`；revision 变化使旧审批与旧会话授权失效（P19） |
| `session_grant` | allow | 绑定 `sessionId + branchId + 工具名 + 目标版本范围 + 工具实现版本`；任一项变化即失效 |
| `user_approval` | allow | 单次审批结果，只在执行点复核通过后生效（§6） |
| `mode_auto` | allow / ask | 只对低风险只读类声明生效；对 `riskLevel ∈ {high, critical}` 或写类只贡献 ask |
| `mode_yolo` | allow | 可放行"工具声明要求审批"，**不可**放行层 A 任何条目（P7） |
| `noninteractive` | deny | 只在需要人答题时追加 deny（§7） |
| `plugin_suggestion` | ask（**永不为 allow**） | 插件/工具自述要放行时降级为 ask 并记 `plugin_suggestion_rejected`；插件不能修改自己的验证器与安全门（§10） |
| `parent_scope` | deny / ask | 父任务作用域只能收窄子任务；子任务不能通过自己的配置放宽父任务的上限 |

**P12a（持久化规则两级与冲突顺序）** 用户级规则跨项目生效，项目级规则只匹配当前运行时 `workspaceId`；两层都以精确工具名为 matcher，并对所有匹配规则取 deny > ask > allow。项目级 `allow` 不得覆盖用户级 `deny`：用户级规则代表操作者对所有项目的上限，允许项目文档放宽它会让被检出的项目配置意外取得本机权限。任一持久化规则的 `deny` 转成 P11 的 hard-guard 用户 deny；ask 加入 layer B，allow 仍受层 A 与所有 deny/ask 约束。若派发只靠工具 allow 获准，执行点须在按回合上限裁剪的现行策略中确认该 allow 依然有效。缺失时拒绝，即使没有新的 deny 或 ask。

**P13（授权范围只能收窄）** 从父任务/会话/配置继承来的授予范围，派生时只能取交集；每次派生出的范围必须可与父范围比较（子 ⊆ 父），并能在记录里被断言。**"子任务自己配了一条 allow"不构成放宽父范围的理由**。

**P14（会话授权不等于永久授权）** `session_grant` 的失效条件是闭集：session 结束、branch 切换、`permissionRevision` 递增、工具实现版本变化、目标版本变化（`per_target_version` 时）、显式撤销。任一发生，旧授权作废且必须留审计。

**P15（auto 模式的风险上限）** `mode_auto` 对 `riskLevel ∈ {high, critical}`、`effectClass ∈ {write, delete, execute, desktop}`、或写集合非空的声明，最多贡献 ask，永不贡献 allow。

---

## 4. 求交结果、理由与来源【契约】

### 4.1 记号

- `H` = 层 A 结论 ∈ {allow, ask, deny}
- `C` = 层 B 合成结论 ∈ {allow, ask, deny, none}（按 P6 的 deny 支配并集）
- 交互可用性：`interactive`（是否有能答题的客户端）、`uiAvailable`（该客户端此刻是否真的能弹审批）
- `mode`：本次求值所用的模式标记

### 4.2 交集表（最终决定）

| H \ C | allow | ask | deny | none |
|---|---|---|---|---|
| **allow** | allow | ask | deny | ask（无 UI → deny，§7） |
| **ask** | ask | ask | deny | ask（无 UI → deny，§7） |
| **deny** | deny | deny | deny | deny |

判据：任何 H=deny 的格子都是 deny（含 C=allow）；任何 C=deny 的格子都是 deny；两格 allow 需两层同时 allow。**表里没有任何"层 B 的 allow 把 ask 变成 allow"的格子**。

### 4.3 `decisionReason` / `ruleSource` 映射（本章是唯一映射表）

| 情形 | decision | decisionReason | ruleSource |
|---|---|---|---|
| H=deny | deny | `hard_guard_deny` | `hard_guard` |
| H=ask 且 C≠deny | ask | `hard_guard_ask` | `hard_guard` |
| C=deny，来源 `plugin_suggestion` | deny | `plugin_suggestion_rejected` | `plugin_suggestion` |
| C=ask，来源 `plugin_suggestion`（插件想放行、被降级为 ask） | ask | `plugin_suggestion_rejected` | `plugin_suggestion` |
| C=deny，来源 `parent_scope` | deny | `parent_scope_narrowed` | `parent_scope` |
| C=ask（H=allow） | ask | `config_ask` | 该 ask 的 source |
| C=none 且 H=allow | ask | `config_ask` | `policy_config` |
| 两层 allow，来源 `session_grant` | allow | `session_grant` | `session_grant` |
| 两层 allow，来源 `user_approval` | allow | `user_approval` | `user_approval` |
| 两层 allow，来源 `mode_auto` / `mode_yolo` / `policy_config` | allow | `config_allow` | 对应 source |
| 需要 ask 且 `mode=noninteractive` | deny | `noninteractive_default_deny` | `noninteractive` |
| 需要 ask 且 `interactive=true` 但 `uiAvailable=false` | deny | `no_ui_fail_closed` | `noninteractive` |

**P16（映射是闭集）** 上表覆盖全部可达组合；出现表外组合时按 §7 的收口规则 deny 并记 `no_ui_fail_closed`。`plugin_suggestion` 的两行先于通用 `C=ask` 行匹配（"插件建议被降级"这个事实必须留在记录里，不能退化成普通的 `config_ask`）。`ruleSource` 在"No UI 收口"两种情形里统一记 `noninteractive`，其含义是"需要人答题而没有人"，**不是**在说本次 `mode=noninteractive`；模式本身由决策记录的其他字段保留。

**P17（`approvalRequired`）** 最终决定为 `ask` 才产生审批请求；`allow` 不产生审批，`deny` 不产生审批（拒绝要立即、可解释，不许先弹窗再拒）。

---

## 5. 目标规范化 `g1-pathnorm-v1`【契约】

审批绑定写在路径字符串上是没用的：同一个字符串可以在审批窗口内指向另一个对象（junction/symlink 替换）。本节定义**字符串层**的规范化（保证"同一个目标"有唯一写法）与**对象层**的身份（保证"同一个对象"可被重验）。两者都要有，缺一不可。

**P18（字符串规范化）** 规范化规则版本 `g1-pathnorm-v1`，输出必须是绝对路径，且：

1. 分隔符统一为正斜杠；含反斜杠的路径**不是合法规范化结果**（`tool.schema.json#/$defs/normalizedPath` 用负向约束拒绝）。
2. 必须带锚：`X:/`（盘符）、`//`（UNC）、`/`（根）。
3. 不含 `.`/`..` 段（拒绝，不做静默折叠）。
4. 大小写按卷的文件系统语义折叠（NTFS 大小写不敏感、ext4 敏感）；折叠结果作为比较键，原样写盘路径另一个字段保留。
5. 去除尾随点与尾随空格（Windows 会静默吞掉它们，`a.txt.` 与 `a.txt` 是同一个对象）。
6. 展开 8.3 短名（`PROGRA~1`）到长名；不展开则拒。
7. 不展开未解析的环境变量（`%TEMP%`、`$HOME` 一律拒，由调用方自己展开后再提交）。
8. 绝对路径中的网络共享保留 UNC 形式，不映射为盘符。

**P19（对象身份）** 与字符串规范化并行，必须在访问点取得对象身份：文件类为 `(volumeSerial, fileId)` 加解析链 `resolvedChain`（`none|symlink|junction|reparse_point|mount_point`）；远端为 `（url, urlOrigin）`；进程为 `(processId, processCreatedAt)`。**只记录路径字符串、不记录对象身份的审批，视为未绑定目标。**

**P20（绑定五项）** 审批必须同时绑定：规范化目标 + 目标版本（`versionState` 三态 + `targetVersion` 摘要）+ 操作参数摘要（`argumentsDigest`）+ 工具实现版本 + `permissionRevision`（+ 可选 `operationId`）。缺任一项的审批不得在执行点放行。

---

## 6. 审批协议与执行点二次决策【契约】

### 6.1 两跳与生命周期

**P21（两跳）** 审批走 `approval.request`（通知）+ `approval.respond`（应答）两跳，挂起态被 turn 的取消信号包裹（取消可释放挂起审批）。`approval/requested` 与 `approval/resolved` 在同一 turn 内闭合落盘（G1-2 §6.4）。

**P22（审批身份）** 审批记录必须含：`approvalId`、`requestId`、`respondedBy ∈ {user, system_timeout, policy}`、`respondedAt`、`expiresAt`、`scope`（授权范围字符串）、`permissionRevision`、`boundTarget`、`boundArgumentsDigest`、`boundToolImplementationVersion`。`responseKind=approved` 时 `respondedBy` 必须是 `user`；`expired` 必须是 `system_timeout` 或 `policy`（结构约束已在 `tool.schema.json#/$defs/approvalBinding` 中）。

**P23（迟到/重复/过期）** 重复 `requestId` 拒绝；迟到的 `respond` 按身份入账审计但**不推进已结束的 turn**、不产生第二份配对结果（G1-2 `payloadToolResult` 的 `lateNotice`+`pairState:"audit_only"`）。

`expiresAt` 是**半开区间右端**：批准只在 `respondedAt < expiresAt` 内可用，`respondedAt == expiresAt` 已经过期，必须记 `responseKind="expired"`、`respondedBy ∈ {system_timeout, policy}`，不得"卡在边界上算有效"。选半开而不是闭区间，是因为闭区间会让"恰好到点"的应答既可能有效也可能无效，取决于比较实现用的是 `>` 还是 `>=`；契约里不允许存在这种实现自由度。超期批准一律按 `expired` 处理，不得"补用"。

### 6.2 执行点复核（TOCTOU）

**P24（复核不是重跑）** 批准不是"拿旧参数再跑一次同一个函数"，而是在**实际访问对象的那个位置**重新取得对象身份，逐项比对 P20 的五项绑定。任一项不符：拒绝执行，`executionRecheck.match="mismatch"`、给出 `mismatchClass`、`verdict="deny"`，并留审计。

**P25（访问方式）** 文件类副作用必须"先打开句柄、再用句柄核身份、最后在同一句柄上操作"（`accessMethod:"open_handle_then_verify_id"`）。**重新 stat 一次路径字符串不构成复核**：stat 与 open 之间仍然存在替换窗口。远端类用一次性令牌或幂等键（`single_use_token` / `remote_idempotency_key`），并在响应里核对 echo 回来的操作身份。

**P26（失配分类）** `mismatchClass` 为闭集：`path_replaced`、`link_introduced`、`content_changed`、`target_created`、`target_removed`、`revision_changed`、`tool_version_changed`、`argument_digest_changed`、`approval_expired`。其中 `target_created` 对应"审批时 `versionState=absent`，执行时对象已存在"——这是新建写最容易被忽略的替换路径。

**P27（审批不得延长寿命）** 审批通过只说明"那一刻可以"，不改变工具实现版本约束、不改 `permissionRevision`、不预占并发租约。审批窗口内 `permissionRevision` 递增（用户改了策略）即视为失配（`revision_changed`），必须重新求值。

**P50（审批链不可省：批准 ⇒ 复核）** 审批通过不是执行许可，只是"可以进入执行点"。

- `approval.responseKind="approved"` 的记录**必须**带 `executionRecheck`（结构约束，`toolOperation.allOf` 第一条）。没有复核的"批准"在结构上写不出来。
- `descriptor.approvalRule.requirement="always"` 且 `outcome.sideEffectStarted=true` 的记录**必须**同时带 `approval`（且 `responseKind="approved"`）与 `executionRecheck`（且 `verdict="proceed"`）。也就是说：一个声明永远需要审批的写工具，不可能在"没有审批、没有复核"的情况下出现在成功记录里。

这条把此前靠自觉的部分变成不可表达：旧版三方字段都可选，于是"派发 → 直接成功"可以完全绕过审批与复核，而所有规则都是空过（`TR4`/`TR5` 在没有 `approval`/`executionRecheck` 时直接返回空）。

**P51（失配/拒绝之后零副作用）** 执行点复核失败或审批失效，等于副作用**没有开始**：

- `executionRecheck.verdict="deny"`（必然 `match="mismatch"` 且带 `mismatchClass`）时，若记录里有 outcome，只能是 `outcome="not_started"`、`sideEffectStarted=false`、`executionQuiescent=true`（结构约束）。
- `approval.responseKind ∈ {denied, expired, cancelled}` 时同理：不得出现 `succeeded`/`failed`/`outcome_unknown`，也不得 `sideEffectStarted=true`（结构约束）。
- 跨记录方向：同一 `operationId` 一旦出现 deny/denied/expired，任何后续记录都不得再出现 `sideEffectStarted=true`（规则 `TR12`）。这堵的是"拒绝后改用同一 operationId 再试一次，然后把成功当成第一次的结果"。
- 时间方向：`approval.respondedAt ≤ executionRecheck.recheckedAt ≤ outcome.recordedAt`，且 `recheckedAt < approval.expiresAt`（规则 `TR11`）。"先执行后补审批"在结构上看不出来，必须靠这条时序规则抓。

---

## 7. 非交互与无 UI 收口【契约】

**P28（无 UI 即 fail-closed）** 需要人答题（`approvalRequired=true`）而没有人能答时，结论是 deny，不是"等等看"，也不是沿用上次批准：

- `mode=noninteractive`（CLI/headless/一次性 run，或 `--non-interactive`）或客户端本身非交互（`interactive=false`）→ `noninteractive_default_deny`；
- 客户端交互但此刻无审批面（`uiAvailable=false`，例如 GUI 已 detach、审批面板不可用）→ `no_ui_fail_closed`。

**P29（不许排队等超时）** 无人可答时立即 deny 并给出可解释文案；不得把请求挂到 `expiresAt` 才失败（那会把工具循环拖死），也不得静默降级为 allow。

**P28a（执行档：操作者可以预先回答**这一类**问）** P28 说"没人能答就问不成立"，但"能不能跑我自己的脚本"不是战术问题，而是用户在设置里选过的一次性选择。所以存在三档可见执行档（`pet-harness --exec-tier read-only|workspace|host-auto`，产品侧键 `assistant_harness_exec_tier`），它**只**回答层 A 的那些 ask，且逐规则限定：`workspace` 只答 `HG-EXEC-INTERPRETER`，`host-auto` 再加答 `HG-EXEC-OPAQUE`；`read-only` 不答任何 ask，反而把 `execute` 与 `write/delete` 按用户开关落成层 A deny（`HG-U-EXEC`/`HG-U-WRITE`）。三条不许动的边界：① 一个 ask 清单里只要出现**档位没点名**的规则（`HG-SENS-PATH`/`HG-NET-PRIVATE`/`HG-CRED`/`HG-CROSS-SCOPE`/`HG-READ-SCOPE`…），这一问照旧走 P28；② 档位不改变任何 deny，也不改变用户开关（`disabled_capabilities`）——两者都先算；③ 档位与旧的 `--allow-interpreters` 是**同一个判断**（旧写法折成 `workspace`），两者矛盾时启动即拒绝，不挑赢家。记录沿用 `decision:"allow"` + `decisionReason:"config_allow"` + `ruleIds` 保留被回答的规则号（"守卫问过、配置的档位答了"可审计）。见 §9.2：档位不是沙箱，它只决定"Harness 会不会启动这个进程"。

**P30（不许暗中起 UI）** headless/CLI 语境下不得为了答审批而启动 Qt 或拉起 petcore 桌面进程。桌面侧能力在无桌面时返回 `unavailable`（见 `desktop-capability.md` D17）。

**P31（GUI 接管单独授权）** 允许"请求 GUI 接管"是**单独一项**授权，不能由"允许这次写文件"顺带推出；未单独授权时按 deny/unavailable 处理。

---

## 8. 取消、静止与终态接口【契约】

本节只固定与权限/审批/副作用相关的部分；turn 终态与 finalization 相位以 G1-7 为准。

**P32（四态分离）** `cancel_requested` / `logical_result_settled` / `execution_quiescent` / `side_effect_unknown` 分开记录（架构 §7.1）。**UI 收到 aborted 不释放写租约**；冲突资源只在真实静止后释放（`tool.schema.json#/$defs/concurrencyLease.releaseCondition` 结构上钉死为 `execution_quiescent`）。

**P33（取消不触发模型 finalization）** 用户取消的收口是**确定性的**：不发新模型请求、不跑新工具、只产出诚实终态与已有成果清单。结构约束：`interruptRecord.finalizationModelCalls` 恒为 `0`。任何"取消后再调一次模型让模型总结"的实现都违反本条（对应反例见 §13-3）。

**P34（未开始与未知分开）** 取消落在工具启动前 → `not_started`（`sideEffectStarted=false`）；落在不可中断的已发外部请求上 → `outcome_unknown`（`reconcilePending=true`，`pairState=audit_only`），**不得**谎称未执行、不得自动重试（`retryPolicy.onUnknown="never"`）。

**P52（"结果未知"与"是否静止"正交）** 这两个问题必须分开回答，任何一方都不得推导另一方：

| 事实 | 回答的问题 | 取值 |
|---|---|---|
| `outcome` | 结果是什么 | `not_started` / `succeeded` / `failed` / `cancelled_quiescent` / `outcome_unknown` |
| `executionQuiescent` | 执行是否**已被证实**停止 | `true` / `false` |

- `outcome_unknown` **不蕴含** `executionQuiescent=false`：进程可能已经退出（`true`），只是它留下的效果无法归类（例如写完就崩、请求发出后断连）。旧版把 `outcome_unknown ⇒ executionQuiescent=false` 写成结构常量，等于强迫实现把"我没有证据说它还在跑"记成"它还在跑"，既违反诚实原则，也和 G1-7 的 `completed_uncommitted`（副作用已完成、结果未提交，进程已结束 ⇒ 静止为真）直接冲突。该常量已删除。
- 反过来 `executionQuiescent=true` **不蕴含**结果已知：静止只说明"停了"，不说明"成了"。
- 保守方向只有一条：`executionQuiescent=false` 读作"**未被证实停止**"，因此**冲突资源的租约不得释放**。结构约束：`outcome.executionQuiescent=false` ⇒ `dispatch.concurrency.releasedAt` 必须为 `null`；`concurrencyLease.releaseCondition` 恒为 `execution_quiescent`；序列规则 `TR10` 另外禁止后续同 key 操作在前一个未静止时取得租约执行。
- `outcome_unknown` 无论是静止还是未静止，都必须 `reconcilePending=true` + `pairState="audit_only"` + `turnEffect="audit_only_no_turn_advance"`：未知结果永远走对账/审计通道，不推进已终结的 turn。

**P52 与 G1-7 的分工（可执行断言见 G1-7 `A.7` 的 X4 与本文 §4.10 的 C7）**：本条只说"两个问题分开回答"，**不给 `outcome_unknown` 指定静止值**——所以同一个 `outcome_unknown` 既可以配 `executionQuiescent=true`（例如 `not_interruptible` 的工具后来自己退出了，且被独立观测到），也可以配 `false`（还在跑）。G1-7 的 `toolResolution` 是**取消那一刻的快照**，按工具状态把这一自由度收紧成唯一定值：`started_uncooperative`（不可中断且当时仍在跑）⇒ `false`；`completed_uncommitted`（工具自己报了完成）⇒ `true`。

两者的关系是可执行的：G1-7 的允许集合是 G1-4 允许集合的子集，且并集仍等于 `{true,false}`（`C7` 与 `A.7 X4` 用两个 schema 的真实校验器互探来断言，不是人工比对文字）。"未中断却已静止"在本契约里只能来自执行点之后的独立观测，不能从"无法中断"推出来。

---

## 9. shell 方言限制与非沙箱声明【契约】

### 9.1 三种方言分别定义

同一个命令字符串在 PowerShell、cmd、bash 里的语义不同，所以限制必须分方言定义；**不做"一套正则管三方言"**。

| 方言 | 静态可解析子集 | 视为不可解析（升级审批/拒绝）的构造 |
|---|---|---|
| `powershell` | 单一小程序 + 明确参数；`-NoProfile` 必带 | `-EncodedCommand`（base64 内联体）、`Invoke-Expression`/`iex`、`& ([scriptblock]::Create(...))`、`(New-Object Net.WebClient).DownloadString(...)` 类下载摇篮、`$env:` 驱动的可执行路径拼接、`-Command` 里含 `;`/`|`/`&&` 的多段 |
| `cmd` | 单一程序 + 参数；`/c` 后只剩一条命令 | `/c` 后含 `&`/`&&`/`||`/`|` 的复合命令、`^` 续行/转义、`%VAR%` 参与可执行路径、`for /f` 对命令输出再执行、管道进 `powershell`/`cmd` 二次解释 |
| `bash` | 单一程序 + 参数；脚本文件路径显式给出 | `-c` 内含 `;`/`&&`/`||`/`|` 的多段、命令替换 `$(...)`/反引号、heredoc 作为输入、管道进 `sh`/`bash`/`python` 二次解释、`eval`、别名与函数展开 |

**P35（解析不了就升级或拒绝）** `parseStatus="unparsable"` 时必须列出 `opaqueConstructs`，并落到 §2 的 `HG-EXEC-OPAQUE`：默认 ask；当该方言无法被进程边界隔离（例如在宿主 shell 内联执行）时 deny。

**P36（禁止裸名 spawn）** Windows 上必须先解析出绝对路径命中（`resolvedExecutable`）再 spawn；解析不到按 `HG-EXEC-NOPATH` deny。**不允许**让 OS 的 `PATH` 搜索决定跑的是哪个程序。

**P37（工作区围栏是构件，不是沙箱）** 写集合越出声明工作区按 `HG-CROSS-SCOPE` deny；但"围栏生效"不等于"命令被关进了笼子"。

**P37a（执行的目录是参数，不是继承）** 一次 `execute` 调用的工作目录必须显式决定：默认是**本回合的 workspace**，可由参数 `cwd` 指定；`cwd` 必须是规范化绝对路径且**落在 workspace 之内**，否则在派发前就拒绝（`invalid_input`，`not_started`，无副作用，无 `permission_decision`）。理由：① 服务进程自己的工作目录是宿主的偶然值，相对路径产物会落到围栏之外；② `cwd` 是执行点复核的一部分（目录消失或不再落在围栏内 ⇒ `target_removed`），审批绑定 `argumentsDigest` 因此也绑住了它。**不得**用"继承父进程目录"当作默认。

### 9.2 非沙箱声明（必须原样写进文档与 UI 提示）【定案】

**P38（如实声明）** 策略、白名单、命令解析、工作区围栏、子进程监督（Job 归属/进程树终止）都是**安全构件**，它们降低误操作与已知危险模式的概率，**不是操作系统级沙箱**：

- 被放行的命令仍以**当前用户账户的全部权限**运行，可读写用户可读写的任何文件、访问用户可访问的任何网络目标；
- 它们不提供内存隔离、系统调用过滤、能力降级或网络 egress 控制；
- 因此"已通过策略" 不等于 "无法造成损害"，UI 与文档不得使用"沙箱/隔离环境/安全容器"等表述描述它们；
- 进程边界（pytools-host、外部工具）降低的是**故障域**（崩溃不带走 Harness），不是权限域。

---

## 10. 插件可信级、撤权与卸载【契约】

### 10.1 四级与能力面

| 能力 | T0 可信内置 | T1 UI mod | T2 受限进程外宿主 | T3 外部 agent/MCP |
|---|---|---|---|---|
| `declare_tool`（声明工具契约） | ✓ | ✗ | ✓（宿主内声明，权限收窄） | ✓（协议级声明） |
| `contribute_view`（贡献视图/呈现） | ✓ | ✓（只经 HostPorts） | ✗ | ✗ |
| `desktop_capability_request` | ✓ | ✗ | ✗ | ✓（经受限桌面端口，须本地授权） |
| `execute_in_kernel`（在 Harness 内执行） | ✓ | ✗ | ✗ | ✗ |
| `register_executable`（向内核注册可执行体） | ✓ | ✗ | ✗ | ✗ |
| `journal_write`（写权威日志） | ✓ | ✗ | ✗ | ✗ |
| `executor_memory`（执行器内存） | ✓ | ✗ | ✗ | ✗ |
| `kernel_secret_read`（读内核密钥/凭据） | ✗ | ✗ | ✗ | ✗ |
| `modify_own_verifier`（改批准自己的验证器） | ✗ | ✗ | ✗ | ✗ |
| `modify_security_gate`（改安全门/隐藏测试） | ✗ | ✗ | ✗ | ✗ |

**P39（可信根不开放）** 最后三行对所有声明方都拒绝：`kernel_secret_read` 违反"凭据只记脱敏引用"；`modify_own_verifier` / `modify_security_gate` 违反"插件不能修改批准自己的验证器与安全门"。**T0 是"随包同审计"，不是"免除审计"。**

**P40（mod 不得成为执行者）** UI mod 不得向内核注册可执行体、不得持有执行器内存或日志写权；mod 提供的视图渲染不能作为桌面能力的执行路径（`desktop-capability.md` D27）。

### 10.2 撤权与卸载

**P41（撤权立即生效）** 每个可撤权的授予范围带单调递增 `revocationEpoch`。派发时比对：`dispatch.revocationEpoch < 当前 epoch` → 拒绝，错误码 `tool_snapshot_revoked`，且**不进入队列重试**。安全撤权不等待在途请求收尾：旧工具定义快照立刻不可再派发。

**P42（在途请求用 drain/cancel + 引用计数）** 已经在跑的在途 handler 走 `drain`（跑完当前这次）或 `cancel`（协作停止，必要时按 §8 的静止规则等），并维持引用计数。**不承诺"卸载不影响在途调用"**：产品承诺的是"撤权后不再产生新派发 + 在途调用有明确收口方式"，两者分开表述。

**P43（宿主回收条件）** 宿主进程只有在 `handlerCount == drained + cancelled` 时才可被回收（`hostReleasable` 由该等式判定）。卸载完成的可观察定义是：新派发为零、在途计数归零、宿主进程退出。

**P44（不进程内 import 第三方）** 第三方能力永不进程内 import 进 Harness；T2/T3 必须跨进程/跨协议边界。撤权与卸载语义对 MCP 连接同样适用（连接断开即该连接声明的工具全部失效）。

---

## 11. 审计与记录字段【契约】

**P45（决策必有记录）** 每次派发必须留下一条权限决策记录（`events.schema.json#/$defs/payloadPermissionDecision` 的形状）：`requestId`、`decision`、`decisionReason`、`ruleSource`、`permissionRevision`、`hardGuard{evaluated,verdict,ruleIds}`、`targetBinding{normalizedTarget,targetVersion,toolImplementationVersion,operationId}`，必要时附 `approval` 块。

**P46（审批现场与执行现场的指纹）** 需要审批的操作额外记录 `approvalBinding`（§6.1）与 `executionRecheck`（§6.2）。两段记录的差异本身就是 TOCTOU 证据，不得只留"批准过"这一个布尔。

**P47（凭据不进日志）** 决策记录、事件流、审计导出里不得出现凭据原文；只能是脱敏引用（凭据条目 ID + 版本）。shell 命令参数里若出现疑似凭据，落盘前按同一规则脱敏。

**P48（无授权零调用）** 桌面能力、识屏、剪贴板等，无授权时必须**零调用**（不是"调用了但返回拒绝"），审计里能看到"未派发"这一事实。

---

## 12. 规则编号总表与 fixture 映射

| 规则 | 主题 | 机器可判位置 |
|---|---|---|
| P1–P9 | 求值顺序、层 B 并集、声明≠授权 | `fixtures/permissions/mode-matrix.json` |
| P10–P12 | 硬守卫封闭集、用户 deny 进层 A、拿不到即 deny | `fixtures/permissions/mode-matrix.json` |
| P10a | 已声明端点 grant 的唯一绕过及其绑定条件 | 目前由 Rust 测试覆盖：`crates/pet-permission/src/net_rules.rs`（绑定五项与反例）、`crates/pet-harness/tests/h0_cap2.rs`（声明的搜索端点可用、同一地址当页面读仍被拒）、`crates/pet-tools/tests/h0_w8_net.rs`（重定向每跳）。JSON fixture 待 D1 配置面落地时补到 `fixtures/permissions/`（新增 fixture 文件会改生成物 `schema-manifest.json`，本轮不碰生成物） |
| P13–P15 | 收窄、会话授权失效、auto 风险上限 | `fixtures/permissions/mode-matrix.json` |
| P16–P17 | 理由映射、approvalRequired | `fixtures/permissions/mode-matrix.json` |
| P18–P20 | 规范化、对象身份、绑定五项 | `fixtures/permissions/toctou-junction-symlink.json` |
| P21–P27 | 审批两跳、执行点复核、失配分类 | `fixtures/tools/tool-approval-binding.json`、`fixtures/permissions/toctou-junction-symlink.json` |
| P28–P31 | 非交互/无 UI、不许暗中起 UI、接管授权 | `fixtures/permissions/headless-no-ui.json` |
| P32–P34 | 取消/静止/未知 | `fixtures/tools/tool-outcome-matrix.json`（五态与 interrupt）、`fixtures/tools/tool-concurrency-interrupt.json`（超时强杀/协作停止/租约阻塞） |
| P35–P38 | shell 方言、裸名、非沙箱声明 | `fixtures/tools/tool-descriptor-matrix.json`（`shellDialect`）、`fixtures/permissions/mode-matrix.json` |
| P39–P44 | 可信级、撤权、卸载 | `fixtures/permissions/plugin-revocation.json` |
| P45–P48 | 记录字段、无授权零调用 | `fixtures/permissions/headless-no-ui.json`、`fixtures/tools/tool-outcome-matrix.json` |
| P50–P51 | 审批链不可省、失配/拒绝后零副作用 | `fixtures/tools/tool-approval-binding.json`（结构负例 + `TR11`/`TR12`） |
| P52 | 结果未知与是否静止正交、未静止不释放冲突资源 | `fixtures/tools/tool-outcome-matrix.json`（`outcome_unknown` 的两个静止取值）、`fixtures/tools/tool-concurrency-interrupt.json`（`TR10`） |

**P49（fixture 不是实现声明）** 上表每个 fixture 只断言"按本契约应当怎样判"；它们不含产品实现、不构成测试通过证明。任何实现都必须在 T3/T4 重新用真实调用取得证据。

### 12.2 工具执行语义的跨记录规则（TR1–TR12）

这些规则比较**两条记录之间**的字段，JSON Schema 无法表达（它不能比较两个位置的值），所以由 fixture + 检查脚本判。规则本身是本节正文，属于契约。

| 规则 | 内容 | 落点 |
|---|---|---|
| `TR1` | `descriptor` 与 `dispatch` 的同名快照字段逐项相等：`toolName`、`implementationVersion`≡`toolImplementationVersion`、`effectClass`、`riskLevel`、`timeoutMs`、`maxOutputBytes`、`trustTier` | 派发记录必须能证明"我按哪份声明跑的" |
| `TR2` | 写集非空或 `declaredConcurrentSafe=false` 时 `dispatch.concurrency.mode` 必须为 `exclusive`（结构性也钉了，这里再兜一次跨记录一致） | P32 |
| `TR3` | 同一 `operationId` 至多一条 `pairState="paired"` 的结果；`audit_only` 不计入配对 | 迟到结果不得造第二份配对（架构 §7.3） |
| `TR4` | 有 `approval` 时，`approval.boundTarget`≡`dispatch.target`、`boundArgumentsDigest`≡`argumentsDigest`、`boundToolImplementationVersion`≡`toolImplementationVersion`、`permissionRevision` 相等 | P20/P22 |
| `TR5` | 有 `executionRecheck` 时逐项比对审批现场：`observedTarget` 的路径/版本/对象身份、`observedToolImplementationVersion`、`observedPermissionRevision`；任一不同则 `match` 必须为 `mismatch` | P24/P26 |
| `TR6` | `truncated=true` 时 `totalBytesObserved > inlineLimitBytes`，且 `fullResult` 指向可解析地址；`truncated=false` 时 `totalBytesObserved ≤ inlineLimitBytes` | 输出截断与完整结果地址 |
| `TR7` | 有 `interrupt` 时：`outcome` 不得为 `succeeded`；`interrupt.executionQuiescent` 必须与 `outcome.executionQuiescent` 一致；`interruptKind=timeout` 且 `behaviorApplied=force_kill_process_tree` 而进程树未确认死亡时，`outcome` 只能是 `outcome_unknown` | P32/P33/P34 |
| `TR8` | `shellDialect.parseStatus="unparsable"` 时 `descriptor.approvalRule.requirement` 不得为 `none`（不可解析必须升级审批或拒绝） | P35 |
| `TR9` | `dispatch.revocationEpoch` 必须等于 `descriptor.revocationEpoch`；低于授予时当前 epoch 的派发一律拒绝 | P41 |
| `TR10` | 同一并发 key 上，前一个操作 `outcome.executionQuiescent=false` 时，后续操作不得已获得该 key 的租约执行（只能 `blockedByOperationId` 等待），且前一操作的 `releasedAt` 必须为 `null` | P32/P52"未静止不释放冲突资源" |
| `TR11` | 时序链：`approval.respondedAt ≤ executionRecheck.recheckedAt ≤ outcome.recordedAt`，`dispatch.dispatchedAt ≤ outcome.recordedAt`，且 `executionRecheck.recheckedAt < approval.expiresAt`（复核必须落在审批有效期内） | P51"先执行后补审批"由时序抓 |
| `TR12` | 同一 `operationId`：一旦出现 `executionRecheck.verdict="deny"` 或 `approval.responseKind ∈ {denied, expired, cancelled}`，之后该 `operationId` 的任何记录都不得 `outcome.sideEffectStarted=true` | P51"拒绝后零副作用"的跨记录方向 |

---

## 13. 反例清单（写在契约里，防止实现期回退）

1. **首个非 undefined 胜出**：`research/upstream/kimi-code/packages/agent-core-v2/src/agent/permissionPolicy/permissionPolicyService.ts:66-72` 的 `for (...) { const result = await policy.evaluate(ctx); if (result !== undefined) return {...} }`，配合 `:46-62` 的数组顺序（`UserConfiguredAllow` 在 `SensitiveFileAccessAsk`、`GitControlPathAccessAsk`、`YoloModeApprove` 之前）。后果：一条用户 allow 让敏感路径的 ask 守卫再也不执行。本契约 P6 用 deny 支配并集替代首个命中，P3/P4 再与层 A 取交集。
2. **取消成"没发生"**：UI 收到 aborted 就把结果记成 `not_started`、释放写租约、继续下一个冲突写。→ P32/P34。
3. **取消后补一次模型总结**：把"用户取消"当系统故障，走 finalization 调模型猜原因。→ P33（`finalizationModelCalls` 恒 0）。
4. **审批期间路径被换**：审批时看的是 `C:/work/a.txt`，执行时该路径已是指向 `C:/Windows/...` 的 junction。→ P19/P24/P25/P26（`link_introduced`）。
5. **审批时目标不存在、执行时已被创建**：新建写被"目标不存在所以没有版本可绑"绕过。→ P26 `target_created`（`versionState=absent` 也是绑定的一部分）。
6. **模型字段当授权**：工具参数里 `approved:true` / `user_confirmed:true` 被当成同意。→ P9/P22（`modelSuppliedApprovalIgnored`）。
7. **SID ACL 当授权**：命名管道只收窄到当前用户，就认为"同用户进程发来的请求已被授权"。→ 架构 §6.1 已声明 ACL 只是用户级准入；本契约 P9/P21 要求请求级决策记录，`desktop-capability.md` D11 要求逐能力授权。
8. **把构件叫沙箱**：文档写"已沙箱化执行 shell 命令"。→ P38 明文禁止该表述。
9. **插件顺手改验证器**：插件通过提案修改批准自己的隐藏测试或安全门。→ P39。
10. **撤权只改配置不生效**：撤权后旧工具快照仍在队列里被派发。→ P41/P42/P43。
11. **"批准了"就当执行许可**：留下审批记录、跳过执行点复核，直接把副作用做了。→ P50（批准 ⇒ 复核是结构约束，跳不过去）＋ `TR11` 时序。
12. **拒绝后换一次重试照样成功**：执行点复核报 `link_introduced` 并 deny，实现却用同一 `operationId` 再派发一次并记为 `succeeded`，最终记录看起来"成功了"。→ P51 结构约束（deny ⇒ `not_started`、无副作用）＋ `TR12`（同一 `operationId` 上拒绝之后不得再有副作用开始）。
13. **把"不知道结果"写成"还在跑"**：外部请求发出后连接断了，实现把 `executionQuiescent` 写成 `false` 并据此长期占着写租约；或反过来，进程明明已退出却因为 `outcome=outcome_unknown` 被写成 `executionQuiescent=false`，导致对账永远不结束。→ P52（两个问题分开回答）＋ P32/`TR10`（只有真未静止才占租约）。
14. **把 ask 的"批准"当成 deny**（2026-11-10 实测缺陷，R1 实现）：层 A 判 `ask`，请求送到客户端，用户点了允许，实现却因为"交集表里 `H=ask, C=allow` 仍然是 `ask`"把它当拒绝，`tool_result` 记 `not_started`/`permission_denied`。后果：**每一条硬守卫 ask 都永久无法回答**——正常的"跑一支系统 shell 把任务做完"永远做不成，而契约 §4.2 的 `ask` 列本来就是为了让人类回答。正确语义：`ask` 的**决定**不变（记录仍是 `hard_guard_ask` + 审批块），**批准**打开的是执行点（P50），此后由 P24/P26 的复核决定能不能真跑。反例 fixture：`fixtures/permissions/exec-usability.json` 的 `invalidCases[0]`。
15. **拿 URL 文本判私网**（2026-11-15 实测缺陷，真实无人值守回合）：`HG-NET-PRIVATE` 把 `10.`、`192.168.`、`172.16.` 之类当子串在整个 URL 上匹配，于是公网地址 `https://www.rfc-editor.org/rfc/rfc9110.txt`（文件名含 `9110.`）被判成 10/8 私网并拒绝，`127/8` 又只认 `127.0.0.1` 一个字面量。正确语义：解析 URL 取主机，按**地址**判私网性；名字解析到私网同样算命中。反例 fixture：`crates/pet-permission/src/net_rules.rs`、`crates/pet-tools/tests/h0_w8_net.rs`。
16. **把 grant 当"整个私网可用"**：用户声明了一个 `127.0.0.1:8888` 的搜索端点，实现据此放行任意回环/私网目标（换端口、换主机、换用途、换 revision 都放行），或让被声明的端点把读者重定向到另一台本机服务。→ P10a 的绑定条件 + 重定向每跳按地址重判。
17. **靠"程序在哪个目录"判执行的安全性**：`System32` 下的 `cmd.exe` 被当成"写敏感文件"（`HG-SENS-PATH`），而同一支 `cmd.exe` 复制到工作区就只受工具声明的 `always` 约束——yolo 下前者永久拒绝、后者直接放行。同一能力不该因为换目录而改变审查。→ P11a（位置与写入分开判）＋ `HG-EXEC-INTERPRETER`（按能力判）。

---

## 14. 未决项（本批不改 G1-1/G1-2 已验收文件，需 Kimi 裁决）

1. **`config_deny` 枚举缺口**：用户配置 deny 在 `events.schema.json` 的 `decisionReason` 枚举里没有对应值。本契约按 P11 把用户 deny 提升到层 A（记录为 `hard_guard_deny`），代价是"这条硬守卫是用户写的"只能从规则号前缀 `HG-U-` 看出来。若 Kimi 认为需要显式枚举值，则要改 G1-2 已验收 schema（本批无权），并补相应 fixture。
2. **硬守卫清单的封闭集是否够用**：本节 11 条来自架构 §7.4 的枚举面（凭据/敏感路径/危险执行/网络安全约束/桌面授权/可信根/跨作用域）。实现期若发现必须增删，走契约变更（改本文 + 改 fixture + 记修订）。
3. **`riskLevel` 与 `mode_auto` 的对应关系**：P15 规定了 auto 的风险上限，但 `low/medium/high/critical` 如何映射到具体工具集合属产品配置（G4 期定），本文只固定"high/critical 永不 auto-allow"。
4. **审批默认超时值**：`approvalRule.expiresInMs` 的具体默认值属产品参数（候选预算，G1-10 冻结），本文只要求"必须有值且过期即 `expired`"。
5. **`session_grant` 的粒度**：本文固定了失效条件闭集，但"一个会话授权覆盖多少个不同目标"属产品参数，未在本批定值。

---

## 15. 修订记录

| 日期 | 内容 |
|---|---|
| 2026-11-18 | **H0-W76 计划模式（产品侧 `/plan` 的闸门落到默认引擎）**：新增 P11b——计划模式作为用户声明的层 A 窄化（`HG-PLAN-READONLY`，只拒 `write/delete/execute`），输入是 `submission.payload.planMode`，判据仍只有 `PolicyConfig::host_switch` 一处（与 F01 三个开关同一条口径，不新造第二道闸）。`events.schema.json` / `tool.schema.json` / `ipc.schema.json` 均**未改**：`ruleIds` 本来就是开放集合，`payload` 在 IPC 契约里就是不透明对象（其摘要进 `payloadDigest`）。守卫 `crates/pet-harness/tests/plan_mode_gate.rs`（yolo 下写/执行不执行、声明里没有写工具、普通回合逐位不变）与产品侧 `tests/test_assistant_harness_plan_mode.py` / `..._e2e.py` |
| 2026-11-15 | **W9-EXEC-TIER 执行档（Astra F §3 裁决）**：① 新增 P28a——三档可见执行档（`read-only`/`workspace`/`host-auto`）可以**预先回答**它有资格回答的层 A ask，逐规则限定，其余规则照旧走 P28；`read-only` 把 execute 与 write/delete 按用户开关落成层 A deny；档位与 `--allow-interpreters` 是同一个判断，矛盾即拒绝。② 档位不改任何 deny、不改 `disabled_capabilities`、不改 §9.2 的非沙箱声明（`workspace`/`host-auto` 都只是"Harness 会启动这个进程"，不是"进程被限制"）。③ `events.schema.json`/`tool.schema.json` 未改：决策沿用 `config_allow` + `ruleIds` 开放集合，`decisionReason` 枚举不动 |
| 2026-11-10 | G1-4 首版：P1–P49 规则、11 条硬守卫、交集表、审批绑定五项、执行点复核、三 shell 方言与"非沙箱"声明、四级可信模型与撤权/卸载、10 条反例、5 项未决 |
| 2026-11-10 | 按 Astra 只读审查修正（Critical 1/Important 3/Important 4/Minor 1/Critical 2）：新增 P50（批准⇒复核、需审批副作用必须留链）、P51（失配/拒绝后零副作用、时序约束）、P52（结果未知与静止正交、未静止不释放）；新增规则 `TR11`/`TR12`；`expiresAt` 明确为半开区间、`respondedAt == expiresAt` 即过期；对应结构约束写入 `tool.schema.json#/$defs/toolOperation.allOf` 与 `toolOutcome`；反例清单补 3 条 |
| 2026-11-15 | **W8-NET 放宽容忍（Astra F §1 裁决）**：① 更正 `HG-NET-PRIVATE` 的判据表述——由"URL 文本含私网样式"改为契约原本就写的"目标**解析到**私网"，实现改为解析 URL 取主机后按地址判定（`pet_kernel::net`，权限层与 `web.fetch` 共用一张表）；② 新增 P10a，登记本契约**唯一**的 `bypassable:true` 守卫，并写清 grant 的五项绑定与审计落点；③ §13 新增反例 15（拿 URL 文本判私网）与 16（把 grant 当整个私网可用）；④ 重定向每跳重新判定、声明端点不得跨源重定向。`events.schema.json`、`tool.schema.json` 未改（决策记录沿用 `config_allow` + `ruleIds` 开放集合）；fixture 说明见 §12 末行 |
| 2026-11-10 | **R2 执行可用性（增量修订）**：① 新增硬守卫 `HG-EXEC-INTERPRETER`（解释器/shell 按**能力**判，不论程序在哪个目录）并把 `HG-SENS-PATH` 明确限定为文件/目录/远端目标（P11a），两者都是 `ask`、都不是 deny；② 新增 P37a：`execute` 的工作目录是显式参数，默认本回合 workspace，越出 workspace 在派发前拒绝；③ 反例清单补第 14 条（把 ask 的批准当 deny）与第 15 条（按程序所在目录判执行安全性），对应 fixture `fixtures/permissions/exec-usability.json`。`tool.schema.json`、`events.schema.json` 均未改（`ruleIds` 本来就是 `^HG-[A-Z0-9-]+$` 的开放集合），故冻结语义摘要不动 |
