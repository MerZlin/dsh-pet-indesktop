# -*- coding: utf-8 -*-
"""K0：离线确定性编码闭环（找文件 → 读 → 改 → 跑 pytest → 读失败 → 再改 → 复测）。

这条用例只走**既有公共 seam**：
`assistant.turn.prepare_turn` → 真实 `ChatService`（QThread）→ 真实
`OpenAICompatibleProvider._tool_rounds` → 真实 `ToolRegistry` / fs / 写入工具 →
真实 `SessionStore` 持久化。模型端点用脚本化本地 HTTP 服务回放固定决策；
执行器边界用只认 `py_pytest` 固定配方的脚本协调器，真正启动
`python -B -m pytest -p no:cacheprovider test_app.py`。

这不是真实模型能力验收（见报告「尚未验证项」），但它能把「上一回合读到的
正文 / 上一回合的真实 pytest 失败输出，能不能被下一回合继续使用」变成一条
确定性、可先红后绿的机检。

旧实现的红点：第二回合的 planner 只看得到最近几条 user/assistant 对话，
工具读到的文件正文与 pytest 输出都不会进入下一回合。脚本化模型因此在第二
回合明确停下，而不是测试夹具自身报错。
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.agent_exec import recipes  # noqa: E402
from pet.agent_exec.schema import EXE_PLACEHOLDER, ParamRef  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn as asst_turn  # noqa: E402
from pet.chat import agent_tools as agent_tools_mod  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402

#: 测试自建夹具：不读 `.scratch/assistant-k0/repo`（该目录被 `.gitignore` 排除，
#: 干净检出里不存在）。两个 bug 是 K0 剧本的一部分，不是测试环境残留。
_FIXTURE_APP = '''"""Tiny buggy module used by the K0 acceptance chain."""


def add(a, b):
    return a - b


def mul(a, b):
    return a + b
'''

_FIXTURE_TEST = '''from app import add, mul


def test_add():
    assert add(2, 3) == 5


def test_mul():
    assert mul(2, 3) == 6
'''

_USER_TEXTS = (
    "看一下这个项目，找到并读一下负责加法的那段代码",
    "把刚才读到的加法 bug 修掉",
    "跑一下这个项目的 pytest",
    "根据刚才的失败把剩下的 bug 修掉",
    "再跑一次 pytest 确认",
)

_APP_AFTER_FIRST_EDIT = """def add(a, b):
    return a + b
"""


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _no_tools():
    return ("json", {"role": "assistant", "content": "无需工具"})


def _answer(text="收到。"):
    return ("sse", [{"delta": {"content": text}, "finish_reason": "stop"}])


def _last_user(messages):
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            return str(message.get("content") or "")
    return ""


class _ScriptedEndpoint:
    """按真实请求体回放固定决策；记录请求数并暴露「为什么停下」。"""

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.requests: list[dict] = []
        self.planner_requests: list[dict] = []
        self.answer_requests: list[dict] = []
        self.blocked_reason = ""
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server 的接口
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw.decode("utf-8"))
                endpoint.requests.append(body)
                if "tools" in body:
                    endpoint.planner_requests.append(body)
                else:
                    endpoint.answer_requests.append(body)
                kind, *rest = endpoint.respond(body)
                if kind == "json":
                    out = json.dumps({"choices": [{"message": rest[0]}]}).encode()
                else:
                    out = (
                        b"".join(
                            b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"
                            for choice in rest[0]
                        )
                        + b"data: [DONE]\n\n"
                    )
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

    def _block(self, reason: str):
        self.blocked_reason = reason
        return _no_tools()

    def respond(self, body):
        if "tools" not in body:
            return _answer()
        messages = body.get("messages") or []
        if messages and isinstance(messages[-1], dict) and messages[-1].get("role") == "tool":
            # 工具结果已经回灌：模型不再继续调工具，交给正式回答。
            return _no_tools()
        user = _last_user(messages)
        system = str(messages[0].get("content") or "") if messages else ""

        if "看一下这个项目" in user:
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call("k0-list", "fs_list", {"path": str(self.workspace)}),
                        _tool_call(
                            "k0-read-app", "fs_read", {"path": str(self.workspace / "app.py")}
                        ),
                        _tool_call(
                            "k0-read-test",
                            "fs_read",
                            {"path": str(self.workspace / "test_app.py")},
                        ),
                    ],
                },
            )

        if "修掉" in user and "加法" in user:
            if "def add(a, b):" not in system or "return a - b" not in system:
                return self._block(
                    "第二轮缺少上一回合 fs_read 读到的 app.py 正文；"
                    "工作记录没有进入 prepare_turn/planner 请求。"
                )
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k0-edit-add",
                            "fs_edit",
                            {
                                "path": "app.py",
                                "old_text": "def add(a, b):\n    return a - b",
                                "new_text": _APP_AFTER_FIRST_EDIT.rstrip("\n"),
                            },
                        )
                    ],
                },
            )

        if "跑一下" in user and "pytest" in user:
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k0-run-1",
                            "exec_shell",
                            {"recipe_id": "py_pytest", "params": {"target": "test_app.py"}},
                        )
                    ],
                },
            )

        if "失败" in user and "修掉" in user:
            if "test_mul" not in system or "assert 5 == 6" not in system:
                return self._block(
                    "第四轮缺少上一回合真实 pytest 失败输出（test_mul / assert 5 == 6）；"
                    "失败续做所需的工作记录没有跨回合保留。"
                )
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k0-edit-mul",
                            "fs_edit",
                            {
                                "path": "app.py",
                                "old_text": "def mul(a, b):\n    return a + b",
                                "new_text": "def mul(a, b):\n    return a * b",
                            },
                        )
                    ],
                },
            )

        if "确认" in user:
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k0-run-2",
                            "exec_shell",
                            {"recipe_id": "py_pytest", "params": {"target": "test_app.py"}},
                        )
                    ],
                },
            )

        return self._block(f"脚本化模型没有为这条用户消息准备动作：{user!r}")


def _tool_contents(messages) -> str:
    """本回合 planner 已经看到的全部工具结果（只看 role=tool，不猜正文格式）。"""
    return "\n".join(
        str(message.get("content") or "")
        for message in messages
        if isinstance(message, dict) and message.get("role") == "tool"
    )


class _PlannerRoundEndpoint:
    """按 planner 轮次回放决策的本地端点（同一条用户消息里的多轮工具用）。

    `respond(endpoint, body, step)` 返回既有的 `("json"|"sse", ...)` 形态；step 从 0
    开始，只在带 `tools` 的 planner 请求上递增，最终回答请求不占轮次。
    """

    def __init__(self, respond):
        self.respond = respond
        self.requests: list[dict] = []
        self.planner_requests: list[dict] = []
        self.answer_requests: list[dict] = []
        self.blocked_reason = ""
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server 的接口
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw.decode("utf-8"))
                endpoint.requests.append(body)
                if "tools" not in body:
                    endpoint.answer_requests.append(body)
                    kind, *rest = _answer()
                else:
                    endpoint.planner_requests.append(body)
                    kind, *rest = endpoint.respond(
                        endpoint, body, len(endpoint.planner_requests) - 1)
                if kind == "json":
                    out = json.dumps({"choices": [{"message": rest[0]}]}).encode()
                else:
                    out = (
                        b"".join(
                            b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"
                            for choice in rest[0]
                        )
                        + b"data: [DONE]\n\n"
                    )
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

    def block(self, reason: str):
        self.blocked_reason = reason
        return _no_tools()


class _PytestCoordinator:
    """执行器边界的脚本替身：只接受 `py_pytest`，真正跑固定配方的 argv。

    K0 不验证执行授权/确认卡/单槽（那是既有 A 层场景的职责）；这里只替换
    「协调器把配方变成进程」这一段，使 pytest 的真实退出码与输出成为工具结果。
    """

    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        self.results: list[SimpleNamespace] = []
        self.submissions: list[dict] = []

    def _failed(self, code: str, reason: str) -> SimpleNamespace:
        return SimpleNamespace(
            ok=False, status="failed", code=code, reason=reason,
            request_id="", exit_code=None, duration_ms=0.0, out_bytes=0,
            err_bytes=0, truncated=False, stdout=b"", stderr=b"", audit_written=True,
        )

    def submit(self, submission):
        payload = dict(getattr(submission, "payload", {}) or {})
        self.submissions.append(payload)
        recipe_id = str(payload.get("recipe_id") or "")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        target = str(params.get("target") or "")
        if recipe_id != "py_pytest":
            return self._failed("recipe_not_allowed", "K0 只允许固定配方 py_pytest")
        target_path = Path(target)
        if not target or target_path.is_absolute() or ".." in target_path.parts:
            return self._failed("fs_outside_whitelist", "目标必须是工作区相对路径")
        resolved = (self.workspace / target_path).resolve()
        try:
            resolved.relative_to(self.workspace)
        except ValueError:
            return self._failed("fs_outside_whitelist", "目标逃出了工作区")
        if resolved.suffix.lower() != ".py" or not resolved.is_file():
            return self._failed("fs_not_found", "目标 .py 不存在")

        recipe = recipes.recipe_for(recipe_id)
        argv = []
        for token in recipe.argv:
            if isinstance(token, ParamRef):
                argv.append(target)
            elif token == EXE_PLACEHOLDER:
                argv.append(sys.executable)
            else:
                argv.append(str(token))
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                cwd=str(self.workspace),
                capture_output=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._failed("pytest_exec_failed", type(exc).__name__)
        duration_ms = (time.perf_counter() - started) * 1000.0
        stdout = bytes(proc.stdout or b"")
        stderr = bytes(proc.stderr or b"")
        ok = proc.returncode == 0
        result = SimpleNamespace(
            ok=ok,
            status="completed" if ok else "failed",
            code="ok" if ok else "pytest_failed",
            reason="exited",
            request_id=f"k0-{len(self.results) + 1}",
            exit_code=int(proc.returncode),
            duration_ms=duration_ms,
            out_bytes=len(stdout),
            err_bytes=len(stderr),
            truncated=len(stdout) > 8 * 1024 or len(stderr) > 8 * 1024,
            stdout=stdout,
            stderr=stderr,
            audit_written=True,
        )
        self.results.append(result)
        return result


class _FakeExecRuntime:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.bound_turns: list[str] = []

    def bind_turn(self, turn_uid: str) -> None:
        self.bound_turns.append(str(turn_uid or ""))


def _config(tmp_path, endpoint_url, *, rounds=3):
    cfg = Config(base=tmp_path / "config")
    settings = cfg.chat_settings()
    provider = settings.active_config
    provider.base_url = endpoint_url
    provider.model = "k0-scripted"
    provider.timeout = 30.0
    provider.api_key = ""
    cfg.set_chat_settings(settings)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_exec", True)
    cfg.set("chat_agent_write_root", str(tmp_path / "workspace"))
    cfg.set("chat_agent_fs_roots", str(tmp_path / "workspace"))
    if rounds is not None:
        # None = 不写这个键，让用例验证**产品默认值**（P0：默认 10 轮）。
        cfg.set("chat_agent_tool_rounds", rounds)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return cfg


def _drive_turn(app, cfg, session, user_text, *, statuses=None):
    plan = asst_turn.prepare_turn(cfg, user_text=user_text, session=session)
    store = asst_session.store(cfg)
    synced, _absorbed = store.append_messages(session, [plan.user_message])
    if synced is None:
        session.messages.append(plan.user_message)
        store.save(session)
    else:
        session = synced

    service = ChatService(provider=OpenAICompatibleProvider())
    box: dict = {}

    def _finish(_rid, text):
        box["text"] = text
        box["done"] = True

    def _fail(_rid, text):
        box["error"] = text
        box["done"] = True

    def _stopped(_rid):
        box["stopped"] = True
        box["done"] = True

    service.finished.connect(_finish)
    service.error.connect(_fail)
    service.stopped.connect(_stopped)
    if statuses is not None:
        # 轮数上限播报走真实 ChatService.activity（provider 的 StreamEvent.status）。
        service.activity.connect(lambda _rid, kind, text: statuses.append((kind, text)))
    request_id = uuid.uuid4().hex
    service.send(plan.messages, plan.provider_config, request_id=request_id)

    deadline = time.time() + 60.0
    while not box.get("done") and time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert box.get("done"), f"回合没有在预算内结束：{user_text!r}"
    assert "error" not in box, f"回合失败：{box.get('error')}\n消息：{json.dumps(plan.messages, ensure_ascii=False)[:2000]}"
    assert not box.get("stopped"), f"回合被停止：{user_text!r}"

    reply = str(box.get("text") or "")
    message = ChatMessage("assistant", reply)
    synced, _absorbed = store.append_messages(session, [message])
    if synced is None:
        session.messages.append(message)
        store.save(session)
    else:
        session = synced
    # 与 AssistantPanel 的终态收口同一个公共方法（旧实现没有这个属性 → None）。
    recorder = getattr(plan, "work_record", None)
    if recorder is not None:
        recorder.finish("completed")
    service.shutdown()
    for _ in range(4):
        app.processEvents()
        time.sleep(0.005)
    return session, reply, plan


def test_k0_find_read_edit_pytest_failure_resume_retest(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # 用字节写入固定 LF：Windows 文本模式的 newline 转换会把 fs_edit 的
    # "\n" 模板变成不匹配的 CRLF，夹具必须与执行环境换行无关。
    (workspace / "app.py").write_bytes(_FIXTURE_APP.encode("utf-8"))
    (workspace / "test_app.py").write_bytes(_FIXTURE_TEST.encode("utf-8"))
    (workspace / "README.md").write_bytes(b"# K0 self-contained fixture\n")
    coordinator = _PytestCoordinator(workspace)
    exec_runtime = _FakeExecRuntime(coordinator)
    monkeypatch.setattr(
        "pet.chat.exec_runtime.exec_runtime_for", lambda config, **kwargs: exec_runtime
    )

    with _ScriptedEndpoint(workspace) as endpoint:
        cfg = _config(tmp_path, endpoint.url)
        session = asst_session.new_session(cfg, provider_id="k0", system_prompt="")

        responses = []
        for user_text in _USER_TEXTS:
            session, reply, plan = _drive_turn(app, cfg, session, user_text)
            responses.append(reply)
            assert endpoint.blocked_reason == "", (
                f"{user_text!r} 失败：{endpoint.blocked_reason}\n"
                f"system 摘要：{str(plan.messages[0].get('content'))[:2500]}"
            )

        # 两处 bug 都是真的被改掉、两次 pytest 都是真的执行过。
        app_text = (workspace / "app.py").read_text(encoding="utf-8")
        assert "return a + b" in app_text
        assert "return a * b" in app_text
        assert len(coordinator.results) == 2, coordinator.submissions
        first, second = coordinator.results
        assert first.ok is False and first.exit_code != 0
        assert b"test_mul" in first.stdout and b"assert 5 == 6" in first.stdout
        assert second.ok is True and second.exit_code == 0
        assert b"2 passed" in second.stdout or b"2 passed" in second.stderr

        # 请求数：5 回合 × 3 次；工作记录注入不允许新增请求。
        assert len(endpoint.requests) == 15, len(endpoint.requests)
        assert len(endpoint.planner_requests) == 10
        assert len(endpoint.answer_requests) == 5
        assert all(isinstance(reply, str) and reply for reply in responses)

    # 会话持久化：用户与助手消息都真的落盘了（真实 SessionStore 路径）。
    store = asst_session.store(cfg)
    store.flush(10.0)
    reloaded = store.load(session.session_id, asst_session.character_id())
    assert reloaded is not None
    roles = [message.role for message in reloaded.messages]
    assert roles.count("user") == 5
    assert roles.count("assistant") == 5
    assert "收到。" in [m.content for m in reloaded.messages if m.role == "assistant"]


def test_k0_one_turn_uses_seven_tool_rounds_to_find_fix_test_fail_fix_retest(
        tmp_path, monkeypatch):
    """P0 轮数：默认 10 轮必须容得下一次真正的 7 轮编码闭环。

    旧默认 5 轮会在「第二次改完、还没复测」处停下；本用例少一轮都跑不完：
    读多文件 → 改加法 → pytest 失败 → 读回改后文件与失败现场 → 改乘法 →
    复测通过 → 读回最终文件。每一步都检查上一轮的真实工具结果仍在 planner 上下文里。
    """
    app = QApplication.instance() or QApplication([])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_bytes(_FIXTURE_APP.encode("utf-8"))
    (workspace / "test_app.py").write_bytes(_FIXTURE_TEST.encode("utf-8"))
    (workspace / "README.md").write_bytes(b"# seven-round fixture\n")
    coordinator = _PytestCoordinator(workspace)
    exec_runtime = _FakeExecRuntime(coordinator)
    monkeypatch.setattr(
        "pet.chat.exec_runtime.exec_runtime_for", lambda config, **kwargs: exec_runtime
    )

    def respond(endpoint, body, step):
        seen = _tool_contents(body.get("messages") or [])
        if step == 0:
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call("k7-list", "fs_list", {"path": str(workspace)}),
                        _tool_call(
                            "k7-read-app", "fs_read", {"path": str(workspace / "app.py")}
                        ),
                        _tool_call(
                            "k7-read-test",
                            "fs_read",
                            {"path": str(workspace / "test_app.py")},
                        ),
                    ],
                },
            )
        if step == 1:
            if "def add(a, b):" not in seen or "return a - b" not in seen:
                return endpoint.block("第二轮没看到第一轮读到的 app.py 正文")
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k7-edit-add",
                            "fs_edit",
                            {
                                "path": "app.py",
                                "old_text": "def add(a, b):\n    return a - b",
                                "new_text": _APP_AFTER_FIRST_EDIT.rstrip("\n"),
                            },
                        )
                    ],
                },
            )
        if step == 2:
            if "替换第" not in seen:
                return endpoint.block("第三轮没看到 fs_edit 的成功结果")
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k7-run-1",
                            "exec_shell",
                            {"recipe_id": "py_pytest", "params": {"target": "test_app.py"}},
                        )
                    ],
                },
            )
        if step == 3:
            if "test_mul" not in seen or "assert 5 == 6" not in seen:
                return endpoint.block("第四轮没看到上一轮真实 pytest 的失败输出")
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k7-reread-app", "fs_read", {"path": str(workspace / "app.py")}
                        ),
                        _tool_call(
                            "k7-reread-test",
                            "fs_read",
                            {"path": str(workspace / "test_app.py")},
                        ),
                    ],
                },
            )
        if step == 4:
            if "return a + b" not in seen:
                return endpoint.block("第五轮没看到第一次修改后的 app.py")
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k7-edit-mul",
                            "fs_edit",
                            {
                                "path": "app.py",
                                "old_text": "def mul(a, b):\n    return a + b",
                                "new_text": "def mul(a, b):\n    return a * b",
                            },
                        )
                    ],
                },
            )
        if step == 5:
            if "替换第" not in seen:
                return endpoint.block("第六轮没看到第二次 fs_edit 的成功结果")
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k7-run-2",
                            "exec_shell",
                            {"recipe_id": "py_pytest", "params": {"target": "test_app.py"}},
                        )
                    ],
                },
            )
        if step == 6:
            if "2 passed" not in seen:
                return endpoint.block("第七轮没看到复测通过的真实输出")
            return (
                "json",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "k7-final-read", "fs_read", {"path": str(workspace / "app.py")}
                        )
                    ],
                },
            )
        if step == 7:
            if "return a * b" not in seen:
                return endpoint.block("第八轮没看到最终 app.py 的正文")
            return _no_tools()
        return endpoint.block(f"脚本没有为 planner 第 {step + 1} 轮准备动作")

    with _PlannerRoundEndpoint(respond) as endpoint:
        cfg = _config(tmp_path, endpoint.url, rounds=None)
        assert cfg.get("chat_agent_tool_rounds") == agent_tools_mod.DEFAULT_MAX_ROUNDS
        session = asst_session.new_session(cfg, provider_id="k7", system_prompt="")
        statuses: list = []
        session, reply, plan = _drive_turn(
            app,
            cfg,
            session,
            "独立修完两个 bug：先读多个文件，改，跑 pytest，按失败继续改，最后复测。",
            statuses=statuses,
        )
        assert endpoint.blocked_reason == "", (
            f"{endpoint.blocked_reason}\n"
            f"planner 请求数：{len(endpoint.planner_requests)}"
        )
        # 7 个真正的工具轮 + 1 次「没有工具了」的收口规划；旧默认 5 轮到不了这里。
        assert len(endpoint.planner_requests) == 8, len(endpoint.planner_requests)
        assert len(endpoint.answer_requests) == 1
        assert not any(
            kind == "status" and "轮数上限" in text for kind, text in statuses
        ), statuses
        assert reply == "收到。"

    app_text = (workspace / "app.py").read_text(encoding="utf-8")
    assert "return a + b" in app_text
    assert "return a * b" in app_text
    assert len(coordinator.results) == 2, coordinator.submissions
    first, second = coordinator.results
    assert first.ok is False and first.exit_code != 0
    assert b"test_mul" in first.stdout and b"assert 5 == 6" in first.stdout
    assert second.ok is True and second.exit_code == 0
    assert b"2 passed" in second.stdout or b"2 passed" in second.stderr


def test_k0_above_the_hard_cap_reports_the_clamped_limit_and_still_answers(
        tmp_path, monkeypatch):
    """P0 轮数：配置 99 被夹到硬上限 16；第 17 轮不再发规划请求，且如实播报。

    不许无声截断，也不许把「轮数上限」说成「完成」：用户仍拿到一条正式回答，
    但状态行必须写清是 16 轮上限挡住的。
    """
    app = QApplication.instance() or QApplication([])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_bytes(b"cap fixture\n")
    exec_runtime = _FakeExecRuntime(_PytestCoordinator(workspace))
    monkeypatch.setattr(
        "pet.chat.exec_runtime.exec_runtime_for", lambda config, **kwargs: exec_runtime
    )

    def respond(endpoint, body, step):
        return (
            "json",
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    _tool_call(
                        f"cap-{step}",
                        "fs_list",
                        {"path": str(workspace)},
                    )
                ],
            },
        )

    with _PlannerRoundEndpoint(respond) as endpoint:
        cfg = _config(tmp_path, endpoint.url, rounds=99)
        assert cfg.get("chat_agent_tool_rounds") == 99
        session = asst_session.new_session(cfg, provider_id="k-cap", system_prompt="")
        statuses: list = []
        session, reply, plan = _drive_turn(
            app, cfg, session, "一直列目录，别停。", statuses=statuses
        )
        assert endpoint.blocked_reason == ""
        limit = agent_tools_mod.MAX_ROUNDS_LIMIT
        assert limit == 16
        assert len(endpoint.planner_requests) == limit, len(endpoint.planner_requests)
        assert len(endpoint.answer_requests) == 1
        assert len(endpoint.requests) == limit + 1
        hits = [
            text for kind, text in statuses
            if kind == "status" and "已达工具调用轮数上限" in text
        ]
        assert len(hits) == 1, statuses
        assert f"已达工具调用轮数上限（{limit} 轮）" in hits[0], hits[0]
        assert "先按现有资料回答" in hits[0], hits[0]
        assert reply == "收到。"
