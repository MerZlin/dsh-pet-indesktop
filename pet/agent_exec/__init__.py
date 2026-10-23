# -*- coding: utf-8 -*-
"""受控执行 v2（Personal Agent「受控执行 + 权限分级 L0–L3」）的纯逻辑层。

设计稿：``.scratch/personal-agent/SPEC-v2-controlled-exec.md``（DRAFT 0.8）。

阶段一（本包当前内容）只落**无副作用**的四块：

- ``schema.py``：配方声明式 schema、五种参数类型的严格校验、§2.2.3 的 Windows
  路径契约（词法契约与文件系统契约分层）。
- ``recipes.py``：首版 8 条内置配方（3 条 L2 版本查询 + 5 条 L3）与 ``policy_version``。
- ``policy.py``：能力分级（有效 tier 取严）、升档规则（只升不降、缺证据按不可信）、
  语义去重指纹（替身路径换角色占位符）。
- ``request.py``：深不可变的 ``ExecutionRequest`` 与授权摘要 ``request_digest``。

**不在本包（阶段二之后）**：执行器（ctypes + Job Object）、确认 UI、审计写盘、
状态机协调器。因此这里没有任何 ``ctypes`` / ``subprocess`` / ``socket`` / Qt。
"""

from __future__ import annotations

from .policy import CapabilityTier, TierDecision, TierReason, decide_effective_tier, dedupe_fingerprint
from .request import ExecutionRequest
from .schema import PathContext, Recipe, RequestRejected, check_string_value, validate_params

__all__ = [
    "CapabilityTier",
    "ExecutionRequest",
    "PathContext",
    "Recipe",
    "RequestRejected",
    "TierDecision",
    "TierReason",
    "check_string_value",
    "decide_effective_tier",
    "dedupe_fingerprint",
    "validate_params",
]
