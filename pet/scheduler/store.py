# -*- coding: utf-8 -*-
"""定时任务的三个文件：定义 / 运行态 / 审计（SPEC v3 §2.8.1 / §2.9.2）。

**为什么不是一个文件**：`state` 必须小且能原子替换（幂等唯一依据，读写频繁），
审计必须追加且可轮转（历史不能因替换丢行）——两条需求互斥，v2 已经用"阶段记录 +
审计"两文件解决过同类问题。

文件名跟随 `todo_items-<instance_id>.json` 的既有惯例（同一个 config 目录可能被多个
实例共用，实例号进文件名就不互相踩）。

写盘强度按结局分级（§2.9.2）：`tasks` 与"派发前盖戳（A3/A4）"**fsync**，A1/A2 的
盖戳与结局只 `flush` + 原子替换，审计只需 `flush`。**tick 的空转路径零 I/O**——否则
一分钟一次写盘，一天 1440 次。

第四个文件名 `scheduler-tool-audit*.jsonl` 由 `pet/chat/agent_tools.AgentAuditLog` 持有
（工具调用审计），本模块只提供路径：它是工具层的一次收口写入，不是调度器的结局记录。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from . import model

__all__ = [
    "AUDIT_MAX_BYTES",
    "AUDIT_ROTATE_FILES",
    "LoadResult",
    "SchedulerStore",
    "audit_path",
    "state_path",
    "tasks_path",
    "tool_audit_path",
]

log = logging.getLogger(__name__)

#: 审计轮转：保留 2 个 1 MiB 文件（`.1` 是上一代）。审计只是诊断材料，不参与判定。
AUDIT_MAX_BYTES = 1024 * 1024
AUDIT_ROTATE_FILES = 2


def _suffix(instance_id: str) -> str:
    name = str(instance_id or "").strip()
    return f"-{name}" if name else ""


def tasks_path(config_dir, instance_id: str = "") -> Path:
    return Path(config_dir) / f"scheduler-tasks{_suffix(instance_id)}.json"


def state_path(config_dir, instance_id: str = "") -> Path:
    return Path(config_dir) / f"scheduler-state{_suffix(instance_id)}.json"


def audit_path(config_dir, instance_id: str = "") -> Path:
    return Path(config_dir) / f"scheduler-audit{_suffix(instance_id)}.jsonl"


def tool_audit_path(config_dir, instance_id: str = "") -> Path:
    """定时任务**工具调用**审计的落点（`AgentAuditLog` 的 JSONL，与对话侧同一形态）。

    为什么单开一个文件而不是并进上面两处：

    - `scheduler-audit*.jsonl` 的 schema 是「固定信封 + 事件专属字段白名单」，多一个键
      就拒写——工具调用行（tool/args/ok/result_chars/duration_ms）塞不进去；
    - 也不写进 `chat-agent-audit.jsonl`：那边的读侧（`agent_timeline.load_day`）按
      `(session, turn)` 聚合成"回合任务"，`session=scheduler` 的行会变成一串
      「会话记录没找到」的时间线噪音。

    正文口径沿用 `AgentAuditLog`：`text`/`content` 这类键只记 `*_chars` 长度，
    定时任务的审计里**不新增存正文**。
    """
    return Path(config_dir) / f"scheduler-tool-audit{_suffix(instance_id)}.jsonl"


class LoadResult:
    """一次加载的结论。`status` ∈ {`ok`, `missing`, `corrupt`}。"""

    __slots__ = ("value", "status", "path")

    def __init__(self, value, status: str, path: Path) -> None:
        self.value = value
        self.status = status
        self.path = path

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def corrupt(self) -> bool:
        return self.status != "ok"

    def __repr__(self) -> str:  # pragma: no cover - 便于失败信息
        return f"LoadResult(status={self.status!r}, path={str(self.path)!r})"


class SchedulerStore:
    """tasks / state / audit 三文件的唯一读写口（GUI 线程单写者，进程内无锁）。"""

    def __init__(self, config_dir, instance_id: str = "") -> None:
        self.dir = Path(config_dir)
        self.instance_id = str(instance_id or "")
        self.tasks_path = tasks_path(self.dir, self.instance_id)
        self.state_path = state_path(self.dir, self.instance_id)
        self.audit_path = audit_path(self.dir, self.instance_id)

    # ---- 底层写盘（测试注入点：`_atomic_write` 抛 OSError = 磁盘失败） ----------

    def _atomic_write(self, path: Path, text: str, *, fsync: bool) -> None:
        """临时文件 → flush →（可选 fsync）→ 原子替换；失败时清理临时文件。"""
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # ---- tasks ----------------------------------------------------------

    def load_tasks(self) -> LoadResult:
        if not self.tasks_path.exists():
            return LoadResult([], "missing", self.tasks_path)
        try:
            raw = json.loads(self.tasks_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("定时任务定义文件不可读：%s", self.tasks_path)
            return LoadResult([], "corrupt", self.tasks_path)
        if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
            return LoadResult([], "corrupt", self.tasks_path)
        tasks = [task for task in raw["tasks"] if isinstance(task, dict)]
        return LoadResult(tasks, "ok", self.tasks_path)

    def save_tasks(self, tasks) -> bool:
        """任务定义落盘（用户动作，低频、必须可靠 → fsync）。"""
        payload = {"version": model.TASK_SCHEMA_VERSION, "tasks": list(tasks or ())}
        try:
            self._atomic_write(
                self.tasks_path,
                json.dumps(payload, ensure_ascii=False, indent=2),
                fsync=True,
            )
            return True
        except OSError:
            log.exception("定时任务定义写入失败：%s", self.tasks_path)
            return False

    # ---- state ----------------------------------------------------------

    def load_state(self) -> LoadResult:
        if not self.state_path.exists():
            # 文件被删与损坏在可观测层面不可区分，且正确方向都是"停"（§2.2.4）。
            return LoadResult(model.empty_state(), "missing", self.state_path)
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("定时任务状态文件不可解析：%s", self.state_path)
            return LoadResult(model.empty_state(), "corrupt", self.state_path)
        cleaned = model.clean_state(raw)
        if cleaned is None:
            log.warning("定时任务状态文件结构不可辨认：%s", self.state_path)
            return LoadResult(model.empty_state(), "corrupt", self.state_path)
        return LoadResult(cleaned, "ok", self.state_path)

    def save_state(self, state, *, fsync: bool = False) -> bool:
        """运行态落盘。`fsync=True` 只给"派发前盖戳（A3/A4）"与它的收尾用。"""
        try:
            self._atomic_write(
                self.state_path,
                json.dumps(state, ensure_ascii=False, indent=2),
                fsync=bool(fsync),
            )
            return True
        except OSError:
            log.exception("定时任务状态写入失败：%s", self.state_path)
            return False

    # ---- audit ----------------------------------------------------------

    def append_audit(self, line: str) -> bool:
        """追加一行审计（只 flush，可容忍丢最后一行）。超限时轮转到 `.1`。"""
        if not line.endswith("\n"):
            line = line + "\n"
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_audit_if_needed(len(line.encode("utf-8")))
            with open(self.audit_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
            return True
        except OSError:
            log.exception("定时任务审计写入失败：%s", self.audit_path)
            return False

    def _rotate_audit_if_needed(self, incoming: int) -> None:
        try:
            size = self.audit_path.stat().st_size
        except OSError:
            return
        if size + incoming <= AUDIT_MAX_BYTES:
            return
        try:
            rotated = self.audit_path.with_name(self.audit_path.name + ".1")
            os.replace(self.audit_path, rotated)
        except OSError:
            log.warning("定时任务审计轮转失败：%s", self.audit_path)

    def read_audit_tail(self, limit: int = 20) -> list[dict]:
        """读审计尾部（面板历史行用）；读不到就返回空列表（优雅降级）。"""
        try:
            with open(self.audit_path, "r", encoding="utf-8") as handle:
                lines = handle.readlines()[-max(1, int(limit)) * 4:]
        except OSError:
            return []
        out: list[dict] = []
        for line in reversed(lines):
            text = line.strip()
            if not text:
                continue
            try:
                record = json.loads(text)
            except ValueError:
                continue
            if isinstance(record, dict):
                out.append(record)
            if len(out) >= limit:
                break
        return out
