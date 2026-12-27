"""Behavior gate for the shared desktop facts and their consumer seams."""

from types import SimpleNamespace

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import desktop_facts, platform_facts, vision
from pet.chat import memory_dream
from pet.multi_window_shared import SharedFullscreenWatcher
from pet.overlay_peripherals import FullscreenCursorWatcher, OverlayVisibilityGate
from pet.scheduler import runtime
from pet.screen_capture.vision_bridge import ChatVisionChannel


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def test_visual_reply_reads_the_shared_foreground_fact_at_call_time(monkeypatch):
    image = object()
    provider = object()
    foreground = {"process": "editor.exe", "title": "Notes"}
    monkeypatch.setattr(vision, "capture_screen_image", lambda: image)

    def encode(got_image):
        assert got_image is image
        return b"jpeg"

    def ask(jpeg, app_info, prompt, got_provider, *, pet_name):
        assert (jpeg, app_info, prompt, got_provider, pet_name) == (
            b"jpeg", "editor.exe | Notes", "persona", provider, "Fish",
        )
        return "reply"

    monkeypatch.setattr(vision, "screen_jpeg", encode)
    monkeypatch.setattr(vision, "ask_about_screen", ask)
    monkeypatch.setattr(desktop_facts, "foreground_window_info", lambda: foreground)
    assert vision.look_at_screen_reply(provider, "persona", "Fish") == (
        "reply", "editor.exe | Notes",
    )


def test_idle_consumers_follow_the_same_late_platform_patch(monkeypatch):
    snapshot = runtime.presence_provider(SimpleNamespace())
    counts = []

    def last_input(pointer):
        counts.append(1)
        pointer._obj.dwTime = 8000
        return True

    windll = SimpleNamespace(
        user32=SimpleNamespace(GetLastInputInfo=last_input),
        kernel32=SimpleNamespace(GetTickCount=lambda: 20000),
    )
    monkeypatch.setattr(desktop_facts.ctypes, "windll", windll, raising=False)
    monkeypatch.setattr(platform_facts, "is_windows", lambda: True)
    assert memory_dream._system_idle_seconds() == 12.0
    assert snapshot().idle_s == 12.0
    assert counts == [1, 1]

    monkeypatch.setattr(platform_facts, "is_windows", lambda: False)
    assert memory_dream._system_idle_seconds() == 0.0
    assert snapshot().idle_s == 0.0
    assert counts == [1, 1]


def test_overlay_default_cursor_probe_observes_shared_seam_after_construction(qapp, monkeypatch):
    monkeypatch.setattr(platform_facts, "is_windows", lambda: True)
    now = 10.0
    watcher = FullscreenCursorWatcher(
        fullscreen_probe=lambda: False, clock=lambda: now,
        overlay_visibility=OverlayVisibilityGate(),
    )
    events = []
    watcher.cursor_visibility_changed.connect(events.append)
    try:
        monkeypatch.setattr(desktop_facts, "get_cursor_visibility", lambda: "HIDDEN")
        watcher._poll_cursor()
        now += 0.1
        watcher._poll_cursor()
        assert events == []
        now += 0.15
        watcher._poll_cursor()
        assert events == ["HIDDEN"]

        monkeypatch.setattr(desktop_facts, "get_cursor_visibility", lambda: "SUPPRESSED")
        watcher._poll_cursor()
        assert events == ["HIDDEN"]
        monkeypatch.setattr(desktop_facts, "get_cursor_visibility", lambda: "UNKNOWN")
        watcher._poll_cursor()
        assert events == ["HIDDEN"]
        monkeypatch.setattr(desktop_facts, "get_cursor_visibility", lambda: "SHOWING")
        watcher._poll_cursor()
        assert events == ["HIDDEN", "SHOWING"]
    finally:
        watcher.stop()


def test_shared_legacy_watcher_reads_the_current_cursor_probe(qapp, monkeypatch):
    watcher = SharedFullscreenWatcher(None)
    events = []
    watcher.cursor_visibility_changed.connect(events.append)
    monkeypatch.setattr(desktop_facts, "get_cursor_visibility", lambda: "SUPPRESSED")
    watcher._poll_cursor()
    monkeypatch.setattr(desktop_facts, "get_cursor_visibility", lambda: "SHOWING")
    watcher._poll_cursor()
    assert events == ["SUPPRESSED", "SHOWING"]


def test_selected_region_reply_uses_the_same_foreground_fact(qapp, monkeypatch):
    config = SimpleNamespace(
        chat_settings=lambda: SimpleNamespace(
            active_config=SimpleNamespace(api_key=""), default_system_prompt="persona",
        ),
        resolve_api_key=lambda _provider: "",
    )
    image = QImage(8, 8, QImage.Format.Format_RGB32)
    image.fill(0xFF336699)

    def ask(jpeg, app_info, prompt, _provider, *, user_text):
        assert jpeg.startswith(b"\xff\xd8")
        assert (app_info, prompt, user_text) == ("editor.exe | Notes", "persona", "selection")
        return "reply"

    monkeypatch.setattr(vision, "ask_about_screen", ask)
    monkeypatch.setattr(desktop_facts, "foreground_window_info", lambda: {
        "process": "editor.exe", "title": "Notes",
    })
    assert ChatVisionChannel(config, prompt="selection")(image) == "reply"
