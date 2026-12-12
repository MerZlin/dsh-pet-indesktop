# Harness 接线待办

本表登记 2026-11-16 W17 独占稳树中明确延期的跨层工作，不改变现行授权或发布验收口径。来源：用户 W17 稳树工单；核实报告 `D:/dsh-pet-4.5/evidence/45/H0-W17-STABILIZE-2026-11-16.md`。

## W17-D6-MERGE：子任务产物进入父回合交付

- 来源：用户，2026-11-16；W17 静态核实。
- 状态：未接线；保留现行隔离副本，不能宣称产物已交付。
- 根因：`tasks/merge.rs::apply_merge` 只有测试调用；直接复制/删除，不走父回合权限、operation/journal、提交前摘要重验或父验证器。删除失败还被忽略，因此不能把算法单测通过当成生产写入许可。
- 下一步：增加父级 merge operation（与任务身份/版本绑定）；读取 settled 子结果和 source roots → 计划与冲突展示 → 父权限/实时撤权 → 提交前复核 live/source 摘要与路径围栏 → 逐项可审计写入及错误结算 → 父验证器 → 交付屏障。
- 阻塞：需要贯通 pet-loop、pet-tools、pet-harness 的提交/终态路径，成本超过本批局部消红；不得在 task.read、finish 或终态之后直接调用裸 apply_merge。
- 验收：真实父回合落地文件且父验证先于成功；冲突/源变更/越界/撤权/删除失败零假成功；父取消后零迟到写入。

## W17-D6-APPROVAL：child 复用父审批呈现面

- 来源：用户，2026-11-16；W17 静态核实。
- 状态：未接线；child 仍使用 RefusingBroker，需人工审批的调用 fail-closed。
- 根因：父 broker 按 TurnControl 注入，不在 ToolContext 中；TaskRunnerParts 是进程级共享快照，不能存某一父回合的 broker。RPC fanout 仅向同 session/branch 的订阅派发，child 使用独立身份，简单替换 broker 仍没有 audience。
- 下一步：以 parentTurnId 绑定短生命周期 child 审批路由；父连接得到 child 全身份审批，但 operation/request 仍属 child；RPC 显式校验父子授权关系及 responder 身份；父断连/取消/过期撤销 child pending；child 执行同步读取 live policy。
- 阻塞：父子身份归属、RPC 订阅/应答授权与并发父回合生命周期必须一起改，禁止重写 child 身份成父身份绕过 A2。
- 验收：真实 RPC 父端 allow/deny；其他 parent/child/request 无权应答且不消耗 pending；并发、撤权、取消、断连、过期全部 fail-closed；不形成 HarnessInner 引用环。

## RECALL-R1B：分支切换的 RPC 与真实请求接线（**已闭合 2026-11-23**）

- 来源：用户，2026-11-22；报告 `evidence/45/RECALL-R1B-REPORT.md`。
- 状态：**已接线**。`turn.recall` 是唯一入口：身份/所有权核对 → 运行中先走既有 `turn.cancel` → 等真实 `executionQuiescent`（窗口内证不出来答 `not_quiescent`，一条记录都不写）→ `record_branch_fork` → 返回新分支/切点/锚点与静止事实。契约（`ipc.schema.json` / `ipc-v1.md` / 语义基线）与 RPC 分发、harness 服务同源生成。
- 已验收：完成态、运行中取消后 fork、连续撤回（cut=0）、重复请求幂等、迟到旧终态、重启后读取、压缩后锚点、真实 loopback provider 上"新分支请求 = 锚点前历史 + 新输入"（`crates/pet-harness/tests/message_recall_rpc.rs`，12 条）。
- 遗留（不在本层）：产品侧草稿/附件回填、旧 Python 引擎对齐、UI 动作 = R2/R3。

## RECALL-R2-CONTRACT：undoPayload 的 targetFirstSequence 与 cut=0

- 来源：用户，2026-11-22（R1a 实施中发现的口径差）；`evidence/45/RECALL-R1A-REPORT.md` §6。
- 状态：口径不一致，未改。事件的 `payloadBranch` 现在允许 `forkedAtSequence=0`（撤回一个 fork 分支自己发的第一条消息），但 `turn-lifecycle.undoPayload.targetFirstSequence` 仍是 `min 2`。
- 下一步：R2 写客户端 undo 记录前决定其一——要么客户端对该情形不发 undo_fork 记录，要么按同一纪律（先声明语义变更 + 基线修订）放宽该下界。**R1B 没有让这个决定变成必需**：服务端的落地事实是 store 里那条 `branch` 记录（`turn.recall` 不写任何 `undo_fork` 记录），`recallResult.forkedAtSequence` 已允许 0，所以本层不依赖该下界。
- 阻塞：这是对外契约语义变更，属于 R2 的范围。
- 验收：两种记录在同一场景下不会互相矛盾；旧记录仍然可读。

## RECALL-R1A-RETENTION：cut 低于保留下限的失败路径缺自动用例

- 来源：用户，2026-11-22；`evidence/45/RECALL-R1A-REPORT.md` §5。
- 状态：实现存在（`cut_below_retention_floor`），无用例。真相是：`Store::prune` 需要保留策略 + 回合终态才会真正删记录，构造成本高于本批预算，未写"假通过"的用例。
- 下一步：在 store 测试里用 `RetentionPolicy` 造一个已 prune 的父分支，断言 `canonical_history` 报 `cut_below_retention_floor` 而不是返回变短的历史。
- 阻塞：无（缺的是用例，不是能力）。
- 验收：prune 之后读分支明确失败且原因可读。

## RECALL-R2-UI：产品侧不得用 branch 局部读渲染撤回后的会话

- 来源：用户，2026-11-22；设计 `MESSAGE-RECALL-AND-EDIT-2026-11-22.md` §9.1。
- 状态：未改。RPC 的 `event.fetch` / `session.history` 仍按 (session, branch) 逐分支读；产品若用它们渲染"撤回后的会话"会漏掉继承前缀。
- 下一步：要么产品经一个"canonical history"读法（同一读取规则的 RPC 投影），要么明确产品只渲染本分支新记录、继承段由 loop 负责——二选一写进设计，不许两处各拼一份历史。
- 阻塞：需要 RPC 契约决定。
- 验收：撤回后的会话在界面上与真实请求一致（同一读取器）。

## CACHE-ACP-OVERFLOW-PROJECTION：溢出重发那一轮写出非法投影（**已闭合 2026-11-23**）

- 来源：2026-11-23 R1a 相邻族复跑发现；修复报告 `evidence/45/CACHE-ACP-OVERFLOW-FIX.md`（R1a 的归因记录在其 §7.4）。
- 状态：**已修**。`context_projection` 的 `baselineSource` 曾是每回合计数器猜的，`assertion` 是每请求比出来的，两者在"窗口拒绝 → 压缩 → 重发"这条路径上必然打架：被拒绝的装配没上 wire，重发却拿它当比较点，于是写出 `none` + 断言，被事件门拒绝。
- 根因位置：`pet-loop::TurnSession::note_dispatch` 的 `requests_recorded` 计数 + `pet_context::compose` 的 prior/baseline 比较（同一装配两个判断）。
- 修法：唯一判定 `pet_context::Predecessor`（`assembly` / `requested` / `carried`）+ `comparison()`，`assertion` 与 `ContextState::baseline_source` 从同一返回值读；loop 用 `context_was_requested` 声明"这个装配真的发出去过"。
- 验收（已跑）：`acp_compaction_roundtrip` 9 / `cache_identity` 16（含新增窗口溢出方向）/ `pet-context` 86（含 2 条新单测）全绿；定向反证：去掉 `requested` 判断后两条用例立刻红。
- 未做：全工作区测试未跑（改动面与相邻族已覆盖）。


## RECALL-R2-PRODUCT：草稿/附件回填与旧引擎（R1B 明确不做）

- 来源：用户，2026-11-22；边界记录 `evidence/45/RECALL-R1B-REPORT.md` §7。
- 状态：未做（属 R2/R3）。R1B 只把"锚点事实"给到产品：`anchor.eventId / sequence / turnId / contentDigest`、新分支、切点、静止三态。正文要产品自己用 `blob.read` 取回并回填输入区；光标、refs、附件身份核对、剪贴板临时文件生命周期、多窗/关窗恢复全部仍属 R2（复用 R0 的 `queue_strip`/`attachment_ref` 路径）。
- 下一步：R2 在 `harness_lane.py` 旁新增 `message_recall.py`，按 `contentDigest` 取正文 + 按附件账核对附件；不得用路径列表冒充恢复。
- 阻塞：无（纯产品侧）。
- 验收：真实误发送 → 撤回 → 改 → 重发；不可核对的附件保留文字并逐项报缺。

## RECALL-R3-UI：用户面动作与实机门

- 来源：用户，2026-11-22；计划 R3。
- 状态：未做。没有 hover/焦点轻动作、没有键盘入口、没有窄窗与真 IME 验收，也没有最终包验证。
- 下一步：按设计 §2 在用户消息卡与排队条上接线 `turn.recall`；未静止时按钮必须显示"正在收口"且不可重发。
- 阻塞：R2 完成后再做，否则动作没有可回填的草稿面。
- 验收：真实键盘/IME/窄窗各跑一次"误发送→停止/撤回→修改→重发"。

## PROVIDER-THINKING-ENABLE：扩展思考的**请求侧**与签名的**持久化**（2026-11-24 交接）

- 来源：P1-22 跨厂商接管批（pet-providers + Cargo）；本批只做到"签名有 producer、同 scope 回放、跨 scope 有据可查"。
- 状态：未接线，且是**有意**的。两个适配器都不写 `thinking: {"type": "enabled"}` / 非零 `thinkingBudget`，因此本批把 `model_capabilities().thinking` 从 `Supported` 收窄为 `Unknown`（方言事实仍留在 `reasoning_downgrade_support()`）：声明只描述适配器真正会做的事。
- 根因（两件必须一起解决，缺一件就不能开）：① 请求侧没有 `budgetTokens` 的政策来源，任何数值都是编的；② 签名目前只活在适配器进程内存（`pet-providers::replay::ReplayStore`），重启或恢复回合后无法回放，而"开着思考却没有可回放的 thinking 块"正是端点会拒的那种续写。
- 下一步：`pet-loop` 把 `Block::OpaqueSignature` 落进事件日志（块里已带 `opaqueDigest` 与内容寻址 `opaqueRef`，写入方只需按该地址把同一批字节落到 blob）；读回时按 `providerScope` 决定回放；再在契约里为 `budgetTokens` 定一个来源，之后才能翻 `thinking` 开关。
- 阻塞：需要 pet-kernel/pet-loop/pet-store 的持久化链路，超出 pet-providers 的授权范围。
- 验收：真实端点上开思考 → 工具续写被接受；进程重启后同一回合续写仍被接受；跨厂商切换时零回放且报告给出理由。

## CONTEXT-ELISION-CONTINUATION：省略标记的续读参数按工具自己的 schema 给（2026-11-27 提出，2026-11-29 收口）

- 来源：用户，2026-11-27（pet-context 续读提示修复批）；2026-11-27 批只把 `web.fetch` 改对，本批（2026-11-29）收口 `fs.read` / `exec.run` 与其余注册工具。
- 状态：**已闭合**。`cheap::Continuation` 改成"每种工具一条续读契约"，参数名与单位都取工具自己的 schema，值从工具自己的输出里读：`web.fetch`/`recall` → `offset=`（字节，与 `truncated.nextOffset` / `nextOffset` 同口径）、`skill.read` → `cursor=`（字节，即上一页 `nextOffset`）、`fs.read` → `startLine=`（1-based 行号，**直接读自答案每行的 `{行号}→` 前缀**）、`doc.read`（0 起 `startChar`/`nextStartChar`）与 `exec.run`（`readBack.nextStartLine`）留在各自 JSON 信封里由 §7.4 的信封拟合与工具摘要承载、其余工具（`fs.list`/`fs.search`/`fs.glob`/`web.search`/`mcp:*` 等）→ `Unaddressable`：只写省略区间与 recorded output，**不写任何指针**。
- 关键决定（回答上一批留的阻塞）：不需要从 `details` 里取页起始行。`fs.read` 的每条行都带自己的真实行号，答案本身就是行地图，所以从第 500 行起的一页续到 500 几、而不是从 1 数起；字符→行换算被彻底去掉，也就没有"把字符数当行号"这条谎可犯。
- 模型可见用例（`crates/pet-context/tests/cheap_layers_and_recall.rs`）：ASCII 与 CJK 两种正文；首行页（`startLine` 从 1 起）与中间页（从 500 起，断言 `resume > 500`）；同一段字节分别由 `web.fetch` 与 `fs.read` 产出，前者写 `offset=`（字节）后者写 `startLine=`（行），互不串味；无游标工具（`fs.search`）的标记里既没有 `read on from` 也没有任何 `startChar=`/`offset=`；超上限路径（`DELIVERY_MARKER_CHARS = 128`）下指针优先于字符区间，否则标记只剩"省略了哪一段"。
- 验收（真实回合）：对 `fs.read` 的超长结果照抄标记里的 `startLine=` 能得到一次成功续读（行号落在文件行上，不被 `invalid_input` 拒绝）；对无游标工具，标记不再给出会被拒收的参数名。

## TASK-RESUME-PLAIN-CHILD-SNAPSHOT：无角色的 child 没有可续跑的执行快照（2026-12-10 提出）

- 来源：2026-12-10 H-batch 第 2 项（`task.resume` 上线）的验收测试发现。
- 状态：**未做**，但已用一句话能解释清楚：`task.resume` 现在可以从产品侧调到了（`-32601` 的缺口已闭合），可它续的是 spawn 时写下的 `ExecSnapshot`，而 `is_executable()` 要求 protocol + baseUrl + window + ceiling 四件齐。带角色（鱼群）的 child 在 `exec_snapshot(&fish, &identity)` 里能从连接文档补齐这四件；**不带角色**的 child，`TurnChildRunner::parent_plan()` 给的是 `connection_id: None, protocol: None`，于是 `exec_snapshot` 查不到文档（它只在 `connection_id` 为 `Some` 时查），行里 protocol/baseUrl 为空、window 为 `None`，续跑被拒为 `not_resumable`（"its execution snapshot is incomplete"）。
- 根因位置：`crates/pet-harness/src/tasks/service.rs::exec_snapshot` 与 `crates/pet-harness/src/tasks/runner.rs::parent_plan`；另有一处文档与实现不一致——`ChildIdentity::connection_id` 的注释写着"`None` = runner 说不出来，service 随后按 model id 从目录解析连接"，而 `exec_snapshot` 没有这条回退。
- 下一步：二选一（都属语义变更，需用户裁定，本批未动）——① 在 `exec_snapshot` 里补上"`connection_id` 为 `None` 时按 `model_id` 在目录里唯一匹配连接，多处命中即保持未知"这条回退；② 让 `parent_plan` 把父回合已知的 `connection_id` 与 protocol 一并写进 `ChildIdentity`。①改的是"行里写什么"，影响所有新写的无角色行；②改的是"runner 说什么"，不碰历史行的读法。两条都不许给旧行补写。
- 阻塞：需要用户确认这属于 `task.resume` 的交付范围（当前交付是"可达 + 语义不变"，不带这一条）。
- 验收：无角色的 child 收口后经 RPC `task.resume` 被受理（`status: running|queued`），续跑仍走原模型/原端点；目录里同名 model 出现在两条连接上时，续跑必须**拒**而不是挑一条。

## GOAL-CARD-OBJECTIVE-LABEL-CONTRACT：`goal.read` 的 `objectiveLabel` 尚未进入 `goalCardBody`（2026-12-11 提出）

- 来源：用户，2026-12-11 目标改写治本批（H-OBJECTIVE）；引擎侧已让模型创建的 `objective` 恒等于用户原话 `basis`，模型自己那句改写落 `objectiveLabel` 并由 `goal.card` / `goal.read` 返回。
- 状态：**引擎已返回、契约未声明**。`goalCardBody` 刻意不是 `closed()`，所以多出的键不违反现有帧校验；但"产生方有、声明方无"仍是一处契约漂移。
- 为什么本批没做：在 `crates/pet-types/src/contracts/ipc.rs` 里给 `goalCardBody` 增加可选属性属于**冻结契约语义变更**，需要 ① `cargo run -p xtask -- generate` 重写 `contracts/ipc.schema.json`（同时会重写 `petcore/harness_client/_generated_manifest.json`，即产品树 P 里的生成物），② 在 `crates/pet-types/baseline/contracts-semantic-baseline.json` 的 `ipc` 里追加一条 revision 记录。本批被禁止改 P，只做 ① 也会让 `baseline-semantics-changed` 与 P 侧 `artifact-stale` 同时变红，因此留在这里。
- 下一步：在允许写 P 的一批里一次性完成——`ipc.rs` 加 `("objectiveLabel", string().min_len(1).nullable().describe(…))`（`basis` 不必加：模型创建的目标上它与 `objective` 同值），跑 `xtask generate`，补基线 revision（`reason` 写明"goal 卡片副标题"），再跑四门。
- 阻塞：产品树写入权限。
- 验收：`xtask check` 在真实树上 PASS（含 P 侧 manifest 新鲜）；`contract_conformance` 对一张带 `objectiveLabel` 的卡片仍判有效。
