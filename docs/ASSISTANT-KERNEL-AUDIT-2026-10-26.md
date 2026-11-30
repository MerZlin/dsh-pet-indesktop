# 肥鱼助手内核审计（KERNEL-AUDIT，2026-10-26）

**一句话总评**：这是一个**已经过了"能干活"门槛、但离"好用的 personal agent"还差一个"跨回合的工作记忆 + 计划/子任务层"的内核**——工具面、安全闸门、执行协调器、失败如实上报这四件事达到了可交付水准（个别地方比公开的同类 harness 更细），但长任务的三根结构柱子（工具痕迹不进历史、没有计划/账本、上下文预算是三份互不对齐的常量）都还缺，所以它能做"一句话能说完的活"，做不了"做一下午的活"。

- 审计对象：`D:/dsh-pet-wt-main`（基线 HEAD `f999d77a`）
- 审计方式：**只读代码**。本次**没有修改任何产品代码**（唯一新增文件就是本报告）。
- 工作树状态提醒：该工作树带约 3000 行在途改动，且**审计期间仍在被其它人改动**（`pet/chat/providers.py` 的 mtime 在本次审计过程中变成 `2026-10-26 03:15`）。本文所有 `文件:行` 都在 2026-10-26 03:16 之后对着当前内容复核过；若其它批次继续改动这些文件，行号可能漂移，**以符号名为准**（本文每处都给了符号名）。

---

## 一、装配链与数据流（读懂后面所有结论的前提）

一次助手回合（`pet/assistant/panel.py::_send_text` → `pet/assistant/turn.py::prepare_turn`）：

```
用户输入(可带附件)
  └─ prepare_turn
       ├─ build_assistant_messages(pet/assistant/prompt.py:135)
       │     ① 人设 ② 【任务安全规则】 ③ 记忆快照 ④ 滚动摘要 ⑤ 按需召回 ⑥ 时间块(必须最后)
       └─ build_agent_runtime(pet/chat/agent_tools.py:1335) → AgentRuntime
  ├─ 落盘 user 消息 → service.send(...)
  └─ OpenAICompatibleProvider.stream(pet/chat/providers.py)
       ├─ _tool_rounds()      ← 「工具阶段」：非思考、非流式、带 tools 的 planner 循环
       │     registry.run_stream() 每次调用：函数契约 → 红线闸 → 播报 start → handler
       │     → 不可信信封 → 审计行 → 播报终态
       ├─ inject_search_context()   ← 把工具结果拼成【工具返回资料】塞进 system
       └─ _stream_answer()          ← 最终回答（这一份才上屏/落盘）
  └─ 落盘 assistant 消息（正文 + reasoning + activity 播报行）
  └─ schedule_compaction_for()  ← 后台滚动摘要（旁路，失败只写日志）
```

关键点：**工具的真实输出（`notes`）只进"最终回答请求"的 system，不进会话历史**。这一条决定了下面几乎所有"长任务会忘事"的结论。

---

## 二、能力矩阵

图例：现状 **有** = 可用且有护栏；**半** = 存在但覆盖/可观测性不足；**无** = 不存在。等级 = 补强优先级（P0 结构性、P1 明显影响可用性、P2 锦上添花）。

### 2.1 工具面（对应问题 1）

| 能力 | 现状 | 证据 | 等级 |
|---|---|---|---|
| 联网搜索 | 有 | `pet/chat/agent_tools.py:1009` `_web_tools` / `:1046` schema（`web_search`） | — |
| 网页取正文（≤5000 字、只 http/https） | 有 | `pet/chat/web_search.py:250` `fetch_page_text`（scheme 校验在 `:252`） | — |
| 读单个文本文件（≤200 KB / ≤20000 字进上下文） | 有 | `pet/chat/agent_tools.py:77-78` 常量、`:780` `_fs_read` | — |
| 读 .docx 正文（只文字） | 有 | `agent_tools.py:825` `_fs_read_docx` | — |
| 列目录（**只一层**、≤200 条） | 有 | `agent_tools.py:79`、`:857` `_fs_list`（无递归参数） | P2 |
| **一次批量读多个文件** | **无** | `agent_tools.py:895-903` 的 schema 只有单个 `path`；一轮最多 4 次调用（`providers.py:330`） | P1 |
| **按文件名/内容找文件（glob/grep）** | **无** | 全仓无 `fs_search`/`glob`/`grep` 工具（`grep -rn "'fs_search'\|'glob'\|'grep'" pet/chat pet/scheduler` 无命中）；只能靠 `fs_list` 逐层翻 | P1 |
| 写/改/撤销/移动文件（工作区、原子写、备份、docx 文字编辑） | 有 | `pet/chat/agent_write.py:79-88` 上限与备份目录、`:1073` `fs_write`、`:1094` `fs_edit`、`:1563` `fs_undo`、`:1195` `fs_move` | — |
| **删除文件 / 新建目录** | **无** | `agent_tools.py:93` `_WRITE_TOOL_NAMES` 只有 write/edit/undo/move；`fs_move` 只搬不删 | P2 |
| **写 xlsx / pptx / pdf** | **无** | `grep -rln "openpyxl\|xlsxwriter\|reportlab\|pypdf" pet/` 无命中；只有 `pet/chat/docx_edit.py` | P2 |
| **任意 HTTP 请求（方法/头/体/鉴权）** | **无** | 只有 `web_fetch` 的 GET（`web_search.py:62` `_http_get` 固定 GET），无自定义头/体 | P2 |
| **剪贴板读写** | **无** | 工具面无 clipboard；`pet/chat/widgets.py:376` 只是气泡上的"复制"按钮 | P2 |
| **窗口/应用操作（按标题抓窗、激活、点按）** | **无（且被刻意禁止）** | `pet/chat/agent_screen.py:36-40` 声明"不可按窗口/进程/标题抓屏"；`:92` `_UNSUPPORTED_SCREEN_ARGS` | P2 |
| 屏幕 OCR / 看图（每回合 2 / 1 次） | 有 | `agent_screen.py:82-83` 预算、`:241`/`:277` | — |
| 受控执行（**只有 8 条内置配方**，无自由命令） | 有 | `pet/agent_exec/recipes.py:324-333` `RECIPES` | P1（覆盖面） |
| 定时任务（notify / 单次工具调用 / 配方执行） | 有 | `pet/scheduler/policy.py:56-58` 三类动作、`pet/scheduler/tools.py:53` 五个工具；上限 `pet/scheduler/model.py:67-68`（50 条 / 周期 20 条） | — |
| **长任务的计划 / 子任务分解** | **无** | 无 todo/plan 工具；`agent_tools.py:1251` `planner_prompt` 的原文是"你只负责收集资料与执行这些操作，不要直接回答用户的问题"，全文没有计划段 | **P0** |
| **失败重试 / 换路（同一动作）** | **半** | `providers.py:588-604`：planner 第 1 轮失败 → 直接放弃工具；后续轮失败 → 用现有资料硬答。工具级失败只是把失败文本回灌给模型，**由模型自己**决定换不换路，没有本地重试/退避 | P1 |
| **并行工具调用** | **无** | `providers.py:594` 是 `for index, call in enumerate(calls)` 串行；`grep concurrent.futures\|ThreadPoolExecutor pet/chat/` 无命中 | P1 |

### 2.2 上下文管理（对应问题 2）

| 能力 | 现状 | 证据 | 等级 |
|---|---|---|---|
| 发送侧历史预算（尾部 40 条 / 24000 字） | 有 | `pet/assistant/prompt.py:69-70` 常量、`:118` `trim_history`（从尾部往前收，单条超长只留尾部） | — |
| 滚动摘要触发（未覆盖消息 ≥80 条 **或** ≥24000 字） | 有 | `pet/chat/compaction.py:51-53`、`:144` `should_compact`、`:363` `schedule_compaction` | — |
| 摘要注入时机与位置 | 有 | `pet/assistant/turn.py:225-239`（开关 `chat_auto_compact`）、`prompt.py:159-192`（第 ④ 段） | — |
| **发送窗口与压缩阈值对齐** | **无（结构性错位）** | 发窗口 40 条（`assistant/prompt.py:69`）< 压缩触发 80 条（`compaction.py:51`）⇒ 第 41~79 条之间，最早那批消息**既进不了请求、也没被摘要覆盖**（`uncovered_messages` 只过滤 `covered`，`trim_history` 只按尾部收） | **P1** |
| 记忆注入（跨会话，≤1200 字进提示） | 有 | `pet/chat/memory.py:138-142`（100 条 / 4000 字总量 / 单条 500 / 注入 1200）、`memory_recall.py:63-65`（user 600 / recall 600 / top3） | — |
| 工具结果回灌（拼成 system 资料段，全回合 ≤24000 字） | 有 | `providers.py:331` `_MAX_NOTES_CHARS`、`:612` 截断累加、`:354` `inject_search_context` | — |
| **工具结果进会话历史（下一回合还能看到"上一步读了什么"）** | **无** | `pet/assistant/panel.py:2439` `_persist_assistant_message` 只存 `text + reasoning + activity`；`activity` 是**播报行**（路径已最小化成文件名，`agent_progress.py:411` `target_of`），正文/表格内容一个字都不留 | **P0** |
| 规划器上下文（只给最近 6 条消息、每条末尾 2000 字） | 半 | `providers.py:343` `_recent_dialogue(limit=6, max_chars=2000)`、`:557` 用它拼 planner | P1 |
| **规划器上下文预算（上限）** | **无** | `providers.py:613` 把每次工具结果**全量** append 进 planner；单次 `fs_read` 可达 20000 字（`agent_tools.py:78`），一轮 4 次 × 5 轮 ⇒ 理论峰值 **40 万字**，无任何截断 | P1 |
| 单文件读取截断 | 有 | `agent_tools.py:78` 20000 字 + `…（已截断）` 明示（`:803-807`） | — |
| 摘要失败的可观测性 | 半 | `compaction.py:470-493` 失败只 `log.exception`，界面上没有任何"这次没压成"的痕迹 | P2 |
| 上下文占用 / token 可视化 | 无 | 见 2.5 | P1 |

### 2.3 回合循环（对应问题 3）

| 能力 | 现状 | 证据 | 等级 |
|---|---|---|---|
| 形态 | ReAct 式：一次 planner 请求 → 串行执行 ≤4 个工具 → 结果回灌 → 再问 | `providers.py:561-620` | — |
| 轮数上限 | 默认 5，硬上限 8，可配 | `agent_tools.py:71-72`、`:1128` `max_rounds`、`:1412` 读 `chat_agent_tool_rounds` | — |
| 每轮工具调用数上限 | 4 | `providers.py:330`、`:583` | — |
| **先规划再执行** | **无（纯反应式）** | `agent_tools.py:1300-1307` 的 planner 提示词只有"哪类问题用哪个工具"，没有 plan/todo/验收条件 | **P0** |
| 参数契约校验（`null` 硬拦、缺键拒） | 有 | `agent_tools.py:283` `args_contract_problem`（注释里记着 `content: null` → 清空文件的真实事故） | — |
| 工具异常兜底（不炸对话） | 有 | `agent_tools.py:619-623` | — |
| 轮数用尽 | 如实播报"已达上限，先按现有资料回答" | `providers.py:617-619` | — |

### 2.4 中断 / 取消 / 恢复（对应问题 4）

| 场景 | 实际发生什么 | 证据 | 等级 |
|---|---|---|---|
| 点「停止」 | ① 协调器**原子**入口 `cancel_turn(turn_uid, origin)`：同锁内先永久拒绝该回合新提交、再登记取消意图；② 关掉流（`cancel_response` 连 socket 一起关）；③ 落盘一条带「（本轮已按用户要求停下，未完成）」的助手消息 | `panel.py:2271` `stop_message` → `:2296` `_cancel_current_turn_executions` → `exec_runtime.py:428`；`service.py:38`；`panel.py:2396-2412`、`:125` | — |
| 长任务**中途想补一句** | **做不到**：`send_message` 忙时直接 return（`panel.py:2138-2140`），输入框仍可打字但 Enter 被吞；用户唯一的选择是"停掉重来" | `panel.py:2138`、`:1400` `input_enabled` | P1 |
| 关面板（回合进行中） | 撤本回合执行 → `service.stop()` → `release_window_when_idle` 等 worker 退出再 `deleteLater`（QThread 运行中被销毁会崩进程）；设置草稿先暂存，进程级保留 | `panel.py:2500-2530`、`pet/chat/lifecycle.py` | — |
| 半途状态泄漏 | ① 已流出的半截正文会连同"未完成"标记一起落盘，不会被当成功；② **但已经写进工作区的文件不会回滚**（只有 `.feiyu-backup` 备份 + 事后 `fs_undo` 能撤）；③ 已抓的 screenshots 只在内存（`agent_screen.py:24`）；④ 工具资料 `notes` 随回合结束一起丢 | `panel.py:2421` `_terminal_content`、`agent_write.py:88` `BACKUP_DIR_NAME` | P2 |

### 2.5 可观测性（对应问题 5）

| 能力 | 现状 | 证据 | 等级 |
|---|---|---|---|
| 「它在干什么」——结构化播报 | 有：`start` 事件**先于**执行产出；每回合 ≤30 行；连续 3 次同类成功合并计数；4 秒内同句去重；失败/拒绝不被合并也不被上限吃掉 | `agent_progress.py:90-94`、`:682-745` | — |
| 「为什么没成」——原因码翻人话 | 有：`REASON_TEXT` / `DENIED_TEXT` 两张表，拒绝码与失败码分开 | `agent_progress.py:166-201` | — |
| 「做过什么」——任务记录（审计） | 有：`ts/character/turn/session/tool/args/ok/code/result_chars/duration_ms`，抽屉最多 60 行、回看 7 天 | `agent_tools.py:437-449`（`AgentAuditLog.record`）、`pet/assistant/task_log.py:48`、`pet/chat/agent_timeline.py:37` | — |
| 「花了多少时间」 | 半：审计里有 `duration_ms`，但抽屉那一行只显示「时间 · 标题 · 工具 · 结果」，用不到这个字段 | `task_log.py:141` `_task_line` | P2 |
| **「花了多少 token / 多少钱」** | **无**：全仓无 `usage` 解析（`grep -rn "prompt_tokens\|completion_tokens\|\"usage\"" pet/` 无命中），UI 也没有任何入口 | — | P1 |
| 「为什么这么做」（本地决策依据） | 半：只有模型自己的思维链折叠（`cards.py` 的 thinking 面板），压缩是否发生、红线是否命中（审计有 `lesson_gate` 行，但界面不展示）都看不见 | `agent_tools.py:138`、`:638-643` | P2 |

### 2.6 安全性（对应问题 6）

| 边界 | 实际规则 | 证据 | 备注 |
|---|---|---|---|
| 只读围栏 | 桌面/文档/下载 + 配置追加；`realpath` 解析联接点/符号链接；Windows 设备名（CON/NUL/COM1…）一律拒；拒绝文案带可用根列表（帮助模型自我纠正） | `agent_tools.py:679-766`、`:154-163`、`:141-147` | 口径是 fail-closed |
| 写围栏 | 唯一工作区根；`..`/链接逃逸拒；原子写（临时文件 + `os.replace`）；覆盖前备份；可撤销 | `agent_write.py:306`、`:344`、`:387`、`:610` | 单文件 256 KB |
| 执行围栏 | 工作区在**进程内固定**（换目录必须重启）；与保护根（配置目录 / 安装目录）重叠则拒绝启用 | `exec_runtime.py:169-209`、`:325` `_overlap_code` | 单槽 + latch 都是进程级 |
| 确认卡 | 每回合 3 次确认预算、单次 60 秒、单槽串行、指纹账本去重、每回合 120 秒执行预算；`on_shown()` 才能扣预算；回执必须绑定展示时的快照摘要 | `pet/agent_exec/coordinator.py:102-113`、`confirm.py:107-149` | 比"点一下同意"细得多 |
| 授权档位 | `confirm`（默认）/ `always`；`always` 下**先写免确认记录并 fsync，写不出去就回落弹卡**；只认已落盘的授权（`persisted_get`），撤权不被草稿挡住 | `pet/chat/exec_trust.py`、`pet/config.py:904-911,1536` | fail-closed |
| 红线（lesson）网关 | 动作类工具（写文件/写记忆/执行）执行**前**用「工具+动作词汇+参数」跑本地 BM25，命中的约束块放在不可信信封**之外**，并单独记 `lesson_gate` 审计行 | `agent_tools.py:116`、`:554-567`、`:638-643` | 只读/网络工具不过闸（有意） |
| 工具输出 | 一律套【不可信内容】信封，模型收到的每一段工具输出都带 | `agent_tools.py:199-204`、`:625` | — |
| 提示词层 | 任务安全规则硬段永远排在**人设之后**，并显式声明"与本段冲突以本段为准" | `pet/assistant/prompt.py:50-59` | 位置正确（人设在前不能取巧） |
| **`web_fetch` 目标限制** | **只限 scheme（http/https），不限主机** ⇒ 模型可读 `http://127.0.0.1:<port>/…`（本机任意 HTTP 服务） | `web_search.py:250-252`、`:62-72`（无 host 判定） | P2（本机场景危害有限，但是一条真实外泄面） |
| **「免确认」+ 写工作区 + `py_run_file` 的组合** | 写工具与执行共用**同一个工作区根**（`exec_runtime.py:84-90` 与 `agent_write.py:306` 同源）；`py_run_file` 是 L3（"当前用户权限的任意代码"，`recipes.py:271`）。`always` 档下 **模型自己写脚本 + 自己跑，全程 0 次点击** | `exec_trust.py`（`always` 只跳过卡）、`recipes.py:240-276` | P1：这是**已声明的设计**（设置页如实写了"不是沙箱"），但"写入 → 自我执行"这条链没有单独提示，值得加固/明示 |

---

## 三、五条最值得做的补强

排序依据：先补**结构性断点**（不做就一直原地打转），再补**便宜且立刻改变可用性**的，最后补**成本**。

### R1｜让工具痕迹跨回合（P0）

- **为什么值得做**：`panel.py:2439` 只落盘正文 + 播报行，工具读到的内容下一回合就没了。真实后果：用户说"把刚才那份表格第二段改成红色"——模型上一回合读过这个文件，这一回合**完全没有那段内容**，只能重新 `fs_read`（多一轮、多一次 token），或者直接编。这是"用到第二个回合就露馅"的天花板。
- **改哪些文件**：`pet/assistant/turn.py`（新增 `tool_trace_for(...)`：从既有审计文件按 `session`+上一回合 `turn` 取行，生成"读到/写入 <文件名>（N 字）"的**摘要性痕迹**，不取正文）；`pet/assistant/prompt.py`（在记忆之后、摘要之前插一段，**不能放最后**——时间块必须是最后一段）；`pet/assistant/panel.py`（把上一回合的 turn id 传进 `prepare_turn`）。
- **机检验收**（新测试 `tests/test_assistant_tool_trace.py`）：① 造一次带 `fs_read` 的回合 → 下一回合 system 里出现「上一轮工具痕迹」段且含文件名与字符数；② 断言**不含**绝对路径（复用 `agent_progress._basename` 口径）；③ 无工具的回合，输出与现状**逐字节相同**（钉死零行为变更）；④ 痕迹总量 ≤1500 字。
- **预估代价**：0.5–1 人日。开销：每回合一读审计文件尾部（当前轮转上限 2 MB，`agent_tools.py:83`），无新增写盘通道。

### R2｜最小任务账本（todo / 计划），跨回合不丢（P0）

- **为什么值得做**：现在**没有**任何计划或子任务概念（`agent_tools.py:1300-1307`），5 轮硬上限 + 资料上限 24000 字，稍大的活必然"做到一半忘了自己在干嘛"——而且不是模型忘了，是**结构上没地方记**。
- **改哪些文件**：新建 `pet/assistant/plan.py`（纯逻辑：条目上限 12 条、状态 open/done、序列化、渲染成提示词段）；`pet/chat/agent_tools.py` 注册一个 `todo_write` 工具（复用 `ToolSpec` + 现有 `ToolRegistry` 收口，自动获得审计/不可信信封/契约校验，**不要**新开一套）；`pet/assistant/session.py` 提供 `<session>.plan.json` 路径（与 `session.json` 同目录，`session.py:52` 已有路径公式）；`pet/assistant/turn.py` 注入"当前计划"段。
- **机检验收**（新测试 `tests/test_assistant_plan.py`）：① `todo_write` 两次后，下一回合 system 含未完成项、不含已完成项；② 连续 3 回合不重复注入同一完成项；③ 第 13 条被拒且原因码可读；④ 计划文件损坏/缺失时提示词逐字节退回现状（fail-soft）。
- **预估代价**：2–3 人日（含一次写盘通道评审——它必须是**新文件**还是塞进会话 JSON，要按项目的 SETTINGS-CHANGE-GATES 纪律定）。

### R3｜上下文三份常量对齐 + 规划器双预算（P1，成本与正确性）

- **为什么值得做**：三个数字现在互不相干：发窗口 40 条（`assistant/prompt.py:69`）、压缩触发 80 条（`compaction.py:51`）、规划器累计无上限（`providers.py:613`）。后果一：第 41~79 条之间出现"既不在请求里、也没被摘要"的黑洞；后果二：一次 5 轮的工具循环可把 40 万字塞进 planner 请求，钱花在重复读大文件上，关键信息反而被挤出窗口。
- **改哪些文件**：`pet/chat/providers.py`（`_tool_rounds` 加 planner 侧字符预算，例如 60000 字；超预算时把**最早的**工具结果替换成 `…（已省略 N 字）` 占位，最后一条永远保留原文）；`pet/chat/compaction.py`（把触发阈值与发窗口的**不变式**写成断言/测试：`trigger_messages ≥ history_message_limit`，或把默认触发降到 40）；`pet/chat/agent_tools.py`（`fs_read` 支持 `offset/limit` 分页，替代"读不下就没有"）。
- **机检验收**（新测试 `tests/test_agent_planner_budget.py`）：① 注入 6 次 20000 字结果 → planner 请求总字符 ≤ 预算，且最后一次完整、最早的带省略标记；② `trigger_messages < history_message_limit` 的配置组合被测试钉成红（不变式）；③ `fs_read(offset=20000)` 能读到第二段而不是重复第一段。
- **预估代价**：1–1.5 人日。

### R4｜工具面第一批：找文件 + 批量读（P1，便宜且立刻见效）

- **为什么值得做**：现在的检索方式只有"逐层 `fs_list` + 一次读一个文件"。用户说"把我桌面上那些日报汇总一下"，模型要么枚举 200 条上限后的目录（`agent_tools.py:79`），要么盲读。`glob`/`grep` 是**投入产出比最高的两个工具**——它们是"能不能处理一个真实目录"的分水岭。
- **改哪些文件**：`pet/chat/agent_tools.py`（新增 `fs_find`（name pattern + 递归深度上限 + 命中数上限）与 `fs_grep`（纯 Python 逐行扫，只读白名单内、单文件 200 KB 上限、命中行截断）两个 `ToolSpec`，直接复用 `resolve_in_roots` 的围栏）；`pet/chat/agent_progress.py`（给两个新工具补 `TOOL_SPECS` 与 `target_of` 分支）；`pet/scheduler/policy.py`（`TOOL_CAPABILITIES` 必须同步登记，否则 `tests/test_scheduler_policy.py` 的漂移守卫会红——这是一条**必须**顺手做的配套）；`pet/chat/agent_tools.py::planner_prompt`（宣传这两个工具）。
- **机检验收**：① `tests/test_agent_fs_find.py`：白名单外路径被拒且文案不透露存在性；命中 500 个文件返回前 N 且明示截断；递归深度上限生效；② `tests/test_agent_fs_grep.py`：二进制文件跳过并说明、单文件超限跳过并说明、命中行总量上限生效；③ `tests/test_scheduler_policy.py` 保持绿（漂移守卫）；④ 参数漏给时走 `tool_args_mismatch` 而不是崩。
- **预估代价**：1 人日（不含 grep 的编码探测边界，建议只认 utf-8/gb18030，与 `_decode_text` 同口径）。

### R5｜中途插话（steering），不必"推倒重来"（P1）

- **为什么值得做**：现在忙时 Enter 被吞（`panel.py:2138`），用户看见它跑偏只能停——而停等于把已经拿到的资料一起扔掉（`notes` 只在内存）。这是长任务体验里最刺人的一刀，且比"多一个工具"更影响"好不好用"的体感。
- **改哪些文件**：`pet/assistant/panel.py`（忙时 Enter 不再静默 return：送进一个"待注入指令"槽，并给一行可见反馈）；`pet/chat/service.py`（新增 `queue_user_note(text)`，线程安全地挂到当前 worker 上）；`pet/chat/providers.py`（在**每轮工具循环开始前**读取该槽，作为一条 `user` 消息追加到 planner 末尾——不新起回合、不动 notes）。
- **机检验收**（新测试 `tests/test_assistant_steering.py`，事件同步、禁止 sleep）：① 回合进行中追加一句 → 下一轮 planner 请求的末条 user 消息含该句，`notes` 不清空；② 无人追加时请求逐字节等于现状；③ 停止后追加不生效（回合已撤销）；④ 追加内容同样过凭据闸（不允许把密钥塞进 planner）。
- **预估代价**：2 人日。**这是本组唯一跨线程边界的改动**，按项目纪律必须走"独立静态评审 + 真实测试双门"，预期 2–4 轮返工。

> 五条之后还有一批 P1/P2 值得排队（不进本轮 Top5）：token/花费可见性（无 `usage` 解析，见 2.5）、`fs_delete`、`web_fetch` 主机黑名单（回环/内网）、任务记录展示每步耗时、压缩失败上界面。

---

## 四、明确不该做的（看起来该加，但在这个产品里是负收益）

1. **重型规划器 / 多智能体编排**（subagent、team、workflow 引擎）。理由：本产品的单回合预算只有 120 秒执行 + 5 轮工具（`coordinator.py:111`、`agent_tools.py:71`），而多智能体要吃掉的是**上下文与延迟**的双重预算；桌宠用户等待的心理阈值是"说一句话喝口水回来就有结果"。R2 的 12 条账本已经覆盖"别忘了目标"这个真实诉求，再上一层就是纯开销。外部参照：Pi 明确"skips features like sub-agents and plan mode"，仍有可用产品。
2. **向量库 / 语义检索记忆**。理由：记忆已有 BM25 + 半衰期 + 矛盾检测 + 三层锁（`memory_recall.py:61-77`），且总量硬上限 100 条 / 4000 字（`memory.py:138-139`）——在这个规模上向量检索**只是**多一个第三方依赖 + 多一份索引文件，召回质量不会比 BM25 明显好，却把"零新增第三方依赖"这条红线打破了。
3. **给模型自由拼命令（bash 工具）**。理由：现有执行面是 8 条固定 argv 配方 + 分级 + 指纹账本 + 确认卡；放开自由命令等于把整套 `pet/agent_exec/policy.py`（有效 tier、隐式能力、升档）一次性作废。要扩能力就**加配方**，不要加 shell。
4. **默认打开完全授权（`always`）**。理由：见 2.6 最后一行——`always` + 写工作区 + `py_run_file` 已经是"0 点击任意代码执行"。默认打开等于把这个组合交给每一个不读设置页的用户。
5. **把工具结果全量写进会话历史**。理由：历史预算是 24000 字（`assistant/prompt.py:70`），一次 `fs_read` 就 20000 字；全量落盘会让**第二个回合**直接爆窗口，比现在的"什么都不留"更糟。R1 的摘要性痕迹是为了避开这个陷阱。
6. **把压缩阈值/轮数这类内部常量做成设置项**。理由：用户不知道 80 条意味着什么；多做三个开关只会让"设置页是不是又说一套"的既有风险变多（项目里已有专门的 SETTINGS-CHANGE-GATES 纪律在处理这类代价）。
7. **给助手加扮演/场景注入**。理由：`pet/assistant/prompt.py` 的段序契约明确"不注入 ROLEPLAY_GUIDE / 场景卡 / 扮演状态"，且播报侧有整段守卫（`agent_progress.validate_public_status`）在拦场景卡泄露。这是有意划的线，不要回填。

---

## 五、与外部参考的对照结论（只写有 URL 支撑的条目）

检索说明：本次计划做少量检索，但 **WebSearch 通道在本次会话里返回 HTTP 429（周配额用尽）**，改走直接抓取公开页面。以下每条都给出抓取到的 URL；抓不到的写"未找到可信来源"。

1. **dsh = DeepSeek Harness，公开可查，MIT，插件化（Cordis）。** 工具面是"包"而不是"内置清单"：`glob`/`grep`（自带 ripgrep 二进制）、`read`/`write`/`edit`/`read_image`、`bash`/`pwsh`（含持久 PTY 会话）、`terminal_*`、`ask_user_question`、`todo_write`、`exit_plan_mode`、`subagent`、`job_*`、`schedule_*`、`session_*`、`web_fetch`/`web_search` 等，并明确支持"超大结果溢出到 spill 存储"。来源：[deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)（README：`npx @deepseek-ai/dsh web`、开发者预览、MIT、插件生态）、[工具 Schema 目录](https://deepseek-harness.github.io/deepseek-harness/reference/tool-catalog)（本机对侧文件 `docs/tool-catalog.zh.md` 同源）。**对照结论**：肥鱼和 dsh 的**骨架是同一套思路**（一个收口 + 计划/审批/结果三段），但肥鱼的"成对能力"缺在**发现类工具**（glob/grep）与**结果溢出**上——正好对应 R4 与 R3。dsh 的 `todo_write` 是"会话所有的状态"，也就是 R2 想补的那一层；它说明这个能力在真实 harness 里是标配，不是过度设计。

2. **dsh 的工具执行流水线把「审批」做成 seam，而不是写死在循环里。** 顺序是：`tools/pre-execute` 瀑布（钩子/权限/沙箱）→ 单调守卫（只能拒绝或弃权）→ 需要时进 `ctx.approval` 一次性提示（**缺失或无法回答即拒绝**）→ `tools/execute`（超时/重试/度量）→ `fs/write-intent` 门 → `tools/post-execute`（接受/阻断/替换/加上下文）→ 唯一权威结果。来源：[工具执行流水线](https://deepseek-harness.github.io/deepseek-harness/reference/tool-execution-pipeline)。**对照结论**：肥鱼的执行点是 `ToolRegistry.run_stream`（`agent_tools.py:584`），顺序同样是"契约 → 闸 → 执行 → 收口"，两者可互相印证；差别是 dsh 把 **retry/timeout/metrics 放在 `tools/execute` 这一环**，肥鱼这一层**完全没有重试与超时**（对应 2.1 的"失败重试：半"）。这是可以直接照着补的一格，且不需要动核心循环。

3. **dsh 的压缩是一个带事务与计量的 seam，不是"把老消息折叠成一段话"。** 它用 `compaction/start` → `compaction/summary` → `compaction/end` 三个**只写日志**的事件括住一次压缩（中途崩溃表现为"遗留锁"，而不是假成功），摘要里带 `shadowedSeqs` 与被遮蔽内容的 token 估算；另有一个 `toolResultPruner` 专门按 Unicode code point 剪工具结果的中间段，并报告剪掉多少字符；token 计量由独立的 `ctx.tokenMeter` 单例拥有。来源：[压缩（compaction）子系统](https://deepseek-harness.github.io/deepseek-harness/reference/subsystems/compaction)。**对照结论**：肥鱼的压缩（`compaction.py`）在**语义**上做得很细（场景身份、covered 退役、在途锁、提交时比对场景），但**没有可重放的压缩事务、没有 token 计量、没有工具结果剪枝**。这解释了 2.5 里"花了多少"答不出来的根因：不是 UI 没做，是**内核没有计量**。R3 只做"预算对齐"是保守选择；要做计量就得引入一个类似 `tokenMeter` 的单一真源。

4. **Pi（`earendil-works/pi`，原 `badlogic/pi-mono`）走的是相反取舍：极简内核 + 扩展包，并且明确不自带权限系统。** 原文：Pi 是"minimal, extensible agent harness"，"skips features like sub-agents and plan mode"，"does not include a built-in permission system for restricting filesystem, process, network, or credential access. By default, it runs with the permissions of the user"，需要更强边界时靠容器/微 VM 扩展。它把能力拆成 `pi-agent-core`（agent runtime + tool calling）、`pi-ai`、`pi-tui`、`pi-durable`（durable conversation/task/document runtime）等包。来源：[earendil-works/pi](https://github.com/badlogic/pi-mono)（抓取后重定向到 earendil-works/pi）。**对照结论**：这反证了肥鱼的路线选择是对的——**桌面宠物用户不是开发者，授权层不能外包给容器**；肥鱼的确认卡 + 预算 + 指纹账本 + 工作区围栏在最"不该省"的那一层反而更厚。同时 Pi 的 `pi-durable`（持久 task/document runtime）也指向同一个缺口：**"跨回合的任务状态"是这类产品的公共需求**，也就是 R2。

5. **关于「Pi 社区里别人做的自建房」：未找到可信来源。** 我能确证的是 Pi 官方文档描述的扩展机制——用 extensions / skills / prompt templates / themes 定制，"Bundle them as Pi packages and share via npm or git"（同一 URL 同上）。但**没有抓到任何具名的、被广泛引用的中文"自建房"项目/仓库**，所以本文不给名字、不给链接，也不据此做任何结论。

6. **DeepSeek 近期开源的"推理/agent 框架"：可确认的是两个，且分工不同。** 组织仓库列表（45 个公开仓库）里与本题相关的是 **DeepSeek Harness**（agent harness，TypeScript，MIT）与 **DeepInfer**（"High-performance, large-scale inference framework for DeepSeek models"，Python）；其余是训练/推理底层库（DeepEP、DeepGEMM、DeepSpec、FlashMLA 等）。来源：[deepseek-ai 组织仓库列表](https://github.com/orgs/deepseek-ai/repositories?type=all)。**对照结论**：DeepSeek 的公开叙事是"**推理框架（DeepInfer）+ agent harness（dsh）**"两层，**没有**再额外的"agent 运行时/推理框架"第三样东西——所以本文档不引用"DeepSeek 官方开源 agent 推理框架"这类说法（找不到可信来源）。

---

## 六、交付证据

### 6.1 修改文件说明

本次为**纯调研审计**，产品代码零改动。

```
$ git status --porcelain docs/ASSISTANT-KERNEL-AUDIT-2026-10-26.md
?? docs/ASSISTANT-KERNEL-AUDIT-2026-10-26.md      # 唯一新增文件（本报告）

$ git diff --numstat -- docs/ASSISTANT-KERNEL-AUDIT-2026-10-26.md
（空：未跟踪文件不进 diff；本次对已跟踪文件的贡献 = 0 行）
```

- 新增：`docs/ASSISTANT-KERNEL-AUDIT-2026-10-26.md`（本文件）。
- 未修改：`pet/**`、`tests/**`、`tools/**`、`docs/INDEX.md` 一行未动（`docs/INDEX.md` 由主线统一登记，本次按要求不碰）。
- 工作树里那约 3000 行改动**不是本次产生的**（基线 `f999d77a` 上已存在）。

### 6.2 开销分析

- **新增运行时开销：0。** 没有任何产品代码、配置键、线程、定时器、网络或磁盘读写被加入或删除（`git status` 里 `pet/`、`tests/`、`tools/` 无本次改动）。
- **稳态开销：0 syscalls / 0 线程 / 0 网络 / 0 磁盘读**（相对基线）。本报告是静态 Markdown，只在 `ruff` 与 `pytest` 的目录扫描里被当成不存在的内容文件。
- **本机实测（可复现）**：
  - `python -m ruff check pet tests tools` → `All checks passed!`，wall clock **0.32 s**（Windows, Git Bash, Python 3.13.7；两次运行 0.30–0.33 s）。
  - `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py::test_c_line_structural_line_budgets -q -p no:cacheprovider` → 两次都是绿：首次 **1 passed in 26.85 s**（冷启动，含大量 import/字节码编译），复审时 **1 passed in 1.65 s**（同一台机、同一时段，热缓存）。该用例耗时与本次改动无关。
- **审计本身读盘的量**：只读代码与文档，无长驻进程；`git diff/status/grep/wc` 若干次，均为一次性命令行。

### 6.3 验证记录

| 命令 | 真实输出 | 结论 |
|---|---|---|
| `python -m ruff check pet tests tools`（03:10 左右，本次审计开始时） | `All checks passed!` | 绿（当时全树无语法/lint 问题） |
| `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py::test_c_line_structural_line_budgets -q -p no:cacheprovider` | `1 passed in 26.85s` | 绿 |
| `wc -l pet/app.py pet/modern_settings_dialog.py pet/overlay_shell.py pet/chat/widgets.py` | `4964 / 2687 / 6781 / 2568` | 结构预算余量：`4988-4964=24`、`2690-2687=3`、`6784-6781=3`、`2787-2568=219` |
| `python -m ruff check pet tests tools`（复审，写报告之后） | `All checks passed!`（exit 0） | 绿 |

**关于审计过程中出现过的一次瞬时红（如实记录）**：03:18:19 那一刻复审，`ruff` 报 `invalid-syntax: Unexpected indentation --> pet\music\lyric_controller.py:267:1`——该文件 `drop_reported_position()` 的方法体被清空、残留了别的方法的 `return`（`sed -n '258,272p'` 可复现）。该文件的 mtime 正是 `03:18:19`，**是同一工作树里另一批在途改动写到一半的中间态**（同批改动 03:15 还改了 `providers.py`）；8 秒后（`03:18:28`）那批改动自己把它写回，ruff 随即恢复全绿。本次任务只允许编辑一份 docs 文件，**我没有动手修它、也没有因此改任何断言**。

**红→绿说明**：本次**没有**产品代码改动，因此没有"先红后绿"的用例——按纪律不伪造一次。若采纳第三节 R1–R5，每条都写明了"先让它红"的测试文件与断言口径。

**没验证的东西（诚实边界）**：

1. **没有跑任何助手回合的实机端到端**（真要跑要真实 API Key + 真实网络 + 会真的写盘/跑命令），因此"工具痕迹不进历史导致跨回合失忆"是**读代码得出的结构结论**，不是实机复现；它的证据是 `panel.py:2439`（落盘字段）与 `providers.py:557`（planner 只吃 messages）这两处的必然推论。
2. **没跑全量 pytest**（按门禁要求只跑聚焦用例；全量由主线收口）。
3. **没有在真实 mixed-DPI / 多屏环境验证**任何 UI 结论（本文也不依赖这类结论）。
4. **外部检索不完整**：`WebSearch` 因配额 429 不可用，只抓到 4 个公开 URL；"Pi 社区自建房"具名项目**未找到**，按红线不作推测。
5. **工作树在审计期间仍在被别人改动**：`pet/chat/providers.py`（03:15）、`pet/music/lyric_controller.py`（03:18）。本文关于循环的描述按符号名引用，若那批改动继续动 `_tool_rounds`，行号需要重新核对。
6. **瞬时红已自行恢复**：`pet/music/lyric_controller.py` 在 03:18:19 短暂有语法错误（别的在途批次写到一半），03:18:28 由那批改动自己写回，复审 ruff 全绿；该文件我未触碰。

---

## 七、一句话总评 + 最该先做的三件事

**总评**：内核的**闸门与诚实度**已经比大多数同类玩具级 agent 更硬（不可信信封、红线闸、一次性授权绑快照、fail-closed 的免确认记录、审计与播报同源），但**工作记忆、计划层、上下文预算**这三根承重柱还缺，导致它只能做"一句话的活"。

**三件事（按顺序）**：
1. **R1 工具痕迹跨回合**（最便宜、直接解开"第二回合就失忆"的死结）。
2. **R2 最小任务账本**（把"长任务"从能力问题变成工程问题）。
3. **R3 三份上下文常量对齐 + 规划器双预算**（既省钱又不让关键信息被挤出窗口；顺带把 40~79 条那段"既不在请求也不在摘要"的黑洞堵掉）。
