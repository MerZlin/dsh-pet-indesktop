# -*- coding: utf-8 -*-
"""Personal Agent v3：定时任务与主动唤醒调度器（SPEC `SPEC-v3-scheduler.md`）。

包内分层（§3.1）：

| 模块 | 内容 | Qt |
|---|---|---|
| `model.py` | task/state 数据结构、schema 与上限校验 | 否 |
| `timeline.py` | 到期计算、occurrence 身份、未来 N 次、DST/回拨 | 否 |
| `policy.py` | 动作 → 在场要求 / 静默资格 / catchup 默认值 | 否 |
| `engine.py` | `replan(...)` 纯函数 + 结局归并 + 计数 | 否 |
| `audit.py` | 事件 schema（允许列表 + 表外拒写） | 否 |
| `store.py` | 三文件读写、原子替换、分级 fsync、轮转 | 否 |
| `todo_adapter.py` | 待办 → 数据源 + 盖戳迁移 + 回退开关 | 否 |
| `actions.py` | 三类动作适配器（notify / tool / exec） | 部分 |
| `service.py` | 单 QTimer、三条入口、派发编排、撤回 | **是** |
| `panel.py` / `create_confirm.py` | 任务面板 / 创建确认卡 | **是** |
| `new_task.py` | 面板「新建」的两格输入 → `build_task` 认的 draft（不建第二套创建） | **是** |
| `tools.py` | `schedule_*` 工具面（模型侧入口） | 否 |

**`model/timeline/policy/engine` 零 Qt**（`tests/test_architecture.py` 机器化断言）：
这是"所有时间判定都能在无窗口、无真实时钟的进程里复算"的前提。

本 `__init__` 只暴露纯逻辑层；Qt 模块按需 import（`from pet.scheduler.service import
SchedulerService`），保证零 Qt 环境也能 `import pet.scheduler` 并做纯函数单测。
"""

from __future__ import annotations

from . import audit, engine, model, policy, store, timeline

__all__ = [
    "MAX_REARM_MS",
    "MAX_TASKS",
    "MIN_ARM_MS",
    "MISSED_GRACE_S",
    "PRESENCE_IDLE_S",
    "SESSION_ID",
    "audit",
    "engine",
    "model",
    "policy",
    "store",
    "timeline",
]
