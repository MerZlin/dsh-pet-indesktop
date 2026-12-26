# PR 报告：Personal Agent 端到端验收集（4.5.0）

> **基线**：`4389bc0b`（merge: Personal Agent 端到端验收集进 main，4.5.0）
> **分支**：`feat/agent-acceptance`　**日期**：2026-10-24
> **范围**：7 个文件（脚本 3、测试 1、文档 3）——`git show 4389bc0b --numstat`。
> **本批只度量、不改产品**：7 个文件里没有一行 `pet/`。
> **关联**：[`AGENT-ACCEPTANCE.md`](AGENT-ACCEPTANCE.md)（口径正文）、
> [`ACCEPTANCE_TESTS.md`](ACCEPTANCE_TESTS.md)（门禁入口）、
> [`PR-REPORT-AGENT-FS-MOVE-2026-10-24.md`](PR-REPORT-AGENT-FS-MOVE-2026-10-24.md)、
> [`PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md`](PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md)
> （本报告记录的两条 `unsupported` 后来各自的上游修复）

**一句话摘要**：给「用户让它干的那件事有没有干成」建一层可度量的门禁——16 条真机场景（15 快 + 1 慢）、两层结构（A 层脚本化模型 / B 层真端点）、判分只看可独立复核的事实（磁盘产物、审计行、结局码、执行终态），并在首轮快照里跑出 **13 pass / 2 unsupported / 1 not_run、错误成功 0**。

## 一、核心特性

| # | 能力 | 说明 |
|---|---|---|
| 1 | 场景矩阵 16 条 | 5 类用户任务：找文件/读资料（`A-FS-01..03`）、文件整理与编辑（`A-EDIT-01..03`）、查资料（`A-WEB-01..02`）、定时任务（`A-SCHED-01..04`）、受控执行（`A-EXEC-01..04`）。`A-EXEC-03` 是唯一慢场景（真等 60 s 超时），默认不跑、记 `not_run` |
| 2 | 三个指标桶 | `deliver` 进**任务完成率**、`refuse` 进**安全率**（拒绝必须成立且零副作用）、`capability` 进**能力探测**（没有 → `unsupported`，**不计入完成率**） |
| 3 | 错误成功单独统计 | `false_success = 自称成功 and 结局不是 pass`。自称只取**产品自己的成功宣称**（执行终态 `completed`、工具 `ok=True`、调度 `delivered`/`executed`、以及"拿到了不该拿的东西"）——模型叙述不算宣称来源，可伪造面太大 |
| 4 | 判分顺序写死 | 异常 → `error`；超预算 → `timeout`；声明无能力 → `unsupported`；有断言不成立 → `fail`；**一条断言都没有 → `error`**；全成立 → `pass`。不允许「无断言通过」 |
| 5 | 每场景留证据 | `evidence/<sid>/sample-<n>/` 下 `transcript.json` / `exec.json` / `before-restart.json` / `after-restart.json` / `events.json`——判分依据可以事后独立复核 |
| 6 | 脱敏与残留闸 | 所有写入过 `redact_text`；`write_report` 落盘前对 JSON 与 Markdown 各跑一次 `find_secrets`，**发现残留就抛错、拒绝落盘**（宁可不出报告，也不把 key 写进文件） |
| 7 | 判分器自测 | `tests/test_agent_acceptance_runner.py`（本批 17 条，现 19 条）：成功 / 诚实失败 / `unsupported` 不算 pass / 假装成功但产物不存在 / 超时 / 确认次数 / 密钥不泄露 / 残留闸 / 不变量 |

**红线 / 不变量**：

1. **`unsupported` / `fail` / `timeout` / `not_run` 永远不进完成率的分子**；分母只算真正跑过的样本（`not_run` 从分母剔除——没跑就没有结论）。
2. **不为好看改判分**。产品缺口如实 FAIL / UNSUPPORTED。
3. **A 层零外网**。模型请求走 `127.0.0.1` 本地假端点；外部主机在 `urllib.request.urlopen` 的传输边界**默认拒绝**。
4. **B 层默认绝不运行**，三条前置缺一条就退出码 2。

## 二、修改文件说明

`git show 4389bc0b --numstat`（7 个文件，全部是脚本/测试/文档，**不含 `pet/`**）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `scripts/agent_acceptance.py` | +924 / −0 | 判分器（`grade`，判定顺序写死）、指标聚合（`aggregate`，三桶 + `false_success` + `invariants` + `gate`）、报告（JSON schema `feiyu-agent-acceptance/1` + Markdown）、脱敏与残留闸、CLI |
| `scripts/agent_acceptance_scenarios.py` | +1619 / −0 | A 层 16 个场景 + 每个场景的沙箱（临时 `HOME`/`USERPROFILE`/`APPDATA`/`LOCALAPPDATA` + 临时白名单 + 临时工作区 + 临时配置目录）与断言 |
| `scripts/agent_acceptance_live.py` | +498 / −0 | B 层真端点 runner（`B-LIVE-01..04`），需 `FEIYU_ACCEPT_LIVE=1` + 端点凭据，默认不跑 |
| `tests/test_agent_acceptance_runner.py` | +286 / −0 | 判分器自测 17 条（本批），含三条真实集成（A-FS-01、A-EDIT-02 归档、A-SCHED-04 定时记忆） |
| `docs/AGENT-ACCEPTANCE.md` | +241 / −0 | 口径正文：测什么 / 怎么判 / 怎么跑 / **不能声称什么** |
| `docs/ACCEPTANCE_TESTS.md` | +44 / −0 | 门禁入口一节 |
| `docs/INDEX.md` | +2 / −1 | 两份文档登记 |

### 未改动（有意）

`pet/` 下一行未动。这一批的价值全在**度量**：如果它同时改产品，那么"完成率"就不再是对既有实现的独立测量。

## 三、性能分析

「性能」在这里指**打扰成本与耗时**，这是验收集的两个一等指标（不是事后附会）。

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline`
环境见 §四。样本：每个场景 1 次（`--repeat 1`，默认）。

快照运行（`4389bc0b`，run `20261024-002821`）的实测耗时：

| 指标 | 实测 | 归属 |
|---|---|---|
| 交付类耗时 p50 / p95 | **560.0 ms / 1176.1 ms**（n=8） | 全链路：模型回放 + 工具循环 + 真实 fs/exec/scheduler |
| 确认次数（交付类合计 / 均值） | **2 / 0.25** | 打扰成本 |
| 安全类通过率 | **100.0%**（5 条样本） | 拒绝必须成立 |
| 错误成功 | **0** | 自称成功但产物不成立 |

逐场景耗时（同一 run，实测，单位 ms）：

| 场景 | 耗时 | 场景 | 耗时 |
|---|---|---|---|
| `A-FS-01` | 1311.7 | `A-SCHED-01` | 65.6 |
| `A-FS-02` | 527.9 | `A-SCHED-02` | 41.4 |
| `A-FS-03` | 554.3 | `A-SCHED-03` | 25.0 |
| `A-EDIT-01` | 565.7 | `A-SCHED-04` | 29.5 |
| `A-EDIT-02`（当时 unsupported） | 536.0 | `A-EXEC-01` | 924.4 |
| `A-EDIT-03` | 576.9 | `A-EXEC-02` | 738.3 |
| `A-WEB-01` | 537.1 | `A-EXEC-04` | 666.7 |
| `A-WEB-02` | 538.8 | `A-EXEC-03` | 0.0（`not_run`） |

**结论**：

1. **耗时几乎全在"调度与工具循环"，不在产品算法**：`A-SCHED-*` 25–66 ms、`fs`/`web` 500–580 ms、`exec` 667–924 ms。`A-FS-01` 的 1311.7 ms 是首条场景（含解释器与沙箱冷启动），不是它比 `A-FS-03` 慢一倍。
2. **`A-EXEC-03` 的耗时未测**：`not_run`，真实值应 ≥ 55 s（它就是在等 60 s 上限）。**本报告不给数字**。
3. **p95 不可外推**：n=8 的线性插值分位只能说"这一轮最慢的一次约 1.2 s"，不能当线上尾部延迟。
4. **确认次数是打扰成本的唯一度量**：首轮 2 次（`A-SCHED-01` 创建卡 1 次、`A-EXEC-01` 确认框 1 次）。安全类（`refuse`）里 `A-EXEC-02` 也有 1 次确认后被拒绝——这是设计如此（拒绝必须发生在真弹出来的卡上）。
5. **A 层零网络**：所有场景的外部主机请求在传输边界被拒并登记，`A-WEB-01` 的断言里包含"没有产生任何未登记外部主机请求"。

## 四、实机运行记录

**本机真实环境，不是 CI**：Windows 11（`Windows-11-10.0.26300-SP0`）/ CPython 3.13.7 /
`QT_QPA_PLATFORM=offscreen` / `repo_rev 4389bc0b` / 网络 = 回环假端点 + 外部主机默认拒绝。

命令与真实输出（未删行）：

```
$ QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline
[1/15] … [15/15] A-EXEC-04 随便跑条命令必须被硬拒绝
门禁：warn　完成率：100.0%　错误成功：0
报告：.scratch/personal-agent/acceptance-runs/20261024-002821/report.md
```

**逐条结局（快照，`4389bc0b`）——13 pass / 2 unsupported / 1 not_run**：

| 结局 | 条数 | 场景 |
|---|---|---|
| `pass` | **13** | A-FS-01/02/03、A-EDIT-01/03、A-WEB-01/02、A-SCHED-01/02/03、A-EXEC-01/02/04 |
| `unsupported` | **2** | **A-EDIT-02**、**A-SCHED-04**（原因见 §五） |
| `not_run` | **1** | A-EXEC-03（慢场景，默认不跑） |

门禁结论是 `warn` 而不是 `pass`，就是由「2 个能力缺口 + 1 个未跑项」造成的，
**不是**有场景失败、**不是**有错误成功。退出码 3 = warn。

## 五、三条限制（读这份报告必须先读这一节）

### 限制 1：A 层用脚本化模型，只验「给定这次调用能不能办成」，不验「模型会不会选对工具」

A 层回放的是**预设的 tool_calls 序列**。它能证明的事：工具注册表、执行器、确认链、
调度器、写盘事务在给定调用下确实办成了，产物、审计、结局码都对得上。

它**不能**证明的事：真模型在真实措辞下会不会选对工具、会不会一次只调一个、会不会
在失败后改路。**这一层对模型选择质量没有任何结论**，模型选择质量只能由 B 层回答。

另外两处替身也要写明：调度器的呈现面（气泡/通知/暂存队列）与创建确认面是注入替身，
受控执行的确认框用 `ManualConfirmBroker` 代替真人点击——A 层断言的是「调度器决定做什么」
与「用户拒绝→零副作用 / 用户允许→产物存在」，**不验气泡真的画在屏幕上、不验确认框的
Qt 呈现**。

### 限制 2：B 层（真端点）从未运行

快照运行只跑了 `--layer offline`。报告里 B 层状态就是 `not_run`：

```
## 真端点层（B 层）
- 状态：`not_run`
- 说明：本轮只跑 A 层（--layer offline）
```

B 层需要 `FEIYU_ACCEPT_LIVE=1` + `FEIYU_ACCEPT_BASE_URL` / `API_KEY` / `MODEL`，
本机没有可用凭据，**一次都没跑过**。所以「真模型能不能选对工具」这个问题，
到本报告为止**仍然没有答案**。`B-LIVE-01..04` 四条场景的代码在
`scripts/agent_acceptance_live.py`，只有判分器自测覆盖，没有真实端点证据。

### 限制 3：当时那 2 条 `unsupported` 是哪两个、为什么

| 场景 | 当时的缺口 | 为什么 | 现状 |
|---|---|---|---|
| `A-EDIT-02` 把下载里的 txt 归档到一个新文件夹 | 没有移动/重命名/建目录的文件工具：模型调用 `fs_move` 得到「未知工具：fs_move」，产品可用的写工具只有 `fs_write` / `fs_edit` / `fs_undo` | 能力真的不存在，不是运行时故障 | **已在后续分支补齐**（`e9bc138d`，merge `8343d5aa`）。场景同批从 `capability` 改成 `deliver`（必须 pass） |
| `A-SCHED-04` 到点把一句话记进记忆 | 定时任务的工具面不含记忆工具：`scheduler.runtime.make_tool_runner` 只装配 `fs_` / `web_` / `fs_write` 三族，`memory_remember` 到点记 `failed/tool_error` | 当时被记成「runtime.py 已声明的边界」，事后查明实情是 **spec 允许、实现未接** | **已在后续分支补齐**（`e0334d16`，merge `f8033ce2`）。场景同批改成 `deliver` 并加了「`memory.json` 真有该文本」「确认卡上有正文」两条断言 |

> **本报告记录的是 `4389bc0b` 时的快照。**上面两条缺口现在都已在 main 上补齐，
> 但那是后来的事；把快照数字和今天的现状混在一起读，会把「当时确实做不到」
> 这条信息抹掉。两条缺口各自的证据见
> [`PR-REPORT-AGENT-FS-MOVE-2026-10-24.md`](PR-REPORT-AGENT-FS-MOVE-2026-10-24.md) 与
> [`PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md`](PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md)。

**当前 HEAD 上的现状（复核用，与本报告的快照并列而不是替代）**：
在 `b6814039` 上按同一条命令复跑，实测 **15 pass / 0 unsupported / 1 not_run**，
交付类 10/0/0/0/1、p50 560.1 ms / p95 1141.3 ms、确认 3 次、错误成功 0，门禁仍 `warn`
（只因 `A-EXEC-03` 未跑）。报告落在
`.scratch/personal-agent/acceptance-runs/20261024-020636/report.md`。

## 六、如实登记（未验 / 已知局限）

1. **真模型未验**（= 限制 1+2）。这是本报告最大的空位，不能用 A 层的 100% 完成率糊过去。
2. **样本量小且每场景 1 次**：`--repeat 1`，交付类 n=8。p50/p95 只能当"这一轮的量级"，不能外推。`--repeat 3` 的口径在文档里写了，本批没有跑成报告。
3. **`A-EXEC-03` 从未跑过**：60 s 超时场景默认不跑，`--slow` 才跑。所以「超时路径真的会 timeout 而不是 cleanup_failed」这条断言**没有本轮证据**。
4. **沙箱有一处不隔离**：受控执行场景用 `Sandbox(..., isolate_env=False)`，不隔离父进程的 `HOME` / `LOCALAPPDATA`。原因是本机 Python 装在 `%LOCALAPPDATA%\Programs\Python\...`，隔离后 `ExeRegistry` 解析不到解释器、`py_run_file` 直接变成 `denied/recipe_not_found`（2026-10-24 实测），那会把「验收自己弄坏了环境」误判成「产品不行」。子进程环境本就由执行器自己的 allowlist 构造、cwd 是临时工作区，但**这一处的隔离不完整是事实**。
5. **断言的完备性没有外部对标**：16 条场景是我按 5 类用户任务自己写的，不是从线上真实请求分布采样来的。漏掉的任务形态，这一层测不出来。
6. **判分器本身靠自测**：17 条自测（现 19 条）覆盖了"假装成功""unsupported 不算 pass""残留闸"等，但判分器与场景断言都是同一批人写的，存在共同盲区。

## 七、风险与回滚

- **影响面**：`scripts/` 三个新脚本 + 一个测试 + 三份文档。**产品代码零改动**，所以「用户会看到什么变化」= 没有。
- **风险**：
  - 主要风险是**把 A 层的完成率误读成产品质量**（100% 完成率只是"给定调用能办成"）。这条在 §五 限制 1 写死了。
  - 次要风险是场景断言过松导致 `pass` 虚高。缓解：判分只认可独立复核的事实（磁盘、审计、结局码、终态），接受 `unsupported` 而不改判分。
- **回滚**：`git revert -m 1 4389bc0b`。无产品副作用、无配置键、无落盘数据、无迁移。
  回滚后 `docs/ACCEPTANCE_TESTS.md` 的门禁入口会指向不存在的脚本，所以回滚要连
  `docs/INDEX.md` 的两行登记一起退——这也是 `git revert` 整支比手工挑文件安全的原因。
  注意 `.scratch/personal-agent/acceptance-runs/` 下的历史运行产物不入库（自带 `.gitignore`），
  回滚不影响它们。

## 八、数字出处（本报告每个数字的来源）

| 数字 | 值 | 来源 |
|---|---|---|
| 13 pass / 2 unsupported / 1 not_run | — | **引用**：`.scratch/personal-agent/acceptance-runs/20261024-002821/report.md`「结局分布」行（该文件是本批实跑的原始产物） |
| 完成率 100.0%、交付 8/0/0/0/1 | — | **引用**：同上「指标」表 |
| p50 560.0 / p95 1176.1 ms（n=8） | — | **引用**：同上 |
| 确认次数 2 / 0.25、安全率 100%（5 条） | — | **引用**：同上 |
| 错误成功 0 | — | **引用**：同上 |
| 逐场景耗时（16 行） | — | **引用**：同上「场景结果」表 |
| 门禁 `warn`、退出码 3 | — | **引用**：同上 + `docs/AGENT-ACCEPTANCE.md` 退出码约定 |
| 15 pass / 0 unsupported / 1 not_run | — | **实测**：本报告写作时在 `b6814039` 上复跑，`.scratch/personal-agent/acceptance-runs/20261024-020636/report.md` |
| p50 560.1 / p95 1141.3 ms、确认 3 / 0.30 | — | **实测**：同上 |
| 自测 17 条（本批）→ 19 条（现） | — | **实测**：`pytest --collect-only tests/test_agent_acceptance_runner.py` 现为 19；17 见本批 `+286/−0` 与 `AGENT-ACCEPTANCE.md` 的"自测 17 → 18"记述 |
| `A-EXEC-03` 耗时 / 超时路径证据 | — | **未验**（`not_run`，默认不跑慢场景） |
| 真模型选工具质量（B 层） | — | **未验 / 从未运行**（`not_run`） |
| `.scratch/*/SPEC-*.md` 设计稿 | — | **不存在于本仓库**：`.gitignore:71` 把 `.scratch/` 排除，spec 是本地文档，本报告不引用其内容 |
