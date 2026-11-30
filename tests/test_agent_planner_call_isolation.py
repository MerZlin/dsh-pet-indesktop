# -*- coding: utf-8 -*-
"""K4D-FIX（P1）：planner 历史压缩**不许动到本轮还没执行的工具参数**。

缺陷现场（真实生产编排）：`providers._tool_rounds` 每跑完**一个**工具就调一次
`_fit_planner_budget(planner)`；超预算时它会把**最新一组 assistant** 的
`tool_calls[].arguments` 原地改成 `{}`。而"最新一组 assistant"正是**本轮**刚追加的
那条消息，它的 `tool_calls` 与执行循环里排队的调用是**同一批 dict**——于是：

    一轮 4 个读取 → 前 3 个结果把 planner 顶过 48 KB → 第 4 个调用拿到 `{}` 执行
    → `tool_args_mismatch`；参数全可选的工具（例如 `fs_write`）会**按缺省值真的动文件**。

修法：执行计划（参数在入队时一次性解析固定）与可裁剪历史（深拷贝）彻底隔离。

这个文件只用**公共编排**验证（`OpenAICompatibleProvider.stream` + 真实 `ToolRegistry`
+ 真实文件），不直接测 fitter 本身；另外顺着 `_complete_json` 的入参观察下一轮的
planner，确认历史**仍然**受预算约束、且 assistant/tool 配对合法。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import providers as providers_mod
from pet.chat.models import ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider

PAGE_CHARS = 20000          # 单个 fs_read 结果的上限（真实工具口径）
BIG_ARG_CHARS = 15000       # 单个工具参数的大小：4 个就把 48 KB 的 planner 顶穿

_SCRIPTED: list = []
_SEEN: list = []
_CALLS: list = []


class _Recorder:
    """生产用的 K1 结果观察接口（`config.work_recorder`）——它就是"工具真跑过"的证据。"""

    def note_tool_call(self, name, args, outcome):
        _CALLS.append({"tool": name, "args": dict(args or {}),
                       "ok": bool(outcome.ok), "code": str(outcome.code or ""),
                       "text": str(outcome.text or "")})

    def finish(self, outcome="completed"):
        _CALLS.append({"finish": outcome})


def _config(workspace: Path) -> ProviderConfig:
    runtime = at.AgentRuntime(fs_roots=(workspace,), write_root=workspace)
    config = ProviderConfig(provider_id="k4d", model="k4d", api_key="")
    config.agent = runtime
    config.work_recorder = _Recorder()
    return config


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：planner 的 JSON 是脚本，工具执行、审计、结果全是真的。"""

    def _complete_json(self, payload, config, response_holder):
        _SEEN.append(list(payload["messages"]))
        if not _SCRIPTED:
            return {"content": "", "tool_calls": []}
        batch = _SCRIPTED.pop(0)
        return {"content": "", "tool_calls": [
            {"id": f"call{index}", "type": "function",
             "function": {"name": name,
                          "arguments": json.dumps(args, ensure_ascii=False)}}
            for index, (name, args) in enumerate(batch)
        ]}

    def _stream_answer(self, messages, config, cancel_event, response_holder):
        yield "完成"
        return True

    def _open(self, payload, config, accept):                 # pragma: no cover
        raise AssertionError("这个文件不许真的发请求")


def _run(config, script):
    _SCRIPTED[:] = list(script)
    _SEEN.clear()
    _CALLS.clear()
    provider = _Scripted()
    list(provider.stream([{"role": "user", "content": "跑"}], config, threading.Event()))
    return [item for item in _CALLS if "finish" not in item]


def _planner_chars(messages) -> int:
    return sum(len(str(item.get("content") or "")) + len(str(item.get("tool_calls") or ""))
               for item in messages)


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    for index in range(4):
        (root / f"page-{index}.log").write_text(
            f"第 {index} 页标记\n" + "内容行内容行内容行\n" * 1600, encoding="utf-8")
    return root


def _expected_payload(index: int) -> str:
    """第 ``index`` 份写入的正文（15 KB 量级：4 个同轮调用就能顶穿 48 KB 的 planner）。"""
    return f"第{index}份的文件标记" + chr(10) + ("行" * 40 + chr(10)) * (BIG_ARG_CHARS // 41)


def _big_write(workspace: Path, index: int) -> tuple:
    return ("fs_write", {"path": str(workspace / f"产出-{index}.txt"),
                         "content": _expected_payload(index)})


def test_every_call_in_a_long_round_receives_its_original_arguments(workspace):
    """一轮 4 个"大参数"调用：**第 4 个也必须拿到原始参数**（落盘内容就是证据）。"""
    config = _config(workspace)
    calls = _run(config, [[_big_write(workspace, index) for index in range(4)]])
    assert len(calls) == 4, f"应当执行 4 个工具，实际 {len(calls)}：{calls}"
    for index, call in enumerate(calls):
        assert call["ok"] is True, f"第 {index + 1} 个调用失败（{call['code']}）：{call['text'][:200]}"
        assert call["args"].get("content") == _expected_payload(index), (
            "参数在历史压缩里被改掉了")
        written = workspace / f"产出-{index}.txt"
        assert written.read_text(encoding="utf-8") == _expected_payload(index), (
            f"{written.name} 落盘内容不是它自己的参数")

    # 历史仍然受预算约束：下一轮请求里的 planner 不许超过上限
    assert _SEEN, "没有观察到下一次 planner 请求"
    assert _planner_chars(_SEEN[0]) <= providers_mod.PLANNER_MAX_CHARS + 4096


def test_history_may_be_shrunk_but_execution_is_not(workspace):
    """历史里被压成 `{}` 是**允许**的；执行侧不许受影响（同一批 dict 已深拷贝隔离）。"""
    config = _config(workspace)
    script = [
        [_big_write(workspace, index) for index in range(4)],
        [("fs_write", {"path": str(workspace / "结果.txt"), "content": "第四轮之后写入"})],
    ]
    calls = _run(config, script)
    assert len(calls) == 5, [item.get("tool") for item in calls]
    assert all(item["ok"] for item in calls[:4]), [item["code"] for item in calls[:4]]
    assert calls[4]["ok"] is True
    assert (workspace / "结果.txt").read_text(encoding="utf-8") == "第四轮之后写入"

    # 第二轮的 planner：被压过的历史里允许出现 `{}`，但配对必须合法
    second = _SEEN[1]
    ids = {str(call.get("id")) for message in second
           if message.get("role") == "assistant"
           for call in (message.get("tool_calls") or [])}
    tool_ids = {str(message.get("tool_call_id")) for message in second
                if message.get("role") == "tool"}
    assert tool_ids <= ids, "tool 响应对不上 assistant.tool_calls（协议破裂）"
    assert len(tool_ids) == 4, tool_ids
    shrunk = [call for message in second if message.get("role") == "assistant"
              for call in (message.get("tool_calls") or [])
              if str(call["function"]["arguments"]).strip() == "{}"]
    assert shrunk, "这一轮的历史本该被压过（夹具没顶到预算，测试失去意义）"
    assert _planner_chars(second) <= providers_mod.PLANNER_MAX_CHARS + 4096


def test_a_write_queued_behind_a_big_read_is_not_executed_with_defaults(workspace):
    """回归到"参数全可选的写工具"：绝不许因为历史压缩而按缺省值动文件。"""
    config = _config(workspace)
    target = workspace / "账单.txt"
    target.write_text("原件\n", encoding="utf-8")
    script = [[_big_write(workspace, index) for index in range(3)] + [
        ("fs_edit", {"path": str(target), "old_text": "原件", "new_text": "改后"}),
    ]]
    calls = _run(config, script)
    assert len(calls) == 4, [item.get("tool") for item in calls]
    assert calls[2]["ok"] is True, calls[2]["text"][:200]
    assert calls[3]["ok"] is True, f"第 4 个调用（编辑）失败：{calls[3]['code']}"
    assert calls[3]["args"].get("old_text") == "原件", calls[3]["args"]
    assert target.read_text(encoding="utf-8") == "改后\n"
