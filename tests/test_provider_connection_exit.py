# -*- coding: utf-8 -*-
"""B5：模型主链路的**唯一连接出口**（`pet.http_util.dial`）。

三条不许破的边界：

1. **死代理不再把对话打死**：系统代理没在跑（加速器退出后注册表还留着代理）时，
   模型请求要能落到真端点上——这正是 `http_util` 存在的理由；`providers` 以前
   自己 `urllib.request.urlopen`，等于绕开了这条兜底。
2. **不叠加传输层重试**：5xx 是服务端对这次请求的答复，换一条路重问就是第二次
   计费；provider 自己的 retry 决策（`retry_decision`）仍然是唯一的重试者。
3. **取消之后不许再冒出第二个计费请求**：换路只在"一个字节都没发出去"时发生，
   而且用户按停之后一次都不许再发。

真 socket：本地回环上起一个 OpenAI 兼容端点，系统代理指向一个**刚关掉**的端口。
"""

from __future__ import annotations

import http.server
import json
import socket
import threading
import urllib.request

import pytest

from pet import http_util
from pet.chat import providers
from pet.chat.models import ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider, ProviderError


@pytest.fixture(autouse=True)
def _clean_transport_state():
    http_util.reset_transport()
    yield
    http_util.reset_transport()


class _Endpoint(http.server.BaseHTTPRequestHandler):
    """最小的 OpenAI 兼容端点：只记录"收到几次请求"，回一条规整 JSON。"""

    protocol_version = "HTTP/1.1"
    hits: list = []
    status: int = 200

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        type(self).hits.append({"path": self.path, "body": body})
        if type(self).status >= 400:
            payload = json.dumps({"error": {"message": "boom"}}).encode()
        else:
            payload = json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "pong"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


class _Server:
    def __init__(self) -> None:
        _Endpoint.hits = []
        _Endpoint.status = 200
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Endpoint)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def hits(self) -> list:
        return _Endpoint.hits

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)


@pytest.fixture
def endpoint():
    server = _Server()
    try:
        yield server
    finally:
        server.stop()


def _dead_proxy_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@pytest.fixture
def dead_system_proxy(monkeypatch):
    port = _dead_proxy_port()
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    return port


def _config(server) -> ProviderConfig:
    return ProviderConfig("t", base_url=server.base_url(), model="m",
                          api_key="sk-test-0123456789", verify_ssl=False, timeout=10.0)


# ---------------------------------------------------------------- 死代理

def test_test_connection_survives_a_dead_system_proxy(endpoint, dead_system_proxy):
    """设置页「测试连接」：系统代理死了也要能连上真端点（它是配置问题的最后一道自检）。"""
    ok, message = providers.test_connection(_config(endpoint), timeout=10.0)
    assert ok is True, message
    assert "连接成功" in message, message
    assert len(endpoint.hits) == 1, endpoint.hits


def test_provider_open_survives_a_dead_system_proxy(endpoint, dead_system_proxy):
    """真实 `_open`：同一条兜底。请求体必须完整到达端点（换路不许吃掉 body）。"""
    provider = OpenAICompatibleProvider()
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}],
               "stream": False}
    response = provider._open(payload, _config(endpoint), "application/json")
    try:
        assert response.status == 200
        decoded = json.loads(response.read().decode("utf-8"))
    finally:
        response.close()
    assert decoded["choices"][0]["message"]["content"] == "pong", decoded
    assert len(endpoint.hits) == 1, endpoint.hits
    sent = json.loads(endpoint.hits[0]["body"].decode("utf-8"))
    assert sent["messages"] == [{"role": "user", "content": "hi"}], sent


# ---------------------------------------------------------------- 计费边界

def test_a_5xx_answer_is_not_retried_on_another_route(monkeypatch):
    """5xx 不换路：一次失败不许变成两次计费请求。"""
    attempts: list[str] = []

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, None)

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    provider = OpenAICompatibleProvider()
    with pytest.raises(ProviderError) as info:
        provider._open({"model": "m", "messages": []},
                       ProviderConfig("t", base_url="http://a.invalid", model="m"),
                       "application/json")
    assert info.value.status == 503, info.value
    assert attempts == ["proxy"], attempts


def test_cancel_before_the_reroute_sends_no_second_request(monkeypatch):
    """用户按停之后：即使代理连不上，也不许再发第二个请求。"""
    attempts: list[str] = []

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    stopped = threading.Event()
    stopped.set()
    provider = OpenAICompatibleProvider()
    with pytest.raises(ProviderError):
        provider._open({"model": "m", "messages": []},
                       ProviderConfig("t", base_url="http://a.invalid", model="m"),
                       "application/json", cancelled=stopped.is_set)
    assert attempts == ["proxy"], attempts


def test_a_live_cancel_callback_still_allows_the_first_reroute(monkeypatch):
    """没被取消时，代理连不上这一条仍然要能换路（别把兜底一起关掉）。"""
    attempts: list[str] = []

    class _Response:
        status = 200

        def read(self, amount=None):
            return b"{}"

        def close(self):
            return None

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            if self.use_proxy:
                raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
            return _Response()

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    provider = OpenAICompatibleProvider()
    response = provider._open({"model": "m", "messages": []},
                              ProviderConfig("t", base_url="http://a.invalid", model="m"),
                              "application/json", cancelled=lambda: False)
    assert response.status == 200
    assert attempts == ["proxy", "direct"], attempts


def test_a_possibly_delivered_failure_is_never_replayed(monkeypatch):
    """说不清有没有送达（超时）时不换路：模型请求不是幂等 GET。"""
    attempts: list[str] = []

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            raise TimeoutError("timed out")

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    provider = OpenAICompatibleProvider()
    with pytest.raises(ProviderError):
        provider._open({"model": "m", "messages": []},
                       ProviderConfig("t", base_url="http://a.invalid", model="m"),
                       "application/json")
    assert attempts == ["proxy"], attempts


def test_providers_do_not_call_urlopen_directly_any_more():
    """静态事实：两个拨号点都收敛到 `http_util.dial`，不再自己 urlopen。"""
    import ast
    from pathlib import Path

    source = (Path(providers.__file__)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    direct = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "urlopen"
    ]
    assert direct == [], f"providers.py 第 {direct} 行还在自己 urlopen"
    dials = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "dial"
    ]
    assert len(dials) == 2, f"模型主链路的连接出口应当只有两处 dial：{dials}"
