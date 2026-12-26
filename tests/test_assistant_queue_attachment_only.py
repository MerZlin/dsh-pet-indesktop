# -*- coding: utf-8 -*-
"""F-06：忙时只带附件、无正文的排队消息。

真实 `TurnQueue` 与真实面板队列公共缝：有附件时空正文可排队（正文保持空），
无正文无附件仍拒绝；纯附件按既有单一 fallback 自动/手动派发一次，召回归还附件，
三条路径都不重复拼附件块。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import turn_queue as queue_mod  # noqa: E402
from pet.assistant.turn_queue import TurnQueue  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

DISPLAY_BLOCK = "\n\n附件：data.csv"


def _busy_panel(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    panel.set_input_text("长任务")
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    assert panel._busy is True
    return panel, service


def _doc(tmp_path: Path) -> Path:
    path = tmp_path / "data.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    return path


def _sent_content(service, index: int) -> str:
    messages = service.sent[index][0]
    return "\n".join(str(dict(message).get("content") or "") for message in messages)


def _user_bubbles(panel):
    return [bubble for bubble in panel._bubbles if bubble.role == "user"]


def _assert_dispatched_once(panel, service, doc: Path, index: int) -> None:
    content = _sent_content(service, index)
    assert "请分析这些附件。" in content, content
    assert "附件：data.csv" in content, content
    assert content.count("请分析这些附件。") == 1, content
    assert content.count(DISPLAY_BLOCK) <= 1, content
    assert panel.session.messages[-1].role == "user"
    display = panel.session.messages[-1].content
    assert "请查看附件" in display, display
    assert display.count(DISPLAY_BLOCK) == 1, display
    assert display.count("data.csv") == 1, display
    bubbles = _user_bubbles(panel)
    assert sum("请查看附件" in bubble.text() for bubble in bubbles) == 1, (
        [bubble.text() for bubble in bubbles])
    assert bubbles[-1].text().count(DISPLAY_BLOCK) == 1, bubbles[-1].text()
    assert panel.queue_count() == 0


def test_offer_accepts_empty_body_only_when_attachments_exist():
    queue = TurnQueue()
    rejected = queue.offer("", attachments=())
    assert rejected.accepted is False
    assert rejected.code == queue_mod.CODE_EMPTY
    assert queue.count() == 0

    rejected_blank = queue.offer("  \n", attachments=())
    assert rejected_blank.accepted is False
    assert rejected_blank.code == queue_mod.CODE_EMPTY

    doc = Path("data.csv")
    accepted = queue.offer("", attachments=(doc,), session_id="s1")
    assert accepted.accepted is True, accepted
    item = queue.items()[0]
    assert item.text == "", "纯附件条目正文必须保持为空"
    assert item.attachments == (doc,)
    assert item.as_chip()["full_text"] == ""
    assert item.display_text.count("附件：data.csv") == 1


def test_empty_message_without_attachments_is_still_rejected(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        assert panel.input_text().strip() == ""
        assert not panel.queue_message("")
        app.processEvents()
        assert panel.queue_count() == 0
        assert len(service.sent) == 1
        assert "没有可排队的内容" in panel.attachment_notice_text()

        panel.set_input_text("   ")
        assert not panel.queue_message("")
        app.processEvents()
        assert panel.queue_count() == 0
        assert "没有可排队的内容" in panel.attachment_notice_text()

        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        panel.set_input_text("   ")
        assert panel.queue_message("")
        app.processEvents()
        assert panel.queue_count() == 1
        assert panel._turn_queue.items()[0].text == ""
        assert panel.attachment_paths == [], "入队成功后附件离开托盘等待派发"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_attachment_only_queue_auto_dispatches_once_without_duplicate_block(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        assert panel.input_text() == ""
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1
        item = panel._turn_queue.items()[-1]
        assert item.text == ""
        assert panel.queued_items() == ("",)
        assert panel.attachment_paths == [], "入队后附件离开托盘等待派发"
        assert "1 个附件" in panel.queue_strip.row_texts()[0]

        rid = service.sent[-1][2]
        service.finished.emit(rid, "答")
        app.processEvents()
        assert wait_for_qt(lambda: len(service.sent) == 2, budget=15), (
            f"纯附件没有自动派发：state={panel.state_text()!r} "
            f"queue={panel.queued_items()!r} held={panel.queue_held()}"
        )
        _assert_dispatched_once(panel, service, doc, 1)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_attachment_only_queue_manual_dispatch_once_without_duplicate_block(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1
        panel.hold_queue()
        assert panel.queue_held() is True

        rid = service.sent[-1][2]
        service.finished.emit(rid, "答")
        app.processEvents()
        assert wait_for_qt(lambda: panel._busy is False, budget=15)
        assert len(service.sent) == 1, "hold 后不许自动派发"
        assert panel.queue_count() == 1

        assert panel.release_queued() is True
        assert wait_for_qt(lambda: len(service.sent) == 2, budget=15), (
            f"纯附件手动派发失败：state={panel.state_text()!r} "
            f"queue={panel.queued_items()!r} held={panel.queue_held()}"
        )
        assert panel.queue_held() is False
        _assert_dispatched_once(panel, service, doc, 1)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_attachment_only_queue_dispatches_on_harness_with_single_fallback(tmp_path):
    from tests import test_assistant_harness_attachments as harness

    panel, lane, fake, _workspace = harness._panel(tmp_path)
    try:
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        assert panel.input_text() == ""
        assert panel.queue_message()
        assert panel.queue_count() == 1
        assert panel._turn_queue.items()[0].text == ""

        assert panel.release_queued(), (
            f"纯附件未在 Harness 派发：state={panel.state_text()!r} "
            f"queue={panel.queued_items()!r} held={panel.queue_held()}")
        assert len(fake.turns) == 1, (
            f"没有提交到 Harness：queue={panel.queued_items()!r} "
            f"state={panel.state_text()!r}")
        structured = fake.turns[0].kwargs["context"].structured
        assert structured["userText"] == "请分析这些附件。"
        display = structured["displayText"]
        assert display.count("附件：data.csv") == 1, display
        assert display.count(DISPLAY_BLOCK) == 1, display
        bubbles = _user_bubbles(panel)
        assert len(bubbles) == 1, [bubble.text() for bubble in bubbles]
        assert bubbles[0].text().count(DISPLAY_BLOCK) == 1, bubbles[0].text()
        assert panel.queue_count() == 0
    finally:
        harness._release(panel)


def test_recalling_attachment_only_entry_restores_attachment_without_block(tmp_path):
    panel, service = _busy_panel(tmp_path)
    try:
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1
        key = panel._turn_queue.items()[0].message_id

        result = panel.recall_queued(key)
        assert result.ok is True, result
        assert result.text == ""
        assert panel.input_text() == "", "正文保持空，不合成假正文"
        assert DISPLAY_BLOCK not in panel.input_text()
        assert panel.attachment_paths == [doc.resolve()]
        assert len(panel.attachment_paths) == 1
        assert panel.queue_count() == 0
        assert len(service.sent) == 1, "召回不得产生任何新回合"
    finally:
        panel.deleteLater()
        _pump_deferred()
