# -*- coding: utf-8 -*-
"""Qt-free headless 驱动：同一 provider/工具注册表、三种退出码、授权 fail-closed。

网络边界用本地回环 HTTP 端点模拟（不碰真实 provider/凭据）；工具执行是真的，写授权
是真的；另有一条子进程用例在导入层拦截 PySide6，证明 headless 路径一次都没有碰 Qt。
"""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pet import agent_headless
from pet.assistant.namespace import ASSISTANT_NAMESPACE
from pet.chat.agent_tools import build_agent_runtime, build_registry
from pet.chat.models import ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider
from pet.config import APP_DIR_NAME, Config
from pet.harness_client.errors import HarnessTimeout, HarnessTransportClosed

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------- 隔离配置
def _make_config(tmp_path, workspace: Path, *, write_trust="always", exec_enabled=False,
                 base_url="http://127.0.0.1:1", model="fake"):
    base = tmp_path / "appdata"
    config = Config(base=base)
    config.data["chat"] = {
        "enabled": True,
        "active_provider": "fake",
        "providers": {
            "fake": {
                "name": "fake",
                "base_url": base_url,
                "chat_path": "/v1/chat/completions",
                "model": model,
                "api_key_ref": "",
                "api_key": "",
                "timeout": 10.0,
                "verify_ssl": True,
            },
        },
        "web_search": {"enabled": False},
    }
    config.data["feature_activation"] = {"version": 2, "enabled": ["chat", "assistant"]}
    config.data["assistant_persona"] = ""
    config.data["chat_agent_tools"] = True
    config.data["chat_agent_write_enabled"] = True
    config.data["chat_agent_write_root"] = str(workspace)
    config.data["chat_agent_exec"] = exec_enabled
    config.set("chat_agent_exec_trust_mode", "confirm")
    config.set("chat_agent_write_trust_mode", write_trust)
    assert config.save()
    return Config(base=base)


# --------------------------------------------------------------------- 脚本化 provider
class _ScriptedProvider(OpenAICompatibleProvider):
    """只替换网络；planner 的 JSON 是脚本，工具执行、审计、journal 全是真的。"""

    def __init__(self, workspace: Path, *, content="hello"):
        self.workspace = Path(workspace)
        self.content = content
        self.planner_payloads: list[dict] = []
        self.answer_calls = 0

    def _complete_json(self, payload, config, response_holder):
        self.planner_payloads.append(payload)
        if len(self.planner_payloads) == 1:
            arguments = json.dumps(
                {"path": str(self.workspace / "written.txt"), "content": self.content},
                ensure_ascii=False,
            )
            return {"content": "", "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "fs_write", "arguments": arguments},
            }]}
        return {"content": "", "tool_calls": []}

    def _stream_answer(self, messages, config, cancel_event, response_holder):
        self.answer_calls += 1
        yield "finished"
        return True

    def _open(self, payload, config, accept):  # pragma: no cover - 不许真的发请求
        raise AssertionError("headless 测试不许真的发请求")


class _FailingProvider:
    def stream(self, messages, config, cancel_event, response_holder=None):
        raise RuntimeError("simulated provider failure sk-live-not-a-real-key")


# --------------------------------------------------------------------- in-process
def test_headless_completes_with_the_real_tool_registry(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)
    provider = _ScriptedProvider(workspace)
    events: list[dict] = []

    result = agent_headless.run_agent(
        "write a file",
        workspace=workspace,
        config=config,
        provider=provider,
        turn_id="turn-inproc-ok",
        session_id="session-inproc-ok",
        emit=events.append,
    )

    assert result.exit_code == 0, result
    assert result.status == "completed"
    assert (workspace / "written.txt").read_text(encoding="utf-8") == "hello"
    assert result.trace["calls"][0]["tool"] == "fs_write"
    assert result.trace["calls"][0]["code"] == "ok"
    assert provider.answer_calls == 1
    assert set(provider.planner_payloads[0]["tools"][0]) == {"type", "function"}
    assert all({"type", "turn_id"} <= set(event) for event in events)
    assert any(event["type"] == "trace" for event in events)


def test_headless_write_without_surface_fails_closed(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "written.txt"
    target.write_text("keep me", encoding="utf-8")
    config = _make_config(tmp_path, workspace, write_trust="confirm")
    provider = _ScriptedProvider(workspace, content="changed")

    result = agent_headless.run_agent(
        "overwrite the file",
        workspace=workspace,
        config=config,
        provider=provider,
        turn_id="turn-inproc-deny",
        session_id="session-inproc-deny",
    )

    assert target.read_text(encoding="utf-8") == "keep me"
    assert (result.status, result.code, result.exit_code) == ("failed", "no_surface", 1)
    assert result.trace["calls"][0]["tool"] == "fs_write"
    assert result.trace["calls"][0]["unknown"] is False
    assert result.trace["calls"][0]["code"] == "no_surface"
    audit = (config.dir / "chat-agent-audit.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in audit.splitlines() if line.strip()]
    assert any(row["turn"] == "turn-inproc-deny" and row["tool"] == "fs_write"
               and row["code"] == "no_surface" and row["ok"] is False for row in rows)


def test_gui_and_headless_registries_have_the_same_tool_names(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace, exec_enabled=False)

    gui_runtime = build_agent_runtime(
        config, ASSISTANT_NAMESPACE, turn="turn-parity", session="session-parity")
    gui_provider_config = config.chat_settings().active_config
    gui_provider_config.agent = gui_runtime
    gui_names = tuple(build_registry(gui_provider_config).names)

    headless_names = agent_headless.headless_tool_names(config, workspace=workspace)

    assert headless_names == gui_names
    assert "fs_write" in headless_names
    assert "ask_user" in headless_names


def test_three_exit_codes_are_available_from_main(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)

    out = io.StringIO()
    assert agent_headless.main(["--agent"], config=config, stdout=out) == 2

    out = io.StringIO()
    missing = tmp_path / "does-not-exist"
    assert agent_headless.main(
        ["--agent", "x", "--workspace", str(missing), "--json"],
        config=config, stdout=out,
    ) == 2
    assert [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    out = io.StringIO()
    assert agent_headless.main(
        ["--agent", "x", "--workspace", str(workspace), "--json"],
        config=config, provider=_FailingProvider(), stdout=out,
    ) == 1
    failure_events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert any(event["type"] == "error" for event in failure_events)
    assert "sk-live-not-a-real-key" not in out.getvalue()

    out = io.StringIO()
    assert agent_headless.main(
        ["--agent", "x", "--workspace", str(workspace), "--json"],
        config=config, provider=_ScriptedProvider(workspace), stdout=out,
    ) == 0


# --------------------------------------------------------------------- 子进程 / 无 Qt
class _FakeEndpoint:
    """按顺序回放 OpenAI 兼容响应；记录请求体。

    **两种线格式都答**：请求体 `stream` 为真时回 SSE（默认引擎 Harness 走这条），否则回
    一份 JSON 消息（进程内引擎那条路）。脚本的语义（第几个请求给哪个 tool_call / 哪句话）
    只有一份，区别只在打包方式——同一个假端点要能同时当两种客户端的端点。
    """

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[dict] = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(
                    self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8"))
                endpoint.requests.append(body)
                kind, *rest = endpoint.responses.pop(0)
                if kind == "http":
                    status, payload = rest
                    out = payload
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                chunks = rest[0] if kind == "sse" else _message_chunks(rest[0])
                if body.get("stream"):
                    out = b"".join(
                        b"data: " + json.dumps({"choices": [chunk]}, ensure_ascii=False).encode("utf-8") + b"\n\n"
                        for chunk in chunks
                    ) + b"data: [DONE]\n\n"
                else:
                    message = _chunks_message(chunks)
                    out = json.dumps({"choices": [{"message": message}]},
                                     ensure_ascii=False).encode("utf-8")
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


def _answer(text="finished"):
    return ("sse", [{"delta": {"content": text}, "finish_reason": "stop"}])


def _message_chunks(message: dict) -> list[dict]:
    """一条完整消息 → OpenAI 流的若干 chunk（语义不变，只是换个打包）。"""
    calls = message.get("tool_calls") or []
    head: dict = {"role": message.get("role") or "assistant"}
    if calls:
        head["tool_calls"] = [{"index": index, **dict(call)} for index, call in enumerate(calls)]
    elif message.get("content") is not None:
        head["content"] = message["content"]
    finish = message.get("finish_reason") or ("tool_calls" if calls else "stop")
    return [{"delta": head, "finish_reason": None}, {"delta": {}, "finish_reason": finish}]


def _chunks_message(chunks) -> dict:
    """那份 chunk 序列 → 一条完整消息（非流式客户端看到的还是原来那条）。"""
    message: dict = {"role": "assistant", "content": ""}
    calls: list[dict] = []
    for chunk in chunks:
        delta = chunk.get("delta") or {}
        if "content" in delta:
            message["content"] += delta["content"] or ""
        for call in delta.get("tool_calls") or []:
            position = int(call.get("index") or 0)
            while len(calls) <= position:
                calls.append({"id": "", "type": "function",
                              "function": {"name": "", "arguments": ""}})
            entry = calls[position]
            entry["id"] = entry["id"] or str(call.get("id") or "")
            call_function = call.get("function") or {}
            entry["function"]["name"] += call_function.get("name") or ""
            entry["function"]["arguments"] += call_function.get("arguments") or ""
        if chunk.get("finish_reason"):
            message["finish_reason"] = chunk["finish_reason"]
    if calls:
        message["tool_calls"] = calls
    if not calls and not message["content"]:
        message.pop("content")
    return message


def _no_tools():
    return ("json", {"role": "assistant", "content": "no more tools"})


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _subprocess_environment(tmp_path, endpoint_url: str, workspace: Path, *, harness=False):
    home = tmp_path / "home"
    home.mkdir()
    config_root = home
    if sys.platform == "win32":
        config_root = home
    elif sys.platform == "darwin":
        config_root = home / "Library" / "Application Support"
    else:
        config_root = home / ".config"
    config_dir = config_root / APP_DIR_NAME
    config_dir.mkdir(parents=True)
    document = {
        "version": 4,
        "feature_activation": {"version": 2, "enabled": ["chat", "assistant"]},
        "assistant_persona": "",
        "chat": {
            "enabled": True,
            "active_provider": "fake",
            "providers": {
                "fake": {
                    "name": "fake",
                    "base_url": endpoint_url,
                    "chat_path": "/v1/chat/completions",
                    "model": "fake",
                    "api_key_ref": "",
                    "api_key": "",
                    "timeout": 10.0,
                    "verify_ssl": True,
                },
            },
            "web_search": {"enabled": False},
        },
        "chat_agent_tools": True,
        "chat_agent_write_enabled": True,
        "chat_agent_write_root": str(workspace),
        "chat_agent_exec": False,
        "chat_agent_exec_trust_mode": "confirm",
        "chat_agent_write_trust_mode": "always",
    }
    if harness:
        # **默认引擎（Harness）那一档**才需要的东西：它的启动契约是"带 --provider 就必须
        # 有凭据、模型必须有窗口"（`pet-harness serve`：窗口是模型事实，不是默认值）。
        # 这条用例问的是"headless 有没有碰 Qt"，所以夹具按一份**合法**部署写：假 key 只
        # 发给本地回环端点，窗口是这里声明的模型事实。旧引擎那档一个字节都不加。
        document["assistant_harness_approval"] = "allow"
        provider = document["chat"]["providers"]["fake"]
        provider["api_key"] = "sk-headless-qt-free"
        provider["context_window"] = 32768
    (config_dir / "config.json").write_text(
        json.dumps(document, ensure_ascii=False), encoding="utf-8")

    block_dir = tmp_path / "qt-block"
    block_dir.mkdir()
    marker = tmp_path / "qt-import-attempted.txt"
    (block_dir / "sitecustomize.py").write_text(
        "import os\n"
        "import sys\n"
        "marker = os.environ.get('NOPT_QT_MARKER')\n"
        "class Blocker:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'PySide6' or fullname.startswith('PySide6.'):\n"
        "            if marker:\n"
        "                with open(marker, 'a', encoding='utf-8') as handle:\n"
        "                    handle.write(fullname + '\\n')\n"
        "            raise ImportError('PySide6 is blocked in this headless test')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(home)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join([str(block_dir), str(REPO_ROOT)])
    env["NOPT_QT_MARKER"] = str(marker)
    for key in ("QT_QPA_PLATFORM", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        env.pop(key, None)
    return env, marker


def _run_cli(env, workspace: Path, *extra):
    return subprocess.run(
        [sys.executable, "-m", "pet", "--agent", "write hello",
         "--workspace", str(workspace), "--json", *extra],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=90,
    )


def test_cli_is_qt_free_and_emits_json_lines(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("QT-FREE-WORKSPACE-CONTRACT", encoding="utf-8")
    target = workspace / "answer.txt"
    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "",
                  "tool_calls": [_tool_call("c1", "fs_write",
                                            {"path": str(target), "content": "hello"})]}),
        _no_tools(),
        _answer("finished"),
    ]) as endpoint:
        env, marker = _subprocess_environment(tmp_path, endpoint.url, workspace)
        proc = _run_cli(env, workspace)

    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    events = [json.loads(line) for line in lines]
    assert events
    assert all({"type", "turn_id"} <= set(event) for event in events)
    assert any(event["type"] == "trace" for event in events)
    assert target.read_text(encoding="utf-8") == "hello"
    assert "QT-FREE-WORKSPACE-CONTRACT" in endpoint.requests[0]["messages"][0]["content"]
    assert not marker.exists() or marker.read_text(encoding="utf-8") == ""


def test_cli_returns_one_when_the_provider_fails(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with _FakeEndpoint([
        ("http", 400, b'{"error":{"message":"bad request"}}'),
    ]) as endpoint:
        env, _marker = _subprocess_environment(tmp_path, endpoint.url, workspace)
        proc = _run_cli(env, workspace)

    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert any(event["type"] == "turn_finished" and event.get("status") == "failed"
               for event in events)


def test_cli_returns_two_for_an_invalid_workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    invalid = tmp_path / "not-a-directory.txt"
    invalid.write_text("x", encoding="utf-8")
    with _FakeEndpoint([_no_tools(), _answer("unused")]) as endpoint:
        env, _marker = _subprocess_environment(tmp_path, endpoint.url, workspace)
        proc = _run_cli(env, invalid)

    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert any(event["type"] == "error" for event in events)


def test_headless_jsonl_tool_call_carries_tool_result_identity(tmp_path, monkeypatch):
    """投影从 tool_result 载荷补出的工具身份要原样进 headless 的 JSONL tool_call 行。"""
    from types import SimpleNamespace

    from pet.assistant import harness_projection as view_proj
    from pet.assistant import harness_session

    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)
    config.set("assistant_harness_engine", "stdio")

    identity = {
        "profileId": "profile:p1", "instanceId": "instance:i1", "instanceEpoch": 7,
        "backendId": "backend:local-harness", "sessionId": "session:s1",
        "branchId": "branch:b1", "turnId": "turn:t1",
    }

    def envelope(category, payload, sequence):
        return {
            "eventId": f"event:e{sequence}-{category}", "schemaVersion": "g1-events-v1",
            "category": category, "identity": dict(identity), "sequence": sequence,
            "watermark": {"stage": "published"}, "recordedAt": "2026-12-17T00:00:00Z",
            "payload": payload,
        }

    harness = view_proj.HarnessProjection()
    harness.apply(envelope("tool_result", {
        "operationId": "operation:o1", "outcome": "not_started", "pairState": "paired",
        "errorClass": "invalid_input", "toolName": "exec.run",
        "target": {"targetKind": "command", "normalizedTarget": "C:/outside/file"},
    }, 1))
    harness.apply(envelope("turn_terminal", {
        "turnId": "turn:t1", "terminalState": "delivered_unverified",
        "reasonCodes": [{"code": "delivered_without_criteria"}],
        "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                       "executionQuiescent": True, "sideEffectUnknown": False},
        "finalizationAttempts": 0,
    }, 2))
    view = harness.snapshot()

    class _Turn:
        def __init__(self, on_view):
            self.on_view = on_view

        def submit(self):
            return SimpleNamespace(receipt={"receiptId": "receipt:fake"})

        def wait(self, timeout):
            self.on_view(view)
            return view

        def cancel(self, reason=""):
            return None

        def cancel_resolution(self):
            return None

    class _Assistant:
        def __init__(self, *args, **kwargs):
            self._turn = None

        def available(self):
            return True

        def submit_turn(self, *args, on_view=None, **kwargs):
            self._turn = _Turn(on_view)
            return self._turn

        def close(self):
            return None

    monkeypatch.setattr(harness_session, "HarnessAssistant", _Assistant)
    events = []
    agent_headless._run_agent_harness(
        "任务", workspace=workspace, config=config, turn_id="t1", session_id="s1",
        emit=events.append, approval="allow")
    calls = [event for event in events if event["type"] == "tool_call"]
    assert calls, events
    assert all(event["tool"] == "exec.run" for event in calls), calls
    assert all(event["target"] == "C:/outside/file" for event in calls), calls


# ----------------------------------------- 默认引擎（Harness）下的同一条无 Qt 契约
def _harness_run(tmp_path, monkeypatch, *extra):
    """默认引擎下真起一次 CLI（conftest 的 `DSH_PET_ASSISTANT_ENGINE=off` 先撤掉）。

    「默认」是产品事实（`harness_session.ENGINE_DEFAULT = pipe`），所以这一档必须自己有
    用例：上面那条（进程内引擎）证明的是"旧路也不碰 Qt"，不是默认引擎的样子。
    """
    monkeypatch.delenv("DSH_PET_ASSISTANT_ENGINE", raising=False)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("QT-FREE-WORKSPACE-CONTRACT", encoding="utf-8")
    target = workspace / "answer.txt"
    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "",
                  "tool_calls": [_tool_call("c1", "fs_write",
                                            {"path": str(target), "content": "hello"})]}),
        _no_tools(),
        _answer("finished"),
    ]) as endpoint:
        env, marker = _subprocess_environment(tmp_path, endpoint.url, workspace, harness=True)
        proc = _run_cli(env, workspace, *extra)
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return proc, events, target, marker


def test_the_default_harness_engine_keeps_the_cli_qt_free(tmp_path, monkeypatch):
    """默认引擎（Harness）+ 真引擎跑一轮：这次也**一次都没有碰 PySide6**。

    退出码按现有产品契约钉住，不为这条用例改成 0：一轮跑完、写成了文件，但**没有独立判据
    核验过** ⇒ `delivered_unverified` ⇒ `exit 1`。产品从不把"没人核验过"说成成功，所以
    这里断言的就是 1，同时断言文件真的写成了——"被拒也算跑完"是另一种假绿。
    """
    proc, events, target, marker = _harness_run(
        tmp_path, monkeypatch, "--harness-approval", "allow")

    assert not marker.exists() or marker.read_text(encoding="utf-8") == "", (
        "默认引擎这条路上有人 import 了 PySide6："
        f"{marker.read_text(encoding='utf-8') if marker.exists() else ''}")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    finished = [event for event in events if event["type"] == "turn_finished"]
    assert finished, events
    assert finished[-1]["status"] == "delivered_unverified", finished[-1]
    # 第五终态有**自己**的产品码：与第四态 `failed · verification_inconclusive`
    # （有判据、判据给不出结论）共用一个码时，脚本只能看到同码两种终态（2026-12-10）。
    assert finished[-1]["code"] == "turn_delivered_without_criteria", finished[-1]
    assert finished[-1]["code"] != "turn_verification_inconclusive", finished[-1]
    assert target.read_text(encoding="utf-8") == "hello", "授权 allow 时写是真的发生了"
    assert any(event["type"] == "trace" for event in events)


@pytest.mark.parametrize(
    "error, expected_code",
    [
        (HarnessTimeout("no terminal state for session:s1"), "harness_timeout"),
        (HarnessTransportClosed("the harness closed the connection: returncode=37 tail=fatal runtime error"), "harness_transport_closed"),
        (RuntimeError("projection pump broke"), "harness_error"),
    ],
    ids=["timeout", "transport-closed", "other-error"],
)
def test_headless_separates_transport_closed_from_timeout(tmp_path, monkeypatch, error, expected_code):
    from types import SimpleNamespace

    from pet.assistant import harness_session

    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)
    config.set("assistant_harness_engine", "stdio")

    class _Turn:
        def __init__(self, error):
            self.error = error

        def submit(self):
            return SimpleNamespace(receipt={"receiptId": "receipt:fake"})

        def wait(self, timeout):
            raise self.error

        def cancel(self, reason=""):
            return None

    class _Assistant:
        def __init__(self, *args, **kwargs):
            pass

        def available(self):
            return True

        def submit_turn(self, *args, **kwargs):
            return _Turn(error)

        def close(self):
            return None

    monkeypatch.setattr(harness_session, "HarnessAssistant", _Assistant)
    events = []
    result = agent_headless._run_agent_harness(
        "任务", workspace=workspace, config=config, turn_id="t1", session_id="s1",
        emit=events.append, approval="allow")

    assert result.exit_code == agent_headless.EXIT_FAILED
    assert result.code == expected_code
    finished = [event for event in events if event["type"] == "turn_finished"]
    assert finished[-1]["code"] == expected_code
    error_events = [event for event in events if event["type"] == "error"]
    assert error_events[-1]["code"] == expected_code
    if expected_code == "harness_transport_closed":
        assert result.code != "harness_timeout"
        assert result.trace["error"]


def test_the_default_harness_engine_completes_when_the_artifacts_verify(tmp_path, monkeypatch):
    """同一档再给一条**产物核验**（`--verify artifacts`）：判据齐了 ⇒ `completed` ⇒ `exit 0`。

    这条与上一条是一对：退出码跟着**判据有没有**走，不是跟着"引擎是哪个"走。
    """
    proc, events, target, marker = _harness_run(
        tmp_path, monkeypatch, "--harness-approval", "allow", "--verify", "artifacts")

    assert not marker.exists() or marker.read_text(encoding="utf-8") == "", (
        f"默认引擎这条路上有人 import 了 PySide6：{marker.read_text(encoding='utf-8')}")
    finished = [event for event in events if event["type"] == "turn_finished"]
    assert finished, events
    assert finished[-1]["status"] == "completed", (finished[-1], proc.stderr[-2000:])
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert target.read_text(encoding="utf-8") == "hello"


# --------------------------------------- 冻结入口的早分流（真跑入口文件，不是查字符串）
#: 入口收到的参数 = runner 自己的 `sys.argv[3:]`，所以同一个 runner 覆盖所有早分流
#: 参数（`--agent`、`--harness-migrate`，以及以后新增的）。两个桩各钉一件事：
#: `pet.agent_headless.main` 记录**它实际收到的 argv**（入口传错切片立刻暴露），
#: `pet.app.main` 记录"有没有被调用"（被调用就是漏分流：参数被当无名参数吞掉，
#: 桌宠照常起来并驻留）。
_ENTRY_RUNNER = r"""
import json, runpy, sys, types

entry_path, root, *argv = sys.argv[1:]
sys.path.insert(0, root)  # 入口要能 import pet（子进程 cwd 不进 sys.path）
record = {"agent": None, "app_main": None}

agent = types.ModuleType("pet.agent_headless")


def agent_main(argv=None):
    record["agent"] = list(sys.argv[1:] if argv is None else argv)
    return 5


agent.main = agent_main

app = types.ModuleType("pet.app")


def app_main(*args, **kwargs):
    record["app_main"] = list(sys.argv)
    return 99


app.main = app_main

sys.modules["pet.agent_headless"] = agent
sys.modules["pet.app"] = app

sys.argv = ["dsh-pet-standalone", *argv]
exit_code = 0
try:
    runpy.run_path(entry_path, run_name="__main__")
except SystemExit as exc:
    exit_code = exc.code if isinstance(exc.code, int) else 1

print(json.dumps({"exit": exit_code, "agent": record["agent"],
                  "app_main": record["app_main"]}))
"""


def _run_entry(tmp_path, entry: str, argv) -> tuple:
    """→ (runner 的 payload, 入口自己写出的 stdout 行, completed)。

    `payload` 是 runner 的最后一行；它前面的行是入口自己打印的（no-chat 的拒绝行）。
    """
    runner = tmp_path / "_entry_runner.py"
    runner.write_text(_ENTRY_RUNNER, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(runner), str(REPO_ROOT / "packaging" / entry),
         str(REPO_ROOT), *argv],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=180,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    assert lines, f"runner 没有输出（stderr：{completed.stderr}）"
    return json.loads(lines[-1]), lines[:-1], completed


_AGENT_ARGV = ("--agent", "整理这份报告", "--workspace", "ws")


def test_frozen_entry_routes_agent_before_importing_app(tmp_path) -> None:
    """`--agent` 必须在冻结入口分流：走 headless，不把任务正文当普通启动参数丢掉。

    为什么这条不能只靠源码那一路：`pet/__main__._main()` 里有分流，但冻结包的
    `__main__` 是 `packaging/pet_entry.py`，`pet/__main__.py` 在包里根本不参与启动。
    漏了这行的形态是**静默**的：exe 收下 `--agent "<任务>"`，把任务正文当无名参数忽略，
    照常拉起一只桌宠（实测 2026-11-13 D4：包内 `--agent` 启动的是完整 GUI）。
    """
    payload, _events, completed = _run_entry(tmp_path, "pet_entry.py", _AGENT_ARGV)
    assert completed.returncode == 0, completed.stderr
    assert payload["app_main"] is None, "分流后不许再跑正常桌宠 main（任务正文会被丢掉）"
    assert payload["agent"] == list(_AGENT_ARGV), "入口必须把整条 argv 原样交给 headless"
    assert payload["exit"] == 5, "入口必须把 headless 的退出码原样返回"


def test_frozen_no_chat_entry_refuses_agent_instead_of_starting_the_pet(tmp_path) -> None:
    """no-chat 变体跑不了助手，但 `--agent` 必须在冻结入口分流成**显式拒绝**。

    这个变体把 `pet.chat` / `pet.assistant` 整包排除，headless 助手确实起不来，
    所以正确行为不是"假装支持"，也不是"没看见这条参数"：漏分流的形态和 chat 入口
    漏分流是同一个 bug，只是更隐蔽——exe 收下任务正文、照常拉起一只桌宠并驻留，
    调用方既拿不到 JSON 也拿不到退出码（2026-11-13 D4 实测：打包产物 `--agent
    --json` 22 秒后仍在 GUI 事件循环，stdout 0 行）。
    """
    payload, events, completed = _run_entry(tmp_path, "pet_entry_no_chat.py", _AGENT_ARGV)
    assert completed.returncode == 0, completed.stderr
    assert payload["app_main"] is None, "拒绝也要在 import pet.app 之前，不许退化成启动桌宠"
    assert payload["exit"] == 2, "按配置错退出（与 agent_headless 的 EXIT_CONFIG 同一语义）"
    refusals = [json.loads(line) for line in events if line.lstrip().startswith("{")]
    assert any(event.get("code") == "agent_unavailable_in_variant" for event in refusals), (
        f"必须给出机器可读的拒绝原因，实际 stdout：{events}")


def _migration_argv(tmp_path, shape: str) -> tuple:
    """`--harness-migrate` 的四种 argv 形态。

    入口的判据只看"argv 里有没有逐字等于 `--harness-migrate` 的 token"，所以这几种
    形态都该走同一条分流；形态本身留给下游解析器（本文件不再往下断言，真迁移在
    `tests/test_harness_migration_cli.py` 里跑子进程）。
    """
    source = tmp_path / "legacy" / "assistant"
    bundle = tmp_path / "bundle"
    tails = {
        "bare": (),
        "apply": ("--apply",),
        "paths": ("--source", str(source), "--bundle", str(bundle)),
        "help": ("-h",),
    }
    return ("--harness-migrate", *tails[shape])


@pytest.mark.parametrize("shape", ("bare", "apply", "paths", "help"))
def test_frozen_entry_routes_harness_migrate_before_importing_app(tmp_path, shape) -> None:
    """`--harness-migrate` 必须在**冻结 chat 入口**分流到 `agent_headless.main`。

    为什么不能只留 `test_frozen_entries_dispatch_the_same_early_flags` 那条：它查的是
    源文件里有没有这个字符串。字符串在注释里、在 `from pet.app import main` **之后**、
    或者判据写成 `sys.argv`（把进程名也算进去）却漏了 `sys.argv[1:]`，它都照样绿，
    而打包产物里这条命令仍然静默拉起桌宠（2026-11-27 发现的就是这类缺口：分流表只在
    `pet/__main__.py` 里，两个冻结入口零命中）。

    这条真跑入口文件，钉三件行为事实：桌宠 main 一次都没被调用；入口交给 headless 的
    是**整条 argv 原样**（含 `--harness-migrate` 本身，不吞不改序）；退出码原样返回
    （桩返回 5，入口必须还 5——不是 0，也不是 1）。
    """
    argv = _migration_argv(tmp_path, shape)
    payload, _events, completed = _run_entry(tmp_path, "pet_entry.py", argv)
    assert completed.returncode == 0, completed.stderr
    assert payload["app_main"] is None, (
        "分流后不许再跑正常桌宠 main：参数会被当无名参数吞掉，进程驻留且没有 JSON")
    assert payload["agent"] == list(argv), (
        f"入口必须把整条 argv 原样交给 agent_headless.main，实际：{payload['agent']}")
    assert payload["exit"] == 5, "入口必须把 agent_headless 的退出码原样返回"


@pytest.mark.parametrize("shape", ("bare", "apply", "paths", "help"))
def test_frozen_no_chat_entry_refuses_harness_migrate(tmp_path, shape) -> None:
    """no-chat 变体没有迁移器，`--harness-migrate` 必须在入口**显式拒绝**。

    迁移器与导入器都在 `pet.assistant`，这个变体整包排除（`scripts/build_onedir.ps1`
    的 `$excludes`），所以正确行为是"一行机器可读的拒绝 + 退出码 2"，不是假装支持，
    也不是没看见：漏这条分流的形态同样是拉起一只桌宠并驻留，调用方既没有 JSON 也没有
    退出码。

    拒绝行的 `code` 是闭集码（消费方据此区分"这个变体没有这项能力"与"任务自己失败"）；
    `-h` 同样拒绝、**不印用法**——那段用法承诺"建束 → 校验 → 导入"，本变体一步也走不到，
    印出来就是承诺做不到的事。
    """
    argv = _migration_argv(tmp_path, shape)
    payload, events, completed = _run_entry(tmp_path, "pet_entry_no_chat.py", argv)
    assert completed.returncode == 0, completed.stderr
    assert payload["app_main"] is None, "拒绝也要在 import pet.app 之前，不许退化成启动桌宠"
    assert payload["exit"] == 2, "按配置错退出（与 agent_headless 的 EXIT_CONFIG 同一语义）"
    refusals = [json.loads(line) for line in events if line.lstrip().startswith("{")]
    assert len(refusals) == 1, f"拒绝只许一行 JSON，实际 stdout：{events}"
    assert refusals[0]["code"] == "migration_unavailable_in_variant", refusals[0]
    assert refusals[0]["exit_code"] == 2 and refusals[0]["type"] == "error", refusals[0]
    assert "用法:" not in "\n".join(events), "本变体不印自己做不到的用法"


def test_frozen_entries_dispatch_the_same_early_flags() -> None:
    """两个冻结入口与 `pet/__main__._main()` 的早分流清单必须逐条对齐。

    三个入口各抄一份分流表是现状；漏抄一条的形态是静默跑成桌宠，而不是报错。
    2026-11-13 D4 的 `--agent` 就是这么漏的（chat 入口漏、no-chat 入口直到收尾
    还漏）。这条用例把"清单一致性"变成红灯，新增早分流参数时三处都要落地。

    `--harness-migrate` 是 2026-11-27 补进清单的那一条：它当时只在 `pet/__main__.py`
    有分流，两个冻结入口零命中——打包产物里 `--harness-migrate` 会静默拉起桌宠。
    no-chat 变体没有迁移器（`pet.assistant` 已排除），但那条分流仍要落地：它给的
    是**显式拒绝**（一行 JSON + 退出码 2），不是"没看见这个参数"。

    这条只管"清单对齐"，**不是**分流与否的证据：字符串出现在注释里、在
    `from pet.app import main` 之后、或判据写成 `sys.argv` 都会让它照样绿。行为证据是
    同文件的两条 `test_frozen_*_harness_migrate*`（真跑入口文件）与
    `tests/test_harness_migration_cli.py` 的真子进程用例。
    """
    flags = ("--agent", "--harness-migrate", "--uninstall-cleanup", "--settings",
             "--ocr-worker")
    for name in ("packaging/pet_entry.py", "packaging/pet_entry_no_chat.py",
                 "pet/__main__.py"):
        source = (REPO_ROOT / name).read_text(encoding="utf-8")
        missing = [flag for flag in flags if flag not in source]
        assert not missing, f"{name}: 早分流缺 {missing}"
