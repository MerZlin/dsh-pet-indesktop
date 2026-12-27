# -*- coding: utf-8 -*-
"""模型供应商页的主从任务流组件（供应商列表 → 供应商详情 → 模型高级配置）。

本模块只负责呈现与焦点/键盘交互：连接文档草稿、CAS 串行写盘、探测绑定、凭据引用
与回滚全部仍由 `ai_settings.AiSettingsWindow` 单点持有。
"""

from __future__ import annotations

import weakref
from urllib.parse import urlparse

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from . import theme as prod_theme
from .settings_rows import axis_side, sync_height
from .settings_visual import column

RAIL_WIDTH = 196
SPLIT_GAP = 14

_PROTOCOL_LABELS = {
    "openai_chat": "OpenAI 兼容",
    "openai": "OpenAI 兼容",
    "openai_responses": "OpenAI Responses",
    "anthropic_messages": "Anthropic",
    "anthropic": "Anthropic",
    "gemini_generate_content": "Gemini",
    "gemini": "Gemini",
}

_HOST_LABELS = (
    ("api.deepseek.com", "DeepSeek"),
    ("api.openai.com", "OpenAI"),
    ("api.anthropic.com", "Anthropic"),
    ("generativelanguage.googleapis.com", "Gemini"),
)


def protocol_label(protocol) -> str:
    text = str(protocol or "").strip().lower()
    return _PROTOCOL_LABELS.get(text, str(protocol or "").strip() or "未指定接口")


def provider_short_name(connection) -> str:
    row = connection or {}
    label = str(row.get("label") or "").strip()
    if label:
        return label
    url = str(row.get("baseUrl") or "").strip()
    host = urlparse(url).netloc or url
    for domain, name in _HOST_LABELS:
        if domain in host:
            return name
    if host:
        return host
    return "未命名供应商"


def provider_meta_text(connection) -> str:
    row = connection or {}
    count = len(row.get("models") or [])
    return f"{protocol_label(row.get('protocol'))} · {count} 个模型"


def key_state_info(connection, *, pending_key: bool = False, credential_saved: bool | None = None) -> tuple[str, str]:
    row = connection or {}
    if pending_key:
        return "密钥待保存", "warn"
    if str(row.get("authMode") or "").strip().lower() == "none":
        return "无需密钥", "muted"
    saved = bool(row.get("credentialRef")) if credential_saved is None else bool(credential_saved)
    if saved:
        return "密钥已保存", "ok"
    return "未配置密钥", "warn"


class SafeElideLabel(QLabel):
    """单行省略标签：sizeHint 只由全文与字体决定（不随当前宽变，零布局正反馈），绘制时省略。"""

    def __init__(self, text: str = "", parent: QWidget | None = None,
                 mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight):
        super().__init__(parent)
        self._mode = mode
        self._full = ""
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setText(text)

    def text(self) -> str:
        return self._full

    def full_text(self) -> str:
        return self._full

    def setText(self, text) -> None:  # noqa: N802 - Qt API
        value = str(text or "")
        self._full = value
        # 原生文本保持空，避免 QLabel 按全文宽度生成 minimumSizeHint 顶宽布局；
        # text() 与绘制统一读 _full。
        super().setText("")
        self.setToolTip(value)
        self.setAccessibleName(value)
        h = self.fontMetrics().height() + 2
        self.setMinimumSize(0, h)
        self.updateGeometry()
        self.update()

    def sizeHint(self):  # noqa: N802 - Qt API
        from PySide6.QtCore import QSize
        fm = self.fontMetrics()
        return QSize(min(220, max(20, fm.horizontalAdvance(self._full))), fm.height() + 2)

    def minimumSizeHint(self):  # noqa: N802 - Qt API
        from PySide6.QtCore import QSize
        return QSize(0, self.fontMetrics().height() + 2)

    def paintEvent(self, event) -> None:
        from PySide6.QtGui import QPainter, QPalette
        from PySide6.QtCore import QRectF
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        fm = self.fontMetrics()
        shown = fm.elidedText(self._full, self._mode, max(4, self.width() - 2)) if self._full else ""
        p.setFont(self.font())
        color = self.palette().color(QPalette.ColorRole.WindowText)
        p.setPen(color)
        rect = QRectF(0, 0, self.width(), self.height())
        p.drawText(rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), shown)
        p.end()


class ProviderRow(QFrame):
    """左侧供应商列表的一行：选中/悬停/焦点/禁用均只换颜色，不改 1px 边框厚度。"""

    chosen = Signal(str)

    def __init__(self, rail: "ProviderRail", connection_id: str, parent: QWidget | None = None):
        super().__init__(parent or rail)
        self.rail = rail
        self.connection_id = str(connection_id)
        self.setObjectName("providerFlowRow")
        self.setProperty("selected", False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = column(self, spacing=3, margins=(10, 7, 10, 7))
        line1 = QHBoxLayout()
        line1.setContentsMargins(0, 0, 0, 0)
        line1.setSpacing(7)
        self.dot = QFrame(self)
        self.dot.setObjectName("providerStatusDot")
        self.dot.setProperty("tone", "muted")
        self.dot.setFixedSize(7, 7)
        self.dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        line1.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_lab = SafeElideLabel("", self, Qt.TextElideMode.ElideRight)
        self.title_lab.setObjectName("providerFlowTitle")
        self.title_lab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        line1.addWidget(self.title_lab, 1)

        self.active_badge = QLabel("在用", self)
        self.active_badge.setObjectName("providerActiveBadge")
        self.active_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.active_badge.hide()
        line1.addWidget(self.active_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(line1)

        self.meta_lab = SafeElideLabel("", self, Qt.TextElideMode.ElideRight)
        self.meta_lab.setObjectName("providerFlowMeta")
        self.meta_lab.setProperty("providerRole", "meta")
        lay.addWidget(self.meta_lab)

    def bind(self, connection: dict, *, is_default_conn: bool, pending_key: bool = False,
             credential_saved: bool | None = None) -> None:
        title = provider_short_name(connection)
        meta = provider_meta_text(connection)
        key_text, tone = key_state_info(
            connection, pending_key=pending_key, credential_saved=credential_saved)
        base_url = str((connection or {}).get("baseUrl") or "").strip()
        self.title_lab.setText(title)
        self.meta_lab.setText(f"{len((connection or {}).get('models') or [])} 个模型")
        self.active_badge.setVisible(bool(is_default_conn))
        self.active_badge.setAccessibleName("当前默认模型所在供应商")
        dot_tone = {"ok": "ok", "warn": "warn", "muted": "muted"}[tone]
        if self.dot.property("tone") != dot_tone:
            self.dot.setProperty("tone", dot_tone)
            self.dot.style().unpolish(self.dot)
            self.dot.style().polish(self.dot)
        self.dot.setToolTip(key_text)
        tip = "\n".join(part for part in (title, base_url, meta, key_text) if part)
        self.setToolTip(tip)
        self.setAccessibleName(title)
        self.setAccessibleDescription(f"{meta}。{key_text}")

    def set_selected(self, value: bool) -> None:
        value = bool(value)
        if bool(self.property("selected")) == value:
            return
        self.setProperty("selected", value)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.chosen.emit(self.connection_id)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.chosen.emit(self.connection_id)
            event.accept()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
            self.rail.move_row_focus(self, key)
            event.accept()
            return
        super().keyPressEvent(event)


class ProviderRail(QFrame):
    """左侧供应商列表：原地更新行控件以保留焦点，顶部固定「添加服务商」入口。"""

    chosen = Signal(str)

    def __init__(self, add_button, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("providerFlowRail")
        self.setFixedWidth(RAIL_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.rows: list[ProviderRow] = []
        self._by_id: dict[str, ProviderRow] = {}
        self._selected_id = ""

        lay = column(self, spacing=8, margins=(10, 12, 10, 10))
        head = QHBoxLayout()
        head.setContentsMargins(2, 0, 2, 0)
        head.setSpacing(6)
        self.title_lab = QLabel("供应商", self)
        self.title_lab.setObjectName("providerRailTitle")
        head.addWidget(self.title_lab, 0)
        self.count_lab = QLabel("", self)
        self.count_lab.setObjectName("providerRailCount")
        head.addWidget(self.count_lab, 0)
        head.addStretch(1)
        lay.addLayout(head)

        add_button.setParent(self)
        add_button.setMinimumHeight(32)
        add_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        lay.addWidget(add_button, 0)

        self.empty_lab = QLabel("还没有供应商，点上方「添加服务商」接入第一家", self)
        self.empty_lab.setObjectName("providerRailEmpty")
        self.empty_lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lab.setWordWrap(True)
        self.empty_lab.hide()
        lay.addWidget(self.empty_lab, 0)

        self.rows_host = QWidget(self)
        self.rows_host.setObjectName("providerRailRowsHost")
        self.rows_lay = column(self.rows_host, spacing=4, margins=(0, 0, 0, 0))
        self.rows_lay.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        lay.addWidget(self.rows_host, 0)

    def sync_rows(self, connections: list[dict], *, selected_id: str, default_conn_id: str,
                  pending_key_conn: str = "") -> None:
        self._selected_id = str(selected_id or "")
        wanted_ids = [str(row.get("connectionId") or "") for row in connections if row.get("connectionId")]
        wanted = set(wanted_ids)
        for cid, row in list(self._by_id.items()):
            if cid not in wanted:
                self.rows_lay.removeWidget(row)
                row.hide()
                row.setParent(None)
                row.deleteLater()
                self._by_id.pop(cid, None)

        self.count_lab.setText(f"{len(wanted_ids)} 家" if wanted_ids else "")
        self.empty_lab.setVisible(not wanted_ids)
        ordered: list[ProviderRow] = []
        for index, conn in enumerate(connections):
            cid = str(conn.get("connectionId") or "")
            if not cid:
                continue
            row = self._by_id.get(cid)
            if row is None:
                row = ProviderRow(self, cid, self.rows_host)
                row.chosen.connect(self.chosen.emit)
                self._by_id[cid] = row
            pending = cid == pending_key_conn
            row.bind(conn, is_default_conn=(cid == default_conn_id and bool(cid)),
                     pending_key=pending)
            row.set_selected(cid == self._selected_id)
            self.rows_lay.insertWidget(index, row)
            ordered.append(row)
        self.rows = ordered
        self.rows_host.setVisible(bool(self.rows))
        sync_height(self)

    def select_only(self, connection_id: str) -> None:
        self._selected_id = str(connection_id or "")
        for row in self.rows:
            row.set_selected(row.connection_id == self._selected_id)

    @staticmethod
    def _ensure_visible(widget: QWidget) -> None:
        node = widget.parentWidget()
        while node is not None:
            if isinstance(node, QScrollArea):
                node.ensureWidgetVisible(widget, 4, 12)
                return
            node = node.parentWidget()

    def focus_connection(self, connection_id: str) -> None:
        row = self._by_id.get(str(connection_id or ""))
        if row is not None:
            row.setFocus(Qt.FocusReason.OtherFocusReason)
            self._ensure_visible(row)

    def move_row_focus(self, current: ProviderRow, key: int) -> None:
        if not self.rows:
            return
        try:
            index = self.rows.index(current)
        except ValueError:
            index = 0
        if key == Qt.Key.Key_Up:
            target = max(0, index - 1)
        elif key == Qt.Key.Key_Down:
            target = min(len(self.rows) - 1, index + 1)
        elif key == Qt.Key.Key_Home:
            target = 0
        else:
            target = len(self.rows) - 1
        target_row = self.rows[target]
        target_row.setFocus(Qt.FocusReason.TabFocusReason)
        self._ensure_visible(target_row)
        if target_row.connection_id != self._selected_id:
            self.chosen.emit(target_row.connection_id)


class ModelFlowTab(QWidget):
    """模型页签容器：实现无参 `refresh_theme()`，由 `theme.refresh_theme_widgets` 统一热更。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._flow_config = None

    def refresh_theme(self) -> None:
        self.setStyleSheet(model_flow_stylesheet(self._flow_config))


class ModelFlowPage(QWidget):
    """模型主从工作区页面：单层布局，自身即内容列（避免多层嵌套缓存与边距偏移）。"""

    def __init__(self, groups=(), footer=None, parent=None):
        super().__init__(parent)
        self.setObjectName("settings-page")
        self.column_widget = self
        self.groups = tuple(groups)
        self.column = column(self, spacing=prod_theme.SETTINGS_GROUP_GAP, margins=(0, 0, 0, 0))
        self.column.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._resize_listeners: list = []

    def add_resize_listener(self, listener) -> None:
        if listener not in self._resize_listeners:
            self._resize_listeners.append(listener)

    def remove_resize_listener(self, listener) -> None:
        if listener in self._resize_listeners:
            self._resize_listeners.remove(listener)

    def _sync_axis(self) -> None:
        side = axis_side(self.width())
        self.column.setContentsMargins(side, 0, side, 0)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._sync_axis()
        for listener in list(self._resize_listeners):
            listener()

class AxisPinnedBar(QWidget):
    """钉在滚动区外的详情栏：与 `PinnedFooterBar` 同一份轴边距算术。"""

    def __init__(self, content: QWidget, page, parent: QWidget | None = None,
                 *, bottom_pad: int = 0, rule: bool = False):
        super().__init__(parent)
        self._page = page
        self._bottom_pad = bottom_pad
        self.setObjectName("axisPinnedBar")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        lay = column(self, spacing=6 if rule else 0, margins=(0, 0, 0, 0))
        self.rule = None
        if rule:
            self.rule = QFrame(self)
            self.rule.setObjectName("settings-pinned-rule")
            self.rule.setFixedHeight(1)
            lay.addWidget(self.rule)
        self.content = content
        lay.addWidget(content)
        add_listener = getattr(page, "add_resize_listener", None)
        if callable(add_listener):
            # 弱引用转发 + destroyed 断开：避免 page._resize_listeners 强持 bound method 形成
            # model_page ↔ AxisPinnedBar 跨分支循环引用与延迟析构。
            bar_ref = weakref.ref(self)

            def _forward_axis(ref=bar_ref):
                bar = ref()
                if bar is not None:
                    bar._apply_axis()

            self._axis_forwarder = _forward_axis
            add_listener(_forward_axis)

            def _detach_listener(*_args, pg=page, cb=_forward_axis):
                remove = getattr(pg, "remove_resize_listener", None)
                if callable(remove):
                    try:
                        remove(cb)
                    except (RuntimeError, ValueError):
                        pass

            self.destroyed.connect(_detach_listener)
        self._apply_axis()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._apply_axis()

    def _apply_axis(self) -> None:
        layout = self.layout()
        if layout is None:
            return
        page_width = self._page.width()
        side = axis_side(page_width)
        spare = max(0, self.width() - page_width)
        layout.setContentsMargins(side, 0, side + spare, self._bottom_pad)


MODEL_FLOW_QSS = """
QWidget#axisPinnedBar, QWidget#providerDetailPinnedHeader { background: __SURFACE_PAGE__; border: none; }
QWidget#ai-settings-tab-models {
    background: __SURFACE_PAGE__;
}
QFrame#providerFlowRail {
    background: __SURFACE_HOVER__;
    border: 1px solid __LINE__;
    border-radius: 10px;
}
QLabel#providerRailTitle {
    font-size: 13px;
    font-weight: 600;
    color: __INK__;
    background: transparent;
}
QLabel#providerRailCount, QLabel#providerRailEmpty {
    font-size: 13px;
    color: __INK_3__;
    background: transparent;
}
QWidget#providerRailRowsHost {
    background: transparent;
    border: none;
}

QFrame#providerFlowRow {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
}
QFrame#providerFlowRow:hover {
    background: __SURFACE_PAGE__;
}
QFrame#providerFlowRow[selected="true"] {
    background: __PRIMARY_SOFT__;
    border: 1px solid __LINE__;
}
QFrame#providerFlowRow[selected="true"]:hover {
    background: __PRIMARY_SOFT__;
}
QFrame#providerFlowRow:focus {
    border: 1px solid __PRIMARY__;
}
QFrame#providerFlowRow QLabel {
    background: transparent;
    border: none;
}
QLabel#providerFlowTitle {
    font-size: 13px;
    font-weight: 500;
    color: __INK__;
}
QFrame#providerFlowRow[selected="true"] QLabel#providerFlowTitle {
    font-weight: 600;
    color: __PRIMARY__;
}
QLabel#providerFlowMeta {
    font-size: 13px;
    font-weight: 400;
    color: __INK_3__;
}
QFrame#providerStatusDot {
    border: none;
    border-radius: 3px;
    background: __LINE_STRONG__;
}
QFrame#providerStatusDot[tone="ok"] {
    background: __SUCCESS__;
}
QFrame#providerStatusDot[tone="warn"] {
    background: __WARN__;
}
QLabel#providerActiveBadge {
    background: __FIELD__;
    color: __PRIMARY__;
    border: 1px solid __LINE__;
    border-radius: 8px;
    padding: 0px 5px;
    font-size: 13px;
    font-weight: 500;
    min-height: 20px;
    max-height: 20px;
}

QWidget#providerDetailHeader {
    background: transparent;
    border: none;
}
QLabel#providerDetailTitle {
    font-size: 16px;
    font-weight: 600;
    color: __INK__;
    background: transparent;
}
QLabel#providerProtocolBadge {
    background: __SURFACE_HOVER__;
    color: __INK_2__;
    border: 1px solid __LINE__;
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 13px;
}
QLabel#providerKeyBadge {
    border-radius: 9px;
    padding: 1px 8px;
    font-size: 13px;
    font-weight: 500;
}
QLabel#providerKeyBadge[tone="ok"] {
    background: __SUCCESS_SOFT__;
    color: __SUCCESS__;
}
QLabel#providerKeyBadge[tone="warn"] {
    background: __WARN_BG__;
    color: __WARN_TEXT__;
}
QLabel#providerKeyBadge[tone="muted"] {
    background: __SURFACE_HOVER__;
    color: __INK_3__;
}
QLabel#providerBaseUrlLabel {
    font-size: 13px;
    color: __INK_3__;
}

QPushButton#ai-settings-test {
    background: __PRIMARY__;
    color: __FIELD__;
    border: 1px solid __PRIMARY__;
    border-radius: __RADIUS_FIELD__px;
    min-height: 30px;
    max-height: 30px;
    padding: 0px 13px;
    font-size: 13px;
    font-weight: 500;
}
QPushButton#ai-settings-test:hover {
    background: __PRIMARY_DEEP__;
    border-color: __PRIMARY_DEEP__;
}
QPushButton#ai-settings-test:pressed {
    background: __NAVY_HOVER__;
}
QWidget#ai-settings-tab-models QPushButton#ai-settings-test:focus,
QWidget#ai-settings-tab-models QPushButton#ai-settings-save-key:focus {
    background: __PRIMARY_DEEP__;
    color: __FIELD__;
    border: 1px solid __FIELD__;
}
QPushButton#ai-settings-test:disabled {
    background: __DISABLED_FILL__;
    border-color: __LINE__;
    color: __INK_3__;
}
QPushButton#ai-settings-add-connection {
    background: __FIELD__;
    color: __INK__;
    border: 1px solid __LINE_STRONG__;
    border-radius: __RADIUS_FIELD__px;
    font-size: 13px;
    font-weight: 500;
}
QPushButton#ai-settings-add-connection:hover {
    border-color: __PRIMARY__;
    color: __PRIMARY__;
    background: __PRIMARY_SOFT__;
}
QPushButton#ai-settings-add-connection:pressed {
    background: __PRESSED__;
}
QPushButton#ai-settings-add-connection:focus {
    border: 1px solid __PRIMARY__;
}

QWidget#modelFeedbackStrip {
    background: transparent;
    border: none;
}
QWidget#modelFeedbackStrip QLabel#ai-settings-status {
    font-size: 13px;
    font-weight: 400;
    color: __INK_MUTED__;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 4px 6px;
}
QWidget#modelFeedbackStrip QLabel#ai-settings-status[tone="ok"] {
    color: __SUCCESS__;
    background: transparent;
    border-color: transparent;
}
QWidget#modelFeedbackStrip QLabel#ai-settings-status[tone="warn"] {
    color: __WARN_TEXT__;
    background: __SURFACE_HOVER__;
    border: 1px solid __LINE__;
    padding: 4px 8px;
}
QWidget#modelFeedbackStrip QLabel#ai-settings-status[tone="fail"],
QWidget#modelFeedbackStrip QLabel#ai-settings-status[tone="error"] {
    color: __FAIL_TEXT__;
    background: __SURFACE_HOVER__;
    border: 1px solid __BORDER_STRONG__;
    padding: 4px 8px;
}
QWidget#modelFeedbackStrip QPushButton {
    min-height: 28px;
    max-height: 28px;
    padding: 0px 10px;
    font-size: 13px;
}

QWidget#ai-settings-tab-models QFrame#ai-settings-current-model {
    background: transparent;
    border: none;
    border-bottom: 1px solid __LINE__;
}
QWidget#ai-settings-tab-models QLabel#ai-settings-current-caption {
    font-size: 13px;
    color: __INK_3__;
}
QWidget#ai-settings-tab-models QLabel#ai-settings-current-name {
    font-size: 15px;
    font-weight: 600;
    color: __INK__;
}
QWidget#ai-settings-tab-models QLabel#ai-settings-current-connection {
    font-size: 13px;
    color: __INK_3__;
}
QWidget#ai-settings-tab-models QPushButton#ai-settings-switch-model {
    min-height: 28px;
    max-height: 28px;
    font-size: 13px;
    padding: 0px 10px;
}

QLabel#providerModelsCount {
    font-size: 13px;
    color: __INK_3__;
    background: transparent;
}
QLabel#ai-settings-max-output-note {
    font-size: 13px;
    color: __INK_3__;
    background: transparent;
}
QWidget#ai-settings-tab-models QLabel#ai-settings-facts-target {
    font-size: 13px;
    font-weight: 500;
    color: __INK_2__;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"] {
    background: __FIELD__;
    border: 1px solid __LINE_STRONG__;
    border-radius: 7px;
    color: __INK_2__;
    font-size: 13px;
    font-weight: 400;
    min-height: 30px;
    padding: 0px 6px;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"]:hover {
    background: __SURFACE_HOVER__;
    border-color: __PRIMARY__;
    color: __INK__;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"]:pressed {
    background: __PRESSED__;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"]:checked {
    background: __PRIMARY_SOFT__;
    border: 1px solid __PRIMARY__;
    color: __PRIMARY_DEEP__;
    font-weight: 600;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"]:checked:hover {
    background: __PRIMARY_SOFT__;
    border-color: __PRIMARY_DEEP__;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"]:focus {
    border: 1px solid __PRIMARY__;
}
QWidget#ai-settings-tab-models QPushButton[effortDecl="true"]:disabled {
    background: __SURFACE_HOVER__;
    border-color: __LINE__;
    color: __INK_3__;
}
"""


def model_flow_stylesheet(config=None) -> str:
    return prod_theme.apply_tokens(MODEL_FLOW_QSS, prod_theme.stylesheet_values(config))
