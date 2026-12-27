# -*- coding: utf-8 -*-
"""K6A 忙时插话（steering）在**面板**与**真实交接窗口**上的行为。

三条用户可见的纪律（合同「用户可见结果」）：

1. 回合忙时输入框与发送键仍可用、停止键同时保留；补充立即出现在消息区；
2. 已注入的补充按 `U0,S1,A0` 落盘（回答确实看到过它），**不是** `U0,A0,S1`；
3. 迟到（最终回答已经开始之后才到）的补充按键序落盘为 `U0,A0,S1`，并自动成为
   **一个**后续回合；停止/失败时未注入的那条被保留但绝不自动开新回合。

前 13 条用假 service 驱动面板（面板行为本身），最后两条走**真实的**
`ChatService`（QThread）+ 真实 `provider.stream` 编排 + 真实工具注册表的交接窗口：
只在网络两处（`_complete_json` / `_stream_answer`）给脚本，其余全是生产代码。
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import jobs as job_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _send,
)

ROLE_USER = asst_cards.ROLE_USER
ROLE_ASSISTANT = asst_cards.ROLE_ASSISTANT

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 小工具


def _pump_until(predicate, budget: float = 20.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _queue_of(service):
    """面板这一回合真正交出去的队列（就是 provider 会读的那一个）。"""
    return service.sent[-1][1].steering


def _offer(panel, text):
    """忙时**显式插话** = 把这句话作为补充插进这一轮（W9-UX §4：`Ctrl+Enter` 那条路）。

    2026-11-15 W9-UX 起，忙时按 Enter 的默认动作改成**排队**（`test_assistant_harness_e_ui_w9`
    的 E-Q 组盯着队列）；插话能力本身没有变，只是入口从"默认"变成"显式"。
    本文件所有断言仍是关于**插话**的，所以入口跟着改成显式那一个。
    """
    panel.set_input_text(text)
    panel.send_message(steer=True)
    app.processEvents()


def _flushed(panel, cfg):
    store = asst_session.store(cfg)
    store.flush()
    session = store.load(panel.session.session_id, asst_session.character_id())
    assert session is not None
    return session


def _contents(session) -> list:
    return [message.content for message in session.messages]


def _roles(panel) -> list:
    return [bubble.role for bubble in panel._bubbles]


# ---------------------------------------------------------------- 1. 忙时仍可用


def test_a_busy_turn_keeps_the_input_send_and_stop_all_usable(tmp_path):
    """忙时不再禁用输入：输入框、发送键、停止键三者同时可用。"""
    panel, service, _ = _panel(tmp_path)
    try:
        _send(panel, service, "长任务")
        app.processEvents()
        assert not panel.stop_button.isHidden(), "停止键必须在"
        assert not panel.send_button.isHidden(), "发送键不许在忙时消失（那是排队入口）"
        assert panel.input.isEnabled() is True
        panel.set_input_text("插一句")
        app.processEvents()
        assert panel.send_enabled() is True, "忙时输入非空就该能按"
        assert panel.input_enabled() is True
        # W9-UX §4：忙时按 Enter 是**排队**，插话搬到 Ctrl+Enter；两条路都要在提示里
        # 说清（"这一轮"那句仍要在——它回答"这句话去哪"）。
        assert panel.send_button.accessibleName() == "发送"
        tip = panel.send_button.toolTip()
        assert "这一轮" in tip and "排队" in tip and "Ctrl+Enter" in tip, tip

        service.stopped.emit(service.sent[0][2])
        app.processEvents()
        assert panel.stop_button.isHidden()
        assert "发送" in panel.send_button.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_offered_supplement_shows_immediately_without_a_second_answer_bubble(tmp_path):
    """offer：立即上屏一条用户气泡；**不**重复创建助手气泡。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        assert _roles(panel) == [ROLE_USER, ROLE_ASSISTANT]
        _offer(panel, "补充一句")
        assert _roles(panel) == [ROLE_USER, ROLE_USER, ROLE_ASSISTANT], (
            "补充排在回答之前（回答确实会看到它），而且助手气泡只有一个")
        assert panel._active_bubble().role == ROLE_ASSISTANT, (
            "流式写入的目标必须仍是回答气泡")
        assert panel._bubbles[1].text() == "补充一句"
        assert panel.input_text() == "", "接受之后输入区清空"
        assert _queue_of(service).pending_count == 1
        assert panel.state_text().startswith("正在处理")
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_rejected_supplement_keeps_the_input_and_shows_the_reason(tmp_path):
    """上限拒绝发生在清空输入/上屏之前；原因看得见。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        for index in range(8):
            _offer(panel, f"第 {index} 条")
        assert queue.pending_count == 8
        assert len(panel._bubbles) == 1 + 8 + 1

        panel.set_input_text("第九条")
        panel.send_message(steer=True)
        app.processEvents()
        assert queue.pending_count == 8, "第九条不许挤进队列"
        assert len(panel._bubbles) == 1 + 8 + 1, "被拒的补充不许上屏"
        assert panel.input_text() == "第九条", "被拒时输入必须原样留着（不静默丢）"
        assert "8" in panel.attachment_notice_text(), panel.attachment_notice_text()
        assert panel.send_enabled() is True
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_over_long_supplement_is_rejected_without_clearing_the_input(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        too_long = "字" * 12001
        panel.set_input_text(too_long)
        panel.send_message(steer=True)
        app.processEvents()
        assert _queue_of(service).pending_count == 0
        assert panel.input_text() == too_long
        assert "12000" in panel.attachment_notice_text()
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 2. 已注入的落盘顺序


def test_an_injected_supplement_is_persisted_before_the_answer(tmp_path):
    """provider drain → 面板落盘 S1；终态再落 A0：顺序 `U0,S1,A0`。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        _offer(panel, "补充一句")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True, "提交成功才算发出"
        service.activity.emit(rid, "steering", items[0].message_id)
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == ["做件事", "补充一句"], (
            "发出并落盘的那一刻顺序就是 U0,S1，不等回答结束")
        assert panel.state_text().startswith("正在处理")
        assert "发出" in panel.state_text()

        service.finished.emit(rid, "好了")
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == ["做件事", "补充一句", "好了"]
        assert _roles(panel) == [ROLE_USER, ROLE_USER, ROLE_ASSISTANT]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_steering_event_for_another_request_is_ignored(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        _offer(panel, "补充一句")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        service.activity.emit("other-request", "steering", items[0].message_id)
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == ["做件事"], "旧/别的回合的事件不许落盘"
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_repeated_steering_event_persists_the_message_only_once(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        _offer(panel, "补充一句")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        service.activity.emit(rid, "steering", items[0].message_id)
        service.activity.emit(rid, "steering", items[0].message_id)
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == ["做件事", "补充一句"]
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == ["做件事", "补充一句", "好了"]
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 3. 迟到 → 后续回合


def test_a_late_supplement_becomes_one_followup_turn_after_the_answer(tmp_path):
    """最终回答之后才到的补充：先落旧回答，再落它，然后自动开**一个**后续回合。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到的补充")
        late_id = _queue_of(service).pending_ids[0]

        service.finished.emit(rid, "好了")
        app.processEvents()

        assert len(service.sent) == 2, "迟到补充要自动成为一个后续回合（只一个）"
        follow_messages, follow_config, follow_rid = service.sent[1]
        assert "迟到的补充" in json.dumps(follow_messages, ensure_ascii=False)
        assert follow_config.agent.turn_uid == late_id, (
            "后续回合用既有的用户消息身份，不伪造新输入")
        assert _contents(_flushed(panel, cfg)) == ["做件事", "好了", "迟到的补充"], (
            "落盘顺序必须是 U0,A0,S1")
        assert _roles(panel) == [ROLE_USER, ROLE_ASSISTANT, ROLE_USER, ROLE_ASSISTANT], (
            "屏上的顺序与落盘一致：补充排在旧回答之后")
        assert panel._active_bubble().role == ROLE_ASSISTANT
        assert "后续" in panel.state_text()

        service.finished.emit(follow_rid, "补充也答了")
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == [
            "做件事", "好了", "迟到的补充", "补充也答了"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_multiple_late_supplements_merge_into_exactly_one_followup_turn(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到一")
        _offer(panel, "迟到二")
        assert _queue_of(service).pending_count == 2

        service.finished.emit(rid, "好了")
        app.processEvents()

        assert len(service.sent) == 2, "多条迟到补充只开一个后续回合，不连发"
        messages = json.dumps(service.sent[1][0], ensure_ascii=False)
        assert "迟到一" in messages and "迟到二" in messages
        assert _contents(_flushed(panel, cfg)) == ["做件事", "好了", "迟到一", "迟到二"]
        assert _roles(panel) == [
            ROLE_USER, ROLE_ASSISTANT, ROLE_USER, ROLE_USER, ROLE_ASSISTANT]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_followup_turn_can_itself_receive_a_supplement(tmp_path):
    """后续回合也是普通回合：忙时还能接着插话（不连发、不重复）。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到")
        service.finished.emit(rid, "好了")
        app.processEvents()
        follow_rid = service.sent[1][2]
        queue = _queue_of(service)
        assert queue.pending_count == 0, "后续回合用的是新队列"

        _offer(panel, "后续里再补一句")
        assert queue.pending_count == 1
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        service.activity.emit(follow_rid, "steering", items[0].message_id)
        app.processEvents()
        service.finished.emit(follow_rid, "答完了")
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == [
            "做件事", "好了", "迟到", "后续里再补一句", "答完了"]
        assert len(service.sent) == 2
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 4. 停止优先


def test_stop_with_a_pending_supplement_keeps_it_but_starts_no_followup(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        _offer(panel, "还没用上的话")
        panel.stop_message()          # 队列先收口，再停模型流
        service.stopped.emit(rid)
        app.processEvents()

        assert len(service.sent) == 1, "停止之后零后续请求"
        contents = _contents(_flushed(panel, cfg))
        assert contents[0] == "长任务"
        assert "未完成" in contents[1], "旧回合终态先落盘"
        assert contents[2] == "还没用上的话", "未注入的补充被保留（不静默丢）"
        assert "保留" in panel.state_text(), panel.state_text()
        assert _roles(panel) == [ROLE_USER, ROLE_ASSISTANT, ROLE_USER], (
            "屏上顺序与落盘一致：U0,A0,S1")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_rejected_reply_write_never_starts_a_followup_turn(tmp_path):
    """旧回复被存储层拒写：**不许**拿它去开后续回合，拒绝事实留给这一轮的终态。

    旧实现在 `_after_answer_supplements` **之后**才读 `_persistence_rejected`，而自动
    follow-up 的派发会把它清零——于是"回复没落盘"这件事整块消失，任务还报完成。
    """
    panel, service, cfg = _panel(tmp_path)
    original = panel.store.append_messages_with_status

    def reject_assistant(session, messages, **options):
        if all(getattr(message, "role", "") == ROLE_ASSISTANT for message in messages):
            return session, [], False
        return original(session, messages, **options)

    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到的补充")
        panel.store.append_messages_with_status = reject_assistant
        job = panel.current_turn_job()
        assert job is not None

        service.finished.emit(rid, "好了")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        assert len(service.sent) == 1, "回复都没落盘，不许拿它去开后续回合"
        contents = _contents(_flushed(panel, cfg))
        assert contents[0] == "做件事"
        assert "迟到的补充" in contents, f"补充要原样保留：{contents}"
        settled = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert settled.status == job_mod.STATUS_FAILED, settled.status
        assert "保存失败" in settled.error, settled.error
        assert "保存失败" in panel.state_text(), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_supplement_already_injected_survives_a_stop(tmp_path):
    """先 drain 后停止：已注入的事实不丢，顺序仍是 U0,S1,A0，且不重复。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        queue = _queue_of(service)
        _offer(panel, "赶在停止之前")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        service.activity.emit(rid, "steering", items[0].message_id)
        app.processEvents()
        panel.stop_message()
        service.stopped.emit(rid)
        app.processEvents()

        contents = _contents(_flushed(panel, cfg))
        assert contents[0] == "长任务"
        assert contents[1] == "赶在停止之前"
        assert "未完成" in contents[2]
        assert len(service.sent) == 1
        assert "保留" not in panel.state_text(), "已经注入过就不该说没生效"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_stop_before_any_claim_leaves_the_queue_uninjectable(tmp_path):
    """停止先于占用：队列再也不许交出一条补充（两种交错的另一半）。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        queue = _queue_of(service)
        _offer(panel, "还没来得及说")
        panel.stop_message()
        assert queue.claim() == ("", ())
        assert queue.injected() == ()
        assert queue.take_followup() == ()
        service.stopped.emit(rid)
        app.processEvents()
        assert len(service.sent) == 1
        assert _contents(_flushed(panel, cfg))[2] == "还没来得及说"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_failure_with_a_pending_supplement_retains_it_and_never_retries(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        _offer(panel, "留着的话")
        service.error.emit(rid, "网络连接失败：timed out")
        app.processEvents()

        contents = _contents(_flushed(panel, cfg))
        assert contents[0] == "长任务"
        assert "本轮失败" in contents[1]
        assert contents[2] == "留着的话"
        assert len(service.sent) == 1, "失败之后不自动重试、也不自动开后续"
        assert panel.state_text().startswith("上一轮失败 · 可重试")
        assert "保留" in panel.state_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_duplicate_terminal_signal_does_not_duplicate_the_answer(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到")
        service.finished.emit(rid, "好了")
        app.processEvents()
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert len(service.sent) == 2, "重复终态不许再开第二个后续回合"
        assert _contents(_flushed(panel, cfg)) == ["做件事", "好了", "迟到"]
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 5. 附件与隔离


def test_a_supplement_with_an_attachment_keeps_display_and_model_text_apart(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        doc = tmp_path / "补充.txt"
        doc.write_text("补充附件正文 AAA", encoding="utf-8")
        assert panel.add_attachments([str(doc)]) == [doc.resolve()]
        _offer(panel, "看附件")

        queue = _queue_of(service)
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        item = items[0]
        assert "补充附件正文 AAA" in item.request_text, "模型要看到附件内容"
        assert "补充附件正文 AAA" not in item.display_text, "上屏/落盘只写人能看懂的话"
        assert "附件：补充.txt" in item.display_text
        assert panel.attachment_paths == [], "附件托盘只清一次"
        assert panel.session.messages[-1].content == "做件事"
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_two_panels_never_share_a_steering_queue(tmp_path):
    first, first_service, _ = _panel(tmp_path / "a")
    second, second_service, _ = _panel(tmp_path / "b")
    try:
        rid = _send(first, first_service, "长任务")
        _offer(first, "给第一个窗口的话")
        assert _queue_of(first_service).pending_count == 1

        second.set_input_text("第二个窗口的正常消息")
        second.send_message()
        app.processEvents()
        assert len(second_service.sent) == 1
        assert _queue_of(second_service) is not _queue_of(first_service)
        assert _queue_of(second_service).pending_count == 0
        assert _roles(second) == [ROLE_USER, ROLE_ASSISTANT]

        first_service.stopped.emit(rid)
        app.processEvents()
        second_service.stopped.emit(second_service.sent[0][2])
        app.processEvents()
    finally:
        first.deleteLater()
        second.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 6. 真实交接窗口


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：QThread / provider 编排 / 工具注册表 / 面板接线全是生产代码。"""

    def __init__(self, rounds=(), answer="完成"):
        self.rounds = list(rounds)
        self.answer = answer
        #: 每一轮回答依次取一条（空 = 全都用 `answer`）；用来分辨"这是第几轮"
        self.answers: list = []
        #: True 时最终回答会卡在 `answer_release` 上（制造"最终流式在途"的窗口）
        self.answer_gate = False
        #: 逐轮闸门：第 N 轮回答等 `answer_gates[N-1]`（多回合时序要确定性）
        self.answer_gates: list = []
        self.answer_count = 0
        self.planner_payloads: list = []
        self.answer_messages = None
        self.answer_started = threading.Event()
        self.answer_release = threading.Event()
        self.answer_entered = threading.Event()
        self.planner_gate: threading.Event | None = None
        self.planner_entered = threading.Event()

    def _complete_json(self, payload, config, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.planner_payloads.append(json.loads(json.dumps(payload["messages"])))
        if self.planner_gate is not None:
            self.planner_entered.set()
            assert self.planner_gate.wait(30.0), "测试没有放行 planner"
        if not self.rounds:
            return {"content": "", "tool_calls": []}
        return self.rounds.pop(0)

    def _stream_answer(self, messages, config, cancel_event, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = json.loads(json.dumps(messages))
        self.answer_entered.set()
        self.answer_started.set()
        self.answer_count += 1
        if self.answer_gates:
            gate = self.answer_gates[min(self.answer_count, len(self.answer_gates)) - 1]
            assert gate.wait(30.0), "测试没有放行本轮回答"
        elif self.answer_gate:
            self.answer_release.wait(30.0)
        yield self.answers.pop(0) if self.answers else self.answer
        return True

    def _open(self, payload, config, accept, on_submit=None):   # pragma: no cover
        raise AssertionError("这一族测试不许真的发请求")


def _real_panel(tmp_path, provider, *, workspace=None):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    if workspace is not None:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(workspace))
        cfg.set("chat_agent_fs_roots", str(workspace))
    service = ChatService(provider=provider)
    panel = asst_panel.AssistantPanel(cfg, service=service)
    return panel, service, cfg


def _close_real(panel, service):
    provider_release = getattr(service, "provider", None)
    release = getattr(provider_release, "answer_release", None)
    if release is not None:
        release.set()
    panel.close()
    service.shutdown()
    _pump_deferred()


def test_real_qthread_hands_the_supplement_to_the_planner_and_to_the_answer(tmp_path):
    """真实 `ChatService`（QThread）+ 真实 `provider.stream` + 真实工具注册表。

    在第一次规划请求**在途**时插话：第二轮 planner 请求与最终回答都要看到它，
    落盘顺序是 `U0,S1,A0`，而 QThread 侧只发一条只带 id 的 steering 事件。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "note.txt"
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "fs_write",
                         "arguments": json.dumps({"path": str(target), "content": "hi"})}}]},
        {"content": "", "tool_calls": []},
    ])
    provider.planner_gate = threading.Event()
    panel, service, cfg = _real_panel(tmp_path, provider, workspace=workspace)
    try:
        panel.set_input_text("写个文件")
        panel.send_message()
        assert _pump_until(provider.planner_entered.is_set), "第一次规划请求没发出来"

        panel.set_input_text("补充：文件名改成 note.txt")
        panel.send_message(steer=True)
        app.processEvents()
        queue = panel._steering
        assert queue is not None and queue.pending_count == 1
        supplement_id = queue.pending_ids[0]

        provider.planner_gate.set()
        assert _pump_until(lambda: provider.answer_started.is_set()), "最终回答没开始"
        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text() == "完成"), panel.state_text()
        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        contents = [message.content for message in session.messages]
        assert contents == ["写个文件", "补充：文件名改成 note.txt", "完成"], contents
        assert target.read_text(encoding="utf-8") == "hi", "真实工具真的执行了"

        planner_text = json.dumps(provider.planner_payloads[-1], ensure_ascii=False)
        assert "文件名改成 note.txt" in planner_text
        answer_text = json.dumps(provider.answer_messages, ensure_ascii=False)
        assert answer_text.count("文件名改成 note.txt") == 1
        assert supplement_id
    finally:
        _close_real(panel, service)


def test_real_qthread_stop_during_the_answer_starts_no_followup_turn(tmp_path):
    """最终回答已经在流式时按停止：补充既不进旧请求，也不开后续回合。"""
    provider = _Scripted(answer="写好了")
    provider.answer_gate = True
    panel, service, cfg = _real_panel(tmp_path, provider)
    try:
        panel.set_input_text("写一段话")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set), "最终回答没开始"

        panel.set_input_text("回答中途才打的字")
        panel.send_message(steer=True)
        app.processEvents()
        assert panel._steering is not None
        assert panel._steering.pending_count == 1
        assert "回答中途才打的字" not in json.dumps(
            provider.answer_messages, ensure_ascii=False), "迟到补充不许塞进旧请求"

        panel.stop_message()
        provider.answer_release.set()
        assert _pump_until(lambda: "停下" in panel.state_text()), panel.state_text()
        assert _pump_until(lambda: not service.has_running_workers())

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        contents = [message.content for message in session.messages]
        assert contents[0] == "写一段话"
        assert "未完成" in contents[1]
        assert contents[2] == "回答中途才打的字", "未注入的补充被保留"
        assert len(contents) == 3, "停止之后不许自动开后续回合"
    finally:
        _close_real(panel, service)


# ---------------------------------------------------------------- 7. 自审：最脆弱的五个假设
#
# 每条都是"假设能被打破"的尝试：反例确实发生了，而产品只允许一种结果——不重复、
# 不丢、不串台、不多发请求。假设一旦不成立，这些用例就该变红。


def test_h1_terminal_arriving_before_the_steering_event_still_persists_once(tmp_path):
    """假设 1：steering 事件按 FIFO 先于终态到达（同一 worker 线程排队）。

    生产里两条信号都由同一个 worker 线程 `emit`，所以"终态先到"不可达；但假设要能
    被打：真发生时只允许"落一次、不重、不丢、不抛"。位置由**队列状态**决定——
    这条已经提交（`sent`），所以即使事件后到，终态结算也会把它按 `U0,S1,A0` 放在
    回答之前（P1-1 的"终态统一从同一状态取，不让面板自己猜"）。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        queue = _queue_of(service)
        _offer(panel, "先注入后停止")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        panel.stop_message()
        service.stopped.emit(rid)                       # 终态先到
        app.processEvents()
        service.activity.emit(rid, "steering", items[0].message_id)   # 事件后到
        app.processEvents()

        contents = _contents(_flushed(panel, cfg))
        assert contents.count("先注入后停止") == 1, contents
        assert contents[0] == "长任务" and contents[1] == "先注入后停止", contents
        assert "未完成" in contents[2], contents
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_h2_streaming_text_lands_in_the_answer_bubble_with_eight_supplements(tmp_path):
    """假设 2：`_active_bubble()` 永远指向回答气泡（补充气泡插在它**之前**）。

    反例：连插 8 条（容量上限）之后再来正文增量，正文必须还写进回答气泡。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        for index in range(8):
            _offer(panel, f"第 {index} 条")
        assert len(panel._bubbles) == 1 + 8 + 1
        assert panel._active_bubble().role == ROLE_ASSISTANT
        service.delta.emit(rid, "正文来了")
        app.processEvents()
        assert panel._bubbles[-1].text() == "正文来了"
        for index in range(8):
            assert f"第 {index} 条" in panel._bubbles[1 + index].text()
        assert panel._bubbles[0].text() == "做件事"
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_h3_stale_finished_after_a_new_turn_starts_no_followup(tmp_path):
    """假设 3：旧回合的迟到信号进不来（`_is_current` 按 request_id 认）。

    反例：停止之后开新回合，再把旧回合的 `finished` 补发一次——不许落盘、不许开后续。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        first = _send(panel, service, "第一件事")
        _offer(panel, "第一件事的迟到补充")
        panel.stop_message()
        service.stopped.emit(first)
        app.processEvents()

        second = _send(panel, service, "第二件事")
        assert len(service.sent) == 2
        service.finished.emit(first, "旧回合迟到的回答")
        app.processEvents()

        assert len(service.sent) == 2, "迟到的旧回合信号不许开第三个回合"
        contents = _contents(_flushed(panel, cfg))
        assert "旧回合迟到的回答" not in contents, contents
        assert contents[0] == "第一件事"
        service.finished.emit(second, "第二件事答完")
        app.processEvents()
        assert _contents(_flushed(panel, cfg))[-1] == "第二件事答完"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_h4_a_followup_turn_keeps_draining_its_own_queue(tmp_path):
    """假设 4：后续回合拿到的是**新**队列（不是上一轮的残留）。

    反例：后续回合里再插一条，它必须进新队列、落在新回答之前；旧队列已经不接受任何
    补充（`closed`）。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        old_queue = _queue_of(service)
        _offer(panel, "迟到的话")
        service.finished.emit(rid, "好了")
        app.processEvents()

        new_queue = _queue_of(service)
        assert new_queue is not old_queue
        assert old_queue.closed is True
        assert old_queue.offer(display_text="再挤进旧回合", request_text="再挤进旧回合").accepted is False

        follow_rid = service.sent[1][2]
        _offer(panel, "后续里的话")
        claim_id, items = new_queue.claim()
        assert new_queue.commit(claim_id) is True
        service.activity.emit(follow_rid, "steering", items[0].message_id)
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == [
            "做件事", "好了", "迟到的话", "后续里的话"]
        service.finished.emit(follow_rid, "答完了")
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == [
            "做件事", "好了", "迟到的话", "后续里的话", "答完了"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_h5_an_attachment_failure_in_a_supplement_never_enqueues_or_clears(tmp_path):
    """假设 5：取材失败时"输入与附件都还在"（拒绝发生在清空之前）。

    反例：附件在校验之后被删掉（严格取材抛错）→ 不入队、不上屏、输入与芯片原样留着。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        doc = tmp_path / "会消失.txt"
        doc.write_text("正文", encoding="utf-8")
        assert panel.add_attachments([str(doc)]) == [doc.resolve()]
        doc.unlink()                      # 校验之后、取材之前文件没了
        panel.set_input_text("看这个附件")
        panel.send_message(steer=True)
        app.processEvents()

        assert _queue_of(service).pending_count == 0
        assert len(panel._bubbles) == 2, "被拒的补充不许上屏"
        assert panel.input_text() == "看这个附件", "输入必须原样留着"
        assert panel.attachment_notice_text(), "原因要看得见"
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_closed_store_writer_keeps_the_existing_observable_semantics(tmp_path, caplog):
    """写盘关闭时：补充与用户正文走**同一条**可观测语义（不假装落盘、也不吞掉）。

    补充保持在窗口的会话快照中，但不能绕过 writer 或消费待发账本。
    """
    import logging

    from pet.chat import session_store

    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        _offer(panel, "写盘已经关掉了")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        assert session_store.close_all_writers(permanent=True)
        with caplog.at_level(logging.WARNING):
            service.activity.emit(rid, "steering", items[0].message_id)
            app.processEvents()
        assert any("未落盘" in record.getMessage() for record in caplog.records), (
            [record.getMessage() for record in caplog.records])
        assert _contents(panel.session) == ["做件事", "写盘已经关掉了"]
        assert items[0].message_id in panel._steering_pending
        service.error.emit(rid, "本轮失败")
        app.processEvents()
        contents = _contents(panel.session)
        assert contents[:2] == ["做件事", "写盘已经关掉了"]
        assert len(contents) == 3 and "本轮失败" in contents[-1]
        assert panel._answer_bubble().detail_text() == "本轮失败"
        assert panel._delivery_save_failed and "保存失败" in panel.attachment_notice_text()
        assert _contents(_flushed(panel, cfg)) == ["做件事"]
    finally:
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("change", ["deleted", "cleared", "replaced"])
@pytest.mark.parametrize("writer_closed", [False, True])
def test_a_late_error_cannot_write_to_a_session_that_lost_its_turn(tmp_path, change, writer_closed):
    from pet.chat import session_store

    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service)
        other = asst_session.store(cfg)
        target = _flushed(panel, cfg)
        path = asst_session.session_path(cfg, target.session_id)
        meta = path.with_suffix(".meta")
        if change == "deleted":
            assert other.delete(target)
        elif change == "cleared":
            assert other.clear(target) is not None
        else:
            replacement = other.create(target.character_id, target.provider_id, target.system_prompt)
            replacement.session_id = target.session_id
            replacement.created_at = "2000-01-01T00:00:00+00:00"
            replacement.messages = target.messages[:]
            assert other.save(replacement)
        assert other.flush()
        if writer_closed:
            assert session_store.close_all_writers(permanent=True)
        before = tuple(file.read_bytes() if file.exists() else None for file in (path, meta))

        service.error.emit(rid, "迟到的错误")
        app.processEvents()
        assert other.flush()
        after = tuple(file.read_bytes() if file.exists() else None for file in (path, meta))
        assert after == before
        assert _contents(panel.session) == ["做件事"]
        assert panel._delivery_save_failed
    finally:
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("writer_closed", [False, True])
def test_a_late_error_keeps_messages_from_another_store(tmp_path, writer_closed):
    from pet.chat import session_store
    from pet.chat.models import ChatMessage

    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service)
        other = asst_session.store(cfg)
        stale = panel.session
        _, _, accepted = other.append_messages_with_status(
            stale, [ChatMessage(ROLE_USER, "另一窗口的新消息")])
        assert accepted and other.flush()
        if writer_closed:
            assert session_store.close_all_writers(permanent=True)

        service.error.emit(rid, "本轮失败")
        assert _pump_until(lambda: not panel._delivery_barriers)
        contents = _contents(panel.session)
        assert contents[:2] == ["做件事", "另一窗口的新消息"]
        assert len(contents) == 3 and "本轮失败" in contents[-1]
        assert _contents(_flushed(panel, cfg)) == (contents[:2] if writer_closed else contents)
        assert panel._delivery_save_failed is writer_closed
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_closed_writer_does_not_publish_a_completed_reply(tmp_path):
    from pet.chat import session_store

    provider = _Scripted(answer="没有落盘的回答")
    provider.answer_gate = True
    panel, service, cfg = _real_panel(tmp_path, provider)
    published = []
    extracted = []
    listener = published.append
    service.register_global_finished(listener)
    service.set_broadcast_finished(True)
    service.memory_extract_hook = lambda user, reply, *_: extracted.append((user, reply))
    try:
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        assert session_store.close_all_writers(permanent=True)
        provider.answer_release.set()
        assert _pump_until(lambda: panel._active_request_id is None and not panel._delivery_barriers)
        assert not published and not extracted
        assert panel._delivery_save_failed
        assert _contents(_flushed(panel, cfg)) == ["做件事"]
    finally:
        service.unregister_global_finished(listener)
        _close_real(panel, service)


# ---------------------------------------------------------------- K6A-FIX：返工反例（P1-2/P1-3/P2-1/P2-2 + 文案诚实）


def test_fix_completed_queued_then_stop_still_keeps_the_supplement(tmp_path):
    """P1-2：worker 的 completed 已经 emit、GUI 还没处理时按停止。

    实测现场（Astra）：停止先把队列 cancel 掉，`_on_finished` 里 `take_followup()` 返回空，
    于是直接"完成"——面板内存里待落盘的补充就此丢掉，重读会话即消失。正确行为是：
    旧 A0 落盘后按 `U0,A0,S1` 保留、气泡后移、状态说明补充未生效、**不**自动后续。
    """
    provider = _Scripted(answer="写好了")
    provider.answer_gate = True
    panel, service, cfg = _real_panel(tmp_path, provider)
    try:
        panel.set_input_text("写一段话")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set), "最终回答没开始"

        panel.set_input_text("回答中途才打的字")
        panel.send_message(steer=True)
        app.processEvents()
        assert panel._steering.pending_count == 1

        # 放行 worker，但**不泵 GUI 事件**：completed 信号已经排队，面板还没处理
        provider.answer_release.set()
        deadline = time.monotonic() + 30.0
        while service.has_running_workers() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not service.has_running_workers(), "worker 没有退出"

        panel.stop_message()            # 队列收口（在 completed 被处理之前）
        assert _pump_until(lambda: panel.state_text() != "正在处理…"), panel.state_text()
        _pump_until(lambda: not service.has_running_workers())

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        contents = [message.content for message in session.messages]
        assert contents[0] == "写一段话"
        assert len(contents) == 3, f"补充丢了：{contents}"
        assert contents[2] == "回答中途才打的字", contents
        # B2 改断言（原文）：`assert panel.state_text().startswith("完成")`
        # 理由：这条用例要钉的是"completed 已排队、不是 stopped"，而"完成"两个字
        # 正是 R0 §5.1 M-2 要拆掉的那个无条件措辞——B2 之后这一格按流水事实说
        # 「已保留 · 1 条补充未生效（需要你决定）」，不再以"完成"开头。
        # 判据换成同一条意图的**措辞无关**形式：状态行的配色档不是 stopped。
        assert panel.state_label.property("state") == "", (
            f"这条路径是 completed 已排队（不是 stopped）：{panel.state_text()}")
        assert "保留" in panel.state_text(), panel.state_text()
        assert "未生效" in panel.state_text(), panel.state_text()
        assert [bubble.role for bubble in panel._bubbles][-1] == ROLE_USER, (
            "气泡要跟着落盘顺序挪到回答之后")
        assert panel._busy is False
        assert panel._steering_pending == {}
    finally:
        _close_real(panel, service)


def test_a_rejected_followup_message_does_not_dispatch_the_turn(tmp_path):
    """后续回合的 user 消息自己没落盘：不许派发，也不许把这条补充当成已处理。

    旧实现在 `_persist_steering_entries` 里无条件 `pop` 待发账本 + `settle(persisted)`，
    然后照样 `_dispatch_turn`：用户看到的后续回合挂在一条根本没进会话的问句上，而那条补充
    再也不会被保留/重发。拒绝事实必须并进**旧轮**的写盘屏障。
    """
    panel, service, cfg = _panel(tmp_path)
    original = panel.store.append_messages_with_status
    reject = {"on": False}

    def maybe_reject(session, messages, **options):
        if reject["on"] and any(getattr(m, "role", "") == ROLE_USER for m in messages):
            return session, [], False
        return original(session, messages, **options)

    panel.store.append_messages_with_status = maybe_reject
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到的补充")
        job = panel.current_turn_job()
        late_id = _queue_of(service).pending_ids[0]
        assert panel._steering_pending.get(late_id) is not None
        reject["on"] = True

        service.finished.emit(rid, "好了")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        assert len(service.sent) == 1, "补充没落盘，不许把它派成一个后续回合"
        assert panel._steering_pending.get(late_id) is not None, (
            "拒绝的补充不许被当成已处理（待发账本被 pop）")
        settled = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert settled.status == job_mod.STATUS_FAILED, settled.status
        assert "保存失败" in settled.error, settled.error
        assert "保存失败" in panel.state_text(), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_fix_memory_extraction_gets_the_right_pair_for_each_turn(tmp_path):
    """P1-3：旧 `_finished` 的提炼上下文不能被同步续发的 follow-up 覆盖。

    真实 `ChatService._finished` + 真实面板回调：连续两回合必须得到 `(U0,A0)` 与 `(S1,A1)`。
    """
    provider = _Scripted(answer="第一轮答完")
    provider.answer_gate = True
    provider.answers = ["第一轮答完", "后续答完"]
    panel, service, cfg = _real_panel(tmp_path, provider)
    captured: list = []
    service.memory_extract_hook = (
        lambda user_text, reply_text, _provider, _config: captured.append((user_text, reply_text)))
    try:
        panel.set_input_text("第一件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set), "第一轮没开始"
        panel.set_input_text("迟到的那句话")
        panel.send_message(steer=True)
        app.processEvents()
        assert panel._steering.pending_count == 1

        provider.answer_release.set()               # 第一轮完成 → 面板同步开后续回合
        assert _pump_until(lambda: len(captured) >= 2
                          or panel.state_text() == "完成"), (captured, panel.state_text())
        _pump_until(lambda: not service.has_running_workers())
        _pump_until(lambda: len(captured) >= 2)

        assert _pump_until(lambda: not panel._delivery_barriers)
        assert _contents(_flushed(panel, cfg)) == ["第一件事", "第一轮答完", "迟到的那句话", "后续答完"]
        # 每轮提炼各起一条后台线程并发跑，完成先后不定；钉住两对配对不串回合、不漏不重复。
        assert sorted(captured) == sorted([("第一件事", "第一轮答完"), ("迟到的那句话", "后续答完")]), captured
    finally:
        _close_real(panel, service)


def test_fix_followup_compaction_sees_the_late_messages_while_the_request_has_them_once(
        tmp_path, monkeypatch):
    """P2-1：摘要调度要用**落盘之后**的会话快照，而请求正文里每条只出现一次。"""
    from pet.assistant import turn as turn_mod

    captured: list = []
    real_schedule = turn_mod.schedule_compaction_for

    def spy(config, plan, **kwargs):
        captured.append((plan, kwargs))
        return False

    monkeypatch.setattr(turn_mod, "schedule_compaction_for", spy)

    panel, service, cfg = _panel(tmp_path)
    service.provider = None          # 假 service 没有 provider；摘要已被替身接管
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到一")
        _offer(panel, "迟到二")
        service.finished.emit(rid, "好了")
        app.processEvents()

        assert len(service.sent) == 2, "迟到补充要开一个后续回合"
        follow_messages = json.dumps(service.sent[1][0], ensure_ascii=False)
        assert follow_messages.count("迟到一") == 1
        assert follow_messages.count("迟到二") == 1

        follow_plan = captured[-1][0]
        history = [message.content for message in follow_plan.session.messages]
        assert history[-2:] == ["迟到一", "迟到二"], (
            f"摘要调度拿到的还是落盘前的快照：{history}")
        assert real_schedule is not None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_fix_a_failed_followup_start_keeps_the_supplement_and_says_so(tmp_path, monkeypatch):
    """P2-2：后续装配失败必须如实说，不能被"完成"覆盖。"""
    from pet.assistant import turn as turn_mod

    real_prepare = turn_mod.prepare_turn
    calls = {"n": 0}

    def flaky_prepare(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:                    # 第二次 = 迟到补充的后续回合
            raise RuntimeError("装配炸了")
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(turn_mod, "prepare_turn", flaky_prepare)

    panel, service, cfg = _panel(tmp_path)
    service.provider = None
    try:
        rid = _send(panel, service, "做件事")
        _offer(panel, "迟到的话")
        service.finished.emit(rid, "好了")
        app.processEvents()

        assert len(service.sent) == 1, "装配失败不许发请求"
        assert panel._busy is False, "失败之后 busy 必须结束"
        assert "后续" in panel.state_text() and "没启动" in panel.state_text(), panel.state_text()
        assert panel.state_label.toolTip(), "失败原因不能只在正文里"
        contents = _contents(_flushed(panel, cfg))
        assert contents == ["做件事", "好了", "迟到的话"], contents
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_fix_the_live_status_does_not_claim_the_model_has_already_read_it(tmp_path):
    """文案诚实：收到事件时只能说"已随本轮请求发出"，不能说"模型已经看到"。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        _offer(panel, "补充一句")
        claim_id, items = queue.claim()
        assert queue.commit(claim_id) is True
        service.activity.emit(rid, "steering", items[0].message_id)
        app.processEvents()
        state = panel.state_text()
        assert "发出" in state, state
        assert "看到" not in state and "已插入" not in state, state
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_fix_a_stop_landing_at_the_arbitration_point_sends_no_request(tmp_path, monkeypatch):
    """主线 stop-window 的真实 QThread 版：停止正落在"占用 → 提交"之间。

    做法：让它先走完一轮真实工具（第一轮规划 + 真实 `fs_write`），第二轮准备把补充
    并进规划请求时，把 `SteeringQueue.commit` 卡在锁外的等待点上；GUI 线程此刻按停止
    （`stop_message` → `queue.cancel()` + `service.stop()`）再放行提交——仲裁必须判负，
    于是第二轮 planner 请求一次都不发，补充退回、不进 `sent`。
    """
    from pet.chat.steering import SteeringQueue

    entered = threading.Event()
    release = threading.Event()
    real_commit = SteeringQueue.commit

    def gated_commit(self, claim_id, *, cancelled=False):
        entered.set()
        assert release.wait(30.0), "测试没有放行提交"
        return real_commit(self, claim_id, cancelled=cancelled)

    monkeypatch.setattr(SteeringQueue, "commit", gated_commit)

    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    target = workspace / "note.txt"
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "fs_write",
                         "arguments": json.dumps({"path": str(target), "content": "hi"})}}]},
        {"content": "", "tool_calls": []},
    ], answer="不该出现")
    provider.planner_gate = threading.Event()
    panel, service, cfg = _real_panel(tmp_path, provider, workspace=workspace)
    try:
        panel.set_input_text("写个文件")
        panel.send_message()
        assert _pump_until(provider.planner_entered.is_set), "第一轮规划没开始"

        panel.set_input_text("补充：文件名就叫 note.txt")
        panel.send_message(steer=True)
        app.processEvents()
        assert panel._steering.pending_count == 1

        queue = panel._steering
        provider.planner_gate.set()              # 放行第一轮（它带着真实工具调用）
        assert _pump_until(entered.is_set), "第二轮没有走到提交仲裁点"
        panel.stop_message()                     # 队列收口 + 停模型流
        release.set()
        assert _pump_until(lambda: "停下" in panel.state_text()), panel.state_text()
        _pump_until(lambda: not service.has_running_workers())

        assert len(provider.planner_payloads) == 1, (
            f"停止落在仲裁点，却仍发了 {len(provider.planner_payloads)} 次规划请求")
        assert provider.answer_messages is None, "也不许发最终请求"
        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        contents = [message.content for message in session.messages]
        assert contents[0] == "写个文件"
        assert contents[-1] == "补充：文件名就叫 note.txt", contents
        assert queue.injected() == (), "仲裁判负的补充不许记成已发出"
        assert queue.state_of(contents[-1]) in ("retained", "unknown")
    finally:
        release.set()
        _close_real(panel, service)


# ---------------------------------------------------------------- K6A-FIX 自审：五个新脆弱假设 + 反例

def test_w2_a_lost_event_still_persists_before_the_answer(tmp_path):
    """假设 2：终态结算只依赖**队列状态**，不依赖事件是否送达。

    反例：提交成功但 steering 事件永远不投递给面板（模拟消费端被关闭）——
    面板仍要在 A0 之前把这条落盘，且只落一次。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        queue = _queue_of(service)
        _offer(panel, "事件丢了的那条")
        claim_id, _items = queue.claim()
        assert queue.commit(claim_id) is True
        # 故意不投递 steering 事件
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert _contents(_flushed(panel, cfg)) == ["做件事", "事件丢了的那条", "好了"]
        assert panel._steering_pending == {}
        assert len(service.sent) == 1, "事件丢了也不许因此开第二个回合"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_w5_three_turns_extract_memory_pairs_in_order(tmp_path):
    """假设 5：提炼快照按回合隔离（不只两回合成立）。

    反例：三条消息（U0、迟到的 S1、后续回合里再插的 S2）走完三个回合，
    提炼必须是 (U0,A0)、(S1,A1)、(S2,A2)，一条都不错配。逐轮闸门保证时序确定。
    """
    provider = _Scripted(answer="答 0")
    provider.answers = ["答 0", "答 1", "答 2"]
    provider.answer_gates = [threading.Event(), threading.Event(), threading.Event()]
    panel, service, cfg = _real_panel(tmp_path, provider)
    captured: list = []
    service.memory_extract_hook = (
        lambda user_text, reply_text, _provider, _config: captured.append((user_text, reply_text)))
    try:
        panel.set_input_text("第一件事")
        panel.send_message()
        assert _pump_until(lambda: provider.answer_count == 1), "第一轮没开始"

        panel.set_input_text("迟到的第二件")
        panel.send_message(steer=True)
        app.processEvents()
        assert panel._steering.pending_count == 1
        provider.answer_gates[0].set()          # 第一轮完成 → 后续回合（第二轮）

        assert _pump_until(lambda: provider.answer_count == 2), "后续回合没开始"
        panel.set_input_text("第三件")
        panel.send_message(steer=True)           # 第二轮在途时的补充
        app.processEvents()
        assert panel._steering.pending_count == 1
        provider.answer_gates[1].set()          # 第二轮完成 → 第三个回合

        assert _pump_until(lambda: provider.answer_count == 3), "第三个回合没开始"
        provider.answer_gates[2].set()
        assert _pump_until(lambda: len(captured) >= 3), captured

        assert captured == [
            ("第一件事", "答 0"),
            ("迟到的第二件", "答 1"),
            ("第三件", "答 2"),
        ], captured
        assert provider.answer_count == 3, "三个回合各回答一次"
    finally:
        _close_real(panel, service)


# ---------------------------------------------------------------- A2 回归守卫
def test_a_harness_supplement_never_becomes_the_turns_terminal_target(tmp_path):
    """实测（steer_cancel）：终态打进了插话气泡，`fail()` 当场抛 `_retry_short`。

    插话是用户那一格，但它**不是**这一轮的收口对象。旧引擎那条路一直把补充插在回答
    **之前**（`_active_bubble()` 因此仍指向回答），Harness 那条路把补充追加到末尾，
    于是这条不变量在两条路上各说一套：流式正文、思考、终态全落到用户格上。
    """
    from types import SimpleNamespace

    from pet.assistant.harness_lane import HarnessLane

    panel, service, _ = _panel(tmp_path)
    lane = HarnessLane(panel)
    lane.turn = SimpleNamespace(steer=lambda text: None)
    try:
        rid = _send(panel, service, "做件事")
        assert _roles(panel) == [ROLE_USER, ROLE_ASSISTANT]
        panel.set_input_text("插一句")
        assert lane.offer_steering() is True
        assert _roles(panel) == [ROLE_USER, ROLE_USER, ROLE_ASSISTANT], (
            "补充插在回答之前：屏上顺序与落盘顺序 U0,S1,A0 同一份")
        answer = panel._active_bubble()
        assert answer.role == ROLE_ASSISTANT, "这一轮的收口对象必须仍是回答气泡"
        answer.fail("这一轮没做成")
        app.processEvents()
        assert answer.state() == asst_cards.STATE_FAILED
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a2_a_busy_send_queues_and_a_busy_steer_still_steers(tmp_path):
    """W9-UX §4：忙时按发送 = **排队**（不打断、不派发新回合）；插话仍在，但要显式按。

    这条守两件事，缺一件都是回归：

    1. 忙时按发送**不许**变成"变停止"（那句话就没地方去），也不许立刻派发新回合；
       新契约下它进队列，并被静默丢弃是绝对不行的；
    2. K6A 的插话语义**没有**被队列替代——`Ctrl+Enter`（`send_message(steer=True)`）
       仍然把这句话并进正在跑的这一轮，落盘顺序不变。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        queue = _queue_of(service)
        assert queue.pending_count == 0
        assert len(service.sent) == 1

        panel.set_input_text("顺便看一眼日志")
        panel.send_message()
        app.processEvents()
        assert len(service.sent) == 1, "忙时按发送不许派发新回合"
        assert panel.queue_count() == 1, "这句话应该进回合队列"
        assert queue.pending_count == 0, "默认不再是插话（插话是一种打断）"
        assert panel.input_text() == "", "入队之后输入区清空"
        assert panel.stop_button.isHidden() is False, "停止键仍单独占一格"
        assert panel.send_button.accessibleName() == "发送"
        assert _roles(panel) == [ROLE_USER, ROLE_ASSISTANT], (
            "排队的那一句住在队列条里，不插到回答之前")

        _offer(panel, "顺便再看一眼日志")           # 显式插话
        assert queue.pending_count == 1, "显式插话仍然并进这一轮"
        assert _roles(panel) == [ROLE_USER, ROLE_USER, ROLE_ASSISTANT], (
            "插话仍然是 U0,S1 的顺序，助手气泡只有一个")

        service.stopped.emit(rid)
        app.processEvents()
        assert panel.queue_count() == 1, "停下不丢队列里的消息"
    finally:
        panel.deleteLater()
        _pump_deferred()
