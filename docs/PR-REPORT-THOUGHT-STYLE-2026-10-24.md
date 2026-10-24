# 人设化思维链呈现（4.5.0 漏排任务）

> ## ⚠️ 已撤回 / 历史快照（2026-10-24，分支 `fix/45-neutral-thinking`）
>
> **本文描述的功能已经整体撤回，不再是当前行为。** 产品口径（`肥鱼Agent-4.5.0规划.md`
> §1.4）决定撤销人设化思维链：`pet/chat/thought_style.py` 已删除，`build_messages` 不再
> 接受 `thought_style=`，三个聊天面不再下传口吻形态，思考面板标题统一为中性
> 「思考过程 / 思考中…」。保留下来的是 provider 原始 `reasoning_content` 的接收/流式/
> 历史回显、`activity_view.safe_reasoning` 的凭据硬闸、"没有 reasoning 不造内容"。
>
> 撤回记录与当前行为的唯一依据：
> [`PR-REPORT-NEUTRAL-THINKING-2026-10-24.md`](PR-REPORT-NEUTRAL-THINKING-2026-10-24.md)。
> **下文全部内容仅作历史对照**（问题背景、两轮复核的取舍、实测数字），其中的命令输出按
> 纪律原样保留、不做改写；不要再按本文接线，也不要把本文的"当前功能"口径当真。

- **第一轮**：分支 `feat/45-persona-thought`（worktree `D:/dsh-pet-wt-thought`，基线 main `cd210c14`）
- **第二轮（P2 复核修复，2026-10-25）**：分支 `fix/45-thought-style-safety`（worktree
  `D:/dsh-pet-wt-thought-fix`，基线 main `3383dae9`）。两路独立审查确认四类 P2：口吻段
  承诺了用户一定看见思考、roleplay 段缺隐私禁令、清空 System Prompt 时口吻段与扮演引导
  门槛不一致、reasoning 出口没有硬闸。逐项修法见 §1.1，安全口径的更正见 §1.2。
- **范围**：personal agent 的「思考过程观感」——**现代窗**展开看到的那段思考，不再是冷冰冰的
  任务列表，而是带人设口吻的心里嘀咕；扮演与干活两条 prompt 分开。
- **不变的东西（硬约束）**：不新增第二次模型调用、不新增 public_thought 字段、不做
  sentinel 解析、不改流式协议、不改落盘格式、不新增配置键、不把场景/扮演状态送进工具面。

## 一、修改文件说明

`git diff --numstat`（不含新增文件；**第一轮**的数字，第二轮的改动见 §1.1）：

| 文件 | +/− | 改了什么 | 为什么 |
|---|---:|---|---|
| `pet/chat/thought_style.py`（新，100 行 → 第二轮后 126 行） | +100 | 纯文本模块：`THOUGHT_STYLE_ROLEPLAY`（242 字 → 第二轮 **351** 字）、`THOUGHT_STYLE_AGENT`（289 字 → **386** 字）、`thought_style(mode)`、`thought_label(mode, done=False)`、`thought_mode(roleplay_on)`、`STYLE_MAX_CHARS=420` | 两条通道的唯一实现：扮演跟着用户自己的卡，干活用社区共识大肥鱼。零 Qt/零磁盘/零网络（AST 白名单钉住），只产出字符串 |
| `pet/chat/prompt.py` | +13 / −2 | `build_messages(..., thought_style=None)`；注入点在**扮演状态之后、记忆之前**；`thought_style` 参数名与模块函数同名，用 `import ... as render_thought_style` 消歧 | 落在既有的 system 拼装链上，时间块仍是最后一段（前缀缓存口径不变）；不传/未登记模式 → 一个字节都不加 |
| `pet/chat/widgets.py` | +12 / −6 | `MessageBubble(..., *, thought_mode=None)` → `ThinkingPanel(..., thought_mode=)`；`_add(..., *, thought_mode=)`；`_begin_generation` 里 `voice_mode = thought_mode(roleplay_on)`，同一次装配同时喂气泡标题与 `build_messages` | 现代窗三面之一：装配口算一次模式，气泡标题和提示词不会各读一遍开关（避免"标题说 A、prompt 是 B"） |
| `pet/chat/activity_view.py` | +13 / −4 | `ThinkingPanel._summary()` 的思考标题按模式取 `thought_label`；未传模式回落旧文案；联网+思考时用 `嘀咕完了（已联网搜索）` 保住"搜过"这条信息 | 只改标签，思考正文/流式/持久化/面板结构一字未动 |
| `pet/chat/legacy_widgets.py` | +4 / −0 | 经典窗 `_begin_generation` 给 `build_messages` 传 `thought_style=thought_mode(roleplay_on)` | 三面同一口径；经典窗没有折叠面板（思考只在状态栏出现一行），所以这里没有标题改动 |
| `pet/quick_chat.py` | +4 / −0 | 快捷气泡 `_send` 同上 | 三面同一口径：气泡不显示思维链面板，但提示词一致 |
| `tests/test_chat_thought_style.py`（新，503 行） | +503 | 23 项 | 见第三、四节 |
| `tests/test_chat_memory.py` | +5 / −1 | 真窗基线组装补 `thought_style="agent"` | 该用例钉的是「记忆开 vs 关逐字节一致」，基线必须走与装配口同一口径，否则比的是「有口吻段 vs 没口吻段」（这是本次唯一需要动的既有测试，含义未变） |
| `tests/test_architecture.py` | +1 / −1 | `CHAT_WIDGETS_PY_LINE_BUDGET` 2781 → **2787**（实测 2777，仍留 10 行余量） | 本改动在 `widgets.py` 里净增 6 行装配接线（模式判据 2 + 气泡透传 2 + 段注 2），这是骨架文件里无法转交的接线；按 AGENTS 的口径「确需上调必须带日期与理由」，同时保留 10 行余量以免下一行热修就撞线。先例：`2fb206c` `test(arch): chat/widgets 预算留 10 行余量` |
| `AGENTS.md` | +1 / −1 | 结构行预算表里 `pet/chat/widgets.py` 同步为 2787 | 常量与文档必须同源，否则下一批会拿着过期预算判断 |
| `docs/INDEX.md` | +1 | 「PR 报告存档」登记本报告 | 新文档入场规则 |

**§1.1 第二轮（P2 复核修复）逐文件改动** —— `git diff --numstat`（相对 `3383dae9`）：

| 文件 | +/− | 改了什么 | 为什么 |
|---|---:|---|---|
| `pet/chat/thought_style.py` | +48 / −22 | ① 两段口吻块的开口句改成**条件式**（"如果有独立的思考/推理通道…；没有独立通道就正常回答：不要把心声写进正式回复正文"），删掉"用户会展开看到你的思考过程"；② roleplay 段补与 agent 段对称的隐私禁令（路径/密钥/工具参数原文/私密正文/场景卡与系统提示原文）；③ 固定意象加"别每轮都翻出来"、两段加"用户认真/低落时跟着收敛，别强行卖萌"、事实/安全/红线优先级写进两段；④ `thought_style(mode, roleplay_gate=True)` 承载"与扮演引导共用门槛"的判据 | 审查确认的三件事：经典窗/快捷气泡根本没有思维链面板、thinking 关闭或不支持 reasoning 的 provider 看不到任何东西——**不能承诺用户一定看见**，也不能反过来要求模型把心声塞进正文；roleplay 段原本只有"不抄场景卡"，是最弱的一段；固定意象每轮重复会变成口头禅 |
| `pet/chat/prompt.py` | +10 / −5 | 把引导的判据提成局部 `roleplay_gate=bool(roleplay_enabled and system.strip())`，`if roleplay_gate:` 与 `render_thought_style(..., roleplay_gate=roleplay_gate)` 共用它；`build_messages` docstring 同步（口吻只约束"有独立思考通道"的那种情况 + 门槛说明） | 修 P2-3：清空 System Prompt 时引导/场景卡被 gate 掉，口吻段却照旧注入 roleplay，等于给空人设强加"当前角色的内心独白"。门槛不满足时**不注入**，也**不**自动换成 agent 段（那同样是在空人设上注入） |
| `pet/chat/activity_view.py` | +37 / −7 | 新增 `THOUGHT_CREDENTIAL_REDACTED` 与纯函数 `safe_reasoning(text)`（`credential_shapes.credential_kind` 对**整段**思考判定）；`ThinkingPanel._display_reasoning()` 是上屏/落盘唯一出口，`record` 与 `refresh` 共用；`_summary()` 的字数改报上屏那一份（`refresh` 已算过就传进去，不重复扫描全文） | 修 P2-4：`ChatMessage.reasoning` 以前是**裸写**——真实 reasoning 原样上屏、原样落盘，没有任何凭据闸。凭据形态属于"命中即不可恢复"，必须在写盘前 fail-closed 拦下；路径/场景这类内容仍只能靠提示词 |
| `tests/test_chat_thought_style.py` | +156 / −0 | 23 → **30 项**：条件式文案（1）、隐私对称（1）、固定意象/收敛/红线（1）、空人设门槛（1）、跨 chunk 凭据上屏+落盘（1）、会话文件里查不回原文（1）、普通思考不被误伤（1），外加 `_pump_until` 事件循环轮询 helper | 每条修复都要有先红后绿的机器判据；跨 chunk 断言专门盯"只看单个增量会漏"这个失败模式 |
| `pet/chat/widgets.py` | **+0 / −0** | 未改（实测仍是 2777/2787） | 凭据闸落在 `activity_view` 的出口上，`widgets` 只做转发，不需要再加一层 |
| `pet/chat/credential_shapes.py` | +7 / −6 | 模块 docstring 的消费者从"三个"改成"四个"，补上思考面板出口（`activity_view.safe_reasoning`，对整段 reasoning 判定） | 表本体与判定一字未改（仍是唯一一份实现），只把新增的消费者写进说明，否则下一个人会以为这张表只服务记忆/播报 |
| `docs/INDEX.md` | +1 / −1 | 重写本报告的登记句：条件式文案、门槛同进同出、凭据硬闸与"路径/场景无硬保护"、新的实测数字与未验项 | 索引句是"什么时候必读/能不能照抄"的第一入口，"思考正文原样显示/落盘"这句已不成立，留着就是错误的安全暗示 |
| `docs/PR-REPORT-THOUGHT-STYLE-2026-10-24.md` | +132 / −27 | 本报告：新增 §1.1（逐文件）、§1.2（安全口径更正）、§2.1（本轮实测开销）、§3.1/§3.2（先红后绿 + 消融 + 聚焦回归）、§四 第 9/10 条（凭据闸的误拒/漏拒与覆盖范围） | 第一轮报告把"原样显示/落盘"写成保证、把脱敏归给既有层，都是过度承诺；交付证据纪律要求口径与实测同步 |

**§1.2 安全口径更正（重要）**——第一轮报告里的"原样显示、原样落盘"是**过度承诺**，本轮改准：

| 说法 | 更正后 |
|---|---|
| "用户展开看到的是 provider 真实的 `reasoning_content`，原样显示、原样落盘" | 只有**现代窗**有折叠面板；经典窗与快捷气泡只显示一行状态提示（`深度思考中…`），thinking 关闭或不支持 reasoning 的 provider 没有内容。因此提示词只对"存在独立思考通道"的情况说话，**不承诺用户一定看见** |
| "真正的脱敏仍由既有层负责（播报校验/工具面隔离），本改动没有替代它" | 播报校验与工具面隔离**都不看** `ChatMessage.reasoning`：这条出口以前没有任何硬闸。现在只有**一道**：`activity_view.safe_reasoning` 对整段思考跑高置信凭据形态表，命中即整体替换成固定提示（原文不落盘、不上屏；标题的字数也只报替换后的长度）。**路径、场景卡、用户私密正文没有硬保护**，仍靠提示词（软约束）——不要把它读成通用脱敏 |

**为什么是"真实思维链塑形"而不是别的做法**（用户口径的推论，不是技术偏好）：

| 方案 | 能不能做到用户的观感要求 | 结论 |
|---|---|---|
| 第二次模型调用生成"人设版思考" | 能做到，但**用户明令禁止**（额度、延迟、且会变成"编造的思考"） | 排除 |
| 本地模板/固定台词池 | 便宜，但**写死台词**必然重复、和真实在干的事脱节，用户明确说"文案由模型动态生成" | 排除 |
| 新增字段 + sentinel 解析（模型另写一段"心声"） | 会引入"哪个是真的"的二义性，且要改流式协议与落盘格式 | 排除 |
| **同一次请求里约束模型自己的思考口吻**（本方案） | 现代窗看到的仍是 provider 真实的 `reasoning_content`，只是它想事情时带了人设的语气；每轮措辞由模型现写（出口另有一道凭据闸，见 §1.2） | 采用 |

代价与边界如实说明：这是一种**软约束**——模型可以在 reasoning 里继续写干巴巴的清单，
也可以在支持 reasoning 的 provider 上完全不带情绪；"别每轮都提白饭/token、用户低落时收敛"
同样是软约束，模型完全可以不听。它换不来"每句都出圈"，换来的是"零额外调用、内容真实、
失败不会被可爱盖住"。这条边界在本报告第四节列明，没有用"看起来更可爱"糊过去。

**人设与事实的优先级**写在两段提示词里（不是靠 UI 兜底）：失败/被拒/危险动作先认清事实，
两段都不写路径/密钥/工具参数原文/私密正文/场景卡与系统提示原文。这些禁令是**提示词层的
软约束**；出口侧只有一道硬闸（整段思考命中高置信凭据形态就替换，见 §1.2），
`agent_progress.validate_public_status` 与 `agent_tools` 的工具面隔离管的是播报与工具指令，
**不看** reasoning，不能当成思考出口的脱敏。

**没有复用的东西**：`agent_progress.FEIDA_YU_STYLE` 只借角色锚点（同一只鲸鱼），
**不**复用它的「一句话、不超过 20 字」播报限制——那是给一行播报的，心里嘀咕不该被压成口号；
`test_agent_style_keeps_the_community_anchor_and_the_safety_edges` 钉住这一点。

**一处"少改"的决定**：经典窗与快捷气泡的思考提示只在状态栏出现一行 `深度思考中…`，
不是折叠面板的标题。本次只把面板标题（现代窗）动态化，这两面的状态栏文案保持原样——
它们是瞬时状态提示，不是"思考过程的标题"，改了会顺带改动三面的状态文案体系（不在本次范围）。
如需统一，见第四节的后继项。

## 二、性能分析

**环境**：本机 Windows 11 / Python 3.13.7 / PySide6 6.11.2，`QT_QPA_PLATFORM=offscreen`；
样本 = 交替采样的中位数（`perf_counter`），每档 3000 次 × 交替（先基线后注入，交替跑，
抵消进程漂移）。

| 指标 | 数值 | 说明 |
|---|---:|---|
| `THOUGHT_STYLE_ROLEPLAY` 字符数 | **242**（第一轮）→ **351**（第二轮，见 §2.1） | 相对 `ChatSettings.history_char_limit` 默认 24000 字 = **1.01%** → **1.46%** |
| `THOUGHT_STYLE_AGENT` 字符数 | **289**（第一轮）→ **386**（第二轮） | 同上 = **1.20%** → **1.61%**；相对单次 system（40 条历史场景 204 字）→ 495 字（含段间两个换行 = +291） |
| `build_messages` 中位（40 条历史） | 基线 **322.5 µs** → 注入 **323.3 µs**（**+0.8 µs，+0.25%**） | 每回合发送一次 |
| `build_messages` 中位（空历史） | 基线 **16.6 µs** → 注入 **17.1 µs**（**+0.5 µs，+3.0%**） | 小请求上占比更高，绝对值仍是微秒级 |
| `thought_style('agent')` 查表 | **0.21 µs** | 20 万次采样 |
| `thought_label('agent')` 查表 | **0.24 µs** | `_summary()` 每次刷新算一次（面板刷新已被 80ms 定时器合并） |

（第一次测量没有交替跑，得到 −7.4 µs 的"负增益"——那是进程漂移，不是产品行为；
上表是交替采样后的数，报的是后者。）

**§2.1 第二轮（凭据闸 + 门槛）新增的实测开销** —— 同一台机器，`perf_counter`，中位：

| 指标 | 数值 | 说明 |
|---|---:|---|
| 两段字符数（改后） | roleplay **351** / agent **386** | 仍是 `STYLE_MAX_CHARS=420` 以内；占比 24k 历史预算 **1.46% / 1.61%**（上限 2%） |
| `THOUGHT_STYLE_ROLEPLAY` 段字符 | 242 → **351** | +109 字来自条件式开口句、对称隐私禁令、收敛与红线三条 |
| `THOUGHT_STYLE_AGENT` 段字符 | 289 → **386** | +97 字同源（含"白饭和 token 是偶尔的念想，别每轮都翻出来"） |
| `thought_style(mode, roleplay_gate=False)` | **0.30 µs** | 20 万次采样；门槛只是一次布尔判断 |
| `build_messages`（40 条真历史） | 无口吻 **309.9 µs** → agent 口吻 **309.5 µs** | 差在噪声内（±0.4 µs）：门槛复用的 `roleplay_enabled and system.strip()` 原本就在算，改为存进局部变量没有新增求值；扮演面 312.7 µs 的差值是引导 + 场景卡**本来就有**的拼接 |
| 凭据闸单次全文扫描（1150 字） | **328.1 µs** | `credential_kind` 的 14 条正则全表；命中越早返回（2 KB 命中档 **36.4 µs**） |
| 凭据闸单次全文扫描（4600 字） | **1320.4 µs** | 线性增长：**每字 ≈0.29 µs** |
| 面板一次 `refresh`（模拟流式，正文每轮 +1 字） | 无闸 **79.9 µs** → 含闸 **502.0 µs** | offscreen、400 次中位。差值 ≈ 一次全文扫描 + 标题长度重算 |

- **稳态开销**：口吻段从 531 字涨到 737 字（每回合一次字符串拼接，微秒级，仍然只占 24k
  历史预算的 1.5% 上下）；思考面板的凭据闸是**唯一**可测的稳态增量。
- **新增路径成本与触发频率**：凭据闸只在思考面板的 `refresh`（已被 80ms 定时器合并 ⇒ 流式
  期间每秒最多 12.5 次）与 `record`（一次回复一次）上跑。按 1150 字思考算，流式期间
  **≈0.33 ms × 12.5 = 4.1 ms/s ≈ 单核 0.4%**；4600 字时 **≈1.6%**，且只在 reasoning 真的
  在流的那几十秒里存在。`refresh` 里 `_summary()` 复用同一次扫描结果（改前会扫两遍，
  实测省掉一跳的 0.33 ms）。**没有做增量/窗口化扫描**：审查要求"判据是累计全文"，
  窗口化会漏掉前缀落在窗口外的长令牌，宁可慢一点。
- **系统调用 / 网络 / 磁盘 / 线程**：**零新增**。`credential_shapes` 只 `import re`，
  `safe_reasoning` 是纯函数（无缓存、无锁），仍在原线程内。
- **内存**：多一个常量（13 字）与一次整段字符串的替换结果（命中时），无累积状态。
- **不预报 token**：注入段没有任何 token 数字，字符数是唯一对外的口径（不同 provider 的
  tokenizer 不同，写 token 会变成假精确）。

## 三、实机运行记录

全部命令都在 `D:/dsh-pet-wt-thought`、真实 Python 3.13 + 真 PySide6 下跑（Qt 用 offscreen
平台插件，因为本机是无人值守的桌面会话；这是本仓库既有的口径）。

1. **先红后绿**（test-first 的真红，不是补测）：

   ```
   # 改动前（模块不存在）
   $ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_thought_style.py -q
   E  ModuleNotFoundError: No module named 'pet.chat.thought_style'
   1 error in 1.21s

   # 只写产品模块、UI/装配尚未接线时
   7 failed, 16 passed in 5.72s
   （失败项：agent 段缺"摸鱼"字面 / 面板标题仍空 / 现代窗气泡没带模式 / 工具面标记选错）

   # 接线完成
   $ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_thought_style.py -q
   23 passed in 2.82s
   ```

2. **聚焦回归**（本机真跑，均为最终代码）：

   ```
   $ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_*.py -q
   726 passed, 1 skipped in 74.48s (0:01:14)

   $ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_quick_chat.py tests/test_agent_tools.py \
       tests/test_architecture.py tests/test_pr_report_discipline.py -q
   375 passed, 1 skipped in 7.60s

   # 合并一次跑（含新增的 23 项）
   1101 passed, 2 skipped in 81.68s (0:01:21)
   ```

   **按 AGENTS 的「何时跑全量」口径跳过了全量套件**：本次只改 system 拼接的一段可选文本、
   三个装配口的接线与一个标题文案，没有动持久化格式、生命周期、线程、平台分支；
   `tests/test_chat_*.py` 已覆盖受影响的全部路径。

3. **真窗口装配**（不是 mock 装配口）：`test_modern_window_passes_roleplay_mode_when_roleplay_is_on` /
   `test_legacy_window_passes_the_same_modes` / `test_quick_chat_passes_the_same_modes` 建真
   `ChatWindow` / `LegacyChatWindow` / `QuickChatBubble`，只把 `service.send` 换成记录器，
   把真 `build_messages` 包一层记 kwargs，断言：① 每回合只有 **1** 次 `build_messages` 与 **1** 次
   `send`（**没有第二次调用**）；② 玩法开 → `roleplay`、关 → `agent`；③ 关掉扮演后同一窗
   立刻回到 `agent`（不存在粘住的旧模式）。

4. **真面板标题 + 原样内容**：`test_thinking_panel_title_follows_the_mode_and_keeps_the_body_verbatim`
   建真 `MessageBubble`，喂带前后空白的思考正文，断言标题是 `💭 大肥鱼心里在想…` →
   `💭 嘀咕完了`，且 `thinking_record[0]` 与喂进去的字符串**逐字节相同**（含换行与首尾空格）。
   **例外（第二轮起）**：命中高置信凭据形态时换成固定提示——见 §3.1 的
   `test_a_credential_in_the_reasoning_is_hidden_on_screen_and_on_disk` /
   `test_ordinary_reasoning_is_not_touched_by_the_credential_gate`（后者钉住"普通思考逐字不变"）。
   `test_session_restore_keeps_the_legacy_title_and_the_stored_reasoning` 走真 `SessionStore`
   落盘/读回，确认落盘格式与回显都不受影响。

5. **工具面隔离**：`test_voice_never_reaches_the_planner_or_the_tool_surface` 真建
   `AgentRuntime` + `agent_registry` + `planner_prompt`，把 runtime 字段、planner、schema 一起
   序列化成 JSON，断言口吻段一个字都不在里面。（注意：`大肥鱼` 这三个字在**播报角色卡**里本来
   就合法出现在 planner prompt 末尾，所以标记取的是口吻段独有的文案，不是角色名。）

6. **逐字节兼容**：`test_default_build_messages_is_byte_identical_to_the_old_behaviour` 把改动前
   实现产出的 system 全串写进常量 `LEGACY_SYSTEM`，断言现在不传/传 `None` 与它**逐字节相同**。

7. **静态门**：

   ```
   $ python -m ruff check pet/ tests/
   All checks passed!

   $ python -m py_compile pet/chat/thought_style.py pet/chat/prompt.py pet/chat/activity_view.py \
       pet/chat/widgets.py pet/chat/legacy_widgets.py pet/quick_chat.py
   PY_COMPILE_OK
   ```

**消融（逐项拆掉，看是不是真的有人依赖它）** —— 每项都是「改产品文件 → 跑对应用例 →
立刻还原」，下表是实测的变红条数：

| 拆掉什么 | 实测变红 | 对应用例 |
|---|---|---|
| `prompt.py` 里的口吻注入 4 行 | **3 红** | `test_roleplay_mode_is_injected_after_the_state_and_before_the_memory`、`test_agent_mode_adds_only_the_voice_and_no_roleplay_guide`、`test_modern_window_passes_roleplay_mode_when_roleplay_is_on` |
| `widgets.py` 的 `thought_style=voice_mode` 一行 | **2 红** | 现代窗两条装配用例（`KeyError: 'thought_style'`） |
| `_add(..., thought_mode=voice_mode)` | **1 红** | `test_modern_window_bubble_carries_the_turn_mode` |
| `activity_view._summary` 里的 `thought_label` 调用（标题回到旧常量） | **3 红** | 面板标题两条 + 联网+思考一条；`test_bubble_without_a_mode_keeps_the_legacy_titles` 保持绿（它钉的正是旧文案） |
| `legacy_widgets` / `quick_chat` 的注入 | **2 红** | 经典窗、快捷气泡各一条装配用例 |

消融后立刻还原并复跑：`23 passed in 2.66s`（见第三节）。

**§3.1 第二轮（P2 复核修复）的先红后绿与消融** —— 命令都在
`D:/dsh-pet-wt-thought-fix`、`QT_QPA_PLATFORM=offscreen`：

```
# 先写 7 条新用例（产品代码一个字没动）：6 红 1 绿
$ python -m pytest tests/test_chat_thought_style.py -q
6 failed, 24 passed in 6.50s
（红：条件式文案 / 隐私对称 / 固定意象 / 空人设门槛 / 凭据上屏+落盘 / 会话文件；
  绿的那条是"普通思考不被误伤"——它本来就该在没有任何闸的时候也绿，是防过度脱敏的哨兵）

# 产品改完
$ python -m pytest tests/test_chat_thought_style.py -q
30 passed in 3.02s
```

第二轮消融（一次性脚本，跑完即删：改一处 → 跑对应用例 → 立刻还原；八项全部 exit=1）：

| 拆掉什么 | 实测变红 | 对应用例 |
|---|---|---|
| 条件式开口句改回"用户会展开看到你的思考过程" | **1 红** | `test_voice_never_promises_that_the_user_sees_the_thought` |
| roleplay 段的隐私禁令那一条 | **1 红** | `test_roleplay_voice_carries_the_same_privacy_ban_as_the_agent_voice` |
| agent 段的"别每轮都翻出来" | **1 红** | `test_fixed_imagery_is_not_a_per_turn_ritual` |
| `prompt.py` 的 `roleplay_gate=roleplay_gate`（回到无条件注入） | **1 红** | `test_roleplay_voice_and_the_play_guide_share_one_gate` |
| `ThinkingPanel.record` 不走 `_display_reasoning()` | **1 红** | `test_redacted_thought_is_what_reaches_the_session_file` |
| `ThinkingPanel.refresh` 不走 `_display_reasoning()` | **1 红** | `test_a_credential_in_the_reasoning_is_hidden_on_screen_and_on_disk` |
| 标题字数改回 `len(self._reasoning_text)` | **1 红** | 同上（字数侧信道那条断言） |
| `safe_reasoning` 恒不命中（闸整体失效） | **1 红** | `test_redacted_thought_is_what_reaches_the_session_file` |

**§3.2 第二轮聚焦回归与静态门**（本机真跑，最终代码）：

```
$ python -m pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_agent_tools.py \
    tests/test_architecture.py tests/test_pr_report_discipline.py -q
1108 passed, 2 skipped in 82.80s (0:01:22)
（两次跑同一套均为 1108 passed / 2 skipped：87.34s 与 82.80s，差异只是机器负载）

$ python -m ruff check pet/ tests/
All checks passed!

$ python -m py_compile pet/chat/thought_style.py pet/chat/prompt.py pet/chat/activity_view.py \
    pet/chat/credential_shapes.py pet/chat/widgets.py pet/chat/legacy_widgets.py pet/quick_chat.py
PY_COMPILE_OK
```

第二轮同样**没有跑全量**：改动只在 system 里的一段可选文本、一个门槛布尔、一个出口纯函数，
持久化格式（`reasoning` 字段与空值不落盘的规则）、流式协议、生命周期、线程、平台分支都没动；
`pet/chat/widgets.py` 未改动（行预算 2777/2787 不变）。

## 四、未验 / 已知边界

1. **真模型是否稳定服从**：没有验证。本机没有跑真实 provider 的 reasoning 输出来统计
   "带人设口吻的比例"，也没有验证"别每轮都提白饭/token""用户低落时收敛"这两条软约束真的
   被遵守。这需要真 API 额度 + 人工判读，且结论会随模型/温度变化。
   **为什么不能自动**：判据是"这段思考像不像人设 / 像不像在反复念口头禅"，任何自动打分
   都是把主观判断伪装成数字；可自动验证的部分（注入位置、字节兼容、工具面隔离、装配一致性、
   门槛同进同出）已经全部钉住。
2. **真 GUI 观感**：全程 offscreen（无人值守会话），没有肉眼看真窗口的折叠标题与展开内容，
   也没有肉眼确认"凭据被替换后用户看到的就是那 13 个字"。标题文案、宽度、折叠交互、替换
   结果由 `test_chat_activity_view.py` 与 `test_chat_thought_style.py` 覆盖，观感只能人看。
3. **不支持 reasoning 的 provider / 没有面板的窗口**：不会出现假思维链（模块里没有任何
   "合成思考"的入口，用例钉住），提示词也**不再承诺**用户一定看见——这类 provider 上只会
   多花 386 字提示词，用户侧看不到任何变化，模型按"没有独立通道就正常回答"降级。
4. **经典窗 / 快捷气泡的状态栏**：思考提示仍是旧的 `深度思考中…`（它们是瞬时状态行，不是
   折叠面板标题，而且这两面**没有**思维链正文，也就没有凭据闸的对象）。**后继项**：若要把
   这两面也换成模式化文案，改 `legacy_widgets._activity` / `quick_chat._activity` 两处字符串
   即可，但要先决定"状态栏是否该带角色口吻"——那是产品判断，不是本次的实现缺口。
5. **历史回显的标题**：重新打开会话时按"未传模式"走旧文案 `深度思考`，因为会话文件里没有
   存"这条回复当时是扮演还是干活"（不新增落盘字段是本次的硬约束）。要按模式回显就得存一个
   字段，属于下一批的决定。
6. **注入对前缀缓存的影响**：口吻段在时间块之前、且内容固定，理论上不破坏跨分钟的前缀
   缓存；**未实测**缓存命中率（需要真 provider 的 usage 字段）。
7. 行为/交互层面没有新增配置键：用户不需要配置任何东西，也就没有"关掉人设化思考"的开关。
   如果后续要开关，正确位置是 `ChatSettings`（默认开），不应新增第三个模式。
8. **一处需要留意的张力（未实测）**：agent 段要求思考里不写"路径、密钥、工具参数原文"。
   这是上级口径明确要求的隐私边界，但**有可能**让模型在可见思考里把文件操作写得含糊
   （它在工具调用里仍然带着完整参数，思考只是"给人看的那一份"）。如果真机验收发现
   agent 干活变笨，正确的收敛方向是**只保留密钥/私密正文的禁令、把路径放宽为"只说名字"**，
   而不是直接删掉整条隐私边界——后者会让思考面板重新变成泄露面。
9. **凭据闸的误拒 / 漏拒**：没有真流量统计。它只认高置信形态（前缀 + 足够长的随机串），
   所以①**漏拒**：用户口述的弱形态（"密码是 abc123"不到 6 位、自造格式的令牌）不会命中，
   这些仍靠提示词；②**误拒**：整段思考只要命中一处就整体替换成 13 个字，用户会丢掉那一轮的
   全部思考内容。**历史落盘的那一份不可恢复**——重问一次通常还会读到同一段凭据、再次被替换；
   只有当场重问并拿到不含凭据的思考才能补看。两个方向都**没有**在真模型输出上量过比率。
   另外**流式期间的短暂可见**：闸只在 `refresh`/`record` 上生效，一个正在流进来的密钥在拼成
   完整形态之前可能被显示（时长取决于 chunk 到达速度，**不是固定的 80ms**；慢速生成可到秒级，
   停流时也可能保留前缀）——收紧它就要改流式增量，本次明令不动。
10. **凭据闸只覆盖现代窗的思考面板**：`ChatMessage.reasoning` 的写入点只有
    `widgets._complete_finished`（取 `thinking_record`），所以那一条路径被盖住了；这**不是**
    通用脱敏层——正文、播报、日志、记忆落库各有各的既有闸，本改动没有替代它们。
11. **思考变长带来的 token / 费用成本未测**：口吻段要求把清单式推理改成散文化思考，
    reasoning output token 可能上升；经典窗/快捷气泡的思考既不显示也不落盘，但仍注入
    386 字提示词。当前只统计了注入字符（约 1.5% 的 24k 历史预算），**没有**真实 provider
    的 reasoning/output token 与费用对比。必须作为实机验收项：同一任务对比注入前后单轮
    reasoning token、输出 token、首字延迟与总费用。
12. **无 reasoning 通道 / 经典窗 / 快捷气泡**：不会伪造思考面板；提示词已改为条件式，
    但模型是否真的不把心声写进正文只有真模型能验证。空人设 + 扮演开启时口吻段不注入，
    但现代窗标题仍按 `roleplay_on` 取“角色心里在想”这一处呈现不一致尚未修（P3，不影响
    内容与隐私）。

