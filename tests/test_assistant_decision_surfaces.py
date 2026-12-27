# -*- coding: utf-8 -*-
"""「等你决定」的表面统一批的公共判据（2026-11-21 第四批）。

用户口径：决策面要**同位置、同骨架、同主次动作**——不是把一切都卡片化，但凡是"现在
等你回一句"的表面，都站在输入框上方那一格，长得像同一张纸：

```
┌──────────────────────────────────────────────┐
│ 需要授权 / 需要回答 / 需要确认                 │ ← 小类目 13/500
│ 允许肥鱼写入「项目笔记.md」吗？                 │ ← 问句 16/500，可折行
│ 预览 / 一句提示                                │ ← 提示 13
│                        [次动作] [主动作]       │ ← 右端，安全侧在左
└──────────────────────────────────────────────┘
```

四条纪律（本文件的四组用例）：位置（底部唯一宿主、不在消息流）、共存（多卡顺序稳定、
摘一张不许把别的藏了）、骨架与动作（20px/16px FIELD+LINE、右端次序、焦点与 Enter 仍落
安全侧）、可见性（focus/disabled/hover 都不靠下划线）。
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QWidget,
)

from pet.assistant import theme  # noqa: E402
from pet.assistant import write_confirm as wc  # noqa: E402
from pet.assistant.decision_dock import (  # noqa: E402
    CARD_OBJECT,
    DOCK_OBJECT,
    KICKER_OBJECT,
    QUESTION_OBJECT,
    SWITCHER_OBJECT,
    DecisionCard,
    DecisionDock,
)
from pet.assistant.harness_lane import HarnessLane  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 夹具
def _shell(tmp_path, width=1440, height=900):
    panel, service, config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    return panel, service, config


def _identity():
    return SessionIdentity(profile_id="profile:p", backend_id="backend:b",
                           session_id="session:s", branch_id="branch:main")


def _lane(panel):
    lane = HarnessLane(panel)
    lane.assistant = lambda: None
    return lane


def _ask_request():
    from pet.harness_client.client import question_from_notification

    identity = _identity()
    deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
    return question_from_notification({
        "identity": {"profileId": identity.profile_id, "backendId": identity.backend_id,
                     "sessionId": identity.session_id, "branchId": identity.branch_id,
                     "turnId": "turn:decision", "operationId": "op-q", "requestId": "request:q"},
        "questionId": "question:decision", "questionRevision": 1,
        "question": "你希望按优先级还是按截止时间排列？",
        "options": ["按优先级", "按截止时间"], "defaultAnswer": "按优先级",
        "expiresAt": deadline.isoformat(), "operationId": "op-q", "requestId": "request:q",
    })


def _show_question(panel, lane=None):
    lane = lane or _lane(panel)
    lane.on_question(_ask_request())
    app.processEvents()
    card = lane.pending_question()
    assert card is not None, "提问卡没有出现"
    return lane, card


def _show_ask(panel):
    card = panel._ensure_ask_card()
    assert card is not None, "问题卡没有建出来"
    card.show_question(SimpleNamespace(
        request_id="ask:1", question="用哪个名字？", options=("小飞鱼", "肥鱼"),
        timeout_s=0))
    app.processEvents()
    return card


def _show_write(panel):
    from pet.assistant.write_confirm import mount

    title, path, why = wc.write_confirm_copy("create", tier="confirm", path="笔记/归档清单.md")
    decisions = []
    strip = mount(panel, (title, path, why), wc.ALLOW_TEXT,
                  lambda allow, reason: decisions.append((allow, reason)),
                  lambda reason: decisions.append(("dismiss", reason)))
    app.processEvents()
    return strip, decisions


def _composer_top(panel) -> int:
    return panel.composer.mapTo(panel, QPoint()).y()


def _rect(widget, panel) -> QRect:
    return widget.rect().translated(widget.mapTo(panel, QPoint()))


# ------------------------------------------------------------ 1. 位置：底部唯一宿主
def test_the_dock_is_the_one_host_above_the_composer(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        dock = panel.decision_dock
        assert dock.objectName() == DOCK_OBJECT
        assert dock.parentWidget().objectName() == "assistant-bottom"
        assert dock.isHidden(), "没有待决定的事时这一格零高度"
        # 收起时它是**隐藏的布局项**：Qt 不给隐藏项算几何，一个像素都不占
        assert dock.isHidden() and not dock.isVisibleTo(panel)
        # 与活动坞同轴：左右边缘对得上输入框
        composer = _rect(panel.composer, panel)
        _lane_obj, _card = _show_question(panel)
        app.processEvents()
        dock_rect = _rect(dock, panel)
        assert dock_rect.left() == composer.left() and dock_rect.right() == composer.right()
        assert dock_rect.bottom() < composer.top(), (dock_rect.getRect(), composer.getRect())
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_harness_question_lives_in_the_dock_not_in_the_message_flow(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        panel._add_bubble("user", "整理一下待办")
        _lane_obj, card = _show_question(panel)
        assert card.parentWidget() is panel.decision_dock.holder("harness-question")
        assert not panel.conversation_body.isAncestorOf(card), "提问卡不许再冒充消息"
        assert panel.decision_dock.isVisibleTo(panel)
        assert panel.decision_dock.mapTo(panel, QPoint()).y() < _composer_top(panel)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_old_ask_card_lives_in_the_dock_not_in_the_message_flow(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        panel._add_bubble("user", "起个名字")
        card = _show_ask(panel)
        assert card.parentWidget() is panel.decision_dock.holder("ask")
        assert not panel.conversation_body.isAncestorOf(card)
        assert panel.decision_dock.isVisibleTo(panel)
        assert panel.decision_dock.mapTo(panel, QPoint()).y() < _composer_top(panel)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_write_confirm_lives_in_the_dock_not_in_the_message_flow(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        panel._add_bubble("user", "把整理结果写进笔记")
        strip, _decisions = _show_write(panel)
        assert strip.parentWidget() is panel.decision_dock.holder("write-confirm")
        assert not panel.conversation_body.isAncestorOf(strip)
        assert panel.decision_dock.isVisibleTo(panel)
        assert panel.pending_confirmation_dialog() is None
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------ 2. 共存
def test_cards_keep_a_stable_order_and_one_removal_never_hides_the_others(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        dock = panel.decision_dock
        lane, question = _show_question(panel)
        ask = _show_ask(panel)
        strip, _decisions = _show_write(panel)
        app.processEvents()
        keys = list(dock.keys_with_content())
        assert keys == ["harness-question", "ask", "write-confirm"], keys
        tops = [dock.holder(key).mapTo(panel, QPoint()).y() for key in keys]
        assert tops == sorted(tops), tops

        # 摘掉审批（harness_lane 的收口路径）之后，提问与写确认必须还在屏上
        lane._drop_approval_card()
        app.processEvents()
        assert question.isVisibleTo(panel), "收掉审批把提问一起藏了"
        assert dock.isVisibleTo(panel)

        # 摘掉提问之后，ask 与写确认仍在；一张张摘完，宿主收起（零高度）
        lane._drop_question_cards()
        app.processEvents()
        assert not question.isVisibleTo(panel)
        assert dock.isVisibleTo(panel)
        assert dock.keys_with_content() == ("ask", "write-confirm"), dock.keys_with_content()
        dock.unmount("ask", ask)
        dock.unmount("write-confirm", strip)
        app.processEvents()
        assert dock.isHidden(), "最后一张摘掉之后宿主必须收起"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_approval_still_uses_its_own_reply_path(tmp_path):
    """审批卡还是走原来那条（容器/布局 + `answered` 信号），只是容器住进了宿主。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        lane = _lane(panel)
        request = SimpleNamespace(request_id="request:a", summary="写入 项目笔记.md",
                                  options=("allow", "deny"),
                                  raw={"changeSummary": "项目笔记.md：补充三条待办"})
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        app.processEvents()
        card = lane._approval_card
        assert card is not None
        assert card.parentWidget() is panel._approval_panel_container
        assert panel._approval_panel_container is panel.decision_dock.holder("approval")
        assert panel._approval_panel_layout.indexOf(card) >= 0
        assert panel.decision_dock.keys_with_content() == ("approval",)
        lane._drop_approval_card()
        app.processEvents()
        assert panel.decision_dock.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------ 3. 骨架与动作
def _decision_cards(panel) -> list[QWidget]:
    return [panel.decision_dock.holder(key) for key in panel.decision_dock.keys_with_content()]


def test_the_decision_cards_share_one_skeleton(tmp_path):
    """小类目 13/500 → 问句 16/500 → 提示 13；卡是 FIELD + LINE + 20px + 16px 内距。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, question = _show_question(panel)
        card = question
        assert isinstance(card, DecisionCard), "提问卡没有落在统一骨架上"
        kicker = card.findChild(QLabel, KICKER_OBJECT)
        ask = card.findChild(QLabel, QUESTION_OBJECT)
        assert kicker is not None and ask is not None
        assert kicker.text() == "需要回答", kicker.text()
        assert ask.text() == "你希望按优先级还是按截止时间排列？", ask.text()
        assert ask.font().pixelSize() == 16, ask.font().pixelSize()
        assert kicker.font().pixelSize() == theme.AUX_PX, kicker.font().pixelSize()
        margins = card.layout().contentsMargins()
        assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (
            theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y,
            theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y), margins
        assert ask.wordWrap() is True, "窄窗时问句必须折行，不能被裁"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_actions_sit_at_the_right_end_secondary_first(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, question = _show_question(panel)
        card = question
        # 布局次序就是动作区次序（`DecisionCard.add_action` 的调用顺序 = 从左到右）
        buttons = [b for b in card.action_buttons() if b.isVisible()]
        assert buttons, "动作区没有按钮"
        rects = [_rect(button, panel) for button in buttons]
        assert [r.left() for r in rects] == sorted(r.left() for r in rects), rects
        card_rect = _rect(card, panel)
        assert card_rect.right() - rects[-1].right() <= theme.ACTIVITY_PAD_X + 2, (
            "主动作要贴右端", card_rect.getRect(), [r.getRect() for r in rects])
        # 次动作在最左：安全侧不是主色实心。这一问声明了预定答案（`_ask_request()` 的
        # defaultAnswer="按优先级"），而它**本身就在选项里**——那枚选项按钮已经写着它，
        # 再来一枚发同一条 `question.respond` 的「按默认继续」就是重复动作，还会把安全侧
        # 挤掉。所以这一档的次动作仍是「先不回答」；默认不在选项里时才换成「按默认继续」。
        assert buttons[0].text() == "先不回答", buttons[0].text()
        assert buttons[0].property("primary") in (None, False)
        assert any(b.property("primary") is True for b in buttons[1:]), (
            [b.property("primary") for b in buttons])
        for button in buttons:
            assert button.height() == 28, button.height()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_decision_buttons_have_visible_focus_and_disabled_states():
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table: dict[str, dict[str, str]] = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    base = table['QPushButton[decisionAction="true"]']
    assert base["border-radius"] == f"{theme.RADIUS_FIELD}px", base
    focus = table['QPushButton[decisionAction="true"]:focus']
    assert focus["border"].upper().endswith(theme.PRIMARY.upper()), focus
    disabled = table['QPushButton[decisionAction="true"]:disabled']
    assert disabled["color"].upper() == theme.INK_MUTED.upper(), disabled
    assert disabled["background"].upper() == theme.FIELD.upper(), disabled
    hover = table['QPushButton[decisionAction="true"]:hover']
    assert hover.get("background", "").upper() == theme.TOKENS["HOVER"].upper(), hover
    primary = table['QPushButton[decisionAction="true"][primary="true"]']
    assert primary["background"].upper() == theme.PRIMARY.upper(), primary
    card = table[f"QFrame#{CARD_OBJECT}"]
    assert card["border-radius"] == f"{theme.RADIUS_ACTIVITY}px", card
    assert card["background"].upper() == theme.FIELD.upper(), card
    assert card["border"].upper().endswith(theme.LINE.upper()), card


def test_the_inline_confirm_strip_puts_cancel_before_confirm_and_keeps_the_safe_default():
    from pet.assistant.inline_surface import InlineConfirmStrip

    strip = InlineConfirmStrip(confirm_text="确认")
    strip.resize(520, 120)
    strip.show()
    try:
        strip.ask("删掉这一条吗？这一步不可撤销。")
        app.processEvents()
        cancel_rect = _rect(strip.cancel_button, strip)
        confirm_rect = _rect(strip.confirm_button, strip)
        assert confirm_rect.left() > cancel_rect.left(), (
            "右端次序是 [取消][确认]", cancel_rect.getRect(), confirm_rect.getRect())
        assert strip.width() - confirm_rect.right() <= 2, (
            "主动作贴右端", strip.width(), confirm_rect.getRect())
        assert strip.focusWidget() is strip.cancel_button, "焦点必须落在安全侧"
        assert not strip.confirm_button.isDefault() and not strip.confirm_button.autoDefault()
        # Enter 仍然等于取消
        events = []
        strip.cancelled.connect(lambda: events.append("cancelled"))
        strip.on_return()
        assert events == ["cancelled"], events
        assert not strip.is_open()
    finally:
        strip.hide()
        strip.deleteLater()


def test_the_inline_form_puts_cancel_before_save():
    from pet.assistant.inline_surface import InlineForm

    form = InlineForm(title="新服务", save_text="保存")
    form.resize(520, 200)
    form.show()
    try:
        form.open_surface()
        app.processEvents()
        cancel_rect = _rect(form.cancel_button, form)
        save_rect = _rect(form.save_button, form)
        assert save_rect.left() > cancel_rect.left(), (cancel_rect.getRect(), save_rect.getRect())
        assert form.width() - save_rect.right() <= 2, (form.width(), save_rect.getRect())
        # 表单的默认方向仍是"提交"：字段里按回车保存（这一条不能因为换位置变）
        fired = []
        form.save_requested.connect(lambda: fired.append(True))
        form.on_return()
        assert fired == [True], fired
    finally:
        form.hide()
        form.deleteLater()


def test_three_decisions_fit_the_narrow_window(tmp_path):
    """860×580：三张待决定的卡同时在场也不裁、不把输入框顶出窗口。"""
    panel, _service, _config = _shell(tmp_path, 860, 580)
    try:
        lane, _question = _show_question(panel)
        lane._sync_approval_card(SimpleNamespace(
            pending_approvals=(SimpleNamespace(
                request_id="request:narrow", summary="写入 项目笔记.md",
                options=("allow", "deny"), raw={"changeSummary": "x"}),)))
        _show_write(panel)
        app.processEvents()
        dock = panel.decision_dock
        assert dock.keys_with_content() == ("approval", "harness-question", "write-confirm")
        assert panel.height() == 580, "卡片把窗口撑高了"
        composer_top = _composer_top(panel)
        dock_bottom = dock.mapTo(panel, QPoint()).y() + dock.height()
        assert dock_bottom <= composer_top, (dock_bottom, composer_top)
        assert composer_top + panel.composer.height() <= panel.height() + 1, (
            "输入框被顶出窗口", composer_top, panel.composer.height(), panel.height())
        # 2026-11-21 收尾批：三张 live 卡**一次只展开一张**，其余折成一条切换行；
        # 每张切过去都必须完整落在滚动视口里（"在内容里能滚到"不等于"现在看得见"）。
        scroll = dock.scroll_area()
        viewport = scroll.viewport()
        assert dock.keys_with_content() == ("approval", "harness-question", "write-confirm")
        assert dock.pending_count() == 3
        for _step in range(3):
            key = dock.expanded_key()
            assert key, "还有 live 卡却没有展开项"
            visible = [other for other in dock.keys_with_content()
                       if not dock.holder(other).isHidden()]
            assert visible == [key], (key, visible)
            holder = dock.holder(key)
            assert holder.height() >= holder.layout().itemAt(0).widget().minimumSizeHint().height(), (
                key, holder.height())
            for button in holder.findChildren(QPushButton):
                if not button.isVisibleTo(holder):
                    continue
                dock._reveal_widget(button)
                app.processEvents()
                top = button.mapTo(viewport, QPoint()).y()
                assert 0 <= top and top + button.height() <= viewport.height() + 1, (
                    key, button.text(), top, button.height(), viewport.height())
            dock._on_switcher_clicked()
            app.processEvents()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------ 4. 终态证据
def test_an_answered_question_stays_as_a_concluded_card(tmp_path):
    """答完不是立刻销毁：卡留在原处、只读、写着你选的那一句（历史证据不悄悄丢）。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, card = _show_question(panel)
        card.conclude("answered", "按优先级")
        app.processEvents()
        assert card.parentWidget() is panel.decision_dock.holder("harness-question")
        assert card.isVisibleTo(panel)
        assert card.can_answer is False
        assert "按优先级" in card.hint_text()
        assert not any(button.isVisible() for button in card.findChildren(QPushButton)
                       if button.objectName().endswith("-option"))
        lane._drop_question_cards()
        app.processEvents()
        assert panel.decision_dock.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------- 5. 审批卡与问句同一条栏（ops5.5 复核 1/2/9）
def _show_approval(panel, lane=None):
    lane = lane or _lane(panel)
    request = SimpleNamespace(request_id="request:a", summary="写入 项目笔记.md",
                              options=("allow", "deny"),
                              raw={"changeSummary": "项目笔记.md：补充三条待办"})
    lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
    app.processEvents()
    card = lane._approval_card
    assert card is not None, "审批卡没有画出来"
    return lane, card


def _content_left(widget, panel) -> int:
    """控件里**文字**的实际左缘（按 contentsRect 算，样式表 padding 已经扣掉）。"""
    return widget.mapTo(panel, widget.contentsRect().topLeft()).x()


def _styles(widget) -> str:
    return " ".join(widget.styleSheet().split())


def test_the_approval_summary_block_sits_on_the_question_column(tmp_path):
    """展开的摘要块与问句**同一条左缘**，左右对称：外边距只由 `diff_row` 给一次。

    改前 `_APPROVAL_SUMMARY_STYLE` 又写 `margin: 4px 16px 6px 12px`，与 `diff_row` 的
    16/16 叠成 28/32，全卡只有这一块比问句多缩进（ops5.5 复核 ①）。
    """
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, card = _show_approval(panel)
        card.show_preview() if hasattr(card, "show_preview") else None
        app.processEvents()
        question_left = _content_left(card.question_label, panel)
        diff_rect = _rect(card._diff_display, panel)
        card_rect = _rect(card, panel)
        assert abs(diff_rect.left() - question_left) <= 1, (
            "摘要块没有与问句对齐", diff_rect.getRect(), question_left)
        # 左右对称：两侧留白一致（差值 ≤2，1px 是布局取整）
        assert abs((diff_rect.left() - card_rect.left())
                   - (card_rect.right() - diff_rect.right())) <= 2, (
            diff_rect.getRect(), card_rect.getRect())
        # 样式里不许再有第二层水平外边距
        style = _styles(card._diff_display)
        assert "margin: 0" in style, style
        # 可见的预览条（背景+描边）与里面的文字都不再被 margin 顶右：改前文字左缘在
        # 461+12(margin)+1(border)+8(padding)=482，比问句多缩进 21px。
        assert _content_left(card._diff_display, panel) - question_left <= 10, (
            _content_left(card._diff_display, panel), question_left)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_approval_scope_note_lines_up_with_the_question(tmp_path):
    """「本次会话 30 分钟内…」不比问句多缩进（ops5.5 复核 ②：`padding: 2px 8px` → `2px 0`）。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, card = _show_approval(panel)
        app.processEvents()
        assert _content_left(card.info_label, panel) == _content_left(
            card.question_label, panel), (
            _content_left(card.info_label, panel), _content_left(card.question_label, panel))
        # 内距不再是内联样式（2026-11-21 搬进 QSS，单一真值）：这里读那张表的真实值
        from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

        table = {}
        for selector, decls in _blocks(_rendered_sheet()):
            table.setdefault(selector, {}).update(decls)
        assert table["QLabel#assistant-approval-info"]["padding"] == "2px 0", table[
            "QLabel#assistant-approval-info"]
        assert card.info_label.styleSheet() == "", card.info_label.styleSheet()
        # 换行能力没被收窄（窄窗里这句必须还折行）
        assert card.info_label.wordWrap() is True
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_approval_preview_uses_the_house_tokens():
    """预览/摘要两种形态只用 `theme.SINK`：SINK 底、**无边框**、同心圆角（复核 ⑨ / P0①）。

    改前这里各有一条 1px `theme.LINE` 边框（diff 8px 圆角、摘要 4px 圆角）：同一张卡上
    出现两种"材料"，而且那条边框与卡片自己的发丝边叠成双层框。
    """
    from pet.assistant import harness_lane as lane_mod

    for name in ("_APPROVAL_DIFF_STYLE", "_APPROVAL_SUMMARY_STYLE"):
        style = getattr(lane_mod, name)
        for old in ("#F5F6FA", "#DDE1E6"):
            assert old not in style.upper(), (name, old)
        assert theme.SINK.upper() in style.upper(), (name, theme.SINK)
        assert "border: none" in " ".join(style.split()), (name, style)
        assert f"border-radius: {theme.RADIUS_SECTION}px" in " ".join(style.split()), (name, style)
        # 除 SINK 外不许再出现任何字面色（"第二材料"就是这么长出来的）
        literals = [value for value in re.findall(r"#[0-9A-Fa-f]{6}", style)
                    if value.upper() != theme.SINK.upper()]
        assert not literals, (name, literals)


def test_the_three_decision_card_kickers_share_one_column(tmp_path):
    """审批 / 提问 / 写确认的**小类目同列**：三张卡的第一列都是"图形 + 类目词"。

    改前写确认没有那枚图形，小类目比另外两张左移 19px（ops5.5 复核 ⑧：486/486/467）。
    2026-11-25 起这一列是**逐像素**相等（不再是"差 2px 以内"）：图形格由骨架定宽
    （`decision_dock.HEAD_GLYPH_PX`），卡片自己那个图形多宽都不影响类目词落在哪。
    """
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, approval = _show_approval(panel)
        lane.on_question(_ask_request())
        app.processEvents()
        question = lane.pending_question()
        strip, _decisions = _show_write(panel)
        app.processEvents()
        approval_x = approval.mapTo(panel, QPoint()).x() + approval.shield_label.mapTo(
            approval, QPoint()).x()
        question_x = question.kicker_label.mapTo(panel, QPoint()).x()
        write_x = strip.kicker_label.mapTo(panel, QPoint()).x()
        assert question_x == approval_x, (question_x, approval_x)
        assert write_x == question_x, ("写确认的小类目不同列", write_x, question_x)
        assert strip.kicker_glyph is not None, "写确认的小类目那一格必须有一枚图形"
        # 折叠之后 holder 可能是隐藏的：判"卡片内部会不会画它"，而不是"此刻屏幕上看得见"。
        assert strip.kicker_glyph.isVisibleTo(strip), "图形被藏起来了（那就还是不同列）"
        assert approval.shield_icon.isVisibleTo(approval)
        assert question.glyph.isVisibleTo(question)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_four_decision_cards_share_one_geometry_axis(tmp_path):
    """四张卡（审批 / 提问 / ask / 写确认）的**卡框右缘、卡头列、问句列、动作区右缘**
    逐像素相同，且卡框右缘就落在内容轴（输入区）的右缘上。

    这是"四张卡一套骨架"的几何判据。2026-11-25 实测的两个偏差：① 写确认是普通
    `QWidget`（键盘契约住在 `InlineSurface` 上），QSS 那 1px 发丝边**只画不算**进它的
    布局内距，于是它的问句/类目词比另外三张左 1px、动作区右缘多 1px；② 卡头那一格按
    各自图形的宽度排（审批卡盾徽 16px、状态图形 14px），「需要授权」因此比「需要回答」
    右 2px。两处都收在骨架的定宽图形格 + 写确认自己的边框内距里，这条用例把它们钉死。
    """
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, _approval = _show_approval(panel)
        lane.on_question(_ask_request())
        app.processEvents()
        _show_ask(panel)
        _show_write(panel)
        app.processEvents()
        dock = panel.decision_dock
        axis_right = _rect(panel.composer, panel).right()
        measured: dict[str, tuple[int, int, int, int]] = {}
        for key in dock.keys_with_content():
            # 一张一张切过去量：折叠状态下隐藏的卡还停在上一次布局的几何上（刚挂上的
            # 那张甚至是 0），拿它当判据会假红。
            dock._expanded = key
            dock._apply_fold()
            app.processEvents()
            card = dock.holder(key).layout().itemAt(0).widget()
            kicker = card.shield_label if hasattr(card, "shield_label") else card.kicker_label
            question_label = getattr(card, "question_label", None) or card.title_label
            buttons = [button for button in card.findChildren(QPushButton)
                       if button.isVisibleTo(card)]
            assert buttons, (key, "动作区没有按钮")
            measured[key] = (
                _rect(card, panel).right(),
                _rect(kicker, panel).left(),
                _rect(question_label, panel).left(),
                max(_rect(button, panel).right() for button in buttons),
            )
        assert set(measured) == {"approval", "harness-question", "ask", "write-confirm"}, (
            sorted(measured))
        reference = measured["approval"]
        for key, values in measured.items():
            assert values == reference, (key, values, reference,
                                         "四张卡的右缘/卡头列/问句列/动作区不再同一条线")
        assert reference[0] == axis_right, (reference[0], axis_right, "卡框右缘不在内容轴上")
        # 列相等不等于"四张变成了同一张卡"：各自的小类目仍是自己那一句，而且四张卡的
        # 卡头语域是同一套（「需要 X」的陈述式短句，不是"这件事叫什么"）。
        kickers = {}
        for key in dock.keys_with_content():
            card = dock.holder(key).layout().itemAt(0).widget()
            label = card.shield_label if hasattr(card, "shield_label") else card.kicker_label
            kickers[key] = label.text()
        assert kickers == {"approval": "需要授权", "harness-question": "需要回答",
                           "ask": "需要回答", "write-confirm": wc.KICKER_TEXT}, kickers
        assert wc.KICKER_TEXT == "需要确认"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_approval_buttons_obey_the_shared_action_language(tmp_path):
    """审批两颗按钮走 `action_button` 那一套（28px / 令牌 / 无内联样式 / 无定宽）。"""
    from pet.assistant.decision_dock import ACTION_HEIGHT

    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, card = _show_approval(panel)
        app.processEvents()
        allow, deny = card.allow_button, card.deny_button
        for button in (allow, deny):
            assert button.property("decisionAction") is True, button.objectName()
            assert button.height() == ACTION_HEIGHT, button.height()
            assert button.styleSheet() == "", (
                "审批按钮还在用内联样式表，视觉就不受决策卡那一套约束",
                button.styleSheet())
            assert button.minimumWidth() < 60 and button.maximumWidth() > 300, (
                "审批按钮仍是定宽（`setFixedSize`），中文变长会被裁", button.size().toTuple())
        assert allow.property("primary") is True
        assert deny.property("primary") in (None, False)
        # 拒绝是安全侧：与「不允许」「先不回答」同一枚 secondary（不是 danger 红描边）
        assert deny.property("danger") in (None, False)
        # 两个出口的词与另外三张卡同一套：肯定写清**真实范围**（30 分钟的 session
        # grant），否定一律「不允许」（「拒绝」是这套词之外的第二种写法，已退役）
        assert allow.text() == "允许并记住 30 分钟"
        assert deny.text() == "不允许"
        assert "允许的范围" in allow.toolTip()
        assert "撤掉" in deny.toolTip()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------- 6. 窄窗容量：决策区自己滚，不压卡也不挤消息区
def _three_cards(panel):
    """三张待决定卡同时在：审批 / 提问 / 写确认（固定顺序见 `SLOT_ORDER`）。"""
    lane, approval = _show_approval(panel)
    lane.on_question(_ask_request())
    app.processEvents()
    strip, _decisions = _show_write(panel)
    app.processEvents()
    question = lane.pending_question()
    return lane, (approval, question, strip)


def test_decision_budget_is_a_pure_function_of_the_page_and_the_composer():
    """预算按**面板实际可用高度**算，不是只认 860 那一个数字。"""
    from pet.assistant.decision_dock import MIN_MESSAGE_AREA, decision_budget

    assert MIN_MESSAGE_AREA > 0
    assert decision_budget(600, 56) == 600 - 56 - MIN_MESSAGE_AREA
    # 面板还没排过版（高度 0）时预算为 0——调用方据此**不封顶**，否则卡会整片消失
    assert decision_budget(0, 56) == 0
    assert decision_budget(40, 56) == 0
    # 单调：窗口越高预算越大
    assert decision_budget(900, 56) > decision_budget(600, 56)


def test_the_dock_scrolls_instead_of_squeezing_the_cards(tmp_path):
    """三张卡同时在：每张都是**自然高度**、互不重叠，超出只滚决策区，输入框完整可见。

    改前三张卡被压到同一高度（860×580 实测各 114px，而它们最小要 172/123/141），审批卡的
    摘要块与按钮直接叠在一起（ops5.5 复核 + 本批窄窗复核）。
    """
    from PySide6.QtCore import QPoint as _QPoint

    for width, height in ((860, 580), (940, 680), (1440, 900)):
        panel, _service, _config = _shell(tmp_path, width, height)
        try:
            window_before = panel.size()
            _lane_obj, cards = _three_cards(panel)
            app.processEvents()
            dock = panel.decision_dock
            scroll = dock.scroll_area()
            # 窗口没被撑高、输入框完整可见
            assert panel.size() == window_before, (panel.size(), window_before)
            composer = panel.composer
            assert composer.mapTo(panel, _QPoint()).y() + composer.height() <= panel.height(), (
                "输入框被顶出窗口", width, height)
            # 每张卡都是自然高度（不再被压）
            for card in cards:
                assert card.height() >= card.minimumSizeHint().height(), (
                    width, height, card.objectName(),
                    card.height(), card.minimumSizeHint().height())
            # 审批卡内部不再重叠（摘要块与按钮）
            approval = cards[0]
            diff = approval._diff_display.rect().translated(
                approval._diff_display.mapTo(approval, _QPoint()))
            buttons = approval.allow_button.rect().translated(
                approval.allow_button.mapTo(approval, _QPoint()))
            assert not diff.intersects(buttons), (width, height, diff.getRect(), buttons.getRect())
            # 折叠之后"内容高度"= 展开的那一张（+ 切换行）：放得下就没有滚动条。
            budget = dock.height()
            expanded_card = dock.holder(dock.expanded_key()).layout().itemAt(0).widget()
            needed = expanded_card.sizeHint().height()
            maximum = scroll.verticalScrollBar().maximum()
            if needed > budget:
                assert maximum > 0, ("内容超预算就该能滚", width, height, needed, budget)
            else:
                assert maximum == 0, ("放得下就不该出现滚动条", width, height, needed, budget)
            # 切到每一张卡，它的主/次按钮都完整落在视口里（折叠项切过去也一样）
            viewport_h = scroll.viewport().height()
            for key in dock.keys_with_content():
                card = dock.holder(key).layout().itemAt(0).widget()
                dock._expanded = key
                dock._selected = None
                dock._apply_fold()
                app.processEvents()
                assert not card.parentWidget().isHidden(), (
                    width, height, card.objectName(), "切过去之后仍然藏着")
                for button in card.findChildren(QPushButton):
                    if not button.isVisibleTo(card):
                        continue
                    dock._reveal_widget(button)
                    app.processEvents()
                    viewport_h = scroll.viewport().height()
                    top = button.mapTo(scroll.viewport(), _QPoint()).y()
                    rect = button.rect()
                    assert 0 <= top and top + rect.height() <= viewport_h, (
                        width, height, button.text(), top, rect.height(), viewport_h)
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def test_a_single_card_never_grows_a_scrollbar(tmp_path):
    """一张卡放得下就没有滚动条（空坞仍是零高度）——"能滚"不等于"总是滚"。"""
    panel, _service, _config = _shell(tmp_path, 860, 580)
    try:
        from PySide6.QtCore import QPoint as _QPoint

        assert panel.decision_dock.isHidden(), "没有待决定的事时整个坞必须收着"
        composer_y_empty = panel.composer.mapTo(panel, _QPoint()).y()
        lane, approval = _show_approval(panel)
        app.processEvents()
        scroll = panel.decision_dock.scroll_area()
        assert scroll.verticalScrollBar().maximum() == 0, (
            "一张卡放得下就不该有滚动条", scroll.verticalScrollBar().maximum())
        assert approval.height() >= approval.minimumSizeHint().height()
        # 收起一张卡之后，坞把位置**还回去**：空坞不占高度（比的是输入框的真实位置）
        lane._drop_approval_card()
        app.processEvents()
        assert panel.decision_dock.isHidden()
        # 归零的是**内容**（坞再出现时不会先闪一块旧高度）；隐藏控件自身的 `height()` 是
        # 上一次的几何残留，Qt 只在下次布局时结算，拿它当判据会假红。
        assert scroll.minimumHeight() == 0 and scroll.maximumHeight() == 0, (
            scroll.minimumHeight(), scroll.maximumHeight())
        assert abs(panel.composer.mapTo(panel, _QPoint()).y() - composer_y_empty) <= 4, (
            "空坞还在占高度（输入框位置没还回去）",
            panel.composer.mapTo(panel, _QPoint()).y(), composer_y_empty)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# --------------------- 7. 审批卡的三处内联样式搬进 QSS（单一真值，像素不漂）
def test_the_approval_labels_take_their_type_from_the_sheet_only(tmp_path):
    """`shield` / 问句 / 说明三行只由 QSS 定字级与内距：控件上不许再有第二份真值。

    改前三处都挂着内联样式，而 QSS 同名规则写的是**另一组值**（问句 14px / 8px 内距、
    说明 8px 16px 内距），于是"看代码读到的"和"屏上真实的"永远不一致。
    """
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, card = _show_approval(panel)
        app.processEvents()
        for name in ("shield_label", "question_label", "info_label"):
            widget = getattr(card, name)
            assert widget.styleSheet() == "", (name, widget.styleSheet())
        # 上屏事实（QSS 生效后的真实字号/字重），不是读样式表字符串
        assert card.question_label.font().pixelSize() == 16, card.question_label.font().pixelSize()
        assert card.question_label.font().weight() == theme.sans_font(16).weight() or (
            card.question_label.font().weight() >= 500)
        assert card.info_label.font().pixelSize() == theme.AUX_PX, card.info_label.font().pixelSize()
        assert card.shield_label.font().pixelSize() == theme.AUX_PX, card.shield_label.font().pixelSize()
        # 说明与问句同一条左缘（内距仍在，且值与改前一致）
        assert _content_left(card.info_label, panel) == _content_left(card.question_label, panel)

        from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

        table = {}
        for selector, decls in _blocks(_rendered_sheet()):
            table.setdefault(selector, {}).update(decls)
        question = table["QLabel#assistant-approval-question"]
        assert question["font-size"] == "16px", question
        # 2026-11-22：审批卡并入决策骨架之后，左右 16 由卡自己的内距给一次，
        # 问句的内距必须是 0（否则它比说明顶右 16px，两张纸的左缘对不上）
        assert question["padding"] == "0", question
        info = table["QLabel#assistant-approval-info"]
        assert info["padding"] == "2px 0", info
        assert info["color"].upper() == theme.INK_MUTED.upper(), info
        shield = table["QLabel#assistant-approval-shield-label"]
        assert shield["color"].upper() == theme.WARN_TEXT.upper(), shield
        assert shield["font-size"] == f"{theme.AUX_PX}px" and shield["font-weight"] == "500", shield
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# --------------------- 8. 2026-11-22 UI 收敛批（设计 UI-CONVENIENCE-REFINEMENT）
def test_the_four_decision_surfaces_share_one_skeleton(tmp_path):
    """四张决策面**同一副骨架、同一份几何**（设计 §1 / 验收第 2 条）。

    审批卡改前自己拼了四段内距（16/8/16/6、16/4/16/4、16/0/16/0、16/8/16/16），写确认条
    是 16/14/16/12——同一排卡片里每张卡的行距都不一样。现在审批 / Harness 提问 / 旧 ask
    都继承 `DecisionCard`，写确认条保留自己的基类（它带着"允许必须真实鼠标按下"那条
    键盘契约），但几何取同一组令牌：16/12 内距 + 8 行距。

    写确认条的**内距多 1px**（= QSS 那条发丝边的宽度）不是因为它的骨架特殊：那三张是
    `QFrame`，Qt 的样式盒模型把 1px 边框算进 `contentsRect()`，卡自己写 16 时正文实际
    缩进 17；这一张是普通 `QWidget`，边框只画不算，照抄 16 就会比另外三张少 1px。补上
    这 1px 之后四张卡的正文才落在同一条线上（`test_the_four_decision_cards_share_one_
    geometry_axis` 量的是结果，不是这条内距）。
    """
    panel, _service, _config = _shell(tmp_path)
    try:
        from pet.assistant.write_confirm import CARD_BORDER_PX

        lane, approval = _show_approval(panel)
        lane.on_question(_ask_request())
        app.processEvents()
        question = lane.pending_question()
        strip, _decisions = _show_write(panel)
        app.processEvents()
        for card in (approval, question):
            margins = card.layout().contentsMargins()
            assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (
                theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y,
                theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_Y), card.objectName()
        write_margins = strip.layout().contentsMargins()
        assert (write_margins.left(), write_margins.top(),
                write_margins.right(), write_margins.bottom()) == (
                    theme.ACTIVITY_PAD_X + CARD_BORDER_PX,
                    theme.ACTIVITY_PAD_Y + CARD_BORDER_PX,
                    theme.ACTIVITY_PAD_X + CARD_BORDER_PX,
                    theme.ACTIVITY_PAD_Y + CARD_BORDER_PX), write_margins
        for card in (approval, question, strip):
            assert card.layout().spacing() == theme.ACTIVITY_GAP, card.objectName()
        # 其中三张真的是同一个类（第四张见上面那条说明）
        for card in (approval, question):
            assert isinstance(card, DecisionCard), card.objectName()
        # 允许/拒绝、默认继续这些应答路径与按钮名字一个都没动
        assert approval.deny_button.objectName() == "assistant-approval-deny"
        assert approval.allow_button.objectName() == "assistant-approval-allow"
        assert strip.cancel_button.text() == wc.DENY_TEXT
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_nothing_draws_a_second_border_or_a_white_band_around_the_card(tmp_path):
    """审批卡外没有第二条边框、也没有白竖带（设计 §1 第一条 / ops5.5 P0①）。

    改前决策坞那只滚动区是整份样式表里**唯一**没有"透明 + 无边框"的那一个：卡外因此多
    出一条默认面板边框，卡片左右还各露出一条白竖带。判据是**像素**——卡片左边那 6 列
    每一行都必须是页面纸色，出现 #E3E0D9（发丝线）或纯白都算"第二层"。
    """
    from PySide6.QtGui import QColor, QImage

    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, card = _show_approval(panel)
        app.processEvents()
        image = panel.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
        origin = card.mapTo(panel, QPoint())
        paper = QColor(theme.PAPER).name().upper()
        for dx in range(1, 7):
            for dy in (2, card.height() // 2, card.height() - 3):
                point = QPoint(origin.x() - dx, origin.y() + dy)
                colour = image.pixelColor(point.x(), point.y()).name().upper()
                assert colour == paper, (dx, dy, colour, paper, "卡外还有第二层")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_switcher_is_one_light_text_line_not_another_card(tmp_path):
    """多项切换是一行 24px 轻文字：无底色、无常态描边、带一枚自绘折角（设计 §1）。

    改前它由 `action_button("")` 造出来，于是继承了 `[decisionAction="true"]` 那套
    "28px + 1px 描边 + FIELD 底"——屏上读作"卡外还有一圈框"。
    """
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, cards = _three_cards(panel)
        app.processEvents()
        dock = panel.decision_dock
        switcher = dock.findChild(QPushButton, SWITCHER_OBJECT)
        assert switcher is not None and switcher.isVisibleTo(dock), "没有切换行"
        assert switcher.height() == 24, switcher.height()
        assert switcher.property("decisionAction") in (None, False), (
            "切换行还在吃动作按钮那一套样式")
        assert switcher.toolTip(), "切换行没有说清'切过去不等于替你回答'"
        # 折角是自绘控件，不是字符（offscreen 里 ▸/⌄ 是豆腐块）
        chevron = switcher.findChild(QWidget, f"{SWITCHER_OBJECT}-chevron")
        assert chevron is not None and chevron.isVisibleTo(switcher), "切换行没有折角"
        assert not any(ch in switcher.text() for ch in "▸▾⌄⌃")

        table = {}
        for selector, decls in _blocks(_rendered_sheet()):
            table.setdefault(selector, {}).update(decls)
        rule = table["QPushButton#assistant-decision-dock-switcher"]
        assert rule["background"] == "transparent", rule
        assert rule["border"] == "1px solid transparent", rule  # 常态没有框，只有焦点那圈
        assert rule["font-size"] == f"{theme.AUX_PX}px", rule
        assert rule["color"].upper() == theme.INK_3.upper(), rule
        focus = table["QPushButton#assistant-decision-dock-switcher:focus"]
        assert theme.PRIMARY.upper() in focus["border"].upper(), focus
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
