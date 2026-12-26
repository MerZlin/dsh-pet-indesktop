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
import uuid

import pytest

from pet import platform_facts
from pet.agent_exec import audit, confirm, coordinator, executor, job, observe, testhooks
from pet.agent_exec.policy import CapabilityTier
from pet.agent_exec.schema import RequestRejected
from tests.agent_exec_harness import (
    PYTHON,
    QUICK,
    SLOW,
    DecisionFailingAudit,
    FakeAudit,
    FakePort,
    GatedPort,
    Tap,
    events_of,
    make_coordinator,
    patched_api,
    read_events,
    run_in_thread,
    submission,
    terminal_rows_for,
    thread_is_inside,
)

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")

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
    """顺序 B：提交先赢 → 取消按运行中处理。

    `ResumeThread` 用**真实**内核调用（`counting_resume` 只是先记账再转调），所以这里
    的 `cancelled_running` 是「一个真的跑起来的进程被杀掉」的结果，不是「Resume 被替身
    挡掉、进程还挂着」的假象。
    """
    config_dir, _ = env_dirs
    with counting_resume() as resume:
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
    assert len(resume) == 1, "提交先赢 → 真实 ResumeThread 恰好一次"
    assert len(events_of(config_dir, "exec_end")) == 1, "终态唯一"
    assert coord.latch is None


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
    """U11d：写入既插不进「最终检查之前」，也插不进「检查」与「Resume」之间。

    「写入没完成」只有在**证明写者已经到位**时才是证据：只等 0.2s 也可能是写线程还没被
    调度。这里用帧栈证明写线程此刻正卡在 `WorkspaceGate.write` 里（在锁上等），再断言
    它在提交临界区结束前不可能完成。
    """
    reached, release, unregister = _gate_hook(hook_name)
    write_done = threading.Event()
    entered = threading.Event()
    target = os.path.join(env_dirs[1], "note.txt")

    def writer() -> None:
        entered.set()
        coord.gate.write(target, lambda path: open(path, "w", encoding="utf-8").write("x"))
        write_done.set()

    try:
        with counting_resume() as resume:
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
            _approve_when_asked(broker)
            assert reached.wait(WAIT), "没有走到提交临界区的卡点"
            writer_thread = threading.Thread(target=writer, daemon=True)
            writer_thread.start()
            assert entered.wait(WAIT), "写线程没启动"
            assert thread_is_inside(writer_thread, "write"), "写线程没在 gate 锁上等（测试前提不成立）"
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
    """U12b：读线程异常 → `result_unknown`，且**退出码照实报**。

    两条必须分开看：① 读线程在根进程退出之前就崩 → 停止原因抢在退出码读取之前，
    `exit_code` 只能如实写 `None`（不许把「我们杀的那个退出码」当程序结论，§2.7.4 末段）；
    ② 根进程**真的以 0 退出**、退出码确实读到了 → 仍然不许判 `completed`
    （见下面 `test_u12b_a_real_zero_exit_code_is_still_not_completed`）。
    """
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
    assert result.exit_code is None, "抢在退出码读取之前停下 → 不许报一个没读到的退出码"
    assert events_of(config_dir, "exec_denied") == [], "已 Resume 过就不得写 exec_denied"
    end = events_of(config_dir, "exec_end")
    assert len(end) == 1 and end[0]["status"] == "result_unknown"
    assert end[0]["exit_code"] is None, "审计里的 exit_code 必须与结构化结果一致"


def test_u12b_a_real_zero_exit_code_is_still_not_completed(env_dirs, broker, monkeypatch):
    """根进程**确实以 0 退出**（退出码读到了）→ 读线程异常照样不许判 `completed`。

    构造：读线程把异常**记录下来但不发停止信号**，于是观测循环正常走完三条件、拿到真实
    退出码 0；`_collect_streams` 在收尾时看到读线程的异常 → `result_unknown`。
    """
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)

    class ErrorRecordingReader(executor._StreamReader):
        """记录异常但不通知停止：让「退出码已读到」与「输出不完整」同时成立。"""

        def run(self) -> None:
            try:
                while True:
                    available = job.pipe_available(self._fd)
                    if available is None:
                        break
                    if available:
                        os.read(self._fd, available)
                    else:
                        self._stopping.wait(0.005)
                self.eof = True
                self.error = OSError("injected read failure after EOF")
            finally:
                self._finished()

    monkeypatch.setattr(executor, "_StreamReader", ErrorRecordingReader)
    coord.request_turn_supersede("t1")
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    thread.join(WAIT)

    result = box["result"]
    assert result.exit_code == 0, f"子进程真实退出码是 0（实际 {result.exit_code}）"
    assert (result.status, result.code) == ("result_unknown", "internal_error"), (
        "退出码 0 也不许判 completed（完成判定三条件未成立）"
    )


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


def test_launcher_is_called_exactly_once_per_submission(coord, broker, env_dirs, hooks):
    """U6 的协调器侧：一次批准只调一次 launcher——包括**真二次提交**之后。"""
    config_dir, _ = env_dirs
    calls = Tap()

    def counting_launcher(spec, *, hooks=None):
        calls(spec)
        return executor.start(spec, hooks=hooks)

    coord._launcher = counting_launcher
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    try:
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        request_id = _approve_when_asked(broker)
        assert reached.wait(WAIT)
        # 真二次提交（不是「再打一次取消回执」）：launcher 调用次数必须还是 1
        second_thread, second_box = _second_commit(coord, _live_of(coord))
        second_thread.join(WAIT)
        release.set()
        thread.join(WAIT)
    finally:
        unregister()

    assert second_box["result"].status == "result_unknown"
    assert len(calls) == 1, "二次提交不许再启动一次"
    assert len(terminal_rows_for(config_dir, request_id)) == 1


# --------------------------------------------------------------------------
# 批准回执的验身（broker 违约：错 request_id / 错 digest）
# --------------------------------------------------------------------------


class _MisfeedingBroker(confirm.ManualConfirmBroker):
    """把回执的 `request_id` / `request_digest` 换掉再交回（broker 违约的构造手段）。

    真实 GUI 适配器的两种违约形态都在这里：串框（回执指向另一个请求）与「点了另一个
    快照的允许」（摘要属于另一份快照）。二者都必须被协调器拒绝。
    """

    def __init__(self, *, wrong_id: bool = False, wrong_digest: bool = False) -> None:
        super().__init__()
        self.wrong_id = wrong_id
        self.wrong_digest = wrong_digest

    def ask(self, presentation, *, request_digest, window, on_shown):
        decision = super().ask(
            presentation, request_digest=request_digest, window=window, on_shown=on_shown
        )
        request_id = "not-this-request" if self.wrong_id else decision.request_id
        digest = decision.request_digest
        if self.wrong_digest and decision.decision == confirm.DECISION_ALLOW:
            digest = "0" * 64
        return confirm.ConfirmDecision(request_id, decision.decision, digest)


def _misfeed_coord(env_dirs, broker):
    config_dir, workspace = env_dirs
    instance = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    instance.request_turn_supersede("t1")
    return instance


def test_approval_receipt_with_a_wrong_request_id_is_refused(env_dirs):
    """错 id 的回执不是批准：拒绝 + `exec_anomaly(decision_mismatch)`，零执行。"""
    config_dir = env_dirs[0]
    broker = _MisfeedingBroker(wrong_id=True)
    coord = _misfeed_coord(env_dirs, broker)
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    assert broker.answer(broker.presentations()[-1].request_id, "allow")
    thread.join(WAIT)

    result = box["result"]
    assert (result.status, result.code) == ("denied", "internal_error"), result
    assert "decision_mismatch" in coord.anomalies()
    assert events_of(config_dir, "exec_approved") == [], "不可信的回执不许产生批准"
    assert events_of(config_dir, "exec_launch") == []
    assert coord.latch is None, "broker 违约不是持久化失败，不该禁用执行"
    assert not coord.is_busy()
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []


def test_approval_receipt_with_a_wrong_digest_is_refused(env_dirs):
    """错摘要（回执绑到另一份快照）同样拒绝：一次性授权不能被挪到别的快照上。"""
    config_dir = env_dirs[0]
    broker = _MisfeedingBroker(wrong_digest=True)
    coord = _misfeed_coord(env_dirs, broker)
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    assert broker.answer(broker.presentations()[-1].request_id, "allow")
    thread.join(WAIT)

    result = box["result"]
    assert (result.status, result.code) == ("denied", "internal_error"), result
    assert "decision_mismatch" in coord.anomalies()
    assert events_of(config_dir, "exec_approved") == []
    assert events_of(config_dir, "exec_launch") == []


def test_a_deny_receipt_for_another_request_does_not_revoke_the_turn(env_dirs):
    """错 id 的「拒绝」连拒绝都不算：不许撤回合（否则一次串框就冻掉整轮对话）。"""
    broker = _MisfeedingBroker(wrong_id=True)
    coord = _misfeed_coord(env_dirs, broker)
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    assert broker.answer(broker.presentations()[-1].request_id, "deny")
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "internal_error")

    # 回执恢复正常之后，本回合仍然可以申请执行（撤销闸门没被误置）
    broker.wrong_id = False
    thread2, box2 = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    thread2.join(WAIT)
    assert box2["result"].status == "completed", box2["result"]
    assert coord.turn_uid == "t1"


# --------------------------------------------------------------------------
# fail-closed（§2.5.6）：审计写不出去就不启动；latch 拦已接纳请求、终止在跑任务
# --------------------------------------------------------------------------


def test_a_failed_consumed_audit_row_blocks_the_launch(env_dirs, broker):
    """T11 的消费审计写不出去 → 零执行（已批准也要拦），落 `failed_to_start/audit_blocked`。"""
    config_dir, workspace = env_dirs
    failing = DecisionFailingAudit(config_dir, fail_pairs={("exec_approved", "consumed")})
    coord = make_coordinator(
        config_dir=config_dir, workspace_root=workspace, broker=broker, audit_obj=failing
    )
    coord.request_turn_supersede("t1")
    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        thread.join(WAIT)

    result = box["result"]
    assert (result.status, result.code) == ("failed_to_start", "audit_blocked"), result
    assert len(resume) == 0, "消费审计写不出去 → 绝不 Resume"
    assert events_of(config_dir, "exec_launch") == []
    assert coord.latch is not None and "audit_blocked" in coord.latch.reason
    ends = events_of(config_dir, "exec_end")
    assert len(ends) == 1 and ends[0]["status"] == "failed_to_start"
    assert coord.submit(submission({"argv": (PYTHON, "-c", QUICK)})).code == "denied_exec_disabled"


def test_latch_set_while_a_task_is_running_terminates_it(coord, broker, env_dirs, hooks):
    """§2.5.6：禁用期间正在运行的任务按 T16 终止（不是悄悄让它跑完）。"""
    config_dir, _ = env_dirs
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    try:
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", SLOW), "timeout_s": 60})
        _approve_when_asked(broker)
        assert reached.wait(WAIT)
        assert coord.state_of(_request_id_of(coord)) == coordinator.RUNNING
        coord.latch_up("platform_unsupported", "C:/cfg")
        release.set()
        thread.join(WAIT)
    finally:
        unregister()

    result = box["result"]
    assert (result.status, result.code) == ("cancelled", "cancelled_running"), result
    assert coord.latch is not None and coord.latch.reason == "platform_unsupported"
    assert not coord.is_busy()
    assert len(events_of(config_dir, "exec_end")) == 1


def test_latch_up_between_approval_and_the_atomic_section_is_zero_resume(env_dirs, broker):
    """已批准、未启动的请求在原子段入口被 latch 拦下：`denied/denied_exec_disabled`、零 Resume。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")
    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        request_id = _request_id_of(coord)
        _wait_for(lambda: coord.state_of(request_id) == coordinator.APPROVED_NOT_STARTED)
        coord.latch_up("phase_record_failed", config_dir)  # 别处写失败导致禁用
        port.verify_gate.set()
        thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("denied", "denied_exec_disabled")
    assert len(resume) == 0
    assert events_of(config_dir, "exec_launch") == [], "授权不得被消费"


def test_the_commit_section_refuses_to_resume_once_the_feature_is_disabled(coord, broker, env_dirs, hooks):
    """提交临界区内看见 latch 也不 Resume（§2.5.6 的第三道闸，纵深防御）。

    这里直接置 `_latch` 而不是调 `latch_up()`：后者会同时发布取消意图，于是 9a 就先赢了，
    这条分支（9b 里的 latch 检查）反而测不到。
    """
    resume = Tap()

    def disable() -> None:
        coord._latch = coordinator.ExecLatch(reason="platform_unsupported", path="C:/cfg")

    unregister = testhooks.register(testhooks.HOOK_IN_COMMIT_BEFORE_CHECK, disable)
    try:
        with patched_api("ResumeThread", resume):
            thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
            _approve_when_asked(broker)
            thread.join(WAIT)
    finally:
        unregister()

    assert (box["result"].status, box["result"].code) == ("cancelled", "cancelled_before_launch")
    assert len(resume) == 0, "禁用之后一次 Resume 都不许有"


# --------------------------------------------------------------------------
# 单槽所有权（T1）：拒绝别的请求不许替它交还槽位
# --------------------------------------------------------------------------


def test_a_denied_second_request_does_not_release_the_first_requests_slot(coord, broker, env_dirs):
    """A 在待确认 + B 被 `denied_busy` 拒 → 槽仍然归 A，A 还能被批准并跑完。"""
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    first_id = broker.presentations()[-1].request_id

    second = coord.submit(submission({"argv": (PYTHON, "-c", "print(2)")}))
    assert (second.status, second.code) == ("denied", "denied_busy"), second
    assert coord.is_busy(), "T1 拒绝不许替别人交还单槽"
    assert coord.state_of(first_id) == coordinator.PENDING_CONFIRM
    assert broker.ask_count == 1, "被拒的请求不弹窗"

    assert broker.answer(first_id, "allow")
    thread.join(WAIT)
    assert box["result"].status == "completed", box["result"]
    assert not coord.is_busy()


# --------------------------------------------------------------------------
# T19：**真**二次提交（不是「打个取消回执」）
# --------------------------------------------------------------------------


def _live_of(coord):
    with coord._lock:
        return next(iter(coord._live.values()))


def _second_commit(coord, live):
    """拿同一个 `_Live` 再走一遍原子段 = T19 说的「二次提交」。"""
    context = coordinator._Context(attempt_id="attempt-second", submission=submission({}))
    return run_in_thread(lambda: coord._atomic_and_settle(context, live))


def test_u12d_a_real_second_commit_writes_no_second_terminal(coord, broker, env_dirs, hooks):
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    try:
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        request_id = _approve_when_asked(broker)
        assert reached.wait(WAIT)
        live = _live_of(coord)
        second_thread, second_box = _second_commit(coord, live)
        second_thread.join(WAIT)
        release.set()
        thread.join(WAIT)
    finally:
        unregister()

    assert box["result"].status == "completed", box["result"]
    assert second_box["result"].status == "result_unknown", "二次提交只回占位结果，不写终态"
    assert "already_consumed" in coord.anomalies()
    assert len(terminal_rows_for(env_dirs[0], request_id)) == 1, "同一 request_id 只许一条终态"
    assert len(events_of(env_dirs[0], "exec_end")) == 1


def _disturb(coord, request_id, kind):
    """在「第一次进入已消费授权」之后、收尾之前制造一次状态翻转。"""
    if kind == "cancel":
        coord.request_cancel(request_id, "cancelled")
    elif kind == "latch":
        coord.latch_up("audit_blocked", "/nowhere/audit")
    elif kind == "turn_switch":
        coord.request_turn_supersede("t2")
    else:  # pragma: no cover - 参数表有限
        raise AssertionError(kind)


@pytest.mark.parametrize(
    ("kind", "first_status"),
    [("cancel", "cancelled"), ("latch", "cancelled"), ("turn_switch", "completed")],
)
def test_a_repeated_atomic_entry_never_settles_the_first_entry(
    coord, broker, env_dirs, hooks, kind, first_status
):
    """归属守卫必须先于前置拒绝：取消 / latch / 回合切换之后的二次进入不许抢终态。

    旧版把「取消意图 → latch → 回合有效」三个前置拒绝放在 `live.consumed` 之前，于是
    二次进入会认领终态、写一条 `denied/<码>`、提前交还槽位；等第一次真的收尾时出口已被
    认领，**`exec_end` 就此丢失**，而任务还在跑时单槽已经被放走。
    """
    config_dir, _ = env_dirs
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    try:
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        request_id = _approve_when_asked(broker)
        assert reached.wait(WAIT), "第一次进入没有停在收尾前"
        live = _live_of(coord)
        _disturb(coord, request_id, kind)
        second_thread, second_box = _second_commit(coord, live)
        second_thread.join(WAIT)
        assert coord.is_busy(), "二次进入不许提前交还第一次的槽位"
        release.set()
        thread.join(WAIT)
    finally:
        unregister()

    second = second_box["result"]
    assert second.status == "result_unknown", f"二次进入只回占位结果：{second}"
    assert "already_consumed" in coord.anomalies()
    assert box["result"].status == first_status, box["result"]
    assert len(terminal_rows_for(config_dir, request_id)) == 1, "同一 request_id 只许一条终态"
    assert len(events_of(config_dir, "exec_end")) == 1, "二次进入不许吃掉第一次的 exec_end"
    assert not coord.is_busy()


class _StaleAtomicRecheckPort(GatedPort):
    """原子段第 2 步的重算先停住，放行后返回 stale 码；其余重算一律通过。

    序号（0 基）：批准后的一次 = 0，原子段第 2 步 = 1，二次进入的重算 = 2。
    只有序号能把「A 卡在锁外重算」这个窗口单独留出来。
    """

    stale_code = "stale_at_commit"

    def verify(self, request):
        index = len(self.verified)
        self.verified.append(request.request_id)
        if index == 1:
            self.verify_entered.set()
            assert self.verify_gate.wait(WAIT)
            return self.stale_code
        return None


@pytest.mark.parametrize("stale_code", ["stale_at_commit", "session_closed", "policy_changed"])
def test_a_failed_recheck_in_a_repeated_entry_never_settles_the_running_owner(
    env_dirs, broker, hooks, stale_code
):
    """第四种重入组合：**重算失败**的二次进入不许抢终态、不许提前交还槽位。

    与取消 / latch / 回合切换不同，这里的二次进入是在「授权还没被消费」时进的门：
    第一次进入 A 卡在锁外重算上，第二次进入 B 消费授权、Resume、真进程跑起来，A 的
    重算随后返回 stale。上一版 A 直接走 `_finish_denied` → `_claim_terminal` 成功，
    于是 B 收尾时出口已被认领（**真实执行没有 `exec_end`**），槽位也在 B 还在跑时被
    放走。归属判定与拒绝认领因此必须在同一把锁内一次决定（`_claim_denied`）。
    """
    config_dir, workspace = env_dirs
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    port = _StaleAtomicRecheckPort(config_dir=config_dir, workspace_root=workspace)
    port.stale_code = stale_code
    port.verify_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")
    try:
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        request_id = _approve_when_asked(broker)
        assert port.verify_entered.wait(WAIT), "第一次进入没有停在原子段的重算上"
        live = _live_of(coord)
        assert not live.consumed, "重算必须发生在消费授权之前"
        second_thread, second_box = _second_commit(coord, live)
        assert reached.wait(WAIT), "第二次进入没有真的跑起来"
        assert coord.is_busy() and not live.terminal_claimed
        port.verify_gate.set()  # A 的重算回来了：stale
        thread.join(WAIT)
        assert not thread.is_alive()
        assert box["result"].status == "result_unknown", f"过期重算只许回占位结果：{box['result']}"
        assert "already_consumed" in coord.anomalies()
        assert coord.is_busy(), "过期重算不许提前交还正在执行的槽位"
        assert terminal_rows_for(config_dir, request_id) == [], "过期重算不许抢走在途进入的终态"
        release.set()
        second_thread.join(WAIT)
        assert not second_thread.is_alive()
    finally:
        port.verify_gate.set()
        release.set()
        unregister()

    assert second_box["result"].status == "completed", second_box["result"]
    rows = terminal_rows_for(config_dir, request_id)
    assert len(rows) == 1 and rows[0]["event"] == "exec_end", "真实执行必须留下唯一一条 exec_end"
    assert len(events_of(config_dir, "exec_end")) == 1
    assert not coord.phases.exists(request_id), "收尾 ⑤/⑥ 必须走完"
    assert not coord.is_busy()


# --------------------------------------------------------------------------
# T9b 的两个窗口：构造期的新输入、重算之后消费授权之前的新输入
# --------------------------------------------------------------------------


def test_new_input_during_the_build_is_not_confirmed(env_dirs, broker):
    """`evaluate` / `build` 期间到达的新输入：不弹框、不写 T2、替身照样处置。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.build_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")

    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    assert port.build_entered.wait(WAIT), "没走到 build"
    coord.request_turn_supersede("t2")
    port.build_gate.set()
    thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("denied", "turn_superseded")
    assert broker.ask_count == 0, "旧回合的请求不许在新回合里弹确认框"
    assert events_of(config_dir, "exec_request") == [], "T2 还没发生就被拦下"
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == [], "建过的替身必须被处置"
    assert not coord.is_busy()


def test_new_input_between_the_recheck_and_the_authorization_consumption(env_dirs, broker):
    """重算在锁外跑过，期间到达的新输入必须在**消费授权之前**被看见。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    port.verify_gate_calls = {1}  # 批准后的重算放行，原子段第 2 步停住
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")

    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        assert port.verify_entered.wait(WAIT), "没有停在原子段的重算上"
        coord.request_turn_supersede("t2")
        port.verify_gate.set()
        thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("denied", "turn_superseded")
    assert len(resume) == 0
    assert [row["decision"] for row in events_of(config_dir, "exec_approved")] == ["allow"], (
        "授权不得被消费（`exec_approved{consumed}` 不该出现）"
    )


# --------------------------------------------------------------------------
# 回合隔离：旧回合的结果不许写进新回合的账本
# --------------------------------------------------------------------------


def test_a_finished_old_turn_task_does_not_pollute_the_new_turn_ledger(coord, broker, env_dirs, hooks):
    """T20 + 账本隔离：旧回合的任务在新回合里收尾 → 新回合账本仍为空，同指纹可执行。"""
    payload = {"argv": (PYTHON, "-c", QUICK)}
    reached, release, unregister = _gate_hook(hooks.HOOK_BEFORE_WAIT)
    try:
        thread, box = _submit_async(coord, payload)
        _approve_when_asked(broker)
        assert reached.wait(WAIT)
        request_id = _request_id_of(coord)
        coord.request_turn_supersede("t2")  # T20：运行中任务不终止、不迁移
        coord.request_cancel(request_id, "cancelled")
        release.set()
        thread.join(WAIT)
    finally:
        unregister()

    assert box["result"].status == "cancelled"
    assert coord.ledger_snapshot() == {}, "旧回合的 executed 不许写进新回合账本"

    thread2, box2 = _submit_async(coord, payload, turn_uid="t2")
    _approve_when_asked(broker)
    thread2.join(WAIT)
    assert box2["result"].status == "completed", "新回合里同指纹必须能执行（不是 duplicate_request）"
    assert broker.ask_count == 2


# --------------------------------------------------------------------------
# T5：展示即计数；T8：超时从实际展示起算
# --------------------------------------------------------------------------


def test_t5_books_the_shown_row_and_the_budget_at_display_time(coord, broker, env_dirs):
    """T5 的记账发生在展示那一刻，不是「用户答完之后补记」。"""
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    # 展示已经发生、答案还没投：这两件事此刻就必须成立
    _wait_for(lambda: coord.budget_snapshot()[0] == 1, timeout=5.0)
    _wait_for(
        lambda: [row["decision"] for row in events_of(config_dir, "exec_request")] == ["pending", "shown"],
        timeout=5.0,
    )
    broker.answer(broker.presentations()[-1].request_id, "allow")
    thread.join(WAIT)
    assert box["result"].status == "completed"


class _LateShowBroker(confirm.ManualConfirmBroker):
    """展示前先等一个事件（模拟「确认框还没挂上去」的真实排队）。"""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.show_gate = threading.Event()

    def ask(self, presentation, *, request_digest, window, on_shown):
        self.entered.set()
        self.show_gate.wait(WAIT)
        return super().ask(
            presentation, request_digest=request_digest, window=window, on_shown=on_shown
        )


def test_t8_the_confirmation_deadline_starts_when_the_dialog_is_shown(env_dirs, monkeypatch):
    """展示前的排队时间不许吃掉确认预算（deadline 从实际展示起算）。"""
    config_dir, workspace = env_dirs
    monkeypatch.setattr(coordinator, "CONFIRM_TIMEOUT_S", 0.2)
    broker = _LateShowBroker()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede("t1")

    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    assert broker.entered.wait(WAIT)
    time.sleep(0.35)  # 排队时间已经超过整个确认预算
    broker.show_gate.set()
    broker.wait_until_asked(after=0)
    request_id = broker.presentations()[-1].request_id
    assert broker.answer(request_id, "allow")
    thread.join(WAIT)

    assert box["result"].status == "completed", box["result"]
    assert coord.budget_snapshot()[0] == 1


# --------------------------------------------------------------------------
# T10b / T10c：会话切换、策略代次、应用退出
# --------------------------------------------------------------------------


def test_t10b_session_closed_from_verify_is_denied_session_closed(env_dirs, broker):
    """T10b：`verify` 交回 `session_closed` → `denied/session_closed`（不是 request_stale）。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    port.verify_gate_calls = {0}  # 停在批准后的那一次重算
    port.verify_code = "session_closed"
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")

    resume = Tap()
    with patched_api("ResumeThread", resume):
        thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
        _approve_when_asked(broker)
        assert port.verify_entered.wait(WAIT)
        port.verify_gate.set()
        thread.join(WAIT)

    result = box["result"]
    assert (result.status, result.code) == ("denied", "session_closed"), result
    assert result.reason == "denied_turn_revoked"
    assert len(resume) == 0


def test_t10b_policy_changed_from_verify_is_denied_policy_changed(env_dirs, broker):
    """T10b 的另一半：策略代次变化 → `denied/policy_changed`。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    port.verify_gate_calls = {0}
    port.verify_code = "policy_changed"
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")

    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    _approve_when_asked(broker)
    assert port.verify_entered.wait(WAIT)
    port.verify_gate.set()
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "policy_changed")


def test_t10c_app_exit_while_pending_is_denied_app_exit(coord, broker, env_dirs):
    """T10c：应用退出 → `denied/app_exit`（不是 `cancelled_before_start`），零执行。"""
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    request_id = broker.presentations()[-1].request_id
    ack = coord.request_cancel(request_id, "app_exit")
    assert ack.accepted and ack.stage == coordinator.PENDING_CONFIRM
    thread.join(WAIT)

    result = box["result"]
    assert (result.status, result.code, result.reason) == ("denied", "app_exit", "app_exit"), result
    assert events_of(config_dir, "exec_denied")[-1]["code"] == "app_exit"
    categories = {entry.category for entry in coord.ledger_snapshot().values()}
    assert "cancelled_before_exec" not in categories, "应用退出不是用户取消，不许记进取消族账本"
    assert events_of(config_dir, "exec_launch") == []


# --------------------------------------------------------------------------
# 拒绝路径的收尾：替身目录处置 / WorkspaceGate 的诊断与回合复位 / 审计脱敏
# --------------------------------------------------------------------------


def test_a_denied_request_disposes_its_sandbox(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")), "T2 之后替身目录已存在"
    broker.answer(broker.presentations()[-1].request_id, "expired")
    thread.join(WAIT)
    assert box["result"].code == "expired"
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == [], "拒绝路径也要处置替身"


def test_workspace_gate_reports_write_failures_and_forgets_touched_paths_per_turn(env_dirs):
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace)
    coord.request_turn_supersede("t1")
    target = os.path.join(workspace, "b.txt")

    def boom(path):
        raise OSError("磁盘满")

    with pytest.raises(OSError):
        coord.gate.write(target, boom)
    assert "write_failed_gen_bumped" in coord.anomalies(), "写失败必须留下诊断（旧版这段是死代码）"
    assert coord.gate.touched_paths() != ()

    coord.request_turn_supersede("t2")
    assert coord.gate.touched_paths() == (), "回合切换清空触及集合"
    assert coord.gate.generation == 1, "代次不清（时序防护跨回合有效）"


def test_audit_rows_never_carry_absolute_paths(env_dirs, broker):
    """§2.5.3/§2.5.4：`argv_display` / `cwd` 里的路径一律相对化。"""
    import pathlib

    config_dir, workspace = env_dirs
    script = os.path.join(workspace, "hello.py")
    pathlib.Path(script).write_text("print(1)", encoding="utf-8")
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede("t1")

    thread, box = _submit_async(coord, {"argv": (PYTHON, script)})
    _approve_when_asked(broker)
    thread.join(WAIT)
    assert box["result"].status == "completed", box["result"]

    row = events_of(config_dir, "exec_request")[0]
    assert row["argv_display"][1] == "<workspace>/hello.py", row["argv_display"]
    assert row["cwd"].startswith(("<workspace>", "<config>", "<home>")), row["cwd"]
    assert not os.path.isabs(row["cwd"])


# --------------------------------------------------------------------------
# 异常分派的所有权（§2.3.7 + T1）：只许收自己的尾
# --------------------------------------------------------------------------


def test_an_exception_on_a_busy_second_request_never_settles_the_pending_first(coord, broker, env_dirs):
    """A 待确认时 B 的异常分派必须按 `attempt_id` 认自己的 live，绝不碰 A。

    旧版按 `turn_uid` 找 live：A 与 B 同回合，于是 B 的异常分派找到 A，替 A 写终态、
    删 A 的 live、交还 A 的槽位——A 连批准都还没拿到就被判了刑。
    """
    config_dir, _ = env_dirs
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked()
    first_id = broker.presentations()[-1].request_id
    assert coord.state_of(first_id) == coordinator.PENDING_CONFIRM

    stranger = coordinator._Context(
        attempt_id=uuid.uuid4().hex,
        submission=submission({"argv": (PYTHON, "-c", "print(2)")}),
    )
    result = coord._dispatch_exception(stranger, RuntimeError("B 的拒绝审计炸了"))

    assert (result.status, result.code) == ("denied", "internal_error"), result
    assert result.request_id is None, "B 没有请求可认领"
    assert coord.state_of(first_id) == coordinator.PENDING_CONFIRM, "分派不许替 A 写终态"
    assert coord.is_busy(), "单槽仍归 A"
    assert terminal_rows_for(config_dir, first_id) == [], "A 一条终态都不该有"
    denied = events_of(config_dir, "exec_denied")
    assert len(denied) == 1 and denied[0]["attempt_id"] == stranger.attempt_id

    assert broker.answer(first_id, "allow")
    thread.join(WAIT)
    assert box["result"].status == "completed", box["result"]
    assert len(terminal_rows_for(config_dir, first_id)) == 1


def test_a_session_id_with_a_lone_surrogate_still_writes_a_readable_audit_row(env_dirs, broker):
    """孤立代理字符只许被规范化，不许让审计写入自己抛 `UnicodeEncodeError`。

    `json.dumps(ensure_ascii=False)` 原样保留 `"\\ud800"`，随后的 `.encode("utf-8")`
    抛的不是 `AuditWriteError`，于是 fail-closed 兜不住它：整条提交路径会异常穿透。
    """
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede("t1")
    polluted = coordinator.Submission(
        turn_uid="t1",
        session_id="s1\ud800",
        character="pet",
        payload={"argv": (PYTHON, "-c", QUICK)},
    )

    thread, box = run_in_thread(lambda: coord.submit(polluted))
    _approve_when_asked(broker)
    thread.join(WAIT)

    assert box["result"].status == "completed", box["result"]
    rows = read_events(config_dir)  # 读不出来就是落盘面留下了非法 UTF-8
    assert rows
    for row in rows:
        assert row["session_id"] == "s1\ufffd", row["session_id"]
    assert not audit.PhaseStore(config_dir).exists(box["result"].request_id), "记录已按规则删掉"


# --------------------------------------------------------------------------
# build 的事务契约：建完替身才失败，拒绝路径照样处置
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rejection", "code"),
    [("reject", "protected_path"), ("boom", "internal_error")],
)
def test_a_build_that_dies_half_way_still_disposes_the_sandbox(env_dirs, broker, rejection, code):
    """`build` 建出替身目录之后才失败（拒绝或异常）→ 协调器按 `request_id` 清掉它。"""
    config_dir, workspace = env_dirs

    class HalfwayPort(FakePort):
        def build(self, candidate, request_id):
            super().build(candidate, request_id)  # 真实的副作用：替身目录已经建好
            if rejection == "reject":
                raise RequestRejected("protected_path", "算身份时发现目标落在保护根之下")
            raise RuntimeError("digest 计算炸了")

    port = HalfwayPort(config_dir=config_dir, workspace_root=workspace)
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t1")

    result = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}))

    assert (result.status, result.code) == ("denied", code), result
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == [], "半途失败留下的替身必须清掉"
    assert broker.ask_count == 0, "没有请求就不弹确认框"
    assert not coord.is_busy()
    assert events_of(config_dir, "exec_request") == [], "T2 的审计行不该出现"


# --------------------------------------------------------------------------
# 定时来源行（v3 §2.11-B1 / P1-1）：可信端给的来源行，模型文本进不来
# --------------------------------------------------------------------------


def _scheduled_submission(note: str, *, turn_uid: str = "sched-k1"):
    return coordinator.Submission(
        turn_uid=turn_uid,
        session_id="scheduler",
        character="0",
        payload={"argv": (PYTHON, "-c", QUICK)},
        origin=coordinator.ORIGIN_SCHEDULER,
        source_note=note,
    )


def test_p1_1_a_scheduled_request_shows_its_source_line(env_dirs, broker):
    """定时来源的卡必须能归因：任务标题 + 原定时刻进展示快照。"""
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    note = "定时任务「开会」（原定 2026-10-23 20:00）"
    thread, box = run_in_thread(lambda: coord.submit(_scheduled_submission(note)))
    broker.wait_until_asked(after=0)
    presentation = broker.presentations()[-1]
    assert presentation.source_lines == (note,)
    # 来源行不属于授权快照：digest 绑定不变，并且不进审计（审计只记请求字段）
    assert broker.answer(presentation.request_id, confirm.DECISION_DENY)
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "denied_by_user")
    assert all("source_note" not in event for event in read_events(config_dir))


def test_p1_1_a_user_turn_never_gets_the_source_line(coord, broker, env_dirs):
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked(after=0)
    assert broker.presentations()[-1].source_lines == ()
    assert broker.answer(broker.presentations()[-1].request_id, confirm.DECISION_DENY)
    thread.join(WAIT)


def test_p1_1_the_source_line_must_be_a_single_bounded_string():
    """来源行只能是**一行**、有上限：它不能假装成多段内容，也不能撑爆卡面。"""
    with pytest.raises(ValueError):
        coordinator.Submission(turn_uid="t1", source_note="第一行\n第二行")
    with pytest.raises(ValueError):
        coordinator.Submission(turn_uid="t1", source_note="x" * 401)
    with pytest.raises(TypeError):
        coordinator.Submission(turn_uid="t1", source_note=42)


# --------------------------------------------------------------------------
# P0-B：按**目标回合**的原子取消（`cancel_turn`）
# --------------------------------------------------------------------------
# 复审二轮阻断：助手「停止」以前是「先枚举在飞请求 → 再发布回合失效」两步。
#   - 两步之间进入 `_live` 的请求既不在枚举结果里，也受 T20「运行中不终止」保护 → 照跑（漏杀）；
#   - 第二步用的是「切换 user 来源的**当前**回合」，会把别的窗口的当前回合一起作废、连它
#     的待确认框一起关掉（误撤）。
# 契约只有一条：一个入口、**同一把锁内**先永久拒该回合的新提交、再登记该回合现有请求的
# 取消意图；锁外才通知 broker/handle。


def test_p0_b_cancel_turn_refuses_late_submissions_in_the_same_step(coord, broker, env_dirs):
    """既有请求被取消，并且该回合之后的新提交一律 `turn_superseded`（不弹卡、不占槽）。"""
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    broker.wait_until_asked(after=0)
    request_id = broker.presentations()[-1].request_id

    cancelled = coord.cancel_turn("t1")

    assert cancelled == (request_id,), f"目标回合的在飞请求没被取消：{cancelled}"
    thread.join(WAIT)
    # 它正卡在确认阶段：此刻「回合已撤销」与「取消意图」同时成立，`_apply_decision` 的既有
    # 顺序是回合先行（本次不动那段），所以终态码落 `turn_superseded`。要紧的是零执行。
    assert (box["result"].status, box["result"].code) == ("denied", "turn_superseded"), box["result"]
    rows = terminal_rows_for(env_dirs[0], request_id)
    assert len(rows) == 1 and rows[0]["status"] == "denied", f"必须恰好一条 denied 终态：{rows}"
    late = coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}))
    assert (late.status, late.code) == ("denied", "turn_superseded"), late
    assert broker.ask_count == 1, "被撤销的回合不许再弹确认框"
    assert not coord.is_busy(), "单槽必须随拒绝路径一起交还"


def test_p0_b_cancel_turn_after_approval_stops_before_launch(env_dirs, broker):
    """已批准、未启动（正卡在确认侧重算里）→ 取消意图在原子段入口先赢：零 Resume。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.verify_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t-approved")
    thread, box = run_in_thread(lambda: coord.submit(
        submission({"argv": (PYTHON, "-c", QUICK)}, turn_uid="t-approved")))
    try:
        _approve_when_asked(broker)
        _wait_for(
            lambda: coord.state_of(coord.in_flight_of_origin(coordinator.ORIGIN_USER)[0][0])
            == coordinator.APPROVED_NOT_STARTED)
        in_flight = coord.in_flight_of_origin(coordinator.ORIGIN_USER)
        cancelled = coord.cancel_turn("t-approved")
        assert cancelled == (in_flight[0][0],), cancelled
    finally:
        port.verify_gate.set()
        thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("denied", "cancelled_before_start"), box["result"]
    assert events_of(config_dir, "exec_end") == [], "没有启动过，就不许有 exec_end"


def test_p0_b_a_request_still_in_build_when_the_stop_lands_is_refused(env_dirs, broker):
    """停止那一刻它还没登记进 `_live`（正卡在 `build` 里）：照样硬拒、零执行、不弹卡。"""
    config_dir, workspace = env_dirs
    port = GatedPort(config_dir=config_dir, workspace_root=workspace)
    port.build_gate = threading.Event()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker, port=port)
    coord.request_turn_supersede("t-late")
    thread, box = run_in_thread(
        lambda: coord.submit(submission({"argv": (PYTHON, "-c", QUICK)}, turn_uid="t-late")))
    try:
        assert port.build_entered.wait(WAIT), "提交没有走到 build（用例没构造出窗口）"
        assert coord.in_flight_of_origin(coordinator.ORIGIN_USER) == (), "此刻它不该已经登记"

        assert coord.cancel_turn("t-late") == (), "还没登记的请求没有可取消的 id"
    finally:
        port.build_gate.set()
        thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("denied", "turn_superseded"), box["result"]
    assert broker.ask_count == 0, "被撤销的回合不许弹确认框"
    assert events_of(config_dir, "exec_request") == [], "T2 的 pending 审计行都不该出现"


def test_p0_b_cancel_turn_stops_a_running_request(coord, broker):
    """目标回合里**正在跑**的请求照样被取消（运行中的 handle 也要收到停止）。"""
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", SLOW), "timeout_s": 30})
    request_id = _approve_when_asked(broker)
    _wait_for(lambda: coord.state_of(request_id) == coordinator.RUNNING)
    started = time.monotonic()

    cancelled = coord.cancel_turn("t1")

    assert cancelled == (request_id,), cancelled
    thread.join(WAIT)
    elapsed = time.monotonic() - started
    assert (box["result"].status, box["result"].code) == ("cancelled", "cancelled_running"), box["result"]
    assert elapsed < 20, f"命令没有被真的停住（耗时 {elapsed:.1f}s，慢配方要睡 30s）"


def test_p0_b_cancel_turn_spares_another_turn_that_is_running(coord, broker):
    """别的回合（同一来源）正在跑的任务一条都不许碰——T20 的既有结论也不许被这个入口改写。"""
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    request_id = _approve_when_asked(broker)
    _wait_for(lambda: coord.state_of(request_id) == coordinator.RUNNING)
    coord.request_turn_supersede("t-other")  # 另一个窗口/回合成为当前回合（运行中不迁移）

    assert coord.cancel_turn("t-other") == (), "别的回合没有在飞请求，不该取消任何东西"
    thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("completed", "ok"), box["result"]
    assert coord.state_of(request_id) is None


@pytest.mark.parametrize(
    ("live_turn", "live_origin", "target_turn", "target_origin", "why"),
    [
        ("t-live", coordinator.ORIGIN_USER, "t-target", coordinator.ORIGIN_USER, "同一来源、别的回合"),
        ("occ-1", coordinator.ORIGIN_SCHEDULER, "occ-1", coordinator.ORIGIN_USER, "同一回合号、别的来源"),
    ],
)
def test_p0_b_cancel_turn_only_touches_the_target_origin_and_turn(
    env_dirs, broker, live_turn, live_origin, target_turn, target_origin, why
):
    """取消按 `(origin, turn_uid)` 精确匹配：卡还在、答案还能用、任务照旧跑完。"""
    config_dir, workspace = env_dirs
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede(live_turn, origin=live_origin)
    thread, box = run_in_thread(
        lambda: coord.submit(submission({"argv": (PYTHON, "-c", QUICK)},
                                        turn_uid=live_turn, origin=live_origin)))
    broker.wait_until_asked(after=0)
    request_id = broker.presentations()[-1].request_id

    assert coord.cancel_turn(target_turn, target_origin) == (), why
    assert broker.is_waiting(request_id), f"{why}：待确认请求被关掉了"
    assert broker.answer(request_id, "allow"), f"{why}：确认框已经不是可答状态"
    thread.join(WAIT)

    assert (box["result"].status, box["result"].code) == ("completed", "ok"), box["result"]


def test_p0_b_an_empty_turn_uid_cancels_nothing(coord, broker):
    """认不出回合就不取消：宁可让用户再点一次停止，也不许用"猜"来杀进程。"""
    thread, box = _submit_async(coord, {"argv": (PYTHON, "-c", QUICK)})
    request_id = _approve_when_asked(broker)
    _wait_for(lambda: coord.state_of(request_id) == coordinator.RUNNING)

    assert coord.cancel_turn("") == ()
    assert coord.state_of(request_id) == coordinator.RUNNING

    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("completed", "ok"), box["result"]
