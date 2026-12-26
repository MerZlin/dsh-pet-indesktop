# -*- coding: utf-8 -*-
"""K6B1 崩溃恢复在**面板**上的行为：真实恢复卡 + 继续/重试/放弃。

三条用户可见的纪律（B1 用户结果）：

1. 进程崩溃后重开当前助手会话，能看到「上次回合未完成」的真实恢复卡：完成多少、
   多少结果未知、是否曾停止；
2. 继续 / 重试 / 放弃三者都不自动重放旧写文件或执行动作：放弃零请求零写入，
   重试是新的用户授权回合，继续只注入折叠事实并要求先核对真实产物；
3. 未闭合 tool call 一律"结果未知"；未注入的补充不因为恢复而自动生效。

"崩溃"用**真实写入磁盘的 journal 文件**表达（真 API，不 mock 读取），面板走真实的
"构造时读盘 → 弹卡"路径。真实子进程 `os._exit` 反例在
`tests/test_assistant_turn_journal.py`；本文件末尾两条走真实 `ChatService`（QThread）
+ 真实 `provider.stream`，证明请求次数与"零自动执行"。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import work_record as work_record_mod  # noqa: E402
from pet.chat.agent_tools import ToolOutcome  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _send,
)

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 小工具


def _pump_until(predicate, budget: float = 25.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _user_turn(cfg, text="把笔记整理一下"):
    """一条已经落过盘的助手会话（崩溃前用户那句已经在盘上）。"""
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="")
    store.save(session)
    message = ChatMessage("user", text)
    store.append_messages(session, [message])
    store.flush()
    return store.load(session.session_id, asst_session.character_id()), message


def _crashed_turn(cfg, session, *, unknown=1, done=1, cancel=False,
                  offered=(), injected=(), turn_id=None,
                  workspace_id=""):
    """在磁盘上造一个**真的没收口**的回合（真 journal API，不 mock 读取）。

    默认绑定会话里最后一条用户消息的真实 message id（与产品 turn_id 口径一致）。
    """
    if turn_id is None:
        users = [message for message in session.messages if message.role == "user"]
        turn_id = users[-1].message_id if users else "crashed-turn"
    journal = journal_mod.TurnJournal(
        cfg, session_id=session.session_id, turn_id=turn_id,
        workspace_id=workspace_id)
    journal.note_turn_started()
    journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED)
    for index in range(done):
        journal.note_tool_started(f"call_done_{index}", "fs_read")
        journal.note_tool_result(f"call_done_{index}", "fs_read", True)
    for index in range(unknown):
        journal.note_tool_started(f"call_open_{index}", "fs_write")
    for message_id in offered:
        journal.note_steering(journal_mod.STEERING_OFFERED, message_id)
    for message_id in injected:
        journal.note_steering(journal_mod.STEERING_OFFERED, message_id)
        journal.note_steering(journal_mod.STEERING_INJECTED, message_id)
    if cancel:
        journal.note_cancel(source="user")
    return journal


def _fake_panel_after_crash(tmp_path, **kwargs):
    """先造崩溃现场，再开面板——构造时的 `_load_session` 就是真实"重开"路径。"""
    cfg = Config(base=tmp_path)
    session, message = _user_turn(cfg)
    journal = _crashed_turn(cfg, session, **kwargs)
    panel, service, _cfg = _panel(tmp_path)
    service.provider = None      # 假 service 没有 provider；摘要调度被旁路接管
    return panel, service, cfg, journal, message


def _card_text(panel) -> str:
    card = panel.recovery_card
    assert card is not None, "崩溃之后重开必须看到恢复卡"
    return card.text()


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：QThread / provider 编排 / 工具注册表 / 面板接线全是生产代码。"""

    def __init__(self, rounds=(), answer="完成"):
        self.rounds = list(rounds)
        self.answer = answer
        self.planner_payloads: list = []
        self.answer_messages = None
        self.answer_count = 0

    def _complete_json(self, payload, config, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.planner_payloads.append(json.loads(json.dumps(payload["messages"])))
        if not self.rounds:
            return {"content": "", "tool_calls": []}
        return self.rounds.pop(0)

    def _stream_answer(self, messages, config, cancel_event, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = json.loads(json.dumps(messages))
        self.answer_count += 1
        yield self.answer
        return True

    def _open(self, payload, config, accept, on_submit=None):   # pragma: no cover
        raise AssertionError("这一族测试不许真的发请求")


def _real_panel_after_crash(tmp_path, provider, *, workspace=None, **kwargs):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    if workspace is not None:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(workspace))
        cfg.set("chat_agent_fs_roots", str(workspace))
    session, message = _user_turn(cfg)
    journal = _crashed_turn(cfg, session, workspace_id=_workspace_id(cfg), **kwargs)
    service = ChatService(provider=provider)
    panel = asst_panel.AssistantPanel(cfg, service=service)
    return panel, service, cfg, journal, message


def _workspace_id(cfg):
    from pet.chat.agent_tools import build_agent_runtime
    from pet.assistant import session as session_view

    runtime = build_agent_runtime(
        cfg, session_view.character_id(), turn="t", session="s")
    return work_record_mod.workspace_id_for_runtime(runtime) if runtime else ""


def _close_real(panel, service):
    panel.close()
    service.shutdown()
    _pump_deferred()


# ---------------------------------------------------------------- 1. 卡片内容真实


def test_reopening_a_crashed_session_shows_a_card_with_the_real_counts(tmp_path):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(
        tmp_path, done=2, unknown=1, cancel=True)
    try:
        text = _card_text(panel)
        assert "上次" in text and "没做完" in text
        assert "2" in text and "已完成" in text
        assert "未知" in text
        assert "停止" in text, "用户当时按下过停止，就要如实说"
        assert service.sent == [], "启动恢复本身不许发任何模型请求"
        assert not panel.recovery_card.isHidden(), "卡片是可见的（不是建了又藏起来）"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_completed_turn_shows_no_recovery_card(tmp_path):
    cfg = Config(base=tmp_path)
    session, _message = _user_turn(cfg)
    journal = _crashed_turn(cfg, session, unknown=0, done=1)
    assert journal.close(journal_mod.OUTCOME_COMPLETED)[0] == journal_mod.OUTCOME_COMPLETED
    assert journal.confirm_delivery(
        journal_mod.OUTCOME_COMPLETED, reply_message_id="reply-1")[0] == (
            journal_mod.OUTCOME_COMPLETED)

    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_turn_that_never_closed_but_had_no_tools_still_shows_the_card(tmp_path):
    panel, _service, cfg, _journal, _message = _fake_panel_after_crash(
        tmp_path, unknown=0, done=0)
    try:
        text = _card_text(panel)
        assert "没有工具动作" in text, "无工具回合也要有 start/terminal 的事实话术"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_recovery_reads_only_its_own_character_and_instance(tmp_path):
    cfg = Config(base=tmp_path)
    session, _message = _user_turn(cfg)
    # 别的角色 / 别的实例的 journal 都不许弹在本窗
    other = journal_mod.TurnJournal(cfg, session_id=session.session_id,
                                    turn_id="cat-turn", character_id="cat")
    other.note_turn_started()
    elsewhere = Config(base=tmp_path, instance_id="slot-7")
    stray = journal_mod.TurnJournal(elsewhere, session_id=session.session_id,
                                    turn_id="slot-turn")
    stray.note_turn_started()

    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is None
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 2. 放弃：零请求零写入


def test_abandon_sends_no_request_and_writes_no_workspace_file(tmp_path):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(tmp_path, unknown=1)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    note = workspace / "note.txt"
    note.write_text("before", encoding="utf-8")
    try:
        assert panel.abandon_recovery() is True
        app.processEvents()
        assert service.sent == [], "放弃只标终态，不发模型请求"
        assert panel.recovery_card is None, "处理完就不许再挂着"
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.terminal == journal_mod.OUTCOME_ABANDONED
        assert folded.recovery_action == journal_mod.ACTION_ABANDON
        assert note.read_text(encoding="utf-8") == "before"
        assert journal_mod.load_open_turns(cfg, journal.session_id) == []
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_abandon_is_idempotent_and_does_not_come_back_after_reopen(tmp_path):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(tmp_path)
    try:
        assert panel.abandon_recovery() is True
        assert panel.abandon_recovery() is False, "重复点击什么都不做"
        assert panel.recovery_card is None
    finally:
        panel.deleteLater()
        _pump_deferred()

    again, service2, _cfg = _panel(tmp_path)
    try:
        assert again.recovery_card is None, "放弃过的不许再弹"
        assert service2.sent == []
        assert journal_mod.load_turn(cfg, journal.session_id, journal.turn_id).terminal == (
            journal_mod.OUTCOME_ABANDONED)
    finally:
        again.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 3. 重试：一个新的授权回合


def test_retry_starts_exactly_one_new_turn_from_the_original_input(tmp_path):
    panel, service, cfg, journal, message = _fake_panel_after_crash(tmp_path)
    try:
        assert service.sent == []
        assert panel.retry_recovery() is True
        app.processEvents()
        assert len(service.sent) == 1, "重试是一个新的用户授权回合：恰好一次请求"
        messages = service.sent[0][0]
        user_texts = [item["content"] for item in messages if item["role"] == "user"]
        assert user_texts[-1] == message.content, "重试取原始用户输入，不编新的"
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.terminal == journal_mod.OUTCOME_ABANDONED, (
            "旧回合保持 abandoned 历史，不许被改写成成功")
        assert folded.recovery_action == journal_mod.ACTION_RETRY
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_double_clicking_retry_starts_only_one_turn(tmp_path):
    panel, service, _cfg, _journal, _message = _fake_panel_after_crash(tmp_path)
    try:
        assert panel.retry_recovery() is True
        assert panel.retry_recovery() is False
        app.processEvents()
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 4. 继续：注入折叠事实、不重放


def test_continue_injects_the_unknown_calls_and_asks_to_verify_first(tmp_path):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(
        tmp_path, done=1, unknown=1)
    try:
        assert panel.continue_recovery() is True
        app.processEvents()
        assert len(service.sent) == 1, "继续是用户点击后的**一个**新回合"
        system_text = "\n".join(
            str(item["content"]) for item in service.sent[0][0]
            if item["role"] == "system")
        assert "call_open_0" in system_text, "未知调用清单要进请求"
        assert "核对" in system_text and "重放" in system_text
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.recovery_action == journal_mod.ACTION_CONTINUE
        assert folded.terminal == "", "继续不改写旧回合（它确实没做完）"
        still_open = [item.turn_id for item in
                      journal_mod.load_open_turns(cfg, journal.session_id)]
        assert journal.turn_id not in still_open, "处理过的旧回合不许再弹卡"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_double_clicking_continue_starts_only_one_turn(tmp_path):
    panel, service, _cfg, _journal, _message = _fake_panel_after_crash(tmp_path)
    try:
        assert panel.continue_recovery() is True
        assert panel.continue_recovery() is False
        app.processEvents()
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_continue_carries_the_old_work_record_and_the_open_todo(tmp_path):
    """继续要把旧回合的真实底稿（work_record）与未完成账本（todo）一起交给模型。

    这两段是 K1/K3 的既有注入；这里证明它们在**恢复回合**里真的进去了，
    而不是"我以为 prepare_turn 会带上"。
    """
    from pet.assistant import plan as plan_mod
    from pet.assistant import session as session_view
    from pet.chat.agent_tools import build_agent_runtime

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "note.txt").write_text("x", encoding="utf-8")

    cfg = Config(base=tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    assert cfg.save(), "测试要先落盘：面板会新建一个 Config，未保存的设置它读不到"
    session, _message = _user_turn(cfg)
    runtime = build_agent_runtime(cfg, session_view.character_id(), turn="t", session="s")
    journal = _crashed_turn(
        cfg, session, unknown=1,
        workspace_id=work_record_mod.workspace_id_for_runtime(runtime))
    coordinator = getattr(runtime, "exec_coordinator", None)
    recorder = work_record_mod.WorkRecorder(
        cfg, session_id=session.session_id, turn_id=journal.turn_id,
        write_root=runtime.write_root, fs_roots=runtime.fs_roots,
        exec_root=getattr(coordinator, "workspace_root", None))
    recorder.note_tool_call("fs_write", {"path": "note.txt"},
                            ToolOutcome("已写入：note.txt"))
    plan_mod.write_items(cfg, session.session_id, [
        {"text": "把 note.txt 的第二段补上", "status": plan_mod.STATUS_PENDING}])

    panel, service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is not None
        assert panel.continue_recovery() is True
        app.processEvents()
        system_text = "\n".join(
            str(item["content"]) for item in service.sent[0][0]
            if item["role"] == "system")
        assert work_record_mod.WORK_RECORD_HEAD in system_text, "旧回合的工作底稿要进来"
        assert "note.txt" in system_text
        assert plan_mod.PLAN_HEAD in system_text, "未完成账本要进来"
        assert "第二段" in system_text
        assert "call_open_0" in system_text
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failed_continue_puts_the_card_back(tmp_path, monkeypatch):
    """装配失败 = 这次"继续"没发生：卡要还回去，旧回合也不许被标成处理过。"""
    from pet.assistant import turn as turn_mod

    def boom(*_args, **_kwargs):
        raise RuntimeError("装配炸了")

    panel, service, cfg, journal, _message = _fake_panel_after_crash(tmp_path)
    monkeypatch.setattr(turn_mod, "prepare_turn", boom)
    try:
        assert panel.continue_recovery() is False
        app.processEvents()
        assert panel.recovery_card is not None, "失败之后卡必须还在"
        assert service.sent == [], "装配失败不许发请求"
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.recovery_action == "", "没发生的事不许记成已处理"
        assert journal.turn_id in [item.turn_id for item in
                                  journal_mod.load_open_turns(cfg, journal.session_id)]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_continue_is_refused_while_a_turn_is_running(tmp_path):
    panel, service, _cfg, _journal, _message = _fake_panel_after_crash(tmp_path)
    try:
        rid = _send(panel, service, "另一件事")
        assert panel.continue_recovery() is False, "忙的时候不许再开一个回合"
        assert len(service.sent) == 1
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 5. steering 不自动生效

def test_uninjected_supplements_are_reported_but_never_reapplied(tmp_path):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(
        tmp_path, offered=("s-never",), injected=())
    try:
        text = _card_text(panel)
        assert "补充" in text and "没有生效" in text
        assert panel.continue_recovery() is True
        app.processEvents()
        request_text = "\n".join(str(item["content"]) for item in service.sent[0][0])
        assert "没有生效" in request_text, "恢复上下文要说明有一条补充没生效"
        session = asst_session.store(cfg).load(
            journal.session_id, asst_session.character_id())
        user_texts = [msg.content for msg in session.messages if msg.role == "user"]
        assert user_texts == ["把笔记整理一下", "（继续上一轮：先核对真实产物，不重放旧动作）"], (
            f"未注入的补充没有正文留存：不许被恢复自动补发——{user_texts}")
        assert "s-never" not in json.dumps(service.sent[0][0], ensure_ascii=False)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_injected_supplement_is_a_kept_fact_after_recovery(tmp_path):
    panel, _service, _cfg, journal, _message = _fake_panel_after_crash(
        tmp_path, offered=("s-sent",), injected=("s-sent",))
    try:
        text = _card_text(panel)
        assert "没有生效" not in text, "已注入的那条是事实，不许说它没生效"
        folded = journal_mod.load_turn(_cfg, journal.session_id, journal.turn_id)
        assert folded.steering_injected == ("s-sent",)
        assert folded.steering_pending == ()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_offered_supplement_is_recorded_in_the_journal_while_busy(tmp_path):
    """offer 是事实：即使最终没注入，也要能在恢复侧说清"有一条补充没生效"。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        panel.set_input_text("补充一句")
        panel.send_message(steer=True)      # 忙时插话（W9-UX §4：显式入口）
        app.processEvents()
        journal = panel._journal
        assert journal is not None
        offered = [event for event in journal.events()
                   if event["kind"] == journal_mod.EVENT_STEERING]
        assert [event["phase"] for event in offered] == [journal_mod.STEERING_OFFERED]
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_stop_records_the_cancel_fact(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        panel.stop_message()
        app.processEvents()
        journal = panel._journal
        assert journal is not None
        kinds = [event["kind"] for event in journal.events()]
        assert journal_mod.EVENT_CANCEL_REQUESTED in kinds
        assert journal_mod.EVENT_TURN_STARTED not in kinds, (
            "面板不在 GUI 线程上写 turn_started（首笔由生成线程在首个请求前落）")
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_turn_started_lands_before_the_first_provider_request(tmp_path):
    """首笔 `turn_started` 由**生成线程**在首个请求前落（不在 GUI 线程上摊磁盘成本）。"""
    provider = _Scripted(answer="答完")
    panel, service, cfg, _journal, _message = _real_panel_after_crash(tmp_path, provider)
    try:
        assert panel.abandon_recovery() is True     # 先把恢复卡处理掉
        panel.set_input_text("来一轮")
        panel.send_message()
        assert _pump_until(lambda: provider.answer_count == 1)
        assert _pump_until(lambda: not service.has_running_workers())
        _pump_until(lambda: panel.state_text().startswith("完成"), 10.0)
        assert _pump_until(lambda: not panel._delivery_barriers, 10.0), (
            "读 terminal 前必须等真实写盘与 delivery 屏障完成")
        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        turn_id = [msg.message_id for msg in session.messages
                   if msg.role == "user"][-1]
        folded = journal_mod.load_turn(cfg, session.session_id, turn_id)
        assert folded is not None, "这一轮必须有流水"
        assert folded.events[0]["kind"] == journal_mod.EVENT_TURN_STARTED
        assert folded.events[0]["source"] == "provider"
        assert folded.terminal == journal_mod.OUTCOME_COMPLETED
    finally:
        _close_real(panel, service)


@pytest.mark.parametrize("action,expected_requests", [
    ("abandon", 0), ("retry", 1), ("continue", 1),
])
def test_recovery_actions_leave_the_audit_file_and_workspace_untouched(
        tmp_path, action, expected_requests):
    """继续/重试/放弃都要核对四件事：provider 次数、工作区字节、审计字节、零自动执行。

    审计是执行细节的真源（`chat-agent-audit.jsonl`）；恢复动作本身不许往里写行——
    它们没有执行任何工具。
    """
    from pet.chat.agent_tools import AUDIT_FILE_NAME

    workspace = tmp_path / "ws"
    workspace.mkdir()
    note = workspace / "note.txt"
    note.write_text("before", encoding="utf-8")

    cfg = Config(base=tmp_path)
    session, _message = _user_turn(cfg)
    _crashed_turn(cfg, session, unknown=1)
    panel, service, _cfg = _panel(tmp_path)
    service.provider = None
    audit = Path(cfg.dir) / AUDIT_FILE_NAME
    try:
        audit_before = audit.stat().st_size if audit.is_file() else 0
        called = getattr(panel, f"{action}_recovery")()
        app.processEvents()
        assert called is True
        assert len(service.sent) == expected_requests, (
            f"{action} 的请求次数不对：{len(service.sent)}")
        assert note.read_text(encoding="utf-8") == "before"
        audit_after = audit.stat().st_size if audit.is_file() else 0
        assert audit_after == audit_before, f"恢复动作不该写审计行：{audit_before}→{audit_after}"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 7. 恢复提交失败 / 严格原话

def test_retry_is_disabled_when_the_bound_user_message_is_gone(tmp_path):
    cfg = Config(base=tmp_path)
    session, message = _user_turn(cfg)
    journal = _crashed_turn(cfg, session, unknown=1, turn_id="missing-user-message")
    panel, service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is not None
        assert panel.recovery_card.retry_button.isEnabled() is False
        assert panel.retry_recovery() is False
        assert service.sent == [], "找不到原话时不许拿另一句话重试"
        assert panel.recovery_card is not None, "失败不丢卡"
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.recovery_action == "", "没派发就不许消费旧卡"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_retry_uses_the_bound_older_turn_not_the_latest_user_message(tmp_path):
    cfg = Config(base=tmp_path)
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="")
    store.save(session)
    first = ChatMessage("user", "第一件事")
    store.append_messages(session, [first])
    store.flush()
    second = ChatMessage("user", "第二件事")
    store.append_messages(session, [second])
    store.flush()
    session = store.load(session.session_id, asst_session.character_id())
    journal = _crashed_turn(cfg, session, unknown=1, turn_id=first.message_id)

    panel, service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is not None
        assert panel.retry_recovery() is True
        app.processEvents()
        messages = service.sent[0][0]
        user_texts = [item["content"] for item in messages if item["role"] == "user"]
        assert user_texts[-1] == "第一件事", "必须按绑定 ID 取原文，不许退回最新一条"
        assert "第二件事" not in [str(item.get("content")) for item in messages[-1:]]
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.recovery_action == journal_mod.ACTION_RETRY
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failed_dispatch_keeps_the_card_and_does_not_consume_it(tmp_path, monkeypatch):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(tmp_path)
    service.provider = None
    try:
        def boom(*_args, **_kwargs):
            raise RuntimeError("send failed")

        monkeypatch.setattr(service, "send", boom)
        assert panel.continue_recovery() is False
        app.processEvents()
        assert service.sent == []
        assert panel.recovery_card is not None, "派发失败必须把卡放回"
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.recovery_action == "", "派发失败不许消费旧卡"
        assert folded.recovery_prepared == journal_mod.ACTION_CONTINUE
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_retry_returns_false_when_dispatch_failed(tmp_path, monkeypatch):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(tmp_path)
    try:
        def boom(*_args, **_kwargs):
            raise RuntimeError("send failed")

        monkeypatch.setattr(service, "send", boom)
        assert panel.retry_recovery() is False, "没有实际派发必须返回 False"
        assert panel.recovery_card is not None
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.recovery_action == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_abandon_write_failure_keeps_the_card_and_does_not_claim_success(
        tmp_path, monkeypatch):
    panel, service, cfg, journal, _message = _fake_panel_after_crash(tmp_path)
    try:
        monkeypatch.setattr(
            journal_mod.TurnJournal, "begin_recovery",
            lambda *_args, **_kwargs: False)
        assert panel.abandon_recovery() is False
        assert panel.recovery_card is not None
        app.processEvents()
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.terminal == ""
        assert folded.recovery_action == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 8. 补充持久保存 / 取回

def test_offer_persists_supplement_before_clearing_the_input(tmp_path, monkeypatch):
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        panel.set_input_text("这句补充要保住")
        original_offer = journal_mod.SupplementStore.offer
        monkeypatch.setattr(
            journal_mod.SupplementStore, "offer",
            lambda *_args, **_kwargs: journal_mod.SupplementOffer(
                False, code="supplement_write_failed",
                reason="补充没能安全保存，这句话留在输入区"))
        panel.send_message(steer=True)      # 忙时插话（W9-UX §4：显式入口）
        app.processEvents()
        assert panel.input_text() == "这句补充要保住", "保存失败时输入必须原样保留"
        assert service.sent, "原回合仍在跑"
        assert panel.steering_pending() == 0
        assert "没能安全保存" in panel.attachment_notice_text()

        monkeypatch.setattr(journal_mod.SupplementStore, "offer", original_offer)
        panel.set_input_text("这句补充要保住")
        panel.send_message(steer=True)
        app.processEvents()
        assert panel.input_text() == "", "保存成功之后才允许清空"
        store = panel._journal.supplements
        saved = store.items(panel._steering_turn_id)
        assert [item["display_text"] for item in saved] == ["这句补充要保住"]
        assert saved[0]["state"] == "pending"
        service.stopped.emit(rid)
        app.processEvents()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_retrieving_saved_supplements_does_not_send_a_request(tmp_path):
    cfg = Config(base=tmp_path)
    session, message = _user_turn(cfg)
    journal = _crashed_turn(cfg, session, unknown=1)
    store = journal_mod.SupplementStore(cfg, session.session_id)
    offered = store.offer(
        display_text="崩溃前打的那句话", request_text="崩溃前打的那句话",
        message_id="supp-1", turn_id=journal.turn_id)
    assert offered.accepted
    assert store.commit("supp-1")

    panel, service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is not None
        assert panel.recovery_card.retrieve_button is not None
        assert panel.retrieve_recovery_supplements() == 1
        assert panel.input_text() == "崩溃前打的那句话"
        assert service.sent == [], "取回只放回输入区，不自动发送"
        assert panel.recovery_card is not None, "取回不消费恢复卡"
        assert store.items(journal.turn_id)[0]["state"] == "committed", (
            "取回不结算保存；用户真正发送/处理后才是 settled")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_supplement_store_isolation_and_attachments(tmp_path):
    cfg = Config(base=tmp_path)
    attachment = tmp_path / "note.txt"
    attachment.write_text("附件正文", encoding="utf-8")
    store = journal_mod.SupplementStore(cfg, "sess-attach")
    result = store.offer(
        display_text="看附件", request_text="看附件\n附件：note.txt",
        message_id="supp-attach", turn_id="turn-attach",
        attachments=[attachment])
    assert result.accepted
    item = store.items("turn-attach")[0]
    assert item["display_text"] == "看附件"
    assert item["attachments"][0]["path"] == str(attachment)
    other = journal_mod.SupplementStore(
        Config(base=tmp_path, instance_id="slot-5"), "sess-attach")
    assert other.items() == ()


# ---------------------------------------------------------------- 9. 交付未确认 / 损坏

def test_generation_done_without_delivery_shows_delivery_unconfirmed(tmp_path):
    cfg = Config(base=tmp_path)
    session, message = _user_turn(cfg)
    journal = _crashed_turn(cfg, session, unknown=0, done=0)
    assert journal.close(journal_mod.OUTCOME_COMPLETED)[0] == journal_mod.OUTCOME_COMPLETED

    panel, service, _cfg = _panel(tmp_path)
    try:
        text = _card_text(panel)
        assert "交付未确认" in text
        assert service.sent == []
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded.generation_terminal == journal_mod.OUTCOME_COMPLETED
        assert folded.delivery_committed is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_corrupt_journal_shows_unknown_and_abandon_preserves_the_evidence(tmp_path):
    cfg = Config(base=tmp_path)
    session, message = _user_turn(cfg, "手改坏之前的原话")
    path = journal_mod.journal_path(cfg, session.session_id, message.message_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = '{"version": 2, "events": ['
    path.write_text(body, encoding="utf-8")

    panel, service, _cfg = _panel(tmp_path)
    try:
        assert panel.recovery_card is not None
        text = _card_text(panel)
        assert "不可读" in text or "未知" in text
        assert panel.recovery_card.continue_button.isEnabled() is False
        assert panel.recovery_card.retry_button.isEnabled() is True
        assert panel.abandon_recovery() is True
        assert path.read_text(encoding="utf-8") == body, "放弃也不许覆盖原证据"
        assert panel.recovery_card is None
        folded = journal_mod.load_turn(cfg, session.session_id, message.message_id)
        assert folded.recovery_action == journal_mod.ACTION_ABANDON
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_dispatch_intent_is_written_before_the_worker_starts(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    seen = {}

    original = service.send

    def checked_send(messages, config, request_id=None):
        journal = panel._journal
        intent = journal_mod.dispatch_path(
            _cfg, journal.session_id, journal.turn_id)
        seen["intent_exists"] = intent.is_file()
        return original(messages, config, request_id=request_id)

    service.send = checked_send
    try:
        panel.set_input_text("先记意图再启动")
        panel.send_message()
        app.processEvents()
        assert seen.get("intent_exists") is True, "service.send 之前必须已有 dispatch intent"
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()



# ---------------------------------------------------------------- 10. 真实 QThread + 真实 provider


def test_workspace_identity_matches_the_turn_side(tmp_path):
    """恢复卡算的"当前工作区身份"必须与 `prepare_turn` 那边**逐位相同**。

    两边口径一旦分叉，"工作区变过"就会误报或漏报；这里把两条路径钉在一起。
    """
    from pet.assistant import session as session_view
    from pet.assistant import turn as turn_mod
    from pet.chat.agent_tools import build_agent_runtime

    workspace = tmp_path / "ws"
    workspace.mkdir()
    for write_enabled in (False, True):
        cfg = Config(base=tmp_path / f"cfg{int(write_enabled)}")
        cfg.set("chat_agent_write_enabled", write_enabled)
        cfg.set("chat_agent_write_root", str(workspace))
        cfg.set("chat_agent_fs_roots", str(workspace))
        assert cfg.save()
        runtime = build_agent_runtime(
            cfg, session_view.character_id(), turn="t", session="s")
        assert turn_mod.workspace_id_now(cfg) == (
            work_record_mod.workspace_id_for_runtime(runtime)), write_enabled


def test_real_provider_continue_makes_one_planner_one_answer_and_runs_no_tool(
        tmp_path, monkeypatch):
    from pet.chat import agent_tools as agent_tools_mod
    from pet.chat.agent_tools import ToolRegistry, ToolSpec

    ran: list = []

    def handler(_args):
        ran.append("probe")
        return ToolOutcome("探针完成")

    registry = ToolRegistry([ToolSpec(
        "probe", "测试用探针", {"type": "object", "properties": {}},
        handler, timeout_s=30.0, idempotent=True)])
    monkeypatch.setattr(agent_tools_mod, "build_registry", lambda config: registry)

    provider = _Scripted(answer="核对完了，继续做")
    panel, service, cfg, journal, _message = _real_panel_after_crash(
        tmp_path, provider, unknown=1)
    try:
        assert panel.recovery_card is not None
        assert panel.continue_recovery() is True
        assert _pump_until(lambda: provider.answer_count == 1), "继续没有发出最终请求"
        assert _pump_until(lambda: not service.has_running_workers())
        _pump_until(lambda: panel.state_text().startswith("完成"), 10.0)
        assert _pump_until(lambda: not panel._delivery_barriers, 10.0), (
            "新回合 terminal 必须等写盘与 delivery 确认，而不是只看界面文案")

        assert len(provider.planner_payloads) == 1, "继续 = 一个新回合，只有一次规划"
        assert provider.answer_count == 1
        assert ran == [], "继续不得自己执行任何工具（旧写动作一次都不重放）"
        planner_text = json.dumps(provider.planner_payloads[0], ensure_ascii=False)
        assert "call_open_0" in planner_text, "未知调用清单要进真实规划请求"
        # 新回合自己的 journal 是干净的一条：模型没要求工具，旧写动作一次都没重放
        fresh_turns = [
            path.stem for path in
            journal_mod.journal_dir(cfg, journal.session_id).glob("*.json")
            if path.stem != journal.turn_id and not path.name.startswith(".")]
        assert fresh_turns, "继续是用户点击后的新回合，必须有它自己的 journal"
        for turn_id in fresh_turns:
            fresh = journal_mod.load_turn(cfg, journal.session_id, turn_id)
            assert [event for event in fresh.events
                    if event["kind"] == journal_mod.EVENT_TOOL_CALL] == []
            assert fresh.terminal == journal_mod.OUTCOME_COMPLETED
        # 旧回合只被标成"继续处理过"，仍保持未完成的历史
        old = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert old.terminal == ""
        assert old.recovery_action == journal_mod.ACTION_CONTINUE
    finally:
        _close_real(panel, service)


def test_real_provider_retry_sends_the_original_text_once(tmp_path):
    provider = _Scripted(answer="重试答完")
    panel, service, _cfg, journal, message = _real_panel_after_crash(tmp_path, provider)
    try:
        assert panel.retry_recovery() is True
        assert _pump_until(lambda: provider.answer_count == 1), "重试没有发出请求"
        assert _pump_until(lambda: not service.has_running_workers())
        _pump_until(lambda: panel.state_text().startswith("完成"), 10.0)
        assert len(provider.planner_payloads) == 1
        planner_text = json.dumps(provider.planner_payloads[0], ensure_ascii=False)
        assert message.content in planner_text
        assert "call_open_0" not in planner_text, (
            "重试是新的用户授权回合，不注入旧回合的恢复块")
        assert provider.answer_count == 1
    finally:
        _close_real(panel, service)
