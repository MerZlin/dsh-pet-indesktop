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
from tests.test_assistant_panel import _pump_deferred, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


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


# ------------------------------------------------------------ 3. 骨架与动作
def _decision_cards(panel) -> list[QWidget]:
    return [panel.decision_dock.holder(key) for key in panel.decision_dock.keys_with_content()]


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
