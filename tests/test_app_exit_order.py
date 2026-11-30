"""Run real app exit in fresh Qt processes (the writer exit latch is permanent)."""
from __future__ import annotations

import importlib.abc
import os
import site
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("topology", ["legacy", "overlay"])
@pytest.mark.parametrize("variant", ["slow", "queued", "deleted", "no-chat", "assistant"])
def test_real_qt_exit_order(tmp_path, topology, variant):
    result = subprocess.run(
        [sys.executable, "-m", "tests.test_app_exit_order", str(tmp_path), topology, variant],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen",
             "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
             "APPDATA": str(tmp_path), "LOCALAPPDATA": str(tmp_path),
             "XDG_CONFIG_HOME": str(tmp_path), "PET_RENDER_TOPOLOGY": topology,
             "PYTHONPATH": os.pathsep.join([str(ROOT), site.getusersitepackages()])},
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=35,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout.strip())


def _exercise(root, topology, variant):
    if variant == "no-chat":
        class NoChat(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.split(".")[:2] in (["pet", "chat"], ["pet", "assistant"]):
                    raise ModuleNotFoundError(fullname)

        sys.meta_path.insert(0, NoChat())

    from PySide6.QtCore import QEvent, QObject, QTimer
    from PySide6.QtWidgets import QApplication

    from pet import feature_activation
    from pet.app import AppShell
    from pet.config import Config

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    cfg = Config(root)
    cfg.set("chat_auto_compact", False)
    cfg.set("chat_memory_enabled", False)
    cfg.set("feature_activation", {"version": 2, "enabled": ["chat"] if variant != "no-chat" else []})
    feature_activation.decide_and_freeze(cfg)
    events = []
    started = time.perf_counter()

    if variant != "no-chat":
        from pet.chat import session_store, widgets

        entered, deliver = threading.Event(), threading.Event()
        atomic_write = session_store._atomic_write
        response = "finished response " * 20

        def write(path, payload):
            if variant == "slow" and response.encode() in payload and path.suffix == ".json":
                entered.set()
                assert deliver.wait(8)
            atomic_write(path, payload)
            if response.encode() in payload:
                events.append("reply-json")

        session_store._registry = session_store._WriterRegistry(
            lambda path: session_store._AsyncWriter(path, write=write))
        window = widgets.ChatWindow(cfg, "shenshen")
        window.service.provider = SimpleNamespace(stream=lambda *_: iter([response]))
        window.service.register_global_finished(lambda _text: events.append("reply-published"))
        window.finished.connect(lambda _: events.append("chat-close"))
        window.input.setPlainText("question")
        window.send_message()
        assert window.service._worker.wait(8000)
        store, target = window.store, window.session
        assert store.flush()
        if variant == "deleted":
            assert store.delete(target)
            assert store.load(target.session_id, target.character_id) is None

        close_writers = session_store.close_all_writers

        def writers(**kwargs):
            result = close_writers(**kwargs)
            events.append("writer-close")
            return result

        session_store.close_all_writers = writers

    shell = AppShell(app, cfg, enable_chat=variant != "no-chat")
    shell._stop_self_launched_harness = lambda: events.append("background-stop")
    shell._install_global_hotkeys = lambda: None
    shell.start()
    if variant != "no-chat":
        shell.instance.modern_chat_window = window
    if variant == "assistant":
        from pet.assistant.panel import AssistantPanel

        panel = AssistantPanel(cfg)
        panel.has_live_work = lambda: True
        panel.show()
        shell.instance.assistant_panel = panel
        panel.finished.connect(lambda _: events.append("assistant-close"))
    overlay = shell._overlay_shell
    pet_window = overlay.overlay if overlay is not None else shell.instance.win

    class CloseObserver(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Type.Close:
                events.append("pet-close")
            return False

    observer = CloseObserver()
    pet_window.installEventFilter(observer)
    if overlay is not None:
        save = overlay.save_position
        stop = overlay.driver.stop
        shutdown = overlay.lib.shutdown
        overlay.save_position = lambda: (events.append("position"), save())
        overlay.driver.stop = lambda: (events.append("driver-stop"), stop())
        overlay.lib.shutdown = lambda: (events.append("library-stop"), shutdown())

    def exit_now():
        if variant == "slow":
            # The writer only releases after the GUI enters reply settlement.
            wait = store.wait_for_ticket

            def wait_for_ticket(*args, **kwargs):
                events.append("settle-wait")
                assert entered.wait(8)
                deliver.set()
                return wait(*args, **kwargs)

            store.wait_for_ticket = wait_for_ticket
        app.exit(0) if variant == "slow" else shell.request_app_quit()

    if variant == "slow":
        def ready_to_quit():
            if window._controller._reply_write is not None:
                exit_now()
            else:
                QTimer.singleShot(5, ready_to_quit)

        QTimer.singleShot(0, ready_to_quit)
    else:
        # No event pumping between worker completion and this exit request.
        exit_now()
        QTimer.singleShot(0, exit_now)
    QTimer.singleShot(15000, lambda: app.exit(99))
    assert app.exec() == 0
    app.aboutToQuit.emit()
    events.append("qt-return")
    print(topology, variant, events, f"{time.perf_counter() - started:.3f}s", flush=True)
    assert events.count("pet-close") == events.count("background-stop") == 1
    assert events.index("pet-close") < events.index("background-stop") < events.index("qt-return")
    if overlay is not None:
        assert events.count("position") == events.count("driver-stop") == events.count("library-stop") == 1
        assert events.index("position") < events.index("driver-stop") < events.index("library-stop")
    if variant == "assistant":
        assert events.count("assistant-close") == 1
        assert events.index("assistant-close") < events.index("pet-close")
    if variant == "no-chat":
        assert not {"pet.chat", "pet.assistant"}.intersection(sys.modules)
    else:
        assert events.count("writer-close") == events.count("chat-close") == 1
        assert events.index("chat-close") < events.index("pet-close") < events.index("writer-close")
        assert events.index("writer-close") < events.index("background-stop")
        if variant == "deleted":
            assert store.load(target.session_id, target.character_id) is None
            assert "reply-json" not in events and "reply-published" not in events
        else:
            assert [m.content for m in store.load(target.session_id, target.character_id).messages] == [
                "question", response,
            ]
            assert events.count("reply-json") == events.count("reply-published") == 1
            assert events.index("reply-json") < events.index("reply-published") < events.index("chat-close")


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]), *sys.argv[2:])
