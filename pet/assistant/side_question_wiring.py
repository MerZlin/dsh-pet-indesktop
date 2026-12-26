# -*- coding: utf-8 -*-
"""面板 `/btw` 的真实接线：当前 Harness 连接、后台等待与只归属旁路的取消。

- 连接来自面板当前的 `HarnessAssistant` 与当前线上会话（`ComposerOwner`），经
  `command_center.service_for_assistant` 组装；不新建第二条连接，也不使用未连接的
  `default_service`。
- 等待、取消与关窗的 RPC 都在 `offthread.OffThreadCall` 的 daemon 线程上进行；GUI
  线程只投影状态，不阻塞在取消 RPC 上。结果 / 失败只经 `show_result` 交给
  `side_question_ui`，不碰主会话、回合状态与鱼群。
- 取消请求（`cancel_requested` / `already_finished`）不直接改写成 `cancelled`：界面先
  显示「正在取消」，最终展示 `ask` 的真实终态（后端统一完成/取消决议），服务端已完成时
  就如实显示回答；只有取消 RPC 失败或未找到时才显示取消失败并丢弃本地等待。
- 重复提问会先向旧请求发起真实取消 RPC（后台执行），再启动新请求；旧等待立即作废，
  迟到结果按令牌丢弃。关窗同样只作废本地等待并在后台请求取消。
"""

from __future__ import annotations

import itertools
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import QObject

from . import command_center as command_center_mod
from . import offthread

log = logging.getLogger(__name__)

PENDING_STATUS = "running"
PENDING_STATE_TEXT = "旁路问答：正在询问…"
CANCELLING_STATUS = "cancelling"
CANCELLED_STATUS = "cancelled"
FAILED_STATUS = "failed"


def next_side_question_id() -> str:
    """Generate the caller-supplied id for one side question so cancel can name it."""
    return f"side:{uuid.uuid4().hex[:20]}"


def _mapping(
    status: str, question: str, *, error: str = "", side_question_id: str = ""
) -> dict:
    return {
        "sideQuestionId": str(side_question_id or ""),
        "status": status,
        "question": str(question or ""),
        "answer": "",
        "error": str(error or ""),
        "usage": {},
        "cache": {"usedSnapshot": False},
    }


def pending_result(question: str, side_question_id: str = "") -> dict:
    return _mapping(PENDING_STATUS, question, side_question_id=side_question_id)


def cancelling_result(question: str, side_question_id: str = "") -> dict:
    return _mapping(CANCELLING_STATUS, question, side_question_id=side_question_id)


def cancelled_result(question: str, side_question_id: str = "") -> dict:
    return _mapping(CANCELLED_STATUS, question, side_question_id=side_question_id)


def failed_result(
    question: str, error: str, *, side_question_id: str = ""
) -> dict:
    return _mapping(FAILED_STATUS, question, error=error, side_question_id=side_question_id)


def _cancel_status(value) -> str:
    if isinstance(value, Mapping):
        return str(value.get("status") or "")
    return str(getattr(value, "status", "") or "")


def _cancel_final_status(value) -> str:
    if isinstance(value, Mapping):
        return str(value.get("finalStatus") or "")
    return str(getattr(value, "final_status", "") or "")


def _mark_cancelled(service, side_question_id: str) -> None:
    """本地预取消标记（纯内存，不碰 RPC），避免 worker 抢在取消 RPC 前发出请求。"""
    marker = getattr(service, "mark_cancelled", None)
    if not callable(marker):
        return
    try:
        marker(side_question_id)
    except Exception:  # noqa: BLE001 - 标记失败不拦后台取消，真实结果仍由取消 RPC 决定
        log.warning("旁路问答本地预取消标记失败：%s", side_question_id, exc_info=True)


def result_mapping(value) -> dict:
    """把连接层结果转成 `side_question_ui` 可消费的纯数据（不改写任何字段）。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, Mapping):
        to_mapping = getattr(value, "to_mapping", None)
        return to_mapping() if callable(to_mapping) else dict(value)
    try:
        if all(name in value for name in ("sideQuestionId", "status", "question")):
            return {
                "sideQuestionId": str(value["sideQuestionId"] or ""),
                "status": str(value["status"] or ""),
                "question": str(value["question"] or ""),
                "answer": str(value["answer"] or ""),
                "error": str(value["error"] or ""),
                "usage": dict(value["usage"] or {}),
                "cache": dict(value["cache"] or {}),
            }
        return {
            "sideQuestionId": str(getattr(value, "side_question_id", "") or ""),
            "status": str(getattr(value, "status", "") or ""),
            "question": str(getattr(value, "question", "") or ""),
            "answer": str(getattr(value, "answer", "") or ""),
            "error": str(getattr(value, "error", "") or ""),
            "usage": dict(getattr(value, "usage", {}) or {}),
            "cache": dict(getattr(value, "cache", {}) or {}),
        }
    except Exception:  # noqa: BLE001 - 形态不对就按失败投影，不伪造回答
        log.warning("旁路问答结果形态无法识别：%s", type(value).__name__, exc_info=True)
        return failed_result("", "旁路问答返回了无法识别的结果")


@dataclass(frozen=True)
class SideQuestionTarget:
    """一次旁路请求在 GUI 线程上解析出的快照（worker 不再持有面板）。"""

    assistant: object
    session_id: str
    branch_id: str = ""


class SideQuestionController(QObject):
    """把 `/btw` 接到当前 Harness 连接并在 GUI 线程投影结果。"""

    def __init__(self, parent=None, *, resolve_target, show_result) -> None:
        super().__init__(parent)
        self._resolve_target = resolve_target
        self._show_result = show_result
        self._call = offthread.OffThreadCall(self)
        self._call.settled.connect(self._on_settled)
        self._cancel_call = offthread.OffThreadCall(self)
        self._cancel_call.settled.connect(self._on_cancel_settled)
        self._cancel_token = 0
        self._cancel_id = ""
        self._cancel_question = ""
        self._cancelling = False
        self._retired_cancels: dict[int, offthread.OffThreadCall] = {}
        self._retired_serial = itertools.count(1)
        self._question = ""
        self._pending = False
        self._token = 0
        self._active_id = ""
        self._active_service = None
        self._last_status = ""
        self._completed_id = ""
        self._completed_scope = None
        self._current_scope = None
        self._last_result = {}

    # ---- 读 ---------------------------------------------------------------
    def pending(self) -> bool:
        return bool(self._pending)

    def current_question(self) -> str:
        return self._question

    def current_side_question_id(self) -> str:
        return str(self._active_id or "")

    # ---- 动作 -------------------------------------------------------------
    def ask(self, question: str) -> bool:
        """发起一次旁路问答；返回是否真的交给了后台连接。

        已有在途请求时先为旧请求发起真实取消 RPC（后台线程），再启动新请求；旧等待
        立即作废，迟到结果丢弃。
        """
        text = str(question or "").strip()
        if not text:
            return False
        if self._pending:
            self._retire_active_request()
        resolved = self._resolve_target()
        target, error = (resolved if isinstance(resolved, tuple) else (resolved, ""))
        scope = None if target is None else (target.session_id, target.branch_id)
        self._current_scope = scope
        resume = bool(
            self._completed_id
            and self._last_status == "completed"
            and self._completed_scope == scope
        )
        if resume:
            side_question_id = self._completed_id
        else:
            side_question_id = next_side_question_id()
            self._completed_id = ""
            self._completed_scope = None
            self._last_result = {}
        self._question = text
        self._active_id = side_question_id
        self._active_service = None
        self._last_status = "running"
        if target is None or error:
            self._clear_active()
            self._show_result(failed_result(
                text, error or "旁路问答尚未连接执行引擎",
                side_question_id=side_question_id))
            return False
        service = command_center_mod.service_for_assistant(
            target.assistant,
            target.session_id,
            branch_id_provider=(
                (lambda branch=target.branch_id: branch) if target.branch_id else None
            ),
        )
        self._active_service = service
        self._pending = True
        pending = pending_result(text, side_question_id)
        if self._last_result.get("history"):
            pending["history"] = self._last_result["history"]
        self._show_result(pending)
        token = self._call.start(partial(
            service.ask, text, side_question_id=side_question_id, resume=resume))
        if not token:
            self._pending = False
            self._clear_active()
            self._show_result(failed_result(
                text, "旁路问答无法启动后台等待",
                side_question_id=side_question_id))
            return False
        self._token = token
        return True

    def cancel(self) -> bool:
        """取消在途旁路问答：后台调用取消 RPC，并以实际请求终态为准显示结果。

        点击后立即把旁路栏投影为「正在取消」，取消 RPC 在后台线程执行，不阻塞 GUI。
        服务端返回 `cancel_requested` / `already_finished` 时继续等待 `ask` 的真实终态
        （后端统一完成/取消决议）：服务端已完成就显示回答，不会谎称已取消。取消 RPC
        失败或未找到时才显示失败并作废本地等待，迟到结果丢弃。
        """
        if not self._pending or self._cancelling:
            return False
        question = self._question
        side_question_id = self._active_id
        service = self._active_service
        if service is None or not side_question_id:
            self._discard_pending()
            self._clear_active()
            self._reset_cancel_state()
            self._show_result(cancelled_result(question, side_question_id))
            return True
        _mark_cancelled(service, side_question_id)
        self._cancelling = True
        self._show_result(cancelling_result(question, side_question_id))
        token = self._cancel_call.start(partial(service.cancel, side_question_id))
        if not token:
            self._fail_cancel(question, side_question_id, "旁路问答无法启动后台取消")
            return True
        self._cancel_token = token
        self._cancel_id = side_question_id
        self._cancel_question = question
        return True

    def shutdown(self) -> None:
        """面板关闭：作废本地等待，并在后台向服务端取消在途请求（不阻 GUI）。"""
        side_question_id = self._active_id
        service = self._active_service
        was_pending = self._pending
        was_cancelling = self._cancelling
        self._discard_pending()
        self._clear_active()
        if was_cancelling:
            self._cancel_call.cancel()
        self._reset_cancel_state()
        if not was_pending or service is None or not side_question_id:
            return
        if was_cancelling:
            return  # 取消 RPC 已在路上，不再重复发送
        self._start_detached_cancel(service, side_question_id, why="关闭旁路问答")

    # ---- 内部 -------------------------------------------------------------
    def _discard_pending(self) -> None:
        self._pending = False
        self._call.cancel()

    def _clear_active(self) -> None:
        self._active_id = ""
        self._active_service = None

    def _reset_cancel_state(self) -> None:
        self._cancelling = False
        self._cancel_token = 0
        self._cancel_id = ""
        self._cancel_question = ""

    def _retire_active_request(self) -> None:
        side_question_id = self._active_id
        service = self._active_service
        was_cancelling = self._cancelling
        self._discard_pending()
        self._clear_active()
        if was_cancelling:
            self._cancel_call.cancel()
        self._reset_cancel_state()
        if side_question_id and service is not None:
            if not was_cancelling:
                self._start_detached_cancel(
                    service, side_question_id, why="替换旁路问答")
        elif side_question_id:
            log.warning("旧旁路问答没有可用服务，无法发送取消：%s", side_question_id)

    def _start_detached_cancel(self, service, side_question_id: str, *, why: str) -> None:
        """后台发送一次不再需要回显的取消 RPC（旧请求被替换或面板关闭）。"""
        _mark_cancelled(service, side_question_id)
        call = offthread.OffThreadCall(self)
        serial = next(self._retired_serial)
        self._retired_cancels[serial] = call

        def _settled(result, error: str, _token: int) -> None:
            self._retired_cancels.pop(serial, None)
            if error:
                log.warning("%s：取消请求失败（%s）：%s", why, side_question_id, error)
            else:
                log.info(
                    "%s：取消请求已送达（%s）status=%s final=%s",
                    why, side_question_id,
                    _cancel_status(result), _cancel_final_status(result))
            call.deleteLater()

        call.settled.connect(_settled)
        token = call.start(partial(service.cancel, side_question_id))
        if not token:
            self._retired_cancels.pop(serial, None)
            call.deleteLater()
            log.warning("%s：无法启动后台取消（%s）", why, side_question_id)

    def _fail_cancel(self, question: str, side_question_id: str, message: str) -> None:
        self._discard_pending()
        self._clear_active()
        self._reset_cancel_state()
        self._show_result(failed_result(
            question, message, side_question_id=side_question_id))

    def _on_cancel_settled(self, result, error: str, token: int) -> None:
        if int(token) != int(self._cancel_token) or not self._cancel_id:
            return
        side_question_id = self._cancel_id
        question = self._cancel_question
        self._cancel_token = 0
        self._cancel_id = ""
        self._cancel_question = ""
        if not self._pending or self._active_id != side_question_id:
            if error:
                log.warning("旁路问答取消请求失败（%s）：%s", side_question_id, error)
            return
        if error:
            log.warning("取消旁路问答失败（%s）：%s", side_question_id, error)
            self._fail_cancel(question, side_question_id, f"取消失败：{error}")
            return
        status = _cancel_status(result)
        if status in ("cancel_requested", "already_finished"):
            # 取消已被受理或请求已结束：最终状态由 ask 的真实结果决定，
            # 界面保持「正在取消」，等待 _on_settled 展示后端事实。
            return
        if status == "not_found":
            self._fail_cancel(question, side_question_id,
                              "没有找到进行中的旁路问答，无法取消")
            return
        self._fail_cancel(
            question, side_question_id,
            f"取消返回了无法识别的状态：{status or '空'}")

    def _on_settled(self, result, error: str, token: int) -> None:
        if not self._pending or int(token) != int(self._token):
            return
        self._pending = False
        question = self._question
        side_question_id = self._active_id
        self._clear_active()
        if self._cancelling or self._cancel_id:
            self._cancel_call.cancel()
            self._reset_cancel_state()
        if result is None:
            self._last_status = "failed"
            self._completed_scope = None
            self._completed_id = ""
            self._show_result(failed_result(
                question, error or "旁路问答失败",
                side_question_id=side_question_id))
            return
        mapping = result_mapping(result)
        if not mapping.get("question"):
            mapping["question"] = question
        if not mapping.get("sideQuestionId"):
            mapping["sideQuestionId"] = side_question_id
        self._last_status = str(mapping.get("status") or "failed")
        if self._last_status == "completed":
            self._completed_id = str(mapping["sideQuestionId"])
            self._completed_scope = self._current_scope
        else:
            self._completed_scope = None
            self._completed_id = ""
            self._last_result = mapping
        self._show_result(mapping)


__all__ = [
    "CANCELLED_STATUS",
    "CANCELLING_STATUS",
    "FAILED_STATUS",
    "PENDING_STATUS",
    "SideQuestionController",
    "SideQuestionTarget",
    "cancelled_result",
    "cancelling_result",
    "failed_result",
    "next_side_question_id",
    "pending_result",
    "result_mapping",
]
