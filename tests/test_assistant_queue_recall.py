# -*- coding: utf-8 -*-
"""R0：**排队消息撤回并编辑**（`MESSAGE-RECALL-IMPLEMENTATION-2026-11-22.md` Task R0）。

设计口径（`MESSAGE-RECALL-AND-EDIT-2026-11-22.md` §3A / §5 / §9.2）：

* 排队未派发的一条可以撤回：从队列里摘掉它，**其它条目的顺序一位不变**；
* 正文、光标、附件**完整**回到输入区；附件只接受身份/指纹/所有权都核对得上的那些，
  核对不上的**保留文字**并逐项说清是哪几个、为什么；
* 归还剪贴板临时附件**不物理删除**（只有用户后来明确丢弃这份草稿时才走既有清理）；
* 零模型请求、零新回合：撤回不是"再发一次"，也不是"发一遍再看结果"；
* 仍在异步取材（附件还在读）时先取消、等所有权收口再归还——不许一边写暂存一边归还。

装配复用 `tests/test_assistant_panel.py` 的 `_FakeService`（不跑线程、不联网），附件走
真的托盘与真的 `AttachmentRef` 指纹；只有"慢取材"那一条替换了
`panel.prepare_send_payload`（那一层本来就是 worker 线程上的纯函数）。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as panel_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import draft_store as draft_mod  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 工具
def _busy_panel(tmp_path):
    """面板 + 一个**真的在跑**的回合（忙时按发送才会入队）。"""
    panel, service, _cfg = _panel(tmp_path)
    panel.set_input_text("长任务")
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    assert panel._busy is True
    return panel, service


def _queue(panel, text: str, *, cursor: int | None = None) -> str:
    """忙时发一条 → 进队列；返回它的 message_id。"""
    panel.set_input_text(text)
    if cursor is not None:
        mark = panel.input.textCursor()
        mark.setPosition(int(cursor))
        panel.input.setTextCursor(mark)
    before = panel.queue_count()
    panel.send_message()
    app.processEvents()
    assert panel.queue_count() == before + 1, f"这一条没能入队：{text!r}"
    return panel._turn_queue.items()[-1].message_id


def _doc(tmp_path, name: str, body: str = "第三季度预算：先砍一半。") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _make_turn(panel, service, text: str = "先建一条会话") -> str:
    """真的发一轮并收口：会话从此在磁盘上有文件（才能切回来）。"""
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.finished.emit(rid, "好")
    app.processEvents()
    asst_session.store(panel.config).flush()
    return panel._current_session_id()


def _two_sessions(panel, service) -> tuple[str, str]:
    """→ (甲的 id, 乙的 id)，两条都在磁盘上有文件。"""
    first = _make_turn(panel, service, "甲的第一轮")
    panel.new_session()
    _pump_deferred()
    second = _make_turn(panel, service, "乙的第一轮")
    assert first != second
    return first, second


def _cursor(panel) -> int:
    return panel.input.textCursor().position()


def _pasted_png(panel) -> Path:
    """真的走一次 Ctrl+V：托盘收到的是我们自己的剪贴板临时文件。"""
    image = QImage(8, 6, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.magenta)
    QApplication.clipboard().setImage(image)
    panel.input.paste()
    _pump_deferred()
    paths = list(panel.attachment_paths)
    assert paths and paths[0].name.startswith("paste-"), paths
    return paths[-1]


def _sent_text(service, index: int) -> str:
    messages = service.sent[index][0]
    return "\n".join(str(dict(message).get("content") or "") for message in messages)


def _drain(seconds: float) -> None:
    """把事件循环空跑一小段（让短命 worker 线程收尾，不猜时序）。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def _journal_text(panel) -> str:
    """本会话回合流水里的全部文字（"零 user_intent" 的落盘侧证据）。"""
    from pet.assistant import turn_journal

    folder = turn_journal.journal_dir(panel.config, panel._current_session_id())
    if folder is None or not folder.is_dir():
        return ""
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in folder.iterdir() if path.is_file())


# ================================================================ 1. 正文/光标/顺序
def test_recalling_one_queued_message_brings_back_text_and_cursor_and_keeps_order(tmp_path):
    """§3A-1/2：摘掉指定那条、**其它条目顺序一位不变**，正文与光标一起回来。"""
    panel, service = _busy_panel(tmp_path)
    try:
        first = _queue(panel, "第一件")
        second = _queue(panel, "第二件带错字", cursor=3)
        third = _queue(panel, "第三件")
        assert panel.queued_items() == ("第一件", "第二件带错字", "第三件")
        sent_before = len(service.sent)
        bubbles_before = len(panel._bubbles)

        result = panel.recall_queued(second)

        assert result.ok is True, result
        assert panel.input_text() == "第二件带错字", "正文必须完整回到输入区"
        assert _cursor(panel) == 3, "光标也要一起回来（不是打回行首）"
        assert panel.queued_items() == ("第一件", "第三件"), (
            "撤掉的那条离开队列，其它条目顺序一位不变")
        assert panel.queue_count() == 2
        assert len(service.sent) == sent_before, "撤回零模型请求"
        assert len(panel._bubbles) == bubbles_before, "撤回不产生用户气泡（零新回合）"
        assert "第二件带错字" not in _journal_text(panel), (
            "撤回零 user_intent：这一句一个字都不许进回合流水")
        assert panel._turn_queue.get(first) is not None
        assert panel._turn_queue.get(third) is not None
        assert panel._turn_queue.get(second) is None

        rows = panel.queue_strip.row_texts()
        assert rows == ["1. 第一件", "2. 第三件"], rows

        # 顺序真的没被改：本轮结束后派发的是「第一件」，不是「第三件」
        service.finished.emit(service.sent[-1][2], "答")
        app.processEvents()
        assert len(service.sent) == sent_before + 1
        assert "第一件" in _sent_text(service, -1)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 2. 附件完整归还
def test_closing_restores_queued_text_and_attachments_to_the_draft(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path, "会议记录.txt")
        assert panel.add_attachments([doc])
        _queue(panel, "看看记录")
        assert not panel.attachment_paths

        panel.close()

        assert panel.queue_count() == 0
        assert panel.input_text() == "看看记录"
        assert panel.attachment_paths == [doc]
        draft = draft_mod.DraftStore(panel.config, panel._current_session_id()).read().draft
        assert draft.text == panel.input_text()
        assert [ref.name for ref in draft.refs] == [doc.name]
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_recalling_a_queued_message_puts_its_attachments_back(tmp_path):
    """§3A-2/§5：附件按账本核对得上就重挂原文件，且**不物理删除**任何一份。"""
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path, "会议记录.txt")
        sheet = _doc(tmp_path, "预算说明.md", "一、总则\n二、细则\n")
        assert len(panel.add_attachments([str(doc), str(sheet)])) == 2
        key = _queue(panel, "看看这两份")

        result = panel.recall_queued(key)

        assert result.ok is True, result
        assert panel.input_text() == "看看这两份"
        assert sorted(path.name for path in panel.attachment_paths) == [
            "会议记录.txt", "预算说明.md"], "核对得上的附件要重新挂回托盘"
        assert tuple(result.missing) == (), result.missing
        assert doc.is_file() and sheet.is_file(), "归还附件不许删掉原文件"
        assert panel.attachment_notice_is_persistent() is False, "一切完整时不该有长期问题行"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_recalled_attachment_that_changed_is_reported_item_by_item(tmp_path):
    """§5/§9.2：核对不上就**保留文字**、逐项指出缺失，绝不把变了的文件挂回去。"""
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path, "预算.txt", "先砍一半")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "按这份预算来")
        doc.write_text("不砍了，全给", encoding="utf-8")

        result = panel.recall_queued(key)

        assert panel.input_text() == "按这份预算来", "附件核对不上也要把文字还回来"
        assert panel.attachment_paths == [], "变了的文件一个都不许挂回去"
        assert result.ok is True
        assert len(result.missing) == 1, result.missing
        assert "预算.txt" in result.missing[0]
        assert "变" in result.missing[0], result.missing[0]
        assert panel.attachment_notice_is_persistent() is True, "这类问题必须持续可见"
        assert "预算.txt" in panel.attachment_notice_text()
        # 真的不发送：把新内容当成旧输入发出去是最坏的结局
        assert "不砍了，全给" not in repr(service.sent)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_recalled_attachment_that_vanished_is_reported_not_attached(tmp_path):
    """文件没了 = 核对不上：同一句"保留文字 + 逐项指出"，不是静默少挂一个。"""
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path, "会议记录.txt")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "参考这份会议记录")
        doc.unlink()

        result = panel.recall_queued(key)

        assert panel.input_text() == "参考这份会议记录"
        assert panel.attachment_paths == []
        assert len(result.missing) == 1 and "会议记录.txt" in result.missing[0]
        assert panel.attachment_notice_is_persistent() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3. 剪贴板临时文件
def test_a_pasted_image_recalled_from_the_queue_is_never_deleted(tmp_path):
    """§3A-3：归还路径**不调用** `discard_clipboard_cache`；明确丢弃才收。"""
    panel, service = _busy_panel(tmp_path)
    try:
        pasted = _pasted_png(panel)
        key = _queue(panel, "这张图里是什么")
        assert pasted.is_file()

        result = panel.recall_queued(key)

        assert result.ok is True, result
        assert pasted.is_file(), "撤回不许把归还的剪贴板附件物理删掉"
        assert [path.name for path in panel.attachment_paths] == [pasted.name]
        assert tuple(result.missing) == ()

        # 反面：用户后来**明确丢弃**（全部撤销）时，既有清理照旧生效
        pasted_again = _pasted_png(panel)
        _queue(panel, "再来一次")
        assert pasted_again.is_file()
        panel.clear_queued()
        app.processEvents()
        assert not pasted_again.exists(), "明确丢弃才走既有清理（这条路径不许被改坏）"
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 4. 重复点击
def test_recalling_the_same_message_twice_changes_nothing_the_second_time(tmp_path):
    """重复点击幂等：第二次不再还原、不再挂附件、不再写第二份正文。"""
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path, "会议记录.txt")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "看看这份")

        first = panel.recall_queued(key)
        second = panel.recall_queued(key)

        assert first.ok is True
        assert second.ok is False
        assert second.status == "not_queued", second
        assert panel.input_text() == "看看这份", "第二次不许把正文再拼一遍"
        assert [path.name for path in panel.attachment_paths] == ["会议记录.txt"]
        assert panel.queue_count() == 0
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 5. 关窗重开
def test_a_recalled_message_survives_closing_and_reopening_the_window(tmp_path):
    """§6/§7-6：撤回后落成草稿，**关窗重开**（另起一个面板）原文与附件都还在。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("长任务")
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    reopened = None
    try:
        doc = _doc(tmp_path, "会议记录.txt")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "傍晚再看这份")
        assert panel.recall_queued(key).ok is True

        session = panel._current_session_id()
        stored = draft_mod.DraftStore(cfg, session).read()
        assert stored.ok and stored.draft.text == "傍晚再看这份", (
            "撤回之后这份输入必须已经是本会话的草稿")
        assert [ref.name for ref in stored.draft.refs] == ["会议记录.txt"]

        service.finished.emit(rid, "答")
        app.processEvents()
        asst_session.store(cfg).flush()

        # 关窗：真的走一次 `close()`（它把输入区落成草稿），再**另起一个面板**打开同一会话
        panel.close()
        panel.deleteLater()
        _pump_deferred()
        reopened, _service2, _cfg2 = _panel(tmp_path)  # 同一个 tmp 配置目录 = 同一份磁盘状态
        reopened.select_session(session)
        _pump_deferred()

        assert reopened.input_text() == "傍晚再看这份", "关窗重开：原文必须还在"
        assert [path.name for path in reopened.attachment_paths] == ["会议记录.txt"]
    finally:
        if reopened is not None:
            reopened.deleteLater()
        _pump_deferred()


# ================================================================ 6. 长文 + 多附件
def test_a_long_chinese_text_with_several_attachments_is_recalled_whole(tmp_path):
    """§7-1：超长中文 + 三份附件 —— 一个字都不许截，一份都不许少。"""
    panel, service = _busy_panel(tmp_path)
    try:
        long_text = ("这一句很长，而且带中文标点。\n" * 300).strip()
        assert len(long_text) > 2000
        docs = [_doc(tmp_path, f"材料{i}.txt", f"第{i}份的内容") for i in range(1, 4)]
        assert len(panel.add_attachments([str(path) for path in docs])) == 3
        key = _queue(panel, long_text)

        result = panel.recall_queued(key)

        assert result.ok is True
        assert panel.input_text() == long_text, "长文必须逐字还回来"
        assert sorted(path.name for path in panel.attachment_paths) == [
            "材料1.txt", "材料2.txt", "材料3.txt"]
        assert tuple(result.missing) == ()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 7. 输入区已有新内容
def test_a_recall_never_clobbers_what_the_user_is_typing_right_now(tmp_path):
    """输入区里已经有新打的字：两句都留着（不许拿撤回的那句盖掉用户的输入）。"""
    panel, service = _busy_panel(tmp_path)
    try:
        key = _queue(panel, "排队那句")
        panel.set_input_text("现在正在打的新一句")

        result = panel.recall_queued(key)

        assert result.ok is True
        assert panel.input_text() == "现在正在打的新一句\n\n排队那句"
        assert _cursor(panel) == len(panel.input_text()), "光标落在撤回的那句后面"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 8. 撤回之后真的能重发
def test_the_recalled_draft_can_be_sent_again_with_its_attachments(tmp_path):
    """撤回 → 改完 → 重发：附件真的跟着走（不是只有界面上挂着）。"""
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path, "会议记录.txt", "第三季度预算：先砍一半。")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "看看这份会议记录")
        assert panel.recall_queued(key).ok is True

        service.finished.emit(service.sent[-1][2], "答")
        app.processEvents()
        assert panel._busy is False

        panel.set_input_text("看看这份会议记录（改过的）")
        panel.send_message()
        app.processEvents()

        assert len(service.sent) == 2, "改完之后重发必须真的成为一个新回合"
        body = _sent_text(service, -1)
        assert "改过的" in body
        assert "会议记录.txt" in body, "撤回时挂回去的附件要真的进这一轮的请求"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 9. 跨会话归属
def test_a_queued_message_from_another_session_is_not_recalled_into_this_one(tmp_path):
    """复审 Important 1：撤回**先核归属**——别的会话排的那条不许被带进当前会话。

    判据：拒绝时队列项**原样留着**（一个字都没丢）、正文不进当前输入区、附件不挂到
    当前会话；切回它自己的会话之后，同一个 id 可以正常撤回（逐字 + 逐份）。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        _pump_deferred()

        # 在甲里跑一轮，排一条（忙时提交 = 入队），再停下：停止优先于队列
        panel.set_input_text("甲的长任务")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        app.processEvents()
        doc = _doc(tmp_path, "甲的材料.txt")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "甲排队的这句")
        panel.stop_button.click()
        app.processEvents()
        service.stopped.emit(rid)
        app.processEvents()
        assert panel._busy is False, "停下之后才允许切会话"

        # 切到乙：这一条现在是"上一个会话"的
        panel.select_session(second)
        _pump_deferred()
        assert panel.queue_count() == 1, "跨会话也不许丢"

        result = panel.recall_queued(key)

        assert result.ok is False
        assert result.status == "other_session", result
        assert "会话" in result.reason, result.reason
        assert panel.input_text() == "", "别的会话的正文不许进当前输入区"
        assert panel.attachment_paths == [], "别的会话的附件不许挂到当前会话"
        assert panel.queue_count() == 1, "拒绝归还时队列项必须原样保留"
        assert panel._turn_queue.get(key) is not None
        assert panel._turn_queue.get(key).text == "甲排队的这句"
        assert key in panel._queue_paths, "拒绝归还时附件账也不许动"
        assert "会话" in panel.attachment_notice_text(), panel.attachment_notice_text()

        # 切回甲：同一条这次可以正常撤回
        panel.select_session(first)
        _pump_deferred()
        result = panel.recall_queued(key)

        assert result.ok is True, result
        assert panel.input_text() == "甲排队的这句", "回到它自己的会话就该原样还给输入区"
        assert [path.name for path in panel.attachment_paths] == ["甲的材料.txt"]
        assert panel.queue_count() == 0
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 10. 逐字恢复
def test_a_recall_restores_leading_trailing_whitespace_and_the_cursor_verbatim(tmp_path):
    """复审 Important 2：召回**逐字**恢复（首尾空格/换行 + 中间光标），发送仍按现有规范。

    队列条的显示与真正发出去的那一句照旧是 `strip()` 之后的样子（既有产品口径），
    只有"还回输入区"这一条路必须一个字符都不差——否则用户改过的正文与光标位置就
    被系统悄悄改写了。
    """
    panel, service = _busy_panel(tmp_path)
    try:
        raw = "  第一行\n\n  第二行  \n"
        panel.set_input_text(raw)
        mark = panel.input.textCursor()
        mark.setPosition(6)  # 落在两段之间（不是行首、也不是行尾）
        panel.input.setTextCursor(mark)
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1
        item = panel._turn_queue.items()[-1]

        assert item.text == raw.strip(), "真正发送用的仍是现有规范（去掉首尾空白）"
        assert item.as_chip()["full_text"] == raw.strip(), "队列条显示口径不变"

        result = panel.recall_queued(item.message_id)

        assert result.ok is True, result
        assert panel.input_text() == raw, "召回必须逐字恢复（含首尾空格与换行）"
        assert _cursor(panel) == 6, "光标要按未裁剪的正文还原"

        # 真的按规范发送：再排一条带首尾空白的，收口后自动派发，请求里是裁剪后的那句
        panel.set_input_text("\n  再看一下这个  \n")
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1
        service.finished.emit(service.sent[-1][2], "答")
        app.processEvents()
        assert len(service.sent) == 2, "队列里的这一条要真的发出去"
        user_messages = [dict(message) for message in service.sent[-1][0]
                         if dict(message).get("role") == "user"]
        assert user_messages, service.sent[-1][0]
        assert user_messages[-1]["content"] == "再看一下这个", (
            "实际发送仍沿用 strip 规范，逐字恢复只属于召回这一条路")
    finally:
        panel.deleteLater()
        _pump_deferred()
# ================================================================ 11. 准备中撤回
def test_recalling_while_the_dispatch_is_still_reading_attachments_cancels_it(tmp_path, monkeypatch):
    """§9.2：附件还在异步取材时撤回 → **先取消、等所有权收口**，再把原文还回来。

    三条判据都必须是事实：① 零模型请求（取材没读完就停）；② 原文与附件回到输入区且
    附件文件没被删；③ 队列里不再有这一条（不会在读完之后又发出去）。

    "取材还在读"由 **worker 自己立的事件**证明，不由秒数猜：替身（与生产
    `prepare_send_payload` 同一个签名，含 `on_progress`）一进到取材里就停在
    `release` 上；撤回只在面板的真状态满足"这一条挂在派发账上 + 取材线程已进入"时
    发出，撤回之后才放行 worker。窗口因此是构造出来的事实，与机器快慢无关。
    """
    from pet.chat.attachment_tray import AttachmentSendPayload

    reading = threading.Event()
    release = threading.Event()

    def slow_prepare(snapshot, *, on_progress=None):
        if on_progress is not None:
            on_progress()      # 与生产同一条"还在动"记号
        reading.set()
        release.wait(10.0)     # 取材被挡在这里 = 还在读；10 秒只是死锁兜底
        return AttachmentSendPayload(paths=tuple(snapshot))

    monkeypatch.setattr(panel_mod, "prepare_send_payload", slow_prepare)

    panel, service = _busy_panel(tmp_path)
    poll = None
    try:
        doc = _doc(tmp_path, "会议记录.txt")
        assert panel.add_attachments([str(doc)])
        key = _queue(panel, "发出去之前再想想")
        sent_before = len(service.sent)
        recalls = {}

        def recall_once_reading():
            """判据是面板此刻的真状态，不是"过了多少毫秒"。"""
            if not reading.is_set() or key not in panel._queue_dispatching:
                return
            poll.stop()
            recalls["result"] = panel.recall_queued(key)
            # "当场有答复"是屏上的事实：这一下立刻有一句"正在取消"，
            # 而不是等取材收口之后才出声。
            recalls["notice"] = panel.attachment_notice_text()
            release.set()      # 撤回之后才放行取材线程

        poll = QTimer(panel)
        poll.setInterval(10)
        poll.timeout.connect(recall_once_reading)
        poll.start()
        # 本轮收口 → 队列自动派发 → 进嵌套事件循环等取材；撤回就在那个窗口里发生
        service.finished.emit(service.sent[-1][2], "答")
        app.processEvents()

        assert "result" in recalls, "取材期间点撤回必须当场有答复（不许静默吞掉）"
        assert recalls["result"].status == "cancelling", recalls["result"]
        assert recalls["notice"].startswith("正在取消"), recalls["notice"]
        assert len(service.sent) == sent_before, "取材被取消 = 这一轮零模型请求"
        assert panel.preparing_attachments() is False, "所有权收口之后才归还"
        assert panel.input_text() == "发出去之前再想想", "原文要还回来"
        assert [path.name for path in panel.attachment_paths] == ["会议记录.txt"]
        assert doc.is_file(), "归还的附件不许删"
        assert panel.queue_count() == 0, "这一条不许在读完之后又发出去"
        assert panel._turn_queue.get(key) is None
        assert panel._queue_paths == {}, "撤回之后队列的附件账不许留残留（只摘账，不回收文件）"
    finally:
        release.set()          # 失败路径也不把取材线程留到下一个用例
        if poll is not None:
            poll.stop()
        _drain(0.8)            # 让那条取材线程自己收尾（不猜时序）
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 12. 词表
def test_the_queue_words_are_one_set_and_all_say_cancel(tmp_path):
    """R1 词表：单条「取消这一条，放回输入框」、批量「全部取消」、回执「没有取消：…」。

    为什么要盯着字面：同一件事在队列条上曾经有「撤回 / 撤销」两套说法，而撤不动的那几条
    点完什么都不说（只有"别的会话"那一条会出声）。这里按**屏上真控件**读，不读常量。
    """
    from PySide6.QtWidgets import QToolButton

    panel, _service = _busy_panel(tmp_path)
    try:
        _queue(panel, "取消看看")
        strip = panel.queue_strip
        assert strip.clear_button.text() == "全部取消"
        assert strip.clear_button.accessibleName() == "取消队列里的全部消息"
        removes = strip.findChildren(QToolButton, "assistant-queue-item-remove")
        assert len(removes) == 1
        assert removes[0].toolTip().startswith("取消这一条，放回输入框"), (
            removes[0].toolTip())
        assert removes[0].accessibleName() == "取消排队的第 1 条，放回输入框"

        # 撤不动的那一条也要有回执：词表统一成「没有取消：…」，不许静默。
        result = panel.recall_queued("no-such-message")
        assert result.status == "not_queued"
        assert result.reason.startswith("没有取消："), result.reason
        assert panel.attachment_notice_text().startswith("没有取消："), (
            panel.attachment_notice_text())
        assert panel.queue_count() == 1, "点空的那一下不许动队列"

        # 边界：没指定哪一条也是同一句回执；批量那一枚在空队列上点也要出声。
        assert panel.recall_queued("").reason.startswith("没有取消：")
        assert panel.clear_queued() == 1
        assert panel.clear_queued() == 0
        assert panel.attachment_notice_text() == "没有取消：队列里已经没有排队的消息", (
            panel.attachment_notice_text())
    finally:
        panel.deleteLater()
        _pump_deferred()
