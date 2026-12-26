"""调度器服务的 C++ 生命周期归 QApplication：跨代回收之后服务树与到点都还在。

真实崩溃形态（2026-12-09 取证）：用例边界上的 gen0 回收把最后一个
`SchedulerService` wrapper 释放掉时，整棵服务树（QTimer、回执子对象、三条
queued 连接）在主线程里被 `~QObject` 拆掉，主线程的 `QThreadData.thread`
被清成 0；下一个 `QEventLoop::exec()` 就在 `NULL+8` 处 access violation
（退出码 3221225477，`Qt6Core.dll+0xac5b8`）。

修复是让服务的 C++ 生命周期归 QApplication（`SchedulerService.__init__`
末尾过继，与 `agent_link._adopt_to_app_for_gc` 同一模式）。

**判据是"撤掉那段过继就红"**（2026-12-13）。wrapper 只经由环可达、跨代回收之后，
三件事必须同时成立：① `service.parent()` 仍是 QApplication；② 服务树还在
`QApplication` 的孩子里，唯一那只 QTimer 仍排在下次到点上；③ 已经排定的那次到点
照样兑现——事件循环进得去，定时器真的响，任务写出恰一条终态，提醒真的呈现。
旧版本只断言"新的 `QEventLoop` 能 exec 完"，撤掉过继仍然绿（实测，见
`FIX-SCHEDULER-GC-TEST-20261213.md`）；崩溃级回归仍是 36 文件切片。
"""
from __future__ import annotations

import gc
import uuid
from datetime import datetime, timedelta, timezone
from weakref import ref

from PySide6.QtCore import QEventLoop, QObject, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from pet import desktop_facts
from pet.catalog import DEFAULT_CHARACTER
from pet.config import Config
from pet.scheduler import audit, engine, model, runtime, store, timeline
from pet.services.scheduler import SchedulerAssembly

#: 到点任务的标题：提醒气泡由它拼出来（`_notify_text`），所以它是"真的呈现了"的凭据。
_DUE_TITLE = "跨代回收之后到点"
#: 动作载荷：`notify` 类动作的正文（个人任务的气泡只写标题，正文属于任务定义）。
_DUE_TEXT = "跨代回收之后我还醒着"


def _build_service(config: Config, window: QWidget, bubbles: list[str]):
    assembly = SchedulerAssembly()
    assembly.config = config
    assembly.win = window
    # 呈现链替身：`ServiceDelivery.bubble` 只认窗口上的 `show_bubble`（§2.6.2 第一行）。
    window.show_bubble = lambda text, duration_ms=8000: (bubbles.append(str(text)), True)[1]
    assembly.assemble_scheduler()
    service = assembly._ensure_scheduler_service()  # noqa: SLF001 - 生命周期正是被测对象
    assert service is not None
    service.start()
    return assembly, service


def _commit_due_task(service, config: Config, *, lead_s: float = 2.5) -> dict:
    """落一条"创建于 31 秒前、`lead_s` 秒后到点"的任务。

    `at` 的创建期校验要求至少 `MIN_LEAD_S`（30s）之后，这是产品契约，用例不改它：
    把"创建时刻"放到 31 秒前即可等价地得到一条早先建好、马上就要到点的任务。
    """
    due = datetime.now(timezone.utc) + timedelta(seconds=lead_s)
    draft = {
        "title": _DUE_TITLE,
        "kind": timeline.KIND_AT,
        "schedule": {"at_utc": timeline.format_iso_utc(due)},
        "action": {"class": "notify", "text": _DUE_TEXT},
        "character": DEFAULT_CHARACTER,
    }
    task, code = model.build_task(
        draft,
        now=due - timedelta(seconds=model.MIN_LEAD_S + 1),
        existing=service.tasks(),
    )
    assert code == "", f"到点任务被创建期校验拒了：{code}"
    assert store.SchedulerStore(config.dir).commit_create(
        service.tasks(), task, service._state), "任务没有落盘"
    service._tasks.append(task)  # noqa: SLF001 - 用例直接注入定义（同 tests/scheduler_harness.py）
    service.replan_now()
    service.rearm()
    return task


def _occurrence_terminals(config: Config, task_id: str) -> list[dict]:
    """这次到点的终态（读审计尾部：`occurrence_end` 是终态的唯一落点）。"""
    return [
        row for row in store.SchedulerStore(config.dir).read_audit_tail(80)
        if row.get("event") == audit.EVENT_OCCURRENCE_END
        and row.get("task_id") == task_id
    ]


def test_cross_generation_gc_keeps_service_tree_and_its_due_occurrence(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    # 在场判据要读这台机器的空闲秒数（OS 边界）：钉住它，避免"刚开机/刚离开"决定红绿。
    monkeypatch.setattr(desktop_facts, "get_system_idle_seconds", lambda: 0.0)
    config = Config(base=tmp_path)
    config.set("scheduler_enabled", True)

    bubbles: list[str] = []
    window = QWidget()
    window.show()
    assembly, service = _build_service(config, window, bubbles)
    survivor = ref(service)

    try:
        # 结构不变量：C++ 生命周期归 QApplication（`__init__` 末尾的那次过继）。
        assert service.parent() is app

        # 服务自己的对象名：GC 之后按这个名字把 C++ 对象从 QApplication 里找回来。
        name = f"scheduler-gc-{uuid.uuid4().hex[:8]}"
        service.setObjectName(name)
        task = _commit_due_task(service, config)
        assert service.timer.isActive(), "任务已落盘却没排到下一次到点"
        # 这一拍要落在计划时刻之后：`rearm()` 的亚毫秒取整缝（定时器可能比计划时刻早响
        # 不到 1ms，那一拍 `replan` 还不派发）由 `tests/test_scheduler_rearm_boundary.py`
        # 单独守；本用例把服务的钟拨快一秒 = 模拟"这一拍晚到"，不依赖那条路径，
        # 其余全走产品路径。
        service._clock = lambda: datetime.now(timezone.utc) + timedelta(seconds=1)  # noqa: SLF001

        loop = QEventLoop()
        ticks: list[int] = []
        guard_fired = False

        def _on_tick() -> None:
            ticks.append(1)
            loop.quit()

        def _on_guard() -> None:
            nonlocal guard_fired
            guard_fired = True
            loop.quit()

        service.timer.timeout.connect(_on_tick)
        zero_delay: list[bool] = []
        QTimer.singleShot(0, lambda: zero_delay.append(True))
        guard = QTimer()
        guard.setSingleShot(True)
        guard.timeout.connect(_on_guard)
        guard.start(service.timer.remainingTime() + 8000)

        # 与用例收尾同一顺序：先摘进程级单例，再让 wrapper 只经由环可达。
        runtime.clear_service()
        del service, assembly, window
        for generation in (0, 1, 2):
            gc.collect(generation)

        found = app.findChild(QObject, name)
        assert found is not None, "服务树随 wrapper 一起被析构了：C++ 生命周期没有归 QApplication"
        armed = found.findChildren(QTimer)
        assert len(armed) == 1 and armed[0].isActive(), "唯一那只 QTimer 没有留在排程上"

        # 一拍一拍地等：唤醒可能比计划时刻早不到 1ms（取整后仍可能被分段的 `MAX_REARM_MS`
        # 边界或系统定时器精度提前），那一拍只重排、`MIN_ARM_MS` 后再响，所以判据不是
        # "响过一拍"，而是"这次到点真的收尾了"。
        terminals: list[dict] = []
        while not terminals and not guard_fired:
            loop.exec()
            terminals = _occurrence_terminals(config, task["task_id"])
        guard.stop()

        assert zero_delay == [True], "主线程事件循环已经进不去了"
        assert ticks, "排定的到点没有兑现：定时器随 wrapper 一起被拆掉了"
        assert len(terminals) == 1, f"这次到点没有恰好收尾一次：{terminals}"
        assert terminals[0].get("status") == engine.END_DELIVERED, terminals[0]
        assert len(bubbles) == 1 and _DUE_TITLE in bubbles[0], f"提醒没有真的呈现：{bubbles}"
    finally:
        leftover = survivor()
        if leftover is not None:
            leftover.stop(cause="app_exit")
        runtime.clear_service()


def test_stop_stops_tasks_and_reuse_does_not_grow_children(tmp_path):
    """`stop()` 是停止任务，不是销毁：服务可反复 start/stop，子对象不增长。"""
    app = QApplication.instance() or QApplication([])
    config = Config(base=tmp_path)
    window = QWidget()
    window.show()
    assembly, service = _build_service(config, window, [])  # noqa: F841 - 持有到用例末尾

    service.stop()
    assert not service.started
    assert not service.timer.isActive()
    children = len(service.findChildren(QObject))

    for _ in range(10):
        service.start()
        assert service.started
        service.stop()
        assert not service.started
        assert not service.timer.isActive()

    assert len(service.findChildren(QObject)) == children
    assert service.parent() is app

    runtime.clear_service()
    loop = QEventLoop()
    QTimer.singleShot(0, loop.quit)
    loop.exec()


def test_repeated_create_stop_gc_keeps_latest_service_usable(tmp_path):
    """多次创建/stop/clear/GC：每枚服务归 QApplication，最新一枚仍可复用。

    `clear_service()` 的契约是"进程级登记表里没有当前内核了"，不是销毁：装配面
    （`SchedulerAssembly.scheduler_service`）在用例收尾仍会引用它并先 `timer.stop()`。
    服务寿命因此是**应用级**（与 `AgentLinkManager` 的过继同一模式），生产里每进程一枚。
    """
    app = QApplication.instance() or QApplication([])
    config = Config(base=tmp_path)

    latest = None
    for _ in range(3):
        window = QWidget()
        window.show()
        assembly, service = _build_service(config, window, [])  # noqa: F841
        latest = service
        assert service.parent() is app
        service.stop()
        runtime.clear_service()
        gc.collect()
        loop = QEventLoop()
        QTimer.singleShot(0, loop.quit)
        loop.exec()
        assert not service.started
        assert not service.timer.isActive()

    assert runtime.peek_service() is None
    latest.start()
    assert latest.started
    latest.stop()
    assert not latest.started
    loop = QEventLoop()
    QTimer.singleShot(0, loop.quit)
    loop.exec()
