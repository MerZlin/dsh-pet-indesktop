# -*- coding: utf-8 -*-
"""opencode Go 套餐（issue #368）：``x-opencode-session`` 请求头。

现象：``https://opencode.ai/zen/go/v1`` + Go 订阅 key，"测试连接"固定失败：

    HTTP 400 Request is missing x-opencode-session and cannot be routed efficiently

400 发生在鉴权**之前**（同一把无效 key，Zen 端点有没有这个头都是 401，Go 端点
不带 400 / 带 401），所以卡点纯粹在请求头。opencode 文档要求客户端"用
``x-opencode-session`` 送一个会话级稳定 ID"，用于路由与 prompt 缓存亲和。

五条断言边界：

1. 只有**主机名精确等于** ``opencode.ai`` 或其子域的 base_url 才补这个头；
   ``openrouter.ai`` / ``api.deepseek.com`` / ``127.0.0.1`` / ``opencode.ai.evil.example``
   一个都不许补（"域名里含 open 就补"是本 issue 最贵的误伤方向）；
2. 头值格式合法（32 位小写十六进制）且不含任何控制字符；
3. session 在**同一进程内稳定**（这是 ``opencode_session_id`` 的设计口径，
   理由见该函数 docstring），不随请求重建；
4. ``Authorization`` 行为不回归：opencode 端点两个头并存、其它端点头集合不变；
5. key / session 值不进日志——日志里只有"补了/没补"，没有值本身。
"""

from __future__ import annotations

import http.server
import json
import logging
import re
import threading
import urllib.request

import pytest

from pet import http_util
from pet.chat import providers
from pet.chat.models import ProviderConfig
from pet.chat.providers import (
    OPENCODE_SESSION_HEADER,
    OpenAICompatibleProvider,
    apply_opencode_session,
    is_opencode_endpoint,
    opencode_session_id,
)

#: 会话 ID 的对外格式：32 位小写十六进制（``uuid4().hex``）。
SESSION_RE = re.compile(r"\A[0-9a-f]{32}\Z")
#: 放不进 HTTP 头的字符（与 key 卫生同一判据：C0 控制字符 + DEL）。
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: 形如真 key，确保凭据闸能识别，"不泄漏"类断言才不是空转。
SECRET = "sk-opencode-0123456789"

OPENCODE_BASES = [
    "https://opencode.ai/zen/go/v1",  # issue #368 现场
    "https://opencode.ai/inference/go/openai/v1",  # opencode 文档里的 Go 端点
    "https://opencode.ai/zen/v1",  # Zen（不校验，但同一 provider 家族）
    "https://api.opencode.ai/v1",  # 子域
    "  https://OpenCode.ai/zen/go/v1  ",  # 首尾空白 + 大小写
    "opencode.ai/zen/go/v1",  # 粘贴时漏 scheme
]

NOT_OPENCODE_BASES = [
    "https://api.deepseek.com",
    "https://openrouter.ai/api/v1",
    "http://127.0.0.1:8080/v1",
    "https://opencode.ai.evil.example/v1",  # 前缀像 opencode.ai
    "https://notopencode.ai/v1",  # 后缀像 opencode.ai
    "https://my-opencode-ai.example/v1",
    "https://api.openai.com/v1",
    "",
    "   ",
]


# ------------------------------------------------------------------ 测试脚手架


class _EchoHandler(http.server.BaseHTTPRequestHandler):
    """本地回环 HTTP 服务：记录收到的会话头与 Authorization，回最小 JSON / SSE。"""

    seen_session: list[str] = []
    seen_auth: list[str] = []

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self.seen_session.append(self.headers.get("x-opencode-session", "<missing>"))
        self.seen_auth.append(self.headers.get("Authorization", "<missing>"))
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8", "replace")
        if '"stream": true' in body:
            out = b'data: {"choices":[{"delta":{"content":"pong"}}]}\n\ndata: [DONE]\n\n'
        else:
            out = json.dumps({"choices": [{"role": "assistant", "message": {"content": "pong"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture()
def echo_server():
    """本地回环服务：返回 ``(base_url, seen_session, seen_auth)``。"""
    _EchoHandler.seen_session = []
    _EchoHandler.seen_auth = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (
            f"http://127.0.0.1:{server.server_address[1]}",
            _EchoHandler.seen_session,
            _EchoHandler.seen_auth,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class _FakeResponse:
    """urlopen 的替身：一次性吐出给定 body（够 test_connection / _open 读完）。"""

    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self._sent = False
        self.status = status

    def read(self, _size: int = -1) -> bytes:
        if self._sent:
            return b""
        self._sent = True
        return self._body

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


@pytest.fixture()
def captured(monkeypatch):
    """拦住网络边界并记录发出的 ``Request``：``opencode.ai`` 不该真的被访问。

    这是 issue 里最容易被漏掉的护栏——正向用例的 base_url 是 opencode.ai，
    真发出去等于测试套件向外网发包。这里只留请求对象，不建立连接。
    """
    seen: list[urllib.request.Request] = []

    def _fake_dial(req, *_args, **_kwargs):
        seen.append(req)
        return _FakeResponse('data: {"choices":[{"delta":{"content":"pong"}}]}\n\ndata: [DONE]\n\n'.encode())

    monkeypatch.setattr(http_util, "dial", _fake_dial)
    return seen


@pytest.fixture(autouse=True)
def _no_network_leak(monkeypatch):
    """兜底闸：任何用例都不许真的打到非回环地址（``captured`` 会先把它换掉）。"""
    real_dial = http_util.dial

    def _guarded_dial(req, *args, **kwargs):
        url = str(getattr(req, "full_url", req))
        if "://127.0.0.1" not in url and "://localhost" not in url:
            raise AssertionError(f"测试不允许访问外网：{url}")
        return real_dial(req, *args, **kwargs)

    monkeypatch.setattr(http_util, "dial", _guarded_dial)
    return None


def _config(base_url: str, api_key: str = SECRET, **kwargs) -> ProviderConfig:
    return ProviderConfig("t", base_url=base_url, model="deepseek-v4.1-flash", api_key=api_key, **kwargs)


def _headers_of(req: urllib.request.Request) -> dict[str, str]:
    """请求头 → 全小写键的字典（urllib 会把键改成 ``X-opencode-session``）。"""
    return {str(k).lower(): v for k, v in req.header_items()}


# --------------------------------------------------- 判定函数：命中要严、误伤要空


@pytest.mark.parametrize("base_url", OPENCODE_BASES)
def test_is_opencode_endpoint_matches_opencode_hosts(base_url):
    """(a-1) opencode 家族的主机名（含子域、大小写、漏 scheme、首尾空白）都命中。"""
    assert is_opencode_endpoint(base_url) is True


@pytest.mark.parametrize("base_url", NOT_OPENCODE_BASES)
def test_is_opencode_endpoint_rejects_other_hosts(base_url):
    """(b-1) 非 opencode 主机一律不命中——含 deepseek / openrouter / 本机 / 伪前缀。"""
    assert is_opencode_endpoint(base_url) is False


def test_is_opencode_endpoint_survives_malformed_input():
    """畸形输入不抛异常（只回答"不是"）：这些都会出现在用户手填的 base_url 里。"""
    for garbage in (None, 0, "http://[::1", "https://", "opencode"):
        assert is_opencode_endpoint(garbage) is False


# ------------------------------------------------------------- (a) 命中 endpoint


def test_test_connection_sends_session_header_to_opencode(captured):
    """(a-2) "测试连接"路径：opencode Go 端点带该头，且格式/字符合法。"""
    ok, message = providers.test_connection(_config("https://opencode.ai/zen/go/v1"))
    assert ok is True, message
    assert len(captured) == 1
    headers = _headers_of(captured[0])
    value = headers.get(OPENCODE_SESSION_HEADER)
    assert value is not None, f"opencode 端点没带会话头，实际头：{sorted(headers)}"
    assert SESSION_RE.match(value), value
    assert not CONTROL_RE.search(value)


def test_stream_sends_session_header_to_opencode(captured):
    """(a-3) 对话主路径（``_open``）同样带头——Go 端点缺它在鉴权前就 400。"""
    provider = OpenAICompatibleProvider()
    chunks = list(provider.stream([{"role": "user", "content": "hi"}], _config("https://opencode.ai/zen/go/v1"), threading.Event()))
    assert "".join(chunks) == "pong"
    headers = _headers_of(captured[0])
    assert SESSION_RE.match(headers.get(OPENCODE_SESSION_HEADER, ""))


def test_session_header_is_stable_across_requests(captured):
    """(c) 同一 provider 配置下稳定：两次请求同一个 ID，不逐请求重建。"""
    providers.test_connection(_config("https://opencode.ai/zen/go/v1"))
    providers.test_connection(_config("https://opencode.ai/zen/go/v1"))
    first, second = (_headers_of(req)[OPENCODE_SESSION_HEADER] for req in captured)
    assert first == second
    assert SESSION_RE.match(first)
    # 也等于模块对外暴露的那个进程内 ID（说明来源就是它，不是别处临时生成的）
    assert first == opencode_session_id()


# --------------------------------------------------------- (b) 非 endpoint 不带


@pytest.mark.parametrize("base_url", NOT_OPENCODE_BASES[:-2])
def test_other_endpoints_get_no_session_header(captured, base_url):
    """(b-2) deepseek / openrouter / 自建 127.0.0.1 等端点：头集合里没有这个头。"""
    providers.test_connection(_config(base_url))
    assert len(captured) == 1
    headers = _headers_of(captured[0])
    assert OPENCODE_SESSION_HEADER not in headers
    assert not any(name.lower() == OPENCODE_SESSION_HEADER for name in headers)


def test_loopback_server_receives_no_session_header(echo_server):
    """(b-3) 真实 socket 侧确认：自建端点收到的头里没有它（不是只在对象里缺）。"""
    base_url, seen_session, seen_auth = echo_server
    ok, message = providers.test_connection(_config(base_url))
    assert ok is True, message
    assert seen_session == ["<missing>"]
    assert seen_auth == [f"Bearer {SECRET}"]  # 请求真的发出去了，断言不是空转


def test_apply_opencode_session_is_pure_for_other_endpoints():
    """(b-4) 直调判定/写头函数：非 opencode 端点 returns False 且不改 headers。"""
    headers = {"Authorization": "Bearer x"}
    assert apply_opencode_session(headers, "https://openrouter.ai/api/v1") is False
    assert headers == {"Authorization": "Bearer x"}


# --------------------------------------------------- (d) Authorization 不回归


def test_opencode_request_keeps_authorization(captured):
    """(d-1) 补会话头不能顶掉鉴权头：两个头同时存在。"""
    providers.test_connection(_config("https://opencode.ai/zen/go/v1"))
    headers = _headers_of(captured[0])
    assert headers["authorization"] == f"Bearer {SECRET}"
    assert SESSION_RE.match(headers[OPENCODE_SESSION_HEADER])


def test_non_opencode_request_keeps_authorization(captured):
    """(d-2) 非 opencode 端点：Authorization 照旧，头集合与改动前一致。"""
    providers.test_connection(_config("https://api.deepseek.com"))
    headers = _headers_of(captured[0])
    assert headers["authorization"] == f"Bearer {SECRET}"
    assert set(headers) == {"user-agent", "accept", "accept-language", "cache-control", "pragma", "content-type", "authorization"}


def test_opencode_with_blank_key_sends_session_only(captured):
    """(d-3) 没填 key 时仍补会话头（它跟凭据无关），但不发空 Bearer。"""
    providers.test_connection(_config("https://opencode.ai/zen/go/v1", api_key=""))
    headers = _headers_of(captured[0])
    assert "authorization" not in headers
    assert SESSION_RE.match(headers[OPENCODE_SESSION_HEADER])


# ------------------------------------------------- 头值卫生：控制字符 / 日志


def test_control_char_session_value_is_dropped(caplog):
    """头值含控制字符时不写这个头（宁可 400，也不塞一个能破坏请求行的值）。"""
    headers: dict[str, str] = {}
    with caplog.at_level(logging.DEBUG, logger="pet.chat.providers"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(providers, "opencode_session_id", lambda: "abc\r\nX-Injected: 1")
            assert apply_opencode_session(headers, "https://opencode.ai/zen/go/v1") is False
    assert headers == {}
    assert "X-Injected" not in caplog.text  # 日志只记"丢了头"，不记值


def test_session_value_never_logged(captured, caplog):
    """key 与 session 值都不进日志（``caplog`` 收 DEBUG 级全量）。"""
    with caplog.at_level(logging.DEBUG, logger="pet.chat.providers"):
        providers.test_connection(_config("https://opencode.ai/zen/go/v1"))
    session = opencode_session_id()
    assert session not in caplog.text
    assert SECRET not in caplog.text
