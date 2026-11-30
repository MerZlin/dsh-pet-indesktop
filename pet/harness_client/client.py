# -*- coding: utf-8 -*-
"""唯一的 Harness 传输客户端（Qt-free）：面板 / 气泡 / 任务中心 / headless 共用。

职责边界（R2 要消灭的就是越界）：

- 只做传输 + 投影，**不跑 provider**、**不写会话库**：权威会话在 Harness 的
  journal 里，客户端第二份真相是这次改造的反面；
- 只认 ipc/1 的封闭方法目录：`session.submit` / `session.attach` /
  `session.detach` / `event.fetch` / `turn.cancel` / `task.read` / `task.cancel` /
  `approval.respond` / `question.respond` / `ping` / `diagnostics.query`；`steer` 是 `session.submit` 的
  `payload.intentKind="steering"`，不是另造的方法；
- 断线后从高水位恢复：`cursor = 已应用 sequence`，重放块连续无洞才算成功；
- display 有洞就停止投影，正文由 durable 重建；durable 有洞先 `event.fetch`。

线程模型：一个读线程负责收帧并**同步**更新投影；请求-响应靠 pending 表配对。
公开的订阅回调在读线程里被调用，因此回调里**不许**发同步请求（会等自己）——
需要发请求的地方（审批应答、补洞）都在调用方线程里做。
"""
from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from dataclasses import dataclass, field, replace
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
from .identity import Routing, SessionIdentity, Submission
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
from .transport import StdioTransport, Transport

LOGGER = logging.getLogger(__name__)

DEFAULT_STREAMS = ("assistant_text", "assistant_reasoning", "tool_output")

#: 连接心跳。服务端的 `partialFrameTimeoutMs`（30 000 ms，契约 §9.1 / F8）数的是
#: **入站静默**：一个在这半分钟里只收事件、不发请求的客户端会被当成"半帧"，连接被
#: `framing_incomplete` 断掉——模型回合里"等一次长思考"正好就是这个形状（实测：
#: `session.submit` 之后 30.04 s 收到断链错误帧，回合被砍在 32 s）。契约里的数字是
#: 服务端的权威值（H11），客户端不能要求它放宽，只能自己别沉默。14 行的心跳与
#: `research/upstream/dim` 的 `daemon.ping` 同一做法：定时发一个便宜的请求，超时就
#: 把连接判死交给上层，而不是让"对端还开着管道"伪装成"一切都好"。
HEARTBEAT_INTERVAL_S = 10.0
HEARTBEAT_TIMEOUT_S = 10.0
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
            last_progress=progress if isinstance(progress, Mapping) else None,
            result=result if isinstance(result, Mapping) else None,
            wall_clock_ms=int(payload.get("wallClockMs") or 0),
            tool_time_ms=int(payload.get("toolTimeMs") or 0),
            tool_time_spent_ms=int(payload.get("toolTimeSpentMs") or 0),
            tool_time_exhausted=bool(payload.get("toolTimeExhausted")),
            role=role if isinstance(role, Mapping) else None,
            identity=identity if isinstance(identity, Mapping) else None,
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

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "TaskList":
        payload = payload if isinstance(payload, Mapping) else {}
        ledger = payload.get("ledger")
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


class _Pending:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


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
        request_timeout: float = 30.0,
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
        self._pending: dict[str, _Pending] = {}
        self._pending_lock = threading.Lock()

        self._projections: dict[tuple[str, str], SessionProjection] = {}
        self._projections_lock = threading.Lock()
        self._subscriptions: dict[tuple[str, str], str] = {}

        self._callbacks: list[Callable[[Any], None]] = []
        self._callbacks_lock = threading.Lock()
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
        self._closed = threading.Event()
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
        request_timeout: float = 30.0,
        **kwargs: Any,
    ) -> "HarnessClient":
        """开发/测试形态：自己养一个 `pet-harness serve --stdio`。

        握手失败**必须**在这里收口：`start()` 抬错时子进程还活着（它只是在等 stdin
        上的帧），不关 transport 就留下一个没有登记的孤儿进程，而且它握着 store 的
        lease——下一次连接会被它自己拒掉。
        """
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
        try:
            client.start()
        except BaseException:
            # close() 关 stdin ⇒ 子进程退出；它同时唤醒挂起请求并收掉读线程。
            client.close()
            raise
        return client

    def start(self, *, expect_instance: Mapping[str, Any] | None = None) -> HelloResult:
        if self._started:
            raise HarnessClientError("client already started")
        if not self.transport.started:
            self.transport.start()
        self._reader = threading.Thread(target=self._reader_loop, name="harness-client-reader", daemon=True)
        self._reader.start()
        self.hello = self._handshake(expect_instance=expect_instance)
        self._started = True
        self._start_heartbeat()
        return self.hello

    # ------------------------------------------------------------- 心跳
    def _start_heartbeat(self) -> None:
        """握手之后起心跳：连接活着就必须让服务端看得见入站流量。

        `partialFrameTimeoutMs` 是**服务端权威**的空闲窗口（契约 H11：`limits` 对那条
        连接权威，服务端照自己的表执行），客户端不能要求它放宽；能做的只有别沉默。
        一个回合从提交到首字节之间、以及面板挂着不动的空闲段，都是"只收不发"。
        """
        interval = self.heartbeat_interval
        if not interval or interval <= 0:
            return
        if self._heartbeat is not None:
            return
        self._heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(interval, self.heartbeat_timeout),
            name="harness-client-heartbeat",
            daemon=True,
        )
        self._heartbeat.start()

    def _heartbeat_loop(self, interval: float, timeout: float) -> None:
        while not self._closed.wait(interval):
            if self.failure is not None:
                return
            try:
                self._request("ping", {"nonce": "heartbeat"}, timeout=timeout)
            except HarnessTimeout:
                self._fail(
                    HarnessTransportClosed(
                        f"the harness did not answer a heartbeat in {timeout:g}s"
                    )
                )
                self._close_transport_quietly()
                return
            except BaseException as error:  # noqa: BLE001 - 心跳失败必须让连接可见地死
                if not isinstance(error, HarnessClientError):
                    error = HarnessTransportClosed(str(error))
                self._fail(error)
                self._close_transport_quietly()
                return

    def _close_transport_quietly(self) -> None:
        try:
            self.transport.close()
        except Exception:  # noqa: BLE001 - 已经断了的传输再关一次不是错误
            pass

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
        self.profile_id = profile or self.profile_id
        # 连上之后核对身份（H0-W75-G5-LEGACY-14）。管道名只由 profile 派生，与 root
        # 无关，所以"profile 对（甚至 instanceId 也对）"完全不足以说明"这就是我要的
        # 那个实例"。任何一项不符都拒绝：断开，并指出这条连接属于谁。
        try:
            facts = InstanceFacts.from_hello(result)
        except HarnessProtocolError:
            if self.expect is not None:
                # 有期望却核对不了 = 不能证明它是同一个实例 = 拒绝。方向必须保守：
                # 一条"大概没错"的连接不许被用（H0-W75-G5-LEGACY-14）。
                self._close_transport_quietly()
                raise
            # 没有期望（诊断面 / 直接调用方）：留着帧继续读，`raw` 里能拿到什么报什么。
            facts = None
        if facts is not None and self.expect is not None:
            mismatches = self.expect.mismatches(facts)
            if mismatches:
                self._close_transport_quietly()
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
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self.transport.close()
        finally:
            self._wake_pending(HarnessTransportClosed("client closed"))
            try:
                self._queue.put_nowait(_Closed())
            except queue.Full:
                pass
            if self._reader is not None:
                self._reader.join(timeout=5)
            if self._heartbeat is not None:
                self._heartbeat.join(timeout=5)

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

    # ---------------------------------------------------------------- 请求
    def _next_id(self) -> int:
        with self._ids_lock:
            return next(self._ids)

    def _request(self, method: str, params: Mapping[str, Any], timeout: float | None = None) -> Any:
        if self._closed.is_set():
            raise HarnessTransportClosed("client is closed")
        failure = self.failure
        if failure is not None:
            raise failure
        request_id = self._next_id()
        pending = _Pending()
        key = str(request_id)
        with self._pending_lock:
            self._pending[key] = pending
        try:
            frame = protocol.encode_request(request_id, method, dict(params))
            with self._write_lock:
                self.transport.write(frame)
        except BaseException:
            with self._pending_lock:
                self._pending.pop(key, None)
            raise
        if not pending.event.wait(self.request_timeout if timeout is None else timeout):
            with self._pending_lock:
                self._pending.pop(key, None)
            raise HarnessTimeout(f"{method} did not answer in time (id={request_id})")
        if pending.error is not None:
            raise pending.error
        return pending.result

    def _wake_pending(self, error: BaseException) -> None:
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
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
        except BaseException as error:  # noqa: BLE001 - 读线程的失败必须可见地传播
            failure = error
        if failure is None:
            failure = HarnessTransportClosed(
                self._closed_message("the harness connection ended")
            )
        self._fail(failure)

    def _fail(self, error: BaseException) -> None:
        with self._failure_lock:
            if self._failure is None:
                self._failure = error
        self._wake_pending(error)
        try:
            self._queue.put_nowait(_Closed())
        except queue.Full:
            pass

    def _dispatch(self, frame: Mapping[str, Any]) -> None:
        if "id" in frame and ("result" in frame or "error" in frame):
            key = str(frame.get("id"))
            with self._pending_lock:
                pending = self._pending.pop(key, None)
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
                pending.error = rpc_error_from_payload(dict(frame.get("error") or {}))
            else:
                pending.result = frame.get("result")
            pending.event.set()
            return
        method = frame.get("method")
        params = frame.get("params") or {}
        if not isinstance(params, Mapping):
            raise HarnessProtocolError("notification params must be an object")
        if method == "event":
            self._on_event(params)
            return
        if method == "approval.request":
            request = approval_from_notification(params)
            self._projection_for_wire(request.route_identity).note_approval(request)
            self._publish(request)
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
            self._publish(ServerNotice(kind=str(params.get("kind") or ""), params=params))
            return
        self._publish(ProtocolNotice(message=f"unknown notification {method!r}", raw=frame))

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
        projection = self._projection_for_wire(event.identity)
        if isinstance(event, DurableEvent):
            notices = projection.apply_durable(event)
            self._publish(event)
            for notice in notices:
                self._publish(notice)
            return
        if isinstance(event, DisplayUpdate):
            notices = projection.apply_display(event)
            self._publish(event)
            for notice in notices:
                self._publish(notice)
            return
        if isinstance(event, DiagnosticUpdate):
            # 诊断帧只贡献进度/说明（C6）；投影必须看到它，否则界面拿不到百分比。
            projection.apply_diagnostic(event)
            self._publish(event)
            return
        self._publish(event)

    def _publish(self, item: Any) -> None:
        with self._callbacks_lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(item)
            except Exception:  # noqa: BLE001 - 订阅者异常不许打死读线程
                LOGGER.exception("harness client subscriber raised")
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            if getattr(item, "droppable", False):
                self.dropped_events += 1
                return
            if self._overflow is None:
                self._overflow = HarnessBackpressure(
                    "the client event queue is full and a durable frame cannot be dropped"
                )

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        """注册订阅回调（在读线程里被调用；回调里不许发同步请求）。"""
        with self._callbacks_lock:
            self._callbacks.append(callback)

        def unsubscribe() -> None:
            with self._callbacks_lock:
                if callback in self._callbacks:
                    self._callbacks.remove(callback)

        return unsubscribe

    def next_event(self, timeout: float | None = None) -> Any:
        """取下一个类型化事件；超时抛 `HarnessTimeout`。"""
        if self._overflow is not None:
            raise self._overflow
        try:
            item = self._queue.get(timeout=timeout) if timeout is not None else self._queue.get()
        except queue.Empty as error:
            raise HarnessTimeout("no event arrived in time") from error
        if isinstance(item, _Closed):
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
        """高水位 attach：原子移交 + 重放补齐；返回时投影已追平 highWatermark。"""
        self._require_profile(identity)
        projection = self.projection(identity)
        sequence = projection.applied_sequence if cursor_sequence is None else int(cursor_sequence)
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
            result = self._request("session.attach", params, timeout)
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
        return self._finish_attach(identity, result, resynced=False)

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
        result = self._request("session.attach", live_params, timeout)
        return self._finish_attach(identity, result, resynced=resynced)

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
            projection.apply_durable(event)
        high_watermark = int(result.get("highWatermark") or 0)
        truncated = replay.get("truncated")
        if isinstance(truncated, Mapping):
            # 显式截断：不补齐就返回等于把洞交给 UI 自己发现。
            self.repair_history(
                identity, from_sequence=projection.applied_sequence + 1
            )
        if projection.applied_sequence < high_watermark:
            self.repair_history(identity, from_sequence=projection.applied_sequence + 1)
        subscription_id = str(result.get("subscriptionId") or "")
        if subscription_id:
            with self._projections_lock:
                self._subscriptions[identity.key] = subscription_id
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
                      timeout: float | None = None) -> int:
        """Register live delivery at H, then seed only a bounded suffix through H."""
        if not 1 <= limit_events <= 1000:
            raise ValueError("limit_events must be 1..1000")
        self._require_profile(identity)
        projection = self.projection(identity)
        with self._projections_lock:
            existing = self._subscriptions.get(identity.key)
        if existing and projection.high_watermark and not projection.needs_resync:
            return projection.high_watermark
        if existing:
            self.detach(existing, reason="client_switch")
        result = self._request("session.attach", {
            "identity": self._identity_wire(identity),
            "cursor": {"mode": "live_only", "instanceId": self.instance_id,
                       "instanceEpoch": self.instance_epoch, "sequence": 0},
            "subscription": {"wantDisplay": True, "streams": list(DEFAULT_STREAMS),
                             "wantDiagnostics": True},
        }, timeout)
        if not isinstance(result, Mapping) or result.get("kind") != "attach":
            raise HarnessProtocolError("session.attach did not answer with kind=attach")
        subscription = str(result["subscriptionId"])
        with self._projections_lock:
            self._subscriptions[identity.key] = subscription
        try:
            high = int(result["highWatermark"])
            if high:
                start = max(1, high - limit_events + 1)
                events = self.fetch_range(identity, start, high, timeout=timeout)
                if not events or events[-1].sequence != high:
                    raise HarnessProtocolError("recent history did not reach its attach watermark")
                projection.apply_recent(events)
            return high
        except Exception:
            try:
                self.detach(subscription, reason="error")
            except HarnessClientError:
                LOGGER.debug("failed to detach after recent history read failed", exc_info=True)
            raise

    def fetch_range(self, identity: SessionIdentity, first: int, last: int, *,
                    timeout: float | None = None) -> tuple[DurableEvent, ...]:
        """Read one ascending page up to last, tolerating a pruned prefix only."""
        if not 1 <= first <= last <= first + 999:
            raise ValueError("invalid bounded event range")
        result = self.fetch(identity, first, limit_events=last - first + 1, timeout=timeout)
        events = tuple(event for event in result.events if first <= event.sequence <= last)
        if any(event.identity.session() != identity for event in events):
            raise HarnessProtocolError("history returned an event for another branch")
        if events and any(event.sequence != events[0].sequence + i for i, event in enumerate(events)):
            raise HarnessProtocolError("history returned a non-contiguous page")
        return events

    def detach(self, subscription_id: str, *, reason: str = "idle") -> dict:
        if reason not in ("client_switch", "idle", "error"):
            raise ValueError("reason must be client_switch, idle or error")
        result = self._request(
            "session.detach", {"subscriptionId": subscription_id, "reason": reason}
        )
        with self._projections_lock:
            for key, value in list(self._subscriptions.items()):
                if value == subscription_id:
                    del self._subscriptions[key]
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
        return FetchResult(
            events=tuple(events),
            next_sequence=int(result.get("nextSequence") or from_sequence),
            high_watermark=int(result.get("highWatermark") or 0),
            exhausted=bool(result.get("exhausted")),
        )

    def usage(
        self,
        identity: SessionIdentity,
        *,
        turn_id: str | None = None,
        limit_rows: int = 64,
        timeout: float | None = None,
    ) -> UsageReport:
        """读**这个**回合的逐请求用量账（`usage.query`，只读、有界、按 session/turn）。

        `turnId` 省略时取该分支最新的已发布终态——面板在回合结束那一刻正是这个场景。
        服务端对"还没有终态的回合"和"终态已被保留窗口裁掉的回合"都返回错误而不是空
        列表：空列表会被读成"这一轮没花钱"。
        """
        if not 1 <= int(limit_rows) <= 64:
            raise ValueError("limit_rows must be 1..64")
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
            fetched = self.fetch(identity, page_from)
            for event in fetched.events:
                projection.apply_durable(event)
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
            if not fetched.events:
                break
            for event in fetched.events:
                projection.apply_durable(event)
        return projection.applied_sequence

    def submit(self, submission: Submission, *, timeout: float | None = None) -> SubmitResult:
        self._require_profile(submission.identity)
        result = self._request(
            "session.submit",
            submission.to_wire_params(
                instance_id=self.instance_id, instance_epoch=self.instance_epoch
            ),
            timeout,
        )
        if not isinstance(result, Mapping) or result.get("kind") != "submit":
            raise HarnessProtocolError("session.submit did not answer with kind=submit")
        receipt = dict(result.get("receipt") or {})
        projection = self.projection(submission.identity)
        projection.note_receipt(submission.submission_id, receipt)
        return SubmitResult(
            receipt=receipt,
            duplicate_of=result.get("duplicateOf"),
            submission_id=submission.submission_id,
        )

    def steer(self, submission: Submission, *, timeout: float | None = None) -> SubmitResult:
        """转向 = `session.submit` 带 `payload.intentKind="steering"`（不是新方法）。"""
        payload = dict(submission.payload)
        payload["intentKind"] = "steering"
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
            if identity is None:
                identity = SessionIdentity(
                    profile_id=request.identity.profile_id,
                    backend_id=request.identity.backend_id,
                    session_id=request.identity.session_id,
                    branch_id=request.identity.branch_id,
                )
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
        result = self._request("approval.respond", params, timeout) or {}
        self.projection(identity).resolve_approval(request_id)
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
                          page_limit: int = DEFAULT_PAGE_LIMIT, max_pages: int = 200,
                          timeout: float | None = None) -> tuple[SessionSummary, ...]:
        """翻页把会话清单读完（游标不许打转、同一条不许出现两次）。"""
        seen: dict[tuple[str, str], SessionSummary] = {}
        cursors: set[str] = set()
        cursor: str | None = None
        pages = 0
        while True:
            pages += 1
            if pages > int(max_pages):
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

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        """一次普通请求：给没有专用方法的那些（`config.*`、`runtime.describe`）。

        专用方法之所以存在，是因为它们要做的转换多于一次请求（握手、分页、投影）；
        这些新方法没有转换，再为每个方法加一个包装只会让协议目录和客户端各多一份要
        同步的清单。错误照旧统一抛 `HarnessRpcError` 的子类，调用方看到的语义与专用
        方法一致。
        """
        return self._request(method, dict(params or {}))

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
    "FetchResult",
    "HarnessClient",
    "HelloResult",
    "SubmitResult",
    "HarnessDisplayGap",
    "HarnessSequenceGap",
]
