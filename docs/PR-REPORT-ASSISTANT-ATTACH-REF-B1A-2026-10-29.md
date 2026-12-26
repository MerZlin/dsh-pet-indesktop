# 肥鱼助手 B1a：附件有界引用 / 快照合同 + 重试语义（2026-10-29）

> **基线**：`f999d77a`（脏工作树；本轮只做 B1a 薄片，会话草稿 B1b 不在范围内）
> **日期**：2026-10-29
> **范围**：6 个文件（实现 3：`pet/assistant/panel.py` 改动 + 2 个新模块；测试 2 个新增文件）
> **关联**：R1-B 路线里的 B1a（附件有界引用/快照合同 + 重试语义）

## 一、核心特性

**问题**：今天附件在发送之后只剩一个文件名（拼在 `display_text` 里），`ChatMessage`
没有任何附件字段；「重试」只重发文字，附件**静默消失**。反方向的错更坏：若"顺手"
改成按路径重读，用户重试就会**静默拿到一份已经变了的输入**——他重试是想重做同一件事，
不是想换输入。

本切片给附件一条**有界、可验证的引用**，并把「重试」变成一道闸门：

| # | 能力 | 说明 |
|---|---|---|
| 1 | `AttachmentRef` 有界引用 | 显示名 / 类型 / 内容 sha256 / 源文件路径 / 快照路径 / 是否临时物化 / 大小；纯逻辑模块，不碰 Qt |
| 2 | 内容指纹 | 分块流式 sha256（内存恒定 1MiB），超过 20MiB 只算前 20MiB 并把总大小混进指纹 |
| 3 | 判定 | `OK_ORIGINAL` / `CHANGED` / `MISSING` / `UNVERIFIABLE` 四选一 + 带文件名的中文原因；纯函数，不写盘不弹窗 |
| 4 | 发送落账本 | 每会话一份 `attachments/<session_id>.json`，复用 `turn_journal._supplement_write` 的 tmp+replace 原子写；剪贴板图额外留一份自己的快照 |
| 5 | 重试闸门 | 全部 `OK_ORIGINAL` → 用**原文件**重发同一件事并提示「沿用原附件」；任一异常 → **一个请求都不发**，持续可见地说清哪个附件、为什么 |
| 6 | 纯文字轮不变 | 没有附件记录时连账本文件都不建，走今天那条路径 |

**红线 / 不变量**：

- `ChatMessage` 形状一个字段都没加（附件元数据走独立存储）。
- 严禁静默使用变化后的内容：`CHANGED` / `UNVERIFIABLE` 一律拒绝重发。
- 记账失败**不阻断**对话，但必须有**持续可见**（不自动消失）的提示。
- 纯文字轮重试与今天逐字节一致（连账本文件都不存在）。
- 附件记录按会话隔离：别的会话 / 无属主的孤儿记录一律不认。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/assistant/attachment_ref.py`（新增） | +349 / −0 | 引用合同本体：`AttachmentRef`（含 `verifiable` / `retry_path` / dict 往返）、`classify`、`digest_of`、`make_ref`、`resolve`、`ResolveResult`。**纯逻辑、无 Qt 依赖**：只读磁盘算指纹，不弹窗/不写盘/不联网/不开线程。旧形状 `{name, path}` 兼容读成 `legacy=True` + `digest=""`，绝不补算一个"当前指纹"把它洗白。 |
| `pet/assistant/attachment_store.py`（新增） | +405 / −0 | 每会话一份的附件账本：`AttachmentLedger.record / lookup / latest_for / turns`、`ledger_path / attachments_dir / snapshots_root`。写入**复用** `turn_journal._supplement_write`（不新造第二套写盘）；剪贴板图的"这是我们自己的临时文件吗 + 20MiB 预算"判定**复用** `turn_journal._copy_attachment`。有界：最多 16 轮、按文件大小再截一次、淘汰轮次的快照一起收（只动我们自己目录下、不是链接的子目录）。损坏文件**不覆盖**。 |
| `pet/assistant/panel.py` | +161 / −10 | ① 接线：`_send_text` 在 `prepare_turn` 之后、清空托盘之前把当轮附件落账本（记账失败只报不拦）；② `retry_last_turn` 加附件闸门（`_retry_attachment_turn` / `_retry_with_original_attachments` / `_record_turn_attachments`）；③ 提示分两种：`_flash_attachment_notice` 仍是 5 秒，新增 `_show_attachment_problem` **持续可见**，`_clear_attachment_notice` 不再清问题提示，`_load_session` 换会话时撤掉上一条会话的提示；④ `_send_text` 返回 bool（「重试」据此不再谎报发出去了）。 |

`panel.py` 的净增删用「把本轮新增内容反向替换回去重建施工前的文件 + `--no-index` 对比」
得到（本工作树施工前就是脏的，`git diff --numstat` 里那 1763/110 的绝大部分不是本轮）：

```
$ git diff --numstat -- pet/assistant/panel.py
1763    110     pet/assistant/panel.py          # 含施工前未提交改动，不是本轮

$ git diff --no-index --numstat <本轮前重建>/panel.py pet/assistant/panel.py
161     10      .../panel.py => pet/assistant/panel.py
```

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_assistant_attachment_ref.py`（新增） | +422 / −0 | 31 条：`classify` 与附件托盘口径不漂、指纹稳定/看得出内容变化/算不出来给空串、分块流式、超上限的 partial 策略（含其**代价**）、dict 往返无损、旧形状兼容、`resolve` 四种结论、`resolve` 不写盘（前后目录快照逐项相同）、账本有界/淘汰收快照/写失败不收别人的快照/收快照不出自己目录/损坏不覆盖、账本路径按会话隔离。 |
| `tests/test_assistant_attachment_retry.py`（新增） | +489 / −0 | 17 条面板用例（装配复用 `tests/test_assistant_panel.py::_FakeService`，不跑线程、不联网）：落账本、剪贴板图快照、重试沿用原附件（请求正文一字不差）、按钮点击链、源文件被删 / 内容改了 / 快照被清扫 / 旧格式无指纹 / 账本损坏 → 拒发且提示持续可见、纯文字轮与今天一致且不建账本、记账写盘失败仍发送但有提示、孤儿记录与跨会话不串台、输入区还挂着附件时拒绝猜、换会话清提示、两种提示的消失纪律。 |

### 未改动（避免评审误以为漏了）

- `pet/chat/models.py`：`ChatMessage` 形状**一个字段都没加**（硬约束）。
- `pet/app.py`、`pet/overlay_shell.py`、`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`：
  骨架行预算文件，**零改动**（`test_c_line_structural_line_budgets` 仍绿）。
- `pet/assistant/turn_journal.py`：只被**复用**（`_supplement_write` / `_copy_attachment` /
  `journal_dir` / 三个上限常量），一行未改。
- `pet/chat/attachments.py`、`pet/chat/attachment_tray.py`：只被复用（`is_clipboard_cache_file`、
  扩展名表、托盘校验/取材），一行未改。

## 三、实现要点

1. **为什么指纹而不是 mtime/size**：mtime 在同尺寸覆盖、保留时间戳的替换、跨文件系统
   复制下都会说谎；内容 sha256 是唯一"就是同一份"的直接证据。
2. **为什么有第四个结论 `UNVERIFIABLE`**：本功能之前落下的旧记录形状是 `{name, path}`，
   没有指纹。文件在也不能说"还是原来那份"——那正是静默换输入的入口。所以旧记录一律
   不可验证（重试侧按拒发处理），绝不补算一个当前指纹把它洗白。
3. **为什么按 `display_text` 找上一轮**：重试的入口是屏上最后一格用户气泡，它保存的
   就是 `display_text`；用它当键，纯文字轮永远匹配不到（于是走今天的老路径），而
   "这一轮发过附件"这件事不需要改消息形状就能对上。
4. **为什么快照复制只在剪贴板图上做**：剪贴板临时文件发完就按既有纪律收回
   （`clear_attachments` → `discard_clipboard_cache`），不复制就永远没法重试；普通
   文件只存引用，**不复制、也不扩大**用户原文件的生命周期。快照名保持原文件名，
   这样重试重新拼出的 `display_text` 与当初一字不差。
5. **为什么失败不拦发送**：记账是旁路。附件元数据写不进去不该让用户的这句话发不出去；
   但"重试时无法沿用原附件"必须当场说出来，所以用**持续可见**的问题提示，而不是 5 秒就
   消失的普通提示。
6. **有界**：16 轮 + 256KiB 单文件（复用 `MAX_SUPPLEMENT_FILE_BYTES`）+ 单轮快照 20MiB
   （复用 `MAX_SUPPLEMENT_ATTACHMENT_BYTES`）。淘汰轮次的快照在同一把锁里收掉，且只动
   我们自己目录下、不是链接的子目录；写失败时按**磁盘上仍然有效**的那批保留快照。

## 四、性能分析

环境：Windows 11 / CPython 3.13.7 / 16 逻辑核 / 温度无关的桌面机；文件都在
`%TEMP%`（与应用真实落点 `%LOCALAPPDATA%` 同为 AppData 卷），页缓存预热。

### 4.1 指纹 `digest_of`（分块 1MiB，单次，n=5 取 min/median/max）

| 文件大小 | min | median | max |
|---|---:|---:|---:|
| 1 KiB | 0.526 ms | 0.605 ms | 0.731 ms |
| 256 KiB | 0.613 ms | 0.646 ms | 0.764 ms |
| 1 MiB | 0.955 ms | 1.003 ms | 1.008 ms |
| 20 MiB | 16.239 ms | 17.263 ms | 18.320 ms |

20 MiB 随机内容的"首读即测"：16.372 / 19.786 / 25.270 ms。等价的 `hashlib.sha256(全量读)`
得到同一结果（有测试钉住），差别只在内存：分块版常驻 1MiB，不会把 20MiB 摆进内存。

### 4.2 真机发送路径上的新增成本（离屏面板 + 假 service，n=8）

`send_message()` 整体（含 `prepare_turn` / 会话落盘 / 气泡 / 派发，不含网络）：

| 场景 | median |
|---|---:|
| 纯文字轮（**不触发任何新代码**） | 40.65 ms |
| 有附件 | 62.30 ms |

其中本轮新增的 `AttachmentLedger.record()`（真实发送路径里测，包装计时）：

| 附件大小 | min | median | max |
|---|---:|---:|---:|
| 1 KiB | 3.39 ms | 13.42 ms | 14.67 ms |
| 128 KiB | 10.88 ms | 13.16 ms | 14.86 ms |
| 1 MiB | 13.01 ms | 14.26 ms | 16.60 ms |
| 10 MiB | 21.28 ms | 22.71 ms | 23.53 ms |

**这 ~11ms 的固定底噪不是算法成本**，是 Windows 上「`os.replace` 之后立刻读同一个文件」
的代价，本机实测 A/B：

| 场景 | min | median |
|---|---:|---:|
| 稳态读同一个 9KB 文件 | 0.101 ms | 0.109 ms |
| **`os.replace` 之后读**同一个 9KB 文件 | 5.860 ms | 7.334 ms |
| `os.replace` 之后 `stat` 同一路径 | 0.063 ms | 0.075 ms |

分项（1KB 附件，账本已有 16 条记录）：读账本 ≈ 8.7 ms（上面的 replace-then-read）、
`make_ref`（stat + sha256）0.66 ms、`_fit`（体积预检的 json.dumps）0.13 ms、
`_supplement_write`（tmp+write+replace）1.89 ms、`_prune_snapshots` 0.09 ms。

> 可以把「刚写完就读」换成内存缓存（stat 命中 0.075ms）把 11ms 砍掉，但缓存键只能靠
> `(size, mtime_ns)`：exFAT/FAT32 的时间戳粒度是 2 秒，同尺寸的两次写会撞键 → 静默丢
> 记录。为了一个用户根本感觉不到的一次性 11ms 换一个静默错误，不划算，所以**没做**
> （见「本轮没做的事」）。

### 4.3 重试闸门

每个附件一次 `resolve`（= 一次完整读 + sha256）：1 KiB 1.06 ms、1 MiB 1.76 ms、
10 MiB 10.04 ms。`retry_last_turn()` 全程（闸门 + 重挂附件 + 走同一条发送路径）：
1 KiB 79.2 ms、1 MiB 79.6 ms、10 MiB 128.5 ms——其中的大头是"再发一轮"本身。

### 4.4 系统调用 / 磁盘 / 线程

- **新增系统调用**：每轮带附件的发送多出「读账本 1 次 + 写 tmp 1 次 + `os.replace` 1 次
  + 读附件算指纹 N 次」；剪贴板图再多「复制 1 次（+可能一次改名）」。重试多「读附件
  N 次」。**没有**轮询、没有守护目录、没有后台扫描。
- **新增磁盘写**：每会话一个 ≤256KiB 的 JSON（原子替换），剪贴板图一份 20MiB 以内的
  副本；普通文件**零复制**。淘汰时删掉对应副本。
- **新增线程/定时器**：0。纯文字轮不增任何文件操作（`_record_turn_attachments` 第一行
  就 return）。
- **内存**：指纹分块 1MiB 缓冲，与文件大小无关；账本最多 16 条记录常驻解析（<10KB）。
- **稳态开销**：0 —— 没有常驻定时器/线程/监视器，成本只在「用户按下发送」与「用户按下
  重试」两个动作上各发生一次。

## 五、实机运行记录

本机真实环境（Windows 11 + CPython 3.13.7），`QT_QPA_PLATFORM=offscreen`，真实文件系统
（用 `tmp_path` 真建真删，不是 mock 的文件系统）；唯一 mock 的是"写盘失败"这一条
（`monkeypatch` 掉 `_supplement_write`），因为 Windows 上没法用 `chmod` 造出一个
"目录不可写"——同一场景在面板侧另有**真**文件系统反例（把本该是目录的路径占成普通
文件，`mkdir` 抛 `FileExistsError`）。

### 5.1 先红（实现之前）

第一段：两个模块还不存在，连收集都过不去。

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_attachment_ref.py tests/test_assistant_attachment_retry.py
ERROR collecting tests/test_assistant_attachment_ref.py
ImportError while importing test module 'D:\dsh-pet-wt-main\tests\test_assistant_attachment_ref.py'.
E   ImportError: cannot import name 'attachment_ref' from 'pet.assistant'
ERROR collecting tests/test_assistant_attachment_retry.py
E   ImportError: cannot import name 'attachment_ref' from 'pet.assistant'
!!!!!!!!!!!!!!!!!!! Interrupted: 2 errors during collection !!!!!!!!!!!!!!!!!!!
2 errors in 1.62s
```

第二段：两个模块写完（纯逻辑 + 账本），**面板还没接线**——这时是真正的行为红，不是
导入红：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_attachment_retry.py
FAILED tests/test_assistant_attachment_retry.py::test_a_turn_with_attachments_is_recorded_with_a_digest_and_a_source_path
FAILED tests/test_assistant_attachment_retry.py::test_a_clipboard_image_gets_a_snapshot_because_the_temp_file_is_reclaimed
FAILED tests/test_assistant_attachment_retry.py::test_retry_reuses_the_original_files_and_republishes_the_same_request
FAILED tests/test_assistant_attachment_retry.py::test_a_clipboard_image_retry_uses_the_snapshot_not_the_swept_temp_file
FAILED tests/test_assistant_attachment_retry.py::test_a_deleted_source_file_blocks_the_retry_and_names_it
FAILED tests/test_assistant_attachment_retry.py::test_a_changed_source_file_blocks_the_retry_and_never_sends_the_new_content
FAILED tests/test_assistant_attachment_retry.py::test_a_swept_snapshot_blocks_the_retry_of_a_pasted_image
FAILED tests/test_assistant_attachment_retry.py::test_a_legacy_record_without_a_digest_is_unverifiable_and_the_retry_is_refused
FAILED tests/test_assistant_attachment_retry.py::test_a_ledger_write_failure_still_sends_the_turn_but_says_so
FAILED tests/test_assistant_attachment_retry.py::test_a_corrupt_ledger_is_reported_instead_of_silently_dropping_the_attachments
FAILED tests/test_assistant_attachment_retry.py::test_another_session_cannot_borrow_this_sessions_attachments
FAILED tests/test_assistant_attachment_retry.py::test_the_retry_refuses_while_the_input_box_still_holds_attachments
FAILED tests/test_assistant_attachment_retry.py::test_the_retry_notice_is_cleared_when_the_user_switches_session
FAILED tests/test_assistant_attachment_retry.py::test_a_plain_notice_still_autohides_while_a_problem_notice_does_not
14 failed, 2 passed in 6.27s
```

（这 2 条"意外绿的"是 `test_a_plain_text_turn_retries_exactly_as_before_and_writes_no_ledger`
与 `test_an_orphan_record_with_a_foreign_owner_is_ignored`：它们断言的正是"什么都没发生"，
在接线之前天然成立——这正是它们存在的意义，接了线之后它们才有了约束力。）

### 5.2 后绿（实现之后，验收命令原文）

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_attachment_ref.py tests/test_assistant_attachment_retry.py \
    tests/test_assistant_attachments.py tests/test_assistant_panel.py
........................................................................ [ 38%]
........................................................................ [ 77%]
.........................................                                [100%]
185 passed in 38.54s
```

配套门：

```
$ python -m ruff check .            → All checks passed!
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/ -k assistant
  937 passed, 12609 deselected in 209.38s
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_guards.py tests/test_architecture.py \
    tests/test_assistant_turn_journal.py tests/test_chat_attachments.py \
    tests/test_assistant_attachments.py
  143 passed in 26.13s
```

### 5.3 用户场景逐条对照（反例 → 用例名）

| 反例 | 用例 | 观察到的行为 |
|---|---|---|
| 1 源文件被删除 | `test_a_deleted_source_file_blocks_the_retry_and_names_it` | `resolve` → `MISSING`；重试 `False`，`service.sent` 仍为 1；提示含「数据.csv」且持续可见 |
| 2 内容改了（同路径不同内容） | `test_a_changed_source_file_blocks_the_retry_and_never_sends_the_new_content` | `CHANGED`；一个请求都不发；断言新内容「不砍了，全给」**不在任何已发请求里** |
| 3 剪贴板图快照被清扫 | `test_a_swept_snapshot_blocks_the_retry_of_a_pasted_image` | 快照删掉后 → `MISSING`；提示含原图名；拒发 |
| 4 旧格式 `{name,path}` 无指纹 | `test_a_legacy_record_without_a_digest_is_unverifiable_and_the_retry_is_refused` | 读成 `legacy=True` / `digest=""` → `UNVERIFIABLE`；按不可验证拒发并提示 |
| 5 纯文字轮重试 | `test_a_plain_text_turn_retries_exactly_as_before_and_writes_no_ledger` | 仍重发同一句话；**账本文件不存在**（逐字节一致） |
| 6 元数据写盘失败 | `test_a_ledger_write_failure_still_sends_the_turn_but_says_so`（真文件系统反例）+ 账本侧 `test_a_failed_write_keeps_the_snapshots_of_the_records_still_on_disk` | 这一轮照常发出（`sent == 1`、消息里带附件名、托盘清空）；同时出现持续可见的提示 |
| 7 孤儿/跨会话引用 | `test_an_orphan_record_with_a_foreign_owner_is_ignored`、`test_another_session_cannot_borrow_this_sessions_attachments` | 属主不是本会话的记录一律不认；换会话后重试不带上一会话的附件 |

## 六、本轮没做的事

1. **「用当前文件重试」的显式确认交互**（B1a 明确允许不做）：`CHANGED` 时只拒绝并提示，
   没有给用户一个"我知道它变了，就用现在这份"的按钮。落点已留好（`resolve` 返回
   `CHANGED` + 路径），这一轮不做。
2. **本功能之前留下的旧轮次**（没有账本记录）重试仍是今天的行为——只重发文字，附件不会
   回来。这类轮次在账本里没有指纹，做不到"确认还是原来那份"；不会给出假的安全感，
   但也没有专门的提示说"这一轮发过附件我认不出来"（取决于是否要为此再加一次落盘改造）。
3. **账本"刚写完就读"的 11ms**：可以用 `(size, mtime_ns)` 内存缓存砍掉，但 exFAT/FAT32
   的 2 秒时间戳粒度会让它撞键，风险大于收益，未做（见 §4.2）。
4. **会话草稿（B1b）**：本轮不做。
5. **`docs/INDEX.md` 之外的登记面**：`D:/dsh-pet-src/.scratch/BACKLOG.md` 是项目权威
   待办清单（AGENTS.md §17），本轮改动的"没做的事"需要在那里登记——该文件在**另一个
   仓库**（`dsh-pet-src`），本轮未跨仓写入，留待主线归档时补。
6. **离屏限制**：全部面板用例都是 `QT_QPA_PLATFORM=offscreen`，没有真人点真窗口；
   「重试」按钮的点击链用 `QPushButton.click()` 走了真实的
   `retry_requested → retry_last_turn` 信号，但真实鼠标/缩放/多显示器未验。
