from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QThread, QTimer
from PySide6.QtWidgets import QApplication

from pet.assistant import probe_copy, settings_copy
from pet.assistant.ai_settings import AiSettingsWindow
from pet.assistant.ai_settings_client import AiSettingsClient, probe_connection
from pet.assistant.ai_settings_entry import connection_probe
from tests.test_assistant_ai_window_entry import add_model
from tests.test_assistant_first_connect import Connection


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@contextmanager
def endpoint(*, status=200, hold=False, answer=None):
    seen = []
    arrived = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.command, self.path, None))
            self.reply(200, {"data": [{"id": "exact-model"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.command, self.path, body))
            arrived.set()
            if hold:
                release.wait(8)
            self.reply(status, answer if answer is not None else (
                {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]}
                if status == 200 else {"error": {"message": "not permitted"}}))

        def reply(self, code, payload):
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    target = {"protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
              "modelId": "exact-model", "apiKey": "fake-loopback-key"}
    try:
        yield target, seen, arrived, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def _dump_probe_thread_stacks():
    import sys
    import traceback

    lines = ["=== PROBE CLOSE TIMEOUT STACKS ==="]
    for tid, frame in sys._current_frames().items():
        lines.append(f"--- python thread {tid} ---")
        lines.extend(row.rstrip() for row in traceback.format_stack(frame))
    print("\n".join(lines), file=sys.__stderr__, flush=True)


def pump_until(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        threading.Event().wait(0.001)
    if not predicate():
        _dump_probe_thread_stacks()
    assert predicate(), "Qt event delivery did not finish"


@pytest.mark.parametrize("status", [404, 403])
def test_list_reachable_but_selected_model_unavailable(status):
    with endpoint(status=status) as (target, seen, _, _):
        result = connection_probe(target)
        assert not result.ok and result.kind == "model_unavailable", result
        assert "列表通" in result.message and "模型不可用" in result.message
        assert [row[0] for row in seen] == ["GET", "POST"]
        assert seen[1][2]["model"] == "exact-model"


def test_selected_model_really_infers_once():
    with endpoint() as (target, seen, _, _):
        result = connection_probe(target)
        assert result.ok and result.kind == "model_ok", result
        assert "模型能推理" in result.message
        assert [row[:2] for row in seen] == [("GET", "/v1/models"), ("POST", "/v1/chat/completions")]
        assert seen[1][2] == {"model": "exact-model", "messages": [{"role": "user", "content": "ping"}],
                              "max_tokens": 1, "stream": False}


def test_inference_opt_out_only_checks_list_and_auth():
    with endpoint() as (target, seen, _, _):
        result = connection_probe(dict(target, inferenceProbe=False))
        assert result.ok and result.kind == "list_only", result
        assert "只验证了列表与鉴权" in result.message
        assert "未验证模型推理" in result.message
        assert [row[0] for row in seen] == ["GET"]


def make_window(app, target, calls):
    def probe(snapshot):
        calls.append(QThread.currentThread() == app.thread())
        return connection_probe(snapshot)

    window = AiSettingsWindow(AiSettingsClient(Connection()), probe=probe)
    assert window.wait_for_idle()
    window.base_url_edit.setText(target["baseUrl"])
    window.api_key_edit.setText(target["apiKey"])
    add_model(window, target["modelId"])
    assert window.wait_for_idle()
    window.show()
    return window


def test_probe_keeps_gui_events_alive_and_button_busy(app):
    calls = []
    with endpoint(hold=True) as (target, _, arrived, release):
        window = make_window(app, target, calls)
        ticks = []
        timer = QTimer(window)
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(True))
        timer.start()
        try:
            window.test_button.click()
            assert window.test_button.text() == "测试中…"
            assert not window.test_button.isEnabled()
            pump_until(app, lambda: arrived.is_set() and bool(ticks))
            assert calls == [False], "probe must execute away from the GUI thread"
            release.set()
            pump_until(app, lambda: window.test_button.isEnabled())
            # B4：状态行说的是 `probe_copy` 那一句（分类→人话的唯一出处），不再直接端
            # 探测层内部消息；判据不变——这句必须说"推理验过了"。
            assert window.status.text() == probe_copy.text_for("model_ok")
            assert "推理" in window.status.text()
            assert window.test_button.text() == settings_copy.MODEL_TEST_ACTION
        finally:
            release.set()
            window.close()
            window.deleteLater()
            app.processEvents()


def test_close_cancels_inflight_probe_and_joins_thread(app):
    """关窗立即取消并隐藏窗口；线程仍被 join 并从强登记表回收，取消结果不回写已关窗 UI。"""
    import shiboken6

    from pet.assistant import ai_settings as aism

    with endpoint(hold=True) as (target, seen, arrived, release):
        window = make_window(app, target, [])
        try:
            window.test_button.click()
            pump_until(app, arrived.is_set)
            thread = window._probe_thread
            assert thread is not None and thread.isRunning()
            from PySide6.QtTest import QSignalSpy

            finished = QSignalSpy(thread.finished)
            status_during = window.status.text()
            assert window.close(), "探测未结束时窗口 close() 被拦截"
            # 立即关窗断言在服务端正 hold 住 POST 时成立（不依赖服务端先放响应）
            assert not window.isVisible(), "关窗后窗口仍可见"
            assert thread.cancelled.is_set(), "关窗未取消在途探测"
            assert window._probe_binding is None, "关窗未立即清理探测绑定"
            # 后台安全退休：等 finished 与队列槽 _probe_finished 都落地（不赌 QSignalSpy 直连先后）
            pump_until(
                app,
                lambda: finished.count() == 1 and window._probe_thread is None,
                timeout=4,
            )
            assert finished.count() == 1
            assert window._probe_binding is None and not window._probe_closing
            pump_until(app, lambda: thread not in aism._LIVE_PROBES, timeout=2)
            if shiboken6.isValid(thread):
                assert thread.wait(0) and not thread.isRunning()
            # C++ QThread 在 GUI 线程经 deleteLater 完成销毁（或已销毁）
            pump_until(app, lambda: not shiboken6.isValid(thread), timeout=2)
            # 迟到/取消回执不得覆盖关窗前在途状态；线程在服务端未 release 时自行退出
            assert window.status.text() == status_during
            assert [row[0] for row in seen] == ["GET", "POST"]
            assert not release.is_set(), "线程退出不应依赖服务端 release（取消必须打断在途请求）"
        finally:
            window.close()
            window.deleteLater()
            # 定向派发**这一个**窗口自己排的删除任务：进程级冲刷会把别的测试遗留的
            # 排队删除一起引爆在当前用例上（`tests/conftest.py` 的销毁纪律已否决）。
            QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("protocol,path,budget,answer", [
    ("anthropic_messages", "/v1/messages", "max_tokens", {"type": "message", "stop_reason": "max_tokens"}),
    ("openai_responses", "/v1/responses", "max_output_tokens", {"status": "completed", "output": []}),
    ("gemini_generate_content", "/v1/models/exact-model:generateContent", "maxOutputTokens",
     {"candidates": [{"finishReason": "MAX_TOKENS"}]}),
])
def test_other_protocols_send_one_small_native_request(protocol, path, budget, answer):
    with endpoint(answer=answer) as (target, seen, _, _):
        result = connection_probe(dict(target, protocol=protocol))
        assert result.kind == "model_ok", result
        assert len(seen) == 2 and seen[1][1] == path
        body = seen[1][2]
        assert (body.get("generationConfig", body))[budget] == (16 if protocol == "openai_responses" else 1)


def test_inference_timeout_does_not_retry():
    with endpoint(hold=True) as (target, seen, _, _):
        result = probe_connection(target, timeout=0.1)
        assert not result.ok and result.kind == "model_timeout"
        assert [row[0] for row in seen] == ["GET", "POST"]


def test_malformed_inference_response_is_not_success():
    with endpoint(answer={"data": [{"id": "exact-model"}]}) as (target, seen, _, _):
        result = connection_probe(target)
        assert not result.ok and result.kind == "model_invalid_response"
        assert len(seen) == 2


def test_window_inference_switch_is_live(app):
    with endpoint() as (target, seen, _, _):
        window = make_window(app, target, [])
        try:
            assert window.inference_probe_check.isChecked()
            window.inference_probe_check.setChecked(False)
            window.test_button.click()
            pump_until(app, lambda: window.test_button.isEnabled())
            assert window.status.text() == probe_copy.text_for("list_only")
            # 关掉"顺便试一次提问"之后，那句必须说清这一次没真问过模型（措辞随文案走）
            assert "尚未测试对话" in window.status.text()
            assert [row[0] for row in seen] == ["GET"]
        finally:
            window.close()
            window.deleteLater()


def test_entry_close_waits_for_probe_before_deleting_window(app):
    """函数名保留兼容 nodeid 基线；契约已更新为「立即关窗销毁窗口 + 后台 join 安全退休线程」。

    反例判据：worker 被 `release` 扣住（不主动响应取消）时验证：
    1) close_window 立即取消探测、清绑定与 owner 引用、关窗并销毁窗口 C++ 对象（不等 worker）；
    2) 窗口销毁后仍在跑的 QThread 不被连带析构，仍由 `_LIVE_PROBES` 强引用钉住；
    3) `release` 放行产生迟到结果后，已销毁窗口不被触碰，线程完成 `wait` join、
       摘出 `_LIVE_PROBES` 并在 GUI 线程完成 C++ `QThread` 销毁。
    """
    import shiboken6
    from PySide6.QtTest import QSignalSpy
    from PySide6.QtWidgets import QWidget

    from pet.assistant import ai_settings as aism
    from pet.assistant import ai_settings_entry
    from pet.assistant.ai_settings_client import ProbeResult

    entered = threading.Event()
    release = threading.Event()

    def late_probe(snapshot):
        entered.set()
        release.wait(8.0)
        return ProbeResult(ok=True, kind="list_only", message="迟到结果不应落地", models=["late-model"])

    with endpoint(hold=True) as (target, _seen, _arrived, _ep_release):
        owner = QWidget()
        window = AiSettingsWindow(AiSettingsClient(Connection()), probe=late_probe)
        assert window.wait_for_idle()
        window.base_url_edit.setText(target["baseUrl"])
        window.api_key_edit.setText(target["apiKey"])
        add_model(window, target["modelId"])
        assert window.wait_for_idle()
        window.show()
        setattr(owner, ai_settings_entry.WINDOW_ATTR, window)
        window.test_button.click()
        pump_until(app, entered.is_set)
        thread = window._probe_thread
        assert thread is not None and thread.isRunning()
        finished = QSignalSpy(thread.finished)
        destroyed = QSignalSpy(window.destroyed)
        ai_settings_entry.close_window(owner)
        assert ai_settings_entry.window_of(owner) is None
        assert thread.cancelled.is_set()
        assert not window.isVisible()
        assert window._probe_binding is None
        pump_until(app, lambda: destroyed.count() == 1, timeout=2)
        assert not shiboken6.isValid(window), "close_window 后窗口 C++ 未及时销毁"
        assert finished.count() == 0, "测试前提：窗口销毁时 worker 仍应被 release 扣住未退出"
        assert thread in aism._LIVE_PROBES, "窗口先销毁后活 QThread 失去强引用保护"

        release.set()
        pump_until(app, lambda: finished.count() == 1, timeout=4)
        pump_until(app, lambda: thread not in aism._LIVE_PROBES, timeout=2)
        pump_until(app, lambda: not shiboken6.isValid(thread), timeout=2)
        assert ai_settings_entry.window_of(owner) is None
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(owner, QEvent.Type.DeferredDelete)


def test_cancelled_probe_sends_nothing():
    with endpoint() as (target, seen, _, _):
        result = probe_connection(target, cancelled=lambda: True)
        assert result.kind == "cancelled" and not result.ok
        assert seen == []


def test_empty_model_is_explicitly_list_only():
    with endpoint() as (target, seen, _, _):
        result = connection_probe(dict(target, modelId=""))
        assert result.kind == "list_only"
        assert "未验证模型推理" in result.message and "填写模型" in result.message
        assert len(seen) == 1
