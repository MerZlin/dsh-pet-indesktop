# -*- coding: utf-8 -*-
"""助手面板的附件：拖文件进来、输入栏粘图、失败得体（2026-10 实机反馈第三条）。

主人实测原话：助手窗「不能拖文件进来、不能在输入栏粘贴图片」。所以这里钉住三件事：

1. **整个面板区域**都能接住拖进来的本地文件（不只是输入框）——窗口本体接 drops，
   子控件不抢（Qt 的拖放路由：指针下的控件不接 drops 就交给父链，最终落到窗口）；
2. **Ctrl+V 粘图**走聊天窗同一条路：内存图先落成应用临时目录里的 PNG（不写用户
   目录），附件链只认路径，发送走既有 vision 内容段；
3. 二进制 / 超大 / 读完就没了：**给原因**、不崩、不静默。

附件本身复用 `pet/chat/attachment_tray.py`（与聊天窗同一份控件与上限口径），本文件
只断言助手这一侧的接线，不重复聊天的上限断言。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.attachments import CLIPBOARD_IMAGE_DIR  # noqa: E402
from pet.chat.attachment_tray import AttachmentChip  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 拖放/粘贴替身
def _file_mime(paths) -> QMimeData:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    return mime


def _drop(widget, mime) -> tuple[bool, bool]:
    """在 widget 上走一遍拖入 → 松开（返回两个 accept 结果）。"""
    enter = QDragEnterEvent(
        QPoint(4, 4), Qt.DropAction.CopyAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, enter)
    drop = QDropEvent(
        QPointF(4.0, 4.0), Qt.DropAction.CopyAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, drop)
    return enter.isAccepted(), drop.isAccepted()


def _chips(panel) -> list:
    return panel.attachments.findChildren(AttachmentChip)


def _sent_content(service) -> object:
    """最后一次 send 的那条 user 消息的 content（字符串或 [文本+图] 段列表）。"""
    return service.sent[-1][0][-1]["content"]


# ------------------------------------------------------------------ 窗口级拖放
def test_the_whole_panel_area_accepts_drops_not_only_the_input(tmp_path):
    """拖放落点纪律：窗口本体接 drops，中间容器不抢——Qt 才能把事件交到面板。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.acceptDrops() is True
        # 指针下这些容器都不接 drops（否则事件永远到不了窗口，只能拖进输入框）
        assert panel.conversation.acceptDrops() is False
        assert panel.conversation.viewport().acceptDrops() is False
        assert panel.empty_page.acceptDrops() is False
        # 输入框自己接（拖到输入框上时由 AttachmentTextEdit 处理）
        assert panel.input.acceptDrops() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_drop_far_from_the_input_area_still_attaches_the_file(tmp_path):
    """真的走一遍 Qt 的拖放路由（QWindow 级），落点在消息区、离输入框很远。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        handle = panel.windowHandle()
        assert handle is not None

        doc = tmp_path / "远处放进来的.txt"
        doc.write_text("从消息区拖进来的", encoding="utf-8")
        mime = _file_mime([doc])
        # 消息区中部（主区左侧、输入区上方），既不是输入框也不是附件条
        area = panel.conversation.geometry()
        spot = panel.main_frame.mapTo(panel, area.center())
        enter = QDragEnterEvent(
            QPoint(spot.x(), spot.y()), Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(handle, enter)
        drop = QDropEvent(
            QPointF(float(spot.x()), float(spot.y())), Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(handle, drop)
        app.processEvents()
        assert drop.isAccepted() is True
        assert panel.attachment_paths == [doc.resolve()]
    finally:
        panel.hide()
        panel.deleteLater()
        _pump_deferred()


def test_dropping_a_text_file_shows_a_chip_and_sends_its_content(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "会议记录.txt"
        doc.write_text("第三季度预算：先砍一半。", encoding="utf-8")

        _enter_ok, drop_ok = _drop(panel, _file_mime([doc]))
        assert drop_ok is True
        assert panel.attachment_paths == [doc.resolve()]

        chips = _chips(panel)
        assert len(chips) == 1
        assert chips[0].name_label.text() == "会议记录.txt"
        # 大小/类型在 chip 上说得出来（图标 + 文件名 + 大小）
        assert "B" in chips[0].meta_label.text()

        panel.set_input_text("这份预算说了什么")
        panel.send_message()

        content = _sent_content(service)
        assert isinstance(content, str)
        assert "第三季度预算：先砍一半。" in content
        # 附件在发送后仍能在消息里看到（落盘那条 user 消息带附件名）
        assert "附件：会议记录.txt" in panel.session.messages[-1].content
        # 发送后输入区清空附件，聊天记录里的附件名不被二次发送
        assert panel.attachment_paths == []
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_attachments_only_message_can_be_sent(tmp_path):
    """只有附件没有文字也能发（与聊天窗同一条口径）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "data.csv"
        doc.write_text("a,b\n1,2\n", encoding="utf-8")
        _drop(panel, _file_mime([doc]))
        assert panel.send_enabled() is True
        panel.send_message()
        assert service.sent, "只有附件时也必须真的发出去"
        assert "请查看附件" in panel.session.messages[-1].content
        assert "a,b" in str(_sent_content(service))
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_multiple_files_in_one_drop_all_attach_and_can_be_partly_removed(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        first = tmp_path / "a.txt"
        first.write_text("AAA", encoding="utf-8")
        second = tmp_path / "b.md"
        second.write_text("BBB", encoding="utf-8")
        _drop(panel, _file_mime([first, second]))
        assert panel.attachment_paths == [first.resolve(), second.resolve()]
        assert len(_chips(panel)) == 2

        # 点掉第二个 chip 上的移除键：只剩第一个，磁盘上的原文件不动
        chips = [chip for chip in _chips(panel) if chip.path == second.resolve()]
        assert chips
        chips[0].remove_button.click()
        _pump_deferred()
        assert panel.attachment_paths == [first.resolve()]
        assert second.is_file(), "移除附件不许动磁盘上的原文件"

        panel.set_input_text("看第一个")
        panel.send_message()
        content = str(_sent_content(service))
        assert "AAA" in content and "BBB" not in content
        assert "附件：a.txt" in panel.session.messages[-1].content
        assert "b.md" not in panel.session.messages[-1].content
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_dropping_a_file_onto_the_input_itself_also_attaches_it(tmp_path):
    """输入框自己有投放入口（AttachmentTextEdit），与面板级投放不冲突。"""
    panel, _, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "直接拖到输入框.txt"
        doc.write_text("拖到输入框", encoding="utf-8")
        _enter_ok, drop_ok = _drop(panel.input, _file_mime([doc]))
        assert drop_ok is True
        assert panel.attachment_paths == [doc.resolve()]
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 失败得体
def test_dropping_a_binary_file_reports_the_reason_without_crashing(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        blob = tmp_path / "setup.exe"
        blob.write_bytes(b"MZ\x90\x00binary")
        _enter_ok, drop_ok = _drop(panel, _file_mime([blob]))
        assert drop_ok is True, "拖进来要先接住，再用理由拒绝（不是静默吞掉）"
        assert panel.attachment_paths == []
        assert _chips(panel) == []
        assert "exe" in panel.attachment_notice_text()
        # 没有任何东西被发出去
        assert service.sent == []
        panel.set_input_text("还是说点别的")
        panel.send_message()
        assert ".exe" not in str(_sent_content(service))
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_file_that_disappears_before_send_is_reported_not_swallowed(tmp_path):
    """读完就没了（被删/被移走）也要说出来：消息里写明读不到，而不是空白。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "gone.txt"
        doc.write_text("会消失的内容", encoding="utf-8")
        _drop(panel, _file_mime([doc]))
        assert panel.attachment_paths == [doc.resolve()]
        doc.unlink()
        panel.set_input_text("读一下刚才那个")
        panel.send_message()
        content = str(_sent_content(service))
        # 原因要写进模型看到的那段（不是静默空着）：[读取失败：<原因>]
        assert "[读取失败" in content and "gone.txt" in content
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 粘贴图片
def test_pasting_a_clipboard_image_attaches_it_and_sends_a_vision_payload(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        QApplication.clipboard().setImage(image)

        panel.input.paste()
        _pump_deferred()

        paths = panel.attachment_paths
        assert len(paths) == 1 and paths[0].suffix == ".png"
        pasted = paths[0]
        # 落在应用自己的临时目录里，不写用户目录
        assert pasted.parent.name == CLIPBOARD_IMAGE_DIR
        assert len(_chips(panel)) == 1

        panel.set_input_text("这张图里是什么")
        panel.send_message()

        content = _sent_content(service)
        assert isinstance(content, list), "粘图必须走既有的多段 content（vision 通道）"
        assert content[0]["type"] == "text"
        assert content[1]["type"] == "image_url"
        assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
        # 发完把临时文件收回（会话结束不留垃圾）
        assert not pasted.exists()
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


def test_pasting_plain_text_still_pastes_text(tmp_path):
    """不把「粘文字」变成「粘截图」：剪贴板只有文本时照常输入。"""
    panel, _, _ = _panel(tmp_path)
    try:
        QApplication.clipboard().setText("普通一段文字")
        panel.input.paste()
        _pump_deferred()
        assert panel.input_text() == "普通一段文字"
        assert panel.attachment_paths == []
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


def test_a_dropped_url_is_not_turned_into_a_fake_attachment(tmp_path):
    """非文件内容（网页链接）不硬造附件：不新增附件，也不崩。"""
    panel, _, _ = _panel(tmp_path)
    try:
        mime = QMimeData()
        mime.setUrls([QUrl("https://example.com/a.txt")])
        _enter_ok, drop_ok = _drop(panel, mime)
        assert drop_ok is False, "非本地文件不该被当作附件接住"
        assert panel.attachment_paths == []
    finally:
        panel.deleteLater()
        _pump_deferred()
