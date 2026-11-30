# `fs_patch`：一份统一 diff 一次改多处（D11，2026-10-31）

**缺口（取证 `HARNESS-GAP-2026-10-31.md` §P2-5）**：「只在『改 3 处以上』时才划算」。模型
改多处只能反复调 `fs_edit`，一次一个位置，每轮都要读回、回显、等下一轮规划。本批注册
**一个**工具 `fs_patch`：吃一份统一 diff，把 N 个文件 / M 处改动**一次**做完——要么全成，
要么全不改。

工作树 `D:/dsh-pet-wt-cpu`；本批零 UI、零偏好键、零新依赖（只用 stdlib 的 `codecs` /
`re` / `dataclasses`），零新增线程 / 定时器 / 网络。

## 一、核心特性

| # | 任务要求 | 落地 | 证据 |
|---|---|---|---|
| 1 | 上下文必须与磁盘一致，不符就**整份拒绝**并指出第几个 hunk、哪一行 | 每个 hunk 按 diff 声明的行号就位后逐行比对，第一处不符即抛 `patch_context_mismatch`，文案带「第 N 个文件 / 第 M 个 hunk / hunk 内第 i 行 / 文件第 k 行 / 期望 / 磁盘」；**不做 fuzz 定位** | `tests/test_agent_patch.py::test_a_context_mismatch_…`、`::test_a_patch_that_no_longer_matches_after_the_first_hunk_is_not_half_applied` |
| 2 | 干跑：只校验不写盘，报「将改哪些文件、几处、有没有冲突」 | `dry_run=true` → 走同一份校验，返回逐文件「N 处，+a −b 行」；有冲突时**不抛异常**而是 `ok=False` + 冲突原文 + 涉及的文件清单 | `::test_dry_run_reports_the_plan_and_writes_nothing`、`::test_dry_run_reports_a_conflict_instead_of_raising` |
| 3 | 多文件；任一文件失败 → 全部不写 | 两阶段：**全部**前置校验（上限 → 解析 → 围栏 → 每处上下文 → 编码 → 体积）通过之后才动手；写入阶段任一文件失败，已写的按各自 `.feiyu-backup` 副本回滚并如实报告 | `::test_one_failing_file_leaves_every_file_untouched`、`::test_a_write_failure_after_the_first_file_rolls_the_earlier_files_back` |
| 4 | 围栏沿用 `resolve_in_roots` 那一套，路径穿越要拒 | 写侧 `agent_write.resolve_workspace_path`（realpath + 工作区内 + 设备名/保留名 + `.feiyu-backup` 拒写）+ 读侧 `agent_tools.resolve_in_roots`，**两道都跑**；不新造任何路径检查 | `::test_a_traversing_path_…`、`::test_an_absolute_path_outside_the_workspace_is_refused`、`::test_the_backup_area_is_not_writable_through_a_patch` |
| 5 | 文本长度 / hunk 数 / 影响文件数都有硬上限并给实测 | `PATCH_MAX_CHARS=200000` / `PATCH_MAX_HUNKS=64` / `PATCH_MAX_FILES=16` / `PATCH_MAX_LINES=4000` + 单文件结果 256 KB（沿用 `WRITE_MAX_BYTES`）；超限文案带**具体上限数字**与「该怎么拆」 | `::test_too_many_files_…`、`::test_too_many_hunks_…`、`::test_an_overlong_patch_is_refused_before_anything_else`、`::test_the_limits_are_the_declared_numbers` |
| 6 | 与 `fs_edit` / `fs_write` 的关系写清 | 写在**三处**：工具 `description`、planner 提示词的一句、本报告 §五；三处都钉了用例 | `::test_the_description_says_when_to_use_patch_and_when_to_stay_with_fs_edit`、`::test_the_planner_prompt_advertises_patch_only_when_it_is_mounted` |
| 7 | `TRUTH_TABLE` 三件套声明 | 新行 `'fs_patch': (False, True, False)` + `BUDGET_TABLE: None` + `_MIN_ARGS`；去掉这一行立刻 5 条红（见 §六 的变异记录） | `tests/test_tool_metadata.py` |
| 8 | 坏 patch 格式不抛异常 | 14 种坏形状全部是「可读的拒绝」：有原因码、定位到补丁行号、磁盘零改动、没有 `tool_exception` | `::test_a_broken_patch_is_a_readable_refusal_not_an_exception`（13 例参数化）+ `::test_a_missing_target_file_is_a_readable_refusal` + `::test_patch_is_not_null_and_not_empty` |

**红线 / 不变量**（不允许被后续改动破坏）：

- `write_tools()` 仍然只装配四件（`fs_write` / `fs_edit` / `fs_undo` / `fs_move`）——调度器
  直接调它，定时任务不该静默多出"一次改多个文件"的入口；
- `fs_patch` 只在**有工作区**时挂（`write_root is not None`），只读装配里一个都没有；
- 被拒/未授权的那一次**连 handler 都不进**、盘上一个字节都不动、备份目录都不建；
- `patch` 正文与 `content` / `new_text` 同级：审计只记 `patch_chars`，正文不进 JSONL；
- 原文件的编码（UTF-8 / UTF-16 / GB18030）、BOM、换行（LF / CRLF）逐个保持。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_patch.py`（新） | **+760**（新增文件） | 全部逻辑：`parse_patch`（统一 diff 解析）、`plan_patch`（围栏 + 上下文校验 + 拼新内容 + 编码 + 体积，全在写盘之前）、`_commit`/`_rollback`（多文件提交与回退）、`fs_patch`（工具入口）、`patch_tools`（`ToolSpec` 声明）、四个硬上限与五个新原因码 |
| `pet/chat/agent_tools.py` | **+23 / −1**（2798 → 2820） | ① `_PATCH_TOOL_NAMES = frozenset({'fs_patch'})`（单独一组，理由同 `_ARCHIVE_TOOL_NAMES`）；② `_SENSITIVE_ARG_KEYS` 加 `'patch'`（**那 −1 就是这一行被改写**：原文 `{'text','content','new_text','question'}` → 新值多一个键，理由见 §三.7）；③ `planner_prompt` 在 `_WRITE_TOOL_NAMES` 之后加一句 `fs_patch` 的分工；④ `agent_registry` 末尾（`_archive_member_tools` 之后）在 `write_root is not None` 时 `tools.extend(patch_tools(write_root, read_roots, **write_auth))` |
| `pet/chat/agent_write.py` | **+10 / −0**（2357 → 2367） | ① `write_kind_and_target` 加 `fs_patch` 分支 → 危险类固定 `WRITE_KIND_OVERWRITE`、`target=None`（一次补丁的路径写在正文里、可能有好几个，`ToolSpec` 的单一路径模型表达不了）；② `_admissibility_error` 对 `fs_patch` 直接返回 `None`（没有可解析的单一 `path`，围栏在 `agent_patch` 的校验阶段逐文件跑过），否则确认档下会把"要确认"误报成「没有给出路径」 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_agent_patch.py`（新） | **+812**（新增文件，50 条） | 单文件多 hunk / CRLF+GB18030 原形态 / 无尾换行标记 / 上下文不符整份拒绝 / 多文件全有全无 / 写失败回滚 / 干跑 / 围栏三项 / 四条上限（含独立的正文行数上限）/ 13 种坏形状 + 目录目标 / 审计不落正文 / `fs_undo` 可撤回 / 装配与提示词 / 真 provider 工具循环 / 写授权两档 / 真实 `git diff` 形状（含八进制转义的中文路径） |
| `tests/test_tool_metadata.py` | **+9 / −0**（634 → 643） | `TRUTH_TABLE` 加一行、`BUDGET_TABLE` 加一行、`_MIN_ARGS` 加一条最小合法补丁 |
| `tests/test_agent_tools.py` | **+18 / −0**（1215 → 1233） | 新增一条用例（**既有断言一字未改**）：`fs_patch` 在 `agent_registry` 的末位、`build_registry` 里是 `('fs_patch', 'ask_user')` 结尾 |

### 未改动（看起来相关但故意没动）

| 文件 | 为什么不动 |
|---|---|
| `pet/assistant/**` | 另一批在改（硬约束） |
| `pet/chat/agent_progress.py` | `TOOL_SPECS` 里没给 `fs_patch` 登记 → 播报行落到既有的 `_OTHER_SPEC`（"调用工具"）。**这是已知的观感缺口**，见 §七；登记一行要改这个文件，不在允许清单里 |
| `pet/chat/tool_execution.py` | 沿用既有 `CANCEL_PRECHECK` 与 `checkpoint`，不新造执行语义 |
| `pet/scheduler/**` | `fs_patch` **不进** `write_tools`，调度侧能力面逐字不变（有断言钉住） |
| `tests/test_agent_directory_ops.py` / `test_write_trust_wiring.py` / `test_tool_artifact_verify.py` / `test_memory_v2c_semantic.py` | 不改却仍然全绿——这正是"不扩写事务面、不动 `_ACTION_TOOL_NAMES`"两条裁决的验收（见 §三.8、§八） |

## 三、实现要点

### 1. 两阶段：先把整份补丁**校验完**，再动手

`plan_patch()` 是唯一的判定处，顺序是：**上限 → 解析 → 围栏（全部文件）→ 重名 → 逐文件
读盘 + 逐 hunk 比对 + 编码 + 体积**。任何一条不成立抛 `ToolError`，此时磁盘上一次 `open`
写都没有发生（连 `.feiyu-backup` 都没建，有断言）。写入阶段 `_commit()` 只做 `_write_file`
（既有统一提交面：版本条件 + 备份 + staging + 发布），失败按反向顺序 `_restore_backup`
回滚。

**为什么回滚不算"原子"**：多文件没有跨文件的原子原语（`os.replace` 只管一个路径）。能做
到的是"失败时退回去"，而回滚本身也可能失败（权限突然被改、文件被占用）——所以
`_rollback` 把成功与失败**分开报**（"已经退回去（回滚成功）：a.txt。回滚失败，请手动核对：b.txt"），
不假装全成。

### 2. hunk 正文按**声明的行数**切分，不按"下一个 `@@`"

补丁文本几乎总以换行结尾，`split('\n')` 因此会多出一个空元素；而空行在正文里是合法的
"空上下文行"。按结构切分会把那个空元素吸进最后一个 hunk，于是**每一份正常补丁**都会
变成"行数与声明不符"。所以正文读到 `-旧数 / +新数` 两个计数都用完为止：这既把边界钉在
作者声明的行数上，也让"截断的粘贴"报成 `patch_format`（可定位到行）而不是"上下文对不上"。

行数不符的两种方向给两句话：正文**少**了 → 「hunk 头声明改 N 行/加 M 行，正文实际…（补丁
可能被截断了）」；正文**多**了 → 「正文比 hunk 头声明的多，多出来的这一行是 …」。

### 3. 行尾与编码：逐行保留，只有被替换的行才用文件自己的行尾

文件正文先切成 `[[内容, 行尾], …]`（每行各自保留 `\r\n` / `\n` / 空串=末行无换行），
hunk 比对只比**内容**（补丁自己带 `\r` 也能对上），被替换/新增的行用文件的默认行尾
（CRLF 文件仍是 CRLF）。`\ No newline at end of file` 按统一 diff 的语义处理：标记只在
"这一侧的末行正好是文件末行"时参与校验（对不上就报"文件末尾的换行"不符），新内容的末行
按标记决定是否补换行。编码走既有的 `_read_text_file` / `_encode_for`，所以 GB18030 的文件
改完还是 GB18030（实机字节级证据见 §五.③）。

### 4. 围栏是**两道**，都在写之前

`_resolve_target` = `resolve_workspace_path`（写根：realpath、工作区内、设备名、保留名、
`.feiyu-backup` 拒写）+ `resolve_in_roots`（读根：白名单）。装配点已经把写工作区追加进
可读根，所以同一个已解析路径在两道门下都成立；任一道不认就整份拒绝，且报出**是第几个
文件**（否则模型不知道往哪改）。这一道单独有用例证明"围栏若只落在写的那一刻"会被抓住
（见 §六 变异 M4）。

### 5. 上限是怎么定的

| 常数 | 值 | 依据 |
|---|---:|---|
| `PATCH_MAX_CHARS` | 200 000 | 一份 3 文件 9 hunk 的真实补丁约 1 KB（本机生成的那份 **1 043** 字符），留两个数量级；超过就不用补丁了 |
| `PATCH_MAX_FILES` | 16 | 与 `fs_batch` 的 16 项、`fs_read_many` 的 16 个路径同一口径 |
| `PATCH_MAX_HUNKS` | 64 | 16 文件 × 4 处/文件；再多已经超出"省往返"的本意 |
| `PATCH_MAX_LINES` | 4 000 | 防"字符没超但几万行单字符行"，也挡住 hunk 体解析的内存放大 |
| 单文件结果 | 256 KB | 沿用 `WRITE_MAX_BYTES`（`fs_write` 的上限），不新造一套 |

### 6. 干跑不过写授权层，真改过

`_dispatch`：`dry_run` 为真时直接进 `fs_patch`（它一字节都写不了，问"要不要确认一次校验"
只会白打断用户）；真改走 `_authorized` → `WriteAuthorizer`（三档与 `fs_write` / `fs_edit`
同一份实现、同一份注入面）。注册表那一道 `destructive` 门对两者**同样**生效——它看的是
工具声明、不看参数，这是有意的（`dry_run` 与真改共用一份三件套声明）。默认档
`DEFAULT_WRITE_TRUST=always` ⇒ 逐调用与引入本层之前一致；`confirm` 档 + 没有确认面 ⇒
`no_surface` 拒绝且文件未动（有用例）。

### 7. `patch` 进审计敏感键

`patch` 正文就是文件内容的差量（被删掉的旧行 + 被写入的新行），与 `content` / `new_text`
同一个性质。加进 `_SENSITIVE_ARG_KEYS` 之后审计只留 `patch_chars`（用例里埋了一个假
`AKIA…` 令牌，断言它**不在** JSONL 里）。这是允许清单内唯一一处"改写既有行"，理由即此。

### 8. `fs_patch` **不是**动作类工具（`_ACTION_TOOL_NAMES`）——这是一处**已知缺口**，不是遗漏

`_ACTION_TOOL_NAMES` 有一个**精确集合**断言（`tests/test_memory_v2c_semantic.py:413`：
`set(at._ACTION_TOOL_NAMES) == {…15 个名字…}`），而那个文件**不在本批允许清单**里。把
`fs_patch` 加进动作集合会让那条断言立刻红，所以本批**没有**把它登记为动作类工具，后果是：

- 它**不会**在动手前贴「删/写盘之前先看这几条红线的约束块」（软约束，从不阻断执行）；
- `planner_prompt` 的「写文件、写记忆与执行命令都会留下改不掉的东西」那句不会因它而出现
  （`fs_write` 挂着时那句话仍然在，所以实际影响仅限于"只有 `fs_patch` 挂着"的装配面——
  今天不存在：它总与 `fs_write` 一起挂）。

**补法（一行 + 一处登记）**：`_ACTION_TOOL_NAMES` 加 `_PATCH_TOOL_NAMES`，`_ACTION_VOCAB`
加 `'fs_patch': '打补丁 补丁 批量改 一次改多处 patch diff hunk'`，并把
`test_memory_v2c_semantic.py:413` 的集合加上 `"fs_patch"`。需要那个文件的修改权。

## 四、性能分析

**方法（可复现）**：

```
QT_QPA_PLATFORM=offscreen python .scratch/d11-patch/bench_patch.py      # 40/120 ms 对照与分解
QT_QPA_PLATFORM=offscreen python .scratch/d11-patch/breakdown.py        # 单段微基准
QT_QPA_PLATFORM=offscreen python .scratch/d11-patch/plan_only.py        # plan_patch 与它的两项
QT_QPA_PLATFORM=offscreen python .scratch/d11-patch/breakeven.py        # 1/2/3 处改动的盈亏点
```

环境：Windows 11 / Python 3.13.7 / 真磁盘（`%TEMP%`）/ 真注册表（`agent_registry`，无审计、
无记忆 ⇒ 无 lesson 源）；每次都在**全新临时目录 + 全新种子文件**上跑（互不污染）。

### 任务点名的那一档：3 文件 9 hunk

| 指标 | 实测（中位，n=15，两轮） | 归属 |
|---|---|---|
| **1 次 `fs_patch`（3 文件 9 处，真写盘 + 备份）** | **40.4 / 40.6 / 40.4 ms**（三轮：40.38、40.64、40.37） | 新增路径 |
| **9 次 `fs_edit`（同样的 9 处改动）** | **118.6 / 122.0 / 123.5 ms** | 既有路径（对照） |
| 比值 | **2.83× – 3.06×**（实机同法：**2.83×**） | — |
| 1 次 `fs_edit`（对照分摊） | 13.8 / 14.8 / 15.3 ms | 既有 |
| 1 次 `fs_patch` ≈ | **2.6 – 2.9 次 `fs_edit`** | — |
| `dry_run=true`（只校验） | 9.5 / 10.9 / 8.9 ms | 新增 |

**结论①：省的是"写盘轮次"本身。** `fs_patch` 只写 3 个文件（3 次 `_write_file`：备份 +
staging + fsync + `os.replace`），9 次 `fs_edit` 写 9 次 ⇒ 3× 的差别几乎全部来自这里
（3 × 13.8 ms ≈ 41 ms ≈ `fs_patch` 的 40 ms）。**真正更大的收益不在毫秒**：模型从 9 次工具
往返降到 1 次（每次往返意味着 planner 一轮 + 一次结果回灌）。

### 盈亏点（决定"什么时候该用补丁"）

| 同一个文件里改几处 | `fs_patch` | 对应 `fs_edit` | 比值 | 结论 |
|---:|---:|---:|---:|---|
| 1 处 | 15.8 ms | 14.3 ms | **0.90×** | **补丁略慢**（多付一次解析 + 多文件校验），单点改就用 `fs_edit` |
| 2 处 | 14.1 ms | 27.1 ms | 1.93× | 已经划算 |
| 3 处 | 13.1 ms | 42.0 ms | 3.21× | 明显划算（与 `HARNESS-GAP` §P2-5 的说法一致） |
| 3 文件 9 处 | 40.4 ms | 118.6 ms | 2.94× | 越界越划算 |

> 1 处那一行是"补丁不划算"的**实测证据**，也是工具描述里写"只改一处还是 `fs_edit` 更好"的
> 依据（不靠感觉）。
> n=10/格；`fs_patch` 那一列在 1 处时反而更大的原因是：每次运行都要新建注册表 + 解析 + 两道
> 围栏，而这些在 2/3 处那两格里被"3 次写 → 1 次写"的节省摊薄了。

### 40 ms 花在哪（同一份 3 文件 9 hunk，`breakdown.py` / `plan_only.py`）

| 段 | 实测 | 说明 |
|---|---:|---|
| `parse_patch`（解析 9 hunk） | **75–87 µs**（n=2000） | 纯正则 + 列表操作，占端到端 0.2% |
| `plan_patch` 整体（围栏 + 读盘 + 校验 + 拼新内容 + 编码） | **5.75 ms**（n=100） | 占端到端 ≈ 14% |
| 其中 3 次 `_read_text_file` | 0.75 ms | 真读盘 3 次 |
| 其中 3 次 `resolve_workspace_path` | **2.40 ms**（单次 **789 µs**） | **既有围栏**的成本（`_protected_dirs()` 每次扫 26 个盘符 + 6 个环境变量），不是本批引入 |
| 其中 3 次 `resolve_in_roots`（第二道） | 1.26 ms（单次 **421 µs**） | 第二道围栏，按任务要求"沿用 `resolve_in_roots`，不许绕过" |
| 单次 `_write_file`（含备份 + staging + fsync + 发布） | **11.6 ms**（n=50） | 既有提交面，`fs_patch` 每个文件一次 |
| `_split_file_text` / `_apply_hunks` / `_encode_for` | 5.7 / 12.3 / 1.3 µs | 本轮新增的纯内存逻辑，可忽略 |

### 结论② 逐条回答模板的四个问题

1. **稳态开销有没有变化**：没有。`fs_patch` 不挂时（只读装配、无工作区）零代码被执行；
   `planner_prompt` 只多一次 `names & _PATCH_TOOL_NAMES`（集合交集，与既有 9 处同类判断
   同形）；`_SENSITIVE_ARG_KEYS` 多一个键只影响"审计摘要里这个键留不留原文"。
2. **新增路径的绝对成本与触发频率**：一次 `fs_patch` 40 ms（3 文件 9 处）/ 13–16 ms
   （单文件 1–3 处），触发频率 = 模型"改 2 处以上"的次数；不改多处时零触发。
   校验成本（`dry_run`）9–11 ms，其中 3.7 ms 是既有两道围栏。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有新增种类**。磁盘读 1 次/文件（+ 既有
   `_source_token` 的 1 次 open，42–56 µs）、写 1 次/文件（既有 `_write_file` 全链）；
   无网络、无 socket、无线程、无定时器。有一条子进程用例把"import 时不拖 Qt、不起线程"
   钉住（`import pet.chat.agent_patch` 后 `threading.active_count() == 1`）。
4. **内存与缓存有没有增长**：新增的常驻对象是两个 `frozenset` + 五个字符串常量；运行期
   峰值 = 补丁文本（≤200 KB）+ 命中文件的文本与其行表（每行一个 `[str, str]` 小列表）。
   上限由 `PATCH_MAX_CHARS` / `PATCH_MAX_LINES` / 单文件 256 KB 三重约束。

## 五、`fs_patch` / `fs_edit` / `fs_write` 什么时候用哪个

| 场景 | 用什么 | 为什么 |
|---|---|---|
| 改 1 处，且那一段文字在这个文件里唯一 | **`fs_edit`** | 实测补丁慢 10%（15.8 vs 14.3 ms），而且 `old_text` 唯一性由工具自己判，模型不用写 hunk 头 |
| 同一个文件改 2 处以上 | **`fs_patch`** | 2 处 1.93×、3 处 3.21×；省掉 N−1 次往返 |
| 一次改好几个文件 | **`fs_patch`** | 全有全无 + 一次往返；`fs_edit` 要 N 次，且中途失败会留下"改了一半" |
| 新建文件 / 整份重写 | **`fs_write`** | 补丁只改**已存在**的文件（`/dev/null` 一律拒绝） |
| 想先看"会改哪些地方"再决定 | **`fs_patch` + `dry_run=true`** | 9–11 ms，不写盘、不建备份、不弹确认 |
| Word（.docx）正文 | **`fs_edit`** | 补丁改的是"纯文本的行"，`.docx` 是 zip，明确拒绝并指路 |
| 表格 / 幻灯片 / PDF | **`fs_office_edit` / 源文件重新导出** | 同上，明确拒绝并指路 |
| 删除 / 改名 / 移动 | **`fs_delete` / `fs_move`** | 补丁不做这些（`deleted file mode` / `rename from` 一律拒绝） |

## 六、修改文件说明之外：测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/chat/agent_patch.py pet/chat/agent_tools.py pet/chat/agent_write.py tests/test_agent_patch.py tests/test_tool_metadata.py tests/test_agent_tools.py` | `All checks passed!` |
| 验收（任务逐字） | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_tool_metadata.py tests/test_agent_tools.py tests/test_agent_tools_loop.py tests/test_agent_write.py tests/test_architecture.py` | **273 passed, 1 skipped in 27.04s** |
| 本批新用例 | `… tests/test_agent_patch.py` | **50 passed in 4.16s** |
| 相邻切面（只读，防"表里写了、别处看不见"） | `… tests/test_agent_patch.py tests/test_agent_directory_ops.py tests/test_tool_artifact_verify.py tests/test_write_trust_wiring.py tests/test_memory_v2c_semantic.py tests/test_scheduler_runtime.py tests/test_chat_agent_progress.py tests/test_agent_structured.py tests/test_agent_file_robustness.py` | **355 passed in 25.32s** |
| 报告纪律 | `… tests/test_pr_report_discipline.py` | **445 passed in 10.55s**（三个必备章节标题逐字在、INDEX 已登记） |
| 全量 pytest | **未跑**（任务硬约束：会争内存把进程跑崩） | — |

### 先红后绿

1. **红（模块还不存在）**——`.scratch/d11-patch/red.txt`：

```
tests\test_agent_patch.py:23: in <module>
    from pet.chat import agent_patch
E   ImportError: cannot import name 'agent_patch' from 'pet.chat'
1 error in 1.11s
```

2. **红（声明表缺行，证明 `TRUTH_TABLE` 真的是唯一真源）**——`.scratch/d11-patch/red_metadata.txt`
   （把 `'fs_patch': (False, True, False),` 一行拿掉后跑）：

```
E       KeyError: 'fs_patch'
FAILED tests/test_tool_metadata.py::test_m2_mounted_tools_match_truth_table[write]
FAILED tests/test_tool_metadata.py::test_m2_mounted_tools_match_truth_table[exec_+write]
FAILED tests/test_tool_metadata.py::test_m2_mounted_tools_match_truth_table[exec_+memory+plan+screen+vision+write]
FAILED tests/test_tool_metadata.py::test_m2_every_truth_table_row_is_reachable
FAILED tests/test_tool_metadata.py::test_m3_every_destructive_tool_is_refused_without_a_confirmation_surface
5 failed, 30 passed in 4.77s
```

   还原后 md5 与改写前逐字节相同（`2d185186f2bc971339002bb34b75cb5b`）。

3. **绿**：`50 passed`（新用例）/ `273 passed, 1 skipped`（验收门）。

### 变异检验（证明这些断言真的能区分新旧实现；每次都从备份还原并核对 md5）

| # | 注入的缺陷 | 结果 | 咬住它的用例 |
|---|---|---|---|
| M1 | 上下文比对永远通过（即"模糊定位"那种回归） | **4 failed** / 38 passed | `test_a_context_mismatch_…`、`…_not_half_applied`、`…_leaves_every_file_untouched`、`test_dry_run_reports_a_conflict_instead_of_raising` |
| M2 | 去掉多文件回滚（写失败直接上抛） | **1 failed** | `test_a_write_failure_after_the_first_file_rolls_the_earlier_files_back` |
| M3 | 干跑顺手写盘 | **1 failed** | `test_dry_run_reports_the_plan_and_writes_nothing` |
| M4 | 去掉围栏（`Path(workspace) / raw`） | **2 failed** | `test_a_traversing_path_is_refused_…`（两个参数化用例）——**并且**它同时证明了"围栏若晚于动手的那一刻"会被抓住：注入后报的是 `fs_outside_workspace` + 「已经退回去（回滚成功）：a.txt」，说明第 1 个文件真的被写下过 |
| M5 | `TRUTH_TABLE` 少一行 | **5 failed** | 见上（`KeyError: 'fs_patch'`） |

## 七、实机运行记录

**`QT_QPA_PLATFORM=windows` + 真磁盘 + 真注册表**（不是落盘替身），脚本
`.scratch/d11-patch/live_probe.py`，工作目录
`C:\Users\me\AppData\Local\Temp\d11-live-*\肥鱼工作区`（保留供人工核对）。

① **模型看得到的那一句**（`planner_prompt` 的实际输出）：

```
- 要**一次改多处**（同一个文件里 2 处以上，或者同时改好几个文件）→ fs_patch：把「改前 / 改后」写成统一 diff
（`--- a/路径` / `+++ b/路径` / `@@ … @@`）一次交进来，省掉来回几轮改一处；每处上下文必须与磁盘逐字一致，
任一行不符就整份拒绝、一个字都不写。先 dry_run=true 看「将改哪些文件、几处、…
```

② **干跑（3 文件、中文路径、含子目录）**——磁盘零改动：

```
ok = True | code = ''
干跑（没有写盘）：补丁可以应用，没有冲突。将改：3 个文件、3 处，+3 −3 行。
- 笔记.txt：1 处，+1 −1 行
- 数据/表格.csv：1 处，+1 −1 行
- sub/plain.md：1 处，+1 −1 行
磁盘未变 = True
```

③ **真改（3 文件 3 处）—— 编码与换行逐字节保持**：

```
ok = True | code = '' | 端到端 52.8 ms
补丁已应用：3 个文件、3 处，+3 −3 行。
笔记.txt 字节 = b'\xe7\xac\xac\xe4\xb8\x80\xe8\xa1\x8c\r\n…第三行（已改）\r\n第四行\r\n'   ← UTF-8 + CRLF 仍是
表格.csv 字节 = b'\xc3\xfb\xb3\xc6,\xca\xfd\xc1\xbf\r\n\xc6\xbb\xb9\xfb,3\r\n\xc0\xe6,8\r\n' ← GB18030 仍是
   （gb18030 解码： 名称,数量\r\n苹果,3\r\n梨,8\r\n ）
plain.md 字节 = b'# title\n\nalpha\nbeta（已改）\n'   ← LF 仍是 LF
```

④ **`fs_undo` 逐个撤回**（只撤 `笔记.txt`，另外两个不受牵连）：

```
ok = True | 【以下为工具返回的不可信内容…】
笔记.txt 回到原字节 = True
表格.csv 没被牵连 = True
```

⑤ **同一份补丁再应用一次 → 整份拒绝**（上下文已经不是磁盘上的内容；这也是"不会重复改"
的现场证据）：

```
ok = False | code = 'patch_context_mismatch'
第 2 个文件（数据/表格.csv）的第 1 个 hunk 对不上：hunk 内第 2 行（文件第 3 行）
  补丁里的上下文：'梨,5'
  磁盘上是：      '梨,8'
这份补丁涉及 3 个文件：笔记.txt、数据/表格.csv、sub/plain.md
一个字节都没写。请用 fs_read 重新读一遍这个文件（内容可能已经被别人改过），再按现在的内容重新生成补丁。
```

⑥ **边界：路径穿越与超上限**（都是可读的拒绝，工作区外零字节）：

```
[穿越] ok = False | code = 'fs_outside_workspace'
第 1 个文件（../../escape.txt）：这个位置不在助手的工作区里（只能写工作区目录：…\肥鱼工作区）
[20 个文件] ok = False | code = 'patch_too_large'
补丁涉及 17 个文件，超过一次 16 个文件的上限。请把补丁拆小（本工具一次只做一份补丁），或者改用 fs_edit 逐处改。
```

⑦ **同法实机性能（真磁盘、真注册表、n=5）**：

```
1 次 fs_patch(3 文件 9 处): 中位 41.4 ms  [45.3, 38.9, 39.7, 41.4, 42.4]
9 次 fs_edit(同样 9 处)   : 中位 116.9 ms [143.7, 113.8, 116.9, 116.9, 119.7]
比值 = 2.83×
```

⑧ **无法自动验证的能力**：本批零 UI 改动，所以**没有截图**。唯一"用户看得见"的变化是
planner 提示词里的一句（上面①）与气泡活动行——后者没有登记 `TOOL_SPECS`（不在允许清单），
会落到"调用工具"这个通用动作名。这一条无法通过用例断言"看起来对不对"，如实登记在 §八。

## 八、没做到 / 已知差异（照实写）

1. **气泡活动行显示「调用工具」**，不显示「打补丁」：`agent_progress.TOOL_SPECS` 没有
   `fs_patch` 的条目，而那个文件不在允许清单。补法：加一行
   `'fs_patch': _ToolSpec(KIND_EDIT, '🧩', '打补丁', '补完了')`（glyph 要在
   `assistant/cards._STEP_GLYPHS` 闭集内，或沿用 `_OTHER_SPEC.glyph`）。
2. **不贴动作红线**：见 §三.8（`_ACTION_TOOL_NAMES` 的精确集合断言在允许清单外）。
3. **不认识"新建/删除/改名/复制/二进制"**：统一拒绝并指路（这是能力面裁决，不是缺陷）。
4. **不做 fuzz 定位**：上下文不符就拒绝，不会"猜最像的那一处"。这是有意的取舍——fuzz 会把
   "改错地方"变成"改成功了"。
5. **回滚不是真事务**：跨文件没有原子原语；失败时按备份退回去，退不回去的如实报"请手动核对"。
   有测试覆盖"第 2 个文件失败 → 第 1 个文件回到原样"，但**没有**覆盖"回滚本身也失败"的真实
   磁盘场景（只能靠 `_rollback` 的分支逻辑 + 文案，未做注入验证）。
6. **多 hunk 的 `new_start` 没参与校验**：只校验 `old_start`（统一 diff 套用的标准做法），
   模型的 `new_start` 写错不会报错（结果内容仍然正确）。想严格校验它需要在套用后逐 hunk 回算
   行号，本批没做——**不认为需要**，但记在这里以免被当成漏读。
7. **未跑全量 pytest**（任务硬约束），也未跑 `python -m pet`（禁止）。
8. **允许清单内唯一一处改写既有行**：`_SENSITIVE_ARG_KEYS`（+`'patch'`），理由与证据见 §三.7。

## 九、别的批次可能踩到的冲突点

1. **`docs/INDEX.md`「PR 报告存档」段**同时被多个批次追加（本轮之前已有 12 条同段落条目）。
   本批按"一行一条"追加在段尾；若两批同时追加，合并判据是"两条 `grep` 都在"。
2. **`pet/chat/agent_tools.py` 的 `agent_registry` 末尾**现在多了一个挂载块（`fs_patch`）。
   任何"在 `agent_registry` 末尾再追加一族"的批次会遇到位置竞争：本批刻意放在**最后**，
   下一批追加时要排在 `fs_patch` 之后（`tests/test_agent_tools.py::test_fs_patch_is_appended_at_the_tail_of_the_write_assembly`
   钉住 `names[-1] == 'fs_patch'`，会红——那时把顺序想清楚再改断言，不要直接删）。
3. **`_ACTION_TOOL_NAMES` 的精确集合**在 `tests/test_memory_v2c_semantic.py:413`。任何想把
   `fs_patch` 登记成动作工具的批次必须同时改那一行，否则立刻红。
4. **`write_tools()` 的四件套**在 `tests/test_agent_directory_ops.py:139` 有精确集合断言：
   若有人把 `fs_patch` 塞进 `write_tools`（从而让调度器拿到它），那里会红，且
   `test_the_wiring_adds_no_tool_on_either_side` 的负向清单不会替它兜住。
5. **`_SENSITIVE_ARG_KEYS`** 里多了 `'patch'`：任何按这个集合做"哪些参数要脱敏"的批次要知道
   它现在是 5 个键。
6. **`pet/chat/agent_write.py` 的 `write_kind_and_target` / `_admissibility_error`** 多了
   `fs_patch` 分支：写授权内核（P7）那批若再来改这两个函数，注意"多路径工具"这一类
   （`target=None`）的存在。
7. **新文件 `pet/chat/agent_patch.py` 是 CRLF**（`pet/` 下 327 个全 CRLF、42 个全 LF，是多数
   派；同族的 `agent_write.py` 也是 CRLF）。不要把它当"整份重写"。
8. **`PATCH_MAX_*` 四个常数**被 `tests/test_agent_patch.py::test_the_limits_are_the_declared_numbers`
   逐字钉住：改上限必须同时改用例（逼一次人看报告）。
