# -*- coding: utf-8 -*-
"""唯一的 Harness 传输客户端（Qt-free）：面板 / 气泡 / 任务中心 / headless 共用。

职责边界（R2 要消灭的就是越界）：

- 只做传输 + 投影，**不跑 provider**、**不写会话库**：权威会话在 Harness 的
  journal 里，客户端第二份真相是这次改造的反面；
- 只认 ipc/1 的封闭方法目录：`session.submit` / `session.attach` /
  `session.detach` / `session.sideQuestion` / `session.sideQuestionCancel` / `event.fetch` / `turn.cancel` / `task.read` / `task.cancel` /
  `approval.respond` / `question.respond` / `ping` / `diagnostics.query`；`steer` 是 `session.submit` 的
  `payload.intentKind="steering"`，不是另造的方法；
- 断线后从高水位恢复：`cursor = 已应用 sequence`，重放块连续无洞才算成功；
- display 有洞就停止投影，正文由 durable 重建；durable 有洞先 `event.fetch`。

线程模型：一个读线程负责收帧并**同步**更新投影；请求-响应靠 pending 表配对。
帧订阅回调由发布线程同步调用，schedule 写失效的断线通知有界异步投递。回调里仍然**不许**发
同步请求；需要发请求的地方（审批应答、补洞）都在调用方线程里做。
"""
from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import protocol
from .errors import (
    HarnessBackpressure,
    HarnessClientError,
    HarnessDisplayGap,
    HarnessInstanceMismatch,
    HarnessProtocolError,
    HarnessRpcError,
    HarnessSequenceGap,
    HarnessTimeout,
    HarnessTransportClosed,
    RpcCode,
    rpc_error_from_payload,
)
from .identity import Routing, SessionIdentity, Submission, is_namespaced_id, payload_digest
from .instance_facts import ConnectionExpectation, InstanceFacts
from .history import (
    DEFAULT_MAX_BYTES,
    DEFAULT_PAGE_LIMIT,
    MAX_PAGES,
    ENCODING_BASE64,
    ENCODING_UTF8,
    BlobChunk,
    SessionListPage,
    SessionSummary,
    parse_blob,
    parse_session_list,
)
from .side_question import SideQuestionCancelResult, SideQuestionResult
from .projection import (
    CANCEL_RESOLUTION_CATEGORY,
    CANCEL_RESOLUTION_FIELDS,
    ApprovalRequest,
    DiagnosticUpdate,
    DisplayUpdate,
    DurableEvent,
    EventIdentity,
    ProtocolNotice,
    SequenceGapNotice,
    ServerNotice,
    SessionProjection,
    TerminalWait,
    approval_from_notification,
    event_from_notification,
)
from .schedule_host import FEATURE as SCHEDULE_FEATURE
from .schedule_host import REQUEST_METHOD as SCHEDULE_REQUEST
from .schedule_host import RESPONSE_METHOD as SCHEDULE_RESPONSE
from .schedule_host import ScheduleHostChannel, ScheduleHostRequest
from .schedule_notifications import (
    SCHEDULE_NOTIFY_CAPACITY as SCHEDULE_NOTIFY_CAPACITY,
    DisconnectNotifications,
    schedule_notification_stats as schedule_notification_stats,
)
from .transport import NamedPipeTransport, StdioTransport, Transport

LOGGER = logging.getLogger(__name__)

DEFAULT_STREAMS = ("assistant_text", "assistant_reasoning", "tool_output")

#: 连接心跳。服务端的 `partialFrameTimeoutMs`（30 000 ms，契约 §9.1 / F8）数的是
#: **入站静默**：一个在这半分钟里只收事件、不发请求的客户端会被当成"半帧"，连接被
#: `framing_incomplete` 断掉——模型回合里"等一次长思考"正好就是这个形状（实测：
#: `session.submit` 之后 30.04 s 收到断链错误帧，回合被砍在 32 s）。契约里的数字是
#: 服务端的权威值（H11），客户端不能要求它放宽，只能自己别沉默。14 行的心跳与
#: `research/upstream/dim` 的 `daemon.ping` 同一做法：定时发一个便宜的 `ping` 只探测
#: IPC 活性，不读模型内容、不取消回合。进程死亡由读线程的 EOF 立即发现；心跳只兜
#: 「管道还在但对端完全哑了」。服务端按帧顺序处理请求，重负载（多任务并行、CPU 被
#: 工具占满）时一次 `ping` 可能排十几秒才回包，所以单次等待放宽到 60s，并连续错过
#: 3 次才判失联——一次慢回应不能把正在干活的回合砍掉。
HEARTBEAT_INTERVAL_S = 10.0
HEARTBEAT_TIMEOUT_S = 60.0
HEARTBEAT_MAX_MISSES = 3
#: 普通控制 RPC 的默认回答等待：覆盖 120 s 的用户决策 TTL（审批/确认超时按 deny/default
#: 收口，Harness 业务规则）+ 5 s 传输余量（帧编解码 + 管道往返 + 服务端调度）。
#:
#: 这是**单条 RPC 的回答等待**，不是回合上限：长任务走事件流（`HarnessTurn._pump` 以
#: 短 poll 取事件），回合墙钟只来自调用方显式 `terminal_timeout`，不受这个值约束。
#: 有自己协议预算的调用显式传 `timeout=`（如 `task.*` 的 `CHILD_TASK_TIMEOUT`、
#: `background.*` 的 `BACKGROUND_TIMEOUT`）；更长的等待留在事件流里。
DEFAULT_REQUEST_TIMEOUT_MS = 125_000
DEFAULT_REQUEST_TIMEOUT_S = DEFAULT_REQUEST_TIMEOUT_MS / 1000
#: `session.list` 的 backend 作用域默认值（产品侧的 local-harness 后端）。
BACKEND_DEFAULT = "backend:local-harness"


@dataclass(frozen=True)
class HelloResult:
    protocol_version: str
    min_protocol_version: str
    max_protocol_version: str
    instance_id: str
    instance_epoch: int
    profile_id: str
    endpoint_id: str
    endpoint_mode: str
    features_accepted: tuple[str, ...]
    features_rejected: tuple[Mapping[str, Any], ...]
    limits: Mapping[str, Any] = field(default_factory=dict)
    #: 这个端点**自己报**的实例事实（root/workspace/pid/…）。`hello` 之后核对的
    #: 就是它与客户端期望；见 `instance_facts.ConnectionExpectation`。
    instance_facts: InstanceFacts | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AttachResult:
    subscription_id: str
    high_watermark: int
    resume_from: int
    replay_from: int
    replay_to: int
    replay_events: tuple[DurableEvent, ...]
    truncated: Mapping[str, Any] | None
    display_snapshot: Any
    buffered_bytes: int
    instance_id: str
    instance_epoch: int
    resynced: bool = False


@dataclass(frozen=True)
class SubmitResult:
    receipt: Mapping[str, Any]
    duplicate_of: str | None
    submission_id: str

    @property
    def accepted_sequence(self) -> int:
        return int(self.receipt.get("acceptedSequence") or 0)

    @property
    def duplicate(self) -> bool:
        return self.duplicate_of is not None

    @property
    def turn_id(self) -> str:
        """这条提交被哪个回合接手（harness 的 `turnId`；受理时还没有回合时为空串）。

        `contracts/ipc.schema.json::$defs/acceptanceReceipt.turnId` 是可选项：受理与
        "某个回合真的接手"是两件事，只有后者才有 turnId。客户端拿它做两件事——
        等**这个**回合的终态，和"停止"时只停这个回合。
        """
        return str(self.receipt.get("turnId") or "")


@dataclass(frozen=True)
class CancelResult:
    turn_id: str
    cancel_requested: bool
    ack_sequence: int
    quiescent: bool


@dataclass(frozen=True)
class TaskCancelResult:
    """一个 child 的停止结果（`task.cancel` 的 `taskCancel`）。

    `accepted` 说的是**请求**被受理；`settled` / `drained` / `quiescent` 是三个不同的
    问题：它有终态记录 / runner 在排空窗口里自己确认了 / 它登记的进程一个都证不出还活着。
    合成一个"已停止"就是把"我写了一行"当成"它停了"。
    """

    task_id: str
    parent_turn_id: str
    accepted: bool
    reason: str
    phase_before: str
    phase: str
    cancel_requested: bool
    settled: bool
    drained: bool
    quiescent: bool
    processes_still_running: tuple[str, ...] = ()
    note: str = ""

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "TaskCancelResult":
        return cls(
            task_id=str(payload.get("taskId") or ""),
            parent_turn_id=str(payload.get("parentTurnId") or ""),
            accepted=bool(payload.get("accepted")),
            reason=str(payload.get("reason") or ""),
            phase_before=str(payload.get("phaseBefore") or ""),
            phase=str(payload.get("phase") or ""),
            cancel_requested=bool(payload.get("cancelRequested")),
            settled=bool(payload.get("settled")),
            drained=bool(payload.get("drained")),
            quiescent=bool(payload.get("quiescent")),
            processes_still_running=tuple(
                str(item) for item in (payload.get("processesStillRunning") or ())),
            note=str(payload.get("note") or ""),
        )


@dataclass(frozen=True)
class TaskResumeResult:
    """一次续跑的回执（`task.resume` 的 `taskResume`）。

    `status` 只有两种拼写：`running`（这次受理、正在跑）与 `queued`（受理、等一个名额）。
    "排队"不是"在跑"：`queued` 与 `status == "queued"` 说的是同一件事（H 的两处拼写），
    合成一个"已续跑"就会把还在等名额的那一胎画成正在干活。

    续的是**同一条** child：`child_session_id` 与它上一次跑的是同一个（不是新派一条）。
    续不上**不是**这个对象的字段，而是 `-32602 data.reason=not_resumable` 的错误信封——
    所以这里没有"失败"的字段，调用方看到异常就是拒绝了，绝不会把拒绝读成成功。
    """

    task_id: str
    parent_turn_id: str
    child_session_id: str
    status: str
    queued: bool

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "TaskResumeResult":
        status = str(payload.get("status") or "")
        return cls(
            task_id=str(payload.get("taskId") or ""),
            parent_turn_id=str(payload.get("parentTurnId") or ""),
            child_session_id=str(payload.get("childSessionId") or ""),
            status=status,
            queued=bool(payload.get("queued")) or status == "queued",
        )


@dataclass(frozen=True)
class TaskUsage:
    """缓存已计入输入，推理已计入输出。缺少任一总数时整份用量未知。"""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None

    @classmethod
    def from_wire(cls, payload: object) -> TaskUsage | None:
        if not isinstance(payload, Mapping):
            return None

        def count(key: str) -> int | None:
            value = payload.get(key)
            return value if type(value) is int and value >= 0 else None

        incoming, outgoing = count("inputTokens"), count("outputTokens")
        if incoming is None or outgoing is None:
            return None
        return cls(incoming, outgoing, count("cachedInputTokens"), count("reasoningTokens"))


@dataclass(frozen=True)
class TaskInfo:
    """`task.list` 的一行：一个 child 此刻的样子（不含它自己的工具行）。

    与服务端 `TaskService::tree()` 的 `children[i]` 同形。**没有从摘要文本猜来的字段**：
    `phase` 是服务端的机器词（`spawned`/`running`/`settled`/`unknown`，F3 起还有排队中的
    `queued`），`result` 里带着结算它的 `resultRevision` 与 `status`（`committed`/
    `conflict`/`failed`/`cancelled`/`unknown`），`last_progress` 是它自己上报的最近一步，
    `role` 是派它时用的鱼群角色快照（`roleId`/`name`/`kind`/`modelRef`），`identity` 是它
    真正跑起来的那个模型身份（`provider`/`connectionId`/`modelId`/`protocol`/
    `configRevision`）。视图据此画行，不需要模型在回合里调用过任何 `task.*` 工具。
    """

    task_id: str
    parent_turn_id: str
    child_session_id: str
    workspace_mode: str
    phase: str
    reserved_requests: int
    last_progress: Mapping[str, Any] | None
    result: Mapping[str, Any] | None
    wall_clock_ms: int = 0
    tool_time_ms: int = 0
    tool_time_spent_ms: int = 0
    tool_time_exhausted: bool = False
    #: 派单时那个角色的快照（不是"此刻目录里那个角色"——目录会被改名/删掉）。
    role: Mapping[str, Any] | None = None
    #: 这一条 child 真的跑在哪个模型上（服务端在起进程时记下的身份）。
    identity: Mapping[str, Any] | None = None
    #: `detached`：派单时鱼群开着，所以父回合**正常结束**既不等它、也不取消它。
    #: 一条父回合已收尾却还在 queued/running 的 child，只有这个字段能证明它在后台继续，
    #: 而不是"没人回报的孤儿"——视图不许把两者画成一句话。
    detached: bool = False
    usage: TaskUsage | None = None
    usage_unavailable_reason: str = ""

    @property
    def queued(self) -> bool:
        """已受理、正在等一个并行名额（有真 task id，还没有额度）。"""
        return self.phase == "queued"

    @property
    def role_id(self) -> str:
        if not isinstance(self.role, Mapping):
            return ""
        return str(self.role.get("roleId") or "")

    @property
    def role_name(self) -> str:
        if not isinstance(self.role, Mapping):
            return ""
        return str(self.role.get("name") or "")

    @property
    def role_kind(self) -> str:
        if not isinstance(self.role, Mapping):
            return ""
        return str(self.role.get("kind") or "")

    @property
    def execution_model_id(self) -> str:
        """真正跑的那个模型：身份里的 `modelId` 优先，退回角色声明的那一个。"""
        if isinstance(self.identity, Mapping) and self.identity.get("modelId"):
            return str(self.identity["modelId"])
        role = self.role if isinstance(self.role, Mapping) else {}
        reference = role.get("modelRef")
        if isinstance(reference, Mapping) and reference.get("modelId"):
            return str(reference["modelId"])
        return ""

    @property
    def result_status(self) -> str:
        """结算词（没有结果就是空串）。"""
        if not isinstance(self.result, Mapping):
            return ""
        return str(self.result.get("status") or "")

    @property
    def result_revision(self) -> int:
        if not isinstance(self.result, Mapping):
            return 0
        value = self.result.get("resultRevision")
        return value if isinstance(value, int) else 0

    @property
    def progress_note(self) -> str:
        if not isinstance(self.last_progress, Mapping):
            return ""
        return str(self.last_progress.get("note") or "")

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "TaskInfo":
        payload = payload if isinstance(payload, Mapping) else {}
        progress = payload.get("lastProgress")
        result = payload.get("result")
        role = payload.get("role")
        identity = payload.get("identity")
        return cls(
            task_id=str(payload.get("taskId") or ""),
            parent_turn_id=str(payload.get("parentTurnId") or ""),
            child_session_id=str(payload.get("childSessionId") or ""),
            workspace_mode=str(payload.get("workspaceMode") or ""),
            phase=str(payload.get("phase") or ""),
            reserved_requests=int(payload.get("reservedRequests") or 0),
            usage=TaskUsage.from_wire(payload.get("usage")),
            usage_unavailable_reason=str(payload.get("usageUnavailableReason") or ""),
            last_progress=progress if isinstance(progress, Mapping) else None,
            result=result if isinstance(result, Mapping) else None,
            wall_clock_ms=int(payload.get("wallClockMs") or 0),
            tool_time_ms=int(payload.get("toolTimeMs") or 0),
            tool_time_spent_ms=int(payload.get("toolTimeSpentMs") or 0),
            tool_time_exhausted=bool(payload.get("toolTimeExhausted")),
            role=role if isinstance(role, Mapping) else None,
            identity=identity if isinstance(identity, Mapping) else None,
            detached=bool(payload.get("detached")),
        )


@dataclass(frozen=True)
class TaskList:
    """`task.list` 的答案：一个父回合的全部 child，加上两个额度。

    `work_request_limit` 与 `pool_request_limit` 是**两个**数：前者是回合自己声明的
    工作请求上限，后者是父子共享的那个池（工作上限 + 循环允许的那一次无工具收尾）。
    把它们混成一个数会让界面显示一个用户没设过的上限。
    """

    parent_turn_id: str
    max_children: int
    work_request_limit: int
    pool_request_limit: int
    children: tuple[TaskInfo, ...]
    ledger: Mapping[str, Any] | None = None
    #: 共享池此刻真正可再给的请求数；`None` = 未知（无上限或老服务端没给）。
    available: int | None = None
    #: `finite` / `unbounded` / `unknown`；老服务端没有字段时是空串（也是未知，不当成 0）。
    budget_mode: str = ""
    #: 还没到终态的 child 数（含排队中的——与服务端预算拒绝口径同一个定义）。`None` = 未知。
    pending_children: int | None = None
    #: 正在等并行名额的 child 数（`pending_children` 的子集）。`None` = 未知。
    queued_children: int | None = None
    #: ledger 里所有 child 预留之和（服务端 `reservedRequestsTotal` 单一来源）。`None` = 未知；
    #: 产品不重新求和 `ledger.reservedByChild`，避免两处各算一份。
    reserved_total: int | None = None
    children_usage: TaskUsage | None = None
    # 显式 null 表示汇总不全，只有旧协议缺字段才允许按子会话回查合计。
    has_children_usage: bool = False

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "TaskList":
        payload = payload if isinstance(payload, Mapping) else {}
        ledger = payload.get("ledger")

        def optional_int(key: str) -> int | None:
            value = payload.get(key)
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            return value

        return cls(
            parent_turn_id=str(payload.get("parentTurnId") or ""),
            max_children=int(payload.get("maxChildren") or 0),
            work_request_limit=int(payload.get("workRequestLimit") or 0),
            pool_request_limit=int(payload.get("poolRequestLimit") or 0),
            children=tuple(
                TaskInfo.from_wire(item)
                for item in (payload.get("children") or ())
                if isinstance(item, Mapping)
            ),
            ledger=ledger if isinstance(ledger, Mapping) else None,
            available=optional_int("available"),
            budget_mode=str(payload.get("budgetMode") or ""),
            pending_children=optional_int("pendingChildren"),
            queued_children=optional_int("queuedChildren"),
            reserved_total=optional_int("reservedRequestsTotal"),
            children_usage=TaskUsage.from_wire(payload.get("childrenUsage")),
            has_children_usage="childrenUsage" in payload,
        )


@dataclass(frozen=True)
class ChildToolCall:
    """child **自己**的一次工具调用：名字 + 归一化目标 + 结果 + 耗时（没有参数正文）。"""

    tool: str
    target_kind: str
    target: str
    outcome: str
    duration_ms: int
    error_class: str = ""


@dataclass(frozen=True)
class ChildTaskView:
    """`task.read` 的答案：一个 child 此刻的样子，含它自己的工具行。"""

    task_id: str
    parent_turn_id: str
    child_session_id: str
    workspace_mode: str
    phase: str
    reserved_requests: int
    wall_clock_ms: int
    tool_time_ms: int
    tool_time_spent_ms: int
    tool_time_exhausted: bool
    tool_calls: tuple[ChildToolCall, ...]
    tool_calls_known: bool
    tool_calls_truncated: bool
    result: Mapping[str, Any] | None
    #: child 自己的 `{sessionId, branchId}`（服务端 `childIdentity`）；老服务端没有就是 `None`。
    child_identity_raw: Mapping[str, Any] | None = None
    usage: TaskUsage | None = None
    usage_unavailable_reason: str = ""

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "ChildTaskView":
        calls = []
        for item in payload.get("toolCalls") or ():
            if not isinstance(item, Mapping):
                continue
            calls.append(ChildToolCall(
                tool=str(item.get("tool") or ""),
                target_kind=str(item.get("targetKind") or ""),
                target=str(item.get("target") or ""),
                outcome=str(item.get("outcome") or ""),
                duration_ms=int(item.get("durationMs") or 0),
                error_class=str(item.get("errorClass") or ""),
            ))
        result = payload.get("result")
        return cls(
            task_id=str(payload.get("taskId") or ""),
            parent_turn_id=str(payload.get("parentTurnId") or ""),
            child_session_id=str(payload.get("childSessionId") or ""),
            workspace_mode=str(payload.get("workspaceMode") or ""),
            phase=str(payload.get("phase") or ""),
            reserved_requests=int(payload.get("reservedRequests") or 0),
            usage=TaskUsage.from_wire(payload.get("usage")),
            usage_unavailable_reason=str(payload.get("usageUnavailableReason") or ""),
            wall_clock_ms=int(payload.get("wallClockMs") or 0),
            tool_time_ms=int(payload.get("toolTimeMs") or 0),
            tool_time_spent_ms=int(payload.get("toolTimeSpentMs") or 0),
            tool_time_exhausted=bool(payload.get("toolTimeExhausted")),
            tool_calls=tuple(calls),
            # 缺这个字段时按"不知道"处理：老服务端没有它，而空列表会被读成"一次都没调"。
            tool_calls_known=bool(payload.get("toolCallsKnown", False)),
            tool_calls_truncated=bool(payload.get("toolCallsTruncated")),
            result=result if isinstance(result, Mapping) else None,
            child_identity_raw=(payload.get("childIdentity")
                                if isinstance(payload.get("childIdentity"), Mapping) else None),
        )

    @property
    def child_identity(self) -> tuple[str, str] | None:
        """child 自己的 `(sessionId, branchId)`；老服务端没这个字段时 `None`。

        展开一行要能看到它的**实时**进度，就得按它自己的 (session, branch) 订阅事件流——
        服务端只把事件推给这两个维度都匹配的订阅者。`None` = 说不出来，界面据此如实
        写"看不到实时进度"，而不是拿父回合的事件冒充 child 的。
        """
        raw = self.child_identity_raw
        if not isinstance(raw, Mapping):
            return None
        session_id = str(raw.get("sessionId") or "")
        branch_id = str(raw.get("branchId") or "")
        if not session_id or not branch_id:
            return None
        return (session_id, branch_id)


#: `task.*` 的读超时。服务端会**有界排空**（20 s）一个停不下来的 child 才回答，
#: 所以这里必须比它宽：读超时说"不知道停没停"，那不是"停住了"。
CHILD_TASK_TIMEOUT = 45.0

#: `background.*` 的读超时：这四个方法只读/改注册表，不排空进程树。
BACKGROUND_TIMEOUT = 20.0


@dataclass(frozen=True)
class BackgroundStream:
    """一个后台服务的一条输出流：**有界预览** + 有序日志块。"""

    stream: str
    text: str
    kept_bytes: int
    omitted_bytes: int
    complete: bool
    blob_ref: Mapping[str, Any] | None
    blob_error: str
    log_bytes: int
    chunk_bytes: int
    missing_chunks: int
    chunks: tuple[dict, ...]

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any], stream: str) -> "BackgroundStream":
        payload = payload if isinstance(payload, Mapping) else {}
        blob = payload.get("blobRef")
        return cls(
            stream=stream,
            text=str(payload.get("text") or ""),
            kept_bytes=int(payload.get("keptBytes") or 0),
            omitted_bytes=int(payload.get("omittedBytes") or 0),
            complete=bool(payload.get("complete")),
            blob_ref=dict(blob) if isinstance(blob, Mapping) else None,
            blob_error=str(payload.get("blobError") or ""),
            log_bytes=int(payload.get("logBytes") or 0),
            chunk_bytes=int(payload.get("chunkBytes") or 0),
            missing_chunks=int(payload.get("missingChunks") or 0),
            chunks=tuple(
                dict(item) for item in (payload.get("chunks") or ()) if isinstance(item, Mapping)
            ),
        )


@dataclass(frozen=True)
class BackgroundService:
    """一个后台服务此刻的样子（`background.list` 的一行 / `background.read` 的 `service`）。

    `owner_scope` 是**谁在持有它**：`turn` = 这个回合的，回合结束会被停；`session` = 用户保留过，
    回合结束也不停。`keep_alive_requested` 只是模型"请求给用户这个选项"，它不是授权——
    `keep_alive_granted` 才是已经保留。
    """

    task_id: str
    state: str
    stop_reason: str
    owner_scope: str
    owner_session_id: str
    revision: int
    turn_id: str
    owned_by_this_turn: bool
    retained_at: str
    user_action_event_ref: str
    deadline_at: str
    deadline_scope: str
    lifetime_enforced: bool
    cancel_armed: bool
    keep_alive_requested: bool
    keep_alive_granted: bool
    pid: int
    program: str
    args: tuple[str, ...]
    cwd: str
    started_at: str
    age_ms: int
    lifetime_ms: int
    exit_code: int | None
    active_processes: int | None
    stdout: BackgroundStream
    stderr: BackgroundStream

    @property
    def is_running(self) -> bool:
        return self.state == "running"

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "BackgroundService":
        payload = payload if isinstance(payload, Mapping) else {}
        keep = payload.get("keepAlive")
        keep = keep if isinstance(keep, Mapping) else {}
        exit_code = payload.get("exitCode")
        active = payload.get("activeProcesses")
        return cls(
            task_id=str(payload.get("taskId") or ""),
            state=str(payload.get("state") or ""),
            stop_reason=str(payload.get("stopReason") or ""),
            owner_scope=str(payload.get("ownerScope") or ""),
            owner_session_id=str(payload.get("ownerSessionId") or ""),
            revision=int(payload.get("revision") or 0),
            turn_id=str(payload.get("turnId") or ""),
            owned_by_this_turn=bool(payload.get("ownedByThisTurn")),
            retained_at=str(payload.get("retainedAt") or ""),
            user_action_event_ref=str(payload.get("userActionEventRef") or ""),
            deadline_at=str(payload.get("deadlineAt") or ""),
            deadline_scope=str(payload.get("deadlineScope") or ""),
            lifetime_enforced=bool(payload.get("lifetimeEnforced")),
            cancel_armed=bool(payload.get("cancelArmed")),
            keep_alive_requested=bool(keep.get("requested")),
            keep_alive_granted=bool(keep.get("granted")),
            pid=int(payload.get("pid") or 0),
            program=str(payload.get("program") or ""),
            args=tuple(str(item) for item in (payload.get("args") or ())),
            cwd=str(payload.get("cwd") or ""),
            started_at=str(payload.get("startedAt") or ""),
            age_ms=int(payload.get("ageMs") or 0),
            lifetime_ms=int(payload.get("lifetimeMs") or 0),
            exit_code=int(exit_code) if isinstance(exit_code, int) else None,
            active_processes=int(active) if isinstance(active, int) else None,
            stdout=BackgroundStream.from_wire(payload.get("stdout") or {}, "stdout"),
            stderr=BackgroundStream.from_wire(payload.get("stderr") or {}, "stderr"),
        )


@dataclass(frozen=True)
class BackgroundList:
    """`background.list` 的答案：这一会话启动的服务 + 额度事实。"""

    owner_session_id: str
    processes: tuple[BackgroundService, ...]
    running_count: int
    quiescent: bool
    capture_limit_bytes: int
    chunk_bytes: int
    max_processes: int

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "BackgroundList":
        payload = payload if isinstance(payload, Mapping) else {}
        return cls(
            owner_session_id=str(payload.get("ownerSessionId") or ""),
            processes=tuple(
                BackgroundService.from_wire(item)
                for item in (payload.get("processes") or ())
                if isinstance(item, Mapping)
            ),
            running_count=int(payload.get("runningCount") or 0),
            quiescent=bool(payload.get("quiescent")),
            capture_limit_bytes=int(payload.get("captureLimitBytes") or 0),
            chunk_bytes=int(payload.get("chunkBytes") or 0),
            max_processes=int(payload.get("maxProcesses") or 0),
        )


@dataclass(frozen=True)
class BackgroundControl:
    """`background.retain` / `background.stop` 的答案。

    `duplicate=True` 说明"你要的状态本来就是当前状态"——重复保留/重复停止**不是第二次动作**，
    也不推进 revision。`revision` 是这次回答之后该读的版本。
    """

    kind: str
    task_id: str
    owner_scope: str
    owner_session_id: str
    revision: int
    state: str
    duplicate: bool
    stop_reason: str
    deadline_at: str
    deadline_scope: str
    retained_at: str
    user_action_event_ref: str
    active_processes: int | None

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "BackgroundControl":
        payload = payload if isinstance(payload, Mapping) else {}
        active = payload.get("activeProcesses")
        return cls(
            kind=str(payload.get("kind") or ""),
            task_id=str(payload.get("taskId") or ""),
            owner_scope=str(payload.get("ownerScope") or ""),
            owner_session_id=str(payload.get("ownerSessionId") or ""),
            revision=int(payload.get("revision") or 0),
            state=str(payload.get("state") or ""),
            duplicate=bool(payload.get("duplicate")),
            stop_reason=str(payload.get("stopReason") or ""),
            deadline_at=str(payload.get("deadlineAt") or ""),
            deadline_scope=str(payload.get("deadlineScope") or ""),
            retained_at=str(payload.get("retainedAt") or ""),
            user_action_event_ref=str(payload.get("userActionEventRef") or ""),
            active_processes=int(active) if isinstance(active, int) else None,
        )



@dataclass(frozen=True)
class ApprovalResult:
    request_id: str
    resolved: bool
    late: bool
    turn_ended: bool
    audit_only: bool


#: 提问正文的上限（与 Rust `QUESTION_MAX_CHARS` 同一个数；卡上"显示不下"那一句按它判）。
QUESTION_MAX_CHARS = 2000


@dataclass(frozen=True)
class QuestionRequest:
    """`question.request` 通知：模型在问人一件事，第二跳是 `question.respond`。

    字段名与 `crates/pet-rpc/src/server.rs::question_frame` 逐字相同（首次提问与重连重投
    都走那一处构造）。`identity` 保持**线上原样**（含 `turnId`/`requestId`/`operationId`）：
    服务端按 pending 条目自带的五维作用域核对，产品这边少带一维就会被 `-32042` 拒掉，
    于是"用户答了、回合还在等"。

    它不是审批：`question.respond` 里没有"批准"这个字段，用户那句话原样送回去，是不是
    授权由执行层判（`pet/chat/question_card.py` 的三条纪律）。
    """

    identity: Mapping[str, Any]
    question_id: str
    question_revision: int
    question: str
    options: tuple[str, ...] = ()
    default_answer: str = ""
    expires_at: str = ""
    request_id: str = ""
    operation_id: str = ""
    notification_id: str | None = None
    raw: Mapping[str, Any] | None = None

    @property
    def route_identity(self) -> EventIdentity:
        """这一问属于哪个 (session, branch)：接到共享连接上的面板按它过滤。"""
        return EventIdentity.from_wire(self.identity)

    @property
    def droppable(self) -> bool:
        # 一张"等你回答"的卡丢掉，就是让回合等到 `expiresAt` 才按模型的默认继续。
        return False


@dataclass(frozen=True)
class QuestionResult:
    """`question.respond` 的回执（`resolved` / `late` 都由服务端判）。"""

    question_id: str
    question_revision: int
    resolved: bool
    late: bool
    answered_at: str


#: `usage.query` 单次返回的请求行上限（服务端上限同值；默认真实长回合按上限读）。
USAGE_QUERY_MAX_ROWS = 4096


@dataclass(frozen=True)
class UsageReport:
    """一个回合的逐请求用量账（`usage.query` 的结果，只读）。

    `requests` 每行就是 events 契约的 `usageBlock`：`requestId`/`attempt`/
    `usageSource`/`inputTokens`/`cachedInputTokens`/`outputTokens`/`epochId`/
    `cache{...}`/`providerRaw`（只有 blob 引用，没有内联对象）/`missing`/`estimated`。

    刻意**不给聚合值**：总数由读的人从行加出来（`contracts/context.md` L1）。
    :attr:`truncated` 是"读取方自己的上界把它截了"，不是"这一轮只有这么多请求"。
    """

    turn_id: str
    requests: tuple[Mapping[str, Any], ...]
    usage_complete: bool
    missing_request_ids: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class RecallReport:
    """`turn.recall` 的答案：**成功与拒答互斥**（契约 `recallResult` 的 `if/then` 保证）。

    `status` 三态：``forked``（真的切了分支）/ ``not_quiescent``（没被证明停下，**一条记录
    都没写**，不得重发）/ ``anchor_unrecoverable``（日志已经支持不了这个切点）。
    后两种只有 ``refusal``，成功字段一律 ``None`` —— 读侧因此不需要猜"这是不是成功"。
    """

    status: str
    turn_id: str
    #: 静止事实（恒有）：有没有请求停止、是否被证明停止、等了多久。
    cancel_requested: bool = False
    execution_quiescent: bool = False
    waited_ms: int = 0
    #: 成功字段（只在 `forked` 时有值）。
    branch_id: str = ""
    parent_branch_id: str = ""
    from_turn_id: str = ""
    forked_at_sequence: int | None = None
    anchor: Mapping[str, Any] | None = None
    #: 拒答（只在非 `forked` 时有值）。
    refusal: Mapping[str, Any] | None = None

    @property
    def forked(self) -> bool:
        return self.status == "forked"

    @property
    def refusal_reason(self) -> str:
        return str((self.refusal or {}).get("reason") or "") if self.refusal else ""

    @property
    def refusal_detail(self) -> str:
        return str((self.refusal or {}).get("detail") or "") if self.refusal else ""

    @property
    def anchor_digest(self) -> str:
        return str((self.anchor or {}).get("contentDigest") or "") if self.anchor else ""


@dataclass(frozen=True)
class FetchResult:
    events: tuple[DurableEvent, ...]
    next_sequence: int
    high_watermark: int
    exhausted: bool
    history_coordinate: tuple[int, int] | None = None


#: `session.compact` 的四种结构化结局（契约 `sessionCompactResult.status`）。
COMPACT_COMPLETED = "completed"
COMPACT_ALREADY_RUNNING = "alreadyRunning"
COMPACT_EMPTY = "empty"
COMPACT_CANCELLED = "cancelled"
COMPACT_STATUSES = (
    COMPACT_COMPLETED, COMPACT_ALREADY_RUNNING, COMPACT_EMPTY, COMPACT_CANCELLED,
)
_COMPACT_STATUS_SET = frozenset(COMPACT_STATUSES)


def _compact_optional_int(value: Any, field_name: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise HarnessProtocolError(
            f"sessionCompact.{field_name} must be an integer >= {minimum} or null"
        )
    return value


@dataclass(frozen=True)
class SessionCompactResult:
    """`session.compact` 的结构化结果（契约 `sessionCompactResult`）。

    `completed` 带持久压缩记录与摘要引用；`empty` / `alreadyRunning` / `cancelled`
    只带说明。畸形响应在 `from_wire` 直接抛 `HarnessProtocolError`，绝不伪造成功。
    """

    session_id: str
    status: str
    branch_id: str = ""
    summary_ref: Mapping[str, Any] | None = None
    event_id: str = ""
    sequence: int | None = None
    context_revision: int | None = None
    reason: str = ""
    event_range: tuple[int, int] | None = None
    summary_source: str = ""
    summary_fallback: str = ""
    detail: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_wire(cls, value: Any) -> "SessionCompactResult":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HarnessProtocolError("session.compact result must be an object")
        if value.get("kind") != "sessionCompact":
            raise HarnessProtocolError(
                "session.compact did not answer with kind=sessionCompact"
            )
        session_id = value.get("sessionId")
        if not isinstance(session_id, str) or not is_namespaced_id(session_id):
            raise HarnessProtocolError("session.compact sessionId must be a namespaced id")
        status = value.get("status")
        if not isinstance(status, str) or status not in _COMPACT_STATUS_SET:
            raise HarnessProtocolError(
                f"session.compact status {status!r} is not one of {list(COMPACT_STATUSES)}"
            )
        branch_id = value.get("branchId")
        if branch_id is not None and (not isinstance(branch_id, str)
                                      or not is_namespaced_id(branch_id)):
            raise HarnessProtocolError("session.compact branchId must be a namespaced id")
        summary_ref = value.get("summaryRef")
        if summary_ref is not None and not isinstance(summary_ref, Mapping):
            raise HarnessProtocolError("session.compact summaryRef must be an object")
        event_id = value.get("eventId")
        if event_id is not None and not isinstance(event_id, str):
            raise HarnessProtocolError("session.compact eventId must be a string")
        sequence = _compact_optional_int(value.get("sequence"), "sequence", minimum=1)
        context_revision = _compact_optional_int(
            value.get("contextRevision"), "contextRevision", minimum=0)
        reason = value.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise HarnessProtocolError("session.compact reason must be a string")
        event_range = value.get("eventRange")
        range_pair: tuple[int, int] | None = None
        if event_range is not None:
            if not isinstance(event_range, Mapping):
                raise HarnessProtocolError("session.compact eventRange must be an object")
            first = _compact_optional_int(
                event_range.get("fromSequence"), "eventRange.fromSequence", minimum=1)
            last = _compact_optional_int(
                event_range.get("toSequence"), "eventRange.toSequence", minimum=1)
            if first is None or last is None:
                raise HarnessProtocolError("session.compact eventRange needs both sequences")
            range_pair = (first, last)
        summary_source = value.get("summarySource")
        if summary_source is not None and summary_source not in ("mechanical", "model"):
            raise HarnessProtocolError("session.compact summarySource is not a known source")
        summary_fallback = value.get("summaryFallback")
        if summary_fallback is not None and not isinstance(summary_fallback, str):
            raise HarnessProtocolError("session.compact summaryFallback must be a string")
        detail = value.get("detail")
        if detail is not None and not isinstance(detail, str):
            raise HarnessProtocolError("session.compact detail must be a string")
        return cls(
            session_id=session_id,
            status=status,
            branch_id=str(branch_id or ""),
            summary_ref=dict(summary_ref) if summary_ref is not None else None,
            event_id=str(event_id or ""),
            sequence=sequence,
            context_revision=context_revision,
            reason=str(reason or ""),
            event_range=range_pair,
            summary_source=str(summary_source or ""),
            summary_fallback=str(summary_fallback or ""),
            detail=str(detail or ""),
            raw=dict(value),
        )



def _receipt_matches_submission(receipt: Mapping[str, Any], digest: str) -> bool:
    sequence = receipt.get('acceptedSequence')
    # Fresh wire results have no resultRef. It refers to an already admitted
    # journal event, so leave those results to durable replay.
    return (receipt.get('payloadDigest') == digest and is_namespaced_id(receipt.get('receiptId'))
            and is_namespaced_id(receipt.get('turnId')) and type(sequence) is int and sequence > 0
            and isinstance(receipt.get('acceptedAt'), str) and bool(receipt['acceptedAt'].strip())
            and receipt.get('resultRef') is None)


def _history_coordinate(payload, sequence_key="visibleThroughSequence"):
    if "historyVersion" not in payload and (sequence_key not in payload or sequence_key == "throughSequence"):
        return None
    sequence, version = payload.get(sequence_key), payload.get("historyVersion")
    if type(sequence) is not int or sequence < 0 or type(version) is not int or version < 0:
        raise HarnessProtocolError("invalid history authority coordinate")
    return sequence, version


@dataclass
class _AttachHandoff:
    read_only: bool
    notices: list[Mapping[str, Any]]


class _Pending:
    __slots__ = ("event", "result", "error", "on_result", "is_attach", "attach_claimed")

    def __init__(self, on_result: Callable[[Any], None] | None = None, *, is_attach=False) -> None:
        self.on_result = on_result
        self.is_attach = is_attach
        self.attach_claimed = False
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


@dataclass(frozen=True)
class ConnectionDisconnected:
    kind = 'disconnect'
    instance_id: str
    instance_epoch: int


@dataclass(frozen=True)
class _Closed:
    """队列哨兵：读线程退出。"""


def question_from_notification(params: Mapping[str, Any]) -> QuestionRequest | None:
    """`question.request` 的通知参数 → 结构化提问；形状不对返回 `None`。

    解析规则只有这一处（读线程与任何直接喂帧的地方共用）。返回 `None` 表示**这一帧画不
    成卡**：缺 `questionId`、正文是空的、`questionRevision < 1`（服务端那一次比较交换的
    前提），或 `identity` 缺四元组。调用方把它变成一条 `ProtocolNotice` —— 静默丢掉会让
    "没人被问到"变成对面看不见的事实，回合只能等 `expiresAt`。
    """
    if not isinstance(params, Mapping):
        return None
    identity = params.get("identity")
    if not isinstance(identity, Mapping):
        return None
    try:
        EventIdentity.from_wire(identity)
    except (KeyError, TypeError, ValueError):
        return None
    question_id = str(params.get("questionId") or "").strip()
    question = str(params.get("question") or "").strip()
    if not question_id or not question:
        return None
    try:
        revision = int(params.get("questionRevision") or 0)
    except (TypeError, ValueError):
        return None
    if revision < 1:
        return None
    options: list[str] = []
    for option in params.get("options") or ():
        text = str(option or "").strip()
        if text and text not in options:
            options.append(text)
    return QuestionRequest(
        identity=dict(identity),
        question_id=question_id,
        question_revision=revision,
        question=question,
        options=tuple(options),
        default_answer=str(params.get("defaultAnswer") or ""),
        expires_at=str(params.get("expiresAt") or ""),
        request_id=str(params.get("requestId") or ""),
        operation_id=str(params.get("operationId") or ""),
        notification_id=params.get("notificationId"),
        raw=dict(params),
    )


_SCHEDULE_CONNECTION_GENERATIONS = itertools.count(1)


class SubmitNotSent(HarnessTransportClosed):
    """Connection closed before session.submit entered transport.write."""

    attempted = False
    not_sent = True


def _not_sent_error(error: BaseException) -> BaseException:
    """Per-call copy carrying the fact that transport.write was not entered.

    `HarnessBackpressure` keeps its original type so reconnect/overflow consumers
    still catch it; the marker lives on this call's instance, never on the shared
    client failure published by the reader thread.
    """
    if isinstance(error, HarnessBackpressure):
        marked = HarnessBackpressure(str(error))
        marked.attempted = False
        marked.not_sent = True
        return marked
    return SubmitNotSent(str(error))


class HarnessClient:
    """一个连接 = 一个 `hello` + 若干订阅。"""

    def __init__(
        self,
        transport: Transport,
        *,
        profile_id: str | None = None,
        client_kind: str = "pet-desktop",
        client_version: str = "4.5",
        features: Sequence[Mapping[str, Any]] = (),
        routing: Routing | None = None,
        max_frame_bytes: int = protocol.DEFAULT_MAX_FRAME_BYTES,
        queue_size: int = 1024,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
        backend_id: str | None = None,
        heartbeat_interval: float | None = HEARTBEAT_INTERVAL_S,
        heartbeat_timeout: float = HEARTBEAT_TIMEOUT_S,
        expect: ConnectionExpectation | None = None,
    ):
        self.transport = transport
        self.profile_id = profile_id
        #: `session.list` 的 backend 作用域（连接本身不带它；由构造方给或按默认）。
        self.backend_id = str(backend_id or "")
        #: 这条连接**必须**属于哪个实例（`None` = 不表态，见 `instance_facts`）。
        #: 只有 supervisor 之外的直接调用方（测试替身、诊断面）才传 `None`：
        #: 产品三条入口一律经 supervisor，那里一定带着期望。
        self.expect = expect
        self.client_kind = client_kind
        self.client_version = client_version
        self.features = tuple(dict(feature) for feature in features)
        self._schedule_host = ScheduleHostChannel() if any(
            feature.get("name") == SCHEDULE_FEATURE for feature in self.features
        ) else None
        self.routing = routing or Routing()
        self.max_frame_bytes = int(max_frame_bytes)
        self.request_timeout = float(request_timeout)
        #: 心跳间隔/超时（秒）；`None` 或 ≤0 关闭心跳（测试替身与"我知道自己在静默"
        #: 的调用方才这么做；产品三个入口一律用默认值）。
        self.heartbeat_interval = (
            None if heartbeat_interval is None else float(heartbeat_interval)
        )
        self.heartbeat_timeout = float(heartbeat_timeout)

        self._ids = itertools.count(1)
        self._ids_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._schedule_stop = threading.Event()
        self.schedule_connection_generation = next(_SCHEDULE_CONNECTION_GENERATIONS)
        self._pending: dict[str, _Pending] = {}
        self._late_attaches: set[str] = set()
        self._pending_lock = threading.Lock()

        self._projections: dict[tuple[str, str], SessionProjection] = {}
        self._projections_lock = threading.Lock()
        self._subscriptions: dict[tuple[str, str], str] = {}
        self._history_reader_refs: dict[str, int] = {}
        self._attach_lock = threading.RLock()
        self._attaching: dict[tuple[str, str], _AttachHandoff] = {}
        # One routing marker per projected scope, not a tombstone per receipt.
        self._record_routes: dict[tuple[str, str], str] = {}

        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(queue_size)))
        self._overflow: HarnessBackpressure | None = None
        self.dropped_events = 0
        #: "一条队列一个消费者"在**连接**粒度上的占用闸。共享连接（stdio 一个服务只有
        #: 一条连接）上两个回合同时消费会互相抢事件、把审批交给错的回合，所以这里有一
        #: 个显式的占用登记：第二个消费者立即被拒，绝不静默排队。
        self._consumer_owner: Any = None
        self._consumer_lock = threading.Lock()

        self._reader: threading.Thread | None = None
        self._heartbeat: threading.Thread | None = None
        self._failure: BaseException | None = None
        self._failure_lock = threading.Lock()
        self._disconnect_notifications = DisconnectNotifications(self._wait_for_writer, self._failure_lock)
        self._closed = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._starting = False
        self._started = False
        self.hello: HelloResult | None = None

    # ------------------------------------------------------------- 生命周期
    @classmethod
    def open_stdio(
        cls,
        root: str,
        *,
        binary: str | None = None,
        script: str | None = None,
        approval: str = "ask",
        profile_id: str | None = None,
        workspace: str | None = None,
        extra_args: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
        **kwargs: Any,
    ) -> "HarnessClient":
        """开发/测试形态：自己养一个 `pet-harness serve --stdio`。"""
        from .locate import locate_pet_harness

        executable = locate_pet_harness(binary)
        transport = StdioTransport(
            executable,
            root,
            profile_id=profile_id,
            script=script,
            approval=approval,
            workspace=workspace,
            extra_args=extra_args,
            env=dict(env) if env is not None else None,
        )
        client = cls(transport, profile_id=profile_id, request_timeout=request_timeout, **kwargs)
        client.start()
        return client

    def start(self, *, expect_instance: Mapping[str, Any] | None = None) -> HelloResult:
        """Start once; a failed startup retires the connection instead of retrying it."""
        with self._lifecycle_lock:
            self._require_open()
            if self._starting or self._started:
                raise HarnessClientError("client already started or starting")
            self._starting = True
        try:
            if not self.transport.started:
                self.transport.start()
            reader = threading.Thread(
                target=self._run_worker, args=(self._reader_loop,),
                name="harness-client-reader", daemon=True,
            )
            with self._lifecycle_lock:
                self._require_open()
                reader.start()
                self._reader = reader
            hello = self._handshake(expect_instance=expect_instance)
            heartbeat = self._new_heartbeat()
            with self._lifecycle_lock:
                self._require_open()
                if heartbeat is not None:
                    heartbeat.start()
                    self._heartbeat = heartbeat
                self.profile_id = hello.profile_id or self.profile_id
                self.hello = hello
                self._started = True
                return hello
        except BaseException as startup_error:
            try:
                self.close()
            except BaseException as cleanup_error:
                raise startup_error from cleanup_error
            raise
        finally:
            with self._lifecycle_lock:
                self._starting = False

    def _require_open(self) -> None:
        if self._closed.is_set():
            raise HarnessTransportClosed("client is closed")

    def _run_worker(self, target, *args) -> None:
        with self._lifecycle_lock:
            if self._closed.is_set():
                return
        target(*args)

    # ------------------------------------------------------------- 心跳
    def _new_heartbeat(self) -> threading.Thread | None:
        """为握手提交准备心跳线程：连接活着就必须让服务端看得见入站流量。

        `partialFrameTimeoutMs` 是**服务端权威**的空闲窗口（契约 H11：`limits` 对那条
        连接权威，服务端照自己的表执行），客户端不能要求它放宽；能做的只有别沉默。
        一个回合从提交到首字节之间、以及面板挂着不动的空闲段，都是"只收不发"。
        """
        interval = self.heartbeat_interval
        if not interval or interval <= 0:
            return None
        return threading.Thread(
            target=self._run_worker,
            args=(self._heartbeat_loop, interval, self.heartbeat_timeout),
            name="harness-client-heartbeat",
            daemon=True,
        )

    def _heartbeat_loop(self, interval: float, timeout: float) -> None:
        """Probe IPC liveness only; never reads model output or cancels a turn."""
        misses = 0
        while not self._closed.wait(interval):
            if self.failure is not None:
                return
            try:
                self._request("ping", {"nonce": "heartbeat"}, timeout=timeout)
            except HarnessTimeout:
                misses += 1
                if misses < HEARTBEAT_MAX_MISSES:
                    continue
                self._fail_and_close_transport(HarnessTransportClosed(
                    f"the harness did not answer {misses} heartbeats "
                    f"({timeout:g}s each)"
                ))
                return
            except BaseException as error:  # noqa: BLE001 - 心跳失败必须让连接可见地死
                if not isinstance(error, HarnessClientError):
                    error = HarnessTransportClosed(str(error))
                self._fail_and_close_transport(error)
                return
            misses = 0

    def _fail_and_close_transport(self, error: BaseException) -> None:
        try:
            self._fail(error)
        finally:
            try:
                self.transport.close()
            except Exception:  # noqa: BLE001 - preserve the worker's failure
                LOGGER.exception("Unable to close failed Harness transport")

    def _handshake(self, *, expect_instance: Mapping[str, Any] | None) -> HelloResult:
        params = {
            "protocolVersion": protocol.PROTOCOL_VERSION,
            "minProtocolVersion": protocol.MIN_PROTOCOL_VERSION,
            "clientKind": self.client_kind,
            "clientVersion": self.client_version,
            "features": list(self.features),
            "expectInstance": dict(expect_instance) if expect_instance else None,
            "endpointToken": None,
            "transport": self.transport.kind,
        }
        result = self._request("hello", params, timeout=min(self.request_timeout, 15.0))
        if not isinstance(result, Mapping) or result.get("kind") != "hello":
            raise HarnessProtocolError("hello did not answer with kind=hello")
        version = str(result.get("protocolVersion") or "")
        if not version.startswith("ipc/"):
            raise HarnessProtocolError(f"hello protocolVersion is not ipc/<major>: {version!r}")
        instance_id = str(result.get("instanceId") or "")
        epoch = int(result.get("instanceEpoch") or 0)
        if not instance_id or epoch < 1:
            raise HarnessProtocolError("hello is missing instanceId/instanceEpoch")
        rejected = tuple(result.get("featuresRejected") or ())
        downgraded = [item for item in rejected if isinstance(item, Mapping) and item.get("wasRequired")]
        if downgraded:
            raise HarnessProtocolError(f"hello downgraded a required feature: {downgraded}")
        profile = str(result.get("profileId") or "")
        if self.profile_id is not None and profile and profile != self.profile_id:
            # 连到了另一个 profile 的端点：此刻**还没有**任何写操作，直接拒。
            raise HarnessRpcError(
                int(RpcCode.INSTANCE_MISMATCH),
                "instance_mismatch",
                f"endpoint belongs to {profile}, client expected {self.profile_id}",
                {"expected": self.profile_id, "actual": profile},
            )
        # 连上之后核对身份（H0-W75-G5-LEGACY-14）。管道名只由 profile 派生，与 root
        # 无关，所以"profile 对（甚至 instanceId 也对）"完全不足以说明"这就是我要的
        # 那个实例"。任何一项不符都拒绝：断开，并指出这条连接属于谁。
        try:
            facts = InstanceFacts.from_hello(result)
        except HarnessProtocolError:
            if self.expect is not None:
                # 有期望却核对不了 = 不能证明它是同一个实例 = 拒绝。方向必须保守：
                # 一条"大概没错"的连接不许被用（H0-W75-G5-LEGACY-14）。
                raise
            # 没有期望（诊断面 / 直接调用方）：留着帧继续读，`raw` 里能拿到什么报什么。
            facts = None
        if facts is not None and self.expect is not None:
            mismatches = self.expect.mismatches(facts)
            if mismatches:
                raise HarnessInstanceMismatch(
                    "connected to an endpoint that belongs to another instance: "
                    + "; ".join(item.text() for item in mismatches)
                    + f" — that connection is held by {facts.occupancy_text()}",
                    expectation=self.expect,
                    facts=facts,
                    mismatches=mismatches,
                )
        hello = HelloResult(
            protocol_version=version,
            min_protocol_version=str(result.get("minProtocolVersion") or ""),
            max_protocol_version=str(result.get("maxProtocolVersion") or ""),
            instance_id=instance_id,
            instance_epoch=epoch,
            profile_id=profile,
            endpoint_id=str(result.get("endpointId") or ""),
            endpoint_mode=str(result.get("endpointMode") or ""),
            features_accepted=tuple(str(item) for item in (result.get("featuresAccepted") or ())),
            features_rejected=rejected,
            limits=dict(result.get("limits") or {}),
            instance_facts=facts,
            raw=dict(result),
        )
        return hello

    def close(self) -> None:
        error = HarnessTransportClosed("client closed")
        with self._lifecycle_lock, self._pending_lock, self._failure_lock:
            if self._closed.is_set():
                return
            reader, heartbeat = self._reader, self._heartbeat
            schedule = self._schedule_host is not None
            terminal = self._disconnect_event() if reader is not None or schedule else None
            notify = self._seal_disconnect(terminal=terminal, deferred=schedule)
            self._closed.set()
            self._settle_all_pending(error)
        try:
            if notify is not None:
                notify()
        finally:
            try:
                self.transport.close()
            finally:
                self._wake_pending(error)
                self._signal_closed()
                current = threading.current_thread()
                for worker in (reader, heartbeat):
                    if worker is not None and worker is not current:
                        worker.join(timeout=5)

    def __enter__(self) -> "HarnessClient":
        if not self._started:
            self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @property
    def instance_id(self) -> str:
        if self.hello is None:
            raise HarnessClientError("hello has not completed")
        return self.hello.instance_id

    @property
    def instance_epoch(self) -> int:
        if self.hello is None:
            raise HarnessClientError("hello has not completed")
        return self.hello.instance_epoch

    @property
    def failure(self) -> BaseException | None:
        with self._failure_lock:
            return self._failure

    @property
    def connection_usable(self) -> bool:
        with self._failure_lock:
            return (self._failure is None and not self._schedule_stop.is_set()
                    and not (isinstance(self.transport, NamedPipeTransport) and self.transport.sealed))

    # ---------------------------------------------------------------- 请求
    def _next_id(self) -> int:
        with self._ids_lock:
            return next(self._ids)

    def _request(
        self, method: str, params: Mapping[str, Any], timeout: float | None = None,
        *, schedule_deadline: float | None = None, on_result: Callable[[Any], None] | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> Any:
        if threading.current_thread() is self._reader:
            raise HarnessClientError("a synchronous RPC cannot run on the Harness reader thread")
        if self._closed.is_set():
            raise HarnessTransportClosed("client is closed")
        failure = self.failure
        if failure is not None:
            raise failure
        budget = self.request_timeout if timeout is None else timeout
        # 回包走**一份**截止：调用方把线上有效期换算成单调时刻传进来（缺省才用本地预算），
        # 等写锁、写、等 ACK 三段共用它。形参带 `schedule_` 前缀是故意的：别的 RPC 只有
        # `timeout` 这一份预算，传错就当场拒绝，不静默忽略。
        if method == SCHEDULE_RESPONSE:
            deadline = time.monotonic() + budget if schedule_deadline is None else schedule_deadline
        elif schedule_deadline is not None:
            raise HarnessClientError("only a schedule reply takes a deadline; pass timeout=")
        else:
            deadline = None
        request_id = self._next_id()
        pending = _Pending(on_result, is_attach=method == 'session.attach')
        key = str(request_id)
        with self._pending_lock:
            if deadline is not None:
                self._check_schedule_write_open()
            else:
                failure = self.failure
                if failure is not None:
                    raise failure
            self._pending[key] = pending
        try:
            frame = protocol.encode_request(request_id, method, dict(params))
            if deadline is None:
                with self._write_lock:
                    if (failure := self.failure) is not None:
                        raise failure
                    if self._closed.is_set():
                        raise HarnessTransportClosed("client is closed")
                    if before_write is not None:
                        before_write()
                    self.transport.write(frame)
            else:
                if before_write is None:
                    self._write_schedule(frame, deadline)
                else:
                    self._write_schedule(frame, deadline, before_write=before_write)
        except BaseException as error:
            with self._pending_lock:
                # A reader response can settle this entry before the write wrapper
                # loses its receipt. Keep that result without reviving the connection.
                if (deadline is not None and isinstance(error, Exception)
                        and pending.event.is_set() and pending.error is None):
                    return pending.result
                self._pending.pop(key, None)
            raise
        if not pending.event.wait(
                budget if deadline is None else max(0, deadline - time.monotonic())):
            # 截止到了不等于超时成立：先试着**取走**自己的条目。取不到说明已经有人
            # （真实 ACK，或连接级失败）在同一把锁里结算过它，那条结果才是答案——
            # 否则一次合法 ACK 会既结算成功、又被回包方另判一个超时。
            timeout = HarnessTimeout(f"{method} did not answer in time (id={request_id})")
            if method == 'session.attach':
                with self._pending_lock:
                    if self._pending.get(key) is pending and not pending.attach_claimed:
                        del self._pending[key]
                        self._late_attaches.add(key)
                        raise timeout
                # The reader claimed this ACK before the deadline. Wait only for
                # local registration, not for another wire response.
                pending.event.wait()
            elif self._settle_pending(key, pending, error=timeout):
                raise timeout
            if pending.error is not None:
                raise pending.error
            return pending.result
        if pending.error is not None:
            raise pending.error
        return pending.result

    def _settle_pending(self, key: str, pending: _Pending, *,
                        result: Any = None, error: BaseException | None = None) -> bool:
        """结算一条 pending：取走条目、写结果、置位 event 全在同一把锁里做完。

        返回 False = 别人已经取走并写完了结果。这时调用方只能读，不许覆盖，也不许再
        宣布一个更早或更晚的结论：一条在飞的回包只允许一个结算者。
        """
        with self._pending_lock:
            if self._pending.pop(key, None) is not pending:
                return False
            pending.result, pending.error = result, error
            pending.event.set()
        return True

    def _check_schedule_write_open(self) -> None:
        stopped = self._schedule_stop.is_set() or self._closed.is_set()
        failure = self.failure
        if failure is not None:
            raise failure
        if stopped:
            raise HarnessTransportClosed("schedule reply cancelled")

    def _write_schedule(self, frame: bytes, deadline: float, *, before_write=None) -> None:
        """写一张回执：等写锁、写前、真写都用**同一个**单调截止。"""
        while True:
            self._check_schedule_write_open()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HarnessTimeout("schedule reply expired before it could be written")
            if self._write_lock.acquire(timeout=min(0.02, remaining)):
                break
        notify = None
        try:
            self._check_schedule_write_open()
            if deadline <= time.monotonic():
                raise HarnessTimeout("schedule reply expired before it could be written")
            try:
                if before_write is not None:
                    before_write()
                self.transport.write_schedule(frame, deadline, self._schedule_stop)
            except (HarnessTimeout, HarnessTransportClosed) as error:
                if getattr(error, "written", None) == 0:
                    # 传输层**确知**一字节都没写出去（发起之前就过期）：流还停在帧边界上，
                    # 只结算这条回包，连接照旧可用。已经交给内核的超时不带 `written`
                    # （字节数不可知），落到下面的保守分支。
                    #
                    # "一字节没写出去"只说明这条回包没上网，不说明连接还是好的：溢出线程
                    # 可以在写前 gate 之后、真正发起之前抢先把连接判死。首发故障若已发布，
                    # 它才是这条回包的归宿，不许用一条更晚的超时冒充结论。
                    failure = self.failure
                    if failure is not None and failure is not error:
                        raise failure from error
                    raise
                notify = self._publish_failure(error, defer_disconnect=True)
                self._abort_schedule_transport()
                failure = self.failure
                if failure is not None and failure is not error:
                    raise failure from error
                raise
            except BaseException as error:
                failure = HarnessTransportClosed(f"schedule reply write interrupted: {type(error).__name__}")
                notify = self._publish_failure(failure, defer_disconnect=True)
                self._abort_schedule_transport()
                if isinstance(error, Exception):
                    raise (self.failure or failure) from error
                raise
        finally:
            self._write_lock.release()
            if notify is not None:
                notify()

    def _wait_for_writer(self) -> None:
        with self._write_lock:
            pass

    def observe_schedule_disconnect(self, callback: Callable[[HarnessClient], None]) -> None:
        self._disconnect_notifications.observe(callback, self)

    def _seal_disconnect(self, *, terminal, deferred=False):
        if self._schedule_stop.is_set():
            return None
        hooks = self._schedule_host.seal() if self._schedule_host is not None else ()
        notify = self._disconnect_notifications.seal(self, terminal, hooks, deferred=deferred)
        self._schedule_stop.set()
        return notify

    def _abort_schedule_transport(self) -> None:
        try:
            self.transport.abort_schedule_io()
        except Exception:  # noqa: BLE001 - a teardown fault must not mask the published failure
            LOGGER.exception("Unable to interrupt schedule reply I/O")

    def cancel_schedule_io(self) -> None:
        notify = self._publish_failure(
            HarnessTransportClosed("schedule reply cancelled during shutdown"), defer_disconnect=True)
        try:
            self._abort_schedule_transport()
        finally:
            if notify is not None:
                notify()

    def _signal_closed(self) -> None:
        try:
            self._queue.put_nowait(_Closed())
        except queue.Full:
            pass

    def _wake_pending(self, error: BaseException) -> None:
        # 先写结果再清表都在同一把锁里：见到"条目已不在表里"的一方据此可以确定结果
        # 已经写完（`_settle_pending` 的同一规则）。
        with self._pending_lock:
            self._settle_all_pending(error)

    def _settle_all_pending(self, error: BaseException) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        self._late_attaches.clear()
        for entry in pending:
            entry.error = error
            entry.event.set()

    # --------------------------------------------------------------- 读线程
    def _closed_message(self, default: str) -> str:
        """断线异常文本：对端自己说的原因（如 stderr 上的 lease 冲突）优先。

        `Transport.close_reason()` 是有界的（stdio 会短暂等一下 stderr 线程），
        不返回空等；没有原因时保持原来的措辞。
        """
        try:
            detail = str(self.transport.close_reason() or "").strip()
        except Exception:  # noqa: BLE001 - 取原因失败不许掩盖"连接断了"这个事实
            detail = ""
        return f"{default}: {detail}" if detail else default

    def _reader_loop(self) -> None:
        reader = protocol.NdjsonReader(
            self.transport.read_available, max_frame_bytes=self.max_frame_bytes
        )
        failure: BaseException | None = None
        try:
            while not self._closed.is_set():
                frame = reader.read_frame()
                if frame is None:
                    failure = HarnessTransportClosed(
                        self._closed_message("the harness closed the connection")
                    )
                    break
                self._dispatch(frame)
                if self._overflow is not None and not isinstance(self.transport, StdioTransport):
                    raise self._overflow
        except BaseException as error:  # noqa: BLE001 - 读线程的失败必须可见地传播
            failure = error
        if failure is None:
            failure = HarnessTransportClosed(
                self._closed_message("the harness connection ended")
            )
        self._fail_and_close_transport(failure)

    def _publish_failure(self, error: BaseException, *, defer_disconnect=False):
        # Claim/revoke is decided before stop is visible or any pending RPC wakes.
        with self._pending_lock, self._failure_lock:
            if self._failure is not None:
                return None
            notify = self._seal_disconnect(terminal=self._disconnect_event(), deferred=defer_disconnect)
            self._failure = error
            self._settle_all_pending(error)
        self._signal_closed()
        return notify

    def _fail(self, error: BaseException, *, final_notice=None) -> None:
        notify = self._publish_failure(error, defer_disconnect=self._schedule_host is not None)
        if notify is not None:
            notify(final_notice)

    def _disconnect_event(self) -> ConnectionDisconnected | None:
        hello = self.hello
        if hello is not None:
            return ConnectionDisconnected(hello.instance_id, hello.instance_epoch)
        return None

    def _dispatch(self, frame: Mapping[str, Any]) -> None:
        if "id" in frame and ("result" in frame or "error" in frame):
            key = str(frame.get("id"))
            with self._pending_lock:
                pending = self._pending.get(key)
                late_attach = key in self._late_attaches
                self._late_attaches.discard(key)
                if pending is not None and pending.is_attach:
                    pending.attach_claimed = True
            if late_attach:
                result = frame.get('result')
                if isinstance(result, Mapping) and result.get('kind') == 'attach' and result.get('subscriptionId'):
                    self._release_attach_in_background(str(result['subscriptionId']))
                return
            if pending is None:
                # 从不在飞的 id：入审计，不执行（F10）。**除了连接级故障**：服务端用
                # 一个 `id: null` 的错误帧说明这条连接为什么要断（空闲窗口 / 半帧 /
                # 非法 JSON，服务端只有这两处 `send_error(Value::Null, …)`，都是
                # `closes`）。把它当"迟到应答"丢掉，调用方就既看不到原因、也等不到
                # 那个永远不会来的 EOF——对端还开着管道，只能挂到自己的外层超时。
                # 4.5 冻结包产品路径那次 32 s 断连就是这样被静默吞掉的。
                self._raise_closing_fault(frame)
                return
            if "error" in frame:
                self._settle_pending(key, pending, error=rpc_error_from_payload(dict(frame.get("error") or {})))
                return
            result = frame.get("result")
            if pending.on_result is not None:
                try:
                    pending.on_result(result)
                except HarnessClientError as error:
                    self._settle_pending(key, pending, error=error)
                    raise
            self._settle_pending(key, pending, result=result)
            return
        method = frame.get("method")
        params = frame.get("params") or {}
        if not isinstance(params, Mapping):
            raise HarnessProtocolError("notification params must be an object")
        if method == SCHEDULE_REQUEST:
            if self._schedule_host is not None:
                try:
                    self._schedule_host.receive(self, params)
                except Exception:  # noqa: BLE001 - a host adapter must not kill the reader
                    LOGGER.error("schedule host handler failed")
            return
        if method == "event":
            self._on_event(params)
            return
        if method == "approval.request":
            request = approval_from_notification(params)
            projection = self._projection_for_wire(request.route_identity)
            if projection.note_approval(request):
                self._publish(request)
            elif projection.resync_required:
                raise HarnessTransportClosed('approval admission overflow: reconnect and resynchronize')
            return
        if method == "question.request":
            # 模型在问人一件事。静默丢掉这一帧（修前的形态）就是让界面什么都不显示，
            # 而回合一直等到 `expiresAt`、按模型自己声明的 `defaultAnswer` 继续——
            # 用户既没被问到，也不知道自己"错过"了一问。畸形帧同样不许吞：编一张空卡
            # 或一声不响都比一条可查的 `ProtocolNotice` 更坏。
            question = question_from_notification(params)
            if question is None:
                self._publish(
                    ProtocolNotice(
                        message=(
                            "malformed question.request: identity, questionId, "
                            "questionRevision (>= 1) and question are required"
                        ),
                        raw=frame,
                    )
                )
                return
            self._publish(question)
            return
        if method == "server.notice":
            kind = str(params.get("kind") or "")
            if kind == "history_invalidated" and not self._apply_history_boundary(params):
                return
            if params.get("closeAfter") is True or params.get("resync") == "full_required":
                with self._projections_lock:
                    for projection in self._projections.values():
                        projection.require_resync(kind)
                error = HarnessTransportClosed(f"{kind}: reconnect and resynchronize")
                self._fail(error, final_notice=ServerNotice(kind=kind, params=params))
                raise error
            self._publish(ServerNotice(kind=kind, params=params))
            return
        self._publish(ProtocolNotice(message=f"unknown notification {method!r}", raw=frame))

    def _apply_history_boundary(self, params: Mapping[str, Any]) -> bool:
        mode = params.get('mode')
        wire = params.get('identity')
        identity = wire if isinstance(wire, Mapping) else {}
        subscription = params.get('subscriptionId')
        through = params.get('throughSequence')
        if self.hello is None:
            self._publish(ProtocolNotice(message='history_invalidated before hello', raw=params))
            return False
        if any(
            type(identity.get(field)) is type(expected) and identity[field] != expected
            for field, expected in (('profileId', self.profile_id), ('instanceId', self.instance_id),
                                    ('instanceEpoch', self.instance_epoch))
            if identity.get(field) not in (None, '')
        ):
            return False

        def matches(field, expected):
            value = identity.get(field)
            return not isinstance(value, str) or not value or value == expected

        with self._projections_lock:
            scoped = {
                key: projection for key, projection in self._projections.items()
                if matches('sessionId', key[0]) and matches('branchId', key[1])
                and matches('backendId', projection.identity.backend_id)
            }
            active = [(projection, self._subscriptions[key] == self._record_routes.get(key))
                      for key, projection in scoped.items() if key in self._subscriptions
                      and (not isinstance(subscription, str) or not subscription
                           or self._subscriptions[key] == subscription)]
            if not active:
                for key in scoped.keys() & self._attaching.keys():
                    waiting = self._attaching[key].notices
                    if len(waiting) >= self._queue.maxsize:
                        raise HarnessBackpressure('history notices exceeded the attach handoff bound')
                    waiting.append(params)
                return False

        fact = mode in ('forget', 'purge')
        valid = (type(params.get('version')) is int and params['version'] == 1
                 and type(identity.get('instanceEpoch')) is int
                 and all(isinstance(identity.get(field), str) and identity[field]
                         for field in ('profileId', 'instanceId', 'backendId', 'sessionId', 'branchId'))
                 and isinstance(subscription, str) and bool(subscription)
                 and type(through) is int and through >= 0)
        if fact:
            revision, scope = params.get('factRevision'), params.get('factScope')
            if (valid and type(revision) is int and revision > 0 and through == 0
                    and isinstance(scope, Mapping) and isinstance(scope.get('id'), str) and scope['id']
                    and scope.get('kind') in ('user', 'session', 'workspace', 'persona')
                    and (scope['kind'] != 'session' or scope['id'] == identity['sessionId'])):
                projection, read_only = active[0]
                applied = projection.apply_fact_revision(revision)
                if read_only and applied:
                    self._disconnect_notifications.frame(ServerNotice(kind='history_invalidated', params=params))
                return applied and not read_only
        elif valid and mode in ('clear', 'delete', 'recall'):
            try:
                coordinate = _history_coordinate(params, 'throughSequence')
            except HarnessProtocolError:
                coordinate = None
            if coordinate is not None:
                projection, read_only = active[0]
                applied = self._apply_boundary(projection, *coordinate, read_only=read_only)
                if read_only:
                    self._disconnect_notifications.frame(ServerNotice(kind='history_invalidated', params=params))
                    return False
                if not applied:
                    # A fetch may have seeded the coordinate before the wire notice.
                    # That does not retire any independently displayed record page.
                    self._disconnect_notifications.frame(ServerNotice(
                        kind='records_history_boundary', params=params))
                return applied

        self._publish(ProtocolNotice(message='malformed history_invalidated notice', raw=params))
        if fact:
            for projection, _ in active:
                self._publish(ServerNotice(kind='fact_authority_unknown', params={
                    'identity': self._identity_wire(projection.identity),
                }))
            return False
        for projection, _ in active:
            projection.require_resync('malformed_history_invalidated')
        raise HarnessTransportClosed('malformed history_invalidated: reconnect and resynchronize')

    def _is_record_subscription(self, key):
        with self._projections_lock:
            receipt = self._subscriptions.get(key)
            return receipt is not None and receipt == self._record_routes.get(key)

    def _apply_boundary(self, projection, sequence, version, *, read_only=False):
        notices = []
        applied = projection.apply_history_boundary(sequence, version=version, notices=notices)
        if not read_only:
            for notice in notices:
                self._publish(notice)
        return applied

    def _accept_history_ack(self, result, request):
        if not isinstance(result, Mapping) or result.get('invalidated') is not True:
            return
        coordinate = _history_coordinate(result)
        if coordinate is None:
            return
        identity = EventIdentity.from_wire(request['identity']).session()
        sequence, version = coordinate
        read_only = self._is_record_subscription(identity.key)
        if self._apply_boundary(self.projection(identity), sequence, version, read_only=read_only):
            notice = ServerNotice(kind='history_invalidated', params={
                'identity': request['identity'], 'mode': request['mode'], 'version': 1,
                'throughSequence': sequence, 'historyVersion': version,
            })
            if read_only:
                self._disconnect_notifications.frame(notice)
            else:
                self._publish(notice)

    def _seed_history_coordinate(self, projection, coordinate, *, read_only=False):
        if coordinate is not None:
            sequence, version = coordinate
            self._apply_boundary(projection, sequence, version, read_only=read_only)
            notices = projection.seed_history_cursor(projection.history_floor)
            if not read_only:
                for notice in notices:
                    self._publish(notice)

    def _request_attach(self, identity, params, timeout, *, read_only=False):
        handoff = _AttachHandoff(read_only, [])
        with self._projections_lock:
            previous = self._subscriptions.pop(identity.key, None)
            self._attaching[identity.key] = handoff
            if read_only:
                self._record_routes.setdefault(identity.key, '')
        if previous is not None:
            # H can replace the old receipt even if this ACK never reaches P.
            self._notify_subscription_retiring(identity)

        def register(result):
            if not isinstance(result, Mapping) or result.get('kind') != 'attach' or not result.get('subscriptionId'):
                raise HarnessProtocolError('session.attach returned no subscription')
            self._seed_history_coordinate(self.projection(identity), _history_coordinate(result), read_only=read_only)
            with self._projections_lock:
                receipt = self._subscriptions[identity.key] = str(result['subscriptionId'])
                if read_only:
                    self._record_routes[identity.key] = receipt
                self._attaching.pop(identity.key)
            for notice in handoff.notices:
                if self._apply_history_boundary(notice):
                    self._publish(ServerNotice(kind='history_invalidated', params=notice))

        try:
            return self._request('session.attach', params, timeout, on_result=register)
        except HarnessClientError:
            if previous is not None:
                # A rejected request may not have replaced the old ID at H.
                self._release_attach_in_background(previous)
            raise
        finally:
            with self._projections_lock:
                self._attaching.pop(identity.key, None)

    def _raise_closing_fault(self, frame: Mapping[str, Any]) -> None:
        """`id: null` 的错误帧 = 这条连接要断了；把它变成**可读的失败**。

        契约 F7/F8 里服务端在断链前只留这一句（`framing_incomplete` 的空闲窗口或半
        帧），`id` 是 null，挂不到任何在飞的请求上。读线程把它抛出去，`_reader_loop`
        收进 `failure`，于是每个等着的调用方立刻拿到"为什么断"，而不是等到外层超时。
        """
        if frame.get("id") is not None:
            return
        error = frame.get("error")
        if not isinstance(error, Mapping):
            return
        name = str(error.get("errorName") or error.get("code") or "").strip()
        message = str(error.get("message") or "").strip()
        data = error.get("data")
        framing = ""
        if isinstance(data, Mapping):
            framing = str(data.get("framingCode") or "").strip()
        parts = [part for part in (name, message) if part]
        reason = ": ".join(parts)
        if framing:
            reason = f"{reason} ({framing})" if reason else framing
        raise HarnessTransportClosed(
            self._closed_message(
                f"the harness closed the connection: {reason}"
                if reason
                else "the harness closed the connection"
            )
        )

    def _on_event(self, params: Mapping[str, Any]) -> None:
        event = event_from_notification(params)
        if isinstance(event, DurableEvent) and event.subscription_id:
            key = (event.identity.session_id, event.identity.branch_id)
            with self._projections_lock:
                if key in self._record_routes:
                    handoff = self._attaching.get(key)
                    retired = self._record_routes[key]
                    active = self._subscriptions.get(key)
                    # A live attach can deliver replay before its ACK. Keep that
                    # path, but never project frames from the retiring read receipt.
                    if (event.subscription_id == retired or (handoff is not None and handoff.read_only)
                            or (handoff is None and event.subscription_id != active)):
                        return
        projection = self._projection_for_wire(event.identity)
        if isinstance(event, DurableEvent):
            if self._schedule_host is not None and event.category == "turn_terminal" and event.identity.turn_id:
                owner_scope = SessionIdentity(event.identity.profile_id, event.identity.backend_id,
                                              event.identity.session_id, event.identity.branch_id)
                self._schedule_host.revoke(identity=owner_scope, turn=event.identity.turn_id)
            notices = projection.apply_durable(event)
            self._publish(event)
            for notice in notices:
                self._publish(notice)
            return
        if isinstance(event, DisplayUpdate):
            with projection.read_lock():
                admitted = projection.permits_ephemeral(event.identity.turn_id)
                notices = projection.apply_display(event)
            if admitted:
                self._publish(event)
            for notice in notices:
                self._publish(notice)
            return
        if isinstance(event, DiagnosticUpdate):
            # 诊断帧只贡献进度/说明（C6）；投影必须看到它，否则界面拿不到百分比。
            with projection.read_lock():
                admitted = projection.permits_ephemeral(event.identity.turn_id)
                projection.apply_diagnostic(event)
            if admitted:
                self._publish(event)
            return
        self._publish(event)

    def _publish(self, item: Any) -> None:
        self._disconnect_notifications.frame(item)
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            if getattr(item, "droppable", False):
                self.dropped_events += 1
                return
            if self._overflow is None:
                self._overflow = HarnessBackpressure(
                    "the client event queue is full; reconnect and resynchronize"
                )
                notify = self._publish_failure(
                    self._overflow, defer_disconnect=self._schedule_host is not None,
                )
                with self._projections_lock:
                    for projection in self._projections.values():
                        projection.apply_server_notice({"kind": "client_overflow", "resync": "full_required"})
                if notify is not None:
                    notify(ServerNotice(kind="client_overflow", params={"resync": "full_required"}))

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        """Subscribe to frames and terminal disconnect. Callbacks must not issue RPCs."""
        return self._disconnect_notifications.subscribe(callback)

    def next_event(self, timeout: float | None = None) -> Any:
        """取下一个类型化事件；超时抛 `HarnessTimeout`。

        `timeout` 是一次短 poll（消费方传 0.1 s 级别），不是回合预算；连接关闭/心跳
        超时/读线程失败会立即唤醒（队列里有 `_Closed` 且 `failure` 已置位），所以在
        不传 timeout 时也不会对一次失联无限阻塞。
        """
        if self.failure is not None:
            raise self.failure
        try:
            item = self._queue.get(timeout=timeout) if timeout is not None else self._queue.get()
        except queue.Empty as error:
            raise HarnessTimeout("no event arrived in time") from error
        if isinstance(item, _Closed) or self.failure is not None:
            failure = self.failure
            raise failure if failure is not None else HarnessTransportClosed("connection closed")
        return item

    # ------------------------------------------------------- 队列占用（单消费者）
    def claim_consumer(self, owner: Any) -> bool:
        """登记自己为这条连接的**唯一**事件消费者；已被别人占着就返回 False。

        幂等：同一个 `owner` 重复登记仍然成功（回合的 `start()` 与 `wait()` 各自登记一次）。
        拒绝方向是保守的——宁可让调用方带着明确原因失败，也不许两个泵同抢一个队列。
        """
        with self._consumer_lock:
            if self._consumer_owner is not None and self._consumer_owner is not owner:
                return False
            self._consumer_owner = owner
            return True

    def release_consumer(self, owner: Any) -> None:
        with self._consumer_lock:
            if self._consumer_owner is owner:
                self._consumer_owner = None
                if self._schedule_host is not None:
                    self._schedule_host.revoke(owner=owner)

    @property
    def consumer_busy(self) -> bool:
        with self._consumer_lock:
            return self._consumer_owner is not None

    # ------------------------------------------------------------- 投影管理
    def projection(self, identity: SessionIdentity) -> SessionProjection:
        with self._projections_lock:
            projection = self._projections.get(identity.key)
            if projection is None:
                projection = SessionProjection(identity)
                self._projections[identity.key] = projection
            return projection

    def _projection_for_wire(self, event_identity: Any) -> SessionProjection:
        with self._projections_lock:
            key = (event_identity.session_id, event_identity.branch_id)
            projection = self._projections.get(key)
            if projection is None:
                projection = SessionProjection(
                    SessionIdentity(
                        profile_id=event_identity.profile_id,
                        backend_id=event_identity.backend_id,
                        session_id=event_identity.session_id,
                        branch_id=event_identity.branch_id,
                    )
                )
                self._projections[key] = projection
            return projection

    def _require_profile(self, identity: SessionIdentity) -> None:
        if self.profile_id is not None and identity.profile_id != self.profile_id:
            raise HarnessRpcError(
                int(RpcCode.INSTANCE_MISMATCH),
                "instance_mismatch",
                f"identity.profileId={identity.profile_id} but the endpoint serves {self.profile_id}",
            )

    def _identity_wire(self, identity: SessionIdentity, **extra: Any) -> dict:
        return identity.to_wire(
            instance_id=self.instance_id, instance_epoch=self.instance_epoch, **extra
        )

    # ------------------------------------------------------------------ API
    def attach(
        self,
        identity: SessionIdentity,
        *,
        cursor_sequence: int | None = None,
        want_display: bool = True,
        streams: Iterable[str] = DEFAULT_STREAMS,
        want_diagnostics: bool = False,
        guard: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        allow_resync: bool = True,
    ) -> AttachResult:
        """Attach and replay through the advertised watermark."""
        with self._attach_lock:
            return self._attach(identity, cursor_sequence, want_display, streams,
                                want_diagnostics, guard, timeout, allow_resync)

    def _attach(self, identity, cursor_sequence, want_display, streams,
                want_diagnostics, guard, timeout, allow_resync):
        self._require_profile(identity)
        projection = self.projection(identity)
        sequence = projection.applied_sequence if cursor_sequence is None else int(cursor_sequence)
        with self._projections_lock:
            existing = self._subscriptions.get(identity.key)
        if existing and existing not in self._history_reader_refs:
            self.detach(existing, reason="client_switch")
        params: dict[str, Any] = {
            "identity": self._identity_wire(identity),
            "cursor": {
                "mode": "resume",
                "instanceId": self.instance_id,
                "instanceEpoch": self.instance_epoch,
                "sequence": sequence,
            },
            "subscription": {
                "wantDisplay": bool(want_display),
                "streams": list(streams),
                "wantDiagnostics": bool(want_diagnostics),
            },
        }
        if guard:
            params["guard"] = dict(guard)
        try:
            result = self._request_attach(identity, params, timeout)
        except HarnessRpcError as error:
            if error.rpc_code is RpcCode.ATTACH_OVERRUN:
                return self._attach_after_overrun(
                    identity, sequence, params, timeout, resynced=False
                )
            if error.needs_full_resync and allow_resync:
                projection.reset()
                restart = self._resync_cursor(error)
                resynced = self.attach(
                    identity,
                    cursor_sequence=restart,
                    want_display=want_display,
                    streams=streams,
                    want_diagnostics=want_diagnostics,
                    guard=guard,
                    timeout=timeout,
                    allow_resync=False,
                )
                return replace(resynced, resynced=True)
            raise
        return self._finish_or_detach(identity, result, resynced=False)

    def _resync_cursor(self, error: HarnessRpcError) -> int:
        data = error.data if isinstance(error.data, Mapping) else {}
        if error.rpc_code is RpcCode.CURSOR_FROM_FUTURE:
            return int(data.get("highWatermark") or 0)
        oldest = data.get("oldestAvailableSequence")
        if isinstance(oldest, int) and oldest > 1:
            return oldest - 1
        return 0

    def _attach_after_overrun(
        self,
        identity: SessionIdentity,
        sequence: int,
        params: Mapping[str, Any],
        timeout: float | None,
        *,
        resynced: bool,
    ) -> AttachResult:
        """重放超限：不注册订阅，改用 `event.fetch` 分页补齐，再 live_only attach。"""
        self.repair_history(identity, from_sequence=sequence + 1, timeout=timeout)
        live_params = dict(params)
        live_params["cursor"] = {
            "mode": "live_only",
            "instanceId": self.instance_id,
            "instanceEpoch": self.instance_epoch,
            "sequence": 0,
        }
        result = self._request_attach(identity, live_params, timeout)
        return self._finish_or_detach(identity, result, resynced=resynced)

    def _finish_or_detach(self, identity, result, *, resynced):
        try:
            return self._finish_attach(identity, result, resynced=resynced)
        except HarnessClientError:
            self._detach_failed_attach(str(result['subscriptionId']))
            raise

    def _detach_failed_attach(self, subscription):
        try:
            self.detach(subscription, reason='error')
        except HarnessClientError:
            LOGGER.debug('failed to detach after history synchronization failed', exc_info=True)

    def _finish_attach(
        self, identity: SessionIdentity, result: Mapping[str, Any], *, resynced: bool
    ) -> AttachResult:
        if not isinstance(result, Mapping) or result.get("kind") != "attach":
            raise HarnessProtocolError("session.attach did not answer with kind=attach")
        projection = self.projection(identity)
        replay = result.get("replay") or {}
        events: list[DurableEvent] = []
        for raw in replay.get("events") or ():
            envelope = raw.get("envelope") if isinstance(raw, Mapping) else None
            if not isinstance(envelope, Mapping):
                continue
            events.append(
                DurableEvent(
                    identity=EventIdentity.from_wire(envelope.get("identity") or {}),
                    sequence=int(raw.get("sequence") or envelope.get("sequence") or 0),
                    category=str(envelope.get("category") or ""),
                    payload=envelope.get("payload") or {},
                    envelope=envelope,
                    delivery=str(raw.get("delivery") or "replay"),
                    subscription_id=result.get("subscriptionId"),
                )
            )
        for event in events:
            for notice in projection.apply_durable(event):
                self._publish(notice)
        high_watermark = int(result.get("highWatermark") or 0)
        truncated = replay.get("truncated")
        if isinstance(truncated, Mapping):
            # 显式截断：不补齐就返回等于把洞交给 UI 自己发现。
            self.repair_history(
                identity, from_sequence=projection.applied_sequence + 1
            )
        if projection.applied_sequence < high_watermark:
            self.repair_history(identity, from_sequence=projection.applied_sequence + 1)
        if projection.applied_sequence < high_watermark:
            raise HarnessProtocolError("attach did not establish a contiguous history boundary")
        subscription_id = str(result.get("subscriptionId") or "")
        return AttachResult(
            subscription_id=subscription_id,
            high_watermark=high_watermark,
            resume_from=int(result.get("resumeFrom") or high_watermark + 1),
            replay_from=int(replay.get("fromSequence") or 0),
            replay_to=int(replay.get("toSequence") or 0),
            replay_events=tuple(events),
            truncated=truncated if isinstance(truncated, Mapping) else None,
            display_snapshot=result.get("displaySnapshot"),
            buffered_bytes=int(result.get("bufferedBytes") or 0),
            instance_id=str(result.get("instanceId") or self.instance_id),
            instance_epoch=int(result.get("instanceEpoch") or self.instance_epoch),
            resynced=resynced,
        )

    def attach_recent(self, identity: SessionIdentity, *, limit_events: int,
                      timeout: float | None = None, want_display: bool = True) -> int:
        """Register live delivery at H, then seed only a bounded suffix through H."""
        with self._attach_lock:
            return self._attach_recent(identity, limit_events, timeout, want_display)

    def _attach_recent(self, identity, limit_events, timeout, want_display):
        if not 1 <= limit_events <= 1000:
            raise ValueError("limit_events must be 1..1000")
        self._require_profile(identity)
        projection = self.projection(identity)
        with self._projections_lock:
            existing = self._subscriptions.get(identity.key)
        if existing and (not want_display or (not self._is_record_subscription(identity.key)
                        and projection.high_watermark and not projection.needs_resync)):
            return projection.high_watermark
        if existing and existing not in self._history_reader_refs:
            self.detach(existing, reason="client_switch")
        result = self._request_attach(identity, {
            "identity": self._identity_wire(identity),
            "cursor": {"mode": "live_only", "instanceId": self.instance_id,
                       "instanceEpoch": self.instance_epoch, "sequence": 0},
            "subscription": {"wantDisplay": want_display,
                             "streams": list(DEFAULT_STREAMS) if want_display else [],
                             "wantDiagnostics": want_display},
            **({} if want_display else {"guard": {"replayLimitEvents": 0}}),
        }, timeout, read_only=not want_display)
        if not isinstance(result, Mapping) or result.get("kind") != "attach":
            raise HarnessProtocolError("session.attach did not answer with kind=attach")
        subscription = str(result["subscriptionId"])
        try:
            high = int(result["highWatermark"])
            if high and want_display:
                start = max(1, high - limit_events + 1)
                events = []
                last_coordinate = None
                while start <= high:
                    fetched = self.fetch(
                        identity, start, limit_events=high - start + 1, timeout=timeout,
                    )
                    last_coordinate = fetched.history_coordinate
                    self._seed_history_coordinate(projection, last_coordinate)
                    page = self._range_events(fetched, identity, start, high)
                    if not page:
                        break
                    events.extend(page)
                    next_sequence = fetched.next_sequence
                    if next_sequence <= page[-1].sequence:
                        raise HarnessProtocolError("history pagination did not advance")
                    start = next_sequence
                    if fetched.exhausted:
                        break
                if not events:
                    if _history_coordinate(result) is not None or last_coordinate is not None:
                        if projection.history_floor < high:
                            raise HarnessProtocolError('empty fetch does not establish the visible history boundary')
                    elif high != int(result.get("resumeFrom") or 0) - 1:
                        raise HarnessProtocolError("empty history does not match the attach watermark")
                    for notice in projection.seed_history_cursor(high):
                        self._publish(notice)
                elif events[-1].sequence != high:
                    raise HarnessProtocolError("recent history did not reach its attach watermark")
                else:
                    for notice in projection.apply_recent(events):
                        self._publish(notice)
                if projection.high_watermark < high:
                    raise HarnessProtocolError("recent attach did not establish a contiguous history boundary")
            return high
        except Exception:
            self._detach_failed_attach(subscription)
            raise

    def attach_history_reader(self, identity, *, timeout=None) -> str:
        """Borrow an existing subscription or return ownership of a temporary one."""
        with self._attach_lock:
            receipt = self._subscriptions.get(identity.key)
            if receipt and not self._is_record_subscription(identity.key):
                return ""
            if not receipt:
                self.attach_recent(identity, limit_events=1, want_display=False, timeout=timeout)
                receipt = self._subscriptions[identity.key]
            self._history_reader_refs[receipt] = self._history_reader_refs.get(receipt, 0) + 1
            return receipt

    def detach_history_reader(self, identity, subscription):
        with self._attach_lock:
            count = self._history_reader_refs.get(subscription, 0)
            if count > 1:
                self._history_reader_refs[subscription] = count - 1
                return
            self._history_reader_refs.pop(subscription, None)
            if not count or self._subscriptions.get(identity.key) != subscription:
                return
            try:
                self.detach(subscription)
            except HarnessClientError:
                self._release_attach_in_background(subscription)

    def _release_attach_in_background(self, receipt):
        def release():
            try:
                # A retired ID cannot become live again. Do not hold the attach
                # lock waiting for its cleanup ACK against a shared connection.
                self._request('session.detach', {'subscriptionId': receipt, 'reason': 'error'})
            except HarnessClientError:
                LOGGER.debug('could not confirm release of attach receipt %s', receipt, exc_info=True)

        threading.Thread(target=release, name='harness-attach-release', daemon=True).start()

    def fetch_range(self, identity: SessionIdentity, first: int, last: int, *,
                    timeout: float | None = None) -> tuple[DurableEvent, ...]:
        """Read one ascending page up to last, tolerating a pruned prefix only."""
        if not 1 <= first <= last <= first + 999:
            raise ValueError("invalid bounded event range")
        result = self.fetch(identity, first, limit_events=last - first + 1, timeout=timeout)
        return self._range_events(result, identity, first, last)

    @staticmethod
    def _range_events(result, identity, first, last):
        events = tuple(event for event in result.events if first <= event.sequence <= last)
        if any(event.identity.session() != identity for event in events):
            raise HarnessProtocolError("history returned an event for another branch")
        if events and any(event.sequence != events[0].sequence + i for i, event in enumerate(events)):
            raise HarnessProtocolError("history returned a non-contiguous page")
        return events

    def _notify_subscription_retiring(self, identity):
        self._disconnect_notifications.frame(ServerNotice(kind='subscription_retiring', params={
            'identity': self._identity_wire(identity),
        }))

    def detach(self, subscription_id: str, *, reason: str = "idle") -> dict:
        if reason not in ("client_switch", "idle", "error"):
            raise ValueError("reason must be client_switch, idle or error")
        with self._attach_lock:
            with self._projections_lock:
                detached = [self._projections[key].identity for key, value in self._subscriptions.items()
                            if value == subscription_id]
                for identity in detached:
                    del self._subscriptions[identity.key]
            for identity in detached:
                self._notify_subscription_retiring(identity)
            result = self._request(
                "session.detach", {"subscriptionId": subscription_id, "reason": reason}
            )
        return dict(result or {})

    def fetch(
        self, identity: SessionIdentity, from_sequence: int, *, limit_events: int = 200,
        timeout: float | None = None,
    ) -> FetchResult:
        params = {
            "identity": self._identity_wire(identity),
            "fromSequence": int(from_sequence),
            "limitEvents": int(limit_events),
            "instance": {"instanceId": self.instance_id, "instanceEpoch": self.instance_epoch},
        }
        result = self._request("event.fetch", params, timeout) or {}
        return FetchResult(
            events=self._fetched_events(result),
            next_sequence=int(result.get("nextSequence") or from_sequence),
            high_watermark=int(result.get("highWatermark") or 0),
            exhausted=bool(result.get("exhausted")),
            history_coordinate=_history_coordinate(result),
        )

    def canonical_history_page(self, identity: SessionIdentity, before: int | None, *,
                               limit_events: int, timeout: float | None = None):
        """Read a bounded backwards page in lineage, not live projection, coordinates."""
        self._require_profile(identity)
        params = {
            "identity": self._identity_wire(identity), "canonical": True,
            "limitEvents": limit_events,
            "instance": {"instanceId": self.instance_id, "instanceEpoch": self.instance_epoch},
        }
        if before is not None:
            params["beforeSequence"] = before
        result = self._request("event.fetch", params, timeout)
        if not isinstance(result, Mapping) or result.get("kind") != "canonicalHistory":
            raise HarnessProtocolError("engine does not support canonical history pagination")
        events = self._fetched_events(result)
        if len(events) > limit_events or any(
            event.identity.session_id != identity.session_id
            or event.identity.profile_id != identity.profile_id
            or event.identity.backend_id != identity.backend_id for event in events
        ):
            raise HarnessProtocolError("canonical history returned events outside its scope")
        positions = [event.sequence for event in events]
        if (positions != sorted(set(positions)) or any(position < 1 for position in positions)
                or (before is not None and positions and positions[-1] >= before)):
            raise HarnessProtocolError("canonical history did not move backwards")
        cursor = result.get("nextBeforeSequence")
        if cursor is not None and (type(cursor) is not int or not positions or cursor != positions[0]):
            raise HarnessProtocolError("canonical history returned an invalid cursor")
        coordinate = _history_coordinate(result)
        if coordinate is None:
            raise HarnessProtocolError("canonical history returned no visibility coordinate")
        projection = self.projection(identity)
        self._seed_history_coordinate(projection, coordinate, read_only=self._is_record_subscription(identity.key))
        through, version = coordinate
        revision = projection.history_revision
        if revision != (version, through) and not (coordinate == (0, 0) and revision == (0, -1)):
            raise HarnessProtocolError("canonical history visibility changed during read")
        return events, cursor, revision

    @staticmethod
    def _fetched_events(result):
        events: list[DurableEvent] = []
        for raw in result.get("events") or ():
            envelope = raw.get("envelope") if isinstance(raw, Mapping) else None
            if not isinstance(envelope, Mapping):
                continue
            events.append(
                DurableEvent(
                    identity=EventIdentity.from_wire(envelope.get("identity") or {}),
                    sequence=int(raw.get("sequence") or envelope.get("sequence") or 0),
                    category=str(envelope.get("category") or ""),
                    payload=envelope.get("payload") or {},
                    envelope=envelope,
                    delivery="fetch",
                )
            )
        return tuple(events)

    def usage(
        self,
        identity: SessionIdentity,
        *,
        turn_id: str | None = None,
        limit_rows: int = USAGE_QUERY_MAX_ROWS,
        timeout: float | None = None,
    ) -> UsageReport:
        """读**这个**回合的逐请求用量账（`usage.query`，只读、有界、按 session/turn）。

        `turnId` 省略时取该分支最新的已发布终态——面板在回合结束那一刻正是这个场景。
        服务端对"还没有终态的回合"和"终态已被保留窗口裁掉的回合"都返回错误而不是空
        列表：空列表会被读成"这一轮没花钱"。
        """
        if not 1 <= int(limit_rows) <= USAGE_QUERY_MAX_ROWS:
            raise ValueError(f"limit_rows must be 1..{USAGE_QUERY_MAX_ROWS}")
        params: dict[str, Any] = {
            "identity": self._identity_wire(identity, turn_id=turn_id),
            "limitRows": int(limit_rows),
        }
        if turn_id:
            params["turnId"] = str(turn_id)
        result = self._request("usage.query", params, timeout) or {}
        if result.get("kind") != "usage":
            raise HarnessProtocolError("usage.query did not answer with kind=usage")
        rows = result.get("requests") or ()
        return UsageReport(
            turn_id=str(result.get("turnId") or ""),
            requests=tuple(row for row in rows if isinstance(row, Mapping)),
            usage_complete=bool(result.get("usageComplete")),
            missing_request_ids=tuple(
                str(item) for item in (result.get("missingRequestIds") or ())
            ),
            truncated=bool(result.get("truncated")),
        )

    def repair_history(
        self,
        identity: SessionIdentity,
        *,
        from_sequence: int,
        timeout: float | None = None,
        max_pages: int = 200,
    ) -> int:
        """从 `from_sequence` 起把 durable 补齐到当前高水位；返回补到哪。"""
        projection = self.projection(identity)
        page_from = int(from_sequence)
        pages = 0
        while pages < max_pages:
            pages += 1
            fetched = self.fetch(identity, page_from, timeout=timeout)
            self._seed_history_coordinate(projection, fetched.history_coordinate)
            for event in fetched.events:
                for notice in projection.apply_durable(event):
                    self._publish(notice)
            if fetched.exhausted or not fetched.events:
                break
            page_from = fetched.next_sequence
            if page_from > fetched.high_watermark:
                break
        return projection.applied_sequence

    def repair_gaps(self, identity: SessionIdentity, *, max_pages: int = 50) -> int:
        """把 durable 洞里缺的段补上（洞是读线程标记的，补洞在这里做）。"""
        projection = self.projection(identity)
        pages = 0
        while projection.pending_gap and pages < max_pages:
            pages += 1
            start = projection.applied_sequence + 1
            fetched = self.fetch(identity, start)
            self._seed_history_coordinate(projection, fetched.history_coordinate)
            if not fetched.events:
                break
            for event in fetched.events:
                for notice in projection.apply_durable(event):
                    self._publish(notice)
        return projection.applied_sequence

    def submit(
        self, submission: Submission, *, timeout: float | None = None, schedule_owner: Any = None,
    ) -> SubmitResult:
        self._require_profile(submission.identity)
        projection = self.projection(submission.identity)
        scope = projection.submission_scope()
        if schedule_owner is not None:
            channel = self._schedule_host
            with self._consumer_lock:
                if channel is None or self._consumer_owner is not schedule_owner:
                    raise HarnessClientError("schedule routing requires the current consumer")

        params = submission.to_wire_params(instance_id=self.instance_id, instance_epoch=self.instance_epoch)
        # No digest work on the reader thread. Before any history cut there is
        # no receipt-based admission; durable events retain their normal role.
        expected_digest = (submission.payload_digest or payload_digest(params['submission']['payload'])
                           if scope[0][1] >= 0 else None)

        def on_result(result: Any) -> None:
            if not isinstance(result, Mapping) or result.get('kind') != 'submit':
                return
            receipt = result.get('receipt')
            if isinstance(receipt, Mapping):
                claim_scope = None
                if ('duplicateOf' in result and result['duplicateOf'] is None and expected_digest
                        and _receipt_matches_submission(receipt, expected_digest)):
                    claim_scope = scope
                for notice in projection.note_receipt(submission.submission_id, dict(receipt), scope=claim_scope):
                    self._publish(notice)
            if schedule_owner is not None:
                with self._consumer_lock:
                    if self._consumer_owner is schedule_owner:
                        channel.note_submit(result, submission.identity, schedule_owner)
        attempted = False

        def mark_write():
            nonlocal attempted
            attempted = True

        try:
            result = self._request('session.submit', params, timeout, on_result=on_result,
                                   before_write=mark_write)
        except SubmitNotSent:
            raise
        except Exception as exc:  # noqa: BLE001 - classify by whether transport.write was entered
            if attempted:
                raise
            raise _not_sent_error(exc) from exc
        if not isinstance(result, Mapping) or result.get("kind") != "submit":
            raise HarnessProtocolError("session.submit did not answer with kind=submit")
        receipt = result.get("receipt")
        if not isinstance(receipt, Mapping):
            raise HarnessProtocolError("session.submit did not return a receipt object")
        return SubmitResult(
            receipt=dict(receipt),
            duplicate_of=result.get("duplicateOf"),
            submission_id=submission.submission_id,
        )

    def set_schedule_host_handler(self, handler: Callable[[ScheduleHostRequest], None] | None) -> None:
        """Set one transport callback; it must only enqueue or signal, never run the operation."""
        if self._schedule_host is None:
            raise HarnessClientError("scheduleHost.v1 was not requested at hello")
        self._schedule_host.set_handler(handler)

    def revoke_schedule_owner(self, owner: Any) -> None:
        if self._schedule_host is not None:
            self._schedule_host.revoke(owner=owner)

    def schedule_host_is_current(self, request: ScheduleHostRequest) -> bool:
        return (not self._schedule_stop.is_set() and self.failure is None and self._schedule_host is not None
                and self._schedule_host.current(request))

    def respond_schedule_host(self, request: ScheduleHostRequest, receipt: Mapping[str, Any]) -> bool:
        """Send one receipt on a caller-owned worker. Never retry after an uncertain delivery."""
        if threading.current_thread() is self._reader:
            raise HarnessClientError("schedule host replies must leave the reader thread")
        channel = self._schedule_host
        if channel is None or not channel.consume(request):
            return False
        result = self._request(SCHEDULE_RESPONSE, {"identity": request.identity.to_wire(
            instance_id=self.instance_id, instance_epoch=self.instance_epoch, turn_id=request.turn_id,
            operation_id=request.operation_id, request_id=request.request_id,
        ), "receipt": dict(receipt)}, schedule_deadline=self._reply_deadline(request))
        return isinstance(result, Mapping) and result.get("kind") == "scheduleHost" and result.get("accepted") is True

    def _reply_deadline(self, request: ScheduleHostRequest) -> float:
        """H 端有效期 → 本次单调截止：与本地 RPC 预算取较早的那一个。

        有效期是 H 的依据（它过期就拒收），本地预算只是我们的耐心上限。两张表各自
        管自己那一半，回包只认这一个时刻：等写锁、写前、等 ACK 都按它算。
        """
        remaining = (request.deadline - datetime.now(timezone.utc)).total_seconds()
        return time.monotonic() + min(remaining, self.request_timeout)

    def steer(self, submission: Submission, *, turn_id: str = "",
              timeout: float | None = None) -> SubmitResult:
        """转向 = `session.submit` 带 `payload.intentKind="steering"`（不是新方法）。

        `turn_id` 是**这条插话要投给哪个回合**（线上 `payload.turnId`）。引擎只把它交给
        那一个仍在跑的回合；回合已经结束、或这一拍不是它了，引擎回 `-32042 not_attached`
        并留下一条 `undelivered` 的转向回执，既不会另起回合，也不会投给分支上后来的
        那一轮。老调用方不传时线缆形状与修前逐字相同（那次提交按普通新提交处理——产品
        路径必须传，见 `harness_session.HarnessTurn.steer`）。
        """
        payload = dict(submission.payload)
        payload["intentKind"] = "steering"
        target = str(turn_id or "").strip()
        if target:
            payload["turnId"] = target
        return self.submit(submission.with_payload(payload), timeout=timeout)

    def cancel(
        self,
        identity: SessionIdentity,
        *,
        reason: str = "user_stop",
        turn_id: str = "",
        timeout: float | None = None,
    ) -> CancelResult:
        """停止：带 `turn_id` 时只停**那一个**回合（不带就是"这个分支上正在跑的"）。

        带 turnId 是老语义的严格加强：服务端（`pet-rpc` 的 `handle_cancel`）会核对它，
        命名的是已经结束的回合时回 `-32042 not_attached` 而不是把"停旧回合"投给刚起来
        的新回合。老调用方不传 turnId 时线缆形状与修前逐字相同。
        """
        wire = self._identity_wire(
            identity, **({"turn_id": str(turn_id)} if str(turn_id or "").strip() else {})
        )
        result = self._request(
            "turn.cancel", {"identity": wire, "reason": reason}, timeout
        ) or {}
        if result.get("kind") != "cancel":
            raise HarnessProtocolError("turn.cancel did not answer with kind=cancel")
        if self._schedule_host is not None and result.get("cancelRequested") and result.get("turnId"):
            self._schedule_host.revoke(identity=identity, turn=result["turnId"])
        return CancelResult(
            turn_id=str(result.get("turnId") or ""),
            cancel_requested=bool(result.get("cancelRequested")),
            ack_sequence=int(result.get("ackSequence") or 0),
            quiescent=bool(result.get("quiescent")),
        )

    def recall(
        self,
        identity: SessionIdentity,
        *,
        anchor_event_id: str,
        turn_id: str,
        timeout: float | None = None,
    ) -> RecallReport:
        """撤回一条用户消息（`turn.recall`）：服务端自己停 + 等真实静止 + 追加分支切换。

        三步全在服务端（R1B 契约），客户端**不**自己拼 `turn.cancel` + 分支切换：拼得出来
        的客户端就能在一条执行还没死的分支上 fork。身份必须带 `turnId`（锚点属于哪一回合），
        `anchorEventId` 必须是那条 `user_intent`——两者缺一个服务端就拒，这里不预判。

        拒答（`not_quiescent` / `anchor_unrecoverable`）是**结果不是异常**：照常返回一个
        `RecallReport`，由调用方如实转述（"没有成功"不等于"调用失败"）。
        """
        anchor = str(anchor_event_id or "").strip()
        turn = str(turn_id or "").strip()
        if not anchor or not turn:
            raise HarnessProtocolError(
                "turn.recall needs both the anchor record and the turn it belongs to")
        params = {
            "identity": self._identity_wire(identity, turn_id=turn),
            "anchorEventId": anchor,
        }
        result = self._request("turn.recall", params, timeout) or {}
        if result.get("kind") != "recall":
            raise HarnessProtocolError("turn.recall did not answer with kind=recall")
        quiescence = result.get("quiescence")
        quiescence = quiescence if isinstance(quiescence, Mapping) else {}
        anchor_fact = result.get("anchor")
        refusal = result.get("refusal")
        cut = result.get("forkedAtSequence")
        return RecallReport(
            status=str(result.get("status") or ""),
            turn_id=str(result.get("turnId") or ""),
            cancel_requested=bool(quiescence.get("cancelRequested")),
            execution_quiescent=bool(quiescence.get("executionQuiescent")),
            waited_ms=int(quiescence.get("waitedMs") or 0),
            branch_id=str(result.get("branchId") or ""),
            parent_branch_id=str(result.get("parentBranchId") or ""),
            from_turn_id=str(result.get("fromTurnId") or ""),
            forked_at_sequence=int(cut) if isinstance(cut, int) else None,
            anchor=dict(anchor_fact) if isinstance(anchor_fact, Mapping) else None,
            refusal=dict(refusal) if isinstance(refusal, Mapping) else None,
        )

    def read_rewind(self, identity: SessionIdentity, turn_id: str) -> dict:
        """Read the execution-side file versions without copying files in the UI."""
        result = self.call("rewind.read", {
            "identity": self._identity_wire(identity), "turnId": turn_id,
        })
        if (not isinstance(result, dict) or result.get("kind") != "rewindRead"
                or result.get("owner") != "rust" or result.get("turnId") != turn_id
                or not isinstance(result.get("entries"), list)
                or not isinstance(result.get("revision"), str)):
            raise HarnessProtocolError("rewind.read returned an invalid reply")
        return result

    def restore_rewind(
        self, identity: SessionIdentity, turn_id: str, *, revision: str,
        mutation_id: str, paths: tuple[str, ...] | None = None,
    ) -> dict:
        """Admit a restore turn; the acknowledgement does not imply any file was restored."""
        params = {"identity": self._identity_wire(identity), "sourceTurnId": turn_id,
                  "expectedRevision": revision, "mutationId": mutation_id}
        if paths is not None:
            params["paths"] = list(paths)
        result = self.call("rewind.restore", params)
        if (not isinstance(result, dict) or result.get("kind") != "rewindRestore"
                or not isinstance(result.get("turnId"), str) or not result["turnId"]
                or not isinstance(result.get("duplicate"), bool)):
            raise HarnessProtocolError("rewind.restore returned an invalid acknowledgement")
        return result

    def cancel_child(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        turn_id: str = "",
        reason: str = "user_stop_child",
        timeout: float | None = None,
    ) -> "TaskCancelResult":
        """**单独**停一个 child（`task.cancel`），不动回合。

        `turn_id` 是**父回合**：服务端拿它（连同 `sessionId`）与 spawn 时记下的所有权
        比对，跨回合一律 `-32042 not_attached`（`data.reason="not_your_child"`）。
        "已经收口了"与"没有这个 id"不是错误，是答案：`accepted=False` + 一个原因码
        （`already_settled` / `unknown_task`），所以这里不把非 2xx 当业务拒绝。

        默认超时比 `turn.cancel` 宽松：服务端会**有界排空**（20 s）并如实回报
        `drained`。读超时是"不知道停没停"，它不是"停住了"。
        """
        key = str(task_id or "").strip()
        if not key:
            raise HarnessProtocolError("task.cancel needs a taskId")
        parent = str(turn_id or "").strip()
        if not parent:
            raise HarnessProtocolError(
                "task.cancel needs the parent turn: a stop that names no turn cannot be "
                "ownership-checked")
        wire = self._identity_wire(identity, turn_id=parent)
        result = self._request(
            "task.cancel",
            {"identity": wire, "taskId": key, "reason": reason},
            CHILD_TASK_TIMEOUT if timeout is None else timeout,
        ) or {}
        if result.get("kind") != "taskCancel":
            raise HarnessProtocolError("task.cancel did not answer with kind=taskCancel")
        return TaskCancelResult.from_wire(result)

    def resume_child(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        prompt: str,
        turn_id: str = "",
        timeout: float | None = None,
    ) -> "TaskResumeResult":
        """继续**同一条** child（`task.resume`）：同一个会话/分支，`prompt` 是这一轮的新指令。

        为什么必须有 `prompt`：续一条没有新事的 child 就是把同一份活再跑一遍——服务端拿
        "非空指令"当"这次真的多了一件事"的凭据（`-32602 data.reason=prompt_missing`），
        所以这里也在发出之前就拒（少一个来回，也多一条能读的错）。

        **不吞错误**：续不上（还在跑 / 结果未知 / 没有完整执行快照 / 引擎重启过 / 名额满）
        一律是 `-32602 data.reason=not_resumable` 的 `HarnessRpcError`，原信封上抛；
        所有权不属于当前回合是 `-32042 data.reason=not_your_child`。调用方据此上屏原因，
        不许把"被拒"读成"已续"。

        `turn_id` 是**父回合**（必填）：服务端拿它（连同 sessionId）核对所有权，并且续跑
        要占那个回合还开着的名额与预算池。
        """
        key = str(task_id or "").strip()
        if not key:
            raise HarnessProtocolError("task.resume needs a taskId")
        parent = str(turn_id or "").strip()
        if not parent:
            raise HarnessProtocolError(
                "task.resume needs the parent turn: a resume that names no turn cannot be "
                "ownership-checked")
        instruction = str(prompt or "").strip()
        if not instruction:
            raise HarnessProtocolError(
                "task.resume needs a non-empty prompt: it is what the child should do next")
        wire = self._identity_wire(identity, turn_id=parent)
        result = self._request(
            "task.resume",
            {"identity": wire, "taskId": key, "prompt": instruction},
            CHILD_TASK_TIMEOUT if timeout is None else timeout,
        ) or {}
        if result.get("kind") != "taskResume":
            raise HarnessProtocolError("task.resume did not answer with kind=taskResume")
        return TaskResumeResult.from_wire(result)

    def read_child(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        turn_id: str = "",
        timeout: float | None = None,
    ) -> "ChildTaskView":
        """读一个 child 的事实，**包括它自己的工具行**（`task.read`）。

        为什么不去读父回合那条 `task.read` 工具的结果体：那是模型视角的"摘要 + 引用"，
        而且只在模型恰好读过的时候才存在。展开一行要能立刻看到"这个 child 做了什么"，
        所以它有一条只读出口。`turnId` 同样必填（所有权核对）。
        """
        key = str(task_id or "").strip()
        if not key:
            raise HarnessProtocolError("task.read needs a taskId")
        parent = str(turn_id or "").strip()
        if not parent:
            raise HarnessProtocolError(
                "task.read needs the parent turn: a read that names no turn cannot be "
                "ownership-checked")
        wire = self._identity_wire(identity, turn_id=parent)
        result = self._request(
            "task.read",
            {"identity": wire, "taskId": key},
            CHILD_TASK_TIMEOUT if timeout is None else timeout,
        ) or {}
        if result.get("kind") != "taskRead":
            raise HarnessProtocolError("task.read did not answer with kind=taskRead")
        return ChildTaskView.from_wire(result)

    def list_tasks(
        self,
        identity: SessionIdentity,
        *,
        turn_id: str = "",
        timeout: float | None = None,
    ) -> "TaskList":
        """一个父回合的全部 child（`task.list`）。**只读**，一条请求返回整棵树。

        `turn_id` 是**父回合**，必填：服务端拿它（连同 sessionId + branchId）核对所有权，
        跨会话一律 `-32042`（`data.reason="not_your_child"`）。这里不做第二套判定，也不
        把"读不到"翻译成"没有子任务"——两者在界面上是不同的事。
        """
        parent = str(turn_id or "").strip()
        if not parent:
            raise HarnessProtocolError(
                "task.list needs the parent turn: a list that names no turn cannot be "
                "ownership-checked")
        wire = self._identity_wire(identity, turn_id=parent)
        result = self._request(
            "task.list",
            {"identity": wire},
            CHILD_TASK_TIMEOUT if timeout is None else timeout,
        ) or {}
        if result.get("kind") != "taskList":
            raise HarnessProtocolError("task.list did not answer with kind=taskList")
        return TaskList.from_wire(result)

    def background_list(
        self,
        identity: SessionIdentity,
        *,
        timeout: float | None = None,
    ) -> "BackgroundList":
        """这一会话启动的后台服务（`background.list`）。

        **不带 turnId**：这是回答"页面"的视图，不是回答某一轮的。正因为如此，回合结束后
        被用户保留的服务仍然读得到——`quiescent` 说的是"这个会话没有东西在跑"，
        与"这一轮结束了"是两件事。
        """
        result = self._request(
            "background.list",
            {"identity": self._identity_wire(identity)},
            BACKGROUND_TIMEOUT if timeout is None else timeout,
        ) or {}
        if result.get("kind") != "backgroundList":
            raise HarnessProtocolError("background.list did not answer with kind=backgroundList")
        return BackgroundList.from_wire(result)

    def background_read(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        timeout: float | None = None,
    ) -> "BackgroundService":
        """读一个后台服务此刻的样子，含两条流的**有界预览**与有序日志块。"""
        key = str(task_id or "").strip()
        if not key:
            raise HarnessProtocolError("background.read needs a taskId")
        result = self._request(
            "background.read",
            {"identity": self._identity_wire(identity), "taskId": key},
            BACKGROUND_TIMEOUT if timeout is None else timeout,
        ) or {}
        if result.get("kind") != "backgroundService":
            raise HarnessProtocolError(
                "background.read did not answer with kind=backgroundService")
        service = result.get("service")
        if not isinstance(service, Mapping):
            raise HarnessProtocolError("background.read answered without `service`")
        return BackgroundService.from_wire(service)

    def background_retain(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        expected_revision: int | None = None,
        timeout: float | None = None,
    ) -> "BackgroundControl":
        """把归属从**回合**提到**会话**（`background.retain`）：回合结束/取消都不再杀它。

        这是**用户**的动作：模型的 `keepAlive:"request"` 只是请求给用户这个选项，它自己
        永远不能保留（服务端的 `granted` 恒为 false 就是这个保证）。`expected_revision`
        传你读到的那一版；传旧了会被拒（`data.reason=revision_conflict`）而不是硬写。
        """
        return self._background_control("background.retain", identity, task_id,
                                        expected_revision, timeout)

    def background_stop(
        self,
        identity: SessionIdentity,
        task_id: str,
        *,
        expected_revision: int | None = None,
        timeout: float | None = None,
    ) -> "BackgroundControl":
        """停掉这一个后台服务（`background.stop`）——**不是**停回合。"""
        return self._background_control("background.stop", identity, task_id,
                                        expected_revision, timeout)

    def _background_control(
        self,
        method: str,
        identity: SessionIdentity,
        task_id: str,
        expected_revision: int | None,
        timeout: float | None,
    ) -> "BackgroundControl":
        key = str(task_id or "").strip()
        if not key:
            raise HarnessProtocolError(f"{method} needs a taskId")
        params: dict[str, Any] = {"identity": self._identity_wire(identity), "taskId": key}
        if expected_revision is not None:
            params["expectedRevision"] = int(expected_revision)
        result = self._request(
            method, params, BACKGROUND_TIMEOUT if timeout is None else timeout
        ) or {}
        expected_kind = "backgroundRetain" if method.endswith("retain") else "backgroundStop"
        if result.get("kind") != expected_kind:
            raise HarnessProtocolError(f"{method} did not answer with kind={expected_kind}")
        return BackgroundControl.from_wire(result)

    def cancel_resolution(
        self,
        identity: SessionIdentity,
        turn_id: str = "",
        from_sequence: int = 1,
        limit_events: int = 200,
        max_pages: int = 16,
        timeout: float | None = None,
    ) -> dict | None:
        """读一个回合的取消裁决记录（`cancel_resolution` 事件，D4.5-A6）。

        返回的形状与持久记录逐字一致：`{"turnId", "eventId", "sequence", "record"}`，
        其中 `record` 就是 durable 事件里的 19 字段对象（不是摘要、不是二次投影）。
        `turn_id` 必须给：会话身份里没有回合维度，"不知道问哪个回合"不是"这个回合
        没被取消"，所以缺 turnId 直接抛错。

        `None` 只有一种含义：**读完了、这个回合确实没有被取消**。以下情况一律抛错，
        因为它们都不能被读成"没问题"：读取失败（RPC 错误原样抛出）、记录缺字段
        （`HarnessProtocolError`）、以及在有界页数内没读到高水位（无法判断是否存在）。
        """
        key = str(turn_id or "").strip()
        if not key:
            raise HarnessProtocolError(
                "cancel_resolution needs the turn it is about; a missing turn id is not "
                "an answer"
            )
        cursor = int(from_sequence)
        deadline_pages = max(1, int(max_pages))
        high_watermark = 0
        for _ in range(deadline_pages):
            params = {
                "identity": self._identity_wire(identity),
                "fromSequence": cursor,
                "limitEvents": int(limit_events),
                "instance": {
                    "instanceId": self.instance_id,
                    "instanceEpoch": self.instance_epoch,
                },
            }
            result = self._request("event.fetch", params, timeout) or {}
            raw_events = result.get("events") or ()
            for raw in raw_events:
                envelope = raw.get("envelope") if isinstance(raw, Mapping) else None
                if not isinstance(envelope, Mapping):
                    continue
                if str(envelope.get("category") or "") != CANCEL_RESOLUTION_CATEGORY:
                    continue
                event_identity = envelope.get("identity") or {}
                if not isinstance(event_identity, Mapping):
                    continue
                if str(event_identity.get("turnId") or "") != key:
                    continue
                payload = envelope.get("payload") or {}
                if not isinstance(payload, Mapping):
                    raise HarnessProtocolError(
                        "the cancel resolution payload is not an object"
                    )
                missing = [
                    name for name in CANCEL_RESOLUTION_FIELDS if name not in payload
                ]
                if missing:
                    raise HarnessProtocolError(
                        "the cancel resolution is incomplete: missing "
                        + ", ".join(missing)
                    )
                return {
                    "turnId": key,
                    "eventId": str(envelope.get("eventId") or ""),
                    "sequence": int(
                        raw.get("sequence") or envelope.get("sequence") or 0
                    ),
                    "record": dict(payload),
                }
            high_watermark = int(result.get("highWatermark") or high_watermark)
            if bool(result.get("exhausted")):
                # A complete read that did not contain the record: this turn was not
                # cancelled. Any other reading of an empty result would be a guess.
                return None
            next_cursor = int(result.get("nextSequence") or cursor)
            if next_cursor <= cursor:
                raise HarnessProtocolError(
                    "event.fetch made no progress while looking for the cancel "
                    "resolution; whether it exists is unknown"
                )
            cursor = next_cursor
        raise HarnessProtocolError(
            f"the cancel resolution for {key!r} was not reachable in {deadline_pages} "
            f"bounded pages (high watermark {high_watermark}); absence is unknown"
        )

    def respond_approval(
        self,
        request: ApprovalRequest | str,
        decision: str,
        *,
        identity: SessionIdentity | None = None,
        approval_revision: int | None = None,
        target_digest: str | None = None,
        timeout: float | None = None,
    ) -> ApprovalResult:
        if decision not in ("allow", "deny"):
            raise ValueError("decision must be allow or deny")
        scope: dict[str, Any] = {}
        if isinstance(request, ApprovalRequest):
            request_id = request.request_id
            identity = request.identity.session()
            route_identity = request.route_identity.session()
            # 应答要报出**这一条审批**的作用域：服务端按 session+branch+turn+operation
            # 核对（D4.5-A2），只报 requestId 不足以证明"答复的是这一条"。
            if request.identity.turn_id:
                scope["turn_id"] = request.identity.turn_id
            if request.operation_id:
                scope["operation_id"] = request.operation_id
            if approval_revision is None:
                approval_revision = request.approval_revision
            if target_digest is None:
                target_digest = request.target_digest
        else:
            request_id = str(request)
            route_identity = identity
        if identity is None:
            raise ValueError("identity is required when the approval is passed by id")
        if approval_revision is None or target_digest is None:
            raise ValueError("approval_revision and target_digest are required")
        params = {
            "identity": self._identity_wire(identity, request_id=request_id, **scope),
            "requestId": request_id,
            "decision": decision,
            "approvalRevision": int(approval_revision),
            "targetDigest": target_digest,
        }
        # 不传 timeout 时用默认 RPC 预算：它覆盖 120 s 用户决策 TTL + 协议余量，
        # 避免服务端还在等这张卡时客户端先判死。
        result = self._request("approval.respond", params, timeout) or {}
        self.projection(route_identity).resolve_approval(request_id)
        return ApprovalResult(
            request_id=request_id,
            resolved=bool(result.get("resolved")),
            late=bool(result.get("late")),
            turn_ended=bool(result.get("turnEnded")),
            audit_only=bool(result.get("auditOnly")),
        )

    def respond_question(
        self,
        question: QuestionRequest | Mapping[str, Any],
        answer: str | None = None,
        *,
        timeout: float | None = None,
    ) -> QuestionResult:
        """回答一条 `question.request`（`question.respond`：全身份 + 版本 + 原话）。

        线缆形状以 `crates/pet-rpc/src/server.rs::handle_question_respond` 为准：`identity`
        + `questionId` + `questionRevision` + `answer`，方法名在
        `contracts/ipc.schema.json` 的 `methodName` 目录里（`question.respond`）。
        两种入参对应**同一条**形状：

        * `QuestionRequest` + `answer`：身份取那一问自己的线上那份（服务端按
          session/branch/turn/operation/request 五维核对，`questionId` 单独不足以授权）；
        * 已经拼好的 wire 参数（`QuestionPrompt.respond_params` 产出的就是这一份）：
          逐键取契约里那四个再送出去——卡与客户端各拼一份身份字符串迟早会分叉。

        错误分类沿用既有的 `HarnessRpcError`：`-32043 approval_already_resolved` 是这一问
        已经不 pending（答过、回合已结束、或答案晚于超时），`-32002 protocol_violation` 是
        `questionRevision` 落后（`data.currentRevision` 说现在那一版），`-32042 not_attached`
        是作用域不符。被拒就是被拒：这里不把回执改写成"答过了"。
        """
        if isinstance(question, Mapping):
            params = {
                "identity": dict(question.get("identity") or {}),
                "questionId": str(question.get("questionId") or ""),
                "questionRevision": int(question.get("questionRevision") or 0),
                "answer": str(question.get("answer") or ""),
            }
        else:
            if answer is None:
                raise ValueError(
                    "answer is required when the question is passed as an object"
                )
            identity = dict(question.identity)
            if question.request_id:
                # 线上 `question.request` 的 `identity` 里**没有** `requestId`（它在同一帧的
                # 兄弟字段 `params.requestId` 上），而服务端要求 `identity.requestId` 逐项
                # 等于这一问的 requestId（`server.rs::question_scope_fault`）：少这一维就是
                # `-32042 not_attached`，用户会以为答完了而回合还在等。
                identity["requestId"] = question.request_id
            params = {
                "identity": identity,
                "questionId": question.question_id,
                "questionRevision": int(question.question_revision),
                "answer": str(answer),
            }
        if not params["questionId"]:
            raise ValueError("questionId is required")
        if params["questionRevision"] < 1:
            raise ValueError(
                "questionRevision is required: it says which card this answer belongs to"
            )
        # 与审批同一份默认预算：覆盖提问 TTL（未答走默认答案）+ 协议余量。
        result = self._request("question.respond", params, timeout) or {}
        revision = result.get("questionRevision")
        return QuestionResult(
            question_id=str(result.get("questionId") or params["questionId"]),
            question_revision=int(
                params["questionRevision"] if revision is None else revision
            ),
            resolved=bool(result.get("resolved")),
            late=bool(result.get("late")),
            answered_at=str(result.get("answeredAt") or ""),
        )

    def reconcile_operation(
        self,
        identity: SessionIdentity,
        *,
        turn_id: str,
        operation_id: str,
        resolved_state: str,
        note: str = "",
        evidence_ref: str = "",
        timeout: float | None = None,
    ) -> dict:
        """人工核对一件结果未知的 operation（`operation.reconcile`，D4.5-A1）。

        **唯一**的人工关闭入口。身份必须同时给出 `sessionId`/`branchId`/`turnId`/
        `operationId`：`turn_id` 与 `operation_id` 缺一个就抛错——"不知道核对哪一件"
        不是"这件没问题"，服务端也会按 `-32042 not_attached` 拒绝。

        `resolved_state` 只接受 `committed` / `not_executed` / `unknown`，含义是
        **用户说的外部状态**，不是产品验证过的结果：这次调用不会把 `outcome_unknown`
        改写成成功，也不会重放原 operation。`note` 与 `evidence_ref` 至少要有一个
        （"你核对到了什么"必须留下），否则服务端回 `-32602`。

        返回记录本身（`{turnId, operationId, resolvedState, attestation, eventId,
        sequence, alreadyRecorded, remainingUnknown, unfrozen, claimReleased}`），
        与 durable 事件逐字段一致；读不到/形状不对一律抛 `HarnessRpcError` 或
        `HarnessProtocolError`，不返回"看起来没问题"的空结果。
        """
        key = str(turn_id or "").strip()
        operation = str(operation_id or "").strip()
        if not key:
            raise HarnessProtocolError(
                "operation.reconcile needs the turn the operation belongs to"
            )
        if not operation:
            raise HarnessProtocolError(
                "operation.reconcile needs the operation it closes"
            )
        state = str(resolved_state or "").strip()
        if state not in ("committed", "not_executed", "unknown"):
            raise ValueError("resolved_state must be committed, not_executed or unknown")
        text = str(note or "").strip()
        evidence = str(evidence_ref or "").strip()
        if not text and not evidence:
            raise ValueError(
                "a manual reconcile must say what was checked (note or evidence_ref)"
            )
        params = {
            "identity": self._identity_wire(
                identity, turn_id=key, operation_id=operation
            ),
            "resolvedState": state,
            # 机器不能替人作证：这两个字段是方法的常量，不是调用方的选择。
            "reconcileOwner": "user",
            "attestation": "user_attested",
        }
        if text:
            params["note"] = text
        if evidence:
            params["evidenceRef"] = evidence
        result = self._request("operation.reconcile", params, timeout) or {}
        if result.get("kind") != "reconcile":
            raise HarnessProtocolError(
                "operation.reconcile did not answer with kind=reconcile"
            )
        for name in ("turnId", "operationId", "resolvedState", "attestation", "eventId"):
            if not str(result.get(name) or "").strip():
                raise HarnessProtocolError(
                    f"the reconcile record is incomplete: {name} is missing"
                )
        if str(result.get("operationId")) != operation or str(result.get("turnId")) != key:
            raise HarnessProtocolError(
                "the reconcile record names another operation/turn than the one asked for"
            )
        return dict(result)

    # ------------------------------------------------------------ 历史 API（ipc/1 R2）
    def list_sessions(self, *, backend_id: str | None = None, cursor: str | None = None,
                      limit: int | None = DEFAULT_PAGE_LIMIT,
                      timeout: float | None = None) -> SessionListPage:
        """`session.list` 一页（**发现历史**的唯一入口，作用域是 profile+backend）。"""
        backend = str(backend_id or self.backend_id or BACKEND_DEFAULT)
        params: dict[str, Any] = {
            "scope": {"profileId": self.profile_id or "profile:local", "backendId": backend}
        }
        if cursor:
            params["cursor"] = str(cursor)
        if limit is not None:
            if int(limit) < 1:
                raise ValueError("limit must be positive")
            params["limit"] = int(limit)
        result = self._request("session.list", params, timeout)
        return parse_session_list(
            result,
            expect_scope={"profileId": params["scope"]["profileId"]},
            limit=None if limit is None else int(limit),
        )

    def list_all_sessions(self, *, backend_id: str | None = None,
                          page_limit: int = DEFAULT_PAGE_LIMIT, max_pages: int | None = 200,
                          timeout: float | None = None, cancel=None) -> tuple[SessionSummary, ...]:
        """翻页把会话清单读完（游标不许打转、同一条不许出现两次）。"""
        seen: dict[tuple[str, str], SessionSummary] = {}
        cursors: set[str] = set()
        cursor: str | None = None
        pages = 0
        while True:
            pages += 1
            if cancel is not None and cancel.is_set():
                raise InterruptedError("session discovery cancelled")
            if max_pages is not None and pages > int(max_pages):
                raise HarnessProtocolError(
                    f"session.list did not finish in {max_pages} pages")
            page = self.list_sessions(backend_id=backend_id, cursor=cursor,
                                      limit=page_limit, timeout=timeout)
            for row in page.sessions:
                if row.key in seen:
                    raise HarnessProtocolError(
                        f"session.list returned {row.key} twice across pages")
                seen[row.key] = row
            if not page.has_more:
                return tuple(seen.values())
            next_cursor = page.next_cursor
            if not next_cursor:
                raise HarnessProtocolError("session.list hasMore without nextCursor")
            if next_cursor in cursors:
                raise HarnessProtocolError(
                    f"session.list cursor repeated ({next_cursor!r}) — refusing to loop")
            cursors.add(next_cursor)
            cursor = next_cursor

    def read_blob(self, digest: str, *, offset: int = 0,
                  max_bytes: int = DEFAULT_MAX_BYTES,
                  encoding: str = ENCODING_UTF8,
                  timeout: float | None = None) -> BlobChunk:
        """`blob.read` 一页（偏移/长度/完成标志/hash 全部由解析层校验）。"""
        if not str(digest or "").startswith("sha256:"):
            raise ValueError("digest must look like sha256:<64 hex>")
        if encoding not in (ENCODING_UTF8, ENCODING_BASE64):
            raise ValueError("encoding must be utf8 or base64")
        if int(max_bytes) < 1:
            raise ValueError("maxBytes must be positive")
        params = {
            "scope": {"profileId": self.profile_id or "profile:local"},
            "digest": str(digest),
            "offset": int(offset),
            "maxBytes": int(max_bytes),
            "encoding": encoding,
        }
        result = self._request("blob.read", params, timeout)
        return parse_blob(result, expect_digest=str(digest), expect_offset=int(offset),
                          max_bytes=int(max_bytes))

    def read_blob_text(self, digest: str, *, max_bytes: int = DEFAULT_MAX_BYTES,
                       max_pages: int = MAX_PAGES,
                       timeout: float | None = None) -> str:
        """把一份文本 blob 分页读完（末页必须 `complete`，总长必须等于 `totalBytes`）。"""
        return self._read_blob(digest, max_bytes=max_bytes, max_pages=max_pages,
                               timeout=timeout).decode("utf-8", "replace")

    def read_blob_bytes(self, digest: str, *, max_bytes: int = DEFAULT_MAX_BYTES,
                        max_pages: int = MAX_PAGES,
                        timeout: float | None = None) -> bytes:
        """二进制读回（`encoding="base64"`，逐页解码后拼接）。"""
        return self._read_blob(digest, max_bytes=max_bytes, max_pages=max_pages,
                               timeout=timeout, encoding=ENCODING_BASE64)

    def _read_blob(self, digest: str, *, max_bytes: int, max_pages: int,
                   timeout: float | None, encoding: str = ENCODING_UTF8) -> bytes:
        parts: list[bytes] = []
        offset = 0
        total = None
        pages = 0
        while True:
            pages += 1
            if pages > int(max_pages):
                raise HarnessProtocolError(
                    f"blob.read for {digest} did not finish in {max_pages} pages")
            chunk = self.read_blob(digest, offset=offset, max_bytes=max_bytes,
                                   encoding=encoding, timeout=timeout)
            if total is None:
                total = chunk.total_bytes
            elif chunk.total_bytes != total:
                raise HarnessProtocolError(
                    f"blob.read changed totalBytes ({total} -> {chunk.total_bytes})")
            parts.append(chunk.raw_bytes)
            if chunk.complete:
                break
            offset = int(chunk.next_offset)
            if offset >= chunk.total_bytes:
                # 服务端说"还没完"却把游标推到末尾：不再请求，交给长度校验去判。
                break
        data = b"".join(parts)
        if total is not None and len(data) != int(total):
            raise HarnessProtocolError(
                f"blob.read assembled {len(data)} bytes, totalBytes says {total}")
        return data

    def ping(self, nonce: str = "ping", *, timeout: float | None = None) -> dict:
        """一次 `ping`。`timeout` 是**可选的有界等待**（不传 = 连接自己的请求超时）。

        谁需要它：关窗保留的那条连接在重开面板时要做一次**有界**探活
        （`harness_sessions.take`）——面板线程上不能按默认那 30 秒等一个可能已经不
        存在的服务端。心跳（`_heartbeat_loop`）自己带超时，不走这个参数。
        """
        return dict(self._request("ping", {"nonce": nonce}, timeout=timeout) or {})

    def diagnostics(self) -> dict:
        return dict(self._request("diagnostics.query", {}) or {})

    def compact_session(
        self,
        session_id: str,
        branch_id: str | None = None,
        *,
        timeout: float | None = None,
    ) -> SessionCompactResult:
        """`session.compact`：手动压缩当前明确会话/分支，不创建普通 turn、不排队。

        参数 `{sessionId, branchId?}`（两个都必须是 namespaced id）；省略 `branchId`
        时由服务端在唯一分支解析（多分支回 `branch_required`）。结构化结果含
        `completed` / `alreadyRunning` / `empty` / `cancelled`；主回合运行或分支被占
        时服务端回 `-32002`，由调用方按忙/占用处理。畸形响应抛
        `HarnessProtocolError`，非法 id 在本地拒绝。
        """
        if not is_namespaced_id(session_id):
            raise ValueError(f"sessionId must be a namespaced id: {session_id!r}")
        branch: str | None = None
        if branch_id is not None:
            branch = str(branch_id).strip()
            if not is_namespaced_id(branch):
                raise ValueError(f"branchId must be a namespaced id: {branch_id!r}")
        params: dict[str, Any] = {"sessionId": session_id}
        if branch is not None:
            params["branchId"] = branch
        result = self._request("session.compact", params, timeout=timeout)
        return SessionCompactResult.from_wire(result)

    compact = compact_session

    def side_question(
        self,
        session_id: str,
        question: str,
        *,
        branch_id: str | None = None,
        side_question_id: str | None = None,
        resume: bool = False,
        timeout: float | None = None,
    ) -> SideQuestionResult:
        """`session.sideConversation`：开始或续用独立只读副会话。

        线缆形状见 `contracts/ipc.schema.json#sideQuestionParams/sideQuestionResult`：
        请求 `{sessionId, branchId?, sideQuestionId?, question, resume?}`，响应是带
        `kind="sideQuestion"` 的结构化结果；`resume=true` 只用于续用已有副会话。
        `branch_id` 给出时显式传入，省略时由服务端
        在唯一分支时解析（多分支 `branch_required`，绝不静默跨分支）；`side_question_id`
        允许调用方预先生成 id 以便在响应前用 `side_question_cancel` 取消。旧调用
        `side_question(session_id, question)` 保持兼容。畸形响应抛 `HarnessProtocolError`；
        空问题/非法 id 在本地就拒绝，不发请求。
        """
        if not is_namespaced_id(session_id):
            raise ValueError(f"sessionId must be a namespaced id: {session_id!r}")
        branch: str | None = None
        if branch_id is not None:
            branch = str(branch_id).strip()
            if not is_namespaced_id(branch):
                raise ValueError(f"branchId must be a namespaced id: {branch_id!r}")
        caller_id: str | None = None
        if side_question_id is not None:
            caller_id = str(side_question_id).strip()
            if not is_namespaced_id(caller_id):
                raise ValueError(
                    f"sideQuestionId must be a namespaced id: {side_question_id!r}"
                )
        text = str(question or "").strip()
        if not text:
            raise ValueError("side question must not be empty")
        params: dict[str, Any] = {"sessionId": session_id, "question": text}
        if branch is not None:
            params["branchId"] = branch
        if caller_id is not None:
            params["sideQuestionId"] = caller_id
        if resume:
            params["resume"] = True
        result = self._request(
            "session.sideConversation",
            params,
            timeout=timeout,
        )
        if not isinstance(result, Mapping) or result.get("kind") != "sideQuestion":
            raise HarnessProtocolError(
                "session.sideQuestion did not answer with kind=sideQuestion"
            )
        return SideQuestionResult.from_wire(result)

    def side_question_cancel(
        self,
        session_id: str,
        side_question_id: str,
        *,
        branch_id: str | None = None,
        timeout: float | None = None,
    ) -> SideQuestionCancelResult:
        """`session.sideQuestionCancel`：取消一个在途 `/btw` 旁路问答。

        线缆形状见 `contracts/ipc.schema.json#sideQuestionCancelParams/sideQuestionCancelResult`：
        请求 `{sessionId, sideQuestionId, branchId?}`。返回真实业务状态
        （`cancel_requested` / `already_finished` / `not_found`）；畸形响应抛
        `HarnessProtocolError`，非法 id 在本地拒绝。
        """
        if not is_namespaced_id(session_id):
            raise ValueError(f"sessionId must be a namespaced id: {session_id!r}")
        if not is_namespaced_id(side_question_id):
            raise ValueError(
                f"sideQuestionId must be a namespaced id: {side_question_id!r}"
            )
        params: dict[str, Any] = {
            "sessionId": session_id,
            "sideQuestionId": side_question_id,
        }
        if branch_id is not None:
            branch = str(branch_id).strip()
            if not is_namespaced_id(branch):
                raise ValueError(f"branchId must be a namespaced id: {branch_id!r}")
            params["branchId"] = branch
        result = self._request(
            "session.sideQuestionCancel",
            params,
            timeout=timeout,
        )
        if not isinstance(result, Mapping) or result.get("kind") != "sideQuestionCancel":
            raise HarnessProtocolError(
                "session.sideQuestionCancel did not answer with kind=sideQuestionCancel"
            )
        return SideQuestionCancelResult.from_wire(result)

    def call(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float | None = None,
    ) -> Any:
        """一次普通请求：给没有专用方法的那些（`config.*`、`runtime.describe`）。

        专用方法之所以存在，是因为它们要做的转换多于一次请求（握手、分页、投影）；
        这些新方法没有转换，再为每个方法加一个包装只会让协议目录和客户端各多一份要
        同步的清单。错误照旧统一抛 `HarnessRpcError` 的子类，调用方看到的语义与专用
        方法一致。

        写前失败按 `submit()` 的同一条结构事实收口：还没进入 `transport.write` 的异常
        带上本次零写标记（普通异常包成 `SubmitNotSent`，`HarnessBackpressure` 保持原
        类型并附 `not_sent`/`attempted`）；写中/写后异常保持原样。
        `HarnessBackpressure` 是客户端队列自身的可见故障（调用方要按重连重同步处理），
        保持原异常类型，不冒充“没写出”。
        """
        request = dict(params or {})
        on_result = None
        if method == "history.invalidate":
            on_result = lambda result: self._accept_history_ack(result, request)
        attempted = False

        def mark_write():
            nonlocal attempted
            attempted = True

        try:
            return self._request(
                method, request, timeout=timeout, on_result=on_result,
                before_write=mark_write,
            )
        except SubmitNotSent:
            raise
        except Exception as exc:  # noqa: BLE001 - classify by whether transport.write was entered
            if attempted:
                raise
            raise _not_sent_error(exc) from exc

    # ------------------------------------------------------------ 等待与消费
    def wait_for_terminal(
        self,
        identity: SessionIdentity,
        *,
        timeout: float = 60.0,
        on_approval: Callable[[ApprovalRequest], str | None] | None = None,
    ) -> TerminalWait:
        """消费事件直到该 (session, branch) 出现终态；审批回调在**本线程**执行。"""
        projection = self.projection(identity)
        deadline = time.monotonic() + float(timeout)
        while True:
            if projection.terminal:
                return TerminalWait(
                    terminal_state=str(projection.terminal_state),
                    payload=dict(projection.terminal_payload or {}),
                    projection=projection.snapshot(),
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HarnessTimeout(
                    f"no terminal state for {identity.session_id}/{identity.branch_id} in time"
                )
            try:
                item = self.next_event(timeout=min(remaining, 1.0))
            except HarnessTimeout:
                continue
            if isinstance(item, SequenceGapNotice):
                self.repair_gaps(identity)
            elif isinstance(item, ApprovalRequest) and on_approval is not None:
                decision = on_approval(item)
                if decision in ("allow", "deny"):
                    self.respond_approval(item, decision, identity=identity)

    def resync(self, identity: SessionIdentity, **attach_kwargs: Any) -> AttachResult:
        """丢弃投影、从当前高水位重建（`cursor_expired` / 截断后的合法恢复）。"""
        self.projection(identity).reset()
        return self.attach(identity, cursor_sequence=0, **attach_kwargs)


__all__ = [
    "ApprovalResult",
    "AttachResult",
    "CancelResult",
    "COMPACT_STATUSES",
    "FetchResult",
    "HarnessClient",
    "HelloResult",
    "SessionCompactResult",
    "SubmitResult",
    "HarnessDisplayGap",
    "HarnessSequenceGap",
]
