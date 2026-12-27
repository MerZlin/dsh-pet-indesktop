# -*- coding: utf-8 -*-
"""计划模式在**默认引擎**上真的关着闸（H0-W76 缺陷 1，真 `pet-harness` 进程）。

`H0-W75-G5-LEGACY-14` §3.1 的真机观测：药丸显示「计划模式 · 规划中」，而 `fs_write`
**没有任何确认卡**就把 `stub-note.txt(35B)` 写出来了。成因是产品侧那道闸只在产品自己的
工具注册表里（`pet/chat/agent_tools.py::plan_mode_refusal`），而默认引擎
（`harness_session.ENGINE_DEFAULT = ENGINE_PIPE`）的工具跑在 Rust 进程里。

这一组用例走**订阅面**而不是内部函数：起真 `pet-harness serve --stdio`，提交带
`planMode: true` 的载荷，看工作区里到底有没有那个文件。

两条用例是同一件事的两半：

* 带 `planMode` → 写**不执行**（文件不存在、operation `not_started`、拒绝理由点名计划
  模式），并且写工具**不在**被提供的工具表里；
* 不带 `planMode` → 同一份脚本、同一个策略，文件照写（原有行为一个字节都没变）。
  这一条是"没把闸门做成全局只读"的反向守卫。

skipif 的理由与其它 `test_harness_client_*` 一致：本机没构建 Harness 时跳过，不是通过。
"""
from __future__ import annotations

import pytest

from pet.assistant import harness_projection as proj
from pet.harness_client import HarnessClient, SessionIdentity, Submission

from tests.test_harness_client_support import (
    categories,
    child_env,
    harness_binary,
    isolated,
    make_identity,
    wait_until,
    write_script,
)

pytestmark = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness is not built on this machine"
)

NOTE = "stub-note.txt"
BODY = "plan mode must not write this\n"


def _write_script(tmp_path, name="write.json"):
    """一份只做一件事的脚本：调 `fs.write` 写 `stub-note.txt`，然后回答。

    `chat`/产物都不需要——"它写了没有"是磁盘上的事实。
    """
    return write_script(
        tmp_path,
        [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "fs.write", "arguments": {"path": NOTE, "content": BODY}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
        name=name,
    )


def _run_turn(tmp_path, payload_extra):
    """起一个真 Harness、提交一轮、等到终态，返回（工作区, 投影, 客户端内的身份）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "root"
    identity = make_identity("session:plan-mode")
    client = HarnessClient.open_stdio(
        str(root),
        env=child_env(tmp_path),
        script=str(_write_script(tmp_path)),
        # yolo：操作员在启动时已经回答了所有 ask。层 A 的拒绝是唯一在 yolo 下仍然生效
        # 的东西——计划模式必须落在那一层，否则"免确认"会把它一起放开。
        approval="allow",
        workspace=str(workspace),
        extra_args=[],
    )
    try:
        client.attach(identity)
        payload = {"text": "write the note"}
        payload.update(payload_extra)
        client.submit(Submission(identity, "submission:plan1", payload))
        terminal = client.wait_for_terminal(identity, timeout=60)
        assert terminal is not None, "the turn never reached a terminal"
        projection = client.projection(identity)
        return workspace, projection, identity
    finally:
        client.close()


def _rows(projection):
    """把线缆投影折成产品的工具行（与助手面板读的是同一份折叠）。"""
    return tuple(proj.HarnessProjection(projection).snapshot().tools)


def test_a_plan_mode_turn_does_not_write(tmp_path):
    """带 `planMode` 的一轮：工作区里没有那个文件，且拒绝理由是"计划模式"。"""
    with isolated(tmp_path):
        workspace, projection, _identity = _run_turn(tmp_path, {"planMode": True})
        written = workspace / NOTE
        assert not written.exists(), (
            "计划模式里 harness 真的写出了 "
            f"{NOTE}（{written.stat().st_size if written.exists() else 0} 字节）："
            "闸门没有落到默认引擎上"
        )
        rows = [row for row in _rows(projection) if row.tool_name == "fs.write"]
        assert rows, f"这次调用必须留一行事实：{[r.tool_name for r in _rows(projection)]}"
        row = rows[0]
        assert row.outcome == "not_started", f"被拒的调用必须记为未开始：{row.outcome}"
        summary = str(getattr(row, "summary", "") or "")
        assert "HG-PLAN-READONLY" in summary, (
            f"拒绝理由必须点名计划模式的规则，界面才说得出人话：{summary!r}"
        )
        # 用户看得见的那一段（展开明细里的"输出"）也带着同一条事实。
        assert "plan mode" in str(row.detail_text), str(row.detail_text)
        assert "turn_terminal" in categories(projection)


def test_the_same_turn_without_plan_mode_still_writes(tmp_path):
    """同一份脚本、同一个策略，只是不带 `planMode`：文件照写（旧行为逐位不变）。"""
    with isolated(tmp_path):
        workspace, projection, _identity = _run_turn(tmp_path, {})
        written = workspace / NOTE
        assert written.exists(), "没有计划模式的一轮必须照旧写出文件"
        assert written.read_text(encoding="utf-8") == BODY
        rows = [row for row in _rows(projection) if row.tool_name == "fs.write"]
        assert rows and rows[0].outcome == "succeeded", (
            f"普通回合的写必须是成功：[{[(r.tool_name, r.outcome) for r in rows]}]"
        )
        assert "HG-PLAN-READONLY" not in str(getattr(rows[0], "summary", "") or "")


def test_a_malformed_plan_flag_is_refused_rather_than_guessed(tmp_path):
    """`planMode: "yes"` 不是授权：拒绝这次提交，不猜"开"也不猜"关"。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        root = tmp_path / "root"
        identity = make_identity("session:plan-mode-bad")
        client = HarnessClient.open_stdio(
            str(root),
            env=child_env(tmp_path),
            script=str(_write_script(tmp_path, name="bad.json")),
            approval="allow",
            workspace=str(workspace),
        )
        try:
            client.attach(identity)
            with pytest.raises(Exception) as caught:
                client.submit(
                    Submission(
                        identity,
                        "submission:plan-bad",
                        {"text": "write it", "planMode": "yes"},
                    )
                )
            assert "planMode" in str(caught.value), str(caught.value)
        finally:
            client.close()
        assert not (workspace / NOTE).exists()
