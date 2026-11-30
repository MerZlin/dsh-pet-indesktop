# -*- coding: utf-8 -*-
"""K5：网络读取的统一策略——SSRF 防护、重定向逐跳校验、有界重试、可取消。

**为什么单独一个模块**：`web_search.py` 里原来直接 `urllib.request.urlopen(url)`，
等于把"模型给的任意 URL"原样交给本机网络栈：回环、私网、链路本地、云元数据、
IPv4/IPv6 映射地址、十进制/十六进制形态的 IP、指向内网的重定向，一个都拦不住。
这里把这些判定收口成**一处**，并保证判定发生在**连接之前**（不是读完响应再拦）：

1. :func:`check_url`：scheme 只认 http/https；拒绝空主机、坏端口、userinfo、控制
   字符；主机先做 IDNA/小写/去尾点归一，IP 字面量（含十进制/十六进制/缩写形态）
   直接判公网性，域名则**解析后的每一个地址**都必须是公网地址（混合解析整条拒绝）；
   云元数据的固定域名/地址在解析之前就拒。
2. :func:`fetch`：每一次请求前、**每一次重定向**都重新跑一遍 1；相对 Location 按
   当前 URL 解析；跳数有上限；响应体按字节上限**分块**读（每块都查取消/预算）。
3. :func:`fetch_with_retry`：只对**幂等 GET** 的传输失败与 429/503 重试，遵守
   `Retry-After`（秒数与 HTTP 日期两种形态），指数退避 + 有界抖动，总次与总预算都
   有上限；取消与超时**不许被退避绕过**。其它 4xx/5xx 一律不重试。
4. **校验结果约束真实连接**：默认把每一跳钉在校验过的地址集合上，Host/SNI/证书
   主机名仍是原域名，证书校验保持开启。会走系统代理的任意 URL 由代理负责解析，
   本机无法提供同等约束，因此明确返回 ``web_proxy_unsupported``；只有端点固定、
   不经模型输入的搜索接口才走 ``pin=False`` 的代理兼容路径。
5. **出网只剩两个可拦截的缝**：:data:`RESOLVER`（域名解析）与 :func:`_open`
   （真正拨号；GET 的每一跳与搜索 API 的 POST 都经过它，见 :func:`dial`）。
   两处都是模块级名字、默认实现就是系统解析器与真 opener，因此产品语义不变，
   而验收/测试层只要换掉这两个名字就能证明"本进程没有外网流量"。**网页搜索/抓取类
   工具不许自己 ``build_opener(...).open(...)`` 出网**：那正是 2026-10-31 `A-WEB-01`
   让 A 层"零外网"失效的原因（替换点被绕开），守卫见
   `tests/test_network_policy_egress_seam.py`。这条只约束本策略覆盖的搜索/抓取工具，
   不是"全应用统一出口"——模型请求、更新器/素材包下载、歌词、TTS、天气、视觉、岛与
   语音那些既有出口不在此列（逐条清单见 `AGENTS.md`）。
"""

from __future__ import annotations

import email.utils
import http.client
import ipaddress
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from . import tool_execution as tx

#: 单次响应最多读多少字节（旧 `_MAX_PAGE_BYTES` 的口径，保持不变）。
MAX_FETCH_BYTES = 2 * 1024 * 1024
#: 一次读取最多跟着跳几次（含第一次）。
MAX_REDIRECTS = 4
#: 响应体分块大小：每块之间查取消/预算，既不切断多字节字符（按字节切），也不吃内存。
READ_CHUNK_BYTES = 64 * 1024

ALLOWED_SCHEMES = {'http': 80, 'https': 443}
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
#: 明确重试的 HTTP 状态（**小范围**）：只有 429 与 503——服务端明确说"现在别来/暂时不行"。
RETRYABLE_HTTP = frozenset({429, 503})

_DEFAULT_ACCEPT = 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'

#: 云元数据的固定主机名（解析之前就拒：不能指望 DNS 说真话）。
_BLOCKED_HOSTS = frozenset({
    'metadata.google.internal',
    'metadata.goog',
    'metadata',
    'instance-data',
    'metadata.azure.internal',
    'metadata.azure.com',
})
#: IP 字面量形态的特征字符（十进制整数、十六进制 0x..、点分/缩写、八进制 0...）。
_IP_LIKE_RE = re.compile(r'^[0-9A-Fa-fxX.]+$')
#: 归一后的主机名形态（域名/主机名；IP 字面量在归一阶段已经变成规范形态）。
_HOST_RE = re.compile(r'^(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?$')
#: URL 里出现这些字符一律按坏主机处理（换行/制表/控制字符会拆出第二个请求头）。
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')

#: 非公网 IPv4 网段（显式列出，不依赖 CPython 版本的 ``is_global`` 细节）。
_BLOCKED_V4 = tuple(ipaddress.ip_network(item) for item in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16',
    '172.16.0.0/12', '192.0.0.0/24', '192.0.2.0/24', '192.88.99.0/24', '192.168.0.0/16',
    '198.18.0.0/15', '198.51.100.0/24', '203.0.113.0/24', '224.0.0.0/4', '240.0.0.0/4',
    '255.255.255.255/32',
))
#: 非公网 IPv6 网段。
_BLOCKED_V6 = tuple(ipaddress.ip_network(item) for item in (
    '::/128', '::1/128', 'fc00::/7', 'fe80::/10', 'ff00::/8', '100::/64',
    '2001:db8::/32', '2001::/32', '2001:20::/28', '5f00::/16',
))
_NAT64 = ipaddress.ip_network('64:ff9b::/96')
_SIX_TO_FOUR = ipaddress.ip_network('2002::/16')
_V4_COMPAT = ipaddress.ip_network('::/96')


#: 重试台账（定义在 :mod:`tool_execution`：那里是"最多几次/退避多久"的唯一实现；
#: 这里把它作为网络读取的公开返回类型再导出一次，调用方不必知道分层细节）。
RetryReport = tx.RetryReport


class NetworkPolicyError(RuntimeError):
    """地址/协议层面的拒绝（**没有发出请求**）。``code`` 是稳定的原因码。"""

    def __init__(self, message: str, code: str):
        super().__init__(str(message))
        self.code = str(code or 'web_blocked')


class FetchFailure(RuntimeError):
    """一次请求真的发出去了但没成功（传输失败 / 非 2xx）。

    ``kind``：``transport``（连接层/读取层失败）或 ``http``（拿到了状态码）。
    只有 ``transport`` 与 ``RETRYABLE_HTTP`` 里的状态码会被重试。
    """

    def __init__(self, kind: str, message: str, *, status: int | None = None,
                 retry_after=None, code: str = ''):
        super().__init__(str(message))
        self.kind = 'http' if str(kind) == 'http' else 'transport'
        self.status = None if status is None else int(status)
        self.retry_after = retry_after
        self.code = str(code or (f'http_{self.status}' if self.status else 'network_transport'))
        #: 与"要不要重试"有关的如实说明（例如服务端要求的等待超过本地上限）；
        #: 由 :func:`fetch_with_retry` 填，调用方拼进结果文本。空串 = 没有额外说明。
        self.retry_note = ''
        #: 重试台账（同上；成功路径由返回值给出）。
        self.report = None


@dataclass(frozen=True)
class Target:
    """一次通过的地址校验结果。``addresses`` 是 DNS 的**全部**结果（每个都是公网地址）。"""

    scheme: str
    host: str
    port: int
    url: str
    addresses: tuple = ()


@dataclass(frozen=True)
class HttpPayload:
    """一次 GET 的响应（已通过全部校验）。"""

    raw: bytes
    url: str
    status: int
    content_type: str = ''
    headers: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 地址分类

def _unwrapped_v4(ip) -> 'ipaddress.IPv4Address | None':
    """把内嵌 IPv4 的 IPv6 形态拆出来（映射/转换/兼容地址）。"""
    if ip.version != 6:
        return None
    mapped = getattr(ip, 'ipv4_mapped', None)
    if mapped is not None:
        return mapped
    packed = ip.packed
    if ip in _NAT64 or ip in _SIX_TO_FOUR or ip in _V4_COMPAT:
        # NAT64（64:ff9b::/96）与 6to4（2002::/16）把 v4 放在头/尾 32 位；
        # IPv4-compatible（::/96）放在尾部。::/128 与 ::1/128 已在 _BLOCKED_V6 里。
        return ipaddress.IPv4Address(packed[-4:] if ip in _NAT64 or ip in _V4_COMPAT
                                     else packed[2:6])
    return None


def _is_public_object(ip) -> bool:
    if ip.version == 4:
        if any(ip in network for network in _BLOCKED_V4):
            return False
        return bool(ip.is_global)
    embedded = _unwrapped_v4(ip)
    if embedded is not None:
        return _is_public_object(embedded)
    if any(ip in network for network in _BLOCKED_V6):
        return False
    return bool(ip.is_global)


def is_public_ip(value) -> bool:
    """``value`` 是不是一个**可以去**的公网地址（v4/v6 文本都收）。

    回环、私网、链路本地、云元数据、保留/组播/未指定、IPv4/IPv6 映射与转换地址
    一律 ``False``；解析不了也 ``False``（fail-closed）。
    """
    text = str(value or '').strip().strip('[]')
    if not text:
        return False
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    return _is_public_object(ip)


def _canonical_ip_literal(host: str) -> 'str | None':
    """把十进制/十六进制/八进制/缩写形态的 IPv4 归一成点分形式；不是 IP 字面量 → ``None``。

    ``inet_aton`` 会把这些"看起来像域名的数字"都吃掉（``2130706433``、``0x7f000001``、
    ``127.1``、``017700000001`` 全是 127.0.0.1），因此**必须在解析之前**判一次：
    否则 ``http://2130706433/`` 会以"域名"的身份被 DNS 解析成 127.0.0.1。
    """
    if ':' in host:
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            return None
    if not _IP_LIKE_RE.match(host):
        return None
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return None
    return str(ipaddress.IPv4Address(packed))


def _normalize_host(host: str) -> str:
    """主机名归一：去尾点、小写、IDNA。非 ASCII 域名按 IDNA 编码（失败即拒绝）。

    归一之后还要过一遍**字符**校验：IDNA 编码器并不拒绝空格、下划线这类"看起来像
    主机名"的东西（实测 ``'exa mple.com'.encode('idna')`` 原样返回），放过它们就等于
    让一条畸形 URL 走到 DNS 前面。
    """
    text = str(host or '').strip().strip('[]').rstrip('.')
    if not text:
        return ''
    literal = _canonical_ip_literal(text)
    if literal is not None:
        return literal
    try:
        normalized = text.encode('idna').decode('ascii').lower()
    except (UnicodeError, ValueError):
        return ''
    except Exception:  # noqa: BLE001 - 编码器异常一律按"不是合法主机名"
        return ''
    if ':' in normalized:  # IPv6 字面量（IDNA 不会改写，但别拿域名规则去套）
        try:
            return str(ipaddress.ip_address(normalized))
        except ValueError:
            return ''
    if not _HOST_RE.match(normalized):
        return ''
    return normalized


# ---------------------------------------------------------------- URL 校验

def _default_resolver(host, port, *args, **kwargs):
    return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)


#: **出网缝之一（域名解析）**：默认就是系统解析器（``socket.getaddrinfo``）。
#:
#: 为什么做成模块级可替换的名字：验收 A 层要证明"本进程没有向外做任何解析"，
#: 而解析是**在拨号之前**发生的（:func:`check_url` 先解析再判公网性）。只拦拨号
#: 会让 DNS 悄悄出网，只拦 `urllib.request.urlopen` 则连拨号都拦不住（2026-10-31
#: `A-WEB-01` 的实测）。默认值一个字没改：解析仍走系统栈，代理/直连契约不变。
RESOLVER = _default_resolver


def check_url(url, *, resolver: Callable | None = None) -> Target:
    """校验一个 URL 是否可以读取；返回 :class:`Target`，否则抛 :class:`NetworkPolicyError`。

    这一步**不联网**（除了 DNS），也**不改写** URL。它只回答一个问题：
    "把这条请求发出去，会不会打到本机/内网/云元数据？"
    """
    text = str(url or '').strip()
    if not text:
        raise NetworkPolicyError('没有给出网址', 'web_url_no_host')
    if _CONTROL_RE.search(text):
        raise NetworkPolicyError('网址里有控制字符，没有读取', 'web_url_bad_host')
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise NetworkPolicyError(f'网址解析不了（{exc}）', 'web_url_bad_host') from exc
    scheme = str(parts.scheme or '').lower()
    if scheme not in ALLOWED_SCHEMES:
        raise NetworkPolicyError('只支持 http/https 网址', 'web_url_scheme')
    netloc = str(parts.netloc or '')
    if '@' in netloc or parts.username or parts.password:
        # userinfo 是经典的绕过手法（`http://public.example@127.0.0.1/`），而且会
        # 把凭据写进日志/错误文本；网页读取不需要它，直接拒绝。
        raise NetworkPolicyError('网址里带了用户名/密码，没有读取', 'web_url_userinfo')
    try:
        host = parts.hostname or ''
    except ValueError as exc:
        raise NetworkPolicyError(f'网址的主机部分不合法（{exc}）', 'web_url_bad_host') from exc
    if not str(host).strip():
        raise NetworkPolicyError('网址里没有主机名', 'web_url_no_host')
    try:
        port = parts.port
    except ValueError as exc:
        raise NetworkPolicyError(f'网址的端口不合法（{exc}）', 'web_url_bad_port') from exc
    if port is not None and not (1 <= int(port) <= 65535):
        raise NetworkPolicyError('网址的端口不合法', 'web_url_bad_port')
    normalized = _normalize_host(host)
    if not normalized:
        raise NetworkPolicyError('网址的主机名不合法', 'web_url_bad_host')
    if normalized in _BLOCKED_HOSTS:
        raise NetworkPolicyError('这是云元数据/内部服务地址，不允许读取', 'web_blocked_metadata')
    addresses = _vetted_addresses(normalized, int(port or ALLOWED_SCHEMES[scheme]), resolver)
    return Target(scheme=scheme, host=normalized,
                  port=int(port or ALLOWED_SCHEMES[scheme]), url=text,
                  addresses=tuple(addresses))


def _vetted_addresses(host: str, port: int, resolver=None) -> tuple:
    """解析 ``host`` 并逐个检查：**任何一个**不是公网地址就整条拒绝。"""
    if ':' in host:
        # 已经是归一后的 IPv6 字面量：不用再解析
        if not is_public_ip(host):
            raise NetworkPolicyError(
                '这个地址不是公网地址（回环/内网/保留段），不允许读取', 'web_blocked_private_address')
        return (host,)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise NetworkPolicyError(
                '这个地址不是公网地址（回环/内网/保留段），不允许读取', 'web_blocked_private_address')
        return (host,)
    resolve = resolver or RESOLVER
    try:
        infos = resolve(host, port)
    except Exception as exc:  # noqa: BLE001 - 解析失败即"读不了"，方向取拒绝
        raise NetworkPolicyError(
            '这个域名在本机解析不了（没有可用的公网地址），为了不把请求打到内网，'
            '这次没有读取', 'web_blocked_unresolved') from exc
    addresses = []
    for info in infos or ():
        try:
            address = str(info[4][0])
        except (IndexError, TypeError):
            continue
        if not address:
            continue
        if not is_public_ip(address):
            raise NetworkPolicyError(
                '这个域名指向内网/本机地址（回环、私网、链路本地或云元数据），不允许读取',
                'web_blocked_private_address')
        addresses.append(address)
    if not addresses:
        raise NetworkPolicyError(
            '这个域名解析不到任何地址，这次没有读取', 'web_blocked_unresolved')
    return tuple(addresses)


# ---------------------------------------------------------------- 打开连接

class _PinnedConnectionMixin:
    """把**已校验**的地址集合钉进连接：连的是校验过的 IP，说的是原来的域名。

    三个"不许变"：``host``/``port`` 仍是 URL 里的域名与端口（Host 头、TLS SNI、证书
    主机名校验都从它们来），证书校验一律保持系统默认（绝不关），只有拨号目标换成
    校验集合里的候选地址。

    实现细节（踩过的坑）：``http.client.HTTPConnection.__init__`` 会把自己实例上的
    ``_create_connection`` 属性设成 ``socket.create_connection``，**类级覆盖会被实例
    属性遮住**。所以这里在 ``__init__`` 里再绑一次自己的拨号函数，并且函数内部**当时**
    才去查 ``socket.create_connection``（测试替换它才有意义）。
    """

    pin_addresses: tuple = ()

    def _bind_pinned_connection(self, pin) -> None:
        self.pin_addresses = tuple(str(item) for item in (pin or ()))
        self._create_connection = self._create_pinned_connection

    def _create_pinned_connection(self, address, timeout=None, source_address=None):
        candidates = self.pin_addresses or ()
        if not candidates:
            return socket.create_connection(address, timeout, source_address)
        port = address[1] if len(address) > 1 else self.port
        last_error = None
        for candidate in candidates:
            try:
                return socket.create_connection((candidate, port), timeout, source_address)
            except OSError as exc:   # 一个候选连不上就换下一个（都在校验集合里）
                last_error = exc
                continue
        raise last_error if last_error is not None else OSError('没有可用的已校验地址')


class PinnedHTTPConnection(_PinnedConnectionMixin, http.client.HTTPConnection):
    """钉住地址的明文连接（Host 头仍是原域名）。"""

    def __init__(self, host, port=None, *, pin=(), timeout=None, **kwargs):
        super().__init__(host, port, timeout=timeout, **kwargs)
        self._bind_pinned_connection(pin)


class PinnedHTTPSConnection(_PinnedConnectionMixin, http.client.HTTPSConnection):
    """钉住地址的 TLS 连接：**证书校验保持开启**，SNI/证书主机名仍是原域名。"""

    def __init__(self, host, port=None, *, pin=(), timeout=None, context=None, **kwargs):
        super().__init__(host, port, timeout=timeout, context=context, **kwargs)
        self._bind_pinned_connection(pin)


class _Redirect(Exception):
    """内部信号：``_NoRedirect`` 处理器遇到 3xx（不跟随，交给上层逐跳校验）。"""

    def __init__(self, url: str, status: int):
        super().__init__(url)
        self.url = str(url)
        self.status = int(status)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """把"自动跟随重定向"换掉：每个 Location 都要先过 :func:`check_url`。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # pragma: no cover - 被 fetch 用
        raise _Redirect(newurl, code)

    def http_error_301(self, req, fp, code, msg, headers):
        raise _Redirect(headers.get('Location', ''), code)

    http_error_302 = http_error_303 = http_error_307 = http_error_308 = http_error_301


def ssl_context(verify_ssl: bool):
    """按配置造 SSL 上下文（与 provider 共用同一套 certifi 口径；取不到就系统默认）。"""
    try:
        from .providers import _make_ssl_context

        return _make_ssl_context(bool(verify_ssl))
    except Exception:  # noqa: BLE001 - provider 模块不可用时退到标准库
        return ssl.create_default_context() if verify_ssl else ssl._create_unverified_context()


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    """``http://`` 的钉住版本：连接的拨号目标换成已校验地址。"""

    def __init__(self, pin=()):
        super().__init__()
        self._pin = tuple(str(item) for item in (pin or ()))

    def http_open(self, req):
        pin = self._pin

        class _Connection(PinnedHTTPConnection):
            def __init__(self, host, **kwargs):
                super().__init__(host, pin=pin, **kwargs)

        return self.do_open(_Connection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """``https://`` 的钉住版本：同上，且证书校验上下文保持系统默认。"""

    def __init__(self, pin=(), context=None):
        super().__init__(context=context)
        self._pin = tuple(str(item) for item in (pin or ()))

    def https_open(self, req):
        pin = self._pin

        class _Connection(PinnedHTTPSConnection):
            def __init__(self, host, **kwargs):
                super().__init__(host, pin=pin, **kwargs)

        return self.do_open(_Connection, req, context=self._context)


def build_opener(*, verify_ssl: bool = True, proxies=None, pin=None, redirects: bool = False):
    """造 opener：只换掉"自动跟随重定向"，其余按 ``pin`` 决定。

    - ``pin`` 给了地址集合 → 用钉住的 HTTP/HTTPS handler：**只有校验过的地址能连**，
      代理 handler **不挂**（代理会自己解析目标，等于把校验作废；调用方必须先按
      :func:`proxy_for` 判定并给出 ``web_proxy_unsupported``）；
    - ``pin=None`` → 旧行为（保留 urllib 默认 handler，含系统代理），供**端点固定、
      不经模型输入**的搜索接口使用。

    ``redirects=True`` 只在 ``pin=None`` 时有意义：保留 urllib 的"自动跟随重定向"
    （搜索 API 的 POST 用，与原来的 ``urllib.request.urlopen`` 逐项一致，含系统代理）。
    逐跳校验的 GET 永远不跟随（每一跳都要先过 :func:`check_url`）。
    """
    handlers = [] if (redirects and pin is None) else [_NoRedirect()]
    if pin is None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context(verify_ssl)))
        if proxies is not None:
            handlers.append(urllib.request.ProxyHandler(proxies))
        return urllib.request.build_opener(*handlers)
    context = ssl_context(verify_ssl)
    handlers.append(_PinnedHTTPHandler(pin))
    handlers.append(_PinnedHTTPSHandler(pin, context=context))
    return urllib.request.build_opener(*handlers)


def dial(request, *, timeout, verify_ssl: bool = True, redirects: bool = False):
    """把**一条已经造好的请求**发出去：端点固定的搜索 API（POST）走这里。

    为什么需要它：`web_search` 的搜索 API 以前自己 ``urllib.request.urlopen``，
    那等于产品里的**第二处出网点** —— 验收层在 A 层只能替换一处，另一处悄悄走真
    网络（2026-10-31 `A-WEB-01` 实测 `web_search` 卡满 60 s）。现在 GET 的每一跳与
    POST 共用 :func:`build_opener` 造 opener、共用 :func:`_open` 拨号，"谁在出网"
    只剩一个答案。
    """
    opener = build_opener(verify_ssl=verify_ssl, redirects=redirects)
    return _open(opener, request, timeout)


def proxy_for(target: Target, *, proxies=None, proxy_bypass=None) -> str:
    """这条 URL 会不会走系统代理；会的话返回代理地址，不会返回空串。

    以 ``urllib.request.getproxies()``/``proxy_bypass`` 为准（和 urllib 自己一致），
    但**不**在这里放行：走代理时目标由代理解析，本机的地址校验就管不到真实连接了。
    """
    table = proxies if proxies is not None else urllib.request.getproxies()
    if not table:
        return ''
    proxy = str(table.get(target.scheme) or '')
    if not proxy:
        return ''
    bypass = proxy_bypass if proxy_bypass is not None else urllib.request.proxy_bypass
    try:
        if bypass(target.host):
            return ''
    except Exception:  # noqa: BLE001 - 判豁免失败时按"会走代理"处理（fail-closed）
        return proxy
    return proxy


def _open(opener, request, timeout):
    """**出网缝之二**：真正拨号的那一步 —— 产品里所有请求都从这里发出去。

    GET 的每一跳（:func:`fetch`）与搜索 API 的 POST（:func:`dial`）共用它。模块级
    名字，验收层替换它即可证明"本进程没有发出任何请求"，而 opener 的构造（钉地址、
    代理、TLS 上下文）仍然跑真代码。测试把它换成会炸的替身，证明"没有发出请求"。
    """
    return opener.open(request, timeout=timeout)


def _headers_of(response) -> dict:
    headers = getattr(response, 'headers', None)
    if headers is None:
        try:
            headers = response.info()
        except Exception:  # noqa: BLE001 - 没有头就当空
            headers = {}
    return headers if headers is not None else {}


def _status_of(response) -> int:
    status = getattr(response, 'status', None)
    if status is None:
        try:
            status = response.getcode()
        except Exception:  # noqa: BLE001
            status = 0
    return int(status or 0)


def _context_now(cancel, deadline):
    """显式参数优先，其次取当前执行作用域（web_fetch 的 handler 自己不传）。"""
    scope = tx.current_scope()
    if cancel is None and scope is not None:
        cancel = scope.cancel
    if deadline is None and scope is not None:
        deadline = scope.deadline
    return cancel, deadline


def _guard(cancel, deadline, what: str = '') -> None:
    """取消/超时的统一检查（顺序：先取消——用户按停就不要再考虑时间预算）。"""
    if cancel is not None and cancel.is_set():
        raise tx.ToolCancelled(tx.CANCEL_TEXT + (f'（{what}）' if what else ''))
    if deadline is not None and deadline.expired():
        raise tx.ToolTimeout(tx.TIMEOUT_TEXT + (f'（{what}）' if what else ''))


def _timeout_for(timeout, deadline):
    """单次 socket 超时：请求自己的 timeout 与剩余预算取小（两者都有就取最小）。"""
    values = [float(timeout)] if timeout else []
    if deadline is not None:
        left = deadline.remaining()
        if left is not None:
            values.append(max(0.1, float(left)))
    return min(values) if values else None


def _make_request(url: str, accept: str, headers) -> urllib.request.Request:
    merged = {'Accept': accept, 'User-Agent': 'Mozilla/5.0 (compatible; dsh-pet web_fetch)'}
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    return urllib.request.Request(url, headers=merged, method='GET')


def fetch(url, *, timeout: float, verify_ssl: bool = True, accept: str = _DEFAULT_ACCEPT,
          max_bytes: int = MAX_FETCH_BYTES, resolver=None, opener=None,
          cancel=None, deadline=None, headers=None, pin: bool = True,
          proxies=None, proxy_bypass=None, pin_log=None) -> HttpPayload:
    """读一个公网 URL：逐跳校验 + **按校验结果钉住连接** + 分块读 + 可取消。

    ``pin=True``（默认，`web_fetch` 用）：连接的拨号目标只能来自校验集合；若这条 URL
    会走系统代理，就无法提供同等约束（代理解析目标），直接抛
    ``web_proxy_unsupported`` —— 不假装兼容。``pin=False`` 只给**端点固定、不经模型
    输入**的搜索接口用（那些 URL 在编译期就定死，没有 SSRF 面）。

    **每一跳**都重做：地址校验（scheme/host/port + DNS 全部结果）、代理判定、地址钉住。
    ``pin_log`` 非空时逐跳记录 ``{'url','host','addresses'}``（不含凭据）。
    """
    cancel, deadline = _context_now(cancel, deadline)
    _guard(cancel, deadline, '读网页之前')
    accept = accept or _DEFAULT_ACCEPT
    fixed_opener = opener is not None
    next_url = url
    for _hop in range(MAX_REDIRECTS + 1):
        _guard(cancel, deadline, '发请求之前')
        target = check_url(next_url, resolver=resolver)          # 每一跳都重新校验
        if pin:
            proxy = proxy_for(target, proxies=proxies, proxy_bypass=proxy_bypass)
            if proxy:
                # 代理会自己解析目标：本机校验约束不到真实连接，等于把关卡作废。
                raise NetworkPolicyError(
                    '这条地址会走系统代理，而代理自己解析目标域名——本机无法保证'
                    '"连的就是校验过的那个地址"，所以没有读取。'
                    '要读公网网页，请让这条地址直连（把代理加进系统代理的例外/绕过列表）',
                    'web_proxy_unsupported')
        if pin_log is not None:
            pin_log.append({'url': target.url, 'host': target.host,
                            'addresses': tuple(target.addresses)})
        if not fixed_opener:
            # 每一跳都按**这一跳**的校验结果重新造 opener / 重新钉住地址
            # （重定向目标可能是另一个域名，沿用第一跳的地址就是绕过了校验）。
            opener = (build_opener(verify_ssl=verify_ssl, pin=target.addresses) if pin
                      else build_opener(verify_ssl=verify_ssl, proxies=proxies))
        request = _make_request(target.url, accept, headers)
        try:
            response = _open(opener, request, _timeout_for(timeout, deadline))
        except _Redirect as redirect:
            next_url = _redirect_url(redirect.url, target, redirect.status)
            continue
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, 'code', 0) or 0)
            exc_headers = getattr(exc, 'headers', None) or {}
            if status in REDIRECT_STATUSES and exc_headers.get('Location'):
                next_url = _redirect_url(exc_headers.get('Location'), target, status)
                continue
            raise FetchFailure('http', f'HTTP {status}', status=status,
                               retry_after=exc_headers.get('Retry-After')) from exc
        except urllib.error.URLError as exc:
            raise FetchFailure('transport', f'网络连接失败：{getattr(exc, "reason", exc)}') from exc
        except (OSError, ValueError) as exc:
            raise FetchFailure('transport', f'网络连接失败：{exc}') from exc
        try:
            status = _status_of(response)
            response_headers = _headers_of(response)
            location = response_headers.get('Location') if response_headers else None
            if status in REDIRECT_STATUSES:
                next_url = _redirect_url(location, target, status)
                continue
            if status >= 400:
                raise FetchFailure('http', f'HTTP {status}', status=status,
                                   retry_after=response_headers.get('Retry-After')
                                   if response_headers else None)
            raw = _read_body(response, max_bytes, cancel, deadline)
            content_type = str(response_headers.get('Content-Type', '') or '')                 if response_headers else ''
            return HttpPayload(raw=raw, url=target.url, status=status,
                               content_type=content_type, headers=dict(response_headers or {}))
        finally:
            try:
                response.close()
            except Exception:  # noqa: BLE001 - 关不掉不影响结果
                pass
    raise NetworkPolicyError('重定向次数太多，已经停下来了', 'web_too_many_redirects')


def _redirect_url(location, current: Target, status: int) -> str:
    """按当前 URL 解析 Location，返回下一跳 URL（校验与钉住在 :func:`fetch` 循环顶部做）。"""
    text = str(location or '').strip()
    if not text:
        # 3xx 但没有 Location 是**确定性**的坏响应：不重试（重打也不会变好）。
        raise FetchFailure('http', f'HTTP {status} 重定向没有给出地址', status=status)
    try:
        return urllib.parse.urljoin(current.url, text)
    except ValueError as exc:
        raise NetworkPolicyError(f'重定向地址解析不了（{exc}）', 'web_url_bad_host') from exc


def read_body(response, max_bytes: int, cancel=None, deadline=None) -> bytes:
    """公开的分块读（GET 与搜索 API 的 POST 共用一套"每块查取消/预算"）。

    没有显式 cancel/deadline 时取当前执行作用域（`web_fetch` / 搜索工具都在作用域里）。
    """
    cancel, deadline = _context_now(cancel, deadline)
    return _read_body(response, max_bytes, cancel, deadline)


def _read_body(response, max_bytes: int, cancel, deadline) -> bytes:
    """分块读响应体：每块之间查取消/预算，超过字节上限就停（不把整页读进内存）。"""
    limit = max(0, int(max_bytes))
    chunks: list = []
    used = 0
    while used < limit:
        _guard(cancel, deadline, '读网页内容时')
        try:
            chunk = response.read(min(READ_CHUNK_BYTES, limit - used))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # 半截响应（IncompleteRead）也是传输失败：可以重试，但不能当成"读完了"。
            raise FetchFailure('transport', f'读取网页内容失败：{exc}') from exc
        if not chunk:
            break
        chunks.append(chunk)
        used += len(chunk)
    return b''.join(chunks)


# ---------------------------------------------------------------- Retry-After

def parse_retry_after(value, *, now: Callable[[], float] | None = None) -> float | None:
    """``Retry-After`` → 秒数（**两种形态**：delta-seconds 与 HTTP-date）；解析不了 → ``None``。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return float(text)
    try:
        moment = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment is None:
        return None
    try:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=None)
            target = moment.timestamp()
        else:
            target = moment.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    current = float(now() if now is not None else time.time())
    return max(0.0, target - current)


# ---------------------------------------------------------------- 有界重试

def _retry_reason(failure: FetchFailure) -> str:
    if failure.kind == 'transport':
        return 'transport'
    return f'http_{failure.status}'


#: `fetch_with_retry` 的默认传输实现（在 `fetch` 定义之后绑定，见文件末尾）。
_DEFAULT_FETCH = None


def _retryable(failure: FetchFailure) -> bool:
    if failure.kind == 'transport':
        return True
    return failure.status in RETRYABLE_HTTP


def fetch_with_retry(url, *, policy=None, fetch: Callable | None = None,
                     sleep: Callable | None = None, rand: Callable | None = None,
                     now: Callable[[], float] | None = None,
                     cancel=None, deadline=None, **kwargs):
    """按 ``policy`` 重试一次 GET；返回 ``(payload, RetryReport)``。

    重试只覆盖**幂等读取**：传输失败与 429/503。取消、超时、4xx、其它 5xx 都不会
    重试（也不会被退避绕过）。

    **四种收口都留同一份台账**（:class:`RetryReport`）：成功返回 ``(payload, report)``；
    最终失败 / 被取消 / 预算耗尽时,同一个 report 挂在异常上（``exc.report``），
    调用方无论走哪条路都能拿到"试了几次、为什么、等了多久"。

    ``Retry-After`` 的语义（K5 返工）：它是**服务端**的等待要求，本地的退避上限
    ``max_delay`` 不许截短它。够等就等完整时长；超过 ``policy.max_wait``（本地允许的
    自动等待上限）或超过剩余预算，就**放弃自动重试**并如实返回——不会"等一小会儿
    再打一次"。
    """
    cancel, deadline = _context_now(cancel, deadline)
    if policy is None:
        policy = tx.current_retry_policy()
    do_fetch = fetch if fetch is not None else _DEFAULT_FETCH
    do_sleep = sleep or tx.sleep
    max_attempts = policy.max_attempts if policy is not None else 1
    attempts = 0
    reasons: list = []
    delays: list = []

    def _report(stopped: bool = False, stop_reason: str = '') -> tx.RetryReport:
        return tx.RetryReport(attempts=attempts, reasons=tuple(reasons),
                              delays=tuple(delays), stopped=stopped,
                              stop_reason=str(stop_reason or ''))

    def _raise(exc, *, stop_reason: str) -> None:
        try:
            exc.report = _report(stopped=True, stop_reason=stop_reason)
        except Exception:  # noqa: BLE001 - 挂台账是旁路，不许盖住真正的错误
            pass
        raise exc

    while True:
        try:
            _guard(cancel, deadline, '网络读取之前')
        except tx.ExecutionStop as stop:
            _raise(stop, stop_reason='cancel' if stop.code == tx.CODE_CANCELLED else 'budget')
        attempts += 1
        try:
            payload = do_fetch(url, cancel=cancel, deadline=deadline, **kwargs)
        except tx.ExecutionStop as stop:
            _raise(stop, stop_reason='cancel' if stop.code == tx.CODE_CANCELLED else 'budget')
        except FetchFailure as failure:
            if not _retryable(failure):
                _raise(failure, stop_reason='not_retryable')
            if attempts >= max_attempts:
                _raise(failure, stop_reason='attempts_exhausted')
            retry_after = parse_retry_after(failure.retry_after, now=now)
            # 先把这个失败的原因记进台账（哪怕随后决定不重试）：这是"试过什么"的事实。
            reasons.append(_retry_reason(failure))
            wait = policy.delay_for(attempts, retry_after=retry_after, rand=rand)
            if retry_after is not None and float(retry_after) > float(policy.max_wait):
                # 服务端要求的等待超过本地允许的自动等待上限：不打第二次，也不截短
                failure.retry_note = (
                    f'（服务端要求 {float(retry_after):.0f} 秒后再试，'
                    f'超过本地允许的自动等待上限 {float(policy.max_wait):.0f} 秒，'
                    '所以没有自动重试）')
                _raise(failure, stop_reason='retry_after_too_long')
            left = deadline.remaining() if deadline is not None else None
            if left is not None and wait > left:
                _raise(tx.ToolTimeout(
                    f'剩余时间不够等这次重试退避（要等 {wait:.1f} 秒，只剩 {left:.1f} 秒），'
                    '这一次没有继续重试'), stop_reason='budget')
            try:
                _guard(cancel, deadline, '重试退避之前')
            except tx.ExecutionStop as stop:
                _raise(stop, stop_reason='cancel' if stop.code == tx.CODE_CANCELLED else 'budget')
            if not do_sleep(wait):
                if cancel is not None and cancel.is_set():
                    _raise(tx.ToolCancelled(tx.CANCEL_TEXT + '（等重试的时候被停下的）'),
                           stop_reason='cancel')
                _raise(tx.ToolTimeout(tx.TIMEOUT_TEXT + '（等重试的时候时间用完了）'),
                       stop_reason='budget')
            delays.append(float(wait))
        else:
            return payload, _report()


#: 默认传输实现（`fetch_with_retry` 的 ``fetch=None`` 用它；测试可整条替换）。
_DEFAULT_FETCH = fetch
