"""``petcore/net/dlc.py`` 域名白名单、ETag/缓存、离线 ``file://`` 与断点下载测试。"""

from __future__ import annotations

import functools
import hashlib
import json
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from petcore.dlc import model as dlc_model
from petcore.market.errors import TransferCancelled
from petcore.net import dlc as net_dlc
from petcore.net import errors as net_errors


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_host_allowlists_are_tiered_and_strict() -> None:
    assert net_dlc.is_allowed_dlc_url(
        "https://github.com/MerZlin/Animations/releases/download/packs-v1/a.zip",
        dlc_model.KIND_CHARACTER_PACK,
    )
    assert (
        net_dlc.is_allowed_dlc_url(
            "https://huggingface.co/unsloth/x/resolve/main/a.gguf",
            dlc_model.KIND_CHARACTER_PACK,
        )
        is False
    )
    assert net_dlc.is_allowed_dlc_url(
        "https://huggingface.co/unsloth/x/resolve/main/a.gguf",
        dlc_model.KIND_LOCAL_LLM_MODEL,
    )
    assert net_dlc.is_allowed_dlc_url(
        "https://us.aws.cdn.hf.co/xet-bridge-us/a.gguf",
        dlc_model.KIND_LOCAL_LLM_MODEL,
    )
    assert net_dlc.is_allowed_dlc_url(
        "https://modelscope.cn/models/Qwen/a.gguf",
        dlc_model.KIND_LOCAL_LLM_MODEL,
    )
    # 拒绝 http（未开 loopback）、拒绝用户凭据、拒绝未知域名
    assert (
        net_dlc.is_allowed_dlc_url(
            "http://github.com/a/b.zip",
            dlc_model.KIND_CHARACTER_PACK,
        )
        is False
    )
    assert (
        net_dlc.is_allowed_dlc_url(
            "https://user:pass@github.com/a/b.zip",
            dlc_model.KIND_CHARACTER_PACK,
        )
        is False
    )
    assert (
        net_dlc.is_allowed_dlc_url(
            "http://127.0.0.1:8000/a.zip",
            dlc_model.KIND_CHARACTER_PACK,
            allow_loopback_http=False,
        )
        is False
    )
    assert net_dlc.is_allowed_dlc_url(
        "http://127.0.0.1:8000/a.zip",
        dlc_model.KIND_CHARACTER_PACK,
        allow_loopback_http=True,
    )


def test_loopback_fetch_download_etag_304_cache_and_sha_mismatch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    web = tmp_path / "web"
    web.mkdir()
    good_bytes = b"PK\x03\x04hello-dlc-archive" * 200
    (web / "demo.zip").write_bytes(good_bytes)
    bad_bytes = b"tampered-bytes"
    (web / "bad.zip").write_bytes(bad_bytes)

    class _QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/dlc-index.json":
                inm = self.headers.get("If-None-Match")
                if inm == '"v1"':
                    self.send_response(304)
                    self.end_headers()
                    return
                body = (web / "dlc-index.json").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", '"v1"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

    handler = functools.partial(_QuietHandler, directory=str(web))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        index_url = f"http://127.0.0.1:{port}/dlc-index.json"
        index_payload = {
            "schema": 1,
            "items": [
                {
                    "id": "demo",
                    "kind": "standalone_dlc",
                    "name": "Demo",
                    "version": "1.0.0",
                    "filename": "demo.zip",
                    "size": len(good_bytes),
                    "sha256": _sha256(good_bytes),
                    "urls": [f"http://127.0.0.1:{port}/demo.zip"],
                },
                {
                    "id": "bad",
                    "kind": "standalone_dlc",
                    "name": "Bad",
                    "version": "1.0.0",
                    "filename": "bad.zip",
                    "size": len(bad_bytes),
                    "sha256": _sha256(good_bytes),  # 刻意不匹配
                    "urls": [f"http://127.0.0.1:{port}/bad.zip"],
                },
            ],
        }
        (web / "dlc-index.json").write_text(json.dumps(index_payload), encoding="utf-8")

        root = tmp_path / "data"
        res1 = net_dlc.fetch_dlc_index((), root, custom_url=index_url, force=True)
        assert res1.stale is False
        assert len(res1.index.items) == 2

        # 6h 缓存命中 + force=True 304 复用
        res_cached = net_dlc.fetch_dlc_index((), root, custom_url=index_url, force=False)
        assert len(res_cached.index.items) == 2
        res_304 = net_dlc.fetch_dlc_index((), root, custom_url=index_url, force=True)
        assert len(res_304.index.items) == 2

        # 真下载 + SHA-256 校验通过
        dest = tmp_path / "dl"
        out = net_dlc.download_dlc_item(res1.index.by_id("demo"), dest, connections=2)
        assert out.read_bytes() == good_bytes

        # 篡改包 SHA-256 必须失败
        with pytest.raises(Exception):
            net_dlc.download_dlc_item(res1.index.by_id("bad"), dest, connections=1)
    finally:
        server.shutdown()
        server.server_close()

    # 离线停服后，force=True 降级旧缓存 stale=True
    stale = net_dlc.fetch_dlc_index((), root, custom_url=index_url, force=True)
    assert stale.stale is True
    assert len(stale.index.items) == 2


def test_file_index_copy_and_escape_rejection(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    outside = tmp_path / "secret.bin"
    payload = b"abc" * 50
    (bundle / "pack.zip").write_bytes(payload)
    outside.write_bytes(payload)

    index_file = bundle / "dlc-index.json"
    index_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "items": [
                    {
                        "id": "ok-file",
                        "kind": "content_mod",
                        "name": "OK",
                        "version": "1.0.0",
                        "filename": "pack.zip",
                        "size": len(payload),
                        "sha256": _sha256(payload),
                        "urls": [(bundle / "pack.zip").resolve().as_uri()],
                    },
                    {
                        "id": "escape-file",
                        "kind": "content_mod",
                        "name": "Escape",
                        "version": "1.0.0",
                        "filename": "secret.bin",
                        "size": len(payload),
                        "sha256": _sha256(payload),
                        "urls": [outside.resolve().as_uri()],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    root = tmp_path / "app-root"
    res = net_dlc.fetch_dlc_index((), root, custom_url=index_file.resolve().as_uri(), force=True)
    out = net_dlc.download_dlc_item(
        res.index.by_id("ok-file"),
        tmp_path / "dl",
        local_file_root=res.local_file_root,
    )
    assert out.read_bytes() == payload

    with pytest.raises(net_errors.NetworkError):
        net_dlc.download_dlc_item(
            res.index.by_id("escape-file"),
            tmp_path / "dl",
            local_file_root=res.local_file_root,
        )

    with pytest.raises(TransferCancelled):
        net_dlc.download_dlc_item(
            res.index.by_id("ok-file"),
            tmp_path / "dl2",
            local_file_root=res.local_file_root,
            cancel=lambda: True,
        )


def test_disk_space_precheck_fails_when_insufficient(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(net_dlc.shutil, "disk_usage", lambda _p: type("U", (), {"free": 100})())
    with pytest.raises(net_errors.NetworkError, match="磁盘空间不足"):
        net_dlc.check_disk_space(tmp_path, 1024 * 1024 * 1024)


def test_official_dlc_index_has_two_independent_cdn_routes():
    from petcore.ui.external_links import DLC_INDEX_FALLBACKS

    assert "https://gcore.jsdelivr.net/gh/MerZlin/dsh-pet-mod@main/dlc-index.json" in DLC_INDEX_FALLBACKS
    assert "https://fastly.jsdelivr.net/gh/MerZlin/dsh-pet-mod@main/dlc-index.json" in DLC_INDEX_FALLBACKS
