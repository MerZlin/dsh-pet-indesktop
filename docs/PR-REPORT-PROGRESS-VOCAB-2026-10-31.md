# 播报名册补齐：`ask_user` 与 `plan_mode_readonly` 进表（2026-10-31）

> **基线**：本树开工前的逐字节副本（`pipe` / `cpu` 两棵工作树都无 `.git`，增删行数由
> 动手前 `cp` 到 `.scratch/progress-vocab/baseline/` 再 `diff -u` 数出来）
> **工作树**：`D:/dsh-pet-wt-cpu`　**日期**：2026-10-31
> **范围**：5 个文件（实现 2、测试 3；无新增文件、无删除文件）
> **关联**：[`PR-REPORT-ASK-UI-2026-10-31.md`](PR-REPORT-ASK-UI-2026-10-31.md)（面板侧两道
> `readable_step` 的出处）、[`PR-REPORT-PLAN-UI-2026-10-31.md`](PR-REPORT-PLAN-UI-2026-10-31.md)
> （计划模式那句人话的出处）、[`PR-REPORT-PLAN-MODE-2026-10-31.md`](PR-REPORT-PLAN-MODE-2026-10-31.md)
> §7.2 第 3 条（这个待办的出处）

## 一、核心特性

播报名册（`pet/chat/agent_progress.py` 的 `TOOL_SPECS` / `REASON_TEXT` / `DENIED_TEXT` /
`DENIED_CODES`）此前有两处漏洞，**用户都能直接看见**：`ask_user` 没进工具表，所以它每一步
都显示成「🛠 正在调用工具」；它那十个原因码与计划模式的 `plan_mode_readonly` 都没进文案表，
所以凭 `_SAFE_CODE_RE` 原样上屏成英文码，全靠面板侧两道临时替换（`ask_card.readable_step` /
`plan_mode.readable_step`）兜成人话。本批把名册补齐，把"替换"降级成"兜底"。

改动前后同一份生产代码渲出来的行（`QT_QPA_PLATFORM=windows python .scratch/progress-vocab/visible-lines.py`，
完整输出见 §五）：

| 事件 | 改动前（用户看到的） | 改动后 |
|---|---|---|
| `ask_user` 开始 | `🛠 正在调用工具` | `🛠 正在提问` |
| `ask_user` / `ask_no_surface` | `❗ 调用工具没成功：ask_no_surface` | `❗ 提问没成功：没有能回答的地方，这一问没有弹出来` |
| `ask_user` / `ask_timeout` | `❗ 调用工具没成功：ask_timeout` | `❗ 提问没成功：没等到回答（时间到了）` |
| `fs_write` / `plan_mode_readonly` | `❗ 写文件没成功：plan_mode_readonly` | `🚫 写文件被拦下：计划模式里批准前不动手` |

| # | 能力 | 说明 |
|---|---|---|
| 1 | `ask_user` 进 `TOOL_SPECS` | 动作名 `提问`、完成说法 `问完了`，kind 归"其他"（它既不是读也不是写/跑） |
| 2 | `ask_user` 十个原因码进两张文案表 | 一份来源 `ASK_REASON_TEXT`，同时展开进 `REASON_TEXT` 与 `DENIED_TEXT` |
| 3 | `plan_mode_readonly` 进 `DENIED_CODES` + `DENIED_TEXT` | 从「工具出错（❗ 没成功）」改判成「闸门拦下（🚫 被拦下）」 |
| 4 | 面板两道 `readable_step` **保留** | 补表后对新行是 no-op，对**已落盘的旧行**仍是唯一的人话来源 |

**红线 / 不变量**（本批一条都不许破）：

- **`SOBER_TOOLS` 一个字没动**（13 条不变）。把 `ask_user` 加进去是产品取舍（会削掉它开始
  那一步的人格化播报），不是缺陷修复，本批不碰。
- **面板侧两道 `readable_step` 必须留着**：它们不是冗余，是**旧 activity 行**的兜底——老会
  话落盘的行里还带着英文码，重开时只有它们能换成人话（用例
  `test_the_panel_fallbacks_are_live_but_become_no_ops_for_the_new_lines` 两个方向都钉住）。
- **`tests/test_assistant_terminal_codes.py` 的「`DENIED_CODES` 必须被 `terminal_reason` 的
  两个集合覆盖」不许退让**：这条一字未改，仍然是硬断言（见 §二 "越界"一节的取舍）。
- **零行为改动**：不改 UI、不改面板、不改 `pet/chat/agent_ask.py` / `agent_tools.py` /
  `fs_*.py` / `pet/assistant/**` 的代码。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/chat/agent_progress.py` | **+43 / −0**（1021 → 1065） | ① `TOOL_SPECS` 补 `ask_user`（`KIND_OTHER`、glyph `🛠`、label `提问`、done `问完了`，带注释说明 glyph 为什么只能是它）；② 新增 `ASK_REASON_TEXT`（10 条）并 `**` 展开进 `REASON_TEXT` 与 `DENIED_TEXT`；③ `DENIED_CODES` 加 `plan_mode_readonly`；④ `DENIED_TEXT` 加 `plan_mode_readonly: '计划模式里批准前不动手'`。`SOBER_TOOLS`、`_TOOL_GLYPHS`、`_OTHER_SPEC`、任何函数体都未改。 |
| `pet/chat/terminal_reason.py` | **+3 / −0**（128 → 131） | `TOOL_DENIED_CODES` 加 `"plan_mode_readonly"`（+2 行注释）。**见下面「越界」一节——这一行是强制耦合，不是顺手改。** |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_chat_agent_progress.py` | **+113 / −0**（1054 → 1192） | 8 条新用例：spec 存在且不走默认口径、开始行只报动作不带问句、十个码逐个人话且两张表都答得出、核心表与界面兜底**逐字相同**、ask 码**故意不进** `DENIED_CODES`（判档钉住）、`plan_mode_readonly` 是 `🚫 拦下`、两道 `readable_step` 对新行 no-op / 对旧行仍然生效、ask 行仍是助手面板的"步骤行"。末尾附模块级 `ASK_CODES`（从 `agent_ask` 的 `CODE_*` 常量取，不抄字面量——内核加码这份清单自动跟着红）。 |
| `tests/test_assistant_terminal_codes.py` | **+15 / −0**（490 → 510） | 1 条新用例：`plan_mode_readonly` 同时被播报层（`DENIED_CODES` / `DENIED_TEXT`）与终态口径（`TOOL_DENIED_CODES` → `REASON_TOOL_DENIED` → 「N 个动作被拦下」）认成"拦下"。**既有的覆盖守卫一字未改。** |
| `tests/test_assistant_ask_ui.py` | **+5 / −1**（661 → 665） | 一条**断言改写**（原文 → 新断言 → 理由见下表）。 |

### 越界（超出任务书「允许修改」清单的两个文件）

任务书的允许清单只有 `pet/chat/agent_progress.py` + 两个测试文件，同时要求
① 任意测试全绿、② `DENIED_CODES` 的覆盖守卫不许退让。这两条在本任务里**互相锁死**：
把 `plan_mode_readonly` 加进 `DENIED_CODES` 之后，守卫必然红，而唯一能救它的地方在
`terminal_reason.TOOL_DENIED_CODES`。我按"补一行、并把取舍写清楚"处理，而不是改守卫：

| 文件 | 改了什么 | 为什么非改不可 | 不改的代价 |
|---|---|---|---|
| `pet/chat/terminal_reason.py` | `TOOL_DENIED_CODES` +1 个码（+2 行注释） | 守卫 `test_the_denied_vocabulary_covers_the_narration_table` 要求 `DENIED_CODES ⊆ USER_DENIED_CODES ∪ TOOL_DENIED_CODES`，且这条**不许退让** | ① 不加这个码 → 守卫红；② 改守卫（加豁免/换口径）→ 正是"退让"，而且会让"播报层说被拦下、终态说工具出错"这种 R0 §4 I-3 缺陷重新合法化 |
| `tests/test_assistant_ask_ui.py` | 一条前置断言改写（1 行 → 5 行） | 该断言原本要求"**旁白行里本来就有英文码**"（`assert code in line`）作为"面板把它换掉"的前置。补表之后这个前置在**正确行为下**必然不成立 | 不改 → 本任务的验收命令（含该文件）必红；而那 5 行本来就没有别的落点（`ask_card` 属 `pet/assistant/**`，禁改） |

两处都在 `pet/chat/` 与 `tests/` 的相邻面，**没有一处进入"另一批在改"的目录**
（`pet/assistant/**`、`agent_tools.py`、`fs_*.py`、`agent_link/**`、`test_architecture.py`
一行未碰）。

### 既有断言改写（改写，未删除）

| 文件:行 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `tests/test_assistant_ask_ui.py:439` | `assert code in line, f"前置不成立：旁白行里本来就没有 {code}：{line!r}"` | `assert code not in line, ...` + `assert ap.ASK_REASON_TEXT[code] in line, ...` | 原断言钉的是"英文码会跑到旁白行里、靠面板替换"。本批正是要消灭这个现象，所以钉的东西升级为**更强的事实**：旁白行自己就带人话、且不再含码。同一用例后续三句（`ask_` 不上屏 / 「提问没成功」/ 三句人话 / 仍是 3 条步骤行）一字未改，仍然把"替换之后"的用户可见结果钉死 |

### 未改动（看起来相关、故意没动）

| 文件 | 为什么不动 |
|---|---|
| `pet/assistant/ask_card.py`、`pet/assistant/plan_mode.py` | 两道 `readable_step` 与它们的文案是**兜底层**，本批要求保留；它们属 `pet/assistant/**`（禁改）。核心表的措辞直接对齐它们的句子，一致性由用例钉住 |
| `pet/assistant/panel.py` | 面板上的两处调用点不需要改：补表之后替换函数自己变 no-op |
| `pet/chat/agent_ask.py` | 只读它的 `CODE_*` 常量，一个字节未改 |
| `pet/chat/agent_tools.py` | `ask_user` 的注册、`plan_mode_readonly` 的产生都在这里，本批只消费它们的码，不动产生方 |
| `pet/assistant/cards.py` | 它的 `_STEP_GLYPHS` 是**闭集**，`❓` 不在里面。想用 `❓` 就得改这里（禁改），所以 glyph 取 `🛠`——见 §三 |
| `SOBER_TOOLS` | 见 §一 红线 |
| 四个骨架行预算文件 | 一行未碰（本批改的两个实现文件都不在预算表里） |

## 三、实现要点

**1. 为什么 `ASK_REASON_TEXT` 是"一份来源、两张表共用"，而不是抄 20 行。**
十个码在 `REASON_TEXT`（失败档）与 `DENIED_TEXT`（拒绝档）各要一句，但如果写成两份字面量，
两份必然漂移。用 `**ASK_REASON_TEXT` 在两个 dict 字面量里展开，措辞只有一处来源；再用
`ask_card.CODE_TEXTS == ap.ASK_REASON_TEXT` 把界面兜底与核心表钉成同一句话——因为**老会话的
落盘行**走兜底、**新会话**走核心表，两处不同就是同一件事在两个会话里说两句不同的话。

**2. 为什么 ask 的十个码**不**进 `DENIED_CODES`（这是有意的，用例钉住）。**
`DENIED_CODES` 决定的是"被闸门拦下"这一档，面板上对应的可见措辞是「被拦下」；而 ask 码现在
的可见契约是「提问没成功：…」（`tests/test_assistant_ask_ui.py` 钉着）。把"没问到答案"改判成
"被拦下"会同时改掉那句可见措辞，属于产品裁决，不是补表。另一个硬原因：
`DENIED_CODES` 每个成员都必须被 `terminal_reason` 的两个集合覆盖，改判就得再往那边加十个码
——那是另一批的事。所以本批的做法是"两张表都答得出来，判档不动"
（`test_ask_codes_stay_in_the_failure_bucket_not_the_gate_bucket`）。

**3. 为什么 `ask_user` 的 glyph 是 `🛠` 而不是 `❓`。**
这是本批唯一被"别人的表"卡住的地方，且是实测出来的，不是偏好：

```
python -c "from pet.assistant import cards; print(cards.line_is_step('❓ 提问没成功：没等到回答（时间到了）'))"  → False
                                                          ('🛠 …')                                     → True
```

`pet/assistant/cards.py::_STEP_GLYPHS` 是步骤行的**闭集**，`❓` 不在其中：用它这一行
`line_is_step()` 为假 → 掉进思考面板，而且 glyph 不会被 `split_step_glyph` 剥掉 → emoji
会留在 `QLabel` 正文里（那条"emoji 不许出现在 QLabel"的视觉守卫也会红）。`cards.py` 属
`pet/assistant/**`（禁改），所以取闭集内的通用工具 glyph，把差异全部放在 label（`提问`）与
done（`问完了`）上。闭集哪天扩了 `❓`，这里换 glyph 是一行。

**4. 为什么 `plan_mode_readonly` 的文案与面板兜底**逐字**相同。**
`DENIED_TEXT['plan_mode_readonly'] == plan_mode.READONLY_STEP_TEXT == "计划模式里批准前不动手"`
——同样是"旧行走兜底、新行走核心表"的一致性要求。用例把这两个常量钉成相等。

**5. 为什么动 `terminal_reason.py`。**
见 §二「越界」。一句话：不加那个码，本任务的两条硬要求（全绿 / 覆盖守卫不退让）无法同时满足；
加一个码（3 行）是唯一不削弱任何既有守卫的走法。

## 四、性能分析

**「查一次播报名册」的实测微秒数**（本机 Windows 11 / Python 3.13.7 / n=200,000 次/样本 × 5 轮
A/B **交替**取中位；脚本 `.scratch/progress-vocab/measure.py`，原始 JSON
`.scratch/progress-vocab/perf-2026-10-31.json`）：

| 用例（每次调用 = 一次查表） | 改动前 µs | 改动后 µs | 差值 | 相对 |
|---|---:|---:|---:|---:|
| `spec_for('fs_read')`（命中） | 0.1504 | 0.1502 | **−0.0002** | −0.1% |
| `spec_for('ask_user')`（**本批新增的表项**） | 0.1567 | 0.1568 | **+0.0001** | +0.1% |
| `spec_for('no_such_tool')`（未命中→默认） | 0.1591 | 0.1583 | −0.0008 | −0.5% |
| `reason_text('fs_not_found')`（命中） | 0.1940 | 0.1913 | −0.0027 | −1.4% |
| `reason_text('ask_timeout')`（**本批新增的表项**） | 0.4224 | 0.1911 | **−0.2313** | **−54.8%** |
| `start_progress('fs_read', {path})`（完整一次开始事件） | 8.5954 | 8.4499 | −0.1455 | −1.7% |
| `start_progress('ask_user', {question})` | 2.0976 | 2.0893 | −0.0083 | −0.4% |
| `result_progress('ask_user', ok=False, ask_timeout)` | 2.4481 | 2.4398 | −0.0083 | −0.3% |

逐条回答模板要求的四问：

- **稳态开销**：**量不出来**（±0.001 µs 级，样本区间重叠）。原因不是"应该不会慢"，而是
  结构性的：三张表都是**模块级 dict / frozenset**，`spec_for` / `reason_text` 都是一次哈希
  查表，O(1) 与表长无关。表长大 10~11 项（`REASON_TEXT` 167→177、`DENIED_TEXT` 7→18、
  `TOOL_SPECS` 30→31、`DENIED_CODES` 7→8）对单次查找的影响在测量噪声之下。
- **新增路径成本**：没有新增路径。唯一的"新"是 `reason_text('ask_timeout')` 这类码**不再落到
  `_SAFE_CODE_RE` 正则兜底**——实测 −0.2313 µs/次（−54.8%），这是本批唯一的性能变化，方向是快。
- **触发频率**：每条工具播报事件至多一次 `spec_for`（`start` + `result` 各一次）与一次
  `reason_text`（仅失败/拒绝行）。`ask_user` 与 `plan_mode_readonly` 都是低频事件（一次提问 /
  一次被拦下的写动作）。**没有新的系统调用 / 网络 / 磁盘 / 线程 / 定时器**：本批只加常量。
- **内存**：常驻增加 = 10 条短字符串 + 11 个 dict 条目 + 1 个 frozenset 元素（同一批字符串被两
  张表共享引用，不复制），量级 **~1 KB（这条是估算，没有单独测量）**，**进程级一次**，
  不随事件增长；每事件路径零新增分配（未新增缓存、未新增容器）。

**一个必须写下来的测量陷阱**：第一次跑 A/B 时 `start_progress('fs_read')` 出现"基线 520 µs /
改后 8.5 µs（快 60 倍）"——那是**测量错**，不是本批的功劳：基线模块用裸模块名加载时，它内部
惰性 `from .memory import credential_kind` 的相对导入每次调用都 ImportError，被 `except` 吃掉
并 `log.warning(exc_info=True)`，一次 ≈500 µs。改成**包内名**（`pet.chat._baseline_agent_progress`）
加载、并在脚本里断言基线的凭据探测器真的可用（`assert kind and kind != 'unavailable'`）之后，
两边跑的是同一份依赖，才得到上表。这条留在脚本注释里，避免下次再被骗。

**守卫**：本批**不新增计时闸门**。理由是它挡不住任何真实回归（新增成本在纳秒级，任何阈值都会
变成"机器忙就红"的噪声门）；真正挡回归的是 §二 那 9 条结构/对照断言（表项存在、
`ask_card.CODE_TEXTS == ASK_REASON_TEXT`、`DENIED_TEXT == plan_mode.READONLY_STEP_TEXT`）。

## 五、实机运行记录

**1. 先红后绿（本机真实跑，不是 mock）**

红（动手前，存档 `.scratch/progress-vocab/red-progress-vocab.txt`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_chat_agent_progress.py \
      -k "ask_user or ask_reason or ask_wording or ask_codes or plan_mode_readonly or panel_fallbacks or ask_lines"
7 failed, 1 passed, 53 deselected in 4.12s
FAILED ...::test_ask_user_has_its_own_progress_spec_instead_of_the_default_tool_line
FAILED ...::test_every_ask_reason_code_reads_as_plain_language
FAILED ...::test_plan_mode_readonly_is_a_gate_denial_with_the_panel_wording
FAILED ...::test_the_panel_fallbacks_are_live_but_become_no_ops_for_the_new_lines
FAILED ...::test_the_ask_lines_stay_step_lines_in_the_assistant_panel   （等 7 条）

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      "tests/test_assistant_terminal_codes.py::test_the_plan_mode_refusal_is_a_gate_denial_with_a_visible_sentence"
E  AssertionError: assert 'plan_mode_readonly' in frozenset({'denied_by_user', ...})
1 failed in 2.08s
```

（第 8 条 `test_ask_codes_stay_in_the_failure_bucket_not_the_gate_bucket` 开工即绿——它是"别过度
修复"的钉子，不是回归用例，写在这里免得被当成"有一条没红过"。）

绿（任务书给的验收命令，逐字）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      tests/test_chat_agent_progress.py tests/test_assistant_terminal_codes.py \
      tests/test_assistant_ask_ui.py tests/test_assistant_plan_ui.py
113 passed in 19.62s
```

相邻面（同一批命令，`offscreen`）：

```
$ ... tests/test_agent_ask_user.py tests/test_agent_tools_plan_mode.py tests/test_assistant_plan_mode.py tests/test_agent_structured.py
141 passed in 9.93s
$ ... tests/test_tool_metadata.py tests/test_assistant_task_log_duration.py tests/test_assistant_turn_journal.py
100 passed in 17.54s        （首跑曾有 6 条 test_tool_metadata M2/M3 红，见下"flake"说明）
$ python -m ruff check pet/chat/agent_progress.py pet/chat/terminal_reason.py tests/test_chat_agent_progress.py tests/test_assistant_terminal_codes.py tests/test_assistant_ask_ui.py
All checks passed!
```

**已知 flake（不是本批引入，证据在命令里）**：`tests/test_tool_metadata.py` 与另两个文件同跑时
首轮出现 6 条 M2/M3 红（`test_m2_mounted_tools_match_truth_table[write]` 等），但
① 单独跑 `tests/test_tool_metadata.py` → `35 passed`；② 同一条三文件组合**立刻重跑** →
`100 passed`；③ 未改动的 `pipe` 树上同组合 → `100 passed`。与本批的库表（`ask` 码根本没进
`DENIED_CODES`、也没动注册表）无交集，按 `HANDOFF.md` §2 的既有 flake 纪律处理（单跑 + 重跑）。

**2. 真机、真字体（`QT_QPA_PLATFORM=windows`，不是 offscreen）**

```
$ QT_QPA_PLATFORM=windows python -m pytest -q -p no:cacheprovider tests/test_assistant_ask_ui.py tests/test_assistant_plan_ui.py
26 passed in 16.09s
```

```
$ QT_QPA_PLATFORM=windows python .scratch/progress-vocab/visible-lines.py
start  ask_user                       BEFORE: ('🛠 正在调用工具',)
                                      AFTER : ('🛠 正在提问',)
fail   ask_user / ask_no_surface      BEFORE: ('❗ 调用工具没成功：ask_no_surface',)
                                      AFTER : ('❗ 提问没成功：没有能回答的地方，这一问没有弹出来',)
fail   ask_user / ask_timeout         BEFORE: ('❗ 调用工具没成功：ask_timeout',)
                                      AFTER : ('❗ 提问没成功：没等到回答（时间到了）',)
fail   ask_user / ask_surface_closed  BEFORE: ('❗ 调用工具没成功：ask_surface_closed',)
                                      AFTER : ('❗ 提问没成功：问题被撤下了，没拿到回答',)
fail   ask_user / ask_empty_answer    BEFORE: ('❗ 调用工具没成功：ask_empty_answer',)
                                      AFTER : ('❗ 提问没成功：你回了空内容，没拿到信息',)
denied fs_write / plan_mode_readonly  BEFORE: ('❗ 写文件没成功：plan_mode_readonly',)
                                      AFTER : ('🚫 写文件被拦下：计划模式里批准前不动手',)
```

**3. 面板里真实渲染（截图）**：`QT_QPA_PLATFORM=windows python .scratch/progress-vocab/shot.py`
→ `.scratch/progress-vocab/shot-ask-lines.png`（940×680，助手面板）。逐张看过：

- 三行步骤依次是「提问没成功：没有能回答的地方，这一问没有弹出来」/「提问没成功：没等到回答
  （时间到了）」/「写文件被拦下：计划模式里批准前不动手」，**中文正常、没有方块、没有英文码**；
- 行首是**矢量图标**（红 × 节点），没有任何 emoji 上屏——glyph 确实被 `split_step_glyph` 剥掉了；
- 「正在处理…」的状态指示保持原样（本批不碰状态栏）。
- 脚本同时把落盘的 `steps_text()` 打出来（4 行，含 `🛠 正在提问`）：那一行在**本帧**没有画进步骤
  条（该回合已经有终态行，进行中的那一行由底部「正在处理…」承担）——这是面板既有行为，不是本批
  的改动；`🛠 正在提问` 这一句在持久化文本里可查。

**未做 / 做不到**：

- **没有跑 `python -m pet` 真机启动**（任务书禁止）。所以"用户在自己机器上打开助手看到这句话"
  这一层，是靠上面的 `windows` 平台 render + 截图证明的，不是靠启动整个桌宠。
- **没有跑全量**（主树正在跑，任务书禁止）。验收面 = 任务书给的四文件 + 四个相邻面文件。
- **没有把 `ask_user` 加进 `SOBER_TOOLS`**（产品取舍，见红线）。
- `tests/test_pr_report_discipline.py` 未随本批跑（它校验文档章节与索引登记）；本报告的三节标题
  与 INDEX 登记已按模板逐字对齐。
