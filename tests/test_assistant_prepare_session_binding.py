# -*- coding: utf-8 -*-
"""Astra P1：附件后台准备期间的**跨会话污染**。

**缺陷原状**（Astra 2026-11-01 审查反例）：发送准备（`_prepare_attachments`）在
`QEventLoop` 里等 worker 时，事件循环照常跑——用户可以在那几百毫秒里点侧栏另一条会话
（或按「新对话」）。旧代码只认"有没有准备任务"，不认"这个任务属于哪条会话 / 哪一份
输入"，于是准备一回来就接着用**当前** `self.session` 装配并派发：A 会话的正文与附件
发进了 B，`_prepare_composer` 又清掉 B 的输入区、`_stash_draft()` 把 B 的草稿写成空。

判据（每一条都能在改前红）：
1. 切走之后再回来的结果**一律不派发**（A 的字与附件一个字节都不进 B）；
2. B 的输入区与草稿保持原样（不许被 A 的收尾顺手清掉）；
3. A 的正文与附件以**草稿**形式留在 A（用户的东西不许因为切走就丢）；
4. 新对话 / 常驻侧栏鼠标点行 / 关窗 / 重复发送四条入口都要成立；
5. 同一次发送的**提交、附件记账、清理**都认按下发送那一瞬间的快照。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from pet.assistant import draft_store as draft_store_mod  # noqa: E402
from tests.test_assistant_p0_attachment_async import (  # noqa: E402
    _docx,
    _slow_docx,
    _warm,
)
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _send,
    app,
)

#: 慢解析时长：足够让"准备期间用户切会话"这一下真的落在等待窗口里。取 0.8s（而不是
#: 异步那条用例的 0.35s）是给慢 runner 留余量：调度点 120ms 到解析结束之间还有 680ms，
#: 不会因为 CI 一次 GC / 冷启动把"切走"挤到准备完成之后。
SLOW_SECONDS = 0.8


def _draft_text(cfg, session_id: str) -> str:
    """这条会话**盘上**的草稿正文（空串 = 没有草稿）。"""
    read = draft_store_mod.DraftStore(cfg, session_id).read()
    draft = read.draft
    return "" if draft is None else draft.text


def _draft_attachment_names(cfg, session_id: str) -> list[str]:
    read = draft_store_mod.DraftStore(cfg, session_id).read()
    draft = read.draft
    return [] if draft is None else [ref.name for ref in draft.refs]


def _session_with_message(panel, service, text: str) -> str:
    """发一句并结算，让这条会话真的落到盘上（`select_session` 要求它能被 load 回来）。"""
    rid = _send(panel, service, text)
    service.finished.emit(rid, "好")
    _pump_deferred()
    return panel.current_session_id()


def _sent_texts(service) -> list[str]:
    """每一次真正派发的**最后一条用户消息**正文（这是"发到了哪"的唯一证据）。

    请求体是 `prepare_turn` 装好的纯字典列表（`{"role": ..., "content": ...}`）。
    """
    out: list[str] = []
    for messages, _config, _rid in service.sent:
        for message in reversed(list(messages)):
            if isinstance(message, dict):
                if str(message.get("role") or "") == "user":
                    out.append(str(message.get("content") or ""))
                    break
            elif str(getattr(message, "role", "")) == "user":
                out.append(str(getattr(message, "content", "") or ""))
                break
    return out


# --------------------------------------------------------------- 1. 会话列表切走
def test_switching_session_while_preparing_never_sends_a_into_b(tmp_path, monkeypatch):
    """准备期间用 `select_session` 切到 B：这一句作废，B 一个字都不收到、草稿不动。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        b_id = _session_with_message(panel, service, "B 的旧话")
        panel.set_input_text("B 的草稿")
        panel._stash_draft()
        assert _draft_text(cfg, b_id) == "B 的草稿", "B 的草稿没写下去，用例前提不成立"
        sent_before = len(service.sent)

        panel.new_session()
        a_id = panel.current_session_id()
        assert a_id and a_id != b_id
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=SLOW_SECONDS)

        panel.set_input_text("A 的正文")
        _schedule(120, panel, lambda: panel.select_session(b_id))
        panel.send_message()

        # 1) 结果不派发（它已经不属于任何一条会话的当前输入）
        assert len(service.sent) == sent_before, (
            f"A 的正文被派发了：{_sent_texts(service)}")
        assert not panel.preparing_attachments(), "准备任务没有收尾"

        # 2) 现在停在 B，B 的输入区与草稿原样
        assert panel.current_session_id() == b_id
        assert panel.input_text() == "B 的草稿", (
            f"B 的输入区被 A 的收尾清掉了：{panel.input_text()!r}")
        assert _draft_text(cfg, b_id) == "B 的草稿", "B 的草稿被写成了空"

        # 3) A 的正文与附件以草稿形式留在 A（不许因为切走就丢）
        assert _draft_text(cfg, a_id) == "A 的正文"
        assert _draft_attachment_names(cfg, a_id) == ["简历.docx"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def _schedule(msec: int, context, slot):
    """`QTimer.singleShot` 的薄封装：只为了让上面的用例读起来是"到点做某事"。"""
    from PySide6.QtCore import QTimer

    QTimer.singleShot(msec, context, slot)
    return None


# --------------------------------------------------------------- 2. 新对话
def test_new_session_while_preparing_cancels_the_turn_and_keeps_both_sides(
        tmp_path, monkeypatch):
    """准备期间点「新对话」：这句不发，新会话的输入区是空的，A 的字留在 A 的草稿里。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        a_id = _session_with_message(panel, service, "A 的旧话")
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=SLOW_SECONDS)
        sent_before = len(service.sent)

        panel.set_input_text("A 的正文")
        _schedule(120, panel, panel.new_session)
        panel.send_message()

        assert len(service.sent) == sent_before, _sent_texts(service)
        assert panel.current_session_id() not in ("", a_id), "新对话没有真的开出来"
        assert panel.input_text() == "", "新会话的输入区不该带着上一句的字"
        assert not panel.preparing_attachments()
        assert _draft_text(cfg, a_id) == "A 的正文", "A 的正文丢了"
        assert _draft_attachment_names(cfg, a_id) == ["简历.docx"], "A 的附件丢了"
        assert _draft_text(cfg, panel.current_session_id()) == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------------------------------- 3. 常驻侧栏鼠标点行
def test_a_sidebar_row_click_while_preparing_switches_without_carrying_the_turn(
        tmp_path, monkeypatch):
    """常驻侧栏里**真点一行**（QTest.mouseClick）：切过去，但 A 这一句不跟着过去。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        b_id = _session_with_message(panel, service, "B 的旧话")
        panel.set_input_text("B 的草稿")
        panel._stash_draft()
        panel.new_session()
        a_id = panel.current_session_id()
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=SLOW_SECONDS)
        panel.refresh_sessions()
        panel.resize(940, 680)
        panel.show()
        app.processEvents()

        row = panel._row_of_session(b_id)
        assert row >= 0, "B 不在侧栏里，用例前提不成立"
        rect = panel._row_rect(row)
        assert rect.isValid() and not rect.isEmpty(), rect
        sent_before = len(service.sent)

        panel.set_input_text("A 的正文")

        def click_row() -> None:
            QTest.mouseClick(
                panel.session_list.viewport(), Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier, rect.center())

        _schedule(120, panel, click_row)
        panel.send_message()

        assert len(service.sent) == sent_before, (
            f"鼠标点行之后 A 的正文被派发了：{_sent_texts(service)}")
        assert panel.current_session_id() == b_id
        assert panel.input_text() == "B 的草稿"
        assert _draft_text(cfg, b_id) == "B 的草稿"
        assert _draft_text(cfg, a_id) == "A 的正文"
        assert not panel.preparing_attachments()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------------------------------- 4. 重复发送
def test_pressing_send_again_while_preparing_does_not_double_send_or_lose_the_snapshot(
        tmp_path, monkeypatch):
    """准备期间再按一次发送：仍然只有一次派发，而且发的是按下那一刻的快照。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=SLOW_SECONDS)
        sent_before = len(service.sent)

        panel.set_input_text("A 的正文")
        _schedule(120, panel, panel.send_message)
        panel.send_message()

        assert len(service.sent) == sent_before + 1, (
            f"派发了 {len(service.sent) - sent_before} 个回合，只允许一个")
        assert "A 的正文" in _sent_texts(service)[-1]
        assert panel.input_text() == "", "这一句已经发出去了，输入区该清空"
        assert not panel.preparing_attachments()
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------------------------------- 5. 关窗
def test_closing_the_window_while_preparing_keeps_the_input_as_the_draft(
        tmp_path, monkeypatch):
    """关窗时还在等附件：不派发，而且这半句话真的以草稿留在它自己的会话里。

    W70：关窗先问一句（页内确认条），所以这里补上用户真的点「停并关闭」那一下——判据
    一条不动（零派发 / 窗口收起 / 正文与附件落在**这条会话**的草稿里）。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        a_id = _session_with_message(panel, service, "A 的旧话")
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=SLOW_SECONDS)
        sent_before = len(service.sent)
        panel.show()
        app.processEvents()

        panel.set_input_text("A 的正文")

        asked: list = []

        def close_and_confirm() -> None:
            panel.close()
            asked.append(panel.close_confirm.is_open())
            panel.close_confirm.confirm_button.click()

        _schedule(120, panel, close_and_confirm)
        panel.send_message()

        assert asked == [True], "忙时点关闭必须先问一句（页内确认条）"
        assert len(service.sent) == sent_before, _sent_texts(service)
        assert panel.isVisible() is False
        assert not panel.preparing_attachments()
        assert _draft_text(cfg, a_id) == "A 的正文"
        assert _draft_attachment_names(cfg, a_id) == ["简历.docx"]
    finally:
        import shiboken6

        if shiboken6.isValid(panel):
            panel.deleteLater()
            _pump_deferred()


# --------------------------------------------------------------- 6. 快照三件事同源
def test_the_attachment_ledger_records_the_snapshot_not_the_live_tray(
        tmp_path, monkeypatch):
    """记账认**按下发送那一刻**的附件：准备期间往托盘里加的那一份不进这一轮的账。

    这一条钉的是"提交 / 记账 / 清理同快照"：旧实现 `_record_turn_attachments` 读的是
    活的 `self.attachment_paths`，而准备期间事件循环照常跑——用户拖进来的第二份文件会
    被记进"这一轮发出去的附件"，重试时却根本发不出去（它没进请求）。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        first = tmp_path / "简历.docx"
        _docx(first, ("盛一峰",))
        late = tmp_path / "晚到的.txt"
        late.write_text("准备期间才加进来的", encoding="utf-8")
        panel.add_attachments([first])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=SLOW_SECONDS)
        sent_before = len(service.sent)

        panel.set_input_text("看看这份简历")
        _schedule(120, panel, lambda: panel.add_attachments([late]))
        panel.send_message()

        assert len(service.sent) == sent_before + 1, "这一轮要真的发出去"
        ledger = panel._attachment_ledger()
        turns = () if ledger is None else ledger.turns()
        assert turns, "这一轮没有落成附件账本"
        names = list(turns[-1].names())
        assert names == ["简历.docx"], f"记账里混进了没发出去的那一份：{names}"
        # 这一份没进请求，也不许被这次收尾顺手清掉（它还在输入区等用户处理）
        assert [path.name for path in panel.attachment_paths] == ["晚到的.txt"]
    finally:
        panel.deleteLater()
        _pump_deferred()


if __name__ == "__main__":  # pragma: no cover - 手动排查入口
    raise SystemExit(pytest.main([__file__, "-q"]))
