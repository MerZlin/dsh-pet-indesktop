# -*- coding: utf-8 -*-
"""W70：关窗问一句的**顺序**——等附件取材时点关闭，问句没答之前什么都不许动。

**缺陷原状**：`closeEvent` 一进门就把三件做过就回不去的事做完（收危险命令卡 / 把队列搬
回输入区 / **把在途的附件取材作废**），之后才去看"要不要问一句"。于是用户在等附件时点
关闭、屏上明明摆着页内确认条「不关」，那一句其实已经被判了死刑：点「不关」窗口还在，
话却再也发不出去（状态行会如实写 `窗口关掉了`，可用户的意图是"没关，继续"）。

**现在的口径**是先问、后收口：问这一下零副作用；答「不关」/ `Esc` 就走开、在途的取材
照常放行；答「停并关闭」才取消取材并收口。

本文件用**两道屏障**量它，不用固定 sleep 猜时序：

* `threading.Event`：取材 worker 卡在屏障上，"什么时候解析完"由用例说了算；
* 排队信号：worker 一进解析就 `entered.emit()`（跨线程排队回 GUI 线程），用例在这个槽里
  替用户点关闭并作答——它一定落在**取材正在进行**的那一刻。

三条钉子（每一条在改前都红）：

1. 关窗**没答**之前，取材照常在路上（`preparing_attachments()` 仍为真、中断原因为空、
   零派发）；
2. 答「不关」/ `Esc` 之后解析放行，这一轮**恰好派发一次**，取到的正文真的进了请求；
3. 真点「停并关闭」之后**零派发**，正文与附件以**草稿**留在它自己的会话里（读盘那份），
   迟到的取材结果一个字都不投。
"""

from __future__ import annotations

import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6  # noqa: E402
from PySide6.QtCore import QObject, Qt, Signal, Slot  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from pet.assistant import draft_store as draft_store_mod  # noqa: E402
from pet.chat import attachment_tray as tray_mod  # noqa: E402
from pet.chat.attachments import MAX_TEXT_TOTAL_CHARS  # noqa: E402
from tests.test_assistant_p0_attachment_async import _docx, _warm  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _pump_until,
    app,
)

#: 屏障的等待上限（秒）：正常是毫秒级。比产品自己的取材超时（30 s）短，所以用例既不会
#: 挂死，也不会被产品那条超时抢先收口。
BARRIER_WAIT_S = 10.0


class _ParseBarrier(QObject):
    """取材的**起点屏障**：worker 第一次进解析就排队发声，放行由用例决定。

    `entered` 从 worker 线程发出、接收方是 GUI 线程里的 `QObject`，所以是排队投递：
    用例因此在"解析正在进行"这一确定时刻替用户动手，不靠 sleep 猜时间点。

    **只在第一次调用时卡住**：一次发送会解两次 `.docx`（`validation_problems_for` 的
    重校验 + `attachment_prompt_for` 的取材），用例只认第一下——否则同一个屏障会被
    触发两次，条目"那一刻的现场"就变成了第二下的现场。
    """

    entered = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self._fired = False

    def parse(self, path, max_chars=MAX_TEXT_TOTAL_CHARS + 1):
        # 只替换 `attachment_tray` 命名空间里的那个名字（与 `_slow_docx` 同一条口径）：
        # 走的仍是产品的 worker 路径，不是用例另写一遍取材。
        if not self._fired:
            self._fired = True
            self.entered.emit()
            self.release.wait(BARRIER_WAIT_S)
        return ("Word 正文：盛一峰 自动化测试", False)


class _UserAction(QObject):
    """在 **GUI 线程**里替用户做那几下（只有 `entered` 排队回来才执行）。"""

    def __init__(self, action) -> None:
        super().__init__()
        self._action = action
        self.ran = False

    @Slot()
    def run(self) -> None:
        self.ran = True
        self._action()


def _preparing_panel(tmp_path, monkeypatch):
    """一个**看得见**、正在等附件取材的面板（取材卡在屏障上，还没有任何派发）。"""
    panel, service, cfg = _panel(tmp_path)
    document = tmp_path / "简历.docx"
    _docx(document, ("盛一峰",))
    panel.add_attachments([document])
    panel.resize(940, 680)
    panel.show()
    app.processEvents()
    _warm(panel)
    barrier = _ParseBarrier()
    monkeypatch.setattr(tray_mod, "extract_docx_text", barrier.parse)
    return panel, service, cfg, barrier


def _close_while_preparing(panel, service, barrier, answer) -> dict:
    """取材进行中替用户点关闭，按 `answer` 作答，然后放行解析；返回那一刻的现场。"""
    seen: dict = {}

    def user() -> None:
        panel.close()
        seen["strip_open"] = panel.close_confirm.is_open()
        seen["visible"] = panel.isVisible()
        seen["preparing"] = panel.preparing_attachments()
        seen["interrupt"] = panel._prepare_interrupt
        seen["sent"] = list(service.sent)
        answer(panel)
        seen["strip_after"] = panel.close_confirm.is_open()
        seen["visible_after"] = panel.isVisible()
        barrier.release.set()

    probe = _UserAction(user)
    barrier.entered.connect(probe.run)
    panel.set_input_text("看看这份简历")
    panel.send_message()
    seen["probe_ran"] = probe.ran
    return seen


def _request_text(service) -> str:
    """最近一次真正派发的**用户消息正文**（"发了什么"的唯一证据）。"""
    for message in reversed(list(service.sent[-1][0])):
        if isinstance(message, dict) and str(message.get("role") or "") == "user":
            return str(message.get("content") or "")
        if str(getattr(message, "role", "")) == "user":
            return str(getattr(message, "content", "") or "")
    return ""


def _draft_of(cfg, session_id):
    return draft_store_mod.DraftStore(cfg, session_id).read().draft


def _draft_text(cfg, session_id) -> str:
    """这条会话**盘上**的草稿正文（空串 = 没有草稿）。"""
    draft = _draft_of(cfg, session_id)
    return "" if draft is None else draft.text


def _draft_attachment_names(cfg, session_id) -> list:
    draft = _draft_of(cfg, session_id)
    return [] if draft is None else [ref.name for ref in draft.refs]


def _prepare_worker_gone() -> bool:
    """取材 worker 退了吗（线程名是产品契约：`assistant-attach-prepare`）。

    它退出之前最后一步就是把结果 emit 出去，所以"线程没了"同时意味着"迟到的结果已经
    在 GUI 队列里排队了"——这时把队列跑空，才真的证明那条结果被丢掉。
    """
    return not [thread for thread in threading.enumerate()
                if thread.name.startswith("assistant-attach-prepare")]


def _teardown(panel) -> None:
    if shiboken6.isValid(panel):
        panel.deleteLater()
    _pump_deferred()


def test_plain_text_send_cannot_overtake_in_flight_attachment_prepare(tmp_path, monkeypatch):
    panel, service, _cfg, barrier = _preparing_panel(tmp_path, monkeypatch)
    sent_while_preparing = []

    def send_plain_text():
        try:
            panel.attachments.clear_attachments()
            panel.set_input_text("第二句纯文本")
            panel.send_message()
            sent_while_preparing.extend(service.sent)
        finally:
            barrier.release.set()

    probe = _UserAction(send_plain_text)
    barrier.entered.connect(probe.run)
    try:
        panel.set_input_text("原来的附件消息")
        panel.send_message()

        assert probe.ran
        assert sent_while_preparing == []
        assert len(service.sent) == 1
        assert "原来的附件消息" in _request_text(service)
        assert panel.input_text() == "第二句纯文本"
    finally:
        barrier.release.set()
        _teardown(panel)


# --------------------------------------------------------------- 1. 关窗没答
def test_a_close_question_nobody_has_answered_yet_leaves_the_prepare_alone(
        tmp_path, monkeypatch):
    """摆出确认条那一刻**什么都没动**；「不关」之后解析放行，恰好派发一次。"""
    panel, service, _cfg, barrier = _preparing_panel(tmp_path, monkeypatch)
    try:
        seen = _close_while_preparing(
            panel, service, barrier, lambda p: p.close_confirm.cancel_button.click())

        assert seen["probe_ran"], "取材起点没回到 GUI 线程，这条用例失去意义"
        # 关窗**还没答**：条在屏上，取材照常在路上，一个字都没被作废
        assert seen["strip_open"] is True, "忙时点关闭必须先问一句"
        assert seen["visible"] is True, "问法是页内确认条，不是把窗口关掉"
        assert seen["preparing"] is True, "关窗还没答就把在途的取材收掉了"
        assert seen["interrupt"] == "", (
            f"关窗没答就把这一句作废了：{seen['interrupt']!r}")
        assert seen["sent"] == [], "还没答就已经派发了"
        # 答「不关」：条收起来，窗口还在，这一句没有被判死
        assert seen["strip_after"] is False and seen["visible_after"] is True
        # 解析放行之后**恰好一次**派发，取到的正文真的进了请求
        assert len(service.sent) == 1, f"派发了 {len(service.sent)} 次，只允许一次"
        assert "盛一峰" in _request_text(service), _request_text(service)
        assert panel.isVisible() is True and panel.has_live_work() is True
    finally:
        _teardown(panel)


# --------------------------------------------------------------- 2. Esc 也是「不关」
def test_an_escape_answer_also_lets_the_parse_through_exactly_once(tmp_path, monkeypatch):
    """`Esc` 与「不关」同一条口径：只收这一次确认，在途的取材照常放行。"""
    panel, service, _cfg, barrier = _preparing_panel(tmp_path, monkeypatch)

    def press_escape(p) -> None:
        # 断言放在外面：槽里抛出的异常会被 PySide 吞掉，那样用例会以更难读的方式失败。
        QTest.keyClick(p.close_confirm, Qt.Key.Key_Escape)

    try:
        seen = _close_while_preparing(panel, service, barrier, press_escape)

        assert seen["probe_ran"], "取材起点没回到 GUI 线程，这条用例失去意义"
        assert seen["strip_open"] is True, "关窗这一下必须先把条摆出来"
        assert seen["preparing"] is True and seen["interrupt"] == ""
        assert seen["sent"] == [] and seen["visible"] is True
        assert seen["strip_after"] is False and seen["visible_after"] is True
        assert len(service.sent) == 1, f"派发了 {len(service.sent)} 次，只允许一次"
        assert "盛一峰" in _request_text(service), _request_text(service)
    finally:
        _teardown(panel)


# --------------------------------------------------------------- 3. 真点「停并关闭」
def test_a_confirmed_stop_and_close_drops_the_turn_and_keeps_the_draft(
        tmp_path, monkeypatch):
    """真点了「停并关闭」：零派发、窗口收起，正文与附件以草稿留在**这条会话**里。"""
    panel, service, cfg, barrier = _preparing_panel(tmp_path, monkeypatch)
    session_id = panel.current_session_id()
    try:
        assert session_id, "面板必须落在一条会话上，否则草稿无处安放"
        seen = _close_while_preparing(
            panel, service, barrier, lambda p: p.close_confirm.confirm_button.click())

        assert seen["probe_ran"], "取材起点没回到 GUI 线程，这条用例失去意义"
        # 答之前一个字节都没动：取材还在路上、零派发、窗口还看得见
        assert seen["preparing"] is True and seen["interrupt"] == ""
        assert seen["sent"] == [] and seen["visible"] is True
        # 确认之后才收口：窗口收起，这一轮**零派发**
        assert seen["visible_after"] is False, "确认之后必须真的关掉"
        assert service.sent == [], f"停了之后还派发了：{service.sent}"
        assert panel.isVisible() is False
        assert not panel.preparing_attachments()
        # 正文与附件以**草稿**留在它自己的会话里（读盘那份，不是读内存）
        assert panel.current_session_id() == session_id
        assert _draft_text(cfg, session_id) == "看看这份简历"
        assert _draft_attachment_names(cfg, session_id) == ["简历.docx"]
        # 迟到的取材结果一个字都不投：等 worker 退干净（它的最后一步就是 emit）再把
        # GUI 队列跑空，然后仍要零派发。
        assert _pump_until(_prepare_worker_gone, 5.0), "取材 worker 没有退干净"
        assert service.sent == [], f"迟到的结果被投进了回合：{service.sent}"
    finally:
        _teardown(panel)


# --------------------------------------- 关窗条必须如实（审计榜第 3 条，2026-12-05）
def test_the_close_bar_sentence_follows_the_live_waiting_state():
    """同一句偏好（关窗继续跑），**正在等你**与**没在等你**要说两句不同的话。

    改前两种状态共用「这一轮会继续在后台跑」：那一轮其实卡在等答案上，关窗之后不会自己
    往下走。这里连**派生**一起量：句子由 `waiting_for_user` 从 lane 的两张卡读出来，不是
    写死的第二份文案。
    """
    from types import SimpleNamespace

    from pet.assistant import close_confirm

    class _Lane:
        def __init__(self, *, question=None, approvals=()):
            self._question = question
            self._approvals = tuple(approvals)

        def pending_question(self):
            return self._question

        def pending_approvals(self):
            return self._approvals

    waiting_question = SimpleNamespace(_harness_lane=_Lane(question=object()))
    waiting_approval = SimpleNamespace(_harness_lane=_Lane(approvals=(object(),)))
    idle = SimpleNamespace(_harness_lane=_Lane())
    assert close_confirm.waiting_for_user(waiting_question) == close_confirm.KEEP_WAITING_ANSWER
    assert close_confirm.waiting_for_user(waiting_approval) == close_confirm.KEEP_WAITING_APPROVAL
    assert close_confirm.waiting_for_user(idle) == ""

    strip = close_confirm.CloseConfirmStrip()
    try:
        strip.ask_close(keep=True, waiting=close_confirm.waiting_for_user(waiting_question))
        assert strip.text_label.text() == close_confirm.KEEP_WAITING_ANSWER
        assert "会继续在后台跑" not in strip.text_label.text()
        strip.cancel_button.click()          # 「不关」照旧只收起
        assert not strip.is_open()
        strip.ask_close(keep=True, waiting=close_confirm.waiting_for_user(idle))
        assert strip.text_label.text() == close_confirm.KEEP_TEXT
        strip.ask_close(keep=False)
        assert strip.text_label.text() == close_confirm.TEXT
    finally:
        strip.deleteLater()
