# -*- coding: utf-8 -*-
"""Issue #469：OpenCode v2.6.x 官方 SSE 事件流与旧链路共存回归。"""

from __future__ import annotations

import base64
import json
import queue
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from pet.agent_link import OpenCodeMonitor
from pet.agent_link.opencode_stream import (
    OPENCODE_V2_EVENT_TYPES,
    OpenCodeStreamBridge,
    OpenCodeStreamMapper,
    SseDecoder,
    SseProtocolError,
    _HttpStreamParser,
    default_service_file,
    lookup_subagent,
    read_service_endpoint,
)

_IDS = count(1)


def _ev(etype: str, seq: int | None = None, sid: str = "s1", **fields):
    eid = fields.pop("_eid", None)
    data = {"sessionID": sid, **fields} if sid is not None else dict(fields)
    ev = {
        "id": eid or f"evt_{next(_IDS):06d}",
        "type": etype,
        "created": 1_700_000_000_000 + int(seq or 0),
        "data": data,
    }
    if seq is not None:
        ev["durable"] = {"aggregateID": sid, "seq": seq, "version": 1}
    return ev


def _wait_until(predicate, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    event = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        event.wait(0.01)
    return bool(predicate())


def _frame(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"


def _send_chunk(handler: BaseHTTPRequestHandler, payload: bytes) -> None:
    handler.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
    handler.wfile.flush()


def _sse_headers(handler: BaseHTTPRequestHandler, status: int = 200) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-transform")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    handler.close_connection = True


def _write_service(path, port: int, password: str = "s3cr3t") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "id": "svc-test",
        "version": "2.6.7",
        "url": f"http://127.0.0.1:{port}",
        "pid": 4321,
        "password": password,
    }), encoding="utf-8")


class _SseHarness:
    def __init__(self, scripts, password: str = "s3cr3t"):
        self.scripts = queue.Queue()
        for script in scripts:
            self.scripts.put(script)
        self.requests: list[tuple[str, str, str]] = []
        self.non_get: list[str] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _handle(self):
                if self.command != "GET":
                    outer.non_get.append(self.command)
                    self.send_response(405)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                with outer.lock:
                    outer.requests.append((
                        self.path,
                        self.headers.get("Authorization", ""),
                        self.headers.get("Accept", ""),
                    ))
                expected_auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
                if self.headers.get("Authorization", "") != expected_auth:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self.close_connection = True
                    return
                try:
                    script = outer.scripts.get(timeout=2.0)
                except queue.Empty:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                try:
                    script(self)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        self.close_connection = True
                        self.connection.close()
                    except OSError:
                        pass

            def do_GET(self):
                self._handle()

            def do_POST(self):
                self._handle()

            def do_DELETE(self):
                self._handle()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="test-opencode-sse")
        self.port = int(self.server.server_address[1])

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)


class TestServiceDiscoveryAndDecoder:
    def test_service_file_path_and_endpoint_validation(self, tmp_path):
        env = {"XDG_STATE_HOME": str(tmp_path / "xdg-state")}
        assert default_service_file(env, tmp_path / "home") == tmp_path / "xdg-state" / "opencode" / "service.json"
        assert default_service_file({}, tmp_path / "home") == tmp_path / "home" / ".local" / "state" / "opencode" / "service.json"

        service_file = tmp_path / "state" / "service.json"
        assert read_service_endpoint(service_file) is None
        _write_service(service_file, 12345, "pw-1")
        ep = read_service_endpoint(service_file)
        assert ep is not None and ep.host == "127.0.0.1" and ep.port == 12345 and ep.password == "pw-1"
        assert ep.event_target(("a.b", "c.d")) == "/api/event?types=a.b&types=c.d"

        for bad_url in ("http://203.0.113.10:4096", "https://example.com:4096", "file:///tmp/x", "http://user:pw@127.0.0.1:1"):
            service_file.write_text(json.dumps({"url": bad_url, "pid": 123, "password": "pw"}), encoding="utf-8")
            assert read_service_endpoint(service_file) is None

        service_file.write_text(json.dumps({"url": "http://0.0.0.0:12345", "pid": 123}), encoding="utf-8")
        wildcard_ep = read_service_endpoint(service_file)
        assert wildcard_ep is not None and wildcard_ep.host == "127.0.0.1" and wildcard_ep.password == ""

        service_file.write_text(json.dumps({"url": "http://127.0.0.1:12345", "pid": 123, "version": "1.9.0"}), encoding="utf-8")
        assert read_service_endpoint(service_file) is None

        service_file.write_text("{broken", encoding="utf-8")
        assert read_service_endpoint(service_file) is None
        service_file.write_text(json.dumps({"url": "http://127.0.0.1:1", "pid": 0, "password": 123}), encoding="utf-8")
        assert read_service_endpoint(service_file) is None

    def test_sse_decoder_fragmentation_crlf_heartbeat_and_limits(self):
        dec = SseDecoder(max_event_bytes=4096)
        payload1 = _ev("session.reasoning.started", 1, note="中文推理")
        payload2 = _ev("session.execution.succeeded", 2)
        raw = b": heartbeat\r\n\r\n" + _frame(payload1).replace(b"\n", b"\r\n") + _frame(payload2)
        got = []
        pos = 0
        sizes = [1, 2, 5, 17, 3, 64, 2, 999]
        for size in sizes:
            got.extend(dec.feed(raw[pos:pos + size]))
            pos += size
        got.extend(dec.feed(raw[pos:]))
        assert got == [payload1, payload2]

        multi = b"data: {\"a\":\n" + b"data:   1}\n\n"
        dec2 = SseDecoder(max_event_bytes=4096)
        assert dec2.feed(multi) == [{"a": 1}]
        with pytest.raises(SseProtocolError):
            dec2.feed(b"event: effect/http-api/stream/failure\ndata: {\"message\":\"boom\"}\n\n")
        with pytest.raises(ValueError):
            SseDecoder().feed(b"data: {not-json}\n\n")
        tiny = SseDecoder(max_event_bytes=128)
        with pytest.raises(ValueError):
            tiny.feed(b"data: " + b"x" * 300)

    def test_http_parser_bytewise_chunk_extensions_and_bad_chunk(self):
        ev = _ev("session.step.started", 1, sid="root")
        body = _frame(ev)
        raw_chunks = bytearray()
        parts = [body[:11], body[11:37], body[37:]]
        for part in parts:
            raw_chunks.extend(f"{len(part):x};ext=1\r\n".encode("ascii") + part + b"\r\n")
        raw_chunks.extend(b"0\r\n\r\n")
        wire = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n" + bytes(raw_chunks)
        parser = _HttpStreamParser()
        sse = SseDecoder()
        got = []
        for i in range(len(wire)):
            out = parser.feed(wire[i:i + 1])
            if out:
                got.extend(sse.feed(out))
        assert parser.headers_ready and parser.status == 200 and parser._done
        assert got == [ev]

        bad = _HttpStreamParser()
        with pytest.raises(SseProtocolError):
            bad.feed(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nZZZ\r\n")


class TestV2Mapper:
    def test_state_tool_sequence_replay_only_and_duplicates(self):
        mapper = OpenCodeStreamMapper()
        assert mapper.process(_ev("session.execution.started", 1)) == ("thinking", "")
        assert mapper.process(_ev("session.step.started", 2)) == ("working", "")
        assert mapper.process(_ev("session.reasoning.started", 3)) == ("thinking", "")
        assert mapper.process(_ev("session.tool.input.started", 4, name="bash", id="call-1")) == ("", "")
        called = _ev("session.tool.called", 5, id="call-1", input={"command": "ls"}, executed=False)
        assert mapper.process(called) == ("working", "bash")
        assert mapper.process(called) == ("", "")  # 同一 event id 重投
        assert mapper.process(_ev("session.step.ended", 6, finish="tool-calls", reason="tool-calls")) == ("", "")
        assert mapper.process(_ev("session.message.content.updated", 7, messageID="m1", content=[{"type": "tool"}])) == ("", "")
        assert mapper.process(_ev("session.text.delta", None)) == ("", "")
        assert mapper.process(_ev("session.reasoning.started", 4)) == ("", "")  # 乱序旧 durable seq
        assert mapper.process(_ev("session.execution.succeeded", 8)) == ("idle", "")
        if hasattr(mapper, "process_with_cause"):
            assert mapper.process_with_cause(_ev("session.execution.failed", 9, error={"message": "x"})) == ("idle", "", "turn_failed")
        else:
            assert mapper.process(_ev("session.execution.failed", 9, error={"message": "x"})) == ("error", "")
        assert mapper.process(_ev("session.execution.interrupted", 10, reason="user")) == ("idle", "")

    def test_multi_session_fold_and_deletion_tombstone(self):
        mapper = OpenCodeStreamMapper()
        assert mapper.process(_ev("session.step.started", 1, sid="a")) == ("working", "")
        assert mapper.process(_ev("session.execution.started", 1, sid="b")) == ("", "")
        assert mapper.process(_ev("session.execution.succeeded", 2, sid="a")) == ("thinking", "")
        assert mapper.process(_ev("session.reasoning.started", 2, sid="b")) == ("", "")
        assert mapper.process(_ev("session.execution.succeeded", 3, sid="b")) == ("idle", "")

        assert mapper.process(_ev("session.step.started", 1, sid="c")) == ("working", "")
        assert mapper.process(_ev("session.deleted", 2, sid="c")) == ("idle", "")
        assert mapper.process(_ev("session.execution.started", 3, sid="c")) == ("", "")

    def test_session_created_parent_marks_child_without_lookup(self):
        def forbidden_lookup(sid):
            raise AssertionError("explicit parentID must not need DB lookup")

        mapper = OpenCodeStreamMapper(subagent_lookup=forbidden_lookup)
        assert mapper.process(_ev("session.created", 1, sid="child", parentID="root")) == ("", "")
        assert mapper.process(_ev("session.reasoning.started", 2, sid="child")) == ("", "")
        assert mapper.process(_ev("session.tool.called", 3, sid="child", id="c", executed=False)) == ("", "")

    def test_session_v2_subagent_lookup_is_readonly_and_conservative(self, tmp_path):
        db_path = tmp_path / "opencode.db"
        db = sqlite3.connect(db_path)
        db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT)")
        db.executemany("INSERT INTO session_v2 (id, parent_id) VALUES (?, ?)", [("root", None), ("child", "root")])
        db.commit()
        db.close()
        before = db_path.read_bytes()

        mapper = OpenCodeStreamMapper(subagent_lookup=lambda sid: lookup_subagent(db_path, sid))
        assert mapper.process(_ev("session.reasoning.started", 1, sid="child")) == ("", "")
        assert mapper.process(_ev("session.tool.called", 2, sid="child", id="c1", executed=False)) == ("", "")
        assert mapper.process(_ev("session.execution.started", 1, sid="root")) == ("thinking", "")
        assert db_path.read_bytes() == before

        no_tables = tmp_path / "empty.db"
        sqlite3.connect(no_tables).close()
        assert lookup_subagent(no_tables, "child") is None

        mapper_missing_table = OpenCodeStreamMapper(subagent_lookup=lambda sid: lookup_subagent(tmp_path / "missing.db", sid))
        assert mapper_missing_table.process(_ev("session.reasoning.started", 1, sid="unknown")) == ("", "")  # 查库返回未知 None 时不写主会话状态


class TestStreamTransport:
    def test_authenticated_filtered_sse_drop_reconnect_and_idle_recovery(self, tmp_path):
        release_second = threading.Event()
        sent_first = threading.Event()

        def script1(handler):
            _sse_headers(handler)
            _send_chunk(handler, b": heartbeat\n\n")
            _send_chunk(handler, _frame({"id": "evt_conn", "type": "server.connected", "created": 1, "data": {"stream": "x"}}))
            _send_chunk(handler, _frame(_ev("session.execution.started", 1, eid="evt_s1")))
            _send_chunk(handler, _frame(_ev("session.step.started", 2, eid="evt_s2")))
            _send_chunk(handler, _frame(_ev("session.tool.input.started", 3, id="call-bash", name="bash", eid="evt_s3")))
            _send_chunk(handler, _frame(_ev("session.tool.called", 4, id="call-bash", input={}, executed=False, eid="evt_s4")))
            sent_first.set()

        def script2(handler):
            _sse_headers(handler)
            _send_chunk(handler, _frame(_ev("session.reasoning.started", 5, eid="evt_s5")))
            release_second.wait(10.0)

        service_file = tmp_path / "service.json"
        with _SseHarness([script1, script2]) as srv:
            _write_service(service_file, srv.port)
            states, tools = [], []
            bridge = OpenCodeStreamBridge(
                service_file, None,
                lambda state, tool: (states.append(state) if state else None, tools.append(tool) if tool else None),
                scan_interval_s=0.05, reconnect_delay_s=0.05, poll_timeout_s=0.05,
            )
            bridge.start()
            try:
                assert _wait_until(lambda: "thinking" in states and states[-1:] == ["thinking"] and states[:3] == ["thinking", "working", "idle"], 8.0)
                assert tools == ["bash"]
            finally:
                bridge.stop(timeout=2.0)
                release_second.set()

        assert sent_first.is_set() and bridge._thread is not None and not bridge._thread.is_alive()
        assert srv.non_get == []
        assert srv.requests, "expected SSE requests"
        query_types = parse_qs(urlsplit(srv.requests[0][0]).query).get("types", [])
        assert set(query_types) == set(OPENCODE_V2_EVENT_TYPES)
        assert "/api/event" == urlsplit(srv.requests[0][0]).path
        assert "session.text.delta" not in query_types
        assert "session.reasoning.delta" not in query_types
        assert "session.message.content.updated" not in query_types
        assert all(req[1] == "Basic " + base64.b64encode(b"opencode:s3cr3t").decode() for req in srv.requests)

    def test_service_file_appears_later_and_unauthorized_rotation(self, tmp_path):
        release = threading.Event()

        def script_ok(handler):
            _sse_headers(handler)
            _send_chunk(handler, _frame(_ev("session.step.started", 1, sid="root", eid="evt_root_1")))
            release.wait(10.0)

        service_file = tmp_path / "nested" / "service.json"
        with _SseHarness([script_ok], password="good-pw") as srv:
            emissions = []
            errors = []
            bridge = OpenCodeStreamBridge(
                service_file, None,
                lambda state, tool: emissions.append((state, tool)),
                on_error=lambda what, exc: errors.append(str(exc)),
                scan_interval_s=0.03, reconnect_delay_s=0.03, poll_timeout_s=0.05,
            )
            bridge.start()
            try:
                _write_service(service_file, srv.port, password="bad-pw")
                # 改写为正确密码（模拟凭据轮换/服务重启后发现新凭据）
                assert _wait_until(lambda: bool(errors), 5.0)
                _write_service(service_file, srv.port, password="good-pw")
                assert _wait_until(lambda: ("working", "") in emissions, 8.0)
                assert "bad-pw" not in "".join(errors) and "good-pw" not in "".join(errors)
            finally:
                bridge.stop(timeout=2.0)
                release.set()


class TestOpenCodeMonitorIntegration:
    def test_shared_worker_stop_event_stops_bridge_without_explicit_bridge_stop(self, tmp_path):
        external_stop = threading.Event()
        service_file = tmp_path / "service.json"  # 不存在：bridge 停在 scan 等待上
        bridge = OpenCodeStreamBridge(service_file, None, lambda s, t: None, stop_event=external_stop, scan_interval_s=5.0)
        bridge.start()
        assert bridge._thread is not None and bridge._thread.is_alive()
        external_stop.set()
        bridge.join(timeout=2.0)
        assert not bridge._thread.is_alive()

    def test_legacy_sqlite_and_manual_jsonl_still_work_without_stream_start(self, tmp_path):
        app = QApplication.instance() or QApplication([])
        assert app is not None
        db_path = tmp_path / "opencode.db"
        db = sqlite3.connect(db_path)
        db.execute("CREATE TABLE event (aggregate_id TEXT, seq INTEGER, type TEXT, data TEXT)")
        db.execute("CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT)")
        db.execute("INSERT INTO event VALUES ('s1', 1, 'session.created.1', '{}')")
        db.commit()
        db.close()

        service_file = tmp_path / "service.json"
        service_file.write_text('{"keep":"unchanged"}', encoding="utf-8")
        mon = OpenCodeMonitor(tmp_path / "cfg", db_path=db_path, service_file=service_file)
        states, tools = [], []
        mon.state_changed.connect(lambda _k, s: states.append(s), Qt.DirectConnection)
        mon.activity.connect(lambda _k, t: tools.append(t), Qt.DirectConnection)
        try:
            mon.events_dir.mkdir(parents=True, exist_ok=True)
            mon.events_file.touch()
            mon._poll()  # DB backfill + JSONL backfill
            assert states == []
            db = sqlite3.connect(db_path)
            db.execute("INSERT INTO event VALUES ('s1', 2, 'message.updated.1', '{\"info\":{\"role\":\"user\"}}')")
            db.execute("INSERT INTO event VALUES ('s1', 3, 'message.part.updated.1', '{\"part\":{\"type\":\"step-start\"}}')")
            db.commit()
            db.close()
            mon._poll()
            assert states == ["thinking", "working"]
            with mon.events_file.open("a", encoding="utf-8") as fh:
                fh.write('{"state":"working","tool":"bash"}\n{"state":"idle"}\n')
            mon._poll()
            assert states == ["thinking", "working", "working", "idle"]
            assert tools == ["bash"]
            assert mon._stream_bridge is None
            assert service_file.read_text(encoding="utf-8") == '{"keep":"unchanged"}'
        finally:
            mon.stop()

    def test_subagent_filter_over_real_sse_and_stop_with_idle_open_stream(self, tmp_path, monkeypatch):
        opencode_cfg_root = tmp_path / "opencode-config-home"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(opencode_cfg_root))
        app = QApplication.instance() or QApplication([])
        assert app is not None
        hold = threading.Event()
        connected = threading.Event()

        def script(handler):
            _sse_headers(handler)
            _send_chunk(handler, _frame(_ev("session.reasoning.started", 1, sid="child", eid="evt_c1")))
            _send_chunk(handler, _frame(_ev("session.tool.input.started", 2, sid="child", id="c1", name="bash", eid="evt_c2")))
            _send_chunk(handler, _frame(_ev("session.tool.called", 3, sid="child", id="c1", executed=False, eid="evt_c3")))
            _send_chunk(handler, _frame(_ev("session.reasoning.started", 1, sid="root", eid="evt_r1")))
            connected.set()
            hold.wait(10.0)

        db_path = tmp_path / "opencode.db"
        db = sqlite3.connect(db_path)
        db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT)")
        db.executemany("INSERT INTO session_v2 (id, parent_id) VALUES (?, ?)", [("root", None), ("child", "root")])
        db.commit()
        db.close()
        service_file = tmp_path / "service.json"

        with _SseHarness([script]) as srv:
            _write_service(service_file, srv.port)
            cfg_dir = tmp_path / "cfg"
            mon = OpenCodeMonitor(cfg_dir, db_path=db_path, service_file=service_file)
            states, tools = [], []
            mon.state_changed.connect(lambda _k, s: states.append(s), Qt.DirectConnection)
            mon.activity.connect(lambda _k, t: tools.append(t), Qt.DirectConnection)
            try:
                assert mon.start() is True
                bridge = mon._stream_bridge
                assert bridge is not None
                assert _wait_until(lambda: connected.is_set() and states == ["thinking"], 8.0)
                assert tools == []
                t0 = time.monotonic()
                mon.stop()
                elapsed = time.monotonic() - t0
                assert elapsed < 2.5, f"idle SSE connection blocked stop for {elapsed:.2f}s"
                assert mon._worker is not None and not mon._worker.is_alive()
                assert bridge._thread is not None and not bridge._thread.is_alive()
            finally:
                hold.set()
                mon.stop()
            assert not (opencode_cfg_root / "opencode").exists()
            assert all(r[0].startswith("/api/event") for r in srv.requests)
