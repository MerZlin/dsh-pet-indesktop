# -*- coding: utf-8 -*-
"""B1b 面板侧：**输入区的文字 / 光标 / 附件按会话存取**。

用户要的四件事，这里一条一条钉住（每一条都对应一个真实会丢字的路径）：

1. A 会话打一半字 → 切到 B → 切回 A：字与光标都在；
2. A 打「甲」、B 打「乙」来回切：互不串；
3. 草稿里的附件源文件被删 / 内容被改 → 恢复时**丢掉那个附件**并持续可见地说清，
   文字照常恢复，**绝不静默用变了的文件**；
4. 发送失败草稿还在；发送成功该会话草稿被清；
5. 草稿存储写不进去 / 草稿坏了 → 打字与发送**不受影响**，但一定有可见提示；
6. 未发草稿不进会话正文、不进记忆提炼。

装配复用 `tests/test_assistant_panel.py` 的 `_FakeService`（不跑线程、不联网）。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, Qt  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import draft_store as draft_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.chat import memory_extract as memory_extract_mod  # noqa: E402
from pet.chat.paste_fold import fold_label  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _panel,
    _pump_deferred,
)
from tests.test_assistant_harness_attachments import (  # noqa: E402
    _panel as _harness_panel,
    _release as _release_harness_panel,
)

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 辅助
def _make_turn(panel, service, text: str = "先建一条会话") -> str:
    """真的发一轮并收口：会话从此在磁盘上有文件（才能切回来）。"""
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.finished.emit(rid, "好")
    app.processEvents()
    asst_session.store(panel.config).flush()
    return panel._current_session_id()


def _type(panel, text: str, cursor: int | None = None) -> None:
    panel.set_input_text(text)
    if cursor is not None:
        mark = panel.input.textCursor()
        mark.setPosition(int(cursor))
        panel.input.setTextCursor(mark)


def _cursor(panel) -> int:
    return panel.input.textCursor().position()


def _draft(panel):
    return draft_mod.DraftStore(panel.config, panel._current_session_id())


def _notice(panel) -> str:
    return panel.attachment_notice_text()


def _doc(tmp_path, name="会议记录.txt", body="第三季度预算：先砍一半。") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _two_sessions(panel, service) -> tuple[str, str]:
    """→ (甲的 id, 乙的 id)，两条都在磁盘上有文件。"""
    first = _make_turn(panel, service, "甲的第一轮")
    panel.new_session()
    _pump_deferred()
    second = _make_turn(panel, service, "乙的第一轮")
    assert first != second
    return first, second


# ------------------------------------------------------------------ 反例 1：字与光标
def test_a_half_written_draft_comes_back_with_its_cursor_after_a_round_trip(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)

        panel.select_session(first)
        _type(panel, "甲会话打了一半", cursor=3)
        assert _cursor(panel) == 3

        panel.select_session(second)
        assert panel.input_text() == "", "切到乙之后，甲的字不许还留在输入区"

        panel.select_session(first)
        assert panel.input_text() == "甲会话打了一半", "切回来字必须还在"
        assert _cursor(panel) == 3, "光标位置也要一起回来"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 2：互不串
def test_two_sessions_keep_their_own_text_and_never_borrow_each_other(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)

        panel.select_session(first)
        _type(panel, "甲")
        panel.select_session(second)
        _type(panel, "乙")
        assert panel.input_text() == "乙"

        for _round in range(3):
            panel.select_session(first)
            assert panel.input_text() == "甲", "甲的字不许被乙的盖掉"
            panel.select_session(second)
            assert panel.input_text() == "乙", "乙的字不许被甲的盖掉"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_switching_to_a_session_without_a_draft_gives_an_empty_composer(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        _type(panel, "只有甲有草稿")
        panel.select_session(second)
        assert panel.input_text() == ""
        assert panel.attachment_paths == []
        assert _draft(panel).read().state == draft_mod.READ_MISSING
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 3：附件被删
def test_a_deleted_attachment_is_dropped_on_restore_and_the_text_still_comes_back(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        doc = _doc(tmp_path)

        panel.select_session(first)
        assert panel.add_attachments([str(doc)])
        _type(panel, "看看这份预算", cursor=2)
        panel.select_session(second)  # 存下甲的草稿（带附件引用）
        doc.unlink()
        panel.select_session(first)   # 恢复：源文件已经没了

        assert panel.input_text() == "看看这份预算", "文字照常恢复"
        assert _cursor(panel) == 2
        assert panel.attachment_paths == [], "恢复不了的附件一个都不许挂上去"
        assert panel.attachment_notice_is_persistent() is True, (
            "这类问题必须持续可见，不能 5 秒消失")
        assert "会议记录.txt" in _notice(panel)

        # 丢掉的附件要**落定**：下次到点重写草稿，它就不再引用那个文件了
        # （否则每次切回来都被同一条提示再说一遍）。
        panel.select_session(second)
        assert draft_mod.DraftStore(panel.config, first).read().draft.refs == ()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 4：附件内容被改
def test_a_changed_attachment_is_dropped_on_restore_and_the_new_content_is_never_used(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        doc = _doc(tmp_path, "预算.txt", "先砍一半")

        panel.select_session(first)
        assert panel.add_attachments([str(doc)])
        _type(panel, "按这份预算来")
        panel.select_session(second)
        doc.write_text("不砍了，全给", encoding="utf-8")
        panel.select_session(first)

        assert panel.input_text() == "按这份预算来"
        assert panel.attachment_paths == [], "变了内容的文件不许静默挂回来"
        assert panel.attachment_notice_is_persistent() is True
        assert "预算.txt" in _notice(panel)
        assert "变" in _notice(panel), "原因要说清是「内容变了」"

        panel.send_message()
        assert "不砍了，全给" not in repr(service.sent), "严禁把新内容当成原输入发出去"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_still_matching_attachment_comes_back_attached(tmp_path):
    """没变的附件照常挂回托盘（否则上面的"丢"就没有说服力）。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        doc = _doc(tmp_path)

        panel.select_session(first)
        panel.add_attachments([str(doc)])
        _type(panel, "还是这份")
        panel.select_session(second)
        panel.select_session(first)

        assert panel.input_text() == "还是这份"
        assert [path.name for path in panel.attachment_paths] == ["会议记录.txt"]
        assert panel.attachment_notice_is_persistent() is False
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 5/6：发送失败 / 成功
def test_a_failed_send_keeps_the_draft(tmp_path, monkeypatch):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first = _make_turn(panel, service)

        def boom(*_args, **_kwargs):
            raise RuntimeError("provider 挂了")

        monkeypatch.setattr(service, "send", boom)
        _type(panel, "这句话发不出去", cursor=4)
        panel.send_message()

        assert panel.input_text() == "这句话发不出去", "派发失败时输入必须原样保留"
        read = _draft(panel).read()
        assert read.state == draft_mod.READ_OK and read.draft is not None, "草稿必须还在"
        assert read.draft.text == "这句话发不出去"
        assert read.draft.cursor_pos == 4
        assert panel._current_session_id() == first
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_successful_send_clears_the_draft_of_that_session(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        _type(panel, "发出去就没有草稿了")
        panel.select_session(second)
        panel.select_session(first)
        assert _draft(panel).path.is_file(), "先确认草稿真的落了盘"

        panel.send_message()
        rid = service.sent[-1][2]
        service.finished.emit(rid, "办好了")
        app.processEvents()

        assert not _draft(panel).path.exists(), "这一轮已经进了消息，草稿就该清掉"
        assert _draft(panel).read().state == draft_mod.READ_MISSING
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 7：写不进去
def test_a_draft_write_failure_does_not_block_typing_or_sending(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first = _make_turn(panel, service)
        # 真的做一次不可写：把本该是目录的路径占成一个普通文件
        drafts = _draft(panel).path.parent
        drafts.parent.mkdir(parents=True, exist_ok=True)
        drafts.write_bytes(b"not a directory")
        assert drafts.is_file()

        _type(panel, "写不进去也要能打字", cursor=3)
        panel.new_session()  # 切会话 = 保存时机；这里写盘失败 —— F2：不切会话、草稿不丢
        _pump_deferred()

        assert panel._current_session_id() == first, "草稿写失败时新建会话必须被挡下（F2）"
        assert panel.input_text() == "写不进去也要能打字", "切换被挡后草稿仍留在输入区"
        assert panel.attachment_notice_is_persistent() is True, "写失败要有可见提示"
        assert "草稿" in _notice(panel)

        _type(panel, "照样发得出去")
        panel.send_message()
        assert len(service.sent) == 2, "草稿写不进去不许阻断发送"
        assert "照样发得出去" in repr(service.sent[-1][0])
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 8：草稿损坏
def test_a_corrupt_draft_is_reported_and_the_panel_keeps_working(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        store = draft_mod.DraftStore(panel.config, first)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store.path.write_text("{ 不是 json", encoding="utf-8")

        panel.select_session(first)
        assert panel.attachment_notice_is_persistent() is True, "读不出来必须报出来"
        assert "草稿" in _notice(panel) and "读" in _notice(panel)
        assert store.path.read_text(encoding="utf-8") == "{ 不是 json", (
            "只读时不许把坏文件当成空草稿覆盖掉")

        # 不阻断后续使用：打字、切会话、发送全都照常
        _type(panel, "坏草稿之后照样能打")
        panel.select_session(second)
        assert _draft(panel).read().state == draft_mod.READ_MISSING
        back = draft_mod.DraftStore(panel.config, first)
        assert back.path.with_suffix(".corrupt").is_file(), (
            "新输入替换掉坏文件之前要留一份底")
        assert back.read().draft.text == "坏草稿之后照样能打"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_truncated_draft_says_so_when_it_comes_back(tmp_path):
    """保存时因太长被截过的草稿：重开的人只看到半份，必须知道为什么。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        too_long = "字" * (draft_mod.MAX_DRAFT_TEXT_BYTES // 3 + 500)
        _type(panel, too_long)
        panel.select_session(second)     # 存：正文超过预算 → 只留前缀
        panel.select_session(first)      # 恢复：只剩前面一部分

        assert panel.input_text() and too_long.startswith(panel.input_text())
        assert len(panel.input_text()) < len(too_long)
        assert panel.attachment_notice_is_persistent() is True
        assert "当时" in _notice(panel), "要区分「保存时截断」和「这次只恢复出一部分」"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 9：不进消息/记忆
def test_an_unsent_draft_never_reaches_the_session_or_the_memory_extraction(tmp_path, monkeypatch):
    calls: list = []
    real = memory_extract_mod.schedule_extraction

    def counting(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(memory_extract_mod, "schedule_extraction", counting)

    panel, service, cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        _type(panel, "这句话还没发出去")
        panel.select_session(second)
        panel.select_session(first)

        assert panel.input_text() == "这句话还没发出去"
        assert "这句话还没发出去" not in [m.content for m in panel.session.messages], (
            "未发草稿不许进会话正文")
        on_disk = asst_session.store(cfg).load(first, asst_session.character_id())
        assert on_disk is not None
        assert not any("这句话还没发出去" in m.content for m in on_disk.messages), (
            "磁盘上的会话也不许出现草稿")
        assert "这句话还没发出去" not in repr(service.sent), "草稿一次都不许被发出去"
        assert not any("这句话还没发出去" in str(call)
                       for call in calls), "草稿不许进入记忆提炼的输入"
        memory_file = asst_session.memory_path_for(cfg)
        if memory_file.is_file():
            assert "这句话还没发出去" not in memory_file.read_text(
                encoding="utf-8", errors="replace")
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 10：关窗再开
def test_closing_and_reopening_the_window_restores_the_draft(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    first = _make_turn(panel, service, "先建一条会话")
    _type(panel, "关窗之前打了一半", cursor=3)
    try:
        panel.done(0)
        _pump_deferred()
    finally:
        pass

    store = draft_mod.DraftStore(Config(base=tmp_path), first)
    assert store.path.is_file(), "关窗这一个时机必须把草稿交出去"

    reopened, _service2, _cfg2 = _panel(tmp_path)
    try:
        assert reopened._current_session_id() == first, "重开要回到同一条会话"
        assert reopened.input_text() == "关窗之前打了一半", "重开必须把草稿填回输入区"
        assert _cursor(reopened) == 3
    finally:
        reopened.deleteLater()
        _pump_deferred()


def test_the_first_unsent_draft_reopens_the_same_session(tmp_path):
    """首轮会话还没落盘时，草稿也必须把会话身份留在可恢复的入口里。"""
    panel, service, _cfg = _panel(tmp_path)
    first = panel._current_session_id()
    _type(panel, "第一次打开时还没发出去的草稿")
    panel.done(0)
    _pump_deferred()
    assert asst_session.store(_cfg).flush() is True

    reopened, _service2, _cfg2 = _panel(tmp_path)
    try:
        assert reopened._current_session_id() == first, "首次草稿也要回到原会话，不能另起 ID"
        assert reopened.input_text() == "第一次打开时还没发出去的草稿"
        assert [meta.session_id for meta in asst_session.list_meta(_cfg2)] == [first]
    finally:
        reopened.deleteLater()
        _pump_deferred()


def test_first_unsent_draft_read_through_pending_without_flush(tmp_path):
    """异步保存尚未完成时，也要经 pending 读穿找回同一个首轮草稿。"""
    panel, service, _cfg = _panel(tmp_path)
    first = panel._current_session_id()
    _type(panel, "第一次打开时还没发出去的草稿")
    panel.done(0)
    _pump_deferred()

    reopened, _service2, _cfg2 = _panel(tmp_path)
    try:
        assert reopened._current_session_id() == first
        assert reopened.input_text() == "第一次打开时还没发出去的草稿"
        assert [meta.session_id for meta in asst_session.list_meta(_cfg2)] == [first]
    finally:
        reopened.deleteLater()
        _pump_deferred()


def test_hiding_a_busy_panel_keeps_the_draft_on_disk(tmp_path):
    """忙时关窗只隐藏（窗口还活着）；草稿仍必须在盘上，重开才不依赖内存。"""
    panel, service, _cfg = _panel(tmp_path)
    first = _make_turn(panel, service)
    try:
        _type(panel, "忙的时候关窗", cursor=2)
        service.worker.running = True  # 伪装"这一轮还在跑"
        panel._busy = True
        panel.done(0)

        assert panel._hidden_while_busy is True, "忙时关窗只隐藏"
        assert not panel.isVisible()
        read = draft_mod.DraftStore(panel.config, first).read()
        assert read.state == draft_mod.READ_OK and read.draft.text == "忙的时候关窗"
        assert read.draft.cursor_pos == 2
    finally:
        service.worker.running = False
        panel._busy = False
        panel.deleteLater()
        _pump_deferred()

    # 隐藏之后真的被延迟释放了也不能把草稿带走：销毁前那一步还要再交一次。
    assert draft_mod.DraftStore(Config(base=tmp_path), first).read().draft.text == (
        "忙的时候关窗")


# ------------------------------------------------------------------ 时机：新建会话
def test_new_session_takes_the_previous_composer_away(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        _type(panel, "新建之前打的")
        panel.new_session()
        _pump_deferred()

        assert panel.input_text() == "", "新会话的输入区不许继承上一条会话的字"
        assert panel.attachment_paths == []
        assert draft_mod.DraftStore(panel.config, first).read().draft.text == "新建之前打的"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 稳态：打字期间零写盘
def test_typing_and_moving_the_cursor_never_touches_the_disk(tmp_path, monkeypatch):
    """草稿只在**明确时机**存：没有定时器、没有 textChanged 钩子、没有轮询。"""
    calls: list = []
    real = turn_journal._supplement_write

    def counting(path, data):
        calls.append(str(path))
        return real(path, data)

    monkeypatch.setattr(turn_journal, "_supplement_write", counting)
    panel, service, _cfg = _panel(tmp_path)
    try:
        _make_turn(panel, service)
        calls.clear()
        for index in range(120):
            panel.input.insertPlainText("字")
            mark = panel.input.textCursor()
            mark.setPosition(index % 5)
            panel.input.setTextCursor(mark)
            app.processEvents()
        assert calls == [], "打字与移光标期间不许有任何草稿写盘"
        panel._stash_draft()
        assert len(calls) == 1, "只有明确时机才写，而且同一次只写一遍"
        panel._stash_draft()
        assert len(calls) == 1, "同一份内容重复到点也只写一遍（签名去重）"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 粘贴的图也是草稿
def test_a_pasted_image_draft_survives_a_session_switch(tmp_path):
    """换会话只摘芯片、**不回收**粘贴的临时文件：否则切回来时那张图就"没了"。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.magenta)
        QApplication.clipboard().setImage(image)
        panel.input.paste()
        _pump_deferred()
        pasted = panel.attachment_paths[0]
        assert pasted.name.startswith("paste-")
        _type(panel, "这张图里是什么")

        panel.select_session(second)
        assert panel.attachment_paths == []
        panel.select_session(first)

        assert [path.name for path in panel.attachment_paths] == [pasted.name], (
            "粘贴的图也是草稿的一部分，切回来要还在")
        assert panel.input_text() == "这张图里是什么"
        assert panel.attachment_notice_is_persistent() is False
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 11：失败提示不自重复
def _draft_rows(panel) -> list[str]:
    """问题行里属于草稿的那几行（其它键的问题行不参与这条断言）。"""
    from pet.assistant import terminal_report as report_mod

    return [row for row in panel.attachment_notice_text().splitlines()
            if row.startswith(report_mod.DRAFT_FAILED_STATE)]


def test_a_failed_draft_write_states_the_reason_once(tmp_path):
    """`草稿没能保存：<原因>`：状态词一次、冒号一个（旧账：「自重复」+ 两个冒号）。

    这是用户真正看见的那一行。它原来长这样（`reason` 自带同一句话的开头）：

        草稿没能保存：草稿没能写盘（助手目录不可写或超出上限）：这次没有保存，…

    两个冒号、两次「没能保存」，读的人分不清哪一句才是原因。
    """
    from pet.assistant import terminal_report as report_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        _make_turn(panel, service)
        drafts = _draft(panel).path.parent
        drafts.parent.mkdir(parents=True, exist_ok=True)
        drafts.write_bytes(b"not a directory")   # 真的写不进去

        _type(panel, "写不进去的一句")
        panel.new_session()                      # 切会话 = 保存时机
        _pump_deferred()

        rows = _draft_rows(panel)
        assert len(rows) == 1, panel.attachment_notice_text()
        assert rows[0].count(report_mod.DRAFT_FAILED_STATE) == 1, rows[0]
        assert rows[0].count("：") == 1, rows[0]
        # 原因还在（不是"为了不重复就把原因删掉"）
        assert rows[0] != report_mod.DRAFT_FAILED_STATE, rows[0]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_disabled_draft_channel_states_the_reason_once(tmp_path):
    """没有助手目录那一路同样只许说一次（它原来一句里出现两次「草稿没能保存」）。"""
    from pet.assistant import terminal_report as report_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        _make_turn(panel, service)
        panel.config.dir = ""            # 真的没有可用目录
        panel._draft_store_cache = None
        _type(panel, "没有目录也要能打字")
        assert panel._stash_draft() is False

        rows = _draft_rows(panel)
        assert len(rows) == 1, panel.attachment_notice_text()
        assert rows[0].count(report_mod.DRAFT_FAILED_STATE) == 1, rows[0]
        assert rows[0].count("：") == 1, rows[0]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_leftover_draft_failure_is_stated_once_after_a_reload(tmp_path, monkeypatch):
    """重述上一次没存下来的草稿时也不许叠第二层状态词（`（上一条会话）` 那句）。

    F2 之后"输入区还有正文时新建会话"会被挡下（草稿不丢），所以这里走**同会话重载**
    （删除后重建 / 重连都经过 `_load_session`）：`_restore_draft` 读回 READ_MISSING 时
    把上一次的失败接着说，且只能出现一次。
    """
    from pet.assistant import terminal_report as report_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        _make_turn(panel, service)
        monkeypatch.setattr(turn_journal, "_supplement_write",
                            lambda _path, _body: False)
        _type(panel, "上一条会话没存下来的一句")
        assert panel._stash_draft() is False, "写盘被拒"
        assert _draft_rows(panel), "这一次就得说"

        panel._load_session()   # 同会话重载：`_restore_draft` 走 READ_MISSING → 重说
        _pump_deferred()
        rows = _draft_rows(panel)
        assert len(rows) == 1, panel.attachment_notice_text()
        assert rows[0].count(report_mod.DRAFT_FAILED_STATE) == 1, rows[0]
        assert rows[0].count("：") == 1, rows[0]
        assert "上一条会话" in rows[0], rows[0]
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ Harness 会话删除清分支草稿
def _online_session(seed: str) -> str:
    return "session:" + seed * 24


def _write_branch_draft_through_panel(panel, lane, owner_session, branch, text):
    """走面板真实的 `_draft_store()` / `_stash_draft()`（连归属登记一起验证）。"""
    original = lane.composer_owner
    lane.composer_owner = lambda: ComposerOwner(owner_session, branch)
    try:
        panel._restore_draft()
        panel.set_input_text(text)
        assert panel._stash_draft() is True
        key = ComposerOwner(owner_session, branch).draft_key
        path = draft_mod.draft_path(panel.config, key)
        assert path is not None and path.is_file()
        return path
    finally:
        lane.composer_owner = original


def test_attachment_alone_pins_loaded_draft_until_explicit_fork_rebind(tmp_path, monkeypatch):
    panel, lane, _fake, _workspace = _harness_panel(tmp_path)
    try:
        main = ComposerOwner(_online_session("a"), "branch:main")
        fork = ComposerOwner(main.session_id, "branch:fork-1")
        monkeypatch.setattr(lane, "composer_owner", lambda: main)
        panel._restore_draft()
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        assert not panel.input_text() and not panel.queue_count()

        monkeypatch.setattr(lane, "composer_owner", lambda: fork)
        assert panel._stash_draft()
        original = draft_mod.DraftStore(panel.config, main.draft_key).read().draft
        assert [ref.name for ref in original.refs] == [doc.name]
        target = draft_mod.DraftStore(panel.config, fork.draft_key)
        assert target.read().state == draft_mod.READ_MISSING

        panel._rebind_draft_for_owner(fork)
        assert panel._stash_draft_for_owner(fork)
        assert target.read().draft.refs == original.refs
    finally:
        _release_harness_panel(panel)


def test_deleting_a_harness_session_clears_all_its_branch_drafts_and_keeps_others(
        tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        a = _online_session("a")
        b = _online_session("b")
        fake.client().sessions.update({a, b})
        a_main = _write_branch_draft_through_panel(panel, lane, a, "branch:main", "A 主分支")
        a_fork = _write_branch_draft_through_panel(panel, lane, a, "branch:fork-1", "A 分支")
        b_main = _write_branch_draft_through_panel(panel, lane, b, "branch:main", "B 主分支")
        legacy = draft_mod.DraftStore(panel.config, "legacy-local-p")
        assert legacy.write("旧本地 P 草稿", cursor_pos=2).saved is True
        assert legacy.path.is_file()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda _title: True)
        assert panel.delete_session(a) is True
        assert not a_main.exists() and not a_fork.exists(), "A 的所有分支草稿都必须一起走"
        assert b_main.is_file(), "B 的草稿一份都不许动"
        assert legacy.path.is_file(), "旧本地 P 草稿不许被删 A 顺手清掉"

        assert panel.delete_session(a) is False, "已删的会话再次删除不报成功"
        assert b_main.is_file() and legacy.path.is_file()

        assert panel.delete_session(b) is True
        assert not b_main.exists()
        assert legacy.path.is_file()
    finally:
        _release_harness_panel(panel)


def test_deleting_the_current_harness_session_does_not_recreate_its_branch_draft(
        tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        online = lane.harness_session_id()
        fake.client().sessions.add(online)
        panel.set_input_text("还没发出去的一句")
        assert panel._stash_draft() is True
        key = panel._composer_owner().draft_key
        path = draft_mod.draft_path(panel.config, key)
        assert path is not None and path.is_file()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda _title: True)
        assert panel.delete_session(online) is True
        _pump_deferred()
        assert not path.exists(), "删掉当前 Harness 会话之后不许把输入区草稿又写回去"
    finally:
        _release_harness_panel(panel)


def test_deleting_a_local_session_clears_its_harness_branch_drafts_too(tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        local = panel._current_session_id()
        online = lane.harness_session_id()
        fake.client().sessions.add(online)
        online_main = _write_branch_draft_through_panel(
            panel, lane, online, "branch:main", "线上主分支草稿")
        online_fork = _write_branch_draft_through_panel(
            panel, lane, online, "branch:fork-1", "线上分支草稿")
        legacy = draft_mod.DraftStore(panel.config, local)
        assert legacy.write("本地旧草稿", cursor_pos=1).saved is True
        assert panel._ensure_session_created() is True

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda _title: True)
        assert panel.delete_session(local) is True
        assert not online_main.exists() and not online_fork.exists()
        assert not legacy.path.exists()
    finally:
        _release_harness_panel(panel)


def _offer_queue(panel, text, *, session_id, branch_id):
    result = panel._turn_queue.offer(
        text, session_id=session_id, branch_id=branch_id, raw_text=text)
    assert result.accepted, result
    return result.message_id


def test_foreign_queue_stash_via_close_is_owned_by_session_and_cleared_on_delete(
        tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        a = _online_session("a")
        b = _online_session("b")
        fake.client().sessions.update({a, b})
        for text, owner, branch in (
                ("A 主分支外来排队", a, "branch:main"),
                ("A 分支外来排队", a, "branch:fork-1"),
                ("B 主分支外来排队", b, "branch:main")):
            _offer_queue(panel, text, session_id=owner, branch_id=branch)
        legacy = draft_mod.DraftStore(panel.config, "legacy-local-p")
        assert legacy.write("旧本地 P 草稿", cursor_pos=2).saved is True

        moved = panel.flush_queue_to_input()
        assert moved == 0
        assert panel.queue_count() == 0, "外来队列在关窗兜底时已合并进各自草稿"

        a_main_key = ComposerOwner(a, "branch:main").draft_key
        a_fork_key = ComposerOwner(a, "branch:fork-1").draft_key
        b_main_key = ComposerOwner(b, "branch:main").draft_key
        paths = {key: draft_mod.draft_path(panel.config, key)
                 for key in (a_main_key, a_fork_key, b_main_key)}
        for key, path in paths.items():
            assert path.is_file(), f"外来队列合并的草稿必须落盘：{key}"
        assert draft_mod.DraftStore(panel.config, a_fork_key).read().draft.text == "A 分支外来排队"
        assert legacy.path.is_file()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda _title: True)
        assert panel.delete_session(a) is True
        assert not paths[a_main_key].exists()
        assert not paths[a_fork_key].exists()
        assert paths[b_main_key].is_file(), "B 的外来队列草稿不许被删 A 带走"
        assert legacy.path.is_file(), "旧本地 P 草稿不许被删 A 带走"
    finally:
        _release_harness_panel(panel)


def test_foreign_queue_stash_without_branch_keeps_legacy_local_key_behavior(tmp_path):
    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        local_other = "legacy-local-other"
        _offer_queue(panel, "旧引擎外部排队", session_id=local_other, branch_id="")
        assert panel.flush_queue_to_input() == 0
        assert panel.queue_count() == 0

        store = draft_mod.DraftStore(panel.config, local_other)
        assert store.path.is_file()
        assert store.read().draft.text == "旧引擎外部排队"
        index = draft_mod.owner_index_path(panel.config, local_other)
        assert index is not None and not index.exists(), (
            "旧引擎无分支本地键仍按本地键存取，不新增归属索引")
        assert store.clear().ok is True and not store.path.exists()
    finally:
        _release_harness_panel(panel)


# ------------------------------------------------------------------ UTF-16 / 折叠光标
def _utf16_cases():
    return (
        ("甲🐟", 3, "甲🐟Z"),
        ("🐟甲", 3, "🐟甲Z"),
        ("中文", 1, "中Z文"),
    )


def test_utf16_cursor_restore_and_real_typing_never_split_a_surrogate(tmp_path):
    for text, cursor, expected in _utf16_cases():
        panel, service, _cfg = _panel(tmp_path / expected)
        try:
            first, second = _two_sessions(panel, service)
            panel.select_session(first)
            _type(panel, text, cursor=cursor)
            assert _cursor(panel) == cursor
            panel.select_session(second)
            panel.select_session(first)
            assert panel.input_text() == text
            assert _cursor(panel) == cursor, f"{text!r} 的 UTF-16 光标没有原样恢复"
            QTest.keyClicks(panel.input, "Z")
            assert panel.input_text() == expected
            assert _cursor(panel) == cursor + 1
        finally:
            panel.deleteLater()
            _pump_deferred()


def test_empty_composer_restores_empty_and_types_the_first_char(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        _type(panel, "", cursor=0)
        panel.select_session(second)
        panel.select_session(first)
        assert panel.input_text() == ""
        assert _cursor(panel) == 0
        QTest.keyClicks(panel.input, "Z")
        assert panel.input_text() == "Z"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_folded_paste_draft_keeps_the_full_text_cursor_for_restore(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        first, second = _two_sessions(panel, service)
        panel.select_session(first)
        body = "abc" * 1100
        mime = QMimeData()
        mime.setText(body)
        panel.input.insertFromMimeData(mime)
        assert panel.input.display_text() == fold_label(len(body))
        assert panel.input.textCursor().position() == 1, "折叠对象在文档里只占 1 个位置"

        panel.select_session(second)  # 存草稿：光标必须换算成全文坐标
        stored = draft_mod.DraftStore(panel.config, first).read().draft
        assert stored.text == body
        assert stored.cursor_pos == len(body), "折叠草稿存的是折叠文档位置，不是全文光标"

        panel.select_session(first)
        assert panel.input_text() == body
        assert _cursor(panel) == len(body)
        QTest.keyClicks(panel.input, "Z")
        assert panel.input_text() == body + "Z"
    finally:
        panel.deleteLater()
        _pump_deferred()
