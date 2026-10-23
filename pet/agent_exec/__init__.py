# -*- coding: utf-8 -*-
"""受控执行 v2（Personal Agent「受控执行 + 权限分级 L0–L3」）的纯逻辑层 + 执行器。

设计稿：``.scratch/personal-agent/SPEC-v2-controlled-exec.md``（DRAFT 0.8）。

**阶段一**（无副作用）：

- ``schema.py``：配方声明式 schema、五种参数类型的严格校验、§2.2.3 的 Windows
  路径契约（词法契约与文件系统契约分层）。
- ``recipes.py``：首版 8 条内置配方（3 条 L2 版本查询 + 5 条 L3）与 ``policy_version``。
- ``policy.py``：能力分级（有效 tier 取严）、升档规则（只升不降、缺证据按不可信）、
  语义去重指纹（替身路径换角色占位符）。
- ``request.py``：深不可变的 ``ExecutionRequest`` 与授权摘要 ``request_digest``。

**阶段二**（执行器，有副作用，只在 Windows 上有意义）：

- ``job.py``：ctypes 的 Win32 内核层——挂起创建 → 入 Job → Resume、
  ``KILL_ON_JOB_CLOSE``、继承句柄最小化、J2–J12 的失败关闭（``JobError.code``
  直接是 §2.7.4 的原因码）。**不复用 ``pet/win_job.py``**（那是 ffmpeg 的尽力清理）。
- ``env.py``：从空环境构造允许列表环境（平台必需项 + 可信 PATH + 配方声明项）、
  替身目录布局与建删。纯逻辑，零 ctypes。
- ``executor.py``：超时/输出限额/取消 → 终止整棵 Job → 有界清理 → 明确的终态；
  完成判定是**三条件**（根退出 + Job 空 + 管道 EOF）；启用自检探针
  （``cmd.exe /d /c exit 0``）。

**不在本包（阶段三/四）**：审计写盘、阶段记录与崩溃恢复、确认 UI、状态机协调器、
GUI 执行卡片。因此这里没有 Qt、没有 socket/网络；``subprocess`` 只在 ``job.py``
里用于纯函数 ``list2cmdline``（执行路径不用 ``Popen``）。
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
