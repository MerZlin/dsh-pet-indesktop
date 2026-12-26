# -*- coding: utf-8 -*-
"""输入栏上方的活动坞：待办、子任务与后台服务共用的一座运行账簿。

这些控件描述"现在正在发生什么"，不是助手说过的话，因此不进消息历史。
空坞自动收起；任一槽位显示时它才出现。各槽位仍由自己的模块维护状态。

**视觉语言（2026-12-21 工作骨架）**：透明平面加上下分隔线，条目按真实状态排列；
只有展开的明细落在次一级软底表面（`ActivitySection`）。标题、计数、停止与滚动预算
沿用既有控件，不把活动重新包成企业后台卡片。上沿小光点只在状态变化时亮起，随后静止。

三件公共零件住在这里（三个槽位都要用，放一处才不会各画各的）：

* :class:`StatusGlyph` —— 统一的状态图形（圆环 / 中心点 / 对勾 / 叉），QPainter 自绘。
  **不用 ▸/▾/✓/● 这类字符**：offscreen 字体里它们会落成豆腐块（`QFontMetrics.inFont`
  还会骗你说有），而且字符基线在中文行里对不齐。
* :class:`ActivityHeader` —— 卡内的标题行：状态图形 + 标题 + 右侧元信息 + 自绘展开标记，
  整行可点。
* :class:`ActivitySection` —— 卡内展开后的次级软底表面（与外圈同心：圆角 = 卡圆角 − 8）。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QSize, Qt
from PySide6.QtGui import QFont, QPainter, QPolygonF
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QVBoxLayout,
)

from . import motion, theme
from .chrome import theme_tokens, token_colour, widget_config
from .impression import SCHOOL, THINKING, TOOL, ImpressionField
from .status_glyph import (
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_STOPPED,
    STATE_WORDS,
    StatusGlyph,
    state_word,
)

#: 活动坞 objectName（面板、决策坞与用例按它找这一格）。
ACTIVITY_DOCK_OBJECT = "assistant-activity-dock"

#: 被决策面挤窄时的上下内距（px）。高度不足时先收活动明细的留白，把高度让给
#: 决策卡的对象 / 范围 / 动作；卡片自己的滚动区仍然可滚、可聚焦。
COMPACT_PAD_Y = 0

#: 让坞重新结算可见性的四个事件。只认 `Show`/`Hide` 是不够的：Qt 只在控件**真的映射**
#: 时才发这两个，父级自己还藏着的时候子控件收到的是 `ShowToParent`/`HideToParent`
#: （实测：坞为空格藏着 → `PlanTodoView.apply()` 把那一格 `setVisible(True)` → 过滤
#: 器只看到 `ShowToParent`，坞再也不出现，待办明明在屏外）。待办从空到有、账本早于
#: 窗口存在，这两条真实路径都走这一支。
_VISIBILITY_EVENTS = frozenset({
    QEvent.Type.Show, QEvent.Type.Hide,
    QEvent.Type.ShowToParent, QEvent.Type.HideToParent,
})


def paint_caret(painter: QPainter, cx: float, cy: float, expanded: bool, colour,
                size: float = 4.0) -> None:
    """画折叠标记（实心小三角）。所有「标题行 / 可展开行」共用这一份形状与方向。

    不用 `▸`/`▾` 字符：offscreen 字体里它们会落成豆腐块，中文行里基线也对不齐。
    调用方只给中心点与状态，颜色由自己的主题令牌决定。
    """
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(colour)
    if expanded:
        points = ((cx - size, cy - size / 2), (cx + size, cy - size / 2),
                  (cx, cy + size / 2))
    else:
        points = ((cx - size / 2, cy - size), (cx - size / 2, cy + size),
                  (cx + size / 2, cy))
    painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
    painter.restore()


class _CurrentText(QLabel):
    """标题行里"当前项 / 当前动作"那一格：单行左省略，不抢标题与计数。

    为什么自己画：`QLabel` 折行会撑高固定 24px 的标题行，不折行又会把整行挤宽；
    这里按实际宽度画省略号，完整原文留在 tooltip / 无障碍描述里。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-activity-head-current")
        self.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.Normal))
        self.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideRight, max(0, rect.width()))
        with QPainter(self) as painter:
            painter.setPen(token_colour("INK_2", theme_tokens(widget_config(self))))
            painter.drawText(
                rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


class DisclosureButton(QPushButton):
    """活动标题与明细按钮共用行尾标记的留位、位置和主题色。"""

    CARET_SLOT = theme.SPACE_16

    def paint_trailing_caret(self, painter: QPainter, expanded: bool) -> None:
        paint_caret(painter, self.width() - self.CARET_SLOT / 2.0 - 1.0,
                    self.height() / 2.0, expanded,
                    token_colour("INK_3", theme_tokens(widget_config(self))))


class ActivityHeader(DisclosureButton):
    """卡内的标题行：状态图形 + 标题 + 右侧元信息 + 自绘展开标记，整行可点。

    标题 14/500、元信息 12/400；展开标记用 QPainter 画三角（不写 ▸/▾——见模块
    docstring）。行高与其它动作行同一个真值（`theme.ACTION_ROW_HEIGHT`），由 Python 侧
    `setFixedHeight` 落下去，QSS 里一条高度声明都没有。
    """

    TITLE_OBJECT = "assistant-activity-head-title"
    META_OBJECT = "assistant-activity-head-meta"

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-activity-head")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFixedHeight(theme.ACTION_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._expanded = False
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, self.CARET_SLOT, 0)
        line.setSpacing(8)
        self.glyph = StatusGlyph(STATE_PENDING, self)
        self.title_label = QLabel(title, self)
        self.title_label.setObjectName(self.TITLE_OBJECT)
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.Medium))
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.current_label = _CurrentText(self)
        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName(self.META_OBJECT)
        self.meta_label.setFont(theme.sans_font(theme.AUX_PX))
        self.meta_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.meta_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        # 当前项 / 当前动作吃掉中间余宽：折叠时保留"谁在做什么"，标题与计数各守一端。
        line.addWidget(self.current_label, 1, Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(self.meta_label, 0, Qt.AlignmentFlag.AlignVCenter)
        # 按钮自己不再画一遍字：文字全由两枚 label 画（与 `InlineDisclosure` 同一做法）。
        self.setText("")

    # ---- 读 / 写 --------------------------------------------------------
    def title_text(self) -> str:
        return self.title_label.text()

    def meta_text(self) -> str:
        return self.meta_label.text()

    def current_text(self) -> str:
        """标题行中间那一格（当前项 / 当前动作）；空串 = 没有可留的当前项。"""
        return self.current_label.text()

    def set_current(self, text: str) -> None:
        """折叠时保留当前项与当前动作；完整原文放 tooltip，格子里单行省略。"""
        text = " ".join(str(text or "").split())
        if text == self.current_label.text():
            return
        self.current_label.setText(text)
        self.current_label.setToolTip(text)

    def set_title(self, text: str) -> None:
        """换标题那一段（`子任务` → `鱼群`：有角色的那批 child 用鱼群这个词）。"""
        text = str(text or "")
        if text != self.title_label.text():
            self.title_label.setText(text)

    def set_meta(self, text: str) -> None:
        self.meta_label.setText(str(text or ""))

    def glyph_state(self) -> str:
        return self.glyph.state()

    def set_glyph(self, state) -> None:
        self.glyph.set_state(state)

    def expanded(self) -> bool:
        return self._expanded

    def caret_direction(self) -> str:
        """展开标记的方向（用例读它，不读字符）。"""
        return "down" if self._expanded else "right"

    def set_expanded(self, expanded) -> None:
        expanded = bool(expanded)
        if expanded == self._expanded:
            return
        self._expanded = expanded
        self.update()

    # ---- 画 -------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        self.paint_trailing_caret(painter, self._expanded)


class ActivitySection(QFrame):
    """Expanded evidence on a quiet secondary surface, inset from the activity row."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-activity-section")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(theme.ACTIVITY_SECTION_PAD, theme.ACTIVITY_SECTION_PAD,
                                     theme.ACTIVITY_SECTION_PAD, theme.ACTIVITY_SECTION_PAD)
        self.body.setSpacing(6)
        self.hide()


class ActivityDock(QFrame):
    """按名称承载可显隐的运行控件，并随直接子控件的显隐自动收口。"""

    def __init__(self, parent=None, *, clock=None) -> None:
        super().__init__(parent)
        self.setObjectName(ACTIVITY_DOCK_OBJECT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._slots: dict[str, QFrame] = {}
        self._compressed = False
        self._fitting_padding = False
        self._budget_provider = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y,
                                  theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y)
        layout.setSpacing(theme.ACTIVITY_GAP)
        self.ribbon = ImpressionField(self, clock=clock, variant="ribbon")
        self.ribbon.lower()
        self.hide()

    def thought_activity(self) -> str:
        subtasks = self._slots.get("subtasks")
        if subtasks is not None and not subtasks.isHidden():
            header = getattr(subtasks, "header", None)
            title = header.title_text() if header is not None else ""
            return SCHOOL if title == "鱼群" else TOOL
        for name in ("todo", "background"):
            widget = self._slots.get(name)
            if widget is not None and not widget.isHidden():
                return TOOL
        return THINKING

    def set_widget(self, key: str, widget: QFrame) -> None:
        """挂载或替换一个槽位；控件的生命周期仍归调用方。

        替换时旧控件立刻**摘离**坞（隐藏并脱离父级），否则它虽然不在布局里，仍是坞的
        可见子控件，切会话/换批次时会叠在新内容上。调用方仍可继续删除或复用旧控件。
        """
        name = str(key)
        previous = self._slots.get(name)
        if previous is widget:
            self._sync_visible()
            return
        if previous is not None:
            self.remove_widget(name)
        self._slots[name] = widget
        if widget.parentWidget() is not self:
            widget.setParent(self)
        widget.installEventFilter(self)
        self.layout().addWidget(widget)
        self._sync_visible()

    def remove_widget(self, key: str) -> None:
        """摘掉槽位但不销毁控件；旧控件立刻隐藏并脱离坞，不在屏上留残影。"""
        widget = self._slots.pop(str(key), None)
        if widget is None:
            return
        widget.removeEventFilter(self)
        self.layout().removeWidget(widget)
        widget.hide()
        if widget.parentWidget() is self:
            widget.setParent(None)
        self._sync_visible()

    def set_budget_provider(self, provider) -> None:
        """装一个"这一坞这一帧最多占多高"的读数（面板按对话页与输入区实时几何算）。"""
        self._budget_provider = provider
        self.refresh_slot_budgets()

    def refresh_slot_budgets(self) -> None:
        """窗口/输入区换高后重算各槽位的可用高度（只通知支持预算的槽位）。"""
        for widget in tuple(self._slots.values()):
            refresh = getattr(widget, "refresh_budget", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception:  # noqa: BLE001 - 个别槽位刷新失败不许打断整坞
                    continue

    def slot_height_budget(self, key: str) -> int:
        """某个槽位这一帧最多能占多高（像素；0 = 没有预算或无法测量）。

        减去坞内边距与其他可见槽位的高度，槽位自己再扣掉标题/底栏等固定部分，剩下
        的才是可展开列表能用的高度——大窗展开用满，小窗仍由槽内滚动承担。
        """
        provider = self._budget_provider
        if provider is None:
            return 0
        try:
            budget = max(0, int(provider()))
        except Exception:  # noqa: BLE001 - 读不出来就按无预算
            return 0
        if budget <= 0:
            return 0
        layout = self.layout()
        if layout is None:
            return budget
        margins = layout.contentsMargins()
        gap = int(layout.spacing())
        others = [
            widget for name, widget in self._slots.items()
            if name != str(key) and widget is not None and not widget.isHidden()
        ]
        used = margins.top() + margins.bottom() + gap * len(others)
        for widget in others:
            used += max(0, int(widget.sizeHint().height()))
        return max(0, budget - used)

    def clear(self) -> None:
        """摘掉所有槽位（换会话/关页）：每块旧控件都隐藏并脱离坞，坞自己收起。"""
        for name in tuple(self._slots):
            self.remove_widget(name)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        """始终报正常内距下的自然高度，压缩态不缩回 preferred，布局才有机会恢复。"""
        base = super().sizeHint()
        layout = self.layout()
        if layout is None:
            return base
        margins = layout.contentsMargins()
        height = base.height() - margins.top() - margins.bottom() + 2 * theme.ACTIVITY_PAD_Y
        return QSize(base.width(), max(0, height))

    def natural_height(self) -> int:
        """正常内距下这一坞想要的自然高度（可见槽位 + 正常上下内距）。"""
        return self.sizeHint().height()

    def compact_minimum_height(self) -> int:
        """压缩内距后仍能放下可见槽位的最小高度。"""
        return self.minimumSizeHint().height()

    def compressed(self) -> bool:
        return self._compressed

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        base = super().minimumSizeHint()
        layout = self.layout()
        if layout is None:
            return base
        margins = layout.contentsMargins()
        height = base.height() - margins.top() - margins.bottom() + 2 * COMPACT_PAD_Y
        return QSize(base.width(), max(0, height))

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.ribbon.setGeometry(16, 3, min(72, max(0, self.width() - 32)), 6)
        self.ribbon.lower()
        self._fit_padding()

    def _fit_padding(self) -> None:
        """高度不够时先把上下内距收掉，槽位内部滚动区继续承担明细。"""
        if self._fitting_padding or self.isHidden() or self.height() <= 0:
            return
        self._fitting_padding = True
        try:
            compact = self.height() < self.natural_height()
            self._compressed = compact
            pad = COMPACT_PAD_Y if compact else theme.ACTIVITY_PAD_Y
            layout = self.layout()
            margins = layout.contentsMargins()
            if margins.top() == pad and margins.bottom() == pad:
                return
            layout.setContentsMargins(margins.left(), pad, margins.right(), pad)
            layout.invalidate()
            self.updateGeometry()
        finally:
            self._fitting_padding = False

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() in _VISIBILITY_EVENTS:
            self._sync_visible()
        return False

    def _sync_visible(self) -> None:
        """只要还有一格看得见，坞就在；一格都不剩（或全收）时连空壳一起收掉。"""
        was_hidden = self.isHidden()
        visible = False
        for name, widget in tuple(self._slots.items()):
            try:
                shown = not widget.isHidden()
            except RuntimeError:          # 控件已经被销毁：这一格跟着作废
                self._slots.pop(name, None)
                continue
            visible = visible or shown
        self.setVisible(visible)
        if visible and was_hidden:
            motion.fade_in(self)


__all__ = [
    "ACTIVITY_DOCK_OBJECT",
    "paint_caret",
    "ActivityDock",
    "COMPACT_PAD_Y",
    "ActivityHeader",
    "ActivitySection",
    "STATE_DONE",
    "STATE_FAILED",
    "STATE_PENDING",
    "STATE_RUNNING",
    "STATE_STOPPED",
    "STATE_WORDS",
    "StatusGlyph",
    "state_word",
]
