# -*- coding: utf-8 -*-
"""受控执行 v2：产品装配（阶段三b，SPEC §1.15 / §2.4.1 / §2.6.6 / §2.5.6 / §2.3.4）。

装配层自己的契约（状态机与工具分别在自己的文件里验）：

- **开关**：默认关、依赖工具总开关；关着时连执行器都不建（对话路径零成本）。
- **单例**：一个进程一个执行器（回合/预算/单槽/账本都在里面），重复装配返回同一个对象
  且**不死锁**（`_install_exit_hook` 与构造共用一把不可重入锁，锁序写错就是自锁）。
- **启用前置失败 = latch，不是降级**：自检失败 / 工作区与保护根重叠 → 禁用 + 原因可见，
  之后任何执行请求在第一道闸就被拒绝、**不弹窗**。
- **退出**：`shutdown()` 对在途请求逐个 `request_cancel(..., "app_exit")`（T10c）。
- **T6 抑制**：生产 broker 接上既有的免打扰/全屏信号，免打扰期间走 `no_surface`——
  不弹卡、不扣预算、零执行（`surface_provider` 只是**展示层**判据，不是授权通道）。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from pet.agent_exec import confirm as confirm_module
from pet.agent_exec import coordinator as coordinator_module
from pet.chat import agent_exec_tool as tool_module
from pet.chat import exec_runtime as exec_runtime_module
from tests.agent_exec_harness import run_in_thread


class _Config:
    def __init__(self, config_dir: Path, workspace: Path, **overrides):
        self.dir = str(config_dir)
        self.instance_id = "slot-0"
        self._values = {
            "chat_agent_tools": True,
            "chat_agent_exec": True,
            "chat_agent_write_enabled": False,
            "chat_agent_write_root": str(workspace),
        }
        self._values.update(overrides)

    def get(self, key, default=None):
        return self._values.get(key, default)


@pytest.fixture(autouse=True)
def _clean_singleton():
    exec_runtime_module.reset_exec_runtime()
    yield
    exec_runtime_module.reset_exec_runtime()


def _dirs(tmp_path):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return config_dir, workspace


def _enable(config, **kwargs):
    return exec_runtime_module.exec_runtime_for(
        config,
        broker=confirm_module.ManualConfirmBroker(),
        enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
        **kwargs,
    )


def test_disabled_switch_builds_nothing(tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace, chat_agent_exec=False)
    assert exec_runtime_module.exec_runtime_for(config) is None


def test_the_runtime_is_a_singleton_and_does_not_deadlock(tmp_path):
    """重复装配必须立刻返回同一个实例：锁内再取同一把锁就是自锁（曾在退出钩子上发生）。"""
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    first = _enable(config)
    assert first is not None
    box: dict = {}

    def again():
        box["second"] = _enable(config)

    thread = threading.Thread(target=again, daemon=True)
    thread.start()
    thread.join(15)
    assert not thread.is_alive(), "重复装配卡住了（锁内取锁 = 自锁）"
    assert box["second"] is first


def test_a_failed_enablement_latches_instead_of_silently_degrading(tmp_path):
    """§2.4.1 / §2.5.6：自检不过 → 禁用 + 原因；请求在闸门第 1 步被拒且**不弹窗**。"""
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    runtime = exec_runtime_module.exec_runtime_for(
        config,
        broker=confirm_module.ManualConfirmBroker(),
        enablement=lambda: SimpleNamespace(enabled=False, code="platform_unsupported", detail="no job"),
    )
    assert runtime is not None
    latch = runtime.coordinator.latch
    assert latch is not None and latch.reason == "platform_unsupported"
    tool = tool_module.exec_tool(runtime.coordinator, turn_uid="t1")
    outcome = tool.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.code == "denied_exec_disabled"
    assert runtime.coordinator.broker.ask_count == 0


def test_a_workspace_inside_a_protected_root_refuses_to_enable(tmp_path):
    """§2.6.6：工作区与保护根（这里是配置目录本身）重叠 → 拒绝启用。"""
    config_dir, _workspace = _dirs(tmp_path)
    config = _Config(config_dir, config_dir)
    runtime = _enable(config)
    assert runtime is not None
    assert runtime.coordinator.latch is not None
    assert runtime.coordinator.latch.reason == "workspace_overlaps_protected"


def test_shutdown_publishes_app_exit_for_every_in_flight_request(tmp_path, monkeypatch):
    """T10c：退出时只发布取消意图（终态仍由协调器线程产生）。"""
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    runtime = _enable(config)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(runtime.coordinator, "in_flight", lambda: (("req-a", "running"), ("req-b", "pending_confirm")))
    monkeypatch.setattr(
        runtime.coordinator, "request_cancel", lambda request_id, reason="cancelled": calls.append((request_id, reason))
    )
    runtime.shutdown()
    assert calls == [("req-a", "app_exit"), ("req-b", "app_exit")]
    # 模块级入口也走同一条路（应用退出路径只有一个收口）
    calls.clear()
    exec_runtime_module.shutdown_exec_runtime()
    assert [reason for _rid, reason in calls] == ["app_exit", "app_exit"]


def test_the_exit_hook_is_installed_once(tmp_path, monkeypatch):
    """`aboutToQuit` 只接一次（重复接入会让同一个退出路径被跑多遍）。"""
    from PySide6.QtWidgets import QApplication

    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    connected: list = []

    class _FakeSignal:
        def connect(self, callback):
            connected.append(callback)

    fake_app = SimpleNamespace(aboutToQuit=_FakeSignal())
    monkeypatch.setattr(QApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(exec_runtime_module, "_EXIT_HOOKED", False)
    _enable(config)
    exec_runtime_module.reset_exec_runtime()
    _enable(config)
    assert len(connected) == 1


# ---------------------------------------------------------------- T6 抑制（P1-2）

@pytest.fixture(scope="module")
def qt_app():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _quiet_state_clean():
    """免打扰是进程级状态：用例之间必须复位，否则一次 `start(10)` 会渗到别的用例。"""
    from pet import quiet_mode

    quiet_mode.reset_shared_quiet_state()
    yield
    quiet_mode.reset_shared_quiet_state()


def _presentation():
    return confirm_module.ConfirmPresentation(
        request_id="req-surface",
        recipe_id="py_version",
        effective_tier=2,
        argv_display=("python.exe", "--version"),
        cwd_role="sandbox_cwd",
        timeout_s=10,
        title="确认执行",
        risk_lines=("低风险：只读版本号。",),
    )


def test_p1_2_the_production_broker_refuses_the_card_while_quiet(qt_app, tmp_path):
    """T6：免打扰期间生产 broker 走 `no_surface`——没展示就不许调 `on_shown()`。"""
    from pet import quiet_mode

    config_dir, workspace = _dirs(tmp_path)
    broker = exec_runtime_module._default_broker(_Config(config_dir, workspace))  # noqa: SLF001
    quiet_mode.shared_quiet_state().start(10)
    shown: list[int] = []
    decision = broker.ask(
        _presentation(),
        request_digest="digest-1",
        window=confirm_module.ConfirmDeadline(1.0),
        on_shown=lambda: shown.append(1),
    )
    assert decision.decision == confirm_module.DECISION_NO_SURFACE
    assert shown == [], "没有展示就不许调 on_shown（T5：展示才扣预算）"


def test_p1_2_the_production_broker_shows_the_card_outside_quiet(qt_app, tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    broker = exec_runtime_module._default_broker(_Config(config_dir, workspace))  # noqa: SLF001
    assert broker.surface_available() is True


def test_p1_2_fullscreen_follows_the_existing_switch(qt_app, tmp_path):
    """全屏等效免打扰复用 `quiet_also_on_fullscreen` 的现有取值（不另造判据）。"""
    from pet import quiet_mode

    config_dir, workspace = _dirs(tmp_path)
    quiet_mode.shared_quiet_state().set_fullscreen(True)
    on = exec_runtime_module._default_broker(  # noqa: SLF001
        _Config(config_dir, workspace, quiet_also_on_fullscreen=True)
    )
    off = exec_runtime_module._default_broker(  # noqa: SLF001
        _Config(config_dir, workspace, quiet_also_on_fullscreen=False)
    )
    assert on.surface_available() is False
    assert off.surface_available() is True, "开关关掉时全屏不该抑制确认卡"


def test_p1_2_a_broken_quiet_read_stays_showable(qt_app, tmp_path, monkeypatch):
    """读状态失败 = 显示层 fail-open（按可展示），绝不把读取故障变成一次静默拒绝。"""
    from pet import quiet_mode

    def _boom():
        raise RuntimeError("读不到免打扰状态")

    # 在本用例结束前恢复补丁，避免 autouse 的 quiet 清理夹具再次调用 _boom。
    with monkeypatch.context() as patcher:
        patcher.setattr(quiet_mode, "shared_quiet_state", _boom)
        config_dir, workspace = _dirs(tmp_path)
        broker = exec_runtime_module._default_broker(_Config(config_dir, workspace))  # noqa: SLF001
        assert broker.surface_available() is True


def test_p1_2_quiet_mode_denies_instead_of_popping_a_card(qt_app, tmp_path):
    """端到端：免打扰 + 生产 broker → `denied/denied_no_surface`，零执行。"""
    from pet import quiet_mode

    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    quiet_mode.shared_quiet_state().start(10)
    runtime = exec_runtime_module.exec_runtime_for(
        config, enablement=lambda: SimpleNamespace(enabled=True, code=None, detail="")
    )
    assert runtime is not None
    result = runtime.coordinator.submit(
        coordinator_module.Submission(
            turn_uid="sched-quiet",
            session_id="scheduler",
            character="0",
            payload={"recipe_id": "py_version", "params": {}},
            origin=coordinator_module.ORIGIN_SCHEDULER,
        )
    )
    assert (result.status, result.code) == ("denied", "denied_no_surface")
    assert runtime.coordinator.budget_snapshot(origin=coordinator_module.ORIGIN_SCHEDULER)[0] == 0, (
        "no_surface 不扣确认预算"
    )


# ---------------------------------------------------------------- P0-3：换工作区不换协调器
# 单槽 / 取消意图 / latch / 预算 / 指纹账本都是**实例内**状态。以前工作区键一变就新建实例并
# 替换 `_RUNTIME`，于是「换目录」等于「绕过单槽与 latch」。三条契约：
#   ① 有在飞请求或已 latch 时**不许换**（保留实例 + 说清"改动要等执行结束/重启"）；
#   ② latch 是**进程级**的：实例重建不许因此变干净；
#   ③ 恢复扫描每进程只跑一次：重建的实例不再扫 `exec-inflight/`。


def _wait_until(predicate, budget: float = 20.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _other_workspace(tmp_path) -> Path:
    other = tmp_path / "ws-b"
    other.mkdir()
    return other


def test_p0_3_a_latched_runtime_is_not_replaced_by_a_workspace_change(tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    runtime = exec_runtime_module.exec_runtime_for(
        config,
        broker=confirm_module.ManualConfirmBroker(),
        enablement=lambda: SimpleNamespace(enabled=False, code="platform_unsupported", detail="no job"),
    )
    assert runtime is not None and runtime.coordinator.latch is not None

    moved = _Config(config_dir, _other_workspace(tmp_path))
    again = exec_runtime_module.exec_runtime_for(
        moved,
        broker=confirm_module.ManualConfirmBroker(),
        enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
    )
    assert again is runtime, "换工作区把已 latch 的协调器换掉了（latch 与单槽一起被绕开）"
    latch = again.coordinator.latch
    assert latch is not None and latch.reason == "platform_unsupported", "latch 被这次换目录清掉了"
    # 新实例那条路径会给它一个*能用*的启用结论；真跑一次必须仍然被第 1 道闸拒绝
    tool = tool_module.exec_tool(again.coordinator, turn_uid="t-after-move")
    outcome = tool.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.code == "denied_exec_disabled"
    assert again.coordinator.broker.ask_count == 0


def test_p0_3_an_in_flight_request_pins_the_current_coordinator(tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    broker = confirm_module.ManualConfirmBroker()
    first = exec_runtime_module.exec_runtime_for(
        config, broker=broker,
        enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
    )
    assert first is not None
    thread, box = _submit_async(first.coordinator, "t-pinned")
    try:
        broker.wait_until_asked(after=0)
        moved = _Config(config_dir, _other_workspace(tmp_path))
        second = exec_runtime_module.exec_runtime_for(
            moved,
            broker=confirm_module.ManualConfirmBroker(),
            enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
        )
        assert second is first, "有在飞请求时换工作区产生了第二个协调器（单槽/预算/账本被绕开）"
        assert exec_runtime_module.peek_exec_runtime() is first
        assert first.coordinator.is_busy(), "在飞请求还在占着单槽"
    finally:
        presentation = broker.presentations()[-1]
        broker.answer(presentation.request_id, confirm_module.DECISION_DENY)
        thread.join(30)
    assert box["result"].status == "denied"


def test_p0_3_a_rebuilt_instance_keeps_the_latch_and_does_not_rescan(tmp_path, monkeypatch):
    """实例被重建（只摘实例、进程级状态仍在）时：不重复恢复扫描，latch 立刻重放。"""
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace)
    recovers: list[int] = []
    real_recover = coordinator_module.ExecCoordinator.recover

    def counting_recover(self, *args, **kwargs):
        recovers.append(1)
        return real_recover(self, *args, **kwargs)

    monkeypatch.setattr(coordinator_module.ExecCoordinator, "recover", counting_recover)
    first = _enable(config)
    assert first is not None and len(recovers) == 1

    # 模拟"协调器被重建"（产品里唯一的实例重造入口就是它自己；这里只摘实例）
    monkeypatch.setattr(exec_runtime_module, "_RUNTIME", None)
    second = _enable(config)
    assert second is not None and second is not first
    assert len(recovers) == 1, f"重建的实例又扫了一遍 exec-inflight（{len(recovers)} 次）"

    # 已 latch 的进程：重建的协调器必须立刻重新 latch（不许因为重建就变干净）
    second.coordinator.latch_up("probe_failed", "injected")
    assert _enable(config) is second, "已 latch 的实例不该被换掉"
    monkeypatch.setattr(exec_runtime_module, "_RUNTIME", None)
    third = _enable(config)
    assert third is not second
    assert third.coordinator.latch is not None, "重建把进程级 latch 洗掉了"
    assert third.coordinator.latch.reason == "probe_failed"
    tool = tool_module.exec_tool(third.coordinator, turn_uid="t-rebuilt")
    assert tool.handler({"recipe_id": "py_version", "params": {}}).code == "denied_exec_disabled"


def _submit_async(coordinator, turn_uid: str):
    return run_in_thread(
        lambda: coordinator.submit(
            coordinator_module.Submission(
                turn_uid=turn_uid,
                session_id="s1",
                character="0",
                payload={"recipe_id": "py_version", "params": {}},
            )
        )
    )


# ---------------------------------------------------------------- P0-4：按回合精确取消


class _RecordingCoordinator:
    """只实现协调器的**读/取消**接口：取消必须按 (origin, turn_uid) 精确挑。"""

    def __init__(self, entries) -> None:
        self.entries = tuple(entries)
        self.cancelled: list[tuple[str, str]] = []

    def in_flight_of_origin(self, origin):
        return tuple(item[:3] for item in self.entries if item[3] == origin)

    def request_cancel(self, request_id, reason="cancelled"):
        self.cancelled.append((request_id, reason))
        return SimpleNamespace(accepted=True)


def test_p0_4_cancelling_a_turn_only_touches_that_turn_and_origin():
    """(request_id, state, turn_uid, origin)：只有本来源、本回合的那一条被取消。"""
    coordinator_obj = _RecordingCoordinator([
        ("mine", "running", "t-mine", coordinator_module.ORIGIN_USER),
        ("other-turn", "running", "t-other", coordinator_module.ORIGIN_USER),
        ("scheduler", "running", "t-mine", coordinator_module.ORIGIN_SCHEDULER),
    ])
    cancelled = exec_runtime_module.cancel_turn_executions(coordinator_obj, "t-mine")
    assert cancelled == ("mine",)
    assert coordinator_obj.cancelled == [("mine", "cancelled")]
    # 没有回合身份的调用一律取消零条（宁可不取消，也不许按"最新一条"猜）
    coordinator_obj.cancelled.clear()
    assert exec_runtime_module.cancel_turn_executions(coordinator_obj, "") == ()
    assert coordinator_obj.cancelled == []
