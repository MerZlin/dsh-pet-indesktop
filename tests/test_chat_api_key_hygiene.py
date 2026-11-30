# -*- coding: utf-8 -*-
"""API Key 卫生（issue #375）：key 归一 / 非法字符可见报错 / 测试连接不卡死。

现象：key 末尾带换行时 ``Authorization: Bearer sk-xxx\\n`` 是非法 HTTP 头，
urllib 在**发出请求之前**就抛 ``ValueError``，于是 AI 对话整条路径不可用，
设置页的"测试连接"worker 直接崩在后台线程里、按钮永远停在"测试中…"。

四条断言边界：

1. 尾部 ``\\r\\n`` 与首尾空格进 key，请求照样发出，且服务端收到的是**归一后**的值；
2. key 中间的控制字符不是裸 ``ValueError``，而是带错误码的可见错误
   （``test_connection`` 返回 ``(False, msg)``，流式路径抛 ``ProviderError``）；
3. 错误文本与日志里不出现 key 明文；
4. 测试连接 worker 遇到任何意外异常都必须给出失败结果，不能把按钮卡在"测试中…"。
"""

from __future__ import annotations

import http.server
import json
import logging
import threading
import time

import pytest

from pet.chat import providers
from pet.chat.models import ProviderConfig
from pet.chat.providers import (
    API_KEY_CODE_CONTROL_CHAR,
    ApiKeyFormatError,
    OpenAICompatibleProvider,
    ProviderError,
    authorization_value,
)

#: 形如真 key（`sk-` + 16 位以上），确保凭据闸能识别——否则"不泄漏"断言是空转。
SECRET = "sk-hygiene-0123456789"
#: 中间夹控制字符的 key：位置 11 是 U+0000。
SECRET_WITH_NUL = SECRET[:10] + "\x00" + SECRET[10:]
SECRET_WITH_SOH = SECRET[:4] + "\x01" + SECRET[4:]


class _EchoHandler(http.server.BaseHTTPRequestHandler):
    """记录收到的 Authorization 头，按请求体里的 stream 标志回 JSON / SSE。"""

    seen_auth: list[str] = []

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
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

    def log_message(self, *args) -> None:  # 测试里不要服务端噪音
        pass


@pytest.fixture()
def echo_server():
    """本地回环 HTTP 服务：返回 (base_url, seen_auth 列表)。"""
    _EchoHandler.seen_auth = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", _EchoHandler.seen_auth
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _config(base_url: str, api_key: str, **kwargs) -> ProviderConfig:
    return ProviderConfig("t", base_url=base_url, model="x", api_key=api_key, **kwargs)


@pytest.fixture(autouse=True)
def _no_network_leak(monkeypatch):
    """任何用例的 key 问题都不许真的打到外网：默认 urlopen 直接失败。

    需要真实请求的用例在本地回环服务上跑（loopback 仍会经过这个闸，所以这里只拦
    非回环地址——判断在 :func:`_guarded_urlopen` 里做）。
    """
    from pet import http_util

    real_dial = http_util.dial

    def _guarded_dial(req, *args, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "://127.0.0.1" not in url and "://localhost" not in url:
            raise AssertionError(f"测试不允许访问外网：{url}")
        return real_dial(req, *args, **kwargs)

    monkeypatch.setattr(http_util, "dial", _guarded_dial)
    return None


# ----------------------------------------------------------------- 归一后可用


def test_crlf_suffixed_key_is_normalized_before_sending(echo_server):
    """(a) ``"sk-xxx\\r\\n"`` 归一后能正常构造 header，请求真的发出去了。"""
    base_url, seen = echo_server
    ok, message = providers.test_connection(_config(base_url, SECRET + "\r\n"))
    assert ok is True, message
    assert seen == [f"Bearer {SECRET}"]


def test_surrounding_spaces_key_is_normalized_before_sending(echo_server):
    """(b) 首尾空格的同款输入。"""
    base_url, seen = echo_server
    ok, message = providers.test_connection(_config(base_url, "  " + SECRET + " \t\n"))
    assert ok is True, message
    assert seen == [f"Bearer {SECRET}"]


def test_stream_sends_normalized_key(echo_server):
    """流式路径同样只发归一后的值（对话主路径，不只测试连接）。"""
    base_url, seen = echo_server
    provider = OpenAICompatibleProvider()
    chunks = list(
        provider.stream(
            [{"role": "user", "content": "hi"}],
            _config(base_url, SECRET + "\r\n"),
            threading.Event(),
        )
    )
    assert "".join(chunks) == "pong"
    assert seen == [f"Bearer {SECRET}"]


def test_whitespace_only_key_sends_no_authorization(echo_server):
    """归一后为空 → 与"没填 key"同义，省略 Authorization 头（不发 "Bearer  "）。"""
    base_url, seen = echo_server
    ok, message = providers.test_connection(_config(base_url, " \r\n\t "))
    assert ok is True, message
    assert seen == ["<missing>"]


def test_empty_key_sends_no_authorization_on_test_connection(echo_server):
    """真·空串（不是只有空白）同样省略该头：`Bearer ` 是"我带了凭据"，不是"没带"。"""
    base_url, seen = echo_server
    ok, message = providers.test_connection(_config(base_url, ""))
    assert ok is True, message
    assert seen == ["<missing>"]


def test_empty_key_sends_no_authorization_on_the_stream_path(echo_server):
    """「没填 key」这件事在**对话主路径**上也是同一个结论。

    单测 ``authorization_value("") == ""`` 只证明那个纯函数；"测试连接"那条路绿也不
    代表发消息那条路绿——两条路各拼一次请求头，所以这里对 `_open` 真的抓一次线上值。
    """
    base_url, seen = echo_server
    provider = OpenAICompatibleProvider()
    chunks = list(
        provider.stream(
            [{"role": "user", "content": "hi"}],
            _config(base_url, ""),
            threading.Event(),
        )
    )
    assert "".join(chunks) == "pong"
    assert seen == ["<missing>"]


def test_clean_key_is_untouched():
    """无空白可去时原值逐字节保留（不做任何其它改写）。"""
    assert authorization_value(SECRET) == f"Bearer {SECRET}"
    assert authorization_value(f" {SECRET}\n") == f"Bearer {SECRET}"
    assert authorization_value("") == ""
    # 边界：None / 非字符串一视同"没填"，不抛 TypeError
    assert authorization_value(None) == ""
    assert authorization_value(0) == ""


# ------------------------------------------------------- 控制字符：带码可见报错


def test_control_char_raises_coded_error_not_value_error():
    """(c) 中间含 ``\\x00`` / ``\\x01``：带错误码的错误，且**不是**裸 ValueError。"""
    for key in (SECRET_WITH_NUL, SECRET_WITH_SOH):
        with pytest.raises(ApiKeyFormatError) as excinfo:
            authorization_value(key)
        error = excinfo.value
        assert error.code == API_KEY_CODE_CONTROL_CHAR
        assert not isinstance(error, ValueError)
        text = str(error)
        assert API_KEY_CODE_CONTROL_CHAR in text
        assert "控制字符" in text
        # 位置与码点可以出现（那是原因），key 明文一个字符都不许出现
        assert SECRET not in text
        assert key not in text


def test_test_connection_reports_control_char_key_without_raising(echo_server):
    """"测试连接"必须返回可见失败结果，绝不把异常抛进 worker 线程。"""
    base_url, seen = echo_server
    ok, message = providers.test_connection(_config(base_url, SECRET_WITH_NUL))
    assert ok is False
    assert API_KEY_CODE_CONTROL_CHAR in message
    assert SECRET not in message
    assert seen == []  # 根本没发出去


def test_stream_control_char_key_surfaces_provider_error(echo_server):
    """对话路径抛的是 ProviderError（ChatService 会把它显示成失败气泡）。"""
    base_url, seen = echo_server
    provider = OpenAICompatibleProvider()
    with pytest.raises(ProviderError) as excinfo:
        list(
            provider.stream(
                [{"role": "user", "content": "hi"}],
                _config(base_url, SECRET_WITH_NUL),
                threading.Event(),
            )
        )
    assert not isinstance(excinfo.value, ValueError)
    assert API_KEY_CODE_CONTROL_CHAR in str(excinfo.value)
    assert SECRET not in str(excinfo.value)
    assert seen == []


def test_key_is_never_written_to_logs(caplog):
    """日志只许出现长度：整个调用链的日志里搜不到 key 明文。"""
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ApiKeyFormatError):
        authorization_value(SECRET_WITH_NUL)
    providers.test_connection(ProviderConfig("t", base_url="http://127.0.0.1:1", api_key=SECRET + "\r\n"), timeout=0.2)
    messages = [record.getMessage() for record in caplog.records]
    assert messages, "归一动作应当留下痕迹（哪怕是 debug）——否则这条断言是空转"
    assert all(SECRET not in text for text in messages)


# ------------------------------------------------- "测试连接"不会卡在"测试中…"


def test_settings_page_test_button_succeeds_with_pasted_crlf_key(tmp_path, echo_server):
    """真正的用户路径：设置页把带换行的 key 粘进输入框 → 点"测试连接" → 显示成功。

    这条用例同时钉住三件事：页面的 provisional_config 把用户输入原样交给 provider、
    provider 归一后请求真的发出、按钮回到"测试连接"并显示成功（不是卡在"测试中…"）。
    """
    from PySide6.QtWidgets import QApplication

    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    base_url, seen = echo_server
    app = QApplication.instance() or QApplication([])
    page = _AiSettingsPage(Config(tmp_path))
    page.url.setText(base_url)
    page.model.setText("x")
    page.key.setText(SECRET + "\r\n")
    try:
        page._run_test()
        assert page._test_thread is not None
        page._test_thread.join(10)
        deadline = time.time() + 5
        while not page.test_button.isEnabled() and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert "连接成功" in page.test_result.text()
        assert seen == [f"Bearer {SECRET}"]
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()


def test_legacy_dialog_worker_reports_unexpected_failure(tmp_path, monkeypatch):
    """worker 里任何意外异常都要变成失败结果（旧实现会让按钮永远停在"测试中…"）。"""
    from PySide6.QtWidgets import QApplication

    import pet.chat.settings_dialog as sd
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    dialog = ChatSettingsDialog(Config(tmp_path))

    def explode(config, timeout=10.0):
        raise ValueError(f"Invalid header value {SECRET}")

    monkeypatch.setattr(sd, "test_connection", explode)
    try:
        dialog._run_test()
        assert dialog._test_thread is not None
        dialog._test_thread.join(10)
        assert not dialog._test_thread.is_alive(), "worker 线程异常退出后必须收尾"
        deadline = time.time() + 5
        while not dialog.test.isEnabled() and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        result_text = dialog.result.text()
        assert dialog.test.isEnabled() is True, "按钮必须回到可用（不能停在测试中…）"
        assert result_text, "失败结果必须写进界面（按钮不能停在测试中…）"
        assert SECRET not in result_text
        assert dialog.test.text() == "测试连接"
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()


def test_ai_settings_page_worker_reports_unexpected_failure(tmp_path, monkeypatch):
    """现代设置页（4.5.0 主路径）同款：worker 异常也要给出失败结果。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    page = _AiSettingsPage(Config(tmp_path))

    def explode(config, timeout=10.0):
        raise ValueError(f"Invalid header value {SECRET}")

    monkeypatch.setattr(page, "_test_connection", explode)
    try:
        page._run_test()
        assert page._test_thread is not None
        page._test_thread.join(10)
        assert not page._test_thread.is_alive()
        deadline = time.time() + 5
        while not page.test_button.isEnabled() and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        result_text = page.test_result.text()
        assert page.test_button.isEnabled() is True, "按钮必须回到可用（不能停在测试中…）"
        assert result_text and result_text != "正在连接模型服务…", "失败结果必须写进界面"
        assert SECRET not in result_text
        assert page.test_button.text() == "测试连接"
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()
