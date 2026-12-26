# -*- coding: utf-8 -*-
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QMouseEvent, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .theme import (
    MONO_FONT,
    C,
    ChevronLabel,
    MenuChevronButton,
    SpineMarker,
    StatusGlyph,
    SwimTrack,
    icon,
)
from .identity import WhaleAvatar, WhaleContextButton
from ..commands import CommandState, CommandRegistry as _Registry

def build_command_registry():
    return _Registry()



class ClickFrame(QFrame):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._kbd_focus = False

    def focusInEvent(self, event):
        self._kbd_focus = event.reason() != Qt.FocusReason.MouseFocusReason
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        self._kbd_focus = False
        super().focusOutEvent(event)
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._kbd_focus and self.hasFocus():
            pen = QPen(QColor(C["accent"]), 2)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(pen)
            painter.drawRoundedRect(QRectF(1.2, 1.2, max(0.0, self.width() - 2.4), max(0.0, self.height() - 2.4)), 7, 7)
            painter.end()


def icon_button(name: str, tooltip: str, size: int = 30, icon_size: int = 16, color: str = C["ink2"]) -> QPushButton:
    b = QPushButton()
    b.setObjectName("iconBtn")
    b.setFixedSize(size, size)
    b.setIcon(icon(name, color, icon_size))
    b.setIconSize(QSize(icon_size, icon_size))
    b.setToolTip(tooltip)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def text_label(text: str, obj: str = "bodyProse", wrap: bool = True) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName(obj)
    lab.setWordWrap(wrap)
    if wrap:
        lab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    return lab


def rich_label(html: str, obj: str = "bodyProse") -> QLabel:
    lab = QLabel(html)
    lab.setObjectName(obj)
    lab.setTextFormat(Qt.TextFormat.RichText)
    lab.setWordWrap(True)
    lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    lab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    return lab


def clear_layout(layout: QVBoxLayout):
    def dispose(item):
        w = item.widget()
        if w is not None:
            w.hide()
            w.deleteLater()
        sub = item.layout()
        if sub is not None:
            while sub.count():
                dispose(sub.takeAt(0))
            sub.deleteLater()

    while layout.count():
        dispose(layout.takeAt(0))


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
        self._full_text = str(text)
        super().setText(self._full_text)
        self.updateGeometry()
        self._update_elide()
        self.setToolTip(self._full_text if len(self._full_text) > 24 else "")

    def text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:
        w = self.fontMetrics().horizontalAdvance(self._full_text) + 6
        return QSize(min(self.maximumWidth(), max(self.minimumWidth(), w)), max(22, self.fontMetrics().height() + 4))

    def minimumSizeHint(self) -> QSize:
        return QSize(self.minimumWidth(), self.fontMetrics().height() + 4)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elide()
        self.update()

    def _update_elide(self):
        width = self.width() if self.width() > 8 else min(self.maximumWidth(), self.sizeHint().width())
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, max(4, width))
        if elided != super().text():
            super().setText(elided)
        if elided != self._full_text and self.toolTip() != self._full_text:
            self.setToolTip(self._full_text)
        self.update()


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
        self.label = QLabel()
        self.label.setWordWrap(True)
        self.label.setStyleSheet(f"font-size: 12px; color: {C['ink']}; background: transparent;")
        lay.addWidget(self.label)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setObjectName("outlineBtn")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setDefault(False)
        self.cancel_btn.clicked.connect(self._cancel)
        row.addWidget(self.cancel_btn)
        self.confirm_btn = QPushButton("确认执行")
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


class SessionRow(ClickFrame):
    def __init__(self, session_id: str, title: str, meta: str, parent=None):
        super().__init__(parent)
        self.session_id = session_id
        self.title_text = title
        self.setObjectName("sessionRow")
        self.setProperty("selected", False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        self.title_lab = ElidedLabel(title, "sessionRowTitle")
        title_row.addWidget(self.title_lab, 1)
        self.draft_badge = QLabel("草稿", self)
        self.draft_badge.setObjectName("draftBadge")
        self.draft_badge.setToolTip("此会话有未发送的输入草稿")
        title_row.addWidget(self.draft_badge, 0)
        self.draft_badge.hide()
        self.meta_lab = QLabel(meta)
        self.meta_lab.setObjectName("sessionRowMeta")
        lay.addLayout(title_row)
        lay.addWidget(self.meta_lab)

    def set_selected(self, value: bool):
        self.setProperty("selected", value)
        self.style().unpolish(self)
        self.style().polish(self)

    def set_draft(self, has_draft: bool):
        self.draft_badge.setVisible(bool(has_draft))



class Sidebar(QFrame):
    newChatRequested = Signal()
    sessionSelected = Signal(str)
    searchRequested = Signal()
    settingsRequested = Signal()
    recordsRequested = Signal()
    collapseRequested = Signal()
    navRequested = Signal(str)
    libraryRequested = Signal()

    SESSIONS: list = []
    MAX_RECENT = 7

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setFixedWidth(232)
        self.rows: list[SessionRow] = []
        self.nav_buttons: dict[str, QPushButton] = {}
        self._session_items: list[tuple] = []
        self._signature = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 14, 12, 10)
        outer.setSpacing(7)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        brand_row.addWidget(WhaleAvatar("idle", 38, brand_gold=True))
        bcol = QVBoxLayout()
        bcol.setSpacing(1)
        name = QLabel("肥鱼助手")
        name.setObjectName("brandName")
        sub = QLabel("桌面智能体工作台")
        sub.setStyleSheet(f"font-size: 11px; color: {C['muted']}; background: transparent;")
        bcol.addWidget(name)
        bcol.addWidget(sub)
        brand_row.addLayout(bcol)
        brand_row.addStretch(1)
        outer.addLayout(brand_row)

        new_btn = QPushButton("新对话")
        new_btn.setObjectName("newChatBtn")
        new_btn.setToolTip("新建对话 (Ctrl+N)")
        new_btn.setIcon(icon("plus", C["accent"], 16))
        new_btn.setIconSize(QSize(15, 15))
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.clicked.connect(self.newChatRequested.emit)
        outer.addWidget(new_btn)

        nav_wrap = QVBoxLayout()
        nav_wrap.setContentsMargins(0, 2, 0, 2)
        nav_wrap.setSpacing(2)
        for key, label, ic in (("chat", "对话", "message"), ("tasks", "任务记录", "history"), ("settings", "设置", "settings")):
            b = QPushButton(label)
            b.setObjectName("navBtn")
            b.setProperty("active", key == "chat")
            b.setIcon(icon(ic, C["ink2"], 14))
            b.setIconSize(QSize(14, 14))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda checked=False, k=key: self.navRequested.emit(k))
            nav_wrap.addWidget(b)
            self.nav_buttons[key] = b
        outer.addLayout(nav_wrap)

        self.search_entry = ClickFrame()
        self.search_entry.setObjectName("sideSearchEntry")
        self.search_entry.setAccessibleName("搜索会话 Ctrl+K")
        self.search_entry.setToolTip("打开会话库搜索全部会话 (Ctrl+K)")
        se_lay = QHBoxLayout(self.search_entry)
        se_lay.setContentsMargins(10, 7, 10, 7)
        se_lay.setSpacing(7)
        se_icon = QLabel()
        se_icon.setPixmap(icon("search", C["muted"], 14).pixmap(14, 14))
        se_lay.addWidget(se_icon)
        se_text = QLabel("搜索会话")
        se_text.setStyleSheet(f"font-size: 12px; color: {C['muted']}; background: transparent;")
        se_lay.addWidget(se_text)
        se_lay.addStretch(1)
        se_key = QLabel("Ctrl+K")
        se_key.setStyleSheet(f"font-family: 'Cascadia Mono'; font-size: 12px; color: {C['muted']}; background: transparent;")
        se_lay.addWidget(se_key)
        self.search_entry.clicked.connect(self.searchRequested.emit)
        outer.addWidget(self.search_entry)

        sec_row = QHBoxLayout()
        sec_row.setContentsMargins(4, 6, 2, 0)
        section = QLabel("最近会话")
        section.setObjectName("sideSection")
        sec_row.addWidget(section)
        sec_row.addStretch(1)
        all_b = QPushButton("会话库")
        all_b.setObjectName("ghostAction")
        all_b.setStyleSheet(f"font-size: 12px; padding: 1px 5px; color: {C['accent']}; background: transparent;")
        all_b.clicked.connect(self.libraryRequested.emit)
        sec_row.addWidget(all_b)
        outer.addLayout(sec_row)

        self.list_host = QWidget()
        self.list_lay = QVBoxLayout(self.list_host)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(2)
        self.empty_hint = QLabel("还没有历史会话")
        self.empty_hint.setObjectName("mutedText")
        self.empty_hint.setStyleSheet(f"font-size: 12px; color: {C['muted']}; padding: 6px; background: transparent;")
        self.list_lay.addWidget(self.empty_hint)
        self.list_lay.addStretch(1)
        outer.addWidget(self.list_host, 1)

        self.footer_lab = QLabel("正在连接执行引擎…")
        self.footer_lab.setStyleSheet(f"font-size: 11px; color: {C['muted']}; padding-left: 6px; background: transparent;")
        self.footer_lab.setWordWrap(True)
        outer.addWidget(self.footer_lab)

    def set_sessions(self, items: list[tuple], selected_id: str = "", draft_flags: dict | None = None):
        clean = []
        for item in items or ():
            sid, title, meta = str(item[0] or ""), str(item[1] or ""), str(item[2] or "")
            ws = str(item[3] or "") if len(item) > 3 else ""
            if sid:
                clean.append((sid, title or "未命名会话", meta, ws))
        sig = tuple(clean[:self.MAX_RECENT])
        self._session_items = clean
        drafts = draft_flags or {}
        if sig != self._signature:
            self._signature = sig
            while self.list_lay.count() > 2:
                it = self.list_lay.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.hide()
                    w.deleteLater()
            self.rows = []
            for idx, (sid, title, meta, ws) in enumerate(sig):
                row = SessionRow(sid, title, meta)
                row.workspace = ws
                row.clicked.connect(lambda s=sid: self.sessionSelected.emit(s))
                self.list_lay.insertWidget(idx, row)
                self.rows.append(row)
            self.empty_hint.setVisible(not sig)
        for row in self.rows:
            row.set_draft(bool(drafts.get(row.session_id)))
        self.select(selected_id)

    def set_footer(self, text: str):
        self.footer_lab.setText(str(text or ""))

    def set_active_nav(self, key: str):
        for k, b in self.nav_buttons.items():
            b.setProperty("active", k == key)
            b.style().unpolish(b)
            b.style().polish(b)
            ic_name = {"chat": "message", "tasks": "history", "settings": "settings"}[k]
            b.setIcon(icon(ic_name, C["accent"] if k == key else C["ink2"], 14))

    def select(self, session_id: str | None):
        for row in self.rows:
            row.set_selected(row.session_id == session_id)

    def set_drafts(self, drafts: dict):
        flags = {}
        for sid, entry in (drafts or {}).items():
            flags[sid] = bool(str(entry.get("text") or "").strip() or entry.get("attachments")) if isinstance(entry, dict) else bool(entry)
        for row in self.rows:
            row.set_draft(bool(flags.get(row.session_id)))



class HeaderBar(QFrame):
    sidebarToggle = Signal()
    workspaceChosen = Signal(str)
    permissionChosen = Signal(str)
    sceneChosen = Signal(str)
    recordsClicked = Signal()
    fishPillClicked = Signal()
    minimizeClicked = Signal()
    closeClicked = Signal()
    maximizeClicked = Signal()

    SCENES: list = []
    PERMISSIONS = [("只读", "只读检索，不修改文件"), ("工作区内", "读写当前工作区，按审批档确认"), ("完全开放", "放开工作区外路径，敏感根仍拒绝")]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("headerBar")
        self.setFixedHeight(52)
        self.workspace = ""
        self.permission = "工作区内"
        self.permission_tier = ""
        self.workspace_path = ""
        self._workspaces: list[tuple[str, str]] = []

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 10, 0)
        lay.setSpacing(8)

        side_btn = icon_button("panel-left", "显示 / 隐藏会话栏 (Ctrl+B)")
        side_btn.clicked.connect(self.sidebarToggle.emit)
        lay.addWidget(side_btn)

        self.title = ElidedLabel("新对话", "sessionTitle")
        lay.addWidget(self.title, 1)

        self.live_btn = QPushButton("")
        self.live_btn.setObjectName("livePill")
        self.live_btn.setVisible(False)
        self.live_btn.clicked.connect(self.fishPillClicked.emit)
        lay.addWidget(self.live_btn)

        self.ws_btn = MenuChevronButton("工作区", "folder")
        self.ws_btn.setObjectName("menuPill")
        self.ws_btn.setToolTip("选择工作区")
        self.ws_menu = self._make_menu(self.ws_btn)
        self.ws_menu.aboutToShow.connect(self._populate_ws_menu)
        self.ws_btn.clicked.connect(lambda: self.ws_menu.popup(self.ws_btn.mapToGlobal(self.ws_btn.rect().bottomLeft())))
        lay.addWidget(self.ws_btn)

        self.perm_btn = MenuChevronButton(self.permission, "shield")
        self.perm_btn.setObjectName("menuPill")
        self.perm_btn.setToolTip("执行权限：点击切换确认级别")
        perm_menu = self._make_menu(self.perm_btn)
        for tier_key, label, desc in self._tier_rows():
            act = perm_menu.addAction(f"{label}   ·   {desc}")
            act.setCheckable(True)
            act.setChecked(label == self.permission)
            act.triggered.connect(lambda checked=False, t=tier_key: self.permissionChosen.emit(t))
        self.perm_menu = perm_menu
        self.perm_btn.clicked.connect(lambda: self.perm_menu.popup(self.perm_btn.mapToGlobal(self.perm_btn.rect().bottomLeft())))
        lay.addWidget(self.perm_btn)

        rec_btn = icon_button("history", "任务记录与交付历史")
        rec_btn.clicked.connect(self.recordsClicked.emit)
        lay.addWidget(rec_btn)

        lay.addSpacing(4)
        self.max_btn = icon_button("square", "最大化", 28, 14, C["muted"])
        self.max_btn.clicked.connect(self.maximizeClicked.emit)
        lay.addWidget(self.max_btn)
        min_b = icon_button("minus", "最小化", 28, 14, C["muted"])
        min_b.clicked.connect(self.minimizeClicked.emit)
        close_b = icon_button("x", "关闭", 28, 14, C["muted"])
        close_b.clicked.connect(self.closeClicked.emit)
        lay.addWidget(min_b)
        lay.addWidget(close_b)

    @staticmethod
    def _tier_rows():
        from ..harness_session import EXEC_TIERS, EXEC_TIER_LABELS

        short = {
            "read-only": "仅读取与检索，不修改文件",
            "workspace": "读写当前工作区，高危动作按审批档确认",
            "host-auto": "放开工作区外路径，敏感根仍拒绝",
        }
        return [(key, EXEC_TIER_LABELS.get(key, key), short.get(key, "")) for key in EXEC_TIERS]

    def _make_menu(self, parent) -> QMenu:
        return QMenu(parent)

    def set_workspaces(self, items: list[tuple[str, str]]):
        seen = set()
        clean = []
        for name, path in items or ():
            path = str(path or "").strip()
            name = str(name or "").strip() or (Path(path).name if path else "")
            if path and path not in seen:
                seen.add(path)
                clean.append((name, path))
        self._workspaces = clean
        self._populate_ws_menu()

    def _populate_ws_menu(self):
        self.ws_menu.clear()
        cur_path = str(getattr(self, "workspace_path", "") or "")
        for name, path in self._workspaces:
            act = self.ws_menu.addAction(f"{name}   ·   {path}")
            act.setCheckable(True)
            act.setChecked(path == cur_path)
            act.triggered.connect(lambda checked=False, p=path: self.workspaceChosen.emit(p))
        if not self._workspaces:
            cur = self.ws_menu.addAction(self.ws_btn.text())
            cur.setEnabled(False)
        self.ws_menu.addSeparator()
        add_act = self.ws_menu.addAction("打开其他工作区文件夹…")
        add_act.triggered.connect(self._browse_workspace)

    def _choose_ws(self, name: str):
        self.workspaceChosen.emit(name)

    def _browse_workspace(self):
        from PySide6.QtWidgets import QFileDialog

        start = str(getattr(self, "workspace_path", "") or str(Path.home()))
        d = QFileDialog.getExistingDirectory(self, "选择工作区文件夹", start)
        if d:
            self.workspaceChosen.emit(d)

    def set_workspace(self, path: str):
        path = str(path or "")
        self.workspace_path = path
        name = Path(path).name if path else "工作区"
        self.workspace = name or path or "工作区"
        self.ws_btn.setText(self.workspace)
        self.ws_btn.setToolTip(f"当前工作区：{path}" if path else "选择工作区")

    def set_maximized(self, maximized: bool):
        self.max_btn.setIcon(icon("restore" if maximized else "square", C["muted"], 14))
        self.max_btn.setToolTip("还原窗口" if maximized else "最大化窗口")

    def set_permission(self, value: str):
        tier_key = ""
        for key, label, _desc in self._tier_rows():
            if value in (key, label):
                tier_key = key
                value = label
                break
        self.permission = value
        self.permission_tier = tier_key
        self.perm_btn.setText(value)
        self.perm_btn.setProperty("warn", value == "完全开放")
        self.perm_btn.style().unpolish(self.perm_btn)
        self.perm_btn.style().polish(self.perm_btn)
        self.perm_btn.update()
        for i, act in enumerate(a for a in self.perm_menu.actions() if a.isCheckable()):
            rows = self._tier_rows()
            act.setChecked(i < len(rows) and rows[i][0] == tier_key)



class ToolTraceRow(QWidget):
    readFullOutputRequested = Signal(object)

    def __init__(
        self,
        kind_icon: str,
        verb: str,
        target: str,
        state: str,
        meta: str,
        command: str = "",
        output: str = "",
        expanded: bool = False,
        line_above: bool = True,
        line_below: bool = True,
        parent=None,
        *,
        row_key: str = "",
    ):
        super().__init__(parent)
        self.row_key = str(row_key or "")
        self.full_digest = ""
        self._full_loaded = False
        self.state = state
        self.setProperty("rowState", state)
        self.elapsed = 0.0
        self.base_meta = meta
        self.expanded = expanded
        self.command_text = command
        self.output_text = output

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        self.marker = SpineMarker(state, line_above=line_above, line_below=line_below)
        self.marker.animate_pulse = False
        outer.addWidget(self.marker, 0)

        right = QWidget()
        r_lay = QVBoxLayout(right)
        r_lay.setContentsMargins(0, 1, 0, 3)
        r_lay.setSpacing(5)

        head = ClickFrame()
        head.setObjectName("toolHeader")
        head.setProperty("rowState", state)
        head.setFixedHeight(34)
        h_lay = QHBoxLayout(head)
        h_lay.setContentsMargins(6, 0, 6, 0)
        h_lay.setSpacing(8)
        self.ic = QLabel()
        self.ic.setPixmap(icon(kind_icon, C["ink2"], 15).pixmap(15, 15))
        self.ic.setFixedSize(18, 18)
        h_lay.addWidget(self.ic)
        self.title_lab = QLabel(f"{verb}  ·  {target}" if target else verb)
        self.title_lab.setObjectName("toolTitle")
        self.title_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        h_lay.addWidget(self.title_lab, 1)
        self.meta_lab = QLabel(meta)
        self.meta_lab.setObjectName("toolMeta")
        self.meta_lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.meta_lab.setMinimumWidth(0)
        self.meta_lab.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        h_lay.addWidget(self.meta_lab)
        self.chevron = ChevronLabel(expanded, 14)
        h_lay.addWidget(self.chevron)
        head.clicked.connect(self.toggle)
        self.head = head
        r_lay.addWidget(head)

        self.detail = QFrame()
        self.detail.setObjectName("toolDetail")
        d_lay = QVBoxLayout(self.detail)
        d_lay.setContentsMargins(12, 9, 12, 10)
        d_lay.setSpacing(6)
        self.cmd_row = QWidget(self.detail)
        top = QHBoxLayout(self.cmd_row)
        top.setContentsMargins(0, 0, 0, 0)
        self.cmd_lab = QLabel(command)
        self.cmd_lab.setObjectName("monoCmd")
        self.cmd_lab.setWordWrap(True)
        self.cmd_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        top.addWidget(self.cmd_lab, 1)
        cp = QPushButton("复制")
        cp.setObjectName("ghostAction")
        cp.setCursor(Qt.CursorShape.PointingHandCursor)
        cp.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.cmd_lab.text()))
        top.addWidget(cp)
        d_lay.addWidget(self.cmd_row)
        self.cmd_row.setVisible(bool(command))

        self.out_lab = QLabel(output)
        self.out_lab.setObjectName("monoOut")
        self.out_lab.setWordWrap(True)
        self.out_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.out_lab.setVisible(bool(output))
        d_lay.addWidget(self.out_lab)
        self.prog = QProgressBar(parent=self.detail)
        self.prog.setObjectName("slimProgress")
        self.prog.setRange(0, 0)
        self.prog.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.prog.setTextVisible(False)
        d_lay.addWidget(self.prog)
        self.prog.setVisible(state == "running")
        self.full_out_btn = QPushButton("读取完整输出", self.detail)
        self.full_out_btn.setObjectName("ghostAction")
        self.full_out_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.full_out_btn.setVisible(False)
        self.full_out_btn.clicked.connect(self._request_full_output)
        d_lay.addWidget(self.full_out_btn, 0, Qt.AlignmentFlag.AlignLeft)
        from PySide6.QtWidgets import QPlainTextEdit

        self.full_out_view = QPlainTextEdit(self.detail)
        self.full_out_view.setObjectName("toolFullOut")
        self.full_out_view.setReadOnly(True)
        self.full_out_view.setFixedHeight(180)
        self.full_out_view.hide()
        d_lay.addWidget(self.full_out_view)
        r_lay.addWidget(self.detail)
        self.detail.setVisible(expanded)

        outer.addWidget(right, 1)

    def toggle(self):
        self.set_expanded(not self.expanded)

    def set_expanded(self, value: bool):
        self.expanded = bool(value)
        self.detail.setVisible(self.expanded)
        self.chevron.set_expanded(self.expanded)
        self.full_out_btn.setVisible(bool(self.full_digest) and self.expanded and not self._full_loaded)
        self.full_out_view.setVisible(self.expanded and self._full_loaded)
        self.updateGeometry()
        if self.parentWidget() is not None and self.parentWidget().layout() is not None:
            self.parentWidget().layout().invalidate()

    def _request_full_output(self):
        if self.full_digest and not self._full_loaded:
            self.full_out_btn.setEnabled(False)
            self.full_out_btn.setText("读取中…")
            self.readFullOutputRequested.emit(self)

    def set_full_output(self, text: str, error: str = ""):
        self.full_out_btn.setEnabled(True)
        self.full_out_btn.setText("重新读取输出" if not error else "重试读取输出")
        if error:
            self.full_out_view.setPlainText(f"完整输出读取失败：{error}")
        else:
            from .presentation import format_tool_full_output

            self.full_out_view.setPlainText(format_tool_full_output(str(text or "")))
            self._full_loaded = True
        self.full_out_view.setVisible(True)

    def update_row(self, *, kind_icon: str, verb: str, target: str, state: str, meta: str,
                   command: str = "", output: str = "", line_above: bool = True,
                   full_digest: str | None = None):
        self.state = state
        self.setProperty("rowState", state)
        self.head.setProperty("rowState", state)
        self.head.style().unpolish(self.head)
        self.head.style().polish(self.head)
        self.base_meta = meta
        self.command_text = command
        self.output_text = output
        self.marker.line_above = line_above
        self.marker.set_state(state)
        self.marker.update()
        self.ic.setPixmap(icon(kind_icon, C["ink2"], 15).pixmap(15, 15))
        self.title_lab.setText(f"{verb}  ·  {target}" if target else verb)
        self.meta_lab.setText(meta)
        self.meta_lab.setVisible(bool(meta))
        self.cmd_lab.setText(command)
        self.cmd_row.setVisible(bool(command))
        self.out_lab.setText(output)
        self.out_lab.setVisible(bool(output))
        self.prog.setVisible(state == "running")
        if full_digest is not None:
            self.full_digest = str(full_digest or "")
        self.full_out_btn.setVisible(bool(self.full_digest) and self.expanded and (not self._full_loaded or bool(self.full_out_view.isVisibleTo(self))))
        self.set_expanded(self.expanded)

    def set_state(self, state: str, meta: str | None = None):
        self.state = state
        if self.property("rowState") != state or self.head.property("rowState") != state:
            self.setProperty("rowState", state)
            self.head.setProperty("rowState", state)
            self.head.style().unpolish(self.head)
            self.head.style().polish(self.head)
        self.marker.set_state(state)
        self.marker.update()
        if meta is not None:
            self.base_meta = meta
            self.meta_lab.setText(meta)
        self.prog.setVisible(state == "running")
        self.prog.setRange(0, 0) if state == "running" else self.prog.setRange(0, 1)


class TraceGroup(QWidget):
    readFullOutputRequested = Signal(object, str)

    def __init__(self, label: str = "执行过程", parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(3)
        top = QHBoxLayout()
        top.setContentsMargins(36, 0, 6, 0)
        self.title_lab = QLabel(label)
        self.title_lab.setObjectName("traceGroupLabel")
        top.addWidget(self.title_lab)
        top.addStretch(1)
        self.collapse_all_btn = QPushButton("全部收起")
        self.collapse_all_btn.setObjectName("ghostAction")
        self.collapse_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_all_btn.clicked.connect(self.toggle_all)
        self.collapse_all_btn.hide()
        top.addWidget(self.collapse_all_btn)
        lay.addLayout(top)
        self.rows_host = QWidget()
        self.rows_lay = QVBoxLayout(self.rows_host)
        self.rows_lay.setContentsMargins(0, 0, 0, 0)
        self.rows_lay.setSpacing(0)
        lay.addWidget(self.rows_host)
        self.rows: list[ToolTraceRow] = []
        self._by_key: dict[str, ToolTraceRow] = {}
        self._expanded_map: dict[str, bool] = {}
        self._user_pinned: dict[str, bool] = {}
        self._all_collapsed = False

    def add_row(self, row: ToolTraceRow):
        row.marker.line_above = len(self.rows) > 0
        row.marker.line_below = True
        self.rows.append(row)
        self.rows_lay.addWidget(row)

    def finalize_lines(self):
        for i, row in enumerate(self.rows):
            row.marker.line_above = i > 0
            row.marker.line_below = True
            row.marker.update()
        self.collapse_all_btn.setVisible(len(self.rows) > 1)

    def set_label(self, text: str):
        self.title_lab.setText(str(text or "执行过程"))

    def set_rows(self, specs: list[dict], label: str | None = None):
        for r in self.rows:
            self._expanded_map[r.row_key] = r.expanded
        if label is not None:
            self.set_label(label)
        wanted_keys = [str(s.get("key") or f"idx:{i}") for i, s in enumerate(specs)]
        wanted = set(wanted_keys)
        for key, row in list(self._by_key.items()):
            if key not in wanted:
                self.rows_lay.removeWidget(row)
                row.hide()
                row.deleteLater()
                self._by_key.pop(key, None)
        ordered: list[ToolTraceRow] = []
        for i, s in enumerate(specs):
            key = wanted_keys[i]
            row = self._by_key.get(key)
            expanded = self._user_pinned.get(key, bool(s.get("expanded", False)))
            if row is None:
                row = ToolTraceRow(
                    str(s.get("kind_icon") or "file"), str(s.get("verb") or "工具"),
                    str(s.get("target") or ""), str(s.get("state") or "queued"),
                    str(s.get("meta") or ""), str(s.get("command") or ""),
                    str(s.get("output") or ""), expanded=expanded,
                    row_key=key,
                )
                row.readFullOutputRequested.connect(
                    lambda _w, r=row: self.readFullOutputRequested.emit(r, r.full_digest))
                row.head.clicked.connect(lambda r=row: self._note_manual_toggle(r))
                self._by_key[key] = row
            else:
                row.update_row(
                    kind_icon=str(s.get("kind_icon") or "file"),
                    verb=str(s.get("verb") or "工具"),
                    target=str(s.get("target") or ""),
                    state=str(s.get("state") or "queued"),
                    meta=str(s.get("meta") or ""),
                    command=str(s.get("command") or ""),
                    output=str(s.get("output") or ""),
                    full_digest=str(s.get("full_digest") or ""),
                )
            row.set_expanded(expanded)
            self.rows_lay.insertWidget(i, row)
            ordered.append(row)
        self.rows = ordered
        self.finalize_lines()
        self.collapse_all_btn.setText("全部展开" if not any(r.expanded for r in self.rows) else "全部收起")
        self.setVisible(bool(self.rows))

    def _note_manual_toggle(self, row: "ToolTraceRow") -> None:
        self._user_pinned[row.row_key] = bool(row.expanded)
        self._expanded_map[row.row_key] = bool(row.expanded)
        self.collapse_all_btn.setText("全部展开" if not any(r.expanded for r in self.rows) else "全部收起")

    def toggle_all(self):
        self._all_collapsed = not all(r.expanded for r in self.rows)
        for r in self.rows:
            r.set_expanded(not self._all_collapsed)
            self._user_pinned[r.row_key] = r.expanded
            self._expanded_map[r.row_key] = r.expanded
        self.collapse_all_btn.setText("全部展开" if self._all_collapsed else "全部收起")

    def running_count(self) -> int:
        return sum(1 for r in self.rows if r.state == "running")



class FishMemberRow(QFrame):
    stateChanged = Signal()
    completed = Signal()
    toggled = Signal()
    retryRequested = Signal()
    stopRequested = Signal(str)

    def __init__(
        self,
        name: str,
        task: str,
        role: str,
        state: str,
        progress: int,
        action: str,
        log: str,
        model: str = "",
        expanded: bool = False,
        parent=None,
        *,
        member_id: str = "",
        role_kind: str = "",
        done_action: str = "",
        skipped: bool = False,
        meta_text: str = "",
        backend_status: str = "",
        stoppable: bool = False,
        detail_line: str = "",
    ):
        super().__init__(parent)
        self.setObjectName("fishRow")
        self.member_id = member_id or name or task
        self.member_name = name or ""
        self.task = task
        self.short_label = task[:8]
        self.role = role
        self.role_kind = role_kind or role or ""
        self.skipped = False
        self.state = state
        self.backend_status = backend_status or state
        self.stoppable = bool(stoppable)
        self.progress = progress
        self.progress_float = float(progress)
        self.speed = 0.0
        self.elapsed = 0.0
        self.action = action
        self.detail_line = detail_line or log
        self.done_action = done_action or "已完成并交回结果，等待主任务汇总"
        self.log = log
        self.model = model or ""
        self.meta_text = meta_text
        self.expanded = expanded
        self._stop_pending = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 2, 10, 4)
        lay.setSpacing(4)

        head = ClickFrame()
        head.setObjectName("fishRowHead")
        self.head_widget = head
        head.setMinimumHeight(38)
        head.setAccessibleName(self.primary_text())
        h = QHBoxLayout(head)
        h.setContentsMargins(8, 3, 6, 3)
        h.setSpacing(8)
        self.glyph = StatusGlyph(self._glyph_state(state), 16)
        h.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name_lab = ElidedLabel(self.member_name, "fishMemberName", parent=head)
        self.name_lab.setMaximumWidth(200)
        h.addWidget(self.name_lab, 0)
        self.name_lab.setVisible(bool(self.member_name and self.member_name != task))

        self.task_lab = ElidedLabel(task, parent=head)
        self.task_lab.setStyleSheet(f"color: {C['ink']}; font-size: 13px; background: transparent;")
        self.task_lab.setMinimumWidth(48)
        h.addWidget(self.task_lab, 4)

        self.track = SwimTrack(self._track_state(state), self.progress_float)
        self.track.clicked.connect(self.toggle)
        h.addWidget(self.track, 3)

        self.model_lab = ElidedLabel(self.model, "fishModelTag", parent=head)
        self.model_lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.model_lab.setMinimumWidth(88)
        self.model_lab.setMaximumWidth(156)
        self.model_lab.setVisible(bool(self.model))
        h.addWidget(self.model_lab, 0)

        self.meta = QLabel()
        self.meta.setObjectName("toolMeta")
        self.meta.setStyleSheet(f"font-family: '{MONO_FONT}', Consolas; font-size: 12px; color: {C['muted']}; background: transparent;")
        self.meta.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.meta.setMinimumWidth(0)
        h.addWidget(self.meta, 0)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setObjectName("smallStop")
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.setAccessibleName(f"停止 {self.primary_text()}")
        self.stop_btn.clicked.connect(self.stop)
        h.addWidget(self.stop_btn, 0)
        self.retry_btn = QPushButton("重试", head)
        self.retry_btn.setObjectName("smallRetry")
        self.retry_btn.hide()
        self.chevron = ChevronLabel(expanded, 14)
        h.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        head.clicked.connect(self.toggle)
        lay.addWidget(head)

        self.detail = QFrame()
        self.detail.setObjectName("fishDetail")
        d = QVBoxLayout(self.detail)
        d.setContentsMargins(10, 7, 10, 8)
        d.setSpacing(5)
        self.action_lab = QLabel(action)
        self.action_lab.setStyleSheet(f"font-size: 13px; color: {C['ink2']}; background: transparent;")
        self.action_lab.setWordWrap(True)
        d.addWidget(self.action_lab)
        self.log_lab = QLabel(self.detail_line)
        self.log_lab.setWordWrap(True)
        self.log_lab.setStyleSheet(f"font-size: 12px; color: {C['muted']}; background: transparent;")
        self.log_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        d.addWidget(self.log_lab)
        self.log_lab.setVisible(bool(self.detail_line))
        lay.addWidget(self.detail)

        self.set_expanded(expanded, emit=False)
        self.refresh()

    @staticmethod
    def _glyph_state(state: str) -> str:
        return {"queued": "pending", "stopped": "queued"}.get(state, state)

    @staticmethod
    def _track_state(state: str) -> str:
        return state

    def primary_text(self) -> str:
        return self.member_name if self.member_name else self.task

    def toggle(self):
        self.set_expanded(not self.expanded)

    def set_expanded(self, value: bool, emit: bool = True):
        changed = bool(value) != self.expanded
        self.expanded = bool(value)
        self.detail.setVisible(self.expanded)
        self.chevron.set_expanded(self.expanded)
        if changed and emit:
            self.toggled.emit()

    def stop(self):
        if self.stoppable and not self._stop_pending:
            self._stop_pending = True
            self.stop_btn.setEnabled(False)
            self.stop_btn.setText("停止中…")
            self.stop_btn.setVisible(False)
            self.stopRequested.emit(self.member_id)

    def clear_stop_pending(self):
        self._stop_pending = False
        self.stop_btn.setEnabled(True)
        self.stop_btn.setText("停止")
        self.refresh()

    def advance(self, animate: bool = True):
        return

    def refresh_meta(self):
        if self.meta_text:
            self.meta.setText(self.meta_text)
            return
        labels = {"running": "进行中", "done": "已完成", "queued": "排队中", "stopped": "已取消", "failed": "失败"}
        self.meta.setText(labels.get(self.state, "状态未知"))

    def update_from(self, *, name: str, task: str, state: str, progress: int, action: str,
                    model: str, meta_text: str, backend_status: str, stoppable: bool, detail_line: str = ""):
        self.member_name = name or ""
        self.task = task
        self.state = state
        self.backend_status = backend_status or state
        self.progress = progress
        self.progress_float = float(progress)
        self.action = action
        self.model = model or ""
        self.meta_text = meta_text
        self.stoppable = bool(stoppable)
        self.detail_line = detail_line or ""
        if self.state in ("done", "failed", "stopped"):
            self._stop_pending = False
        self.name_lab.setText(self.member_name)
        self.name_lab.setVisible(bool(self.member_name and self.member_name != self.task))
        self.task_lab.setText(self.task)
        self.model_lab.setText(self.model)
        self.model_lab.setVisible(bool(self.model))
        self.action_lab.setText(self.action)
        self.log_lab.setText(self.detail_line)
        self.log_lab.setVisible(bool(self.detail_line))
        self.stop_btn.setEnabled(not self._stop_pending)
        self.stop_btn.setText("停止")
        self.head_widget.setAccessibleName(self.primary_text())
        self.updateGeometry()
        self.detail.updateGeometry()
        self.refresh()

    def refresh(self):
        self.glyph.set_state(self._glyph_state(self.state))
        self.refresh_meta()
        self.stop_btn.setVisible(self.stoppable and not self._stop_pending and self.state in ("running", "queued"))
        self.retry_btn.hide()
        self.track.set_state(self._track_state(self.state), self.progress_float)
        self.track.setToolTip(f"{self.primary_text()} · {self.meta.text()}（点击展开或收起）")
        self.action_lab.setText(self.action)
        self.action_lab.parentWidget().updateGeometry()
        self.detail.updateGeometry()


class EvidenceSummary(QWidget):
    def __init__(self, summary_text: str, meta: str, parent=None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        self.head = ClickFrame()
        self.head.setObjectName("toolHeader")
        self.head.setFixedHeight(32)
        h = QHBoxLayout(self.head)
        h.setContentsMargins(5, 0, 6, 0)
        h.setSpacing(10)
        glyph = StatusGlyph("done", 16)
        h.addWidget(glyph)
        self.lab = QLabel(summary_text)
        self.lab.setObjectName("toolTitle")
        h.addWidget(self.lab, 1)
        m = QLabel(meta)
        m.setObjectName("toolMeta")
        h.addWidget(m)
        self.chev = ChevronLabel(False, 14)
        h.addWidget(self.chev)
        self.head.clicked.connect(self.toggle)
        outer.addWidget(self.head)
        self.body = QWidget()
        self.body_lay = QVBoxLayout(self.body)
        self.body_lay.setContentsMargins(0, 0, 0, 0)
        self.body_lay.setSpacing(0)
        self.body.setVisible(False)
        outer.addWidget(self.body)
        self.expanded = False

    def toggle(self):
        self.expanded = not self.expanded
        self.body.setVisible(self.expanded)
        self.chev.set_expanded(self.expanded)



class FishSchoolWidget(QFrame):
    changed = Signal()
    memberCompleted = Signal(int)
    laneActivated = Signal(int)
    memberStopRequested = Signal(str)
    stopAllRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("fishPanel")
        self._list_cap = 430
        self._compact = False
        self._small_cap = 380
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.header = ClickFrame()
        self.header.setObjectName("fishHeader")
        self.header.setMinimumHeight(46)
        h = QHBoxLayout(self.header)
        h.setContentsMargins(14, 8, 12, 8)
        h.setSpacing(8)
        self.glyph = StatusGlyph("running", 17)
        h.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title_label = QLabel("子任务")
        self.title_label.setObjectName("fishTitle")
        h.addWidget(self.title_label, 0)
        self.summary = ElidedLabel("", "toolMeta")
        h.addWidget(self.summary, 1)
        self.stop_all_btn = QPushButton("全部停止")
        self.stop_all_btn.setObjectName("ghostAction")
        self.stop_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_all_btn.clicked.connect(self.stop_all)
        h.addWidget(self.stop_all_btn, 0)
        self.toggle_lab = QLabel("收起")
        self.toggle_lab.setObjectName("toolMeta")
        h.addWidget(self.toggle_lab, 0)
        self.chevron = ChevronLabel(True, 14)
        h.addWidget(self.chevron, 0)
        self.header.clicked.connect(self.toggle_body)
        outer.addWidget(self.header)

        self.body = QWidget()
        b = QVBoxLayout(self.body)
        b.setContentsMargins(8, 3, 8, 5)
        b.setSpacing(0)
        self.members_scroll = QScrollArea()
        self.members_scroll.setObjectName("fishMembersScroll")
        self.members_scroll.setWidgetResizable(True)
        self.members_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.members_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.members_scroll.viewport().setObjectName("fishMembersViewport")
        self.members_scroll.viewport().setAutoFillBackground(False)
        self.members_host = QWidget()
        self.members_host.setObjectName("fishMembersHost")
        self.members_lay = QVBoxLayout(self.members_host)
        self.members_lay.setContentsMargins(0, 0, 0, 0)
        self.members_lay.setSpacing(0)
        self.members_scroll.setWidget(self.members_host)
        b.addWidget(self.members_scroll)
        outer.addWidget(self.body)

        self.members: list[FishMemberRow] = []
        self._by_id: dict[str, FishMemberRow] = {}
        self.expanded = True

    def add_member(self, m: FishMemberRow):
        self.upsert_members([m])

    def set_members(self, rows: list[FishMemberRow]):
        for old in list(self.members):
            self.members_lay.removeWidget(old)
            old.hide()
            old.setParent(None)
            old.deleteLater()
        self.members = []
        self._by_id = {}
        for m in rows:
            m.setParent(self.members_host)
            self.members_lay.addWidget(m)
            m.stopRequested.connect(self.memberStopRequested.emit)
            self.members.append(m)
            self._by_id[m.member_id] = m
        self._mark_last_row()
        self.refresh()

    def upsert_rows(self, factory_rows: list[tuple[str, callable]]):
        wanted_ids = [mid for mid, _fn in factory_rows]
        wanted = set(wanted_ids)
        for mid, old in list(self._by_id.items()):
            if mid not in wanted:
                self.members_lay.removeWidget(old)
                old.hide()
                old.deleteLater()
                self._by_id.pop(mid, None)
        ordered = []
        for i, (mid, build_or_update) in enumerate(factory_rows):
            cur = self._by_id.get(mid)
            if cur is None:
                cur = build_or_update(None)
                cur.setParent(self.members_host)
                cur.stopRequested.connect(self.memberStopRequested.emit)
                self._by_id[mid] = cur
            else:
                build_or_update(cur)
            self.members_lay.insertWidget(i, cur)
            ordered.append(cur)
        self.members = ordered
        self._mark_last_row()
        self.refresh()

    def upsert_members(self, rows: list[FishMemberRow]):
        for old in list(self.members):
            if old.member_id not in {m.member_id for m in rows}:
                self.members_lay.removeWidget(old)
                old.hide()
                old.deleteLater()
        existing = {m.member_id: m for m in self.members}
        ordered = []
        for i, m in enumerate(rows):
            cur = existing.get(m.member_id)
            if cur is None:
                m.setParent(self.members_host)
                m.stopRequested.connect(self.memberStopRequested.emit)
                self._by_id[m.member_id] = m
                cur = m
            self.members_lay.insertWidget(i, cur)
            ordered.append(cur)
        self.members = ordered
        self._mark_last_row()
        self.refresh()

    def _on_member_completed(self, idx: int):
        return

    def focus_lane(self, idx: int):
        if 0 <= idx < len(self.members):
            self.members[idx].set_expanded(True)
            self.members_scroll.ensureWidgetVisible(self.members[idx])

    def set_compact(self, compact: bool):
        self._compact = bool(compact)
        self._small_cap = 278 if compact else 380
        self._list_cap = 235 if compact else 430
        self.refresh()

    def update_live_progress(self, animate: bool = True):
        for m in self.members:
            m.refresh()

    def on_change(self):
        self.refresh()

    def _mark_last_row(self):
        last_idx = len(self.members) - 1
        for i, m in enumerate(self.members):
            want = i == last_idx
            if m.property("lastInList") != want:
                m.setProperty("lastInList", want)
                m.style().unpolish(m)
                m.style().polish(m)

    def toggle_body(self):
        self.expanded = not self.expanded
        self.body.setVisible(self.expanded)
        self.chevron.set_expanded(self.expanded)
        self.toggle_lab.setText("收起" if self.expanded else "展开")
        self.refresh()

    def stop_all(self):
        self.stopAllRequested.emit()

    def stoppable_ids(self) -> list[str]:
        return [m.member_id for m in self.members if m.stoppable]

    def running_members(self) -> list[FishMemberRow]:
        return [m for m in self.members if m.state == "running"]

    def active_members(self) -> list[FishMemberRow]:
        return [m for m in self.members if m.state in ("running", "queued")]

    def _sync_scroll_height(self):
        n = len(self.members)
        if not n:
            self.members_scroll.setFixedHeight(0)
            return
        content_h = sum(max(40, m.sizeHint().height()) for m in self.members) + 8
        if n <= 5 and content_h <= self._small_cap:
            h = max(44, content_h)
            self.members_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        else:
            cap = self._small_cap if n <= 5 else self._list_cap
            h = min(cap, max(120, content_h))
            self.members_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.members_scroll.setFixedHeight(h)

    def refresh(self):
        n = len(self.members)
        self.setVisible(n > 0)
        has_role = any(m.member_name for m in self.members)
        self.title_label.setText("鱼群" if has_role else "子任务")
        running = sum(1 for m in self.members if m.state == "running")
        queued = sum(1 for m in self.members if m.state == "queued")
        done = sum(1 for m in self.members if m.state == "done" and m.backend_status in ("committed", "settled"))
        failed = sum(1 for m in self.members if m.backend_status in ("failed", "conflict", "refused"))
        stopped = sum(1 for m in self.members if m.backend_status == "cancelled")
        unreported = max(0, n - running - queued - done - failed - stopped)
        parts = [f"{n} 个"]
        if running:
            parts.append(f"{running} 在跑")
        if done:
            parts.append(f"{done} 完成")
        if queued:
            parts.append(f"{queued} 待开始")
        if failed:
            parts.append(f"{failed} 失败")
        if stopped:
            parts.append(f"{stopped} 已停")
        if unreported:
            parts.append(f"{unreported} 未回报")
        self.summary.setText(" · ".join(parts))
        self.header.setAccessibleName(f"{self.title_label.text()}，{'，'.join(parts)}")
        gstate = "running" if running else ("failed" if failed else ("queued" if queued or stopped else "done"))
        self.glyph.set_state(gstate)
        self.stop_all_btn.setVisible(running + queued > 0)
        for m in self.members:
            m.refresh()
        self._sync_scroll_height()


class StarterRow(ClickFrame):
    def __init__(self, icon_name: str, title: str, sub: str, parent=None):
        super().__init__(parent)
        self.setObjectName("starterRow")
        self.setMinimumHeight(50)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(12)
        ic = QLabel()
        ic.setPixmap(icon(icon_name, C["ink2"], 17).pixmap(17, 17))
        lay.addWidget(ic, 0, Qt.AlignmentFlag.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(2)
        tl = QLabel(title)
        tl.setObjectName("starterTitle")
        sl = QLabel(sub)
        sl.setObjectName("starterSub")
        col.addWidget(tl)
        col.addWidget(sl)
        lay.addLayout(col, 1)
        ar = QLabel()
        ar.setPixmap(icon("arrow-right", C["muted"], 15).pixmap(15, 15))
        lay.addWidget(ar)



class EmptyState(QWidget):
    starterTriggered = Signal(str)
    inspectChangesRequested = Signal()

    def __init__(self, workspace: str = "", parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(8, 12, 8, 12)
        self.lay.setSpacing(7)

        self.lay.addStretch(2)
        hero_row = QHBoxLayout()
        hero_row.setSpacing(18)
        portrait = WhaleAvatar("idle", 84, full_body=True)
        hero_row.addWidget(portrait, 0, Qt.AlignmentFlag.AlignVCenter)
        hv = QVBoxLayout()
        hv.setSpacing(5)
        meta_row = QHBoxLayout()
        meta_row.setSpacing(8)
        self.ws_lab = QLabel(Path(workspace).name if workspace else "工作区")
        self.ws_lab.setStyleSheet(f"font-family: Cascadia Mono, Consolas; font-size: 12px; color: {C['muted']}; background: transparent;")
        meta_row.addWidget(self.ws_lab)
        meta_row.addStretch(1)
        hv.addLayout(meta_row)
        self.title = QLabel("从一个目标开始。")
        self.title.setObjectName("emptyTitle")
        hv.addWidget(self.title)
        sub = QLabel("说明你想达成的结果即可。过程、证据和未确认项都会如实摆出来。")
        sub.setObjectName("emptySub")
        sub.setWordWrap(True)
        hv.addWidget(sub)
        hero_row.addLayout(hv, 1)
        self.lay.addLayout(hero_row)
        self.lay.addSpacing(4)

        ctx_bar = QHBoxLayout()
        ctx_bar.setContentsMargins(4, 0, 4, 0)
        ctx_bar.setSpacing(8)
        self.ready_glyph = StatusGlyph("queued", 13)
        ctx_bar.addWidget(self.ready_glyph)
        self.ready_lab = QLabel("正在连接执行引擎…")
        self.ready_lab.setStyleSheet(f"font-size: 12px; color: {C['muted']}; background: transparent;")
        ctx_bar.addWidget(self.ready_lab)
        self.sep1 = QLabel("·")
        self.sep1.setStyleSheet(f"color: {C['muted']}; background: transparent;")
        ctx_bar.addWidget(self.sep1)
        self.dirty_btn = QPushButton("检查未提交改动")
        self.dirty_btn.setObjectName("ghostAction")
        self.dirty_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dirty_btn.setToolTip("填入一条检查未提交改动风险的指令")
        self.dirty_btn.clicked.connect(self.inspectChangesRequested.emit)
        ctx_bar.addWidget(self.dirty_btn)
        ctx_bar.addStretch(1)
        self.lay.addLayout(ctx_bar)

        items = [
            ("terminal", "检查项目并修复失败测试", "先跑聚焦测试定位，再给出最小修改与验证", "fix-tests"),
            ("nodes", "并行评审这次改动", "按改动面拆分检查重点，完成后统一核对证据", "fish"),
            ("file-text", "整理一份验收报告", "汇总改动内容、测试结果和待确认事项", "delivery"),
        ]
        for ic, title, desc, key in items:
            row = StarterRow(ic, title, desc)
            row.clicked.connect(lambda k=key: self.starterTriggered.emit(k))
            self.lay.addWidget(row)

        self.lay.addSpacing(4)
        hint = QHBoxLayout()
        hint.setSpacing(7)
        for k, txt in (("/", "查看命令与补全"), ("Esc", "停止或关闭当前浮层")):
            kl = QLabel(k)
            kl.setObjectName("kbd")
            hint.addWidget(kl)
            hl = QLabel(txt)
            hl.setObjectName("mutedText")
            hint.addWidget(hl)
        hint.addSpacing(12)
        hint.addStretch(1)
        self.lay.addLayout(hint)
        self.lay.addStretch(3)

    def set_context_status(self, *, workspace: str, branch: str = "", ready: bool, status_text: str, dirty_count: int | None = None):
        name = Path(workspace).name if workspace else "工作区"
        self.ws_lab.setText(f"{name}  ·  {branch}" if branch else name)
        self.ready_lab.setText(str(status_text or ""))
        self.ready_glyph.set_state("done" if ready else "pending")
        self.dirty_btn.setVisible(ready and dirty_count is not None)
        self.sep1.setVisible(ready and dirty_count is not None)
        if dirty_count is not None:
            self.dirty_btn.setText(f"{dirty_count} 个未提交文件" if dirty_count > 0 else "工作区无未提交改动")


class PromptTextEdit(QTextEdit):
    submitShortcut = Signal()
    steerShortcut = Signal()
    IDLE_PLACEHOLDER = "输入任务或消息，键入 / 查看命令…"
    RUNNING_PLACEHOLDER = "任务运行中：Enter 排队 · Ctrl+Enter 插话 · /btw 旁路提问"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.palette_handler = None
        self.send_mode = "enter"
        self.setObjectName("promptEdit")
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(C["muted2"]))
        self.setPalette(pal)
        self.setAcceptRichText(False)
        self.setPlaceholderText(self.IDLE_PLACEHOLDER)
        self.setTabChangesFocus(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if ctrl and self.send_mode == "enter":
                self.steerShortcut.emit()
                return
            if self.palette_handler is not None and self.palette_handler(key):
                return
            if (self.send_mode == "ctrl_enter" and ctrl) or (self.send_mode == "enter" and not ctrl):
                self.submitShortcut.emit()
            else:
                super().keyPressEvent(event)
            return
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            if self.palette_handler is not None and self.palette_handler(key):
                return
            self._focus_chain_step(key == Qt.Key.Key_Tab)
            return
        if self.palette_handler is not None and self.palette_handler(key):
            return
        super().keyPressEvent(event)

    def _focus_chain_step(self, forward: bool = True) -> bool:
        from PySide6.QtWidgets import QApplication

        node = self
        for _ in range(64):
            node = node.nextInFocusChain() if forward else node.previousInFocusChain()
            if node is None or node is self:
                break
            if node is self or node.parentWidget() is self:
                continue
            if not node.isEnabled() or not node.isVisibleTo(self.window()):
                continue
            if not (node.focusPolicy() & Qt.FocusPolicy.TabFocus):
                continue
            node.setFocus(Qt.FocusReason.TabFocusReason)
            if QApplication.focusWidget() is not self:
                return True
        return False


class Composer(QFrame):
    sendClicked = Signal()
    steerClicked = Signal()
    stopClicked = Signal()
    modelClicked = Signal()
    commandClicked = Signal()
    attachmentAdded = Signal(str)
    attachmentNotice = Signal(str, bool)
    queueCancelRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("composer")
        self.setProperty("focused", False)
        self.running = False
        self.send_mode = "enter"
        self.attachment_paths: list[str] = []
        self.dialog_start_dir = str(Path.home())
        self.image_gate = None
        self.config = None
        self.palette_open = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 12, 9)
        outer.setSpacing(6)

        self.queue_banner = QFrame()
        self.queue_banner.setObjectName("queueBanner")
        qb = QHBoxLayout(self.queue_banner)
        qb.setContentsMargins(9, 4, 6, 4)
        qb.setSpacing(6)
        self.queue_label = QLabel()
        self.queue_label.setObjectName("queueBannerText")
        qb.addWidget(self.queue_label, 1)
        self.queue_cancel_btn = QPushButton("取消排队")
        self.queue_cancel_btn.setObjectName("ghostAction")
        self.queue_cancel_btn.clicked.connect(self.queueCancelRequested.emit)
        qb.addWidget(self.queue_cancel_btn)
        self.queue_banner.setVisible(False)
        outer.addWidget(self.queue_banner)

        self.attach_host = QWidget()
        self.attach_lay = QHBoxLayout(self.attach_host)
        self.attach_lay.setContentsMargins(0, 0, 0, 0)
        self.attach_lay.setSpacing(6)
        self.attach_lay.addStretch(1)
        self.attach_host.setVisible(False)
        outer.addWidget(self.attach_host)

        self.edit = PromptTextEdit()
        self.edit.setFixedHeight(30)
        self.edit.document().setDocumentMargin(0)
        self.edit.document().documentLayout().documentSizeChanged.connect(self.adjust_height)
        self.edit.textChanged.connect(self.on_text_changed)
        self.edit.focusInEvent = self._wrap_focus(self.edit.focusInEvent, True)
        self.edit.focusOutEvent = self._wrap_focus(self.edit.focusOutEvent, False)
        self.edit.submitShortcut.connect(self.sendClicked.emit)
        self.edit.steerShortcut.connect(self.steerClicked.emit)
        outer.addWidget(self.edit)

        self.notice_lab = QLabel()
        self.notice_lab.setObjectName("composerNotice")
        self.notice_lab.setWordWrap(True)
        self.notice_lab.hide()
        outer.addWidget(self.notice_lab)

        tools = QHBoxLayout()
        tools.setContentsMargins(0, 2, 0, 0)
        tools.setSpacing(4)

        attach_btn = QPushButton("附件")
        attach_btn.setObjectName("composerTool")
        attach_btn.setIcon(icon("paperclip", C["muted"], 14))
        attach_btn.setIconSize(QSize(14, 14))
        attach_btn.setToolTip("添加文件或图片附件")
        attach_btn.clicked.connect(self.pick_attachment)
        self.attach_btn = attach_btn
        tools.addWidget(attach_btn)

        self.cmd_btn = QPushButton("/")
        self.cmd_btn.setObjectName("commandSlashBtn")
        self.cmd_btn.setFixedSize(30, 29)
        self.cmd_btn.setAccessibleName("打开命令面板")
        self.cmd_btn.setToolTip("打开命令面板（输入 / 或按 Ctrl+/）")
        self.cmd_btn.clicked.connect(self.commandClicked.emit)
        tools.addWidget(self.cmd_btn)

        self.model_btn = MenuChevronButton("选择模型", None)
        self.model_btn.setObjectName("menuPill")
        self.model_btn.setProperty("composerModel", True)
        self.model_btn.setFixedHeight(29)
        self.model_btn.setToolTip("选择当前会话使用的模型")
        self.model_btn.clicked.connect(self.modelClicked.emit)
        tools.addWidget(self.model_btn)

        self.ctx_btn = WhaleContextButton()
        tools.addWidget(self.ctx_btn)
        tools.addStretch(1)

        self.hint_lab = QLabel("Enter 发送 · Shift+Enter 换行")
        self.hint_lab.setObjectName("composerHint")
        tools.addWidget(self.hint_lab)
        tools.addSpacing(8)

        self.send_btn = QPushButton()
        self.send_btn.setObjectName("sendBtn")
        self.send_btn.setProperty("empty", True)
        self.send_btn.setProperty("running", False)
        self.send_btn.setFixedSize(34, 34)
        self.send_btn.setIcon(icon("arrow-up", "#FFFFFF", 18))
        self.send_btn.setIconSize(QSize(18, 18))
        self.send_btn.setToolTip("发送 (Enter)")
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.clicked.connect(self._on_send_click)
        tools.addWidget(self.send_btn)
        outer.addLayout(tools)

    def _wrap_focus(self, orig, focused: bool):
        def handler(event):
            orig(event)
            self.setProperty("focused", focused)
            self.style().unpolish(self)
            self.style().polish(self)

        return handler

    def input_text(self) -> str:
        return self.edit.toPlainText()

    def on_text_changed(self):
        self.adjust_height()
        self.update_send_state()
        self.notice_lab.hide()

    def show_notice(self, text: str, warn: bool = False):
        self.notice_lab.setText(text)
        self.notice_lab.setProperty("level", "warn" if warn else "")
        self.notice_lab.style().unpolish(self.notice_lab)
        self.notice_lab.style().polish(self.notice_lab)
        self.notice_lab.setVisible(bool(text))

    def set_queue_count(self, count: int):
        self.queue_label.setText(f"{count} 条消息排队中，当前任务完成后自动发送" if count else "")
        self.queue_banner.setVisible(count > 0)

    def set_send_mode(self, mode: str):
        self.send_mode = mode
        self.edit.send_mode = mode
        self._sync_hint()
        self.update_send_state()

    def set_approval_hint(self, active: bool):
        self._approval_hint = bool(active)
        self._sync_hint()

    def _sync_hint(self):
        if getattr(self, "_approval_hint", False) and self.running:
            self.hint_lab.setText("Esc 拒绝")
        elif self.running:
            self.hint_lab.setText("Esc 停止")
        elif self.send_mode == "ctrl_enter":
            self.hint_lab.setText("Ctrl+Enter 发送 · Enter 换行")
        else:
            self.hint_lab.setText("Enter 发送 · Shift+Enter 换行")

    def adjust_height(self, *args):
        max_h = 210
        win = self.window()
        if win is not None:
            max_h = max(100, min(230, int(win.height() * 0.36)))
        doc_h = self.edit.document().documentLayout().documentSize().height()
        h = int(max(30, min(max_h, doc_h + 6)))
        self.edit.setFixedHeight(h)

    def update_send_state(self):
        key_name = "Ctrl+Enter" if self.send_mode == "ctrl_enter" else "Enter"
        if self.running:
            self.send_btn.setProperty("running", True)
            self.send_btn.setProperty("empty", False)
            self.send_btn.setEnabled(True)
            self.send_btn.setIcon(icon("stop", "#FFFFFF", 17))
            self.send_btn.setToolTip("停止当前执行 (Esc)")
        else:
            has_text = bool(self.edit.toPlainText().strip() or self.attachment_paths)
            self.send_btn.setProperty("running", False)
            self.send_btn.setProperty("empty", not has_text)
            self.send_btn.setEnabled(has_text)
            self.send_btn.setIcon(icon("arrow-up", "#FFFFFF" if has_text else C["muted"], 18))
            self.send_btn.setToolTip(f"发送 ({key_name})" if has_text else "输入内容或添加附件后可发送")
        self.send_btn.style().unpolish(self.send_btn)
        self.send_btn.style().polish(self.send_btn)

    def _on_send_click(self):
        if self.running:
            self.stopClicked.emit()
        else:
            self.sendClicked.emit()

    def set_running(self, value: bool):
        changed = bool(value) != self.running
        self.running = bool(value)
        if changed:
            self.edit.setPlaceholderText(self.edit.RUNNING_PLACEHOLDER if self.running else self.edit.IDLE_PLACEHOLDER)
            self._sync_hint()
        self.update_send_state()


    @property
    def attachments(self) -> list[str]:
        return list(self.attachment_paths)

    def _current_image_gate(self):
        gate = self.image_gate
        if gate is None and self.config is not None:
            from .. import harness_attachments as attach_mod
            gate = attach_mod.image_pick_gate_for(self.config)
            self.image_gate = gate
        return gate

    def add_attachment(self, path: str):
        from ...chat.attachments import attachment_is_image

        path = str(Path(str(path)).expanduser())
        gate = self._current_image_gate()
        if gate is not None and not gate.images_allowed and attachment_is_image(Path(path)):
            notice = gate.refusal_notice(1) or "这个模型声明了不能看图，图片没有加入附件"
            self.attachmentNotice.emit(notice, True)
            return
        if not path or path in self.attachment_paths:
            return
        self.attachment_paths.append(path)
        self._rebuild_attachments()
        self.attachmentAdded.emit(path)
        if gate is not None and attachment_is_image(Path(path)):
            accepted = gate.accepted_notice(1)
            if accepted:
                self.attachmentNotice.emit(accepted, False)

    def remove_attachment(self, name: str):
        if name in self.attachment_paths:
            self.attachment_paths.remove(name)
        else:
            matches = [p for p in self.attachment_paths if Path(p).name == name]
            for p in matches:
                self.attachment_paths.remove(p)
        self._rebuild_attachments()

    def clear_attachments(self):
        self.attachment_paths.clear()
        self._rebuild_attachments()

    def restore_attachments(self, paths):
        merged = list(self.attachment_paths)
        for path in paths or ():
            clean = str(path or "").strip()
            if clean and clean not in merged:
                merged.append(clean)
        self.attachment_paths = merged
        self._rebuild_attachments()

    def _rebuild_attachments(self):
        lay = self.attach_lay
        while lay.count() > 1:
            item = lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for path in self.attachment_paths:
            name = Path(path).name
            chip = QFrame()
            chip.setObjectName("attachChip")
            chip.setToolTip(path)
            h = QHBoxLayout(chip)
            h.setContentsMargins(8, 3, 4, 3)
            h.setSpacing(4)
            l = QLabel(name)
            l.setStyleSheet(f"font-size: 12px; color: {C['ink2']}; background: transparent;")
            h.addWidget(l)
            rm = icon_button("x", "移除附件", 20, 12, C["muted"])
            rm.clicked.connect(lambda checked=False, p=path: self.remove_attachment(p))
            h.addWidget(rm)
            lay.insertWidget(lay.count() - 1, chip)
        self.attach_host.setVisible(bool(self.attachment_paths))
        if hasattr(self, "send_btn"):
            self.update_send_state()


    def pick_attachment(self):
        from ...chat.attachments import dialog_filter

        gate = self._current_image_gate()
        base_filter = dialog_filter()
        picker_filter = gate.filter_for(base_filter) if gate is not None else base_filter
        files, _ = QFileDialog.getOpenFileNames(self, "选择附件", self.dialog_start_dir, picker_filter)
        if gate is not None and not gate.images_allowed and gate.picker_notice:
            self.attachmentNotice.emit(gate.picker_notice, True)
        for f in files:
            self.add_attachment(f)


class CommandItem(ClickFrame):
    def __init__(self, candidate, parent=None):
        super().__init__(parent)
        self.candidate = candidate
        spec = candidate.spec
        self.setObjectName("cmdItem")
        self.setProperty("active", False)
        self.setProperty("unavailable", bool(candidate.disabled))
        self.setAccessibleName(candidate.label)
        self.setAccessibleDescription(f"{candidate.title}：{candidate.disabled or candidate.summary}")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(11, 6, 11, 6)
        lay.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(9)
        name = QLabel(candidate.label)
        name.setStyleSheet(f"font-family: 'Cascadia Mono', Consolas, monospace; font-size: 12.5px; font-weight: 700; color: {C['accent_deep']};")
        top.addWidget(name, 0)
        title = QLabel(candidate.title)
        title.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {C['ink']}; background: transparent;")
        top.addWidget(title, 0)
        if spec.takes_argument:
            hint = QLabel(spec.argument_hint)
            hint.setStyleSheet(f"font-size: 12px; color: {C['muted']}; background: transparent;")
            top.addWidget(hint, 0)
        if candidate.alias:
            alias = QLabel(f"别名 {candidate.alias}")
            alias.setStyleSheet(f"font-size: 12px; color: {C['muted']}; background: transparent;")
            top.addWidget(alias, 0)
        top.addStretch(1)
        if spec.dangerous:
            danger = QLabel("需确认")
            danger.setStyleSheet(f"font-size: 12px; color: {C['warn_text']}; background: transparent;")
            top.addWidget(danger, 0)
        lay.addLayout(top)

        summary_text = candidate.disabled or candidate.summary
        summary = QLabel(summary_text)
        summary.setWordWrap(False)
        summary.setStyleSheet(f"font-size: 12px; color: {C['warn_text'] if candidate.disabled else C['muted']}; background: transparent;")
        lay.addWidget(summary)
        self.setToolTip(f"{candidate.label} · {candidate.title}\n{candidate.disabled or candidate.summary}")


class CommandPalette(QFrame):
    commandChosen = Signal(str)
    completionRequested = Signal(str)
    rejected = Signal(str)

    def __init__(self, parent=None, registry=None):
        super().__init__(parent)
        self.registry = registry or build_command_registry()
        self.state_provider = lambda: CommandState()
        self.setObjectName("commandPalette")
        self.setVisible(False)
        self.active_index = 0
        self.filtered = []
        self.total_matched = 0
        self._content_list_h = 60
        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 8, 9, 8)
        lay.setSpacing(4)
        head = QHBoxLayout()
        h1 = QLabel("命令")
        self.header_title = h1
        h1.setObjectName("traceGroupLabel")
        head.addWidget(h1)
        head.addStretch(1)
        h2 = QLabel("↑↓ 选择 · Tab 补全 · Enter 执行 · Esc 关闭")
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
        list_host.setAutoFillBackground(False)
        self.items_lay = QVBoxLayout(list_host)
        self.items_lay.setContentsMargins(0, 0, 0, 0)
        self.items_lay.setSpacing(2)
        self.scroll.setWidget(list_host)
        lay.addWidget(self.scroll)
        self.buttons: list[CommandItem] = []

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
        self.header_title.setText(f"命令 · 显示前 8 / 共 {self.total_matched} 条" if self.total_matched > 8 else "命令")
        while self.items_lay.count():
            item = self.items_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self.buttons.clear()
        for cand in self.filtered:
            row = CommandItem(cand)
            label = cand.label
            row.clicked.connect(lambda label=label: self._activate_by_label(label))
            self.items_lay.addWidget(row)
            self.buttons.append(row)
        if not self.filtered:
            empty = QLabel("没有匹配的命令；按 Esc 返回输入，或输入 /help 查看")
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
        self.choose(label)

    def refresh_active(self):
        for i, row in enumerate(self.buttons):
            row.setProperty("active", i == self.active_index)
            row.style().unpolish(row)
            row.style().polish(row)
        self._ensure_active_visible()

    def _ensure_active_visible(self):
        if 0 <= self.active_index < len(self.buttons):
            row = self.buttons[self.active_index]
            self.scroll.ensureWidgetVisible(row, 0, 8)

    def select_command(self, label: str):
        for i, cand in enumerate(self.filtered):
            if cand.label == label:
                self.active_index = i
                self.refresh_active()
                QTimer.singleShot(0, self._ensure_active_visible)
                return True
        return False

    def _candidate_for(self, cmd: str):
        for c in self.filtered:
            if c.label == cmd or c.spec.name == cmd.lstrip("/"):
                return c
        found = self.registry.suggest(cmd, limit=None)
        return found[0] if found else None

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
                self.rejected.emit(cand.disabled)
            else:
                self.hide()
                self.completionRequested.emit(cand.spec.completion_text)
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.filtered:
                self._activate_candidate(self.filtered[self.active_index])
            return True
        return False

    def _activate_candidate(self, cand):
        if cand.disabled:
            self.rejected.emit(cand.disabled)
            return
        self.hide()
        if cand.spec.argument_required:
            self.completionRequested.emit(cand.spec.completion_text)
        else:
            self.commandChosen.emit(cand.spec.completion_text)

    def choose(self, cmd: str):
        cand = self._candidate_for(cmd)
        if cand is None:
            self.rejected.emit(f"没有这个命令：{cmd}")
            return
        self._activate_candidate(cand)


class Toast(QFrame):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("toast")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 12, 7)
        self.lab = QLabel()
        self.lab.setObjectName("toastLabel")
        lay.addWidget(self.lab)
        self.hide()

        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.hide)

    def show_message(self, text: str, ms: int = 2400):
        self.lab.setText(text)
        self.adjustSize()
        p = self.parentWidget()
        if p is not None:
            self.move(max(12, (p.width() - self.width()) // 2), 10)
        self.raise_()
        self.show()
        self.timer.start(ms)
