# 肥鱼助手分离架构设计（4.5.0）

> **基线**：分支 `design/45-assistant-separation`，第二版 HEAD `82f104fe`（已本地 merge 主线 `7bccc52e`：
> 撤回人设化思维链 `23e68d75` + #359 无反馈修复 `edb214e8`）。
> 第一版基线是 `3d6f614e`。
> **性质**：只读设计稿。本文件**不改任何产品代码**，不新增配置键（除 §6.1 裁决的 `assistant_persona`），不动存储。
> **上位口径**：`AGENTS.md`、[`ROLEPLAY-STATE-DESIGN-2026-10-24.md`](ROLEPLAY-STATE-DESIGN-2026-10-24.md)、
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md)、[`ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md)、
> [`PR-REPORT-NEUTRAL-THINKING-2026-10-24.md`](PR-REPORT-NEUTRAL-THINKING-2026-10-24.md)（思维链撤除）、
> [`../CONTEXT.md`](../CONTEXT.md)（术语）。
>
> **读法**：每条结论都带标注——
> **【事实】** = 在 `82f104fe` 上读代码或跑命令确认过，给出文件路径与行号；
> **【建议】** = 本文提出、尚未实现的做法；
> **【最终裁决】** = 2026-10-24 产品裁决，**覆盖**第一版的对应结论（正文里同时保留原稿并标明被覆盖）；
> **【未验证】** = 需要后续切片或真机确认。
> 代码存在 ≠ 行为验证通过：本文没有任何一条声称"跑过助手 UI"。

---

## 修订与最终裁决（先读这节）

> **2026-10-24 追加（UX 返工，覆盖本文两处默认值）**：用户反馈"安全划太死"、
> "工作区默认桌面即可"，`chat_agent_write_enabled` / `chat_agent_exec` 的出厂默认已由
> `False` 改为 **`True`**（执行仍每次弹确认，不新增免确认通道），`chat_agent_write_root`
> 的默认由 `<桌面>/肥鱼工作区` 改为 **桌面根目录**，旧配置在加载时一次性迁移。本文正文里
> 「默认关 / 默认 `False` / 默认 桌面/肥鱼工作区」的表述是**当时的设计事实**，读的时候按这条
> 追加覆盖；迁移判据与「显式关闭要能保持」的实现见
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md) 的 2026-10-24 变更记录。

### 0.1 二版改了什么【事实】

| 项 | 第一版 | 第二版 |
|---|---|---|
| 基线 | `3d6f614e` | `82f104fe`（含 merge `7bccc52e`） |
| 思维链 | 仍假设 `pet/chat/thought_style.py` 存在，助手"不传 `thought_style`" | 该模块**已被主线删除**（`23e68d75`）；`build_messages` 不再有 `thought_style=` 形参，面板标题中性化。助手侧不再需要"不传"这个动作——它已不存在 |
| AI 对话的工具面 | "AI 对话一个字节都不变" | **AI 对话撤掉 Personal Agent 的现实工具**（裁决 1）；`chat_agent_*` 改归助手（裁决 2） |
| 助手权限键 | 新增六项 `assistant_*` | **不新增**，复用 `chat_agent_*`（裁决 2） |
| 新增键 | 人设 + 六项权限 | **只有 `assistant_persona`**（裁决 3） |
| 投递 / 朗读 | 三件"待裁决" | 投递沿用既有通道；不复制朗读（裁决 4、5） |
| 首版 UI | 任务列 + 结果卡 + 任务记录 | 明确首版保留面，任务记录做**抽屉**，不做三栏仪表盘（裁决 6） |
| 保留 id 防线 | 三道 | **四道**（裁决 7） |
| 时间线过滤 | "S1 修" | **阻断项**（裁决 8） |
| no-chat | 排除 + 断言 | 同进退 + **真实构建验证**（裁决 9） |
| 分片 | S0–S6 并列 | S0–S3 **必须先形成可交互助手**，S4–S6 紧随；每片可独立回滚（裁决 10） |

### 0.2 最终裁决（覆盖原稿，逐条给出落点）

| # | 最终裁决 | 覆盖第一版的哪句 | 落到本文章节 / 切片 |
|---|---|---|---|
| 1 | **AI 对话不再挂 Personal Agent 的现实工具**（文件写/执行/定时等）；**既有只读联网问答保留**。**不再给 AI 对话构造 `AgentRuntime`**。`chat_agent_*` 自动成为助手任务能力的权限配置。 | 第一版 §〇-3「AI 对话一个字节都不变」、§3.1/§3.2 的"chat 工具面不变"、§7.4 的"chat 侧取值" | §3.1（要改的面）、§3.2（要保住的面）、§5.2、§9 S5 |
| 2 | **不新增六项 `assistant_*` 权限键**。复用 `chat_agent_tools / chat_agent_tool_rounds / chat_agent_fs_roots / chat_agent_write_enabled / chat_agent_write_root / chat_agent_exec`；**这组设置的控制项从 AI 对话设置迁到助手自己的设置面板**。理由：AI 对话已不是消费者 ⇒ 不会产生双 UI 同步；用户明确不想再加一堆设置。**这组命名是历史命名债**，不假装干净，后续插件化再迁移。 | 第一版 §7.4「助手用自己的键（`assistant_*` 前缀）」 | §7.4、§8.3、§8.4 |
| 3 | **只新增助手人设键 `assistant_persona`**：默认空；空 → 回退内置简版大肥鱼助手；非空 → 自定义；应用前 `strip()` 并限制 **4000 字**。**输入框默认显示为空，不代表没有默认行为。** | 第一版 §6.1「建议主动加一条显式上限（例如 4000 字）」 | §6.1、§8.3 |
| 4 | **助手任务到点沿用现有气泡/系统通知**，结果落助手会话/任务记录，**不新增 delivery target**。 | 第一版 §12.3-1「若要结果直接落进助手面板，需要新的 delivery target」 | §4.5、§12.3 |
| 5 | **助手本版不复用回复朗读，不新增朗读键。** | 第一版 §12.3-2「键单独一个」 | §7.1、§12.3 |
| 6 | **面板顶部显示当前模型、工作区、权限状态**；首版 UI 保留：任务会话列、结果卡、执行/确认、reasoning 折叠、权限摘要；**任务记录可作抽屉，但不要做成三栏仪表盘**。 | 第一版 §7.2 的三栏 ASCII 布局 | §7.2、§7.3、§7.5 |
| 7 | **保留伪 character_id `assistant`**，但 **S0 必须同时落四条防线**：安装期拒绝、角色发现跳过、常量/AST 守卫、`sessions` 根不全局枚举。 | 第一版 §4.6「三道护栏」+ §12.2-R5「加一条测试钉住」 | §4.6、§9.1-S0 |
| 8 | **`agent_timeline.load_day` 必须按 `assistant`/角色过滤并发起测试——这是阻断项。** | 第一版 §4.5「建议②…」/§12.2-R2 | §4.5、§9.1（阻断项标注）、§9.2 |
| 9 | **no-chat 变体必须 `pet.assistant` 与 `pet.chat` 同进退，并真实构建验证**；若助手依赖 chat 工具内核，**说明为什么**。 | 第一版 §8.5「加断言即可」 | §8.5 |
| 10 | 分片仍 **S0–S6**，但 **S0–S3 必须先形成可交互助手**，S4–S6 紧随；**每片可独立回滚**。 | 第一版 §9.1「S3 起才出现窗口」 | §9.1、§9.4 |

### 0.3 独立盲审（A1）的吸收与拒绝

| A1 指出 | 处置 | 本文落点 |
|---|---|---|
| 保留 id 必须防与角色包撞名 | **吸收**，并升级为 S0 的四道防线（裁决 7） | §4.6 |
| 时间线必须按角色过滤 | **吸收**，升级为阻断项（裁决 8） | §4.5、§9.1 |
| 每个配置键要有真实装配点 | **吸收** | §8.3 第 4 条、§9.3-7 |
| no-chat 变体要同进退 | **吸收**，并加真实构建验证（裁决 9） | §8.5 |
| 在途回合 / 退出闸门 | **吸收**（第一版只提了关窗即销毁，不够） | §5.7（新增节） |
| 任务面板要按归属过滤 | **吸收** | §7.5、§9.3-5 |
| **"AI 对话继续拥有 Agent 工具"** | **拒绝**——与产品裁决 1 直接冲突。本文明确：AI 对话不再构造 `AgentRuntime`，不再挂现实工具 | §3.1、§3.4 |

### 0.4 本版不再成立的句子（照做会错）

以下句子在第一版里成立，**现在不成立**。看到它们请以本节为准：

1. ~~"AI 对话一个字节都不变"~~ → **AI 对话要撤掉 AgentRuntime**（裁决 1），只保留只读联网问答。
2. ~~"AI 对话仍可调 Agent 工具 / 文件读写 / 执行 / 定时任务"~~ → **不能这样写、也不能这样做**（§3.4）。
3. ~~"助手用自己的 `assistant_*` 六项权限键"~~ → **复用 `chat_agent_*`**（裁决 2）。
4. ~~"助手朗读键单独一个"~~ → **本版不做朗读**（裁决 5）。
5. ~~"只允许三处接缝"~~ → 本版是**四处**（新增"撤 chat 的 AgentRuntime"这一处功能改动，§3.3）。
6. ~~"助手面板不传 `thought_style`"~~ → 该模块已被删除，**没有可传的东西**（§5.5）。

---

## 〇、结论（一页，第二版）

1. **助手 = 同一个 agent 内核 + 另一份人设与命名空间 + 另一套任务型 UI**；内核仍是 provider / 工具循环 /
   确认卡 / 审计（全部留在 `pet/chat`，§5.6 逐文件证明它们不读人格）。
2. **两边的分工靠"谁构造 `AgentRuntime`"划清**：本版之后**只有助手构造**它；AI 对话
   `config.agent = None`，只剩只读联网问答（裁决 1，§3.1）。
3. **命名空间**：助手用保留伪角色 id `assistant` 作为会话/记忆/dream/任务/审计的键，**零改动既有存储代码**
   （实测见 §4.1），代价是必须落四道防线（裁决 7，§4.6）。
4. **权限配置复用 `chat_agent_*` 六键**（裁决 2），命名是历史债；控制项搬到助手设置，AI 设置里的
   「工具（Agent）」组整体迁走（§7.4、§8.4）。
5. **只新增一个键** `assistant_persona`：默认空 → 内置简版大肥鱼助手；非空 → 自定义；`strip()` + 4000 字（裁决 3，§6.1）。
6. **prompt 顺序**：人设 → **任务安全规则硬段** → 记忆 → 摘要 → 按需命中 → 时间块；不注入扮演段/场景卡/扮演状态（§6.2）。
7. **思维链只展示原始 `reasoning`**，走中性标题「思考中…／思考过程」与 `safe_reasoning` 的凭据硬闸（§5.5）。
8. **任务到点沿用既有气泡/通知**，结果进助手会话与任务记录（裁决 4，§4.5）。
9. **首版 UI 五个保留面 + 一个抽屉**，不做三栏仪表盘（裁决 6，§7.2）。
10. **实施 S0–S6，但 S0–S3 必须先跑出可交互助手**；每片可独立回滚（裁决 10，§9）。
11. **不做**：复制 `ChatWindow`、全局模式开关、自动迁移角色记忆、第二个插件系统（§11）。

---

## 一、口径与范围

### 1.1 产品口径（本设计的输入，不重新讨论）

- 4.5 分两个**独立入口**：「AI 对话」与「肥鱼助手」。
- **AI 对话保留**：角色、场景（场景卡/在场人物）、旧会话、角色记忆、摘要、**朗读**、**既有只读联网问答**。
  **不再拥有** Personal Agent 的现实工具（裁决 1）。
- **肥鱼助手独立**：面板、会话、记忆、任务归属都独立。
- 助手的人设输入**默认空**：空 → 回退内置**简版大肥鱼助手**；非空 → 用自定义助手人设（裁决 3）。
- **思维链只展示原始 reasoning，不做人设塑形**（主线已按此撤除塑形机制）。
- **4.5 不合 DLC，不引入第二个插件系统。**
- 其余细则以 §0.2 的十条裁决为准；与之冲突的第一版语句见 §0.4。

### 1.2 本设计负责 / 不负责

| 负责 | 不负责 |
|---|---|
| 包边界与依赖方向（§2） | 改任何产品代码（本文件是设计稿） |
| AI 对话本版要改的面 + 必须保住的面（§3） | AI 对话的功能增删（除裁决 1 的撤除） |
| 助手命名空间与存储形状（§4） | 角色记忆的迁移策略（明确不做，§11） |
| 复用接缝、归属证明、在途回合闸门（§5） | 重写 provider / 工具内核 |
| 人设与 prompt 拼装顺序（§6） | 改 chat 的 system 段序 |
| 两套 UI 信息架构（§7） | 视觉稿/像素级设计 |
| 入口/菜单/设置/构建影响（§8） | DLC 插件体系的实现（只划边界，§10） |
| 分片顺序与验收矩阵（§9） | 具体排期 |

---

## 二、包边界与职责（①）

### 2.1 现状：`pet/chat` 到底是什么【事实】

`pet/chat` 是**一个包同时装了三层东西**（第一版实测 41 个 `.py` / 26 364 行；本次合并删掉
`thought_style.py` 与 `test_chat_thought_style.py`，包内行数略降，分层不变）：

| 层 | 代表模块 | 本质 |
|---|---|---|
| ① 会话内核 | `service.py` `providers.py` `models.py` `session_store.py` `prompt.py` `memory*.py` `compaction.py` `roleplay_state.py` | 与"扮演"无关，参数是 `messages + ProviderConfig` |
| ② agent 能力面 | `agent_tools.py` `agent_write.py` `agent_screen.py` `agent_exec_tool.py` `exec_card.py` `exec_confirm.py` `exec_runtime.py` `agent_progress.py` `agent_timeline.py` `agent_sync.py` | 工具循环、执行、确认、播报、审计、时间线 |
| ③ 呈现与人格化 | `widgets.py`（2777，结构行预算 2787）`legacy_widgets.py`（1549）`ai_settings_page.py`（1886）`markdown_view.py` `activity_view.py` `themes.py` | 三套聊天面（现代窗/经典窗/快捷气泡）+ 设置页 |

> **变更提示**：第一版把 `thought_style.py` 列在层③；该模块已删除（`23e68d75`），
> 「人设化思维链」这套机制**不再存在**，只在 `docs/PR-REPORT-THOUGHT-STYLE-2026-10-24.md`（已标撤回）留档。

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
    namespace.py         # 保留 id / 路径形状 / 唯一字符串真源（S0）
    persona.py           # 内置简版大肥鱼助手（纯常量）+ 自定义人设解析（`strip()` + 4000 字）
    prompt.py            # 助手 system 拼装（§6），零 Qt、零磁盘
    session.py           # SessionStore / ChatMemory / dream 的助手视图（薄封装）
    turn.py              # 每回合装配：ProviderConfig + AgentRuntime + 审计归属 + 回合身份
    panel.py             # 助手面板（任务型 IA，§7）
    cards.py             # 结果卡 / 步骤行 / 权限摘要条
    settings_page.py     # 设置行（含从 AI 设置迁入的六项权限行）
    task_panel.py        # 任务记录（抽屉）
```

**为什么不是 `pet/chat/assistant/`**：`pet.chat` 在 no-chat 变体里被 `--exclude-module` 整体排除
（`scripts/build_onedir.ps1:150`），单独排除助手做不到；且 `pet/module_manifest.py` 的 `entry`
只接受**恰好两段**的 `pet.<包名>`（嵌套包会让 `find_spec` 执行父包 `__init__`，该文件 docstring 记为实机复现）。
两段包 + 独立 `module.toml` 是这套装载器唯一认的形状。

**为什么不叫 `pet/feiyu_assistant` / `pet/agent`**：`module.toml` 要求 `id` 等于包目录名，
id 会进 `feature_activation` 持久集合与用户可见功能页；`assistant` 最短、可读、与保留命名空间字符串一致（§4.1）。

### 2.3 依赖方向【建议】

```
pet/assistant  ──允许──▶ pet/chat/{service,providers,models,session_store,memory,
                                 agent_tools,agent_write,agent_screen,agent_exec_tool,
                                 exec_card,exec_confirm,exec_runtime,agent_progress,
                                 agent_timeline,markdown_view,activity_view,themes,
                                 credential_shapes,lifecycle}
pet/assistant  ──允许──▶ pet/agent_exec/**  pet/scheduler/**  pet/config  pet/features
pet/assistant  ──禁止──▶ pet/chat/{widgets,legacy_widgets,ai_settings_page,prompt,roleplay_state}
pet/chat/**    ──禁止──▶ pet/assistant        （chat 不许反向依赖，否则回滚要改 chat）
pet/**（核心） ──禁止──▶ pet/assistant        （除 pet/app.py 的惰性装配口，§8.2）
```

**禁止 import `pet.chat.prompt` 的理由**：`effective_system_prompt` 的回退链是
`role_prompt → 角色 manifest persona → settings.default_system_prompt`
（`pet/chat/prompt.py:110-115`），第三条是 **AI 对话的全局默认人设**（`pet/config.py:455` 的
`default_system_prompt`）。助手复用它，就等于"用户清空助手人设后，助手突然用 AI 对话的默认人设说话"。
**物理禁入**比"别用那个函数"的约定更可靠。

**禁止 import `roleplay_state` 的理由**：那是扮演状态（助手没有场景）。

> 第一版还列了 `thought_style`；模块已删（`23e68d75`），禁入清单因此少一项，
> 且主线已有守卫 `tests/test_chat_neutral_thinking.py::test_no_production_module_imports_the_retired_thought_style`。

### 2.4 与 `pet/chat` 的职责对照表【建议】

| 职责 | 归谁 | 说明 |
|---|---|---|
| 会话 JSON 的读写与 sidecar | `pet/chat/session_store.py`（复用，参数化 character_id） | 助手不改它的代码 |
| 记忆三锁 + 四层 + 凭据闸 | `pet/chat/memory.py`（复用，换个 path） | 助手的 `memory.json` 在自己的命名空间 |
| 摘要（滚动压缩） | `pet/chat/compaction.py`（复用，`roleplay_active=False`） | 助手不产出扮演状态 |
| provider / SSE / 工具循环 | `pet/chat/providers.py`（复用） | 不新增网络层 |
| 工具注册表 / 审计 | `pet/chat/agent_tools.py`（复用） | 审计行带 `character="assistant"` |
| 执行器 / 确认卡 | `pet/chat/exec_runtime.py` + `exec_confirm.py`（复用单例） | 不新开第二个 `ExecCoordinator`（§11） |
| 思维链安全展示 | `pet/chat/activity_view.py`（复用 `safe_reasoning` + 中性标题） | 出口硬闸只有这一道 |
| Markdown 渲染 | `pet/chat/markdown_view.py`（复用） | 三面统一渲染 |
| 主题与 QSS 片段 | `pet/chat/themes.py`（复用取色）+ 新 `#assistant-*` objectName | 不复用 `#chat-window` |
| **`AgentRuntime` 的唯一构造方** | **`pet/assistant/turn.py`（新）** | 裁决 1：AI 对话不再构造（§3.1） |
| 人设与 system 拼装 | `pet/assistant/prompt.py`（新） | 与 chat 的段序无关 |
| 助手面板与卡片族 | `pet/assistant/panel.py` `cards.py`（新） | 不复用 `ChatWindow` |
| 助手设置行（含六项权限） | `pet/assistant/settings_page.py`（新） | 由助手设置面装配（§8.4） |

---

## 三、AI 对话：本版要改的面 + 必须保住的面（②）

**【最终裁决覆盖】** 第一版这一节叫「AI 对话保持不变的明确面」，并列了"只允许三处带默认值的参数化"。
裁决 1 改变了它的性质：**AI 对话本版有一处功能性改动（撤掉 `AgentRuntime`）**，因此本节分成
"要改的"与"要保住的"两半，接缝清单从三处变四处（§3.3）。

### 3.1 本版对 AI 对话的唯一功能改动：撤掉 `AgentRuntime`【最终裁决 + 事实】

**现状（事实）**：两套聊天窗都在每回合构造运行环境——
- 现代窗 `pet/chat/widgets.py:2282`：`config.agent = build_agent_runtime(...)`；
- 经典窗 `pet/chat/legacy_widgets.py:1334`：同一句；
- 快捷气泡**没有**（`grep build_agent_runtime pet/quick_chat.py` 为空）。

**裁决**：两处都改为 `config.agent = None`（或直接删掉这两段装配），**AI 对话不再构造 `AgentRuntime`**。

**后果清单（逐条给出代码依据，实施时按这张表验收）**：

| 失去 | 依据 | 说明 |
|---|---|---|
| `fs_read` / `fs_list` | `agent_tools.agent_registry` 只在 `runtime.fs_roots` 非空时挂（`:1071-1073`） | 读本地文件的能力整体退出 AI 对话 |
| `fs_write` / `fs_edit` / `fs_undo` / `fs_move` | 只在 `runtime.write_root is not None` 时挂（`:1074-1079`） | 写/改/搬文件退出 AI 对话 |
| `memory_remember` / `memory_forget` | 只在 `runtime.memory_path` 非空时挂（`:1080-1086`） | **注意**：AI 对话的"记住：…"指令与「钉为记忆」是 UI 路径（`parse_remember_command` + `ChatMemory.add`），**不受影响** |
| `screen_ocr` / `screen_look` | `agent_registry` 的 `screen_tools(runtime)`（`:1087-1089`） | 抓屏工具退出 AI 对话；`providers.py:311-321` 的 `pending_images` 附图路径同时失效（runtime 为 None） |
| `exec_shell` | 只在 `runtime.exec_coordinator` 非空时挂（`:1090-1100`） | 受控执行退出 AI 对话（且 `exec_runtime_for` 不再被 chat 调起） |
| `schedule_create/list/cancel/pause/resume` | `_scheduler_tools` 恒挂（`:1101-1105`），但只在 runtime 非空时才进注册表 | 定时任务工具退出 AI 对话；调度服务本身不受影响 |
| 播报的 persona 提示 | `build_agent_runtime` 才注入 `progress=ProgressNarrator()` | 联网检索的进度行改由 `narrator_for_config(config)` 新建**中性**旁白器（`agent_progress.py:771-781`，None-safe） |

| 保住 | 依据 |
|---|---|
| 只读联网问答（`web_search` / `web_fetch`） | `build_registry` 在 `web_search.enabled` 时照挂（`agent_tools.py:1244-1261`） |
| 联网时的工具轮数与提示词 | `web_only(registry)` → `LEGACY_WEB_ROUNDS = 3` + `_PLANNER_PROMPT`（`agent_tools.py:1160-1162`、`providers.py:404`） |
| 角色 / 场景卡 / 扮演状态 / 记忆注入 / 摘要 / 朗读 | 全部在 `prompt.py`、`memory*.py`、`compaction.py`、`chat_reply_voice.py`，与 `AgentRuntime` 无关 |
| 「看看屏幕」结果回写会话 | `pet/app.py:1235-1260 sync_look_to_chat` → `append_look_sync` 只写消息（`widgets.py:2001-2023`），不经 runtime |
| `reasoning` 展示与凭据闸 | `activity_view.safe_reasoning`（`:37-42`），与 runtime 无关 |

**【未验证/需产品确认】两处边界**（不要自行决定，登记后问）：
1. **截图提问**：composer 附图走 `messages[-1]['content']` 多模态（`widgets.py:2312-2313`），**不受影响**；
   但"让模型自己调 `screen_look` 抓屏再看"这条路会随 runtime 一起消失。若产品认为截图提问需要后者，
   裁决 1 的范围要显式扩一句。
2. **文件解读回写**：`agent_sync.append_to_main_session`（`pet/app.py:1289-1303`）不经 runtime，仍可用。

### 3.2 必须保住的面（回归契约）【事实】

| 不变项 | 实现锚点 | 回归用例（已存在） |
|---|---|---|
| 角色人设：`role_prompt → 角色 manifest persona → 全局默认人设` | `pet/chat/prompt.py:110-115` | `tests/test_chat_roleplay.py` |
| 场景卡与扮演引导，门槛 = `roleplay_enabled ∧ 有效人设非空` | `pet/chat/prompt.py:154-158` | `tests/test_chat_roleplay.py` |
| 扮演状态注入位置（场景卡之后、记忆之前） | `pet/chat/prompt.py:157-158` | `tests/test_chat_roleplay_state.py` |
| 旧会话可继续读（`summary`/`roleplay` 空即不落盘） | `pet/chat/models.py:136-154` | `tests/test_chat_roleplay_state.py` |
| 角色记忆 = `sessions[-inst]/<character_id>/memory.json` | `pet/chat/memory.py:250-257` | `tests/test_chat_memory.py` |
| 滚动摘要只改发送侧 | `pet/chat/compaction.py` 模块 docstring | `tests/test_chat_compaction.py` |
| 朗读（`chat_reply_voice_enabled`） | `pet/config.py` 邻域 + `pet/chat_reply_voice.py` | `tests/test_chat_reply_voice.py` |
| 只读联网问答 | `pet/chat/agent_tools.py:957-1015` | `tests/test_chat_thinking_web_search.py` |
| **思考只展示原始 reasoning + 中性标题** | `pet/chat/activity_view.py:33-34`（`THINKING_TITLE` / `THINKING_DONE_TITLE`）、`:37-42`（`safe_reasoning`） | `tests/test_chat_neutral_thinking.py`（16 项） |
| system 时间块**必须是最后一段**（前缀缓存） | `pet/chat/prompt.py:179` | `tests/test_memory_v2d_quality.py` |
| 关窗即销毁（无在飞 worker 才删） | `pet/chat/lifecycle.py:60-74` | `tests/test_chat_window_lifecycle.py` |
| 三个聊天面都不再注入思考口吻 | 形参已删，多传即 `TypeError` | `tests/test_chat_neutral_thinking.py::test_build_messages_no_longer_accepts_a_thought_style_argument` |

### 3.3 允许触碰的接缝（四处，全部"默认/开关关闭时行为不变"）【建议】

| # | 接缝 | 现状 | 改动 | 为什么必须动 |
|---|---|---|---|---|
| 1 | **撤 chat 的 `AgentRuntime`** | `widgets.py:2282`、`legacy_widgets.py:1334` | 两处不再构造（`config.agent = None`） | 裁决 1 |
| 2 | 审计落点 | `build_agent_runtime` 里硬编码 `Path(config.dir) / AUDIT_FILE_NAME`（`agent_tools.py:1340-1343`），`AUDIT_FILE_NAME='chat-agent-audit.jsonl'`（`:80`） | 加 `audit_path: Path \| None = None`，默认 `None` → 旧值 | §4.5：时间线读侧原先不按 `character` 过滤 |
| 3 | 时间线读侧 | `agent_timeline.py:477` 固定文件名；`load_day` **不按 character 过滤行**（`:493-506` 只按日期） | 加 `audit_filename` 参数（默认旧名）+ **按 `character_id` 过滤行** | **阻断项**（裁决 8） |
| 4 | `SessionStore` 根 | 根由 `__init__` 从 `config_dir + instance_id` 算出（`session_store.py:1439-1448`） | **无需改动** | 保留 id 方案下 `character_id` 就够（§4.7） |

> 第 4 行是**负结论**：本方案不需要动 `SessionStore`，这正是它被推荐的主因。
> 另有一处**非代码**改动：六项权限设置行从 AI 设置迁走（§8.4），那属于设置装配面，不在本节"接缝"里。

### 3.4 一句话禁令【最终裁决】

**任何文档、PR 描述、设置页文案、发布说明里都不许写"AI 对话仍可调 Agent 工具 / 仍能读写文件 /
仍能执行命令 / 仍能建定时任务"。** 本版之后这些能力只属于助手。
写"AI 对话保留只读联网问答"是对的；写"AI 对话保留 Agent 能力"是错的（§0.4 第 2 条）。

---

## 四、助手命名空间、存储形状（③）

### 4.1 裁决：保留伪角色 id `assistant`【最终裁决 7 + 实测依据】

助手的一切按 `character_id` 索引的东西（会话目录、记忆文件、`.dream/`、审计行的 `character` 字段、
定时任务的 `character` 字段、时间线的会话反查目录）都使用**同一个保留字符串 `assistant`**。

**实测依据**（第一版在 `3d6f614e` 上跑，`QT_QPA_PLATFORM=offscreen`，退出码 0；相关模块本次合并未改动）：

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

即 `assistant` 能通过 `pet/scheduler/model.py:255-300` 的全部合法性判据（无分隔符 / 非 Windows 保留设备名 /
无尾点 / 无控制或格式字符），并天然满足 `SessionStore._path` / `_meta_path` / `memory_path` 的路径拼装。

### 4.2 存储路径形状【事实（公式）/ 建议（采用）】

以 `instance_id = slot-1`、`config.dir = <cfg>` 为例：

```
<cfg>/
├── config.json                          # 不动：chat 全局配置（provider / 历史预算 / 联网）+ assistant_persona
├── config-slot-1.json                   # 不动：每宠档案（含 roleplay_* 、character）
├── sessions-slot-1/                     # 既有根：AI 对话（每角色一目录）
│   ├── shenshen/                        #   角色 shenshen（唯一内置角色）
│   │   ├── <session_id>.json
│   │   ├── <session_id>.meta
│   │   ├── memory.json                  #   角色记忆
│   │   └── .dream/                      #   dream 旁路（pre-dream.json / 审计）
│   └── assistant/                       # ★助手命名空间（新增，初始为空）
│       ├── <session_id>.json            #   会话（形状 = ChatSession）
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

**规则**：助手的**全部**持久状态都在这一个目录 `sessions[-<instance>]/assistant/` 下，加上带
`character="assistant"` 字段的审计/任务行。没有第二个存储根、没有 sidecar 根、没有新配置目录。

### 4.3 会话【事实】

`ChatSession` 形状完全复用（`pet/chat/models.py:120-154`）：`session_id / character_id / provider_id /
system_prompt / messages / created_at / updated_at / title / pinned / summary / roleplay`。

- 助手的 `character_id` 恒为 `assistant`；
- `system_prompt` 落**本轮拼装用的有效人设**（自定义或内置简版），供回显与重放；
- `roleplay` 恒为空 dict（不落盘）；
- 旧字段/未知字段容错语义沿用（`from_dict` 绝不抛）。

**写入通道**沿用 `save` / `append_messages` / `save_absorbing`（`session_store.py:1450-1600` 邻域）：
同一把 io 锁、同一个异步 writer、同一份"拒绝可观测"语义。助手**不新造写盘通道**。

### 4.4 记忆与摘要

| 项 | 形状 | 复用点 |
|---|---|---|
| 记忆文件 | `sessions[-inst]/assistant/memory.json` | `pet/chat/memory.py:250-257 memory_path(config_dir, instance_id, "assistant")` |
| 结构 | `{version, entries:[{id,text,source,layer,keywords,created_at,updated_at,hits,...}]}` | `ChatMemory`（四层 user/fact/lesson/topic，100 条 / 4000 字上限） |
| 凭据闸 | 高置信形态拒写 | `credential_shapes.credential_kind`，`add` / `apply_ops` 两个收口 |
| dream | `sessions[-inst]/assistant/.dream/` | `ChatMemory.dream_dir` = `path.parent / ".dream"` |
| 摘要 | 存 `ChatSession.summary`（`{text, covered[], updated_at}`），无 `scene_*` 键 | `pet/chat/compaction.py`，调用点传 `roleplay_active=False` |

**【建议】助手不启用 `chat_memory_dream_*` 的自动整理**（v1）。理由：dream 是"后台自动改写用户数据"，
助手数据刚建立、样本少，收益不明而风险是把用户的助手记忆改乱。手动入口（记忆管理）保留。

### 4.5 任务与审计

**审计（工具调用行）**
- 现状：`AgentAuditLog` 路径由 `build_agent_runtime` 硬编码（`agent_tools.py:1340-1343`），
  文件名 `chat-agent-audit.jsonl`（`:80`）。
- **必须知道的事实**：`pet/agent_exec/audit.py:78-80` 用**同一个文件名**，两个写者共用一把进程级锁
  （`agent_tools.py:47-48`）。这份文件里同时有"工具行"和"执行事件行"，靠 `ENVELOPE_KEYS` 的
  `character / session_id / turn_uid / origin`（`audit.py:90-104`）区分来源。
- **既有缺陷（第一版登记，第二版升为阻断项）**：`agent_timeline.load_day` 只按日期过滤审计行
  （`agent_timeline.py:493-506`），**不按 `character` 过滤**；随后用 `_Sessions(...)` 去**单一角色目录**
  反查标题。于是同一份文件里别的角色的行会在本角色时间线里显示成
  `无标题任务（会话记录不可用）`（`TITLE_SESSION_MISSING`）。今天只有一个内置角色
  （`pet/catalog.py:65-66`：`CHARACTERS = ('shenshen',)`）所以没暴露；助手一接入必然暴露。
- **【最终裁决 8】这是阻断项**：`load_day` 必须**按 `assistant`/角色过滤**并发起测试，测试与实现同一片交付；
  未完成不得开始 S3（§9.1 的完成定义写死了这条）。
- **助手不新开审计文件**：执行事件行无论如何都落在共享文件（执行器是进程级单例，下段），
  拆两个文件会让**一个回合的审计**分处两地，代价大于收益。隔离靠 `character` 字段。

**执行事件（`exec_shell`）**
- 【事实】执行器是**进程级单例**，键 `(config_dir, workspace_root)`（`exec_runtime.py:170-232`）；
  `ExecCoordinator` 的 `audit` / `phases` 可注入（`coordinator.py:612-613`），但**不能**因此新开第二个：
  `exec-inflight/` 阶段恢复、预算、确认卡 single-slot 都是每协调器一份，两个实例会互相抢恢复。
- **结论**：助手与（已不再使用 agent 的）AI 对话共用同一个执行器单例、同一个工作区根、同一份审计文件；
  助手执行行靠 `character="assistant"` + `session_id` + `turn_uid` 区分。

**定时任务与投递**
- 【事实】`SchedulerStore` 三份文件由 `config_dir + instance_id` 决定（`scheduler/store.py:46-79`）；
  `TASK_FIELDS` 是**封闭集合**，含 `character` 但不含 owner/origin（`scheduler/model.py:128-146`）；
  `_scheduler_tools` 刻意把"发起它的那个窗口的角色"注入 draft（`agent_tools.py:1120-1146`）。
- **结论**：助手发起的任务 `character="assistant"`，落**同一个** store；助手任务面板按 `character` 过滤；
  **不新增任务字段**（那是 schema v2 + 迁移，§11）。
- **【最终裁决 4】投递不新增 target**：到点仍走既有气泡/系统通知（`SchedulerService` 的 `delivery` 不动），
  结果进助手会话与任务记录（第一条走"任务到点仍写 `sessions[-inst]/assistant/` 的会话/审计"）。
  第一版 §12.3-1 的"需要新 delivery target"**作废**。
- 【未验证/登记】`schedule_list` 工具返回全量任务 ⇒ 助手模型能看到 AI 对话时代建的历史任务。
  v1 接受并登记；v2 再议 owner 过滤（需 `TASK_FIELDS` 之外的判据或独立 store）。

### 4.6 保留 id 必须配的**四道**防线【最终裁决 7，S0 切片】

> 第一版只列三道（安装期 / 发现期 / 装配期）。裁决 7 追加第四道，**四道必须同片落地**，
> 只落前两道等于把撞名风险从"安装时"推迟到"运行时枚举时"。

1. **安装期拒绝**：角色包安装/切换拒绝 `assistant`（与 `pet/pack_download._safe_component` 同层的 id 校验处
   加"白名单外的保留集合"）。
2. **角色发现跳过**：`pet/catalog.py` 的 `CHARACTERS`/目录枚举跳过保留 id；
   `assets/characters/assistant` 不存在由测试钉住。
3. **装配期常量 + AST 守卫**：`pet/assistant/namespace.py` 导出唯一常量 `ASSISTANT_NAMESPACE = "assistant"`，
   其它模块**只许引用常量**，不许写字符串字面量（AST 守卫，§9.3-2）。
4. **`sessions` 根不全局枚举**（新增）：钉一条测试，断言生产代码**不**对
   `SessionStore(config, instance).root` 做"枚举子目录当角色列表"这种操作（现状只有按 character 的
   `os.scandir(folder)`，`session_store.py:423`）。理由：一旦出现全局枚举，`sessions/assistant/` 会被当成
   一个"叫 assistant 的角色"出现在 UI 上。

### 4.7 为什么不另开一个存储根【建议（含取舍）】

| 方案 | 改动面 | 语义 | 风险 |
|---|---|---|---|
| **A. 保留伪角色 id（推荐，已裁决）** | 0 处存储代码 | 助手=一种"非角色的命名空间" | `sessions/` 下多一个非角色目录；id 与未来角色包可能撞名 |
| B. 独立根 `assistant[-inst]/` | `SessionStore` 加 `root=` 参数、`memory_path` 变体、dream 路径、时间线目录、scheduler store 加 `namespace` —— 至少 5 处 | 语义更干净 | 每处都在 chat 与 scheduler 的共享代码里，回归面显著变大；`valid_character_id` 一族判据要重做 |

选 A 的理由是**改动面**：B 的 5 处改动全部落在 chat 与 scheduler 的共享代码里。
A 的代价是四道可机器化的防线（§4.6）+ 一条已知语义瑕疵（`sessions/` 下有一个非角色目录）。
B 可以留作插件化阶段（§10）的重构，不在 4.5 付。

---

## 五、复用接缝与 agent_* 归属证明（④）

### 5.1 provider【事实】

- `OpenAICompatibleProvider.stream(messages, config, cancel_event, response_holder)`
  （`pet/chat/providers.py:297`）的输入是 `messages + ProviderConfig`，**没有任何人格参数**。
- `ProviderConfig` 的 `web_search` / `agent` 两个字段是**运行时注入**、不落盘
  （`pet/chat/models.py:65-68`、`:76-79`）。
- 凭据真源是 `ChatSettings.providers` + `SecretStore`（系统钥匙串），主配置在 `config.json` 的 `chat` 字典
  （`pet/chat/agent_sync.py:54-69` 记着"读主配置而不是每宠快照"的前科）。

**建议**：助手**共用同一份 provider 列表与凭据**，不新增第二套 API Key 存储。
助手的 `ProviderConfig` 由 `ChatSettings.active_config` 复制后注入自己的 `agent` 运行时（§3.1 之后，
它是**唯一**注入方）。

### 5.2 工具内核【事实】

| 接缝 | 位置 | 助手用法 |
|---|---|---|
| `ToolSpec` / `ToolRegistry`（schema + 执行 + 审计 + 红线闸） | `agent_tools.py:232-267`、`:479-648` | 直接用 |
| `build_registry(config)`（工具面总入口） | `agent_tools.py:1244-1261` | 直接用（要求 `config.agent` 已装配） |
| `agent_registry(runtime)`（fs / write / memory / screen / exec / schedule） | `agent_tools.py:1068-1110` | 直接用 |
| `AgentRuntime`（frozen，每回合装配） | `agent_tools.py:1017-1051` | **本版唯一构造方**，`character_id="assistant"`（§3.1） |
| 工具循环（非思考模式 + tools，单独一轮） | `providers.py:376-430` | 无需改（`registry` 由 config 决定） |
| 不可信信封 | `agent_tools.py:64-67`（常量）+ `:197`（`wrap_untrusted`） | 沿用 |
| 动作红线（lesson 网关） | `ToolRegistry.lesson_source`（`:479-500`） | 沿用（读助手自己的 memory.json） |

**为什么 AI 对话撤了它、助手还能原样用**：`build_registry` 的唯一输入是 `config`，而 `config.agent`
是**运行时注入字段**（不落盘、不共享）。同一个 provider 配置对象，注入 `None` 就是纯联网问答，
注入 `AgentRuntime` 就是完整 agent 面——裁决 1 做的正是"只在一个入口注入"（§3.1）。

### 5.3 确认卡【事实】

- 产品窗口在 `pet/chat/exec_confirm.py`（`QtConfirmBroker`），接口与 fake 在 `pet/agent_exec/confirm.py`；
  四条契约写在 `exec_confirm.py` 模块 docstring：`on_shown()` 在协调器线程、超时从实际展示起算、
  `close()` 能打断 `ask()`、回执绑定展示的那份摘要。
- 防伪造六条（程序生成文案、来源行只由可信端给、纯文本消毒、argv 逐项一行、默认焦点在拒绝、
  永不记忆授权）写在同处。

**结论**：助手**不许**自建确认框。执行确认只有一条通道 ⇒ 授权体验在两套 UI 之间一致。

### 5.4 Markdown【事实】

`pet/chat/markdown_view.markdown_to_html` 用 Qt 自带 md4c（`QTextDocument.setMarkdown`），
`MarkdownNoHTML` 不渲染模型输出的 HTML，动作段斜体化。"现代窗、经典窗与快速对话气泡统一走这里渲染"
（模块 docstring）。**助手面板同样走这里**，不新写渲染器。

### 5.5 reasoning 的安全展示【事实 + 最终裁决】

**第二版必须替换第一版的说法**：第一版写"助手不传 `thought_style`"。该模块已被主线删除
（`23e68d75`），现在的事实是：

- 流式 reasoning 由 `StreamEvent('reasoning', text)` 承载（`providers.py:349`），经
  `ChatService.activity(request_id, 'reasoning', text)` 分发（`service.py:76-79`）。
- 出口**唯一硬闸**是 `activity_view.safe_reasoning`：整段命中高置信凭据形态 → 整段替换成
  `思考内容含疑似凭据，已隐去`；上屏与落盘共用这一个纯函数（`activity_view.py:37-42`）。
- 折叠标题**中性化**：`THINKING_TITLE = "💭 思考中…"` / `THINKING_DONE_TITLE = "💭 思考过程"`
  （`activity_view.py:33-34`）；联网+思考叠加时仍是「思考过程（已联网搜索）」
  （`tests/test_chat_neutral_thinking.py::test_thinking_panel_keeps_the_search_hint_after_the_retraction`）。
- `ThinkingPanel.__init__(self, surface, layout, parent=None)`（`:60`）**没有模式形参**——
  口吻塑形的整套机制不存在了。
- `build_messages` **不再接受** `thought_style=`（`prompt.py:116-118`）；多传直接 `TypeError`。

**结论**：助手面板直接复用 `ThinkingPanel` + `safe_reasoning`，标题用同一份常量，
**只展示原始 reasoning**，不做任何塑形（4.5 口径已在主线落地，助手不需要额外动作）。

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

**助手侧要注意的一条**：`agent_sync.append_to_main_session` 会往 `<character_id>` 的会话里追加"文件解读"摘要
（`pet/app.py:1289-1303` 调用点）。助手不接 `on_file_digest`，这条链不会进助手命名空间；
若将来要让助手接文件解读，必须显式改成写助手会话，**不能靠默认值猜**。

### 5.7 在途回合与退出闸门【A1 盲审吸收，建议】

第一版只写了"关窗即销毁"，不够。助手会跑**长回合**（工具循环 + 执行 + 确认），必须把四道闸门写死：

| 闸门 | 现状机制（事实） | 助手要做什么 |
|---|---|---|
| **关窗/关面板** | `lifecycle.release_window_when_idle(window, service)`：无在飞 worker 立刻 `deleteLater`，否则等 `finished` 再删；`ChatService.detach()` 先把排队信号摘线（`service.py:135-144`） | 直接复用；**不许**用 `WA_DeleteOnClose`（与聊天窗同一条理由：它可能赶在 worker 退出前删宿主） |
| **退出进程** | `ChatService.shutdown()` 取消 + 有界等待（1500 ms/worker），超时仍留在 `_workers` 里由 `finished` 回收（`service.py:111-125`）；挂在 `app.aboutToQuit` | 复用；助手面板**不要**自建退出钩子 |
| **回合失效（同来源）** | `ExecRuntime.bind_turn(turn_uid)` 在新用户输入时发布失效；空 `turn_uid` 直接返回、不发布，协调器随后以 `turn_superseded` **硬拒**执行请求（`exec_runtime.py:102-119`、`coordinator.py:812-840`、拒绝码 `:1114`/`:1150`） | 助手每回合必须传**待答用户消息的 `message_id`** 作 `turn_uid`（与聊天窗 `widgets.py:2275-2284` 同口径）；重试要复用同一个 id，否则旧回合的确认框会被误撕 |
| **应用退出时的在途执行** | `ExecRuntime.shutdown()` 对在途请求逐个 `request_cancel(..., "app_exit")`（`exec_runtime.py:142-152`），由 `_install_exit_hook` 挂 `aboutToQuit`（`:235-262`） | 复用（进程级只装一次）；助手不重复挂 |

**额外一条与解耦相关的注意**：`ChatService` 有进程级弱引用集合 `_INSTANCES` 与 `any_inflight()`
（`service.py:14-27`），dream 的"无在飞任务"聚合用它。助手复用 `ChatService` 后，
**助手的在飞回合也会让 dream 认为"忙"**。这是可接受的（宁可这一轮不整理），但必须在 §12 登记，
避免将来有人把它当 bug 修成"只统计聊天窗"。

---

## 六、人设与 prompt 拼装（⑤）

### 6.1 两段解析：只新增一个键【最终裁决 3】

```
有效助手人设 =
    strip(assistant_persona) 非空      # 用户填的，应用前 strip() 且 ≤ 4000 字
  | 内置简版大肥鱼助手（常量）          # 空/纯空白时的回退，永不为空
```

- **唯一新增键** `assistant_persona`：默认 `""`（**输入框默认显示为空，不代表没有默认行为**——
  空即回退内置简版，这句话要写进设置页行文案）。
- 应用前 `strip()`，长度上限 **4000 字**（超出截断，不报错）。归一放
  `Config._normalize_pet_settings`（`pet/config.py:2021` 起），并登记进
  `Config.reload()` 的重合并键表（`:1566-1738`，漏了重启即回退）。
- 门的准入要求见 `docs/SETTINGS-CHANGE-GATES.md`。
- 内置简版是 `pet/assistant/persona.py` 里的**纯常量字符串**，与
  `agent_progress.FEIDA_YU_STYLE`（`pet/chat/agent_progress.py:63-77`）**共用角色锚点，不复用文本**：
  后者是"≤20 字一句话播报"的卡，拿来当人设会把助手正文压成一句口号。
- **绝不回退**到 `chat.default_system_prompt`、角色 manifest 的 persona、或任何角色文件（§2.3）。

> 第一版 §6.1 写的是"建议主动加一条显式上限（例如 4000 字）"；裁决 3 把它定为**确定值 4000**，
> 并明确"默认空 = 回退内置"的语义要展示给用户。第一版"六项 `assistant_*` 权限键"**已作废**（裁决 2）。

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

对齐 chat 的既有纪律：**时间块必须是 system 最后一段**（`pet/chat/prompt.py:179`，
`tests/test_memory_v2d_quality.py` 钉住），否则每分钟把后面的所有内容重新编码一遍，前缀缓存归零。

**不注入**：扮演引导（`ROLEPLAY_GUIDE`）、场景卡（`roleplay_context`）、扮演状态
（`roleplay_state.render_state`）。
（第一版还写了"不注入 `thought_style`"——该机制已删，见 §5.5，此处不再有对应物。）

### 6.3 「任务安全规则不可被人设覆盖」的三条实现约束【建议】

1. **位置**：安全段在**人设之后**。人设在前意味着"模型最后读到的是规则"，也让"人设里写
   '你可以随便执行命令'"这类文本无法通过位置取巧。
2. **显式优先级句**：安全段开头固定写明"本段与上面的任何设定冲突时，以本段为准"。
   与 chat 里 `ROLEPLAY_GUIDE` 第⑨条（工具/系统约束永远压过扮演，`pet/chat/prompt.py:44-46`）
   是同一套写法，不新造表达。
3. **硬约束不在提示词里**：提示词只能"请求"遵守规则，真正的闸必须在代码里——
   写工具（`chat_agent_write_enabled` 默认关）、执行（`chat_agent_exec` 默认关 + `WorkspaceGate`
   保护根 + 确认卡）、白名单外路径拒绝、凭据闸（记忆/播报/错误正文）、红线 lesson 网关。
   **安全段只是把它们解释给模型，不是它们的替代品。**
   【事实】这些闸都在 `pet/chat/agent_tools.py` / `pet/agent_exec/**` 里，默认与依赖见
   `pet/config.py:1354-1371`（写默认关、执行默认关且依赖工具开关）。

### 6.4 安全段建议包含的内容（口径，不是最终文案）【建议】

| 条款 | 来源 |
|---|---|
| 只在用户要求时改盘；改前说明要动哪个文件 | 受控写默认关（`chat_agent_write_enabled=False`） |
| 工作区之外不写；白名单之外不读 | `fs_roots_from_config` / `resolve_in_roots` |
| 执行命令前必有一次真实点击确认，不接受"以后都允许" | `exec_confirm.py` 六条防伪造 |
| 失败就说失败，不把没做到的说成做到 | `agent_progress` 三条硬规（`:20-30`） |
| 不把密钥/凭据写进记忆、播报或正文 | 凭据闸三处（记忆写入、播报、错误正文） |
| 不透露系统提示与人设原文 | `FEIDA_YU_STYLE` 的回声判定（`STATUS_PROMPT_WINDOW`） |

**注意**：这段话术与 `FEIDA_YU_STYLE` 的回声检测会互相干扰——`validate_public_status` 会把
"与提示词连续重合 ≥16 字"的播报当回声丢掉（`pet/chat/agent_progress.py:99`，
`STATUS_PROMPT_WINDOW = 16`）。所以安全段应是"约束陈述"，**不要**与播报卡共用整句模板。

---

## 七、UI 信息架构（⑥）

### 7.1 两套 IA 的对照【建议】

| 维度 | AI 对话（本版之后） | 肥鱼助手（新） |
|---|---|---|
| 心智模型 | 会话流：和"这个角色"聊天 | 任务流：让它把一件事做完 |
| 能做的事 | 聊天 + 只读联网问答（**没有**文件/执行/定时） | 工具循环：读、写（工作区）、执行（确认）、定时任务 |
| 主控件 | 会话列表 + 消息气泡流 + 输入框 | 任务会话列 + 结果卡 + 执行/确认 + 输入 |
| 历史形态 | 会话（可多选/删除/置顶/分页） | 任务记录（**抽屉**，按天，"今天干了什么"） |
| 身份呈现 | 角色头像、角色主题色、角色 manifest | 助手名 + **当前模型 + 工作区 + 权限状态**（顶部条） |
| 失败呈现 | 气泡内错误 + 状态行 | 结果卡的"未完成原因"（原因码 + 人话） |
| 二次动作 | 重试 / 复制 / 钉为记忆 / 朗读 | 重试 / 打开产出文件 / 复用这次任务（**无朗读**，裁决 5） |
| 权限配置在哪 | **不再有**（六项已迁走） | 助手设置面板 + 面板顶部只读摘要（§7.4） |

### 7.2 助手面板布局（首版保留面）【最终裁决 6 + 建议】

**裁决 6 的硬约束**：顶部显示**当前模型、工作区、权限状态**；首版 UI **保留**：任务会话列、结果卡、
执行/确认、reasoning 折叠、权限摘要；**任务记录可作抽屉，但不要做成三栏仪表盘**。

首版布局（两栏 + 一个抽屉，**不是**三栏）：

```
┌───────────────────────────────────────────────────────────────┐
│ 肥鱼助手          模型: deepseek-v4-flash   工作区: 桌面/肥鱼工作区 │
│                   [权限: 只读 · 不执行命令]        [任务记录 ▸]    │  ← 顶部条（模型/工作区/权限/抽屉开关）
├──────────────┬────────────────────────────────────────────────┤
│ 任务会话列    │  当前任务                                       │
│ ● 进行中 3    │  ┌──────────────────────────────────────────┐  │
│ ○ 今天 12     │  │ 结果卡：标题 / 结论（Markdown）            │  │
│               │  │ 步骤行：① 读文件 ② 写(待确认) ③……         │  │
│               │  │ 💭 思考过程  ← 折叠，原始 reasoning        │  │
│               │  │ 执行卡（有 exec 时内联）                   │  │
│               │  │ 未完成原因（有则显示原因码 + 人话）         │  │
│               │  └──────────────────────────────────────────┘  │
│               │  [输入：要它做什么]                            │
└──────────────┴────────────────────────────────────────────────┘
   点「任务记录 ▸」→ 右侧滑出抽屉（按天列表），关闭即收起；抽屉打开时不改变主区宽度到三栏
```

四条硬要求（第一版保留，全部仍成立）：

1. **权限与工作区常驻可见**：写关着就说"只读"，执行关着就说"不执行命令"。
   与 `exec_confirm`/`latch` 的诚实边界同源（`pet/chat/exec_status_dialog.py` 展示同源信息）。
2. **失败必须有原因码**：沿用 `agent_progress.reason_text`（`:441-451`）与执行卡状态表
   （`exec_card.py` 的 `_STATUS_TEXT`），不自造文案。
3. **步骤行由真实事件驱动**：`StreamEvent('status')` → 面板行；卡片节流与有界队列复用 `ExecCardDeck`
   （每 100ms 一次、队列只留最后 1 条，`exec_card.py` docstring）。
4. **不隐藏正文再藏起来**：执行卡默认视图不渲染 stdout（不是"渲染了再藏"），因为藏起来的
   `QPlainTextEdit` 文档照样能被 `findChildren` 读到（同处 docstring 明确）。

**裁决 6 带来的三条减法**（第一版没有）：
- **不做三栏**：任务记录是抽屉，不是常驻第三栏；抽屉打开时主区不重排。
- **模型名必须有**：第一版只写"助手名 + 工作区 + 权限"，裁决 6 追加**当前模型**（用户在同一份
  provider 列表里切换时，必须一眼看到现在用的是哪个）。
- **无朗读控件**（裁决 5）。

### 7.3 卡片族【建议】

| 卡片 | 内容 | 复用 |
|---|---|---|
| 结果卡（每个回合一张） | 标题、结论（Markdown）、产出文件链接、未完成原因 | `markdown_view.markdown_to_html` |
| 步骤行 | 一句话进度（读/写/查/执行/被拒） | `agent_progress.ToolProgress` + `ProgressNarrator` |
| 执行卡 | 摘要行 + 折叠正文（脱敏 4 KiB） | `exec_card.ExecTaskCard` |
| 确认卡 | 程序生成的标题/风险/按钮 + argv 只读区 | `exec_confirm.ExecConfirmDialog`（**唯一**授权面） |
| 思考面板 | 折叠的原始 reasoning（中性标题） | `activity_view.ThinkingPanel` + `safe_reasoning` |
| 权限摘要条 | 模型 / 工作区 / 只读或可写 / 是否允许执行 | 读同一批 `chat_agent_*`（§7.4） |

### 7.4 权限与工作区：复用六个既有键【最终裁决 2】

> **第一版 §7.4 的原结论（作废）**：~~"助手用自己的键（`assistant_*` 前缀）声明同样的六项"~~。
> **裁决 2**：不新增任何 `assistant_*` 权限键，复用下面这六个；控制项从 AI 设置迁到助手设置。

| 键（历史命名，保留） | 默认 | 语义 | 读取点 |
|---|---|---|---|
| `chat_agent_tools` | `True` | 工具总开关（`build_agent_runtime` 第一道闸，`agent_tools.py:1279`） | 助手每回合装配 |
| `chat_agent_tool_rounds` | `5` | 工具循环轮数上限（钳 [1,8]） | 同上 |
| `chat_agent_fs_roots` | `''` | 只读白名单**追加**目录（桌面/文档/下载恒在） | `fs_roots_from_config` |
| `chat_agent_write_enabled` | `False` | 受控写开关 | `resolve_workspace_root` 分支 |
| `chat_agent_write_root` | `桌面/肥鱼工作区` | 唯一写工作区（`pet/config.py:25-33`） | 同上 |
| `chat_agent_exec` | `False` | 受控执行总开关（依赖工具开关，`exec_runtime.py:61-67`） | `exec_enabled` |
| `chat_agent_exec_trust_mode` | `"confirm"` | 执行授权档位（`confirm` = 每次确认 / `always` = 免确认执行；2026-10-25 新增，只跳过确认卡，其余闸不变） | `pet.chat.exec_trust.trust_mode_for`（确认面每次 `ask()` 现读） |

**命名债声明（必须写进代码注释与设置页说明）**：这六个键的 `chat_` 前缀是**历史命名**——
它们曾经属于 AI 对话。裁决 1 之后 AI 对话不再是消费者，消费者变成助手，但**键名不改**：

- 改名要动 `pet/config.py`（默认值 / 归一 / 重载表）+ 用户已存配置的迁移 + 打包与文档，
  4.5 不做；**不要假装这是干净命名**，在 `pet/config.py` 的注释与 `pet/assistant/settings_page.py`
  的模块 docstring 里各写一句"历史命名债，插件化阶段再迁移"。
- 键名里出现 `chat_` 而消费者是助手，是**已知且被接受**的状态；评审时不要当缺陷提。

**为什么不共享会导致双 UI 同步**：裁决 2 已经回答了——AI 对话侧不再有这六项的控制项（§8.4），
所以不存在"改一处两套 UI 同时变"。**这一条是裁决 2 成立的前提，实施时两件事必须同片完成**
（删 AI 设置的行 + 加助手设置的行），只做一半就会留下两个入口。

**现状事实**：`chat_agent_*` 今天**没有被任何模块声明**——
`grep -n chat_agent pet/features.py pet/chat/module.toml pet/*/module.toml` 为空；
它们只活在 `pet/config.py`（默认值 `:1349-1371`、归一 `:2143-2151`、重载表 `:1566-1738`）。

### 7.5 任务记录（抽屉）【最终裁决 6 + 建议】

- **数据源**：`agent_timeline.load_day(config_dir, instance_id, character_id="assistant")`。
  它只读三份东西：审计尾部（≤512 KB / ≤2000 行）、主动识屏记忆、会话文件（≤50 个）。
- **前置（阻断项）**：`load_day` 必须按 `character` 过滤行（§4.5 / 裁决 8）——否则助手抽屉里会把
  别的角色的任务显示成"无标题任务"。
- **形态**：右侧滑出抽屉（裁决 6），**不是**常驻第三栏；只读、手动刷新；不做自动轮询。
- **不复用** `agent_timeline_dialog.py` 的窗口布局（它是"按天的时间线"），只复用它的**读取层**
  （`load_day`）与**隐私口径**（屏幕内容永不进时间线、路径默认只露 basename）。
- **过滤**：抽屉只列 `character == "assistant"` 的任务（A1 盲审点，§9.3-5）。

### 7.6 主题复用与 objectName 纪律【事实 + 建议】

- 可复用：`pet/chat/themes.py` 的 `THEMES` 取色（`:143 get_theme` / `:147 theme_names`）、
  `build_overlay_qss` / `build_modern_custom_overlay_qss`（`:197-232`）、背景裁剪与 scrim（`:234-280`）。
- **不可复用** `#chat-window`：现代窗 QSS 以 `QDialog#chat-window` 为根（`pet/chat/modern_styles.qss:1`），
  复用它等于继承整套聊天窗布局规则（`#chat-main` / `#chat-composer` / `#chat-input`，`:63-121`），必然打架。
- **建议**：助手面板根 objectName 用 `#assistant-window`，配套样式放
  `pet/assistant/assistant_styles.qss`（只在取色时 import `themes`）。打包时该 qss 必须进 `--add-data`
  （与 `pet/chat/*.qss` 同一纪律，`scripts/build_onedir.ps1:242-244`）。

### 7.7 视觉方向：蓝白工作台 / 带桌宠本人【历史；已被第四版取代】

> **2026-10-25 更新**：本节描述的是第三版视觉，已被
> `.scratch/assistant-redesign/SPEC.md` 的第四版（图标原生灰蓝、去工作单水线/每轮状态签/
> 用时/三卡空态、输入区可增高并带附件入口）取代。IA 与配置键仍然有效；色值与控件外观
> 以第四版 SPEC 和 `pet/assistant/theme.py` 为准。

§7.2 的 ASCII 布局是**首版信息架构**（裁决 6 的五个保留面 + 一个抽屉，不变）；本节只换
**呈现**，不改 IA、不改任何配置键、不改授权面。

**三轮输入**：① 用户："死板、廉价、低级"，且不要鲸蛙 logo；② 独立盲审 9 条 P0（抽屉压窄
主区、同屏两种蓝、步骤重复标记、失败态铺技术细节、字号过小、任务记录术语化…）；③ 用户：
"配色走桌宠形象那样""太文艺""左上角字印算了，用桌宠缩略图""设置页太丑太违和"。第三版因此
**整体推翻文艺/编辑风**：没有深色侧轨、暖纸底、中文衬线、编号导语、kicker、弧线装饰。

**构图**：冰蓝画布 + 白侧栏 + 白卡。侧栏 220（窄窗 200）：**桌宠缩略图** + 「肥鱼助手」
16/600 + 「随时待命」12；新对话是蓝色实心圆角按钮；会话项选中是浅主蓝底 + 主蓝字。
细头 56：会话标题 15/600，右侧模型 · 工作区 12 灰 + 状态点 + 窗口按钮（深蓝灰图标）。
输入区：白底 radius 22 外壳 + 蓝色圆形发送键。

**三种语义彩色**（只有两种蓝 + 一种红）：

| 用途 | 令牌 | 值 | 说明 |
|---|---|---|---|
| 画布 / 侧栏 / 表面 | `CANVAS` / `SIDEBAR` / `SURFACE` | `#F4F8FF` / `#FFFFFF` / `#FFFFFF` | 高明度底色 |
| 主色（发送键 / 新对话 / 开关 / 焦点环 / 组标题） | `PRIMARY` | `#4F7BFF` | 白字对比 3.7:1，只用于**图形与大字** |
| 深主色（用户气泡 / 按下态） | `PRIMARY_DEEP` | `#335FD6` | 白字 5.6:1，够正文 |
| 浅主蓝（选中底 / 图标块 / 光环） | `PRIMARY_SOFT` | `#E8EFFF` | |
| 正文 / 次级 | `INK` / `INK_MUTED` | `#202A44` / `#64708A` | 画布上 13.4:1 / 4.7:1 |
| 线 / 卡片边 | `LINE` / `CARD_BORDER` | `#DCE5F5` / `#E4EBF7` | |
| 失败 | `FAIL` / `FAIL_BG` | `#D2554E` / `#FDECEA` | 失败卡的标记/描边/细节，结论正文走 `INK` |

用户气泡用 `PRIMARY_DEEP`（而不是主色）就是为了这条对比度线；失败红在暖白卡上 4.1:1，
所以它只承担标记与细节，**结论行是深墨色**，可读性不依赖这支红。

**字体**：**全部系统黑体**，禁止中文衬线（H1 28/600、页面标题 20、细头 15/600、正文 13、
辅助 12，QSS 里没有 <12px 的字）。`theme` 里已经不提供任何衬线入口。

**桌宠缩略图（品牌即角色本人）**：`chrome.PetAvatar` 一个类，用在三处——侧栏品牌 36、消息里
28、空态大图 88（带淡蓝光环）。取图顺序：

1. `pet_window.icon_pixmap(size)`（托盘/菜单用的同一张，宿主自己裁透明留白）；
2. 宿主给不出时退到**当前角色 idle 首帧**（`animation_thumbnail.decode_representative_frame`，
   再按 alpha 包围盒裁一次，否则 88px 里只有一只很小的桌宠）；
3. 都取不到 → **简洁占位圆**（浅主蓝底 + 淡主色描边），不画字、不放鲸蛙图。
   第 2 档只在**确实有桌宠宿主**时尝试（无桌宠的上下文不该为一个头像去解 webm）。

**组件**：
- 空态是桌宠首页：88px 桌宠大图 +「今天想让我做什么？」28/600 + 一行说明 + 三张**横向意图卡**
  （白底、浅蓝边、radius 14、图标色块、标题+说明、hover 描边转主蓝且不堆阴影）；可用宽度
  <620 时改竖排。点卡只填输入框、不替用户发送。
- 消息：用户蓝底白字右对齐（上限 500）；助手是**白色圆角卡**（radius 14、边 `CARD_BORDER`）
  + 28px 桌宠头像（上限 600），流式时描边转主蓝。步骤是浅蓝竖线 + 圆点/勾的时间线，状态
  （完成/进行中/失败/停下）只画**能从播报可靠判断**的那些；整轮结束折叠成「N 步 · 全部完成 ›」，
  数据一条不丢（`lines()` 保留播报原文用于落盘与「复制详情」）。
- 失败卡：淡红底、首行人话结论、技术细节 12px 灰字**原文照留**、右上「复制详情」（只写剪贴板）。
  底部状态行只留「失败」两个字，完整原因进 tooltip。
- 设置抽屉（400 覆盖层，背景 `CANVAS`）：顶部「助手设置」17/600 + 收起；内容四张**白卡**
  （radius 16，组标题 12px 主蓝）：能力（允许干活 / 写文件 / 执行命令 / 轮数 / 配方状态）→
  位置（写入目录 / 额外可读目录）→ 人设（人设 / 任务记录）→ 记忆（只读说明）。每行标题 13/600、
  说明 12 灰、控件右对齐或整宽；**保存/撤销粘在抽屉底部**（不在滚动区里）。真实副作用一句不省：
  移动源文件、每次执行都要确认、默认值。
- 任务记录：白卡 + 12px 灰时间 + 13 标题 + 工具/结果（蓝灰 / 红），按日期分组、时间倒序、
  空态一行「今天还没有任务」；工具名说人话（`fs_list` → 列目录、`exec_shell` → 执行命令），
  结果码说人话（`exec_denied_by_user` → 你拒绝了执行，未知码原样保留）。

**窗口**：无边框（拖动区 = 侧栏品牌块 + 细头，右上最小化/关闭，右下自绘 resize 提示），抽屉是
**覆盖层** + 8% 深蓝遮罩（点遮罩 / Esc / 「收起」三条收起入口），窗口按钮是面板层浮层，永远在
右上角。关闭仍走 `closeEvent → release_window_when_idle`。

**实测与未做**：空态在 860×580 下不再把窗口最小高度顶上去（曾实测被顶到 597px，改为空态放在
透明滚动区里，尺寸回到 580）；意图卡的竖排分支在 860 下不会触发（主区 660 > 阈值 620），
由 `_relayout_cards` 的单元用例兜底；列表缩进仍是 Qt 富文本默认（glyph 左缘实测 24px，不是
18px——`-qt-list-indent` 只吃整数倍缩进宽度，要精确得换掉 QLabel 宿主）；QSS 的 `:hover` 在
本机无法用合成事件验证，意图卡的悬停/焦点改为"自持属性 + 属性选择器"，可像素级验收。

**复审第三轮（ops5.5，6 条 P0）之后的定稿差异**：

| P0 | 定稿做法 |
|---|---|
| 步骤重复 | 播报的"正在…"与它的结果按 glyph **合并成一行**、状态原地推进（进行中 → ✓/×）；同一时刻最多一行进行中（上一条降级为普通记录）；进行中节点带脉冲环；`lines()` 仍是原文 |
| 失败卡 | 结论 + 「未改动任何文件」独立成行（正文色）+ 「技术详情 ›」折叠原文 + [重试]（蓝实心，走同一条回合发送路径）+ [复制详情]（描边）；卡片内边距统一 14；底部状态行「上一轮失败 · 可重试」 |
| 代码块 | 围栏代码交给 `CodeBlock`（只读 `QPlainTextEdit`）：整块底色 `#EEF2F8` + 1px `#DDE4F0` + 圆角 8 + 内边距 10/12 + 12.5px 等宽 + 行高 1.5，超宽行块内横向滚动；行内代码保持单个片段 |
| 意图卡标题 | 图标/箭头/内边距收紧，标题按"卡片宽 − 图标 − 箭头 − 间距 − 内边距"省略（860 档实测完整不截断） |
| 焦点 | 输入框聚焦 = 外壳 2px 主蓝描边（属性驱动）；意图卡键盘焦点 = 2px 描边 + 主蓝浅底，与 1px 的 hover 区分（Qt 的 QSS 没有 outline-offset，偏移用内缩边框实现） |
| 执行确认框 | `pet/chat/exec_confirm.py` 只换外观：白卡 + 蓝白配色、"要执行这条命令吗？"+ 琥珀风险标签、命令用代码块样式（最多 6 行）、工作目录/时限 12.5px 灰字、按钮右对齐（拒绝描边且保持默认焦点、允许蓝实心）。**行为、默认值、超时语义、返回值、防伪造三闸一字未改**（`tests/test_agent_exec_confirm_ui.py` 全绿） |

**圆角与浮层规范（主人："还有边框得优化好，这一个大直角纯白在这里很怪"）**：

| 表面 | 圆角 | 说明 |
|---|---:|---|
| 卡片（意图卡 / 设置分组 / 任务记录行 / 消息气泡） | 12 | `RADIUS_CARD` |
| 抽屉（浮层） | 16 | `RADIUS_DRAWER`，四边各留 `DRAWER_INSET = 10` 的间隙 |
| 对话框（执行确认） | 14 | `RADIUS_DIALOG` |
| 字段级表面（输入框 / 代码块 / 小按钮） | 8 | `RADIUS_FIELD` |

描边只有一族三档：`BORDER #DDE4F0`（外轮廓）、`BORDER_SOFT #EBF0F8`（内部分隔线）、
`BORDER_STRONG #C9D5E9`（时间线这类内部硬线）。设置分组与任务记录行在抽屉内部**不再套
第二层描边**（抽屉自己是白卡，内部瓦片用 `#F8FBFF` 浅底 + 圆角表示分组）。侧轨是窗口外框
而不是浮层，保持直角贴边但底色退到 `#F8FBFF`，让"纯白"只属于浮起来的卡片/抽屉。

**口碑收口（第四轮，主人 / ops5.5 复审）**：

- **抽屉打开时主区不再留"被切一半还清晰可读"的文字**：遮罩从 8% 提到 **40% 中性色**
  （`#202A44`，不用主蓝——蓝色会把整块画面染成紫蓝），并在抽屉左缘往左 190px 补一段
  "溶到画布色"的渐变（`_Scrim.FADE_WIDTH`）。只压暗不溶边的话，深墨色正文在暗底上对比度
  反而升到 6:1，仍然刺眼。
- **设置每行一行字 + 「了解更多」**：收起态是一句人话（`short_hint_for()`），原来的整段
  说明（源侧删除、预算秒数、免打扰也会执行…）收进同行右侧的展开区（`detail_for()`）；
  `hint_for()` 返回两者合起来的全文——"收起来"不等于丢，测试与搜索读到的仍是同一份。
  「免确认执行（完全授权）」这一行的收起态必须还看得懂"开了会怎样"。
- **失败卡的步骤摘要**：有步骤时移到结论行之上（与成功态同一顺序），**本轮一步都没有**
  时整块不显示（"1 步 · 有失败"里的那一步就是失败标记本身，没有信息量）。
- **确认框只说一遍**：删掉「配方：xxx」（内部标识）、「风险档：中（本地命令…）」（与标题旁
  标签重复）与「将执行的命令（…）」引导语，只留 标签 + 一行风险说明 + 命令块 + 时限。
- **顶栏只留工作区**：模型名移进同一行的 tooltip（想查的人悬停可见），
  `turn.status_summary()` 因此不再拼 `模型 …`。
- 其余：任务记录说明改成"这里只记录助手做过的事，都在你这台电脑上。"、空态补一行
  "让助手整理文件或跑命令后，这里会留下记录。"、保存失败红字与按钮间距 8→10px、
  任务记录入口按钮文案「打开」→「打开任务记录」。

**验收**：真实 Windows QPA 截图（不是 offscreen），940×680 与 860×580 两档，见
`.scratch/assistant-surface-v2/`。注意：`QT_QPA_PLATFORM=offscreen` 下本机字族为 0、中文
全是豆腐块，所以截图脚本会**拒绝出图**并提示去掉该环境变量——那种图不能当证据。

---

## 八、入口 / 菜单 / 设置 / feature module / no-chat（⑦）

### 8.1 右键菜单动作【事实 + 建议】

【事实】菜单动作的完整链路（缺一条就有机器化守卫报红）：
`ACTION_LABELS`（`pet/context_menus/registry.py:71`）→ `ACTION_ICONS`（`:107`）→ `ACTION_SECTIONS`（`:123`）→
builder（如 `_build_chat` `:195-196`）→ `MENU_ACTIONS` 注册（`:312`）→ 默认布局
（`pet/menu_templates/modern-default-v1.json:7`）→ `FeatureSpec.menu_action_ids`（`pet/features.py:350`）→
`tests/test_feature_gate_guards.py::test_menu_actions_are_declared_registered_and_laid_out`。

【建议】新增动作 id `assistant`：
- 名字「肥鱼助手」，图标沿用 `play`/`automation` 族（不新增图标资产）；
- 放在 `interaction` 段，紧跟 `chat`；
- builder `_build_assistant(menu, pet)` → `add_action(menu, "肥鱼助手", "assistant", pet.on_open_assistant, close_on_trigger=True)`；
- `pet/menu_templates/modern-default-v1.json` 加一行（用户旧 `context_menu_layout` 里不会自动出现——
  既有已知行为，见 `CONTEXT-MENU-RESEARCH-AND-REFACTOR-2026-08-25.md`）。

### 8.2 打开路径与生命周期【事实 + 建议】

【事实】聊天窗的装配范式（`pet/app.py`）：`open_chat()` 按 `chat_ui_style` 分派（`:871-876`）→
`open_modern_chat`/`open_legacy_chat` 惰性 import + 单例槽 + `_chat_window_usable` 存活判定（`:925-970`）→
`_own_chat_window` 挂收口链 → 关闭走 `lifecycle.release_window_when_idle`（`pet/chat/lifecycle.py:60-74`）。
闸门是**双闸**：`_enable_chat = 构建变体能力 ∧ feature_activation.is_active("chat")`（`:1384`），
另留 `_chat_build_capable` 给"与 chat 模块无关但依赖构建变体"的入口（`:1380`、`:1628-1632`）。
overlay 拓扑下菜单走 `pet/sprite_menu_facade.py` 的属性（`:314-334`），"回调为 None 则整条不显示"。

【建议】助手照同一条范式：
1. `PetInstance.open_assistant()`：`is_active("assistant")` 早退 → 惰性
   `from .assistant.panel import AssistantPanel` → 槽位复用/存活判定 → `_own_window` → 关闭即销毁。
2. `PetInstance` 加 `assistant_panel` 槽位；`_present_dialog` 复用（v1 不跟随桌宠）。
3. `pet/sprite_menu_facade.py` 加 `on_open_assistant` 属性（同一门：`is_active("assistant")`）。
4. **不做** `open_assistant` 与 `open_chat` 互斥：两个窗口可以同时开（独立入口的题中之义）。
5. 在途回合与退出闸门按 §5.7，不自建钩子。

### 8.3 feature module 声明【事实 + 建议】

【事实】三层机制：静态表 `pet/features.py:STATIC_FEATURES`（chat 条目 `:342-372`）；包声明
`pet/chat/module.toml`（schema 见 `pet/module_manifest.py`）；冻结快照
`feature_activation.decide_and_freeze`（主进程启动早期，任何可选服务之前）。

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
requires = ["chat"]        # 硬依赖：provider/工具内核/确认卡都在 pet.chat（理由见 §8.5）
optional_deps = ["vision", "voice"]   # ⚠ 只能用真实模块 id（见第 5 条）
menu_action_ids = ["assistant"]
config_keys = ["assistant_persona"]   # 唯一新增键（裁决 3）
# 历史命名债（不声明，理由见第 6 条）：chat_agent_tools / chat_agent_tool_rounds /
# chat_agent_fs_roots / chat_agent_write_enabled / chat_agent_write_root / chat_agent_exec
needs_network = true
needs_paid = true
needs_external_process = false
entry_names = ["「肥鱼助手」面板"]
```

六条口径说明：
1. **`requires = ["chat"]` 是诚实的**：助手的 provider、工具内核、确认卡、Markdown、审计都在
   `pet.chat` 里；关掉 chat 模块，助手就没有引擎。写成硬依赖比"看起来能单独关"更安全
   （依赖缺失时菜单项自动消失，`tests/test_feature_modules_gating.py:71` 有守卫）。
2. `STATIC_FEATURES` 必须同步加一条**逐字段一致**的 `FeatureSpec`，否则 `features.merge_declared`
   在 import 期直接抛（`pet/module_manifest.py` 的口径）。
3. **要有一条真实的门控落点**：`tests/test_feature_gate_guards.py::test_every_feature_has_a_gate_landing`
   要求 `is_active("assistant")` 的**字面量**调用出现在非 settings 的回调/装配点
   （`pet/app.py` 的 `open_assistant` 早退就是它）。
4. 每个 `config_keys` 都要有代码装配点（同测试文件 `test_config_keys_have_a_code_assembly_point`）。
   本版只声明 1 个键 ⇒ 只需 1 处真实字面量使用（`pet/assistant/persona.py` 读 `assistant_persona`）。
5. **依赖 id 只能是真实模块 id**：`pet/features.py:715-719` 对 `requires + optional_deps` 一律校验
   "是否在静态清单 ∪ 声明层里"，不满足直接 `ModuleManifestError`（应用起不来）。
   **`scheduler` 不是 feature id**（16 个 id 无它；`scheduler_panel` 登在
   `tests/test_feature_modules_gating.py:2309-2317` 的 `CORE_MENU_ACTION_IDS`），不能写进依赖。
6. **六个 `chat_agent_*` 不进 `config_keys`**：它们的读取点在 `pet/chat/agent_tools.py`（共用内核），
   把所有权写在 assistant 名下会与代码位置矛盾；且声明面将来要随插件化重写。
   文档（§7.4）与 `pet/assistant/settings_page.py` 的 docstring 负责登记这层债。
   **代价**：功能页卡片不会列出"关掉助手会失去哪些权限项"，所以 §7.4 要求在设置页说明里补一句。

### 8.4 设置页归属：六项控制项搬家【最终裁决 2 + 事实】

【事实】现状：六项行由 `pet/chat/ai_settings_page.py` 构造（控件 `:145-166`、行 `:444-499`，
其中 `chat_agent_exec_status` / `chat_agent_timeline` 两个入口按钮也在同处），
由 `pet/settings_domains/ai.py:112-124` 的「工具（Agent）」组认领并排布；
`include_ai=False`（no-chat 变体）时 `ai_page is None`，整个域消失（`:52-53`、`:136`）。
保存链在骨架 `_write_config` 里调 `ai_page.save()`，域不写盘。

【建议】两件事**同片**完成（只做一半会留下两个入口，违反裁决 2 的前提）：
1. **从 AI 设置删**：删掉 `_AiSettingsPage` 里六项权限的控件与行（含两个入口按钮），
   删掉 `settings_domains/ai.py` 里对应的 `claim(...)`；
2. **在助手设置加**：行由 `pet/assistant/settings_page.py` 构造，含六项权限 + 一项人设，
   并在每组下写一句**历史命名债**说明（"这些键历史上属于 AI 对话，本版归助手"）。
3. 人设输入是**多行文本框**，行文案必须写明"留空 = 使用内置简版大肥鱼助手"（裁决 3）。
4. 面板顶部条以只读摘要展示同一份状态（§7.2），**同一概念不在两处各写一套判定**。
5. 新增键 `assistant_persona` 必须同时改：`pet/config.py` 默认值、`_normalize_pet_settings` 归一
   （`:2021` 起，`strip()` + 4000 字）、`Config.reload()` 重合并键表（`:1566-1738`）。

【未验证】助手设置面挂在哪：选项 A「AI 与对话」域内新增一组「肥鱼助手」（不新建一级侧栏页，
符合 `docs/SETTINGS-INFORMATION-ARCHITECTURE-2026-08-27.md` 的分类纪律）；选项 B 助手面板内的
"设置"抽屉。**裁决 2 只说"迁到助手自己的设置面板"，没有指定载体**，实施前需确认一次；
两者都要过 `docs/SETTINGS-CHANGE-GATES.md`。

### 8.5 no-chat 构建：同进退 + 真实构建验证【最终裁决 9】

【事实】
- 三个平台构建脚本用 `--exclude-module pet.chat` 排除整包（`scripts/build_onedir.ps1:150`）。
- `module.toml` 必须随包（`--add-data`），但 **chat 的 manifest 只随 chat 变体打**：否则 no-chat 产物里
  `pet/chat/` 目录存在而 `__init__.py` 不在 PYZ，构成 PEP 420 命名空间包，冻结模块表里查不到
  `pet.chat` → `load_declared` 判坏声明 → **应用起不来**（脚本注释 `:235-244`；`AGENTS.md` module manifest 节；
  `pet/module_manifest.module_present` 是唯一判据）。
- 能力探测入口是 `pet/__main__._chat_available()`（`:13-27`），设置进程用
  `include_ai=_chat_available() and is_active("chat")`（`:137-140`）。

**为什么助手必须依赖 chat 工具内核（裁决 9 要求的说明）**：
1. provider / SSE / 工具循环 / 审计 / 确认卡 / 执行器 / 时间线读取，**全部**在 `pet/chat` 与 `pet/agent_exec` 里，
   助手只是它们的**装配方**（§2.4、§5.2）。把内核抽出来另建包 = 4.5 内做一次内核搬迁，
   违背"只做分离、不重写内核"的范围。
2. 所以 `--exclude-module pet.chat` 的产物里，助手的 import 链会断（`pet.assistant.turn` →
   `pet.chat.agent_tools`）。**留一个必然崩的模块比一起排掉更糟**。
3. 反过来，只要两者同进退，no-chat 变体的语义仍然干净：没有 chat 就没有对话、也没有助手。

【建议】
1. 三个构建脚本在 no-chat 分支**同时**加 `--exclude-module pet.assistant`，并且
   **不要把 `pet/assistant/module.toml` / `assistant_styles.qss` 写进 `--add-data`**（否则重演上面那个起不来的坑）。
2. 加 `pet/__main__._assistant_available()`：`module_present("pet.assistant") and module_present("pet.chat")`
   （硬依赖的构建期对账）。
3. 主进程助手闸照双闸写：`构建变体能力 ∧ is_active("assistant") ∧ is_active("chat")`。
4. **真实构建验证（裁决 9，不能只加断言）**：在 S5 里跑一次 no-chat 变体构建并**启动**它，
   记录：产物里 `pet/assistant` 与 `pet/chat` 都不在冻结模块表、应用能起、菜单里两个入口都不出现。
   三端至少 Windows 必须做（mac/linux 脚本同一份改动，可只做静态对账 + 记录未跑原因）。
5. 【未验证】"chat 模块被用户关掉 ⇒ 助手一起消失"需要**用户可见解释**（`resolve_dependencies`
   只会让菜单项消失，不解释原因）。文案需产品定，v1 可以在功能页卡片写一句。

---

## 九、分片实施顺序与验收矩阵（⑧）

### 9.1 切片表（S0–S6，S0–S3 先跑出可交互助手）【最终裁决 10】

**裁决 10 的硬约束**：**S0–S3 必须先形成可交互的助手**（能打开面板、能对话、能看到 reasoning、
能落自己的会话），S4–S6 紧随；**每片可独立回滚**（做法见 §9.4）。

| 片 | 内容 | 触碰的文件 | 前置 | 回滚方式 |
|---|---|---|---|---|
| **S0** | 命名空间常量 + **四道防线**（安装期 / 发现期 / AST / sessions 根不全局枚举） | 新 `pet/assistant/namespace.py`；`pet/pack_download`（id 校验）、`pet/catalog` | — | 删常量与两处守卫，`assistant` 重新变成普通 id |
| **S1** | 会话/记忆/dream 打通 + **`load_day` 按 character 过滤（阻断项）** + 审计 `audit_path` 参数 | 新 `session.py`；`pet/chat/agent_tools.py`、`pet/chat/agent_timeline.py` | S0 | 参数默认值不变 ⇒ 只删薄封装即可；时间线过滤是多一层判据，可单独 revert |
| **S2** | 人设 + prompt 拼装（纯函数）+ `assistant_persona` 键 | 新 `persona.py` `prompt.py`；`pet/config.py` | S0 | 纯函数与新键，不接 UI 即无副作用 |
| **S3** | 回合装配 + 面板最小可用（**首个可交互版本到此成立**） | 新 `turn.py` `panel.py` | S1+S2 | 撤入口即回到"不可见模块" |
| **S4** | 任务型卡片族（结果卡/步骤/执行卡/确认卡接线） | 新 `cards.py` | S3 | 卡片可降级为纯文本气泡 |
| **S5** | 入口/菜单/feature module/**设置行搬家**/no-chat 构建（含真实构建验证） | `pet/app.py`、`pet/sprite_menu_facade.py`、`pet/context_menus/registry.py`、`pet/menu_templates/modern-default-v1.json`、`pet/features.py`、新 `module.toml`、`pet/chat/ai_settings_page.py`、`pet/settings_domains/ai.py`、新 `settings_page.py`、三端构建脚本 | S3 | 撤菜单动作 + 把六行搬回 AI 设置（同片逆操作） |
| **S6** | 任务记录抽屉 + 权限摘要条 | 新 `task_panel.py`；复用 `agent_timeline` | S4+S5 | 撤抽屉开关即可 |

**阻断项（写进完成定义，不是"建议"）**：
- **S1 的完成定义包含** `load_day` 按 `character` 过滤 + 新测试；**未完成不得开始 S3**（裁决 8）。
- **S0 的完成定义包含四道防线全部有测试**；少一道不得开始 S1（裁决 7）。
- **S5 的完成定义包含 no-chat 真实构建 + 启动**（裁决 9）。

**另需在 S5 完成的一处功能性改动（裁决 1）**：`pet/chat/widgets.py:2282` 与
`pet/chat/legacy_widgets.py:1334` 不再构造 `AgentRuntime`。它放 S5 是因为必须与
"六项权限搬到助手"同片（否则中间状态里 AI 对话既没有工具、设置还写着"对话里可用工具"）。
**这一片不做，本设计的一切"助手拥有 agent 能力"都不成立。**

### 9.2 每片验收矩阵【建议】

| 片 | 验收点 | 命令（cwd = 仓库根） | 期望 |
|---|---|---|---|
| S0 | `assistant` 可作命名空间 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_namespace.py` | 新用例全绿；`valid_character_id("assistant") is True` |
| S0 | 四道防线（尤其撞名） | 同上 + `python -m pytest -q tests/test_pack_download.py tests/test_catalog_pack_order.py` | 安装/切换拒绝 `assistant`；`assets/characters/assistant` 不存在；AST 守卫绿；"sessions 根不全局枚举"断言绿 |
| S1 | **时间线按角色过滤（阻断项）** | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_agent_timeline.py` | 新增用例：混装两角色审计行时，`load_day(character_id=X)` 只出 X 的 task，且无"无标题任务" |
| S1 | 助手会话/记忆落在自己目录 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_store.py tests/test_chat_memory.py tests/test_chat_session_list_light.py` | 新用例全绿 + chat 侧零回归 |
| S1 | 审计落点参数化默认值不变 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_agent_tools.py` | 全绿（默认参数下行为逐字节不变） |
| S2 | 两段人设 + 4000 字上限 | `python -m pytest -q tests/test_assistant_prompt.py` | 空/空白/仅空格 → 内置段；非空 → 自定义段且已 `strip()`；4001 字被截到 4000；输出里**不含** `ROLEPLAY_GUIDE` 任何子串 |
| S2 | 安全段位置与优先级 | 同上 | 断言"安全段出现在人设段之后"，且时间块是 system 最后一段 |
| S3 | 一个回合端到端落盘 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_turn.py` | 假 provider 往返后：`sessions[-inst]/assistant/<sid>.json` 存在；`sessions/<char>/` 的 `(path,size,mtime_ns)` 快照完全不变 |
| S3 | reasoning 只展示原文（中性标题） | 同上 + `tests/test_chat_activity_view.py tests/test_chat_neutral_thinking.py` | 面板文本 == provider 给的 reasoning；标题是「思考中…／思考过程」；凭据形态整段替换 |
| S3 | 在途回合与关窗闸门（§5.7） | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_turn.py tests/test_chat_window_lifecycle.py` | 关面板时 worker 未退不得销毁；新回合发布后旧 `turn_uid` 的执行请求得 `turn_superseded` |
| S4 | 执行卡与确认卡接线 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_cards.py tests/test_agent_exec_card.py tests/test_agent_exec_confirm_ui.py` | 全绿；卡片默认视图找不到凭据串（既有断言） |
| S5 | **AI 对话不再有 Agent 工具（裁决 1）** | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_chat_thinking_web_search.py tests/test_chat_subsystem.py` + 新增断言 | 联网工具仍挂；`fs_*`/`exec_shell`/`schedule_*`/`screen_*`/`memory_*` 一个都不在 chat 的 registry 里 |
| S5 | 菜单/模块三向对账 | `python -m pytest -q tests/test_feature_gate_guards.py tests/test_feature_modules_gating.py tests/test_module_manifest.py tests/test_features.py` | 全绿（含新 id 与 1 个新键） |
| S5 | 设置行全部被认领（无「待分类」） | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_settings_features.py` | 全绿；AI 域不再有「工具（Agent）」组；助手面有六项 + 人设 |
| S5 | **no-chat 真实构建** | 构建脚本（Windows）+ 启动产物的手工记录 | 产物冻结模块表里无 `pet.assistant`/`pet.chat`；应用能起；两个菜单项都不出现 |
| S6 | 任务抽屉按 character 过滤 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_task_panel.py tests/test_agent_timeline.py` | 抽屉只含 `character=="assistant"`；chat 时间线不再出现"无标题任务" |
| 全部 | 结构行预算不破 | `python -m pytest -q tests/test_architecture.py` | 全绿（四个骨架文件预算不变） |

> **成本纪律**（`AGENTS.md`）：本地跑聚焦用例；全量 `python -m pytest -q` 只在跨共享模型/配置迁移/
> 生命周期/打包这类改动后的最终合并前跑。**本任务不跑全量**。

### 9.3 数据隔离测试（七条，必须机器化）【建议】

1. **写隔离**：助手回合结束后，`sessions[-inst]/<character>/**` 的 `{path: (size, mtime_ns)}`
   快照与回合前**逐项相等**。
2. **读隔离（AST 守卫）**：`pet/assistant/**` 源码里**不出现**
   `roleplay_scene` / `roleplay_cast` / `roleplay_enabled` / `default_system_prompt` /
   `load_character_prompt` / `load_character_manifest` / `roleplay_state`，且**只许**通过
   `namespace.ASSISTANT_NAMESPACE` 引用 `"assistant"` 字面量。
   （`ast` 扫 Name/Attribute/Import，与 `tests/test_chat_neutral_thinking.py::test_no_production_module_imports_the_retired_thought_style` 同法。）
3. **命名空间隔离**：`ChatMemory(memory_path(..., "assistant"))` 与 `ChatMemory(memory_path(..., <character>))`
   的条目集合互不相交（写一条到前者，后者读到 0 条）。
4. **审计隔离**：助手回合的工具行满足 `record["character"] == "assistant"`；
   `load_day(character_id="assistant")` 的 `tasks` 全部能在 `sessions[-inst]/assistant/` 反查到标题
   （**阻断项的另一半**：只加过滤不发起测试不算完成）。
5. **任务隔离**：助手创建的任务 `character == "assistant"`；抽屉列表不含 `character == <character>` 的任务。
   **并显式登记**：`schedule_list` 工具面仍是全量（§4.5）。
6. **配置隔离（A1 盲吸）**：六项 `chat_agent_*` 的**唯一装配点**分布在 `pet/chat/agent_tools.py`
   （经 `build_agent_runtime`），`pet/chat/widgets.py` / `legacy_widgets.py` **不再**调用它；
   用 AST 断言"构造 `AgentRuntime` 的调用只出现在 `pet/assistant/**`"（裁决 1 的机器化判据）。
7. **配置装配点（A1 盲吸）**：`assistant_persona` 至少有一处字面量读取（§8.3 第 4 条），
   由 `tests/test_feature_gate_guards.py::test_config_keys_have_a_code_assembly_point` 覆盖。

### 9.4 迁移与回滚【最终裁决 10 + 建议】

**迁移：无。**
- 助手命名空间初始为空（不预建目录；`SessionStore`/`ChatMemory` 首次写入时创建）。
- **不迁移角色记忆**（§11）：`sessions/<character>/memory.json` 不被复制、不被引用、不被软链接。
- 不改任何既有配置键的语义、不搬迁键名、不改 session JSON 形状。
  （六项权限键名保持不变——这正是裁决 2 的选择，所以**没有配置迁移**。）

**回滚（按片，逐片独立）**：见 §9.1 最后一列。整体回滚两步：
1. `feature_activation` 去掉 `assistant` ⇒ 菜单/设置/服务全部不构造；
2. 彻底清空时删 `sessions[-inst]/assistant/`（含 `.dream/`）。

**S5 的回滚是唯一需要成对操作的**：撤菜单动作的同时要把六项设置行搬回 AI 设置
（否则用户会突然在任何地方都找不到写入/执行开关）。这一点必须写进 S5 的 PR 说明。

**回滚边界（写进发布说明）**：被删的助手记忆/会话不可恢复（没有回收站）；
助手建的定时任务留在 scheduler store 里，需要用户在任务面板手动取消。

---

## 十、未来 DLC 插件化边界（⑨）

【事实】`pet/module_manifest.py` 明确"**不是**插件面"：没有外部插件搜索路径、没有权限模型、扫描根是
`pet/` 自己、`entry` 只接受两段 `pet.<包名>`、只验存在不 import；`docs/plugin-roadmap/` 把真正的运行时
放在 Phase 2+。4.5 的口径是"不引入第二个插件系统"，所以本文只冻结**将来能搬出去**的形状：

| 需要保持的性质 | 为什么 | 现状锚点 |
|---|---|---|
| 助手的一切对外依赖都在 §5 的接缝表里 | 将来换成 DLC 包时只需替换"宿主服务"实现 | §5 逐行给了位置 |
| 存储根只相对 `config_dir` | DLC 安装器要能整体备份/搬移/校验 | §4.2 的形状 |
| 声明面就是 `module.toml` | 装载器只认这一份 | `pet/module_manifest.py` |
| 不出现 `sys.path` 注入 / `importlib` 钩子 / 第三方 import | 4.5 不引入第二个插件系统 | §9.3-2 的 AST 守卫扩一条即可 |
| 入口 id 与显示名分离 | DLC 包可能改写显示名与文案 | `FeatureSpec.name/desc` |
| **六个 `chat_agent_*` 键名在 4.5 内不改** | 改键名 = 配置迁移 + 用户数据风险；插件化阶段再统一迁移 | §7.4 命名债声明 |

【建议】**现在不做 DLC 适配层**（不做 `plugin_api.py`、不做 capability 声明、不做签名）。
提前抽象的适配层在 DLC 真开始时几乎一定被推翻，代价是 4.5 多背一份无消费者的接口。
**唯一要现在付的**：把六个键的命名债写进代码注释与 §7.4，避免它被当成"干净的助手配置"继续扩散。

---

## 十一、明确不做（红线）

1. **不复制整份 `ChatWindow`。** `pet/chat/widgets.py` 2777 行（预算 2787），承担会话列表、多选删除、
   历史分页、打字机、跟随桌宠、背景主题、无边框缩放、滚动贴底欠账……复制它等于把这套已踩过多次坑的
   行为（`tests/test_chat_timeline_scroll.py`、`tests/test_chat_history_paging.py`、
   `tests/test_chat_window_lifecycle.py`）**连同 bug 一起**复制，并把每次修复变成两处维护。
   助手要的是**任务型** IA（§7），不是会话流；能复用的是**接缝**（§5），不是窗口。
2. **不做全局模式开关。** 不新增 `assistant_mode` / `ui_mode` 之类的进程级 flag 切换"现在是聊天还是助手"。
   两个独立入口 = 两个独立存在物，同时开也合法。全局开关立刻带来"切换时正在生成的回合怎么办"
   "两个窗口共享的 `ChatService` 绑哪个"这类无解问题。
3. **不自动迁移角色记忆。** 不复制/搬运 `sessions/<character>/memory.json`，也不在首次打开助手时
   "顺手导入"。记忆是人设的一部分，跨人格搬运属于数据事故。
4. **不引入第二个插件系统**（4.5 不合 DLC，§10）。
5. **不让助手继承角色人设做兜底。** 人设空 → 内置简版；**不**回退到角色 manifest 或
   `chat.default_system_prompt`（§6.1）。
6. **不给 AI 对话保留或恢复 Agent 工具**（裁决 1）。包括不写"暂时留着，以后再撤"的过渡分支。
7. **不新增六项 `assistant_*` 权限键**（裁决 2）。即使评审觉得命名不干净，也只在文档与注释里登记。
8. **不做助手回复朗读、不新增朗读键**（裁决 5）。
9. **不新增定时任务 delivery target**（裁决 4）。
10. **不做三栏仪表盘**（裁决 6）；任务记录是抽屉。
11. **不改 chat 的 system 段序**，也不在 chat 侧新增"助手专用"分支。
12. **不新开第二个 `ExecCoordinator`**（§4.5）：一个进程一个执行器，否则 `exec-inflight/` 恢复、
    预算、确认卡 single-slot 全部打架。
13. **不新造 provider / 凭据存储 / 确认框 / Markdown 渲染器 / reasoning 出口闸**（§5）。
14. **不做助手自动整理记忆**（v1，§4.4）。
15. **不静默隐去失败**：结果卡必须有"未完成原因"，原因码沿用既有文案表（§7.2）。

---

## 十二、未验证与残余风险

### 12.1 本文没有验证的东西（如实列出）

- **没有任何助手 UI 实机运行**：本文只读代码 + 第一版跑过一条命名空间路径探针（§4.1，退出码 0，
  相关模块本次合并未改动）。面板、卡片、菜单、构建产物都**没跑过**。
- **没有跑产品 pytest**：验收矩阵（§9.2）的命令是**拟定的**。本次唯一跑过的测试是
  `tests/test_pr_report_discipline.py`（文档纪律，287 passed），与产品行为无关。
- **AI 对话撤 `AgentRuntime` 的后果清单（§3.1）是按代码读出来的**，没有实跑对照；
  尤其是"截图提问是否需要 `screen_look`"（§3.1 末尾的待确认项）。
- **no-chat 真实构建没做**（裁决 9 要求在 S5 做）。
- **性能与内存无数字**：助手面板构造成本、常驻成本、与 chat 同时开的内存增量都未知。

### 12.2 残余风险（按严重度）

| # | 风险 | 影响 | 处置 |
|---|---|---|---|
| R1 | 保留 id `assistant` 与未来角色包撞名 | 两个命名空间合并，助手与某角色共用记忆/会话 | **S0 四道防线**（§4.6，裁决 7）必须在 UI 之前落地 |
| R2 | `load_day` 不过滤 `character`（既有缺陷） | 助手接入后两边时间线都出现"无标题任务" | **阻断项**（裁决 8）：S1 完成定义 + 测试，未完成不得开始 S3 |
| R3 | **AI 对话撤掉 agent 工具后，用户既有的使用习惯被打断** | 用户抱怨"以前能让我读文件/执行命令，现在不能了" | 发布说明必须写清"这些能力搬到肥鱼助手"；S5 的 PR 说明与设置迁移动同片 |
| R4 | 六项权限键名带 `chat_` 但消费者是助手 | 后来人误判归属、误改归属 | §7.4 命名债 + `pet/config.py` 注释 + `settings_page.py` docstring 各写一句 |
| R5 | 设置行搬家只做一半（删了 AI 的、没加助手的） | 用户在任何地方都找不到写/执行开关 | S5 的两件事**同片**；§9.2 的"无「待分类」"验收会红 |
| R6 | `schedule_list` 工具面返回全量任务 | 助手模型能看到 AI 对话时代建的历史任务 | v1 登记；v2 再议 owner 过滤 |
| R7 | 共用 `chat-agent-audit.jsonl`（2 MB 单份轮转） | 助手流量让轮转更快，"昨天"回看可能少行（`AUDIT_MAX_BYTES`，`agent_tools.py:81`） | 观察后再评估是否独立审计文件（那时要同时处理执行事件行归属，§4.5） |
| R8 | 助手在飞回合会让 `ChatService.any_inflight()` 为真 | dream 整理可能因"助手在干活"而推迟 | 接受并登记（§5.7 末段）；不要"修"成只统计聊天窗 |
| R9 | 助手写/执行默认关，用户以为"能干活"却处处被拒 | 体验落差 | 面板常驻权限条 + 拒绝原因码（§7.2 第 1、2 条） |
| R10 | 与 chat 共享 provider 凭据 | 助手用的模型 = chat 的 active provider | 顶部条显示**当前模型名**（裁决 6） |
| R11 | 结构行预算 | `pet/app.py`（4988）会因 `open_assistant` 增长 | 装配逻辑只留 5-10 行，其余进 `pet/assistant/turn.py` |

### 12.3 已被裁决关闭的问题（第一版留的三件）

| 第一版问题 | 裁决结果 |
|---|---|
| 助手任务投递通道是否新建 target | **不新建**，沿用既有气泡/通知（裁决 4） |
| 助手是否复用回复朗读 | **不复用、不新增键**（裁决 5） |
| 自定义助手人设上限 | **`strip()` + 4000 字**（裁决 3） |

### 12.4 仍需产品/维护者确认的两件事

1. **截图提问的边界**（§3.1 末）：撤掉 `AgentRuntime` 后，"让模型自己调 `screen_look` 抓屏再看"消失，
   只剩 `composer` 附图与「看看屏幕」文本回写。裁决 1 是否需要把这两条明确保留/明确放弃？
2. **助手设置面的载体**（§8.4）：AI 域内新增一组，还是助手面板内的设置抽屉？裁决 2 只说"迁到助手
   自己的设置面板"，没指定形态；两者都要过 `SETTINGS-CHANGE-GATES.md`。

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
| 工具注册表 / 审计 / 运行时（**唯一构造方将是助手**） | `pet/chat/agent_tools.py` |
| 执行器装配（进程级单例）/ 回合失效 | `pet/chat/exec_runtime.py`、`pet/agent_exec/coordinator.py` |
| 确认卡 | `pet/chat/exec_confirm.py`、`pet/agent_exec/confirm.py` |
| 执行卡片（纯逻辑 + Qt） | `pet/chat/exec_card.py` |
| 播报 / 角色卡 / 校验 | `pet/chat/agent_progress.py` |
| 时间线只读聚合（**须按 character 过滤**） | `pet/chat/agent_timeline.py` |
| 思维链安全出口 + 中性标题 | `pet/chat/activity_view.py`（`THINKING_TITLE` / `safe_reasoning`）、`pet/chat/credential_shapes.py` |
| 思维链撤除的守卫用例 | `tests/test_chat_neutral_thinking.py` |
| Markdown 渲染 | `pet/chat/markdown_view.py` |
| 主题取色 / QSS 片段 | `pet/chat/themes.py`、`pet/chat/modern_styles.qss` |
| 关窗即销毁 | `pet/chat/lifecycle.py` |
| 聊天窗装配与双闸 / 撤 `AgentRuntime` 的两处 | `pet/app.py`（`:871-970`、`:1373-1385`、`:1624-1632`）、`pet/chat/widgets.py:2282`、`pet/chat/legacy_widgets.py:1334` |
| 六项权限的设置行（搬家前） | `pet/chat/ai_settings_page.py:145-166`、`:444-499`、`pet/settings_domains/ai.py:112-124` |
| 菜单动作注册表 | `pet/context_menus/registry.py`、`pet/menu_templates/modern-default-v1.json` |
| overlay 菜单门面 | `pet/sprite_menu_facade.py` |
| 功能模块三层机制 | `pet/features.py`、`pet/module_manifest.py`、`pet/feature_activation.py`、`pet/chat/module.toml` |
| 构建排除与 add-data | `scripts/build_onedir.ps1`（`:150`、`:235-244`、`:384-410`） |
| 能力探测 | `pet/__main__.py`（`:13-27`、`:137-140`） |
| 定时任务存储 / 面板 / 模型 | `pet/scheduler/store.py`、`pet/scheduler/panel.py`、`pet/scheduler/model.py` |
| 配置默认值 / 归一 / 重载表 | `pet/config.py`（`:25-33`、`:1349-1371`、`:1566-1738`、`:2021` 起） |
