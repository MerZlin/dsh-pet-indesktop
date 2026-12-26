# -*- coding: utf-8 -*-
"""Harness 权威投影 → **界面视图**：正文/思考分流、工具行、码表与摘要（R2-Wiring）。

分工（这是 R2-Wiring 的唯一决定，见 `evidence/45/r2-wiring-report.md`）：

* **折叠（事实）** 只在 `pet.harness_client.projection.SessionProjection`：durable
  去重与顺序、display 覆盖算术与洞判定、终态正文重建与 C5 对账、审批与诊断、迟到
  与重同步。它是连接侧唯一的真相来源，面板 / 气泡 / job / headless 读的都是它。
* **表现（说法）** 在本模块：把那份 canonical 状态翻译成产品原因码表、唯一一句结论行、
  思考折叠偏好、重试额度等"用户该看到什么"，外加两个 dict 形状的出口
  （:meth:`Projection.job_view` 的 job 补丁、:meth:`Projection.panel_view` 的 JSON
  序列化件）；其余一切（正文、终态、核对项、按钮位）都是属性本身，界面直接读属性。

所以本模块**没有**自己的事件折叠：`apply()` 只是把线缆消息转发给 canonical（解析与
去重都在那一层），`snapshot()` 只读 canonical 的输出。同一份事件流不会算出两个正文、
两个终态或两个洞。

契约来源（只读，不在此重定义）：`contracts/ipc-v1.md` §6（三类流量、supersede
算术 C3/C4、终态一致 C5、草稿 C8、revision 与 sequence 各自独立 C10）、
`contracts/events.schema.json`（durable 事件封套与载荷）、
`contracts/turn-lifecycle.md` L4/L5/L6（四视图同 `projectionDigest`——产品这一侧它就是
`Projection.projection_digest`，`job_view` 原样带出；job 的 `progressState` 必须是
`ended`）。码表取 `pet.chat.terminal_reason`，措辞取
`pet.assistant.terminal_report`：同一个内部状态只有一处码、一处措辞。

三条纪律：

1. **durable 是事实，display 是投影。** 正文只取 canonical 重建出来的那一份（C5/C8）；
   `complete=false` 的 display 文本是草稿，可以显示、不得升格为答案。有洞时
   canonical 会给 `stale`，本模块只把"哪条流在补"如实带出去。
2. **一个回合，一处结论。** `summary` / `reason_codes` / `projection_digest` 只在
   :meth:`HarnessProjection.snapshot` 里算一次，状态行、气泡、job 记录读的都是同一份
   属性（`job_view` 是唯一的 dict 副本），三处不许各写一套（L5 的可执行含义：视图
   自己算一遍码表就会漂）。
3. **迟到与重复只入审计。** 重复与迟到的判定在 canonical；本模块把它们翻译成界面
   的 `issues` 与 `audit`，不改正文、不改终态、不改 job 状态。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Mapping

from . import artifacts as artifacts_mod
from . import jobs as jobs_mod
from . import plan_mode as plan_mode_mod
from . import terminal_report
from ..chat import terminal_reason as reason
from ..harness_client import projection as canonical
from ..harness_client.projection import SessionProjection, StreamState, apply_wire

# ---------------------------------------------------------------- 三类流量
#: display 的三条流（`ipc.schema.json::displayEventFrameParams.stream`）：正文、
#: 思考、工具输出各有一条 revision 计数，互不比较（C10）。
STREAM_ANSWER = canonical.STREAM_ANSWER
STREAM_REASONING = canonical.STREAM_REASONING
STREAM_TOOL = canonical.STREAM_TOOL
STREAMS = canonical.KNOWN_STREAMS

#: 五值终态（`turn-lifecycle.schema.json::terminalState`，2026-11-17 W30-N07）：
#: `delivered_unverified` 是第五态，只回答一件事——**答复已交付**。它不证明任务目标
#: 达成、不证明事实正确、不证明产物合格，所以既不是 `completed` 的弱化写法，也不是
#: "部分完成/中断"的替身；`completed` 继续专指独立验证通过。没有第六种状态。
TERMINAL_COMPLETED = "completed"
TERMINAL_FAILED = "failed"
TERMINAL_CANCELLED = "cancelled"
TERMINAL_BUDGET = "budget_exhausted"
#: 第五态（`delivered_without_criteria` 唯一允许码）：提交时没声明 VerifySpec、答复
#: 正常生成并持久化交付、无取消/预算/执行错误/未决副作用。
TERMINAL_DELIVERED_UNVERIFIED = "delivered_unverified"
TERMINAL_STATES = frozenset({
    TERMINAL_COMPLETED, TERMINAL_FAILED, TERMINAL_CANCELLED, TERMINAL_BUDGET,
    TERMINAL_DELIVERED_UNVERIFIED,
})

PHASE_IDLE = "idle"
PHASE_RUNNING = "running"
PHASE_TERMINAL = "terminal"

#: `projectionPayload.progressState`。面板/气泡/job 落地时只许这两个值之一，
#: "还在组织回答" 正是 L6 要挡的 `prj-job-running`。
PROGRESS_RUNNING = "running"
PROGRESS_ENDED = "ended"

# ---------------------------------------------------------------- 交付 / 核验
#: 交付口径（W9-UX / Astra 裁决 6）：`terminal_state` 说的是五态之一（`TERMINAL_STATES`，
#: 含第五态 `delivered_unverified`），界面要说"交出了什么"。
DELIVERY_ANSWERED = "answered"
DELIVERY_DELIVERED = "delivered"
DELIVERY_FAILED = "failed"
DELIVERY_CANCELLED = "cancelled"
DELIVERY_PARTIAL = "partial"

#: 核验口径：`verified`（判据判过且成立）/ `unverified`（**没人判过**）/ `failed`（判过不成立）。
VERIFICATION_VERIFIED = "verified"
VERIFICATION_UNVERIFIED = "unverified"
VERIFICATION_FAILED = "failed"

# ---------------------------------------------------------------- 事件类别
CATEGORY_USER_INTENT = "user_intent"
CATEGORY_MODEL_MESSAGE = canonical.MODEL_MESSAGE_CATEGORY
CATEGORY_TOOL_CALL = "tool_call"
CATEGORY_TOOL_RESULT = "tool_result"
CATEGORY_OPERATION_TRANSITION = "operation_transition"
CATEGORY_PERMISSION_DECISION = canonical.PERMISSION_DECISION_CATEGORY
CATEGORY_CONTEXT_COMPACTION = "context_compaction"
CATEGORY_BRANCH = "branch"
CATEGORY_VERIFICATION = "verification_evidence"
CATEGORY_DELIVERY = "delivery"
CATEGORY_TURN_TERMINAL = canonical.TERMINAL_CATEGORY

# ---------------------------------------------------------------- 投影问题码
#: 投影**自己**的问题码（不是回合原因码）。它们说"这份投影现在能不能信"，
#: 与"这一轮怎么结束的"是两件事，所以不进 `reason_codes`、不进终态摘要。
#: 线缆层能判定的那几个（重复/迟到/异身份/洞/坏摘要/诊断带正文/重同步）字面量由
#: canonical 定义，本模块只复用 —— 一套词，两处不各写一遍。
ISSUE_DISPLAY_GAP = canonical.AUDIT_DISPLAY_GAP
ISSUE_DISPLAY_DIGEST = canonical.AUDIT_DISPLAY_DIGEST
ISSUE_DIAGNOSTIC_TEXT = canonical.AUDIT_DIAGNOSTIC_TEXT
ISSUE_DUPLICATE = canonical.AUDIT_DUPLICATE
ISSUE_LATE = canonical.AUDIT_LATE
ISSUE_RESYNC = canonical.AUDIT_RESYNC
ISSUE_FOREIGN = canonical.AUDIT_FOREIGN
ISSUE_UNKNOWN = canonical.AUDIT_UNKNOWN
ISSUE_SEQUENCE_GAP = canonical.AUDIT_SEQUENCE_GAP
#: 下面三条是**表现层**的一致性结论（canonical 给的是事实，不是说法）。
ISSUE_DISPLAY_TEXT = "display_text_mismatch"
ISSUE_ANSWER_MISSING = "durable_answer_text_missing"
ISSUE_TERMINAL_CONTRADICTION = "terminal_contradiction"

#: 审计上限：投影是旁路，畸形流不许把界面撑爆。
AUDIT_LIMIT = canonical.AUDIT_LIMIT
#: **展示**窗口（`Projection.tools` 最多几行）。它只裁屏上的行，**不裁事实**：
#: 待核对项、已核对记录、结论行的计数一律从完整操作集合算（H0-F07）。把展示上限
#: 当成事实上限的后果是核对门失真——早期 unknown 操作被挤出窗口，`can_continue`
#: 就由"被裁掉之后剩下的那一份"放行。
MAX_TOOL_ROWS = 64

# ---------------------------------------------------------------- 工具状态
#: `payloadOperationTransition` 的状态序列（intent → … → committed）。
# ---------------------------------------------------------------------------
# 计划（X12）：分支日志里最后一次 `plan.update` 的输出
# ---------------------------------------------------------------------------
#
# 计划只有一份事实：模型写下它那一次工具结果的输出字节。Rust 侧 `plan.update` 的输出
# 就是 canonical 快照 `{"items":[{"id","text","status"}]}`，它作为普通 tool_result 落在
# 分支日志里。于是界面、本轮上下文与重启恢复读的都是**同一份日志**，不再有第二份
# 磁盘账本（旧的 `pet/assistant/plan.py` 那条路在 Harness 引擎下已停）。
#
# 两条纪律：
# * **读不出来就说读不出来**：有一条 `plan.update` 但输出读不到/不是合法快照时，这里
#   给一个带 ``error`` 的快照，而不是静默当成"没有计划"——后者会让界面消失一份模型确实
#   写过的计划，且没有任何人知道为什么；
# * **完成是模型自述**：`completion == "all_completed_by_model"` 时 ``basis`` 恒为
#   ``model_claim``。计划把每一项都标完成，不是这一回合完成与否的证明（B13）。

PLAN_TOOL = "plan.update"
PLAN_COMPLETION_BASIS = "model_claim"
PLAN_STATUS_PENDING = "pending"
PLAN_STATUS_IN_PROGRESS = "in_progress"
PLAN_STATUS_COMPLETED = "completed"
PLAN_STATUSES = (PLAN_STATUS_PENDING, PLAN_STATUS_IN_PROGRESS, PLAN_STATUS_COMPLETED)
#: 计划的界**不在这里**：`plan.update` 的答案带 `limits`（maxItems / maxItemChars /
#: maxIdChars），由引擎声明、产品照读（见 `parse_plan_snapshot`）。抄一份 50/400 到产品里，
#: H 一改界这里就按旧界拒（或接受）计划，而且两边都不会红。

LINE_BREAK = "\n"

#: 计划状态（Rust）→ 待办控件词表（旧账本 `pet.assistant.plan.STATUSES`）。
#: 只有 `completed`/`done` 这一对在真的换词，另两个本来就同名。
#: `tests/test_assistant_harness_plan_context.py` 用两个词表的**自身常量**校验这条映射，
#: 任何一边改词都会在那里红，而不是让界面静默少一行。
TODO_STATUS = {
    PLAN_STATUS_PENDING: PLAN_STATUS_PENDING,
    PLAN_STATUS_IN_PROGRESS: PLAN_STATUS_IN_PROGRESS,
    PLAN_STATUS_COMPLETED: "done",
}

STATUS_MARKS = {
    PLAN_STATUS_PENDING: "[ ]",
    PLAN_STATUS_IN_PROGRESS: "[~]",
    PLAN_STATUS_COMPLETED: "[x]",
}


@dataclass(frozen=True)
class PlanItem:
    """计划里的一条。`status` 只允许三值，别的值不猜。"""

    id: str
    text: str
    status: str

    def line(self) -> str:
        return f"{STATUS_MARKS.get(self.status, '[?]')} {self.id} {self.text}"


@dataclass(frozen=True)
class PlanSnapshot:
    """一份计划快照，以及它是从哪条记录读来的。

    ``event_id`` / ``sequence`` 是**出处**：界面与上下文都该能说"这一份来自日志第几条"，
    否则两份快照冲突时没人能判断谁新。``error`` 非空表示这条记录存在但读不成快照。
    """

    items: tuple = ()
    event_id: str = ""
    sequence: int = 0
    error: str = ""
    #: 引擎在这份快照里声明的界（原样，引擎拼写：maxItems / maxItemChars / maxIdChars）。
    #: `None` = 旧引擎没声明——**不是**"用当前数字"，读的人不许替它补。
    limits: dict | None = None
    turn_id: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    def counts(self) -> dict:
        counts = {"total": len(self.items), "pending": 0, "inProgress": 0, "completed": 0}
        for item in self.items:
            if item.status == PLAN_STATUS_PENDING:
                counts["pending"] += 1
            elif item.status == PLAN_STATUS_IN_PROGRESS:
                counts["inProgress"] += 1
            elif item.status == PLAN_STATUS_COMPLETED:
                counts["completed"] += 1
        return counts

    def completion(self) -> str:
        """``empty`` / ``remaining`` / ``all_completed_by_model`` —— 三值，不多不少。"""
        if not self.ok:
            return "unreadable"
        if not self.items:
            return "empty"
        counts = self.counts()
        if counts["completed"] == counts["total"]:
            return "all_completed_by_model"
        return "remaining"

    def basis(self) -> str:
        """完成声明的依据。恒为 ``model_claim``：计划不是证明。"""
        return PLAN_COMPLETION_BASIS

    def open_items(self) -> tuple:
        """未完成的项（待办 + 进行中），按计划顺序。"""
        return tuple(
            item for item in self.items
            if item.status in (PLAN_STATUS_PENDING, PLAN_STATUS_IN_PROGRESS)
        )

    def as_todo_items(self) -> list:
        """同一份条目，换成待办控件用的三值词表（`plan.STATUSES`）。

        Rust 侧的计划状态是 ``completed``，底栏那个控件（`plan_view.PlanTodoView`）
        用的旧账本词表是 ``done``，两者只有这一个交点。**在这里换一次**，而不是让控件
        两套都认：控件认两个词，就永远分不清"状态不认识的条目"和"合法状态"。
        """
        return [
            {"id": item.id, "text": item.text, "status": TODO_STATUS.get(item.status, "")}
            for item in self.items
            if item.status in TODO_STATUS
        ]

    def as_dict(self) -> dict:
        return {
            "items": [
                {"id": item.id, "text": item.text, "status": item.status}
                for item in self.items
            ],
            "counts": self.counts(),
            "completion": self.completion(),
            "completionBasis": self.basis(),
            "limits": self.limits,
            "eventId": self.event_id,
            "sequence": int(self.sequence or 0),
            "error": self.error,
        }


def _plan_limits(raw):
    """引擎声明的界 → `(dict | None, 问题)`；`(None, "")` = 旧引擎没声明（**不猜**）。

    形状与 H 的 `PlanLimits` 逐字对齐（camelCase 三整数）。声明了却读不懂是**坏快照**，
    不是"没声明"——把前者当后者，坏数据就会被当成一份没有界的计划画出来。
    """
    if raw is None:
        return None, ""
    if not isinstance(raw, dict):
        return None, "这份计划的 limits 不是对象"
    limits = {}
    for wire in ("maxItems", "maxItemChars", "maxIdChars"):
        value = raw.get(wire)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return None, f"这份计划的 limits.{wire} 不是正整数"
        limits[wire] = value
    return limits, ""


def parse_plan_snapshot(text, *, event_id: str = "", sequence: int = 0):
    """快照文本 → :class:`PlanSnapshot`（严格：字段不全就是读不成，不猜）。

    与 Rust 侧 `Plan::parse` 同一套判据：``items`` 必须是数组，每项只允许
    ``id``/``text``/``status``，``status`` 三值之一，``text`` 非空。
    """
    def fail(reason: str):
        return PlanSnapshot(
            items=(), event_id=str(event_id or ""),
            sequence=int(sequence or 0), error=reason)

    if text is None:
        return fail("这条计划记录的输出读不到")
    raw = text.decode("utf-8", "replace") if isinstance(text, (bytes, bytearray)) else str(text)
    if not raw.strip():
        return fail("这条计划记录的输出是空的")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as error:
        return fail(f"这条计划记录的输出不是 JSON：{error}")
    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        return fail("这条计划记录的输出没有 items 数组")
    items = []
    limits, problem = _plan_limits(value.get("limits"))
    if problem:
        return fail(problem)
    if limits is not None and len(value["items"]) > limits["maxItems"]:
        return fail(f"计划项超过引擎声明的 {limits['maxItems']} 条")
    for position, entry in enumerate(value["items"]):
        if not isinstance(entry, dict):
            return fail(f"第 {position + 1} 项不是对象")
        status = str(entry.get("status") or "")
        if status not in PLAN_STATUSES:
            return fail(f"第 {position + 1} 项的状态 {status!r} 不是三值之一")
        text_value = str(entry.get("text") or "").strip()
        if not text_value:
            return fail(f"第 {position + 1} 项没有文本")
        if limits is not None and len(text_value) > limits["maxItemChars"]:
            return fail(f"第 {position + 1} 项文本超过引擎声明的 {limits['maxItemChars']} 字")
        items.append(PlanItem(
            id=str(entry.get("id") or position + 1),
            text=text_value,
            status=status,
        ))
    return PlanSnapshot(
        items=tuple(items),
        event_id=str(event_id or ""),
        sequence=int(sequence or 0),
        error="",
        limits=limits,
    )


def render_plan_block(snapshot) -> str:
    """一段计划事实（调用方再用【不可信内容】信封套起来）。

    出处写在第一行：读者要能区分"这一份来自本分支日志第 N 条"和"某处注入的一句话"。
    """
    if snapshot is None:
        return ""
    if not getattr(snapshot, "ok", False):
        return (f"【当前计划】读不成计划快照：{getattr(snapshot, 'error', '') or '未知原因'}。"
                "不要假设计划是空的，也不要把上一次的条目当成现在这样。")
    items = tuple(getattr(snapshot, "items", ()) or ())
    if not items:
        return "【当前计划】本轮自己写下的计划是空的（没有任何条目）。"
    counts = snapshot.counts()
    lines = [
        f"【当前计划】你在本分支日志第 {int(getattr(snapshot, 'sequence', 0) or 0)} 条"
        f"（{getattr(snapshot, 'event_id', '') or '-'}）写下的最后一份计划，"
        f"共 {counts['total']} 项：完成 {counts['completed']} · 进行中 "
        f"{counts['inProgress']} · 待办 {counts['pending']}。",
    ]
    lines.extend(item.line() for item in items)
    if snapshot.completion() == "all_completed_by_model":
        lines.append(
            "全部标为完成只是你自己先前的声明，不是这一回合完成与否的证明；"
            "证据由工具结果与验证判据决定（完成依据：model_claim）。")
    return LINE_BREAK.join(lines)


TOOL_STATE_INTENT = "intent"
TOOL_STATE_AUTHORIZED = "authorized"
TOOL_STATE_STARTED = "started"
TOOL_STATE_COMMITTED = "committed"
TOOL_STATE_UNKNOWN = "unknown"
TOOL_STATE_RECONCILED = "reconciled"
RUNNING_TOOL_STATES = frozenset({TOOL_STATE_INTENT, TOOL_STATE_AUTHORIZED, TOOL_STATE_STARTED})

#: 唯一的"人说过话"标记（`events.schema.json` 的 `reconcile.attestation`）。
ATTESTATION_USER = "user_attested"
OUTCOME_UNKNOWN = "outcome_unknown"

#: `payloadToolResult.media[].visionBasis` 的第二种取值：真 image part 带不了这些字节
#: （太大的图只留下点名路径的占位）。它不是"没缩放"，而是"根本没送出去"。
VISION_BASIS_NONE = "none"

#: 审批四态（`payloadPermissionDecision.approval.responseKind`）+「还在等你点」。
APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_DENIED = "denied"
APPROVAL_EXPIRED = "expired"
APPROVAL_CANCELLED = "cancelled"

# ---------------------------------------------------------------- 码表
#: Harness 原因码 → 产品原因码（`pet.chat.terminal_reason`）。这份表存在的理由：
#: 契约把码表按终态封闭（`pet-kernel::REASON_CODES_*`），产品侧只有
#: `turn_reply_finished` 这一套；两套必须在这里对上，界面才不会出现第二套说法。
#:
#: 只做**能对上**的映射：`parent_cancelled` / `owner_destroyed` 不是"用户自己按的
#: 停止"，映射成 `turn_user_stopped` 会说假话，一律落 `turn_failed`；原始码与
#: detail 始终原样保留在 `harness_reason_codes` 里，供 tooltip 说清到底发生了什么。
HARNESS_REASON_MAP = {
    "completed_verified": reason.REASON_NORMAL_END,
    "length_limit_exhausted": reason.REASON_OUTPUT_TRUNCATED,
    # 只有思考没有正文、又撞上输出上限：用户看到的现象与"被截断"是同一件事
    # （没有可读的答案），产品侧最近的档就是 `turn_output_truncated`。
    "reasoning_only_no_text": reason.REASON_OUTPUT_TRUNCATED,
    # 产品码保留既有失败分类；Harness 的可见细分由 _summary 读取原始原因。
    "finalization_timeout": reason.REASON_FAILED,
    "provider_error": reason.REASON_FAILED,
    "empty_response": reason.REASON_FAILED,
    "storage_busy": reason.REASON_FAILED,
    "verification_failed": reason.REASON_FAILED,
    # 判据判过、不成立 ≠ 没人判过（D4.5-A8）。后者落到"这一轮没做成"就是假失败：
    # 用户的回答从没被检查过，说它失败等于替一个不存在的判据下结论。
    "verification_inconclusive": reason.REASON_VERIFICATION_INCONCLUSIVE,
    # 第五终态的唯一允许码（W30-N07）：**提交里没有判据**——不是"判据给不出结论"，
    # 是一开始就没有判据，所以它有自己的产品码。与上面那一格共用一个码的后果是
    # 落盘的 `reasonCodes` 解释不了终态（同一个码一会儿 `failed`、一会儿
    # `delivered_unverified`），而这两档用户要做的事不同：那一档该去查验证器/环境，
    # 这一档就是"这一轮没人判过"。措辞只有一句（`terminal_report._TEXTS`，与第五态
    # 的状态行同一个常量），终端口径仍由 `delivered_unverified_*` 给。
    "delivered_without_criteria": reason.REASON_DELIVERED_WITHOUT_CRITERIA,
    "tool_policy_denied": reason.REASON_TOOL_DENIED,
    # 超窗装不下（D4.5-A9）：与"这一轮没做成"分开说——用户要改的是窗口/任务长度/附件，
    # 而且这一轮**真的交付了**已经成立的部分（`partialResultsRef`）。
    "context_overflow_unrecoverable": reason.REASON_CONTEXT_OVERFLOW,
    # 流看门狗判停（`stream_idle_timeout`，宿主开启试运行后才出现）：**网络那头没回话**，
    # 与"我们自己到点了"（`budget_wall_clock` → 时间用尽）不是同一件事，与"别的什么原因
    # 失败了"（`REASON_FAILED`、`system_timeout`）也不共用一句——那一档只说结局，说不出
    # 用户该做什么。产品侧因此有自己的一档措辞（`turn_stream_idle`）。
    "stream_idle_timeout": reason.REASON_STREAM_IDLE,
    # 副作用是否发生未知：产品侧"结果未知的调用"就是 `turn_pending_plan`。
    "side_effect_unknown_unresolved": reason.REASON_PENDING_PLAN,
    "interrupted_by_restart": reason.REASON_FAILED,
    "internal_error": reason.REASON_FAILED,
    "user_cancelled": reason.REASON_USER_STOPPED,
    "parent_cancelled": reason.REASON_FAILED,
    "owner_destroyed": reason.REASON_FAILED,
    # 看门狗叫停：不是用户按的停止，也不是"到点收尾"，就是没做成。
    "system_timeout": reason.REASON_FAILED,
    # 取消已受理但还没静止。它常常与 `owner_destroyed` 一起出现（进程没了，
    # 没人能证明静止），映射成"用户停下"会把"进程被杀"说成"你要我停的"，
    # 所以只保留"还有未完成项"这一档；谁按的停止由 `user_cancelled` 自己说。
    "quiescence_pending": reason.REASON_PENDING_PLAN,
    "budget_tokens": reason.REASON_SPEND_EXHAUSTED,
    "budget_wall_clock": reason.REASON_TIME_EXHAUSTED,
    "budget_cost": reason.REASON_SPEND_EXHAUSTED,
    "budget_user_limit": reason.REASON_SPEND_EXHAUSTED,
    "budget_parent_exhausted": reason.REASON_PARENT_BUDGET_EXHAUSTED,
    # 形状上限那三个原始码（`crates/pet-loop/src/progress.rs`）各走自己那一格。修前它们
    # 折叠进「轮数上限」/「还有未完成项」/「N 个工具失败」，三条都不是 Harness 判停的
    # 理由：`contracts/budget.md` §7 写明没有轮数硬线（`productRoundCap` 结构上只能是
    # null），§2 写明 `effective_progress` 数的是**停滞**不是成功，§5 的连续失败是
    # **按分类**计的。一句话说错，用户就会去改一个不存在的设置。
    "budget_repeat_fingerprint": reason.REASON_REPEAT_FINGERPRINT,
    "budget_consecutive_failures": reason.REASON_CONSECUTIVE_FAILURES,
    "budget_no_effective_progress": reason.REASON_NO_PROGRESS,
    # 并发上界（契约 §6.5）：表现为"排队/拒绝新调用"，一秒墙钟都没花，不能说"到时间了"。
    "budget_tool_resources": reason.REASON_TOOL_RESOURCES,
}

HARNESS_TERMINAL_SUMMARIES = {
    "finalization_timeout": "最后一步超时，没能说完",
    "system_timeout": "等待超时，这一轮已停下",
    "provider_error": "模型服务商未能正常响应",
    "budget_user_limit": "这一轮的请求次数已达上限",
    "budget_tokens": "这一轮的 token 已达上限",
}
HARNESS_TIMEOUT_CODES = ("finalization_timeout", "provider_error")
ARTIFACTS_VERIFIED_NOTE = "产物已核对"

#: 终态 → 产品四值 `OUTCOMES`（`pet.assistant.turn_journal`）。预算耗尽在产品
#: 侧没有独立一档：它是"没做成"，用原因码说清是哪一种预算，而不是新造结局。
#:
#: 第五态 `delivered_unverified` **刻意不在表里**：产品四值（completed / failed /
#: stopped / abandoned）没有一个能诚实表达"已交付但没被核验"——落 `failed` 就是把用户
#: 的答复判成失败（裁决 §5 明确禁止），落 `completed` 是伪称验证通过（更糟）。所以它是
#: ``""``（"不属于四值"），与 `progress_state = ended` + `verification_status =
#: unverified` 一起构成这一档的机器事实。
OUTCOME_BY_TERMINAL = {
    TERMINAL_COMPLETED: "completed",
    TERMINAL_FAILED: "failed",
    TERMINAL_CANCELLED: "stopped",
    TERMINAL_BUDGET: "failed",
}

#: 终态 → job 记录状态（`pet.assistant.jobs.STATUS_*`，一套词不另造）。
#:
#: 第五态映射成 **job 自己的中性终止状态**（不是 `done`、不是 `failed`）：漏映射会
#: 落到 `job_view()` 的缺省 `STATUS_FAILED`，界面随即把"已答复、未核验"染成失败红。
#:
#: 这张表只说**终态**这一格；"`failed` 终态里有一档不是失败"的那个例外在
#: :meth:`Projection._job_status`（`failed · verification_inconclusive` 借同一个中性
#: 状态），不在这里按终态另开一行——那样会让 `failed` 这一格自相矛盾。
JOB_STATUS_BY_TERMINAL = {
    TERMINAL_COMPLETED: jobs_mod.STATUS_DONE,
    TERMINAL_FAILED: jobs_mod.STATUS_FAILED,
    TERMINAL_CANCELLED: jobs_mod.STATUS_CANCELLED,
    TERMINAL_BUDGET: jobs_mod.STATUS_FAILED,
    TERMINAL_DELIVERED_UNVERIFIED: jobs_mod.STATUS_DELIVERED_UNVERIFIED,
}

#: 活动行（job.note / 气泡副标题）。**终态一律空串**：`progressState=ended` 的
#: 那一份记录不许还写着"正在组织回答"（L6）。
NOTE_THINKING = "正在思考"
NOTE_ANSWERING = "正在写回答"
NOTE_APPROVAL = "正在等你的确认"
NOTE_CANCELLING = "正在停下"
NOTE_REVIEWING = "正在核对结果"
#: 工具在跑时的活动行（W9-UX §3.3）。修前这一刻写的是 `NOTE_ANSWERING`——状态行说
#: "正在写回答"，而事实是模型在等一个命令行跑完。用户按这句话判断"还要不要等"，
#: 说错就等于让他白等或早停。
NOTE_TOOL_RUNNING = "正在调用工具"

#: 工具在跑、但**跑的是"问人"**（W75-G5 第 5 项，真机不通过）。`user.ask` 进
#: `USER_WAIT_TOOLS` 之后，这一格说的是"在等你"，不是"在调工具"：真机上提问卡已经
#: 上屏、停止键亮着，状态行却写 `正在调用工具 · user.ask…（已截断）`——用户看不出该
#: 做什么，只看出它在干活。这一句只说"在等你"，不编秒数（截止时间在提问卡那一侧，
#: `harness_lane` 会把它写进状态行）。
NOTE_WAITING_ANSWER = "正在等你的回答"

#: 这一轮在跑，但**一条流、一件工具都还没来**：那一刻的事实是"在等模型"。
#: 修前这里写 `NOTE_THINKING`（"正在思考"）——模型一个字节都还没吐，那是替用户编了一个
#: 阶段名，属于"假进度"。
NOTE_WAITING_MODEL = "正在等模型"

#: **跑起来就是"在等人"的工具**（不是"在干活"）。表里只放 Harness 注册过的、语义上
#: 阻塞在用户身上的工具；没有登记的一律按普通工具说（不替它编一个"在等你"）。
USER_WAIT_TOOLS = frozenset({"user.ask"})

#: Harness 工具名 → 产品动作名（H0-F09）。表里只放 `crates/pet-tools/src` **注册过的**
#: 那些名字；没登记的工具**原样写工具名**，不替它编一个中文动词（编出来的动词就是
#: 在替用户下"它做了什么"的结论）。产品措辞沿用 `pet.chat.agent_progress.TOOL_SPECS`
#: 的动作名口径（"读取文件/查看目录/写文件/跑命令"），免得同一件事在播报与卡片里
#: 各有一套说法。
TOOL_LABELS = {
    "fs.read": "读取文件",
    "fs.list": "查看目录",
    "fs.glob": "查找文件",
    "fs.search": "检索内容",
    "fs.write": "写文件",
    "fs.edit": "改文件",
    "doc.read": "读取文档",
    "doc.replace": "改文档",
    "exec.run": "跑命令",
}

#: 结果错误类 → 人话（`payloadToolResult.errorClass` 的闭集，一个不多一个不少）。
ERROR_CLASS_LABELS = {
    "timeout": "超时",
    "cancelled": "已取消",
    "permission_denied": "没有权限",
    "not_found": "找不到",
    "invalid_input": "参数不对",
    "resource_exhausted": "资源不够",
    "external_error": "外部错误",
    "internal_error": "内部错误",
    "unknown": "原因未明",
}

#: 结果四值 → 人话（`payloadToolResult.outcome`）。`outcome_unknown` 说的是"可能做了
#: 可能没做"，**不是**"没做成"，所以它单独一句。
OUTCOME_LABELS = {
    "succeeded": "完成",
    "failed": "失败",
    "not_started": "没执行",
    "cancelled_quiescent": "已停下",
    OUTCOME_UNKNOWN: "结果未知",
}


# ---------------------------------------------------------------- 小工具
def _human_bytes(count) -> str:
    """字节数的人话（1024 进制）：`398 KB` / `2.96 MB`。0 或未知 → 空串。

    行内写 `407552 字节` 等于把换算交给用户；精确值仍在展开明细里，这里只负责那句
    人话。**不写 0**：`bytes` 缺席与"确实是 0 字节"在界面上是一句话，就都不写。
    """
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        return ""
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        shown = f"{count / 1024:.0f} KB"
        return shown if shown != "1024 KB" else f"{count / (1024 * 1024):.2f} MB"
    return f"{count / (1024 * 1024):.2f} MB"


def _cjson_digest(value) -> str:
    """`g1-cjson-v1` 摘要：sort_keys + 紧凑分隔符 + UTF-8（契约 L4）。"""
    canon = json.dumps(value, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(canon).hexdigest()


def read_output_pages(row, reader, *, offset: int = 0, page_bytes: int = 8192,
                      pages: int = 2) -> tuple[str, int]:
    """按受作用域保护的 `outputRef` 分页读一段完整输出 → ``(文本, 下一段偏移)``。

    唯一的分页实现（H0-B19）：面板的「详情」按钮（`cards.StepBar.reveal_tool_output`）
    与 headless 侧的预览（`harness_lane.tool_output_preview`）都走它，两处不会漂成
    两种读法。三条纪律：

    * **没有引用就没有读口**：`output_ref` 为空直接返回 ``("", offset)``——不许凭一条
      摘要去猜别的内容；
    * `reader(digest, offset=..., max_bytes=...)` 是调用方给的读口（生产里就是
      `HarnessClient.read_blob` → `blob.read`，作用域由服务端判）；
    * 读失败原样抛给调用方（"读不出来"要能说出来，静默给空串就是把失败画成没有更多）。
    """
    digest = str((dict(getattr(row, "output_ref", {}) or {})).get("digest") or "")
    if not digest or reader is None:
        return "", offset
    step = max(1, int(page_bytes or 1)) * max(1, int(pages or 1))
    chunk = str(reader(digest, offset=int(offset), max_bytes=step) or "")
    if not chunk:
        return "", int(offset)
    return chunk, int(offset) + step


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == int(value):
        return int(value)
    return None


def specific_terminal_summary(terminal: str, primary: str, entries, verification: str = "", *,
                              body: str | None = None) -> str:
    """Precise Harness conclusion; empty when the shared product wording is sufficient."""
    if terminal == TERMINAL_BUDGET:
        limit = terminal_report.budget_limit_for(primary)
        if not limit:
            return ""
        if primary == reason.REASON_SPEND_EXHAUSTED:
            for entry in entries:
                if entry.get("code") in ("budget_user_limit", "budget_tokens"):
                    limit = HARNESS_TERMINAL_SUMMARIES[entry["code"]]
                    break
        return terminal_report.budget_summary(limit, has_answer=body is None or bool(body.strip()))
    if terminal == TERMINAL_CANCELLED:
        eligible = ("system_timeout",)
    elif terminal == TERMINAL_FAILED and primary in (
        reason.REASON_FAILED, reason.REASON_OUTPUT_TRUNCATED,
    ):
        eligible = HARNESS_TIMEOUT_CODES
    else:
        return ""
    for entry in entries:
        code = entry.get("code")
        if code not in eligible:
            continue
        text = HARNESS_TERMINAL_SUMMARIES[code]
        if code == "provider_error":
            detail = str(entry.get("detail") or "").lower()
            if any(hint in detail for hint in ("timeout", "timed out", "request cap")):
                text += "，请求超时"
            elif detail and verification != VERIFICATION_VERIFIED:
                continue  # Non-timeout provider errors keep their existing recovery behavior.
        if code in HARNESS_TIMEOUT_CODES and verification == VERIFICATION_VERIFIED:
            text += f" · {ARTIFACTS_VERIFIED_NOTE}"
        return text
    return ""


def delivery_has_empty_body(events, turn_id: str, terminal_sequence: int) -> bool:
    for event in reversed(events):
        if (event.category == CATEGORY_DELIVERY and event.identity.turn_id == turn_id
                and event.sequence < terminal_sequence):
            ref = event.payload.get("contentRef")
            return isinstance(ref, Mapping) and _as_int(ref.get("totalBytes")) == 0
    return False


def terminal_reason_details(entries) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(entry["detail"]) for entry in entries if entry.get("detail")))


def terminal_independently_verified(events, turn_id: str, sequence: int, verification_id) -> bool:
    """Trust only evidence for the terminal's own verification, before settlement."""
    if not verification_id:
        return False
    for event in reversed(events):
        if (event.category == CATEGORY_VERIFICATION
                and event.identity.turn_id == turn_id
                and event.sequence < sequence
                and event.payload.get("verificationId") == verification_id):
            return (event.payload.get("verdict") == VERIFICATION_VERIFIED
                    and event.payload.get("verifierIndependence") in {"separate_process", "separate_host"})
    return False


def product_reason_codes(harness_codes) -> tuple[str, ...]:
    """Harness 原因码数组 → 产品原因码（主码在前，其余按首次出现去重保序）。

    主码用 `terminal_reason.pick()` 挑（那是产品唯一的裁决顺序），因此面板、
    job、气泡不会对"这一轮主要是被哪件事定性的"给出两种答案。
    修复前录下的回合只认 `provider_error` 下的完整父预算拒绝原文；新回合直接走
    `budget_parent_exhausted`。这只改变产品码，不改变原封套或终态。
    """
    raw = []
    mapped = []
    for entry in harness_codes or ():
        code = str((entry or {}).get("code") or "") if isinstance(entry, dict) else str(entry or "")
        if code:
            raw.append(code)
        if (code == "provider_error" and isinstance(entry, dict)
                and entry.get("detail") == "RequestRejected: parent budget: the task budget is spent: "
                "1 more request(s) were wanted, 0 left in the pool"):
            code = "budget_parent_exhausted"
        product = HARNESS_REASON_MAP.get(code)
        if product and product not in mapped:
            mapped.append(product)
    primary = reason.pick(mapped)
    if not primary:
        # 一个码都认不出（或干脆没有码）：**不许**替它断言结局（D4.5-A8 开口-1）。
        # 以前这里落到 `FALLBACK_REASON_BY_TERMINAL`——`failed` 的回合因此被说成
        # 「这一轮没做成」，而那可能正是"更新的 Harness 说它无法判定"。认不出就说认
        # 不出，原始码由 `summary_detail` 带给用户。
        return (reason.REASON_STATE_UNKNOWN,) if raw else ()
    return (primary,) + tuple(code for code in mapped if code != primary)


def _display_target(raw) -> str:
    """目标的人话：路径只留文件名（正文里没必要铺一整条绝对路径），其余原样。

    只做**删减**，不做改写：不认识的形状原样返回，绝不把 `/tmp/a` 猜成"某个目录"。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    tail = text.replace("\\", "/").rsplit("/", 1)[-1]
    shown = tail or text
    return shown if len(shown) <= 64 else shown[:61] + "…"


def _media_fact(item: dict) -> "MediaFact":
    """把 `payloadToolResult.media[]` 的一条读成 :class:`MediaFact`。

    只取契约声明过的键，**缺的不补值**：`wireWidth` 缺席是"没量过"（头里没写尺寸
    且没解码），补一个 0 会让界面说"宽度 0 像素"这种假话。同理 `visionBasis` 缺席
    （旧事件没写这一格）就是空串——"没记过"不许被读成 `native_image`。
    """
    reencode = item.get("reencode")
    reencode = reencode if isinstance(reencode, dict) else {}

    def size(value):
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return MediaFact(
        kind=str(item.get("kind") or ""),
        source=str(item.get("source") or ""),
        mime=str(item.get("mime") or ""),
        size_bytes=size(item.get("bytes")) or 0,
        wire_sha256=str(item.get("wireSha256") or ""),
        wire_bytes=size(item.get("wireBytes")) or 0,
        wire_width=size(item.get("wireWidth")),
        wire_height=size(item.get("wireHeight")),
        source_mime=str(reencode.get("sourceMime") or ""),
        source_bytes=size(reencode.get("sourceBytes")) or 0,
        source_sha256=str(reencode.get("sourceSha256") or ""),
        source_width=size(reencode.get("sourceWidth")),
        source_height=size(reencode.get("sourceHeight")),
        sent_width=size(reencode.get("sentWidth")),
        sent_height=size(reencode.get("sentHeight")),
        jpeg_quality=size(reencode.get("jpegQuality")),
        alpha_flattened=bool(reencode.get("alphaFlattened")),
        vision_basis=str(item.get("visionBasis") or ""),
        reason=str(item.get("reason") or ""),
    )


def tool_running_note(rows) -> str:
    """工具在跑时的活动行：`正在调用工具 · <动作> <目标>`（并行时带上个数）。

    `rows` 是所有正在跑的行，最后一个是最近开始的那个。只写**有的事实**：动作名来自
    工具登记表（`ToolRow.label`），目标来自事件里的 `normalizedTarget`（长路径已被
    `_display_target` 收短，完整值仍在明细里）。
    """
    if not rows:
        return NOTE_TOOL_RUNNING
    latest = rows[-1]
    body = latest.step_line
    if len(rows) > 1:
        return f"{NOTE_TOOL_RUNNING} {len(rows)} 个 · {body}"
    return f"{NOTE_TOOL_RUNNING} · {body}"


def _tool_counts(tools) -> dict:
    """工具行 → `terminal_report.state_text_for` 要的几个计数（不猜、只数）。

    顺序要紧：结果未知排在"已生效"之前——一个 `outcome_unknown` 的调用即使状态
    走到过 `committed` 也不算做成，把它数进"已生效"就是替用户下结论。
    """
    counts = {"completed": 0, "failed": 0, "unknown": 0, "denied_gate": 0, "denied_user": 0}
    for row in tools:
        denied = row.error_class == "permission_denied" or row.approval == APPROVAL_DENIED
        if row.outcome == "outcome_unknown" or row.state == TOOL_STATE_UNKNOWN:
            counts["unknown"] += 1
        elif row.outcome == "succeeded":
            counts["completed"] += 1
        elif row.outcome in ("failed", "not_started", "cancelled_quiescent"):
            counts["denied_user" if denied else "failed"] += 1
        elif not row.outcome and row.state == TOOL_STATE_COMMITTED:
            counts["completed"] += 1
        elif denied:
            counts["denied_gate"] += 1
    return counts


# ---------------------------------------------------------------- 数据
@dataclass(frozen=True)
class DisplayStream:
    """一条 display 流的投影状态（`revision` 是该流自己的计数器）。

    面板需要"哪条流在补齐"才能只给那一行画灰条：三条流的洞互不相干，用一个
    全局布尔代替会让"正文好了、工具输出还在补"看起来仍然全站不可信。
    """

    stream: str
    text: str = ""
    revision: int = 0
    complete: bool = False
    stale: bool = False
    holes: tuple[int, ...] = ()
    dropped: int = 0

    def as_dict(self) -> dict:
        return {
            "stream": self.stream,
            "revision": self.revision,
            "complete": self.complete,
            "stale": self.stale,
            "holes": list(self.holes),
            "dropped": self.dropped,
            "chars": len(self.text),
        }


@dataclass(frozen=True)
class MediaFact:
    """一条工具结果记下的图片事实（`payloadToolResult.media[]`，W5a/W21）。

    界面要能回答三件事，而它们都不在工具输出的正文里：

    * **模型看到的是不是原文件**——`reencode` 存在就说明不是。契约里**没有**
      `converted` 旗标（presence 本身就是陈述），这里也不给界面一个可能走偏的
      布尔，而是把文件自己的类型/字节/尺寸和副本的发送尺寸都摊开；
    * **到底有没有送出去**——`visionBasis: none` 说的是"真 image part 带不了这些
      字节，模型只拿到点名路径的占位"。它既不是"发了副本"，也不是"没缩放"；
    * **代价是什么**——JPEG 质量、透明被压平到白底。无损副本不带质量。

    字段名对应契约；`size_bytes` 是 `bytes`（内建名）的本地写法。
    """

    kind: str = ""
    source: str = ""
    mime: str = ""
    size_bytes: int = 0
    wire_sha256: str = ""
    wire_bytes: int = 0
    #: 发送字节的像素尺寸；None = 没量过（头里没写尺寸且没解码），不是 0。
    wire_width: int | None = None
    wire_height: int | None = None
    #: 有 `reencode` 才有下面这组：文件自己的类型/字节/像素，以及副本的发送尺寸。
    source_mime: str = ""
    source_bytes: int = 0
    source_sha256: str = ""
    source_width: int | None = None
    source_height: int | None = None
    sent_width: int | None = None
    sent_height: int | None = None
    jpeg_quality: int | None = None
    alpha_flattened: bool = False
    #: 契约的 `visionBasis`：`native_image` = image part 能带这些字节，`none` = 带不了。
    #: 空串 = 这一格没记过（旧事件），不替它下"送出去了"的结论。
    vision_basis: str = ""
    #: `visionBasis: none` 时的理由原文（后端说了是哪个上限），空串 = 没有理由可转述。
    reason: str = ""

    @property
    def is_not_sent(self) -> bool:
        """模型**没看到**这张图：`visionBasis: none`。与"看到了副本"是两件事。"""
        return self.vision_basis == VISION_BASIS_NONE

    @property
    def is_copy(self) -> bool:
        """模型看到的是不是副本。**由 `reencode` 的存在派生**，不是另存的旗标。"""
        return bool(self.source_sha256)

    @property
    def step_clause(self) -> str:
        """挂在工具行上的那一句人话；没有可说的就空串（不写"未缩放"这种空话）。

        三种事实三句话，**互不冒充**：

        * 没送出去 → "图片没送进模型（类型，字节）"；
        * 发了副本 → "已发副本：把 A 缩放成 B 再发（副本字节，原图字节）"；
        * 量不出来 → "尺寸没量过"（**不是**"没缩放"：缺 `wireWidth` 只说明没人量过）。
        """
        if self.is_not_sent:
            size = _human_bytes(self.size_bytes)
            body = self.mime or "图片"
            return f"图片没送进模型（{body}{'，' + size if size else ''}）"
        if self.is_copy:
            return self._copy_clause()
        if not (self.wire_width and self.wire_height):
            return "尺寸没量过"
        return ""

    def _copy_clause(self) -> str:
        """副本的一句人话：缩放了就说缩放，只重编码就说重编码，量不出尺寸就不填 0。"""
        source = (self.source_width, self.source_height)
        sent = (self.sent_width, self.sent_height)
        costs: list[str] = []
        if all(source) and all(sent):
            if source == sent:
                head = f"已发副本：{sent[0]}×{sent[1]} 重编码后再发"
            else:
                head = f"已发副本：把 {source[0]}×{source[1]} 缩放成 {sent[0]}×{sent[1]} 再发"
        else:
            head = "已发副本"
            costs.append("尺寸没量过")
        wire = _human_bytes(self.wire_bytes)
        own = _human_bytes(self.source_bytes)
        if wire:
            costs.append(wire)
        if own:
            costs.append(f"原图 {own}")
        return f"{head}（{'，'.join(costs)}）" if costs else head

    @property
    def scale_text(self) -> str:
        """原图 → 副本的一行；不是副本时是空串（没有缩放就不写"未缩放"）。"""
        if not self.is_copy:
            return ""
        source = (self.source_width, self.source_height)
        sent = (self.sent_width, self.sent_height)
        if all(source) and all(sent):
            text = f"{source[0]}×{source[1]} → {sent[0]}×{sent[1]}"
        elif all(source):
            text = f"{source[0]}×{source[1]} → 尺寸没量过"
        else:
            text = "尺寸没量过"
        if self.jpeg_quality is not None:
            text += f" · JPEG q{self.jpeg_quality}"
        if self.alpha_flattened:
            text += " · 透明已压平到白底"
        return f"图片副本 {text}"

    @property
    def wire_text(self) -> str:
        """原字节发送时能说的事实：类型，量过就带上尺寸。"""
        if self.wire_width and self.wire_height:
            return f"{self.mime or '图片'} {self.wire_width}×{self.wire_height}"
        return self.mime or "图片"

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "source": self.source,
            "mime": self.mime,
            "bytes": self.size_bytes,
            "wire_sha256": self.wire_sha256,
            "wire_bytes": self.wire_bytes,
            "wire_width": self.wire_width,
            "wire_height": self.wire_height,
            "source_mime": self.source_mime,
            "source_bytes": self.source_bytes,
            "source_sha256": self.source_sha256,
            "source_width": self.source_width,
            "source_height": self.source_height,
            "sent_width": self.sent_width,
            "sent_height": self.sent_height,
            "jpeg_quality": self.jpeg_quality,
            "alpha_flattened": self.alpha_flattened,
            "vision_basis": self.vision_basis,
            "reason": self.reason,
            "is_copy": self.is_copy,
        }


@dataclass(frozen=True)
class ToolRow:
    """一行工具进度：状态、审批、失败与"能不能重试/取消"都在这里。

    三个动作的判据来自契约，不是界面心情：

    * 结果未知（`outcome_unknown`）**永不**重试——重放未知副作用比起不做更糟；
    * 审批还在等你点时，只能应答，不能重试；
    * 终态之后不再提供取消。
    """

    operation_id: str
    tool_name: str = ""
    target: str = ""
    effect_class: str = ""
    state: str = TOOL_STATE_INTENT
    outcome: str = ""
    summary: str = ""
    error_class: str = ""
    approval: str = ""
    approval_summary: str = ""
    late: bool = False
    #: 这一行属于哪个回合（人工核对按回合绑定，旧卡不能解冻新 turn）。
    turn_id: str = ""
    #: 用户核对后自己说的外部状态（`committed`/`not_executed`/`unknown`）。
    #: 它**不是**工具结果：核对不把 `outcome_unknown` 改写成成功，只多这一栏。
    user_attested: str = ""
    #: 机器只读核验用的判据（`file_version_check`/`idempotency_key_lookup`），空=没有机器证据。
    #: 与 `user_attested` **互斥**：机器关的记方法（它读了什么），人关的记自述（他说是什么）。
    machine_evidence: str = ""
    #: 机器读了什么（`file:<path>#<digest>` 或 `store:events/...`）。
    machine_evidence_ref: str = ""
    #: `payloadToolResult.exitCode`（只有跑过东西才有），None = 没有这个事实。
    #: F09 之前这里被整条丢掉：用户看不到"退出码 124"，只能看到一句"失败"。
    exit_code: int | None = None
    #: 输出被截断过（`payloadToolResult.truncated`）——"结果的长度"本身就是一条事实。
    truncated: bool = False
    #: 参数摘要：**原文不在这里**（`payloadToolCall.argumentsDigest`），所以只能给摘要。
    arguments_digest: str = ""
    output_digest: str = ""
    #: 完整结果的**受作用域引用**（`payloadToolResult.outputRef`，H0-B19）：
    #: `{blob_id, digest, total_bytes}`，空 dict = 这一轮没有可读取的完整结果。
    #: 它是 `blob.read` 的入口——那个方法只认已经被事件引用过的摘要（未引用的摘要
    #: 按 `blob_not_referenced` 拒），跨 profile 也会被拒，所以"引用"本身就是作用域。
    #: 界面**不**为它另存一份正文：展开时按需分页读同一份权威 blob。
    output_ref: dict = field(default_factory=dict)
    #: 这条结果记下的图片事实（`payloadToolResult.media[]`）。空 tuple = 这次没读图片，
    #: **不是**"读了但不知道"——后者会有一条 fact，只是某个尺寸缺席。
    media: tuple[MediaFact, ...] = ()
    #: 这一行**产出的文件**（W58 / T13）：空 tuple = 这次没有产物，界面因此不给打开入口。
    #: 来源只有 durable 事实（`pet-tool-artifacts-v1` 的 added+modified，或写类工具那次
    #: 调用自己的 `target.normalizedTarget`），判据在 `artifacts.facts_for`，**不扫工作区**。
    artifacts: tuple[artifacts_mod.ArtifactFact, ...] = ()
    #: `payloadToolCall.argumentsRef.preview` 的截断预览（有界文本，非完整参数体）：
    #: `task.spawn` 的 `normalizedTarget` 是会话地址，任务原话只在参数预览里。
    arguments_preview: str = ""

    @property
    def label(self) -> str:
        """这个工具的中文动作名（没登记的**原样**返回工具名，不编动词）。"""
        name = str(self.tool_name or "")
        return TOOL_LABELS.get(name) or name

    @property
    def error_text(self) -> str:
        """错误类的人话；空串 = 没有这个事实（不写"未知错误"冒充有结论）。"""
        return ERROR_CLASS_LABELS.get(str(self.error_class or ""), "")

    @property
    def result_text(self) -> str:
        """结果的人话；还没结果时是空串（运行中不假装有结果）。"""
        return OUTCOME_LABELS.get(str(self.outcome or ""), "")

    @property
    def step_line(self) -> str:
        """时间线上那一行的**正文**：中文动作 + 目标（不含状态词，节点自己说状态）。

        F09 之前这一行是 `f"{tool} · {state} · {target}"` 拼出来的机读串，界面只好
        把状态当正文念；现在正文只说"做了什么、对谁做的"，结果/错误走
        :attr:`step_detail`。
        """
        action = self.label or "调用工具"
        target = _display_target(self.target)
        return f"{action} {target}".strip() if target else action

    @property
    def step_detail(self) -> str:
        """挂在行上的结果事实（错误/结果未知/截断）。运行中或一切正常时是空串。"""
        parts: list[str] = []
        if self.outcome == OUTCOME_UNKNOWN:
            parts.append(OUTCOME_LABELS[OUTCOME_UNKNOWN])
        elif self.outcome == "failed":
            parts.append(self.error_text or OUTCOME_LABELS["failed"])
        elif self.outcome == "not_started":
            parts.append(OUTCOME_LABELS["not_started"])
            # 计划模式（H0-W76）：默认引擎的拒绝在工具结果里写明 `HG-PLAN-READONLY`，
            # 而"未开始"本身说不出"为什么不开始"。这一行把原因摆到台面上——用的就是
            # 旧引擎同一句人话（`plan_mode.READONLY_STEP_TEXT`），不另起一个说法。
            if plan_mode_mod.HARNESS_READONLY_CODE in str(self.summary or ""):
                parts.append(plan_mode_mod.READONLY_STEP_TEXT)
        if self.truncated:
            parts.append("输出已截断")
        # 行内也要看得出"发给模型的是副本"：这件事不能只藏在展开明细里，
        # 否则用户以为模型看的是他给的那张原图。三种事实三句话（`step_clause`），
        # 尺寸只报量到的——"没量过"不许被说成"没缩放"。
        parts.extend(fact.step_clause for fact in self.media if fact.step_clause)
        return " · ".join(parts)

    @property
    def media_text(self) -> str:
        """图片事实的一行摘要；没读图片时是空串（不编一句"图片：无"）。"""
        texts = [fact.step_clause or fact.scale_text or fact.wire_text
                 for fact in self.media]
        return "；".join(texts)

    @property
    def detail_text(self) -> str:
        """展开/悬停看的那份明细：动作、目标、结果、错误、退出码、输出摘要、参数摘要。

        只写**有的事实**：没有退出码就不写退出码那一行，没有摘要就不写摘要那一行
        （空着比编一句"无"更诚实）。
        """
        lines = [self.step_line]
        if self.result_text:
            lines[0] = f"{lines[0]} · {self.result_text}"
        # W9-UX §3.3：行内只写文件名（长路径会撑破一行），但**完整目标必须还能读到**
        # ——否则"对哪个文件动的手"在界面上永久丢失。只在行内与完整值不同时补这一行。
        full_target = str(self.target or "").strip()
        if full_target and _display_target(full_target) != full_target:
            lines.append(f"目标：{full_target}")
        if self.error_text:
            lines.append(f"错误：{self.error_text}")
        if self.exit_code is not None:
            lines.append(f"退出码：{self.exit_code}")
        if self.summary:
            lines.append(f"输出：{self.summary}")
        if self.truncated:
            lines.append("输出被截断（只拿到前一段）")
        if self.output_ref:
            # 默认只说"还有多少"；点开才按 `blob.read` 分页读同一份权威 blob（B19）。
            lines.append(f"完整输出：{self.output_ref.get('total_bytes', 0)} 字节（可展开读取）")
        for fact in self.media:
            if fact.is_not_sent:
                # 没送出去是**最要紧**的那条事实：模型只拿到一个点名文件的占位。
                why = f"（理由：{fact.reason}）" if fact.reason else ""
                lines.append(
                    f"图片：没送进模型（{fact.mime or '未知类型'} {fact.size_bytes} 字节）"
                    f"——模型只收到点名这张文件的占位{why}")
                continue
            line = fact.scale_text or fact.wire_text
            if fact.is_copy:
                # 副本的代价要说全：文件本身是什么、发出去的是什么。
                line += (f"（文件本身 {fact.source_mime or '未知类型'} {fact.source_bytes} 字节"
                         f" → 发送 {fact.mime or '未知类型'} {fact.wire_bytes} 字节）")
            elif fact.wire_bytes:
                unmeasured = "" if (fact.wire_width and fact.wire_height) else "，尺寸没量过"
                line += f"（{fact.wire_bytes} 字节，原字节发送{unmeasured}）"
            elif not (fact.wire_width and fact.wire_height):
                # 量不出来就说量不出来：缺 `wireWidth` 不是"没缩放"。
                line += "（尺寸没量过）"
            lines.append(f"图片：{line}")
        if self.arguments_digest:
            lines.append(f"参数摘要：{self.arguments_digest[7:19]}")
        if self.output_digest:
            lines.append(f"输出摘要：{self.output_digest[7:19]}")
        for fact in self.artifacts:
            lines.append(f"产物：{fact.line()}")
        if self.user_attested:
            lines.append(f"你说它是：{self.user_attested}")
        if self.machine_evidence:
            lines.append(f"机器只读核验：{self.machine_evidence}")
        return "\n".join(lines)

    def card(self) -> dict:
        """给消息格的一张**结构化工具卡**（H0-F09）。

        界面按 `(turn_id, operation_id)` 更新同一张卡，不再按拼出来的字符串去重：
        同一次调用的"开始→结果"是同一张卡原地推进，两次真调用即使工具名与目标逐字
        相同也必须是两张卡。`:attr:`line` 是屏上那一行（不含状态词），`:attr:`detail`
        是展开后能读到的输入/输出/错误/退出码。
        """
        return {
            "operation_id": self.operation_id,
            "turn_id": self.turn_id,
            "line": self.step_line,
            "detail": self.detail_text,
            "state": self.state,
            "outcome": self.outcome,
            "tool_name": self.tool_name,
            "label": self.label,
            "target": self.target,
            "summary": self.summary,
            "error_class": self.error_class,
            "exit_code": self.exit_code,
            "truncated": self.truncated,
            "running": self.running,
            # 受作用域保护的完整结果引用（B19）：展开详情按它分页读，不复制正文。
            "output_ref": dict(self.output_ref),
            # 图片事实（N03）：界面按机器字段渲染，不解析中文。
            "media": [fact.as_dict() for fact in self.media],
            # 产物（W58）：与 `as_dict()` 同一份，界面两处读到的东西不许有第二个答案。
            "artifacts": [fact.as_dict() for fact in self.artifacts],
        }

    @property
    def running(self) -> bool:
        return not self.outcome and self.state in RUNNING_TOOL_STATES

    @property
    def needs_approval(self) -> bool:
        return self.approval == APPROVAL_PENDING

    @property
    def can_retry(self) -> bool:
        """失败且副作用没落地才能重试；未知结果不许重试。"""
        if self.outcome not in ("failed", "not_started"):
            return False
        if self.error_class == "permission_denied":
            return False
        return True

    def as_dict(self) -> dict:
        return {
            "operation_id": self.operation_id,
            "tool_name": self.tool_name,
            "target": self.target,
            "effect_class": self.effect_class,
            "state": self.state,
            "outcome": self.outcome,
            "summary": self.summary,
            "error_class": self.error_class,
            "approval": self.approval,
            "approval_summary": self.approval_summary,
            "late": self.late,
            "turn_id": self.turn_id,
            "user_attested": self.user_attested,
            "machine_evidence": self.machine_evidence,
            "machine_evidence_ref": self.machine_evidence_ref,
            "exit_code": self.exit_code,
            "truncated": self.truncated,
            "arguments_digest": self.arguments_digest,
            "output_digest": self.output_digest,
            "output_ref": dict(self.output_ref),
            # 界面读的那三样（中文动作/正文/展开明细）与机器事实同源，不各拼一份。
            "label": self.label,
            "text": self.step_line,
            "step_detail": self.step_detail,
            "detail": self.detail_text,
            "result_text": self.result_text,
            "error_text": self.error_text,
            "media_text": self.media_text,
            "media": [fact.as_dict() for fact in self.media],
            # 产物（W58）：界面按这一栏给"打开"入口，不在界面里再判一次。
            "artifacts": [fact.as_dict() for fact in self.artifacts],
            "running": self.running,
            "needs_approval": self.needs_approval,
            "can_retry": self.can_retry,
        }


@dataclass(frozen=True)
class PendingApproval:
    """等他点的审批（去重单位是 `requestId`：`notificationId` 是投递键）。"""

    notification_id: str
    request_id: str
    summary: str
    options: tuple[str, ...] = ()
    expires_at: str = ""
    approval_revision: int = 1
    target_digest: str = ""
    redelivered: bool = False
    operation_id: str = ""
    child_task: str = ""
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "notification_id": self.notification_id,
            "request_id": self.request_id,
            "summary": self.summary,
            "options": list(self.options),
            "expires_at": self.expires_at,
            "approval_revision": self.approval_revision,
            "target_digest": self.target_digest,
            "redelivered": self.redelivered,
            "operation_id": self.operation_id,
            "child_task": self.child_task,
            "raw": dict(self.raw),
        }


@dataclass(frozen=True)
class RecoveryOffer:
    """终态之后给不给"再来一次"的入口、以及**这一档**该说什么（H0-F05）。

    修前：`can_continue` 对所有"没有待核对项"的终态都成立，于是**成功**的那一轮也
    弹恢复卡，而卡的标题写死「这一轮没有做成」——同一屏上状态行说"完成"、卡说"没做成"。

    现在标题按终态与原因码分档，且 `completed` 一档 `show=False`（成功不给失败恢复卡）。
    产品四值仍是四个（`OUTCOME_BY_TERMINAL`，契约封闭；第五终态刻意不落四值，落空串），
    这里只决定"怎么称呼"，不新造终态。
    """

    show: bool = False
    title: str = ""
    detail: str = ""
    can_continue: bool = False
    can_retry: bool = False


#: 各档恢复卡的标题（**唯一**出处；同一份终态下状态行/气泡/卡不许互相否定）。
RECOVERY_TITLE_STOPPED = "这一轮按你的要求停下了"
RECOVERY_TITLE_INCONCLUSIVE = "这一轮的结果还没有确认"
RECOVERY_TITLE_FAILED = "这一轮没有做成"
RECOVERY_TITLE_BUDGET = "这一轮的预算用完了"
RECOVERY_TITLE_UNKNOWN = "这一轮结束了，但结论未知"


@dataclass(frozen=True)
class Projection:
    """一次投影的**不可变快照**（面板/气泡/job 都只读它，改不动内部状态）。

    字段口径只解释不显然的那几个：

    * :attr:`body` 是**权威正文**（durable 重建）；:attr:`draft` 是 display 草稿。
      两者分开而不是"有草稿用草稿"，因为草稿在重启/重同步后会被丢弃（C8）。
    * :attr:`summary` 是**同一句**结论行（状态行/气泡/job 共用），运行期是活动行，
      终态是 `terminal_report` 那一句（正常结束为空串——产品既有视觉合同）。
    * :attr:`reason_codes` 是产品原因码（主码在前）；:attr:`harness_reason_codes`
      是原始码数组，`projection_digest` 用的就是它。
    """

    session_id: str = ""
    branch_id: str = ""
    turn_id: str = ""
    phase: str = PHASE_IDLE
    terminal_state: str = ""
    outcome: str = ""
    progress_state: str = PROGRESS_RUNNING
    #: 终态自带的用量块（`turn_terminal.payload.usage`，原样；空 = 这一轮没有账）。
    #: 全对话累计读的是**事件流**里每一轮的这一块（`conversation_usage.fold_turns`），
    #: 这一格只给"本轮"的读数用，两者同一份来源、不另拼第二份。
    usage: dict = field(default_factory=dict)
    body: str = ""
    body_is_draft: bool = False
    draft: str = ""
    display_text: str = ""
    reasoning: str = ""
    streams: tuple[DisplayStream, ...] = ()
    #: **展示窗口**：屏上那最多 `MAX_TOOL_ROWS` 条（最近的）。事实见 :attr:`tools_total`。
    tools: tuple[ToolRow, ...] = ()
    #: 同一段权威事件的完整操作行；子任务等业务投影用这份，不被展示窗裁剪。
    tools_all: tuple[ToolRow, ...] = ()
    #: 这一段权威事件里的**全部**操作条数（事实，不受展示窗口裁剪影响，H0-F07）。
    tools_total: int = 0
    pending_approvals: tuple[PendingApproval, ...] = ()
    quiescence: dict = field(default_factory=dict)
    finalization_attempts: int | None = None
    percent: int | None = None
    note: str = ""
    #: 完整诊断原文（`note` 在诊断路径上是界面短预览）；供 JSONL `status` 与结构化消费。
    note_full: str = ""
    #: 计划快照的读取器（`HarnessProjection.plan_snapshot`），由活的投影在
    #: :meth:`HarnessProjection.snapshot` 里填进来；`None` = 这份快照回答不了"计划是什么"。
    #:
    #: 为什么读取器要跟着快照走：`harness_lane.last_view` 存的是快照，三条赋值路径里
    #: 有的给活投影、有的给快照，过去对快照调 `plan_snapshot` 就抛 `AttributeError`，
    #: 被 `except` 接住后在界面上留一条"计划快照读不出来"的旁注。`None` 与"有记录但读
    #: 不成"是两件事：前者是"这一分支没有计划"，不许伪造成后者。
    plan_reader: object = field(default=None, repr=False, compare=False)
    summary: str = ""
    #: 结论行的悬停依据：引擎原始 detail 与适用的产品提示。
    summary_detail: str = ""
    specific_terminal_summary: bool = False
    token_top_up_block: str | None = None
    reason_codes: tuple[str, ...] = ()
    harness_reason_codes: tuple[dict, ...] = ()
    projection_digest: str = ""
    stale: bool = False
    resync_required: bool = False
    needs_durable_fetch: bool = False
    can_cancel: bool = False
    can_retry: bool = False
    can_continue: bool = False
    #: 终态自己点名的待核对项（`turn_terminal.pendingItems`，原样带出）。
    pending_items: tuple[str, ...] = ()
    #: 还没人核对的未知操作：{operationId, turnId, toolName, target}。
    reconcile_pending: tuple[dict, ...] = ()
    #: 已经核对过的记录（用户自述或机器证据），逐条给全字段。
    reconcile_records: tuple[dict, ...] = ()
    #: **仍未知**的事实（operationId）：没人核对过，或核对结论就是"仍未知"。
    unknown_facts: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    audit: tuple[dict, ...] = ()
    #: 交付口径（W9-UX / Astra 裁决 6）：这一轮**交出了什么**。四值终态之外的一层
    #: 说法，`terminal_state` 不变（契约封闭），只把"交付"与"核验"拆成两件事。
    #: `""`（没终态）/ `answered`（只说了话）/ `delivered`（动过东西并交了结果）/
    #: `failed`（判定没做成）/ `cancelled`（用户停的）/ `partial`（预算/上下文没做完）。
    delivery_status: str = ""
    #: 核验口径：`""`（没有这条事实）/ `verified`（判据判过且成立）/
    #: `unverified`（**没人判过**）/ `failed`（判过且不成立）。
    verification_status: str = ""
    #: 状态行该配哪种颜色/形状：`""`（常态）/ `inconclusive` / `failed` / `stopped`。
    #: 面板不再自己从原因码推一遍——推一遍就是第二个真相。
    summary_kind: str = ""
    terminal_turn_id: str = ""
    turn_generation: int = 0
    applied_sequence: int = -1
    accepted_frames: int = -1

    # ------------------------------------------------------------ 派生事实
    @property
    def outcome_code(self) -> str:
        """产品原因码的主码（没有终态时为空串）。"""
        return self.reason_codes[0] if self.reason_codes else ""

    @property
    def is_terminal(self) -> bool:
        return self.phase == PHASE_TERMINAL

    @property
    def answer_text(self) -> str:
        """界面该显示的正文：权威正文优先，没有就显示草稿（并标草稿）。"""
        return self.body or self.draft

    #: ---- 工具行的两个数（展示窗口 vs 事实）-------------------------------
    @property
    def tools_shown(self) -> int:
        """屏上现在有几行（= 展示窗口的实际大小）。"""
        return len(self.tools)

    @property
    def tools_omitted(self) -> int:
        """有多少条操作因为展示窗口而**没有**上屏（它们的事实仍然算数）。"""
        return max(0, self.tools_total - self.tools_shown)

    @property
    def tools_window_note(self) -> str:
        """展示窗口的自我说明；窗口装得下时是空串（不制造噪音）。"""
        if self.tools_omitted <= 0:
            return ""
        return f"共 {self.tools_total} 条，展示最近 {self.tools_shown} 条"

    def tools_window(self) -> dict:
        """窗口那四个数的一块（`panel_view` 的序列化件，不各自再数一遍）。"""
        return {
            "total": self.tools_total,
            "shown": self.tools_shown,
            "omitted": self.tools_omitted,
            "note": self.tools_window_note,
        }

    # ------------------------------------------------------------ 恢复入口（H0-F05）
    @property
    def recovery_kind(self) -> str:
        """这一档恢复卡属于哪一类：``""``（不给卡）/ ``inconclusive`` / ``failed`` /
        ``stopped`` / ``budget`` / ``unknown``。

        判据与气泡/状态行同源：`terminal_state` + 产品主原因码（`is_inconclusive`）。
        不用"有没有 pending 项"判档——那是核对门的判据，不是结局的判据。
        """
        if not self.is_terminal:
            return ""
        if self.terminal_state == TERMINAL_COMPLETED:
            return ""      # 成功的一轮不给失败恢复卡（F05 的正题）
        if self.terminal_state == TERMINAL_DELIVERED_UNVERIFIED:
            # 第五态（W30-N07）：答复已经交付，只是没人核验过。恢复卡是**没做成之后**
            # 的入口，而这一档既不是失败也不是"继续把没做完的做完"——给它一张卡会把
            # 中性交付重新说成事故，也顺带把"重试"这个失败语义塞给用户。
            return ""
        if self.terminal_state == TERMINAL_CANCELLED:
            return "stopped"
        if self.terminal_state == TERMINAL_BUDGET:
            return "budget"
        code = self.outcome_code
        if not code or code == reason.REASON_STATE_UNKNOWN:
            return "unknown"
        if terminal_report.is_inconclusive(code):
            return "inconclusive"
        if code == reason.REASON_PARENT_BUDGET_EXHAUSTED:
            return "budget"
        return "failed"

    def recovery_offer(self) -> RecoveryOffer:
        """→ 这一份终态该不该给恢复卡、标题与正文（面板与会话页共用同一份）。"""
        kind = self.recovery_kind
        if not kind:
            return RecoveryOffer()
        title = {
            "stopped": RECOVERY_TITLE_STOPPED,
            "inconclusive": RECOVERY_TITLE_INCONCLUSIVE,
            "failed": RECOVERY_TITLE_FAILED,
            "budget": RECOVERY_TITLE_BUDGET,
            "unknown": RECOVERY_TITLE_UNKNOWN,
        }[kind]
        parts: list[str] = []
        # 第一行永远是**投影自己那句结论**：卡与状态行说的是同一件事。
        if self.specific_terminal_summary:
            title = self.summary
        elif self.summary:
            parts.append(self.summary)
        if self.reason_codes:
            parts.append("原因码：" + "、".join(self.reason_codes))
        if self.pending_items:
            # F13：终态点名的未完成项逐条摆出来（不只是状态行里一句"要补"）。
            parts.append("没有做完的项：")
            parts.extend(f"· {item}" for item in self.pending_items)
        if self.unknown_facts:
            parts.append("结果仍然未知的调用：" + "、".join(self.unknown_facts))
        if self.tools_total:
            parts.append(f"这一轮共 {self.tools_total} 次调用（结果见上）")
        parts.append("继续/重试都在同一个会话里新开一轮，不重放已完成或结果未知的调用")
        return RecoveryOffer(
            show=True,
            title=title,
            detail=" · ".join(part for part in parts if part),
            can_continue=bool(self.can_continue),
            can_retry=bool(self.can_retry),
        )

    # ------------------------------------------------------------ 序列化形状
    def panel_view(self) -> dict:
        """JSON 安全的一份投影：只装需要转换或聚合的三块，其余一律读属性。

        `tools` / `streams` 把 `ToolRow` / `DisplayStream` 两个 dataclass 摊成
        dict（`as_dict()`），`tools_window` 把展示窗口那四个数聚成一块。
        正文、结论行、原因码、终态、核对项、按钮位都是 `Projection` 属性本身，
        这里再抄一份就是第二个真相——所以不抄，消费方直接读属性。
        """
        return {
            "streams": [item.as_dict() for item in self.streams],
            "tools": [row.as_dict() for row in self.tools],
            "tools_window": self.tools_window(),
        }

    def _job_status(self) -> str:
        """终态 → job 记录状态；`failed · verification_inconclusive` 例外。

        四值里这一档仍是 `failed`（契约封闭，`terminal_state` 字段照旧写 `failed`），
        但 job 状态是**产品分类**：记成 `failed` 会让任务卡片、后台通知、历史行把
        "已交付、没有判据确认过"渲染成「失败」——用户在自己的工作从没被判据检查过一次时
        读到「失败」，正是这一族文案要消灭的那句假话。

        所以它借第五态的中性终止状态（`delivered_unverified`）：不是 `done`（伪称做成）、
        也不是 `failed`（假失败）。判据与状态行同源（`terminal_report.is_inconclusive`），
        且**只**在这一格生效：别的 `failed` 终态一个字都不动。
        """
        status = JOB_STATUS_BY_TERMINAL.get(self.terminal_state, jobs_mod.STATUS_FAILED)
        if status != jobs_mod.STATUS_FAILED:
            return status
        codes = self.reason_codes or ()
        if codes and terminal_report.is_inconclusive(codes[0]):
            return jobs_mod.STATUS_DELIVERED_UNVERIFIED
        return status

    def job_view(self) -> dict:
        """job 记录的**补丁**（`pet.assistant.jobs` 的字段名，不含 job_id）。

        终态那一份必须 `note == ""` 且 `progress_state == "ended"`：L6 的反例
        就是"job 卡在正在组织回答"。`progress` 只认 diagnostic 给过的百分比，
        没给就是 ``None``（未知就是未知，不伪造 0/100）。
        """
        if self.is_terminal:
            status = self._job_status()
        elif self.phase == PHASE_RUNNING:
            status = jobs_mod.STATUS_RUNNING
        else:
            status = jobs_mod.STATUS_QUEUED
        error = ""
        if status == jobs_mod.STATUS_FAILED:
            error = self.summary or self.answer_text
        return {
            "kind": "job_record",
            "turn_id": self.turn_id,
            "status": status,
            "note": "" if self.is_terminal else self.note,
            "summary": self.summary,
            "error": error,
            "cancel_reason": "user_stop" if self.terminal_state == TERMINAL_CANCELLED else "",
            "progress": None if self.percent is None else self.percent / 100.0,
            "progress_state": self.progress_state,
            "reason_codes": list(self.reason_codes),
            "projection_digest": self.projection_digest,
            "terminal_state": self.terminal_state,
        }


class HarnessProjection:
    """canonical 投影的**表现层**（纯 Python、零 Qt、零磁盘）。

    绑定关系是单向的：本对象只读 `SessionProjection`（canonical），从不自己折叠
    事件。`apply()` 只是把线缆消息转发给 canonical（解析与去重在那里），方便
    "先有帧、后接 UI"的只读消费方与测试；生产链路上客户端已经在读线程折好了，
    界面直接 `HarnessProjection(client.projection(identity))` 即可。

    **幂等**：同一批事件再喂一遍不会让正文翻倍、不会让计数漂移——因为去重发生在
    canonical，本对象在快照之间不保存任何事件状态。
    """

    def __init__(self, projection: SessionProjection | None = None, *,
                 reasoning_expanded: bool = False, turn_id: str = ""):
        #: canonical 唯一折叠（没给就自己建一份未绑定的：第一个事件的四元组定义它）
        self.projection = projection if projection is not None else SessionProjection()
        #: 思考展开偏好：默认收起；用户展开后由调用方记住并在这里传回来
        #: （偏好是界面状态，不是会话真相；跨回合的落点见 `harness_session`）。
        self._reasoning_expanded = bool(reasoning_expanded)
        self._turn_id = str(turn_id or "")
        self._retry_consumed = False
        #: 用户按了停止但还没到终态：活动行要说"正在停下"，而不是继续"正在写回答"。
        self.cancelling = False
        self._rows_key: tuple | None = None
        self._rows: tuple[ToolRow, ...] = ()
        #: 完整事实集合（`_rows` 是它最近的展示窗口；H0-F07）。
        self._rows_all: tuple[ToolRow, ...] = ()
        self._fold_audit: tuple[dict, ...] = ()
        #: 上一次折叠得到的人工核对事实（由 `_fold_tools` 维护，随同一份缓存）。
        self._reconcile_records: tuple[dict, ...] = ()
        self._reconcile_pending: tuple[dict, ...] = ()
        #: 计划快照的缓存（X12）：键与 `_fold_tools` 同一套，值可能为 None（没有计划）。
        self._plan_key: tuple | None = None
        self._plan = None

    # ------------------------------------------------------------ 偏好
    @property
    def reasoning_expanded(self) -> bool:
        return self._reasoning_expanded

    def set_reasoning_expanded(self, expanded) -> None:
        """用户展开/收起思考。**不影响**正文、不影响原因码、不进任何落盘。"""
        self._reasoning_expanded = bool(expanded)

    # ------------------------------------------------------------ 入口
    def apply(self, message) -> bool:
        """喂一条线缆消息（转发给 canonical：解析/去重/覆盖算术都在那里）。"""
        return apply_wire(self.projection, message)

    # ------------------------------------------------------------ 工具行折叠
    def _fold_tools(self) -> tuple[tuple[ToolRow, ...], tuple[dict, ...]]:
        """把 canonical 已应用的 durable 事件折成**表现行**（不做顺序/去重判定）。

        为什么这里可以有自己的循环：canonical 已经决定了"哪些事件算数、顺序如何"，
        本折叠只回答"界面怎么分行"；它不产生正文、终态或洞，也不会和 canonical 的
        结论分歧。按 `(accepted_frames, 事件数)` 缓存，界面按帧读不算重活。

        两条集合必须分开（H0-F07）：

        * **事实集合**（`slots`/`order`）= 这一段权威事件里的**全部**操作。待核对项、
          已核对记录、"有没有未知副作用"、结论行的计数都只读它；它的规模由 canonical
          自己的事件窗口决定（`max_events`），不由展示上限决定。
        * **展示窗口**（`rows[-MAX_TOOL_ROWS:]`）= 屏上那几十行。裁它只影响"看得到
          多少行"，并配一句"共 N 条，展示最近 M 条"，不改变任何业务判定。
        """
        projection = self.projection
        events = tuple(projection.events)
        key = (projection.accepted_frames, len(events),
               projection.applied_sequence, projection.late_events)
        if self._rows_key == key:
            return self._rows, self._fold_audit
        order: list[str] = []
        slots: dict[str, dict] = {}
        audit: list[dict] = []
        #: 人工核对记录（按 operationId 覆盖：后写的说法胜，与"同一状态不可二次迁移"一致）。
        records: dict[str, dict] = {}

        def slot(operation_id: str) -> dict:
            existing = slots.get(operation_id)
            if existing is None:
                existing = {
                    "operation_id": operation_id, "tool_name": "", "target": "",
                    "effect_class": "", "state": TOOL_STATE_INTENT, "outcome": "",
                    "summary": "", "error_class": "", "approval": "",
                    "approval_summary": "", "late": False,
                    "turn_id": str(getattr(getattr(event, "identity", None), "turn_id", "") or ""),
                    "user_attested": "",
                    "machine_evidence": "",
                    "machine_evidence_ref": "",
                    "exit_code": None,
                    "truncated": False,
                    "arguments_digest": "",
                    "arguments_preview": "",
                    "output_digest": "",
                    "output_ref": {},
                    "media": (),
                    # W58：这一行的产物事实（块原样留着，等这一行的事实收齐再算）。
                    "artifact_block": None,
                    "target_kind": "",
                }
                slots[operation_id] = existing
                order.append(operation_id)
            return existing

        for event in events:
            category = event.category
            payload = event.payload if isinstance(event.payload, dict) else {}
            if category == CATEGORY_TOOL_CALL:
                operation_id = str(payload.get("operationId") or "")
                if not operation_id:
                    continue
                row = slot(operation_id)
                row["tool_name"] = str(payload.get("toolName") or "")[:128]
                row["effect_class"] = str(payload.get("effectClass") or "")
                row["arguments_digest"] = str(payload.get("argumentsDigest") or "")[:128]
                args_ref = payload.get("argumentsRef")
                if isinstance(args_ref, dict):
                    row["arguments_preview"] = str(args_ref.get("preview") or "")[:512]
                target = payload.get("target")
                if isinstance(target, dict):
                    row["target"] = str(target.get("normalizedTarget") or "")[:512]
                    row["target_kind"] = str(target.get("targetKind") or "")[:32]
            elif category == CATEGORY_OPERATION_TRANSITION:
                operation_id = str(payload.get("operationId") or "")
                if not operation_id:
                    continue
                row = slot(operation_id)
                to_state = str(payload.get("toState") or "")
                if to_state:
                    row["state"] = to_state
                if to_state != TOOL_STATE_RECONCILED:
                    continue
                # 核对有两种，说法必须分开（D4.5-A1）：
                #
                # * **机器证据**（文件版本/幂等键）——可以改写 outcome，因为它真的看到了结果；
                # * **用户自述**（`attestation=user_attested`）——只多一栏"用户说它是 X"，
                #   `outcome_unknown` 一字不改。把用户的话写成 succeeded 就是伪称成功。
                reconcile = payload.get("reconcile")
                reconcile = reconcile if isinstance(reconcile, dict) else {}
                resolved = str(reconcile.get("resolvedState") or "")
                attested = str(reconcile.get("attestation") or "")
                method = str(reconcile.get("method") or "")
                if resolved and attested != ATTESTATION_USER:
                    # 机器证据：它真的读到了东西，所以可以改写 outcome。
                    row["machine_evidence"] = method
                    row["machine_evidence_ref"] = str(
                        reconcile.get("evidenceRef") or "")[:512]
                    if resolved == "committed":
                        row["outcome"] = "succeeded"
                    elif resolved == "not_executed":
                        row["outcome"] = "not_started"
                    elif resolved == "unknown":
                        row["outcome"] = "outcome_unknown"
                if attested:
                    row["user_attested"] = resolved
                if resolved:
                    record = {
                        "operationId": operation_id,
                        "turnId": row["turn_id"],
                        "toolName": row["tool_name"],
                        "resolvedState": resolved,
                        # 谁关的：机器记判据（method），人记自述（attestation）。两栏不合并。
                        "method": method,
                        "reconcileOwner": str(reconcile.get("reconcileOwner") or ""),
                        "attestation": attested,
                        "note": str(reconcile.get("note") or "")[:512],
                        "evidenceRef": str(reconcile.get("evidenceRef") or "")[:512],
                        "eventId": str(getattr(event, "event_id", "") or ""),
                    }
                    records[operation_id] = record
                    audit.append({"kind": "reconciled",
                                  "detail": {"operationId": operation_id,
                                             "resolvedState": resolved,
                                             "attestation": attested}})
            elif category == CATEGORY_TOOL_RESULT:
                operation_id = str(payload.get("operationId") or "")
                if not operation_id:
                    continue
                row = slot(operation_id)
                # 被拒绝/参数非法的调用可能没有 tool_call 事件：结果载荷自带工具身份时
                # 补进这一行，旧事件没有这两格就保持空（不猜）。
                if not row["tool_name"] and payload.get("toolName"):
                    row["tool_name"] = str(payload.get("toolName") or "")[:128]
                if not row["target"]:
                    target = payload.get("target")
                    if isinstance(target, dict):
                        normalized = str(target.get("normalizedTarget") or "")[:512]
                        if normalized:
                            row["target"] = normalized
                            kind = str(target.get("targetKind") or "")[:32]
                            if kind:
                                row["target_kind"] = kind
                outcome = str(payload.get("outcome") or "")
                if outcome:
                    row["outcome"] = outcome
                row["summary"] = str(payload.get("summary") or "")[:512]
                row["error_class"] = str(payload.get("errorClass") or "")
                # F09：退出码与截断也是结果事实，过去整条丢掉（用户只剩一句"失败"）。
                exit_code = payload.get("exitCode")
                if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                    row["exit_code"] = exit_code
                row["truncated"] = bool(payload.get("truncated"))
                row["output_digest"] = str(payload.get("outputDigest") or "")[:128]
                # B19：完整结果的引用（`blobRef`）。它是展开详情的唯一读口——UI 不把
                # 正文另存一份，读的时候走 `blob.read`（只认被事件引用过的摘要）。
                output_ref = payload.get("outputRef")
                if isinstance(output_ref, dict) and output_ref.get("digest"):
                    total = output_ref.get("totalBytes")
                    row["output_ref"] = {
                        "blob_id": str(output_ref.get("blobId") or ""),
                        "digest": str(output_ref.get("digest") or ""),
                        "total_bytes": total if isinstance(total, int) else 0,
                    }
                # N03：图片事实（`media[]`）。过去整个数组被丢掉，于是"模型看到的是
                # 不是原文件"在界面上不存在。逐条只取契约声明过的键，缺的不补 0。
                media = payload.get("media")
                if isinstance(media, list):
                    row["media"] = tuple(
                        _media_fact(item) for item in media if isinstance(item, dict)
                    )
                # W58：产物归属（`artifacts` 块，`pet-tool-artifacts-v1`）。过去整块被
                # 丢掉 ⇒ 用户只看到一行"写文件 stub-note.txt"，没有任何可点开的产物。
                block = payload.get("artifacts")
                if isinstance(block, dict):
                    row["artifact_block"] = block
                if payload.get("lateNotice"):
                    row["late"] = True
                    # 迟到结果只是对账材料（`pairState=audit_only`），不进进度。
                    audit.append({"kind": "late_tool_result",
                                  "detail": {"operationId": operation_id}})
                if outcome == "outcome_unknown":
                    row["state"] = TOOL_STATE_UNKNOWN
            elif category == CATEGORY_PERMISSION_DECISION:
                binding = payload.get("targetBinding")
                binding = binding if isinstance(binding, dict) else {}
                operation_id = str(binding.get("operationId") or "")
                approval = payload.get("approval")
                approval = approval if isinstance(approval, dict) else {}
                decision = str(payload.get("decision") or "")
                # 一次决策有两种说法：`ask`（还没答）与 `approval.responseKind`
                # （答了什么）。后者优先——同一条 requestId 的应答记录永远比提问新。
                state = str(approval.get("responseKind") or "") or {
                    "ask": APPROVAL_PENDING,
                    "allow": APPROVAL_APPROVED,
                    "deny": APPROVAL_DENIED,
                }.get(decision, "")
                if not state or not operation_id:
                    continue
                row = slot(operation_id)
                row["approval"] = state
                if state == APPROVAL_PENDING:
                    row["approval_summary"] = str(payload.get("decisionReason") or "")[:128]

        rows = tuple(
            ToolRow(
                operation_id=slots[operation_id]["operation_id"],
                tool_name=slots[operation_id]["tool_name"],
                target=slots[operation_id]["target"],
                effect_class=slots[operation_id]["effect_class"],
                state=slots[operation_id]["state"],
                outcome=slots[operation_id]["outcome"],
                summary=slots[operation_id]["summary"],
                error_class=slots[operation_id]["error_class"],
                approval=slots[operation_id]["approval"],
                approval_summary=slots[operation_id]["approval_summary"],
                late=slots[operation_id]["late"],
                turn_id=slots[operation_id]["turn_id"],
                user_attested=slots[operation_id]["user_attested"],
                machine_evidence=slots[operation_id]["machine_evidence"],
                machine_evidence_ref=slots[operation_id]["machine_evidence_ref"],
                exit_code=slots[operation_id]["exit_code"],
                truncated=slots[operation_id]["truncated"],
                arguments_digest=slots[operation_id]["arguments_digest"],
                arguments_preview=slots[operation_id]["arguments_preview"],
                output_digest=slots[operation_id]["output_digest"],
                output_ref=dict(slots[operation_id]["output_ref"]),
                media=slots[operation_id]["media"],
                # W58：产物清单在这里算**一次**（块优先，写类工具退到自己的 target），
                # 界面只读结果，不再判第二遍。
                artifacts=artifacts_mod.facts_for(
                    block=slots[operation_id]["artifact_block"],
                    effect_class=slots[operation_id]["effect_class"],
                    target_kind=slots[operation_id]["target_kind"],
                    outcome=slots[operation_id]["outcome"],
                    target=slots[operation_id]["target"],
                ),
            )
            for operation_id in order
        )
        #: 还没人核对的未知操作（按出现顺序），带回合与工具名：产品要能点名，
        #: 而不是只说"有 N 步结果未知"。**从完整事实算**（H0-F07）：早期未知操作
        #: 即使已经落在展示窗口之外，也仍然拦着「继续」。
        pending = tuple(
            {
                "operationId": slots[operation_id]["operation_id"],
                "turnId": slots[operation_id]["turn_id"],
                "toolName": slots[operation_id]["tool_name"],
                "target": slots[operation_id]["target"],
            }
            for operation_id in order
            if slots[operation_id]["outcome"] == OUTCOME_UNKNOWN
            and slots[operation_id]["state"] != TOOL_STATE_RECONCILED
        )
        self._rows_key = key
        #: 完整事实（计数、核对、结论行走它）；`self._rows` 只是它最近的展示窗口。
        self._rows_all = rows
        self._rows = rows[len(rows) - MAX_TOOL_ROWS:] if len(rows) > MAX_TOOL_ROWS else rows
        self._fold_audit = tuple(audit)
        self._reconcile_records = tuple(records[operation_id] for operation_id in order
                                        if operation_id in records)
        self._reconcile_pending = pending
        return self._rows, self._fold_audit


    # ------------------------------------------------------------ 人工核对（D4.5-A1）
    def _terminal_turn(self) -> str:
        """这一份终态属于哪个回合（核对按回合绑定）。"""
        payload = self.projection.terminal_payload
        if isinstance(payload, dict):
            named = str(payload.get("turnId") or "")
            if named:
                return named
        return str(self._turn_id or self.projection.terminal_turn_id
                   or self.projection.turn_id or "")

    def _pending_items(self) -> tuple[str, ...]:
        """终态自己点名的待核对项（`pendingItems`），原样带出，不改写。"""
        payload = self.projection.terminal_payload
        if not isinstance(payload, dict):
            return ()
        items = payload.get("pendingItems")
        if not isinstance(items, (list, tuple)):
            return ()
        return tuple(str(item)[:256] for item in items)

    def _pending_for_this_turn(self, terminal: str) -> tuple[dict, ...]:
        """本回合还没人核对的未知操作；别的回合的欠账不拦本回合的「继续」。"""
        if not terminal:
            return ()
        turn = self._terminal_turn()
        if not turn:
            # 不知道是哪个回合时**不假装知道**：有欠账就不放行。
            return self._reconcile_pending
        return tuple(item for item in self._reconcile_pending
                      if str(item.get("turnId") or "") in ("", turn))

    def _unknown_facts(self) -> tuple[str, ...]:
        """仍然未知的事实：没人核对过的，和核对结论就是"仍未知"的。"""
        facts: list[str] = [str(item.get("operationId") or "")
                            for item in self._reconcile_pending]
        for record in self._reconcile_records:
            if str(record.get("resolvedState") or "") == "unknown":
                facts.append(str(record.get("operationId") or ""))
        seen: list[str] = []
        for operation_id in facts:
            if operation_id and operation_id not in seen:
                seen.append(operation_id)
        return tuple(seen)

    # ------------------------------------------------------------ 派生
    def _phase(self) -> str:
        projection = self.projection
        if projection.terminal_state is not None:
            return PHASE_TERMINAL
        if projection.applied_sequence > 0:
            return PHASE_RUNNING
        return PHASE_IDLE

    def _reasoning_text(self, streams: dict[str, StreamState]) -> str:
        """思考正文：durable 的 reasoning 块优先，流还没到终态时用 display 那条流。

        两处都只是同一条思考的不同来源，不拼接——durable 到了就以它为准，否则
        重连补齐之后会出现"同一段思考显示两遍"。
        """
        durable = self.projection.model_reasoning
        if durable:
            return durable
        return streams[STREAM_REASONING].text

    def _phase_note(self, *, terminal: bool, streams, rows, approvals) -> str:
        """运行期的活动行（终态一律空串，不在这里假装"还在跑"）。"""
        if terminal:
            return ""
        phase = self._phase()
        if phase == PHASE_IDLE:
            # 一条事件都还没来：没有活动可报，也不编一句"正在思考"。
            return ""
        if self.cancelling:
            return NOTE_CANCELLING
        if approvals or any(row.needs_approval for row in rows):
            return NOTE_APPROVAL
        running = [row for row in rows if row.running]
        if any(str(row.tool_name or "") in USER_WAIT_TOOLS for row in running):
            # 跑的是"问人"：这一刻的事实是**在等你**，不是"在调工具"（W75-G5 第 5 项）。
            return NOTE_WAITING_ANSWER
        if running:
            # W9-UX §3.3：工具在跑就点名**当前动作 + 目标**（最近一个），不写"正在写回答"。
            return tool_running_note(running)
        if streams[STREAM_REASONING].text and not streams[STREAM_ANSWER].text:
            return NOTE_THINKING
        if streams[STREAM_ANSWER].text:
            return NOTE_ANSWERING
        # 事件到了，但一条流、一件工具都还没有：在等模型的第一个字节。不编阶段名。
        return NOTE_WAITING_MODEL

    def _stale_now(self, streams: dict[str, StreamState], rows) -> bool:
        """stale 只看**还在给界面供文**的那条流。

        durable 正文一到，display 上的洞就不再影响任何可见字符，界面也不该继续挂
        着"正在补齐"——但洞本身仍留在 `issues`/`audit` 里，事后能查到丢过哪些帧。
        """
        if streams[STREAM_ANSWER].stale and not self.projection.model_text:
            return True
        if streams[STREAM_REASONING].stale and not self._reasoning_text(streams):
            return True
        return streams[STREAM_TOOL].stale and not rows

    def _reason_codes(self) -> tuple[str, ...]:
        terminal = self.projection.terminal_state
        if not terminal:
            return ()
        codes = product_reason_codes(self._harness_codes())
        if not codes:
            # 终态记录里一个可用的原因码都没有（违反 L1，或来自认不出的更新版本）：
            # 结局四个字照旧（`outcome` 来自 `terminalState`），但**为什么**结束不知道，
            # 不许拿终态兜底码编一句"没做成"（D4.5-A8 开口-1）。
            return (reason.REASON_STATE_UNKNOWN,)
        return codes

    def _harness_codes(self) -> tuple[dict, ...]:
        payload = self.projection.terminal_payload
        if not isinstance(payload, dict):
            return ()
        codes = payload.get("reasonCodes") or ()
        return tuple(dict(entry) for entry in codes if isinstance(entry, dict))

    def _summary(self, tools, primary: str, specific: str) -> str:
        """**唯一**的实时结论行：终态先说具体原因，运行期是活动行。"""
        if not self.projection.terminal_state:
            return self._phase_note(
                terminal=False,
                streams={state.stream: state for state in self.projection.streams()},
                rows=tools,
                approvals=self.projection.pending_approvals(),
            )
        primary = primary or reason.REASON_STATE_UNKNOWN
        if self.projection.terminal_state == TERMINAL_DELIVERED_UNVERIFIED:
            # 第五态（W30-N07）：一句话只说一件事——**答复已经交付，没人核验过**。
            # 它既不与「完成」、也不与「这一轮没做成」「已交付 · 未独立核验」共用措辞。
            return terminal_report.delivered_unverified_state()
        if terminal_report.is_inconclusive(primary):
            # 裁决 6：主状态说交付（已交付 / 已回复），徽标说没独立核验。
            return terminal_report.inconclusive_state(delivered=self._delivered(tools))
        if self.projection.terminal_state == TERMINAL_BUDGET and primary == reason.REASON_FAILED:
            return terminal_report.BUDGET_EXHAUSTED_STATE
        if specific:
            return specific
        counts = _tool_counts(tools)
        return terminal_report.state_text_for(primary, **counts)

    def _delivered(self, tools) -> bool:
        """这一轮**交出过东西**吗（"已交付"与"已回复"的分界）。

        两条事实任一成立就算**交付**：动过工具（有调用记录）、终态带
        `partialResultsRef`（有交付记录）。只有正文而没有这两条的那一轮是**回复**
        （纯问答/写作）——把它叫"已交付"会让用户以为磁盘上多了个东西。
        """
        if tools:
            return True
        payload = self.projection.terminal_payload
        return bool(isinstance(payload, dict) and payload.get("partialResultsRef"))

    def _delivery_status(self, terminal: str, tools) -> str:
        """这一轮**交出了什么**（W9-UX §3.10 / 裁决 6）。

        只认已观察到的事实：终态四值 + 产品主码 + 有没有工具调用。
        它不新造终态，也不改写 `terminal_state`。
        """
        if not terminal:
            return ""
        if terminal == TERMINAL_CANCELLED:
            return DELIVERY_CANCELLED
        if terminal == TERMINAL_BUDGET:
            return DELIVERY_PARTIAL
        if terminal == TERMINAL_DELIVERED_UNVERIFIED:
            # 第五态：交付的是**真的**答复（durable 正文读得回来），只是没人核验过。
            # `partial` 在本态的含义是"未获验证完成资格"，不是"回答被截断"——所以这里
            # 既不说 `partial`（那会让界面把它画成"部分答复"），也不说 `failed`。
            return DELIVERY_DELIVERED if self._delivered(tools) else DELIVERY_ANSWERED
        codes = self._reason_codes()
        primary = codes[0] if codes else ""
        if terminal_report.is_inconclusive(primary):
            return DELIVERY_DELIVERED if self._delivered(tools) else DELIVERY_ANSWERED
        if terminal == TERMINAL_COMPLETED:
            return DELIVERY_DELIVERED if self._delivered(tools) else DELIVERY_ANSWERED
        return DELIVERY_FAILED

    def _verification_status(self, terminal: str) -> str:
        """有没有人判过这一轮（`verified` / `unverified` / `failed` / `""`）。

        * `completed` 必须带一条解析为 `verified` 的验证（契约 L8），所以直接
          `verified`——这不是界面替它下结论，是契约要求的必要条件；
        * 第五态 `delivered_unverified` 按定义就是 `unverified`（裁决 §3 第 8 行）；
          它的原因码是 `delivered_without_criteria`，不会命中下面两条原始码分支，
          所以必须显式在这里回答；
        * 请求/收尾失败也可以带本轮匹配的独立证据，核验通过不等于答复交付；
        * `verification_inconclusive` = **没人判过**（`unverified`）；
        * `verification_failed` 映射成产品 `turn_failed`，但原始码仍在
          `harness_reason_codes` 里，所以这里能如实分出 `failed`。
        """
        if not terminal:
            return ""
        if terminal == TERMINAL_COMPLETED:
            return VERIFICATION_VERIFIED
        if terminal == TERMINAL_DELIVERED_UNVERIFIED:
            return VERIFICATION_UNVERIFIED
        entries = self._harness_codes()
        raw = {str(entry.get("code") or "") for entry in entries}
        if raw.intersection(HARNESS_TIMEOUT_CODES):
            projection = self.projection
            if terminal_independently_verified(
                projection.events, projection.terminal_turn_id, projection.terminal_sequence,
                (projection.terminal_payload or {}).get("verificationId"),
            ):
                return VERIFICATION_VERIFIED
        if "verification_inconclusive" in raw:
            return VERIFICATION_UNVERIFIED
        if "verification_failed" in raw:
            return VERIFICATION_FAILED
        return ""

    def _summary_kind(self, terminal: str) -> str:
        """状态行的配色档：`""` / `inconclusive` / `failed` / `stopped`。

        「没人判过」是**中性**档（`inconclusive`）：四态里它虽在 failed，但界面说的是
        "交付了、没核验"，配失败红就是把用户的工作判错。第五态同一条理由（它连 failed
        都不是），所以显式给中性档——不靠原因码去凑，理由是"这一档的配色由终态决定"。
        """
        if not terminal:
            return ""
        if terminal == TERMINAL_CANCELLED:
            return "stopped"
        if terminal == TERMINAL_DELIVERED_UNVERIFIED:
            # N07：第五态有自己的档名。与 `inconclusive` **不共用**——第四态
            # （`failed · verification_inconclusive`）是一次真失败，它该保留「再跑一次」；
            # 共用档名会让失败那档的重试入口被一起收掉（那是把失败静音）。
            return terminal_report.DELIVERED_UNVERIFIED_KIND
        codes = self._reason_codes()
        primary = codes[0] if codes else ""
        return terminal_report.kind_for(primary)

    def _summary_detail(self, codes: tuple[str, ...]) -> str:
        """展示引擎原始原因；保留未核验、父预算、未知码的专用释义。"""
        if not self.projection.terminal_state:
            return ""
        if self.projection.terminal_state == TERMINAL_DELIVERED_UNVERIFIED:
            return terminal_report.delivered_unverified_detail(self._harness_codes())
        primary = codes[0] if codes else ""
        if primary == reason.REASON_PARENT_BUDGET_EXHAUSTED:
            return terminal_report.parent_budget_detail(self._harness_codes())
        entries = self._harness_codes()
        if reason.REASON_STATE_UNKNOWN in codes:
            return terminal_report.unknown_code_detail(entries)
        details = terminal_reason_details(entries)
        if self.projection.terminal_state == TERMINAL_BUDGET and primary:
            if primary != reason.REASON_SPEND_EXHAUSTED or not details:
                details = (terminal_report.headline_for(primary), *details)
        elif self.projection.terminal_state != TERMINAL_FAILED:
            return ""
        return LINE_BREAK.join(dict.fromkeys(filter(None, details)))

    def _projection_digest(self) -> str:
        """`{turnId, terminalState, reasonCodes}` 的规范摘要（L4/L5）。"""
        terminal = self.projection.terminal_state
        if not terminal:
            return ""
        return _cjson_digest({
            "turnId": self._turn_id or (self.projection.turn_id or ""),
            "terminalState": terminal,
            "reasonCodes": [dict(entry) for entry in self._harness_codes()],
        })

    def _finalization_attempts(self) -> int | None:
        payload = self.projection.terminal_payload
        if not isinstance(payload, dict):
            return None
        attempts = _as_int(payload.get("finalizationAttempts"))
        if attempts is None:
            # 同一件事的另一种形状：事件封套用 `finalizationAttempts`，生命周期
            # 记录用 `finalization.attempts`。两处都认，免得换一个产出方就变成
            # "次数未知"（次数未知会让"取消却记了一次收尾"这种矛盾检不出来）。
            block = payload.get("finalization")
            if isinstance(block, dict):
                attempts = _as_int(block.get("attempts"))
        return attempts

    def _quiescence(self) -> dict:
        payload = self.projection.terminal_payload
        if not isinstance(payload, dict):
            return {}
        quiescence = payload.get("quiescence")
        return dict(quiescence) if isinstance(quiescence, dict) else {}

    def _retry_allowed(self, *, terminal: str, quiescence: dict) -> bool:
        """只在"失败且可重试、副作用没未知、还没用过一次重试"时提供重试。"""
        if self._retry_consumed or not terminal:
            return False
        if terminal not in (TERMINAL_FAILED, TERMINAL_BUDGET):
            return False
        if quiescence.get("sideEffectUnknown"):
            return False
        return any(bool(entry.get("retryable")) for entry in self._harness_codes())

    def mark_retry_requested(self) -> bool:
        """用户点了重试 → 这一轮的重试额度用掉（一次降级，不许循环重试）。"""
        if not self._retry_allowed(
            terminal=str(self.projection.terminal_state or ""),
            quiescence=self._quiescence(),
        ):
            return False
        self._retry_consumed = True
        return True

    # ------------------------------------------------------------ 计划（X12）
    def plan_snapshot(self, reader=None):
        """本分支日志里**最后一次** `plan.update` 的输出 → :class:`PlanSnapshot`。

        `reader(digest, offset=…, max_bytes=…)` 是调用方给的读口（生产里是
        `HarnessClient.read_blob`，作用域由服务端判）。投影本身不碰 IO，也不自己造
        第二份计划：它只把日志里那条工具结果指向的字节读出来解析。

        三种结果必须分得开：
        * 返回 ``None`` ＝ 这个分支里没有任何一条 `plan.update`（从来没有计划）；
        * 返回带 ``error`` 的快照 ＝ 有这条记录，但读取/解析不成立（要说得出来）；
        * 返回 ``ok`` 的快照 ＝ 读到的最新一份。

        缓存键与 `_fold_tools` 同一套（接受帧数 + 事件数 + 已应用序号）：界面按帧读不算重活。
        """
        projection = self.projection
        events = tuple(projection.events)
        key = ("plan", projection.accepted_frames, len(events),
               projection.applied_sequence, id(reader))
        if self._plan_key == key:
            return self._plan
        names: dict[str, str] = {}
        latest = None
        for event in events:
            payload = event.payload if isinstance(event.payload, dict) else {}
            category = getattr(event, "category", "")
            if category == CATEGORY_TOOL_CALL:
                operation_id = str(payload.get("operationId") or "")
                if operation_id:
                    names[operation_id] = str(payload.get("toolName") or "")
                continue
            if category != CATEGORY_TOOL_RESULT:
                continue
            operation_id = str(payload.get("operationId") or "")
            if names.get(operation_id) != PLAN_TOOL:
                continue
            # 后写的胜：计划是"最后一次写下的那一份"，不是第一条。
            latest = (event, payload)
        snapshot = None
        if latest is not None:
            event, payload = latest
            envelope = getattr(event, "envelope", None)
            envelope = envelope if isinstance(envelope, dict) else {}
            event_id = str(envelope.get("eventId") or "")
            sequence = int(getattr(event, "sequence", 0) or 0)
            reference = dict(payload.get("outputRef") or {})
            digest = str(reference.get("digest") or payload.get("outputDigest") or "")
            if not digest:
                snapshot = PlanSnapshot(event_id=event_id, sequence=sequence,
                                        error="这条计划记录没有可读的输出摘要")
            elif reader is None:
                snapshot = PlanSnapshot(event_id=event_id, sequence=sequence,
                                        error="没有给读口，这条计划记录的输出读不到")
            else:
                try:
                    text = reader(digest, offset=0, max_bytes=int(
                        reference.get("totalBytes") or 16384))
                except Exception as error:  # noqa: BLE001 - 读失败要成为一条事实
                    snapshot = PlanSnapshot(
                        event_id=event_id, sequence=sequence,
                        error=f"读不到这条计划记录的输出：{error}")
                else:
                    snapshot = parse_plan_snapshot(
                        text, event_id=event_id, sequence=sequence)
            snapshot = replace(snapshot, turn_id=event.identity.turn_id or "")
        self._plan_key = key
        self._plan = snapshot
        return snapshot

    # ------------------------------------------------------------ 快照
    def _consistency(self, streams: dict[str, StreamState]) -> tuple[list[str], list[dict]]:
        """表现层的一致性结论（C5/C8 的**说法**；事实由 canonical 给）。"""
        issues: list[str] = []
        audit: list[dict] = []
        projection = self.projection
        answer = streams[STREAM_ANSWER]
        body = projection.model_text or ""
        if answer.complete and not answer.stale and answer.text and body:
            matches = projection.display_matches_durable
            if matches is None:
                matches = answer.text == body
            if not matches:
                issues.append(ISSUE_DISPLAY_TEXT)
                audit.append({"kind": ISSUE_DISPLAY_TEXT,
                              "detail": {"displayChars": len(answer.text),
                                         "durableChars": len(body)}})
        if answer.text and not body:
            # 草稿没有对应的 durable 正文：不许升格成答案（C8），也不许假装成功。
            issues.append(ISSUE_ANSWER_MISSING)
            audit.append({"kind": ISSUE_ANSWER_MISSING,
                          "detail": {"displayChars": len(answer.text)}})
        terminal = str(projection.terminal_state or "")
        attempts = self._finalization_attempts()
        payload = projection.terminal_payload if isinstance(projection.terminal_payload, dict) else {}
        # 合同层面的自洽检查（L2）：取消分支不许记 finalization，completed 必须有
        # 验证引用。视图不替 Harness 改这些记录，只把矛盾说出来。
        if terminal == TERMINAL_CANCELLED and attempts not in (None, 0):
            issues.append(ISSUE_TERMINAL_CONTRADICTION)
            audit.append({"kind": ISSUE_TERMINAL_CONTRADICTION,
                          "detail": {"cancelled_with_finalization_attempts": attempts}})
        if terminal == TERMINAL_COMPLETED and not payload.get("verificationId"):
            issues.append(ISSUE_TERMINAL_CONTRADICTION)
            audit.append({"kind": ISSUE_TERMINAL_CONTRADICTION,
                          "detail": {"completed_without_verification": True}})
        return issues, audit

    def _approval_raw(self, request, facts: tuple[ToolRow, ...]) -> dict:
        raw = dict(getattr(request, "raw", None) or {})
        summary = str(getattr(request, "summary", "") or "")
        if summary:
            raw.setdefault("summary", summary)
        operation_id = str(
            getattr(request, "operation_id", "")
            or raw.get("operationId")
            or getattr(getattr(request, "identity", None), "operation_id", "")
            or ""
        )
        if operation_id:
            raw.setdefault("operationId", operation_id)
            matched = next((row for row in facts if row.operation_id == operation_id), None)
            if matched is not None:
                if matched.tool_name and not raw.get("toolName"):
                    raw["toolName"] = matched.tool_name
                if matched.target and not raw.get("normalizedTarget"):
                    raw["normalizedTarget"] = matched.target
        if not raw.get("toolName") or not raw.get("normalizedTarget"):
            head, sep, rest = summary.partition(": ")
            if sep and head and not raw.get("toolName"):
                raw["toolName"] = head.strip()
            body = rest if sep else summary
            prefix, on_sep, target = body.partition(" on ")
            if on_sep:
                if prefix.strip() and not raw.get("toolName"):
                    raw["toolName"] = prefix.strip()
                cleaned = target.strip()
                if cleaned and cleaned != "<unknown target>" and not raw.get("normalizedTarget"):
                    raw["normalizedTarget"] = cleaned
        return raw

    def snapshot(self) -> Projection:
        """→ 一份不可变投影快照（面板/气泡/job 都从这个对象取同一份摘要）。"""
        with self.projection.read_lock():
            return self._snapshot()

    def _snapshot(self) -> Projection:
        projection = self.projection
        streams = {state.stream: state for state in projection.streams()}
        rows, fold_audit = self._fold_tools()
        #: 业务判定（活动行、结论行计数）读**完整事实**；`rows` 只是展示窗口（H0-F07）。
        facts = self._rows_all or rows
        approvals = projection.pending_approvals()
        terminal = str(projection.terminal_state or "")
        phase = self._phase()
        quiescence = self._quiescence()
        attempts = self._finalization_attempts()
        body = projection.model_text or ""
        answer = streams[STREAM_ANSWER]
        body_is_draft = bool(not body and answer.text)
        note = self._phase_note(terminal=bool(terminal), streams=streams,
                                rows=facts, approvals=approvals)
        consistency_issues, consistency_audit = self._consistency(streams)
        issues: list[str] = list(projection.issue_codes())
        for code in consistency_issues:
            if code not in issues:
                issues.append(code)
        audit = list(projection.audit_entries()) + list(fold_audit) + consistency_audit
        if len(audit) > AUDIT_LIMIT:
            audit = audit[len(audit) - AUDIT_LIMIT:]
        identity = projection.identity
        usage_block = getattr(projection, "terminal_payload", None)
        usage_block = (usage_block.get("usage")
                       if isinstance(usage_block, Mapping) else None)
        verification = self._verification_status(terminal)
        codes = self._reason_codes()
        primary = codes[0] if codes else ""
        answer_body = body
        if terminal == TERMINAL_BUDGET and body and delivery_has_empty_body(
            projection.events, projection.terminal_turn_id, projection.terminal_sequence,
        ):
            answer_body = ""
        specific = specific_terminal_summary(
            terminal, primary, self._harness_codes(), verification, body=answer_body)
        return Projection(
            session_id=identity.session_id if identity is not None else "",
            branch_id=identity.branch_id if identity is not None else "",
            turn_id=self._turn_id or str(projection.turn_id or ""),
            phase=phase,
            terminal_state=terminal,
            terminal_turn_id=str(projection.terminal_turn_id or ""),
            turn_generation=projection.turn_generation,
            applied_sequence=projection.applied_sequence,
            accepted_frames=projection.accepted_frames,
            usage=dict(usage_block) if isinstance(usage_block, Mapping) else {},
            outcome=OUTCOME_BY_TERMINAL.get(terminal, ""),
            progress_state=PROGRESS_ENDED if terminal else PROGRESS_RUNNING,
            body=body,
            body_is_draft=body_is_draft,
            draft=answer.text if body_is_draft else "",
            display_text=answer.text,
            reasoning=self._reasoning_text(streams),
            streams=tuple(
                DisplayStream(
                    stream=state.stream,
                    text=state.text,
                    revision=state.revision,
                    complete=state.complete,
                    stale=state.stale,
                    holes=tuple(state.holes),
                    dropped=state.dropped,
                )
                for state in (streams[name] for name in STREAMS)
            ),
            tools=rows,
            tools_all=facts,
            tools_total=len(facts),
            pending_approvals=tuple(
                PendingApproval(
                    notification_id=str(request.notification_id or ""),
                    request_id=request.request_id,
                    summary=request.summary[:512],
                    options=tuple(request.options),
                    expires_at=request.expires_at,
                    approval_revision=request.approval_revision,
                    target_digest=request.target_digest,
                    redelivered=bool((getattr(request, "raw", None) or {}).get("redelivered")),
                    operation_id=str(getattr(request, "operation_id", "") or ""),
                    child_task=str(getattr(request, "child_task", "") or ""),
                    raw=self._approval_raw(request, facts),
                )
                for request in approvals
            ),
            quiescence=quiescence,
            finalization_attempts=attempts,
            percent=projection.percent,
            note="" if terminal else note,
            # 计划读取器跟着快照走：调用方（`harness_lane.last_view`）拿到的通常是快照，
            # 而"计划是什么"只有活投影能回答。见 `Projection.plan_reader` 的注释。
            plan_reader=self.plan_snapshot,
            summary=self._summary(facts, primary, specific),
            summary_detail=self._summary_detail(codes),
            specific_terminal_summary=bool(specific),
            delivery_status=self._delivery_status(terminal, facts),
            verification_status=verification,
            summary_kind=self._summary_kind(terminal),
            reason_codes=codes,
            harness_reason_codes=self._harness_codes(),
            projection_digest=self._projection_digest(),
            stale=self._stale_now(streams, facts),
            resync_required=projection.needs_resync,
            needs_durable_fetch=projection.needs_resync,
            can_cancel=(not terminal) and phase == PHASE_RUNNING,
            can_retry=self._retry_allowed(terminal=terminal, quiescence=quiescence),
            # 解冻只认"这一件已经有人核对过"（D4.5-A1）：`sideEffectUnknown` 是终态
            # 记下的历史事实，它不会因为时间过去而变；人核对之后才允许继续。核对结论
            # 说"仍未知"也算核对过（用户承担了确认），但那一刻的事实会留在
            # `unknown_facts` 里，不许抹掉。
            #
            # H0-F05：「继续」是**没做成之后**的入口，`completed` 一档不许成立。
            # 修前这里是 `bool(terminal) and not pending`——于是正常收口的一轮也
            # `can_continue=True`，面板随即弹出一张标题写死"这一轮没有做成"的恢复卡。
            can_continue=(bool(terminal)
                          and terminal != TERMINAL_COMPLETED
                          and not self._pending_for_this_turn(terminal)),
            pending_items=self._pending_items(),
            reconcile_pending=self._reconcile_pending,
            reconcile_records=self._reconcile_records,
            unknown_facts=self._unknown_facts(),
            issues=tuple(issues),
            audit=tuple(audit),
        )
