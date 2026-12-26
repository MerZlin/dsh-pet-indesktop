# -*- coding: utf-8 -*-
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .theme import StatusGlyph


def _clear_layout(lay: QVBoxLayout):
    while lay.count():
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.hide()
            w.deleteLater()
        sub = item.layout()
        if sub is not None:
            while sub.count():
                inner = sub.takeAt(0)
                iw = inner.widget()
                if iw is not None:
                    iw.hide()
                    iw.deleteLater()


class QuestionDock(QFrame):
    answered = Signal(dict)
    deferred = Signal()

    DEFAULT_QUESTIONS: list[dict] = []

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("questionDock")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)

        self.pending_box = QWidget(self)
        p = QVBoxLayout(self.pending_box)
        p.setContentsMargins(0, 0, 0, 0)
        p.setSpacing(7)

        kicker = QHBoxLayout()
        kicker.setSpacing(8)
        self.kicker_lab = QLabel("需要你确认后才会继续", self.pending_box)
        self.kicker_lab.setObjectName("questionKicker")
        kicker.addWidget(self.kicker_lab)
        kicker.addStretch(1)
        self.count_lab = QLabel("", self.pending_box)
        self.count_lab.setObjectName("mutedText")
        kicker.addWidget(self.count_lab)
        p.addLayout(kicker)

        self.questions_host = QWidget(self.pending_box)
        self.questions_lay = QVBoxLayout(self.questions_host)
        self.questions_lay.setContentsMargins(0, 0, 0, 0)
        self.questions_lay.setSpacing(9)
        p.addWidget(self.questions_host)

        note_row = QHBoxLayout()
        note_row.setSpacing(8)
        note_cap = QLabel("补充说明", self.pending_box)
        note_cap.setObjectName("mutedText")
        note_row.addWidget(note_cap)
        self.note_input = QLineEdit(self.pending_box)
        self.note_input.setObjectName("sideSearch")
        self.note_input.setFixedHeight(30)
        self.note_input.setPlaceholderText("可选：补充说明或直接填写自定义回答…")
        note_row.addWidget(self.note_input, 1)
        p.addLayout(note_row)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        esc_hint = QLabel("Esc 暂时收起（任务仍在等待回答）", self.pending_box)
        esc_hint.setObjectName("mutedText")
        actions.addWidget(esc_hint)
        actions.addStretch(1)
        self.defer_btn = QPushButton("先不回答", self.pending_box)
        self.defer_btn.setObjectName("outlineBtn")
        self.defer_btn.setAutoDefault(False)
        self.defer_btn.setDefault(False)
        self.defer_btn.clicked.connect(self.defer)
        self.default_btn = QPushButton("按默认继续", self.pending_box)
        self.default_btn.setObjectName("outlineBtn")
        self.default_btn.setAutoDefault(False)
        self.default_btn.setDefault(False)
        self.default_btn.clicked.connect(self.submit_default)
        self.submit_btn = QPushButton("提交选择", self.pending_box)
        self.submit_btn.setObjectName("primarySmall")
        self.submit_btn.setAutoDefault(False)
        self.submit_btn.setDefault(False)
        self.submit_btn.clicked.connect(self.submit)
        for b in (self.defer_btn, self.default_btn, self.submit_btn):
            b.setFixedHeight(38)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            actions.addWidget(b)
        p.addLayout(actions)
        lay.addWidget(self.pending_box)

        self.receipt = QWidget(self)
        r = QHBoxLayout(self.receipt)
        r.setContentsMargins(0, 0, 0, 0)
        r.setSpacing(8)
        self.receipt_glyph = StatusGlyph("done", 16, self.receipt)
        r.addWidget(self.receipt_glyph)
        self.receipt_lab = QLabel(self.receipt)
        self.receipt_lab.setObjectName("questionReceipt")
        self.receipt_lab.setWordWrap(True)
        r.addWidget(self.receipt_lab, 1)
        self.receipt.hide()
        lay.addWidget(self.receipt)

        self._groups: list[QButtonGroup] = []
        self._questions: list[dict] = []
        self._pending = False
        self.last_submission: dict = {}
        self.hide()

    @property
    def option_buttons(self) -> list[QPushButton]:
        return self.findChildren(QPushButton, "optionChoiceBtn")

    def has_pending(self) -> bool:
        return bool(self._pending and self.isVisible())

    def present(self, questions: list[dict] | None = None):
        self._questions = [dict(q) for q in (questions if questions is not None else self.DEFAULT_QUESTIONS)]
        self._groups = []
        self.last_submission = {}
        self._pending = True
        self.count_lab.setText(f"{len(self._questions)} 个问题")
        self.note_input.clear()
        _clear_layout(self.questions_lay)

        first_focus = None
        for q in self._questions:
            q_text = QLabel(str(q.get("text") or ""), self.questions_host)
            q_text.setObjectName("questionPrompt")
            q_text.setWordWrap(True)
            self.questions_lay.addWidget(q_text)

            row_host = QWidget(self.questions_host)
            row_host.setObjectName("questionOptionsRow")
            opts = list(q.get("options", []))
            stacked = len(opts) > 2 or any(len(str(o.get("label") if isinstance(o, dict) else o)) > 16 for o in opts)
            if stacked:
                from PySide6.QtWidgets import QVBoxLayout as _VBox
                row_lay = _VBox(row_host)
            else:
                row_lay = QHBoxLayout(row_host)
            row_lay.setContentsMargins(0, 0, 0, 0)
            row_lay.setSpacing(8)
            group = QButtonGroup(row_host)
            group.setExclusive(True)
            self._groups.append(group)
            default_val = q.get("default")
            default_btn = None
            for opt in opts:
                val = opt.get("value") if isinstance(opt, dict) else str(opt)
                label = opt.get("label") if isinstance(opt, dict) else str(opt)
                b = QPushButton(str(label), row_host)
                b.setObjectName("optionChoiceBtn")
                b.setProperty("qid", str(q.get("id") or ""))
                b.setProperty("value", str(val))
                b.setCheckable(True)
                b.setAutoDefault(False)
                b.setDefault(False)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
                group.addButton(b)
                row_lay.addWidget(b, 1)
                if val == default_val:
                    default_btn = b
            if not stacked:
                row_lay.addStretch(0)
            if default_btn is not None:
                default_btn.setChecked(True)
            else:
                first_b = group.buttons()[0] if group.buttons() else None
                if first_b is not None:
                    first_b.setChecked(True)
                    default_btn = first_b
            self.questions_lay.addWidget(row_host)
            if first_focus is None and default_btn is not None:
                first_focus = default_btn

        self.submit_btn.setText("提交选择")
        self._set_actions_enabled(True)
        self.default_btn.setVisible(any(q.get("_has_default") for q in self._questions))
        self.receipt.hide()
        self.pending_box.show()
        self.show()
        self.defer_btn.setFocus(Qt.FocusReason.TabFocusReason)

    def answers(self) -> dict:
        out = {}
        for q in self._questions:
            qid = str(q.get("id") or "")
            val = q.get("default")
            for b in self.option_buttons:
                if b.property("qid") == qid and b.isChecked():
                    val = b.property("value")
                    break
            out[qid] = val
        return out

    def _compose_answer(self, answers: dict, note: str, mode: str) -> str:
        parts = []
        for q in self._questions:
            qid = str(q.get("id") or "")
            if mode != "default" or q.get("default") is None:
                val = answers.get(qid)
            else:
                val = q.get("default")
            if val is not None and str(val).strip():
                parts.append(str(val).strip())
        if note:
            parts.append(note)
        return "\n".join(parts).strip()

    def _set_actions_enabled(self, enabled: bool):
        for b in (self.defer_btn, self.default_btn, self.submit_btn, self.note_input):
            b.setEnabled(enabled)

    def submit_default(self):
        if not self.has_pending():
            return
        for q in self._questions:
            qid = str(q.get("id") or "")
            for b in self.option_buttons:
                if b.property("qid") == qid:
                    b.setChecked(b.property("value") == q.get("default"))
        self.last_submission = {
            "mode": "default",
            "answers": {str(q.get("id")): q.get("default") for q in self._questions},
            "note": self.note_input.text().strip(),
        }
        self.last_submission["answer_text"] = self._compose_answer(
            self.last_submission["answers"], self.last_submission["note"], "default") or self.note_input.text().strip()
        self._set_actions_enabled(False)
        self.submit_btn.setText("提交中…")
        self.answered.emit(dict(self.last_submission))

    def submit(self):
        if not self.has_pending():
            return
        self.last_submission = {
            "mode": "custom",
            "answers": self.answers(),
            "note": self.note_input.text().strip(),
        }
        self.last_submission["answer_text"] = self._compose_answer(
            self.last_submission["answers"], self.last_submission["note"], "custom")
        self._set_actions_enabled(False)
        self.submit_btn.setText("提交中…")
        self.answered.emit(dict(self.last_submission))

    def mark_submit_failed(self, message: str):
        if not self._pending:
            self._pending = True
        self.submit_btn.setText("提交选择")
        self._set_actions_enabled(True)
        self._finish(str(message or "回答未生效，请重试"), "failed")
        self._pending = True
        self.pending_box.show()
        self.receipt.hide()

    def show_receipt(self, text: str, ok: bool):
        self.submit_btn.setText("提交选择")
        self._finish(str(text or ("已提交回答" if ok else "回答未生效")), "done" if ok else "failed")

    def defer(self):
        if not self._pending:
            self.reset()
            return
        self.last_submission = {"mode": "deferred", "answers": {}, "note": ""}
        self.submit_btn.setText("提交选择")
        self._set_actions_enabled(True)
        self.hide()
        self.deferred.emit()

    def _finish(self, text: str, glyph_state: str):
        self._pending = False
        self.pending_box.hide()
        self.receipt_glyph.set_state(glyph_state)
        self.receipt_lab.setText(text)
        self.receipt.show()
        self.show()
        self.updateGeometry()

    def reset(self):
        self._pending = False
        self.last_submission = {}
        self.submit_btn.setText("提交选择")
        self._set_actions_enabled(True)
        self.hide()
        self.pending_box.hide()
        self.receipt.hide()
