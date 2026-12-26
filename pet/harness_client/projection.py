# -*- coding: utf-8 -*-
"""连接侧**唯一**的只读折叠：durable 顺序、display 覆盖算术、终态对账、审批与诊断。

这是 4.5 面板 / 气泡 / 任务中心 / headless **共用**的那一份只读投影。它不写盘、
不是会话真相：真相在 Harness 的 journal（R1），这里只是"从事件流里算出来的
当时视图"，`reset()` 之后由 `event.fetch` 重建。

它也是**唯一**做折叠的地方（R2-Wiring 的决定，`evidence/45/r2-wiring-report.md`）：

* durable：去重（同一 sequence 只应用一次）、越界缓冲、洞只报告不渲染；
* display：`coversFromRevision <= 已应用 + 1` 才算覆盖，洞只报告不拼接；
* 终态：正文由 durable `model_message` 的 text 块重建并与 display 对账（C5），
  终态之后到达的一律只入审计（迟到不翻案）——**按回合**：同一 `(session, branch)`
  上下一个回合带着它自己的 `turnId` 到达时，投影换到那个回合的作用域（D1.5-3），
  于是"上一个回合的终态"永远不会被当成"这个回合的结论"；
* 审批、诊断（进度/说明）、`server.notice` 的重同步。

上层的 `pet.assistant.harness_projection` 只读这里的输出（`StreamState` /
`DurableEvent` / `terminal_*` / 计数与审计），产出界面视图、产品码表与摘要；
它**不**再自己做一遍覆盖算术或去重 —— 两处算法就是两套真相。

两条不可省的口径（ipc-v1 §6）：

- durable 有洞就**不渲染**，先 `event.fetch` 补齐（本模块只标记洞，补洞是
  客户端的活，因为它要发请求而读线程不能自己等自己的响应）；
- display 的洞只能在后续帧 `coversFromRevision <= 已应用 + 1` 时才算覆盖；
  否则停止投影、标 `display_gap`，正文等 durable 重建。
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping

from .errors import HarnessProtocolError
from .identity import SessionIdentity

#: durable 事件类别（events.schema.json 的 `category` 枚举里本切片用到的那些）。
TERMINAL_CATEGORY = "turn_terminal"
MODEL_MESSAGE_CATEGORY = "model_message"
PERMISSION_DECISION_CATEGORY = "permission_decision"
#: 取消裁决记录（D4.5-A6）。它**按设计**在终态之后发布：终态是逻辑封口，这份记录补的是
#: 物理静止的作证。所以它不能被当成"迟到事件"丢掉。
CANCEL_RESOLUTION_CATEGORY = "cancel_resolution"

#: 这份记录必须有、且客户端会逐项检查的 19 个字段（`cancelPayload` 的 required 列表）。
CANCEL_RESOLUTION_FIELDS = (
    "cancelReason",
    "requestedBy",
    "requestedAt",
    "ackAt",
    "summaryKind",
    "modelCallsAfterCancel",
    "finalizationAttemptsAfterCancel",
    "toolResolutions",
    "partialResultsDigest",
    "partialResultsRef",
    "logicalResultSettled",
    "executionQuiescent",
    "sideEffectUnknown",
    "gracefulWindowMs",
    "forcedTermination",
    "cascadedChildTurns",
    "reconcileOwner",
    "partialFacts",
    "quiescenceAttested",
)

#: display 的三条流（`ipc.schema.json::displayEventFrameParams.stream`）。每条流有
#: 自己的 revision 计数，互不比较（C10）。
STREAM_ANSWER = "assistant_text"
STREAM_REASONING = "assistant_reasoning"
STREAM_TOOL = "tool_output"
KNOWN_STREAMS = (STREAM_ANSWER, STREAM_REASONING, STREAM_TOOL)

#: display 帧的 `purpose`（`ipc.schema.json::displayEventFrameParams.purpose`）。`stream`
#: 说的是"这是模型回复的哪一半"，`purpose` 说的是"这次请求是被要求做什么的"——两者互不
#: 推出。一个压缩了自己历史的回合会请模型为被切掉的那段写摘要：那份摘要是要跟压缩切点
#: 一起存档的，**不是发给人的消息**，而它在 `assistant_text` 上和答案逐字节没有区别，
#: 只有这个字段能把它们分开。
PURPOSE_ANSWER = "answer"
PURPOSE_COMPACTION_SUMMARY = "compactionSummary"
KNOWN_PURPOSES = (PURPOSE_ANSWER, PURPOSE_COMPACTION_SUMMARY)
#: schema 声明的 `default`。这个字段出现之前录下的帧是**答案**：缺省读成摘要等于把正文
#: 静默丢掉，那是比"摘要混进正文"更坏的错（两种错都不可接受，但丢正文没法事后发现）。
DEFAULT_DISPLAY_PURPOSE = PURPOSE_ANSWER

#: 线缆层的问题码。字面量与 `pet.assistant.harness_projection.ISSUE_*` 一致：
#: 这里记"这条流量能不能用"，那一层把它翻译成给界面看的话（同一套词，不另造）。
AUDIT_DUPLICATE = "duplicate_event_ignored"
AUDIT_LATE = "late_event_audited"
AUDIT_FOREIGN = "foreign_identity_ignored"
AUDIT_UNKNOWN = "unknown_payload_ignored"
AUDIT_DISPLAY_GAP = "display_gap_detected"
AUDIT_DISPLAY_DIGEST = "display_digest_mismatch"
AUDIT_DIAGNOSTIC_TEXT = "diagnostic_text_rejected"
AUDIT_RESYNC = "resync_required"
AUDIT_CANCEL_RESOLUTION = "cancel_resolution_malformed"
AUDIT_SEQUENCE_GAP = "durable_sequence_gap"

#: 审计上限：投影是旁路，畸形流不许把界面撑爆。
AUDIT_LIMIT = 64

#: 同一个 `(session, branch)` 上留多少条"上一回合"的摘要。**不参与投影**：视图只由
#: 本回合的事件算出来，这里只留给诊断与证据（"第 2 回合的终态不是第 1 回合的"）。
TURN_HISTORY_LIMIT = 8
EARLY_FRAME_LIMIT = 64
EARLY_FRAME_CHARS = 256 * 1024
EARLY_TURN_LIMIT = 4
EARLY_LOSSY_LIMIT = EARLY_FRAME_LIMIT // 2
EARLY_LOSSY_CHARS = EARLY_FRAME_CHARS // 2


@dataclass(frozen=True)
class EventIdentity:
    profile_id: str
    backend_id: str
    session_id: str
    branch_id: str
    instance_id: str
    instance_epoch: int
    turn_id: str | None = None
    request_id: str | None = None
    operation_id: str | None = None

    @classmethod
    def from_wire(cls, value: Mapping[str, Any]) -> "EventIdentity":
        try:
            return cls(
                profile_id=str(value["profileId"]),
                backend_id=str(value["backendId"]),
                session_id=str(value["sessionId"]),
                branch_id=str(value["branchId"]),
                instance_id=str(value.get("instanceId", "")),
                instance_epoch=int(value.get("instanceEpoch") or 0),
                turn_id=value.get("turnId"),
                request_id=value.get("requestId"),
                operation_id=value.get("operationId"),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise HarnessProtocolError(f"identity on the wire is malformed: {error}") from error

    @property
    def key(self) -> tuple[str, str]:
        return (self.session_id, self.branch_id)

    def session(self) -> SessionIdentity:
        """线上四元组 → 会话身份（实例字段由连接提供，不从线缆抄回调用方）。"""
        return SessionIdentity(
            profile_id=self.profile_id,
            backend_id=self.backend_id,
            session_id=self.session_id,
            branch_id=self.branch_id,
        )


@dataclass(frozen=True)
class DurableEvent:
    """不可丢、不可乱序的那一类。"""

    identity: EventIdentity
    sequence: int
    category: str
    payload: Mapping[str, Any]
    envelope: Mapping[str, Any]
    delivery: str = "live"
    subscription_id: str | None = None
    raw: Mapping[str, Any] | None = None

    @property
    def droppable(self) -> bool:
        return False


@dataclass(frozen=True)
class DisplayUpdate:
    identity: EventIdentity
    stream: str
    revision: int
    covers_from_revision: int
    mode: str
    text: str
    complete: bool
    #: 这次文本是被要求做什么用的。缺省 `answer`：老帧（没有这个字段）里的文本是答案，
    #: 读成摘要是把正文丢掉（见 `DEFAULT_DISPLAY_PURPOSE`）。
    purpose: str = DEFAULT_DISPLAY_PURPOSE
    dropped_since_last: int = 0
    text_digest: str | None = None
    raw: Mapping[str, Any] | None = None

    @property
    def droppable(self) -> bool:
        return True


# 界面状态行的短预览长度上限（不是完整事实的存储上限）。
DIAGNOSTIC_PREVIEW_CHARS = 160


@dataclass(frozen=True)
class DiagnosticUpdate:
    identity: EventIdentity
    kind: str
    level: str = "info"
    percent: float | None = None
    dropped_since_last: int = 0
    note: str | None = None
    raw: Mapping[str, Any] | None = None

    @property
    def droppable(self) -> bool:
        return True


@dataclass(frozen=True)
class ApprovalRequest:
    """`approval.request` 通知：审批对的第二跳由调用方去应答。"""

    identity: EventIdentity
    request_id: str
    approval_revision: int
    expires_at: str
    target_digest: str
    summary: str
    options: tuple[str, ...] = ("allow", "deny")
    notification_id: str | None = None
    #: 这条审批属于哪个操作（服务端 `approval.request` 的 `operationId`）。审批应答要把
    #: 它一起报回去：D4.5-A2 之后服务端按 session+branch+turn+operation 全作用域核对，
    #: 只报 requestId 会被拒（`-32042`）。
    operation_id: str | None = None
    raw: Mapping[str, Any] | None = None

    @property
    def route_identity(self):
        delegation = (self.raw or {}).get("delegation") or {}
        parent = delegation.get("parentIdentity")
        return EventIdentity.from_wire(parent) if isinstance(parent, Mapping) else self.identity

    @property
    def child_task(self) -> str:
        """这条审批是**子任务**问的（`delegation.taskId`）；不是子任务就是空串。

        它决定界面要不要写明"谁在问"：一条来自子任务的审批与父回合自己的一条长得
        一样，用户按"允许"之前得知道是哪个 child 想动东西。子任务的审批**没有**
        第二套应答通道——`route_identity` 一直把它送回父回合那一条。
        """
        delegation = (self.raw or {}).get("delegation") or {}
        if not isinstance(delegation, Mapping):
            return ""
        return str(delegation.get("taskId") or "")

    @property
    def droppable(self) -> bool:
        return False


@dataclass(frozen=True)
class ServerNotice:
    kind: str
    params: Mapping[str, Any]

    @property
    def droppable(self) -> bool:
        return False


@dataclass(frozen=True)
class SequenceGapNotice:
    expected: int
    got: int
    session_id: str
    branch_id: str

    @property
    def droppable(self) -> bool:
        return False


@dataclass(frozen=True)
class DisplayGapNotice:
    stream: str
    expected_from: int
    got: int
    session_id: str
    branch_id: str

    @property
    def droppable(self) -> bool:
        return False


@dataclass(frozen=True)
class ProtocolNotice:
    """服务端说了本客户端不认识的话：记录，不猜。"""

    message: str
    raw: Mapping[str, Any]

    @property
    def droppable(self) -> bool:
        return True


@dataclass(frozen=True)
class StreamState:
    """一条 display 流的只读状态（对外只给这一份，内部可变态不外泄）。"""

    stream: str
    text: str = ""
    revision: int = 0
    complete: bool = False
    draft: bool = True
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


def event_from_notification(params: Mapping[str, Any]) -> Any:
    """把一个 `event` 通知变成类型化对象；类别不认识就是协议错误。"""
    traffic = params.get("class")
    if traffic == "durable":
        envelope = params.get("envelope")
        if not isinstance(envelope, Mapping):
            raise HarnessProtocolError("durable frame without an envelope")
        identity = EventIdentity.from_wire(envelope.get("identity") or {})
        return DurableEvent(
            identity=identity,
            sequence=int(params.get("sequence") or envelope.get("sequence") or 0),
            category=str(envelope.get("category") or ""),
            payload=envelope.get("payload") or {},
            envelope=envelope,
            delivery=str(params.get("delivery") or "live"),
            subscription_id=params.get("subscriptionId"),
            raw=dict(params),
        )
    if traffic == "display":
        return DisplayUpdate(
            identity=EventIdentity.from_wire(params.get("identity") or {}),
            stream=str(params.get("stream") or ""),
            revision=int(params.get("revision") or 0),
            covers_from_revision=int(params.get("coversFromRevision") or 1),
            mode=str(params.get("mode") or "delta"),
            text=str(params.get("text") or ""),
            complete=bool(params.get("complete")),
            purpose=str(params.get("purpose") or DEFAULT_DISPLAY_PURPOSE),
            dropped_since_last=int(params.get("droppedSinceLast") or 0),
            text_digest=params.get("textDigest"),
            raw=dict(params),
        )
    if traffic == "diagnostic":
        percent = params.get("percent")
        return DiagnosticUpdate(
            identity=EventIdentity.from_wire(params.get("identity") or {}),
            kind=str(params.get("kind") or ""),
            level=str(params.get("level") or "info"),
            percent=float(percent) if isinstance(percent, (int, float)) else None,
            dropped_since_last=int(params.get("droppedSinceLast") or 0),
            note=params.get("note"),
            raw=dict(params),
        )
    raise HarnessProtocolError(f"unknown traffic class {traffic!r}")


def durable_from_envelope(envelope: Mapping[str, Any]) -> DurableEvent:
    """裸事件封套（没有 `class` 包裹的那种）→ 类型化 durable。

    生产链路上客户端总是在 `event` 通知里收到它；这里保留直接喂封套的入口，给
    重放/巡检与测试用，解析规则只有这一处。
    """
    return DurableEvent(
        identity=EventIdentity.from_wire(envelope.get("identity") or {}),
        sequence=int(envelope.get("sequence") or 0),
        category=str(envelope.get("category") or ""),
        payload=envelope.get("payload") if isinstance(envelope.get("payload"), Mapping) else {},
        envelope=envelope,
        delivery="envelope",
        raw=dict(envelope),
    )


def approval_from_notification(params: Mapping[str, Any]) -> ApprovalRequest:
    options = params.get("options") or ["allow", "deny"]
    return ApprovalRequest(
        identity=EventIdentity.from_wire(params.get("identity") or {}),
        request_id=str(params.get("requestId") or ""),
        approval_revision=int(params.get("approvalRevision") or 1),
        expires_at=str(params.get("expiresAt") or ""),
        target_digest=str(params.get("targetDigest") or ""),
        summary=str(params.get("summary") or ""),
        options=tuple(str(item) for item in options),
        notification_id=params.get("notificationId"),
        operation_id=params.get("operationId"),
        raw=dict(params),
    )


@dataclass
class _StreamState:
    """一条 display 流的**可变**累积态（对外只暴露 :class:`StreamState`）。"""

    revision: int = 0
    text: str = ""
    draft: bool = True
    complete: bool = False
    stale: bool = False
    holes: list = field(default_factory=list)
    dropped: int = 0

    def snapshot(self, stream: str) -> StreamState:
        return StreamState(
            stream=stream,
            text=self.text,
            revision=self.revision,
            complete=self.complete,
            draft=self.draft,
            stale=self.stale,
            holes=tuple(self.holes),
            dropped=self.dropped,
        )


class SessionProjection:
    """一个 (session, branch) 的只读视图。所有公开方法都是线程安全的。

    `identity` 可以给 `None`：第一次收到事件时按线上四元组绑定（给"先拿到帧、
    后知道是谁"的只读消费方用；客户端自己总是先有身份）。
    """

    def __init__(self, identity: SessionIdentity | None = None, *, max_events: int = 4000):
        self.identity = identity
        self.max_events = int(max_events)
        self._lock = threading.RLock()
        self._fact_revision = 0
        self.reset()

    # ---------------------------------------------------------------- 状态
    def reset(self) -> None:
        with self._lock:
            # 回合作用域代次与"上一回合"记录是**单调**的旁注，不是这份视图的状态：
            # 全量重同步（`server.notice resync=full_required` → 客户端 `reset()`）之后
            # 事件会被重放，代次必须继续往前走。把它清零会让一个正在等终态的回合
            # （基线 = 代次）永远等不到——那等于用"重连"把回合弄丢。
            generation = int(getattr(self, "turn_generation", 0) or 0)
            previous_turns = list(getattr(self, "previous_turns", []) or [])
            self.applied_sequence = 0
            self._history_floor = getattr(self, "_history_floor", -1)
            self._history_version = getattr(self, "_history_version", 0)
            self._turn_start_sequence = None
            self._receipt_turn = None
            self._resync_generation = getattr(self, "_resync_generation", 0) + 1
            self._early_frames: dict[str, list[tuple[Any, int]]] = {}
            self.events: list[DurableEvent] = []
            self._pending_events: dict[int, DurableEvent] = {}
            self.model_text: str | None = None
            self.model_reasoning: str = ""
            self.finish_reason: str = ""
            self.terminal_state: str | None = None
            self.terminal_payload: Mapping[str, Any] | None = None
            self.turn_id: str | None = None
            #: 当前回合的作用域代次：换回合就 +1（判"这份终态是不是本回合的"的唯一依据，
            #: 见 `_turn_starts_here`）。
            self.turn_generation = generation
            #: 那个终态是**哪个回合**的（终态事件的 turnId；没有 turnId 的封套退回
            #: 当前回合）。客户端按它判断"等到的终态是不是我等的那一个"。
            self.terminal_turn_id: str | None = None
            #: 终态事件的 durable 序号（诊断/证据用；也挡住"回退到旧回合"）。
            self.terminal_sequence: int | None = None
            #: 取消裁决记录：turnId → {turnId, eventId, sequence, record}。按回合存，
            #: 有上限；这份东西**不是**摘要，就是 durable 事件里的那份对象。
            self.cancel_resolutions: dict[str, dict] = dict(
                getattr(self, "cancel_resolutions", {}) or {}
            )
            #: 已经结束的回合的摘要（有上限，只读诊断面，不影响本回合视图）。
            self.previous_turns: list[dict] = previous_turns
            self.display: dict[str, _StreamState] = {}
            self.display_gap = False
            self.pending_gap: tuple[int, int] | None = None
            self.duplicates = 0
            self.stale_display_frames = 0
            #: 压缩摘要的 display 帧数。它们**不进**任何正文流：摘要不是发给人的消息，
            #: 只在与压缩切点一起存档的那份记录里有位置。计数只为了"这类帧来过"，不是为了
            #: 让它们算进正文。
            self.compaction_summary_frames = 0
            self.late_events = 0
            self.foreign_events = 0
            self.approvals: dict[str, ApprovalRequest] = {}
            self.display_matches_durable: bool | None = None
            self.receipts: dict[str, Mapping[str, Any]] = {}
            self.percent: int | None = None
            self.diagnostic_note: str = ""
            self.diagnostic_full_note: str = ""
            self.resync_required = False
            self.issues: list[str] = []
            self.audit: list[dict] = []
            self.accepted_frames = 0

    @property
    def high_watermark(self) -> int:
        with self._lock:
            return self.applied_sequence

    @property
    def terminal(self) -> bool:
        with self._lock:
            return self.terminal_state is not None

    @property
    def needs_resync(self) -> bool:
        """这份投影现在还能不能信（洞 / 过期游标 / 服务端要求全量重同步）。"""
        with self._lock:
            return bool(self.resync_required or self.display_gap
                        or self.pending_gap is not None)

    def display_text(self, stream: str = STREAM_ANSWER) -> str:
        with self._lock:
            state = self.display.get(stream)
            return state.text if state is not None else ""

    def is_draft(self, stream: str = STREAM_ANSWER) -> bool:
        with self._lock:
            state = self.display.get(stream)
            return state.draft if state is not None else True

    def stream_state(self, stream: str) -> StreamState:
        """一条流的状态（没收到过就是空态，不抛）。"""
        with self._lock:
            state = self.display.get(stream)
            return state.snapshot(stream) if state is not None else StreamState(stream=stream)

    def streams(self) -> tuple[StreamState, ...]:
        """三条已知流的状态（顺序固定，界面按它画三行）。"""
        with self._lock:
            return tuple(self.stream_state(name) for name in KNOWN_STREAMS)

    def read_lock(self):
        """Keep a compound projection read on one applied frame."""
        return self._lock

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "appliedSequence": self.applied_sequence,
                "terminalState": self.terminal_state,
                "turnId": self.turn_id,
                "turnGeneration": self.turn_generation,
                "terminalTurnId": self.terminal_turn_id,
                "terminalSequence": self.terminal_sequence,
                "previousTurns": [dict(row) for row in self.previous_turns],
                "modelText": self.model_text,
                "modelReasoning": self.model_reasoning,
                "finishReason": self.finish_reason,
                "displayText": self.display_text(STREAM_ANSWER),
                "displayGap": self.display_gap,
                "pendingGap": self.pending_gap,
                "duplicates": self.duplicates,
                "staleDisplayFrames": self.stale_display_frames,
                "lateEvents": self.late_events,
                "foreignEvents": self.foreign_events,
                "events": len(self.events),
                "approvals": sorted(self.approvals),
                "percent": self.percent,
                "diagnosticNote": self.diagnostic_note,
                "diagnosticFullNote": self.diagnostic_full_note,
                "resyncRequired": self.resync_required,
                "needsResync": self.needs_resync,
                "streams": [state.as_dict() for state in self.streams()],
                "issues": list(self.issues),
            }

    def _turn_starts_here(self, turn_id: Any, sequence: int | None = None) -> bool:
        """这条流量是不是**另一个回合**的开始（本回合作用域要换）。

        判据只有 turnId 一个，因为这是唯一能把两件事分开的东西：

        * "终态之后同回合的迟到事件"（ipc-v1 §6：迟到不翻案）—— 同一个 turnId；
        * "同一分支上的下一个回合"—— 它自己的 turnId（harness 在 `start_turn` 里生成，
          随每条事件的 identity 下来，也随提交回执回到客户端）。

        修前这两件事被当成同一件：第 2 个回合的第一条事件直接算"迟到"，于是分支上**上
        一个回合的终态**一直戴着"当前终态"的帽子（D1.5-3 §1 的 `elapsedSeconds=0.01`）。

        两道护栏，都是为了"只许往前、不许回退"：

        * 已经结束过的回合（`previous_turns` 里记着的）不会重新成为当前回合；
        * durable 事件比已发布的终态更早时，不换回合（重放/补洞不把作用域拉回去）。
        """
        if not turn_id:
            return False
        wanted = str(turn_id)
        if not self.turn_id:
            return False
        if wanted == str(self.turn_id):
            return False
        if self._known_previous_turn(wanted):
            return False
        if sequence is not None and self.terminal_sequence is not None:
            return int(sequence) > int(self.terminal_sequence)
        return True

    def _note_turn(self, turn_id: Any, sequence: int | None = None) -> None:
        """这条流量要不要开/换一个回合作用域（要换就清掉上一个回合的状态）。

        调用方负责历史边界准入；这里仅处理已获准的流量和回合作用域。
        没有 turnId 的流量（老封套/不携带回合的事件）一律算当前回合，绝不自己猜一个。
        """
        if not turn_id:
            return
        if not self.turn_id or self._turn_starts_here(turn_id, sequence):
            self._begin_turn(str(turn_id))

    def _begin_turn(self, turn_id: str) -> None:
        """换到另一个回合的作用域。

        要清的是"这一回合现在是什么"，不是会话历史：终态、正文、三条 display 流、
        进度与待批都是**上一个回合**的结论，留着就会被当成这一回合的（用户可见的假完成）。
        display 流必须清空而不是续写：服务端的 streaming revision 每个模型轮都从 1 重来
        （`StreamingSink::new`），不清就会把新回合的每一帧都判成过期帧。
        `applied_sequence` / `receipts` / `issues` / `audit` 是**分支级**事实，保留。

        **第一个回合不清**：那时不存在"上一个回合"的结论，而先到的 display / 审批帧
        （它们的封套不带 turnId）恰恰属于这一个回合——清了就是把本回合已有的事实变成
        "从未发生"（display 与 durable 正文就再也对不上）。
        """
        previous = self.turn_id
        if previous:
            self.previous_turns.append({
                "turnId": previous,
                "terminalState": self.terminal_state,
                "terminalSequence": self.terminal_sequence,
                "lastSequence": self.applied_sequence,
            })
            del self.previous_turns[:-TURN_HISTORY_LIMIT]
        self.turn_id = turn_id
        self._receipt_turn = None
        self._turn_start_sequence = None
        self.turn_generation += 1
        if not previous:
            return
        self.terminal_state = None
        self.terminal_payload = None
        self.terminal_turn_id = None
        self.terminal_sequence = None
        self.model_text = None
        self.model_reasoning = ""
        self.finish_reason = ""
        self.display = {}
        self.display_gap = False
        self.display_matches_durable = None
        self.percent = None
        self.diagnostic_note = ""
        self.diagnostic_full_note = ""
        # 待批按**回合归属**清：审批帧（control 通道）可能比本回合的第一条 durable 事件
        # 先到，`clear()` 会把刚到的这张卡一起抹掉，用户看到的是一个填不完的审批。
        # 只留本回合的请求；属性不明（没有 turnId 的老封套）的也留——丢掉等于放弃应答。
        self.approvals = {
            request_id: request
            for request_id, request in self.approvals.items()
            if str(request.route_identity.turn_id or "") in ("", turn_id)
        }
        # 事件表是**视图**的原料（`harness_projection` 用它算工具行）：本回合的视图
        # 只许由本回合的事件算出来，所以旧回合的行不再留在这里（历史在 store 里）。
        self.events = []

    @property
    def current_turn(self) -> str:
        """当前作用域的回合（= 最近一条事件的 turnId，或调用方绑定的那个）。"""
        with self._lock:
            return str(self.turn_id or "")

    # ------------------------------------------------------------ 审计
    def record_issue(self, kind: str, detail: Any = None) -> None:
        """记一条"这条流量能不能用"的事实（代码与审计各留一份，有上限）。"""
        with self._lock:
            code = str(kind)
            if code not in self.issues:
                self.issues.append(code)
            self.audit.append({"kind": code, "detail": detail})
            if len(self.audit) > AUDIT_LIMIT:
                del self.audit[0:len(self.audit) - AUDIT_LIMIT]

    def issue_codes(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self.issues)

    def note_issue(self, kind: str) -> None:
        """只记码不记细节（给"重复帧"这类会刷屏的事实）。"""
        with self._lock:
            code = str(kind)
            if code not in self.issues:
                self.issues.append(code)

    def audit_entries(self) -> tuple[dict, ...]:
        with self._lock:
            return tuple(dict(entry) for entry in self.audit)

    # --------------------------------------------------------- 身份绑定
    def bind_identity(self, identity: SessionIdentity) -> None:
        with self._lock:
            if self.identity is None:
                self.identity = identity

    def _accept_wire(self, wire: EventIdentity) -> bool:
        """身份准入：第一个身份定义这份投影，别的会话/分支只入审计。"""
        if self.identity is None:
            try:
                self.identity = wire.session()
            except ValueError as error:
                self.record_issue(AUDIT_UNKNOWN, {"identity": str(error)})
                return False
            return True
        if (wire.session_id, wire.branch_id) != self.identity.key:
            self.foreign_events += 1
            self.record_issue(
                AUDIT_FOREIGN,
                {"sessionId": wire.session_id, "branchId": wire.branch_id},
            )
            return False
        return True

    # ------------------------------------------------------------- durable
    def recent_events(self, limit: int) -> tuple[DurableEvent, ...]:
        with self._lock:
            return tuple(self.events[-limit:])

    @property
    def history_floor(self) -> int:
        with self._lock:
            return self._history_floor

    @property
    def history_revision(self) -> tuple[int, int]:
        with self._lock:
            return self._history_version, self._history_floor

    def apply_fact_revision(self, revision: int) -> bool:
        with self._lock:
            if revision <= self._fact_revision:
                return False
            self._fact_revision = revision
            return True

    def apply_history_boundary(self, through: int, *, version: int | None = None,
                               notices: list[Any] | None = None) -> bool:
        with self._lock:
            if version is not None:
                if version <= self._history_version or through < self._history_floor:
                    return False
                self._history_version = version
            elif through <= self._history_floor:
                return False
            self._history_floor = through
            self.events[:] = [event for event in self.events if event.sequence > through]
            self._receipt_turn = None
            # Unknown lossy frames cannot provide proof across a cut. Keep reliable
            # candidates until ordered durable evidence can settle their route.
            self._early_frames = {
                turn: reliable for turn, bucket in self._early_frames.items()
                if (reliable := [(frame, size) for frame, size in bucket
                                 if isinstance(frame, ApprovalRequest)])
            }
            self.approvals = {key: value for key, value in self.approvals.items()
                              if self.permits_ephemeral(value.route_identity.turn_id)}
            if not self._durable_turn_is_visible():
                self.display.clear()
                self.display_gap = False
                self.model_text = None
                self.model_reasoning = ''
            released = self._advance_history_cursor(through)
            if notices is not None:
                notices.extend(released)
            return True

    def _advance_history_cursor(self, through: int) -> list[Any]:
        if through > self.applied_sequence:
            for seq in sorted(self._pending_events):
                if seq > through:
                    break
                self._apply_hidden_fact(self._pending_events.pop(seq))
            self.applied_sequence = max(through, self.applied_sequence)
        next_event = self._pending_events.pop(self.applied_sequence + 1, None)
        if next_event is not None:
            return self.apply_durable(next_event)
        elif self._pending_events:
            self.pending_gap = (self.applied_sequence + 1, min(self._pending_events) - 1)
        else:
            self.pending_gap = None
        return []

    def _apply_hidden_fact(self, event: DurableEvent) -> None:
        if event.category == CANCEL_RESOLUTION_CATEGORY:
            self._absorb_cancel_resolution(event)
        elif event.category == TERMINAL_CATEGORY:
            self._early_frames.pop(event.identity.turn_id, None)
            if event.identity.turn_id == self.turn_id:
                self._record_terminal(event)

    def _record_terminal(self, event: DurableEvent) -> None:
        if self.terminal_state is not None:
            return
        self.terminal_state = str(event.payload.get('terminalState') or '')
        self.terminal_payload = event.payload
        self.terminal_turn_id = str(event.identity.turn_id or '') or self.turn_id
        self.terminal_sequence = int(event.sequence)
        self._finalize_display()

    def _durable_turn_is_visible(self) -> bool:
        return (self._turn_start_sequence is not None
                and self._turn_start_sequence > self._history_floor)

    def permits_ephemeral(self, turn_id) -> bool:
        with self._lock:
            return self._history_floor < 0 or bool(
                turn_id and turn_id == self.turn_id
                and (self._durable_turn_is_visible() or self._receipt_turn == turn_id))

    def _known_previous_turn(self, turn_id: str) -> bool:
        return any(row.get('turnId') == turn_id for row in self.previous_turns)

    def _hold_ephemeral(self, frame) -> None:
        reliable = isinstance(frame, ApprovalRequest)
        turn_id = (frame.route_identity if reliable else frame.identity).turn_id
        if not turn_id or turn_id == self.turn_id or self._known_previous_turn(turn_id):
            return
        bucket = self._early_frames.get(turn_id)
        if bucket is None and len(self._early_frames) >= EARLY_TURN_LIMIT:
            victim = next((turn for turn, items in self._early_frames.items()
                           if not any(isinstance(item, ApprovalRequest) for item, _ in items)), None)
            if victim is not None:
                del self._early_frames[victim]
            else:
                if reliable:
                    self.require_resync('early_approval_overflow')
                return
        if bucket is None:
            bucket = []
        if reliable and any(isinstance(item, ApprovalRequest) and item.request_id == frame.request_id
                            for item, _ in bucket):
            return
        size = len(repr(frame.raw or frame))
        count_limit = EARLY_FRAME_LIMIT if reliable else EARLY_LOSSY_LIMIT
        char_limit = EARLY_FRAME_CHARS if reliable else EARLY_LOSSY_CHARS
        if len(bucket) >= count_limit or sum(n for _, n in bucket) + size > char_limit:
            if reliable:
                self.require_resync('early_approval_overflow')
            return
        bucket.append((frame, size))
        self._early_frames[turn_id] = bucket

    def _release_ephemeral(self) -> list[Any]:
        released = []
        bucket = self._early_frames.pop(self.turn_id, ())
        for frame, _ in bucket:
            if isinstance(frame, ApprovalRequest):
                if self.note_approval(frame):
                    released.append(frame)
            elif isinstance(frame, DisplayUpdate):
                released.append(frame)
                released.extend(self.apply_display(frame))
            else:
                self.apply_diagnostic(frame)
                released.append(frame)
        return released

    def seed_history_cursor(self, through: int) -> list[Any]:
        with self._lock:
            return self._advance_history_cursor(through)

    def apply_recent(self, events: tuple[DurableEvent, ...]) -> list[Any]:
        """Seed a deliberate history window without dropping live events already buffered."""
        notices = []
        if not events:
            return notices
        with self._lock:
            cursor = events[0].sequence - 1
            if self.applied_sequence < cursor or self.resync_required:
                pending = self._pending_events
                approvals, live_turn, live_display = self.approvals, self.turn_id, self.display
                last_turn = next((event.identity.turn_id for event in reversed(events)
                                  if event.identity.turn_id), None)
                historical = {event.identity.turn_id for event in events} - {last_turn}
                early = {
                    turn: retained for turn, bucket in self._early_frames.items()
                    if turn not in historical and (retained := [
                        (frame, size) for frame, size in bucket
                        if turn == last_turn or isinstance(frame, ApprovalRequest)
                    ])
                }
                old_proof = self.permits_ephemeral(live_turn)
                if self.resync_required:
                    early = {}
                self.reset()
                self._early_frames = early
                if not old_proof:
                    approvals, live_display = {}, {}
                self.applied_sequence = cursor
                self._pending_events = {seq: event for seq, event in pending.items() if seq > cursor}
            else:
                approvals, live_turn, live_display = {}, None, {}
            for event in events:
                if event.sequence > self.applied_sequence:
                    notices.extend(self.apply_durable(event))
            if not self.terminal and self.permits_ephemeral(self.turn_id):
                self.approvals.update({request_id: request for request_id, request in approvals.items()
                                       if request.route_identity.turn_id in (None, "", self.turn_id)})
            if live_turn == self.turn_id and live_display:
                self.display = live_display
                self._refresh_gap()
                if self.terminal:
                    self._finalize_display()
        return notices

    def apply_durable(self, event: DurableEvent) -> list[Any]:
        """应用一条 durable 事件，返回需要调用方处置的通知（洞 / 重复）。"""
        with self._lock:
            notices: list[Any] = []
            if not self._accept_wire(event.identity):
                return notices
            sequence = int(event.sequence)
            if sequence <= self._history_floor:
                self._apply_hidden_fact(event)
                return notices
            if sequence <= self.applied_sequence:
                self.duplicates += 1
                self.note_issue(AUDIT_DUPLICATE)
                return notices
            if sequence != self.applied_sequence + 1:
                if sequence not in self._pending_events:
                    self._pending_events[sequence] = event
                if self.pending_gap is None:
                    self.pending_gap = (self.applied_sequence + 1, sequence - 1)
                    self.record_issue(
                        AUDIT_SEQUENCE_GAP,
                        {"expected": self.applied_sequence + 1, "got": sequence},
                    )
                    notices.append(
                        SequenceGapNotice(
                            expected=self.applied_sequence + 1,
                            got=sequence,
                            session_id=self._session_id(),
                            branch_id=self._branch_id(),
                        )
                    )
                return notices
            notices.extend(self._apply_in_order(event))
            while self.applied_sequence + 1 in self._pending_events:
                buffered = self._pending_events.pop(self.applied_sequence + 1)
                notices.extend(self._apply_in_order(buffered))
            if not self._pending_events:
                self.pending_gap = None
            else:
                lowest = min(self._pending_events)
                self.pending_gap = (self.applied_sequence + 1, lowest - 1)
            return notices

    def _apply_in_order(self, event: DurableEvent) -> list[Any]:
        self.applied_sequence = int(event.sequence)
        self.accepted_frames += 1
        # 换回合作用域必须发生在**本事件入表之前**：`_begin_turn` 会清空上一个回合的
        # 事件行，先追加再切就把"本回合的第一条事件"（正是换回合的信号）一起删掉了。
        was_turn = self.turn_id
        self._note_turn(event.identity.turn_id, event.sequence)
        released = []
        if event.identity.turn_id and event.identity.turn_id == self.turn_id:
            if self.turn_id != was_turn or self._turn_start_sequence is None:
                self._turn_start_sequence = event.sequence
                released = self._release_ephemeral() if self._early_frames else []
        self.events.append(event)
        if len(self.events) > self.max_events:
            del self.events[: len(self.events) - self.max_events]
        if event.category == CANCEL_RESOLUTION_CATEGORY:
            self._absorb_cancel_resolution(event)
            return released
        if self.terminal_state is not None:
            # 终态之后到达的一切只做对账材料：不改正文、不改终态（迟到不翻案）。
            self.late_events += 1
            self.record_issue(
                AUDIT_LATE, {"sequence": int(event.sequence), "category": event.category}
            )
            return released
        if event.category == MODEL_MESSAGE_CATEGORY:
            self.model_text = _text_from_blocks(event.payload)
            reasoning = _reasoning_from_blocks(event.payload)
            if reasoning:
                self.model_reasoning = reasoning
            self.finish_reason = str(event.payload.get("finishReason") or "")
        elif event.category == PERMISSION_DECISION_CATEGORY:
            self._absorb_permission_decision(event.payload)
        if event.category == TERMINAL_CATEGORY:
            self._record_terminal(event)
            if self._history_floor >= 0:
                self.approvals.clear()
                released = [frame for frame in released if not isinstance(frame, ApprovalRequest)]
        return released

    def _absorb_cancel_resolution(self, event: DurableEvent) -> None:
        """收下一条取消裁决记录；缺字段就是坏帧，进审计而不是被当成"没有问题"。"""
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        missing = [name for name in CANCEL_RESOLUTION_FIELDS if name not in payload]
        turn_id = str(event.identity.turn_id or "")
        if missing or not turn_id:
            self.record_issue(
                AUDIT_CANCEL_RESOLUTION,
                {"turnId": turn_id, "missing": missing, "sequence": int(event.sequence)},
            )
            return
        self.cancel_resolutions[turn_id] = {
            "turnId": turn_id,
            "eventId": str(payload.get("eventId") or ""),
            "sequence": int(event.sequence),
            "record": dict(payload),
        }
        while len(self.cancel_resolutions) > TURN_HISTORY_LIMIT:
            oldest = next(iter(self.cancel_resolutions))
            self.cancel_resolutions.pop(oldest, None)

    def cancel_resolution(self, turn_id: str | None = None) -> dict | None:
        """某回合的取消裁决记录（默认本回合）。

        `None` 的含义只有一种：**读到的流是完整的，而这个回合没有被取消**。读失败、
        洞未补齐、或记录畸形都不归约成 `None`——分别由 `needs_resync`、`issue_codes()`
        与调用方（`HarnessClient.cancel_resolution`）报错表达。"不可读"不等于"没问题"。
        """
        with self._lock:
            key = str(turn_id or self.terminal_turn_id or self.turn_id or "")
            if not key:
                return None
            entry = self.cancel_resolutions.get(key)
            return dict(entry) if entry is not None else None

    def _absorb_permission_decision(self, payload: Mapping[str, Any]) -> None:
        """一次决策的应答记录 → 撤掉那条待批（`notificationId` 是投递键，`requestId` 是身份）。"""
        approval = payload.get("approval")
        approval = approval if isinstance(approval, Mapping) else {}
        response_kind = str(approval.get("responseKind") or "")
        request_id = str(payload.get("requestId") or "")
        if response_kind and response_kind != "ask" and request_id:
            self.approvals.pop(request_id, None)

    def _finalize_display(self) -> None:
        """终态时比对 display 推导文本与 durable 正文（ipc-v1 §6.2 C5）。

        比的只能是**答案**的草稿：`apply_display` 从不把 `compactionSummary` 的文本累加
        进任何一条流，所以这里的 `state.text` 里没有摘要。否则草稿（摘要 + 答案）永远
        不等于 durable 正文，每个压缩过的回合都会误报一条 `display_text_mismatch`。
        """
        state = self.display.get(STREAM_ANSWER)
        if state is None or self.model_text is None:
            self.display_matches_durable = None
            return
        self.display_matches_durable = state.text == self.model_text
        state.draft = False
        state.complete = True

    # ------------------------------------------------------------- display
    def apply_display(self, update: DisplayUpdate) -> list[Any]:
        with self._lock:
            if not self._accept_wire(update.identity):
                return []
            if not self.permits_ephemeral(update.identity.turn_id):
                self._hold_ephemeral(update)
                return []
            if update.stream not in KNOWN_STREAMS:
                # schema 的 stream 是封闭枚举：不认识的名字不是"新流"，是坏帧。
                self.record_issue(AUDIT_UNKNOWN, {"stream": update.stream})
                return []
            self._note_turn(update.identity.turn_id)
            if _text_digest_ok(update.text, update.text_digest) is False:
                self.record_issue(
                    AUDIT_DISPLAY_DIGEST,
                    {"stream": update.stream, "revision": update.revision},
                )
                return []
            if update.purpose not in KNOWN_PURPOSES:
                # purpose 也是封闭枚举：不认识的用途不是"另一种正文"，是坏帧。把它当
                # 答案会重演这次要修的错，把它当摘要会静默丢正文——两种猜法都不许。
                self.record_issue(AUDIT_UNKNOWN, {"purpose": update.purpose})
                return []
            if update.purpose == PURPOSE_COMPACTION_SUMMARY:
                # 压缩摘要不是正文：不进任何一条流的累加，也不参与终态对账（C5 比的是
                # "草稿正文 vs durable 正文"，而摘要在两边都没有位置）。累加它，气泡里
                # 就会出现摘要器的话，而且草稿与 durable 正文永远对不上——压缩过的回合
                # 每回合都会误报一条 `display_text_mismatch`。摘文本的位置是与压缩切点
                # 一起存档的那份记录。
                self.compaction_summary_frames += 1
                return []
            state = self.display.setdefault(update.stream, _StreamState())
            if self.terminal_state is not None:
                self.late_events += 1
                self.record_issue(
                    AUDIT_LATE, {"stream": update.stream, "revision": update.revision}
                )
                return []
            state.dropped += max(0, int(update.dropped_since_last or 0))
            if update.mode == "snapshot":
                if update.covers_from_revision != 1:
                    # schema 常量规定 snapshot 的 coversFromRevision 恒为 1。
                    return self._note_display_gap(update.stream, 1, update.covers_from_revision)
                state.text = update.text
                state.revision = update.revision
                state.complete = bool(update.complete)
                state.draft = not update.complete
                # 覆盖式快照从 revision 1 起重写这条流：洞随之闭合。
                state.stale = False
                state.holes.clear()
                self.accepted_frames += 1
                self._refresh_gap()
                return []
            if update.revision <= state.revision:
                self.stale_display_frames += 1
                self.note_issue(AUDIT_DUPLICATE)
                return []
            if update.covers_from_revision > state.revision + 1:
                return self._note_display_gap(
                    update.stream, state.revision + 1, update.covers_from_revision
                )
            state.text += update.text
            state.revision = update.revision
            state.complete = bool(update.complete)
            state.draft = not update.complete
            self.accepted_frames += 1
            self._refresh_gap()
            return []

    def _note_display_gap(self, stream: str, expected_from: int, got: int) -> list[Any]:
        state = self.display.setdefault(stream, _StreamState())
        state.stale = True
        missing = [value for value in range(int(expected_from), int(got))]
        state.holes.extend(missing)
        self.record_issue(AUDIT_DISPLAY_GAP, {"stream": stream, "missing": missing[:16]})
        self._refresh_gap()
        return [
            DisplayGapNotice(
                stream=stream,
                expected_from=int(expected_from),
                got=int(got),
                session_id=self._session_id(),
                branch_id=self._branch_id(),
            )
        ]

    def _refresh_gap(self) -> None:
        self.display_gap = any(state.stale for state in self.display.values())

    # ------------------------------------------------------------ diagnostic
    def apply_diagnostic(self, update: DiagnosticUpdate) -> list[Any]:
        """诊断帧只贡献进度与说明：**结构上没有正文**（C6）。"""
        with self._lock:
            if not self._accept_wire(update.identity):
                return []
            if not self.permits_ephemeral(update.identity.turn_id):
                self._hold_ephemeral(update)
                return []
            self._note_turn(update.identity.turn_id)
            if update.percent is not None:
                self.percent = min(100, max(0, int(round(update.percent))))
            note = update.note
            if isinstance(note, str) and note.strip():
                full_note = note.strip()
                self.diagnostic_full_note = full_note
                # 160 只作界面状态行短预览的宽度；完整原文保留在 diagnostic_full_note，
                # 不在这里丢失关键 stop checkpoint 结论。
                self.diagnostic_note = full_note[:DIAGNOSTIC_PREVIEW_CHARS]
            self.accepted_frames += 1
            return []

    # ------------------------------------------------------------ 服务端提示
    def apply_server_notice(self, params: Mapping[str, Any]) -> list[Any]:
        with self._lock:
            kind = str(params.get("kind") or "")
            resync = str(params.get("resync") or "none")
            if resync == "full_required":
                # 游标过期 / 换了 epoch：投影整体作废（跨 epoch 的 sequence 无意义），
                # 草稿直接丢掉（C8/U6），正文由 durable 重建。
                self.require_resync(kind, detail=params.get("detail"))
                for state in self.display.values():
                    state.text = ""
                    state.revision = 0
                    state.complete = False
                    state.stale = False
                    state.holes.clear()
                self.display_gap = False
                return []
            if kind == "display_gap_detected":
                for state in self.display.values():
                    if state.text and not state.complete:
                        state.stale = True
                self._refresh_gap()
                self.record_issue(AUDIT_DISPLAY_GAP, {"kind": kind})
                return []
            self.record_issue("server_notice", {"kind": kind})
            return []

    def require_resync(self, kind: str, *, detail=None) -> None:
        with self._lock:
            self._resync_generation += 1
            self.resync_required = True
            self._early_frames.clear()
            self._receipt_turn = None
            self.record_issue(AUDIT_RESYNC, {"kind": kind, "detail": detail})

    # ------------------------------------------------------------ 审批 / 收据
    def note_approval(self, request: ApprovalRequest) -> bool:
        """记下一条待批。重投同一条（至少一次投递）不改变集合。"""
        with self._lock:
            route = request.route_identity
            if not request.request_id or not self._accept_wire(route):
                return False
            if not self.permits_ephemeral(route.turn_id):
                self._hold_ephemeral(request)
                return False
            if self._history_floor >= 0 and self.terminal:
                return False
            existing = self.approvals.get(request.request_id)
            if existing is not None:
                self.note_issue(AUDIT_DUPLICATE)
                return False
            self.approvals[request.request_id] = request
            return True

    def resolve_approval(self, request_id: str) -> None:
        with self._lock:
            self.approvals.pop(request_id, None)

    def pending_approvals(self) -> tuple[ApprovalRequest, ...]:
        with self._lock:
            return tuple(self.approvals.values())

    def submission_scope(self):
        with self._lock:
            return self.history_revision, self.turn_generation, self._resync_generation

    def note_receipt(self, submission_id: str, receipt: Mapping[str, Any], *, scope=None) -> list[Any]:
        with self._lock:
            self.receipts[submission_id] = receipt
            turn_id = receipt.get('turnId')
            # The acceptance counter is not a branch event sequence. Only a
            # fresh receipt on the unchanged submission scope can claim a turn.
            if (self._history_floor < 0 or scope != self.submission_scope()
                    or receipt.get('status') != 'accepted' or not isinstance(turn_id, str)
                    or not turn_id or turn_id == self.turn_id or self._known_previous_turn(turn_id)
                    or self.resync_required):
                return []
            self._begin_turn(turn_id)
            self._receipt_turn = turn_id
            return self._release_ephemeral()

    # ------------------------------------------------------------ 小工具
    def _session_id(self) -> str:
        return self.identity.session_id if self.identity is not None else ""

    def _branch_id(self) -> str:
        return self.identity.branch_id if self.identity is not None else ""


def apply_wire(projection: SessionProjection, message: Any) -> bool:
    """把**一条线缆消息**喂进 canonical 投影；返回"它有没有被应用"。

    解析只在这里做一次（`event` 通知、裸事件封套、display/diagnostic 帧、
    `approval.request` / `server.notice`）；不认识就只记审计，绝不猜。
    """
    if not isinstance(message, Mapping):
        return False
    before = projection.accepted_frames
    method = message.get("method")
    if isinstance(method, str):
        params = message.get("params")
        params = params if isinstance(params, Mapping) else {}
        if method == "event":
            return apply_wire(projection, params)
        if method == "approval.request":
            try:
                request = approval_from_notification(params)
            except HarnessProtocolError as error:
                projection.record_issue(AUDIT_UNKNOWN, {"error": str(error)})
                return False
            projection.note_approval(request)
            return True
        if method == "server.notice":
            projection.apply_server_notice(params)
            return True
        projection.record_issue(AUDIT_UNKNOWN, {"method": method})
        return False
    frame_class = message.get("class")
    if frame_class in ("durable", "display", "diagnostic"):
        try:
            typed = event_from_notification(message)
        except HarnessProtocolError as error:
            projection.record_issue(AUDIT_UNKNOWN, {"error": str(error)})
            return False
        if isinstance(typed, DurableEvent):
            projection.apply_durable(typed)
        elif isinstance(typed, DisplayUpdate):
            projection.apply_display(typed)
        elif isinstance(typed, DiagnosticUpdate):
            if "text" in message:
                # 可丢帧携带正文等于"丢了就缺字"：这条字段一律拒收（C6）。
                projection.record_issue(AUDIT_DIAGNOSTIC_TEXT, {"kind": typed.kind})
            projection.apply_diagnostic(typed)
        return projection.accepted_frames != before
    if "category" in message and "identity" in message:
        try:
            event = durable_from_envelope(message)
        except HarnessProtocolError as error:
            projection.record_issue(AUDIT_UNKNOWN, {"error": str(error)})
            return False
        projection.apply_durable(event)
        return projection.accepted_frames != before
    projection.record_issue(AUDIT_UNKNOWN, {"keys": sorted(map(str, message))[:8]})
    return False


def _text_from_blocks(payload: Mapping[str, Any]) -> str:
    return _join_blocks(payload, "text")


def _reasoning_from_blocks(payload: Mapping[str, Any]) -> str:
    return _join_blocks(payload, "reasoning_text")


def _join_blocks(payload: Mapping[str, Any], kind: str) -> str:
    blocks = payload.get("blocks") or []
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, Mapping) and block.get("kind") == kind:
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts)


def _text_digest_ok(text: str, digest: Any) -> bool:
    """`textDigest` 对不对得上 `text`（对不上说明这一帧坏了，不能当投影用）。"""
    if not isinstance(digest, str) or not digest:
        return True
    if not digest.startswith("sha256:"):
        return True
    return digest == "sha256:" + _sha256_hex(text)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class TerminalWait:
    """`wait_for_terminal` 的结果（headless 用，不含 Qt 类型）。"""

    terminal_state: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    projection: dict = field(default_factory=dict)
