# -*- coding: utf-8 -*-
"""助手面板的**问题/提示行**（`pet/assistant/problem_notice.py`，D4.5-A11 结构拆分）。

这条行有两条互相牵扯的规则，历史上都出过事故，所以它必须是一份**可独立测**的实现，
而不是散在面板的 120 行方法里：

1. **普通提示 vs 问题提示不是一种东西**：普通提示（"附件已加入"这类事实）5 秒自己消失；
   附件不能被确认、记账没落盘这类**问题**必须一直看得见，直到用户自己动手或换会话。
   所以普通提示既不许顶掉问题行，问题行也不许被 5 秒定时器清掉。
2. **一行可以同时挂好几条各自独立的问题**（A6）：键 → 那句话，谁做了对应的动作谁撤
   自己那一条，绝不顺手撤掉别人的；同一句话不许在屏上出现两遍（状态行已经写着的句子
   由状态行说，问题行只留事实——下一轮状态被覆盖后它会自己回到屏上）。

本文件的宿主是一个**最小的** QWidget 替身（真控件 + 真 QLabel），用来钉住这两条规则
与"面板确实用的是这一份实现"。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget  # noqa: E402

pytest.importorskip("PySide6")

from pet.assistant import problem_notice as notice_mod  # noqa: E402


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _Host(QWidget, notice_mod.ProblemNoticeMixin):
    """最小宿主：一条状态行 + 这条提示行（真控件，真布局）。"""

    def __init__(self) -> None:
        super().__init__()
        self.layout_ = QVBoxLayout(self)
        self.state_label = QLabel("", self)
        self._build_problem_notice_row(self, self.layout_)


@pytest.fixture
def host():
    _qapp()
    return _Host()


# ------------------------------------------------------------------ 结构


def test_the_panel_really_uses_this_implementation():
    """搬出来以后面板必须是**同一份实现**（不是复制一份、也不是偷偷留旧方法）。"""
    from pet.assistant.panel import AssistantPanel

    assert issubclass(AssistantPanel, notice_mod.ProblemNoticeMixin)
    for name in ("_set_problem", "_clear_problem", "_render_problems",
                 "_show_attachment_problem", "_flash_attachment_notice",
                 "_reset_attachment_notice", "_on_attachments_changed"):
        assert name not in AssistantPanel.__dict__, f"{name} 还留在 panel.py 里（两份实现）"


def test_row_starts_hidden_with_a_close_button(host):
    assert host.notice_row.isHidden() is True
    assert host.attachment_notice.text() == ""
    assert host.notice_close.accessibleName() == "关闭提示"


# ------------------------------------------------------- 普通提示 vs 问题


def test_flash_shows_for_a_moment(host):
    host._flash_attachment_notice("附件已加入")
    assert host.attachment_notice_text() == "附件已加入"
    assert host.notice_row.isHidden() is False
    assert host.attachment_notice_is_persistent() is False


def test_problem_row_is_persistent(host):
    host._show_attachment_problem("这个文件托不进去")
    assert host.attachment_notice_text() == "这个文件托不进去"
    assert host.attachment_notice_is_persistent() is True


def test_a_flash_never_covers_a_problem_row(host):
    """自动消失的客套话把失败提示顶掉 = 把问题藏 5 秒。"""
    host._show_attachment_problem("记账没落盘")
    host._flash_attachment_notice("附件已加入")
    assert host.attachment_notice_text() == "记账没落盘"
    assert host.attachment_notice_is_persistent() is True


def test_the_five_second_timer_cannot_clear_a_problem_row(host):
    host._show_attachment_problem("这个文件托不进去")
    host._clear_attachment_notice()   # 定时器到点走的就是这一条
    assert host.attachment_notice_text() == "这个文件托不进去"


def test_the_five_second_timer_does_clear_a_flash(host):
    host._flash_attachment_notice("附件已加入")
    host._clear_attachment_notice()
    assert host.attachment_notice_text() == ""
    assert host.notice_row.isHidden() is True


# ------------------------------------------------------- 多个键各自独立


def test_two_problems_are_shown_together(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败 · 窗口已保留")
    host._set_problem(notice_mod.PROBLEM_ATTACHMENT, "附件不能被确认")
    text = host.attachment_notice_text()
    assert "保存失败" in text and "附件不能被确认" in text
    assert "\n" in text, "两条各自独立的事实必须各占一行"


def test_clearing_one_key_leaves_the_other(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    host._set_problem(notice_mod.PROBLEM_ATTACHMENT, "附件不能被确认")

    assert host._clear_problem(notice_mod.PROBLEM_ATTACHMENT) is True
    assert host.attachment_notice_text() == "保存失败"
    assert host._clear_problem(notice_mod.PROBLEM_ATTACHMENT) is False, "重复撤掉要如实报 False"
    assert host.attachment_notice_text() == "保存失败"


def test_changing_attachments_only_clears_the_attachment_problem(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    host._show_attachment_problem("这个文件托不进去", kind=notice_mod.NOTICE_KIND_ATTACHMENT)

    host._on_attachments_changed()

    assert "附件" not in host.attachment_notice_text()
    assert host.attachment_notice_text() == "保存失败"


def test_all_problems_cleared_hides_the_row(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    host._clear_problem(notice_mod.PROBLEM_SAVE)
    assert host.attachment_notice_text() == ""
    assert host.notice_row.isHidden() is True
    assert host.attachment_notice_is_persistent() is False


# --------------------------------------------------- 与状态行不重复说一遍


def test_a_sentence_already_on_the_state_line_is_not_repeated(host):
    host.state_label.setText("保存失败 · 窗口已保留")
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败 · 窗口已保留")

    assert host.attachment_notice_text() == "", "状态行已经说了，就不在提示行重复"
    assert host.attachment_notice_is_persistent() is True, "事实还登记着：不能被 5 秒客套话顶掉"

    # 状态行被常态文案覆盖之后，这句话要**自己回到屏上**（事实不是一次性文案）。
    host.state_label.setText("完成")
    host._render_problems()
    assert host.attachment_notice_text() == "保存失败 · 窗口已保留"


def test_a_flash_is_not_swept_away_by_the_problem_row(host):
    host._flash_attachment_notice("附件已加入")
    host._render_problems()   # 没有登记任何问题时必须什么都不做
    assert host.attachment_notice_text() == "附件已加入"


def test_detail_goes_to_the_tooltip(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败", detail="磁盘满了")
    assert "磁盘满了" in host.attachment_notice.toolTip()


def test_reset_clears_everything(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    host._reset_attachment_notice()
    assert host.attachment_notice_text() == ""
    assert host.attachment_notice_is_persistent() is False
    assert host.notice_row.isHidden() is True


def test_an_empty_message_clears_that_key(host):
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    host._set_problem(notice_mod.PROBLEM_SAVE, "")
    assert host.attachment_notice_text() == ""
