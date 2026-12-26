# 4.5 Harness 收口批次汇总报告（D4.5 A/B/C 全组 + 收官修复 + 四变体重建与终审）

> **基线**：`f999d77a`（`main`，工作树 `D:/dsh-pet-wt-main`，`git status` 在途 **750** 条；Harness 侧本批 **12** 个在途文件）
> **分支**：`main`（工作树，未提交、未 push）　**日期**：2026-11-15
> **范围**：D4.5 的 A1 / A8 / A9 / A11 / A4 / A5 / A7 / A2 / A3 / A6 / A10 / B1 / B2 / B4 / B5 / C1 / C2 / C3 / C4 各批，加上收官六处修复、四变体重建与 D5 终审
> **关联**：全部证据在仓库外 `D:/dsh-pet-4.5/evidence/45/`（36 份批次报告 + 各批 `runs/`、`logs/`）。本报告**是汇总，不是新分析**：每个数字都能在下列路径里追到原行。

> **为什么要补这份报告**：`AGENTS.md` 的 Delivery evidence discipline 要求每个 PR 带一份**仓库内**
> 报告（修改文件说明 / 性能分析 / 实机运行记录），并登记 `docs/INDEX.md`。11 月这一整批工作
> 之前的证据全在仓库外的 `evidence/45/`，仓库内 `docs/` 最新的 PR 报告停在 2026-10-31 ——
> 按项目自己的规矩，那等于这批 PR 处于"未完成"。本文件把已发生的证据**汇总进仓**，
> 不改任何产品行为，也不补跑任何测试。

---

## 一、核心特性

一句话：这一批把 4.5 的 Harness 从"能跑"推到"每条结论都有机器判据、每个数字都有实测来源、每个未覆盖项都写明了"，同时顺手关掉了四类用户能直接撞上的问题（附件多格式、音乐链会话证据、网络死代理、两处不可逆操作的确认框）。

| # | 能力 | 一句话说明 |
|---|---|---|
| 1 | Harness 机器证据（A1） | `unknown` 操作只在**只读白名单**上有机器证据时自动关闭；机器关的与人关的**记录分开**，文案不许混 |
| 2 | 能力声明（A9） | 图片/工具/思考三态声明必须来自真实声明；没声明**不默认真**；真 image wire 与有界 context overflow 恢复 |
| 3 | 诚实终态（A8） | 没有独立判据的任务给 `verification_inconclusive`，不再写成 `verification_failed`，`pendingItems` 真的上屏 |
| 4 | 预算与空答（A4/A5） | 预算耗尽走**先快照后收尾**且允许一次有界交付；空回答/EOF/截断参数不静默重试，畸形工具参数只重试**一次**且有门 |
| 5 | 资源上界（A7） | 限额 26 键 → 15 键（**每个键都有消费者**，xtask 四项审计）；provider 流有单行/总字节上界，超限**返回**不截断 |
| 6 | 产品 Harness 面（A2/A3/A6/A11） | 审批作用域收紧到五维全身份、exec 子进程环境白名单 + 输出脱敏、`cancel_resolution` 19 字段走同一条流、附件 provenance 与删除回落 |
| 7 | 音乐链（B1） | 逐进程 WASAPI 会话证据接进**既有唯一**音频探针线程；四态（active/muted/inactive）+ 识别诊断设置行 |
| 8 | DSH v2（B2/A10） | 可选外部后端通道：每 profile 独立命名空间、token 只进 header、"发没发出去"不靠猜（`outcome_unknown`） |
| 9 | 网络层（B4/B5） | 换路复用同一个 `Request`、直连钉子、安全重定向剥头；下载四件（CDN 解析 / 坏索引跳过 / 416 有界重启 / 关窗取消） |
| 10 | 附件多格式（C1） | headless 有了真附件入口（`--attach`），docx/PDF/图片走面板同一条链，**零按格式分支** |
| 11 | UI 审查（C3 A/B） | 附件 chip 中段省略 + 核对卡 8 个 objectName 的 QSS + 可访问名；步骤行回写、`pendingItems` 中文化、inconclusive 不走 `fail()` |
| 12 | frameseq（C4 P2/P3/P4） | 清扫前自检拒删、幂等跳过也回收同名 `.tmp/`、构建门补 `missing_generation` 旁证 |
| 13 | 社区处置（C2） | 经典窗「删除当前会话」与「清空当前会话」都过同一个确认框，文案各说各的；#385 素材包四步实机裁定为「已验证」 |

**红线 / 不变量**：① 机器证据只许关闭**只读**白名单上的操作，写类一律留人工；② 没声明 ≠ 不支持，能力不得默认真；③ 附件/图片/歌词等"发没发出去"必须当面说，不许静默丢；④ 任何未覆盖项单列，不得用静态检查或单次绿样本冒充覆盖（这条正是 D5 终审判"不通过"的那条）。

---

## 二、修改文件说明

> 口径说明：本批在产品树与服务树（`D:/dsh-pet-4.5/worktrees/harness-4.5`）里同时改动，且产品树里
> 同时还躺着**别的批次**的未提交改动，所以多数批次**拿不到"本批单独"的 `git diff --numstat`**
> ——各批报告都是按"本批锚点实测行数"或"新增文件实测行数"给的。下表逐组给出可核对的那个数字，
> 取不到就写"见报告"。**没有任何一行是估计值。**

### 2.1 Harness Rust 面

| 组 | 改了什么 / 新增什么 | 文件数 / 行数 | 为什么 | 证据 |
|---|---|---|---|---|
| **A1 机器证据** | Harness 新增只读核验器与 reconcile 写入口：`crates/pet-loop/src/evidence.rs`（新，518 行：`WHITELIST`/`Verdict` 四态/`evaluate`/`admission`）、`reconcile.rs`（`reconcile_with_evidence`）、`recovery.rs`（先跑证据 pass 再写事件）、`pet-kernel/src/event.rs`（机器写法三条规则）、`pet-types` 契约 + baseline、`contracts/durability.md`（新增 U5）、`contracts/turn-lifecycle.md`；测试 `crates/pet-harness/tests/machine_evidence.rs`（新，781 行 / 9 条，真 store + 真 `pet_loop::recover`） | Harness **12** 个（2 新增）+ 13 个 `xtask generate` 生成物 | 恢复期自动关闭 `unknown` 以前没有机器判据；写类操作绝不许机器猜 | `D4.5-A1-MACHINE-EVIDENCE-2026-11-14.md` §4.1 |
| **A1 人工核对** | `pet-loop/src/reconcile.rs`（新，345 行）、`pet-harness/tests/manual_reconcile.rs`（新，1423 行 / 9 条）、`pet-rpc/src/server.rs` 的 `operation.reconcile` 方法、`contracts/ipc-v1.md`；产品侧新增 `pet/assistant/reconcile_card.py`（新，165 行）+ `harness_lane.py` 出卡/解冻 + `harness_client/client.py` 的三态校验 | Harness **18** 个、产品 **8** 个（新增测试 257 / 324 / 182 行） | 人关的那一半以前没有写入口，也没有"必须点名是哪一件"的约束 | `D4.5-A1-MANUAL-RECONCILE-2026-11-14.md` §3 |
| **A7 限额** | 删 11 个无消费者限额键（26→15）、删 3 个无产出错误码；新增 `xtask/src/limits_audit.rs`（四项审计，含"每个 advertised 键必须被读到"与"每个错误码必须有产出路径"）；`crates/pet-providers/src/openai.rs` 增 `max_stream_line_bytes`(8 MiB) / `max_stream_bytes`(64 MiB) + 新测 `stream_bounds.rs`（5 条） | Harness **12** + provider **2** + xtask **3** | 契约宣传而无人读的键是"假上界"；SSE 无界缓冲可被端点拖死 | `D4.5-A7-RESOURCE-LIMITS-2026-11-14.md` §2.3、§3.3 |
| **A8 结论码** | 新增终态 `verification_inconclusive`：`pet-loop/src/verify.rs` 判决三分（Inconclusive / Failed / Verified）、`finish_inconclusive()`、`deliver(..., pending: Vec<String>)`；`pet-kernel/src/event.rs` 与 `pet-types` 闭集 + 契约 + `docs/artifacts-verification.md`；新测 `verification_inconclusive.rs`（8 条） | Harness **12**、产品 **11** | 旧代码把"验证器没判"写成 `Failed`，于是进 follow-up 循环（实测白烧 3 次请求）并最终报 `verification_failed` —— 既不真也不可用 | `D4.5-A8-INCONCLUSIVE-2026-11-14.md` §3.1、§3.2 |
| **A9 能力声明** | 新增 `pet-kernel/src/ports.rs` 的 `CapabilityState` 三态 + `ModelCapabilities` + `ImagePart`、`overflow.rs`（新 193 行）、`base64.rs`（新 64 行）、`pet-providers/src/capabilities.rs`（新 441 行：严格声明解析 + 逐项来源）、真 image wire（`message_body` 变数组）、有界 overflow 恢复（`NEXT_SHRINK_PERCENTS` 两步）；新测 `provider_capabilities.rs`(533)、`provider_image_wire.rs`(506)、`provider_overflow_recovery.rs`(727) | Harness **15** + 3 个新测试文件，产品 **9**（含新测 220 行） | 能力以前只有"声明过就算有"的模糊语义；图片与超窗都没有真 wire 证据 | `D4.5-A9-CAPABILITIES-2026-11-14.md` §3.1、§3.2 |
| **A4/A5 预算与 EOF** | `pet-loop/src/lib.rs`：`wrap_up_answer` 对**所有**预算种类生效且一次有界、`budget_terminal` 先快照后收尾、`partial_results()` 与取消记录共用一份 facts 摘要、`close_operation` 落 `output_digest`；`pet-tools` 的 `fs.write` 不再覆盖 `output_digest`；`pet-harness/src/main.rs` 新增 `--max-wall-clock-ms`；空回答分 `reasoning_only_no_text` / `empty_response` 两类并只重试一次；另修一处**真实撞到的** `reasoning_content` HTTP 400 | Harness **11** | 预算耗尽可能连"交付"都没有；空回答与思考回答被混成一类 | `D4.5-A4-A5-2026-11-14.md` §2.3、§3.3、§5.3 |
| **畸形参数重试** | `pet-kernel/src/ports.rs` 新 `ProviderErrorClass::MalformedToolCall`（`is_retryable()` 仍 false）、`pet-providers/src/openai.rs` 的 `StreamFault::malformed_call`、`pet-loop/src/lib.rs` 的 `malformed_call_retries` + 门 + 一条有界 note（1024 字符）；新测 `malformed_tool_arguments.rs`（9 条） | Harness **8** | 畸形工具参数以前直接 `failed`，模型没有第二次机会；但也不许变成"无限重试"或"补全 JSON 硬派发" | `D4.5-PROTOCOL-RETRY-2026-11-14.md` §4 |
| **A2/A3/A6** | A2：`pet-rpc/src/server.rs` 的 `cancel(expected_turn)` + `approval_scope_fault`（不一致回 `-32042`）、审批帧加 `operationId`，产品 `client.py`/`projection.py` 跟上；A3：新增 `pet-kernel/src/exec_env.rs`（`ALLOWED_NAMES`/`CREDENTIAL_SUFFIXES`/`exec_environment`）+ `pet-tools/src/lib.rs` 的 `.env_clear()` 与 `redact_captured`；A6：`OperationLedger` 逐 operation 台账、`cancel_resolution` 19 字段记录、分支租约保守持有（`quiescence_pending`）、测试预算 30 s→120 s | A2 **8**、A3 **4**、A6 见报告（`pet-harness/src/lib.rs`、`main.rs`、`tests/{branch_lease,concurrent_finalize}.rs`） | 审批与取消以前按"当前 running 回合"猜作用域；子进程继承 harness 全部身份（含 provider key）；取消后"到底做到了什么"没有机器可读记录 | `D4.5-A2-A3-A6-2026-11-14.md` §2.3、§3.3、§5.1、§7.2–§7.5 |
| **A10/B2 通道边界** | 见 §2.4 | — | — | `D4.5-ASTRA-DECISIONS-2026-11-13.md` §A10/B2 |

### 2.2 产品 Harness 面（Python）

| 组 | 改了什么 / 新增什么 | 文件数 / 行数 | 为什么 | 证据 |
|---|---|---|---|---|
| **A11 附件 provenance / 生命周期** | `pet/assistant/attachment_ref.py`（+7 字段 + 魔数 + `stable_file_id`）、`attachment_store.py`（`discard_turns`/`discard_session`/`provenance_report`）、`harness_attachments.py`（`tree_size`/`is_link`/`discard`）、`panel.py`（删会话/清空对话时释放副本）、`harness_lane.py`、`agent_headless.py`（`trace_attachments`）；新测 8 + 9 条 | 产品 **9**（2 个新测试文件） | 副本 provenance 以前只活在内存；删会话连账本都不清。`os.path.islink()` 对 `mklink /J` 返回 False ⇒ 只看它会跟进去删别人的字节 | `D4.5-A11-ATTACHMENTS-2026-11-14.md` §3.1 |
| **A9 产品侧声明** | `harness_session.capability_args()`（唯一来源 = 用户已做的视觉路由选择）、`harness_attachments.image_candidates()`、`harness_context.build(images=)`、`harness_lane.image_transport_notice()`、`terminal_reason.py` 新码、`terminal_report.py` 一句措辞、`harness_projection` 映射 | 产品 **9**（含新测 220 行） | "没配完 ≠ 不支持"；发没发必须当面说 | `D4.5-A9-CAPABILITIES-2026-11-14.md` §3.2 |
| **A8 产品侧上屏** | `terminal_reason.py` / `terminal_report.py` / `harness_projection.py` / `notify.py` / `panel.py`（`PROBLEM_VERIFICATION` 持久问题行）/ `harness_lane.py`（`_note_pending_items`）/ `agent_headless.py`（`trace.pendingItems`） | 产品 **11**（含新测 6 条） | `pendingItems` 以前只到投影字段、从不上屏；通知会把"没判"说成"没做成" | `D4.5-A8-INCONCLUSIVE-2026-11-14.md` §3.2 |
| **终态措辞与 UI（C3 批 B）** | `panel.py` +13（`_on_activity` 回写状态行、`_show_terminal` inconclusive 分支）、`cards.py` +32、`terminal_report.py` +57（待补判据常量 + `pending_items_detail`）、`harness_lane.py` +25、`plan.py` +10；新测 `test_assistant_ui_batchb.py` +431 行 / 12 条 | 产品 **+137 行**（5 文件）、测试 **+438** | 步骤行不推进、待办不中文化、inconclusive 与 stopped 混说 | `D4.5-C3-UI-BATCHB-2026-11-14.md` §6 |

### 2.3 音乐链（B1）

| 项 | 内容 | 行数 | 证据 |
|---|---|---|---|
| 新增 | `pet/music/audio_sessions.py`（337 行，直接复用作者线三条实测口径：禁 `GetAllSessions()`、COM 按线程缓存并配对 `CoUninitialize`、同 pid 多会话合并规则）、`pet/music/diagnostics.py`（355 行，适配移植）、`scripts/music_probe.py`（88 行）、6 个测试文件 | **9** 个新文件 | `D4.5-B1-MUSIC-2026-11-14.md` §1.1 |
| 改动 | `detect.py`（`refresh_audio_once`/`audio_evidence`/`peak_evidence`，一拍采两样；收尾先丢接口再 `CoUninitialize`）、`foobar.py`（`read_track_with_source(..., audio=)`）、`now_playing.py`、`settings.py`（「识别诊断」行）、`AGENTS.md`、2 个既有测试跟进 | **7** 个文件 | 同上 §1.2 |
| 明确不动 | 作者线 `host/recognizer.py`、`host/now_playing.py`、`host/lyrics.py`、`host/sampling.py`、`host/window_source.py` 逐条判"不适用/只借结构"（理由逐条写在报告里） | — | 同上 §1.3 |

### 2.4 DSH（B2 / A10）

| 侧 | 内容 | 行数 | 证据 |
|---|---|---|---|
| Node | `channel.js`（新，1106 行；相对作者 v2 六处减法/加固：删明文命令通道、删调试面、默认不监听、每 profile 独立命名空间、不下发 `danger-full-access`、token 只进 header）、`index.js`（3 处适配，`inject = []` 不动）、`package.json`（2.0.0，不加 engines）、`cordis.patch.yml`、`verify_import.mjs`（禁词表 + 清单） | **5** 个文件 | `D4.5-B2-DSH-V2-2026-11-14.md` §3.1 |
| Python | `pet/agent_link/dsh_channel.py`（新，805 行：读写两侧都 fail closed、401/404 终态、`outcome_unknown` + TCP 探活、`DshProjection` 内存有界不落盘）、`scripts/dsh_channel_probe.py`（新，167 行）、`pet/agent_link/__init__.py`（3 处：排除 `dsh-petcmd-*.jsonl`） | **3** 个文件 | 同上 §3.2、§3.3 |
| 文档 / CI | 产品 `AGENTS.md`（四条不可让边界）、`pr-test.yml`（bridge 显式清单 +1）、`docs/ACCEPTANCE_TESTS.md`（三条验收条目） | **3** 个文件 | 同上 §3.4 |

### 2.5 网络层（B4 / B5）

| 项 | 内容 | 数字 | 证据 |
|---|---|---|---|
| 产品 | `pet/http_util.py`（换路复用同一个 `Request`、直连钉子 45 s 过期/恢复、安全重定向剥头、`dial` 统一出口且**不叠加** 5xx 重试）、`pet/updater.py`（GitHub Release → 受信 CDN 解析 + 逐字节回落）、`pet/pack_download.py`（坏索引逐条跳过并汇总、416 有界从零重启一次、`_Downloader.cancel()/wait()` + `timed_out` 记账）、`pet/character_packs_page.py`（关窗取消/有界等待）、`pet/chat/providers.py`（`test_connection` 与 `_open` 都改走 `dial`） | **5** 个产品文件 | `D4.5-B4-B5-NETWORK-2026-11-14.md` §2.1–§2.4、§3.1–§3.4 |
| 新测试 | `test_http_util_route.py`(378) / `test_safe_redirect.py`(287) / `test_provider_connection_exit.py`(273) / `test_pack_download_hardening.py`(358) / `test_character_packs_lifecycle.py`(269) | **5** 个新文件 / **1565 行** / **44 passed** | 同上 §10.1 |
| 契约 / 替身 | 三条既有断言按新语义改写（重复包 → 跳过+原因）、观察面替身从 `urlopen` 改到 `http_util.dial`（7 个测试文件 + 1 个验收脚本）、`AGENTS.md` 出网缝清单更新 | 见报告 §6 | 同上 §6 |

### 2.6 附件多格式（C1）

| 项 | 内容 | 行数 | 证据 |
|---|---|---|---|
| 产品 | `pet/agent_headless.py`（`--attach FILE` 可重复 + `_stage_attachments`/`_record_attachments`/`_attachments_context`/`_image_input_declared` + `attachments` 事件）、`harness_context._wire_digest()` 与 `image_transport_notice()` 搬到 Qt-free 层、`harness_lane.py` 改为转出同一份 | **3** 个产品文件 + 新测 **451 行 / 9 例** | `D4.5-C1-MULTIFORMAT-2026-11-14.md` §3.1 |
| Harness | **零改动**（`cargo`/`.rs`/`.toml`/契约 JSON 一个字节没动，指纹逐位相同） | 0 | 同上 §3.2 |

### 2.7 UI 审查（C3 批 A）

| 项 | 内容 | 行数 | 证据 |
|---|---|---|---|
| 批 A | `pet/assistant/assistant_styles.qss` **+97**（核对卡 8 条规则 + 五条状态档）、`pet/chat/attachment_tray.py` **+83 / 改写 2 行**（`_ElidedNameLabel` 中段省略 + 名字下限宽）、`pet/assistant/reconcile_card.py` **+6**（两枚按钮的可访问名）、`tests/test_assistant_visual_tokens.py` **+34**（QSS objectName 守卫） | 合计 **+220 行 / 改写 2 行 / 无删除** | `D4.5-C3-UI-BATCHA-2026-11-14.md` §6 |

### 2.8 frameseq（C4 P2 / P3 / P4）

| 文件 | 本批增/删 | 说明 | 证据 |
|---|---|---|---|
| `pet/frameseq_provision.py` | **+104 / −10** | 清扫前自检（keep 集为空 + 树里有合法世代 ⇒ 拒删）、幂等跳过也回收同名 `.tmp/`；`git diff` 的 136 行里 32 行属上一批 | `D4.5-C4-P2-P3-P4-2026-11-14.md` §6 |
| `scripts/check_frameseq_bundle.py` | **+79 / −1** | `missing_generation` 明细补 `subdir_names` / `_name_preview` / 旁证 | 同上 |
| `tests/test_frameseq_provision.py` | **+135 / 0** | 3 条新测 | 同上 |
| `tests/test_frameseq_bundle_gate.py` | **+55 / 0** | 3 条新测 | 同上 |
| `AGENTS.md` | **+13 / 0** | 两条新不变量各带守卫测试名 | 同上 |

> 背景（不改产品语义）：`D4.5-C4-FRAMESEQ-GENERATIONS-2026-11-14.md` 把"94/106 个世代目录消失"归因为
> **环境/取证问题**，并**纠正 D4 报告的旧口径**（94/106 不是事故量级）；"谁"仍未钉死，责任人未定。

### 2.9 社区处置（#447 / 清空会话 / #385）

| 项 | 内容 | 行数 | 证据 |
|---|---|---|---|
| #447 删除当前会话 | `pet/chat/legacy_widgets.py` **+24**（1602→1626，守卫 + `_confirm_delete_current_session`）、新测 `test_chat_legacy_delete_confirm.py` **+270**、`test_chat_subsystem.py` +6（断言未改）、`AGENTS.md` +6 | 产品 **1** 个文件 | `D4.5-C2-447-CONFIRM-2026-11-14.md` §7 |
| 清空当前会话 | `pet/chat/widgets.py`（`DeleteConversationDialog` 4 个可选文案参数，默认 `None` = 旧文案，64→78 行）、`legacy_widgets.clear_session` **+31**、新测 **+259**、`AGENTS.md` +6 | 产品 **2** 个文件 | `D4.5-C2-CLEAR-CONFIRM-2026-11-14.md` §6 |
| 破坏性动作清点 | 分诊 + 逐条裁定（`D4.5-C2-DESTRUCTIVE-CONFIRM-SWEEP-2026-11-14.md`、`D4.5-C2-TRIAGE-2026-11-14.md`）——**只做裁决与登记，不加防御工事** | 见报告 | 同左 |
| #385 素材包 | 真包四步实机裁定「已验证（可关）」，**零产品代码改动** | 0 | `C2-385-PACK-REIDENTIFY-2026-11-15.md` §0 |

### 2.10 测试基础设施

| 项 | 内容 | 数字 | 证据 |
|---|---|---|---|
| 音乐歌词顺序依赖（真凶） | `tests/test_music_lyric.py:32-63` 新增 autouse 夹具 `_pin_audio_evidence`（钉 `_music_decision()` 这一个入口，值 = 干净进程的真实返回值）；`tests/test_music_diagnostics.py` 给被**故意放弃**的采集线程补 teardown | 2 个测试文件；**不动产品代码、不动断言、不删样本、不加 skip** | `D4.5-MUSIC-LYRIC-ORDER-DEPENDENCE-2026-11-14.md` §6 |
| `test_docs_backlog` 口径 | `docs/BACKLOG.md` **590 → 893 行**（条目 49 → 81，索引 49 → 81 逐轮对齐）；`pet/modern_settings_dialog.py` 行数预算口径纠正为「**余量 0**」而不是初稿的「超账面 2690」 | +32 条 / +303 行 | `D4.5-BACKLOG-BACKFILL-2026-11-14.md` §0、§4 |
| 并发 flake | `crates/pet-harness/tests/concurrent_finalize.rs` 5 处固定等待 30 s → **120 s**（纯测试预算，产品语义零改动） | 1 个测试文件 | `D4.5-A2-A3-A6-2026-11-14.md` §5.1 ③ |

### 2.11 打包与终审（无产品代码改动）

`D4.5-FINAL-PACKAGING-2026-11-15-REBUILD.md` 与 `D5-FINAL-REVIEW-2026-11-15.md` 只产出证据与
驱动脚本副本（`final-packaging-rebuild/scripts/` 下 5 支，其中 `hkcu-guard.py` 为本轮新增）。
**四个变体的产品包本身不改**——本轮只重建测试身份包与复验。

---

## 三、实现要点

1. **机器证据只放行只读**：白名单之外没有任何自动关闭路径；`idempotency_key_lookup` 是可关闭任意工具的那条分支，行为正确但文档低报（D5-5）。
2. **能力三态而非布尔**：`CapabilityState::{Supported, Unsupported, Unknown}`，`Default = Unknown`，`image_input_allowed` 只在 `Supported` 时为真；来源逐项可读（CLI > 产品配置 > provider）。
3. **上界必须有消费者**：A7 的判据不是"数字好看"，而是"删掉它就会有测试红"；`xtask limits_audit` 让"宣传了但没人读"变成构建失败。
4. **取消后的真相来自台账**：`resultDigest` 是**已提交 `tool_result` 记录自身的 `payload_digest`**，任何读者拿同一条 durable 行重算即得同一值——不猜、不补。
5. **歌词顺序依赖的真凶是"被放弃的线程"**：不是 clock 注入问题，而是 `test_music_diagnostics.py` 故意放弃采集线程后，线程的寿命越过了夹具的桩、撞进后续文件（帧级堆栈为证）。修法是"受害者侧钉住前提 + 生产者侧补 teardown"，不是加 skip。

---

## 四、性能分析

> 口径：以下数字全部来自 `evidence/45/` 里的**实测表**（命令 + 环境 + 样本量都在原报告里）。
> 本汇总只搬运，不重算，不新增任何一条没在原文出现的数字。

**环境（各批共同）**：Windows 11 家庭版 `10.0.26300`、Python 3.13.7、PySide6 6.11.2、Rust 1.96.0、Inno Setup 6.7.4。

### 4.1 音乐监听链 CPU 三档对照（B1，180 s × 每档，产品真实间隔 1.0 s）

| 档 | 形态 | 整窗积分（%核） | 每拍成本 |
|---|---|---|---|
| ① | 探针不跑 | **0.0000%** | — |
| ② | 只采峰值（B1 之前形态） | **0.0174%** | 0.166 ms |
| ③ | 峰值 + 逐进程会话枚举（当前形态） | **0.1823%** | **1.35 ms** |

- 增量 **0.1649% 个单核** = 整机（16 核）的 **0.0103%**，任务管理器按整机百分比显示时**恒为 0.0%**；
  折成每天 24 h 满开唱歌监听 ≈ **143 CPU·秒/天**。
- 线性拟合（对拍数做标度）：`每拍 CPU = 0.166 + 1.18 × 会话数`，**R² = 0.995**；即"每加一次逐进程枚举 ≈ 1.18 ms"。
- 触发频率与感知：产品是 **1 拍/秒**，要把**单核**打满需要 `1 / 0.00135 ≈ 740 拍/秒`，差 2 个数量级以上。
- **对 issue #404/#405（"开音乐监听后 CPU 100%"）：本机未复现**，本次实测**不支持**"B1 的枚举导致 #404/#405"。
- 证据：`D4.5-B1-MUSIC-CPU-2026-11-14.md` §0、§3.1、§3.4、§6、§8.1、§8.4。

### 4.2 单次枚举：`GetSessionEnumerator` vs `GetAllSessions`

| 操作 | 样本 | 均值 | **p50** | p95 | max |
|---|---:|---:|---:|---:|---:|
| `GetSessionEnumerator() + GetCount()`（产品采用） | 1000 | 0.519 ms | **0.492 ms** | 0.879 ms | 1.578 ms |
| `AudioUtilities.GetAllSessions()`（**产品未采用**，对照） | 50 | 79.009 ms | **77.934 ms** | 91.555 ms | 97.215 ms |

纯枚举占整拍 **1.67 ms 的 29%**；`GetAllSessions()` 比缓存写法贵 **47 倍**。分项拆解里最贵的一项是
`GetPeakValue()`（**0.492 ms / 33%**），而它**当前没有消费者**——修法②已给出但**本批未实施**。
证据：同上 §4.1、§6.1、§6.2、§9。

### 4.3 `concurrent_finalize` 压力结论（**已隔离**，不是根治）

| 层 | 运行 | 回合 | `database is locked` | 备注 |
|---|---|---:|---:|---|
| 产品级 | 6 次（其中 5 次连续重复，全程挂 100 Hz 外部只读轮询） | **1200** | **0** | 期间外部只读连接 1185 次 |
| 存储级 | E1–E4 合计 | **8401** | **0** | 最大单次调用 **66 093 µs**（`read_turn_terminal`，读连接 `Mutex` 串行而非 SQLite 锁） |

结论口径：该错误只可能来自"产品之外的一条连接持有 WAL 写锁 ≥ 5 s 的 busy timeout"；产品自有连接集
（单写连接 + 只读读连接）零复现，第二个写者被租约在进程内与跨进程均拒绝。**2026-11-14 那次运行中持锁连接的
身份未能回溯**，所以发布口径是「**已隔离的锁竞争、根因类别已证明、具体持锁连接未证明**」，**不写成彻底修复**。
证据：`D4.5-CONCURRENT-FINALIZE-ROOT-CAUSE-2026-11-14.md` §0、§3、§8。

### 4.4 retention 边际成本与默认窗口工作集（A7）

| 指标 | 实测 | 来源 |
|---|---|---|
| 每事件边际 RSS | **≈2.4 KB/事件**（回合 200→750：事件 2 801 → 10 001，RSS 51 180 → 68 420 KB） | `D4.5-A7-RESOURCE-LIMITS` §5 |
| 默认 10 000 窗口工作集 | **≈69 MB**（实测末值，含 ≈11 MB 基线；750 回合跑到咬合：10 001 事件、DB 23.31 MB、RSS 68 420 KB） | 同上 |
| 旧默认 100 000 的口径 | 按旧估计 6.6 KB/事件外推 ≈0.65 GB —— **裁决把它降到实测 69 MB**；默认值 100 000 → **10 000**（`retentionSeconds=604800` 保留） | `D4.5-A7-RETENTION-DECISION-2026-11-14.md` |

**注意**：这是**每个分支**的工作集，不是多分支进程级硬上界；多分支 RSS 未覆盖，禁止宣传成进程级上界。

### 4.5 A7 四组资源平台（1 350 回合）

| 配置 | 回合 | 存活样本 | 线程 | 句柄 | 斜率 |
|---|---:|---:|---|---|---|
| 默认 10 000 | 200 | — | 21–26 | 97–109 | 句柄 **0.002/回合（R²=0.009）** |
| 显式 60 | 200 | — | 21–26 | 97–109 | 0.011/回合（R²=0.174） |
| 显式 5 | 200 | — | 21–26 | 97–109 | 0.001/回合（R²=0.003） |
| 默认 10 000 | 750 | — | 21–26 | 97–109 | ≈0/回合（R²=0.0） |
| **合计** | **1 350** | **1 333** | **全程平** | **全程平** | RSS 随**保留事件数**而非回合数 |

证据：`D4.5-A7-RESOURCE-LIMITS-2026-11-14.md` §5.1。

### 4.6 附件 staging 资源回落（A11，24 轮 × 3 × 200 KB，固定 200 ms 采样）

| 配置 | 峰值（回合目录 / 文件 / 字节） | 账本 | 删除前 → 后 | freed |
|---|---|---|---|---|
| 默认（`MAX_STAGED_TURNS=8`） | 8 / 24 / **4 915 200 B** | 41 984 B / 16 行 | {24, 4 915 200} → **{0, 0}** | 4 915 200（**逐字节等于**删除前树字节） |
| 上界挪到 3 | 3 / 9 / **1 843 200 B** | 42 080 B / 16 行 | {9, 1 843 200} → **{0, 0}** | 1 843 200 |

一个有消费者的上界，挪了必须改变磁盘——实测就是变了。二次删除 0 目录 / 0 字节 / 0 问题。
证据：`D4.5-A11-ATTACHMENTS-2026-11-14.md` §5。

### 4.7 有没有新增系统调用 / 网络 / 磁盘 / 线程

| 批次 | 新增常驻线程 | 新增定时器 | 新增系统调用种类 | 新增网络出口 |
|---|---|---|---|---|
| 音乐链（B1） | **无**（`audio-peak-probe` 仍是**唯一**音频采样线程，`test_only_one_sampling_thread_is_started` 钉住） | 无 | 有：逐进程 WASAPI 会话枚举 + `GetPeakValue()`（**已被 4.1 量化**） | 无 |
| `pet/pack_download.py`（B4） | **无**（下载本来就在既有 daemon 线程，本批只给它加 `cancel()` / `wait(timeout)`） | 无 | **无**（沿用既有 open/read/write） | 有：GitHub Release → 受信 CDN 的**一次额外解析请求**（失败逐字节回落到原 URL） |
| 网络层（B5） | 无 | 无 | 无 | 换路后**请求数不增**（同一 `Request` 复用），`dial` 不叠加 5xx 重试 |
| 附件（A9/A11/C1） | 无（staging 在既有路径上） | 无 | 有：`is_link()` 的 `lstat`/重解析点判定 | 无 |
| UI（C3 A/B） | 无 | 无（`findChildren(QTimer)` 前后不变） | 无 | 无 |
| DSH（B2） | 无（一条通道 Server + 一个 poller，都在既有 lane 里） | 无 | **有**：回环 TCP 探活（纯连接、不写字节、不带 token） | 仅回环 |

**打包耗时**（如实交代口径）：本轮"测试身份包"单独编译 **116.2 s**（ISCC exit=0，
`final-packaging-rebuild/logs/d4-build-testid.log`）；四变体**完整**构建的耗时可追溯到
`d4-packaging-real/logs/build2-summary.txt` 的 **972 / 1022 / 690 / 655 s**（webm-chat / webm / gif-chat / gif），
D5 终审记的是"上一轮打包 **530–1054 s × 4**"（`D5-FINAL-REVIEW-2026-11-15.md:243`）。
**任务书里的「855 / 734 / 487 / 467 s」在本机 `evidence/45/` 内找不到对应行** —— 按纪律标**未验证**，
不用相近数字顶替。

---

## 五、实机运行记录

> 全部为本机真实环境（不是 CI、不是 mock）。每条给命令或证据路径。

### 5.1 产品全量 pytest

```
cd D:/dsh-pet-wt-main
QT_QPA_PLATFORM=offscreen python -m pytest -q
```
结果：**`17355 passed, 20 skipped, 0 failed, 3145 warnings in 3689.64s (1:01:29)`，exit 0**。
证据 `evidence/45/final-pytest/run5-clean.log`（无 `probe_watch` / `probe_live` / `poison_peaksilent` / `PYTHONPATH` 标记）；
**独立第二轮** `evidence/45/music-lyric-order/full-final.log` 同为 `17355 passed, 20 skipped`。

### 5.2 Rust 门

```
cargo test --workspace          # exit=0，82 个 test-result 段，896 passed / 0 failed
cargo run -p xtask -- check     # exit=0，PASS: no drift found（9 contracts / 69 fixtures / 13 generated）
```
证据：`evidence/45/a1-machine-evidence/green-workspace.log`、`green-xtask-and-fmt.log`
（引用于 `D4.5-A1-MACHINE-EVIDENCE-2026-11-14.md` §7、`D4.5-A1-MANUAL-RECONCILE-2026-11-14.md` §2.2）。

### 5.3 真实 provider 场景（**只说明方向，不是稳定率**）

| 族 | 样本 | 结果 | 证据 |
|---|---|---|---|
| D1.3 `stage2` | 3（s2g / s2h / s2i） | **3/3** | `evidence/45/d1-real/` |
| D1.4 | 3（e1-s6 / s7 / s8） | **3/3** | 同上 |
| A8 无判据 / 有判据 | 3 + 3 | 6 个样本，终态为 `verification_inconclusive` | `evidence/45/a8-inconclusive/runs/` |
| A9 wire 七态 | 7 | image-supported / undeclared / unsupported / overflow-exhaust / overflow-recover / plain-400 / real-provider | `evidence/45/a9-capabilities/runs/` |
| C1 附件 | 18 | docx / PDF / 图片三类的真路径样本 | `evidence/45/c1-multiformat/`（`find … -name evidence.json \| wc -l` = 18） |

计数核对见 `D5-FINAL-REVIEW-2026-11-15.md:383`。

### 5.4 四变体构建与包复验

| 步骤 | 命令 / 驱动 | 结果 | 证据 |
|---|---|---|---|
| 测试身份包重编 | `d4-build-testid.ps1 -Variant webm-chat` | ISCC **exit=0**，116.2 s，315 259 448 B，`sha256=7b74f5d3…` | `final-packaging-rebuild/logs/d4-build-testid.log` |
| 包内 harness 一致 | `sha256sum` × 四变体 `_internal/bin/pet-harness.exe` | 四个都 **`6cdfccb9…`**，17 785 344 B | 同上 §1、`D5-FINAL-REVIEW` §2 |
| ZIP ↔ onedir 逐文件 | `bash scripts/run-zip-check.sh` | **4/4 PASS**，**缺 0 / 错 0 / 多 0**（3937 / 3929 / 1259 / 1251 文件，67.5 s） | `logs/zip-check-*.{json,log}` |
| fresh 安装（中文 + 空格路径、测试身份） | `hkcu-guard.py --label fresh-accept -- d4-install-accept-rebuild.py` | 子进程 exit **0**，`clean=True` | `logs/d4-fresh.json`、`hkcu-guard-fresh-accept.json` |
| 无开发环境真任务 | `final-task-run-rebuild.py` | 两次真跑都是 `completed` / **`completed_verified`**（27 B 文件、`contentExact=true`、`verifierExit=0`） | `logs/item4-installed-task.json` |
| 4.4 ↔ 4.5 往返 | `… upgrade44` / `… rollback`（`webm-chat`） | **pass / pass**，驱动退出码 0 / 0 | `logs/d4-upgrade44.json`、`d4-rollback.json` |
| HKCU 副作用兜底 | `hkcu-guard.py`（快照 → 执行 → `finally` 还原 → 逐字节比对） | **四次 `clean=True`**（`upgrade44` / `rollback` / 收尾卸载 / 装→卸整圈复现），另 §6.2 两次也是 `clean=True`；`D:\dsh-pet` 3824/3824 增删改 **0**；孤儿进程 `[]` | `logs/hkcu-guard-*.json`（`D4.5-FINAL-PACKAGING-2026-11-15-REBUILD.md` §5.5、§6.2） |
| 安装门禁（边界 / 失败路径） | `verify_installer.ps1` ×4 | **四条都 fail-closed 拒绝，退出码全为 1**（这是脚本自己的预检，不是产品失败） | `final-packaging/logs/verify-installer-*.log` |

### 5.5 `#385` 真实角色包四步验证

真包 `c385probe 1.0.0-base-640x360`（core 闭包齐全、带音效）走产品真实安装函数 `pack_download.install_part`：

| 步 | 做了什么 | 退出码 | 结论 |
|---|---|---:|---|
| ① 构包 + 安装 | 真实分件 → `写入根/<id>/<version>` | **0** | 23 文件 / 9031 B 落盘，事务收口，凭证写入 |
| ② 重启后识别 | 新进程 `installed_packs()` / `character_pack_dirs()` / `load_index` / core 闭包 / 角色列表 / manifest | **0** | 全部看得到，**#385 在本机未复现** |
| ③ 旧位置形态 | 同分件装进用户数据目录根 | **0** | 列出（带「· 旧位置」）、停用、启用全通过 |
| ④ 回滚 | 启用中拒删 → 停用 → 安排删除 → 幂等 → 启动清理 | **0** | 只删点名包，另一根逐字节不动，标记回收 |

11 个主步骤 + 3 个负对照全部真实退出码 0。证据：`C2-385-PACK-REIDENTIFY-2026-11-15.md` §0、§2。

### 5.6 其它真机证据

| 项 | 结果 | 证据 |
|---|---|---|
| 音乐链真实 WASAPI 四态 | 真实端点 `扬声器 (Creative Pebble Pro)`；会话三态（active / muted / inactive）机制本体覆盖 | `D4.5-B1-MUSIC-2026-11-14.md` §3.1 |
| 音乐链**真实播放器**四态 | **blocked**：本机没装任何已登记播放器（`/d/CloudMusic` 是下载目录、注册表无 `CloudMusic`、进程表无播放器），四态各留一份输出这一步**没做** | 同上 §7 |
| 音乐相关 issue #404 / #405 | **本机未复现**（实测每拍 1.35 ms，与"CPU 100%"差 2 个数量级） | `D4.5-B1-MUSIC-CPU` §8.4 |
| DSH 真进程 | `run_real.py` **44/44 PASS**、`run_real_dsh.py`（真 dsh CLI + 隔离 `DSH_HOME`）**7/7 PASS**，均 exit 0 | `D4.5-B2-DSH-V2-2026-11-14.md` §5.1、§5.2 |
| 网络真端点 | 真实 `api.github.com` 解析到受信 CDN；两条路各取前 1 KiB 都是 `206`、`sha256` 一致、头 8 字节 `4d5a5000`；不存在的 tag 解析失败后回落原 URL（0.64 s） | `D4.5-B4-B5-NETWORK` §8（`logs/probe-github-*-REAL.log`） |
| 死代理 | 改前 0 个请求 + `URLError`；改后 1 个请求、body 完整、200、钉住直连 | 同上 §8.1 |
| 不可逆操作确认框 | 真窗口真点击：修前 4 failed（#447）/ 5 failed（清空），修后 5 passed / 5 passed；消融"恒放行"重新变红 | `D4.5-C2-447-CONFIRM` §2、`D4.5-C2-CLEAR-CONFIRM` §2 |
| 界面截图 | 批 A 9 张截图（`evidence/45/c3-ui-review/batch-a/`） | `D4.5-C3-UI-BATCHA` §6 |

### 5.7 无法自动验证的能力（明说，不沉默）

**Astra 测试矩阵 18 个「4.5 必跑」场景的已执行数 = 0**（2026-11-15 D5 终审点出：
`ASTRA-HARNESS-TEST-MATRIX.md` 是派工单与判据设计，全仓除该文件与 `RELEASE-KNOWN-LIMITATIONS`
L18 外无任何 `scenarioId` 运行记录）。因此 `HARNESS-PRODUCTION-STANDARD` §5 的**通用能力扩展验收
尚未在真实 provider 上跑过** —— 本报告与本批任何一份报告都**不得声称"通用能力已验证"**。

---

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 全量 pytest | `QT_QPA_PLATFORM=offscreen python -m pytest -q` | **17355 passed / 20 skipped / 0 failed**，3689.64 s（`final-pytest/run5-clean.log`） |
| Rust 全量 | `cargo test --workspace` | **896 passed / 0 failed**，82 段，exit 0 |
| 契约一致性 | `cargo run -p xtask -- check` | `PASS: no drift found`，exit 0 |
| 架构红线 | `pytest tests/test_architecture.py` | 22 passed（D5 §附录实跑） |
| 交付证据纪律 | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pr_report_discipline.py -q` | **exit 0，`483 passed`**（本文件落地后实跑；加本文件之前是 `481 passed`，本文件带两条参数化用例） |
| 各批聚焦门 | 见各组报告「绿证」节 | 例：A7 `pet-rpc` 25+12+3+47、B4/B5 55 文件 **1291 passed**、C3 批 B **369 passed**、C4 P2/P3/P4 见报告 |
| 先红后绿 | 各批均为"红 → 修 → 绿"，红证原文逐条留在报告里 | 例：A4/A5 `reasoning_content` 400、C1 裸 hex 摘要、C3 批 A 附件 chip |
| 消融 | 关掉机制必须重新变红 | 例：B2 每个机制单独拆掉（§4.3）、B4/B5 §10.4、C2 两批消融 |

---

## 七、已知限制与后续

**发布口径（最重要）**：`D5-FINAL-REVIEW-2026-11-15.md` §1 的总裁决是「**不通过**」，理由**不是代码行为不对**
（本轮新改六处逐条读源码都站得住，无 P0、无改动引入的 P1），而是 `RELEASE-KNOWN-LIMITATIONS-2026-11-14.md:38`
把 Astra 测试矩阵当成"通用能力证据"引用（D5-1，P1，**唯一挡发布的一条**）。D5 §9 复审确认三处文案已按裁决改到位
（矩阵已明确写成"规划/未执行"），**但本报告不把"改完文案 ⇒ 可以发布"写成结论** —— 那是决策方的事。

| # | 项 | 状态 | 出处 |
|---|---|---|---|
| 1 | Astra 矩阵 18 场景 | **执行数 0**，不得当覆盖证据 | D5-1、D5 §9 |
| 2 | `concurrent_finalize` 的 `database is locked` | **已隔离**，根因类别已证明、具体持锁连接未证明 | §4.3 |
| 3 | 畸形工具参数重试 | 6/6 是**回归证据**（改动没让正常路径变差），**不是"重试救回了失败"**；真实命中样本 **0 条**，不得声称提升成功率 | `D4.5-PROTOCOL-RETRY` §7.3 |
| 4 | 音乐 #404/#405 | **本机未复现** | §5.6 |
| 5 | 真实播放器四态 | **blocked**（本机无已登记播放器） | §5.6 |
| 6 | D5-2 `cache_epoch` 不变性只在单回合成立 | P2，建议 5.0 或下次动该文件时修 | D5 §1 |
| 7 | D5-3 `evidence_ref` 无长度上界（schema `maxLength:512`） | P3/P2 级，当前可达路径上不触发 | D5 §1、§8 |
| 8 | D5-4 / D5-5 审计措辞与文档低报 | P3，不改决策路径 | D5 §1 |
| 9 | frameseq 94/106 世代消失 | 归因为**环境/取证问题**，"谁"未钉死 | §2.8 |
| 10 | `verify_installer.ps1` 四变体门禁 | **不跑是结论，不是欠账**（D5 建议直说） | D5 §6.1 |
| 11 | 本批整体 | 工作树未提交（在途 750），**未 push、未开 PR** | `git status` |

---

## 八、风险与回滚

- **影响面**：本报告本身**零产品行为改动**（只新增这一个文件 + `docs/INDEX.md` 一行）。
  它汇总的那批改动分散在 §二 的 11 组里，每组的影响面与回滚口径写在各自报告的「风险/未覆盖」节。
- **开关与迁移**：本批**没有新增用户可见偏好键**（A7 裁决明确"不新增无消费者的键与开关"；
  A9 复用用户已做的视觉路由选择；A1 只有契约内的新写法）。唯一的默认值变更是
  `retentionEvents` 100 000 → **10 000**（`D4.5-A7-RETENTION-DECISION`）：回滚只需把默认值改回，
  但**盘上已有数据不会被删**（prune 算法未改，撤销只是不再提前收）。
- **回滚**：按组 `git checkout --` 或 revert 对应文件即可；没有落盘的迁移态、没有一次性数据库改写。
  Harness 的契约 baseline 摘要随契约同步更新，回滚契约时必须**同时**回滚
  `crates/pet-types/baseline/contracts-semantic-baseline.json`，否则 `xtask check` 会红（这是特性，不是缺陷）。
- **本报告的回滚**：删掉 `docs/PR-REPORT-4.5-HARNESS-SUITE-2026-11-15.md` 与 `docs/INDEX.md` 里那一行即可；
  `tests/test_pr_report_discipline.py` 会因"没有生效日之后的报告"而红（该断言故意这么设计）。
