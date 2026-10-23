# 聊天工具入参契约的共同入口、经典窗禁播守卫、后续轮失败可见、播报主机名验证、面板持久化原因（2026-10-24）

> **基线**：`712a8ef1`（`fix/45-fix4-bcast` HEAD，第四轮复审确认五处边界分支缺陷）
> **分支**：`fix/45-fix4-bcast`　**日期**：2026-10-24
> **范围**：12 个文件（实现 7 / 测试 5），另加本文档与 `docs/INDEX.md` 的一行登记
> **关联**：上一批 [`参数类型契约、错误正文凭据闸、URL 主机名、人物卡播报守卫、验收替身读口`](PR-REPORT-SCHEDULER-ARGS-GUARD-2026-10-24.md)。
> 那份报告的「如实登记」里点名的三条缺口正是本文 ①④⑤：**args 契约只到气泡、
> 面板行仍是「上次：失败（工具报错）」**、**`legacy_widgets.py:1315` 完全不传
> `status_guard`**、**`_host_only` 只解析不验证**。本文另修两条同族的执行期缺陷（②③）。
> **不动 `pet/chat/agent_write.py`**（另一路在改）：本轮所有改动都在它的上游/下游。

## 一、核心特性

五项都是第四轮复审确认的**边界分支**缺陷：主路径已经有守卫，但另一条分支没被覆盖。
不是新功能，也不是防御性猜测——每一项都有改前的可复现触发路径。

| # | 改前什么行为 | 改后什么行为 | 触发路径 |
|---|---|---|---|
| ① | 上一轮的执行前参数契约只加在调度器的 `make_tool_runner` 里。聊天侧 `providers._tool_rounds` 直接调 `registry.run_stream`，**不经过**那个 runner ⇒ 模型给 `fs_write` 传 `content: null` 时 `agent_write._text_arg` 把 `None` 折成 `""`：备份旧文件 → **覆写为空 → 报成功** | 契约验到**两条路的共同入口** `ToolRegistry.run_stream`（`agent_tools.py:591`）：值的类型不对（`None` 而 schema 没声明 `null`）→ 拒，原因码 `tool_args_type`；连"正在写"的 start 播报都不发（文件一个字节没动，那句话是假的）。显式 `content: ""` 仍然合法（那是写空文件这个确认过的意图） | 聊天注册表（`providers.py:449` → `run_stream`）与调度器（`runtime.py:235` → `run` → `run_stream`）**两个入口** |
| ② | 经典聊天窗 `legacy_widgets._begin_generation` 既不传 `status_guard` 也不设 `agent_status_guard_strict`，默认空 guard ⇒ 经典窗启用工具后，播报复述人物姓名**一路放行**（现代窗已修） | 经典窗按现代窗同一做法补两档：场景卡走宽松（`status_guard=(scene, cast)`）、人物卡走严格（`config.agent_status_guard_strict=(cast,)`），两档只在本轮启用扮演时才给 | 真入口 `pet/app.open_legacy_chat` → `LegacyChatWindow.send_message` → `_begin_generation`（`legacy_widgets.py:1315`） |
| ③ | planner 工具循环里**第二轮及之后**的 `ProviderError` 直接 `break`：第一轮工具成功、第二轮挂掉，界面上与"一切正常"没有区别 | 后续轮失败也产生一条可见事实：「第 N 轮工具调用失败（安全摘要），改用已有资料回答」。错误正文同样过 `safe_error_text`（这一行会随回答落盘） | `providers._tool_rounds` 的 `except ProviderError`（`providers.py:428`） |
| ④ | `_host_only` 只解析不验证：`urlsplit` **不把反斜杠当路径分隔符**，`https://example.com\private-note` 的 hostname 里带着 `\private-note` 被播报出去（`start` 事件在**执行前**发出，且随回答落盘）；`javascript:` / `file:` / `ftp:` 也没有统一拒绝 | 只输出**验证过的 HTTP(S) 主机名**：显式 scheme 必须是 http/https、主机名必须匹配保守字符集、端口只能是数字、解析失败一律留空。宁可退化成空也不冒险显示 | `web_fetch` / `web_search` 的 `target_of` → `_host_only`（`agent_progress.py:355`） |
| ⑤ | 契约错误的原因码只活在 `ActionReport.detail` → 失败气泡；用户错过气泡或重启应用后，面板固定输出「上次：失败（工具报错）」，**自动暂停提示还劝「点此恢复」**（恢复没有用，参数定义没变） | 原因码持久化进 `runtime["last_end"]["detail"]`（`engine.apply_end`），`clean_runtime` 白名单收下它（旧 state 缺字段 → 空串，不炸）；面板对 `tool_args_mismatch` / `tool_args_type` 说「参数定义过时，请取消后重新创建」，自动暂停的 `fail_streak` 文案不再劝「恢复」 | 定时任务执行期 `occurrence_end` → `_record_end` → `apply_end`；面板读 `service.snapshot()`（`service.py:1361` / `:1398`） |

**红线 / 不变量**（本轮不允许被破坏）：

- **显式空串 vs `null` 必须分开**：`content: ""` 是合法的写空文件；`content: null` 是类型错误。
- 契约被拒的调用**一个字节都不许动**（连 start 播报都不发），并且**模型可见 ⟺ 已记录**（审计照写一行）。
- 非 `None` 的类型不符**不**在注册表层硬拦：屏幕工具明确接受 `region` 的 JSON 字符串写法、`_text_arg` 对非文本非 `None` 自己报 `fs_invalid_argument`，全局硬拦会把这两种合法形态一起打死。
- 播报方向永远是「宁可少显示」：验证不了就空串，不做局部涂抹。
- 失败**事实**必须可见：不许为了安全把失败吞成什么都没发生（②③⑤ 同一条纪律）。
- 不改 `pet/chat/agent_write.py`、不改既有的具体原因码（`fs_no_path` 等）。

## 二、修改文件说明

增删行数取自 `git diff --numstat`（相对 `712a8ef1`），12 个文件合计 **+655 / −11**（实现 **+242 / −11**，测试 **+413 / −0**），
无新增、无删除文件。

### 实现（7，+242 / −11）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/agent_tools.py` | +116 / −3 | 新增 `args_contract_problem(tool, args, *, require_keys)`（`:276`）、`ToolSpec.args_problem`（`:246`）、`_SCHEMA_TYPE_CHECKS` / `_declared_types`；`ToolRegistry.__init__` 增 `require_args_keys`（默认 False），`run_stream` 在**一切之前**（含红线求值、含 start 播报）核契约，被拒时写审计 + 只发 `fail` 终态 + `ToolOutcome`（`:591`-`:600`）；`build_registry` 打开 `require_args_keys=True`（`:1250`）。**为什么**：聊天与调度器都经过 `run_stream`，类型契约挂这里才两条路同时受约束；缺键契约只给聊天派发装配点打开——调度器有自己的 `runtime._args_contract_problem`（键集合 + 类型，给出更具体的原因码），通用 `agent_registry` 打开它会把 `fs_move` 自己更具体的 `fs_no_path` 换成泛化契约码。 |
| `pet/chat/agent_progress.py` | +58 / −4 | 新增 `_HOST_TEXT_RE`（保守主机名字符集）、`_SCHEME_RE`（认出没有 `//` 的伪协议）、`_IPV6_TEXT_CHARS`、`_host_of(netloc)`（authority → 验证过的主机名：IPv6 方括号形态、端口必须数字、不许空标签/悬空点）；`_host_only` 增三道验证（显式 scheme 必须 http/https；netloc 走 `_host_of`；解析失败留空）并重写 docstring。**为什么**：`urlsplit().hostname` 只解析不验证，反斜杠与伪协议都能漏进播报。 |
| `pet/chat/providers.py` | +8 / −1 | `_tool_rounds` 的 `ProviderError` 分支拆成「首轮 → 不可用，直接回答」与「后续轮 → 第 N 轮失败（安全摘要），改用已有资料回答」两支（`:424`-`:431`）。**为什么**：旧实现为后续轮直接 `break`，失败被静默吞掉。 |
| `pet/chat/legacy_widgets.py` | +12 / −1 | `_begin_generation` 按现代窗同一做法算出 `roleplay_on/scene/cast`，`build_agent_runtime(status_guard=(scene, cast))` 并设 `config.agent_status_guard_strict=(cast,)`（`:1315`-`:1328`）；`build_messages` 的入参逐字不变。**为什么**：经典窗口的播报守卫一直是空的。 |
| `pet/scheduler/engine.py` | +10 / −0 | `apply_end` 增 `detail: str = ""` 并写进 `runtime["last_end"]["detail"]`（`:448`、`:157`）。**为什么**：`tool_error` 一个码压不住「参数契约」这类可自愈失败，气泡错过/重启之后面板就只剩泛化文案。 |
| `pet/scheduler/model.py` | +9 / −0 | `RUNTIME_DETAIL_CHARS = 64`（`:101`）；`clean_runtime` 的 `last_end` 白名单收 `detail`，非字符串值清洗成空串（`:682`）。**为什么**：state schema 必须向后兼容——旧 state 没有这个键，读侧补空串。 |
| `pet/scheduler/service.py` | +29 / −2 | `_record_end` 把 `detail` 传给 `apply_end`（`:644`）；新增 `_contract_detail_text`（`:1350`）；`_human_end` 对 `code == "tool_error"` 且 `detail` 命中契约码时换文案（`:1368`）；`_human_pause` 增 `last_end` 参数，`fail_streak` + 契约码时不再劝「点此恢复」（`:1398`）；`snapshot` 把 `last_end` 传下去（`:329`）。**为什么**：面板是用户错过气泡之后唯一的入口。 |

### 测试（5，+413 / −0）

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_agent_tools.py` | +104 | ①注册表入口拒 `content: null`（**文件原样**）而 `content: ""` 写空文件；缺 `required` 键在**聊天派发装配点**被拒（并反证直接装配的注册表维持旧语义）；类型核只看 None、联合类型 `["string","null"]` 放行、多余键不拦；被拒的调用**不先发 start 播报**（`phases == ['fail']`）。 |
| `tests/test_chat_agent_progress.py` | +146 | ②真 `LegacyChatWindow.send_message` 抓 `service.send` 的 config，断言两档守卫都对；③第二轮 HTTP 500 → 有「第 2 轮…失败…已有资料」可见行且不含凭据；①聊天注册表这条路（`build_registry`，不经调度器 runner）`content: null` 被拒/文件原样、`content: ""` 写空；④21 种 URL 形态逐条断言（反斜杠 / `javascript:` / `file://` / `ftp://` / 空格 / `%` 编码 / IPv6 方括号 / 正常域名 …）+ 完整播报行不泄露。 |
| `tests/test_scheduler_engine.py` | +34 | ⑤`apply_end` 持久化 `detail`；不传时写空串。 |
| `tests/test_scheduler_model.py` | +32 | ⑤`clean_runtime` 的 `last_end.detail` 读得回、旧 state（无该字段）加载不炸、畸形值清洗成空串。 |
| `tests/test_scheduler_service.py` | +97 | ⑤真服务 + 真 `make_tool_runner` + 真 `fs_write`：面板文本含重建指引、连续 5 次后 `fail_streak` 暂停文案不劝恢复；重启（重新装配服务、从盘读 state）后原因码仍可读；旧 state（删掉 `detail` 键）加载后任务不被误判损坏、文案退回「工具报错」。 |

### 未改动（明确写出）

- `pet/chat/agent_write.py`：本轮**按指令不碰**。`_text_arg` 的 `None → ""` 折行仍在，拦截点放在它的上游（注册表）。
- `pet/chat/widgets.py`：现代窗上一轮已接好，本轮没有任何改动。
- `pet/scheduler/runtime.py`：调度器的键集合 + 类型契约是上一轮的产物，本轮不重写；注册表的类型核与它是**两份实现**（见「三、实现要点」的取舍）。

## 三、实现要点（取舍与备选方案）

**① 为什么把契约放在 `ToolRegistry.run_stream`，而不是工具自身或"再给调度器加一层"**

先确认两条路真的共用这个入口（代码证据）：

- 聊天：`providers._tool_rounds` → `registry.run_stream(str(fn.get('name','')), args)`（`pet/chat/providers.py:449`）。
- 调度器：`runtime.make_tool_runner` 的 runner → `registry.run(name, args)`（`pet/scheduler/runtime.py:235`），而 `ToolRegistry.run` 的实现就是「迭代 `run_stream` 取 `ToolOutcome`」（`pet/chat/agent_tools.py:562`-`:574`）。

所以 `run_stream` 是唯一共同入口，挂这里的守卫两条路同时受约束。备选「改 `agent_write.py` 的 `fs_write`/`fs_edit` 自己校验」被两个理由否掉：文件本轮不许碰；且只覆盖 `fs_*` 一族，`memory_remember` 的 `text: null` 一类仍是同一个洞。

**两个层次的判定，各归各的入口**：

- **类型**（`None` 而 schema 没声明 `null`）→ 注册表（共同入口，两条路）。
- **键集合**（缺 `required`）→ 聊天派发装配点 `build_registry(require_args_keys=True)` + 调度器自己的 `runtime._args_contract_problem`。为什么不一起放进注册表默认开：`fs_move` 的两个必填键缺失时，工具自己报的 `fs_no_path`（「没给源文件路径」）比泛化契约码更具体，而既有用例与其它直接调用 `agent_registry(...)`/`ToolRegistry(...)` 的调用方都依赖那个码；把它换成 `tool_args_mismatch` 是**跨模块的行为改动**，不在本轮授权范围（对应文件另一路在改）。所以本轮的选择是：安全关键的类型契约放在唯一共同入口且默认生效；键集合契约放在**派发装配点**（真正喂模型参数的地方），并保留既有原因码。

**② 经典窗接线为什么直接改 `_begin_generation`**：现代窗的做法是「装配 `config.agent` 的同一处把严格档写进 config」（`widgets.py:2730`-`:2738`），经典窗的装配就一处（`legacy_widgets.py:1315`），逐字对应即可；`build_messages` 的入参保持原样（raw scene/cast），避免顺手改变提示词。

**③ 后续轮失败的文案**用「第 N 轮」（`round_no+1`，1 基）而不是内部轮次号，并显式说「改用已有资料回答」——用户要知道"资料是半截的"，也要知道接下来会发生什么。

**④ 主机名验证的判据（宁可空）**：

1. 先过凭据闸（原样，不截断）→ 命中留空；
2. 绝对 Windows 路径（`[A-Za-z]:[\\/]`）/ 纯路径（`/` 或 `\` 开头）→ 留空；
3. 有 `://` → `urlsplit`，`scheme` 必须 http/https（`ftp`/`file`/`data`/`javascript` 全部留空）；没有 `://` 但形如 `scheme:` 而其冒号后**不是数字** → 视为伪协议，留空（`example.com:8443` 的冒号后是端口数字，照旧当网络位置）；
4. 含 userinfo → 整段留空（连主机名都不显示，沿用上一轮口径）；
5. `parts.netloc` 走 `_host_of`：字符集 `[A-Za-z0-9.\-:\[\]]`（其余一律空：反斜杠、空格、`@`、`/`、`%`、控制字符）；`[v6]` 形态只认 `]` 后接 `:数字`；`host:port` 的端口必须全数字；空主机名、`.x`、`x.` 留空；
6. 解析异常（非法 IPv6 字面量等）→ 留空。

**⑤ state schema 的向后兼容做法**：`last_end` 在 `clean_runtime` 里是**显式白名单重建**（只留 status/code/ts_wall/planned_utc），所以新增字段只要在重建时「缺了就补空串、非字符串就清洗成空串」即可：旧 state 不会缺键报错、不需要写迁移、也不需要动 `STATE_SCHEMA_VERSION`（`version` 未变，因为读侧对旧文件仍然完全兼容；`last_end` 本身早就是可选字段）。为了让"垃圾"进不来，`detail` 过 `model.clean_text(..., limit=64)`（去控制字符 + 压空白 + 截断）。

## 四、性能分析

**方法（可复现）**：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/bench_fix4.py` 与
`.scratch/bench_fix4c.py`（临时基准脚本，不进仓库）。环境：Windows 11 / CPython 3.13.7 /
PySide6 offscreen；`timeit` 每项 n=20 000–30 000。

| 指标 | 实测 | 归属 |
|---|---|---|
| `args_contract_problem`（`fs_write`，`{path, content}` 合法值） | **1.937 µs** | 新增（**每次工具调用一次**，成功路径也跑） |
| `args_contract_problem`（`content: null`，含原因字符串拼装） | **2.916 µs** | 新增（仅违规时） |
| `_host_only` 普通 URL（`https://example.com/a/b?q=1`） | 9.479 µs → **10.862 µs**（+1.382） | 既有（每次 `web_fetch` 一个 start + 一个 result，共 2 次） |
| `_host_only` 反斜杠畸形值 | 10.857 µs → 10.708 µs（−0.149） | 既有 |
| `_host_only` `javascript:` 伪协议 | 10.989 µs → 10.390 µs（−0.599） | 既有 |
| `_host_only` IPv6 带端口 | 9.797 µs → 11.303 µs（+1.506） | 既有 |
| `engine.apply_end`（`detail` 空 → 带值） | 7.736 µs → **7.844 µs**（+0.108） | 既有（每次 occurrence 终态一次） |
| `model.clean_state`（无 `detail` → 带 `detail`） | 1.805 µs → **4.533 µs**（+2.728） | 既有（**只在加载 state 时**，一次启动 ≤50 条任务） |
| 工具循环新增的模型请求 | **0**（后续轮失败只是不再 `break` 静默，不重试、不补请求） | — |
| 新增的可见 status 行 | 成功路径 **0 行**；后续轮失败 **1 行** | — |

**结论**（逐条）：

① **稳态开销**：每次工具调用多一次 schema 核（1.937 µs，2–3 个键）；一次 1 KB `fs_write` 的真实成本在上一轮报告里是毫秒级，占比 <0.2%。播放相关路径（`_host_only`）只在 `web_fetch` 上各 +1.4 µs（两次/调用）。`apply_end` 的 +0.108 µs 落在每个 occurrence 一次，可忽略。
② **新增路径的绝对成本与触发频率**：契约拒绝分支只在违规时走（2.916 µs + 一行审计）；`clean_state` 的 +2.728 µs 在启动加载时对每条任务各一次。
③ **系统调用 / 网络 / 磁盘 / 线程**：**零新增**。拒绝分支不碰文件（这正是它的目的）；`apply_end` 只写内存 dict，落盘由既有的 `save_state` 负责（频次不变）。
④ **内存与缓存**：每个任务运行态多一个 ≤64 字的字符串（50 任务上限 ⇒ 最多 3.2 KB 的 state 增量）；无新增缓存、无新增全局表。

## 五、实机运行记录

**本机真实环境**（Windows 11 / CPython 3.13.7 / PySide6 offscreen），非 CI、非 mock：

1. **改前红**（把 7 个实现文件 `git stash` 掉，只留测试）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_agent_tools.py \
    tests/test_chat_agent_progress.py tests/test_scheduler_engine.py \
    tests/test_scheduler_model.py tests/test_scheduler_service.py -k "…14 个新用例…"
14 failed, 188 deselected in 5.25s
```
   每条红都红在缺陷本身，不是收集错误：`fs_write` 返回 `ok=True` 且文件被清空、
   经典窗 `status_guard == ()`、第二轮失败无任何 status 行（`['正在判断是否需要使用工具…',
   '📁 正在查看目录：desktop', '📁 看完目录 desktop', '已获取资料，正在组织回答…']`）、
   `_host_only('https://example.com\\private-note') == 'example.com\\private-note'`、
   `KeyError: 'detail'`。

2. **改后绿**（同一批用例，恢复实现后）：

```
14 passed, 188 deselected in 5.75s
```

3. **门禁**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_agent_progress.py tests/test_chat_service.py tests/test_chat_subsystem.py \
    tests/test_scheduler_runtime.py tests/test_scheduler_model.py tests/test_scheduler_service.py \
    tests/test_scheduler_engine.py tests/test_scheduler_panel.py tests/test_agent_tools.py \
    tests/test_agent_acceptance_runner.py tests/test_architecture.py
435 passed, 2 skipped in 45.71s

$ ruff check pet/ tests/ scripts/          → All checks passed!
$ git diff --check                          → （无输出）

$ QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline
门禁：warn　完成率：100.0%　错误成功：0        （pass 15 / not_run 1）
   —— not_run 的是 A-EXEC-03（慢场景，未开 --slow 时不选中；报告里注明
      "本轮未选中（--only 过滤或慢场景未开启 --slow）"），A-SCHED-04 在 passed_sids 里

$ QT_QPA_PLATFORM=offscreen python scripts/agent_acceptance.py --layer offline --slow
门禁：pass　完成率：100.0%　错误成功：0        （16/16 全部 pass，含 A-SCHED-04）
```

4. **真窗口接线**（不是 mock）：`tests/test_chat_agent_progress.py` 里两条用例都构造
   真 `QApplication` + 真 `ChatWindow` / 真 `LegacyChatWindow`，只把 `service.send`
   换成「抓 config」的桩——断言 `config.agent.status_guard == ('海底咖啡馆，窗边有红桌子',
   '李明，王芳')` 且 `config.agent_status_guard_strict == ('李明，王芳',)`。**没有人工在真
   桌面上看过气泡**：播报行的文案由 `ProgressNarrator` 决定，本轮新增的只有
   「第 N 轮…失败…已有资料」一行，其内容是 provider 直接拼的 status 行（不经 narrator）。

## 六、如实登记（未验项 / 已知边界）

- **真模型、真网络一次都没跑**：③ 的证据是本地回环假端点回放的 HTTP 500；①的触发者是
  脚本化工具调用，不是真模型主动给 `content: null`。「真模型会不会给 `null`」没有样本。
- **面板文案没有肉眼看过**：⑤ 的证据是 `service.snapshot()` 的 `last_end_text` /
  `paused_text` 字符串（`pet/scheduler/panel.py` 只是把这些字符串贴到行上），没有截图，
  也没有在真 Tk/Qt 面板里点过「恢复」。
- **classic 窗口只验到「参数传到了」**：没有真实验证"模型播报复述姓名后行真的被弃用"，
  因为那需要真端点（播报句来自模型）。`validate_public_status(guard_strict=…)` 自身的
  行为由上一轮用例覆盖，本轮只补接线。
- **`_host_only` 的 21 条形态表是**我枚举的**畸形输入**，不是真实恶意样本集；不认识的
  形态一律留空，方向是安全，代价是「有些本来能显示的主机名不显示」（例如带下划线的主机名
  `exa_mple.com`、带尾点 `example.com.`、zone id IPv6 `fe80::1%eth0`）。
- **`detail` 只在 `tool_error` 上换成可执行文案**：其它失败（`exec_failed` /
  `internal_error` / 异常类型名）照旧走原映射，不因为"知道得更细"就改文案。
- **state 里有历史 `detail` 但不认识的码**：直接落回「上次：失败（工具报错）」，不显示码原文
  （`_SAFE_CODE_RE` 那套白名单口径在这里没复用，是刻意的：面板只呈现**已知可自愈**的那两类）。
- **两份类型核实现并存**：`scheduler.runtime._args_contract_problem`（键集合 + 类型 + 多余键）
  与 `agent_tools.args_contract_problem`（类型 + 可选键集合）。都属于"对着 schema 核类型"，
  将来应该合并成一份（合并需要改 `runtime.py`，另一路在改，本轮不做）。
- **`memory_remember` 的 `text: null`** 现在在聊天侧会被契约拒（schema 声明 string），
  但它的 handler 本来也会把 `None` 折成 `''` 再报 `memory_empty_text`——行为差异只是原因码
  从 `memory_empty_text` 变成 `tool_args_type`，正文没写、没有落盘风险。
- **全量 pytest 未跑**（按指令只跑聚焦门禁）；跨平台（macOS/Linux）全未验。
- ⑦ `pet/chat/agent_write.py` 的 `_text_arg` 仍然把 `None` 折成 `""`：本轮把闸放在它上游，
  若将来有人在别处直接调用 `fs_write(...)`（绕过注册表），折行仍在。
