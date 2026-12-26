# -*- coding: utf-8 -*-
"""B5 网络公共层：换路重建请求、直连钉子过期、安全重定向、唯一连接出口。

这里的用例全部**不打真外网**：要么用替换的 opener 工厂数"到底 open 了几次、
每次拿到的是不是同一个对象"，要么起一个真的本地 HTTP 服务端 + 一个**真的死掉
的代理端口**（刚 bind 过、立刻 close 的 127.0.0.1 端口），走真 socket。

判据是"能不能数出来"，不是"看起来像成功"：

1. 代理→直连换路时**每次都要重建 Request**（``ProxyHandler`` 会就地改写
   ``req.host``/``req.selector``，复用同一个对象等于再拨一次代理）；
2. 直连钉子有**期限**（45 s），过期后重新试系统代理；服务器有答复
   （``HTTPError``）不换传输方式；
3. 重定向限跳数、禁止 HTTPS→HTTP 降级、跨源剥敏感头；
4. 模型主链路的连接出口只有一个，且**不叠加传输层 5xx 重试**；取消之后
   不许再发任何一次请求。
"""

from __future__ import annotations

import http.server
import socket
import threading
import urllib.error
import urllib.request

import pytest

from pet import http_util


@pytest.fixture(autouse=True)
def _clean_transport_state():
    """每个用例都从"没有固定直连结论"开始，结束后也不给别人留状态。"""
    http_util.reset_transport()
    yield
    http_util.reset_transport()


# ---------------------------------------------------------------- 本地真服务端

class _Recorder(http.server.BaseHTTPRequestHandler):
    """真 socket 上的真 HTTP 服务端：把收到的请求原样记下来。"""

    protocol_version = "HTTP/1.1"
    received: list = []
    routes: dict = {}

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        type(self).received.append({
            "method": method,
            "path": self.path,
            "body": body,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        route = type(self).routes.get(self.path)
        if callable(route):
            status, extra_headers, payload = route(self)
        else:
            payload = f"{method}-OK:{len(body)}".encode()
            status, extra_headers = 200, {}
        self.send_response(status)
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)

    def do_GET(self):      # noqa: N802
        self._handle("GET")

    def do_POST(self):     # noqa: N802
        self._handle("POST")

    def do_HEAD(self):     # noqa: N802
        self._handle("HEAD")

    def log_message(self, *args):
        return


class _Server:
    def __init__(self) -> None:
        _Recorder.received = []
        _Recorder.routes = {}
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def received(self) -> list:
        return _Recorder.received

    def route(self, path: str, handler) -> None:
        _Recorder.routes[path] = handler

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)


@pytest.fixture
def server():
    instance = _Server()
    try:
        yield instance
    finally:
        instance.stop()


def _dead_proxy_port() -> int:
    """一个"刚还在、现在没人听"的端口：等价于加速器开了系统代理但进程不在。"""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@pytest.fixture
def dead_system_proxy(monkeypatch):
    """让系统代理指向一个死端口，并抹掉本机代理绕过表的机器状态差异。"""
    port = _dead_proxy_port()
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("NO_PROXY", "")
    # ProxyOverride（注册表）属于开发机状态，不是产品行为：一律按"不绕过"跑。
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    return port


# ---------------------------------------------------------------- 换路重建请求

def test_route_switch_rebuilds_the_request_instead_of_reusing_it(monkeypatch):
    """代理那一路会**就地改写** Request；直连那一路必须拿到一个干净的新对象。"""
    request = urllib.request.Request(
        "http://example.invalid/upload",
        data=b"BODY-1234567890",
        headers={"Content-Type": "application/octet-stream",
                 "User-Agent": "route-test/1"},
        method="POST",
    )
    seen: list[dict] = []

    class _Response:
        status = 200

        def read(self, amount=None):
            return b"ok"

        def close(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return None

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            seen.append({
                "route": "proxy" if self.use_proxy else "direct",
                "id": id(req),
                "host": req.host,
                "selector": req.selector,
                "method": req.get_method(),
                "data": req.data,
                "headers": dict(req.header_items()),
            })
            if self.use_proxy:
                # 真实的 ProxyHandler 就是这样改的：host→代理，selector→绝对 URL。
                req.set_proxy("127.0.0.1:9", "http")
                raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
            return _Response()

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))

    with http_util.urlopen(request, timeout=5.0) as response:
        assert response.status == 200

    assert [item["route"] for item in seen] == ["proxy", "direct"], seen
    first, second = seen
    assert first["id"] != second["id"], "换路复用了同一个 Request 对象"
    assert second["host"] == "example.invalid", second
    assert second["selector"] == "/upload", second
    assert second["method"] == "POST", second
    assert second["data"] == b"BODY-1234567890", second
    assert second["headers"].get("Content-type") == "application/octet-stream", second
    assert second["headers"].get("User-agent") == "route-test/1", second


def test_dead_proxy_falls_back_to_direct_and_replays_the_whole_body(
        monkeypatch, server, dead_system_proxy):
    """真 socket：死代理 + 真服务端，POST 必须落到服务端且**请求体一个字节不少**。"""
    request = urllib.request.Request(
        server.url("/upload"),
        data=b"PAYLOAD-0123456789-ABCDEF",
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    with http_util.urlopen(request, timeout=10.0) as response:
        body = response.read()

    assert response.status == 200, body
    assert body == b"POST-OK:25", body
    assert len(server.received) == 1, server.received
    got = server.received[0]
    assert got["method"] == "POST", got
    assert got["path"] == "/upload", got
    assert got["body"] == b"PAYLOAD-0123456789-ABCDEF", got
    assert http_util.force_direct() is True, "直连成功后应当固定直连（在此之前代理是死的）"


# ---------------------------------------------------------------- 钉子有期限

def test_direct_pin_expires_after_45_seconds_and_the_proxy_is_tried_again(monkeypatch):
    """钉子不是终身判决：45 秒后重新按系统代理试一次。"""
    clock = {"now": 1000.0}
    monkeypatch.setattr(http_util, "_now", lambda: clock["now"])

    attempts: list[str] = []
    state = {"proxy_alive": False}

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            if self.use_proxy and not state["proxy_alive"]:
                raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
            return _FakeResponse()

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))

    with http_util.urlopen(urllib.request.Request("http://a.invalid/1"), timeout=5.0):
        pass
    assert attempts == ["proxy", "direct"], attempts
    assert http_util.force_direct() is True

    # 钉子有效期内：不再撞一遍死代理
    attempts.clear()
    with http_util.urlopen(urllib.request.Request("http://a.invalid/2"), timeout=5.0):
        pass
    assert attempts == ["direct"], attempts

    # 44.9 秒时仍钉着
    clock["now"] += http_util.DEFAULT_DIRECT_PIN_SECONDS - 0.1
    assert http_util.force_direct() is True
    attempts.clear()
    with http_util.urlopen(urllib.request.Request("http://a.invalid/3"), timeout=5.0):
        pass
    assert attempts == ["direct"], attempts

    # 过期：重新试系统代理（这次代理活了，结论应当被撤销）
    clock["now"] += 0.2
    state["proxy_alive"] = True
    assert http_util.force_direct() is False
    attempts.clear()
    with http_util.urlopen(urllib.request.Request("http://a.invalid/4"), timeout=5.0):
        pass
    assert attempts == ["proxy"], attempts


def test_a_pinned_direct_route_that_also_fails_clears_the_pin(monkeypatch):
    """钉着直连时直连也失败：结论的前提没了，下一次重新试代理。"""
    clock = {"now": 1000.0}
    monkeypatch.setattr(http_util, "_now", lambda: clock["now"])
    http_util._force_direct = True
    http_util._force_direct_until = clock["now"] + http_util.DEFAULT_DIRECT_PIN_SECONDS

    class _Opener:
        def open(self, req, **kwargs):
            raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener())

    with pytest.raises(urllib.error.URLError):
        http_util.urlopen(urllib.request.Request("http://a.invalid/x"), timeout=5.0)
    assert http_util.force_direct() is False, "直连也没通，钉子必须被清掉"


def test_a_server_answer_never_changes_the_transport(monkeypatch):
    """服务器有答复（含 5xx）说明链路是通的：不当成"代理不可用"，也不换路。"""
    attempts: list[str] = []

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, None)

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    with pytest.raises(urllib.error.HTTPError) as info:
        http_util.urlopen(urllib.request.Request("http://a.invalid/x"), timeout=5.0)
    assert info.value.code == 503
    assert attempts == ["proxy"], attempts
    assert http_util.force_direct() is False


# ---------------------------------------------------------------- 重放边界

def test_non_idempotent_request_is_not_replayed_after_a_maybe_delivered_failure(monkeypatch):
    """说不清有没有发出去的失败（超时/断流）之后，POST 不许再发第二次。"""
    attempts: list[str] = []

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            raise TimeoutError("timed out")

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    request = urllib.request.Request("http://a.invalid/charge", data=b"x", method="POST")
    with pytest.raises(TimeoutError):
        http_util.urlopen(request, timeout=5.0)
    assert attempts == ["proxy"], attempts


def test_idempotent_get_still_switches_route_after_a_timeout(monkeypatch):
    """GET 是幂等的：超时换一条路重发在 HTTP 语义上是安全的。"""
    attempts: list[str] = []

    class _Opener:
        def __init__(self, use_proxy: bool):
            self.use_proxy = use_proxy

        def open(self, req, **kwargs):
            attempts.append("proxy" if self.use_proxy else "direct")
            if self.use_proxy:
                raise TimeoutError("timed out")
            return _FakeResponse()

    monkeypatch.setattr(http_util, "_opener",
                        lambda use_proxy, context=None, **kw: _Opener(use_proxy))
    with http_util.urlopen(urllib.request.Request("http://a.invalid/get"), timeout=5.0):
        pass
    assert attempts == ["proxy", "direct"], attempts


class _FakeResponse:
    status = 200

    def read(self, amount=None):
        return b"ok"

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None
