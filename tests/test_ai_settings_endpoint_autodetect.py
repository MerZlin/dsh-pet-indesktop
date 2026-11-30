# -*- coding: utf-8 -*-
"""接口地址规范化 + 协议自动识别（P2 #9）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` #9）：用户只该给 base host；
产品自己补常见的 `/v1`、自己按 `/models` 与协议形态识别（Bearer / x-api-key / 路径差异），
失败才把「协议」这一行当一次性高级覆盖交给用户。不猜 key、不破坏用户写明的路径、
不影响每角色 provider。
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from pet.assistant import ai_settings_client as client_mod
from pet.assistant import settings_copy


# ---------------------------------------------------------------- 规范化
@pytest.mark.parametrize("given,expected", [
    ("https://api.example.com", "https://api.example.com/v1"),
    ("https://api.example.com/", "https://api.example.com/v1"),
    ("  https://api.example.com/v1  ", "https://api.example.com/v1"),
    ("https://api.example.com/v1/", "https://api.example.com/v1"),
    # 用户写明的路径原样保留（不猜、不改写）
    ("https://api.example.com/openai/v1", "https://api.example.com/openai/v1"),
    ("https://api.example.com/api", "https://api.example.com/api"),
    ("https://api.example.com/v1beta", "https://api.example.com/v1beta"),
    # 没有 scheme 的串不猜：交给探测层报"地址不像网址"
    ("api.example.com", "api.example.com"),
    ("", ""),
])
def test_normalize_base_url_only_adds_the_common_v1(given, expected):
    assert client_mod.normalize_base_url(given) == expected


# ---------------------------------------------------------------- 自动识别
class _Reply:
    def __init__(self, payload=None, status=200):
        self.status = status
        self._body = json.dumps(payload or {}).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _opener(*, accept_bearer=False, accept_x_api_key=False, accept_google=False,
            payload=None):
    """按认证头决定 200/401 的假端点（只模拟 `/models`）。"""
    calls: list[tuple[str, str]] = []

    def open_url(request, timeout):
        url = request.full_url
        headers = {key.lower(): value for key, value in request.header_items()}
        calls.append((url, str(headers.get("authorization") or headers.get("x-api-key")
                               or headers.get("x-goog-api-key") or "")))
        if "authorization" in headers and accept_bearer:
            return _Reply(payload)
        if "x-api-key" in headers and accept_x_api_key:
            return _Reply(payload)
        if "x-goog-api-key" in headers and accept_google:
            return _Reply(payload)
        raise urllib.error.HTTPError(url, 401, "unauthorized", hdrs=None, fp=None)

    open_url.calls = calls
    return open_url


def test_a_bare_host_is_normalized_then_discovered_as_openai():
    opener = _opener(accept_bearer=True, payload={"data": [{"id": "m-1"}]})
    result = client_mod.probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://api.example.com",
         "protocolCandidates": ["openai_chat", "anthropic_messages"],
         "modelId": "m-1"},
        api_key="sk-test", opener=opener, inference_probe=False)
    assert result.ok is True, result
    assert result.base_url == "https://api.example.com/v1", result.base_url
    assert opener.calls[0][0] == "https://api.example.com/v1/models", opener.calls
    assert result.protocol == "openai_chat"
    assert result.models == ["m-1"]


def test_an_anthropic_only_endpoint_is_recognized_without_asking():
    opener = _opener(accept_x_api_key=True, payload={"data": [{"id": "claude-x"}]})
    result = client_mod.probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://api.anthropic.example",
         "protocolCandidates": ["openai_chat", "anthropic_messages"],
         "modelId": ""},
        api_key="sk-ant", opener=opener, inference_probe=False)
    assert result.ok is True, result
    assert result.protocol == "anthropic_messages", result
    assert result.base_url.endswith("/v1")


def test_an_explicit_path_is_never_rewritten():
    opener = _opener(accept_bearer=True, payload={"data": [{"id": "m-1"}]})
    result = client_mod.probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://gw.example.com/openai/v1/",
         "protocolCandidates": ["openai_chat"], "modelId": ""},
        api_key="sk-test", opener=opener, inference_probe=False)
    assert result.ok is True
    assert result.base_url == "https://gw.example.com/openai/v1", result.base_url
    assert opener.calls[0][0] == "https://gw.example.com/openai/v1/models"


def test_when_every_protocol_fails_the_user_gets_the_first_reason_and_the_list():
    opener = _opener()          # 全 401
    result = client_mod.probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://api.example.com",
         "protocolCandidates": ["openai_chat", "anthropic_messages"],
         "modelId": ""},
        api_key="sk-wrong", opener=opener, inference_probe=False)
    assert result.ok is False
    assert result.kind == "unauthorized", result
    assert result.tried == ("openai_chat", "anthropic_messages"), result.tried
    assert result.base_url == "https://api.example.com/v1", "规范化后的地址仍要回给界面"


def test_a_declared_protocol_is_respected_and_not_probed_again():
    """用户自己选了协议（或选了服务商预设）时只探这一种，不擅自换。"""
    opener = _opener(accept_x_api_key=True, payload={"data": [{"id": "x"}]})
    result = client_mod.probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://api.example.com",
         "modelId": ""},
        api_key="sk-test", opener=opener, inference_probe=False)
    assert result.ok is False, "只探用户声明的那一种，失败就报失败"
    assert result.tried == ("openai_chat",), result.tried
    assert len(opener.calls) == 1, opener.calls


# ---------------------------------------------------------------- 页面上那一跳
def _page(tmp_path, probe):
    """一扇真模型页（假连接 + 注入探测），只验"规范化/回填/失败指路"这三件事。"""
    from PySide6.QtWidgets import QApplication

    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_settings_simplified import FakeConnection

    app = QApplication.instance() or QApplication([])
    window = AiSettingsWindow(
        client=__import__("pet.assistant.ai_settings_client", fromlist=["AiSettingsClient"])
        .AiSettingsClient(HarnessConfigLink(lambda: FakeConnection())),
        probe=probe)
    window.resize(720, 640)
    window.show()
    for _ in range(6):
        app.processEvents()
    return window


def test_the_page_normalizes_the_address_and_adopts_the_detected_protocol(tmp_path):
    from pet.assistant.ai_settings_client import ProbeResult

    seen: list[dict] = []

    def probe(target, cancel=None):
        seen.append(dict(target))
        return ProbeResult(True, "list_only", "连上了", ["m-1"], [],
                           protocol="anthropic_messages",
                           base_url="https://api.example.com/v1",
                           tried=("openai_chat", "anthropic_messages"))

    page = _page(tmp_path, probe)
    try:
        page.provider_combo.setCurrentIndex(page.provider_combo.count() - 1)   # 自定义
        page._sync_protocol_row()
        page.base_url_edit.setText("https://api.example.com")
        page._start_probe(purpose="fetch", inference=False)
        page._probe_thread.wait(10)
        for _ in range(20):
            __import__("PySide6.QtWidgets", fromlist=["QApplication"]).QApplication.processEvents()
        # 打开这一页时产品自己会先取一次模型（既有行为）；这里看**我这一次**的调用
        assert seen and tuple(seen[-1].get("protocolCandidates") or ()) == (
            __import__("pet.assistant.ai_settings_client", fromlist=["AUTO_PROTOCOL_ORDER"])
            .AUTO_PROTOCOL_ORDER), seen
        assert page.base_url_edit.text() == "https://api.example.com/v1", page.base_url_edit.text()
        assert page.protocol_combo.currentData() == "anthropic_messages"
    finally:
        page.close()
        page.deleteLater()


def test_a_failed_auto_probe_points_at_the_protocol_row(tmp_path):
    from pet.assistant.ai_settings_client import ProbeResult

    def probe(target, cancel=None):
        return ProbeResult(False, "unauthorized", "密钥被拒绝", [], [],
                           protocol="openai_chat",
                           base_url="https://api.example.com/v1",
                           tried=("openai_chat", "anthropic_messages"))

    page = _page(tmp_path, probe)
    try:
        page.provider_combo.setCurrentIndex(page.provider_combo.count() - 1)   # 自定义
        page._sync_protocol_row()
        page.base_url_edit.setText("https://api.example.com")
        page._start_probe(purpose="test", inference=False)
        page._probe_thread.wait(10)
        for _ in range(20):
            __import__("PySide6.QtWidgets", fromlist=["QApplication"]).QApplication.processEvents()
        said = page.status.text()
        # 那一行现在叫「接口格式」（`settings_copy.MODEL_PROTOCOL_TITLE`）——「协议」是
        # Harness 的词，不是用户的词。断言跟着单一文案源走，别再写死字面量。
        assert settings_copy.MODEL_PROTOCOL_TITLE in said, said
        assert "密钥被拒绝" in said, said
        assert not page._protocol_row.isHidden(), "自定义时协议这一行本来就在（一次性覆盖）"
        assert page.base_url_edit.text() == "https://api.example.com/v1"
        assert page.protocol_combo.currentData() != "anthropic_messages", "失败不许改用户的协议"
    finally:
        page.close()
        page.deleteLater()
