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
