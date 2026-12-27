# `fs_move` 事务面第三轮修复：身份复核、真实返回值、撤销派发优先级、进程内路径锁（2026-10-24）

> **基线**：`878383a2`（合并 `723fdb00` 的 `fs_move` 事务面上一轮修复之后）
> **分支**：`fix/45-fix2-write`　**日期**：2026-10-24
> **范围**：2 个文件（实现 1、测试 1），另加本文档
> **关联**：上一轮 [`fs_move` 事务面三条修复](PR-REPORT-FS-MOVE-TXN-2026-10-24.md) ——
> 那份报告第六节第 4 条把「一条未撤销的移动 journal 永久遮蔽该路径的备份链」登记为
> **未修**并给了三条候选修法；本轮按其中的方案 ① 落地，故把它从「未修」改为「已修」。

## 一、核心特性

上一轮把 `fs_move` 的事务提交做成原子「不存在才创建」、回滚只删本事务创建的文件之后，
独立盲审仍找到四处**「报成功但磁盘不是那么回事」**的残余。四条都不是新功能，只修
事务面语义，能力边界（工作区围栏、64 MB 上限、不覆盖、不搬目录、不跟随链接）一字不动：

| # | 缺陷（旧行为） | 修后行为 |
|---|---|---|
| 1 | 目标发布后按**路径**重读身份，却不与提交凭据比对：别人在这条缝里把目标换掉，本事务就把他人的 inode/size/mtime 记成自己的，删源、报成功；之后 `fs_undo` 认为「目标未改变」，用旧备份恢复源并**删掉别人的内容** | 复核 `(dev, ino)`：不符即按「目标被换掉」回滚（只删自己那个 inode，路径上已是别人的则一个字不碰）并如实报 `fs_move_target_replaced` |
| 2 | `_unlink_owned` **无条件返回 True**（`_quiet_unlink` 吞掉异常）：删不掉也被当成「撤回成功」，走成「撤销没有执行，文件仍在目标处」，用户再撤销被 `fs_move_source_exists` 永久拦住 | `_quiet_unlink` 返回真实结果并透传；删不掉就如实报「原处和目标各留一份，确认后手动删掉目标那份」，两条路径都写进正文 |
| 3 | 只要该路径有未撤销的移动日志就**永远**先走移动撤销，`move → edit → undo` 一律报 `fs_move_target_changed`，`fs_edit` 的 `.bak` 与移动备份都还在却拿不到——用户**彻底失去撤销那次编辑的能力** | `fs_undo` 先比对目标身份与日志记录：身份一致才走移动撤销，不符就落到备份链；「移动已撤销」只在路径空着时才报 |
| 4 | `_unlink_owned` 的「校验 → 按路径删除」不原子，同进程的 `fs_write`/`fs_edit`/`fs_undo` 能在窗口里插进来换掉文件 | 写提交、移动窗口、撤销整段、回滚四段持有**该路径的进程内写锁**（realpath 分键、可重入、多路径按排序取），同进程内不再交错 |

**红线 / 不变量**（本轮不允许被破坏）：

- 提交仍是「不存在才创建」；回滚仍只删带归属凭据的文件；撤销仍是「先把源提交回来，再删目标」。
- 任何时刻磁盘上至少有一份完整内容；撤销的中间态只能是「两份都在」，绝不能是
  「两份都不在」。
- 撤销不许删除**不是日志记录的那一份**目标；源文件在事务失败时一个字不动。
- 不新增跨进程锁、不加全局大锁、不改调度器、不重写事务骨架。

### 缺陷 3 的派发优先级（本轮的核心语义变更）

`fs_undo` 自上而下先命中先走：

| 优先 | 条件 | 走哪条路 |
|---|---|---|
| ① | 有未撤销的移动日志，且目标**仍是日志记录的那一份**（`(dev, ino, size, mtime_ns)` 全等） | 撤销移动（把文件搬回原处） |
| ② | 该路径有写入/编辑备份（`.feiyu-backup` 里的 `.bak` 链）——**移动之后又被写过/编辑过（身份必然不符）也走这里** | 恢复最新一份备份 |
| ③ | 有移动日志、身份不符、且没有任何可恢复的备份 | `fs_move_target_changed`（如实：内容被别处改过，我们没有副本） |
| ④ | 移动已经撤销过、目标位置又空着 | `fs_move_already_undone` |
| ⑤ | 以上都不是 | `fs_no_backup` |

② 优先于 ③ 是关键：`move → edit` 之后用户真正想撤销的是**最后那次编辑**，拿
「目标被改过」把撤销卡死等于让那份 `.bak` 永远用不上。同理「移动已撤销 → 同名文件被
重新创建并编辑过」也不该报 ④，④ 只留给「路径上什么都没了」。

用身份（而不是时间戳/备份名）当判据，是因为身份是**归属**证据：写得再对的内容也不能
证明这个 inode 是本事务放上去的，而删错文件不可逆。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_write.py` | +263 / −120 | 见下逐项 |

逐项（函数级）：

1. **新增进程内路径锁**（`_WRITE_LOCKS` / `_lock_key` / `_write_lock_for_key` /
   `_write_lock_for` / `_write_locks`）：按 `normcase(realpath)` 分键，`RLock` 可重入，
   多路径走 `ExitStack` 且**按锁键排序**取，因此不存在 ABBA 死锁。表是普通 dict 而不是
   `WeakValueDictionary`——锁对象若被回收，同一路径会重新生成一把新锁，两个线程各持一把
   「同一路径的锁」，互斥假成立。
2. **`_quiet_unlink` 返回真实布尔**（`bool`），`_unlink_owned` 直接透传。原先无条件
   `return True` 让 `_undo_move` 里「两份都在」那条分支成了死代码。
3. **`_token_matches(info, token)`**：把 `(dev, ino)` 归属比较抽成一个口径，`fs_move`
   的发布后复核与 `_unlink_owned` 共用，避免两处各写一份比较。
4. **`_write_file`**（`fs_write` / `fs_edit` 的提交）：备份旧内容 + 原子替换包进
   `_write_lock_for(target)`——「备份的是谁的内容」和「替换的是谁的文件」必须属于同一次
   提交。
5. **`fs_move`**：把「锁内复查目标存在 → 提交 → 读身份并**与凭据比对** → 备份 → journal →
   TOCTOU 复核源 → 删源」整段包进目标锁。新增错误码 `fs_move_target_replaced`（回滚原因
   `target_replaced`）。外侧的 `lexists` 快速失败保留在锁外，`_ensure_parent` /
   `_stage_copy`（最大 64 MB）也留在锁外——锁只需要覆盖「查存在之后到删源之前」。
6. **`_rollback_move`**：整段进目标锁（可重入，`fs_move` 已持有时不会自锁），并在
   docstring 写明「调用方必须持有该路径的锁」。
7. **`_recorded_target_identity` / `_target_unchanged` / `_check_target_unchanged`**：
   把「日志里的目标身份」解析与「是否仍是那一份」拆开——撤销派发要一个**不抛异常**的
   三元判定（是/不是/无从判断），删目标前的复核仍要抛 `fs_move_target_missing` /
   `fs_move_target_changed`。
8. **`_undo_lock_paths` + `fs_undo` 重写派发**：锁集 = 目标 + 日志里的源（撤销会删源，
   源也必须互斥），规范顺序取锁后整段执行；派发优先级见上表。
9. **模块 docstring 加第 7 条**：把「发布后复核身份 / 返回值如实扩散 / 四段进程内互斥 /
   撤销派发」与**跨进程残余窗口仍在**一起写进模块级不变量。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_agent_write.py` | +320 / −0 | 9 个新用例（12 个 case），逐条对应上面四个缺陷，全部改前红、改后绿 |

新增用例清单：

| 用例 | 钉什么 | 改前红证据 |
|---|---|---|
| `test_unlink_owned_reports_a_failed_delete` | 删不掉必须 `False` | `assert True is False` |
| `test_fs_undo_reports_both_copies_when_neither_side_can_be_removed` | 两份都在时正文含两个路径 | 正文只有「撤销没有执行，文件仍在目标处」，两条路径都不出现 |
| `test_fs_move_fails_when_the_target_is_replaced_right_after_publish` | 发布后被换掉 → `fs_move_target_replaced`，源不动、别人的文件不删 | 报 **`ok=True`「已移动」** |
| `test_write_lock_is_shared_per_path` | 锁键归一口径（realpath / 大小写） | `AttributeError: _write_lock_for` |
| `test_write_entries_hold_the_path_lock_through_their_window[fs_write\|fs_move\|fs_undo\|rollback]` | 四段窗口内锁确实被持有、结束后释放 | 同上 |
| `test_fs_write_cannot_replace_the_target_inside_a_move_window` | 移动窗口里同进程的写被挡住 | 写线程在窗口内就完成了提交 |
| `test_fs_undo_after_a_move_and_an_edit_undoes_the_edit` | `move → edit → undo` 撤的是编辑，日志不被消费 | `fs_move_target_changed` |
| `test_fs_undo_keeps_walking_the_backup_chain_after_undoing_the_edit` | 再撤一次走可逆备份链，不报移动错误 | 第一次撤销就已经 `fs_move_target_changed` |
| `test_fs_undo_after_the_move_was_undone_and_the_path_recreated` | 移动已撤销 + 重建 + 编辑 → 撤编辑 | `fs_move_already_undone` |

并发用例一律用 `threading.Barrier` 或 `Event` 对齐，没有一处 `sleep` 猜时序：
缺陷 1 的对齐点在 `_commit_new_file` 返回之前，另一方用**裸 `os.replace`**（等价于另一个
进程的写面，不受本进程锁约束）；缺陷 4 的锁探针从**另一个线程** `acquire(blocking=False)`，
「拿不到 = 确实被持有」是锁状态判定，不是时间判定。唯一一处有界断言是
`test_fs_write_cannot_replace_the_target_inside_a_move_window` 里的
`not write_done.wait(2.0)`：它断言的是「移动还停在窗口里时写没有完成」这个**否定**事实，
方向是安全的——修好之后写被锁挡住，这条恒成立；它只可能在无锁实现上因机器慢到
2 秒还没走到 `_write_file` 而假绿，不会因为机器慢而假红。

### 未改动（故意）

- `pet/scheduler/`、`pet/chat/agent_progress.py`、`pet/chat/memory.py`、
  `pet/scheduler/model.py`、`pet/pack_download.py`：另一路在改。
- `_publish_new_file` / `_write_new_file_exclusive` / `_commit_new_file`：提交原语上一轮
  刚做完，本轮不碰。
- 没有任何跨进程锁：`pet/config_write_lock.py` 的 QLockFile 路线只用于配置写，不往
  `fs_move` 上引（用户鼠标点出来的移动不值得付跨进程锁的代价）。

## 三、实现要点与取舍

1. **为什么锁在「查存在」之后才开始**：`fs_move` 的首次 `lexists` 只是快速失败，
   真正防覆盖的是文件系统的排他创建；把锁起点放在它之后，可以把最大 64 MB 的
   `_stage_copy` 留在锁外（长复制期间不阻塞同路径的其它操作），也保住既有并发用例
   `test_fs_move_concurrent_same_target_only_one_wins` 的语义——那条用例在
   `_ensure_parent` 处对齐两个线程，如果那里已经在锁里，两个线程会互相等栅栏而死锁。
2. **为什么 `_unlink_owned` 内部不加锁、由调用方持有**：它同时被 `fs_move`（持目标锁）
   与 `fs_undo`（持 源+目标）调用；如果在内部再取锁，就会出现「持 A 求 B、持 B 求 A」
   的嵌套路径（两个并发撤销互为对方移动的源/目标时是真死锁）。现在的约定是：**锁只由
   操作入口按规范排序取一次**，`_unlink_owned` 只在已有锁内做校验+删除，嵌套层级恒为
   一层、多路径时顺序唯一。
3. **为什么 `_write_locks` 用排序而不是文档约定**：约定会被后来的调用点违反，排序不会。
   `ExitStack` 让异常路径也按逆序释放。
4. **为什么派发用身份而不是时间戳**：`created_at` 与 `.bak` 文件名戳只回答「谁更新」，
   回答不了「目标上现在是不是本事务放上去的那个 inode」；撤销要删目标，删错不可逆。
   代价是「编辑撤销之后无法再撤销那次移动」（见第六节第 2 条）。
5. **锁键为什么仍走 `realpath`**：`..`、符号链接、Windows junction 都应落到同一把锁上。
   实测一次 `realpath` 0.19–0.26 ms（本机拥堵时），占一次 1 KB 写入的 2%、256 KB 移动的
   0.6%、一次撤销的 0.15%；**稳态开销为零**（锁只在操作期间存在、无后台线程/定时器）。
   没做键缓存：缓存会让「同一文件的不同写法」在目录联接出现后拿到两把锁，宁可每次付这
   一次系统调用。

## 四、性能分析

环境：Windows 11（`Windows-11-10.0.26300-SP0`）、CPython 3.13.7、`QT_QPA_PLATFORM=offscreen`，
**测量时主树另有全量 pytest 在跑（同时 5 个 python 进程）**，绝对数字偏大，只看差值。
A/B 的办法是把 `_write_lock_for` 换成空壳上下文管理器，其余代码逐字相同。

| 路径 | 带锁 | 空锁（A/B） | 差 | 样本 |
|---|---|---|---|---|
| `_lock_key`（realpath + normcase） | 0.260 ms | — | — | n=5 000（中位） |
| ↳ 其中 `os.path.realpath` 本身 | 0.237 ms | — | — | n=5 000（中位） |
| `fs_write` 1 KB | 9.39 ms | 9.20 ms | **+0.19 ms（+2.0%）** | n=200（中位） |
| `fs_undo`（备份链，1 KB） | 181.9 ms | 219.1 ms | 差值为噪声（锁只占 0.15%） | n=100（中位） |
| `fs_move` 256 KB | 32.17 ms | 30.96 ms | +1.2 ms（含两次锁，≈+3.9%，噪声内） | n=20（中位） |

逐条回答：

- **稳态开销**：零。没有新增线程、定时器、watcher；锁表是进程内的几个 `RLock`
  （实测 3 个条目对应本批用例涉及的文件），空闲时不占 CPU。
- **新增路径成本与触发频率**：每次 `fs_write`/`fs_edit` 一次 `realpath` + 一次
  `RLock` 取放 ≈ 0.19 ms；每次 `fs_move` 一次；每次 `fs_undo` 一次（多路径时按路径数）。
  触发频率 = 用户让肥鱼写/搬/撤文件的次数，不是每帧。
- **有无新的系统调用/网络/磁盘/线程**：新增一次 `os.path.realpath`（一次句柄 open +
  路径查询）**每次操作**；没有新线程、没有网络、没有新磁盘写入。
- **内存有无增长**：`_WRITE_LOCKS` 每个被写/搬过的路径留一个 `RLock`（几百字节），
  与「这次会话里动过的路径数」同阶；不用弱引用表是为了不出现「锁被回收→同路径两把锁」
  （见第三节第 1 条）。
- **撤销派发的读数成本**：`_live_move_journal`（无日志时）中位 0.465 ms、最慢 3.7 ms
  （n=20 000，Windows 目录枚举），`_target_unchanged` 中位 0.047 ms；相对一次真实撤销
  （181.9 ms，含备份+恢复复制）可忽略，且只在用户点撤销时发生。

## 五、实机运行记录

全部在本机真环境跑（不是 CI、不是 mock 的文件系统）。

**1. 缺陷 3 的产品承诺（真文件、真工作区）**：`fs_move(笔记.txt → 归档/笔记.txt)` →
`fs_edit` → `fs_undo` → 再 `fs_undo`：

```
== 缺陷 3 的真实流程：移动 → 编辑 → 撤销
move : True
[移动后] 目标存在=True 内容='原样\n' 原处存在=False journal.undone_at=False
edit : True
[编辑后] 目标存在=True 内容='我后来改的\n' 原处存在=False journal.undone_at=False
undo : True
[撤销后] 目标存在=True 内容='原样\n' 原处存在=False journal.undone_at=False   ← 撤的是编辑
undo2: True | 恢复自 True
[再撤销后] 目标存在=True 内容='我后来改的\n' 原处存在=False journal.undone_at=False  ← 可逆
备份盘点：
    .feiyu-backup\_moved\归档\笔记.txt.20261023T195620746679Z.bak = '原样\n'
    .feiyu-backup\归档\笔记.txt.20261023T195620770151Z.bak = '原样\n'
    .feiyu-backup\归档\笔记.txt.20261023T195620791147Z.bak = '我后来改的\n'
    .feiyu-backup\归档\笔记.txt.20261023T195620808716Z.bak = '原样\n'
```

改前同样的四步在第 3 步就是 `fs_move_target_changed`（见第一节表格与测试红证据）。

**2. 删除失败的真实系统级路径**（不是 mock：另一个**进程**用普通 `open()` 占着目标，
Windows 上即不可删）：

```
撤销结果：ok= False code= fs_move_failed
正文： 删除目标文件失败（PermissionError），撤销没有执行，文件仍在目标处
目标内容： 甲
原处是否被撤回干净： False
```

即：真实 `PermissionError` 下目标保住了唯一完整内容，刚恢复的源被按凭据撤回，
磁盘回到撤销前的样子。「两份都在」那一支（源也撤不回来）只有 monkeypatch 证据，
如实登记在第六节。

**3. 门禁（本工作树实测）**：

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_architecture.py tests/test_memory_v2c_semantic.py
→ 191 passed, 1 skipped（skip = 本机不允许创建符号链接，既有）
  其中 tests/test_agent_write.py 83 passed（71 既有 + 12 新增），连跑 3 遍全绿

ruff check pet/ tests/          → All checks passed!
git diff --check                → 干净
python scripts/agent_acceptance.py --layer offline
→ 门禁 warn（未跑项 1 = 默认不跑的慢场景 A-EXEC-03）
  15 pass / 0 fail / 0 unsupported / 1 not_run，错误成功 0，完成率 100%
  A-EDIT-02（把下载里的 txt 归档）= pass
```

## 六、如实登记（未验 / 已知局限）

1. **跨进程残余窗口仍在**：路径锁只覆盖本进程。另一个进程（或不经过本模块的写者）
   仍能在「发布 → 读身份」和「校验 → 删除」两条缝里插进来。前者由发布后复核
   `(dev, ino)` 兜住（回滚、如实报错，不删别人的文件），后者由删除前的归属复核兜住
   （变成「少删一个文件」而不是「删错文件」）。**没有任何跨进程机制保证这两条缝为 0**，
   本轮也没有实现（裁决明确不动跨进程锁）。缺陷 1 的并发证据是 Barrier 对齐 + 裸
   `os.replace`（等价于另一进程的写面），**不是**两个真进程互打。
2. **编辑之后无法再撤销那次移动（已知局限，非本轮回归）**：`move → edit → undo` 撤销的
   是编辑；再 `fs_undo` 走可逆备份链（回到编辑后的内容）。移动撤销在那条路径上不再可达，
   因为目标 inode 已经被写替换，而「身份相符才删目标」是所有权判据。数据没有丢：原样
   备份一直在 `.feiyu-backup/_moved/` 里，移动日志也不会被消费掉。真要支持「回到移动
   撤销」需要给 journal 记内容指纹并让 `_undo_move` 用「内容相同且归属可解释」当判据，
   属于撤销语义骨架，本轮按裁决不动。
3. **锁表按路径数增长**：`_WRITE_LOCKS` 不做清理（同会话内写过的每个路径一个 `RLock`）。
   这是有意换正确性，量级见第四节。
4. **`fs_edit` 的「读 → 改 → 写」不是一次原子操作**：锁只覆盖 `_write_file` 的提交段，
   读与写之间别的写面仍可能插入（后果是编辑基于旧内容，不会覆盖别人的归属错误）。
   本轮没有把 `fs_edit` 整段锁进去，因为裁决只要求「fs_write 的提交」。
5. **未跑全量 pytest**（主树另有全量在跑）：只跑门禁列出的 5 个聚焦文件 + 验收脚本，
   按 `AGENTS.md`「聚焦 + 相关文件」的例外执行，理由是需要改动的接口与持久化格式
   都没有变（journal schema 未加字段，错误码只增 `fs_move_target_replaced` 一个）。
6. **未 push / 未开 PR / 未打 tag**。
7. 跨卷、网络盘、FAT/exFAT、真 symlink，以及 macOS/Linux 分支：本轮未验（同上轮）。

## 七、复跑命令

```bash
cd /d/dsh-pet-wt-fix2-write
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_agent_write.py
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_architecture.py tests/test_memory_v2c_semantic.py
ruff check pet/ tests/
git diff --check
python scripts/agent_acceptance.py --layer offline
```

---

## 八、补记：第四轮复审的五条修复（2026-10-24，基线 `1b4aba18`）

第三轮修完「身份复核 / 真实返回值 / 撤销派发 / 路径锁」之后，复审又定位到五处残余：
**锁的有无已经补上，锁的「范围」还没补上**，另有三处「报成功但磁盘不是那么回事」。
本轮只改两个文件（`pet/chat/agent_write.py` 308+/167-、`tests/test_agent_write.py` 368+/0-），
不动 `pet/scheduler/`、`pet/chat/agent_progress.py`、`pet/chat/providers.py`、
`pet/chat/memory.py`（另一路在改）。

### 8.1 五条缺陷、改哪里、怎么改

| # | 缺陷（旧行为） | 改在哪里 | 修法 |
|---|---|---|---|
| 1 | `fs_move` 只持**目标**锁；`fs_write` 持的是**源**锁，两者不互斥。写者能在「源 `lstat` 之后、`unlink(source)` 之前」把新内容写进源，随后被删掉，且新内容不在任何备份里（移动备份的是被覆盖前的旧内容），移动照样报成功 | `fs_move`（取锁处）、新增 `_move_under_lock` | 锁集合改为 `_write_locks(source, target)`（按锁键排序取）；进锁后**重新** `lstat(source)` 并以这一次的 `(dev, ino, size, mtime_ns)` 为判定依据；`_stage_copy` 也搬进锁内，保证「staged 内容」与「identity」描述的是同一份文件 |
| 2 | `fs_undo` 在锁外查日志决定锁哪些路径，进锁后却按**锁内重读**的日志执行。另一个 `fs_move` 在两步之间写完日志时，撤销恢复的**源**根本不在锁集合里 | `fs_undo`（重写取锁段）、新增 `_undo_under_lock` | 进锁后用锁内日志重算路径集合，与已持有的集合比对；多出路径就放锁、按新集合重新按序取，最多 `UNDO_LOCK_ATTEMPTS = 3` 轮，超限如实报 `fs_undo_lock_conflict` |
| 3 | 归属只比 `(dev, ino)`：同 inode **原地覆写**（`file.write()` 不走 `os.replace`）被判成「还是我的」，`target_identity` 记的是改写后的身份；且「读身份 → 备份/journal → 删源」之间不再复核目标 | `_publish_new_file` / `_write_new_file_exclusive` / `_commit_new_file`（发布凭据扩成四元组）、`_identity_unchanged`、`_move_under_lock` | ① 发布凭据从 `(dev, ino)` 扩为 `(dev, ino, size, mtime_ns)`（硬链接路径取 `stat(staged)`，无硬链接兜底路径取写完后 `fstat(fd)`）；② 读身份后先比归属（`_token_matches`）再比内容（`_identity_unchanged`），内容不符 → 不删目标、回滚、报 `fs_move_target_modified`；③ **删源之前再 `lstat` 一次目标**，不符同样回滚且不删那份被改过的文件 |
| 4 | `_rollback_move` 丢掉 `_unlink_owned` 的返回值，照删备份并标 `rolled_back`；调用方无条件说「已撤销新文件」——用户以为干净了，目标其实还在，备份也没了（事后连线索都没有） | `_rollback_move`（返回 `bool`）、新增 `_move_failure`、`fs_move` 七处调用点 | 回滚返回「目标位置现在是不是空的」，并把它写进 journal（`target_removed` / `target_leftover`）；文案按真实结果二选一：空出来 → 「已撤销新文件，源文件没有动」；还在 → 「源文件没有动，但在 {target} 留了一份多余的文件，请确认后删除」。备份只在目标真被删掉后才删 |
| 5 | `fs_edit` 的「读 → 唯一匹配校验 → 写」全在锁外，另一个写者能在读到旧文本后写入新文本，编辑再用旧快照整份盖掉并报成功（丢的是别人的更新）；文件刚被 `fs_move` 移走时还能把旧路径凭空重建 | `fs_edit` | 整段搬进 `_write_lock_for(target)`（`RLock` 可重入，`_write_file` 内层再取一次不自锁） |

为什么这样对：

- 缺陷 1 的根因不是「没加锁」而是「锁的键选错了」——锁的有效性取决于**要动的每一个路径**都在集合里。移动既动目标又动源，只锁目标等于给自己一半的互斥。副本的复制也必须落在锁内，否则「复核源没变」通过之后搬走的仍可能是别人的新内容。
- 缺陷 2 同理，只是它的路径集合是**运行时从日志读出来的**：集合本身可以先变。核对 + 有界重取是唯一能保证「执行时手上的锁覆盖执行时用到的路径」的写法。
- 缺陷 3 的两半是一回事：归属（inode）回答「这是谁的」，内容（size/mtime）回答「还是不是发布那一下的那份」。只答第一问，就会把别人对同一 inode 的写入认成自己的；只答一次，就会漏掉答完之后才发生的改写。删源是**不可逆**的那一步，所以它前面必须有最后一次复核。
- 缺陷 4 是「结果没扩散」：回滚做完了 ≠ 用户以为的事发生了。备份的删除时机也跟着结果的真实性走——目标没删掉时，这次移动的备份是唯一还能解释「这份多余文件从哪来」的东西。
- 缺陷 5 是典型的 read-modify-write 需要一把锁，而不是两步各自安全。

### 8.2 缺陷 2 的重试策略与上限

```
for attempt in range(UNDO_LOCK_ATTEMPTS):   # 3
    required = 锁外的路径集合（目标 + 日志里的源）
    取锁（_write_locks 按锁键排序，多路径不会 ABBA）
    inside = 锁内重读日志得到的路径集合
    if inside - required:    # 多出路径 = 手上的锁盖不住要动的路径
        continue             # with 退出即放锁，下一轮按新集合重取
    return 执行撤销
raise fs_undo_lock_conflict  # 超限：如实说「锁没取齐、没有执行、请稍后重试」
```

- 判据是**集合差**（`inside - required`）而不是「相等」：日志消失/换到更少的路径不影响正确性（备链分支不碰源），只有「多出没锁住的路径」才是危险的。
- 上限 3 轮的实测：正常路径 5 次日志查询（锁外 1 + 第 1 轮锁内 1 + 第 2 轮锁外/锁内 2 + 执行时 1），集合永远在变的病态路径恰好 6 次查询后报 `fs_undo_lock_conflict`（见 8.5 的门禁输出与 `test_fs_undo_gives_up_honestly_when_the_locked_paths_keep_changing`）。**不会无限循环**。
- 放锁重取用的是同一个 `_write_locks` 排序机制，所以「重取」不会引入新的 ABBA。

### 8.3 缺陷 3 的复核时点表

| 时点 | 做什么 | 查什么 | 不符时 |
|---|---|---|---|
| 发布 | `_publish_new_file`：硬链接前 `stat(staged)`；无硬链接兜底路径写完内容后 `fstat(fd)` | 记下 `(dev, ino, size, mtime_ns)` 作**发布凭据**（不是只记 inode） | — |
| 读身份 | `_move_under_lock`：`os.lstat(target)` | ① `_token_matches`（前两项：归属）② `_identity_unchanged`（四项：内容） | ① → 回滚 + `fs_move_target_replaced`（不删别人的文件）② → 不删目标、回滚 + `fs_move_target_modified` |
| 备份 | `_atomic_copy(source, backup)` + 字节数核对 | 目标不查（这一段的失败一律回滚；源侧由下面的 TOCTOU 兜） | 失败 → 回滚，按归属删目标，删不掉就如实报（缺陷 4） |
| journal | `_write_journal`（`target_identity` 现在就是发布凭据四元组） | 同上 | 同上 |
| 删源前 | 再 `os.lstat(target)` 一次（一次 `lstat`，微秒级） | `_identity_unchanged(target, target_identity)` | 回滚，且**不删目标**（同 inode，删掉等于把别人的改动带走）+ `fs_move_target_modified` |
| 删源 | `os.unlink(source)`（源的 `(dev, ino, size, mtime_ns)` 已在本函数内 TOCTOU 复核过） | 源的四元组 | 失败 → 回滚 + `fs_move_unlink_failed` |

顺带把撤销侧的比较也升级成四项：journal 里的 `target_identity` 现在等于发布凭据，
`_target_unchanged` / `_check_target_unchanged` 本来就是四项比较，所以「移动之后同 inode
原地覆写 → 撤销」这条路径也一并被拦住了（原来日志记的是改写后的身份，撤销会认为「未改变」）。

### 8.4 既有 Barrier/Event 用例：锁位置变化后的逐条核对

`fs_move` 的取锁点从「`_ensure_parent` 之后、`_stage_copy` 之前」变成「`_ensure_parent`
之后、`_stage_copy` 之前但**同时锁源**」，`_stage_copy` 从锁外进到锁内。逐个看对齐点：

1. `test_fs_move_concurrent_same_target_only_one_wins`（`Barrier(2)` 在 `_ensure_parent` 里）：
   `_ensure_parent` 仍在**锁外**（它只建目标的父目录，与「谁先抢到目标名字」无关）。两边
   都在同一点对齐，之后才各自取锁；共享的只有目标锁，各自另有一把互不相同的源锁，不可能
   成环。**仍然成立**（实跑 3 遍全绿）。
2. `test_fs_move_fails_when_the_target_is_replaced_right_after_publish`（`Barrier(2)` 在
   `_commit_new_file` 包装里，对方用裸 `os.replace` 抢目标）：`_commit_new_file` 在锁内，
   但对方走的是**绕开路径锁**的裸 `os.replace`（等价于另一个进程），不会等在栅栏上，所以
   **不会互等死锁**。锁范围变大不改变这条：它测的正是「不受锁约束的写面」。
3. `test_write_entries_hold_the_path_lock_through_their_window`（探针在 `_mark_journal` /
   `_write_journal` / `_atomic_write_bytes`）：探针用另一个线程试拿锁，只要求「探针那一刻
   该路径的锁被持有」。`fs_move` 现在多持一把源锁，目标锁的持有区间没缩短；`_rollback_move`
   的 `_mark_journal` 仍在目标锁内（只是挪到删备份之前）。**仍然成立**。
4. `test_fs_write_cannot_replace_the_target_inside_a_move_window`（`Event` 对齐）：写的是
   **目标**，目标锁自始至终被移动持有。**仍然成立**。
5. 本轮新增的 7 条全部用 `Event` 对齐（唯一的时间断言是既有的
   `not write_done.wait(2.0)` 负向探针），连跑 5 遍无抖动。

### 8.5 改前红 / 改后绿

改前（同一批新用例跑在旧实现上，`python -m pytest --tb=line` 摘录）：

```
test_fs_move_holds_the_source_lock_so_a_concurrent_write_is_not_deleted
  E AssertionError: 移动窗口里同进程的写直接把源换掉了（移动没有持有源的路径锁）  assert False
test_fs_undo_relocks_when_the_journal_appears_after_it_picked_its_locks
  E AssertionError: 撤销没有按新日志重取锁（只查了 2 次日志）  assert 2 >= 3
test_fs_move_detects_an_in_place_rewrite_of_the_target_after_publish
  E AssertionError: 目标被就地改过还报移动成功：…  assert True is False
test_fs_move_rechecks_the_target_before_deleting_the_source
  E AssertionError: 删源之前没复核目标：…  assert True is False
test_fs_move_says_the_target_is_left_over_when_rollback_cannot_delete_it
  E AssertionError: 目标还在却说撤掉了：… 删除源文件失败（PermissionError），已撤销新文件，源文件没有动
test_fs_edit_holds_the_lock_from_read_to_write
  E AssertionError: 编辑还没写完，同进程的写就把文件换掉了（读写在锁外）  assert False
→ 6 failed, 83 deselected
```

改后：同 6 条 + 缺陷 2 的上限用例（`test_fs_undo_gives_up_honestly_when_the_locked_paths_keep_changing`）
全部通过，既有 83 条无回归：

```
tests/test_agent_write.py                         → 90 passed（83 既有 + 7 新增），连跑 3 遍全绿
并发子集（11 条：Barrier/Event 对齐的那批）        → 连跑 5 遍全绿
门禁 5 文件                                        → 198 passed, 1 skipped（skip = 本机不允许建符号链接，既有）
ruff check pet/ tests/                            → All checks passed!
git diff --check                                  → 干净
python scripts/agent_acceptance.py --layer offline → 门禁 warn（未跑项 1 = 默认不跑的慢场景 A-EXEC-03）
                                                    15 pass / 0 fail / 0 unsupported / 1 not_run，错误成功 0，完成率 100%
                                                    A-EDIT-02（把下载里的 txt 归档）= pass
python scripts/agent_acceptance.py --layer offline --slow
                                                  → 门禁 pass，16/16，完成率 100%，错误成功 0
```

### 8.6 真机运行记录（真实 NTFS，故障注入落在真文件上）

`.scratch/verify-round4.py`（gitignore 内的工作脚本，`python .scratch/verify-round4.py`）：

```
== 缺陷 1：移动窗口里对源的一次 fs_write 不许被删 ==
    移动已进窗口（源 lstat 做完、删源之前）
    窗口内源文件内容：'旧内容'（写被源的路径锁挡在提交外）
    move : ok=True
    write: ok=True
    目标='旧内容' 源='别人刚写的新内容'      ← 新内容没被删（旧实现：源被删、内容消失、两边都报成功）

== 缺陷 2：撤销按新日志重取锁（日志在取锁期间才出现）==
    日志查询次数=5（第 1 次是锁外，之后每次都重核）
    撤销恢复源时持源锁=True 持目标锁=True    ← 旧实现：持源锁=False
    move : ok=True  undo: ok=True
    源='源内容' 目标存在=False

== 缺陷 3：同 inode 原地覆写（两个时点各注入一次）==
    原地覆写：inode 11821949024084156 → 11821949024084156，size 9 → 18
    [发布后→读身份前] ok=False code=fs_move_target_modified
        源='源内容' 目标='别人写的内容'
    原地覆写：inode 13792273861058788 → 13792273861058788，size 9 → 18
    [读身份后→删源前] ok=False code=fs_move_target_modified
        源='源内容' 目标='别人写的内容'      ← 两次都拒绝，源保留，别人的改动不删

== 缺陷 4：回滚删不掉新目标时如实报文案 ==
    ok=False code=fs_move_unlink_failed
    正文：删除源文件失败（PermissionError），源文件没有动，但在 …\肥鱼工作区\归档\a.txt
          留了一份多余的文件，请确认后删除     ← 旧实现：已撤销新文件，源文件没有动
    目标还在=True 备份条数=1                  ← 备份跟着结果留下来了

== 缺陷 5：编辑的「读→校验→写」在同一把锁里 ==
    编辑窗口内文件内容：'alpha\nbeta\n'
    edit ok=True  write ok=True
    最终内容='别人写的新内容' 备份链=['alpha\nbeta\n', 'alpha\nBETA\n']
```

### 8.7 未验 / 已知局限（本轮）

1. **跨进程残余窗口仍在**（同上轮，未动）：路径锁只覆盖本进程。缺陷 3 的两次复核把
   「跨进程插入」的后果从「删掉别人的内容」降成「少删一个文件 + 如实报错」，但**不保证
   窗口为 0**。缺陷 1/5 的并发证据是「同进程两个线程」，不是两个真进程。
2. **缺陷 1 的锁持有区间变长**：`_stage_copy` 进锁后，目标锁与源锁在大文件移动期间一直
   被持有。实测（本机 NTFS，n=10，`p50 / min / max`，`.scratch/bench-round4.py`）：

   | 文件大小 | 锁内复制（新增的持锁时长） | 整体 `fs_move` |
   |---|---|---|
   | 256 KB | 10.64 / 9.02 / 12.93 ms | 21.60 ms |
   | 4 MB | 14.48 / 13.50 / 16.50 ms | 30.48 ms |

   即一次移动的**额外**持锁时长就是一次复制本身的耗时（256 KB ≈ 10.6 ms、4 MB ≈ 14.5 ms，
   增量与总量同量级说明复制是这段的主要成本）；稳态零开销（没有移动就没有锁），
   没有新增系统调用、网络、线程或常驻内存。跨卷/FAT 的复制成本未测。
3. **`_rollback_move` 可能留下一次移动的备份**：目标没被真删掉时不删备份（有意）。多次
   这种病态回滚会在 `.feiyu-backup/_moved/` 留下多个 `.bak`，`_latest_backup` 不看这个
   目录（它只看与目标同相对路径下的 `.bak`），所以不会污染撤销链，只是占盘。
4. **`fs_undo_lock_conflict` 是新的错误码**（只在重取超限时出现）。模型侧看到的是一个
   可行动的错误（稍后重试），不是静默降级。
5. **未跑全量 pytest**（主树另有全量）：只跑门禁列出的 5 个聚焦文件 + 验收脚本，按
   `AGENTS.md`「聚焦 + 相关文件」的例外执行；接口与持久化格式未变（journal 只多两个
   布尔字段 `target_removed` / `target_leftover`，错误码新增 `fs_move_target_modified`、
   `fs_undo_lock_conflict`）。
6. 跨卷、网络盘、FAT/exFAT（无硬链接兜底路径只在本机 NTFS 上用 `os.link` 注入失败验证过）、
   真 symlink、macOS/Linux 分支：本轮未验。
7. **未 push / 未开 PR / 未打 tag。**

### 8.8 复跑命令（本工作树）

```bash
cd /d/dsh-pet-wt-fix3-write
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_agent_write.py
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_architecture.py tests/test_memory_v2c_semantic.py
ruff check pet/ tests/
git diff --check
python scripts/agent_acceptance.py --layer offline
python .scratch/verify-round4.py     # 真机跑一遍五条场景（工作脚本，gitignore 内）
```

## 九、补记：第五轮复审——「删目标」的判据收敛成一个函数（2026-10-24，基线 `712a8ef1`）

第四轮把**成功路径**上的身份比对从两项扩成四项（`fs_move_target_modified`），但
**失败回滚**分支调用的删除函数仍然只比 `(dev, ino)`。这不是竞态窗口，是代码里根本
没有的检查：发布目标、记下 `(dev, ino, size, mtime_ns)` 之后，外部写者**原地改写**
目标（同 inode，`open(w)` 不走 `os.replace`），随后任一步失败走回滚，回滚就把别人刚
改进去的内容删掉——而那份内容不在任何备份里（备份记的是事务开始时的那份源）。

本轮只改两个文件，不动 `pet/chat/legacy_widgets.py`、`pet/chat/providers.py`、
`pet/chat/agent_tools.py`、`pet/scheduler/`（另一路在改）。

### 9.1 缺陷路径（旧行号）

| 入口 | 旧行为 |
|---|---|
| `agent_write.py:1234`/`:1235`（源复核 TOCTOU 失败 → `source_changed`） | 先 `_rollback_move(..., target_token=target_token)`（`:868`）→ `_unlink_owned(target, token)`（`:442`）只比 `(dev, ino)` → 目标被删 |
| `:1219`（备份失败 / 备份不一致 / journal 写不进去） | 同上 |
| `:1229`（源消失）、`:1257`（删源失败） | 同上 |
| `:1158`/`:1163`（复制字节数不符、读目标身份失败） | 同上 |
| `:1182`/`:1248`（目标已被原地改写 / 删源前复核不符） | 这两条**当时是好的**：靠传 `target_token=None` 让 `_unlink_owned` 拒删——但「传不传凭据」成了调用点各自的约定，正是失败分支漏检的来源 |

### 9.2 收敛后的唯一判据与全部调用点

新增 `_drop_published_target(target, token) -> (removed, verdict)`：**归属 `(dev, ino)`
且内容 `(size, mtime_ns)` 双确认**才删，任一不符一个字都不碰；`verdict` 是
`removed` / `absent` / `no_token` / `foreign` / `modified` / `unlink_failed` 之一，
journal 标记（`target_removed` / `target_leftover` / 新增 `rollback_target_verdict`）
与用户文案都按它分支，调用点不再自己判一部分字段。`_unlink_owned` 降级为**只比归属**
的原语，只剩 `_write_new_file_exclusive` 的占位清理一个使用者（那一步手里只有
`O_EXCL` 占位时的 `(dev, ino)`，没有内容凭据；占位文件从未发布、也没有备份）。

| 删目标的调用点 | 旧做法 | 现在 |
|---|---|---|
| `_rollback_move` → 成功路径上的回滚（`:1158` `:1163` `:1171` `:1182`） | `_unlink_owned` 只比 inode（`:1182` 靠传 `None` 兜住） | `_drop_published_target`，一律传发布凭据 |
| `_rollback_move` → 准备阶段失败回滚（`:1219`） | 只比 inode（**删别人的改动**） | 同上 |
| `_rollback_move` → 源复核失败回滚（`:1229` `:1235` `:1257`） | 只比 inode（**删别人的改动**） | 同上 |
| `_undo_move` 的删目标 | `_check_target_unchanged` + 裸 `os.unlink`（只复核过一次，且删的时候不再确认归属） | `_drop_published_target(target, _recorded_target_identity(entry))` |
| `_undo_move` 里撤回刚恢复的源（两处） | `_unlink_owned(source, source_token)` | `_drop_published_target(source, source_token)`——同一个判据，刚发布的文件也不许误删别人的改写 |
| `_check_target_unchanged`（撤销前置检查） | 日志没记目标身份时**放行** | 没记身份就如实取消（`fs_move_target_changed`）：没有凭据就没有资格判断路径上那份是不是自己的 |

`_rollback_move` 的返回值从 `bool` 变成 `(freed, verdict)`，`_move_failure` 多收一个
`verdict`：路径上那份**不是本事务发布的**时说「{target} 留了一份我们不认识的内容
（已被别的写入换掉或原地改过，不是本事务发布的那一份），没有删除」，只有真的是自己的、
只是删不掉（占用/权限）才说「多余的文件，请确认后删除」。目标没删掉时备份照样保留
（`if still_there: return` 在删备份之前）。

### 9.3 改前红 / 改后绿

改前（新用例跑在旧实现上，`--tb=short` 摘录；三条都是**目标文件已经不存在**，
即回滚把别人的改写删掉了）：

```
test_fs_move_rollback_keeps_an_in_place_rewrite_when_the_source_changed
  >  assert target.read_bytes() == OTHER_TEXT, "回滚删掉了别人对目标的原地改写"
  E  FileNotFoundError: [Errno 2] No such file or directory:
     '...\workspace\归档\a.txt'
test_fs_move_rollback_keeps_an_in_place_rewrite_when_the_backup_dir_is_blocked
  E  FileNotFoundError: ... '...\workspace\归档\a.txt'
test_fs_move_rollback_keeps_an_in_place_rewrite_when_the_journal_write_fails
  E  FileNotFoundError: ... '...\workspace\归档\a.txt'
→ 3 failed, 2 passed, 90 deselected
```

改后：新增 5 条全绿（3 条缺陷面 + 2 条「别把正常路径弄坏」的护栏），既有 90 条无回归。

### 9.4 既有 6 条 `Barrier`/`Event` 并发用例：锁范围没动，逐条核对

本轮**没有改任何锁的范围**：`fs_move` 仍持 源 + 目标、`fs_undo` 仍按日志重取集合、
`_rollback_move` 仍在 `_write_lock_for(target)` 里、`_drop_published_target` 自己不取锁
（沿用调用方已持的锁），所以不存在新的「互相等锁」结构：新增的两个调用点
（`_undo_move` 的删目标、撤回源）都在 `fs_undo` 已持锁的区间内，锁序与轮次都没变。

| 用例 | 对齐点 | 为什么仍成立 |
|---|---|---|
| `test_fs_move_concurrent_same_target_only_one_wins` | `Barrier(2)` 在 `_ensure_parent` | 提交仍是「不存在才创建」（`_commit_new_file` 未动），输的一方在拿到凭据之前就 `fs_target_exists`，根本走不到判据函数 |
| `test_fs_move_fails_when_the_target_is_replaced_right_after_publish` | `Barrier(2)` 在 `_commit_new_file` | 另一线程裸 `os.replace` 换掉目标 → `_token_matches` 不符 → 回滚传凭据给判据函数 → `foreign` → 一个字都不删；断言「目标仍是别人的内容」与「没有 journal/备份」都不变 |
| `test_fs_write_cannot_replace_the_target_inside_a_move_window` | `Event` 在 `_write_journal` 内 | 窗口仍由目标的路径锁把 `fs_write` 挡在外面；本轮只把窗口里的删除换成判据函数，锁仍由 `_rollback_move` 重入持有 |
| `test_fs_move_holds_the_source_lock_so_a_concurrent_write_is_not_deleted` | `Event` 在 `_write_journal` 内 | 源的锁集合未动；判据函数只碰目标，不碰源 |
| `test_fs_undo_relocks_when_the_journal_appears_after_it_picked_its_locks` | `Event` 在 `_live_move_journal` 内；探针仍挂在 `_check_target_unchanged` | 撤销前置检查**仍是** `_check_target_unchanged`（删目标的复核被并进判据函数，前置检查保留），探针照样在持锁区间里被调用；重取轮次由 `fs_undo` 决定，未动 |
| `test_fs_edit_holds_the_lock_from_read_to_write` | `Event` 在 `_read_text_file` 内 | `fs_edit` 一行未改 |

补充：`test_fs_undo_gives_up_honestly_when_the_locked_paths_keep_changing`（上限用例）
仍绿——重取逻辑没碰。并发子集连跑 3 遍全绿（每遍 7 条）。

### 9.5 顺带核查

1. **`_undo_move` 的删目标是否也走同一个函数**：旧实现走 `_check_target_unchanged` + 裸
   `os.unlink`，**没有**「删的时候再确认归属」这一步（复核与删除之间靠持锁兜住，跨进程窗口
   里照样能删到别人的文件）。本轮已改走 `_drop_published_target`，见 9.2。
2. **`_restore_backup` 的 `os.replace` 有没有同类问题**：有覆盖能力，但语义不同，本轮
   **有意不改**。理由：它属于「撤销一次写入/编辑」，走的是 `.bak` 备份链，恢复前先调
   `_backup_existing(target, root)` 把**当前**内容另存一份 `.bak`（`_write_file` /
   `fs_undo` 都走这条），所以别人的改动不会消失，只是被推进备份链（用户再撤销一次就能拿回）。
   取舍：**宁可覆盖也不能「撤销失败」**——`fs_undo` 的语言是「回到上一版」，如果它在
   「目标被改过」时拒绝执行，备份链就永远停在半路，用户反而失去恢复能力（第三轮报告
   第 3 条反例：一条未撤销的 journal 永久遮蔽备份链）。反过来说，这条路径**没有**
   「删掉一份不在任何备份里的内容」的风险，而 `fs_move` 回滚有——两者的判据因此不同，
   不该强行统一。

### 9.6 修改文件说明

```
pet/chat/agent_write.py   +163 / -63
tests/test_agent_write.py +179 / -0
```

- `pet/chat/agent_write.py`：新增 `_drop_published_target` 与 6 个 verdict 常量；
  `_rollback_move` 改用判据函数并把 journal 标记补齐（`rollback_target_verdict`），
  返回值改为 `(freed, verdict)`；`_move_failure` 按 verdict 分两种「目标还在」的文案；
  `fs_move` 的 8 个调用点不再自行决定传不传凭据；`_undo_move` 的删目标与撤回源改走
  判据函数；`_check_target_unchanged` 在没有目标身份时改为如实取消；`_unlink_owned`
  降级为只比归属的原语并写明唯一使用者；模块 docstring 增第 9 条。
- `tests/test_agent_write.py`：新增 5 条（源也变 / 备份目录失败 / journal 失败 三条
  缺陷面 + 正常回滚不许被收紧 + 撤销侧原地改写不许被删），全部走真文件、真 NTFS。

### 9.7 性能分析（本机实测，`python $TEMP/probe5.py`，Windows 11 NTFS）

| 项 | 数字（n） |
|---|---|
| 一次 `os.lstat`（判据的固定成本） | median 39.4 µs / p95 48.0 µs（n=2000） |
| 旧判据 `_unlink_owned`（lstat + unlink） | median 358.4 µs / p95 482.5 µs（n=400） |
| 新判据 `_drop_published_target`（lstat + 4 项比较 + unlink） | median 361.9 µs / p95 502.7 µs（n=400） |
| 一次成功 `fs_move`（1 KB，含建源文件） | median 21.5 ms / p95 23.8 ms（n=100） |

结论：**新增开销 = 两次整数比较，median +3.5 µs（+1.0%）**，落在 `unlink` 的抖动里；
没有新增系统调用（判据仍然是**一次** `lstat` + 一次 `unlink`，与旧判据同量）、没有新增
网络/线程/磁盘写，稳态零开销（没有移动就没有判据）；`fs_undo` 的删目标反而**少**一次
`lstat`（旧的「复核一次 + 裸删」改为「判据内一次复核 + 删」）。事务峰值磁盘占用不变
（目标没删掉时备份保留，这是**有意**多留一份，见 9.2）。

### 9.8 实机运行记录 / 门禁数字（本工作树，`712a8ef1` + 本轮）

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_architecture.py tests/test_memory_v2c_semantic.py
→ 203 passed, 1 skipped（skip = tests/test_agent_tools.py:267「本机不允许创建符号链接」，既有环境限制）

tests/test_agent_write.py 单文件           → 95 passed（90 既有 + 5 新增）
并发子集（7 条）连跑 3 遍                  → 每遍全绿
ruff check pet/ tests/                     → All checks passed!
git diff --check                           → 干净
python scripts/agent_acceptance.py --layer offline
→ 门禁 warn（唯一未跑项 = 默认不跑的慢场景 A-EXEC-03），15 pass / 0 fail / 0 unsupported，
  完成率 100%，错误成功 0，A-EDIT-02「把下载里的 txt 归档」= pass
python scripts/agent_acceptance.py --layer offline --slow
→ 门禁 pass，16/16，完成率 100%（11/11），安全集 5/5，错误成功 0，A-EDIT-02 = pass
```

### 9.9 未验 / 已知局限（本轮）

1. **跨进程窗口仍在**：判据的「`lstat` → 复核 → `unlink`」三步不原子，别的进程能在中间
   把文件换掉；本轮的语义是「最坏也只是少删一个文件」，不是「关掉了那个窗口」。
2. **目标没删掉时 journal 仍被标成已回滚**：`.bak` 会留着当线索，但 `fs_undo` 不会再
   捡起这条已经 `rolled_back` 的日志（用户拿到的是「留了一份我们不认识的内容」这句
   话 + 备份文件）。要「一条日志能重试回滚」需要另一轮设计。
3. **没有目标身份的旧 journal**（手改过）从此撤销不了：宁可如实取消，也不赌。
4. 跨卷、网络盘、FAT/exFAT、真 symlink、macOS/Linux 分支：本轮未验（与本机一致，
   均为 NTFS）。
5. **未跑全量 pytest**（主树统一跑），只跑门禁列出的 5 个聚焦文件 + 验收脚本。
6. **未 push / 未开 PR / 未打 tag。**

### 9.10 复跑命令（本工作树）

```bash
cd /d/dsh-pet-wt-fix4-write
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_agent_write.py
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_architecture.py tests/test_memory_v2c_semantic.py
ruff check pet/ tests/
git diff --check
python scripts/agent_acceptance.py --layer offline
python scripts/agent_acceptance.py --layer offline --slow
```
