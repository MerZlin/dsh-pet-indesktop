# -*- coding: utf-8 -*-
"""Harness 子进程的**真实所有权**（2026-11-21 泄漏收尾批）。

现象：`test_assistant_turn.py::test_save_workspace_and_refresh_status_use_existing_harness_assistant_workspace`
跑完之后盘上还留着一个 `pet-harness.exe serve`，`--root` 就是那条用例的临时目录（示例
pid 35636）。

根因（追踪栈）：`AssistantPanel.__init__` → `refresh_sessions()` → `harness_lane.session_metas()`
→ `harness_sessions.discover()` → `harness_session.client()` → `supervisor.acquire()`：
**构造面板就会起服务**。而 pipe 拓扑里那份 supervisor 是**私有**的
（`_ensure_supervisor` 的 `HarnessSupervisor(state_dir)`，不进 `_SHARED` 注册表），
一旦它的 owner（`HarnessAssistant`）被丢弃而不 `close()`，子进程就活到解释器退出之后——
conftest 的 `reset_shared_supervisors_for_tests()` 只收 shared 那半边，看不见它。

这两条用例只读**真实进程**：本进程自己起的 `pet-harness` 里，命令行含这个临时根的
个数必须回基线（0）。

隔离：子进程的环境基线是这份 `os.environ`，所以父进程里那些声明/凭据变量（`PET_HARNESS_*`、
`DSH_PET_HARNESS_*`）在用例期间被清掉（定位提示留着）；模型一律是脚本 provider，argv 里
`--script` 有、`--provider`/`--base-url`/`--api-key-env` 一个都没有。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client.supervisor import (  # noqa: E402
    owned_supervisor_count,
    reset_shared_supervisors_for_tests,
)
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    assert_scripted,
    harness_binary,
    harness_processes,
    wait_gone,
    write_script,
)
import sys

BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    BINARY is None, reason="pet-harness is not built on this machine"
)

#: 父进程里的声明/凭据变量不是全部穿透子进程：`_child_env` 清除**产品拥有**的那四条
#: （`PET_HARNESS_HOST_TOOLS` / `PET_HARNESS_DISABLED_CAPABILITIES` /
#: `PET_WEB_SEARCH_API_KEY` / `DSH_PET_HARNESS_API_KEY`，见
#: `session_mod.PRODUCT_OWNED_CHILD_ENV`）与整族 `PET_HARNESS_CONN_KEY_*`（名字逐条连接
#: 派生，按前缀清）；其余 `PET_HARNESS_*`（追踪开关、定位提示）照旧继承。
#: 这两个用例要断言的是"子进程拿到的只有脚本 provider、零凭据"，所以先把父进程清干净。
#: 定位提示（`PET_HARNESS_BIN` / `PET_HARNESS_DEV_TARGETS`）不是声明也不是凭据，删掉它们
#: 会让"这台机器上 Harness 在哪"换成另一个答案，用例就变成环境问题，因此留着。
_LOCATOR_HINTS = frozenset({"PET_HARNESS_BIN", "PET_HARNESS_DEV_TARGETS"})
_INHERITED_PREFIXES = ("PET_HARNESS_", "PET_WEB_SEARCH_", "DSH_PET_HARNESS_")


def _inherited_harness_env() -> list[str]:
    """父进程里那些会被子进程继承的 Harness 声明/凭据变量名（只有名字，没有值）。"""
    return sorted(name for name in os.environ
                  if name.startswith(_INHERITED_PREFIXES) and name not in _LOCATOR_HINTS)


@pytest.fixture(autouse=True)
def no_inherited_harness_declarations(monkeypatch):
    for name in _inherited_harness_env():
        monkeypatch.delenv(name, raising=False)
    yield
    assert _inherited_harness_env() == [], "用例自己往父进程里塞了 Harness 声明/凭据变量"


def _wait_started(root, timeout: float = 20.0) -> dict[int, list[str]]:
    """等面板起的那份服务**真的**出现在进程表里（启动是异步的，不是"大概已经起了"）。

    返回空 dict 就是没起：由调用点用硬断言报"启动回归"。不能用 `pytest.skip` 收尾，
    也不能靠一次固定 sleep——前者把"产品不再起服务"这件事永久留在绿色里，后者是
    用时间赌同一件事。二进制缺失已由模块级 `skipif` 处理，provider 已由 `_config`
    钉成脚本，所以"没起服务"只剩一种成因：启动路径坏了。
    """
    deadline = time.monotonic() + timeout
    while True:
        cmdlines = harness_processes(root)
        if cmdlines or time.monotonic() >= deadline:
            return cmdlines
        _pump_deferred()          # 启动排在 Qt 事件循环里：等待期间把它推出去
        time.sleep(0.02)


def _script(tmp_path) -> Path:
    """脚本 provider（这一族只测进程所有权，模型必须是脚本，不许走真实 provider）。"""
    return write_script(tmp_path, [{"text": "所有权用例。", "finishReason": "stop"}])


def _config(tmp_path) -> Config:
    cfg = Config(base=tmp_path)
    cfg.set("assistant_harness_engine", "pipe")
    cfg.set("chat_agent_write_enabled", True)
    # 不给 `--script` 时 argv 会带上设置里那套 `--provider`：没有 Key 的机器上服务
    # 直接拒绝启动（用例变成"环境不对"），有 Key 的机器上那是一次真实网络接线。
    cfg.set("assistant_harness_script", str(_script(tmp_path)))
    assert cfg.save() is True
    return cfg


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_an_abandoned_assistant_still_gets_its_service_stopped(tmp_path):
    """owner 被丢弃（没有 close）时，测试隔离钩子必须把**它起的**那份服务收掉。

    红：改前这份 supervisor 是私有的、不进任何注册表 —— `reset_shared_supervisors_for_tests()`
    只关 shared 那半边，`serve` 就活到解释器退出之后（真机泄漏 pid 35636 就是这么来的）。
    """
    cfg = _config(tmp_path)
    try:
        # 唯一 profile：这台机器上可能还残留别的测试留下的 `profile:local` 占位（那正是
        # 本批要消灭的现象），同 profile 会连到它身上，把用例变成"环境不对"而不是"泄漏"。
        assistant = session_mod.HarnessAssistant(
            cfg, engine=session_mod.ENGINE_PIPE,
            profile_id=f"profile:leaktest-{os.getpid()}-{id(tmp_path)}")
        assistant.client()                      # 起服务（面板构造期也走这条）
        # `client()` 只是发起连接，进程落进进程表是异步的：一次 `harness_processes()`
        # 快照在长套件里会读到空表（2026-11-29 shard1 实测），那不是产品没起服务。
        # 用条件驱动的 `_wait_started` 等"真的起了"，超时仍为空才是回归——硬断言，
        # 不 skip、也不拿固定 sleep 把同一件事赌成事实。
        cmdlines = _wait_started(tmp_path)
        assert cmdlines, "前置条件不成立：这条路径没有起服务（那就测不到泄漏）"
        assert_scripted(cmdlines)
        assert owned_supervisor_count() >= 1, "自有 supervisor 没有登记，收口钩子看不见它"

        del assistant                           # 丢弃 owner：没有人 close
        reset_shared_supervisors_for_tests()    # conftest 每个用例结束后都调这一条

        remaining = wait_gone(tmp_path)
        assert remaining == set(), (
            f"自有 supervisor 没有被收口，这些进程还在：{sorted(remaining)}")
        assert owned_supervisor_count() == 0
    finally:
        reset_shared_supervisors_for_tests()


def test_replacing_the_lanes_double_does_not_leave_the_panels_service_running(tmp_path):
    """复现原用例的序列：构造面板（顺带起服务）→ 换成假 lane → 收尾后零残留。

    红：改前这条序列会留一个 `serve`（`--root` 就是 tmp_path）。
    """
    cfg = _config(tmp_path)
    panel = None
    try:
        panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
        real_lane = panel._harness_lane
        # 构造面板就会起服务（这条路径本身），而起服务是异步的：等它真的出现在进程表里。
        # "没起服务"在这里是**回归**，不是"这台机器测不了"——所以是硬断言，不是 skip。
        cmdlines = _wait_started(tmp_path)
        assert cmdlines, (
            "面板构造之后必须真的起服务；没起服务说明启动路径坏了（不是缺 provider/二进制）")
        assert_scripted(cmdlines)
        # 与 FAILED 用例同一手法：把真正的 lane 换成假对象（真实 owner 就此被丢弃）
        panel._harness_lane = SimpleNamespace(
            _assistant=SimpleNamespace(workspace=str(tmp_path)),
            assistant=lambda: None,
            plan_items=lambda: None,
            session_metas=lambda: [],
            owns_session=lambda _sid: False,
            clear_history_pager=lambda: None,
            on_close=lambda: False,
            close=lambda: None,
        )
        panel.refresh_status()
        del real_lane
    finally:
        if panel is not None:
            panel.deleteLater()
            _pump_deferred()
        reset_shared_supervisors_for_tests()

    remaining = wait_gone(tmp_path)
    assert remaining == set(), (
        f"面板起的 serve 没有被收口：{sorted(remaining)}")
