# 工作区附件 pin 的声明者归属修复（ATTACHMENT-PIN-OWNER-FIX）

日期：2026-12-10
仓库：`D:/dsh-pet-wt-main`（分支 `release/45-final`，脏工作树）
改动范围：`pet/assistant/harness_attachments.py`（pin 这一条链）、`pet/assistant/harness_lane.py`
（两处传参）、`pet/agent_headless.py`（一处传参）、两份附件用例、`AGENTS.md` 一句纪律。
未改 Harness（`pet-harness` 二进制与 `harness-4.5` 工作树一字未动），未提交，未 `git add`。

> **归档（2026-12-11）**：本报告由仓库根 `ATTACHMENT-PIN-OWNER-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。**缺：性能分析（无实测数字）**；
> 实机运行记录只到 offscreen + 真磁盘，缺真实桌面点击。

## 根因和修复

本机没有 `FINAL-SOL-TRIAGE-A.md`（`D:/dsh-pet-wt-main` 全盘按名字查不到，同目录只有
`PLAN-TRIAGE.md` 等其它批次报告），所以下面复核的是提示里重述的那条 P：`harness_attachments`
用「工作区 pin 集合 − 单会话 live」重算 pin。**结论：confirmed**，并且按源码逐条对齐了行号。

修前 `release_stale_pins(workspace, live_turns)`（`pet/assistant/harness_attachments.py:700`）
把 `pinned_turns(workspace)`（**整个工作区**的 pin）减去调用方**这一本账**的 `live_turns`，剩下的
一律 `unpin()`。pin 本身没有归属信息：`.dsh-attachments/.stage-state.json` 里只有
`{"pinned": true, "pin_reason": ...}`，而附件根和这份记录是**整个工作区共用**的。于是同一个工作区
里开着两个会话时，A 每轮清理都会把 B 还引用着的 pin 撤掉；B 的副本随后在 `_prune()` 里既不在
`keep`、也不在 `live_turns`、又没有 pin 保护，只剩"最近 `MAX_STAGED_TURNS` 个"这一层身份判据 ——
再过 8 轮就被当旧副本删掉。

最小复现（修前，真实文件、真实状态文件，不建窗口）：

```
B: stage(ws, "b1") + pin(ws, "b1")            → pinned = ('b1',)
A: release_stale_pins(ws, ["a1"])             → released = ('b1',)      ← 撤了别人的
A: 再 stage a2..a10（每轮内部清理一次）        → b1 的目录已经不在盘上
```

修完同一个脚本：`A released: ()`、`pinned: ('a1','b1')`、A 连发 12 轮之后 `b1` 目录仍在。

现在每条 pin 记**声明者**（`pin_owner` = 那本附件账的键 = 会话 id）：

- `pin(workspace, turn_id, *, owner=..., reason=...)` 写 `pin_owner`；
- `release_stale_pins(workspace, live_turns, *, owner=...)` **只撤 `owner` 自己声明过、且已不在
  `live_turns` 里的那几条**；`owner` 为空时一条都不撤（说不清是谁的就不动）；
- 认不出声明者的旧记录（升级前写下的 `.stage-state.json`，只有 `pinned`）读成"认不出"：照样被
  `pinned_turns()` 读出、照样让 `_prune()` 不碰那份副本，但**任何会话都不撤它**；同一本账下一次
  re-pin 同一条时会补上 `owner`，此后按新规则可撤；
- `stage(..., protect=True, pin_owner=...)` 也带声明者：否则"当前这一轮"会落成一条谁也撤不掉的
  pin（面板发完这一轮就是靠 `protect` 保护副本的）。

两个消费方都改成用自己的账本键声明：面板 `HarnessLane._renew_attachment_pins()` /
`_stage_attachments()` 传 `ledger.session_id`，headless `agent_headless._pin_ledger_turns()` 传
`session_id`。判据只有一条 —— **谁记账，谁声明；只撤自己声明的**。

去重与存储上限没换实现：`_unique_name()` / `_name_key()`（同名去重、Windows 大小写等价）一行没动；
`_prune()` 仍然"pin 着的不收、被改过转产物、认不出身份的不删、删不掉进 `problems`"。变化只在
"谁有权撤 pin"：上限从"全工作区共 8 个目录"变成"**每个声明者自己的引用集合**都受保护，加上最近
`MAX_STAGED_TURNS` 个"。旧行为能维持 8 个目录的前提正是**删掉其它会话还引用着的副本**，这正是本
批要修的东西；单会话场景下的上界与修前逐字节相同（`test_prune_keeps_a_turn_the_caller_says_is_still_live`、
`test_untouched_copies_are_still_bounded_and_the_removal_is_reported` 都还是绿）。

## 修改文件说明（原「文件范围」）

| 路径 | 本批变更 |
| --- | --- |
| `pet/assistant/harness_attachments.py` | `pin` 收 `owner` 并写 `pin_owner`；`release_stale_pins` 重写成"只撤自己声明过的"（`+50/−30`）；新增 `_owner_name()`（9 行）；`stage` / `_record_staged` 透传 `pin_owner`；模块 docstring 第 5 条补一句、`_OWNER_MAX_CHARS` 常量。其余 hunk 是工作树里别的批次未提交的改动，未动。 |
| `pet/assistant/harness_lane.py` | `_renew_attachment_pins()` 与两处 `pin()` 传 `ledger.session_id`；`_stage_attachments()` 的 `stage(protect=True)` 传 `pin_owner`（`+8/−2`，另加的 docstring 3 行）。 |
| `pet/agent_headless.py` | `_pin_ledger_turns()` 的 `release_stale_pins` / `pin` 传 `session_id`（`+5/−2`，注释 3 行）。 |
| `tests/test_assistant_harness_attachment_safety.py` | 新增 6 条：两个会话各自 pin/unpin、A 修剪不影响 B、无声明者一条不撤、pin 幂等且记下声明者、旧 pin 兼容、旧 pin 被本账 re-pin 后归位（`+135/−0`）。 |
| `tests/test_assistant_attachment_ledger_wiring.py` | `test_a_pin_the_ledger_no_longer_holds_is_released` 改成"这本账自己的旧 pin"（断言一条没弱化）；新增 `test_the_ledger_is_the_pins_declared_owner`（真面板 + 替身模型，验证消费方传的是自己的账本键）。 |
| `AGENTS.md` | 附件纪律那条补 ④：工作区级 pin 记声明者、只撤自己声明的、旧记录按"宁可多留"（`+7/−1`）。 |

## 修前红 / 修后绿

- **修前红（复现）**：`python -` 走 stdin 的最小脚本（不落文件）→ A 的 `release_stale_pins(ws,["a1"])`
  返回 `('b1',)`，12 轮之后 `b1` 目录不存在。这就是 triage 说的"≥8 回合后真删其他会话附件"。
- **新用例咬得住**：把修前的旧算法（工作区 pin − 本会话 live）临时换回去，跑新加的三条 →
  `test_pruning_in_one_session_keeps_the_other_sessions_pinned_turn` 红（"B 仍引用着的副本被 A 的
  清场收走了"）、`test_one_sessions_release_leaves_the_others_pin_alone` 红（"A 的账本还引用着 a1：
  没有东西该被撤"）、`test_a_pin_written_before_owners_existed_is_honoured_and_never_released_by_a_stranger`
  红（"认不出声明者的旧 pin 被别的会话撤掉了"）。换回修复版本三条全绿。
- **附件全族（一条命令，单进程）**：`QT_QPA_PLATFORM=offscreen PYTHONDONTWRITEBYTECODE=1
  python -m pytest -q $(ls tests/test_*attach*.py) tests/test_assistant_harness_w5b.py
  tests/test_harness_digest_delivery.py --timeout=120 --tb=no -p no:randomly -rf`
  → **404 passed, 0 failed**（6:44，19 个附件族文件 + w5b + digest delivery 全覆盖）。
  另按五片各自单进程复跑一遍，结果一致：`102 / 88 / 61 / 121 / 32 passed`（合计 404）。
- 组合校验（顺序污染排查）：`safety + ledger_wiring` → 24 passed；`agent_headless_attachments +
  ledger_wiring` → 14 passed；`tray_width + chat_attachments + dsh_mid_attach_done` → 69 passed；
  第 4 片再加 `test_dsh_mid_attach_done` → 153 passed。
- 头一次同一条命令**没加** `--timeout` 跑时，本机在 89% 之后出现一串失败并长时间空转
  （CPU 停住、无 summary）；加上 `--timeout=120` 之后同一条命令 404 全绿。判断是既有的
  Qt/异步用例偶发挂死（挂死后续用例连锁失败），与本批无关（本批没有新增模块级状态，
  分片与任意组合都绿）。按 AGENTS.md 的口径，"跑到一半没有 summary"不能当崩溃结论用。
- `ruff check pet tests scripts --output-format concise` → **All checks passed**。
- 实机：Windows，Python 3.13.7，pytest 9.1.0，Ruff 0.16.6；`QT_QPA_PLATFORM=offscreen`，
  真文件系统（临时工作区），面板侧是**真 `AssistantPanel` + 真 `HarnessLane` + 替身模型/连接**，
  没有联网模型、不碰真实用户配置。

## 未验项与整洁度自检

- 未跑全量分片、安装包构建、真实 GUI 点击、真实两个窗口并发。跨会话只验到两层：纯文件层（真目录
  真状态文件）与面板层（一个面板 + 另一本账的声明者字符串），**没有**同时开两个真面板去打同一个
  工作区。这条留在测试替身层是有意的：本批的判据是"谁的声明"，它由账本键决定，不依赖窗口数量。
- 一条命令跑完全族需要 `--timeout`：不加 per-test 超时时，本机那次在 89% 之后挂住并连锁出一串
  失败（加超时后同一条命令 404 全绿，分片也全绿）。这是既有的偶发挂死敏感度，**未修、也不在
  本批范围**（本批没有新增模块级/跨文件状态）。
- 残余（都是"多留、不误删"的方向，且都有出口）：① 升级前写下、而它那本账再也不会跑的 pin 认不出
  归属 → 任何会话的 routine 清理都不撤它；它由 `discard()`/会话删除收回，数量受 `MAX_STAGED_TURNS`
  限制。② 引擎开关会改账本键（`session:<token>` ↔ 产品会话 id），另一种拼写声明过的 pin 要等切回
  去才撤得掉。两条都不会跨会话误删，只是可能多占几个目录。
- 端到端未验：真 `pet-harness` 二进制下的跨会话场景；`_renew_attachment_pins` 的 `ledger is None`
  分支（账本不可用 → 本轮不清理）没有新增覆盖，行为未变。
- 整洁度：只动 pin 这一条链，没有为行数守卫去压缩邻近代码（`panel.py` 一行没碰，本批新增逻辑
  全部落在已有模块里）；`_owner_name()` 与 `_turn_name()` 的分工写进了 docstring（前者只做比较、
  不落路径，所以不做文件名白名单）；模块 docstring 第 5 条、`pin`/`release_stale_pins`/`stage` 的
  docstring 与 `AGENTS.md` 四处说的是同一件事。删掉了 `release_stale_pins` 里对 `pinned_turns()`
  的一次多余读取（改成一次 `_read_state`，同时拿到 pinned 与 owner），没有留下只为一处服务的辅助函数。
  一处刻意的"看起来没用"：`pinned_turns()` 现在不再被生产代码调用（原先唯一的调用点就是本批改掉的
  `release_stale_pins`），但它是模块对外的读接口（`__all__` 里、用例的观测点、`AGENTS.md` 描述的行为），
  没有删——删掉它就没人能一眼读出"这个工作区现在保护了哪几轮"。
- 未提交。工作树里原有的和其它批次产生的无关修改保持原样（`git status` 里那些 M 不是本批的）。

## 性能分析

**缺：实测数字。** 本批改动是 pin 归属判据（`release_stale_pins` 增加 `owner` 过滤 + 一次
`_owner_name()` 归一），报告与工作树里都没有基准脚本或 ms/µs 级测量。稳态开销是否变化**未测**，
不拿「可忽略」代替数字。可复测入口是 §修前红/修后绿 里那两条命令（附件全族 404 passed），
它们只证明行为，不提供性能读数。

## 实机运行记录

- **本机环境**：Windows / Python 3.13.7 / pytest 9.1.0 / Ruff 0.16.6，`QT_QPA_PLATFORM=offscreen`。
- **真实文件 + 真实状态文件的最小复现**（不打窗口）：修前 `release_stale_pins(ws, ["a1"])` 返回
  `('b1',)`，12 轮后 `b1` 目录不存在；修后同一脚本不再撤别人的 pin（§修前红/修后绿 第一条）。
- **真实控件层**：真 `AssistantPanel` + 真 `HarnessLane` + 替身模型/连接，附件全族 **404 passed**。
- **缺**：真实桌面点击、同时开两个真面板打同一工作区、真 `pet-harness` 二进制下的跨会话场景
  （§未验项已列）。这些是没跑，不是「大概没问题」。
