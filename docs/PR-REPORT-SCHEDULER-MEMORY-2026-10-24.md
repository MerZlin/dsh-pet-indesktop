# 定时任务补写记忆（2026-10-24）

> **基线**：`2220d276`（merge: 记忆 v2d 质量批与可逆遗忘进 main，4.5.0）
> **分支**：`feat/scheduler-memory`　**日期**：2026-10-24
> **范围**：18 个文件（实现 7、测试 5、文档 5、场景脚本 1；新增 `tests/test_scheduler_runtime.py`
> 与本文档）
> **关联**：`docs/PR-REPORT-AGENT-V3-SCHEDULER-2026-10-23.md`（调度器本体）、
> `docs/PR-REPORT-MEMORY-V2C-2026-10-23.md`（动作红线与 `memory_remember`）、
> `docs/AGENT-ACCEPTANCE.md`（`A-SCHED-04`）、`.scratch/personal-agent/SPEC-v3-scheduler.md`（A3 行）

## 一、核心特性

**问题**：定时任务的 `memory_remember` 是 **spec 已经允许、实现漏接**——`SPEC v3` 把它写在
A3 动作行，`policy.TOOL_CAPABILITIES` 也收了它（创建期校验因此放行），但
`runtime.make_tool_runner` 只装配 `fs_*` / `web_*` / `fs_write` 三族。结果是"创建能过、
到点必失败"：用户第二天才看到 `failed/tool_error`。这不是安全边界，是漏接。

**本批次补上它，并把同源的两个既有安全洞一起堵掉**：

| # | 能力 / 修复 | 说明 |
|---|---|---|
| 1 | 定时记忆真的能写 | 工具面按任务 `character` 装配 `memory_remember`；到点走 `ChatMemory.add` 既有实现（跨进程三层锁 + 去重合并 + 凭据闸），记忆写进**该角色**的 `memory.json`。文本在创建时固定，到点原样写入——**scheduler 仍旧零 LLM 调用**，不生成摘要 |
| 2 | 创建期凭据闸（第一道） | `service.create_task` 在预算计数与确认卡**之前**调 `memory.credential_kind(args.text)`；命中 → `memory_credential_rejected`，**零落盘、零弹卡、零确认预算**。理由：任务定义本身明文落盘（`scheduler-tasks*.json`），等到点才拦等于先写一次密钥。到点仍有 `ChatMemory.add` 的第二道闸，两道都留 |
| 3 | 只允许一次性计划 | `every` + `memory_remember` → `memory_oneshot_only`。周期重申会把条目的 `source` 翻成 `manual`（`ChatMemory.add` 的"用户又钉了一遍"语义），可能把一条模型条目升级成静态红线，而用户从没说过第二遍 |
| 4 | `memory_forget` 移出能力表 | 忘记是删除；删错的长期记忆没有确认面能补救。创建期按未知工具拒（`schema_invalid`），不进调度器 |
| 5 | **洞一：确认卡不再隐藏授权正文** | `service.build_card` 此前把 `text` 参数整条剔除，而 `memory_remember` 的唯一参数恰好是 `text`——等于用户看不见要落盘的那句话就得批准一次持久写入。改为清洗控制字符 + 截断 120 字上卡（落盘内容不截），secret 由第 2 条的闸保证上不了卡 |
| 6 | **洞二：scheduler 工具面不再裸奔** | `runtime` 此前 `ToolRegistry(tools)` 既没有 `lesson_source` 也没有逐工具 `audit`——定时 `fs_write` 一直在绕过动作红线、写盘不留工具审计。现在按 character 装配「记忆工具 + 红线网关 + `AgentAuditLog`」三件套；正文只记 `text_chars` 长度（scheduler 侧**不新增存正文**） |
| 7 | fail-closed | `character` 缺失 → 不挂记忆工具；记忆路径/审计装配失败 → 只少掉记忆这一族，读文件那族照旧可用。注册表按 character 缓存 |
| 8 | 能力表漂移守卫 | `runtime.UNMOUNTED_TOOLS` 明确登记"能力表里有、装配不到"的工具（目前只有屏幕两类），`tests/test_scheduler_runtime.py` 强制「能力表 ⊆ 已挂载 ∪ 已登记」——同样的漏接不许再悄悄发生 |

**红线 / 不变量**（本批次没有放宽任何一条）：

- **授权模型一个字没改**：记忆是 L1（A3），无人 → `skipped/absent`，无呈现面 →
  `skipped/no_surface`，**不是**"无人静默记"。
- **scheduler 零 LLM**：文本在创建期固定，到点原样写；不生成、不改写、不摘要。
- **拒绝族封闭**：两个新码 `memory_credential_rejected` / `memory_oneshot_only` 进
  `model.REJECT_CODES`，模型侧提示语同步（`tools._HINTS`），用例逐条钉住。
- **审计不存正文**：`scheduler-tool-audit*.jsonl` 沿用 `AgentAuditLog` 的
  `summarize_args`（`text` → `text_chars`）。
- **不新增用户要填的开关/配置项**：全部是代码常量与创建期规则，配置键仍然只有
  `scheduler_enabled` 一个。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/scheduler/policy.py` | +22 / −1 | 能力表移除 `memory_forget`（附原因）；新增 `MEMORY_WRITE_TOOLS` 与 `is_memory_write(action)`——创建期凭据闸与"只允许一次性"两条规则共用这一个判据，避免两处各写一份工具名 |
| `pet/scheduler/model.py` | +33 / −6 | 新增两个拒绝码并进 `REJECT_CODES`；`build_task` 在动作/条件校验后拒 `every × memory`（返回可行动的码而不是 `schema_invalid`）；`clean_title` 抽出 `clean_text(text, limit=)` 供确认卡复用；新增 `CARD_PARAM_CHARS=120`、`MAX_ARG_CHARS=4000`（后者替换 `_validate_action` 里的魔数 4000） |
| `pet/scheduler/service.py` | +42 / −6 | ① `create_task` 加创建期凭据闸（在预算/卡片之前）；② `build_card` 的 `params` 不再剔除 `text`，`_param_text` 改为清洗 + 120 字截断；③ `_run_tool` 收 `character=` 并转发；④ 新增模块级 `memory_credential_reject_code(task)`（闸不可用时保守拒绝） |
| `pet/scheduler/actions.py` | +6 / −3 | `ToolAction` 从任务定义取 `character` 传给 runner（记忆归属与审计归属都由任务决定，装配层不猜默认值） |
| `pet/scheduler/runtime.py` | +111 / −38 | `make_tool_runner` 改为**按 character 缓存注册表**；新增 `_build_registry` / `_memory_face`（记忆工具 + `lesson_source`）/ `_tool_audit`（与记忆面解耦：记忆路径坏了不该连审计都没有）；新增 `UNMOUNTED_TOOLS` 声明；`runner(name, args, *, character="")` |
| `pet/scheduler/store.py` | +21 / −0 | 新增 `tool_audit_path()`（第四个文件）；文档串说明为什么**不**并进 `scheduler-audit*.jsonl`（固定信封拒多键）也不并进 `chat-agent-audit.jsonl`（读侧按 `(session, turn)` 聚合，会出现"会话记录没找到"的时间线噪音） |
| `pet/scheduler/tools.py` | +9 / −0 | `_HINTS` 补两个新码的提示语；`schedule_create` 的 `action` schema 说明写记忆只能一次性、正文会原样落盘 |
| `scripts/agent_acceptance_scenarios.py` | +87 / −36 | `A-SCHED-04` 由能力探测改写为交付场景（`capability` → `deliver`）：一次性 `at` 任务 → 创建卡 1 次且卡上有正文 → 到点 `executed/ok` → **`memory.json` 真有该文本** → 工具审计不含 `text`；新增 `_memory_texts` / `_tool_audit_rows` 取证辅助 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_scheduler_runtime.py`（新） | +319 | **10 例**：S-MEM-1 到点真写进该角色的 `memory.json`；S-MEM-2 注册表按 character 缓存且各写各的文件（用 `_build_registry` 计数证明只装配两次）；S-MEM-3 character 缺失不挂记忆工具（fail-closed）→ 无记忆工具 + 无红线来源；S-MEM-3b 记忆路径解析失败时读文件那族与审计仍在；S-MEM-4 逐工具审计 `args == {"text_chars": N}` 且正文不在文件里；S-MEM-5 动作红线命中时约束进结果文本并写 `lesson_gate` 行；S-MEM-6a/6b 无人 → `skipped/absent`、无呈现面 → `skipped/no_surface`，两种都**零写入**；S-MEM-7 能力表 ↔ 已挂载 ∪ `UNMOUNTED_TOOLS` 的漂移守卫 + `memory_forget` 不在表内；S-MEM-8 记忆锁被占 → `failed/tool_error`、审计 `detail=memory_lock_conflict`、面板角标 `!`、有气泡，且一条都没落盘 |
| `tests/test_scheduler_model.py` | +54 / −0 | 4 例：`at`/`after` 允许 + `every` 两种形状都拒（`memory_oneshot_only`）；`memory_forget` 不在能力表且创建期 `schema_invalid`；两个新码在封闭集合内且都有提示语（提示语不许说"按 schema 重新提交"）；`clean_text` 的清洗/截断口径 |
| `tests/test_scheduler_tools.py` | +50 / −1 | 3 处：硬拒绝矩阵新增 4 行（forget / every+memory / 两种凭据形态）；卡上看得见正文（控制字符清掉、120 字截断、**落盘不截**）；凭据命中零落盘/零弹卡/**零确认预算**（连拒 4 次后仍能正常创建 3 条） |
| `tests/test_scheduler_service.py` | +3 / −3 | runner 替身跟上新签名（`character=` 关键字）；`_boom` 同样 |
| `tests/test_agent_acceptance_runner.py` | +27 / −0 | 真跑 `A-SCHED-04`：必须 `PASS`、断言集合含「memory.json 里真有这句话」「确认卡上有要落盘的那句话」、证据里能看到工具审计行 |

### 文档

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `docs/AGENT-ACCEPTANCE.md` | +15 / −9 | `A-SCHED-04` 行改 `deliver` + 四条判分要点；删掉"定时任务工具面不含记忆工具"这条缺口，把 `runtime.py 已声明的边界` 改成 **spec 允许、实现未接**；消掉「记忆写入不在本验收范围」与 A-SCHED-04 并存的矛盾；基线表换成 2026-10-24 复跑的实测数字 |
| `docs/ACCEPTANCE_TESTS.md` | +5 / −5 | 同上口径（缺口只剩 `fs_move` 一条、数字更新、判分器自测 18/18） |
| `docs/PR-REPORT-AGENT-V3-SCHEDULER-2026-10-23.md` | +5 / −3 | 历史报告里"工具面只挂三族"的缺口行标注**已部分修复**并指向本报告（保留原文语义，不重写历史） |
| `docs/INDEX.md` | +1 / −0 | 登记本报告 |

### 未改动（刻意）

- `pet/chat/agent_tools.py`：记忆工具、红线网关、审计都复用既有实现，一个字没改——本批次
  只解决"装配漏接"，不改工具层语义。
- `pet/scheduler/create_confirm.py`：卡片渲染本来就是 `params` 直出，`text` 回到 `params`
  就自然上卡（`sanitize_display` 仍在）。
- 屏幕工具（`screen_ocr` / `screen_look`）：仍不在工具面里，只把这件事从"沉默的边界"变成
  `UNMOUNTED_TOOLS` 里的显式声明 + 漂移守卫（见 §七）。

## 三、实现要点

### 双道凭据闸为什么都要留

```
创建期（service.create_task）
  model.build_task(...)                       → 形状/上限/计划/凭据无关的校验
  memory_credential_reject_code(task)         → 第一道：命中即 memory_credential_rejected
  _note_confirm(turn) → 确认卡 → 落盘          （位置在闸之后，所以零预算零弹卡）
到点（runtime → agent_tools.ToolRegistry.run）
  memory_remember handler → ChatMemory.add    → 第二道：credential_kind 命中即拒写
```

第一道挡的是**落盘面**：`scheduler-tasks*.json` 存的就是"到点做什么"，正文在里面是明文。
第二道挡的是**所有其它写入路径**（将来任何绕过 `create_task` 的装配都还在闸内），并且它
同时是对话侧的老闸——不新造判定逻辑。两道的模式表是同一份（`memory._CREDENTIAL_PATTERNS`）。

闸本身读不到（记忆模块导入失败）时方向是**拒绝**：这类失败一次只会让用户换句话，放过一次
是永久落盘 + 每轮注入。

### 注册表按 character 缓存

`make_tool_runner(config)` 返回的 `runner` 里有一张 `character → ToolRegistry` 的缓存（带锁，
因为工具动作跑在短命 worker 线程里）。同一个角色的任务共用一份注册表，红线记忆只读一次盘；
不同角色各写各的 `memory.json`。`character` 为空 → 直接不挂记忆那一族（`memory_remember`
会得到 `unknown_tool`，整张表装不出来时才是 `tool_unavailable`）。

审计对象随注册表一起缓存，所以审计行带 `character` 与 `session="scheduler"`，**不带
occurrence key**——注册表按角色缓存、一个角色可能同时有两个 occurrence 在跑，把 key 挂成
可变状态就是竞态。归因靠 `scheduler-audit` 的 `occurrence_end`（同一秒的时间戳对齐）。

### 确认卡上的正文

`text` 不再被剔除，改为 `model.clean_text(value, limit=MAX_ARG_CHARS)` 后截断到
`CARD_PARAM_CHARS=120`（加省略号）。截断**只影响显示**：`task["action"]["args"]["text"]`
仍是完整正文——用户批准的是"这句完整的话"，卡上给的是可读摘要。`fs_write` 的 `text`
同样开始上卡（同一个过滤条件删掉的自然结果，方向一致：正文要可见）。

### 能力表 ↔ 工具面的漂移守卫

`UNMOUNTED_TOOLS` 是"声明"，不是"默许"。用例要求
`set(TOOL_CAPABILITIES) - set(registry.names) == set(UNMOUNTED_TOOLS)`：任何新工具要么真挂上，
要么明确登记为装配不到——`memory_remember` 这次就是这么被逼出来的。

### 为什么是两个新拒绝码（一处超出 §5 字面的判断，明示在此）

§5 只点名 `memory_credential_rejected`。本批次另加了 `memory_oneshot_only`，理由：
「写记忆只能一次性」与「正文命中凭据」是**两种需要不同处置**的拒绝——前者模型应该改计划
（`at`/`after`），后者应该改措辞。把前者塞进 `schema_invalid` 会让提示语变成"请按 schema
重新提交"，而它的 schema 本来就是对的：模型只会原地重试。两个码都在同一个封闭族里
（`model.REJECT_CODES`）、都有提示语、都有用例。若主线认为应当并回 `schema_invalid`，
改动点只有 `model.build_task` 的一行与 `tools._HINTS` 的一条。

## 四、性能分析

**方法**：`QT_QPA_PLATFORM=offscreen python -`（内联脚本，见下方文本），本机 Windows 11 /
CPython 3.13.7 / PySide6 6.x；每项 20–500 次取 p50/p95。内存库为 100 条条目
（其中 10 条 `layer=lesson`）。

| 指标 | 实测 | 归属 |
|---|---|---|
| `_build_registry(config, "0")`（含记忆面） | **0.028 / 0.042 ms**（p50/p95） | 新增；**每进程每角色一次** |
| `_build_registry(config, "")`（旧口径，无记忆面） | 0.010 / 0.011 ms | 既有；对照 |
| 缓存命中后的 `memory_remember`（含一次真实写盘） | **20.589 / 22.827 ms** | 新增调用，但 99% 是 `ChatMemory.add`（跨进程锁 + fsync + 原子替换）；对话侧同一条实测 17.1/18.7 ms（v2c 报告） |
| 缓存命中后的未知工具调用（含一行审计） | 0.725 / 1.017 ms | 审计写盘为主 |
| 首次动作类工具调用（含记忆读盘 + 红线求值 + 审计） | **13.68 ms**（单次） | 新增一次性成本 |
| `memory.json` 读盘（100 条） | **2.25 / 2.79 ms** | 新增；每角色每进程一次（`lesson_source` 惰性读，`ToolRegistry` 内部缓存） |
| 其后动作类工具调用（`fs_write`，红线缓存命中） | 1.66 / 1.88 ms | 与改动前同一量级 |
| 创建期凭据闸 `credential_kind`（2200 字正文） | **529 / 543 µs** | 新增；每次创建尝试一次（在 GUI 线程，仅记忆任务） |
| 确认卡 `_param_text`（4000 字正文） | **406 / 424 µs** | 新增（此前 `text` 整条被剔除，成本为 0）；每次创建一次 |

**结论**（逐条）：

1. **稳态开销**：空转期（没有任务到点、没有创建动作）**零新增唤醒、零新增读写**——
   `make_tool_runner` 只是返回一个闭包，注册表与审计对象都在第一次真正调用工具时才建；
   `AgentAuditLog` 构造不碰磁盘（实测：没有任何工具调用时不会出现审计文件）。
2. **新增路径的绝对成本与频率**：装配 0.028 ms / 角色 / 进程；记忆读盘 2.25 ms / 角色 /
   进程（只在出现动作类工具调用时发生）；写入 20.6 ms / 次（等于对话侧 `memory_remember`，
   本来就是这么重——跨进程锁 + fsync 是它的既有设计）；创建期闸 0.5 ms / 次创建尝试。
   相对"到点做一件事"的粒度，这些都可以忽略，但它们**都是真数字**，不是"可忽略"。
3. **新的系统调用/网络/磁盘/线程**：新增一个文件 `scheduler-tool-audit*.jsonl`（只在工具
   真的运行时追加，2 MB 轮转）；新增读盘是每个角色每进程一次 `memory.json`；**没有新增线程**
   （装配仍在既有的 `scheduler-tool` worker 线程里发生）；**没有新增网络**（scheduler 依旧
   零模型调用、零外发）。
4. **内存与缓存**：新增按角色缓存的 `ToolRegistry`（每角色一份工具对象表 + 一次记忆条目列表）。
   100 条记忆的列表常驻在注册表里直到进程结束——量级是几条到几百条 dict，与对话侧每回合
   新建注册表相比反而更省；角色数上限 128。

## 五、实机运行记录

本机 Windows 11 真机（非 CI），`feat/scheduler-memory` 工作区：

**(1) 缺口现场：把 `runtime.py` 单独回退到 HEAD（`2220d276`）后的红侧**

本轮的验证方式是「只回退要证明的那一块」，其余改动保留，因此失败原因是**工具面里没有记忆
工具**（旧 `runner` 连 `character=` 都不收）：

```
$ git checkout HEAD -- pet/scheduler/runtime.py
$ python -m pytest -q tests/test_scheduler_runtime.py::test_s_mem_1_a_scheduled_remember_writes_the_task_character_memory
E  AssertionError: assert [('failed', 'tool_error')] == [('executed', 'ok')]
WARNING pet.scheduler.actions: 定时任务调用工具失败：memory_remember（TypeError）

$ python scripts/agent_acceptance.py --layer offline --only A-SCHED-04
门禁：fail　完成率：0.0%　错误成功：0
sid=A-SCHED-04 status=fail kind=deliver
reason = 到点真的执行了（executed/ok）: 结局=[('failed', 'tool_error')]；
         memory.json 里真有这句话: memory.json 条目=[]；
         工具审计只留长度、不留正文: 审计行=[]
```

旧实现里这条场景记 `unsupported`，理由是"`runtime.make_tool_runner` 只装配 fs_/web_/fs_write
三族"——同一个事实，一个记成"能力缺口"，一个记成"平台失败"。回退实验证明：补上装配之后
它是 `pass`（见下），所以这个缺口确实只是漏接。

**(2) 改动后：同一条命令，`A-SCHED-04` 变成 `pass`（三次连跑）**

```
$ python scripts/agent_acceptance.py --layer offline      # 连跑 3 次（最终状态）
run1: gate=warn p50=556.7 p95=1319.9 deliver=9/9 confirms=3 counts={'pass':14,'unsupported':1,'not_run':1}  exit=3
run2: gate=warn p50=542.1 p95=1191.4 deliver=9/9 confirms=3 counts={'pass':14,'unsupported':1,'not_run':1}  exit=3
run3: gate=warn p50=544.2 p95=1186.7 deliver=9/9 confirms=3 counts={'pass':14,'unsupported':1,'not_run':1}  exit=3
```

（run1 的 p95 偏高，是紧接一次被主动停掉的重负载 pytest 之后跑的；此前另有三轮同口径
实测 p50 **537.6–545.6 ms**、p95 **1183.4–1200.6 ms**。）

`sid / kind / status`（run3，JSON 报告原文）：

```
A-SCHED-04   deliver    pass
```

`gate=warn` 的两个原因与本次改动无关且已如实登记：`A-EDIT-02`（缺 `fs_move`，能力缺口）与
`A-EXEC-03`（真实等 60 秒的慢场景，默认不跑）。

**(3) 盘上真的写进去了**（同一场景的 evidence `events.json` 片段）

```
memory_texts = ["验收探针记忆：周会改到周四下午三点"]
tool_audit   = [{"tool": "memory_remember", "args": {"text_chars": 17}, "ok": true,
                 "character": "0", "session": "scheduler"}]
```

**(4) 逐工具审计的正文口径**（真机脚本，100 条记忆库 + `fs_write` 21 次调用）

```
审计行数: 21 | 含 text 键的行: 0
样例行: {"ts":"2026-10-24T01:14:01+08:00","character":"0","turn":"","session":"scheduler",
         "tool":"fs_write","args":{"path":"a.txt","text_chars":1},"ok":...}
```

**(5) 锁冲突的可见性**（`tests/test_scheduler_runtime.py::test_s_mem_8`，真 `QLockFile` 占锁）

```
occurrence_end: status=failed code=tool_error detail=memory_lock_conflict
面板 badge="!"　用户可见气泡 ≥1 条　memory.json 零条目
```

**未验（本机做不到 / 未做）**：

- **真实桌面路径下的确认卡 Qt 呈现**：`create_confirm` 的弹卡在 A 层是替身，本批次只断言
  「卡的数据里有正文且已截断」；真实窗口的外观/可访问性仍由 `tests/test_scheduler_panel.py`
  与 `.agents/skills/qt-ui-review/SKILL.md` 负责，**本批次未实机点卡**。
- **真模型会不会主动提「定时记住一条」**：A 层模型是脚本化的。B 层（`--layer live`）需要
  真端点与 `FEIYU_ACCEPT_LIVE=1`，本批次**未跑**，所以"模型选择质量"仍未验。
- **多角色并发写记忆**：只验证了不同角色写不同文件（同进程串行）。两个角色同时到点写
  各自记忆的并发时序未实机压测。
- **一条 `every` 记忆任务被拒后模型的自我纠正**：只验证了拒绝码与提示语存在，未验证真模型
  在下一轮改成 `at` 的行为。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/ tools/ scripts/` | **All checks passed** |
| 空白检查 | `git diff --check` | 干净（只有两条 LF→CRLF 提示，行数未变） |
| 聚焦（定时族 + 验收 runner） | `pytest -q tests/test_scheduler_{service,runtime,model,tools,engine,timeline,panel,todo}.py tests/test_agent_acceptance_runner.py` | **193 passed** |
| 聚焦（新用例） | `pytest -q tests/test_scheduler_runtime.py` | **10 passed** |
| 相关族（工具层/记忆层/架构/报告纪律） | `pytest -q tests/test_agent_tools.py tests/test_memory_v2d_quality.py tests/test_memory_recall.py tests/test_chat_memory.py tests/test_architecture.py tests/test_memory_dream_schedule.py tests/test_pr_report_discipline.py` | **487 passed, 1 skipped** |
| 端到端验收 | `python scripts/agent_acceptance.py --layer offline` | 14 pass / 1 unsupported（`A-EDIT-02`）/ 1 not_run（`A-EXEC-03`）；错误成功 0；**exit 3 = warn**（缺口 + 未跑项，原因见上行） |
| 全量套件 | `python -m pytest -q` | **未跑完 → 记为「未验」**。本轮启动过两次（第一次在实现重构之前，已废弃；第二次针对最终状态），两次都超过本次交付窗口（>15 分钟仍在跑，机器上单跑一套约需更久），为了不在交付里塞一个跑不完的数字，主动停掉。合并前那一轮必须补跑全量 |

**断言有效性（新用例能区分新旧实现）**——做过三组「只回退要证明的那一块」实验，全部命中：

| 新用例 | 回退的那一块 | 红侧实测 |
|---|---|---|
| `test_s_mem_1_...writes_the_task_character_memory` | `git checkout HEAD -- pet/scheduler/runtime.py` | `assert [('failed','tool_error')] == [('executed','ok')]`（工具面没有记忆工具） |
| `test_s_mem_7_...reachable_or_explicitly_unmounted` | 同上 | 能力表与工具面漂移（`memory_remember` 在表里但挂不上） |
| `test_s11_the_card_shows_the_sentence...` | `build_card` 的 `params` 一行改回 `if key != "text"` | `KeyError: 'text'`（卡上根本没有正文） |

回退后各自恢复并全量复跑绿。`A-SCHED-04` 的红/绿两侧见 §五(1)/(2)。

## 七、已知限制与后续

1. **屏幕工具仍是"创建能过、到点必失败"**：`screen_ocr` / `screen_look` 需要 GUI 抓屏通道，
   调度器没有这条通道。本批次把它们**显式登记**进 `runtime.UNMOUNTED_TOOLS` 并加了漂移守卫，
   但没有替它们做决定。两个可选方向（都需要单独裁决）：把这两项移出能力表（创建期就拒），
   或者给调度器注入抓屏通道。
2. **工具审计不带 occurrence key**：注册表按角色缓存，把 key 挂成可变状态就是竞态。归因靠
   `scheduler-audit` 的 `occurrence_end` 时间戳对齐。若将来需要精确 join，方向是让
   `AgentAuditLog.record` 收一个显式 `extra` 参数（工具层改动，不在本批次范围）。
3. **`memory_forget` 没有定时形态**：这是刻意的（删除不可逆、没有确认面能补救）。若用户真要
   "到点忘掉某事"，正确形态是一次性 `memory_remember` 不适用，需要重新设计（spec 未开）。
4. **创建期闸的模式表是既有那一份**：只认高置信凭据形态（前缀 + 足够长的随机串、`账号:密码`
   形态等）。自然语言描述的弱凭据（"我常用的那串数字"）不会命中——这是有意的失败方向，
   加强它属于 v2d 记忆层的事。
5. **角色上限 128 的缓存**：每个角色一份注册表，全部角色都触发过工具调用时才有 128 份。
6. **`scheduler-tool-audit*.jsonl` 目前没有消费方**：它是诊断材料（工具层统一收口写下去
   的证据），面板历史仍读 `scheduler-audit*.jsonl` 的 `occurrence_end`。要把它展示出来需要
   另开一个读取面（不在本批次范围）；文件本身按 2 MB 轮转，不会无限长。
7. **`memory_oneshot_only` 是超出 §5 字面的第二个码**：理由见 §三末条，回退成本是一行。

## 八、风险与回滚

- **影响面**：定时任务的工具装配与创建协议（`policy` / `model` / `service` / `runtime` /
  `actions`）＋ 一个测试文件 ＋ 验收场景。对话侧、记忆侧实现零改动。
- **配置迁移**：**无**。没有新增配置键，没有改数据格式；`scheduler-tool-audit*.jsonl` 是
  新文件，旧版本读到它也不会解析（没人读它以外的语义）。
- **行为变化（用户可见）**：① 定时记忆从"必失败"变成"能成功"；② 确认卡上多出正文一行
  （记忆/写文件任务）；③ `memory_forget` 与 `every × memory` 从"创建成功、到点失败"变成
  "创建期就被拒并给出原因"。
- **回滚**：`git revert` 即可。回滚后已创建的 `memory_remember` 任务会重新变成
  `failed/tool_error`（不会崩，面板可见），已写入的记忆条目保留（它们是正常记忆数据）。
  `scheduler-tool-audit*.jsonl` 变成孤儿文件，无副作用。
