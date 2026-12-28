# -*- coding: utf-8 -*-
"""`ask_user` **接上界面**：问题卡 / 等待态 / 停止 / 原因码人话。

内核（`pet/chat/agent_ask.py`）与工具（`agent_tools.ask_tool`）由上一批交付，但界面
上一片空白：没有任何装配点注入呈现器，所以工具永远返回 `ask_no_surface`。本文件钉的
是接线之后的五条红线（对应任务书「红线」五条）：

1. **有回调**：问题上屏 → 点一个选项 → 工具拿到回答 → 回合继续（并且**不是**新回合）；
2. **点停止**：等待被中断，工具返回取消语义（`tool_cancelled`），**不挂死**；
3. **超时**：明说「没等到回答」，不是沉默；
4. **没有回调的装配点**（调度器 / 角色扮演）：仍然 `ask_no_surface`，不弹卡、不挂死
   （`turn.prepare_turn` 不给就不注入，默认值一个字都没变）；
5. **等待期间界面文案不是「正在执行」**，而且**原因码不上屏**——九个原因码每一个都
   有一句中文，真实链路（旁白行 → `_on_activity` → 步骤行）里查不到 `ask_` 前缀。

另外两条纪律：不影响既有 12 条斜杠命令（`/stop` 恰恰在最该用的时候被测到）与计划卡
（两张卡同时在消息流里时不互相顶掉、位置顺序稳定）。

三条「不挂死」的证明都靠**带硬超时的等待**：工具在预算内没返回就是用例失败，而不是
让整跑挂住。
"""

from __future__ import annotations

import http.server
import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import plan_mode as pm  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant import turn as asst_turn  # noqa: E402
from pet.chat import agent_ask  # noqa: E402
from pet.chat import agent_progress as ap  # noqa: E402
from pet.chat import agent_tools as at  # noqa: E402
from pet.chat.models import ProviderConfig, WebSearchSettings  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _send  # noqa: E402

app = QApplication.instance() or QApplication([])

QUESTION = "这套素材叫哪个名字？"
OPTIONS = ("肥鱼", "小飞鱼")


# ------------------------------------------------------------------ 支架
def _pump_until(predicate, budget: float = 10.0) -> bool:
    """跑 GUI 事件循环直到条件成立（排队信号只在这段时间里被投递）。"""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return bool(predicate())


def _in_thread(fn):
    """在独立线程里跑（工具线程的替身），返回 ``(线程, 结果箱)``。"""
    box: dict = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 原样带回用例线程
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True, name="ask-ui-test")
    thread.start()
    return thread, box


def _settle(thread, box, budget: float = 15.0):
    """等工具线程返回；没在预算内返回就是**挂死**（用例失败）。"""
    assert _pump_until(lambda: not thread.is_alive(), budget), (
        f"工具挂死了：{budget:.0f} 秒内没有返回")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _tools_ready(tmp_path, cfg):
    """工具面打开（否则 `build_agent_runtime` 返回 None，测得就是"未知工具"）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return workspace


def _dispatch_registry(cfg, session_id, presenter):
    """**真实派发装配点**（`build_registry`）：聊天窗 / 助手 / 角色扮演的同一条路径。"""
    config = ProviderConfig("ask-ui", base_url="http://127.0.0.1:1", model="m")
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = at.build_agent_runtime(
        cfg, "", turn="ask-ui", session=session_id, ask_user=presenter)
    assert config.agent is not None, "工具没挂上：先看 `_tools_ready` 的键"
    return at.build_registry(config)


def _ask(registry, question=QUESTION, options=OPTIONS, **kw):
    args = {"question": question}
    if options is not None:
        args["options"] = list(options)
    args.update(kw)
    return registry.run("ask_user", args)


@pytest.fixture(autouse=True)
def _no_dangling_asks():
    """用例之后关掉可能残留的挂起提问（与内核用例同一条纪律）。"""
    yield
    for ticket in agent_ask.pending_tickets():
        ticket.close("test_teardown")


def _start_pending_ask(panel, service, cfg, *, presenter=None, **kw):
    """开一个回合 + 在**工具线程**上问一句；返回 ``(线程, 结果箱, 呈现器)``。

    呈现器**不从面板的字段里拿**：这里读的是面板真正交给派发的那一个运行环境
    （`panel._active_runtime`）——如果面板没有把呈现器注入回合，`runtime.ask_user`
    就是 None，工具会返回 `ask_no_surface`，这条用例当场红（而不是"测试自己塞了一个
    呈现器，于是生产上没接线也照样绿"）。
    """
    _send(panel, service, "给素材起个名字")
    if presenter is None:
        runtime = getattr(panel, "_active_runtime", None)
        assert runtime is not None, "这一回合没有装配出运行环境（前置不成立）"
        presenter = getattr(runtime, "ask_user", None)
        assert presenter is not None, (
            "面板没有把呈现器注入运行环境：工具会永远返回 ask_no_surface")
    registry = at.ToolRegistry([at.ask_tool(
        _runtime_for(presenter, cfg, panel.current_session_id()))],
        require_args_keys=True)
    thread, box = _in_thread(lambda: _ask(registry, **kw))
    assert _pump_until(lambda: panel.ask_card() is not None), "问题卡没有上屏"
    return thread, box, presenter


def _runtime_for(presenter, cfg, session_id):
    """一个只装了 `ask_user` 的运行环境（工具本身是真的，呈现器是给定的那一个）。"""
    return at.build_agent_runtime(
        cfg, "", turn="ask-ui", session=session_id, ask_user=presenter)


def test_prepare_turn_injects_a_presenter_only_when_one_is_handed_in(tmp_path):
    """默认值一个字都没变：不传 `ask_user=` 就等于"这条路上没人能回答"。"""
    from pet.config import Config

    cfg = Config(base=tmp_path / "cfg")
    _tools_ready(tmp_path, cfg)
    plain = asst_turn.prepare_turn(cfg, user_text="问一句")
    assert plain.runtime is not None
    assert plain.runtime.ask_user is None, "聊天窗/角色扮演不许凭空拿到呈现器"

    seen: list = []

    def presenter(question, ticket):
        seen.append(question)
        ticket.answer("蓝")

    wired = asst_turn.prepare_turn(cfg, user_text="问一句", ask_user=presenter)
    assert wired.runtime.ask_user is presenter, "注入了就必须一路带到运行环境"
    outcome = at.build_registry(wired.provider_config).run(
        "ask_user", {"question": "用哪个颜色？"})
    assert outcome.ok is True and "用户回答：蓝" in outcome.text, outcome.text
    assert seen and seen[0].question == "用哪个颜色？"


# ---------------------------------------------------------------- 真回合的端点
class _AskEndpoint:
    """脚本化 OpenAI 兼容端点：先调 `ask_user`，再要求看到回答，最后说一句结论。"""

    def __init__(self):
        self.requests: list = []
        self.planner_requests: list = []
        self.tool_messages: list = []
        self.blocked_reason = ""
        self.answer_seen = ""
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server 的接口
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw.decode("utf-8"))
                endpoint.requests.append(body)
                if "tools" in body:
                    endpoint.planner_requests.append(body)
                kind, payload = endpoint.respond(body)
                if kind == "json":
                    out = json.dumps({"choices": [{"message": payload}]}).encode()
                else:
                    out = (
                        b"".join(
                            b"data: " + json.dumps({"choices": [item]}).encode() + b"\n\n"
                            for item in payload)
                        + b"data: [DONE]\n\n")
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def respond(self, body):
        messages = body.get("messages") or []
        last = messages[-1] if messages else {}
        role = str(last.get("role") or "") if isinstance(last, dict) else ""
        if "tools" not in body:
            return "sse", [{"delta": {"content": "好，就叫「红」。"}, "finish_reason": "stop"}]
        if role == "tool":
            content = str(last.get("content") or "")
            self.tool_messages.append(content)
            marker = "用户回答："
            if marker not in content:
                self.blocked_reason = (
                    f"工具结果里没有用户的回答：{content[:400]!r}")
            else:
                self.answer_seen = content.split(marker, 1)[1].split("\n", 1)[0].strip()
            return "json", {"role": "assistant", "content": "无需工具"}
        return "json", {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "ask-1",
                "type": "function",
                "function": {
                    "name": "ask_user",
                    "arguments": json.dumps(
                        {"question": QUESTION, "options": ["红", "蓝"],
                         "timeout_s": 30},
                        ensure_ascii=False),
                },
            }],
        }


def _sheet_blocks():
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    return table
