# -*- coding: utf-8 -*-
"""K6B1 持久 Turn Journal：事实落盘、单一 fold、崩溃恢复。

这一族盯的是**事实**而不是"字段存在"：

- journal 是有界、版本化、原子替换的单回合文件；未闭合回合不被保留策略删掉；
- 事件只带 id / 闭集状态 / 原因码 / 计数，不复制用户或工具正文；
- 正常终态与重启恢复用**同一个** `fold_events` 推导：completed 有 open call 时
  必须拒绝假完成，恢复侧不另写一套猜测；
- 未闭合的 tool_call 一律"结果未知"（不猜成功/失败）；
- 写失败可观测但不阻断普通对话，且不宣称可恢复；
- 真实子进程 `os._exit` 制造的崩溃（不是 monkeypatch 一个 crashed=True）。

provider 侧的用例走**真实的** `OpenAICompatibleProvider.stream`（只替换网络两处：
`_complete_json` 与 `_stream_answer`），真实 `prepare_turn` 与真实工具注册表。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pet.assistant import turn as turn_mod
from pet.assistant import turn_journal as journal_mod
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec
from pet.chat.providers import OpenAICompatibleProvider
from pet.config import Config

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSISTANT = "assistant"


# ---------------------------------------------------------------- 测试替身：只替换网络


class _Scripted(OpenAICompatibleProvider):
    def __init__(self, rounds=(), answer="完成", fail_on_answer=None):
        self.rounds = list(rounds)
        self.answer = answer
        self.fail_on_answer = fail_on_answer
        self.planner_payloads: list = []
        self.answer_messages = None
        self.tool_runs = 0
        self.on_answer = None

    def _complete_json(self, payload, config, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.planner_payloads.append(payload["messages"])
        if not self.rounds:
            return {"content": "", "tool_calls": []}
        return self.rounds.pop(0)

    def _stream_answer(self, messages, config, cancel_event, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = messages
        if self.on_answer is not None:
            self.on_answer()
        if self.fail_on_answer is not None:
            raise self.fail_on_answer
        yield self.answer
        return True

    def _open(self, payload, config, accept, on_submit=None):   # pragma: no cover
        raise AssertionError("这一族测试不许真的发请求")


def _drain(generator):
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return events, stop.value


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def _probe_registry(counter=None):
    def handler(_args):
        if counter is not None:
            counter.append(1)
        return ToolOutcome("探针完成")

    return ToolRegistry([ToolSpec(
        "probe", "测试用探针", {"type": "object", "properties": {}},
        handler, timeout_s=30.0, idempotent=True)])


def _use_probe_registry(monkeypatch, counter=None):
    registry = _probe_registry(counter)
    from pet.chat import agent_tools as agent_tools_mod

    monkeypatch.setattr(agent_tools_mod, "build_registry", lambda config: registry)
    return registry


def _plan(tmp_path, *, text="做件事", instance_id=""):
    cfg = Config(base=tmp_path, instance_id=instance_id)
    plan = turn_mod.prepare_turn(cfg, user_text=text)
    return cfg, plan


def _journal_file(cfg, session_id, turn_id):
    path = journal_mod.journal_path(cfg, session_id, turn_id)
    assert path is not None
    return path


def _deliver(journal, outcome=journal_mod.OUTCOME_COMPLETED, message_id="reply-1"):
    """测试里模拟 GUI：生成终态之后，回复持久成功才确认交付。"""
    return journal.confirm_delivery(outcome, reply_message_id=message_id)


def _raw(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 1. 无工具回合也有 start/terminal


def test_a_turn_without_tools_still_records_start_and_terminal(tmp_path, monkeypatch):
    _use_probe_registry(monkeypatch)
    cfg, plan = _plan(tmp_path)
    journal = plan.journal
    assert journal is not None and journal.enabled
    assert plan.provider_config.turn_journal is journal

    provider = _Scripted(rounds=[], answer="只回答，不调工具")
    _drain(provider.stream(plan.messages, plan.provider_config, _event()))
    _deliver(journal)

    events = journal.events()
    kinds = [event["kind"] for event in events]
    assert kinds[0] == journal_mod.EVENT_TURN_STARTED
    assert journal_mod.EVENT_GENERATION_TERMINAL in kinds
    assert journal_mod.EVENT_DELIVERY_COMMITTED in kinds
    folded = journal.fold()
    assert folded.started is True
    assert folded.terminal == journal_mod.OUTCOME_COMPLETED
    assert folded.open_calls == ()
    assert folded.tool_calls == ()
    # 空记录不再等于"没有 turn"：文件真的在磁盘上，且能被恢复侧读到
    path = _journal_file(cfg, plan.session.session_id, plan.user_message.message_id)
    assert path.is_file()
    assert journal_mod.load_turn(
        cfg, plan.session.session_id, plan.user_message.message_id).terminal == (
            journal_mod.OUTCOME_COMPLETED)


def _event():
    import threading

    return threading.Event()


# ---------------------------------------------------------------- 2. 工具回合：completed 不许留 open call


def test_a_completed_tool_turn_has_no_open_call_and_counts_the_real_result(
        tmp_path, monkeypatch):
    counter: list = []
    _use_probe_registry(monkeypatch, counter)
    cfg, plan = _plan(tmp_path)
    journal = plan.journal

    provider = _Scripted(
        rounds=[{"content": "", "tool_calls": [_tool_call("call_1", "probe", {})]}],
        answer="做完了")
    _drain(provider.stream(plan.messages, plan.provider_config, _event()))
    _deliver(journal)

    folded = journal.fold()
    assert folded.terminal == journal_mod.OUTCOME_COMPLETED
    assert folded.open_calls == (), "正常 completed 不得遗留 open call"
    assert counter == [1]
    assert folded.completed_tools == 1
    assert folded.failed_tools == 0
    assert [call["invocation_id"] for call in folded.tool_calls] == ["r0c0"]
    # provider 的 call id 作为外部信息保留（配对用本地唯一 invocation id）
    assert folded.tool_calls[0]["provider_call_id"] == "call_1"


# ---------------------------------------------------------------- 3. 停止：cancel 由停止入口记录


def test_a_stopped_turn_records_the_cancel_and_settles_stopped(tmp_path, monkeypatch):
    _use_probe_registry(monkeypatch)
    cfg, plan = _plan(tmp_path)
    journal = plan.journal
    cancel = _event()

    provider = _Scripted(rounds=[], answer="半截")
    generator = provider.stream(plan.messages, plan.provider_config, cancel)
    next(generator)          # planner 阶段先跑起来
    journal.note_cancel(source="user")   # 停止入口（面板 stop_message）记的那一笔
    cancel.set()
    try:
        _drain(generator)
    except StopIteration:
        pass
    _deliver(journal, journal_mod.OUTCOME_STOPPED)

    folded = journal.fold()
    assert folded.cancel_requested is True
    assert folded.stopped_by_user is True
    assert folded.terminal == journal_mod.OUTCOME_STOPPED


# ---------------------------------------------------------------- 4. steering 事实


def test_injected_steering_is_recorded_and_uninjected_stays_uninjected(
        tmp_path, monkeypatch):
    _use_probe_registry(monkeypatch)
    cfg, plan = _plan(tmp_path)
    journal = plan.journal
    queue = plan.steering

    injected = queue.offer(display_text="先看 A", request_text="先看 A")
    assert injected.accepted
    journal.note_steering(journal_mod.STEERING_OFFERED, injected.message_id)
    late: list = []

    def offer_late():
        # 最终流式**已经开始**之后才到的补充：它这一轮不会被注入（K6A 契约）
        item = queue.offer(display_text="最终流式期间才到", request_text="最终流式期间才到")
        assert item.accepted
        late.append(item.message_id)
        journal.note_steering(journal_mod.STEERING_OFFERED, item.message_id)

    provider = _Scripted(rounds=[], answer="好")
    provider.on_answer = offer_late
    _drain(provider.stream(plan.messages, plan.provider_config, _event()))

    folded = journal.fold()
    assert late, "迟到的那条必须真的在最终流式期间到"
    assert injected.message_id in folded.steering_injected, "随请求发出的那条是事实"
    assert late[0] not in folded.steering_injected, (
        "只能提交一次；队列里没提交的那条不许被记成已注入")
    assert late[0] in folded.steering_offered
    assert folded.steering_pending == (late[0],), (
        "恢复侧要能说清'有几条补充没生效'")


# ---------------------------------------------------------------- 5. fold 共用 + 假完成被拒


def test_fold_is_the_same_for_the_live_journal_and_the_recovery_read(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="s" * 8 + "1",
                                     turn_id="t" * 8 + "1")
    journal.note_turn_started()
    journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED)
    journal.note_tool_started("call_9", "fs_write")
    journal.note_tool_result("call_9", "fs_write", True, code="ok")
    journal.note_model(journal_mod.PHASE_ANSWER, journal_mod.MODEL_COMPLETED)
    journal.close(journal_mod.OUTCOME_COMPLETED)
    _deliver(journal)

    live = journal.fold()
    recovered = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
    assert recovered is not None
    assert recovered.events == live.events
    assert recovered.terminal == live.terminal
    assert recovered.completed_tools == live.completed_tools == 1
    assert recovered.open_calls == live.open_calls == ()


def test_completed_with_an_open_call_is_refused_as_a_fake_completion(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-open", turn_id="turn-open")
    journal.note_turn_started()
    journal.note_tool_started("call_write", "fs_write")   # 写动作可能已经发生，结果没记

    outcome, code = journal.close(journal_mod.OUTCOME_COMPLETED)
    assert outcome == journal_mod.OUTCOME_FAILED
    assert code == journal_mod.CODE_OPEN_CALL
    folded = journal.fold()
    assert folded.terminal == "", "生成被拒不等于交付完成"
    assert folded.generation_terminal == journal_mod.OUTCOME_FAILED
    assert folded.open_calls == ("call_write",)
    assert folded.unknown_tools == 1
    delivered, delivery_code, written = journal.confirm_delivery(
        journal_mod.OUTCOME_COMPLETED, reply_message_id="reply-open")
    assert delivered == journal_mod.OUTCOME_FAILED
    assert delivery_code == journal_mod.CODE_OPEN_CALL
    assert written is True
    assert journal.fold().terminal == journal_mod.OUTCOME_FAILED
    # 同一个判定从磁盘读回来也一样（恢复侧不另写一套）
    assert journal_mod.load_turn(cfg, "sess-open", "turn-open").terminal == (
        journal_mod.OUTCOME_FAILED)


def test_an_open_turn_is_reported_as_recoverable_with_unknown_results(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-crash", turn_id="turn-crash")
    journal.note_turn_started()
    journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED)
    journal.note_tool_started("call_1", "fs_write")
    journal.note_tool_result("call_1", "fs_write", True)
    journal.note_tool_started("call_2", "exec_shell")

    open_turns = journal_mod.load_open_turns(cfg, "sess-crash")
    assert [item.turn_id for item in open_turns] == ["turn-crash"]
    folded = open_turns[0]
    assert folded.needs_recovery is True
    assert folded.completed_tools == 1
    assert folded.unknown_tools == 1
    assert folded.open_calls == ("call_2",)
    assert folded.phase == journal_mod.PHASE_PLANNER
    title, detail, can_continue = journal_mod.recovery_card_text(folded)
    assert "已完成 1" in (title + detail)
    assert "1" in detail and "未知" in detail
    assert can_continue is True


# ---------------------------------------------------------------- 6. 有界与畸形


def test_the_event_budget_keeps_the_turn_start_and_the_terminal(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-many", turn_id="turn-many")
    journal.note_turn_started()
    for index in range(400):
        journal.note_tool_started(f"call_{index}", "fs_read")
        journal.note_tool_result(f"call_{index}", "fs_read", True)
    journal.close(journal_mod.OUTCOME_COMPLETED)
    _deliver(journal)

    events = journal.events()
    assert len(events) <= journal_mod.MAX_EVENTS
    assert events[0]["kind"] == journal_mod.EVENT_TURN_STARTED
    assert events[-1]["kind"] == journal_mod.EVENT_TURN_TERMINAL
    payload = _raw(journal.path)
    assert payload["compacted_events"] > 0, "折进 checkpoint 的事件数必须写清楚"
    assert payload["omitted_events"] == 0, "checkpoint+尾部足够时，事实一条都没有丢"
    tail_results = sum(
        1 for event in payload["events"]
        if event.get("kind") == journal_mod.EVENT_TOOL_CALL
        and event.get("phase") == journal_mod.TOOL_RESULT)
    assert payload["checkpoint"]["completed_tools"] + tail_results == 400
    assert journal.fold().completed_tools == 400
    assert journal.fold().open_calls == ()
    # checkpoint 的 open 可以由尾部 result 关闭；读侧折叠必须得到完整结论。
    assert payload["checkpoint"]["open_calls"] or tail_results
    assert journal.path.stat().st_size <= journal_mod.MAX_FILE_BYTES


@pytest.mark.parametrize("body,state", [
    ('{"version": 1, "events": [{"kind": "turn_sta', journal_mod.READ_CORRUPT),
    ('{"version": 99, "events": []}', journal_mod.READ_UNSUPPORTED),
    ('{"version": 1, "events": {"kind": "x"}}', journal_mod.READ_CORRUPT),
    ('not json at all', journal_mod.READ_CORRUPT),
])
def test_a_broken_journal_file_is_kept_and_reported_as_unknown_not_missing(
        tmp_path, body, state):
    cfg = Config(base=tmp_path)
    path = _journal_file(cfg, "sess-broken", "turn-broken")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    folded = journal_mod.load_turn(cfg, "sess-broken", "turn-broken")
    assert folded is not None
    assert folded.read_state == state
    assert folded.needs_recovery is True
    assert folded.can_continue is False
    assert path.read_text(encoding="utf-8") == body, "原证据必须保留，不许覆盖"
    open_turns = journal_mod.load_open_turns(cfg, "sess-broken")
    assert [item.turn_id for item in open_turns] == ["turn-broken"]
    title, detail, can_continue = journal_mod.recovery_card_text(folded)
    assert "不可读" in (title + detail) or "未知" in (title + detail)
    assert can_continue is False


def test_malformed_events_make_otherwise_readable_evidence_incomplete(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-malformed", turn_id="turn-malformed")
    journal.note_turn_started()
    payload = _raw(journal.path)
    payload["events"].extend([
        {"kind": "not-a-real-event"},
        "not-an-event-object",
    ])
    journal.path.write_text(json.dumps(payload), encoding="utf-8")

    folded = journal_mod.load_turn(cfg, "sess-malformed", "turn-malformed")
    assert folded is not None
    assert folded.read_state == journal_mod.READ_INCOMPLETE
    assert folded.coverage_incomplete is True
    assert folded.needs_recovery is True
    assert folded.can_continue is False
    assert journal_mod.derive_terminal(folded, journal_mod.OUTCOME_COMPLETED) == (
        journal_mod.OUTCOME_FAILED, journal_mod.CODE_INCOMPLETE)

    before = journal.path.read_bytes()
    writer = journal_mod.TurnJournal(
        cfg, session_id="sess-malformed", turn_id="turn-malformed")
    assert writer.blocked_state == journal_mod.READ_INCOMPLETE
    writer.note_tool_started("must-not-overwrite", "fs_write")
    assert journal.path.read_bytes() == before, "畸形证据只能保留/旁路恢复，不能自动修复覆盖"


def test_an_oversize_journal_file_is_reported_not_silently_missing(tmp_path):
    cfg = Config(base=tmp_path)
    path = _journal_file(cfg, "sess-big", "turn-big")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{" + " " * (journal_mod.MAX_FILE_BYTES + 10), encoding="utf-8")
    folded = journal_mod.load_turn(cfg, "sess-big", "turn-big")
    assert folded is not None
    assert folded.read_state == journal_mod.READ_OVERSIZE
    assert folded.needs_recovery is True
    assert path.stat().st_size > journal_mod.MAX_FILE_BYTES, "原文件保留"


def test_retention_never_drops_an_unfinished_turn(tmp_path):
    cfg = Config(base=tmp_path)
    for index in range(journal_mod.MAX_TURNS_KEPT + 6):
        done = journal_mod.TurnJournal(cfg, session_id="sess-keep",
                                       turn_id=f"turn-done-{index}")
        done.note_turn_started()
        done.close(journal_mod.OUTCOME_COMPLETED)
        _deliver(done)
    open_journal = journal_mod.TurnJournal(cfg, session_id="sess-keep", turn_id="turn-open")
    open_journal.note_turn_started()
    open_journal.note_tool_started("call_x", "fs_write")

    open_turns = journal_mod.load_open_turns(cfg, "sess-keep")
    assert [item.turn_id for item in open_turns] == ["turn-open"], (
        "未完成回合不得被保留策略删掉")


# ---------------------------------------------------------------- 7. 写失败可观测、不阻断


def test_a_write_failure_is_observable_and_never_raises(tmp_path, monkeypatch):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-io", turn_id="turn-io")

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(journal_mod, "_write_payload", boom)
    journal.note_turn_started()          # 不许抛
    journal.note_tool_started("call_1", "fs_write")
    assert journal.write_failures >= 1
    assert journal.healthy is False
    assert journal.recoverable is False, "写不进去就不许宣称可恢复"


def test_a_write_failure_does_not_break_the_conversation(tmp_path, monkeypatch):
    _use_probe_registry(monkeypatch)
    cfg, plan = _plan(tmp_path)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(journal_mod, "_write_payload", boom)
    provider = _Scripted(rounds=[], answer="照样回答")
    events, _value = _drain(provider.stream(plan.messages, plan.provider_config, _event()))
    text = [item for item in events if isinstance(item, str)]
    assert text == ["照样回答"], "journal 写不进去也不许影响正文"
    assert plan.journal.write_failures >= 1


# ---------------------------------------------------------------- 8. 身份隔离


def test_a_non_assistant_role_gets_no_journal_at_all(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-role", turn_id="turn-role",
                                     character_id="cat")
    assert journal.enabled is False
    journal.note_turn_started()
    journal.close(journal_mod.OUTCOME_COMPLETED)
    assert journal.events() == ()
    assert journal_mod.journal_path(cfg, "sess-role", "turn-role", character_id="cat") is None


def test_journals_do_not_leak_across_instances_or_sessions(tmp_path):
    first = Config(base=tmp_path, instance_id="")
    second = Config(base=tmp_path, instance_id="slot-3")
    one = journal_mod.TurnJournal(first, session_id="sess-a", turn_id="turn-a")
    one.note_turn_started()
    other = journal_mod.TurnJournal(second, session_id="sess-a", turn_id="turn-a")
    other.note_turn_started()

    assert one.path != other.path
    assert [item.turn_id for item in journal_mod.load_open_turns(second, "sess-a")] == [
        "turn-a"]
    assert journal_mod.load_open_turns(first, "sess-b") == []


def test_an_illegal_session_or_turn_id_is_refused_rather_than_redirected(tmp_path):
    cfg = Config(base=tmp_path)
    for bad in ("../escape", "a/b", "", "x" * 200):
        assert journal_mod.journal_path(cfg, bad, "turn-1") is None
        assert journal_mod.journal_path(cfg, "sess-1", bad) is None


def test_a_workspace_change_is_recorded_so_old_relative_paths_are_not_reused(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-ws", turn_id="turn-ws",
                                     workspace_id="hash-a")
    journal.note_turn_started()
    journal.note_tool_started("call_1", "fs_write")
    folded = journal_mod.load_open_turns(cfg, "sess-ws", workspace_id="hash-b")[0]
    assert folded.workspace_changed is True
    title, detail, can_continue = journal_mod.recovery_card_text(folded)
    assert "工作区" in (title + detail) or "权限" in (title + detail)
    assert can_continue is True, "换工作区不等于不能继续——只是不许把旧路径当新权限"


# ---------------------------------------------------------------- 9. 恢复动作


def test_recovery_actions_are_idempotent_and_close_the_old_turn(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-act", turn_id="turn-act")
    journal.note_turn_started()
    journal.note_tool_started("call_1", "fs_write")

    assert journal.note_recovery(journal_mod.ACTION_ABANDON) is True
    assert journal.note_recovery(journal_mod.ACTION_ABANDON) is False, "重复点击不再记一笔"
    folded = journal.fold()
    assert folded.recovery_action == journal_mod.ACTION_ABANDON
    assert folded.terminal == journal_mod.OUTCOME_ABANDONED
    assert journal_mod.load_open_turns(cfg, "sess-act") == []

    actions = [event for event in journal.events()
               if event["kind"] == journal_mod.EVENT_RECOVERY_ACTION]
    assert len(actions) == 1


def test_continue_keeps_the_old_turn_as_unfinished_history(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-cont", turn_id="turn-cont")
    journal.note_turn_started()
    journal.note_tool_started("call_1", "fs_write")
    journal.note_recovery(journal_mod.ACTION_CONTINUE)

    folded = journal_mod.load_turn(cfg, "sess-cont", "turn-cont")
    assert folded.terminal == "", "继续不改写旧回合的终态（它确实没做完）"
    assert folded.recovery_action == journal_mod.ACTION_CONTINUE
    assert journal_mod.load_open_turns(cfg, "sess-cont") == [], "处理过的不再重复弹卡"


def test_the_continue_block_names_the_unknown_calls_and_forbids_replay(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-ctx", turn_id="turn-ctx")
    journal.note_turn_started()
    journal.note_tool_started("call_write_7", "fs_write")
    folded = journal.fold()

    block = journal_mod.recovery_text(folded)
    assert "核对" in block, "继续必须先核对真实产物"
    assert "重放" in block, "继续不得直接重放旧 planner/tool 序列"
    assert "fs_write" in block
    assert "call_write_7" in block
    assert "结果未知" in block


# ---------------------------------------------------------------- 10. 真实子进程崩溃


_CRASH_CHILD = '''
import os, sys

repo, cfg_dir, tmp, stage, session_id, turn_id = sys.argv[1:7]
sys.path.insert(0, repo)

from pet.assistant import turn_journal as tj


class _Cfg:
    dir = cfg_dir
    instance_id = ""


cfg = _Cfg()
journal = tj.TurnJournal(cfg, session_id=session_id, turn_id=turn_id, workspace_id="ws")
journal.note_turn_started()
journal.note_model(tj.PHASE_PLANNER, tj.MODEL_STARTED)
journal.note_model(tj.PHASE_PLANNER, tj.MODEL_COMPLETED)
if stage in ("tool_open", "tool_result"):
    journal.note_tool_started("call_write_1", "fs_write")
    # 真实写动作已经发生：这一步不是模拟，文件真的被写出去了。
    with open(os.path.join(tmp, "workspace-note.txt"), "w", encoding="utf-8") as handle:
        handle.write("already written")
if stage == "tool_result":
    os._exit(4)   # 结果还没记就崩
if stage == "answer_open":
    journal.note_model(tj.PHASE_ANSWER, tj.MODEL_STARTED)
os._exit(3)       # 真崩：不走任何 finally / atexit
'''


def _run_crash(tmp_path, stage, session_id="sess-crash", turn_id="turn-crash"):
    """在**真实子进程**里跑到一半 os._exit；返回 CompletedProcess。"""
    script = tmp_path / "crash_child.py"
    script.write_text(_CRASH_CHILD, encoding="utf-8")
    # 子进程用**同一个**配置目录（`Config.dir` 由产品自己算，测试不硬编码）
    cfg = Config(base=tmp_path)
    completed = subprocess.run(
        [sys.executable, str(script), str(REPO_ROOT), str(cfg.dir), str(tmp_path),
         stage, session_id, turn_id],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return completed


@pytest.mark.parametrize("stage,exit_code,expect_unknown", [
    ("tool_open", 3, 1),
    ("tool_result", 4, 1),
    ("answer_open", 3, 0),
])
def test_a_real_os_exit_crash_leaves_a_true_open_turn(
        tmp_path, stage, exit_code, expect_unknown):
    completed = _run_crash(tmp_path, stage)
    assert completed.returncode == exit_code, (
        f"子进程必须真的崩掉：{completed.returncode} / {completed.stderr[-400:]}")

    cfg = Config(base=tmp_path)
    open_turns = journal_mod.load_open_turns(cfg, "sess-crash")
    assert [item.turn_id for item in open_turns] == ["turn-crash"], (
        "崩溃之后必须还能看到这一轮没有收口")
    folded = open_turns[0]
    assert folded.terminal == ""
    assert folded.needs_recovery is True
    assert folded.unknown_tools == expect_unknown
    if stage in ("tool_open", "tool_result"):
        assert folded.open_calls == ("call_write_1",)
        assert (tmp_path / "workspace-note.txt").read_text(encoding="utf-8") == (
            "already written"), "崩溃前那次写是真的发生了"
        title, detail, _can = journal_mod.recovery_card_text(folded)
        assert "未知" in detail
    # 崩溃留下的文件本身必须是完整 JSON（原子替换）
    path = journal_mod.journal_path(cfg, "sess-crash", "turn-crash")
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == journal_mod.VERSION


def test_a_crash_mid_turn_does_not_get_replayed_by_reading_it(tmp_path):
    _run_crash(tmp_path, "tool_open")
    cfg = Config(base=tmp_path)
    folded = journal_mod.load_open_turns(cfg, "sess-crash")[0]
    before = (tmp_path / "workspace-note.txt").read_bytes()
    # 恢复的"读"本身：0 次 provider 请求、0 次工具执行、0 字节写入
    block = journal_mod.recovery_text(folded)
    journal_mod.load_open_turns(cfg, "sess-crash")
    assert block
    assert (tmp_path / "workspace-note.txt").read_bytes() == before
    assert list(tmp_path.glob("workspace-*")) == [tmp_path / "workspace-note.txt"]


# ---------------------------------------------------------------- 12. 有界事实不能把未知裁成没有

def test_twenty_fifth_open_call_is_not_lost_and_completed_is_refused(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-25", turn_id="turn-25")
    journal.note_turn_started()
    for index in range(journal_mod.MAX_TRACKED_CALLS):
        journal.note_tool_started(f"inv-{index}", "fs_read", provider_call_id=f"p-{index}")
        journal.note_tool_result(f"inv-{index}", "fs_read", True,
                                 provider_call_id=f"p-{index}")
    journal.note_tool_started("inv-24", "fs_write", provider_call_id="p-24")

    folded = journal.fold()
    assert folded.open_calls == ("inv-24",), "第 25 个未闭合调用不许被清单上限裁掉"
    assert folded.unknown_tools == 1
    assert folded.completed_tools == journal_mod.MAX_TRACKED_CALLS
    assert folded.omitted_calls >= 0
    resolved, code = journal.close(journal_mod.OUTCOME_COMPLETED)
    assert resolved == journal_mod.OUTCOME_FAILED
    assert code == journal_mod.CODE_OPEN_CALL


def test_trimmed_events_keep_open_cancel_and_steering_facts(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-trim", turn_id="turn-trim")
    journal.note_turn_started()
    journal.note_tool_started("early-open", "fs_write")
    journal.note_cancel(source="user")
    journal.note_steering(journal_mod.STEERING_OFFERED, "supp-early")
    for index in range(200):
        journal.note_tool_started(f"done-{index}", "fs_read")
        journal.note_tool_result(f"done-{index}", "fs_read", True)

    folded = journal_mod.load_turn(cfg, "sess-trim", "turn-trim")
    assert folded is not None
    assert "early-open" in folded.open_calls, "未闭合调用必须活过裁剪"
    assert folded.cancel_requested is True, "取消事实必须活过裁剪"
    assert "supp-early" in folded.steering_offered, "补充事实必须活过裁剪"
    assert folded.unknown_tools == 1
    assert journal.close(journal_mod.OUTCOME_COMPLETED)[0] == journal_mod.OUTCOME_FAILED


def test_incomplete_evidence_cannot_derive_completed():
    folded = journal_mod.fold_events(
        [{"kind": journal_mod.EVENT_TURN_STARTED},
         {"kind": journal_mod.EVENT_DEGRADED, "write_failures": 1}],
        turn_id="t", session_id="s")
    assert folded.coverage_incomplete is True
    assert journal_mod.derive_terminal(folded, journal_mod.OUTCOME_COMPLETED)[0] == (
        journal_mod.OUTCOME_FAILED)
    title, detail, can_continue = journal_mod.recovery_card_text(folded)
    assert "不完整" in (title + detail)
    assert can_continue is False


# ---------------------------------------------------------------- 13. committed 与 injected

def test_precommit_failure_never_records_injected(tmp_path):
    cfg, plan = _plan(tmp_path)
    queue = plan.steering
    offered = queue.offer(display_text="补充", request_text="补充")
    assert offered.accepted
    plan.journal.note_steering(journal_mod.STEERING_OFFERED, offered.message_id)
    plan.provider_config.api_key = "bad\nkey"

    provider = OpenAICompatibleProvider()
    try:
        _drain(provider.stream(plan.messages, plan.provider_config, _event()))
    except Exception:  # noqa: BLE001 - 真实 provider 在 on_submit 之前拒绝凭据
        pass

    folded = plan.journal.fold()
    assert folded.steering_injected == (), "precommit 异常绝不能记 injected"
    assert folded.steering_offered == (offered.message_id,)
    assert queue.state_of(offered.message_id) != "sent", "没发出就不许宣告 sent"


def test_commit_then_stream_crash_still_records_injected(tmp_path):
    cfg, plan = _plan(tmp_path)
    queue = plan.steering
    offered = queue.offer(display_text="已提交", request_text="已提交")
    plan.journal.note_steering(journal_mod.STEERING_OFFERED, offered.message_id)

    provider = _Scripted(rounds=[], fail_on_answer=RuntimeError("stream died"))
    with pytest.raises(RuntimeError):
        _drain(provider.stream(plan.messages, plan.provider_config, _event()))

    folded = plan.journal.fold()
    assert folded.steering_injected == (offered.message_id,), (
        "commit 成功之后流式崩溃，injected 已是事实")
    assert queue.state_of(offered.message_id) == "sent"


# ---------------------------------------------------------------- 14. 生成与交付分离

def test_generation_completed_without_delivery_is_recoverable(tmp_path):
    cfg, plan = _plan(tmp_path)
    provider = _Scripted(rounds=[], answer="答案")
    _drain(provider.stream(plan.messages, plan.provider_config, _event()))

    folded = plan.journal.fold()
    assert folded.generation_terminal == journal_mod.OUTCOME_COMPLETED
    assert folded.terminal == "", "生成完成不等于交付完成"
    assert folded.needs_recovery is True
    title, detail, _can = journal_mod.recovery_card_text(folded)
    assert "交付未确认" in detail
    # 用户可见的恢复读取不能把这一轮当完成
    loaded = journal_mod.load_open_turns(cfg, plan.session.session_id)
    assert [item.turn_id for item in loaded] == [plan.user_message.message_id]

    resolved, code, written = plan.journal.confirm_delivery(
        journal_mod.OUTCOME_COMPLETED, reply_message_id="reply-1")
    assert (resolved, written) == (journal_mod.OUTCOME_COMPLETED, True)
    assert journal_mod.load_open_turns(cfg, plan.session.session_id) == []


def test_delivery_cannot_turn_a_failed_generation_into_success(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-gen", turn_id="turn-gen")
    journal.note_turn_started()
    journal.note_generation_terminal(journal_mod.OUTCOME_FAILED, code="provider_error")
    resolved, _code, written = journal.confirm_delivery(
        journal_mod.OUTCOME_COMPLETED, reply_message_id="reply-1")
    assert resolved == journal_mod.OUTCOME_FAILED
    assert written is True


# ---------------------------------------------------------------- 15. 本地 invocation id

def test_reused_provider_call_id_does_not_inherit_the_first_success(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-dup", turn_id="turn-dup")
    journal.note_turn_started()
    journal.note_tool_started("r0c0", "probe", provider_call_id="dup")
    journal.note_tool_result("r0c0", "probe", True, provider_call_id="dup")
    journal.note_tool_started("r1c0", "probe", provider_call_id="dup")

    folded = journal.fold()
    assert folded.open_calls == ("r1c0",)
    assert folded.unknown_tools == 1
    assert [call["provider_call_id"] for call in folded.tool_calls] == ["dup", "dup"]
    assert journal.close(journal_mod.OUTCOME_COMPLETED)[0] == journal_mod.OUTCOME_FAILED


def test_provider_records_two_rounds_with_the_same_provider_call_id(tmp_path, monkeypatch):
    _use_probe_registry(monkeypatch)
    cfg, plan = _plan(tmp_path)
    provider = _Scripted(
        rounds=[
            {"content": "", "tool_calls": [_tool_call("same-id", "probe", {})]},
            {"content": "", "tool_calls": [_tool_call("same-id", "probe", {})]},
        ],
        answer="两轮都做了")
    _drain(provider.stream(plan.messages, plan.provider_config, _event()))
    _deliver(plan.journal)

    folded = plan.journal.fold()
    assert folded.completed_tools == 2
    assert [call["invocation_id"] for call in folded.tool_calls] == ["r0c0", "r1c0"]
    assert [call["provider_call_id"] for call in folded.tool_calls] == [
        "same-id", "same-id"]


# ---------------------------------------------------------------- 16. 恢复提交协议

def test_two_loaded_writers_only_one_can_commit_the_same_card(tmp_path):
    cfg = Config(base=tmp_path)
    old = journal_mod.TurnJournal(cfg, session_id="sess-race", turn_id="turn-race")
    old.note_turn_started()
    old.note_tool_started("open-1", "fs_write")

    first = journal_mod.TurnJournal(cfg, session_id="sess-race", turn_id="turn-race")
    second = journal_mod.TurnJournal(cfg, session_id="sess-race", turn_id="turn-race")
    assert first.begin_recovery(journal_mod.ACTION_RETRY, "rid-first",
                                new_turn_id="new-first") is True
    assert second.begin_recovery(journal_mod.ACTION_RETRY, "rid-second",
                                 new_turn_id="new-second") is False, (
        "第二个 writer 不许覆盖同一动作的 prepared")
    assert first.commit_recovery("rid-first") is True
    assert second.commit_recovery("rid-second") is False
    assert second.commit_recovery("rid-first") is False

    folded = journal_mod.load_turn(cfg, "sess-race", "turn-race")
    assert folded.recovery_action == journal_mod.ACTION_RETRY
    assert folded.recovery_id == "rid-first"
    actions = [event for event in folded.events
               if event["kind"] == journal_mod.EVENT_RECOVERY_ACTION]
    assert len(actions) == 1


def test_a_prepared_recovery_does_not_consume_the_card(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-prep", turn_id="turn-prep")
    journal.note_turn_started()
    assert journal.begin_recovery(journal_mod.ACTION_CONTINUE, "rid-prep",
                                  new_turn_id="new-turn") is True
    folded = journal_mod.load_turn(cfg, "sess-prep", "turn-prep")
    assert folded.recovery_prepared == journal_mod.ACTION_CONTINUE
    assert folded.recovery_action == ""
    assert [item.turn_id for item in journal_mod.load_open_turns(cfg, "sess-prep")] == [
        "turn-prep"]


# ---------------------------------------------------------------- 17. dispatch intent 窗口

def test_dispatch_intent_alone_is_recoverable_before_turn_started(tmp_path):
    cfg = Config(base=tmp_path)
    assert journal_mod.record_dispatch_intent(
        cfg, "sess-dispatch", "turn-dispatch", workspace_id="ws") is True
    scan = journal_mod.load_recovery(cfg, "sess-dispatch")
    assert [item.turn_id for item in scan.views] == ["turn-dispatch"]
    folded = scan.views[0]
    assert folded.started is True
    assert folded.read_state == journal_mod.READ_DISPATCH
    assert folded.needs_recovery is True
    # 启动读取零请求零执行：这里只读文件。
    assert journal_mod.dispatch_path(cfg, "sess-dispatch", "turn-dispatch").is_file()


def test_cancel_before_started_is_still_recoverable_via_dispatch_intent(tmp_path):
    cfg = Config(base=tmp_path)
    assert journal_mod.record_dispatch_intent(
        cfg, "sess-early-stop", "turn-early-stop") is True
    journal = journal_mod.TurnJournal(
        cfg, session_id="sess-early-stop", turn_id="turn-early-stop")
    journal.note_cancel(source="user")
    folded = journal_mod.load_turn(cfg, "sess-early-stop", "turn-early-stop")
    assert folded is not None
    assert folded.started is True, "缺 provider start 时由 dispatch intent 补上"
    assert folded.cancel_requested is True
    assert folded.needs_recovery is True
    title, detail, _can = journal_mod.recovery_card_text(folded)
    assert "停止" in (title + detail) or "中断" in (title + detail)


# ---------------------------------------------------------------- 18. prune 不被最旧 open 堵住

def test_prune_is_not_blocked_by_the_oldest_open_turns(tmp_path):
    cfg = Config(base=tmp_path)
    for index in range(journal_mod.MAX_TURNS_KEPT):
        open_journal = journal_mod.TurnJournal(
            cfg, session_id="sess-prune", turn_id=f"open-{index}")
        open_journal.note_turn_started()
    for index in range(journal_mod.MAX_TURNS_KEPT + 8):
        done = journal_mod.TurnJournal(
            cfg, session_id="sess-prune", turn_id=f"done-{index}")
        done.note_turn_started()
        done.close(journal_mod.OUTCOME_COMPLETED)
        _deliver(done, message_id=f"reply-{index}")

    folder = journal_mod.journal_dir(cfg, "sess-prune")
    names = sorted(path.name for path in folder.glob("*.json")
                   if not path.name.startswith("."))
    assert len(names) <= journal_mod.MAX_TURNS_KEPT + journal_mod.PRUNE_SLACK + 8
    open_names = [name for name in names if name.startswith("open-")]
    assert len(open_names) == journal_mod.MAX_TURNS_KEPT, "未完成回合一个都不许删"
    done_names = [name for name in names if name.startswith("done-")]
    assert len(done_names) <= journal_mod.MAX_TURNS_KEPT, "终态回合可被清理"


# ---------------------------------------------------------------- 19. 旧 v1 兼容

def test_legacy_v1_completed_is_read_as_delivered(tmp_path):
    cfg = Config(base=tmp_path)
    path = _journal_file(cfg, "sess-v1", "turn-v1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 1, "session_id": "sess-v1", "turn_id": "turn-v1",
        "character_id": ASSISTANT, "workspace_id": "",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "omitted_events": 0, "write_failures": 0,
        "events": [
            {"kind": "turn_started"},
            {"kind": "turn_terminal", "outcome": "completed", "code": ""},
        ],
    }), encoding="utf-8")
    folded = journal_mod.load_turn(cfg, "sess-v1", "turn-v1")
    assert folded.read_state == journal_mod.READ_LEGACY
    assert folded.terminal == journal_mod.OUTCOME_COMPLETED
    assert folded.delivery_committed is True
    assert folded.needs_recovery is False


def test_legacy_v1_with_trimmed_events_is_not_reported_success(tmp_path):
    cfg = Config(base=tmp_path)
    path = _journal_file(cfg, "sess-v1bad", "turn-v1bad")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 1, "session_id": "sess-v1bad", "turn_id": "turn-v1bad",
        "omitted_events": 3, "write_failures": 0,
        "events": [
            {"kind": "turn_started"},
            {"kind": "turn_terminal", "outcome": "completed", "code": ""},
        ],
    }), encoding="utf-8")
    folded = journal_mod.load_turn(cfg, "sess-v1bad", "turn-v1bad")
    assert folded.read_state == journal_mod.READ_INCOMPLETE
    assert folded.delivery_committed is False
    assert folded.needs_recovery is True
    assert journal_mod.derive_terminal(
        folded, journal_mod.OUTCOME_COMPLETED)[0] == journal_mod.OUTCOME_FAILED


# ---------------------------------------------------------------- 20. 补充存储

def test_supplement_store_is_bounded_and_idempotent(tmp_path):
    cfg = Config(base=tmp_path)
    store = journal_mod.SupplementStore(cfg, "sess-supp")
    first = store.offer(display_text="原话", request_text="原话",
                        message_id="m-1", turn_id="t-1")
    assert first.accepted is True
    assert store.offer(display_text="原话", request_text="原话",
                       message_id="m-1", turn_id="t-1").accepted is False
    assert store.items("t-1")[0]["state"] == "pending"
    assert store.commit("m-1") is True
    assert store.commit("m-1") is True, "commit 幂等"
    assert store.items("t-1")[0]["state"] == "committed"
    assert store.settle("m-1") is True
    assert store.settle("m-1") is True, "settle 幂等"
    assert store.items("t-1") == ()


def test_supplement_store_size_and_isolation(tmp_path):
    cfg_a = Config(base=tmp_path, instance_id="")
    cfg_b = Config(base=tmp_path, instance_id="slot-3")
    store_a = journal_mod.SupplementStore(cfg_a, "sess-a")
    store_b = journal_mod.SupplementStore(cfg_b, "sess-a")
    assert store_a.path != store_b.path
    huge = "x" * (journal_mod.MAX_SUPPLEMENT_FILE_BYTES)
    result = store_a.offer(display_text=huge, request_text=huge,
                           message_id="m-huge", turn_id="t-1")
    assert result.accepted is False, "超过单文件上限必须拒绝且保留输入"
    for index in range(journal_mod.MAX_SUPPLEMENT_ITEMS):
        assert store_a.offer(display_text=f"t{index}", request_text=f"t{index}",
                             message_id=f"m-{index}", turn_id="t-1").accepted
    assert store_a.offer(display_text="extra", request_text="extra",
                         message_id="m-extra", turn_id="t-1").accepted is False
    assert store_b.items() == (), "实例之间不许串"





# ---------------------------------------------------------------- 21. 闭集漂移守卫


def _provider_journal_literals():
    """从 `pet/chat/providers.py` 里把写进 journal 的字面量抓出来（AST，不执行）。"""
    import ast

    source = (REPO_ROOT / "pet" / "chat" / "providers.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    found: list = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # `_note_model_attempt` 是唯一的兼容包装：它的公开调用点仍必须给字面量；
        # 包装内部把变量 phase/state 原样转发给 journal，不是新的协议取值。
        if isinstance(func, ast.Name) and func.id == "_note_model_attempt":
            name = "note_model"
        elif isinstance(func, ast.Attribute) and func.attr in (
                "note_model", "note_steering", "note_tool_result", "note_tool_started",
                "note_cancel", "note_turn_started", "close", "note_recovery"):
            name = func.attr
        else:
            continue
        if (name == "note_model" and len(node.args) >= 2
                and all(isinstance(arg, ast.Name) and arg.id == expected
                        for arg, expected in zip(node.args[:2], ("phase", "state")))):
            continue
        literals = [arg.value for arg in node.args
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
        found.append((name, literals))
    return found


def test_the_provider_only_speaks_the_journals_closed_set():
    """核心 chat 不 import 助手层（依赖方向），所以两边靠**闭集**对齐。

    这条守卫盯漂移：providers.py 写进流水的事件名/阶段/状态/终态必须仍是 journal
    认可的闭集成员，否则那些事件会被读侧当畸形丢掉——"看起来记了，其实全丢"。
    """
    calls = _provider_journal_literals()
    assert calls, "providers.py 里应当有写 journal 的调用点"
    model_phases: set = set()
    model_states: set = set()
    for name, literals in calls:
        if name == "note_model":
            assert len(literals) >= 2, literals
            model_phases.add(literals[0])
            model_states.add(literals[1])
        elif name == "note_steering":
            assert literals and literals[0] in journal_mod.STEERING_PHASES, literals
        elif name == "close":
            assert literals and literals[0] in journal_mod.OUTCOMES or not literals, literals
    assert model_phases <= set(journal_mod.PHASES), model_phases
    assert model_states <= set(journal_mod.MODEL_STATES), model_states
    assert journal_mod.PHASE_ANSWER in model_phases
    assert journal_mod.PHASE_PLANNER in model_phases
    assert journal_mod.MODEL_ABORTED in model_states



# ---------------------------------------------------------------- 交付确认必须一次原子写
def test_delivery_committed_and_turn_terminal_are_one_atomic_write(tmp_path, monkeypatch):
    """`delivery_committed` 与 `turn_terminal` 要么都在盘上，要么都不在（不许半条）。

    旧实现分两次 `_append`：第一次写成功、第二次失败时 `written or terminal_written`
    仍然报"已交付"，盘上却只有半条事实（交付记录在、终态不在）。这里让**第一次**写
    失败、之后成功——旧实现会把 `turn_terminal` 写进去并返回 True。
    """
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-atomic", turn_id="turn-atomic")
    journal.note_turn_started()
    journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
    path = _journal_file(cfg, journal.session_id, journal.turn_id)

    real_write = journal_mod._write_payload
    calls = {"n": 0}

    def flaky_write(target, payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full（用例注入）")
        return real_write(target, payload)

    monkeypatch.setattr(journal_mod, "_write_payload", flaky_write)
    _resolved, _code, written = _deliver(journal)
    monkeypatch.setattr(journal_mod, "_write_payload", real_write)

    kinds = [event.get("kind") for event in _raw(path).get("events", [])]
    assert written is False, f"写失败却报已交付：{kinds}"
    assert journal_mod.EVENT_DELIVERY_COMMITTED not in kinds, kinds
    assert journal_mod.EVENT_TURN_TERMINAL not in kinds, kinds

    # 重试一次：两条事实一起落盘（幂等 once 语义保留）
    _resolved, _code, written = _deliver(journal)
    kinds = [event.get("kind") for event in _raw(path).get("events", [])]
    assert written is True, kinds
    assert journal_mod.EVENT_DELIVERY_COMMITTED in kinds
    assert journal_mod.EVENT_TURN_TERMINAL in kinds
    # 再确认一次：已经写过，不再追加（幂等）
    _resolved, _code, written_again = _deliver(journal)
    kinds_again = [event.get("kind") for event in _raw(path).get("events", [])]
    assert written_again is False
    assert kinds_again.count(journal_mod.EVENT_DELIVERY_COMMITTED) == 1
    assert kinds_again.count(journal_mod.EVENT_TURN_TERMINAL) == 1


def test_a_failed_delivery_write_restores_payload_and_fold(tmp_path, monkeypatch):
    """写失败要**连内存状态一起**回滚：payload（含 compaction 改过的旧内容）与 fold。

    旧实现只撤 payload 里新加的事件，`_apply_event` 已经写进 `_facts` 的
    `delivery_committed` / `terminal` 留了下来——fold 看起来"已交付"，恢复卡与
    headless 退出码据此判"做成了"，而盘上一个字都没写。
    """
    import copy

    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-roll", turn_id="turn-roll")
    journal.note_turn_started()
    for index in range(journal_mod.TAIL_EVENTS + 6):        # 让这次写必然触发 compaction
        journal.note_model("answer", "started", round=index)
        journal.note_model("answer", "completed", round=index)
    journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
    before = copy.deepcopy(journal._payload)

    def boom(*_args, **_kwargs):
        raise OSError("disk full（用例注入）")

    monkeypatch.setattr(journal_mod, "_write_payload", boom)
    _resolved, _code, written = _deliver(journal)

    assert written is False
    assert journal.fold().delivery_committed is False, "fold 里还留着交付已提交"
    assert journal.fold().terminal == "", "fold 里还留着交付终态"

    # payload 回到写之前的样子：新加的事件没了、compaction 折叠掉的旧事件与 checkpoint
    # 也回到原处。唯一允许多出来的是一条**降级自述**（那是失败之后必须留的痕迹）。
    events = [event for event in journal._payload["events"]
              if event.get("kind") != journal_mod.EVENT_DEGRADED]
    assert events == before["events"], "payload 里还留着这次没写成的事件"
    assert journal._payload["compacted_events"] == before["compacted_events"], (
        "compaction 折叠过的旧内容没有回滚")
    for key, value in before["checkpoint"].items():
        if key in ("write_failures", "degraded"):
            continue          # 失败之后这两个字段按约定如实变脏
        assert journal._payload["checkpoint"][key] == value, f"checkpoint 没有回滚：{key}"
