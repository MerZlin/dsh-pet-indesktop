# 肥鱼助手 B4：后台交付通知（2026-10-29）

> **基线**：`f999d77a`（revert(assistant): 撤掉卡底三行交付语）+ 树上的 B1a/B1b/B2/B3
> **分支**：`main`（脏工作树，本批只增不删，未做任何 git 写操作）
> **范围**：5 个文件（实现 4：新增 1 / 改 3；测试 1 新文件；文档 2：本报告 + INDEX 登记）
> **关联**：`docs/PR-REPORT-ASSISTANT-ATTACH-REF-B1A-2026-10-29.md`、
> `docs/PR-REPORT-ASSISTANT-SESSION-DRAFT-B1B-2026-10-29.md`（同一条 R1-B 收尾线）

## 一、核心特性

助手在窗口**隐藏/最小化**时把一轮活干完了，用户看不见结果。B4 给一次轻通知，
点一下回到那一轮所在的会话。

三条硬约束（用户可见结果）：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 只报已确认的事 | 通知只在 `journal.confirm_delivery` **写成功**之后发；写盘没确认（还有待写 / `flush` 失败 / 交付确认写失败）一律不发，那一轮照旧标「保存失败 · 窗口已保留」 |
| 2 | 前台不打扰 | 窗口可见且未最小化 → 不发；用户关掉系统通知 → 不发；免打扰/专注助手命中 → 不发 |
| 3 | 点得回去 | 点击 = 打开/聚焦**这个实例**的助手面板 + 切回那一轮会话；面板忙或会话已不在时**如实返回 False**，不崩也不谎称切过去了 |

**红线 / 不变量**：

- 发射点**唯一**：`panel._poll_delivery_barrier` 里 `confirm_delivery` 返回
  `written=True` 之后、`_delivery_barriers.pop` 之后。**不许**挪进 `_on_finished`。
- `_dispatch_turn` / `_persist_assistant_message` / `_confirm_delivery` 的语义一字未改
  （只在成功分支后面加了一次发射调用）。
- `pet/chat/models.py` 的 `ChatMessage` 形状未改；`ChatService` 的全局聊天广播仍关着
  （红线由 `tests/test_assistant_chat_broadcast.py` 守着，本次仍绿）。
- 不新造第二套通知实现：出口就是既有的 `AppShell.system_notify`（`pet/app.py:4596`，
  自绘右下角气泡 + 栈式排布），点击回跳复用 `entry.open_panel`。
- 不新增设置项、不新增线程/定时器/网络。

## 二、修改文件说明

### 实现

| 文件 | 新增 | 改动意图 |
|---|---:|---|
| `pet/assistant/notify.py`（新） | +152（新文件） | 纯逻辑层，零 Qt：`should_notify(delivered, hidden, minimized, enabled, quiet)` 把**所有**拒绝理由收敛成一个布尔函数；`build_notice(...)` 生成载荷（`instance_id`/`session_id`/`turn_id`/`outcome`/`code` + `title`/`body`）；`OncePerTurn.claim()` 是有界的"这一轮已通知"记录（先占位再发）。正文措辞**复用** `terminal_report.state_text_for()`，不复制第二份文案表 |
| `pet/assistant/panel.py` | 净 +103（实测 4399 → 4502 行；`git diff --numstat` 显示 `2201/112` 是因为该文件在本脏工作树里还有前几批未提交的改动，不是本批的行数） | ① 构造签名加 `notifier=` / `reveal_session=` 两个可缺省注入口（缺了就退化成"不发不报错"）；② `_poll_delivery_barrier` 成功分支加一次 `_notify_delivery(turn_id, state)`；③ 新增 `_notify_delivery` / `_emit_delivery_notice` / `_notifications_enabled` / `_quiet_now` / `_notice_click` 五个方法 + 一节分节注释；④ 新增公开只读 `current_session_id()`（回跳要能核对"真的切过去了没有"）；⑤ 模块级新增两个 import：`window_alerts.quiet_suppressed`、`.notify` |
| `pet/assistant/entry.py` | 净 +59（实测 89 → 148 行；numstat `60/4` 同上含前批改动） | ① `notifier_for(instance)`：从 `instance.shell.system_notify` 取出口（与 `app.py:913/935` 给聊天窗的是同一个方法），取不到返回 `None`；② `reveal_session(instance, session_id)`：`open_panel(instance)` + `panel.select_session(session_id)` + **核对** `current_session_id()`；③ `open_panel` 建面板时把 `notifier_for(instance)` 与 `partial(reveal_session, instance)` 注入进去；④ 模块 docstring 补上这两个新依赖面 |
| `pet/assistant/terminal_report.py` | 1 行（净 0；169 行不变） | **不是 B4 的功能改动**：修一条**入场前就红**的既有不一致。见 §六「入场红」。`REASON_PLANNER_DEGRADED` 的状态行原文是「直接回答 · 中途没做完规划」，而 `tests/test_assistant_terminal_codes.py::test_planner_degradation_is_reported_as_its_own_fact` 断言 `"降级" in state_text`；按"不许改断言迁就实现"改成「直接回答 · 中途规划降级」（只换最后 5 字，headline 一个字未动，26 条措辞用例全绿） |

### 测试

| 文件 | 新增 | 覆盖 |
|---|---:|---|
| `tests/test_assistant_delivery_notify.py`（新） | +809（121 条） | 纯逻辑 99 条：`should_notify` 32 条真值表 + 6 条"未确认永不通知"；4 值 × 14 码 = 56 条文案（人话、无内部术语、含点击指引、长度上限）；"非正常结束不许说做完了"、"失败不许读成成功"、载荷四 id、`OncePerTurn` 有界/空 id、Qt-free 源码守卫。面板级 22 条：三条写盘失败路径（待写超时 / flush False / `confirm_delivery` written=False）/ 前台 / 隐藏 / 最小化 / 忙时关窗 / 开关关 / 免打扰 / 重复成功回调 / 通知那一刻回复已在盘上 / 载荷四 id 实取 / 缺出口降级（且日志无发射失败）/ entry 注入通道（含偏函数绑定哪个实例）/ 无 shell 降级 / 点击回跳 / 忙时点击 / 会话已不在 / 点击抛异常不外逃 / 共享与独立出口两种多实例配置 / 两个实例共用一个出口时各回各的会话 |

### 未改动（明确没碰）

- `pet/app.py`（4965 / 预算 4988，余量 23，mtime 仍是 2026-10-26 03:17）；
- `pet/overlay_shell.py`（6784 / 6784，**余量 0**，mtime 仍是 2026-10-26 03:23）；
- `pet/chat/widgets.py`（2650 / 预算 2787，mtime 2026-10-29 18:19，早于本批第一次编辑 18:46）；
- `pet/modern_settings_dialog.py`（2687 / 预算 2690，余量 3，mtime 2026-10-26 00:12）；
- `pet/chat/models.py`、`pet/chat/service.py`、`pet/app.py::system_notify`、`pet/desktop_notify.py`、
  `pet/window_alerts.py`、`pet/quiet_mode.py`：全部只读复用。
- 四个预算文件的机器守卫 `tests/test_architecture.py::test_c_line_structural_line_budgets` 本次仍绿。

## 三、实现要点

1. **为什么发射点只能在写盘屏障里**：`_on_finished` 那一刻 `store.flush()` 与
   `journal.confirm_delivery()` 都还没发生（屏障是非阻塞的，慢写时 `_confirm_delivery`
   返回 `None`）。在那里弹通知就是"写盘没确认就报成功"——正是 B4 要禁止的那种谎报。
2. **幂等靠自己的记录，不靠屏障字典**：`_delivery_barriers` 在成功分支已 pop，
   重复回调"照理"进不来；但 `notify.OncePerTurn.claim(turn_id)` 先占位再发，把
   "照理"变成证据。占位在**判定之前**：写盘确认那一刻是这一轮唯一一次通知机会，
   迟到的同一条回调不许在用户恰好隐藏窗口时补一条已经过期的通知。
3. **面板不认识 `PetInstance`**：通知两个口子都由 `entry` 注入。点击闭包只捕获
   注入的偏函数与 `session_id`，**不捕获 `self`**——面板可能在发完通知后被延迟释放
   （隐藏 → 终态 → 释放），闭包握住面板就会在点击时炸 "Internal C++ object already
   deleted"；捕获偏函数则走 `open_panel(instance)` 按需新建。
4. **三个事实各有唯一来源**：开关 = `system_notifications_enabled`（与聊天窗同一个键）；
   免打扰 = `window_alerts.quiet_suppressed(config)`（`quiet_mode` 同一份口径，
   不新造静音状态）；措辞 = `terminal_report.state_text_for(code)`（与状态行同源，
   不复制第二份文案表）。

## 四、性能分析

**方法（可复现）**：`python /tmp/bench_notify2.py`（本机 Windows / CPython 3.13 /
PySide6 offscreen），n = 20 000 × 5 轮取最快与中位，单位 µs/次。

| 指标 | 实测 | 归属 |
|---|---|---|
| `should_notify`（前台短路，返回 False） | 0.137 / 0.140 µs | 新增，每次交付调用一次 |
| `should_notify`（后台可发，返回 True） | 0.151 / 0.157 µs | 新增 |
| `should_notify`（`delivered=False`） | 0.126 / 0.126 µs | 新增 |
| `build_notice`（completed / 正常结束） | 3.274 / 3.371 µs | 新增，**只在真要发时**调用 |
| `build_notice`（failed） | 1.587 / 1.614 µs | 新增 |
| `OncePerTurn.claim`（单轮一次） | 0.413 / 0.429 µs | 新增 |
| `config.get("system_notifications_enabled")` | 0.099 / 0.105 µs | 既有键，新增一次读 |
| `window_alerts.quiet_suppressed(config)` | 0.397 / 0.406 µs | 既有函数，新增一次调用 |
| **完整一次「占位 + 判定 + 载荷」**（每轮首次，真 new turn id） | **4.716 / 4.861 µs** | 新增（仅在"后台可发"时走到载荷） |
| **不可发路径**（前台：占位 + 判定 + 读免打扰） | **0.966 / 0.996 µs** | 新增（绝大多数交付走这条） |

**同一条路径的既有成本对照**（`python /tmp/bench_delivery.py`，8 轮取中位）：
一次交付（`store.flush` + `journal.confirm_delivery` + 两处原子替换写盘）中位
**64.46 ms**（前台，不发通知）vs **61.65 ms**（后台，发通知）——差值在噪声内，
新增的 0.001 ms 量级计算无法被测出。

**结论（逐条）**：

1. **稳态开销**：没有回合在跑时 0（本改动不在任何 tick/定时器/轮询里，只在
   "一轮交付确认成功"这一件事上跑一次）。每次交付新增 ≤ 1.0 µs（不可发）或
   4.9 µs（可发，含载荷）；相对同一次交付的 ~62 ms 写盘成本是 0.008%。
2. **新增路径成本与触发频率**：每轮 1 次 `claim` + 1 次 `should_notify` +
   1 次 `config.get` + 1 次 `quiet_suppressed`；**只有**窗口隐藏/最小化且允许时才
   多一次 `build_notice` 与一次 `AppShell.system_notify`（创建一个既有的
   `DesktopNotification` 自绘气泡，它自带一个 5s singleShot 计时器——那是**既有**
   实现，不是本次引入）。
3. **新增系统调用 / 网络 / 磁盘 / 线程**：**全部为 0**。`claim`/`should_notify`/
   `build_notice` 是纯内存；`quiet_suppressed` 读进程级 `QuietState`（内存）+ config
   字典；`config.get` 不落盘；通知本身不写任何文件。没有新线程、没有新 QTimer、
   没有网络调用。
4. **内存**：新增每面板一个 `OncePerTurn`，上限 64 条 turn_id 字符串（FIFO 淘汰），
   实测字典条目 ≤ 64（用例 `test_the_one_shot_claim_is_bounded_...` 守着）；
   没有缓存、没有随回合数增长的结构。

## 五、实机运行记录

**先红**（实现之前，`pytest` 原文）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_delivery_notify.py
ImportError while importing test module ...tests\test_assistant_delivery_notify.py
tests\test_assistant_delivery_notify.py:38: in <module>
    from pet.assistant import notify as notify_mod
E   ImportError: cannot import name 'notify' from 'pet.assistant'
```

补上 `notify.py`（纯逻辑）之后，面板/接线那 19 条继续红（原文）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_delivery_notify.py::test_a_hidden_completion_notifies_once \
    tests/test_assistant_delivery_notify.py::test_a_panel_without_a_notifier_degrades_quietly
tests\test_assistant_delivery_notify.py:153: in _arm
    panel  = asst_panel.AssistantPanel(cfg, service=service, **kwargs)
E   TypeError: AssistantPanel.__init__() got an unexpected keyword argument 'notifier'
...
E   AttributeError: 'AssistantPanel' object has no attribute '_system_notifier'
2 failed in 5.51s
```

第一次全量聚焦运行的分档（红/绿都如实）：

```
$ ... pytest -q tests/test_assistant_delivery_notify.py
19 failed, 99 passed in 7.61s      # 99 条纯逻辑已绿，19 条面板/接线待接线
```

**断言有效性（消融，证明用例有牙）**——临时改坏实现再跑，然后逐字还原：

| 消融 | 变红的用例 |
|---|---|
| 把发射点挪到"写盘成功后、`confirm_delivery` 之前" | `test_a_failed_delivery_commit_does_not_notify` |
| 删掉 `should_notify` 的「前台不打扰」闸 | `test_a_foreground_completion_does_not_notify` + 8 条真值表 |
| 删掉「开关关掉」闸 | `test_disabled_system_notifications_do_not_notify` + 8 条真值表 |
| 删掉「免打扰」闸 | `test_quiet_mode_suppresses_the_notice` + 8 条真值表 |
| 删掉 `OncePerTurn` 的去重 | `test_the_same_turn_never_notifies_twice`（面板级）+ 1 条纯逻辑 |
| `reveal_session` 不核对 `current_session_id()` | `test_clicking_while_the_panel_is_busy_...`、`test_clicking_a_notice_for_a_missing_session_...` |
| 点击时不 `open_panel` | `test_clicking_the_notice_reopens_the_panel_...` |
| 去掉"没有出口"的早退（改成靠异常兜底） | `test_a_panel_without_a_notifier_degrades_quietly`（日志里出现发射失败） |

第一版的 `test_the_same_turn_never_notifies_twice` 曾**通过得没意义**：它回填真
journal 后，`_append(once=...)` 因事件已存在返回 `False` → 走到失败分支，测到的是
journal 的幂等而不是本处的占位记录（消融时没变红才发现的）。现改成回填一个"第二次
确认**成功**"的 journal 替身，消融即变红。

**绿**（交接时的验收命令与原文输出）：

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_delivery_notify.py tests/test_assistant_attachment_documents.py \
  tests/test_assistant_empty_state_capability.py tests/test_assistant_attachment_ref.py \
  tests/test_assistant_attachment_retry.py tests/test_assistant_attachments.py \
  tests/test_assistant_draft_store.py tests/test_assistant_session_draft.py \
  tests/test_assistant_panel.py tests/test_assistant_terminal_codes.py \
  tests/test_assistant_workspace_display.py tests/test_assistant_close_reopen.py \
  tests/test_assistant_steering_panel.py tests/test_assistant_turn_journal.py \
  tests/test_assistant_chat_broadcast.py tests/test_chat_attachments.py \
  tests/test_architecture.py tests/test_pr_report_discipline.py
........................................................................ [100%]
924 passed in 144.89s (0:02:24)     # 第一次全量（118 条本批用例）
```

交接前又补了三条用例（多实例隔离两种配置 + 点击抛异常不外逃）与两处健壮性微调，
**交付态**（当前工作树）同一命令的输出：

```
All checks passed!                  # python -m ruff check pet/ tests/
........................................................................ [100%]
929 passed in 96.21s (0:01:36)      # 121 条本批用例 + 808 条既有用例，全绿
```

（中间一次全量是 `928 passed in 95.39s`，再往前 `924 passed in 144.89s`——三次都是绿的，
差异只是本批用例条数从 118 → 120 → 121。）

静态检查：`python -m ruff check pet/assistant/notify.py pet/assistant/entry.py pet/assistant/panel.py tests/test_assistant_delivery_notify.py` → `All checks passed!`

**未在本机验证的能力**（如实说明，不沉默代替结论）：

- 真实屏幕上的通知观感（位置/堆叠/点击命中）——全程 `QT_QPA_PLATFORM=offscreen`，
  离屏下 `DesktopNotification` 只会被创建与 `show()`，看不到实际像素；该组件是既有
  实现（聊天窗、定时任务、节日提醒都在用），本次不修改它。
- 「用户真的点了那条桌面气泡」的人机交互——用例走的是 `on_click` 这个回调本身
  （`call["on_click"]()`），不是鼠标事件投递到桌面气泡窗口上。
- macOS / Linux 的通知行为与最小化语义（`isMinimized()` 在无窗口管理器的离屏
  平台返回 True，已由用例钉住；真实平台未测）。

## 六、入场红（与本批无关，但必须先说）

`tests/test_assistant_terminal_codes.py::test_planner_degradation_is_reported_as_its_own_fact`
在**我动手之前**就是红的：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    "tests/test_assistant_terminal_codes.py::test_planner_degradation_is_reported_as_its_own_fact"
>       assert "降级" in report.state_text
E       AssertionError: assert '降级' in '直接回答 · 中途没做完规划'
1 failed in 2.65s
```

证据：`pet/assistant/terminal_report.py` 的 mtime 是 2026-10-29 **17:38:50**，
`tests/test_assistant_terminal_codes.py` 是 **17:02:03**（本批第一次编辑是
18:46:20），且两个文件都在本次改动之外；该用例单独跑同样红，与本批代码无关。
处理：按"不许改断言迁就实现"，改的是**措辞表那一行**（「中途没做完规划」→
「中途规划降级」），断言一个字没动；`tests/test_assistant_terminal_codes.py` 26 条全绿。
如果评审认为那句措辞是刻意避开「降级」这个技术词，那么要改的是那条断言的合同，
请主线下判断——本批不擅自改断言。

## 七、已知限制与后续

- 通知只有一条（同一轮一条），不做"多轮批量汇总"。
- 不做"通知里直接看回复摘要"：正文只有一句状态，因为正文来自措辞表（单一来源），
  摘要会引入第二份文案。
- 点击回跳**只切会话**，不额外滚动到那一条消息/不高亮（B4 需求只要求"回到那一轮结果"）。
- 面板正忙时点击 → 如实返回 `False` 并记一条 info 日志，但**不重试**：等用户再点一次。
  若主线要"忙时排队等空闲再切"，那是新交互，不在本批。
- 未在真机验证的部分见 §五末。
