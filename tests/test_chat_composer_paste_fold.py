# -*- coding: utf-8 -*-
"""输入框的长文本粘贴折叠（`pet/chat/paste_fold.py`）：**显示折起来，正文一个字节都不许少**。

这一格最容易做错的地方不是"怎么折"，而是"折了之后谁还拿得到原文"：一旦
`toPlainText()` 返回占位标签，用户粘进来的一万多字会在发送、落盘草稿、复制这三条路上
同时消失，而屏幕上一点异常都看不出来（标签还在，字没了）。所以这里钉的判据是：

1. 长文本粘贴后**屏幕上只有一行**（`display_text()`），不是整段铺满输入框；
2. `toPlainText()` / `text()` / 复制出去的内容 / 草稿落盘，**逐字节**等于粘贴的原文；
3. 展开后能就地编辑，收起后内容不变（包括编辑过的那几个字）；
4. 短文本不折（一句话不该变成块）；
5. 图片粘贴这条老入口一位不变（还进附件、还不进正文）。

阈值只认 `PASTE_FOLD_CHARS` 一个常数：这里有一条边界用例钉住"谁算长"。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QInputMethodEvent, QTextCursor  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import draft_store as draft_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.chat.attachment_tray import AttachmentTextEdit  # noqa: E402
from pet.chat.paste_fold import PASTE_FOLD_CHARS, fold_label, should_fold  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _pump_deferred,
    app,
)
import pytest
import sys


# ------------------------------------------------------------------ 辅助
def _long_text(lines: int = 200) -> str:
    """一段"铺满输入框"的正文：够长、带换行、带中文与标点（逐字节比对才认得出来）。"""
    body = "\n".join(f"第 {index} 行：预算表还没核对完，先别发。"
                     for index in range(1, lines + 1))
    return body + "　尾巴（全角空格开头，首尾空白也要一字不差）"


def _paste(edit, text: str) -> None:
    mime = QMimeData()
    mime.setText(text)
    edit.insertFromMimeData(mime)


def _edit() -> AttachmentTextEdit:
    edit = AttachmentTextEdit()
    edit.resize(420, 180)
    return edit


def _solid_image(w: int = 32, h: int = 24) -> QImage:
    image = QImage(w, h, QImage.Format.Format_RGB32)
    image.fill(QColor(20, 120, 200))
    return image


# ------------------------------------------------------------------ 1. 折起来
def test_a_long_paste_arrives_as_one_folded_line():
    edit = _edit()
    text = _long_text()
    assert len(text) > PASTE_FOLD_CHARS, "用例前提：这段确实够长"

    _paste(edit, text)

    assert edit.display_text() == fold_label(len(text)), (
        "长文本粘贴后屏幕上该只有一行占位标签，不是整段正文")
    assert edit.document().blockCount() == 1, "占位标签只占一行"
    assert len(edit.display_text()) < len(text) / 10, "标签不该把输入框撑满"


def test_the_fold_threshold_is_the_shared_constant():
    """阈值只有一个数：刚好等于它的不折，多一个字才折。"""
    edit = _edit()
    exact = "长" * PASTE_FOLD_CHARS

    assert should_fold(exact) is False
    _paste(edit, exact)
    assert edit.display_text() == exact, "等于阈值的文本不该被折叠"

    other = _edit()
    _paste(other, exact + "长")
    assert should_fold(exact + "长") is True
    assert other.display_text() == fold_label(PASTE_FOLD_CHARS + 1)


# ------------------------------------------------------ 2. 原文一个字节都不许少
def test_every_reader_gets_the_whole_pasted_text(tmp_path):
    """`text()` / `toPlainText()` / 复制 / 草稿落盘：四条路都必须是未截断的原文。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)

    assert edit.toPlainText() == text, "toPlainText() 拿到的是标签而不是原文"
    assert edit.text() == text, "text() 拿到的是标签而不是原文"

    edit.selectAll()
    assert edit.createMimeDataFromSelection().text() == text, "复制出来的不是原文"
    edit.copy()
    assert QApplication.clipboard().text() == text, "Ctrl+C 之后剪贴板里不是原文"

    cfg = Config(base=tmp_path / "cfg")
    session = asst_session.new_session(cfg)
    store = draft_mod.DraftStore(cfg, session.session_id)
    assert store.write(edit.toPlainText(), cursor_pos=len(text)).ok is True
    read = store.read()
    assert read.draft is not None
    assert read.draft.text == text, "落盘草稿里存的是标签而不是原文"


# --------------------------------------------- 2b. 删掉标签 = 删掉那段正文
def test_deleting_the_label_drops_that_paste_instead_of_ghosting_it():
    """删掉屏幕上那行标签 = 删掉那段正文；不许出现"屏幕空着、发出去却是一万多字"。"""
    edit = _edit()
    _paste(edit, _long_text())
    edit.selectAll()
    edit.textCursor().removeSelectedText()

    assert edit.display_text() == ""
    assert edit.toPlainText() == "", "标签删掉了，正文却还在发出去"
    assert edit.toggle_fold_at_cursor() is False, "删掉的正文不该被一次点击复活"


def test_text_typed_around_the_label_stays_on_the_right_side():
    """标签是投影：它自己不算正文，而标签前后手打的字要留在原文对应的一侧。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    edit.moveCursor(edit.textCursor().MoveOperation.End)
    edit.insertPlainText("（后面补的）")
    assert edit.toPlainText() == text + "（后面补的）"

    cursor = edit.textCursor()
    cursor.setPosition(0)
    edit.setTextCursor(cursor)
    edit.insertPlainText("（前面补的）")
    assert edit.toPlainText() == "（前面补的）" + text + "（后面补的）"


# ------------------------------------------- 3. 展开可编辑，收起后内容不变
def test_expanding_lets_the_text_be_edited_and_collapsing_keeps_it():
    edit = _edit()
    text = _long_text()
    _paste(edit, text)

    assert edit.toggle_fold_at_cursor() is True, "光标在折叠块上，第一次点击该是展开"
    assert edit.display_text() == text, "展开后正文要原样回到输入框（就地可编辑）"

    edit.moveCursor(edit.textCursor().MoveOperation.End)
    edit.insertPlainText("（补充一句）")

    assert edit.toggle_fold_at_cursor() is True, "第二次点击该是收起"
    assert edit.display_text() == fold_label(len(text + "（补充一句）"))
    assert edit.toPlainText() == text + "（补充一句）", "收起把刚编辑的字吃掉了"


def test_clicking_the_folded_line_expands_it():
    """屏幕上写着「点击展开」：真的点一下就展开（不是只有键盘/菜单能用）。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    edit.show()
    try:
        cursor = edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        left = edit.cursorRect(cursor)
        cursor.movePosition(QTextCursor.MoveOperation.Right)
        right = edit.cursorRect(cursor)
        assert right.x() > left.x() + 5, "Qt 应为标签对象分配实际绘制宽度"
        QTest.mouseClick(edit.viewport(), Qt.MouseButton.LeftButton,
                         pos=left.united(right).center())
        assert edit.display_text() == text, "点击占位标签没有展开"
    finally:
        edit.close()


def test_escape_collapses_the_expanded_paste():
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    edit.show()
    try:
        edit.toggle_fold_at_cursor()
        assert edit.display_text() == text
        QTest.keyClick(edit, Qt.Key.Key_Escape)
        assert edit.display_text() == fold_label(len(text)), "Esc 没把展开的那段收起来"
        assert edit.toPlainText() == text, "收起之后正文变了"
    finally:
        edit.close()


# ------------------------------------------------------------------ 4. 短的别折
def test_a_short_paste_is_not_folded():
    edit = _edit()
    _paste(edit, "就是一句话")

    assert edit.display_text() == "就是一句话"
    assert edit.toPlainText() == "就是一句话"
    assert "已粘贴" not in edit.display_text()


# -------------------------------------------------- 5. 图片粘贴的老行为不变
def test_pasting_a_clipboard_image_still_becomes_an_attachment():
    edit = _edit()
    received = []
    edit.files_dropped.connect(received.extend)
    mime = QMimeData()
    mime.setImageData(_solid_image())

    edit.insertFromMimeData(mime)

    assert len(received) == 1, "粘图该进附件（这条老入口不许被折叠逻辑带走）"
    assert edit.display_text() == "", "图不该进正文"
    Path(received[0]).unlink(missing_ok=True)


# --------------------------------------- 面板：输入框不撑高、发送拿得到全文
@pytest.mark.skipif(sys.platform != "win32", reason="像素或字体度量断言按 Windows 字体基线校准")
def test_the_panel_composer_stays_compact_and_keeps_the_whole_text(tmp_path):
    """面板这一层：折叠后输入框仍是一行高，而 `input_text()` 给的是全文。

    这一格钉的是 `_sync_composer_height` 读的是**屏幕上的那份**（`display_text()`）：
    读了 `toPlainText()` 的话，一段一万字的折叠正文会被当成一万字去算行高，输入框立刻
    撑到上限——折起来了却还占满整块地方。
    """
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", "off")
    panel = AssistantPanel(cfg, service=_FakeService())
    try:
        panel.resize(1440, 900)
        panel.show()
        app.processEvents()
        text = _long_text()

        _paste(panel.input, text)
        app.processEvents()

        assert panel.input.display_text() == fold_label(len(text))
        assert panel.composer.height() == theme.COMPOSER_HEIGHT, (
            "折叠之后输入框被撑高了（量高度读到了展开后的全文）")
        assert panel.input_text() == text, "面板取到的是标签而不是原文"

        # 草稿恢复那一路（set_input_text → setPlainText）：内容一字不差
        panel.set_input_text("")
        panel.set_input_text(text)
        assert panel.input_text() == text
        assert text in panel.input_text()
    finally:
        panel.close()
        _pump_deferred()


def _select(edit, start, end):
    cursor = QTextCursor(edit.document())
    cursor.setPosition(start)
    cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
    edit.setTextCursor(cursor)
    return cursor


def test_backspace_cannot_turn_a_fold_into_partial_outgoing_label():
    for count, move_left in ((2108, False), (3000, True)):
        edit = _edit()
        text = "A" * count
        _paste(edit, text)
        if move_left:
            QTest.keyClick(edit, Qt.Key.Key_Left)
        QTest.keyClick(edit, Qt.Key.Key_Backspace)
        actual = edit.toPlainText()
        print(f"A {count}: toPlainText={len(actual)}")
        assert actual == text, f"{len(actual)} 字，预期 {count} 字"


def test_copy_suffix_does_not_include_the_fold():
    edit = _edit()
    _paste(edit, "Z" * 2400)
    start = edit.textCursor().position()
    edit.insertPlainText("suffix")
    cursor = _select(edit, start + 6, start)
    actual = edit.createMimeDataFromSelection().text()
    print(f"B: selection={len(cursor.selectedText())} MIME={len(actual)}")
    assert cursor.selectedText() == actual == "suffix"


def test_recollapsing_outer_fold_keeps_nested_paste():
    edit = _edit()
    outer = "a" * 1000 + "\n" + "c" * 1000 + "\n" + "d" * 1000
    inner = "B" * 2200
    _paste(edit, outer)
    assert edit.toggle_fold_at_cursor()
    _select(edit, 1200, 1200)
    _paste(edit, inner)
    before = edit.toPlainText()
    edit.moveCursor(QTextCursor.MoveOperation.End)
    assert edit.toggle_fold_at_cursor()
    after = edit.toPlainText()
    print(f"C: B before={before.count('B')} after={after.count('B')}")
    assert before.count("B") == after.count("B") == 2200
    assert after == before
    assert edit.toggle_fold_at_cursor()
    assert fold_label(2200) in edit.display_text()
    assert edit.toPlainText() == before


def test_empty_or_oversized_label_is_still_one_document_object(monkeypatch):
    from pet.chat import paste_fold

    for label in ("", "标签" * 5000):
        monkeypatch.setattr(paste_fold, "fold_label", lambda _count: label)
        edit = _edit()
        text = "👩" * 2100
        _paste(edit, text)
        assert edit.document().characterCount() == 2  # 对象 + Qt 最终段落分隔符
        assert edit.toPlainText() == text
        assert edit.toggle_fold_at_cursor()
        assert edit.display_text() == text


def test_cut_deletes_whole_object_and_undo_restores_its_payload():
    edit = _edit()
    text = "Z" * 2400
    _paste(edit, text)
    end = edit.textCursor().position()
    edit.insertPlainText("suffix")
    _select(edit, end - 1, end)
    edit.cut()
    assert edit.toPlainText() == "suffix"
    assert QApplication.clipboard().text() == text
    edit.undo()
    assert edit.toPlainText() == text + "suffix"


def test_reset_and_clear_drop_objects_and_their_undo_history():
    for replacement in ("草稿\n" + fold_label(2200) + "\ufffc", ""):
        edit = _edit()
        _paste(edit, "B" * 2200)
        if replacement:
            edit.setPlainText(replacement)
        else:
            edit.clear()
        assert edit.toPlainText() == replacement
        assert edit.display_text() == replacement
        assert not edit.toggle_fold_at_cursor()
        assert not edit.document().isUndoAvailable()
        _paste(edit, "C" * 2201)
        assert edit.toPlainText().count("C") == 2201
        assert "B" not in edit.toPlainText()


def test_return_after_object_inserts_one_newline_without_duplicating_payload():
    edit = _edit()
    text = "B" * 2200
    _paste(edit, text)
    QTest.keyClick(edit, Qt.Key.Key_Return)
    assert len(edit.toPlainText()) == 2201
    edit.insertPlainText("suffix")
    assert len(edit.toPlainText()) == 2207
    assert edit.toPlainText() == text + "\nsuffix"


def test_mixed_selection_uses_qt_positions_and_keeps_the_line_break():
    edit = _edit()
    text = "B" * 2200
    _paste(edit, text)
    pos = edit.textCursor().position()
    edit.insertPlainText("🙂X\nY")
    _select(edit, pos - 1, pos + 4)
    assert edit.createMimeDataFromSelection().text() == text + "🙂X\n"
    _select(edit, pos + 2, pos + 4)
    assert edit.createMimeDataFromSelection().text() == "X\n"


# ------------------------- 6. 标签紧邻处的输入 → 那段自动展开（输入法边界）
def _settle() -> None:
    """自动展开排在下一轮事件循环（不在 Qt 的编辑栈里改文档），这里把它推完。"""
    app.processEvents()


def _ime(edit, text: str) -> None:
    """真实的输入法上屏事件（`QInputMethodEvent` 的 commit 段）。

    预编辑串在 offscreen 下进不了文档（控件没有活的输入上下文，Qt 直接忽略它），所以
    这里钉的是上屏那一步——复核者实测里贴着标签混排的也正是上屏文字。两者走同一个
    `inputMethodEvent` 派发口，护栏是同一个。
    """
    event = QInputMethodEvent("", [])
    event.setCommitString(text)
    QApplication.sendEvent(edit, event)


def test_typing_next_to_the_label_puts_that_paste_back_into_the_document():
    """标签旁边一开始打字，那段就展开：原文回到文档，字落在该落的一侧。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    assert edit.display_text() == fold_label(len(text))

    # 光标贴着标签后面（粘贴后的默认位置）。打字用 ASCII：QTest.keyClicks 传非 ASCII
    # 字符会让 PySide6 直接崩（裸 QPlainTextEdit 也一样），中文那条走下面的输入法用例。
    QTest.keyClicks(edit, "ab")
    _settle()
    assert edit.display_text() == text + "ab", "标签旁打字没有把原文放回文档"
    assert edit.toPlainText() == text + "ab"

    # 接着打的那个字要落在"ab"之后，不能被展开挤到别处
    QTest.keyClicks(edit, "!")
    _settle()
    assert edit.toPlainText() == text + "ab!"

    # 另一侧：光标贴到标签前面再打
    cursor = edit.textCursor()
    cursor.setPosition(0)
    edit.setTextCursor(cursor)
    QTest.keyClicks(edit, "xy")
    _settle()
    assert edit.toPlainText() == "xy" + text + "ab!"
    assert edit.display_text() == "xy" + text + "ab!", "标签前面打字没有展开"
    assert "已粘贴" not in edit.display_text()


def test_ime_commit_next_to_the_label_expands_first_and_keeps_the_text():
    """输入法上屏贴着标签时：先展开、再落下这几个字——混排那条路因此不存在。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    _settle()

    _ime(edit, "nihao")
    _settle()
    assert edit.display_text() == text + "nihao", "上屏贴着标签时没有展开"
    assert edit.toPlainText() == text + "nihao"

    # 展开之后就是普通正文，接着上屏照旧落在后面
    _ime(edit, "你好")
    _settle()
    assert edit.display_text() == text + "nihao你好"
    assert edit.toPlainText() == text + "nihao你好"


def test_moving_the_caret_next_to_the_label_does_not_expand_anything():
    """只是把光标挪过去（没有输入）不算"在标签旁打字"。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    _settle()

    for position in (0, 1):
        cursor = edit.textCursor()
        cursor.setPosition(position)
        edit.setTextCursor(cursor)
        _settle()
        assert edit.display_text() == fold_label(len(text)), (
            f"光标挪到 {position} 就把折叠展开了")
        assert edit.document().characterCount() == 2, "折叠对象还该在文档里"


def test_a_paste_next_to_an_existing_label_does_not_expand_it():
    """粘贴这一动作本身不许被当成"在标签旁输入"，否则第二次粘贴就把功能作废了。"""
    edit = _edit()
    first = _long_text()
    _paste(edit, first)
    _settle()
    assert edit.display_text() == fold_label(len(first))

    second = _long_text(150)
    _paste(edit, second)  # 紧贴第一个标签再粘一段长文
    _settle()
    assert edit.display_text() == fold_label(len(first)) + fold_label(len(second)), (
        "粘贴出来的标签被自己弹开了")
    assert edit.toPlainText() == first + second


def test_only_the_label_next_to_the_typing_expands():
    edit = _edit()
    left = _long_text()
    right = _long_text(160)
    _paste(edit, left)
    edit.insertPlainText("中间")
    _paste(edit, right)
    _settle()
    assert edit.display_text() == fold_label(len(left)) + "中间" + fold_label(len(right))

    cursor = edit.textCursor()
    cursor.setPosition(1 + len("中间"))  # 折叠对象占一位，紧跟它右边
    edit.setTextCursor(cursor)  # 紧贴右边那个标签
    QTest.keyClicks(edit, "z")
    _settle()

    shown = edit.display_text()
    assert fold_label(len(left)) in shown, "没被贴着打字的那个折叠被一起展开了"
    assert fold_label(len(right)) not in shown, "贴着打字的那个没有展开"
    assert shown == fold_label(len(left)) + "中间z" + right
    assert edit.toPlainText() == left + "中间z" + right


def test_return_after_a_label_keeps_it_folded():
    """回车只是换行：光标到了下一段，标签不在紧邻位置，不该为它弹开整段正文。"""
    edit = _edit()
    text = _long_text()
    _paste(edit, text)
    _settle()
    assert edit.display_text() == fold_label(len(text))

    QTest.keyClick(edit, Qt.Key.Key_Return)
    _settle()
    assert edit.display_text() == fold_label(len(text)) + "\n"

    # 在新的一段里打字同样不展开（对象在上一行，组合态贴不到它）
    QTest.keyClicks(edit, "next")
    _settle()
    assert edit.display_text() == fold_label(len(text)) + "\nnext"
    assert edit.toPlainText() == text + "\nnext"


@pytest.mark.skipif(sys.platform != "win32", reason="像素或字体度量断言按 Windows 字体基线校准")
def test_the_panel_composer_shows_the_expansion_and_grows_with_it(tmp_path):
    """面板这一层：自动展开要真的走到宿主那里（行高按新正文重算，正文原样）。"""
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", "off")
    panel = AssistantPanel(cfg, service=_FakeService())
    try:
        panel.resize(1440, 900)
        panel.show()
        app.processEvents()
        text = _long_text()
        _paste(panel.input, text)
        app.processEvents()
        assert panel.composer.height() == theme.COMPOSER_HEIGHT

        QTest.keyClicks(panel.input, "ok")
        app.processEvents()
        assert panel.input.display_text() == text + "ok"
        assert panel.input_text() == text + "ok"
        assert panel.composer.height() > theme.COMPOSER_HEIGHT, (
            "展开之后行高没跟着重算（读到的还是旧投影）")
    finally:
        panel.close()
        _pump_deferred()


# ------------------------------------------------------------------ 7. 投影成本的边界
def _collapsed_edit(count: int, chunk: int):
    """造 `count` 段**用户亲手收起**的折叠（Esc 收起物的内容是一个文档片段）。

    这条路径与"粘贴进来就是一整块"不同：正文要经 `QTextDocumentFragment` 才拿得回来，
    所以每次投影都要问一次"这段片段里到底是什么字"。走的是真实手势：粘贴 → 展开 → Esc。
    """
    edit = _edit()
    for _ in range(count):
        edit.moveCursor(QTextCursor.MoveOperation.End)
        _paste(edit, "括" * chunk)
        edit.moveCursor(QTextCursor.MoveOperation.End)
        assert edit.toggle_fold_at_cursor() is True, "粘贴出来的折叠没有展开"
        QTest.keyClick(edit, Qt.Key.Key_Escape)
        edit.moveCursor(QTextCursor.MoveOperation.End)
        edit.insertPlainText("间隔")
    assert edit.display_text().count(fold_label(chunk)) == count
    return edit


def test_projecting_the_text_never_re_serialises_a_collapsed_fold(monkeypatch):
    """整篇投影只读折叠**自己带着**的那份正文，不为每段另造一个临时文档再抽一遍。

    旧账「编辑器 `toPlainText()` 无上界」：20 段各 7 000 字、各自收起的文档，投影一次
    实测 7.63 ms，而成本**全部**来自把每段 `QTextDocumentFragment` 塞进临时文档重新抽
    文本（同一份正文、每个 revision 都重新抽一次）。收起那一刻正文已经算过一遍
    （`_collapse` 本来就要它的长度），留在 payload 里就够了 —— 于是投影只剩一次
    O(正文) 的拼接，与 Qt 自己的 `toPlainText()` 同阶，**不需要**给输入长度设人为上界。

    判据不取时间（机器相关、会飘），取机制：投影期间不许构造任何临时 `QTextDocument`。
    """
    from pet.chat import paste_fold

    edit = _collapsed_edit(20, 7000)
    try:
        built = []
        real = paste_fold.QTextDocument

        class _CountingDocument(real):  # noqa: N801 - 替身
            def __init__(self, *args, **kwargs):
                built.append(1)
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(paste_fold, "QTextDocument", _CountingDocument)
        # 改一个字让缓存失效（真实逐键路径：每个 revision 重算一次投影）
        edit.moveCursor(QTextCursor.MoveOperation.End)
        edit.insertPlainText("x")
        text = edit.toPlainText()
        assert text.count("括") == 20 * 7000
        assert built == [], f"投影为 {len(built)} 段折叠重新序列化了正文"
    finally:
        edit.close()


def test_plain_cursor_position_maps_both_utf16_prefix_and_fold_content():
    from pet.chat.paste_fold import plain_cursor_position

    edit = _edit()
    try:
        edit.insertPlainText("甲🐟")
        body = "abc" * 1100
        _paste(edit, body)
        assert edit.textCursor().position() == 4  # 甲(1) + 🐟(2) + 折叠对象(1)

        assert plain_cursor_position(edit, 0) == 0
        assert plain_cursor_position(edit, 3) == 3, "折叠前的前缀也按 UTF-16 计"
        assert plain_cursor_position(edit, 4) == 3 + len(body)
        assert plain_cursor_position(edit) == 3 + len(body)
        assert edit.plain_cursor_position(4) == 3 + len(body)
    finally:
        edit.close()
