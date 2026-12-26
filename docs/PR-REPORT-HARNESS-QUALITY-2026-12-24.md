# Harness 真实质量、Kimi 兼容与整版验收报告（2026-12-24）

> 范围：4.5.0 累计工作树的最终质量收尾。工作树包含长期未提交改动，不伪称 commit 或干净基线。
> 当前状态：v11 联合候选。引擎 SHA-256 为 `c892badc174cdd20ea806daee25b186fc851eb597150fdb3291e1fabb6440949`，源清单 treeSha256 为 `bb6ecf70408da492f7123917ac54e91bc790f1fa75af3c57ed45721b72e18d2d`；Rust 全量与 Windows 整版已通过。非鱼群 S9/S10、Recall 和复合工程已验收，鱼群三组交错 A/B 已确认 reviewer 空转成本下降，但 S9 两版外部通过率均为 2/3，不能宣称质量稳定。整版 UI 的 31 文件补丁 `18d26439bee30e6d47ecce06d88b228d9bb586b57ac1c559a49b2d099bf81b99` 已合入主树，独立复核 clean。Python 最终全量正在执行，结果以 `final-python-all-final.log` 为准。
> 累计变更清单：`.scratch/45-release/final-pr-acceptance-20261224/delivery/{python,rust}-{numstat,status,diffstat}.txt`。

## 一、核心特性

本批以真实任务暴露的通用 Harness 问题为输入，收口模型兼容、压缩恢复、提醒与 reviewer 成本、恢复与交付探针、模型设置和整版 Windows 产品行为。场景只作为探针，不包含奶娃、便便等作品的专用提示词或模板。

| # | 能力 | 实测结果 |
|---|---|---|
| 1 | Kimi 订阅 API / K3.2 High | 真实工具请求已打通；Recall、S9/S10、复合工程均自然结束 |
| 2 | 严格工具 schema | 根对象、条件分支、嵌套 enum 与快照外 schedule 均有显式类型和递归门禁；独立复核 clean |
| 3 | Recall | 3 次真实压缩后，首次查询即返回含完整审计编号的原始行；1 次 Recall、总计 9 请求 |
| 4 | reviewer 成本与消费 | S10 为 1 个自动 reviewer；S9 首轮 F1 促成真实编辑后，才对当前候选进行第 2 次复核，没有同候选空转；无效 U/N 裁决不触发返工 |
| 5 | 提醒 | 按触发身份去重，普通低收益 narrowing 退出默认路径；机制配对字节 5440→1543（−71.6%） |
| 6 | 整版 UI | K3.2 恢复版正式入口、模型供应商、思考档位、多模态和上下文覆盖接入真实后端；Windows 九步全过 |

**不变量**：不恢复父预算硬保护、U/N 强制裁决门或默认低总墙钟/请求上限。共享池仍是软预约、池为实际边界；真实 idle 看门狗和用户显式超时保留。没有独立验证判据时如实显示未独立核验，不把进程退出码或测试数量冒充整体审美质量。

## 二、修改文件说明

累计分支含数百个既有改动文件，逐文件增删以交付目录中的 `numstat` 为准。下表列出本轮最后收尾直接触及的文件；增删为当前工作树相对其 Git 基线的累计值，不把全部行数归功于最后一轮。

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `crates/pet-tools/src/goal_criteria.rs` | +17 / −16 | 目标验收枚举显式类型，避免严格 provider 拒绝 |
| `crates/pet-tools/src/goal.rs` | +7 / −7 | `goal.update.status` 显式字符串类型 |
| `crates/pet-tools/src/tasks.rs` | +989 / −191 | `task.spawn` 根参数声明 `type=object`；保留软预约与共享池语义 |
| `crates/pet-tools/src/doc.rs` | +819 / −156 | 4 个条件 schema 节点显式对象类型 |
| `crates/pet-tools/src/schedule.rs` | +319 / −7 | 快照外 `schedule.create` 5 个节点类型与三动词递归反例 |
| `xtask/src/snapshots.rs` | +114 / −0 | 实时工具声明递归严格校验，含纯组合根与嵌套反例 |
| `contracts/tool-schemas.expected.json` | +274 / −146 | 重新生成实际工具声明快照 |
| `crates/pet-store/src/schema.rs`、`crates/pet-store/src/lib.rs` | 见 Rust numstat | 为子分支声明增加部分表达式索引，旧库重开幂等补建；不改变可见性坐标语义 |
| `crates/pet-harness/resources/delivery_probe.py` | 新文件 | 真实子步同步心跳、GPU/系统浏览器、idle 监督与部分证据 |
| `crates/pet-harness/tests/delivery_probe.rs` | 新文件 | 冷启动、慢清单、真卡死、真实浏览器和缩放 idle 反例 |
| `pet/assistant/k32_ui/`、`pet/assistant/entry.py` | 见 Python numstat | 恢复版整版 UI、设置页和真实后端接线 |
| `pet/assistant/ai_settings.py`、模型设置相关模块 | 见 Python numstat | 用户能力覆盖、思考档位、多模态、上下文与 CAS 恢复 |

### 未改动

- 不修改 S3–S10 的任务目标、原始参考图或验收阈值来制造通过。
- 不修改真实 `D:\dsh-pet` 部署或 HKCU 卸载登记。
- 不重新引入已撤回的父预算保护和 U/N 硬门。

## 三、实现要点

- **严格 provider 子集**：快照生成和 `xtask check` 都先验证实时工具声明；根 `parameters` 无条件要求对象类型，嵌套 `properties`/`items`/`enum` 也检查类型。`schedule` 不走该快照，因此在所属模块保留同规则递归测试。
- **Recall 精确命中**：保留真实 UTF-8 偏移、跨窗口与多词命中，模型首次 `about` 查询即可取回原始行，避免命中后继续分页。
- **提醒与 reviewer**：提醒按触发身份去重；自动复核跳过只适用于无路径收窄、模型已显式取回且覆盖当前持久候选的报告。无效裁决写 `review-adjudication-unconfirmed`，不推翻交付。
- **探针**：默认无总墙钟自限，以真实文件/截图/日志进展驱动 idle 监督；测试在导入真实脚本前先写启动心跳，真卡死仍同步停止心跳并被杀。
- **UI**：模型能力允许用户显式覆盖，空 `/models` 不再被解释为“不支持”；所有模型文档继续走既有 CAS 写链，密钥只走 OS 凭据引用。

## 四、性能分析

环境：Windows、Python 3.13、Rust 当前工作树、真实 Kimi `k3.2-flash` High；不同模型和渠道的结果不合并为因果排名。

| 指标 | 实测 | 解释 |
|---|---:|---|
| 提醒机制配对字节 | 5440→1543，−71.6% | 相同机制夹具；重复 checkpoint 消失 |
| Recall 恢复 | 3 次压缩、1 次 Recall、9 请求 | v4 Kimi；旧低价 DS 为 9 次压缩、13 次 Recall、26 请求，只作分渠道对照 |
| 鱼群真实 store 回放 | 少 17 次子任务请求、226,612 total tokens | 已取回且覆盖当前候选的重复自动复核被跳过 |
| S9 | 128.05 秒、16 个有 usage 的 model message、2 个自动 reviewer | 首轮 F1 促成负责人归属修正后才复核当前候选；外部事实核对通过；无独立判据所以 `delivered_unverified` |
| S10 | 64.013 秒、9 个有 usage 的 model message、1 个自动 reviewer | `completed_verified`，外部 pytest 2/2 |
| 复合工程 | 80.468 秒、11 请求 | 外部 pytest、七项行为探针、steering、只读 `/btw` 全过 |
| 长历史投影 | 100 次 / 4000 事件：1762.83ms→216.34–260.80ms | 子分支声明部分表达式索引消除全 session 扫描和临时排序；原 <1200ms 断言未改 |

新增网络只发生在用户选择的模型请求和明确联网工具；Recall、提醒去重和 reviewer 门控减少冗余请求。心跳为现有探针生命周期的同步追加写，无后台心跳线程。长历史索引在普通 `branch` 事件写入时同步维护，非 branch 事件不进入该部分索引；查询计划由全 session 扫描加临时 B 树变为 `SEARCH events USING INDEX branch_fork_declaration_child`，100 次重新 prepare 的独立 SQL 探针为 665.67ms→4.25ms。fork/cut/clear/retention、迟到事实与读取失败语义不变，主控相关分支测试全部通过。

## 五、实机运行记录

当前联合实测引擎：`32fea3e273352c425022cf51902c4c26ab9b83b018b9225182ed20875952f58e`。v5 完成真实模型与 Windows 验收；v8 的源清单按当前源码树 verify 通过（4703 文件，treeSha256 `80ab305cdcfd031e951243b5b998b70dc060731b33f34af2755e0effa5a944ec`），且二进制与 v5 逐字节同 SHA，因此没有重复消耗相同字节的模型和 Windows 验收。

- **真实 Kimi 失败现场**：旧候选先后返回 `independence: type is not defined` 和 `tools.function.parameters.type is required and must be "object"`。修复后同一订阅 API、High 思考、真实工具表成功。
- **Recall**：`recall-live-k32-20261224T233225.json` 的全部检查为 true；最终回答完整包含 `AUDIT-UVTS-3ZG5-C7MB-SQAZ`，reasoning tokens 非零。
- **S9/S10**：S9 保留原文事实、数字、负责人、路径和时间点，5 项待办齐全；首个 reviewer 的 F1 促成“王说”不再被直接推断为执行负责人，编辑后才出现当前候选的第 2 个 reviewer。S10 修复 `price - price * pct / 100`，主控外部 pytest 2/2。
- **复合工程**：`k32-after-kimi-nonfish-v5-20261224` 为 `accepted` / `completed_verified`，原始 SPEC 和测试未改，外部 pytest 与七项行为探针全过。
- **Windows 整版**：九步全部退出 0；DPR 1/1.25/1.5 各 65/65，完整产品 82/82，两个矩阵各 7/7，退出无残留引擎。主控查看了本轮空态、模型设置与鱼群实图，未见旧调试面板回退。
- **失败路径**：无验证命令的 S9 如实返回 `delivered_unverified`；无效 reviewer 裁决只记录 unconfirmed，没有额外重写或伪报 verified。

## 六、测试与验证

| 门 | 命令 / 范围 | 结果 |
|---|---|---|
| 工具库 | `cargo test -p pet-tools --lib` | 504/504 |
| schema 反例 | `cargo test -p xtask strict_tool_schema_validation`；schedule 聚焦 | 全过 |
| 契约 | `cargo run -p xtask -- check`；`cli_replay_record` | PASS: no drift found；7/7 |
| 声明基线 | `goal_tool_declarations_and_prefix_size` | 34 工具；严格类型显式增加 128 字节，基线 43,986，聚焦通过 |
| 探针 | `cargo test -p pet-harness --test delivery_probe -- --test-threads=4` | 38/38 |
| 鱼群 | `fish_review` lib；`fish_delivery_evidence` | 15/15；1/1 |
| 静态 | `cargo clippy -p pet-tools -p xtask --all-targets -- -D warnings` | 通过 |
| Python 静态 | `python -m ruff check pet tests scripts` | 通过 |
| Python 全量 | 第一片 5914 通过；第二片复跑 5473 通过 / 0 失败；第三片 5834 通过 / 1 失败且该 flight pacing 用例隔离通过，仍需整片复跑；第四片进行中；v5 隔离崩溃族 3/3 | 最终结果待追加 |
| Rust 全量 | `cargo test --workspace -- --test-threads=4` | 当前仅长历史性能用例失败，修复后复跑 |
| 独立复核 | 未参与实现的 K3.2 检查 schema、探针、分支索引和真实失败 | schema clean；长历史索引 clean |
| PR 报告纪律 | `pytest -q tests/test_pr_report_discipline.py` | 517/517 |

## 七、已知限制与后续

- 最终联合指纹、长历史性能结果和剩余全量结果必须在交付前回填；在此之前不宣称全部完成。
- 当前实机以 Windows 为主；macOS、Linux、物理双屏和 mixed-DPI 不能用本报告替代。
- 安装验收被真实 `D:\dsh-pet` 的 HKCU 卸载登记按 fail-closed 规则阻断；未删除登记或绕过预检，未执行安装、升级或卸载。
- commit、push、PR 和 Release 仍需用户明确批准。

## 八、风险与回滚

工具 schema 只补充显式类型，不扩大工具权限。提醒与 reviewer 变更减少默认动作，不回写用户任务目标。模型配置沿用既有 CAS 和凭据引用，无新增明文密钥落盘。回滚应按文件逆应用对应改动并重建 Harness；已产生的会话、配置与凭据不需要删除。最终性能修复的可见性语义和回滚点随最终结果补充。


---

# 2026-12-26 4.5 离线候选收口、双变体产物构建与安装预检记录

## 背景与证据口径（2026-12-26）

本章记录 2026-12-26 上午至下午离线门禁、UI 文案回潮修复、双变体打包、包内校验与安装验收预检的真实结果。本章**不覆盖**上文历史候选记录，也不把旧候选的模型实测结果冒充为最终包内引擎的新模型实测。自当日用户 Kimi 月度额度达到约 96% 后，未再发起任何付费模型请求或 K3.2 子代理；本章全部为离线命令、本机真实进程和真实 Windows QPA 证据。

## 修改文件说明

PR 以 `origin/main`（`34d810b1eadd98d00e7cb9b3b51428a45b5bf03e`，与本地 `release/45-final` 的 merge-base 相同，本地领先 300 提交、落后 0）为基线。提交计划精确排除了 `real-shots/`（48 个截图/JSON 输出）、`wt_diff.txt` 和根目录未跟踪草稿 `p1-f4-final-review.md`（`.scratch/` 本已被 `.gitignore` 忽略），纳入全部跟踪修改与产品/测试/脚本/文档/资源目录下的新增文件：

- 纳入文件总数：**807**（其中新增文件 445 个、其余为既有文件修改/删除），合计 **+448,989 / -10,158** 行（含分支上已提交的 4.5 系列改动与本地未提交改动）。
- 逐文件 `added`/`deleted`/`new` 明细表保存在机器可读文件：`D:/dsh-pet-wt-main/.scratch/45-release/quality-fix-20261225/final-candidate-v15/pr-diffstat-summary.json`（`per_file` 数组）与精确路径清单 `pr-commit-plan.json`。以下按子系统汇总（`new` 为未跟踪新文件数）：

| 子系统目录 | 文件数（新文件） | 增行 | 删行 | 改了什么 / 为什么 |
|---|---:|---:|---:|---|
| `pet/assistant`（含旧骨架，不含 `k32_ui`） | 168（63 新） | +120,260 | 0 | 助手工作台后端、会话/历史分页与检索、附件账本、迁移预览、审批/问题卡、Goal/Recall、设置各页、定时任务桥与兼容面板 |
| `pet/assistant/k32_ui` | 32（32 新） | +49,718 | 0 | 正式入口 `K32RecoveredPanel`：大肥鱼工作台视觉、主对话/会话库/任务记录/设置、`/btw` 旁路栏、命令补全、决策坞与模型/权限/鱼群页；含本轮标签静默与失败卡详情过滤 |
| `pet/chat` | 24（0 新） | +19,035 | -1,730 | 对话自动压缩、场景扮演状态、全局记忆 v2c/v2d 与 dream 整理/撤销/软封存、会话 sidecar 索引与写盘队列加固、Python 工具链（保留给调度器与回退链） |
| `pet/` 其他（模块声明、跨屏、气泡、设置域等） | 39（5 新） | +10,575 | -4,405 | `module.toml` 声明与门控、`cross_screen_size_mode` 迁移、跨屏坐标/过缝/抛掷、槽档案降级提示、动作音效、气泡鼠标穿透、灵动岛自定义图标保留 |
| `pet/harness_client` | 14（5 新） | +9,414 | 0 | 子进程定位、命名管道/stdio 通信、监督与恢复、投影折叠与历史分页、reason-codes 契约 |
| `pet/scheduler` | 20（7 新） | +9,088 | 0 | 单 QTimer 动态重排调度内核、A1–A4 策略、确认卡、待办 tick 接管、`scheduleHost` 与回执 outbox |
| `pet/agent_link` | 3（1 新） | +2,710 | -1,727 | 离线桥插件本地复制原子安装、DSH 外部对话只读通道、OpenCode `/api/event` SSE（`opencode_stream.py`）与断流/归属修复 |
| `pet/screen_host` 与 `overlay*` | 4（0 新） | +2,234 | -1,493 | Overlay 屏宿主管理收拢、跨屏几何基准与抛掷归属 |
| `pet/music` | 1（0 新） | +975 | -87 | 逐进程 WASAPI 会话采样、统一唱歌门与歌词推算配合 |
| `tests/` | 452（223 新） | +207,570 | -430 | 覆盖上述新模块与回归的测试；本轮修正 mock `SecretStore` 未声明 `available=True` 的测试夹具，不改产品凭证保护 |
| `scripts/` | 10（1 新） | +6,284 | -199 | 构建派生 `packaging_datas.py`、`build_harness_bundle.py`、`source_manifest.py`、`ci_harness_registry.py`、安装与 CI 分片脚本 |
| `docs/` 与 `p1-docs/` | 30（18 新） | +9,160 | -61 | 4.5 发布说明草稿、PR 草稿、`CURRENT.md`、各批 PR 报告与契约文档登记 |
| 其余（`AGENTS.md`、`.github/workflows/pr-test.yml`、`packaging`、`tools`、`HANDOFF` 等） | 12（0 新） | +1,949 | -28 | 项目工程/临时目录纪律、PR CI 可选 Harness 源码检出步骤、无 chat 打包入口与记忆探针 |

补充：Rust Harness 源码位于独立工作树 `D:/dsh-pet-4.5/worktrees/harness-4.5`（不在本产品仓 `crates/` 内），本轮离线修复涵盖回合取消/部分输出/拒绝历史/Length 录放、Swarm 谱系与幂等合入、严格 schema、Goal 收尾、自动 reviewer 触发收窄、exec 围栏词法与验证候选池 LRU 等（逐批报告与补丁记录见 `docs/CURRENT.md` 和 `docs/INDEX.md`「PR 报告存档」）。本地该树尚无 git 远端、压在本地快照提交上的未提交改动较多，推远端前必须先把 Harness 源码推到 CI 可达远端并 pin SHA。

## 性能分析

测试与构建环境：Windows 11 x64（10.0.26300），Python 3.13.7，PySide6 / PyInstaller 6.22.2，Inno Setup 6.7.4；Rust 全量与 Clippy 使用 `CARGO_BUILD_JOBS=2`、`--test-threads=2`、离线模式（目标目录后来已按磁盘清理规则删除）；TEMP/TMP 全部固定在 `D:/dsh-pet-ci-temp-20261225`。下列耗时均为单次实测墙钟，**不用负载机器上的测试耗时外推产品延迟提升**；未跑耗时 A/B 的地方不写提速结论。

- Rust 离线门禁（`bash-mine4oiw` 任务记录）：2026-12-26 09:21:41 启动、10:24:26 前全部结束（约 62 分钟串行总墙钟，含 `cargo fmt`、全 workspace `--all-targets --no-fail-fast`、全目标 Clippy `cargo run -p xtask -- check`；编译目标复用了先前部分 target 缓存），结果全过。
- Python 四分片实测耗时与通过数（全部在 v15 stage exe SHA `75dfa6d4…` 下）：
  - 第 1 分片（14:16–14:41 整片重跑）：`5977 passed, 6 skipped`，pytest 报告耗时 **1504.90s**（日志 `python-shard1-r3.log`）。
  - 第 2 分片（12:22 轮整片）：`5507 passed, 17 skipped`，**1776.20s**。
  - 第 3 分片（12:22 轮整片）：`5858 passed, 14 skipped`，**1472.01s**。
  - 第 4 分片（12:22 轮整片）：`6545 passed, 5 skipped`，**1855.34s**。
  - 隔离崩溃族：3 条用例逐进程 `1 passed`（4.26s / 3.81s / 3.76s）；CI 独立族：webm 生命周期 **41 passed / 26.33s**，low-priority warm **27 passed / 33.64s**，frameseq **53 passed / 23.19s**。
- Windows QPA 实测耗时：K32 真实 Windows 文件 **66 passed / 24.52s**；整版 DPR1 13 步中的各脚本墙钟（按日志 mtime 区间）约 70–90 秒/步；连续操作流 DPR1 两组约 28–30 秒/组、DPR1.5 两组约 29 秒/组（详见 `qpa/logs/*.log` 与输出目录 `result.json` / `summary.json`）。
- 打包产物与启动烟测实测：
  - Inno Setup 6.7.4 压缩编译耗时：`webm` **127.766s**（日志 `package-webm-build.log`），`webm-chat` **129.062s**（日志 `iscc-webm-chat.log`）。
  - 产物体积：`webm-chat` setup **326,828,223 B（311.69 MiB）**、portable zip **382,847,004 B（365.11 MiB）**；`webm` setup **317,342,453 B（302.64 MiB）**、portable zip **371,772,411 B（354.55 MiB）**。包内 `pet-harness.exe` 约 42 MB（构建日志记录 42,003,968 B 的 cargo release 原始产物）。
  - `build_onedir.ps1` 自带首次启动烟测窗口出现耗时：`webm` 主窗口 **2.1s**、`--settings` **1.8s**；`webm-chat` 主窗口 **3.7s**、`--settings` **2.6s**。自写沙箱烟测窗口超时上限分别为 45s / 60s，实测均在 6–15s 内完成窗口确认与存活观察。
  - 历史长历史投影优化数据（旧轮次已测、未在本章重测）：100 次 4000 事件读取 1762.83ms → 216.34–260.80ms（详见前文与 `docs/CURRENT.md` 对应轮次记录）。

## 实机运行记录

在本机真实 Windows 桌面环境（非纯 CI/mock）执行，完整原始日志与 JSON 位于 `D:/dsh-pet-wt-main/.scratch/45-release/quality-fix-20261225/final-candidate-v15/`：

1. **UI 禁用核验标签回潮修复与失败卡过滤**：
   - 现象核查：正式入口 `pet/assistant/entry.py` 打开的 `k32_ui.K32RecoveredPanel` 中，`presentation.py` 的 `terminal_status_text` 把 `delivered_unverified` 和非失败 `unverified` 映射回旧话术，经 `turn_block.py` 与 `panel.py` 写进可见 `status_label`；旧 `test_assistant_k32_recovered.py` 把这句话写成了断言预期。`terminal_report.py` 的 `DELIVERED_UNVERIFIED_DETAIL` 还含「请以你的实际复核为准」。
   - 改动：`terminal_status_text` 对无判据交付返回空串，`turn_block.set_status` 空文本时隐藏标签（非运行初态亦隐藏）；取消/失败/预算终态先于 `unverified` 判断（防止失败标签被吞）；后台子任务拼接过滤空段；`backend.py` fallback 改为「已答复」（底栏原静默规则吸收）；`DELIVERED_UNVERIFIED_DETAIL` 仅保留「这一轮直接给出了答复，没有另外执行检查。」；`AGENTS.md` 规则同步更新。
   - 另在 QPA 实跑中发现失败卡 `failure_detail_lab` 显示引擎原始英文摘要（含 `fs.write`、`not_started`、`permission_denied`）：已改 `presentation.failure_notice_spec` 过滤纯英文及含原始工具名/内部码的详情行（中文主原因保留），并补 `permission_denied` 中文原因「这一步操作未被允许，未执行」。引擎内部 `delivered_unverified` 终态与产品凭证可用性预检**均未改动**。
   - 离线验证命令：`python -B -m pytest -q tests/test_assistant_k32_recovered.py tests/test_delivered_unverified_surface.py tests/test_assistant_harness_verification_inconclusive.py tests/test_assistant_delivery_notify.py tests/test_assistant_harness_delivery_notify.py` → **294 passed in 39.21s**；后续详情过滤增量后 `test_assistant_k32_recovered.py` offscreen **66 passed / 21.95s**、Windows QPA **66 passed / 24.48s**、Ruff 通过。
2. **Python 分片失败的根因与闭环证据**：
   - 第一轮失败含 10 条断言失败 + shard 1 `_ProbeThread.__init__` 原生访问冲突（`exit 3221225477`）；第二轮 10 条减为 1 条且 shard 1 不再崩溃。逐条归因显示失败均来自测试只 mock `SecretStore.set/get` 而未声明 `available=True`，撞上未提交的新凭证可用性保护（CI 本身设置 `keyring.backends.null.Keyring`）。
   - 修正测试夹具后（另将「在用模型不能删除」断言对齐 `model_list.py` 已移到 tooltip/badge 的现行设计），相关 10 个测试文件 + `test_config_key_migration.py` 整跑 **145 passed**，`test_assistant_first_connect.py` 整文件 **16 passed**；`test_config_key_migration.py`（含 `_UnavailableStore.get` 禁止调用的响亮失败契约）保持 **6 passed**，证明产品防护未削弱。
   - 最终分片覆盖：shard 2/3/4 在包含全部上述测试夹具修正后整片全过且此后零变化（mtime 核实 12:19–12:20 修改早于 12:22 启动，最后一处 14:15 修改仅属 shard 1），shard 1 随后整片补跑 5977 通过 / 0 失败。已在「验证状态」如实注明最后一次详情过滤发生在分片之后，推 PR 后由 GitHub CI 在最终提交上重跑全量。
3. **Windows QPA 13 步与主控实图抽查**：
   - 13 步结果：K32 66/66，product full DPR1 82/82，matrix DPR1.25 7/7、DPR1.5 7/7，e2e DPR1/1.25/1.5 各 65/65，continuous DPR1 A/B 与 DPR1.5 A/B 各 22/22（汇总文件 `qpa-rest-status.txt` 及各步 `result.json` / `summary.json`）。期间一次 matrix 1.5 焦点失败记录前台进程 `Kimi Code.exe`（PID 14196、`winIsActive=False`），排除外部抢前台补跑通过，未改焦点代码。
   - 主控用图像查看工具逐张打开核对了 `product-full-dpr1/01-first-screen-1440.png`（首屏头像/空态建议/权限顶栏正常）、`04-settings-models-1440.png`（模型设置供应商主从布局、在用徽标、无删除按钮）、`03-approval-dock-1180.png`（审批卡内联展开、焦点与按钮文案清晰）、`05b-btw-narrow-860.png`（860×580 下旁路内嵌、主消息区可滚未挤压）、`e2e-dpr1/dpr-1/real-07b-btw-two-rounds-real.png`（右侧旁路栏两轮、主线干净无核验标签）与 `continuous-dpr1-a/s2-02-fish-collapsed-1440.png`（子任务折叠卡人话计数）。
4. **打包、包内一致性与冻结模块表核验**：
   - `webm-chat` 由 `scripts/build_onedir.ps1` 完整构建（其自带 TTS、RapidOCR、DLL 链、窗口烟测全过，仅 `-Installer` 因默认路径找不到 ISCC 报错）；随后用机器上已安装的 Inno Setup 6.7.4（`D:\dsh-pet-4.5\evidence\45\r6-full\tools\InnoSetup6\ISCC.exe`）按脚本 `Get-InstallerArgs` 原参数编译 setup。`webm` 由原生脚本带 `-Installer -ISCC` 一次性完整构建通过。
   - 两包分别执行 `python -B scripts/build_harness_bundle.py verify --app-dir ... --no-receipt` 均 exit 0（含隔离 PATH 的 `doctor` 检查 `ok:true`、`quickCheck:ok`）。模块声明核对：chat 包 `pet/chat/module.toml` 与 `pet/assistant/module.toml` 均在，纯 `webm` 包两者均不在。
   - `source_manifest.py verify --manifest <包内 pet-harness.source-manifest.json> --root D:/dsh-pet-4.5/worktrees/harness-4.5`：两包均 `rc=0`、`treeVerified:true`（4713 文件，treeSha256 `63f254f8…`），包内引擎 SHA 两包同为 `d0dfb7342b2f91cd265cedd0447c16db5dc76b137db3e3154a4aced95acdc3fa`。
   - 产品源清单核验：`webm` 包 `dsh-pet.source-manifest.json` 对当前产品树 `rc=0`（2959 文件，`treeVerified:true`）；`webm-chat` 包（2958 文件）唯一差异是「树里有、清单没有：`dsh-pet-standalone-webm.spec`」——即后续构建 `webm` 时 PyInstaller 在仓库根目录新生成的 `.spec` 构建副产品（`AGENTS.md` 明确 `.spec` 为无人读取的生成副产品且 gitignore），无任何 `.py` 或产品源码差异。未为消除这条表象去删构建现场文件。
   - 用 PyInstaller `CArchiveReader` 直接读取两包主程序内嵌 `PYZ.pyz` 模块表：chat 包 3351 个模块，`pet.agent_link.opencode_stream`、`pet.assistant.k32_ui.panel`、`pet.assistant.k32_ui.presentation`、`pet.assistant.entry`、`pet.chat.memory_dream`、`pet.scheduler.service` 全部为 `True`；纯 `webm` 包 3072 个模块，`pet.assistant.*` 数量为 0、`pet.chat.*` 子模块数量为 0（仅有顶层前缀相近的 `pet.chat_reply_voice` 模块，非 `pet/chat` 包）。
5. **隔离 APPDATA 沙箱启动烟测与安装验收预检**：
   - 自写脚本在两包各自独立沙箱（APPDATA/LOCALAPPDATA/USERPROFILE/TEMP/TMP 全部指向 `D:/dsh-pet-ci-temp-20261225/core-v15-package/smoke-*`）启动 `--settings` 与无参主程序：两包两种入口均 `started_ok=true`、`got_window=true`，在保持观察期内进程存活未崩溃；`CloseMainWindow` 后 15 秒内未自行退出（`clean_close=false`，关窗驻留/确认策略），脚本超时终止主测试进程并核查沙箱/包目录子进程 `leftover_killed=0`、复核无 `dist-onedir` 下残留运行进程。用户真实桌宠 `D:\dsh-pet\dsh-pet-standalone-webm-chat.exe`（PID 22328）未被触碰。
   - 两变体分别运行 `scripts/verify_installer.ps1`（`-WorkRoot` 指定在 D 盘）：两者均返回 exit 1，原始日志（`package-webm-chat-install-verify.log`、`package-webm-install-verify.log`）显示在预检阶段抛出 `refusing to run: ... uninstall registration: HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{3424d6cc-...}_is1 (DisplayName=dsh-pet-standalone (WebM Chat))`。即脚本为保护真实安装拒绝任何会在本机覆盖/删除真实卸载登记的操作。运行后只读复查注册表：真实 `webm-chat` 卸载键仍 `PRESENT`、`webm` 卸载键仍 `ABSENT`；未删键、未提权、未绕过。**结论：安装/覆盖升级/卸载三项在本机均未执行，必须在干净 Windows VM 完成，不能计为通过。**
6. **静态与 CI 离线门禁复验**：
   - 全仓 `python -B -m ruff check pet/ tests/`：`All checks passed!`。
   - `python -B scripts/check_citations.py --check`：共 631 条，通过 533、**判红 0**、不可验证 34（不判红）、豁免 64。
   - Node 桥插件门禁：10 个 JS 测试文件 `node --test` 共 **63 tests / 63 pass / 0 fail**；`verify_import.mjs` 输出 `bridge zero-dependency smoke ... OK`。
   - `tests/test_pr_report_discipline.py` 517 项与 `test_docs_backlog.py` 合计 **525 passed**（本章追加前；本章追加后已再次复跑并记录于交付说明）。
7. **5.0 基线留档**：两包共用的包内引擎二进制、源清单、构建清单及 setup/zip 哈希与阻断状态已另存到 `D:/dsh-pet-4.5/evidence/45/final-4.5-baseline/`（含 `pet-harness.exe`、两份清单与 `baseline-info.json`），供后续 5.0 批与 4.5 最终引擎做同模型 A/B 基线。

## 测试与已知限制（2026-12-26 收口边界）

- **未完成项（不得写成通过）**：两变体安装/覆盖升级/卸载验收被本机真实 HKCU 卸载登记按 fail-closed 阻断，须干净 VM 补跑；tag 发布构建 CI 获取 Harness 源码的链路尚未接通（PR CI `pr-test.yml` 可在未设 `HARNESS_REPO` 时走快照/skip，但打 tag 前必须接通远端源码检出与 `PET_HARNESS_SOURCE`）；尚未 commit、push、开/重开 PR 或触发 Release。
- **模型质量验证边界**：v15 / 包内新 SHA 引擎未重新跑真实模型 S3–S6 长视觉场景；此前 v12–v14 模型结果只作历史候选参考。鱼群在长任务上的质量净收益、模型 reviewer 漏判长尾（如曾漏「决策人≠负责人」）、跨 provider 与非 Windows 长尾仍未证明。肥鱼助手与 Harness 在 Release 正文中已明确写为**仍处于测试阶段、未经大范围用户验证**并欢迎社区到 Issues 反馈。
- **登记到 5.0 批的内核策略与安全/防御欠账**：无判据默认落第五态收口策略、K32 `submit_turn` 未传 `verification` 参数、外部强杀恢复覆盖、`exec.run` 参数/嵌套路径拒绝摩擦归因（v14 S3 的 7 次 `not_started` 原始 `arguments`）、reviewer 与 Swarm 净收益、跨 provider/跨平台兼容长尾与防御 gate 净收益审计，以及未接线旧变体 `K32WorkbenchPanel` 清理，均已登记在 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md`「2026-12-26 5.0 批内核策略、安全性与防御欠账」节，不拿本轮 UI 标签静默或测试全绿冒充这些内核问题已解决。
- **其它未交付/覆盖项**：`/expert`、`/workflow` 运行时未启用；K32 正式面板未接会话重命名/删除与状态镜像；云端 OCR 未接生产；助手随桌宠同包更新、不能独立升级；SMTC 数小时连续播放累计 CPU、macOS/Linux 助手长任务实机、系统减少动态效果 OS 开关往返观察未在本批补测；#457 角色包状态显示反馈仍在跟进。沙箱烟测中 `--settings` 与主程序窗口 `CloseMainWindow` 15s 未自行退出（超时收口无残留），关窗驻留语义如与产品预期不符可后续单独复核。
