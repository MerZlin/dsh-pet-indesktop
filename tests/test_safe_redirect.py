# -*- coding: utf-8 -*-
"""B5 安全重定向：限跳数、禁止 HTTPS→HTTP 降级、跨源剥敏感头。

三层证据：

1. **策略函数**（`http_util.SafeRedirectHandler`）：跳数、降级、跨源剥离逐条断言；
2. **真 socket 的跳数上限**：本地服务端自己串一条无限 302 链，数服务端到底收到
   几个请求（不是"看起来停了"）；
3. **更新器的出口真的用了这套策略**：`pet.updater.trusted_urlopen` 走真 302，
   跨源那一跳上的 `Authorization`/`Cookie`/`x-*` 必须已经被剥掉，而白名单外的
   目标仍然被拒。
"""

from __future__ import annotations

import http.server
import io
import threading
import urllib.error
import urllib.request

import pytest

from pet import http_util
from pet import updater


@pytest.fixture(autouse=True)
def _clean_transport_state():
    http_util.reset_transport()
    yield
    http_util.reset_transport()


def _request(url: str, headers=None, method: str = "GET") -> urllib.request.Request:
    return urllib.request.Request(url, headers=headers or {}, method=method)


def _redirect(handler, from_url: str, to_url: str, *, code: int = 302,
              headers=None, req_headers=None, method: str = "GET"):
    request = _request(from_url, headers=req_headers, method=method)
    return handler.redirect_request(request, io.BytesIO(b""), code, "Found",
                                    headers if headers is not None else {}, to_url)


# ---------------------------------------------------------------- 策略函数

def test_https_to_http_downgrade_is_refused():
    handler = http_util.SafeRedirectHandler()
    with pytest.raises(urllib.error.HTTPError) as info:
        _redirect(handler, "https://example.invalid/a", "http://example.invalid/a")
    assert "降级" in str(info.value), info.value


def test_cross_origin_redirect_strips_credentials_and_x_headers():
    handler = http_util.SafeRedirectHandler()
    request = _redirect(
        handler, "https://a.invalid/start", "https://b.invalid/next",
        req_headers={"Authorization": "Bearer secret", "Cookie": "sid=1",
                     "X-Api-Key": "sk-1", "X-Pet-Token": "tok",
                     "Accept": "application/json", "User-Agent": "t/1"})
    assert request is not None
    assert request.get_header("Authorization") is None, request.headers
    assert request.get_header("Cookie") is None, request.headers
    assert request.get_header("X-api-key") is None, request.headers
    assert request.get_header("X-pet-token") is None, request.headers
    assert request.get_header("Accept") == "application/json", request.headers
    assert request.get_header("User-agent") == "t/1", request.headers


def test_same_origin_redirect_keeps_credentials():
    handler = http_util.SafeRedirectHandler()
    request = _redirect(
        handler, "https://a.invalid/start", "https://a.invalid/next",
        req_headers={"Authorization": "Bearer secret", "Accept": "*/*"})
    assert request is not None
    assert request.get_header("Authorization") == "Bearer secret", request.headers


def test_scheme_other_than_http_is_refused():
    handler = http_util.SafeRedirectHandler()
    with pytest.raises(urllib.error.HTTPError):
        _redirect(handler, "https://a.invalid/x", "file:///etc/passwd")


def test_allow_predicate_is_asked_for_every_hop():
    asked: list[str] = []

    def allow(url: str) -> bool:
        asked.append(url)
        return "trusted.invalid" in url

    handler = http_util.SafeRedirectHandler(allow=allow)
    _redirect(handler, "https://trusted.invalid/a", "https://trusted.invalid/b")
    assert asked == ["https://trusted.invalid/b"], asked
    with pytest.raises(urllib.error.HTTPError) as info:
        _redirect(handler, "https://trusted.invalid/a", "https://evil.invalid/b")
    assert "白名单" in str(info.value), info.value
    assert asked[-1] == "https://evil.invalid/b", asked


def test_zero_redirects_means_refuse_any_redirect():
    handler = http_util.SafeRedirectHandler(max_redirects=0)
    with pytest.raises(urllib.error.HTTPError):
        _redirect(handler, "https://a.invalid/a", "https://a.invalid/b")


# ---------------------------------------------------------------- 真 socket 跳数

class _Chain(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hits: list = []
    hops: int = 4

    def do_GET(self):  # noqa: N802
        type(self).hits.append(self.path)
        try:
            index = int(self.path.rsplit("/", 1)[-1])
        except ValueError:
            index = 0
        if index < type(self).hops:
            self.send_response(302)
            self.send_header("Location", f"/hop/{index + 1}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = b"END"
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


class _ChainServer:
    def __init__(self, hops: int) -> None:
        _Chain.hits = []
        _Chain.hops = int(hops)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Chain)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def hits(self) -> list:
        return _Chain.hits

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hop/0"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)


def test_hop_limit_is_counted_on_the_wire(monkeypatch):
    """无限 302 链：最多跟 4 跳（服务端最多看到 5 个请求），然后报可读错误。"""
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    server = _ChainServer(hops=50)
    try:
        with http_util.urlopen(urllib.request.Request(server.url()), timeout=10.0) as resp:
            pass
        raise AssertionError("无限重定向链不该成功")
    except urllib.error.HTTPError as exc:
        assert "redirect" in str(exc).lower() or exc.code == 302, exc
    finally:
        hits = len(server.hits)
        server.stop()
    assert hits == http_util.DEFAULT_MAX_REDIRECTS + 1, (hits, server.hits)


def test_short_chain_within_the_limit_still_succeeds(monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    server = _ChainServer(hops=2)
    try:
        with http_util.urlopen(urllib.request.Request(server.url()), timeout=10.0) as resp:
            assert resp.status == 200
            assert resp.read() == b"END"
    finally:
        hits = len(server.hits)
        server.stop()
    assert hits == 3, hits


# ---------------------------------------------------------------- 更新器出口

class _Origin(http.server.BaseHTTPRequestHandler):
    """两个源各一个实例：``redirect_ports`` 里的那个源发 302，另一个照常给内容。"""

    protocol_version = "HTTP/1.1"
    received: list = []
    redirect_ports: set = set()
    redirect_to: str = ""

    def do_GET(self):  # noqa: N802
        type(self).received.append(
            {"port": self.server.server_address[1],
             "path": self.path,
             "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.server.server_address[1] in type(self).redirect_ports:
            self.send_response(302)
            self.send_header("Location", type(self).redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = b"OK"
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


class _OriginServer:
    def __init__(self, *, redirect_to: str = "") -> None:
        _Origin.received = []
        _Origin.redirect_ports = set()
        _Origin.redirect_to = ""
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Origin)
        self.port = self.httpd.server_address[1]
        if redirect_to:
            _Origin.redirect_ports = {self.port}
            _Origin.redirect_to = redirect_to
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path: str = "/pkg.zip") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)

    @property
    def received(self) -> list:
        return _Origin.received


def test_trusted_urlopen_strips_credentials_on_a_cross_origin_hop(monkeypatch):
    """更新器/素材包下载的出口：跨源那一跳不许把凭据带过去（真 302、真 socket）。"""
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    second = _OriginServer()
    first = _OriginServer(redirect_to=f"http://127.0.0.1:{second.port}/cdn.zip")
    try:
        # 只放行本机 loopback：这里换掉的是**白名单判定**，跳转与剥离仍走真实现。
        monkeypatch.setattr(
            updater, "_trusted_https_url",
            lambda url: str(url).startswith(("http://127.0.0.1", "https://")))
        request = urllib.request.Request(first.url(), headers={
            "Authorization": "Bearer sekret",
            "Cookie": "sid=1",
            "X-Api-Key": "sk-1",
            "User-Agent": "dsh-pet-standalone-updater",
        })
        with updater.trusted_urlopen(request, timeout=10.0) as response:
            assert response.status == 200
            assert response.read() == b"OK"
    finally:
        first.stop()
        second.stop()

    hops = _Origin.received
    assert len(hops) == 2, hops
    final = hops[1]["headers"]
    assert hops[1]["port"] == second.port, hops
    assert "authorization" not in final, final
    assert "cookie" not in final, final
    assert "x-api-key" not in final, final
    assert final.get("user-agent") == "dsh-pet-standalone-updater", final


def test_trusted_urlopen_still_refuses_an_untrusted_hop(monkeypatch):
    """白名单是真的：跳到不受信主机时按拒付处理（不是"跳过去再说"）。"""
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    first = _OriginServer(redirect_to="http://127.0.0.1:1/untrusted.zip")
    try:
        with pytest.raises(urllib.error.HTTPError):
            updater.trusted_urlopen(urllib.request.Request(first.url()), timeout=10.0)
    finally:
        first.stop()
    assert len(_Origin.received) == 1, _Origin.received
