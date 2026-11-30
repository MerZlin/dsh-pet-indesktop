# -*- coding: utf-8 -*-
"""身份与提交作用域（Qt-free）。

分层是刻意的（identity.schema.json）：

- `SessionIdentity`：profile / backend / session / branch —— 线上 `identity` 的
  必需四元组，实例字段（`instanceId` / `instanceEpoch`）由**连接**提供，不由
  调用方编造（编造就是 §11.8「hello 之后不校验实例」的另一半）。
- `Submission`：在四元组上钉死 `submissionId` 与 payload；幂等键是它的全部。
- `Routing`：`petId` / `origin` 只是**路由元数据**，永远不进线上 identity
  （服务端 `Identity` 结构里没有这两个字段，发过去也只会被丢掉；把它当身份
  的一部分写进日志，就等于让"哪个宠物发起"变成权威事实）。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

#: identity.schema.json 的 namespaced id：`<kind>:<opaque>`。
NAMESPACED_ID = re.compile(r"^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")


def is_namespaced_id(value: Any) -> bool:
    return isinstance(value, str) and bool(NAMESPACED_ID.match(value))


def _require_id(value: Any, field_name: str) -> str:
    if not is_namespaced_id(value):
        raise ValueError(f"identity.{field_name} is not a namespaced id: {value!r}")
    return value


@dataclass(frozen=True)
class Routing:
    """宠物侧的**路由**元数据。不是身份，跨进程时不参与去重与授权。"""

    pet_id: int | None = None
    origin: str | None = None

    def __post_init__(self) -> None:
        if self.pet_id is not None and not (0 <= int(self.pet_id) <= 128):
            raise ValueError(f"routing.petId must be within 0..128, got {self.pet_id!r}")
        if self.origin is not None and not (1 <= len(str(self.origin)) <= 256):
            raise ValueError("routing.origin must be 1..256 characters")

    def as_metadata(self) -> dict:
        """只用于本地记录 / 适配层标记，绝不放进线上 `identity`。"""
        meta = {}
        if self.pet_id is not None:
            meta["petId"] = int(self.pet_id)
        if self.origin is not None:
            meta["origin"] = str(self.origin)
        return meta


@dataclass(frozen=True)
class SessionIdentity:
    """一个 (profile, backend, session, branch) 作用域。"""

    profile_id: str
    backend_id: str
    session_id: str
    branch_id: str

    def __post_init__(self) -> None:
        _require_id(self.profile_id, "profileId")
        _require_id(self.backend_id, "backendId")
        _require_id(self.session_id, "sessionId")
        _require_id(self.branch_id, "branchId")

    @property
    def key(self) -> tuple[str, str]:
        return (self.session_id, self.branch_id)

    def to_wire(
        self,
        *,
        instance_id: str,
        instance_epoch: int,
        turn_id: str | None = None,
        request_id: str | None = None,
        operation_id: str | None = None,
    ) -> dict:
        wire = {
            "profileId": self.profile_id,
            "instanceId": _require_id(instance_id, "instanceId"),
            "instanceEpoch": int(instance_epoch),
            "backendId": self.backend_id,
            "sessionId": self.session_id,
            "branchId": self.branch_id,
        }
        for name, value in (
            ("turnId", turn_id),
            ("requestId", request_id),
            ("operationId", operation_id),
        ):
            if value is not None:
                wire[name] = _require_id(value, name)
        return wire


@dataclass(frozen=True)
class Submission:
    """一次可幂等的提交：身份五元组（含 `submissionId`）+ payload。

    `payload_digest` 留给"客户端自己先算摘要"的路径（服务端会核对）；不填时由
    服务端计算，客户端只记录返回的收据。
    """

    identity: SessionIdentity
    submission_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    payload_digest: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.submission_id, "submissionId")
        if not isinstance(self.payload, Mapping):
            raise ValueError("submission.payload must be a mapping")
        if not self.payload:
            raise ValueError("submission.payload must not be empty")
        if self.payload_digest is not None and not re.match(
            r"^sha256:[0-9a-f]{64}$", str(self.payload_digest)
        ):
            raise ValueError("submission.payloadDigest must look like sha256:<64 hex>")

    @property
    def scope(self) -> dict:
        """身份五元组 —— 幂等与冲突判定的完整作用域。"""
        return {
            "profileId": self.identity.profile_id,
            "backendId": self.identity.backend_id,
            "sessionId": self.identity.session_id,
            "branchId": self.identity.branch_id,
            "submissionId": self.submission_id,
        }

    def to_wire_params(self, *, instance_id: str, instance_epoch: int) -> dict:
        submission: dict[str, Any] = {
            "submissionId": self.submission_id,
            "payload": dict(self.payload),
        }
        if self.payload_digest is not None:
            submission["payloadDigest"] = self.payload_digest
        return {
            "identity": self.identity.to_wire(
                instance_id=instance_id, instance_epoch=instance_epoch
            ),
            "submission": submission,
        }

    def with_payload(self, payload: Mapping[str, Any]) -> "Submission":
        return Submission(
            identity=self.identity,
            submission_id=self.submission_id,
            payload=payload,
            payload_digest=None,
        )


def canonical_payload_bytes(payload: Mapping[str, Any]) -> bytes:
    """G1-1 canonical JSON：键排序、无多余空白、UTF-8。"""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def payload_digest(payload: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_payload_bytes(payload)).hexdigest()


def derive_submission_id(
    identity: SessionIdentity, payload: Mapping[str, Any], nonce: str
) -> str:
    """稳定提交号：同一个 nonce 重放得到同一个 `submissionId`（幂等的全部意义）。

    nonce 由调用方持久化；用随机数代替它会让"重试"变成"第二次提交"。
    """
    material = b"\x00".join(
        [
            identity.profile_id.encode(),
            identity.backend_id.encode(),
            identity.session_id.encode(),
            identity.branch_id.encode(),
            str(nonce).encode(),
            canonical_payload_bytes(payload),
        ]
    )
    return "submission:" + hashlib.sha256(material).hexdigest()[:24]
