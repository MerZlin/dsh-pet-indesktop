# -*- coding: utf-8 -*-
"""B4 下载加固：受信 CDN 解析 + 逐字节回落、坏索引逐条跳过、416 有界重启。

全部真 socket：本地回环上起真 HTTP 服务端（假 GitHub API、假 CDN、假文件源），
断言的是"服务端到底收到几个请求、落盘字节是不是同一份"，不是"看起来成功"。
"""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
import urllib.request

import pytest

from pet import pack_download as pd
from pet import updater


# ---------------------------------------------------------------- 通用本地服务端

class _Router(http.server.BaseHTTPRequestHandler):
    """按路径分派的本地服务端：每个用例自己注册路由。"""

    protocol_version = "HTTP/1.1"
    routes: dict = {}
    hits: list = []

    def _serve(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        type(self).hits.append({"method": method, "path": self.path,
                                "range": self.headers.get("Range"),
                                "accept": self.headers.get("Accept")})
        handler = type(self).routes.get(self.path)
        if handler is None:
            payload = b"not found"
            self.send_response(404)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        status, headers, payload = handler(dict(self.headers))
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)

    def do_GET(self):    # noqa: N802
        self._serve("GET")

    def do_HEAD(self):   # noqa: N802
        self._serve("HEAD")

    def log_message(self, *args):
        return


class _Server:
    def __init__(self) -> None:
        _Router.routes = {}
        _Router.hits = []
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Router)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def hits(self) -> list:
        return _Router.hits

    def route(self, path: str, handler) -> None:
        _Router.routes[path] = handler

    def url(self, path: str) -> str:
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


def _ok(payload: bytes, headers=None):
    return lambda _headers: (200, headers or {}, payload)


# ---------------------------------------------------------------- B4-2 坏索引

def _pack(pid: str = "shenshen", *, version: str = "2.0.0", canvas=(640, 360),
          url: str = "https://cdn.jsdelivr.net/x", sha: str = "a" * 64):
    return {
        "id": pid, "name": "深深", "variant": "base", "version": version,
        "canvas": list(canvas), "pipeline": "unblend-white-v6",
        "format": "lossless-frame-v1", "app_min": "0",
        "parts": [{"name": "core", "urls": [url], "bytes": 1024, "sha256": sha}],
    }


def test_a_bad_entry_is_skipped_and_summarised_not_fatal():
    data = {"schema": 1, "packs": [
        _pack("one"),
        _pack("two", canvas=(640,)),                       # 坏 canvas
        _pack("three", version="3.0.0"),
        _pack("four", url="http://insecure.example/x"),    # 非受信地址
    ]}
    packs, skipped = pd.parse_registry_report(data)
    assert [pack.id for pack in packs] == ["one", "three"], packs
    assert len(skipped) == 2, skipped
    assert skipped[0].startswith("packs[1]:"), skipped
    assert "canvas" in skipped[0], skipped
    assert skipped[1].startswith("packs[3]:"), skipped
    assert "不受信任" in skipped[1], skipped
    # 旧入口语义不变：只返回合法条目
    assert pd.parse_registry(data) == packs


def test_a_duplicate_entry_is_skipped_too():
    data = {"schema": 1, "packs": [_pack("same"), _pack("same"), _pack("other")]}
    packs, skipped = pd.parse_registry_report(data)
    assert [pack.id for pack in packs] == ["same", "other"], packs
    assert len(skipped) == 1 and "重复" in skipped[0], skipped


def test_only_all_bad_entries_fail_the_whole_registry():
    data = {"schema": 1, "packs": [
        _pack("one", canvas=(1,)), _pack("two", sha="not-a-sha")]}
    with pytest.raises(pd.RegistryError) as info:
        pd.parse_registry(data)
    message = str(info.value)
    assert "没有可用条目" in message, message
    assert "packs[0]" in message and "packs[1]" in message, message


def test_a_bad_top_level_is_still_fatal():
    """顶层结构不可信（schema/packs 数组）时不许"部分接受"：那不是某一条的问题。"""
    for data in ({}, {"schema": 2, "packs": [_pack()]},
                 {"schema": 1, "packs": []}, {"schema": 1, "packs": "x"}):
        with pytest.raises(pd.RegistryError):
            pd.parse_registry_report(data)


# ---------------------------------------------------------------- B4-3 416 重启

_PAYLOAD = bytes(range(64)) * 4          # 256 字节，内容可辨认


def _part(bytes_=len(_PAYLOAD), sha=None) -> pd.Part:
    return pd.Part(name="core", urls=("PLACEHOLDER",),
                   bytes=bytes_, sha256=sha or hashlib.sha256(_PAYLOAD).hexdigest())


def test_416_restarts_from_zero_exactly_once(server, tmp_path):
    """服务端拒绝续传区间：丢掉半成品从零重下，**一次**成功。"""
    seen: list = []

    def handler(headers):
        seen.append(headers.get("Range"))
        if headers.get("Range"):
            return 416, {"Content-Range": f"bytes */{len(_PAYLOAD)}"}, b""
        return 200, {}, _PAYLOAD

    server.route("/core.zip", handler)
    stale = tmp_path / "core.part"
    stale.write_bytes(b"\x00\x01\x02")           # 上次留下的、与服务端对不上的半成品
    part = pd.Part(name="core", urls=(server.url("/core.zip"),),
                   bytes=len(_PAYLOAD), sha256=hashlib.sha256(_PAYLOAD).hexdigest())

    out = pd.download_part(part, tmp_path, timeout=10.0)
    assert out.read_bytes() == _PAYLOAD
    assert seen[0] is not None, "第一次必须尝试续传（Range）"
    assert seen[-1] is None, f"416 之后必须从零重下（不带 Range）：{seen}"
    assert len([item for item in seen if item]) == 1, seen


def test_second_416_fails_with_a_readable_reason(server, tmp_path):
    """第二次 416 就如实失败：不许无限重来，也不许把 416 当成"已下完"。"""
    attempts: list = []

    def handler(headers):
        attempts.append(headers.get("Range"))
        return 416, {"Content-Range": f"bytes */{len(_PAYLOAD)}"}, b""

    server.route("/core.zip", handler)
    (tmp_path / "core.part").write_bytes(b"\x00\x01\x02")
    part = pd.Part(name="core", urls=(server.url("/core.zip"),),
                   bytes=len(_PAYLOAD), sha256=hashlib.sha256(_PAYLOAD).hexdigest())

    with pytest.raises(pd.DownloadError) as info:
        pd.download_part(part, tmp_path, timeout=10.0)
    message = str(info.value)
    assert "416" in message, message
    assert "已从零重下过一次" in message, message
    assert len(attempts) == 2, attempts        # 续传一次 + 从零一次，不再有第三次


def test_unsatisfied_total_is_parsed_from_content_range():
    class _Headers(dict):
        pass

    class _Exc:
        def __init__(self, value):
            self.headers = _Headers({"Content-Range": value})

    assert pd._unsatisfied_total(_Exc("bytes */1234")) == 1234
    assert pd._unsatisfied_total(_Exc("bytes */0")) == 0
    assert pd._unsatisfied_total(_Exc("bytes */*")) is None
    assert pd._unsatisfied_total(_Exc("")) is None
    assert pd._unsatisfied_total(_Exc("bytes 0-99/1234")) is None


def test_a_416_that_matches_the_local_length_counts_as_complete(tmp_path):
    """本地已经到头（服务端 `bytes */N` 与本地一致）：不重下，交给摘要复核。"""
    assert pd._UnsatisfiedRange(existing=len(_PAYLOAD),
                                total=len(_PAYLOAD)).is_complete(len(_PAYLOAD)) is True
    # 服务端声明的总长等于本地字节：以服务端为准（下游还有字节数/摘要双复核）
    assert pd._UnsatisfiedRange(existing=256, total=256).is_complete(257) is True
    # 没到头：必须从零重下
    assert pd._UnsatisfiedRange(existing=3, total=len(_PAYLOAD)).is_complete(
        len(_PAYLOAD)) is False
    assert pd._UnsatisfiedRange(existing=5, total=None).is_complete(5) is True
    assert pd._UnsatisfiedRange(existing=5, total=None).is_complete(6) is False


# ---------------------------------------------------------------- B4-1 CDN 解析

_ASSET_URL = ("https://github.com/MerZlin/dsh-pet-indesktop/releases/download/"
              "v9.9.9/dsh-pet-standalone-webm-chat-setup.exe")
_ASSET_NAME = "dsh-pet-standalone-webm-chat-setup.exe"
_RELEASE_PATH = "/repos/MerZlin/dsh-pet-indesktop/releases/tags/v9.9.9"
_ASSET_PATH = "/repos/MerZlin/dsh-pet-indesktop/releases/assets/42"


class _FakeResp:
    def __init__(self, url: str, body: bytes = b"", status: int = 206):
        self.url = url
        self.status = status
        self._body = body

    def read(self, amount=None):
        return self._body

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None


@pytest.fixture
def fake_github(server, monkeypatch):
    """把 GitHub API 指到本地：API 那一跳是真 HTTP（真 JSON、真 404）。

    asset 那一跳在真机上是「api.github.com → 302 → https CDN」，本机没有那个域的
    证书，所以用替身直接给出**最终地址**（这正是代码读的 `response.url`）；重定向
    的白名单判定、大小/摘要复核与回落逻辑仍然走真代码。
    """
    cdn_url = "https://release-assets.githubusercontent.com/blob/x?sig=abc"
    server.route(_RELEASE_PATH, lambda _h: (
        200, {"Content-Type": "application/json"},
        json.dumps({"assets": [
            {"id": 42, "name": _ASSET_NAME},
            {"id": 43, "name": "other.exe"},
        ]}).encode()))
    monkeypatch.setattr(updater, "_GITHUB_API_ROOT", f"http://127.0.0.1:{server.port}")
    real_open = updater.trusted_urlopen

    def _open(req, *, timeout):
        url = str(getattr(req, "full_url", req))
        if _ASSET_PATH in url:
            return _FakeResp(cdn_url)
        return real_open(req, timeout=timeout)

    monkeypatch.setattr(updater, "trusted_urlopen", _open)
    return server, cdn_url


def test_release_asset_is_resolved_to_the_signed_cdn_url(fake_github):
    server, cdn_url = fake_github
    assert updater.release_parts(_ASSET_URL) == (
        "MerZlin", "dsh-pet-indesktop", "v9.9.9", _ASSET_NAME)
    assert updater.resolve_github_asset(_ASSET_URL, timeout=5.0) == cdn_url
    paths = [item["path"] for item in server.hits]
    assert _RELEASE_PATH in paths, paths


def test_api_error_falls_back_to_the_original_url(server, monkeypatch):
    """API 404（或任何失败）→ 原链接：加速失败绝不许变成新的失败点。"""
    monkeypatch.setattr(updater, "_GITHUB_API_ROOT", f"http://127.0.0.1:{server.port}")
    assert updater.resolve_github_asset(_ASSET_URL, timeout=5.0) == _ASSET_URL
    assert [item["path"] for item in server.hits] == [_RELEASE_PATH], server.hits


def test_a_cdn_url_outside_the_trusted_hosts_falls_back(server, monkeypatch):
    server.route(_RELEASE_PATH, lambda _h: (
        200, {"Content-Type": "application/json"},
        json.dumps({"assets": [{"id": 42, "name": _ASSET_NAME}]}).encode()))
    monkeypatch.setattr(updater, "_GITHUB_API_ROOT", f"http://127.0.0.1:{server.port}")
    real_open = updater.trusted_urlopen

    def _open(req, *, timeout):
        if _ASSET_PATH in str(getattr(req, "full_url", req)):
            return _FakeResp("https://evil.invalid/blob/x")
        return real_open(req, timeout=timeout)

    monkeypatch.setattr(updater, "trusted_urlopen", _open)
    assert updater.resolve_github_asset(_ASSET_URL, timeout=5.0) == _ASSET_URL


def test_a_non_release_url_costs_no_request(server, monkeypatch):
    monkeypatch.setattr(updater, "_GITHUB_API_ROOT", f"http://127.0.0.1:{server.port}")
    plain = "https://cdn.jsdelivr.net/gh/x/y@main/a.zip"
    assert updater.resolve_github_asset(plain, timeout=5.0) == plain
    assert server.hits == [], server.hits


def test_downloaded_bytes_are_identical_through_cdn_and_original_route(server, tmp_path,
                                                                      monkeypatch):
    """CDN 那条失败 → 逐字节回落到原 URL：两条路下下来的字节必须一样。"""
    server.route("/cdn/a.exe", _ok(_PAYLOAD))
    server.route("/orig/a.exe", _ok(_PAYLOAD))
    monkeypatch.setattr(updater, "_trusted_https_url",
                        lambda url: str(url).startswith(("http://127.0.0.1", "https://")))
    asset = {
        "name": "a.exe",
        "urls": [server.url("/cdn/a.exe"), server.url("/orig/a.exe")],
        "size": len(_PAYLOAD),
        "sha256": hashlib.sha256(_PAYLOAD).hexdigest(),
    }
    good = updater.download_asset(asset, tmp_path / "ok", timeout=10.0)
    assert good.read_bytes() == _PAYLOAD

    # 同一个资产，第一条线路坏掉：回落到原 URL，字节必须一模一样
    server.route("/cdn/a.exe", lambda _h: (404, {}, b""))
    before = len(server.hits)
    fallback = updater.download_asset(asset, tmp_path / "fallback", timeout=10.0)
    assert fallback.read_bytes() == _PAYLOAD
    assert good.read_bytes() == fallback.read_bytes(), "两条路的字节不一致"
    touched = [item["path"] for item in server.hits[before:]]
    assert "/orig/a.exe" in touched, touched
