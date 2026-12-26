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
from pet.assistant import queue_strip as queue_mod  # noqa: E402
from pet.chat.attachment_tray import AttachmentChip  # noqa: E402
from pet.chat.attachments import MAX_TEXT_TOTAL_CHARS  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))


# ------------------------------------------------------------------ 工具
def _busy_panel(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    panel.set_input_text("长任务")
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    assert panel._busy is True
    return panel, service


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


# ============================================================ 1. 排队提示去重
def test_queue_strip_does_not_repeat_the_composer_explanation(tmp_path):
    """P2-02：队列条不再重复输入区那句「这一轮结束后自动发出」。

    输入区占位符（忙时）是"当前这句会去哪"的唯一解释；队列条只报条数与当前状态，
    所以同一句解释在可见界面上恰好出现一次。
    """
    panel, service = _busy_panel(tmp_path)
    try:
        _queue(panel, "顺便把日志也看一眼")
        summary = panel.queue_strip.summary_text()
        placeholder = panel.input.placeholderText()
        assert placeholder == cards_mod.COMPOSER_BUSY_HINT
        assert "这一轮结束后自动发出" not in summary, (
            f"队列条把输入区那句解释又说了一遍：{summary!r}")
        assert "排队" in summary and "1" in summary, summary
        assert "这一轮结束后自动发出" in placeholder
        # 悬停明细仍可查，但不与占位符逐字重复
        detail = panel.queue_strip.summary.toolTip()
        assert "Ctrl+Enter" in detail
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_queue_held_and_foreign_summaries_state_their_own_reason(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        _queue(panel, "排队的一件")
        panel.hold_queue()
        held_summary = panel.queue_strip.summary_text()
        assert "已停止" in held_summary and "这一轮结束后自动发出" not in held_summary, (
            held_summary)

        offered = panel._turn_queue.offer("别处排的", session_id="session:another")
        assert offered.accepted
        panel._sync_queue_strip()
        foreign_summary = panel.queue_strip.summary_text()
        assert "上一个会话" in foreign_summary
        assert "这一轮结束后自动发出" not in foreign_summary, foreign_summary
    finally:
        panel.deleteLater()
        _pump_deferred()


# ====================================================== 2. 附件拒收一次可读
def _two_documents_one_rejected(tmp_path):
    """两份真实文本：大的那份占满预算（收下并说明会截断），小的那份被拒收。"""
    large = tmp_path / "SETTINGS-CHAN.md"
    large.write_text("验" * (MAX_TEXT_TOTAL_CHARS + 10), encoding="utf-8")
    rejected = tmp_path / "AGENTS.md"
    rejected.write_text("验收要求", encoding="utf-8")
    return large, rejected


def test_two_attachments_one_rejected_reports_the_reason_once(tmp_path):
    """P1-07：一处按文件给出拒收原因与恢复，已接收清单独立留在托盘。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        large, rejected = _two_documents_one_rejected(tmp_path)

        accepted = panel.add_attachments([large, rejected])
        _pump_deferred()

        assert accepted == [large.resolve()]
        assert panel.attachment_paths == [large.resolve()]
        chips = _chips(panel)
        assert len(chips) == 1 and chips[0].isVisibleTo(panel), "已接收清单独立且可见"

        notice = panel.attachment_notice_text()
        assert panel.attachment_notice_is_persistent() is True
        assert "AGENTS.md" in notice and "去掉一份再试" in notice, notice
        assert notice.count("AGENTS.md") == 1, f"同一份拒收原因只读一次：{notice!r}"
        assert notice.count("·") >= 1, f"按条可读（每份一条）：{notice!r}"
        # 托盘的重复说明行在这一侧收起：拒收归提示行，托盘只列已接收附件
        tray_note = panel.attachments.rejected_note
        assert tray_note.isVisibleTo(panel) is False, (
            "拒收原因在托盘说明行与提示行各说了一遍")
        assert panel.attachment_notice.isVisibleTo(panel) is True

        # 拒收事实保留：5 秒普通提示的定时路径清不掉它
        panel._clear_attachment_notice()
        assert "AGENTS.md" in panel.attachment_notice_text()
    finally:
        panel.hide()
        panel.deleteLater()
        _pump_deferred()


def test_rejected_attachment_reason_stays_once_for_a_simple_bad_file(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        blob = tmp_path / "setup.exe"
        blob.write_bytes(b"MZ\x90\x00binary")
        assert panel.add_attachments([blob]) == []
        _pump_deferred()
        notice = panel.attachment_notice_text()
        assert "exe" in notice, notice
        assert notice.count("setup.exe") <= 1, notice
        assert panel.attachments.rejected_note.isVisibleTo(panel) is False
        # 显式关闭后这条拒绝不再成立（托盘同样不再显示）
        panel.notice_close.click()
        _pump_deferred()
        assert panel.attachment_notice_text() == ""
        assert panel.attachments.rejected_note.isVisibleTo(panel) is False
    finally:
        panel.deleteLater()
        _pump_deferred()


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


# ============================================ 4. IME / 斜杠 / 纯附件 / 插话
def test_ime_preedit_enter_does_not_send_or_close_the_slash_palette(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.set_input_text("/")
        _pump_deferred()
        assert panel.slash_palette_open() is True

        QApplication.sendEvent(panel.input, QInputMethodEvent("xinzeng", []))
        _pump_deferred()
        assert panel._ime_composing is True
        QApplication.sendEvent(panel.input, QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Return,
            Qt.KeyboardModifier.NoModifier, ""))
        _pump_deferred()
        assert len(service.sent) == 1, "组合态 Enter 不许发送（只有忙时那一轮）"
        assert panel.slash_palette_open() is True

        commit = QInputMethodEvent("", [])
        commit.setCommitString("命令")
        QApplication.sendEvent(panel.input, commit)
        _pump_deferred()
        assert panel._ime_composing is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_escape_closes_the_slash_palette_without_touching_the_input(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.set_input_text("/n")
        _pump_deferred()
        assert panel.slash_palette_open() is True
        text_before = panel.input_text()
        cursor_before = panel.input.textCursor().position()
        QApplication.sendEvent(panel.input, QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Escape,
            Qt.KeyboardModifier.NoModifier, ""))
        _pump_deferred()
        assert panel.slash_palette_open() is False
        assert panel.slash_palette().isHidden() is True
        assert panel.input_text() == text_before
        assert panel.input.textCursor().position() == cursor_before
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_attachment_only_queue_keeps_its_empty_body_and_recall(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        doc = tmp_path / "data.csv"
        doc.write_text("a,b\n1,2\n", encoding="utf-8")
        assert panel.add_attachments([doc])
        panel.set_input_text("   ")
        assert panel.queue_message()
        app.processEvents()
        assert panel.queue_count() == 1
        item = panel._turn_queue.items()[0]
        assert item.text == ""
        assert item.attachments == (doc.resolve(),)
        assert "1 个附件" in panel.queue_strip.row_texts()[0]

        result = panel.recall_queued(item.message_id)
        assert result.ok is True
        assert result.text == ""
        assert panel.input_text() == ""
        assert panel.attachment_paths == [doc.resolve()]
        assert panel.queue_count() == 0
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_explicit_steer_still_targets_the_running_turn(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        panel.set_input_text("顺便看一眼日志")
        panel.send_message(steer=True)
        app.processEvents()
        steering = service.sent[-1][1].steering
        assert steering is not None and steering.pending_count == 1
        assert panel.queue_count() == 0, "插话不进下一轮队列"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================== 5. 三档窗口几何（offscreen）
@pytest.mark.parametrize("width,height", SIZES)
def test_queue_strip_and_notice_stay_above_the_composer_at_all_sizes(tmp_path, width, height):
    panel, _service = _busy_panel(tmp_path)
    try:
        panel.resize(width, height)
        panel.show()
        _pump_deferred()
        _queue(panel, "排队的一条消息")
        big, rejected = _two_documents_one_rejected(tmp_path)
        panel.add_attachments([big, rejected])
        _pump_deferred()

        strip = panel.queue_strip
        notice = panel.notice_row
        composer = panel.composer
        assert strip.isVisibleTo(panel)
        assert notice.isVisibleTo(panel)
        strip_rect = _rect_in_panel(panel, strip)
        notice_rect = _rect_in_panel(panel, notice)
        composer_rect = _rect_in_panel(panel, composer)
        assert strip_rect.width() > 0 and notice_rect.width() > 0
        assert strip_rect.bottom() <= composer_rect.top() + 1, (strip_rect, composer_rect)
        assert notice_rect.bottom() <= composer_rect.top() + 1, (notice_rect, composer_rect)
        assert strip_rect.left() >= 0 and strip_rect.right() <= panel.width()
        assert notice_rect.left() >= 0 and notice_rect.right() <= panel.width()
        # 行内文字不宽过宿主：窄档下折行而不是撑出窗口
        assert panel.attachment_notice.width() <= panel.width()
    finally:
        panel.hide()
        panel.deleteLater()
        _pump_deferred()


def test_queue_strip_clips_long_chip_text_and_keeps_remove_hit_target():
    strip = queue_mod.QueueStrip()
    try:
        long_text = "这是一条很长很长的排队消息，用来检查队列条在窄窗口下的截断与热区" * 2
        strip.render({
            "chips": ({"message_id": "m1", "first_line": long_text,
                       "full_text": long_text},),
            "summary": "排队 1 条",
            "detail": "回合进行中提交的消息按顺序排队，一条一个回合。",
            "can_send_now": True,
        })
        strip.show()
        _pump_deferred()
        labels = [label for label in strip.findChildren(QLabel)
                  if label.objectName() == "assistant-queue-item-text"]
        assert labels and labels[0].text() == f"1. {long_text[:queue_mod.CHIP_CHARS - 1]}…"
        assert labels[0].toolTip() == long_text
        remove = strip.findChild(QToolButton, "assistant-queue-item-remove")
        assert remove is not None
        assert remove.width() >= queue_mod.REMOVE_HIT_SIZE
        assert remove.height() >= queue_mod.REMOVE_HIT_SIZE
    finally:
        strip.hide()
        strip.deleteLater()
        _pump_deferred()
