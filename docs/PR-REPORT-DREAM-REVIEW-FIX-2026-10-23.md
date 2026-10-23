# 记忆「dream 整理」双路审查打回项修复（2026-10-23）

> **基线**：`afa7aa24`（`feat/memory-dream`，dream 设置组依赖显隐）
> **分支**：`feat/memory-dream`　**日期**：2026-10-23
> **范围**：9 个文件（实现 3、测试 4、文档 2）
> **关联**：`.scratch/memory-v2/SPEC-v2c-dream.md`（v9）、
> `.scratch/memory-v2/review_impl_probes.py`（第一轮探针，10 failed / 5 passed → 15 passed）、
> `.scratch/memory-v2/review_fix_adversarial_ops.py`（第二轮对抗探针，8 failed / 13 passed → 21 passed）

## 一、核心特性

双路审查对 dream 实现提了 12 条（3 高危 / 8 中危 / 1 低）。第一轮修完后**复核又打回
4 项**（2 高 / 2 中，同一天修完，逐条见 §9）：其中 2 项正是第一轮自评"已修"但没修透的
（`verify_semantic` 的合并资格、`record_decision` 的 GC 输入）。用户可见的变化：

- 候选合并的「合并」按钮**不再能删掉已经改过内容的记忆**：展示时的 `a_digest/b_digest`
  随动作进锁，两段校验各核一次；存储层还独立复核成员同层 / `user` 层禁合并 /
  winner 合法性（表二 M2/M4/M13/M15/M23/M24），第二轮再补上成员 ID 唯一与
  `origin` 对应的文本关系（§9-3）。「合并」入口与批量「执行」走**同一道在飞门控**。
- `record_decision` 的读 → 幂等判断 → GC → 写全部进同一把锁（含跨进程锁），
  两个进程/实例各点一次裁决不再互相覆盖；GC 所依据的 `entries` 也在锁内重读
  （第二轮修掉"锁外旧快照误删并发裁决"，§9-1）。
- fact 的活跃时间改成 `max(last_hit_at, updated_at, created_at)`（原来是"取第一个可解析
  值"），「昨天刚被召回、创建于 130 天前」的事实不再被误封。
- fact 的软封存有了两条恢复路径：自动提炼的**逐字重申**（§11.2）与「记忆」页签的
  「恢复」按钮（旧实现只认 topic）。
- 只有候选（没有 merge/archive）的库也能手动整理：预览后「执行」可用，落 state 窗口
  并推进轮换账本。
- 手动入口在执行时**重查在飞门控**，并与自动 run 共用**进程级单飞槽**。
- 「整理」页签的候选列表按当前盘面再校验：点过「忽略」的行立刻消失，被改过的候选
  不能点。
- 第一段全拒绝的 run **零写**（不再顺手建 `.dream/` 写一行审计）。
- 连续失败真的会累计并触发退避（`tick()` 不再丢弃 run 结果）。
- 轮换账本缺失 / 内容不合法（含非 UTF-8 字节）时**按空账本提交**，不会永远不推进。
- 覆盖文案的条数取常量（50，不是写死的 40）；清空失败按 `last_clear_detail` 如实说。

**红线 / 不变量**：① `source == "manual"` 的条目永不成为 loser、永不因超期被封存；
② 一次 run 只有一次 `memory.json` 写；③ state / 账本 / 裁决的写都在同一把跨进程锁内；
④ 展示、提交、记账共用**同一个**候选判据（否则会出现"记了轮次但用户没看到"）。

## 二、修改文件说明

`git diff --numstat`（基线 `afa7aa24` → 工作树）：

```
  1   0  docs/INDEX.md                       （PR 报告存档登记一行）
 91  23  pet/chat/ai_settings_page.py
137  21  pet/chat/memory.py
231  41  pet/chat/memory_dream.py
 30   0  tests/test_chat_memory.py
 15   3  tests/test_memory_dream.py
193   0  tests/test_memory_dream_store.py
157   0  tests/test_memory_dream_ui.py
```

新增文件（未入库，证据脚本）：`.scratch/memory-v2/bench_review_fixes.py`；
新增文档：`docs/PR-REPORT-DREAM-REVIEW-FIX-2026-10-23.md`（本文件）。

### 实现

| 文件 | 改了什么 + 为什么 |
|---|---|
| `pet/chat/memory_dream.py` | ① `_entry_time(...)` 四处全换成 `_last_activity`（`entry_ref` / `fact_should_archive` / `build_plan` 的 `age_days` / `verify_external` 的 ArchiveOp 活动校验）——原写法取"第一个可解析时间戳"，把 `last_hit_at` 永远排在 `updated_at` 前面，R2 的反例（昨天召回、130 天前创建）会被误封。② `MergeOp` 加 `hint_digests`（展示期 `(id, digest)`）：UI 构造的合并必须绑定"用户看到的那两行"。③ 新增 `verify_hint_binding`，`verify_external` 与 `verify_semantic` 都调它。④ `verify_semantic` 补合并资格（**第一轮只补了一半，第二轮补齐，见 §9-3**）：第一轮补成员同层（M24）、`user` 层禁合并（M23）、自动合并只允许 fact/topic（M12/M16）、`pick_winner(members) == op.winner`（M2/M4/M13/M15）；第二轮补**成员 ID 唯一**（同一 id 既当 winner 又当 loser）、**自动合并同归档态**、**`origin` 对应的文本关系**（`verify_origin_relation`：`exact` = 同 `text_key` + 同归档态，`user_confirmed` = 仍是一条 `should_hint_pair` 合格的候选对）——`user_confirmed` 的合并由 UI 构造，存储层不能假设计划来自 `build_plan`。⑤ 新增 `hint_from_row` / `hint_current`（S2 四条 + §7.4 资格），展示、提交、记账三处共用。⑥ 进程级单飞槽 `begin_run` / `end_run` / `run_in_progress`；`DreamScheduler._running` 实例字段删除，`tick()` 用全局槽并用 run 结果填 `last_reason`/返回值。⑦ `FAILURE_REASONS` + `_count_failure`：`apply_manual` / `run_once` 的所有出口都按结果记失败。⑧ `DreamState.last_failure_at`（`parse_state` 同解析）与 `should_run` 的退避参照点改成 `max(last_scan_at, last_failure_at)`——只失败过、从没成功过的库否则永远等不到参照点。⑨ `PERMANENT_REASONS` 增 `text_changed`（展示期绑定失配＝这一对不会再以同一 key 出现）。 |
| `pet/chat/memory.py` | ① `record_decision`：读裁决 / 幂等判断 / GC / 写全部移进 `self._lock` + `QLockFile`；新增 `_read_decision_rows_strict()`（锁内绕开 mtime+size 缓存：同秒同尺寸改写缓存分辨不出来，读旧了整份写回就是覆盖别人的裁决）。`entries` 快照**第一轮仍在锁外读，第二轮改了**：当时这里写的"旧快照只会少删、不会误删"**不成立**——快照读不到"别的实例在这两步之间刚加的条目"，它的裁决行会被当 `id_gone` 删掉（§9-1）。现改为锁内重读 `entries`，两份快照取并集（`_gc_entries_union`，锁内那份是权威）。② `apply_ops`：自动来源对**已归档 fact 的逐字重申**清 `archived` 族并刷 `updated_at`（§11.2；只认逐字相等，`last_hit_at` 不写——它的唯一含义是真实召回）。③ `_commit_rotation`：`missing_or_invalid` 显式构造 `HintRotation(round=0, shown={})` 再提交（round 从 1 起）；`_read_rotation_strict` 增 `ValueError` 分支（`UnicodeDecodeError ⊂ ValueError`）——非 UTF-8 字节属于"读到字节但内容不合法"，落进 `unreadable` 会让坏账本永远留在盘上、轮次永远不推进。④ `apply_dream` 出口①删掉审计写：`_append_audit` 会 `mkdir` `.dream/`，一次什么都没做的 run 不该建出带记忆摘要的旁路目录（§9.1-3 / §10.2-S0 同源）。⑤ `_validated_suggestions` 改用 `hint_current`；新增公开 `current_suggestions(rows, entries=None, decisions=None)` 供 UI 用同一判据渲染。⑥ 新增 `record_dream_failure`（只 bump `failures` + 记 `last_failure_at/reason/run_id`，保留其余字段；`memory.json` 不存在时不写——存在性探针第二轮移进锁内，见 §9-4）。 |
| `pet/chat/ai_settings_page.py` | ① `_reload_dream`：冲突现算、候选校验、已封存计数、`by_id` 共用**一次** `load_raw()` 快照；候选列表走 `current_suggestions`（点过忽略/被改过的行不再渲染）。② `_preview_dream`：`not plan.is_empty() or bool(plan.hints)` —— 只有候选时「执行」也可用。③ `_execute_dream`：执行前重查 `manual_gate`（在飞 → 明确提示且零写）；`inflight_dream` 与"只有候选"两种结果各有自己的文案。④ `_merge_hint`：先按当前盘面校验候选行（`hint_current`），再把展示期 digest 塞进 `MergeOp.hint_digests`；失败文案区分"内容变了"与其它原因。⑤ `_entry_row`：`archived = is_archived(entry, now)`（fact 的软封存也有「恢复」按钮，且不再显示改层下拉）。⑥ `_restore_entry` 走 `set_archived(id, False)`（对所有层生效）。⑦ `_coverage_text` 用 `PAIRWISE_SCAN_PER_LAYER`（50）而非写死 40。⑧ `_clear_all` 失败按 `last_clear_detail` 报原因，并补 `_reload_dream()`。 |

### 测试

| 文件 | 覆盖 |
|---|---|
| `tests/test_memory_dream_store.py`（+193） | B36 展示期绑定（旧 `expect` 重建也挡不住）+ 合并资格六个方向；B37 两实例并发裁决不丢行；B38 出口①零写（`.dream/` 不存在）；B39 失败累计 3 次 → `backoff` → 成功清零；B40 非 UTF-8 账本按空账本提交 + 空窗口也写 `{round:1, shown:{}}`；B41 不合格候选既不进 `suggestions` 也不进账本。 |
| `tests/test_memory_dream_ui.py`（+157） | 只有候选时预览 → 执行可用并落 state 窗口；执行前重查在飞门控（零写）；忽略后行立刻消失；展示后改内容/改层 → 合并被拒且零写；fact 封存行有「恢复」；覆盖文案取常量 50；清空失败报 `last_clear_detail`。 |
| `tests/test_memory_dream.py`（+15 −3） | A27 增加"`last_hit_at` 200 天前 + `updated_at` 今天 → 不封存"；A21 的封存样本补 `created_at`（旧样本只把两个时间戳写旧，按 spec 的 max 口径根本不算过期——它编码的正是被修掉的缺陷）。 |
| `tests/test_chat_memory.py`（+30） | §11.2 fact 精确重申复活；逐字不等不复活；归档 topic 仍只 +hits。 |

### 未改动（有意）

- `pet/chat/memory_recall.py`：`_last_activity` 本来就是正确口径（`max`），只是 dream 侧没用它。
- `test_memory_dream_schedule.py`：`test_c12_single_flight` 的语义（后到 tick 返回 `inflight_dream`）在改成进程级槽后仍然成立，零改动即绿。

## 三、实现要点

1. **展示期绑定 = 内容而不是计划对象**。旧的 UI 在点击时重读正文生成 `expect`，所以第一段指纹永远对得上——"过期候选"因此不可见。`MergeOp.hint_digests` 把用户看到那一刻的 `text_digest` 带进锁内，第一段（外部变化）与第二段（语义前提）各核一次。它比的是内容身份，不是 §9.2 禁止的"字段指纹"（后者禁的是拿 `hits`/`updated_at` 这类会被前序动作合法改写的字段当 skip 理由）。
2. **存储层不信任计划来源**。`build_plan` 的矩阵已经排掉了交叉动作，但 `origin="user_confirmed"` 的动作是 UI 构造的（§9.2 明写），所以第二段独立复核资格；`pick_winner` 仍是 winner 的唯一裁决源。**这一条第一轮只做到一半**（同层 / user 层 / 层资格 / winner），成员 ID 唯一、`origin` 对应的文本关系、自动合并同归档态都漏了——第二轮补齐（§9-3）。
3. **候选判据只有一份**（`hint_current` = `hint_status` 四条 + `should_hint_pair` 资格）。展示（UI）、提交（`_validated_suggestions`）、记账（`_commit_rotation` 的 keys）三处共用，因此"写进 state 的行"与"记进账本的 key"恒为同一组（§10.2-S4 ①）。
4. **单飞必须是进程级**。调度器、设置进程里的对话框、命令行入口各自 `new ChatMemory`，实例字段挡不住"后台在跑 + 用户又点执行"；那会两次事务并发读改写同一份记忆（锁只能串行写入，第二次的快照/撤销前提已经过期）。
5. **退避要有参照点**。失败路径不写 state（spec 的零写要求），所以"连续失败"的参照点不能只看 `last_scan_at`——新增 `last_failure_at` 让只失败过的库也能退避。

## 四、性能分析

**方法（可复现）**：`python .scratch/memory-v2/bench_review_fixes.py`（每个口径各再跑一遍），
专项拆分用同一脚本里的 `hint_status` / `hint_current` / `_append_audit_safe` 计时。
环境：Windows 11 / Python 3.13.7 / CPython，样本目录 = 系统临时目录（真 fsync，非 mock）。

| 指标 | 实测（中位 / p95） | 归属 |
|---|---|---|
| `hint_current` × 10 对（提交期窗口） | 0.84 / 1.07 ms | 新增（每轮 run ≤20 对 ⇒ ≈1.7 ms） |
| `current_suggestions` × 10 行（展示期） | 0.86 / 1.07 ms | 新增（每次页签刷新一次） |
| `hint_status` × 10 对（旧判据，对照） | 0.40 / 0.51 ms | 既有 |
| ⇒ 新增资格复核（`should_hint_pair`） | **+0.46 ms / 10 对 ≈ 46 µs/对** | 新增 |
| `record_decision`（100 行既有裁决，不 GC） | 26.7 / 29.3 ms | 用户点击路径（一次点击一次） |
| `record_decision`（500 行，触发档 A/D） | 23.4 / 31.5 ms | 同上 |
| `load_decision_rows`（命中缓存，对照） | 0.07 / 0.36 ms | 既有 |
| `_read_decision_rows_strict`（锁内重读） | **1.51 / 1.77 ms** | 新增（成本 = 0.09 MB JSON 解析） |
| `apply_dream` 出口①（第一段全拒绝） | 5.67 / 7.19 ms，`.dream/` 不存在 | 既有路径，**少了一次审计写** |
| 被删掉的那行 abort 审计（对照） | 9.72 / 11.33 ms | 移除（出口①零写） |
| `record_dream_failure`（一次） | 8.08 / 14.31 ms | 新增（只在失败的 run 触发） |
| `run_once`（只有 10 对候选，含 state+账本两次 fsync） | 29.6 / 38.6 ms | 既有路径 |

**结论（逐条回答）**：

1. **稳态开销**：对话注入路径**零变化**（本次没碰 `memory_payload` / `recall`）；
   `record_decision` 的锁内重读 +1.4 ms，而这条路径本身 ~25 ms（原子写 + fsync + 审计），
   增幅 ≈ 5%，且是"用户点一次按钮"的频率。
2. **新增路径的绝对成本与触发频率**：候选资格复核 46 µs/对，窗口上限 20 对 ⇒ 每轮 run
   ≈0.9 ms（对照 `run_once` 整体 29.6 ms = 3%）；UI 每次刷新页签 ≈0.9 ms（人眼不可见）。
   失败计数只在失败 run 触发（8 ms）。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**零新线程、零网络**；磁盘写**减少**一处
   （出口①不再 append 审计、不再 mkdir `.dream/`）；`record_decision` 多一次
   `dream-decisions.json` 读（≤0.09 MB，1.5 ms）。`record_dream_failure` 在失败 run 上
   多一次 state 读改写。
4. **内存 / 缓存**：无新增常驻结构（`hint_current` / `hint_from_row` 都是纯函数）；
   state 体积不变（本次未改 `suggestions` 字段集），账本体积不变。

## 五、实机运行记录

本机 Windows 11 + Python 3.13.7，全部命令在 `D:\dsh-pet-wt-dream`（分支 `feat/memory-dream`）执行。

- **审查探针（根因现场复现 → 修完转绿）**
  `python -m pytest .scratch/memory-v2/review_impl_probes.py -q`
  修前（HEAD `afa7aa24`）：`10 failed, 5 passed`，例如
  `test_stale_ui_hint_cannot_merge_changed_text` → `changed entry lost; remaining=[{... layer: 'fact', 'merged_from': ['b']}]`
  （旧候选把已改内容的那条删掉了）；`test_external_noop_does_not_create_sidecars` →
  `.dream` 目录被建出来。
  修后：`15 passed in 1.37s`。
- **聚焦回归**
  `python -m pytest tests/test_memory_dream.py tests/test_memory_dream_store.py tests/test_memory_dream_ui.py tests/test_memory_dream_schedule.py tests/test_memory_dream_inject.py tests/test_chat_memory.py tests/test_memory_recall.py tests/test_memory_prereq_fixes.py tests/test_memory_trim.py -q`
  → **382 passed in 50.90s**（含本轮新增 13 例）。**第二轮复核时重量了一次这 9 个文件：
  367 passed**——382 这个数把第一轮的 15 条审查探针算了进去（367 + 15 = 382），命令清单里
  并没有探针文件，这里按实测改准。
  叠加审查探针与文档纪律用例后复跑一次：
  `pytest -q .scratch/memory-v2/review_impl_probes.py <上面 9 个文件> tests/test_pr_report_discipline.py`
  → **613 passed in 60.31s**。
- **静态检查**：`python -m ruff check .` → `All checks passed!`。
- **性能现场**：见第四节（同一台机器、同一临时目录策略，命令与数字都在表里）。
- **用户可见行为（本机观察）**：设置进程打开「记忆管理 → 整理」页签，点「立即整理…」
  后即使库里只有候选，「执行」也不再置灰；点「忽略」后该行当次刷新即消失；
  被封存的 fact 行出现「恢复」按钮。**未在真机上点过"合并"按钮走完整 UI 流程**
  （GUI 自动化成本高），这条覆盖由 UI 用例 `test_stale_hint_cannot_merge_changed_content`
  与探针 `test_stale_ui_hint_cannot_merge_changed_text` 提供。**第二轮补充**：新增的
  `test_merge_button_rechecks_inflight_gate` / `test_merge_rejected_when_eligibility_changes_after_precheck`
  走的是**真实 `QPushButton.click()`**（offscreen `QApplication`），仍然不是人工点、
  也不是打包后的设置进程——这条限制原样保留。
- **本该失败/本该置灰的实机观察**：`_execute_dream` 在预览后注入 `any_inflight=True`
  时按钮点击**不写盘**（`test_execute_rechecks_inflight_gate` 断言 `memory.json` 字节不变）。

**如实登记（不影响结论，但必须写下来）**：

1. **全量套件未跑完**：本轮按任务口径只跑聚焦族（10 个文件 **613 passed**，含审查探针
   与文档纪律用例）+ `ruff check .`。另**启动过一次** `python -m pytest -q`，
   40 分钟仍在进行（本机同时跑聚焦族、CPU 争用），已按"不留下长跑进程"终止，
   没有拿到全量结果——合入前仍必须跑一次（本分支改动触及线程/调度与设置页）。
2. **第 10 条（A1-1）的现状**：读代码发现 `_commit_rotation` 在 `missing_or_invalid`
   时**已经**会提交（`round_no = latest.round + 1`）。本轮补的是它真正缺的两块：
   ① `missing_or_invalid` 未显式构造空账本（`latest` 靠 `_read_rotation_strict` 的
   缺省值，读代码时分不清"空账本"与"读失败"）；② **非 UTF-8 字节会让
   `read_text` 抛 `ValueError`，绕过三分支直接冒泡**——那才是"损坏的账本永远不提交"。
   两条都有新用例（`test_b40_*`）。
3. **第 11 条（A1-2）的现状**：state 行与账本 key 本来就是同一个列表推导出来的，
   真正会分叉的是**判据**（`hint_status` 只有 S2 四条，不看 §7.4 资格），于是
   "不再合格的候选"仍会进 state 并被记轮次。本轮把三处统一到 `hint_current`，
   新增 `test_b41` 钉住。
4. **第 12 条的"补 docs"**：就是本文件（`docs/INDEX.md` 已登记）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check .` | All checks passed! |
| 审查探针 | `pytest -q .scratch/memory-v2/review_impl_probes.py` | **15 passed**（修前 10 failed / 5 passed） |
| 聚焦 | `pytest -q`（dream 五族 + chat memory/recall/prereq/trim） | **382 passed**（50.90s） |
| 聚焦 + 探针 + 文档纪律 | 同上再叠加 `review_impl_probes.py`、`test_pr_report_discipline.py` | **613 passed**（60.31s） |
| 全量 | `python -m pytest -q` | 见「如实登记」第 1 条（本轮未跑） |
| 断言有效性（变异检查） | 把 5 处实现临时改回旧行为后跑对应用例：`test_b41` / `test_b38` / `test_b39` / `test_hint_only_preview_is_executable` / `test_ignored_hint_row_disappears_immediately` → **全部 RED**；还原后（sha256 校验一致）全部 GREEN | 5/5 能区分新旧实现 |
| **第二轮**（§9） | 见 §9.4：对抗探针 / 聚焦 / ruff / 变异检查 | 21 passed / 376 passed / All checks passed! / 4 项变异全 RED |

## 七、已知限制与后续

1. **没跑全量套件**（同上）。合入前建议跑一次，重点看线程/调度与设置页两族。
2. **`text_changed` 归入永久原因**：展示期绑定失配意味着这一对不会再以同一 key 出现，
   所以不计入"未知剩余量"；这条归类是本轮的实现裁决，spec §10.2 的永久原因表未列它。
3. **`hint_current` 的 `ineligible` 原因码**未进任何原因集（它只用于展示/提交过滤，
   不进 `skipped` 计数）；spec §10.2-S2 只定义了四条，资格复核是 §7.4 的额外前置。
4. **性能数字只覆盖本机**（Windows 11 / 131 行 state、20 对窗口、0.09 MB 裁决文件），
   CI 慢机与超大库（1000 条）未测。
5. **`_merge_hint` 成功时不弹窗**（单条动作，列表刷新即反馈）；若后续想加"已合并"
   提示，必须同时更新 UI 用例里的 `QMessageBox` 补丁，否则会因模态框阻塞挂住测试。

## 八、风险与回滚

- **影响面**：`pet/chat/{memory,memory_dream,ai_settings_page}.py` 三个文件；
  无新增/删除配置键，无数据迁移（`dream-state.json` 只多了一个可选字段
  `last_failure_at`，老读者忽略未知字段）。
- **回滚**：`git revert` 单个提交即可回到 `afa7aa24` 的行为；落盘残留只有
  `dream-state.json` 的 `last_failure_at`（无消费者时报错不会发生，`parse_state` 缺省 `None`）。
- **风险点**：① 进程级单飞槽是模块级全局——同进程内若有人嵌套调用
  `apply_manual`，内层会直接返回 `inflight_dream`（当前无嵌套调用点）；
  ② 出口①不再写 abort 审计，排查"为什么这次什么都没做"只能靠调用方日志
  （trade-off 取的是隐私边界，spec §9.1-3 的零写要求）。

## 九、第二轮复核打回的 4 项（同日修复）

> 复核用 `.scratch/memory-v2/review_fix_adversarial_ops.py`（对抗探针）复跑第一轮成果：
> **修前 8 failed / 13 passed**，其中 4 项是**新缺陷**、2 项是"第一轮自称修好了、实际没修透"。
> 修后 **21 passed**（1.08s）。

`git diff --numstat`（`c1db966f` → 本次工作树）：

```
  9   0  pet/chat/ai_settings_page.py
 39   9  pet/chat/memory.py
 50   8  pet/chat/memory_dream.py
140   0  tests/test_memory_dream_store.py
 69   0  tests/test_memory_dream_ui.py
```

### 9.1 高 · GC 用锁外旧快照误删并发裁决

- **现场**：A 在锁外读 `entries` 旧快照（只有 a1/a2）→ B 新增一条记忆并写一条引用它
  的**有效**裁决 → A 进锁触发档 A：B 那条裁决的两个 id 里有一个"快照里没有"，
  被判 `id_gone` 删掉。用户白点一下，而且丢的是**别人刚写的**裁决。
- **改法**：`record_decision` 的 `entries` 读取进同一临界区（`self._lock` + `QLockFile`
  之后重读）。两份快照取并集 `_gc_entries_union(prefetched, 锁内重读)`：
  - 锁内那份覆盖进入临界区那一刻的全部条目（同一把跨进程锁下没有并发写者）⟹ 是权威；
  - 锁外那份只可能让删除**更保守**（任一快照里出现过的条目都不算"消失"）；
  - 锁内读不可信（`None`）⟹ 直接返回 `None`，**整档跳过**——不许退回旧快照，旧快照缺的
    正是"刚加的条目"，拿它当依据就是把误删重新引进来。
- **报告更正**：§二 `memory.py` 行原来写的"旧快照只会少删、不会误删**不成立**"，已按实现改准。
- **测试**：`test_b42_gc_never_deletes_a_peer_decision_written_meanwhile`（真线程 + 事件同步；
  断言 A 的档 A 仍然回收了 499 条、且 `{A, B}` 两条都在）。

### 9.2 中 · 候选「合并」按钮绕门控

- **现场**：`_execute_dream`（批量执行）执行前重查 `manual_gate`，而单条「合并」
  （`_merge_hint`）只查 `apply_manual` 的进程级单飞槽——对话正在飞时点「合并」
  照样读改写记忆。
- **改法**：`_merge_hint` 入口先过 `self._dream_action_available()`（与执行同一道门控：
  记忆开关 / chat 模块 / 在飞），拒绝时按同一句业务文案提示并**零写**返回。
- **测试**：`test_merge_button_rechecks_inflight_gate`（真实 `QPushButton.click()`，
  `any_inflight=True` → `memory.json` 字节不变 + 有明确提示）。

### 9.3 中 · 存储层合并资格不全

- **现场**：`verify_semantic` 第一轮只核了同层 / `user` 层 / 层资格 / `pick_winner`，
  四类**不合格合并仍会被执行**：
  ① `user_confirmed` 的两条文本毫无关系（不是提示对，也没人看到过这一对）；
  ② `origin="exact"` 但两条文本并不相同；
  ③ 自动合并跨归档态（`build_plan` 根本不产出，只能是手构造/过期计划）；
  ④ 同一 id 既当 winner 又当 loser（落下去等于把 winner 删掉）。
- **改法**：新增纯函数 `verify_origin_relation(op, members)`，`verify_semantic` 在
  `pick_winner` 之前调它：
  - `exact` ⟹ 全组同一 `text_key` + 同归档态（`ineligible`）；
  - `user_confirmed` ⟹ 必须仍是**一对**且仍满足 `should_hint_pair`（`ineligible`）；
  - 其它 origin 值直接拒绝。
  另加成员 ID 唯一性检查（`bad_winner`）。这一条正是**"预检查在锁外"的口子**：
  UI 的 `hint_current` 通过后，从"页签渲染"到"动作进锁"之间 `keywords` / 归档态 /
  `source` 都可能被改——文本 digest 一个字节没变，`rel` 也会掉出 `similar`。锁内按
  `hint_current` 的资格口径（`should_hint_pair`）复核候选资格**本身**，把这条真实 UI
  链路堵住。
- **报告更正**：§二 / §三要点 2 里"补齐合并资格"改成"第一轮只补了一半，第二轮补齐"。
- **测试**：`test_b43_store_rejects_merge_whose_origin_no_longer_holds`（4 个参数化方向）
  + 对照组 `test_b43_eligible_user_confirmed_pair_still_merges`（不是一刀切拒绝）
  + `test_merge_rejected_when_eligibility_changes_after_precheck`（真实点击；在
  `apply_manual` 之前改 `keywords`，断言盘上零改动）。

### 9.4 中 · `record_dream_failure` 在 clear 之后重建 `.dream/`

- **现场**：`memory.json` 的存在性检查在锁外，检查完到真正写 state 之间另一个进程
  可能刚 `clear()`——于是清空后的库重新长出一个带记忆摘要的 `.dream/`（隐私边界）。
- **改法**：存在性探针移到拿到跨进程锁之后（`_try_file_lock` 返回之后）重查一次。
- **测试**：`test_b44_failure_counter_never_recreates_dream_dir_after_clear`
  （`_try_file_lock` 里先让对端 `clear()`，再断言返回 False 且 `.dream/` 不存在）。

### 9.5 验证（本轮实测）

| 门 | 命令 | 结果 |
|---|---|---|
| 对抗探针 | `pytest -q .scratch/memory-v2/review_fix_adversarial_ops.py` | **21 passed**（1.08s；修前 8 failed / 13 passed） |
| 聚焦（9 个文件） | `pytest -q tests/test_memory_dream*.py tests/test_chat_memory.py tests/test_memory_recall.py tests/test_memory_prereq_fixes.py tests/test_memory_trim.py` | **376 passed**（50.10s；含本轮新增 9 例） |
| 聚焦 + 两轮探针 + 文档纪律 | 同上再叠加 `review_fix_adversarial_ops.py`、`review_impl_probes.py`、`test_pr_report_discipline.py` | **643 passed**（53.90s） |
| 静态检查 | `python -m ruff check .` | `All checks passed!` |
| 变异检查 | `python .scratch/memory-v2/mutation_check_round2.py`（逐项把修复改回旧行为再跑对应用例，跑完原样还原） | **4/4 RED**（每次 1 failed），还原后 4/4 GREEN |

变异检查逐项（脚本输出）：

| 变异 | 结果 |
|---|---|
| M1 GC 用锁外旧快照 | `test_b42` RED |
| M2 存在性检查在锁外 | `test_b44` RED |
| M3 不复核 `origin` 关系 / 成员唯一 | `test_b43` 4 个方向 RED、对照组仍 GREEN；`test_merge_rejected_when_eligibility_changes_after_precheck` RED |
| M4 合并按钮不过门控 | `test_merge_button_rechecks_inflight_gate` RED |

### 9.6 如实登记（本轮）

1. **全量套件未跑完**：本轮按任务口径只跑**聚焦族 + 两轮探针 + 文档纪律**（643 passed，
   见 9.5）。`python -m pytest -q` 启动过一次，**25 分钟仍在跑**（与 §五 如实登记第 1 条
   同因：本机串行跑大套件），按"不留下长跑进程"的口径终止（含残留子进程清理），
   **没有拿到全量结果**——合入前仍必须跑一次（本次改动触及锁内读改写与 UI 门控）。
2. **UI 覆盖仍是 offscreen 自动化**：两个新用例走真实 `QPushButton.click()` 与真实
   `ChatMemoryDialog`，但不是打包后的设置进程、也不是人工点击（与 §五 的限制同源）。
3. **`ineligible` 仍未进任何原因集**（§七-3 的口径不变），但现在它会出现在
   `DreamResult.skipped` 里（语义段拒绝），UI 侧统一按"记忆已变化"提示——
   这是个新的、可观测的失败出口，spec §9.2 的原因枚举里还没有它。
