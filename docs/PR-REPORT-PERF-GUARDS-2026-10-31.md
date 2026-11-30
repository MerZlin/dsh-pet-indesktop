# PR 报告：性能回归守卫 + 文档漂移修正（2026-10-31）

> **基线**：`D:/dsh-pet-wt-cpu` 工作树（三棵树刚对齐后的状态：主树 / pipe / CPU 内容一致）
> **分支**：`cpu` 工作树（**没有 `.git`**；本文件的增删行数由「把本批编辑反向还原得到改动前原文，
> 再 `diff -u`」数出来，还原脚本与原文抄本在 `.scratch/perf-guards/baseline/`）
> **日期**：2026-10-31
> **范围**：6 个文件（新增 3：一个测试、一个报告、一份根级 HANDOFF；改 3：一处测试注释、
> 一处产品模块 docstring、INDEX 一行）。**零行产品逻辑改动**。
> **关联**：[`PR-REPORT-STARTUP-IMPORT-2026-10-30.md`](PR-REPORT-STARTUP-IMPORT-2026-10-30.md)、
> [`PR-REPORT-STARTUP-2-2026-10-30.md`](PR-REPORT-STARTUP-2-2026-10-30.md)、
> [`PR-REPORT-FIRST-SEND-WARM-2026-10-31.md`](PR-REPORT-FIRST-SEND-WARM-2026-10-31.md)、
> [`PR-REPORT-ASSISTANT-UI-A5-TAIL-2026-10-30.md`](PR-REPORT-ASSISTANT-UI-A5-TAIL-2026-10-30.md)、
> [`PR-REPORT-ASSISTANT-UI-A5-TAIL2-2026-10-31.md`](PR-REPORT-ASSISTANT-UI-A5-TAIL2-2026-10-31.md)、
> [`PR-REPORT-MEMORY-TIERS-2026-10-30.md`](PR-REPORT-MEMORY-TIERS-2026-10-30.md)、
> [`PR-REPORT-SLASH-COMMANDS-2026-10-31.md`](PR-REPORT-SLASH-COMMANDS-2026-10-31.md)

## 一、核心特性

34 批优化（启动 import 链、首发送预热、记录页渲染复用池、记忆三层注入、斜杠命令解析、
CPU 五刀…）此前**只有报告在说"快了"**：没有任何机器判据能阻止后续批次把它们改回去。
本批只做两件事——**把已实测的指标钉成有阈值的断言**，以及**把会误导后来人的过期事实改对**。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 6 组性能守卫（7 条用例） | `tests/test_perf_guards.py`：模块面（子进程）、打开助手构造耗时、首发送 ÷ 稳态倍数、任务记录页渲染 p95、记忆注入 1500 字 + 10/1000 条等长、斜杠解析一次 |
| 2 | 每条阈值都写清依据来源 | 阈值不是"看着差不多"：注释里给的是**哪份报告的哪一节 + 本机标定值 + 余量倍数**，改阈值的人必须连理由一起改 |
| 3 | 守卫真的会红（变异验证 7 条） | 在**副本树**里逐条注入回归（重模块回顶层、构造期搬回重活、池子被清空、注入预算被放宽、注入不再截断、解析路径多一次同步活儿、预热清单被清空），5 红 2 绿；绿的 2 条**如实写明盲区**，并证明盲区被既有结构断言咬住 |
| 4 | 文档漂移修正 | `tests/test_architecture.py` 的 `CHAT_WIDGETS` 实测 2777 → **2650**（余量 137）；`pet/assistant/entry.py:6` 的 `app.py` 实测 4984 / 只剩 4 行 → **4965 / 余量 23**。**预算数值一个都没动** |
| 5 | 根级 `HANDOFF.md`（新建） | 仓库里原本**没有**这个文件（证据见 §2.1），交接事实散在两份 2026-09 的旧文档里。新建的这份只放"不随批次变"的基线：真实行数 + 预算余量、测试基线（收集数 vs 通过数分开写）、守卫在哪、**哪批之后该重读哪份报告** |

**红线 / 不变量（本批一条都没破）**：

- **不改任何产品行为**：产品代码只动了 `pet/assistant/entry.py` 的**模块 docstring 一行字**，
  可执行语句零改动；`ruff check tests/test_perf_guards.py tests/test_architecture.py
  pet/assistant/entry.py` → `All checks passed!`，跑过的既有测试（`test_architecture.py` 21 条、
  `test_pr_report_discipline.py` 407 条）全绿。
- **不给 `pet/assistant/panel.py` 加行预算守卫**（另一批正在增长它，现在钉会立刻红）。
  只在 HANDOFF §5 与本文 §7 写了"建议在下一批之后钉，当前 6584"。
- 不新增偏好键、不动 UI、不碰 `cards.py` / `commands.py` / `turn.py` / `plan_card.py` /
  `slash_palette.py` / `task_log.py` / `settings.py` / `assistant_styles.qss` / `theme.py`、
  不碰 `pet/agent_link/**`、不碰 `pet/chat/**`（守卫只 import 它们，不写）。
- **零新增运行期开销**：守卫只在测试进程里跑，产品路径没有多一行。

## 二、修改文件说明

本树不是 git 仓库（`git status` → `not a git repository`），增删由「反向还原 → `diff -u`」求得；
两份改动前原文抄本在 `.scratch/perf-guards/baseline/{test_architecture.py,entry.py}`。

### 新增

| 文件 | 行数 | 改动意图 |
|---|---:|---|
| `tests/test_perf_guards.py` | **+523 / −0** | 本批的全部新用例（7 条）。文件头写清每一条阈值的**依据来源 + 本机标定值 + 余量取法**；计时类一律"跑 3 次取中位"或"3 批 × n 取中位 p95" |
| `HANDOFF.md`（仓库根） | **+129 / −0** | 见 §2.1 与 §三.2：当前真实行数/预算余量、测试基线口径、守卫清单、按主题的"该读哪份报告"表、交接必核清单 |
| `docs/PR-REPORT-PERF-GUARDS-2026-10-31.md`（本文件） | 新增 439 行 | 交付证据 |

### 修改（都是注释 / docstring / 索引，零产品逻辑）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `tests/test_architecture.py` | **+4 / −1**（净 +3） | `CHAT_WIDGETS_PY_LINE_BUDGET` 那行注释写「实测 2777 / 留 10 行余量」，实测 **2650**、真实余量 **137**。补 3 行说明"哪来的 2777、为什么预算数字不动"。**预算常量 `2787` 一个字没改** |
| `pet/assistant/entry.py` | **+1 / −1**（净 0） | 模块 docstring 第 6 行「本次改动前实测 4984，只剩 4 行余量」→「2026-10-31 核准实测 4965，余量 23 行」。**只改 docstring，可执行语句零改动** |
| `docs/INDEX.md` | **+1 / −0** | 「PR 报告存档」段一条一行登记本报告（新文档入场规则第 1 条；`tests/test_pr_report_discipline.py` 会校验）。**注意**：本批只加了 1 行，但 `wc -l docs/INDEX.md` 的净增是 +2（474 → 476）——另一行是同期另一批（`PR-REPORT-PET-MIRROR-2026-10-31.md`）在**同一棵 cpu 工作树**上往同一段插的（它中途还留过一个空行，被它自己清掉了），见 §八 |

### 未改动（看起来相关但故意没动）

- **`pet/assistant/panel.py`**（6584 行）：本批只读它（守卫在子进程里 import + 构造），
  **不加行预算守卫**、不改一行。理由与建议钉法见 §7.1。
- `cards.py` / `commands.py` / `turn.py` / `plan_card.py` / `slash_palette.py` / `task_log.py` /
  `settings.py` / `assistant_styles.qss` / `theme.py` / `pet/agent_link/**` / `pet/chat/**`：
  两批正在改，本批只 import。
- `tests/test_assistant_startup2.py`、`tests/test_memory_tiers.py`：本批**没有**把守卫写进去，
  而是在新文件里写了自己的一份（阈值与口径独立），避免和别的批次的文件产生行级冲突；
  实测这两份既有用例与本批守卫**互补**（见 §四.3 的 M2b / M3b）。
- `APP_PY_LINE_BUDGET` 旁「实测 4978」与 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET` 旁「实测 2680」
  这两处也漂移了（真实 4965 / 2687），但**不在本批点名的两处之内**，故未改。
  列在 §7.3 供下一批一次性收掉。

### 既有断言改写：0 处；删除：0 处

本批没有改任何既有断言（`tests/test_architecture.py` 改的是注释行，不是断言），
因此不需要"原文 → 新断言 → 理由"对照表。

### 2.1 为什么是「新建 HANDOFF.md」而不是「刷新 HANDOFF.md」

任务书说 `HANDOFF.md` 里写着 `panel.py 约 4400 行`、`overlay_shell 6784`、全量 `13474 passed`。
本树（以及主树 / pipe / src 三棵树）里**都不存在根级 `HANDOFF.md`**，证据：

```
$ find . -iname "*HANDOFF*"            # 工作树内
./.scratch/turn-rewind/HANDOFF.md      # 只是「回合回退」那一批的批次内交接
$ git -C D:/dsh-pet-wt-main log --all --name-only | grep -i handoff
.scratch/settings-redesign/HANDOFF.md  # 历史里也只有批次内副本，根级从未存在过
$ grep -rn "4400" --include="*.md" .   # 全仓零命中（唯一命中是无关的像素数 134400）
$ ls *.md
AGENTS.md  CONTEXT.md  README.md  THIRD_PARTY_NOTICES.md
```

那三个数字里能在仓里找到"过期原句"的是 `13474 passed`（`docs/PR-REPORT-UI1-GEOMETRY-2026-10-29.md`
§6 与 `docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md`）与 `6784`
（`.scratch/slash-commands/PLAN-before.md` 等**动手前快照**，本来就该停在旧值）。
`panel.py 约 4400 行` 在仓里查不到任何出处（现在 6584）。

因此本批按任务意图**新建**根级 `HANDOFF.md` 作为"当前数字的唯一页面"，内容就是任务要点名的
三件事（`panel.py` 当前 6584 且**刻意无守卫**、`overlay_shell` 当前 6792/6792 零余量、
测试基线已变并说明"收集数 ≠ 通过数"），外加一份按主题的"该读哪份报告"表。
**如果父批次的本意是改另一棵树里的某个 `HANDOFF.md`，那份文件不在这里，本批无法也不应去动它。**

## 三、实现要点

### 3.1 守卫怎么做到"能咬、又不抖"

1. **结构优先、计时兜底**。凡是能用"模块在不在 `sys.modules`"表达的（import 面），一律用结构判据
   ——机器快慢不影响，永不抖。计时只用在这件事**没有结构等价物**的地方（构造、首发送、渲染、解析）。
2. **计时类一律取中位数**：构造与首发送各跑 **3 个全新解释器**取中位；渲染取 **3 批 × n=20 的中位 p95**；
   解析用 5000 次的均值。单次样本在负载下能翻倍（实测同一段代码在不同时刻 741.9 / 707.3 / 656.7 / 868.3 ms），
   中位数是唯一稳的口径。
3. **首发送用倍数、不用魔法毫秒**：稳态成本本身在 40–70 ms 之间摆，写死绝对值要么放过回归、要么天天红。
   倍数问的是"还有没有一次性开销"，而分母与分子在同一进程里测，抖动部分互相抵消（实测三次 5.94 / 5.74 / 5.52）。
4. **每条阈值都卡在"改回去"那一侧**：见 §四.1 的"改前"列——预热后首发送改前是稳态 **12.7 倍**，
   闸门定 10 倍；记录页改前 **61.7–63.0 ms**，闸门定 12 ms；注入上限改前无上限（等于库多大就多长），
   闸门定字面量 1500。阈值不是取个整数让它绿，而是**取在两次实现之间**。

### 3.2 为什么守卫不写进 `tests/test_assistant_startup2.py` / `tests/test_memory_tiers.py`

那两份文件属于别的批次（正在被改），往里插用例会制造行级冲突。本批新建独立文件，
"依赖同一批产品模块"但"文件归属独立"——这是本仓并行的既定做法（`PR-REPORT-STARTUP-IMPORT`
§2 里也解释了为什么把测试放进既有文件是"刻意的"，本批反过来：因为那两个文件有人在写）。

### 3.3 副本树里的变异检验（红证据怎么来的）

计时类闸门最怕"写着好看、其实永远绿"。所以本批在 **`.scratch/perf-guards/mutant/`**
（`pet/` 的副本 + 3 个测试文件）里逐条注入回归，跑对应守卫，存下红输出：

- 每条变异**做完就还原**，并 `md5` 核对副本与工作树字节一致（`mutate.py` 的 `_restore`）；
- **工作树里的产品文件一个字节都没写**（副本树是独立目录，`diff -r` 复核过，见 §五.4）；
- 5 条红、2 条绿。绿的 2 条不是"守卫坏了"，而是**计时闸门的灵敏度边界**，已如实写进 §四.3，
  并证明该盲区被 `tests/test_assistant_startup2.py` 的结构断言咬住（M2b / M3b）。

## 四、性能分析

**方法（可复现）**

```bash
# 本机标定（本批阈值的来源；只读，不改产品代码）
QT_QPA_PLATFORM=offscreen python .scratch/perf-guards/calibrate.py all
# 变异检验（在副本树里注入回归后跑守卫）
QT_QPA_PLATFORM=offscreen python .scratch/perf-guards/mutate.py
QT_QPA_PLATFORM=offscreen python .scratch/perf-guards/extra_evidence.py
# 验收
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_perf_guards.py tests/test_architecture.py
```

环境：Windows 11 / CPython **3.13.7** / PySide6（`QT_QPA_PLATFORM=offscreen`）。
**测量时同一台机上主树（`D:/dsh-pet-wt-main`）正在跑全量 pytest** ⇒ 下面所有绝对耗时都是
**高负载侧**读数，这也是阈值能留出余量的原因（不要拿一台空闲机器的数字来收紧这些阈值）。

### 4.1 逐条守卫：阈值、依据、实测、余量

| # | 守卫（用例） | 量什么 | 阈值 | 依据来源（哪份报告哪一节） | 本机实测（2026-10-31） | 余量 |
|---|---|---|---|---:|---:|
| 1 | `test_panel_import_does_not_reach_the_chat_engine` | `import pet.assistant.panel` 之后 `pet.chat.{service,agent_tools,providers,exec_runtime}` / `pet.agent_exec.coordinator` 都**不在** `sys.modules` | 结构判据（0 个越界） | STARTUP-IMPORT §3（`chat.service` 170.4 ms、`exec_runtime` 78.1 ms）；STARTUP-2 §二（改前这三条链合计 ≈163.9+78.1+24.4 ms） | 5 个模块全部 `False` | 不适用（布尔判据） |
| 2 | `test_opening_the_assistant_stays_under_the_construct_budget` | 构造 `AssistantPanel` 的**中位**（3 个全新解释器） | **≤ 700 ms** | STARTUP-2 §4.1 配对中位 155.0 ms（改前 180.3）；本机 3 次 233.1 / 210.9 / 228.2 | 中位 **228.2 ms** | **3.1×**（≈报告值的 4.5×） |
| 3 | `test_first_send_after_warmup_is_a_small_multiple_of_the_steady_state` | 预热就绪后首发送 ÷ 稳态中位（3 个全新解释器，取中位） | **≤ 10.0 倍**；绝对值兜底 ≤ 900 ms | STARTUP-2 §4.1：218.6 / 40.8 = **5.4 倍**；**改前 545 / 43 = 12.7 倍**；本机 3 次 5.94 / 5.74 / 5.52 | 中位 **5.74 倍**（首发送 281–304 ms，稳态 50.9–52.3 ms） | **1.74×**（离"改回去"1.27×） |
| 4 | `test_task_log_render_p95_stays_under_budget` | `TaskLogDrawer.refresh()` 一次，30 条任务 / 60 步，3 批 × n=20，取三批 p95 的中位 | **≤ 12 ms** | A5-TAIL §2（三档 p95 **2.93–3.44 ms**，预算 30 ms）；A5-TAIL2（`tasklog_render` **1.49 / 1.62 / 1.63 ms**）；**改前 61.7–63.0 ms** | median 1.41 / p95 **3.24** / max 3.72 ms | **3.7×**（且是 30 ms 预算的 0.4 倍） |
| 5 | `test_memory_injection_total_is_capped_at_1500_chars` | ① `INJECT_TOTAL_CHAR_LIMIT == 1500`（**字面量**）② 端到端 `memory_payload` + `recall` 总长 ≤ 1500 | **≤ 1500 字** | MEMORY-TIERS 模块头三段预算表（热 600 + 纪要 300 + 温 600） | 上限 1500；40 条 user + 960 条 fact 的库：热段 **545** + 命中 **191** = **736** 字 | **764 字（50.9%）** |
| 6 | `test_memory_injection_length_does_not_grow_from_10_to_1000_entries` | 10 条库与 1000 条库的注入段**逐字符等长** | 相等 | MEMORY-TIERS（"预算不随历史增长"，按权重/时间排序后截断） | 两侧都 **332** 字 | 精确相等 |
| 7 | `test_slash_parse_one_call_stays_microseconds` | `commands.parse_input` 单次（5 种输入里最慢那条，n=5000） | **≤ 100 µs** | SLASH-COMMANDS §2.1（2.024 / 3.336 / 1.293 / 1.675 / 1.244 µs） | 2.04 / 3.30 / 1.33 / 1.62 / 1.13 µs（最慢 3.30） | **30×** |

（若日志要更细的原始样本：`.scratch/perf-guards/calibrate.py` 打印每个量，`a5-perf.py` 是记录页
三档的老脚本，本批的渲染口径与它一致。）

### 4.2 守卫本身的成本（为什么它不会拖慢 CI）

| 项 | 实测 |
|---|---|
| `tests/test_perf_guards.py` 单独跑（7 条） | **15.96 s** / 16.29 s（副本树）/ 三次连跑见 §五.2 |
| 其中 5 个新增子进程（3 构造 + 3 首发送的内部一次 + 1 import 探针） | 主要成本；渲染与解析在进程内，合计 < 3 s |
| 新增线程 / 定时器 / 网络 / 磁盘写 | **零**（守卫只读；渲染用例把 `task_log.load_day` 打桩后还原） |
| 对产品路径的影响 | **零**（没有任何产品文件的可执行语句被改动） |

### 4.3 变异检验：守卫的灵敏度边界（**估测与实测分开**）

7 条变异，每条只改副本树里的一处、跑对应用例、然后还原（md5 核对）。红输出原文在
`.scratch/perf-guards/red/`。

| 变异 | 注入的"改回去"是什么 | 结果 | 实测数字 |
|---|---|---|---|
| **M1** | `panel.py` 顶层加回 `from ..chat.service import ChatService` | **红** | 守卫报出 `pet.chat.service` 等名字越界 |
| **M2** | 构造末尾搬回 设置页 import + 执行器 import + `refresh_status()` | **绿（未咬住）** | 构造 228 → **312–365 ms**（3 次），**仍 < 700**。**这是计时闸门的真实灵敏度上限**，见下 |
| **M2b** | 同 M2，但跑**既有的**结构断言 | **红** | `test_assistant_startup2.py::test_first_construct_does_not_import_settings_page_or_exec_runtime`：`assert True is False`（构造期还 import 了助手设置页） |
| **M3** | `heavy_imports.WARM_TARGETS` 清空（预热不再备好首发送要的模块） | **绿（未咬住）** | 首发送 ÷ 稳态 **6.91 / 6.64 / 7.29**，仍 < 10 |
| **M3b** | 同 M3，但跑**既有的**预热覆盖断言 | **红** | `test_warmup_preimports_everything_the_first_send_needs`：`Left contains 9 more items, first extra item: 'pet.chat.service'` |
| **M4** | `task_log._place()` 每次清空行/组头/间距复用池（退回"拆了重造"） | **红** | p95 **33.61 ms** > 12 ms 预算 |
| **M5** | `memory_tiers.HOT_CHAR_LIMIT` 600 → 2000 | **红** | `INJECT_TOTAL_CHAR_LIMIT` 变成 **2900** ≠ 1500 |
| **M6** | `memory_payload` 把库里条目全拼上（不再按预算截断） | **红** | 1000 条库 **24122 字** vs 10 条库 **472 字** |
| **M7** | `parse_input` 里加一次 ~120 µs 的同步活儿（**合成变异**，代表一次小文件读/keyring 探测） | **红** | **576.45 µs** > 100 µs |

**两条绿的结论（不粉饰）**：本批的**计时**闸门挡不住"部分搬回重活"这一档回归——
它只挡数量级。M2 只让构造慢了 ~100 ms（因为这台机器上那几个 import 的实际成本低于报告
里的归因值，且 `refresh_status` 的模块已被别的路径备好），M3 只让首发送慢了 ~30–60 ms
（`_on_heavy_ready` 那条路已经把大部分模块备好了，预热清单的边际价值在**这个探针形态下**很小）。
**盲区不是"没人守"**：两处都被 `tests/test_assistant_startup2.py` 的**结构断言**咬住（M2b / M3b 实测红）。
结论写进 HANDOFF：**结构断言与计时闸门必须一起留着，删任一侧就留下盲区。**

### 4.4 稳态 / 新增成本四问

1. **稳态开销变了多少**：**零**。产品代码只改了一句 docstring；新增的 7 条用例只在测试进程里跑。
2. **新增路径的绝对成本与触发频率**：守卫本身 16 s / 次（全量测试的 0.3% 量级），触发频率=跑测试时。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。子进程探针会起 6 个 python 进程（测试期），
   渲染用例把读盘函数打桩（`task_log.load_day`），守卫不写盘（报告与红证据是人工跑脚本产生的）。
4. **内存与缓存有没有增长**：没有。守卫不缓存任何东西，跑完即释放。

## 五、实机运行记录

全部在本机真实环境（`QT_QPA_PLATFORM=offscreen`，Windows 11 / PY 3.13.7）执行，命令与真实输出如下。

### 5.1 验收命令（任务指定的那一条）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      tests/test_perf_guards.py tests/test_architecture.py
```

第一次（新文件刚写完，主树全量同时在跑，只跑新文件）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_perf_guards.py
.......                                                                  [100%]
7 passed in 15.96s
```

同一条命令在**副本树**（`.scratch/perf-guards/mutant/`，未变异）也跑了一遍（证明守卫不依赖工作树路径）：

```
.......                                                                  [100%]
7 passed in 16.29s
```

任务指定的那条验收命令（含 `tests/test_architecture.py`）连跑 3 次见 §5.7。

### 5.2 连跑 3 次（任务硬要求：三次都绿）

```
$ for i in 1 2 3; do QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      tests/test_perf_guards.py tests/test_architecture.py; done
=== run 1
............................                                             [100%]
28 passed in 19.20s
=== run 2
............................                                             [100%]
28 passed in 18.66s
=== run 3
............................                                             [100%]
28 passed in 18.51s
```

三次同一条命令、同一棵树、期间主树始终在跑全量（即"高负载"状态），**三次全绿、耗时差 < 3.7%**。
（本批施工中途还跑过一轮同命令：18.46 / 18.36 / 17.78 s，同样全绿；上面那一轮是**交付态**
——守卫文件的 docstring 补完"两条已知盲区"之后重跑的。）

### 5.3 标定（阈值的来源，脚本 `.scratch/perf-guards/calibrate.py`）

```
$ QT_QPA_PLATFORM=offscreen python .scratch/perf-guards/calibrate.py import
{"import_ms": 499.09, "loaded": {"pet.chat.agent_tools": false, "pet.chat.service": false,
 "pet.chat.providers": false, "pet.chat.exec_runtime": false, "pet.agent_exec.coordinator": false}}

$ ... calibrate.py slash
{"us_per_call": {"new": 2.0416, "model+arg": 3.3013, "plain-with-slash": 1.3277,
                 "unknown": 1.6241, "empty": 1.1295}}

$ ... calibrate.py construct        # 3 个全新解释器
{"construct_ms": 233.0952}
{"construct_ms": 210.9031}
{"construct_ms": 228.1778}

$ ... calibrate.py firstsend        # 3 个全新解释器，各自 first + 5 次 steady
{"first_ms": 304.285, "steady_ms": [43.97, 45.98, 52.58, 69.42, 51.22], "ready": true, "sent": 6}
{"first_ms": 299.9416, "steady_ms": [48.41, 53.01, 52.29, 52.71, 50.43], "ready": true, "sent": 6}
{"first_ms": 280.6789, "steady_ms": [49.69, 54.33, 50.17, 52.55, 50.87], "ready": true, "sent": 6}

$ ... calibrate.py render           # n=20，940x680，30 条任务
{"n": 20, "median_ms": 1.411, "p95_ms": 3.2431, "max_ms": 3.7197, "min_ms": 1.0551, "samples": [...]}

$ ... .scratch/perf-guards/memory_numbers.py     # 守卫 5 / 6 的实际长度
{"limit": 1500, "big_payload": 545, "big_recall": 191, "big_total": 736}
{"small10": 332, "large1000": 332}
```

### 5.4 变异检验的现场（副本树，工作树零写入）

```
$ QT_QPA_PLATFORM=offscreen python .scratch/perf-guards/mutate.py
M1  RED（守卫咬住了）
M2  GREEN(未咬住)          # 构造 228 → 312.1 / 324.7 / 364.9 ms，仍 < 700
M3  GREEN(未咬住)          # 比值 6.91 / 6.64 / 7.29，仍 < 10
M4  RED（assert 33.6138 <= 12.0）
M5  RED（INJECT_TOTAL_CHAR_LIMIT = 2900）
M6  RED（assert 24122 == 472）
M7  RED（assert 576.45 <= 100.0）

$ QT_QPA_PLATFORM=offscreen python .scratch/perf-guards/extra_evidence.py
M2b -> exit=1  FAILED test_first_construct_does_not_import_settings_page_or_exec_runtime
M3b -> exit=1  FAILED test_warmup_preimports_everything_the_first_send_needs
```

工作树完好性核对（副本树已全部还原）：

```
$ diff -r -q pet .scratch/perf-guards/mutant/pet        # cwd = 工作树根
（除 __pycache__ 外零输出 —— 副本与工作树逐字节相同）
```

**副本树不长期留着**：跑完就 `rm -rf .scratch/perf-guards/mutant`（否则仓库里会多出 12 MB
的 `pet/` 副本）。`mutate.py` / `extra_evidence.py` 开头都会**按需重建**它
（`ensure_mutant()`：拷 `pet/`（去 `__pycache__`）+ 4 个测试文件 + `pytest.ini`），
所以红证据随时可复现。留档的是**红输出文本**（`.scratch/perf-guards/red/*.txt`，9 份，
连同三份测量脚本共 149 KB），不是那棵树。

### 5.5 文档漂移的现场取证

```
$ wc -l pet/app.py pet/overlay_shell.py pet/chat/widgets.py \
        pet/modern_settings_dialog.py pet/assistant/panel.py pet/assistant/entry.py
   4965 pet/app.py
   6792 pet/overlay_shell.py
   2650 pet/chat/widgets.py
   2687 pet/modern_settings_dialog.py
   6584 pet/assistant/panel.py
    148 pet/assistant/entry.py

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider --collect-only | tail -1
14450 tests collected in 9.78s        # 2026-10-31 07:07
```

（14450 是**收集数**，含本批 7 条 ⇒ 扣掉本批是 14443；与 2026-10-29 的 `13474 passed / 18 skipped`
不是同一口径，前者含 skip 与参数化展开。**同期还有别的批次在往这棵树加用例，这个数会继续变**。
HANDOFF 里分开写了，不拿收集数冒充通过数。）

### 5.6 没能自动验证的部分（如实说明）

- **没跑全量**：任务硬约束禁止（主树此刻正在跑全量，会互相污染时序与 CPU）。
  本批只跑了 `tests/test_perf_guards.py` + `tests/test_architecture.py`，
  外加被变异检验间接证明仍然有效的 `tests/test_assistant_startup2.py` 两条（在副本树里跑的）。
- **没跑真机 `python -m pet`**：禁止。本批零 UI 改动、零产品行为改动，没有观感可看。
- **没有 windows QPA（真显示）口径的守卫**：真显示下首个中文气泡的字形整形是 430–690 ms，
  offscreen 量不到（startup2 的报告里写了）。本批的首发送闸门因此只在 offscreen 成立；
  真显示那条由 `tests/test_assistant_startup2.py::test_first_send_is_instant_on_a_real_display`
  覆盖（3 个 windows 进程取中位），本批没有重复实现。
- **`panel.py 约 4400 行` 这个"过期原句"在仓里查不到**（见 §2.1）——本批无法"改对一行不存在的文字"，
  只能把真实数字写进新建的 HANDOFF。

### 5.7 三次连跑的实际输出

见 §5.2：**28 passed in 19.20s / 18.66s / 18.51s**（`tests/test_architecture.py` 21 条 + 本批 7 条 = 28 条）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check tests/test_perf_guards.py tests/test_architecture.py pet/assistant/entry.py` | `All checks passed!` |
| 聚焦（本批，任务指定） | `pytest -q -p no:cacheprovider tests/test_perf_guards.py tests/test_architecture.py` | `28 passed in 18.51s`（交付态最后一次） |
| 连跑 3 次 | 同上 ×3 | `28 passed` ×3（19.20 / 18.66 / 18.51 s）—— 见 §5.2 |
| 防守卫能红 | `.scratch/perf-guards/mutate.py`（7 条变异）+ `extra_evidence.py`（2 条） | 5 红 / 2 绿（绿的 2 条已证明由既有结构断言覆盖） |
| 架构红线 | `tests/test_architecture.py` | 21 passed（含 `overlay_shell.py` 6792/6792 零余量那条） |
| 报告纪律 | `tests/test_pr_report_discipline.py` | 407 passed（本报告的三个必备章节 + INDEX 登记都被校验） |
| 全量 | —（禁止：主树在跑） | 未跑 |

## 七、已知限制与后续

### 7.1 `panel.py` 的行预算守卫：本批刻意不做

现状 **6584 行**、**没有任何行预算守卫**（`tests/test_architecture.py` 只守四个骨架文件）。
现在钉会立刻红——还有批次在继续增长它（斜杠接线 5507→6028、回退接线 6028→6330、
计划模式 UI 6330→6584，三批连着长）。

**建议的钉法**（下一批之后）：等还在动它的批次全部落地、行数稳定两轮之后，在
`tests/test_architecture.py` 里按"实测 + 10 行余量"加一条（照 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET`
的写法，带日期与理由注释）。**当前基线：6584。**

### 7.2 本批之后**仍未被守卫覆盖**的指标（清单，按重要性）

| # | 指标 | 已知实测 | 为什么本批没守 |
|---|---|---|---|
| 1 | `import pet.assistant.panel` 的**绝对**耗时 | 499 ms（本机高负载）；STARTUP-2 配对中位 461.0 ms；不同时刻实测 656.7–868.3 ms | 跨目录/跨时刻底噪就有 +51.5 ms（STARTUP-IMPORT §1），单次绝对值不可用于验收；要守必须做"同目录交替 A/B"，那不适合放进 pytest |
| 2 | 「打开 = import + 构造 + 首帧」合成口径 | 637.0 ms（STARTUP-2 §4.1 配对） | 需要真 `show()` + paint 计数（startup2 里有一条，但没做闸门） |
| 3 | 首帧可见耗时 | 22.0 ms | 同上；且受 offscreen/windows 差异影响 |
| 4 | 预热就绪延迟（窗口显示 → 引擎就绪） | ≈ 0.55 s（含字形预热） | 含一条字体线程，冷缓存 0.4–0.7 s，抖动来自字体子系统而不是我们的代码 |
| 5 | 任务记录页**首开**（含池子首次创建 + 页实例懒建） | 29.9 / 35.4 / 41.3 ms（三档，30 ms 预算只有小窗达标） | 本就未达标（A5-TAIL2 §1），现在钉就是把已知缺口钉成红；应先做优化再钉 |
| 6 | 助手设置页首开 / 热开 / 高级层展开 | 22.9–23.7 / 2.55–3.44 / 0.67–0.70 ms | 与记录页同类，本批只挑了任务里点名的那一项 |
| 7 | CPU 单核占用（1 宠 / 3 宠 / 省电） | 12.03% / 30.26% / 7.27% | 整跑口径的分辨率是 **2–10 个点**（CPU-DRAW-3 §2 的注入标定：每帧注入 15.3 µs 被读成 −7.87…+2.01），比任何单批收益都大 ⇒ 只能同进程交替消融，不适合 pytest 闸门 |
| 8 | 帧率 / 解码次数 / private 内存 | 23.9 帧/s（1 宠）、12.2（省电）、56.7–68.1 MiB | 同上，且与本机负载强相关 |
| 9 | 写盘成本（含回合回退的快照） | `fs_write` 新建 8 KiB 30.19 ms、目录删除 76.19 ms、500 文件 1179.75 ms | 与文件系统/实时防护强相关，机器间差几倍；只能在同一台机上做 A/B |
| 10 | `prepare_turn` 自身 | 182.6 ms（STARTUP-2 §4.1） | 被"首发送 ÷ 稳态"间接覆盖（它是首发送的主要成分），单独钉会与它重复 |
| 11 | 斜杠**候选过滤** `commands.suggest()` 与候选面板刷新 | 11.8–20 µs / 字符、17.9–20.1 µs | 本批只守了点名的 `parse_input`；`suggest` 是"每个字符都会跑"的第二热点，建议下一批补 |
| 12 | 记忆召回排序 / `memory_payload` 的**耗时** | 未单独测 | 本批只守了**长度**（预算是产品合同）；耗时随库大小变化，需要先定"用多大的库"这个口径 |
| 13 | 注入内容的**质量**（召回命中率） | 无客观指标 | 无法机器化到可断言的形式 |
| 14 | 桌宠主程序启动（`import pet.app` → 首帧） | 未测 | 需要真起主进程（本批禁止跑 `python -m pet`） |
| 15 | 附件处理成本（表格 10k 行 69.49 ms、ZIP 5000 成员 42.99 ms） | 见 FILE-HANDLING 报告 | 样本很贵（需要真实文件语料），做成守卫会让测试变慢一个数量级 |
| 16 | 构造期"不该 import 的模块"的**完整**清单 | 本批只守 5 个名字（`ENGINE_MODULES`） | 更全的清单在 `test_assistant_startup2.py` 的 `HEAVY_MODULES`（8 个名字）里；两份清单**故意不合并**（文件归属不同批次） |
| 17 | 真显示（windows QPA）下的首发送 | 150 ms 闸门（startup2 已守） | 本批不重复实现；代价是每个用例 3 个 windows 进程 |

### 7.3 下一批可以顺手收掉的文档漂移（本批没动，因为不在任务点名的两处之内）

- `tests/test_architecture.py` 的 `APP_PY_LINE_BUDGET = 4988  # 实测 4978`：真实 **4965**（余量 23）。
- 同文件的 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET = 2690`：行尾注释写「实测 2680」，同块下方
  另一段注释写 2687，真实 **2687**（两处自相矛盾，留一处即可）。
- `.scratch/slash-commands/PLAN-before.md` / `INDEX-before.md` 里的 6784 / 2648 / 4965 是**动手前快照**，
  不是活文档，**不要改**（改了就没有 A/B 基线了）。

## 八、风险与回滚

- **影响面**：新增 1 个测试文件 + 1 份根级 HANDOFF + 1 份报告 + INDEX 一行；改 2 处注释。
  产品可执行代码 **0 行**，配置键 **0 个**，依赖 **0 个**。
- **风险 1（计时闸门抖动）**：构造 ≤700 ms / 首发送 ≤10 倍 / 渲染 p95 ≤12 ms 三条都是计时类。
  本机高负载下的余量分别是 3.1× / 1.74× / 3.7×；交付态三次连跑 19.20 / 18.66 / 18.51 s（§5.2）。
  **若将来在更慢的 CI 上红了，正确动作是把阈值连同理由一起放宽（并写进报告），不是删断言。**
- **风险 2（两条已知盲区）**：M2 / M3 那两档回归本批计时闸门挡不住，靠
  `test_assistant_startup2.py` 的结构断言。**如果那两条既有用例被删/改名，盲区就会真的打开**——
  HANDOFF §3 末尾把这句话写进去了。
- **风险 3（本批发现的真冲突点：这棵 cpu 工作树不是独占的）**：本批施工期间，另一批
  （`PR-REPORT-PET-MIRROR-2026-10-31.md`，"桌宠镜像助手状态"）也在 `D:/dsh-pet-wt-cpu` 里写，
  实测证据：`docs/INDEX.md` 在 07:06 被本批与它**先后**各插一行（最终两行相邻——158 行是它的、
  159 行是本批的；它中途留下的一个空行已被它自己清掉），`pet/agent_link/assistant_mirror*.py`、
  `pet/assistant/{panel,commands,plan_card,plan_mode,task_log,slash_palette}.py` 的 mtime
  都在最近 40 分钟内。
  对本批的影响与处理：
  - 本批**没有**写过这些文件（产品代码只动了 `entry.py` 的 docstring；`git status` 在本树不可用，
    以 `diff -u` 与 mtime 为证）；
  - 本批的变异检验**全在副本树**（`.scratch/perf-guards/mutant/`，跑完即删、脚本按需重建）里做，
    即使对方正在改 `panel.py` / `task_log.py` / `commands.py`，本批也不会把它们的半成品覆盖掉；
  - **代价**：`tests/test_perf_guards.py` 的实测数字是"本批施工那一刻"的树状态，对方若有回归
    或改慢，本批的阈值不会自动跟着动；合流后请在**合并态**重跑一次
    `pytest -q -p no:cacheprovider tests/test_perf_guards.py`。
  - **建议**：下一次并行派发时，把"改 `docs/INDEX.md` 同一段"的批次错开，或明确指定各自的插入位置。
- **回滚**：删掉 `tests/test_perf_guards.py` 与 INDEX 那一行即可；两份注释改回原文
  （原文抄本在 `.scratch/perf-guards/baseline/`）。无落盘数据、无迁移、无残留状态。
