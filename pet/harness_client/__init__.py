# -*- coding: utf-8 -*-
"""Harness 客户端（4.5 R2）：唯一传输 + supervisor，Qt-free。

界面（面板 / 气泡 / 任务中心）与 headless 都只通过这里接 Harness：

```python
from pet.harness_client import HarnessSupervisor, SessionIdentity, Submission

identity = SessionIdentity(
    profile_id="profile:local",
    backend_id="backend:local-harness",
    session_id="session:abc",
    branch_id="branch:main",
)
with HarnessSupervisor(state_dir) as supervisor:
    lease = supervisor.acquire("profile:local", root=root)
    client = lease.client
    client.attach(identity)
    client.submit(Submission(identity, "submission:1", {"text": "你好"}))
    terminal = client.wait_for_terminal(identity)
    lease.close()
```

刻意**没有**的东西：本包内没有 Qt 导入、没有 provider、没有会话写盘通道。
"""
from __future__ import annotations

from .client import (
    ApprovalResult,
    ChildTaskView,
    ChildToolCall,
    QuestionRequest,
    QuestionResult,
    AttachResult,
    CancelResult,
    TaskCancelResult,
    TaskResumeResult,
    FetchResult,
    HarnessClient,
    HelloResult,
    SubmitResult,
    USAGE_QUERY_MAX_ROWS,
    UsageReport,
)
from .errors import (
    CODE_NAMES,
    FULL_RESYNC_CODES,
    HarnessBackpressure,
    HarnessBinaryMissing,
    HarnessClientError,
    HarnessConnectError,
    HarnessDisplayGap,
    HarnessFrameTooLarge,
    HarnessInstanceMismatch,
    HarnessProtocolError,
    HarnessRpcError,
    HarnessSequenceGap,
    HarnessTimeout,
    HarnessTransportClosed,
    RpcCode,
)
from .instance_facts import ConnectionExpectation, InstanceFacts, Mismatch, read_declared_flag
from .identity import (
    Routing,
    SessionIdentity,
    Submission,
    derive_submission_id,
    is_namespaced_id,
    payload_digest,
)
from .side_question import SideQuestionCancelResult, SideQuestionResult
from .locate import locate_pet_harness
from .projection import (
    ApprovalRequest,
    DiagnosticUpdate,
    DisplayGapNotice,
    DisplayUpdate,
    DurableEvent,
    ProtocolNotice,
    SequenceGapNotice,
    ServerNotice,
    SessionProjection,
    StreamState,
    TerminalWait,
    apply_wire,
    durable_from_envelope,
)
#: `serve` 的启动命令装配点（B1）：两种传输共用一份，从包里直接可拿。
from .argv import serve_argv
from .protocol import PROTOCOL_VERSION
from .supervisor import (
    HarnessSupervisor,
    Lease,
    release_shared_supervisor,
    shared_supervisor,
)
from .transport import NamedPipeTransport, StdioTransport, Transport, endpoint_id_for, pipe_name_for

#: 诊断面**惰性**导入：`python -m pet.harness_client.diagnose` 要求它还没被 import
#: 过，否则 runpy 会先执行包初始化里那一份，然后在执行模块时告警"已经 import 过"。
def __getattr__(name):
    if name == "describe_endpoint":
        from .diagnose import describe_endpoint

        return describe_endpoint
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ApprovalRequest",
    "QuestionRequest",
    "ApprovalResult",
    "QuestionResult",
    "AttachResult",
    "CODE_NAMES",
    "CancelResult",
    "ChildTaskView",
    "ChildToolCall",
    "ConnectionExpectation",
    "InstanceFacts",
    "Mismatch",
    "DiagnosticUpdate",
    "DisplayGapNotice",
    "DisplayUpdate",
    "DurableEvent",
    "FULL_RESYNC_CODES",
    "FetchResult",
    "HarnessBackpressure",
    "HarnessBinaryMissing",
    "HarnessClient",
    "HarnessClientError",
    "HarnessConnectError",
    "HarnessDisplayGap",
    "HarnessFrameTooLarge",
    "HarnessProtocolError",
    "HarnessInstanceMismatch",
    "HarnessRpcError",
    "HarnessSequenceGap",
    "HarnessSupervisor",
    "HarnessTimeout",
    "HarnessTransportClosed",
    "HelloResult",
    "Lease",
    "NamedPipeTransport",
    "PROTOCOL_VERSION",
    "ProtocolNotice",
    "Routing",
    "RpcCode",
    "SequenceGapNotice",
    "ServerNotice",
    "SideQuestionCancelResult",
    "SideQuestionResult",
    "SessionIdentity",
    "SessionProjection",
    "StdioTransport",
    "StreamState",
    "Submission",
    "SubmitResult",
    "TaskCancelResult",
    "TaskResumeResult",
    "USAGE_QUERY_MAX_ROWS",
    "UsageReport",
    "TerminalWait",
    "Transport",
    "apply_wire",
    "derive_submission_id",
    "describe_endpoint",
    "durable_from_envelope",
    "endpoint_id_for",
    "is_namespaced_id",
    "locate_pet_harness",
    "payload_digest",
    "pipe_name_for",
    "read_declared_flag",
    "release_shared_supervisor",
    "serve_argv",
    "shared_supervisor",
]
