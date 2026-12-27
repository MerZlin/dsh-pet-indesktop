# -*- coding: utf-8 -*-
"""Harness 客户端异常与 ipc/1 错误码表（Qt-free）。

错误码表必须与 `contracts/ipc-v1.md` §12 / `crates/pet-rpc/src/envelope.rs` 的
`RpcCode` 逐条同号同名：客户端按码分流（重连 / 全量重同步 / 交给用户），
按名字回落到字符串匹配就等于把契约又猜了一遍。
"""
from __future__ import annotations

from enum import IntEnum


class RpcCode(IntEnum):
    """ipc/1 的封闭错误码表。"""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603
    VERSION_MISMATCH = -32001
    PROTOCOL_VIOLATION = -32002
    HELLO_REQUIRED = -32003
    HELLO_ALREADY_DONE = -32004
    FEATURE_UNSUPPORTED = -32005
    CURSOR_EXPIRED = -32010
    CURSOR_PRUNED = -32011
    EPOCH_CHANGED = -32012
    CURSOR_FROM_FUTURE = -32013
    ATTACH_OVERRUN = -32014
    BACKPRESSURE = -32020
    QUEUE_FULL = -32021
    CONNECTION_QUOTA_EXCEEDED = -32022
    SESSION_QUOTA_EXCEEDED = -32023
    MEMORY_BUDGET_EXCEEDED = -32024
    SUBSCRIPTION_QUOTA_EXCEEDED = -32025
    APPROVAL_QUOTA_EXCEEDED = -32026
    FRAME_TOO_LARGE = -32030
    PARSE_DEPTH_EXCEEDED = -32031
    FRAMING_ERROR = -32032
    DUPLICATE_INFLIGHT_ID = -32040
    UNAUTHORIZED = -32041
    NOT_ATTACHED = -32042
    APPROVAL_ALREADY_RESOLVED = -32043
    APPROVAL_EXPIRED = -32044
    ENDPOINT_DENIED = -32050
    INSTANCE_MISMATCH = -32051


CODE_NAMES: dict[int, str] = {
    RpcCode.PARSE_ERROR: "parse_error",
    RpcCode.INVALID_REQUEST: "invalid_request",
    RpcCode.METHOD_NOT_FOUND: "method_not_found",
    RpcCode.INVALID_PARAMS: "invalid_params",
    RpcCode.INTERNAL_ERROR: "internal_error",
    RpcCode.VERSION_MISMATCH: "version_mismatch",
    RpcCode.PROTOCOL_VIOLATION: "protocol_violation",
    RpcCode.HELLO_REQUIRED: "hello_required",
    RpcCode.HELLO_ALREADY_DONE: "hello_already_done",
    RpcCode.FEATURE_UNSUPPORTED: "feature_unsupported",
    RpcCode.CURSOR_EXPIRED: "cursor_expired",
    RpcCode.CURSOR_PRUNED: "cursor_pruned",
    RpcCode.EPOCH_CHANGED: "epoch_changed",
    RpcCode.CURSOR_FROM_FUTURE: "cursor_from_future",
    RpcCode.ATTACH_OVERRUN: "attach_overrun",
    RpcCode.BACKPRESSURE: "backpressure",
    RpcCode.QUEUE_FULL: "queue_full",
    RpcCode.CONNECTION_QUOTA_EXCEEDED: "connection_quota_exceeded",
    RpcCode.SESSION_QUOTA_EXCEEDED: "session_quota_exceeded",
    RpcCode.MEMORY_BUDGET_EXCEEDED: "memory_budget_exceeded",
    RpcCode.SUBSCRIPTION_QUOTA_EXCEEDED: "subscription_quota_exceeded",
    RpcCode.APPROVAL_QUOTA_EXCEEDED: "approval_quota_exceeded",
    RpcCode.FRAME_TOO_LARGE: "frame_too_large",
    RpcCode.PARSE_DEPTH_EXCEEDED: "parse_depth_exceeded",
    RpcCode.FRAMING_ERROR: "framing_error",
    RpcCode.DUPLICATE_INFLIGHT_ID: "duplicate_inflight_id",
    RpcCode.UNAUTHORIZED: "unauthorized",
    RpcCode.NOT_ATTACHED: "not_attached",
    RpcCode.APPROVAL_ALREADY_RESOLVED: "approval_already_resolved",
    RpcCode.APPROVAL_EXPIRED: "approval_expired",
    RpcCode.ENDPOINT_DENIED: "endpoint_denied",
    RpcCode.INSTANCE_MISMATCH: "instance_mismatch",
}

#: 客户端的对应动作，按契约 §8 的表：不是"重试一次"，而是明确的处置。
FULL_RESYNC_CODES = frozenset({
    RpcCode.CURSOR_EXPIRED,
    RpcCode.CURSOR_PRUNED,
    RpcCode.EPOCH_CHANGED,
    RpcCode.CURSOR_FROM_FUTURE,
})


class HarnessClientError(Exception):
    """客户端错误的公共根。"""


class HarnessBinaryMissing(HarnessClientError):
    """找不到 `pet-harness` 可执行文件：必须可见，不许静默降级到别的后端。"""

    def __init__(self, message: str, searched: tuple[str, ...] = ()):
        super().__init__(message)
        self.searched = searched


class HarnessConnectError(HarnessClientError):
    """传输层连不上（端点不存在 / 被占用 / 子进程起不来）。"""


class HarnessInstanceMismatch(HarnessConnectError):
    """连上了，但这个端点**不是我要的那个实例**（H0-W75-G5-LEGACY-14）。

    与 `HarnessRpcError(-32051 instance_mismatch)` 不是一回事：那一个是"服务端按
    `expectInstance` 拒了"（`instanceId`/`epoch` 对不上），发生在协议内；这一条是
    **客户端自己**在 `hello` 之后比出来的——`instanceId` 无关，对不上的是
    root / workspace / backend / connection 这些"实例在哪里"的事实。

    连接已经关掉，绝不被使用：错连一次的代价是一条真上游请求。
    """

    def __init__(self, message: str, *, expectation=None, facts=None, mismatches=()):
        super().__init__(message)
        self.expectation = expectation
        self.facts = facts
        self.mismatches = tuple(mismatches)

    def user_text(self) -> str:
        """给用户看的那一句（中文，产品层直接放进可见失败）。"""
        facts = self.facts
        where = facts.occupancy_text() if facts is not None else "（未知）"
        return (
            "这个 profile 的 Harness 端点属于**另一个实例**，没有用它：\\n"
            f"  占用者：{where}\\n"
            "  原因：" + "；".join(item.text() for item in self.mismatches)
            + "\\n这条连接已断开。请关掉那个实例（或用另一个 profile / 数据根）后再试。"
        )


class HarnessTransportClosed(HarnessClientError):
    """连接已断（对端 EOF、我们主动关闭、子进程退出）。"""


class HarnessProtocolError(HarnessClientError):
    """分帧或信封形状违反 ipc/1（BOM、非 UTF-8、半帧、非对象帧）。"""


class HarnessFrameTooLarge(HarnessProtocolError):
    """单帧超过 `maxFrameBytes`：按契约是先量尺寸再解析。"""


class HarnessTimeout(HarnessClientError):
    """请求在超时内没有应答。超时不是"没发生"，失败方向保持保守。"""


class HarnessBackpressure(HarnessClientError):
    """客户端自身的有界队列溢出：durable 不允许丢，所以必须可见地失败。"""


class HarnessDisplayGap(HarnessClientError):
    """display 序列出现洞：停止投影，改由 durable 重建（ipc-v1 §6.1 C4）。"""

    def __init__(self, stream: str, expected_from: int, got: int):
        super().__init__(
            f"display stream {stream!r} has a gap: expected revision >= {expected_from}, got {got}"
        )
        self.stream = stream
        self.expected_from = expected_from
        self.got = got


class HarnessSequenceGap(HarnessClientError):
    """durable 序列出现洞：绝不在有洞的状态下渲染，用 `event.fetch` 补。"""

    def __init__(self, expected: int, got: int):
        super().__init__(f"durable sequence gap: expected {expected}, got {got}")
        self.expected = expected
        self.got = got


class HarnessRpcError(HarnessClientError):
    """服务端返回的 JSON-RPC 错误（业务结果不走这里，见 R4）。"""

    def __init__(self, code: int, name: str, message: str, data=None):
        super().__init__(f"[{code} {name}] {message}")
        self.code = code
        self.name = name
        self.message = message
        self.data = data

    @property
    def rpc_code(self) -> RpcCode | None:
        try:
            return RpcCode(self.code)
        except ValueError:
            return None

    @property
    def needs_full_resync(self) -> bool:
        return self.rpc_code in FULL_RESYNC_CODES


def rpc_error_from_payload(error: dict, *, default_message: str = "rpc error") -> HarnessRpcError:
    """把响应里的 `error` 对象变成异常，不做字符串猜测。"""
    code = error.get("code")
    if not isinstance(code, int):
        code = int(RpcCode.INTERNAL_ERROR)
    name = error.get("errorName") or CODE_NAMES.get(code, "unknown_error")
    message = error.get("message") or default_message
    return HarnessRpcError(code, str(name), str(message), error.get("data"))
