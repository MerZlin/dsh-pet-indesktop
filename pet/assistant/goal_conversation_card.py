"""The goal strip above the conversation composer."""

import logging
from functools import partial
from typing import NamedTuple

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from . import goal_attest, goal_verdict, offthread, theme
from .activity_dock import ActivitySection
from .background_view import run_action
from .decision_dock import action_button
from .goal_conversation import (DELETED_GOAL_IDENTITY, RESUMABLE_STATUSES, ConversationGoal,
                                GoalConversation, GoalIdentityUnavailable)
from ..token_scale import compact_pair
from .harness_config import HarnessConfigLink

log = logging.getLogger(__name__)
BUDGET_ADD_BUTTON = "加预算并继续"
#: 「继续」旁边那句：说明续作提交进哪条对话。**只跟着按钮出现**——按钮不在（完成、
#: 已超限、正在自动续作），这句话也不许留在卡上。
CONTINUE_HINT = "点「继续」会在当前打开的对话里进行。"

#: 三种结局。它们共用同一个投递口，收尾语义各归各的（见 `_on_outcome`）。
LOADED = "loaded"       #: 被动重读：不置灰、不占 `_busy`
FINISHED = "finished"   #: 一次动作：按记号放开它自己占的那一份
EXTENDED = "extended"   #: 加预算：成功之后才提交续作


class _Outcome(NamedTuple):
    """一次后台结局——worker 帧里只有它（纯数据）和投递口，没有控件。

    为什么要这个类型而不是几个闭包参数：`代次` 决定"这一次结果还能不能画"，`记号`
    决定"这一次动作能不能收尾"，两者不是一回事（旧代次的回执不许放开新动作）；重读的
    结局又**不能**替一个还在飞的动作收尾。把这三件事写成一份纯数据，worker 就不必认识
    任何控件，GUI 线程按 `kind` 分派即可。

    `identity` 只属于后台重读：票据把身份与代次绑在一起，迟到的旧身份回执连"当前
    这次重读"都认领不到（见 `_apply_loaded`）。
    """

    kind: str
    generation: int
    token: int
    goal_id: str
    result: object
    error: str
    identity: tuple | None = None


class _LoadTicket(NamedTuple):
    """一次后台重读的票据：序号 + 代次 + 发起时的身份（会话/分支/连接身份）。"""

    serial: int
    generation: int
    identity: tuple


def _post_outcome(post, kind, generation, token, goal_id, result, error,
                  identity=None) -> None:
    """worker 线程：把一次结局打包成纯数据投回去。**不**闭包任何控件。"""
    offthread.deliver(post, _Outcome(kind, int(generation), int(token), str(goal_id),
                                     result, str(error), identity),
                      what="目标卡结局")


def _positive_amount(text) -> int | None:
    """输入框里的正整数（没有预填、没有默认值：用户不填就不发）。

    位数上限 19 是 u64 的界（引擎三整数是 u64）：再长已经不是一个能落盘的额度，
    也不该让输入框去触发超长整数转换。
    """
    raw = str(text or "").strip()
    if not raw or len(raw) > 19 or not raw.isascii() or not raw.isdigit():
        return None
    value = int(raw)
    return value if value > 0 else None


STATUS_TITLES = {
    "active": "未在运行，可继续",
    "waiting_user": "等你核对",
    "waiting_review": "待你验收",
    "paused": "已暂停",
    "blocked": "被阻塞",
    "completed": "目标已完成",
}

#: `waiting_user` 的两种等待不是一件事：有未覆盖的人工判据才是「等你核对」，
#: 否则引擎就是在等一句回答（`ask_user`）——那句话说「等你回答」，别引导用户去签认。
WAITING_ANSWER_TITLE = "等你回答"


def goal_connection(owner):
    lane = getattr(owner, "_harness_lane", None)
    assistant = getattr(lane, "_assistant", None)
    client = getattr(assistant, "_client", None)
    if client is None or getattr(client, "failure", None) is not None:
        return None
    return HarnessConfigLink(lambda: client)


def _label(text, parent):
    from .readonly_fact import WrappingFact

    label = WrappingFact(text, parent)
    policy = label.sizePolicy()
    policy.setVerticalPolicy(QSizePolicy.Policy.Preferred)
    policy.setHeightForWidth(True)
    label.setSizePolicy(policy)
    return label


def _meta_label(text, parent):
    """归属、预算进度与计数：12px 次级墨色（复用 QSS 的 `assistant-inline-meta` 令牌）。"""
    label = _label(text, parent)
    label.setObjectName("assistant-inline-meta")
    return label


class _GoalBody(QWidget):
    def minimumSizeHint(self):  # noqa: N802 - Qt
        # QLayout estimates height at minimum width. Let QScrollArea use heightForWidth
        # at the actual viewport width instead, including when the scrollbar appears.
        return QSize(0, 0)


class _GoalScroll(QScrollArea):
    """Share one vertical viewport across all workspace goals, including long evidence."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('assistant-goal-scroll')
        self.setAccessibleName('工作区目标与核对记录')
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setWidget(_GoalBody())
        self.widget().setAutoFillBackground(False)
        self.viewport().setAutoFillBackground(False)
        self.widget().installEventFilter(self)

    def sizeHint(self):  # noqa: N802 - Qt
        body = self.widget()
        if body is None:
            return super().sizeHint()
        natural = body.heightForWidth(max(1, self.width()))
        return QSize(body.sizeHint().width(), min(natural, self.window().height() // 3))

    def minimumSizeHint(self):  # noqa: N802 - Qt
        # 空间不足时按「既有渐进披露」先缩这一块滚动视口，但至少留出一行动作高度，
        # 目标仍可见、可聚焦、可滚。
        return QSize(super().minimumSizeHint().width(), theme.ACTION_ROW_HEIGHT)

    def eventFilter(self, watched, event):  # noqa: N802 - Qt
        if event.type() == QEvent.Type.LayoutRequest and watched is self.widget():
            self.updateGeometry()
        return super().eventFilter(watched, event)


class _GoalRow(QWidget):
    def __init__(self, goal: ConversationGoal, dispatch, *, expanded=False, running=False,
                 automatic=None, waiting="", parent=None):
        super().__init__(parent)
        # 待验收的卡片默认把判据摊开：签认入口就在里面，收着等于让人先去猜哪个按钮。
        expanded = expanded or goal.status == "waiting_review"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self._goal = goal
        self._running = bool(running)
        #: 决定被搁着时那句状态（「等你的这一轮结束后再继续」这类）。**进标题**：
        #: 标题写「未在运行，可继续」、下面才补一句等待原因，两句话在同一张卡上互相
        #: 抵触；等待中就不该说"可继续"。
        self._waiting = str(waiting or "")
        review = goal.status == "waiting_review"
        has_criteria = bool(goal.criteria)
        has_detail = has_criteria or review
        self.caption_label = _label(self.caption_text(), self)
        self.caption_label.setObjectName("assistant-activity-head-title")
        layout.addWidget(self.caption_label)
        layout.addWidget(_meta_label("目标属于当前工作区，不专属某条对话。", self))
        status_line = goal.progress_text if goal.status in STATUS_TITLES else f"{goal.status_text} · {goal.progress_text}"
        continuation_turns = getattr(goal, "continuation_turns", 0)
        consumed_turns = getattr(goal, "consumed_turns", 0)
        counts = f"已安排继续 {continuation_turns} 次 · 已进行 {consumed_turns} 轮"
        if not review:
            layout.addWidget(_meta_label(status_line, self))
            layout.addWidget(_meta_label(counts, self))
        self._add_verdicts(goal, layout)
        label = getattr(goal, "objective_label", "")
        quote = getattr(goal, "source_quote", "")
        if label:
            # 主标题已经是用户原话（引擎 2026-12-11 起 `objective` 就是那句话），模型自己
            # 拟的那句是另一件事，摆成副标题；同一句摆两遍才是缺陷。
            layout.addWidget(_label(f"模型归纳：{label}", self))
        elif quote and quote != goal.objective:
            # 旧记录没有 `objectiveLabel`：那时 `objective` 本身就是模型改写，两份照实摆。
            layout.addWidget(_label(f"用户原话：{quote}", self))
            layout.addWidget(_label(f"模型拟定目标：{goal.objective}", self))
        if drift := tuple(getattr(goal, "missing_from_quote", ())):
            # 字面核对（`goal_provenance`）：这两个说法不是"大概相关"，是逐字缺了。
            layout.addWidget(_label(
                f"模型拟定的目标没引用你原话里的「{'」「'.join(drift)}」", self))
        elif not quote and goal.goal_id.startswith("goal:model-"):
            layout.addWidget(_label("用户原话暂时读不回来，目标那句没核对过。", self))
        # 显式上限用完：主布局里给一条明确的人工动作。卡片不再同时给一个必然被
        # 引擎拒掉的「继续」（下面 `at_limit` 会跳过它）。
        exhausted = tuple(getattr(goal, "exhausted_limits", ()))
        at_limit = bool(exhausted) and goal.status in RESUMABLE_STATUSES
        if at_limit:
            layout.addWidget(self._budget_action(goal, exhausted[0], dispatch))
        if automatic is not None:
            count_text, notice, can_stop = automatic
            if count_text and count_text != self._waiting:
                layout.addWidget(_label(count_text, self))
            if notice and notice != self._waiting:
                layout.addWidget(_label(notice, self))
            if can_stop and goal.status == "active":
                stop = action_button("叫停自动续作", parent=self)
                stop.clicked.connect(partial(dispatch, "auto_stop", goal.goal_id))
                layout.addWidget(stop, 0, Qt.AlignmentFlag.AlignLeft)
        if goal.waiting_reason and not review:
            reason = _label(goal.waiting_reason, self)
            if getattr(goal, "reason_detail", ""):
                reason.setToolTip(goal.reason_detail)
            layout.addWidget(reason)
        if any(row.previous_attested for row in goal.criteria):
            layout.addWidget(_label(
                "上次核对已留在记录里；续作产生了新结果，这一项需要重新核对。", self))
        waiting = [row.statement for row in goal.criteria if row.waiting_for_user]
        summary = _label("待你核对：" + "；".join(waiting), self)
        layout.addWidget(summary)
        disclosure = action_button("展开判据", parent=self)
        disclosure.setCheckable(True)
        disclosure.setAccessibleDescription(f"{goal.objective}，共 {len(goal.criteria)} 项判据")
        actions = QHBoxLayout()
        if has_criteria:
            actions.addWidget(disclosure)
        else:
            # 没有判据就没有可展开的明细：不摆一枚点开只有空面的「展开判据」。
            disclosure.hide()
        actions.addStretch(1)
        layout.addLayout(actions)
        detail = ActivitySection(self)
        if has_detail:
            layout.addWidget(detail)
        self.disclosure = disclosure

        def set_expanded(checked):
            disclosure.setText("收起判据" if checked else "展开判据")
            disclosure.setAccessibleName(disclosure.text())
            summary.setVisible(bool(waiting) and not checked)
            detail.setVisible(has_detail and checked)

        disclosure.setChecked(expanded)
        set_expanded(expanded)
        disclosure.toggled.connect(set_expanded)
        can_resume = goal.status in RESUMABLE_STATUSES and not running and not at_limit
        if can_resume:
            actions.addWidget(self._row_button(
                "继续", partial(dispatch, "resume", goal.goal_id), self))
        if goal.status not in {"paused", "completed"}:
            actions.addWidget(self._row_button(
                "暂停", partial(dispatch, "stop", goal.goal_id), self))
        if can_resume:
            hint = _label(CONTINUE_HINT, self)
            anchor = layout.indexOf(detail)
            if anchor >= 0:
                layout.insertWidget(anchor, hint)
            else:
                layout.addWidget(hint)
        if waiting:
            detail.body.addWidget(_label(
                "人工核对 · 签认只记录本项说明，不算机器验证。继续会另开一轮，不代替签认。"
                if can_resume else "人工核对 · 签认只记录本项说明，不算机器验证。", detail))
        for row in sorted(goal.criteria, key=lambda item: not item.waiting_for_user):
            kind = f"[{row.kind}]"
            if goal.status == "waiting_review":
                kind = {"manual": "人工核对", "check": "机器检查", "artifact": "产物检查",
                        "rubric": "独立评审"}.get(row.kind, row.kind)
            detail.body.addWidget(_label(f"{kind} {row.statement} · {row.status_text}", detail))
            if row.evidence_ref:
                detail.body.addWidget(_label(f"核对凭据：{row.evidence_ref}", detail))
            if row.refusal:
                detail.body.addWidget(_label(row.refusal, detail))
            elif row.waiting_for_user:
                note = QLineEdit(detail)
                note.setAccessibleName(f"核对说明（必填）：{row.statement}")
                note.setObjectName("assistant-goal-note")
                note.setPlaceholderText(f"必填 · {goal_attest.NOTE_PLACEHOLDER}")
                line = QHBoxLayout()
                line.addWidget(note, 1)
                button = action_button("签认", primary=True, parent=detail)
                button.setAccessibleDescription(row.statement)
                button.setEnabled(False)
                button.setToolTip(goal_attest.confirmation_error(""))
                note.textChanged.connect(partial(self._validate_note, button))
                button.clicked.connect(partial(self._attest, dispatch, goal.goal_id,
                                               row.criterion_id, note))
                line.addWidget(button)
                detail.body.addLayout(line)
        if review:
            if goal.waiting_reason:
                reason = _label(goal.waiting_reason, detail)
                reason.setToolTip(getattr(goal, "reason_detail", ""))
                detail.body.addWidget(reason)
            detail.body.addWidget(_meta_label(status_line, detail))
            detail.body.addWidget(_meta_label(counts, detail))

    @staticmethod
    def _validate_note(button, text):
        error = goal_attest.confirmation_error(text)
        button.setEnabled(not error)
        button.setToolTip(error or goal_attest.MEANING_CAPTION)

    def _budget_action(self, goal, limit, dispatch) -> QWidget:
        """「加预算并继续」：金额由用户现填（无预填、无默认点数），走原地 resume。"""
        holder = QWidget(self)
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        used = compact_pair(limit.spent, limit.limit, separator="/")
        column.addWidget(_label(
            f"目标额度 · {limit.label}" + "已用 "
            + f"{used} {limit.unit}。"
            "追加后保留原判据和证据，额度足够时在当前对话继续。", holder))
        row = QWidget(holder)
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(6)
        amount = QLineEdit(row)
        amount.setObjectName("assistant-goal-budget-add")
        amount.setPlaceholderText(f"再加几{limit.unit}（正整数）")
        amount.setAccessibleName(f"追加{limit.label}")
        button = action_button(BUDGET_ADD_BUTTON, primary=True, parent=row)
        button.setEnabled(False)
        amount.textChanged.connect(
            lambda text: button.setEnabled(_positive_amount(text) is not None))
        button.clicked.connect(partial(dispatch, "extend", goal.goal_id, limit.add_key, amount))
        line.addWidget(amount, 1)
        line.addWidget(button, 0)
        column.addWidget(row)
        return holder

    def _add_verdicts(self, goal, layout) -> None:
        """独立评审的结论：三态一句 + 「缺什么材料」逐条（没有这条事实就一格都不加）。

        文案只复述引擎事件与记录里的东西（`goal_verdict` 负责翻译）：结论、一句话理由、
        unknown 时的材料缺口。老引擎/没有判定事件 ⇒ `row.verdict` 为空 ⇒ 这段不执行，
        卡片的旧样子逐字不变。
        """
        judged = tuple(row for row in goal.criteria if row.verdict)
        for row in judged:
            label = goal_verdict.VERDICT_LABELS.get(row.verdict, row.verdict)
            prefix = "完成判定" if len(judged) == 1 else f"完成判定（{row.criterion_id}）"
            caption = f"{prefix}：{label}"
            if row.verdict_reason:
                caption += f" — {row.verdict_reason}"
            line = _label(caption, self)
            if row.verdict_detail:
                line.setToolTip(f"引擎原文：{row.verdict_detail}")
            layout.addWidget(line)
            for gap in row.verdict_gaps:
                gap_line = _label(gap, self)
                if row.verdict_materials:
                    gap_line.setToolTip("这次评审读到的材料：" + "、".join(row.verdict_materials))
                layout.addWidget(gap_line)

    def caption_text(self) -> str:
        if self._running:
            caption = "正在执行"
        elif self._waiting:
            caption = self._waiting
        elif self._goal.status == "active" and getattr(self._goal, "exhausted_limits", ()):
            caption = "目标额度已用完"
        elif self._goal.status == "waiting_user" and not getattr(
                self._goal, "needs_attestation", False):
            caption = WAITING_ANSWER_TITLE
        else:
            caption = STATUS_TITLES.get(self._goal.status, "目标状态")
        return f"{caption}：{self._goal.objective}"

    @staticmethod
    def _attest(dispatch, goal_id, criterion_id, note):
        dispatch("attest", goal_id, criterion_id, note.text())

    @staticmethod
    def _row_button(text, callback, parent):
        button = action_button(text, parent=parent)
        button.clicked.connect(callback)
        return button


class GoalConversationCard(QWidget):
    updated = Signal()

    def __init__(self, connection, identity_source, parent=None, *, submit_continuation=None,
                 action_history=None):
        super().__init__(parent)
        self.setObjectName("assistant-goal-conversation")
        self._connection = connection
        self._identity_source = identity_source
        self._submit_continuation = submit_continuation
        self._action_history = action_history
        self._identity = {}
        self._conversation = None
        self._cards = ()
        self._rows = []
        self._running_goal = ""
        self._automatic = ()
        self._parked = ()
        self._busy = False
        #: 占着 `_busy` 的那一次动作（0 = 没有动作在飞）。回执带着自己那一次的记号回来，
        #: 只有"开始的就是它"才放得开：旧代次/旧动作的回执既不许替新动作收尾，也不许
        #: 让卡片在另一次点击的中间重新变可用。
        self._action_token = 0
        self._action_serial = 0
        #: 一次后台重读在飞（与"动作在飞"分开：重读不置灰、不吞点击）。
        self._loading = False
        #: 当前这次后台重读的票据（序号 + 代次 + 身份）；只有它自己的回执能清 loading、
        #: 渲染并放开卡面。会话/身份一变就作废，迟到的那条只能被丢掉。
        self._load_serial = 0
        self._load_ticket = None
        self._identity_key = None
        self._conversation_key = None
        #: 用户那一下正在走（`send_text` 里那条准备等待会嵌套跑事件循环）。
        #: 计深度而不是布尔：嵌套的那一下退栈时不许把外层还按着的那次点击说成"已结束"。
        self._dispatching = 0
        self._refresh_pending = False
        self._generation = 0
        self._deleted_scope = None
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._load)
        #: worker → GUI 的结局落点。属主是这只**跳板**，不是这张卡自己的信号：投递口
        #: (`qt_delivery.channel`) 会持有属主，属主是 QWidget 就等于把控件交回 worker
        #: 线程（`pet/qt_delivery.py` 记的那族）。卡没了跳板跟着没，投递口自己拒绝并留一句。
        self._port = offthread.ResultPort(self)
        self._port.posted.connect(self._on_outcome, Qt.ConnectionType.QueuedConnection)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = _GoalScroll(self)
        outer.addWidget(scroll)
        self._body = scroll.widget()
        layout = QVBoxLayout(self._body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self._notice = _label("", self._body)
        layout.addWidget(self._notice)
        self.hide()

    def refresh(self) -> None:
        """排队一次重读；同一身份下**不**置灰、**不**占 `_busy`。

        重读不是"你已受理了什么"：回合收口那一拍必然触发它，而屏上的按钮本来就可能比
        引擎慢一拍——一次点击作用的是引擎的当前事实（`submit` 按目标修订核一次、
        `attestManual` 按判据自己那一行核一次），不是这张卡上写着的字。所以可用性只由
        `_render` 按"动作在飞"和"读不出来"决定：一个真实在等你的验收，不该在重读窗口里
        看起来是死的（禁用控件连点击都收不到，那一拍就被静默吞掉了）。

        会话/身份变了则是另一回事：旧载入的票据先作废（旧回执不许再清 loading/渲染/启用），
        再立刻发起新身份的读取，不等旧回执回来。
        """
        if self._identity_is_stale():
            self._invalidate_identity()
        if self._busy or self._loading:
            self._refresh_pending = True
        else:
            self._refresh_timer.start(0)

    def _scope(self):
        from .ai_settings_entry import host_of

        lane = getattr(host_of(self), '_harness_lane', None)
        return lane.harness_session_id() if lane is not None else None

    def history_deleted(self, session_id):
        self._deleted_scope = session_id
        # 这一拍之后那条在飞的重读/动作已经无法再渲染（generation 变了）：放开它们，别让
        # "一次没人认领的回执"把卡片永久留在禁用态。迟到的那条回执凭记号认不出这一次
        # 动作，所以它既放不开、也重建不了任何东西。
        self._drop_tickets()
        self._refresh_pending = False
        self._refresh_timer.stop()
        self._identity = {}
        self._identity_key = None
        self._conversation = None
        self._conversation_key = None
        self._render(None, DELETED_GOAL_IDENTITY)

    def _load(self) -> None:
        if self._identity_is_stale():
            self._invalidate_identity()
        if self._loading:
            self._refresh_pending = True
            return
        if self._deleted_scope is not None and self._scope() == self._deleted_scope:
            self._load_ticket = None
            self._render(None, DELETED_GOAL_IDENTITY)
            return
        connection = self._connection()
        if connection is None:
            self._load_ticket = None
            self._conversation = None
            self._conversation_key = None
            self._render(None, "")
            return
        previous = getattr(self, "_link", None)
        previous_client = None
        if previous is not None:
            try:
                previous_client = previous.client()
            except Exception:  # noqa: BLE001 - 旧连接不可用也算换了连接
                previous_client = None
        self._link = connection
        if not self._capture_identity():
            return
        if (self._conversation is None
                or previous_client is not connection.client()
                or self._conversation_key != self._identity_key):
            if self._conversation is not None:
                # 旧对话还可能在 worker 里：给它一份自己的身份快照，不和新对话共用
                # 同一个可变字典。
                self._identity = dict(self._identity)
            self._conversation = GoalConversation(
                connection, attest_identity=self._identity)
            self._conversation_key = self._identity_key
        self._run(self._conversation.load, passive=True)

    def _identity_key_of(self, identity) -> tuple:
        scope = self._scope()
        fields = tuple(sorted((str(key), str(value))
                              for key, value in dict(identity or {}).items()))
        return (scope, fields)

    def _unavailable_identity_key(self, error) -> tuple:
        return (self._scope(), ("unavailable", str(error)))

    def _probe_identity_key(self, link) -> tuple:
        try:
            identity = self._identity_source(link)()
        except GoalIdentityUnavailable as error:
            return self._unavailable_identity_key(error)
        return self._identity_key_of(identity)

    def _identity_is_stale(self) -> bool:
        """现在读到的身份/会话还和卡上记的那一份一致吗（读不到身份也算换了）。"""
        target = self._identity_key
        if target is None and self._load_ticket is not None:
            target = self._load_ticket.identity
        if target is None:
            return False
        link = getattr(self, "_link", None)
        if link is None:
            return False
        return self._probe_identity_key(link) != target

    def _drop_tickets(self) -> None:
        """旧代次的读写不再是当前事实：作废票据、放开它们占着的状态。"""
        self._generation += 1
        self._load_ticket = None
        self._loading = False
        self._busy = False
        self._action_token = 0

    def _invalidate_identity(self) -> None:
        """会话/身份换了：旧票据全部作废，等新身份重读回来才重新渲染/启用。"""
        self._drop_tickets()
        self._refresh_pending = False
        self._identity = {}
        self._identity_key = None
        self._conversation = None
        self._conversation_key = None
        self.setEnabled(False)

    def _capture_identity(self) -> bool:
        previous = self._identity_key
        try:
            identity = self._identity_source(self._link)()
        except GoalIdentityUnavailable as error:
            key = self._unavailable_identity_key(error)
            if previous is not None and key != previous:
                self._drop_tickets()
            self._identity = {}
            self._identity_key = key
            self._load_ticket = None
            self._loading = False
            self._conversation = None
            self._conversation_key = None
            self._refresh_pending = False
            self._render(None, str(error))
            return False
        key = self._identity_key_of(identity)
        if previous is not None and key != previous:
            self._drop_tickets()
        self._identity.clear()
        self._identity.update(identity)
        self._identity_key = key
        return True

    def _run(self, call, *, passive=False) -> None:
        """跑一次读写；`passive` 是后台重读，**不**置灰、也**不**占 `_busy`。

        重读占住 `_busy` 就是把"卡上有新事实要读"当成"你的点击已经被受理"：回合收口
        那一拍必然触发一次重读，人此刻点「签认」既点不到（整卡被禁用）又会被 `_dispatch`
        吞掉（`_busy` 挡回），于是一个真实在等你的验收状态看起来像死的。置灰只属于动作。
        """
        # worker 只拿这次调用、一份纯数据和投递口：**不**把卡上的绑定方法交给它。
        port = self._port.port()
        if passive:
            self._load_serial += 1
            ticket = _LoadTicket(self._load_serial, self._generation, self._identity_key)
            self._load_ticket = ticket
            self._loading = True
            run_action(call, partial(_post_outcome, port, LOADED, ticket.generation,
                                     ticket.serial, "", identity=ticket.identity))
            return
        token = self._begin_action()
        run_action(call, partial(_post_outcome, port, FINISHED, self._generation, token, ""))

    def _begin_action(self) -> int:
        """用户那一下被受理：立刻禁用，并给这一次动作一个只有它自己认得的记号。"""
        self._action_serial += 1
        self._action_token = self._action_serial
        self._busy = True
        self.setEnabled(False)
        return self._action_token

    def _end_action(self, token) -> None:
        """这一次动作的收尾：只放开它自己占的那一份。

        旧代次（删了历史）或旧动作的回执到这里什么都不改——否则迟到的那一条会把**新**
        一次点击刚按下的禁用状态放开，同一下手势就变得像"又可以点了"。
        """
        if self._busy and token == self._action_token:
            self._busy = False
            self._action_token = 0

    def _on_outcome(self, outcome) -> None:
        """GUI 线程：一次结局到了。跳板只带纯数据，代次 / 记号在这里才和卡上的状态对。

        三条路各有各的收尾：重读不替一个还在飞的动作做收尾（`_end_action`），动作按自己
        的记号放开自己占的那一份，加预算成功之后才提交续作。
        """
        if outcome.kind == LOADED:
            self._apply_loaded(outcome.generation, outcome.token, outcome.identity,
                               outcome.result, outcome.error)
        elif outcome.kind == EXTENDED:
            self._apply_extended(outcome.generation, outcome.token, outcome.goal_id,
                                 outcome.result, outcome.error)
        elif outcome.kind == FINISHED:
            self._apply_result(outcome.generation, outcome.token, outcome.result, outcome.error)
        else:
            log.warning("目标卡收到未知结局：%r", outcome.kind)

    def _apply_loaded(self, generation, token, identity, result, error):
        # 只有当前这张票据能清 loading / 渲染 / 放开动作：旧会话/旧身份的迟到回执连
        # `_loading` 都不许碰（它此刻属于新的那次重读）。
        ticket = self._load_ticket
        if (ticket is None or ticket.serial != token
                or ticket.generation != generation or ticket.identity != identity
                or generation != self._generation or identity != self._identity_key):
            return
        if self._identity_is_stale():
            self._invalidate_identity()
            self.refresh()
            return
        self._load_ticket = None
        self._loading = False
        self._render(result, error)

    def _apply_extended(self, generation, token, goal_id, result, error):
        """加预算成功之后才提交续作：同一目标、同一批证据，只是额度变了。"""
        self._end_action(token)
        if generation != self._generation:
            return
        if error or not result:
            reason = error or (self._conversation.last_reason()
                               if self._conversation is not None else "")
            self._notice.setText(reason or "没能加预算。")
            self._notice.setVisible(True)
            self.refresh()
            return
        goal = (self._conversation.continuation(goal_id)
                if self._conversation is not None else None)
        if goal is None or self._submit_continuation is None:
            self.refresh()
            return
        if goal.exhausted_limits():
            # 还有另一档显式上限没解除：这一次加的钱不解决它，提交只会被引擎拒。
            # 刷新后卡片会把那一档的动作摆出来，由用户再决定。
            self.refresh()
            return
        connection = self._connection()
        if connection is None or self._link.client() is not connection.client():
            self.refresh()
            return
        ok, reason = self._submit_continuation(connection, goal)
        self._notice.setText(reason)
        self._notice.setVisible(bool(reason))
        self.refresh()

    def _apply_result(self, generation, token, result, error):
        # 动作的收尾：`_end_action` 只放开这一次动作自己占的那一份，被动重读不许替它放。
        self._end_action(token)
        if generation == self._generation:
            self._render(result, error)

    def _dispatch(self, method, *args) -> None:
        """用户按下的那一下：整段包起来，别让一次重读在他的调用栈里换掉控件。"""
        self._dispatching += 1
        try:
            self._dispatch_action(method, args)
        finally:
            self._dispatching -= 1
            if not self._dispatching and self._refresh_pending:
                self._refresh_pending = False
                self.refresh()

    def _dispatch_action(self, method, args) -> None:
        controller = getattr(getattr(self._action_history, "panel", None), "goal_autocontinue", None)
        if method == "auto_stop":
            if controller is not None:
                controller.stop_goal(*args)
            return
        # 挡得住的只有"你自己那一下还没收尾"：排队等着的重读不是受理，它既不置灰也
        # 不吞点击（作用对象是引擎当前事实，不是这张旧卡上的字）。
        if self._busy or self._conversation is None:
            return
        connection = self._connection()
        if connection is None or self._link.client() is not connection.client():
            self.refresh()
            return
        if method == "extend":
            goal_id, add_key, amount_edit = args
            value = _positive_amount(amount_edit.text())
            if value is None:
                return
            token = self._begin_action()
            run_action(partial(self._conversation.resume, goal_id,
                               budget_add={add_key: value}),
                       partial(_post_outcome, self._port.port(), EXTENDED,
                               self._generation, token, goal_id))
            return
        if method == "resume":
            goal = self._conversation.continuation(*args)
            if goal is None or self._submit_continuation is None:
                return
            if not self._capture_identity():
                return
            ok, reason = self._submit_continuation(connection, goal)
            self._notice.setText(reason)
            self._notice.setVisible(bool(reason))
            if ok:
                # 这一下已经受理：先收起卡片，同一次点击的第二下落不进来；接着的那次重读
                # 自己**不**置灰，回执回来（`_render`）才恢复可用。
                self.setEnabled(False)
                self.refresh()
            return
        if method == "stop" and controller is not None:
            controller.pause_goal(*args)
        if not self._capture_identity():
            return
        call = partial(getattr(self._conversation, method), *args)
        if self._action_history is not None:
            call = self._action_history.bind(call, dict(self._identity), method,
                                             self._conversation.continuation(args[0]), args[1:])
        self._run(call)

    def _render(self, result, error) -> None:
        if self._dispatching:
            # 用户那一下还没走完（提交回合时 `send_text` 会嵌套跑事件循环）：不在他的调用
            # 栈里重建行。重建会把正在点的按钮连同半填好的输入一起换掉，看起来就是
            # "点下去的一瞬间卡片自己变了"。这一次重读改由 `_dispatch` 收尾时补跑。
            self._refresh_pending = True
            return
        if self._action_history is not None:
            result = self._action_history.finish(result)
        conversation = self._conversation
        cards = conversation.cards() if conversation is not None and not error else ()
        problem = error or (conversation.problem() if conversation is not None else "")
        if problem:
            log.info("对话目标读取失败：%s", problem)
        panel = getattr(self._action_history, "panel", None)
        lane = getattr(panel, "_harness_lane", None)
        turn = getattr(lane, "turn", None) if getattr(panel, "_busy", False) else None
        submission = getattr(turn, "submission", None)
        payload = submission.payload if submission is not None else {}
        running_goal = (payload.get("goalContinuation") or {}).get("goalId", "")
        controller = getattr(panel, "goal_autocontinue", None)
        automatic = tuple(controller.status(card.goal_id) if controller is not None else None
                          for card in cards)
        parked = tuple(controller.parked_state(card.goal_id) if controller is not None else ""
                       for card in cards)
        if (cards, running_goal, automatic, parked) != (
                self._cards, self._running_goal, self._automatic, self._parked):
            expanded = {card.goal_id for card, row in zip(self._cards, self._rows)
                        if row.disclosure.isChecked()}
            for row in self._rows:
                self._body.layout().removeWidget(row)
                row.hide()
                row.deleteLater()
            self._rows = [_GoalRow(card, self._dispatch, expanded=card.goal_id in expanded,
                                   running=card.goal_id == running_goal, automatic=state,
                                   waiting=waiting, parent=self._body)
                          for card, state, waiting in zip(cards, automatic, parked)]
            for index, row in enumerate(self._rows):
                self._body.layout().insertWidget(index, row)
                row.show()
            self._cards = cards
            self._running_goal = running_goal
            self._automatic = automatic
            self._parked = parked
        notice = problem or (conversation.last_reason() if isinstance(result, bool) else "")
        self._notice.setText(notice)
        self._notice.setVisible(bool(notice))
        # 可用性只看这两件事：读不出来（这一下点了也没用）和"你自己那一下在飞"。
        # 被动重读不在里面——它读的是引擎事实，而这卡片本来就允许慢一拍。
        self.setEnabled(not problem and not self._busy)
        self.setVisible(bool(cards or notice))
        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh()
        self.updated.emit()
