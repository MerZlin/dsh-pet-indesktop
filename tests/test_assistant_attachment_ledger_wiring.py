# -*- coding: utf-8 -*-
"""X6：附件账本必须由**消费方**接上（live_turns / pin / prune.problems / headless 取消）。

Lane AT 在 `pet/assistant/harness_attachments.py` 里已经把账本那半边做好并明确停手：
`prune(workspace, live_turns=...)` 认"调用方知道还活着的回合"、`pin()` 是显式的引用声明、
`PruneOutcome.problems` 是删不掉的如实账。缺的是**消费方**——

1. 账本记下这一轮之后要 `pin()` 它：被账本引用着的副本是"重试还要用的那一份"，
   过了 `MAX_STAGED_TURNS` 也不许被当旧副本收走；
2. `prune()` 要拿到**账本里的 turn_id**（不是只有当前这一轮）：界面重开/重试读的是账本，
   账本里有 = 还活着；
3. `result.prune.problems` 必须出现在面板上（删不掉不是"上界成立"，是一件要告诉用户的
   事实）——AT 那一侧已经如实返回，不许在这里被吞掉；
4. headless 的 `stage()` 调用要能传取消与截止时间（B08 的复制循环参数），否则 Ctrl+C
   落在长复制里就只有等它读完。
"""

from __future__ import annotations

import time

import pytest

from pet.assistant import harness_attachments as stage_mod
from pet.assistant import harness_lane as lane_mod

from tests.test_assistant_harness_attachments import TEXT, _problems, _release, _send


def _attachment(tmp_path):
    source = tmp_path / "资料.txt"
    source.write_text("原始内容" * 64, encoding="utf-8")
    return source


def _turn_ids(panel) -> tuple:
    ledger = panel._attachment_ledger()
    if ledger is None or not ledger.enabled:
        return ()
    return tuple(str(turn.turn_id) for turn in ledger.turns())


# ------------------------------------------------------------- 3. headless 取消
def test_headless_staging_accepts_a_cancel_probe_and_a_deadline(tmp_path, monkeypatch):
    from pet import agent_headless as headless

    workspace = tmp_path / "ws"
    workspace.mkdir()
    source = _attachment(tmp_path)
    captured: dict = {}
    real_stage = stage_mod.stage

    def spy(workspace_arg, turn_id, paths, *, cancel=None, deadline=None):
        captured["cancel"] = cancel
        captured["deadline"] = deadline
        return real_stage(workspace_arg, turn_id, paths)

    monkeypatch.setattr(stage_mod, "stage", spy)
    headless._stage_attachments(str(workspace), "turn-1", [source],
                                cancel=lambda: False, deadline=time.monotonic() + 30)
    assert callable(captured["cancel"])
    assert captured["deadline"] is not None


def test_headless_staging_stops_when_cancelled(tmp_path):
    from pet import agent_headless as headless

    workspace = tmp_path / "ws"
    workspace.mkdir()
    source = _attachment(tmp_path)

    with pytest.raises(headless.ConfigError) as error:
        headless._stage_attachments(str(workspace), "turn-2", [source],
                                    cancel=lambda: True)
    assert "取消" in str(error.value), str(error.value)
    root = workspace / stage_mod.ATTACHMENTS_DIR_NAME
    leftovers = sorted(root.glob("*/*")) if root.is_dir() else []
    assert leftovers == [], f"取消之后不许留下半份副本：{leftovers}"


def test_headless_staging_honours_an_expired_deadline(tmp_path):
    from pet import agent_headless as headless

    workspace = tmp_path / "ws"
    workspace.mkdir()
    source = _attachment(tmp_path)

    with pytest.raises(headless.ConfigError) as error:
        headless._stage_attachments(str(workspace), "turn-3", [source],
                                    deadline=time.monotonic() - 1)
    assert "超时" in str(error.value), str(error.value)


def test_the_headless_stop_surface_can_answer_the_copy_loop():
    """复制循环问的那个判据：`HeadlessStop.cancelled()`（信号一到就为真）。"""
    from pet import agent_headless as headless

    events: list = []
    stop = headless.HeadlessStop(events.append, "turn-4")
    try:
        assert stop.cancelled() is False
        stop.request("stopsignal")
        assert stop.cancelled() is True
    finally:
        stop.close()


def test_the_harness_turn_installs_the_stop_surface_before_staging():
    """源码守卫：停止面必须在复制**之前**装好，否则长复制里 Ctrl+C 无处可落。"""
    import inspect

    from pet import agent_headless as headless

    source = inspect.getsource(headless._run_agent_harness)
    assert source.index("HeadlessStop(") < source.index("_stage_attachments("), (
        "停止面仍然在附件复制之后才安装")
    assert "cancel=" in source, "复制没有拿到取消判据"
