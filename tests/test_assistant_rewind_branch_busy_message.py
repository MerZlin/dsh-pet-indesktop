# -*- coding: utf-8 -*-
"""撤回被"分支被占"拒绝时，界面说的是状态，不是"检查你的连接"。

`ExecutionRewind.restore` 的兜底除了 `HarnessRpcError` 这个分支之外只有一句
「无法核对撤回结果，请检查助手连接和文件」。撤回最自然的使用时机——刚看完结果不满
意、点撤回——恰好落在"回合已终态、收尾还没走完"的窗口里，而内核在那里的回答是
`-32002` 带 `runningTurnId`（上一个回合没能证明停干净时还带 `quiescencePending`）。
把这条状态当成连接故障，等于把用户送去查一个并不存在的毛病。

这三个用例都不需要真二进制：被替换的是 client，判决来自内核的应答形状。
"""
from __future__ import annotations

from pet.assistant import harness_rewind
from pet.harness_client.errors import HarnessRpcError, RpcCode


class _ReadyClient:
    """一个 `rewind.read` 判 `ready`、但 `restore` 会按给定错误拒绝的 client。"""

    def __init__(self, error):
        self.error = error
        self.calls = 0

    def read_rewind(self, identity, turn_id):
        return {
            "availability": "ready",
            "entries": [
                {"target": {"normalized": "/workspace/note.txt"},
                 "after": {"digest": "sha256:" + "a" * 64}}
            ],
            "revision": "sha256:" + "b" * 64,
        }

    def attach(self, identity):
        return None

    def restore_rewind(self, identity, turn_id, *, revision, mutation_id):
        self.calls += 1
        raise self.error


def _restore(error):
    rewind = harness_rewind.ExecutionRewind(
        _ReadyClient(error), identity="identity", turn_id="turn:source",
        show_approvals=lambda *_: None,
    )
    return rewind.restore()


def test_a_branch_held_by_a_running_turn_speaks_about_the_turn():
    report = _restore(
        HarnessRpcError(
            RpcCode.PROTOCOL_VIOLATION, "protocol_violation",
            "a turn is already running for this session/branch",
            data={"runningTurnId": "turn:running", "quiescencePending": False},
        )
    )
    assert report.code == "in_progress"
    assert report.reason == "这一轮还没结束，暂时不能撤回"
    assert "连接" not in report.reason


def test_an_unproven_execution_says_it_is_not_settled_yet():
    report = _restore(
        HarnessRpcError(
            RpcCode.PROTOCOL_VIOLATION, "protocol_violation",
            "the previous turn's execution is not proven stopped",
            data={"runningTurnId": "turn:running", "quiescencePending": True},
        )
    )
    assert report.code == "in_progress"
    assert report.reason == "上一个操作还没确认停稳，稍后再撤回"
    assert "连接" not in report.reason


def test_a_fault_that_names_no_turn_keeps_the_connection_sentence():
    """没有 `runningTurnId` 就不是"分支被占"；那时按旧口径说连接，别再猜一个状态。"""
    report = _restore(
        HarnessRpcError(
            RpcCode.PROTOCOL_VIOLATION, "protocol_violation",
            "a turn is already running for this session/branch",
            data={},
        )
    )
    assert report.code == ""
    assert "请检查助手连接和文件" in report.reason
