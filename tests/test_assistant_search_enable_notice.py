from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from pet.assistant.harness_session import host_tools_declaration
from pet.assistant.panel import AssistantPanel
from pet.config import Config
from pet.settings_slot_config import SlotRoutedConfig
from tests.test_assistant_panel import _FakeService, _panel, _pump_until, app


QUERY = "请联网搜索今天的天气"


def _request(panel, text=QUERY):
    panel.set_input_text(text)
    panel.send_message()
    app.processEvents()
    button = panel.findChild(QPushButton, "assistant-enable-web-search")
    return button if button is not None and button.isVisible() else None


def test_first_search_offers_one_click_and_sends_the_same_turn(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        cfg.data["chat"]["web_search"].update(enabled=False, engine="duckduckgo")
        assert cfg.save()
        assert "webSearch" not in host_tools_declaration(cfg)
        panel.show()
        button = _request(panel)
        assert button is not None, "首次要求联网时须在对话页内出现启用入口"
        assert "联网搜索未开启" in panel.attachment_notice_text()
        assert service.sent == []
        assert panel.input_text() == QUERY
        assert _request(panel) is button

        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert _pump_until(lambda: len(service.sent) == 1)
        assert service.sent[0][1].web_search.enabled is True
        saved = Config(base=tmp_path).chat_settings().web_search
        assert saved.enabled is True and saved.engine == "duckduckgo"
        assert host_tools_declaration(cfg)["webSearch"]["backend"] == "duckduckgo"
        assert not button.isVisible()
        service.finished.emit(service.sent[0][2], "收到")
        assert _pump_until(lambda: not panel._busy)

        assert _request(panel, "帮我上网查一下明天的天气") is None
        assert len(service.sent) == 2
        assert service.sent[-1][1].web_search.enabled is True
    finally:
        panel.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("raises", [False, True])
def test_failed_enable_preserves_disk_draft_and_disabled_state(tmp_path, monkeypatch, raises):
    panel, service, cfg = _panel(tmp_path)
    try:
        assert cfg.save()
        before = cfg.path.read_bytes()
        intent = cfg.capture_write_intent("chat")
        panel.show()
        button = _request(panel)
        assert button is not None, "搜索关闭时须有可点击的启用入口"

        def fail():
            if raises:
                raise OSError("disk unavailable")
            return False

        monkeypatch.setattr(cfg, "save", fail)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert "未生效" in panel.attachment_notice_text()
        assert button.isVisible()
        assert cfg.chat_settings().web_search.enabled is False
        assert cfg.path.read_bytes() == before
        assert cfg.capture_write_intent("chat") == intent
        assert service.sent == []
        assert panel.input_text() == QUERY
    finally:
        panel.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("text", [
    "不要联网搜索，凭记忆回答", "如何开启联网搜索？", "请搜索这份文档", "我要上网去玩了",
])
def test_search_notice_does_not_intercept_non_requests(tmp_path, text):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        assert _request(panel, text) is None
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        app.processEvents()


def test_slot_panel_enable_is_committed_to_shared_chat_without_saving_slot_drafts(tmp_path):
    main = Config(base=tmp_path)
    assert main.save()
    slot = Config(base=tmp_path, instance_id="slot-0")
    cfg = SlotRoutedConfig(slot, main, 0)
    service = _FakeService()
    panel = AssistantPanel(cfg, service=service)
    try:
        cfg.set("scale", 1.25)
        slot_before = slot.path.read_bytes() if slot.path.exists() else None
        panel.show()
        button = _request(panel)
        assert button is not None
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert _pump_until(lambda: len(service.sent) == 1)
        assert Config(base=tmp_path).chat_settings().web_search.enabled is True
        assert cfg.get("scale") == 1.25
        assert (slot.path.read_bytes() if slot.path.exists() else None) == slot_before
    finally:
        panel.deleteLater()
        app.processEvents()


def test_enabling_does_not_send_an_edited_unsent_draft(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        button = _request(panel)
        assert button is not None
        draft = "请联网搜索另一个主题（尚未按发送）"
        panel.set_input_text(draft)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert cfg.chat_settings().web_search.enabled is True
        assert service.sent == []
        assert panel.input_text() == draft
    finally:
        panel.deleteLater()
        app.processEvents()
