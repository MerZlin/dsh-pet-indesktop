# -*- coding: utf-8 -*-
"""K3.2 鱼群活动面板、真实审批/提问/确认卡、全量命令面板与输入台（纯视图，信号驱动）。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QButtonGroup,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pet.chat.attachment_tray import AttachmentTextEdit

from . import k32_theme, task_tree as tt
from .k32_chrome import (
    ChevronButton,
    ClickFrame,
    ContextUsageButton,
    ElidedLabel,
    clear_layout,
    icon,
)
from .status_glyph import (
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_STOPPED,
    StatusGlyph,
)

C = k32_theme.K32_TOKENS


def _child_glyph_state(status: str) -> str:
    if status in tt.LIVE_STATUSES:
        return STATE_RUNNING
    if status in tt.DELIVERED_STATUSES or status == "settled":
        return STATE_DONE
    if status == "failed" or status == "refused":
        return STATE_FAILED
    if status == "cancelled":
        return STATE_STOPPED
    return STATE_PENDING


def child_elapsed_text(row) -> str:
    ms = int(getattr(row, "wall_clock_ms", 0) or 0)
    if ms <= 0:
        return ""
    sec = ms / 1000.0
    return f"{sec:.1f}s" if sec < 60 else f"{int(sec // 60)}分{int(sec % 60)}秒"


class FishMemberView(QFrame):
    cancelRequested = Signal(str)
    toggled = Signal()

    def __init__(self, child_row, expanded: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("fishRow")
        self._expanded = bool(expanded)
        self._row = child_row
        self.task_id = str(getattr(child_row, "task_id", "") or "")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 3, 10, 5)
        lay.setSpacing(4)

        self.head = ClickFrame(self)
        self.head.setObjectName("toolHeader")
        self.head.setMinimumHeight(36)
        h = QHBoxLayout(self.head)
        h.setContentsMargins(6, 2, 6, 2)
        h.setSpacing(8)
        self.glyph = StatusGlyph(_child_glyph_state(child_row.status), self.head)
        h.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name_lab = ElidedLabel(str(getattr(child_row, "role_name", "") or ""), "fishMemberName")
        self.name_lab.setMaximumWidth(180)
        h.addWidget(self.name_lab, 0)
        task_txt = (
            str(getattr(child_row, "progress_note", "") or "")
            or str(getattr(child_row, "note", "") or "")
            or self.task_id or "子任务"
        )
        self.task_lab = ElidedLabel(task_txt, "mutedText")
        self.task_lab.setMinimumWidth(40)
        h.addWidget(self.task_lab, 1)

        self.model_lab = ElidedLabel(str(getattr(child_row, "model_id", "") or "模型未标"), "fishModelTag")
        self.model_lab.setMaximumWidth(180)
        h.addWidget(self.model_lab, 0)
        self.meta_lab = QLabel("", self.head)
        self.meta_lab.setObjectName("toolMeta")
        h.addWidget(self.meta_lab, 0)

        self.cancel_btn = QPushButton("停止", self.head)
        self.cancel_btn.setObjectName("smallStop")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        h.addWidget(self.cancel_btn, 0)

        self.toggle_btn = QPushButton("详情", self.head)
        self.toggle_btn.setObjectName("ghostAction")
        self.toggle_btn.setAutoDefault(False)
        self.toggle_btn.clicked.connect(self.toggle)
        h.addWidget(self.toggle_btn)
        self.head.clicked.connect(self.toggle)
        lay.addWidget(self.head)

        self.detail = QFrame(self)
        self.detail.setObjectName("toolDetail")
        d = QVBoxLayout(self.detail)
        d.setContentsMargins(10, 7, 10, 8)
        d.setSpacing(4)
        self.detail_lab = QLabel("", self.detail)
        self.detail_lab.setWordWrap(True)
        self.detail_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail_lab.setObjectName("fishDetailText")
        d.addWidget(self.detail_lab)
        lay.addWidget(self.detail)

        self.update_row(child_row)

    def primary_text(self) -> str:
        role = str(getattr(self._row, "role_name", "") or "")
        return role or str(getattr(self._row, "task_id", "") or "子任务")

    def update_row(self, child_row):
        self._row = child_row
        self.task_id = str(getattr(child_row, "task_id", "") or "")
        self.glyph.set_state(_child_glyph_state(child_row.status))
        role = str(getattr(child_row, "role_name", "") or "")
        self.name_lab.setText(role)
        self.name_lab.setVisible(bool(role))
        task_txt = (
            str(getattr(child_row, "progress_note", "") or "")
            or str(getattr(child_row, "note", "") or "")
            or self.task_id or "子任务"
        )
        self.task_lab.setText(task_txt)
        model = str(getattr(child_row, "model_id", "") or "")
        self.model_lab.setText(model or "模型未标")
        status_text = tt.STATUS_TEXT.get(child_row.status, str(child_row.status or "未知状态"))
        meta_parts = [status_text]
        el = child_elapsed_text(child_row)
        if el:
            meta_parts.append(el)
        if getattr(child_row, "cancel_requested", False) and child_row.status in tt.LIVE_STATUSES:
            meta_parts.append("停止已请求")
        self.meta_lab.setText(" · ".join(meta_parts))

        stop = self.task_id and (child_row.status in tt.STOPPABLE_STATUSES) and not getattr(child_row, "cancel_requested", False)
        self.cancel_btn.setVisible(bool(stop))
        self.cancel_btn.setEnabled(bool(stop))

        bits = []
        for label, val in (
            ("进展", str(getattr(child_row, "progress_note", "") or "")),
            ("最近返回", str(getattr(child_row, "note", "") or "")),
            ("未派出原因", str(getattr(child_row, "refusal", "") or "")),
            ("执行模型", model),
            ("任务 id", self.task_id),
        ):
            if val:
                bits.append(f"{label}：{val}")
        req = int(getattr(child_row, "requests", 0) or 0)
        if req:
            bits.append(f"已计请求：{req} 次")
        self.detail_lab.setText("\n".join(bits) if bits else "该子任务暂无可展开的详情事实")
        self.detail.setVisible(self._expanded)

    def _on_cancel(self):
        self.cancel_btn.setEnabled(False)
        self.cancelRequested.emit(self.task_id)

    def toggle(self):
        self._expanded = not self._expanded
        self.detail.setVisible(self._expanded)
        self.toggled.emit()


class K32FishPanel(QFrame):
    childCancelRequested = Signal(str)
    stopAllRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("fishPanel")
        self._expanded = True
        self._expanded_ids: set[str] = set()
        self._rows_data = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.head = ClickFrame(self)
        self.head.setObjectName("fishHeader")
        self.head.setMinimumHeight(40)
        h = QHBoxLayout(self.head)
        h.setContentsMargins(12, 6, 10, 6)
        h.setSpacing(8)
        self.glyph = StatusGlyph(STATE_PENDING, self.head)
        h.addWidget(self.glyph, 0)
        self.title_lab = QLabel("子任务", self.head)
        self.title_lab.setObjectName("fishTitle")
        h.addWidget(self.title_lab, 0)
        self.summary_lab = ElidedLabel("", "toolMeta")
        h.addWidget(self.summary_lab, 1)
        self.stop_all_btn = QPushButton("全部停止", self.head)
        self.stop_all_btn.setObjectName("ghostAction")
        self.stop_all_btn.setAutoDefault(False)
        self.stop_all_btn.clicked.connect(lambda: self.stopAllRequested.emit())
        h.addWidget(self.stop_all_btn, 0)
        self.toggle_btn = QPushButton("收起", self.head)
        self.toggle_btn.setObjectName("ghostAction")
        self.toggle_btn.setAutoDefault(False)
        self.toggle_btn.clicked.connect(self.toggle_body)
        h.addWidget(self.toggle_btn)
        self.head.clicked.connect(self.toggle_body)
        outer.addWidget(self.head)

        self.body = QFrame(self)
        body_lay = QVBoxLayout(self.body)
        body_lay.setContentsMargins(6, 4, 6, 6)
        body_lay.setSpacing(0)
        self.scroll = QScrollArea(self.body)
        self.scroll.setObjectName("fishMembersScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        host = QWidget()
        host.setObjectName("fishMembersHost")
        host.setStyleSheet("QWidget#fishMembersHost { background: transparent; }")
        self.members_lay = QVBoxLayout(host)
        self.members_lay.setContentsMargins(0, 0, 0, 0)
        self.members_lay.setSpacing(0)
        self.members_lay.addStretch(1)
        self.scroll.setWidget(host)
        body_lay.addWidget(self.scroll)
        outer.addWidget(self.body)
        self.members: list[FishMemberView] = []
        self._member_views: dict[str, FishMemberView] = {}
        self.hide()

    def toggle_body(self):
        self._expanded = not self._expanded
        self.body.setVisible(self._expanded)
        self.toggle_btn.setText("收起" if self._expanded else "展开")

    def set_expanded(self, value: bool):
        self._expanded = bool(value)
        self.body.setVisible(self._expanded)
        self.toggle_btn.setText("收起" if self._expanded else "展开")

    def stoppable_ids(self) -> list[str]:
        return [r.task_id for r in self.members if r.cancel_btn.isVisible() and r.task_id]

    def _member_key(self, row, idx: int) -> str:
        tid = str(getattr(row, "task_id", "") or "")
        return tid or f"{row.get('parent_turn', '') if isinstance(row, dict) else ''}:order-{getattr(row, 'order', idx)}:{idx}"

    def _on_member_toggled(self, w):
        if w._expanded:
            self._expanded_ids.add(w._panel_key)
        else:
            self._expanded_ids.discard(w._panel_key)
        self._fit_scroll_height()

    def _fit_scroll_height(self):
        est = 10
        for w in self.members:
            est += w.head.minimumHeight() + (w.detail.sizeHint().height() if w._expanded else 0) + 6
        self.scroll.setFixedHeight(min(280, max(56, est)))

    def set_members(self, rows):
        self._rows_data = list(rows or ())
        if not self._rows_data:
            self.members = []
            self._member_views = {}
            clear_layout(self.members_lay)
            self.members_lay.addStretch(1)
            self.hide()
            self.updateGeometry()
            return

        has_role = any(str(getattr(r, "role_name", "") or "") for r in self._rows_data)
        self.title_lab.setText("鱼群" if has_role else "子任务")
        counts = Counter(str(getattr(r, "status", "") or "") for r in self._rows_data)
        order = ("running", "spawned", "queued", "committed", "settled", "failed", "cancelled",
                 "refused", "conflict", "unreported", "unknown", "unreadable")
        parts = [f"{len(self._rows_data)} 个"]
        for st in order:
            n = counts.get(st, 0)
            if n:
                parts.append(f"{tt.STATUS_TEXT.get(st, st)} {n}")
        known = sum(counts.get(st, 0) for st in order)
        if len(self._rows_data) > known:
            parts.append(f"其他状态 {len(self._rows_data) - known}")
        self.summary_lab.setText(" · ".join(parts))

        any_live = any(r.status in tt.LIVE_STATUSES for r in self._rows_data)
        any_failed = any(r.status in tt.FAILED_STATUSES for r in self._rows_data)
        self.glyph.set_state(STATE_RUNNING if any_live else (STATE_FAILED if any_failed else STATE_DONE))
        stoppable = any(r.status in tt.STOPPABLE_STATUSES for r in self._rows_data)
        self.stop_all_btn.setVisible(stoppable)

        wanted_keys = [self._member_key(r, i) for i, r in enumerate(self._rows_data)]
        for key in list(self._member_views):
            if key not in wanted_keys:
                w = self._member_views.pop(key)
                self.members_lay.removeWidget(w)
                w.hide()
                w.deleteLater()
                ordered_widgets = []
        for idx, row in enumerate(self._rows_data):
            key = wanted_keys[idx]
            w = self._member_views.get(key)
            if w is None:
                exp = key in self._expanded_ids
                w = FishMemberView(row, exp, self)
                w._panel_key = key
                w.cancelRequested.connect(self.childCancelRequested.emit)
                w.toggled.connect(lambda w=w: self._on_member_toggled(w))
                self._member_views[key] = w
            else:
                w._expanded = key in self._expanded_ids
                w.update_row(row)
            ordered_widgets.append(w)
        while self.members_lay.count():
            self.members_lay.takeAt(0)
        for pos, w in enumerate(ordered_widgets):
            self.members_lay.addWidget(w)
        self.members = ordered_widgets
        self.members_lay.addStretch(1)
        self._fit_scroll_height()
        self.body.setVisible(self._expanded)
        self.setVisible(True)
        self.updateGeometry()


class K32ApprovalCard(QFrame):
    decided = Signal(str, str)  # request_id, decision ("allow" / "deny")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("approvalCard")
        self._request_id = ""
        self._submitting = False
        self._receipt_timer = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)

        self.pending = QWidget(self)
        p = QVBoxLayout(self.pending)
        p.setContentsMargins(0, 0, 0, 0)
        p.setSpacing(8)
        kicker = QHBoxLayout()
        self.kicker_lab = QLabel("需要授权", self.pending)
        self.kicker_lab.setObjectName("k32Kicker")
        kicker.addWidget(self.kicker_lab)
        kicker.addStretch(1)
        esc_hint = QLabel("Esc 拒绝 · 等待期间回合暂停", self.pending)
        esc_hint.setObjectName("mutedText")
        kicker.addWidget(esc_hint)
        p.addLayout(kicker)

        self.summary_lab = QLabel("", self.pending)
        self.summary_lab.setWordWrap(True)
        self.summary_lab.setObjectName("k32CardTitle")
        self.summary_lab.setStyleSheet("font-size: 13.5px; font-weight: 600;")
        p.addWidget(self.summary_lab)

        self.detail_box = QFrame(self.pending)
        self.detail_box.setObjectName("toolDetail")
        dl = QVBoxLayout(self.detail_box)
        dl.setContentsMargins(10, 7, 10, 8)
        self.detail_lab = QLabel("", self.detail_box)
        self.detail_lab.setWordWrap(True)
        self.detail_lab.setObjectName("mutedText")
        dl.addWidget(self.detail_lab)
        p.addWidget(self.detail_box)

        scope_row = QHBoxLayout()
        self.scope_lab = QLabel("仅本次审批有效；执行结果以回合投影为准", self.pending)
        self.scope_lab.setObjectName("mutedText")
        self.scope_lab.setWordWrap(True)
        scope_row.addWidget(self.scope_lab, 1)
        self.diff_btn = QPushButton("详情", self.pending)
        self.diff_btn.setObjectName("ghostAction")
        self.diff_btn.setAutoDefault(False)
        self.diff_btn.clicked.connect(self.toggle_detail)
        scope_row.addWidget(self.diff_btn)
        p.addLayout(scope_row)

        acts = QHBoxLayout()
        acts.addStretch(1)
        self.deny_btn = QPushButton("不允许", self.pending)
        self.deny_btn.setObjectName("outlineBtn")
        self.deny_btn.setAutoDefault(False)
        self.deny_btn.setDefault(False)
        self.deny_btn.clicked.connect(lambda: self.choose("deny"))
        self.allow_btn = QPushButton("允许这一次", self.pending)
        self.allow_btn.setObjectName("primarySmall")
        self.allow_btn.setAutoDefault(False)
        self.allow_btn.setDefault(False)
        self.allow_btn.clicked.connect(lambda: self.choose("allow"))
        for b in (self.deny_btn, self.allow_btn):
            acts.addWidget(b)
        p.addLayout(acts)
        lay.addWidget(self.pending)

        self.receipt = QWidget(self)
        r = QHBoxLayout(self.receipt)
        r.setContentsMargins(0, 0, 0, 0)
        r.setSpacing(8)
        self.receipt_glyph = StatusGlyph(STATE_DONE, self.receipt)
        r.addWidget(self.receipt_glyph)
        self.receipt_lab = QLabel("", self.receipt)
        self.receipt_lab.setWordWrap(True)
        r.addWidget(self.receipt_lab, 1)
        self.receipt.hide()
        lay.addWidget(self.receipt)
        self.hide()

    def has_pending(self) -> bool:
        return bool(self._request_id and not self._submitting and self.isVisible())

    def toggle_detail(self):
        show = self.detail_box.isHidden()
        self.detail_box.setVisible(show)
        self.diff_btn.setText("收起详情" if show else "详情")

    def present(self, pending, force_focus: bool = False):
        new_req = self._request_id != str(getattr(pending, "request_id", "") or "")
        self._request_id = str(getattr(pending, "request_id", "") or "")
        self._submitting = False
        if self._receipt_timer is not None:
            self._receipt_timer.stop()
        self.summary_lab.setText(str(getattr(pending, "summary", "") or "需要审批的操作"))
        child = str(getattr(pending, "child_task", "") or "")
        kicker_txt = "需要授权" if not child else f"需要授权 · 子任务 {child[:18]}"
        self.kicker_lab.setText(kicker_txt)
        self.detail_lab.setText(
            f"审批编号：{self._request_id}\n"
            f"「允许这一次」只放行这一次操作，「不允许」拒绝本次请求；权限规则由 Harness 按当前执行档执行。"
        )
        self.detail_box.setVisible(False)
        self.diff_btn.setText("详情")
        self.deny_btn.setEnabled(True)
        self.allow_btn.setEnabled(True)
        self.receipt.hide()
        self.pending.show()
        self.show()
        if new_req or force_focus:
            self.deny_btn.setFocus(Qt.FocusReason.TabFocusReason)

    def choose(self, decision: str):
        if not self.has_pending():
            return
        if decision not in ("allow", "deny"):
            return
        self._submitting = True
        self.deny_btn.setEnabled(False)
        self.allow_btn.setEnabled(False)
        self.decided.emit(self._request_id, decision)

    def show_submitting(self):
        self._submitting = True
        self.deny_btn.setEnabled(False)
        self.allow_btn.setEnabled(False)
        self.kicker_lab.setText("正在提交审批答复…")

    def show_receipt(self, text: str, ok: bool = True, *, auto_hide_ms: int = 4000):
        self._submitting = False
        self._request_id = ""
        self.pending.hide()
        self.receipt_glyph.set_state(STATE_DONE if ok else STATE_STOPPED)
        self.receipt_lab.setText(text)
        self.receipt.show()
        self.show()
        if auto_hide_ms > 0:
            from PySide6.QtCore import QTimer

            if self._receipt_timer is None:
                self._receipt_timer = QTimer(self)
                self._receipt_timer.setSingleShot(True)
                self._receipt_timer.timeout.connect(self._hide_receipt_if_idle)
            self._receipt_timer.start(auto_hide_ms)

    def _hide_receipt_if_idle(self):
        if not self._request_id and not self._submitting:
            self.hide()

    def mark_failed(self, text: str):
        self._submitting = False
        self.kicker_lab.setText(f"审批答复未送达：{text}"[:120])
        self.deny_btn.setEnabled(True)
        self.allow_btn.setEnabled(True)
        self.pending.show()
        self.receipt.hide()
        self.show()

    def reset(self):
        if self._receipt_timer is not None:
            self._receipt_timer.stop()
        self._request_id = ""
        self._submitting = False
        self.hide()


class K32QuestionCard(QFrame):
    answerRequested = Signal(object, str)
    deferRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("questionDock")
        self._question = None
        self._submitting = False
        self._groups = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)

        self.pending = QWidget(self)
        p = QVBoxLayout(self.pending)
        p.setContentsMargins(0, 0, 0, 0)
        p.setSpacing(8)
        top = QHBoxLayout()
        k = QLabel("模型向你提问 · 回合正在等待回答", self.pending)
        k.setObjectName("k32Kicker")
        self.kicker_lab = k
        top.addWidget(k)
        top.addStretch(1)
        esc = QLabel("Esc 暂收起卡片，不会替你作答", self.pending)
        esc.setObjectName("mutedText")
        top.addWidget(esc)
        p.addLayout(top)

        self.question_lab = QLabel("", self.pending)
        self.question_lab.setObjectName("k32CardTitle")
        self.question_lab.setWordWrap(True)
        self.question_lab.setStyleSheet("font-size: 14px; font-weight: 600;")
        p.addWidget(self.question_lab)

        self.options_host = QWidget(self.pending)
        self.options_lay = QVBoxLayout(self.options_host)
        self.options_lay.setContentsMargins(0, 0, 0, 0)
        self.options_lay.setSpacing(6)
        p.addWidget(self.options_host)

        self.custom_input = QLineEdit(self.pending)
        self.custom_input.setObjectName("k32QuestionCustom")
        self.custom_input.setPlaceholderText("也可以输入自己的回答（原样送回给模型）…")
        self.custom_input.textChanged.connect(self._sync_submit_state)
        self.custom_input.returnPressed.connect(self.submit_custom)
        p.addWidget(self.custom_input)

        acts = QHBoxLayout()
        acts.setSpacing(8)
        acts.addStretch(1)
        self.defer_btn = QPushButton("稍后回答", self.pending)
        self.defer_btn.setObjectName("outlineBtn")
        self.defer_btn.setAutoDefault(False)
        self.defer_btn.clicked.connect(self.defer)
        self.default_btn = QPushButton("按默认继续", self.pending)
        self.default_btn.setObjectName("outlineBtn")
        self.default_btn.setAutoDefault(False)
        self.default_btn.clicked.connect(self.submit_default)
        self.submit_btn = QPushButton("提交回答", self.pending)
        self.submit_btn.setObjectName("primarySmall")
        self.submit_btn.setAutoDefault(False)
        self.submit_btn.clicked.connect(self.submit_selected)
        for b in (self.defer_btn, self.default_btn, self.submit_btn):
            acts.addWidget(b)
        p.addLayout(acts)
        lay.addWidget(self.pending)

        self.receipt = QLabel("", self)
        self.receipt.setWordWrap(True)
        self.receipt.setObjectName("k32QuestionReceipt")
        self.receipt.hide()
        lay.addWidget(self.receipt)
        self.hide()

    def has_pending(self) -> bool:
        return bool(self._question is not None and not self._submitting and self.isVisible())

    def present(self, q, force_focus: bool = False):
        same = self._question is q or (
            self._question is not None
            and getattr(self._question, "question_id", None) == getattr(q, "question_id", None)
            and self.isVisible() and not self._submitting
        )
        self._question = q
        self._submitting = False
        if same and not force_focus:
            return
        self.question_lab.setText(str(getattr(q, "question", "") or "模型提问"))
        default_ans = str(getattr(q, "default_answer", "") or "")
        self.default_btn.setText(f"按默认：{default_ans[:16]}" if len(default_ans) > 16 else (f"按默认：{default_ans}" if default_ans else "按默认继续"))
        self.default_btn.setVisible(bool(default_ans))
        clear_layout(self.options_lay)
        self._groups = []
        options = [str(o) for o in (getattr(q, "options", ()) or ()) if str(o).strip()]
        group = QButtonGroup(self.options_host)
        group.setExclusive(True)
        self._groups.append(group)
        self._opt_buttons = []
        for opt in options[:8]:
            b = QPushButton(opt, self.options_host)
            b.setObjectName("optionChoiceBtn")
            b.setCheckable(True)
            b.setAutoDefault(False)
            b.setProperty("answerText", opt)
            b.toggled.connect(self._sync_submit_state)
            group.addButton(b)
            self.options_lay.addWidget(b)
            self._opt_buttons.append(b)
        if self._opt_buttons:
            self._opt_buttons[0].setChecked(True)
        self.custom_input.clear()
        self.kicker_lab.setText("模型向你提问 · 回合正在等待回答")
        self.defer_btn.setEnabled(True)
        self.default_btn.setEnabled(True)
        self.receipt.hide()
        self.pending.show()
        self.show()
        self._sync_submit_state()
        if self._opt_buttons and force_focus:
            self._opt_buttons[0].setFocus(Qt.FocusReason.TabFocusReason)

    def _sync_submit_state(self):
        has_opt = any(b.isChecked() for b in getattr(self, "_opt_buttons", []))
        has_text = bool(self.custom_input.text().strip())
        self.submit_btn.setEnabled(bool(self._question is not None and not self._submitting and (has_opt or has_text)))

    def _chosen_text(self) -> str:
        txt = self.custom_input.text().strip()
        if txt:
            return txt
        for b in getattr(self, "_opt_buttons", []):
            if b.isChecked():
                return str(b.property("answerText") or b.text())
        return ""

    def submit_selected(self):
        if not self.has_pending():
            return
        ans = self._chosen_text()
        if ans:
            self._emit_answer(ans)

    def submit_custom(self):
        if self.has_pending() and self.custom_input.text().strip():
            self._emit_answer(self.custom_input.text().strip())

    def submit_default(self):
        if self.has_pending() and self._question is not None:
            default_ans = str(getattr(self._question, "default_answer", "") or "")
            if default_ans:
                self._emit_answer(default_ans)

    def _emit_answer(self, answer: str):
        if self._question is None:
            return
        self._submitting = True
        self._sync_submit_state()
        self.defer_btn.setEnabled(False)
        self.default_btn.setEnabled(False)
        self.kicker_lab.setText("正在提交回答…")
        self.answerRequested.emit(self._question, answer)

    def defer(self):
        if not self._submitting:
            self.deferRequested.emit()

    def show_receipt(self, text: str, ok: bool = True):
        self._submitting = False
        self._question = None
        self.pending.hide()
        self.receipt.setText(text)
        self.receipt.setVisible(True)
        self.show()

    def mark_failed(self, text: str):
        self._submitting = False
        self.defer_btn.setEnabled(True)
        self.default_btn.setEnabled(True)
        self._sync_submit_state()
        self.receipt.setText(f"回答未送达：{text}")
        self.receipt.show()

    def reset(self):
        self.kicker_lab.setText("模型向你提问 · 回合正在等待回答")
        self._question = None
        self._submitting = False
        self.hide()


class K32CommandItem(ClickFrame):
    def __init__(self, candidate, parent=None):
        super().__init__(parent)
        self.candidate = candidate
        self.setObjectName("cmdItem")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 5, 10, 6)
        lay.setSpacing(1)
        top = QHBoxLayout()
        top.setSpacing(8)
        label = QLabel(candidate.label, self)
        label.setStyleSheet(f"font-weight: 600; color: {C['K32_INK']};")
        top.addWidget(label)
        hint = str(getattr(candidate.spec, "argument_hint", "") or "")
        if hint:
            hl = QLabel(hint, self)
            hl.setObjectName("mutedText")
            top.addWidget(hl)
        if getattr(candidate, "alias", ""):
            al = QLabel(f"别名 {candidate.alias}", self)
            al.setObjectName("mutedText")
            top.addWidget(al)
        top.addStretch(1)
        if getattr(candidate, "danger", False):
            dl = QLabel("需确认", self)
            dl.setStyleSheet(f"font-size: 11px; color: {C['K32_WARN_TEXT']};")
            top.addWidget(dl)
        lay.addLayout(top)
        summary_text = str(candidate.disabled or candidate.summary or candidate.title or "")
        sm = QLabel(summary_text, self)
        sm.setWordWrap(False)
        sm.setStyleSheet(f"font-size: 11.5px; color: {C['K32_WARN_TEXT'] if candidate.disabled else C['K32_MUTED']};")
        lay.addWidget(sm)


class K32CommandPalette(QFrame):
    commandChosen = Signal(str)
    completionRequested = Signal(str)
    rejected = Signal(str)

    def __init__(self, parent=None, registry=None):
        super().__init__(parent)
        from . import commands as cmd_mod

        self.registry = registry or cmd_mod.CommandRegistry()
        self.state_provider = lambda: cmd_mod.CommandState(busy=False)
        self.setObjectName("commandPalette")
        self.hide()
        self.active_index = 0
        self.filtered = []
        self.total_matched = 0
        self._content_list_h = 60

        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 8, 9, 8)
        lay.setSpacing(4)
        head = QHBoxLayout()
        self.header_title = QLabel("命令", self)
        self.header_title.setObjectName("traceGroupLabel")
        head.addWidget(self.header_title)
        head.addStretch(1)
        h2 = QLabel("↑↓ 选择 · Tab 补全 · Enter 执行 · Esc 关闭", self)
        h2.setObjectName("mutedText")
        head.addWidget(h2)
        lay.addLayout(head)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("paletteScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        list_host = QWidget()
        list_host.setObjectName("paletteListHost")
        self.items_lay = QVBoxLayout(list_host)
        self.items_lay.setContentsMargins(0, 0, 0, 0)
        self.items_lay.setSpacing(2)
        self.scroll.setWidget(list_host)
        lay.addWidget(self.scroll)
        self.buttons: list = []

    def open_with(self, query: str = ""):
        self.filter_query(query)
        self.setVisible(True)
        self.refresh_active()

    def filter_query(self, query: str):
        if " " in query.strip():
            self.hide()
            return
        matches = list(self.registry.suggest(query, limit=None, state=self.state_provider()))
        self.total_matched = len(matches)
        self.filtered = matches[:8]
        self.active_index = 0
        self.rebuild()

    def rebuild(self):
        self.header_title.setText(
            f"命令 · 显示前 {min(8, len(self.filtered))} / 共 {self.total_matched} 条"
            if self.total_matched > 8 else (f"命令 · {self.total_matched} 条" if self.total_matched else "没有匹配的命令")
        )
        clear_layout(self.items_lay)
        self.buttons = []
        for cand in self.filtered:
            row = K32CommandItem(cand, self.scroll.widget())
            label = cand.label
            row.clicked.connect(lambda lbl=label: self._activate_by_label(lbl))
            self.items_lay.addWidget(row)
            self.buttons.append(row)
        if not self.filtered:
            empty = QLabel("没有匹配的命令；按 Esc 返回输入，或输入 /help 查看", self.scroll.widget())
            empty.setObjectName("mutedText")
            empty.setContentsMargins(10, 6, 10, 6)
            self.items_lay.addWidget(empty)
        self._content_list_h = max(34, sum(r.sizeHint().height() for r in self.buttons) + 4) if self.buttons else 38
        self.fit_height(330)
        self.refresh_active()

    def fit_height(self, max_total_h: int):
        max_list = max(64, min(282, int(max_total_h) - 48))
        h = min(self._content_list_h, max_list)
        self.scroll.setFixedHeight(h)

    def _activate_by_label(self, label: str):
        for i, cand in enumerate(self.filtered):
            if cand.label == label:
                self.active_index = i
                break
        self.refresh_active()
        self._activate_candidate(self.filtered[self.active_index]) if self.filtered else None

    def refresh_active(self):
        for i, row in enumerate(self.buttons):
            row.setProperty("active", i == self.active_index)
            row.style().unpolish(row)
            row.style().polish(row)
        if 0 <= self.active_index < len(self.buttons):
            self.scroll.ensureWidgetVisible(self.buttons[self.active_index], 0, 8)

    def select_command(self, label: str):
        for i, cand in enumerate(self.filtered):
            if cand.label == label:
                self.active_index = i
                self.refresh_active()
                return True
        return False

    def handle_key(self, key: int) -> bool:
        if not self.isVisible():
            return False
        if key == Qt.Key.Key_Escape:
            self.hide()
            return True
        if key == Qt.Key.Key_Down and self.filtered:
            self.active_index = (self.active_index + 1) % len(self.filtered)
            self.refresh_active()
            return True
        if key == Qt.Key.Key_Up and self.filtered:
            self.active_index = (self.active_index - 1) % len(self.filtered)
            self.refresh_active()
            return True
        if key == Qt.Key.Key_Tab and self.filtered:
            cand = self.filtered[self.active_index]
            if cand.disabled:
                self.rejected.emit(str(cand.disabled))
            else:
                self.hide()
                self.completionRequested.emit(str(cand.spec.completion_text))
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.filtered:
                cand = self.filtered[self.active_index]
                self._activate_candidate(cand)
            return True
        return False

    def _activate_candidate(self, cand):
        if cand.disabled:
            self.rejected.emit(str(cand.disabled))
            return
        self.hide()
        if getattr(cand, "argument_required", False):
            self.completionRequested.emit(str(cand.spec.completion_text))
        else:
            self.commandChosen.emit(str(cand.spec.completion_text or cand.label))


class K32PromptEdit(AttachmentTextEdit):
    submitShortcut = Signal()

    IDLE_PLACEHOLDER = "输入任务或消息，键入 / 查看全部命令…"
    RUNNING_PLACEHOLDER = "任务运行中：普通消息会排队；输入 /btw 问题可旁路提问…"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.palette_handler = None
        self.send_mode = "enter"
        self.setObjectName("promptEdit")
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(C["K32_MUTED2"]))
        self.setPalette(pal)
        self.setPlaceholderText(self.IDLE_PLACEHOLDER)
        self.setTabChangesFocus(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            if self.palette_handler is not None and self.palette_handler(key):
                return
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if (self.send_mode == "ctrl_enter" and ctrl) or (self.send_mode == "enter" and not ctrl):
                self.submitShortcut.emit()
            else:
                super().keyPressEvent(event)
            return
        if key == Qt.Key.Key_Tab:
            if self.palette_handler is not None and self.palette_handler(key):
                return
            self.focusNextPrevChild(True)
            return
        if self.palette_handler is not None and self.palette_handler(key):
            return
        super().keyPressEvent(event)


class K32Composer(QFrame):
    sendClicked = Signal()
    stopClicked = Signal()
    modelClicked = Signal()
    commandClicked = Signal()
    queueCancelRequested = Signal()
    attachmentPathsChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("composer")
        self.setProperty("focused", False)
        self.running = False
        self.send_mode = "enter"
        self.attachment_paths: list[str] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 12, 9)
        outer.setSpacing(6)

        self.queue_banner = QFrame(self)
        self.queue_banner.setObjectName("queueBanner")
        qb = QHBoxLayout(self.queue_banner)
        qb.setContentsMargins(9, 4, 6, 4)
        self.queue_label = QLabel("", self.queue_banner)
        self.queue_label.setObjectName("queueBannerText")
        qb.addWidget(self.queue_label, 1)
        self.queue_cancel_btn = QPushButton("取消排队", self.queue_banner)
        self.queue_cancel_btn.setObjectName("ghostAction")
        self.queue_cancel_btn.clicked.connect(self.queueCancelRequested.emit)
        qb.addWidget(self.queue_cancel_btn)
        self.queue_banner.hide()
        outer.addWidget(self.queue_banner)

        self.attach_host = QWidget(self)
        self.attach_lay = QHBoxLayout(self.attach_host)
        self.attach_lay.setContentsMargins(0, 0, 0, 0)
        self.attach_lay.setSpacing(6)
        self.attach_lay.addStretch(1)
        self.attach_host.hide()
        outer.addWidget(self.attach_host)

        self.edit = K32PromptEdit(self)
        self.edit.setFixedHeight(32)
        self.edit.document().setDocumentMargin(0)
        self.edit.document().documentLayout().documentSizeChanged.connect(self.adjust_height)
        self.edit.textChanged.connect(self._on_text_changed)
        self.edit.files_dropped.connect(self.add_paths)
        self.edit.submitShortcut.connect(self._on_shortcut_submit)
        orig_fi = self.edit.focusInEvent

        def fi(ev):
            orig_fi(ev)
            self.setProperty("focused", True)
            self.style().unpolish(self)
            self.style().polish(self)

        orig_fo = self.edit.focusOutEvent

        def fo(ev):
            orig_fo(ev)
            self.setProperty("focused", False)
            self.style().unpolish(self)
            self.style().polish(self)

        self.edit.focusInEvent = fi
        self.edit.focusOutEvent = fo
        outer.addWidget(self.edit)

        self.notice_lab = QLabel("", self)
        self.notice_lab.setObjectName("composerNotice")
        self.notice_lab.setWordWrap(True)
        self.notice_lab.hide()
        outer.addWidget(self.notice_lab)

        tools = QHBoxLayout()
        tools.setContentsMargins(0, 2, 0, 0)
        tools.setSpacing(4)

        attach_btn = QPushButton("附件", self)
        attach_btn.setObjectName("composerTool")
        attach_btn.setIcon(icon("paperclip", C["K32_MUTED"], 14))
        attach_btn.clicked.connect(self.pick_attachment)
        tools.addWidget(attach_btn)

        self.cmd_btn = QPushButton("/", self)
        self.cmd_btn.setObjectName("commandSlashBtn")
        self.cmd_btn.setFixedSize(30, 29)
        self.cmd_btn.setToolTip("打开全部命令面板（/ 或 Ctrl+/）")
        self.cmd_btn.clicked.connect(self.commandClicked.emit)
        tools.addWidget(self.cmd_btn)

        self.model_btn = ChevronButton("模型", None, self)
        self.model_btn.setObjectName("menuPill")
        self.model_btn.setFixedHeight(29)
        self.model_btn.setToolTip("选择默认模型（真实写入连接配置，下一轮提问生效）")
        self.model_btn.clicked.connect(self.modelClicked.emit)
        tools.addWidget(self.model_btn)

        self.ctx_btn = ContextUsageButton(self)
        tools.addWidget(self.ctx_btn)
        tools.addStretch(1)

        self.hint_lab = QLabel("Enter 发送 · Shift+Enter 换行", self)
        self.hint_lab.setObjectName("mutedText")
        tools.addWidget(self.hint_lab)
        tools.addSpacing(8)

        self.send_btn = QPushButton(self)
        self.send_btn.setObjectName("sendBtn")
        self.send_btn.setFixedSize(34, 34)
        self.send_btn.setIcon(icon("arrow-up", C["K32_WHITE"], 18))
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.clicked.connect(self._on_send_click)
        tools.addWidget(self.send_btn)
        outer.addLayout(tools)
        self._sync_send_btn()

    def minimumHeight(self) -> int:
        try:
            lh = int(self.layout().sizeHint().height()) if self.layout() is not None else 0
            return max(super().minimumHeight(), lh)
        except RuntimeError:
            return super().minimumHeight()

    def _on_text_changed(self):
        self.adjust_height()
        self._sync_send_btn()
        self.notice_lab.hide()

    def _on_shortcut_submit(self):
        if self.running:
            # 运行中按发送快捷键：文本作为排队消息交给面板（sendClicked 由面板决定排队）
            self.sendClicked.emit()
        else:
            self.sendClicked.emit()

    def show_notice(self, text: str, warn: bool = False):
        self.notice_lab.setText(str(text or ""))
        self.notice_lab.setProperty("level", "warn" if warn else "")
        self.notice_lab.style().unpolish(self.notice_lab)
        self.notice_lab.style().polish(self.notice_lab)
        self.notice_lab.setVisible(bool(text))

    def set_queue_count(self, count: int):
        self.queue_label.setText(f"{count} 条消息排队中，当前任务终态后自动发送" if count else "")
        self.queue_banner.setVisible(count > 0)

    def input_text(self) -> str:
        return self.edit.toPlainText()

    def adjust_height(self, *args):
        max_h = 210
        win = self.window()
        if win is not None:
            max_h = max(100, min(230, int(win.height() * 0.36)))
        doc_h = self.edit.document().size().height()
        h = int(max(32, min(max_h, doc_h + 6)))
        self.edit.setFixedHeight(h)

    def _sync_send_btn(self):
        self.send_btn.setProperty("running", self.running)
        has_text = bool(self.edit.toPlainText().strip())
        self.send_btn.setProperty("empty", (not has_text) and not self.running)
        self.send_btn.setIcon(icon("stop" if self.running else "arrow-up", C["K32_WHITE"], 17 if self.running else 18))
        self.send_btn.setToolTip("停止当前回合（Esc）" if self.running else "发送消息")
        self.send_btn.style().unpolish(self.send_btn)
        self.send_btn.style().polish(self.send_btn)

    def _on_send_click(self):
        if self.running:
            self.stopClicked.emit()
        else:
            self.sendClicked.emit()

    def set_running(self, value: bool):
        value = bool(value)
        if value != self.running:
            self.running = value
            self.edit.setPlaceholderText(self.edit.RUNNING_PLACEHOLDER if value else self.edit.IDLE_PLACEHOLDER)
            self._sync_hint()
        self._sync_send_btn()

    def _sync_hint(self):
        if self.running:
            self.hint_lab.setText("Enter 排队 · Esc 请求停止")
        elif self.send_mode == "ctrl_enter":
            self.hint_lab.setText("Ctrl+Enter 发送 · Enter 换行")
        else:
            self.hint_lab.setText("Enter 发送 · Shift+Enter 换行")

    def set_send_mode(self, mode: str):
        self.send_mode = "ctrl_enter" if mode == "ctrl_enter" else "enter"
        self.edit.send_mode = self.send_mode
        self._sync_hint()

    def add_paths(self, paths):
        changed = False
        for p in list(paths or ()):
            p = str(p or "").strip()
            if not p or p in self.attachment_paths:
                continue
            if not Path(p).is_file():
                self.show_notice(f"文件不存在或不是普通文件，未添加：{p}", warn=True)
                continue
            self.attachment_paths.append(p)
            changed = True
        if changed:
            self._rebuild_chips()
            self.attachmentPathsChanged.emit()

    def remove_path(self, path: str):
        if path in self.attachment_paths:
            self.attachment_paths.remove(path)
            self._rebuild_chips()
            self.attachmentPathsChanged.emit()

    def clear_attachments(self):
        if self.attachment_paths:
            self.attachment_paths = []
            self._rebuild_chips()
            self.attachmentPathsChanged.emit()

    def _rebuild_chips(self):
        while self.attach_lay.count() > 1:
            it = self.attach_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        for p in self.attachment_paths:
            chip = QFrame(self)
            chip.setObjectName("attachChip")
            h = QHBoxLayout(chip)
            h.setContentsMargins(8, 3, 4, 3)
            h.setSpacing(4)
            l = QLabel(Path(p).name, chip)
            l.setToolTip(p)
            h.addWidget(l)
            rm = QPushButton("移除", chip)
            rm.setObjectName("ghostAction")
            rm.setAutoDefault(False)
            rm.setFixedHeight(22)
            rm.clicked.connect(lambda checked=False, path=p: self.remove_path(path))
            h.addWidget(rm)
            self.attach_lay.insertWidget(self.attach_lay.count() - 1, chip)
        self.attach_host.setVisible(bool(self.attachment_paths))

    def pick_attachment(self):
        files, _ = QFileDialog.getOpenFileNames(self, "添加附件", str(Path.home()))
        if files:
            self.add_paths(files)
