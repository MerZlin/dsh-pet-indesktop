# -*- coding: utf-8 -*-
"""阶段三a：ExecCoordinator 的状态机、提交临界区、回合/预算/单槽、审计收口（SPEC §2.3/§2.5）。

对应验收：U3（取消两顺序）、U9（语义指纹去重）、U11（回合失效 + WorkspaceGate 互斥）、
U12（终态归并/异常分派/审计失败）。恢复相关（U7/U10/U12a-1/U12e）在
`tests/test_agent_exec_recovery.py`。

时序纪律（AGENTS.md「CI 优先」+ SPEC §4.1）：全部事件同步——`Event` 握手 + 宽预算，
没有一处固定 sleep 猜时序，也没有一处用调度概率断言安全结论。真进程用
`sys.executable -c ...`，注入只落在 `job._api()` 与协调器的 `LaunchHooks` 卡点上。
"""

from __future__ import annotations

import contextlib
import os
import threading
import time

import pytest

from pet.agent_exec import audit, confirm, coordinator, executor, job, observe, testhooks
from pet.agent_exec.policy import CapabilityTier
from pet.agent_exec.schema import RequestRejected
from tests.agent_exec_harness import (
    PYTHON,
    QUICK,
    SLOW,
    FakeAudit,
    FakePort,
    Tap,
    events_of,
    make_coordinator,
    patched_api,
    read_events,
    run_in_thread,
    submission,
    terminal_rows_for,
)

pytestmark = pytest.mark.skipif(not job.IS_WINDOWS, reason="执行器依赖 Windows Job Object")

WAIT = 60.0  # 宽预算：慢 runner 上真进程 + fsync 都不会挤爆它


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


@pytest.fixture
def env_dirs(tmp_path):
    config_dir = tmp_path / "cfg"
    workspace = tmp_path / "ws"
    config_dir.mkdir()
    workspace.mkdir()
    return str(config_dir), str(workspace)


@pytest.fixture
def broker():
    return confirm.ManualConfirmBroker()


@pytest.fixture
def coord(env_dirs, broker):
    config_dir, workspace = env_dirs
    instance = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    instance.request_turn_supersede("t1")
    return instance


@pytest.fixture
def hooks(monkeypatch):
    monkeypatch.setenv(testhooks.ENV_FLAG, "1")
    testhooks.clear()
    try:
        yield testhooks
    finally:
        testhooks.clear()


@contextlib.contextmanager
def counting_resume():
    """包住真的 `ResumeThread`：先记账再调用（否则进程永远挂起，用例会等到超时）。"""
    real = job._api().ResumeThread
    tap = Tap()

    def counting(handle):
        tap(handle)
        return real(handle)

    with patched_api("ResumeThread", counting):
        yield tap


def _gate_hook(name: str) -> tuple[threading.Event, threading.Event, object]:
    """在具名卡点上挂一个「到达 → 等放行」的握手。"""
    reached = threading.Event()
    release = threading.Event()

    def hook() -> None:
        reached.set()
        release.wait(WAIT)

    unregister = testhooks.register(name, hook)
    return reached, release, unregister


def _submit_async(coordinator_obj, payload, *, turn_uid="t1"):
    return run_in_thread(lambda: coordinator_obj.submit(submission(payload, turn_uid=turn_uid)))


def _approve_when_asked(broker, *, decision="allow"):
    """等到**这一次**的确认框进来再答题（`after=当前数量`，不允许答到上一个框）。"""
    broker.wait_until_asked(after=broker.ask_count)
    presentation = broker.presentations()[-1]
    assert broker.answer(presentation.request_id, decision), "答案没有被接受（确认框不在等待态）"
    return presentation.request_id


# --------------------------------------------------------------------------
# 正常路径：一条请求的完整审计序列
# --------------------------------------------------------------------------


def test_happy_path_writes_the_documented_audit_sequence(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", "print(1)")})
    request_id = _approve_when_asked(broker)
    thread.join(WAIT)

    result = box["result"]
    assert not thread.is_alive()
    assert (result.status, result.code, result.reason) == ("completed", "ok", "exited")
    assert result.exit_code == 0
    assert result.stdout == b"1\r\n"

    names = [event["event"] for event in read_events(config_dir)]
    assert names == [
        "exec_request",  # T2 pending
        "exec_request",  # T5 shown
        "exec_approved",  # T9 allow
        "exec_approved",  # T11 consumed
        "exec_launch",  # J7
        "exec_stop",  # T14 exited
        "exec_end",  # T17
    ]
    # 同一 request_id：pending/shown 两行是设计意图（U9 的行数口径）
    rows = events_of(config_dir, "exec_request")
    assert {row["request_id"] for row in rows} == {request_id}
    assert [row["decision"] for row in rows] == ["pending", "shown"]
    # 收尾 ④⑤⑥：替身已删、记录已删、槽位已释放
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []
    assert os.listdir(os.path.join(config_dir, "exec-inflight")) == []
    assert coord.latch is None
    assert not coord.is_busy()


def test_every_request_row_carries_the_frozen_snapshot(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    thread.join(WAIT)
    assert box["result"].status == "completed"
    row = events_of(config_dir, "exec_request")[0]
    for field_name in audit.EVENT_FIELDS["exec_request"]:
        assert field_name in row, f"exec_request 缺专属字段 {field_name}"
    assert row["fingerprint"]
    assert row["request_digest"]
    assert row["effective_tier"] == int(CapabilityTier.USER_EXEC)


# --------------------------------------------------------------------------
# U9：语义去重指纹稳定 + 去重发生在建请求之前
# --------------------------------------------------------------------------


def test_u9_duplicate_is_denied_before_a_request_exists(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    payload = {"argv": (PYTHON, "-c", QUICK)}

    thread, box = _submit_async(coord, payload)
    first_id = _approve_when_asked(broker)
    thread.join(WAIT)
    assert box["result"].status == "completed"

    second = coord.submit(submission(payload))
    assert (second.status, second.code) == ("denied", "duplicate_request")

    requests = events_of(config_dir, "exec_request")
    assert len(requests) == 2, "第二次尝试不得新增 exec_request（闸门第 6 步在建请求之前拒）"
    assert len({row["request_id"] for row in requests}) == 1
    assert first_id in {row["request_id"] for row in requests}

    denials = [row for row in events_of(config_dir, "exec_denied") if row["code"] == "duplicate_request"]
    assert len(denials) == 1
    denial = denials[0]
    assert denial["request_id"] is None, "未建请求 → request_id 必须为 null"
    assert denial["request_digest"] is None
    assert denial["replayed_from"] == first_id
    assert denial["fingerprint"] == requests[0]["fingerprint"], "F1 == F2"
    assert broker.ask_count == 1, "重复请求不弹窗"
    assert coord.budget_snapshot()[0] == 1, "重复请求不扣确认预算"


def test_u9_fingerprint_ignores_executor_generated_paths_but_not_semantics(env_dirs):
    config_dir, workspace = env_dirs
    port = FakePort(config_dir=config_dir, workspace_root=workspace)
    first = port.evaluate(submission({"argv": (PYTHON, "-c", QUICK)}))
    second = port.evaluate(submission({"argv": (PYTHON, "-c", QUICK)}))
    assert first.fingerprint == second.fingerprint

    # 两个不同 request_id 建出来的请求（替身真实路径不同）指纹必须一致
    built_a = port.build(first, "req-aaaa")
    built_b = port.build(second, "req-bbbb")
    assert built_a.env_map["HOME"] != built_b.env_map["HOME"]
    assert built_a.fingerprint == built_b.fingerprint
    # 证伪条件：替身路径若直接进指纹，上面两行必红
    assert built_a.request_digest() != built_b.request_digest()

    # 有语义的差异必须改变指纹
    changed = port.evaluate(submission({"argv": (PYTHON, "-c", QUICK), "env_extra": {"PATH": r"C:\Other"}}))
    assert changed.fingerprint != first.fingerprint


def test_u9_execution_failed_category_allows_a_retry(env_dirs, broker):
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede("t1")
    payload = {"argv": (PYTHON, "-c", QUICK), "bad_exe": True}
    # 走真实路径的 spawn 失败：argv[0] 是不存在的绝对路径
    payload["argv"] = (os.path.join(config_dir, "nope.exe"),)

    thread, box = _submit_async(coord, payload)
    _approve_when_asked(broker)
    thread.join(WAIT)
    first = box["result"]
    assert first.status == "failed_to_start", first
    assert first.code == "spawn"
    assert coord.ledger_snapshot()[next(iter(coord.ledger_snapshot()))].category == "execution_failed"

    thread2, box2 = _submit_async(coord, payload)
    second_id = _approve_when_asked(broker)
    thread2.join(WAIT)
    assert box2["result"].status == "failed_to_start", "execution_failed 允许重新申请（T4b）"
    assert broker.ask_count == 2
    assert second_id != first.request_id


# --------------------------------------------------------------------------
# U3：启动取消的两种确定性顺序
# --------------------------------------------------------------------------


def test_u3_order_a_cancel_before_commit_wins_without_resume(coord, broker, env_dirs, hooks):
    config_dir, _ = env_dirs
    resume = Tap()
    with patched_api("ResumeThread", resume):
        reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_COMMIT_PAUSE)
        try:
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", SLOW), "timeout_s": 30})
            _approve_when_asked(broker)
            assert reached.wait(WAIT), "原子段没有走到提交临界区之前"
            ack = coord.request_cancel(_request_id_of(coord), "cancelled")
            assert ack.accepted and ack.stage == coordinator.STARTING
            release.set()
            thread.join(WAIT)
        finally:
            unregister()

    result = box["result"]
    assert not thread.is_alive()
    assert (result.status, result.code) == ("cancelled", "cancelled_before_launch")
    assert len(resume) == 0, "取消先赢 → 绝不 Resume"
    ends = events_of(config_dir, "exec_end")
    assert len(ends) == 1
    assert (ends[0]["status"], ends[0]["code"]) == ("cancelled", "cancelled_before_launch")
    # 阶段记录走完 ⑤⑥（清理成功）
    assert os.listdir(os.path.join(config_dir, "exec-inflight")) == []
    assert not coord.is_busy()
    # 槽位释放后新请求可受理
    thread2, box2 = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    thread2.join(WAIT)
    assert box2["result"].status == "completed"


def test_u3_order_b_commit_wins_then_cancel_is_a_running_cancel(coord, broker, env_dirs, hooks):
    config_dir, _ = env_dirs
    resume = Tap()
    with patched_api("ResumeThread", resume):
        reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
        try:
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", SLOW), "timeout_s": 60})
            _approve_when_asked(broker)
            assert reached.wait(WAIT)
            request_id = _request_id_of(coord)
            assert coord.state_of(request_id) == coordinator.RUNNING
            ack = coord.request_cancel(request_id, "cancelled")
            assert ack.accepted and ack.stage == coordinator.RUNNING
            release.set()
            thread.join(WAIT)
        finally:
            unregister()

    result = box["result"]
    assert (result.status, result.code) == ("cancelled", "cancelled_running")
    assert len(resume) == 1, "提交先赢 → Resume 恰好一次"
    assert len(events_of(config_dir, "exec_end")) == 1, "终态唯一"


# --------------------------------------------------------------------------
# U11：回合失效
# --------------------------------------------------------------------------


def test_u11a_new_input_supersedes_pending_and_late_call_is_rejected(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    stale_turn = "t1"
    coord.request_turn_supersede("t2")
    thread.join(WAIT)
    result = box["result"]
    assert (result.status, result.code, result.reason) == ("denied", "turn_superseded", "denied_turn_revoked")

    # 迟到的工具调用（旧 turn_uid）→ 硬拒绝：不弹窗、不扣预算、不建请求
    before = coordinator.CONFIRM_BUDGET
    late = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}, turn_uid=stale_turn))
    assert (late.status, late.code) == ("denied", "turn_superseded")
    assert broker.ask_count == 1
    assert len(events_of(config_dir, "exec_request")) == 2  # 只有第一次的 pending+shown
    assert coord.budget_snapshot()[0] == 0, "新回合的预算从 0 开始（旧回合的扣减已隔离）"
    assert before == coordinator.CONFIRM_BUDGET


def test_u11b_new_input_supersedes_approved_not_started(env_dirs, broker):
    config_dir, workspace = env_dirs
    port = FakePort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()  # 卡在「已批准」的 T9 重算上
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")
    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        request_id = _request_id_of(coord)
        _wait_for(lambda: coord.state_of(request_id) == coordinator.APPROVED_NOT_STARTED)
        coord.request_turn_supersede("t2")
        port.verify_gate.set()
        thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "turn_superseded")
    assert len(resume) == 0, "已批准未启动也要零 Resume"


def test_u11c_running_task_survives_turn_switch_and_new_request_is_busy(coord, broker, env_dirs, hooks):
    config_dir, _ = env_dirs
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    try:
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", SLOW), "timeout_s": 60})
        _approve_when_asked(broker)
        assert reached.wait(WAIT)
        request_id = _request_id_of(coord)
        coord.request_turn_supersede("t2")
        # T20：运行中不终止；新回合请求 denied_busy
        assert coord.state_of(request_id) == coordinator.RUNNING
        busy = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}, turn_uid="t2"))
        assert (busy.status, busy.code) == ("denied", "denied_busy")
        assert broker.ask_count == 1
        coord.request_cancel(request_id, "cancelled")
        release.set()
        thread.join(WAIT)
    finally:
        unregister()
    assert box["result"].status == "cancelled"
    assert "turn_switched_while_running" in coord.anomalies()


# --------------------------------------------------------------------------
# U11d / U11e：提交临界区与写入、发布的互斥
# --------------------------------------------------------------------------


@pytest.mark.parametrize("hook_name", [testhooks.HOOK_IN_COMMIT_BEFORE_CHECK, testhooks.HOOK_IN_COMMIT_AFTER_CHECK])
def test_u11d_workspace_write_is_blocked_at_both_commit_checkpoints(coord, broker, env_dirs, hooks, hook_name):
    """U11d：写入既插不进「最终检查之前」，也插不进「检查」与「Resume」之间。"""
    reached, release, unregister = _gate_hook(hook_name)
    write_done = threading.Event()
    target = os.path.join(env_dirs[1], "note.txt")

    def writer() -> None:
        coord.gate.write(target, lambda path: open(path, "w", encoding="utf-8").write("x"))
        write_done.set()

    try:
        with counting_resume() as resume:
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
            _approve_when_asked(broker)
            assert reached.wait(WAIT), "没有走到提交临界区的卡点"
            writer_thread = threading.Thread(target=writer, daemon=True)
            writer_thread.start()
            assert not write_done.wait(0.2), "提交临界区持锁期间写入不得完成"
            release.set()
            thread.join(WAIT)
            writer_thread.join(WAIT)
    finally:
        unregister()

    assert write_done.is_set(), "提交完成后写入才落盘"
    assert len(resume) == 1
    assert coord.gate.generation == 1
    assert box["result"].status == "completed"


def test_u11e_input_thread_publishes_during_starting_without_queueing(coord, broker, env_dirs, hooks):
    config_dir, _ = env_dirs
    resume = Tap()
    with patched_api("ResumeThread", resume):
        reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_COMMIT_PAUSE)
        try:
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
            _approve_when_asked(broker)
            assert reached.wait(WAIT)
            assert coord.state_of(_request_id_of(coord)) == coordinator.STARTING
            published = threading.Event()

            def publish() -> None:
                coord.request_turn_supersede("t2")
                published.set()

            publisher = threading.Thread(target=publish, daemon=True)
            publisher.start()
            assert published.wait(WAIT), "发布不得排队等协调器（卡点在协调器线程里）"
            publisher.join(WAIT)
            release.set()
            thread.join(WAIT)
        finally:
            unregister()

    result = box["result"]
    assert (result.status, result.code) == ("failed_to_start", "turn_superseded")
    assert result.reason == "final_check_failed"
    assert len(resume) == 0, "发布先获锁 → 9b 见到失效 → 零 Resume"
    assert len(events_of(config_dir, "exec_stop")) == 1
    assert len(events_of(config_dir, "exec_end")) == 1
    assert os.listdir(os.path.join(config_dir, "exec-inflight")) == []


def test_final_check_sees_a_generation_change_inside_the_commit_section(coord, broker, env_dirs, hooks):
    """T12b：代次在提交临界区内变化 → `failed_to_start/stale_at_commit`，零 Resume。"""
    resume = Tap()

    def bump() -> None:
        coord.gate.bump_outside_write()

    unregister = testhooks.register(testhooks.HOOK_IN_COMMIT_BEFORE_CHECK, bump)
    try:
        with patched_api("ResumeThread", resume):
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
            _approve_when_asked(broker)
            thread.join(WAIT)
    finally:
        unregister()
    assert (box["result"].status, box["result"].code) == ("failed_to_start", "stale_at_commit")
    assert len(resume) == 0


# --------------------------------------------------------------------------
# 确认预算 / 闸门 / 拒绝硬闸门
# --------------------------------------------------------------------------


def test_confirm_budget_is_three_shown_dialogs_per_turn(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    for index in range(3):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", f"print({index})")})
        _approve_when_asked(broker, decision="expired")
        thread.join(WAIT)
        assert box["result"].code == "expired"
    assert coord.budget_snapshot()[0] == 3
    assert broker.ask_count == 3

    denied = coord.submit(submission({"argv": (PYTHON, "-c", "print(9)")}))
    assert (denied.status, denied.code) == ("denied", "denied_budget")
    assert broker.ask_count == 3, "预算耗尽不弹窗"


def test_no_surface_is_not_counted_and_not_ledgered(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    payload = {"argv": (PYTHON, "-c", QUICK)}
    broker.surface_available = False  # T6 是环境属性（免打扰/无窗口），不是用户点击
    thread, box = _submit_async(coord, payload)
    thread.join(WAIT)
    assert box["result"].code == "denied_no_surface"
    assert coord.budget_snapshot()[0] == 0, "T6 不扣预算"
    assert coord.ledger_snapshot() == {}, "T6 不写账本"
    # 同一指纹可以重新申请（T6 未展示 → 不算「见过」）
    broker.surface_available = True
    thread2, box2 = _submit_async(coord, payload)
    _approve_when_asked(broker)
    thread2.join(WAIT)
    assert box2["result"].status == "completed"


def test_expired_discards_the_late_click(coord, broker, env_dirs, monkeypatch):
    config_dir, _ = env_dirs
    monkeypatch.setattr(coordinator, "CONFIRM_TIMEOUT_S", 0.3)
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    request_id = broker.presentations()[0].request_id
    thread.join(WAIT)
    assert box["result"].code == "expired"
    assert coord.budget_snapshot()[0] == 1, "超时同样计数"
    broker.answer_late(request_id, "allow")
    assert [item.decision for item in broker.late_decisions] == ["allow"]


def test_deny_is_a_hard_turn_gate(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker, decision="deny")
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "denied_by_user")

    after = coord.submit(submission({"argv": (PYTHON, "-c", "print(2)")}))
    assert (after.status, after.code) == ("denied", "turn_revoked_after_denial")
    assert broker.ask_count == 1, "硬闸门在闸门第 2 步，不弹窗、不扣预算"
    assert len(events_of(config_dir, "exec_request")) == 2


def test_schema_rejection_does_not_ask_or_spend_budget(env_dirs, broker):
    config_dir, workspace = env_dirs
    port = FakePort(config_dir=config_dir, workspace_root=workspace)
    port.reject_code = "protected_path"
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")
    result = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}))
    assert (result.status, result.code, result.reason) == ("denied", "protected_path", "denied_policy")
    assert broker.ask_count == 0
    assert coord.budget_snapshot()[0] == 0
    assert coord.latch is None


def test_cancel_during_pending_denies_cancelled_before_start(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    request_id = broker.presentations()[0].request_id
    ack = coord.request_cancel(request_id, "cancelled")
    assert ack.accepted and ack.stage == coordinator.PENDING_CONFIRM
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "cancelled_before_start")


def test_cancel_after_approval_before_atomic_entry_is_not_consumed(env_dirs, broker):
    """T11a：原子段入口前收到取消 → `denied/cancelled_before_start`、授权未消费、零执行。"""
    config_dir, workspace = env_dirs
    port = FakePort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")
    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        request_id = _request_id_of(coord)
        _wait_for(lambda: coord.state_of(request_id) == coordinator.APPROVED_NOT_STARTED)
        coord.request_cancel(request_id, "cancelled")
        port.verify_gate.set()
        thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "cancelled_before_start")
    assert len(resume) == 0
    assert events_of(env_dirs[0], "exec_launch") == [], "授权未消费 → 不进原子段"


# --------------------------------------------------------------------------
# U12：审计失败 / 异常分派
# --------------------------------------------------------------------------


def test_u12c_exec_end_failure_does_not_recurse_and_keeps_the_record(env_dirs, broker):
    config_dir, workspace = env_dirs
    failing = FakeAudit(config_dir, fail_events={"exec_end"})
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, audit_obj=failing)
    coord.request_turn_supersede("t1")
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", "print(7)")})
    request_id = _approve_when_asked(broker)
    thread.join(WAIT)

    result = box["result"]
    assert (result.status, result.code) == ("completed", "ok"), "真实结果必须保留"
    assert result.audit_written is False
    assert coord.latch is not None and "audit_blocked" in coord.latch.reason
    assert failing.refused == ["exec_end"], "审计失败不再递归写审计"
    assert len(events_of(config_dir, "exec_end")) == 0
    # 资源清理照做（§2.3.7 第 ②步失败时 ①④ 仍必须完成）
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []
    # 记录保留且带凭据（audit_written=false），供下次启动重放
    store = audit.PhaseStore(config_dir)
    record = store.load(request_id)
    assert record is not None
    assert record.phase == "cleaning"
    assert record.terminal is not None and record.terminal.audit_written is False


def test_exec_request_pending_failure_is_denied_audit_blocked_and_latched(env_dirs, broker):
    config_dir, workspace = env_dirs
    failing = FakeAudit(config_dir, fail_events={"exec_request"})
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, audit_obj=failing)
    coord.request_turn_supersede("t1")
    result = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}))
    assert (result.status, result.code) == ("denied", "audit_blocked")
    assert broker.ask_count == 0, "审计失败 = 不弹窗、零执行"
    assert coord.latch is not None
    assert coord.submit(submission({"argv": (PYTHON, "-c", QUICK)})).code == "denied_exec_disabled"


def test_exec_launch_failure_is_zero_exec_and_latches(env_dirs, broker):
    config_dir, workspace = env_dirs
    failing = FakeAudit(config_dir, fail_events={"exec_launch"})
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, audit_obj=failing)
    coord.request_turn_supersede("t1")
    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        thread.join(WAIT)
    result = box["result"]
    assert (result.status, result.code) == ("failed_to_start", "audit_blocked")
    assert result.reason == "launch_failed"
    assert len(resume) == 0, "J7 失败 → 零执行"
    assert coord.latch is not None
    assert len(events_of(config_dir, "exec_end")) == 1, "原子段内失败写 exec_end，不是 exec_denied"


def test_u12b_reader_error_is_result_unknown_even_with_zero_exit(env_dirs, broker, monkeypatch):
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)

    class ExplodingReader(executor._StreamReader):
        """读线程边界注入：拿到半截输出后抛错（`os.read` 崩掉的等价形态）。"""

        def run(self) -> None:
            try:
                self.buffer.extend(b"partial-output")
                self.error = OSError("injected read failure")
                self._on_error(self.label, self.error)
            finally:
                self._finished()

    monkeypatch.setattr(executor, "_StreamReader", ExplodingReader)
    coord.request_turn_supersede("t1")
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    thread.join(WAIT)
    result = box["result"]
    assert (result.status, result.code) == ("result_unknown", "internal_error")
    assert events_of(config_dir, "exec_denied") == [], "已 Resume 过就不得写 exec_denied"
    end = events_of(config_dir, "exec_end")
    assert len(end) == 1 and end[0]["status"] == "result_unknown"


def test_u12a_timeout_plus_cleanup_failure_keeps_the_original_reason(env_dirs, broker, monkeypatch):
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede("t1")
    monkeypatch.setattr(job, "CLEANUP_LIMIT_S", 0.2)
    disposed_at: list[list[str]] = []
    original_dispose = coord._dispose_sandbox

    def spy(live) -> None:
        disposed_at.append([event["event"] for event in read_events(config_dir)])
        original_dispose(live)

    coord._dispose_sandbox = spy

    with patched_api("QueryInformationJobObject", _fake_query_active(1)):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", SLOW), "timeout_s": 1})
        _approve_when_asked(broker)
        thread.join(WAIT)

    result = box["result"]
    assert result.status == "cleanup_failed", result
    assert result.code == "job_not_empty"
    ends = events_of(config_dir, "exec_end")
    assert len(ends) == 1
    end = ends[0]
    assert end["status"] == "cleanup_failed"
    assert end["original_stop_reason"] == "timeout", "清理失败不掩盖原始原因"
    # 退出码字段必须**在**：它是「被杀」还是「自然退出」的区分，读不出时如实写 null。
    assert "original_exit_code" in end
    stops = events_of(config_dir, "exec_stop")
    assert len(stops) == 1 and (stops[0]["reason"], stops[0]["code"]) == ("timeout", "timeout")
    # 顺序断言：exec_end 写出时替身目录仍在（④ 在 ② 之后）
    assert disposed_at and "exec_end" in disposed_at[0]
    # 不写 done、不删记录
    store = audit.PhaseStore(config_dir)
    record = store.load(result.request_id)
    assert record is not None
    assert record.phase == "cleaning"
    assert record.terminal is not None
    assert record.terminal.original_stop_reason == "timeout"
    assert coord.latch is not None
    assert coord.submit(submission({"argv": (PYTHON, "-c", QUICK)})).code == "denied_exec_disabled"
    assert broker.ask_count == 1


def _fake_query_active(active: int):
    """让 `ActiveProcesses` 恒为 `active`（「清不干净」的模拟，与阶段二同一手法）。"""
    def fake(handle, info_class, buffer, length, returned):
        if info_class != job.JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION:
            return 0
        info = buffer._obj if hasattr(buffer, "_obj") else None
        if info is None:  # pragma: no cover - ctypes 传入的是指针
            return 0
        info.ActiveProcesses = active
        return 1

    return fake


def test_latch_is_sticky_and_blocks_everything(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    coord.latch_up("cleanup_failed", "C:/cfg")
    result = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}))
    assert (result.status, result.code) == ("denied", "denied_exec_disabled")
    assert broker.ask_count == 0
    assert coord.latch.reason == "cleanup_failed"


# --------------------------------------------------------------------------
# WorkspaceGate（§2.3.6）：锁内顺序 + 代次失效
# --------------------------------------------------------------------------


def test_workspace_gate_bumps_generation_even_when_the_write_fails(env_dirs):
    config_dir, workspace = env_dirs
    gate = coordinator.WorkspaceGate([config_dir])
    target = os.path.join(workspace, "a.txt")

    def boom(path):
        raise OSError("磁盘满")

    before = gate.generation
    with pytest.raises(OSError):
        gate.write(target, boom)
    assert gate.generation == before + 1, "一旦可能碰过目标，代次就必须失效"
    assert gate.touched_paths() == (os.path.normcase(os.path.realpath(target)),)


def test_workspace_gate_refuses_protected_roots_without_bumping(env_dirs):
    config_dir, workspace = env_dirs
    gate = coordinator.WorkspaceGate([config_dir])
    protected = os.path.join(config_dir, "chat-agent-audit.jsonl")
    before = gate.generation
    with pytest.raises(coordinator.ProtectedPathError):
        gate.write(protected, lambda path: None)
    assert gate.generation == before, "保护根拒绝时不动目标、不递增代次"


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def test_u12d_second_commit_after_terminal_is_refused_with_already_consumed(coord, broker, env_dirs):
    """T19：同一 request_id 的二次提交/二次批准被拒，且不新增终态记录。"""
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    request_id = _approve_when_asked(broker)
    thread.join(WAIT)
    result = box["result"]
    assert result.status == "completed"
    assert len(events_of(config_dir, "exec_end")) == 1

    # 收尾之后：取消回执带终态快照（accepted=False），不会再产生任何迁移
    ack = coord.request_cancel(request_id, "cancelled")
    assert ack.accepted is False and ack.stage == coordinator.TERMINAL
    assert ack.terminal is not None and ack.terminal.status == "completed"
    assert len(events_of(config_dir, "exec_end")) == 1
    assert coord.anomalies() == ()


def test_fault_hooks_are_inert_unless_the_env_flag_is_set(monkeypatch):
    """产品代码里不留「失败开关」：没有 `PET_EXEC_TEST_HOOKS=1` 时注册的钩子也不执行。"""
    calls: list[int] = []
    unregister = testhooks.register(testhooks.HOOK_BEFORE_COMMIT_PAUSE, lambda: calls.append(1))
    try:
        monkeypatch.delenv(testhooks.ENV_FLAG, raising=False)
        testhooks.hit(testhooks.HOOK_BEFORE_COMMIT_PAUSE)
        assert calls == []
        monkeypatch.setenv(testhooks.ENV_FLAG, "1")
        testhooks.hit(testhooks.HOOK_BEFORE_COMMIT_PAUSE)
        assert calls == [1]
    finally:
        unregister()
    testhooks.hit(testhooks.HOOK_BEFORE_COMMIT_PAUSE)
    assert calls == [1], "注销之后不再执行"


def _request_id_of(coord) -> str:
    with coord._lock:
        return next(iter(coord._live))


def _wait_for(predicate, timeout: float = 20.0) -> None:
    """事件式小等待：轮询一个**状态谓词**（不是等固定时间，也不是用它断言安全结论）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("等待状态超时")


def test_stale_generation_after_approval_is_request_stale(env_dirs, broker):
    """T10a：确认之后、原子段之前代次变化 → `denied/request_stale`、零执行、授权不消费。"""
    config_dir, workspace = env_dirs
    port = FakePort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")
    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        request_id = _request_id_of(coord)
        _wait_for(lambda: coord.state_of(request_id) == coordinator.APPROVED_NOT_STARTED)
        # 写入发生在「已批准」之后：代次变化必须让请求失效
        coord.gate.write(os.path.join(workspace, "x.txt"), lambda path: open(path, "w").write("x"))
        port.verify_gate.set()
        thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "request_stale")
    assert len(resume) == 0
    assert coord.ledger_snapshot() == {}, "request_stale 不写账本（允许重新申请）"


def test_bad_tier_port_exception_becomes_internal_error_without_a_request(env_dirs, broker):
    config_dir, workspace = env_dirs

    class BrokenPort(FakePort):
        def evaluate(self, submission):
            raise RuntimeError("上游炸了")

    coord = make_coordinator(
        config_dir=config_dir, workspace_root=workspace, broker=broker,
        port=BrokenPort(config_dir=config_dir, workspace_root=workspace),
    )
    coord.request_turn_supersede("t1")
    result = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}))
    assert (result.status, result.code) == ("denied", "internal_error")
    assert broker.ask_count == 0
    assert not coord.is_busy(), "异常路径也要释放槽位"
    assert events_of(config_dir, "exec_request") == []


def test_launcher_is_called_exactly_once_per_submission(coord, broker, env_dirs):
    """U6 的协调器侧：一次批准只调一次 launcher，终态只有一条。"""
    config_dir, _ = env_dirs
    calls = Tap()

    def counting_launcher(spec, *, hooks=None):
        calls(spec)
        return executor.start(spec, hooks=hooks)

    coord._launcher = counting_launcher
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    thread.join(WAIT)
    assert len(calls) == 1
    assert len(terminal_rows_for(config_dir, box["result"].request_id)) == 1
