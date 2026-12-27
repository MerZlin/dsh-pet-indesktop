# `ask_user` 接上界面：问题卡 / 等待态 / 停止 / 原因码人话

**日期**：2026-10-31（本机 `date` 实测 `Fri Oct 30 06:5x–07:1x 2026`；文件名按任务书指定日期）
**工作树**：`D:/dsh-pet-wt-pipe`（**不是 git 仓库**：增删行数由开工前 `cp` 到
`.scratch/ask-ui/baseline/` 的同名文件 `diff -u` 逐文件得出，脚本与原始输出都在
`.scratch/ask-ui/`）
**范围**：把上一批已经交付的 `ask_user` **内核**接到界面上——注入呈现器、问题卡、
等待态、停止按钮的 0 延迟取消通道、原因码人话。**内核语义一个字节都没改**（
`pet/chat/agent_ask.py` 只被读取与调用），零新增偏好键 / 设置项 / 依赖 / 线程。

## 摘要

上一批的实况是：`ask_user` 在助手里挂着、模型能看见、**每次调用都拿到一句
`ask_no_surface`**——因为没有任何装配点注入呈现器（`AgentRuntime.ask_user` 默认
`None`）。本批把它接到界面上，只做四件事：

1. **注入**：`_send_text` 每回合建一个 `_AskUserBridge(QObject)`（`asked = Signal(object,
   object)`，显式 `QueuedConnection`）交给 `turn.prepare_turn(ask_user=...)`。工具在
   **worker 线程**上被调用，桥只做「一次排队 emit + 立刻返回」，建卡全部发生在 GUI 线程
   ——跨线程不建任何 Qt 对象。
2. **问题卡**：`pet/assistant/ask_card.py` 里一张 `AskUserCard`——正文 + 可点选项
   （描边按钮，不是实心色块）+「算了，先按你的理解做」+「最多等你 N 秒；点一个选项，或
   直接在下面输入框回答」。用户点选项、或者**直接在输入框打一句话回车**都行（后者不是
   新回合、也不是忙时插话）。
3. **等待态**：状态行写「等你回答 · 最多 N 秒」（**不是**「正在执行」/「正在处理」），
   停止键保持可用（它就是取消入口，接 `agent_ask.cancel_pending`）。
4. **原因码人话**：十个 `CODE_*` 每个有一句中文，面板在**上屏与落盘之前**替换掉播报行里的
   英文码（与计划模式的 `plan_mode.readable_step` 同一处、同一手法），并把那条播报的
   动作名从「调用工具」改成「提问」。

**票跟着回合走**：答了 / 超时 / 「算了」/ 停止 / 回合终态 / 换会话 / 关窗——七条收口路径
都关门，界面上不会留一张对着死回合的卡；反过来，一条都不关也不会挂死（内核自己会超时或
被取消收口），只是会白等满预算。

**红线的机器证据**：`tests/test_assistant_ask_ui.py` 15 条。其中一条是**真回合**——
真 `ChatService`（QThread）→ 真 `OpenAICompatibleProvider` 工具循环 → 真
`ToolRegistry`/`ask_user` → 真面板：脚本化端点只有在第二次规划请求里真的读到
「用户回答：红」时才放行，最后一句「好，就叫「红」。」真的回到面板上。

## 修改文件说明

| 文件 | 增删 | 说明 |
|---|---|---|
| `pet/assistant/ask_card.py` | **新增 361 行** | 界面件：`AskUserCard`（正文 + 选项池 + 「算了」+ 提示行 + 收尾只读化）、`CODE_TEXTS`（十个原因码 → 中文）、`readable_step`（播报行改写）、`waiting_hint` / `resolved_text`。**零定时器、零动画、零阴影**，色值全部取自 `theme` |
| `pet/assistant/panel.py` | **+266 / −2**（6584 → 6848 行） | `_AskUserBridge`（1 处新增类）；`__init__` 三件接线物 + 单发截止定时器；`send_message` 的「这句话就是那句回答」分支；`_send_text` 注入；`_on_activity` 过一遍 `readable_step`；`stop_message` 接 `cancel_pending`；`_set_busy(False)` / `_clear_bubbles` / `_supersede_in_flight_turn` 三处收口；新增 14 个方法（`ask_presenter` / `ask_card` / `ask_pending` / `_make_ask_bridge` / `_on_ask_question` / `_ensure_ask_card` / `_drop_ask_card` / `_on_ask_option_clicked` / `_on_ask_dismissed` / `_answer_ask` / `_on_ask_deadline` / `_resolve_ask_card` / `_interrupt_ask` / `_close_ask_surface`）；`ask_card_mod` 一个 `lazy_module` |
| `pet/assistant/turn.py` | **+8 / −0** | `prepare_turn(..., ask_user=None)` → `build_agent_runtime(ask_user=ask_user)` + 参数文档 5 行。**默认 `None` ⇒ 聊天窗 / 角色扮演 / 调度器 / 全部既有调用点逐调用不变** |
| `pet/assistant/assistant_styles.qss` | **+78 / −0** | 「等你回答」段：卡=浅底 `SIDEBAR_SOFT` + 1px `BORDER` + `RADIUS_CARD`；选项=描边按钮 + `RADIUS_FIELD`；「算了」=降级动作；三处 `:disabled` / `:hover` / `:focus`。**无整面色块、无新色值** |
| `tests/test_assistant_ask_ui.py` | **新增 661 行 / 15 条** | 红线 1–5 + 等待态文案 + 不轮询 + `/stop` 不被吞 + 「算了」+ 真回合端到端 + 12 条命令未动 + 问题卡不打扰计划卡 |
| `docs/PR-REPORT-ASK-UI-2026-10-31.md` | **新增** | 本文件 |
| `docs/INDEX.md` | **+1 行** | 「PR 报告存档」段首行 |

**一行未改**（可核）：`pet/chat/agent_ask.py`（内核语义，只接不改）、
`pet/chat/agent_tools.py`、`pet/chat/agent_progress.py`、`pet/assistant/task_log.py`、
`pet/assistant/settings.py`、`pet/assistant/cards.py`、`pet/assistant/commands.py`、
`pet/assistant/plan_card.py`、`pet/assistant/theme.py`、`pet/agent_link/**`、
`tests/test_architecture.py`，以及四个骨架行预算文件
（`pet/app.py` 4965 / `pet/overlay_shell.py` 6792 / `pet/chat/widgets.py` 2650 /
`pet/modern_settings_dialog.py` 2687，`test_c_line_structural_line_budgets` 与另外两条
预算用例 **3 passed**）。

### 1.1 三条接线 ⇄ 一条用例

| 接线 | 位置 | 用例 |
|---|---|---|
| 每回合注入呈现器 | `_send_text`（`ask_user=ask_bridge`） | `test_a_question_reaches_the_screen_and_the_chosen_option_goes_back`（**从 `panel._active_runtime.ask_user` 读呈现器**，见 §3.2 的变异 A） |
| 选项 / 自己打字 → 回答回传 | `AskUserCard.answered` + `send_message` 分支 | 同上 + `test_answering_in_the_composer_is_not_a_new_turn` |
| 等待态文案 | `_on_ask_question` 的 `_set_state` | `test_the_waiting_state_does_not_pretend_to_be_working` |
| 0 延迟取消 | `stop_message` → `_interrupt_ask` → `cancel_pending` | `test_the_stop_button_interrupts_the_wait_without_hanging`、`test_slash_stop_is_not_swallowed_as_an_answer` |
| 超时 → 没等到回答 | `_ask_timer`（单发）→ `_on_ask_deadline` | `test_a_timeout_is_shown_as_no_answer_rather_than_silence` |
| 原因码 → 中文 | `_on_activity` → `ask_card.readable_step` | `test_every_reason_code_has_a_chinese_sentence`、`test_no_reason_code_reaches_the_conversation` |
| 没人接仍拒绝、不弹卡 | `prepare_turn` 默认 `None` | `test_without_a_presenter_it_still_refuses_and_no_card_appears`、`test_prepare_turn_injects_a_presenter_only_when_one_is_handed_in` |

### 1.2 七条收口路径（票的存活期 = 回合的存活期）

| 触发 | 调用 | 结论（工具侧） |
|---|---|---|
| 用户点选项 / 打一句话 | `_answer_ask` → `ticket.answer(文本)` | 拿到回答，回合继续 |
| 用户点「算了」 | `_on_ask_dismissed` → `ticket.close('用户点了「算了」')` | `ask_surface_closed`，回合继续 |
| 自己等超时 | `_on_ask_deadline`（**不关门**，只把卡改成事实） | `ask_timeout`（真的等满预算） |
| 用户按停止 / `/stop` | `_interrupt_ask` → `cancel_pending(event)` + `ticket.cancel()` | `tool_cancelled`（与其它协作式工具同一套） |
| 这一轮结束（完成/失败/停止） | `_set_busy(False)` → `_close_ask_surface` | `ask_surface_closed` |
| 换会话 / 清屏 | `_clear_bubbles` → `_close_ask_surface` | `ask_surface_closed` |
| 关窗 | `_supersede_in_flight_turn` → `_close_ask_surface` | `ask_surface_closed` |

**超时那一条为什么不自己关门**：`ticket.close()` 会让内核看到 `closed` 而不是
`ask_deadline` 到期，结论码就从 `ask_timeout` 变成 `ask_surface_closed`（用户看到的是
「卡片被撤下」，而不是「没等到回答」）。所以面板只改界面上的事实，关门交给内核对预算的
判定。竞态窗口是内核那一片退避重检（≤250 ms），期间按钮早已禁用，点不出第二个答案。

### 1.3 既有断言：改写 0 处、删除 0 处

本批**没有修改任何既有断言**（也没有删任何一行既有代码语义——`panel.py` 那 2 行删除是把
`bubble.add_step(plan_mode_mod.readable_step(text))` 拆成两行，逐字节等价的那一半仍在）。

### 1.4 一个"看起来越界"的地方：`ask_card.readable_step` 的语义

`pet/chat/agent_progress.py` 的 `reason_text()` 对**形态安全但未登记**的码会原样返回
（`^[a-z0-9][a-z0-9_.-]{0,47}$` 全部放行），所以 `ask_no_surface` 本来是**真的会直接上屏**
的。那个文件不在本批的允许清单里，所以替换点放在 `panel._on_activity`（上屏与落盘之前的
唯一一处），与计划模式 `plan_mode.readable_step` 完全同一手法、同一位置。哪天有人把十个
码补进 `agent_progress.REASON_TEXT`，本替换自动变 no-op（只找得到码时才替换），**两批不会
打架**。

## 性能分析

> 全部在本机（Windows 11 / Py3.13.7 / 16 核）、`QT_QPA_PLATFORM=offscreen` 实测。
> 脚本 `.scratch/ask-ui/bench.py`（一次性度量，不进产品、不进用例集），原始输出
> `.scratch/ask-ui/bench-final.log` 与三轮 `.scratch/ask-ui/bench-run-3x.log`。
> **本机 `time.process_time` 的粒度是 15.625 ms**（与 `PR-REPORT-CPU-DRAW-3` 同一台机器、
> 同一结论），所以 CPU 只能在"多个粒度"上比较，单次微秒级差值读不出来。

### 2.1 稳态：一次「问 + 答」的各段单价（实测）

| 口径 | n | 中位 | 均值 | p95 |
|---|---:|---:|---:|---:|
| `bridge.present()`（工具线程上那一次调用：一次排队 emit） | 2000 | **1.80 µs** | 1.83 µs | 2.00 µs |
| **问题卡上屏**（GUI 线程建卡 + 布版 + 强制重绘一次） | 120 | **4.82 ms** | 4.95 ms | 6.52 ms |
| 工具线程 → 卡真的出现在屏上（含排队投递与事件循环延迟） | 60 | **5.32 ms** | 5.61 ms | 8.60 ms |
| **回答回传**：点下选项 → 工具线程拿到回答 | 60 | **2.70 ms** | 2.82 ms | 4.20 ms |
| 对照组：纯内核一次「问 + 同步答」（不含界面） | 5000 | 9.79 µs | — | — |

读法：

- **投递是免费的**（1.8 µs，就是一次 `QMetaObject` 排队 emit），工具线程在
  `present()` 里花的钱可以忽略；真正的钱全在 GUI 线程那一次建卡上屏（4.8 ms 中位）。
- **上屏 4.8 ms 是什么构成的**（同一次测量里能分开的部分）：`AskUserCard` 从零建
  5 个控件 + 3 个选项按钮 + 三层布局 + 一次 `style().unpolish/polish` + 一次 `grab()`
  强制真正画一遍。**这是"一张卡从零出现"的一次性成本**，不是每帧成本：等待期间没有任何
  重绘（见 §2.2，10 秒里 0 次截止定时器唤醒、0 次额外渲染）。
- **回答回传 2.7 ms** 里有 1 次 `ticket.answer()`（`Event.set()`，内核侧微秒级）与工具线程
  被唤醒后的收尾；与 4.8 ms 的上屏同一量级，所以"点一下要等多久"由 Qt 事件循环与线程唤醒
  决定，不由内核决定（内核 9.79 µs）。
- **结论**：一次提问的**新增**成本是"上屏一次 4.8 ms + 回传一次 2.7 ms"，与一个气泡渲染
  同量级（既有 A4 的代码块/气泡用例也是毫秒级）；稳态（不提问）**0**。

### 2.2 等待期间没有轮询空转（实测，含对照组）

10 秒挂起，其间跑**真的 Qt 事件循环**（`QEventLoop.exec()`，不是测试里的 `processEvents`
紧循环）：

| 指标 | 实测 |
|---|---|
| 挂起时长 | **9.992 s** |
| 挂起期间进程 CPU 增量 | **15.625 ms**（= 正好一个粒度） |
| 对照组（同样 10 秒的**空**事件循环，没有任何提问在等） | **15.625 / 46.875 / 46.875 ms**（三次运行） |
| 三轮实测（挂起 vs 对照） | (15.625 vs 15.625)、(15.625 vs 46.875)、(15.625 vs 46.875) ⇒ **挂起从不超过对照** |
| 内核退避重检次数 | **40–41 次 / 10 秒 = 4.00–4.10 次/秒**（与内核报告 4.09 次/秒一致） |
| **面板那次截止定时器的唤醒次数** | **0**（单发定时器还没到点） |
| 等待期间状态行 | 「等你回答 · 最多 40 秒」 |
| 回答回传（10 秒挂起之后点一下） | **3.17 ms** |
| 收尾后 `pending_count()` | **0** |

结论：**面板这一侧唯一会醒来的东西是一个单发定时器**（到点只醒 1 次，用例
`test_waiting_is_one_deadline_timer_not_a_poll_loop` 断言 `isSingleShot()`、等待中
`isActive()`、到点后 `isActive() is False`、以及 1 秒等待里探针 ≤24 次）。**没有任何
`QTimer` 周期任务、没有 `processEvents` 紧循环、没有 sleep 轮询**——等待本身挂在工具的
`threading.Event` 上（`Event.wait(切片)`，内核侧 0 CPU）。

### 2.3 新增路径成本、频率、资源（逐条回答）

- **触发频率**：只有模型真的调用 `ask_user` 时才付这 4.8 ms/2.7 ms；不调用 = 0。一次
  提问在用户看来是"等人"，所以这 4.8 ms 相对用户思考时间完全可以忽略。
- **新增系统调用**：0（无 `open`/`stat`/socket）。**新增网络**：0。**新增线程**：0
  （工具线程是 provider 本来就有的那一条）。**新增定时器**：**每条提问 1 个单发
  `QTimer`**（面板级，复用一个对象，`start()` 重置），不是每条一个对象、更不是周期任务。
- **磁盘**：0 写入（问题与回答都不落盘；回答随工具结果进模型上下文，与其它工具结果同一
  口径）。**内存**：一张卡的一次性控件（3 个选项时约 20 个 QObject + 一个字串），回合
  终态随卡一起 `deleteLater()`；无累积（`pending_count()==0`、`_ask_ticket is None`）。
- **跨线程**：唯一新增的是排队信号（`Qt.QueuedConnection`，显式指定）。工具线程不建任何
  Qt 对象、不读 GUI 状态。

### 2.4 估算（**不是实测**，标明）

- 三档窗口下的上屏成本差异未单独测（只在 940×680 上量的 4.8 ms）；选项越多越贵，估算
  每多一个选项 ≈ +0.3–0.6 ms（建按钮 + 布版），6 个选项上限约 6 ms —— **估的**。
- 生产环境（`QT_QPA_PLATFORM=windows`，真 GPU 合成）的上屏会比 offscreen 快或慢多少：
  没测。
- 高 DPI（1.5×/2×）下的上屏成本：没测。

## 实机运行记录

### 3.1 先红后绿

1. **先写用例**（15 条），在**未实现**的工作树上跑：

   ```
   $ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_ask_ui.py
   AttributeError: 'AssistantPanel' object has no attribute 'ask_presenter'
   ...
   15 failed in 6.28s
   ```

   存档：`.scratch/ask-ui/red-01-tests.log`（486 行，逐条都是 `ask_presenter`
   / `ask_card` / `ask_card` 模块缺失这类"机制不在"的错误，不是断言写错）。

2. **实现之后**：

   ```
   $ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_ask_ui.py -v
   tests\test_assistant_ask_ui.py ...............                           [100%]
   15 passed in 7.93s
   ```

   存档：`.scratch/ask-ui/green-01-tests.log`。

### 3.2 变异检验（把机制故意打坏，证明用例真的会红）

四次变异，每次只改一处、跑完立刻还原（`md5sum` 核对还原成功），输出逐份存档：
`.scratch/ask-ui/mutation-{A,B,C,D}.log`。

| 变异 | 结果 |
|---|---|
| **A**：`_send_text` 不把 `ask_user=ask_bridge` 传给 `prepare_turn`（呈现器不注入） | **10 failed / 5 passed**（红的包括那条真回合端到端：端点侧如实记录 `工具结果里没有用户的回答`） |
| **B**：`stop_message` 不调 `_interrupt_ask`（停止不接 `cancel_pending`） | **2 failed**（超时预算内工具没返回 ⇒ 挂死判定 + `/stop` 那条） |
| **C**：`readable_step` 不翻译（原因码原样上屏） | **2 failed**（十个码的中文表 + 真实链路里 `ask_` 前缀上屏） |
| **D**：等待期状态行写成「正在执行」 | **1 failed**（`test_the_waiting_state_does_not_pretend_to_be_working`） |

**A 这一条抓到了本批自己的一个自欺测试**：第一版的 7 条面板级用例是拿
`panel.ask_presenter()`（面板自己的字段）去建注册表的——**即使面板根本没把它注入回合，
那 7 条也照样绿**。改成从 `panel._active_runtime.ask_user`（面板**真的交给派发**的那一个
运行环境）读呈现器之后，变异 A 才杀掉它们。

### 3.2b 过程中的一次自伤与修复（如实记录）

第二批变异检验时，我把「还原文件」用的快照写成 `Path.write_text()` 产物（Python 在
Windows 上把 `\n` 转成 `\r\n`），再用 `cp` 覆盖回去 ⇒ **`panel.py` 与 `ask_card.py`
两个文件当场变成全 CRLF**（6848/361 行全部 CRLF）。本人是在核对 `md5sum` 与
`\r\n` 计数时发现的，随即用 `bytes.replace(b'\r\n', b'\n')` 逐字节改回 LF 并复跑
（两文件现在 CRLF = 0；与基线的 `diff -u` 仍然只有本批那 2 行删除）。
**这件事没有进交付物**（行数、语义、用例结果都与事故前一致），但它说明"还原快照"必须
用字节拷贝而不是文本写入 —— 记在这里供后续批次避坑。

### 3.3 验收命令与真实输出

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_ask_user.py tests/test_assistant_panel.py tests/test_assistant_slash_ui.py \
    tests/test_assistant_plan_ui.py tests/test_assistant_rewind_ui.py tests/test_architecture.py
290 passed in 79.55s (0:01:19)
```

**最终交付态总跑**（新用例 + 上面六件套 + 报告纪律）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_ask_ui.py tests/test_agent_ask_user.py tests/test_assistant_panel.py \
    tests/test_assistant_slash_ui.py tests/test_assistant_plan_ui.py \
    tests/test_assistant_rewind_ui.py tests/test_architecture.py tests/test_pr_report_discipline.py
710 passed in 87.05s (0:01:27)
```

最后两处**纯注释/文档**修整（改正一处措辞、把"六条收口"改成如实的"六条关门 + 超时不关门"）
与测试里补的两条 `ask_pending()` 断言之后，单独复跑新用例：**15 passed in 8.06s**；
`ruff check pet/assistant/panel.py tests/test_assistant_ask_ui.py` → `All checks passed!`。

**行尾事故修复之后的复跑**（见 §3.2b）：新用例 + 计划卡用例 **26 passed in 10.34s**，
`ruff check pet/assistant/ tests/test_assistant_ask_ui.py` → `All checks passed!`，
`python -m compileall` 两文件语法通过，`panel.py` / `ask_card.py` 的 `\r\n` 计数均为 **0**。

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_visual_tokens.py tests/test_assistant_guards.py tests/test_assistant_slash_commands.py
142 passed in 17.93s
```

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_tools.py tests/test_agent_tools_loop.py
121 passed, 1 skipped in 11.11s
```

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_architecture.py -k budget
3 passed, 18 deselected in 1.86s

$ python -m ruff check pet/assistant/
All checks passed!
$ python -m ruff check tests/test_assistant_ask_ui.py .scratch/ask-ui/bench.py .scratch/ask-ui/shots.py
All checks passed!
```

`test_assistant_visual_tokens.py` 是本批 QSS 的机器判据（色值只取自色板、字号 ≥12、圆角
只取既有档位、描边只取一族、对比度 ≥4.5）：**新增的 9 条规则全部通过**，没有为它改一行判据。

### 3.4 视觉证据（`QT_QPA_PLATFORM=windows`，三档 × 四态 = 12 张，**逐张看过**）

目录：`.scratch/assistant-45-completion/ask-ui-2026-10-31/`（脚本
`.scratch/ask-ui/shots.py`，每次截图都从**干净**的配置目录开始，不带上一次没跑完的回合）。

| 文件 | 逐张看过的结论 |
|---|---|
| `01-question-waiting-{860x580,940x680,1200x800}.png` | 卡在消息流尾部；标题「等你回答」、正文、三个描边选项、一句「算了，先按你的理解做」、提示行「最多等你 120 秒；点一个选项，或直接在下面输入框回答。」；状态行「● 等你回答 · 最多 120 秒」，**停止键（红圈）在**；浅底 + 细线、无整面色块、无阴影；860 档不挤（卡完整可见）、1200 档内容列 760 居中 |
| `02-composer-answer-*.png` | 输入框里正在写「叫「肥鱼 2026 秋」，草稿那版别用」，发送键点亮，卡与状态行不变（"也可以自己打字回答"这条路的现场） |
| `03-after-stop-*.png` | 按下停止的当下：卡标题变「这一问结束了」、三个选项与「算了」全部变灰（描边退回 `BORDER`/`BORDER_SOFT`）、提示行「这一轮停了，问题不用再答」；状态行「● 正在停止…」 |
| `04-timeout-*.png` | 真的等满 2 秒之后：卡「这一问结束了」+「没等到回答，这一问已经结束」，选项变灰；状态行「● 没等到回答 · 按最合理的理解继续」 |

三档的中文字形正常（不是方块、不是空白），问题卡在 860×580 最小档也没有被输入区/状态行
挤掉；1200×800 档沿用了 A1 的 760 内容列（卡不拉伸到整窗）。

### 3.5 端到端（真引擎、真工具循环、真面板）

`test_a_real_turn_keeps_going_after_the_answer`：本地脚本化 OpenAI 兼容端点
（`127.0.0.1`，不联外网）+ 真 `ChatService`（QThread）+ 真
`OpenAICompatibleProvider._tool_rounds` + 真 `ToolRegistry`/`ask_user` + 真
`AssistantPanel`。断言链：卡上屏 → 点「红」 → 第二次规划请求的工具消息里出现
「用户回答：红」 → 回合正常结束 → 回复「好，就叫「红」。」在气泡里 → 成功那一问的播报行
「收到回答」在步骤条里 → 卡已摘掉 → `pending_count()==0`。三条请求往返，整条用例 3.6 s。

### 3.6 没有做的验证

- **真机 `python -m pet`**：任务书禁止（不覆盖 `D:/dsh-pet`、不跑产品入口）。所有证据
  都来自进程内的真面板 + 真引擎，没有经过应用外壳（托盘/桌宠/overlay）。
- **全量 pytest**：任务书禁止（主树正在跑全量）。本批跑的是验收六件套 + 三个相邻切面。
- **已知 flake 的两条**（`test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover`
  / `test_fix_completed_queued_then_stop_still_keeps_the_supplement`）：本批的验收命令里
  没有它们（它们在 `test_assistant_s6.py`），未复跑。
- **高 DPI / 暗色主题**：没测（本批没改色板，QSS 只引既有令牌）。

## §4 未做 / 已知限制

1. **播报表与原因码表仍是"面板侧兜底"**：`pet/chat/agent_progress.py` 的 `TOOL_SPECS`
   里没有 `ask_user`（那条播报的动作名是默认的「调用工具」，`reason_text` 对 `ask_*` 原样
   返回）。本批在面板侧替换掉码与动作名，但**开始那一条**（「🛠 正在调用工具」）没改——
   它在问题卡出现之前就上屏了，面板此刻还不知道那是提问。补 `agent_progress` 是下一批的
   事（那个文件不在本批允许清单）。
2. **一问一答，没有多问并列**：内核 `MAX_PENDING=3`，但界面同一时刻只显示一张卡（新问题
   来了会把上一问 `close('新的问题来了')`）。并发两问要按回合分桶，属产品裁决。
3. **回答不落盘成一条用户消息**：答了什么只在卡上（回合内可见）与工具结果里；重开会话
   看不到"用户当时答了 X"。要落盘就要先定义"回答算不算一条 user 消息、`/undo` 怎么算"，
   本批没做（与上一批 §4 第 5 条同源）。
4. **超时那一刻不关门**（见 §1.2）：面板与内核各有一个"到点"判断，面板只改界面事实。
   竞态窗口 ≤250 ms，期间按钮已禁用。
5. **面板销毁后桥的排队信号会丢**：票据靠内核超时兜底（已 `_release` 关门，这是第二道）。
6. **没有 `/ask` 命令**：提问只由模型发起（用户不需要命令来表达"你问我吧"）。
7. **`ask_user` 仍不进 `agent_registry`**：挂载点仍是派发侧 `build_registry`（上一批的
   裁决，涉及 `test_tool_metadata.TRUTH_TABLE`，那些文件不在本批允许清单）。

## §5 别的批次可能踩到的冲突点

1. **`pet/assistant/panel.py` 变长了 262 行（6584 → 6846）且仍无行预算守卫**。改
   `panel.py` 的批次请注意这三处新增的接缝：`__init__` 里 `_ask_bridge` / `_ask_ticket` /
   `_ask_card` / `_ask_timer` 四件、`send_message` 里那条"这句话就是回答"的分支
   （**排在 `_handle_command_text` 之后、忙时插话之前**，顺序有意义：`/stop` 必须仍是
   命令）、`_set_busy(False)` 收口段最后两行。
2. **`turn.prepare_turn` 多了关键字 `ask_user=`（默认 `None`）**。谁给 `prepare_turn`
   加参数/改签名，注意它已经是第 9 个关键字参数；`build_agent_runtime` 的 `ask_user=`
   只在装配时传，运行环境是 frozen dataclass（事后赋值会 `FrozenInstanceError`）。
3. **`_on_activity` 现在过两道改写**（`plan_mode.readable_step` → `ask_card.readable_step`）。
   谁要在那里插入第三道，注意两道都是"只在命中时才改"，且改写后的行必须仍是**步骤行**
   （`cards.line_is_step` 靠行首 glyph 认；有一个用例钉住"改写之后仍回步骤条"）。
4. **`pet/assistant/task_log.py` 与 `settings.py` 在本树里正被另一批改**（实测 mtime
   07:09 / 07:11，本批**一个字节都没动**）。同一棵树里跑 pytest 时，那两处的红/绿与本批
   无关。
5. **`pet/chat/agent_ask.py` 的语义被本批依赖**：面板读 `AskTicket.answer/close/cancel`、
   `cancel_event` 属性与 `cancel_pending(event)`；`AskResult.code` 的十个字符串被
   `ask_card.CODE_TEXTS` 按**引用**（`agent_ask.CODE_*`）绑着，改码名会直接红在
   `test_every_reason_code_has_a_chinese_sentence`。
6. **`assistant_styles.qss` 多了 9 条规则（+78 行）**：`#assistant-ask-card` /
   `-title` / `-question` / `-hint` / `-option` / `-skip`。谁要调整卡片底色/描边，注意
   `test_assistant_visual_tokens.py` 的判据是**渲染后的整张样式表**，越界一个色值就红。
7. **`send_message` 的分支顺序变成四段**（命令 → 回答提问 → 忙时插话 → 新回合）。给
   `send_message` 加分支的批次请想清自己该排在第几段：插到"回答提问"之前会抢走回答，
   插到之后会被提问吃掉。
