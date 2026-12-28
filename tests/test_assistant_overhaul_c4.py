# -*- coding: utf-8 -*-
"""UI 专项 C4：排队提示去重、附件拒收一次可读、持久问题不被临时提示覆盖。

写集：`queue_strip.py` / `problem_notice.py` / `state_row.py` / `slash_palette.py`。
这里钉住四组行为：

1. **排队提示去重**（P2-02）：队列条只报条数与状态，输入区占位符是唯一解释
   「这一轮结束后自动发出」的地方；同一句解释不在屏上出现两遍。
2. **附件拒收原因一次可读**（P1-07）：一次收到两份、一份拒收时，附件拒收行不再在
   托盘与提示行各说一遍；托盘只保留已接收清单，提示行按文件给出原因与恢复，且
   拒收事实持续可见，直到用户换附件或显式关闭。
3. **持久问题不被临时提示覆盖**：普通提示盖不掉问题行；问题登记后 5 秒定时器也清
   不掉它；被状态行去重顶住的问题不会让一条旧普通提示卡死在屏上。
4. **原目标回归**：IME 预编辑 Enter 不发送、斜杠候选 Esc 关闭、纯附件排队/撤回、
   忙时插话仍进 steering，以及三档窗口下队列条/提示行不压住输入区。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QInputMethodEvent, QKeyEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QToolButton  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import problem_notice as notice_mod  # noqa: E402
from pet.chat.attachment_tray import AttachmentChip  # noqa: E402
from pet.chat.attachments import MAX_TEXT_TOTAL_CHARS  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))


def _queue(panel, text: str) -> str:
    before = panel.queue_count()
    panel.set_input_text(text)
    assert panel.queue_message()
    app.processEvents()
    assert panel.queue_count() == before + 1
    return panel._turn_queue.items()[-1].message_id


def _chips(panel):
    return panel.attachments.findChildren(AttachmentChip)


def _rect_in_panel(panel, widget):
    from PySide6.QtCore import QPoint

    rect = widget.rect().translated(widget.mapTo(panel, QPoint(0, 0)))
    return rect


class _NoticeHost(notice_mod.ProblemNoticeMixin):
    """最小宿主（与 `test_assistant_problem_notice.py` 同一形状，可独立验证规则）。"""

    def __init__(self):
        from PySide6.QtWidgets import QVBoxLayout, QWidget

        self._widget = QWidget()
        self.layout_ = QVBoxLayout(self._widget)
        self.state_label = QLabel("", self._widget)
        self._build_problem_notice_row(self._widget, self.layout_)


@pytest.fixture
def host():
    return _NoticeHost()


# ====================================================== 2. 附件拒收一次可读
def _two_documents_one_rejected(tmp_path):
    """两份真实文本：大的那份占满预算（收下并说明会截断），小的那份被拒收。"""
    large = tmp_path / "SETTINGS-CHAN.md"
    large.write_text("验" * (MAX_TEXT_TOTAL_CHARS + 10), encoding="utf-8")
    rejected = tmp_path / "AGENTS.md"
    rejected.write_text("验收要求", encoding="utf-8")
    return large, rejected


# ============================================ 3. 持久问题不被临时提示覆盖
def test_a_flash_never_covers_a_registered_problem_even_while_deduped(host):
    host.state_label.setText("保存失败")
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    assert host.attachment_notice_text() == ""
    assert host.attachment_notice_is_persistent() is True
    host._flash_attachment_notice("附件已加入")
    assert host.attachment_notice_text() == "", "普通提示不许顶到正在由状态行说的持久问题上"
    host._clear_attachment_notice()
    assert host.attachment_notice_is_persistent() is True


def test_a_flash_before_a_deduped_problem_is_not_left_stuck_on_screen(host):
    """普通提示先到、持久问题随后由状态行去重：旧普通提示不能借持久态卡死在屏上。"""
    host._flash_attachment_notice("附件已加入")
    assert host.attachment_notice_text() == "附件已加入"

    host.state_label.setText("保存失败")
    host._set_problem(notice_mod.PROBLEM_SAVE, "保存失败")
    assert host.attachment_notice_text() == "", (
        "持久事实已经由状态行说出，旧普通提示必须让位，不能因持久态无法过期而卡死")
    assert host.attachment_notice_is_persistent() is True

    # 状态行被常态文案覆盖后，持久事实自己回到提示行
    host.state_label.setText("完成")
    host._render_problems()
    assert host.attachment_notice_text() == "保存失败"


def test_a_flash_before_visible_problem_is_replaced_and_problem_survives(host):
    host._flash_attachment_notice("附件已加入")
    host._show_attachment_problem("这个文件托不进去")
    assert host.attachment_notice_text() == "这个文件托不进去"
    assert host.attachment_notice_is_persistent() is True
    host._clear_attachment_notice()
    assert host.attachment_notice_text() == "这个文件托不进去"
