# -*- coding: utf-8 -*-
"""`/undo` 的后台控制、回执与停止入口；面板只继承这一份实现。"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, Signal

from . import turn_rewind
from .problem_notice import PROBLEM_REWIND

UNDO_RUNNING_TEXT = "上一次撤回还没做完（大目录要一两秒），等它一下"


class _UndoHop(QObject):
    """把 worker 的恢复报告投到 GUI；两个载荷都用 object，不持有面板。"""

    finished = Signal(object, object)


class UndoUIMixin:
    """恢复不在 GUI 线程执行；等待期间停止键仍属于这个后台回合。"""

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
        hop = _UndoHop()
        hop.finished.connect(self._on_undo_finished, Qt.ConnectionType.QueuedConnection)
        self._undo_job = {"token": token, "turn": turn, "hop": hop, "sink": sink}
        self.stop_button.show()

        def work() -> None:
            report = sink.restore()
            hop.finished.emit(report, token)

        threading.Thread(target=work, name="assistant-undo", daemon=True).start()
        said = "正在撤回…（目录大的话要一两秒）"
        self._set_state(said, kind="busy")
        return said

    def _on_undo_finished(self, report, token) -> None:
        """在 GUI 线程显示真实报告，收起停止键与本轮入口，再补跑欠下的收口。"""
        job = self._undo_job
        if job is None or str(token) != str(job["token"]):
            return
        self._undo_job = None
        self.stop_button.setVisible(self._busy)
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
