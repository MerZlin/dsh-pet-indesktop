# -*- coding: utf-8 -*-
"""`question.request` 的界面件：**Harness 提问**那张卡，以及它与 `question.respond` 的接线。

## 与 `assistant/ask_card.py` 的分工

那个文件是产品内**回合内核**（`pet/chat/agent_ask.py`）的卡：模型在本地回合里卡住时问一句，
票据在面板里。这张卡是另一件事：Harness 侧模型调 `user.ask` 工具，问题变成 JSON-RPC 的
`question.request` 通知，答案是 `question.respond` ——**权威在 Rust**（两条 durable 事件
`question_pending` / `question_answered`），本模块只负责把那一问画出来、把你说的那句话原样
送回去。

两者不共用一张卡，是刻意的：一张卡的存活期由**谁在等**决定，而这两个等待者不是同一个。
共用会让"这一问结束了吗"出现两个答案。

## 三条纪律

① **卡不持票、不等、不收口。** 用户点了就发 :attr:`QuestionCard.answered` / 没点就
   :attr:`QuestionCard.dismissed`，收口（写事件、结束等待）全在 Rust 侧。卡自己记一份
   状态，就会出现"卡说答完了、回合还在等"。
② **同一问只有一张卡。** 身份是 `questionId`：重连后服务端会**用同一个 id 重投**同一张
   卡（`question_pending` 是权威），所以 :class:`QuestionCardHost` 按 id 复用已有的卡——
   新建一张就等于让同一个人回答同一个问题两次。
③ **答案原样送回去。** 不裁、不折叠、不改写成"同意"。那一句话是用户说的，它是不是
   授权由执行层判断，界面不做这种解释（`question.respond` 里根本没有"批准"这个字段）。

## 撤回与失效

`expiresAt` 到了、回合被取消、或服务端说这一问不 pending 了，卡都要变成"这一问已经
结束"的样子并且**不能再发答复**——留一个还能点的按钮，等于让用户对着一轮已经结束的
回合说话。
"""
from __future__ import annotations

import datetime as _datetime
import inspect
import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontMetrics, QTextLayout, QTextOption
from PySide6.QtWidgets import QPushButton, QSizePolicy, QVBoxLayout, QWidget

from ..assistant.decision_dock import ACTION_HEIGHT, DecisionCard, action_button
from ..assistant.status_glyph import STATE_DONE, STATE_RUNNING, STATE_STOPPED

#: QSS 里认的 objectName（与 `assistant_styles.qss` 的既有一组同名风格保持同一套语言）。
CARD_OBJECT = "harness-question-card"
QUESTION_OBJECT = "harness-question-text"
HINT_OBJECT = "harness-question-hint"
OPTION_OBJECT = "harness-question-option"
SKIP_OBJECT = "harness-question-skip"
#: 没有预定答案时的次动作（跳过，等到期由模型按自己的判断继续）。
SKIP_TEXT = "先不回答"
#: 有预定答案时的次动作：点它就是**你**选了那个答案，立刻继续（不是超时）。
CONTINUE_TEXT = "按默认继续"
#: 窄宽时选项的**整宽竖排**容器（与右端那一行是同一批按钮，只是换个摆法）。
OPTIONS_OBJECT = "harness-question-options"
#: 竖排行之间的间距（与旧 ask 卡同一套）。
STACKED_GAP = 6
#: 右端一行里按钮之间的间距（`DecisionCard.actions` 用的是 8）。
ROW_GAP = 8

#: 竖排选项的 QSS 内距与描边：`assistant_styles.qss` 的
#: `QPushButton#harness-question-option[stacked="true"]` 写的是 `padding: 5px 12px` + 1px
#: 边框。折行高度与折行宽度就按这三个数算——`tests/test_question_card.py` 直接读那张表
#: 核对这三个数，改了 QSS 忘了改这里会先红（同一件事只有一处真值）。
STACKED_PAD_X = 12
STACKED_PAD_Y = 5
STACKED_BORDER = 1

#: 折行时每行至少要留出的宽度（再窄就不是"读得清"而是一列字）。
STACKED_MIN_INNER = 48


def wrapped_lines(text: str, font, width: int) -> list[str]:
    """按 **Qt 自己的断行规则**把一句话折成若干行（不 elide、不缩字号）。

    用 `QTextLayout` 而不是自己按字数切：中英混排、标点避头、URL 这些规则 Qt 已经写
    在里面了，自己切会在 `report.md` 这类词中间断开，也会把句号留到下一行开头。
    """
    body = str(text or "")
    if width <= 0 or not body:
        return [body]
    if "\n" in body:
        return [line for part in body.split("\n") for line in wrapped_lines(part, font, width)]
    # QTextLine 的位置以 UTF-16 码元计，直接切 Python 字符串会在非 BMP 字符后错位。
    encoded = body.encode("utf-16-le")
    layout = QTextLayout(body, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    layout.beginLayout()
    lines: list[str] = []
    try:
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(int(width))
            start = line.textStart()
            end = start + line.textLength()
            lines.append(encoded[2 * start:2 * end].decode("utf-16-le"))
    finally:
        layout.endLayout()
    return lines or [body]


def wrap_option(button: QPushButton, width: int) -> None:
    """两种问题卡共用整宽选项。Qt 把单个 & 当快捷键，显示层须转义。"""
    inner = max(STACKED_MIN_INNER, width - 2 * (STACKED_PAD_X + STACKED_BORDER))
    lines = wrapped_lines(button.property("optionText"), button.font(), inner)
    button.setText("\n".join(lines).replace("&", "&&"))
    height = len(lines) * button.fontMetrics().lineSpacing() + 2 * (STACKED_PAD_Y + STACKED_BORDER)
    button.setFixedHeight(max(ACTION_HEIGHT, height))

#: 小类目：还在等 / 已经答过 / 已经结束（收口之后仍留在原处，供回看）
#: 等待中那一格与决策坞另外三张卡同一套词：小类目一律「需要 X」。
KICKER_WAITING = "需要回答"
KICKER_ANSWERED = "已回答"
KICKER_CLOSED = "已结束"

#: `question.respond` 的 RPC 名（与 `contracts/ipc.schema.json` 的 methodName 目录一致）。
METHOD_RESPOND = "question.respond"

#: 通知方法名（服务端 → 客户端）。
NOTIFY_METHOD = "question.request"

#: 卡的五种收尾，与 Rust `QuestionStatus` 逐字相同（`reused` 是"这一问本轮已经答过"）。
STATUS_ANSWERED = "answered"
STATUS_REUSED = "reused"
STATUS_UNAVAILABLE = "unavailable"
STATUS_EXPIRED = "expired"
STATUS_CANCELLED = "cancelled"

#: 没人回答的三种，各自一句**事实**（不是"失败"）：三种原因用户能做的事不一样。
UNANSWERED_TEXTS = {
    STATUS_UNAVAILABLE: "这一轮没人能回答（没有界面或已经断开），模型按它自己声明的默认继续",
    STATUS_EXPIRED: "没等到回答（时间到了），模型按它自己声明的默认继续",
    STATUS_CANCELLED: "这一轮停了，问题不用再答",
}

#: 有人回答之后卡上那一句。`reused` 说的是实话：这一问本轮已经答过，没有问你第二次。
ANSWERED_TEXTS = {
    STATUS_ANSWERED: "已回答",
    STATUS_REUSED: "这一问本轮之前已经答过，回答沿用了那一次",
}

#: 问题正文的上限（与 Rust `QUESTION_MAX_CHARS` 同一个数）。超了不截断：截一半的问题
#: 是另一个问题，卡上会明确说"这一问显示不下"。
QUESTION_MAX_CHARS = 2000


def deadline_seconds(expires_at: str, now=None) -> Optional[float]:
    """`expiresAt` → 还剩多少秒；`None` ＝ 这一问没写截止时间（不知道就不编一个数）。

    两种"不知道"都返回 `None`：字段空着、或者这个时间戳读不懂。已经到点的返回 `0.0`
    ——那是**知道**了且已经过点，两者在界面上要说不同的话（"还在等你" vs "早就过点了"）。
    """
    raw = str(expires_at or "").strip()
    if not raw:
        return None
    try:
        stamp = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        deadline = _datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=_datetime.timezone.utc)
    moment = now or _datetime.datetime.now(_datetime.timezone.utc)
    return max(0.0, (deadline - moment).total_seconds())


@dataclass(frozen=True)
class QuestionPrompt:
    """一条 `question.request` 通知里，界面需要的那几项。

    `identity` 原样保留：答复必须带着**卡自己**的作用域（session/branch/turn/operation/
    request），不能拿当前窗口的回合去猜——两宠同时问的时候，猜错就是把答案给了别人。
    """

    question_id: str
    question_revision: int
    identity: Mapping[str, Any]
    question: str
    options: tuple[str, ...] = ()
    default_answer: str = ""
    expires_at: str = ""
    operation_id: str = ""
    request_id: str = ""

    @classmethod
    def from_notification(cls, params: Mapping[str, Any]) -> Optional["QuestionPrompt"]:
        """通知参数 → 卡；形状不对返回 `None`（**不**编一个空问题出来）。"""
        if not isinstance(params, Mapping):
            return None
        question_id = str(params.get("questionId") or "").strip()
        question = str(params.get("question") or "").strip()
        if not question_id or not question:
            return None
        options: list[str] = []
        for option in params.get("options") or ():
            text = str(option or "")
            if text.strip() and text not in options:
                options.append(text)
        identity = params.get("identity")
        return cls(
            question_id=question_id,
            question_revision=int(params.get("questionRevision") or 1),
            identity=dict(identity) if isinstance(identity, Mapping) else {},
            question=question,
            options=tuple(options),
            default_answer=str(params.get("defaultAnswer") or ""),
            expires_at=str(params.get("expiresAt") or ""),
            operation_id=str(params.get("operationId") or ""),
            request_id=str(params.get("requestId") or ""),
        )

    def respond_params(self, answer: str) -> dict:
        """`question.respond` 的参数：**全身份** + revision + 用户原话。

        身份取的是这张卡自己的作用域；`questionRevision` 是卡上那一版——服务端拿它做
        比较交换，名字对不上的一条答复不会把真正的等待者作废。

        `requestId` 必须**补进** `identity`：线上 `question.request` 把它放在同一帧的
        兄弟字段上（`params.requestId`），而服务端要求 `identity.requestId` 逐项等于这一问
        的 requestId（`server.rs::question_scope_fault`）——照抄帧里的 identity 会被
        `-32042 not_attached` 拒掉，用户以为答完了而回合还在等。
        """
        identity = dict(self.identity)
        if self.request_id:
            identity["requestId"] = self.request_id
        return {
            "identity": identity,
            "questionId": self.question_id,
            "questionRevision": self.question_revision,
            "answer": str(answer),
        }

    def too_long(self) -> bool:
        return len(self.question) > QUESTION_MAX_CHARS


@dataclass(frozen=True)
class AnswerOrigin:
    """一次答复的来源与提交现场：卡片选项（card）或输入框（input）。

    输入框来源携带提交时的文档 revision、编辑归属 owner 与 composer epoch，
    成功回执只在现场未变时清输入框；卡片来源一律不碰输入框/草稿。
    """

    source: str = "card"
    revision: Optional[int] = None
    owner: Any = None
    epoch: Optional[int] = None
    raw_text: str = ""


class QuestionCard(DecisionCard):
    """一张"需要回答"的卡（**决策面骨架**）：小类目 → 16/500 问句 → 提示 → 右端动作。

    它只发信号，不等、不写、不收口。视觉上与审批卡同一张纸：`FIELD` 面、1px `LINE`、
    20px 圆角、16/12 内距；动作区在右端，`先不回答`（次动作，安全侧）在选项的左边。

    **选项是响应式的**（2026-11-21 窄窗复核）：宽度够就排在右端一行；一行放不下时，同一批
    按钮改到问句下方的整宽竖排行（视觉同旧 `ask` 卡，`stacked=true`）。不 elide、不缩字号：
    选项原文与"默认那一项是唯一 primary"这两条一个字都不变。
    """

    #: 用户选了/输入了一句回答：(questionId, questionRevision, 原文)。
    answered = Signal(str, int, str)
    #: 用户选择"先不回答"：(questionId)。
    dismissed = Signal(str)

    def __init__(self, prompt: QuestionPrompt, parent: Optional[QWidget] = None) -> None:
        body_text = (prompt.question if not prompt.too_long()
                     else "问题太长，可以按默认回答继续，或让模型换个问法。")
        super().__init__(parent, kicker=KICKER_WAITING, question=body_text,
                         glyph_state=STATE_RUNNING)
        self._prompt = prompt
        self._status = ""
        self._answered_text = ""
        self._send_failed = False
        self._send_failure_note = ""
        self._pending = False
        self._answer_origin: Optional[AnswerOrigin] = None
        # 卡面走统一骨架的 objectName（QSS 只认 `#assistant-decision-card` 一处）；
        # 旧名 `harness-question-card` 保留成常量与动态属性，外部按它找卡的老路径不破。
        self.setProperty("legacyObjectName", CARD_OBJECT)

        #: 选项按钮的池子（顺序 = 内核给的选项顺序；测试与证据脚本按它读/点）
        #:
        #: **主色只给「默认继续」那一项**（`defaultAnswer`）；其余一律 secondary
        #: （ops5.5 复核 ⑩：改前每一项都是实心主色，一排实心块让主次读不出来）。
        #: 默认答案这件事仍然写在卡上（`refresh_wait_hint` 那句「未答时按「X」继续」），
        #: 不靠颜色独自承担。
        self._options = []
        for option in prompt.options:
            primary = bool(prompt.default_answer) and option == prompt.default_answer
            button = action_button(option.replace("&", "&&"), primary=primary, parent=self)
            button.setAccessibleName(option)
            button.setObjectName(OPTION_OBJECT)
            button.setProperty("primary", primary)
            #: 选项原文（竖排折行会把按钮的显示文字拆成多行，原文存这里：
            #: `option_labels()` 与 `_answer` 读的永远是用户看到的**那一整句**）
            button.setProperty("optionText", option)
            button.clicked.connect(lambda _checked=False, text=option: self._answer(text))
            self._options.append(button)
        #: 窄宽时的整宽竖排行（问句与提示之间）。默认空着；`_relayout_options` 决定用哪种。
        self._options_box = QWidget(self)
        self._options_box.setObjectName(OPTIONS_OBJECT)
        self._options_layout = QVBoxLayout(self._options_box)
        self._options_layout.setContentsMargins(0, 2, 0, 2)
        self._options_layout.setSpacing(STACKED_GAP)
        self._options_box.hide()
        self._stacked = False
        #: 折行时用的宽度（行式时为 0）：同一档宽度不必重复折行
        self._stacked_width = 0
        #: 每枚按钮"除文字之外"的横向开销（内距 + 边框 + 最小宽），行式时量一次
        self._chrome_width: dict[QPushButton, int] = {}
        self.add_body(self._options_box)
        # 有预定答案时，次动作是"按这个答案继续"——一次真实的用户选择，走既有的
        # `answered` → `question.respond`；没有预定答案时才退回"跳过、等到期"。
        #
        # 但默认答案**已经是选项里的那一项**时不再摆「按默认继续」：那枚选项按钮自己
        # 写着这个答案（实心主色），再给一枚发同一个 `question.respond`、同一个答案的
        # 按钮，是同一句话在 20px 内出现两次，而且把安全侧（「先不回答」）挤掉了——
        # 那一档于是没有任何"我不选"的出口。这时次动作回到「先不回答」。
        carries_default = bool(prompt.default_answer) and (
            prompt.default_answer not in prompt.options)
        self._skip = action_button(
            CONTINUE_TEXT if carries_default else SKIP_TEXT, parent=self)
        self._skip.setObjectName(SKIP_OBJECT)
        if carries_default:
            self._skip.setToolTip(
                f"按「{prompt.default_answer}」回答并立刻继续——这是你选的，不是超时；"
                "想换个答案就直接点上面的选项或自己打字")
            self._skip.clicked.connect(self._continue_with_default)
        else:
            self._skip.setToolTip(
                "这一问跳过去：不发答复，到截止时间后模型按它自己的判断继续")
            self._skip.clicked.connect(self._dismiss)
        # 右端次序 = [次动作(先不回答)] [选项…]；安全侧永远在最左。
        self.add_action(self._skip)
        for button in self._options:
            self.add_action(button)
        for button in (*self._options, self._skip):
            button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        for button in self._options:
            # 只给选项回填"全文即提示"；次动作那句是解释（跳过等到期 / 按默认继续），
            # 用按钮自己的文字覆盖它，等于把唯一的说明擦掉。
            button.setToolTip(self._full_text(button))
        self._relayout_options()
        self.refresh_wait_hint()

    # ------------------------------------------------------- 选项的两种摆法（响应式）
    def _full_text(self, button: QPushButton) -> str:
        """一枚按钮要显示的**原文**（折行只改显示，原文这里读）。"""
        stored = button.property("optionText")
        return str(stored) if stored else button.text()

    def _row_width(self, button: QPushButton) -> int:
        """这一枚按钮在**一行**里要占多宽。

        折行之后不能再读 `sizeHint().width()`：那是最长那一行，会比原文窄一大截，
        于是"放得下"的判据会在同一档宽度上翻来覆去（先竖排、下一拍又摊回一行）。
        所以宽度按**原文的字体度量**算，加上行式时量到并记住的那一圈开销。
        """
        text = self._full_text(button)
        metrics = QFontMetrics(button.font())
        if not self._stacked:
            self._chrome_width[button] = (button.sizeHint().width()
                                          - metrics.horizontalAdvance(text))
        return metrics.horizontalAdvance(text) + self._chrome_width.get(button, 0)

    def _row_needs_width(self) -> int:
        """右端一行要多少像素：所有按钮的自然宽度 + 间距（含「先不回答」）。"""
        buttons = (*self._options, self._skip)
        if not buttons:
            return 0
        return sum(self._row_width(button) for button in buttons) + ROW_GAP * len(buttons)

    def _unwrap_stacked(self, button: QPushButton) -> None:
        """摊回一行：显示文字复原成原文，高度回到 28（既有字段阶梯）。"""
        text = self._full_text(button).replace("&", "&&")
        if button.text() != text:
            button.setText(text)
        button.setFixedHeight(ACTION_HEIGHT)

    def _relayout_options(self) -> None:
        """宽度够就右端一行；不够就**整宽竖排**（同一批按钮，不重造控件）。

        为什么不是 elide/缩字号：选项原文是用户要读、要点的东西，截一半等于换了一个选项；
        缩字号则在最该读清的地方把字变小。窄宽下改成整宽竖排行（旧 ask 卡那一套），原文
        与「默认那一项是 primary」都不变，折行按内容增高，全文不需要悬浮提示就能读完。
        """
        margins = self.layout().contentsMargins()
        available = self.contentsRect().width() - margins.left() - margins.right()
        if available <= 0 or not self._options:
            return
        stacked = self._row_needs_width() > available or any("\n" in s for s in self._prompt.options)
        if (stacked == self._stacked
                and self._options_layout.count() == (len(self._options) if stacked else 0)
                and (not stacked or self._stacked_width == available)):
            return
        self._stacked = stacked
        self._stacked_width = available if stacked else 0
        for button in self._options:
            if stacked:
                self.actions.removeWidget(button)
                self._options_layout.addWidget(button)
                # `Ignored`：极长文案不许把卡片（乃至窗口）横向顶宽；全文由折行给。
                button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            else:
                self._options_layout.removeWidget(button)
                self.actions.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
                button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
                self._unwrap_stacked(button)
            button.setProperty("stacked", stacked)
            button.style().unpolish(button)
            button.style().polish(button)
            if stacked:
                wrap_option(button, available)
            button.updateGeometry()
            if self.can_answer:
                button.show()
        self._options_box.setVisible(bool(stacked) and not self._status)
        self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._relayout_options()

    # ---------------------------------------------------------------- 读
    @property
    def prompt(self) -> QuestionPrompt:
        return self._prompt

    @property
    def question_id(self) -> str:
        return self._prompt.question_id

    @property
    def status(self) -> str:
        """空串 = 还在等；其余是 `answered` / `reused` / `unavailable` / … 之一。"""
        return self._status

    @property
    def can_answer(self) -> bool:
        """还能不能回答。已收口或正在发送回执的卡都不许再发（对着死回合/重复点击说话）。"""
        return self._status == "" and not self._pending

    @property
    def is_pending(self) -> bool:
        """答复已经交给后台 RPC、回执还没回来（按钮已锁，重复点击不会重发）。"""
        return self._pending

    def answer_text(self) -> str:
        return self._answered_text

    def wait_seconds(self, now=None) -> Optional[float]:
        """这一问还要等多久（秒）；`None` ＝ 没写截止时间（不知道就不编数）。"""
        return deadline_seconds(self._prompt.expires_at, now=now)

    def hint_text(self) -> str:
        """卡底那一句（提示，或收口之后的那句事实）。"""
        return self.hint_label.text()

    def question_body(self) -> str:
        """卡上显示的那一段正文（问题本身，或"显示不下"那一句）。"""
        return self.question_label.text()

    def option_labels(self) -> Iterable[str]:
        """选项**原文**（竖排折行只改显示文字，这里读的是用户看到的那一整句）。"""
        return tuple(
            self._full_text(button) for button in self.findChildren(QPushButton)
            if button.objectName() == OPTION_OBJECT
        )

    # ---------------------------------------------------------------- 写（只改这张卡的显示）
    def conclude(self, status: str, answer: str = "", reason: str = "") -> None:
        """把卡收口成"已经结束"的样子。收口是**服务端**的决定，这里只是照它显示。

        幂等：同一状态重复到达不改变已显示的那句话（重连重投会重复到达）。收口**不**
        销毁卡：答过的内容留在原处读得出来（历史证据不悄悄丢）。
        """
        status = str(status or "")
        if status not in (
            STATUS_ANSWERED, STATUS_REUSED, STATUS_UNAVAILABLE, STATUS_EXPIRED,
            STATUS_CANCELLED,
        ):
            return
        self._status = status
        self._answered_text = str(answer or "")
        if status in ANSWERED_TEXTS:
            line = ANSWERED_TEXTS[status]
            if self._answered_text:
                line = f"{line}：{self._answered_text}"
            self.set_kicker(KICKER_ANSWERED)
            self.set_glyph(STATE_DONE)
        else:
            line = reason or UNANSWERED_TEXTS.get(status, "")
            if not reason and status in (STATUS_EXPIRED, STATUS_UNAVAILABLE):
                if self._prompt.default_answer:
                    line += f"：{self._prompt.default_answer}"
                elif status == STATUS_EXPIRED:
                    line = "没等到回答（时间到了），这一问已结束"
                else:
                    line = "这一轮没人能回答（没有界面或已经断开）"
            self.set_kicker(KICKER_CLOSED)
            self.set_glyph(STATE_STOPPED)
        self.set_hint(line)
        self.setToolTip(chr(10).join((self.question_label.text(), line)))
        self.setAccessibleDescription(line)
        self._pending = False
        for button in (*self._options, self._skip):
            button.setEnabled(False)
            button.hide()
        self._options_box.hide()
        self.live_changed.emit()

    def reopen(self) -> None:
        """权威重投同一问：把先前按未受理/过期收口的卡恢复成等待态。

        只由 :class:`QuestionCardHost` 在收到同一 ``questionId`` 的权威
        ``question.request`` 时调用；旧答复文字不保留，提示按当前期限重算。
        """
        self._status = ""
        self._answered_text = ""
        self._send_failed = False
        self._send_failure_note = ""
        self._pending = False
        self.set_kicker(KICKER_WAITING)
        self.set_glyph(STATE_RUNNING)
        for button in (*self._options, self._skip):
            button.setEnabled(True)
            button.show()
        self._options_box.setVisible(self._stacked)
        self.refresh_wait_hint()
        self.updateGeometry()
        self.live_changed.emit()

    # ---------------------------------------------------------------- 内部
    def _answer(self, text: str, *, origin: Optional[AnswerOrigin] = None) -> None:
        text = str(text or "")
        if not self.can_answer or self._pending or not text.strip():
            return
        self._answer_origin = origin if origin is not None else AnswerOrigin(source="card")
        try:
            self.answered.emit(
                self._prompt.question_id, self._prompt.question_revision, text)
        finally:
            self._answer_origin = None

    def _take_answer_origin(self) -> AnswerOrigin:
        origin, self._answer_origin = self._answer_origin, None
        return origin if origin is not None else AnswerOrigin(source="card")

    def _continue_with_default(self) -> None:
        """按预定答案继续（只在默认答案**不在选项里**时才挂在这枚次动作上）。"""
        if not self.can_answer or self._pending:
            return
        default = self._prompt.default_answer
        if not default.strip():
            self._dismiss()
            return
        self._answer(default)

    def _dismiss(self) -> None:
        if not self.can_answer or self._pending:
            return
        self.dismissed.emit(self._prompt.question_id)

    def begin_pending(self, answer: str = "") -> bool:
        """答复已进入后台 RPC：锁住按钮并显示 pending，直到回执落卡。"""
        if not self.can_answer or self._pending:
            return False
        self._pending = True
        self._send_failed = False
        for button in (*self._options, self._skip):
            button.setEnabled(False)
        self._set_pending_hint()
        self.live_changed.emit()
        return True

    def _set_pending_hint(self) -> None:
        wait = "正在发送答复…"
        if wait != self.hint_label.text():
            self.set_hint(wait)
            self.setToolTip(chr(10).join((self.question_label.text(), wait)))
            self.setAccessibleDescription(wait)

    def set_composer_target(self, current: bool) -> None:
        if self.property("otherQuestionFirst") != (not current):
            self.setProperty("otherQuestionFirst", not current)
            self.refresh_wait_hint()

    def refresh_wait_hint(self) -> None:
        if not self.can_answer:
            return
        if self._pending:
            self._set_pending_hint()
            return
        left = self.wait_seconds()
        other_first = self.property("otherQuestionFirst")
        if left is None:
            wait = "输入框仍回答第一问" if other_first else "也可以直接在输入框回答"
        elif left > 0:
            wait = f"最多等 {math.ceil(left)} 秒"
        else:
            wait = "已到截止时间"
        if self._prompt.default_answer:
            # 默认答案**已经是卡上的一个选项**时不再复述第三遍：那枚按钮本身就是实心主色
            # （`primary`），提示行再抄一遍答案，同一句话就在 20px 内出现两次（ops5.5 复核
            # P1③）。默认答案**不在选项里**时它只出现在这一行，那就必须原样写出来（否则
            # 用户看不到自己将被怎么答）。
            if self._prompt.default_answer in self._prompt.options:
                wait += " · 未答时按默认答案继续"
            else:
                wait += f" · 未答时按「{self._prompt.default_answer}」继续"
        elif left is not None and not other_first:
            wait += " · 可在输入框作答，截止后不再等候"
        if left is not None and other_first:
            wait += " · 输入框仍回答第一问"
        if self._send_failed:
            note = (self._send_failure_note
                    or "答复没发出去（连接断了），重新连接后再答一次。")
            wait = note + wait
        if wait != self.hint_label.text():
            self.set_hint(wait)
            self.setToolTip(chr(10).join((self.question_label.text(), wait)))
            self.setAccessibleDescription(wait)

    def show_send_failure(self, note: str = "") -> None:
        self._pending = False
        self._send_failed = True
        self._send_failure_note = str(note or "")
        if self.can_answer:
            for button in (*self._options, self._skip):
                button.setEnabled(True)
            self._options_box.setVisible(self._stacked)
        self.refresh_wait_hint()


class QuestionCardHost:
    """把"通知进 / 答复出"接起来，并保证**一问一张卡**。

    不是一个 `QWidget`：它只拥有卡与索引，放在哪个布局里由调用方决定（面板的骨架文件
    没有行数余量，卡自己必须在独立模块里）。

    `dispatch` 存在时，`question.respond` 在后台 worker 执行（`dispatch(method, params, done)`，
    `done(result, error)` 必须在 GUI 线程回调）；不给 `dispatch` 时保持同步调用，供只测
    卡片合同的直接调用方使用。无论哪条路，同一张卡在回执回来前都进入 pending，重复点击
    不会发第二次。
    """

    def __init__(self, send: Any, *, dispatch: Any = None, on_settled: Any = None) -> None:
        """`send(method, params)` 是发 RPC 的那个函数（`HarnessClient.call` 的形状）。"""
        self._send = send
        self._dispatch = dispatch
        self._on_settled = on_settled
        #: `questionId` → 卡。重连重投同一 id 时复用，不新建。
        self._cards: dict[str, QuestionCard] = {}
        #: 已经在本地收口过的状态：答复/跳过保持幂等；过期与未受理可由权威重投纠正。
        self._concluded: dict[str, str] = {}
        #: `questionId` → 当前在飞答复的令牌；迟到/被替换的回执对不上号就丢弃。
        self._attempts: dict[str, int] = {}
        self._serial = 0

    # ---------------------------------------------------------------- 接
    def card_for(self, params: Mapping[str, Any], *, parent: Optional[QWidget] = None) -> Optional[QuestionCard]:
        """通知 → 卡。形状不对返回 `None`；同一 id 返回**同一张**卡。"""
        prompt = QuestionPrompt.from_notification(params)
        if prompt is None:
            return None
        existing = self._cards.get(prompt.question_id)
        if existing is not None:
            conclusion = self._concluded.get(prompt.question_id)
            if (conclusion in (STATUS_EXPIRED, STATUS_UNAVAILABLE)
                    and not existing.can_answer):
                # 上一次只是本地按失败/过期收口；权威重投说这一问还在等，纠正回等待态。
                existing.reopen()
                self._concluded.pop(prompt.question_id, None)
            elif conclusion is not None and existing.can_answer:
                # 收口之后又来一条旧通知：它说的是过去的事，不许把卡重新打开。
                existing.conclude(conclusion)
            return existing
        card = QuestionCard(prompt, parent)
        card.answered.connect(self._on_answered)
        card.dismissed.connect(self._on_dismissed)
        self._cards[prompt.question_id] = card
        return card

    def card(self, question_id: str) -> Optional[QuestionCard]:
        return self._cards.get(question_id)

    def cards(self) -> tuple[QuestionCard, ...]:
        return tuple(self._cards.values())

    def close(self) -> None:
        """宿主收口：摘掉索引，迟到的回执不再碰任何卡。"""
        self._cards.clear()
        self._attempts.clear()
        self._concluded.clear()

    # ---------------------------------------------------------------- 发
    def _on_answered(self, question_id: str, revision: int, text: str) -> None:
        card = self._cards.get(question_id)
        if card is None or card.is_pending or not card.can_answer:
            return
        origin = card._take_answer_origin()
        params = card.prompt.respond_params(text)
        # revision 以卡为准；信号里那一个是同一份事实的第二份拼写，核对一下再用。
        params["questionRevision"] = int(revision)
        token = self._serial + 1
        self._serial = token
        self._attempts[question_id] = token
        if not card.begin_pending(text):
            self._attempts.pop(question_id, None)
            return

        def done(result, error) -> None:
            if self._attempts.get(question_id) != token:
                return
            if self._cards.get(question_id) is not card:
                return
            self._attempts.pop(question_id, None)
            self._finish(card, question_id, text, result, error)

        if self._dispatch is not None:
            try:
                self._dispatch_respond(params, done, origin)
            except Exception as exc:  # noqa: BLE001 - 派发失败按发送失败呈现
                done(None, exc)
            return
        try:
            result = self._send(METHOD_RESPOND, params)
        except Exception as exc:  # noqa: BLE001 - 发不出去就**不**把卡写成已答
            done(None, exc)
            return
        done(result, None)

    def _dispatch_respond(self, params, done, origin: AnswerOrigin) -> None:
        dispatch = self._dispatch
        try:
            parameters = inspect.signature(dispatch).parameters.values()
            accepts = any(
                parameter.name == "origin"
                or parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters)
        except (TypeError, ValueError):
            accepts = False
        if accepts:
            dispatch(METHOD_RESPOND, params, done, origin=origin)
        else:
            dispatch(METHOD_RESPOND, params, done)

    def _finish(self, card: QuestionCard, question_id: str, text: str,
                result, error) -> None:
        if error is not None:
            self._finish_error(card, question_id, text, error)
            return
        resolved = bool(getattr(result, "resolved", True))
        late = bool(getattr(result, "late", False))
        if not resolved or late:
            if late:
                # 服务端已按过期处理：不记用户原文为已答，后续权威重投可纠正。
                card.conclude(STATUS_EXPIRED)
                self._concluded[question_id] = STATUS_EXPIRED
                self._notify(question_id, STATUS_EXPIRED, "")
            else:
                card.conclude(
                    STATUS_UNAVAILABLE,
                    reason="答复没有被受理，模型没有收到这个答案",
                )
                self._concluded[question_id] = STATUS_UNAVAILABLE
                self._notify(question_id, STATUS_UNAVAILABLE, "")
            return
        card.conclude(STATUS_ANSWERED, text)
        self._concluded[question_id] = STATUS_ANSWERED
        self._notify(question_id, STATUS_ANSWERED, text)

    def _finish_error(self, card: QuestionCard, question_id: str, text: str,
                      error) -> None:
        from ..harness_client import HarnessRpcError, HarnessTimeout
        from ..harness_client.errors import RpcCode

        code = getattr(error, "rpc_code", None) if isinstance(error, HarnessRpcError) else None
        if code in (RpcCode.APPROVAL_EXPIRED, RpcCode.APPROVAL_ALREADY_RESOLVED):
            reason = "这一问已经结束或过期，服务端没有受理这次答复；模型按它自己的判断继续"
            card.conclude(STATUS_EXPIRED, reason=reason)
            self._concluded[question_id] = STATUS_EXPIRED
            self._notify(question_id, STATUS_EXPIRED, "")
            return
        if code in (RpcCode.NOT_ATTACHED, RpcCode.UNAUTHORIZED, RpcCode.PROTOCOL_VIOLATION):
            reason = "这次答复没有送到这一问（身份或版本对不上），服务端没有受理"
            card.conclude(STATUS_UNAVAILABLE, reason=reason)
            self._concluded[question_id] = STATUS_UNAVAILABLE
            self._notify(question_id, STATUS_UNAVAILABLE, "")
            return
        note = ""
        if isinstance(error, HarnessTimeout):
            note = "答复没发出去（等回执超时），可以再答一次。"
        card.show_send_failure(note)
        self._notify(question_id, "", text)

    def _notify(self, question_id: str, status: str, answer: str) -> None:
        callback = self._on_settled
        if callback is None:
            return
        try:
            callback(question_id, status, answer)
        except Exception:  # noqa: BLE001 - 旁路回调坏了不影响卡片状态
            pass

    def _on_dismissed(self, question_id: str) -> None:
        card = self._cards.get(question_id)
        if card is None or card.is_pending:
            return
        # 跳过不是"替用户答一句"：不发答复，等截止时间到、模型按声明默认继续。
        reason = "这一问跳过了，未发送回答"
        if card.prompt.default_answer:
            reason += f"，到期后按「{card.prompt.default_answer}」继续"
        card.conclude(STATUS_CANCELLED, reason=reason)
        self._concluded[question_id] = STATUS_CANCELLED
