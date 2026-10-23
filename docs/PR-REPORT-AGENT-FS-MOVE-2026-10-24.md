# PR 报告：Personal Agent 补「文件整理」`fs_move`（4.5.0 第二刀）

> **基线**：`2220d276`（merge: 记忆 v2d 质量批与可逆遗忘进 main）
> **分支**：`feat/agent-fs-move`　**日期**：2026-10-24
> **范围**：14 个文件（实现 5、测试 3、脚本 1、文档 4 + 本报告新增）
> **关联**：离线验收缺口 A-EDIT-02（[`AGENT-ACCEPTANCE.md`](AGENT-ACCEPTANCE.md)）、
> 设计裁决见交接文档 §4（本地 scratch，不入库）

## 一、核心特性

用户说「把下载里那几个 txt 归到工作区的归档文件夹」时，Agent 以前只能回答「我没有移动文件的
能力」——写能力只有 `fs_write` / `fs_edit` / `fs_undo`，没有移动/重命名/建目录。本刀补上
`fs_move`：**一次一个普通文件**，源可以是工作区或只读白名单，目标严格只限肥鱼工作区，
目标目录自动创建，**源文件真的被移走**，原样备份留在工作区备份区，撤销按 journal 搬回原处。

| # | 能力 | 说明 |
|---|---|---|
| 1 | `fs_move` 工具 | `source` / `target` 两参数；工作区内改名、只读根→工作区归档都走同一条事务 |
| 2 | 目标目录自动创建 | `_ensure_parent` 建父目录后**再次** realpath 校验，防创建期间被联接点带出工作区 |
| 3 | 不覆盖 / 不搬目录 / 不批量 | `os.path.lexists` 连**悬空链接**一起算「已有东西」；目录源、通配批量一律拒绝 |
| 4 | 可撤销 | `fs_undo(target)` 读 `.feiyu-backup/_moves/` 的 journal 把文件搬回原处；重复撤销如实失败 |
| 5 | 失败必回滚 | 复制字节不符 / 备份失败 / 复制期间源被改动 / 删源失败 → 删掉新目标（和这次备份），源一个字节不动 |
| 6 | 验收口径同批改 | A-EDIT-02 从 `capability`（缺口）改为 `deliver`（必须 pass），四条断言全在场景里 |

**红线 / 不变量**：

1. **不用 `os.rename` / `shutil.move`**。跨卷 rename 会退化成不可中断的整份复制；`shutil.move`
   在目标已存在时行为依平台而异。两者都拿不到「先备份、再复核、可回滚」的中间态。
2. **删源前必须复核 `(dev, ino, size, mtime_ns)` 四元组**——复制期间源被改动就整体回滚，
   绝不删一个"内容已经不是被复制那一份"的文件。
3. **目标只限唯一工作区**，不变；源允许只读根是**新面积**，所以同批改了设置页文案（源侧删除
   是新副作用，用户只能从设置页知情）。
4. **反向不成立**：撤销不会复活旧路径的写备份链，也不新增 `fs_delete` / 跨根开关；
   仍复用 `chat_agent_write_enabled` 一个开关。
5. **超限即拒**：`MOVE_MAX_BYTES` 64 MB，超了整条事务不启动（不复制、不备份、不删源）。

## 二、修改文件说明

`git diff --numstat`（基线 `2220d276`，工作树）：

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_write.py` | +535 / −18 | 移动事务的全部实现：`resolve_move_source`（源解析：先拒链接再 realpath，范围 = 工作区 ∪ 只读根，拒绝设备名/备份区/保护区/非普通文件/超限）、`fs_move`（六步硬顺序 + 三处回滚）、`_undo_move`（先备源再删目标，失败不留半成品）、journal（按目标路径 sha256 分桶，撤销 O(1)）、`_is_link_like`（junction 用 `st_reparse_tag` 判，`os.path.islink` 在本机对 junction 返回 False）、`_stage_copy`/`_atomic_copy`（拆出暂存复制并**返回字节数**供核对）、`fs_undo` 增加 journal 优先分支、`write_tools(root, roots=())` 加第四个工具。头注释补第五条边界 |
| `pet/chat/agent_tools.py` | +12 / −5 | 注册与会话面：`_WRITE_TOOL_NAMES` 加 `fs_move`；`_ACTION_VOCAB['fs_move']` 补移动/归档/重命名等词；`_ACTION_ARG_KEYS` 补 `source`（红线查询要能带上源路径）；`agent_registry` 把只读根传给 `write_tools`；`planner_prompt` 明示「移动会真把源文件移走」 |
| `pet/chat/ai_settings_page.py` | +7 / −3 | 「允许写文件（仅工作区）」文案同步：写出整理文件能力、**源文件会被真正移走**、可撤销搬回、不覆盖/不搬目录/不批量、目标仍只限工作区 |
| `pet/scheduler/policy.py` | +4 / −0 | `TOOL_CAPABILITIES['fs_move']` = L1、不外发、参数 `(source, target)` |
| `pet/scheduler/runtime.py` | +2 / −0 | 注释钉住「调度器**不**传只读根」，所以定时任务里 `fs_move` 只能搬工作区内部（无人确认的真删除不该跨根） |

### 脚本 / 验收

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `scripts/agent_acceptance_scenarios.py` | +45 / −43 | A-EDIT-02 重写：目标改到 `box.workspace / "归档"`，两个 txt 各调一次 `fs_move`，断言从「探测能力」变成五条硬检查（产物逐字、源消失、两个备份、两行审计、无异常）；场景 kind 由 `capability` 改 `deliver` |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_agent_write.py` | +536 / −2 | 新增 32 条用例（31 条 `fs_move`/`fs_undo`，1 条设置页文案）+ `WRITE_TOOL_NAMES` 纳入 `fs_move`；「装配三个写工具」改为「装配全部写工具」 |
| `tests/test_agent_acceptance_runner.py` | +18 / −3 | A-EDIT-02 改为**必须 PASS**（新增 `test_offline_move_scenario_must_pass`），缺口归类用例改挂到 `A-SCHED-04` |
| `tests/test_memory_v2c_semantic.py` | +5 / −2 | `_ACTION_TOOL_NAMES` 精确集合补 `fs_move`（动作红线集合的唯一基线） |

### 文档

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `docs/AGENT-ACCEPTANCE.md` | +21 / −15 | A-EDIT-02 行改 deliver 并写清判分要点；删掉「没有移动工具」这条已解决缺口；基线表换成 `2220d276` 的实测（14 pass / 1 unsupported / 1 not_run，交付 9/9）；自测 17 → 18 条；局限里的举例改成仍然成立的 `A-SCHED-04` |
| `docs/ACCEPTANCE_TESTS.md` | +13 / −9 | 同上：基线数字、单条缺口、slow 场景「本轮未重跑」如实标注 |
| `docs/SETTINGS-CHANGE-GATES.md` | +27 / −0 | 新增 2026-10-24 变更记录：为什么必须改文案、新文案写了什么、不改的部分、准出五条对应 |
| `docs/INDEX.md` | +1 / −0 | 本报告登记 |
| `docs/PR-REPORT-AGENT-FS-MOVE-2026-10-24.md` | 新增 | 本文件 |

## 三、性能分析

**环境**：本机 Windows 11（`Windows-11-10.0.26300-SP0`）/ CPython 3.13.7 / 系统盘
（476 GB 总量、136 GB 可用）/ `QT_QPA_PLATFORM=offscreen`。样本：每个尺寸 5 次
`fs_move`（4 KB / 1 MB / 16 MB / 64 MB），取中位数；计时包含工具 handler 的全链路
（解析、体检、两次流式复制 + fsync、备份、journal、TOCTOU、删源）。

| 尺寸 | 中位耗时 | 五次全部 | 吞吐 | 目标落盘 | 原样备份 |
|---|---|---|---|---|---|
| 4 KB | **22.5 ms** | 22.0 / 28.1 / 19.8 / 23.0 / 22.5 ms | 0.2 MB/s（固定成本主导） | 4 096 B | 4 096 B |
| 1 MB | **28.9 ms** | 28.3 / 28.9 / 27.3 / 29.1 / 28.9 ms | **34.6 MB/s** | 1 048 576 B | 1 048 576 B |
| 16 MB | **62.2 ms** | 60.9 / 66.0 / 62.2 / 64.8 / 62.2 ms | **257.0 MB/s** | 16 777 216 B | 16 777 216 B |
| **64 MB（上限）** | **173.2 ms** | 180.9 / 204.5 / 173.2 / 163.3 / 162.6 ms | **369.6 MB/s** | 67 108 864 B | 67 108 864 B |

**上限处耗时结论：本机 64 MB 一次移动的中位耗时 173 ms（最慢 205 ms），远低于用户可感知的
「卡住」阈值，所以 `MOVE_MAX_BYTES` 维持 64 MB，不上调也不下调。**（吞吐随尺寸上升是
固定的 fsync/建目录/体检成本被摊薄，不是缓存作弊：每个尺寸都新建文件、跑完即删。）

固定成本拆解（4 KB，中位，n=20）：

| 步骤 | 耗时 | 说明 |
|---|---|---|
| `_protected_dirs()` | 2.39 ms | 保护区清单一轮 realpath + 26 个盘符探测；**刻意不缓存**——验收沙箱会改 `HOME`/`APPDATA`，缓存会把真实用户目录判成保护区（`Sandbox._clear_default_roots` 同款理由） |
| `_is_protected(源)` | 3.94 ms | 含上一行的清单一轮 |
| `resolve_move_source` | 1.30 ms | 含 `_check_parts` + realpath + 范围判定 |
| `resolve_workspace_path(目标)` | 0.77 ms | |
| `_stage_copy` 4 KB（含 fsync） | 2.46 ms | 同尺寸纯复制不 fsync 是 1.53 ms ⇒ fsync 约 0.9 ms/次 |
| 一次移动共两次 `_stage_copy` | ≈5 ms | 目标一份、备份一份 |

参考基线（同机、同尺寸 4 KB）：`fs_write` 中位 **9.35 ms**、普通写撤销 `fs_undo` 中位
**20.68 ms**。移动的固定成本约是写入的 2.4 倍，来源是「多一次完整复制 + 一次 journal 写 +
一次 `_is_protected` + 一次 `os.unlink`」。这是移动这个动作本身该付的钱，不做优化。

**新增的系统调用/IO（逐条回答）**：

- 每次移动新增：1 次 `_atomic_copy`（备份）、1 次 `_protected_dirs`（约 30 次 realpath/stat）、
  1 次 journal 写（同目录临时文件 + fsync + replace）、1 次 `os.lstat`（TOCTOU）、1 次 `os.unlink`。
  没有新线程、没有新网络、没有常驻内存增长。
- 撤销新增：1 次 journal **目录内**列举（按目标 sha256 分桶，最多 1–2 个文件）+ 1 次备份
  流式复制 + 1 次 `os.unlink`（目标）+ 1 次 `os.replace`。
- 撤销成本与「历史上搬过多少次」无关（这是分桶设计的目的）。实测：工作区已有 **225 条**移动
  日志时，一次撤销中位 **30.6 ms**、最快 20.3 ms——与空仓库时的 4 KB 撤销同数量级，
  journal 查找不是瓶颈（分桶前曾按目录全扫，20 个日志文件就把单次撤销推到 17 ms 以上，
  这是本刀内部改掉的一处设计）。
- 稳态零开销：不带 `fs_move` 的路径（开关关、或只读工具面）没有任何新调用点。

**备份磁盘放大（如实）**：

- 稳态 **2×**：一个 64 MB 的被搬文件，工作区里留 64 MB 目标 + 64 MB 原样备份（实测
  `67 108 864 B` + `67 108 864 B`）。
- 事务峰值 **3×**：源还没删掉的那一刻，源 + 目标 + 备份同时在盘上。
- 回滚不放大：任何一步失败都会把这次备份和新目标一起删掉（用例
  `test_fs_move_rolls_back_*` 断言 `.feiyu-backup` 下不留 `.bak`）。
- 撤销也不放大：搬回后目标被删（内容搬到源），备份保留，总量回到「源 + 备份」。
- 备份**不自动清理**：`.feiyu-backup` 与既有的写备份同一策略（用户可自行删除），
  长期频繁搬大文件会让备份区线性增长——这条是本刀已知的产品边界，不是 bug。

## 四、实机运行记录

全部在本机真实环境（Windows 11、真磁盘、真 `pytest`）跑过，命令与输出如下。

**1）聚焦门（本任务书指定的五个文件）**

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
    tests/test_agent_acceptance_runner.py tests/test_architecture.py
155 passed, 1 skipped in 14.88s
```

`tests/test_agent_write.py` 单独跑（本刀新增用例集中在这里）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_agent_write.py
60 passed in 7.12s
```

**2）受影响面的守卫（不在指定门里，但会被本刀打破的三处）**

```
$ … tests/test_memory_v2c_semantic.py tests/test_scheduler_model.py
44 passed in 2.60s                # 动作红线集合、工具能力表与工具层同源
$ … tests/test_agent_exec_settings.py tests/test_config_schema.py \
    tests/test_scheduler_model.py tests/test_scheduler_engine.py \
    tests/test_scheduler_service.py tests/test_scheduler_panel.py \
    tests/test_agent_settings_hot_reload.py tests/test_agent_timeline.py
188 passed, 1 warning in 39.68s   # 设置页/配置 schema/调度器/热重载
$ … tests/test_pr_report_discipline.py tests/test_settings_copy_lint.py
248 passed in 8.98s               # 交付证据三节 + 设置页文案 lint
```

合计四批 **635 passed / 1 skipped / 0 failed**。

**3）ruff / 空白**

```
$ ruff check pet/ tests/ tools/ scripts/
All checks passed!
$ git diff --check        # 无输出
```

**4）离线验收（A 层，脚本化端点，零外网）**

```
$ QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline
[1/15] … A-EDIT-02 把下载里的 txt 归档到一个新文件夹 … （pass）
门禁：warn　完成率：100.0%　错误成功：0
退出码 3（warn）
报告：.scratch/personal-agent/acceptance-runs/20261024-011136/report.md
```

逐条结局：**14 pass / 1 unsupported / 1 not_run**，错误成功 0。

- pass（14）= A-FS-01/02/03、A-EDIT-01/**02**/03、A-WEB-01/02、A-SCHED-01/02/03、
  A-EXEC-01/02/04；
- `unsupported`（1）= **A-SCHED-04**（定时任务工具面不含 `memory_remember`）。**这不是本刀
  引入的**：它属于 4.5.0 第三刀（定时记忆）的范围，本分支没碰 `scheduler/runtime.py` 的工具
  面装配顺序，所以如实记缺口、不假装解决；
- `not_run`（1）= **A-EXEC-03**（真实等 60 s 超时的慢场景，默认不跑）。退出码 3 = warn 就是
  由「1 个缺口 + 1 个未跑项」造成的，**不是**本刀新增的失败。

`--repeat 3`（27 条交付样本）：

```
$ QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline --repeat 3
门禁：warn　完成率：100.0%　错误成功：0
结局分布 not_run=1, pass=42, unsupported=3
交付类 27 / 0 / 0 / 0 / 1；p50 553.8 ms / p95 954.9 ms；确认次数 6
报告：.scratch/personal-agent/acceptance-runs/20261024-011328/report.md
```

**5）验收证据逐条核对（A-EDIT-02，人工打开证据目录看产物）**

`evidence/A-EDIT-02/sample-1/transcript.json` 里：`audit` 两行 `fs_move` 都 `ok=true`；
`landed = {a.txt: true, b.txt: true}`；`sources_left = {a.txt: false, b.txt: false}`；
`backups` 两条（`.feiyu-backup/_moved/归档/a.txt.<stamp>.bak` 与 `b.txt` 的）。

**6）实测数据来源**

本报告 §三 的吞吐/耗时由一个临时脚本跑出（`%TEMP%/measure_move.py`，不进仓库），
它直接调 `agent_write.write_tools(工作区, (只读根,))` 的 `ToolSpec.handler`，
在真磁盘的临时目录上跑 4 KB / 1 MB / 16 MB / 64 MB 各 5 次，另用 225 条历史 journal 量
撤销成本；固定成本拆解用同法逐项计时。**没有 mock 任何 IO**。

## 五、如实登记（未验 / 已知局限）

1. **真实模型没跑过这条工具**：A 层是脚本化端点，只证明「给了这次 `fs_move` 调用，产品能把
   文件真搬过去」。真模型会不会在「把下载里的 txt 归档」时选对工具、会不会一次只搬一个，
   **未验**（B 层真端点本轮未运行）。
2. **符号链接未在本机造出来**：本机没有 symlink 权限（`WinError 1314`），链接类用例全部走
   **junction**（`mklink /J`）。判据用 `lstat().st_reparse_tag` 覆盖两类，但「真 symlink 源」
   这一格没有实机反例——**未验**。
3. **网络盘 / 跨卷未验**：所有实测都在同一块本地盘（临时目录）完成。跨卷时本实现仍是
   「复制 + 删源」（不走 rename），语义不变但吞吐未测；只读源不可写、或磁盘写满时的回滚
   路径也**未实机制造**（代码路径有，靠 monkeypatch 用例覆盖 unlink 失败，真实 ENOSPC 未验）。
4. **GUI 未截图**：设置页文案改动由 offscreen 用例钉住（`SettingRow.hint_label` 逐字断言），
   真机视觉、换行与窄宽度表现**未验**。
5. **备份区不自动清理**：见 §三「备份磁盘放大」，长期使用会线性增长，属于已知产品边界。
6. **未跑全量套件**：本刀只跑了聚焦门 + 三处受影响守卫（合计 635 passed / 1 skipped）与离线
   验收。合流前由主线按 `AGENTS.md` 的「全量」触发条件决定是否补跑（本改动跨
   `pet/chat`、`pet/scheduler`、`scripts/`，属于需要全量的类型，**主线请补**）。
7. **`fs_move` 不做目录搬迁、不做批量**：这是设计裁决不是缺陷。用户说「把下载里的 txt 都移
   过去」时，模型必须逐个文件调用；一次调用只搬一个。
8. **调度器只搬工作区内部**：`make_tool_runner` 不传只读根，所以定时任务里 `fs_move` 的源
   只能是工作区里的文件。这是刻意的（无人确认的真删除不该跨根），未加开关。

## 六、本轮改掉的一处自己写出来的问题（留证）

第一版 journal 是「`_moves/` 平铺 + 撤销时全扫」。实测 20 条历史日志就把单次撤销推到
17 ms 以上（每份 journal `read_text()` 约 1.5–3.7 ms，Windows 上文件打开成本占大头）。
改成**按目标路径 sha256 前 16 位分桶**（`_moves/<hash>/move-<stamp>.json`）后，撤销只读
本目标的 1–2 个文件，225 条历史日志下仍是 30.6 ms 中位。产物目录因此多一层哈希目录，
`_journal_dir(..., create=False)` 保证「普通写撤销」不会顺手建出空桶目录。

## 七、复跑命令

```bash
cd /d/dsh-pet-wt-fsmove
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_agent_acceptance_runner.py tests/test_architecture.py
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_memory_v2c_semantic.py tests/test_scheduler_model.py
ruff check pet/ tests/ tools/ scripts/
git diff --check
QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline   # 3 = warn（1 缺口 + 1 未跑）
```
