# -*- coding: utf-8 -*-
"""P1-2：计划模式的**两个界面件**——细头里的态标 + 消息流里的计划卡。

内核（`pet/assistant/plan_mode.py`）在上一批就交付了四态状态机、计划产物与只读闸，
但界面上一点都看不到、也进不去。这一层只做"看见"和"点得动"，**不新增任何状态**：

* 态标（:class:`PlanStateBadge`）只把 `PlanSnapshot.state` 翻成一行字 + 一个可点的
  切换入口，`off` 时整个控件收起；
* 计划卡（:class:`PlanCard`）只把 `PlanSnapshot` 的条目/状态/目标画成一张卡，并把三个
  用户动作（开始执行 / 改一改 / 放弃）**用信号交给面板**——真正的状态变更全部落在
  `plan_mode.approve/revise/void` 那三个函数里；批准信号只携带卡片已渲染的版本。

**为什么单独一个模块**：`pet/assistant/panel.py` 已经 6330 行（且没有行预算守卫），而
这两个件是自成一体的视觉物（药丸 + 一张卡 + 三个按钮）。放进面板等于让"改一行卡的
排版"要在六千行里找位置，也让"计划模式的界面"没有一处可读的落点。这里没有预算。

**三条视觉纪律**（沿用 A1–A3 的语言，`tests/test_assistant_visual_tokens.py` 逐条守着）：

1. **无整面色块、无阴影**：态标是 1px 描边药丸（高度 :data:`theme.TAG_HEIGHT`、半径
   半高），计划卡是白底 + 1px 细线 + :data:`theme.RADIUS_CARD`。不挂
   `QGraphicsDropShadowEffect`（挂上去=任何子控件重绘都重渲整棵子树）。
2. **只取既有令牌**：色值全部来自 `theme`，圆角来自 `RADIUS_*` / `TAG_RADIUS`，字号
   不小于 12px，内容宽度受 `CONTENT_COLUMN_MAX` 那一列约束（卡片是消息流的一项，
   与气泡同一条内容轴）。
3. **零动画、零定时器**：状态换了就换字换属性（QSS），没有 `QPropertyAnimation`，也
   不起任何 `QTimer`——这一层做的事全是"把磁盘上的事实画出来"。

**成本**：`render()` 先比签名（状态/批准结论/版本/目标/步骤），没变就一次控件操作都
不做；所以"每回合收口刷一次计划卡"在常态下只是一次小 JSON 读 + 一次元组比较。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import plan_mode
from . import theme
from .readonly_fact import WrappingFact

#: QSS 里认的两个 objectName（`assistant_styles.qss` 的「计划模式」段按它们取样式）。
BADGE_OBJECT = "assistantPlanBadge"
CARD_OBJECT = "assistant-plan-card"

#: 态标会出现的三种状态（`off` 不在里面：off 时整个控件收起，不占宽度）。
VISIBLE_STATES = (
    plan_mode.STATE_PLANNING,
    plan_mode.STATE_AWAITING_APPROVAL,
    plan_mode.STATE_EXECUTING,
)

#: 每个状态那一句悬停说明（都说清"现在是什么"与"点一下会怎样"）。
_STATE_TIPS = {
    plan_mode.STATE_PLANNING: "现在是计划模式：助手只调研、不动手。点一下退出计划模式。",
    plan_mode.STATE_AWAITING_APPROVAL: "计划已提交，等你批准。点一下退出计划模式。",
    plan_mode.STATE_EXECUTING: "计划已批准，正在按计划执行。点一下退出计划模式。",
}

#: 每个状态在卡上那一句"接下来会发生什么"（不是劝说，是事实）。
_READ_ONLY = "当前只读，不能写入或删除文件、执行命令、创建定时任务。"
_STATE_HINTS = {
    plan_mode.STATE_PLANNING: _READ_ONLY + "提交计划后才能批准。",
    plan_mode.STATE_AWAITING_APPROVAL: _READ_ONLY + "「开始执行」只批准本版，版本更新后请重新查看。",
    plan_mode.STATE_EXECUTING: "已批准的版本按原会话执行。「改一改」会收回批准。",
}


def badge_text(state) -> str:
    """态标那一行字；`off` / 未知状态返回空串（= 不显示）。"""
    value = str(state or plan_mode.STATE_OFF)
    if value not in VISIBLE_STATES:
        return ""
    return f"计划模式 · {plan_mode.STATE_LABELS[value]}"


def card_visible(snapshot) -> bool:
    """这张快照该不该在消息流里有一张卡。

    两个条件缺一不可：`off` 之后不该有卡（退出/作废之后没有任何动作可点），**而且**
    一步都没有的稿子也不该有卡——刚进计划模式时计划稿是空的，那时唯一有意义的信息
    是态标那一行「规划中」，弹一张写着"共 0 步"的卡只会让人以为出错了。
    """
    if snapshot is None or not getattr(snapshot, "present", False):
        return False
    if str(getattr(snapshot, "state", "") or "") not in VISIBLE_STATES:
        return False
    return bool(tuple(getattr(snapshot, "steps", ()) or ()))


def plan_lines(snapshot) -> str:
    """计划正文的纯文本（「改一改」把它放回输入框时用；也用于「复制」类入口）。

    步数编号与卡上一致；没有步骤时返回空串（不造一个空的 "1. "）。
    """
    steps = tuple(getattr(snapshot, "steps", ()) or ())
    return "\n".join(f"{index}. {step}" for index, step in enumerate(steps, start=1))


class PlanStateBadge(QPushButton):
    """细头里的计划模式态标：**一行字 + 可点切换**（`off` 时整个控件收起）。

    为什么不是一个大色块或一条横幅：用户要的是"一眼看得出现在在哪一态"，不是一块常驻
    的彩色告示。所以它只有一行字（状态标签就是唯一的文案来源 `STATE_LABELS`）、一枚
    22px 的药丸，三态靠**字**区分（灰 / 主色 / 成功绿），形状与既有「免确认执行」徽标
    同一把尺。
    """

    #: 用户点了它（面板决定"进"还是"出"，因为那要看当前状态）。
    activated = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__("", parent)
        self.setObjectName(BADGE_OBJECT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        # 细头不是键盘导航区（与「免确认执行」徽标同一条裁决）：键盘用户走 `/plan`。
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedHeight(theme.TAG_HEIGHT)
        self.setProperty("state", plan_mode.STATE_OFF)
        self.clicked.connect(lambda _checked=False: self.activated.emit())
        self.hide()

    def state(self) -> str:
        """态标此刻在说的是哪一态（`off` = 收起着）。"""
        return str(self.property("state") or plan_mode.STATE_OFF)

    def apply_state(self, state) -> bool:
        """把状态机的事实画上来；返回"界面真的变了"（幂等，没变就不碰样式）。"""
        value = str(state or plan_mode.STATE_OFF)
        text = badge_text(value)
        visible = bool(text)
        changed = (self.text() != text
                   or self.isHidden() == visible
                   or self.state() != value)
        self.setText(text)
        self.setProperty("state", value)
        self.setAccessibleName(text or "计划模式（关闭）")
        self.setAccessibleDescription(_STATE_TIPS.get(value, ""))
        self.setToolTip(_STATE_TIPS.get(value, ""))
        self.setVisible(visible)
        if changed:
            style = self.style()
            if style is not None:
                style.unpolish(self)
                style.polish(self)
        return changed


class PlanCard(QFrame):
    """等批准 / 执行中的那张计划卡：条目 + 状态 + 目标，三个**真的改状态机**的动作。

    三个动作都是信号，面板接上去调 `plan_mode.approve/revise/void`。批准信号带本卡渲染的
    版本，不在点击时重读磁盘；真正的状态仍由 `render()` 收到的快照决定。

    诚实边界：计划步骤在核心里**没有逐条状态**（执行进度是另一张表——
    `pet/assistant/plan.py` 的任务账本，由 `todo_write` 写）。这里因此不画逐条的
    "已完成/进行中"勾（那会是编的），只画条目本身 + 整份计划的批准结论。
    """

    approve_requested = Signal(int)
    revise_requested = Signal()
    void_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName(CARD_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = WrappingFact("计划", self)
        self.title_label.setObjectName("assistant-plan-title")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.title_label)

        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("assistant-plan-meta")
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        self.meta_label.setFont(theme.sans_font(theme.AUX_PX))
        layout.addWidget(self.meta_label)

        self.steps_box = QWidget(self)
        self.steps_box.setObjectName("assistant-plan-steps")
        self.steps_layout = QVBoxLayout(self.steps_box)
        self.steps_layout.setContentsMargins(0, 2, 0, 2)
        self.steps_layout.setSpacing(4)
        layout.addWidget(self.steps_box)
        #: 步骤行控件（重建时逐条回收，池子长度 = 上一次的步数）
        self._step_rows: list[tuple[QLabel, QLabel]] = []

        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("assistant-plan-hint")
        self.hint_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hint_label.setWordWrap(True)
        self.hint_label.setFont(theme.sans_font(theme.AUX_PX))
        layout.addWidget(self.hint_label)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.approve_button = self._action(
            "开始执行", "assistant-plan-approve", self._request_approval,
            "批准这份计划：批准之后助手才会动手（写文件 / 执行命令 / 建定时任务）")
        self.revise_button = self._action(
            "改一改", "assistant-plan-revise", self.revise_requested.emit,
            "回到规划态（批准一起收回），计划正文放回输入框，改完发一句即可")
        self.void_button = self._action(
            "放弃", "assistant-plan-void", self.void_requested.emit,
            "退出计划模式。这份计划会保留在记录里，不能再执行。")
        row.addWidget(self.void_button)
        row.addStretch(1)
        row.addWidget(self.revise_button)
        row.addWidget(self.approve_button)
        QWidget.setTabOrder(self.void_button, self.revise_button)
        QWidget.setTabOrder(self.revise_button, self.approve_button)
        layout.addLayout(row)

        #: 上一次画上去的签名（没变就一次控件操作都不做）。
        self._signature: tuple | None = None

    def _action(self, text: str, name: str, action, tip: str) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setToolTip(tip)
        button.setAccessibleName(text)
        button.setAccessibleDescription(tip)
        button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        button.clicked.connect(action)
        return button

    def _request_approval(self) -> None:
        if self._signature is not None:
            self.approve_requested.emit(self._signature[2])

    # ---- 读 -------------------------------------------------------------
    def text(self) -> str:
        """卡上全部文字的合并视图（测试与证据脚本按它读事实，不读控件内部）。"""
        steps = [f"{left.text()} {right.text()}" for left, right in self._step_rows]
        return "\n".join(part for part in (
            self.title_label.text(), self.meta_label.text(), *steps,
            self.hint_label.text()) if str(part or "").strip())

    def signature(self) -> tuple | None:
        return self._signature

    # ---- 画 -------------------------------------------------------------
    def render(self, snapshot) -> bool:
        """按快照重画；签名没变就返回 ``False``（一次控件操作都不做）。"""
        steps = tuple(getattr(snapshot, "steps", ()) or ())
        state = str(getattr(snapshot, "state", "") or "")
        status = str(getattr(snapshot, "status", "") or "")
        goal = str(getattr(snapshot, "goal", "") or "")
        revision = int(getattr(snapshot, "revision", 0) or 0)
        signature = (state, status, revision, goal, steps)
        if signature == self._signature:
            return False
        self._signature = signature

        self.title_label.setText(f"计划 · {goal}" if goal else "计划")
        state_text = (plan_mode.STATE_LABELS[state] if state == plan_mode.STATE_EXECUTING
                      else plan_mode.STATUS_LABELS.get(status, status))
        self.meta_label.setText(f"第 {revision} 版 · {state_text} · 共 {len(steps)} 步")
        self.approve_button.setAccessibleDescription(f"批准第 {revision} 版并开始执行")
        self._render_steps(steps)
        self.hint_label.setText(_STATE_HINTS.get(state, ""))
        self._sync_actions(state, bool(steps))
        return True

    def _render_steps(self, steps) -> None:
        """步骤行的**池子**：步数没变就只改字，变了才增删控件。"""
        while len(self._step_rows) > len(steps):
            index_label, _ = self._step_rows.pop()
            holder = index_label.parentWidget()
            self.steps_layout.removeWidget(holder)
            holder.hide()
            holder.deleteLater()
        for position, step in enumerate(steps, start=1):
            if position > len(self._step_rows):
                index_label = QLabel("", self.steps_box)
                index_label.setObjectName("assistant-plan-step-index")
                index_label.setFont(theme.sans_font(theme.AUX_PX))
                index_label.setTextFormat(Qt.TextFormat.PlainText)
                index_label.setAlignment(Qt.AlignmentFlag.AlignRight
                                         | Qt.AlignmentFlag.AlignTop)
                index_label.setFixedWidth(18)
                text_label = WrappingFact("", self.steps_box)
                text_label.setObjectName("assistant-plan-step")
                text_label.setFont(theme.sans_font(theme.BODY_PX))
                text_label.setTextFormat(Qt.TextFormat.PlainText)
                text_label.setWordWrap(True)
                text_label.setTextInteractionFlags(
                    Qt.TextInteractionFlag.TextSelectableByMouse)
                line = QHBoxLayout()
                line.setContentsMargins(0, 0, 0, 0)
                line.setSpacing(theme.MESSAGE_AVATAR_GAP)
                line.addWidget(index_label, 0, Qt.AlignmentFlag.AlignTop)
                line.addWidget(text_label, 1)
                holder = QWidget(self.steps_box)
                holder.setObjectName("assistant-plan-step-row")
                holder.setLayout(line)
                self.steps_layout.addWidget(holder)
                self._step_rows.append((index_label, text_label))
            index_label, text_label = self._step_rows[position - 1]
            index_label.setText(f"{position}.")
            text_label.setText(str(step))

    def _sync_actions(self, state: str, has_steps: bool) -> None:
        """三个按钮的可用性**只跟着状态机**走（非法动作在结构上就点不到）。

        * 「开始执行」只在 `awaiting_approval` 且有计划时可用：`approve` 在别的状态是
          **非法转换**（`planning` 直接批准＝未批准就能执行），所以按钮必须点不动；
        * 「改一改」在规划/等批准/执行中都合法（执行中发现计划不对也要有一条回头的路）；
        * 「放弃」三态都合法（`void` 之后这份计划永远不会被执行）。
        """
        awaiting = state == plan_mode.STATE_AWAITING_APPROVAL
        self.approve_button.setEnabled(awaiting and has_steps)
        if awaiting and not has_steps:
            self.approve_button.setToolTip("这份计划一步都没有：先让助手交一份能照着做的计划")
        elif not awaiting:
            self.approve_button.setToolTip(
                "只有「等批准」的计划能点这里（现在是"
                f"「{plan_mode.STATE_LABELS.get(state, state)}」）")
        else:
            self.approve_button.setToolTip(
                "批准这份计划：批准之后助手才会动手（写文件 / 执行命令 / 建定时任务）")
        self.revise_button.setEnabled(has_steps)
        self.void_button.setEnabled(True)


__all__ = [
    "BADGE_OBJECT",
    "CARD_OBJECT",
    "PlanCard",
    "PlanStateBadge",
    "VISIBLE_STATES",
    "badge_text",
    "card_visible",
    "plan_lines",
]
