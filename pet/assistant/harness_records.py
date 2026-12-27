"""Read-only Harness task records and authority tickets."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from threading import Event, Lock, Thread

from ..harness_client import SessionIdentity
from . import harness_projection as projection, harness_sessions, terminal_report
from .harness_record_fold import TurnFacts
from .harness_session import ENGINE_OFF, HarnessUnavailable, engine_mode, session_token
from .memory_turn_refs import open_readonly
from .message_recall import resolve_harness_branch

_READ_TIMEOUT = 10.0
_SCHEDULE_PAGE = 200
_SCHEDULE_OUTCOMES = {
    "delivered": ("done", "提醒已送达"),
    "executed": ("done", "定时动作已执行"),
    "deferred": ("neutral", "提醒已延期"),
    "failed": ("failed", "定时动作失败"),
    "skipped": ("neutral", "定时动作已跳过"),
    "missed": ("neutral", "错过执行时间"),
    "cancelled": ("stopped", "定时任务已取消"),
    "outcome_unknown": ("neutral", "定时动作结果未确认"),
}


@dataclass(frozen=True)
class RecordTool:
    name: str
    code: str
    duration_ms: int | None

    @property
    def ok(self):
        return self.code == "succeeded"

    @property
    def duration_provided(self):
        return self.duration_ms is not None


@dataclass(frozen=True)
class RecordRow:
    session_id: str
    turn_id: str
    started: datetime
    title: str
    tools: tuple[RecordTool, ...]
    terminal: str
    outcome_kind: str
    outcome_text: str
    truncated_turn: bool
    event_count: int
    omitted_operation_events: int
    unmatched_results: int = 0

    @property
    def total_ms(self):
        durations = [tool.duration_ms for tool in self.tools if tool.duration_provided]
        return sum(durations) if durations else None

    @property
    def total_provided(self):
        return any(tool.duration_provided for tool in self.tools)

    @property
    def total_complete(self):
        return (not self.truncated_turn and not self.unmatched_results and not self.omitted_operation_events
                and all(tool.duration_provided for tool in self.tools))


@dataclass(frozen=True)
class RecordPage:
    transcript: harness_sessions.TranscriptPage
    before: int | None
    event_count: int
    rows: tuple[RecordRow, ...]
    title: str

    def is_current(self):
        return self.transcript.is_current()


@dataclass(frozen=True)
class RecordBatch:
    session_id: str
    sessions: tuple
    page: RecordPage | None
    error: Exception | None = None


class RecordWatch:
    """One visible selection, including its in-flight first page."""

    def __init__(self, invalidate):
        self.stale = Event()
        self._lock = Lock()
        self._closed = False
        self._release = None
        self._invalidate = invalidate
        self.identity = None
        self.client = None
        self.turns = {}  # Only the single-flight read worker accesses these facts.

    def invalidate(self, sid):
        with self._lock:
            if self._closed or self.stale.is_set():
                return
            self.stale.set()
        self._invalidate(self, sid)

    def open(self, client, identity):
        def receive(item):
            kind = getattr(item, 'kind', '')
            if kind == 'disconnect':
                self.invalidate(identity.session_id)
            elif kind in ('history_invalidated', 'records_history_boundary', 'subscription_retiring'):
                params = item.params
                if kind != 'subscription_retiring' and params.get('mode') not in ('clear', 'delete', 'recall'):
                    return
                scope = params.get('identity') or {}
                if (scope.get('sessionId'), scope.get('branchId'), scope.get('backendId')) == (
                    identity.session_id, identity.branch_id, identity.backend_id
                ):
                    self.invalidate(identity.session_id)

        unsubscribe = client.subscribe(receive)
        try:
            receipt = client.attach_history_reader(identity, timeout=_READ_TIMEOUT)
        except BaseException:
            unsubscribe()
            raise

        def release():
            unsubscribe()
            if receipt:
                client.detach_history_reader(identity, receipt)

        with self._lock:
            if not self._closed:
                self.identity, self.client = identity, client
                self._release = release
                return
        release()

    def close(self):
        with self._lock:
            self._closed = True
            release, self._release = self._release, None
        if release is not None:
            Thread(target=release, name='task-records-release', daemon=True).start()


def _check(cancel):
    if cancel.is_set():
        raise InterruptedError("task records read cancelled")


def _outcome(turn):
    terminal = turn.terminal
    codes = projection.product_reason_codes(turn.reason_codes)
    code = codes[0] if codes else ""
    specific = projection.specific_terminal_summary(
        terminal, code, turn.reason_codes, turn.verification_status,
        body="答复" if turn.has_answer and not turn.delivery_body_empty else "",
    )
    if terminal == projection.TERMINAL_CANCELLED:
        return "stopped", specific or terminal_report.STOPPED_STATE
    if terminal == projection.TERMINAL_COMPLETED:
        return "done", terminal_report.state_text_for(code) or "完成"
    if terminal == projection.TERMINAL_DELIVERED_UNVERIFIED or terminal_report.is_inconclusive(code):
        return "neutral", terminal_report.DELIVERED_UNVERIFIED_STATE
    if terminal == projection.TERMINAL_FAILED:
        kind = "failed" if terminal_report.is_failure_code(code) else "neutral"
        return kind, specific or terminal_report.conclusion_for(code) or terminal_report.state_text_for(code)
    if terminal == projection.TERMINAL_BUDGET:
        return "neutral", specific or terminal_report.state_text_for(code)
    return "neutral", "未记录终态"


def _rows(identity, events, turns, title):
    touched = {}
    for event in reversed(events):
        key = event.identity.turn_id
        if not key:
            continue
        turn = turns.get(key)
        if turn is None:
            turn = turns[key] = TurnFacts()
        turn.add(event)
        touched[key] = turn
    rows = []
    for key, turn in touched.items():
        tools = tuple(RecordTool(*tool) for tool in turn.tools())
        if not (turn.terminal or turn.has_user_text or turn.has_answer or tools or turn.omitted_operation_events):
            continue
        partial = not turn.intent
        kind, text = _outcome(turn)
        if partial:
            text += " · 已读范围内缺少这一轮的开头"
        if turn.omitted_operation_events:
            text += f" · 工具明细已达上限，另有 {turn.omitted_operation_events} 条操作事件未展开"
        rows.append(RecordRow(
            identity.session_id, key, turn.started, title, tools, turn.terminal,
            kind, text, partial, turn.event_count, turn.omitted_operation_events, turn.unmatched_results,
        ))
    return tuple(rows)


def schedule_rows(root, identity, workspace_id):
    if not root or not workspace_id:
        return ()
    connection, problem = open_readonly(root)
    if connection is None:
        raise RuntimeError(problem)
    with closing(connection):
        if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedule_receipt'").fetchone():
            return ()
        receipts = connection.execute(
            "SELECT source_event_id, task_id, recorded_at, status, code FROM schedule_receipt "
            "WHERE profile_id=? AND backend_id=? AND workspace_id=? AND session_id=? AND branch_id=? "
            "AND phase IN ('occurrence', 'cancelled') ORDER BY recorded_at DESC, source_event_id DESC LIMIT ?",
            (identity.profile_id, identity.backend_id, workspace_id, identity.session_id,
             identity.branch_id, _SCHEDULE_PAGE + 1)).fetchall()
    rows = []
    truncated = len(receipts) > _SCHEDULE_PAGE
    for key, task, timestamp, status, code in receipts[:_SCHEDULE_PAGE]:
        kind, text = _SCHEDULE_OUTCOMES.get(status, ("neutral", "定时回执状态未识别"))
        if code:
            text += f" · {code}"
        if truncated and not rows:
            text += f" · 仅显示最近 {_SCHEDULE_PAGE} 条定时回执"
        rows.append(RecordRow(identity.session_id, f"schedule:{key}", datetime.fromisoformat(timestamp),
                              f"定时任务 · {task[:8]}", (), "", kind, text, False, 1, 0))
    return tuple(rows)


def _head(client, assistant, sid, branches):
    if not branches or "" in branches:
        raise ValueError("引擎未提供该会话的分支")
    heads = set()
    for branch in branches:
        identity = SessionIdentity(assistant.profile_id, assistant.backend_id, sid, branch)
        heads.add(replace(identity, branch_id=resolve_harness_branch(client, identity)))
    if len(heads) != 1:
        raise ValueError("该会话有多个独立历史分支，无法确定要显示哪一个")
    return heads.pop()


def read(assistant, current_id, focus, previous, cancel, watch):
    """One read ticket. A selected-page failure must not discard discovery."""
    _check(cancel)
    if previous is None and assistant is None:
        raise HarnessUnavailable("执行引擎无法连接")
    selected = session_token(focus or current_id) if focus or current_id else ""
    sessions = ()
    if previous is None:
        discovered = harness_sessions.discover(
            assistant.config, assistant, fallback=False, cancel=cancel, remember=False)
        by_id = {}
        branches = {}
        for meta in sorted(discovered, key=lambda item: (item.updated_at, item.session_id), reverse=True):
            by_id.setdefault(meta.session_id, meta)
            branches.setdefault(meta.session_id, set()).add(meta.branch_id)
        sessions = tuple(by_id.values())
        selected = selected or next(iter(by_id), "")
        meta = by_id.get(selected)
        if meta is None:
            return RecordBatch(selected, sessions, None)
        title = meta.title or meta.session_id
    else:
        selected = previous.transcript.identity.session_id
        title = previous.title
    try:
        _check(cancel)
        if previous is None:
            client = assistant.client()
            identity = _head(client, assistant, selected, branches[selected])
            watch.open(client, identity)
        else:
            identity, client = watch.identity, watch.client
        _check(cancel)
        events, before, page = harness_sessions.canonical_event_page(
            client, identity, previous.before if previous else None, timeout=_READ_TIMEOUT,
        )
        _check(cancel)
        if not page.is_current() or (previous is not None and not previous.is_current()):
            watch.invalidate(selected)
            raise RuntimeError("会话历史已变化，请刷新后重试")
        rows = _rows(identity, events, watch.turns, title)
        if previous is None:
            facts = getattr(getattr(client, "hello", None), "instance_facts", None)
            if facts is not None:
                rows += schedule_rows(facts.store_root, identity, facts.workspace_id)
            if not page.is_current():
                watch.invalidate(selected)
                raise RuntimeError("会话历史已变化，请刷新后重试")
        return RecordBatch(selected, sessions, RecordPage(page, before, len(events), rows, title))
    except Exception as error:  # noqa: BLE001 - the session list remains selectable
        return RecordBatch(selected, sessions, None, error.with_traceback(None))


def records_mode(config):
    mode = engine_mode(config)
    return None if mode == ENGINE_OFF else mode


def refresh_after_engine_apply(panel):
    drawer = getattr(panel, "task_log_drawer", None)
    if drawer is not None:
        drawer.engine_applied()


def observe_schedule_receipts(drawer, config):
    """把「定时回执已变更」接到这一页：幂等，且能在调度器晚起之后补接。

    调度器默认是关的（开关在任务面板里），所以「这一页先建好、调度器后起来」是常态；
    只在页面构造时接一次，那些用户开了开关之后到点送达的回执就不会自己出现在页上。
    """
    from ..services.scheduler import assembly_for

    if drawer is None:
        return
    assembly = assembly_for(config)
    service = getattr(assembly, "scheduler_service", None) if assembly is not None else None
    if service is None or getattr(drawer, "_schedule_receipts_source", None) is service:
        return
    from PySide6.QtCore import Qt, QTimer

    # 同一轮的待投、结算通知只触发一次读取；抽屉销毁时一并取消。
    previous = getattr(drawer, "_schedule_receipts_timer", None)
    if previous is not None:
        previous.stop()
        previous.deleteLater()
    timer = QTimer(drawer)
    timer.setSingleShot(True)
    timer.timeout.connect(drawer.refresh_harness_records)
    service.receipt_status_changed.connect(timer.start, Qt.ConnectionType.QueuedConnection)
    drawer._schedule_receipts_timer = timer
    drawer._schedule_receipts_source = service


def provider_for(panel):
    """Snapshot GUI-owned state on the GUI thread; worker receives no widget."""
    from .harness_lane import lane_for

    # 每次读之前对一次"回执源是不是当前那个调度器"（幂等，见上）：读路径是唯一真源，
    # 页上能不能自动冒出新回执只是它的接线。
    observe_schedule_receipts(getattr(panel, "task_log_drawer", None),
                              getattr(panel, "config", None))
    lane = lane_for(panel)
    current = lane._selected_session_id() if lane is not None else panel._current_session_id()
    acquire = lane.connection_ticket(current) if lane is not None else None

    def load(focus, previous, cancel, watch):
        assistant = acquire(cancel) if acquire is not None and previous is None else None
        return read(assistant, current, focus, previous, cancel, watch)

    return load
