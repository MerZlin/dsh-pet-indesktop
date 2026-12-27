from __future__ import annotations

import shiboken6

from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPainterPath, QBrush
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .theme import C
from .widgets import ClickFrame, ElidedLabel, icon_button


class _LibrarySearch(QLineEdit):
    upPressed = Signal()
    downPressed = Signal()
    enterPressed = Signal()
    escPressed = Signal()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Up:
            self.upPressed.emit()
            return
        if event.key() == Qt.Key.Key_Down:
            self.downPressed.emit()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.enterPressed.emit()
            return
        if event.key() == Qt.Key.Key_Escape:
            self.escPressed.emit()
            return
        super().keyPressEvent(event)


class SessionLibraryOverlay(QWidget):
    sessionChosen = Signal(str, str)
    closed = Signal()
    queryChanged = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAutoFillBackground(False)
        self.reduced_motion = False
        self.scrim_radius = 13.0
        self.card = QFrame(self)
        self.card.setObjectName("sessionLibCard")
        self.card.setStyleSheet(
            "QFrame#sessionLibCard { background: #FFFFFF; border: 1px solid #CFD8EA; border-radius: 14px; }"
            "QFrame#sessionLibCard QLabel { border: none; background: transparent; }"
        )
        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("会话库")
        title.setStyleSheet(f"font-size: 16px; font-weight: 600; color: {C['ink']}; background: transparent;")
        top.addWidget(title)
        hint = QLabel("Enter 打开 · ↑↓ 选择 · Esc 关闭")
        hint.setObjectName("mutedText")
        top.addWidget(hint)
        top.addStretch(1)
        close_b = icon_button("x", "关闭会话库")
        close_b.clicked.connect(self.close_library)
        self.close_btn = close_b
        top.addWidget(close_b)
        lay.addLayout(top)

        self.search = _LibrarySearch()
        self.search.setObjectName("sideSearch")
        self.search.setPlaceholderText("搜索会话标题、正文内容或工作区…")
        self.search.textChanged.connect(self._on_text_changed)
        self.search.upPressed.connect(lambda: self._move(-1))
        self.search.downPressed.connect(lambda: self._move(1))
        self.search.enterPressed.connect(self.open_active)
        self.search.escPressed.connect(self.close_library)
        lay.addWidget(self.search)

        self._ws_filter = ""
        self._base_rows: list[dict] = []
        self.ws_buttons: dict[str, QPushButton] = {}
        self._ws_row_host = QWidget(self.card)
        self._ws_row_lay = QHBoxLayout(self._ws_row_host)
        self._ws_row_lay.setContentsMargins(0, 0, 0, 0)
        self._ws_row_lay.setSpacing(4)
        lay.addWidget(self._ws_row_host)
        self._rebuild_ws_buttons()

        self.list_scroll = QScrollArea(self.card)
        self.list_scroll.setObjectName("libraryListScroll")
        self.list_scroll.setStyleSheet("QScrollArea#libraryListScroll { background: transparent; border: none; }")
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_scroll.viewport().setAutoFillBackground(False)
        list_host = QWidget()
        list_host.setObjectName("libraryListHost")
        self.list_lay = QVBoxLayout(list_host)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(3)
        self.list_scroll.setWidget(list_host)
        lay.addWidget(self.list_scroll, 1)
        self._hit_rows: dict[str, dict] = {}
        self._searching_query = ""
        self._filtered: list[dict] = []
        self._active_idx = 0
        self._row_widgets: list[QWidget] = []
        self._pending_visible_row = None
        self._visible_timer = QTimer(self)
        self._visible_timer.setSingleShot(True)
        self._visible_timer.timeout.connect(self._ensure_pending_row_visible)
        self._return_focus = None
        self._suppress_emit = False
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self.hide()

    def shutdown(self):
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def set_rows(self, rows: list[dict]):
        self._base_rows = [dict(r) for r in (rows or ()) if str(r.get("session_id") or "")]
        self._rebuild_ws_buttons()
        if self.isVisible():
            self._rebuild()

    def _rebuild_ws_buttons(self):
        self.count_lab = getattr(self, "count_lab", None)
        while self._ws_row_lay.count():
            item = self._ws_row_lay.takeAt(0)
            w = item.widget()
            if w is not None and w is not self.count_lab:
                w.hide()
                w.deleteLater()
        self.ws_buttons = {}
        workspaces: list[str] = []
        for r in self._base_rows:
            ws = str(r.get("workspace") or "").strip()
            if ws and ws not in workspaces:
                workspaces.append(ws)
        entries = [("", "全部工作区")]
        for ws in workspaces[:4]:
            label = Path(ws).name or ws
            if len(label) > 20:
                label = label[:19] + "…"
            entries.append((ws, label))
        for key, label in entries:
            b = QPushButton(label)
            b.setObjectName("ghostAction")
            b.setToolTip(key or "全部工作区")
            b.setStyleSheet(
                f"color: {C['accent'] if key == self._ws_filter else C['muted']}; "
                f"font-weight: {'700' if key == self._ws_filter else '500'};"
            )
            b.clicked.connect(lambda checked=False, w=key: self._set_ws(w))
            self._ws_row_lay.addWidget(b)
            self.ws_buttons[key] = b
        self._ws_row_lay.addStretch(1)
        if self.count_lab is None:
            self.count_lab = QLabel()
            self.count_lab.setObjectName("mutedText")
        self._ws_row_lay.addWidget(self.count_lab)

    def _focusables(self) -> list:
        candidates = [self.search, *self.ws_buttons.values(), *self._row_widgets, self.close_btn]
        return [w for w in candidates if w is not None and w.isEnabled() and w.isVisibleTo(self)]

    def _cycle_focus(self, backward: bool) -> None:
        items = [w for w in self._focusables() if shiboken6.isValid(w)]
        if not items:
            self.setFocus(Qt.FocusReason.TabFocusReason)
            return
        cur = QApplication.focusWidget() or self.window().focusWidget()
        try:
            idx = items.index(cur)
        except ValueError:
            idx = -1 if not backward else 0
        target = items[(idx + (-1 if backward else 1)) % len(items)]
        target.setFocus(Qt.FocusReason.TabFocusReason)
        if self.list_scroll.isAncestorOf(target):
            self.list_scroll.ensureWidgetVisible(target, 0, 10)

    def eventFilter(self, obj, event):
        if not self.isVisible():
            return super().eventFilter(obj, event)
        et = event.type()
        if et in (QEvent.Type.Shortcut, QEvent.Type.ShortcutOverride):
            return True
        if et == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                backward = key == Qt.Key.Key_Backtab or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                self._cycle_focus(backward)
                return True
            if key == Qt.Key.Key_Escape:
                self.close_library()
                return True
            inside = isinstance(obj, QWidget) and (obj is self or self.isAncestorOf(obj))
            if not inside:
                return True
        return super().eventFilter(obj, event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(31, 42, 70, 36)))
        if self.scrim_radius > 0:
            path = QPainterPath()
            path.addRoundedRect(0.5, 0.5, max(0.0, self.width() - 1.0), max(0.0, self.height() - 1.0),
                                float(self.scrim_radius), float(self.scrim_radius))
            p.drawPath(path)
        else:
            p.drawRect(self.rect())
        p.end()

    def mousePressEvent(self, event: QMouseEvent):
        if not self.card.geometry().contains(event.position().toPoint()):
            self.close_library()
        super().mousePressEvent(event)

    def reposition(self):
        if self.parentWidget() is None:
            return
        self.setGeometry(self.parentWidget().rect())
        w = min(680, max(280, self.width() - 48))
        h = min(520, max(280, self.height() - 44))
        self.card.setGeometry((self.width() - w) // 2, max(16, (self.height() - h) // 2 - 8), w, h)

    def open_library(self):
        cur_focus = QApplication.focusWidget()
        if cur_focus is not None and not (cur_focus is self or self.isAncestorOf(cur_focus)):
            self._return_focus = cur_focus
        self.reposition()
        self.show()
        self.raise_()
        self._active_idx = 0
        self._rebuild()
        if self.window() is not None:
            self.window().activateWindow()
        self.search.setFocus(Qt.FocusReason.OtherFocusReason)
        self.search.selectAll()
        if not self.reduced_motion:
            from .. import motion

            motion.fade_in(self.card)
        q = self.search.text().strip()
        if q:
            self.queryChanged.emit(q)

    def close_library(self):
        if self.isHidden():
            return
        self._visible_timer.stop()
        self.hide()
        self.closed.emit()

    def _set_ws(self, ws: str):
        self._ws_filter = ws
        self._active_idx = 0
        self._rebuild_ws_buttons()
        self._rebuild()

    def _move(self, delta: int):
        if self._filtered:
            self._active_idx = (self._active_idx + delta) % len(self._filtered)
            self._rebuild()

    def _on_text_changed(self, _text: str):
        self._active_idx = 0
        self._hit_rows = {}
        self._rebuild()
        if not self._suppress_emit:
            self.queryChanged.emit(_text.strip())

    def apply_search_hits(self, query: str, rows: list[dict]):
        query = str(query or "").strip()
        if query != self.search.text().strip():
            return
        self._hit_rows = {str(r.get("session_id") or ""): dict(r) for r in (rows or ()) if r.get("session_id")}
        self._searching_query = ""
        self._rebuild()

    def _rebuild(self):
        q = self.search.text().strip().lower()
        merged: list[dict] = []
        seen = set()
        for r in self._base_rows:
            sid = str(r.get("session_id") or "")
            ws = str(r.get("workspace") or "")
            if self._ws_filter and ws != self._ws_filter:
                continue
            hay = f"{r.get('title', '')} {r.get('snippet', '')} {r.get('meta', '')} {ws}".lower()
            hit = self._hit_rows.get(sid)
            if q and q not in hay and hit is None:
                continue
            item = dict(r)
            if hit is not None:
                if hit.get("snippet"):
                    item["snippet"] = hit["snippet"]
                item["message_id"] = hit.get("message_id", "")
            merged.append(item)
            seen.add(sid)
        for sid, hit in self._hit_rows.items():
            if sid in seen:
                continue
            ws = str(hit.get("workspace") or "")
            if self._ws_filter and ws != self._ws_filter:
                continue
            merged.append(dict(hit))
            seen.add(sid)
        self._filtered = merged
        self._active_idx = min(self._active_idx, max(0, len(self._filtered) - 1))
        searching = bool(q) and self._searching_query == q
        self.count_lab.setText(f"{len(self._filtered)} 条" + (" · 检索正文…" if searching else ""))
        for key, b in self.ws_buttons.items():
            b.setStyleSheet(
                f"color: {C['accent'] if key == self._ws_filter else C['muted']}; "
                f"font-weight: {'700' if key == self._ws_filter else '500'};"
            )
        while self.list_lay.count():
            it = self.list_lay.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()
        self._row_widgets = []
        active_widget = None
        for i, row in enumerate(self._filtered):
            sid = str(row.get("session_id") or "")
            title = str(row.get("title") or "未命名会话")
            snippet = str(row.get("snippet") or "")
            meta = str(row.get("meta") or "")
            dtext = str(row.get("draft_text") or "").strip()
            has_draft = bool(dtext or row.get("has_draft"))
            active = i == self._active_idx
            r = ClickFrame()
            r.setObjectName("libraryRow")
            r.setStyleSheet(
                f"QFrame#libraryRow {{ background: {C['accent_soft'] if active else 'transparent'}; border-radius: 8px; }} QLabel {{ background: transparent; }}"
            )
            h = QHBoxLayout(r)
            h.setContentsMargins(11, 8, 11, 8)
            col = QVBoxLayout()
            col.setSpacing(2)
            title_row = QHBoxLayout()
            title_row.setContentsMargins(0, 0, 0, 0)
            title_row.setSpacing(6)
            tl = ElidedLabel(title)
            tl.setStyleSheet(f"font-size: 13px; font-weight: {600 if active else 500}; color: {C['ink']}; background: transparent;")
            title_row.addWidget(tl, 1)
            if has_draft:
                tag = QLabel("草稿", r)
                tag.setObjectName("libDraftBadge")
                tag.setStyleSheet(f"font-size: 11px; font-weight: 500; color: {C['warn_text']}; background: {C['warn_soft']}; border: 1px solid {C['warn_edge']}; border-radius: 4px; padding: 0 5px;")
                title_row.addWidget(tag, 0)
            col.addLayout(title_row)
            if q and snippet:
                preview = snippet
            else:
                preview = (f"草稿：{dtext.splitlines()[0]}" if dtext else ("有未发送的草稿" if has_draft else snippet))
            sl = ElidedLabel(preview)
            sl.setVisible(bool(preview))
            sl.setStyleSheet(f"font-size: 12px; color: {C['warn_text'] if has_draft else C['muted']}; background: transparent;")
            col.addWidget(sl)
            h.addLayout(col, 1)
            ml = QLabel(meta)
            ml.setStyleSheet(f"font-size: 11px; color: {C['muted']}; background: transparent;")
            h.addWidget(ml, 0)
            mid = str(row.get("message_id") or "")
            r.clicked.connect(lambda _=None, s=sid, m=mid: self._choose(s, m))
            self.list_lay.addWidget(r)
            self._row_widgets.append(r)
            if active:
                active_widget = r
        if not self._filtered:
            e = QLabel("没有找到匹配的会话，可以换个关键词。")
            e.setObjectName("mutedText")
            e.setContentsMargins(10, 14, 10, 14)
            self.list_lay.addWidget(e)
        self.list_lay.addStretch(1)
        self._pending_visible_row = active_widget
        if active_widget is not None:
            self._visible_timer.start()

    def set_searching(self, query: str):
        self._searching_query = str(query or "").strip()
        self._rebuild()

    def _ensure_pending_row_visible(self):
        w = self._pending_visible_row
        if w is not None and shiboken6.isValid(self) and shiboken6.isValid(w) and w.isVisibleTo(self.list_scroll):
            self.list_scroll.ensureWidgetVisible(w, 0, 6)

    def open_active(self):
        if self._filtered:
            row = self._filtered[self._active_idx]
            self._choose(str(row.get("session_id") or ""), str(row.get("message_id") or ""))

    def _choose(self, sid: str, message_id: str = ""):
        if not sid:
            return
        self.hide()
        self.sessionChosen.emit(sid, message_id)
