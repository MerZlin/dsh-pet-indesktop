# 4.5.0 助手三处 P0：附件进了记忆 / 附件取材卡住界面 / 「开始执行」不执行

> **基线**：`f999d77a`（`revert(assistant): 撤掉卡底三行交付语`）+ 本工作树既有的未提交改动
> **分支**：`main`（`D:/dsh-pet-wt-main` 工作树，**本批不提交**）
> **日期**：2026-10-31
> **范围**：8 个文件（实现 5、新增测试 3）+ 2 个文档（本报告 + `docs/INDEX.md` 一行）
> **关联**：`docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md`、
> `docs/PR-REPORT-45-ASSISTANT-TRUST-UI-2026-10-25.md`、`docs/PR-REPORT-UNDO-OFFTHREAD-2026-10-31.md`
> （`QEventLoop` + 短命线程 + 令牌的同一套收口形状来自那一批）

## 一、核心特性

三条都是**用户能直接撞上的事实错误**，不是风格问题。每条先给"缺陷原状"（可复现的链路），
再给"现在的口径"，最后给"边界没做到的事"。

### P0-1 附件正文进了自动记忆提炼

**原状**（本树实测，见 §6.2 的 red 输出原文）：

1. `panel._send_text` 把附件取材结果拼进喂给模型的 `request_text`
   （旧 `panel.py:5478-5499`）；
2. `ChatService.send` 把"本轮**最后一条纯文本** user 消息"当成档 B 提炼的输入
   （旧 `service.py:182-186`）；
3. 回合结束后 `ChatService._finished` → `memory_extract_hook`（旧 `service.py:271-292`）。

于是"用户说过的话"= `request_text`，而那段里带着**文件正文**。实测抓到的提炼输入原文：

```
'这份预算说了什么\n\n附件：预算.txt（text/plain）\n```\n内部编号-SENTINEL-7f3a-预算表\r\n第二季度预算：先砍一半。\n```'
```

`panel.py` 里那句"工具 stdout / 文件正文 / 附件 / 审计行都不在这条链上"的注释与事实相反
（`panel.py:6235-6237`，本批已改）。图片那条更糟：多模态轮次的最后一条消息 `content`
是**段列表**，旧扫描跳过它，于是提炼会退回**上一轮**的用户消息——提炼的是别人的话。

**现在的口径**：`ProviderConfig` 增加一个**运行期**字段 `memory_extract_text`
（不落盘、不新增偏好键），由助手装配侧显式注入"用户看得见的那句原话"；
`ChatService.send` 里 `isinstance(..., str)` 就**只认这一句**（空串 = 用户没打字 → 不提炼），
否则（普通 AI 对话 / 角色扮演 / 调度器，字段是 `None`）逐字节沿用旧的反向扫描。

注入点四处：手打发送（`text`，即用户真的打的那几个字）、迟到补充的后续回合
（合并后的上屏文案）、恢复「继续」（`继续上次没做完的那一轮`）、恢复「重试」（原话）。
`prepare_turn` 还有一层兜底：调用方没传就退回 `display_text`（上屏那句：用户原话 + 附件名），
**仍然不含附件正文 / base64 / 工具输出**——所以"某个调用点忘了传"不会重新变成隐私洞。

### P0-2 附件预处理在 GUI 线程同步执行

**原状**：`panel._send_text` 在 GUI 线程上直接调 `attachment_prompt(strict=True)` /
`image_payloads(strict=True)`（旧 `panel.py:5478-5480`），函数体同步读文本、解 ZIP/OOXML、
解析 PDF、base64 编码图片（`attachment_tray.py:377-511`）。实测（§4.1）：一份 300 ms 才读完的
附件，**整 366.8 ms 界面一次都没回到事件循环**（20 ms 心跳期间跳动 **0** 次）；真实文件里
20 万字文本 37.9 ms、冷 `.docx` 16.5 ms、1600×1200 PNG 9.5 ms 也都是这么整段卡住，
桌宠动画与面板重绘同一条 GUI 线程，一起停。

**现在的口径**：

1. 发送前 GUI 线程只做**快照**（`AttachmentTray.send_snapshot()`：复制路径元组，不 stat、
   不打开任何文件）；
2. 校验（`.docx` 会真的解 OOXML）+ 文本/ZIP/OOXML/PDF/图片 base64 整段交给
   `prepare_send_payload`，在一条**短命 daemon 线程**上跑（`assistant-attach-prepare`）；
3. 结果经 `_PrepareHop` 的**排队信号**回到 GUI 线程；装配与派发仍在 GUI 线程
   （**不跨线程建 Qt 对象**——取材路径全是纯函数，有用例做源码级静态检查）；
4. 等待用 `QEventLoop.exec()`：控制权交回 Qt，重绘/输入/桌宠心跳照常，CPU 不涨
   （实测 CPU/wall = **0.14**，见 §4.1；反面教材 `while: processEvents()` 实测 0.90）；
5. 失败分两类、都留在返回值里：`problems`（校验被拒，旧 `validation_problems()` 那一路）
   与 `error`（取材失败，旧 `attachment_prompt(strict=True)` 抛的那句话），文案与旧版逐字相同；
6. 三条纪律：**单飞**（同一时刻只允许一个准备任务）、**可中断**（停止 / 关窗立刻收手，
   迟到的结果按令牌丢掉）、**可超时**（`ATTACHMENT_PREPARE_TIMEOUT = 30 s`，到点这一句
   不发并如实说原因，输入与附件都留着）。

忙时插话那条路径（`_offer_steering`）用的是同一套：它以前也在 GUI 线程上读附件。

**边界（明说没做）**：AI 对话窗（`pet/chat/widgets.py:1959-1960`）仍然同步取材——不在本批
允许清单里，见 §7。

### P0-3 计划卡「开始执行」只改状态不派发

**原状**：`panel.approve_plan` 只调 `plan_mode.approve`（解除写闸）并把状态行写成
"现在按计划执行"，**没有任何回合被派发**（旧 `panel.py:2305-2317`）。实测：点完按钮
`service.send` 调用 **0** 次、provider 请求 **0** 条——模型永远不知道可以动手了。

**现在的口径**：批准成功（`executing` + `approved`）且面板不忙时，立刻派发一个后续回合：
它的用户消息是一条**看得见的指令**「按已批准计划开始执行。」（`APPROVED_PLAN_INSTRUCTION`）。
不伪造助手回答：助手气泡照旧是流式态，正文等真正的模型回复；计划正文不进这句话——
`plan_mode` 的 `executing` 注入段已经把它带进 system 提示（同一条事实只有一个出处）。

幂等三层：状态机（`executing` 再批准是非法转换）、`(会话 id, 计划版本)` 记忆、只有
一个槽位的待办（同一份计划只兑现一次）。批准失败 / 已作废 / 被「改一改」收回 → **零派发**。

忙时点「开始执行」（计划卡本来就是在模型 `submit_plan` 之后、这一轮还在跑的时候上屏的）：
**批准当场落盘**，执行回合的派发排到"这一轮收口之后"——一个**只有一个槽位**的待办
（`_pending_plan_start`），由 `_set_busy(False)` 排的 `singleShot(0)` 兑现（`_start_pending_plan`
按"换会话 / 已不可执行 / 版本变了"三条复核，任何一条不成立就什么都不做）。
不去抢正在跑的那一轮，是因为抢 = 把它的正文扔掉。

> 这一条改过一次：第一版写的是"忙时连批准一起拒"，被
> `tests/test_assistant_ask_ui.py::test_a_pending_question_does_not_disturb_the_plan_card`
> 当场否掉（那条既有用例要求"有问题卡挂着时点开始执行，状态必须变成 `executing`"）。
> 既有断言不许改，所以改成上面这套——批准不动，派发排队。

## 二、修改文件说明

增删行数是**本批改动的净量**（`git diff --no-index --numstat <开工前快照> <现在>`；
工作树本来就有一大批未提交改动，所以不拿 `HEAD` 当基线）。

### 实现

| 文件 | 新增 | 删除 | 改了什么 | 为什么 |
|---|---:|---:|---|---|
| `pet/assistant/panel.py` | 429 | 39 | ① **发送准备**：新增 `_PrepareHop`（排队信号投递）、`_PrepareOutcome`、`ATTACHMENT_PREPARE_TIMEOUT` / `PREPARE_STOPPED` / `PREPARE_CLOSED` / `PREPARE_TIMEOUT`、`preparing_attachments` / `_prepare_attachments` / `_await_prepared` / `_on_attachments_prepared` / `_on_prepare_deadline` / `_release_prepare_loop` / `_cancel_attachment_prepare` / `_report_prepare_abort` / `_settle_prepare_release`，`__init__` 三枚字段（`_prepare_job` / `_prepare_interrupt` / `_prepare_seq`）；`_send_text` 与 `_offer_steering` 改成"快照 → worker → 事件循环等 → 派发/入队"；`has_live_work` / `_maybe_schedule_deferred_release` / `_deferred_release_wanted` 把准备任务算作在飞的活儿；`closeEvent` / `hideEvent` / `stop_message` / `_command_stop` 取消在途准备。② **记忆隐私**：4 处 `prepare_turn` 调用点注入 `memory_text`。③ **计划批准**：`APPROVED_PLAN_INSTRUCTION`、`PENDING_PLAN_START`、`approve_plan` 重写、`_start_approved_plan`、`_start_pending_plan`（收口后兑现的那一个槽位）、`_approved_plan_turn` / `_pending_plan_start` 字段、`_set_busy(False)` 里的兑现钩子。④ 删掉已无用的 `AttachmentContentError` import。 | 三条 P0 的界面侧全部落在这一个文件：取材的**等待**只能在这里（装配与派发必须留在 GUI 线程），提炼的**原话**只有这里知道，计划批准的**派发**只有这里能做。 |
| `pet/chat/attachment_tray.py` | 247 | 122 | 三个方法（`validation_problems` / `attachment_prompt` / `image_payloads`）的正文搬成 5 个**模块级纯函数**：`send_snapshot` / `validation_problems_for` / `attachment_prompt_for` / `image_payloads_for` / `prepare_send_payload`，外加 `AttachmentSendPayload` 数据类；三个方法改成**委托**（`image_payloads` 仍在调用线程发 `notice`，非严格模式行为逐字不变）。 | 只有纯函数能在 worker 线程上跑；方法保留给聊天窗与既有调用点，聊天窗一行都不用改。 |
| `pet/chat/service.py` | 16 | 4 | `send()` 里档 B 提炼输入的取值：`isinstance(config.memory_extract_text, str)` → 只认它（含空串），`None` → 沿用原有的"反向扫描最后一条纯文本 user 消息"。 | 这是**唯一**取数点，改一处覆盖三个前端；缺省路径逐字节不变（有用例钉住）。 |
| `pet/assistant/turn.py` | 13 | 0 | `prepare_turn` 新增关键字 `memory_text=None` + docstring；在 `shown` 之后写 `provider_config.memory_extract_text = shown if memory_text is None else str(memory_text)`。 | 装配侧是唯一同时知道"喂模型那段"和"上屏那句"的地方；缺省退回上屏那句 = 安全兜底。 |
| `pet/chat/models.py` | 11 | 2 | `ProviderConfig` 新增运行期字段 `memory_extract_text`（`Any=None, repr=False, compare=False`），`to_dict()` 两个分支都 pop 掉它。 | 需要一个不落盘、不影响旧调用方的通道；`compare=False` 让 dataclass 相等性判断不受它影响。 |

合计实现侧 **716 行新增 / 167 行删除**（其中约 122 行是"移动"：取材正文从方法体搬到函数体）。

### 测试（全部新增，既有测试文件一行未改）

| 文件 | 行数 | 条数 | 咬什么 |
|---|---:|---:|---|
| `tests/test_assistant_p0_memory_privacy.py` | 232 | 6 | 真面板 + 真 `ChatService` + 假 provider/假提炼 hook：附件正文的哨兵密文**不在** hook 的 `user_text` 里，**同时**它在 provider 请求里（反证，防止断言空转）；只有附件时零提炼；图片 base64 不进提炼但进 vision 段；普通原话照样提炼；注入字段不落盘；**没有注入的旧调用方逐字节沿用旧扫描**。 |
| `tests/test_assistant_p0_attachment_async.py` | 371 | 10 | 20 ms 心跳定时器在 350 ms 慢解析期间跳 **≥8** 次且最长间隔 **<200 ms**；解析跑在 `assistant-attach-prepare` 线程（不是 MainThread）；等待期间状态行写着「正在准备附件…」；`process_time` 证明等待不空转；重复点击只解析一次只派发一次；停止/关窗不派发且输入附件都留着；删掉/改坏的附件原因可读且输入附件都在；取材函数源码里一个 Qt 符号都没有；跨线程载荷是纯数据且带真实耗时；不新增偏好键、不留线程。 |
| `tests/test_assistant_p0_plan_execute.py` | 290 | 7 | 点「开始执行」→ provider **真的**收到 1 条请求，且请求里带「计划已获用户批准」与每一句计划步骤；落成**用户消息**（`U0,A0` 顺序）且没有伪造助手正文；重复点击/迟到重复信号/收口后再批准都只执行一次；没有计划 / 计划被「改一改」收回 / 已作废 → 零派发；忙时批准当场落盘、派发排在收口之后且只派一次。 |

**既有断言：0 删除、0 改写**（`tests/test_assistant_attachments.py` 的 18 条、`tests/test_assistant_plan_ui.py`
的 227 条…全部原样通过，见 §6.3）。

### 未改动（刻意的边界）

- **AI 对话窗的同步取材**（`pet/chat/widgets.py:1959`）：不在允许清单里。它现在与助手共用同一份
  纯函数，接线只差"快照 + 线程 + 等"三步，见 §7 第 1 条。
- **`attachment_tray` 的三个托盘方法**：保留成委托层（聊天窗与既有调用点零改动）。
- **`pet/assistant/plan_mode.py`**：状态机一个字没改——P0-3 是"批准之后没人动手"，
  不是状态机错。

## 三、实现要点（决策与被否决的方案）

### 3.1 为什么"在事件循环里等"而不是"发出去、等回来再派发"

完全异步（`send_message()` 立刻返回、结果到了再派发）会**改掉发送路径的同步契约**：
`_send_text` 之后紧跟着清输入、上屏、写草稿、发布镜像、`_set_busy(True)`，这一串都假定
回合已经派出去了；异步化要重排整段状态机。而且既有 18 条附件用例（不许改）在
`send_message()` 之后立刻断言 `service.sent` / `session.messages[-1]`——异步化会让它们
全红，而"改测试去适配实现"正是本批要防的事。

所以取的是第三条路：**贴出快照 → 起 worker → 在事件循环里等 → 回到同一个栈上继续派发**。
用户感知到的差别是"按下发送到开始流式"的那几十毫秒里窗口仍然能动，而所有既有契约不变。
实测代价：一次带附件发送多 **一个线程创建（实测 start+join 291.7 µs）+ 一次排队信号**。

### 3.2 等待为什么必须是 `QEventLoop.exec()`

第一版写的是"边 let out 边检查"：

```python
while job["payload"] is None and not self._prepare_interrupt:
    QCoreApplication.processEvents(flags, ATTACHMENT_PREPARE_PUMP_MS)
```

**这是空转**：队列空的时候 `processEvents` 立刻返回（`maxtime` 是上限不是沉睡时长）。
探针实测（`/tmp/p0_cpu.py`，300 ms 等待）：

```
wall_ms=310.8 cpu_ms=281.2 ratio=0.90
```

桌面宠物为了等一份 PDF 把一个核烧掉，比卡 300 ms 更糟（风扇、笔记本掉电、调度器抢帧）。
改成 `QEventLoop.exec()` + 排队信号 `quit()` 之后（`/tmp/p0_cpu2.py`，真面板路径，500 ms 慢解析）：

```
wall_ms=577.0 cpu_ms=78.1 ratio=0.14
```

这条教训被写进 `_await_prepared` 的 docstring，并且有一条用例
（`test_waiting_for_a_slow_parse_does_not_burn_cpu`）专门咬它——它挡的正是"改回去"。

### 3.3 为什么注入"原话"而不是"从请求正文里剥掉附件"

剥法要在 `ChatService` 里认识附件格式（`附件：xxx（mime）\n```\n…\n```` 这套拼接体），
等于让核心聊天层知道助手的拼接约定；而且工具 stdout / 恢复段 / 泄漏面永远追不完。
注入法则把"哪句是用户说的"这件**只有装配侧知道**的事实交回装配侧，核心层只做一件事：
有明确口径就听，没有就照旧。

### 3.4 为什么计划指令是一条用户消息

它是用户点「开始执行」这一下的**语义**。写成用户消息，历史、落盘、`U0,A0` 顺序、
记忆提炼（`memory_text` 同一条字符串）、后续"重试/撤回"全都自动正确；写成助手正文则是
把"没发生过的一段回答"塞进档案——那是最难被用户发现的一类造假。

### 3.5 关窗：只取消，不销毁

准备任务算进 `has_live_work()`，所以关窗落在准备中间时走既有的"忙时关窗 = 只隐藏"
（`_hide_while_busy`），**不 `deleteLater`**——等待方就站在栈上，销毁会让它踩到已删除对象。
隐藏之后等待方立刻收手（`hideEvent` → `_cancel_attachment_prepare`），`_send_text` 返回前
再补一次释放判定（`_settle_prepare_release`），窗口不会因为"准备中被关"而永久留在内存里。

## 四、性能分析

环境：Windows 11（10.0.26300）/ Python 3.13.7 / PySide6 6.11.2，`QT_QPA_PLATFORM=offscreen`，
真磁盘、真 Qt 事件循环。探针脚本：`/tmp/p0_perf.py`（面板 + 假 service）、`/tmp/p0_cpu.py`、
`/tmp/p0_cpu2.py`；不进仓库。

### 4.1 实测

**（a）GUI 线程最长阻塞**——20 ms 心跳定时器，同一次发送里量"相邻跳动的最大间隔"：

| 场景 | 改前 | 改后 |
|---|---|---|
| 300 ms 慢解析（模拟大 PDF/OOXML） | 总 **366.8 ms**，心跳 **0** 次（整段独占 GUI 线程） | 总 **349.5–368.7 ms**（n=3），心跳 **15** 次，最长间隔 **20.9–21.1 ms** |
| 普通 `.docx`（1 段） | 总 88.2 ms，心跳 0 次 | 总 **62.9–81.3 ms**（n=3），心跳 0 次（耗时短于一个心跳周期，量不出间隔） |

21 ms 就是心跳自身的调度粒度（20 ms 定时器 + 事件循环排队），也就是说**GUI 线程在这个窗口里
没有一次"卡住"**。改前那 366.8 ms 是**一次连续阻塞**。

**（b）附件准备耗时**（`AttachmentSendPayload.elapsed`，就是 worker 线程上真实花掉的时间）：

| 附件 | 冷（首读） | 热（同进程再读） |
|---|---:|---:|
| `.docx` 400 段（144 KB OOXML） | **16.0–21.8 ms** | 1.6 ms（`extract_docx_text` 的 (path,mtime,size,limit) 缓存命中） |
| 20 万字纯文本 | **35.2–40.4 ms** | 5.4 ms（OS 页缓存热） |
| 2 千字纯文本 | — | 1.3 ms |
| 1600×1200 PNG（base64） | **7.0–13.3 ms** | 1.4 ms |
| 无附件（纯文字轮） | **5.5 µs**（不等线程：快照空就直接返回） | 同 |

这些数字以前是**整段算在 GUI 线程的阻塞**里，现在算在 worker 线程上——**总时长没变**，
变化的是"谁在付"。

**（c）等待本身不烧 CPU**：500 ms 慢解析，真面板路径 `wall 577.0 ms / cpu 78.1 ms = 0.14`。
改前的空转版是 `0.90`。

**（d）计划派发耗时**（点「开始执行」→ `service.send` 已调用）：

| 项 | 改前 | 改后 |
|---|---:|---:|
| 首次点击到派发完成 | 16.5 ms（**派发 0 个回合**） | **46.8–59.9 ms**（n=3，派发 1 个回合） |
| 第二次点击（重复批准） | 1.3 ms | **0.3–1.6 ms**（非法转换立刻返回，回合数仍是 1） |

多出来的 ~40 ms 是**真的装配并派出一个回合**（`prepare_turn` + 落盘 + 写 journal）的成本，
不是新增开销——那正是 P0-3 要求发生的事。作为参照：手打发送（无附件）端到端 ~78 ms。

### 4.2 估算与成本结构（**这一节是估算，不是实测**）

- **新增线程**：每次**带附件**的发送 1 条短命 daemon 线程；实测 `start+join` 291.7 µs（n=200），
  本批只 `start` 不 `join`（join 交给 Qt 侧的等待），故单次分摊 ≈ **0.15 ms 量级**。
  纯文字轮 **0** 条线程（快照为空直接返回）。
- **新增定时器**：每次准备 1 个**一次性** `QTimer`（30 s 兜底，`loop.exec()` 一退出就 `stop()`
  + `deleteLater()`）。构造+启动+停止估算 **< 30 µs**，没有任何常驻定时器；
  用例 `test_a_send_adds_no_resident_thread_or_preference` 钉住"线程收干净、配置键不多一个"。
- **稳态开销**：`ChatService.send` 每回合多一次 `getattr(config, "memory_extract_text", None)`
  + 一次 `isinstance` —— **< 0.1 µs**，与它后面建线程/发请求的成本差三个数量级。
- **系统调用 / 网络 / 磁盘**：**没有新增**。同一批文件被同一批函数读（`validation_problems_for`
  与 `attachment_prompt_for` 各读一次，与旧实现两处读同一批文件完全一致），只是换了线程；
  没有新开文件、没有新端点、没有新偏好键。
- **内存**：payload 持有一份 `prompt`（上限 `MAX_TEXT_TOTAL_CHARS = 200_000` 字符，中文最坏
  ≈ 0.6 MB）与图片 base64（上限 `MAX_IMAGE_BYTES = 10 MB`/张，既有上限）。**不新增第二份副本**：
  改前这些字符串同样存在，只是产生在 GUI 线程上。快照是 ≤10 个 `Path`（`MAX_ATTACHMENTS`）。
  多出来的常住对象只有一个 dict 与一个 `_PrepareHop`（准备期间存在，结束即丢）。

## 五、实机运行记录

**这台机器上真的跑了什么**（Windows 11 / Python 3.13.7 / PySide6 6.11.2 / 真磁盘 / 真 Qt 事件
循环，`QT_QPA_PLATFORM=offscreen`）：**网络是唯一被替换的边界**（`_RecordingProvider` 只替换
`stream()`，不发起 HTTP）——按 `AGENTS.md` 的"只 mock 无法确定性重放的 OS/网络边界"。

### 5.1 P0-1：真实文件 → 真实发送路径 → 真实 hook

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_p0_memory_privacy.py -q -p no:cacheprovider
......                                                                   [100%]
6 passed in 5.39s
```

用户可见行为：拖入 `预算.txt`（正文含哨兵）、输入"这份预算说了什么"、按发送——

- provider 收到的本轮 user 正文（真实抓取，`provider.requests[-1][-1]["content"]`）：
  `'这份预算说了什么\n\n附件：预算.txt（text/plain）\n```\n内部编号-SENTINEL-7f3a-预算表\r\n第二季度预算：先砍一半。\n```'`
  → **附件确实发出去了**；
- 提炼 hook 收到的 `user_text`：`'这份预算说了什么'` → **一个字节的附件都没有**。

改前同一场景的 hook 输入就是上面那整段（§6.2 有 red 原文）。

### 5.2 P0-2：心跳与 CPU

```
$ QT_QPA_PLATFORM=offscreen python /tmp/p0_perf.py BASELINE     # 改前
send_slow_total_ms      366.8
send_slow_ticks         0
plan_turns_after_first  0
prepare                 n/a            (基线没有 prepare_send_payload)

$ QT_QPA_PLATFORM=offscreen python /tmp/p0_perf.py FINAL        # 改后（最终代码）
send_slow_total_ms      349.5
send_slow_ticks         15
send_slow_max_gap_ms    20.9
prepare_docx_ms         16.0    ok=True chars=4091
prepare_text_200k_ms    35.2    ok=True chars=200030
prepare_png_ms          7.0     ok=True chars=19

$ QT_QPA_PLATFORM=offscreen python /tmp/p0_cpu2.py              # 真面板路径，500ms 慢解析
wall_ms=572.2 cpu_ms=78.1 ratio=0.14 sent=1
```

用户可见行为（用例里读屏上那行字，不是内部标志）：等待期间状态行是「正在准备附件…」
（`test_a_slow_attachment_parse_does_not_block_the_gui_thread` 在等待中途把它抄下来断言）；
等完之后照常变成「正在处理…」并发出去。

### 5.3 P0-3：批准 → 真的发请求

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_p0_plan_execute.py -q -p no:cacheprovider
.......                                                                  [100%]
7 passed in 3.93s

# /tmp/p0_perf.py（假 service，只看"派发了几次"）
plan_first_approve_ms   46.8    点开始执行 → 派发
plan_turns_after_first  1       派发回合数
plan_second_approve_ms  1.6     重复批准耗时
plan_turns_after_second 1       重复批准后回合数
```

用户可见行为：点「开始执行」之后对话流里多出**一条用户消息**「按已批准计划开始执行。」，
助手那条是流式态（没有正文）；模型收到的 system 里带"计划已获用户批准…"与三步计划。

### 5.4 明确的**没有**验证的部分（照实登记）

- **没有**跑 `python -m pet`（本批禁止），所以**打包版真窗口**下的观感（"正在准备附件…"
  那行字的位置/配色、桌宠动画在慢解析期间是否肉眼顺滑）**没有**像素级证据。
  事件循环层面的证据是充分的（同一线程、同一循环，18 ms 粒度），但"我看到它不卡"这句话
  **没有**说。
- **没有**在真实网络盘/加密盘上试过"读一个文件真的会挂 10 秒"的极端情形；
  30 s 兜底与"超时后不发、输入附件都留"只有代码路径，没有实测探针（不建那种盘）。
- **没有**真机截图（本批零视觉改动）。

## 六、测试与验证

命令统一带 `QT_QPA_PLATFORM=offscreen` 与 `-p no:cacheprovider`，只跑相关文件。

### 6.1 改后：三个新文件全绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_p0_memory_privacy.py \
    tests/test_assistant_p0_attachment_async.py \
    tests/test_assistant_p0_plan_execute.py -q -p no:cacheprovider
.......................                                                  [100%]
23 passed in 9.19s
```

收工前的那一轮（三个新文件 + 四条最相关的既有套件 + 报告纪律校验）一次跑完：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_p0_memory_privacy.py \
    tests/test_assistant_p0_attachment_async.py \
    tests/test_assistant_p0_plan_execute.py \
    tests/test_assistant_attachments.py tests/test_assistant_plan_ui.py \
    tests/test_assistant_ask_ui.py tests/test_pr_report_discipline.py \
    -q -p no:cacheprovider
516 passed in 31.24s
```

（`test_assistant_p0_attachment_async.py` 之后又加了一条"等待期间状态行写着正在准备附件"的
断言，该文件单独复跑：`10 passed in 7.12s`。）

### 6.2 先红：把实现回退到开工前快照，同一批用例确实红

```
$ cp /tmp/p0-baseline/{panel.py} pet/assistant/panel.py            # 5 个实现文件全部回退
$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_p0_memory_privacy.py \
    tests/test_assistant_p0_attachment_async.py \
    tests/test_assistant_p0_plan_execute.py -q -p no:cacheprovider
16 failed, 7 passed in 18.67s
```

三条缺陷各自的 red 原文（表格里是 pytest 的真实断言输出）：

| 缺陷 | red 断言原文 |
|---|---|
| P0-1 | `AssertionError: 提炼输入必须是用户原话，实际是：'这份预算说了什么\n\n附件：预算.txt（text/plain）\n```\n内部编号-SENTINEL-7f3a-预算表\r\n第二季度预算：先砍一半。\n```'` |
| P0-2 | `AssertionError: assert 'MainThread' != 'MainThread'`（慢解析跑在 GUI 线程上）；心跳那条随后也红（`0` 次跳动） |
| P0-3 | `AssertionError: 批准之后必须真的派发一个回合　assert 0 == 1 where 0 = len([])` |

回退验证完成后已把这 5 个文件逐字节还原（`md5` 一致）。

### 6.3 既有套件的相关面（无回归）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_attachments.py -q -p no:cacheprovider
..................                                                       [100%]
18 passed in 13.49s

$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_plan_ui.py tests/test_assistant_plan_mode.py \
    tests/test_assistant_panel.py -q -p no:cacheprovider
227 passed in 65.67s

$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_assistant_turn.py tests/test_assistant_memory_extract.py \
    tests/test_assistant_steering_panel.py tests/test_assistant_wiring.py \
    tests/test_assistant_s6.py -q -p no:cacheprovider
144 passed in 30.21s
```

**附件取材那三个方法虽然只剩委托，聊天窗那条路仍必须逐字不变**（它直接调
`composer.attachment_prompt()` / `image_payloads()`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_attachments.py tests/test_attachment_file_handling.py tests/test_chat_subsystem.py -q -p no:cacheprovider
238 passed, 1 skipped in 30.73s
```

**一处必须点名的既有用例空转**：`tests/test_assistant_attachments.py::test_a_failure_between_validation_and_reading_still_blocks_the_turn`
里那句 `monkeypatch.setattr(panel.attachments, "validation_problems", lambda: [])` 现在**不会
被调用了**（面板改走模块级 `validation_problems_for`）。那条用例仍然绿、也仍然有意义
（真的坏掉的 `.docx` 由 worker 侧的校验拒掉，`读不了` + 输入保留都成立），但**它的 monkeypatch
事实上是空转**——要恢复它的原意应改成打 `pet.chat.attachment_tray.validation_problems_for`。
那个文件不在本批允许清单，所以只登记、不改。

`tests/test_pr_report_discipline.py`（本报告与 `INDEX.md` 登记正是它的校验对象；
`GOVERNED` 是**导入时**枚举的，所以报告落盘之后复跑才是有效证据）：

```
$ python -m pytest tests/test_pr_report_discipline.py -q -p no:cacheprovider
449 passed in 9.14s        # 加报告之前是 447（新报告多出 2 条 parametrize）
```

### 6.4 静态门

```
$ python -m ruff check pet/assistant/panel.py pet/assistant/turn.py pet/chat/service.py \
    pet/chat/models.py pet/chat/attachment_tray.py \
    tests/test_assistant_p0_memory_privacy.py tests/test_assistant_p0_attachment_async.py \
    tests/test_assistant_p0_plan_execute.py
All checks passed!

$ git diff --check
（无输出 ⇒ 绿；只有 Git 的行尾提示行在 stderr，那是本工作树既有状态，与本批无关）
```

### 6.5 相关面地毯：助手全族 + 计划/终止工具

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_assistant_*.py \
    tests/test_agent_tools_plan_mode.py tests/test_agent_stop_terminal.py \
    -q -p no:cacheprovider
1826 passed, 2 warnings in 387.36s (0:06:27)
# 58 个助手文件（不含本批 3 个新文件）+ 2 个相邻文件
```

（两条 warning 是 `pet/persona_phrases.py:122` 的既有 `DeprecationWarning`，与本批无关。）

> **地毯途中的两条真红与一条假红**（照实记）：第一次地毯是 `-k "assistant or chat or
> attachment or plan"`，跑出 `3 failed / 1823 passed`。逐条复查：
> - `test_assistant_startup2.py::test_second_send_message_is_still_microseconds`
>   （第二次 `send_message` 预算 60 ms，实测 99.96 ms）与
>   `test_assistant_k6b1_crash.py::test_commit_then_gui_unconsumed_crash_keeps_committed_text`
>   ——**单独跑都过**，是并行地毯里的机器负载（我在同一台机上还跑着别的探针）。
> - `test_assistant_ask_ui.py::test_a_pending_question_does_not_disturb_the_plan_card`
>   ——**真红，是我第一版设计错了**：那一版"忙时连批准一起拒"，而这条既有用例要求
>   "有问题卡挂着时点开始执行，状态必须变成 `executing`"。既有断言不许改 ⇒ 改成"批准
>   当场落盘、派发排到收口之后"（见 §一 P0-3 的改写记录），改完之后 1826 条全绿。

**未跑全量 pytest**（本批禁止）。

## 七、已知限制与后续

1. **AI 对话窗仍同步取材**（`pet/chat/widgets.py:1959-1960` → `composer.attachment_prompt()`）。
   现在它可以直接换成 `prepare_send_payload` ×3 行（快照 + 线程 + 等），面板这套
   `_prepare_attachments` 就是现成的模板；但那个文件不在本批允许清单，改动应作为独立一批
   带自己的心跳用例。
2. **记忆里会出现附件名**：只有附件的轮次现在**不提炼**（合成句「请查看附件」不算原话）；
   但"用户原话 + 附件：a.txt"这条路径上，`_start_followup_turn` 传的是合并后的上屏文案，
   里面可能带 `附件：a.txt`。那是用户看得见的字样，不是文件内容；如果要彻底只留原话，
   需要在补充队列里多存一个"用户原话"字段（`pet/chat/steering.py`，不在允许清单）。
3. **30 s 超时没有实测**：不建网络盘。超时的产品行为（不发、说原因、输入附件都留）有代码
   路径与用例形状，但没有探针跑过真实阻塞。
4. **忙时点「开始执行」排的是队，不是抢占**：待办只有一个槽位，等这一轮（以及可能被它带
   出来的后续回合）收口之后才派发。想改成「立刻停掉正在跑的这一轮再执行」要另做一轮取消
   收口（会丢掉正在流式的那段正文），本批刻意不做。
5. **回退到旧版本的行为差异**：旧版本读新会话文件没有变化（本次没有新增落盘字段）；
   反过来把新代码的 `memory_extract_text` 注入去掉即回到旧行为（有用例钉住）。
6. **等待窗口里用户改了附件集合**：取材用的是按下发送那一刻的快照（请求内容因此稳定），
   而附件账本 / 派发失败时的恢复用的是**此刻**托盘里的集合（既有实现读的是托盘）。
   中间这段时间从"微秒级"变成"一次读取的时长"（典型 10–40 ms，最坏 30 s）。后果只是
   "重试时沿用的附件集合可能比这一轮实际发的少一个"，不会崩、不丢文件；要彻底一致需要给
   `_record_turn_attachments` 多传一个快照参数（同一文件里 3 行），本批没做。
7. **`python -m pet` 与打包版全部没跑**（本批禁止）；真窗口观感见 §5.4。

## 八、风险与回滚

- **风险 1：嵌套事件循环**。`_await_prepared` 在 `send_message()` 的栈上开了一个
  `QEventLoop`，理论上引入重入面。已做的三件事：① 准备任务算进 `has_live_work()` 与两处释放
  判据 ⇒ 期间不可能 `deleteLater` 本窗口；② 单飞闸挡住第二次发送（用例钉住"只派发一次"）；
  ③ 停止/关窗/超时都能把它叫醒（用例钉住"零派发"）。**未做**：没有做过"等待期间用户连续点
  十次发送 / 换会话 / 打开设置抽屉"的组合压测——这些路径在等待期间是可达的（换会话会改
  `self.session`，派发时用的还是等待开始时装配的那一份 `plan`，语义上仍然正确，但没有用例）。
- **风险 1b：忙时插话那条路上等附件**（`_offer_steering`）。等待期间正在跑的那一轮可能
  **刚好收口**（`finished` 会被嵌套循环投递），回来之后 `queue` 已关闭 → `result.accepted`
  为假 → 走既有的"补充没能安全保存/入队"提示，输入与附件留在输入区。这条**没有**用例覆盖
  （要构造"等待中途这一轮结束"的时序）；行为是既有失败分支，不是新崩点。
- **风险 2：`QEventLoop` 期间的 DeferredDelete**。期间被 `deleteLater` 的**其它**控件会在
  嵌套循环退出时销毁（Qt 语义），与"这一帧本来就要销毁"一致；本窗口自己被排除在外。
- **风险 3：记忆去重口径变化**。提炼输入从"请求正文"变成"用户原话"，同一句话不会再被
  "附件名 + 正文"污染 ⇒ 既有记忆文件不会被改写（提炼只 ADD/UPDATE 新条目）。
- **回滚**：删掉 5 个实现文件的改动即可（`/tmp/p0-baseline/` 是逐字节快照，`md5` 已核对）；
  测试是新增文件，删掉即可；`docs/INDEX.md` 只多一行。没有落盘格式变化，没有偏好键，
  所以回滚不需要迁移。
