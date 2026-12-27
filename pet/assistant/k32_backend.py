# -*- coding: utf-8 -*-
"""K3.2 生产面板的真实后端桥（无模拟时钟、无本地假会话/假答案/假终态）。

线程纪律：所有阻塞 RPC / 启动进程 / 读写索引都在短命 worker 线程池执行；
结果只经 Qt `Signal`（跨线程自动排队）投递回 GUI 线程；worker 绝不触碰 QWidget。
"""

from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from PySide6.QtCore import QObject, Qt, Signal

from . import (
    context_ring as cr,
    draft_store as draft_store_mod,
    harness_attachments as attach_mod,
    harness_context as context_mod,
    harness_projection as hp,
    harness_sessions as hs,
    task_tree as tt,
)
from .harness_session import (
    EXEC_TIER_CONFIG_KEY,
    HarnessAssistant,
    exec_tier,
)
from .harness_rewind import ExecutionRewind
from .side_question_wiring import SideQuestionController, SideQuestionTarget

log = logging.getLogger(__name__)

BUSY_STATES_TEXT = "这一轮还在运行：普通消息会排队，旁路 /btw 可并行提问"
TERMINAL_STATUS_FALLBACK = {
    "completed": "已完成",
    "delivered_unverified": "已交付（未独立核验）",
    "failed": "未完成",
    "cancelled": "已取消",
    "budget_exhausted": "预算耗尽结束",
}


@dataclass
class TurnMeta:
    turn: object
    session_id: str
    prompt: str
    model_id: str
    running: bool = True


class _WorkBus(QObject):
    settled = Signal(int, object, object)  # ticket, result, error


class K32BackendController(QObject):
    readyChanged = Signal(bool, str)
    sessionsChanged = Signal(object)
    sessionSwitched = Signal(str, str, object, str, int)  # sid, title, turns, draft_text, cursor
    turnStarted = Signal(str, object, str, str)
    submitFailed = Signal(str, str)  # prompt, error_text
    turnViewUpdated = Signal(object, object)  # turn(HarnessTurn 实例), view
    execTierChanged = Signal(str)
    turnFinished = Signal(object, str, str)  # turn, sid, terminal_state
    stateNotice = Signal(str, bool)  # text, warn
    composerBusyChanged = Signal(bool)
    queueCountChanged = Signal(int)
    approvalPresented = Signal(object)
    approvalReceipt = Signal(str, bool)
    approvalError = Signal(str)
    questionPresented = Signal(object)
    questionReceipt = Signal(str, bool)
    questionError = Signal(str)
    sideShowResult = Signal(object)
    fishMembersChanged = Signal(object)
    modelLabelChanged = Signal(str)
    contextCompositionChanged = Signal(object)
    childNotice = Signal(str, bool)
    undoConfirmRequested = Signal(str)
    restoreApprovalBatch = Signal(object, object)
    requestOpenSettings = Signal(str)  # tab key（如 models / memory）

    def __init__(self, config, *, workspace: str | None = None, script: str | None = None,
                 approval: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self._workspace_override = workspace
        self._script_override = script
        self._approval_override = approval

        self._bus = _WorkBus(self)
        self._bus.settled.connect(self._on_work_settled, Qt.ConnectionType.QueuedConnection)
        self.restoreApprovalBatch.connect(self._on_restore_approval_batch, Qt.ConnectionType.QueuedConnection)
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="k32-harness")
        self._next_ticket = 0
        self._work_callbacks: dict[int, tuple] = {}
        self._closed = False

        self._assistant: HarnessAssistant | None = None
        self._assistant_lock = threading.Lock()
        self._client_ref = None
        self._approval_in_card = False
        self._approval_submitting_flag = False
        self._open_question_objs: dict[str, object] = {}
        self._undo_er = None
        self._undo_inflight = False
        self._last_wire_turn_by_session: dict[str, str] = {}
        self._restore_er_ref = None
        self._ready = False
        self._starting = False
        self._question_sub = None
        self._question_client = None
        self._sig_question = _QuestionSignalBus(self)
        self._sig_question.arrived.connect(self._on_question_event, Qt.ConnectionType.QueuedConnection)
        self._sig_view = _TurnSignalBus(self)
        self._sig_view.view.connect(self._on_turn_view, Qt.ConnectionType.QueuedConnection)
        self._sig_view.terminal.connect(self._on_turn_terminal, Qt.ConnectionType.QueuedConnection)
        self._sig_view.fault.connect(self._on_turn_fault, Qt.ConnectionType.QueuedConnection)

        self._session_id = self.new_session_id()
        self._active_turn = None
        self._active_meta: TurnMeta | None = None
        self._turn_metas: dict[object, TurnMeta] = {}
        self._preparing = False
        self._cancelling = False
        self._stop_requested = False
        self._queues: dict[str, list[tuple[str, list[str]]]] = {}
        self._session_titles: dict[str, str] = {}
        self._session_last_turn: dict[str, str] = {}
        self._loaded_turns: tuple = ()
        self._last_draft_text = ""
        self._catalog = None
        self._active_model_id = ""
        self._child_rows: tuple = ()
        self._task_canonical: dict[str, tuple] = {}
        self._child_parents: dict[str, tuple] = {}
        self._task_list_pending = False
        self._task_list_last_ts = 0.0
        self._pending_approval_cache: dict[str, object] = {}
        self._approvals_inflight: set[str] = set()
        self._approval_card_req = ""
        self._early_questions: list = []
        self._deferred_question_ids: set[str] = set()
        self._questions = SideQuestionController(
            self, resolve_target=self._resolve_side_target,
            show_result=lambda value: self.sideShowResult.emit(value))

        self.ensure_ready()

    # ---------------------------------------------------------------- worker infra
    def new_session_id(self) -> str:
        return f"k32-{uuid.uuid4().hex[:20]}"

    def submit_work(self, fn, on_ok=None, on_err=None) -> int:
        self._next_ticket += 1
        ticket = self._next_ticket
        self._work_callbacks[ticket] = (on_ok, on_err)
        executor = self._executor

        def run():
            try:
                val = fn()
                self._bus.settled.emit(ticket, val, None)
            except BaseException as exc:  # noqa: BLE001 - 原样交回 GUI 线程呈现真实错误
                self._bus.settled.emit(ticket, None, exc)

        try:
            executor.submit(run)
        except RuntimeError as exc:
            self._work_callbacks.pop(ticket, None)
            log.info("后台任务池已关闭：%s", exc)
        return ticket

    def _on_work_settled(self, ticket: int, value, error) -> None:
        pair = self._work_callbacks.pop(ticket, (None, None))
        if self._closed:
            return
        on_ok, on_err = pair
        if error is not None:
            if callable(on_err):
                on_err(error)
            else:
                self.stateNotice.emit(f"操作未完成：{error}", True)
        elif callable(on_ok):
            on_ok(value)

    # ---------------------------------------------------------------- assistant lifecycle
    def ensure_ready(self) -> None:
        if self._ready or self._starting or self._closed:
            return
        self._starting = True

        def work():
            assistant = self._ensure_assistant_sync()
            client = assistant.client()
            self._client_ref = client
            self._subscribe_questions_sync(client)
            return assistant.available(), assistant.unavailable_reason()

        self.submit_work(work, on_ok=self._on_ready_ok, on_err=self._on_ready_err)

    def _ensure_assistant_sync(self) -> HarnessAssistant:
        with self._assistant_lock:
            return self._ensure_assistant_locked_sync()

    def _ensure_assistant_locked_sync(self) -> HarnessAssistant:
        if self._assistant is None:
            kwargs = {}
            if self._workspace_override:
                kwargs["workspace"] = self._workspace_override
            if self._script_override:
                kwargs["script"] = self._script_override
            if self._approval_override:
                kwargs["approval"] = self._approval_override
            self._assistant = HarnessAssistant(self.config, **kwargs)
        return self._assistant

    def _subscribe_questions_sync(self, client) -> None:
        if self._question_client is client and self._question_sub is not None:
            return
        self._unsubscribe_questions_sync()
        subscribe = getattr(client, "subscribe", None)
        if callable(subscribe):
            def route(item):
                self._sig_question.arrived.emit(client, item)

            self._question_sub = subscribe(route)
            self._question_client = client

    def _unsubscribe_questions_sync(self):
        unsub, self._question_sub = self._question_sub, None
        self._question_client = None
        if callable(unsub):
            try:
                unsub()
            except Exception:  # noqa: BLE001 - 关闭阶段忽略退订失败
                pass

    def _on_ready_ok(self, result) -> None:
        self._starting = False
        available, reason = result
        self._ready = bool(available)
        if not self._ready and not reason:
            reason = "执行引擎不可用（未说明原因）"
        self.readyChanged.emit(self._ready, "" if self._ready else str(reason))
        if self._ready:
            self.refresh_sessions()
            self.refresh_model_catalog()
        self.refresh_workspace_labels()

    def _on_ready_err(self, error) -> None:
        self._starting = False
        self._ready = False
        self.readyChanged.emit(False, f"连接执行引擎失败：{error}")

    def refresh_workspace_labels(self) -> str:
        ws = str(self._workspace_override or (self._assistant.workspace if self._assistant is not None else "") or "")
        if not ws:
            ws = str(getattr(self.config, "dir", "") or "")
        return ws

    # ---------------------------------------------------------------- sessions & drafts
    def refresh_sessions(self) -> None:
        def work():
            assistant = self._assistant
            if assistant is not None and assistant.available():
                try:
                    return hs.discover(self.config, assistant, timeout=5.0)
                except Exception:  # noqa: BLE001 - 服务端发现失败回退本地索引缓存（纯缓存不冒充新数据）
                    log.info("session.list 发现失败，回退本地会话索引缓存", exc_info=True)
            return hs.list_sessions(self.config)

        self.submit_work(work, on_ok=lambda rows: self.sessionsChanged.emit(tuple(rows or ())))

    def _has_draft_sync(self, session_id: str) -> bool:
        try:
            r = draft_store_mod.DraftStore(self.config, str(session_id)).read()
            return bool(r.ok and r.draft is not None and r.draft.has_content())
        except Exception:  # noqa: BLE001 - 读不到草稿不显示草稿徽标
            return False

    def has_session_draft(self, session_id: str) -> bool:
        return self._has_draft_sync(session_id)

    def save_draft(self, text: str, cursor_pos: int = 0, session_id: str | None = None) -> None:
        sid = str(session_id or self._session_id)
        if not sid:
            return
        text = str(text or "")
        try:
            store = draft_store_mod.DraftStore(self.config, sid)
            if text.strip():
                w = store.write(text, cursor_pos=int(cursor_pos))
                if not getattr(w, "ok", True):
                    self.stateNotice.emit(f"草稿保存失败：{getattr(w, 'reason', '')}", True)
            else:
                store.clear()
        except Exception as exc:  # noqa: BLE001
            self.stateNotice.emit(f"草稿保存失败：{exc}", True)

    def _read_draft_sync(self, session_id: str) -> tuple[str, int]:
        try:
            r = draft_store_mod.DraftStore(self.config, str(session_id)).read()
            if r.ok and r.draft is not None:
                return str(r.draft.text or ""), int(getattr(r.draft, "cursor_pos", 0) or 0)
        except Exception:  # noqa: BLE001
            pass
        return "", 0

    def switch_session(self, target_sid: str, current_text: str = "", cursor_pos: int = 0) -> bool:
        target_sid = str(target_sid or "").strip()
        if not target_sid or target_sid == self._session_id:
            return False
        if self.is_busy():
            self.stateNotice.emit("当前回合还在运行，结束或停止后再切换会话", True)
            return False
        old_sid = self._session_id
        self.save_draft(current_text, cursor_pos, old_sid)
        self._session_id = target_sid
        self._cancel_incoming_for_switch(target_sid)
        self.submit_work(
            lambda: self._load_transcript_sync(target_sid),
            on_ok=lambda payload, s=target_sid: self._emit_session_loaded(s, payload),
            on_err=lambda exc, s=target_sid: self.stateNotice.emit(f"读取会话历史失败：{exc}", True),
        )
        return True

    def _cancel_incoming_for_switch(self, target_sid: str) -> None:
        self._deferred_question_ids.clear()
        self._pending_approval_cache.clear()
        self._child_rows = ()
        self._task_canonical.clear()
        self._child_parents.clear()
        self.fishMembersChanged.emit(())
        self.approvalPresented.emit(None)

    def _load_transcript_sync(self, sid: str):
        assistant = self._ensure_assistant_sync()
        from .harness_sessions import open_transcript

        page = open_transcript(assistant, sid, timeout=30.0)
        dtext, dpos = self._read_draft_sync(sid)
        title = self._session_titles.get(sid) or ""
        for m in hs.list_sessions(self.config):
            if m.session_id == sid and m.title:
                title = m.title
                break
        turns = tuple(getattr(page, "turns", ()) or ())
        if turns and turns[-1].user_text and not title:
            title = str(turns[-1].user_text)[:40]
        self._session_last_turn[sid] = str(getattr(turns[-1], "turn_id", "") or "") if turns else ""
        return title or "历史会话", turns, dtext, dpos

    def _emit_session_loaded(self, sid: str, payload) -> None:
        if sid != self._session_id or self._closed:
            return
        title, turns, dtext, dpos = payload
        self._loaded_turns = turns
        self.sessionSwitched.emit(sid, title, turns, dtext, dpos)

    def new_session(self, current_text: str = "", cursor_pos: int = 0) -> bool:
        if self.is_busy():
            self.stateNotice.emit("这一轮还在运行，结束或停止后再新建会话", True)
            return False
        self.save_draft(current_text, cursor_pos, self._session_id)
        self._session_id = self.new_session_id()
        self._loaded_turns = ()
        self._deferred_question_ids.clear()
        self._pending_approval_cache.clear()
        self._child_rows = ()
        self._task_canonical.clear()
        self._child_parents.clear()
        self.fishMembersChanged.emit(())
        self.approvalPresented.emit(None)
        self.sessionSwitched.emit(self._session_id, "新对话", (), "", 0)
        self.refresh_sessions()
        return True

    # ---------------------------------------------------------------- state & queue
    def is_busy(self) -> bool:
        return bool(self._preparing or self._active_turn is not None)

    def queue_count(self) -> int:
        return len(self._queues.get(self._session_id, ()))

    def clear_queue(self) -> None:
        self._queues[self._session_id] = []
        self.queueCountChanged.emit(0)

    # ---------------------------------------------------------------- turn submission
    def send_user_message(self, text: str, file_paths: list[str] | None = None) -> str:
        text = str(text or "").strip()
        files = [str(p) for p in (file_paths or ()) if str(p or "").strip()]
        if not text:
            self.stateNotice.emit("先输入一个任务或问题", False)
            return "empty"
        if self.is_busy():
            q = self._queues.setdefault(self._session_id, [])
            q.append((text, files))
            self.queueCountChanged.emit(len(q))
            self.stateNotice.emit(f"已加入排队（第 {len(q)} 条），当前回合终态后自动发送", False)
            return "queued"

        self._preparing = True
        self._last_submitting_text = text
        self._stop_requested = False
        self.composerBusyChanged.emit(True)
        self.stateNotice.emit("正在准备上下文并提交到 Harness…", False)
        sid = self._session_id

        def work():
            return self._submit_turn_sync(sid, text, files)

        self.submit_work(
            work,
            on_ok=self._on_submit_ok,
            on_err=lambda exc: self._on_submit_err(sid, exc),
        )
        return "started"

    def _submit_turn_sync(self, sid: str, text: str, files: list[str]):
        assistant = self._ensure_assistant_sync()
        if not assistant.available():
            raise RuntimeError(assistant.unavailable_reason() or "执行引擎不可用")
        self._ensure_assistant_client_ready(assistant)
        turn_id = f"turn-{uuid.uuid4().hex[:14]}"
        from types import SimpleNamespace

        from . import plan_mode as plan_mode_mod

        staged = attach_mod.stage(assistant.workspace, turn_id, files) if files else None
        if staged is not None and not staged.ok:
            raise RuntimeError("附件准备失败，未发送：" + "；".join(str(p) for p in staged.problems))
        pm_state = plan_mode_mod.state_of(self.config, sid)
        session_ref = SimpleNamespace(session_id=sid, messages=(), summary=None)
        context = context_mod.build(
            self.config,
            session=session_ref,
            user_text=text,
            files_text=staged.text_block() if staged is not None else "",
            files=staged.relative_paths() if staged is not None else (),
            images=attach_mod.image_candidates(staged.files) if staged is not None else (),
            plan_mode_text=plan_mode_mod.harness_instruction(pm_state),
        )
        holder = {}

        def on_view(v):
            self._sig_view.view.emit(holder.get("turn"), v)

        def on_terminal(v):
            self._sig_view.terminal.emit(holder.get("turn"), v)

        def on_fault(f):
            self._sig_view.fault.emit(holder.get("turn"), str(f or "执行连接故障（终态未确认）"))

        if self._stop_requested:
            raise _PreSubmitCancelled("已在提交前取消")

        turn = assistant.submit_turn(
            text, session_id=sid, turn_id=turn_id, nonce=turn_id,
            context=context, on_view=on_view, on_terminal=on_terminal,
            approval_decider=None, on_fault=on_fault, bind_schedule=False,
        )
        holder["turn"] = turn
        if self._stop_requested:
            raise _PreSubmitCancelled("已在提交前取消")

        self._client_ref = turn.client
        self._subscribe_questions_sync(turn.client)
        receipt = turn.submit()  # 后台 RPC；受理结果以真实回执为准
        if self._stop_requested:
            # 已写入 Harness：立刻发真实取消，仍跟踪它的真实终态（不丢弃、不假装没发生）。
            holder["cancel_immediately"] = True
        title = text.splitlines()[0][:36] if text.splitlines() else text[:36]
        try:
            hs.note_session(self.config, sid, title=title, state=hs.STATE_RUNNING, source="harness")
        except Exception:  # noqa: BLE001 - 索引缓存失败不冒充回合失败
            log.info("会话索引登记失败（不影响已提交回合）", exc_info=True)
        model_id = str(self._active_model_id or "")
        return turn, sid, text, model_id, holder, receipt

    def _ensure_assistant_client_ready(self, assistant) -> None:
        _ = assistant.client()

    def _on_submit_ok(self, payload) -> None:
        if self._closed:
            return
        turn, sid, text, model_id, holder, _receipt = payload
        self._preparing = False
        self._turn_metas[turn] = TurnMeta(turn, sid, text, model_id, running=True)
        if sid == self._session_id:
            self._child_rows = ()
            self._task_canonical.clear()
            self._child_parents.clear()
            self.fishMembersChanged.emit(())
            self._active_turn = turn
            self._active_meta = self._turn_metas[turn]
            self._cancelling = False
            self.modelLabelChanged.emit(model_id or self._active_model_id or "默认模型")
            self.turnStarted.emit(sid, turn, text, model_id)
            self.composerBusyChanged.emit(True)
            self.stateNotice.emit("已提交到 Harness，正在执行…", False)
            turn.start()
            if holder.get("cancel_immediately") or self._stop_requested:
                self.stop_turn()
        else:
            # 提交期间会话被切换（理论上 busy 挡住了切换，防御性处理）：真实取消该回合并跟踪终态
            turn.start()
            self.submit_work(lambda t=turn: t.cancel(reason="session_switched"))

    def _on_submit_err(self, sid: str, error: BaseException) -> None:
        if isinstance(error, _PreSubmitCancelled):
            self._pre_submit_cancel_cleanup()
            return
        self._preparing = False
        self._stop_requested = False
        if self._active_turn is None:
            self.composerBusyChanged.emit(False)
        self.stateNotice.emit(f"提交失败：{error}", True)
        self.submitFailed.emit(str(getattr(self, '_last_submitting_text', '') or ''), str(error))
        self.refresh_sessions()

    def _pre_submit_cancel_cleanup(self):
        self._preparing = False
        self._stop_requested = False
        if self._active_turn is None:
            self.composerBusyChanged.emit(False)
        self.stateNotice.emit("已在提交前取消，未发起模型回合", False)

    def stop_turn(self) -> None:
        self._stop_requested = True
        if self._preparing and self._active_turn is None:
            # worker 检查 _stop_requested 在 submit 前抛 _PreSubmitCancelled；若已进 submit RPC 则由 _on_submit_ok 补取消
            self.stateNotice.emit("正在取消这次提交…", False)
            return
        turn = self._active_turn
        if turn is None:
            self.stateNotice.emit("当前没有在运行的回合", False)
            return
        if self._cancelling:
            return
        self._cancelling = True
        self.stateNotice.emit("已发送停止请求，等待回合终态（取消不是终态）…", False)
        self.submit_work(lambda: turn.cancel(reason="user_stop"), on_err=lambda exc: self._on_cancel_err(exc))

    def _on_cancel_err(self, exc) -> None:
        self._cancelling = False
        self.stateNotice.emit(f"停止请求未送达：{exc}", True)

    # ---------------------------------------------------------------- turn callbacks (GUI thread)
    def _on_turn_view(self, turn, view) -> None:
        if self._closed or turn is None or view is None:
            return
        meta = self._turn_metas.get(turn)
        sid = meta.session_id if meta is not None else str(getattr(view, "session_id", "") or "")
        wtid = str(getattr(view, "turn_id", "") or "")
        if wtid:
            self._last_wire_turn_by_session[sid] = wtid
        is_running_now = not bool(getattr(view, "terminal_state", ""))
        if is_running_now and turn is self._active_turn and str(getattr(turn, "harness_turn_id", "") or ""):
            early, self._early_questions = self._early_questions, []
            for c, q in early:
                if c is turn.client:
                    self._deliver_if_turn_matches(turn, q)
        if sid != self._session_id:
            return
        is_running = is_running_now
        if meta is not None:
            meta.running = is_running
        body = str(getattr(view, "answer_text", "") or "")
        status = str(getattr(view, "summary", "") or "") or ("正在执行…" if is_running else "")
        self._view_dispatch(turn, body, status, is_running, False, view)

    def _view_dispatch(self, turn, body, status, is_running, failed, view) -> None:
        self._last_view_for_turn = getattr(self, "_last_view_for_turn", {})
        self._last_view_for_turn[turn] = view
        self.turnViewUpdated.emit(turn, view)
        if is_running:
            tools = tuple(getattr(view, "tools", ()) or ())
            tools_total = int(getattr(view, "tools_total", len(tools)) or 0)
            self._update_fish(turn, view, tools, tools_total)
            comp = cr.from_usage_block(getattr(view, "usage", None)) or cr.composition_in(getattr(view, "usage", None))
            self.contextCompositionChanged.emit(comp)
            pending = tuple(getattr(view, "pending_approvals", ()) or ())
            self._sync_approvals(turn, pending)
        else:
            tools = tuple(getattr(view, "tools", ()) or ())
            self._update_fish(turn, view, tools, int(getattr(view, "tools_total", len(tools)) or 0))
            comp = cr.from_usage_block(getattr(view, "usage", None)) or cr.composition_in(getattr(view, "usage", None))
            self.contextCompositionChanged.emit(comp)

    def _on_turn_terminal(self, turn, view) -> None:
        if turn is None:
            return
        meta = self._turn_metas.get(turn)
        sid = meta.session_id if meta is not None else (self._active_meta.session_id if self._active_meta else self._session_id)
        if meta is not None:
            meta.running = False
        term_state = str(getattr(view, "terminal_state", "") or "completed")
        self._last_view_for_turn = getattr(self, "_last_view_for_turn", {})
        self._last_view_for_turn[turn] = view

        if turn is self._active_turn:
            self._active_turn = None
            self._cancelling = False
            self._stop_requested = False
        self._deferred_question_ids.clear()
        self._open_question_objs.clear()
        self.composerBusyChanged.emit(self.is_busy())
        self.stateNotice.emit(
            str(getattr(view, "summary", "") or TERMINAL_STATUS_FALLBACK.get(term_state, term_state)),
            term_state == hp.TERMINAL_FAILED,
        )
        self.turnFinished.emit(turn, sid, term_state)
        self.refresh_sessions()
        self._flush_deferred_session_ready(sid)

    def _flush_deferred_session_ready(self, sid: str) -> None:
        self._drain_queue(sid)

    def _drain_queue(self, sid: str) -> None:
        if self.is_busy() or self._closed:
            return
        q = self._queues.get(sid, [])
        if not q or sid != self._session_id:
            return
        text, files = q.pop(0)
        self.queueCountChanged.emit(len(q))
        self.send_user_message(text, files)

    def _on_turn_fault(self, turn, fault_text: str) -> None:
        meta = self._turn_metas.get(turn)
        sid = meta.session_id if meta is not None else self._session_id
        if sid != self._session_id:
            return
        self.stateNotice.emit(f"执行连接异常（终态未确认）：{fault_text}", True)
        if turn is self._active_turn:
            self._active_turn = None
            self._preparing = False
            self._cancelling = False
            self.composerBusyChanged.emit(False)
            self._drain_queue(sid)

    # ---------------------------------------------------------------- approvals
    def _sync_approvals(self, turn, pending: tuple) -> None:
        fresh = [p for p in pending if str(getattr(p, "request_id", "")) not in self._approvals_inflight]
        for p in fresh:
            self._pending_approval_cache[str(getattr(p, "request_id", ""))] = p
        current_req = self._approval_card_req
        if fresh:
            first = fresh[0]
            rid = str(getattr(first, "request_id", ""))
            if rid != current_req or not self._approval_in_card:
                self._approval_card_req = rid
                self.approvalPresented.emit(first)
        else:
            if current_req and not self._approval_submitting_flag:
                self._approval_card_req = ""
                self.approvalPresented.emit(None)

    def mark_approval_card_state(self, req_id: str, in_card: bool, submitting: bool = False) -> None:
        self._approval_card_req = req_id
        self._approval_in_card = in_card
        self._approval_submitting_flag = submitting

    def answer_approval(self, request_id: str, decision: str) -> None:
        if decision not in ("allow", "deny"):
            return
        rid = str(request_id or "")
        turn = self._active_turn
        candidates = [turn] if turn is not None else []
        candidates.extend(t for t in self._turn_metas if t not in candidates)
        target_turn = next(
            (t for t in candidates if rid in getattr(t, "_seen_approvals", {})), None)
        self._approvals_inflight.add(rid)
        self._approval_submitting_flag = True

        def work():
            if target_turn is not None:
                return target_turn.approve(rid, decision)
            raise RuntimeError("找不到这条审批的回合内请求登记（已过期或不属于本窗口），未盲目重发")

        self.submit_work(work, on_ok=lambda res, d=decision: self._on_approval_result(rid, d, res),
                         on_err=lambda exc, r=rid: self._on_approval_error(r, exc))

    def _on_approval_result(self, rid: str, decision: str, res) -> None:
        self._approvals_inflight.discard(rid)
        self._approval_submitting_flag = False
        resolved = bool(getattr(res, "resolved", False))
        late = bool(getattr(res, "late", False))
        turn_ended = bool(getattr(res, "turn_ended", False))
        audit_only = bool(getattr(res, "audit_only", False))
        if resolved and not late:
            label = "已允许这一次" if decision == "allow" else "已拒绝"
            if audit_only:
                label += "（审计记录）"
            self.approvalReceipt.emit(label, True)
        else:
            why = "审批已过期" if late else ("回合已结束，审批未生效" if turn_ended else "服务端未确认本次答复生效")
            self.approvalReceipt.emit(f"审批未生效：{why}", False)

    def _on_approval_error(self, rid: str, exc) -> None:
        self._approvals_inflight.discard(rid)
        self._approval_submitting_flag = False
        self.approvalError.emit(str(exc))

    # ---------------------------------------------------------------- questions
    def _on_question_event(self, client, q) -> None:
        if self._closed or not isinstance(q, object) or not hasattr(q, "question_id"):
            return
        turn = self._active_turn
        if turn is None or getattr(turn, "client", None) is not client:
            return
        t_hid = str(getattr(turn, "harness_turn_id", "") or "")
        if not t_hid:
            self._early_questions.append((client, q))
            return
        self._deliver_if_turn_matches(turn, q)

    def _deliver_if_turn_matches(self, turn, q) -> None:
        try:
            route_turn = str(getattr(q.route_identity, "turn_id", "") or "")
        except Exception:  # noqa: BLE001
            route_turn = ""
        t_hid = str(getattr(turn, "harness_turn_id", "") or "")
        if route_turn and t_hid and route_turn != t_hid:
            return
        qid = str(getattr(q, "question_id", "") or "")
        self._open_question_objs[qid] = q
        if qid in self._deferred_question_ids:
            self.stateNotice.emit("有一条模型提问已暂收起，可点输入台上方的「待回答提问」条重新展开", False)
            return
        self.questionPresented.emit(q)

    def defer_question(self, question_id: str) -> None:
        qid = str(question_id or "")
        if qid:
            self._deferred_question_ids.add(qid)

    def reopen_deferred_questions(self) -> None:
        turn = self._active_turn
        if turn is None:
            return
        # 重新从最近视图里找不到提问（提问走通知不走 Projection），暂存最近一次提问对象
        pending_objs = getattr(self, "_open_question_objs", {})
        for qid in list(self._deferred_question_ids):
            q = pending_objs.get(qid)
            if q is not None:
                self._deferred_question_ids.discard(qid)
                self.questionPresented.emit(q)

    def answer_question(self, q, answer: str) -> None:
        text = str(answer or "").strip()
        if not text or self._active_turn is None:
            self.questionError.emit("当前没有正在等待的提问或回答为空，未发送")
            return
        turn = self._active_turn
        self.stateNotice.emit("正在提交提问回答…", False)

        def work():
            res = turn.client.respond_question(q, text)
            return res

        def ok(res):
            resolved = bool(getattr(res, "resolved", False))
            late = bool(getattr(res, "late", False))
            qid = str(getattr(q, "question_id", "") or "")
            if resolved and not late:
                self._deferred_question_ids.discard(qid)
                self.questionReceipt.emit("已提交回答", True)
            else:
                self.questionReceipt.emit("回答未生效：该提问已结束、已过期或已被回答", False)

        self.submit_work(work, on_ok=ok, on_err=lambda exc: self.questionError.emit(str(exc)))

    # ---------------------------------------------------------------- side question (/btw)
    def _resolve_side_target(self):
        assistant = self._assistant
        if assistant is None or not self._ready:
            return None, "旁路问答尚未连接执行引擎"
        sid = str(self._session_id or "").strip()
        if not sid:
            return None, "旁路问答需要一个会话上下文（可先发一句主会话消息）"
        branch = str(getattr(assistant, "branch_id", "") or "") if hasattr(assistant, "branch_id") else ""
        return SideQuestionTarget(assistant, sid, branch), ""

    def ask_side_question(self, question: str) -> bool:
        q = str(question or "").strip()
        if not q:
            return False
        if self._assistant is None and not self._ready:
            self.ensure_ready()
        return bool(self._questions.ask(q))

    def cancel_side_question(self) -> None:
        self._questions.cancel()

    def side_pending(self) -> bool:
        return bool(self._questions.pending())

    def shutdown_side(self) -> None:
        self._questions.shutdown()

    # ---------------------------------------------------------------- fish / child tasks
    def _update_fish(self, turn, view, tools, tools_total: int) -> None:
        tools_all = tuple(getattr(view, "tools_all", ()) or tools or ())
        parent_terminal = bool(getattr(view, "terminal_state", ""))
        parent_turn = str(getattr(view, "turn_id", "") or getattr(turn, "harness_turn_id", "") or "")
        folded = tt.fold(tools_all, parent_terminal=parent_terminal)
        for r in folded:
            if r.task_id and parent_turn:
                self._child_parents[r.task_id] = (turn.identity, parent_turn)
        structured = self._task_canonical.get(parent_turn)
        if structured is not None:
            known_ids = {r.task_id for r in structured if r.task_id}
            fresh_only = tuple(r for r in folded if r.task_id and r.task_id not in known_ids)
            rows = tt.reconcile(structured, previous=tuple(self._child_rows) + fresh_only,
                                parent_terminal=parent_terminal)
            if not rows and not folded and parent_terminal:
                rows = ()
        else:
            rows = tt.supplement(
                folded, previous=tuple(self._child_rows),
                structured=(), parent_terminal=parent_terminal)
        if not rows and parent_terminal and not folded and not self._task_canonical.get(parent_turn):
            rows = ()
        if tuple(rows) != self._child_rows:
            self._child_rows = tuple(rows)
            self.fishMembersChanged.emit(self._child_rows)
        self._maybe_fetch_task_list(turn, parent_turn, tools_all, parent_terminal=parent_terminal)

    def _maybe_fetch_task_list(self, turn, parent_turn: str, tools_all: tuple, *,
                               parent_terminal: bool = False) -> None:
        import time

        has_task_tools = any(str(getattr(t, "tool_name", "") or "").startswith("task.") for t in tools_all)
        if not has_task_tools or not parent_turn or self._task_list_pending:
            return
        now = time.monotonic()
        if not parent_terminal and now - self._task_list_last_ts < 0.9:
            return
        self._task_list_pending = True
        self._task_list_last_ts = now
        identity = turn.identity
        client = turn.client

        def ok(tl):
            self._task_list_pending = False
            if self._closed:
                return
            children = tuple(getattr(tl, "children", ()) or ())
            self._task_canonical[parent_turn] = children
            # 用最新结构化列表重折
            previous = tuple(self._child_rows)
            child_ids = {
                str(c.get("taskId") or c.get("task_id") or "") if isinstance(c, dict)
                else str(getattr(c, "task_id", "") or "")
                for c in children
            }
            fresh_only = tuple(
                r for r in tt.fold(tools_all, parent_terminal=parent_terminal)
                if r.task_id and r.task_id not in child_ids)
            rows = tt.reconcile(children, previous=previous + fresh_only, parent_terminal=parent_terminal)
            self._child_rows = tuple(rows)
            for r in rows:
                if r.task_id:
                    self._child_parents.setdefault(r.task_id, (identity, parent_turn))
            self.fishMembersChanged.emit(self._child_rows)

        self.submit_work(
            lambda: client.list_tasks(identity, turn_id=parent_turn, timeout=8.0),
            on_ok=ok,
            on_err=lambda exc: self._on_task_list_err(exc),
        )

    def _on_task_list_err(self, exc) -> None:
        self._task_list_pending = False
        log.debug("task.list 读取失败（保留已知子任务事实，不改口）: %s", exc)

    def cancel_child_task(self, task_id: str) -> None:
        tid = str(task_id or "").strip()
        basis = self._child_parents.get(tid)
        turn = self._active_turn
        client = turn.client if turn is not None else self._client_ref
        if not tid or basis is None:
            self.childNotice.emit("无法确认这个子任务的父回合归属，未发送停止请求", True)
            return
        identity, parent_turn = basis

        def ok(outcome):
            txt = str(getattr(outcome, "row_text", "") or getattr(outcome, "note", "") or "已处理停止请求")
            accepted = bool(getattr(outcome, "accepted", False))
            self.childNotice.emit(txt, not accepted)

        self.submit_work(
            lambda: client.cancel_child(identity, tid, turn_id=parent_turn, reason="user_stop_child"),
            on_ok=ok,
            on_err=lambda exc: self.childNotice.emit(f"子任务停止请求失败：{exc}", True),
        )

    def stop_all_children(self, task_ids: list[str]) -> None:
        ids = [str(t) for t in (task_ids or ()) if str(t or "").strip()]
        if not ids:
            return
        turn = self._active_turn
        client = turn.client if turn is not None else self._client_ref
        bases = [(tid, self._child_parents.get(tid)) for tid in ids]
        bases = [(tid, b) for tid, b in bases if b is not None]

        def work():
            accepted = 0
            refused = 0
            for tid, (identity, parent_turn) in bases:
                try:
                    out = client.cancel_child(identity, tid, turn_id=parent_turn, reason="user_stop_child")
                    if getattr(out, "accepted", False):
                        accepted += 1
                    else:
                        refused += 1
                except Exception:  # noqa: BLE001
                    refused += 1
            return accepted, refused

        self.submit_work(
            work,
            on_ok=lambda r: self.childNotice.emit(
                f"已发送停止请求：{r[0]} 个已受理" + (f"，{r[1]} 个被拒或未接受（以行状态为准）" if r[1] else "；等待终态投影确认"),
                r[1] > 0),
            on_err=lambda exc: self.childNotice.emit(f"批量停止请求失败：{exc}", True),
        )

    # ---------------------------------------------------------------- compact & context
    def compact_context(self) -> None:
        if self.is_busy():
            self.stateNotice.emit("这一轮还在运行，结束后再压缩上下文", True)
            return
        assistant = self._assistant
        if assistant is None or not self._ready:
            self.stateNotice.emit("执行引擎未连接，无法压缩上下文", True)
            return
        sid = self._session_id
        self.stateNotice.emit("正在后台请求 Harness 压缩上下文…", False)

        def ok(res):
            st = str(getattr(res, "status", "") or "")
            reason = str(getattr(res, "reason", "") or "")
            txt = f"上下文压缩结果：{st}" + (f"（{reason}）" if reason else "")
            self.stateNotice.emit(txt, st not in ("completed", "empty"))

        self.submit_work(
            lambda: assistant.compact_session(sid),
            on_ok=ok,
            on_err=lambda exc: self.stateNotice.emit(f"上下文压缩未完成：{exc}", True),
        )

    # ---------------------------------------------------------------- model catalog & CAS switch
    def _cas_client(self):
        from .ai_settings_client import AiSettingsClient

        assistant = self._assistant or self._ensure_assistant_sync()
        client = assistant.client()
        return client, AiSettingsClient(client, config=self.config)

    def refresh_model_catalog(self) -> None:
        from .model_switch_service import ModelSwitchService

        def work():
            assistant = self._assistant or self._ensure_assistant_sync()
            client = assistant.client()
            svc = ModelSwitchService(client, config=self.config)
            return svc.load()

        self.submit_work(work, on_ok=self._on_catalog_loaded, on_err=lambda exc: None)

    def _on_catalog_loaded(self, catalog) -> None:
        self._catalog = catalog
        model_id = str(getattr(catalog, "current_model_id", "") or "")
        self._active_model_id = model_id
        self.modelLabelChanged.emit(model_id or "选择默认模型")

    def model_menu_items(self) -> list[tuple[str, str, str]]:
        """返回 [(connection_id, model_id, label)] 真实目录选项（供 GUI 菜单构建）。"""
        cat = self._catalog
        if cat is None:
            return []
        out = []
        for conn in getattr(cat, "connections", ()):
            cid = str(conn.get("connectionId") or "")
            models = conn.get("models") or []
            for m in models:
                mid = m.get("id") if isinstance(m, dict) else str(m)
                mid = str(mid or "")
                if not mid:
                    continue
                label = f"{mid}  ·  {cid}" if len(cat.connections) > 1 else mid
                out.append((cid, mid, label))
        return out

    def current_model_pair(self) -> tuple[str, str]:
        cat = self._catalog
        if cat is None:
            return "", ""
        return str(getattr(cat, "current_connection_id", "") or ""), str(getattr(cat, "current_model_id", "") or "")

    def switch_model(self, model_id: str, connection_id: str | None = None) -> None:
        from .ai_settings_entry import mirror_provider
        from .model_switch_service import ModelSwitchService

        mid = str(model_id or "").strip()
        if not mid:
            return
        model_id_arg = mid
        conn_arg = connection_id

        def work():
            assistant = self._assistant or self._ensure_assistant_sync()
            client = assistant.client()
            svc = ModelSwitchService(client, config=self.config)
            outcome = svc.switch(model_id_arg, connection_id=conn_arg)
            if outcome.committed:
                mirror_provider(self.config, outcome.document)
            return outcome

        self.submit_work(work, on_ok=self._on_model_switched, on_err=lambda exc: self.stateNotice.emit(f"模型切换失败：{exc}", True))

    def _on_model_switched(self, outcome) -> None:
        if not outcome.committed:
            self.stateNotice.emit(outcome.message or "模型没有切换", True)
            return
        self._active_model_id = str(outcome.model_id or "")
        self.modelLabelChanged.emit(self._active_model_id)
        self.stateNotice.emit(f"已切换为 {self._active_model_id} · 下一轮提问生效", False)
        self.refresh_model_catalog()

    def set_execution_tier(self, tier: str) -> None:
        from .harness_session import EXEC_TIER_LABELS, EXEC_TIERS

        if tier not in EXEC_TIERS:
            self.stateNotice.emit(f"不认识的执行档：{tier}，未修改", True)
            return
        old_value = config_get(self.config, EXEC_TIER_CONFIG_KEY, exec_tier(self.config))

        def work():
            try:
                self.config.set(EXEC_TIER_CONFIG_KEY, tier)
                self.config.save()
                if self._assistant is not None and self._ready:
                    self._assistant.apply_capability_policy()
                return True
            except Exception:
                self.config.set(EXEC_TIER_CONFIG_KEY, old_value)
                raise

        def ok_written(_):
            self.execTierChanged.emit(tier)
            self.stateNotice.emit(
                f"执行权限已切换为：{EXEC_TIER_LABELS.get(tier, tier)}（写真实执行档配置）",
                tier == "host-auto")

        self.submit_work(
            work,
            on_ok=ok_written,
            on_err=lambda exc: self.stateNotice.emit(f"执行权限写入失败，已回滚内存设置：{exc}", True),
        )

    # ---------------------------------------------------------------- rewind / undo & exec config
    def undo_precheck(self) -> None:
        if self.is_busy():
            self.stateNotice.emit("这一轮还在运行，结束后再撤回文件改动", True)
            return
        if self._undo_inflight:
            self.stateNotice.emit("上一次撤回还在后台等待终态，请稍候", True)
            return
        sid = self._session_id
        turn = self._active_turn
        for meta in reversed(list(self._turn_metas.values())):
            if meta.session_id == sid and not meta.running:
                turn = meta.turn
                break
        if turn is None:
            self.stateNotice.emit("当前会话还没有可定位的上一轮，暂无法核对撤回记录", True)
            return
        client = self._client_ref or getattr(turn, "client", None)
        wtid = self._last_wire_turn_by_session.get(sid) or str(getattr(turn, "harness_turn_id", "") or "")
        if client is None or not wtid:
            self.stateNotice.emit("上一轮线上 turnId 或引擎连接尚未确认，无法定位撤回记录", True)
            return

        def work():
            er = ExecutionRewind(client, turn.identity, wtid, self._undo_approval_bridge)
            changes = tuple(er.changes())
            return er, changes

        self.submit_work(work, on_ok=self._on_undo_precheck_ok, on_err=lambda exc: self.stateNotice.emit(f"撤回预检失败：{exc}", True))

    def _on_undo_precheck_ok(self, payload) -> None:
        er, changes = payload
        restorable = [c for c in changes if getattr(c, "restorable", False) and str(getattr(c, "path", "") or "")]
        if not restorable:
            reason = str(getattr(changes[0], "reason", "") if changes else "") or "这一轮没有可撤回的文件改动"
            self.stateNotice.emit(reason, True)
            return
        self._undo_er = er
        paths_txt = "、".join(str(c.path) for c in restorable[:3])
        more = f" 等 {len(restorable)} 处" if len(restorable) > 3 else ""
        self.undoConfirmRequested.emit(f"撤回最近一轮对 {paths_txt}{more} 的文件改动？仅恢复本轮写入前内容，外部变动核对不过会拒绝覆盖。")

    def undo_execute(self) -> None:
        er = self._undo_er
        if er is None or self._undo_inflight:
            return
        self._undo_inflight = True
        self.stateNotice.emit("正在后台执行 Harness 恢复回合，等待真实终态…", False)
        self.submit_work(er.restore, on_ok=self._on_undo_restore_done, on_err=lambda exc: self._on_undo_restore_err(exc))

    def _on_undo_restore_done(self, rep) -> None:
        self._undo_inflight = False
        self._undo_er = None
        self._restore_er_ref = None
        changed = int(getattr(rep, "changed", 0) or 0)
        already = int(getattr(rep, "already", 0) or 0)
        refused = int(getattr(rep, "refused", 0) or 0)
        reason = str(getattr(rep, "reason", "") or "")
        if refused == 0 and (changed > 0 or already > 0):
            self.stateNotice.emit(f"撤回已完成：恢复 {changed} 个文件，{already} 个已是原状（已核对恢复回合终态）", False)
        else:
            self.stateNotice.emit(f"撤回未完成：恢复 {changed}、已是原状 {already}、未恢复 {refused}" + (f" · {reason}" if reason else ""), True)

    def _on_undo_restore_err(self, exc) -> None:
        self._undo_inflight = False
        self._undo_er = None
        self._restore_er_ref = None
        self.stateNotice.emit(f"撤回执行异常：{exc}", True)

    def _undo_approval_bridge(self, er, pending) -> None:
        self.restoreApprovalBatch.emit(er, tuple(pending or ()))

    def _on_restore_approval_batch(self, er, pending: tuple) -> None:
        if self._closed:
            return
        self._restore_er_ref = er if pending else None
        if pending:
            for p in pending:
                # PendingApproval 形态包装：ExecutionRewind.pending 是 ApprovalRequest
                from types import SimpleNamespace

                view = SimpleNamespace(
                    request_id=getattr(p, "request_id", ""),
                    summary=getattr(p, "summary", "") or "恢复回合请求授权",
                    child_task="恢复回合",
                )
                self._pending_approval_cache[str(view.request_id)] = p
                self.approvalPresented.emit(view)
                break
        else:
            self.approvalPresented.emit(None)

    def undo_active_restore_pending(self) -> bool:
        return self._restore_er_ref is not None

    def answer_restore_approval(self, request_id: str, decision: str) -> None:
        er = self._restore_er_ref
        rid = str(request_id or "")
        if er is None:
            self.approvalError.emit("恢复回合已结束，无法提交审批")
            return

        def work():
            er.approve(rid, decision)
            return decision

        self.submit_work(
            work,
            on_ok=lambda _: self.approvalReceipt.emit("已提交恢复审批答复（等待恢复回合继续）", True),
            on_err=lambda exc: self.approvalError.emit(str(exc)))

    def cancel_undo(self) -> None:
        if self._undo_er is not None:
            self._undo_er.cancel_requested = True
            self.stateNotice.emit("已请求取消正在进行的撤回恢复（以恢复回合终态为准）", False)

    def acquire_assistant_for_records(self, cancel=None):
        assistant = self._ensure_assistant_sync()
        client = assistant.client()
        self._client_ref = client
        return assistant

    def set_send_shortcut_from_config(self) -> str:
        val = config_get(self.config, "chat_send_with_ctrl_enter", None)
        if val is None:
            val = config_get(self.config, "assistant_send_shortcut", "")
        return "ctrl_enter" if val in (True, "ctrl_enter") else "enter"

    def close_backend(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._work_callbacks.clear()
        try:
            self.cancel_undo()
            self._questions.shutdown()
        except Exception:  # noqa: BLE001
            pass
        assistant = self._assistant
        self._assistant = None
        self._unsubscribe_questions_sync()
        self._executor.shutdown(wait=False, cancel_futures=True)

        def close_assistant():
            if assistant is not None:
                try:
                    assistant.close()
                except Exception:  # noqa: BLE001
                    log.info("关闭 HarnessAssistant 异常已忽略", exc_info=True)

        if assistant is not None:
            threading.Thread(target=close_assistant, name="k32-assistant-close", daemon=True).start()


class _QuestionSignalBus(QObject):
    arrived = Signal(object, object)


class _TurnSignalBus(QObject):
    view = Signal(object, object)
    terminal = Signal(object, object)
    fault = Signal(object, object)


class _PreSubmitCancelled(RuntimeError):
    pass


def config_get(config, key: str, default=None):
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except TypeError:
            try:
                return getter(key)
            except Exception:  # noqa: BLE001
                return default
    return default
