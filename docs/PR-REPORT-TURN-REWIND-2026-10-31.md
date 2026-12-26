# 改动可回退：对话级 rewind（内核层 + 落盘快照）

**日期**：2026-10-31（本机 `date` 实测 `Fri Oct 30 04:50:51 2026`，按任务书指定的文件名日期）
**工作树**：`D:/dsh-pet-wt-cpu`（**不是 git 仓库**：增删行数由 `diff -u` 对主树
`D:/dsh-pet-wt-main` 的基线得出；三棵树开工前逐字节一致）
**范围**：内核层 + 落盘快照。**没有一行 UI 代码、没有新增偏好键/设置项/依赖、没有改
`pet/assistant/panel.py`**（下一批要动的三处写在 §4）。

## 摘要

现在能撤回的只有**一个文件**（`pet/chat/agent_write.fs_undo`：按 `.feiyu-backup`
恢复"这条路径最近一次动作"）。用户真正要的是"撤回这一轮"：一轮里可能新增一个文件、
改掉两个、删掉一个，逐个 `fs_undo` 既要点名路径，也不知道到底动了哪些。

本批给出**回合级**快照内核：`snapshot_turn` 在工具动手**之前**把每个目标文件的字节抄
一份到磁盘，`settle_turn` 在动手**之后**记下"改成了什么样"（摘要 + 大小），
`list_changes` 回答"这一轮改了哪些文件、改前是什么"，`restore_turn` / `restore_file`
**幂等**地把它们放回去；文件在这一轮之后被外部改过就**明确拒绝**（绝不覆盖用户的新内容），
占用有**写死的硬上限**并按最旧优先淘汰，被淘汰的条目仍答得出"不可恢复"。

三条与既有代码的关系：

1. **不造第二套真源**：快照落在 `<assistant_root>/rewind/<session>/<turn>/`，位置、
   会话 id 校验、实例隔离全部经 `turn_journal.rewind_dir()`（与 `journal/` 同级同口径）。
2. **journal 文件一个字节都不写**：快照是 journal 的旁路，不是它的字段。所以旧
   journal（v1 与没有本功能时写的 v2）照旧可读、**不需要迁移**，删掉快照也不影响任何
   既有事实。反过来，`delete_journal()` 现在会连带清掉这个会话的快照（不然就是没人
   再能用的字节）。
3. **只有一条写入口**：所有落盘都走 `_atomic_write_bytes`（临时文件 + `os.replace`），
   与大仓里 `agent_write` 的提交语义一致：读侧要么看到旧文件、要么看到完整新文件。

## 修改文件说明

| 文件 | 变更 | 说明 |
|---|---:|---|
| `pet/assistant/turn_rewind.py` | **新增 1073 行** | 回合级快照内核：捕获 / 收口 / 列 / 恢复 / 淘汰 / tombstone。零 Qt、零网络、零子进程、零线程，只用 stdlib。公开 API 见 §1.2，上限表见 §1.1。 |
| `tests/test_assistant_turn_rewind.py` | **新增 476 行 / 23 条用例** | 先红后绿（见 §3.1）。覆盖：三文件一轮回退、幂等、最旧优先淘汰、整轮淘汰仍有答案、外部改动拒绝、未收口拒绝、删目录后恢复、目录不可写、超限文件、1000 条不驻留内存、旧 journal 兼容、会话删除连带清理、非法 id。 |
| `pet/assistant/turn_journal.py` | **+39 / −2（净 +37）** | ① 新增 `REWIND_DIR_NAME = "rewind"` 常量；② 新增公开函数 `rewind_dir(config, session_id, turn_id=None, *, character_id=...)`（口径与 `journal_dir` 完全一致：非助手命名空间 / 非法 id / 没有配置目录一律 `None`）；③ `delete_journal()` 末尾连带 `rmtree` 该会话的 rewind 目录（老数据没有这个目录 → `is_dir()` 为假 → 什么都不做）；④ `__all__` 加两项。**没有新增 journal 字段、没有改 `VERSION`、没有改任何事件 schema**——这是"旧数据能被读、不用迁移"的实现方式：不碰它。 |
| `docs/PR-REPORT-TURN-REWIND-2026-10-31.md` | 新增 | 本报告。 |
| `docs/INDEX.md` | +1 行 | 「PR 报告存档」段追加一行（已 `tail` 确认是**一行一条**）。 |

**没有碰**（任务书的禁区）：`pet/assistant/panel.py`、`pet/assistant/commands.py`、
`pet/assistant/assistant_styles.qss`、`pet/app.py`、`pet/overlay_shell.py`、
`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`、`pet/pet_sprite.py`、
`pet/frame_resample.py`。四个骨架行预算文件（`app.py` 4965/4988、`overlay_shell.py`
6792/6792、`chat/widgets.py` 2650/2787、`modern_settings_dialog.py` 2687/2690）
**一字未动**，`tests/test_architecture.py` 全绿。

> 任务书写「必读 `pet/agent_exec/fs_undo.py`」——`rg -n "fs_undo" pet/` 的真身在
> `pet/chat/agent_write.py:1709`（`pet/agent_exec/` 里没有 `fs_undo.py`，那里是受控执行
> v2 的 schema/policy/executor/audit）。本批按真身读了 `agent_write.py` 的备份链
> （`.feiyu-backup/<相对路径>.<UTC>.bak`）、移动日志（`_moves/`）、生成记录
> （`_created/`）与身份四元组判据，快照的"外部改动拒绝"沿用同一套思路（内容摘要比对），
> 但**复用它们会造第二套真源**——那是"单文件、按路径"的账，回合级要的是"按回合、可枚举、
> 有总预算"的账，所以是新增旁路而不是改造它。

### 1.1 硬上限（写死常量，实测值在 §2）

| 常量 | 值 | 含义 | 超限时 |
|---|---:|---|---|
| `MAX_FILE_BYTES` | 8 MiB | 单文件副本上限 | 只留"条目 + 原因"，`rewind_too_large`，不抄字节 |
| `MAX_TURN_BYTES` | 24 MiB | 单回合副本总字节 | 后续文件按 `rewind_turn_full` 留条目、不抄字节 |
| `MAX_TOTAL_BYTES` | 96 MiB | 一个会话所有回合副本总字节 | **最旧的一轮先丢副本**（条目留着，标 `rewind_evicted`） |
| `MAX_TURNS` | 12 | 一个会话保留几个回合的快照 | 最旧的一轮**整轮**淘汰，留 tombstone（仍答得出"不可恢复"） |
| `MAX_CHANGES_PER_TURN` | 1024 | 单回合条目数 | 再来的文件在报告里记 `rewind_turn_full`，不写条目 |
| `MAX_TOMBSTONES` | 32 | tombstone 数 | 最旧的 tombstone 也删（仍然有界） |
| `MAX_HASH_BYTES` | 64 MiB | 参与内容摘要核对的上限 | 超了就不核对 → 拒绝恢复（不猜） |
| `CHUNK_BYTES` | 256 KiB | 内存里一次过的字节数 | 唯一的缓冲 |

### 1.2 公开 API（模块级，全部**不抛业务异常**）

```python
snapshot_turn(config, session_id, turn_id, paths=(), *, character_id=..., close=False) -> SnapshotReport
settle_turn(config, session_id, turn_id, paths=None, *, character_id=..., close=True) -> SnapshotReport
list_changes(config, session_id, turn_id, *, character_id=...) -> tuple[FileChange, ...]
restore_turn(config, session_id, turn_id, *, character_id=..., paths=None) -> RestoreReport
restore_file(config, session_id, turn_id, path, *, character_id=...) -> RestoreReport
turn_dir(config, session_id, turn_id, *, character_id=...) -> Path | None      # 诊断/UI
forget_turn(config, session_id, turn_id, *, character_id=...) -> bool          # 明确丢弃
```

* `snapshot_turn` 幂等：同一回合里同一条路径**第二次捕获不会覆盖第一次那份**
  （"改前"只有一个含义，用例 `test_first_pre_image_wins_within_one_turn` 钉住）。
* `restore_turn` 幂等可重复：已经等于改前状态的项返回 `already`，第二次调用
  `restored=0 / already=3` 且 `ok=True`。
* 每个不可恢复的项都带稳定原因码 + 一句中文（`REASONS` 是唯一份文案）：
  `rewind_evicted` / `rewind_too_large` / `rewind_unsupported` / `rewind_unverified` /
  `rewind_target_changed` / `rewind_dir_unwritable` / `rewind_write_failed` /
  `rewind_no_snapshot` / `rewind_disabled` / `rewind_turn_full` / `rewind_capture_failed` /
  `rewind_blob_missing`。
* `RestoreReport.ok` 只在**没有** `refused`/`failed` 时为真；`reason` 取第一个拦阻项的
  中文原因，UI 直接显示即可。

### 1.3 既有断言

**改写 0 处、删除 0 处**。本批全部是新增用例（`tests/test_assistant_turn_rewind.py`），
`tests/test_assistant_turn_journal.py` / `tests/test_agent_write.py` /
`tests/test_architecture.py` 三个既有文件的断言一个字都没动。

## 性能分析

**测试口径**：`Python 3.13.7` / Windows 11 / 本机（非 CI）；`QT_QPA_PLATFORM=offscreen`
（本批零 Qt，平台变量对数字无影响）。脚本存 `.scratch/turn-rewind/`（`bench.py`、
`mem_evidence.py`、`probe_io.py`、`probe_time.py`），原始输出见 §3.3。

### 2.1 一次快照 / 一次收口 / 一次恢复（实测，n=30）

| 操作 | 内容 | mean | p50 | max |
|---|---|---:|---:|---:|
| `snapshot_turn` 1 个文件 | 8 KiB | **24.7 ms** | 26.5 ms | 33.9 ms |
| `settle_turn(close=True)` 1 个文件 | 记改后状态 + 收口 + 收紧预算 | **48.7 ms** | 48.4 ms | 54.7 ms |
| `restore_turn` 1 处改动 | 写回改前副本 | **19.8 ms** | 19.8 ms | 24.3 ms |
| 一轮 3 个文件（新增/覆盖/删除） | 捕获 + 收口 | **101.9 ms** | — | — |
| 同一轮整轮回退 | 3 项 | **30.1 ms** | — | — |

**磁盘占用（实测）**：上述 3 文件一轮的快照目录 **9 个文件 / 9 951 字节**（新文件只有
"条目"、没有字节；覆盖 8 KiB + 4 B；删除 8 KiB；其余是小 JSON）。
**上限（写死）**：单文件 8 MiB、单回合 24 MiB、单会话 96 MiB、12 个回合、1024 条目/回合
——即**一个会话最多 96 MiB 副本**，与用户工作区大小无关。

### 2.2 为什么是毫秒级：钱花在哪（实测，n=300，同一个 400 字节 JSON）

| 操作 | 单次 | 备注 |
|---|---:|---|
| `Path.read_text()` | **1.52 ms** | 第一版用的就是它 |
| 内建 `open(p,"rb").read()` | **0.12 ms** | **12× 更快**，`_read_json` 因此改成读字节 + `json.loads(bytes)` |
| 写临时文件 + `os.replace` | 1.23 ms | 一次原子提交 |
| `os.lstat` | 0.06 ms | 可忽略 |

一条改动会**新建** 2–3 个文件（副本 `.bin` + `pre/*.json` + `post/*.json`），本机对一个
新文件的"落盘 + 首次读"约 **2–8 ms**（本机有实时防护在扫；第一次跑出来的数字更大，
说明这段是**冷缓存/扫描成本**而不是算法成本）。把这条口子堵掉两处之后：

* `_read_json` 改读字节（12×）；
* 捕获时 `turn.json`（改动条数/已用字节计数器）**每批只落一次盘**，而不是每条改动一次；
* 收口时的"改后状态是否已存在"用 `os.path.isfile`（0.07 ms）而不是读文件。

同一段 1000 条改动的捕获从 **15.66 s → 5.71 s（−63.5%，实测同机同脚本前后对比）**。

### 2.3 内存（实测，`tracemalloc` + RSS，干净子进程）

1000 条改动，每条 8 KiB 原文（`mem_evidence.py`，输出见 §3.3）：

| 指标 | 值 |
|---|---:|
| 条目数 / 全部 `restorable` | 1000 / 1000 |
| 原文总量 | **8 192 000 B（7.8 MiB）** |
| 磁盘副本总量 | **8 192 000 B**（一一对应） |
| `tracemalloc` 峰值 | **1 717 615 B（1.64 MiB）** |
| `tracemalloc` 结束时驻留 | 1 634 406 B（1.56 MiB，全是条目元数据） |
| RSS 前后 | 23 988 KB → 25 640 KB（**+1 652 KB**） |
| 捕获 / 收口 / 列出 | 6.42 s / 11.56 s / 9.11 s |

**结论**：峰值与驻留都**不随文件内容增长**（8 MiB 内容 → 1.6 MiB 元数据），内容只在
磁盘上。用例 `test_a_thousand_small_snapshots_do_not_stay_in_memory` 把这条钉成断言
（新进程里量：`peak < total/4` 且 `retained < total/4`；见 §3.1 为什么必须换进程）。

### 2.4 稳态开销 / 新增系统调用

* **稳态 0**：本模块没有任何定时器、后台线程、watcher、缓存；不 import 就不存在。
* **启动零成本**：`turn_rewind` 目前**没有被任何生产模块 import**（`grep -rn turn_rewind
  --include=*.py pet/` 只命中 `turn_journal` 的注释），所以打开助手/启动的耗时分毫未变；
  接线之后它只由 `turn.py::prepare_turn` 与写工具带进来（两者本来就在冷路径上）。
* **只在一次工具写文件时**：`stat`×1 + 读源×1 + 写副本×2 + 写条目×2 ≈ 6 次系统调用
  （外加一条改动结束时的一次 `lstat` + 读一遍新文件算摘要）。**没有网络**。
* **收口时**：`scandir` 一遍本回合条目 + 一遍会话目录（≤12 个回合目录）+ 每个条目一次
  `lstat`/摘要。`_enforce_bounds` 的成本是 O(回合数)（≤12），不是 O(文件数)。
* **内存增长**：见 §2.3（RSS +1.65 MB 对应 1000 条改动，正常回合 1–5 条改动
  → 推算 +10 KB 量级；这一条是**推算**，没有单独实测 1–5 条改动的 RSS）。

### 2.5 估算（不是实测，标明）

* "一回合平均改 3 个文件 → 额外约 100 ms"是**用 §2.1 的实测分量相加**得出的推算，不是
  端到端实测（端到端要接进 `agent_write`，属下一批）。
* 1000 条那条用例在本机要 **30–37 s**（`pytest --durations`），几乎全是"新建 3000 个
  小文件"的扫描成本；**在无实时防护的 Linux CI 上应显著更快**——我没在 CI 上跑过，
  这句是**未验证的推测**。

## 实机运行记录

### 3.1 先红后绿（红输出存档在 `.scratch/turn-rewind/`）

| 轮次 | 命令 | 结果 | 存档 |
|---|---|---|---|
| 红 1 | `pytest -q -p no:cacheprovider tests/test_assistant_turn_rewind.py` | `ERROR ... ImportError: cannot import name 'turn_rewind'`，`1 error in 1.13s` | `red-01-missing-module.txt` |
| 红 2（实现后首轮） | 同上 | `5 failed, 18 passed in 46.51s` | `red-02-first-run.txt` |
| 红 3 | 同上 | `3 failed, 20 passed in 44.02s` | `red-03-second-run.txt` |
| 红 4 | 同上 | `3 failed, 20 passed in 42.59s`（同一批） | `red-04-third-run.txt` |
| 绿 | 同上 | **`23 passed in 32.94s`** | `green-01.txt` |

红 2/3/4 暴露的是**真问题**（不是改测试迁就实现）：

1. `Path.read_text` 让 1000 条捕获要 15.7 s（§2.2）→ 改成读字节 + 一批只落一次计数器。
2. `snapshot_turn` 对**目录**也报 `ok=True`（条目写了、副本没有）→ 改成"有条目但没副本"
   一律计入 `failed` 并带原因码（不静默）。
3. 幂等键设计错了：第一版用 `seq-key` 当文件名，**同一路径第二次捕获会写出新条目**，
   "改前那份"被后来的"中途状态"顶掉 → 改成 `<key>.json` / `<key>.bin`（`key` 是路径
   摘要），顺序按条目 mtime 排；用例 `test_first_pre_image_wins_within_one_turn` 就是
   为这条 bug 写的。
4. **测试自己有两处写错**（暴露后改的是测试，理由逐条）：① `confirm_delivery` 之前没先
   `note_generation_terminal`，`derive_delivery` 判 `journal_generation_missing`（这是既有
   journal 的正确行为，我的用例少了一步）；② `delete_journal` 在 journal 目录不存在时
   返回 `False`（既有语义），用例没先建 journal。
5. 内存用例**必须换进程量**：`tracemalloc` 峰值是进程级的，同进程前面的用例把读数从
   0.7 MB 抬到 **4.6 MB**（实测，`tracemalloc.take_snapshot().statistics("lineno")` 的
   top 是一条 `pathlib` 分配，与本模块无关）。改成真实子进程（`subprocess.run` +
   `PYTHONPATH`）后读数稳定在 1.6–1.7 MB。

### 3.2 变异检验（证明用例真的会咬）

`s .scratch/turn-rewind/mutate.py` 对实现做 4 处定向破坏，每次都**只跑相关用例**，跑完
立刻从 `.scratch/turn-rewind/turn_rewind.good.py` 恢复（输出存 `mutation-evidence.txt`）：

| 变异 | 破坏点 | 结果 |
|---|---|---|
| M1 | 淘汰顺序反过来（最新先丢） | `1 failed, 4 passed` — `test_eviction_drops_the_oldest_payload_and_says_unrecoverable` ✓ |
| M2 | 恢复前不比内容摘要（外部改动也会被覆盖） | `2 failed, 3 passed` — `test_restore_refuses_when_the_file_changed_after_the_turn` + `test_created_file_kept_when_user_edited_it_after_the_turn` ✓ |
| M3 | 重复捕获覆盖"改前"那份 | `1 failed, 4 passed` — `test_first_pre_image_wins_within_one_turn` ✓ |
| M4 | 没有改后状态也照恢复 | `1 failed, 4 passed` — `test_unsettled_turn_is_refused_instead_of_guessing` ✓ |

> M1 第一版**没咬住**（先写的那条用例在"上限逼着全丢"的情形下两种顺序结局相同——典型的
> 自欺测试）。重写成"上限刚好只够淘汰一轮"、并断言"中间那一轮不受影响"，才真正区分顺序。

### 3.3 命令与真实输出

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_turn_rewind.py tests/test_assistant_turn_journal.py \
    tests/test_agent_write.py tests/test_architecture.py
........................................................................ [ 38%]
........................................................................ [ 77%]
..........................................                               [100%]
186 passed in 63.66s (0:01:03)
exit=0
```

（这是**交付物上**的最后一次运行，存档 `.scratch/turn-rewind/acceptance-final2.txt`；
同一条命令在开发中跑过两次：`186 passed in 55.24s` 与 `186 passed in 67.09s`——
本机同时还有别的批次在跑基准，同一份代码的墙钟差异就来自机器争用，不是代码变化。）

```text
$ python -m ruff check pet/assistant/turn_rewind.py pet/assistant/turn_journal.py tests/test_assistant_turn_rewind.py
All checks passed!
```

性能（`QT_QPA_PLATFORM=offscreen python .scratch/turn-rewind/bench.py`）：

```text
snapshot 1 file (8 KB)           n=30 mean=24.7ms p50=26.5ms max=33.9ms
settle+close 1 file              n=30 mean=48.7ms p50=48.4ms max=54.7ms
restore 1 change                 n=30 mean=19.8ms p50=19.8ms max=24.3ms
3-file turn: snapshot+settle=101.9ms restore=30.1ms ok=True restored=2
turn dir: 9 files, 9951 bytes on disk (t-3files)
caps: file=8 MiB turn=24 MiB total=96 MiB turns=12 changes/turn=1024
```

IO 基线（`python .scratch/turn-rewind/probe_io2.py`）：

```text
Path.read_text               1.52 ms/file
open(rb).read()              0.12 ms/file
```

内存（`QT_QPA_PLATFORM=offscreen python .scratch/turn-rewind/mem_evidence.py`）：

```text
{"entries": 1000, "content_bytes": 8192000, "disk_blob_bytes": 8192000,
 "tracemalloc_peak": 1717615, "tracemalloc_retained": 1634406,
 "rss_before_kb": 23988, "rss_after_kb": 25640, "rss_delta_kb": 1652,
 "capture_s": 6.42, "settle_s": 11.56, "list_s": 9.11}
```

**用户可见行为**（`QT_QPA_PLATFORM=offscreen python .scratch/turn-rewind/demo.py`，完整
输出存 `.scratch/turn-rewind/demo-output.txt`）：

```text
改前： {'报告.md': '<不存在>', '配置.txt': '改前的配置\n', '旧稿.txt': '会被删掉的旧稿\n'}
快照： SnapshotReport(ok=True, captured=3, ... bytes_stored=40 ...)
收口： SnapshotReport(ok=True, captured=0, existing=0, settled=3, failed=0, ...)
改后： {'报告.md': '# 本轮新写的报告\n', '配置.txt': '改后的配置\n', '旧稿.txt': '<不存在>'}

这一轮改了哪些文件（list_changes）：
  报告.md      create    可恢复=True  -
  配置.txt     overwrite 可恢复=True  -
  旧稿.txt     delete    可恢复=True  -

拒绝证据（用户在这一轮之后自己改过 → 不许覆盖）：
  ok=False code=rewind_target_changed reason=文件在这一轮之后又被改过，内容和快照对不上，没有覆盖
  文件内容仍是：'用户后来又手改了一行\n'

整轮回退（restore_turn）：
  ok=True restored=3 already=0 refused=0 failed=0
  回退后： {'报告.md': '<不存在>', '配置.txt': '改前的配置\n', '旧稿.txt': '会被删掉的旧稿\n'}

再调一次（幂等）： 3 项已是改前状态
快照落点：sessions\assistant\rewind\s-demo\t-demo（9 个文件 / 1971 字节）
```

**为什么本批没有截图**：这一批不含任何像素（无 UI、无 QSS、无对话框），没有可截的界面。
按纪律这一条不能靠沉默：可截的东西一个都没有，所以给的是上面这段真实 API 的端到端输出
（创建/覆盖/删除 → 列 → 拒绝 → 回退 → 幂等），而不是拿别的窗口冒充。

### 3.4 没有做的验证

* **全量 pytest 没跑**：同树（`dsh-pet-wt-*`）还有别的批次在跑各自的基准，机器争用会把
  两类读数都做废；本批按任务书的验收面（新用例 + journal + agent_write + architecture）
  加 §3.3 的 ruff 门。**这是本报告最大的验证缺口**。
* **真机 `python -m pet` 没跑**（任务书禁止：会写用户配置、联网、拉托盘）。本批不与 UI
  相接，跑它也只能证明"没崩"，证明不了本模块的任何行为。
* **`fs_undo` 与本模块同时存在时的行为**没有实测——因为本批**没有接线**（§4）。两者是
  两条独立的账，不会互相覆盖文件；同时用会不会产生"撤了两次"的观感问题，要等接线后
  的批次专门验。

## §4 下一批接 UI 需要哪三处改动（逐处给文件 + 段落）

1. **写侧捕获 + 收口（内核接线，必须先做）**
   * 文件：`pet/chat/agent_write.py`，`write_tools()`（第 1952 行起）里四把工具
     `fs_write`/`fs_edit`/`fs_undo`/`fs_move` 的 `handler` 闭包，以及它们真正落盘的三个
     函数 `_write_file()`、`_move_under_lock()`（第 1730 行起）、`_drop_published_target()`
     （第 487 行附近）——**在 `tx.checkpoint(...)` 前后各挂一次**：
     写前 `rewind.snapshot_turn(cfg, sid, tid, [target])`，写后
     `rewind.settle_turn(cfg, sid, tid, [target])`。
   * 注入路径与 `turn_journal` **完全同形**：`pet/assistant/turn.py::prepare_turn`
     第 734–760 行那段 `journal = turn_journal.TurnJournal(...)` 旁边再建一个绑定对象，
     经 `AgentRuntime`（`pet/chat/agent_tools.py:1893`，**它已经有 `turn_uid` 和
     `session_id` 两个字段**）传进 `agent_registry`，再由 `agent_registry`
     （第 1990 行 `tools.extend(write_tools(write_root, roots))`）把 `rewind` 传给写工具。
   * 收口：`pet/assistant/turn.py` 里 provider 生成结束的那一处（与
     `journal.note_generation_terminal` 同一段）调 `settle_turn(..., close=True)`。
2. **面板一条命令**
   * 文件：`pet/assistant/panel.py`，`retry_last_turn()`（第 3872 行）旁边新增
     `rewind_last_turn()`：`turn_id` 就是 `plan.user_message.message_id`（与 journal
     同一个 id），先 `list_changes()` 渲染清单，再 `restore_turn()` 执行。
   * 失败文案不要另写：`RestoreReport.reason` 已经是逐条中文原因（`REASONS` 是唯一份），
     挂到 A6 那条**持久问题行**（`_set_state` 的 `problems` 键表，键名建议 `rewind`），
     不要弹确认框——用户明确不喜欢"动不动弹确认框"。
3. **回合卡片上的入口**
   * 文件：`pet/assistant/cards.py`，`TurnCard`：在第 938 行 `retry_requested = Signal()`
     旁边加 `rewind_requested = Signal()`，在第 1087 行 `self.retry_button` 旁边加一枚
     `撤回这一轮` 按钮（`variant="primary-small"` 之外的次要样式，避免与"重试"抢视觉）；
   * 接线在 `pet/assistant/panel.py:3663`（`bubble.retry_requested.connect(...)` 那一行）
     旁边 `bubble.rewind_requested.connect(self.rewind_last_turn)`。
   * 注意：`cards.py` 属于 A 系列 UI 令牌语言，新按钮要复用现有 token，不要新造颜色。

## §5 未做 / 已知限制

1. **没接线**：内核好了，但**一个工具写文件时还不会自动快照**——本批的用例和演示都是
   直接调 API。接线在 §4，属下一批。
2. **回合没收口就不给恢复**：崩溃（进程被杀）后没有"改后状态"，本模块**拒绝**恢复该轮
   并说明原因（`rewind_unverified`），而不是猜"现在这份就是那一轮写的"。这是判断，不是
   遗漏：猜错就会覆盖用户在崩溃之后手改的内容。下一批按 §4.1 在**每次写之后立即**
   `settle_turn`，就能把"崩在两次工具之间"这个窗口关掉。
3. **目录/链接/超限文件不抄副本**：只留条目与原因（`rewind_unsupported` /
   `rewind_too_large`）。整目录移动（`fs_move` 只搬单文件）不在覆盖范围。
4. **不保留文件权限/ACL/属主**：只恢复字节与 mtime。属主/ACL 在 Windows 上要
   `CopyFile` 级别才能保，风险与收益不对等。
5. **同一路径在一轮里被多次修改**只记一条（第一次改前）。"回到第 3 次修改之前"需要
   逐次版本，属更后面的增量处理能力。
6. **快照位置在配置目录**（`sessions[-inst]/assistant/rewind/`），不在工作区：好处是
   不往用户目录里丢东西、与 journal 同口径隔离；代价是跨盘时复制要过盘（副本本来就
   是复制，影响有限）。
7. 条目里**存了绝对路径**（没有它就无法恢复）。这与 journal "不复制路径"的纪律冲突，
   但 recovery 的对象就是文件本身；路径只落在用户自己的配置目录下，不进审计、不进会话正文。

## §6 别的批次可能踩到的冲突点

1. **`pet/assistant/turn_journal.py` 被改了两处**（+39/−2）：`rewind_dir()` 与
   `delete_journal()` 末尾的清理。同树其它批次若也在改这个文件，**冲突点在
   `journal_path()` 之后（新增函数）与 `delete_journal()` 的 return 之前**；`__all__`
   两次加词。
2. **`delete_journal()` 的语义扩了一点**：它现在还会删 `<assistant_root>/rewind/<session>/`。
   任何断言"删会话后目录里还剩什么"的用例，如果会话里有过快照，必须把新目录算进去
   （既有用例里没有这种断言，本批跑过 `test_assistant_turn_journal.py` 全绿）。
3. **`rewind/` 是 `assistant_root` 下新增的一个**目录**（与 `journal/`、`work/`、`plan/`、
   `supplements/` 同级）。任何"枚举 assistant 根目录"的代码都要跳过它——本模块的目录名
   都是 `_SESSION_ID_RE` 合法的，但语义上它不是会话。
4. **`pet/chat/agent_write.py` 下一批会被改**（§4.1）。如果在那一批之前有人动
   `_write_file`/`_move_under_lock`/`_drop_published_target`，请把本报告的 §4.1 带上，
   否则会产生两套"写前/写后"钩子。
5. **性能口径**：本机对"新建小文件 + 首次读"的单价（2–8 ms）比常见机器贵得多，任何用
   "1000 个小文件"做的性能/内存用例都会在这台机器上很慢（本批那条 30–37 s）。做同类
   用例的人要么换进程量内存（避免污染），要么把条数降到机器能承受的量——**别拿本机的
   绝对耗时当 CI 预算**。
