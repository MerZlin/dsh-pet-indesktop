# 肥鱼助手 B1b：输入文字 / 附件 / 光标按会话保存与恢复

**基线**：`f999d77a` + 已在工作树上的 B1a（`attachment_ref.py` / `attachment_store.py` / `panel.py` 的附件账本与重试语义）。本片不提交，只落代码、测试与本文。
**范围**：切会话 / 新建会话 / 关窗 / 隐藏 / 延迟释放 / 发送失败这六个时机存草稿，载入会话时把草稿填回输入区；附件恢复逐个过 B1a 的 `resolve`，恢复不了的丢弃并持续可见地说清。
**测试**：新增 2 个文件共 37 条（20 条纯逻辑 + 17 条面板级），全部 offscreen、不联网、不开线程；验收命令 227 passed（详见 §三）。

---

## 一、修改文件说明

### 1.1 逐文件

| 文件 | 增删 | 改了什么 + 为什么 |
|---|---:|---|
| `pet/assistant/draft_store.py`（**新增**） | +385 / −0 | 草稿存储本体，**纯逻辑、无 Qt 依赖**：`DraftStore(config, session_id, character_id=…)` + `draft_path` / `drafts_dir`；`read()` → `DraftRead(state, draft, reason)`，`write(text, cursor_pos=, refs=)` → `DraftWrite(ok, code, reason, saved, truncated, notes)`，`clear()`。落盘形状 `{version, session_id, text, cursor_pos, attachments, updated_at, truncated}`，`attachments` 直接复用 B1a 的 `AttachmentRef.to_dict()/from_dict()`（指纹口径不漂）。写盘**复用** `turn_journal._supplement_write`（同一条 tmp + `os.replace`），路径校验**复用** `turn_journal.journal_dir`（命名空间 / 会话 id 形状 / config 目录三重门），不新造第二套。读不懂返回 `READ_CORRUPT`/`READ_UNSUPPORTED` + 一句人话，**绝不当空草稿**；写入前把坏文件留底成 `<session_id>.corrupt`（不是静默覆盖）。有界：正文 `MAX_DRAFT_TEXT_BYTES`（128 KiB UTF-8）、附件 `MAX_DRAFT_ATTACHMENTS`（32）、整份文件 `MAX_DRAFT_FILE_BYTES`（= `MAX_SUPPLEMENT_FILE_BYTES` 256 KiB），超了按**原文前缀**截断并把"只保存了前 N 字"写进 `notes`。 |
| `pet/assistant/panel.py` | **本轮净 +267**（4066 → 4333 行）| 面板接线：`_draft_store` / `_composer_state` / `_stash_draft` / `_restore_draft` / `_detach_composer` / `_report_leftover_draft_problem` / `_show_draft_problem` / `_set_composer_cursor`；六个保存时机逐条落点见 §1.3。为什么要动 `hideEvent` / `_finalize_release`：草稿必须跟着"窗口还在但不显示了"和"窗口马上要被删"这两种状态走，否则用户的字只活在内存里。 |
| `tests/test_assistant_draft_store.py`（**新增**） | +317 / −0 | 20 条纯逻辑用例：路径按会话隔离、往返无损（含 `AttachmentRef` 逐字段）、缺失 ≠ 空草稿、只读不建目录、损坏报出来且不覆盖、坏文件被替换前留底、属主不是本会话的草稿不认、未知版本不认、空输入=删文件、清空幂等、不可写目录给原因不抛、写盘异常不逃出去、写盘走 `_supplement_write`（同一条原子写 + 无 `.tmp` 残留）、超长按前缀截断且 `truncated` 可见、光标夹进正文、文件上限留足余量、没有配置目录时禁用。 |
| `tests/test_assistant_session_draft.py`（**新增**） | +512 / −0 | 17 条面板级用例，装配复用 `tests/test_assistant_panel.py::_FakeService`（不跑线程、不联网）：十条必测反例逐条对应（见 §三 表），另加"没有草稿的会话给空输入区""附件没变就照常挂回""打字期间零写盘""粘贴的图也是草稿""新建会话不继承上一条的字""忙时隐藏也存草稿""太长被截断的草稿重开时要说清"。 |

### 1.2 没做的事（约束自查）

- `pet/chat/models.py` 的 `ChatMessage` **一个字段都没加**（草稿完全活在 `drafts/<session_id>.json` 里）；
- `pet/app.py` / `pet/overlay_shell.py` / `pet/chat/widgets.py` / `pet/modern_settings_dialog.py` **零改动**（骨架行预算）；
- **零新定时器、零新线程、零轮询**：`draft_store.py` 只有 `json` / `os` / `dataclasses` / `pathlib` / `datetime`；面板侧没有任何 `QTimer`/`QThread` 新增（`grep -n "QTimer\|Thread" pet/assistant/draft_store.py` 无命中，`panel.py` 新增段落也没有）；
- 现有测试**一条断言都没改**（`tests/test_assistant_attachment_ref.py` / `..._retry.py` / `..._panel.py` / `..._close_reopen.py` 逐字节未动，全绿）。

### 1.3 六个保存时机：逐条落点（这是本片最容易漏的地方）

| # | 时机 | 落点（函数 → 调用位置） | 为什么是这个时机 |
|---|---|---|---|
| 1 | 切走之前的当前会话 | `panel.py::select_session` 第 2 行（在 `self.session = session` **之前**）| `_stash_draft()` 认的是 `self.session`；换过之后写进去的就是下一条会话了。放在 `store.load()` 之后、赋值之前：load 失败直接 return，不该白写一次盘。 |
| 2 | 新建会话之前的当前会话 | `panel.py::new_session` 第 2 行（同样在换 `self.session` 之前）| 新建 = 另一次"切走"。用户点「新对话」时那半句话必须留在旧会话名下，而不是被新会话覆盖。 |
| 3 | 载入**之后**恢复目标会话 | `panel.py::_load_session` 末尾（`_scroll_to_bottom()` 之后）| 必须晚于同函数开头的 `_reset_attachment_notice()`（上一条会话的提示要撤掉，恢复附件失败的提示不能被它撤掉），也晚于所有"按会话重读读数"。`_load_session` 是 `select_session` / `new_session` / `__init__` 三条路的共同出口，所以"关窗再开"也走这里。 |
| 4 | 面板隐藏 | `panel.py::hideEvent`（总入口，任何 hide 都经过）+ `panel.py::_hide_while_busy`（忙时关窗显式调用一次）| 隐藏是"用户把手从键盘上拿开"的信号；窗口随后可能被延迟释放，那时输入区就没了。两个点都存，靠 `_draft_sig` 去重（隐藏后紧跟销毁时只写一次）。 |
| 5 | 延迟释放 / 关窗销毁 | `panel.py::_finalize_release`（`live_panels.unregister` 之后、`_release_service_links` 之前）| `_release_now`（lifecycle 里真正 `deleteLater` 的那一步）与面板自己的 `_release()` 都收敛到这一个函数，是"销毁已提交、输入区再没有第二次机会"的唯一一点。`done()` / `closeEvent()` / 自绘关闭按钮三条手势因此都被覆盖。 |
| 6 | 发送失败（草稿必须还在）| `panel.py::_send_text` 的 5 个失败出口：附件校验被拒、`记住：`本地指令、附件取材失败、回合装配失败、派发失败 | 每个出口都调一次 `_stash_draft()`。派发失败那条路还会把正文**和光标**一起还回输入区（`composer_cursor` 在 `_dispatch_turn` 之前取），所以草稿记录的是用户真正看到的那一份。 |
| 6' | 发送成功（该会话草稿被清）| `panel.py::_send_text` 成功出口 + `panel.py::_offer_steering`（插话成功）| 成功时输入区已被 `_prepare_composer` / 插话路径清空 → 写一份空草稿 = 清掉本会话草稿。**不写成 `_clear_draft()`**：重试路径 `clear_input=False`，输入区可能还留着用户自己的字，那份字仍然是草稿（`_clear_draft` 会把它误删）。 |
| 附带 | 删除会话 | `panel.py::delete_session`（`DraftStore(...).clear()`）| 会话没了草稿也不该留：否则同名会话（id 复用 / 手工拷贝）会把别人的字填回输入区。删除当前会话时先 `_detach_composer()` 再切，避免"切会话的保存时机"给一条已删会话重建草稿文件。 |

### 1.4 恢复语义（`_restore_draft`）

1. `READ_DISABLED`（没有可用助手目录）→ **不碰输入区**（与改动前一致），保存侧会如实报"草稿没能保存"；
2. `READ_MISSING` → 清空输入区（**不许**把上一条会话的字带过来），无提示；
3. `READ_CORRUPT` / `READ_UNSUPPORTED` → 清空输入区 + **持续可见**提示"草稿读不出来：<原因>"，原文件保留（不覆盖）；
4. `READ_OK` → `setPlainText(text)` + `_set_composer_cursor(cursor_pos)`（`setPlainText` 会把光标打回行首，必须单独补），然后逐个 `attachment_ref.resolve(ref)`：`OK_ORIGINAL` 挂回托盘，`CHANGED`/`MISSING`/`UNVERIFIABLE` **丢弃**并把每个原因行拼成一条持续可见提示。文字与附件互不牵连：附件全丢也照常恢复文字。
5. 换会话时的清场用 `_detach_composer()`：只摘芯片、**不回收**粘贴的临时文件（刚存下的那份草稿还引用着它们）；发送成功那条路仍然走 `attachments.clear_attachments()`（那份草稿已作废，该收就收）。
6. `_draft_problem`：草稿**没存下来**的原因跨会话成立（"这台机器现在存不了草稿"不是哪条会话的事实），所以 `_restore_draft` 结尾在当前没有别的提示时把它补出来——否则刚丢的那半句话连提示都没有，等于静默。

---

## 二、性能分析

**环境**：Windows 11 / CPython 3.13 / `QT_QPA_PLATFORM=offscreen` / 真 `AssistantPanel` + `_FakeService`（不跑线程、不联网）。每组取中位数（1 KiB 文本 50 次、64 KiB 文本 20 次），附件是 3 个 ~1 KiB 的文本文件。

### 2.1 保存 / 恢复（面板真实通路，含 `make_ref` 算指纹）

| 正文 | 附件 | 保存中位 | 保存均值 | 保存最大 | 恢复中位 | 恢复均值 | 恢复最大 | 去重命中（同一内容重复到点）|
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 KiB | 0 | **1.85 ms** | 2.04 ms | 4.67 ms | **0.51 ms** | 0.70 ms | 7.93 ms | 0.006 ms |
| 1 KiB | 3 | **4.71 ms** | 5.00 ms | 7.61 ms | **10.08 ms** | 10.70 ms | 20.44 ms | 0.006 ms |
| 64 KiB | 0 | **2.53 ms** | 2.67 ms | 4.07 ms | **9.51 ms** | 10.11 ms | 21.95 ms | 0.112 ms |
| 64 KiB | 3 | **4.84 ms** | 5.26 ms | 7.14 ms | **19.54 ms** | 20.50 ms | 36.84 ms | 0.112 ms |

（同机复跑两轮的偏差约 ±20%，上表是最终代码那一轮；判据是量级，不是第三位小数。）

命令：`python /tmp/draftbench/bench.py`（脚本内容见本节末"复现"）。

### 2.2 这些毫秒花在哪（分项实测，同一台机）

| 分项 | 1 KiB | 64 KiB |
|---|---:|---:|
| `json.dumps` + `encode` | 0.007 ms | 0.128 ms |
| `open` + `write` + `flush`（临时文件） | 0.432 ms | 0.627 ms |
| `os.replace` | ~0.69 ms | ~0.68 ms |
| `DraftStore.write` 全程 | 2.74 ms → **1.1 ms**（见下） | 15.87 ms → **1.4 ms**（见下） |
| `DraftStore.read`（稳态 / 刚 `replace` 完） | 0.19 ms | 0.34 ms / **~9 ms** |
| `make_ref` × 3（1 KiB 文本附件） | 1.84 ms | — |
| `resolve` × 3（全部 `OK_ORIGINAL`） | 1.83 ms | — |
| `set_input_text(64 KiB)`（Qt 重新排版） | — | **11.60 ms** |
| `add_attachments` × 3（校验 + 芯片重建） | **8.33 ms** | — |

**一处实测出来的浪费，已修**：首版每次 `write` 都为了"要不要给坏文件留底"把**刚 `os.replace` 完的同一个文件重读一遍**，Windows 上 64 KiB 要 ~14 ms（`cProfile` 里 `_preserve_corrupt → _read_file → open` 占了 20 次写盘 331 ms 中的 280 ms）。改成记 `(size, mtime_ns)` 签名：盘上就是自己刚写出的那一份时直接跳过。`DraftStore.write` 因此 **15.87 → ~1.4 ms（−91%）**，面板保存 64 KiB+3 附件 **18.68 → 4.84–5.68 ms**。签名只在**同一会话复用的同一个 `DraftStore` 对象**里有效（`panel._draft_store` 按会话缓存对象），换会话就换对象，签名不会串到别人的文件上。

**恢复侧的成本结构**（64 KiB + 3 附件 19.54 ms 的拆解）：Qt `setPlainText` 重新排版 ≈ 11.6 ms、既有附件托盘重建芯片 ≈ 8.3 ms、`resolve` × 3 ≈ 1.8 ms、读草稿 ≈ 0.34 ms（刚写完那次 ~9 ms 是 Windows"替换后立刻读同一文件"的固定成本，B1a 报告里记为 ~11 ms，同一现象）。也就是说**只剩一条 Qt/托盘的既有成本**，草稿通道本身是毫秒级零头。

### 2.3 稳态开销：打字期间是不是零磁盘写

- **零**。`_stash_draft` 只在上面六个时机被调用，没有 `textChanged` 钩子、没有定时器、没有轮询。实测：打字 200 个字 + 200 次光标移动期间 `turn_journal._supplement_write` 调用次数 = **0**；之后一次显式保存 = **1**。
- 同一份内容重复到点（隐藏紧跟销毁、`done()` 与 `closeEvent()` 连着来）由 `_draft_sig = (session_id, text, cursor_pos, 附件路径)` 去重，命中成本 **0.006–0.109 ms**（一次元组比较 + 一次 `session_id` 读）。
- 新增系统调用：每次真实保存 1 次 `stat`（签名）+ 1 次 `mkdir(exist_ok=True)` + 1 次 `open/write/flush` + 1 次 `os.replace`；不写时 0 次。**没有**新增网络、线程、数据库、常驻内存结构（`_draft_sig` 是一个元组，`_draft_store_cache` 与 `_draft_problem` 各一个引用/字符串）。

### 2.4 触发频率

一次会话切换 1 次保存（旧）+ 1 次恢复（新）；一次关窗 1–2 次保存（`hideEvent` + `_finalize_release`，去重后 1 次写盘）；一次发送 0–1 次保存（成功时写空=删文件，也走 `unlink` 一条系统调用）。用户连续打字 10 分钟 = **0 次磁盘操作**。

**复现**（脚本放在仓库外，不污染工作树）：

```python
# 关键片段：关掉去重量完整通路
panel.set_input_text(body); panel.add_attachments([str(p) for p in files])
panel._draft_sig = None; t0 = time.perf_counter(); panel._stash_draft(); print((time.perf_counter()-t0)*1000)
panel._draft_sig = None; t0 = time.perf_counter(); panel._restore_draft(); print((time.perf_counter()-t0)*1000)
```

---

## 三、实机运行记录

全部在本机真跑（Windows 11，非 CI），`QT_QPA_PLATFORM=offscreen`，不联网。

### 3.1 先红阶段（一）：模块不存在

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_draft_store.py tests/test_assistant_session_draft.py
...
tests\test_assistant_draft_store.py:30: in <module>
    from pet.assistant import draft_store as draft_mod  # noqa: E402
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   ImportError: cannot import name 'draft_store' from 'pet.assistant' (D:\dsh-pet-wt-main\pet\assistant\__init__.py)
...
ERROR tests/test_assistant_draft_store.py
ERROR tests/test_assistant_session_draft.py
!!!!!!!!!!!!!!!!!!! Interrupted: 2 errors during collection !!!!!!!!!!!!!!!!!!!
2 errors in 1.70s
```

### 3.2 先红阶段（二）：存储写完了、面板还没接线（真断言失败）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_session_draft.py
12 failed, 2 passed in 7.55s
FAILED tests/test_assistant_session_draft.py::test_a_half_written_draft_comes_back_with_its_cursor_after_a_round_trip
FAILED tests/test_assistant_session_draft.py::test_two_sessions_keep_their_own_text_and_never_borrow_each_other
FAILED tests/test_assistant_session_draft.py::test_switching_to_a_session_without_a_draft_gives_an_empty_composer
FAILED tests/test_assistant_session_draft.py::test_a_deleted_attachment_is_dropped_on_restore_and_the_text_still_comes_back
FAILED tests/test_assistant_session_draft.py::test_a_changed_attachment_is_dropped_on_restore_and_the_new_content_is_never_used
FAILED tests/test_assistant_session_draft.py::test_a_failed_send_keeps_the_draft
FAILED tests/test_assistant_session_draft.py::test_a_successful_send_clears_the_draft_of_that_session
FAILED tests/test_assistant_session_draft.py::test_a_draft_write_failure_does_not_block_typing_or_sending
FAILED tests/test_assistant_session_draft.py::test_a_corrupt_draft_is_reported_and_the_panel_keeps_working
FAILED tests/test_assistant_session_draft.py::test_closing_and_reopening_the_window_restores_the_draft
FAILED tests/test_assistant_session_draft.py::test_hiding_a_busy_panel_keeps_the_draft_on_disk
FAILED tests/test_assistant_session_draft.py::test_new_session_takes_the_previous_composer_away
```

其中两条原文（正是"用户的字凭空消失"与"跨会话串字"）：

```
    def test_new_session_takes_the_previous_composer_away(tmp_path):
        ...
>       assert panel.input_text() == "", "新会话的输入区不许继承上一条会话的字"
E       AssertionError: 新会话的输入区不许继承上一条会话的字
E       assert '新建之前打的' == ''
```

```
        panel.select_session(second)
        assert panel.input_text() == "", "切到乙之后，甲的字不许还留在输入区"
E       AssertionError: 切到乙之后，甲的字不许还留在输入区
E       assert '甲会话打了一半' == ''
```

> 说明：先红阶段有 2 条**当时就通过**——`test_a_still_matching_attachment_comes_back_attached` 与
> `test_an_unsent_draft_never_reaches_the_session_or_the_memory_extraction`。前者在旧代码里靠"什么都不清空"侥幸成立，
> 后者是因为旧代码根本不存草稿（自然也不会进消息）。它们的价值是**防止改过头**（不许清得太狠、不许把草稿写进会话/记忆），
> 不是红证据——这一点如实记在这里。

### 3.3 绿阶段：验收命令与输出原文

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_draft_store.py tests/test_assistant_session_draft.py \
    tests/test_assistant_attachment_ref.py tests/test_assistant_attachment_retry.py \
    tests/test_assistant_panel.py tests/test_assistant_close_reopen.py
........................................................................ [ 31%]
........................................................................ [ 63%]
........................................................................ [ 95%]
..........                                                               [100%]
227 passed in 80.66s (0:01:20)
```

（同一条命令在本机空闲时复跑过一轮是 55.75s；上表贴的是最后那次——两次之间只删了一个没人调用的方法，耗时差异来自机器负载，不是代码。227 = 这两片之前那四个文件原有的 190 + 本片新增 37；B1a 未被破坏：`test_assistant_attachment_ref.py` + `test_assistant_attachment_retry.py` 仍是那 190 里的一部分，单跑 48 passed。）

### 3.4 必须覆盖的十条反例 → 用例名

| # | 反例 | 用例 |
|---|---|---|
| 1 | A 打一半字 → 切 B → 切回 A：字与光标都在 | `test_a_half_written_draft_comes_back_with_its_cursor_after_a_round_trip` |
| 2 | A 打「甲」、B 打「乙」来回切：互不串 | `test_two_sessions_keep_their_own_text_and_never_borrow_each_other`（+ `test_switching_to_a_session_without_a_draft_gives_an_empty_composer`、`test_new_session_takes_the_previous_composer_away`）|
| 3 | 草稿里的附件源文件被删 → 丢弃 + 持续提示，文字仍恢复 | `test_a_deleted_attachment_is_dropped_on_restore_and_the_text_still_comes_back` |
| 4 | 附件内容被改 → 同上，不静默用新内容 | `test_a_changed_attachment_is_dropped_on_restore_and_the_new_content_is_never_used` |
| 5 | 发送失败 → 草稿还在 | `test_a_failed_send_keeps_the_draft` |
| 6 | 发送成功 → 该会话草稿被清 | `test_a_successful_send_clears_the_draft_of_that_session` |
| 7 | 草稿写失败（不可写目录）→ 打字与发送不受影响 + 可见提示 | `test_a_draft_write_failure_does_not_block_typing_or_sending` |
| 8 | 损坏的草稿文件 → 报出来，不当空草稿覆盖 | `test_a_corrupt_draft_is_reported_and_the_panel_keeps_working`（存储侧 `test_a_corrupt_draft_is_backed_up_before_it_is_replaced`）|
| 9 | 未发草稿不进 `session.messages`、不进记忆提炼输入 | `test_an_unsent_draft_never_reaches_the_session_or_the_memory_extraction` |
| 10 | 关窗再开 → 草稿恢复 | `test_closing_and_reopening_the_window_restores_the_draft` |

附加（本片自己发现的真实风险）：

| 风险 | 用例 |
|---|---|
| 打字期间偷偷写盘（定时器/轮询回潮） | `test_typing_and_moving_the_cursor_never_touches_the_disk` |
| 换会话把粘贴的临时文件收回 → 图凭空没了 | `test_a_pasted_image_draft_survives_a_session_switch` |
| 忙时关窗只隐藏后又被延迟释放 → 草稿丢了 | `test_hiding_a_busy_panel_keeps_the_draft_on_disk` |
| 附件没变却被当成"恢复不了"清掉 | `test_a_still_matching_attachment_comes_back_attached` |
| 太长被截断的草稿，重开时只看到半份却没人说 | `test_a_truncated_draft_says_so_when_it_comes_back` |

### 3.5 回归面

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_architecture.py \
    tests/test_feature_gate_guards.py tests/test_module_manifest.py
227 passed in 11.78s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <助手族其余 29 个文件>
649 passed in 81.69s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <助手族其余 29 个文件 + 四个门禁文件>
1219 passed in 222.49s (0:03:42)     # 两个 pytest 进程同时在跑，耗时不代表单跑

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_architecture.py \
    tests/test_pr_report_discipline.py
364 passed in 12.89s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_pr_report_discipline.py
343 passed in 4.30s

$ python -m ruff check pet/assistant/draft_store.py pet/assistant/panel.py \
    tests/test_assistant_draft_store.py tests/test_assistant_session_draft.py
All checks passed!
```

四个骨架行预算文件（`app.py` / `overlay_shell.py` / `chat/widgets.py` / `modern_settings_dialog.py`）**零改动**，`test_c_line_structural_line_budgets` 全绿。

---

## 四、本轮没做的事（如实列）

1. **粘贴图片的草稿只按临时文件引用，不复制快照**。粘贴的图会在附件托盘那里留一个 `%TEMP%` 下的 `paste-*.png`；换会话时我们**不回收**它（否则草稿里的图切回来就"没了"），但它最终会被附件链既有的按年龄懒清扫收走——那时草稿里的这个附件就变成 `MISSING`，恢复时丢弃 + 提示。要彻底解决得给草稿复制快照（每个最多 20 MiB），本片按"草稿是还没发的输入、源文件此刻就在原地"的理由没做。
2. **恢复时会重读一次刚写过的文件**。切走再切回同一个会话（A→B→A）时，A 的草稿刚被写过，恢复侧那一次读在 Windows 上要吃 ~9 ms（64 KiB）固定成本。要省掉它得在 `DraftStore` 里缓存"最近一次读到的草稿对象"，本片没做（1 KiB 的常见草稿是 0.19 ms，不值这个复杂度）。
3. **`_restore_draft` 会把附件整块摘下再重挂**。切换 A→B→A 时即使两个会话挂的是同一批文件，也会重建一次芯片（≈2.8 ms/个）。没有做"差量复用"，因为跨会话复用托盘内容正是"串会话"的入口。
4. **草稿没有历史/多份**。每个会话只有一份（最后一次写的那份），不保留"昨天那份草稿"。文件互斥靠 `os.replace`，不做版本链。
5. **`delete_session` 之外没有草稿 GC**。会话文件被外部手段（同步工具、手工删除）删掉时，它的 `drafts/<id>.json` 会留成孤儿（几 KB）。没有做启动期清扫——清扫需要枚举全部会话文件，属于"启动路径新增磁盘遍历"，本片不碰。
6. **没有落到 `docs/PR-REPORT-*` 之外的验收脚本**。性能数字用的脚本跑在仓库外的临时目录（`/tmp/draftbench/`），没有入库存成 `tools/`（本片不含性能回归门）。
7. **真机 GUI 手感未验**：全程 `offscreen`。切会话时光标闪烁、恢复瞬间输入框高度的视觉跳动没有肉眼确认（有 `_sync_composer_height` 的既有路径，理论上 `setPlainText` 会触发，但没有截图证据）。
8. **未做跨进程并发验证**：两个助手实例（不同实例后缀）各写各的目录，理论上互不相干；没有写这条测试。
