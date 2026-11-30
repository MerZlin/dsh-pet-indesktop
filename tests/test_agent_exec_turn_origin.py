# -*- coding: utf-8 -*-
"""v3 §2.11-V1 的 v2 增补：回合来源（turn origin）。

对应 `SPEC-v3-scheduler.md` §2.11 的 V1/V2 与 §6.2-1，以及
`SPEC-v2-controlled-exec.md` §2.3.5 的回合/预算段。三条语义在这里被钉住，每条都写清
「机制缺失时会怎么红」：

1. **默认来源是 user**：增补前的一切调用点不带 `origin`，行为逐位不变（用户回合的
   当前值、预算、账本、失效全部照旧）；
2. **supersede 只作用于同来源**：用户随手一句话不许撕掉待确认的定时回合，新的定时
   occurrence 也不许撕掉用户正在确认的请求——两个方向各一条用例；
3. **定时回合的确认预算是 1**，且与用户回合的预算/账本互不污染。

另有一条审计口径：撤回/取消的**终态三元组不变**（§2.7.4 仍封闭），但审计行带
`origin`，因此「用户取消」与「定时来源撤回」在对账时可区分。

时序纪律同 `tests/test_agent_exec_coordinator.py`：全部事件同步（`Event` 握手 +
宽预算），没有固定 `sleep` 猜时序；执行走真进程（`sys.executable -c ...`）。
"""

from __future__ import annotations

import pytest

from pet import platform_facts
from pet.agent_exec import audit, coordinator, job
from tests.agent_exec_harness import (
    PYTHON,
    QUICK,
    events_of,
    make_coordinator,
    read_events,
    run_in_thread,
    submission,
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
    from pet.agent_exec import confirm

    return confirm.ManualConfirmBroker()


@pytest.fixture
def coord(env_dirs, broker):
    config_dir, workspace = env_dirs
    instance = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    instance.request_turn_supersede("t1")  # 用户回合（增补前后的既有形态）
    return instance


def _scheduler_submission(payload, *, turn_uid="s1"):
    return submission(payload, turn_uid=turn_uid, origin=coordinator.ORIGIN_SCHEDULER)


def _submit_scheduler(coordinator_obj, payload, *, turn_uid="s1"):
    return run_in_thread(
        lambda: coordinator_obj.submit(_scheduler_submission(payload, turn_uid=turn_uid))
    )


def _submit_user(coordinator_obj, payload, *, turn_uid="t1"):
    return run_in_thread(lambda: coordinator_obj.submit(submission(payload, turn_uid=turn_uid)))


def _next_request_id(broker, *, after: int) -> str:
    """等到第 ``after + 1`` 个确认框进来，返回它的 request_id（不答题）。"""
    broker.wait_until_asked(after=after)
    return broker.presentations()[-1].request_id


def _answer(broker, request_id: str, decision: str = "allow") -> None:
    assert broker.answer(request_id, decision), "答案没有被接受（确认框不在等待态）"


# --------------------------------------------------------------------------
# 来源词表与两份预算（纯常量面）
# --------------------------------------------------------------------------


def test_submission_origin_defaults_to_user_and_rejects_unknown_origins():
    assert submission().origin == coordinator.ORIGIN_USER == "user"
    assert _scheduler_submission({}).origin == "scheduler"
    with pytest.raises(ValueError):
        coordinator.Submission(turn_uid="t1", origin="robot")

    # 用户回合的预算常量一个字都没动；定时回合是 1（v3 §2.11-V2）。
    assert coordinator.CONFIRM_BUDGET == 3
    assert coordinator.SCHEDULER_CONFIRM_BUDGET == 1
    assert coordinator.confirm_budget_for("user") == coordinator.CONFIRM_BUDGET
    assert coordinator.confirm_budget_for("scheduler") == 1
    with pytest.raises(ValueError):
        coordinator.confirm_budget_for("robot")


# --------------------------------------------------------------------------
# 1. 用户新输入不撕定时回合
# --------------------------------------------------------------------------


def test_user_supersede_leaves_a_pending_scheduler_turn_alone(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    coord.request_turn_supersede("s1", origin="scheduler")
    thread, box = _submit_scheduler(coord, {"argv": (PYTHON, "-c", QUICK)})
    request_id = _next_request_id(broker, after=0)
    assert broker.is_waiting(request_id)

    # 用户随手打一句话（新用户输入 = T9b 的发布点）
    affected = coord.request_turn_supersede("t2")

    assert affected == (), "用户新回合不许把定时回合的确认框列进待失效列表"
    assert broker.is_waiting(request_id), "定时回合的确认框不许被 dismiss（那就是「撕掉」本身）"
    assert thread.is_alive(), "定时回合的申请不许被提前判成过期"
    assert coord.turn_uid_of("scheduler") == "s1"
    assert coord.turn_uid_of("user") == "t2"

    _answer(broker, request_id, "allow")
    thread.join(WAIT)
    assert not thread.is_alive()
    assert (box["result"].status, box["result"].code, box["result"].reason) == ("completed", "ok", "exited")

    # 预算与账本都记在**定时回合**上，用户回合一分没花
    assert coord.budget_snapshot(origin="scheduler")[0] == 1
    assert coord.budget_snapshot(origin="user")[0] == 0
    assert coord.ledger_snapshot(origin="user") == {}
    assert [entry.category for entry in coord.ledger_snapshot(origin="scheduler").values()] == ["executed"]

    # 审计行带来源：定时回合的每一行都说得出自己是谁
    rows = [row for row in read_events(config_dir) if row.get("turn_uid") == "s1"]
    assert rows, "定时回合必须有审计行"
    assert {row["origin"] for row in rows} == {"scheduler"}


# --------------------------------------------------------------------------
# 2. 定时回合不撕用户回合（反向）
# --------------------------------------------------------------------------


def test_scheduler_supersede_leaves_a_pending_user_turn_alone(coord, broker, env_dirs):
    config_dir, _ = env_dirs
    thread, box = _submit_user(coord, {"argv": (PYTHON, "-c", QUICK)})
    request_id = _next_request_id(broker, after=0)

    affected = coord.request_turn_supersede("s1", origin="scheduler")

    assert affected == (), "新的 occurrence 不许把用户正在确认的请求列进待失效列表"
    assert broker.is_waiting(request_id)
    assert coord.turn_uid_of("user") == "t1", "用户回合的当前值不许被定时回合改写"

    _answer(broker, request_id, "allow")
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("completed", "ok")
    assert coord.ledger_snapshot(origin="scheduler") == {}, "用户回合的结果不许写进定时回合账本"
    user_rows = [row for row in read_events(config_dir) if row.get("request_id") == request_id]
    assert user_rows and {row["origin"] for row in user_rows} == {"user"}


# --------------------------------------------------------------------------
# 3. 同来源的 supersede 照旧生效（机制是「按来源分开」，不是「关掉 supersede」）
# --------------------------------------------------------------------------


def test_supersede_still_tears_down_its_own_pending_request(coord, broker):
    # 用户新输入撕用户的（增补前的既有行为，回归）
    thread, box = _submit_user(coord, {"argv": (PYTHON, "-c", QUICK)})
    user_request = _next_request_id(broker, after=0)
    assert coord.request_turn_supersede("t2") == (user_request,)
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("denied", "turn_superseded")

    # 新的 occurrence 撕上一个定时回合的（同一个机制的另一半）
    coord.request_turn_supersede("s1", origin="scheduler")
    thread2, box2 = _submit_scheduler(coord, {"argv": (PYTHON, "-c", QUICK)})
    scheduler_request = _next_request_id(broker, after=1)
    assert coord.request_turn_supersede("s2", origin="scheduler") == (scheduler_request,)
    thread2.join(WAIT)
    assert (box2["result"].status, box2["result"].code) == ("denied", "turn_superseded")
    assert coord.turn_uid_of("scheduler") == "s2"
    assert coord.turn_uid_of("user") == "t2", "定时回合内部的换代不许动用户回合"


# --------------------------------------------------------------------------
# 4. 定时回合的确认预算 = 1
# --------------------------------------------------------------------------


def test_scheduler_turn_confirm_budget_is_one(coord, broker):
    coord.request_turn_supersede("s1", origin="scheduler")
    thread, box = _submit_scheduler(coord, {"argv": (PYTHON, "-c", QUICK)})
    _answer(broker, _next_request_id(broker, after=0), "allow")
    thread.join(WAIT)
    assert box["result"].status == "completed"
    assert coord.budget_snapshot(origin="scheduler")[0] == 1

    # 同一 occurrence 的第二次申请：不弹框、直接 denied_budget（这就是「预算给 1」的意义）
    second = coord.submit(
        _scheduler_submission({"argv": (PYTHON, "-c", "print(2)")}, turn_uid="s1")
    )
    assert (second.status, second.code, second.reason) == ("denied", "denied_budget", "denied_budget")
    assert broker.ask_count == 1, "定时回合的第二次申请不许再弹框"

    # 用户回合的预算与弹窗完全不受影响（既有行为不变）
    assert coord.budget_snapshot(origin="user")[0] == 0
    thread2, box2 = _submit_user(coord, {"argv": (PYTHON, "-c", "print(3)")})
    _answer(broker, _next_request_id(broker, after=1), "allow")
    thread2.join(WAIT)
    assert (box2["result"].status, box2["result"].code) == ("completed", "ok")


# --------------------------------------------------------------------------
# 5. 撤回/取消的审计能区分来源（终态三元组不变）
# --------------------------------------------------------------------------


def test_cancel_audit_rows_distinguish_the_turn_origin(coord, broker, env_dirs):
    config_dir, _ = env_dirs

    # 用户来源的取消（既有语义）
    thread, box = _submit_user(coord, {"argv": (PYTHON, "-c", QUICK)})
    user_request = _next_request_id(broker, after=0)
    assert coord.request_cancel(user_request, "cancelled").accepted
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code, box["result"].reason) == (
        "denied",
        "cancelled_before_start",
        "cancelled_before_start",
    )

    # 定时来源的撤回：**同一个终态三元组**，但审计说得出是谁撤的
    coord.request_turn_supersede("s1", origin="scheduler")
    thread2, box2 = _submit_scheduler(coord, {"argv": (PYTHON, "-c", QUICK)})
    scheduler_request = _next_request_id(broker, after=1)
    assert coord.request_cancel(scheduler_request, "cancelled").accepted
    thread2.join(WAIT)
    assert (box2["result"].status, box2["result"].code) == ("denied", "cancelled_before_start")

    denied = {row["request_id"]: row for row in events_of(config_dir, "exec_denied")}
    assert denied[user_request]["origin"] == "user"
    assert denied[scheduler_request]["origin"] == "scheduler"
    assert denied[user_request]["reason"] == denied[scheduler_request]["reason"] == "cancelled_before_start"
    assert denied[scheduler_request]["turn_uid"] == "s1"


# --------------------------------------------------------------------------
# 6. 默认路径就是用户路径（零行为变化的回归门）
# --------------------------------------------------------------------------


def test_default_submission_is_the_user_turn(coord, broker):
    assert coord.turn_uid == "t1"
    coord.request_turn_supersede("s1", origin="scheduler")
    assert coord.turn_uid == "t1", "定时回合不许改写用户回合的当前值（`turn_uid` 是用户出口）"
    assert coord.turn_uid_of("scheduler") == "s1"
    assert (coord.origin_of("t1"), coord.origin_of("s1")) == ("user", "scheduler")
    assert coord.origin_of("nope") is None

    # 不传 origin 的提交 = 用户回合的有效请求（不是 turn_superseded），预算记在用户回合
    thread, box = _submit_user(coord, {"argv": (PYTHON, "-c", QUICK)})
    _answer(broker, _next_request_id(broker, after=0), "allow")
    thread.join(WAIT)
    assert (box["result"].status, box["result"].code) == ("completed", "ok")
    assert coord.budget_snapshot()[0] == 1
    assert coord.budget_snapshot(origin="scheduler")[0] == 0


# --------------------------------------------------------------------------
# 7. 阶段记录的来源（恢复期写终态时按它标注审计）
# --------------------------------------------------------------------------


def test_phase_record_carries_the_turn_origin_with_a_user_default():
    record = audit.PhaseRecord(
        request_id="r1",
        phase="approved",
        ts="2026-10-23T10:00:00+0800",
        attempt_id="a1",
        session_id="scheduler",
        character="pet",
        request_digest="d1",
        turn_uid="s1",
        recipe_id="py_run_file",
        origin=coordinator.ORIGIN_SCHEDULER,
    )
    assert record.to_json()["origin"] == "scheduler"
    assert audit.PhaseRecord.from_json(record.to_json()).origin == "scheduler"

    # 增补之前落盘的记录没有 origin 字段：读不到就按 user（历史数据全是用户来源）
    legacy = dict(record.to_json())
    legacy.pop("origin")
    assert audit.PhaseRecord.from_json(legacy).origin == "user"

    with pytest.raises(ValueError):
        audit.PhaseRecord(
            request_id="r2",
            phase="approved",
            ts="t",
            attempt_id="a",
            session_id="s",
            character="c",
            request_digest="d",
            turn_uid="t",
            recipe_id="p",
            origin="robot",
        )
