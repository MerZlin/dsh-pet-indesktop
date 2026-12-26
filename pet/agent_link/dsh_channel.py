# -*- coding: utf-8 -*-
"""DSH v2 可选外部后端的**只读投影客户端**（契约 `contracts/external-agent-backend.md`）。

它是什么
========
作者线 v2 的 ``channel.js`` 在 DSH 进程里起了一条回环 HTTP+SSE，让桌宠能当 DSH
的另一个客户端（提示词、事件流、审批、历史）。本模块是那条通道的 Python 半边：
发现端点 → 只读订阅 → 投影成桌宠可展示的记录。

它**不是什么**（边界比功能重要）
==============================
- **不替换**旧只读状态桥。旧桥（``dsh-{pid}.jsonl``）仍是桌面动画/提醒的状态源；
  外部 DSH 拥有自己的 session/审批/执行事实，本模块只读，不写本地权威。
- **不写本地 assistant 会话库**：外部正文只进 ``dsh-external`` 命名空间的内存投影
  （有界、不落盘），因此既不污染本地对话历史，也不产生第二份明文正文。
- **不改变本地权限**：外部审批卡只回 DSH；本模块没有任何写本地权限决定的路径
  （结构闸在 ``tests/test_agent_link_dsh_channel.py``）。
- **不自动重发**：断连后「发出去但不知道结果」的回合记 ``outcome_unknown``，必须显式
  确认才允许再发一次（未知副作用不得被重放）。

鉴权与文件布局（每 profile 一套，天然隔离）
==========================================
``<profile>/.dsh-pet-channel.json``      桌宠侧写的启用配置（**不含 token**，本模块唯一写点）
``<profile>/.dsh-pet-channel.info.json`` 通道启动后写的运行时事实（含 token，退出即删）
``<profile>/.dsh-pet-channel.state.json`` 通道自己的会话/计数（不含 token）
``<profile>/.dsh-pet-channel.status.json`` 最近一次监听结论（失败原因在这里）

token 只进请求头（``x-pet-token``），不进 URL、日志、异常文本、事件、投影与 state。
"不写启用文件 ⇒ 通道不监听" 是**结构性**的：没有本模块就没有端点。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .. import config_write_lock as cwl

log = logging.getLogger("dsh-pet-standalone")

#: 每 profile 的四个文件（与 ``integrations/dsh-pet-bridge/channel.js`` 逐字一致）。
CONFIG_NAME = ".dsh-pet-channel.json"
INFO_NAME = ".dsh-pet-channel.info.json"
STATE_NAME = ".dsh-pet-channel.state.json"
STATUS_NAME = ".dsh-pet-channel.status.json"

#: 只连回环。作者线客户端也这么判（``petcore/net/dsh.py``），照抄口径不放松。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: 允许出现在配置里的权限档位。``danger-full-access`` 不在其中：通道不得把 DSH
#: 的权限档位抬到比 profile 默认更宽。
ALLOWED_SANDBOX = frozenset({"", "read-only", "workspace-write"})

#: 投影命名空间：外部正文只落这里，绝不进本地 assistant 会话库。
PROJECTION_NAMESPACE = "dsh-external"

#: 一次响应的读取上界（``/pet/history`` 最多 200 条，正文已按通道侧裁剪）。
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
#: SSE 单帧上界：通道侧正文上限 8000 字，留足余量仍要封顶（防对端失控）。
_MAX_SSE_LINE_BYTES = 256 * 1024


class ChannelError(RuntimeError):
    """稳定 ``reason``；``detail`` 只装**非敏感**诊断（绝不装 token）。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = str(reason or "network")
        self.detail = str(detail or "")[:200]
        #: 只把 reason 交给父类：异常文本、日志、UI 错误框都拿不到 token。
        super().__init__(self.reason)

    def __repr__(self) -> str:  # 默认 repr 会把 args 打出来，这里再收一次口
        return f"ChannelError({self.reason!r}, {self.detail!r})"


@dataclass(frozen=True)
class ChannelConfig:
    """``<profile>/.dsh-pet-channel.json`` 的可信视图。"""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 0
    ask_approval: bool = True
    sandbox_mode: str = ""
    version: int = 1


@dataclass(frozen=True)
class ChannelInfo:
    """``<profile>/.dsh-pet-channel.info.json`` 的可信视图（含 token，只在内存用）。"""

    origin: str
    token: str = field(repr=False)
    port: int = 0
    version: str = ""
    boot_id: str = ""
    pid: int = 0
    started_at: int = 0


@dataclass(frozen=True)
class ChannelStatus:
    """给产品面看的结论：为什么可用/不可用（不含 token）。"""

    enabled: bool = False
    available: bool = False
    reason: str = "disabled"
    port: int = 0
    detail: str = ""


# ------------------------------------------------------------------ 文件布局
def config_path(profile: Path | str) -> Path:
    return Path(profile) / CONFIG_NAME


def info_path(profile: Path | str) -> Path:
    return Path(profile) / INFO_NAME


def state_path(profile: Path | str) -> Path:
    return Path(profile) / STATE_NAME


def status_path(profile: Path | str) -> Path:
    return Path(profile) / STATUS_NAME


def _read_json(path: Path) -> dict | None:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _write_json_atomic(path: Path, doc: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + f".tmp-{os.getpid()}")
    staging.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(staging, path)


def _coerce_port(value) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 0
    return port if 0 < port < 65536 else 0


def _origin_of(doc: dict) -> tuple[str, int]:
    """从 info 文档取 (origin, port)；host 或 scheme 不合法就返回空。"""
    raw_origin = str(doc.get("origin") or "").strip().rstrip("/")
    port = _coerce_port(doc.get("port"))
    if not raw_origin:
        host = str(doc.get("host") or "127.0.0.1").strip()
        if port and host.lower() in LOOPBACK_HOSTS:
            return f"http://{host}:{port}", port
        return "", 0
    try:
        parts = urllib.parse.urlsplit(raw_origin)
    except ValueError:
        return "", 0
    if parts.scheme != "http" or (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        return "", 0
    url_port = parts.port or 0
    if port and url_port and port != url_port:
        return "", 0     # 端口声明与 origin 不一致：不猜哪个是真的
    port = port or url_port
    if not port:
        return "", 0
    return raw_origin, port


# ------------------------------------------------------------------ 配置读写
def read_config(profile: Path | str) -> ChannelConfig | None:
    """读启用配置。**不可信就返回 None**（不猜、不默认开）。

    手写文件同样要过闸：非回环 host、非法端口、危险权限档位一律不认——写入口的
    校验不能成为唯一防线。
    """
    doc = _read_json(config_path(profile))
    if not doc:
        return None
    if doc.get("enabled") is not True:
        return None
    host = str(doc.get("host") or "127.0.0.1").strip()
    if host.lower() not in LOOPBACK_HOSTS:
        return None
    port = _coerce_port(doc.get("port"))
    if not port:
        return None
    sandbox = str(doc.get("sandboxMode") or doc.get("sandbox_mode") or "")
    if sandbox not in ALLOWED_SANDBOX:
        return None
    ask = doc.get("askApproval", doc.get("ask_approval", True))
    return ChannelConfig(
        enabled=True,
        host=host,
        port=port,
        ask_approval=ask is not False,
        sandbox_mode=sandbox,
        version=int(doc.get("version") or 1) if str(doc.get("version") or "1").isdigit() else 1,
    )


def write_config(profile: Path | str, config: ChannelConfig) -> Path:
    """写启用配置（**唯一写入口**，且绝不写 token）。

    启用=通道监听，所以这里把关闭方向的所有闸都放前面：非回环、坏端口、危险权限
    档位一律抛 :class:`ChannelError`，一个字节都不落盘。
    """
    host = str(config.host or "127.0.0.1").strip()
    if host.lower() not in LOOPBACK_HOSTS:
        raise ChannelError(
            "non_loopback_host",
            f"通道只允许回环地址（收到 {host}）：外部后端只服务本机桌宠",
        )
    if config.enabled:
        port = _coerce_port(config.port)
        if not port:
            raise ChannelError("bad_port", f"端口必须是 1..65535（收到 {config.port!r}）")
    else:
        port = _coerce_port(config.port)
    sandbox = str(config.sandbox_mode or "")
    if sandbox not in ALLOWED_SANDBOX:
        raise ChannelError(
            "sandbox_override_refused",
            f"通道不得把 DSH 权限档位抬到 {sandbox!r}（那是 dsh 自己的设置）",
        )
    doc = {
        "version": 1,
        "enabled": bool(config.enabled),
        "host": host,
        "port": port,
        "askApproval": bool(config.ask_approval),
        "sandboxMode": sandbox,
    }
    path = config_path(profile)
    with cwl.config_write_lock(Path(profile)):
        _write_json_atomic(path, doc)
    log.info("DSH 通道配置已写：%s（enabled=%s port=%s）",
             Path(profile).name, doc["enabled"], doc["port"])
    return path


def allocate_port(host: str = "127.0.0.1") -> int:
    """挑一个当前空闲的回环端口（声明端口由本侧定，通道只许绑它）。"""
    bind_host = host if host.lower() in LOOPBACK_HOSTS else "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind_host, 0))
        return int(sock.getsockname()[1])


def enable_channel(
    profile: Path | str,
    *,
    wait_seconds: float = 6.0,
    timeout: float = 4.0,
) -> ChannelConfig:
    """为这个 profile 启用通道：分配独立端口 → 写配置 → （可选）等它真的起来。

    ``wait_seconds`` > 0 时会轮询 info 文件并做一次 ping；起不来就抛
    ``channel_not_started`` 并带上 status 文件里的**具体原因**（端口被占等），
    绝不返回一个"看起来启用了"的配置。
    """
    existing = read_config(profile)
    port = existing.port if existing else allocate_port()
    config = ChannelConfig(enabled=True, host="127.0.0.1", port=port,
                           ask_approval=True, sandbox_mode="")
    write_config(profile, config)
    if wait_seconds <= 0:
        return config
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    client = DshChannelClient(profile, timeout=timeout)
    while time.monotonic() < deadline:
        info = read_info(profile)
        if info is not None:
            try:
                client.ping()
            except ChannelError:
                pass
            else:
                return config
        time.sleep(0.1)
    raise ChannelError("channel_not_started", _start_failure_detail(profile))


def _start_failure_detail(profile: Path | str) -> str:
    status = _read_json(status_path(profile)) or {}
    error = str(status.get("error") or "").strip()
    reasons = {
        "port_in_use": "端口已被占用（另一个 profile 或别的程序）",
        "port_forbidden": "端口无权限绑定",
        "listen_failed": "监听失败",
        "non_loopback_host": "配置里的地址不是回环",
        "bad_port": "配置里的端口非法",
        "sandbox_override_refused": "配置要求了不允许的权限档位",
    }
    if error:
        return reasons.get(error, error)
    return "通道没有在超时内开始监听（dsh 可能没在运行，或插件没装/没重启）"


def disable_channel(profile: Path | str) -> bool:
    """关闭通道：配置置 ``enabled:false``，并删掉 info（不再给桌面端活着的假象）。"""
    current = read_config(profile)
    config = ChannelConfig(enabled=False, host=current.host if current else "127.0.0.1",
                           port=current.port if current else 0)
    write_config(profile, config)
    try:
        info_path(profile).unlink()
    except OSError:
        pass
    return True


def read_info(profile: Path | str) -> ChannelInfo | None:
    """读运行时事实。任何一项对不上就返回 None（fail closed，不猜）。"""
    doc = _read_json(info_path(profile))
    if not doc:
        return None
    token = str(doc.get("token") or "").strip()
    if len(token) < 32:
        return None
    origin, port = _origin_of(doc)
    if not origin:
        return None
    config = read_config(profile)
    if config is None:
        return None
    if port != config.port:
        # 声明端口与运行时端口不一致：要么配置换了、要么这份 info 是别人的。
        return None
    return ChannelInfo(
        origin=origin,
        token=token,
        port=port,
        version=str(doc.get("version") or ""),
        boot_id=str(doc.get("bootId") or ""),
        pid=int(doc.get("pid") or 0) if str(doc.get("pid") or "").isdigit() else 0,
        started_at=int(doc.get("startedAt") or 0) if str(doc.get("startedAt") or "").isdigit() else 0,
    )


def channel_status(profile: Path | str) -> ChannelStatus:
    """可用性结论（纯本地判断，不发请求）。"""
    config = read_config(profile)
    if config is None:
        return ChannelStatus(enabled=False, available=False, reason="disabled")
    info = read_info(profile)
    if info is None:
        return ChannelStatus(
            enabled=True, available=False, reason="endpoint_unavailable",
            port=config.port, detail=_start_failure_detail(profile),
        )
    return ChannelStatus(enabled=True, available=True, reason="ok", port=config.port)


# ------------------------------------------------------------------ 传输
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """回环通道不跟跳转：3xx 意味着对端不是我们以为的那条通道（fail closed）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise ChannelError("protocol", "通道返回了重定向，拒绝跟随")


def _opener() -> urllib.request.OpenerDirector:
    #: 显式空代理：回环请求绝不走系统代理（代理会看到 header 里的 token）。
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )


#: 「请求可能已经发出去」的传输失败：对写操作意味着结果未知。
_UNKNOWN_TRANSPORT = (
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    TimeoutError,
    socket.timeout,
)


def _reason_for(exc: BaseException) -> str:
    if isinstance(exc, ChannelError):
        return exc.reason
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        if code in (401, 403):
            return "auth"
        if code == 410:
            return "expired"
        if code == 404:
            return "not_running"
        if code == 503:
            return "services_unavailable"
        return "protocol"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    return "network"


class DshChannelClient:
    """只读投影客户端。所有请求只打本机回环，token 只进请求头。"""

    def __init__(self, profile: Path | str, *, timeout: float = 4.0) -> None:
        self.profile = Path(profile)
        self.timeout = max(1.0, min(30.0, float(timeout)))
        self._dispatch_state = "idle"
        #: 在飞的 SSE 响应（关闭窗口/退出时由 close_active 收口）。
        self._streams: set = set()

    # -- 身份
    def info(self) -> ChannelInfo | None:
        return read_info(self.profile)

    @property
    def dispatch_state(self) -> str:
        """``idle`` 或 ``outcome_unknown``（有回合发出去但结果未知）。"""
        return self._dispatch_state

    def acknowledge_unknown(self) -> None:
        """人工确认过「那一轮到底发生了什么」之后才允许再发。"""
        self._dispatch_state = "idle"

    def close_active(self) -> None:
        """关掉在飞的 SSE 响应，让 ``events()`` 立即退出。"""
        streams = list(self._streams)
        self._streams.clear()
        for response in streams:
            try:
                response.close()
            except Exception:  # noqa: BLE001 - 已被对端关闭
                pass

    # -- 底层
    def _url(self, info: ChannelInfo, path: str) -> str:
        return info.origin + path

    def _open(self, path: str, *, method: str = "GET", payload: dict | None = None,
              timeout: float | None = None, stream: bool = False,
              mutating: bool = False):
        info = self.info()
        if info is None:
            raise ChannelError("not_running", "该 profile 没有可用的通道端点")
        headers = {"Accept": "text/event-stream" if stream else "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        #: token **只**进 header。日志/异常/URL 里不会出现它。
        headers["x-pet-token"] = info.token
        request = urllib.request.Request(self._url(info, path), data=body,
                                        headers=headers, method=method)
        try:
            return _opener().open(request, timeout=float(timeout or self.timeout))
        except urllib.error.HTTPError:
            raise
        except BaseException as exc:  # noqa: BLE001
            raise self._transport_error(exc, mutating=mutating) from None

    def _json(self, path: str, *, method: str = "GET", payload: dict | None = None,
              mutating: bool = False) -> dict:
        try:
            response = self._open(path, method=method, payload=payload, mutating=mutating)
        except urllib.error.HTTPError as exc:
            raise ChannelError(_reason_for(exc)) from None
        except ChannelError:
            raise
        try:
            raw = response.read(_MAX_RESPONSE_BYTES)
        except BaseException as exc:  # noqa: BLE001 - 响应读到一半断
            raise self._transport_error(exc, mutating=mutating) from None
        finally:
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            doc = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            raise ChannelError("protocol", "通道响应不是 JSON") from None
        if not isinstance(doc, dict):
            raise ChannelError("protocol", "通道响应不是对象")
        return doc

    def _endpoint_reachable(self) -> bool:
        """纯 TCP 探活（不写一个字节、不带 token）：端点还在不在听。"""
        info = self.info()
        if info is None:
            return False
        try:
            parts = urllib.parse.urlsplit(info.origin)
            host = parts.hostname or "127.0.0.1"
            port = parts.port or info.port
        except ValueError:
            return False
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            return False

    def _transport_error(self, exc: BaseException, *, mutating: bool) -> ChannelError:
        """把传输失败分成两类，**这是「不自动重发」的判据**：

        * 连不上（拒绝/DNS）⇒ 请求根本没被受理，写操作也可以安全重来；
        * 连上之后断的（读到一半被 reset / 超时 / 对端直接关）⇒ 写操作的结果
          **未知**，贴 ``outcome_unknown`` 并锁住重发（要人工确认）。

        只读请求一律按传输错误报（它们没有副作用，"未知"没有意义）。
        """
        inner = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(inner, (ConnectionRefusedError, socket.gaierror)):
            return ChannelError("not_running", "无法连接本机通道端点（请求没有被受理）")
        if mutating and not self._endpoint_reachable():
            # 本机 Windows 上「端口没人听」常表现为连接超时而不是 refused。判定
            # 「到底发出去没有」不能靠猜：再做一次纯 TCP 探活，连都连不上就说明
            # 请求根本没有被受理——这类失败**不**制造未知副作用，也不锁重发。
            return ChannelError("not_running", "本机通道端点连不上（请求没有被受理）")
        if not mutating:
            return ChannelError(_reason_for(inner))
        self._dispatch_state = "outcome_unknown"
        return ChannelError(
            "outcome_unknown",
            "请求可能已经被外部 DSH 受理，但没拿到结果；确认前不会自动重发",
        )

    # -- 只读
    def ping(self) -> dict:
        return self._json("/pet/ping")

    def approvals(self) -> list[dict]:
        doc = self._json("/pet/approvals")
        items = doc.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def sessions(self) -> list[dict]:
        doc = self._json("/pet/sessions")
        items = doc.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def history(self, limit: int = 200, *, session_id: str = "", since_seq: int = 0,
                include_internal: bool = False) -> list[dict]:
        params = [f"limit={max(1, min(200, int(limit)))}"]
        if session_id:
            params.append("sessionId=" + urllib.parse.quote(str(session_id), safe=""))
        if since_seq > 0:
            params.append(f"sinceSeq={int(since_seq)}")
        if include_internal:
            params.append("includeInternal=1")
        doc = self._json("/pet/history?" + "&".join(params))
        items = doc.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    # -- 写（外部 DSH 自己的回合/审批，不经本地权威）
    def prompt(self, text: str, *, context: dict | None = None,
               acknowledge_unknown: bool = False) -> dict:
        """把一句话交给外部 DSH。

        **不自动重发**：上一次发出去但结果未知时，这里直接拒绝，直到调用方
        :meth:`acknowledge_unknown`（或传 ``acknowledge_unknown=True``）明确表示
        "我知道上一轮发生过什么了"。
        """
        value = str(text or "").strip()
        if not value:
            raise ChannelError("bad_request", "空提示词")
        if self._dispatch_state == "outcome_unknown" and not acknowledge_unknown:
            raise ChannelError(
                "outcome_unknown_requires_ack",
                "上一轮的结果还不知道；确认之后才允许再发（不会自动重发）",
            )
        if acknowledge_unknown:
            self._dispatch_state = "idle"
        payload: dict = {"text": value[:4000]}
        if isinstance(context, dict):
            payload["context"] = {
                str(key): str(item)[:8000] for key, item in context.items() if item
            }
        doc = self._json("/pet/prompt", method="POST", payload=payload, mutating=True)
        self._dispatch_state = "idle"
        return doc

    def answer(self, request_id: str, allow: bool) -> dict:
        return self._json("/pet/answer", method="POST",
                          payload={"id": str(request_id), "allow": bool(allow)}, mutating=True)

    def cancel(self) -> dict:
        return self._json("/pet/cancel", method="POST", payload={}, mutating=True)

    def new_session(self) -> str:
        doc = self._json("/pet/new", method="POST", payload={}, mutating=True)
        return str(doc.get("sessionId") or "")

    # -- SSE
    def events(self, stop, *, idle_sleep: float = 1.0, since: int = 0,
               max_backoff: float = 30.0) -> Iterator[dict]:
        """SSE 帧迭代器：``hello`` 里的 ``reset`` 表示游标对不上（要补拉历史）。

        连接状态以 ``{"kind": "connection", "ok": bool, "reason": str}`` 帧暴露。
        **鉴权失败与端点不存在是终态**：直接收手，不做指数退避重连（401 刷重试
        在用户机器上表现为"一直在打没人认的端点"）。
        """
        delay = max(0.5, float(idle_sleep))
        cursor = max(0, int(since))
        while not stop.is_set():
            path = "/pet/events" + (f"?since={cursor}" if cursor > 0 else "")
            try:
                response = self._open(path, timeout=max(30.0, self.timeout * 2.0), stream=True)
            except urllib.error.HTTPError as exc:
                reason = _reason_for(exc)
                yield {"kind": "connection", "ok": False, "reason": reason}
                if reason in ("auth", "not_running", "protocol"):
                    return
                if stop.wait(delay):
                    return
                delay = min(max_backoff, delay * 2.0)
                continue
            except ChannelError as exc:
                yield {"kind": "connection", "ok": False, "reason": exc.reason}
                if exc.reason in ("auth", "not_running", "protocol"):
                    return
                if stop.wait(delay):
                    return
                delay = min(max_backoff, delay * 2.0)
                continue
            delay = max(0.5, float(idle_sleep))
            self._streams.add(response)
            yield {"kind": "connection", "ok": True, "reason": ""}
            try:
                for raw in response:
                    if stop.is_set():
                        return
                    line = bytes(raw).decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if len(line) > _MAX_SSE_LINE_BYTES:
                        yield {"kind": "error", "reason": "frame_too_large"}
                        return
                    if line.startswith("id:"):
                        try:
                            cursor = max(cursor, int(line[3:].strip()))
                        except ValueError:
                            pass
                        continue
                    if line.startswith("data:"):
                        payload = line[5:].strip()
                        try:
                            frame = json.loads(payload)
                        except ValueError:
                            continue
                        if not isinstance(frame, dict):
                            continue
                        seq = frame.get("seq")
                        if isinstance(seq, int):
                            cursor = max(cursor, seq)
                        yield frame
            except (TimeoutError, socket.timeout):
                pass
            except ChannelError:
                raise
            except Exception:  # noqa: BLE001 - 断线后重连
                pass
            finally:
                self._streams.discard(response)
                try:
                    response.close()
                except Exception:  # noqa: BLE001
                    pass
            if stop.is_set():
                return
            if stop.wait(max(0.3, float(idle_sleep))):
                return


# ------------------------------------------------------------------ 只读投影
class DshProjection:
    """外部 DSH 的只读投影：有界、内存、独立命名空间。

    为什么落内存而不落盘：外部正文不该在本地产生第二份明文持久化（旧状态桥的口径
    就是"不落明文"）。桌宠要的是"现在能看到什么"，历史回看由 ``/pet/history``
    在每次需要时重新拉——那是外部后端自己的事实，我们只是读者。
    """

    def __init__(self, *, capacity: int = 500) -> None:
        self.capacity = max(1, int(capacity))
        self._items: deque[dict] = deque(maxlen=self.capacity)
        self._seqs: deque[int] = deque(maxlen=self.capacity)
        self._seq_set: set[int] = set()
        self.needs_backfill = False
        self.reset_reason = ""
        self.last_seq = 0
        #: 结构不变量：本投影永不改变本地权限（由测试守住，运行时恒为 0）。
        self.local_permission_changes = 0

    @property
    def namespace(self) -> str:
        return PROJECTION_NAMESPACE

    def items(self) -> list[dict]:
        return list(self._items)

    def _push(self, item: dict) -> None:
        seq = item.get("seq")
        if isinstance(seq, int) and seq > 0:
            if seq in self._seq_set:
                return
            if len(self._seqs) == self._seqs.maxlen:
                dropped = self._seqs[0]
                self._seq_set.discard(dropped)
            self._seqs.append(seq)
            self._seq_set.add(seq)
            self.last_seq = max(self.last_seq, seq)
        self._items.append(item)

    def apply(self, frame: dict) -> None:
        if not isinstance(frame, dict):
            return
        kind = str(frame.get("kind") or "")
        if kind == "connection":
            return
        if kind == "hello":
            if frame.get("reset") is True:
                self.needs_backfill = True
                self.reset_reason = "sse_cursor_expired"
            return
        if kind == "lane":
            self._push({"kind": "lane", "session_id": frame.get("sessionId"),
                        "namespace": PROJECTION_NAMESPACE})
            return
        if kind == "idle":
            self._push({"kind": "idle", "session_id": frame.get("sessionId"),
                        "namespace": PROJECTION_NAMESPACE})
            return
        text = frame.get("text")
        entry = {
            "kind": kind,
            "namespace": PROJECTION_NAMESPACE,
            "seq": frame.get("seq") if isinstance(frame.get("seq"), int) else None,
            "turn": frame.get("turn"),
            "step": frame.get("step"),
            "text": str(text) if text is not None else "",
        }
        for key in ("reasoning", "tool", "args", "ok", "error", "id", "allow", "title"):
            if key in frame:
                entry[key] = frame[key]
        if kind.startswith("approval"):
            #: 外部审批是外部事实：只记录，不产生任何本地权限动作。
            entry["external_approval"] = True
        self._push(entry)

    def ingest_history(self, items: list[dict]) -> int:
        """用 ``/pet/history`` 补拉（游标过期时）：按 seq 去重，不重不漏。"""
        added = 0
        for item in items or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "")
            kind = {"user": "user", "assistant": "assistant",
                    "tool": "tool-call" if item.get("kind") == "call" else "tool-result"}.get(role, role)
            entry = {
                "kind": kind or "item",
                "namespace": PROJECTION_NAMESPACE,
                "seq": item.get("seq") if isinstance(item.get("seq"), int) else None,
                "text": str(item.get("text") or ""),
                "backfilled": True,
            }
            for key in ("reasoning", "tool", "ok", "ts"):
                if key in item:
                    entry[key] = item[key]
            before = len(self._items)
            self._push(entry)
            if len(self._items) != before:
                added += 1
        self.needs_backfill = False
        self.reset_reason = ""
        return added

    def snapshot(self) -> dict:
        return {
            "namespace": PROJECTION_NAMESPACE,
            "items": self.items(),
            "lastSeq": self.last_seq,
            "needsBackfill": self.needs_backfill,
            "resetReason": self.reset_reason,
        }


def backfill_once(client: DshChannelClient, projection: DshProjection) -> int:
    """游标过期后的标准动作：拉历史交给投影，然后清掉 ``needs_backfill``。"""
    items = client.history(since_seq=projection.last_seq)
    return projection.ingest_history(items)
