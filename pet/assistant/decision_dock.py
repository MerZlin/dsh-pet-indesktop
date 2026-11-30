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

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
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
        #: 这一帧的预算（0 = 不封顶）；由面板按实际可用高度给
        self._budget = 0
        self._budget_provider = None
        self._refitting = False
        self._folding = False
        #: 用户自己切过去的那一项（空串 = 跟着优先序走）。纯本地显示状态。
        self._expanded = ""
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
        self.hide()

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

    def _schedule_refit(self) -> None:
        """下一拍再排一次高：刚挂上的卡这一刻还没走完 polish，`sizeHint` 可能还是 0。"""
        QTimer.singleShot(0, self, self._refit_height)

    def _budget_now(self) -> int:
        if self._budget_provider is not None:
            try:
                return max(0, int(self._budget_provider()))
            except Exception:            # noqa: BLE001 - 读不出来就按"不封顶"办
                return 0
        return self._budget

    def set_available_height(self, pixels: int) -> None:
        """决策区这一帧最多占多高（面板按实际可用高度算；`<= 0` = 不封顶）。

        只封**滚动区**的上界：卡片自己的尺寸由内容和布局决定，所以这一条不会压卡——超出
        的部分变成滚动，输入框与消息区一格都不动。
        """
        budget = max(0, int(pixels))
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
        """
        if self._refitting:
            return
        self._refitting = True
        try:
            # 目标高度是内容的**自然**高度（sizeHint，不是 minimum）：minimum 是"再压就坏"
            # 的线，拿它当目标会让每张卡都少一口气，于是明明放得下也长出 28px 的滚动量。
            wanted = self._content.sizeHint().height()
            budget = self._budget_now()
            if budget > 0 and wanted > budget:
                wanted = budget
            # 滚动区高度钉在 [wanted, wanted]：放得下就是内容高度（没有滚动条），放不下
            # 就是预算（出现滚动条）。不用 sizeHint 表达是因为 `QScrollArea.sizeHint()`
            # 并不跟着内容走（实测 253 对 123），坞会长出一个空白高块。
            if self._scroll.minimumHeight() != wanted:
                self._scroll.setMinimumHeight(max(0, wanted))
            if self._scroll.maximumHeight() != max(0, wanted):
                self._scroll.setMaximumHeight(max(0, wanted))
            self.updateGeometry()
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
        holder, layout = self._holder(key)
        if widget not in self.cards(key):
            layout.addWidget(widget)
        widget.installEventFilter(self)
        widget.setVisible(bool(show))
        holder.show()
        self._expanded = ""          # 新来的卡按优先序重新排（用户上次的切换不压过优先级）
        self._sync_visible()
        self._refit_height()
        self._schedule_refit()

    def unmount(self, key: str, widget=None) -> None:
        """摘掉一张卡（`widget=None` 表示整个槽位）：空槽位随手收起，不影响别的槽位。"""
        holder, layout = self._holder(key)
        targets = self.cards(key) if widget is None else (widget,)
        for card in targets:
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
        return sum(len([card for card in self.cards(key) if card_is_live(card)])
                   for key in self.live_keys())

    def expanded_key(self) -> str:
        """此刻**展开**的那一格（没有 live 卡时为空串）。"""
        live = self.live_keys()
        if not live:
            return ""
        return self._expanded if self._expanded in live else live[0]

    def collapsed_key(self) -> str:
        """被折叠的那一张里**下一次**会展开的（切换行读它拼提示；没有就空串）。"""
        live = self.live_keys()
        if len(live) < 2:
            return ""
        current = self.expanded_key()
        index = (live.index(current) + 1) % len(live) if current in live else 0
        return live[index]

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
            live = self.live_keys()
            expanded = self.expanded_key()
            for key in SLOT_ORDER:
                holder, _layout = self._holders[key]
                if not self._slot_has_card(key):
                    holder.hide()
                    continue
                if live:
                    holder.setVisible(key == expanded)
                else:
                    holder.show()
            more = self.pending_count()
            self._switcher.setVisible(len(live) > 1)
            if len(live) > 1:
                following = self.collapsed_key()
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
        following = self.collapsed_key()
        if not following:
            return
        self._expanded = following
        self._apply_fold()
        self._schedule_refit()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() in _VISIBILITY_EVENTS:
            self._sync_visible()
            return False
        if event.type() == QEvent.Type.LayoutRequest and watched is self._content:
            # 卡片自己换高（展开预览、文案变长）也要重算：坞的高度跟着内容走。
            self._refit_height()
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
