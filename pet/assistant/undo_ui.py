# -*- coding: utf-8 -*-
"""`/undo` 的后台控制、回执与停止入口；面板只继承这一份实现。"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, Signal

from .. import qt_delivery
from . import turn_rewind
from .problem_notice import PROBLEM_REWIND

UNDO_RUNNING_TEXT = "上一次撤回还没做完（大目录要一两秒），等它一下"
#: 投递口在 GUI 侧登记表里的记号（worker 只认它，不碰 hop）。
_UNDO_SURFACE_TOKEN = 1


class _UndoHop(QObject):
    """把 worker 的恢复报告投到 GUI。

    **挂在面板上**（生产里是 `AssistantPanel`）：C++ 析构由父对象在 GUI 线程完成，
    与最后一个 Python 引用落在哪根线程无关。worker 侧只拿 `borrowed_channel` 的记号
    句柄，不持有本对象；关窗先清 `_undo_job` 之后，wrapper 的最后一次释放仍在 GUI 线程。
    """

    finished = Signal(object, object)


class UndoUIMixin:
    """恢复不在 GUI 线程执行；等待期间停止键仍属于这个后台回合。"""

    def _undo_job_context(self) -> tuple:
        """起手那一刻的会话归属与代际（宿主没有这两格时返回 None）。"""
        context = None
        context_of = getattr(self, "_composer_context", None)
        if callable(context_of):
            try:
                context = context_of()
            except Exception:  # noqa: BLE001 - 取不到上下文就不拿它作废回执
                context = None
        return context, getattr(self, "_session_generation", None)

    def _undo_receipt_is_stale(self, job) -> bool:
        """迟到回执是否属于已经切走的会话/编辑代际。"""
        context, generation = job.get("context"), job.get("generation")
        if generation is not None:
            current = getattr(self, "_session_generation", None)
            if current is not None:
                return current != generation
        context_of = getattr(self, "_composer_context", None)
        if context is not None and callable(context_of):
            try:
                return context_of() != context
            except Exception:  # noqa: BLE001 - 上下文读不出来按已切走处理
                return True
        return False

    def _sync_undo_runtime(self) -> None:
        sync = getattr(self, "_sync_runtime_state", None)
        if callable(sync):
            sync()
        else:
            busy = bool(getattr(self, "_busy", False) or self._undo_job is not None)
            self.stop_button.setVisible(busy)

    def undo_turn(self, turn_id: str = "") -> str:
        """起手一次幂等恢复；立即返回的是进行中事实，不是恢复回执。"""
        turn = str(turn_id or "").strip() or self._undo_target_turn()
        if self._busy:
            self._pending_rewind_turn = ""
            return "这一轮还在跑，先按停止再撤回"
        if self._undo_job is not None:
            self._pending_rewind_turn = ""
            return UNDO_RUNNING_TEXT
        sink = self._rewind_for(turn)
        self._pending_rewind_turn = ""
        if sink is None:
            return "还没有可以撤回的一轮"

        self._undo_seq += 1
        token = f"{self._undo_seq}:{turn}"
        post = self._undo_post_for()
        context, generation = self._undo_job_context()
        said = "正在撤回…（目录大的话要一两秒）"
        self._undo_job = {
            "token": token, "turn": turn, "sink": sink,
            "context": context, "generation": generation, "state": said,
        }
        self.stop_button.show()
        self._sync_undo_runtime()

        def work() -> None:
            report = sink.restore()
            # 面板已经销毁时投递口返回 False（登记表里没有它了），不抛、不碰 Qt。
            post(report, token)

        threading.Thread(target=work, name="assistant-undo", daemon=True).start()
        self._set_state(said, kind="busy")
        return said

    def _undo_post_for(self):
        """第一次撤回时建跳板并挂到面板上；worker 侧只拿记号句柄。

        跳板的强引用在 GUI 侧（面板 + 登记表）：面板销毁时 C++ 随之析构，登记表摘掉，
        worker 帧里从来没有它。
        """
        post = getattr(self, "_undo_post", None)
        if post is not None:
            return post
        board = qt_delivery.SurfaceRegistry("assistant-undo")
        hop = _UndoHop(self)
        hop.finished.connect(
            self._on_undo_finished, Qt.ConnectionType.QueuedConnection)
        board.track(_UNDO_SURFACE_TOKEN, hop)
        self._undo_hop = hop
        self._undo_surfaces = board
        self._undo_post = qt_delivery.borrowed_channel(
            board, _UNDO_SURFACE_TOKEN, "finished")
        return self._undo_post

    def _on_undo_finished(self, report, token) -> None:
        """在 GUI 线程显示真实报告，收起停止键与本轮入口，再补跑欠下的收口。"""
        job = self._undo_job
        if job is None or str(token) != str(job["token"]):
            return
        self._undo_job = None
        if self._undo_receipt_is_stale(job):
            # 会话已经切走/重载：旧会话的回执与欠下的收口都不许写进新现场。
            self._rewind_owed = []
            state_text = getattr(self, "state_text", None)
            if callable(state_text) and job.get("state") and state_text() == job["state"]:
                self._set_state("")
            self._sync_undo_runtime()
            return
        self._sync_undo_runtime()
        turn = str(job["turn"] or "")
        restored = [item for item in report.results if item.status == turn_rewind.STATUS_RESTORED]
        blocked = report.refused + report.failed
        self._hide_rewind_entries(turn)
        if report.ok:
            self._clear_problem(PROBLEM_REWIND)
            if not report.restored:
                self._set_state(f"这一轮改过的 {len(report.results)} 处已经是改前状态，不用再撤")
            else:
                self._set_state(f"撤回了 {report.restored} 处{self._rewind_names(restored)}")
        else:
            reason = report.reason or "这一轮没有可恢复的快照"
            detail = "\n".join(
                f"{item.path}：{item.reason}" for item in report.results
                if item.reason and item.status in (
                    turn_rewind.STATUS_REFUSED, turn_rewind.STATUS_FAILED))
            if report.restored:
                text = f"撤回了 {report.restored} 处，{blocked} 处没动 —— {reason}"
            else:
                text = f"没撤回：{reason}"
            self._set_problem(PROBLEM_REWIND, text, detail=detail)
            self._set_state(text)
        self._flush_rewind_owed()

    @staticmethod
    def _rewind_names(items) -> str:
        """最多列三个名字；同名用父目录区分，后面还有就只说「等」。"""
        seen: dict = {}
        for item in items:
            parts = str(item.path or "").replace("\\", "/").split("/")
            name = parts[-1]
            if name:
                seen[name] = seen.get(name, 0) + 1
        names: list = []
        for item in items:
            parts = [part for part in str(item.path or "").replace("\\", "/").split("/") if part]
            if not parts:
                continue
            label = parts[-1]
            if seen.get(label, 0) > 1 and len(parts) > 1:
                label = f"{parts[-2]}/{label}"
            if label not in names:
                names.append(label)
        if not names:
            return ""
        head = "、".join(names[:3])
        return f"：{head}" + (" 等" if len(names) > 3 else "")

    def _hide_rewind_entries(self, turn_id: str) -> None:
        """只收起本轮卡上的入口，别的轮次不动。"""
        target = str(turn_id or "")
        for bubble in self._bubbles:
            getter = getattr(bubble, "rewind_target", None)
            if callable(getter) and str(getter() or "") == target:
                bubble.set_rewind_available("", 0)
