# 4.5 发布说明：已知限制草稿（D6 素材，2026-11-14）

> **历史限制清单。** 当前发布正文与验证状态见 [`../docs/RELEASE-v4.5.0.md`](../docs/RELEASE-v4.5.0.md) 和 [`../docs/CURRENT.md`](../docs/CURRENT.md)；引用任何一项前先复核当前证据。

> 用途：D6 发布说明与 PR 描述里「已知限制」一节的唯一素材来源。**每条都必须如实写进发布说明**，不许在对外文案里美化或省略。
> 依据：`docs/status/4.5-CURRENT.md` §6、Astra 裁决 `ASTRA-CLOSURE-RULINGS.md` A2/A3、各批报告的「未覆盖」节。
> 原则（Astra）：已知限制要写成「用户需要知道的事实 + 缺什么条件才能解除」，不写「待后续优化」这种空话。

## 一、平台与环境

| # | 限制 | 用户可见影响 | 解除条件 |
|---|---|---|---|
| L1 | **Linux / macOS / POSIX 完全未验证**（无实机、无 POSIX 构建） | 4.5 只承诺 Windows | 拿到目标机器后按平台各自跑一遍基础任务与打包 |
| L2 | **「无开发环境」是 PATH 收窄模拟，不是干净机器** | 只证明"找不到 python/node/cargo 时能跑"，不证明全新系统能跑 | 有 Windows Sandbox / Hyper-V / 干净 VM 时复验 |
| L3 | **真实双屏与混合 DPI 未实机验证**（本机单屏 2560×1440） | 跨屏与混合缩放的坐标/命中/碰撞按代码与确定性测试成立，**但没有真机证据** | 拿到真实混合缩放双屏 |
| L4 | **四变体里只有 `webm-chat` 有安装层证据**（fresh 安装、无开发环境真实任务、升级回滚）；gif / gif-chat / webm 只有指纹 + ZIP 内容等价 | 其余三个变体的"装上去能用"未逐项实机验证 | 逐个变体跑同一套安装验收 |
| L5 | **四个正式身份 `verify_installer.ps1` 未跑（blocked）** | 因为本机 HKCU 有真实在用部署，脚本 fail-closed 拒绝覆盖真实注销登记；替代证据是「同一 payload + 同一 `.iss` + 只换身份」 | 在无真实部署的机器上跑，或用户明确同意临时卸载真实部署 |
| L6 | **真实音乐播放器四态未验**（本机没装任何播放器；用的是真实端点 + 造出来的会话） | 音乐识别阈值与游戏/非音乐策略**一分未改** | 安装真实播放器后按 B1 报告 §7 的口径复测 |

## 二、功能边界（已实现但有明确边）

| # | 限制 | 说明 |
|---|---|---|
| L7 | **DSH v2 的真实模型回合未验证** | 真 Node 进程 + 真端口 + 真 Python 客户端 44/44 已验；**真实 DSH 模型回合与 dsh 0.2+ 的 SSE/审批形状未验**（本机 `0.1.5-rc.2`，且不得碰真实 profile/凭据）。默认不监听保持不变。 |
| L8 | **更新器与素材包下载没有「死代理 → 直连」兜底** | 模型主链路已接 `http_util.dial`，下载链刻意没接（避免同一安装包从两条路由各下一次）。死代理下更新/下载可能失败。 |
| L9 | **`retentionEvents` 是「每分支」窗口，不是进程级硬上界** | 默认 10 000 事件/分支，实测工作集约 69 MB；**多分支合计 RSS 未覆盖**，长期平台未覆盖。 |
| L10 | **附件没有消息级删除入口** | 只有回合级（点名回合）与整会话级。原语已备，但没有 UI。 |
| L11 | **6 份以上附件时文件名不可辨识** | 名字被压到 ~31px 且 `ElideMiddle` 需要 37px 才放得下"字+…+字"；靠 tooltip 缓解。出路是横向滚动/换行（结构改动）。 |
| L12 | **面板空态首屏有 176px 留白** | 2026-11-01「结构回接」的产品决定（上下留白相等），有既有断言护着；评审建议已评估但不改。 |
| L13 | **`OutcomeUnknown` 的机器证据只覆盖只读类** | 写/执行类的 `committed` 仍不可证（`UR-FILE` 缺 post-write digest 生产者）；外部系统幂等键未接（查的是本 store durable 结算记录）。 |
| L14 | **畸形工具参数重试缺真实命中样本** | 机制已实现（零 dispatch + 一次有界重试 + 带提示），但修复后连跑 6 次真实 provider 里 `malformed-tool-call` 事件数都是 0 ⇒ **不能声称"提升了成功率"**。 |

## 三、证据等级边界（这一节最容易在对外文案里被夸大，务必保留）

| # | 边界 |
|---|---|
| L15 | **社区 102 issue 的分诊是「代码级复核」，零测试、零进程、零真机**。其中"已修待关"的条目**不等于生产已验证**，关闭前必须按当前候选重跑对应测试。 |
| L16 | **`concurrent_finalize` 的 `database is locked` 是「已隔离」，不是「彻底修复」**。推荐口径原文见 `4.5-CURRENT.md` §3 —— 根因类别已证明、具体持锁连接未证明。 |
| L17 | **部分修复只在 E1（确定性/反例）级别**，不等于真实 provider 上跑过。每批报告的"未覆盖"节逐条列了。 |
| L18 | **`stage2` / 通用产物任务的真实样本各 3 次**，只能说明方向，不能当稳定率。**Astra 测试矩阵（19 场景 / 18 必跑）截至 2026-11-15 的已执行场景数 = 0**：它是**派工单与判据设计**，不是已执行证据；`HARNESS-PRODUCTION-STANDARD` §5 要求的通用能力扩展验收**尚未在真实 provider 上跑过**，发布说明不得据此声称"通用能力已验证"。 |
| L19 | **音乐监听的 CPU 增量 0.165% 单核（整机 0.0103%）实测于本机**，#404/#405 报的 100% 未能用这条链解释；**未复现不等于修复**。 |

## 四、明确不做（Astra A3 裁决，不是"待办"）

- `ManualRequired` 接入生产流程（**无生产者**，只保留不可达守卫）。
- C4 frameseq 事故的**元凶进程**历史取证（已定性为环境/取证问题，产品删除路径证明造不成现场）。
- `write-trust.jsonl` 落盘（无读侧消费者，只增加 fsync）。
- 桌面 8 宠性能专项、旧多进程多宠层、Q70/差分素材迁移、第二套 Harness。
- 为每个未复现 issue 增加 blocked 登记（**登记本身不保护用户**）。

## 五、发布前必须复核的三条（D6 时逐条打勾）

1. 最终候选字节上跑**一次干净全量 pytest**（期间无 Rust 改动、无构建；见 `DS-START.md` 第 10 条纪律）。
2. 社区"已修待关"条目按**当前候选**分层复核：已有测试/实机的可进关闭草稿；仅代码级的只能写"代码已实现，待报告者/目标平台复测"；**#385 必须以当前候选构建真实角色包，安装/重启/识别/回滚各跑一次**。
3. 上面 L1–L19 逐条进发布说明，一条不许漏。

## 六、内部技术债（无远端 issue，**不进 `docs/BACKLOG.md`**，放这里备 D6）

> 为什么不在台账：`tests/test_docs_backlog.py` 的契约要求每条带合法 GitHub `issues|pull` 编号；这几条是本仓内部技术债、没有远端出处，硬塞会让台账守卫变红（2026-11-14 实测 3 条红，已撤出，台账恢复 4 passed）。

| 事项 | 现状 | 下一步动作 | 卡在谁身上 |
|---|---|---|---|
| 写类/执行类的机器证据 | 未做。白名单只有只读工具（`fs.read`/`doc.read`/`fs.list`/`fs.search`/`fs.glob`）；`UR-FILE` 第一行（"digest 等于 post-write digest ⇒ committed"）**没有生产者**，本仓只记 pre-write 一版 | 先落"记录 post-write 期望值"（写入工具自己声明结果版本，或 intent 带内容摘要），否则"字节变了"只能 `manual_required` | 需先定契约字段 |
| 外部系统幂等键 | 未做。现在的 `idempotency_key_lookup` 查的是本 store 自己的 durable 结算记录（同 `operationId`） | 接外部 key 要工具侧提供**只读**查询接口，且不能在恢复路径里调会发生副作用的接口 | 需单独定义协议 |
| 机器关闭的真进程样本 | 未做。真进程 e2e 只覆盖人工分支；机器分支由 `crates/pet-harness/tests/machine_evidence.rs` 在同进程里用真 store + 真 `pet_loop::recover` 证 | 需要一个**能被确定性挂起**的只读工具（`fs.read` 没法稳定卡住），或把带文件目标的工具放进白名单 | 需单独裁决 |
| POSIX 读失败路径 | 未做。文件读失败（目标变目录）与 durable 行损坏两条 `inconclusive` 只在 Windows 真跑过 | 在 Linux 复制 `machine_evidence.rs` 那两条，确认 `ErrorKind` 映射一致 | 等 Linux 环境 |
| `checkpoint` 失败被静默吞掉 | `crates/pet-store/src/lib.rs:909`/`:1580` 静默忽略 checkpoint 失败（影响是 WAL 可能增长，不是数据丢失） | 加一条可见诊断即可，不引入重试壳 | 5.0 / 有真实 WAL 增长反馈时 |
| 设置页「高级」的两枚控件画平台原生箭头（2026-11-21 B7b 看图发现） | `settings_visual.qss` 只给窗口作用域的 `QComboBox::down-arrow` 归过零，「单回合最长」下拉与「外部工具超时」数字框落在 `QWidget#assistant-settings-page-drawer` 作用域，因此画的是平台原生箭头/上下按钮；后者还把数值「10.000 秒」压住（读不全）。证据：`evidence/45/ui-shots/pair-row-height.png` 的 (215,370)-(875,500) 裁切。**无远端 issue**，按 `docs/BACKLOG.md` 维护规则不进台账 | 给 drawer 作用域补 `QComboBox::down-arrow { width: 0 }` / `QSpinBox::up-button, down-button { width: 0 }`，并把数字框放宽或换布局；改完重渲 21 张再逐张看 | 下一批改助手设置页视觉的人（不是产品裁决阻塞） |

| W20 收口剩余三条接线 | 来源：用户 2026-11-16 功能收口工单；状态：**未完成，禁止冻结**。父合并在途：`TaskService::deliver` 初版及红测试在树上，`TurnSession::drive` 自动调用已撤下，避免绕父审批；child 仍 `RefusingBroker`；scheduler 仍无生产投递口。证据 `H0-W20-WIRING-2026-11-16.md` | 严格依次：③父 merge operation 走 prepare/permission/approval/recheck/execute + WorkspaceChanges + fresh verifier；④显式父客户端委托 child 身份审批；⑤唯一产品 scheduler 注入 `goal.submitWindow`，同窗幂等且 replay 先于状态门。保留新增红样本，不删不改判据 | 后续施工者接手 W20；不是产品裁决阻塞，本轮没有完成，④⑤未开工 |
| W20 续工契约停止门 | 来源：用户 2026-11-16 最新指令；状态：③确认必须先拆跨 crate 契约，按用户停止条件暂停。`Tool::before_delivery -> TaskControl::deliver` 目前把计划/写入/消费合一，生产自动入口仍撤下；保留父交付测试本轮 exit 101（`logs/w20-resume-contract-red.log`） | 最小：类型化只读 DeliveryProposal + prepare/recheck/commit merge 端口，父 operation 走既有审批/执行点链，WorkspaceChanges 后父 fresh verifier；详见 W20 报告「续工：③跨 crate 契约停止门」。之后依次④父 broker 显式委托、⑤唯一 scheduler/RPC 投递 | 用户要求契约变更前停工；不是完成或冻结。①②本轮未动；④⑤未开工 |
| W20 契约续工③已闭合，④新停止门 | 来源：用户授权③内部契约拆分，2026-11-16；状态：③保留红已转绿，父审批链/frozen digest/WorkspaceChanges/父 fresh verifier 接通，完整 pet-harness exit 0（w20-03-final-harness.log）。④核查发现必须新增 loop/RPC approval delegation 与 responder 身份契约，按用户「再有跨 crate 契约先停」指令未改；⑤未开工 | 下一步按 W20 报告「④开工核对」确认 ApprovalRequest/ApprovalFanoutRequest/Reply、IPC schema/client 的委托字段与父连接路由；child operation 身份保持不变；之后实现⑤唯一 scheduler 投递。③旧“未完成”行属历史检查点，以本行最新状态为准 | ④契约改动待主控确认；全五条未完成，禁止冻结 |
| 视频输入（`inputVideo`）：schema 留了字段，链路与开关都没有 | 2026-11-18 核实（比 `.scratch/BACKLOG.md` 原稿更新一版）：字段仍在 `pet/assistant/model_caps.py:130` 的 `FieldSpec("input_video", VIDEO_KEY, "tristate-deferred", …)`，但**保存时一个字节都不写**——缺席表示「用户没说过」，不是 `unknown` 事实（`tests/test_assistant_model_input_declaration.py::test_video_is_never_written_and_the_page_says_why`，2026-11-18「换强不换弱」重钉）；页面只给一句只读事实、没有可改控件（`pet/assistant/ai_settings.py:371` 那块 + `model_caps.VIDEO_FACT_TEXT` `:140`），另两条守卫 `test_the_video_field_never_becomes_a_capability_flag` 与 `test_clicking_the_video_fact_only_explains_why_there_is_no_switch`。本版确实没有消费方，**但写盘的那句判据今天已经自指失效**：`grep -rin video pet/assistant/*.py` = **20 命中**、`grep -rin "\.mp4" --include=*.py pet/` = **4 命中**，全部是这几句判据与它旁边的注释自己（`ai_settings.py:371`/`:690`、`model_caps.py:137`/`:142`） | 附件选择器收 mp4 + 请求体规范 + Harness 通道的声明位（或降级说明），与「显示视频三态开关」**同一次提交**；同批把 `VIDEO_FACT_TEXT` 与那两处注释的判据改成正自身不被命中的写法（例如按符号 `inputVideo`/`video_input` 加 `-l`），否则那句话永远自证失败 | 需先走 upstream 规格 `evidence/45/H0-W62-UPSTREAM-SETTINGS-SPEC-2026-11-17.md` §4.2.4；来源 2026-11-17 H0-W63 lane，2026-11-18 H0-W68 合流时从 `.scratch/BACKLOG.md` 转出（无远端编号，按台账维护规则不进 `docs/BACKLOG.md`） |
| child 自己的工具行只活在进程里 | 2026-11-18 H0-W69-D1 落地了 `task.read` 的 `toolCalls`（`crates/pet-harness/src/tasks/model.rs::ToolClock::calls`，由 `runner.rs::BudgetedTool::note` 逐次写入，上限 `MAX_RECORDED_TOOL_CALLS`=256）。**它不 durable**：重启之后同一条 child 只能从 `task_child` 表读回来，那时端口答 `toolCallsKnown=false` + 空列表（`crates/pet-harness/src/lib.rs::HarnessTaskPort::stored_child`），视图上写的是"读不到，不等于它没调过工具" | 要跨进程可读，给 `TaskChildRow` 加一张 `task_tool_call` 子表（task_id / seq / tool / target_kind / target / outcome / error_class / duration_ms）+ 一次 schema 迁移，写入口仍在 `BudgetedTool::note` 一处；不要为了它把 child 的调用塞进父的事件流 | 无远端 issue；需 store 迁移窗口 |
| child 的墙钟/工具时长仍不 durable | W68-D2 的既有边界，本批没动：`crates/pet-harness/src/tasks/fold.rs` 折出来的 `ChildState.wall_clock_ms`/`tool_time_ms` 写 0（= 这一行没带这个事实），只有当次进程的 `TaskService` 知道真值 | 与上一条同一张迁移顺带解决（同样的两列），不要单独为它开一次迁移 | 无远端 issue；同上 |
| `task.cancel` / `task.read` 的身份只核到 `turnId` + `sessionId` | 2026-11-18 H0-W69-D1：所有权是 spawn 时记下的 `(parentTurnId, parentSessionId)`（`ChildState.parent_session_id`），跨回合 `-32042`；**`operationId` / `requestId` 不要求**（一次读/停没有在应答任何 pending operation 或 request，要求它们只会逼客户端编一个服务端无法核对的值）。这与用户口径里"全五维 identity"的字面要求有差距，已在报告 §契约变更 里写明理由 | 若要补 `operationId`：把 `task.spawn` 那次工具调用的 operation id 穿进 `TaskSpawnCall`→`SpawnRequest`→`ChildState`，并在 `child_of` 里逐项比对；`requestId` 至今没有可指的对象，建议**不补**，改在 `ipc-v1.md` 里写死"为什么这一维不适用" | 需用户裁决（是否接受四维/三维口径） |

| Harness 4.5 对《AI Agent》全书的缺口台账（30+ 条） | 2026-11-25 八路只读审计产出：提炼稿 §3/§4/§5/§8/§10/§11 + 原书十章（走 K3 笔记）逐条对码，每条带代码行号证据与处置（已修 / 排期修 / 判定不做+理由）。已修三条：ACP 重连不比对载荷摘要、`process_tree::TreeFacts::confirmed()` 无 Job 谎称静止、第五态文案违反 AGENTS.md | 主表在 `HARNESS-GAP-LEDGER-2026-11-25.md`；本文件只留这一行指针，不重复 30 条正文 | 后续按台账 P0→P1→P2 顺序施工；`N-*` 六条为判定不做，含支持边界 |
