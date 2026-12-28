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
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

DISPLAY_BLOCK = "\n\n附件：data.csv"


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
