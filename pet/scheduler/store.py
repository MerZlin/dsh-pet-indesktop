# -*- coding: utf-8 -*-
"""定时任务的三个文件：定义 / 运行态 / 审计（SPEC v3 §2.8.1 / §2.9.2）。

**为什么不是一个文件**：`state` 必须小且能原子替换（幂等唯一依据，读写频繁），
审计必须追加且可轮转（历史不能因替换丢行）——两条需求互斥，v2 已经用"阶段记录 +
审计"两文件解决过同类问题。

文件名跟随 `todo_items-<instance_id>.json` 的既有惯例（同一个 config 目录可能被多个
实例共用，实例号进文件名就不互相踩）。

写盘强度按结局分级（§2.9.2）：`tasks`、首条任务的 state 前置条件与"派发前盖戳（A3/A4）"
**fsync**，A1/A2 的
盖戳与结局只 `flush` + 原子替换，审计只需 `flush`。**tick 的空转路径零 I/O**——否则
一分钟一次写盘，一天 1440 次。

第四个文件名 `scheduler-tool-audit*.jsonl` 由 `pet/chat/agent_tools.AgentAuditLog` 持有
（工具调用审计），本模块只提供路径：它是工具层的一次收口写入，不是调度器的结局记录。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from . import model
from .receipt_archive import ReceiptArchive

_RECEIPT_HIGH_WATER = 256
_RECENT_RECEIPTS = 128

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

    __slots__ = ("value", "status", "path", "host_receipts", "archive_marker", "signature")

    def __init__(self, value, status: str, path: Path, *, host_receipts=None,
                 archive_marker=None, signature=None) -> None:
        self.value = value
        self.status = status
        self.path = path
        self.host_receipts = host_receipts if host_receipts is not None else {}
        self.archive_marker = archive_marker
        self.signature = signature

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def corrupt(self) -> bool:
        return self.status != "ok"

    def __repr__(self) -> str:  # pragma: no cover - 便于失败信息
        return f"LoadResult(status={self.status!r}, path={str(self.path)!r})"


class SchedulerStore:
    """tasks / state / audit 三文件的唯一读写口。

    **提交顺序只有一条**（2026-12-13，回执结算移出 GUI 线程）：所有 `tasks` / `state`
    的替换都在这把 `_write_lock` 里发生，GUI 线程与回执结算线程共用它。它保证的是
    "任何两个提交不会交叠"，不是"谁的提交更新"——快照的新旧仍然由调用方负责（GUI 线程
    的 `_state` 是唯一真值，回执结算只做**差值**：按 id 去掉已 ack 的那几条）。

    为什么必须是这把锁而不是两条路：`_atomic_write` 是"同名临时文件 + `os.replace`"，
    两个线程同时写同一个路径会抢同一个临时文件名。审计追加和轮转共用独立的锁。
    """

    def __init__(self, config_dir, instance_id: str = "") -> None:
        self.dir = Path(config_dir)
        self.instance_id = str(instance_id or "")
        self.tasks_path = tasks_path(self.dir, self.instance_id)
        self.state_path = state_path(self.dir, self.instance_id)
        self.audit_path = audit_path(self.dir, self.instance_id)
        self.receipt_archive = ReceiptArchive(self.dir / f"scheduler-replay{_suffix(self.instance_id)}.sqlite3")
        self._state_corrupt = False
        #: 可重入：`commit_create` / `publish_receipt_archive` 要在一个事务里连写两次。
        self._write_lock = threading.RLock()
        self._audit_lock = threading.Lock()

    @contextmanager
    def write_transaction(self):
        """一次**多文件**提交（`tasks` 与 `state` 的先后由调用方定）：相互排斥。

        回执结算用它把"缺口 → ack → 容量"这几步变成一个整体，与今天全在 GUI 线程上
        顺序执行时的可交叠性完全一致；单文件写（`save_state` / `save_tasks`）自己也会
        拿这把锁，所以拿事务的一侧不会漏掉任何一条旁路。
        """
        with self._write_lock:
            yield

    # ---- 底层写盘（测试注入点：`_atomic_write` 抛 OSError = 磁盘失败） ----------

    def _atomic_write(self, path: Path, text: str, *, fsync: bool) -> None:
        """临时文件 → flush →（可选 fsync）→ 原子替换；失败时清理临时文件。"""
        # 临时文件名带上线程号：两个线程各自写各自的临时文件，谁也不覆盖谁的中途内容。
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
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
        try:
            signature = self.task_signature()
            raw = json.loads(self.tasks_path.read_text(encoding="utf-8"))
            if self.task_signature() != signature:
                return LoadResult([], "corrupt", self.tasks_path)
        except FileNotFoundError:
            return LoadResult([], "missing", self.tasks_path)
        except (OSError, ValueError):
            log.warning("定时任务定义文件不可读：%s", self.tasks_path)
            return LoadResult([], "corrupt", self.tasks_path)
        if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
            return LoadResult([], "corrupt", self.tasks_path)
        tasks = [task for task in raw["tasks"] if isinstance(task, dict)]
        receipts = raw.get("host_receipts", {})
        if not isinstance(receipts, dict) or any(not isinstance(row, dict) for row in receipts.values()):
            return LoadResult([], "corrupt", self.tasks_path)
        marker = raw.get("receipt_archive")
        if "receipt_archive" in raw and not (
            isinstance(marker, list) and len(marker) == 2 and isinstance(marker[0], str)
            and type(marker[1]) is int and marker[1] > 0
        ):
            return LoadResult([], "corrupt", self.tasks_path)
        return LoadResult(tasks, "ok", self.tasks_path, host_receipts=receipts,
                          archive_marker=tuple(marker) if marker else None, signature=signature)

    def save_tasks(self, tasks, *, host_receipts=None, archive_marker=None) -> bool:
        """任务定义与宿主回执共用替换提交点（fsync）。"""
        try:
            with self._write_lock:
                payload = {"version": model.TASK_SCHEMA_VERSION, "tasks": list(tasks or ())}
                if host_receipts:
                    payload["host_receipts"] = host_receipts
                if archive_marker is not None:
                    payload["receipt_archive"] = archive_marker
                self._atomic_write(
                    self.tasks_path,
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    fsync=True,
                )
            return True
        except OSError:
            log.exception("定时任务定义写入失败：%s", self.tasks_path)
            return False

    @staticmethod
    def receipts_to_archive(document, *, pending_keys=()) -> dict:
        receipts = document.host_receipts
        if len(receipts) + 1 < _RECEIPT_HIGH_WATER:
            return {}
        active = {task.get("task_id") for task in document.value
                  if task.get("state") in (model.STATE_ENABLED, model.STATE_PAUSED)}
        protected = set(pending_keys)
        primary = {}
        for key, row in receipts.items():
            if row.get("status") == "created" and row.get("task_id") in active:
                primary.setdefault(row["task_id"], key)
        protected.update(primary.values())
        eligible = [key for key in receipts if key not in protected]
        return {key: receipts[key] for key in eligible[:-_RECENT_RECEIPTS]}

    def task_signature(self):
        try:
            facts = self.tasks_path.stat()
        except FileNotFoundError:
            return None
        return facts.st_ino, facts.st_size, facts.st_mtime_ns, facts.st_ctime_ns

    def stage_receipt_archive(self, document, old):
        return self.receipt_archive.append(document.archive_marker, old)

    def publish_receipt_archive(self, document, old, marker) -> LoadResult | None:
        keep = {key: row for key, row in document.host_receipts.items() if key not in old}
        with self._write_lock:
            if not self.save_tasks(document.value, host_receipts=keep, archive_marker=marker):
                return None
        return LoadResult(document.value, "ok", self.tasks_path, host_receipts=keep, archive_marker=marker)

    def commit_create(self, tasks, task, state, *, host_receipts=None, receipt=None,
                      archive_marker=None) -> bool:
        """先可靠建立首条任务所需的 state；任务定义的替换才是提交点。"""
        with self._write_lock:
            return self._commit_create(tasks, task, state, host_receipts=host_receipts, receipt=receipt,
                                       archive_marker=archive_marker)

    def _commit_create(self, tasks, task, state, *, host_receipts, receipt, archive_marker) -> bool:
        current = self.load_tasks()
        if (current.status == "corrupt" or current.value != tasks
                or current.host_receipts != (host_receipts or {}) or current.archive_marker != archive_marker):
            return False
        loaded = self.load_state()
        if loaded.status == "corrupt" or (current.value and not loaded.ok):
            return False
        if not current.value and not self.save_state(loaded.value if loaded.ok else state, fsync=True):
            return False
        return self.save_tasks([*tasks, task], host_receipts=current.host_receipts | (receipt or {}),
                               archive_marker=archive_marker)

    # ---- state ----------------------------------------------------------

    def load_state(self) -> LoadResult:
        """GUI 线程的重读口：会**改**"已发现损坏"这个判据（读到损坏就不再写盘）。"""
        result = self._read_state()
        self._state_corrupt = result.status == "corrupt"
        return result

    def peek_state(self) -> LoadResult:
        """只读盘，不动"已发现损坏"这个判据。

        回执结算线程用它：那个线程只该拿一份基础快照去算差值，不该顺手改掉 GUI 线程
        "这份状态盘已经坏了，别再把降级内存写上去"的结论。
        """
        return self._read_state()

    def _read_state(self) -> LoadResult:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return LoadResult(model.empty_state(), "missing", self.state_path)
        except (OSError, ValueError):
            log.warning("定时任务状态文件不可解析：%s", self.state_path)
            return LoadResult(model.empty_state(), "corrupt", self.state_path)
        cleaned = model.clean_state(raw)
        if cleaned is None:
            log.warning("定时任务状态文件结构不可辨认：%s", self.state_path)
            return LoadResult(model.empty_state(), "corrupt", self.state_path)
        return LoadResult(cleaned, "ok", self.state_path)

    def save_state(self, state, *, fsync: bool = False) -> bool:
        """运行态落盘；已发现损坏时保留原件，不把降级内存当成真实历史。"""
        if self._state_corrupt:
            return False
        try:
            with self._write_lock:
                # 序列化也在锁内：快照里的任务字典与 GUI 线程共用（`_state["tasks"]`），
                # 锁外 dumps 等于在读一个别人可能正在改的结构。
                text = json.dumps(state, ensure_ascii=False, indent=2)
                self._atomic_write(self.state_path, text, fsync=bool(fsync))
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
            with self._audit_lock:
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
