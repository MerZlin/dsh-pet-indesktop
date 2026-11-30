# PR 报告：记忆模块热/温/冷三层 + 多时间尺度纪要（2026-10-30）

**一句话结论**：记忆从「四层 + 一张全局权重」变成 **热/温/冷三档有名字的合同 + 日/周/月三档带原始回合指针的纪要索引**；热段与纪要段的注入预算是写死的硬上限（600 + 300 字符，一次对话记忆注入总量 1500），库涨到 1000 条时热段长度与 10 条时**逐字符相同**；淘汰判据从「日期 + 权重」改成「四档（冷 → 一次性 → 普通事实 → 受保护）× 按**真实命中**衰减的权重」，所以「旧」本身不再是删除理由；纪要摘要可以被删掉而不丢任何内容——**指针指回原始会话文件，摘要是派生数据**。

纯后台：**零新增设置项、零新增可见 UI、零新增偏好键、`pet/assistant/settings.py` 一个字节没动、零新增依赖**。`pet/chat/memory_recall.py` 也是**逐字节未改**（md5 与动手前基线相同）。

---

## 修改文件说明

### 0. 边界（先找全文件）

```
$ rg -ln "memory|fact|lesson|topic|importance|journal" pet/     # 96 个文件
$ rg -ln "memory" tests/                                        # 84 个文件
```

按职责收窄后，真正属于「记忆存储 / 检索 / 纪要」这条线的只有 6 个文件：

| 文件 | 职责 | 本批 |
|---|---|---|
| `pet/chat/memory.py` | 落盘、四层、锁、dream 事务、注入快照 | **改** |
| `pet/chat/memory_recall.py` | BM25、权重因子、热档分类、召回渲染 | **未改**（md5 相同） |
| `pet/chat/memory_dream.py` | 后台整理（合并/归档/裁决/轮换） | 未改 |
| `pet/chat/memory_extract.py` | 回复后提炼（ops） | 未改 |
| `pet/chat/memory_tiers.py` | 三层合同 / 四因子 / 淘汰档位 | **新增** |
| `pet/chat/memory_digest.py` | 日/周/月纪要 + 指针 + 温冷分档 | **新增** |

同名的 `pet/memory_trim.py`（进程工作集回收）与 `pet/proactive/memory.py`（主动搭话记忆）是**另外两件事**，本批一个字都没碰。

边界确认（都是空输出）：

```
$ rg -n "config\.get|config\.set|settings\.py" pet/chat/memory_tiers.py pet/chat/memory_digest.py
$ rg -n "PySide|QWidget|QLockFile|QtCore"      pet/chat/memory_tiers.py pet/chat/memory_digest.py
$ find pet/assistant -newer <基线文件> -name "*.py"    # 只有别的代理在改的 settings.py / task_log.py
```

### 1. `pet/chat/memory_tiers.py`（新增，348 行）

三层合同 + 四因子召回 + 淘汰档位，纯函数、零 Qt、零 I/O。

* **三层**：`tier_of()` 就是 `memory_recall.heat_tier`（同一个判断），只是给了它一个
  可读入口。热 = `user` 层（对话 user 快照）+ 手钉 `lesson`（agent planner 静态手册）
  ——这两个是代码里**真实存在**的两处恒定注入落点；温 = `fact`/`topic`/自动 lesson
  按需命中；冷 = 已归档 / 未决冲突落败方，**任何注入段都看不到**。
* **`render_hot_block()`** 是热段的唯一入口（实现仍是 `render_user_snapshot`，同一预算）。
* **四因子** `warm_factors()`：`score = 相关性 × 重要性 × 时间衰减 × 有效命中 × 冲突折扣`。
  `score` 与 `score_entry()` 返回值**逐值相等**（用例比对），相关性公式仍只有
  `score_entry` 里那一份；这里只是把同一个乘积拆成四个有名字的因子。
* **淘汰档位** `eviction_bucket()` / `eviction_weight()` / `eviction_key()`：
  0 冷 → 1 一次性（非手钉 topic）→ 2 普通事实 → 3 受保护（manual/lesson/user）。
  淘汰权重用 `last_hit_at`（没有才退到写入时间）算衰减，**不看 `created_at` 年龄**。
* `is_priority_protected()` 从 `memory.py` **搬过来**（判据只能有一份），
  `memory.py` 保留同名私有导入，既有调用点与用例的导入路径一字不变。
* `cold_entries()` / `lookup()`：冷层回查能力（按 id 或按查询），归档不注入但查得到。

### 2. `pet/chat/memory_digest.py`（新增，707 行）

日/周/月纪要的生成、存储、温冷分档、渲染与**指针解析**。纯 stdlib，零 Qt，零网络，**零 LLM 调用**。

* 落盘 `<角色目录>/.memory-digest/digests.json`——**子目录**（与 `.dream/` 同理由：
  同级 `*.json` 会被 `SessionStore.list()` 当成会话枚举）。没有纪要时**连目录都不建**。
* 每条纪要强制带：`turn_refs`（`session_id`/`message_id`/`role`/`created_at`）、
  `period_start`/`period_end`（日历档）+ `covered_from`/`covered_to`（这批回合真实首末时间）、
  截断状态 `refs_total`/`refs_truncated`/`summary_truncated`。
* `resolve_turn_refs()` 顺着指针回原始会话文件取原文；**找不到就 `found=False` + 空内容**，绝不编。
* `DigestStore.refresh()` 从同级会话文件增量刷新；三个硬上限（24 个文件 / 2 MB 单文件 /
  4000 条消息）保证刷新成本只跟活跃会话有关。
* 摘要是**确定性抽取式**（用户侧回合优先，每轮 32 字、整条 64 字），不调模型：可离线、
  可重复、零成本，代价是有损——所以才必须带指针。

### 3. `pet/chat/memory.py`（改，2371 → 2413 行，**净 +42**；`diff -u` 为 +76 / −36）

| 改动 | 为什么 |
|---|---|
| 新增 3 行 import（`memory_digest`、`memory_tiers`） | 三层合同与纪要段的接入点 |
| `_is_priority_protected` 的函数体换成对 `memory_tiers` 的委托（−16 行 docstring 迁走） | 判据只能有一份，两份判据迟早漂移 |
| `_enforce_limits`：淘汰键换成 `memory_tiers.eviction_key`（局部 `eviction_key` 删除） | 淘汰从两档变四档，且不再看创建时间年龄 |
| `MemoryPayload` 新增 `digest_text` 字段 | 让调用方/用例能分别量热段与纪要段各占多少预算 |
| `memory_payload()` 把温层纪要拼进 `text` 尾部 + 新增 `_warm_digest_block()` | 纪要要真的进注入，否则就是死代码；没有纪要目录时拼出空串，逐字节回到旧行为 |
| `_HitWriteQueue`：新增 `_forced_batch` / `_last_digest_refresh` / `_maybe_refresh_digests()` | 纪要刷新的**唯一**触发点，复用已有的命中写盘 daemon 线程（零新增线程） |

**没有改**：`MAX_ENTRIES`(100) / `MAX_TOTAL_CHARS`(4000) / `MAX_ENTRY_CHARS`(500) / `INJECT_CHAR_LIMIT`(1200)，
以及四层名、锁纪律、凭据闸、dream 事务、软封存语义。

### 4. `tests/test_memory_tiers.py`（新增，628 行，27 条用例）

覆盖六组要求：热层恒定与总量上限、温层四因子排序、冷层不注入但可查回、
纪要的指针/覆盖/截断与「删摘要仍能取回原文」、淘汰四档与长期事实保护、
改口优先（注入 + 淘汰两个方向）、向后兼容。文件头 docstring 逐条写明它钉的是哪条合同。

### 5. 既有断言改写：**0 处**

`diff -u` 对基线是 **+76 / −36**（净 +42），其中**没有一行**是测试断言；
`tests/` 下本批只**新增**了 `tests/test_memory_tiers.py`，既有测试文件一个字节都没改
（`test_memory_weighting.py` / `test_memory_dream_*.py` / `test_chat_memory.py` 全部原样通过）。

### 6. 新增/删除文件汇总

| 文件 | 状态 | 行数 |
|---|---|---|
| `pet/chat/memory_tiers.py` | 新增 | 348 |
| `pet/chat/memory_digest.py` | 新增 | 707 |
| `tests/test_memory_tiers.py` | 新增 | 628 |
| `pet/chat/memory.py` | 改 | 2371 → 2413（净 +42） |
| `docs/PR-REPORT-MEMORY-TIERS-2026-10-30.md` | 新增 | 本文件 |
| `docs/INDEX.md` | 改 | +1 行 |

零删除文件。四个骨架行预算文件（`app.py` / `overlay_shell.py` / `chat/widgets.py` /
`modern_settings_dialog.py`）**一行未动**，`tests/test_architecture.py` 的
`test_c_line_structural_line_budgets` 通过。

---

## 性能分析

**环境**：本机 Windows，Python 3.13.7，`QT_QPA_PLATFORM=offscreen`，单进程单线程测量，
无网络、无其他测试同时跑（并发跑会把数字读虚高，第一次就是这么读歪的）。
脚本 `/d/dsh-pet-wt-cpu/.scratch/mem-tiers/perf.py`，完整输出存档
`.scratch/mem-tiers/perf-final.txt`，运行：

```
$ QT_QPA_PLATFORM=offscreen python .scratch/mem-tiers/perf.py
```

`REPEATS=30`（纪要生成 10 次，因为它是一次 80 ms 级的操作），取中位与 p95。
下表是**同一次运行**的数字（跨运行浮动见每节末尾；三次运行的极值都列出来，
不挑好看的那个）。

### 1. 用户要求的三项实测

| 动作 | 库规模 | 中位 | p95 | 三次运行中位区间 |
|---|---:|---:|---:|---:|
| **召回一次**（`recall`：整库打分 + 相对门槛 + top-3 + 渲染） | 100 条 | **142.324 ms** | 153.075 ms | 136.9 – 143.2 |
| | 1000 条 | **294.745 ms** | 312.292 ms | 294.7 – 313.1 |
| **注入一次**（`memory_payload`：热段 + 纪要段） | 100 条（= 生产上限） | **8.563 ms** | 10.096 ms | 8.6 – 9.4 |
| | 1000 条（超限库） | **121.484 ms** | 131.871 ms | 120.5 – 124.0 |
| **纪要生成一次**（`DigestStore.refresh`：读 24 个会话文件 / 1440 回合 → 9 条纪要 + 合并 + 轮转） | — | **75.933 ms** | 78.517 ms | 75.9 – 86.2 |

1000 条库的 `memory_payload` 成本拆解（同进程，n=20）：

| 子步骤 | 中位 |
|---|---:|
| `load()`（含对无 keywords 条目现算 bigram） | 19.302 ms |
| `load_decisions()`（mtime+size 缓存命中） | 0.057 ms |
| `render_user_snapshot()`（排序 + 冲突两两扫描 + 渲染） | **99.754 ms** |
| `_warm_digest_block()`（本批新增） | **0.091 ms** |

→ **1000 条那 121 ms 里 100 ms 是 `render_user_snapshot`，本批一行没改它**
（`memory_recall.py` md5 与基线相同）。生产库受 `MAX_ENTRIES=100` 约束，
对应上表 8.6 ms 那一行；1000 条只出现在被手改过或历史超限的文件上。

### 2. 注入预算上限（硬上限，实测）

| 段 | 硬上限（字符） | 实测最坏情况 |
|---|---:|---|
| 热层恒定段 `HOT_CHAR_LIMIT` | **600**（= 既有 `USER_CHAR_LIMIT`，未放宽） | **502**（400 条 100+ 字的 user 条目） |
| 近期纪要段 `DIGEST_WARM_CHAR_LIMIT` | **300** | **285**（3 条满长摘要） |
| 温层命中段 `WARM_CHAR_LIMIT` | **600**（= 既有 `RECALL_CHAR_LIMIT`，未放宽） | ≤600（top-3 + 段尾提示预留） |
| **一次对话的记忆注入总量** `INJECT_TOTAL_CHAR_LIMIT` | **1500** | **993**（热 559 + 纪要 285 + 温 149） |

**不随历史增长**由两条用例钉住，不是靠估：
`test_hot_block_length_is_constant_from_10_to_1000_entries` 构造 10 条与 1000 条两套库，
断言两份注入段**等长**且 ≤600；`test_warm_digest_block_is_bounded_even_with_many_digests`
拿 200 条纪要断言纪要段长度与只给 30 条时**相同**。

### 3. 稳态开销与新增路径

| 路径 | 触发频率 | 实测成本 |
|---|---|---|
| 纪要段读取 + 渲染（每轮注入） | 每轮对话 1 次 | **0.135 ms**（有纪要，n=30，p95 0.154）/ 0.091 ms（无纪要，一次 `stat`） |
| 纪要刷新（后台 daemon） | **≤ 1 次 / 30 分钟**（`DIGEST_REFRESH_SECONDS=1800`） | 75.933 ms |
| 淘汰键（每次淘汰一条算一次） | 只在库超限时 | 新 **11.1 µs/条**，旧 **13.9 µs/条**（成对，200 条 × 50 轮）→ **−20.1%** |

成对 A/B 印证纪要段落在噪声里：同一份数据同进程，`memory_payload` 有纪要 120.578 ms /
无纪要 119.883 ms（差 **+0.695 ms**），但这一对差值在 1000 条库上跨轮会翻符号
（三次运行分别是 +4.613 / −4.834 / +0.695 ms），所以**以独立的
`_warm_digest_block()` 0.135 ms 为准**，不用差值报收益。

* **新增系统调用 / 网络 / 线程**：网络 0；线程 **0 个新增**（复用已有的
  `chat-memory-hit-write` daemon）；系统调用 = 每轮 1 次 `stat`（+ 命中缓存时 0 次读）、
  每 30 分钟 1 次「读 ≤24 个会话文件 + 原子写 1 个 json」。
* **内存**：`digests.json` 实测 9 条 = **75 293 字节**；`DIGEST_HARD_MAX=240` 条是硬上限，
  每条最多 40 条指针，按此推算上界约 **2 MB 级**（本条是**估算**，只测到 9 条这个点）。
  进程内新增一张 mtime+size 读缓存（每条记忆路径 1 项，按角色/实例计，量级同已有的
  `_HIT_QUEUES`），无累积增长（每次覆盖）。
* **新增磁盘写入**：只在后台 daemon 里、且只在真有新回合时；`save([])` 与空
  `refresh()` 都是**零写**（不建目录）。

---

## 实机运行记录

### 1. 先红（实现前）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_memory_tiers.py
tests\test_memory_tiers.py:35: in <module>
    from pet.chat import memory_digest as digest
E   ImportError: cannot import name 'memory_digest' from 'pet.chat'
1 error in 1.24s
```
（存档 `.scratch/mem-tiers-red/red-01.txt`）

第二红：模块建好但常量与语义未自洽时——

```
$ ... tests/test_memory_tiers.py
E   AttributeError: module 'pet.chat.memory_tiers' has no attribute 'DIGEST_WARM_CHAR_LIMIT'
E   AssertionError: assert '2026-10-28T17:30:00+08:00' == '2026-10-28T09:30:00+00:00'
2 failed, 24 passed
```
（存档 `.scratch/mem-tiers-red/red-02-after-impl.txt`。两个都是真问题：预算常量没在合同层
导出；指针里的时间戳被换成了别的时区表示——指针必须原样指回盘上那串。）

第三红（实测踩出来的**真缺陷**）：摘要上限 400 字符、纪要段上限 300 字符，于是
`render_digest_block()` **恒返回空串**——纪要生成了却永远进不了注入段，而且不报错。
修法是让两个常量自洽（摘要 64 字），并补一条用例
`test_a_max_length_summary_still_fits_the_warm_block` 把这条自洽性钉死。

### 2. 转绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_memory_tiers.py
27 passed in 3.17s
```

### 3. 验收（全部 memory 相关文件 + 骨架预算）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_memory.py tests/test_memory_recall.py tests/test_memory_weighting.py \
    tests/test_memory_dream.py tests/test_memory_dream_store.py tests/test_memory_dream_inject.py \
    tests/test_memory_dream_schedule.py tests/test_memory_dream_ui.py \
    tests/test_memory_prereq_fixes.py tests/test_memory_v2c_semantic.py \
    tests/test_memory_v2d_quality.py tests/test_memory_bench_v2d.py \
    tests/test_memory_tiers.py tests/test_chat_memory_extract.py tests/test_memory_trim.py \
    tests/test_settings_memory.py tests/test_architecture.py \
    --deselect tests/test_memory_dream_inject.py::test_g1_baseline_contains_v440
630 passed, 1 deselected in 80.55s (0:01:20)
```

**一条环境阻塞项（不是本批造成的）**：
`tests/test_memory_dream_inject.py::test_g1_baseline_contains_v440` 会 `subprocess`
调 `git merge-base`，而 `D:/dsh-pet-wt-cpu` 与 `D:/dsh-pet-wt-pipe` **都没有 `.git`**：

```
$ cd /d/dsh-pet-wt-pipe && ... pytest -q tests/test_memory_dream_inject.py::test_g1_baseline_contains_v440
E   AssertionError: fatal: not a git repository (or any of the parent directories): .git
E   assert 128 == 0
1 failed in 2.12s
```

在没有本批任何改动的 `pipe` 树上同样红，所以它是**工作树形态**导致的，与本批无关；
报告里如实列出，没有删断言、没有改测试。

### 4. ruff

```
$ python -m ruff check pet/chat/memory_tiers.py pet/chat/memory_digest.py pet/chat/memory.py tests/test_memory_tiers.py
All checks passed!
```

### 5. 未做到 / 需要下一批的事

1. **没做真机观感验证**。记忆是纯后台模块，本批零新增可见 UI，也没有可截图的界面；
   「纯静默」这条因此是**结构性保证**（零新增设置项/控件/偏好键，`rg` 证据在 §0），
   不是靠截图证明的。
2. **纪要摘要不是模型生成的**。本批用确定性抽取式压缩（离线、可重复、零成本），代价是
   可读性不如模型改写。要换成模型摘要需要动网络与成本，且必须保留同一套指针字段。
3. **「随对话变长而线性变长」只在注入侧被证明**。注入侧有硬上限与用例；但**纪要库本身**
   会随聊天天数增长（`DIGEST_KEEP_PER_SCALE` 轮转成冷层，`DIGEST_HARD_MAX=240` 才真删），
   这是"归档不删"这条要求的直接后果，不是泄漏。
4. **纪要刷新的 30 分钟节流首次生效时间**没有专门的时序用例（`_maybe_refresh_digests`
   只在非强制冲刷的后台批上触发，构造真实去抖要等 60 s，属于"写时序测试 = CI 优先纪律"
   那一类，本批按 `AGENTS.md` 的 CI 成本纪律不引入）。它的幂等性与零副作用由
   `test_digest_refresh_is_idempotent_and_never_touches_sessions` 直接钉住。
5. **三条边界没测**：跨月/跨年边界（`period_of` 的月份进位只有一条 32 天的实现、
   没有专门的 2 月/12 月用例）、DST 时区跳变、超过 240 条纪要后的硬删除路径。

### 6. 验收原始输出

* 完整日志存档：`.scratch/mem-tiers-red/green-02.txt`（deselect 版）、
  `.scratch/mem-tiers-red/green-03-with-git-test.txt`（不 deselect 版 + 报告纪律测试）。

**（a）带 `--deselect` 的验收跑**（把环境阻塞项排除后）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_memory.py tests/test_memory_recall.py tests/test_memory_weighting.py \
    tests/test_memory_dream.py tests/test_memory_dream_store.py tests/test_memory_dream_inject.py \
    tests/test_memory_dream_schedule.py tests/test_memory_dream_ui.py \
    tests/test_memory_prereq_fixes.py tests/test_memory_v2c_semantic.py \
    tests/test_memory_v2d_quality.py tests/test_memory_bench_v2d.py \
    tests/test_memory_tiers.py tests/test_chat_memory_extract.py tests/test_memory_trim.py \
    tests/test_settings_memory.py tests/test_architecture.py \
    --deselect tests/test_memory_dream_inject.py::test_g1_baseline_contains_v440
630 passed, 1 deselected in 80.55s (0:01:20)
```

**（b）同一批文件不 deselect、并加带 `tests/test_pr_report_discipline.py`**：

```
1 failed, 1018 passed in 88.55s (0:01:28)
FAILED tests/test_memory_dream_inject.py::test_g1_baseline_contains_v440
```

唯一那条红就是上面分析过的 `git merge-base` 环境阻塞项；`tests/test_architecture.py`
（含 `test_c_line_structural_line_budgets`）与 `tests/test_pr_report_discipline.py`
（本报告的四个标题 + 索引登记）全部通过。
