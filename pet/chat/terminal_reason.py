# -*- coding: utf-8 -*-
"""终止原因码：**一个内部状态，一个码**（助手 4.5 收尾批 B2）。

四值 `OUTCOMES`（`completed` / `failed` / `stopped` / `abandoned`）只回答
"这一轮结束了没有"，它回答不了"**以什么方式**结束"：到了工具轮数上限、planner
降级后直接回答、回复被 `max_tokens` 切断、部分动作做成部分没做成——四值都是
`completed`，于是面板只能一律报「完成」（`R0-TERMINAL-VOCABULARY` §5.1 M-2）。

本模块只放**码与优先级**，不放措辞（措辞在 `pet.assistant.terminal_report`）。
两份代码共用一份定义的原因：`pet/chat/providers.py` 是这些事实的**产生方**，
它按架构纪律不 import 助手层（`turn_journal` 模块头部那条"核心 chat 不反向依赖
助手层"），所以码表既不能只放在 `pet/chat/`，也不能只放在 `pet/assistant/`——
放在这里，两边各自 import 同一个对象，`turn_journal` 直接重导出。

三条硬约束：

1. **码只能从既有事实派生**：全部由 `TurnFold` 的既有字段（`generation_code` /
   `stopped_by_user` / `tool_calls[].code` / `completed_tools` / `failed_tools` /
   `open_calls` / `workspace_changed`）与"没发出去的补充条数"算出，不新造
   "通用任务证明器"，也不要求 provider 上报它本来没有的东西。
2. **四值语义不动**：本表与 `OUTCOMES` 正交，旧 journal 记录（没有这些码）
   一律按"只知道是 `completed`"处理。
3. **优先级只有一份**：`TERMINATION_ORDER` 是唯一的裁决顺序，`pick()`（provider
   侧"该写哪个码"）与 `derive_termination()`（读侧"这段事实怎么称呼"）都用它。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 终止原因码
#: 正常回复结束：给完了正文，没有任何降级/失败事实（R0 归类「正常回复结束」）。
REASON_NORMAL_END = "turn_reply_finished"
#: 输出被截断：模型在 `max_tokens` 处被切断（`finish_reason == "length"`），**有正文**。
REASON_OUTPUT_TRUNCATED = "turn_output_truncated"
#: 轮数上限：工具循环走完 `chat_agent_tool_rounds` 轮仍在要工具（R0 N4）。
REASON_ROUNDS_EXHAUSTED = "turn_rounds_exhausted"
#: 时间上限：工具阶段总预算用完，或单个工具超时（R0 N1 / `tool_timeout`）。
REASON_TIME_EXHAUSTED = "turn_time_exhausted"

#: planner 降级：规划请求失败，改成"用已有资料直接回答"（R0 N2 / N3）。
REASON_PLANNER_DEGRADED = "turn_planner_degraded"

# ---------------------------------------------------------------- Harness 预算/形状上限
#
# Harness 的 `budget_exhausted` 终态带八个原始码（`pet-kernel::REASON_CODES_BUDGET`），
# 但只有**三个维度**（`crates/pet-loop/src/progress.rs` 的 `REASON_STALL` /
# `REASON_REPEAT` / `REASON_FAILURES` 是**形状**上限，其余是**花费**上限）。修前产品侧把
# 三个形状上限折叠进既有码，于是用户读到的是假原因：
#
#   budget_repeat_fingerprint   → turn_rounds_exhausted  「轮数上限」
#   budget_no_effective_progress→ turn_pending_plan      「还有未完成项」
#   budget_consecutive_failures → turn_tool_failed       「N 个工具失败」
#   budget_tokens/cost/user_limit → turn_failed          「这一轮没做成」
#   budget_tool_resources       → turn_time_exhausted     「到时间了」
#
# 五条都不成立（`contracts/budget.md` §7 明确**没有**轮数硬线，§2 写明
# `effective_progress` 是停滞计数、§6.5 说 `tool_resources` 表现为排队/拒绝新调用）。
# 所以各自开一格：一个形状上限一个码、一句话。四值不变（预算耗尽仍落 `failed` 终态，
# 由 `harness_projection.OUTCOME_BY_TERMINAL` 决定），变的只是"叫它什么"。
#: **同一个只读调用重复**：`toolName + argumentsDigest + resultDigest` 三元组出现到上限
#: （默认 3 次）就判停。它不是轮数上限——重复几次与跑了几轮没有关系。
REASON_REPEAT_FINGERPRINT = "turn_repeat_fingerprint"
#: **连续没有新证据**（契约 §2 的 `stall` 计数）：连续若干步都没有新文件/新状态/新的
#: 检查结果，于是收尾。它与「还有未完成项要你决定」是两件事：这一档没有待决定的东西。
REASON_NO_PROGRESS = "turn_no_effective_progress"
#: **同一类失败连续出现**（契约 §5 按分类计数）：某一失败分类（工具/服务/权限/判据）
#: 连续到上限。它与「有 N 个工具失败但照常交付」不同：后者说"有一部分没做成"，
#: 这一档说"再试也还是同一条路"。
REASON_CONSECUTIVE_FAILURES = "turn_consecutive_failures"
#: **这一轮的用量预算到顶**：累计 token（`budget_tokens`）、费用（`budget_cost`）或用户
#: 自己设的额度（`budget_user_limit`）用完。三个原始码在用户侧是同一件事（用完了、
#: 该调预算），所以一个产品码；具体是哪一维由原始码在排查详情里说。
REASON_SPEND_EXHAUSTED = "turn_spend_exhausted"
REASON_PARENT_BUDGET_EXHAUSTED = "turn_parent_budget_exhausted"
#: **工具资源占满**（契约 §6.5）：并发在飞操作数到上限，新调用被排队或拒绝。它与
#: 「到时间了」不是一件事——这一档一秒墙钟预算都没花掉。
REASON_TOOL_RESOURCES = "turn_tool_resources_exhausted"

#: 溢出自动恢复（D5）：provider 报"上下文超限"→ 裁剪早期历史 → 重试一次并成功。
#: 它说的是"请求超出了模型窗口，我们压缩之后才答成"，不是"答完了"。
REASON_CONTEXT_RECOVERED = "turn_context_recovered"
#: 多模型降级（D6）：主模型没响应（超时/限流/服务端临时故障）→ 切到配置里的备选并成功。
REASON_MODEL_FALLBACK = "turn_model_fallback"
#: 部分产物：有动作真的做成了，也有动作没做成（R0「工具受限或失败」+ 已写/未写）。
REASON_PARTIAL_ARTIFACTS = "turn_partial_artifacts"
#: 未决计划：没有收口（结果未知的调用 / 工作区变过 / 非用户停下）。
REASON_PENDING_PLAN = "turn_pending_plan"
#: 待用户确认：这一轮结束了，但有补充没进请求，等人决定（R0「待用户动作」）。
REASON_AWAITING_USER = "turn_awaiting_user"
#: 工具受限或失败：有工具失败、没有做成的动作。
REASON_TOOL_FAILED = "turn_tool_failed"
#: 动作被闸门/策略拦下（不是用户拒绝，也不是工具出错）。
REASON_TOOL_DENIED = "turn_tool_denied"
#: 用户自己拒绝了动作（`exec_denied_by_user` 一类）：与"被系统拦下"必须分得开。
REASON_USER_DENIED = "turn_user_denied"
#: 被用户停止：`cancel_requested` 且这一轮没交付成 completed（R0 I-1）。
REASON_USER_STOPPED = "turn_user_stopped"
#: 失败但没有任何更具体的事实（非法终态 / 证据对不上）。
REASON_FAILED = "turn_failed"
#: **无法判定**：这一轮没有任何独立判据判定过（D4.5-A8）。四种事实共用它——提交
#: 没带判据、判据命令不存在、环境不可复现、验证器自身超时/自挂/输出超限。它与
#: :data:`REASON_FAILED`（"判据判过、没通过"）是相反的两句话：一个说"没做成"，
#: 一个说"没人判"，把后者说成前者就是给用户一条假失败。只由 Harness 侧产出
#: （`pet-kernel` 的 `verification_inconclusive`），provider 不写这个码。
REASON_VERIFICATION_INCONCLUSIVE = "turn_verification_inconclusive"
#: **这一轮根本没有判据**（W30-N07 的第五终态 `delivered_unverified` 的唯一允许码，
#: Harness 原始码 `delivered_without_criteria`）：提交里没有声明 VerifySpec，所以从
#: 一开始就不存在"谁判过"这件事，答复照常生成并交付。
#:
#: 它与 :data:`REASON_VERIFICATION_INCONCLUSIVE` 是两句不同的话，**不许压成一个码**：
#: 那一档是"**有**判据、判据自己给不出结论"（判据命令不存在/环境不可复现/验证器自挂），
#: 终态仍是 `failed`；这一档是"提交里没有判据"，终态是第五态 `delivered_unverified`。
#: 压成一个码的后果是落盘的 `reasonCodes` 解释不了终端为什么一半是 `failed`、一半不是
#: ——同一个产品码在同一条臂里对两个终态，读者只能猜。只由 Harness 侧产出，provider
#: 不写这个码。
REASON_DELIVERED_WITHOUT_CRITERIA = "turn_delivered_without_criteria"
#: **装不下**：模型的上下文窗口拒绝了这个请求，有界压缩之后仍然装不下（D4.5-A9）。
#:
#: 它与 :data:`REASON_FAILED`（"别的什么原因失败了"）分开，因为用户要做的事完全不同：
#: 这里是"窗口太小/任务太长/附件太多"，改窗口、改任务或去掉附件就能重来一次；而
#: :data:`REASON_CONTEXT_RECOVERED` 是**同一件事做成了**的说法，两者不许共用一句人话。
#: 只由 Harness 侧产出（`pet-kernel` 的 `context_overflow_unrecoverable`）。
REASON_CONTEXT_OVERFLOW = "turn_context_overflow"
#: **这一轮被中断**：Harness 的流看门狗在规定时间里一个字节都没等到（`stream_idle_timeout`），
#: 于是把这一轮判停。它与 :data:`REASON_FAILED`（"别的什么原因失败了"）分开，因为用户要
#: 做的事不同：这里不该去翻自己的工作，而是"那边没回话"——再发一次、或看一眼网络与模型
#: 服务能不能连上。与 :data:`REASON_TIME_EXHAUSTED` 也不许共用一句：那一档说的是**我们**
#: 用完了自己的时间且已经按已有资料收尾，这一档一个字的答复都还没等到。
#: 只由 Harness 侧产出（看门狗默认关闭，宿主开启试运行后才会出现）。
REASON_STREAM_IDLE = "turn_stream_idle"
#: **状态未知**：终态记录里的原因码**本版本一个也认不出**（更新的 Harness 写的新码、
#: 跨版本混用），或载荷里根本没有 `reasonCodes`（违反契约 L1）。它不是"做成了"，也不是
#: 某一种失败——两者都是在替一个本版本不认识的结局下判断。只由读侧兜底产生，不写盘。
REASON_STATE_UNKNOWN = "turn_state_unknown"

REASONS = frozenset({
    REASON_NORMAL_END, REASON_OUTPUT_TRUNCATED, REASON_ROUNDS_EXHAUSTED,
    REASON_TIME_EXHAUSTED, REASON_PLANNER_DEGRADED, REASON_PARTIAL_ARTIFACTS,
    REASON_PENDING_PLAN, REASON_AWAITING_USER, REASON_TOOL_FAILED,
    REASON_TOOL_DENIED, REASON_USER_DENIED, REASON_USER_STOPPED, REASON_FAILED,
    REASON_CONTEXT_RECOVERED, REASON_MODEL_FALLBACK, REASON_VERIFICATION_INCONCLUSIVE,
    REASON_DELIVERED_WITHOUT_CRITERIA, REASON_CONTEXT_OVERFLOW, REASON_STREAM_IDLE,
    REASON_STATE_UNKNOWN,
    REASON_REPEAT_FINGERPRINT, REASON_NO_PROGRESS, REASON_CONSECUTIVE_FAILURES,
    REASON_SPEND_EXHAUSTED, REASON_TOOL_RESOURCES, REASON_PARENT_BUDGET_EXHAUSTED,
})

#: "这一轮换了条路才做成"的两类恢复事实（D5 压缩重试 / D6 换备选模型）。
#:
#: 它们与 :data:`GENERATION_CODES` 的区别**只在读侧的归类位置**，不是语义：
#: ``derive_termination`` 的硬阶梯只认 ``GENERATION_CODES``（那张表由
#: `pet/assistant/turn_journal.py` 持有），而这两条事实的归类在
#: `pet/assistant/terminal_report.report_for`——**只在没有任何更具体事实**
#: （失败/停止/截断/轮数/时间/planner 降级/工具侧）时，它才是这一轮的结论。
#: 所以它们在 :data:`TERMINATION_ORDER` 里排在任何失败档之后、``REASON_FAILED`` 之前：
#: ``pick()``（写侧）与读侧因此给出同一个答案——**不会是"写下去一个码、界面说另一个"**。
RECOVERY_CODES = frozenset({REASON_CONTEXT_RECOVERED, REASON_MODEL_FALLBACK})

#: **唯一**的裁决顺序（靠前者胜）。两条纪律：
#:
#: * 生成侧的码（截断/轮数/时间/降级）必须全部排在工具侧的码之前——provider 只能
#:   写一个码，写下去的那个码就是读侧会选中的那个，两处不许各判一套；
#: * "谁按下的停止"比"为什么没做完"更靠近用户，所以 `USER_STOPPED` 在最前。
#:
#: :data:`RECOVERY_CODES` 排在**所有失败/拦下/未决事实之后**：它们是"换了条路做成"，
#: 有任何更具体的坏消息时都不该由它们当结论（口径见 `RECOVERY_CODES` 的说明）。
TERMINATION_ORDER = (
    REASON_USER_STOPPED,
    REASON_PARENT_BUDGET_EXHAUSTED,
    REASON_OUTPUT_TRUNCATED,
    REASON_ROUNDS_EXHAUSTED,
    REASON_TIME_EXHAUSTED,
    REASON_PLANNER_DEGRADED,
    # Harness 的预算/形状上限（`budget_exhausted` 那八个原始码，见上面那一节的对照）。
    # 它们排在**工具侧的码之前**：这些是 Harness 判停时自己点名的根因，而工具侧的
    # 拒绝/失败往往正是它们的症状——让症状当结论，用户就又读到一条假原因。
    # 三者之间的先后只影响"一轮同时撞上两个上限"时的措辞（Harness 只报一个触发的码）。
    REASON_NO_PROGRESS,
    REASON_REPEAT_FINGERPRINT,
    REASON_CONSECUTIVE_FAILURES,
    REASON_SPEND_EXHAUSTED,
    REASON_TOOL_RESOURCES,
    REASON_USER_DENIED,
    REASON_TOOL_DENIED,
    REASON_PARTIAL_ARTIFACTS,
    REASON_TOOL_FAILED,
    REASON_AWAITING_USER,
    REASON_PENDING_PLAN,
    REASON_MODEL_FALLBACK,
    REASON_CONTEXT_RECOVERED,
    # 「没人判过」比「判过没通过」更接近用户要的那句话：它是"这一轮的说法没有证据"，
    # 排在 `REASON_FAILED` 之前，任何工具侧/恢复类事实都不会替它当结论。
    REASON_VERIFICATION_INCONCLUSIVE,
    # 第五终态那一句紧挨着它（两档都是"没人判过"，但**不是一个码**）：一个说"有判据、
    # 判据给不出结论"，一个说"根本没有判据"。先后只在两者同时出现时影响措辞，Harness
    # 不会同时报这两个码——第五终态的唯一允许码就是后者。
    REASON_DELIVERED_WITHOUT_CRITERIA,
    REASON_CONTEXT_OVERFLOW,
    # 看门狗判停的这一档同样是"具体失败"，排在泛化的 `REASON_FAILED` 之前：
    # 只要这一轮记着"那边没回话"，就不该让它落成一句没有原因的"没做成"。
    REASON_STREAM_IDLE,
    REASON_FAILED,
    # 「认不出这个码」排在**所有已知事实之后**：只要这一轮还有一条认得出的码，就由它
    # 当结论（混入一个陌生码不该把整条记录说成"不知道"）；一条都认不出时才落到它。
    REASON_STATE_UNKNOWN,
    REASON_NORMAL_END,
)

#: provider 侧**能写下来**的码（生成侧事实）。其余码只由读侧从工具/补充事实派生。
GENERATION_CODES = frozenset({
    REASON_OUTPUT_TRUNCATED, REASON_ROUNDS_EXHAUSTED, REASON_TIME_EXHAUSTED,
    REASON_PLANNER_DEGRADED,
})

# ---------------------------------------------------------------- 工具码分类
#: 时间到限的工具原因码（"预算/超时"叫停，不是工具本身出错）。
TIME_CODES = frozenset({"tool_timeout", "timeout", "exec_timeout"})
#: 用户**自己**拒绝的原因码（"我不想做"）。
USER_DENIED_CODES = frozenset({"denied_by_user", "exec_denied_by_user"})
#: 被闸门/策略拦下的原因码（"系统不让做"）。用户拒绝与系统拦下因此不再共用一批字
#: （R0 §4 I-3）。必须覆盖 `pet.chat.agent_progress.DENIED_CODES`，由
#: `tests/test_assistant_terminal_codes.py::test_the_denied_vocabulary_covers_the_narration_table` 钉住。
TOOL_DENIED_CODES = frozenset({
    "denied",
    "exec_denied_policy",
    "denied_scheduler_disabled",
    "fs_outside_whitelist",
    "fs_outside_workspace",
    "origin_forbidden",
    "no_surface",
    "permission_denied",
    "screen_rate_limited",
    "screen_unsupported_argument",
    # 计划模式的只读闸（`pet/assistant/plan_mode.CODE_READONLY`）：2026-10-31 起播报层
    # 把它归到「被拦下」，这一档必须同时认下它，否则同一件事会被说成"工具出错"。
    "plan_mode_readonly",
})


def pick(codes) -> str:
    """从一组已发生的降级事实里挑出**该写下来的那一个码**（没有就是空串）。

    provider 侧只记一个码（`generation_terminal.code` 是单值字段），挑法必须与读侧
    完全一致：按 :data:`TERMINATION_ORDER` 取第一个命中的。
    """
    present = {str(code or "") for code in codes or ()}
    for code in TERMINATION_ORDER:
        if code in present:
            return code
    return ""


def is_generation_code(code) -> bool:
    """这个码是不是 provider 能写进 `generation_terminal` 的那几种。"""
    return str(code or "") in GENERATION_CODES
