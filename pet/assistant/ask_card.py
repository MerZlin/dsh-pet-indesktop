# -*- coding: utf-8 -*-
"""`ask_user` 的**界面件**：决策坞里的那张「需要回答」卡，以及原因码 → 人话。

内核（`pet/chat/agent_ask.py`）与工具（`agent_tools.ask_tool`）已经在上一批交付：
模型卡住时会问一句、有界地等一个回答、四种收尾（有人接 / 没人接 / 超时 / 被取消）。
但那次交付里**没有任何界面**——呈现器是 `None`，所以工具每次都返回 `ask_no_surface`。
这一层只做两件事：

* :class:`AskUserCard` —— 把 :class:`pet.chat.agent_ask.AskQuestion` 画成一张卡：
  正文 + 可点选项 + 「算了」+ 一句"也可以直接在下面输入框回答"。
  卡**不持票、不等、不收口**：用户点了就发信号，答复与关门全部由面板交给内核
  （票据的存活期必须与回合一致，卡自己记一份状态就会与内核各说一套）。
* :func:`code_text` / :func:`readable_step` —— 把九个原因码翻成一句中文。
  播报行（`pet/chat/agent_progress.py`）对未登记的码会**原样附上**，所以
  `ask_no_surface` 这种英文码本来是会直接上屏的；`pet/assistant/panel.py` 的
  `_on_activity` 在写进步骤行之前过一遍 :func:`readable_step`（与计划模式的
  `plan_mode.readable_step` 同一处、同一手法）。

**为什么单独一个模块**：`pet/assistant/panel.py` 已经 6584 行且没有行预算守卫，
而这张卡是自成一体的视觉物（一张卡 + 一组描边按钮 + 一句提示）。放进面板等于让
"改一行卡的排版"要在六千行里找位置。这里没有预算。

**四条视觉纪律**（沿用 A1–A3 / 计划卡的语言，`tests/test_assistant_visual_tokens.py`
用**同一份** QSS 判据守着：色值只取自色板、字号 ≥12、圆角只取既有档位）：

1. **浅底 + 细线，无整面色块、无阴影**：`theme.SIDEBAR_SOFT` 底 + 1px `BORDER` +
   `RADIUS_CARD`。不挂 `QGraphicsDropShadowEffect`（挂上去 = 任何子控件重绘都重渲
   整棵子树）。为什么不是纯白：它是一句**要你动手**的东西，白底会让它读起来像又一段
   正文；用既有色板里最浅的那一档就够区分，不必新造色、也不上告警色（提问不是错误）。
2. **只取既有令牌**：色值全部来自 `theme`，圆角来自 `RADIUS_CARD` / `RADIUS_FIELD`，
   字号不小于 12px，内容宽度受 `CONTENT_COLUMN_MAX` 那一列约束。
3. **零动画、零定时器**：卡不做任何动画，也不起定时器——**截止时间是面板的一个单发
   `QTimer`**（`panel._ask_timer`），不是这张卡在数秒。这样"谁在等"只有一处。
4. **按钮是描边不是实心**：选项不是主操作（主操作是"用户想好了说什么"），实心主色块
   会把六个选项变成一排告示牌。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..chat import agent_ask
from ..chat.question_card import wrap_option
from .decision_dock import DecisionCard, action_button
from .status_glyph import STATE_DONE, STATE_RUNNING, STATE_STOPPED

#: QSS 里认的几个 objectName（`assistant_styles.qss` 的「等你回答」段按它们取样式）。
CARD_OBJECT = "assistant-ask-card"
TITLE_OBJECT = "assistant-ask-title"
QUESTION_OBJECT = "assistant-ask-question"
HINT_OBJECT = "assistant-ask-hint"
OPTION_OBJECT = "assistant-ask-option"
SKIP_OBJECT = "assistant-ask-skip"

#: 一次提问的五种收尾（卡上会换成对应的一句**事实**，不是"成功/失败"这类判断）。
KIND_ANSWERED = "answered"
KIND_EXPIRED = "expired"
KIND_DISMISSED = "dismissed"
KIND_CANCELLED = "cancelled"
KIND_CLOSED = "closed"

#: 原因码 → 一句中文。**必须覆盖 `agent_ask` 里全部 `CODE_*`**
#: （`tests/test_assistant_ask_ui.py::test_every_reason_code_has_a_chinese_sentence`
#: 按模块常量逐个核对，漏一个就红）。
#:
#: 措辞纪律：说的是"发生了什么"，并且**可行动**——用户读完知道下一步该怎么办；
#: 不写"出错了""系统繁忙"这种既不说事实也不给下一步的话。
CODE_TEXTS = {
    agent_ask.CODE_NO_SURFACE: "没有能回答的地方，这一问没有弹出来",
    agent_ask.CODE_TIMEOUT: "没等到回答（时间到了）",
    agent_ask.CODE_PRESENT_FAILED: "问题卡片没能显示出来",
    agent_ask.CODE_SURFACE_CLOSED: "问题被撤下了，没拿到回答",
    agent_ask.CODE_TOO_MANY_PENDING: "同时在等回答的问题太多",
    agent_ask.CODE_QUESTION_TOO_LONG: "问题太长了，超过了上限",
    agent_ask.CODE_EMPTY_QUESTION: "没有给出要问的问题",
    agent_ask.CODE_TOO_MANY_OPTIONS: "选项太多了，超过了上限",
    agent_ask.CODE_BAD_OPTIONS: "选项格式不对（要一组文字）",
    agent_ask.CODE_EMPTY_ANSWER: "你回了空内容，没拿到信息",
}

#: 播报行里 `ask_user` 的默认动作名（`agent_progress._OTHER_SPEC.label`）。只在这条行
#: **确实带着一个 ask 原因码**时才换成 :data:`ASK_LABEL`——否则就动到别的工具的播报了。
DEFAULT_LABEL = "调用工具"
ASK_LABEL = "提问"

#: 卡上那一句"接下来该你说话"（纯事实 + 两条真实的路）。
#: 措辞与 Harness 提问卡同一句（`最多等 N 秒`）：同一件事在两个位置不许有两种写法。
_HINT_WAITING = "最多等 {seconds:.0f} 秒；点一个选项，或直接在下面输入框回答。"

#: 小类目那一格的字：决策坞四张卡的小类目一律「需要 X」（`decision_dock._SLOT_LABELS`
#: 是切换行里的同一套词）。「等你回答」把状态当类目词，读起来像一句描述而不是一件待办。
KICKER_TEXT = "需要回答"

#: 五种收尾各自那一句。都写**已发生的事**，不写"失败/错误"。
_RESOLVED_TEXTS = {
    KIND_EXPIRED: "没等到回答，这一问已经结束",
    KIND_DISMISSED: "这一问跳过了",
    KIND_CANCELLED: "这一轮停了，问题不用再答",
    KIND_CLOSED: "问题已撤下",
}


def code_text(code) -> str:
    """原因码 → 一句中文；没登记过的码返回空串（调用方按原样处理，不猜）。"""
    return CODE_TEXTS.get(str(code or ""), "")


def readable_step(text) -> str:
    """把播报行里的 `ask_*` 原因码换成一句人话（其余字符一律不动）。

    只做**替换**：行首 glyph 与工具动词都保持原样，所以 `cards.line_is_step` 仍认得出
    它是步骤行（重开时会回到步骤条，不落进思考面板）。动作名一并把「调用工具」改成
    「提问」——但那**只在**这一行真的带着 ask 原因码时发生。
    """
    raw = str(text or "")
    rewritten = raw
    hit = False
    for code, sentence in CODE_TEXTS.items():
        if code in rewritten:
            rewritten = rewritten.replace(code, sentence)
            hit = True
    if hit and DEFAULT_LABEL in rewritten:
        rewritten = rewritten.replace(DEFAULT_LABEL, ASK_LABEL)
    return rewritten


def waiting_hint(seconds) -> str:
    """卡上那句"最多等多久 + 两条真实的路"。"""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = agent_ask.DEFAULT_TIMEOUT_S
    return _HINT_WAITING.format(seconds=max(1.0, value))


def resolved_text(kind, note: str = "") -> str:
    """收尾那一句；`note` 给定时用它（例如「你答：红」这种带事实的）。"""
    note = str(note or "").strip()
    if note:
        return note
    return _RESOLVED_TEXTS.get(str(kind or ""), "")


class AskUserCard(DecisionCard):
    """一张「需要回答」卡（**决策面骨架**）：正文 + 选项 + 「算了」。

    卡上**没有**票据、没有截止计时、没有"这一问成没成"的判断——它只把
    `AskQuestion` 画出来并发信号：

    * :attr:`answered` —— 用户点了某个选项（载荷是**选项原文**，一个字都不改：模型
      看到的就是用户点的那一个）；
    * :attr:`dismissed` —— 用户点了「算了」（只撤这一问，不结束回合）。

    收尾由面板调 :meth:`resolve` 把卡**只读化**（按钮禁用 + 换一句事实），而不是
    立刻销毁：一句"没等到回答"如果只在状态行里闪一下，用户回头会以为那一问还在等他。

    **选项为什么是竖排而不是右端一行**：`ask_user` 的选项是模型给的一句话（"按标题
    排序，最早的在前面"这种长度），塞进右端一行会把中文裁掉。所以选项是一列等宽的
    选择行（至少 28px、整宽、左对齐），**次动作「算了」独占右端的动作区**——主次仍然清楚，
    长文案也不会被裁。
    """

    answered = Signal(str)
    dismissed = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent, kicker=KICKER_TEXT)
        self.setProperty("legacyObjectName", CARD_OBJECT)
        #: 老读侧兼容：`title_label` 就是骨架上的小类目那一格
        self.title_label = self.kicker_label
        #: 选项按钮的**池子**（长度 = 上一次画的选项数；重建时逐条回收）
        self._option_buttons: list[QPushButton] = []
        self.options_box = QWidget(self)
        self.options_box.setObjectName("assistant-ask-options")
        self.options_layout = QVBoxLayout(self.options_box)
        self.options_layout.setContentsMargins(0, 2, 0, 2)
        self.options_layout.setSpacing(6)
        self.add_body(self.options_box)

        self.skip_button = action_button("算了，先按你的理解做", parent=self)
        self.skip_button.setObjectName(SKIP_OBJECT)
        self.skip_button.setToolTip(
            "只撤下这一问（这一轮继续）：助手按最合理的理解往下做，把不确定的地方写进回复")
        self.skip_button.setAccessibleName("算了，先按你的理解做")
        self.skip_button.setAccessibleDescription(self.skip_button.toolTip())
        self.skip_button.clicked.connect(lambda _checked=False: self.dismissed.emit())
        self.add_action(self.skip_button)

        #: 这一问现在的收尾（空串 = 还在等）。
        self._resolved = ""
        #: 上一次画上去的 request_id（同一问重画时一次控件操作都不做）。
        self._request_id = ""

    # ---- 读 -------------------------------------------------------------
    @property
    def option_buttons(self) -> list[QPushButton]:
        """选项按钮（顺序 = 内核给的选项顺序；测试与证据脚本按它读/点）。"""
        return list(self._option_buttons)

    def is_resolved(self) -> bool:
        """这一问是不是已经收尾了（收尾之后按钮一律点不动）。"""
        return bool(self._resolved)

    def kind(self) -> str:
        return self._resolved

    def text(self) -> str:
        """卡上全部文字的合并视图（测试与证据脚本按它读事实，不读控件内部）。"""
        parts = [self.title_label.text(), self.question_label.text()]
        parts.extend(button.property("optionText") for button in self._option_buttons)
        parts.append(self.skip_button.text())
        parts.append(self.hint_label.text())
        return "\n".join(part for part in parts if str(part or "").strip())

    # ---- 画 -------------------------------------------------------------
    def show_question(self, question) -> bool:
        """按 `AskQuestion` 重画；同一问（同一 request_id）重画返回 ``False``。"""
        request_id = str(getattr(question, "request_id", "") or "")
        body = str(getattr(question, "question", "") or "")
        options = tuple(getattr(question, "options", ()) or ())
        if request_id and request_id == self._request_id and not self._resolved:
            return False
        self._request_id = request_id
        self._resolved = ""
        self.set_kicker(KICKER_TEXT)
        self.set_glyph(STATE_RUNNING)
        self.set_question(body)
        self._render_options(options)
        self.set_hint(waiting_hint(getattr(question, "timeout_s", 0)))
        self.skip_button.show()
        if options:
            # 有选项时键盘用户按 Tab 就能落到第一个选项上（选项就是一个真的按钮）。
            self.skip_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.skip_button.setEnabled(True)
        self._polish()
        self._wrap_options()
        self.live_changed.emit()
        return True

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._wrap_options()

    def _wrap_options(self) -> None:
        width = self.contentsRect().marginsRemoved(self.layout().contentsMargins()).width()
        for button in self._option_buttons:
            wrap_option(button, width)

    def _render_options(self, options: tuple) -> None:
        """选项行的**池子**：个数没变就只改字，变了才增删控件。"""
        while len(self._option_buttons) > len(options):
            button = self._option_buttons.pop()
            self.options_layout.removeWidget(button)
            button.setParent(None)
            button.deleteLater()
        for position, option in enumerate(options, start=1):
            if position > len(self._option_buttons):
                # 选项是**竖排描边行**（`#assistant-ask-option` 那一族规则）：一列实心
                # 主色块会变成一排告示牌；这里的"主"由位置（第一列、整宽）表达，不靠填色。
                button = action_button("", primary=False, parent=self.options_box)
                button.setObjectName(OPTION_OBJECT)
                button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                button.clicked.connect(
                    lambda _checked=False, target=button: self._pick(target))
                self.options_layout.addWidget(button)
                self._option_buttons.append(button)
            button = self._option_buttons[position - 1]
            label = str(option)
            button.setProperty("optionText", label)
            button.setProperty("stacked", True)
            button.setProperty("option-index", position)
            button.setAccessibleName(f"选「{label}」")
            button.setAccessibleDescription(
                f"点一下把「{label}」作为这个问题的回答交回给助手")
            button.setToolTip(f"回答「{label}」")
            button.setEnabled(True)
        self.options_box.setVisible(bool(options))

    def _pick(self, button) -> None:
        """选项被点：把**按钮上的原文**交出去（选项只是建议，用户仍可能自己打字）。"""
        if self._resolved:
            return
        text = button.property("optionText")
        if not text.strip():
            return
        self.answered.emit(text)

    def resolve(self, kind, note: str = "") -> bool:
        """收尾：按钮全部禁用 + 换一句事实。返回"界面真的变了"。"""
        value = str(kind or "")
        sentence = resolved_text(value, note)
        if self._resolved == value and self.hint_label.text() == sentence:
            return False
        self._resolved = value
        for button in self._option_buttons:
            button.setEnabled(False)
        self.skip_button.setEnabled(False)
        # 收尾后只留「问句 + 回执」这一张紧凑证据卡：选项和次动作继续占着决策区，
        # 长选项会把下面的消息区顶掉（Harness 提问卡收口时也是收掉选项）。选项原文
        # 仍留在按钮属性与 `text()` 读侧里，重新提问时 `show_question` 会恢复显示。
        self.options_box.hide()
        self.skip_button.hide()
        self.set_hint(sentence)
        if value == KIND_ANSWERED:
            self.set_kicker("已回答")
            self.set_glyph(STATE_DONE)
        elif value:
            self.set_kicker("这一问结束了")
            self.set_glyph(STATE_STOPPED)
        self._polish()
        self.live_changed.emit()
        return True

    def _polish(self) -> None:
        """属性变了要重新套一次 QSS（`resolve` 换的是字，形状一个像素都不动）。"""
        self.setProperty("state", self._resolved or "waiting")
        for widget in (self, self.title_label, self.hint_label, *self._option_buttons):
            style = widget.style()
            if style is not None:
                style.unpolish(widget)
                style.polish(widget)


__all__ = [
    "ASK_LABEL",
    "CARD_OBJECT",
    "CODE_TEXTS",
    "AskUserCard",
    "HINT_OBJECT",
    "KIND_ANSWERED",
    "KIND_CANCELLED",
    "KIND_CLOSED",
    "KIND_DISMISSED",
    "KIND_EXPIRED",
    "OPTION_OBJECT",
    "QUESTION_OBJECT",
    "SKIP_OBJECT",
    "TITLE_OBJECT",
    "code_text",
    "readable_step",
    "resolved_text",
    "waiting_hint",
]
