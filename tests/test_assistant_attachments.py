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
import zipfile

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


def test_a_chip_carries_a_visible_delete_slot_and_a_human_meta_line(tmp_path):
    """D3.3 第 1 条：附件是**文件卡**——删除位常显、类型标签说人话。

    评审原话（`d33-ui-review.md` 第二节 1）："误拖一张只能关窗重来"、"chip 长得像
    禁用输入框，没有删除 affordance，元信息 `PY · 40 B` 偏开发者口吻"。三条都钉：
    删除位不靠悬停才出现；元信息里说的是"文本"这类类别词；类型标签是一枚独立控件。
    """
    panel, _service, _ = _panel(tmp_path)
    try:
        code = tmp_path / "voices.py"
        code.write_text("x = 1\n", encoding="utf-8")
        doc = tmp_path / "会议记录.txt"
        doc.write_text("第三季度预算", encoding="utf-8")
        _drop(panel, _file_mime([code, doc]))

        chips = {chip.path: chip for chip in _chips(panel)}
        chip = chips[code.resolve()]
        # ① 删除位常显：没有鼠标进入过，也不许躲起来
        assert chip.remove_button.isHidden() is False, "文件卡上必须有看得见的删除位"
        assert chip.remove_button.isVisibleTo(chip) is True
        # ② 类型标签是类别词，不是后缀大写
        assert chip.type_label.text() == "文本"
        assert "PY" not in chip.meta_label.text()
        assert chip.meta_label.text().strip() and "B" in chip.meta_label.text()
        # ③ 真的能删掉**这一张**，其余不动
        chip.remove_button.click()
        _pump_deferred()
        assert panel.attachment_paths == [doc.resolve()]
        assert code.is_file(), "移除附件不许动磁盘上的原文件"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_image_chip_says_it_is_an_image_not_a_suffix(tmp_path):
    """同一套类别词对图片也成立（判据复用 `attachment_is_image`，不是按后缀猜）。"""
    panel, _service, _ = _panel(tmp_path)
    try:
        shot = tmp_path / "shot.png"
        image = QImage(8, 8, QImage.Format.Format_ARGB32)
        image.fill(0xFF334455)
        assert image.save(str(shot))
        _drop(panel, _file_mime([shot]))
        chip = _chips(panel)[0]
        assert chip.type_label.text() == "图片"
        assert chip.remove_button.isHidden() is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_dropping_a_file_onto_the_input_itself_also_attaches_it(tmp_path):
    """输入框自己有投放入口（AttachmentTextEdit），与面板级投放不冲突。"""
    panel, _, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "直接拖到输入框.txt"
        doc.write_text("拖到输入框", encoding="utf-8")
        states = []
        panel.input.drop_active.connect(states.append)
        before = panel.state_label.text()
        _enter_ok, drop_ok = _drop(panel.input.viewport(), _file_mime([doc]))
        assert drop_ok is True
        assert panel.attachment_paths == [doc.resolve()]
        assert states == [True, False], "直接拖到输入框也要有进入/离开反馈"
        assert panel.state_label.text() == before, "投放后状态行要还原"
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


def test_a_file_that_disappears_before_send_blocks_the_turn(tmp_path):
    """读完就没了（被删/被移走）要当场拦下，不把空内容交给模型去点评。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "gone.txt"
        doc.write_text("会消失的内容", encoding="utf-8")
        _drop(panel, _file_mime([doc]))
        assert panel.attachment_paths == [doc.resolve()]
        doc.unlink()
        panel.set_input_text("读一下刚才那个")
        panel.send_message()
        _pump_deferred()
        assert service.sent == []
        assert "附件已不存在" in panel.attachment_notice_text()
        assert panel.input_text() == "读一下刚才那个"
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


def _docx(path, paragraphs) -> None:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)


def test_dropping_a_docx_reads_its_real_body(tmp_path):
    """`.docx` 不再只发文件名：拖进来后正文进入模型上下文。"""
    document = tmp_path / "盛一峰-简历.docx"
    _docx(document, ("盛一峰", "自动化测试 8300 条", "熟悉 Git / PR 评审"))
    panel, service, _ = _panel(tmp_path)
    try:
        _enter_ok, drop_ok = _drop(panel, _file_mime([document]))
        assert drop_ok is True
        assert panel.attachment_paths == [document.resolve()]
        panel.send_message()
        _pump_deferred()
        content = _sent_content(service)
        assert "盛一峰" in content
        assert "自动化测试 8300 条" in content
        assert "熟悉 Git / PR 评审" in content
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_broken_docx_is_refused_with_a_visible_reason(tmp_path):
    document = tmp_path / "坏掉.docx"
    document.write_bytes(b"not a zip")
    panel, service, _ = _panel(tmp_path)
    try:
        _enter_ok, drop_ok = _drop(panel, _file_mime([document]))
        assert drop_ok is True, "先接住，再用理由拒绝"
        assert panel.attachment_paths == []
        assert "读不了" in panel.attachment_notice_text()
        assert service.sent == []
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failure_between_validation_and_reading_still_blocks_the_turn(
        tmp_path, monkeypatch):
    """校验通过后文件又被改坏：取材失败必须终止发送，不能把失败描述当正文送模型。"""
    document = tmp_path / "简历.docx"
    _docx(document, ("盛一峰", "自动化测试"))
    panel, service, _ = _panel(tmp_path)
    try:
        panel.add_attachments([document])
        panel.set_input_text("看看这份简历")
        monkeypatch.setattr(
            panel.attachments, "validation_problems", lambda: [])
        document.write_bytes(b"not a zip")
        panel.send_message()
        _pump_deferred()
        assert service.sent == []
        assert "读不了" in panel.attachment_notice_text()
        assert panel.input_text() == "看看这份简历"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_attach_button_opens_a_real_file_picker(tmp_path, monkeypatch):
    document = tmp_path / "笔记.txt"
    document.write_text("内容", encoding="utf-8")
    captured = {}

    def fake_picker(*args, **kwargs):
        captured["filter"] = args[3] if len(args) > 3 else kwargs.get("filter", "")
        return [str(document)], ""

    monkeypatch.setattr(
        "pet.assistant.panel.QFileDialog.getOpenFileNames", fake_picker)
    panel, _, _ = _panel(tmp_path)
    try:
        panel.attach_button.click()
        _pump_deferred()
        assert panel.attachment_paths == [document.resolve()]
        assert "*.docx" in captured["filter"]
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------------------- A2 附件错误一直看得见
def test_a_rejected_attachment_stays_visible_until_the_user_acts(tmp_path):
    """A2：附件错误不是 5 秒闪烁——移除、修正或**显式关闭**之前一直看得见。

    旧行为：`attachments.notice`（超限/不支持/坏文件）走 `_flash_attachment_notice`，
    5 秒后自己消失。自动消失的失败提示等于没说：用户正低头找文件，抬头就只剩一句
    "我什么都没说过"。这里真等 5.6 秒（不是读内部标志），量的是屏幕上还有没有。
    """
    import time

    from PySide6.QtTest import QTest

    panel, service, _ = _panel(tmp_path)
    try:
        blob = tmp_path / "setup.exe"
        blob.write_bytes(b"MZ\x90\x00binary")
        _enter_ok, drop_ok = _drop(panel, _file_mime([blob]))
        assert drop_ok is True
        assert "exe" in panel.attachment_notice_text()
        assert panel.attachment_notice_is_persistent() is True, "这类提示不许自动消失"

        deadline = time.monotonic() + 5.6
        while time.monotonic() < deadline:
            QTest.qWait(40)
        assert "exe" in panel.attachment_notice_text(), (
            "5 秒之后附件错误还在（旧实现这时已经清了）")
        assert panel.attachment_notice.isVisibleTo(panel) is True

        # 显式关闭：只关提示，不动输入、不动附件、不改回合事实
        assert panel.notice_close.isVisibleTo(panel) is True, "持续提示必须有关掉它的手段"
        assert panel.notice_close.accessibleName() == "关闭提示"
        panel.notice_close.click()
        _pump_deferred()
        assert panel.attachment_notice_text() == ""
        assert panel.attachment_notice.isVisibleTo(panel) is False
        assert panel.attachment_notice_is_persistent() is False
        assert service.sent == []
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_removing_or_fixing_the_attachment_clears_its_own_problem_notice(tmp_path):
    """问题上说的是"这一批附件"，所以用户移除/换好之后那条提示就该收起来。"""
    panel, _, _ = _panel(tmp_path)
    try:
        good = tmp_path / "a.txt"
        good.write_text("AAA", encoding="utf-8")
        bad = tmp_path / "b.exe"
        bad.write_bytes(b"MZ\x90\x00binary")
        _drop(panel, _file_mime([good, bad]))
        assert panel.attachment_paths == [good.resolve()]
        assert "exe" in panel.attachment_notice_text()

        chips = [chip for chip in _chips(panel) if chip.path == good.resolve()]
        assert chips
        chips[0].remove_button.click()
        _pump_deferred()
        assert panel.attachment_paths == []
        assert panel.attachment_notice_text() == "", "用户动手了，这条提示不再成立"
        assert panel.attachment_notice_is_persistent() is False

        # 重新提交一次坏文件，改成好的那一份：说明也该跟着走掉
        _drop(panel, _file_mime([bad]))
        assert "exe" in panel.attachment_notice_text()
        fixed = tmp_path / "c.md"
        fixed.write_text("# 好了\n", encoding="utf-8")
        _drop(panel, _file_mime([fixed]))
        _pump_deferred()
        assert panel.attachment_paths == [fixed.resolve()]
        assert panel.attachment_notice_text() == "", "补上能用的文件，问题提示要收"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_missing_attachment_reason_is_not_a_five_second_flash(tmp_path):
    """发送前附件被删：原因是**附件问题**，所以它属于"一直看得见"的那一类。

    这条与上面 `test_a_file_that_disappears_before_send_blocks_the_turn` 同一场景，
    但问的是另一件事：同一个原因走的是哪种提示。A2 之前它走 5 秒闪烁（用户抬头就
    没了），A2 之后它必须留到用户重新附上/去掉附件或显式关掉。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        doc = tmp_path / "gone.txt"
        doc.write_text("会消失的内容", encoding="utf-8")
        _drop(panel, _file_mime([doc]))
        doc.unlink()
        panel.set_input_text("读一下刚才那个")
        panel.send_message()
        _pump_deferred()
        assert service.sent == []
        assert "附件已不存在" in panel.attachment_notice_text()
        assert panel.attachment_notice_is_persistent() is True
        # 5 秒定时器到点跑的那一个回调，不许把这条清掉
        panel._clear_attachment_notice()
        assert "附件已不存在" in panel.attachment_notice_text()
        assert panel.input_text() == "读一下刚才那个", "失败保留：输入一个字都不许丢"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ B5：两个入口同一个值
def test_the_chat_and_assistant_entries_pass_the_same_always_show_remove(tmp_path):
    """台账 §B5：同一产品的两个附件入口必须传同一个值，不是一个常显一个悬停。

    判据只有一条开关（`AttachmentTray(always_show_remove=...)`），它有两个产品入口：
    助手面板（这里是"文件卡"，D3.3 起常显）与聊天窗。这条守卫两边都真的建出来比：
    构造参数相同、画出来的芯片上那枚删除位同样常显、点掉之后同样只从列表里移除。
    谁把其中一侧改回去，这里就红——它防的正是"改一处漏一处"。
    """
    from pet.chat.widgets import ChatComposer

    panel, _service, _ = _panel(tmp_path)
    composer = ChatComposer()
    try:
        assistant_value = panel.attachments.always_show_remove
        chat_value = composer.attachment_strip.always_show_remove
        assert assistant_value is True
        assert chat_value == assistant_value, (
            f"两个入口传的不是同一个值：助手 {assistant_value!r} / 聊天窗 {chat_value!r}")

        for host, label in ((panel, "助手"), (composer, "聊天窗")):
            path = tmp_path / f"{label}.txt"
            path.write_text("x", encoding="utf-8")
            host.add_attachments([path])
            _pump_deferred()
            chips = (host.attachments if label == "助手" else host.attachment_strip).findChildren(
                AttachmentChip)
            chip = next(item for item in chips if item.path == path.resolve())
            assert chip.remove_button.isHidden() is False, f"{label}的芯片上没有常显的删除位"
            assert chip._always_show_remove is assistant_value
            chip.remove_button.click()
            _pump_deferred()
            assert path.resolve() not in (
                host.attachment_paths if label == "聊天窗" else host.attachments.attachment_paths)
    finally:
        composer.hide()
        composer.deleteLater()
        panel.deleteLater()
        _pump_deferred()
