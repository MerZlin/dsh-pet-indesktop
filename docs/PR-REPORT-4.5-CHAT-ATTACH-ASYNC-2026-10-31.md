# 4.5.0：AI 对话窗附件取材搬出 GUI 线程 + 记忆提炼只认用户原话（2026-10-31）

> **基线**：`D:/dsh-pet-wt-cpu` 工作树开工前快照。这棵工作树**没有 `.git`**，所以
> 「基线」取的是开工前逐字节复制的 `/tmp/baseline-cpu/`；复制前后 `diff -rq` 与
> `D:/dsh-pet-wt-main`（同一提交的完整工作树）的 `pet/`、`tests/`、`docs/` 完全一致，
> 即以该提交为准。行数用 `git diff --no-index --numstat <基线> <当前>` 取。
> **日期**：2026-10-31
> **范围**：6 个文件（实现 2、测试 2、文档 2）
> **关联**：[`PR-REPORT-4.5-P0-ASSISTANT-2026-10-31`](PR-REPORT-4.5-P0-ASSISTANT-2026-10-31.md)
> §7.1 把"AI 对话窗（`chat/widgets.py:1959`）仍同步取材"登记为本批未做项；本报告是它
> 的后续，**复用**那批已定稿的纯函数与 `ProviderConfig.memory_extract_text` 运行时字段。

## 一、核心特性

**问题（两件，同一条发送路径）**：

1. **发大附件卡住整个应用**。`pet/chat/widgets.py:1958-1966` 在 GUI 线程上同步调
   `self.composer.attachment_prompt()` / `image_payloads()`——这两个方法会真的读文本、
   解 ZIP/OOXML、解析 PDF、base64 编码图片。实测一次取材连续占用 GUI 线程
   **300.9 ms**，期间 20 ms 心跳跳动 **0** 次：对话窗、桌宠动画、重绘一起停住。
2. **附件正文进了长期记忆**。同一段代码把取材结果拼进 `request_text`（喂给模型的那
   一段），`ChatService.send` 又把"本轮最后一条纯文本 user 消息"当成档 B 提炼的输入
   ⇒ 拖进来一份预算表、一份简历，**文件正文会被当成用户说过的话写进记忆**。实测抓到
   的提炼输入：`'这份预算说了什么\n\n附件：预算.txt（text/plain）\n```\n内部编号-SENTINEL-7f3a-预算表\r\n第二季度预算：先砍一半。\n```'`。

| # | 能力 | 说明 |
|---|---|---|
| 1 | GUI 线程只做路径快照 | 发送前 GUI 线程只调 `send_snapshot()`（纯路径元组，不 stat、不打开文件）；校验、读文本、解 ZIP/OOXML、PDF、图片 base64 全在短命 worker 上 |
| 2 | 事件循环里等，不空转 | `QEventLoop.exec()` + 排队信号；超时兜底是**一次性** `QTimer`。实测整次发送期间 GUI 最长一次没回到事件循环 **20.4 ms**（20 ms 心跳 15 次；5 ms 心跳 60 次、最长 6.2 ms） |
| 3 | 单飞 / 可取消 / 迟到丢弃 | 同一时刻只允许一个准备任务；关窗立刻收手，迟到结果按令牌丢掉；失败原因上屏，**输入与附件都留着** |
| 4 | 快照语义 | 等待期间用户新加的附件属于**下一句**（留在托盘里，不被这一轮吞掉）；发送成功只摘掉这一轮真正交出去的那几个 |
| 5 | 记忆提炼只认上屏原话 | 注入 `ProviderConfig.memory_extract_text = <用户手打的那句>`；只有附件没打字的轮次**不提炼**；重试注入同一句原话（不注 `_last_user_text`，那是"原话 + 附件正文"） |
| 6 | 没有附件时零变化 | 无附件轮不起线程（`run()` 直接返回，实测 1.6–9.5 µs），提炼输入与旧扫描取到的是**同一个字符串**（用例逐字比对） |

**红线 / 不变量**：

- **判据不变**：取材用的仍是 `attachment_tray` 那五个纯函数与同一套上限；本批只换
  执行位置。普通 AI 对话窗沿用的是**非严格**口径（读不出来写正文、超预算截断并说明、
  图片超限跳过），"20 万字以上的日志照旧收下 + 截断说明发出去"有专门用例钉着。
- **`None` = 没有注入**：`ProviderConfig.memory_extract_text` 为 `None` 时
  `ChatService` 逐字节沿用旧的"扫描最后一条纯文本 user 消息"（助手侧 4.5.0 P0-1 已定稿
  的契约，本批一个字都没改）。
- **不新增**：常驻线程、常驻定时器、偏好键、网络调用、落盘字段。
- **不跨线程建 Qt 对象**：`chat_send_payload` 一个 Qt 符号都没有（有用例做源码级检查）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/chat/attachment_prepare.py`（新增） | +266 / −0 | 普通 AI 对话窗的取材入口与等待器。`chat_send_payload(paths)`：纯函数，校验 → 文本/文档正文 → 图片 base64 一次做完，返回 `ChatAttachmentSendPayload`（继承助手侧的 `AttachmentSendPayload`，多加 `notices`——旧 `image_payloads()` 那几句"超限，未包含在消息中"要给用户看）。`AttachmentPreparer(QObject)`：`run(paths)` 在 GUI 线程上被调用，起一条 `chat-attach-prepare` 短命 daemon 线程做取材，结果经 `_PrepareHop`（无父 `QObject`，`Signal(object, object)` 载荷）排队回到 GUI 线程，等的是 `QEventLoop.exec()`；`cancel(reason)` / `busy()`；30 s 一次性 `QTimer` 兜底；令牌 + `_interrupt` 决定迟到结果丢不丢 |
| `pet/chat/widgets.py` | +116 / −11 | ① `send_message` 只保留"忙时停止 / 都没输入也没附件就返回 / 「记住：」指令"三段，之后交给 `_prepare_attachments()`，成功才走 `_send_prepared()`；② `_prepare_attachments()`：单飞闸 → 状态栏写「正在准备附件…」→ `AttachmentPreparer.run()` → 关窗标记 → 分别把 `problems` / `error` / `notices` 上屏（`composer._flash_notice`，旧通道），失败返回 `None`（输入与附件不清）；③ `_send_prepared()`：旧 `send_message` 的后半段，改为按**快照**拼 `display_text`/`request_text`、只摘掉 `payload.paths` 这几个附件、输入未变才清空；④ `retry_last()`：`_last_user_spoken`（原话）与 `_last_user_text`（原话 + 附件正文）分开，重试只把前者交给提炼；⑤ `_begin_generation(..., spoken_text=None)`：`config.memory_extract_text = spoken_text`（运行期注记，不落盘）；⑥ `done()`：关窗**先**置 `_prep_closing` 并 `cancel(PREPARE_CLOSED)`，再走既有收尾；⑦ 新增字段 `_last_user_spoken` / `_attachments_prep` / `_prep_closing` 与探针方法 `attachments_preparing()` |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_chat_attachment_async.py`（新增） | +507 / −0 | 13 条：慢解析期间 GUI 心跳（同时证明**解析与发送前校验**都跑在 `chat-attach-prepare` 而不是 `MainThread`）、等待不烧 CPU、单飞、关窗收口且迟到结果丢弃、文件被删/`.docx` 被改坏的失败原因可读且输入+附件保留、等待期间新加的附件属于下一句、超预算文本附件照旧截断发送、不新增常驻线程/定时器/偏好键、取材是纯数据且带实测耗时（含源码级 Qt 符号检查）、结构性守卫（`widgets.py` 不再出现 GUI 线程取材调用）、**经典聊天窗为什么不用改** |
| `tests/test_chat_attachment_memory_privacy.py`（新增） | +276 / −0 | 7 条（真 `ChatWindow` + 真 `ChatService` + 假 provider + 记录 hook）：附件正文不进提炼、只有附件的轮次不提炼、图片 base64 不进提炼、纯文字轮与旧扫描逐字一致、**重试**只注原话、角色扮演同一条规则、运行时注记不落盘（`to_dict` 形状 + 主配置 payload） |

**合计**：实现 **+382 / −11**、测试 **+783 / −0**（均为 `git diff --no-index --numstat` 对
基线快照的原始数字），新增文件 4 个、修改文件 2 个。

### 文档

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `docs/PR-REPORT-4.5-CHAT-ATTACH-ASYNC-2026-10-31.md`（新增） | 本文件 | 三章节交付证据（自指，不写自身行数） |
| `docs/INDEX.md` | +2 / −0 | 「PR 报告存档」段首追加独立一行（新文档入场规则第 1 条） |

### 未改动（特意没动）

| 文件 | 为什么不动 |
|---|---|
| `pet/chat/legacy_widgets.py`（经典聊天窗） | **它的发送路径上没有附件可读**：`ChatComposer` 只有 `input` + `send`，没有托盘，`send_message` 里 `text` 就是请求正文（`inspect.getsource` 里一个 `attachment_prompt`/`attachment_paths` 都没有），`send` 的正文也就是用户打的那句话——既没有同步取材可搬，也没有附件正文进提炼的可能。不是漏改。用例 `test_the_classic_window_has_no_attachment_capture_path` 把这条钉成事实 |
| `pet/chat/service.py` / `pet/chat/models.py` / `pet/chat/attachment_tray.py` / `pet/assistant/**` | 4.5.0 P0 已定稿：`memory_extract_text`（`None` = 旧逻辑）、`prepare_send_payload` 与五个纯函数、助手面板的等待器。本批**复用**它们，一个字节没改（`diff` 逐字节确认） |
| `tests/test_architecture.py` 的行数预算注释 | 预算常量 2787 不动（实测 2755 ≤ 2787，守卫绿）；但那段注释里的"`wc -l` 实测 **2650**、余量 137"已被本批改成 2755（余量 32），**没改**——该文件不在本批允许清单里，见 §七 |

## 三、实现要点

**发送路径的新形状**（`ChatWindow`）：

```
send_message()
  ├─ service.busy → stop（旧行为，未改）
  ├─ 空输入且无附件 → return（旧行为）
  ├─ 「记住：」指令 → 本地记忆（旧行为）
  └─ _prepare_attachments()
       ├─ 单飞闸：_attachments_prep.busy() → 只提示，不起第二条线程
       ├─ status = 「正在准备附件…」
       ├─ AttachmentPreparer.run(tray.attachment_paths)
       │    ├─ send_snapshot()            ← GUI 线程唯一碰的东西（纯路径元组）
       │    ├─ thread(chat-attach-prepare, daemon)
       │    │    └─ chat_send_payload(snapshot)：校验 → 正文 → 图片 base64
       │    ├─ QEventLoop.exec() ← 事件循环照常转；排队信号到 → quit()
       │    └─ 一次性 QTimer(30 s) 兜底
       └─ problems / error / notices → composer._flash_notice（旧通道）；None = 不发
     → _send_prepared(text, payload)
          ├─ display_text/request_text 用**快照**的附件名与正文
          ├─ 只 remove_attachment(payload.paths)；输入未变才 clear
          └─ _begin_generation(..., spoken_text=text)
```

**为什么是 `QEventLoop` 而不是 `while: processEvents`**：后者在队列空时立刻返回，是
空转（助手面板同一条注记：300 ms 的等待烧掉 281 ms CPU）。本批的 `process_time` 用例
专门咬这个形状（§六 的红绿实验里有一条把它改回空转后变红的记录）。

**为什么 worker 里是"校验 + 非严格取材"两步**：校验（`validation_problems_for`）原本
发生在**添加附件**那一刻，发送前不再复核；现在复核搬到 worker，代价是零 GUI 停顿。
取材沿用**非严格**口径：助手面板可以"读不出来就整轮不发"（它有常驻状态行与自己的
拒绝文案），普通 AI 对话窗一贯是"收下 + 说明"（20 万字日志会被添加口接受并说明会
截断），把它换成严格会让这类用户突然一个字都发不出去——那是范围外的行为改动。
`prepare_send_payload`（严格）因此**没有**被本批调用，两者共用的是它下面那五个纯函数。

**为什么提炼注入在 `_begin_generation` 里**：那是本窗**唯一**调 `service.send` 的地方
（`grep` 只有一处），所以"手打发送"与"重试"两条路都会经过它；字段本身是助手侧定稿的
运行期注记，`None` = 没有注入 = 旧扫描，因此调度器/经典窗/其它调用方行为不变。

**线程与信号模型**：worker 是 `threading.Thread(daemon=True)`，与助手面板同款（不是
`QThread`：它只跑纯函数、不需要事件循环，也不需要随窗口销毁而被 `wait`）。跨线程只
用一条 `Signal(object, object)`（`payload` 与 `token` 都是 `object`——签名里写具体类型
在跨线程排队时是最难查的一类错）。`_PrepareHop` **刻意没有父对象**：job 与 worker 闭包
持有它，窗口被销毁后 Qt 自动断掉连接，迟到的一次 `emit` 落在无人接收的信号上。

**取消语义**：`_interrupt` + 令牌是唯一判据。`cancel()` 只立标记并 `loop.quit()`，
`run()` 醒来后清任务；迟到的结果在 `_on_finished` 里因为令牌或标记不符被丢掉。关窗时
`done()` 先立 `_prep_closing` 再取消——等 `run()` 返回时窗口可能已被 `deleteLater`，
所以 `_prepare_attachments` 在这个标记下**一行都不往屏上写**（只读 Python 属性）。

## 四、性能分析

**方法（可复现）**：探针脚本 `%TEMP%/probe_attach.py`（一次性，不入库；环境与命令见下），
每个数字都注明命令与样本量。
**环境**：Windows 11 / Python 3.13.7 / PySide6 6.11.2。两套后端都量了：
`QT_QPA_PLATFORM=offscreen`（与测试同后端）与 `QT_QPA_PLATFORM=windows`（**真窗口后端**，
真的建 QDialog/真重绘）。
**命令**：`cd D:/dsh-pet-wt-cpu && QT_QPA_PLATFORM=<offscreen|windows> PYTHONPATH=. python %TEMP%/probe_attach.py`

| 指标 | 实测（offscreen） | 实测（windows 真窗口） | 归属 |
|---|---|---|---|
| **改前**：一次附件取材连续占用 GUI 线程 | **300.9 ms**（假慢解析 300 ms），期间 20 ms 心跳跳动 **0** 次 | **301.4 ms**，心跳 **0** 次 | 既有（被本批删掉的路径） |
| **改后**：整次发送期间 GUI 最长一次没回到事件循环 | **20.4 ms**（20 ms 心跳 15 次） | **21.6 ms**（20 ms 心跳 15 次） | 新增路径 |
| 同上，5 ms 心跳 | 60 次，最长 **6.2 ms** | 57 次，最长 **15.2 ms** | 新增路径 |
| 等待期间 CPU/墙钟 | **0.14** | **0.22** | 新增路径 |
| `chat_send_payload` `.docx`（20 段）冷/热 | 冷 **260.7 ms**（含首次惰性 import）、热 **1.1–3.3 ms**（n=5） | 热 **2.2–3.7 ms**（n=5） | 取材（既有逻辑，换线程） |
| 20 万字文本冷/热 | 冷 **78.1 ms**、热 **2.4–3.2 ms**（n=3） | 冷 **159.0 ms**、热 **3.8–7.2 ms**（n=3） | 同上 |
| 900 KB PNG | **5.7–20.2 ms**（n=3） | **11.4–35.2 ms**（n=3） | 同上 |
| 无附件轮 | **1.6–9.5 µs**（n=5，不起线程） | **1.8–13.0 µs**（n=5） | 新增路径 |
| 新增校验的相对成本（旧两步 vs 新一步，热缓存，n=7 中位） | `.docx` **+1.59 ms**、20 万字文本 **+2.03 ms**、900 KB PNG **+0.67 ms**、无附件 **+0.00 ms** | 同量级（同一份纯函数） | 新增（`validation_problems_for` 复核） |
| 线程 `start()+join()` | 中位 **252 µs**、最大 **2.8 ms**（n=200） | 中位 **356 µs**、最大 **3.2 ms**（n=200） | 新增路径（每条带附件的消息一次） |

**结论（逐条回答）**：

1. **稳态开销有没有变化**：纯文字轮**零变化**——`run()` 在快照为空时直接返回（1.6–9.5 µs，
   不起线程、不建定时器），提炼注入是一次属性赋值。带附件的轮次：GUI 线程的连续占用
   从"全部取材时间"（本例 300.9 ms；`.docx` 冷启动实测 260.7 ms）降到 **≤ 20.4 ms** 量级
   （= 一次心跳间隔，因为等待是睡着的）。
2. **新增路径的绝对成本与触发频率**：每条**带附件**的发送一次线程创建（252 µs 中位）
   + 一次 30 s 一次性定时器（跑完就 `stop()` + `deleteLater()`）+ 一次排队信号投递；
   另加一次校验复核（热缓存 +0.67～2.03 ms，跑在 worker 上，不计入 GUI 阻塞）。触发频率
   = 用户带附件发送的次数，没有其它入口。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**网络 0**（本批不新增任何请求）；
   磁盘读**没有新增类别**——读的还是原来那几个文件，只是换到 worker 上（多出来的一次
   是发送前复核的 `stat`/缓存命中，就是上一条那 +0.67～2.03 ms）；**线程**：每条带附件
   的发送一条短命 daemon 线程（跑完即退，用例检查 `chat-attach-prepare` 一个不剩）；
   **定时器**：每次发送一个一次性 QTimer，不是常驻。
4. **内存与缓存有没有增长**：没有新的模块级缓存（`chat_send_payload` 只委托给既有纯
   函数，`.docx`/文本的 `lru_cache` 是原来就有的）；每次发送的 `job`/`hop` 在 `run()`
   返回时清空，worker 闭包在线程结束后释放。**偏好键 0 新增**（用例比对 `config.data`
   的键集合）。

## 五、实机运行记录

**本机真实环境**（不是 CI、不是 mock 网络）：Windows 11，Python 3.13.7，PySide6 6.11.2，
真磁盘文件（合成的 20 段 `.docx` / 20 万字 `.txt` / 900 KB `.png`），真 Qt 事件循环与真
`QThread`/`threading.Thread`。**只替换网络**（`service.send` 或假 provider 的 `stream`）。

**① 根因现场复现（改动前的真实链路）**：`pytest -q tests/test_chat_attachment_async.py
tests/test_chat_attachment_memory_privacy.py`（实现回退到基线时）原始输出片段：

```
E           AssertionError: assert 'MainThread' != 'MainThread'
tests\test_chat_attachment_async.py:177: AssertionError
E               AssertionError: 提炼输入必须是用户原话，实际是：'这份预算说了什么\n\n附件：预算.txt（text/plain）\n```\n内部编号-SENTINEL-7f3a-预算表\r\n第二季度预算：先砍一半。\n```'
tests\test_chat_attachment_memory_privacy.py:118: AssertionError
E           AssertionError: 附件没了不许发出去
E           assert 2 == 1
tests\test_chat_attachment_async.py:293: AssertionError
16 failed, 4 passed in 22.27s
```

即：慢解析跑在 `MainThread`（GUI 线程）、附件正文原样进了提炼输入、被删掉的附件照样
发出去。

**② 用户可见行为的确认（改后同一命令）**：`20 passed in 12.93s`；在**真窗口后端**
（`QT_QPA_PLATFORM=windows`，真的建 QDialog、真重绘）上重跑同一批：`20 passed in 14.44s`。
探针的现场数字（真窗口后端）：

```
== 改前：GUI 线程同步取材 ==
一次取材阻塞 301.4 ms；阻塞期间 20ms 心跳跳动 0 次
== 改后：快照 + worker + QEventLoop ==
整次发送 347.5 ms；20ms 心跳跳动 15 次；最长间隔 21.6 ms；CPU/wall = 0.22
5ms 心跳：57 次，最长间隔 15.2 ms
```

- 等待期间状态栏写着「正在准备附件…」（用例用 `QTimer.singleShot(120, ...)` 在等待
  窗口里取样，断言这一句上屏）；
- 失败路径同理：文件被删 → 输入区提示「附件已不存在：简历.docx」，输入与附件都还在；
  `.docx` 被改坏 → 提示「读不了 …」。两条都有用例。
- **不能自动的那一半**：本批禁止 `python -m pet`，所以**没有**在打包版/真窗口里手动点过
  发送按钮，也就没有像素级截图。能自动的部分（真 Qt 事件循环 + 真控件 + 真文件）已在
  上面覆盖；`QT_QPA_PLATFORM=offscreen` 与真窗口的差别只在绘制后端，不影响本批要证的
  "GUI 线程有没有被占住"（心跳量的是同一颗 GUI 线程的事件循环）。

**③ 边界与失败路径（实机观察）**：

- 只有附件、一个字都没打：`ChatService` 拿到空串注入 → **不提炼**（`calls == []`）；
- 超预算文本（20 万字 + 10 字符）：**照旧发出去**，正文带「已截断」说明（旧口径不变）；
- 关窗时还在等附件：`done()` → 取消 → `run()` 立刻返回；等 worker 真的跑完再泵一轮事件
  循环，派发数仍然是 0（迟到结果被丢掉）；
- 等待期间新加一个附件：这一轮的请求正文里**没有**它，托盘里**留着**它（下一句用）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `ruff check pet/chat/widgets.py pet/chat/attachment_prepare.py tests/test_chat_attachment_async.py tests/test_chat_attachment_memory_privacy.py` | `All checks passed!` |
| 空白/冲突标记 | `git diff --no-index --check <基线快照> <当前>`（本树无 `.git`，见文首） | 无 trailing whitespace / space-before-tab 输出 |
| 先红 | 基线实现（`widgets.py` 回退 + 新模块移走）+ **本批最终** 20 条用例 | **16 failed, 4 passed in 22.27s**。通过的 4 条是刻意的：`test_waiting_for_a_slow_parse_does_not_burn_cpu`（假慢解析是 `time.sleep`，不烧 CPU，它咬的是空转形状）、`test_an_oversized_text_attachment_still_sends_with_a_truncation_note` 与 `test_plain_user_words_are_still_extracted_exactly_as_before`（**旧行为不许变**这两条本来就必须绿）、`test_the_classic_window_has_no_attachment_capture_path`（经典窗没有这条路径） |
| 后绿 | 同一命令 | **20 passed in 12.93s** |
| 后绿（真窗口后端） | `QT_QPA_PLATFORM=windows pytest -q tests/test_chat_attachment_async.py tests/test_chat_attachment_memory_privacy.py` | **20 passed in 14.44s** |
| 空转退化实验 | 把 `_await` 临时改成 `while not done: processEvents(...)` 再跑两条尺子 | CPU 用例变红、心跳用例仍绿（见 §六.1）→ 已还原 |
| 相邻面批量 1（聊天/附件/记忆/架构 13 个文件） | `pytest -q tests/test_chat_attachments.py tests/test_chat_memory.py tests/test_chat_memory_extract.py tests/test_chat_subsystem.py tests/test_chat_roleplay.py tests/test_chat_shared_behavior.py tests/test_chat_window_lifecycle.py tests/test_chat_history_paging.py tests/test_attachment_file_handling.py tests/test_chat_session_list_light.py tests/test_turn_journal_context.py tests/test_chat_composer_paste.py tests/test_architecture.py` | **576 passed, 1 skipped in 107.84s** |
| 相邻面批量 2（助手侧附件/记忆 + 其余聊天面 8 个文件） | `pytest -q tests/test_assistant_p0_attachment_async.py tests/test_assistant_p0_memory_privacy.py tests/test_assistant_attachments.py tests/test_assistant_attachment_documents.py tests/test_chat_thinking_web_search.py tests/test_chat_markdown.py tests/test_chat_compaction.py tests/test_chat_ui_geometry.py` | **136 passed in 50.27s** |
| 交付证据纪律 | `pytest -q tests/test_pr_report_discipline.py` | **455 passed in 13.81s**（含本报告的三个必备章节与 INDEX 登记） |
| 全量 pytest | 未跑（`AGENTS.md`/任务约束：本批禁 `python -m pytest -q` 全量） | 以"相邻面批量 + 架构守卫"替代，见 §七 |

### 六.1 空转退化实验（证明两条尺子各咬一种实现）

把 `_await` 的等待临时换成 `while 没结果 or 没中断 or 没超时: QApplication.processEvents()`
（随后已还原，`ruff` 与 `diff` 均无残留）：

```
E           AssertionError: 等待期间空转了：cpu=0.328s wall=0.563s
E           assert 0.328125 < (0.5632329000000027 * 0.5)
tests\test_chat_attachment_async.py:217: AssertionError   ← 行号是当时那版测试文件里的位置
1 failed in 7.57s        ← test_waiting_for_a_slow_parse_does_not_burn_cpu
1 passed in 8.59s        ← test_a_slow_attachment_parse_does_not_block_the_gui_thread
```

**这个结果是刻意的**：空转形状下事件循环**确实**在转（`processEvents` 会派发心跳），所以
心跳用例分不出它；反过来，**同步**实现下心跳用例立刻红（0 次跳动、慢解析在
`MainThread`），而 CPU 用例看不到——因为假慢解析是 `time.sleep`（不烧 CPU）。两条尺子
合起来才覆盖"GUI 线程有没有被占住"的两种坏形状，一条都不多余。

### 六.2 改动面确认

`diff -rq` 对同一提交的完整工作树（`D:/dsh-pet-wt-main`）逐目录比对，改动**只有这 6 个
文件**：`pet/chat/widgets.py`（改）、`pet/chat/attachment_prepare.py`（新）、
`tests/test_chat_attachment_async.py`（新）、`tests/test_chat_attachment_memory_privacy.py`
（新）、`docs/PR-REPORT-4.5-CHAT-ATTACH-ASYNC-2026-10-31.md`（新）、`docs/INDEX.md`（+2）。

**既有断言一条没删**：`tests/` 下只有两个**新增**文件，没有任何既有测试文件被修改，因此
本批不存在"改写既有断言"的情况（逐条说明那一栏为空）。

## 七、已知限制与后续

1. **`tests/test_architecture.py` 的行数预算注释已过时**（"`wc -l pet/chat/widgets.py`
   实测 2650、余量 137"；本批之后是 **2755**、余量 32）。预算常量与守卫都还绿，但那段
   注释里的实测值不再准确。该文件不在本批允许清单内，**故意没改**——建议下一批做一次
   仅注释的校准（一行）。
2. **等待期间用户新打的字**：发送成功时"输入未变才清空"（与发送出去的那句逐字比较），
   所以等待里新打的字不会被吞。但**旧文本被改动过**（例如在原文后追加）时按"已改"处理、
   整段保留——与旧实现的"无论什么都清空"不同，这是有意的（旧行为会把等待期间的输入
   丢掉，而等待是本批新引入的窗口）。
3. **`ChatAttachmentSendPayload.notices` 在真实可达路径上几乎为空**：超限图片在添加口
   与发送前复核那一步就被拒了（`problems`），`notices` 只剩"校验通过之后文件又变大"这种
   竞态。保留它是因为旧 `image_payloads()` 的提示通道不能凭空消失。
4. **没有像素级/打包版证据**：禁止 `python -m pet`，真窗口按钮点击与观感未验（见 §五②）。
5. **超时（30 s）没有真机探针**：造一个"读 30 秒还没读完"的附件需要网络盘/巨型 PDF，
   本机不制造这种材料；超时分支由代码路径 + 同款助手实现的既有用例覆盖，本批没有为它
   写假超时用例（写了也只是断言自己设的常量）。
6. **`legacy_widgets.py` 与 `quick_chat.py`**：前者没有附件托盘（见 §二"未改动"），后者
   也不读附件（`grep attachment_prompt` 只命中 `widgets.py` 一处），两条都不是用户路径。

## 八、风险与回滚

- **影响面**：普通 AI 对话窗的发送路径（含角色扮演同一个窗口）、它的重试路径、关窗收尾。
  助手面板、经典聊天窗、`quick_chat`、调度器**一行未改**。
- **开关**：没有新增开关/偏好键。回滚就是 `git revert`（本批没有落盘数据结构改动，也没有
  迁移），revert 后立即恢复"GUI 线程同步取材 + 从请求正文反推提炼输入"的旧行为。
- **残留状态**：无。worker 是 daemon 线程、跑完即退；超时定时器一次性；注入字段只在内存
  （`to_dict` pop 掉，有用例钉着）。
- **最坏情况**：取材线程里抛异常 → 变成一句「附件没能读完（XxxError）」并拒绝这一句
  （输入与附件保留），不会崩、不会静默发送半份内容。
