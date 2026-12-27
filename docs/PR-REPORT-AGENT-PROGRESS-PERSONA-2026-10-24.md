# agent 干活过程的固定角色播报（progress persona）

> **基线**：`0be0addd`（4.5.0 总装 merge：跨屏坐标链专项进 main）
> **合流**：已 merge main `2220d276`（记忆 v2d 质量批 / 可逆遗忘 + Personal Agent 端到端验收集），
> 冲突只落在 `pet/chat/agent_tools.py` 一处，解冲突记录见 §六「合流」
> **分支**：`feat/agent-progress-persona`　**日期**：2026-10-24
> **范围**：11 个文件（实现 7、测试 1、文档 2、工具 1）——口径 `git diff --numstat 2220d276 HEAD`
> （合流后在 main 上跑同一句仍是这 11 个文件；`git diff --numstat main HEAD` 在合完之后自然为空）
> **关联**：`.scratch/personal-agent/SPEC-v4-progress-persona.md`（本地设计稿，gitignore）

## 一、核心特性

agent 真办事时，用户过去只看到零散、事后补发的工具状态串（`📁 正在读取文件：C:\...`），
既不带角色气质，又把绝对路径直接印在界面与会话文件里，而且状态是**工具返回后**才一次性
补上的。本次把「干活播报」做成一条独立通路：

- **固定角色、动态文案**：角色锚定社区共识的大肥鱼（DeepSeek 二创蓝色鲸鱼娘：贱兮兮/
  俏皮/傲娇/爱吐槽但心软靠谱），但**一句台词都没写死**——每句话由模型在本来就要发生的
  planner 回合里按真实工具事件现写，同一句套话不会在每步重复。
- **不新增 LLM 调用**：播报复用同一次 planner 请求的 `content` 字段，API 调用次数与
  状态行数量无关（回归测试逐条断言请求数）。
- **结构先行**：工具开始/成功/失败/拒绝/取消改成结构化事件（`ToolProgress`），`start`
  先于工具执行产出，「正在做」永远早于「做完了」。
- **失败不能装成功**：四种终态由本地结构化事件钉住；上一轮失败/拒绝之后不采用模型句子，
  高风险（执行/写文件/删记忆）不采用模型句子，模型没给则回落中性真实状态。

**红线 / 不变量**：`registry.run()` 的旧契约（`ToolOutcome` + 旧 `status` 元组）逐字不变；
`ChatMessage.activity` 仍是 `list[str]`，旧会话原样恢复；播报绝不阻塞工具执行（渲染异常
只丢这一行）。**本分支对 main 的净改动不含** `exec` 确认链（`agent_exec/*`、`exec_runtime`、
`exec_confirm`、`exec_card`）、`pet/scheduler/*`、`pet/chat/memory*.py`、会话存储；
`pet/chat/legacy_widgets.py`（经典界面）也没动，所以它不传 `status_guard`——播报照常，
只是不做扮演片段过滤。

> **合流口径（2026-10-24，别读错）**：本分支已把 main（`2220d276`，记忆 v2d 质量批 +
> Agent 端到端验收集）合进来，当前 HEAD 是 merge commit。**同一次合流里 main 侧确实改了**
> `pet/scheduler/*`、`pet/chat/memory.py`、`memory_recall.py`、`prompt.py`、`legacy_widgets.py`、
> `exec_runtime.py`、`exec_confirm.py`、`pet/agent_exec/*`——那些是 main 自己的提交，
> 不是本分支改的。所以「一行未动」只对本分支的净 diff 成立；要看本分支到底动了什么，
> 用 `git diff --numstat main HEAD`（下表数字即该口径）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_progress.py`（新） | +534 / −0 | 播报单一来源：固定角色卡 `FEIDA_YU_STYLE`、结构化 `ToolProgress`、模型句校验（`validate_public_status`：长度/绝对路径/场景卡片段/角色卡回声/括号心声配额）、渲染（有模型句子用句子，没有用中性事实）、合并与节流（同类连续成功合并、30 行上限、4 秒去重）、`line_bucket`（图标归类的唯一来源） |
| `pet/chat/agent_tools.py` | +77 / −9 | ① `ToolOutcome.detail`：**可上界面**的安全补充（结果计数/尺寸/状态码），正文与路径没有借这条通道泄露的路；② `ToolRegistry.run_stream`：先吐 `start` 再执行，末尾吐终态 + `ToolOutcome`，`run()` 改为消费它（旧契约不变、单一实现）；③ `planner_prompt` 末尾追加 `VOICE_PROTOCOL` + 角色卡；④ `AgentRuntime.status_guard` / `progress`，`build_agent_runtime(status_guard=)`（**不接收**私人 system prompt）。**合流后**这一栏的 +77/−9 是本分支叠在 memory v2d 之上的净增（见 §六「合流」） |
| `pet/chat/providers.py` | +36 / −7 | `_tool_rounds` 改用 `run_stream` + 逐条播报；解析本轮 `content` 并在上一轮无失败时采用为 `public_status`（挂在第一个工具的真实 `start` 事件上）；planner 仍关思考；取消/轮数上限文案不变 |
| `pet/chat/service.py` | +15 / −3 | `_Worker._emit_stopped`：真报过活儿才补「⏹ 已停下，这一轮没做完」一行再 `stopped_by_user`（播报异常只丢这句话） |
| `pet/chat/widgets.py` | +12 / −3 | 传 `status_guard`（仅在扮演开启时取 scene/cast，且只用于**拒绝**含它们的模型句子）；`_thinking_summary` 改用 `line_bucket`，新图标（✍️/👂/🖥️/❗/🚫/⏹…）算「调工具」而不是误报「联网检索」 |
| `pet/chat/agent_screen.py` | +3 / −2 | `screen_ocr`/`screen_look` 给 `detail`（「已识别 N 字」「已截图 W×H」），不改抓屏与配额 |
| `pet/chat/agent_exec_tool.py` | +16 / −1 | `exec_shell` 的 `detail` 由 `_exec_detail` 给（状态码 + 退出码，不含命令与正文）；不改确认/闸门/审计 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_chat_agent_progress.py`（新） | +478 / −0 | 21 条：start 先于执行、失败/拒绝诚实、旧 `run()` 契约、不阻塞（工具卡住时「正在做」已到消费端）、模型句子落到真实 start 且**不多发请求**、角色卡进 planner 而场景卡/私人 prompt 不进、角色卡是风格卡不是台词、越界句子回落、失败后不采用模型句子、高风险不采用、缺播报走中性、校验边界（含心声配额）、节流合并与上限、取消只在本报告过活儿时说话、隐私（路径/正文/长查询）、旧 activity 格式与恢复、面板摘要归类、`build_agent_runtime` 只带 `status_guard` |

### 未改动（有意，只对本分支净 diff 成立）

`pet/chat/exec_card.py`、`pet/chat/agent_write.py`、`pet/scheduler/*`、`pet/chat/memory*.py`、
会话存储（`session_store.py`）、`pet/chat/legacy_widgets.py`（经典界面分支不传
`status_guard`，播报照常、只是不做扮演片段过滤）。核验命令：
`git diff --numstat 2220d276 HEAD`（main 上的合入提交对 main 旧头的净 diff）——上表之外一行没有。

合流把 main 的记忆 v2d / 端到端验收一并带进来，所以**这几个目录在 workspace 里是有改动的**
（`pet/scheduler/service.py`、`actions.py`、`pet/chat/memory.py`、`memory_recall.py`、
`prompt.py`、`legacy_widgets.py`、`exec_runtime.py`、`exec_confirm.py`、`pet/agent_exec/*`）。
别把这些改动算到播报头上；它们的分支级验证见 §六。

## 三、实现要点

1. **播报的事实与口吻分离**：事实（阶段/工具/最小化目标/结果码/计数）来自
   `ToolRegistry.run_stream` 的结构化事件；口吻只来自模型那一句 `public_status`。
   事件是「钉住」的，句子是「装饰」的——句子永远盖不掉事件的结论。
2. **为什么挂在 `start` 上**：模型在「决定调用某个工具」的那一轮写的话，语义上就是
   「我这一步要做什么」。把它挂到该轮第一个工具的真实 `start` 事件上，既保证有事件
   兜底（没工具就没句子），也不给「用一句话描述结果」的幻觉留位置。
3. **失败与风险优先**：`previous_failed` 标记挡住「失败后立刻自吹」；`SOBER_TOOLS`
   （`exec_shell`/`fs_write`/`fs_edit`/`fs_undo`/`memory_forget`）直接不挂句子。
4. **括号心声 ≠ CoT**：planner 请求 `thinking_payload(force_disable=True)`，
   `reasoning_content` 一个字节都不进播报；心声是给用户看的人格化吐槽，硬配额
   「一条最多一对括号、括号内 ≤16 字」，超了就整句不用。
5. **旁路**：渲染 → `StreamEvent('status')` → `ChatService.activity` 全部
   `Qt.QueuedConnection`，GUI 忙时只是排队；一轮 30 行上限保证队列有界。

## 四、性能分析

**方法（可复现）**：`python tools/progress_persona_cost.py`（纯本地：无网络、无 Qt、不读配置）
环境：Windows 11 / Python 3.13.7 / 本机 2026-10-24

| 指标 | 实测 | 归属 |
|---|---|---|
| 播报协议段 `VOICE_PROTOCOL` | 202 字 | 新增输入 |
| 固定角色卡 `FEIDA_YU_STYLE` | 281 字 | 新增输入 |
| 每 planner 请求新增输入 | **486 字**（≈340–486 token，CJK 0.7–1 token/字） | 新增输入 |
| 1 / 2 / 3 / 5 轮工具调用 | +486 / 972 / 1458 / 2430 字 | 新增输入 |
| 每轮新增输出（`public_status`） | 样本 12–21 字，硬上限 60 字（≈10–40 token） | 新增输出 |
| 整条链路新增请求数 | **0**（2 次工具 + 1 次收口 + 1 次回答 = 4 个请求，与状态行数无关） | 无新增 |
| 渲染成本 | 1.1 µs/事件（10000 事件 / 11.1 ms） | 新增 |
| 校验成本 | 7.8 µs/次（15000 次 / 116 ms，含角色卡 16 字窗口回声检测） | 新增 |

**486 是怎么来的（口径写清，免得再被当成算错）**：追加到 planner 提示词里的是**一整块**
`f'\n\n{VOICE_PROTOCOL}\n{FEIDA_YU_STYLE}'` —— 协议段 202 + 角色卡 281 + 3 个连接换行
（块前空行 2、块内换行 1）= 486。两块文本裸和为 483，只算块内那一个换行是 484（本报告
初稿与成本工具早先都按 484 记，漏了块前空行）；交叉验算：真实注册表下
`len(planner_prompt)` = 910，把该块整段删掉后 = 424，**910 − 424 = 486**。
`tools/progress_persona_cost.py` 已改为直接量这一整块，输出自洽。

**结论**：① 稳态开销只在「这一轮要调工具」时发生——普通闲聊不走 planner 循环，增量为 0；
② 新增路径绝对成本 ≈ 每次工具调用 2 次微秒级渲染 + 每轮 1 次 8 µs 校验，触发频率 = 工具
调用轮数（默认上限 5）；③ **没有**新增系统调用/网络/磁盘/线程/定时器，播报只在既有工具
线程里拼字符串；④ 内存只是每回合一个 `ProgressNarrator`（字典/整数）与有界行缓冲
（≤30 行），会话落盘格式未变（`activity` 仍是字符串列表）。

## 五、实机运行记录

**本机真实环境**（Windows 11 / Python 3.13.7）跑本地探针（`.scratch/personal-agent/probe_progress_persona.py`，gitignore 脚手架）：本地
HTTP 假端点模拟 OpenAI 兼容服务（不是 mock 对象，走真实 `urllib` + SSE 解析），真实
`ToolRegistry` + 真实 `fs_list`/`fs_read` 打在临时目录上。

下面是**合流 main 之后**（merge commit 之后）重跑的**完整输出，未删行**
（`python .scratch/personal-agent/probe_progress_persona.py`，exit 0，34 行）：

```
--- 1) 成功：模型现写的人设播报 + 本地真实结果行
    正在判断是否需要使用工具…
    📁 桌面那格抽屉我先扒拉一下（才不是想干活呢）
    📁 看完目录 desktop
    📁 就一张纸条，本肥鱼勉为其难读一下
    📁 读完 note.txt
    已获取资料，正在组织回答…
    requests: 4
    planner system tail: 人格化反应，不是你真正的思考过程，不许写分析、不许每步都来一句。 | - 正式结果、失败、高风险动作（执行/写文件/删记忆）先说事实：不耍梗、不硬凹可爱、不许拿可爱盖住失败。 | - 只说你真做过/正在做/下一步要做的事；没发生的结果不许说成完成。
--- 2) 失败：结果行照实说失败，下一轮不采用模型那句
    正在判断是否需要使用工具…
    📁 我去把这份文件读出来
    ❗ 读取文件没成功：文件不在这里
    📁 正在查看目录：desktop
    📁 看完目录 desktop
    已获取资料，正在组织回答…
    requests: 4
--- 3) 高风险动作：不采用卖萌句（先说事实）
    正在判断是否需要使用工具…
    🖥️ 正在跑一条命令：git_status
    ❗ 跑一条命令没成功：没有这个工具
    requests: 3
--- 4) 越界（场景卡片段）：回落到中性真实状态
    正在判断是否需要使用工具…
    📁 正在查看目录：desktop
    📁 看完目录 desktop
    已获取资料，正在组织回答…
    requests: 3
--- 5) 模型没给播报：中性真实状态
    正在判断是否需要使用工具…
    📁 正在查看目录：desktop
    📁 看完目录 desktop
    已获取资料，正在组织回答…
    requests: 3
```

> 与初稿的差异：初稿 §五 摘录把第 2/4/5 条的「📁 看完目录 desktop」结果行漏掉了，
> 本次按实跑输出补齐；`planner system tail` 一行的末尾字串按实际截断写准
> （初稿是手抄）。行为结论不变。

**边界与失败路径**：上面第 2/3 条即「本该失败」的现场——模型在第二轮说了「读到了」，
但上一轮 `fs_read` 失败，播报没有采用那句话（第 2 条第二轮回落成「📁 正在查看目录：desktop」）；
`exec_shell` 未装配时如实报「没有这个工具」，卖萌句「本肥鱼这就去跑」没有出现在界面上。

**无法自动验证的部分（未验，别当已验证读）**：
- 真实 DeepSeek/智谱端点下模型是否稳定给出 `public_status`、口吻是否合社区共识——**未验**，
  本机没有可用凭据，探针用的是本地假端点（只验链路，不验模型行为）。
- 界面观感（气泡面板折叠/展开时人设句的排布、颜色、行高）——**未验**，只在离屏 Qt 下
  断言过控件文本，没有人工截图验收。
- 取消/停止在产品界面里的实际手感（`service._emit_stopped` 那一行什么时候出现）——
  只有单测覆盖，**没有真机点过**。

## 六、测试与验证

### 合流（merge main `2220d276`）

冲突只有一个真冲突，其余三处自动合并——**四处都逐文件复核过，不是「看着对」**：

| 文件 | 状态 | 保住的功能点 |
|---|---|---|
| `pet/chat/agent_tools.py` | **真冲突**（`forget` 里 4 行对撞） | main 侧全保：① 凭据拒写归因（`store.last_reject == REJECT_CREDENTIAL` → `memory_credential_rejected`，文案不点名原文）；② 拒写/锁冲突时 `status` 不带正文（`('🧠 正在记住这件事…',)`）；③ `forget` 软删语义（`is_archived` → 「这条已经忘掉了」幂等成功、不落盘、`FORGET` 不真删）。本分支全叠上：`ToolOutcome.detail`、`run_stream`（`start` 先于执行 + 终态）、`VOICE_PROTOCOL`/角色卡、`AgentRuntime.status_guard`/`progress`。解出来的 `forget` 是 main 的 `found/is_archived` 结构 + 本分支「没这条」那支的 `detail='记忆里没有这条'`；main 删掉的 `_clip` 全仓已无引用（`grep` 复核） |
| `pet/chat/widgets.py` | 自动合并**无误** | main 侧 `reject_notice` 分派两处都在（`_handle_remember_command`、`_pin_bubble`，凭据拒写与锁冲突分开说、不回显正文）；本分支 `status_guard=(roleplay_scene, roleplay_cast)`（第 2732 行）与 `line_bucket`（第 775 行）也都在 |
| `tests/test_agent_tools.py` | 自动合并**无误** | 本分支没改过这个文件，main 的 v2d 软封存测试（`test_memory_forget_soft_archives_entry`、幂等重忘、`test_memory_forget_unknown_text_reports_no_match`）完整落地，没有整边覆盖 |
| `docs/INDEX.md` | 自动合并**无误** | 两份条目都在：main 的 `AGENT-ACCEPTANCE.md` 新行 + `ACCEPTANCE_TESTS.md` 行改写，本分支的 `PR-REPORT-...-2026-10-24.md`（第 149 行）；`grep` 各命中 1 |

### 门禁（合流后，本 worktree 实跑）

| 门 | 命令 | 结果 |
|---|---|---|
| 聚焦（任务指定七件） | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_chat_agent_progress.py tests/test_agent_tools.py tests/test_agent_tools_loop.py tests/test_agent_screen.py tests/test_agent_exec_tool.py tests/test_architecture.py tests/test_pr_report_discipline.py` | **392 passed, 1 skipped**（22.00s） |
| 合流带入的 memory/exec/scheduler 族 | `pytest -q tests/test_chat_memory.py tests/test_memory_v2d_quality.py tests/test_chat_compaction.py tests/test_chat_memory_extract.py tests/test_agent_exec_runtime.py tests/test_agent_exec_coordinator.py tests/test_agent_exec_confirm_ui.py tests/test_scheduler_service.py tests/test_scheduler_tools.py tests/test_memory_bench_v2d.py tests/test_chat_thinking_web_search.py` | **364 passed**（36.24s） |
| 合流带入的界面/对话族 | `pytest -q tests/test_agent_context_bridge.py tests/test_chat_history_paging.py tests/test_chat_markdown.py tests/test_chat_roleplay.py tests/test_chat_session_list_light.py tests/test_chat_shared_behavior.py tests/test_chat_subsystem.py tests/test_chat_themes.py tests/test_chat_window_lifecycle.py tests/test_chat_timeline_scroll.py tests/test_agent_acceptance_runner.py` | **398 passed, 1 skipped**（48.47s） |
| 静态检查 | `ruff check pet/ tests/ tools/` | All checks passed |
| 空白/冲突残留 | `git diff --check` | 干净（无输出） |
| 全量（main 上实跑，无 `-x`） | `python -m pytest -q` | **10635 passed, 18 skipped, 1 failed**（36:13）——唯一红是 **main 既有**的 `tests/test_ci_workflows.py::TestPrTestCaptureAndFailureDiagnostics::test_prefix_diagnostics_covers_first_file_to_config_schema_range`，与本分支无关（证明见下） |
| 合入 main 后重跑（同一组七件） | 同第一行的命令，cwd 换成 `D:/dsh-pet-wt-main` | **392 passed, 1 skipped**（20.19s）；`ruff` All checks passed；`git diff --check` 干净 |

**那条全量红不是本分支的**：断言内容是「CI `--prefix` 诊断清单的起点 = 收集序首个测试文件」，
main 自己新增了 `tests/test_agent_acceptance_runner.py`（提交 `4389bc0b`，端到端验收集），
它按文件名排序落在 `test_agent_context_bridge.py` 之前，而 workflow 里的前缀清单没跟着改。
在临时 worktree 里 checkout main 的**合流前旧头** `2220d276` 单跑该用例，同样失败：

```
$ git worktree add /tmp/wt-premerge 2220d276 && cd /tmp/wt-premerge
$ QT_QPA_PLATFORM=offscreen python -m pytest -q \
    "tests/test_ci_workflows.py::TestPrTestCaptureAndFailureDiagnostics::test_prefix_diagnostics_covers_first_file_to_config_schema_range"
E         - test_agent_context_bridge.py
E         + test_agent_acceptance_runner.py
1 failed in 22.60s
```

修法（**本轮未做**，不在交接单范围内）：把 `.github/workflows/` 里那一步 `--prefix` 清单的
起点改成 `tests/test_agent_acceptance_runner.py`（保持升序、终点仍是 `test_config_schema.py`）。

分支级（合流前，历史记录，未重跑）：`tests/test_chat_agent_progress.py` 21 passed；
`tests/test_agent_tools_loop.py + test_chat_thinking_web_search.py + test_agent_tools.py +
test_memory_v2c_semantic.py` 107 passed/1 skipped；`test_agent_screen.py +
test_agent_exec_tool.py + test_agent_context_bridge.py + test_agent_exec_card.py` 79 passed；
`test_chat_history_paging.py + test_persona_template*.py + test_persona_presets.py` 28 passed。

## 七、已知限制与后续

- **全量已跑（main 上，36:13）**：`10635 passed, 18 skipped, 1 failed`。唯一红是 main 既有的
  `test_ci_workflows.py::...prefix_diagnostics...`（证明与修法见 §六），**不是本分支引入的**；
  本分支相关三族（392 + 364 + 398）全绿。
- **真实端点与人工观感未验**：见 §五 的三条「未验」。
- `web_only` 路径（只挂联网搜索、没有 agent 运行时）没有角色卡通路，播报仍是中性行。
- 经典界面 `pet/chat/legacy_widgets.py` 未传 `status_guard`。
- 角色卡 + 播报协议段每轮 planner 请求都会带（合计 486 字）。可选优化：只第 0 轮带卡、后续轮给一句短提醒。
- **一次性流式 tool-call 架构不建议本轮改**：会同时动 DeepSeek 思考模式的
  `reasoning_content` 回传约束、审计/确认链、以及「会话只存正文 + activity」的存储格式，
  应作为独立议题先把工具轨迹持久化定下来。

## 八、风险与回滚

- 影响面：`pet/chat` 的工具循环与气泡面板；不新增配置键、不迁移数据。
- 风险：播报风格偏主观，若模型不配合会大量回落中性行（功能不坏，只是不够可爱）。
- 回滚：两档——① 退整支：`git revert -m 1 <merge-commit>`；② 只退播报实现：
  revert `b2fe08ef`（播报主体）。另两个收尾提交（`204cffce` 报告日期、`1dfa6085`
  文案 30→60 + 成本口径）只动文案与文档，可单独保留。`ChatMessage.activity` 格式未变，
  旧会话与新会话互相可读，无残留状态。
