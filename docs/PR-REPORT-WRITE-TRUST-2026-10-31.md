# 写文件按次确认：三档授权（P7，2026-10-31）

**缺口**：`chat_agent_write_enabled` 一开，`fs_write` / `fs_edit` / `fs_move` **全部无确认**
（`pet/chat/agent_write.py` 里 `confirm` 零命中）。同一份代码里执行命令是有逐次确认的
（`chat_agent_exec_trust_mode` + `TrustConfirmBroker`），写文件没有——用户最怕的那件事
（"它自己把我的文件改了"）当时只有三道**事后**防线：工作区围栏、`.feiyu-backup`、`fs_undo`。

本批补的是**授权粒度**这一层，不新增任何工具能力：能在「逐条确认 / 工作区内免确认 /
完全免确认」之间区分，**破坏性写（覆盖已有文件、移动）与新增写区别对待**，**无确认面时
fail-closed 拒绝并给可读理由**，**免确认记录写不出去就回落确认**。

**没有新增任何偏好键**：写授权今天没有独立的落盘载体（`pet/config.py::_AUTHORIZATION_KEYS`
只有 `chat_agent_exec_trust_mode`），新增键要先过 `docs/SETTINGS-CHANGE-GATES.md`，本批
**不做**，缺口与确切补法写在 §5。

## 1. 修改文件说明

本树（`D:/dsh-pet-wt-cpu`）**不是 git 仓库**：增删行数由开工前逐字节核对过的基线
`diff -u` 数出。基线取 `D:/dsh-pet-wt-main`（同一批的平行树 `D:/dsh-pet-wt-pipe` 与它
在这三个文件上**逐字节相同**，`diff -q` 空输出，所以基线可信）。

| 文件（绝对路径） | 行数 | 增删 | 改了什么、为什么 |
|---|---|---:|---|
| `D:/dsh-pet-wt-cpu/pet/chat/exec_trust.py` | 408 → **556** | **+171 / −23**（净 +148） | 三档写授权的**纯策略层**：`WRITE_TRUST_CONFIRM/WORKSPACE/ALWAYS`、`WRITE_KIND_CREATE/OVERWRITE/MOVE`、`WRITE_TRUST_TABLE`（档位 × 危险类的唯一真值）、`write_trust()`（归一化，脏值落最严）、`write_decision()`、`write_tier_copy()`（设置页与报告共用同一份措辞）、`append_write_record()` / `write_record_path()`（免确认记录，flush + fsync，写不出去返回 `False`）。顺手把"追加一行 + 轮转 + fsync"抽成模块级 `_write_json_line()`，供执行记录与写记录共用（两个写者各写一遍，fail-closed 的判据迟早会漂）。**执行授权那一路的返回值、日志文案级别之外行为零变化**（`test_exec_trust.py` 62 条逐条绿）。 |
| `D:/dsh-pet-wt-cpu/pet/chat/agent_write.py` | 2118 → **2354** | **+240 / −4**（净 +236） | `WriteAuthorizer`（档位 + 确认面 + 记录面三注入，每次写现读档位、失败方向一律更严）、`write_kind_and_target()`（危险类判定：**目标已存在 = 覆盖**、`fs_edit` 固定覆盖、`fs_move` = 移动）、`_authorized()`（先过授权再动手）、`_admissibility_error()`（只在拒的那一次把围栏/参数的真话找回来，不让"需要确认"顶掉"不在工作区里"）、`_no_surface_text()` / `_denied_text()`（可读理由，原因码复用既有 `no_surface` / `denied_by_user`）。`write_tools()` 加**三个可选关键字参数**并包住三个 handler 的闭包；模块补 `logging` / `log` / `time` / `Callable` / `exec_trust`。**`fs_write` / `fs_edit` / `fs_move` / `fs_undo` 四个函数体、`_write_file` / `_move_under_lock` / `_undo_*` / `_backup_*` 一行未动**（`fs_undo` 干脆不进授权层）。 |
| `D:/dsh-pet-wt-cpu/pet/assistant/settings.py` | 1365 → **1378** | **+14 / −1**（净 +13） | 新增纯函数 `write_tier_hint()`，把**当前**写授权档位那句话接在「允许写文件」那一行的展开说明后面。措辞取自 `exec_trust.write_tier_copy(DEFAULT_WRITE_TRUST)` 而不是手写一句"不问"——界面与工具层因此**不可能各说各的**。免确认执行那一行**一个字没改**（它有 `len(full) <= 130` 的既有断言）。 |
| `D:/dsh-pet-wt-cpu/tests/test_write_trust.py` | 新文件 **524 行 / 48 条** | +520 / −0 | 三档 × 四类写工具真值表、端到端三档行为、无确认面拒绝、记录 fail-closed、`fs_undo` 三档等价、不双重拒绝、围栏理由不被顶掉、既有键零改动、设置页文案一致、两条性能守卫。 |
| `D:/dsh-pet-wt-cpu/docs/PR-REPORT-WRITE-TRUST-2026-10-31.md` | 新文件 | +1 篇 | 本报告。 |
| `D:/dsh-pet-wt-cpu/docs/INDEX.md` | — | **+1 行（本批）** | 「PR 报告存档」段追加本报告一条（三章标题与索引登记由 `tests/test_pr_report_discipline.py` 机器校验，**427 passed**）。对基线 `diff` 有 2 行新增：另一行是**开工前本树已带**的 issue #406/#408 条目（该批文件的 mtime 早于本批开工），不是本批写的。 |

**被允许改但一个字没动的**：`tests/test_exec_trust.py`、`tests/test_exec_trust_settings.py`、
`tests/test_agent_write.py`、`tests/test_agent_tools*.py`、`tests/test_assistant_settings.py`、
`tests/test_tool_metadata.py` ——**既有断言改写 0 处、删除 0 处**（这是默认档取
`DEFAULT_WRITE_TRUST = always` 的直接收益，见 §4.1）。
**禁改文件一律未碰**：`pet/assistant/panel.py`、`task_log.py`、`cards.py`、`commands.py`、
`plan*`、`ask_card.py`、`slash_palette.py`、`pet/chat/agent_tools.py`、`agent_progress.py`、
`fs_*.py`、`attachment_*.py`、`pet/overlay_shell.py`、`pet/window.py`、`pet/agent_link/**`、
`pet/app.py`、`pet/modern_settings_dialog.py`、`pet/chat/widgets.py`、`tests/test_architecture.py`、
`pet/config.py`（**新增授权键就在这个文件里，本批不许动**）。
零新增依赖 / 线程 / 定时器 / 网络 / 视觉改动（无截图，UI 只多一段文字）。

## 2. 性能分析

**实测环境**：Windows 11 / Python 3.13.7 / PySide6 / 本机实时防护开启；同一进程内交替 A/B、
n 见各条、中位数 + p95。脚本存档 `.scratch/write-trust/bench.py`、`ab-fs-write.py`、
原始输出 `.scratch/write-trust/bench-1.log`。

| 量 | 实测中位 | p95 | 样本 |
|---|---:|---:|---:|
| `write_decision()`（纯查表，策略层本身） | **0.50 µs** | 0.80 µs | 20 000 |
| `write_trust(" Workspace ")`（归一化） | **0.30 µs** | 0.40 µs | 20 000 |
| **一次授权判定（`always` 档、通过）** | **68.10 µs** | 110.00 µs | 2 000 |
| 其中：危险类判定唯一的那次 `Path.exists()` | 56.4 µs | 92.3 µs | 300 |
| 需要问的那一档（`workspace` + confirmer 答 yes） | **0.90 µs** | 1.00 µs | 20 000 |
| 配了记录面：一次记录落盘（`flush + fsync`） | **941 µs** | 1 574 µs | 200 |
| 对照：`resolve_workspace_path()`（围栏四道检查，**授权层刻意不调用**） | 785 µs | 1 077 µs | 300 |
| `fs_write` 端到端（新建小文件，经 `fs_write`） | 11 615 µs | 15 910 µs | 200 |
| `fs_write` 端到端（经真 `ToolRegistry`，A/B 两轮） | 基线 **5.36 / 5.21 ms** → 本批 **5.29 / 5.31 ms** | 7.66/7.18 → 7.76/7.36 | 200×4 |

逐条回答「稳态开销 / 新增路径成本与触发频率 / 有无新的系统调用 / 内存」：

1. **稳态开销**：一次授权判定 **68 µs，占一次 `fs_write`（5.2–5.3 ms）的约 1.3%**；整调用
   A/B 两轮读数 **5.36→5.29、5.21→5.31 ms**，差值符号不一致、落在噪声带内（±0.15 ms）
   ⇒ **只敢主张"没测出退化"**，真实增量由分相那 68 µs 解释。一个回合通常写 1–5 个文件，
   合计 **0.07–0.34 ms/回合**。
2. **新增路径成本与触发频率**：判定在**每次写工具调用**上跑一次（不是每帧、不是每次渲染）。
   未配记录面时**每次只有一次 `Path.exists()`**（本机 56 µs，大头是文件系统与实时防护，
   不是这一层）。**刻意没有复用 `resolve_workspace_path()`**：它 785 µs（14×），而它给出的
   信息对"新建还是覆盖"没有增量（`workspace / raw` 的 `exists()` 与它同真同假），每次写先跑
   一遍等于把写放大一半；真到写的那一刻，能不能写仍由 handler 自己那道围栏决定。
   有一条**结构性守卫**（`test_the_per_write_classification_does_not_run_the_full_fence`）
   钉住"授权判定不许调用围栏解析"，不靠时间阈值。
3. **新的系统调用 / 磁盘 / 网络 / 线程**：**没有新的网络与线程**。新增的系统调用只有那一次
   `stat`（`exists()`）。**只有配了记录面（`record_dir`）才会多一次磁盘追加 + `fsync`
   （941 µs/write）**——默认两个真实装配点都不配，所以默认路径零新增写盘。
4. **内存**：常驻只多三张常量表（三档 × 三类 = 9 个字符串引用 + 三句文案，量级 ~1 KB）；
   `WriteAuthorizer` 每次 `write_tools()` 装配一个（4 个属性），随注册表一起被回收；
   `_write_json_line()` 不缓存句柄。10 万次判定后无累积对象（纯查询，无缓存无字典增长）。

**估算与实测分开标注**：上表每一格都是本机实测。**估算**只有一条：CI 慢 runner 上 `exists()`
可能比 56 µs 更贵，用例的上界因此放到 **5 000 µs（30–90× 余量）**，它只是"别把授权层做成
I/O 大户"的粗闸，真正的守卫是上面那条结构断言。

## 3. 实机运行记录

（本批交付物是**授权策略层**，产品可执行行为在默认档下逐调用不变，因此没有"新的用户可见
行为"可截；下面给的是本机真实命令与真实输出。）

### 3.1 先红后绿

红（实现前，`tests/test_write_trust.py` 收集期就炸）：

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_write_trust.py
tests\test_write_trust.py:44: in <module>
    ("confirm", et.WRITE_KIND_CREATE): et.WRITE_ASK,
E   AttributeError: module 'pet.chat.exec_trust' has no attribute 'WRITE_KIND_CREATE'
1 error in 1.20s
```

（原始输出存档 `.scratch/write-trust/red-01-collect.log`。）

绿（实现后）：

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_write_trust.py
48 passed in 2.82s
```

### 3.2 验收门（任务书指定）

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_exec_trust.py tests/test_exec_trust_settings.py tests/test_agent_write.py \
    tests/test_agent_tools.py tests/test_tool_metadata.py tests/test_architecture.py
343 passed, 1 skipped in 27.32s
```

### 3.3 相关测试全集（`rg -ln "exec_trust|agent_write" tests/` = 58 个文件）

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider $(cat .scratch/write-trust/related-tests.txt)
1 failed, 1905 passed, 2 skipped, 1 warning in 333.49s (0:05:33)
FAILED tests/test_assistant_plan_mode.py::test_off_after_void_injects_nothing_even_though_the_artifact_exists
```

那条红**与本批无关**，是既有的**跨分钟边界** flake：用例逐字节比较两段提示词，而提示词里
带当前时刻，跑过了 `09:09 → 09:10`：

```text
E       - -30 周五 09:09。对话记录中用户消
E       + -30 周五 09:10。对话记录中用户消
```

单独复跑即绿（`1 passed in 12.67s`），且它不 import `exec_trust` / `agent_write`。
**未跑全量**（任务书硬约束）。

### 3.4 关键断言的真机读数（不是"跑过"，是"读到什么"）

- 三档 × 四类写工具：`always` 档四件套全部无提问执行、`confirmer.calls == []`；`workspace`
  档新增写不问（`calls == []`），覆盖/编辑/移动各问一次且 `kind` 分别是
  `overwrite / overwrite / move`；`confirm` 档连新建都问。
- 无确认面：`fs_write` 覆盖被拒，`outcome.code == "no_surface"`，文件**字节数与 mtime 都没动**
  （`read_bytes()` 相同、`st_mtime_ns` 相同），理由里含「没有可用的确认窗口」且**不回显路径**。
- 记录 fail-closed：记录目录指向一个文件 → `no_surface` 拒绝、目标文件仍是 `原始内容\n`；
  同一条件下给了确认面（答 yes）→ **照常写成功**（回落的是"问一句"，不是"一律拒绝"）。
- `fs_undo`：三档各跑一遍，恢复出的字节**三份完全相同**且等于原始字节，`confirmer.calls == []`，
  记录文件为空。
- 不双重拒绝：外层 `destructive_confirmed=False` 时句子是外层的（「是破坏性动作…」），
  内层 confirmer **一次都没被问**；内层拒时整段文本里「没有执行」只出现 **1 次**。
- 既有键零改动：`chat_agent_write_enabled` 默认仍是 `True`、
  `config._AUTHORIZATION_KEYS == {"chat_agent_exec_trust_mode"}`、
  `cfg.data` 里**没有** `chat_agent_write_trust_mode`。

### 3.5 设置页文案的实机回读（`QT_QPA_PLATFORM=windows`）

```text
$ QT_QPA_PLATFORM=windows PYTHONPATH=. python .scratch/write-trust/shot-settings.py
ROW-TEXT-LEN: 124
HAS-TIER-SENTENCE: True
TIER-SENTENCE: 写文件现在的授权档位：完全免确认：新建、覆盖、移动都不问（工作区外的写入一律拒绝，改写有备份、能撤销）。
SHOT: .scratch/write-trust/settings-windows.png 36997 bytes (940, 680)
```

截图逐张看过：中文字形正常（offscreen 下会全是方块，所以这一条必须用 `windows` 平台跑），
「允许写文件」那一行仍是「收起态一行 + 了解更多」，**没有**新增控件、没有布局变化——变长的
只有展开区那段文字。图上「允许执行命令」一行的小字有重叠观感，那是本批之前就有的
`grab()` 未走完整 polish 的截图口径（该行文案本批一个字没改）。

## 4. 判据与取舍（复核时最该看的三处）

### 4.1 默认档是 `always`，不是 `confirm`（**这是本批最重要的一个取舍**）

写授权今天**没有落盘载体**。若把缺省设成 `confirm`（"最安全"的直觉），默认用户的所有
`fs_edit` / 覆盖写都会因为"没有确认面"被拒——那不是安全加固，那是把功能关掉。所以：

- `DEFAULT_WRITE_TRUST = WRITE_TRUST_ALWAYS`：**"没有这个键"= 与引入本层之前逐调用一致**；
- `STRICTEST_WRITE_TRUST = WRITE_TRUST_CONFIRM`：**归一化兜底**（`write_trust()` 收到
  `True` / `"yes"` / `["workspace"]` / `None` 这类脏值一律落最严）。

这两件事**不是同一个数**，代码里分开命名、报告里分开写。默认档取 `always` 的直接证据是
§3.3 那 1905 条绿：既有写工具用例一条都没改。

### 4.2 破坏性写 vs 新增写：判据是**运行时**的 `exists()`，不是工具名

`fs_write` 的同一份 handler 既能新建也能覆盖，所以危险类必须在**调用时**判：
`write_kind_and_target()` 里 `fs_write` 走 `target.exists() ? overwrite : create`，
`fs_edit` 固定 `overwrite`（它读→改→写，永远改一个已存在的文件），`fs_move` 固定 `move`
（源真的被删掉）。判错的方向只可能是"多问一句"：`..` 与链接都由文件系统解析，判据是同一个
对象；真到写的那一刻仍由 handler 自己那道围栏决定。

### 4.3 不双重拒绝：两层各说一句，且**永远只有一句**

外层的 `destructive_refusal`（`agent_tools.py`，判据是 `ToolSpec.destructive` + 装配方的
`destructive_confirmed`）本批一个字没动；内层是写授权。两条路的先后由注册表决定：
外层先拒则内层**一次都不跑**（用例断言 confirmer 零调用、句子是外层那句）；外层放行则只有
内层那一句（用例断言「没有执行」只出现一次）。**原因码不新造**：要确认而没有确认面 =
既有的 `no_surface`，用户拒绝 = `denied_by_user`（两句人话都取自既有那一套，
`agent_progress.DENIED_CODES` 因此不需要改，`terminal_reason.TOOL_DENIED_CODES` 也不需要）。

## 5. 没做到 / 已知差异（照实写）

1. **三档里只有两档今天能被用户选到，中间那一档"工作区内免确认"目前只能由装配方显式传**
   （`write_tools(..., trust="workspace")`）。原因：写授权**没有独立的落盘键**，而新增键必须
   同时改三处本批禁改的地方：
   - `pet/config.py`：`DEFAULTS` 加 `"chat_agent_write_trust_mode": "always"`、
     `PERMISSION_KEYS`/清洗表加一行、**并把它放进 `_AUTHORIZATION_KEYS`**（不放进这份已提交
     快照，就会出现"界面显示要确认、实际没确认"）；
   - `pet/chat/agent_tools.py::build_registry` 与 `pet/scheduler/runtime.py::_build_registry`
     各加一个关键字（`trust=lambda: write_trust_persisted(config)`）；
   - `pet/assistant/settings.py` 加一行三态控件（本批已把**文案**接好，见 §1）。
   这套改动按 `docs/SETTINGS-CHANGE-GATES.md` 的要求属于"新增持久设置"，需要单独一批走准入
   （默认值、迁移、恢复路径、搜索别名、跨平台矩阵都要写全）。**本批没有偷偷加键**，有断言钉住。
2. **两个真实装配点没有传 `trust` / `confirmer` / `record_dir`**（同样因为上面那两处禁改文件）。
   所以默认行为逐调用不变——这既是"没有回归"的原因，也是"P7 还没对用户生效"的原因。
   缺的正是那 2 行；`write_tools()` 的三个参数为此一次备好，接上是纯加法。
3. **拒绝会先发一条 `start` 播报**。外层 `destructive_refusal` 在 `ToolRegistry.run_stream`
   里、先于 `start` 判定；写授权在 handler 里，所以拒绝之前已经先发了一条"正在写"。终态是
   `denied`、文件一个字节没动，但那一行确实早了。要完全对齐必须把判定上移进
   `ToolRegistry.run_stream`（`pet/chat/agent_tools.py`，本批禁改）。
4. **配了记录面之后每次免确认写多 941 µs（一次 `fsync`）**。默认不配 ⇒ 默认路径零新增写盘；
   是否值得给写也建一份逐条证据，属于接线那一批的产品裁决（执行侧已经有 `exec-trust.jsonl`，
   写侧文件名已定为 `write-trust.jsonl`，`read_recent()` 按 `kind` 过滤，两者不会互相污染）。
5. **UI 只有一段文字**：「允许写文件」那一行的展开说明多了一句当前档位（§3.5 有
   `windows` 平台的回读与截图）；无布局改动、无新控件、免确认执行那一行一个字没动。

## 6. 别的批次可能踩到的冲突点

1. **`pet/chat/agent_write.py` 的 `write_tools()` 签名多了三个关键字参数**（都有默认值）。
   若另一批也在同一条 `lambda args: fs_write(...)` 上加东西，会与我这三个 `_authorized(...)`
   包装撞行——冲突点在 `write_tools()` 的函数体（我在 `_clip` 之后到 `write_tools` 之间新增了
   约 200 行，并把三个 handler 包了一层）。**`write_tools` 的 `ToolSpec` 字段（`destructive` /
   `artifact_arg` / `timeout_s`）一个都没改**，所以 `tests/test_tool_metadata.py::TRUTH_TABLE`
   与 `test_agent_tools_k5_fix_round` 不受影响。
2. **`exec_trust.py` 里 `_append_locked` 现在委托给模块级 `_write_json_line`，
   `TrustConfirmBroker._rotate_if_needed` 被删了**（变成模块级函数的一部分）。别批若引用那个
   私有静态方法会断（全仓 `grep` 过：只有它自己）。
3. **`pet/assistant/settings.py` 的「允许写文件」行 detail 变长了**：若别批有按整段相等比较
   该行文案的断言会红（现有断言都是 `in` 子串，所以本批没红）。免确认执行那一行**没动**
   （它有 130 字上限断言）。
4. **`_AUTHORIZATION_KEYS` 仍是单键**：接线那一批要把它扩成两个键，同时记得
   `Config.refresh_persisted_authorization` / `_withdraw_persisted_authorization` 会按集合
   迭代，`reset` 的授权快照更新也在那里——**别只加清洗不加快照**。
5. **`fs_move` 的危险类固定是 `move`**，即使目标是工作区内的空位（"重命名"）。这是刻意的
   （源真的被删掉），别批若要区分"重命名 vs 归档"必须再拆一类，同时更新
   `WRITE_TRUST_TABLE`（三张表都要补，`write_decision` 对未知类默认 `ask`）。
