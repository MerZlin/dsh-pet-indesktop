# -*- coding: utf-8 -*-
"""OpenCode v2 官方公共 SSE 事件流（``GET /api/event``）适配层。

只读订阅托管 service 的实时事件流，不安装插件、不改 OpenCode 配置或权限、不拉起进程。
兼容旧的 ``event`` 表轮询与 ``agent-events/opencode.jsonl`` 通道。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import socket
import sqlite3
import ssl
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlencode, urlsplit

log = logging.getLogger("dsh-pet-standalone")

# 仅订阅有明确生命周期/工具语义的事件：排除 text/reasoning delta、tool.progress 等高频流碎片，
# 也排除 Replay-only 的 session.message.content.updated（历史回放不能驱动忙碌态）。
OPENCODE_V2_EVENT_TYPES: tuple[str, ...] = (
    "session.created",
    "session.deleted",
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
    "session.step.started",
    "session.text.started",
    "session.reasoning.started",
    "session.tool.input.started",
    "session.tool.called",
)

_MAX_SSE_EVENT_BYTES = 16 * 1024 * 1024
_STATE_PRIORITY = {"idle": 0, "error": 1, "thinking": 2, "working": 3}
_BUSY_STATES = ("thinking", "working")
_SEEN_IDS_MAX = 4096
_LAST_SEQ_MAX = 1024
_SESSION_CACHE_MAX = 4096
_SESSION_STATES_MAX = 256
_TOOL_NAMES_MAX = 1024
_DELETED_MAX = 1024
_RECONCILE_MAX_SESSIONS = 16
_CONNECT_BUDGET_S = 1.2
_NON_MANAGED_GRACE_S = 15.0
_NON_MANAGED_FRESH_S = 120.0
_FAILURE_EVENT_NAME = "effect/http-api/stream/failure"


class SseProtocolError(ValueError):
    """服务端 SSE 帧违反契约或显式报告流失败。"""


@dataclass(frozen=True)
class ServiceEndpoint:
    scheme: str
    host: str
    port: int
    password: str = ""
    base_path: str = ""

    def event_target(self, event_types: tuple[str, ...] = OPENCODE_V2_EVENT_TYPES) -> str:
        query = urlencode([("types", item) for item in event_types])
        return f"{self.base_path}/api/event?{query}"


def default_service_file(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    env = os.environ if environ is None else environ
    state_home = env.get("XDG_STATE_HOME") or ""
    base = Path(state_home) if state_home else (Path(home) if home is not None else Path.home()) / ".local" / "state"
    return base / "opencode" / "service.json"


def read_service_endpoint(service_file: Path) -> ServiceEndpoint | None:
    """读取托管 service 的官方发现文件；仅接受本机回环 HTTP(S) 地址。"""
    try:
        raw = json.loads(Path(service_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = raw.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    version = raw.get("version")
    if version is not None and (not isinstance(version, str) or not version.startswith("2.")):
        return None
    password = raw.get("password")
    if password is None:
        password = ""
    if not isinstance(password, str):
        return None
    url = raw.get("url")
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname or ""
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1" if host == "0.0.0.0" else "::1"
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host).is_loopback:
                return None
        except ValueError:
            return None
    base_path = parsed.path.rstrip("/") if parsed.path and parsed.path != "/" else ""
    return ServiceEndpoint(parsed.scheme, host, int(port), password, base_path)


def default_opencode_db_path(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """与上游 ``databasePath`` 对齐：``OPENCODE_DB`` > ``XDG_DATA_HOME/opencode`` > ``~/.local/share/opencode``。"""
    env = os.environ if environ is None else environ
    data_home = env.get("XDG_DATA_HOME") or ""
    home_base = Path(home) if home is not None else Path.home()
    app_data = (Path(data_home) if data_home else home_base / ".local" / "share") / "opencode"
    custom = env.get("OPENCODE_DB") or ""
    if custom:
        p = Path(custom)
        if custom == ":memory:" or p.is_absolute():
            return p
        return app_data / p
    return app_data / "opencode.db"


def lookup_subagent(db_path: Path | None, session_id: str) -> bool | None:
    """只读查会话 ``parent_id``：确认主/子会话返回 bool，查询失败或两表均无此行返回 ``None``（未知）。

    ``session_v2`` 无该 id 行时回退旧 ``session`` 表，不能当作已确认主会话。
    """
    if db_path is None:
        return None
    path = Path(db_path)
    if not path.is_file():
        return None
    uri = path.resolve().as_uri() + "?mode=ro"
    db = None
    try:
        db = sqlite3.connect(uri, uri=True, timeout=0.2)
        for table in ("session_v2", "session"):
            try:
                row = db.execute(f"SELECT parent_id FROM {table} WHERE id = ? LIMIT 1", (session_id,)).fetchone()
            except sqlite3.Error:
                continue
            if row is not None:
                return row[0] is not None
    except (sqlite3.Error, OSError):
        return None
    finally:
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass
    return None


def lookup_session_runtime(db_path: Path | None, session_ids: list[str]) -> dict[str, tuple[bool, str, bool]] | None:
    """只读批量校准会话运行态，供易失 SSE 断流重连后消除断连窗口盲区（不走网络、有 0.2s 上界）。

    返回 ``sid -> (running, idle_outcome, is_child)``；``running`` 采用上游
    ``time_busy > coalesce(time_idle, -1)`` 口径。库/表不可读时返回 ``None``（未知）。
    """
    ids = list(dict.fromkeys(session_ids))[:_RECONCILE_MAX_SESSIONS]
    if not ids or db_path is None or not Path(db_path).is_file():
        return None
    path = Path(db_path)
    marks = ",".join("?" for _ in ids)
    db = None
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        rows = db.execute(
            f"SELECT id, parent_id, time_busy, time_idle, idle_outcome FROM session_v2 WHERE id IN ({marks})",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass
    out: dict[str, tuple[bool, str, bool]] = {}
    for sid, parent_id, busy, idle, outcome in rows:
        has_busy = isinstance(busy, (int, float)) and not isinstance(busy, bool)
        has_idle = isinstance(idle, (int, float)) and not isinstance(idle, bool)
        running = bool(has_busy and busy > (idle if has_idle else -1))
        out[str(sid)] = (running, str(outcome or ""), parent_id is not None)
    return out


def _bounded_put(mapping: OrderedDict, key: Any, value: Any, cap: int) -> None:
    mapping[key] = value
    mapping.move_to_end(key)
    while len(mapping) > cap:
        mapping.popitem(last=False)


class SseDecoder:
    """增量字节 SSE 解码器：按空行派发、支持多行 data、忽略注释，帧大小有界。"""

    def __init__(self, max_event_bytes: int = _MAX_SSE_EVENT_BYTES) -> None:
        self.max_event_bytes = int(max_event_bytes)
        self._buf = bytearray()
        self._data_lines: list[bytes] = []
        self._event_name = ""
        self._block_bytes = 0

    def feed(self, chunk: bytes) -> list[dict]:
        self._buf.extend(chunk)
        out: list[dict] = []
        while True:
            idx = self._buf.find(b"\n")
            if idx < 0:
                break
            line = bytes(self._buf[:idx])
            del self._buf[:idx + 1]
            if line.endswith(b"\r"):
                line = line[:-1]
            self._block_bytes += len(line) + 1
            if self._block_bytes > self.max_event_bytes:
                raise SseProtocolError("SSE event exceeds size limit")
            self._consume_line(line, out)
        if len(self._buf) + self._block_bytes > self.max_event_bytes:
            raise SseProtocolError("SSE event exceeds size limit")
        return out

    def _consume_line(self, line: bytes, out: list[dict]) -> None:
        if not line:
            self._dispatch(out)
            return
        if line.startswith(b":"):
            return
        field, sep, value = line.partition(b":")
        if sep:
            value = value.lstrip(b" \t")
        if field == b"data":
            self._data_lines.append(value)
        elif field == b"event":
            self._event_name = value.decode("utf-8", "replace")

    def _dispatch(self, out: list[dict]) -> None:
        data = b"\n".join(self._data_lines)
        name = self._event_name
        self._data_lines = []
        self._event_name = ""
        self._block_bytes = 0
        if not data:
            return
        if name == _FAILURE_EVENT_NAME:
            raise SseProtocolError("SSE stream reported a failure event")
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SseProtocolError("malformed SSE JSON payload") from exc
        if isinstance(parsed, dict):
            out.append(parsed)


class OpenCodeStreamMapper:
    """把 v2 公共事件映射为统一状态/工具与生命周期 cause，按会话折叠活跃态、去重与抗乱序。

    ``process_with_cause`` 返回 ``(state, tool, cause)``；``process`` 保留 2 元组兼容视图。
    ``cause`` 取值：``""`` 普通状态、``"turn_succeeded"`` 经验证的成功完成、``"interrupted"``
    非成功中止/删除、``"stream_disconnected"`` 易失流断流不确定、``"turn_failed"`` 终态失败。
    终态会话不留在活跃 ``_states`` 中参与后续折叠。
    """

    def __init__(self, subagent_lookup: Callable[[str], bool | None] | None = None) -> None:
        self._subagent_lookup = subagent_lookup
        self._seen_ids: OrderedDict[str, None] = OrderedDict()
        self._last_seq: OrderedDict[str, int] = OrderedDict()
        self._is_child: OrderedDict[str, bool] = OrderedDict()
        self._deleted: OrderedDict[str, None] = OrderedDict()
        self._states: OrderedDict[str, str] = OrderedDict()
        self._tool_names: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._pending_reconcile: list[str] = []
        self._last_aggregate = ""

    def process(self, event: dict) -> tuple[str, str]:
        state, tool, _cause = self.process_with_cause(event)
        return (state, tool)

    def process_with_cause(self, event: dict) -> tuple[str, str, str]:
        if not isinstance(event, dict):
            return ("", "", "")
        etype = event.get("type")
        eid = event.get("id")
        if not isinstance(etype, str) or not isinstance(eid, str) or not eid or etype == "server.connected":
            return ("", "", "")
        if eid in self._seen_ids:
            return ("", "", "")
        _bounded_put(self._seen_ids, eid, None, _SEEN_IDS_MAX)
        if not etype.startswith("session."):
            return ("", "", "")
        data = event.get("data")
        if not isinstance(data, dict):
            return ("", "", "")
        sid = data.get("sessionID")
        if not isinstance(sid, str) or not sid or sid in self._deleted:
            return ("", "", "")

        if etype == "session.created":
            parent_id = data.get("parentID")
            child = isinstance(parent_id, str) and bool(parent_id)
            _bounded_put(self._is_child, sid, child, _SESSION_CACHE_MAX)
            if child:
                return self._filter_child_session(sid)
        else:
            cached_child = self._is_child.get(sid)
            if cached_child:
                return self._filter_child_session(sid)
            if cached_child is None and self._subagent_lookup is not None:
                try:
                    looked = self._subagent_lookup(sid)
                except Exception:
                    looked = None
                # 归属未知：不写 _states、不发主会话状态/工具、不写缓存；下一边界事件再查。
                if looked is None:
                    return ("", "", "")
                _bounded_put(self._is_child, sid, bool(looked), _SESSION_CACHE_MAX)
                if looked:
                    return self._filter_child_session(sid)

        durable = event.get("durable")
        if isinstance(durable, dict):
            aggregate_id = durable.get("aggregateID")
            if aggregate_id is not None and aggregate_id != sid:
                return ("", "", "")
            seq = durable.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                prev_seq = self._last_seq.get(sid)
                if prev_seq is not None and seq <= prev_seq:
                    return ("", "", "")
                _bounded_put(self._last_seq, sid, seq, _LAST_SEQ_MAX)

        if etype == "session.deleted":
            _bounded_put(self._deleted, sid, None, _DELETED_MAX)
            self._states.pop(sid, None)
            self._drop_session_tools(sid)
            return self._terminal_aggregate(("idle", "", "interrupted"))

        if etype in ("session.execution.succeeded", "session.execution.interrupted", "session.execution.failed"):
            self._states.pop(sid, None)
            self._drop_session_tools(sid)
            if etype == "session.execution.succeeded":
                return self._terminal_aggregate(("idle", "", "turn_succeeded"))
            if etype == "session.execution.failed":
                return self._terminal_aggregate(("idle", "", "turn_failed"))
            return self._terminal_aggregate(("idle", "", "interrupted"))

        tool = ""
        if etype == "session.tool.input.started":
            call_id = data.get("id")
            name = str(data.get("name") or "").strip()
            if isinstance(call_id, str) and call_id and name:
                _bounded_put(self._tool_names, (sid, call_id), name, _TOOL_NAMES_MAX)
            return ("", "", "")
        if etype == "session.tool.called":
            state = "working"
            call_id = data.get("id")
            key = (sid, str(call_id or ""))
            tool = self._tool_names.pop(key, "")
            if not tool:
                tool = str(data.get("name") or "").strip()
        else:
            state = {
                "session.created": "idle",
                "session.execution.started": "thinking",
                "session.step.started": "working",
                "session.text.started": "working",
                "session.reasoning.started": "thinking",
            }.get(etype, "")
        if not state:
            return ("", tool, "")
        _bounded_put(self._states, sid, state, _SESSION_STATES_MAX)
        agg = self._aggregate_now()
        prev_agg = self._last_aggregate
        self._last_aggregate = agg
        return (agg if agg != prev_agg else "", tool, "")

    def active_busy_sessions(self) -> list[str]:
        return [sid for sid, state in self._states.items() if state in _BUSY_STATES]

    def pending_reconcile_sessions(self) -> list[str]:
        return list(self._pending_reconcile)

    def handle_disconnect(self) -> tuple[str, str, str]:
        """易失流断流：记录活跃会话待重连校准，回报非成功 ``idle``（绝不触发成功确认）。"""
        self._pending_reconcile = self.active_busy_sessions()[-_RECONCILE_MAX_SESSIONS:]
        had_busy = bool(self._pending_reconcile)
        self._states.clear()
        self._tool_names.clear()
        self._last_aggregate = ""
        return ("idle", "", "stream_disconnected") if had_busy else ("", "", "")

    def apply_reconcile(self, rows: dict[str, tuple[bool, str, bool]] | None) -> tuple[str, str, str]:
        """按官方 ``session_v2`` 真实状态消除断连窗口：仍跑→忙态、成功→真实完成、其余→非成功。"""
        pending = list(self._pending_reconcile)
        self._pending_reconcile = []
        if not pending:
            return ("", "", "")
        saw_success = saw_failure = saw_uncertain = False
        for sid in pending:
            entry = rows.get(sid) if rows is not None else None
            if entry is None:
                saw_uncertain = True
                continue
            running, outcome, is_child = entry
            if is_child:
                continue
            if running:
                _bounded_put(self._states, sid, "thinking", _SESSION_STATES_MAX)
            elif outcome == "succeeded":
                saw_success = True
            elif outcome == "failed":
                saw_failure = True
            else:
                saw_uncertain = True
        agg = self._aggregate_now()
        if agg in _BUSY_STATES:
            self._last_aggregate = agg
            return (agg, "", "turn_failed") if saw_failure else (agg, "", "")
        self._last_aggregate = "idle"
        if saw_failure:
            return ("idle", "", "turn_failed")
        if saw_success and not saw_uncertain:
            return ("idle", "", "turn_succeeded")
        return ("idle", "", "stream_disconnected")

    def _terminal_aggregate(self, fallback: tuple[str, str, str]) -> tuple[str, str, str]:
        agg = self._aggregate_now()
        if agg in _BUSY_STATES:
            self._last_aggregate = agg
            return (agg, "", "turn_failed") if fallback[2] == "turn_failed" else (agg, "", "")
        self._last_aggregate = "idle"
        return fallback

    def _aggregate_now(self) -> str:
        if not self._states:
            return "idle"
        return max(self._states.values(), key=lambda item: _STATE_PRIORITY.get(item, 0))

    def _filter_child_session(self, sid: str) -> tuple[str, str, str]:
        """确认是子会话：清掉可能残留的状态/工具/待校准记录；若清了残留则按新聚合收口。"""
        had_state = sid in self._states
        self._states.pop(sid, None)
        self._drop_session_tools(sid)
        if self._pending_reconcile:
            self._pending_reconcile = [s for s in self._pending_reconcile if s != sid]
        if not had_state:
            return ("", "", "")
        prev_agg = self._last_aggregate
        agg = self._aggregate_now()
        self._last_aggregate = agg
        if agg == prev_agg:
            return ("", "", "")
        return (agg, "", "") if agg in _BUSY_STATES else ("idle", "", "interrupted")

    def _drop_session_tools(self, sid: str) -> None:
        stale = [key for key in self._tool_names if key[0] == sid]
        for key in stale:
            self._tool_names.pop(key, None)


class _HttpStreamParser:
    """最小 HTTP/1.x 响应解析：只服务 SSE 订阅，支持 chunked、Content-Length 与 EOF 收尾。"""

    _MAX_HEADERS = 65536

    def __init__(self) -> None:
        self.headers_ready = False
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self._buf = bytearray()
        self._mode = "identity"
        self._remaining = 0
        self._chunk_left: int | None = None
        self._after_chunk_data = False
        self._done = False

    def feed(self, data: bytes) -> bytes:
        self._buf.extend(data)
        out = bytearray()
        if not self.headers_ready:
            idx = self._buf.find(b"\r\n\r\n")
            if idx < 0:
                if len(self._buf) > self._MAX_HEADERS:
                    raise SseProtocolError("HTTP response headers too large")
                return b""
            self._parse_headers(bytes(self._buf[:idx]))
            del self._buf[:idx + 4]
            self.headers_ready = True
        if self._done:
            self._buf.clear()
            return b""
        if self._mode == "chunked":
            out.extend(self._read_chunks())
        else:
            take = len(self._buf) if self._mode == "identity" else min(self._remaining, len(self._buf))
            if take:
                out.extend(self._buf[:take])
                del self._buf[:take]
            if self._mode == "length":
                self._remaining -= take
                if self._remaining == 0:
                    self._done = True
        if len(self._buf) > _MAX_SSE_EVENT_BYTES:
            raise SseProtocolError("HTTP response buffer exceeded limit")
        return bytes(out)

    def _parse_headers(self, block: bytes) -> None:
        lines = block.split(b"\r\n")
        parts = lines[0].split(b" ")
        if len(parts) < 2 or not parts[1].isdigit():
            raise SseProtocolError("malformed HTTP status line")
        self.status = int(parts[1])
        for line in lines[1:]:
            name, sep, value = line.partition(b":")
            if sep:
                self.headers[name.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()
        te = self.headers.get("transfer-encoding", "").lower()
        if "chunked" in te:
            self._mode = "chunked"
        elif "content-length" in self.headers:
            self._mode = "length"
            try:
                self._remaining = int(self.headers["content-length"])
            except ValueError as exc:
                raise SseProtocolError("invalid Content-Length") from exc
        else:
            self._mode = "identity"

    def _read_chunks(self) -> bytearray:
        out = bytearray()
        while not self._done:
            if self._after_chunk_data:
                if len(self._buf) < 2:
                    break
                if bytes(self._buf[:2]) != b"\r\n":
                    raise SseProtocolError("missing CRLF after HTTP chunk")
                del self._buf[:2]
                self._after_chunk_data = False
                self._chunk_left = None
            if self._chunk_left is None:
                idx = self._buf.find(b"\r\n")
                if idx < 0:
                    if len(self._buf) > self._MAX_HEADERS:
                        raise SseProtocolError("HTTP chunk size line too long")
                    break
                line = bytes(self._buf[:idx]).split(b";", 1)[0].strip()
                del self._buf[:idx + 2]
                try:
                    size = int(line, 16)
                except ValueError as exc:
                    raise SseProtocolError("invalid HTTP chunk size") from exc
                if size < 0:
                    raise SseProtocolError("negative HTTP chunk size")
                if size == 0:
                    self._done = True
                    self._buf.clear()
                    break
                self._chunk_left = size
            if self._chunk_left:
                take = min(self._chunk_left, len(self._buf))
                if take == 0:
                    break
                out.extend(self._buf[:take])
                del self._buf[:take]
                self._chunk_left -= take
                if self._chunk_left == 0:
                    self._after_chunk_data = True
        return out


def emit_opencode_stream_event(monitor: Any, state: str, tool: str, cause: str, gen: int) -> None:
    """把 bridge 产出的状态/工具/cause 经监视器既有 Qt 信号发出（带代次与运行闸）。"""
    if gen != monitor._emit_gen or not monitor._running:
        return
    if cause == "turn_failed":
        monitor._emit(monitor.execution_failed, (monitor.agent_key, {"source": "opencode_sse", "gen": gen}))
    if state:
        monitor._emit_state(state, gen, cause=cause)
    if tool:
        monitor._emit_tool(tool, gen)


class OpenCodeStreamBridge:
    """后台线程消费 ``/api/event``；无 makefile 阻塞锁，停止最迟一个轮询/建连预算内退出。"""

    def __init__(
        self,
        service_file: Path,
        db_path: Path | None,
        emit: Callable[[str, str], None],
        on_error: Callable[[str, BaseException | None], None] | None = None,
        *,
        scan_interval_s: float = 2.0,
        reconnect_delay_s: float = 1.0,
        poll_timeout_s: float = 0.5,
        connect_timeout_s: float = _CONNECT_BUDGET_S,
        max_backoff_s: float = 15.0,
        stop_event: threading.Event | None = None,
        non_managed_grace_s: float = _NON_MANAGED_GRACE_S,
        activity_recheck_s: float = 5.0,
        emit_cause: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.service_file = Path(service_file)
        self.db_path = Path(db_path) if db_path is not None else None
        self.emit = emit
        self.on_error = on_error
        self.scan_interval_s = float(scan_interval_s)
        self.reconnect_delay_s = float(reconnect_delay_s)
        self.poll_timeout_s = max(0.05, float(poll_timeout_s))
        self.connect_timeout_s = min(1.5, max(0.05, float(connect_timeout_s)))
        self.max_backoff_s = float(max_backoff_s)
        self.non_managed_grace_s = max(0.0, float(non_managed_grace_s))
        self.activity_recheck_s = max(0.05, float(activity_recheck_s))
        self.status = "starting"
        self._emit_cause = emit_cause
        self._non_managed_warned = False
        self._next_activity_check_at = 0.0
        self._reconcile_warned = False
        self._stop = stop_event if stop_event is not None else threading.Event()
        self._thread: threading.Thread | None = None
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | ssl.SSLSocket | None = None
        self._mapper = OpenCodeStreamMapper(
            subagent_lookup=(lambda sid: lookup_subagent(self.db_path, sid)) if self.db_path is not None else None,
        )

    @classmethod
    def for_monitor(cls, service_file: Path, db_path: Path | None, monitor: Any, gen: int) -> OpenCodeStreamBridge:
        def _emit(state: str, tool: str, cause: str) -> None:
            emit_opencode_stream_event(monitor, state, tool, cause, gen)

        return cls(
            service_file, db_path, lambda state, tool: _emit(state, tool, ""),
            on_error=monitor._note_read_error, stop_event=monitor._worker_stop, emit_cause=_emit,
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="agent-monitor-opencode-sse")
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()
        self.status = "stopped"
        self._close_socket()

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    def stop(self, timeout: float | None = None) -> None:
        self.request_stop()
        self.join(timeout)

    def _has_v2_db_activity(self) -> bool:
        """只认近期新鲜的会话活动证据（``time_updated``/``time_busy``），历史旧行不算。"""
        if self.db_path is None or not self.db_path.is_file():
            return False
        now_ms = int(time.time() * 1000)
        min_ts = now_ms - int(_NON_MANAGED_FRESH_S * 1000)
        max_ts = now_ms + 60_000
        db = None
        try:
            db = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
            row = db.execute("SELECT COALESCE(MAX(time_updated), 0), COALESCE(MAX(time_busy), 0) FROM session_v2").fetchone()
            if not row:
                return False
            latest = max(int(row[0] or 0), int(row[1] or 0))
            return min_ts <= latest <= max_ts
        except (sqlite3.Error, TypeError, ValueError):
            return False
        finally:
            if db is not None:
                try:
                    db.close()
                except sqlite3.Error:
                    pass

    def _run(self) -> None:
        delay = self.reconnect_delay_s
        missing_since: float | None = None
        while not self._stop.is_set():
            endpoint = read_service_endpoint(self.service_file)
            if endpoint is None:
                now = time.monotonic()
                if missing_since is None:
                    missing_since = now
                if self._non_managed_warned:
                    self.status = "unsupported_non_managed"
                else:
                    self.status = "no_service_json"
                    if now - missing_since >= self.non_managed_grace_s and now >= self._next_activity_check_at:
                        self._next_activity_check_at = now + self.activity_recheck_s
                        if self._has_v2_db_activity() and not self._stop.is_set():
                            self._non_managed_warned = True
                            self.status = "unsupported_non_managed"
                            if self.on_error is not None:
                                self.on_error(
                                    "OpenCode 未找到托管 service.json：当前可能是非托管模式（如 opencode run / --standalone / service.disabled），"
                                    "官方 SSE 未覆盖且 v2 默认不写 event 表；请改用托管服务或手工 agent-events/opencode.jsonl",
                                    None,
                                )
                self._stop.wait(self.scan_interval_s)
                continue
            # 托管 service.json 出现：开启新的监测 episode，复位缺失诊断闩锁与活动查询节流
            missing_since = None
            self._non_managed_warned = False
            self._next_activity_check_at = 0.0
            self.status = "connecting"
            started = time.monotonic()
            try:
                self._consume(endpoint)
            except Exception as exc:
                if not self._stop.is_set() and self.on_error is not None:
                    self.on_error("OpenCode SSE 事件流读取失败", exc)
            finally:
                self._close_socket()
                if self._stop.is_set():
                    self.status = "stopped"
                else:
                    self.status = "backoff"
                    state, tool, cause = self._mapper.handle_disconnect()
                    if (state or tool or cause) and not self._stop.is_set():
                        self._publish(state, tool, cause)
            if self._stop.is_set():
                break
            elapsed = time.monotonic() - started
            if elapsed >= 10.0:
                delay = self.reconnect_delay_s
            self._stop.wait(delay)
            delay = min(self.max_backoff_s, max(self.reconnect_delay_s, delay * 2.0))

    def _open_socket(self, endpoint: ServiceEndpoint) -> socket.socket | ssl.SSLSocket:
        deadline = time.monotonic() + self.connect_timeout_s

        def remaining() -> float:
            if self._stop.is_set():
                raise OSError("OpenCode SSE 建连被停止取消")
            rem = deadline - time.monotonic()
            if rem <= 0.02:
                raise TimeoutError("OpenCode SSE connect/TLS/send 超出建连预算")
            return rem

        sock: socket.socket | ssl.SSLSocket | None = None
        try:
            raw = socket.create_connection((endpoint.host, endpoint.port), timeout=remaining())
            sock = raw
            with self._sock_lock:
                if self._stop.is_set():
                    raise OSError("OpenCode SSE 建连被停止取消")
                self._sock = raw
            raw.settimeout(remaining())
            if endpoint.scheme == "https":
                sock = ssl.create_default_context().wrap_socket(raw, server_hostname=endpoint.host)
                with self._sock_lock:
                    self._sock = sock
            sock.settimeout(remaining())
            host_header = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
            lines = [
                f"GET {endpoint.event_target()} HTTP/1.1",
                f"Host: {host_header}:{endpoint.port}",
                "Accept: text/event-stream",
                "Cache-Control: no-cache",
                "Connection: close",
            ]
            if endpoint.password:
                token = base64.b64encode(f"opencode:{endpoint.password}".encode("utf-8")).decode("ascii")
                lines.append("Authorization: Basic " + token)
            request = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
            sock.sendall(request)
            sock.settimeout(self.poll_timeout_s)
            return sock
        except Exception:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            raise

    def _reconcile_disconnected(self) -> None:
        rows = lookup_session_runtime(self.db_path, self._mapper.pending_reconcile_sessions())
        if rows is None and not self._reconcile_warned and not self._stop.is_set():
            self._reconcile_warned = True
            if self.on_error is not None:
                self.on_error("OpenCode 断流重连后读取 session_v2 状态校准失败，暂按非成功待机处理（不回放历史）", None)
        state, tool, cause = self._mapper.apply_reconcile(rows)
        if state or tool or cause:
            self._publish(state, tool, cause)

    def _publish(self, state: str, tool: str, cause: str = "") -> None:
        if self._emit_cause is not None:
            self._emit_cause(state, tool, cause)
        elif state or tool:
            self.emit(state, tool)

    def _consume(self, endpoint: ServiceEndpoint) -> None:
        sock = self._open_socket(endpoint)
        with self._sock_lock:
            if self._stop.is_set():
                sock.close()
                return
            self._sock = sock
        parser = _HttpStreamParser()
        decoder = SseDecoder()
        checked_headers = False
        try:
            while not self._stop.is_set():
                try:
                    data = sock.recv(65536)
                except (TimeoutError, ssl.SSLWantReadError):
                    continue
                if not data:
                    if not checked_headers:
                        raise SseProtocolError("OpenCode SSE connection closed before headers")
                    return
                body = parser.feed(data)
                if not checked_headers and parser.headers_ready:
                    if parser.status != 200:
                        raise SseProtocolError(f"OpenCode SSE HTTP status {parser.status}")
                    if "text/event-stream" not in parser.headers.get("content-type", "").lower():
                        raise SseProtocolError("OpenCode SSE response is not text/event-stream")
                    checked_headers = True
                    self.status = "connected"
                if not body:
                    continue
                for event in decoder.feed(body):
                    if self._stop.is_set():
                        return
                    if isinstance(event, dict) and event.get("type") == "server.connected" and self._mapper.pending_reconcile_sessions():
                        self._reconcile_disconnected()
                    state, tool, cause = self._mapper.process_with_cause(event)
                    if (state or tool or cause) and not self._stop.is_set():
                        self._publish(state, tool, cause)
        finally:
            self._close_socket()

    def _close_socket(self) -> None:
        with self._sock_lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                log.debug("关闭 OpenCode SSE socket 异常", exc_info=True)
