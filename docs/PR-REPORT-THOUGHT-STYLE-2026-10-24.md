# 人设化思维链呈现（4.5.0 漏排任务）

- **分支**：`feat/45-persona-thought`（worktree `D:/dsh-pet-wt-thought`，基线 main `cd210c14`）
- **范围**：personal agent 的「思考过程观感」——用户展开看到的那段思考，不再是冷冰冰的
  任务列表，而是带人设口吻的心里嘀咕；扮演与干活两条 prompt 分开。
- **不变的东西（硬约束）**：不新增第二次模型调用、不新增 public_thought 字段、不做
  sentinel 解析、不改流式协议、不改落盘格式、不新增配置键、不把场景/扮演状态送进工具面。

## 一、修改文件说明

`git diff --numstat`（不含新增文件）：

| 文件 | +/− | 改了什么 | 为什么 |
|---|---:|---|---|
| `pet/chat/thought_style.py`（新，100 行） | +100 | 纯文本模块：`THOUGHT_STYLE_ROLEPLAY`（242 字）、`THOUGHT_STYLE_AGENT`（289 字）、`thought_style(mode)`、`thought_label(mode, done=False)`、`thought_mode(roleplay_on)`、`STYLE_MAX_CHARS=420` | 两条通道的唯一实现：扮演跟着用户自己的卡，干活用社区共识大肥鱼。零 Qt/零磁盘/零网络（AST 白名单钉住），只产出字符串 |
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

**为什么是"真实思维链塑形"而不是别的做法**（用户口径的推论，不是技术偏好）：

| 方案 | 能不能做到用户的观感要求 | 结论 |
|---|---|---|
| 第二次模型调用生成"人设版思考" | 能做到，但**用户明令禁止**（额度、延迟、且会变成"编造的思考"） | 排除 |
| 本地模板/固定台词池 | 便宜，但**写死台词**必然重复、和真实在干的事脱节，用户明确说"文案由模型动态生成" | 排除 |
| 新增字段 + sentinel 解析（模型另写一段"心声"） | 会引入"哪个是真的"的二义性，且要改流式协议与落盘格式 | 排除 |
| **同一次请求里约束模型自己的思考口吻**（本方案） | 用户看到的仍是 provider 真实的 `reasoning_content`（原样显示、原样落盘），只是它想事情时带了人设的语气；每轮措辞由模型现写 | 采用 |

代价与边界如实说明：这是一种**软约束**——模型可以在 reasoning 里继续写干巴巴的清单，
也可以在支持 reasoning 的 provider 上完全不带情绪。它换不来"每句都出圈"，换来的是
"零额外调用、内容真实、失败不会被可爱盖住"。这条边界在本报告第四节列明，没有用
"看起来更可爱"糊过去。

**人设与事实的优先级**写在两段提示词里（不是靠 UI 兜底）：失败/被拒/危险动作先认清事实，
不写路径/密钥/工具参数/私密正文/场景卡。真正的脱敏仍由既有层负责
（`agent_progress.validate_public_status`、`agent_tools` 的工具面隔离），本改动没有替代它。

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
| `THOUGHT_STYLE_ROLEPLAY` 字符数 | **242** | 相对 `ChatSettings.history_char_limit` 默认 24000 字 = **1.01%** |
| `THOUGHT_STYLE_AGENT` 字符数 | **289** | 同上 = **1.20%**；相对单次 system（40 条历史场景 204 字）→ 495 字（含段间两个换行 = +291） |
| `build_messages` 中位（40 条历史） | 基线 **322.5 µs** → 注入 **323.3 µs**（**+0.8 µs，+0.25%**） | 每回合发送一次 |
| `build_messages` 中位（空历史） | 基线 **16.6 µs** → 注入 **17.1 µs**（**+0.5 µs，+3.0%**） | 小请求上占比更高，绝对值仍是微秒级 |
| `thought_style('agent')` 查表 | **0.21 µs** | 20 万次采样 |
| `thought_label('agent')` 查表 | **0.24 µs** | `_summary()` 每次刷新算一次（面板刷新已被 80ms 定时器合并） |

（第一次测量没有交替跑，得到 −7.4 µs 的"负增益"——那是进程漂移，不是产品行为；
上表是交替采样后的数，报的是后者。）

- **稳态开销**：每回合一次 `build_messages` 的字符串拼接（+289 字），微秒级；面板标题多两次
  dict 查表（<0.5 µs），被既有的 80ms 刷新节流覆盖。
- **新增路径成本与触发频率**：只在发送消息时走一次；`thought_style`/`thought_label` 是纯函数。
- **系统调用 / 网络 / 磁盘 / 线程**：**零新增**。模块只做字符串拼接（AST 白名单：只 import
  `__future__`），没有 `open`/`socket`/`threading`，也不进 provider 请求体之外的地方。
- **内存**：两个常量共 531 字（UTF-8 ≈ 1.6 KB）+ 两个小 dict，进程内一次建立、常驻，无增长。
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

## 四、未验 / 已知边界

1. **真模型是否稳定服从**：没有验证。本机没有跑真实 provider 的 reasoning 输出来统计
   "带人设口吻的比例"。这需要真 API 额度 + 人工判读，且结论会随模型/温度变化。
   **为什么不能自动**：判据是"这段思考像不像人设"，任何自动打分都是把主观判断伪装成数字；
   可自动验证的部分（注入位置、字节兼容、工具面隔离、装配一致性）已经全部钉住。
2. **真 GUI 观感**：全程 offscreen（无人值守会话），没有肉眼看真窗口的折叠标题与展开内容。
   标题文案、宽度、折叠交互由既有的 `test_chat_activity_view.py` 与本次的新用例覆盖，
   但"看上去出不出圈"只能人看。
3. **不支持 reasoning 的 provider**：不会出现假思维链（模块里没有任何"合成思考"的入口，
   用例钉住）；这类 provider 上本次改动只多花 289 字提示词，用户侧看不到任何变化。
4. **经典窗 / 快捷气泡的状态栏**：思考提示仍是旧的 `深度思考中…`（它们是瞬时状态行，不是
   折叠面板标题）。**后继项**：若要把这两面也换成模式化文案，改
   `legacy_widgets._activity` / `quick_chat._activity` 两处字符串即可，但要先决定
   "状态栏是否该带角色口吻"——那是产品判断，不是本次的实现缺口。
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
