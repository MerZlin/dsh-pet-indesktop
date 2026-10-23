# -*- coding: utf-8 -*-
"""受控执行 v2：不可变执行请求与授权摘要（SPEC §1.4 / §1.5 / §2.2.4 / §2.3.5）。

纯逻辑层：零 Qt、零子进程、零网络。

**「不可变」在这里是有具体含义的**（§1.5 末句）：`frozen dataclass` 里塞 list/dict
不算不可变——所有序列字段一律 `tuple`、环境映射一律 `MappingProxyType`、
参数快照一律 tuple-of-tuples、`exe_identity` 同样 tuple-of-pairs。构造即深冻结，
构造之后再没有一条可达的可变容器，也不会在读取时回写缓存，因此请求可以作为
「确认绑定的那一份快照」被提交临界区反复重算比对（§2.3.3 第 9b 步）。

两个摘要分工不同，**不得混用**（§1.5）：

- `request_digest()`：绑定本次**真实**执行条件（含替身真实路径与真实 cwd），只服务
  **一次性授权消费**；提交前重算并要求逐字节一致。字段清单固定为 §1.4 那一段。
- `fingerprint`：语义去重指纹，由 `policy.dedupe_fingerprint` 在**建请求之前**即可
  算出（候选指纹，§2.3.5 闸门第 6 步）；对每请求都变化的执行器生成物免疫。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .policy import CapabilityTier, TierReason, digest
from .schema import CWD_ROLES, OutputBudget

__all__ = ["ExecutionRequest"]


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """一次执行请求的深不可变快照（§1.4 字段全集 + §2.5.3 `exec_request` 专属字段）。"""

    request_id: str
    session_id: str
    turn_uid: str
    character: str
    recipe_id: str
    recipe_version: int
    policy_version: str
    effective_tier: CapabilityTier
    tier_reasons: tuple[TierReason, ...]
    params: tuple[tuple[str, object], ...]
    final_argv: tuple[str, ...]
    cwd: str
    cwd_role: str
    exe_identity: tuple[tuple[str, object], ...]
    workspace_fingerprint: str
    workspace_gen: int
    env_map: Mapping[str, str]
    env_fingerprint: str
    env_semantic_fingerprint: str
    content_digests: tuple[tuple[str, str], ...]
    dir_identity: str | None
    timeout_s: int
    fingerprint: str
    output_budget: OutputBudget

    def __post_init__(self) -> None:
        for name in (
            "request_id",
            "session_id",
            "turn_uid",
            "character",
            "recipe_id",
            "policy_version",
            "cwd",
            "workspace_fingerprint",
            "env_fingerprint",
            "env_semantic_fingerprint",
            "fingerprint",
        ):
            value = getattr(self, name)
            if type(value) is not str:
                raise TypeError(f"{name} 必须是 str（实际 {type(value).__name__}）")
        for name in ("recipe_version", "workspace_gen", "timeout_s"):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(f"{name} 必须是 int（strict，不接受 bool/float）")
        if not isinstance(self.effective_tier, CapabilityTier):
            raise TypeError("effective_tier 必须是 CapabilityTier")
        if self.cwd_role not in CWD_ROLES:
            raise TypeError(f"cwd_role 必须是 {list(CWD_ROLES)} 之一")
        if not isinstance(self.output_budget, OutputBudget):
            raise TypeError("output_budget 必须是 OutputBudget")
        if self.dir_identity is not None and type(self.dir_identity) is not str:
            raise TypeError("dir_identity 必须是 str 或 None")
        if not self.final_argv:
            raise TypeError("final_argv 不得为空")
        if not self.cwd:
            raise TypeError("cwd 不得为空")
        for token in self.final_argv:
            if type(token) is not str:
                raise TypeError("final_argv 只接受 str")

        object.__setattr__(self, "tier_reasons", tuple(self.tier_reasons))
        for reason in self.tier_reasons:
            if not isinstance(reason, TierReason):
                raise TypeError("tier_reasons 只接受 TierReason")
        object.__setattr__(self, "params", tuple(tuple(item) for item in self.params))
        object.__setattr__(self, "final_argv", tuple(self.final_argv))
        object.__setattr__(self, "exe_identity", tuple(tuple(item) for item in self.exe_identity))
        object.__setattr__(self, "content_digests", tuple(tuple(item) for item in self.content_digests))
        object.__setattr__(self, "env_map", MappingProxyType(dict(self.env_map)))

    # ---- 摘要 -------------------------------------------------------------

    def digest_payload(self) -> dict:
        """`request_digest` 覆盖的字段集合（§1.4 逐字段；键排序后序列化，顺序无关）。"""
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "turn_uid": self.turn_uid,
            "character": self.character,
            "recipe_id": self.recipe_id,
            "recipe_version": self.recipe_version,
            "policy_version": self.policy_version,
            "effective_tier": int(self.effective_tier),
            "tier_reasons": [[reason.code, reason.text] for reason in self.tier_reasons],
            "exe_identity": [list(pair) for pair in self.exe_identity],
            "final_argv": list(self.final_argv),
            "cwd": self.cwd,
            "workspace_fingerprint": self.workspace_fingerprint,
            "workspace_gen": self.workspace_gen,
            "env_map": dict(self.env_map),
            "content_digests": [list(pair) for pair in self.content_digests],
            "dir_identity": self.dir_identity,
            "timeout_s": self.timeout_s,
            "output_budget": {
                "stdout_limit_bytes": self.output_budget.stdout_limit_bytes,
                "stderr_limit_bytes": self.output_budget.stderr_limit_bytes,
                "model_body_limit_bytes": self.output_budget.model_body_limit_bytes,
            },
        }

    def request_digest(self) -> str:
        """授权摘要（真实值；含替身真实路径与真实 cwd）。每次调用都重算，不做缓存。"""
        return digest(self.digest_payload())

    # ---- 只读便利 ---------------------------------------------------------

    @property
    def param_map(self) -> Mapping[str, object]:
        """参数快照的只读视图（§2.5.4：relpath 记工作区相对原文，int 记原值）。"""
        return MappingProxyType(dict(self.params))
