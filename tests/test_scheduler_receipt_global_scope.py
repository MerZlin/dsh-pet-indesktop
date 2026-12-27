# -*- coding: utf-8 -*-
"""P2-1：`scope=global` 的合法提醒不属于宿主回执协议。

宿主只为 workspace 作用域的 operation 发 receipt token（`host_operations._propose` 的
同一判据），所以全局提醒**按设计**没有 `host_receipt_token`。旧实现把"有 `host_owner`
但没有 token"一律当成缺口：每次到点都写下永久 `receipt_gap`，面板长期误报"记录可能
不完整"，并把这次触发强制推进 publish 路径。

这里用真 `SchedulerService` + 真 `SchedulerStore`（磁盘在 tmp_path），按宿主创建路径
产出的形状注入任务，到点触发一次，断言：

- 全局提醒不写缺口（内存 / 盘上 / 面板事实三处一致），也不触发 publish；
  错过路径（`beyond_grace`）不额外 fsync、不多写一次盘（与同等本地提醒逐条比对）；
- workspace 作用域缺 token 的异常仍然 fail-visible（照样缺口 + publish）；
- 带 token 的正常任务照旧入队（协议本身没被放宽）。
"""

from __future__ import annotations

from pet.scheduler import engine, model
from tests.scheduler_harness import Harness, notify_action, stop_all
from tests.test_scheduler_host_operations import qtbot as qtbot


def _host(*, scope, token=""):
    """宿主创建路径盖在任务上的字段（`host_operations._propose` 中与回执有关的那部分）。"""
    owner = {"store_id": "store:test", "profile_id": "profile:test",
             "backend_id": "backend:test", "product_id": "product:test", "scope": scope}
    if scope == "workspace":
        owner["workspace_id"] = "workspace:test"
    host = {"host_owner": owner,
            "host_source": {"session_id": "session:test", "branch_id": "branch:test",
                            "turn_id": "turn:test", "operation_id": "op:test"}}
    if token:
        host["host_receipt_token"] = token
    return host


def _watch(harness):
    """记录落盘次序（文件名 + 是否 fsync）与 publish 次数：都走真实实现。"""
    writes = []
    original_write = harness.store._atomic_write  # noqa: SLF001 - 既有注入面（同 stale_gui_write）

    def watched_write(path, text, *, fsync):
        writes.append((path.name, bool(fsync)))
        return original_write(path, text, fsync=fsync)

    harness.store._atomic_write = watched_write  # noqa: SLF001
    publishes = []
    original_publish = harness.service.publish_receipts

    def watched_publish(*args, **kwargs):
        publishes.append(args)
        return original_publish(*args, **kwargs)

    harness.service.publish_receipts = watched_publish
    return writes, publishes


def _trigger(tmp_path, *, host=None, late_s=0):
    """建一条 60 秒后的提醒、到点触发一次，返回这次触发的全部证据。

    `late_s` 超过 `MISSED_GRACE_S` 时它是一条"错过"的提醒：结局当场已定，走
    `_close_occurrence`（这类路径的 fsync 只看动作行，不看回执），旧实现在这里会
    强行加上一次 fsync。
    """
    harness = Harness(tmp_path)
    writes, publishes = _watch(harness)
    task = harness.add_task(kind="at", action=notify_action("喝水"), host=host)
    harness.clock.advance(60 + late_s)
    harness.service.replan_now()
    return harness, task, writes, publishes


def teardown_function():
    stop_all()


def test_a_legal_global_reminder_reports_no_receipt_gap(tmp_path):
    harness, task, _writes, publishes = _trigger(tmp_path, host=_host(scope="global"))
    service = harness.service
    runtime = service.runtime_of(task["task_id"])

    assert len(harness.delivery.bubbles) == 1 and "喝水" in harness.delivery.bubbles[0], "提醒本身要照常兑现"
    assert runtime["last_end"]["status"] == engine.END_DELIVERED
    assert service.receipt_delivery_facts()["gap"] is False
    assert "receipt_gap" not in service._state
    on_disk = harness.store.load_state().value
    assert on_disk.get("receipt_gap") is not True
    assert not on_disk.get("receipt_outbox")
    assert publishes == [], "全局提醒没有回执可投，不许触发 publish"
    # 刚合入的叠加层不该被这条提醒动过：没有待合并的 ack / 缺口 / 容量事实。
    assert service._receipt_outbox.settlements.pending_facts() == (frozenset(), False, None)
    # 全局提醒不占宿主的待投名额，也不构成背压。
    assert service.receipt_delivery_facts()["pending"] == 0
    assert not service._receipt_outbox.creation_blocked()
    assert not service._receipt_outbox.capacity.owners()


def test_a_missed_global_reminder_forces_no_extra_write_or_publish(tmp_path):
    _global, global_task, global_writes, global_publishes = _trigger(
        tmp_path / "global", host=_host(scope="global"), late_s=model.MISSED_GRACE_S + 60)
    _local, local_task, local_writes, local_publishes = _trigger(
        tmp_path / "local", host=None, late_s=model.MISSED_GRACE_S + 60)

    assert _global.service.runtime_of(global_task["task_id"])["last_end"]["code"] == "beyond_grace"
    assert _local.service.runtime_of(local_task["task_id"])["last_end"]["code"] == "beyond_grace"
    assert global_writes == local_writes, "全局提醒不该比普通本地提醒多写一次盘或多一次 fsync"
    assert global_publishes == local_publishes == []
    assert _global.service._state.get("receipt_gap") is None
    assert _global.store.load_state().value.get("receipt_gap") is not True


def test_a_workspace_reminder_without_a_token_stays_a_visible_gap(tmp_path):
    harness, task, _writes, publishes = _trigger(tmp_path, host=_host(scope="workspace"))
    service = harness.service

    assert service.runtime_of(task["task_id"])["last_end"]["status"] == engine.END_DELIVERED
    assert service._state.get("receipt_gap") is True
    assert service.receipt_delivery_facts()["gap"] is True
    assert harness.store.load_state().value.get("receipt_gap") is True
    assert len(publishes) == 1, "缺口要先落入投递循环，才有机会被宿主看见"


def test_a_workspace_reminder_with_a_token_still_queues_its_occurrence(tmp_path):
    harness, task, _writes, publishes = _trigger(tmp_path, host=_host(scope="workspace", token="a" * 64))
    service = harness.service

    queued = service._state.get("receipt_outbox") or {}
    assert [row["receipt"]["phase"] for row in queued.values()] == ["occurrence"]
    assert service.receipt_delivery_facts()["pending"] == 1
    assert service.receipt_delivery_facts()["gap"] is False
    assert service._state.get("receipt_gap") is None
    assert len(publishes) == 1
    assert model.task_runtime(service._state, task["task_id"])["last_end"]["status"] == engine.END_DELIVERED
