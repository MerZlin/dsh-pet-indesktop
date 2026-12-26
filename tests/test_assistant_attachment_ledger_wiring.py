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

from tests.test_assistant_harness_attachments import (
    TEXT,
    _panel,
    _problems,
    _release,
    _send,
)


def _attachment(tmp_path):
    source = tmp_path / "资料.txt"
    source.write_text("原始内容" * 64, encoding="utf-8")
    return source


def _turn_ids(panel) -> tuple:
    ledger = panel._attachment_ledger()
    if ledger is None or not ledger.enabled:
        return ()
    return tuple(str(turn.turn_id) for turn in ledger.turns())


# --------------------------------------------------------------- 1. 账本引用 = pin
def test_the_ledgered_turn_is_pinned_so_prune_cannot_collect_it(tmp_path):
    """真行为：账本记过的那一轮，在回合目录被顶过上限之后仍然在盘上。"""
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = _attachment(tmp_path)
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)

        turn_id = fake.turns[-1].kwargs["turn_id"]
        stage_dir = workspace / stage_mod.ATTACHMENTS_DIR_NAME / turn_id
        assert stage_dir.is_dir(), "这一轮的副本没有落在工作区里"
        assert turn_id in _turn_ids(panel), "账本没有记下这一轮（它就是 pin 的理由）"
        assert turn_id in stage_mod.pinned_turns(workspace), "账本引用着的回合没有被 pin"

        # 后续回合把目录数顶过上限（上限是"最多留几个"，不是"最近几个优先"）
        for index in range(stage_mod.MAX_STAGED_TURNS + 2):
            later = stage_mod.stage(workspace, f"later{index}", [source])
            assert later.ok, later.problems

        assert stage_dir.is_dir(), (
            "账本仍引用着这一轮（重试要按它重挂原附件），副本却被当旧副本收走了")
    finally:
        _release(panel)


def test_prune_is_told_which_turns_the_ledger_still_holds(tmp_path, monkeypatch):
    """契约：`prune()` 的 `live_turns` 必须来自账本，而不是只有当前这一轮。"""
    panel, lane, fake, workspace = _panel(tmp_path)
    seen: list = []
    real_prune = stage_mod.prune

    def spy(workspace_arg, *, keep=(), live_turns=()):
        seen.append(tuple(live_turns))
        return real_prune(workspace_arg, keep=keep, live_turns=live_turns)

    try:
        source = _attachment(tmp_path)
        assert panel.attachments.add_attachments([source]) == [source]
        monkeypatch.setattr(stage_mod, "prune", spy)
        _send(panel, lane)

        turn_id = fake.turns[-1].kwargs["turn_id"]
        assert seen, "消费方一次都没有按账本清场（prune 没被调用）"
        assert turn_id in set().union(*[set(item) for item in seen]), (
            f"prune 没拿到这一轮的 turn_id：{seen}")
        assert set(_turn_ids(panel)) <= set().union(*[set(item) for item in seen])
    finally:
        _release(panel)


def test_a_pin_the_ledger_no_longer_holds_is_released(tmp_path):
    """pin 的语义是"还引用着"：**这本账**淘汰掉的回合必须松手，否则那份副本永不回收。"""
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = _attachment(tmp_path)
        stale = "0123456789abcdef0123456789abcdef"
        assert stage_mod.stage(workspace, stale, [source]).ok
        # 声明者必须是这块面板自己的那本账：pin 只有工作区一份，撤的时候只看声明者
        # （另一个会话的声明这里既读不到、也不该替它决定）。
        owner = panel._attachment_ledger().session_id
        assert stage_mod.pin(workspace, stale, owner=owner, reason="这一轮曾经在账本里")
        assert stale in stage_mod.pinned_turns(workspace)

        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)

        turn_id = fake.turns[-1].kwargs["turn_id"]
        pinned = stage_mod.pinned_turns(workspace)
        assert turn_id in pinned, "账本里这一轮必须 pin 着"
        assert stale not in pinned, f"账本已经不引用它了，pin 必须释放：{pinned}"
    finally:
        _release(panel)


def test_the_ledger_is_the_pins_declared_owner(tmp_path):
    """消费方要按**自己的账本键**声明 pin：别的会话松手时撤不到它（跨会话误撤的根）。"""
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = _attachment(tmp_path)
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)

        turn_id = fake.turns[-1].kwargs["turn_id"]
        owner = panel._attachment_ledger().session_id
        base = workspace / stage_mod.ATTACHMENTS_DIR_NAME
        assert stage_mod._read_state(base)[turn_id].get("pin_owner") == owner, (
            f"pin 没有记下声明者：{stage_mod._read_state(base).get(turn_id)}")

        released, problems = stage_mod.release_stale_pins(
            workspace, (), owner="session:another-session")
        assert (released, problems) == ((), ())
        assert turn_id in stage_mod.pinned_turns(workspace), (
            "另一个会话的松手把这一轮的 pin 撤掉了")
    finally:
        _release(panel)


# --------------------------------------------------------- 2. 删不掉必须说出来
def test_prune_problems_reach_the_user_as_a_persistent_problem(tmp_path, monkeypatch):
    panel, lane, fake, workspace = _panel(tmp_path)
    problem = "turn-9：旧副本没能收回（文件被占用），仍占着 4096 字节"

    def failing_prune(_workspace, *, keep=(), live_turns=()):
        return stage_mod.PruneOutcome(False, problems=(problem,))

    try:
        source = _attachment(tmp_path)
        assert panel.attachments.add_attachments([source]) == [source]
        monkeypatch.setattr(stage_mod, "prune", failing_prune)
        _send(panel, lane)

        visible = _problems(panel)
        assert problem in visible, f"清理失败没有出现在屏上：{visible}"
        assert "附件" in visible, visible
    finally:
        _release(panel)


def test_a_prune_that_cleaned_everything_says_nothing(tmp_path):
    """正面守卫：正常清理不许在屏上留噪音（问题行只在真有问题时出现）。"""
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = _attachment(tmp_path)
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)
        assert "旧副本" not in _problems(panel), _problems(panel)
    finally:
        _release(panel)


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
