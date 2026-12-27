from __future__ import annotations

import pytest
from PySide6.QtWidgets import QLabel, QWidget

from pet.assistant import harness_lane
from pet.assistant.ai_settings import AiSettingsWindow
from pet.assistant.ai_settings_client import AiSettingsClient, PAGE_MODELS
from tests.test_assistant_model_input_declaration import FakeConnection, _facts
from tests.test_assistant_panel import _panel, app


PROTOCOLS = (
    "openai_chat", "anthropic_messages", "gemini_generate_content", "openai_responses",
)


class _Connection(FakeConnection):
    def call(self, method, params):
        if method == "config.schema":
            return {**super().call(method, params), "protocols": [*PROTOCOLS, "unknown-protocol"]}
        return super().call(method, params)


@pytest.mark.parametrize("protocol", (*PROTOCOLS, "unknown-protocol"))
@pytest.mark.parametrize("state", ["supported", "unsupported", "unknown"])
def test_no_wire_video_for_any_model_declaration(tmp_path, monkeypatch, protocol, state):
    connection = _Connection()
    record = connection.models_document["connections"][0]
    record["protocol"] = protocol
    old_video = {"state": state, "source": "user" if state != "unknown" else "absent"}
    record["models"][0]["facts"]["inputVideo"] = old_video
    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert window.wait_for_idle()
    panel, service, _cfg = _panel(tmp_path)
    dispatched = []
    real_lane = harness_lane.lane_for

    class _SendBoundary:
        def send_text(self, *args, **kwargs):
            dispatched.append(kwargs)
            return True

        def session_metas(self):
            return []

    try:
        window.show()
        app.processEvents()
        assert window.findChild(QWidget, "ai-settings-input-video") is None
        assert window.findChild(QLabel, "ai-settings-video-note") is None
        window._persist_document()          # 写一次：这一页不许往文档里塞视频声明
        assert window.wait_for_idle()
        expected_protocol = "openai_chat" if protocol == "unknown-protocol" else protocol
        assert connection.models_document["connections"][0]["protocol"] == expected_protocol
        assert _facts(connection.models_document, "exact-model-a")["inputVideo"] == old_video

        video = tmp_path / "trip.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        assert panel.add_attachments([str(video)]) == []
        assert "trip.mp4" in panel.attachment_notice_text()
        # 绕过托盘模拟旧队列的快照；发送前的第二道校验也必须挡住视频。
        monkeypatch.setattr(harness_lane, "lane_for", lambda owner: _SendBoundary())
        assert panel._send_text("请查看附件", attachment_paths=(video,)) is False
        assert "没有发送" in panel.attachment_notice_text()
        assert dispatched == [] and service.sent == []
        # 确认测试的发送边界确实可达，不是夹具本身永远不派发。
        assert panel._send_text("正常文本") is True
        assert len(dispatched) + len(service.sent) == 1, "正常文本必须走通一条真实发送路径"
        if dispatched:
            assert dispatched[0]["attachment_paths"] == ()
    finally:
        monkeypatch.setattr(harness_lane, "lane_for", real_lane)
        window.deleteLater()
        panel.deleteLater()
        app.processEvents()
