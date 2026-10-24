# 肥鱼助手分离架构设计（4.5.0）

> **基线**：分支 `design/45-assistant-separation` @ `3d6f614e`（与主树 `D:/dsh-pet-wt-main` 同头）。
> **性质**：只读设计稿。本文件**不改任何产品代码**，不新增配置键，不动存储。
> **上位口径**：`AGENTS.md`（feature module / module manifest / 结构行预算 / 交付证据纪律）、
> [`ROLEPLAY-STATE-DESIGN-2026-10-24.md`](ROLEPLAY-STATE-DESIGN-2026-10-24.md)（扮演状态与 agent 的边界）、
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md)（设置准入/准出）、
> [`ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md)（no-chat 变体到底排掉了什么）、
> [`../CONTEXT.md`](../CONTEXT.md)（术语）。
>
> **读法**：本文每条结论都带标注——
> **【事实】** = 在 `3d6f614e` 上读代码或跑命令确认过，给出了文件路径与行号；
> **【建议】** = 本文提出的做法，尚未实现；
> **【未验证】** = 需要后续切片或真机才能确认。
> 代码存在 ≠ 行为验证通过：本文没有任何一条声称"跑过产品 UI"。

---

## 〇、结论（一页）

1. **助手不是"第二套聊天"，而是三件事的组合**：同一个 agent 内核（provider + 工具循环 + 确认卡 +
   审计）、另一份人设与另一份命名空间、另一套**任务型** UI。会话、记忆、摘要、任务、审计全部落在
   独立命名空间里，与角色/场景零交叉。
2. **命名空间裁决（本文最关键的一条）**：助手用**保留伪角色 id `assistant`** 作为命名空间键。
   已实测：`SessionStore` / `memory_path` / `.dream` / 审计行 / 定时任务归属**全部**按
   `character_id` 这一个参数已经工作，用保留 id 即可换到独立目录，**零改动既有存储代码**
   （§4.2 有实测输出）。
3. **AI 对话一个字节都不变**：`pet/chat/**` 的角色、场景卡、旧会话、角色记忆、摘要、朗读、
   只读联网问答，路径与行为都不动；只允许三处**带默认值**的参数化接缝（§3.3）。
4. **prompt 拼装**：助手人设（空 → 内置简版大肥鱼助手）→ **任务安全规则硬段**（永远在人设之后，
   明确声明优先级）→ 记忆 → 摘要 → 按需命中 → 时间块。助手**不注入**扮演引导、场景卡、
   扮演状态、`thought_style`（§6）。
5. **思维链只展示原始 `reasoning`**：助手面板不传 `thought_style`，折叠面板标题用既有文案，
   出口只过 `activity_view.safe_reasoning` 的凭据闸（§5.5）。
6. **不复制 `ChatWindow`**（2777 行）、**不做全局模式开关**、**不自动迁移角色记忆**、
   **不引入第二个插件系统**（§11）。
7. **实施分 7 片**，每片自带验收矩阵与隔离测试（§9）；回滚 = 关模块 + 删一个目录，**无逆向迁移**。
8. **no-chat 构建必须与 chat 同进退**：no-chat 变体里 `pet.chat` 被排除，助手复用它的 provider 与
   工具内核，因此助手也必须在同一变体里被排除（§8.5）。

---

## 一、口径与范围

### 1.1 产品口径（本设计的输入，不重新讨论）

- 4.5 分两个**独立入口**：「AI 对话」与「肥鱼助手」。
- **AI 对话保留**：角色、场景（场景卡/在场人物）、旧会话、角色记忆、摘要、朗读、既有只读联网问答。
- **肥鱼助手独立**：面板、会话、记忆、任务归属都独立。
- 助手的人设输入**默认空**：空 → 回退内置**简版大肥鱼助手**；非空 → 用自定义助手人设。
- **思维链只展示原始 reasoning，不做人设塑形**。
- **4.5 不合 DLC，不引入第二个插件系统。**

### 1.2 本设计负责 / 不负责

| 负责 | 不负责 |
|---|---|
| 包边界与依赖方向（§2） | 改任何产品代码（本文件是设计稿） |
| AI 对话的不动清单（§3） | AI 对话的功能增删 |
| 助手命名空间与存储形状（§4） | 角色记忆的迁移策略（明确不做，§11） |
| 复用接缝清单与 agent_* 归属证明（§5） | 重写 provider / 工具内核 |
| 人设与 prompt 拼装顺序（§6） | 改 chat 现有 system 段序 |
| 两套 UI 信息架构（§7） | 视觉稿/像素级设计 |
| 入口/菜单/设置/构建影响（§8） | DLC 插件体系的实现（只划边界，§10） |
| 分片顺序与验收矩阵（§9） | 具体排期 |

---

## 二、包边界与职责（①）

### 2.1 现状：`pet/chat` 到底是什么【事实】

`pet/chat` 目前是**一个包同时装了三层东西**（41 个 `.py`，共 26 364 行，`wc -l pet/chat/*.py` 实测）：

| 层 | 代表模块 | 行数 | 本质 |
|---|---|---:|---|
| ① 会话内核 | `service.py` `providers.py` `models.py` `session_store.py` `prompt.py` `memory*.py` `compaction.py` `roleplay_state.py` | 服务 196 / provider 484 / store 2001 / memory 2326 / dream 1677 / recall 1324 / compaction 666 | 与"角色扮演"无关，参数是 `messages + ProviderConfig` |
| ② agent 能力面 | `agent_tools.py` `agent_write.py` `agent_screen.py` `agent_exec_tool.py` `exec_card.py` `exec_confirm.py` `exec_runtime.py` `agent_progress.py` `agent_timeline.py` `agent_sync.py` | tools 1353 / write 1655 / timeline 547 / progress 781 | 工具循环、执行、确认、播报、审计、时间线 |
| ③ 呈现与人格化 | `widgets.py`（2777，结构行预算 2787）`legacy_widgets.py`（1549）`ai_settings_page.py`（1886）`markdown_view.py` `activity_view.py` `themes.py` `thought_style.py` | — | 三套聊天面（现代窗/经典窗/快捷气泡）+ 设置页 |

关键事实：**② 层不读人格。**
- `AgentRuntime` 的文档写明 `status_guard` 是"播报里**不许出现**的片段，agent 侧既不用它们、也不许复述"
  （`pet/chat/agent_tools.py:1043-1047`）；
- planner 的 system 来自 `planner_prompt(registry)`，取的是工具清单，不是用户人设
  （`pet/chat/providers.py:404`、`pet/chat/agent_tools.py:1180`）；
- `character_id` 在 ② 层只做**归属标签**（审计行、时间线目录、定时任务 owner），
  不做 prompt 输入（`pet/chat/agent_tools.py:1098`、`:1120-1141`、`:1340-1343`）。

这就是"助手可以直接复用 ② 层"的结构依据，也是 §5.6 要逐文件证明的东西。

### 2.2 建议的包形状【建议】

```
pet/assistant/
    __init__.py          # 只做重导出，不放逻辑（对齐 pet/chat/__init__.py 的 2 行）
    module.toml          # 功能模块声明（§8.3）
    namespace.py         # 保留 id / 路径形状 / 唯一的字符串真源
    persona.py           # 内置简版大肥鱼助手（纯常量）+ 自定义人设解析（纯函数）
    prompt.py            # 助手 system 拼装（§6），零 Qt、零磁盘
    session.py           # SessionStore / ChatMemory / dream 的助手视图（薄封装）
    turn.py             # 每回合装配：ProviderConfig + AgentRuntime + 审计归属
    panel.py             # 助手面板（任务型 IA，§7）
    cards.py             # 结果卡 / 步骤行 / 权限与工作区条
    settings_page.py     # 设置行（被 settings_domains/ai.py 认领）
    task_panel.py        # 任务记录（今天干了什么）——可先薄封 agent_timeline_dialog
```

**为什么不是 `pet/chat/assistant/`**：`pet.chat` 在 no-chat 变体里被 `--exclude-module` 整体排除
（`scripts/build_onedir.ps1:150`），任何人想单独排除助手都做不到；而且
`pet/module_manifest.py` 的 `entry` 只接受**恰好两段**的 `pet.<包名>`，
嵌套包会让 `find_spec` 把父包 `__init__` 执行掉（该文件 docstring 里记着实机复现）。
两段包 + 独立 `module.toml` 是这套装载器唯一认的形状。

**为什么不叫 `pet/feiyu_assistant` / `pet/agent`**：`module.toml` 要求 `id` 等于包目录名，
而 id 会进 `feature_activation` 的持久集合与用户可见的功能页；`assistant` 最短、可读、
且与保留命名空间字符串一致（§4.1）。

### 2.3 依赖方向【建议】

```
pet/assistant  ──允许──▶ pet/chat/{service,providers,models,session_store,memory,
                                 agent_tools,agent_write,agent_screen,agent_exec_tool,
                                 exec_card,exec_confirm,exec_runtime,agent_progress,
                                 agent_timeline,markdown_view,activity_view,themes,
                                 credential_shapes,lifecycle}
pet/assistant  ──允许──▶ pet/agent_exec/**  pet/scheduler/**  pet/config  pet/features
pet/assistant  ──禁止──▶ pet/chat/{widgets,legacy_widgets,ai_settings_page,prompt,roleplay_state,thought_style}
pet/chat/**    ──禁止──▶ pet/assistant        （chat 不许反向依赖，否则回滚要改 chat）
pet/**（核心） ──禁止──▶ pet/assistant        （除 pet/app.py 的惰性装配口，§8.2）
```

**`pet/assistant` 禁止 import `pet.chat.prompt` 的理由**：那里的 `effective_system_prompt`
的回退链是 `role_prompt → 角色 manifest 的 persona → settings.default_system_prompt`
（`pet/chat/prompt.py:111-116`），第三条是**AI 对话的全局默认人设**（`pet/config.py:1349` 邻域
的 `chat.default_system_prompt`）。助手复用它，就等于"用户清空助手人设后，助手突然开始用
AI 对话的默认人设说话"——这正是要避免的耦合。**禁止 `prompt.py` 是最省事的强制手段**，
不只是"别用那个函数"的约定。

**禁止 import `roleplay_state` / `thought_style` 的理由**：前者是扮演状态（助手没有场景），
后者是人设化思维链（4.5 明确"不做人设塑形"）。物理禁入比代码评审更可靠。

### 2.4 与 `pet/chat` 的职责对照表【建议】

| 职责 | 归谁 | 说明 |
|---|---|---|
| 会话 JSON 的读写与 sidecar | `pet/chat/session_store.py`（复用，参数化 character_id） | 助手不改它的代码 |
| 记忆三锁 + 四层 + 凭据闸 | `pet/chat/memory.py`（复用，换个 path） | 助手的 `memory.json` 在自己的命名空间 |
| 摘要（滚动压缩） | `pet/chat/compaction.py`（复用，`roleplay_active=False`） | 助手不产出扮演状态 |
| provider / SSE / 工具循环 | `pet/chat/providers.py`（复用） | 不新增网络层 |
| 工具注册表 / 审计 | `pet/chat/agent_tools.py`（复用） | 审计行带 `character="assistant"` |
| 执行器 / 确认卡 | `pet/chat/exec_runtime.py` + `exec_confirm.py`（复用单例） | 不新开第二个 `ExecCoordinator`（§11） |
| 思维链安全展示 | `pet/chat/activity_view.py`（复用 `safe_reasoning`） | 出口硬闸只有这一道 |
| Markdown 渲染 | `pet/chat/markdown_view.py`（复用） | 三面统一渲染 |
| 主题与 QSS 片段 | `pet/chat/themes.py`（复用取色）+ 新 `#assistant-*` objectName | 不复用 `#chat-window` |
| 人设与 system 拼装 | **`pet/assistant/prompt.py`（新）** | 与 chat 的段序无关 |
| 助手面板与卡片族 | **`pet/assistant/panel.py` `cards.py`（新）** | 不复用 `ChatWindow` |
| 助手设置行 | **`pet/assistant/settings_page.py`（新）** | 被 `settings_domains/ai.py` 认领 |

---

## 三、AI 对话保持不变的明确面（②）

本节是**回归契约**：任何实施切片只要违反其中一条，就算功能做完了也不算通过。

### 3.1 文件面（实施期间不许改的清单）【事实 + 建议】

以下文件在助手实施中**一行都不改**（读它们、调它们是允许的）：

| 文件 | 它承载的"不变" |
|---|---|
| `pet/chat/widgets.py`（2777 行） | 现代聊天窗：会话列表、多选删除、历史分页、气泡、打字机、跟随桌宠、背景主题 |
| `pet/chat/legacy_widgets.py`（1549 行） | 经典聊天窗（"肥鱼牌小手机"） |
| `pet/quick_chat.py` | 快捷气泡（与完整窗共用会话） |
| `pet/chat/prompt.py` | system 段序：人设 → 扮演 → 状态 → 记忆 → 摘要 → 命中 → 时间块 |
| `pet/chat/roleplay_state.py` | 扮演状态 v1/v2 的清洗与合并语义 |
| `pet/chat/thought_style.py` | 人设化思维链（chat 侧现状） |
| `pet/chat/ai_settings_page.py` | AI 设置页 15 个组（`pet/settings_domains/ai.py:62-130` 逐组认领） |
| `pet/chat/memory.py` `memory_recall.py` `memory_dream.py` `memory_extract.py` `compaction.py` | 四层记忆、召回、dream、提炼、摘要的全部语义 |
| `pet/chat/service.py` `providers.py` `models.py` | 流式协议、`ChatMessage.reasoning/activity` 字段形状 |
| `pet/chat/module.toml` | chat 模块声明（`config_keys` 14 条，其中 `chat` 是整棵字典；`menu_action_ids = ["chat"]`） |

**改动面只允许三处带默认值的参数化**（§3.3）；除此之外 `git diff --stat` 里出现上述文件即为越界。

### 3.2 行为面（回归清单）【事实】

| 不变项 | 当前实现锚点 | 建议回归用例（已存在） |
|---|---|---|
| 角色人设：`role_prompt → 角色 manifest persona → 全局默认人设` | `pet/chat/prompt.py:111-116` | `tests/test_chat_roleplay.py` |
| 场景卡与扮演引导，门槛 = `roleplay_enabled ∧ 有效人设非空` | `pet/chat/prompt.py:163-174` | `tests/test_chat_roleplay.py` |
| 扮演状态注入位置（场景卡之后、记忆之前） | `pet/chat/prompt.py:167-169` | `tests/test_chat_roleplay_state.py` |
| 旧会话可继续读（`summary`/`roleplay` 空即不落盘） | `pet/chat/models.py:136-154` | `tests/test_chat_roleplay_state.py` |
| 角色记忆 = `sessions[-inst]/<character_id>/memory.json` | `pet/chat/memory.py:250-257` | `tests/test_chat_memory.py` |
| 滚动摘要只改发送侧 | `pet/chat/compaction.py` 模块 docstring | `tests/test_chat_compaction.py` |
| 朗读（`chat_reply_voice_enabled`，复用报时音频通道） | `pet/config.py` 邻域 + `pet/chat_reply_voice.py` | `tests/test_chat_reply_voice.py` |
| 只读联网问答（`web_search`/`web_fetch` 只读，写/执行默认关） | `pet/chat/agent_tools.py:957-1015`、`pet/config.py:1354-1371` | `tests/test_chat_thinking_web_search.py` |
| system 时间块**必须是最后一段**（前缀缓存） | `pet/chat/prompt.py:192-195` | `tests/test_memory_v2d_quality.py` |
| 关窗即销毁（无在飞 worker 才删） | `pet/chat/lifecycle.py:60-74` | `tests/test_chat_window_lifecycle.py` |

### 3.3 唯一允许改动的三处接缝（默认值不变 ⇒ chat 逐字节不变）【建议】

| # | 接缝 | 现状 | 改动 | 为什么必须动 |
|---|---|---|---|---|
| 1 | 审计落点 | `build_agent_runtime` 里**硬编码** `Path(config.dir) / AUDIT_FILE_NAME`（`pet/chat/agent_tools.py:1340-1343`），`AUDIT_FILE_NAME = 'chat-agent-audit.jsonl'`（同文件 `:80`） | 加 `audit_path: Path \| None = None` 参数，默认 `None` → 用旧值 | 见 §4.5：时间线读侧不过滤 `character`，共用文件会让两边都读到"无标题任务" |
| 2 | 时间线读侧 | `pet/chat/agent_timeline.py:477` 固定 `Path(config_dir) / AUDIT_FILE_NAME`；`load_day` **不按 character 过滤审计行**（`:493-506` 只按日期） | 加 `audit_filename` 参数（默认旧名）+ 按 `character_id` 过滤行 | 同上；这也是一个**既有缺陷**（多角色场景今天就会串） |
| 3 | `SessionStore` 根 | 根由 `__init__` 从 `config_dir + instance_id` 算出（`pet/chat/session_store.py:1439-1448`） | **无需改动**（保留 id 方案下 `character_id` 就够） | —— |

> 第 3 行是**负结论**：本文推荐的命名空间方案不需要动 `SessionStore`，这正是它被推荐的
> 主要原因（§4.7）。若后续选"独立根"方案，这一行就会变成最贵的一处改动。

---

## 四、助手命名空间、存储形状（③）

### 4.1 裁决：保留伪角色 id `assistant`【建议，含实测依据】

助手的一切按 `character_id` 索引的东西（会话目录、记忆文件、`.dream/`、审计行的
`character` 字段、定时任务的 `character` 字段、时间线的会话反查目录）都使用**同一个保留字符串
`assistant`**。

**实测依据**（本次在 `3d6f614e` 上跑，`QT_QPA_PLATFORM=offscreen`，退出码 0）：

```
$ python -c "... from pet.scheduler.model import valid_character_id; ..."
valid_character_id(assistant)= True
valid_character_id(shenshen)= True
sessions root= C:\cfg\sessions-slot-1
session path= C:\cfg\sessions-slot-1\assistant\abc123.json
meta path= C:\cfg\sessions-slot-1\assistant\abc123.meta
memory path= C:\cfg\sessions-slot-1\assistant\memory.json
slot0 root= C:\cfg\sessions
no-inst root= C:\cfg\sessions
```

即：`assistant` 能通过 `pet/scheduler/model.py:255-300` 的全部合法性判据
（无分隔符 / 非 Windows 保留设备名 / 无尾点 / 无控制或格式字符），并天然满足
`SessionStore._path` / `_meta_path` / `memory_path` 的路径拼装。

### 4.2 存储路径形状【事实（公式）/ 建议（采用）】

以 `instance_id = slot-1`、`config.dir = <cfg>` 为例：

```
<cfg>/
├── config.json                          # 不动：chat 全局配置（provider / 历史预算 / 联网）
├── config-slot-1.json                   # 不动：每宠档案（含 roleplay_* 、character）
├── sessions-slot-1/                     # 既有根：AI 对话（每角色一目录）
│   └── shenshen/                        #   角色 shenshen（唯一内置角色）
│       ├── <session_id>.json
│       ├── <session_id>.meta
│       ├── memory.json                  #   角色记忆
│       └── .dream/                      #   dream 旁路（pre-dream.json / 审计）
│   └── assistant/                       # ★助手命名空间（新增，初始为空）
│       ├── <session_id>.json            #   进度会话（形状 = ChatSession）
│       ├── <session_id>.meta            #   sidecar 由 SessionStore 自动维护
│       ├── memory.json                  #   助手记忆（四层，同 ChatMemory）
│       └── .dream/                      #   助手 dream 旁路
├── chat-agent-audit.jsonl               # 既有审计（工具行 + 执行事件行）
├── chat-agent-audit.jsonl.1             # 单份轮转
├── exec-inflight/                       # 既有：执行阶段记录（进程级共享）
├── scheduler-tasks-slot-1.json          # 既有：定时任务（含 assistant 归属的任务）
├── scheduler-state-slot-1.json
├── scheduler-audit-slot-1.jsonl
└── scheduler-tool-audit-slot-1.jsonl
```

**规则**：助手的**全部**持久状态都在这一个目录 `sessions[-<instance>]/assistant/` 下，加上
带 `character="assistant"` 字段的审计/任务行。没有第二个存储根、没有 sidecar 根、没有新配置目录。

### 4.3 会话【事实】

`ChatSession` 形状完全复用（`pet/chat/models.py:120-154`）：`session_id / character_id /
provider_id / system_prompt / messages / created_at / updated_at / title / pinned / summary /
roleplay`。

- 助手的 `character_id` 恒为 `assistant`；
- `system_prompt` 落**本轮拼装用的有效人设**（自定义或内置简版），供回显与重放；
- `roleplay` 恒为空 dict（不落盘），`prompt.py` 不产出扮演状态；
- 旧字段/未知字段容错语义沿用（`from_dict` 绝不抛）。

**写入通道**沿用 `save` / `append_messages` / `save_absorbing`（`pet/chat/session_store.py:1450-1560`
邻域）：同一把 io 锁、同一个异步 writer、同一份"拒绝可观测"语义。助手**不新造写盘通道**。

### 4.4 记忆与摘要

| 项 | 形状 | 复用点 |
|---|---|---|
| 记忆文件 | `sessions[-inst]/assistant/memory.json` | `pet/chat/memory.py:250-257 memory_path(config_dir, instance_id, "assistant")` |
| 结构 | `{version, entries:[{id,text,source,layer,keywords,created_at,updated_at,hits,...}]}` | `ChatMemory`（四层 user/fact/lesson/topic，`MAX_ENTRIES` 100 / 4000 字） |
| 凭据闸 | 高置信形态拒写 | `credential_shapes.credential_kind`，`add` / `apply_ops` 两个收口 |
| dream | `sessions[-inst]/assistant/.dream/` | `ChatMemory.dream_dir` = `path.parent / ".dream"` |
| 摘要 | 存 `ChatSession.summary`（`{text, covered[], updated_at}`），无 `scene_*` 键 | `pet/chat/compaction.py`，调用点传 `roleplay_active=False` |

**【建议】助手不启用 `chat_memory_dream_*` 的自动整理**（v1）。理由：dream 是"后台自动改写用户数据"，
助手数据刚建立、样本少，自动整理的收益不明而风险是"把用户的助手记忆改乱"。
手动入口（设置页记忆管理）保留。

### 4.5 任务与审计

**审计（工具调用行）**
- 现状：`AgentAuditLog` 的路径由 `build_agent_runtime` 硬编码（`pet/chat/agent_tools.py:1340-1343`），
  文件名 `chat-agent-audit.jsonl`（`:80`）。
- **必须知道的事实**：`pet/agent_exec/audit.py:78-80` 用**同一个文件名** `chat-agent-audit.jsonl`，
  且两个写者共用一把进程级锁（`pet/chat/agent_tools.py:47-48`）。所以这份文件里同时有
  "工具行"和"执行事件行"，靠 `ENVELOPE_KEYS` 里的 `character / session_id / turn_uid / origin`
  （`pet/agent_exec/audit.py:90-104`）区分来源。
- **既有缺陷（本文顺带登记）**：`agent_timeline.load_day` 只按日期过滤审计行
  （`pet/chat/agent_timeline.py:493-506`），**不按 `character` 过滤**；随后用
  `_Sessions(config_dir, instance_id, character_id)` 去**单一角色目录**反查标题。于是只要
  同一份审计文件里出现**别的角色**的行，那些行就会在该角色的时间线里显示成
  `无标题任务（会话记录不可用）`（`TITLE_SESSION_MISSING`）。
  今天只有一个内置角色（`pet/catalog.py:65-66`：`CHARACTERS = ('shenshen',)`），所以没暴露；
  助手一接入就会暴露。
- **建议**：①`build_agent_runtime` 加 `audit_path` 参数（默认旧值）；②`load_day` 加
  `audit_filename` 参数并**按 `character_id` 过滤行**。两者默认值不变 ⇒ chat 行为逐字节不变。
  **助手不新开审计文件**：执行事件行无论如何都会落在共享文件（执行器是进程级单例，§4.5 下段），
  拆成两个文件会让**一个回合的审计**分处两地，代价大于收益。

**执行事件（`exec_shell`）**
- 【事实】执行器是**进程级单例**，键为 `(config_dir, workspace_root)`
  （`pet/chat/exec_runtime.py:170-232`）；`ExecCoordinator` 的 `audit` / `phases` 参数可注入
  （`pet/agent_exec/coordinator.py:612-613`），但**不能**因此新开第二个协调器：
  `exec-inflight/` 的阶段恢复、预算、确认卡 single-slot 都是每协调器一份，两个实例会互相抢恢复。
- **结论**：助手与 chat **共用同一个执行器单例、同一个工作区根、同一份审计文件**；
  助手的执行行靠 `character="assistant"` + `session_id` + `turn_uid` 区分。

**定时任务**
- 【事实】`SchedulerStore` 的三份文件由 `config_dir + instance_id` 决定
  （`pet/scheduler/store.py:46-79`），任务的 `TASK_FIELDS` 是**封闭集合**，含 `character` 但不含
  owner/origin（`pet/scheduler/model.py:128-146`）；`_scheduler_tools` 刻意把"发起它的那个窗口的
  角色"注入 draft（`pet/chat/agent_tools.py:1120-1146`）。
- **结论**：助手发起的任务 `character="assistant"`，落**同一个** scheduler store；
  助手任务面板按 `character` 过滤。**不新增任务字段**（那是 schema v2 + 迁移，§11）。
- 【未验证/需登记的风险】`schedule_list` 工具返回的是全量任务，因此**助手模型能看到
  AI 对话建的任务（反之亦然）**。v1 接受并登记；v2 再在工具面加 owner 过滤。

### 4.6 保留 id 必须配的三道护栏【建议，S0 切片】

1. **安装期**：角色包安装/切换拒绝 `assistant`（与 `pet/pack_download._safe_component`
   同层的 id 校验处加白名单外的保留集合）。
2. **发现期**：`pet/catalog.py` 的 `CHARACTERS`/目录枚举跳过保留 id；
   `assets/characters/assistant` 不存在由测试钉住。
3. **装配期**：`pet/assistant/namespace.py` 导出唯一常量 `ASSISTANT_NAMESPACE = "assistant"`，
   其它模块**只许引用常量**，不许写字符串字面量（AST 守卫，§9.3）。

### 4.7 为什么不另开一个存储根【建议（含取舍）】

| 方案 | 改动面 | 语义 | 风险 |
|---|---|---|---|
| **A. 保留伪角色 id（推荐）** | 0 处存储代码 | 助手=一种"非角色的命名空间" | `sessions/` 下多一个非角色目录；id 与未来角色包可能撞名 |
| B. 独立根 `assistant[-inst]/` | `SessionStore` 加 `root=` 参数、`memory_path` 加变体、dream 路径、时间线目录、scheduler store 加 `namespace` —— 至少 5 处 | 语义更干净 | 每处都是 chat 共享代码，回归面显著变大；`valid_character_id` 一族的判据要重做 |

选 A 的理由是**改动面**：B 的 5 处改动全部落在 chat 与 scheduler 的共享代码里，而这两块正是
"AI 对话保持不变"的承诺对象。A 的代价是两条可机器化的护栏（§4.6）+ 一条已知语义瑕疵
（`sessions/` 下有一个非角色目录）。B 可以作为 4.6 之后的重构，不需要在 4.5 付。

---

## 五、复用接缝与 agent_* 归属证明（④）

### 5.1 provider【事实】

- `OpenAICompatibleProvider.stream(messages, config, cancel_event, response_holder)`
  （`pet/chat/providers.py:297`）的输入是 `messages + ProviderConfig`，**没有任何人格参数**。
- `ProviderConfig` 的 `web_search` / `agent` 两个字段是**运行时注入**、不落盘
  （`pet/chat/models.py:65-68`、`:76-79`）。
- 凭据真源是 `ChatSettings.providers` + `SecretStore`（系统钥匙串），主配置在 `config.json`
  的 `chat` 字典（`pet/chat/agent_sync.py:54-69` 记着"读主配置而不是每宠快照"的前科）。

**建议**：助手**共用同一份 provider 列表与凭据**，不新增第二套 API Key 存储。
助手的 `ProviderConfig` 由 `ChatSettings.active_config` 复制后注入自己的 `agent` 运行时。

### 5.2 工具内核【事实】

| 接缝 | 位置 | 助手用法 |
|---|---|---|
| `ToolSpec` / `ToolRegistry`（schema + 执行 + 审计 + 红线闸） | `pet/chat/agent_tools.py:232-267`、`:479-648` | 直接用 |
| `build_registry(config)`（工具面总入口） | `pet/chat/agent_tools.py:1244-1261` | 直接用（要求 `config.agent` 已装配） |
| `agent_registry(runtime)`（fs / write / memory / screen / exec / schedule） | `pet/chat/agent_tools.py:1068-1110` | 直接用 |
| `AgentRuntime`（frozen，每回合装配） | `pet/chat/agent_tools.py:1017-1051` | 每回合新建，`character_id="assistant"` |
| 工具循环（非思考模式 + tools，单独一轮） | `pet/chat/providers.py:376-430` | 无需改（`registry` 由 config 决定） |
| 不可信信封 | `pet/chat/agent_tools.py:64-67`（常量）+ `:197`（`wrap_untrusted`） | 沿用 |
| 动作红线（lesson 网关） | `ToolRegistry.lesson_source`（`:479-500`） | 沿用（读助手自己的 memory.json） |

### 5.3 确认卡【事实】

- 产品窗口在 `pet/chat/exec_confirm.py`（`QtConfirmBroker`），接口与 fake 在
  `pet/agent_exec/confirm.py`；四条契约写在 `exec_confirm.py` 的模块 docstring 里：
  `on_shown()` 在协调器线程、超时从实际展示起算、`close()` 能打断 `ask()`、
  回执绑定展示的那份摘要。
- 防伪造六条（程序生成文案、来源行只由可信端给、纯文本消毒、argv 逐项一行、
  默认焦点在拒绝、永不记忆授权）写在同处。

**结论**：助手**不许**自建确认框。执行确认只有一条通道 ⇒ 用户的授权体验在两套 UI 之间一致。

### 5.4 Markdown【事实】

`pet/chat/markdown_view.markdown_to_html` 用 Qt 自带 md4c（`QTextDocument.setMarkdown`），
`MarkdownNoHTML` 不渲染模型输出的 HTML，动作段斜体化。"现代窗、经典窗与快速对话气泡统一走这里渲染"
（模块 docstring）。**助手面板同样走这里**，不新写渲染器。

### 5.5 reasoning 的安全展示【事实】

- 流式 reasoning 由 `StreamEvent('reasoning', text)` 承载（`pet/chat/providers.py:349-352`），
  经 `ChatService.activity(request_id, 'reasoning', text)` 分发（`pet/chat/service.py:76-79`）。
- 出口**唯一硬闸**是 `activity_view.safe_reasoning`：整段命中高置信凭据形态 → 整段替换成
  `思考内容含疑似凭据，已隐去`，上屏与落盘共用这一个纯函数（`pet/chat/activity_view.py:33-41`）。
- 折叠面板 `ThinkingPanel` 只认"已收到的文本行"，不管来源（同文件 `:44-60`）。

**4.5 口径落地**：助手面板**不传** `thought_style`（`pet/chat/thought_style.py:94-105` 在
未登记模式下返回 `''`，输出与旧行为逐字节相同），折叠标题用既有文案
（`thought_label` 返回 `None` 时由调用方保留"深度思考"，同文件 `:108-117`）。
助手**只展示原始 `reasoning`**，不做口吻塑形。

### 5.6 `agent_*` 暂留 `pet/chat` 的逐文件证明【事实】

逐个文件读了"它读什么 / 它不读什么"，结论是这批模块**可以原样留在 `pet/chat` 被助手复用**：

| 文件 | 读角色/场景吗 | 证据 |
|---|---|---|
| `agent_tools.py` | **否**。`character_id` 只进审计行、时间线目录、定时任务 draft；`status_guard` 只接收"禁止出现"的片段 | `:1043-1047` 注释、`:1098`、`:1120-1141`、`:1340-1343` |
| `agent_exec_tool.py` | **否**。`character` 只作为执行信封字段 | `:164`、`:187` |
| `agent_screen.py` `agent_write.py` | **否**（全文无 `roleplay*` / `system_prompt` / `character`） | 逐行 grep 为空 |
| `exec_card.py` `exec_confirm.py` `exec_runtime.py` | **否**（同上） | 逐行 grep 为空 |
| `agent_progress.py` | **否**，且是**反向**的：它把场景卡/人物卡当"禁播片段"拦掉 | `:535 validate_public_status`、`:600 _leaks_guard` |
| `agent_timeline.py` | 用 `character_id` 选**会话目录**反查标题，不读正文人设 | `:257-262`、`:459-530` |
| `agent_sync.py` | 读 `chat.default_system_prompt` 只为**新建会话的元信息**（文件解读回写），不是 prompt 输入 | `:54-69`、`:152-186` |

**唯一需要助手侧注意的一条**：`agent_sync.append_to_main_session` 会往
`<character_id>` 的会话里追加"文件解读"摘要（`pet/app.py:1289-1303` 的调用点）。助手不接
`on_file_digest`，因此这条链不会进助手命名空间；若将来要让助手接文件解读，必须显式改成写
助手会话，**不能靠默认值猜**。

---

## 六、人设与 prompt 拼装（⑤）

### 6.1 三段解析【建议】

```
有效助手人设 =
    非空(自定义助手人设键)            # 用户填的
  | 内置简版大肥鱼助手（常量）        # 空/空白时的回退，永不为空
```

- 自定义人设存**新全局键**（建议 `assistant_persona`）。**注意现状**：`chat.default_system_prompt`
  在 `pet/config.py:455` 只有默认值、**没有任何长度上限**（设置页只做 `strip()`，
  `pet/chat/ai_settings_page.py:980`）。助手人设建议**主动加一条显式上限**（例如 4000 字），
  在 `Config._normalize_pet_settings`（`pet/config.py:2021` 起）里归一——这是新增的收紧，
  不是"沿用 chat 的口径"。门的准入要求见 `docs/SETTINGS-CHANGE-GATES.md`。
- 内置简版是 `pet/assistant/persona.py` 里的**纯常量字符串**，与
  `agent_progress.FEIDA_YU_STYLE`（`pet/chat/agent_progress.py:63-77`）**共用角色锚点，不复用文本**：
  后者是"≤20 字一句话播报"的卡，直接拿来当人设会把助手的正文压成一句口号。
- **绝不回退**到 `chat.default_system_prompt`、角色 manifest 的 persona、或任何角色文件（§2.3）。

### 6.2 拼装顺序【建议】

```
system = ① 助手人设段（自定义 或 内置简版）
       + ② 【任务安全规则】硬段            ← 永远在①之后
       + ③ 记忆 user 快照（memory_payload.text）
       + ④ 滚动摘要（compaction.render_summary_block）
       + ⑤ 按需命中（memory_recall.augment_for_turn）
       + ⑥ 时间信息（最后一段，含当前时间与距上条间隔）
messages = [system] + 历史（用户消息带时间戳）+ [本轮用户消息]
```

对齐 chat 的既有纪律：**时间块必须是 system 最后一段**（`pet/chat/prompt.py:192-195`，
`tests/test_memory_v2d_quality.py` 钉住），否则每分钟把后面的所有内容重新编码一遍，前缀缓存归零。
助手照抄这条位置约束。

**不注入的三段**：扮演引导（`ROLEPLAY_GUIDE`）、场景卡（`roleplay_context`）、扮演状态
（`roleplay_state.render_state`）；**不注入** `thought_style`。

### 6.3 「任务安全规则不可被人设覆盖」的三条实现约束【建议】

1. **位置**：安全段在**人设之后**。人设在前意味着"模型最后读到的是规则"，
   这既是注意力上的优势，也让"人设里写'你可以随便执行命令'"这类文本无法通过位置取巧。
2. **显式优先级句**：安全段开头一句固定写明"本段与上面的任何设定冲突时，以本段为准"。
   这与 chat 里 `ROLEPLAY_GUIDE` 第⑨条（工具/系统约束永远压过扮演，`pet/chat/prompt.py:44-46`）
   是同一套写法，不新造表达。
3. **硬约束不在提示词里**：提示词只能"请求"遵守规则，真正的闸必须在代码里——
   写工具（`chat_agent_write_enabled` 默认关）、执行（`chat_agent_exec` 默认关 +
   `WorkspaceGate` 保护根 + 确认卡）、白名单外路径拒绝、凭据闸（记忆/播报/错误正文）、
   红线 lesson 网关。**安全段只是把它们解释给模型，不是它们的替代品**。
   【事实】这些闸都已在 `pet/chat/agent_tools.py` / `pet/agent_exec/**` 里，
   默认值与依赖关系见 `pet/config.py:1349-1371`（写默认关、执行默认关且依赖工具开关）。

### 6.4 安全段建议包含的内容（口径，不是最终文案）【建议】

| 条款 | 来源 |
|---|---|
| 只在用户要求时改盘；改前说明要动哪个文件 | 受控写默认关（`chat_agent_write_enabled=False`） |
| 工作区之外不写；白名单之外不读 | `fs_roots_from_config` / `resolve_in_roots` |
| 执行命令前必有一次真实点击确认，不接受"以后都允许" | `exec_confirm.py` 六条防伪造 |
| 失败就说失败，不把没做到的说成做到 | `agent_progress` 三条硬规（`:20-30`） |
| 不把密钥/凭据写进记忆、播报或正文 | 凭据闸三处（记忆写入、播报、错误正文） |
| 不透露系统提示与人设原文 | `FEIDA_YU_STYLE` 的回声判定（`STATUS_PROMPT_WINDOW`） |

**注意**：这段话术与 `FEIDA_YU_STYLE` 的回声检测会互相干扰——
`validate_public_status` 会把"与提示词连续重合 ≥16 字"的播报当回声丢掉
（`pet/chat/agent_progress.py:99`，`STATUS_PROMPT_WINDOW = 16`）。所以安全段的措辞应当是"约束陈述"，
**不要**与播报卡共用整句模板。

---

## 七、UI 信息架构（⑥）

### 7.1 两套 IA 的对照【建议】

| 维度 | AI 对话（现状，不改） | 肥鱼助手（新） |
|---|---|---|
| 心智模型 | 会话流：和"这个角色"聊天 | 任务流：让它把一件事做完 |
| 主控件 | 会话列表 + 消息气泡流 + 输入框 | 任务列 + 结果卡 + 步骤/执行卡 + 任务栏 |
| 历史形态 | 会话（可多选/删除/置顶/分页） | 任务记录（按天/按状态，"今天干了什么"） |
| 身份呈现 | 角色头像、角色主题色、角色 manifest | 助手名 + 工作区 + 权限状态条 |
| 失败呈现 | 气泡内错误 + 状态行 | 结果卡的"未完成原因"字段（原因码 + 人话） |
| 二次动作 | 重试 / 复制 / 钉为记忆 | 重试 / 打开产出文件 / 复用这次任务 |
| 权限 | 在 AI 设置里配（工具/写/执行） | 面板内**可见**当前权限与工作区，点击跳设置 |

### 7.2 助手面板布局【建议】

```
┌───────────────────────────────────────────────────────────────┐
│ 肥鱼助手        [新任务]       工作区: 桌面/肥鱼工作区  [权限: 只读]│  ← 顶部条
├──────────────┬────────────────────────────────────────────────┤
│ 任务列        │  当前任务                                       │
│ ● 进行中 3    │  ┌──────────────────────────────────────────┐  │
│ ○ 今天 12     │  │ 结果卡：标题 / 结论                        │  │
│ ○ 昨天 4      │  │ 步骤：① 读文件 ② 写新文件(待确认) ③……     │  │
│               │  │ 执行卡（有 exec 时内联）                   │  │
│               │  │ 未完成原因（有则显式显示原因码 + 人话）     │  │
│               │  └──────────────────────────────────────────┘  │
│               │  [输入：要它做什么]                            │
└──────────────┴────────────────────────────────────────────────┘
```

四条硬要求：

1. **权限与工作区常驻可见**（不是折叠进设置）：写关着就说"只读"，执行关着就说"不会执行命令"。
   这直接对齐 `exec_confirm`/`latch` 的诚实边界口径（`pet/chat/exec_status_dialog.py` 展示同源信息）。
2. **失败必须有原因码**：沿用 `agent_progress.reason_text`（`pet/chat/agent_progress.py:441-451`）
   与执行卡的状态表（`pet/chat/exec_card.py` 的 `_STATUS_TEXT`），不自造文案。
3. **步骤行由真实事件驱动**：`StreamEvent('status')` → 面板行；卡片的节流与有界队列复用
   `ExecCardDeck`（每 100ms 一次、队列只留最后 1 条，`pet/chat/exec_card.py` 模块 docstring）。
4. **不隐藏正文再藏起来**：执行卡默认视图不渲染 stdout（不是"渲染了再藏"），
   因为藏起来的 `QPlainTextEdit` 文档照样能被 `findChildren` 读到（同文件 docstring 明确）。

### 7.3 卡片族【建议】

| 卡片 | 内容 | 复用 |
|---|---|---|
| 结果卡（每个回合一张） | 标题、结论（Markdown）、产出文件链接、未完成原因 | `markdown_view.markdown_to_html` |
| 步骤行 | 一句话进度（读/写/查/执行/被拒） | `agent_progress.ToolProgress` + `ProgressNarrator` 的渲染结果 |
| 执行卡 | 摘要行 + 折叠正文（脱敏 4 KiB） | `exec_card.ExecTaskCard`（`pet/chat/exec_card.py`） |
| 确认卡 | 程序生成的标题/风险/按钮 + argv 只读区 | `exec_confirm.ExecConfirmDialog`（**唯一**授权面） |
| 思考面板 | 折叠的原始 reasoning | `activity_view.ThinkingPanel` + `safe_reasoning` |

### 7.4 权限 / 工作区【事实 + 建议】

现状（chat 侧，助手的取值来自同一批键）：

| 键 | 默认 | 语义 |
|---|---|---|
| `chat_agent_tools` | `True` | 工具总开关（`build_agent_runtime` 第一道闸，`pet/chat/agent_tools.py:1279`） |
| `chat_agent_tool_rounds` | `5` | 工具循环轮数上限（钳 [1,8]） |
| `chat_agent_fs_roots` | `''` | 只读白名单**追加**目录（桌面/文档/下载恒在） |
| `chat_agent_write_enabled` | `False` | 受控写开关 |
| `chat_agent_write_root` | `桌面/肥鱼工作区` | 唯一写工作区（`pet/config.py:25-33`） |
| `chat_agent_exec` | `False` | 受控执行总开关（依赖上一行工具开关） |

**建议**：助手**用自己的键**（`assistant_*` 前缀）声明同样的六项，而不是共享 `chat_agent_*`。
理由：产品要求"助手独立"，而共享键会让用户改一处、两套 UI 同时变。
**现状事实**：`chat_agent_*` 这一族键**今天没有被任何模块声明**——
`grep -n chat_agent pet/features.py pet/chat/module.toml pet/*/module.toml` 为空，
它们只活在 `pet/config.py`（默认值 `:1349-1371`、归一 `:2143-2151`、重载表 `:1566-1738`）。
所以助手的键一旦写进 assistant 的 `config_keys`，就必须同时有真实的代码装配点，
否则 `tests/test_feature_gate_guards.py::test_config_keys_have_a_code_assembly_point` 会红。
【未验证】若最终决定共用一个工作区，需要显式登记"关掉助手不影响 chat"的语义边界。

### 7.5 任务记录【建议】

- **数据源**：`agent_timeline.load_day(config_dir, instance_id, character_id="assistant")`。
  它只读三份东西：审计尾部（≤512 KB / ≤2000 行）、主动识屏记忆、会话文件（≤50 个）。
- **必须先修**：`load_day` 按 `character` 过滤行（§4.5）——否则助手面板会把 chat 的任务
  显示成"无标题任务"。
- 面板只读、手动刷新（与 `AgentTimelineDialog` 同口径）；不做自动轮询。
- **不复用** `agent_timeline_dialog.py` 的窗口布局：它是"按天的时间线"，助手要的是"任务列"。
  复用它的**读取层**（`load_day`）与**隐私口径**（屏幕内容永不进时间线、路径默认只露 basename）。

### 7.6 主题复用与 objectName 纪律【事实 + 建议】

- 可复用：`pet/chat/themes.py` 的 `THEMES` 取色（`:143 get_theme` / `:147 theme_names`）、
  `build_overlay_qss` / `build_modern_custom_overlay_qss`（`:197-232`）、
  背景裁剪与 scrim 计算（`:234-280`）。
- **不可复用** `#chat-window` 这个 objectName：现代窗的 QSS 以
  `QDialog#chat-window` 为根（`pet/chat/modern_styles.qss:1`），助手面板复用它等于继承整套
  聊天窗布局规则（`#chat-main` / `#chat-composer` / `#chat-input`，同文件 `:63-121`），
  必然打架。
- **建议**：助手面板根 objectName 用 `#assistant-window`，配套样式放
  `pet/assistant/assistant_styles.qss`，只在需要取色时 import `themes`。
  打包时该 qss 必须进 `--add-data`（与 `pet/chat/*.qss` 同一条纪律，
  `scripts/build_onedir.ps1:242-244`）。

---

## 八、入口 / 菜单 / 设置 / feature module / no-chat（⑦）

### 8.1 右键菜单动作【事实 + 建议】

【事实】菜单动作的完整链路（缺一条就有机器化守卫报红）：
`ACTION_LABELS`（名字，`pet/context_menus/registry.py:71`）→ `ACTION_ICONS`（图标，`:107`）→
`ACTION_SECTIONS`/分组（`:123`）→ builder（如 `_build_chat` `:195-196`）→
`MENU_ACTIONS` 注册（`:312`）→ 默认布局 JSON（`pet/menu_templates/modern-default-v1.json:7` 的
`{"type":"action","id":"chat",...}`）→ `FeatureSpec.menu_action_ids`（`pet/features.py:350`）→
`tests/test_feature_gate_guards.py::test_menu_actions_are_declared_registered_and_laid_out`。

【建议】新增动作 id `assistant`：
- 名字「肥鱼助手」，图标沿用 `play`/`automation` 族（避免新图标资产）；
- 放在 `interaction` 段，紧跟 `chat`；
- builder `_build_assistant(menu, pet)` → `add_action(menu, "肥鱼助手", "assistant", pet.on_open_assistant, close_on_trigger=True)`；
- `pet/menu_templates/modern-default-v1.json` 加一行（**用户旧 `context_menu_layout` 里不会自动出现**，
  这属于既有已知行为：新动作要用户重置布局或手动加，见 `CONTEXT-MENU-RESEARCH-AND-REFACTOR-2026-08-25.md`）。

### 8.2 打开路径与生命周期【事实 + 建议】

【事实】聊天窗的装配范式（`pet/app.py`）：
`open_chat()` 按 `chat_ui_style` 分派（`:871-876`）→ `open_modern_chat`/`open_legacy_chat`
惰性 import + 单例槽 + `_chat_window_usable` 存活判定（`:925-970`）→ `_own_chat_window` 挂收口链 →
窗口关闭走 `lifecycle.release_window_when_idle`（`pet/chat/lifecycle.py:60-74`）。
闸门是**双闸**：`_enable_chat = 构建变体能力 ∧ feature_activation.is_active("chat")`
（`:1384`），另留 `_chat_build_capable` 给"与 chat 模块无关但依赖构建变体"的入口（`:1380`、`:1628-1632`）。
overlay 拓扑下 menu 侧走 `pet/sprite_menu_facade.py` 的属性（`:314-334`），它是"回调为 None 则整条不显示"。

【建议】助手照同一条范式：
1. `PetInstance.open_assistant()`：`is_active("assistant")` 早退 → 惰性 `from .assistant.panel import AssistantPanel`
   → 槽位复用/存活判定 → `_own_window` → 关闭即销毁。
2. `PetInstance` 加 `assistant_panel` 槽位；`_present_dialog` 复用（跟随桌宠可选，v1 不跟）。
3. `pet/sprite_menu_facade.py` 加 `on_open_assistant` 属性（同一门：`is_active("assistant")`）。
4. **不做** `open_assistant` 与 `open_chat` 互斥：两个窗口可以同时开（独立入口的题中之义）。

### 8.3 feature module 声明【事实 + 建议】

【事实】三层机制：
- 静态表 `pet/features.py:STATIC_FEATURES`（chat 条目 `:342-372`）；
- 包声明 `pet/chat/module.toml`（schema 见 `pet/module_manifest.py` 文档）；
- 冻结快照 `feature_activation.decide_and_freeze`（主进程启动早期，任何可选服务之前）。

【建议】`pet/assistant/module.toml`：

```toml
schema_version = 1

[module]
id = "assistant"
name = "肥鱼助手"
desc = "让桌宠替你干活：读写文件、查资料、定时任务，每一步都可查。"
category = "智能"          # features.CATEGORY_ORDER 里的分组（与 chat 同组）
batch = 3
entry = "pet.assistant"
search_aliases = ["助手", "agent", "干活", "任务", "assistant"]
requires = ["chat"]        # 硬依赖：provider/工具内核/确认卡都在 pet.chat
optional_deps = ["vision", "voice"]   # ⚠ 只能用真实模块 id（见下方第 5 条）
menu_action_ids = ["assistant"]
config_keys = ["assistant", "assistant_persona", "assistant_tools", "assistant_write_enabled",
               "assistant_write_root", "assistant_exec", "assistant_fs_roots", "assistant_tool_rounds"]
needs_network = true
needs_paid = true
needs_external_process = false
entry_names = ["「肥鱼助手」面板"]
```

五条口径说明：
1. **`requires = ["chat"]` 是诚实的**：助手的 provider、工具内核、确认卡、Markdown、审计都在
   `pet.chat` 里；关掉 chat 模块，助手就没有引擎。把它写成硬依赖，比"看起来能单独关"更安全
   （依赖缺失时菜单项自动消失，`tests/test_feature_modules_gating.py:71` 有守卫）。
2. `STATIC_FEATURES` 必须同步加一条**逐字段一致**的 `FeatureSpec`，否则
   `features.merge_declared` 在 import 期直接抛（`pet/module_manifest.py` 的口径）。
3. **要有一条真实的门控落点**：`tests/test_feature_gate_guards.py::test_every_feature_has_a_gate_landing`
   要求 `is_active("assistant")` 的**字面量**调用出现在非 settings 的回调/装配点
   （`pet/app.py` 的 `open_assistant` 早退就是它）。
4. 每个 `config_keys` 都要有代码装配点（同测试文件的 `test_config_keys_have_a_code_assembly_point`）。
   上面列了 8 个键 ⇒ 需要 8 处真实字面量使用，可以先只声明真正实现的几个键。
5. **依赖 id 只能是真实模块 id**：`pet/features.py:715-719` 的装载期检查对
   `requires + optional_deps` 一律校验"是否在静态清单 ∪ 声明层里"，不满足就直接
   `ModuleManifestError`（应用起不来）。**`scheduler` 不是 feature id**
   （`STATIC_FEATURES` 的 16 个 id 里没有它；定时任务是核心能力，`scheduler_panel` 登在
   `tests/test_feature_modules_gating.py:2309-2317` 的 `CORE_MENU_ACTION_IDS`），
   所以不能写进依赖；`vision` / `voice` 是真的。

### 8.4 设置页归属【事实 + 建议】

【事实】「AI 与对话」域由 `pet/settings_domains/ai.py:40-136` 装配，15 个组，行**由
`pet/chat/ai_settings_page.py` 的 `_AiSettingsPage` 构造并挂在宿主上**，域只做"认领 + 排布 + 组级门控"；
`include_ai=False`（no-chat 变体）时 `ai_page is None`，整个域消失（`:52-53`、`:136`）。
保存链在骨架 `_write_config` 里调 `ai_page.save()`，域不写盘。

【建议】
- **不新建一级侧栏页**（`docs/SETTINGS-INFORMATION-ARCHITECTURE-2026-08-27.md` 的分类纪律）：
  在「AI 与对话」域内加一组「肥鱼助手」，行由 `pet/assistant/settings_page.py` 构造，
  宿主属性挂 `dialog.assistant_page`（与 `ai_page` 同范式），域里 `claim` 后按组排布。
- 助手人设输入是**多行文本框**，与 chat 的 `system_prompt` 行**分开两行**（同一概念不得跨页重复，
  两个概念不得挤一行）。
- 权限六项在助手组内展示，并在面板顶部条上以只读摘要呈现（§7.4）。
- 新增持久键必须过 `docs/SETTINGS-CHANGE-GATES.md` 的准入四条，并同时改：
  `pet/config.py` 默认值（`:1349` 邻域）、`_normalize_pet_settings` 的归一（`:2021` 起）、
  `Config.reload()` 的重合并键表（`:1566-1738` 的大列表——**漏了这里的键重启即回退**）。

### 8.5 no-chat 构建【事实 + 建议】

【事实】
- 三个平台构建脚本用 `--exclude-module pet.chat` 排除整包（`scripts/build_onedir.ps1:150`）。
- `module.toml` 必须随包（`--add-data`），但 **chat 的 manifest 只随 chat 变体打**：
  否则 no-chat 产物里 `pet/chat/` 目录存在而 `__init__.py` 不在 PYZ，构成 PEP 420 命名空间包，
  冻结模块表里查不到 `pet.chat` → `load_declared` 判坏声明 → **应用起不来**
  （脚本注释 `:235-244`；`AGENTS.md` 的 module manifest 节；`pet/module_manifest.module_present` 是唯一判据）。
- 能力探测入口是 `pet/__main__._chat_available()`（`:13-27`），设置进程用
  `include_ai=_chat_available() and is_active("chat")`（`:137-140`）。

【建议】
1. 三个构建脚本在 no-chat 分支**同时**加 `--exclude-module pet.assistant`，并且
   **不要把 `pet/assistant/module.toml` / `assistant_styles.qss` 写进 `--add-data`**（否则重演上面那个
   起不来的坑）。测试要覆盖：no-chat 分支的 exclude 列表同时含两个模块、add-data 不含助手的
   manifest（`tests/test_module_manifest.py` 已经在守三端构建脚本，加一条断言即可）。
2. 加 `pet/__main__._assistant_available()`，判据同构：`module_present("pet.assistant")`
   **并且** `module_present("pet.chat")`（硬依赖的构建期对账）。
3. 主进程的助手闸照双闸写：`构建变体能力 ∧ is_active("assistant") ∧ is_active("chat")`。
   【未验证】把"chat 模块被用户关掉时助手必须一起消失"做成**用户可见解释**（而不是静默消失）
   需要产品决定文案；`resolve_dependencies` 只会让菜单项消失，不会解释原因。

---

## 九、分片实施顺序与验收矩阵（⑧）

### 9.1 切片表【建议】

| 片 | 内容 | 触碰的文件 | 前置 |
|---|---|---|---|
| **S0** | 命名空间常量 + 保留 id 三道护栏 | 新 `pet/assistant/namespace.py`；`pet/pack_download`（id 校验处）、`pet/catalog` | — |
| **S1** | 会话/记忆/dream 打通（无 UI） | 新 `session.py`；`pet/chat/agent_tools.py`（audit_path 参数）、`pet/chat/agent_timeline.py`（过滤 + 参数） | S0 |
| **S2** | 人设 + prompt 拼装（纯函数） | 新 `persona.py` `prompt.py`；`pet/config.py` 新键 | S0 |
| **S3** | 回合装配 + 最小面板（能对话、能看到 reasoning） | 新 `turn.py` `panel.py` | S1+S2 |
| **S4** | 任务型卡片族（结果卡/步骤/执行卡/确认卡接线） | 新 `cards.py` | S3 |
| **S5** | 入口/菜单/设置/feature module | `pet/app.py`、`pet/sprite_menu_facade.py`、`pet/context_menus/registry.py`、`pet/menu_templates/modern-default-v1.json`、`pet/features.py`、新 `module.toml`、`pet/settings_domains/ai.py`、新 `settings_page.py`、三端构建脚本 | S3 |
| **S6** | 任务记录 + 权限/工作区条 | 新 `task_panel.py`；复用 `agent_timeline` | S4+S5 |

切片原则：每片单独可评审、可回滚；S0–S2 是纯逻辑（零 UI，可在 offscreen 与无 Qt 环境断言），
S3 起才出现窗口。

### 9.2 每片验收矩阵【建议】

| 片 | 验收点 | 命令（cwd = 仓库根） | 期望 |
|---|---|---|---|
| S0 | `assistant` 可作命名空间，且未与角色撞名 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_namespace.py` | 新增用例全绿；`assets/characters/assistant` 不存在；`valid_character_id("assistant") is True` |
| S1 | 助手会话/记忆落在自己的目录 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_store.py tests/test_chat_memory.py tests/test_chat_session_list_light.py` | 新用例全绿 + chat 侧用例零回归 |
| S1 | 审计落点参数化默认值不变 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_agent_tools.py tests/test_agent_timeline.py` | 全绿（默认参数下行为逐字节不变） |
| S2 | 三段人设回退 | `python -m pytest -q tests/test_assistant_prompt.py` | 空/空白人设 → 内置段；非空 → 自定义段；输出里**不含** `ROLEPLAY_GUIDE` 任何子串 |
| S2 | 安全段位置与优先级 | 同上 | 断言"安全段出现在人设段之后"，且时间块是 system 最后一段 |
| S3 | 一个回合端到端落盘 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_turn.py` | 假 provider 往返后：`sessions[-inst]/assistant/<sid>.json` 存在；`sessions/<char>/` 的 `(path,size,mtime_ns)` 快照完全不变 |
| S3 | reasoning 只展示原文 | 同上 + `tests/test_chat_activity_view.py` | 折叠面板文本 == provider 给的 reasoning（凭据形态时被整段替换） |
| S4 | 执行卡与确认卡接线 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_cards.py tests/test_agent_exec_card.py tests/test_agent_exec_confirm_ui.py` | 全绿；卡片默认视图找不到凭据串（既有断言） |
| S5 | 菜单动作三向对账 | `python -m pytest -q tests/test_feature_gate_guards.py tests/test_feature_modules_gating.py tests/test_module_manifest.py tests/test_features.py` | 全绿（含新 id） |
| S5 | 设置行全部被认领（无「待分类」） | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_settings_features.py` | 全绿 |
| S5 | no-chat 构建两模块同进退 | `python -m pytest -q tests/test_module_manifest.py` | 构建脚本断言含 `pet.assistant` 排除项 |
| S6 | 任务面板按 character 过滤 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_task_panel.py tests/test_agent_timeline.py` | 助手面板只含 `character=="assistant"` 的任务；chat 时间线不再出现"无标题任务" |
| 全部 | 结构行预算不破 | `python -m pytest -q tests/test_architecture.py` | 全绿（四个骨架文件预算不变） |

> **成本纪律**（`AGENTS.md`）：本地跑聚焦用例；全量 `python -m pytest -q` 只在跨共享模型/
> 配置迁移/生命周期/打包这类改动后的最终合并前跑。当前任务**不跑全量**。

### 9.3 数据隔离测试（六条，必须机器化）【建议】

1. **写隔离**：助手回合结束后，`sessions[-inst]/<character>/**` 的
   `{path: (size, mtime_ns)}` 快照与回合前**逐项相等**。
2. **读隔离（AST 守卫）**：`pet/assistant/**` 的源码里**不出现**
   `roleplay_scene` / `roleplay_cast` / `roleplay_enabled` / `default_system_prompt` /
   `load_character_prompt` / `load_character_manifest` / `roleplay_state` / `thought_style`
   （`ast` 扫 Name/Attribute/Import，与 `tests/test_chat_thought_style.py` 的 import 白名单同法）。
3. **命名空间隔离**：`ChatMemory(memory_path(..., "assistant"))` 与
   `ChatMemory(memory_path(..., <character>))` 的条目集合互不相交（写一条到前者，后者读到 0 条）。
4. **审计隔离**：助手回合产生的工具行满足 `record["character"] == "assistant"`；
   `load_day(character_id="assistant")` 的 `tasks` 全部能在 `sessions[-inst]/assistant/` 反查到标题。
5. **任务隔离**：助手创建的任务 `character == "assistant"`；助手面板的列表不含
   `character == <character>` 的任务。**并显式登记**：`schedule_list` 工具面仍是全量（§4.5）。
6. **配置隔离**：助手六项键与 `chat_agent_*` 互不影响（改一组，另一组的读取值不变）。

### 9.4 迁移与回滚【建议】

**迁移：无。**
- 助手命名空间初始为空（不预建目录；`SessionStore`/`ChatMemory` 首次写入时创建）。
- **不迁移角色记忆**（明确不做，§11）：`sessions/<character>/memory.json` 不被复制、不被引用、
  不被软链接。用户若想"把某条记到助手"，只能显式重新说一遍或手动钉。
- 不改任何既有配置键的语义、不搬迁键、不改 session JSON 形状。

**回滚：两步。**
1. `feature_activation` 去掉 `assistant`（设置页功能卡片即可）⇒ 菜单/设置/服务全部不构造；
2. 需要彻底清空时删 `sessions[-inst]/assistant/`（含 `.dream/`）。
   因为 chat 的读写路径完全没被改过，**回滚不需要逆向迁移**，也不存在"半迁移"状态。

**回滚边界（必须写在发布说明里）**：被删的助手记忆/会话不可恢复（没有回收站）；
定时任务若已被助手创建，任务本身留在 scheduler store 里，需要用户在任务面板手动取消。

---

## 十、未来 DLC 插件化边界（⑨）

【事实】`pet/module_manifest.py` 明确"**不是**插件面"：没有外部插件搜索路径、没有权限模型、
扫描根就是 `pet/` 自己、`entry` 只接受两段 `pet.<包名>`、只验存在不 import；
`docs/plugin-roadmap/` 的分阶段文档把真正的运行时放在 Phase 2+。
4.5 的口径是"不引入第二个插件系统"，所以本文只冻结**将来能搬出去**的形状：

| 需要保持的性质 | 为什么 | 现状锚点 |
|---|---|---|
| 助手的一切对外依赖都在 §5 的接缝表里 | 将来把这个包换成 DLC 包时，只需替换"宿主服务"的实现 | §5 逐行给了位置 |
| 存储根只相对 `config_dir` | DLC 安装器要能整体备份/搬移/校验；绝对路径会写死用户机器 | §4.2 的形状 |
| 声明面就是 `module.toml` | 装载器已经只认这一份；提前自造第二套声明会在 DLC 时重写 | `pet/module_manifest.py` |
| 不出现 `sys.path` 注入 / `importlib` 钩子 / 第三方 import | 4.5 不引入第二个插件系统 | 由 §9.3 的 AST 守卫扩一条即可 |
| 入口 id 与显示名分离 | DLC 包可能改写显示名与文案 | `FeatureSpec.name/desc` |

【建议】**现在不做 DLC 适配层**（不做 `plugin_api.py`、不做 capability 声明、不做签名）。
理由：一层提前抽象的适配层在 DLC 真开始时几乎一定会被推翻，代价是 4.5 多背一份无消费者的接口。

---

## 十一、明确不做（红线）

1. **不复制整份 `ChatWindow`。** `pet/chat/widgets.py` 2777 行（预算 2787），承担会话列表、
   多选删除、历史分页、打字机、跟随桌宠、背景主题、无边框缩放、滚动贴底欠账……复制它等于把
   这套已经踩过多次坑的行为（`tests/test_chat_timeline_scroll.py`、`tests/test_chat_history_paging.py`、
   `tests/test_chat_window_lifecycle.py`）**连同 bug 一起**复制给助手，并把每次修复变成两处维护。
   助手要的是**任务型** IA（§7），不是会话流；能复用的是**接缝**（§5），不是窗口。
2. **不做全局模式开关。** 不新增 `assistant_mode` / `ui_mode` 之类的进程级 flag 去切换
   "现在这套界面是聊天还是助手"。两个独立入口意味着两个独立存在物：各自有菜单项、各自有窗口、
   各自有会话目录，同时开也是合法状态。全局开关会立刻带来"切换时正在生成的回合怎么办"
   "两个窗口共享的 ChatService 绑哪个"这类无解问题。
3. **不自动迁移角色记忆。** 不把 `sessions/<character>/memory.json` 复制/搬进助手命名空间，
   也不在首次打开助手时"顺手导入"。记忆是人设的一部分，跨人格搬运属于数据事故。
   （用户手动导入是另一件事，不在 4.5 范围内。）
4. **不引入第二个插件系统**（4.5 不合 DLC，§10）。
5. **不让助手继承角色人设做兜底。** 助手人设空 → 内置简版；**不**回退到角色 manifest 或
   `chat.default_system_prompt`（§6.1）。
6. **不改 chat 的 system 段序**，也不在 chat 侧新增"助手专用"分支（§3）。
7. **不新开第二个 `ExecCoordinator`**（§4.5）：一个进程一个执行器，否则 `exec-inflight/`
   恢复、预算、确认卡 single-slot 全部打架。
8. **不新造 provider / 凭据存储 / 确认框 / Markdown 渲染器 / reasoning 出口闸**（§5）。
9. **不做助手自动整理记忆**（v1，§4.4）。
10. **不静默隐去失败**：结果卡必须有"未完成原因"，原因码沿用既有文案表（§7.2）。

---

## 十二、未验证与残余风险

### 12.1 本文没有验证的东西（如实列出）

- **没有任何产品 UI 实机运行**：本文只读代码 + 跑了一条命名空间路径探针（§4.1，退出码 0）。
  助手面板、卡片、菜单、构建产物都**没跑过**。
- **没有跑任何 pytest**：验收矩阵（§9.2）里的命令是**拟定的**，不是已跑结果。
- **no-chat 变体的实际构建没做**：`--exclude-module pet.assistant` 与 add-data 的写法
  （§8.5）是按既有 chat 变体的坑推出来的，需要在 S5 的真实构建里确认。
- **性能与内存未实测**：助手面板的构造成本、常驻成本、与 chat 窗口同时开的内存增量都未知
  （`AGENTS.md` 的"性能分析"要求用数字，这里没有数字，因为代码还不存在）。

### 12.2 残余风险（按严重度）

| # | 风险 | 影响 | 处置 |
|---|---|---|---|
| R1 | 保留 id `assistant` 与未来用户安装的角色包撞名 | 两个命名空间合并，助手与某个角色共用记忆/会话 | S0 的安装期 + 发现期护栏（§4.6）**必须**在 UI 之前落地 |
| R2 | `agent_timeline.load_day` 不过滤 `character`（既有缺陷） | 助手一接入，两边时间线都出现"无标题任务" | S1 修（默认参数不变）；回归 `test_agent_timeline` |
| R3 | `schedule_list` 工具面返回全量任务 | 助手模型能看到 AI 对话建的任务（信息面扩大） | v1 登记；v2 加 owner 过滤（需 `TASK_FIELDS` 之外的判据或独立 store） |
| R4 | 共用 `chat-agent-audit.jsonl`（2 MB 单份轮转） | 助手流量让轮转更快，"昨天"回看可能少行（`AUDIT_MAX_BYTES`，`pet/chat/agent_tools.py:81`） | 观察后决定是否给助手独立审计文件（那时需同时处理执行事件行的归属，§4.5） |
| R5 | `sessions/` 下出现非角色目录 | 未来任何"枚举 sessions 根"的代码会把 `assistant` 当角色 | 现状只有按 character 的 `scandir`（`pet/chat/session_store.py:423`），无全局枚举；加一条测试钉住"不得全局枚举" |
| R6 | 与 chat 共享 provider 凭据 | 用户在助手里看到的模型 = chat 的 active provider，可能不符预期 | 面板顶部条显示当前模型名（与权限条同处） |
| R7 | 助手写/执行默认关，用户可能以为"能干活"却处处被拒 | 体验落差 | 面板常驻权限条 + 拒绝原因码（§7.2 第 1、2 条） |
| R8 | 结构行预算 | 新增包不在四骨架预算内，但 `pet/app.py`（4988）会因 `open_assistant` 增长 | 按 `AGENTS.md` 的"先拆职责"纪律：装配逻辑放 `pet/app.py` 只留 5-10 行，其余进 `pet/assistant/turn.py` |

### 12.3 需要产品或维护者裁决的三件事

1. **助手任务到点的投递通道**：v1 建议沿用既有气泡/通知（`SchedulerService` 的 `delivery` 不动），
   助手面板只在"任务记录"里显示结果；若要"结果直接落进助手面板"，需要新的 delivery target。
2. **助手人设与回复朗读**：助手是否复用 `chat_reply_voice_enabled`（`pet/config.py` 邻域的
   报时音频通道）？v1 建议**不复用**（助手是干活场景，朗读长文本是负担），键单独一个。
3. **自定义助手人设的上限**：现状 `chat.default_system_prompt` **没有长度上限**（只有
   `pet/chat/ai_settings_page.py:980` 的 `strip()`），助手是否要比它更严（例如 4000 字）？
   建议**显式给上限**并在 `Config._normalize_pet_settings`（`pet/config.py:2021` 起）归一，
   因为人设会整段进每一轮 system，无上限等于允许用户把 24k 历史预算挤爆。

---

## 附：关键文件路径索引

| 用途 | 路径 |
|---|---|
| 会话读写 / sidecar / 异步 writer | `pet/chat/session_store.py` |
| 会话与消息模型 | `pet/chat/models.py` |
| system 段序（chat，不改） | `pet/chat/prompt.py` |
| 记忆四层 / 凭据闸 / dream 旁路 | `pet/chat/memory.py`、`pet/chat/memory_recall.py`、`pet/chat/memory_dream.py` |
| 滚动摘要 | `pet/chat/compaction.py` |
| provider / 工具循环 / SSE | `pet/chat/providers.py` |
| 工具注册表 / 审计 / 运行时 | `pet/chat/agent_tools.py` |
| 执行器装配（进程级单例） | `pet/chat/exec_runtime.py`、`pet/agent_exec/coordinator.py` |
| 确认卡 | `pet/chat/exec_confirm.py`、`pet/agent_exec/confirm.py` |
| 执行卡片（纯逻辑 + Qt） | `pet/chat/exec_card.py` |
| 播报 / 角色卡 / 校验 | `pet/chat/agent_progress.py` |
| 时间线只读聚合 | `pet/chat/agent_timeline.py` |
| 思维链安全出口 | `pet/chat/activity_view.py`、`pet/chat/credential_shapes.py` |
| 思考口吻（chat 现状） | `pet/chat/thought_style.py` |
| Markdown 渲染 | `pet/chat/markdown_view.py` |
| 主题取色 / QSS 片段 | `pet/chat/themes.py`、`pet/chat/modern_styles.qss` |
| 关窗即销毁 | `pet/chat/lifecycle.py` |
| 聊天窗装配与双闸 | `pet/app.py`（`:871-970`、`:1373-1385`、`:1624-1632`） |
| 菜单动作注册表 | `pet/context_menus/registry.py`、`pet/menu_templates/modern-default-v1.json` |
| overlay 菜单门面 | `pet/sprite_menu_facade.py` |
| 功能模块三层机制 | `pet/features.py`、`pet/module_manifest.py`、`pet/feature_activation.py`、`pet/chat/module.toml` |
| 设置域装配 | `pet/settings_domains/ai.py`、`pet/chat/ai_settings_page.py` |
| 构建排除与 add-data | `scripts/build_onedir.ps1`（`:150`、`:235-244`、`:384-410`） |
| 能力探测 | `pet/__main__.py`（`:13-27`、`:137-140`） |
| 定时任务存储 / 面板 / 模型 | `pet/scheduler/store.py`、`pet/scheduler/panel.py`、`pet/scheduler/model.py` |
| 配置默认值与归一 | `pet/config.py`（`:25-33`、`:1349-1371`、`:1566-1738`、`:2021` 起） |
