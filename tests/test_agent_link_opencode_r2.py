# -*- coding: utf-8 -*-
"""Issue #469 第二轮独立审查 4 组问题反例（真实 Manager + Qt）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from pet.agent_link import AgentLinkManager, OpenCodeMonitor
from pet.agent_link.opencode_stream import (
    OpenCodeStreamBridge,
    OpenCodeStreamMapper,
    default_opencode_db_path,
    emit_opencode_stream_event,
    lookup_session_runtime,
    lookup_subagent,
)
from pet.config import Config

_IDS = count(1)
SUCCESS_MARK = "已完成本轮任务"


def _ev(etype: str, seq: int | None = None, sid: str = "s1", **fields):
    eid = fields.pop("_eid", None)
    data = {"sessionID": sid, **fields} if sid is not None else dict(fields)
    ev = {
        "id": eid or f"evt_r2_{next(_IDS):06d}",
        "type": etype,
        "created": 1_700_000_000_000 + int(seq or 0),
        "data": data,
    }
    if seq is not None:
        ev["durable"] = {"aggregateID": sid, "seq": seq, "version": 1}
    return ev


def _pump_for(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _pump_until(predicate, timeout_ms: int = 5000) -> bool:
    loop = QEventLoop()
    poll = QTimer()
    poll.setInterval(15)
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


def _wait_thread(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    ev = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        ev.wait(0.01)
    return bool(predicate())


def _make_mgr(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    assert app is not None
    monkeypatch.setattr(Config, "resolve_api_key", lambda self, provider: "")
    monkeypatch.setattr(AgentLinkManager, "_DONE_COOLDOWN_S", 0.0)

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
    mgr = AgentLinkManager(win, Config(base=tmp_path), min_interval=0.0, clock=time.monotonic)
    sounds: list[str] = []
    dialogue_keys: list[tuple[float, str]] = []
    monkeypatch.setattr(mgr, "_emit_sound", lambda kind, *a, **k: sounds.append(kind))
    orig_dialogue = mgr._dialogue

    def wrapped_dialogue(key, fallback, **kwargs):
        dialogue_keys.append((time.time(), key))
        return orig_dialogue(key, fallback, **kwargs)

    monkeypatch.setattr(mgr, "_dialogue", wrapped_dialogue)
    return mgr, win, dialogue_keys, sounds


def _close_mgr(mgr):
    for mon in list(mgr.monitors.values()):
        try:
            mon.stop()
        except Exception:
            pass
    mgr.shutdown()
    _pump_for(20)


def _feed(mapper: OpenCodeStreamMapper, mon, event: dict) -> tuple[str, str, str]:
    state, tool, cause = mapper.process_with_cause(event)
    if state or tool or cause:
        emit_opencode_stream_event(mon, state, tool, cause, mon._emit_gen)
    return state, tool, cause


def test_new_p1_none_then_true_child_no_residue_and_main_success(tmp_path, monkeypatch):
    mgr, win, dialogue_keys, _sounds = _make_mgr(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    scripts = {"child": [None, True, True, True, True, True], "root": [False]}

    def lookup(sid: str):
        seq = scripts[sid]
        return seq.pop(0) if len(seq) > 1 else seq[0]

    mapper = OpenCodeStreamMapper(subagent_lookup=lookup)
    try:
        # 1) 第一条 lookup=None：不得写 _states、不得发主会话状态
        s, t, c = _feed(mapper, mon, _ev("session.execution.started", 1, sid="child"))
        assert (s, t) == ("", ""), f"未知归属发出了主会话状态: {(s, t, c)}"
        assert "child" not in mapper._states
        assert mgr._last_raw.get("opencode") is None

        # 2) 随后 lookup=True 确认子代理：不残留，且清理已有残留时重算聚合
        s2, _t2, _c2 = _feed(mapper, mon, _ev("session.step.started", 2, sid="child"))
        assert s2 == "" and "child" not in mapper._states
        mapper._states["child"] = "thinking"  # 防御验证：哪怕存在历史残留也必须清掉并重算
        mapper._last_aggregate = "thinking"
        s3, _t3, c3 = _feed(mapper, mon, _ev("session.tool.called", 3, sid="child", id="c1", executed=False))
        assert "child" not in mapper._states, f"确认子代理后仍残留 _states: {mapper._states}"
        assert mapper._aggregate_now() != "thinking"
        if s3:
            assert c3 == "interrupted" or mgr._last_raw.get("opencode") != "thinking"

        # 3) 主会话正常启动与成功完成（真实 Qt 1200ms 循环）：不能卡 busy，完成不能丢
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="root"))
        _feed(mapper, mon, _ev("session.execution.succeeded", 2, sid="root"))
        _pump_for(1200)
        assert mgr._last_raw.get("opencode") != "thinking", f"子会话残留导致永久卡 thinking: {mapper._states}"
        assert sum(1 for _, k in dialogue_keys if k == "done.success") == 1, (
            f"主会话真实完成被吞，未触发 done.success: bubbles={win.bubbles}"
        )
    finally:
        _close_mgr(mgr)


def test_new_p1_reviewer_exact_sequence_main_succeeded_not_swallowed(tmp_path, monkeypatch):
    mgr, win, dialogue_keys, _sounds = _make_mgr(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    child_seq = [None, True, True, True, True]

    def lookup(sid: str):
        if sid == "child":
            return child_seq.pop(0) if len(child_seq) > 1 else child_seq[0]
        return False

    mapper = OpenCodeStreamMapper(subagent_lookup=lookup)
    try:
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="child"))
        _feed(mapper, mon, _ev("session.step.started", 2, sid="child"))
        _feed(mapper, mon, _ev("session.execution.started", 1, sid="main"))
        _feed(mapper, mon, _ev("session.execution.succeeded", 2, sid="main"))
        _feed(mapper, mon, _ev("session.execution.succeeded", 3, sid="child"))
        _pump_for(1200)
        assert "child" not in mapper._states
        assert mgr._last_raw.get("opencode") != "thinking"
        assert any(k == "done.success" for _, k in dialogue_keys), f"完成被吞: bubbles={win.bubbles}"
    finally:
        _close_mgr(mgr)


@pytest.mark.parametrize("immediate_terminal", [False, True])
def test_new_p1_unknown_root_confirmed_root_does_not_lose_state(tmp_path, monkeypatch, immediate_terminal):
    mgr, win, dialogue_keys, _sounds = _make_mgr(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    root_seq = [None, False, False]

    mapper = OpenCodeStreamMapper(subagent_lookup=lambda sid: root_seq.pop(0) if len(root_seq) > 1 else root_seq[0])
    try:
        s1, _, _ = _feed(mapper, mon, _ev("session.execution.started", 1, sid="root"))
        assert s1 == "" and "root" not in mapper._states
        if immediate_terminal:
            _feed(mapper, mon, _ev("session.execution.succeeded", 2, sid="root"))
        else:
            s2, _, _ = _feed(mapper, mon, _ev("session.step.started", 2, sid="root"))
            assert s2 == "working" and mapper._states.get("root") == "working"
            _feed(mapper, mon, _ev("session.execution.succeeded", 3, sid="root"))
        assert _pump_until(lambda: any(k == "done.success" for _, k in dialogue_keys), 3000), win.bubbles
    finally:
        _close_mgr(mgr)


class _MiniSseServer:
    """本地最小 SSE 服务：首连接发 server.connected 后挂住直到 close_conn 置位。"""

    def __init__(self):
        self.close_conn = threading.Event()
        self.connected = threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.close_connection = True
                body = b'data: {"id":"evt_sc","type":"server.connected","data":{}}\n\n'
                self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                self.wfile.flush()
                outer.connected.set()
                outer.close_conn.wait(15.0)
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    pass
                self.connection.close()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.close_conn.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)


def _mk_activity_db(path: Path, ts_ms: int) -> None:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, time_busy INTEGER, time_updated INTEGER)")
    db.execute("INSERT INTO session_v2 VALUES ('old', NULL, ?, ?)", (ts_ms, ts_ms))
    db.commit()
    db.close()


def _new_r2_bridge(service_file, db_path, on_error):
    try:
        return OpenCodeStreamBridge(
            service_file, db_path, lambda s, t: None, on_error=on_error,
            scan_interval_s=0.02, reconnect_delay_s=0.05, max_backoff_s=0.1,
            non_managed_grace_s=0.1, activity_recheck_s=0.06,
        )
    except TypeError:
        return OpenCodeStreamBridge(service_file, db_path, lambda s, t: None, on_error=on_error,
                                    scan_interval_s=0.02, reconnect_delay_s=0.05, max_backoff_s=0.1,
                                    non_managed_grace_s=0.1)


def test_p2a_2023_historical_db_row_never_warns(tmp_path):
    old_ts = 1_700_000_000_000  # 2023 年历史 epoch ms
    db_path = tmp_path / "opencode.db"
    _mk_activity_db(db_path, old_ts)
    errors = []
    bridge = _new_r2_bridge(tmp_path / "no-service.json", db_path, lambda what, exc: errors.append(what))
    bridge.start()
    try:
        ev = threading.Event()
        ev.wait(0.45)  # 远超 0.1s 宽限（>4 倍）
        assert errors == [], f"2023 历史库在 OpenCode 未运行时误报非托管: {errors}"
        assert bridge.status == "no_service_json", f"历史库状态应为 no_service_json，实际 {bridge.status}"
    finally:
        bridge.stop(2.0)


def test_p2a_fresh_activity_and_service_file_appear_disappear_reset_episode(tmp_path):
    old_ts = 1_700_000_000_000
    db_path = tmp_path / "opencode.db"
    _mk_activity_db(db_path, old_ts)
    svc_file = tmp_path / "service.json"
    errors: list[str] = []
    seen_statuses: set[str] = set()
    bridge = _new_r2_bridge(svc_file, db_path, lambda what, exc: errors.append(what))
    bridge.start()
    srv = None
    try:
        ev = threading.Event()
        ev.wait(0.25)
        assert errors == [] and bridge.status == "no_service_json", (errors, bridge.status)

        # 写入当前活动行：触发第 1 次告警，随后同一缺失 episode 内不重复
        now_ms = int(time.time() * 1000)
        db = sqlite3.connect(db_path)
        db.execute("INSERT INTO session_v2 VALUES ('now1', NULL, ?, ?)", (now_ms, now_ms))
        db.commit()
        db.close()
        assert _wait_thread(lambda: len(errors) >= 1, 4.0), "有新鲜活动却未触发非托管诊断"
        ev.wait(0.3)
        assert len(errors) == 1 and bridge.status == "unsupported_non_managed"

        # 托管 service.json 出现 -> bridge 连上，闩锁复位、状态不再是 unsupported_non_managed
        srv = _MiniSseServer()
        srv.start()
        svc_file.write_text(json.dumps({
            "url": f"http://127.0.0.1:{srv.port}", "pid": 4321, "password": "pw", "version": "2.6.7",
        }), encoding="utf-8")
        assert _wait_thread(lambda: bridge.status == "connected", 5.0), f"bridge 未连接托管服务: {bridge.status}"

        # service.json 再消失且连接断开 -> 状态先复位到 no_service_json，并能按新 episode 再报一次（共 2 次，非风暴）
        svc_file.unlink()
        srv.close_conn.set()
        statuses: set[str] = set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(errors) < 2:
            statuses.add(bridge.status)
            ev.wait(0.01)
        statuses.add(bridge.status)
        seen_statuses |= statuses
        assert "no_service_json" in seen_statuses, f"消失后未回到 no_service_json 状态: {seen_statuses}"
        assert len(errors) == 2, f"新缺失 episode 未再报或重复告警: {len(errors)}"
        ev.wait(0.3)
        assert len(errors) == 2
    finally:
        bridge.stop(2.0)
        if srv is not None:
            srv.stop()


def test_p2b_relative_opencode_db_shared_for_subagent_and_reconcile(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    monkeypatch.setenv("OPENCODE_DB", "custom/rel.db")
    expected = xdg / "opencode" / "custom" / "rel.db"

    assert default_opencode_db_path() == expected, f"相对 OPENCODE_DB 解析错误: {default_opencode_db_path()} != {expected}"
    assert default_opencode_db_path({"XDG_DATA_HOME": str(xdg), "OPENCODE_DB": ":memory:"}) == Path(":memory:")

    expected.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(expected)
    db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, time_busy INTEGER, time_idle INTEGER, idle_outcome TEXT)")
    db.execute("INSERT INTO session_v2 VALUES ('child-r', 'root-r', 2000, NULL, NULL)")
    db.execute("INSERT INTO session_v2 VALUES ('root-r', NULL, 2000, 1000, NULL)")
    db.commit()
    db.close()

    # 旧错误路径放一个诱饵库，若指错路径就会读到诱饵而非真实库
    wrong = xdg / "custom" / "rel.db"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    decoy = sqlite3.connect(wrong)
    decoy.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, time_busy INTEGER, time_idle INTEGER, idle_outcome TEXT)")
    decoy.execute("INSERT INTO session_v2 VALUES ('root-r', 'someone-else', 100, 500, 'interrupted')")
    decoy.commit()
    decoy.close()

    mon = OpenCodeMonitor(tmp_path / "cfg")
    try:
        assert mon.db_path == expected
        bridge = OpenCodeStreamBridge.for_monitor(mon.service_file, mon.db_path, mon, 1)
        assert bridge.db_path == expected
        assert lookup_subagent(bridge.db_path, "child-r") is True
        rows = lookup_session_runtime(bridge.db_path, ["root-r"])
        assert rows == {"root-r": (True, "", False)}, rows
    finally:
        mon.stop()


def test_p2c_failure_payload_human_text_and_no_machine_token(tmp_path, monkeypatch):
    mgr, win, _dk, _sounds = _make_mgr(tmp_path, monkeypatch)
    mon = mgr.monitors["opencode"]
    mon._running = True
    try:
        emit_opencode_stream_event(mon, "idle", "", "turn_failed", mon._emit_gen)
        _pump_for(100)
        failure_texts = [b for b in win.bubbles if ("错误" in b or "失败" in b or "异常" in b)]
        assert failure_texts, f"终态失败应有可见提醒: {win.bubbles}"
        for text in failure_texts:
            assert "opencode_turn_failed" not in text, f"内部 token 进入用户气泡: {text}"
            assert "当前会话 中" not in text and "失败类型：" not in text and "错误码：" not in text, f"空占位/机器标签残留: {text}"
            assert "{" not in text and "}" not in text, f"未渲染占位符残留: {text}"
    finally:
        _close_mgr(mgr)


def test_p2c_worker_stale_failure_after_stop_restart_dropped_by_qt(tmp_path, monkeypatch):
    mgr, win, _dk, _sounds = _make_mgr(tmp_path, monkeypatch)
    mon: OpenCodeMonitor = mgr.monitors["opencode"]
    mon.service_file = tmp_path / "no-service.json"
    mon.db_path = tmp_path / "no-db.db"
    app = QApplication.instance()
    try:
        assert mon.start() is True
        old_gen = mon._emit_gen
        app.processEvents()
        win.bubbles.clear()

        def worker_emit(gen: int) -> None:
            emit_opencode_stream_event(mon, "idle", "", "turn_failed", gen)

        t1 = threading.Thread(target=worker_emit, args=(old_gen,), daemon=True)
        t1.start()
        t1.join(timeout=3.0)
        assert win.bubbles == [], "worker 信号未经 Qt 泵已被提前同步派发，反例失效"

        # 不泵 Qt 事件直接真实停止并重启监视器，再泵事件循环派发上一代排队的 execution_failed
        mon.stop()
        assert mon.start() is True
        new_gen = mon._emit_gen
        assert new_gen != old_gen
        _pump_for(200)
        assert win.bubbles == [], f"上一代排队的失败信号越过停止重启弹出了旧气泡: {win.bubbles}"
        assert "opencode" not in mgr._saw_error, "上一代迟到失败还污染了新代失败标记"

        # 新代有效失败仍正常送达（正向对照）
        t2 = threading.Thread(target=worker_emit, args=(new_gen,), daemon=True)
        t2.start()
        t2.join(timeout=3.0)
        assert _pump_until(lambda: len(win.bubbles) >= 1, 2000), "新代有效失败提醒被误吞"
        _pump_for(100)
        assert len(win.bubbles) == 1, win.bubbles
        for bad in ("opencode_turn_failed", "当前会话 中", "失败类型"):
            assert bad not in win.bubbles[0]
    finally:
        mon.stop()
        _close_mgr(mgr)
