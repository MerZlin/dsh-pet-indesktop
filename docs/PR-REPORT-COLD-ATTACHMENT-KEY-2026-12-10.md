# 冷开附件重试的账本键归属修复（COLD-ATTACHMENT-KEY-FIX）

日期：2026-12-10
仓库：`D:/dsh-pet-wt-main`（分支 `release/45-final`，脏工作树）
改动范围：`pet/assistant/harness_lane.py` 一处函数 + 一处文档串，**+8 行 / −0 行**。
未改 Harness（`pet-harness` 二进制与 `harness-4.5` 工作树一字未动），未提交，未 `git add`。

> **归档（2026-12-11）**：本报告由仓库根 `COLD-ATTACHMENT-KEY-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。**缺：性能分析（无实测数字）**；
> 实机运行记录只到 offscreen + 真 `pet-harness.exe`，缺真实桌面。

## 1. 结论

`HarnessLane.attachment_ledgers()` 原先只用 `attachment_ledger_keys(panel)`——即**拿面板当前的产品会话 id
反推** `session:<sha256(product)[:24]>`。冷开之后面板当前的产品会话 id 可能是一条**新草稿**，
而这条会话真正记账用的 Harness id（store 里那条会话的 id，由 `open_session` 绑到 `lane.session_id`）
是另一个值，于是"读"指向一本**从不存在的账"，冷开后的重试读不到自己发过的附件。

修复：真正记账的那个键（`attachment_ledger_session()`）作**首选**，`attachment_ledger_keys(panel)`
的两种推导降级为**兼容回退**，按出现顺序去重。分支归属没有放松：锚点仍是
`(profile_id, backend_id, session_id, branch_id, turn_id)` 五元组，`lookup_harness` 仍要求整枚锚点相等；
既没有伪造附件，也没有读别的会话（三个键全部由**本面板自己**的会话 id 派生）。

## 2. 修改文件说明

| 文件 | 改动 | 为什么 |
|---|---|---|
| `pet/assistant/harness_lane.py` | `HarnessLane.attachment_ledgers()`：`keys = attachment_ledger_keys(self.panel)` → `keys = (self.attachment_ledger_session(), *attachment_ledger_keys(self.panel))`，取键时 `dict.fromkeys(keys) if key` 去重并丢弃空键；文档串重写为「真正记账的那本在前」 | 读侧必须与写侧同键。写侧用的是 `attachment_ledger_session()`，冷开时它等于 store 会话 id，不等于产品 id 的散列 |
| 同上 | `attachment_ledger_keys()` 文档串：说明这条推导是**兼容键**，有 lane 时首选键由 lane 给 | 原文档串写着「两者都由同一条产品会话 id 派生」，在这次缺陷之后已经不成立，留着就是一句会骗人的注释 |

`git diff --numstat` 对整文件不适用（`harness_lane.py` 相对 HEAD 还是未提交的新文件，整份 +784/−261）；
本批自身的净变化是 **+8 行**（`wc -l` 4454 → 4462），两个 hunk：一段 6 行文档串 → 8 行，
一段 11 行的函数 → 17 行。没有新增/删除文件（报告本身除外）。

## 3. 根因（机器证据，非推断）

探针脚本（`%TEMP%/probe_cold_key.py`，只读：打印键、账本路径、`exists()`、`retry_last_turn()`）
按 `test_cold_attachment_retry_uses_parent_event_not_editor_text` 的同一流程跑两遍面板。**修前**输出：

```
PASS1 product session id: c589313f256c4c7499e01c1490a5dc2e
PASS1 identity.session_id: session:9dd450b7884de0360219a9ac
PASS1 attachment_ledger_session(): session:9dd450b7884de0360219a9ac
PASS1 attachment_ledger_keys(panel): ('session:9dd450b7884de0360219a9ac', 'c589313f...')
PASS1 ledger path: ...\attachments\session~9dd450b7884de0360219a9ac.json
PASS1 ledger exists: True
   key c589313f256c4c7499e01c1490a5dc2e -> ...\attachments\c589313f....json  False
PASS2 product session id: 0a7ca2611d474a3e81887b42631f2921      <-- 冷开面板是另一条产品会话（新草稿）
PASS2 lane.session_id: session:9dd450b7884de0360219a9ac
PASS2 attachment_ledger_session(): session:9dd450b7884de0360219a9ac   <-- 真正记账的键
PASS2 attachment_ledger_keys(panel): ('session:fbb01a5307040aa49731c5b3', '0a7ca261...')  <-- 两本都不存在
PASS2 lane.attachment_ledgers() paths: [session~fbb01a....json, 0a7ca261....json]
PASS2 wrote ledger still there: True
PASS2 retry_last_turn(): False
```

即：附件账本确实写在 `session~9dd4....json`（`PASS1 ledger exists: True`），而冷开面板的读侧去查
`session~fbb0....json` 与 `0a7ca....json`——两个文件都不存在。`retry_last_turn()` 于是走
`prepare_history_retry` 的拒绝分支（「附件账本缺少可核对的回合归属」/「原回合的附件状态不明确」）返回 `False`。

**修后同一条探针**：

```
PASS2 attachment_ledger_session(): session:7d13fcb0e7e7244e8970e9bd
PASS2 lane.attachment_ledgers() paths: [session~7d13fcb0....json, session~b7bb0fab....json, 37ab6b1a....json]
PASS2 wrote ledger still there: True
PASS2 retry_last_turn(): True
PASS2 state_text(): 正在等模型
```

首选那本正是写侧那本；两个兼容键仍排在后面（它们此刻不存在，`lookup` 读成 `READ_MISSING`
而不是损坏，所以既不会被当成"读不懂"，也不会被当成"这轮没有附件"）。

## 4. 修前红（`qt offscreen`，真 `pet-harness.exe`）

```
cd /d/dsh-pet-wt-main
QT_QPA_PLATFORM=offscreen PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/test_harness_digest_delivery.py -q
```

```
FAILED tests/test_harness_digest_delivery.py::test_cold_attachment_retry_uses_parent_event_not_editor_text
FAILED tests/test_harness_digest_delivery.py::test_cold_retry_selects_attachments_of_anchored_turn[None]
FAILED tests/test_harness_digest_delivery.py::test_cold_retry_selects_attachments_of_anchored_turn[different.txt]
FAILED tests/test_harness_digest_delivery.py::test_cold_retry_selects_attachments_of_anchored_turn[same.txt]
FAILED tests/test_harness_digest_delivery.py::test_cold_plain_retry_never_sends_the_next_draft_attachment
FAILED tests/test_harness_digest_delivery.py::test_cold_history_retry_asks_the_authority_for_the_exact_event
6 failed, 32 passed in 90.58s (0:01:30)
```

恰好 6 条，与任务描述一致。三条**反向**用例（`test_cold_retry_refuses_unbound_legacy_attachment`、
`test_cold_retry_without_provenance_does_not_turn_attachment_into_plain_text`、
`test_cold_retry_attachment_evidence_failures_are_unknown[write-failure|evicted|corrupt]`）
修前就是绿的——它们断言的是「拒绝」，键错也照样拒绝，所以它们**不是**这 6 条里的成员，
也说明本条缺陷不会被它们发现。

## 5. 修后绿

```
QT_QPA_PLATFORM=offscreen PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/test_harness_digest_delivery.py -q
38 passed in 50.85s
```

同文件 38 条全绿：原来 6 红转绿，原来 32 绿保持绿（含上面三条反向用例——拒绝路径没有被这次修复放松）。

**附件全族**（16 个 `tests/test_*attach*.py`，含 `test_assistant_harness_attachments.py`、
`test_assistant_attachment_retry.py`、`test_assistant_attachment_ledger_wiring.py`、
`test_assistant_attachment_provenance.py`、`test_assistant_attachment_lifecycle.py`、
`test_assistant_p0_attachment_async.py`、`test_chat_attachments.py` 等）：

```
QT_QPA_PLATFORM=offscreen PYTHONDONTWRITEBYTECODE=1 python -m pytest $(ls tests/test_*attach*.py) -q
335 passed, 66 warnings in 131.81s (0:02:11)
```

**冷历史权威点读**（单点复跑，确认不是被同文件其它用例带绿）：

```
pytest "tests/test_harness_digest_delivery.py::test_cold_history_retry_asks_the_authority_for_the_exact_event" -q
1 passed in 6.24s
```

**ruff**：

```
python -m ruff check pet/ tests/      # 1649 个文件，ruff 0.16.6
All checks passed!
```

时间戳备注：本树是**共享脏工作树**，验证期间另有他人/别批在写文档与两个测试文件
（`GATE-INFRA-FIX.md`、`tests/test_harness_projection.py`、`tests/test_harness_lane_send_text_callers.py`，
mtime 06:45–06:53）。`pet/` 下在这段时间里只有 `pet/assistant/harness_lane.py` 一个文件被动过，就是我这一处。

## 6. 性能分析

**缺：本批没有性能实测数字。** 改动只有一次元组拼接 + 去重（`dict.fromkeys(keys)`），报告没有
ms/µs 级测量；§4/§5 的时间只是 pytest 总时长。不拿「可忽略」顶替数字。

## 7. 实机运行记录

- **真引擎**：`QT_QPA_PLATFORM=offscreen` 下跑真 `pet-harness.exe` 子进程，修前 **6 failed / 32 passed**、
  修后 **38 passed**（§4/§5 原始输出）。
- **真实文件**：真实 store 会话、真实附件账本与快照文件；测试辅助目录在临时根下。
- **缺**：真实桌面窗口、真实用户数据目录下「关掉助手再打开、点重试」这一步（§6 第 1 条），
  以及跨分支 / 引擎交替的实测（§6 第 3、4 条）。

## 8. 未验项（明确未确认，不是"大概没问题"）

1. **没有在真实桌面跑过**。全部证据是 `QT_QPA_PLATFORM=offscreen` + 真 `pet-harness.exe` 子进程；
   真实窗口、真实用户数据目录下「关掉助手再打开、点重试」这一步没有实机记录。
2. **触发条件本身没有修**：冷开面板会拿到一条**新的**产品会话 id（探针里的 `0a7ca…`），
   而第一条会话已经存过盘——`store.latest()` 为什么没有把它交回给新面板，我没有查、也没有改
   （不在本任务范围）。修复只保证"即使产品 id 变了，读侧仍按真正记账的键去找"。产品里
   "重启后打开助手"是否同样落到新草稿，未实测。
3. **跨分支**没有专门用例：分支归属只由既有三条覆盖（`[same.txt]`/`[different.txt]` 证明选中的是
   锚点那一轮的附件、`test_cold_retry_refuses_unbound_legacy_attachment` 证明锚点缺失时拒绝），
   不同 `branch_id` 的冷开重试没有单独断言。
4. **引擎交替（`engine=off` ↔ Harness）**的旧键回退只有既有测试覆盖，没有新增离线/在线往返的实测；
   本次改动在该档下退化为原来的键序（`attachment_ledger_session()` 在 `ENGINE_OFF` 返回产品 id，
   与 `attachment_ledger_keys` 的第一项相同，去重后不新增任何键）。
5. **没有跑全量 pytest**，也没有跑 `scripts/ci_shards.py`。按仓库纪律，本次是单点键归属修复、
   没有改共享模型/配置迁移/生命周期/平台分派，受影响面由 `test_harness_digest_delivery.py` 全文件
   + 附件全族覆盖；全量留给推送前的门禁。
6. `tests/test_architecture.py` 的行预算门没有单跑：`harness_lane.py` 不在预算表里，`panel.py`
   本次未改（`wc -l` 7977，预算 8102）。

## 9. 整洁度自检

- 清了什么：`attachment_ledgers()` 里"两个键都由同一条产品 id 派生"这条已不成立的断言，
  连同 `attachment_ledger_keys()` 文档串里同一句，一起改成现在的实际语义（散列键 = 兼容键，
  真正记账的键由 lane 给）。
- 合并了什么重复：键的推导仍只有 `attachment_ledger_keys` 一处；新增代码只是**拼接 + 去重**，
  没有第二份 `session_token` 调用，也没有把 `harness_session_id()` 的逻辑抄进来。
- 刻意留下没动的：`panel._attachment_ledgers()` 的**无 lane** 分支仍走 `attachment_ledger_keys`
  （没有 lane 就没有 store 会话 id，只能按产品 id 推）；`retry_turn()` 的单本账读法（与写侧同键，
  本来就自洽）；`discard_session_aliases` 的双键清理（另一个职责，本批不碰）。
- 没做的事（按纪律不该做）：没有为了过行预算去压缩邻近代码（本次改动也不涉及行预算文件）。
