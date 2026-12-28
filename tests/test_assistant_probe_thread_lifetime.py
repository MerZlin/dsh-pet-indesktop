"""设置窗的探测线程不许以窗口为 Qt 父对象。

**为什么这批用例存在**：`_ProbeThread` 的第三个参数曾经传 `self`（设置窗），于是窗口
被 `deleteLater()` 拆掉时 `~QObject` 顺手删掉一个**仍在跑**的 `QThread`——Qt 6.11 的
`QThread::~QThread` 见到线程仍在跑就 `qFatal`，整个进程 abort（Windows 退出码
0xC0000409），既没有 Python 异常也没有 traceback，pytest 连一行摘要都来不及打。产品
里关窗路径只做「取消探测并放行关窗」（不阻塞用户关窗），而直接 `deleteLater` / 父对象析构 /
应用退出都不走 `closeEvent`，所以线程的存活权必须从窗口手里拿走，交给模块级登记表
`_LIVE_PROBES`。

**因此 `test_deleting_the_window_mid_probe_keeps_the_process_alive` 做不到「先红后绿」**：
修复前它红的方式不是断言失败，而是 `qFatal` 打死整个 pytest 进程（0xC0000409），后面
的用例一起消失。这里只能保证它修复后稳定绿：线程没有 Qt 父对象 → 窗口析构碰不到它，
收口由 `shutdown_live_probes()` 负责。
"""
from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import ai_settings as aism  # noqa: E402
from pet.assistant.ai_settings import (  # noqa: E402
    _LIVE_PROBES,
    _ProbeThread,
    shutdown_live_probes,
)
from tests.test_ai_settings_panel import build  # noqa: E402

app = QApplication.instance() or QApplication([])


def _dump_thread_stacks(tag):
    import sys
    import traceback

    lines = [f"=== PROBE TIMEOUT STACKS ({tag}) ==="]
    for tid, frame in sys._current_frames().items():
        lines.append(f"--- python thread {tid} ---")
        lines.extend(row.rstrip() for row in traceback.format_stack(frame))
    print("\n".join(lines), file=sys.__stderr__, flush=True)


@pytest.fixture(autouse=True)
def _drain_probes_after_each_test():
    """每条用例收尾都不许留活线程：留下的会在下一个测试的窗口析构里引爆。"""
    yield
    pending = shutdown_live_probes(5000)
    if pending != 0:
        _dump_thread_stacks("teardown drain")
    assert pending == 0


def pump_until(predicate, timeout=5):
    """只推进本进程的事件队列，直到条件成立（不 sleep 猜时间）。"""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.001)
    assert predicate(), "Qt 事件没送到"


def test_probe_thread_has_no_qt_parent():
    """父对象必须是 `None`：窗口一旦拥有线程，窗口怎么死就决定线程的死法。"""
    bare = _ProbeThread(lambda target: None, {})
    assert bare.parent() is None

    window, _connection = build(app, probe=lambda target: "探测结果")
    try:
        window._on_test_connection()
        assert window._probe_thread is not None
        assert window._probe_thread.parent() is None, "探测线程又被挂到窗口上了"
    finally:
        window._shutdown_live_for_tests()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_deleting_the_window_mid_probe_keeps_the_process_alive():
    """窗口在探测途中被销毁：进程活着，线程由登记表收干净。

    修复前这条用例的结局是进程 abort（0xC0000409），见模块 docstring。
    """
    started = threading.Event()
    release = threading.Event()

    def never_returns(target):
        started.set()
        release.wait(8)
        return "探测结果（窗口早就不在了）"

    window, _connection = build(app, probe=never_returns)
    window.show()
    pump_until(started.is_set)
    thread = window._probe_thread
    assert thread is not None and thread.isRunning(), "线程还没跑起来，这条用例就没测到点子上"

    # 关键一步：绕开 closeEvent 直接销毁窗口（测试收口 / 窗口析构 / 应用退出都是这条路）。
    window.deleteLater()
    QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)

    # 走到这里就说明进程还活着：父对象是窗口的话，上面那行已经 qFatal 了。
    assert thread.isRunning() or thread.isFinished()
    release.set()
    assert shutdown_live_probes(5000) == 0
    assert thread not in _LIVE_PROBES


def test_shutdown_live_probes_counts_what_it_could_not_join():
    """等不到的线程如实报数，不假装收干净（返回值是真凭据）。"""
    started = threading.Event()
    release = threading.Event()

    def held(target):
        started.set()
        release.wait(8)
        return "结束"

    thread = _ProbeThread(held, {})
    thread.start()
    try:
        assert started.wait(5)
        assert shutdown_live_probes(50) == 1
        assert thread in _LIVE_PROBES
    finally:
        release.set()
        assert shutdown_live_probes(5000) == 0


def test_shutdown_live_probes_is_idempotent_for_a_finished_thread():
    """已经自然结束的线程：摘两次都返回 0，不抛也不重复删。"""
    done = threading.Event()

    def quick(target):
        done.set()
        return "结束"

    thread = _ProbeThread(quick, {})
    thread.start()
    assert done.wait(5)
    assert thread.wait(5000)
    assert shutdown_live_probes(5000) == 0
    assert thread not in _LIVE_PROBES
    assert shutdown_live_probes(5000) == 0
def test_stale_finished_of_previous_probe_does_not_touch_new_probe_thread(monkeypatch):
    """旧线程 A 的迟到 finished 槽不得操作已经接班的新线程 B（ABA / 线程归属）。"""
    import queue
    import time as _time

    import shiboken6
    from pet.assistant.ai_settings_client import ProbeResult

    gates = queue.Queue()
    started_a, release_a = threading.Event(), threading.Event()
    started_b, release_b = threading.Event(), threading.Event()
    gates.put((started_a, release_a))
    gates.put((started_b, release_b))

    def probe(target):
        st, rel = gates.get(timeout=5)
        st.set()
        rel.wait(8.0)
        return ProbeResult(ok=False, kind="cancelled", message="done")

    window, _conn = build(app, probe=probe)
    window.show()
    try:
        window._on_test_connection()
        assert started_a.wait(3)
        thread_a = window._probe_thread
        threading.Timer(0.1, release_a.set).start()
        window._shutdown_live_for_tests()
        assert window._probe_thread is None

        window._on_test_connection()
        assert started_b.wait(3)
        thread_b = window._probe_thread
        assert thread_b is not None and thread_b is not thread_a

        # 防旧实现错在 B 上阻塞 wait() 导致测试卡死：1.5s 后兜底放行 B
        threading.Timer(1.5, release_b.set).start()
        app.processEvents()
        _time.sleep(0.05)
        app.processEvents()

        assert window._probe_thread is thread_b, "旧线程的 finished 清掉了新线程 B 的窗口引用"
        assert shiboken6.isValid(thread_b), "旧线程的 finished 把仍在跑的新线程 B 的 C++ 对象 deleteLater 掉了"
        assert thread_b.isRunning(), "旧线程的 finished 把新线程 B 提前 wait 完并拆掉了"
        assert window._probe_binding is not None, "旧线程的 finished 清掉了新线程 B 的绑定"
    finally:
        release_a.set()
        release_b.set()
        assert shutdown_live_probes(5000) == 0
        if window._probe_thread is not None:
            window._shutdown_live_for_tests()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_retire_drops_live_registry_only_after_os_thread_exited(monkeypatch):
    """`_retire` 零时序反例：monkeypatch `wait` 先 False 后 True，未退出前不摘表不删除。"""
    from pet.assistant import ai_settings as aism

    t = aism._ProbeThread(lambda target: None, {}, None, token=501)
    aism._LIVE_PROBES.add(t)
    waits = []
    deletes = []
    results = [False, True]

    def fake_wait(*args):
        waits.append(args)
        return results.pop(0) if results else True

    monkeypatch.setattr(t, "wait", fake_wait)
    monkeypatch.setattr(t, "deleteLater", lambda: deletes.append(1))
    try:
        t._retire()
        assert waits, "_retire 未先调用 wait 确认 OS 线程退出"
        assert t in aism._LIVE_PROBES, "_retire 在 wait False 时摘了 _LIVE_PROBES 强引用"
        assert deletes == [], "_retire 在 wait False 时调用了 deleteLater"

        t._retire()
        assert t not in aism._LIVE_PROBES, "wait True 后 _retire 未摘登记表"
        assert deletes == [1], "wait True 后 _retire 未安排 GUI 线程删除"
    finally:
        aism._LIVE_PROBES.discard(t)


def test_stale_result_does_not_clobber_running_probe_busy_status():
    """已被取代的旧探测结果在新探测仍在跑时，不得覆盖新探测的 pending 状态与按钮禁用态。"""
    from pet.assistant.ai_settings_client import ProbeResult

    started = threading.Event()
    release = threading.Event()

    def probe(target):
        started.set()
        release.wait(8.0)
        return ProbeResult(ok=False, kind="cancelled", message="done")

    window, _conn = build(app, probe=probe)
    try:
        window._on_test_connection()
        assert started.wait(3)
        thread_b = window._probe_thread
        busy_text = window.status.text()
        binding_before = dict(window._probe_binding or {})
        assert binding_before, "新探测应有绑定记录"
        stale_token = int(binding_before.get("token") or 0) - 1

        window._probe_result(ProbeResult(ok=True, kind="list_only", message="late"), token=stale_token)
        app.processEvents()

        assert window._probe_thread is thread_b
        assert window.status.text() == busy_text, "过期结果被忽略时也不应覆盖当前运行中探测的 busy 文案"
        assert not window.test_button.isEnabled(), "过期结果不得把运行中探测的测试按钮提前解禁"
    finally:
        release.set()
        pump_until(lambda: window._probe_thread is None, timeout=5)
        shutdown_live_probes(5000)
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
def test_probe_worker_creates_no_qnetwork_manager_on_worker(monkeypatch):
    """worker 线程不得再创建 `QNetworkAccessManager` 等 Qt 对象；真实 HTTP 仍须成功取回模型。"""
    import http.server
    import json
    import socketserver
    import threading as _threading

    from pet.assistant import ai_settings as aism
    from pet.assistant.ai_settings_entry import connection_probe

    real_qnam = getattr(aism, "QNetworkAccessManager", None)
    qnam_idents = []

    def spy_qnam(*args, **kwargs):
        qnam_idents.append(_threading.get_ident())
        return real_qnam(*args, **kwargs)

    monkeypatch.setattr(aism, "QNetworkAccessManager", spy_qnam, raising=False)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = json.dumps({"data": [{"id": "pure-http-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = _threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{srv.server_port}/v1"

    window, _conn = build(app, probe=connection_probe)
    window.show()
    try:
        window.base_url_edit.setText(base_url)
        window._on_fetch_models()
        pump_until(lambda: window._probe_thread is None, timeout=8)
        assert "pure-http-model" in window.model_list.models(), window.model_list.models()
        assert qnam_idents == [], f"worker 线程仍创建了 QNetworkAccessManager（共 {len(qnam_idents)} 次）"
    finally:
        shutdown_live_probes(5000)
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
        srv.shutdown()
        srv.server_close()
        th.join(3)
def test_probe_finished_never_drops_refs_or_deletes_when_wait_fails(monkeypatch):
    """I1：`_probe_finished` 在 `wait` 返回 False 时不得摘登记表、不得 deleteLater、不得清窗口引用。"""
    from pet.assistant import ai_settings as aism

    window, _conn = build(app, probe=lambda target: None)
    t = aism._ProbeThread(lambda target: None, {}, None, token=77)
    aism._LIVE_PROBES.add(t)
    window._probe_thread = t
    window._probe_binding = {"token": 77}
    waits = [False, True]
    deletes = []
    monkeypatch.setattr(t, "wait", lambda *a: waits.pop(0) if waits else True)
    monkeypatch.setattr(t, "deleteLater", lambda: deletes.append(1))
    try:
        window._probe_finished(t)
        assert t in aism._LIVE_PROBES, "_probe_finished 在 wait False 时摘了 _LIVE_PROBES 强引用"
        assert deletes == [], "_probe_finished 在 wait False 时调用了 deleteLater"
        assert window._probe_thread is t

        window._probe_finished(t)
        assert t not in aism._LIVE_PROBES, "wait 成功后仍留在登记表"
        assert deletes == [1], "wait 成功后未安排删除"
        assert window._probe_thread is None
    finally:
        aism._LIVE_PROBES.discard(t)
        window._probe_thread = None
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_probe_finished_and_retire_poll_without_blocking_gui(monkeypatch):
    """finished 早于 OS 线程完全退出时，GUI 槽用 wait(0) 非阻塞轮询直至退出再清理。"""
    window, _conn = build(app, probe=lambda target: None)
    t = aism._ProbeThread(lambda target: None, {}, None, token=88)
    t2 = None
    aism._LIVE_PROBES.add(t)
    window._probe_thread = t
    t0 = time.monotonic()

    def fake_wait(ms):
        assert ms == 0, f"GUI 槽不得阻塞等待，收到 wait({ms})"
        return time.monotonic() - t0 >= 0.35

    monkeypatch.setattr(t, "wait", fake_wait)
    monkeypatch.setattr(t, "deleteLater", lambda: None)
    try:
        start = time.monotonic()
        window._probe_finished(t)
        first_ms = (time.monotonic() - start) * 1000
        assert first_ms < 100, f"首次 _probe_finished 阻塞了 {first_ms:.1f}ms"
        assert window._probe_thread is t and t in aism._LIVE_PROBES

        pump_until(lambda: window._probe_thread is None, timeout=3)
        assert t not in aism._LIVE_PROBES

        t2 = aism._ProbeThread(lambda target: None, {}, None, token=89)
        aism._LIVE_PROBES.add(t2)
        t2_t0 = time.monotonic()
        monkeypatch.setattr(t2, "wait", lambda ms: ms == 0 and (time.monotonic() - t2_t0 >= 0.2))
        monkeypatch.setattr(t2, "deleteLater", lambda: None)
        s2 = time.monotonic()
        t2._retire()
        assert (time.monotonic() - s2) * 1000 < 100 and t2 in aism._LIVE_PROBES
        pump_until(lambda: t2 not in aism._LIVE_PROBES, timeout=3)
    finally:
        aism._LIVE_PROBES.discard(t)
        if t2 is not None:
            aism._LIVE_PROBES.discard(t2)
        window._probe_thread = None
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_probe_shared_total_budget_and_remaining_per_open_url(monkeypatch):
    """C2：整次探测共享一个总 deadline；多次 open_url 的剩余预算递减，总预算用尽后不再发请求。"""
    import http.server
    import json as _json
    import socketserver
    import urllib.request
    from types import SimpleNamespace

    from pet.assistant import ai_settings as aism

    monkeypatch.setattr(aism, "_PROBE_TOTAL_BUDGET_S", 5.0, raising=False)
    fake_now = [1000.0]
    real_time = aism.time

    class _FakeTime:
        @staticmethod
        def monotonic():
            return fake_now[0]

        def __getattr__(self, name):
            return getattr(real_time, name)

    monkeypatch.setattr(aism, "time", _FakeTime())

    seen_timeouts = []
    real_open = urllib.request.OpenerDirector.open

    def spy_open(self, fullurl, data=None, timeout=None):
        if timeout is not None:
            seen_timeouts.append(round(float(timeout), 4))
        return real_open(self, fullurl, data=data, timeout=timeout)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", spy_open)

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            body = _json.dumps({"data": [{"id": "m-1"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    url = f"http://127.0.0.1:{srv.server_port}/models"

    got = []
    done_ev = threading.Event()
    t = aism._ProbeThread(None, {}, None, token=41)

    def probe(target):
        req1 = urllib.request.Request(url, method="GET")
        r1 = target["_probe_opener"](req1, timeout=5.0)
        r1.read()
        r1.close()
        fake_now[0] += 3.0
        req2 = urllib.request.Request(url, method="GET")
        r2 = target["_probe_opener"](req2, timeout=5.0)
        r2.read()
        r2.close()
        fake_now[0] += 2.2  # 总耗时 5.2s > 共享 5.0s 总预算
        err = ""
        try:
            r3 = target["_probe_opener"](req2, timeout=5.0)
            r3.read()
            r3.close()
        except Exception as exc:
            err = type(exc).__name__
        return SimpleNamespace(kind="done", ok=True, message="", models=(), facts=(), third_err=err)

    t._probe = probe
    t.result_ready.connect(lambda r, tok: got.append(r), Qt.ConnectionType.DirectConnection)
    t.finished.connect(done_ev.set, Qt.ConnectionType.DirectConnection)
    try:
        t.start()
        assert done_ev.wait(4.0), "探测线程未在预期时间退出"
        pump_until(lambda: t not in _LIVE_PROBES, timeout=2.0)
        assert got and got[0].third_err == "TimeoutError", f"总预算用尽后第三次未抛 TimeoutError：{got!r}"
        assert len(hits) == 2, f"总预算用尽后仍向服务端发了请求：{hits}"
        assert len(seen_timeouts) == 2, f"预算用尽后仍调用了 opener.open：{seen_timeouts}"
        assert abs(seen_timeouts[0] - 5.0) < 1e-6, seen_timeouts
        assert abs(seen_timeouts[1] - 2.0) < 0.05, f"第二次应只剩约 2s 剩余预算：{seen_timeouts}"
    finally:
        aism.shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)


def test_probe_connect_stage_registered_and_cancellable_before_connect_completes(monkeypatch):
    """C2：阻塞发生在 `sock.connect` 内部时，socket 已注册，取消能立即中断连接阶段并退出线程。"""
    import socket as _socket
    from pet.assistant.ai_settings_entry import connection_probe

    created_sockets = []
    entered = threading.Event()
    release = threading.Event()
    real_socket_cls = _socket.socket

    class BlockingSocket(real_socket_cls):
        def connect(self, sa):
            entered.set()
            deadline = time.monotonic() + 4.0
            while not release.wait(0.02):
                if self.fileno() < 0 or time.monotonic() > deadline:
                    raise OSError("socket closed during connect")
            if self.fileno() < 0:
                raise OSError("socket closed during connect")
            return super().connect(sa)

    def socket_factory(*args, **kwargs):
        s = BlockingSocket(*args, **kwargs)
        created_sockets.append(s)
        return s

    monkeypatch.setattr(_socket, "socket", socket_factory)

    target = {
        "protocol": "openai_chat", "baseUrl": "http://127.0.0.1:9/v1",
        "modelId": "", "apiKey": "", "inferenceProbe": False,
    }
    got = []
    done_ev = threading.Event()
    t = _ProbeThread(connection_probe, target, None, token=42)
    t.result_ready.connect(lambda r, tok: got.append(r), Qt.ConnectionType.DirectConnection)
    t.finished.connect(done_ev.set, Qt.ConnectionType.DirectConnection)
    try:
        t.start()
        assert entered.wait(6.0), "线程未进入 socket.connect"
        t.cancelled.set()
        assert done_ev.wait(2.0), "connect 阶段置 cancelled 后 2s 内线程仍未退出"
        assert got == [], "cancelled 后仍发出了 result_ready"
    finally:
        release.set()
        if not done_ev.is_set():
            done_ev.wait(3.0)
        aism.shutdown_live_probes(5000)
        pump_until(lambda: not _LIVE_PROBES, timeout=3.0)


def test_probe_read_stage_cancel_stops_thread_and_watcher_without_result():
    """阻塞 read body 中取消：线程及时退出、看门狗线程退出、不发 result_ready。"""
    import http.server
    import json as _json
    import socketserver
    from pet.assistant.ai_settings_entry import connection_probe

    headers_sent = threading.Event()
    release = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "500000")
            self.end_headers()
            self.wfile.write(b'{"dat')
            self.wfile.flush()
            headers_sent.set()
            release.wait(5.0)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    target = {
        "protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{srv.server_port}/v1",
        "modelId": "", "apiKey": "", "inferenceProbe": False,
    }
    got = []
    done_ev = threading.Event()
    t = _ProbeThread(connection_probe, target, None, token=43)
    t.result_ready.connect(lambda r, tok: got.append(r), Qt.ConnectionType.DirectConnection)
    t.finished.connect(done_ev.set, Qt.ConnectionType.DirectConnection)
    try:
        t.start()
        assert headers_sent.wait(6.0), "服务端未发出响应头"
        t.cancelled.set()
        if not done_ev.wait(2.0):
            _dump_thread_stacks("read-stage cancel")
        assert done_ev.is_set(), "read 阶段取消后线程未在 2s 内退出"
        assert got == [], "cancelled 探测仍投递了结果"
        pump_until(
            lambda: not any(x.name == "assistant-probe-watch" and x.is_alive()
                            for x in threading.enumerate()),
            timeout=1.5,
        )
    finally:
        release.set()
        t.cancelled.set()
        done_ev.wait(3.0)
        shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)


def _run_bare_probe_thread(target_dict):
    from pet.assistant.ai_settings_entry import connection_probe

    t = _ProbeThread(connection_probe, target_dict, None, token=88)
    got = []
    done_ev = threading.Event()
    t.result_ready.connect(lambda r, tok: got.append(r), Qt.ConnectionType.DirectConnection)
    t.finished.connect(done_ev.set, Qt.ConnectionType.DirectConnection)
    t.start()
    return t, got, done_ev


def test_near_deadline_rst_before_deadline_is_unreachable_not_timeout(monkeypatch):
    """I2：总 deadline 之前发生 RST/断开（即使紧贴 deadline 50ms 内）是网络错误而非 timeout。"""
    import http.server
    import socket as _socket
    import socketserver
    import struct as _struct
    from pet.assistant import ai_settings as aism

    monkeypatch.setattr(aism, "_PROBE_TOTAL_BUDGET_S", 5.0, raising=False)
    fake_now = [100.0]
    real_time = aism.time

    class _FakeTime:
        @staticmethod
        def monotonic():
            return fake_now[0]

        def __getattr__(self, name):
            return getattr(real_time, name)

    monkeypatch.setattr(aism, "time", _FakeTime())

    rst_sent = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            fake_now[0] = 104.98  # deadline 105.0 之前 20ms：旧实现的 50ms 猜测窗内
            self.connection.setsockopt(_socket.SOL_SOCKET, _socket.SO_LINGER, _struct.pack("ii", 1, 0))
            self.connection.close()
            rst_sent.set()

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    target = {
        "protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{srv.server_port}/v1",
        "modelId": "", "apiKey": "", "inferenceProbe": False,
    }
    t, got, done_ev = _run_bare_probe_thread(target)
    try:
        assert done_ev.wait(4.0), "线程未退出"
        assert rst_sent.wait(1.0)
        assert got and got[0].kind == "unreachable", f"deadline 前 RST 被误报为 {got[0].kind if got else None!r}（期望 unreachable）"
    finally:
        t.cancelled.set()
        done_ev.wait(2.0)
        shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)


def test_shared_total_budget_expiry_maps_to_timeout_via_explicit_flag(monkeypatch):
    """C2+I2：共享总预算到期由看门狗主动关 socket 并打明确超时标志，回执 kind 为 timeout。

    用受控时钟消除「宿主 CPU 满载时请求还没发出预算就用完」的调度竞态：服务端进入
    `do_GET` 并置 `arrived` 之后才推进时钟越过 deadline，看门狗据此真实关闭在途 socket。
    """
    import http.server
    import socketserver
    from pet.assistant import ai_settings as aism

    fake_now = [100.0]
    real_time = aism.time

    class _FakeTime:
        @staticmethod
        def monotonic():
            return fake_now[0]

        def __getattr__(self, name):
            return getattr(real_time, name)

    monkeypatch.setattr(aism, "time", _FakeTime())
    monkeypatch.setattr(aism, "_PROBE_TOTAL_BUDGET_S", 1.0, raising=False)
    release = threading.Event()
    arrived = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            arrived.set()
            # 越过共享 deadline 101.0（100.0+1.0），但低于修前单次请求 deadline 105.0（100.0+5.0）
            fake_now[0] = 101.3
            release.wait(8.0)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    target = {
        "protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{srv.server_port}/v1",
        "modelId": "", "apiKey": "", "inferenceProbe": False,
    }
    t, got, done_ev = _run_bare_probe_thread(target)
    try:
        assert arrived.wait(8.0), "服务端未进入 do_GET"
        assert done_ev.wait(3.0), "共享总预算 1.0s 到期后线程未在 3s 内退出"
        assert got and got[0].kind == "timeout", f"期望 timeout，实际 {got[0].kind if got else None}"
    finally:
        release.set()
        t.cancelled.set()
        done_ev.wait(3.0)
        shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)


def test_about_to_quit_exit_keeps_unjoined_qthread_pinned_by_nondaemon_keeper():
    """C2 退出路径：等不到的活 QThread 由非 daemon keeper 强引用钉住，模拟清模块全局也不被析构。"""
    import gc
    import weakref
    import shiboken6
    from pet.assistant import ai_settings as aism

    fn = getattr(aism, "_shutdown_for_app_exit", None)
    assert callable(fn), "缺少应用退出专用的活线程保留收口函数 _shutdown_for_app_exit"

    started = threading.Event()
    release = threading.Event()

    def stubborn(target):
        started.set()
        release.wait(10.0)  # 故意不响应 cancelled，模拟外部不可中断阻塞
        return "done"

    t = _ProbeThread(stubborn, {}, None, token=99)
    t.start()
    assert started.wait(6.0)
    wr = weakref.ref(t)
    keepers = []
    try:
        keepers = list(fn(50) or [])
        assert keepers, "仍有活线程退出等待超时时未创建 keeper 线程"
        assert all(not k.daemon for k in keepers), "keeper 线程必须是非 daemon 才能阻止解释器提前清理模块全局"
        assert any(k.is_alive() for k in keepers)

        # 模拟解释器清理模块全局登记表 + 丢弃测试自身引用 + GC：wrapper 与 C++ QThread 必须仍活着
        del t
        aism._LIVE_PROBES.clear()
        gc.collect()
        obj = wr()
        assert obj is not None and shiboken6.isValid(obj), "keeper 未保住仍运行的 QThread wrapper"
        assert obj.isRunning(), "假设失效：线程竟然在阻塞期间自行退出了"
        del obj

        release.set()
        for k in keepers:
            k.join(timeout=5.0)
            assert not k.is_alive(), "线程结束后 keeper 未退出"
    finally:
        release.set()
        for k in keepers:
            if k.is_alive():
                k.join(timeout=5.0)
        aism._LIVE_PROBES.clear()
        for _ in range(5):
            app.processEvents()


def test_http_success_and_http_error_close_all_connections_explicitly(monkeypatch):
    """M2：200 成功与 HTTP 401/302 失败两条路径都在收尾显式 close 所有创建的 HTTPConnection。"""
    import http.server
    import socketserver
    from pet.assistant import ai_settings as aism
    from pet.assistant.ai_settings_entry import connection_probe

    status_holder = {"code": 200}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            body = b'{"data": [{"id": "ok-m"}]}' if status_holder["code"] == 200 else b'{"error":"x"}'
            self.send_response(status_holder["code"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    instances = []

    class SpyConn(aism._TrackedHTTPConnection):
        def __init__(self, *args, **kwargs):
            self.close_calls = 0
            super().__init__(*args, **kwargs)
            instances.append(self)

        def close(self):
            self.close_calls += 1
            return super().close()

    monkeypatch.setattr(aism, "_TrackedHTTPConnection", SpyConn)

    def run_once(code):
        status_holder["code"] = code
        instances.clear()
        target = {
            "protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{srv.server_port}/v1",
            "modelId": "", "apiKey": "", "inferenceProbe": False,
        }
        t, got, done_ev = _run_bare_probe_thread(target)
        done_ev.wait(5.0)
        shutdown_live_probes(5000)
        return list(instances), list(got)

    try:
        conns_200, got_200 = run_once(200)
        assert got_200 and got_200[0].kind in ("list_only", "model_ok"), got_200
        assert conns_200 and all(c.close_calls >= 1 for c in conns_200), (
            f"200 路径存在未显式 close 的连接：{[c.close_calls for c in conns_200]}")

        conns_401, got_401 = run_once(401)
        assert got_401 and got_401[0].kind == "unauthorized", got_401
        assert conns_401 and all(c.close_calls >= 1 for c in conns_401), (
            f"HTTPError 路径存在未显式 close 的连接：{[c.close_calls for c in conns_401]}")
    finally:
        shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)

def test_close_window_mid_probe_cancels_and_closes_without_waiting():
    """C2-3：探测未结束时用户点 X 关窗必须立即放行并取消探测，不许 `event.ignore()` 卡住窗口。

    用一个不主动响应取消、只等 `release` 放行的 worker 证明：关窗本身不等网络/线程收尾，
    同时线程由 `_LIVE_PROBES` 与 `parent=None` 保护，窗口随后销毁也不会把它一起析构。
    """
    from types import SimpleNamespace

    started = threading.Event()
    release = threading.Event()

    def slow_probe(target):
        started.set()
        release.wait(8.0)
        return SimpleNamespace(kind="done", ok=True, message="late", models=(), facts=())

    window, _connection = build(app, probe=slow_probe)
    window.show()
    pump_until(started.is_set, timeout=5.0)
    thread = window._probe_thread
    assert thread is not None and thread.isRunning()
    try:
        closed = window.close()
        assert closed and not window.isVisible(), "探测未结束时 closeEvent 仍拦截用户关窗"
        assert thread.cancelled.is_set(), "关窗时未对在途探测置 cancelled"
        assert window._probe_closing is True, "关窗后迟到结果未进入忽略保护状态"

        # 用户关窗后窗口随即被 deleteLater 销毁：进程不 abort，活 QThread 由登记表持有。
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
        release.set()
        assert thread.wait(5000)
        pump_until(lambda: thread not in _LIVE_PROBES, timeout=3.0)
    finally:
        release.set()
        t_ok = shutdown_live_probes(5000)
        assert t_ok == 0


def test_probe_connect_stage_timeout_closes_registered_socket(monkeypatch):
    """C2 补充：connect 阶段阻塞超过共享总预算时，看门狗通过已提前登记的 socket 关连接并报 timeout。"""
    import socket as _socket
    from pet.assistant import ai_settings as aism
    from pet.assistant.ai_settings_entry import connection_probe

    monkeypatch.setattr(aism, "_PROBE_TOTAL_BUDGET_S", 0.3, raising=False)
    release = threading.Event()
    closed_during_connect = []
    real_socket_cls = _socket.socket

    class StuckConnectSocket(real_socket_cls):
        def connect(self, sa):
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not release.is_set():
                if self.fileno() < 0:
                    closed_during_connect.append(True)
                    raise OSError("socket closed by watchdog during connect")
                release.wait(0.02)
            if self.fileno() < 0 or release.is_set():
                raise OSError("socket closed during connect")
            return None

    monkeypatch.setattr(_socket, "socket", StuckConnectSocket)

    target = {
        "protocol": "openai_chat", "baseUrl": "http://127.0.0.1:9/v1",
        "modelId": "", "apiKey": "", "inferenceProbe": False,
    }
    t, got, done_ev = _run_bare_probe_thread(target)
    try:
        assert done_ev.wait(3.0), "connect 阶段超过共享总预算后线程未在 3s 内退出"
        assert got and got[0].kind == "timeout", f"connect 预算超时期望 timeout，实际 {got[0].kind if got else None}"
        assert closed_during_connect, "connect 阻塞 socket 未被看门狗在 connect 期间关闭"
    finally:
        release.set()
        t.cancelled.set()
        done_ev.wait(3.0)
        shutdown_live_probes(5000)
        pump_until(lambda: not _LIVE_PROBES, timeout=3.0)


def test_no_redirect_302_through_probe_thread_classifies_server_error():
    """审查第 5 节补项：走真实 `_ProbeThread` `open_url` 验证 302 不跟随且归类为 server_error。"""
    import http.server
    import socketserver

    paths = []
    followed = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            paths.append(self.path)
            if self.path.startswith("/ok"):
                followed.set()
                body = b'{"data": [{"id": "should-not-reach"}]}'
                self.send_response(200)
            else:
                body = b""
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/ok")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    target = {
        "protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{srv.server_port}/v1",
        "modelId": "", "apiKey": "", "inferenceProbe": False,
    }
    t, got, done_ev = _run_bare_probe_thread(target)
    try:
        assert done_ev.wait(5.0), "302 探测线程未在 5s 内退出"
        assert got and got[0].kind == "server_error", f"302 期望 server_error，实际 {got[0].kind if got else None}"
        assert "302" in got[0].message
        assert not followed.is_set() and len(paths) == 1, f"302 被跟随或额外请求：{paths}"
    finally:
        t.cancelled.set()
        done_ev.wait(3.0)
        shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)


def test_probe_backstop_preserves_per_stage_budget_and_idle_wait():
    """探测兜底必须覆盖原有三候选、列表与推理各 5 秒，不得为测试等待削成 4.5 秒总预算。"""
    import inspect
    from pet.assistant import ai_settings as aism

    assert aism._PROBE_TOTAL_BUDGET_S >= 30.0
    idle_default = inspect.signature(aism.AiSettingsWindow.wait_for_idle).parameters["timeout"].default
    assert idle_default > aism._PROBE_TOTAL_BUDGET_S


def test_second_protocol_candidate_runs_after_first_timeout_not_starved():
    """首个候选黑洞超时后，后续候选必须真实发请求，不能共享一个过短总预算而直接饿死。"""
    import http.server
    import socketserver

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            if len(hits) == 1:
                time.sleep(5.2)
                body = b"not found"
                self.send_response(404)
            else:
                body = b'{"data": [{"id": "slow-but-valid"}]}'
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    target = {
        "protocol": "openai_chat",
        "baseUrl": f"http://127.0.0.1:{srv.server_port}/v1",
        "protocolCandidates": ["openai_chat", "anthropic_messages"],
        "modelId": "",
        "apiKey": "",
        "inferenceProbe": False,
    }
    t, got, done_ev = _run_bare_probe_thread(target)
    try:
        if not done_ev.wait(10.0):
            _dump_thread_stacks("multi-candidate timeout")
        assert done_ev.is_set(), "多候选探测线程未在 10s 内退出"
        assert got and got[0].ok, f"第二候选未被正常尝试：{got!r}"
        assert got[0].models == ["slow-but-valid"], got[0]
        assert len(hits) == 2, f"第二候选没有真实请求，服务端只收到 {len(hits)} 次：{hits}"
    finally:
        t.cancelled.set()
        done_ev.wait(3.0)
        shutdown_live_probes(5000)
        srv.shutdown()
        srv.server_close()
        th.join(3)
