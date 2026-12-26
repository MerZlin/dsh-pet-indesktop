# -*- coding: utf-8 -*-
"""K5：`web_fetch` 的 SSRF 防护——每次请求前与每次重定向都校验。

守的边界：

- **请求前**拒绝：非 http/https、空主机、坏端口、userinfo、十进制/十六进制/缩写形态的
  IPv4、回环、私网、链路本地、云元数据、保留/组播、IPv4/IPv6 映射与转换地址、
  云元数据的固定域名；
- **DNS 的每一个结果**都要是公网地址：任何一个不是就整条拒绝（混合解析也不许放行）；
- **每次重定向**重新校验 scheme/host/port/DNS（相对 Location 按当前 URL 解析）；
- 判定发生在**连接之前**：本地服务一个请求都收不到（不是"读完响应再拦"）；
- 公网正常路径不变：校验通过后照旧用 urllib 发请求（系统代理照旧生效）。

测试不访问真实外网，也不访问真实私网服务：解析器全部注入，传输用替身 opener；
唯一一个本地 HTTP 服务只用来证明"请求根本没发出去"。
"""

from __future__ import annotations

import http.server
import threading
import urllib.request

import pytest

from pet.chat import network_policy as np
from pet.chat import tool_execution as tx

PUBLIC_V4 = '93.184.216.34'
PUBLIC_V6 = '2606:2800:220:1:248:1893:25c8:1946'


@pytest.fixture(autouse=True)
def _no_ambient_system_proxy(monkeypatch):
    """把「本机开没开代理」从用例前提里剔掉：本文件一律按**无代理直连**跑。

    `urllib.request.build_opener()` 会给 opener 补一个默认 `ProxyHandler()`：代理表为
    空时它不注册任何 `*_open`、连 `opener.handlers` 都进不去；一旦本机配了系统代理
    它就把 `http_open`/`https_open` 挂到**钉住 handler 之前**，于是「钉住的路径不带
    代理」这类断言的结果只由开发机装没装 Clash 决定。Windows 上 `getproxies()` 还会
    读注册表（清空 `http_proxy` 等环境变量不够），所以这里直接替换它。

    「有系统代理时 pin=True 要拒绝」是另一条真实行为，由
    `test_pinned_fetch_refuses_the_ambient_system_proxy` 单独断言。
    """
    monkeypatch.setattr(urllib.request, 'getproxies', lambda: {})
    for name in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
                 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)


def _resolver(mapping):
    """注入的解析器：主机名 → 地址列表；没有登记的主机名按"解析失败"处理。"""

    def resolve(host, port, *args, **kwargs):
        key = str(host).lower()
        if key not in mapping:
            raise OSError('名字解析不了（测试替身）')
        return [(None, None, None, None, (address, port or 0))
                for address in mapping[key]]

    return resolve


PUBLIC = _resolver({'public.example': [PUBLIC_V4],
                    'v6.example': [PUBLIC_V6],
                    'mixed.example': [PUBLIC_V4, '10.0.0.7'],
                    'evil.example': ['10.0.0.7'],
                    'loop.example': ['127.0.0.1'],
                    'meta.example': ['169.254.169.254'],
                    'xn--r8jz45g.xn--zckzah': [PUBLIC_V4]})


# ---------------------------------------------------------------- 地址分类


@pytest.mark.parametrize('address', [
    '127.0.0.1', '127.255.255.254', '10.1.2.3', '172.16.0.1', '192.168.1.1',
    '169.254.169.254', '169.254.1.1', '0.0.0.0', '100.64.0.1', '192.0.2.5',
    '198.18.0.1', '224.0.0.1', '240.0.0.1', '255.255.255.255',
])
def test_non_public_ipv4_is_refused(address):
    assert np.is_public_ip(address) is False


@pytest.mark.parametrize('address', [
    '::1', '::', 'fe80::1', 'fc00::1', 'fd12:3456::1', 'ff02::1',
    '::ffff:127.0.0.1', '::ffff:10.0.0.1', '::127.0.0.1',
    '64:ff9b::7f00:1', '2002:7f00:1::', '2001:db8::1',
    'fd00:ec2::254',
])
def test_non_public_ipv6_is_refused(address):
    assert np.is_public_ip(address) is False


@pytest.mark.parametrize('address', [PUBLIC_V4, PUBLIC_V6, '8.8.8.8', '1.1.1.1'])
def test_public_addresses_are_allowed(address):
    assert np.is_public_ip(address) is True


# ---------------------------------------------------------------- URL 解析与主机校验


@pytest.mark.parametrize('url,code', [
    ('ftp://public.example/x', 'web_url_scheme'),
    ('file:///C:/Windows/win.ini', 'web_url_scheme'),
    ('gopher://public.example/', 'web_url_scheme'),
    ('http://', 'web_url_no_host'),
    ('http:///path', 'web_url_no_host'),
    ('http:public.example', 'web_url_no_host'),
    ('', 'web_url_no_host'),
    ('   ', 'web_url_no_host'),
    ('http://public.example:99999/', 'web_url_bad_port'),
    ('http://public.example:abc/', 'web_url_bad_port'),
    ('http://public.example:0/', 'web_url_bad_port'),
    ('http://user:secret@public.example/', 'web_url_userinfo'),
    ('http://public.example@127.0.0.1/', 'web_url_userinfo'),
    ('http://exa mple.com/', 'web_url_bad_host'),
    ('http://[::1/', 'web_url_bad_host'),
    ('http://public.example/x\nHost: 127.0.0.1', 'web_url_bad_host'),
])
def test_malformed_urls_are_refused_with_stable_codes(url, code):
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url(url, resolver=PUBLIC)
    assert excinfo.value.code == code


@pytest.mark.parametrize('url', [
    'http://127.0.0.1/', 'http://127.0.0.1:8080/admin',
    'http://localhost/', 'http://LOCALHOST./',
    'http://10.0.0.1/', 'http://172.16.1.1/', 'http://192.168.0.1/',
    'http://169.254.169.254/latest/meta-data/',
    'http://[::1]/', 'http://[fe80::1]/', 'http://[::ffff:127.0.0.1]/',
    'http://[64:ff9b::7f00:1]/', 'http://[2002:7f00:1::]/',
    'http://2130706433/',        # 十进制整数形态的 127.0.0.1
    'http://0x7f000001/',        # 十六进制
    'http://0x7f.0.0.1/',        # 混合进制
    'http://127.1/',             # 缩写形态
    'http://017700000001/',      # 八进制
    'http://100.100.100.200/',   # 阿里云元数据地址
])
def test_local_and_internal_targets_are_refused_before_any_request(url):
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url(url, resolver=PUBLIC)
    assert excinfo.value.code.startswith('web_blocked_')


@pytest.mark.parametrize('host_name', [
    'metadata.google.internal', 'metadata.goog', 'instance-data',
    'metadata.azure.internal',
])
def test_cloud_metadata_hostnames_are_refused_even_when_dns_lies(host_name):
    # 解析器故意给一个公网地址：固定域名必须在解析之前就被拒。
    lying = _resolver({host_name: [PUBLIC_V4]})
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url(f'http://{host_name}/computeMetadata/v1/', resolver=lying)
    assert excinfo.value.code.startswith('web_blocked_')


def test_dns_result_inside_private_range_is_refused():
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url('http://evil.example/', resolver=PUBLIC)
    assert excinfo.value.code == 'web_blocked_private_address'


def test_mixed_dns_results_are_refused_entirely():
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url('http://mixed.example/', resolver=PUBLIC)
    assert excinfo.value.code == 'web_blocked_private_address'


def test_datacenter_private_dns_is_refused():
    with pytest.raises(np.NetworkPolicyError):
        np.check_url('http://meta.example/', resolver=PUBLIC)


def test_unresolvable_host_fails_closed():
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url('http://unknown.example/', resolver=PUBLIC)
    assert excinfo.value.code == 'web_blocked_unresolved'


def test_public_host_passes_and_keeps_its_url():
    target = np.check_url('https://public.example/a?b=1', resolver=PUBLIC)
    assert target.scheme == 'https'
    assert target.host == 'public.example'
    assert target.port == 443
    assert target.url == 'https://public.example/a?b=1'
    assert target.addresses == (PUBLIC_V4,)


def test_default_ports_follow_the_scheme_and_explicit_ports_survive():
    assert np.check_url('http://public.example/', resolver=PUBLIC).port == 80
    assert np.check_url('http://public.example:8080/', resolver=PUBLIC).port == 8080
    assert np.check_url('https://public.example:8443/', resolver=PUBLIC).port == 8443


def test_idna_hosts_are_normalized_before_resolution():
    target = np.check_url('http://例え.テスト/', resolver=PUBLIC)
    assert target.host == 'xn--r8jz45g.xn--zckzah'
    assert target.addresses == (PUBLIC_V4,)


def test_trailing_dot_and_uppercase_do_not_bypass_the_check():
    with pytest.raises(np.NetworkPolicyError):
        np.check_url('http://LOCALHOST./', resolver=PUBLIC)
    assert np.check_url('http://PUBLIC.example./', resolver=PUBLIC).host == 'public.example'


# ---------------------------------------------------------------- 重定向


class _FakeResponse:
    """替身响应：状态码 + 头 + 正文。"""

    def __init__(self, status=200, headers=None, body=b'<html>hello</html>', url=''):
        self.status = status
        self.headers = dict(headers or {})
        self._body = body
        self._url = url

    def getcode(self):
        return self.status

    def geturl(self):
        return self._url

    def info(self):
        return self.headers

    def read(self, amount=None):
        if amount is None:
            data, self._body = self._body, b''
            return data
        chunk, self._body = self._body[:amount], self._body[amount:]
        return chunk

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """按 URL 回放响应；记录每一次真正发出的请求 URL。"""

    def __init__(self, mapping):
        self.mapping = dict(mapping)
        self.requested = []

    def open(self, request, timeout=None, **kwargs):
        url = request if isinstance(request, str) else request.full_url
        self.requested.append(url)
        step = self.mapping.get(url)
        if step is None:
            raise AssertionError(f'没有登记的替身响应：{url}')
        if isinstance(step, Exception):
            raise step
        return step


def test_redirect_to_a_private_address_is_refused_before_following_it():
    opener = _FakeOpener({
        'http://public.example/': _FakeResponse(302, {'Location': 'http://169.254.169.254/latest/'}),
    })
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.fetch('http://public.example/', timeout=5.0, verify_ssl=True,
                 resolver=PUBLIC, opener=opener, proxies={})
    assert excinfo.value.code.startswith('web_blocked_')
    # 只发出了第一条公网请求：重定向目标一个字节都没读。
    assert opener.requested == ['http://public.example/']


def test_redirect_to_another_scheme_is_refused():
    opener = _FakeOpener({
        'http://public.example/': _FakeResponse(301, {'Location': 'file:///C:/Windows/win.ini'}),
    })
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.fetch('http://public.example/', timeout=5.0, verify_ssl=True,
                 resolver=PUBLIC, opener=opener, proxies={})
    assert excinfo.value.code == 'web_url_scheme'


def test_relative_redirect_is_resolved_against_the_current_url():
    opener = _FakeOpener({
        'http://public.example/a/b': _FakeResponse(302, {'Location': '../c'}),
        'http://public.example/c': _FakeResponse(200, body=b'<html>ok</html>'),
    })
    payload = np.fetch('http://public.example/a/b', timeout=5.0, verify_ssl=True,
                       resolver=PUBLIC, opener=opener, proxies={})
    assert payload.status == 200
    assert payload.url == 'http://public.example/c'
    assert opener.requested == ['http://public.example/a/b', 'http://public.example/c']


def test_redirect_chain_is_capped():
    class _LoopOpener:
        def __init__(self):
            self.requested = []

        def open(self, request, timeout=None, **kwargs):
            url = request if isinstance(request, str) else request.full_url
            self.requested.append(url)
            return _FakeResponse(302, {'Location': f'/again{len(self.requested)}'})

    opener = _LoopOpener()
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.fetch('http://public.example/0', timeout=5.0, verify_ssl=True,
                 resolver=PUBLIC, opener=opener, proxies={})
    assert excinfo.value.code == 'web_too_many_redirects'
    assert len(opener.requested) == np.MAX_REDIRECTS + 1


def test_redirect_without_a_location_is_a_transport_failure():
    opener = _FakeOpener({'http://public.example/': _FakeResponse(302, {})})
    with pytest.raises(np.FetchFailure):
        np.fetch('http://public.example/', timeout=5.0, verify_ssl=True,
                 resolver=PUBLIC, opener=opener, proxies={})


def test_public_page_is_returned_unchanged():
    opener = _FakeOpener({
        'https://public.example/page': _FakeResponse(
            200, {'Content-Type': 'text/html; charset=utf-8'}, b'<html>\xe4\xbd\xa0\xe5\xa5\xbd</html>'),
    })
    payload = np.fetch('https://public.example/page', timeout=5.0, verify_ssl=True,
                       resolver=PUBLIC, opener=opener, proxies={})
    assert payload.status == 200
    assert payload.content_type.startswith('text/html')
    assert payload.raw == '<html>你好</html>'.encode('utf-8')


def test_body_beyond_the_byte_cap_is_not_read():
    body = b'x' * (np.MAX_FETCH_BYTES + 1000)
    opener = _FakeOpener({'http://public.example/big': _FakeResponse(200, {}, body)})
    payload = np.fetch('http://public.example/big', timeout=5.0, verify_ssl=True,
                       resolver=PUBLIC, opener=opener, proxies={})
    assert len(payload.raw) <= np.MAX_FETCH_BYTES


# ---------------------------------------------------------------- 连接前拦截（本地服务零请求）


class _CountingServer:
    def __init__(self):
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                body = b'<html>should never be reached</html>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_address[1]}/secret'


def test_local_server_receives_nothing_because_the_check_runs_before_connecting():
    with _CountingServer() as server:
        with pytest.raises(np.NetworkPolicyError) as excinfo:
            np.fetch(server.url, timeout=3.0, verify_ssl=True, proxies={})
        # 真实解析器也会把 127.0.0.1 判成回环：这里连 socket 都不该建立。
        assert excinfo.value.code.startswith('web_blocked_')
        assert server.hits == 0


# ---------------------------------------------------------------- 系统代理照旧


def test_opener_keeps_urllib_proxy_support_for_the_unpinned_path():
    """``pin=None``（端点固定的搜索接口）仍然沿用 urllib 的代理支持。

    ``ProxyHandler`` 只有在真的配了代理时才会挂 ``*_open`` 方法、进而出现在
    ``opener.handlers`` 里（本机没配代理时它本来就看不到），所以这里**显式**给一张
    代理表来断言"代理没被跳过"，而不是依赖环境。
    """
    import urllib.request

    opener = np.build_opener(verify_ssl=True, proxies={'http': 'http://proxy.invalid:3128'})
    assert any(isinstance(handler, urllib.request.ProxyHandler) for handler in opener.handlers)
    assert any(isinstance(handler, urllib.request.HTTPSHandler) for handler in opener.handlers)


def test_pinned_opener_never_carries_a_proxy_handler():
    """钉住的路径**不许**带代理 handler：带了就等于"校验归校验、连接归代理"。

    前提「本机没有系统代理」由模块级 autouse fixture 保证（见
    ``_no_ambient_system_proxy``）：``urllib.request.build_opener()`` 补的默认
    ``ProxyHandler()`` 在代理表为空时连 ``opener.handlers`` 都进不去，一旦本机配了
    代理就会把 ``http_open``/``https_open`` 挂在钉住 handler 之前——那样这条断言的
    结果只取决于开发机装没装代理客户端。
    """
    import urllib.request

    opener = np.build_opener(verify_ssl=True, pin=(PUBLIC_V4,),
                             proxies={'http': 'http://proxy.invalid:3128'})
    assert not any(isinstance(handler, urllib.request.ProxyHandler)
                   for handler in opener.handlers)
    kinds = {type(handler).__name__ for handler in opener.handlers}
    assert '_PinnedHTTPHandler' in kinds and '_PinnedHTTPSHandler' in kinds, kinds


# ---------------------------------------------------------------- 与注册表作用域合作


def test_fetch_checks_cancel_before_connecting():
    opener = _FakeOpener({})
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(tx.ToolCancelled):
        np.fetch('http://public.example/', timeout=5.0, verify_ssl=True,
                 resolver=PUBLIC, opener=opener, cancel=cancel, proxies={})
    assert opener.requested == []


def test_fetch_uses_the_ambient_execution_scope():
    opener = _FakeOpener({'http://public.example/': _FakeResponse(200, {}, b'ok')})
    cancel = threading.Event()
    cancel.set()
    with tx.execution_scope(cancel_event=cancel, deadline=None):
        with pytest.raises(tx.ToolCancelled):
            np.fetch('http://public.example/', timeout=5.0, verify_ssl=True,
                     resolver=PUBLIC, opener=opener, proxies={})
    assert opener.requested == []


def test_fetch_respects_an_expired_deadline_before_connecting():
    opener = _FakeOpener({})
    with pytest.raises(tx.ToolTimeout):
        np.fetch('http://public.example/', timeout=5.0, verify_ssl=True,
                 resolver=PUBLIC, opener=opener, deadline=tx.Deadline(0.0), proxies={})
    assert opener.requested == []
