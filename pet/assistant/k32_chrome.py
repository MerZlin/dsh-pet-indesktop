# -*- coding: utf-8 -*-
"""K3.2 生产外壳与通用纯视图件（不持有任何会话/任务/模型 mock 真相源）。"""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from . import context_ring as cr
from . import k32_theme
from .harness_session import (
    EXEC_TIER_DEFAULT,
    EXEC_TIER_LABELS,
    EXEC_TIERS,
    exec_tier_copy,
)
from .status_glyph import StatusGlyph  # noqa: F401  统一复用生产状态图形
from ..token_scale import compact_pair, compact_tokens

C = k32_theme.K32_TOKENS
REPO_ROOT = Path(__file__).resolve().parents[2]
WHALE_PNG = REPO_ROOT / "assets" / "chat" / "ds_whale.png"

_ICON_PATHS = {
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "message": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "history": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82.33l.06.06a2 2 0 1 1 2.83 2.83l-.06-.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "panel-left": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    "paperclip": '<path d="m20.5 11.5-8.2 8.2a5 5 0 0 1-7.1-7.1l8.5-8.5a3.3 3.3 0 0 1 4.7 4.7l-8.5 8.5a1.7 1.7 0 0 1-2.4-2.4l7.8-7.8"/>',
    "arrow-up": '<path d="M12 19V5m-6 6 6-6 6 6"/>',
    "stop": '<rect x="7" y="7" width="10" height="10" rx="1.5" fill="currentColor" stroke="none"/>',
    "terminal": '<path d="m4 17 6-5-6-5m8 10h8"/>',
    "file-text": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h6"/>',
    "git-branch": '<circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><path d="M6 8.5v7M18 8.5c0 5-12 2.5-12 7"/>',
    "x": '<path d="m6 6 12 12M18 6 6 18"/>',
    "minus": '<path d="M5 12h14"/>',
    "square": '<rect x="6" y="6" width="12" height="12" rx="1"/>',
    "restore": '<rect x="8" y="8" width="11" height="11" rx="1"/><path d="M5 16V5a1 1 0 0 1 1-1h11"/>',
}


@lru_cache(maxsize=256)
def icon(name: str, color: str = C["K32_INK2"], size: int = 16) -> QIcon:
    body = _ICON_PATHS.get(name, _ICON_PATHS["file-text"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    ).replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.GlobalColor.transparent)
    pix.setDevicePixelRatio(2.0)
    p = QPainter(pix)
    renderer.render(p, QRect(0, 0, size, size))
    p.end()
    return QIcon(pix)


@lru_cache(maxsize=128)
def whale_pixmap(size: int, color: str = C["K32_ACCENT"]) -> QPixmap:
    base = QPixmap(str(WHALE_PNG))
    out = QPixmap(size * 2, size * 2)
    out.fill(Qt.GlobalColor.transparent)
    out.setDevicePixelRatio(2.0)
    p = QPainter(out)
    p.drawPixmap(QRect(0, 0, size, size), base, base.rect())
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    p.fillRect(QRect(0, 0, size, size), QColor(color))
    p.end()
    return QPixmap(out)


class ChevronButton(QPushButton):
    def __init__(self, text: str = "", icon_name: str | None = None, parent=None):
        super().__init__(text, parent)
        self._icon_name = icon_name
        if icon_name:
            from PySide6.QtCore import QSize

            self.setIcon(icon(icon_name, C["K32_MUTED"], 14))
            self.setIconSize(QSize(14, 14))

    def paintEvent(self, event):
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        p = QStylePainter(self)
        p.drawControl(QStyle.ControlElement.CE_PushButton, opt)
        p.setPen(QPen(QColor(self.palette().color(self.foregroundRole())), 1.5))
        cx, cy = self.width() - 11, self.height() / 2.0
        path = QPainterPath()
        path.moveTo(cx - 3.0, cy - 2.0)
        path.lineTo(cx, cy + 1.5)
        path.lineTo(cx + 3.0, cy - 2.0)
        p.drawPath(path)
        p.end()


class ElidedLabel(QLabel):
    def __init__(self, text: str = "", obj: str = "", parent=None):
        super().__init__(parent)
        self._full_text = str(text)
        if obj:
            self.setObjectName(obj)
        self.setWordWrap(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        super().setText(self._full_text)

    def setText(self, text: str):
        self._full_text = str(text or "")
        super().setText(self._full_text)
        self.updateGeometry()
        self._update_elide()
        self.setToolTip(self._full_text if len(self._full_text) > 24 else "")

    def text(self) -> str:
        return self._full_text

    def sizeHint(self):
        from PySide6.QtCore import QSize

        w = self.fontMetrics().horizontalAdvance(self._full_text) + 6
        return QSize(min(self.maximumWidth(), max(self.minimumWidth(), w)), max(22, self.fontMetrics().height() + 4))

    def minimumSizeHint(self):
        from PySide6.QtCore import QSize

        return QSize(self.minimumWidth(), self.fontMetrics().height() + 4)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elide()

    def _update_elide(self):
        width = self.width() if self.width() > 8 else min(self.maximumWidth(), self.sizeHint().width())
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, max(4, width))
        if elided != super().text():
            super().setText(elided)


class ClickFrame(QFrame):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def text_label(text: str, obj: str = "bodyProse", wrap: bool = True) -> QLabel:
    lab = QLabel(str(text))
    lab.setObjectName(obj)
    lab.setWordWrap(wrap)
    if wrap:
        lab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    return lab


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.hide()
            w.deleteLater()
        sub = item.layout()
        if sub is not None:
            clear_layout(sub)
            sub.deleteLater()


class InlineConfirmStrip(QFrame):
    confirmed = Signal()
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("inlineConfirmStrip")
        self._callback = None
        self._on_cancel = None
        self._active = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 11)
        lay.setSpacing(8)
        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setObjectName("k32ConfirmText")
        lay.addWidget(self.label)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setObjectName("outlineBtn")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setDefault(False)
        self.cancel_btn.clicked.connect(self._cancel)
        row.addWidget(self.cancel_btn)
        self.confirm_btn = QPushButton("确认执行", self)
        self.confirm_btn.setObjectName("primarySmall")
        self.confirm_btn.setAutoDefault(False)
        self.confirm_btn.setDefault(False)
        self.confirm_btn.clicked.connect(self._confirm)
        row.addWidget(self.confirm_btn)
        lay.addLayout(row)
        self.hide()

    def present(self, text: str, callback, confirm_text: str = "确认执行", on_cancel=None):
        self._callback = callback
        self._on_cancel = on_cancel
        self._active = True
        self.label.setText(text)
        self.confirm_btn.setText(confirm_text)
        self.setVisible(True)
        self.cancel_btn.setFocus(Qt.FocusReason.TabFocusReason)

    def reset(self):
        self._active = False
        self._callback = None
        self._on_cancel = None
        self.hide()

    def dismiss(self):
        self._cancel()

    def _cancel(self):
        if not self._active:
            self.reset()
            return
        cb = self._on_cancel
        self.reset()
        self.cancelled.emit()
        if callable(cb):
            cb()

    def _confirm(self):
        if not self._active:
            return
        cb = self._callback
        self.reset()
        self.confirmed.emit()
        if callable(cb):
            cb()


class _EdgeGrip(QWidget):
    def __init__(self, controller: "FramelessEdgeResizer", edge: str, cursor: Qt.CursorShape):
        super().__init__(controller.window)
        self.setObjectName("k32EdgeGrip")
        self._controller = controller
        self.edge = edge
        self._dragging = False
        self._start_global = QPoint()
        self._start_geom = QRect()
        self.setCursor(cursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._controller.can_resize():
            self._dragging = True
            self._start_global = event.globalPosition().toPoint()
            self._start_geom = self.window().geometry()
            self.grabMouse()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging and self._controller.can_resize():
            self._controller.apply_drag(self.edge, self._start_global, self._start_geom, event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging:
            self._dragging = False
            self.releaseMouse()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class FramelessEdgeResizer:
    _CURSORS = {
        "l": Qt.CursorShape.SizeHorCursor, "r": Qt.CursorShape.SizeHorCursor,
        "t": Qt.CursorShape.SizeVerCursor, "b": Qt.CursorShape.SizeVerCursor,
        "tl": Qt.CursorShape.SizeFDiagCursor, "br": Qt.CursorShape.SizeFDiagCursor,
        "tr": Qt.CursorShape.SizeBDiagCursor, "bl": Qt.CursorShape.SizeBDiagCursor,
    }

    def __init__(self, window: QWidget, thickness: int = 6):
        self.window = window
        self.thickness = int(thickness)
        self.grips = {k: _EdgeGrip(self, k, v) for k, v in self._CURSORS.items()}
        self.sync()

    def can_resize(self) -> bool:
        return not self.window.isMaximized() and not self.window.isFullScreen()

    def sync(self):
        w, h, t = self.window.width(), self.window.height(), self.thickness
        if w <= 0 or h <= 0 or not self.can_resize():
            for g in self.grips.values():
                g.hide()
            return
        t = max(2, min(t, w // 6, h // 6))
        geo = {
            "l": (0, 0, t, h), "r": (w - t, 0, t, h),
            "t": (t, 0, max(0, w - 2 * t), t), "b": (t, h - t, max(0, w - 2 * t), t),
            "tl": (0, 0, t, t), "br": (w - t, h - t, t, t),
            "tr": (w - t, 0, t, t), "bl": (0, h - t, t, t),
        }
        for key, rect_tuple in geo.items():
            g = self.grips[key]
            g.setGeometry(*rect_tuple)
            g.show()
            g.raise_()

    def apply_drag(self, edge: str, start_global: QPoint, start_geom: QRect, current: QPoint):
        win = self.window
        min_w, min_h = max(1, int(win.minimumWidth())), max(1, int(win.minimumHeight()))
        dx, dy = current.x() - start_global.x(), current.y() - start_global.y()
        x, y, w, h = start_geom.left(), start_geom.top(), start_geom.width(), start_geom.height()
        if "l" in edge:
            right = x + w
            x = min(right - min_w, x + dx)
            w = right - x
        elif "r" in edge:
            w = max(min_w, w + dx)
        if "t" in edge:
            bottom = y + h
            y = min(bottom - min_h, y + dy)
            h = bottom - y
        elif "b" in edge:
            h = max(min_h, h + dy)
        screen = win.screen()
        if screen is not None and ("r" in edge or "b" in edge):
            avail = screen.availableGeometry()
            if "r" in edge:
                w = min(w, max(min_w, avail.right() + 1 - x))
            if "b" in edge:
                h = min(h, max(min_h, avail.bottom() + 1 - y))
        win.setGeometry(x, y, w, h)


class ContextUsageButton(QPushButton):
    compactRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("menuPill")
        self.setFixedHeight(28)
        self._comp: cr.ContextComposition | None = None
        self._compact_enabled = True
        self._menu = QMenu(self)
        self.clicked.connect(self.open_details)
        self.set_composition(None)

    def set_composition(self, composition):
        self._comp = composition
        state = cr.ring_state(composition)
        if composition is None or state == cr.STATE_NO_DATA:
            self.setText("上下文 --")
            self.setToolTip("这一轮还没有内核用量读数（不估算、不显示假百分比）")
        elif state == cr.STATE_WINDOW_PENDING:
            self.setText("上下文 待窗口")
            self.setToolTip("内核已报用量，但还没给出窗口分母")
        elif state == cr.STATE_OVERFLOW:
            self.setText("上下文 超窗")
            self.setToolTip("内核报告当前用量超过可用窗口")
        else:
            used = composition.used()
            win = composition.window
            if used is not None and win:
                pct = round(used / win * 100)
                prefix = "约 " if composition.estimated else ""
                self.setText(f"上下文 {prefix}{pct}%")
                basis = "估算" if composition.estimated else "实测"
                self.setToolTip(
                    f"已用 {compact_pair(used, win, separator=' / 窗口 ')} tokens（"
                    + basis + "）")
            else:
                self.setText("上下文 --")
                self.setToolTip("内核未给出完整用量分子")
        self.updateGeometry()

    def set_compact_enabled(self, enabled: bool):
        self._compact_enabled = bool(enabled)

    def open_details(self):
        self._menu.clear()
        comp = self._comp
        if comp is None:
            info = self._menu.addAction("尚无内核用量组成读数")
            info.setEnabled(False)
        else:
            rows = (
                ("上下文窗口", comp.window), ("系统提示", comp.system),
                ("工具定义", comp.tools), ("历史消息", comp.history),
                ("动态尾部", comp.tail), ("预留输出", comp.reserved),
                ("剩余窗口", comp.remaining),
            )
            for label, val in rows:
                txt = compact_tokens(val) if val is not None else "未报"
                act = self._menu.addAction(f"{label}：{txt}")
                act.setEnabled(False)
        self._menu.addSeparator()
        compact_act = self._menu.addAction("压缩当前会话上下文（后台执行）")
        compact_act.setEnabled(self._compact_enabled)
        compact_act.triggered.connect(lambda: self.compactRequested.emit() if self._compact_enabled else None)
        self._menu.popup(self.mapToGlobal(self.rect().bottomLeft()))


def format_session_time(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        if dt.date() == now.date():
            return f"今天 {dt.strftime('%H:%M')}"
        return f"{dt.month}月{dt.day}日"
    except (ValueError, TypeError):
        return text[:16]


class K32HeaderBar(QFrame):
    sidebarToggle = Signal()
    recordsClicked = Signal()
    tierChosen = Signal(str)
    workspaceSwitchRequested = Signal()
    minimizeClicked = Signal()
    maximizeClicked = Signal()
    closeClicked = Signal()

    def __init__(self, parent=None, initial_tier: str = EXEC_TIER_DEFAULT):
        super().__init__(parent)
        self.setObjectName("k32Header")
        self.setFixedHeight(52)
        self.row_layout = QHBoxLayout(self)
        lay = self.row_layout
        lay.setContentsMargins(12, 0, 10, 0)
        lay.setSpacing(8)

        side_btn = QPushButton(self)
        side_btn.setObjectName("iconBtn")
        side_btn.setFixedSize(30, 30)
        side_btn.setIcon(icon("panel-left", C["K32_INK2"], 16))
        side_btn.setToolTip("显示 / 隐藏会话栏 (Ctrl+B)")
        side_btn.clicked.connect(self.sidebarToggle.emit)
        lay.addWidget(side_btn)

        self.title = ElidedLabel("新对话", "k32HeaderTitle")
        lay.addWidget(self.title, 1)

        self.conn_badge = QLabel("", self)
        self.conn_badge.setObjectName("k32ConnBadge")
        self.conn_badge.setWordWrap(False)
        self.conn_badge.hide()
        lay.addWidget(self.conn_badge)

        self.ws_btn = ChevronButton("工作区", "folder", self)
        self.ws_btn.setObjectName("menuPill")
        self.ws_btn.setToolTip("当前工作区；点击可切换工作区文件夹")
        ws_menu = QMenu(self.ws_btn)
        self.ws_path_action = ws_menu.addAction("")
        self.ws_path_action.setEnabled(False)
        ws_menu.addSeparator()
        sw = ws_menu.addAction("选择工作区文件夹…")
        sw.triggered.connect(self.workspaceSwitchRequested.emit)
        self.ws_btn.clicked.connect(lambda: ws_menu.popup(self.ws_btn.mapToGlobal(self.ws_btn.rect().bottomLeft())))
        self.ws_menu = ws_menu
        lay.addWidget(self.ws_btn)

        self.tier_btn = ChevronButton("工作区内", "shield", self)
        self.tier_btn.setObjectName("menuPill")
        self.tier_btn.setToolTip("执行权限档位；切换写入真实执行档配置")
        self.tier_menu = QMenu(self.tier_btn)
        for t in EXEC_TIERS:
            act = self.tier_menu.addAction(EXEC_TIER_LABELS[t])
            act.setCheckable(True)
            act.setToolTip(exec_tier_copy(t))
            act.triggered.connect(lambda checked=False, tier=t: self.tierChosen.emit(tier))
        self.tier_btn.clicked.connect(lambda: self.tier_menu.popup(self.tier_btn.mapToGlobal(self.tier_btn.rect().bottomLeft())))
        lay.addWidget(self.tier_btn)
        self.set_tier(initial_tier)

        rec_btn = QPushButton(self)
        rec_btn.setObjectName("iconBtn")
        rec_btn.setFixedSize(30, 30)
        rec_btn.setIcon(icon("history", C["K32_INK2"], 16))
        rec_btn.setToolTip("任务记录")
        rec_btn.clicked.connect(self.recordsClicked.emit)
        lay.addWidget(rec_btn)

        self.max_btn = QPushButton(self)
        self.max_btn.setObjectName("iconBtn")
        self.max_btn.setFixedSize(28, 28)
        self.max_btn.setIcon(icon("square", C["K32_MUTED"], 13))
        self.max_btn.setToolTip("最大化")
        self.max_btn.clicked.connect(self.maximizeClicked.emit)
        lay.addWidget(self.max_btn)

        min_b = QPushButton(self)
        min_b.setObjectName("iconBtn")
        min_b.setFixedSize(28, 28)
        min_b.setIcon(icon("minus", C["K32_MUTED"], 14))
        min_b.setToolTip("最小化")
        min_b.clicked.connect(self.minimizeClicked.emit)
        lay.addWidget(min_b)

        close_b = QPushButton(self)
        close_b.setObjectName("iconBtn")
        close_b.setFixedSize(28, 28)
        close_b.setIcon(icon("x", C["K32_MUTED"], 14))
        close_b.setToolTip("关闭")
        close_b.clicked.connect(self.closeClicked.emit)
        lay.addWidget(close_b)
        lay.addSpacing(4)

    def set_tier(self, tier: str):
        label = EXEC_TIER_LABELS.get(tier, EXEC_TIER_LABELS[EXEC_TIER_DEFAULT])
        self.tier_btn.setText(label)
        self.tier_btn.setProperty("warn", tier == "host-auto")
        self.tier_btn.style().unpolish(self.tier_btn)
        self.tier_btn.style().polish(self.tier_btn)
        for i, act in enumerate(self.tier_menu.actions()):
            act.setChecked(EXEC_TIERS[i] == tier)

    def set_workspace(self, path_text: str):
        from pathlib import Path

        p = Path(str(path_text or ""))
        name = p.name or str(path_text or "工作区")
        self.ws_btn.setText(name)
        self.ws_path_action.setText(str(path_text or ""))
        self.ws_btn.setToolTip(f"当前工作区：{path_text}（点击切换）")

    def set_maximized(self, maximized: bool):
        self.max_btn.setIcon(icon("restore" if maximized else "square", C["K32_MUTED"], 13))
        self.max_btn.setToolTip("还原窗口" if maximized else "最大化")

    def set_connection_notice(self, text: str, tooltip: str = ""):
        clean = " ".join(str(text or "").split())
        self.conn_badge.setText(clean[:36] + ("…" if len(clean) > 36 else ""))
        self.conn_badge.setToolTip(tooltip or clean)
        self.conn_badge.setVisible(bool(clean))


class K32SessionRow(ClickFrame):
    def __init__(self, session_id: str, title: str, meta: str, parent=None):
        super().__init__(parent)
        self.session_id = str(session_id)
        self.title_text = str(title or "未命名会话")
        self.setObjectName("sessionRow")
        self.setProperty("selected", False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        self.title_lab = ElidedLabel(self.title_text, "sessionRowTitle")
        title_row.addWidget(self.title_lab, 1)
        self.draft_badge = QLabel("草稿", self)
        self.draft_badge.setObjectName("draftBadge")
        self.draft_badge.setToolTip("此会话有未发送的草稿")
        self.draft_badge.hide()
        title_row.addWidget(self.draft_badge, 0)
        lay.addLayout(title_row)
        self.meta_lab = ElidedLabel(meta, "sessionRowMeta")
        lay.addWidget(self.meta_lab)

    def set_selected(self, value: bool):
        self.setProperty("selected", bool(value))
        self.style().unpolish(self)
        self.style().polish(self)

    def set_draft(self, has_draft: bool):
        self.draft_badge.setVisible(bool(has_draft))


class K32Sidebar(QFrame):
    newChatRequested = Signal()
    sessionSelected = Signal(str)
    pageRequested = Signal(str)
    libraryRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("k32Sidebar")
        self.setFixedWidth(236)
        self.rows: list[K32SessionRow] = []
        self.nav_buttons: dict[str, QPushButton] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 14, 12, 10)
        outer.setSpacing(7)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        whale = QLabel(self)
        whale.setPixmap(whale_pixmap(30, C["K32_ACCENT"]))
        whale.setFixedSize(34, 34)
        whale.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_row.addWidget(whale)
        bcol = QVBoxLayout()
        bcol.setSpacing(1)
        name = QLabel("肥鱼助手", self)
        name.setObjectName("brandName")
        sub = QLabel("DeepSeek Harness", self)
        sub.setObjectName("k32BrandSub")
        sub.setObjectName("k32BrandSub")
        bcol.addWidget(name)
        bcol.addWidget(sub)
        brand_row.addLayout(bcol)
        brand_row.addStretch(1)
        outer.addLayout(brand_row)

        new_btn = QPushButton("新对话", self)
        new_btn.setObjectName("newChatBtn")
        new_btn.setIcon(icon("plus", "#FFFFFF", 15))
        new_btn.setToolTip("新建会话 (Ctrl+N)")
        new_btn.clicked.connect(self.newChatRequested.emit)
        outer.addWidget(new_btn)

        nav_wrap = QVBoxLayout()
        nav_wrap.setContentsMargins(0, 2, 0, 2)
        nav_wrap.setSpacing(2)
        for key, label, ic in (("chat", "对话", "message"), ("tasks", "任务记录", "history"), ("settings", "设置", "settings")):
            b = QPushButton(label, self)
            b.setObjectName("navBtn")
            b.setProperty("active", key == "chat")
            b.setIcon(icon(ic, C["K32_INK2"], 14))
            b.clicked.connect(lambda checked=False, k=key: self.pageRequested.emit(k))
            nav_wrap.addWidget(b)
            self.nav_buttons[key] = b
        outer.addLayout(nav_wrap)

        self.search_entry = ClickFrame(self)
        self.search_entry.setObjectName("sideSearchEntry")
        self.search_entry.setAccessibleName("搜索会话 Ctrl+K")
        se_lay = QHBoxLayout(self.search_entry)
        se_lay.setContentsMargins(10, 7, 10, 7)
        se_lay.setSpacing(7)
        se_icon = QLabel(self)
        se_icon.setPixmap(icon("search", C["K32_MUTED"], 14).pixmap(14, 14))
        se_lay.addWidget(se_icon)
        se_text = QLabel("搜索会话", self)
        se_text.setStyleSheet(f"font-size: 12px; color: {C['K32_MUTED']};")
        se_lay.addWidget(se_text)
        se_lay.addStretch(1)
        se_key = QLabel("Ctrl+K", self)
        se_key.setStyleSheet(f"font-family: 'Cascadia Mono'; font-size: 10.5px; color: {C['K32_MUTED2']};")
        se_lay.addWidget(se_key)
        self.search_entry.clicked.connect(self.libraryRequested.emit)
        outer.addWidget(self.search_entry)

        sec_row = QHBoxLayout()
        sec_row.setContentsMargins(4, 6, 2, 0)
        section = QLabel("最近会话", self)
        section.setObjectName("sideSection")
        sec_row.addWidget(section)
        sec_row.addStretch(1)
        all_b = QPushButton("会话库", self)
        all_b.setObjectName("ghostAction")
        all_b.setStyleSheet(f"font-size: 11px; padding: 1px 5px; color: {C['K32_ACCENT']};")
        all_b.clicked.connect(self.libraryRequested.emit)
        sec_row.addWidget(all_b)
        outer.addLayout(sec_row)

        self.list_scroll = QScrollArea(self)
        self.list_scroll.setObjectName("k32SidebarSessions")
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_scroll.viewport().setAutoFillBackground(False)
        host = QWidget()
        host.setObjectName("k32SidebarListHost")
        host.setStyleSheet("QWidget#k32SidebarListHost { background: transparent; }")
        self.list_lay = QVBoxLayout(host)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(2)
        self.list_lay.addStretch(1)
        self.list_scroll.setWidget(host)
        outer.addWidget(self.list_scroll, 1)

        self.foot_lab = QLabel("", self)
        self.foot_lab.setObjectName("k32SidebarFoot")
        self.foot_lab.setStyleSheet(f"font-size: 11px; color: {C['K32_MUTED2']}; padding-left: 4px;")
        self.foot_lab.setWordWrap(True)
        outer.addWidget(self.foot_lab)

    def set_sessions(self, metas, current_id: str, draft_has_fn=None):
        while self.list_lay.count() > 1:
            item = self.list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self.rows = []
        for meta in list(metas or ())[:50]:
            sid = str(getattr(meta, "session_id", "") or "")
            if not sid:
                continue
            title = str(getattr(meta, "title", "") or "") or "未命名会话"
            t = format_session_time(str(getattr(meta, "updated_at", "") or ""))
            state = str(getattr(meta, "state", "") or "")
            state_txt = "运行中 · " if state == "running" else ""
            meta_line = f"{state_txt}{t}" if t else (state_txt.rstrip(" · ") or "已登记")
            row = K32SessionRow(sid, title, meta_line, self.list_scroll.widget())
            row.setToolTip(f"会话：{title}\n{title == '未命名会话' and sid or title}")
            row.set_selected(sid == current_id)
            has_draft = bool(draft_has_fn(sid)) if callable(draft_has_fn) else False
            row.set_draft(has_draft)
            row.clicked.connect(lambda s=sid: self.sessionSelected.emit(s))
            self.list_lay.insertWidget(self.list_lay.count() - 1, row)
            self.rows.append(row)

    def select(self, session_id: str | None):
        for r in self.rows:
            r.set_selected(r.session_id == session_id)

    def set_active_page(self, key: str):
        for k, b in self.nav_buttons.items():
            active = k == key
            b.setProperty("active", active)
            b.style().unpolish(b)
            b.style().polish(b)


class K32SessionLibrary(QWidget):
    sessionChosen = Signal(str)
    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.card = QFrame(self)
        self.card.setObjectName("sessionLibCard")
        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("会话库", self.card)
        title.setObjectName("k32LibTitle")
        title.setStyleSheet("font-size: 16px; font-weight: 700;")
        top.addWidget(title)
        hint = QLabel("Enter 打开 · ↑↓ 选择 · Tab 在库内切换 · Esc 关闭", self.card)
        hint.setObjectName("mutedText")
        top.addWidget(hint)
        top.addStretch(1)
        self.close_btn = QPushButton(self.card)
        self.close_btn.setObjectName("iconBtn")
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setIcon(icon("x", C["K32_MUTED"], 14))
        self.close_btn.setToolTip("关闭会话库")
        self.close_btn.clicked.connect(self.close_library)
        top.addWidget(self.close_btn)
        lay.addLayout(top)

        from PySide6.QtWidgets import QLineEdit

        self.search = QLineEdit(self.card)
        self.search.setObjectName("sideSearch")
        self.search.setPlaceholderText("搜索全部已登记会话的标题…")
        self.search.textChanged.connect(self._rebuild)
        self.search.installEventFilter(self)
        lay.addWidget(self.search)

        self.list_scroll = QScrollArea(self.card)
        self.list_scroll.setObjectName("libraryListScroll")
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_scroll.viewport().setAutoFillBackground(False)
        host = QWidget()
        host.setObjectName("libraryListHost")
        self.list_lay = QVBoxLayout(host)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(3)
        self.list_lay.addStretch(1)
        self.list_scroll.setWidget(host)
        lay.addWidget(self.list_scroll, 1)

        self._all_rows: list[dict] = []
        self._row_widgets: list = []
        self._active_idx = 0
        self._return_focus = None
        self.hide()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(24, 34, 56, 38))
        p.end()

    def mousePressEvent(self, event):
        if not self.card.geometry().contains(event.position().toPoint()):
            self.close_library()
        super().mousePressEvent(event)

    def reposition(self):
        if self.parentWidget() is None:
            return
        self.setGeometry(self.parentWidget().rect())
        w = min(680, max(300, self.width() - 48))
        h = min(540, max(300, self.height() - 44))
        self.card.setGeometry((self.width() - w) // 2, max(14, (self.height() - h) // 2 - 6), w, h)

    def open_library(self, rows: list[dict]):
        from PySide6.QtWidgets import QApplication

        cur = QApplication.focusWidget()
        if cur is not None and not (cur is self or self.isAncestorOf(cur)):
            self._return_focus = cur
        self._all_rows = list(rows or [])
        self._active_idx = 0
        self.reposition()
        self.show()
        self.raise_()
        self.search.clear()
        self._rebuild()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self.search.setFocus(Qt.FocusReason.OtherFocusReason)

    def close_library(self):
        if self.isHidden():
            return
        self.hide()
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self.closed.emit()

    def shutdown(self):
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def _focusables(self) -> list:
        return [w for w in [self.search, *self._row_widgets, self.close_btn] if w.isEnabled() and w.isVisibleTo(self)]

    def _cycle_focus(self, backward: bool):
        from PySide6.QtWidgets import QApplication

        items = self._focusables()
        if not items:
            return
        cur = QApplication.focusWidget()
        try:
            idx = items.index(cur)
        except ValueError:
            idx = 0 if not backward else 1
        target = items[(idx + (-1 if backward else 1)) % len(items)]
        target.setFocus(Qt.FocusReason.TabFocusReason)
        if self.list_scroll.isAncestorOf(target):
            self.list_scroll.ensureWidgetVisible(target, 0, 10)

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent

        if self.isVisible():
            et = event.type()
            if et in (QEvent.Type.Shortcut, QEvent.Type.ShortcutOverride):
                return True
            if et == QEvent.Type.KeyPress:
                key = event.key()
                if obj is self.search and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                    self._move(-1 if key == Qt.Key.Key_Up else 1)
                    return True
                if obj is self.search and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    self.open_active()
                    return True
                if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                    backward = key == Qt.Key.Key_Backtab or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                    self._cycle_focus(backward)
                    return True
                if key == Qt.Key.Key_Escape:
                    self.close_library()
                    return True
                from PySide6.QtWidgets import QWidget as _QWidget

                inside = isinstance(obj, _QWidget) and (obj is self or self.isAncestorOf(obj))
                if not inside:
                    return True
        return super().eventFilter(obj, event)

    def _move(self, delta: int):
        n = len(self._filtered)
        if not n:
            return
        self._active_idx = (self._active_idx + delta) % n
        self._rebuild(keep_focus=True)

    def _rebuild(self, keep_focus: bool = False):
        from PySide6.QtWidgets import QApplication

        cur_fw = QApplication.focusWidget()
        had_row_focus = cur_fw in self._row_widgets
        q = self.search.text().strip().lower()
        self._filtered = [r for r in self._all_rows if not q or q in str(r.get("title", "") + r.get("preview", "")).lower()]
        self._active_idx = max(0, min(self._active_idx, len(self._filtered) - 1))
        while self.list_lay.count() > 1:
            it = self.list_lay.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()
        self._row_widgets = []
        active_w = None
        for i, r in enumerate(self._filtered):
            active = i == self._active_idx
            row = ClickFrame(self.list_scroll.widget())
            row.setObjectName("libraryRow")
            row.setProperty("active", active)
            row.style().unpolish(row)
            row.style().polish(row)
            h = QHBoxLayout(row)
            h.setContentsMargins(11, 8, 11, 8)
            col = QVBoxLayout()
            col.setSpacing(2)
            trow = QHBoxLayout()
            trow.setSpacing(6)
            tl = QLabel(str(r.get("title") or "未命名会话"), row)
            tl.setStyleSheet(f"font-size: 13px; font-weight: {'700' if active else '500'};")
            trow.addWidget(tl)
            if r.get("draft"):
                tag = QLabel("草稿", row)
                tag.setObjectName("libDraftBadge")
                trow.addWidget(tag)
            trow.addStretch(1)
            col.addLayout(trow)
            snippet = str(r.get("preview") or "")
            if snippet:
                sl = ElidedLabel(snippet, "mutedText")
                col.addWidget(sl)
            h.addLayout(col, 1)
            ml = QLabel(str(r.get("meta") or ""), row)
            ml.setObjectName("mutedText")
            h.addWidget(ml)
            sid = str(r.get("session_id") or "")
            row.clicked.connect(lambda s=sid: self._choose(s))
            self.list_lay.insertWidget(self.list_lay.count() - 1, row)
            self._row_widgets.append(row)
            if active:
                active_w = row
        if not self._filtered:
            e = QLabel("没有匹配的会话。", self.list_scroll.widget())
            e.setObjectName("mutedText")
            self.list_lay.insertWidget(0, e)
        if keep_focus and had_row_focus and active_w is not None:
            active_w.setFocus(Qt.FocusReason.TabFocusReason)
        if active_w is not None:
            QTimer.singleShot(0, lambda w=active_w: self.list_scroll.ensureWidgetVisible(w, 0, 6))

    def open_active(self):
        if self._filtered:
            sid = str(self._filtered[self._active_idx].get("session_id") or "")
            if sid:
                self._choose(sid)

    def _choose(self, sid: str):
        self.hide()
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self.sessionChosen.emit(sid)
        self.closed.emit()
