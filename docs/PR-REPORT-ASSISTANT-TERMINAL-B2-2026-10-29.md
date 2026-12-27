# PR 报告：肥鱼助手 B2 —— 真实终态与实际工作区（2026-10-29）

薄片：`DS-UNIFIED-ROADMAP-2026-10-29.md` §4 的 B2。目标是把"面板无条件报完成"根治：终态结论从既有事实派生，工作区显示写根/执行根/可读根与待重启差异。

## 1. 修改文件说明

### 新增

| 文件 | 行数 | 内容 |
|---|---:|---|
| `pet/chat/terminal_reason.py` | 128 | 终止原因码的唯一定义处：13 个 `REASON_*`、`REASONS`、唯一裁决顺序 `TERMINATION_ORDER`、`pick()`、`GENERATION_CODES`、三张工具码分类表（`TIME_CODES`/`USER_DENIED_CODES`/`TOOL_DENIED_CODES`）。放在 `pet/chat/` 的理由：这些事实的产生方是 `providers.py`，而 `turn_journal.py` 头部约定"核心 chat 不反向依赖助手层"；两边 import 同一个对象，`turn_journal` 直接重导出，避免各写一套。 |
| `pet/assistant/terminal_report.py` | 169 | `TerminalReport(code/outcome/state_text/kind/headline/detail)` 与 `report_for(folded, requested, ...)`；`_TEXTS` 是"一个码一句话"的唯一措辞表；`STOPPED_STATE`/`STOPPED_CONCLUSION`/`STOPPED_STEP` 让"停止"这件事在面板与消息格里同源。纯逻辑、无 Qt。 |
| `tests/test_assistant_terminal_codes.py` | 489（26 例） | 用 `fold_events` 造真实 `TurnFold` 验证派生；后半段驱动**真实 `stream()`**（真实 SSE 解析 + 真实 TurnJournal 契约，只把 `_open`/`_complete_json`/`build_registry` 换替身），证明生产侧真的把码写进终态。 |
| `tests/test_assistant_workspace_display.py` | 244（12 例） | 写根/执行根/可读根/待重启差异、短名规则、tooltip 绝对路径、身份与显示同源、探针异常不炸顶栏。 |

### 修改

| 文件 | 增删 | 为什么 |
|---|---:|---|
| `pet/assistant/turn_journal.py` | +85 | 顶部 import 共用码表；新增 `derive_termination(folded, requested, *, pending_supplements=None) -> (原因码, 四值终态)`，阶梯只有一条且与 `pick()` 共用 `TERMINATION_ORDER`。**四值 `OUTCOMES` 语义未改**（有专门用例钉住），旧 journal 记录仍按"只知道是 completed"处理。 |
| `pet/chat/providers.py` | +71 | `stream()` 建 `degraded=[]` 并传进 `_tool_rounds`/`_stream_answer`，收口时 `note_generation_terminal(code=terminal_code(degraded, resolved_code))`。四处落码：轮数上限、planner 阶段预算尽、planner 请求失败、`finish_reason=='length'` **有正文**。`_stream_answer` 多一个可选 `degraded` 关键字，配 `_degrade_tolerant()`（只容忍 `unexpected keyword argument` 这一种 TypeError），6 个旧四参替身与子类零改动。**流式/取消/重试语义零改动**：`degraded` 只 append，两处截断上报都有 `not cancel_event.is_set()` 守卫——用户按停止不会被说成"输出被截断"。 |
| `pet/assistant/panel.py` | +58 | `_on_finished` 结尾的三条硬编码分支换成 `_show_terminal()`：`report_for(journal.fold(), ...)` 派生结论，补充/交付作为叠加事实加后缀。`_fold_now()` 读不到就退回"只知道 completed"。`_on_stopped` 的短句与结论句从 `terminal_report` 取。`refresh_status` 三个根只算一次（`facts=` 往下传），tooltip 挂 `workspace_detail`。写盘明确失败时**不覆盖** `保存失败 · 窗口已保留`。`_dispatch_turn`/`_persist_assistant_message`/`_confirm_delivery`/`_poll_delivery_barrier`/队列/journal 写入**一字未改**。 |
| `pet/assistant/turn.py` | +169 | 新增 `WorkspaceFacts` + `workspace_facts/workspace_parts/workspace_line/workspace_detail` 与 `_resolve_write_root/_resolve_fs_roots/_resolve_exec_root`；`workspace_id_now` 改为**复用同一份解析**（不新造第二套工作区计算，有同源用例）。`status_summary` 改走 `workspace_line`，旧 `workspace_summary`/`workspace_label` 契约保持。 |
| `pet/assistant/cards.py` | +8 | `STOPPED_CONCLUSION`/`STOPPED_STEP` 从 `terminal_report` 重导出，`stopped()` 改用它——步骤行与结论行不再各写一套。 |
| `tests/test_assistant_panel.py` | +214（9 例） | "B2 终态呈现"一节：真实面板 + **真实 TurnJournal**，只把 provider 会写的几笔事实写进流水。 |
| `tests/test_assistant_steering_panel.py` | +5 / −1 | 唯一一处既有断言改动，见下。 |

### 既有测试断言的改动（仅 1 处）

`test_assistant_steering_panel.py::test_fix_completed_queued_then_stop_still_keeps_the_supplement`：
- 原文 `assert panel.state_text().startswith("完成")`
- 改为 `assert panel.state_label.property("state") == ""`

理由：该用例要钉的是"这条路径是 completed 已排队、不是 stopped"，而"完成"两字正是 B2 要拆掉的无条件措辞。新判据是**措辞无关**的等价形式（状态行配色档不是 stopped），比原断言更贴近意图。同用例的 `"保留"`/`"未生效"` 两条原样保留且仍绿。

（本文档提交后主线又改了两处措辞断言：`test_assistant_panel.py` 与 `test_assistant_terminal_codes.py` 里 `assert "降级" in state` → `assert "规划" in state`。原因是本轮之后主线把状态行里的工程词"降级"改成"中途没做完规划"，供普通用户阅读；断言锚点随之改成不含内部术语的语义词。这是措辞演进，不是放宽。）

## 2. 性能分析

环境：Windows 11 / Python 3.13 / 本机，`QT_QPA_PLATFORM=offscreen`，空载。脚本 `.scratch/assistant-45-completion/b2-perf.py`（每格 200–2000 次，报 p50/p95；顶栏两行为 5 轮交替复测取中位）。

**终态派生（纯函数，无 IO）**

| fold 规模 | `derive_termination` p50 | `report_for` p50 |
|---|---:|---:|
| 0 工具（3 事件） | 2.3 µs | 7.3 µs |
| 12 工具（28 事件） | 4.5 µs | 13.0 µs |
| 24 工具（52 事件，裁到尾部 33 条） | 6.5 µs | 16.9 µs |
| 40 事件 + 轮数上限码 | 3.5 µs | 10.6 µs |

**对 `_on_finished` 的影响（每回合一次）**：`journal.fold()` 实测 p50 **254.6 µs** / p95 891 µs（12 个工具），`report_for` 约 13 µs，合计 **≈0.27 ms/回合**。`fold()` 读的是内存里的 `_facts`（深拷贝 + ≤33 条事件遍历），**不读盘**。与旧实现（4 个字符串分支，<<1 µs）相比这是净增，换来"用户可见结论来自事实"。

**顶栏 `refresh_status`（每次派发/配置发布都跑）**：改造前只算写根短名 **9 500 µs** → 改造后三根 + tooltip **10 086 µs**，净增 **586 µs（+6.2%）**，5 轮交替中位。构成：`fs_roots_from_config` 约 0.3 ms + `_norm_path` 三次比较（**故意不用 `realpath`**，每次省约 0.3 ms）。绝对值大头 `resolve_workspace_root` 单次 8 118 µs **是改造前就在付的**（旧 `workspace_summary`→`workspace_label` 同样调它，占总时 ~86%）。

两处刻意优化避免这 +6% 变成 +100%：① `refresh_status` 里 `workspace_facts` **只算一次**再传下去；② `_norm_path` 不做 realpath（三个根本来都已 realpath）。

**新增 IO / 线程 / 定时器 / 网络：零。** `fold()` 只读内存；`degraded` 是 list；provider 侧只在既有 `note_generation_terminal` 里多带一个字符串（那条写入本来就在写）。新增文件系统接触仅一处：`fs_roots_from_config` 对"配置里追加的可读根"做 `realpath`+`isdir`（既有函数、未改），默认三目录按进程缓存。内存：`degraded` 最多 4 个短字符串，`WorkspaceFacts` 每回合临时对象。

## 3. 实机运行记录

**验收命令（主线独立复跑，非执行者自述）**

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_terminal_codes.py tests/test_assistant_workspace_display.py \
    tests/test_assistant_panel.py tests/test_assistant_turn_journal.py \
    tests/test_assistant_recovery_panel.py tests/test_assistant_attachment_ref.py \
    tests/test_assistant_attachment_retry.py tests/test_assistant_draft_store.py \
    tests/test_assistant_session_draft.py tests/test_architecture.py
357 passed in 138.04s (0:02:18)
```

**生成线程回归（B2 改了 `providers.py`，主线额外加的独立门）**

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_tools_loop.py tests/test_chat_service.py \
    tests/test_agent_planner_call_isolation.py tests/test_chat_agent_progress.py \
    tests/test_assistant_steering.py tests/test_assistant_steering_panel.py \
    tests/test_agent_tools_k5_integration.py tests/test_chat_without_agent_tools.py
170 passed in 59.39s
```

**静态门**：`python -m ruff check pet/ tests/` → `All checks passed!`

**执行者侧的独立证据**：真执行器单例造成的用例隔离缺陷由它自己发现并修（`test_root_labels_use_short_names` 缺 `no_exec_runtime` fixture），修后 `test_assistant_workspace_display.py` 12 passed；先红三阶段原文存档于 `.scratch/assistant-45-completion/b2-red-evidence.log`。

**能自动确认 vs 不能确认**：面板状态行/配色档/结论行/tooltip/顶栏整行都由 9 条 B2 面板用例在 offscreen 真实窗口上读字符串断言（不是 mock `_set_state`）。**端到端"真实模型 + 受限 max_tokens 返回 `finish_reason=length`"未实测**：本批禁止联网、本机无可用模型凭据；替代证据是真实 `stream()` + 真实 SSE 解析 + 真实 TurnJournal 契约（4 例）。`R0-TERMINAL-VOCABULARY` §5.5 提出的"真实模型是否会在给半截正文的同时报 length"仍只有代码路径、无实测样本。

## 4. 本批未做的事（如实登记）

1. **`_on_error`（失败路径）没接派生**：失败回合仍走 A5「上一轮失败 · 可重试」+ D5–D10 headline，所以 R0 的 I-2 组（14 条失败措辞）完全没收敛。
2. **M-3 只修一半**：降级成功的结论在消息格上有了，但落盘正文没加标记（`_persist_assistant_message` 禁改），所以"轮数上限的一轮"重开会话后仍是一条看起来正常的回复。
3. **未碰的面**：`pet/chat/widgets.py`（K1/K2，禁改）、`task_log.py`（G 面，M-1"零工具 → ✓ 完成"仍在）、`exec_card.py`（I 面）、`agent_progress.py`（E 面，`STOP_PHASE_CODES` 未动——B2 是在**终态层**把 `tool_timeout` 与 `tool_cancelled` 分开，不是在播报层）、`work_record.py`（M-5）。因此 I-6/I-8 零收敛。
4. **`derive_termination` 的 `workspace_changed` 档只有恢复方向可达**：活 writer 的 `TurnJournal.fold()` 永远给 `workspace_changed=False`，只有 `load_turn` 置真；`_on_finished` 用活 fold，所以该档目前只有用例覆盖、无生产触发点。
5. **全量 584 文件套件未跑完**：执行者跑到约 65 分钟无汇总后改跑 121 文件同域回归（3650 passed）。主线在 R1-B 收尾后统一跑全量，本报告不以局部代替全量。
6. **`TIME_CODES` 只覆盖 `tool_timeout`/`timeout`/`exec_timeout`**：工具层若新增别的"预算叫停"码需同步补表，目前没有自动发现机制（只有拒绝码那张表有守卫用例）。
7. **`workspace_label()` 已不在显示链上**：`status_summary` 改走 `workspace_line`，`workspace_label` 作为既有公开短名助手保留（契约测试仍绿），是后续清理候选。
