"""AI 对话输入区模型切换：一级模型列表、二级 API 服务商、配置落盘与多窗同步。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from petcore.api.models import ModelListError
from petcore.api.spec import ApiService
from petcore.api.store import ApiStore
from petcore.config import Config
from petcore.ui.chat import ChatController
from petcore.ui.chat import model_switch
from petcore.ui.chat import widgets as chat_widgets
from petcore.ui.chat.phone_window import PhoneChatWindow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeCredentials:
    """Keyring 替身：只回显内存里的值，测试不碰系统钥匙串。"""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get(self, owner: str, key: str) -> str:
        return self.values.get((str(owner), str(key)), "")


class FakeHost:
    def __init__(self, root: Path, services=()) -> None:
        self.root = root
        self.config = Config(root)
        self.api_store = ApiStore(root)
        for service in services:
            self.api_store.upsert(service)
        self.api_credentials = FakeCredentials()
        self.opened_settings: list[str | None] = []

    def open_settings(self, page=None, window=None):
        self.opened_settings.append(page)
        return True


def _service(
    service_id: str = "api1",
    name: str = "DeepSeek",
    model: str = "deepseek-v4-flash",
    base_url: str = "https://api.deepseek.com",
) -> ApiService:
    return ApiService(
        service_id=service_id,
        name=name,
        base_url=base_url,
        model=model,
    )


def _controller(root: Path, *, services=None) -> tuple[FakeHost, ChatController]:
    host = FakeHost(root, services or (_service(),))
    return host, ChatController(host, root)


def _open(control: ChatController, *, slot: int = 0):
    assert control.open("ai.chat", pet_slot=slot) is True
    window = control.window_for("ai.chat", slot)
    assert window is not None
    return window


def _wait_until(predicate, timeout_ms: int = 3000) -> bool:
    import time

    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        QThread.msleep(5)
    QApplication.processEvents()
    return bool(predicate())


def _close_all(control: ChatController) -> None:
    for state in control.states().values():
        if state.window is not None:
            state.window.deleteLater()


def _action(menu, prefix: str):
    for action in menu.actions():
        if action.text().startswith(prefix):
            return action
    raise AssertionError(f"menu action not found: {prefix}; got {[a.text() for a in menu.actions()]}")


def _submenu(menu):
    for action in menu.actions():
        sub = action.menu()
        if sub is not None:
            return action, sub
    raise AssertionError("no submenu action in model menu")


def test_model_button_sits_before_send_and_shows_effective_model(app, tmp_path: Path) -> None:
    host, control = _controller(tmp_path)
    host.config.set("ai_service", "api1")
    try:
        window = _open(control)
        button = window.composer.model_button
        assert button.objectName() == "composer-model-button"
        assert button.parentWidget() is window.composer.toolbar
        layout = window.composer.toolbar.layout()
        assert layout.indexOf(button) >= 0
        assert layout.indexOf(button) < layout.indexOf(window.send_button)
        assert "deepseek-v4-flash" in button.toolTip()
        assert "DeepSeek" in button.toolTip()
        assert window.provider_label.text() == "deepseek-v4-flash"
        assert "QToolButton#composer-model-button" in window.styleSheet()
        window.set_dark(True)
        assert "QToolButton#composer-model-button { background: #232833" in window.styleSheet()

        host.config.set("ai_model", "deepseek-chat")
        control._sync_model_states()  # noqa: SLF001 - 直接验证同步入口
        assert "deepseek-chat" in button.toolTip()
        assert window.provider_label.text() == "deepseek-chat"
    finally:
        _close_all(control)


def test_model_save_failure_rolls_back_and_notifies(app, tmp_path: Path, monkeypatch) -> None:
    host, control = _controller(tmp_path)
    host.config.set("ai_service", "api1")
    host.config.set("ai_model", "deepseek-v4-flash")
    def fail_save() -> None:
        raise OSError("disk")

    try:
        window = _open(control)
        monkeypatch.setattr(host.config, "save", fail_save)
        window.composer.model_selected.emit("deepseek-chat")
        QApplication.processEvents()
        assert host.config.get("ai_model") == "deepseek-v4-flash"
        assert "保存失败" in window.composer.hint.text()
    finally:
        _close_all(control)


def test_open_menu_fetches_current_service_models_once_and_refresh(app, tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_list_models(service, api_key="", *, timeout=3.0):
        calls.append((service.service_id, api_key))
        return ("deepseek-v4-flash", "deepseek-chat", "deepseek-reasoner")

    monkeypatch.setattr(model_switch, "list_models", fake_list_models)
    host, control = _controller(tmp_path)
    host.api_credentials.values[("core.api", "api1")] = "secret-key"
    host.config.set("ai_service", "api1")
    try:
        window = _open(control)
        window.composer.model_menu_opened.emit()
        assert _wait_until(lambda: len(calls) == 1)
        assert _wait_until(lambda: not control._model_loading)  # noqa: SLF001
        assert calls[0] == ("api1", "secret-key")

        menu = window.composer.build_model_menu()
        texts = [action.text() for action in menu.actions()]
        assert any("跟随服务默认" in text for text in texts)
        assert "deepseek-chat" in texts
        assert "deepseek-reasoner" in texts
        follow = _action(menu, "跟随服务默认")
        assert follow.isCheckable() and follow.isChecked()

        window.composer.model_menu_opened.emit()
        QApplication.processEvents()
        assert len(calls) == 1  # 已缓存，不再发请求

        window.composer.model_refresh_requested.emit()
        assert _wait_until(lambda: len(calls) == 2)
        assert _wait_until(lambda: not control._model_loading)  # noqa: SLF001
    finally:
        _close_all(control)


def test_selecting_model_persists_and_syncs_all_windows(app, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        model_switch,
        "list_models",
        lambda service, api_key="", *, timeout=3.0: ("deepseek-v4-flash", "deepseek-chat"),
    )
    host, control = _controller(tmp_path)
    host.config.set("ai_service", "api1")
    try:
        first = _open(control, slot=0)
        second = _open(control, slot=1)
        for window in (first, second):
            window.composer.model_menu_opened.emit()
        assert _wait_until(
            lambda: not control._model_loading  # noqa: SLF001
        )
        menu = first.composer.build_model_menu()
        _action(menu, "deepseek-chat").trigger()
        QApplication.processEvents()

        assert host.config.get("ai_model") == "deepseek-chat"
        assert Config.load(tmp_path).get("ai_model") == "deepseek-chat"
        for window in (first, second):
            assert "deepseek-chat" in window.composer.model_button.toolTip()
            assert window.provider_label.text() == "deepseek-chat"

        follow = _action(first.composer.build_model_menu(), "跟随服务默认")
        follow.trigger()
        QApplication.processEvents()
        assert host.config.get("ai_model") == ""
        assert Config.load(tmp_path).get("ai_model") == ""
        for window in (first, second):
            assert "deepseek-v4-flash" in window.composer.model_button.toolTip()
            assert window.provider_label.text() == "deepseek-v4-flash"
    finally:
        _close_all(control)


def test_service_submenu_switches_provider_and_clears_model(app, tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    def fake_list_models(service, api_key="", *, timeout=3.0):
        calls.append(service.service_id)
        if service.service_id == "api2":
            return ("local-model", "local-model-coder")
        return ("deepseek-v4-flash",)

    monkeypatch.setattr(model_switch, "list_models", fake_list_models)
    services = (
        _service("api1", "DeepSeek", "deepseek-v4-flash"),
        _service("api2", "Local", "local-model", "http://127.0.0.1:9931"),
    )
    host = FakeHost(tmp_path, services)
    host.config.set("ai_service", "api1")
    host.config.set("ai_model", "deepseek-chat")
    control = ChatController(host, tmp_path)
    try:
        window = _open(control)
        menu = window.composer.build_model_menu()
        _menu_action, submenu = _submenu(menu)
        sub_texts = [action.text() for action in submenu.actions()]
        assert any("DeepSeek" in text and "api1" in text for text in sub_texts)
        assert any("Local" in text and "api2" in text for text in sub_texts)
        assert _action(submenu, "DeepSeek").isChecked()
        assert not _action(submenu, "Local").isChecked()

        _action(submenu, "Local").trigger()
        QApplication.processEvents()
        assert host.config.get("ai_service") == "api2"
        assert host.config.get("ai_model") == ""
        reloaded = Config.load(tmp_path)
        assert reloaded.get("ai_service") == "api2"
        assert reloaded.get("ai_model") == ""
        assert _wait_until(lambda: "api2" in calls)
        assert _wait_until(lambda: not control._model_loading)  # noqa: SLF001
        assert "local-model" in window.composer.model_button.toolTip()
        assert "Local" in window.composer.model_button.toolTip()

        menu2 = window.composer.build_model_menu()
        _menu_action2, submenu2 = _submenu(menu2)
        assert _action(submenu2, "Local").isChecked()
        texts2 = [action.text() for action in menu2.actions()]
        assert "local-model-coder" in texts2
    finally:
        _close_all(control)


def test_fetch_failure_shows_reason_and_keeps_local_candidates(app, tmp_path: Path, monkeypatch) -> None:
    calls = []

    def failing(service, api_key="", *, timeout=3.0):
        calls.append(1)
        raise ModelListError("network")

    monkeypatch.setattr(model_switch, "list_models", failing)
    host, control = _controller(tmp_path)
    host.config.set("ai_service", "api1")
    try:
        window = _open(control)
        window.composer.model_menu_opened.emit()
        assert _wait_until(lambda: len(calls) == 1)
        assert _wait_until(lambda: not control._model_loading)  # noqa: SLF001
        assert control._model_errors  # noqa: SLF001

        menu = window.composer.build_model_menu()
        texts = [action.text() for action in menu.actions()]
        assert any("获取模型列表失败" in text or "无法连接" in text for text in texts)
        assert "deepseek-v4-flash" in texts
        assert _action(menu, "deepseek-v4-flash").isEnabled()

        window.composer.model_menu_opened.emit()
        QApplication.processEvents()
        assert len(calls) == 1  # 失败后不因重复打开而循环请求

        window.composer.model_refresh_requested.emit()
        assert _wait_until(lambda: len(calls) == 2)
        assert _wait_until(lambda: not control._model_loading)  # noqa: SLF001
    finally:
        _close_all(control)


def test_custom_model_and_no_service_entry(app, tmp_path: Path, monkeypatch) -> None:
    host, control = _controller(tmp_path)
    host.config.set("ai_service", "api1")
    try:
        window = _open(control)
        monkeypatch.setattr(
            chat_widgets.QInputDialog,
            "getText",
            staticmethod(lambda *args, **kwargs: ("custom-model", True)),
        )
        menu = window.composer.build_model_menu()
        _action(menu, "自定义模型").trigger()
        QApplication.processEvents()
        assert host.config.get("ai_model") == "custom-model"
        assert Config.load(tmp_path).get("ai_model") == "custom-model"
    finally:
        _close_all(control)

    empty_host = FakeHost(tmp_path / "empty", ())
    empty_control = ChatController(empty_host, tmp_path / "empty")
    try:
        window = _open(empty_control)
        menu = window.composer.build_model_menu()
        texts = [action.text() for action in menu.actions()]
        assert any("还没有可用的 API 服务" in text for text in texts)
        assert not _action(menu, "还没有可用的 API 服务").isEnabled()
        _action(menu, "打开 API 与模型设置").trigger()
        QApplication.processEvents()
        assert empty_host.opened_settings == ["api"]
    finally:
        _close_all(empty_control)


def test_phone_window_keeps_model_button_before_send(app, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        model_switch,
        "list_models",
        lambda service, api_key="", *, timeout=3.0: ("deepseek-v4-flash", "deepseek-chat"),
    )
    host, control = _controller(tmp_path)
    host.config.set("chat_layout", "phone")
    host.config.set("ai_service", "api1")
    try:
        window = _open(control)
        assert isinstance(window, PhoneChatWindow)
        window.show()
        QApplication.processEvents()
        button = window.composer.model_button
        assert button.isVisible() is True
        layout = window.composer.toolbar.layout()
        assert layout.indexOf(button) < layout.indexOf(window.send_button)
        assert button.maximumWidth() <= 140
    finally:
        _close_all(control)
