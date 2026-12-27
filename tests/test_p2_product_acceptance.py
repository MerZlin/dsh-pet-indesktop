from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from pet.chat import widgets, legacy_widgets
from pet.chat.models import ProviderConfig
from pet.chat.service import ChatService
from pet.chat.session_store import SessionStore
from pet.config import Config
from pet.quick_chat import QuickChatBubble
from pet.services import look_session_sync


def _wait_for(app, predicate, timeout_ms=8000):
    loop = QEventLoop()
    poll = QTimer()
    poll.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline = QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(loop.quit)
    if not predicate():
        poll.start(5)
        deadline.start(timeout_ms)
        loop.exec()
    poll.stop()
    assert predicate()


def _provider(answer):
    return SimpleNamespace(stream=lambda *_args: iter([answer]))


def test_worker_completion_waits_for_product_acceptance_before_side_effects():
    app = QApplication.instance() or QApplication([])
    service = ChatService(provider=_provider("answer"))
    config = ProviderConfig(provider_id="test", name="test", base_url="http://invalid", model="test")
    events = []
    listener = lambda text: events.append(("broadcast", text))
    service.register_global_finished(listener)
    service.memory_extract_hook = lambda *args: events.append(("memory", args[1]))
    service.finished.connect(lambda _rid, text: events.append(("finished", text)))
    try:
        rid = service.send([{"role": "user", "content": "ask"}], config)
        _wait_for(app, lambda: bool(events))
        assert events == [("finished", "answer")]
        assert service.accept_finished(rid) is True
        assert service.accept_finished(rid) is False
        assert events == [("finished", "answer"), ("memory", "answer"), ("broadcast", "answer")]
    finally:
        service.unregister_global_finished(listener)
        service.shutdown()
        app.processEvents()


@pytest.mark.parametrize("module", [widgets, legacy_widgets])
def test_rejected_reply_write_does_not_broadcast_or_extract(tmp_path, module, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    config.set("chat_auto_compact", False)
    window = module.ChatWindow(config, "shenshen")
    window.service.provider = _provider("answer")
    events = []
    window.service.register_global_finished(events.append)
    window.service.memory_extract_hook = lambda *args: events.append(args[1])
    try:
        window.input.setPlainText("question")
        window.send_message()
        assert window.service._worker.wait(8000)
        monkeypatch.setattr(window.store, "save", lambda *_: False)
        _wait_for(app, lambda: window._active_request_id is None)
        assert events == []
        assert [m.content for m in window.session.messages] == ["question"]
    finally:
        window.service.unregister_global_finished(events.append)
        window.done(0)
        app.processEvents()


@pytest.mark.parametrize("action", ["delete", "switch", "close", "accept"])
def test_quick_chat_queued_reply_is_bound_to_original_session(tmp_path, action):
    app = QApplication.instance() or QApplication([])
    bubble = QuickChatBubble(Config(tmp_path))
    service, store, original = bubble.service, bubble.store, bubble.session
    service.provider = _provider("quick answer")
    events = []
    service.memory_extract_hook = lambda user, text, *_: events.append((user, text))
    service.register_global_finished(events.append)
    try:
        bubble.input.setText("question")
        bubble._send()
        assert service._worker.wait(8000)
        if action == "delete":
            assert store.delete(original)
        elif action == "switch":
            bubble.switch_character("huohu")
        elif action == "close":
            bubble.close()
        _wait_for(app, lambda: not service._workers and not bubble.request_in_flight())
        assert events == ([("question", "quick answer"), "quick answer"] if action == "accept" else [])
        assert store.flush()
        live = store.load(original.session_id, original.character_id)
        if action == "delete":
            assert live is None
        else:
            assert [m.content for m in live.messages] == (["question", "quick answer"] if action == "accept" else ["question"])
    finally:
        service.unregister_global_finished(events.append)
        bubble.close()
        app.processEvents()


def test_quick_chat_user_append_does_not_recreate_session_after_delete(tmp_path):
    app = QApplication.instance() or QApplication([])
    bubble = QuickChatBubble(Config(tmp_path))
    session = bubble.session
    assert bubble.store.flush()
    assert bubble.store.delete(session)
    assert bubble.store.flush()
    bubble.input.setText("question")
    bubble._send()
    assert bubble.store.load(session.session_id, session.character_id) is None
    bubble.close()
    app.processEvents()


def test_look_sync_reports_writer_rejection(tmp_path, monkeypatch):
    store = SessionStore(tmp_path, "")
    session = store.create("shenshen", "test", "system")
    store.save(session)
    store.flush()
    monkeypatch.setattr(SessionStore, "append_messages_with_status",
                        lambda self, *_args, **_kwargs: (session, False, False))
    config = SimpleNamespace(dir=tmp_path, instance_id="", get=lambda _key, default=None: "shenshen",
                             chat_settings=lambda: SimpleNamespace(active_provider="test", default_system_prompt="system"))
    assert look_session_sync.append_look_turn(config, "look", "reply") is False


def test_file_digest_race_after_session_selection_does_not_save_old_snapshot(tmp_path, monkeypatch):
    from pet.chat import agent_sync

    store = SessionStore(tmp_path, "")
    session = store.create("shenshen", "test", "system")
    store.save(session)
    store.flush()
    original = SessionStore.append_messages_with_status

    def delete_between_selection_and_append(self, selected, messages, **options):
        self.delete(selected)
        self.flush()
        return original(self, selected, messages, **options)

    monkeypatch.setattr(SessionStore, "append_messages_with_status", delete_between_selection_and_append)
    assert agent_sync.append_to_main_session(tmp_path, "", "shenshen", "marker", "digest", skip_title_prefix="文件解读：") is False
    assert SessionStore(tmp_path, "").load(session.session_id, "shenshen") is None


def test_retry_is_blocked_while_reply_drains_and_when_worker_terminal_is_queued(tmp_path):
    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    config.set("chat_auto_compact", False)
    window = widgets.ChatWindow(config, "shenshen")
    window.service.provider = _provider("reply" * 18)
    window.input.setPlainText("question")
    window.send_message()
    rid = window._active_request_id
    window.service._worker.wait(8000)
    window.retry_last()
    assert window._active_request_id == rid
    _wait_for(app, lambda: window._pending_finish_text is not None)
    window.retry_last()
    assert window._active_request_id == rid
    window.done(0)
    app.processEvents()


@pytest.mark.parametrize("module", [widgets, legacy_widgets])
@pytest.mark.parametrize("clear_before_retry", [False, True])
def test_failed_turn_retry_requires_original_user_and_delivers_once(tmp_path, module, clear_before_retry):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    window = module.ChatWindow(cfg, "shenshen")
    target = window.session
    effects = []
    service = window.service
    service.memory_extract_hook = lambda user, text, *_: effects.append((user, text))
    service.register_global_finished(effects.append)
    try:
        service.provider = SimpleNamespace(stream=lambda *_: iter([]))
        window.input.setPlainText("original question")
        window.send_message()
        _wait_for(app, lambda: window._active_request_id is None and not service._workers)
        service.provider = _provider("retry answer")
        if clear_before_retry:
            assert window.store.clear(target) is not None
        window.retry_last()
        if clear_before_retry:
            assert window._active_request_id is None
            assert not service._workers
            assert window.store.load(target.session_id, target.character_id).messages == []
            assert effects == []
        else:
            _wait_for(app, lambda: window._active_request_id is None and not service._workers)
            assert effects == [("original question", "retry answer"), "retry answer"]
            assert [m.content for m in window.store.load(target.session_id, target.character_id).messages] == [
                "original question", "retry answer"]
    finally:
        service.unregister_global_finished(effects.append)
        window.done(0)
        app.processEvents()


@pytest.mark.parametrize("action", ["delete", "switch", "clear"])
def test_modern_invalidation_during_drain_settles_while_window_stays_open(tmp_path, action, monkeypatch):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    window = widgets.ChatWindow(cfg, "shenshen")
    window.show()
    target = window.session
    service = window.service
    service.provider = _provider("long answer " * 12)
    effects = []
    service.register_global_finished(effects.append)
    service.memory_extract_hook = lambda *args: effects.append(args)
    try:
        window.input.setPlainText("question")
        window.send_message()
        _wait_for(app, lambda: window._pending_finish_text is not None)
        assert effects == []
        if action == "delete":
            assert window.store.delete(target)
        elif action == "clear":
            monkeypatch.setattr(window, "_confirm_clear_current_session", lambda: True)
            window.clear_session()
        else:
            window.switch_character("huohu")
        _wait_for(app, lambda: window._active_request_id is None)
        assert window.isVisible() and not window._reply_pending()
        assert effects == []
        old = window.store.load(target.session_id, target.character_id)
        assert not old or all(m.role != "assistant" for m in old.messages)
    finally:
        service.unregister_global_finished(effects.append)
        window.done(0)
        app.processEvents()


@pytest.mark.parametrize("module", [widgets, legacy_widgets])
@pytest.mark.parametrize("disk_failure", [False, True])
def test_effects_wait_for_full_reply_on_disk(tmp_path, module, disk_failure, monkeypatch):
    import json
    import threading
    from pet.chat import session_store

    app = QApplication.instance() or QApplication([])
    entered, release = threading.Event(), threading.Event()

    def write(path, payload):
        if path.suffix == ".json" and any(
                m.get("role") == "assistant" for m in json.loads(payload).get("messages", [])):
            entered.set()
            if not release.wait(12) or disk_failure:
                raise OSError("injected write failure")
        session_store._atomic_write(path, payload)

    monkeypatch.setattr(session_store, "_registry", session_store._WriterRegistry(
        lambda root: session_store._AsyncWriter(root, write=write)))
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    window = module.ChatWindow(cfg, "shenshen")
    service = window.service
    service.provider = _provider("full answer")
    path = window.store._path(window.character_id, window.session.session_id)
    events = []
    service.memory_extract_hook = lambda user, reply, *_: events.append((user, reply))
    listener = lambda text: events.append(json.loads(path.read_text(encoding="utf-8"))["messages"][-1]["content"])
    service.register_global_finished(listener)
    try:
        window.input.setPlainText("user")
        window.send_message()
        _wait_for(app, entered.is_set)
        assert events == []
        window.retry_last()
        assert window._active_request_id is not None
        release.set()
        _wait_for(app, lambda: window._active_request_id is None)
        assert events == ([] if disk_failure else [("user", "full answer"), "full answer"])
    finally:
        release.set()
        service.unregister_global_finished(listener)
        window.done(0)
        app.processEvents()
        session_store.reset_writers_for_tests()
