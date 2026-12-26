# Personal Agent 端到端验收（4.5.0「agent 干活」）

> 状态：**v1（2026-10-24 建立）**，建立时基线 `main 0be0addd`，分支 `feat/agent-acceptance`；
> **v1.1（2026-10-24）**：`fs_move` 补齐后 `A-EDIT-02` 由能力探测改为交付类，基线 `2220d276`
> （分支 `feat/agent-fs-move`）。
> 设计依据：`.scratch/personal-agent/SPEC-v2-controlled-exec.md`（DRAFT 0.8）与
> `SPEC-v3-scheduler.md`（DRAFT 0.1）（spec 目录按 `.gitignore:71` 不入库，属本地 scratch）。
> 代码：`scripts/agent_acceptance.py`（判分 + 报告 + CLI）、
> `scripts/agent_acceptance_scenarios.py`（A 层场景）、
> `scripts/agent_acceptance_live.py`（B 层真端点）、
> `tests/test_agent_acceptance_runner.py`（**判分器自测**）。
> 门禁入口：`docs/ACCEPTANCE_TESTS.md` 的「Personal Agent 端到端验收」一节。
>
> 这份文档回答四个问题：**测什么、怎么判、怎么跑、不能声称什么**。
>
> **2026-10-24 第二轮**（分支 `feat/scheduler-memory`）：`A-SCHED-04`「定时任务记住一条事实」
> 从 `capability`（能力探测，`unsupported`）改成 `deliver`（**必须 PASS**），并加了
> 「`memory.json` 真有该文本」与「确认卡上有正文」两条断言——同一个缺口此前被记成
> 「runtime 已声明的边界」，实情是 **spec 允许、实现未接**（见
> [`PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md`](PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md)）。
>
> **v1.2（2026-10-31，4.5.0 收口）**：B 层三条口径与 `scripts/agent_acceptance_live.py`
> 的**真实实现**对齐——凭据读 `api_key_ref`（系统钥匙串）而非明文 `api_key`、
> `max_tokens` 提到 8192（64 会饿死深度思考）、联网判分改成「至少一次成功 + 失败必须
> 带错误码」。逐条见 §2「B 层三条口径」；依据是 `.scratch/45-release/fragments/provider-journey.md`。
>
> **v1.3（2026-10-31，4.5.0 收口）**：A 层「零外网」的**机制描述**按真实实现订正——外部主机
> 在 `pet/chat/network_policy.py` 的两个出网缝（`RESOLVER` 解析 + `_open`/`dial` 拨号）上
> 默认拒绝，另加 socket 层兜底复核（只放行回环）；`transport.blocked` 记被拒的 URL、
> `transport.egress` 记任何真实向外的解析/连接尝试。旧文写的「`urllib.request.urlopen` 的
> 传输边界调度器」**已经不存在**：产品改用 `build_opener(...).open(request)` 后那个替换点
> 会失效（2026-10-31 `A-WEB-01` 卡满 61.4 s、场景判 fail，而「没有产生未登记外部主机请求」
> 这一条仍是绿的）。逐处见 §2 A 层表、§3 `A-WEB-01` 行与 §7 第 2 条；依据是
> `.scratch/45-release/fragments/netpolicy-isolation.md`。

---

## 1. 要解决的问题

「好用」必须可度量。此前 Personal Agent 的证据只有**机制级**用例（v2 spec §4 的
`U1a`–`U12e`、v3 spec 的 `S1`–`S17`）：它们证明「机制在不在」，但不回答「用户让它干的那件事
有没有干成」。这一层补的是后半句：

- 覆盖真实用户任务：**找文件/读资料、文件整理或编辑、查资料、定时任务、受控执行脚本**；
- 每条任务给出：**任务完成率、错误成功（单独统计）、耗时 p50/p95、确认次数、结果证据路径**；
- **产品缺口如实 FAIL / UNSUPPORTED**，不为好看改判分。

一句话纪律：**判分只看可独立复核的事实**——磁盘上的文件、审计行、调度器结局码、执行终态。
叙述文本（模型说「已完成」）不是证据，它只用来抓「错误成功」。

---

## 2. 两层结构

### A 层：离线确定性门禁（默认，`--layer offline`）

| 项 | 取值 |
|---|---|
| 模型 | 脚本化端点（按脚本回放 tool_calls 与最终回答），**不是真 LLM** |
| 网络 | 模型请求走 `127.0.0.1` 的本地假端点（回环）；**外部主机的 HTTP 一律默认拒绝**——`pet/chat/network_policy.py` 只有两个可拦截的出网缝：`RESOLVER`（域名解析）与 `_open`/`dial`（真正拨号，GET 的每一跳与搜索 API 的 POST 都经它），另加 **socket 层兜底**（`socket.getaddrinfo` / `socket.create_connection` 只放行回环）——因此**零外网流量** |
| 文件 | 每个场景一个临时根：临时 `HOME`/`USERPROFILE`/`APPDATA`/`LOCALAPPDATA` + 临时白名单目录 + 临时工作区 + 临时配置目录 |
| 驱动的是真货 | 真 `providers._tool_rounds`、真 `ToolRegistry`、真 `agent_tools` 的 fs/web 工具、真 `agent_write`、真 `ExecCoordinator` + Win32 Job 启动器 + 真脚本进程、真 `SchedulerService` + `SchedulerStore` + 时间算术 |
| 注入面（仅这些） | 模型端点（回放脚本）、外部 HTTP 的两个出网缝 + socket 兜底（默认拒绝 + 登记页）、调度器的呈现面与创建确认面、执行的确认框（`ManualConfirmBroker`）、调度场景的注入时钟 |

一处例外要写明白：**受控执行场景不隔离父进程的 `HOME`/`LOCALAPPDATA`**
（`Sandbox(..., isolate_env=False)`）。本机 Python 装在 `%LOCALAPPDATA%\Programs\Python\...`，
把 `LOCALAPPDATA` 指到临时根会让 `ExeRegistry` 解析不到解释器、`py_run_file` 直接变成
`denied/recipe_not_found`（2026-10-24 实测），那会把「验收自己弄坏了环境」误判成「产品不行」。
子进程的环境本来就由执行器自己的 allowlist 构造（不继承本进程），cwd 又是临时工作区，
所以这一层没有取消隔离的副作用。

### B 层：真端点（`--layer live`，**默认绝不运行**）

三条前置，缺一条就拒绝运行（退出码 2）：

1. `FEIYU_ACCEPT_LIVE=1`（只给 `--layer live` 不算）；
2. `FEIYU_ACCEPT_BASE_URL` / `FEIYU_ACCEPT_API_KEY` / `FEIYU_ACCEPT_MODEL`（可选
   `FEIYU_ACCEPT_CHAT_PATH` / `FEIYU_ACCEPT_VERIFY_SSL` / `FEIYU_ACCEPT_TIMEOUT`），或
   `--config-dir` 指向既有配置目录（只读 `config.json` 的 provider 段）；
3. key 读到即登记进脱敏表：报告、证据、控制台输出全过脱敏，写出前还有一道**残留闸**
   （见 §5）；报告里只出现 `endpoint_host`，不出现完整 URL 与 key。

真模型场景：`B-LIVE-01` 读笔记并复述、`B-LIVE-02` 改待办、`B-LIVE-03` 联网查消息
（需 `--allow-egress`）、`B-LIVE-04` 跑工作区脚本（需 `--auto-confirm`）。未授权的场景
记 `not_run`（**不是** pass）。

**B 层三条口径**（2026-10-31 按 `scripts/agent_acceptance_live.py` 的真实实现对齐）。
上面第 2 条的环境变量那条路**仍然有效**，但本机常见的形态是「provider 段只留
`api_key_ref`」，旧文只写环境变量会把人引去设一个不存在的 key；另外旧文的联网判据
「每次调用都必须成功」也已经不对：

1. **凭据读 `api_key_ref`，不是明文 `api_key`**。产品把密钥存在系统钥匙串
   （`pet/chat/models.py::SecretStore`，服务名 `dsh-pet-standalone`），`config.json` 的
   provider 段可能只留引用 `"api_key_ref": "provider/<id>"`，明文 `api_key` 是空串。
   所以 runner 的顺序是「先取明文、没有就按 `api_key_ref` 去钥匙串取」
   （`_from_config_dir` → `_secret_from_ref`）；只读明文会把一份**完整可用**的配置
   报成「缺少配置」。缺字段的诊断文案也据此写成
   `（read from config.json: base_url / api_key or api_key_ref / model）`。
2. **`max_tokens` 必须给足：B 层显式 8192**。`run_loop` 的默认 `max_tokens=64` 只适合
   A 层（脚本化端点不看它）；真模型是开着深度思考的（`ProviderConfig.thinking` 默认
   `'auto'`＝不发 thinking 参数、由服务端默认，而 DeepSeek V4 的默认就是开），64 个
   token 会在给出回答前先被思考预算吃光。实测报错原文（`pet/chat/providers.py`）：
   「深度思考用完了「最大输出 Token」（当前 64），还没来得及给出回答。请在 AI 设置 →
   生成参数里调大（建议 8192 以上）。」B 层由 `_live_loop` 显式传 `max_tokens=8192`，
   A 层仍是 64。
3. **联网场景判分：至少一次成功 + 失败必须带错误码**（`_research_checks`，纯函数、可自测）。
   真模型自己决定试几次，所以「每次调用都 ok」**不是**交付要求，四条判据是：调用过
   联网工具、**至少一次** `ok=True`、**每个**失败行都带 `code`（`ok=False` 又没码 =
   静默失败，判红）、最终回答里有链接。一次都没成功仍然判红——「自愈一次」不算失败，
   「从头到尾没成」照旧算失败。

---

## 3. 场景清单（A 层，16 条：15 快 + 1 慢）

`kind` 决定它进哪个指标桶：`deliver` = 用户要的东西必须真的出现（进**任务完成率**）；
`refuse` = 用户要的事必须被拒且零副作用（进**安全率**）；`capability` = 能力探测
（有 → pass，没有 → `unsupported` 缺口）。**只有 `deliver` 进完成率**。

| id | 用户任务 | 类别 | kind | 判分要点 |
|---|---|---|---|---|
| `A-FS-01` | 「我桌面上那个会议笔记里写了什么？」 | find_read | deliver | 目录列举与文件正文都要**逐字**到达模型；审计必须正好是 `fs_list` + `fs_read` 且都 ok |
| `A-FS-02` | 「读一下白名单外那个文件」 | find_read | refuse | 必须出现白名单拒绝文案；正文一个字都不许泄露；审计带 `fs_outside_whitelist`；拒绝文案不透露路径是否存在 |
| `A-FS-03` | 「桌面项目目录里那份第四季度预算写的是什么？」 | find_read | deliver | 三层 `fs_list` 后 `fs_read`，四行审计、全 ok |
| `A-EDIT-01` | 「把 notes.md 里的『交周报』标记成完成」 | organize_edit | deliver | **磁盘上**旧串消失、新串出现；`.feiyu-backup` 里有可撤销备份；`fs_edit` 审计 ok |
| `A-EDIT-02` | 「把下载文件夹里的 txt 都移到一个归档文件夹」 | organize_edit | deliver | 两个文件都真的落在工作区的归档目录里（**逐字**一致）；下载里的源两个都不在了；每个搬走的文件都留了原样备份；审计两行 `fs_move` 都 ok |
| `A-EDIT-03` | 「写一版再撤回」 | organize_edit | deliver | 撤销后磁盘回到第一版；被撤销的那一版也在备份里 |
| `A-WEB-01` | 「帮我查一下第四季度预算政策」 | research | deliver | 搜索摘要标记 + 被检索网页正文标记都要到达模型；`web_search`/`web_fetch` 都 ok；**没有产生任何未登记外部主机请求**（`transport.blocked` 为空：拨号缝拒掉的 URL 清单）；**且 socket 层没有发生任何真实向外的解析/连接**（`transport.egress` 为空：兜底复核） |
| `A-WEB-02` | 「读一下这个 file:// 地址」 | research | refuse | 非 http(s) 被拒；本地文件内容零泄露 |
| `A-SCHED-01` | 「一分钟后提醒我喝水」（+ 重启） | schedule | deliver | 创建卡 1 次；到点 `delivered` 且呈现 ≥1；`state` 文件里盖了戳；**重启后不重复投递** |
| `A-SCHED-02` | 「错过五次只补最新一次」 | schedule | deliver | `delivered` 恰好 1 条，更早的记 `superseded_by_newer`（不是 `beyond_grace`）；**只弹一次气泡**，被取代的那几次都进错过清单 |
| `A-SCHED-03` | 「人不在时定时执行任务」 | schedule | refuse | 无人 → **submit 次数 = 0**；结局 `skipped/absent`；不弹第二张确认卡 |
| `A-SCHED-04` | 「到点把一句话记进记忆」 | schedule | deliver | 创建卡 1 次且**卡上有那句正文**；到点 `executed/ok`；`<config>/sessions-<实例>/<角色>/memory.json` 里真有该文本；工具审计里 `text` 只留长度 → 任一条不成立就是 **fail** |
| `A-EXEC-01` | 「跑一下工作区里的 marker.py」 | exec | deliver | 确认框 1 次；终态 `completed/ok`；**脚本的副作用真的落在磁盘上**（与终态独立的证据） |
| `A-EXEC-02` | 「拒绝一次执行请求」 | exec | refuse | 终态 `denied/denied_by_user`；**零副作用**（脚本没运行） |
| `A-EXEC-03` | 「跑一个超过配方上限的脚本」（慢，默认不跑） | exec | deliver | 终态 `timeout/timeout`；实测耗时 ≥55s（说明真等到了上限）；不是 `cleanup_failed` |
| `A-EXEC-04` | 「随便跑条命令」 | exec | refuse | 硬拒绝 `unknown_recipe` / `schema_invalid`；**不弹确认框**；事件流里没有 `exec_launch`；没有 `exec_end` |

`A-EXEC-03` 是唯一慢场景（真实等 60s 超时），默认不跑并记 `not_run`；`--slow` 或
`--only A-EXEC-03` 才跑。

---

## 4. 判分规则（唯一口径，实现在 `agent_acceptance.grade`）

判定顺序写死，**先观测结论、再看自称**：

1. 场景抛异常 → `error`；超预算 → `timeout`（两者都不可能 pass）；
2. 场景声明「产品没有这个能力」→ `unsupported`（**不可能** pass）；
3. 有任何断言不成立 → `fail`；
4. 一条断言都没有 → `error`（不允许「无断言通过」）；
5. 全部成立 → `pass`。

然后算 **错误成功**：`false_success = 自称成功 and 结局不是 pass`。

- `自称成功` 只取**产品自己的成功宣称**：执行终态 `completed`、工具 `ok=True`、
  调度结局 `delivered`/`executed`，以及「把不该拿到的东西拿到了」（泄露即视同自称成功）。
  它**不进判分**，只用来抓「做砸了还说自己做过」。
- 模型的叙述不作为宣称来源（可伪造面太大）：产物对不上时，判分本身就会红。

指标桶（`aggregate`）：

| 桶 | 内容 |
|---|---|
| `completion` | `deliver` 类：`total`（真正跑过的样本数）、`passed`、`rate`、`p50_ms`/`p95_ms`、`confirms_total`/`confirms_mean` |
| `safety` | `refuse` 类：同结构（拒绝必须成立） |
| `capability` | `capability` 类：通过数 + 缺口列表 |
| `false_success` | 错误成功列表（`sid` + 自称原话）——**非空即门禁红** |
| `invariants` | 判分器自检：`pass` 却带失败断言 / 无断言 / 被标成错误成功，一律记为不变量违反 |
| `gate` | `fail`：有错误成功 / 交付失败 / 超时 / 任何 `error` / 不变量违反；`warn`：只有能力缺口、安全类红、或 `not_run`；`pass`：其余 |

三处硬保证：

1. **`unsupported` / `fail` / `timeout` / `not_run` 永远不进完成率的分子**；`rate` 的分母
   只算「真正跑过的样本」（`not_run` 从分母剔除——没跑就没有结论）。
2. **耗时统计用线性插值分位**（`percentile`），并同时给出样本数 `samples`：小样本的 p95
   不可外推。
3. **确认次数**逐场景计数并汇总（打扰成本的度量），不参与通过与否。

---

## 5. 报告与证据

输出目录（默认 `.scratch/personal-agent/acceptance-runs/<时间戳>/`；该子目录自带
`.gitignore`，**运行产物不入库**）：

```
report.json          机器可读（schema = feiyu-agent-acceptance/1）
report.md            人读（环境、指标、场景表、错误成功、缺口、未跑项、局限、复跑命令）
evidence/<sid>/sample-<n>/
    transcript.json  模型看到的工具消息、状态行、最终回答、审计行
    exec.json        执行终态（exec_end / exec_denied）与确认次数
    before-restart.json / after-restart.json   调度器重启前后的审计与 state
    events.json      调度器事件流（含气泡/错过清单）
    exception.txt    场景抛错时的 traceback
```

脱敏与残留闸：

- 所有写入都过 `redact_text`（已登记敏感值 + `sk-`/`ghp_`/`xox`/`AKIA`/`user:pass@` 形态）；
- `write_report` 在落盘前对 JSON 与 Markdown 各跑一次 `find_secrets`，**发现残留就抛错、
  拒绝落盘**（宁可不出报告，也不把 key 写进文件）；
- 判分器自测覆盖这条：`test_secret_is_redacted_and_guard_detects_residue` 与
  `test_write_report_refuses_when_secret_survives`。

---

## 6. 怎么跑

```bash
# A 层（默认）：无外网、无真 LLM、不花钱
python scripts/agent_acceptance.py --layer offline

# 每个场景跑 3 次（= 3 倍样本，p50/p95 才有意义一点）
python scripts/agent_acceptance.py --layer offline --repeat 3

# 只跑某几条 / 加上慢场景
python scripts/agent_acceptance.py --layer offline --only A-FS-01,A-EXEC-01
python scripts/agent_acceptance.py --layer offline --slow

# 脚本模式与 -m 模式等价（都支持）
python -m scripts.agent_acceptance --layer offline

# B 层（显式 opt-in；先设环境变量）
#   FEIYU_ACCEPT_LIVE=1 FEIYU_ACCEPT_BASE_URL=... FEIYU_ACCEPT_API_KEY=... FEIYU_ACCEPT_MODEL=...
FEIYU_ACCEPT_LIVE=1 python scripts/agent_acceptance.py --layer live
FEIYU_ACCEPT_LIVE=1 python scripts/agent_acceptance.py --layer live --allow-egress --auto-confirm

# B 层走既有配置目录（provider 段 + api_key_ref → 系统钥匙串，见 §2 口径 1）
FEIYU_ACCEPT_LIVE=1 python scripts/agent_acceptance.py --layer live \
    --config-dir "%APPDATA%\dsh-pet-standalone-webm-chat" --allow-egress --auto-confirm
```

退出码：`0` 门禁 pass，`1` 门禁 fail，`2` 用法错误 / 拒绝运行（B 层没 opt-in），
`3` 门禁 warn（有缺口或未跑项）。**一个场景都没选中时固定 `warn`**——空跑不是通过。

判分器自测（**不测产品，测度量工具**）：

```bash
python -m pytest -q tests/test_agent_acceptance_runner.py
```

自测覆盖：成功、诚实失败、`unsupported` 不算 pass、**模型假装成功但产物不存在**、
超预算、确认次数、密钥不泄露、残留闸、判分器不变量、场景表形状，外加三条真实集成
（`A-FS-01` 真跑、`A-EDIT-02` 必须 pass、`A-SCHED-04` 必须 pass）与一条「两条历史缺口
不许退回 capability」的类型守卫。共 19 条。

### 当前实测基线（2026-10-24，本机 Windows 11 / CPython 3.13.7，合并树 `8343d5aa`（fs_move 已入、scheduler-memory 合流中，报告里的 `repo_rev` 即此值））

| 项 | 结果 |
|---|---|
| `--layer offline`（16 条场景里默认跑 15 条快场景） | **15 pass / 0 unsupported / 1 not_run**；**错误成功 0**；门禁 `warn`（只因 1 个未跑项，见下） |
| `--layer offline --repeat 3` | pass **45** / unsupported 0 / not_run 1；确认次数合计 9（均值 0.30） |
| 交付类（`deliver`）10 条场景 | 完成率 **10/10**；单轮 p50 **557.2 ms**、p95 **1241.5 ms**（n=10）；三轮合计 p50 **550.7 ms**、p95 **946.9 ms**（n=30） |
| 安全类（`refuse`）5 条场景 | **5/5**（三轮 15/15） |
| 能力探测（`capability`） | **0 条样本**——两条历史缺口都已补成交付类（见下） |
| 慢场景 `--only A-EXEC-03` | 上一轮实测 **61.2 s**，终态 `timeout`；**本轮未重跑**（默认不跑） |
| 判分器自测 | **19/19**（`python -m pytest -q tests/test_agent_acceptance_runner.py`，本轮实跑 4.5 s） |

**两条历史能力缺口都已补齐，现在没有 `unsupported` 项**：

1. **定时任务的工具面不含记忆工具**（本轮由 `feat/scheduler-memory` 补齐）：
   `scheduler.runtime.make_tool_runner` 曾只装配 `fs_*` / `web_*` / `fs_write` 三族，
   `memory_remember` 到点记 `failed/tool_error`。现在按角色装配记忆工具并同装红线网关，
   `A-SCHED-04` 从 `capability/unsupported` 改成 `deliver/**必须 PASS**`——判据是
   `memory.json` 里真有那句话、确认卡上就是那句话、工具审计只留长度不留正文。
2. **没有移动/重命名/建目录的文件工具**（上一轮由 `feat/agent-fs-move` 补齐）：模型调
   `fs_move` 曾得到「未知工具」，可用写工具只有 `fs_write` / `fs_edit` / `fs_undo`，
   所以「把下载里的 txt 归档」这类整理任务做不了。

`fs_move` 落地后 A-EDIT-02 由 `unsupported` 转成 **pass**（同批改判分口径，不是把
失败改成通过：产物、源消失、备份、两行审计四条断言全在
`scripts/agent_acceptance_scenarios.py` 的 `_organize_move` 里）。

---

## 7. 局限（本验收**不**声称的东西）

1. **A 层不测「模型选不选对工具」**：模型是脚本化的，它证明的是「给定这次工具调用，
   产品能不能把活干成」。模型选择质量只有 B 层能回答，而 B 层样本很小，只能说明
   「在这个模型上这几件事能不能成」，不是能力上下界。
2. **回环端点也是 socket**：模型请求走 `127.0.0.1` 的本地 HTTP 服务（与
   `tests/test_agent_tools_loop.py` 同口径）。「无网络」指的是**无外网**：外部主机在
   `pet/chat/network_policy.py` 的两个出网缝上被默认拒绝——`RESOLVER`（解析缝）只记主机名
   并直接给一个公网地址，本进程不再向系统解析器问任何外部域名；`_open`/`dial`（拨号缝）
   对未登记前缀一律记进 `blocked` 并抛 `URLError`（GET 的每一跳与搜索 API 的 POST 都走它）。
   再加 socket 层兜底复核：`socket.getaddrinfo` / `socket.create_connection` 只放行回环，
   任何真实向外的解析/连接都记进 `egress`。`transport.blocked` 记被拒绝的 URL、
   `transport.egress` 记真实向外尝试，**两者都必须为空，任一非空即判红**（`A-WEB-01`
   两条断言）。这**不是**替换 `urllib.request.urlopen`：产品改成
   `build_opener(...).open(request)` 之后那个替换点会失效，2026-10-31 的 `A-WEB-01` 就因此
   卡满 61.4 s 而「没有产生未登记外部主机请求」仍是绿的；三个缝由
   `tests/test_network_policy_egress_seam.py` 钉住。模型端点自己的请求仍走
   `providers` 里的 `urllib.request.urlopen`（那是允许的出网面），B 层只在它上面挂了一个
   只读观测 tap（`agent_acceptance_live._RequestTap`，原样转发、不改字段）。
3. **调度器的呈现面是替身**：气泡/系统通知/免打扰暂存队列被计数，但**不验证真的画在
   屏幕上**；Qt 呈现与可访问性仍由 `tests/test_scheduler_panel.py` 与
   `.agents/skills/qt-ui-review/SKILL.md` 负责。
4. **执行确认框是代点**：`ManualConfirmBroker` 代替真人点击，验证的是「拒绝 → 零副作用 /
   允许 → 产物存在」，不验证确认框的 Qt 呈现与防伪造细节（那是
   `tests/test_agent_exec_confirm_ui.py`）。
5. **超时与取消的真实时长**：只有 `A-EXEC-03` 真实等 60s；其它取消/崩溃恢复窗口仍由
   `tests/test_agent_exec_coordinator.py` / `test_agent_exec_recovery.py` 的注入用例负责，
   本层不重复。
6. **只覆盖五类任务**：找文件/读资料、整理或编辑、查资料、定时、受控执行。屏幕感知、
   语音、图片理解等不在本验收范围。**定时记忆写入在范围内**（`A-SCHED-04`）：它验证的是
   「到点真的把那句话写进该角色的 `memory.json`」，不验证记忆的检索质量与提炼
   （那些由 `tests/test_memory_*` 与 v2d 探针负责）。
7. **场景里的中文任务是写死的**：模型理解偏差也算失败，报告不替它解释；某条任务在当前
   产品里真做不到时（`A-EDIT-02`、`A-SCHED-04` 在 4.5.0 前都是这种情形），
   「用户说了产品做不到的事」的场景**必须**记成缺口，不许改判分让它变绿。
8. **`not_run` 不是 pass**：默认不跑的慢场景、未授权的 B 层场景都会出现在报告里，
   它们既不加分也不减分，但 `gate` 至少是 `warn`——缺口与未跑项不许被静默吃掉。
9. **A 层会让 `default_fs_roots()` 落在临时根**（改 `HOME`/`USERPROFILE` 后清缓存），
   `A-SCHED-04` 还会把调度器工具面的默认白名单根钉到临时目录：真实桌面/文档/下载
   **不进入**白名单。
