# 肥鱼助手分离（4.5.0 S0–S6）：从 AI 对话里搬出 Agent 工具面

> 基线：分支 `feat/45-assistant-ui` @ `ab1bbe40`（S0–S2 `c21afcdc` + S3–S4 `ab1bbe40` 之后的本刀）。
> 设计稿：[`ASSISTANT-SEPARATION-DESIGN-2026-10-24.md`](ASSISTANT-SEPARATION-DESIGN-2026-10-24.md)。
> 本报告覆盖 S5–S6 与整线收口；S0–S4 的口径与实测分别写在设计稿 §4–§9 与本文 §2/§3 的对照里。

## 〇、这一刀改了什么（给用户看的一句话）

**AI 对话不再自己读写文件 / 执行命令 / 建定时任务**：这些"干活"能力整搬到新的
**肥鱼助手**入口（右键菜单一级，紧跟「AI 对话」）。AI 对话保留聊天、场景扮演、
记忆注入、「记住：…」、只读联网问答与朗读；助手的权限在它自己的设置抽屉里配。

这是一处**产品行为变更**（4.5 口径），不是重构：老用户升级后，原本在 AI 对话里
能用的文件/执行工具会出现在「肥鱼助手」里，两个入口同时存在、互不串会话与记忆。

## 一、修改文件说明

### 1.1 新增

| 文件 | 行数 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/assistant/module.toml` | 27 | 模块声明：`requires=["chat"]`、`menu_action_ids=["assistant"]`、`config_keys=["assistant_persona"]`。只声明**新增**的键；六项权限继续复用 `chat_agent_*`（历史命名债，见设计稿 §7.4） |
| `pet/assistant/entry.py` | 96 | 助手面板装配入口（从 `app.py` 拆出）。双闸：`enable_chat` + `module_present` 各包 + **`is_active("assistant")` 执行接缝落点**（菜单投影之外的硬门） |
| `pet/assistant/settings.py` | 380 | 助手设置抽屉：六项工具权限 + `assistant_persona` + 两个只读入口。行文案含 SETTINGS-CHANGE-GATES 要求的全部披露（120 秒/60 秒/5 分钟/git 读仓库配置/真正移走/仅限工作区） |
| `pet/assistant/task_log.py` | 218 | 任务记录抽屉：只读 `load_day(character_id="assistant")`，只显示助手自己的条目，空态安静，失败原因原样显示 |
| `pet/assistant/notes.py` | 78 | 两条手动记忆写入口：「记住：…」与「钉为记忆」，写助手自己的 `memory.json`，凭据闸拒写要说清原因 |
| `pet/services/window_wiring.py` | 78 | **每窗回调接线**从 `pet/app.py` 拆出（见 1.4 结构预算）。零行为变化：方法体逐字节搬出、`self` → `instance` |

### 1.2 修改（产品代码）

| 文件 | 增/删 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/chat/widgets.py` | +7/−23 | **不再构造 `AgentRuntime`**（`config.agent = None`），移除 `build_agent_runtime` import 与两档播报 guard 的下传。联网搜索仍由 `build_registry` 按 `web_search.enabled` 挂载 |
| `pet/chat/legacy_widgets.py` | +5/−17 | 同上（经典窗同一口径） |
| `pet/chat/ai_settings_page.py` | +6/−127 | 删「工具（Agent）」整组 8 行 + 3 组控件构造 + `save()` 里六项写回 + 两个入口方法。**写回必须一起删**：否则每次保存 AI 设置都会用页面构造期的旧快照覆盖助手设置 |
| `pet/settings_domains/ai.py` | +3/−14 | AI 域不再 claim 那六行（行本体已删，claim 会指向不存在行） |
| `pet/features.py` | +27/−0 | `FeatureSpec("assistant")`（与 manifest 逐字段一致）+ `MIGRATION_BASELINE` 在 `chat` 后插入 `assistant`（**升级用户继承**，见 §4.1） |
| `pet/context_menus/registry.py` | +17/−1 | 菜单动作全链：`ACTION_LABELS["assistant"]="肥鱼助手"`、图标 `automation`、builder `_build_assistant`、`MENU_ACTIONS` 注册、`get()` 只读访问器 |
| `pet/menu_templates/modern-default-v1.json` | +1/−0 | 默认布局：`assistant` 动作叶子紧跟 `chat`（`section: interaction`，一级可达） |
| `pet/sprite_menu_facade.py` | +12/−0 | overlay 拓扑的 `on_open_assistant`（与 `on_open_chat` 同一道聊天闸） |
| `pet/__main__.py` | +16/−0 | `_assistant_available()`：`module_present("pet.assistant") and module_present("pet.chat")`（构建期对账，不靠目录） |
| `pet/services/window_wiring.py`（新，79 行）+ `pet/app.py`（+3/−62） | app.py 净 **−59** | `_wire_window` 55 行纯赋值接线搬到 `services/`，`app.py` 留 4 行转发；新回调 `win.on_open_assistant` 写在 services 侧 |
| `pet/assistant/panel.py` | +203/−6 | S4 面板 + S5/S6 接入：设置/任务记录抽屉（**懒建**）、「记住：」指令、`pin_last_reply`、关闭时发布回合失效、摘要调度 |
| `pet/assistant/turn.py` | +49/−0 | `TurnPlan` 增 `summary_text`/`covered`；`status_summary`；`schedule_compaction_for`（`roleplay_active=False`） |
| `pet/assistant/assistant_styles.qss` | +41/−0 |（S4 就位，本刀补抽屉/任务记录样式） 抽屉/任务记录/设置行样式（沿用主题 accent 占位符） |
| `scripts/build_onedir.ps1` / `build_macos.sh` / `build_linux.sh` | +12/−1 / +8/−2 / +8/−2 | no-chat 分支**同时**排除 `pet.assistant`；`module.toml` 与 `assistant_styles.qss` 用与 `$chatData` 同款的变体闸（否则 PEP 420 命名空间包会把声明判死） |

### 1.3 测试

新增 4 个文件（`test_assistant_wiring.py` 16、`test_assistant_settings.py` 10、
`test_chat_without_agent_tools.py` 6、`test_assistant_s6.py` 11）+ `test_assistant_panel.py` 增 4 条抽屉用例；
改 8 个既有文件——其中 6 处是**随产品口径更新不变量**（不是放宽断言）：

| 文件 | 为什么改 |
|---|---|
| `test_menu_layout.py` | 默认布局快照新增 `assistant` 叶子；"聊天下移一格"的邻居从 `look_screen` 变成 `assistant` |
| `test_features.py` | 模块清单 16 → 17，批次 3 集合加 `assistant` |
| `test_settings_features.py` | 功能卡 16 → 17；`no_resettable_rows` 加 `assistant`（它的行在助手抽屉里，不在设置页行集合） |
| `test_agent_exec_settings.py` / `test_agent_write.py` / `test_agent_timeline_dialog.py` | 行的**归属面**从 AI 设置页搬到助手抽屉；断言的默认值/文案/保存往返一条没减 |
| `test_chat_roleplay_state.py`（4 处）/ `test_chat_agent_progress.py`（2 处） | 原不变量是"场景卡/人物卡作为禁播片段进 `AgentRuntime`"。工具面搬走后对话侧**没有播报面**，改钉新不变量：`provider_config.agent is None`、`agent_status_guard_strict` 不存在，而场景卡/人物卡/扮演状态照旧进 system |

### 1.4 结构行预算（`pet/app.py`）

本刀需要给窗口挂 `on_open_assistant`。`pet/app.py` 当时 **4988/4988（零余量）**，
按 `AGENTS.md`「新职责先拆进对应职责模块」：先把 `_wire_window`（55 行纯赋值接线，
创建与角色切换共用）逐字节搬到 `pet/services/window_wiring.py`（`self` → `instance`，
赋值顺序与注释原样），`app.py` 只留 4 行转发。结果 **4988 → 4929（净 −59）**，
回调写在 services 侧。**没有上调预算、没有压行、没有删注释。**

##、二、性能分析（实测）

### 2.1 面板构造（Python 侧，`tracemalloc`，本机 Windows 13代 i7 / offscreen）

| 场景 | 构造耗时 | Python 堆峰值 | 控件数 |
|---|---:|---:|---:|
| 助手面板（抽屉**懒建**，本刀最终） | **49.9 ms** | **1 180 KiB** | **30** |
| 助手面板（抽屉**常建**，本刀中间态） | 290.3 ms | 4 597.8 KiB | 131 |
| 现代聊天窗（对照，S4 测） | 269.4 ms | 2 408.4 KiB | 60 |

**这是实测发现并修掉的一处回归**：抽屉（设置 9 行 + 任务记录滚动区）一起构造把面板从
29 ms/28 控件抬到 290 ms/131 控件（≈10×）。改成首次打开才建之后回到 49.9 ms/30 控件
（比 S4 的 29 ms 多的是标题栏两个按钮与状态行）。

- 稳态开销：没有新增定时器/线程/轮询；任务记录抽屉只在打开时同步读一次审计尾部
  （`AUDIT_TAIL_BYTES` = 512 KB 上限，与既有 `load_day` 同一预算）。
- 新增路径成本与频率：`prepare_turn` 每次发送多两次配置读取（`assistant_persona`、
  `chat_agent_*`）；`schedule_compaction_for` 走既有护栏（特性门/开关/阈值）后才起线程。
- 新的系统调用/网络/磁盘/线程：发送路径与 S4 相同（一个 `QThread` + 一次 HTTP）；
  抽屉打开读一次审计文件（≤512 KB）；关闭时一次 `request_turn_supersede`（只取协调器锁）。

### 2.2 一个真实回合（假模型 + **真**工具内核，本机）

`fs_write → fs_edit → fs_undo → fs_read`（隔离工作区 + 隔离只读目录）：

| 指标 | 值 |
|---|---:|
| 端到端耗时（5 个 planner 轮） | 531 ms |
| 工具结果 | 4 个全部 `ok`，`codes` 全空 |
| 撤销后文件内容 | `九月前的截图共 12 个。`（`fs_edit` 的改动被撤销，回到写入初值） |
| 审计行 | 4 行，`character` 全为 `assistant`，工具名 `fs_write/fs_edit/fs_undo/fs_read` |
| 会话落盘 | 1 个文件，2 条消息，末条 `activity` 记 8 行步骤 |

### 2.3 冻结产物（onedir，两变体，`-SkipZip`）

| 变体 | 构建 | 主窗出窗 | 主窗 RSS / private | `--settings` 出窗 | `--settings` RSS / private |
|---|---:|---:|---|---:|---|
| `webm-chat` | 684 s（含素材/OCR/TTS/Qt 全部构建期门） | **2.3 s** | **172.5 MB / 109.8 MB** | 2.3 s | 162.9 MB / 116.9 MB |
| `webm`（no-chat） | 795 s | **1.9 s** | **200.4 MB / 112.7 MB** | 2.6 s | 164.1 MB / 119.2 MB |

| 变体 | 产物大小 | 文件数 | exe SHA-256 |
|---|---:|---:|---|
| `webm-chat` | 1,872.4 MB | 26,771 | `7C812D53A3992AAEE91E494A70DC767E3B44DE91DEE1B410D56D7F5353094248` |
| `webm`（no-chat） | 1,871.6 MB | 26,766 | `247DA372807EB5AA8D16D704E74A4F8D94BD0B88D1D495813C2B775DD0B61326` |

两变体**都带** `assets/characters`（1.8 GB 是素材），所以体积差异只有 0.8 MB：
被排掉的 `pet.chat` / `pet.assistant` 的 `.py` 本来就在 PYZ 里、`module.toml`+qss 只有几十 KB。

## 三、实机运行记录（本机，非 CI、非 mock）

### 3.1 GUI smoke：菜单 → 助手 → 真回合 → 真工具 → 截图

脚本 `C:/Users/me/AppData/Local/Temp/assistant_s6_smoke.py`（**不入库**，一次性探测）。
它把"模型那一步"换成脚本化的 `tool_calls`，`_tool_rounds` / 注册表 / 审计 / 播报全是
产品代码（`OpenAICompatibleProvider` 子类只覆盖 `_complete_json` 与 `_stream_answer`）。

```
construct: 49.9 ms / 1180 KiB / 30 widgets
header:    模型 deepseek-v4-flash · 工作区 …\ws · 权限 可写
turn:      finished=True  state=完成  531 ms  planner_rounds=5
steps:     写完 结论.txt / 改完 结论.txt / 撤回完 结论.txt / 读完 笔记.txt / 已获取资料…
workspace: target_exists=True  content_after_undo=九月前的截图共 12 个。
audit:     4 行, characters=['assistant']
session:   1 文件, role_dir_exists=False        ← 助手写入没碰角色目录
task_log:  page=task_log count=1 首次条目 "✓ 完成"
settings:  page=settings rows=[assistant_persona, chat_agent_exec, chat_agent_exec_status,
                                chat_agent_fs_roots, chat_agent_timeline, chat_agent_tool_rounds,
                                chat_agent_tools, chat_agent_write_enabled, chat_agent_write_root]
screenshot: 900×640, 8.9 KB（离屏渲染；缺中文字形是本机字体回退，不是布局问题）
closed_valid: False（关窗即销毁）
```

截图（一次干净重跑，`…/assistant-s6-f0e_jkrm/assistant_s6.png`）可见：顶部两行摘要 +
右上「设置 / 任务记录」；左栏「+ 新对话」与会话条目；中间用户格 + 助手格（含 8 行工具状态）；
右侧抽屉（设置页：标题、摘要、保存按钮、若干行）。

**诚实边界**：截图里的中文是豆腐块——offscreen 平台没有中文字体回退。**真机可见窗口的
字形与点击感没有人工确认过**（本刀只做了离屏渲染 + 窗口对象级验证）。

### 3.2 冻结产物启动 smoke（由构建脚本执行）

`webm-chat` 构建尾段自带的 smoke：DLL 链 OK（Shiboken/QtCore/QtGui/QtWidgets）、
主窗 **3.7 s** 出现、`--settings` **4.5 s** 出现（脚本内计时，冷启动含杀毒首扫）。
我再独立启一次测得 2.3 s / 2.3 s（热盘），RSS 见 §2.3。

**顺带证明的事**：产物里 `_internal/pet/assistant/{module.toml,assistant_styles.qss}` 存在，
且主进程与 `--settings` 都能起来——而 `features.load_declared` 对**坏声明**是 import 期
硬失败（`ModuleManifestError`）。所以这两次启动同时证明 `pet.assistant` 在冻结模块表里
是真模块（不是只剩一份 `<dir>` + manifest 的命名空间包）。

### 3.3 测试与静态检查（本机，聚焦，非全量）

```
QT_QPA_PLATFORM=offscreen python -m pytest -q <34 个聚焦文件>   → 1502 passed, 1 skipped (238.44 s)
python -m ruff check pet tests tools                            → All checks passed
python -m py_compile <12 个改动产品文件>                          → OK
git diff --check                                                → 无空白错误
```

聚焦文件覆盖：11 个助手测试文件 + 聊天口径（roleplay/roleplay_state/agent_progress/
thinking_web_search/window_lifecycle）+ 模块与菜单（features/feature_gate_guards/
feature_modules_gating/module_manifest/menu_layout/sprite_menu_facade）+ 设置面
（settings_features/settings_default_marks/agent_exec_settings/agent_write/
agent_timeline_dialog）+ 内核（agent_timeline/agent_tools/agent_exec_turn_origin/
background_service_gates）+ 工程门（config_schema/architecture/pr_report_discipline）。
**没有跑全量 pytest**（按任务约束；最终总装时再跑）。

### 3.3.1 no-chat 变体（构建与启动）

`pwsh scripts/build_onedir.ps1 -Variant webm -SkipZip` → **EXIT=0**，795 s（与 chat 变体同量级；
同样跑齐素材/OCR/TTS/Qt/编码全部构建期门）。

- **`pet.chat` 与 `pet.assistant` 都不在产物里**：`_internal/pet/` 下两个目录都不存在
  （`--exclude-module` 生效，且 `$assistantData` 在 no-chat 分支为空 → 没有只带
  `module.toml` 的命名空间包，也就没有"坏声明起不来"）。
- **启动 smoke**（脚本自带）：主窗 3.1 s 出现、`--settings` 1.9 s 出现；独立复测 1.9 s / 2.6 s。
- 结论：**no-chat 变体真的没有助手**（不是"装着但不可用"），而且 chat 变体里那份
  `module.toml` 也确实只在 chat 变体出现。

### 3.4 关闭/退出/在途工具的验证链

- **面板发布回合失效**：`tests/test_assistant_s6.py::test_close_supersedes_the_in_flight_turn`
  ——关窗时真的调 `coordinator.request_turn_supersede(...)`（假协调器记录调用）。
- **协调器侧硬拒**：既有 `tests/test_agent_exec_turn_origin.py::test_supersede_still_tears_down_its_own_pending_request`
  ——发布失效之后，旧的待确认请求以 `("denied", "turn_superseded")` 收尾。
  两条合起来覆盖"关掉助手后迟到的执行请求会被硬拒"。
- **已落盘消息不丢**：`test_close_keeps_the_already_persisted_user_message`（关窗后从磁盘读回用户那条）。
- **在飞不销毁**：`test_close_while_busy_defers_destruction_until_the_worker_ends`。

## 四、未验证与残余风险

1. **真机可见窗口未人工验收**：只有离屏渲染（中文字形缺失）+ 冻结产物出窗计时。
   弹窗层级、DPI、输入法、确认框在助手窗口上的模态归属都**没有**人工看过。
2. **模型自选的完整往返没有在冻结产物里跑**：§3.1 的 smoke 用的是脚本化 tool_calls
   （真注册表、真审计、真工具），没有连真实 provider 端点。
3. **`--settings` 里现在看不到六项权限**：它们只在助手面板的抽屉里。若用户从"设置→功能"
   想找执行开关，需要先进助手面板——这是裁决 2 的取舍，**文案层没有跨入口引导**（未做）。
4. **`assistant_persona` 没有独立的"恢复默认"按钮**：清空文本框即回内置简版（行文案已写）；
   设置页功能卡的模块重置对它不生效（`no_resettable_rows` 里登记了原因）。
5. **助手不做回复朗读**（裁决 5）：`chat_reply_voice_enabled` 只作用于 AI 对话。
6. ~~**后台自动提炼（`chat_memory_auto_extract`）没有接给助手**~~ ——
   **已被后继切片替换（2026-10-24，`feat/45-assistant-memory`）**：助手现在接上了同一套
   档 B 静默提炼，只写自己的 `memory.json`、只吃「用户原文 + 助手最终可见正文」。
   变更与证据见本文 §六。
7. **梦境整理（dream）没有接给助手**：`chat_memory_dream_*` 的行为完全没变，助手记忆不参与。
8. **`reject_notice` 的文案复用**：助手记忆写失败时复用 chat 的同一函数，没有助手专属文案。
9. **`schedule_list` 工具面仍返回全量任务**（设计 §4.5 已登记的风险），助手模型能看到
   历史任务；本刀未加 owner 过滤。
10. **构建用了 `assets/characters/shenshen/frameseq` 的目录联接（junction）**：该目录是
    `.gitignore` 的派生产物，干净 worktree 天然没有；本刀从主树 `D:/dsh-pet-wt-main` **只读**
    联接过来完成构建，**主树未被写入**，联接已随构建结束保留（未提交，git 不跟踪）。
    ⇒ 本刀的构建**没有**覆盖"构建机自带素材源"这条路径之外的情况。
11. **两变体都用 `-SkipZip`**：只验证了 onedir 目录 + 启动，没有生成 portable zip 与安装包。

## 五、需要主线拍的三个决策

1. **升级用户的助手默认是否开着**：本刀按"与 chat 同进退"把它写进 `MIGRATION_BASELINE`
   （老用户升级后「肥鱼助手」直接出现、关着 chat 的用户看不到）。若不希望升级即出现，
   把它从 baseline 拿掉即可（新装仍在推荐套件里）。
2. **六项权限的发现性**：它们从设置页搬进助手抽屉后，从"设置→功能"看不到入口。
   可选：(a) 保持（本刀）；(b) 在功能卡片上加一句"权限在助手面板里"；(c) 在 AI 设置页留一行
   只读跳转。
3. ~~**助手是否要接后台自动提炼与 dream**~~：自动提炼**已接**（§六）；**dream 仍然不接**，
   边界见 §六.3（dream 是"后台改写已有数据"，需要另一套审计与撤销口径）。


## 六、后续变更：助手接入档 B 静默记忆提炼（2026-10-24，`feat/45-assistant-memory`）

> 这一节替换上文 §4.6 / §5.3 的原结论。基线 `cd07464f`（= 本文正文那一刀合入后的主线）。

### 6.1 改了什么

| 文件 | 改动 |
|---|---|
| `pet/chat/memory_extract.py` | `schedule_extraction` 增 `feature_id: str = "chat"`，模块闸由写死的 `_fa.is_active("chat")` 改成 `_fa.is_active(feature_id)`。默认值不变 ⇒ AI 对话三个前端（现代窗/经典窗/快捷气泡）行为逐字节不变 |
| `pet/assistant/panel.py` | 构造后 `service.memory_extract_hook = self._schedule_memory_extract`；该方法用**助手自己的** `memory_path_for(config)` + `feature_id="assistant"`，异常只写日志 |
| `pet/assistant/settings.py` | 抽屉底部一句**静态说明**（无控件、无新键）："助手会沿用对话的记忆开关…只记关于你的事实；它不读也不写角色记忆" |

### 6.2 为什么"不会把工具输出直接写成记忆"

`ChatService._maybe_extract_memory` 只传两个字段：本轮**用户原文**（`_extract_user_text`，
即最后一条纯文本 user 消息）与**助手最终可见正文**（`finished` 的 `text`）。工具 stdout、
文件正文、附件、审计行、`activity` 步骤播报**都不在这条链上**，助手侧也没有额外去读
`activity`——所以提炼请求**不直接输入 raw 工具事件**。但这不是"工具内容绝对进不了提炼"：
助手最终回复如果引用了工具看到的内容（复述、摘抄、转述），那段话本身就是回复正文，
仍会随回复正文进入提炼。这条由
`tests/test_assistant_memory_extract.py::test_transcript_carries_only_user_and_reply_text`
反向钉住——它钉的是"请求里的文本只来自用户原文与回复正文"（断言 `fs_read` / `stdout` /
`result_chars` / `正在读取` 都不在提炼请求里），不是"间接引用也不可能出现"。

### 6.3 继承的护栏与仍然不接的部分

**继承（与 chat 完全同一套实现，不复制）**：`chat_memory_enabled`、`chat_memory_auto_extract`、
`chat_memory_extract_interval`（默认 5 轮）、30 秒限频、有效字符 ≥4、凭据闸
（`ChatMemory.apply_ops` 拦截 sk-/AKIA/… 形态）、静默失败（异常只写日志）。
唯一不同的是**模块闸**：助手未激活（`is_active("assistant")`，含它的硬依赖 `chat` 未启用
的情况）→ 一次请求都不发。

**仍然不接**：
- **dream 整理（`chat_memory_dream_*`）**：它改的是"已有记忆"（合并重复/封存过时/提示矛盾），
  需要用户可见的建议与撤销面；助手记忆刚起步、样本少，自动改写收益不明而风险是把用户的
  助手记忆改乱。助手记忆不与角色记忆交叉，因此 dream 的"按角色整理"入口也自然看不到它。
- **提炼的模型轮次归属**：助手提炼复用对话的 provider 与 `chat_memory_extract_interval`，
  没有独立的成本键（不新增配置）。

### 6.4 实测

```
QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_memory_extract.py     tests/test_chat_memory_extract.py                                   → 66 passed
```

- 助手提炼只写 `sessions[-inst]/assistant/memory.json`（`source="auto"`），**角色
  `memory.json` 内容与存在性都不变**（有一例专门断言"角色记忆没被创建"）；
- 提炼 prompt 里不含角色记忆正文；
- 助手未激活 / 只启用助手但缺 `chat` 硬依赖 / 两个记忆开关任一关 / 用户文本过短 /
  30 秒内重复 / 第 N 轮闸未到 → 都**一次请求都不发**；
- 用户文本带 `sk-` 形态凭据 → 提炼结果被拒写，`memory.json` 零条目；
- 面板只在**真实回复完成**后调 hook（失败终态不调）；
- 性能（本机实测，`C:/Users/me/AppData/Local/Temp/assistant_memory_probe.py`，不入库）：

| 项 | 值 |
|---|---:|
| 对话路径付的同步护栏（`schedule_extraction` 返回前） | **1.26 ms** |
| 一次提炼端到端（后台线程，含模拟的 50 ms 网络往返） | **84.7 ms** |
| 模型调用次数 | 1 |
| 面板构造（含挂 hook） | 23.2 ms / 273.6 KiB（Python 堆峰值） |
| 设置抽屉构造（本刀只加一个 `QLabel`） | 13.2 ms / 72.2 KiB |

  面板构造路径没有新增控件（hook 只是一次属性赋值）；抽屉那句说明是一个静态 `QLabel`。
  提炼的请求成本与 chat 完全一致（每 N 轮一次、单次非流式小请求）。

## 七、终审修复：归属、广播与设置反馈（2026-10-24）

独立终审在 `0ce94ada` 上抓到三个助手侧阻断，均已修复并有回归：

1. **定时任务归属越权**（`pet/scheduler/tools.py`）：schema 删除模型可见的 `character`；
   create 的归属只取 runtime 受信身份，显式别的角色返回封闭原因码
   `character_mismatch`；cancel/pause/resume 在弹确认卡与落盘**之前**校验任务归属，
   跨归属（含无归属旧任务）一律拒绝。回归覆盖"显式另一角色零任务零弹卡、到点只写
   `sessions/assistant/memory.json` 且角色 memory 不存在、跨归属三个写操作全拒"。
2. **助手回复进入进程级广播**（`pet/chat/service.py` + `pet/assistant/panel.py`）：
   `ChatService` 增加每实例 `broadcast_finished`（默认 True，AI 三前端不变），助手面板
   构造后关闭全局广播。助手自己的 `finished`、会话落盘、档 B 记忆提炼都保留；AI 回复
   朗读与灵动岛不会再收到助手任务正文。失败/停止终态现在也落 assistant 会话，并以
   「本轮失败/已停下，未完成」标记在重开后恢复对应消息状态，不伪装成成功。
3. **设置保存失败仍报成功**（`pet/assistant/settings.py`）：`Config.save()` 返回 False
   或抛异常时不再 emit `settings_saved`、不再回读刷新；抽屉内显示「未保存：……」原因。
   同时修正只开执行时权限摘要误显示「只读」，以及助手任务记录会把无 `character` 的
   匿名旧审计行当自己的记录的边界（助手读侧 `strict_ownership=True`，角色历史默认口径不变）。

另修两条在 `0ce94ada` 上已存在的基线红：动态 `is_active(feature_id)` 改成
chat/assistant 两条字面量门控；`test_agent_context_bridge` 的重试锚点改由
`PromptBuilder.roleplay_turn_id` 观察（AI 已不构造 `AgentRuntime`）。

### 7.1 验证

- 修复分支先红后绿：归属 8 条跨角色用例红 → 62 passed；广播 3 条红 → 4 passed；
  失败/停止落盘 2 条红 → 通过；设置失败提示 3 条红 → 14 passed。
- 合并后一次聚焦 227 passed（调度/助手/广播/运行包/音效/架构/报告纪律）。
- 真实宿主形状探针：显式角色拒绝、助手创建归属 assistant、到点只写助手记忆；
  AI 完成仍触发朗读与岛，助手完成后岛文本与朗读队列不变，但助手记忆提炼仍被调用；
  运行中角色包删除被拒、子进程退出后允许删除。
- **仍未验证**：真 provider 网络往返、真实音频出声、真实桌面点击确认、真实人工 GUI。

### 7.2 仍不接的边界

- 助手 dream 整理仍不接（见 §6.3）。
- `schedule_list` 对模型仍返回全量任务（只读可见；写操作已经硬隔离）。
- 动作音效的官方素材、真机试听仍缺（见素材线报告）。
