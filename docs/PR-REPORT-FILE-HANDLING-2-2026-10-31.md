# 文件处理补两个洞：包内成员工具（`fs_archive_member`）+ `fs_read` 认无 BOM UTF-16（2026-10-31）

上一批（[`PR-REPORT-FILE-HANDLING-2026-10-31.md`](PR-REPORT-FILE-HANDLING-2026-10-31.md)
「本批没做」）把文件处理五类边角补齐，留了两条自己点名的口子：

* **#5**：「`extract_member_text(path, name)` 是公开 API 且有用例，但**没有 agent 工具
  入口**」——模型不能点名抽包内成员，用户只能先解压再单独拖进来；
* **#8**：「`fs_structured.read_text_page` 走的是 `_candidate_ladder`……是下一批的事」
  ——`fs_read` 吃不到新的无 BOM UTF-16 探针，同一份文件按附件发进来能读、用工具读却
  得到「这不是文本文件（含 NUL 字节）」，「请先另存为 UTF-8」。

本批只做这两条。**不改 UI、不加偏好键/设置项、不引新依赖**（新代码全 stdlib）；
`pet/assistant/**`、`pet/chat/agent_progress.py`、`pet/agent_link/**`、
`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、`pet/chat/widgets.py`、
`pet/modern_settings_dialog.py`、`tests/test_architecture.py` **一字未动**（都是别的批次
在改/有行预算的文件）。

---

## 修改文件说明

本树（`D:/dsh-pet-wt-cpu`）不是 git 仓库：动笔前把 8 个文件 `cp` 到
`.scratch/p5-baseline/`，下面的增删行全部来自 `diff -u 基线 现文件`。

### 改动文件

| 文件 | 增删 | 行数 | 改的是什么 |
|---|---|---|---|
| `pet/chat/agent_tools.py` | **+148 / −0** | 2582 → 2745 | 新工具 `fs_archive_member`（handler + 结果渲染 + `ToolSpec` 工厂 + 常量 + planner 提示一句 + `agent_registry` 末位挂载） |
| `pet/chat/fs_structured.py` | **+10 / −3** | 1709 → 1717 | `_candidate_ladder` 的「有 NUL」分支先过 `_utf16_without_bom`；docstring 同步 |
| `tests/test_tool_metadata.py` | **+6 / −0** | 628 → 634 | `TRUTH_TABLE` / `BUDGET_TABLE` 各补 `fs_archive_member` 一行 + 一条常量相等断言 |
| `tests/test_agent_tools.py` | **+4 / −1** | 1212 → 1215 | 「工具名元组」断言里插入 `'fs_archive_member'`（紧挨 `ask_user` 之前）+ 2 行注释 |
| `tests/test_agent_tools_loop.py` | **+3 / −1** | 522 → 524 | 同上（planner 真实 `tools` 列表那条） |
| `docs/INDEX.md` | **+1 / −0** | 478 → 480（含另一批同时追加的 1 行）| 「PR 报告存档」段一行 |

### 新增文件

| 文件 | 行数 | 内容 |
|---|---|---|
| `tests/test_agent_archive_member.py` | **496 行 / 36 条用例** | 本批的全部用例（工具面 + `fs_read`/`fs_document` 编码面） |
| `docs/PR-REPORT-FILE-HANDLING-2-2026-10-31.md` | 本文件 | — |

### 1.1 `fs_archive_member`：能力面与围栏逐条对齐既有那一套

| 项 | 取值 / 做法 | 依据 |
|---|---|---|
| 参数 | `path`（必填）、`member`（必填）、`offset` / `limit`（可选分页） | `path`+`member` 是任务要求的最小面；分页是"一页多大"的硬需要（见 §2） |
| 读根围栏 | `resolve_in_roots(args['path'], roots, alias_roots=roots)` | 与 `fs_read`/`fs_document` **同一个函数**：白名单 + realpath + 设备名 + 不泄露存在性；`alias_roots` 沿用"写工作区追加根不参与短名匹配" |
| 越界 | `ToolError(code='fs_outside_whitelist')` | 既有码，无新码 |
| 超时预算 | `timeout_s=FS_ARCHIVE_TIMEOUT_S = 60.0`（与 `FS_READ_TIMEOUT_S` 同档） | 一页最多读 800 KB 成员前缀，60 秒只拦"卡死" |
| 取消 | `cancel=tx.CANCEL_COOPERATIVE`，handler 里前后各一次 `tx.checkpoint('从压缩包里取成员正文前/后')` | 与 `_fs_read`/`_fs_list` 同一套（K5） |
| 审计 | **零改动**：走 `summarize_args` 通用口径（`path`/`member` 是普通字符串，截断 120 字） | 审计不新增分支就不可能有"第二套口径"；`member` 是文件名不是正文，与 `fs_read` 的 `path` 同级 |
| 结果预算 | `result_budget=RESULT_BUDGET_FS_ARCHIVE_MEMBER = 21000` | 分页型证据要容得下自己一页 20000 字 + 信封 + 元数据（与 `fs_read`/`fs_document` 同数） |
| 三件套声明 | `read_only=True` / `destructive=False` / `concurrent_safe=True` | 只读、不写盘、无共享可变状态 ⇒ 可并发；`destructive` 显然不成立 |
| 挂载点 | `agent_registry` 的**工具表末位**；**不进 `_fs_tools`** | `_fs_tools` 是**调度器**的装配面（`pet/scheduler/runtime.py:363` 直接调）——读压缩包不该变成定时任务的新能力，与 `fs_document` 同一个口径 |
| 落地 | **没有**：成员名里的 `../` 只当名字，任何字节都不写盘（用例把整棵树前后对比） | 压缩包模块的既有纪律 |

十二条失败路径各有自己的码，全部可照做：

`fs_no_path`（没给路径）/ `archive_no_member_name`（没给成员名）/
`fs_not_found`（压缩包不存在）/ `fs_is_directory`（给了目录）/
`archive_unsupported`（不是压缩包，或 7z/rar/bz2 这类读不了的，消息带"先解压软件解出来"）/
`archive_no_member`（包里没有这个名字，消息带模型给的那个名字）/
`archive_member_not_text`（成员不是文本，如 png）/ `archive_unreadable`（包损坏或加密）/
`fs_outside_whitelist`（越界）/ `fs_bad_offset`、`fs_bad_limit`、`fs_limit_too_large`
（分页参数，与 `fs_read` 同一个解析器 `_paging_args`）。

**截断标记怎么算（这是本批唯一有判断的地方）**：
`extract_member_text` 只回 `(文本, 是否读到上限)`，那是**读取侧**事实；"本页之后还有没有"
要另算：

```
has_more = truncated or len(text) > offset + len(page)
next_offset = none  if 到单次总上限(200000 字)  else  offset + len(page)
```

两件事必须分开——合成一件，就会出现"上一页正好用完这一段"被说成"已到末尾"；
到总上限时 `next_offset=none` + 一句"先解压出来再用 `fs_read` 分页读"，
**不会让模型对着同一个 offset 原地循环**（`fs_read` 的 `extract_capped` 就是这个教训）。
空成员与"offset 翻过头"也给两句不同的话（前者"是空文件"，后者"已到末尾"）。

### 1.2 `fs_read` 认无 BOM UTF-16：只补阶梯，不写第二套判定

`_candidate_ladder` 的「有 BOM / 二进制签名」两条分支一个字没动；只把原来的

```python
if b"\x00" in head:
    raise StructuredError("…没有 BOM 的 UTF-16 也按二进制处理…", code="fs_binary")
```

改成"先问探针、探针不认再拒"：

```python
if b"\x00" in head:
    detected = _utf16_without_bom(head)          # 与 decode_bytes 同一个函数
    if detected is not None:
        return ((detected[1], 0),)               # 只给一个候选，BOM 字节数 0
    raise StructuredError(…同原文案…, code="fs_binary")
```

为什么复用而不是新写：`decode_bytes`（附件链、`fs_document` 的小文件路径）已经认这一类，
工具侧再写一套判据就会重演"附件能读、工具读不了"的分裂——这正是 #8 的成因。
探针的三条保守判据（字节奇偶数 NUL + 少数侧 ≤25% + 首字符低字节非 0 + 严格解码 +
控制字符 <2%）**一个字没改**，所以两条已知边界原样保留：纯 CJK 无 NUL 的不猜、
首字符码位是 256 整数倍的不猜（`tests/file_corpus.py` 的 `utf16/no_bom.txt`）。

副作用（正面）：`fs_document` 的文本分支走的是**同一个** `read_text_page`
（`fs_structured.py:1166`），所以它也一起吃到这条探针——用例
`test_fs_document_shares_the_same_ladder` 钉住两个入口不分家。

### 1.3 既有断言改写（2 处，全部「改写不许删」，删除 0 处）

| 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `tests/test_agent_tools.py:737` | `assert registry.names == ('web_search', 'web_fetch', 'fs_read', …, 'schedule_resume', 'ask_user')` | 同一条断言，在 `'schedule_resume'` 与 `'ask_user'` **之间**插入 `'fs_archive_member'` | `build_registry` 的真实派发面多了一个工具。挂载点在 `agent_registry` 工具表**末位**，而 `ask_user` 由派发侧的 `build_registry` 追加在它之后（那一处注释写明"恒在末位"、且不搬），所以新工具落在 `ask_user` **之前**——既有 16 个名字的相对顺序一字未动 |
| `tests/test_agent_tools_loop.py:128` | `assert tool_names == ['fs_read', …, 'schedule_resume', 'ask_user']` | 同一条断言，同位置插入 `'fs_archive_member'` | 同上（这条走的是 provider 真循环里的 planner `tools` 列表） |

**新增**（不是改写）：`TRUTH_TABLE` / `BUDGET_TABLE` 各一行，
`test_m2_module_budget_constants_match_the_table` 里一条
`assert at.RESULT_BUDGET_FS_ARCHIVE_MEMBER == BUDGET_TABLE['fs_archive_member']`
（与那 9 条同族断言同一形状）。

### 1.4 关于「末位追加」这条约定，实测位置与理由

任务书说两条元组断言"是按末位追加的，请沿用末位"。实测的注册表顺序（`build_registry`，
`tests/test_agent_tools.py` RED 输出原文）是：

```
… 'schedule_resume', 'fs_archive_member', 'ask_user'
                                 ↑ 第 16 位（0 基 15）
```

即：**`ask_user` 仍是绝对末位**（它由派发装配点 `build_registry` 追加，注释与
`PR-REPORT-ASK-USER-2026-10-31.md` §5 都写明"恒在末位"，搬它要连 TRUTH_TABLE 一起改），
本批的新工具落在它之前、`agent_registry` 工具表的**末位**。没有把新名字塞进中间某族里，
也没有动任何一个既有名字的相对位置——这就是"沿用末位"能给出的最强形式。

### 1.5 未改动（看起来相关但故意没动）

- `pet/chat/attachment_archive.py`：`extract_member_text` / `list_members` 已经够用，
  **0 行改动**（少改一个文件就少一处三方合并面）。工具侧只用它的两个公开入口，
  连"包是不是炸弹"也不另判——读字节数封顶在 `_cap_bytes()`，炸弹防护照旧。
- `pet/chat/agent_progress.py`（别的批次在改）：新工具的播报 glyph/label 走默认值
  （`spec_for()` 的 `_OTHER_SPEC`），原因码人话同样是通用降级；下一批若要给它补一行
  就在那边补，本批不改。
- `pet/scheduler/**`：调度器能力面不变（新工具不进 `_fs_tools`），
  `tests/test_scheduler_runtime.py` 的"能力表 ↔ 真实可达工具"守卫 101 条全绿。

---

## 性能分析

口径：Windows 11 / Python 3.13.7 / `QT_QPA_PLATFORM=offscreen` / 每个数字 **9 次取中位 +
p90**（与上一批同法）。**主树同时在跑全量 pytest**，所以下面的绝对值只能横向比（本批内部
前后 / 两个入口之间），不能与上一批报告的数字直接拼。

### 2.1 「抽一个成员」的实测毫秒数（`registry.run('fs_archive_member', …)` 端到端）

含参数校验 + 围栏解析 + 解压 + 解码 + 结果渲染 + 审计，即模型真正付的那一笔：

| 场景 | 中位 (ms) | p90 (ms) | 备注 |
|---|---|---|---|
| zip（3 成员）抽一个小成员 | **1.22** | 1.47 | 常用路径，≈ 读一个 4 KB 文件 |
| zip（5000 成员）抽一个成员 | **18.65** | 20.06 | **不是本批引入**：`zipfile.ZipFile()` 解析 5000 条中央目录的固定成本（上一批实测 `list_members` 5000 成员 42.99 ms，那是"列全部"；这里只打开一次） |
| zip（98 万字成员）默认一页 20000 字 | **1.63** | 2.36 | 只读 `min(16 MiB, 20001×4+4 = 80008)` 字节，不按成员头声明的大小读 |
| `.tar.gz` 顺流取成员 | **1.26** | 1.46 | 一条解压流走一遍 |
| `.gz`（单成员） | **1.11** | 1.68 | |
| 成员不存在（失败路径） | **1.08** | 1.88 | 打开 + 一次 `getinfo` 就返回 |

### 2.2 分页的代价（越往后越贵，数字是量出来的）

每次换页都从成员开头重新取前缀（`extract_member_text` 只给前缀），所以 cost ∝ `offset`：

| `offset`（limit=20000，98 万字成员） | 中位 (ms) | p90 (ms) |
|---|---|---|
| 0 | 1.72 | 2.90 |
| 20000 | 2.05 | 2.39 |
| 100000 | 5.06 | 7.06 |
| 180000（撞到 20 万字总上限） | 5.82 | 7.45 |
| 60 万字成员 · `offset=180000` | 9.80 | 10.55 |

即最坏一页 ≈ 10 ms（读 ~800 KB 成员前缀 + 解压 + 解码）。这是**有意的**取舍：代价上界被
`FS_ARCHIVE_MEMBER_TOTAL_CHARS=200000` 钉死，到顶就 `next_offset=none` 并让用户解压出来
再 `fs_read`——不做"每页重解一次整包"的 O(n²)（`.tar.gz` 上那才是真的贵）。

### 2.3 无 BOM UTF-16 探针的价钱（只跑一次、只看 4 KiB）

| 场景（350 KB 文件、同样的正文） | 中位 (ms) | p90 (ms) |
|---|---|---|
| 无 BOM UTF-16LE（探针**要**跑） | **1.60** | 2.88 |
| 同一内容带 BOM（探针**不**跑） | 1.10 | 14.14 |
| 同样内容存成 UTF-8（整份解码路径，不同分支） | 1.90 | 11.47 |

中位差 **≈0.5 ms** 就是探针（`_utf16_without_bom` 只看前 4096 字节 + 一次严格解码）；
p90 被主树的全量 pytest 搅得很吵（14 / 11 ms），所以**只认中位差**。**没有 NUL 的文件
一分钱都不花**：探针挂在 `if b"\x00" in head:` 分支里，普通 UTF-8/GB18030 路径一行都没多
——与上一批 `decode_bytes` 的同一条做法，用例 `test_the_utf16_probe_costs_nothing_when_
there_is_no_nul_byte` 在附件侧已经钉过同一个形状。

### 2.4 各类上限（都写死在模块常量里，不是设置项）

| 上限 | 值 | 谁付的账 |
|---|---|---|
| 单页字符数 `FS_READ_MAX_CHARS`(= `FS_READ_PAGE_MAX_CHARS`) | 20000 | 一页正文 → 上下文 |
| 一个成员**总共**能读多少字 `FS_ARCHIVE_MEMBER_TOTAL_CHARS` | 200000 | 到顶 `next_offset=none` + 下一步 |
| 读取字节封顶 `MAX_ARCHIVE_MEMBER_BYTES` | 16 MiB | **不信成员头声明的大小**（本工具实际最多读 `200001×4+4 ≈ 800 KB`） |
| 墙钟 `FS_ARCHIVE_TIMEOUT_S` | 60 s | 与 `fs_read` 同档 |
| 结果预算 `RESULT_BUDGET_FS_ARCHIVE_MEMBER` | 21000 字 | 一页 20000 + 信封 + 元数据，容得下 `next_offset` |
| 包内成员数 / 声明解压总量 / `.tar.gz` 解压扫描 / 嵌套层数（**压缩包模块既有**） | 2000 / 128 MiB / 64 MiB / 1 | 本批一个字没改（炸弹防护照旧） |
| 探针窗口 / 少数侧比例 / 控制字符比例（**既有**） | 4096 B / 25% / 2% | 本批一个字没改 |

### 2.5 内存与线程

零新增线程、零新增定时器、零后台读：整个工具就是一次同步的 `zipfile`/`tarfile` 前缀读。
峰值额外内存 = 一页正文 + 一次 `_cap_bytes()` 大小的字节缓冲（默认路径 **≈80 KB**，
最坏 800 KB），与包大小、成员声明大小都无关。

---

## 实机运行记录

本批**零 UI 改动**（没有新窗口、新控件、新菜单项），所以**没有截图**——截一张"没有变化的
界面"不构成证据。实机要证明的是：`QT_QPA_PLATFORM=windows`（**真平台插件**，不是
offscreen）下、真磁盘文件上，两个入口都真的按预期读了出来。

`.scratch/p5-real/real_probe.py`（`cd /c/Users/me` 从仓库外的目录跑，
`QT_QPA_PLATFORM=windows`，真 `QApplication`）输出原文：

```
QT_QPA_PLATFORM = windows
platformName     = windows
QApplication ok  = True

挂载的工具名 = ('fs_read', 'fs_list', 'fs_find', 'fs_grep', 'fs_read_many', 'fs_document',
                'schedule_create', 'schedule_list', 'schedule_cancel', 'schedule_pause',
                'schedule_resume', 'fs_archive_member')
[OK] 抽指定成员 37.94 ms
[OK] 没有读别的成员
[OK] 成员不存在是可读错误 压缩包里没有 没有.txt
[OK] 超限被截断且标出来
[OK] 第二页接着读
[OK] 越界被拒 fs_outside_whitelist
[OK] fs_read 认无 BOM UTF-16（流式） -
[OK] fs_document 同一条阶梯 -

合计 8 项自检
```

（37.94 ms 是进程内**第一次**调用，含 `attachment_archive` 的惰性 import；
稳态中位见 §2.1。）

同一个真平台插件下再跑一遍全部新用例：`QT_QPA_PLATFORM=windows python -m pytest -q
tests/test_agent_archive_member.py` → **36 passed in 2.46s**（offscreen 同样 36 passed，
3.47s）⇒ 这个能力不依赖 offscreen，也不依赖任何窗口。

### 3.1 自检里发现并修掉的一个真缺陷

第一版按"`extract_member_text` 抛什么就转什么"写，**没先判存在性与目录**。自检
（§3.4 的边界用例）拿一个**不存在**的 `没有.zip` 去抽成员，用户看到的是：

```
archive_unreadable  这个压缩包读不出来（可能已损坏或加密）
```

——一份**根本没坏**的文件被说成损坏，用户会去修它。改成先 `exists()` / `is_dir()`
（与 `_fs_read_docx` 同一对码 `fs_not_found` / `fs_is_directory`），红证据
`.scratch/p5-red/RED-06-existence.log`（`assert 'archive_unreadable' == 'fs_not_found'`、
`assert 'archive_unsupported' == 'fs_is_directory'`），用例
`test_a_missing_archive_says_it_does_not_exist` / `test_a_directory_path_points_at_fs_list`。

顺带修掉的一句文案：空成员原来与"offset 翻过头"共用一句「offset 已到或超过这个成员的末尾」
——空文件根本没有"末尾"可言，模型会以为内容在下一页。现在两句分开
（`test_an_empty_member_says_it_is_empty_not_end_of_file`）。

### 3.2 先红后绿（红输出都留了档）

| 步骤 | 命令 | 结果 |
|---|---|---|
| ① 先写用例（实现一行没写） | `pytest -q tests/test_agent_archive_member.py` | **27 failed, 3 passed**（`.scratch/p5-red/RED-01/03-new-tests.log`） |
| ② #8 的红是什么样 | 同上 `-k utf16` | `fs_binary`：`这不是文本文件（含 NUL 字节）；没有 BOM 的 UTF-16 也按二进制处理，请先另存为 UTF-8`（`RED-04-utf16-reason.log`） |
| ③ 补阶梯后 | `-k "utf16 or binary"` | **6 passed, 1 failed**（只剩工具未实现） |
| ④ 工具挂上但表没补 | `pytest -q tests/test_tool_metadata.py tests/test_agent_tools.py tests/test_agent_tools_loop.py` | `这些工具挂着却没在真值表里声明：['fs_archive_member']` ×5 个组合、`KeyError: 'fs_archive_member'`、两条元组 `At index 15/11 diff: 'fs_archive_member' != 'ask_user'`（`RED-05-tables.log`）——**这条红正是任务书担心的"漏登记"** |
| ⑤ 表与元组补齐 | 同上 | 全绿 |
| ⑥ 边界用例（存在性/目录/offset 到顶） | `-k "missing_archive or directory_path or offset_beyond"` | **2 failed**（`RED-06`）→ 补代码后 **36 passed** |

`3 passed` 那三条是**反向对照**（改前就该绿）：小文件 UTF-16（`decode_bytes` 上一批已认）、
真二进制仍被拒、首字符低字节为 0 的样本仍被拒——它们一起证明本批没有把"二进制"放宽。

**等价性证据（不靠嘴说）**：把 `fs_structured._utf16_without_bom` 临时换成 `lambda p: None`
（模拟上一批的行为），同一个 350 KB 无 BOM UTF-16LE 文件：

```
探针在线  fs_read   -> True
探针在线  fs_document -> True
探针关闭  fs_read   -> False fs_binary 这不是文本文件（含 NUL 字节）…
探针关闭  fs_document -> False fs_binary 这不是文本文件（含 NUL 字节）…
```

（`.scratch/p5-red/RED-07-probe-off-equivalence.log`）——红是**这条探针**造成的，
绿也是它带来的，不是用例写得松。

### 3.3 验收与相邻切面（数字是跑出来的）

| 命令 | 结果 |
|---|---|
| `pytest -q tests/test_tool_metadata.py tests/test_attachment_file_handling.py tests/test_agent_tools.py tests/test_agent_directory_ops.py tests/test_perf_guards.py`（任务书点名的五件套） | **256 passed, 1 skipped**（28.03s / 28.80s 两次；改前同口径也是 256/1 —— 本批用例在新增文件里，没往这五个文件里塞） |
| 五件套 + 新文件 + `tests/test_agent_tools_loop.py` | **308 passed, 1 skipped** in 34.90s |
| `grep -rln "build_registry\|fs_archive_member" tests/`（任务书要求的定向清单，**不手挑**）→ 22 个文件 | **869 passed, 2 skipped** in 90.93s |
| `pytest -q tests/test_agent_file_corpus.py tests/test_agent_structured.py tests/test_agent_fs_discovery.py tests/test_chat_without_agent_tools.py tests/test_agent_ask_user.py tests/test_agent_tools_k5_fix_round.py tests/test_agent_write.py` | **257 passed, 1 skipped** in 28.71s |
| `pytest -q tests/test_scheduler_runtime.py tests/test_agent_tools_k5_fix_batch.py tests/test_agent_tools_k5_integration.py tests/test_chat_attachments.py tests/test_assistant_attachment_documents.py` | **101 passed** in 11.98s |
| `ruff check pet/chat/agent_tools.py pet/chat/fs_structured.py` + 4 个测试文件 | **All checks passed** |

### 3.4 定向清单（22 个文件）与 §8 自检

定向清单用 `grep -rln "build_registry\|fs_archive_member" tests/` 得出（22 个文件，
存档 `.scratch/p5-green/target-list.txt`），整套跑完：**869 passed, 2 skipped in 90.93s**
（`.scratch/p5-green/GREEN-03-target-list.log`；2 个 skip 是既有的 junction/平台跳过）。
§8 anti-happy-path 五项：**≥3 种输入**（zip / tar.gz / gz + 12 条失败路径 + 6 组分页参数）、
**从另一个目录跑**（`cd /c/Users/me`，见 §3 的实机探针与
`.scratch/p5-probe/probe.py`）、**空/错输入**（`{}` → `fs_no_path`；`member="  "` →
`archive_no_member_name`；`member=123` → `archive_no_member`；`limit=True` → `fs_bad_limit`）、
**边界值**（`limit=1` / `limit=20000` / `offset=200000` / 空成员 / offset 翻过头）、
**无新依赖**（只 import 了 stdlib 与仓内模块；`requirements.txt` 未改）。

---

## 本批没做（不含糊）

1. **压缩包里的表格 / 幻灯片 / PDF / Word / 图片成员仍然只列不读**：`ooxml_edit` /
   `pdf_document` 的入口吃**路径**，读成员正文要么先落地（违反"只读不落地"），要么把两个
   解析器改成吃 bytes。工具遇到这类成员会明确说「不是文本」并指路（先解压出来）。
   上一批的 #3/#4 原样保留。
2. **成员名前后空格的取舍**：`member` 会 `.strip()`（模型经常多给一个换行/空格），
   所以名字**本身**以空格开头/结尾的成员（zip 允许，极少见）抽不到，报 `archive_no_member`。
   不做"先精确再 strip 重试"是有意的——两次查找会让错误信息说不清用的是哪个名字。
3. **`.tar.gz` 的分页是 O(n) 重扫**：每次换页都从头顺流解压（见 §2.2 的 9.80 ms）。
   没有做"记住解压位置"的缓存：那要持有跨调用的句柄（进程级状态），而本工具是
   `concurrent_safe` 的无状态读。超长成员的正确出路是解压出来再 `fs_read`（正文里写着）。
4. **`fs_archive_member` 不进调度器**（按 `fs_document` 的口径）。如果以后定时任务也要
   读压缩包，要改的是 `_fs_tools` + `policy.TOOL_CAPABILITIES` + `UNMOUNTED_TOOLS` 三处。
5. **`fs_binary` 的兜底文案一个字没改**：探针不认的那两类（纯 CJK 无 NUL、首字符低字节为 0）
   仍然会说「没有 BOM 的 UTF-16 也按二进制处理，请先另存为 UTF-8」。原文案与
   `decode_bytes` 那一处**逐字相同**，改一处就会两个入口说两套话；要改就两处一起改
   （下一批的事，本批刻意不动用户可见文案）。
6. **`fs_structured._sniff_encoding`（`:799`）是死代码**：全仓零调用（`grep` 实证），
   里面还留着"含 NUL 就是二进制"的旧判断。它不在本批任务范围内，**没删也没改**——
   动它属于 ablation 清理（AGENTS.md §15），会与别的批次的 diff 撞上。
7. 真机 `python -m pet`、全量 `pytest`（主树在跑）、高 DPI / 暗色（零 UI 改动，不适用）。

---

## 别的批次可能踩到的冲突点

1. **`agent_registry` 的工具表多了一个末位成员**（`tools.extend(_archive_member_tools(
   read_roots, alias_roots=roots))`）。任何"我全量列出 `agent_registry` 工具名"的用例会红；
   两条已知的"工具名元组"断言已按 §1.3 改写。**`_fs_tools` 与调度器能力面一个字没变**。
2. **`TRUTH_TABLE` / `BUDGET_TABLE` 各多一行** `'fs_archive_member': (True, False, True)` /
   `21000`。任何"真值表行数 == N"或"逐个工具都给了一段特殊处理"的断言会红。
   `CONCURRENCY_EXCEPTIONS` 没动（它只登记"只读却不并发"的两个屏幕工具）。
3. **planner 提示多了一句**（`if names & _ARCHIVE_TOOL_NAMES:`）。断言 planner 提示
   "一共几行"或"逐行比对全文"的用例会红；只断言包含/不包含某工具名的用例不受影响
   （`tests/test_agent_structured.py::test_planner_prompt_mentions_the_new_capabilities_only_
   when_mounted` 这类已实测全绿）。
4. **`_candidate_ladder` 的「有 NUL」分支不再一律 `fs_binary`**：含 NUL 但符合探针判据的
   字节序列现在会被当 UTF-16 读出来。断言 `fs_binary` 的样本要么换成真二进制
   （比如 `bytes(range(256)) * n`），要么符合探针拒绝的两颗例外。与上一批给
   `decode_bytes` 的那条警告（`PR-REPORT-FILE-HANDLING-2026-10-31.md` §冲突点 4）
   **同一条纪律，现在两个入口都适用**。
5. **`fs_read` / `fs_document` 在超大 UTF-16 文件上的结果变了**：以前 `fs_binary`，
   现在是一页正文 + `编码 UTF-16-LE`。任何拿"无 BOM UTF-16 应被拒"当反例的用例会红。
6. **本树（`D:/dsh-pet-wt-cpu`）有别的批次在同时写**：我动笔时 `docs/INDEX.md` 是 478 行，
   写报告时已是 479 行（另一批追加了 `PR-REPORT-OVERLAY-PRIORITY-2026-10-31.md` 那一条）。
   本批的 INDEX 那一行是**插在段落最上面**（最新在上），用 `Edit` 定点插入，没有重写该文件。
   我改的 6 个文件与那一批的禁改清单零重叠（它明确写了 `agent_tools.py` / `fs_*.py` 未动）。
