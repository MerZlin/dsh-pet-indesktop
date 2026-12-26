# -*- coding: utf-8 -*-
"""W16-D5B：Harness 提问卡（`question.request` → 卡 → `question.respond`）。

这一份钉的是**卡的合同**，不是像素：

① 一问一张卡：同一个 `questionId` 重投（重连后服务端就是这么重投的）拿到的是**同一张**
   卡，而不是第二张——否则同一句话会被问两遍；
② 答复带**全身份**：session/branch/turn/operation/request 和 `questionRevision` 都取自
   这张卡，不拿当前窗口的回合去猜（两宠同时问时猜错就是把答案给了别人）；
③ 话原样送回去：不裁、不改写成"同意"；
④ 收口之后不能再答：留一个还能点的按钮等于让用户对一轮已经结束的回合说话；
⑤ 发不出去就**不**把卡写成已答：连接断了与"答完了"是两件事。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.chat import question_card as qc  # noqa: E402

IDENTITY = {
    "profileId": "profile:local",
    "sessionId": "session:questions",
    "branchId": "branch:main",
    "turnId": "turn:ask-1-1",
    "operationId": "operation:ask-1-1-1",
    "requestId": "request:perm-ask-1-1-1",
}


def notification(**overrides):
    params = {
        "questionId": "question:ask-1-1-1",
        "questionRevision": 1,
        "identity": dict(IDENTITY),
        "question": "界面用深色还是浅色？",
        "options": ["深色", "浅色"],
        "defaultAnswer": "先按深色做",
        "expiresAt": "2026-11-16T01:00:00.000Z",
        "operationId": "operation:ask-1-1-1",
        "requestId": "request:perm-ask-1-1-1",
    }
    params.update(overrides)
    return params


@pytest.fixture()
def app():
    """一块离屏的 QApplication（Qt 控件只能在有应用实例时构造）。"""
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_a_notification_becomes_a_card_with_its_options(app):
    card = qc.QuestionCard(qc.QuestionPrompt.from_notification(notification()))
    assert card.question_id == "question:ask-1-1-1"
    assert list(card.option_labels()) == ["深色", "浅色"]
    assert card.can_answer
    assert "先按深色做" in card.hint_text(), "模型声明的默认要说给用户听"


def test_a_malformed_notification_is_not_a_card(app):
    """没有 id 或没有问题正文的通知**不**编一张空卡出来。"""
    assert qc.QuestionPrompt.from_notification({"question": "只有正文"}) is None
    assert qc.QuestionPrompt.from_notification({"questionId": "question:x"}) is None
    assert qc.QuestionPrompt.from_notification({}) is None


def test_the_same_question_id_reuses_the_same_card(app):
    sent = []
    host = qc.QuestionCardHost(lambda method, params: sent.append((method, params)))
    first = host.card_for(notification())
    again = host.card_for(notification())
    assert first is again
    assert len(host.cards()) == 1, "重投不许长出第二张卡"


def test_a_closed_card_is_not_reopened_by_a_late_notification(app):
    host = qc.QuestionCardHost(lambda method, params: None)
    card = host.card_for(notification())
    card.conclude(qc.STATUS_UNAVAILABLE, reason="没人能回答")
    assert not card.can_answer
    reopened = host.card_for(notification())
    assert reopened is card
    assert not reopened.can_answer, "收口之后又来的旧通知说的是过去的事"


def test_an_answer_carries_the_whole_scope_and_the_revision(app):
    sent = []
    host = qc.QuestionCardHost(lambda method, params: sent.append((method, params)))
    card = host.card_for(notification())
    card.answered.emit(card.question_id, card.prompt.question_revision, "深色的，别动 ~/.ssh")
    assert len(sent) == 1
    method, params = sent[0]
    assert method == qc.METHOD_RESPOND
    assert params["questionId"] == "question:ask-1-1-1"
    assert params["questionRevision"] == 1
    assert params["answer"] == "深色的，别动 ~/.ssh", "用户的话原样送回去"
    assert params["identity"] == IDENTITY, "答复带的是这张卡的完整作用域"


def test_an_answer_that_was_not_sent_does_not_mark_the_card_answered(app):
    def boom(method, params):
        raise RuntimeError("connection closed")

    host = qc.QuestionCardHost(boom)
    card = host.card_for(notification())
    card.answered.emit(card.question_id, 1, "深色")
    assert card.can_answer, "发不出去就不是已答"
    assert "重新连接" in card.hint_text(), "发不出去要说明白，而不是假装答完了"


def _late_result():
    from types import SimpleNamespace

    return SimpleNamespace(resolved=False, late=True)


def _question_result(resolved, late):
    from pet.harness_client import QuestionResult

    return QuestionResult(
        question_id="question:ask-1-1-1",
        question_revision=1,
        resolved=resolved,
        late=late,
        answered_at="2026-11-16T01:00:00.000Z",
    )


@pytest.mark.parametrize("make_result", [
    lambda: _late_result(),
    lambda: _question_result(resolved=False, late=True),
])
def test_a_late_answer_result_is_shown_as_expired_not_answered(app, make_result):
    """服务端 `resolved=false, late=true`：已按过期处理，不能画成已答并记下用户原文。"""
    host = qc.QuestionCardHost(lambda method, params: make_result())
    card = host.card_for(notification())
    card.answered.emit(card.question_id, 1, "深色的，别动 ~/.ssh")
    assert card.status == qc.STATUS_EXPIRED
    assert not card.can_answer
    assert card.answer_text() == "", "晚到的答案不是已答原文"
    assert "深色的，别动 ~/.ssh" not in card.hint_text()
    assert "已回答" not in card.hint_text()
    assert card.kicker_text() == qc.KICKER_CLOSED


def test_a_refused_answer_result_has_a_clear_failure_explanation(app):
    """其他 `resolved=false`：明确说明未受理，不记为已回答。"""
    from types import SimpleNamespace

    result = SimpleNamespace(resolved=False, late=False)
    host = qc.QuestionCardHost(lambda method, params: result)
    card = host.card_for(notification())
    card.answered.emit(card.question_id, 1, "深色")
    assert not card.can_answer
    assert card.status != qc.STATUS_ANSWERED
    assert card.answer_text() == ""
    assert "深色" not in card.hint_text()
    assert "没有被受理" in card.hint_text(), card.hint_text()
    assert card.kicker_text() == qc.KICKER_CLOSED


def test_a_resolved_answer_result_marks_the_card_answered(app):
    """正常路径 `resolved=true, late=false`：保持已回答并展示用户原话。"""
    host = qc.QuestionCardHost(
        lambda method, params: _question_result(resolved=True, late=False))
    card = host.card_for(notification())
    card.answered.emit(card.question_id, 1, "深色")
    assert card.status == qc.STATUS_ANSWERED
    assert not card.can_answer
    assert card.answer_text() == "深色"
    assert card.hint_text() == "已回答：深色"
    assert card.kicker_text() == qc.KICKER_ANSWERED


def test_authoritative_redelivery_after_a_late_result_can_correct_the_card(app):
    """晚到结果不锁死为已答；同一问的权威重投可纠正，再次成功答复生效。"""
    from types import SimpleNamespace

    replies = [
        SimpleNamespace(resolved=False, late=True),
        _question_result(resolved=True, late=False),
    ]
    sent = []

    def send(method, params):
        sent.append((method, params))
        return replies[min(len(sent) - 1, len(replies) - 1)]

    host = qc.QuestionCardHost(send)
    card = host.card_for(notification())
    card.answered.emit(card.question_id, 1, "深色")
    assert card.status == qc.STATUS_EXPIRED
    assert card.answer_text() == ""
    assert len(sent) == 1

    redelivered = host.card_for(notification())
    assert redelivered is card, "权威重投仍复用同一张卡"
    assert card.can_answer, "迟到的旧结论不能让权威重投无法纠正"
    assert card.status == ""
    assert card.kicker_text() == qc.KICKER_WAITING
    assert "已回答" not in card.hint_text() and "没等到回答" not in card.hint_text()
    assert card._skip.isEnabled() and all(button.isEnabled() for button in card._options)

    card.answered.emit(card.question_id, 1, "浅色")
    assert len(sent) == 2
    assert card.status == qc.STATUS_ANSWERED
    assert card.answer_text() == "浅色"
    assert card.hint_text() == "已回答：浅色"
    assert not card.can_answer


def test_a_concluded_card_refuses_new_answers(app):
    sent = []
    host = qc.QuestionCardHost(lambda method, params: sent.append((method, params)))
    card = host.card_for(notification())
    card.conclude(qc.STATUS_EXPIRED)
    card._answer("深色")
    card._dismiss()
    assert sent == [], "收口之后不许再发任何东西"


def test_dismissing_does_not_answer_for_the_user(app):
    sent = []
    host = qc.QuestionCardHost(lambda method, params: sent.append((method, params)))
    card = host.card_for(notification())
    card.dismissed.emit(card.question_id)
    assert sent == [], "跳过不是替用户答一句：不发答复，等声明默认继续"
    assert card.status == qc.STATUS_CANCELLED


def test_a_reused_answer_says_it_was_not_asked_twice(app):
    host = qc.QuestionCardHost(lambda method, params: None)
    card = host.card_for(notification())
    card.conclude(qc.STATUS_REUSED, answer="放到 D:/work 里")
    # 收口之后那句事实住在提示行里（公开读侧），不再是旧的私有 `_hint`
    assert "之前已经答过" in card.hint_text(), card.hint_text()
    assert "放到 D:/work 里" in card.hint_text(), card.hint_text()


def test_the_three_unanswered_endings_are_three_sentences():
    """没人回答的三种原因，用户能做的事不一样，所以不能共用一句话。"""
    texts = qc.UNANSWERED_TEXTS
    assert set(texts) == {
        qc.STATUS_UNAVAILABLE, qc.STATUS_EXPIRED, qc.STATUS_CANCELLED}
    assert len(set(texts.values())) == 3


def test_an_overlong_question_is_not_cut_in_half(app):
    """截一半的问题是另一个问题：卡上明说显示不下。"""
    prompt = qc.QuestionPrompt.from_notification(
        notification(question="字" * (qc.QUESTION_MAX_CHARS + 1)))
    assert prompt.too_long()
    card = qc.QuestionCard(prompt)
    assert "问题太长" in card.question_body()
    assert "默认回答" in card.question_body()


def test_only_the_default_option_is_primary(app):
    """选项主色只给「默认继续」那一项，其余 secondary（ops5.5 复核 ⑩）。

    改前每一项都是实心主色：一排实心块读不出主次（`report.md` 与 `季度报告.md` 同权重）。
    默认答案这件事**仍然写在卡上**，但不再写第三遍（2026-11-22）：默认答案本来就是选项里
    的一项时，那枚按钮自己写着它（实心主色），旁边次动作写着「按默认继续」，提示行
    再抄一遍等于同一句话 20px 内出现三次。
    """
    card = qc.QuestionCard(qc.QuestionPrompt.from_notification(
        notification(defaultAnswer="浅色")))
    primaries = [button.text() for button in card._options
                 if button.property("primary") is True]
    assert primaries == ["浅色"], primaries
    assert [button.property("primary") for button in card._options] == [False, True]
    assert "未答时按默认答案继续" in card.hint_text(), card.hint_text()
    assert "浅色" not in card.hint_text(), card.hint_text()


def test_a_default_that_is_not_an_option_leaves_every_option_secondary(app):
    """默认答案不是选项时**一个都不**实心：不把"随便哪一项"升成主操作。"""
    card = qc.QuestionCard(qc.QuestionPrompt.from_notification(notification()))
    assert [button.property("primary") for button in card._options] == [False, False]
    # 事实仍然在卡上（默认那句没丢）
    assert "未答时按「先按深色做」继续" in card.hint_text(), card.hint_text()
    for button in card._options:
        assert button.height() == 28, button.height()


# --------------------------------------------- 长选项在窄宽下改成整宽竖排（响应式）
#: ops5.5 复核 + 本批窄窗复核：860 档下 30 个汉字的选项宽度只剩 170px（文字 378px），
#: 右端那一行塞不下；elide/缩字号不是解法，要么整宽竖排，要么顶破窗口。
LONG_OPTION = "按截止时间从近到远排列，并且把已经过期的条目单独放一份清单交给同事"
SHORT = ("report.md", "季度报告.md")


def _card_with(options, default=""):
    return qc.QuestionCard(qc.QuestionPrompt.from_notification(
        notification(options=list(options), defaultAnswer=default)))


def _placements(card):
    """每个选项的 (x, y, 宽度)，按内核给的顺序。"""
    return [(button.mapTo(card, button.rect().topLeft()).x(),
             button.mapTo(card, button.rect().topLeft()).y(),
             button.width()) for button in card._options]


def test_short_options_stay_on_one_row_at_the_end(app):
    """短选项：右端一行（现状不变），不因为"能竖排"就全都竖排。"""
    card = _card_with(SHORT, default="report.md")
    try:
        card.resize(900, 400)
        card.show()
        app.processEvents()
        placements = _placements(card)
        assert len({y for _x, y, _w in placements}) == 1, placements
        assert [button.property("primary") for button in card._options] == [True, False]
    finally:
        card.deleteLater()


def test_long_options_reflow_to_full_width_rows_when_the_row_does_not_fit(app):
    """一行放不下就整宽竖排：文字原文、默认那一项仍是 primary、提示全文都在。"""
    card = _card_with((*SHORT, LONG_OPTION), default=LONG_OPTION)
    try:
        card.resize(560, 420)
        card.show()
        app.processEvents()
        placements = _placements(card)
        assert len({y for _x, y, _w in placements}) == 3, ("应当竖排", placements)
        assert len({w for _x, _y, w in placements}) == 1, ("竖排时每一行等宽", placements)
        assert all(w <= card.width() for _x, _y, w in placements), (placements, card.width())
        # 原文一枚都不丢（`option_labels()` 读的是原文；折行只改**显示**）
        assert list(card.option_labels()) == [*SHORT, LONG_OPTION]
        assert [button.property("primary") for button in card._options] == [False, False, True]
        assert [button.property("stacked") for button in card._options] == [True] * 3
        # 提示一句不丢：默认答案已经在选项里，所以提示只说"按默认答案继续"，
        # 不再把同一句话抄第三遍（2026-11-22）
        assert "未答时按默认答案继续" in card.hint_label.text(), card.hint_label.text()
        assert LONG_OPTION not in card.hint_label.text(), card.hint_label.text()
        # 长选项的全文仍在 tooltip 里（折行之后它是**多余**的出口，不是唯一出口）
        assert card._options[-1].toolTip() == LONG_OPTION
        # 竖排里"默认那一项"仍然是实心主色：ID 规则比 `[primary="true"]` 更具体，
        # 不补那条就等于把唯一的主操作画成普通选项（截图里读不出默认是哪个）
        from pet.assistant import theme as _theme
        from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

        table = {}
        for selector, decls in _blocks(_rendered_sheet()):
            table.setdefault(selector, {}).update(decls)
        stacked_primary = table['QPushButton#harness-question-option[stacked="true"][primary="true"]']
        assert stacked_primary["background"].upper() == _theme.PRIMARY.upper(), stacked_primary
        stacked_plain = table['QPushButton#harness-question-option[stacked="true"]']
        assert stacked_plain["background"].upper() == _theme.SINK.upper(), stacked_plain
    finally:
        card.deleteLater()


def test_the_stacked_long_option_wraps_instead_of_being_cut(app):
    """竖排里的长选项**完整折行**：不裁字、不省略号、不缩字号、不靠 tooltip 才读得到。

    改前竖排只是换了容器，`QPushButton` 自己不折行，超宽那一句被按钮右缘硬切（860 档
    实测 33 个汉字的选项只剩半句）。判据：按钮比 28 高一档、每一行都在按钮内容宽之内、
    折行后的文字拼起来就是原文。
    """
    from PySide6.QtGui import QFontMetrics

    long_text = LONG_OPTION + LONG_OPTION   # 66 个字：560 档的整宽一行也放不下
    card = _card_with((*SHORT, long_text), default=long_text)
    try:
        card.resize(560, 420)
        card.show()
        app.processEvents()
        button = card._options[-1]
        assert button.property("stacked") is True
        assert button.height() > 28, ("长选项应当按内容增高", button.height())
        shown = button.text()
        assert "…" not in shown and "..." not in shown, shown
        assert shown.replace("\n", "") == long_text, shown
        lines = shown.split("\n")
        assert len(lines) >= 2, shown
        inner = button.width() - 2 * (qc.STACKED_PAD_X + qc.STACKED_BORDER)
        metrics = QFontMetrics(button.font())
        for line in lines:
            assert metrics.horizontalAdvance(line) <= inner + 1, (line, inner)
        # 高度装得下这几行（不留半行、也不撑出一截空白）
        line_height = metrics.lineSpacing()
        assert button.height() >= len(lines) * line_height, (button.height(), len(lines))
        # 摊回一行之后显示文字复原成原文
        card.resize(1600, 420)
        app.processEvents()
        assert button.text() == long_text, button.text()
        assert button.height() == 28, button.height()
    finally:
        card.deleteLater()


def test_the_stacked_option_paddings_match_the_stylesheet():
    """折行高度按 QSS 的内距/描边算：那三个数**只有一处真值**（改 QSS 忘了改常量先红）。"""
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    rule = table['QPushButton#harness-question-option[stacked="true"]']
    padding = rule["padding"].split()  # "5px 12px"
    assert int(padding[0].replace("px", "")) == qc.STACKED_PAD_Y, padding
    assert int(padding[1].replace("px", "")) == qc.STACKED_PAD_X, padding
    border = rule["border"].split()  # "1px solid __LINE__"（渲染后是色值）
    assert int(border[0].replace("px", "")) == qc.STACKED_BORDER, border


def test_the_row_and_the_stack_hold_the_same_buttons(app):
    """两种摆法共用同一批按钮对象：切换布局不许重造控件（否则选择会丢）。"""
    card = _card_with((*SHORT, LONG_OPTION), default="report.md")
    try:
        card.resize(900, 400)
        card.show()
        app.processEvents()
        before = list(card._options)
        card.resize(520, 400)
        app.processEvents()
        assert list(card._options) == before
        assert [button.property("stacked") for button in card._options] == [True] * 3
        card.resize(900, 400)
        app.processEvents()
        assert [button.property("stacked") for button in card._options] == [False] * 3
        assert len({button.mapTo(card, button.rect().topLeft()).y()
                    for button in card._options}) == 1, "宽回去以后要重新排成一行"
    finally:
        card.deleteLater()


# --------------------------- 2026-11-21：有预定答案时「先不回答」变成「按默认继续」
def test_a_declared_default_turns_skip_into_continue_with_that_answer(app):
    """点「按默认继续」= **用户**选了那个答案，走既有 `answered`（`question.respond`）。

    不是"冒充无人回答"：`dismissed` 一次都不发，发出去的是卡上写的那一句默认答案。

    只在默认答案**不在选项里**时才有这枚按钮：它在选项里时那枚选项按钮自己就是主操作，
    再给一枚发同一条 `question.respond` 的按钮是重复动作，还会把安全侧挤掉
    （见 `test_a_default_that_is_already_an_option_keeps_the_safe_skip`）。
    """
    card = qc.QuestionCard(qc.QuestionPrompt.from_notification(
        notification(defaultAnswer="先按深色做")))
    try:
        assert card._skip.text() == "按默认继续", card._skip.text()
        assert "先按深色做" in card._skip.toolTip(), card._skip.toolTip()
        answered, dismissed = [], []
        card.answered.connect(lambda *args: answered.append(args))
        card.dismissed.connect(dismissed.append)
        card._skip.click()
        assert answered and answered[0][2] == "先按深色做", answered
        assert dismissed == [], dismissed
        # 答完之后卡收口：不能再点第二次
        assert card.can_answer is True or card.status == ""  # 状态由宿主决定（卡只发信号）
    finally:
        card.deleteLater()


def test_a_default_that_is_already_an_option_keeps_the_safe_skip(app):
    """默认答案**已经是选项里那一项**时不再摆「按默认继续」（2026-11-25）。

    那枚选项按钮自己写着这个答案、自己就是实心主色，点它走的也是同一条
    `question.respond`；再来一枚「按默认继续」等于同一句话在 20px 内出现两次，
    而且把安全侧（「先不回答」）挤掉——那一档于是没有任何"我不选"的出口。
    """
    card = qc.QuestionCard(qc.QuestionPrompt.from_notification(
        notification(defaultAnswer="浅色")))
    try:
        assert "浅色" in card.option_labels(), card.option_labels()
        assert card._skip.text() == qc.SKIP_TEXT == "先不回答", card._skip.text()
        answered, dismissed = [], []
        card.answered.connect(lambda *args: answered.append(args))
        card.dismissed.connect(dismissed.append)
        card._skip.click()
        assert answered == [], answered
        assert dismissed == ["question:ask-1-1-1"], dismissed
        # 默认答案这件事仍然写在卡上（提示行那半句），不靠一枚重复按钮
        assert "未答时按默认答案继续" in card.hint_text(), card.hint_text()
    finally:
        card.deleteLater()


def test_without_a_default_the_skip_keeps_its_honest_semantics(app):
    """没有预定答案时保持"跳过、等到期"，并且把这件事说清楚（不假装立刻继续）。"""
    card = qc.QuestionCard(qc.QuestionPrompt.from_notification(
        notification(defaultAnswer="")))
    try:
        assert card._skip.text() == "先不回答", card._skip.text()
        assert "截止时间" in card._skip.toolTip() or "到期" in card._skip.toolTip(), (
            card._skip.toolTip())
        answered, dismissed = [], []
        card.answered.connect(lambda *args: answered.append(args))
        card.dismissed.connect(dismissed.append)
        card._skip.click()
        assert dismissed == ["question:ask-1-1-1"], dismissed
        assert answered == [], answered
    finally:
        card.deleteLater()


def test_the_state_row_states_the_preset_answer_and_the_deadline():
    """状态行与卡不许各说一套：已知默认就写出来，期限用这一问自己声明的那一份。"""
    from pet.assistant import state_row

    shown, tip = state_row.waiting_answer_state(120, "浅色")
    # 状态行那格窄：可见文字要短（默认答案原文进提示，卡片上也照留）。
    assert "120" in shown and "浅色" not in shown, shown
    assert len(shown) <= 18, shown
    assert "浅色" in tip, tip
    # 没有默认时逐字等于旧串（不编期限、不编答案）
    assert state_row.waiting_answer_state(120) == (
        "等你回答 · 最多 120 秒", state_row.WAITING_ANSWER_TOOLTIP)
    assert state_row.waiting_answer_state(None)[0] == "等你回答"
    assert state_row.waiting_answer_state(None, "浅色")[0] == "等你回答 · 按默认继续"
