# PR 草稿：4.5.0（面向审查者）

> 本地草稿，尚未 commit、push、创建、重开或更新任何远端 PR。目标仓库 `MerZlin/dsh-pet-indesktop`。
> 正文以 `PR-BODY-START` 起始注释和 `PR-BODY-END` 结束注释标出，标记之间为建议的 PR 描述正文；其余为本地核对与阻断记录，不贴进 PR。
>
> 项目规范依据 `AGENTS.md`「Delivery evidence discipline」：PR 描述放摘要与证据报告链接，逐文件 `git diff --numstat`、「性能分析」「实机运行记录」完整内容放在登记的 `docs/PR-REPORT-*.md` 中，合并前补齐。

## 建议标题

`feat: 4.5.0 — 肥鱼助手与 Rust Harness 执行平台、定时调度与桌宠体验更新`

## 建议正文

<!-- PR-BODY-START -->

### 概述与基线口径

本 PR 主体是全新子系统 **肥鱼助手**（工作台 UI、`pet/harness_client` 与随包的 Rust `pet-harness` 执行引擎），同时包含 4.4 之后累积的定时任务调度、记忆整理、角色包二期与动作音效、DSH 桥离线安装与外部对话通道、跨屏坐标与尺寸策略修正，以及音乐/歌词/OpenCode/角色档案等一批缺陷修复。

变更口径为 **`v4.4.0` 发布提交（`59c8bda3d1078155564267fbcb34fff9d2d80aff`）到当前 4.5 端点的净差异**：

- 4.4 已有的能力不计新增：16 模块「功能」页与 `feature_activation`、现代菜单与菜单编排、设置 Ctrl+F、进程内多宠、基础跨屏（含 `allow_cross_screen` 与混合缩放跨屏基础形态）、全局记忆分层召回、场景扮演（场景卡与 `roleplay_scene`）、DSH 富状态与自定义 JSONL Agent、无损帧序列与素材包下载、onedir 与双变体、「看看屏幕」与「截图提问」及快捷键。
- 中间合入后又撤回、端点无净差异的改动不写入（如人设化思维链 `d4b37a07` / `23e68d75`）。
- 4.5 早期合入过 Python Agent 工具面，后经 `974192c9` 收口为「AI 对话交出 Agent 工具面，助手成为唯一消费者」，默认助手链路切到 Rust Harness。端点上 AI 对话本身不再挂通用 Agent 工具循环；Python 工具链保留给定时任务、显式 `off` 回退引擎与诊断/兼容路径。请按**端点架构**审查，不要把中间态 Python 工具层当成与 Harness 并列的新主链。

### 一、肥鱼助手与 Rust Harness（整体新模块）

以下都是同一个新模块的内部层，不是多个并列的新产品。

#### 1. 进程、协议与引擎模式

- Rust workspace（`pet-harness` 及 `pet-*` crates）与 Python 侧 `pet/harness_client`、`pet/assistant` 通过子进程 JSON-RPC 通信；契约与 `reason-codes` 由引擎导出并与随仓快照对账。
- `assistant_harness_engine` 默认 `pipe`（命名管道，一个 profile 一个服务，面板与 headless 共用），可选 `stdio`；`off` 为**显式回退档**（旧进程内引擎），只读旧 store，失败时不静默回落。可用环境变量 `DSH_PET_ASSISTANT_ENGINE` 显式覆盖。
- provider 密钥只经环境变量传给子进程（`DSH_PET_HARNESS_API_KEY`），不进 argv；产品侧密钥存系统凭据库（`pet/secret_store.py`），Harness 配置文档只存凭据引用。
- Qt 对象留在所属线程，跨线程回调走排队信号与生命周期/代次令牌过滤；引擎断线重连、关窗 detach、迟到响应归属均有守卫。

#### 2. 执行循环、上下文、目标与终态

- 回合准入、模型执行、审批、steering、取消与终态持久化分离，长工具操作不阻塞控制请求。被拒绝工具调用、Length 截断与中断部分输出（含 reasoning-only）按真实顺序落历史，实时与录放归一化规则一致。
- 长历史支持有界游标分页、自动/手动压缩与 Recall；压缩保留原始目标、硬约束与分支事实，live goal / steering 不被当普通历史折叠。Goal service 记录与当前对话目标区分；Goal 命令判据在 `check::run` 中取消时走统一终态/退休块。
- 计划模式走 `plan.update` 生成计划卡（无 `submit_plan`），计划勾选、目标进度与独立验证分离。引擎内部终态如实区分 `completed_verified` 与 `delivered_unverified`；当前正式 K32 回合块对无判据交付只展示答复正文、静默隐藏状态标签（本轮离线修掉 `k32_ui` 回潮的旧核验映射，并确保取消/失败/预算终态优先判断不被 `unverified` 吞掉），不伪装成 `completed`，详情也不把复核责任推给用户。

#### 3. 工具、权限与兼容边界

- 默认 Harness 工具面：`fs.read`/`fs.edit`/`fs.write`、`exec.run`、网页、视觉/OCR、记忆、MCP（每服务配置写 `mcp.json`，超时 0.1–120 秒）、技能、子任务与定时任务桥接工具。
- 权限三档与 UI 一一对应：`read-only`（只读）、`workspace`（工作区协作）、`host-auto`（完全开放，同写 `chat_agent_write_trust_mode=always`）。凭据目录与系统敏感目录**硬拒绝**而非“再问一次”。配置文档写盘走 CAS + `mutationId`。
- exec 围栏补齐 UNC、带空格路径、转义、正则 `.test/.exec` 等词法边界，真实越界保持 fail-closed，已放行参数回放零新增拒绝。
- **作用域边界**：`fs_move` 属于 Python `agent_tools.py` / `agent_write.py`（分步提交、备份、journal、撤销），只供定时任务 Python 工具表和旧引擎链；默认 Harness **没有** `fs.move`。`pet/agent_exec`（Job Object、环境允许列表、确认状态机、审计）同理，主要消费者是调度器与 `off` 旧引擎，不是默认 Harness 的执行器。

#### 4. Provider 与模型目录

- 多连接存储与 `/models` 拉取，支持 OpenAI Chat、OpenAI Responses、Anthropic Messages；图片、工具、思考档位、上下文窗口能力可查看/覆盖，模型身份与窗口参数取自同一配置快照。
- 随包 `pet/model_catalog/catalog.json`；针对严格 schema 渠道补齐递归 `type`（根/properties/items/enum）及快照外条件节点校验，`xtask check` 做同规则机检。

#### 5. 正式工作台 UI 与迁移

- 正式入口 `pet/assistant/entry.py` 实例化 `k32_ui/panel.py::K32RecoveredPanel`（大肥鱼主题工作台；动效遵循系统减少动态效果判定，offscreen 零动画路径不外推 Windows 实机减少动态结论）。
- 运行中 `Enter` 排队、`Ctrl+Enter` 插话（纯文本走显式插话）、Esc 停止；排队文字与附件在停止/失败后退回输入框，草稿持久化；引擎未就绪时的输入在重连就绪后自动发出。决策坞一次展开一张活跃卡，其余折叠切换，卡按自然高度在坞内滚动。
- 会话库（`Ctrl+K`）按标题/正文/工作区搜索；历史检索合并 Harness 转录与 blob，单轮超单页上限如实报无法定位。支持 `/undo` 文件撤回预检与确认、`retry` 重发上一条用户消息。附件有归属、哈希、账本引用与生命周期清理。
- 图片未原生送出时，**面板路径**在 worker 线程跑本机 RapidOCR 并标注 `ocr_text` 来源；headless 无本地 OCR 生产者，`ocr_cloud.py` **未接生产路径**，均不宣传。
- 旧数据迁移在助手设置「高级」内嵌 `MigrationSurface`（`harness_import.run` → `pet-harness import`）：默认只读 dry-run 预览、两次明确点击导入、服务在跑拒绝导入、迟到结果按令牌丢弃。
- **未接到正式面板、不作为交付能力**：会话重命名、会话删除、助手状态镜像（`assistant_mirror*`）仅接在旧 `panel.py`，当前 `K32RecoveredPanel` 未调用。

#### 6. 斜杠命令、`/btw` 与鱼群

- `commands.py` / `command_center.py` / `k32_ui/command_bridge.py` 绑定真实服务，`/` 面板显示可用性与原因。`/btw` 走 `session.sideConversation` 独立旁路谱系，支持多轮只读核对、独立取消与重启恢复，不写主会话、不生成子任务。`/expert`、`/workflow` 有入口但固定 `_available_runtime_disabled`（运行时未启用）。
- **鱼群（Swarm）**是助手内部能力，契约只有 `fishSchool.enabled`（缺省**关闭**）；开启后由 Harness 决定是否拆分并从已连接模型选子任务角色/模型。`task.resume` 绑定严格直接上一代与 workspace base（`StartedLineage` 校验，缺 base fail-closed），修复连续启动失败缺目录、先合入同字节误判 `StaleBase`、resume 误删父侧改动。`task.merge` 走 prepare → 权限 → recheck → 原子提交，`planDigest` 可省略由 prepare 回填真实摘要，消除盲猜摘要空转。
- 自动 reviewer 只在真实委派、用户显式要求或具体高风险证据下触发，无委派直接 Proceed；普通任务不固定多跑审查。鱼群与 reviewer 的收益分开看：reviewer 不是鱼群本体，鱼群在长视觉任务上的质量净收益尚未证明。

### 二、定时任务调度（`pet/scheduler`）

- **入口与归属**：右键菜单「定时任务」（`scheduler_panel`）在 `CORE_MENU_ACTION_IDS`（核心菜单项），总开关 `scheduler_enabled` **默认 `False`** 且在面板内切换。工具类动作经 Python `_build_registry` 使用 `pet.chat` 工具链（装配失败不缓存、记 `failed/tool_error`），因此工具类任务面向 `-chat` 版；纯提醒不依赖该注册表。调度器运行时接管待办 tick（`services/scheduler.py` 的 `TodoTickOwner` 单一归属状态机）。
- **内核纪律**：单 `QTimer` 动态重排（空闲不启动）、内存状态唯一真值 + 落盘快照、先 fsync 盖戳再执行、一个 occurrence 恰一条终态；失败/结果未知/自动暂停可见回报，锁屏与挂起接入在场状态机。
- **A1–A4 分级语义**（审查重点，易与直觉相反）：
  - A1 提醒 / A2 只读工具：可无人静默执行；A2 有外发能力时，无人且未勾 `allow_absent_egress` 则被 `egress_blocked` 拦截。
  - A3 写工具 / 记忆写 / 后台目标推进（`goal`）：要求人在场，到点**直接执行、不弹确认卡**。
  - A4 执行配方（`exec`）：要求人在场，**每次到点弹确认卡**。
  - 创建/取消必过确认卡（无确认面 `no_surface` 不执行），暂停/恢复不弹卡；`catchup` 仅静默类默认 `once_within_grace`，副作用类 `none`。来源 `turn_origin` 与归属身份硬隔离，不继承用户此前批准。
- **与 Harness 桥接**：`scheduleHost`（`harness_schedule_host.py`）用带每请求回包预留席位 + 1 个 `busy` 拒绝席位的有界线线程池承接 Harness 定时工具，按 turn 绑定并随退休撤销 owner；无工作区只放行 `scope=global` 提醒。定时推进目标（`harness_action.py`）、记忆写（`harness_memory_action.py`）与回执 outbox 走同一 `SchedulerService` 落账。

### 三、对 4.4 既有模块的修改

#### 1. 功能模块与声明打包

- 模块 16 → 17（新增 `assistant`，`requires=("chat",)`）。`feature_activation` v1→v2 经 `INTRODUCED_AFTER_V1` 只补 `assistant`，保留已关闭项与未知 id；三个读盘点共用 `_migrate_v1_to_v2`，只产生内存草稿、不在启动强制 `save()`。新装仍默认纯核心。
- 17 个内置模块全部带 `module.toml`（6 个声明专用目录禁止加 `__init__.py` 遮蔽同名 `.py`）。`module_manifest.py` 校验字段对账、直接子模块 `entry`、冻结态 `find_spec` origin、路径包含性、无环与大小上限；声明与静态表字段不一致导入期报错。
- `scripts/packaging_datas.py` 从声明派生三端 `--add-data`；no-chat 排除 `pet.chat`/`pet.assistant` 及其 `module.toml`（`module_present` 防 PEP 420 命名空间误判）。
- 功能页新增「一并开启」依赖提示与单卡「重置此项设置」；`quick_launch`、音乐等补回调执行闸，停用模块后旁路调用也拒绝。

#### 2. AI 对话、记忆与扮演

- **对话自动压缩**：`chat_auto_compact` **默认 `True`**（默认 40 条或 24000 字符触发、保留最近 12 条），修复摘要退役 `covered` 边界、场景身份隔离与清空后停摆。
- **扮演状态**：`roleplay_state.py` 维护场景与人物状态并接入存储/压缩，修复压缩回流、换场/清卡/清记录后旧设定复活。
- **全局记忆 v2c/v2d + dream**：语义融合与 `memory_remember`/`memory_forget` 红线闸；凭据防护覆盖写入、回显与播报；`memory_forget` 改为可逆软封存。`memory_dream.py` 提供合并/封存预览、事务与撤销（`memory_undo.py`）、跨进程锁与摘要校验；自动空闲整理 `chat_memory_dream_enabled` **默认 `False`**（默认空闲 3h、最小间隔 24h）。
- **会话存储与播报**：会话列表改 `.meta.json` 轻量索引与分页，写盘走队列与序号水位；助手回复退出进程级 AI 完成广播、失败/停止终态落盘；结构化干活播报（固定角色大肥鱼、凭据闸、尊重免打扰）；助手已运行时再次点入口唤起已有窗口并反馈（#359）。

#### 3. 角色包与动作音效

- `pack_runtime.py` 与角色包页：支持启停（切 `active.json` 指针，不删文件）、同产品线「可更新」版本徽标与更新、暂停/继续下载、重试、一键下载全部。运行中的包禁止删除；运行期删除登记为下次启动清理，待删标记放包目录外、可取消、按真实路径校验、失败留标记重试。
- **动作音效**（`action_sound*.py`，#344）：只收 PCM16 `.wav`，复用 `click_sound.play_sound`。三层映射：`character.json` `sounds` 清单（安装事务内校验，缺文件/摘要不符 fail-closed）→ 包内 `sounds/` → 用户 `<配置目录>/sounds/actions/` 覆盖。默认关、音量默认 0.70；语音 > 点击 > 动作音效，语音忙/点击保护窗/唱歌活跃时让路，有冷却与最小间隔，免打扰不响。

#### 4. 跨屏、Overlay 与槽档案

- `cross_screen_size_mode`（`keep` 保持大小 / `follow` 跟随缩放）存于主配置：出厂 `keep`，老配置缺键迁移 `follow`；设置行仅在开「允许桌宠跨屏」时出现，且仅 overlay 单合成窗拓扑可用（非 overlay 置灰）。
- **混合缩放跨屏不是本版新增**（4.4 前已有基础形态）：本区间去掉单独试验开关，直接随 `allow_cross_screen` 生效，并修跨窗坐标基准、过缝走廊、抛掷屏幕归属（碰撞 `THROWN` 不改归属）与尺寸换算。用户已在真实双屏混合 DPI 按契约 §9 实测通过（`MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` §8）。
- Overlay 宿主收进 `pet/screen_host/`，AppShell 服务装配拆入 `pet/services/`，`window.py` 与 `chat` 骨架按职责拆分（结构守卫与单向行数预算保留）。
- #358 热切换先释放旧库 clip；#364 单槽档案损坏只让该槽空闲、不改写原文件、诊断带槽号/路径/原因（`migrate_slot0_profile` 其它异常状态仍 fail-closed），`overlay-active-pets.json` 损坏先备份再替换并可见报告。

#### 5. Agent 联动、DSH 收敛与 OpenCode

- **桥离线安装**（`bridge_install.py`）：去 pnpm/npm/registry，随包零依赖桥复制到 profile `node_modules` 并登记 bundles，装前后摘要校验、两步 rename 原子替换与回滚；旧链接安装自动迁移成本地副本。安装/自检/卸载全程持 `<profile>/.config-write.lock` 跨进程锁，遵循「装先副本后清单、卸先清单后副本」。
- **外部对话只读窗口**（`dsh_channel.py`/`channel_dialog.py`）：右键 **Agent 联动 → 外部对话…** 与设置页对应行双入口。按 profile 启用（默认全关，写无 token 的 `.dsh-pet-channel.json`），重启 DSH 拉起桥内 SSE 通道。只读订阅、无发话/审批回写路径，内容只进内存不落本地会话库、不改权限，token 仅走请求头；关窗停订阅并回收 worker。no-chat 版不订阅实时投影（显示不可用），启停与状态刷新仍可用。
- **DSH 状态收敛**：`DshMonitor` 在线判据改为端口可达 / 桌面进程在 / 桥目录 180s 内有写入三腿判定，headless 不再误判离线；桥异常每代次可见报告一次、不自动替未注册 profile 安装；锁存超时按 interaction identity 精确关闭对应 writer 的卡；`EventIdentityLedger` 负责摄入去重与代次清理。
- **OpenCode v2.6.7（#469）**：`opencode_stream.py` 接 `/api/event` SSE 并保留旧 `event` 表与 JSONL 兼容；断连后按 `session_v2` 持久事实校准，修复断流假完成、中止误报成功、错误跨会话污染、子代理残留忙态与归属竞态；非托管仅按新鲜活动告警、相对 `OPENCODE_DB` 路径与失败文案已修。

#### 6. 音乐、歌词、桌面细节与 Linux

- 唱歌动画与歌词统一播放/静音结论，叠加逐进程 WASAPI 音频会话判断（`music/audio_sessions.py`）；SMTC manager 复用（#468）；峰值采样移到后台探针并修 COM 跨公寓复用（#355）。
- 歌词：汽水音乐位置冻结识别与本地估算降级（#338）、LX-Music 事件驱动外推与 `playback_rate` 倍速推算（#417）、过滤首行作词作曲元信息并加强缓存校验。
- `sound_winmm.py` 跟随默认渲染设备切换（#315）；周期自言自语朗读 `self_talk_periodic_speak` 默认关（#347）；自言自语 GIF 用 `QMovie` 播放并设 12 MiB / 600 帧 / 1024 边长预算（#353）；新增「气泡鼠标穿透」`bubble_click_through`（默认关、仅 Windows 可开，#367）；灵动岛图标下拉对自定义 `img:` 值补合成项防止保存被冲回 `auto`（#400，未新增选图按钮）。
- Linux 固定 `container: ubuntu:22.04` 构建（glibc 2.35 / `GLIBCXX_3.4.30`）并用 `scripts/check_elf_symbol_floor.py` 硬门（#432）。
- 启动懒构建设置域、预热分片；发布包内置素材只带核心动作闭包（idle/move/turn/click/drag）并验完整性，CI 拒绝 `-KeepDevAssets` 跳检。安装器升级先清 `{app}\_internal` 再铺完整 payload（含顶层 exe），保留 `{app}\characters\` 与用户数据；`verify_installer.ps1` 对真实卸载登记 fail-closed。

### 兼容、回滚与审查重点

- **迁移与回滚**：配置迁移均为读时迁移、不在启动强写盘；不保证 4.4 二进制能读新版助手/Harness 数据库。回滚代码前需备份用户数据目录；卸载保留用户数据，不会自动还原数据。`off` 回退引擎不自动合并 Harness 会话。
- **发布策略**：肥鱼助手当前随桌宠同包更新，不含独立版本化/热更新（后续需先稳定 Host API、协议协商、兼容矩阵与回滚再拆）。
- **建议审查重点**：
  1. Harness 进程/会话生命周期、取消与迟到回调归属（尤其关窗 detach、断线重连、Goal 取消收尾）；
  2. 权限三档与凭据硬边界、exec 词法围栏、CAS 写盘不制造幽灵授权；
  3. Swarm `resume` 谱系 base 校验与 `task.merge` 幂等/冲突合入是否误伤父侧文件；
  4. 调度器 A3 不弹卡直做、A4 每次弹卡、无确认面 fail-closed 与 `scheduleHost` 线程池回包预留；
  5. `feature_activation` v1→v2 与 `cross_screen_size_mode` 迁移默认是否保持老用户观感；
  6. 打包声明派生、no-chat 模块隔离、安装器 `_internal` 清理边界与 Harness CI 源码固定（见下方阻断项）。

### 验证状态与证据边界

按项目规范，完整逐文件 `git diff --numstat`、性能分析与实机记录放在 `docs/INDEX.md`「PR 报告存档」所列报告中（本轮主线汇总：`docs/PR-REPORT-HARNESS-QUALITY-2026-12-24.md`；跨屏契约：`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`；另有 `PR-REPORT-MEMORY-V2D-2026-10-24.md`、`PR-REPORT-DREAM-REVIEW-FIX-2026-10-23.md`、`PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` 及各 `PR-REPORT-SCHEDULER-*`）。**合并前必须在最终提交基线上补齐并核对，下列未勾项不虚勾。**

已有证据（对应各自候选与范围，不外推）：

- **#468 SMTC**：主树音乐/歌词族 758 项通过；真实 WinRT 探针 0 活跃会话下采样与选择各 2500 次均只 `request_async` 1 次、`NPSMSvc` CPU 增量为 0。未覆盖数小时播放累计 CPU 与服务重启。
- **#469 OpenCode**：独立审查多轮拦截并核销假完成/误报成功/子代理残留忙态后判 clean；主树相关 415 项通过，真实 OpenCode v2.6.7 Manager E2E 17/17 通过。
- **Harness 模型实测（v12–v14 历史候选，非最终 v15 SHA）**：非鱼群/鱼群 S9/S10、非鱼群复合工程（外部 pytest/行为探针/steering/只读 `/btw`）、Recall、显式委派触发 reviewer、两代合入与 `task.resume` 有通过样本；无独立判据任务如实落在 `delivered_unverified`。
- **长任务与鱼群边界**：v11 S5/S6 鱼群长任务为 `turn_verification_inconclusive`，请求开销明显增加但未证明质量净收益，部分非阻断产物缺陷属模型侧；v13/v14 长视觉复验因模型额度边界部分中止，v15 尚未重跑这四条场景。
- **UI 与跨屏**：UI 高频批次 512 项检查（offscreen 与 Windows QPA）与整版多 DPR 实图通过并经主控查看；混合缩放跨屏用户真机实测通过。
- **禁用核验标签离线修正**：`k32_ui` 回合块标签对无判据交付静默隐藏、`DELIVERED_UNVERIFIED_DETAIL` 去掉把复核责任推给用户的措辞后，相关 5 个 Python 测试文件 294 项 offscreen 全过、Windows QPA 控件显隐聚焦 2 项通过、Ruff 通过。仅改 UI 呈现与详情文案，引擎内部无判据收口策略未改。
- **门禁修正**：`fish_review` 一项长 TEMP 并集期望多加 1 已仅改测试计算并保留 Dropped/64 KiB 断言；回放 1 token 漂移为跨进程工具 ID 长度差，修测试不变量后连过 25 次。未放宽产品权限、预算或阈值。

门禁与产物状态（截至 2026-12-26 本地候选；远端 CI、干净环境安装与 tag 构建链接通未冒充完成）：

- [x] 固定 Harness 源码（treeSha256 `63f254f86970517ab32bde29622824e419460b1e4bef0cc784ea18e70ccddbec`，4713 文件）Rust `cargo fmt --check`、`cargo test --workspace --all-targets`（364 个测试目标 `test result: ok`、0 失败）、全目标严格 Clippy（`-D warnings`）、`xtask check`（`PASS: no drift found`）全过。
- [x] 同一 v15 stage exe（SHA-256 `75dfa6d47e36483689a4f9c3e53ecfe435b3dbdfbba807c134ab332ed91d5314`）下 Python 四分片、隔离崩溃族与 CI 独立族通过：第 2、3、4 分片在 12:22 轮整片全绿且其后零变化（5507 / 5858 / 6545 通过），第 1 分片于 14:41 轮整片重跑 5977 通过 / 0 失败，四分片合计 **23,887 通过**；隔离崩溃族 3/3；CI 独立族 webm 生命周期 41、low-priority warm 27、frameseq 53 全过。如实边界：上述分片之后仅改了 `k32_ui/presentation.py` 的失败卡详情过滤，其覆盖测试 `test_assistant_k32_recovered.py` 在 offscreen 与 Windows QPA 各 66/66 通过，且后续完整 QPA 13 步在同一未变源码上全过；推 PR 后 GitHub CI 会对最终提交代码重跑全量。全量 Ruff、引用门（0 判红）、Node 桥插件 63 项与零依赖门禁均通过。
- [x] Windows QPA 13 步全过（均在 14:55–15:01 同一未变产品源码与 stage exe 窗口内完成，关键实图已由主控查看）：K32 66/66、整版 DPR1 82/82、矩阵 7/7 × 2、e2e 65/65 × 3、连续流 22/22 × 4。其中一次矩阵焦点项失败详情记录外部前台进程为 `Kimi Code.exe`（PID 14196，`winIsActive=False`），属外部抢前台，未改产品焦点逻辑，排除干扰补跑通过。系统减少动态效果的 OS 开关往返未在本批单独宣称。
- [x] 双变体 onedir / portable zip / setup 安装包重建与包内校验通过：两包内置 `_internal/bin/pet-harness.exe` 为同一 SHA-256 `d0dfb7342b2f91cd265cedd0447c16db5dc76b137db3e3154a4aced95acdc3fa`；两包 `build_harness_bundle.py verify` 与 `pet-harness version` 通过，包内 Harness 源清单对当前 Harness 树 `source_manifest.py verify` 均返回 `treeVerified: true`；PYZ 冻结模块表核对 chat 包六个关键新模块（含 `opencode_stream`、K32 面板、调度）齐全，纯 webm 包 `pet.assistant.*` 与 `pet.chat.*` 子模块为 0；chat 包含 chat/assistant `module.toml`、纯 webm 包两者皆无；两包 D 盘隔离 APPDATA 沙箱 `--settings` 与主 GUI 烟测均弹出真实窗口并存活无子进程残留（`CloseMainWindow` 15 秒内未自行退出，已超时收口并核实零残留）。
- [ ] 干净环境安装/覆盖升级/卸载验收完成：本机两变体均被 `verify_installer.ps1` 预检按 **fail-closed** 阻断（本机存在真实 `webm-chat` 卸载登记指向 `D:\dsh-pet\`；脚本拒绝执行任何变体的安装/卸载以避免破坏真实登记），真实注册表原封未动、未绕过。须在干净 Windows VM 或用户明确人工处理后补跑。
- [ ] Harness 源码远端与三端 tag release workflow 获取链接通（`pr-test.yml` 在未设 `HARNESS_REPO` 时可走快照/skip 跑 PR CI；打 `v4.5.0` tag 触发发布构建前必须接通，见本地核对区阻断项）。

候选安装包与绿色包指纹（供核对；正式发布附件仍以 tag CI 产物为准）：

| 文件 | 字节数 | SHA-256 |
|---|---|---|
| `dsh-pet-standalone-webm-chat-setup.exe` | 326,828,223 | `EA541010B793D08BDD26A872C6E70FCCE91FDB231047F870FDCF9E9755A56D27` |
| `dsh-pet-standalone-webm-chat-portable.zip` | 382,847,004 | `23FD17D0EC5EF3085A40623ACE91810EFE9C28C99EF4E415302FFD1D8195CF20` |
| `dsh-pet-standalone-webm-setup.exe` | 317,342,453 | `E5EC5FA7E0F7BD80829698880A6BD4E0165141E9A1F65B46D90D3F9C381A0D0A` |
| `dsh-pet-standalone-webm-portable.zip` | 371,772,411 | `83D3264A0F12939B3B8D03EEEC622303CF30AED9B3D7E05AB914AFA7E814271D` |

**大范围验证、社区反馈与 5.0 欠账**：肥鱼助手与 Harness 目前仍处于测试阶段、尚未经过大范围多用户验证，Release 已用简短说明写明并欢迎社区用户到 Issues 反馈（提醒抹除密钥与隐私）。无判据默认第五态收口策略、K32 `submit_turn` 未传 `verification` 参数、外部强杀恢复覆盖、`exec.run` 参数摩擦归因、模型 reviewer / Swarm 净收益、跨 provider 与跨平台长尾，以及防御/审计 gate 的净收益审计，均已登记到 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` 的「2026-12-26 5.0 批内核策略、安全性与防御欠账」节，留待额度恢复后的 5.0 批修好验证，本批不拿 UI 标签静默冒充内核策略已改。

<!-- PR-BODY-END -->

## 本地核对依据与发布前阻断（不贴入 PR 正文）

### 1. Git 基线与工作树实况（2026-12-26 核对）

- `v4.4.0` 是带注释 tag：tag 对象 `e12503fb37ec17af3e0ea4011fa3b9bbd500355b`，提交为 `59c8bda3d1078155564267fbcb34fff9d2d80aff`（`v4.4.0^{commit}`）。远端 v4.4.0 Release 非草稿、非预发布，实际 8 个附件文件名与 Release 草稿下载表一致（无 Android apk、无 sha256 附件文件）。
- 产品工作树 `D:/dsh-pet-wt-main`：分支 `release/45-final`，HEAD `1b408c987b6bd718203bb7bd83b671938d50e1af`；`origin/main` 与远端 `main` 均为 `34d810b1eadd98d00e7cb9b3b51428a45b5bf03e`。本地领先 `origin/main` **300** 个提交、落后 **0** 个，另有 `git status --short` **778** 行未提交/未跟踪内容（含草稿与 `.scratch` 等）。
- 远端 PR `#463`（`release/45-final` → `main`）当前为 **CLOSED、isDraft=true**。重开或新建前须把改动按逻辑分批整理提交（严禁 `git add -A` 扫入 `.scratch` 和证据文件），并在最终基线上重算 numstat。
- 已用 AST 核对 `ACTION_LABELS`：相对 `v4.4.0` 只新增 `assistant` 与 `scheduler_panel`；`look_screen` 在 `v4.3.4`/`v4.4.0` 已存在（此前一行正则漏抓同行第二键的误报已纠正）。

### 2. Harness 源码与 tag CI 阻断（打 tag 前必须解决）

- 本地 Harness 工作树 `D:/dsh-pet-4.5/worktrees/harness-4.5`：**无 git remote**，基线提交为本地快照 `0307f53a50b782e65c09dfb8e727bf0297b8c453`，其上叠了 **418** 个未提交变更路径。只合并产品仓 PR，远端拿不到这份 Harness 源码。
- CI 实况：
  - `gh variable list` 为空：Actions 变量 `HARNESS_REPO` / `HARNESS_REF` 均未设置。
  - `pr-test.yml` 的 Harness checkout 是可选步骤（`vars.HARNESS_REPO != ''` 才跑），未配置时用随仓快照。
  - `build-windows.yml` 全文 `harness` 匹配数为 **0**；`build-linux.yml`/`build-macos.yml` 也只靠本地脚本 stage。
  - `build_onedir.ps1:322`、`build_linux.sh:138`、`build_macos.sh:141` 都先跑无 `--no-build` 的 `build_harness_bundle.py stage`，其 `resolve_harness_root` 在 `--harness-root` / `PET_HARNESS_SOURCE` / 祖先搜索都找不到 `Cargo.toml + crates/pet-harness` 时直接抛 `GateFailure`。干净 runner 单检出产品仓必失败。
- **修复步骤（任何推送或改仓库变量都需用户另行批准）**：
  1. 将固定后的 Harness 源码推到 CI 可达远端仓库并 pin 精确提交 SHA；
  2. 三端 release workflow 统一 checkout 该 SHA 并设 `PET_HARNESS_SOURCE`（Linux 22.04 容器内同时保证 Rust toolchain 可用与 glibc 基线不破）；`pr-test.yml` 的 `HARNESS_REF` 也 pin 同一提交而非浮动 `main`；
  3. 在固定源码上重新 stage 并生成源清单，核对包内引擎 SHA 与 treeSha256 一致。

### 3. 其它本地事实备忘

- v15 首轮 stage exe SHA-256 `75dfa6d47e36483689a4f9c3e53ecfe435b3dbdfbba807c134ab332ed91d5314`，首轮 treeSha256 `ef55db1780ce1ebe793c637a930420b911ec306a53c11ce0f3c6d94af82100b5`。stage 后仅改了 `fish_review.rs` 一个测试函数的期望与命名（生产代码未改），旧 treeSha 已不能代表当前源树，最终发布前必须重新 stage / 生成清单并记录实测新 SHA；公开正文暂不写死临时 SHA。
- Kimi 月度额度已用约 96%，v13/v14 长视觉场景已停并确认无残留子进程；不擅自发起新的模型实测。
- #457（角色包重启后状态显示）及正文引用的各 issue 在 GitHub 上均仍 OPEN，未做任何关闭或评论；#315/#338/#347/#353/#358/#364/#417/#468/#469 的代码落点已逐一核对存在。
