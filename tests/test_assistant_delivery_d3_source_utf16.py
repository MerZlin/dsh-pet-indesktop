# -*- coding: utf-8 -*-
"""DELIVERY D3 补充回归 + 公共 UTF-16 光标入口。

D3 主回归在 `tests/test_assistant_delivery_lane_regressions.py`（卡片来源不清同文草稿、
输入框答复按提交 revision 保留在途改字）。这里补三条同源边界：

* 输入框答复在途 owner/epoch 变了 → 成功回执也不清输入；
* 输入框答复在途挂上的附件 → 清掉已提交文字后附件仍在；
* 折叠粘贴 / 非 BMP 字符经 `panel._set_composer_cursor` 与队列撤回归还时按 UTF-16 映射。
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.paste_fold import fold_label  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_delivery_lane_regressions import (  # noqa: E402
    _mount_question,
    _release,
    _SlowQuestionClient,
)
from tests.test_assistant_queue_recall import (  # noqa: E402
    _busy_panel,
    _cursor,
    _queue,
    _pump_deferred,
)
from pet.chat import question_card as question_mod  # noqa: E402

app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_real_harness(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))


def test_d3_input_answer_preserves_text_after_epoch_changed(tmp_path):
    panel, lane, card = _mount_question(tmp_path, _SlowQuestionClient())
    client = lane.turn.client
    try:
        panel.set_input_text("继续")
        panel.send_message()
        assert client.entered.wait(2)
        # 提交现场变了（同文本也不认旧现场）：epoch 推进即失效。
        panel._composer_epoch += 1
        client.release.set()
        assert wait_for_qt(lambda: card.status == question_mod.STATUS_ANSWERED, 5)
        assert panel.input_text() == "继续", "旧 epoch 的成功回执不得清当前输入"
    finally:
        _release(panel)


def test_d3_input_answer_preserves_attachment_added_in_flight(tmp_path):
    panel, lane, card = _mount_question(tmp_path, _SlowQuestionClient())
    client = lane.turn.client
    try:
        doc = tmp_path / "途中附件.txt"
        doc.write_text("在途挂上的附件", encoding="utf-8")
        panel.set_input_text("继续")
        panel.send_message()
        assert client.entered.wait(2)
        assert panel.add_attachments([doc])
        client.release.set()
        assert wait_for_qt(lambda: card.status == question_mod.STATUS_ANSWERED, 5)
        assert panel.input_text() == "", "提交文字仍在现场，成功回执应清空"
        assert doc in panel.attachment_paths, "在途附件必须保留"
    finally:
        _release(panel)


def test_composer_cursor_uses_utf16_and_maps_folded_document(tmp_path):
    panel, _lane, _card = _mount_question(tmp_path, _SlowQuestionClient())
    try:
        panel.set_input_text("甲🐟")
        panel._set_composer_cursor(2)  # 代理对中间：退到该字符起点
        assert panel.input.textCursor().position() == 1
        panel._set_composer_cursor(99)
        assert panel.input.textCursor().position() == 3
        panel._set_composer_cursor("坏值")
        assert panel.input.textCursor().position() == 0

        panel.set_input_text("")
        panel.input.insertPlainText("甲🐟")
        body = "abc" * 1100
        mime = QMimeData()
        mime.setText(body)
        panel.input.insertFromMimeData(mime)
        assert panel.input.display_text().startswith("甲🐟" + fold_label(len(body)))
        cursor = panel.input.textCursor()
        cursor.setPosition(4)
        panel.input.setTextCursor(cursor)
        assert panel.input.plain_cursor_position() == 3 + len(body)

        panel._set_composer_cursor(3 + len(body))
        assert panel.input.textCursor().position() == 4
        panel._set_composer_cursor(3)
        assert panel.input.textCursor().position() == 3
        panel._set_composer_cursor(3 + len(body))
        QTest.keyClicks(panel.input, "Z")
        assert panel.input_text() == "甲🐟" + body + "Z"
    finally:
        _release(panel)


def test_queue_recall_restores_non_bmp_cursor_in_utf16(tmp_path):
    panel, _service = _busy_panel(tmp_path)
    try:
        key = _queue(panel, "🐟甲", cursor=2)
        result = panel.recall_queued(key)
        assert result.ok is True, result
        assert panel.input_text() == "🐟甲"
        assert _cursor(panel) == 2
        QTest.keyClicks(panel.input, "Z")
        assert panel.input_text() == "🐟Z甲"
    finally:
        panel.deleteLater()
        _pump_deferred()
