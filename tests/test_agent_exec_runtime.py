# -*- coding: utf-8 -*-
"""受控执行 v2：产品装配（阶段三b，SPEC §1.15 / §2.4.1 / §2.6.6 / §2.5.6 / §2.3.4）。

装配层自己的契约（状态机与工具分别在自己的文件里验）：

- **开关**：默认关、依赖工具总开关；关着时连执行器都不建（对话路径零成本）。
- **单例**：一个进程一个执行器（回合/预算/单槽/账本都在里面），重复装配返回同一个对象
  且**不死锁**（`_install_exit_hook` 与构造共用一把不可重入锁，锁序写错就是自锁）。
- **启用前置失败 = latch，不是降级**：自检失败 / 工作区与保护根重叠 → 禁用 + 原因可见，
  之后任何执行请求在第一道闸就被拒绝、**不弹窗**。
- **退出**：`shutdown()` 对在途请求逐个 `request_cancel(..., "app_exit")`（T10c）。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet.agent_exec import confirm as confirm_module
from pet.chat import agent_exec_tool as tool_module
from pet.chat import exec_runtime as exec_runtime_module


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
