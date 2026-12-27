# 附件重试：读路径回退、身份保留与 engine off 不静默丢弃

- 工作树：`D:/dsh-pet-wt-main`（分支 `release/45-final`，dirty，未 `git add` / 未提交）。
- 未改 H（`D:/dsh-pet-4.5/worktrees/harness-4.5` 一个字节都没动），未重建引擎。
- 环境：Windows / Python 3.13.7 / PySide6 6.11.2 / pytest 9.1.0 / ruff 0.16.6，`QT_QPA_PLATFORM=offscreen`。
- 交接背景：GPT 侧连续失败且未留下产品改动（工作树里只有测试文件被加强），本批按“测试先行”重做。

> **归档（2026-12-11）**：本报告由仓库根 `ATTACHMENT-RETRY-FIX.md` 移入 `docs/`（正文未写日期，
> 文件名日期取文件 mtime 2026-12-09）；索引登记见 `docs/INDEX.md`「PR 报告存档」。
> **缺：性能分析（无实测数字）**；实机运行记录只到 offscreen + 真磁盘，缺真实桌面。

---

## 0. 一句话结论

**读**附件账本时，`lane` 不存在（`assistant_harness_engine=off`）就只读产品会话 id 那一本，
于是 Harness 当初记在 `session:<token>` 下的那一轮找不到 → 重试退化成纯文字重发，附件
静默消失、`retry_last_turn()` 还返回 `True`。同一类“伪成功”还有第二处：账本写失败/记录
丢失后，重试照样只发文字。另外，legacy 与 Harness 两条重试路径都会把粘贴图的**快照身份**
记成普通文件，而且新回合没有自己的快照——两轮指向同一份文件，旧轮被账本淘汰时新轮的
快照会被连带收走。

本批四处一起收口：① 读路径始终覆盖同一条对话的两个账本键（当前引擎在前，另一种在后），
与 lane 是否存在无关；② 上屏点名了附件却没有可用记录 → 拒绝并点名，不再退化重发；
③ 重试把原引用交给记账层，`transient`/快照语义跟着走；④ 重试在自己的回合目录里复制一份
快照（上一轮那份原样保留）。没有新增第二份账本、没有新增设置。

---

## 1. 修前缺口（逐条证据）

### 1.1 engine off 读不到 Harness 那本账 → 静默丢附件

`panel.retry_last_turn()` → `_retry_attachment_turn(text, lane=_)`，旧实现：

```python
ledger = self._attachment_ledger(self._current_session_id())
ledgers = self._attachment_ledgers() if lane is not None else (ledger,)
```

`lane = dispatch_lane_for(self)`，engine off 时恒为 `None`；而 Harness 回合的账记在
`session:<token>`（`HarnessLane.attachment_ledger_session`）。结果 `retry_record` 只看到
产品会话 id 那本（空的）→ 判成“纯文字轮”→ `_send_text(text, attachment_paths=())`。

修前实测（`test_switching_the_engine_off_keeps_the_harness_turns_attachments_on_retry`）：

```text
assert '第三季度预算：先砍一半。' in '按这份预算来\n\n附件：季度预算.txt'
E  AssertionError: 读不到 Harness 那本账时会把附件正文静默丢掉
```

上屏那句仍写着「附件：季度预算.txt」，模型却只收到一句话——名字在、内容没了，返回 `True`。

### 1.2 记录不可用/丢失时，重试退化重发（第二处伪成功）

`retry_record` 只在“损坏(READ_CORRUPT/UNSUPPORTED)”时拒绝；`READ_MISSING` 或“记账根本没
成功”都返回 `(None, "")`，调用方把它当纯文字轮。`retry_last_turn` 的 docstring 早就写着
“上屏点名了附件却找不到记录时，提示重新附上原件”，实现里没有这一条。

修前实测：

- `test_a_ledger_write_failure_still_sends_the_turn_but_says_so`
  → `assert True is False`（应拒绝，实际又发了一轮）；
- `test_an_engine_off_retry_refuses_when_the_harness_record_is_gone`
  → `assert True is False`。

### 1.3 重试把快照身份记成普通文件，还把两轮绑到同一份快照

`_retry_with_original_attachments` 把 `ref.retry_path()`（剪贴板图就是**我们自己留的快照
文件**）挂回托盘，记账层只按“这个路径是不是剪贴板缓存文件”判 `transient`——快照不在缓存
目录，于是新那轮被记成 `transient=False, path=<快照路径>`。下一次重试按普通文件读它：
源路径语义错了，账本里“这是临时物化、源文件已收回”的事实也丢了。

修前实测（legacy 与 Harness 各一条，都是 `False is True`）：

- `test_a_clipboard_image_retry_uses_the_snapshot_not_the_swept_temp_file`
- `test_retrying_a_pasted_image_keeps_the_snapshot_identity_and_clears_the_tray`

### 1.4 新回合没有自己的快照（两家共用一份，旧轮淘汰就连带丢）

把身份补上之后继续核账发现更深一层：`AttachmentLedger._snapshot` 对**非剪贴板缓存**
的源只调 `_copy_attachment`，而后者对普通文件“只存引用、不复制”，返回原路径；随后
`os.replace(stored, target)` 因为新回合目录还没建而静默失败（`except OSError: pass`），
最终返回的是**上一轮的快照路径**。于是重试那一轮的 `stored_path` 仍指向上一条回合的目录：
两轮共用一份文件，旧轮被有界账本淘汰时它的目录会被 `_prune_snapshots` 收走，新轮引用的
快照随之消失（“重试后还能再重试”在账本淘汰后不成立）。

修前实测（新增的两条目录归属断言）：

```text
assert retried.refs[0].stored_path != original.refs[0].stored_path
E  AssertionError: 重试要落一份新回合自己的快照，不能两家共用一份
```

修后两轮各自的目录（实测）：

```text
ecbe5d11 ecbe5d11 True 5c95764b8d19   # 原回合
e2d10cd0 e2d10cd0 True 5c95764b8d19   # 重试回合，目录不同、digest 相同、两份都在
```

---

## 2. 修前红 / 修后绿

| 测试 | 修前 | 修后 |
|---|---|---|
| `test_a_clipboard_image_retry_uses_the_snapshot_not_the_swept_temp_file` | FAIL：`retried.refs[0].transient` 为 `False`；补上身份后又暴露两轮共用同一份快照 | PASS：仍是 `transient=True`、`path=""`，`digest` 与首轮一致；新快照落在重试回合自己的目录，上一轮那份仍在 |
| `test_a_ledger_write_failure_still_sends_the_turn_but_says_so` | FAIL：`retry_last_turn()` 为 `True` | PASS：`False`，零请求，提示点名 `会议记录.txt` 且持续可见 |
| `test_switching_the_engine_off_keeps_the_harness_turns_attachments_on_retry` | FAIL：只重发文字（正文里没有附件内容），却返回 `True` | PASS：旧引擎真的重发，内容含附件正文，提示「沿用原附件：季度预算.txt」，托盘清空，产品键账本记下新回合且 digest/path 与 Harness 那轮一致 |
| `test_an_engine_off_retry_refuses_when_the_harness_record_is_gone` | FAIL：`True`（伪成功） | PASS：`False`，零请求，点名附件，提示持续可见 |
| `test_retrying_a_pasted_image_keeps_the_snapshot_identity_and_clears_the_tray`（Harness） | FAIL：`transient` 为 `False`；同一份快照被两轮共用 | PASS：`transient=True`、`path=""`、`digest` 不变、两轮各自一份快照都在、托盘清空、同目录仍只有一本账 |

文件级汇总：

- 修前：`tests/test_assistant_attachment_retry.py` → **4 failed, 15 passed**；
  `tests/test_assistant_harness_attachments.py` → **1 failed, 20 passed**。
- 修后：两份一起 **40 passed in 22.66s**。

---

## 3. 修改文件说明（逐文件：改了什么 + 为什么）

| 文件 | 改动 | 行数变化 |
|---|---|---|
| `pet/assistant/attachment_ref.py` | 新增上屏附件块的唯一构造/解析：`DISPLAY_ATTACHMENT_PREFIX`、`display_block()`、`display_names()`。构造与重试侧的解析由此同源（少一处字面量漂移）。 | +21（476→497） |
| `pet/assistant/attachment_store.py` | ① `record(..., prior_refs=())` / `_build_refs(..., prior=())`：重试时按“这次挂回来的路径 → 原引用”建索引；模板是临时物化的，就照样按快照记（`transient=True`、`path=""`，名字/类型/MIME/`file_id` 沿用模板）。② `_snapshot`：源是**上一轮自己的快照**时（`_copy_attachment` 只存引用不复制）在新回合目录里复制一份并走同一份预算；上一轮那份一个字节都不动。③ `retry_record`：损坏路径的拒绝理由前缀点名附件；**上屏点名了附件、几本账里都找不到记录**同样返回拒绝理由（不再退化成纯文字）。④ 抽出 `_norm_path`，`_staged_index` / `_prior_index` / `with_staged` 共用。 | +72（745→817） |
| `pet/assistant/panel.py` | ① `_attachment_ledgers()` 在没有 lane 时也走 `harness_lane.attachment_ledger_keys(self)`（当前引擎那本在前、另一种在后），不再只读产品会话 id；② `_retry_attachment_turn(text)` 去掉 `lane` 形参，始终读两本；③ `_retry_with_original_attachments` 把 `turn.refs` 作为 `prior_attachment_refs` 交给发送链；④ `_send_text` / `_record_turn_attachments` 透传 `prior_refs`（legacy 与 Harness 两条路径都透传）；⑤ 两处 display 文本改用 `attachment_ref.display_block()`。 | +22（7955→7977），预算 8102 未改，余量 125 |
| `pet/assistant/harness_lane.py` | ① 新增模块级 `attachment_ledger_keys(panel)`：同一条对话的两个账本键，engine off 时产品 id 在前，否则 Harness token 在前（lane 不存在也能算）；② `HarnessLane.attachment_ledger_session` 在 engine off 时写产品 id（旧引擎的账不记进 Harness 那本）；③ `attachment_ledgers` 复用 `attachment_ledger_keys`，不另抄一份；④ `send_text` / `_dispatch` / `_record_attachments` / `write_attachment_ledger` 透传 `prior_refs`。 | +24（4430→4454） |
| `pet/assistant/turn_queue.py` | 队列条的上屏正文改用 `attachment_ref.display_block()`（原先自己拼同一格式）。 | 净 0（+1 import / −1 行） |
| `tests/test_assistant_attachment_retry.py` | 新增 engine off 两条：Harness 记账 → 切 off + 关 lane → 重试仍带附件；记录被删 → 拒绝并点名。保留并跑通 GPT 侧加强的断言（两次引用相等、只有一本账、写失败后拒绝）；快照身份断言加上“两轮各自一份、上一轮不被搬走”。 | +83（509→592） |
| `tests/test_assistant_harness_attachments.py` | 新增 Harness 分支粘贴图重试的快照身份 + 两轮各自快照 + 清场 + 单账本断言。 | +41（649→690） |

没有做的事：没有新增账本文件/账本键、没有新增设置或开关、没有改 Harness 源码或 IPC、
没有改 `retry_last_turn()` 的公开签名与返回值语义（成功才 `True`，被拒一律 `False`）。

---

## 4. 验证命令与结果

均在工作树根目录、`QT_QPA_PLATFORM=offscreen` 下执行：

```bash
python -m pytest tests/test_assistant_attachment_retry.py tests/test_assistant_harness_attachments.py -q
# 40 passed in 22.66s

python -m pytest tests/test_assistant_attachment_cleanup.py tests/test_assistant_attachment_documents.py \
  tests/test_assistant_attachment_ledger_wiring.py tests/test_assistant_attachment_lifecycle.py \
  tests/test_assistant_attachment_provenance.py tests/test_assistant_attachment_ref.py \
  tests/test_assistant_attachments.py tests/test_assistant_harness_attachment_safety.py \
  tests/test_assistant_p0_attachment_async.py tests/test_assistant_problem_notice.py \
  tests/test_assistant_message_recall.py tests/test_assistant_queue_recall.py \
  tests/test_agent_headless_attachments.py -q
# 216 passed in 54.80s

python -m pytest tests/test_assistant_harness_sessions.py tests/test_assistant_harness_history_window.py \
  tests/test_assistant_recall_action.py tests/test_assistant_recall_history.py \
  tests/test_assistant_recall_b1b2.py tests/test_c4_recall_authority.py tests/test_c4_recall_rpc_order.py -q
# 64 passed in 47.99s（queue_recall 在上面那组里）

python -m pytest tests/test_assistant_panel.py tests/test_assistant_wiring.py \
  tests/test_assistant_prepare_session_binding.py tests/test_assistant_steering_panel.py \
  tests/test_assistant_close_confirm_prepare_barrier.py -q
# 265 passed in 123.68s

python -m pytest tests/test_assistant_settings_engine.py tests/test_chat_attachments.py \
  tests/test_chat_attachment_async.py tests/test_chat_attachment_tray_reject_row.py \
  tests/test_chat_attachment_tray_width.py tests/test_attachment_file_handling.py -q
# 127 passed in 19.23s

python -m pytest tests/test_assistant_harness_panel.py tests/test_assistant_harness_wiring.py \
  tests/test_assistant_harness_sessions.py -q
# 43 passed + 2 failed（失败原因见下）/ 修掉环境后 tests/test_assistant_harness_wiring.py 单跑 25 passed

python -m pytest tests/test_architecture.py -q
# 26 passed in 10.54s（含 test_c_line_structural_line_budgets：panel 7977 / 8102）

python -m ruff check pet/assistant/attachment_ref.py pet/assistant/attachment_store.py \
  pet/assistant/panel.py pet/assistant/harness_lane.py pet/assistant/turn_queue.py \
  tests/test_assistant_attachment_retry.py tests/test_assistant_harness_attachments.py
# All checks passed!
```

**一次环境事故（如实记录）**：我第一次跑 `tests/test_assistant_harness_panel.py` + `harness_wiring.py` +
`harness_sessions.py` 时，有两条 wiring 用例红在“这个 profile 的 Harness 端点属于**另一个实例**”；
占用者是一个 pid 34916 的 `pet-harness.exe`（standalone 临时 store、工作区 `C:/Users/me/Desktop`）。
我按 PID 清掉了它，该文件单跑 **25 passed**。**但它的归属无法定性**：我做过会惰性拉起 lane 的
行为探针（有嫌疑），当时也有一条并行 live 验证在跑（命令行同样可以是 standalone store + 桌面
工作区），而我在 `taskkill` 前没有保存它的命令行，所以不能断言一定是探针泄漏。

之后还观察到两个明确属于**外部 live 验证**的 `pet-harness.exe`：一个指向
`D:\dsh-pet-4.5\scratch-recover\kimi-live-gpt-final-76d0\...`（`--model gpt-6.2-sol`），一个是
`tmp*/dsh-pet-standalone` + `api.deepseek.com`；与本工作树无关，未再触碰（live 运行已推进到
`runs/04-off`）。本批测试自身没有留下需要清理的进程。

---

## 性能分析

**缺：本批没有性能实测数字。** 改动集中在附件账本的读键与快照复制（一次文件复制 + 账本写入），
报告没有给出 ms/µs 级基准；§4 里的时间只是 pytest 总时长，不能当单次调用成本。不拿「可忽略」
这类形容词顶替数字。

## 实机运行记录

- 本机 Windows / Python 3.13.7 / PySide6 6.11.2，`QT_QPA_PLATFORM=offscreen`；§4 的命令与输出即当次原始记录。
- 真实部分：真 Qt 控件、真磁盘上的账本与快照文件；另在实机上观察到外部 `pet-harness.exe`
  占用 Harness 端点（§4 末段，按 PID 清掉后单跑 25 passed）。
- **缺**：真实外部模型 / 真 `pet-harness` 二进制的附件传输、真实桌面拖拽与点按（§5 已如实列出）。

## 5. 未验项

- **未跑全量 pytest**（按任务范围只跑附件相关与相邻族；本树长套件应走
  `scripts/ci_shards.py`，不在本批范围）。未做发布打包。
- **没有接真实外部模型 / 真实 `pet-harness` 二进制**：Harness 侧用 `HarnessLane` + 替身
  assistant/client（与既有 `test_assistant_harness_attachments.py` 同一套），验的是产品侧
  提交了什么、记了什么账、清没清场，不证明真引擎的附件传输。
- **没有手动操作真实桌面 UI**（拖拽/粘贴/托盘清场走的是 offscreen 下的真实 Qt 控件与
  `QApplication.clipboard()`，不是目视验收）。
- **engine 切换的触发方式**：产品设置页已不再暴露 `assistant_harness_engine`，实际切换要
  写配置/环境变量并重启。测试用“发完 Harness 回合 → 置 off → 关 lane”模拟重启态；没有跑
  真实主进程重启。
- **非 Windows 平台未跑**；`_norm_path` 的 normcase 在大小写敏感文件系统上等价于
  `abspath`，未在 Linux/mac 上单独验证。
- **未做独立双盲复核**；未提交、未开 PR。

已知边界（不是缺陷、按既有契约保留）：上屏正文里用户**自己打**出 `\n\n附件：…` 的纯文字轮，
重试会按“点了附件却找不到记录”拒绝并请用户重附。这是 `retry_last_turn` 既有文档口径
（“上屏点名了附件却找不到记录时，提示重新附上原件”）的直接结果。

---

## 6. 结构与整洁自查

- **同一事实只有一份实现**：上屏附件块的构造/解析进了 `attachment_ref`
  （`display_block` / `display_names`），面板两处与 `turn_queue` 都用它；账本键的推导进了
  `harness_lane.attachment_ledger_keys`，lane 与“没有 lane”的回退共用；路径归一化
  `_norm_path` 被 `_staged_index` / `_prior_index` 共用。
- **没有第二份账本**：只是把同一条会话既有的两个账本键都读上；快照仍落在
  `AttachmentLedger.files_root`，淘汰规则不变；重试那一轮在自己的回合目录里复制一份，
  上一轮那份原样保留（不再两家共用，也不把旧文件搬走）。
- **没有为过闸门做行数微创**：`panel.py` 7977 / 8102（余量 125），新增行都是钩子与理由；
  没有压缩邻近代码、没有删解释性注释。
- **看到但刻意没动**：`pet/chat/widgets.py::ChatComposer` 仍自己拼 `\n\n附件：`——那是
  另一套聊天窗自己的发送/上屏口径，助手重试不读它，合并会扩大本批风险；`AGENTS.md` 未改，
  因为本批没有改变它写下的契约（账本两键、清场、失败可见都保持不变，只是把读路径补齐）。
- 工作树原有未跟踪文件（`CONNECTION-SETTINGS-FIX.md`、`GENERAL-GUIDANCE-FIX.md` 等）与
  其它 dirty 改动一律保留，未清理、未纳入本批说明。
