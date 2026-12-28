# -*- coding: utf-8 -*-
"""DELIVERY FINAL2 lane 阻断项顺序回归（真实 Qt 面板 + 真实 HarnessLane）。

覆盖最终二轮复核中 lane/面板交付面仍开放的项：

* N-P1-01 / DS P1-1：busy 前建立可取消派发票据；准备/写出/ACK 各阶段停止与确认关闭，
  未写不提交，已写待 ACK 走真实取消，迟到回执不碰已关闭/销毁面板；
* N-P1-02：历史打开使用导航票据，等待期间真实编辑/附件/新活回合阻止切走且不丢稿，
  拒绝与异常同样验票；
* N-P1-03：终态 session.list 独立异步 + 票据发布，不嵌套重入；旧终态列表迟到不写新会话
  （零帧与已发送两种顺序）；
* N-P1-04：历史通知先身份过滤，clear 边界与事实刷新分别保留，不被 pager 最后一条覆盖；
* N-P1-07：headless 未加载 Qt 的 off_gui 路径不 import PySide6；await_completion 提前退出
  不把未完成当 None；
* DS P3-1：rewind.read 后核关闭/上下文，失效不碰旧气泡或新会话。

不连真实 provider、不启动真实 pet-harness 子进程、不跑全量 pytest / Cargo / commit。
所有闸门是 threading.Event + 真实 Qt 事件循环；测试等旧 worker 真正退场。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from pet import prepare_wait  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import off_gui  # noqa: E402
from pet.assistant.harness_sessions import TranscriptPage  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_harness_attachments import _DoneView  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN_BRANCH = session_mod.BRANCH_DEFAULT


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    message_recall.reset_memory()
    message_recall.reset_in_flight()
    yield
    message_recall.reset_memory()
    message_recall.reset_in_flight()


def _release(panel) -> None:
    if panel is not None and isValid(panel):
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


def _drain_qt() -> None:
    if app is None:
        return
    for _ in range(3):
        app.processEvents()
    for receiver in list(app.topLevelWidgets()) + list(app.children()):
        QCoreApplication.sendPostedEvents(receiver, QEvent.Type.DeferredDelete)
    app.processEvents()


def _when_event(source, event: threading.Event, action, *, parent=None, timeout_ms=8000):
    """在真实 Qt 事件循环里等一个 Event，命中后在 GUI 线程执行 action。"""
    state = {"done": False, "error": None, "started": time.monotonic()}

    def poll() -> None:
        if state["done"]:
            return
        if state["error"] is not None:
            state["done"] = True
            timer.stop()
            raise state["error"]
        if event.is_set():
            state["done"] = True
            timer.stop()
            try:
                action()
            except BaseException as exc:  # noqa: BLE001 - 交回外层断言
                state["error"] = exc
            return
        if (time.monotonic() - state["started"]) * 1000 > timeout_ms:
            state["done"] = True
            timer.stop()
            state["error"] = TimeoutError("Qt barrier event was not set")

    timer = QTimer(parent)
    timer.setInterval(5)
    timer.timeout.connect(poll)
    timer.start()
    return state, timer


def _pump_until(condition, budget=5.0) -> bool:
    return wait_for_qt(condition, budget=budget)


# ------------------------------------------------------------------ fakes
class _FakeClient:
    instance_id = "instance:final2-lane"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self) -> None:
        self.failure = None
        self.sessions: set[str] = set()
        self.subscribe_calls: list = []
        self.call_calls: list = []

    def subscribe(self, callback):
        self.subscribe_calls.append(callback)
        return lambda: None

    def call(self, method, params, **_kwargs):
        self.call_calls.append((method, dict(params or {})))
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": [],
                    "authority": {"available": True}}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    def list_all_sessions(self, **_kwargs):
        return [SimpleNamespace(session_id=sid, updated_at="", event_count=1,
                                terminal_state="completed")
                for sid in sorted(self.sessions)]

    def projection(self, identity):
        return SimpleNamespace(events=(), history_revision=(0, -1))

    def background_list(self, identity):
        from pet.harness_client.client import BackgroundList

        return BackgroundList.from_wire({
            "kind": "backgroundList", "ownerSessionId": identity.session_id,
            "processes": [], "runningCount": 0, "quiescent": True,
        })


class _Turn:
    def __init__(self, assistant, text, kwargs):
        self.assistant = assistant
        self.client = assistant._client
        self.identity = assistant.identity(kwargs["session_id"])
        self.turn_id = str(kwargs.get("turn_id") or "product-turn")
        self.harness_turn_id = "turn:" + self.turn_id
        self.submission = None
        self.submit_entered = threading.Event()
        self.submit_release = threading.Event()
        self.submit_release.set()
        self.submit_calls = 0
        self.submit_error = None
        self.cancel_calls = 0
        self.cancel_entered = threading.Event()
        self.cancel_release = threading.Event()
        self.cancel_release.set()
        self.cancel_result = SimpleNamespace(cancel_requested=True, quiescent=False)
        self.cancel_error = None
        self.closed = False
        self.started = False
        self.started_flag = threading.Event()

    def pending_approvals(self):
        return ()

    def submit(self):
        self.submit_calls += 1
        self.submit_entered.set()
        assert self.submit_release.wait(10), "submit gate was not released"
        if self.submit_error is not None:
            raise self.submit_error
        self.assistant._client.sessions.add(self.identity.session_id)
        return SimpleNamespace(receipt=None)

    def cancel(self, *_args, **_kwargs):
        self.cancel_calls += 1
        self.cancel_entered.set()
        assert self.cancel_release.wait(10), "cancel gate was not released"
        if self.cancel_error is not None:
            raise self.cancel_error
        return self.cancel_result

    def close(self):
        self.closed = True

    def start(self):
        self.started = True
        self.started_flag.set()


class _Assistant:
    """进程内 assistant 替身：submit_turn / turn.submit / cancel 都能单独卡住。"""

    def __init__(self, workspace):
        self.workspace = str(workspace)
        self._client = _FakeClient()
        self.turns: list = []
        self.prepare_entered = threading.Event()
        self.prepare_release = threading.Event()
        self.gate_prepare = False
        self.submit_error_prepare = None
        self.close_calls = 0
        self.closed_while_prepare = False
        self.threads: list = []

    def client(self):
        return self._client

    def identity(self, session_id):
        return SessionIdentity(PROFILE, BACKEND, session_mod.session_token(session_id),
                               MAIN_BRANCH)

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        self.threads.append(threading.current_thread().ident)
        if self.gate_prepare:
            self.prepare_entered.set()
            assert self.prepare_release.wait(10), "prepare gate was not released"
            if self.submit_error_prepare is not None:
                raise self.submit_error_prepare
        turn = _Turn(self, text, kwargs)
        self.turns.append(turn)
        return turn

    def close(self):
        self.close_calls += 1
        if self.gate_prepare and not self.prepare_release.is_set():
            self.closed_while_prepare = True


def _install(lane, assistant):
    lane._assistant = assistant
    lane.session_metas = lambda: []
    return assistant


def _terminal_view(lane, *, session_id=None, branch=MAIN_BRANCH, turn_id="turn:old",
                   summary="A 失败结论", failed=True):
    view = _DoneView(session_id=session_id or lane.harness_session_id(),
                     branch_id=branch, turn_id=turn_id)
    if failed:
        view.terminal_state = "failed"
        view.outcome = "failed"
        view.summary = summary
        view.reason_codes = ("provider_error",)
        view.job_view = lambda: {"status": "failed", "summary": summary, "error": summary}
        can_retry = [True]

        def offer():
            return SimpleNamespace(show=True, can_retry=can_retry[0],
                                   can_continue=False, title="上一轮没有做成",
                                   detail=summary)

        view.recovery_offer = offer
    return view


def _notice_params(client, identity, mode, *, through=7, session_id=None):
    scope = identity.to_wire(instance_id=client.instance_id,
                             instance_epoch=client.instance_epoch)
    if session_id is not None:
        scope = dict(scope, sessionId=session_id)
    return {"kind": "history_invalidated", "mode": mode, "version": 1,
            "throughSequence": through, "identity": scope}


# ================================================================== N-P1-07
def test_off_gui_headless_run_never_imports_pyside6(tmp_path):
    marker = tmp_path / "qt-imported.txt"
    blocker = tmp_path / "block"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text(
        "import os, sys\n"
        "marker = os.environ.get('NOPT_QT_MARKER')\n"
        "class Blocker:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'PySide6' or fullname.startswith('PySide6.'):\n"
        "            if marker:\n"
        "                with open(marker, 'a', encoding='utf-8') as fh:\n"
        "                    fh.write(fullname + '\\n')\n"
        "            raise ImportError('PySide6 blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n",
        encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(blocker), str(Path(__file__).resolve().parents[1])])
    env["NOPT_QT_MARKER"] = str(marker)
    env["PYTHONIOENCODING"] = "utf-8"
    for key in ("QT_QPA_PLATFORM", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, "-c",
         "from pet.assistant import off_gui\n"
         "assert off_gui.run(lambda: 'ok') == 'ok'\n"],
        cwd=str(Path(__file__).resolve().parents[1]), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert not marker.exists() or marker.read_text(encoding="utf-8") == "", (
        "headless off_gui 路径 import 了 PySide6：" + (
            marker.read_text(encoding="utf-8") if marker.exists() else ""))


def test_off_gui_early_await_exit_does_not_return_none_for_unfinished_work(monkeypatch):
    original = prepare_wait.await_completion
    armed = {"early": True}

    def early_exit(job, **kwargs):
        if armed["early"]:
            armed["early"] = False

            def quit_loop():
                loop = job.get("loop")
                if loop is not None:
                    loop.quit()

            QTimer.singleShot(0, quit_loop)
        return original(job, **kwargs)

    monkeypatch.setattr(prepare_wait, "await_completion", early_exit)
    release = threading.Event()
    timer = threading.Timer(0.15, release.set)
    timer.start()

    def work():
        assert release.wait(5), "worker gate was not released"
        return "late-result"

    try:
        assert off_gui.run(work, name="early-exit-test") == "late-result"
    finally:
        release.set()
        timer.cancel()


def _on_gui() -> bool:
    from PySide6.QtCore import QThread

    return QThread.currentThread() == app.thread()
