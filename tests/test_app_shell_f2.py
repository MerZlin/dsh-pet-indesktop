from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QObject, QThread, Signal
from PySide6.QtWidgets import QApplication

from pet.app import AppShell


class _QuitSignal(QObject):
    aboutToQuit = Signal()


def test_about_to_quit_keeps_service_teardown_order(monkeypatch):
    from pet.chat import session_store
    from pet.chat.service import ChatService

    calls = []
    shell = AppShell.__new__(AppShell)
    shell._instances = []
    shell.island_collision = SimpleNamespace(stop=lambda: calls.append("wall"))
    shell.island_chat = SimpleNamespace(close=lambda: calls.append("bubble"))
    shell.todo_service = SimpleNamespace(stop=lambda: calls.append("todo"))
    shell.voice_chime_service = SimpleNamespace(stop=lambda: calls.append("voice"))
    shell.festival_service = SimpleNamespace(stop=lambda: calls.append("festival"))
    shell._hotkeys = SimpleNamespace(uninstall=lambda: calls.append("hotkeys"))
    shell._shared = SimpleNamespace(stop_all=lambda: calls.append("shared"))
    shell._decode_hub = SimpleNamespace(stop_all=lambda: calls.append("decode"))
    shell._mark_session_ending = lambda: calls.append("session")
    shell._flush_chat_memory_hits = lambda: calls.append("memory")
    shell._release_chat_reply_reader = lambda: calls.append("reader")
    shell._stop_self_launched_harness = lambda: calls.append("harness")

    def stop_fps(*, terminate_session):
        assert terminate_session
        calls.append("fps")

    shell._teardown_fps_capture = stop_fps
    shell._teardown_config_watcher = lambda: calls.append("config")

    def close_writers(*, permanent):
        assert permanent
        calls.append("writers")
        return True

    monkeypatch.setattr(session_store, "close_all_writers", close_writers)
    monkeypatch.setattr(ChatService, "unregister_global_finished", lambda cb: calls.append("unsubscribe"))
    signal = _QuitSignal()
    signal.aboutToQuit.connect(shell._on_about_to_quit)
    signal.aboutToQuit.emit()
    signal.aboutToQuit.emit()

    assert calls == [
        "session", "bubble", "writers", "unsubscribe", "memory", "reader", "todo", "voice",
        "festival", "wall", "hotkeys", "shared", "decode", "harness", "fps", "config",
    ]
    assert shell.island_chat is None
    assert shell._exit_started  # the phase recorder replaced _mark_session_ending


def test_config_and_settings_timers_follow_watcher_lifetime(tmp_path):
    app = QApplication.instance() or QApplication([])
    shell = AppShell.__new__(AppShell)
    shell.config = SimpleNamespace(dir=tmp_path, path=tmp_path / "config.json",
                                   get=lambda key, default: default)
    shell._instances = []
    shell.assemble_config_watch()
    shell.assemble_settings_process()

    shell._install_config_watcher()
    watcher = shell._config_watcher
    reload_timer = shell._config_reload_timer
    settings_timer = shell._settings_watch_timer
    try:
        assert all(obj.thread() == app.thread() for obj in (watcher, reload_timer, settings_timer))
        assert QThread.currentThread() == app.thread()
        assert not settings_timer.isActive()
        shell._install_config_watcher()
        assert shell._config_watcher is watcher
        assert shell._settings_watch_timer is settings_timer

        shell._mark_settings_child(True)
        shell._arm_config_reload()
        assert settings_timer.isActive() and reload_timer.isActive()
    finally:
        shell._teardown_config_watcher()

    assert shell._config_watcher is None
    assert not reload_timer.isActive() and not settings_timer.isActive()
