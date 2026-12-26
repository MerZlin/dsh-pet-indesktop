from __future__ import annotations

import shiboken6
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics, QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .identity import WhaleAvatar
from .markdown_reply import MarkdownReply, MarkdownTextView
from .theme import C, RunningPulseDot, StatusGlyph
from .widgets import TraceGroup


class UserBubble(QWidget):
    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.text = str(text or "")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 2)
        lay.addStretch(1)
        self.bubble = QFrame(self)
        self.bubble.setObjectName("userBubble")
        bl = QVBoxLayout(self.bubble)
        bl.setContentsMargins(15, 9, 15, 10)
        self.lab = QLabel(self.text, self.bubble)
        self.lab.setObjectName("userText")
        self.lab.setWordWrap(True)
        self.lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bl.addWidget(self.lab)
        lay.addWidget(self.bubble, 0)

    def fit_width(self, column_width: int):
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(14)
        fm = QFontMetrics(f)
        lines = self.text.split("\n")
        longest = max((fm.horizontalAdvance(s) for s in lines), default=80)
        col_w = max(280, int(column_width or 700))
        max_w = max(280, min(660, int(col_w * 0.70)))
        bw = min(max_w, max(120, longest + 36))
        self.bubble.setFixedWidth(bw)


class TurnBlock(QWidget):
    retryRequested = Signal(str)
    readFullOutputRequested = Signal(object, str)
    openModelSettingsRequested = Signal()

    def __init__(
        self,
        prompt: str = "",
        model_label: str = "",
        running: bool = True,
        reduced_motion: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.prompt = str(prompt or "")
        self.model_label = str(model_label or "")
        self._running = bool(running)
        self.reduced_motion = bool(reduced_motion)
        self._last_body = ""
        self._finalized = False
        self._pending_body = ""
        self._body_flush_timer = QTimer(self)
        self._body_flush_timer.setSingleShot(True)
        self._body_flush_timer.setInterval(80)
        self._body_flush_timer.timeout.connect(self._apply_body_now)
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.setInterval(1400)
        self._copy_timer.timeout.connect(self._restore_copy_label)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.root_lay = lay

        head = QHBoxLayout()
        head.setSpacing(8)
        self.avatar = WhaleAvatar("working" if running else "idle", 34, reduced_motion=self.reduced_motion)
        head.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignVCenter)
        name = QLabel("肥鱼")
        name.setObjectName("assistantName")
        head.addWidget(name)
        self.model_lab = QLabel(self.model_label)
        self.model_lab.setObjectName("mutedText")
        self.model_lab.setStyleSheet(f"color: {C['muted']}; font-size: 12px; background: transparent;")
        self.model_lab.setVisible(bool(self.model_label))
        head.addWidget(self.model_lab)
        self.live_dot = RunningPulseDot(True)
        self.live_dot.set_active(running)
        self.live_dot.setVisible(running)
        head.addWidget(self.live_dot)
        self.status_label = QLabel("正在执行…" if running else "")
        if running:
            self.status_label.setStyleSheet(f"color: {C['accent']}; font-size: 12px; font-weight: 500; background: transparent;")
        else:
            self.status_label.setStyleSheet(f"color: {C['muted']}; font-size: 12px; background: transparent;")
        self.status_label.setObjectName("mutedText")
        self.status_label.setVisible(bool(running))
        head.addWidget(self.status_label)
        head.addStretch(1)

        self.copy_btn = QPushButton("复制")
        self.copy_btn.setProperty("role", "replyCopy")
        self.copy_btn.setObjectName("ghostAction")
        self.copy_btn.setAutoDefault(False)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.clicked.connect(self.copy_answer)
        head.addWidget(self.copy_btn)
        self.retry_btn = QPushButton("重新生成")
        self.retry_btn.setObjectName("ghostAction")
        self.retry_btn.setAutoDefault(False)
        self.retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_btn.clicked.connect(lambda: self.retryRequested.emit(self.prompt))
        head.addWidget(self.retry_btn)
        lay.addLayout(head)

        self.body_host = QWidget(self)
        self.body_lay = QVBoxLayout(self.body_host)
        self.body_lay.setContentsMargins(0, 0, 0, 0)
        self.body_lay.setSpacing(0)
        lay.addWidget(self.body_host)

        self.failure_banner = QFrame(self)
        self.failure_banner.setObjectName("turnFailureBanner")
        fb_lay = QVBoxLayout(self.failure_banner)
        fb_lay.setContentsMargins(12, 9, 12, 10)
        fb_lay.setSpacing(4)
        fb_row = QHBoxLayout()
        fb_row.setSpacing(8)
        self.failure_glyph = StatusGlyph("failed", 14, self.failure_banner)
        fb_row.addWidget(self.failure_glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        self.failure_reason_lab = QLabel("", self.failure_banner)
        self.failure_reason_lab.setObjectName("turnFailureReason")
        self.failure_reason_lab.setWordWrap(True)
        self.failure_reason_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        fb_row.addWidget(self.failure_reason_lab, 1)
        self.failure_settings_btn = QPushButton("模型设置", self.failure_banner)
        self.failure_settings_btn.setObjectName("smallRetry")
        self.failure_settings_btn.setAutoDefault(False)
        self.failure_settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.failure_settings_btn.clicked.connect(self.openModelSettingsRequested.emit)
        fb_row.addWidget(self.failure_settings_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.failure_retry_btn = QPushButton("重试本轮", self.failure_banner)
        self.failure_retry_btn.setObjectName("smallRetry")
        self.failure_retry_btn.setAutoDefault(False)
        self.failure_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.failure_retry_btn.clicked.connect(self._emit_banner_retry)
        fb_row.addWidget(self.failure_retry_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        fb_lay.addLayout(fb_row)
        self.failure_detail_lab = QLabel("", self.failure_banner)
        self.failure_detail_lab.setObjectName("turnFailureDetail")
        self.failure_detail_lab.setWordWrap(True)
        self.failure_detail_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.failure_detail_lab.setContentsMargins(22, 0, 0, 0)
        fb_lay.addWidget(self.failure_detail_lab)
        self.failure_banner.setVisible(False)
        lay.addWidget(self.failure_banner)

        self.reason_btn = QPushButton("思考过程", self)
        self.reason_btn.setObjectName("ghostAction")
        self.reason_btn.setCheckable(True)
        self.reason_btn.setAutoDefault(False)
        self.reason_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reason_btn.clicked.connect(self._toggle_reason)
        self.reason_btn.hide()
        lay.addWidget(self.reason_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.reason_frame = QFrame(self)
        self.reason_frame.setObjectName("toolDetail")
        rf_lay = QVBoxLayout(self.reason_frame)
        rf_lay.setContentsMargins(12, 9, 12, 10)
        self.reason_lab = QLabel("", self.reason_frame)
        self.reason_lab.setObjectName("mutedText")
        self.reason_lab.setWordWrap(True)
        self.reason_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rf_lay.addWidget(self.reason_lab)
        self.reason_frame.hide()
        lay.addWidget(self.reason_frame)

        self.tools_group = TraceGroup("执行过程", self)
        self.tools_group.readFullOutputRequested.connect(self.readFullOutputRequested.emit)
        self.tools_group.setVisible(False)
        lay.addWidget(self.tools_group)

        self.copy_btn.hide()
        self.retry_btn.hide()
        self._live_view: MarkdownTextView | None = None

    def _toggle_reason(self, on: bool):
        self.reason_frame.setVisible(bool(on))

    def set_reasoning(self, text: str):
        text = str(text or "").strip()
        self.reason_lab.setText(text)
        self.reason_btn.setVisible(bool(text))
        if not text:
            self.reason_frame.setVisible(False)

    def set_model_label(self, model_label: str):
        model = str(model_label or "").strip()
        if model:
            self.model_label = model
            self.model_lab.setText(model)
            self.model_lab.setVisible(True)

    def _emit_banner_retry(self):
        if self.prompt and not self._running:
            self.retryRequested.emit(self.prompt)

    def _apply_failure_spec(self, spec: dict):
        self.failure_reason_lab.setText(str(spec.get("reason", "") or ""))
        detail = str(spec.get("detail", "") or "")
        self.failure_detail_lab.setText(detail)
        self.failure_detail_lab.setVisible(bool(detail))
        self.failure_settings_btn.setVisible(bool(spec.get("show_settings")))
        self.failure_banner.setVisible(bool(spec.get("visible")))

    def set_status(self, text: str, *, running: bool | None = None, failed: bool = False, stopped: bool = False):
        from types import SimpleNamespace
        from .presentation import failure_notice_spec

        if running is not None:
            self._running = bool(running)
        if not failed or self._running:
            self.failure_banner.setVisible(False)
        elif not self.failure_banner.isVisible() and str(text or "").strip():
            self._apply_failure_spec(failure_notice_spec(SimpleNamespace(
                terminal_state="failed", summary=str(text or "").strip(), summary_detail="", summary_kind="failed",
            )))
        self.live_dot.setVisible(self._running)
        self.live_dot.set_active(self._running)
        self.status_label.setText(str(text or ""))
        self.status_label.setVisible(bool(str(text or "").strip()))
        if self._running:
            self.status_label.setStyleSheet(f"color: {C['accent']}; font-size: 12px; font-weight: 500; background: transparent;")
            self.avatar.set_state("working")
        else:
            self.status_label.setStyleSheet(
                f"color: {C['danger']}; font-size: 12px; background: transparent;" if failed else f"color: {C['muted']}; font-size: 12px; background: transparent;"
            )
            self.avatar.set_state("failed" if failed else ("idle" if stopped else "done"))
        can_retry = (not self._running) and bool(self.prompt)
        self.retry_btn.setEnabled(can_retry)
        self.retry_btn.setVisible(can_retry and not self.failure_banner.isVisible())
        self.failure_retry_btn.setEnabled(can_retry)
        self.failure_retry_btn.setVisible(bool(self.prompt))

    def set_tools(self, rows, tools_total: int = 0, workspace: str = ""):
        from .presentation import is_internal_task_tool, tool_trace_spec

        filtered = [r for r in (rows or ()) if not is_internal_task_tool(getattr(r, "tool_name", ""))]
        specs = [tool_trace_spec(r, workspace=workspace) for r in filtered]
        label = f"执行过程 · {len(specs)} 步" if specs else "执行过程"
        self.tools_group.set_rows(specs, label=label)
        self.tools_group.setVisible(bool(specs))
        self.updateGeometry()

    def set_body(self, text: str, *, final: bool = False, coalesce: bool = False):
        text = str(text or "")
        if final and text == self._last_body and self._finalized:
            return
        if coalesce and self._running and not final:
            self._pending_body = text
            if not self._body_flush_timer.isActive():
                self._body_flush_timer.start()
            return
        self._body_flush_timer.stop()
        self._apply_body_text(text, final=final)

    def _apply_body_now(self):
        self._apply_body_text(self._pending_body, final=False)

    def _apply_body_text(self, text: str, *, final: bool):
        if text == self._last_body and (self._finalized == final or self._live_view is not None):
            if not final:
                return
        self._last_body = text
        use_rich = final and bool(text.strip())
        if use_rich:
            if self._finalized:
                return
            self._clear_body_host()
            reply = MarkdownReply(text, self.body_host)
            self.body_lay.addWidget(reply)
            self._live_view = None
            self._finalized = True
        else:
            if self._finalized or self._live_view is None:
                self._clear_body_host()
                if not text:
                    self.body_host.setVisible(False)
                    self._live_view = None
                    return
                self._live_view = MarkdownTextView(text, self.body_host)
                self.body_lay.addWidget(self._live_view)
            else:
                self._live_view.set_markdown(text)
            self._finalized = False
        self.body_host.setVisible(bool(text.strip()))
        self.copy_btn.setVisible((not self._running) and bool(text.strip()))
        self.updateGeometry()

    def _clear_body_host(self):
        while self.body_lay.count():
            it = self.body_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._live_view = None

    def apply_view(self, view, *, terminal_override: str = "", workspace: str = "") -> None:
        term = str(getattr(view, "terminal_state", "") or "")
        running = not bool(term)
        body = str(getattr(view, "answer_text", "") or "")
        from .presentation import failure_notice_spec, terminal_status_text

        status = (
            str(getattr(view, "summary", "") or "").strip() or "正在执行…"
        ) if running else (
            terminal_override or terminal_status_text(
                term, str(getattr(view, "summary", "") or ""),
                str(getattr(view, "verification_status", "") or ""),
                str(getattr(view, "summary_kind", "") or ""),
            )
        )
        failed = (not running) and (term == "failed" or str(getattr(view, "summary_kind", "") or "") == "failed")
        stopped = term == "cancelled"
        if failed:
            self._apply_failure_spec(failure_notice_spec(view))
        self.set_status(status, running=running, failed=failed, stopped=stopped)
        self.set_body(body, final=not running, coalesce=running)
        tools = tuple(getattr(view, "tools", ()) or ())
        tools_total = int(getattr(view, "tools_total", len(tools)) or 0)
        self.set_tools(tools, tools_total, workspace=workspace)
        self.set_reasoning(str(getattr(view, "reasoning", "") or ""))

    def copy_answer(self):
        if not self._last_body:
            return
        QGuiApplication.clipboard().setText(self._last_body)
        self.copy_btn.setText("已复制")
        self._copy_timer.start()

    def _restore_copy_label(self):
        if shiboken6.isValid(self):
            self.copy_btn.setText("复制")
