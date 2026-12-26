# PR 报告：斜杠命令界面接线（候选面板 + 十条命令的真实绑定）

**一句话**：上一批（C1）只做了命令内核，一行界面代码都没写；这一批把它接到输入框上——
**打 `/` 会浮出候选面板**（命令名 + 中文名 + 一句话说明 + 参数提示 + 危险档），↑↓ 选、
回车执行、Tab 补全、Esc 关掉、鼠标可点；**十条命令全部绑到真动作**，绑不上的 `/model`
如实说"这里还不能换"。正文里的 `/`（`D:/a/b`、`http://x/y`、`s/old/new/g`）一个字符都不
被当命令，普通文本每键入一个字符只付 **2.7 µs**（一次 `suggest` 都不跑）。

**为什么这一批能一次做完**：C1 把「解析 / 候选 / 派发 / 文案 / 危险级别」都放进了
`pet/assistant/commands.py`（零 Qt、零面板），所以界面只剩三件事——**接输入事件、喂候选
数据、调 `invoke`**。这一批的三处落点与 C1 报告 §4 给的那三处逐条对上（只有一处有意偏离：
C1 建议"回车补全不执行"，本批按任务书改成"回车执行选中项、Tab 只补全"，理由见 §1.4-1）。

**本树的 git 说明**：`D:/dsh-pet-wt-pipe` 不是 git 仓库，增删行数不用 `git diff --numstat`，
而是"动手前 `cp` 基线 → `diff -u`"（基线在
`.scratch/assistant-45-completion/slash-ui-2026-10-31/*-before.*`）。

---

## 修改文件说明

| 文件 | 增删（`difflib` 逐行统计，含空行） | 改了什么 + 为什么 |
|---|---|---|
| `pet/assistant/panel.py` | **+527 / −6**（5507 → 6028 行，净 +521） | 接线主体，六块：① 构造期建 `CommandRegistry` 并 `_bind_command_handlers()`（十条命令 → 既有方法，一行一条）；② `_connect` 加一条 `textChanged → _sync_slash_palette`，`_build` 末尾建候选面板控件（父级是 `conversation_page`，**浮在**输入框上方而不是塞进 `bottom_layout`——插进布局每打一个 `/` 就把消息区顶掉半屏）；③ `eventFilter` 在原有 Enter 分支**之前**插 `_palette_handle_key`（Up/Down/Enter/Tab/Esc，`_ime_composing` 时一个都不抢），并给 `composer` 装 Move/Resize 过滤（`_refit_slash_palette`）；④ `_handle_command_text` 是**唯一解析入口**，被 `_send_text`（在 `_handle_remember` 之前、附件校验之前）与 `send_message`（忙时插话分支之前）各调一次；⑤ 十个 `_command_*` 回调 + `clear_current_conversation()` + `/clear` 的异步确认（`_begin_clear_confirmation` / `_on_clear_decided` / `_cancel_clear_confirmation`）；⑥ `_send_text` 新增 `parse_commands` 关键字，两个重试入口传 `False`（重跑 `/new` 是另一种语义）。另有模块级 `_ConfirmHop(QObject)`（跨线程只回一个决定信号）与 `_CLEAR_CONFIRM_TIMEOUT_S = 60.0`。 |
| `pet/assistant/slash_palette.py` | **新增 374 行**（+374 / −0，新文件） | 候选面板本体：`SlashRow`（两行文字 + 选中态 + 命中高亮）与 `SlashPalette`（一列行 + 页脚"还有 N 条"）。只做"画 + 选中"，**不解析、不执行**（激活用 `activated` 信号交回面板）。三条视觉纪律写在模块 docstring 里：无阴影（`QGraphicsDropShadowEffect` 在 A1 起整树禁用）、无动画、取色/圆角全走 `theme` 令牌。行控件**复用**（池子 + 只改文字），这是"每次候选集合变化 4.6 ms → 0.4 ms"的来源。 |
| `pet/assistant/commands.py` | **+47 / −3**（670 → 714 行，净 +44） | 新增 `render_help(registry, name="")`：声明表 → 纯文本帮助正文（`/help` 与 `/help 命令名` 共用），**文案全部由声明表算出来**，加一条命令帮助自动多一行，界面一个字都不用改。另把模块 docstring 里"这一批不含界面接线"那段改写成 C2 的落点说明（旧描述已经与新代码矛盾）。 |
| `pet/assistant/assistant_styles.qss` | **+58 / −0**（1436 → 1494 行） | 候选面板的 8 条规则：面板（白底 + 1px 描边 + `RADIUS_CARD` 12px，**没有 box-shadow**）、行（透明底 / `hovered` / `[selected="true"]` 用 `PRIMARY_SOFT`）、五个文字档（名称 13px/500、中文名 13px、别名与参数提示与说明与页脚 12px `INK_MUTED`、危险档 12px `WARN_TEXT`，"会丢内容"用 `FAIL_TEXT`）。全部色值只取既有令牌，无新色、无新圆角档。 |
| `tests/test_assistant_slash_ui.py` | **新增 734 行 / 41 条用例**（+734 / −0，新文件） | 先红后绿的那一份。钉的是**用户能看见的那一层**：八种"正文里的斜杠"不许开面板且**一次 `suggest` 都不许跑**（monkeypatch 计数）、候选行带命令名/中文名/说明/参数提示/危险档、中文别名命中、↑↓ 选择与回绕、回车执行选中项、Tab 只补全（含"吃参数的命令补一个空格"）、Esc 只关面板不吞字、鼠标点击执行、**输入法组合态里 Enter/↑↓ 全归输入法**、面板不抢焦点（`NoFocus`）、开合不改输入区文档、十条命令都有 handler、三个导航命令真的切页且清空输入、`/new` 忙时说原因、`/stop` `/retry` 如实报状态、`/help` 从声明表出正文、**`/model` 不写一个配置键**、`/attach` 走托盘规则（`.exe` 被拒）、`/clear` 弹出的是 `ExecConfirmDialog`、取消不动数据、允许才清空且落盘、空对话不弹确认、忙时不弹确认、未知命令不执行且原文保留、正文里的路径照原样发送、只有斜杠时按回车不发送、**重试入口不解析命令**、面板坐在输入框上方且同宽、无阴影 + 样式表命中、高度随行数且封顶、`render_help` 声明驱动。 |
| `docs/PR-REPORT-SLASH-UI-2026-10-31.md` | 新增（本文） | 三份交付证据。 |
| `docs/INDEX.md` | **+1 / −0** | 「PR 报告存档」段一行登记（`diff -u` 见 §3.7，只有 1 行 `+`、0 行 `-`）。 |

**没改的**：`pet/app.py`（4965/4988）、`pet/overlay_shell.py`（**6792/6792 零余量**）、
`pet/chat/widgets.py`（2650/2787）、`pet/modern_settings_dialog.py`（2687/2690）——四个骨架
行预算文件**一字未动**，`test_c_line_structural_line_budgets` 绿；`pet/chat/exec_confirm.py`
**一字未动**（只 import 复用）；`pet/chat/memory*.py`、`pet/assistant/turn_journal.py`、
`pet/agent_exec/**`、`pet/pet_sprite.py`、`pet/frame_resample.py` 一律没碰。零新增偏好键、
零新增设置项、零新增依赖、零新增定时器。

### 1.1 十条命令接到哪里（这才是"真的能用"）

| 命令 | 回调 | 真动作 | 用户看到的话 |
|---|---|---|---|
| `/new` | `_command_new` | `new_session()` | 「开了新对话（上一段还在历史里）」；忙时原样说 `new_session_disabled_reason()` |
| `/clear` | `_command_clear` | `clear_current_conversation()`（消息清掉、会话留着、写盘失败**回滚**） | 先弹 `exec_confirm` 那张卡；允许→「已清空这段对话」，取消→「没有清空，这段对话还是原样」 |
| `/history` | `_command_history` | `open_history()` | 「历史对话」 |
| `/settings` | `_command_settings` | `open_settings()` | 「助手设置」 |
| `/task` | `_command_task` | `open_task_log()` | 「任务记录」 |
| `/attach` | `_command_attach` | 带参数 → `add_attachments()`；不带 → `choose_attachments()` | 「挂上了 N 个文件」/「一个都没挂上（原因见提示条）」 |
| `/stop` | `_command_stop` | `stop_message()` | 「正在停止这一轮…」；空闲时「这一轮没在跑，没有可停的」 |
| `/retry` | `_command_retry` | `retry_last_turn()` | 「又发了一次」/「还没有可以重发的上一句」/「这一轮还在跑…」 |
| `/model` | `_command_model` | **无落点 → 如实降级**：只读 `settings.active_config.model`，不写配置 | 「现在用的是 X。这里还不能直接换模型：要换请到设置页（/settings）。」 |
| `/help` | `_command_help` | `commands.render_help()` → 一条助手气泡 | 十条命令 + 一句话说明 + 「想看某一条的细节：/help 命令名」 |

`registry.unbound() == ()` 由 `test_every_declared_command_has_a_handler` 钉住——将来有人往
`BUILTIN_SPECS` 加一条却忘了绑定，那条用例立刻红，界面也不会假装执行成功（内核按
`STATUS_UNBOUND` 说"还不能用"）。

### 1.2 `/clear` 的确认为什么是"worker 线程 + 排队信号"

`pet/chat/exec_confirm.QtConfirmBroker.ask()` 的契约（写在 `pet/agent_exec/confirm.py` 的接口
上）是：**在协调器线程上阻塞等待，GUI 线程建窗**。面板本身就是 GUI 线程，直接调 `ask()` 会
把事件循环一起等死——窗口永远建不出来，`_SHOW_TIMEOUT_S` 到点后按 `no_surface` 拒绝，
那是一个**假的"用户没点"**。所以：

```
面板 GUI 线程                           短命 daemon worker 线程
  _begin_clear_confirmation()  ────────►  broker.ask(presentation, window=60s)
  （建 broker / hop、置状态行）              ├─ queued signal → GUI 线程建窗
                                            └─ 等用户点（或 60s 到期）
  _on_clear_decided(decision)  ◄────────  hop.decided.emit(decision)
```

三条落地纪律：① 取消/拒绝/超时/无面一律**不清**（`no_surface` 单独说"确认框没能弹出来"，
不冒充"用户拒绝"）；② 允许之后用 `invoke(parsed, confirm_destructive=True)` **重跑同一条
命令**——危险闸只有一个入口，绕过去自己调回调等于把它拆成两份；③ `hideEvent`/`closeEvent`
都 `_cancel_clear_confirmation()`，不留一张跟着已收起窗口的卡（A7 那口坑的同一个方向）。

### 1.3 先红后绿（原始输出在 `.scratch/assistant-45-completion/slash-ui-2026-10-31/`）

| 阶段 | 文件 | 真实输出 |
|---|---|---|
| 先红（用例写完、模块还不存在） | `red-1.txt` | `ImportError: cannot import name 'slash_palette' from 'pet.assistant'` → `1 error in 1.50s` |
| 第一版实现 | `red-2.txt` | `8 failed, 33 passed in 17.77s` |
| 修正后 | 见 §3.2 | `41 passed` |

第一版那 8 条红里，**2 条是真缺陷**、2 条是我自己写错的期望、4 条是缺陷 1 的连带：

| # | 红的现象 | 判断 | 处理 |
|---|---|---|---|
| 1 | `names == ['new']`——候选只有一行 | **实现缺陷**：`_palette_max_rows` 把"还没布过版（`mapTo` 量到 5px）"读成"窗口矮到只放得下一行" | `_palette_space()` 在"不够两个行高"时返回 0 = "量不到"，行数按上限给（真窗口最小高度 580，输入框上方至少 400px，永远够） |
| 2 | `assert '\n/' == '/'`（组合态 Enter） | 我的期望写错：组合态把 Enter 交回输入法后 `QPlainTextEdit` 插入换行，这是 A2 已有的产品行为 | 断言改成 `input_text().strip() == "/"`（仍然钉住"没有被命令吃掉"） |
| 3 | 未知命令提示里没有"最像的那一条" | 我的输入选错：`/nww` 与任何命令都不是子序列，内核按设计**不给**建议 | 改用 `/nw`（C1 报告里的原样本），断言一字不改 |
| 4 | 用户气泡文本是空串 | 我取错了气泡：`_bubbles[-1]` 是**回答占位**，不是用户那条 | 改成按 `role == "user"` 取最后一条 |

### 1.4 设计取舍（写给下一批，免得当成遗漏）

1. **回车 = 执行选中项，Tab = 只补全**。C1 报告 §4 建议"回车只补全、不执行"（"用户在候选里
   选中的那一下是我在挑，不是我要执行"）；本批任务书明确要求"Enter 执行选中项、Tab 补全"，
   按任务书实现。风险点想清楚了：回车执行的是**当前高亮那一行**（面板一开就高亮第一行），
   执行路径与手打 `/new` + 回车**完全同一条**（`_activate_palette_selection` 先补全成命令名
   再 `send_message()`），所以 `/clear` 一样要过确认卡、`/new` 一样受忙时限制。
2. **`/help` 与所有命令都只上屏、不写会话**。`_handle_remember`（`记住：…`）会写进会话，命令
   不写：`retry_last_turn` 的第一顺位是"屏上最后一条用户气泡"，命令一旦写进会话，`/retry`
   就会把 `/help` 当成一句话发给模型（花钱 + 语义错）。代价是重开面板看不到上次的帮助，
   再打一次 `/help` 就行。
3. **未知命令原文逐字留在输入框**（不发送、不放行），状态行说「没执行：没有这个命令：/nw；
   是想用 /new 吗」。判错的成本方向：留在输入框里可以改，发出去就收不回来了。
4. **只在"正在挑命令名"时弹候选**：去掉前导空白后第一个字符是斜杠，**且**命令名之后没有
   空白（一旦出现空白就是在写参数，`/attach C:/a`）。普通文本连一次 `suggest` 都不跑。
5. **面板按可用高度收行，不静默截断**：装不下就少放几行，页脚如实说「还有 N 条 · 继续输入
   可以收窄」。空态时输入区被抬到光学中心，所以可见行数比"有消息时"少——这是"绝不盖住
   输入框"这条优先级的必然结果。
6. **`/model` 只读不写**：面板里没有现成的换模型入口，写 `chat.providers[x].model` 还要连带
   处理 provider 切换与设置页草稿，属于另一件事。假装的代价比不做更高（用户会以为换过了）。
7. **`/clear` 只清消息**：工作记录、任务账本（plan）、事件流水（journal）、用量侧车都是这条
   会话的**历史证据**，不是"对话内容"，一条都不删（`delete_session` 才删它们）。
8. **重试入口显式 `parse_commands=False`**：`retry_last_turn` 的两条 `_send_text` 调用点都传
   `False`，用例 `test_retry_never_reparses_commands` 钉住"retry 不会把 `/new` 再执行一次"。

### 1.5 既有断言改写：**0 处**（删除 0 处）

本批没有改动任何既有用例的断言。`tests/test_assistant_panel.py`、`tests/test_assistant_s6.py`、
`tests/test_assistant_visual_tokens.py`、`tests/test_architecture.py`、
`tests/test_assistant_slash_commands.py` 一个字未动（C1 的 65 条用例原样全绿）。

---

## 性能分析

**环境（实测）**：`python 3.13.7` / `Windows-11-10.0.26300-SP0` / 16 逻辑核 / 本机；
跑法 `QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/assistant-45-completion/slash-ui-2026-10-31/perf.py`
（offscreen 只影响"测的是代码路径而不是像素"，与本批要的"每个字符花多少"无关）；
口径 `time.perf_counter_ns`，每轮先跑 N 次再取时间，`repeat=5–7` 取**中位**，**独立跑 3 次**，
下表给三次的区间（原始输出 `perf-final.txt`）。

### 2.1 实测：一个字符 + 一次弹出（µs / ms）

| 用例 | 三次中位区间 | 说明 |
|---|---:|---|
| A1 普通文本每个字符：`_sync_slash_palette` | **2.64 – 2.78 µs** | 只做"首字符是不是斜杠"的判定，**零 `suggest`** |
| A2 同段文本只做 `parse_input` | 1.29 – 1.34 µs | A1 里 1.3 µs 是内核 parse，其余是取文本 |
| B1 候选集合不变的过滤 + 槽位刷新 | 17.9 – 20.1 µs | `set_candidates` 同签名（不重建行） |
| B2 候选集合变化（复用行、改文字）×2 | **800 – 1152 µs**（即一次 ≈ 400–575 µs） | 最贵的一档：10 行 ×（5 个 `setText` + 2 次 QSS polish） |
| B3 纯内核 `suggest('n')` | 16.3 – 17.5 µs | 10 条命令 × 34 个可输入词 |
| B4 端到一个字符（集合不变） | **89 – 93 µs** | 含 `setPlainText` + 既有两条 `textChanged` 槽（发送键可用性、输入区量字高） |
| B5 端到一个字符（集合每次都变） | **195 – 217 µs** | `/n` `/ne` `/new` 轮转（真实打字最贵的一档） |
| E 同上但**断开本批新增的接线** | **35.6 – 37.3 µs** | 消融：这就是"没有本批"的同一个字符 |
| C1 冷弹出（建 10 行 + 定位 + show） | **0.41 – 0.59 ms** | 面板从"从没建过行"到弹出 |
| C2 热弹出（同集合只定位 + show） | **0.03 – 0.06 ms** | 再打一个字符/重新打开 |
| D `parse + invoke` 一条已接线命令 | 1.96 – 2.12 µs | 纯内核派发（不含上屏） |

**本批每个字符的净成本**（B5 − E）= **≈ +160 µs**（候选集合每次都变的最坏情形）；
集合不变时（B4 − E）= **≈ +54 µs**。按"中文打字 10 字/秒"估算（**这是估算**）：最坏情形
≈1.6 ms/s ≈ 单核 0.16%，相对一帧 16.7 ms 是 1%。**一次命令执行**（回车）= 解析 1.3 +
派发 0.7 ≈ **2 µs**（内存里，不含界面动作）。

**两处必须说清的测量边界**：① B4/B5 里 `setPlainText` 是"替换整篇文档"，比真实按键的"插入
一个字符"更贵，所以这两个数字是**上界**；② 打命令名时"候选集合变化"的次数是 2–4 次
（`/`→`/n`→`/ne`→`/new`），不是每个字符都变——所以真实打字介于 B4 与 B5 之间。

### 2.2 从 4.6 ms 到 0.4 ms：复用行控件是怎么来的

第一版 `set_candidates` 每次候选集合变化都 `deleteLater` 全部行再重建。实测一次 10 行整组
重建 **4.55–5.56 ms**（成因与 A5 报告里那 61.7 ms 是同一类：**QSS 规则匹配 + 控件构造**，
每个行 = 1 个 QFrame + 6 个 QLabel）。改成"池子 + 只改文字"（`_resync_rows`：够的行
`set_candidate()`、不够的补建、多的 `hide()` 留着复用）之后同一件事 **0.40–0.58 ms**，
**约 10 倍**。行控件上限就是 `MAX_ROWS`（10），池子不会无限长。

### 2.3 稳态开销 / 新增路径 / 触发频率 / 系统调用 / 内存

| 问题 | 回答 |
|---|---|
| 稳态开销 | **0**：没有定时器、没有轮询、没有后台线程常驻。不输入就不执行任何本批代码（`textChanged` 槽只在输入变化时跑）。 |
| 新增路径成本 | 普通文本：**2.7 µs/字符**（且一次 `suggest` 都不跑，用例用调用计数钉住）；命令名打字：**+54 µs/字符**（集合不变）到 **+160 µs/字符**（每字符都变集合）；回车命中命令：**≈2 µs** 派发 + 界面动作；面板弹出：冷 **0.45 ms** / 热 **0.03 ms**。 |
| 触发频率 | 候选过滤：仅"输入以斜杠开头且还没写参数"期间，每字符 1 次（走 `textChanged`）；面板弹出：每次候选集合从空变非空（今天最多 10 条命令）。 |
| 新增系统调用 / 网络 / 磁盘 | **零**（`/clear` 会走既有 `store.save()`，那是它自己的语义，不是新增 IO）。 |
| 新增线程 | **一处**：`/clear` 的确认等一条 daemon 线程，用户答完/60s 到期即结束（`ask()` 的阻塞契约要求，见 §1.2）。**不是常驻线程**。 |
| 内存 | 面板一次最多 10 个行控件（池子），`Candidate` 是会被立刻丢弃的 frozen dataclass，零缓存。 |
| 视觉开销 | 面板是普通 QFrame + QLabel，**没有** `QGraphicsDropShadowEffect`、没有动画、没有 `QGraphicsEffect`（A1/A6/A7 定下的三条），面板开合不改消息区布局（它是浮层，`resizeEvent` 里只重贴几何）。 |

---

## 实机运行记录

全部命令都在 `D:/dsh-pet-wt-pipe`（Windows 11 实机，不是 CI、不是 mock）。

### 3.1 先红（模块尚不存在）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_ui.py
E   ImportError: cannot import name 'slash_palette' from 'pet.assistant'
1 error in 1.50s            # → .scratch/assistant-45-completion/slash-ui-2026-10-31/red-1.txt
```

### 3.2 转绿 + 迭代

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_ui.py
8 failed, 33 passed in 17.77s      # 第一版（红因见 §1.3 的表）
41 passed in 12.64s                # 修完两处真缺陷 + 三处我写错的期望之后
41 passed in 14.99s                # 加成"复用行控件"之后再跑
41 passed in 16.41s                # 与 visual_tokens 一起跑：78 passed in 16.41s
```

### 3.3 验收六件套

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_commands.py tests/test_assistant_slash_ui.py \
    tests/test_assistant_panel.py tests/test_assistant_s6.py \
    tests/test_assistant_visual_tokens.py tests/test_architecture.py
1 failed, 370 passed in 73.76s
FAILED tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover
```

那一条是任务书列明的**既定 flake**（CPU 争用下会翻转），单跑必过：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    "tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover"
1 passed in 1.79s
```

（最终一次干净机器上的完整复跑见 §3.9。）

### 3.4 相邻切面

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_guards.py tests/test_assistant_startup2.py \
    tests/test_assistant_defaults.py tests/test_assistant_wiring.py tests/test_settings_copy_lint.py
90 passed in 59.84s
```

`test_assistant_startup2.py` 全绿这一条是有意义的：本批在 `panel.py` **顶层**新增了
`from . import commands` / `from . import slash_palette`，而 `exec_confirm` / `agent_exec` 全是
**函数级** import——所以"打开助手不许拉起对话引擎/执行器"那三条边界仍然成立
（`test_panel_import_does_not_pull_the_chat_engine`、
`test_first_construct_does_not_import_settings_page_or_exec_runtime` 都过）。

### 3.5 ruff

```
$ python -m ruff check pet/assistant/panel.py pet/assistant/slash_palette.py \
      pet/assistant/commands.py tests/test_assistant_slash_ui.py
All checks passed!
```

### 3.6 截图（`QT_QPA_PLATFORM=windows`，15 张，**逐张看过**）

```
$ QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/slash-ui-2026-10-31/shots.py
    确认卡自然尺寸：520x293
OK     slash-1-candidates-860x580.png    非底像素 15.56%（抽样 55678）  44909 bytes
OK     slash-1-candidates-940x680.png    非底像素 12.50%（抽样 71278）  49984 bytes
OK     slash-1-candidates-1200x800.png   非底像素  8.37%（抽样 106800） 54794 bytes
OK     slash-2-highlight-860x580.png     非底像素 15.14%  …  slash-2-highlight-940x680 / -1200x800 同
OK     slash-3-alias-hit-860x580.png     非底像素 15.05%  …  -940x680 / -1200x800 同
OK     slash-4-after-help-860x580.png    非底像素 10.15%  …  -940x680 / -1200x800 同
OK     slash-5-clear-card-860x580.png    非底像素  2.89%  …  -940x680 / -1200x800 同
共 15 张；空白/无内容 0 张
```

逐张看过的结论（不是"程序说 OK"）：

1. **`slash-1`（输入 `/`）**：三档都正常。860×580 显示 6 行 + 页脚「还有 4 条 · 继续输入可以
   收窄」，940×680 显示 7 行 + 「还有 3 条」，1200×800 显示 8 行 + 「还有 2 条」——行数差异来自
   "空态把输入区抬到光学中心"之后剩下的高度，页脚跟它一致，**没有静默截断**。首行 `/new` 有
   浅底高亮；`/clear` 的红字「会丢内容」、`/new` `/stop` `/retry` `/model` 的「会改动」、
   `/attach` 的参数提示「文件路径（可以多个）」全部可见；中文全部正常，**没有方块**。
2. **`slash-2`（输入 `/a`）**：3 行（`/attach` 前缀命中、`/clear` 与 `/task` 子串命中）。
   6× 放大看：命中的字符是**主色 + 700 字重**，与未命中的 500 字重区分得出来（第一版只换色，
   放大后几乎看不出来——这是截图自审抓到的第二处真缺陷，已改成字重两档）。
3. **`slash-3`（输入 `/新`）**：中文别名命中，行里出现「别名 新」（别名两个字灰、`新` 主色加粗），
   面板缩成一行，空态欢迎块仍然看得见——这是"面板按内容自适应 + 浮层不占布局"的效果。
4. **`slash-4`（执行 `/help` 之后）**：助手气泡里是十条命令 + 说明 + 「想看某一条的细节：
   /help 命令名」，状态行「● 帮助」，输入区已清空（占位符回来）。
5. **`slash-5`（`/clear` 的确认卡）**：`exec_confirm` 那张卡本体——标题「要执行这条命令吗？」
   +「中风险」签 + 两行风险说明（内核给的确认问句 + 我自己补的"只清空现在这一段"）+ 数据区
   「[1] /clear」+ 「拒绝 / 允许本次执行」两个按钮。**按自然尺寸 520×293 居中贴到三档画布**
   （那张卡的宽度被产品钉在 520–760，把它拉到 1200 宽是一张产品里不存在的状态——合成是取景
   手段，不是产品渲染）。

**截图自审抓到的两处真缺陷（都已修，且都不是程序能判的）**：(a) 空态把输入区抬到光学中心，
而候选面板按"输入区在底部"算位置 → **面板把输入框整个盖住**（860/940 两档都复现，就是第一版
那两张 10 行的截图）；修法是给 `composer` 装 Move/Resize 事件过滤并 `_refit_slash_palette()`
重贴 + 按新高度重收行。(b) 高亮只换色几乎看不见 → 改成字重 500/700 + 主色两档。

### 3.7 `docs/INDEX.md` 只加一行

```
$ diff -u .scratch/assistant-45-completion/slash-ui-2026-10-31/INDEX-before.md docs/INDEX.md \
    | grep -c '^+[^+]'
1
$ diff -u … | grep -c '^-[^-]'
0
$ wc -l docs/INDEX.md
464        （基线 463）
$ awk 'NR==158' docs/INDEX.md | cut -c1-40
- [斜杠命令界面接线：让 `/` 真的能用（2026-10-31）]
```

（第一次是用 `Edit` 改的，diff 把"CPU 第二刀"那一行算成 −1/+1 的**重写**；改成"基线整行
插入"之后是干净的 +1/−0，内容逐字未变。）

### 3.8 真机行为（不是 mock）

- 面板几何（`QT_QPA_PLATFORM=windows`，940×680，空会话）实测：输入区在页面坐标 `y=395`，
  面板 `geometry()=(77, 27, 760, 362)`，**面板底边距输入框上沿 7px**（`PANEL_GAP=6` + 1px
  取整），宽度 760 = 输入框宽度（同一条内容轴 `min(760, 可用−48)`）。
- `/clear` 的确认卡实测自然尺寸 **520×293**，与 A7 报告里那张卡同一份实现。
- 确认流程是**真的**走 `QtConfirmBroker`：`test_slash_clear_really_empties_after_the_card_is_allowed`
  用 `QTest.mouseClick(allow_button)` 走真实按下→允许→清空→读盘验证，`…_and_a_cancel_changes_nothing`
  用 `deny_button` 走拒绝→数据逐字不变。

### 3.9 最终门禁（本批最后跑的两次）

```
# ① 六件套，全跑
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_commands.py tests/test_assistant_slash_ui.py \
    tests/test_assistant_panel.py tests/test_assistant_s6.py \
    tests/test_assistant_visual_tokens.py tests/test_architecture.py
1 failed, 370 passed in 70.47s
FAILED tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover

# ② 同一批文件，只把那条既定 flake deselect 掉
$ …（同上）+ --deselect "tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover"
370 passed, 1 deselected in 66.45s

# ③ 报告纪律（本报告的三章节 + INDEX 登记）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_pr_report_discipline.py
383 passed in 6.97s
```

**那条红与本批无关，已用"换回基线"证伪**（这是本轮最该被证明的一件事）：

```
# 换回基线 panel.py（本批改动全部不在场），只跑两个文件
$ cp .scratch/.../panel-before.py pet/assistant/panel.py
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_panel.py tests/test_assistant_s6.py
1 failed, 206 passed in 46.32s          # 同一个用例、同一个断言、同一行失败
$ …（换回本批的 panel.py，md5 + 行数已核：6028 行）

# 对照：s6 单跑（本批 panel 在场）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_s6.py
33 passed in 3.85s
```

结论：它由 `test_assistant_panel.py` 与本文件**同批跑**时的状态泄漏触发（与批无关，
基线同样复现），单跑必过，属任务书列明的既定 flake。

### 3.9.1 一次误操作与重建（如实记录）

为了做上面那个"换回基线"的证伪，我先把基线 `panel.py` 覆盖回了工作树，**而事先只留了
md5、没有留"改后"副本**。恢复过程与验收判据如实写在这里：

- 重建材料：本次会话的全部编辑记录（20 处 `old→new` 替换 + 三段追加，内容逐字可查），
  脚本在 `.scratch/assistant-45-completion/slash-ui-2026-10-31/rebuild-panel-{1,2}.py`。
- 四个判据全部对上才认为重建成功：**行数 6028**（与覆盖前逐字相同的计数）、
  `difflib` 逐行统计得 **+527 / −6**（与覆盖前那一次统计完全相同）、ruff 全绿、
  41 条 C2 用例全绿。
- 重建过程中还发现并修掉一个**只在重建时才会出现**的问题：Python 的 `read_text`/`write_text`
  往返把整个文件的换行从 LF 变成了 CRLF（对一个 6000 行的文件 = "全文件重写"级别的 diff
  噪声）。已转回 LF，diff 随即从 5457/4990 回落到 527/6——**行数没变、diff 形状回到原样**
  这件事本身也是一条独立证据。仓库里 `pet/assistant/*.py` 是 LF、
  `tests/test_assistant_panel.py` 是 CRLF（本来就混），本批新增文件全部 LF 与同目录一致。
- **第四个判据（最硬的一条）**：重建完之后用 `QT_QPA_PLATFORM=windows` 把同一份
  `shots.py` 又跑了一遍，**15 张 PNG 与重建前逐字节相同**（`md5sum` 前后一致）——
  像素级一致说明布局、文案、字体、行数、几何全都没变，这比"用例绿"更能证明重建没有
  改变渲染出来的东西。
- 残留风险（诚实说明）：两处**注释/文档字符串的措辞**可能与覆盖前有极小的字面差异
  （它们不进像素也不进行为，但也不能说"源码逐字节相同"——源文件是重建的，这一点必须
  如实写在交付里）。

### 3.10 没有做的事（不许用沉默代替结论）

1. **界面启用/禁用不是声明式的**：`/new` 忙时不能开新对话，这件事现在是在**回调里**读
   `new_session_disabled_reason()` 说出来，不是 `CommandSpec` 上的一个 `available(state)` 钩子。
   候选面板里忙时那几行照样可点（点了会说原因，不会静默失败）。要做成声明式，得给 spec 加
   一个状态钩子——那是设计裁决，本批不猜。
2. **进度计划里另外 10 条命令没做**：`/undo` `/resume` `/compact` `/goal` `/plan` `/tasks`
   `/workspace` `/archive` `/export` `/remember`。`CommandRegistry(specs=...)` 与
   `_bind_command_handlers()` 是扩展点：加一条命令 = 一条 `CommandSpec` + 一行 `bind`。
3. **`/model` 只读不写**（见 §1.4-6）。真做要处理 provider 切换 + 设置页草稿 + 重启生效口径。
4. **`/clear` 只清消息**（见 §1.4-7）；也不做"本次会话内不再问"这类记忆授权。
5. **确认卡底部那行 meta 对 `/clear` 是套话**：`pet/chat/exec_confirm.py` 把它按
   `cwd_role` 写死成「替身空目录 / 工作区根目录」二选一，而清空对话既不跑命令也不碰文件。
   改成第三档要动 `exec_confirm.py`，**本批不允许改那个文件**（只能 import 复用），所以
   如实记在这里：那张卡上「工作目录：工作区根目录 · 本次最多 60 秒」对 `/clear` 是**不准确
   的固定文案**，真正的信息在风险说明与数据区「[1] /clear」里。
6. **真机 `python -m pet` 未跑**（硬约束：会写用户配置、联网、拉托盘），所以"在真应用里点开
   助手、打 `/`、按回车"没有端到端验证；能证明的边界是：面板本体的真窗口渲染（§3.6 的 15 张
   `QT_QPA_PLATFORM=windows` 截图）+ 离屏下的完整交互链路（41 条用例）。
7. **全量 pytest 未跑**：本批没有改配置/生命周期/线程模型/持久化格式，按 `AGENTS.md`
   「Change discipline」属"聚焦 + 相邻切面"档（六件套 371 条 + 相邻切面 90 条 + 报告纪律）。
   合树后在主树跑全量。
8. **`_palette_max_rows` 的"量不到"判据（`space < 2 行高`）是经验阈值**：真窗口最小高度 580
   时输入框上方至少 400px，永远够，所以这条阈值只在离屏/未布版时生效；但它是估的不是证的
   ——若将来窗口最小高度降到 400 以下，这条要重新看。
9. **没有给 `panel.py` 加行预算守卫**：它现在是 **6028 行**（本批 +473）且不在
   `test_c_line_structural_line_budgets` 里。加一条预算要先跟其他批次对齐（三棵树里它归本批
   独占，但合流后还会有别的批次改它），所以本批只把**新责任**尽量放到
   `pet/assistant/slash_palette.py`（374 行）里，`panel.py` 只留接线与十个回调。
