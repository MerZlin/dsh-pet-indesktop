# 撤回人设化思维链：思考只展示原始 reasoning（4.5.0 撤回）

> **基线**：`3d6f614e`（chore(release): 版本号升到 4.5.0（本地候选））
> **分支**：`fix/45-neutral-thinking`　**日期**：`2026-10-24`
> **范围**：11 个文件（实现 5 改 + 1 删、测试 3 改 + 1 新 + 1 删、文档 2）
> **关联**：[`PR-REPORT-THOUGHT-STYLE-2026-10-24.md`](PR-REPORT-THOUGHT-STYLE-2026-10-24.md)
> （被本报告撤回的原实现，作为历史快照保留）；产品口径见
> `肥鱼Agent-4.5.0规划.md` §1.4。

## 一、核心特性

**撤销**"给模型自己的 `reasoning_content` 定人设口吻"这一整套机制，回到**只展示原始
reasoning**：

| # | 撤回的东西 | 撤回后 |
|---|---|---|
| 1 | `pet/chat/thought_style.py`（`THOUGHT_STYLE_ROLEPLAY` / `THOUGHT_STYLE_AGENT` / `thought_style()` / `thought_label()` / `thought_mode()`） | 模块整份删除，无替代物 |
| 2 | `PromptBuilder.build_messages(..., thought_style=)` 的注入接线 | 参数删除；传了是 `TypeError`（不是静默忽略） |
| 3 | 现代窗 / 经典窗 / 快捷气泡三面的 `thought_mode(roleplay_on)` 调用 | 三面都不再计算、不再下传口吻形态 |
| 4 | 按模式变化的标题（`💭 角色心里在想…` / `💭 大肥鱼心里在想…` / `💭 嘀咕完了` / `💭 心里嘀咕完了`） | 中性标题：**「思考中…」/「思考过程」**（联网+思考仍是「思考过程（已联网搜索）」） |

**保留（红线，本改动不许碰）**：

- provider 返回的 `reasoning_content` 的**接收 / 流式 / 历史回显**（`StreamEvent('reasoning')`
  → 气泡面板 → `ChatMessage.reasoning` 落盘 → 重开会话回显）一字未改；
- 思考出口的**凭据硬闸**：`activity_view.safe_reasoning` 对整段思考跑
  `credential_shapes.credential_kind`，命中即上屏与落盘都换成
  「思考内容含疑似凭据，已隐去」；
- **没有 reasoning 时不制造内容**（面板保持隐藏）；
- 真实执行状态（工具/联网进度行与 `🛠 工具调用中…` / `🔍 已联网搜索` 等标题）不受影响——
  撤的是思考标题的口吻，不是 activity 的真实事件。

**红线**：不新增/减少模型请求；不改写、不总结、不二次加工思考正文；不把工具进度冒充思考。

## 二、修改文件说明

`git diff --cached --numstat`（基线 `3d6f614e`）：

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/thought_style.py` | +0 / −126（**删除**） | 人设塑形的唯一实现整份删除：两段口吻常量、模式查表、标题查表、三面共用判据全部退场。删掉后 `pet/` 里没有任何 import 指向它（`tests/test_chat_neutral_thinking.py` 有 AST 扫描守卫） |
| `pet/chat/prompt.py` | +3 / −18 | 删 `from .thought_style import thought_style as render_thought_style`、`build_messages` 的 `thought_style=None` 形参、docstring 里那段口吻说明，以及"扮演状态之后、记忆之前"的 `voice_text` 注入块 ×3 行；`roleplay_gate` 局部变量只剩扮演引导一个消费者，恢复成原来的内联条件 `if roleplay_enabled and system.strip():`（撤回该变量本身是上一 PR 带进来的派生结构） |
| `pet/chat/activity_view.py` | +9 / −13 | 删 `thought_label` import、`ThinkingPanel(..., thought_mode=)` 形参与 `self._thought_mode`；新增两个模块常量 `THINKING_TITLE = "💭 思考中…"` / `THINKING_DONE_TITLE = "💭 思考过程"`，`_summary()` 的思考三档标题改成常量（联网+思考仍是 `f"{THINKING_DONE_TITLE}（已联网搜索）"`，信息不丢）。工具/联网三档标题一个字未动 |
| `pet/chat/widgets.py` | +6 / −12 | 删 `thought_mode` import、`MessageBubble(..., *, thought_mode=)` 形参、`_add(..., *, thought_mode=)` 形参、`_begin_generation` 里的 `voice_mode = thought_mode(roleplay_on)` 与 `build_messages(thought_style=voice_mode)` |
| `pet/chat/legacy_widgets.py` | +0 / −4 | 删 import 与 `build_messages(thought_style=thought_mode(roleplay_on))`（经典窗本来没有折叠面板，只有这一处接线） |
| `pet/quick_chat.py` | +0 / −4 | 同上（快捷气泡只发 prompt） |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_chat_neutral_thinking.py` | +480 / −0（**新增**，16 项） | 见第三、四节：机制退场（3）、三面 payload 不含口吻段（3）、中性标题 + 执行状态不受影响（3）、原始 reasoning 逐字保留（1）、空 reasoning 不伪造（2）、凭据硬闸续存（3）、普通思考不误伤（1） |
| `tests/test_chat_thought_style.py` | +0 / −664（**删除**） | 它钉的是被撤回的机制（两段口吻文案、注入位置、按模式标题）；其中**仍有效的**三条（跨 chunk 凭据上屏+落盘、会话文件里查不回原文、普通思考不被误伤）迁进新文件，只去掉 `thought_mode=` 参数 |
| `tests/test_chat_memory.py` | +0 / −4 | 该用例钉「记忆开 vs 关逐字节一致」，原来的基线要跟着装配口补 `thought_style="agent"`；撤回后基线就是默认调用，故删掉该参数与三行注释（含义未变，反而是回到撤回前的形态） |
| `tests/test_chat_activity_view.py` | +2 / −1 | 面板完成态标题断言：`已联网搜索并深度思考` → `思考过程` + `已联网搜索` 两条 |
| `tests/test_chat_thinking_web_search.py` | +4 / −2 | 同上两处（真窗 + 重开会话回显的标题断言） |

### 文档

| 文件 | 改动 |
|---|---|
| `docs/PR-REPORT-THOUGHT-STYLE-2026-10-24.md` | 顶部加「已撤回 / 历史快照」头（正文与历史命令输出一个字未改，按纪律保留历史对照） |
| `docs/INDEX.md` | 「PR 报告存档」里该条前加**已撤回**标记并指向本报告；「何时必读」去掉"改 `thought_style.py` 时必读"；新增本报告一行 |

### 未改动（故意）

- `pet/chat/agent_progress.py`（播报角色卡 `FEIDA_YU_STYLE`）与工具进度：那是**执行播报**，
  不是思维链，撤思考塑形不许连带动播报；
- `pet/chat/activity_view.py` 的 `safe_reasoning` / `credential_shapes`：凭据闸是保留项；
- `pet/chat/service.py`、`providers.py`（reasoning 接收与流式）：保留项，无需动；
- `pet/chat/models.py` 的 `reasoning` 字段与 `session_store` 落盘格式：保留项。

## 三、实现要点

- **删机制，不是关开关**：没有保留 `thought_style=''` 之类的空实现，也没有留"以后可恢复"
  的分支。参数删掉后调用方多传一个关键字就是 `TypeError`——死参数最容易被后来的改动
  悄悄复活，红着比静默忽略好。
- **标题是呈现层**：`THINKING_TITLE` / `THINKING_DONE_TITLE` 只回答"现在在想 / 想完了"，
  不读扮演开关、不读工具状态。联网+思考那条仍带「已联网搜索」，因为那是**事实**，
  不是口吻。
- **执行状态与思考状态各走一条**：`_summary()` 里 `used_tools` / `searched` / `agent_hint`
  三档判据与文案完全没动，撤回只换了 `self._reasoning_text` 命中的三档标题。
- **三面口径统一靠"都不传"**：撤回后三面不再需要共同判据（原来 `thought_mode()` 的职责
  是"扮演=roleplay，否则=agent"），因此也没有替代函数。

## 四、性能分析

**方法（可复现）**：同一份探针脚本
`python /tmp/probe_neutral_perf.py`，分别以 `cwd=/tmp/dsh-base`（`git archive HEAD` 导出的
基线树，`3d6f614e`）与 `cwd=D:/dsh-pet-wt-neutral`（本改动树）运行；
`QT_QPA_PLATFORM=offscreen`，Windows 11 + Python 3.13.5 + PySide6；`build_messages` 取
400 次采样中位数（40 条历史消息），面板刷新取 300 次中位数（≈1200 字思考），
两棵树各跑 3 轮交叉复测。

| 指标 | 基线 | 撤回后 | 归属 |
|---|---|---|---|
| 干活面 system 字符数（40 条历史） | **552** | **164**（−388） | 每次请求；−388 字 = 被删的 agent 口吻段 386 字 + 段间两个换行 |
| 扮演面 system 字符数（含场景卡/人物卡） | **1287** | **934**（−353） | 每次请求；−353 字 = roleplay 口吻段 351 字 + 两个换行 |
| 相对 `history_char_limit` 默认 24000 字 | 2.30% / 5.36% | 0.68% / 3.89% | 注入段占历史预算的比例回落 |
| `build_messages`（40 条历史，无记忆） | 348.6 / 371.4 / 426.7 µs（三轮） | 376.3 / 414.3 / 329.6 µs（三轮） | **无可测差异**：三轮互有高低，环境噪声带 ≈ ±100 µs（本机同时有其它 worktree 在跑构建），远大于本次删掉的段长查表（基线实测 `thought_style('agent')` 0.21 µs / `thought_style(mode, roleplay_gate=False)` 0.30 µs，见被撤回报告 §四） |
| `ThinkingPanel.refresh()`（≈1200 字思考） | 358.9 / 382.9 / 387.0 µs | 394.2 / 366.2 / 353.0 µs | 同上，噪声内；被删的两次 `thought_label()` 查表为 0.24 µs/次（刷新已被 80 ms 定时器合并 ⇒ ≤12.5 次/秒 ⇒ 省 ≤3 µs/秒） |
| `pet.chat.thought_style` 导入（边际，5 次中位） | **1.80 ms**（`import pet.chat` 之后） | 不存在 | 一次性启动成本 |
| 两段口吻常量常驻内存（`sys.getsizeof`） | 830 + 760 = **1590 B** | 0 | 常驻，进程生命周期 |

**结论**：

1. **稳态开销**：思考展示链路的稳态成本没有可测变化（噪声带 ±100 µs > 本次删除量）；
   每次请求的 payload 少 353–388 字，是本改动唯一确定的可测收益。
2. **新增路径成本 / 触发频率**：**零新增路径**——本改动只有删除，没有新函数、新分支、
   新配置键、新定时器。
3. **系统调用 / 网络 / 磁盘 / 线程**：均无新增；因删掉一个模块，也没有新增 import 边。
4. **内存与缓存**：常驻少 1590 B 的两段字符串常量与两张查表；无缓存语义变化
   （system 前缀变短，前缀缓存命中率只可能变好，但**未测**，见第六节）。

## 五、实机运行记录

本机（Windows 11，offscreen Qt，真实 PySide6 事件循环）跑过的东西：

1. **先红后绿**（真装配，不是 mock 掉产品代码）：

   ```
   # 改动前（代码未动，只有新测试）
   $ cd D:/dsh-pet-wt-neutral && QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_neutral_thinking.py -q
   9 failed, 7 passed in 19.86s     # exit=1
   ```
   红的 9 条正是机制与标题（`thought_style.py` 仍在、`build_messages` 仍收 `thought_style=`、
   三个聊天面仍在传口吻、标题仍是 `💭 已深度思考（27 字）`），绿的 7 条是必须保持绿的基线
   （凭据闸、空 reasoning、逐字保留、执行状态标题）。

   ```
   # 改动后
   $ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_neutral_thinking.py -q
   16 passed in 7.46s               # exit=0
   ```

2. **三面真装配的 payload 现场核对**（用例内断言，非人工目视）：
   现代窗 / 经典窗 / 快捷气泡各发两轮（扮演关、扮演开），`service.send` 各被调用 1 次/轮，
   断言 `build_messages` 的 kwargs 里没有 `thought_style`、system 里没有
   `思考过程的口吻` / `THOUGHT_STYLE_*` / `大肥鱼心里在想` / `角色心里在想` / `心里嘀咕` / `嘀咕完了`
   任何一处。

3. **面板标题的真实取值**（探针直接读控件文本）：
   基线树 `▾ 💭 深度思考中…（1200 字）` → 改动树 `▾ 💭 思考中…（1200 字）`；
   完成态由用例断言为 `思考过程` / `思考过程（已联网搜索）`。

4. **凭据闸的现场行为**：把 `sk-ant-api03-…` 拆成两个 chunk 喂进 `append_reasoning`，
   面板正文与 `thinking_record` 都是「思考内容含疑似凭据，已隐去」，会话文件里查不回
   原文片段；普通思考（只提到 "token" 这个词）逐字保留。

5. **无法自动验证、本次未验**：**真可见窗口观感**（全程 offscreen，标题字号/换行只按
   断言核过文本）、**真模型是否不再产出人设化思考**（需要真 provider 与真 token，
   本任务明确不新增模型请求，故一次真调用都没发）。

## 六、测试与验证

| 门 | 命令（cwd=`D:/dsh-pet-wt-neutral`） | 结果 |
|---|---|---|
| 新回归先红 | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_neutral_thinking.py -q`（改动前） | **9 failed / 7 passed**，exit=1 |
| 新回归后绿 | 同上（改动后） | **16 passed**，exit=0 |
| 聚焦族 | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_neutral_thinking.py tests/test_chat_activity_view.py tests/test_chat_thinking_web_search.py tests/test_chat_memory.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_chat_shared_behavior.py tests/test_chat_roleplay.py tests/test_chat_roleplay_state.py -q` | **293 passed**，exit=0（46.14s） |
| 相邻族 | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py tests/test_chat_subsystem.py tests/test_chat_service.py tests/test_chat_time_awareness.py tests/test_island_chat.py tests/test_island_chat_identity.py -q` | **226 passed / 1 skipped**，exit=0 |
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!`，exit=0 |
| 空白检查 | `git diff --check` | exit=0 |
| 全量 pytest | 未跑（按指令只跑聚焦；`AGENTS.md` 允许"隔离的呈现层行为"走聚焦） | — |

**为什么可以只跑聚焦**：本改动删的是一段 system 拼接与两条标题常量，没有动持久化格式、
生命周期、配置键、线程或平台分支；受影响面就是"三个聊天面的 prompt 装配 + 折叠面板标题"，
上面两批已覆盖。

## 七、已知限制与后续

- 标题保留了 `💭` 图标（与同一行 menu 里 `🛠` / `🌐` / `🔍` 三档执行状态一致）；
  产品口径写的是「思考过程 / 思考中…」两个词，图标属于既有装饰、不是口吻。若要**纯文字**
  标题，改 `activity_view.THINKING_TITLE` / `THINKING_DONE_TITLE` 两个常量即可（用例断言
  是按子串匹配，不锁图标）。
- 经典窗与快捷气泡仍然只有一行状态提示（`深度思考中…`），它们**没有**折叠面板，
  因此不在本次标题统一的范围内；那句话是 `legacy_widgets._activity` /
  `quick_chat._activity` 的既有实现，属"状态提示"而非面板标题。
- 前缀缓存命中率只可能变好，**未测**（需要真 provider 观测）。

## 八、风险与回滚

- **影响面**：`pet/chat` 的 prompt 装配与思考面板标题 + 三个聊天面的调用点。
- **配置迁移**：无新增键、无落盘格式变化；已落盘的旧会话里若有旧的思考正文照旧回显
  （标题按中性文案显示，与内容无关）。
- **回滚**：`git revert` 该提交即可回到基线；没有写盘状态、没有后台任务、没有缓存需要清理。
  唯一的"残留"是已生成的会话文件，回滚后照旧可读。
- **风险点**：`build_messages` 少一个参数是**签名破坏**。`pet/` 内三个调用点已在同一提交里
  改完，AST 守卫（`test_no_production_module_imports_the_retired_thought_style`）盯着
  "还有谁 import 它"；未来若有人从旧分支挑这段代码回来，`TypeError` 会立刻暴露。
