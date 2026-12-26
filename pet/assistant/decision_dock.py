# -*- coding: utf-8 -*-
"""「等你决定」的唯一底部宿主 + 决策面骨架（2026-11-21 第四批）。

## 为什么有这一层

审批卡（Harness）、提问卡（`question.request`）、旧 `ask_user` 的问题卡、写文件确认条，
这四样说的是同一件事：**现在需要你回一句话**。改前它们散在两处——审批在输入框上方，
其余三个冒充消息插进正文消息流（还会把欢迎面顶掉、把滚动位置拽走）。

这一层只做两件事：

1. :class:`DecisionDock` —— 输入框上方的**唯一宿主**。四个槽位按
   :data:`SLOT_ORDER` 固定顺序排；一张卡被摘掉**不许**影响别的槽位（改前审批收口会
   `container.hide()`，把同一个容器里的其它待答卡一起藏掉）。没有待决定的事时整格零高度。
   **一次只展开一张 live 卡**（2026-11-21 收尾批）：其余 live 槽位折成一条
   `SWITCHER_OBJECT` 行（「还有 N 项待处理 · 点这里切到「…」」）；已收口的证据卡不计数、
   不抢展开位（只剩证据卡时照旧全部显示）。折叠只改**显示**：`keys_with_content()` 仍是
   "在场"语义（挂着就算，跨不跨折叠一样），不 unmount、不应答、不关票据、工具线程照旧阻塞。
2. :class:`DecisionCard` + :func:`action_button` —— 决策面的统一骨架：

```
┌──────────────────────────────────────────────┐
│ 需要授权 / 需要回答 / 需要确认                  │ ← 小类目 12/500
│ 一句问句（16/500，可折行）                      │
│ 预览 / 一句提示                                │ ← 12–13
│                        [次动作] [主动作]       │ ← 右端；安全侧在左
└──────────────────────────────────────────────┘
```

卡是 `FIELD` 面 + 1px `LINE` + `theme.RADIUS_ACTIVITY`(20) + 16/12 内距，没有阴影、没有
动画。

## 窄窗：有界内部滚动（2026-11-21 复核）

三张卡同时在、窗口又矮时（860×580 实测），宿主曾经把三张卡一起压到 114px（它们最小要
172/123/141），审批卡的摘要块直接压在按钮上。现在卡片**永远按自然高度排**，超过可用
高度时只滚这一块：预算由 `decision_budget(page_height, composer_height)` 按面板**当前**
几何算出（不是认某一档窗口），消息区至少留 `MIN_MESSAGE_AREA`；空坞仍然是零高度，
放得下就没有滚动条。动作按钮 28px、8px 圆角（既有字段阶梯），主作用实心主色、次要作用描边、
危险作用用失败色描边——**但焦点与 Enter 的落点仍由各面自己决定**（安全侧），
"主在右"不等于"回车就执行"。

## 兼容

`AssistantPanel._approval_panel_container` / `_approval_panel_layout` 仍然存在，
分别指向 `holder("approval")` 与它的布局：审批那条既有应答路径一个字都不用改，
它只是搬进了宿主的第一格。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .status_glyph import STATE_PENDING, StatusGlyph

#: 宿主的 objectName（QSS 认它；测试也按它找控件）。
DOCK_OBJECT = "assistant-decision-dock"
#: 决策卡的 objectName。
CARD_OBJECT = "assistant-decision-card"
KICKER_OBJECT = "assistant-decision-kicker"
QUESTION_OBJECT = "assistant-decision-question"
HINT_OBJECT = "assistant-decision-hint"
ACTIONS_OBJECT = "assistant-decision-actions"
ACTION_OBJECT = "assistant-decision-action"

#: 槽位的固定顺序（多个待决定同时存在时，屏幕上从上到下就是这个次序）。
#: 审批在最上：它是"授权"这一类，通常也是用户最先要处理的；写确认最贴近输入框。
SLOT_ORDER = ("approval", "harness-question", "ask", "write-confirm")

#: 决策卡内动作按钮的高度（卡内按钮 28/32 这一档，与设置页控件同尺）。
ACTION_HEIGHT = 28

#: 小类目那一行的**图形格**宽度。四张决策卡的图形不是同一种：审批卡是 16px 盾徽
#: （`replace_glyph`），另外三张是 14px 状态图形（`status_glyph.StatusGlyph.SIZE`）。
#: 让布局按各自的宽度排，类目词就各错一位——1440 实测「需要授权」485、「需要回答」
#: 483/483、写确认 482：同一排卡片的卡头读起来是四条各自缩进的字。这一格定宽之后谁来
#: 站都占同一列。状态图形在自己的格子里居中画（paint 取 `min(width, height)`），多出来
#: 的 2px 只是留白，图形本身不会变大。
HEAD_GLYPH_PX = 16

#: 输入区上方**最少**留给消息区的高度（一行标题 + 两条消息）。决策区超过预算就内部滚动：
#: 压卡会把摘要块和按钮叠在一起，顶窗口则改掉用户自己调好的尺寸。
MIN_MESSAGE_AREA = 160

#: Qt 的 `QWIDGETSIZE_MAX`（PySide6 没导出这个常量）：`setMaximumHeight` 用它表示"不封顶"。
_UNBOUNDED_HEIGHT = 16777215

#: 滚动区的 objectName（用例按它找滚动条与视口）。
SCROLL_OBJECT = f"{DOCK_OBJECT}-scroll"
CONTENT_OBJECT = f"{DOCK_OBJECT}-content"
#: 紧凑切换行（还有几项待处理 / 点一下切到下一项）。
SWITCHER_OBJECT = f"{DOCK_OBJECT}-switcher"


def card_is_live(card) -> bool:
    """这张卡**还在等人**吗（鸭子类型：四类卡各自的谓词，谁都不用改）。

    判据顺序就是"最具体的先说"：写确认 `is_open()`、提问 `can_answer`、审批与旧 ask
    `is_resolved()`；一个都认不出时按"还在等"办（宁可多显示一项，也不许把一张还在等
    回答的卡藏起来）。
    """
    opened = getattr(card, "is_open", None)
    if callable(opened):
        try:
            return bool(opened())
        except Exception:  # noqa: BLE001 - 读不出来就按"还在等"办
            return True
    can_answer = getattr(card, "can_answer", None)
    if isinstance(can_answer, bool):
        return can_answer
    resolved = getattr(card, "is_resolved", None)
    if callable(resolved):
        try:
            return not bool(resolved())
        except Exception:  # noqa: BLE001
            return True
    return True


DECISION_MIN_HEIGHT = 48
DECISION_COMPACT_HEIGHT = 96


def decision_budget(page_height: int, composer_height: int) -> int:
    """这一帧决策区最多能占多高（纯函数：不建面板也能验，随窗口高度单调）。

    `page_height` 是对话页的高度（窗口减去页头与外框之后真正可用的那一块），
    `composer_height` 是输入区的高度。两者都按**当前**几何读，不写死某一档窗口。
    """
    return max(0, int(page_height or 0) - int(composer_height or 0) - MIN_MESSAGE_AREA)

#: 让宿主重新结算可见性的四个事件（与活动坞同一条理由：父级自己藏着时 Qt 只发
#: `ShowToParent`/`HideToParent`，栈里只听 `Show`/`Hide` 会漏掉"卡出现了"）。
_VISIBILITY_EVENTS = frozenset({
    QEvent.Type.Show, QEvent.Type.Hide,
    QEvent.Type.ShowToParent, QEvent.Type.HideToParent,
    QEvent.Type.ChildAdded, QEvent.Type.ChildRemoved,
})


def action_button(text: str, *, primary: bool = False, danger: bool = False,
                  parent=None) -> QPushButton:
    """决策卡里的动作按钮：28px、8px 圆角、令牌取色；`primary` 实心主色。

    三个状态各有一份：`[primary="true"]` 实心、`[danger="true"]` 危险描边、其余描边。
    焦点与 disabled 的样式住在 QSS（`#assistant-decision-action:focus/:disabled`），
    焦点**不是**唯一的下划线。
    """
    button = QPushButton(str(text), parent)
    button.setObjectName(ACTION_OBJECT)
    # 样式按**动态属性**匹配（`QPushButton[decisionAction="true"]`）：调用方保留自己的
    # objectName（`#harness-question-option` 这些旧名字有测试与外部读者），视觉仍是一套。
    button.setProperty("decisionAction", True)
    button.setProperty("primary", bool(primary))
    button.setProperty("danger", bool(danger))
    button.setFixedHeight(ACTION_HEIGHT)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    # 默认按钮永远不是动作按钮："回车就执行"是这张卡最不该有的行为。
    button.setAutoDefault(False)
    button.setDefault(False)
    return button


#: 切换行的高度（一行轻文字，不是 28px 的动作按钮）。
SWITCHER_HEIGHT = 24


class SwitcherRow(QPushButton):
    """「还有 N 项待处理 · 点这里切到「…」」那一行：**一行轻文字**，不是另一张框卡。

    改前它由 `action_button("")` 造出来，于是继承了 `[decisionAction="true"]` 那套
    "28px + 1px 描边 + FIELD 底"——屏上读作"卡外还有一圈框"（ops5.5 复核 P0①）。
    切换只是改**显示**，不是动作，所以它自己的长相是一行 12px 灰字 + 一枚自绘折角：
    24px 高、无底色、无描边（QSS `#assistant-decision-dock-switcher`），焦点那一圈由
    QSS 的 `:focus` 给，键盘走查仍然看得见。
    """

    def __init__(self, parent=None) -> None:
        super().__init__("", parent)
        self.setObjectName(SWITCHER_OBJECT)
        self.setFixedHeight(SWITCHER_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        from .chrome import Chevron           # 局部导入：`chrome` 反过来不认这一层

        self.chevron = Chevron(10, self, color=theme.INK_3, angle=0, stem=False)
        self.chevron.setObjectName(f"{SWITCHER_OBJECT}-chevron")

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        chevron = self.chevron
        chevron.move(max(0, self.width() - chevron.width() - 6),
                     max(0, (self.height() - chevron.height()) // 2))

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(super().sizeHint().width(), SWITCHER_HEIGHT)


class DecisionCard(QFrame):
    """决策面的统一骨架：小类目 → 问句 → 预览/提示 → 右端动作区。

    子类/调用方只往里塞内容（`add_body`）、加动作（`add_action`）与改字
    （`set_kicker` / `set_question` / `set_hint`）；骨架本身不再有第二种写法。
    """

    live_changed = Signal()

    def __init__(self, parent=None, *, kicker: str = "", question: str = "",
                 glyph_state: str | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(CARD_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y,
                                  theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y)
        layout.setSpacing(8)
        # 小类目那一行：可选的状态图形 + 类目词（"需要授权" / "需要回答" / "需要确认"）
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.glyph = StatusGlyph(glyph_state or STATE_PENDING, self)
        # 图形格定宽（见 `HEAD_GLYPH_PX`）：卡头那一列由骨架保证，不由各卡的图形宽度决定。
        self.glyph.setFixedWidth(HEAD_GLYPH_PX)
        self.glyph.setVisible(glyph_state is not None)
        head.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        self._head = head
        self.kicker_label = QLabel(str(kicker), self)
        self.kicker_label.setObjectName(KICKER_OBJECT)
        self.kicker_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.Medium))
        self.kicker_label.setTextFormat(Qt.TextFormat.PlainText)
        self.kicker_label.setVisible(bool(kicker))
        head.addWidget(self.kicker_label, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        layout.addLayout(head)

        self.question_label = QLabel(str(question), self)
        self.question_label.setObjectName(QUESTION_OBJECT)
        self.question_label.setFont(theme.sans_font(16, QFont.Weight.Medium))
        self.question_label.setTextFormat(Qt.TextFormat.PlainText)
        self.question_label.setWordWrap(True)
        self.question_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.question_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.question_label.setVisible(bool(question))
        layout.addWidget(self.question_label)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(6)
        layout.addLayout(self.body)

        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName(HINT_OBJECT)
        self.hint_label.setFont(theme.sans_font(theme.AUX_PX))
        self.hint_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hint_label.setWordWrap(True)
        self.hint_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.hint_label.setVisible(False)
        layout.addWidget(self.hint_label)

        self.actions = QHBoxLayout()
        self.actions.setContentsMargins(0, 0, 0, 0)
        self.actions.setSpacing(8)
        self.actions.addStretch(1)
        layout.addLayout(self.actions)
        self._buttons: list[QPushButton] = []
        self._compact = False
        self._compact_spacing: tuple[int, int] | None = None

    def set_compact(self, compact: bool) -> None:
        """决策区放不下自然高度时收紧卡内纵向行距（不缩字、不压控件）。

        ``ActivityDock`` 的既有先例：窄窗先收留白，把高度让给必须同时看见的内容。
        紧凑档收起主布局与正文布局的行距，同时减少上下留白；恢复时还原。
        """
        compact = bool(compact)
        if self._compact == compact:
            return
        layout = self.layout()
        if compact:
            self._compact_spacing = (
                layout.spacing() if layout is not None else theme.ACTIVITY_GAP,
                self.body.spacing(),
            )
            if layout is not None:
                layout.setSpacing(0)
            self.body.setSpacing(0)
        else:
            spacing, body_spacing = self._compact_spacing or (
                theme.ACTIVITY_GAP, self.body.spacing())
            if layout is not None:
                layout.setSpacing(spacing)
            self.body.setSpacing(body_spacing)
        self._compact = compact
        if layout is not None:
            pad = theme.SPACE_8 if compact else theme.ACTIVITY_PAD_Y
            layout.setContentsMargins(theme.ACTIVITY_PAD_X, pad, theme.ACTIVITY_PAD_X, pad)
            layout.invalidate()
        self.body.invalidate()
        self.updateGeometry()

    @staticmethod
    def _gap_count(layout) -> int:
        if layout is None:
            return 0
        visible = sum(
            1 for index in range(layout.count())
            if layout.itemAt(index) is not None and not layout.itemAt(index).isEmpty())
        return max(0, visible - 1)

    def compact_saving(self) -> int:
        """紧凑档相对正常档省下的纵向高度（用于空间恢复时决定解压）。"""
        if not self._compact or self._compact_spacing is None:
            return 0
        spacing, body_spacing = self._compact_spacing
        margins = self.layout().contentsMargins()
        return (2 * theme.ACTIVITY_PAD_Y - margins.top() - margins.bottom()
                + max(0, int(spacing)) * self._gap_count(self.layout())
                + max(0, int(body_spacing)) * self._gap_count(self.body))

    # ---- 读 -------------------------------------------------------------
    def kicker_text(self) -> str:
        return self.kicker_label.text()

    def question_text(self) -> str:
        return self.question_label.text()

    def action_buttons(self) -> tuple[QPushButton, ...]:
        return tuple(self._buttons)

    # ---- 写 -------------------------------------------------------------
    def set_kicker(self, text: str) -> None:
        text = str(text or "")
        self.kicker_label.setText(text)
        self.kicker_label.setVisible(bool(text))

    def set_question(self, text: str) -> None:
        text = str(text or "")
        self.question_label.setText(text)
        self.question_label.setVisible(bool(text))

    def set_glyph(self, state) -> None:
        self.glyph.set_state(state)
        self.glyph.setVisible(state is not None)

    def replace_glyph(self, widget) -> None:
        """把小类目那一行的**图形格**换成调用方自己的图形（审批卡的盾徽）。

        只换图形、不换那一格的位置与间距（8px）：类目词的左缘因此与其余三张卡逐像素
        同列。那一格是**定宽**的（`HEAD_GLYPH_PX`）：换进来的图形必须放得下这个宽度
        （今天的盾徽是 16px），否则会被裁——这是"卡头同一条竖线"的代价，写在契约里，
        而不是让每张卡按自己图形的宽度各缩进一位。被换下来的 `StatusGlyph` 仍然在册
        （`set_glyph` 照样能用），只是藏起来了。
        """
        widget.setFixedWidth(HEAD_GLYPH_PX)
        self.glyph.hide()
        self._head.insertWidget(0, widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_hint(self, text: str) -> None:
        text = str(text or "")
        self.hint_label.setText(text)
        self.hint_label.setVisible(bool(text))

    def hint_text(self) -> str:
        return self.hint_label.text()

    def add_body(self, widget) -> None:
        self.body.addWidget(widget)

    def add_body_layout(self, layout) -> None:
        self.body.addLayout(layout)

    def add_action(self, button: QPushButton) -> QPushButton:
        """把一枚动作加到动作区**右端**（调用顺序 = 从左到右，安全侧先加）。"""
        self.actions.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        self._buttons.append(button)
        return button


def _slot_label(key: str) -> str:
    """槽位 → 人话（切换行只写"切到哪一类"，不复述卡片内容）。

    四张卡的小类目都长成「需要 X」：切换行说的是"下一件事要你做什么"，
    「写文件确认」「等你回答」这类把一件事的名字当类目词的写法，读起来像名词而不是
    待办。词表只在 `_SLOT_LABELS` 一处，卡面小类目走它自己那一个常量。
    """
    return _SLOT_LABELS.get(key, "需要处理")


_SLOT_LABELS = {
    "approval": "需要授权",
    "harness-question": "需要回答",
    "ask": "需要回答",
    "write-confirm": "需要确认",
}


class DecisionDock(QWidget):
    """输入框上方的唯一「等你决定」宿主：四个槽位 + 零高度收起。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName(DOCK_OBJECT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # 卡片住在滚动区里：内容按自然高度排，视口比它矮就让滚动条出现，**不压卡**。
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName(SCROLL_OBJECT)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._scroll.verticalScrollBar().installEventFilter(self)
        self._content = QWidget(self._scroll)
        self._content.setObjectName(CONTENT_OBJECT)
        content_layout = QVBoxLayout(self._content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(theme.ACTIVITY_GAP)
        # 这一条是"不压卡"的机器保证：内容控件的最小高度 = 它布局的最小高度，滚动区
        # 于是只能给滚动条，不能把卡片挤矮。
        content_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._scroll.setWidget(self._content)
        layout.addWidget(self._scroll)
        #: 负数表示尚未给出预算；非负数是实际高度上限，包括空间耗尽的 0。
        self._budget = -1
        self._budget_provider = None
        self._refitting = False
        self._reveal_target = None
        self._folding = False
        self._cards_compact = False
        self._pending_focus = None
        #: 用户自己切过去的那一项（空串 = 跟着优先序走）。纯本地显示状态。
        self._expanded = ""
        self._selected = None
        self._shown = None
        # 紧凑切换行：还有几项待处理 + 点一下切到下一项（一行轻文字，见 `SwitcherRow`）。
        self._switcher = SwitcherRow(self._content)
        self._switcher.clicked.connect(self._on_switcher_clicked)
        self._switcher.hide()
        content_layout.addWidget(self._switcher)
        self._holders: dict[str, tuple[QWidget, QVBoxLayout]] = {}
        for key in SLOT_ORDER:
            holder = QWidget(self._content)
            holder.setObjectName(f"{DOCK_OBJECT}-{key}")
            holder_layout = QVBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 0, 0)
            holder_layout.setSpacing(theme.ACTIVITY_GAP)
            holder.hide()
            holder.installEventFilter(self)
            content_layout.addWidget(holder)
            self._holders[key] = (holder, holder_layout)
        # 过滤器**最后**装：装早了，下面几个 holder 的 `ChildAdded` 会在 `_holders` 还没填满
        # 时进来，`_has_visible_card` 抛 KeyError 被 Qt 吞成"构造返回 NULL"。
        self._content.installEventFilter(self)
        if parent is not None:
            parent.installEventFilter(self)
        self.hide()
        self.setFixedHeight(0)
        self._scroll.setFixedHeight(0)

    # ---- 槽位 -----------------------------------------------------------
    def holder(self, key: str) -> QWidget:
        """某个槽位的容器控件（卡片的父级；审批的兼容容器就是它）。"""
        return self._holder(key)[0]

    def layout_for(self, key: str) -> QVBoxLayout:
        return self._holder(key)[1]

    def scroll_area(self) -> QScrollArea:
        """卡片的滚动区（用例读滚动条与视口几何；产品代码不直接动它）。"""
        return self._scroll

    def set_budget_provider(self, provider) -> None:
        """装一个"这一帧预算多少"的读数（面板按对话页与输入区的**实时**几何算）。

        为什么是读数而不是快照：坞的内容可以在两次窗口尺寸变化之间变（挂一张卡、展开
        预览），而那时窗口尺寸没变、`resizeEvent` 不会再来一次。每次要把自己排高之前
        现读一次，就不会拿着上一次的旧预算做决定。
        """
        self._budget_provider = provider
        self._refit_height()

    def refresh_height(self) -> None:
        """外部几何变了（窗口/输入区换高）时调一次：按当前预算重排自己的高度。"""
        self._refit_height()

    def reveal_after_layout(self, widget) -> None:
        """在这次 refit 完成后把一个展开控件的上缘对齐到视口上缘。"""
        self._reveal_target = widget
        self._refit_height()
        self._schedule_refit()

    def _schedule_refit(self) -> None:
        """下一拍再排一次高：刚挂上的卡这一刻还没走完 polish，`sizeHint` 可能还是 0。"""
        QTimer.singleShot(0, self, self._refit_height)

    def _set_cards_compact(self, compact: bool) -> None:
        for key in SLOT_ORDER:
            for card in self.cards(key):
                setter = getattr(card, "set_compact", None)
                if callable(setter):
                    setter(compact)

    def _compact_saving(self) -> int:
        total = 0
        for key in SLOT_ORDER:
            for card in self.cards(key):
                if card.isHidden():
                    continue
                getter = getattr(card, "compact_saving", None)
                if callable(getter):
                    total += max(0, int(getter()))
        return total

    def _content_height(self) -> int:
        if self.is_empty():
            return 0
        layout = self._content.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
        return max(0, self._content.sizeHint().height())

    def _budget_now(self) -> int:
        if self._budget_provider is not None:
            try:
                budget = max(0, int(self._budget_provider()))
                parent = self.parentWidget()
                if budget and parent is not None and parent.objectName() == "assistant-bottom":
                    # 面板提供的预算已扣除 composer 与正文最小高度。其余底栏项目、间距与
                    # 内边距按布局实扣；活动坞只保底「压掉明细后的最小高度」，先把高度让给
                    # 决策卡，卡片仍放不下时由坞内滚动承担。
                    from .activity_dock import ACTIVITY_DOCK_OBJECT

                    layout = parent.layout()
                    composer = parent.findChild(QWidget, "assistant-composer")
                    if composer is None or layout.indexOf(self) < 0:
                        return budget
                    activity = parent.findChild(QWidget, ACTIVITY_DOCK_OBJECT)
                    fixed = (layout.sizeHint().height()
                             - layout.itemAt(layout.indexOf(self)).sizeHint().height()
                             - layout.itemAt(layout.indexOf(composer)).sizeHint().height())
                    activity_index = layout.indexOf(activity) if activity is not None else -1
                    if activity_index >= 0:
                        fixed -= layout.itemAt(activity_index).sizeHint().height()
                    available = max(0, budget - max(0, fixed))
                    if (activity is None or activity_index < 0 or activity.isHidden()
                            or not hasattr(activity, "natural_height")):
                        return available
                    natural = (max(0, self._content.sizeHint().height())
                               if not self.is_empty() else 0)
                    activity_natural = max(0, int(activity.natural_height()))
                    if activity_natural + natural <= available:
                        reserve = activity_natural
                    else:
                        reserve = min(activity_natural,
                                      max(0, int(activity.compact_minimum_height())),
                                      theme.ACTION_ROW_HEIGHT)
                    return max(0, available - reserve)
                return budget
            except Exception:            # noqa: BLE001 - 读不出来就按"不封顶"办
                return -1
        return self._budget

    def set_available_height(self, pixels: int) -> None:
        """决策区这一帧最多占多高（面板按实际可用高度算；`<= 0` = 不封顶）。

        只封**滚动区**的上界：卡片自己的尺寸由内容和布局决定，所以这一条不会压卡——超出
        的部分变成滚动，输入框与消息区一格都不动。
        """
        budget = int(pixels)
        budget = budget if budget > 0 else -1
        if budget == self._budget:
            return
        self._budget = budget
        self._refit_height()

    def _refit_height(self) -> None:
        """坞的高度 = min(内容**自然**高度, 预算)。

        为什么不用 `setMaximumHeight`：那只是给它一个上限，`QScrollArea` 的 heightForWidth
        不会自己长到内容高度，于是"放得下"的那一档也长出滚动条（1440 实测多出 340px 的
        滚动量）。这里把高度定成"内容要多少就给多少，最多给到预算"，两条语义一次说清：
        放得下就没有滚动条，放不下才滚，卡片永远不被压。

        窄窗放不下自然高度时先进入卡内紧凑档（只收卡内纵向留白）；空间恢复后再解压，
        保证首次挂载与从宽窗缩回后是同一套几何。
        """
        if self._refitting:
            return
        self._refitting = True
        compact_changed = False
        try:
            budget = self._budget_now()
            if self._cards_compact:
                self._set_cards_compact(True)   # 新挂上的卡也加入紧凑档
            wanted = self._content_height()
            if budget >= 0:
                if not self._cards_compact and wanted > budget:
                    self._set_cards_compact(True)
                    self._cards_compact = True
                    compact_changed = True
                    wanted = self._content_height()
                elif self._cards_compact:
                    normal = wanted + self._compact_saving()
                    if normal <= budget:
                        self._set_cards_compact(False)
                        self._cards_compact = False
                        compact_changed = True
                        wanted = self._content_height()
                if wanted > budget:
                    wanted = budget
            elif self._cards_compact:
                self._set_cards_compact(False)
                self._cards_compact = False
                compact_changed = True
                wanted = self._content_height()
            wanted = max(0, int(wanted))
            if not self.is_empty():
                wanted = max(wanted, min(self._content_height(), DECISION_MIN_HEIGHT))
                from .activity_dock import ACTIVITY_DOCK_OBJECT

                parent = self.parentWidget()
                activity = parent.findChild(QWidget, ACTIVITY_DOCK_OBJECT) if parent else None
                single_unobstructed = (len(self._live_cards()) <= 1
                                       and (activity is None or activity.isHidden()))
                if self.window().height() <= 680 and not single_unobstructed:
                    wanted = min(wanted, DECISION_COMPACT_HEIGHT)
            same_height = (self.minimumHeight() == wanted
                           and self.maximumHeight() == wanted)
            if not same_height:
                self._scroll.setFixedHeight(wanted)
                self.setFixedHeight(wanted)
                self.updateGeometry()
            if not same_height or compact_changed:
                own = self.layout()
                if own is not None:
                    own.invalidate()
                    own.activate()
                # 布局本来要等下一拍才回来；这里让它**当场**结算——挂卡/摘卡之后立刻读
                # `.height()` 或量输入框位置的人（渲染脚本、用例）不该读到一个还没排版的旧值。
                # `invalidate()` 是必须的：`activate()` 在 Qt 里只重算"已失效"的布局。
                parent = self.parentWidget()
                parent_layout = parent.layout() if parent is not None else None
                if parent_layout is not None:
                    parent_layout.invalidate()
                    parent_layout.activate()
            self._reveal_focused_in_dock()
            target = self._reveal_target
            if target is not None:
                self._reveal_target = None
                try:
                    if self._scroll.isAncestorOf(target):
                        top = target.mapTo(self._content, target.rect().topLeft()).y()
                        self._scroll.verticalScrollBar().setValue(max(0, top))
                except RuntimeError:
                    pass
        finally:
            self._refitting = False

    def _holder(self, key: str) -> tuple[QWidget, QVBoxLayout]:
        key = str(key)
        if key not in self._holders:
            raise KeyError(f"没有这个决策槽位：{key}（合法值：{SLOT_ORDER}）")
        return self._holders[key]

    def cards(self, key: str) -> tuple[QWidget, ...]:
        layout = self.layout_for(key)
        return tuple(widget for widget in (layout.itemAt(index).widget()
                                           for index in range(layout.count()))
                     if widget is not None)

    # ---- 挂载 / 摘除 -----------------------------------------------------
    def mount(self, key: str, widget, *, show: bool = True) -> None:
        """把一张卡挂进槽位：槽位显示、宿主跟着出现。"""
        _, layout = self._holder(key)
        if widget not in self.cards(key):
            layout.addWidget(widget)
            if isinstance(widget, DecisionCard):
                widget.live_changed.connect(self._apply_fold)
        widget.setVisible(bool(show))
        widget.installEventFilter(self)
        self.holder(key).show()
        self._selected = None
        self._expanded = ""          # 新来的卡按优先序重新排（用户上次的切换不压过优先级）
        self._sync_visible()
        self._refit_height()
        self._schedule_refit()

    def unmount(self, key: str, widget=None) -> None:
        """摘掉一张卡（`widget=None` 表示整个槽位）：空槽位随手收起，不影响别的槽位。"""
        holder, layout = self._holder(key)
        targets = self.cards(key) if widget is None else (widget,)
        for card in targets:
            if card not in self.cards(key):
                continue
            if isinstance(card, DecisionCard):
                card.live_changed.disconnect(self._apply_fold)
            card.removeEventFilter(self)
            layout.removeWidget(card)
            card.hide()
        if not self.cards(key):
            holder.hide()
        if self._expanded and self._expanded not in self.live_keys():
            self._expanded = ""      # 摘掉的正是展开那一项：自动晋级到下一项
        self._sync_visible()
        # 摘卡之后**当场**收一次高度（空坞要把位置还给输入框）：只挂一个"下一拍"的
        # 定时器，`processEvents()` 回来之后量到的还是旧几何（用例实测 406 vs 495）。
        self._refit_height()
        self._schedule_refit()

    # ---- 可见性 ---------------------------------------------------------
    def keys_with_content(self) -> tuple[str, ...]:
        """**按 SLOT_ORDER** 返回此刻**在场**的槽位（卡还挂在槽里，不看是否被折叠）。

        这个语义是公开读侧的地基：`panel.has_write_confirm()` / 空态判定都靠它，折叠一张
        还在等回答的卡绝不能让它"看起来不存在"。
        """
        return tuple(key for key in SLOT_ORDER if self._slot_has_card(key))

    def is_empty(self) -> bool:
        return not self.keys_with_content()

    def live_keys(self) -> tuple[str, ...]:
        """**按 SLOT_ORDER** 返回还在等人的槽位（已收口的证据卡不算）。"""
        return tuple(key for key in SLOT_ORDER if self._slot_is_live(key))

    def pending_count(self) -> int:
        """还有几张卡在等人（已收口的不计数）。"""
        return len(self._live_cards())

    def _live_cards(self):
        return [(key, card) for key in SLOT_ORDER for card in self.cards(key) if card_is_live(card)]

    def _current_index(self, live):
        for index, (key, card) in enumerate(live):
            if key == self._expanded and (self._selected is None or self._selected is card):
                return index
        return 0

    def expanded_key(self) -> str:
        live = self._live_cards()
        return live[self._current_index(live)][0] if live else ""

    def collapsed_key(self) -> str:
        live = self._live_cards()
        return live[(self._current_index(live) + 1) % len(live)][0] if len(live) > 1 else ""

    def _slot_has_card(self, key: str) -> bool:
        return bool(self.cards(key)) if key in self._holders else False

    def _slot_is_live(self, key: str) -> bool:
        return any(card_is_live(card) for card in self.cards(key))

    def _sync_visible(self) -> None:
        """宿主只在**真有卡**时出现；一张都不剩就收起（零高度、不占位），随后按优先级折叠。"""
        self.setVisible(not self.is_empty())
        self._apply_fold()

    def _apply_fold(self) -> None:
        """一次只展开一张 **live** 卡，其余 live 项折成一条切换行。

        折叠只改**显示**：卡还在槽里（`keys_with_content()` 不变）、票据没动、工具线程
        该阻塞还阻塞——切回来就能答。已收口的证据卡不抢展开位、不进计数；一旦只剩证据卡，
        它们照旧全部显示（收口卡留在原地当证据这条契约不变）。
        """
        if self._folding:
            return
        self._folding = True
        try:
            live = self._live_cards()
            index = self._current_index(live)
            expanded, selected = live[index] if live else ("", None)
            if self._selected is not None and self._selected is not selected:
                self._selected = None
                self._expanded = ""
            changed = selected is not self._shown
            self._shown = selected
            if selected is not None and (changed or self.sender() is selected):
                for button in selected.findChildren(QPushButton):
                    button.installEventFilter(self)
            for key in SLOT_ORDER:
                holder = self.holder(key)
                cards = self.cards(key)
                holder.setVisible(bool(cards) and (not live or key == expanded))
                # 同一槽可挂多张问题。隐藏父容器即可折叠异槽，保留卡本身的在场状态。
                for card in cards:
                    card.setVisible(not live or key != expanded or card is selected)
            if expanded == "harness-question" and hasattr(selected, "set_composer_target"):
                first = next(card for key, card in live if key == expanded)
                selected.set_composer_target(selected is first)
            if changed:
                self._scroll.verticalScrollBar().setValue(0)
                focused = None
                if expanded == "write-confirm" and hasattr(selected, "cancel_button"):
                    focused = selected.cancel_button
                elif expanded == "approval" and hasattr(selected, "deny_button"):
                    if selected.deny_button.isVisible():
                        focused = selected.deny_button
                if focused is not None:
                    focused.setFocus()
                    self._pending_focus = focused
                    self._schedule_focus_reveal()
            more = len(live)
            self._switcher.setVisible(more > 1)
            if more > 1:
                following = live[(index + 1) % more][0]
                label = f"还有 {more - 1} 项待处理 · 点这里切到「{_slot_label(following)}」"
                if self._switcher.text() != label:
                    self._switcher.setText(label)
                self._switcher.setToolTip(
                    "这里不会替你回答任何一项：切过去只是把那一张摆出来，"
                    "它的票据还在、工具还在等。")
        finally:
            self._folding = False
        self._refit_height()

    def _on_switcher_clicked(self) -> None:
        """切到下一项：**只改本地显示**（不 unmount、不发任何 RPC、不关票据）。"""
        live = self._live_cards()
        if len(live) < 2:
            return
        self._expanded, self._selected = live[(self._current_index(live) + 1) % len(live)]
        self._apply_fold()
        self._schedule_refit()

    def event(self, event):
        if (event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape
                and self.expanded_key() != "approval"):
            event.accept()
            return True
        return super().event(event)

    def _card_for(self, widget):
        for key in SLOT_ORDER:
            for card in self.cards(key):
                if card is widget or card.isAncestorOf(widget):
                    return card
        return None

    @staticmethod
    def _question_anchor(card):
        for name in ("question_label", "title_label"):
            anchor = getattr(card, name, None)
            if isinstance(anchor, QWidget) and anchor.isVisibleTo(card):
                return anchor
        return None

    def _reveal_widget(self, watched) -> None:
        """只滚到「焦点控件 + 问句上沿」都能看见的位置，不再一律滚到底。"""
        try:
            if watched is None or not watched.isVisibleTo(self) or not self._scroll.isAncestorOf(watched):
                return
            viewport = self._scroll.viewport()
            viewport_height = viewport.height()
            if viewport_height <= 0:
                return
            content = self._content
            bar = self._scroll.verticalScrollBar()
            current = bar.value()
            widget_top = watched.mapTo(content, QPoint(0, 0)).y()
            widget_bottom = widget_top + watched.height()
            card = self._card_for(watched)
            anchor = self._question_anchor(card) if card is not None else None
            if anchor is not None:
                anchor_top = anchor.mapTo(content, QPoint(0, 0)).y()
                low = max(0, widget_bottom - viewport_height)
                upper = min(anchor_top, widget_top)
                if low <= upper:
                    target = min(max(current, low), upper)
                    if target != current:
                        bar.setValue(target)
                    return
            if watched.height() <= viewport_height:
                if widget_top < current:
                    bar.setValue(max(0, widget_top - 4))
                elif widget_bottom > current + viewport_height:
                    bar.setValue(min(bar.maximum(), widget_bottom + 4 - viewport_height))
                return
            self._scroll.ensureWidgetVisible(watched, 0, 4)
        except RuntimeError:
            pass

    def _schedule_focus_reveal(self) -> None:
        QTimer.singleShot(0, self, self._settle_focus_reveal)

    def _settle_focus_reveal(self) -> None:
        watched = self._pending_focus
        if watched is None:
            return
        try:
            if not watched.isVisibleTo(self):
                self._pending_focus = None
                return
            if self._scroll.viewport().height() <= 0 or self._content.height() <= 0:
                return
            self._reveal_widget(watched)
            self._pending_focus = None
        except RuntimeError:
            self._pending_focus = None

    def _reveal_focused_in_dock(self) -> None:
        focused = QApplication.focusWidget()
        if focused is None or not isinstance(focused, QPushButton):
            return
        try:
            if focused.isVisibleTo(self):
                self._reveal_widget(focused)
        except RuntimeError:
            pass

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if watched is self._scroll.verticalScrollBar():
            if event.type() in {QEvent.Type.Wheel, QEvent.Type.MouseButtonPress,
                                QEvent.Type.KeyPress}:
                self._reveal_target = None
            return False
        if watched is self.parentWidget():
            if event.type() == QEvent.Type.LayoutRequest and not self.isHidden():
                self._refit_height()
            return False
        if event.type() == QEvent.Type.FocusIn and isinstance(watched, QPushButton):
            self._pending_focus = watched
            self._reveal_widget(watched)
            self._schedule_focus_reveal()
        elif event.type() == QEvent.Type.LayoutRequest and watched is self._content:
            self._apply_fold()
        elif (event.type() in _VISIBILITY_EVENTS and not self._folding
              and not isinstance(watched, QPushButton)):
            self._sync_visible()
        return False


__all__ = [
    "ACTION_HEIGHT",
    "CONTENT_OBJECT",
    "HEAD_GLYPH_PX",
    "MIN_MESSAGE_AREA",
    "SCROLL_OBJECT",
    "decision_budget",
    "ACTION_OBJECT",
    "ACTIONS_OBJECT",
    "CARD_OBJECT",
    "DOCK_OBJECT",
    "DecisionCard",
    "DecisionDock",
    "HINT_OBJECT",
    "KICKER_OBJECT",
    "QUESTION_OBJECT",
    "SLOT_ORDER",
    "action_button",
]
