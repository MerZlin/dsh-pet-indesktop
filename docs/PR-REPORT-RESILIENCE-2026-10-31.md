# 上下文溢出自动恢复（D5）+ 多模型失败降级（D6）

- 日期：2026-10-31
- 工作树：`D:/dsh-pet-wt-cpu`（本树**不是** git 仓库；增删由开工前 `cp` 的基线
  `.scratch/resilience/baseline/` 用 `diff -u` 数出）
- 取证来源：`D:/dsh-pet-wt-main/.scratch/assistant-45-completion/HARNESS-GAP-2026-10-31.md`
  §1.1 第 7 行（「有滚动摘要，没有『溢出错误→压缩→重试』」）、第 19 行（「主模型挂了就这一轮
  废掉」）、§3 P1-5 / P1-6、§5（「可以抄降级这个动作，**不能抄静默**」）
- 一句话结论：**一次超限错误不再让这一轮白费（裁一次、重试一次），一次"主模型没响应"
  也不再让这一轮白掉（切配置里的备选、重试一次）**；两条路都只在**用户看得见的一行中文
  回声 + 一个终止码**的前提下发生，次数写死为 1，凭据/端点不进回声也不进日志。

---

## 一、修改文件说明

| 文件（绝对路径） | 增/删 | 改了什么、为什么 |
|---|---:|---|
| `D:/dsh-pet-wt-cpu/pet/chat/providers.py` | **+241/−2**（1902→2141 行） | ① 新增两条恢复的证据面：`OVERFLOW_RECOVERIES=1` / `MODEL_FALLBACKS=1`（两个**写死**的次数常量）、`DEGRADABLE_HTTP`、`is_context_overflow()`、`is_degradable_failure()`、`failure_reason_text()`、`fallback_configs()`；② `_stream_answer` 从"发一次请求"变成**有界恢复编排**，真正的单次请求体原样搬进新的 `_stream_once`（`payload` 构建抽成 `_answer_payload`，因为换备选必须按备选自己的模型/参数重建）。为什么在 provider 这一层：它是唯一知道"这次真实请求失败成什么样"的地方，也是唯一能在同一回合内重发的地方。 |
| `D:/dsh-pet-wt-cpu/pet/chat/compaction.py` | **+171/−0**（1313→1484 行） | 新增 `shrink_for_overflow()`（+ `OverflowRecovery` / `_PayloadMessage` / `_overflow_cut` / `_compact_tool_markers` / `_payload_chars`）与 `OVERFLOW_STATUS` / `OVERFLOW_KEEP_RECENT=8` / `OVERFLOW_DIGEST_CHARS=4000`，并给 `_degraded_status_line` 加**一个**分支（`overflow` 的第一句从"这些消息没被模型摘要覆盖"改成"上下文超出了模型上限：这些早期消息已被移出请求（压缩之后重试）"）。裁剪**只用既有引擎**：`render_degraded_history`（确定性降级摘要，一条消息都不会静默消失）+ `Spiller.compact_marker`（鸭子类型注入，核心 chat 不 import 助手层）。为什么不用"再叫一次模型摘要"：读侧 `schedule_compaction` 是后台异步的（要等落盘屏障），而这里必须**在同一次请求内**把体积降下来；多开一次模型请求既慢、还可能自己再超限。 |
| `D:/dsh-pet-wt-cpu/pet/chat/models.py` | **+37/−1**（246→282 行） | `ProviderConfig` 加两个**运行时注入、绝不落盘**的字段：`fallbacks`（备选 provider 列表，来自 `ChatSettings.providers`）与 `fallback_key`（凭据解析回调）；`to_dict()` 里 `pop` 掉这两个键（旧配置文件形状一个字都不变）。新增 `ChatSettings.fallback_candidates()`（判据只有三条：不是自己、`model` 非空、`base_url` 非空；同一 `(base_url, model)` 去重；**不读凭据**），并在 `active_config` 里挂上去。**没有新增任何偏好键**——备选就是用户已经填好的那些 provider。 |
| `D:/dsh-pet-wt-cpu/pet/chat/terminal_reason.py` | **+22/−0**（131→153 行） | 新增两个终止码 `REASON_CONTEXT_RECOVERED="turn_context_recovered"` / `REASON_MODEL_FALLBACK="turn_model_fallback"`，进 `REASONS`、进 `TERMINATION_ORDER`（排在**所有失败/拦下/未决事实之后**、`REASON_FAILED` 之前），并新增 `RECOVERY_CODES` 说明"这两个事实的读侧归类在 `terminal_report.report_for`，只在没有任何更具体事实时才当结论"。 |
| `D:/dsh-pet-wt-cpu/pet/chat/agent_progress.py` | **+12/−0**（1065→1077 行） | 新增 `RECOVERY_TEXT`（两个码各一句中文，键从 `terminal_reason` 取常量，不抄字符串）并展开进 `REASON_TEXT`：**不出裸码**。 |
| `D:/dsh-pet-wt-cpu/pet/assistant/terminal_report.py` | **+26/−0**（211→237 行） | `_TEXTS` 加两格（状态行「压缩后回答 · 超上限重试成功」/「换过模型 · 备选答的」+ 各一句结论行，与既有 13 句两两不同）；新增 `_recovery_code()`，`report_for` 在 `derive_termination` 给出 `REASON_NORMAL_END` 时用恢复码顶上来（失败/停止/截断/工具侧事实永远优先）。为什么归在这里而不是 `turn_journal.derive_termination`：那个文件不在本批允许清单，且 `report_for` 本来就是读侧唯一入口。 |
| `D:/dsh-pet-wt-cpu/pet/assistant/turn.py` | **+3/−0**（905→908 行） | `provider_config_for` 多注入一行 `provider.fallback_key = config.resolve_api_key`：备选 provider 的凭据**只在真的要切的时候**才解析（稳态一次都不读系统钥匙串），走的是同一个既有凭据入口。 |
| `D:/dsh-pet-wt-cpu/tests/test_chat_resilience.py` | **新增 645 行 / 25 条** | D5/D6 的行为 + 边界 + 凭据 + 状态码措辞 + 裁剪纯函数 + 真 `ChatService` 信号（回声真的上屏）。 |

**零改动**（逐个 `diff -q` 与 `D:/dsh-pet-wt-main` 对照，全部 identical）：
`pet/assistant/panel.py`、`pet/chat/widgets.py`、`pet/assistant/theme.py`、
`pet/assistant/task_log.py`、`pet/assistant/settings.py`、`pet/assistant/chrome.py`、
`pet/assistant/assistant_styles.qss`、`pet/overlay_shell.py`、`pet/window.py`、
`pet/app.py`、`pet/modern_settings_dialog.py`、`tests/test_architecture.py`。
`pet/config.py` 一行未改（**没有新增任何键**）；`pet/assistant/context_spill.py` 一行未改
（`compact_marker` 是既有的，本批只调用）。

**既有断言改写 0 处、删除 0 处**（本批没有编辑任何既有测试文件；新用例全在新文件里）。
因此没有"原文 → 新断言 → 理由"表格。

### 1.1 两条恢复的判定与边界（写死的部分）

| 判据 | 值 | 为什么 |
|---|---|---|
| 超限识别 | `is_context_overflow(exc)`：正文命中 14 条短语之一（`maximum context length` / `context_length_exceeded` / `prompt is too long` / `输入过长` / `上下文` …）**且** `status ∈ {None, 400, 413, 422}` | 光看状态不行（400 有几十种原因），光看正文也不稳（各家措辞不同）；正文是 `_safe_error_detail` 的产物，已过凭据闸 |
| 可降级识别 | `is_degradable_failure(exc)`：`status ∈ {408,429,500,502,503,504}`，或异常链里有 `URLError/TimeoutError/OSError`（**先排除** `HTTPError`，它是 `URLError` 子类） | `401/403` 是凭据错、400 是参数错：换一家只会把真问题说成另一个错误 |
| 重试次数 | `OVERFLOW_RECOVERIES = 1`、`MODEL_FALLBACKS = 1` | 「不许无限重试」；两条都是**一次真实计费请求失败之后**，循环是烧钱最快的一条路 |
| 不恢复的情形 | 已经吐过正文（`delivered` 非空）、用户已按停（`cancel_event`）、裁剪后**没有变小**（`recovery.changed is False`） | 前两条会把同一段回答播两遍/在停止之后继续发请求；第三条是"重发同一份请求只会再超限一次" |

---

## 二、性能分析

**环境**：Windows 11 / Python 3.13.7 / PySide6 6.11.2 / `QT_QPA_PLATFORM=offscreen`；
网络层是替身（`_open`），其余是生产代码。脚本：`.scratch/resilience/bench.py`
（`QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/resilience/bench.py`，
读数已存档 `.scratch/resilience/perf.txt`）。样本：历史 62 条 / 120,293 字符。

### 2.1 实测数字

| 指标 | 实测 |
|---|---|
| **一次溢出恢复**（3 次请求里的 2 次：超限请求 + 裁剪后的重试），含裁剪编排 | **0.46 ms**（同一脚本连续两次读数 0.33 / 0.46 ms，属噪声带） |
| ↳ 其中纯裁剪 `shrink_for_overflow`（62 条 → 丢 53 条，120,293 → 14,869 字符） | **0.25 ms** |
| **一次降级**（2 次请求：主模型 429 + 备选那次），含换配置 | **0.07 ms** |
| 无失败的一次回答（对照，1 次请求，同一条替身链路） | 0.02 ms |
| 稳态 `fallback_configs()`（0 个备选 = 绝大多数用户） | **0.20 µs / 每回答请求** |
| 稳态 `fallback_configs()`（1 个备选，`copy.copy` + 两个 `hasattr`） | 6.50 µs / 每回答请求（前一次读数 3.00 µs，噪声带宽 ≈ 2×，只主张"微秒级"） |
| 失败分类 `is_context_overflow` + `is_degradable_failure` 各一次 | **0.90 µs**（只在失败路径上跑） |
| 每个正文分块的稳态增量（`delivered.append`） | **0.038 µs**（n=200,000）⇒ 一条 500 块的回答 ≈ **19 µs** |
| `_answer_payload`（每回合一次，抽出来的那两行） | 1.50 µs |

### 2.2 逐条回答（模板 §8.2 的要求）

- **稳态开销**：成功路径上新增的只有 ① 每回答请求一次 `fallback_configs()`
  （**0.20 µs**，备选为空时就是一次 `getattr` + 空 list 字面量）② 每个正文分块一次
  `append`（**0.038 µs**）。按一条 500 块、4k 字符的回答折算，稳态增量 **≈ 19 µs**，
  相对一次真实请求（本机网络路径 0.3–3 s 量级）是 **0.001% 以下**。
- **新增路径成本与触发频率**：溢出恢复只在服务端真的回 4xx-超限时发生（每回合最多 1 次，
  本机实测裁剪 0.25 ms + 一次真实请求）；降级只在超时/限流/5xx 时发生（每回合最多 1 次，
  本机实测 0.07 ms + 一次真实请求）。**它们不是稳态成本，是"本来这一轮必死"的兜底。**
- **有无新的系统调用 / 网络 / 磁盘 / 线程**：**零**。裁掉的历史是内存里的 dict 列表操作，
  不写盘（`compact_marker` 只在既有 spill 记录**已经存在**时重写正文，不新建记录）；
  没有新线程、没有新定时器、没有轮询。降级会多发**一次**真实 HTTP 请求——这是这条路
  的本质（也是它换来的东西）。
- **内存有无增长**：一次裁剪会构造一个新列表（保留尾部 N 条约等于原列表的引用）+ 一段
  ≤4,000 字符的摘要正文。没有跨回合留存的缓存/注册表；`fallback_configs` 返回的克隆对象
  随请求结束被回收。裁剪后请求反而**更小**（实测 120,293 → 14,869 字符，−87.6%）。

### 2.3 重试次数的真值（不是估计）

| 场景 | 真实 HTTP 请求数 |
|---|---|
| 正常成功 | 1（未变） |
| 溢出 → 裁剪 → 成功 | **2**（`test_a_context_overrun_is_compacted_once_then_retried` 断言 `len(attempts.payloads) == 2`） |
| 溢出 → 裁剪 → 再溢出 | **2**，然后原错误上抛（`test_a_second_overrun_does_not_loop_and_keeps_the_original_error`，脚本给了 3 份响应，第三份一次都不许被消费） |
| 无处可裁（消息本来就少） | **1**（不重试） |
| 主模型 429 → 备选成功 | **2**（真机 3 次里含 1 次 planner 请求，见 §三） |
| 备选也失败（配置了 2 个备选） | **2**（`test_the_fallback_is_attempted_only_once`） |
| 401 / 参数错 | **1**（不切模型） |
| 已经吐过正文后断流 | **1**（不重试） |

---

## 三、实机运行记录

**边界（照实写）**：唯一被替身替代的是**网络边界** `OpenAICompatibleProvider._open`
（不外呼、不花钱、可复现，符合项目"只 mock 不可确定复现的操作系统/网络边界"的纪律）。
其余全是生产代码：真 `Config`（真写 `config.json` 到临时目录）、真 `prepare_turn` 装配、
真 `stream()` 编排、真回合流水 `TurnJournal` 落盘、真 `terminal_report.report_for` 读回、
真 `ChatService` 的 QThread + Qt 队列信号。

### 3.1 命令与真实输出

```
$ cd D:/dsh-pet-wt-cpu
$ QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/resilience/real-machine.py
```

（脚本：`.scratch/resilience/real-machine.py`；配置里两家 provider 都带内联 key，
主 `deepseek-v4-flash @ api.deepseek.com`、备 `glm-4.6 @ open.bigmodel.cn`。）

**D6 降级（真机输出，逐字）**

```
"active_model": "deepseek-v4-flash", "fallback_ids": ["spare"],
"fallback_key_injected": true, "primary_key_resolved": true,
"fallback_model": "glm-4.6", "fallback_key_resolved": true,
"requests": [{"model": "deepseek-v4-flash", "base_url": "https://api.deepseek.com", "chars": 2622},
             {"model": "deepseek-v4-flash", "base_url": "https://api.deepseek.com", "chars": 648},
             {"model": "glm-4.6", "base_url": "https://open.bigmodel.cn/api/paas/v4", "chars": 648}],
"echo": ["正在判断是否需要使用工具…", "无需工具，直接回答",
         "主模型没响应（被限流），已切到「备用模型（智谱）」重试一次"],
"text": "备选模型的回答",
"terminal_code": ["turn_model_fallback"],
"journal_has_key": false,
"state_text": "换过模型 · 备选答的",
"headline": "主模型这次没有响应（超时/限流/服务端故障），这一轮改用配置里的备选模型完成。",
"code": "turn_model_fallback"
```

读法：第 1 次是 planner（主模型），第 2 次回答请求打主模型被 429，第 3 次打**备选
`glm-4.6`、同一条 payload（648 字符不变）**；回声上屏；回合流水写下的码是
`turn_model_fallback`，读侧同一份事实还原成「换过模型 · 备选答的」；**流水文件里
没有出现过任何一个 key**（`journal_has_key: false`）。

**D5 溢出（真机输出，逐字）**

```
"requests": [{"model": "deepseek-v4-flash", "chars": 9043},
             {"model": "deepseek-v4-flash", "chars": 129668},
             {"model": "deepseek-v4-flash", "chars": 11991}],
"echo": ["正在判断是否需要使用工具…", "无需工具，直接回答",
         "上下文超出模型上限，已把 74 条早期历史压缩成摘要，重试一次"],
"text": "压缩后的回答",
"code": "turn_context_recovered",
"state_text": "压缩后回答 · 超上限重试成功"
```

读法：失败的那次回答请求是 **129,668 字符**，裁剪后重试是 **11,991 字符**
（**−90.8%**，丢 74 条早期历史、换成确定性摘要）；模型/端点**没有换**（溢出不是"服务挂了"）；
读侧说「压缩后回答 · 超上限重试成功」。

**界面信号（真 `ChatService`）**

```
"finished": ["界面上看到的那句话"],
"status_lines": ["正在判断是否需要使用工具…", "无需工具，直接回答",
                 "主模型没响应（被限流），已切到「备用模型（智谱）」重试一次"]
```

读法：回声经 `worker.activity_received`（显式 `Qt.QueuedConnection`）→ `ChatService.activity`
信号真的到了界面侧；面板侧 `_on_activity` 把它写成一行 `bubble.add_step(...)`（**既有通道，
本批未改**），随回答落进 `ChatMessage.activity`，重开仍在。

### 3.2 本机另一组证据（先红后绿）

```
# 红 1：收集期就炸（新码还不存在）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_chat_resilience.py
E   AttributeError: module 'pet.chat.terminal_reason' has no attribute 'REASON_CONTEXT_RECOVERED'
1 error in 1.16s
（存档 .scratch/resilience/red-1-collection.txt）

# 红 2：先把两个码补进 terminal_reason，行为还没做 → 只剩"该有的恢复没有"
17 failed, 6 passed in 2.68s
FAILED …test_a_context_overrun_is_compacted_once_then_retried
FAILED …test_a_second_overrun_does_not_loop_and_keeps_the_original_error
FAILED …test_a_rate_limited_primary_switches_to_the_configured_fallback
…（存档 .scratch/resilience/red-2-behaviour.txt）
注：那 6 条绿的是"本来就不该变"的钉子（无备选时如实报错 / 401 不切 / 普通流零变化 /
非溢出错误不裁剪 / 无处可裁不重试 / 新码已进集合），它们一开始就该绿——正说明红的是
"没实现"，不是"没写完"。

# 绿：
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_chat_resilience.py
25 passed in 2.27s
```

### 3.3 未做 / 限制（照实登记）

1. **planner（工具规划那一轮）不做 D5/D6**。主模型整体不可用时，第一个撞墙的是 planner：
   用户会先看到「工具调用不可用（…），将直接回答」，随后**回答**那次请求再走备选。
   代价是可能多等一次 planner 的超时。不做 planner 级切模型的原因：那等于让工具阶段在
   另一家模型上重跑，工具配对/参数契约/审计归属都要重判，风险远大于收益（`HARNESS-GAP`
   §P1-6 的落点也只写了 `_open` 的失败路径）。实测记录见 §3.4 的第一次真机跑（那次脚本
   把 429 喂给了 planner，正好把这条例外拍了下来）。
2. **回合流水里的 `model_call` 记录仍写主模型**。`_stream_answer` 换备选之后没有再写一条
   `note_model(...)`：`pet/assistant/turn_journal.py` 不在本批允许清单，而"同一相位写两条
   `started`"会动到那张账本的语义。用户可见的真相由**回声 + 终止码**承担（两者都在
   §3.1 的实机输出里）。
3. **`terminal_reason.GENERATION_CODES` 没有加入这两个码**。读侧的硬阶梯在
   `turn_journal.derive_termination`（不在本批范围），所以恢复类事实的归类放在
   `terminal_report.report_for`（读侧唯一入口）。优先级两端因此**一致**：
   `pick()` 与 `report_for` 只在"没有任何更具体事实"时给出这两个码（有失败/停止/截断/
   工具侧事实时，两边都选那个更具体的事实），有用例钉住。
4. **没有 UI 改动、没有截图**：回声走的是既有 `StreamEvent('status')` →
   `bubble.add_step(...)` 通道（面板侧一行都没改）。`QT_QPA_PLATFORM=windows` 截图口径
   不适用（零视觉元素新增/改动）。
5. **纯聊天窗（非助手）的备选凭据**：聊天窗不注入 `fallback_key`，`fallback_configs` 会退回
   `SecretStore`（设置页写进去的那一份）。要 key 的备选若没配，会以 401 失败并**如实报错**
   （不静默、也不假装成功）。
6. 全量 pytest 与 `python -m pet` 未跑（派单禁止）。

### 3.4 验收命令与真实输出

"相关测试全部" = `rg -ln "providers|terminal_reason|compaction" tests/ --glob '*.py'` 命中
**69** 个文件（其中 `tests/manual_ssl_proxy_check.py` 是手工脚本、不是 pytest 用例）⇒ 实跑
**68** 个 `test_*.py`（已含本批新增的 `tests/test_chat_resilience.py`）＋
`tests/test_pr_report_discipline.py`（报告纪律，本批新增文档会触发它）= **69** 个文件。
分两半跑（避内存峰值；派单已注明全量会跑崩）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <前半 34 文件>
1 failed, 1117 passed, 1 skipped in 214.32s (0:03:34)
FAILED tests/test_assistant_ask_ui.py::test_the_twelve_slash_commands_are_untouched
（存档 .scratch/resilience/accept-1.txt；这条红与本批无关，理由见 §3.5 第 2 条）

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <后半 35 文件>
1746 passed, 2 skipped, 3 warnings in 208.89s (0:03:28)
（存档 .scratch/resilience/accept-2.txt；含 tests/test_pr_report_discipline.py 的 437 条）

# 派单点名的三件套（含本批新文件与最终代码状态）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_resilience.py tests/test_assistant_terminal_codes.py \
    tests/test_chat_agent_progress.py tests/test_architecture.py \
    tests/test_assistant_turn.py tests/test_chat_service.py
171 passed in 19.96s

$ python -m ruff check pet/chat/providers.py pet/chat/models.py pet/chat/compaction.py \
    pet/chat/terminal_reason.py pet/chat/agent_progress.py pet/assistant/terminal_report.py \
    pet/assistant/turn.py tests/test_chat_resilience.py
All checks passed!
```

**合计 2863 passed / 3 skipped / 1 failed**；唯一那条红是 `test_the_twelve_slash_commands_are_untouched`
（**开工前就红**，与本批无关，理由见 §3.5 第 2 条）。

### 3.5 冲突点（别的批次可能踩到）

1. **`docs/INDEX.md` 本批与"长任务后台化（jobs）"批同时追加**：本批只做**一行**追加
   （新文档入场规则），编辑锚点是「PR 报告存档」段头，避免与别批插入位置打架；若两边
   同时保存，可能丢一行，合并时以 `grep PR-REPORT-RESILIENCE-2026-10-31.md docs/INDEX.md`
   与 `grep PR-REPORT-JOBS-KERNEL-2026-10-31.md docs/INDEX.md` **两条都在**为通过判据。
2. **`tests/test_assistant_ask_ui.py::test_the_twelve_slash_commands_are_untouched` 现在
   是红的**：`pet/assistant/commands.py` 已是 14 条命令（斜杠命令第三批，`INDEX` 里
   `PR-REPORT-SLASH-3-2026-10-31.md` 写着「命令面 12 → 14」），而那条用例仍断言 12。
   **与本次改动无关**（本批没碰 `commands.py`/`panel.py`/`slash_palette.py`，三者与
   `D:/dsh-pet-wt-main` 逐字节相同），但它会污染"相关测试全绿"这条结论，需要在 slash 批
   或下一批里改断言（本批不在允许清单）。
3. **`terminal_reason.TERMINATION_ORDER` 新增两个码**（排在失败档之后、`REASON_FAILED` 之前）：
   任何按**下标**断言顺序表的用例要同步；按 `pick()` 行为断言的不会受影响。
4. **`agent_progress.REASON_TEXT` 多了两个键**（并新增 `RECOVERY_TEXT`）：断言该表长度/键集
   的用例要同步；`reason_text()` 对未登记码"原样放行"的行为没变。
5. **`ProviderConfig` 多了两个运行时字段**（`fallbacks` / `fallback_key`，`compare=False`、
   `repr=False`、`to_dict()` 已 `pop`）：断言 provider dict **精确键集**或用例里
   `asdict()` 的写法会看到它们，需要改成 `to_dict()`。
6. **`_stream_answer` 被拆成"编排 + `_stream_once`"**：签名一个字没变（旧替身/子类仍可
   monkeypatch），但 monkeypatch 整个 `_stream_answer` 的用例会**绕过**恢复逻辑——这一点
   在写"溢出/降级"用例时必须知道（本批的用例都 patch `_open`，走的才是真编排）。
7. `ChatSettings.active_config` 每次访问都多一次 `fallback_candidates()` 扫描（纯内存、无 I/O）；
   热路径上若有人按"属性访问=零成本"做假设，这里已经不是了（实测 0.20 µs 级）。
