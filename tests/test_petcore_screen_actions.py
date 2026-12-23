"""截图动作调度：按 priority 回退、原文传递、全部失败的可见原因。"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from petcore.contracts.screen import ScreenCapture
from petcore.ui.screen import ScreenAskController


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _capture() -> ScreenCapture:
    return ScreenCapture(png=b"png-bytes", width=8, height=6, screen_name="fake")


def _wait(app, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


@pytest.fixture()
def controller(app, tmp_path: Path):
    control = ScreenAskController(None, tmp_path)
    yield control
    for state in control._states.values():
        state.window.close()


def test_action_handlers_run_in_priority_order_and_fall_through(app, controller) -> None:
    calls: list[tuple[str, str, str]] = []

    def local(action, text, png, slot):
        calls.append(("local", action, text))
        return ""

    def ai(action, text, png, slot):
        calls.append(("ai", action, text))
        return "AI 结果"

    controller.on_action("tool.ocr", local, priority=10, actions=("ocr",))
    controller.on_action("ai.chat", ai, priority=100, actions=("ocr", "translate"))

    assert controller.supports_action("ocr") is True
    assert controller.supports_action("translate") is True
    assert controller.supports_action("copy") is False

    assert controller.open_action("ai.chat", "ocr", _capture(), pet_slot=0) is True
    window = controller.window_for("ai.chat", 0)
    assert _wait(app, lambda: window is not None and not window.is_waiting())
    assert calls == [("local", "ocr", ""), ("ai", "ocr", "")]
    assert window is not None
    assert window.messages()[-1]["content"] == "AI 结果"
    assert window.windowTitle() == "截图提取文字"


def test_translate_receives_the_local_source_text(app, controller) -> None:
    seen: list[tuple[str, str]] = []

    def ai(action, text, png, slot):
        seen.append((action, text))
        return "译文"

    controller.on_action("ai.chat", ai, priority=100, actions=("translate",))
    assert controller.open_action("ai.chat", "translate", _capture(), text="原文") is True
    window = controller.window_for("ai.chat")
    assert _wait(app, lambda: window is not None and not window.is_waiting())
    assert seen == [("translate", "原文")]
    assert window is not None and window.messages()[-1]["content"] == "译文"
    assert window.windowTitle() == "截图翻译"


def test_no_handler_reports_a_visible_reason(app, controller) -> None:
    assert controller.open_action("ai.chat", "ocr", _capture()) is False
    window = controller.window_for("ai.chat")
    assert window is not None
    assert "没有可用的识别引擎" in window.status_text()


def test_all_handlers_empty_reports_a_visible_reason(app, controller) -> None:
    controller.on_action("tool.ocr", lambda *_args: "", priority=10, actions=("ocr",))
    assert controller.open_action("ai.chat", "ocr", _capture()) is True
    window = controller.window_for("ai.chat")
    assert _wait(app, lambda: window is not None and not window.is_waiting())
    assert window is not None
    assert "没有可用的识别引擎" in window.status_text()


def test_handler_exception_is_treated_as_no_text(app, controller) -> None:
    def broken(*_args):
        raise RuntimeError("boom")

    controller.on_action("tool.ocr", broken, priority=10, actions=("ocr",))
    controller.on_action("ai.chat", lambda *_a: "兜底文本", priority=100, actions=("ocr",))
    assert controller.open_action("ai.chat", "ocr", _capture()) is True
    window = controller.window_for("ai.chat")
    assert _wait(app, lambda: window is not None and not window.is_waiting())
    assert window is not None and window.messages()[-1]["content"] == "兜底文本"


def test_stale_action_reply_is_dropped(app, controller) -> None:
    controller.on_action("ai.chat", lambda *_a: "旧结果", actions=("ocr",))
    assert controller.open_action("ai.chat", "ocr", _capture()) is True
    window = controller.window_for("ai.chat")
    assert _wait(app, lambda: window is not None and not window.is_waiting())

    # 新一次动作让旧 generation 作废：迟到的结果不能再写进新会话。
    assert controller.open_action("ai.chat", "ocr", _capture()) is True
    window.clear_messages()
    state = controller._states[("ai.chat", 0)]
    controller._apply_action_reply("ai.chat", 0, state.generation - 1, "迟到结果")
    assert all(item["content"] != "迟到结果" for item in window.messages())


def test_repeated_capture_keeps_one_active_and_only_latest_pending(app, controller):
    entered, release = threading.Event(), threading.Event()
    calls, fallbacks, tokens = [], [], []

    def recognize(action, text, png, slot, *, cancel=None):
        calls.append(text)
        tokens.append(cancel)
        if text == "0":
            entered.set()
            release.wait(15)
            return ""
        return text

    controller.on_action("ocr", recognize, priority=1)
    controller.on_action("fallback", lambda *args: fallbacks.append(args))
    try:
        for i in range(8):
            assert controller.open_action("ai.chat", "ocr", _capture(), text=str(i))
            if not i:
                assert entered.wait(5)
        assert calls == ["0"]
        assert tokens[0].is_set()
        release.set()
        window = controller.window_for("ai.chat")
        assert _wait(app, lambda: not window.is_waiting())
        assert calls == ["0", "7"]
        assert not fallbacks
        assert window.messages()[-1]["content"] == "7"
    finally:
        release.set()


def test_ask_superseded_by_ocr_is_cancelled_without_blocking_other_slots(app, controller):
    release, started, other = threading.Event(), threading.Event(), threading.Event()
    tokens = []

    def ask(question, png, history, slot, *, cancel):
        tokens.append(cancel)
        started.set()
        release.wait(15)
        return "stale"

    def action(kind, text, png, slot):
        if slot == 1:
            other.set()
        return "current"

    controller.on_ask("ai.chat", ask)
    controller.on_action("ocr", action)
    controller.open("ai.chat", _capture())
    window = controller.window_for("ai.chat")
    try:
        window.input.setText("question")
        assert window.send_current()
        assert started.wait(5)
        controller.open_action("ai.chat", "ocr", _capture())
        controller.open_action("ai.chat", "ocr", _capture(), pet_slot=1)
        assert other.wait(5)
        assert tokens[0].is_set()
        release.set()
        assert _wait(app, lambda: not window.is_waiting())
        assert [m["content"] for m in window.messages()] == ["current"]
        assert not controller.history("ai.chat")
    finally:
        release.set()


def test_unsubscribed_action_cannot_run_pending_or_publish(app, controller):
    entered, release = threading.Event(), threading.Event()
    calls, tokens = [], []

    def recognize(action, text, png, slot, *, cancel):
        calls.append(text)
        tokens.append(cancel)
        entered.set()
        release.wait(15)
        return "retired"

    remove = controller.on_action("ocr", recognize)
    try:
        controller.open_action("ai.chat", "ocr", _capture(), text="active")
        assert entered.wait(5)
        controller.open_action("ai.chat", "ocr", _capture(), text="pending")
        remove()
        controller.on_action("ocr", recognize)
        release.set()
        assert _wait(app, lambda: not controller._running)
        assert calls == ["active"]
        assert tokens[0].is_set()
        window = controller.window_for("ai.chat")
        assert not window.is_waiting()
        assert not any(m["content"] == "retired" for m in window.messages())
    finally:
        release.set()


def test_unsubscribed_ask_discards_running_result(app, controller):
    entered, release = threading.Event(), threading.Event()
    tokens = []

    def ask(*args, cancel):
        tokens.append(cancel)
        entered.set()
        release.wait(15)
        return "retired"

    remove = controller.on_ask("ai.chat", ask)
    controller.open("ai.chat", _capture())
    window = controller.window_for("ai.chat")
    try:
        window.input.setText("question")
        assert window.send_current()
        assert entered.wait(5)
        remove()
        release.set()
        assert _wait(app, lambda: not controller._running)
        assert tokens[0].is_set()
        assert not window.is_waiting()
        assert not controller.history("ai.chat")
    finally:
        release.set()
