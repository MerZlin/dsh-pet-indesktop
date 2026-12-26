import json
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QTimer, Qt
from shiboken6 import isValid
from PySide6.QtWidgets import QApplication, QDialog

from pet.chat import delete_confirm, legacy_widgets, session_store, widgets
from pet.chat.providers import StreamEvent
from pet.chat.service import ChatService
from pet.chat.session_store import SessionStore
from pet.config import Config
from pet.app import AppShell, PetInstance


class ScriptedService(ChatService):
    def __init__(self, parent=None):
        super().__init__(parent=parent)
        self.calls = []

    @property
    def busy(self):
        return getattr(self, "_request_id", None) is not None

    def send(self, messages, config, request_id=None, *, request_acceptance=None,
             memory_extract_hook=None):
        self.calls.append(("send", messages[-1]["content"] if messages else ""))
        self._request_acceptance = request_acceptance
        self.memory_extract_hook = memory_extract_hook
        self._request_id = request_id
        self.started.emit(request_id)
        return request_id

    def stop(self):
        if self._request_id is not None:
            self.calls.append(("stop",))
            request, self._request_id = self._request_id, None
            self.stopped.emit(request)


@pytest.mark.parametrize("accept", [False, True])
def test_windows_share_controller_and_delete_sequence(tmp_path, monkeypatch, accept):
    app = QApplication.instance() or QApplication([])
    for module in (widgets, legacy_widgets):
        monkeypatch.setattr(module, "ChatService", ScriptedService)

    options = QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected
    sequence = []
    controllers = []
    for module in (widgets, legacy_widgets):
        config = Config(tmp_path / module.__name__.rsplit(".", 1)[-1])
        config.set("chat_auto_compact", False)
        window = module.ChatWindow(config, "shenshen")
        try:
            first = window.session.session_id
            window.new_session()
            target = window.session.session_id
            events = window.service.calls
            window.input.setPlainText("hello")
            window.send_message()
            assert window.service._request_id == window._active_request_id
            assert [m.content for m in window.store.load(target, "shenshen").messages] == ["hello"]

            def answer(_dialog):
                events.append(("confirm",))
                assert window.service.busy
                assert actual_load(target, "shenshen") is not None
                assert window.session.session_id == target
                return options

            def delete(session):
                events.append(("delete", session.session_id == target))
                return actual_delete(session)

            def read_session(session_id, character_id=None, **kwargs):
                if session_id == target:
                    if ("confirm",) in events:
                        if ("recheck_delete_target",) not in events:
                            events.append(("recheck_delete_target",))
                    else:
                        events.append(("resolve_delete_target",))
                return actual_read(session_id, character_id, **kwargs)

            actual_delete = window.store.delete
            actual_load = window.store.load
            actual_read = window.store.read_session
            actual_delete_sessions = window._controller.delete_sessions

            def delete_sessions(ids):
                events.append(("controller.delete_sessions", tuple(ids) == (target,)))
                return actual_delete_sessions(ids)

            with monkeypatch.context() as patch:
                patch.setattr(window._controller, "delete_sessions", delete_sessions)
                patch.setattr(delete_confirm.DeleteConversationDialog, "exec", answer)
                patch.setattr(window.store, "delete", delete)
                patch.setattr(window.store, "read_session", read_session)
                window.delete_current_session()

            if accept:
                assert window.session.session_id == first
                assert window.store.load(target, "shenshen") is None
                assert not window.service.busy
            else:
                assert window.session.session_id == target
                assert window.store.load(target, "shenshen") is not None
                assert window.service.busy
            sequence.append(events.copy())
            controllers.append(type(window._controller))
        finally:
            window.close()
            window.deleteLater()
            app.processEvents()

    expected = [
        ("send", "hello"), ("controller.delete_sessions", True), ("resolve_delete_target",), ("confirm",),
        ("recheck_delete_target",),
    ]
    if accept:
        expected.extend([("stop",), ("delete", True)])
    assert sequence == [expected, expected]
    assert controllers[0] is controllers[1]
    assert controllers[0].__module__ == "pet.chat.session_controller"


def _wait_for(app, predicate):
    loop = QEventLoop()
    timer = QTimer()
    timer.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline = QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(loop.quit)
    if not predicate():
        timer.start(5)
        deadline.start(8000)
        loop.exec()
    assert predicate()
    app.processEvents()


@pytest.mark.parametrize("module", [widgets, legacy_widgets])
@pytest.mark.parametrize("action", ["delete", "close", "queued_completion", "completion_only"])
def test_external_delete_drops_the_real_inflight_reply(tmp_path, monkeypatch, module, action):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    cfg.set("chat_memory_enabled", False)
    window = module.ChatWindow(cfg, "shenshen")
    window.show()
    store = SessionStore(cfg.dir, getattr(cfg, "instance_id", ""))
    target = window.session
    entered, release = threading.Event(), threading.Event()
    cancellation = []
    completed = []
    extracted = []
    delivered = []
    confirms = []

    class Provider:
        def stream(self, messages, config, cancel):
            cancellation.append(cancel)
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release the provider")
            yield "late reply"

    monkeypatch.setattr(delete_confirm.DeleteConversationDialog, "exec", lambda dialog: confirms.append(dialog))
    service = window.service
    service.provider = Provider()
    service.memory_extract_hook = lambda *args: extracted.append(args)
    service.finished.connect(lambda _rid, text: delivered.append(text))
    destroyed = []
    window.destroyed.connect(lambda: destroyed.append(True))
    try:
        window.input.setPlainText("in flight")
        window.send_message()
        assert entered.wait(8)
        worker = service._worker
        worker.completed.connect(completed.append, Qt.ConnectionType.DirectConnection)
        assert store.load(target.session_id, target.character_id).messages[-1].content == "in flight"
        assert store.delete(target)
        assert store.flush()
        if action == "queued_completion":
            release.set()
            # Leave the real worker's completion queued while the GUI initiates deletion.
            assert worker.wait(8000)
        if action == "close":
            assert window.close()
        elif action == "completion_only":
            release.set()
            assert worker.wait(8000)
        elif action != "completion_only":
            window.delete_current_session()
            assert window.session.session_id != target.session_id
        if action != "completion_only":
            assert cancellation[0].is_set()
        assert not confirms
        release.set()
        if action == "close":
            _wait_for(app, lambda: destroyed)
        elif action == "completion_only":
            _wait_for(app, lambda: not service._workers and window._active_request_id is None)
            assert window.session.session_id != target.session_id
            assert not window.session.messages
            assert not delivered
            assert store.load(target.session_id, target.character_id) is None
        else:
            _wait_for(app, lambda: not service._workers and window._active_request_id is None)
            assert window.session.session_id != target.session_id
            assert not window.session.messages
            assert not window._bubbles
            if action == "queued_completion":
                assert delivered == []
        assert completed == (["late reply"] if action in {"queued_completion", "completion_only"} else [])
        assert delivered == extracted == []
        assert store.flush()
        path = store._path(target.character_id, target.session_id)
        assert not path.exists() and not path.with_suffix(".meta").exists()
        assert store.load(target.session_id, target.character_id) is None
        if action == "close":
            assert not store.list_meta(target.character_id)
    finally:
        release.set()
        if isValid(window) and window.isVisible():
            window.close()
        if not destroyed:
            _wait_for(app, lambda: destroyed)


@pytest.mark.parametrize("module", [widgets, legacy_widgets])
def test_unreadable_delete_target_is_not_quarantined_or_reported_deleted(tmp_path, monkeypatch, module):
    app = QApplication.instance() or QApplication([])
    window = module.ChatWindow(Config(tmp_path), "shenshen")
    target = window.session
    store = window.store
    assert store.flush()
    path = store._path(target.character_id, target.session_id)
    sidecar = path.with_suffix(".meta")
    sidecar_before = sidecar.read_bytes()
    path.write_bytes(b"broken session")
    confirms = []
    monkeypatch.setattr(delete_confirm.DeleteConversationDialog, "exec", lambda dialog: confirms.append(dialog))
    try:
        window.delete_current_session()
        assert not confirms
        assert window.session is target
        assert "无法读取" in window.status.text()
        assert store.flush()
        assert path.read_bytes() == b"broken session"
        assert sidecar.read_bytes() == sidecar_before
    finally:
        window.close()
        app.processEvents()


@pytest.mark.parametrize("module", [widgets, legacy_widgets])
def test_worker_done_queued_completion_blocks_new_send_until_full_reply_is_persisted(
        tmp_path, module):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    cfg.set("chat_memory_enabled", False)
    window = module.ChatWindow(cfg, "shenshen")
    window.show()
    target = window.session
    instance = PetInstance(SimpleNamespace(enable_chat=True), cfg, slot_id=0)
    instance.chat_window = window
    response = "full answer with reasoning and activity " * 12
    events = []

    class Provider:
        def stream(self, messages, config, cancel):
            events.append(("provider", messages[-1]["content"]))
            yield StreamEvent("reasoning", "reasoning sentinel")
            yield StreamEvent("status", "activity sentinel")
            yield response

    window.service.provider = Provider()
    window.service.started.connect(lambda rid: events.append(("started", rid)))
    try:
        window.input.setPlainText("first request")
        window.send_message()
        window.input.setPlainText("second request")
        assert window.store.flush()
        worker = window.service._worker
        assert worker.wait(8000)
        assert window.service.request_terminal_pending(window._active_request_id)
        assert instance.sync_look_to_chat("screen question", "screen answer") is False
        window.send_message()
        assert len([event for event in events if event[0] == "started"]) == 1
        if module is widgets:
            _wait_for(app, lambda: window._pending_finish_text == response)
            assert instance.sync_look_to_chat("screen question", "screen answer") is False
            window.send_message()
            assert len([event for event in events if event[0] == "started"]) == 1
        _wait_for(app, lambda: window._active_request_id is None)
        assert window.store.flush()
        session = window.store.load(target.session_id, target.character_id)
        replies = [message for message in session.messages if message.role == "assistant"]
        assert [message.content for message in replies] == [response]
        assert replies[0].reasoning == ("reasoning sentinel" if module is widgets else "")
        assert replies[0].activity == (["activity sentinel"] if module is widgets else [])
        assert [message.content for message in session.messages if message.role == "user"] == [
            "first request"]
        assert instance.sync_look_to_chat("screen question", "screen answer") is True
        assert window.store.flush()
        assert [message.content for message in window.store.load(
            target.session_id, target.character_id).messages] == [
                "first request", response, "screen question", "screen answer"]
    finally:
        window.close()
        app.processEvents()

@pytest.mark.parametrize("module", [widgets, legacy_widgets])
def test_role_switch_in_broadcast_preserves_accepted_memory_once(tmp_path, module):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    window = module.ChatWindow(cfg, "shenshen")
    service = window.service
    service.provider = SimpleNamespace(stream=lambda *_: iter(["answer"]))
    events = []
    service.memory_extract_hook = lambda user, reply, *_: events.append((window.character_id, user, reply))
    listener = lambda text: (events.append(text), window.switch_character("huohu"))
    service.register_global_finished(listener)
    try:
        window.input.setPlainText("question")
        window.send_message()
        _wait_for(app, lambda: window.character_id == "huohu")
        assert events == [("shenshen", "question", "answer"), "answer"]
    finally:
        service.unregister_global_finished(listener)
        window.done(0)
        app.processEvents()


@pytest.mark.parametrize("has_pet_window", [True, False])
def test_close_flushes_session_before_window_release(tmp_path, monkeypatch, has_pet_window):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    cfg.set("chat_memory_enabled", False)
    writes = []

    def record_write(path, payload):
        session_store._atomic_write(path, payload)
        writes.append((path.suffix, json.loads(payload)))

    monkeypatch.setattr(session_store, "_registry", session_store._WriterRegistry(
        lambda root: session_store._AsyncWriter(root, write=record_write)))
    window = widgets.ChatWindow(cfg, "shenshen")
    window.show()
    store = window.store
    response = "complete answer waiting in the typewriter " * 20
    window.service.provider = SimpleNamespace(stream=lambda *_args: iter([response]))
    destroyed = []
    window.destroyed.connect(lambda: destroyed.append(True))
    shell = AppShell.__new__(AppShell)
    inst = PetInstance(shell, cfg, slot_id=0)
    inst.win = SimpleNamespace(save_position=lambda: None) if has_pet_window else None
    inst.modern_chat_window = window
    shell._instances = [inst]
    for attr in ("island_chat", "todo_service", "voice_chime_service",
                 "festival_service", "_shared"):
        setattr(shell, attr, None)
    for attr in ("_mark_session_ending", "_flush_chat_memory_hits", "_release_chat_reply_reader",
                 "_stop_self_launched_harness", "_teardown_config_watcher"):
        setattr(shell, attr, lambda: None)
    shell._decode_hub = SimpleNamespace(stop_all=lambda: None)
    shell._teardown_fps_capture = lambda **_kwargs: None
    try:
        window.input.setPlainText("question")
        window.send_message()
        assert window.service._worker.wait(8000)
        _wait_for(app, lambda: window._pending_finish_text == response)
        assert store.flush()
        writes.clear()
        shell._on_about_to_quit()
        assert not store.save(window.session)
        assert [suffix for suffix, _ in writes] == [".json", ".meta"]
        payload, sidecar = (payload for _, payload in writes)
        assert [message["content"] for message in payload["messages"]] == ["question", response]
        assert sidecar["message_count"] == 2
        _wait_for(app, lambda: destroyed)
    finally:
        if isValid(window) and not destroyed:
            window.done(0)
            _wait_for(app, lambda: destroyed)
        session_store.reset_writers_for_tests()


def test_modern_close_does_not_flush_typewriter_reply_into_deleted_session(tmp_path):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    cfg.set("chat_memory_enabled", False)
    window = widgets.ChatWindow(cfg, "shenshen")
    window.show()
    target = window.session
    store = SessionStore(cfg.dir, getattr(cfg, "instance_id", ""))
    response = "reply still in the typewriter" * 20
    destroyed = []
    window.destroyed.connect(lambda: destroyed.append(True))

    class Provider:
        def stream(self, messages, config, cancel):
            yield response

    window.service.provider = Provider()
    try:
        window.input.setPlainText("ask before external deletion")
        window.send_message()
        worker = window.service._worker
        assert worker.wait(8000)
        _wait_for(app, lambda: window._pending_finish_text == response)
        assert store.delete(target)
        assert window.close()
        _wait_for(app, lambda: destroyed)
        assert store.flush()
        assert store.load(target.session_id, target.character_id) is None
        assert not store.list_meta(target.character_id)
    finally:
        if not destroyed:
            window.close()
            _wait_for(app, lambda: destroyed)
