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

**阶段三a**（协调器状态机 + 审计收口 + 恢复，非 GUI）：

- ``audit.py``：执行事件的**唯一**写入口（单一 schema + §2.7.4 唯一合法组合表 +
  fsync + 单份轮转），以及 per-request 阶段记录（含最小终态凭据、phase 单调、
  原子替换）。
- ``confirm.py``：确认框抽象 ``ConfirmBroker`` + 测试用 ``ManualConfirmBroker``
  （GUI 适配器在阶段三b）。
- ``testhooks.py``：``PET_EXEC_TEST_HOOKS=1`` 才生效的故障卡点（产品运行时 inert）。
- ``observe.py``：§2.4.4 的残留进程观察（五类结论 1 / 2 / 3 / 4a / 4b）。
- ``coordinator.py``：§2.3 的统一状态机（T1–T20）、提交临界区、回合/预算/单槽、
  ``WorkspaceGate``、终态唯一出口，以及 §2.5.5 的崩溃恢复。

**不在本包（阶段三b/四）**：确认框的 Qt 适配器、时间线执行卡片、``chat_agent_exec``
总开关与设置页、请求来源的产品实现（``RequestPort`` 由装配层注入）。因此这里没有
Qt、没有 socket/网络；``subprocess`` 只在 ``job.py`` 里用于纯函数 ``list2cmdline``
（执行路径不用 ``Popen``）。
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
