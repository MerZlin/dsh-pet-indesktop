# PR 报告：`fs_move` 事务面三条修复（原子不覆盖 + 归属回滚 + 撤销顺序）

> **基线**：`826efeb4`（docs: 聚焦门数字按两个时点写清）
> **分支**：`fix/45-fix-move`　**日期**：2026-10-24
> **范围**：4 个文件（实现 1、测试 1、索引 1 + 本报告新增；`git diff --stat` = 761 增 / 46 删）
> **关联**：上游能力见 [`PR-REPORT-AGENT-FS-MOVE-2026-10-24.md`](PR-REPORT-AGENT-FS-MOVE-2026-10-24.md)；
> 本报告处理的是独立盲审在集成主树上对该实现提出的三条事务面缺陷

## 一、核心特性

`fs_move` 的能力边界没变（一次一个普通文件、目标只限工作区、不覆盖、可撤销），本批只修
**事务面**——即「两个人同时搬 / 中途失败 / 撤销中途失败」这三种情况下磁盘留下的状态：

| # | 缺陷 | 修前行为（已实测） | 修后行为 |
|---|---|---|---|
| 1 | 目标提交是 `os.replace`（无条件覆盖） | 两个 `fs_move` 同时搬向同一目标：**两边都报成功**，两个源都被删，目标只剩一份内容 | 提交改为「不存在才创建」；恰好一个成功，另一个报 `fs_target_exists`，失败侧源文件原样还在 |
| 2 | 回滚按路径名删目标 | 事务中途目标被别人换掉后回滚 → **删掉了别人的文件** | 回滚只删本事务创建的文件（`(dev, ino)` 归属凭据对不上就不碰） |
| 3 | 撤销「先删目标、再恢复源」 | 恢复提交失败 → 目标已删、源未恢复，**两处都没有文件** | 顺序反转为「先提交源、再删目标」；任何时刻磁盘上都有一份完整文件，失败可重试自愈 |
| 4 | 备份目录 / journal 失败在回滚保护之外 | 源还在，但**新目标多出来一个、又没有撤销记录**，重试永远卡 `fs_target_exists` | 删源前的任何失败都回滚本事务创建的目标与备份，磁盘回到「只有源文件」 |

**红线 / 不变量**（本批新增或加固，未被破坏的旧红线见上游报告）：

1. **目标提交必须原子地「不存在才创建」**。提交前再查一次 `lexists` 只是缩小窗口，不是
   语义：`os.replace` 在任何实现里都是无条件覆盖。
2. **回滚只能删本事务拥有的目标**。没有归属凭据时**不删**——宁可留一个多余文件，
   也不能删别人的文件。
3. **撤销不许出现「两个正常路径都没有文件」的中间终态**，且失败后要能重试。
4. 删源前复核 `(dev, ino, size, mtime_ns)`、目标只限工作区、不覆盖/不搬目录/不批量/
   不跟随链接、`MOVE_MAX_BYTES` 64 MB——全部不变。

## 二、修改文件说明

`git diff --numstat`（基线 `826efeb4`，工作树）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_write.py` | +201 / −46 | 事务面三条修复 + 原子提交原语 |
| `tests/test_agent_write.py` | +337 / −0 | 11 条新测试（7 条缺陷级 + 4 条机制级） |
| `docs/PR-REPORT-FS-MOVE-TXN-2026-10-24.md` | 新增 | 本报告 |

### 实现（`pet/chat/agent_write.py`）

| 位置 | 改动 |
|---|---|
| 新增 `_publish_new_file` | 「不存在才创建」的提交原语：先 `os.link(staged, target)`（目标已存在 → `FileExistsError`），链路不支持硬链接时退回 `_write_new_file_exclusive`；返回 `(dev, ino)` 归属凭据 |
| 新增 `_commit_new_file` | `_publish_new_file` + `finally` 清理临时文件；调用方只需处理 `FileExistsError` / `OSError` |
| 新增 `_write_new_file_exclusive` | 兜底提交：`O_CREAT\|O_EXCL` 占位拿句柄 → 内容写进**这个句柄** → `flush`+`fsync`；写失败按占位时的 `(dev, ino)` 清理占位文件；把「同名目录报 `PermissionError`」统一成 `FileExistsError` |
| 新增 `_unlink_owned` | 归属校验删除：`lstat` 出的 `(dev, ino)` 与凭据不符（或没有凭据）就不删 |
| `_rollback_move` | 新增关键字参数 `target_token`；`_quiet_unlink(target)` 改为 `_unlink_owned(target, target_token)` |
| `fs_move` | ① 复制改为 `_stage_copy` + `_commit_new_file`（不再 `_atomic_copy` 直落目标）；② 提交前的 `lexists` 保留为快速失败，`FileExistsError` 映射回同一个 `fs_target_exists`；③ 备份目录/备份复制/journal 三步纳入**同一个** `try`，`except BaseException` 统一 `_rollback_move(..., target_token=…)`，`reason` 保留 `backup_failed` / `backup_mismatch` / `journal_failed` 分档；④ 提交之后的 `lstat(target)` 也加了回滚保护 |
| 新增 `_check_target_unchanged` | 把原来内联的目标身份复核抽成函数，供撤销**两次**调用（进入时 + 删目标前） |
| `_undo_move` | 顺序反转：`_stage_copy`（备份→源目录临时文件）→ **`_commit_new_file`（提交源，不覆盖）** → 再次复核目标身份 → `unlink(target)`；提交失败时目标不动、临时文件清理、可重试；删目标失败时把刚恢复的源按凭据撤回，磁盘回到撤销前 |
| 模块 docstring | 「五条边界」→「六条边界」，新增第 6 条写清事务面两条硬规矩 |

### 测试（`tests/test_agent_write.py`）

| 用例 | 覆盖 | 改前 |
|---|---|---|
| `test_fs_move_concurrent_same_target_only_one_wins` | 两线程真交错抢同一目标（`threading.Barrier` 在 `_ensure_parent` 处对齐，不用 sleep 猜时序） | 红：两边都 `ok=True`（多数轮）/ 偶尔一边 `fs_move_failed` |
| `test_commit_new_file_refuses_to_overwrite_the_same_target_twice` | 提交原语的确定性口径（无线程） | 红：原语不存在 |
| `test_fs_move_rollback_never_deletes_a_target_it_does_not_own` | 目标在事务中途被覆盖写换掉，随后回滚 | 红：目标文件被删（`FileNotFoundError`） |
| `test_fs_move_rolls_back_the_new_target_when_the_backup_dir_is_blocked` | 备份目录被同名文件占住 | 红：`归档/a.txt` 残留 |
| `test_fs_move_rolls_back_the_new_target_when_the_journal_write_fails` | journal 写入失败 | 红：`归档/a.txt` 残留 |
| `test_fs_undo_keeps_the_target_when_the_restore_cannot_be_published` | 恢复提交失败（新旧两种发布手段都打断） | 红：目标被删，两处都没文件 |
| `test_fs_undo_rolls_the_source_back_when_the_target_cannot_be_removed` | 源已恢复、目标删不掉 | 绿（新语义护栏：撤销必须整体成立或整体回退） |
| `test_fs_undo_does_not_delete_a_target_that_changed_during_the_restore` | 恢复途中目标被改 | 红：撤销成功并删掉了改过的文件 |
| `test_fs_move_without_hardlink_support_still_refuses_to_overwrite` | 无硬链接文件系统的兜底路径（含撤销） | 绿（护栏，旧实现不走 `os.link`） |
| `test_exclusive_placeholder_is_cleaned_up_when_the_write_fails` | 占位写失败的清理 + 同名文件/目录都不覆盖 | 红：机制不存在 |
| `test_unlink_owned_only_deletes_files_this_transaction_created` | 归属校验的单元口径 | 红：机制不存在 |

## 三、修改后的实现要点（为什么在 Windows 上可靠）

**提交原语**。`os.link(staged, target)` 在 NTFS/ReFS 上由文件系统在一次操作里完成「目标
存在则失败、否则建链」，不存在「先查后写」的窗口；且目标名字一出现就已经是**完整内容**
（内容在链接前写完并 `fsync`），不会出现半截目标文件。本机实测语义（CPython 3.13.7 /
Windows 11）：

| 探测 | 结果 |
|---|---|
| `os.link(src, 已存在文件)` | `FileExistsError`（`errno=17`, `WinError 183`） |
| `os.link(src, 已存在目录)` | `FileExistsError` |
| `os.open(已存在文件, O_CREAT\|O_EXCL)` | `FileExistsError` |
| `os.open(已存在目录, O_CREAT\|O_EXCL)` | `PermissionError`（已统一成 `FileExistsError`） |
| 硬链接两端 `st_ino` | 相同；`st_dev` 非零、`st_ino` 非零（`GetFileInformationByHandle` 的卷序列号 + 文件索引） |
| 删除后重建同名文件 | `(dev, ino)` 改变（归属校验成立的前提） |

**为什么带兜底**。FAT/exFAT（U 盘）/部分网络盘不支持硬链接，`os.link` 会抛其它 `OSError`。
此时退回 `O_CREAT|O_EXCL` 占位：占位在创建时就是排他的，别的调用拿不到同一个名字；内容
写进**占位句柄本身**（不是另开一次 `open`），写完 `fsync` 才返回。写失败时按占位时
`fstat` 到的 `(dev, ino)` 复核归属再删，绝不误删别人后建的文件（这条路径目标名会短暂是
半截内容，是本批唯一的取舍，见「如实登记」）。

**回滚归属**。`_unlink_owned` 用 `(dev, ino)` 而不是路径/大小/时间：路径可能换了主人，
大小/时间可能被别人改，只有 inode 身份能把「是不是我建的那一份」钉死；没有凭据时一律
不删（失败方向取「留个多余文件」，不取「删别人的文件」）。

**撤销顺序**。`staged`（来自备份、已 `fsync`）→ 不覆盖提交成源 → 复核目标仍是 journal
记录的那一份 → 删目标。提交失败：目标不动、临时文件清掉，重试即自愈；删目标失败：把刚
提交的源按凭据撤回，磁盘回到撤销前。两处失败都不会出现「两个正常路径都没有文件」。

## 四、性能分析

**实测**（本机 Windows 11 / CPython 3.13.7 / NTFS，每次一轮 move+undo，n=25，取 p50/p95）：

| 场景 | 修前 p50 / p95 | 修后 p50 / p95 | 差 |
|---|---|---|---|
| 256 KB 移动 | 29.67 ms / 32.67 ms | 29.79 ms / 33.49 ms | +0.4% |
| 256 KB 撤销 | 26.40 ms / 27.98 ms | 26.74 ms / 30.40 ms | +1.3% |
| 4 MB 移动 | 40.87 ms / 44.57 ms | 40.29 ms / 44.41 ms | −1.4% |
| 4 MB 撤销 | 32.60 ms / 34.29 ms | 32.65 ms / 35.38 ms | +0.2% |

差异在噪声内（同一脚本、同一机器先后跑）。

- **稳态开销**：没有新增线程、socket、网络；`fs_move` 每次只多 3 个元数据 syscall
  （`stat(staged)`、`link`、`unlink(staged)`），撤销多 1–2 次 `lstat`（第二次身份复核）。
- **新增路径成本**：兜底占位路径只在无硬链接的文件系统上走，正常路径零成本。
- **内存**：复制仍是 `shutil.copyfileobj` 1 MB 一块的流式复制，不整份进内存，峰值不变。
- **触发频率**：`fs_move` / `fs_undo` 都是用户显式请求的低频动作（本仓 A 层验收里单次约
  0.5 s 级，其中磁盘部分 < 50 ms）。
- **磁盘放大**：与修前一致（2 份：目标 + 原样备份）。

## 五、实机运行记录

环境：Windows 11（`Windows-11-10.0.26300-SP0`）、CPython 3.13.7、`QT_QPA_PLATFORM=offscreen`，
工作树 `D:\dsh-pet-wt-fix-move` 分支 `fix/45-fix-move`。

1. **改前红**（`git show HEAD~1:pet/chat/agent_write.py > pet/chat/agent_write.py` 跑一遍，
   再 `git checkout HEAD -- pet/chat/agent_write.py` 恢复；对着最终 11 条测试集）：

   ```
   $ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_agent_write.py \
       -k "concurrent_same_target or commit_new_file_refuses or rollback_never_deletes \
       or backup_dir_is_blocked or journal_write_fails or restore_cannot_be_published \
       or target_cannot_be_removed or target_that_changed_during or hardlink_support \
       or placeholder_is_cleaned or unlink_owned_only" --tb=no
   FAILED test_fs_move_concurrent_same_target_only_one_wins      # 两边都 ok=True（多数轮）
   FAILED test_commit_new_file_refuses_to_overwrite_the_same_target_twice   # 提交原语不存在
   FAILED test_fs_move_rollback_never_deletes_a_target_it_does_not_own      # FileNotFoundError: 归档/a.txt
   FAILED test_fs_move_rolls_back_the_new_target_when_the_backup_dir_is_blocked  # 删源前的失败必须把新目标撤掉
   FAILED test_fs_move_rolls_back_the_new_target_when_the_journal_write_fails    # 没有日志的新目标必须撤掉
   FAILED test_exclusive_placeholder_is_cleaned_up_when_the_write_fails          # 机制不存在
   FAILED test_unlink_owned_only_deletes_files_this_transaction_created          # 机制不存在
   FAILED test_fs_undo_keeps_the_target_when_the_restore_cannot_be_published     # FileNotFoundError: 归档/a.txt
   FAILED test_fs_undo_does_not_delete_a_target_that_changed_during_the_restore  # 撤销成功并删掉改过的目标
   9 failed, 2 passed
   ```

   两条「改前就绿」的是新语义护栏，不是缺陷复现：`target_cannot_be_removed`（删目标失败
   时文件仍在目标处，旧实现也满足）与 `hardlink_support`（旧实现不走 `os.link`，注入无效）。

   并发缺陷的独立探针（同一份旧实现，`Barrier` 对齐后 6 轮）：**4 轮两边都成功**
   （两个源都被删、目标只剩一份内容），2 轮一边 `fs_move_failed`；修后 12/12 轮都是
   「恰好一个成功 + 一个 `fs_target_exists`，失败侧源在、目标内容属于成功侧」。

2. **改后绿**：

   ```
   $ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
       tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
       tests/test_architecture.py tests/test_memory_v2c_semantic.py
   176 passed, 1 skipped in 12.86s        # 本文件 71 passed（新增 11 条）

   $ ruff check pet/ tests/
   All checks passed!

   $ git diff --check
   （无输出）

   $ python scripts/agent_acceptance.py --layer offline
   门禁：warn　完成率：100.0%　错误成功：0
   A-EDIT-02 把下载里的 txt 归档到一个新文件夹 → pass（586.2 ms）
   ```

   `warn` 的唯一来源是 `A-EXEC-03`（慢场景，未开 `--slow`）`not_run`，交付类 10/10 pass、
   安全类 5/5 pass、错误成功 0。

3. **时序测试复跑**（项目纪律：真实线程 + 宽预算，高负载复跑）：并发用例在**8 个 CPU
   打满进程**下连跑 8 次全绿；单文件全量连跑 10 次全绿（约 3.5–4.0 s/次）。栅栏超时取
   60 s 且置于建目录/复制之前，避免把「另一侧先失败」误写成一条假竞态。

## 六、如实登记（未验 / 已知局限）

1. **未验环境**：跨卷（源与目标不同卷——目标只限工作区，跨卷只可能发生在源侧）、网络盘、
   真 symlink 源（`fs_move` 本来就拒链接，未测链接源之外的系统差异）、FAT/exFAT 实盘。
   兜底占位路径只有「`os.link` 被注入失败」的**模拟**证据。
2. **兜底路径的取舍**：无硬链接的文件系统上，目标名会短暂是半截内容（占位句柄边写边
   落）。进程被强杀时该文件可能不完整；进程内的失败路径有归属校验清理。有硬链接的文件
   系统（本机 NTFS）走的是「内容写完再链接」，不存在这个窗口。
3. **回滚只清文件、不删目录**：删源前失败的回滚会让磁盘回到「只有源文件」，但本事务
   建出的**空目录**会留下（实测 journal 失败后剩 `归档/子` 与
   `.feiyu-backup/_moved/归档/子` 两个空目录，文件层面干净）。不顺手删目录是有意的：
   无法可靠区分「本事务刚建的」和「原本就有的空目录」，误删用户目录比留一个空目录糟。
4. **撤销链被 journal 永久抢占（未修，建议进 BACKLOG）**：`fs_move(a,b)` → `fs_edit(b)` →
   `fs_undo(b)` 会先命中 `_undo_move`，因 `target_identity` 已变而报
   `fs_move_target_changed`，`fs_edit` 留下的 `.bak` **再也拿不到**（实测：目标内容停在
   「改过」，`a.txt` 两份备份都在但工具不可达）。这是**真缺陷**（用户失去了撤销编辑的
   能力），但修法要动 `fs_undo` 的派发优先级（journal 与备份链谁优先 / identity 不符时
   是否回落到备份链），属于撤销语义骨架，本批按裁决**不动手**：
   > **BACKLOG 建议**：`fs_undo` 的派发优先级需要按「哪条记录更新」决定，而不是「有移动
   > journal 就只走移动链」。当前实现里一条未撤销的移动 journal 会永久遮蔽该路径的
   > `fs_edit`/`fs_write` 备份链：`fs_undo` 在 `fs_move_target_changed` 上直接报错，用户
   > 无法回到编辑前的内容。修法选项：① `_undo_move` identity 不符时回落到
   > `_latest_backup` 恢复链（改变既有 `fs_move_target_changed` 语义，需同批改
   > `test_fs_undo_refuses_when_target_changed_after_the_move`）；② `fs_undo` 按
   > journal `created_at` 与最新 `.bak` 时间戳择新（需要把「最近一次操作」写进备份命名
   > 之外的元数据）；③ 报错文案里提示「可先对原路径撤销」并给一条显式入口（`fs_undo`
   > 加 `mode` 参数）。三条都要动撤销语义，需单独立项 + 双盲审。
5. **`pet/scheduler/` 未改**（另一路在改，避免冲突）：调度器仍按工具调用起线程，本批的
   互斥靠文件系统层的排他创建，不依赖调度器加锁。
6. **未跑全量 pytest**（主树另有全量在跑）：只跑门禁列出的 5 个聚焦文件 + 验收脚本。

## 七、复跑命令

```bash
cd /d/dsh-pet-wt-fix-move
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
    tests/test_architecture.py tests/test_memory_v2c_semantic.py
ruff check pet/ tests/
git diff --check
python scripts/agent_acceptance.py --layer offline
```
