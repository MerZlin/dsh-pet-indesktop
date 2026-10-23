# 参数类型契约、错误正文凭据闸、URL 主机名、人物卡播报守卫、验收替身读口（2026-10-24）

> **基线**：`1b4aba18`（合并 `fs_move` 事务面第二轮修复之后）
> **分支**：`fix/45-fix3-bcast`　**提交**：`db122811`　**日期**：2026-10-24
> **范围**：13 个文件（实现 6 / 脚本 1 / 测试 6），另加本文档
> **关联**：上一批 [`定时任务联网工具与播报守卫`](PR-REPORT-SCHEDULER-WEB-GUARD-2026-10-24.md)
> 把「执行前 args 契约」做成了键集合校验（`tool_args_mismatch`）；本文的 ① 是它的
> **类型**延伸，④ 是它的**用户文案**延伸。⑥a 是那份报告「先例 ①：测试替身比真货更好用
> 会把死代码永久掩盖」的**行为层**延伸——同形守卫挡不住同名异义的读口。

## 一、核心特性

六项都不是新功能，只修「说了但没做到」与「做到了但说了别的」。每一项都是既有代码里
已经能触发的真实缺陷，不是防御性猜测。

| # | 改前什么行为 | 改后什么行为 | 触发路径 |
|---|---|---|---|
| ① | 执行前参数契约**只核键集合**：`required` 在不在、有没有 schema 不认识的键，值的类型一概不看。`{"path":"notes.txt","content":null}` 两个键都在，于是契约通过；`agent_write._text_arg` 把 `None` 折成 `""` ⇒ **把已有文件清空并报成功** | 按 schema 逐键核**类型**，不符即拒，原因码 `tool_args_type`。显式空串 `content:""` 仍然合法（那是用户确认过的「写成空的」这个意图），与 `null` 必须分开 | 从磁盘加载的旧任务不重新过 `build_task`，到点直接执行 → `make_tool_runner` 的 runner（`pet/scheduler/runtime.py:231`） |
| ② | 服务端错误正文原样进 `ProviderError` → 拼进 `StreamEvent('status')` → 气泡 activity → 随 `ChatMessage.activity` **落盘**。这条路径**不经** `ProgressNarrator`，播报的凭据闸管不到它。厂商的 `error.message` 会把请求内容回显（包括它收到的 API key） | `agent_progress.safe_error_text` 与记忆闸同一个检测器（`_credential_kind`），命中即**整段**替换成 `CREDENTIAL_ERROR_SUMMARY`，日志只记模式名不记值；失败**事实**照旧播报 | 任一 provider 错误；最要紧的是 planner 首轮请求失败（401 / 500 / 网络） |
| ③ | `_host_only` 用正则抠 `://` 之后那一段——那是 **authority**（`user:pass@host:port`）。`https://alice:rosebud99@example.com/page` 于是把 `alice:rosebud99@example.com` 原样播报出去，还随回答写进会话文件 | 按 `urllib.parse.urlsplit(...).hostname` 取主机名；含 userinfo 的候选**整段留空**（连主机名都不显示）；绝对 Windows 路径、纯路径、解析失败一律留空 | `web_fetch` / `web_search` 的 `start` 事件——它在网络执行**之前**发出，网络接受与否都不影响泄露 |
| ④ | 参数契约失败按 `tool_error` 呈现，`_note_failure` 一律「工具报错」。用户按「恢复」按多少次都不会好——这类失败只能取消后重建 | `_args_contract_problem` 返回 `(原因码, 人话原因)`，原因码随 `ActionReport.detail` 进 `_note_failure(reason=…)`；`TOOL_CONTRACT_TEXT` 给 `tool_args_mismatch` / `tool_args_type` 两档带动作的文案 | 定时任务执行期 `occurrence_end` → `service._from_action` → `_note_failure`（`pet/scheduler/service.py:668`） |
| ⑤ | 禁播片段只有一档，拆开的片段要 ≥ `GUARD_FRAGMENT_MIN`（4 字）才算命中。人物姓名通常 2–3 个字（「李明」「王芳」）⇒ **真名永远放行**，进播报并落盘 | 新增 `guard_strict` / `_leaks_guard(strict=True)`：任何非空片段都算命中。场景卡仍走 4 字阈值（「桌子」这类通用名词误杀代价高）。哪档给哪些字段由可信端显式指定 | `ChatWindow._send` → `config.agent_status_guard_strict`（`pet/chat/widgets.py:2738`）→ `providers._tool_rounds` → `validate_public_status(guard_strict=…)` |
| ⑥a | 验收替身 `_AcceptanceConfig.chat_settings` **自己写了一份解析**（`ChatSettings.from_dict(self.data)`，喂的是整份 data），真 `Config.chat_settings()` 读 `data["chat"]`。属性名一样、同形守卫全绿，但 `data["chat"]["web_search"]["enabled"]=True` 在替身里永远读成「联网关闭」 ⇒ 验收里「联网工具没挂上」这类缺陷**看不见** | 读口绑定真实实现（`get = Config.get`、`chat_settings = Config.chat_settings`），替身只提供存储与身份；新增**行为**守卫 `config_double_reader_divergence`：同一份 data 喂两边，逐读口比结果 | `scripts/agent_acceptance_scenarios.py` 的替身被 `--layer offline` 每个场景使用 |
| ⑥b | `_is_reserved_device_name` 只 `upper()` 比对，没做归一。上标 `COM¹` / `LPT²`（`¹²³` 是 Unicode `No` 类）与全角 `ＣＯＮ` 都过得了 `_safe_component`（禁字符类别是 `Cc/Cf/Cs/Co/Cn`），但 Windows 同样按设备名处理 ⇒ `character="COM¹"` 创建成功、记忆目录落到设备名行为上，任务到点永远写不进记忆 | 先 `unicodedata.normalize("NFKC", …)` 再比对，兼容形式（上标 / 全角）一起覆盖 | 任务创建期 `valid_character_id` / `build_task` → `REJECT_SCHEMA_INVALID` |

**红线 / 不变量**（本轮不允许被破坏）：

- 类型校验只拒**类型不符**：正常字符串、显式空串、以及 schema 没声明类型的键一律放行。
- 凭据闸方向永远是「整段丢弃」，不做局部涂抹——错误正文里的前缀/后缀本身就是指纹；
  但**失败事实必须照旧播报**，不许为了安全把失败吞成什么都没发生。
- 人物卡走严格档、场景卡走宽松档，**两档同时生效**（任一命中即拒），不是新的取代旧的。
- 验收替身只允许读口与真货**同源**，不允许「同名但自己再实现一遍」。
- 不改调度器内核、不改 `fs_*` 事务面、不动 `legacy_widgets.py`。

## 二、修改文件说明

增删行数取自 `git diff --numstat 1b4aba18..db122811`；本表 13 个文件合计
**+696 / −52**，无新增、无删除文件。

### 实现（6，+225 / −43）

| 文件 | 增删 | 改了什么 + 为什么 |
|---|---|---|
| `pet/scheduler/runtime.py` | +70 / −10 | 新增 `_SCHEMA_TYPE_CHECKS`（7 种 schema 类型 → 判定函数，`bool` 不算 `integer`）、`_declared_types`（`type` 支持单值或联合数组）、`_type_problem`（逐键核类型，认不出的 schema 类型不判）；`_args_contract_problem` 返回值从 `str` 改成 `(原因码, 原因)`，runner 里直接拿 `problem` 当原因码返回。**为什么**：键集合校验挡不住 `content:null`——键都在、值类型错、工具把它折成空串。 |
| `pet/scheduler/service.py` | +19 / −3 | 新增 `TOOL_CONTRACT_TEXT`（两档带动作的文案）；`_note_failure` 增 `reason` 关键字参数，仅在 `code == "tool_error"` 且 `reason` 命中时替换 `detail`；`_from_action` 把 `ActionReport.detail` 作为 `reason` 传下去。**为什么**：契约失败是可自愈的，只说「工具报错」会让用户反复点「恢复」。 |
| `pet/scheduler/model.py` | +12 / −4 | `_is_reserved_device_name` 比对前加 `unicodedata.normalize("NFKC", …)`；三处注释补上标/全角写法。**为什么**：`¹²³` 是 `No` 类，落在禁字符类别表外，`COM¹` 因此能建目录。 |
| `pet/chat/agent_progress.py` | +91 / −20 | 新增 `CREDENTIAL_ERROR_SUMMARY` 与 `safe_error_text`；`_host_only` 从正则抠 authority 改成 `urlsplit().hostname`，并挡住盘符路径 / 纯路径 / userinfo / 解析失败；`validate_public_status` 增 `guard_strict` 参数，`_leaks_guard` 增 `strict` 开关；`REASON_TEXT` 增 `tool_args_type`；模块 docstring 的隐私口径同步。**为什么**：见第一节 ②③⑤。 |
| `pet/chat/providers.py` | +28 / −6 | 四个外部错误正文落点全过 `safe_error_text`（`:126` SSE 流内 error、`:372` 200 响应里的 error 体、`:421` planner 首轮异常串、`:475`/`:477` 的 `_safe_error_detail`）；`_tool_rounds` 读 `config.agent_status_guard_strict` 并传给 `validate_public_status`。**为什么**：status 行进 activity 落盘且不经 `ProgressNarrator`，闸只能放在这里。 |
| `pet/chat/widgets.py` | +5 / −0 | `ChatWindow._send` 在装配 `config.agent` 的同一处把 `roleplay_cast` 写进 `config.agent_status_guard_strict`。**为什么**：`AgentRuntime` 是 frozen 且只管一档 guard，严格档需要一个每回合的装配口。 |

### 脚本（1，+15 / −7）

`scripts/agent_acceptance_scenarios.py` +15 / −7：`_AcceptanceConfig.chat_settings` 从
「自己写一份 `ChatSettings.from_dict(self.data)`」改成绑定 `Config.chat_settings`；`set`
补文档说明它只给用例造数据。**为什么**：同名异义的读口让验收替身把
`data["chat"]["web_search"]["enabled"]=True` 读成「联网关闭」。

### 测试（6，+456 / −2）

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/scheduler_harness.py` | +59 / −0 | `config_double_reader_divergence` + `_config_value`：同一份 data 喂替身与真 `Config`，逐读口比返回值（4 种状态） |
| `tests/test_chat_agent_progress.py` | +176 / −2 | 6 条：URL userinfo（10 组）、姓名严格档（单元）、姓名严格档（真 provider + 假端点）、modern 窗接线（真 `send_message`）、错误正文不进 activity、`_safe_error_detail` |
| `tests/test_scheduler_runtime.py` | +122 / −0 | 4 条：`null` 类型错、5 组类型错、7 类 schema 类型覆盖（替身规格）、合法字符串反证 |
| `tests/test_scheduler_service.py` | +57 / −0 | 2 条：契约失败文案带动作、其它失败文案不被顺手改掉 |
| `tests/test_agent_acceptance_runner.py` | +22 / −0 | 1 条：替身与真 `Config` 逐读口比结果 + 开关两态直钉 |
| `tests/test_scheduler_model.py` | +20 / −0 | 1 条：上标/全角设备名（9 个非法值 + 6 个不许误判） |

`git diff 1b4aba18..db122811 -- tests/ | grep -c '^+def test_'` = **14**。

### 文档（1，本报告）

`docs/PR-REPORT-SCHEDULER-ARGS-GUARD-2026-10-24.md`（本文件，新增），并在
`docs/INDEX.md` 的「PR 报告存档」登记一行。

### 未改动（故意）

- `pet/scheduler/engine.py` 的 `apply_end`、`model.clean_runtime` 的白名单：要让原因码进
  时间线面板行必须动它们（见第六节第 1 条），本轮只做到气泡 + 审计。
- `pet/chat/legacy_widgets.py:1315`：classic 聊天窗的播报**一个 guard 都不传**，那是另一条
  接线（见第六节第 2 条）。
- `pet/chat/agent_write.py`、`fs_*` 事务面：本轮一个字没碰。
- `pet/scheduler/model._validate_action`：创建期仍允许 `None`（见第六节第 4 条）。

## 三、实现要点与取舍

### ① 为什么类型校验必须和执行期契约校验同一个口子

键集合校验已经挂在 `make_tool_runner` 的 runner 上了——那是**唯一**的执行口。类型校验
放进同一个函数，就不存在「某个调用点忘了核类型」的形态。反过来说，创建期（`build_task`）
的校验解决不了这个问题：从磁盘加载的旧任务根本不重新过 `build_task`。所以类型契约只能
在执行前拦，且必须与已有的键集合校验同源。

`_SCHEMA_TYPE_CHECKS` **只认这 7 种**，schema 声明了别的（枚举数组、`anyOf`）就不判类型。
不猜是这个项目的既有口径：`ToolSpec.parameters` 是真实的 JSON Schema 子集，碰到认不出的
形状硬猜类型只会把合法调用拒掉。

`bool` 单独判、且 `integer` 排除 `bool`：Python 里 `True == 1` 会让 `{"flag": 1}` 被
`boolean` 收下，也会让 `{"count": True}` 被 `integer` 收下——两种都不是用户确认过的值。

### ② 为什么闸放在 `agent_progress.safe_error_text` 而不是 provider 里各写一份

错误正文有四个不同的来源（SSE 流内 error 事件、200 响应里的 error 体、HTTP 错误体、
planner 首轮异常串），但它们的**去向是同一个**：`StreamEvent('status')` → 气泡 activity
→ 落盘。闸放在这个共同的下游函数上，四个调用点各自一行，将来加第五个来源也只多一行。
检测器复用 `_credential_kind`——与记忆闸、与播报闸同一个表，一处新增形态三处同时生效。

整段替换而不是局部涂抹：错误正文里凭据的**前缀**（`sk-proj-`）本身就是指纹，把值抹掉留下
前缀等于告诉看日志的人"这里原本有个 key"。而「服务端返回了疑似凭据，已隐去」这句话已经
足够让用户判断下一步。

### ③ 为什么 userinfo 要整段留空而不是只隐藏密码

`https://alice:rosebud99@example.com/p` 里 `alice` 是用户名——它本身常常就是账号标识，
跟密码一起出现时更没有单独播报的价值。而且 `start` 事件在**网络执行之前**发出，
用户看到的这一行跟请求成不成功无关：请求根本没发出去，泄露也已经发生。

保留主机名会带来「至少知道去了哪」的信息量，但那位 URL 里的主机名通常是**对方指定的**
内部入口，播报价值低于暴露账号的风险。所以选择保守方向：含 userinfo 就整段不说。

同时顺手修掉两个形态：绝对 Windows 路径（`C:\Users\…`）抠"第一段"会得到一个假主机名
`c:`；非法 IPv6 字面量 `urlsplit` 会抛 `ValueError`，不能让它冒到播报里。

### ④ 为什么文案要区分「可自愈」的失败

`tool_error` 这一个码涵盖了所有工具失败，而「参数定义过时了」与「网络断了」的处置方式
**相反**：前者重试一万次都不会好，只能取消后重建任务；后者恰恰应该重试。原先两者共用
「工具报错」，用户按「恢复」按多少次都不会好，也看不出该做什么。

所以文案不是「写得更详细」，而是**给动作**：`TOOL_CONTRACT_TEXT` 只覆盖
`tool_args_mismatch` 与 `tool_args_type` 这两个码，文案里带「请取消后重新创建」；其余
`tool_error` 保持原文案不动（`test_s16_other_tool_failures_keep_the_plain_text` 就是
守这条边界——反证与正证同等重要）。

原因码的传递路径要特别说明：`_args_contract_problem` 的**第一项**现在就是原因码，runner
把它原样当 `code` 返回，于是审计里 `occurrence_end` 的 `code` 仍是 `tool_error`
（对用户/统计口径不变），而 `ActionReport.detail` 带着具体原因码一路到 `_note_failure`。
这样加文案不需要给结局码集合加新成员——结局码是封闭集合，动它要连带面板、统计与 state
schema，代价远大于收益。

### ⑤ 为什么要新开一档而不是把阈值改成 2

把 `GUARD_FRAGMENT_MIN` 从 4 降到 2，场景卡里「桌子」「窗边」这类词会把正常播报全杀掉。
两类卡片的**敏感度本来就不同**：场景卡是通用名词的组合，人物卡是真名。所以是两条规矩、
两个参数、由可信端显式指定——不让 `validate_public_status` 去猜哪个字段是姓名。

`AgentRuntime` 是 frozen dataclass，且它只管一档 `status_guard`。所以严格档走 config 上
一个每回合装配的字段（`config.agent_status_guard_strict`），由 `ChatWindow._send` 在装配
`config.agent` 的同一处写入。provider 只读，不猜。

### ⑥a 为什么要有「行为层」的同形守卫

`config_double_extra_attributes` 守的是「替身不许比真货**多出属性**」。这条缺陷形态在它
之外：属性名一模一样，方法**语义**不同。所以新增的 `config_double_reader_divergence` 拿
同一份 data 喂两边、逐读口比返回值——判据是行为，不是形状。

这也是同一个坑的第二次：那份报告的 ① 记的是「真 `Config` 没有 `web_search`，替身有」，
这次是「真 `Config.chat_settings` 读 `data["chat"]`，替身读整份 `data`」。两次都属于
「替身比真货好用」，所以这次的修法不是补一个读口，而是**把读口直接绑到真实现上**：
替身只留存储（`data`）与身份，读逻辑一律 `Config.xxx`。

## 四、性能分析

**方法（可复现）**：两个临时脚本，`python -u /tmp/bench_args.py` 与
`python -u /tmp/b3.py` + `/tmp/b4.py`（前者测纯函数，后两者用真 provider 打本地假端点
数调用次数）。计时统一 `time.perf_counter()` 包住 N 次调用、跑 5 轮取中位，每档先做
一次预热调用。环境：Windows（本机）、CPython 3.13、纯 CPU 计时，**机器空闲时单跑**
（无其它 pytest 并行）。

### 参数契约校验（①④）

真注册表（8 个工具：`fs_read`/`fs_list`/`fs_write`/`fs_edit`/`fs_undo`/`fs_move`/
`memory_remember`/`memory_forget`），参数用 `fs_write` 的合法值
`{"path":"notes.txt","content":"正文"}`：

| 项 | 中位 | 口径 |
|---|---|---|
| 新 `_args_contract_problem`（含类型核，契约成立） | **3.438 µs** | 5 轮 × 200 000 次 |
| 修前键集合口径（等价重建，用于对照） | **1.442 µs** | 同上 |
| **类型校验增量** | **+1.995 µs** | |
| 新 `_args_contract_problem`（类型错，要拼原因串） | **4.372 µs** | 5 轮 × 2 000 次 |
| 一次 1 KB `fs_write`（`registry.run`，含真落盘） | 10 148.8 µs | 5 轮 × 200 次 |
| 增量占一次 1 KB 写入 | **0.0197 %** | 分母含磁盘 I/O，只作量级参照 |

对照实现量出 1.442 µs，与上一批报告的 1.381 µs 同档（机器状态不同），可以互相印证
「键集合口径本来就是 1.4 µs 量级」。类型核多花约 2 µs：一次工具执行只核一次，
相对一次工具调用的固定成本可以忽略。

### 错误正文凭据闸（②）

| 项 | 中位 | 口径 |
|---|---|---|
| `safe_error_text` 普通正文（无凭据，原样返回） | **9.852 µs** | 5 轮 × 20 000 次 |
| `safe_error_text` 命中凭据（整段替换 + 一条 warning） | **20.627 µs** | 同上 |
| `safe_error_text` 4 KB 正文（无凭据） | **931.656 µs** | 5 轮 × 200 次，≈ 0.23 µs/字 |

**这个函数只在错误路径上跑，成功路径一次都不调。** 实测（真 provider + 本地假端点）：

| 场景 | `safe_error_text` 调用次数 |
|---|---|
| 一轮完全成功（1 次工具 + 最终回答，产出 4 条 status 行） | **0** |
| 一次 HTTP 500 且错误体回显密钥（→ 降级直答，2 条 status 行） | **2**（`_safe_error_detail` 1 次 + `_tool_rounds` 的 status 行 1 次） |

那次 500 的 status 行实测内容：

```
工具调用不可用（HTTP 500: 请求失败（服务端返回了疑似凭据，已隐去）），将直接回答
```

密钥片段（`sk-proj`、`AAAAAAAA…`）不出现在任何一行里，而「不可用」这个失败事实仍然在。

### 结论（逐条回答）

**① 稳态开销有没有变化、变了多少。** 成功路径**零**变化：`safe_error_text` 在成功轮里
被调用 0 次（实测，见上表）；类型校验只在一次工具执行前跑一次，+1.995 µs（1.442 → 3.438 µs）。
换句话说，除「工具即将执行」这个本来就是毫秒级的时刻之外，稳态没有任何新增工作。

**② 新增路径的绝对成本与触发频率。**

| 新增路径 | 绝对成本 | 触发频率 |
|---|---|---|
| 类型校验（契约成立） | +1.995 µs / 次 | 每次定时任务工具执行一次 |
| 类型校验（被判错，要拼原因串） | 4.372 µs / 次 | 同一条失败任务每次执行一次 |
| `safe_error_text`（普通正文，无凭据） | 9.852 µs / 次 | **仅错误路径**；成功轮 0 次 |
| `safe_error_text`（命中凭据） | 20.627 µs / 次（含一条 warning 日志） | 仅错误路径且正文含凭据时 |
| `safe_error_text`（4 KB 正文） | 931.656 µs / 次（≈0.23 µs/字） | 仅错误路径；错误体通常几十到几百字 |
| `_host_only` 改 `urlsplit` | 未单独计时；一次 `web_fetch`/`web_search` 播报一次，`urlsplit` 是 C 实现 | 每次联网工具调用的 start/result 事件 |
| 姓名严格档 | `_leaks_guard` 多走一遍 casefold + `in`，字符串是 2–3 字姓名，量级与场景卡那一档相同 | 每个 planner 回合一次（本来就在跑的那一回合，新增 LLM 调用 = 0） |

一次 500 错误的完整成本是 **2 次 `safe_error_text`**（约 20 µs 量级），相对一次失败的
网络往返（几十到几千毫秒）可以忽略。

**③ 有没有引入新的系统调用 / 网络 / 磁盘 / 线程。** **都没有。** 四个新增函数全是纯
字符串/字典运算：`_type_problem` 只遍历 `args` 的键与 `properties`；`safe_error_text`
只做 `str.split/join` + 正则扫描（复用 `_credential_kind`）；`_host_only` 用标准库
`urllib.parse.urlsplit`（不发起任何请求）；严格档只多传一个 tuple。没有新增线程、
没有新增文件读写、没有新增网络调用。唯一的副作用是 `safe_error_text` 命中时打一条
`log.warning`（只含模式名，不含值）。

**④ 内存与缓存有没有增长。** 新增的常量是小表：`_SCHEMA_TYPE_CHECKS` 7 项、
`TOOL_CONTRACT_TEXT` 2 项、`CREDENTIAL_ERROR_SUMMARY` 1 个字符串；都是模块级不可变
对象，进程生命周期内固定。**没有新增缓存**——类型校验每次现算（不缓存 schema 解析
结果），`safe_error_text` 无状态。`config.agent_status_guard_strict` 是每回合覆写的
单元素 tuple，不留历史。既有的 `_WRITE_LOCKS` 无界增长问题本轮未碰（见第六节第 3 条）。

## 五、实机运行记录

**老实说：本轮没有任何一项在真机交互里验过。** 逐条列出边界：

- **真联网搜索一次请求都没发过。** 所有 provider 证据来自本地 `http.server` 假端点
  （`tests/test_chat_agent_progress.py` 的 `_FakeEndpoint`），错误体是自造 JSON。
  真实厂商的错误体字段名不止 `error.message`（例如 `{"error":{"type":…,"code":…}}`、
  OpenAI 以外的兼容端各有形态），本轮**只覆盖了 `error.message` 这一种**。
- **无 GUI 截图，没有人工在真窗口里看过播报行。** 现代聊天窗的接线只有
  `test_the_modern_chat_window_hands_the_cast_in_as_a_strict_guard` 一条证据——它在
  offscreen 下跑真 `QApplication` + 真 `ChatWindow` + 真 `send_message()`，并 monkeypatch
  了 `service.send` 去截 `cfg`，所以它证明的是**参数传到了**，不是**界面上看起来对**。
- **没有实机对话样本能回答「真实模型会不会把人物姓名写进 `public_status`」。** 严格档
  的存在意义是"万一写了要拦住"，本轮只证明了「写了就拦得住」。
- **`--layer offline` 验收**（跑在预合并后的 `fix/45-fix3-write` 树上）：
  - 不带 `--slow`：门禁 `warn`、完成率 100.0%、错误成功 0（A-EXEC-03 `not_run`，结构性）；
  - 带 `--slow`：门禁 **`pass`**、完成率 100.0%、错误成功 0（16/16）。
  - 这条只证明**原有用例没被这两支打破**，它不证明新行为在实机上对。
- **跨平台全未验**（macOS / Linux）：`urlsplit` 行为一致，但 Windows 路径判据（`_host_only`
  里挡盘符那一段、NFKC 那一段）与设备名语义只在 Windows 有意义。

## 六、如实登记（未验 / 已知局限）

1. **args 契约错误只到气泡 + 审计，时间线面板行仍是「上次：失败（工具报错）」。**
   原因码要进面板得动 `pet/scheduler/engine.py` 的 `apply_end` 与 state schema
   （`model.clean_runtime` 按白名单裁剪，`detail` 目前不在白名单里）。这条 **`db122811`
   自己已登记为未修**，本轮未处理。
2. **`pet/chat/legacy_widgets.py:1315` 完全不传 `status_guard`。** classic 聊天窗的播报
   没有任何禁播片段——连场景卡都不传，更不用说本轮新增的严格档。本轮只接了 modern 窗，
   接线另一条。
3. **`_WRITE_LOCKS` 按路径不清理**，长期无界增长（每个访问过的不同路径一个 `RLock`）。
   属 `fs_*` 事务面，本轮未碰。
4. **创建期仍允许 `None` 参数**（`model._validate_action`）。本轮只加了执行期类型契约：
   任务仍能创建成功，到点给可自愈文案（「参数类型与工具契约对不上…请取消后重新创建」）。
   创建期就拒是另一条会改变现有创建语义的小改动。
5. **`_safe_error_detail` 在截断到 300 字之前做凭据扫描**，扫描成本与正文长度成正比
   （实测 4 KB ≈ 932 µs）。HTTP 错误体通常只有几十到几百字，但一个返回大 HTML 错误页的
   代理会让这条错误路径慢 1 ms 量级。一次性、不循环，可接受；要收紧就加一个前置长度上限。
6. **类型校验只覆盖 7 种 schema 类型。** 调度器现有工具的参数**全是 `string`**，所以
   `integer`/`number`/`boolean`/`array`/`object`/`null` 只有替身证据
   （`test_the_type_gate_covers_every_schema_type_it_declares` 用只带 schema 的假规格
   直接钉住），没有一条走真工具的实现路径。将来挂上带整数/布尔参数的工具时，这条替身
   用例是唯一的回归网。
7. **类型错的原因串只含键名与应有类型，不含值**——值本身可能就是凭据（`content` 里放一段
   key 的形态并非不可能）。这个取舍让原因串的可用性略降（用户看不到自己填了什么），
   但它是会进日志与气泡的字符串。
8. **`safe_error_text` 只覆盖 provider 侧的外部错误正文。** 工具层抛出的异常文本
   （`tool_exception` → `REASON_TEXT`）走的是另一条路，本轮未过闸——那条路的正文来自
   本仓代码，不是服务端回显；但如果某个工具把用户参数拼进异常串，那里是新的漏口。

## 七、测试与验证

本报告的数字跑在**预合并后的 `fix/45-fix3-write` 树**（`8e975ca8`，即 write 面与本支
已合并的形状），因为这两支在同一批里进 main，单独验本支覆盖不到交叉。

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `ruff check pet/ tests/ tools/ scripts/` | `All checks passed!` |
| 空白/冲突残留 | `git diff --check` | 无输出 |
| 聚焦（17 文件） | 见下 §八 | **846 passed, 1 skipped in 45.89s** |
| 受影响时序族满载 3 遍 | `pytest -q tests/test_agent_write.py` ×3 | **90 passed** / **90 passed** / **90 passed**（10.68s / 10.56s / 11.04s） |
| 并发用例专项 3 遍 | `pytest -q tests/test_chat_agent_progress.py -k modern_chat_window_hands_the_cast` ×3 | **1 passed** / **1 passed** / **1 passed** |
| 离线验收（不带 `--slow`） | `python scripts/agent_acceptance.py --layer offline` | 门禁 **`warn`**、完成率 100.0%、错误成功 0（A-EXEC-03 `not_run`，结构性） |
| 离线验收（带 `--slow`） | `python scripts/agent_acceptance.py --layer offline --slow` | 门禁 **`pass`**、完成率 100.0%、错误成功 0（16/16） |
| 全量 | `python -m pytest -q` | **10819 passed, 18 skipped, 0 failed**（2085.65s / 34:45，机器独占单跑）；跑在**并入 main 之后**的合并提交 `87ba406e` 上。基线 `878383a2` 为 10768 passed / 18 skipped ⇒ 净增 51 条：两批新增顶层 `def test_` 42 条 + 其中一条 4 例参数化多出 3 条 + 3 份新 PR 报告带来的 6 条纪律参数化用例 |
| 架构红线 | `tests/test_architecture.py` | 含在聚焦门内，通过 |

**为什么跑在合并后的树**：本支改了 `runtime._args_contract_problem`（执行前校验），
write 支把 `_stage_copy` 搬进了锁内——两者在同一条 `fs_write`/`fs_move` 执行路径上会面。
只验一面的「各自绿」不能排除组合问题，所以这份报告的门跑在两边合一之后的树上，
并发用例连跑 3 遍确认不是偶发绿。

**断言有效性**：新用例都带反证——`test_the_type_gate_does_not_eat_legitimate_string_values`
（合法字符串不许被拒）、`test_s16_other_tool_failures_keep_the_plain_text`（其它失败文案
不许被顺手改掉）、`test_character_names_are_guarded_without_the_length_threshold`
（人物姓名在宽松档**必须**放行——那就是缺陷形态本身）、
`test_roleplay_cast_reaches_the_provider_as_a_strict_guard` 与
`test_modern_chat_window...` 里各有一条场景名词不误杀的分支。没有一条是「只要跑过就算过」。

## 八、复跑命令

```bash
cd /d/dsh-pet-wt-fix3-write

# 聚焦门（实测：846 passed, 1 skipped in 45.89s）
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py \
  tests/test_agent_acceptance_runner.py tests/test_architecture.py \
  tests/test_memory_v2c_semantic.py tests/test_memory_v2d_quality.py \
  tests/test_chat_agent_progress.py tests/test_chat_service.py \
  tests/test_scheduler_runtime.py tests/test_scheduler_model.py \
  tests/test_scheduler_service.py tests/test_scheduler_tools.py \
  tests/test_scheduler_engine.py tests/test_scheduler_timeline.py \
  tests/test_ci_workflows.py tests/test_pr_report_discipline.py


ruff check pet/ tests/ tools/ scripts/     # All checks passed!
git diff --check                            # 无输出

# 验收：不带 --slow 会因 A-EXEC-03 not_run 停在 warn（结构性）
python scripts/agent_acceptance.py --layer offline
python scripts/agent_acceptance.py --layer offline --slow   # 门禁：pass
```
