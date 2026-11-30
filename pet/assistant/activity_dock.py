# -*- coding: utf-8 -*-
"""输入栏上方的活动坞：待办、子任务与后台服务共用的一张运行卡。

这些控件描述"现在正在发生什么"，不是助手说过的话，因此不进消息历史。
空坞自动收起；任一槽位显示时它才出现。各槽位仍由自己的模块维护状态。

**视觉语言（2026-11-21 重做，Kimi Code 实截图口径）**：坞是一张**明确的圆角表面**
（`FIELD` 白面 + 1px 发丝边 + `theme.RADIUS_ACTIVITY`），内距 16/12；卡内每一块都是
"标题行 + 内容"，标题 14/500、元信息 12，正文 14；展开的明细落在次一级**软底**表面
（`ActivitySection`）。没有阴影、没有任何动画。

三件公共零件住在这里（三个槽位都要用，放一处才不会各画各的）：

* :class:`StatusGlyph` —— 统一的状态图形（圆环 / 中心点 / 对勾 / 叉），QPainter 自绘。
  **不用 ▸/▾/✓/● 这类字符**：offscreen 字体里它们会落成豆腐块（`QFontMetrics.inFont`
  还会骗你说有），而且字符基线在中文行里对不齐。
* :class:`ActivityHeader` —— 卡内的标题行：状态图形 + 标题 + 右侧元信息 + 自绘展开标记，
  整行可点。
* :class:`ActivitySection` —— 卡内展开后的次级软底表面（与外圈同心：圆角 = 卡圆角 − 8）。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPolygonF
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

from . import theme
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

#: 让坞重新结算可见性的四个事件。只认 `Show`/`Hide` 是不够的：Qt 只在控件**真的映射**
#: 时才发这两个，父级自己还藏着的时候子控件收到的是 `ShowToParent`/`HideToParent`
#: （实测：坞为空格藏着 → `PlanTodoView.apply()` 把那一格 `setVisible(True)` → 过滤
#: 器只看到 `ShowToParent`，坞再也不出现，待办明明在屏外）。待办从空到有、账本早于
#: 窗口存在，这两条真实路径都走这一支。
_VISIBILITY_EVENTS = frozenset({
    QEvent.Type.Show, QEvent.Type.Hide,
    QEvent.Type.ShowToParent, QEvent.Type.HideToParent,
})


class ActivityHeader(QPushButton):
    """卡内的标题行：状态图形 + 标题 + 右侧元信息 + 自绘展开标记，整行可点。

    标题 14/500、元信息 12/400；展开标记用 QPainter 画三角（不写 ▸/▾——见模块
    docstring）。行高与其它动作行同一个真值（`theme.ACTION_ROW_HEIGHT`），由 Python 侧
    `setFixedHeight` 落下去，QSS 里一条高度声明都没有。
    """

    TITLE_OBJECT = "assistant-activity-head-title"
    META_OBJECT = "assistant-activity-head-meta"
    #: 右侧留给展开标记的宽度（三角画在这一段里，不压住元信息）
    CARET_SLOT = 16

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
        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName(self.META_OBJECT)
        self.meta_label.setFont(theme.sans_font(theme.AUX_PX))
        self.meta_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.meta_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        line.addStretch(1)
        line.addWidget(self.meta_label, 0, Qt.AlignmentFlag.AlignVCenter)
        # 按钮自己不再画一遍字：文字全由两枚 label 画（与 `InlineDisclosure` 同一做法）。
        self.setText("")

    # ---- 读 / 写 --------------------------------------------------------
    def title_text(self) -> str:
        return self.title_label.text()

    def meta_text(self) -> str:
        return self.meta_label.text()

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
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.INK_3))
        size = 4.0
        cx = self.width() - self.CARET_SLOT / 2.0 - 1.0
        cy = self.height() / 2.0
        if self._expanded:
            points = ((cx - size, cy - size / 2), (cx + size, cy - size / 2),
                      (cx, cy + size / 2))
        else:
            points = ((cx - size / 2, cy - size), (cx - size / 2, cy + size),
                      (cx + size / 2, cy))
        painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))


class ActivitySection(QFrame):
    """卡内展开后的**次级软底**表面：明细/日志/操作住在这里，与外圈同心。

    圆角取 `theme.RADIUS_SECTION`（= 卡圆角 − 8，落在已钉的 12 档上），内距 12；没有
    阴影。它不是第二张卡：底色只是比卡面低一档（`SINK`），把"这是这一块的明细"说清楚。
    """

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

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-activity-dock")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._slots: dict[str, QFrame] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y,
                                  theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y)
        layout.setSpacing(theme.ACTIVITY_GAP)
        self.hide()

    def set_widget(self, key: str, widget: QFrame) -> None:
        """挂载或替换一个槽位；控件的生命周期仍归调用方。"""
        name = str(key)
        previous = self._slots.get(name)
        if previous is widget:
            self._sync_visible()
            return
        if previous is not None:
            self.remove_widget(name)
        self._slots[name] = widget
        widget.installEventFilter(self)
        self.layout().addWidget(widget)
        self._sync_visible()

    def remove_widget(self, key: str) -> None:
        """摘掉槽位但不销毁控件；调用方可继续释放或复用它。"""
        widget = self._slots.pop(str(key), None)
        if widget is None:
            return
        widget.removeEventFilter(self)
        self.layout().removeWidget(widget)
        self._sync_visible()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() in _VISIBILITY_EVENTS:
            self._sync_visible()
        return False

    def _sync_visible(self) -> None:
        """只要还有一格看得见，坞就在；一格都不剩（或全收）时连空壳一起收掉。"""
        visible = False
        for name, widget in tuple(self._slots.items()):
            try:
                shown = not widget.isHidden()
            except RuntimeError:          # 控件已经被销毁：这一格跟着作废
                self._slots.pop(name, None)
                continue
            visible = visible or shown
        self.setVisible(visible)


__all__ = [
    "ActivityDock",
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
