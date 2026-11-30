# AI Coding Agent 界面形态调研（2026-11-21）

> 目的：为「大肥鱼助手」（PySide6 桌面宠物 + 助手面板）UI 重设计提供参照系。
> 配套现状方案：`docs/UI-BEAUTY-PLAN-2026-11-21.md`（白瓷鲸屋 v2，本文档中的"现状/方案"均指它与其引用的 11-20 交互重置裁决）。
> 立场：交互骨架服从行业共识；个性化只发生在视觉语言与角色元素层。

## 相关文档（互链）

- [`INDEX.md`](INDEX.md)「调研与设计稿」/「交接、阶段快照」小节：本批五份文档的分工与「何时必读」。
- [`KIMICODE-UI-REFERENCE-2026-11-21.md`](KIMICODE-UI-REFERENCE-2026-11-21.md) —— Kimi Code 的机制与纪律（顶栏所有权、审批位置、显式保存 vs 即时写、层级与色阶数值）。
- [`UI-REDESIGN-PROPOSAL-2026-11-21.md`](UI-REDESIGN-PROPOSAL-2026-11-21.md) —— 施工合同 v3（当前权威：数值、判据、证据路径）。
- [`UI-GAP-AUDIT-2026-11-21.md`](UI-GAP-AUDIT-2026-11-21.md) —— 代码与规格的差距清单（只盘点、不写方案）。

## 1. 调研方法与局限

**实际做了什么**：以各家官方文档为主，逐页阅读了以下一手页面（全部为 2025 末–2026-11 期间当前版本）：

- Claude Code 官方文档：Interactive Mode（交互模式全部快捷键与行为）、Permissions（权限弹窗行为与持久化）、Settings（设置文件体系与 /config）、Status Line（底部状态行机制）。`code.claude.com/docs/en/*`，文档内提及的版本号最高到 v2.1.319（2026 年末世代）。
- OpenAI Codex 官方页：CLI 产品页（含官方 TUI 界面 ASCII 示意图）。`developers.openai.com/codex/cli`。
- Cursor 官方文档：Agent overview、Agent Review、Agent Security；官方帮助页 Available Models。`cursor.com/docs/*`、`cursor.com/help/*`。
- GitHub Copilot 官方文档：Copilot CLI 使用页（GitHub Docs）、VS Code Chat 官方文档、VS Code 官方 Approvals 页。`docs.github.com`、`code.visualstudio.com`。
- Gemini CLI 官方文档站与 GitHub README：commands、model、plan-mode、README。`geminicli.com/docs`、`github.com/google-gemini/gemini-cli`。
- Zed 官方文档：Agent Panel、Tool Permissions。`zed.dev/docs/ai/*`。
- Warp 官方文档：Agent Mode、Interacting with agents、Profiles & Permissions。`docs.warp.dev/agents/*`。
- Cline 官方文档：Getting started（IDE 面板操作全流程）、Auto Approve & YOLO Mode。`docs.cline.bot`。
- Windsurf 官方文档：Cascade 页。`docs.windsurf.com/windsurf/cascade`（注意：Windsurf 被 Cognition 收购后文档已改写为 "Devin Desktop" 语境，Cascade 被标注为 legacy，本文以其既有形态为准）。
- Aider 官方文档：Usage。`aider.chat/docs/usage.html`。

二手来源（已标注）：Cursor 设置页快捷键（HotKeyLab）、Cursor 设置类目（Cursor 官方论坛帖子）、Cursor 3.x Agents Window（Hussam Ahmed 博客）、Cline v3.35 auto-approve 默认开启（Cline 官方 blog）、Roo Code 模式体系（clawpedia 对比文）、Gemini CLI 初始提示框（InfoWorld 实测）、Codex 多 surface 划分（agents.4geeks 等聚合页）。

**局限（诚实声明）**：
1. 本次取证以**文字文档**为主。官方文档中的截图无法通过文本抓取核对像素级细节；凡涉及"按钮颜色/图标样式/具体像素布局"的描述，一律标 `[推断]` 或写"未能确认"。
2. 没有实机运行这些产品（时间与环境约束）。"默认折叠几行"这类细节以文档文字为准，文档没写的不猜。
3. 这些产品迭代极快（Codex CLI 曾接近每日两版），文中版本锚点以抓取日 2026-11-21 为准。
4. Claude Code 的 Claude.ai 网页版/桌面版 chat 形态、Codex Cloud 的网页任务列表只做了二手确认，标注在相应小节。
5. Gemini CLI 的特殊情况：2026-06 起个人/免费用户被引导迁移到 Antigravity CLI，gemini 本体转为面向企业 Code Assist 客户（见官方 README 置顶声明）。其界面形态仍作为参考样本保留。

## 2. 逐家形态档案

以下每节按任务要求的 8 个维度组织。"证据"列给出 URL；标注 `[推断]` 的是我的推断，"未能确认"即文档与二手来源都无法支撑结论。

### 2.1 Claude Code（CLI/TUI，v2.1.x 世代，2026 年末）

证据：<https://code.claude.com/docs/en/interactive-mode>、<https://code.claude.com/docs/en/permissions>、<https://code.claude.com/docs/en/settings>、<https://code.claude.com/docs/en/statusline>

1. **主界面分区**：全终端 TUI。对话记录（transcript）占据滚动区，底部是输入框；输入框下方有内置 footer 徽标行（如 `? for shortcuts`），可配置 status line 渲染在 footer 徽标之上单独一行（statusline 文档明确："renders in its own row above the built-in footer badges"）。无侧栏。`Ctrl+O` 开 transcript viewer 看详情。
2. **模型选择器**：`/model` 斜杠命令弹出选择器；选择后保存为用户默认（写 `~/.claude/settings.json`），按 `s` 可只切当前会话不保存。另有 `--model` 启动参数与 `ANTHROPIC_MODEL` 环境变量。当前模型显示在启动 header 与 status line（可自定义）。选择器内容除模型名外的信息：未能确认（文档未列）。
3. **工具调用渲染**：默认折叠为单行摘要，官方原文举例 MCP 调用显示为一行 `Called slack 3 times`；`Ctrl+O` transcript viewer 展开全部细节，且每条助手消息带时间戳与所用模型。
4. **权限审批**：**内联**在对话流中的权限提示块——"A permission prompt shows what Claude is about to do, followed by your options"。选项含 Yes / Yes, and don't ask again / No，部分提示还有 "Yes, and switch to auto mode"；`Tab` 可在 Yes/No 上附评论。批准可按仓库+命令永久保存（写 `.claude/settings.local.json`）。权限模式档位（default / acceptEdits / plan / bypassPermissions 等）用 `Shift+Tab` 循环切换。**非模态弹窗**。
5. **设置页信息架构**：无传统设置页。入口是 `/config` 对话框的 Config 标签页（只列少量个人偏好：theme、editor mode、verbose 等，原文明确"not every settings key"）+ 四个层级的 JSON 设置文件（User / Shared project / Project local / Managed）。分类是**按作用域**，不是按功能模块。
6. **工作区/项目选择**：启动目录即工作区；`/cd` 在会话内移动工作目录，移动后从新目录读项目设置；`/add-dir` 加附加目录。进程内生效（文档明确设置热重载）。
7. **空态**：未能确认（官方文字未描述新会话空白页的排版；已知启动时有 header 显示模型与设置来源）。
8. **会话/历史管理**：`Ctrl+R` 反向搜索命令历史；transcript viewer 回看；`/btw` 开支线问答；会话可从 header/status line 区分（session_name 字段）。会话恢复（resume）在本次取证页面中未直接描述 → 未能确认（众所周知存在 `claude --resume`，但本文不给无来源断言）。

补充：Claude Code 的 VS Code 扩展与桌面应用共用同一 settings 文件体系（settings 文档明确），审批卡可选规则写入哪个文件（VS Code 官方 approvals 页提到 "In the VS Code extension the approval card lets you pick the destination file"）。

### 2.2 OpenAI Codex（CLI / IDE 扩展 / Cloud，2026 年末）

证据：<https://developers.openai.com/codex/cli>（含官方 TUI 界面示意图）、IDE 部分经官方文档镜像 <https://doc.jarvisuni.com/openai/codex/ide.html> 与聚合页 <https://agents.4geeks.com/agent/openai-codex> 二手确认

1. **主界面分区**（CLI）：官方示意图显示——顶部一个圆角信息盒（logo + `model: gpt-6.1-sol medium` + `directory: ~/code` + 建议命令列表），中间对话区，底部 `›` 输入行，最底部一行状态提示 `100% context left · ? for shortcuts`。无侧栏。
2. **模型选择器**：`/model` 斜杠命令（官方建议命令列表原文："choose what model and reasoning effort to use"——模型与推理力度合并在一个选择里）；启动信息盒常驻显示当前模型与 effort。IDE 扩展中可在面板内切模型、选 low/medium/high 推理力度（二手）。
3. **工具调用渲染**：官方页说"inspect commands and diffs as they appear"，搜索活动"stays visible in the transcript"——即命令与 diff 内联进对话流。折叠与否、单行摘要格式：未能确认。
4. **权限审批**：`/permissions` 选择"什么时候允许 Codex 编辑文件或运行命令"，并可查看当前 sandbox 与可写根。CLI 的审批策略由 `approval_policy`/`sandbox_mode` 配置决定（二手：heyuan110 深度文）。在 VS Code 托管形态下，Codex 的档位是三档预设：Default Permissions / Auto-Review / Full Access，由输入区的 permissions picker 切换（VS Code 官方 approvals 页）。TUI 内审批提示的具体排版：未能确认。
5. **设置页信息架构**：CLI 无 GUI 设置页；配置主体是 `~/.codex/config.toml` + 斜杠命令（`/status` 显示当前会话配置）。即"配置文件 + 命令内查询"。
6. **工作区/项目选择**：启动目录即工作区，header 盒常驻显示 `directory:`。会话内切换的语义：未能确认。
7. **空态**：官方示意图即空态：信息盒 + "To get started, describe a task or try one of these commands:" + 五条建议命令（`/init` `/status` `/permissions` `/model` `/review`）。**空态=品牌标识+当前配置+可点起点**，这是最完整的官方空态样本。
8. **会话/历史管理**：`codex resume` 重新打开当前仓库的近期会话，也可搜索全部本地会话（官方页）；`codex fork --last` 分叉上一会话（二手：tryvibes 命令表）。Cloud 侧在 chatgpt.com/codex 有任务列表，可浏览进行中/已完成任务并把结果拉回本地（官方页"codex cloud"段）。

### 2.3 Cursor（IDE Agent，3.x 世代，2026）

证据：<https://cursor.com/docs/agent/overview>、<https://cursor.com/docs/agent/review>、<https://cursor.com/docs/agent/security>、<https://cursor.com/help/models-and-usage/available-models>；二手：Agents Window 形态 <https://hussamahmed.com/ai/ide-agents/cursor-essentials>，设置快捷键 <https://hotkeylab.com/shortcuts/cursor/cursor-settings>

1. **主界面分区**：Agent 面板在编辑器侧栏（`Cmd/Ctrl+I`）；2026-04 的 3.0 引入独立 Agents Window，以多 agent 为中心（本地/worktree/云/SSH 并行）。输入区（composer）在面板底部。
2. **模型选择器**：在 chat/agent 面板内的模型选择器（官方帮助页原文："Open the model selector in your chat or agent panel"），`Cmd/Ctrl+/` 循环切换；默认档是 Auto。`[推断]` 选择器在 composer 上沿（历代截图与文档一致，本次未逐字取证位置）。
3. **工具调用渲染**：工具调用在对话流中可见；改动以 diff 视图实时呈现（"The diff view shows changes as they happen"）；每次大改前自动创建 Checkpoint，checkpoint 以时间线形式出现在对话中可点击回滚。
4. **权限审批**：终端命令默认需要批准；文件编辑默认**不需要**批准（直接写盘，靠版本控制回滚），但配置文件编辑需要批准；MCP 连接与每次 MCP 调用都要批准。批准形态为对话内内联（官方 review 页有 Stop 按钮与快捷键）。后台免审策略叫 Run Modes（allowlist → Auto-review 分类器）。
5. **设置页信息架构**：Cursor Settings（`Cmd/Ctrl+Shift+J`），含 General / Models / Rules 等页签（二手：论坛与快捷键站；完整类目清单未能逐一确认）。
6. **工作区/项目选择**：VS Code 的文件夹/多根工作区语义；3.x 支持 worktree 隔离并行 agent。
7. **空态**：未能确认。
8. **会话/历史管理**：`Cmd/Ctrl+K` 命令面板跨会话搜索历史（本地索引）；`/side` 或面板顶部 `+` 开旁支会话；运行中 `Enter` 排队、`Cmd/Ctrl+Enter` 立即插话（steer）。

### 2.4 GitHub Copilot（CLI + VS Code Chat，2026）

证据：CLI <https://docs.github.com/en/copilot/how-tos/use-copilot-agents/use-copilot-cli>；VS Code Chat <https://code.visualstudio.com/docs/copilot/chat/copilot-chat>；审批 <https://code.visualstudio.com/docs/agents/run/approvals>

**CLI 部分**：
1. **主界面分区**：终端 TUI；启动先弹**目录信任确认**（Yes / Yes 并记住 / No=Esc 退出）。
2. **模型选择器**：`/model`（或 `/models`）命令；`--model` 启动参数；默认 Auto（自动路由，官方 changelog 2026-04 GA）。
3. **工具调用渲染**：`Ctrl+T` 切换模型思考过程的显示/折叠；工具调用细节形态未能确认。
4. **权限审批**：内联权限提示，三档选项——`Yes`（仅本次）/ `Yes, and approve TOOL for the rest of the running session`（本会话同类免问）/ `No, and tell Copilot what to do differently (Esc)`（拒绝并可附修正意见）。档位：`/permissions assisted`（模型代审）/ `allow-all` / `yolo`；`Shift+Tab` 进出 plan mode。
5. **设置页信息架构**：`/settings` 打开交互式设置编辑器（可搜索、可改、`Ctrl+R` 恢复默认），多数改动即时生效；也可用 `/settings KEY VALUE` 直改。
6. **工作区/项目选择**：`/cwd`、`/cd` 会话内切目录；`/add-dir` 加信任目录；启动时按目录做信任判定。进程内生效。
7. **空态**：未能确认。
8. **会话/历史管理**：`copilot --continue` 恢复最近一次，`--resume` / `/resume` 选择恢复；`/usage` `/context` `/compact` 管理上下文。

**VS Code Chat 部分**：
1. **主界面分区**：Chat view（侧栏）、chat editor 标签页、Agents window 三种承载；会话控制件集中在**聊天输入区**：Session Target / Agent / Language model / Permissions 四个选择器（官方原文）。
2. **模型选择器**：输入区的 Language model 下拉。
3. **工具调用渲染**：默认 **Compact 视图**——运行中预览工具调用、完成后折叠成组（如 "Completed N steps"）；View Mode 可切 Verbose（全展开）/ Conversation（推理与工具调用折叠成区）。渐进披露是官方默认。
4. **权限审批**：内联 approval 提示，按钮 Allow Once / Skip，另有作用域选项 In this Session / Always Allow（跨会话记住）；终端命令支持前缀规则表（`chat.tools.terminal.autoApprove`）。会话级权限档位（Manual / Assisted / Allow all）在输入区的 permissions picker。还有 `Chat: Manage Tool Approval` 命令集中管理已保存的批准。
5. **设置页信息架构**：VS Code 设置编辑器 + `chat.*` 设置键（用户语义命名），非实现模块命名。
6. **工作区/项目选择**：跟随 VS Code 工作区；会话可绑定 worktree。
7. **空态**：未能确认（文档文字未描述空白态布局）。
8. **会话/历史管理**：多会话并行与切换（"run multiple sessions in parallel and switch between them"）；发送按钮在运行中变成下拉：Add to Queue / Steer with Message / Stop and Send。

### 2.5 Gemini CLI（2026 年世代；个人版已迁移 Antigravity CLI）

证据：<https://geminicli.com/docs/cli/commands.html>（官方文档站）、<https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/model.md>、<https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/plan-mode.md>、README；初始提示框二手：<https://www.infoworld.com/article/4025916/ai-coding-at-the-command-line-with-gemini-cli.html>

1. **主界面分区**：终端 TUI；底部 footer 有状态指示（如 vim 模式的 `[NORMAL]`/`[INSERT]` 显示在 footer）。shell 模式有不同配色与 "Shell Mode Indicator"。
2. **模型选择器**：`/model` 命令弹选择对话框（含推荐的 Auto 档）；`-m` 启动参数。官方提醒 `/model` 不影响子代理用模。
3. **工具调用渲染**：工具调用以消息形式显示（`@` 命令会显示 `read_many_files` 工具调用消息及处理路径）；`Ctrl+T` 切换工具描述的显示/隐藏。更细的折叠形态：未能确认。
4. **权限审批**：审批模式三档循环 Default → Auto-Edit → Plan，`Shift+Tab` 循环；`--yolo` 全免审只能命令行开启。逐次审批提示的具体排版：未能确认（本次未取到官方描述）。
5. **设置页信息架构**：`/settings` 打开设置编辑器（可浏览/搜索/修改，部分即时生效部分需重启），等价于编辑 `.gemini/settings.json`。
6. **工作区/项目选择**：`/directory add`/`show` 管理多目录工作区；`--include-directories` 启动参数。沙箱受限时禁加目录。
7. **空态**：启动显示一个 "Basics" 提示框（教 `@` 加上下文、`!` 进 shell、`/clear` 等，InfoWorld 实测截图转述，二手）。
8. **会话/历史管理**：`/chat save <tag>` / `resume` / `list` / `delete` 手动管理会话检查点；`/restore` 回滚工具改动（需开启 checkpointing）。

### 2.6 Zed（Agent Panel，2026）

证据：<https://zed.dev/docs/ai/agent-panel>、<https://zed.dev/docs/ai/tool-permissions>

1. **主界面分区**：Agent Panel 是编辑器内的面板（状态栏 ✨ 图标或命令面板打开）；底部是 message editor；另有 Threads Sidebar（`Ctrl+Alt+J`）按项目分组列全部线程。
2. **模型选择器**：**在 message editor 上**的模型选择器（点击或 `Ctrl+Alt+/`）；同一模型可由多个 provider 提供，选择器里用 **provider logo 区分**（官方明确提醒"选对 provider"）；可收藏模型（星标）并用 `Alt+L` 在收藏间循环。token 用量显示在 profile selector 附近（即输入区旁）。
3. **工具调用渲染**：响应流式到达时带"正在使用哪些工具"的指示器（indicators）；折叠细节未能确认。改动汇总在输入区上方的手风琴条（改了哪些文件/多少行），`Ctrl+Shift+R` 开 multi-buffer 评审视图，可逐 hunk 接受/拒绝。
4. **权限审批**：Tool Permissions 体系——`default: confirm` + 每工具 `always_allow`/`always_deny` 规则（支持按域名/模式匹配，官方给了 fetch 按域名的完整 JSON 例子）。逐次审批提示的具体 UI 排版：未能确认（文档聚焦配置而非弹层形态）。
5. **设置页信息架构**：Settings Editor UI + `settings.json` 双轨；AI 相关在 Settings → AI 下（MCP Servers 等，二手：fast.io）。`agent: open settings` 直达。
6. **工作区/项目选择**：线程按项目分组；title bar 有 worktree 选择器可把 agent 隔离进新 worktree。
7. **空态**：空态左侧有 agent selector 按钮（官方原文："the agent selector button on the left (in the empty state)"），用于选 Zed Agent 或外部 agent 开新线程。空态即**选 agent 的入口**。
8. **会话/历史管理**：Threads Sidebar 切换、归档（hover 出归档图标或 `Shift+Backspace`）；Thread History 跨项目按时间排列、可恢复；`Ctrl+Tab` 在最近线程间循环；消息可排队，排队消息可标 "Steer" 在下一工具步插入。

### 2.7 Warp（Agent Mode，2026-11）

证据：<https://docs.warp.dev/agents/agent-mode>、<https://docs.warp.dev/agents/local-agents/interacting-with-agents/>、<https://docs.warp.dev/agents/capabilities/agent-profiles-permissions/>

1. **主界面分区**：窗口左侧 **Conversation Panel** 浏览/切换全部 agent 会话（官方原文"on the left side of the window"）；主区是终端 block 流 + agent 会话视图；输入是 universal input（shell 与自然语言同一输入框，本地分类器自动判别）。
2. **模型选择器**：会话视图中有 model controls（官方："shows model controls, attachments, and conversation history"——二手转述 aiche.app，原文页未逐字给位置）；Agent Profile 里设 base model（Settings > Agents > Profiles）。`[推断]` 输入区附近。
3. **工具调用渲染**：命令以 block 形式进入终端流（Warp 的 block 模型）；细粒度折叠形态未能确认。思考中在 "Warping" 指示器下方显示 agent tips（可关）。
4. **权限审批**：官方口径"The agent asks before it runs commands, edits files, or calls MCP servers"——动作前逐一询问；Profiles > Permissions 按动作类型设自治度（apply diffs / read files / create plans / execute commands / 交互运行中命令 / 追问澄清），并可配命令 allowlist/denylist、"Run until completion"等。逐次提示的排版：未能确认。
5. **设置页信息架构**：GUI 设置应用，路径如 Settings > Agents > Warp Agent / Profiles——**按用户目标（Agents）组织**，下设 profile 管理自治与权限。
6. **工作区/项目选择**：会话绑定终端 session；多会话可分布到不同窗口/标签/窗格。目录切换即终端 cwd 语义。
7. **空态**：未能确认。
8. **会话/历史管理**：Conversations Menu（`⌘+Y` / `Ctrl+Shift+Y`）查看历史与新建；prompt queueing 支持排队；自动话题分割（检测到换话题建议开新会话）；上下文用量指示条（<20% 不显示，接近上限变红，超限自动摘要）+ 按段分解（System Prompt / Tool Definitions / History / Latest Input / Images / Other）。

### 2.8 Cline / Roo Code（VS Code 扩展，2025 末–2026）

证据：<https://docs.cline.bot/getting-started/getting-started-new-coders>（官方新手流程，逐步描述 UI）、<https://docs.cline.bot/features/auto-approve>；二手：v3.35 auto-approve 变更 <https://cline.bot/blog/cline-v3-35>、Roo Code 模式体系 <https://clawpedia.io/article/cline-roo-code-open-source-coding-agents-vs-code>

1. **主界面分区**：VS Code 侧栏 webview 面板（Activity Bar 机器人图标，可拖到右侧栏）；官方新手文档描述面板构成：**底部文本输入框 + 上方聊天区 + 面板右上角设置齿轮**。可 `Cline: Open In New Tab` 开成整页。
2. **模型选择器**：BYOK 多 provider；面板内有 model picker（v3.35 changelog 提到 "Model picker favorites ordering"，官方 blog）；具体位置（输入区上沿/顶部）未能逐字确认。`[推断]` 在输入区附近。
3. **工具调用渲染**：提议的文件改动以对话内区块呈现——文件路径 + 代码、新增行绿色高亮；后续迭代显示红/绿 diff（官方新手文档逐步描述）。
4. **权限审批**：**对话流内联**——提议改动正下方出现 Approve（✓）/ Reject（✕）两个按钮（官方原文"Directly below the proposed change"）。Auto-Approve 按类别勾选（读项目文件/读所有文件/改项目文件/改所有文件/安全命令/全部命令/浏览器/MCP/通知），有基座开关+扩展项的层级关系；YOLO Mode 在 Settings > Features 一个勾选框，官方配了大段危险性警告。v3.35 起 auto-approve 改为默认开启（官方 blog）。
5. **设置页信息架构**：设置齿轮进设置，含 Features 等页（YOLO 在 Features）；provider/模型配置是首启流程的核心。类目按功能（Features 等），非用户目标语言 `[推断]`。
6. **工作区/项目选择**：跟随 VS Code 打开的文件夹（官方强调"Always open a folder before starting a task"）。
7. **空态**：面板初始=输入框+空聊天区+齿轮；未配置模型时先走 provider 设置流程。更细的空态文案未能确认。
8. **会话/历史管理**：`/newtask` 开新任务；checkpoint 自动保存，每个改动步旁有 Compare / Restore 按钮，Restore 三选（任务+工作区 / 仅任务 / 仅工作区）。任务历史存于扩展 globalStorage（二手：deja-vu issue）。Roo Code（fork）增加 Code/Architect/Ask/Debug 模式与按模式的权限和模型。

### 2.9 Windsurf（Cascade，现归属 Devin Desktop 文档体系）

证据：<https://docs.windsurf.com/windsurf/cascade>（现页面已改写为 Devin Desktop 语境，Cascade 标注 legacy；形态描述以页面保留内容为准）

1. **主界面分区**：Cascade 面板（编辑器侧栏）；多个并行 Cascade 用面板**左上角下拉**切换。
2. **模型选择器**：**对话输入框下方**的选择菜单（官方原文："Select your desired model from the selection menu below the Cascade conversation input box"）。
3. **工具调用渲染**：工具调用带上下文动作（如 lint 自动修复的工具调用上有 `Auto-fix` 可点 disable）；对话内建 Todo list 追踪长任务。折叠细节未能确认。
4. **权限审批**：检测到需安装的工具时"press Accept"（官方）；更系统的权限档位描述未能确认（文档转向 Devin 后此部分稀薄）。
5. **设置页信息架构**：`Customizations` 图标（Cascade 面板右上角滑出菜单）管理 Workflows 等；settings.json 键（如 `devin.autoContinue`）。
6. **工作区/项目选择**：输入框右下角切 "Worktree" 模式（只能在会话开始时切，会话不能中途搬 worktree）；worktree 存在 `~/.windsurf/worktrees/<repo>`，有 Merge 按钮合回主工作区。
7. **空态**：未能确认。
8. **会话/历史管理**：面板左上角下拉在多个 Cascade 间切换；hover 历史 prompt 出现 revert 箭头可回滚到该步（不可逆）；`@`-mention 可引用旧会话。

### 2.10 Aider（终端 REPL）

证据：<https://aider.chat/docs/usage.html>

1. **主界面分区**：纯终端 REPL，无任何面板。启动 banner 显示版本、`Models: gpt-4o with diff edit format, weak model ...`、git repo 信息、repo-map token 数。
2. **模型选择器**：`--model` 启动参数 + 会话内 `/model` 命令切换。
3. **工具调用渲染**：改动以 diff 展示；无"工具调用"折叠概念（无工具循环 UI 层）。
4. **权限审批**：编辑直接落盘并自动 git commit，用 `/undo` 回滚——**用版本控制代替审批**，这是 Aider 与所有上述产品的根本分歧。运行建议命令前的确认细节：未能确认（usage 页未描述）。
5. **设置页信息架构**：无设置页；CLI 参数 + 配置文件 + `/help` 问答式帮助。
6. **工作区/项目选择**：启动目录+命令行指定的文件集；`/add` 会话内加文件。
7. **空态**：启动 banner + `>` 提示符（见官方 usage 页示例）。
8. **会话/历史管理**：依赖 git 历史（每次改动一个 commit）；无会话列表 UI。

## 3. 横向对比表

空白 = 未能确认，不编。

| 维度 | Claude Code | Codex | Cursor | Copilot CLI | VS Code Chat | Gemini CLI | Zed | Warp | Cline | Aider |
|---|---|---|---|---|---|---|---|---|---|---|
| 主界面分区 | TUI：transcript+底输入框+状态行/footer | TUI：顶部信息盒+对话+底输入行+状态行 | 侧栏 Agent 面板/Agents Window | TUI | 侧栏 Chat view/编辑器标签/Agents 窗 | TUI | 编辑器内面板+Threads 侧栏 | 左侧会话面板+终端 block 流 | VS Code 侧栏面板 | 纯终端 REPL |
| 模型选择器位置 | `/model` 命令弹窗；状态行显示 | `/model` 命令；启动盒显示 | 面板内选择器（推断在 composer 上沿） | `/model` 命令 | 输入区下拉 | `/model` 命令弹窗 | message editor 上（含 provider 区分） | 会话视图 model controls（推断近输入区） | 面板内 picker（推断近输入区） | `/model` 命令 |
| 选择器显示信息 | 模型名（+effort 相关设置） | 模型+推理力度 | 模型名+Auto 档 | 模型名+Auto 档 | 模型名+Thinking Effort 子菜单 | 模型名+Auto 档 | 模型名+provider logo+收藏 | base model 在 profile | 模型名+收藏 | 模型名+edit format |
| 工具调用渲染 | 默认单行折叠；Ctrl+O 全展开 | 命令/diff 内联对话流（细节未确认） | 内联+实时 diff+checkpoint 时间线 | Ctrl+T 切思考显示（细节未确认） | Compact 默认折叠成组；三档视图 | 工具消息+Ctrl+T 切描述 | 工具指示器；改动汇总手风琴条 | block 流（细节未确认） | 文件路径+代码块，绿/红 diff | diff 直出 |
| 权限审批呈现 | 对话流内联，Yes/Yes不再问/No+Tab评论 | `/permissions` 设档；逐次排版未确认 | 内联批准；命令默认要批、文件编辑默认不要 | 内联三选（仅本次/本会话免问/拒绝+意见） | 内联 Allow Once/Skip+作用域（会话/永远） | 档位循环；逐次排版未确认 | 逐工具 confirm/allow/deny 规则（弹层未确认） | 动作前询问+按动作类型自治档 | 改动正下方 Approve/Reject | 无审批，git commit+/undo |
| 始终允许选项 | 有（按仓库+命令永久存盘） | 有（档位预设） | 有（Run Modes allowlist） | 有（本会话） | 有（In this Session/Always Allow） | 有（yolo 仅 CLI 启动） | 有（always_allow 规则） | 有（命令 allowlist） | 有（auto-approve 分类+YOLO） | 不适用 |
| 设置页 IA | /config 少量偏好+按作用域的 JSON 文件 | config.toml+/status | Cursor Settings（General/Models/Rules…，二手） | /settings 交互编辑器 | VS Code 设置+chat.* 键（用户语义） | /settings 编辑器+JSON | Settings Editor+JSON（Settings>AI） | GUI：Settings>Agents>…（用户目标） | 齿轮设置（Features 等功能向） | 无 |
| 工作区选择/切换 | /cd 会话内切换，进程内生效 | 启动目录；切换语义未确认 | VS Code 文件夹+worktree | /cwd、/add-dir 进程内生效 | 跟随工作区；可绑 worktree | /directory add 多目录 | 按项目分组+worktree 选择器 | 绑定终端 session | 跟随打开文件夹 | 启动目录+/add |
| 空态 | 未确认（有启动 header） | 信息盒+5 条建议命令 | 未确认 | 目录信任确认先行 | 未确认 | Basics 提示框（二手） | 空态左侧 agent 选择器 | 未确认 | 输入框+空聊天区 | banner+提示符 |
| 会话/历史管理 | Ctrl+R 历史；恢复未确认 | codex resume+搜索全部本地会话 | Cmd/Ctrl+K 跨会话搜索；/side 旁支 | --continue/--resume | 多会话并行切换 | /chat save/resume/list/delete | Threads 侧栏+归档+历史 | 左侧会话面板+会话菜单 | /newtask+checkpoint 恢复 | git 历史 |

## 4. 共识骨架（多数成熟产品一致的部分）

这些是"不该擅自另搞一套"的部分。每条都可按产品逐一判定。

1. **输入区（composer）恒在对话流底部，是全部会话控制的锚点。** 10 家里 10 家如此（CLI 的底输入行与 GUI 的底部输入框同构）。会话级控制件向输入区聚拢：VS Code Chat 把 Session Target/Agent/模型/权限四个选择器全部放在输入区；Zed 把模型选择器放在 message editor 上；Windsurf 把模型选择器放在输入框正下方；CLI 阵营用斜杠命令（从输入框键入）承担同一职责。
2. **模型选择器是高频常驻控制，不埋进设置页。** GUI 产品全部放在输入区上/紧邻位置（VS Code Chat、Zed、Windsurf 明确；Cursor/Cline/Warp 推断同构）；CLI 产品是 `/model` + 启动区/状态行常驻显示当前模型。没有任何一家把"换模型"只留在设置页。
3. **工具调用默认折叠为低噪声摘要，详情渐进披露。** Claude Code 默认单行折叠、Ctrl+O 才展开；VS Code Chat 默认 Compact（完成后折叠成 "Completed N steps" 组）；Zed 是指示器+改动汇总条；Cline 是路径+代码块。默认态都不是全文输出。
4. **权限审批是对话流内联块，紧跟被审批的动作，不是独立模态弹窗。** Claude Code、Copilot CLI、VS Code Chat、Cline 四家官方文档明确为内联；没有任何一家用"窗口居中的模态对话框"做逐次审批。
5. **审批选项三级起步：仅本次 / 更大作用域免问 / 拒绝。** Claude Code（Yes / Yes 不再问并永久存规则 / No）、Copilot CLI（Yes / 本会话免问 / No+修正意见）、VS Code Chat（Allow Once / In this Session / Always Allow / Skip）几乎同构；拒绝时附言（Tab 评论、"tell Copilot what to do differently"）在两家里都出现。全局档（plan/auto/yolo 类）另由输入区档位或快捷键（Shift+Tab 循环出现在 Claude Code、Gemini CLI、Copilot CLI 三家）切换。
6. **当前上下文余量/状态在对话界面内可见。** Codex 底行 `100% context left`、Warp 用量条+按段分解、Zed 输入区旁 token 用量、Claude Code 状态行、Copilot CLI `/context`。位置各异，但"不用开设置就能看到"是一致的。
7. **空态承担教学与起点职能。** Codex（信息盒+建议命令）、Gemini CLI（Basics 提示框）、Zed（空态 agent 选择器）——空白页不是空白，而是"从哪开始"的入口。
8. **会话=可恢复的一等公民。** resume/恢复机制 CLI 与 GUI 全都有；2026 年的新共识是多会话并行+会话列表面板化（Zed Threads Sidebar、Warp Conversation Panel、Cursor Agents Window、VS Code 多会话、Codex cloud 任务列表）。
9. **设置按"作用域"或"用户目标"组织，而不是按实现模块。** Claude Code 按 User/Project/Managed 作用域；VS Code 用 `chat.*` 用户语义键；Warp 用 Settings > Agents 目标树。把内部模块名（协议、引擎、provider 实现）直接外露的，在头部产品中找不到。
10. **运行中可输入：排队与插话是标配。** Cursor（Enter 排队/Cmd+Enter 插话）、VS Code（Send 下拉三选）、Warp（prompt queueing）、Zed（排队+Steer 标记）、Copilot CLI（Esc 停止）。

## 5. 分化点（各家明显不一致处 = 我们的选择空间）

1. **文件编辑默认要不要逐次审批。** Cursor 默认不批（直接写盘+checkpoint 回滚）；Cline 默认每步批（v3.35 起改为 auto-approve 默认开）；Claude Code 写文件默认批一次、会话内记住。代价：默认免审=流畅但信任门槛高（要靠 checkpoint/git 兜底）；默认逐批=安全感强但打断密集（Cline 因此被诟病"十步任务十次决策"）。我们有两档授权键（confirm/always），这条已经覆盖。
2. **权限档位的组织方式。** 四派：①模式循环（Claude Code/Gemini/Copilot CLI 的 Shift+Tab：default→acceptEdits→plan→…）；②会话级档位预设（VS Code 的 Manual/Assisted/Allow all；Codex in VS Code 的 Default/Auto-Review/Full Access）；③按动作类别勾选（Cline auto-approve、Warp profile permissions）；④规则表（Zed tool_permissions、VS Code 终端前缀规则）。代价：模式循环最省界面但档位语义要教育；分类勾选最直观但设置项多；规则表最强但最工程化。
3. **模型选择器的信息粒度。** 只给模型名（多数）vs 模型+推理力度合并选择（Codex）vs 模型×provider 两级并显示 provider 标识（Zed）vs Auto 自动路由当头牌（Copilot、Cursor、Gemini 都把 Auto 做成推荐默认）。代价：信息多=选择成本高；Auto 优先=用户丧失确定感（Cursor 论坛有 Auto 被覆盖的投诉帖）。
4. **会话切换语义：进程内即时切换（全部 GUI 产品 + CLI 的 resume）vs 我们的"重启生效"。** 这是分化点也是我们的短板（见 §6 建议 7）。
5. **终端原生 vs 对话卡片。** CLI 五家（Claude Code/Codex/Copilot CLI/Gemini/Aider）用终端美学；GUI 五家（Cursor/VS Code/Cline/Zed/Warp）全部用卡片化对话流。我们是 GUI，没有争议，但值得记录：GUI 阵营没有一家把 transcript 做成等宽终端样式。
6. **审批时能否附言。** Claude Code（Tab 评论）与 Copilot CLI（拒绝时给修正意见）有；Cline/VS Code 基础审批无。代价：附言把"拒绝"变成 steering 输入，体验好但表单复杂化。
7. **Aider 的孤例：用 git commit 代替审批 UI。** 证明了"零审批+版本控制兜底"是一种可成立的最小形态，但它是唯一一家，且面向全自动驾驶场景——不构成共识。

## 6. 对我们方案的具体修订建议

现状基线：`docs/UI-BEAUTY-PLAN-2026-11-21.md` 与 11-20 裁决（顶栏三选择器=工作区/模型/权限；输入区只剩附件/正文/发送-停止；审批卡在输入区正上方与 composer 同宽；设置四类=模型/对话偏好/记忆/高级；工具行默认折叠；空态=扇贝线+角色帧+H1+建议×3；侧栏会话列表）。

| # | 现状 | 建议 | 依据 | 风险 |
|---|---|---|---|---|
| 1 | 顶栏模型选择器，规划为"连接·模型两级"菜单（方案 5.6） | **保持顶栏位置，两级菜单照做，并在菜单项里区分同名模型的连接来源** | Zed 在选择器里用 provider logo 区分同名模型并明确提醒选错 provider 的后果（zed.dev/docs/ai/agent-panel）；Codex 把模型+推理力度合并进一个选择（developers.openai.com/codex/cli） | 两级菜单多一次点击；缓解=记住上次选择+常用置顶（Zed 的收藏星标思路） |
| 2 | 审批卡在输入区正上方、与 composer 同宽、零模态 | **保持，不动摇**；按钮层级=允许主按钮/拒绝次按钮保持位置绝对稳定 | 内联审批是 Claude Code、Copilot CLI、VS Code Chat、Cline 四家官方文档明确的一致形态（§4-4） | 长命令/大 diff 在卡内放不下 → 靠"查看改动"默认收起（方案已有） |
| 3 | 审批只有 允许/拒绝 两选（现状方案未提第三选） | **加第三档作用域选项："本会话内同类不再问"**（与现有 exec/write trust 键的档位语义对齐，不落永久盘）；拒绝侧可考虑附言 | Claude Code "Yes, and don't ask again"（按仓库+命令永久）与 Tab 附言；Copilot CLI 三选含"本会话免问"与拒绝附言；VS Code "In this Session / Always Allow" | 我们的授权写盘纪律（CAS 单写者、先落盘后生效）决定"本会话"档只能是内存态，语义要在文案里写死 |
| 4 | 运行中输入：harness_lane 有插话钩子，但交互语义未定稿 | **定稿键盘语义：运行中 Enter=排队、显式动作（双击 Enter 或按钮）=插话；发送键运行中变停止** | Cursor（Enter 排队/Cmd+Enter 立即）、VS Code（Send 下拉：Queue/Steer/Stop and Send）、Zed（排队+Steer 标记）三家同构 | 插话仲裁已有 steering 裁决约束（AGENTS.md K6A），UI 只许挂到既有仲裁口，不要新造 |
| 5 | 状态行有事实区（status_facts），但 tooltip 白名单禁止路径/用量进模型 tooltip（方案 5.1） | **tooltip 保持克制；把"上下文余量/本轮用量"作为状态行的一个可选段（有数据才显示，无数据不占位）** | Codex 底行 `100% context left`、Warp 用量条（<20% 不显示——"没信息量就不显示"的先例）、Zed 输入区旁 token 用量、Claude Code 状态行 | 数据源不准会比没有更糟；学 Warp 的阈值显示策略 |
| 6 | 空态=扇贝线+64px 角色帧+H1+建议×3 | **骨架保持；建议项学习 Codex 空态的"起点命令"性质（可点、直接产出首轮动作），不要做成静态文案** | Codex 空态=配置信息盒+五条可执行建议命令（/init 等）；Gemini CLI 空态=Basics 教学框 | 建议质量差会掉价；建议项必须是真实可达动作 |
| 7 | 工作区切换：保存后"重启后生效"（方案 5.4 如实提示） | **短期保留如实提示；长期把"会话内生效"登记进 BACKLOG 作为行业对齐项** | 全部 GUI 产品会话/工作区切换进程内即时生效；Claude Code `/cd` 进程内生效并重读项目设置；Copilot CLI `/cwd` 同样 | 我们的执行器是进程级装配（AGENTS.md 明示），改语义=动执行根，非 UI 批次能覆盖；只能登记不许顺手改 |
| 8 | 侧栏会话列表（×/··· 常显已裁决） | **保持侧栏列表；补一条：会话行显示相对时间与标题截断（W66 已有），恢复=点击即切，不做二次确认** | Zed Threads Sidebar（hover 归档/点击切换）、Warp Conversation Panel、VS Code 多会话切换——"点击即恢复"是通例 | 切换时清空页面再渲染的竞态（harness history paging 已有守卫），UI 不要引入新时序 |
| 9 | 权限档位：顶栏权限按钮+Alt+M | **档位命名向行业词表靠拢（如 询问/自动编辑/计划/全权 对应 default/acceptEdits/plan/bypass 语义），不发明新术语** | Claude Code/Gemini/Copilot CLI 的档位族语义趋同；VS Code 把 Claude/Codex 的档位统一映射成自己的三档（证明档位语义已跨产品收敛） | 我们的授权键语义（exec trust / write trust 两个独立键）比单档位复杂，命名映射要小心别把两键压成一键 |
| 10 | 设置四类=模型/对话偏好/记忆/高级（11-20 裁决） | **保持；联网搜索等功能开关按用户目标归位（方案 5.5 已做）** | Claude Code 按作用域、VS Code 按用户语义键、Warp 按目标树（Settings>Agents）——没有头部产品按实现模块分类（§4-9） | 无新风险；守卫是防回潮（"能力与工具"这类实现名不要再长出来） |
| 11 | 失败块=FAIL_BG+原因+重试/查看细节 | **补"重试"与"停止/改一改再发"的语义区分**（重试=原样再来；改一改=带补充进下一轮） | VS Code "Stop and Send" vs "Steer" 的区分；Copilot CLI 拒绝时"tell Copilot what to do differently" | 措辞与终态码纪律绑定（"没人判过"≠"判了没过"），新按钮文案要走 terminal_report 既有映射 |
| 12 | 视觉层：瓷白卡片对话流，不学终端底/等宽正文（方案已明确） | **保持，并把它写成共识结论而非风格偏好**：GUI 阵营五家无一家用终端美学 | Cursor/VS Code/Cline/Zed/Warp 全部卡片化对话流（§5-5） | 无 |

我认为最重要的三条是 **#3（审批加"本会话免问"作用域）、#1（两级模型菜单+来源区分）、#5（上下文余量进状态行）**：前两条直接决定日常交互的打断频率与选择效率，且都有多家官方文档背书；第三条是"运行态可读"的具体落点。

## 7. 未能确认清单（诚实列出）

1. Claude Code 新会话空态的完整排版（官方文字未描述；仅有启动 header 的间接证据）。
2. Codex TUI 工具调用的折叠/摘要具体形态（官方页只说命令与 diff 内联出现）。
3. Cursor 空态布局、设置页完整类目清单（二手来源只覆盖部分页签）。
4. VS Code Chat 空态布局。
5. Gemini CLI / Zed / Warp 逐次权限审批提示的具体 UI 排版（文档都聚焦档位与规则配置，未描述弹层本身）。
6. Windsurf（Cascade）的权限审批体系细节（官方文档转向 Devin 后此部分稀薄，且 Cascade 已是 legacy 形态，参考价值随时间衰减）。
7. Aider 运行建议命令前的确认行为。
8. Claude Code 会话 resume 的官方文档描述（本次取证页面未覆盖；众所周知存在但未取到来源，故不在正文断言）。
9. 所有产品的像素级视觉细节（截图无法通过文本抓取核对）——本报告的结论都在交互骨架层，视觉层结论（§5-5）只到"卡片 vs 终端"粒度。

---

*入场登记提醒：按 `docs/INDEX.md` 规则，本文档入场需在索引登记并互链（本次任务约束为"只写这一个文件"，登记动作留待合并时执行）。*
