# -*- coding: utf-8 -*-
"""Issue #469 独立审查核销：真实 AgentLinkManager + Qt 完成确认语义回归。"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication

from pet.agent_link import AgentLinkManager, OpenCodeMonitor
from pet.agent_link import opencode_stream as stream_mod
from pet.config import Config
from pet.agent_link.opencode_stream import (
    OpenCodeStreamBridge,
    OpenCodeStreamMapper,
    lookup_subagent,
)

_IDS = count(1)
SUCCESS_MARK = "已完成本轮任务"
ATTENTION_MARK = "已停止"


def _ev(etype: str, seq: int | None = None, sid: str = "s1", **fields):
    eid = fields.pop("_eid", None)
    data = {"sessionID": sid, **fields} if sid is not None else dict(fields)
    ev = {
        "id": eid or f"evt_mgr_{next(_IDS):06d}",
        "type": etype,
        "created": 1_700_000_000_000 + int(seq or 0),
        "data": data,
    }
    if seq is not None:
        ev["durable"] = {"aggregateID": sid, "seq": seq, "version": 1}
    return ev


def _make_manager(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    assert app is not None
    monkeypatch.setattr("pet.config.Config.resolve_api_key", lambda self, provider: "")

    class Win:
        cats = {"acts": ["写代码", "吃Token", "轻快记录"]}
        idles = ["待机呼吸"]
        _bubble_busy_until = 0.0

        def __init__(self):
            self.bubbles: list[str] = []
            self.switched: list[str] = []

        def isVisible(self):
            return True

        def show_bubble(self, text, duration_ms=3000):
            self.bubbles.append(text)

        def request_link_idle(self):
            self.switched.append("idle")

        def request_link_anim(self, name):
            self.switched.append(name)

        def mark_activity(self):
            pass

        def _pick(self, items):
            return items[0]

    win = Win()
    monkeypatch.setattr(AgentLinkManager, "_DONE_COOLDOWN_S", 0.0)
    mgr = AgentLinkManager(win, Config(base=tmp_path), min_interval=0.0, clock=time.monotonic)
    sounds: list[str] = []
    monkeypatch.setattr(mgr, "_emit_sound", lambda kind, *a, **k: sounds.append(kind))
    return mgr, win, sounds


def _close_manager(mgr, win):
    for mon in list(mgr.monitors.values()):
        try:
            mon._running = False
            mon.stop()
        except Exception:
            pass
    mgr.shutdown()
    QApplication.instance().processEvents()


def _emit_into_monitor(mon, state: str, tool: str, cause: str) -> None:
    emit_fn = getattr(stream_mod, "emit_opencode_stream_event", None)
    if emit_fn is not None:
        emit_fn(mon, state, tool, cause, mon._emit_gen)
    else:
        # 修复前 _emit_stream(state, tool, gen)：用于拿到行为级 RED
        mon._emit_stream(state, tool, mon._emit_gen)


def _feed(mapper: OpenCodeStreamMapper, mon, event: dict) -> tuple[str, str]:
    if hasattr(mapper, "process_with_cause"):
        state, tool, cause = mapper.process_with_cause(event)
    else:
        state, tool = mapper.process(event)
        cause = ""
    if state or tool or cause:
        _emit_into_monitor(mon, state, tool, cause)
    return state, tool


def _feed_disconnect(mapper: OpenCodeStreamMapper, mon) -> None:
    out = mapper.handle_disconnect()
    if isinstance(out, tuple):
        state, tool, cause = (out + ("",))[:3] if len(out) == 2 else out
    else:
        state, tool, cause = out, "", "stream_disconnected"
    if state or tool or cause:
        _emit_into_monitor(mon, state, tool, cause)


def _pump_for(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _pump_until(predicate, timeout_ms: int = 5000) -> bool:
    loop = QEventLoop()
    poll = QTimer()
    poll.setInterval(20)
    deadline = time.monotonic() + timeout_ms / 1000.0

    def check():
        if predicate() or time.monotonic() >= deadline:
            poll.stop()
            loop.quit()

    poll.timeout.connect(check)
    poll.start()
    QTimer.singleShot(timeout_ms + 50, loop.quit)
    loop.exec()
    return bool(predicate())


@pytest.mark.parametrize("reason", ["user", "shutdown", "superseded", "inactivity"])
def test_p1_1_all_four_interrupted_reasons_never_report_success_done(tmp_path, monkeypatch, reason):
    mgr, win, sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    mapper = OpenCodeStreamMapper()
    try:
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="sa"))
        _feed(mapper, mon, _ev("session.step.started", 2, sid="sa"))
        assert mgr._last_raw.get("opencode") in ("thinking", "working")
        _feed(mapper, mon, _ev("session.execution.interrupted", 3, sid="sa", reason=reason))
        _pump_for(1000)
        assert not any(SUCCESS_MARK in b for b in win.bubbles), f"reason={reason} 中止后弹了成功完成: {win.bubbles}"
        assert not any(ATTENTION_MARK in b for b in win.bubbles), f"reason={reason} 中止后弹了收尾确认: {win.bubbles}"
        assert "done" not in sounds, f"reason={reason} 中止后播了完成音效: {sounds}"
        assert "opencode" not in mgr._done_pending
        assert mgr._last_raw.get("opencode") == "idle"
    finally:
        _close_manager(mgr, win)


def test_p1_2_disconnect_no_fake_done_then_real_succeeded_still_reports(tmp_path, monkeypatch):
    mgr, win, sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    mapper = OpenCodeStreamMapper()
    try:
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="sa"))
        _feed(mapper, mon, _ev("session.step.started", 2, sid="sa"))
        _feed_disconnect(mapper, mon)
        _pump_for(1050)  # 超过 800ms 确认窗，也覆盖默认首轮 1s 退避窗口
        assert not any(SUCCESS_MARK in b for b in win.bubbles), f"断流后 800ms 产生假完成: {win.bubbles}"
        assert "done" not in sounds and "opencode" not in mgr._done_pending

        # 真实回合仍在跑（仅 text 边界），随后真实成功完成不得被吞
        _feed(mapper, mon, _ev("session.text.started", 4, sid="sa"))
        assert mgr._last_raw.get("opencode") in ("thinking", "working"), f"纯文本边界应恢复忙态: {mgr._last_raw}"
        _feed(mapper, mon, _ev("session.execution.succeeded", 5, sid="sa"))
        assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), f"真实完成被吞: {win.bubbles}"
        assert sum(SUCCESS_MARK in b for b in win.bubbles) == 1
    finally:
        _close_manager(mgr, win)


def test_p1_2_disconnect_then_succeeded_directly_without_new_block_reports(tmp_path, monkeypatch):
    mgr, win, _sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    mapper = OpenCodeStreamMapper()
    try:
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="sa"))
        _feed(mapper, mon, _ev("session.step.started", 2, sid="sa"))
        _feed_disconnect(mapper, mon)
        _pump_for(900)
        assert not any(SUCCESS_MARK in b for b in win.bubbles), win.bubbles
        _feed(mapper, mon, _ev("session.execution.succeeded", 3, sid="sa"))
        assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), win.bubbles
    finally:
        _close_manager(mgr, win)


def _sse_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    handler.close_connection = True


def _send_chunk(handler: BaseHTTPRequestHandler, payload: dict) -> None:
    body = b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"
    handler.wfile.write(f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n")
    handler.wfile.flush()


def test_p1_2_real_sse_drop_delayed_reconnect_real_manager_no_fake_then_real_done(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    release_second = threading.Event()
    allow_script1_close = threading.Event()
    second_seen = threading.Event()
    scripts = []

    def script1(handler):
        _sse_headers(handler)
        _send_chunk(handler, _ev("session.execution.started", 1, sid="live-s", _eid="evt_d1"))
        _send_chunk(handler, _ev("session.step.started", 2, sid="live-s", _eid="evt_d2"))
        allow_script1_close.wait(10.0)

    def script2(handler):
        second_seen.set()
        release_second.wait(15.0)
        _sse_headers(handler)
        _send_chunk(handler, _ev("session.execution.succeeded", 3, sid="live-s", _eid="evt_d3"))

    scripts.extend([script1, script2])

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            try:
                script = scripts.pop(0)
            except IndexError:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                script(self)
            except (OSError, BrokenPipeError):
                pass
            finally:
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    server.daemon_threads = True
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    service_file = tmp_path / "service.json"
    service_file.write_text(json.dumps({
        "url": f"http://127.0.0.1:{server.server_address[1]}",
        "pid": 4321, "password": "pw-live", "version": "2.6.7",
    }), encoding="utf-8")

    mgr, win, _sounds = _make_manager(tmp_path, monkeypatch)
    mon: OpenCodeMonitor = mgr.monitors["opencode"]
    seen_states: list[str] = []
    mon.state_event.connect(lambda ev: seen_states.append(ev.state), Qt.DirectConnection)
    mon.service_file = service_file
    mon.db_path = None  # 显式无 DB 源：不做子代理过滤（bridge 不再给它一个查不到的库路径）
    bridge = None
    try:
        assert mon.start() is True
        bridge = mon._stream_bridge
        assert bridge is not None
        assert _pump_until(lambda: "working" in seen_states or "thinking" in seen_states, 5000), "SSE 未到忙态"
        allow_script1_close.set()
        # 等真实断流恢复为非成功 idle 且 bridge 重连到 script2（script2 挂住不发完成也不发响应头）
        assert _pump_until(lambda: mgr._last_raw.get("opencode") == "idle" and second_seen.is_set(), 8000), (
            f"断流后未回非成功 idle/未重连: last_raw={mgr._last_raw.get('opencode')} second_seen={second_seen.is_set()}"
        )
        _pump_for(1050)  # 跨过 800ms 确认窗
        assert not any(SUCCESS_MARK in b for b in win.bubbles), f"真实断流重连场景出现假完成: {win.bubbles}"
        assert "opencode" not in mgr._done_pending

        release_second.set()
        assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 4000), f"重连后真实完成未到: {win.bubbles}"
        assert sum(SUCCESS_MARK in b for b in win.bubbles) == 1
    finally:
        allow_script1_close.set()
        release_second.set()
        if bridge is not None:
            bridge.stop(2.0)
        mon.stop()
        _close_manager(mgr, win)
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=5.0)


@pytest.mark.parametrize("overlap", [False, True])
def test_p1_3_terminal_failure_does_not_pollute_other_session(tmp_path, monkeypatch, overlap):
    mgr, win, _sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    mapper = OpenCodeStreamMapper()
    try:
        if overlap:
            # B 先在跑，随后 A 失败：失败要可见，但聚合仍体现 B 在忙
            _feed(mapper, mon, _ev("session.execution.started", 1, sid="sb"))
            _feed(mapper, mon, _ev("session.step.started", 2, sid="sb"))
            _feed(mapper, mon, _ev("session.execution.started", 1, sid="sa"))
            _feed(mapper, mon, _ev("session.execution.failed", 2, sid="sa", error={"message": "boom"}))
            _pump_for(950)
            assert any(("错误" in b or "异常" in b or "失败" in b) and "当前会话 中" not in b and "失败类型" not in b for b in win.bubbles), f"A 失败应有干净人话提醒: {win.bubbles}"
            assert mgr._last_raw.get("opencode") in ("thinking", "working"), f"B 仍忙，聚合不应被 A 的 error 占据: {mgr._last_raw}"
            _feed(mapper, mon, _ev("session.execution.succeeded", 3, sid="sb"))
            assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), f"B 的真实成功被 A 残留 error 吞掉: {win.bubbles}"
            assert sum(SUCCESS_MARK in b for b in win.bubbles) == 1
            assert not any(ATTENTION_MARK in b for b in win.bubbles), f"B 被误报已停止待确认: {win.bubbles}"
        else:
            _feed(mapper, mon, _ev("session.execution.started", 1, sid="sa"))
            _feed(mapper, mon, _ev("session.execution.failed", 2, sid="sa", error={"message": "boom"}))
            _pump_for(950)
            assert any(("错误" in b or "异常" in b or "失败" in b) and "当前会话 中" not in b and "失败类型" not in b for b in win.bubbles), f"A 失败应有干净人话提醒: {win.bubbles}"
            assert not any(SUCCESS_MARK in b for b in win.bubbles)
            assert mgr._last_raw.get("opencode") != "error", "失败是终态，不能永久把 _last_raw 停在 error"

            _feed(mapper, mon, _ev("session.execution.started", 1, sid="sb"))
            _feed(mapper, mon, _ev("session.step.started", 2, sid="sb"))
            _feed(mapper, mon, _ev("session.execution.succeeded", 3, sid="sb"))
            assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), f"B 的成功被 A 残留 error 污染: {win.bubbles}"
            assert sum(SUCCESS_MARK in b for b in win.bubbles) == 1
            assert not any(ATTENTION_MARK in b for b in win.bubbles)
    finally:
        _close_manager(mgr, win)


def test_p2_2_lookup_subagent_fallback_unknown_and_lock_recovery(tmp_path):
    db_path = tmp_path / "opencode.db"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT)")
    db.execute("CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT)")
    db.execute("INSERT INTO session_v2 VALUES ('root', NULL)")
    db.execute("INSERT INTO session VALUES ('child-in-old-only', 'root')")
    db.execute("INSERT INTO session VALUES ('root-in-old', NULL)")
    db.commit()

    assert lookup_subagent(db_path, "child-in-old-only") is True
    assert lookup_subagent(db_path, "root-in-old") is False
    assert lookup_subagent(db_path, "not-in-any-table") is None
    assert lookup_subagent(tmp_path / "missing.db", "x") is None

    # 排他锁期间查询为“未知”（None），不能当永久主会话缓存；解锁写入真实子会话后能恢复识别
    locker = sqlite3.connect(db_path, isolation_level=None, timeout=1.0)
    locker.execute("PRAGMA journal_mode = DELETE")
    locker.execute("BEGIN EXCLUSIVE")
    try:
        assert lookup_subagent(db_path, "future-child") is None
        calls: list[str] = []

        def counted_lookup(sid: str):
            calls.append(sid)
            return lookup_subagent(db_path, sid)

        mapper = OpenCodeStreamMapper(subagent_lookup=counted_lookup)
        first = mapper.process(_ev("session.reasoning.started", 1, sid="future-child"))
        assert first == ("", ""), f"归属未知（锁未释放）时不得把未确认会话写入主会话状态: {first}"
        assert "future-child" not in mapper._states
        assert len(calls) == 1
    finally:
        locker.rollback()
        locker.close()

    db.execute("INSERT INTO session_v2 VALUES ('future-child', 'root')")
    db.commit()
    db.close()

    second = mapper.process(_ev("session.reasoning.started", 2, sid="future-child"))
    third = mapper.process(_ev("session.tool.called", 3, sid="future-child", id="c1", executed=False))
    assert second == ("", ""), f"锁恢复后未复查子代理归属（被缓存成主会话）: {second}"
    assert third == ("", "")
    assert len(calls) == 2, f"确认子代理后应有界缓存，调用次数异常: {calls}"


def test_p2_2_default_db_path_follows_xdg_and_opencode_db(tmp_path, monkeypatch):
    home = tmp_path / "home"
    xdg = tmp_path / "xdg-data"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    monkeypatch.delenv("OPENCODE_DB", raising=False)

    default_db_fn = getattr(stream_mod, "default_opencode_db_path", None)
    assert callable(default_db_fn), "缺少与 XDG_DATA_HOME/OPENCODE_DB 一致的默认 DB 路径解析函数"
    assert default_db_fn() == xdg / "opencode" / "opencode.db"
    mon = OpenCodeMonitor(tmp_path / "cfg")
    try:
        assert mon.db_path == xdg / "opencode" / "opencode.db"
    finally:
        mon.stop()

    custom_db = tmp_path / "custom" / "special.db"
    monkeypatch.setenv("OPENCODE_DB", str(custom_db))
    assert default_db_fn() == custom_db
    mon2 = OpenCodeMonitor(tmp_path / "cfg2")
    try:
        assert mon2.db_path == custom_db
    finally:
        mon2.stop()


class _BlackholeTcpServer:
    """接受 TCP 后读取客户端首包（TLS ClientHello 或 HTTP GET），随后挂起不应答。"""

    def __init__(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = int(self.listener.getsockname()[1])
        self.first_bytes = threading.Event()
        self.release = threading.Event()
        self.conn = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            self.listener.settimeout(10.0)
            conn, _ = self.listener.accept()
            self.conn = conn
            conn.settimeout(5.0)
            try:
                conn.recv(65536)
            except OSError:
                pass
            self.first_bytes.set()
            self.release.wait(12.0)
        except Exception:
            pass
        finally:
            try:
                if self.conn is not None:
                    self.conn.close()
            except OSError:
                pass

    def start(self):
        self.thread.start()

    def stop(self):
        self.release.set()
        self.thread.join(timeout=5.0)
        self.listener.close()


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_p2_3_stop_during_open_socket_within_2s_budget(tmp_path, scheme):
    srv = _BlackholeTcpServer()
    srv.start()
    service_file = tmp_path / "service.json"
    service_file.write_text(json.dumps({
        "url": f"{scheme}://127.0.0.1:{srv.port}", "pid": 1234, "password": "pw", "version": "2.6.7",
    }), encoding="utf-8")
    mon = OpenCodeMonitor(tmp_path / "cfg", db_path=tmp_path / "no.db", service_file=service_file)
    bridge = None
    try:
        assert mon.start() is True
        bridge = mon._stream_bridge
        assert srv.first_bytes.wait(5.0), "blackhole server 未收到客户端首包"
        t0 = time.monotonic()
        mon.stop()
        elapsed = time.monotonic() - t0
        bridge_thread = bridge._thread if bridge is not None else None
        assert bridge_thread is not None and not bridge_thread.is_alive(), (
            f"{scheme} 阶段 stop 后 bridge 线程仍存活（耗时 {elapsed:.2f}s）"
        )
        assert elapsed < 2.0, f"{scheme} 阶段 stop 耗时 {elapsed:.2f}s 超 2s 预算"
    finally:
        mon.stop()
        srv.stop()


def _new_bridge(service_file, db_path, on_error, tmp_extra: dict):
    kwargs = dict(scan_interval_s=0.02, reconnect_delay_s=0.05)
    try:
        return OpenCodeStreamBridge(service_file, db_path, lambda s, t: None, on_error=on_error,
                                    non_managed_grace_s=0.08, activity_recheck_s=0.05, **tmp_extra, **kwargs)
    except TypeError:
        return OpenCodeStreamBridge(service_file, db_path, lambda s, t: None, on_error=on_error,
                                    non_managed_grace_s=0.08, **kwargs)


def test_p2_1_non_managed_v2_activity_without_service_json_diagnosed_once(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "opencode.db"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, time_busy INTEGER, time_updated INTEGER)")
    db.execute("INSERT INTO session_v2 VALUES ('s1', NULL, ?, ?)", (now_ms, now_ms))
    db.commit()
    db.close()

    errors: list[tuple[str, object]] = []
    bridge = _new_bridge(tmp_path / "no-service.json", db_path,
                         lambda what, exc: errors.append((what, exc)), {})
    bridge.start()
    try:
        deadline = time.monotonic() + 3.0
        ev = threading.Event()
        while time.monotonic() < deadline and not errors:
            ev.wait(0.02)
        assert errors, "v2 DB 活跃却无 service.json 的非托管模式没有任何诊断"
        assert "service.json" in errors[0][0] and "opencode run" in errors[0][0]
        assert getattr(bridge, "status", None) == "unsupported_non_managed"
        ev.wait(0.3)
        assert len(errors) == 1, f"非托管告警应按代次去重，实际 {len(errors)} 次"
    finally:
        bridge.stop(2.0)


def test_p2_1_missing_db_means_no_false_non_managed_warning(tmp_path):
    errors = []
    bridge = _new_bridge(tmp_path / "no-service.json", tmp_path / "missing.db",
                         lambda what, exc: errors.append(what), {})
    bridge.start()
    try:
        ev = threading.Event()
        ev.wait(0.35)
        assert errors == []
        assert getattr(bridge, "status", "no_service_json") in ("no_service_json", "starting")
    finally:
        bridge.stop(2.0)


def _make_runtime_db(path: Path):
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, time_busy INTEGER, time_idle INTEGER, idle_outcome TEXT)"
    )
    return db


@pytest.mark.parametrize(
    "outcome,running,expect_success_bubble,expect_busy_after_reconcile",
    [
        ("succeeded", False, True, False),     # 断连窗口内真实成功（服务端 outcome 证实）：完成提醒不丢
        ("interrupted", False, False, False),  # 断连窗口内中止：不报成功
        ("failed", False, False, False),       # 断连窗口内失败：不报成功，且进入终态失败处理
        ("", True, False, True),               # 重连后仍在跑：先恢复忙态，不盲报完成也不假 idle 到底
    ],
)
def test_reconnect_reconcile_uses_real_session_runtime_outcome(tmp_path, monkeypatch, outcome, running, expect_success_bubble, expect_busy_after_reconcile):
    db_path = tmp_path / "opencode.db"
    db = _make_runtime_db(db_path)
    db.close()

    mgr, win, _sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    mon.db_path = db_path
    mapper = OpenCodeStreamMapper()
    try:
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="sr"))
        _feed(mapper, mon, _ev("session.step.started", 2, sid="sr"))
        _feed_disconnect(mapper, mon)
        assert mgr._last_raw.get("opencode") == "idle"
        assert "opencode" not in mgr._done_pending

        # 按 mapper 重连校准场景写真实 session_v2 行，再跑 bridge 所用的查询函数
        db = sqlite3.connect(db_path)
        busy_ts = 2000 if running else 1000
        idle_ts = None if running else 1500
        db.execute(
            "INSERT INTO session_v2 (id, parent_id, time_busy, time_idle, idle_outcome) VALUES (?, NULL, ?, ?, ?)",
            ("sr", busy_ts, idle_ts, outcome or None),
        )
        db.commit()
        db.close()

        rows = stream_mod.lookup_session_runtime(db_path, ["sr"])
        assert rows is not None and rows["sr"][0] is running
        state, tool, cause = mapper.apply_reconcile(rows)
        if state or tool or cause:
            _emit_into_monitor(mon, state, tool, cause)
        if expect_busy_after_reconcile:
            assert mgr._last_raw.get("opencode") in ("thinking", "working")
            _pump_for(900)
            assert not any(SUCCESS_MARK in b for b in win.bubbles), win.bubbles
        elif expect_success_bubble:
            assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), win.bubbles
            assert sum(SUCCESS_MARK in b for b in win.bubbles) == 1
        else:
            _pump_for(950)
            assert not any(SUCCESS_MARK in b for b in win.bubbles), win.bubbles
            assert "opencode" not in mgr._done_pending
            if outcome == "failed":
                assert any(("错误" in b or "异常" in b or "失败" in b) and "当前会话 中" not in b and "失败类型" not in b for b in win.bubbles), f"断线窗口内已失败应有干净人话提醒: {win.bubbles}"
    finally:
        _close_manager(mgr, win)


def test_reconnect_reconcile_still_running_then_real_succeeded_bubbles(tmp_path, monkeypatch):
    db_path = tmp_path / "opencode.db"
    db = _make_runtime_db(db_path)
    db.execute("INSERT INTO session_v2 VALUES ('sr', NULL, 2000, 1500, NULL)")  # busy > idle => running
    db.commit()
    db.close()

    mgr, win, _sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    mon.db_path = db_path
    mapper = OpenCodeStreamMapper()
    try:
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="sr"))
        _feed_disconnect(mapper, mon)
        rows = stream_mod.lookup_session_runtime(db_path, ["sr"])
        state, tool, cause = mapper.apply_reconcile(rows)
        _emit_into_monitor(mon, state, tool, cause)
        assert mgr._last_raw.get("opencode") in ("thinking", "working")
        _pump_for(950)
        assert not any(SUCCESS_MARK in b for b in win.bubbles)
        _feed(mapper, mon, _ev("session.execution.succeeded", 3, sid="sr"))
        assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), win.bubbles
    finally:
        _close_manager(mgr, win)


def test_non_success_stop_preserves_existing_success_cause_timer(tmp_path, monkeypatch):
    mgr, win, _sounds = _make_manager(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    try:
        # 另一会话已排定真实 success 确认（cause="success"），随后一条非成功 idle 不得误撤它
        mgr._on_agent_state("opencode", "working")
        mgr._on_agent_state("opencode", "idle", cause="turn_succeeded")
        assert mgr._done_cause.get("opencode") == "success"
        mgr._on_agent_state("opencode", "idle", cause="interrupted")
        assert "opencode" in mgr._done_pending
        assert _pump_until(lambda: any(SUCCESS_MARK in b for b in win.bubbles), 3000), win.bubbles
    finally:
        _close_manager(mgr, win)
