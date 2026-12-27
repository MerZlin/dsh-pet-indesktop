# 聊天窗骨架收薄：activity 展示 / 附件接入 / 抓屏适配器三块职责出栈（4.5.0 C 线）

> **基线**：`cd59eae5`（merge: 扮演状态 v1+v2（4.5.0 P2-1）；`origin/main` 同一 tree）
> **分支**：`refactor/45-c-chat-widgets`　**日期**：2026-10-24
> **范围**：11 个文件（实现 1 改 + 3 新建 / 测试 1 新建 + 2 改 / 文档 1 新建 + 2 改；
> 另 `pet/file_interpret/` 一行注释指针）
> **关联**：[`ROLEPLAY-STATE-DESIGN-2026-10-24.md`](ROLEPLAY-STATE-DESIGN-2026-10-24.md)、
> [`PR-REPORT-ROLEPLAY-STATE-2026-10-24.md`](PR-REPORT-ROLEPLAY-STATE-2026-10-24.md)、
> [`PR-REPORT-OVERLAY-HOST-SPLIT-2026-10-24.md`](PR-REPORT-OVERLAY-HOST-SPLIT-2026-10-24.md)

## 一、核心特性

`pet/chat/widgets.py` 是 4.5.0 里最大的一块结构债：`origin/main` 2800 行，分支上因为扮演状态、
受控执行卡片、附件粘贴、屏幕感知等近期功能全塞在这里，涨到 **3231** 行。本刀按
**每类职责唯一归属**把它收薄，不按行数切碎、不压行、不删注释、不合并语句：

| # | 搬走的职责 | 新归属 | 骨架留下的 |
|---|---|---|---|
| 1 | **activity 展示**：思考/联网过程面板的攒行、摘要文案、展开收起；工具执行卡片的归属过滤 + 100 ms 节流落点 | `pet/chat/activity_view.py`（`ThinkingPanel` / `ExecCardPresenter`） | 气泡里的一处构造 + 三个转发方法；`ChatWindow._connect` 里的一处装配 + 一个会话 id 读数 |
| 2 | **附件接入**：上限口径、纯校验、剪贴板临时物化与归属回收 | `pet/chat/attachments.py` | `AttachmentTextEdit` / `AttachmentChip` / `ChatComposer` 三个控件（控件行为不动） |
| 3 | **抓屏适配器**：GUI 线程跳板、隐藏自家窗口→抓屏→裁剪→还原、PNG 编码、本地 OCR 桥 | `pet/chat/screen_access.py`（`_GuiInvoker` / `QtScreenAccess`） | `ChatWindow.__init__` 里的一次构造 |

**未被搬走的三块，以及为什么**（这是本刀做过的判断，不是遗漏）：

| 职责 | 决定 | 原因 |
|---|---|---|
| 会话装配（`_build`，268 行） | 留下 | 它不是一类职责，是一个控件树的构造顺序表：`self.xxx = QWidget(...)` 四十余处，抽出去只能靠"把这些属性塞进一个 dataclass 再解包"，那不是解耦而是换个地方写同一段代码，还要为每个属性发明字段名。真正可拆的是**域**（侧边栏 / 时间线 / 输入区），那是下一刀的题目，不是本刀。 |
| 消息列表渲染 + 滚动锚定（`_load`/`_add`/`_prepend`/`_load_earlier`/`_remove_bubble`/`_bottom`/`_apply_prepend_anchor`…） | 留下 | 它与**流式生命周期**共享同一份可变状态（`_bubble` / `_bubbles` / `_hidden_count` / `_bulk_loading` / `_prepend_anchor` / `_scroll_pin` / `_stream_follow_output`）：`_begin_generation` 建气泡、`_typewriter_tick` 每 18 ms 改正文并贴底、`_complete_finished` 写盘再重建列表。把渲染搬走就必须让"在途气泡"跨模块共享并交接贴底欠账，那正好落在本刀"零行为变化"最不能证明的地方（滚动锚定靠 `rangeChanged` 的时序，一次 owner 变化就可能变成"切会话回到顶部"）。按任务书的兜底条款换一块，并在这里写明。 |
| 发送编排（`send_message` / `_begin_generation`）+ 流式生命周期（`_started`/`_activity`/`_delta`/`_typewriter_tick`/`_finished`/`_complete_finished`/`_error`/`_stopped`/`_reset`） | 留下 | 扮演状态 seam（`_roleplay_inputs`、`sync_session`、`status_guard_strict`、v2 压缩状态）的装配点就在 `_begin_generation` 里，且与 `ChatService` 的信号时序、取消语义、通知/免打扰、TTS 朗读钩子共处一条链。本刀的红线之一是**这些一条都不能退化**，最可靠的做法就是整段不动（diff 里没有任何 hunk 落在这一区，见第二节的 hunk 清单）。 |

**红线 / 不变量**（本刀不允许被破坏的语义，逐条在第三、六节给出证据）：

- 控件树、文案、可见性、样式表、信号时序、流式增量、取消语义、通知/免打扰、分页、
  滚动锚定、会话删除、附件、TTS 朗读钩子**全部不变**；
- 扮演状态三条行为（`_roleplay_inputs` 逐键读、状态随既有保存落盘、`status_guard_strict`
  装配 `roleplay_cast` + 状态姓名）与 v2 压缩状态**零退化**；
- 不改 `legacy_widgets.py` / `quick_chat.py` / `prompt.py` / `models.py` / `compaction.py` /
  `roleplay_state.py` 的产品行为，不改 `app.py` / `overlay_shell.py` / `settings_domains/` /
  `AGENTS.md` / `tests/test_architecture.py` 预算常量。

**行数账**（`wc -l`，未压行、未删注释）：

| 文件 | 拆前 | 拆后 | 变化 |
|---|---:|---:|---:|
| `pet/chat/widgets.py` | 3231 | **2767** | **−464** |
| `pet/chat/activity_view.py` | — | 240 | 新建 |
| `pet/chat/attachments.py` | — | 191 | 新建 |
| `pet/chat/screen_access.py` | — | 194 | 新建 |
| `pet/chat/`（chat 包内全部） | 现有 | 现有 + 625 | 三块职责各有一个唯一归属 |

`origin/main` 是 2800 行，本刀后 **2767**，既满足"C 线只降不升"，也把分支上比主线多出的
431 行连本带利收回（−33 相对 `origin/main`）。

## 二、修改文件说明

`git diff --numstat`（已跟踪文件）：

```
47      511     pet/chat/widgets.py
1       1       pet/file_interpret/__init__.py
2       2       tests/test_chat_attachments.py
10      8       tests/test_chat_composer_paste.py
```

新增文件：`pet/chat/activity_view.py`（240）、`pet/chat/attachments.py`（191）、
`pet/chat/screen_access.py`（194）、`tests/test_chat_activity_view.py`（169）、
本文档。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/widgets.py` | +47 / −511 | 三块职责整体搬出，只留接线。diff 的 hunk 只有六处：① import 区（去掉 `QBuffer/QIODevice/QMetaObject/QObject/Slot/QImage/tempfile/json`，加上三个新模块与 `ThinkingPanel`/`ExecCardPresenter`）；② `_GuiInvoker` + `QtScreenAccess` 整段删除（−176）；③ 附件上限常量与 `validate_attachment_additions` 及其四个判定助手删除（−78）；④ 剪贴板缓存 5 个函数 + 2 个常量 + `_looks_like_real_text` 删除（−82）；⑤ `MessageBubble` 的思考面板构造、实体方法、`_show_thinking_panel`/`_thinking_summary`/`_refresh_thinking`/`_on_thinking_toggled` 换成 `ThinkingPanel` 的构造 + 6 个一行转发（其中 `_refresh_thinking` 保留是因为 `tests/test_chat_thinking_web_search.py` 直接调它，属于既有测试 seam）；⑥ `_connect` 里执行卡片的 deck/字典/timer/总线接线换成 `ExecCardPresenter` 一次装配 + `_current_session_id` 读数。**没有任何 hunk 落在 `send_message` / `_begin_generation` / `_roleplay_inputs` / 流式回调 / 滚动锚定 / 分页 / 会话删除 / 附件控件行为上。** |
| `pet/chat/activity_view.py` | +240 新建 | activity 展示的唯一归属。`ThinkingPanel(QObject)` 持有折叠按钮、正文标签、80 ms 合并刷新的 timer，提供 `has_content` / `record` / `append_reasoning` / `add_activity` / `restore` / `finish` / `refresh`。**刻意不是容器控件**：拆分前 toggle/body 是气泡 `surface` 的直接子控件，多包一层 `QWidget` 会改变控件树并给每个气泡加一次布局与 polish 成本（实测 +0.165 ms/气泡，见第四节），所以面板在构造时把两个控件按原次序 `addWidget` 进宿主给的布局。`ExecCardPresenter(QObject)` 持有 `ExecCardDeck` / 卡片字典 / 100 ms timer，做归属过滤（`session_id_provider`）、节流渲染、缺气泡时不留落点；节流与有界队列的纯逻辑仍在既有的 `pet/chat/exec_card.py`（未动）。 |
| `pet/chat/attachments.py` | +191 新建 | 附件接入的唯一归属：`MAX_ATTACHMENTS` / `MAX_IMAGE_BYTES` / `MAX_IMAGE_TOTAL_BYTES` / `MAX_TEXT_TOTAL_CHARS` / `TEXT_EXTENSIONS`、`attachment_is_image` / `attachment_is_text` / `attachment_file_size` / `attachment_text_chars`、`validate_attachment_additions`、剪贴板三件套（`clipboard_image_dir` / `save_clipboard_image` / `is_clipboard_cache_file` / `discard_clipboard_cache`）、`mime_to_image`、`looks_like_real_text`。函数体逐字搬移，只把私有名改成模块内公有名（唯一归属后不再是"某文件的内部助手"）；警告文案、阈值、判断次序一个字符没动。 |
| `pet/chat/screen_access.py` | +194 新建 | 抓屏适配器的唯一归属：`_GuiInvoker`（阻塞式跨线程跳板）与 `QtScreenAccess`（`marshal` / `capture` / `encode_png` / `ocr`）逐字搬移，四个注入点（`hider_factory` / `grabber` / `screen_getter` / `settler`）保留。`pet/chat/widgets.py` 仍 re-export `QtScreenAccess`，所以 `legacy_widgets.py:320` 的 `from .widgets import QtScreenAccess` 与 `tests/test_agent_screen.py` 的三处 import **一行没改**。 |
| `pet/file_interpret/__init__.py` | +1 / −1 | 只改注释里的指针：`pet/chat/widgets.py _TEXT_EXTENSIONS` → `pet/chat/attachments.py TEXT_EXTENSIONS`，避免注释描述旧位置。 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_chat_activity_view.py` | +169 新建 | 7 例，直连新模块：思考面板默认隐藏 / 收行后出现 / 摘要文案与收起 / 回显即收起 / 无记录时视觉等于旧行为；执行卡片的**跨会话归属过滤**、**无在途气泡不留落点**、**同一请求只挂一张卡片**、**提交态（无 request_id）也挂得上**。 |
| `tests/test_chat_attachments.py` | +2 / −2 | 只把 `MAX_*` 与 `validate_attachment_additions` 的 import 指向新模块（断言未改）。 |
| `tests/test_chat_composer_paste.py` | +10 / −8 | 同上：`_save_clipboard_image` / `_is_clipboard_cache_file` 改成新模块的公有名（`save_clipboard_image` / `is_clipboard_cache_file`），5 处调用点与文件头 import 同步改名，断言未改。 |

### 未改动（明确说明）

`pet/chat/legacy_widgets.py`、`pet/quick_chat.py`、`pet/chat/prompt.py`、
`pet/chat/models.py`、`pet/chat/compaction.py`、`pet/chat/roleplay_state.py`、
`pet/chat/exec_card.py`、`pet/app.py`、`pet/overlay_shell.py`、`pet/settings_domains/`、
`AGENTS.md`、`tests/test_architecture.py` 的行数预算常量：**零改动**。

## 三、实现要点

1. **搬行为、不搬控件树**。`ThinkingPanel` 是 `QObject` 而不是 `QWidget`，原因写在它的
   docstring 里：容器控件会改变 `findChildren` 结果与 QSS 祖先链，并给每个气泡多一次布局
   与 polish。这条判断有实测支撑（第四节：+0.165 ms/气泡，控件数 10→11），也有等价性
   证据支撑（第五节：改成非容器后两棵树的控件快照 md5 相同）。
2. **落位与行为分开**。面板拿到宿主给的 `surface` 与 `surface_layout`，按原次序把自己
   两个控件挂进去；气泡仍决定"面板在正文之上、执行卡片之下"。执行卡片仍由
   `MessageBubble.add_exec_card`（`insertWidget(0, …)`）落在同一格，归属没变。
3. **装配点只留读数**。`ChatWindow._connect` 现在只有一次 `ExecCardPresenter(...)` 构造
   与一次 `attach()`；presenter 通过两个回调取"本节对话是谁"（`_current_session_id`）与
   "在途气泡在哪"（`lambda: self._bubble`），渲染完成回调仍是 `_update_conversation_height`。
   这样窗口不再持有 deck/字典/timer，但信号的 **QueuedConnection 语义与线程亲和性不变**
   （presenter 以窗口为 parent，同在 GUI 线程）。
4. **搬运面按"能证明"划**。三个搬走的块都是"给出输入→给出输出"的叶子：附件是纯函数 +
   文件系统，抓屏是注入式适配器，activity 面板是纯视图。留下的是与在途气泡、滚动欠账、
   provider 信号时序共享状态的三块（会话装配 / 消息列表 / 发送编排 + 流式生命周期），
   理由见第一节表格——本刀的验收标准是"零行为变化可证明"，不是"行数最小"。
5. **既有 import seam 一律保留**。`widgets.QtScreenAccess`、`widgets.resolve_bg_pixmap`
   等对外名字不动，`legacy_widgets` / `ai_settings_page` / `settings_dialog` 零改动；
   测试侧的改名只发生在"新模块成为唯一归属"的那两个名字上，并同步了 5 处调用点。

## 四、性能分析

环境：Windows 11、Python 3.13.7、PySide6 6.11.2、`QT_QPA_PLATFORM=offscreen`、本机。
基线树用 `git archive HEAD pet` 导出到同一块盘的临时目录（避免盘符/cache 混淆），
两棵树跑**同一份探针脚本**。脚本路径 `/tmp/probe_perf.py`、`/tmp/probe_import.py`
（探针不进仓库）。

| 指标 | 基线 | 本刀 | 结论 |
|---|---|---|---|
| `MessageBubble(...)` 构造（n=200，正文字符 80） | 中位 **1.375 ms**，p95 1.939 ms | 中位 **1.359 ms**，p95 1.862 ms | 噪声内（差 −0.016 ms）。**这正是把 ThinkingPanel 做成 `QObject` 的理由**：先做成容器控件时实测中位 1.489 ms / 子控件 10→11，即 +0.165 ms/气泡、+1 个 QWidget；改回非容器后与基线一致、子控件回到 10。 |
| `ChatWindow(Config(tmp), "shenshen")` 构造（n=20） | 中位 15.156 ms，p95 24.914 ms | 中位 15.917 ms，p95 26.978 ms | 噪声内（+0.76 ms，≈+5%，两棵树 p95 也同档）；presenter 构造只多一个 QObject + QTimer，与基线自建的 `_exec_timer` 等价。 |
| `import pet.chat.widgets`（冷进程，n=5 交替，同盘） | 中位 **582.8 ms** | 中位 **592.2 ms** | **+9.4 ms（+1.6%）**，每个进程一次。三个新模块的独立 import 成本（Qt 已加载后，n=3 中位）：`attachments` 1.394 ms、`activity_view` 1.347 ms、`screen_access` 1.519 ms，合计 ≈4.3 ms，其余为噪声。 |
| `ThinkingPanel.refresh()`（2000 条 activity + 80 字 reasoning，n=500） | 同一段代码，拆前在气泡里 | **4.71 ms/次** | 纯搬移，成本不变；调用频次由 80 ms 合并 timer 决定（未改 interval）。 |
| 执行卡片归属读数的间接层（`session_id_provider()`，n=200 000×5） | 无此层（`self.session.session_id` 直读） | **0.162 µs/次** | 每条执行快照一次；一次 `ExecCardDeck.apply` + 一次 `ExecTaskCard.apply` 是毫秒级，本层可忽略。 |

逐条回答：

- **稳态开销**：气泡构造、窗口构造、activity 刷新都在噪声内或完全不变；唯一稳态新增是
  每条执行快照 0.162 µs 的读数间接层。
- **新增路径成本与触发频率**：`import pet.chat.widgets` +9.4 ms，**每进程一次**（聊天窗是
  按需构造的可选 UI，只在打开聊天/设置页时走这条 import）；执行卡片节流仍 100 ms 一次、
  思考面板仍 80 ms 合并刷新一次，频率未变。
- **新的系统调用 / 网络 / 磁盘 / 线程**：**零**。搬运没有引入任何 IO：附件与剪贴板的文件
  操作与拆前逐条相同，抓屏路径的隐藏/还原/裁剪/编码逐字相同，activity 面板纯内存。
  三个新模块都不起线程、不注册全局对象、不新增 cache。
- **内存有无增长**：每气泡 0 增长（控件数 10→10，`ThinkingPanel` 是轻量 QObject，与其
  父子对象同寿命）；每窗口 0 增长（presenter 取代现场自建的 QTimer + 两个字典，字典搬进
  presenter 里）；进程级常驻只多三个模块对象及其字节码。

## 五、实机运行记录

> 说明：本刀是结构重构，验证都在本机真实环境跑（不是 CI、不是 mock 服务）。Qt 用
> `QT_QPA_PLATFORM=offscreen` 起真 `QApplication` 与真事件循环（`processEvents`），
> 没有 fixed sleep。**可见窗口没有人工看一眼**，见第七节。

### 1. 控件树 / 文案 / 可见性等价性（新旧两棵树跑同一探针）

```
$ PYTHONPATH=/tmp/cchat-base python /tmp/probe_bubble.py /tmp/bubble_base.json   # cd59eae5 的 widgets.py
$ PYTHONPATH=<本次工作树>  python /tmp/probe_bubble.py /tmp/bubble_new.json
$ md5sum /tmp/bubble_base.json /tmp/bubble_new.json
da139c5c3a4e650910197659cc9a4b67  /tmp/bubble_base.json
da139c5c3a4e650910197659cc9a4b67  /tmp/bubble_new.json     ← 逐字节相同
$ diff /tmp/bubble_base.json /tmp/bubble_new.json | grep -cE '^[<>]'
0
```

探针内容：7 个阶段（新建 / 收 activity 行 / `finish_thinking` / 点击展开 / 带记录回显 /
空记录回显 / 用户侧工具行）逐一 dump 控件树（类名、objectName、visible、isHidden、
text、样式表、checked）、`surface_layout` 的项次序、以及 `thinking_record` 与
`has_thinking`。**两棵树输出 md5 相同**意味着：控件集合、次序、文案、可见性、样式表、
折叠状态一个字节都没变。

> 中间态记录：`ThinkingPanel` 最初做成容器 `QWidget` 时，同一探针有 84 行差异（每个阶段
> 多一个 `ThinkingPanel#thinking-panel` 节点 + 布局项从两个控件变成一个容器），且气泡构造
> +0.165 ms。正是因为这份差异，才改成"面板只挂两个控件"的 `QObject` 形态。

### 2. 聚焦测试族（真 Qt 事件循环）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_*.py tests/test_agent_screen.py \
    tests/test_agent_exec_card.py tests/test_agent_context_bridge.py tests/test_architecture.py \
    -q -p no:cacheprovider
739 passed, 1 skipped in 81.43s
```

其中受影响最直接的 7 个文件（附件 / 粘贴 / 思考联网 / agent 进度 / 历史分页 / 扮演状态 /
抓屏）在改动前后各跑一遍：**176 passed**（改动前）→ **176 passed**（改动后），
数字与基线完全一致；新模块单文件 `tests/test_chat_activity_view.py` **7 passed**。

最终门（在本文档与索引登记之后重跑）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_attachments.py \
    tests/test_chat_composer_paste.py tests/test_chat_thinking_web_search.py \
    tests/test_chat_agent_progress.py tests/test_chat_history_paging.py \
    tests/test_chat_roleplay_state.py tests/test_chat_activity_view.py \
    tests/test_agent_screen.py tests/test_architecture.py -q -p no:cacheprovider
203 passed in 26.19s
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pr_report_discipline.py -q
275 passed, 2 failed        ← 两条均为基线自带（见 §五.5），本文档自身的登记校验已通过
```

### 3. 静态门

```
$ ruff check pet tests tools
All checks passed!
$ python -m py_compile pet/chat/widgets.py pet/chat/activity_view.py pet/chat/attachments.py pet/chat/screen_access.py
（无输出，退出码 0）
$ git diff --check
（无输出）
```

### 4. 扮演状态 seam：三条行为 + v2 压缩状态逐条对账

| 要求 | 装配点 | 本刀是否触碰 | 回归证据 |
|---|---|---|---|
| `_roleplay_inputs` 逐键读（`config` 可能是 slot 路由视图） | `widgets.py:2222` | **零改动**（diff 无 hunk 落在这一区，`git diff \| grep '^[+-]' \| grep -c roleplay` = **0**） | `tests/test_chat_roleplay_state.py::test_turning_roleplay_off_freezes_the_state_and_stops_injecting` 等窗口族用例全绿 |
| 状态随既有保存落盘（不新增写盘通道） | `_begin_generation` 里 `sync_session(...)` + 既有的 `store.save_absorbing` | 零改动（hunk 清单里没有任何 `@ -2xxx` 落点） | `::test_modern_window_syncs_the_state_and_persists_it_with_the_message`、`::test_classic_window_syncs_the_state_and_persists_it`、`::test_quick_chat_syncs_the_state_and_persists_it` |
| `status_guard_strict` 装配（`roleplay_cast` + 状态姓名） | `widgets.py:2296` `config.agent_status_guard_strict = (roleplay_cast, *guard_fragments(roleplay_state))` | 零改动 | `::test_modern_window_puts_state_names_into_the_strict_guard`（断言姓名同时出现在 `status_guard` 与 `agent_status_guard_strict`）、`::test_classic_window_syncs_the_state_and_persists_it`（经典窗同档断言）、`tests/test_chat_agent_progress.py:653/876` |
| v2 压缩状态（同请求同锁一次 save、同请求抽取） | `pet/chat/compaction.py` + `roleplay_state.clean_state` | 两个文件零改动 | `::test_compaction_writes_summary_and_state_in_one_save`（断言 `len(saves) == 1` 且状态字段完整）、`::test_malformed_state_block_keeps_the_old_state`、`::test_summary_request_asks_for_a_state_block_only_when_state_exists` |

结论：三条行为一条未退化，且**不是靠"改了再验"**——发送装配口与流式生命周期整段没有 diff。

### 5. 一次观察到的、与本刀无关的负载相关抖动（含基线树对照实验）

第一次跑同一批 26 个文件时，
`tests/test_chat_roleplay_state.py::test_malformed_state_block_keeps_the_old_state[摘要\n【状态】\n这行不是状态格式]`
红过一次；随后另一批 5 文件的首次运行又红了一次
（`::test_save_roleplay_only_touches_the_roleplay_key`，断言点 `reloaded.summary["text"]`）。
处置与归因：

- 单跑该用例 **3 passed**；上面这两批重跑都全绿。
- **基线树对照**：把 `git archive HEAD pet tests pytest.ini pyproject.toml` 导出到同一块盘的
  临时目录（HEAD = `cd59eae5`，**不含本刀任何改动**），跑同一份 4 文件批 ×6：
  `82 passed` ×5 + **`1 failed, 81 passed`**（红的正是
  `test_malformed_state_block_keeps_the_old_state[摘要\n【状态】\n在场人物：\n未收束线索：]`）。
  同一份批次在本刀树上 ×6（+新模块文件，89 例/次）：**6/6 全绿**。
  ⇒ 抖动**在基线树上就存在**（约 1/6 触发），走的是 `session_store` 的异步 writer +
  `store.flush(timeout=20)` 与压缩后台线程那条链路，与本刀改动的四个文件没有交集
  （三个搬走的块都是纯视图/纯函数，`session_store`/`compaction`/`roleplay_state`/
  `models` 零改动）。按项目纪律（`PR-MERGE-LESSONS-2026-09-12.md`：时序用例用宽预算、
  不准固定 sleep 猜）登记为**既有负载相关抖动**，不当作本刀引入的失败，也不掩盖。
- `test_pr_report_discipline.py` 的两条红是 `PR-REPORT-OVERLAY-HOST-SPLIT-2026-10-24.md` 与
  `PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` **未在 `docs/INDEX.md` 登记**。证据：
  `git show HEAD:docs/INDEX.md | grep -c "PR-REPORT-ROLEPLAY-STATE-2026-10-24.md\|PR-REPORT-OVERLAY-HOST-SPLIT-2026-10-24.md"`
  → **0**，即基线 `cd59eae5` 上这两条就是红的（`docs/` 在本刀里除本文档与 `INDEX.md` 的
  本次登记外没有改动）。**本刀不代替那两刀补登记**（不越权改他人报告归属），留作主线待办。

## 六、后续与风险

1. **消息列表渲染 / 滚动锚定**仍然在骨架里（第一节说明理由）。下一刀的可行切法：先给
   "在途气泡 + 贴底欠账"单独抽一个 `TimelineFollow` 取值对象（只搬状态，不搬布局），
   等它稳定后再搬渲染——否则任何一次 owner 变化都可能变成"切会话回到顶部"。
2. **`widgets.QtScreenAccess` 仍是 re-export**。`legacy_widgets.py` 的 import 指向旧模块名，
   属于"机械调整可做但不必做"；若后续清理，改一行 import 即可，本刀选择零改动以缩小验证面。
3. **`_refresh_thinking` 保留在气泡上**只是既有测试 seam（`tests/test_chat_thinking_web_search.py`
   直接调用），消费产品代码没有用它。等那个测试改用 `thinking_panel.refresh()` 后可以删。
4. **可见窗口未人工验收**：本机另有一个 4.4.0 实例在跑，按纪律不起可见窗、不杀进程，
   所以"思考面板展开/收起的手感、执行卡片挂进气泡的观感"只有控件树与文案级的等价证据，
   没有截图。
5. **未跑全量 pytest**（按指令只跑聚焦族）；跨平台（macOS/Linux）未验。
6. `docs/DEV-HANDOVER.md` 的 `chat/` 目录树已补三个新模块行（保持结构描述与代码一致）。
