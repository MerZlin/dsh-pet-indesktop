# -*- coding: utf-8 -*-
"""K4D-FIX：停止的终态证据必须来自**生产路径**，不许测试自己补一条记录。

旧用例的做法有问题：它自己调 `recorder.finish("stopped")`，再断言记录里是
`stopped`——那是"我写什么就断言什么"，证明不了产品真的会把终态收口成 `stopped`。

这里走的是界面上那颗「停止」按钮真正做的事：

    ``ChatService.send(...)`` → ``_Worker(QThread)`` → ``provider.stream(...)``
    → 真实 `ToolRegistry` → 真实工具（写文件 / 复制）
    ``ChatService.stop()`` → ``cancel_event.set()``
    provider 的 ``finally`` → ``recorder.finish(outcome)`` → 落盘

断言都读**磁盘上的记录**（`work_record.load_records`）与**真实文件字节**，
不看测试自己写下的任何东西。三件事各自一条：

1. 未开始的工具不执行（停止在第一个工具之前）——没有文件、也没有成功记录；
2. 同轮后续工具不执行（第一个工具跑完就停）；
3. 已在跑的不可中断提交**做完**，终态如实记为 `stopped`（不是 `completed`）。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from pet.assistant import turn as turn_mod
from pet.assistant import work_record
from pet.chat import agent_tools as at
from pet.chat import fs_directory_ops as dops
from pet.chat import os_transaction
from pet.chat.providers import OpenAICompatibleProvider
from pet.chat.service import ChatService
from pet.config import Config

_SCRIPTED: list = []


class _Scripted(OpenAICompatibleProvider):
    """只替换网络。工具循环、注册表、观察器、终态收口全是生产代码。"""

    def _complete_json(self, payload, config, response_holder):
        if not _SCRIPTED:
            return {"content": "", "tool_calls": []}
        batch = _SCRIPTED.pop(0)
        return {"content": "", "tool_calls": [
            {"id": f"call{index}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            for index, (name, args) in enumerate(batch)
        ]}

    def _stream_answer(self, messages, config, cancel_event, response_holder):
        yield "完成"
        return True

    def _open(self, payload, config, accept):                  # pragma: no cover
        raise AssertionError("这个文件不许真的发请求")


@pytest.fixture()
def assistant(tmp_path):
    """真实助手装配：`Config` → `prepare_turn`（含 K1 记录器）→ 工作区。"""
    config = Config(base=tmp_path / "cfg")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config.set("chat_agent_tools", True)
    config.set("chat_agent_write_enabled", True)
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_agent_fs_roots", str(workspace))
    return config, workspace


def _plan(config):
    return turn_mod.prepare_turn(config, user_text="跑一件事")


def _records(config, plan):
    return work_record.load_records(
        config, plan.session.session_id,
        character_id=turn_mod.session_view.character_id(),
        workspace_hash=work_record.workspace_id_for_runtime(plan.runtime))


def _drive(service, plan, *, on_running=None, timeout=60.0) -> dict:
    """发一回合并泵真实 Qt 事件循环，直到终态信号到达。"""
    from PySide6.QtCore import QEventLoop
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    del app
    finished = threading.Event()
    seen: dict = {"signals": []}

    def mark(name):
        def handler(*_args):
            seen["signals"].append(name)
            finished.set()
        return handler

    service.finished.connect(mark("finished"))
    service.stopped.connect(mark("stopped"))
    service.error.connect(mark("error"))
    loop = QEventLoop()
    service.send(plan.messages, plan.provider_config)
    if on_running is not None:
        on_running(service)
    deadline = time.monotonic() + timeout
    while not finished.is_set() and time.monotonic() < deadline:
        loop.processEvents(QEventLoop.AllEvents, 10)
    while service.has_running_workers() and time.monotonic() < deadline:
        loop.processEvents(QEventLoop.AllEvents, 10)
    assert finished.is_set(), "worker 没有在预算内结束"
    return seen


def test_stopping_before_the_first_tool_records_no_success(assistant):
    """停止在第一个工具之前：文件没有产生，记录里也没有成功条目。"""
    config, workspace = assistant
    target = workspace / "不该出现.txt"
    plan = _plan(config)
    _SCRIPTED[:] = [[("fs_write", {"path": str(target), "content": "不该写"})]]
    service = ChatService(provider=_Scripted())
    seen = _drive(service, plan, on_running=lambda svc: svc.stop())

    assert not target.exists(), "已停止的回合不许执行任何未开始的工具"
    records = _records(config, plan)
    entries = [entry for turn in records for entry in turn.get("entries") or ()]
    assert not [entry for entry in entries if entry.get("ok")], entries
    if records:
        assert records[-1]["outcome"] in ("stopped", "failed"), records[-1]["outcome"]
    assert "stopped" in seen["signals"] or "error" in seen["signals"], seen


def test_stopping_inside_the_first_tool_skips_the_second(assistant, monkeypatch):
    """同轮两个写：在第一个写的提交窗口里按停止 → 第二个写**不许**执行。

    交错点用 `threading.Event`（不用 sleep 轮询）：第一个工具真正进入
    `os_transaction.stage_bytes` 之后才按停止，然后放行——所以"停在这一刻"是确定的，
    "第二个不跑"也是确定的（工具循环在每次调用前检查取消事件）。
    """
    config, workspace = assistant
    first = workspace / "第一个.txt"
    second = workspace / "第二个.txt"
    plan = _plan(config)
    _SCRIPTED[:] = [[
        ("fs_write", {"path": str(first), "content": "第一个"}),
        ("fs_write", {"path": str(second), "content": "第二个"}),
    ]]
    inside = threading.Event()
    proceed = threading.Event()
    real_stage = os_transaction.stage_bytes

    def staged(target, data):
        path = real_stage(target, data)
        inside.set()
        assert proceed.wait(30), "测试装置失效：没有放行"
        return path

    monkeypatch.setattr(os_transaction, "stage_bytes", staged)
    service = ChatService(provider=_Scripted())

    def stop_inside(svc):
        assert inside.wait(30), "第一个工具没有进入提交窗口"
        svc.stop()
        proceed.set()

    _drive(service, plan, on_running=stop_inside, timeout=90)
    assert first.read_text(encoding="utf-8") == "第一个"
    assert not second.exists(), "停止之后不许再执行本轮的下一个工具"
    entries = [entry for turn in _records(config, plan) for entry in turn.get("entries") or ()]
    paths = [str(entry.get("path") or "") for entry in entries]
    assert any("第一个.txt" in path for path in paths), entries
    assert not any("第二个.txt" in path for path in paths), entries


def test_a_running_uninterruptible_write_finishes_and_is_recorded_as_stopped(
        assistant, monkeypatch):
    """已在跑的本地提交做完、文件真的落地，终态由**生产收口**记成 stopped。

    K5 返工后"不可中断"的边界变了：单文件复制现在在**发布之前**有检查点
    （`tx.checkpoint('发布复制结果之前')`，审查第 6 条），所以"在 staging 里按停"
    会干净地停下、什么都不发布——那不是本用例要证明的事。本用例的交错点因此**搬进
    发布段**（`_commit_new_file`，真正的原子提交）：一旦进了这里就不再理会取消，
    必须整份落地。
    """
    config, workspace = assistant
    source = workspace / "大源.bin"
    source.write_bytes(b"K4D-STOP-PAYLOAD-" * 250_000)          # ~4.5 MB：够慢
    target = workspace / "副本.bin"
    plan = _plan(config)
    _SCRIPTED[:] = [[
        ("fs_copy", {"source": str(source), "target": str(target)}),
        ("fs_write", {"path": str(workspace / "停止后不该写.txt"), "content": "不该写"}),
    ]]

    inside = threading.Event()
    proceed = threading.Event()
    real_commit = dops._commit_new_file

    def commit(staged, final_target):
        inside.set()
        assert proceed.wait(30), "测试装置失效：没有放行"
        return real_commit(staged, final_target)

    monkeypatch.setattr(dops, "_commit_new_file", commit)
    service = ChatService(provider=_Scripted())

    def stop_inside_the_tool(svc):
        assert inside.wait(30), "工具没有真正开始"
        svc.stop()                     # 这就是「停止」按钮做的第一件事
        proceed.set()                  # 放行：不可中断的本地提交继续跑完

    seen = _drive(service, plan, on_running=stop_inside_the_tool, timeout=120)

    assert target.exists(), "已经开始的本地复制必须真的落地"
    assert target.read_bytes() == source.read_bytes()
    assert not (workspace / "停止后不该写.txt").exists(), "停止之后不许提交新的写"
    assert "stopped" in seen["signals"], f"终态信号是 {seen['signals']}"

    records = _records(config, plan)
    assert records, "真实收口必须留下记录"
    turn_record = records[-1]
    assert turn_record["outcome"] == "stopped", turn_record["outcome"]
    assert turn_record["finished"] is True
    entries = turn_record.get("entries") or ()
    assert any("副本.bin" in str(entry.get("path") or "") for entry in entries), entries
    assert all("停止后不该写" not in str(entry.get("path") or "") for entry in entries)


def test_the_record_file_lives_under_the_config_dir(assistant):
    """终态记录是**落盘**的（不是内存里的一句断言）。"""
    config, workspace = assistant
    target = workspace / "记录.txt"
    plan = _plan(config)
    _SCRIPTED[:] = [[("fs_write", {"path": str(target), "content": "一次"})]]
    service = ChatService(provider=_Scripted())
    _drive(service, plan)

    path = work_record.record_path(
        config, plan.session.session_id,
        character_id=turn_mod.session_view.character_id())
    assert path is not None and Path(path).is_file(), path
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    assert payload["turns"], payload
    assert payload["turns"][-1]["outcome"] == "completed"
