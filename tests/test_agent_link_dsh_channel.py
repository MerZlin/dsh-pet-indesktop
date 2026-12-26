# -*- coding: utf-8 -*-
"""DSH v2 可选外部后端：Python 只读投影客户端（D4.5-A10 / B2）。

边界（Astra 裁决，逐条落成用例）：

- 外部 DSH 是**可选后端**，旧只读 jsonl 状态桥仍是桌面状态源，本模块不写本地
  Rust authority、不写本地 assistant 会话库；
- 通道默认不启用：只有本客户端为某个 profile 写了启用文件，Node 侧才监听；
- 每 profile 独立端口 / state / token namespace，跨 profile token 不通用；
- token 只进请求头，且不进日志、异常文本、事件、投影与 state；
- 非回环 origin、端口声明不一致、断连、过期 SSE 一律 fail closed；
- 断连后**不自动重发**未知副作用（``outcome_unknown`` 要显式确认）；
- 外部 approval 不产生任何本地 ``permission_decision``。
"""
from __future__ import annotations

import ast
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CHANNEL = "pet.agent_link.dsh_channel"


# ---------------------------------------------------------------- 假外部端点
class FakeDsh:
    """可控外部端点：真 HTTP（socket 级），按需返回 200/401/410/裸断连。"""

    def __init__(self) -> None:
        self.token = "t" * 40
        self.boot_id = "boot-abc"
        self.requests: list[tuple[str, str]] = []
        self.sse_frames: list[dict] = []
        self.sse_hello: dict | None = None
        self.history_items: list[dict] = []
        self.auth_mode = "ok"          # ok | always401
        self.answer_status = 200
        self.prompt_drop = False        # True = 读完请求就断连（不写响应）
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # -- 生命周期
    def start(self) -> "FakeDsh":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):  # noqa: D401 - 静音
                return

            def _emit(self, code: int, body: dict | bytes) -> None:
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json; charset=utf-8")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()

            def do_GET(self):  # noqa: N802
                outer.requests.append(("GET", self.path))
                if outer.auth_mode == "always401" or self.headers.get("x-pet-token") != outer.token:
                    return self._emit(401, {"ok": False, "error": "bad token"})
                if self.path.startswith("/pet/events"):
                    return self._sse()
                if self.path.startswith("/pet/history"):
                    return self._emit(200, {"ok": True, "items": outer.history_items})
                if self.path.startswith("/pet/approvals"):
                    return self._emit(200, {"ok": True, "items": []})
                if self.path.startswith("/pet/ping"):
                    return self._emit(200, {"ok": True, "bootId": outer.boot_id, "ready": True})
                return self._emit(404, {"ok": False, "error": "not found"})

            def do_POST(self):  # noqa: N802
                outer.requests.append(("POST", self.path))
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                if outer.auth_mode == "always401" or self.headers.get("x-pet-token") != outer.token:
                    return self._emit(401, {"ok": False, "error": "bad token"})
                if self.path.startswith("/pet/prompt"):
                    if outer.prompt_drop:
                        # 关键反例：请求进来了，响应永远不来，连接被关。
                        self.close_connection = True
                        try:
                            self.connection.close()
                        except OSError:
                            pass
                        return
                    return self._emit(200, {"ok": True, "accepted": True})
                if self.path.startswith("/pet/answer"):
                    if outer.answer_status == 410:
                        return self._emit(410, {"ok": False, "error": "expired"})
                    return self._emit(200, {"ok": True})
                if self.path.startswith("/pet/cancel"):
                    return self._emit(200, {"ok": True})
                return self._emit(404, {"ok": False, "error": "not found"})

            def _sse(self):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream; charset=utf-8")
                self.send_header("cache-control", "no-cache")
                self.send_header("connection", "keep-alive")
                self.end_headers()
                hello = outer.sse_hello or {
                    "kind": "hello", "bootId": outer.boot_id, "version": "2.0.0", "reset": False,
                }
                self.wfile.write(b": pet-channel\n\n")
                self.wfile.write(
                    ("data: " + json.dumps(hello) + "\n\n").encode())
                self.wfile.flush()
                for frame in outer.sse_frames:
                    payload = ("id: %s\ndata: %s\n\n"
                               % (frame.get("seq", 1), json.dumps(frame)))
                    self.wfile.write(payload.encode())
                    self.wfile.flush()
                time.sleep(0.05)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # -- 夹具写入
    def write_config(self, profile: Path, **overrides) -> Path:
        cfg = {
            "version": 1,
            "enabled": True,
            "host": "127.0.0.1",
            "port": self.port,
            "askApproval": True,
            "sandboxMode": "",
        }
        cfg.update(overrides)
        path = Path(profile) / ".dsh-pet-channel.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    def write_info(self, profile: Path, **overrides) -> Path:
        info = {
            "version": "2.0.0",
            "bootId": self.boot_id,
            "host": "127.0.0.1",
            "port": self.port,
            "origin": f"http://127.0.0.1:{self.port}",
            "token": self.token,
            "pid": 4242,
            "startedAt": int(time.time() * 1000),
        }
        info.update(overrides)
        path = Path(profile) / ".dsh-pet-channel.info.json"
        path.write_text(json.dumps(info), encoding="utf-8")
        return path


@pytest.fixture()
def fake():
    server = FakeDsh().start()
    yield server
    server.stop()


@pytest.fixture()
def profile(tmp_path):
    root = tmp_path / "profiles" / "web"
    root.mkdir(parents=True)
    return root


def _client(profile: Path, **kwargs):
    from pet.agent_link.dsh_channel import DshChannelClient
    return DshChannelClient(profile, **kwargs)


# ---------------------------------------------------------------- 启用/隔离
def test_module_exists():
    import importlib
    importlib.import_module(CHANNEL)


def test_disabled_by_default_has_no_endpoint(profile):
    """没有启用文件 = 不可用（Node 侧就不会监听）。"""
    from pet.agent_link import dsh_channel

    assert dsh_channel.read_config(profile) is None
    assert dsh_channel.channel_status(profile).available is False
    assert _client(profile).info() is None
    assert not (profile / ".dsh-pet-channel.info.json").exists()


def test_enable_allocates_per_profile_port_and_writes_no_token(profile, tmp_path):
    """启用只写配置（不含 token）；端口按 profile 独立分配。"""
    from pet.agent_link import dsh_channel

    other = tmp_path / "profiles" / "desktop"
    other.mkdir(parents=True)
    cfg_a = dsh_channel.enable_channel(profile, wait_seconds=0.0)
    cfg_b = dsh_channel.enable_channel(other, wait_seconds=0.0)
    assert cfg_a.enabled and cfg_b.enabled
    assert cfg_a.port > 0 and cfg_b.port > 0
    assert cfg_a.port != cfg_b.port, "两个 profile 不得共用固定端口"
    raw = json.loads((profile / ".dsh-pet-channel.json").read_text(encoding="utf-8"))
    assert "token" not in raw and "token" not in json.dumps(raw).lower().replace("askapproval", "")
    # 禁用：配置置 false，info 清掉（不再给桌面端一个看起来活着的端点）
    (profile / ".dsh-pet-channel.info.json").write_text("{}", encoding="utf-8")
    assert dsh_channel.disable_channel(profile) is True
    assert json.loads((profile / ".dsh-pet-channel.json").read_text(encoding="utf-8"))["enabled"] is False
    assert not (profile / ".dsh-pet-channel.info.json").exists()


def test_enable_refuses_non_loopback(profile):
    from pet.agent_link import dsh_channel

    with pytest.raises(dsh_channel.ChannelError) as exc:
        dsh_channel.write_config(profile, dsh_channel.ChannelConfig(
            enabled=True, host="0.0.0.0", port=5000))
    assert "loopback" in str(exc.value)
    assert dsh_channel.read_config(profile) is None


def test_enable_refuses_dangerous_sandbox_override(profile):
    from pet.agent_link import dsh_channel

    with pytest.raises(dsh_channel.ChannelError):
        dsh_channel.write_config(profile, dsh_channel.ChannelConfig(
            enabled=True, host="127.0.0.1", port=5000,
            sandbox_mode="danger-full-access"))


def test_handwritten_non_loopback_config_is_not_usabled(profile):
    """手写配置（绕过写入口）同样不认：读侧也要验。"""
    from pet.agent_link import dsh_channel

    (profile / ".dsh-pet-channel.json").write_text(
        json.dumps({"version": 1, "enabled": True, "host": "192.168.1.5", "port": 5000}),
        encoding="utf-8")
    assert dsh_channel.read_config(profile) is None


def test_port_declaration_mismatch_fails_closed(profile, fake):
    """info 的端口与配置声明的端口不一致 → 判不可用（不猜哪个是真的）。"""
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile, port=fake.port + 1, origin=f"http://127.0.0.1:{fake.port + 1}")
    from pet.agent_link import dsh_channel

    assert dsh_channel.read_info(profile) is None
    assert dsh_channel.channel_status(profile).available is False
    assert _client(profile).info() is None


def test_remote_origin_in_info_fails_closed(profile, fake):
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile, origin="http://10.1.2.3:5000")
    from pet.agent_link import dsh_channel

    assert dsh_channel.read_info(profile) is None


def test_missing_token_in_info_fails_closed(profile, fake):
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile, token="")
    from pet.agent_link import dsh_channel

    assert dsh_channel.read_info(profile) is None


# ---------------------------------------------------------------- 鉴权与泄漏
def test_token_only_in_header(profile, fake):
    """token 只走请求头；query 里不带 token（也就没有 URL 泄漏面）。"""
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    client = _client(profile)
    assert client.ping()["ok"] is True
    assert fake.requests, "应当真的发出请求"
    for _method, path in fake.requests:
        assert "token" not in path, f"请求路径不得带 token: {path}"


def test_token_never_in_errors_logs_or_repr(profile, fake, caplog):
    fake.auth_mode = "always401"
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    client = _client(profile)
    with caplog.at_level("DEBUG"):
        with pytest.raises(Exception) as exc:
            client.ping()
    blob = " ".join([
        str(exc.value), repr(exc.value), getattr(exc.value, "detail", "") or "",
        " ".join(r.getMessage() for r in caplog.records),
        repr(client),
    ])
    assert fake.token not in blob


def test_token_not_echoed_by_ping(profile, fake):
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    body = _client(profile).ping()
    assert fake.token not in json.dumps(body)


# ---------------------------------------------------------------- fail closed
def test_401_is_terminal_and_not_retried(profile, fake):
    """401 不许刷重试：读事件流一次就收手，reason=auth。"""
    fake.auth_mode = "always401"
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    client = _client(profile, timeout=2.0)
    stop = threading.Event()
    frames = []
    for frame in client.events(stop, idle_sleep=0.05):
        frames.append(frame)
        if len(frames) >= 3:
            break
    stop.set()
    assert frames and frames[0]["kind"] == "connection"
    assert frames[0]["ok"] is False and frames[0]["reason"] == "auth"
    assert len([1 for _m, p in fake.requests if p.startswith("/pet/events")]) == 1, (
        "401 只允许试一次，不得进入指数退避重连")


def test_expired_answer_raises_expired(profile, fake):
    fake.answer_status = 410
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    from pet.agent_link import dsh_channel

    with pytest.raises(dsh_channel.ChannelError) as exc:
        _client(profile).answer("req-1", True)
    assert exc.value.reason == "expired"


def test_disconnect_after_prompt_is_outcome_unknown_and_not_resent(profile, fake):
    """断连后未知副作用：状态 unknown，且不自动重发（第二次要显式确认）。"""
    fake.prompt_drop = True
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    from pet.agent_link import dsh_channel

    client = _client(profile, timeout=1.0)
    with pytest.raises(dsh_channel.ChannelError) as exc:
        client.prompt("把这个目录重命名")
    assert exc.value.reason == "outcome_unknown"
    assert client.dispatch_state == "outcome_unknown"

    sends = len([1 for m, p in fake.requests if p.startswith("/pet/prompt")])
    with pytest.raises(dsh_channel.ChannelError) as exc2:
        client.prompt("把这个目录重命名")
    assert exc2.value.reason == "outcome_unknown_requires_ack"
    assert len([1 for m, p in fake.requests if p.startswith("/pet/prompt")]) == sends, (
        "未确认前不得重发")

    # 显式确认后才允许这一次人工重发，且状态回到 idle。
    fake.prompt_drop = False
    assert client.prompt("把这个目录重命名", acknowledge_unknown=True)["ok"] is True
    assert client.dispatch_state == "idle"


def test_unreachable_endpoint_is_not_running_not_unknown(profile, fake):
    """连不上（端口没人）与"发出去不知道结果"必须分开：前者确定没发生。"""
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    fake.stop()
    from pet.agent_link import dsh_channel

    client = _client(profile, timeout=1.0)
    with pytest.raises(dsh_channel.ChannelError) as exc:
        client.prompt("hello")
    assert exc.value.reason in ("not_running", "network")
    assert client.dispatch_state == "idle", "连接被拒说明请求没被受理，不算未知副作用"


# ---------------------------------------------------------------- SSE 投影
def test_sse_reset_triggers_history_backfill_without_duplicates(profile, fake):
    """过期游标 → hello.reset=true → 用 /pet/history 补拉，且不重不漏。"""
    fake.sse_hello = {"kind": "hello", "bootId": fake.boot_id, "version": "2.0.0", "reset": True}
    fake.sse_frames = [
        {"kind": "assistant", "seq": 11, "turn": 1, "step": 1, "text": "新消息"},
    ]
    fake.history_items = [
        {"role": "assistant", "text": "旧消息", "seq": 9, "ts": 1},
        {"role": "user", "text": "新消息", "seq": 11, "ts": 2},
    ]
    fake.write_config(profile, port=fake.port)
    fake.write_info(profile)
    from pet.agent_link.dsh_channel import DshProjection

    client = _client(profile, timeout=2.0)
    projection = DshProjection()
    stop = threading.Event()
    backfills = 0
    for frame in client.events(stop, idle_sleep=0.05):
        projection.apply(frame)
        if projection.needs_backfill:
            projection.ingest_history(client.history(since_seq=projection.last_seq))
            backfills += 1
            stop.set()
            break
    stop.set()
    assert backfills == 1, "reset 必须触发恰好一次历史补拉"
    assert projection.needs_backfill is False
    texts = [item["text"] for item in projection.items()]
    assert texts.count("新消息") == 1, f"补拉不得重复已有帧: {texts}"
    assert "旧消息" in texts
    assert projection.namespace == "dsh-external"
    assert [1 for _m, p in fake.requests if p.startswith("/pet/history")]


def test_projection_is_bounded(profile):
    from pet.agent_link.dsh_channel import DshProjection

    projection = DshProjection(capacity=8)
    for seq in range(1, 40):
        projection.apply({"kind": "assistant", "seq": seq, "text": f"m{seq}"})
    assert len(projection.items()) == 8
    assert projection.items()[-1]["text"] == "m39"


def test_projection_keeps_external_approvals_out_of_local_permission(profile):
    """外部审批在投影里是外部事实，绝不改本地 permission。"""
    from pet.agent_link.dsh_channel import DshProjection

    projection = DshProjection()
    projection.apply({"kind": "approval-request", "seq": 1, "id": "a1",
                      "tool": "bash", "args": "{}", "title": "要跑一下 bash"})
    projection.apply({"kind": "approval-resolved", "seq": 2, "id": "a1", "allow": True})
    items = projection.items()
    assert [i["kind"] for i in items] == ["approval-request", "approval-resolved"]
    for item in items:
        assert item["namespace"] == "dsh-external"
    assert projection.local_permission_changes == 0, (
        "外部 approval 不得产生本地 permission_decision")
    assert not hasattr(projection, "permission_decision")


# ---------------------------------------------------------------- 独立性
def test_module_does_not_touch_local_authority():
    """结构闸：本模块不得 import 本地权威/会话库（只读投影是它的全部职责）。"""
    import importlib.util

    spec = importlib.util.find_spec(CHANNEL)
    assert spec and spec.origin
    tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    forbidden = ("pet.assistant", "pet.harness_client", "pet.chat", "pet.models")
    hits = [m for m in modules if any(m == f or m.startswith(f + ".") for f in forbidden)]
    assert hits == [], f"只读投影客户端不得依赖本地权威模块: {hits}"
    for banned_attr in ("permission_decision", "write_session", "append_message"):
        source = Path(spec.origin).read_text(encoding="utf-8")
        assert banned_attr not in source, f"不得出现本地权威写入点: {banned_attr}"


def test_channel_absent_keeps_local_bridge_working(profile, tmp_path):
    """通道没启用时，旧只读状态桥照常工作（needs_external_process=false 的可执行版）。"""
    from PySide6.QtWidgets import QApplication
    from pet.agent_link import DshMonitor

    QApplication.instance() or QApplication([])
    mon = DshMonitor("dsh", tmp_path / "dsh-pet-standalone")
    mon.events_dir.mkdir(parents=True, exist_ok=True)
    real = mon.events_dir / "dsh-4242.jsonl"
    real.write_text("", encoding="utf-8")
    mon._online = True
    mon._poll()

    ingested: list[dict] = []
    original = mon._on_parsed_record

    def spy(data, cursor=None):
        ingested.append(data)
        return original(data, cursor)

    mon._on_parsed_record = spy
    try:
        with open(real, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "execution/failed", "ts": 2}) + "\n")
        mon._poll()
    finally:
        mon._on_parsed_record = original
        mon.stop()
    assert [row.get("event") for row in ingested] == ["execution/failed"]


def test_free_port_is_loopback_and_unused():
    from pet.agent_link import dsh_channel

    port = dsh_channel.allocate_port()
    assert 0 < port < 65536
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", port))  # 刚分配出去的端口必须能立刻绑
    finally:
        probe.close()
