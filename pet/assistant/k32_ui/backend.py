# -*- coding: utf-8 -*-
"""K3.2 恢复版工作台的真实后端桥（无模拟时钟、无本地假会话/假答案/假终态）。

线程纪律：所有阻塞 RPC / 启动进程 / 读写索引都在短命 worker 线程池执行；
结果只经 Qt `Signal`（跨线程自动排队）投递回 GUI 线程；worker 绝不触碰 QWidget。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from PySide6.QtCore import QObject, QThread, Qt, Signal

from .. import (
    context_ring as cr,
    draft_store as draft_store_mod,
    harness_attachments as attach_mod,
    harness_context as context_mod,
    harness_projection as hp,
    harness_sessions as hs,
    harness_steer_plan as steer_plan_mod,
    task_tree as tt,
)
from ..harness_session import (
    APPROVAL_ACK_CONFIRMED,
    ApprovalAck,
    HarnessAssistant,
    session_token,
)
from ..harness_rewind import ExecutionRewind
from ..side_question_wiring import SideQuestionController, SideQuestionTarget

log = logging.getLogger(__name__)

IMAGE_ONLY_PROMPT = "请查看这张图片，准确写出图中的文字标识并简要描述画面。"

RECOVERY_SCRIPT_SPEC = {
    "providerId": "config-recovery",
    "modelId": "config-only",
    "limits": {"contextWindow": 4096, "maxOutputTokens": 1024},
    "turns": [],
}

BUSY_STATES_TEXT = "这一轮还在运行：普通消息会排队，旁路 /btw 可并行提问"
TERMINAL_STATUS_FALLBACK = {
    "completed": "已答复",
    "delivered_unverified": "已答复",
    "failed": "未完成",
    "cancelled": "已取消",
    "budget_exhausted": "达到预算上限后结束",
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
    submitFailed = Signal(str, str, object, str)  # prompt, error_text, staged_source_files, restore_text
    turnViewUpdated = Signal(object, object)  # turn(HarnessTurn 实例), view
    execTierChanged = Signal(str)
    turnFinished = Signal(object, str, str)  # turn, sid, terminal_state
    stateNotice = Signal(str, bool)  # text, warn
    steerResult = Signal(bool, str, str)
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
    draftFlagsChanged = Signal(object)
    catalogChanged = Signal(object)
    searchResultsReady = Signal(str, object)
    searchFailed = Signal(str, str)
    workspaceSwitched = Signal(bool, str)
    queueRestored = Signal(object)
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
        self._recovery_lock = threading.RLock()
        self._recovery_assistant = None
        self._recovery_client = None
        self._recovery_script_dir = None
        self._client_ref = None
        self._approval_in_card = False
        self._approval_submitting_flag = False
        self._open_question_objs: dict[str, object] = {}
        self._undo_er = None
        self._undo_inflight = False
        self._last_wire_turn_by_session: dict[str, str] = {}
        self._last_view_for_turn: dict = {}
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
        self._fish_client = None
        self._batch_spawn_maps: dict[str, dict[str, str]] = {}
        self._batch_spawn_inflight: set[str] = set()
        self._batch_spawn_attempted: set[str] = set()
        self._batch_spawn_generation = 0
        self._task_canonical: dict[str, tuple] = {}
        self._child_parents: dict[str, tuple] = {}
        self._task_list_pending = False
        self._task_list_last_ts = 0.0
        self._pending_approval_cache: dict[str, object] = {}
        self._approvals_inflight: set[str] = set()
        self._approval_card_req = ""
        self._early_questions: list = []
        self._deferred_question_ids: set[str] = set()
        self._draft_flags: dict[str, bool] = {}
        self._draft_cache: dict[str, tuple[str, int]] = {}
        self._draft_seq: dict[str, int] = {}
        self._draft_lock = threading.Lock()
        self._searcher = None
        self._searcher_lock = threading.Lock()
        self._questions = SideQuestionController(
            self, resolve_target=self._resolve_side_target,
            show_result=lambda value: self.sideShowResult.emit(value))

        self.ensure_ready()

    # ---------------------------------------------------------------- worker infra
    def new_session_id(self) -> str:
        return session_token(uuid.uuid4().hex[:24])

    def live_client(self):
        """返回当前助手代次真正可用的 client；没有时抛异常而不是返回已关闭缓存引用。"""
        assistant = self._assistant
        if assistant is not None:
            client = assistant.client()
            self._client_ref = client
            return client
        client = self._client_ref
        if client is None:
            raise RuntimeError("执行引擎连接尚未建立")
        return client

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
    def _healthy_main_client(self):
        from ..harness_config import client_usable

        if not self._ready or self._closed or self._assistant is None:
            return None
        assistant = self._assistant
        try:
            if not assistant.available() or str(assistant.submit_refusal() or "").strip():
                return None
            client = self.live_client()
        except Exception:
            return None
        return client if client_usable(client) else None

    def config_client(self):
        """模型设置的配置 RPC client：主引擎健康复用 live_client，否则用独立 script 恢复服务。"""
        main_client = self._healthy_main_client()
        if main_client is not None:
            self.release_recovery_service()
            return main_client
        with self._recovery_lock:
            if self._closed:
                raise RuntimeError("面板已关闭，无法读取配置服务")
            if self._starting:
                if QThread.currentThread() is self.thread():
                    raise RuntimeError("执行引擎正在连接中，配置服务稍后重试")
                deadline = time.monotonic() + 20.0
                while self._starting and time.monotonic() < deadline and not self._closed:
                    time.sleep(0.05)
            main_client = self._healthy_main_client()
            if main_client is not None:
                self._close_recovery_locked()
                return main_client
            if self._starting:
                raise RuntimeError("执行引擎正在连接中，配置服务稍后重试")
            client = self._recovery_client
            if (self._recovery_assistant is not None and client is not None
                    and getattr(client, "failure", None) is None):
                from ..harness_config import client_usable
                if client_usable(client):
                    return client
            self._close_recovery_locked()
            self._discard_main_assistant_sync()
            script_dir = Path(tempfile.mkdtemp(prefix="k32-cfg-recovery-"))
            script_file = script_dir / "script.json"
            assistant = None
            try:
                script_file.write_text(
                    json.dumps(RECOVERY_SCRIPT_SPEC, ensure_ascii=False), encoding="utf-8")
                kwargs = {"script": str(script_file)}
                if self._workspace_override:
                    kwargs["workspace"] = self._workspace_override
                assistant = HarnessAssistant(self.config, **kwargs)
                client = assistant.client()
            except Exception:
                if assistant is not None:
                    try:
                        assistant.close()
                    except Exception:  # noqa: BLE001
                        pass
                shutil.rmtree(script_dir, ignore_errors=True)
                raise
            self._recovery_assistant = assistant
            self._recovery_client = client
            self._recovery_script_dir = script_dir
            return client

    def release_recovery_service(self) -> None:
        with self._recovery_lock:
            self._close_recovery_locked()

    def _close_recovery_locked(self) -> None:
        assistant = self._recovery_assistant
        script_dir = self._recovery_script_dir
        self._recovery_assistant = None
        self._recovery_client = None
        self._recovery_script_dir = None
        if assistant is not None:
            try:
                assistant.close()
            except Exception:  # noqa: BLE001
                log.info("关闭配置恢复助手异常已忽略", exc_info=True)
        if script_dir is not None:
            shutil.rmtree(script_dir, ignore_errors=True)

    def _discard_main_assistant_sync(self) -> None:
        with self._assistant_lock:
            old = self._assistant
            self._assistant = None
            self._client_ref = None
        for t in list(self._turn_metas.keys()):
            try:
                t.close()
            except Exception:  # noqa: BLE001
                pass
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                log.info("关闭未就绪主助手异常已忽略", exc_info=True)
        self._unsubscribe_questions_sync()

    def ensure_ready(self) -> None:
        if self._ready or self._starting or self._closed:
            return
        self._starting = True

        def work():
            from . import presentation as pres

            self.release_recovery_service()
            if not self._ready:
                self._discard_main_assistant_sync()
            assistant = self._ensure_assistant_sync()
            try:
                assistant.apply_capability_policy()
            except Exception:
                log.info("启动前刷新模型启动事实失败（继续按当前拒答判断）", exc_info=True)
            refusal = str(assistant.submit_refusal() or "").strip()
            if refusal:
                return False, pres.friendly_engine_reason(refusal)
            client = assistant.client()
            self._client_ref = client
            self._subscribe_questions_sync(client)
            reason = assistant.unavailable_reason()
            return assistant.available(), (reason if reason else "")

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
        from . import presentation as pres

        self._starting = False
        available, reason = result
        self._ready = bool(available)
        clean_reason = pres.friendly_engine_reason(reason) if not self._ready else ""
        self.readyChanged.emit(self._ready, clean_reason)
        if self._ready:
            self.release_recovery_service()
            self.refresh_sessions()
            self.refresh_model_catalog()
        self.refresh_workspace_labels()

    def _on_ready_err(self, error) -> None:
        from . import presentation as pres

        self._starting = False
        self._ready = False
        log.info("连接执行引擎失败：%s", error)
        self.readyChanged.emit(False, pres.friendly_engine_reason(str(error)))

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

        def work_with_drafts():
            rows = tuple(work() or ())
            flags = {}
            for m in rows:
                sid = str(getattr(m, "session_id", "") or "")
                if sid:
                    flags[sid] = self._has_draft_sync(sid)
            return rows, flags

        def ok_sessions(payload):
            if self._closed:
                return
            rows, flags = payload
            self._draft_flags.update(flags)
            self.draftFlagsChanged.emit(dict(self._draft_flags))
            self.sessionsChanged.emit(tuple(rows))

        self.submit_work(work_with_drafts, on_ok=ok_sessions)

    def _has_draft_sync(self, session_id: str) -> bool:
        try:
            r = draft_store_for(self.config, session_id).read()
            return bool(r.ok and r.draft is not None and r.draft.has_content())
        except Exception:  # noqa: BLE001 - 读不到草稿不显示草稿徽标
            return False

    def has_session_draft(self, session_id: str) -> bool:
        return bool(self._draft_flags.get(str(session_id or ""), False))

    def save_draft(self, text: str, cursor_pos: int = 0, session_id: str | None = None) -> None:
        sid = str(session_id or self._session_id)
        if not sid or self._closed:
            return
        text = str(text or "")
        stripped_cmd = text.lstrip()
        if stripped_cmd.startswith(("/", "／")) and chr(10) not in stripped_cmd.strip():
            return
        cursor = int(cursor_pos)
        with self._draft_lock:
            self._draft_cache[sid] = (text, cursor)
            seq = int(self._draft_seq.get(sid, 0)) + 1
            self._draft_seq[sid] = seq
        self._draft_flags[sid] = bool(text.strip())

        def work():
            with self._draft_lock:
                if self._closed or self._draft_seq.get(sid) != seq:
                    return False
                store = draft_store_for(self.config, sid)
                if text.strip():
                    w = store.write(text, cursor_pos=cursor)
                    if not getattr(w, "ok", True):
                        raise RuntimeError(str(getattr(w, "reason", "") or "写入被拒"))
                else:
                    store.clear()
            return True

        self.submit_work(work, on_err=lambda exc: self.stateNotice.emit(f"草稿保存失败：{exc}", True))

    def _read_draft_sync(self, session_id: str) -> tuple[str, int]:
        try:
            r = draft_store_for(self.config, session_id).read()
            if r.ok and r.draft is not None:
                return str(r.draft.text or ""), int(getattr(r.draft, "cursor_pos", 0) or 0)
        except Exception:  # noqa: BLE001
            pass
        return "", 0

    def switch_session(self, target_sid: str, current_text: str = "", cursor_pos: int = 0, message_id: str = "") -> bool:
        raw_sid = str(target_sid or "").strip()
        if not raw_sid:
            return False
        target_sid = session_token(raw_sid)
        if target_sid == self._session_id:
            return False
        if self.is_busy():
            self.stateNotice.emit("当前回合还在运行，结束或停止后再切换会话", True)
            return False
        old_sid = self._session_id
        self.save_draft(current_text, cursor_pos, old_sid)
        self._session_id = target_sid
        self._cancel_incoming_for_switch(target_sid)
        self.submit_work(
            lambda: self._load_transcript_sync(target_sid, message_id=message_id),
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
        self._reset_batch_spawn_cache()
        self.fishMembersChanged.emit(())
        self.approvalPresented.emit(None)

    def _load_transcript_sync(self, sid: str, message_id: str = ""):
        assistant = self._ensure_assistant_sync()
        from ..harness_sessions import open_transcript

        page = open_transcript(assistant, sid, timeout=30.0, message_id=str(message_id or ""))
        dtext, dpos = self._read_draft_sync(sid)
        self._draft_cache[sid] = (dtext, dpos)
        title = self._session_titles.get(sid) or ""
        for m in hs.list_sessions(self.config):
            if m.session_id == sid and m.title:
                title = m.title
                break
        turns = tuple(getattr(page, "turns", ()) or ())
        if not title and turns:
            first_prompt = next((str(getattr(t, "user_text", "") or "").strip() for t in turns if str(getattr(t, "user_text", "") or "").strip()), "")
            if first_prompt:
                title = first_prompt.splitlines()[0][:40]
        self._session_last_turn[sid] = str(getattr(turns[-1], "turn_id", "") or "") if turns else ""
        return title or "未命名会话", turns, dtext, dpos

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
        self._approvals_inflight.clear()
        self._approval_in_card = False
        self._approval_card_req = ""
        self.contextCompositionChanged.emit(None)
        self._pending_approval_cache.clear()
        self._child_rows = ()
        self._task_canonical.clear()
        self._child_parents.clear()
        self._reset_batch_spawn_cache()
        self.fishMembersChanged.emit(())
        self.approvalPresented.emit(None)
        self.contextCompositionChanged.emit(None)
        self.sessionSwitched.emit(self._session_id, "新对话", (), "", 0)
        self.refresh_sessions()
        return True

    # ---------------------------------------------------------------- state & queue
    def is_busy(self) -> bool:
        return bool(self._preparing or self._active_turn is not None)

    def queue_count(self) -> int:
        return len(self._queues.get(self._session_id, ()))

    def clear_queue(self) -> None:
        items = tuple(self._queues.get(self._session_id, ()))
        self._queues[self._session_id] = []
        self.queueCountChanged.emit(0)
        payload = [(str(t or ""), [str(p) for p in (f or ()) if str(p or "").strip()])
                   for t, f in items if str(t or "").strip() or f]
        if payload:
            self.queueRestored.emit(payload)

    # ---------------------------------------------------------------- turn submission
    def send_user_message(self, text: str, file_paths: list[str] | None = None, *, restore_text=None) -> str:
        text = str(text or "").strip()
        files = [str(p) for p in (file_paths or ()) if str(p or "").strip()]
        if not text and not files:
            self.stateNotice.emit("先输入一个任务或问题", False)
            return "empty"
        send_text = text or IMAGE_ONLY_PROMPT
        user_restore_text = text if restore_text is None else str(restore_text or "")
        if self.is_busy():
            q = self._queues.setdefault(self._session_id, [])
            # 存用户原始 text（纯附件消息 text 为空），不要存合成后的 IMAGE_ONLY_PROMPT，否则恢复时混进输入框。
            q.append((text, files))
            self.queueCountChanged.emit(len(q))
            self.stateNotice.emit(f"已加入排队（第 {len(q)} 条），当前回合终态后自动发送", False)
            return "queued"

        self._preparing = True
        self._last_submitting_text = send_text
        self._last_submitting_input_text = user_restore_text
        self._last_submitting_files = list(files)
        self._stop_requested = False
        self.composerBusyChanged.emit(True)
        self.stateNotice.emit("正在准备上下文并提交到 Harness…", False)
        sid = self._session_id

        def work():
            return self._submit_turn_sync(sid, send_text, files)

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
        assistant.apply_capability_policy()
        refusal = str(assistant.submit_refusal() or "").strip()
        if refusal:
            raise RuntimeError(refusal)
        self._ensure_assistant_client_ready(assistant)
        import time as _time

        deadline = _time.monotonic() + 15.0
        while _time.monotonic() < deadline:
            if self._closed or self._stop_requested:
                raise _PreSubmitCancelled("已在提交前取消")
            client = assistant.client()
            if not getattr(client, "consumer_busy", False):
                break
            _time.sleep(0.05)
        else:
            raise RuntimeError("上一回合连接尚未释放，请稍候再试")

        turn_id = f"turn-{uuid.uuid4().hex[:14]}"
        from types import SimpleNamespace

        from .. import plan_mode as plan_mode_mod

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
            self._sig_view.fault.emit(holder.get("turn"), f)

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
        title = self._index_title_for_turn(sid, text)
        try:
            hs.note_session(self.config, sid, title=title, state=hs.STATE_RUNNING,
                            source="harness", workspace=str(assistant.workspace or ""))
        except Exception:  # noqa: BLE001 - 索引缓存失败不冒充回合失败
            log.info("会话索引登记失败（不影响已提交回合）", exc_info=True)
        model_id = str(self._active_model_id or "")
        return turn, sid, text, model_id, holder, receipt

    def _index_title_for_turn(self, sid: str, text: str) -> str:
        target = str(sid or "").strip()
        if target:
            try:
                for meta in hs.list_sessions(self.config):
                    if str(getattr(meta, "session_id", "") or "") == target:
                        existing = str(getattr(meta, "title", "") or "").strip()
                        if existing and existing != target:
                            return ""
            except Exception:
                pass
        first = str(text or "").splitlines()[0] if str(text or "") else ""
        return first[:36] if first else str(text or "")[:36]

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
            self._reset_batch_spawn_cache()
            self.fishMembersChanged.emit(())
            self._active_turn = turn
            self._active_meta = self._turn_metas[turn]
            self._cancelling = False
            real_model = model_id or self._active_model_id
            if real_model:
                self.modelLabelChanged.emit(real_model)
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
        from . import presentation as pres

        self._preparing = False
        self._stop_requested = False
        if self._active_turn is None:
            self.composerBusyChanged.emit(False)
        clean = pres.friendly_engine_reason(str(error))
        log.info("提交回合失败：%s", error)
        self.stateNotice.emit(clean, True)
        self.submitFailed.emit(
            str(getattr(self, '_last_submitting_text', '') or ''),
            clean,
            list(getattr(self, '_last_submitting_files', ()) or ()),
            str(getattr(self, '_last_submitting_input_text', '') or ''),
        )
        self.refresh_sessions()

    def _pre_submit_cancel_cleanup(self):
        self._preparing = False
        self._stop_requested = False
        if self._active_turn is None:
            self.composerBusyChanged.emit(False)
        self.stateNotice.emit("已在提交前取消，未发起模型回合", False)

    def steer_user_message(self, text: str, file_paths: list[str] | None = None) -> str:
        """显式 Ctrl+Enter 插话：把这句话投给正在跑的那个回合（不进队列、不另起回合）。"""
        text = str(text or "").strip()
        files = [str(p) for p in (file_paths or ()) if str(p or "").strip()]
        if not text:
            self.stateNotice.emit("先输入一句要插进当前回合的话", False)
            return "empty"
        if files:
            self.stateNotice.emit("插话只带文字；带附件请用 Enter 排队发送", True)
            return "has_files"
        turn = self._active_turn
        if turn is None or not self.is_busy():
            self.stateNotice.emit("当前没有正在运行的回合，这句话没有插进去", False)
            return "not_busy"

        def work():
            try:
                result = turn.steer(text)
            except Exception as exc:  # noqa: BLE001 - 插话失败如实回执且不丢输入，异常详情不进 UI
                delivery = steer_plan_mod.delivery_status(getattr(exc, "data", None))
                if delivery.void:
                    return False, "这一轮已经结束了，这句话没有送进去（输入还在）"
                return False, "这句话没有插进去（执行引擎未受理，输入已保留）"
            delivery = steer_plan_mod.delivery_status(getattr(result, "receipt", None))
            if delivery.void:
                return False, "这句话没有送进这一轮（引擎报了未送达，输入已保留）"
            if delivery.status == steer_plan_mod.DELIVERY_UNKNOWN:
                return False, "插话结果未能确认（输入已保留，请核对后再试）"
            if delivery.queued:
                return True, "插话已受理，将在当前步骤后进入这一轮"
            return True, "已插进这一轮"

        self.submit_work(
            work,
            on_ok=lambda pair: self.steerResult.emit(bool(pair[0]), str(pair[1]), text),
            on_err=lambda _exc: self.steerResult.emit(False, "这句话没有插进去（连接中断或引擎未确认，输入已保留）", text),
        )
        return "submitted"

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
        tools = tuple(getattr(view, "tools", ()) or ())
        tools_total = int(getattr(view, "tools_total", len(tools)) or 0)
        self._update_fish(turn, view, tools, tools_total)
        comp = cr.from_usage_block(getattr(view, "usage", None)) or cr.composition_in(getattr(view, "usage", None))
        if comp is not None:
            self.contextCompositionChanged.emit(comp)
        if is_running:
            pending = tuple(getattr(view, "pending_approvals", ()) or ())
            self._sync_approvals(turn, pending)

    def _on_turn_terminal(self, turn, view) -> None:
        if turn is None:
            return
        try:
            turn.close()
        except Exception:  # noqa: BLE001
            log.debug("回合终态 close 异常已忽略", exc_info=True)
        meta = self._turn_metas.get(turn)
        sid = meta.session_id if meta is not None else (self._active_meta.session_id if self._active_meta else self._session_id)
        if meta is not None:
            meta.running = False
        term_state = str(getattr(view, "terminal_state", "") or "completed")
        self._last_view_for_turn = getattr(self, "_last_view_for_turn", {})
        self._last_view_for_turn[turn] = view

        was_active = turn is self._active_turn
        stopped_by_user = bool(was_active and (self._stop_requested or self._cancelling))
        if was_active:
            self._active_turn = None
            self._cancelling = False
            self._stop_requested = False
        self._deferred_question_ids.clear()
        self._open_question_objs.clear()
        self.composerBusyChanged.emit(self.is_busy())
        terminal_label = TERMINAL_STATUS_FALLBACK.get(term_state, "") or str(getattr(view, "summary", "") or "已结束")
        self.stateNotice.emit(terminal_label, term_state in (hp.TERMINAL_FAILED, "budget_exhausted"))
        self.turnFinished.emit(turn, sid, term_state)
        if not self._closed:
            self.refresh_sessions()
        if stopped_by_user and sid == self._session_id:
            # 停止优先：用户按停止后不许把队列里的下一条自动开成新回合（与 turn_queue.py 契约一致）。
            # 复用既有 queueRestored 把文字放回输入框（面板会合并现有草稿并提示），文字不丢。
            held = list(self._queues.get(sid, ()))
            if held:
                self._queues[sid] = []
                self.queueCountChanged.emit(0)
                payload = [(str(t or ""), [str(p) for p in (f or ()) if str(p or "").strip()])
                           for t, f in held if str(t or "").strip() or f]
                if payload:
                    self.queueRestored.emit(payload)
            return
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

    def _on_turn_fault(self, turn, fault) -> None:
        from types import SimpleNamespace

        from . import presentation as pres

        if turn is not None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.debug("故障回合 close 异常已忽略", exc_info=True)
        meta = self._turn_metas.get(turn)
        sid = meta.session_id if meta is not None else self._session_id
        raw = str(getattr(fault, "error", "") or getattr(fault, "message", "") or fault or "执行连接故障")
        log.info("回合连接异常结束：%s", raw)
        was_active = turn is self._active_turn
        if meta is not None:
            meta.running = False
        if was_active:
            self._active_turn = None
        if self._active_turn is None:
            self._preparing = False
        self._cancelling = False
        self._stop_requested = False
        self._deferred_question_ids.clear()
        self._open_question_objs.clear()
        last_view = self._last_view_for_turn.get(turn)
        failed_view = SimpleNamespace(
            terminal_state="failed",
            summary="连接中断，未完成",
            summary_kind="failed",
            summary_detail=str(raw or ""),
            answer_text=str(getattr(last_view, "answer_text", "") or "") if last_view is not None else "",
            reasoning=str(getattr(last_view, "reasoning", "") or "") if last_view is not None else "",
            tools=tuple(getattr(last_view, "tools", ()) or ()) if last_view is not None else (),
            tools_all=tuple(getattr(last_view, "tools_all", ()) or ()) if last_view is not None else (),
            tools_total=int(getattr(last_view, "tools_total", 0) or 0) if last_view is not None else 0,
            verification_status="",
            turn_id=str(getattr(last_view, "turn_id", "") or "") if last_view is not None else "",
            usage=getattr(last_view, "usage", None) if last_view is not None else None,
        )
        self._last_view_for_turn[turn] = failed_view
        self.turnViewUpdated.emit(turn, failed_view)
        self.composerBusyChanged.emit(self.is_busy())
        self.turnFinished.emit(turn, sid, "failed")
        if sid == self._session_id:
            self.stateNotice.emit(pres.friendly_engine_reason(raw), True)
        if was_active:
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
            label = ApprovalAck(APPROVAL_ACK_CONFIRMED).note("allow" if decision == "allow" else "deny")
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
            self.stateNotice.emit("已收起提问卡；任务仍在等待回答，点输入台上方的「待回答提问」条可重新展开", False)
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
    def _reset_batch_spawn_cache(self) -> None:
        """切会话/新会话/重置时清空批量缓存与已尝试集合并推进代次（GUI 线程调用）。

        代次单调递增使切换前已派出的 worker 在 `_ok`/`_err` 落地时直接丢弃结果：
        既不写新会话缓存也不触发新会话重绘；旧 worker 的在途登记随本重置一并清空。
        """
        self._batch_spawn_generation += 1
        self._batch_spawn_maps.clear()
        self._batch_spawn_attempted.clear()
        self._batch_spawn_inflight.clear()

    def _prune_batch_spawn_maps(self, keep_keys: set) -> None:
        """缓存超 64 时只淘汰**不在当前 tools_all** 且不在途的条目；当前条目永不淘汰。"""
        if len(self._batch_spawn_maps) <= 64:
            return
        for old_key in list(self._batch_spawn_maps.keys()):
            if len(self._batch_spawn_maps) <= 64:
                break
            if old_key in keep_keys or old_key in self._batch_spawn_inflight:
                continue
            self._batch_spawn_maps.pop(old_key, None)

    def batch_spawn_objectives(self, tools_all) -> dict:
        """返回已缓存的批量派发 `{taskId: 原话}` 合并表，并为未尝试过的批量行读一次结果体。

        收敛契约：
        - `_batch_spawn_attempted` 在**派发那一刻**登记 key，成功（非空 map）、解析为空 `{}` 或
          读取失败都算已尝试——同一会话代次内**每个 key 最多发起一次 `read_blob_text`**，
          因此无论缓存如何淘汰都不会形成「淘汰 → 重读 → 重绘」回环；
        - 同时缓存淘汰只淘汰不在当前 `tools_all` 的条目（双保险）；
        - `_ok` 只在解析非空且代次有效时更新缓存并发**一次** `fishMembersChanged`；空结果或
          失败只做簿记（清 inflight，attempted 已记），不发多余重绘；
        - worker `_read` 只闭包捕获 `digest` 与 `client` 返回纯字符串，所有字典写入与信号发射
          都在 `submit_work` 经 `_bus.settled` 排回 GUI 线程的回调里完成，结构不变。
        """
        from . import presentation as _pres

        current_keys: set[str] = set()
        rows_iter = list(tools_all or ())
        for row in rows_iter:
            if str(getattr(row, "tool_name", "") or "") != "task.spawn":
                continue
            preview = str(getattr(row, "arguments_preview", "") or "")
            if '"tasks"' not in preview:
                continue
            ref = getattr(row, "output_ref", None) or {}
            digest = str(ref.get("digest") or "") or str(getattr(row, "output_digest", "") or "")
            key = str(getattr(row, "operation_id", "") or "") or digest
            if key:
                current_keys.add(key)

        for row in rows_iter:
            if str(getattr(row, "tool_name", "") or "") != "task.spawn":
                continue
            preview = str(getattr(row, "arguments_preview", "") or "")
            if '"tasks"' not in preview:
                continue
            ref = getattr(row, "output_ref", None) or {}
            digest = str(ref.get("digest") or "") or str(getattr(row, "output_digest", "") or "")
            key = str(getattr(row, "operation_id", "") or "") or digest
            if not key or key in self._batch_spawn_attempted or key in self._batch_spawn_inflight:
                continue
            client = self._fish_client
            if client is None or not digest.startswith("sha256:"):
                continue
            gen = self._batch_spawn_generation
            self._batch_spawn_attempted.add(key)
            self._batch_spawn_inflight.add(key)

            def _read(d=digest, c=client):
                return c.read_blob_text(d, max_bytes=262144)

            def _ok(text, k=key, pv=preview, g=gen, keep=frozenset(current_keys)):
                if g != self._batch_spawn_generation or self._closed:
                    return
                self._batch_spawn_inflight.discard(k)
                parsed = _pres.spawn_batch_objective_map(pv, text)
                if not parsed:
                    return
                self._batch_spawn_maps[k] = parsed
                self._prune_batch_spawn_maps(set(keep))
                self.fishMembersChanged.emit(self._child_rows)

            def _err(_exc, k=key, g=gen):
                if g != self._batch_spawn_generation or self._closed:
                    return
                self._batch_spawn_inflight.discard(k)

            self.submit_work(_read, on_ok=_ok, on_err=_err)

        merged: dict = {}
        for m in self._batch_spawn_maps.values():
            merged.update(m)
        return merged

    def _update_fish(self, turn, view, tools, tools_total: int) -> None:
        self._fish_client = turn.client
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
        try:
            client = turn.client if turn is not None else self.live_client()
        except Exception as exc:  # noqa: BLE001
            self.childNotice.emit(f"引擎连接未就绪，未发送停止请求：{exc}", True)
            return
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
        try:
            client = turn.client if turn is not None else self.live_client()
        except Exception as exc:  # noqa: BLE001
            self.childNotice.emit(f"引擎连接未就绪，未发送批量停止请求：{exc}", True)
            return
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
        from ..ai_settings_client import AiSettingsClient

        assistant = self._assistant or self._ensure_assistant_sync()
        client = assistant.client()
        return client, AiSettingsClient(client, config=self.config)

    def refresh_model_catalog(self) -> None:
        from ..model_switch_service import ModelSwitchService

        def work():
            if self._ready:
                assistant = self._assistant or self._ensure_assistant_sync()
                client = assistant.client()
            else:
                client = self.config_client()
            svc = ModelSwitchService(client, config=self.config)
            return svc.load()

        self.submit_work(work, on_ok=self._on_catalog_loaded, on_err=self._on_catalog_error)

    def _on_catalog_error(self, exc) -> None:
        log.info("模型目录读取失败：%s", exc)
        self.catalogChanged.emit(None)
        self.stateNotice.emit(f"模型目录读取失败：{str(exc).splitlines()[0][:120]}", True)

    def _on_catalog_loaded(self, catalog) -> None:
        self._catalog = catalog
        model_id = str(getattr(catalog, "current_model_id", "") or "")
        self._active_model_id = model_id
        if model_id:
            self.modelLabelChanged.emit(model_id)
        self.catalogChanged.emit(catalog)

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
        from ..ai_settings_entry import mirror_provider
        from ..model_switch_service import ModelSwitchService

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
        from ..harness_config import HarnessConfigLink, mirror_launch_keys
        from ..harness_session import EXEC_TIER_LABELS, EXEC_TIERS, approval_mode, exec_tier
        from ..mode_chip import MODE_COMBINATIONS

        if tier not in EXEC_TIERS:
            self.stateNotice.emit(f"不认识的执行档：{tier}，未修改", True)
            return
        pair_approval = dict(MODE_COMBINATIONS).get(tier, approval_mode(self.config))
        self.stateNotice.emit("正在写入执行权限…", False)

        def work():
            link = HarnessConfigLink(
                connect=lambda: self._ensure_assistant_sync().client(),
                session_id=self._session_id,
                current_client=lambda: self.live_client(),
            )
            mw = link.set_mode(tier, pair_approval, session_id=self._session_id)
            if not mw.committed and mw.source != "local":
                return (False, mw.reason or "执行档配置冲突，未写入（请重试）", tier)
            if exec_tier(self.config) != tier or approval_mode(self.config) != pair_approval:
                if not mirror_launch_keys(self.config, tier, pair_approval):
                    return (False, "模式已写入文档，但本机启动档保存失败，未切换显示", tier)
            assistant = self._assistant
            if assistant is not None:
                try:
                    assistant.apply_capability_policy()
                except Exception as exc:  # noqa: BLE001
                    log.info("执行档 capability 刷新失败：%s", exc)
            return (True, str(mw.activation_copy or ""), tier)

        def ok_written(result):
            ok, message, t = result
            if not ok:
                self.stateNotice.emit(f"执行权限未切换：{message}", True)
                return
            self.execTierChanged.emit(t)
            extra = f"（{message}）" if message else ""
            self.stateNotice.emit(f"执行权限已切换为：{EXEC_TIER_LABELS.get(t, t)}{extra}", t == "host-auto")

        self.submit_work(
            work,
            on_ok=ok_written,
            on_err=lambda exc: self.stateNotice.emit(f"执行权限写入失败，未生效：{exc}", True),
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
        try:
            client = self.live_client()
        except Exception:  # noqa: BLE001
            client = getattr(turn, "client", None)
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

    def switch_workspace(self, folder: str) -> bool:
        folder = str(folder or "").strip()
        if not folder:
            return False
        if self.is_busy():
            self.stateNotice.emit("当前回合还在运行，结束或停止后再切换工作区", True)
            return False
        old_ws = self.refresh_workspace_labels()
        if old_ws and Path(folder).resolve() == Path(old_ws).resolve():
            return False
        self._ready = False
        self._starting = True
        self.readyChanged.emit(False, "正在切换工作区并重建执行连接…")
        self.submit_work(lambda: self._switch_workspace_sync(folder), on_ok=self._on_workspace_switched,
                         on_err=lambda exc: self._on_workspace_switch_err(exc))
        return True

    def _switch_workspace_sync(self, folder: str):
        with self._assistant_lock:
            old = self._assistant
            self._assistant = None
            if old is not None:
                for t in list(self._turn_metas.keys()):
                    try:
                        t.close()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    old.close()
                except Exception:  # noqa: BLE001
                    log.info("旧工作区助手关闭异常已忽略", exc_info=True)
            self._unsubscribe_questions_sync()
            self._client_ref = None
            self._workspace_override = folder
            kwargs = {"workspace": folder}
            if self._script_override:
                kwargs["script"] = self._script_override
            if self._approval_override:
                kwargs["approval"] = self._approval_override
            fresh = HarnessAssistant(self.config, **kwargs)
            self._assistant = fresh
            client = fresh.client()
            self._client_ref = client
            self._subscribe_questions_sync(client)
            return fresh.available(), fresh.unavailable_reason()

    def _on_workspace_switched(self, result):
        available, reason = result
        self._starting = False
        self._ready = bool(available)
        self._turn_metas.clear()
        self._active_turn = None
        self._active_meta = None
        self._loaded_turns = ()
        self._child_rows = ()
        self._task_canonical.clear()
        self._child_parents.clear()
        self._reset_batch_spawn_cache()
        self._queues.clear()
        self._session_id = self.new_session_id()
        self._session_titles.clear()
        self._last_wire_turn_by_session.clear()
        self.queueCountChanged.emit(0)
        self.fishMembersChanged.emit(())
        self.approvalPresented.emit(None)
        self.contextCompositionChanged.emit(None)
        self.readyChanged.emit(self._ready, "" if self._ready else str(reason or "执行引擎不可用"))
        self.workspaceSwitched.emit(self._ready, self.refresh_workspace_labels())
        if self._ready:
            self.sessionSwitched.emit(self._session_id, "新对话", (), "", 0)
            self.refresh_sessions()
            self.refresh_model_catalog()
            self.stateNotice.emit(f"已切换到工作区：{Path(self.refresh_workspace_labels()).name or self.refresh_workspace_labels()}", False)
        else:
            self.stateNotice.emit(f"新工作区执行引擎不可用：{reason or '未说明原因'}", True)

    def _on_workspace_switch_err(self, exc):
        self._starting = False
        self._ready = False
        self.readyChanged.emit(False, f"切换工作区失败：{exc}")
        self.workspaceSwitched.emit(False, str(exc))
        self.stateNotice.emit(f"切换工作区失败：{exc}", True)

    def search_full_text(self, query: str) -> None:
        q = str(query or "").strip()
        if not q:
            self.searchResultsReady.emit("", [])
            return

        def work():
            from .. import harness_search, session_search as ss_mod

            with self._searcher_lock:
                searcher = self._searcher
                if searcher is None:
                    searcher = ss_mod.SessionSearcher.for_config(
                        self.config,
                        extra_provider=harness_search.SearchSource(self.config),
                    )
                    self._searcher = searcher
            report = searcher.search(q, limit=60)
            rows = []
            titles = {str(getattr(m, "session_id", "") or ""): m for m in hs.list_sessions(self.config)}
            for hit in tuple(getattr(report, "hits", ()) or ()):
                sid = str(getattr(hit, "session_id", "") or "")
                meta = titles.get(sid)
                ws = str(getattr(meta, "workspace", "") or "") if meta is not None else ""
                meta_parts = []
                if getattr(hit, "message_at", ""):
                    meta_parts.append("正文命中")
                rows.append({
                    "session_id": sid,
                    "title": str(getattr(hit, "session_title", "") or getattr(hit, "session_preview", "") or "") or "未命名会话",
                    "snippet": str(getattr(hit, "snippet", "") or ""),
                    "meta": " · ".join(meta_parts) or "正文命中",
                    "workspace": ws,
                    "message_id": str(getattr(hit, "message_id", "") or ""),
                })
            return q, rows, bool(getattr(report, "truncated_results", False))

        self.submit_work(
            work,
            on_ok=lambda res: self.searchResultsReady.emit(res[0], res[1]),
            on_err=lambda exc: self.searchFailed.emit(q, str(exc)),
        )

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
        self.release_recovery_service()
        self._closed = True
        self._work_callbacks.clear()
        try:
            self.cancel_undo()
            self._questions.shutdown()
        except Exception:  # noqa: BLE001
            pass
        assistant = self._assistant
        self._assistant = None
        for t in list(self._turn_metas.keys()):
            try:
                t.close()
            except Exception:  # noqa: BLE001
                pass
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


def draft_store_for(config, session_id: str):
    """DraftStore 键直接进 Windows 文件名，不能含线上 session id 的冒号。"""
    sid = str(session_id or "").strip()
    safe_key = hashlib.sha256(sid.encode("utf-8")).hexdigest() if sid else ""
    return draft_store_mod.DraftStore(config, safe_key)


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
