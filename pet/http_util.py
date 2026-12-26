# -*- coding: utf-8 -*-
"""网络公共层：系统代理 → 直连的换路、安全重定向、可复用的连接出口。

背景（2026-09-17 实机）：Windows 的系统代理（IE/WinINET 设置，`ProxyEnable=1`,
`ProxyServer=127.0.0.1:33210`）被加速器/VPN 打开后如果那个进程没在跑，
`urllib.request.urlopen` 仍会照着它走 ⇒ 所有请求 `ConnectionRefused`。歌词取词因此
全军覆没（气泡只剩歌名，用户报"歌词显示一半就剩歌名"）；余额查询、识屏、AI 对话、
更新检查同样会废掉。

口径（换路）：

- 先按系统代理试一次（尊重用户的加速器/VPN）；**传输失败**才改直连重试一次；
- 服务器明确答复（`HTTPError` 4xx/5xx）不重试也不改传输方式：链路本来就是通的；
- **每次换路都重建请求对象**：`ProxyHandler` 会就地改写 `req.host`（换成代理地址）
  与 `req.selector`（换成绝对 URL），把同一个对象交给第二个 opener 等于再拨一次
  代理。2026-11-14 实机：死代理下"改直连"从未真正生效——服务端一条请求都没收到，
  两次都连的是代理端口；
- 换路还要过**重放边界**：幂等方法（GET/HEAD/OPTIONS/TRACE）换路重发在 HTTP
  语义上安全；非幂等方法只在"能证明一个字节都没发出去"（连接建立阶段就失败）
  时才换路；请求体不可重放（文件对象/生成器）时同样只认这条。

口径（直连钉子）：

- 「系统代理不可用、固定直连」是**有期限**的结论（默认 45 s）：加速器/VPN 抖一下
  是常态，一次抖动不该让本进程此后一辈子不再试代理（那会把"过一会儿又能用了"
  变成"永久网络不可达"，只有重启才恢复）；
- 钉子过期即恢复"代理优先"；拍着直连却直连也失败，则清掉结论，下次重新试代理；
- 只有通用请求（:func:`urlopen`）能改写这个进程级结论；模型主链路
  （:func:`dial`）不改——一个 API 端点失败不代表这台机器的代理坏了。

口径（重定向，与 `pet/chat/network_policy.py` 同一条纪律，不是第二套）：

- 限跳数（默认 4，与 `network_policy.MAX_REDIRECTS` 同口径）；
- 禁止 HTTPS→HTTP 降级；
- 跨源（scheme/host/port 任一不同）跳转剥掉 `Authorization`/`Cookie`/
  `Proxy-Authorization` 与全部 `x-*` 头——urllib 默认会原样带到新主机；
- 需要"只许跳可信主机"的调用方（更新器/素材包下载）传 ``allow`` 白名单判定，
  每一跳都过它；`network_policy` 自己的 `_NoRedirect` + 手动逐跳校验保持不变。

用法：``http_util.urlopen(req, timeout=…)``（通用请求）或
``http_util.dial(req, timeout=…)``（模型主链路：只在一件事上换路，见 :func:`dial`）。
"""

from __future__ import annotations

import errno
import functools
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

#: 「固定直连」结论的有效期（秒）。见模块 docstring。
DEFAULT_DIRECT_PIN_SECONDS = 45.0
#: 一次请求最多跟几跳重定向（与 ``network_policy.MAX_REDIRECTS`` 同口径）。
DEFAULT_MAX_REDIRECTS = 4
#: 跨源跳转必须剥掉的敏感头（urllib 默认原样带到新主机）。
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})
#: 这些头按前缀也算敏感（``x-api-key`` / ``x-pet-token`` / ``x-auth-*`` …）。
_SENSITIVE_PREFIXES = ("x-",)
#: 幂等方法：换一条路重发在 HTTP 语义上是安全的（不会多一次副作用）。
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
#: 连接建立阶段的失败码：TCP 握手没完成 ⇒ **一个字节都没发出去**。
_CONNECT_ERRNOS = frozenset({errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH})
#: Windows WSA 等价码（`socket` 多数已映射成上面那些异常类，这里兜底）。
_WSA_CONNECT_FAILURES = frozenset({10049, 10051, 10061, 10065})

_force_direct = False
_force_direct_until = 0.0
_direct_opener = None


def _now() -> float:
    """单调时钟（测试替换这个缝，不必去改 ``time`` 模块本身）。"""
    return time.monotonic()


# ---------------------------------------------------------------- 请求对象

def clone_request(request):
    """按原请求**重建**一个 ``Request``（每次换路都必须重建）。

    ``ProxyHandler``/``HTTPRedirectHandler`` 都会**就地**改写请求对象（``host``、
    ``selector``、``redirect_dict``）。复用同一个对象"换下一种方式重试"，实际是拿
    已经被改过的 host/selector 再拨一次——2026-11-14 实机证明这条路一直是死的。
    重建同时保住请求体可重放（``data`` 原样带上，上传体不会被第一路吃掉）。
    """
    if not isinstance(request, urllib.request.Request):
        return request
    return urllib.request.Request(
        request.full_url,
        data=getattr(request, "data", None),
        headers=dict(request.header_items()),
        method=request.get_method(),
        origin_req_host=getattr(request, "origin_req_host", None) or request.host,
        unverifiable=bool(getattr(request, "unverifiable", False)),
    )


def _replayable(request) -> bool:
    """请求体能不能原样再发一次（bytes 可以；文件对象/生成器已被读走就不行）。"""
    data = getattr(request, "data", None)
    return data is None or isinstance(data, (bytes, bytearray, memoryview))


def _request_method(request) -> str:
    getter = getattr(request, "get_method", None)
    try:
        return str(getter() if callable(getter) else "GET").upper()
    except Exception:  # noqa: BLE001 - 取不到方法按"不幂等"处理（保守）
        return ""


def _provably_not_sent(exc) -> bool:
    """这次失败能不能**证明**请求一个字节都没发出去。

    只认连接建立阶段的三类：代理/服务端没在监听（ECONNREFUSED）、域名解析失败、
    主机/网络不可达。这些都发生在 TCP 握手完成之前，请求体从未离开本机。

    明确**不认**：超时（可能是等响应时超时）、连接被重置/对端断开（可能已送达
    一半）、TLS 证书/握手错误（握手阶段不明是否已写入应用数据）、``HTTPError``
    （服务端已经答复了）。
    """
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ConnectionRefusedError):
        return True
    if isinstance(reason, socket.gaierror):
        return True
    if isinstance(reason, OSError):
        code = getattr(reason, "errno", None)
        if code in _CONNECT_ERRNOS:
            return True
        if getattr(reason, "winerror", None) in _WSA_CONNECT_FAILURES:
            return True
    return False


def may_switch_route(request, exc) -> bool:
    """这条请求在这类失败之后，换一条路重发是否安全。

    两种情况安全：① 能证明这次一个字节都没发出去；② 方法是幂等的、而且请求体
    可重放。其余一律不换路——非幂等请求换路重发就是**第二次副作用**（模型请求那
    里就是第二次计费）。
    """
    if _provably_not_sent(exc):
        return True          # 一个字节都没发出去：请求体也没被读过，重发原样
    if _request_method(request) not in _IDEMPOTENT_METHODS:
        return False
    return _replayable(request)


# ---------------------------------------------------------------- 安全重定向

def _origin(url: str) -> tuple:
    """``(scheme, host, port)``：跨源判定的口径（端口不同就是另一个源）。"""
    try:
        parts = urllib.parse.urlsplit(str(url))
    except ValueError:
        return ("", "", None)
    scheme = str(parts.scheme or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, str(parts.hostname or "").lower(), port)


def _host_of(url: str) -> str:
    try:
        return str(urllib.parse.urlsplit(str(url)).hostname or "")
    except ValueError:
        return ""


def _is_sensitive_header(name) -> bool:
    key = str(name).strip().lower()
    return key in _SENSITIVE_HEADERS or key.startswith(_SENSITIVE_PREFIXES)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向策略：限跳数、禁止 HTTPS→HTTP 降级、跨源剥敏感头。

    ``allow`` 是可选的白名单判定（更新器传它自己的"https + 可信主机"检查）：
    给了之后**每一跳**都要过它，过不了就拒绝这次跳转并给出可读原因——这与
    ``network_policy`` 的"每个 Location 先校验再跟随"是同一条纪律，只是它那边
    完全不跟（`_NoRedirect` + 手动逐跳），这边是跟但逐跳校验。
    """

    def __init__(self, max_redirects: int = DEFAULT_MAX_REDIRECTS, allow=None):
        self.max_redirects = max(0, int(max_redirects))
        #: urllib 自己的循环检测读这两个属性（`http_error_302`）。
        self.max_repeats = self.max_redirects
        self.max_redirections = self.max_redirects
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.max_redirects <= 0:
            raise urllib.error.HTTPError(
                req.full_url, code,
                f"不跟随重定向（上限 0）：{_host_of(newurl) or '(无主机)'}",
                headers, fp)
        old = _origin(req.full_url)
        new = _origin(newurl)
        if new[0] not in ("http", "https"):
            raise urllib.error.HTTPError(
                req.full_url, code,
                f"重定向目标协议不被允许：{new[0] or '(无协议)'}", headers, fp)
        if old[0] == "https" and new[0] != "https":
            raise urllib.error.HTTPError(
                req.full_url, code,
                f"不允许从 https 降级到 {new[0]}：{_host_of(newurl)}", headers, fp)
        if self.allow is not None and not self.allow(newurl):
            raise urllib.error.HTTPError(
                req.full_url, code, f"重定向目标不在可信白名单: {newurl}", headers, fp)
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None and old != new:
            # 跨源：别把用户凭据送到另一个源（urllib 默认会带过去）。
            for key in list(request.headers):
                if _is_sensitive_header(key):
                    del request.headers[key]
        return request


# ---------------------------------------------------------------- opener

def _opener(use_proxy: bool, context=None, *,
            allow_redirect=None, max_redirects: int = DEFAULT_MAX_REDIRECTS):
    """取 opener：``use_proxy=False`` 强制直连；``context`` 为 SSL 上下文（如 providers）。"""
    handlers = [SafeRedirectHandler(max_redirects=max_redirects, allow=allow_redirect)]
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    if not use_proxy and context is None and allow_redirect is None:
        global _direct_opener
        if _direct_opener is None:
            _direct_opener = urllib.request.build_opener(*handlers)
        return _direct_opener
    return urllib.request.build_opener(*handlers)


# ---------------------------------------------------------------- 直连钉子

def force_direct() -> bool:
    """本进程**此刻**是否固定直连（诊断/测试用）。钉子过期即回到"重新试代理"。"""
    return bool(_force_direct) and _now() < _force_direct_until


def reset_transport() -> None:
    """复位传输层结论（测试隔离；网络环境变化后也可显式重试代理）。"""
    global _force_direct, _force_direct_until, _direct_opener
    _force_direct = False
    _force_direct_until = 0.0
    _direct_opener = None


def _clear_pin(reason: str) -> None:
    global _force_direct, _force_direct_until
    if not _force_direct:
        return
    _force_direct = False
    _force_direct_until = 0.0
    log.info("解除固定直连：%s", reason)


def _record_route(use_proxy: bool, last_exc) -> None:
    """记下"这条路上成功了"这个事实（只在 ``pollute=True`` 的调用里）。"""
    global _force_direct, _force_direct_until
    if use_proxy:
        if _force_direct:
            _clear_pin("系统代理已恢复")
        return
    if _force_direct:
        return
    _force_direct = True
    _force_direct_until = _now() + DEFAULT_DIRECT_PIN_SECONDS
    log.info("网络请求改走直连：系统代理不可用（%s）",
             type(last_exc).__name__ if last_exc is not None else "-")


def _routes() -> tuple:
    """本次调用的路由计划：True = 走系统代理，False = 只直连。"""
    return (False,) if force_direct() else (True, False)


# ---------------------------------------------------------------- 出口

def urlopen(request, *, timeout: float, context=None, opener=None, pollute: bool = True,
            allow_redirect=None, max_redirects: int = DEFAULT_MAX_REDIRECTS, **kwargs):
    """同 :func:`urllib.request.urlopen`，但代理连不上时自动改直连重试一次。

    返回的就是 response（可直接 ``with`` / ``.read()``）。``HTTPError`` 原样抛出；
    两种方式都失败时抛最后一次的传输异常，保持与原生 `urlopen` 一致的失败语义。

    ``opener`` 是测试接缝：给定时用它构造 opener，且不改写进程级"固定直连"结论。
    ``pollute=False`` 给"自己决定路由"的调用方：这类请求的成功不代表整个进程可以
    固定直连，**不得**改写进程级结论。
    """
    pinned = force_direct()
    if _force_direct and not pinned:
        _clear_pin("结论已过期，重新按系统代理试一次")
        pinned = False
    build = opener or functools.partial(
        _opener, allow_redirect=allow_redirect, max_redirects=max_redirects)
    attempts = (False,) if pinned else _routes()
    last_exc = None
    for index, use_proxy in enumerate(attempts):
        attempt = clone_request(request)
        try:
            response = build(use_proxy, context).open(attempt, timeout=timeout, **kwargs)
        except urllib.error.HTTPError:
            raise  # 服务器有答复：链路通，换路没意义（也把 5xx 当答复）
        except Exception as exc:  # noqa: BLE001 - 传输失败：换下一种方式再试
            last_exc = exc
            if index + 1 < len(attempts) and may_switch_route(request, exc):
                log.info("网络请求换路重试：%s（%s）",
                         "系统代理→直连" if use_proxy else "直连→系统代理",
                         type(exc).__name__)
                continue
            break
        else:
            if pollute and opener is None:
                _record_route(use_proxy, last_exc)
            return response
    if pollute and opener is None and pinned:
        _clear_pin("直连也没通，下次重新试代理")
    assert last_exc is not None
    raise last_exc


def dial(request, *, timeout: float, context=None, cancelled=None, opener=None,
         max_redirects: int = DEFAULT_MAX_REDIRECTS, **kwargs):
    """把**一条请求**发出去：模型主链路唯一的连接出口（见 ``pet/chat/providers.py``）。

    与 :func:`urlopen` 的区别是**计费边界**。模型请求一旦到达服务端就已经计费，
    所以这里只在一件事上换路——失败**能证明一个字节都没发出去**（连接建立阶段就
    失败：代理没在跑、域名解析失败、主机不可达）。其余一律原样抛出：

    - **5xx 不换路**：那是服务端对这次请求的答复，换路等于把一次失败变成两次计费；
      传输层不许叠加 5xx 重试，provider 自己的 retry 决策（`retry_decision`）保持
      原样；
    - 超时/断流/重置不换路（可能已送达）；
    - ``cancelled()`` 为真时**一律不换路**：用户按停之后不许再冒出第二个计费请求；
    - 不改写进程级"固定直连"结论（一次端点失败不代表本机代理坏了）。

    异常类型与 `urllib.request.urlopen` 完全一致（``HTTPError`` / ``URLError`` /
    ``OSError``），调用方的错误分类与 `Retry-After` 口径一位不变。
    """
    build = opener or _opener
    attempts = _routes()
    last_exc = None
    for index, use_proxy in enumerate(attempts):
        attempt = clone_request(request)
        try:
            return build(use_proxy, context).open(attempt, timeout=timeout, **kwargs)
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # noqa: BLE001 - 只对"证明没发出去"的失败换路
            last_exc = exc
            if index + 1 >= len(attempts) or not _provably_not_sent(exc):
                break
            if cancelled is not None:
                try:
                    stopped = bool(cancelled())
                except Exception:  # noqa: BLE001 - 判不了就按"没取消"（保持原语义）
                    stopped = False
                if stopped:
                    log.info("请求已取消，不再换路重发（%s）", type(exc).__name__)
                    break
            log.info("模型请求换路重试一次（%s）", type(exc).__name__)
            continue
    assert last_exc is not None
    raise last_exc
