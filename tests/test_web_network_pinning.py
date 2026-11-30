# -*- coding: utf-8 -*-
"""K5 返工轮（Astra 审查 3/4/5/8/9）反例：Retry-After、DNS pin、代理分类、POST 预算、台账。

守的边界：

3. `Retry-After` 是**服务端**的等待要求，本地的退避上限（``max_delay``）不许截短它：
   足够就等完整时长；超过总预算或本地允许等待上限就**放弃自动重试**并如实返回，
   不许"等一小会儿再打一次"。
4. 校验过的地址必须真的约束连接：直连候选只能来自校验集合，Host 头 / TLS SNI / 证书
   主机名仍是原域名，证书校验绝不关闭；每一跳重定向重新解析、重新钉住。
   代理路径的解析责任不同（代理自己解析目标），提供不了同等约束时**明确分类为不支持**。
5. 搜索 API 的付费 POST 与 GET 共享请求前检查、剩余预算和合作读取（但**永不重试**）。
8. 成功 / 失败 / 取消 / 预算耗尽都留下**同一份**有界台账；免费搜索主备引擎累计，
   并且区分"换引擎"与"同一个请求的重试"。
9. split-DNS / 代理这类"本机解析不了或代理自己解析"的情况要有明确分类与可懂错误，
   不许假兼容。

全部用注入的解析器与替身连接；不访问真实私网，也不发攻击载荷——只做防御性正常模拟。
"""

from __future__ import annotations

import socket
import ssl
import threading
import urllib.request

import pytest

from pet.chat import network_policy as np
from pet.chat import tool_execution as tx

PUBLIC_A = '93.184.216.34'
PUBLIC_B = '96.7.128.198'


def _resolver(mapping):
    def resolve(host, port, *args, **kwargs):
        key = str(host).lower()
        if key not in mapping:
            raise OSError('名字解析不了（测试替身）')
        return [(None, None, None, None, (address, port or 0))
                for address in mapping[key]]
    return resolve


PUBLIC = _resolver({'public.example': [PUBLIC_A],
                    'second.example': [PUBLIC_B],
                    'two.example': [PUBLIC_A, PUBLIC_B]})


def _payload(body=b'<html>ok</html>', status=200, url='http://public.example/x'):
    return np.HttpPayload(raw=body, url=url, status=status,
                          content_type='text/html', headers={})


class _Response:
    def __init__(self, status=200, headers=None, body=b'ok', url=''):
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


class _Opener:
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


# ---------------------------------------------------------------- 3. Retry-After 完整等待


def _failure(kind='transport', status=None, retry_after=None, message='连接被重置'):
    return np.FetchFailure(kind=kind, message=message, status=status, retry_after=retry_after)


class _Sleep:
    def __init__(self):
        self.calls = []

    def __call__(self, seconds):
        self.calls.append(float(seconds))
        return True


def _fetch(steps, policy, sleep=None, **kwargs):
    calls = []

    def fake_fetch(url, **kw):
        calls.append(url)
        step = steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    sleep = sleep or _Sleep()
    payload, report = np.fetch_with_retry('https://public.example/x', policy=policy,
                                          fetch=fake_fetch, sleep=sleep, **kwargs)
    return payload, report, calls, sleep


def test_retry_after_is_waited_in_full_even_longer_than_the_backoff_cap():
    """本地退避上限（max_delay=2s）不许把服务端要求的 6 秒截成 2 秒。"""
    policy = tx.RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=2.0, jitter=0.0,
                            max_wait=30.0)
    payload, report, calls, sleep = _fetch(
        [_failure(kind='http', status=503, retry_after=6.0), _payload()], policy)
    assert report.attempts == 2
    assert sleep.calls == [pytest.approx(6.0)]


def test_retry_after_beyond_the_local_wait_cap_stops_retrying_honestly():
    """超过本地允许等待上限：不打第二次，也不偷偷截短等一小会儿。"""
    policy = tx.RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=2.0, jitter=0.0,
                            max_wait=5.0)
    sleep = _Sleep()
    calls = []

    def fake_fetch(url, **kw):
        calls.append(url)
        raise _failure(kind='http', status=429, retry_after=60.0)

    with pytest.raises(np.FetchFailure) as excinfo:
        np.fetch_with_retry('https://public.example/x', policy=policy,
                            fetch=fake_fetch, sleep=sleep)
    assert len(calls) == 1
    assert sleep.calls == []
    note = str(getattr(excinfo.value, 'retry_note', '') or '')
    assert '没有自动重试' in note and '60' in note, note


def test_retry_after_beyond_the_remaining_budget_stops_retrying():
    policy = tx.RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=2.0, jitter=0.0,
                            max_wait=300.0)
    sleep = _Sleep()
    calls = []

    def fake_fetch(url, **kw):
        calls.append(url)
        raise _failure(kind='http', status=429, retry_after=120.0)

    with pytest.raises(tx.ToolTimeout):
        np.fetch_with_retry('https://public.example/x', policy=policy,
                            fetch=fake_fetch, sleep=sleep,
                            deadline=tx.Deadline(5.0))
    assert len(calls) == 1
    assert sleep.calls == []


def test_local_backoff_still_respects_its_own_cap():
    policy = tx.RetryPolicy(max_attempts=4, base_delay=1.0, max_delay=2.0, jitter=0.0,
                            max_wait=60.0)
    assert policy.delay_for(1, rand=lambda a, b: a) == pytest.approx(1.0)
    assert policy.delay_for(2, rand=lambda a, b: a) == pytest.approx(2.0)
    assert policy.delay_for(9, rand=lambda a, b: a) == pytest.approx(2.0)   # 封顶
    assert policy.delay_for(1, retry_after=30.0) == pytest.approx(30.0)     # 服务端不封顶


def test_retry_policy_validates_the_wait_cap():
    with pytest.raises(ValueError):
        tx.RetryPolicy(max_attempts=3, max_wait=-1.0)


# ---------------------------------------------------------------- 8. 统一台账


def test_success_keeps_a_bounded_report():
    policy = tx.RetryPolicy(max_attempts=3, base_delay=0.1, max_delay=1.0, jitter=0.0)
    payload, report, calls, _sleep = _fetch([_failure(), _payload()], policy)
    assert report.attempts == 2
    assert report.reasons == ('transport',)
    assert report.stopped is False
    meta = report.as_meta()
    assert set(meta) >= {'attempts', 'reasons', 'stopped'}
    assert 'https://' not in repr(meta)


def test_failure_carries_the_same_kind_of_report():
    policy = tx.RetryPolicy(max_attempts=2, base_delay=0.1, max_delay=1.0, jitter=0.0)
    calls = []

    def fake_fetch(url, **kw):
        calls.append(url)
        raise _failure()

    with pytest.raises(np.FetchFailure) as excinfo:
        np.fetch_with_retry('https://public.example/x', policy=policy,
                            fetch=fake_fetch, sleep=_Sleep())
    report = getattr(excinfo.value, 'report', None)
    assert report is not None
    assert report.attempts == 2
    assert report.reasons == ('transport',)


def test_cancel_and_budget_exhaustion_also_carry_a_report():
    policy = tx.RetryPolicy(max_attempts=3, base_delay=0.1, max_delay=1.0, jitter=0.0)

    def failing(url, **kw):
        raise _failure()

    cancel = threading.Event()

    def sleep_and_cancel(seconds):
        cancel.set()
        return False

    with pytest.raises(tx.ToolCancelled) as excinfo:
        np.fetch_with_retry('https://public.example/x', policy=policy, fetch=failing,
                            sleep=sleep_and_cancel, cancel=cancel)
    report = getattr(excinfo.value, 'report', None)
    assert report is not None and report.stopped is True
    assert report.reasons == ('transport',)

    with pytest.raises(tx.ToolTimeout) as excinfo2:
        np.fetch_with_retry('https://public.example/x', policy=policy, fetch=failing,
                            sleep=_Sleep(), deadline=tx.Deadline(0.0))
    report2 = getattr(excinfo2.value, 'report', None)
    assert report2 is not None and report2.stopped is True


def test_free_search_accumulates_engines_and_separates_fallback_from_retry(monkeypatch):
    from pet.chat import web_search as ws

    calls = []

    def fake_get(url, **kwargs):
        meta = kwargs.get('retry_meta')
        calls.append(url)
        if 'bing' in url:
            if meta is not None:
                meta.setdefault('calls', []).append(
                    {'attempts': 2, 'reasons': ['transport'], 'ok': False})
            raise ws.WebSearchError('HTTP 429')
        if meta is not None:
            meta.setdefault('calls', []).append(
                {'attempts': 1, 'reasons': [], 'ok': True})
        return '<html></html>', 'text/html'

    monkeypatch.setattr(ws, '_http_get', fake_get)
    meta: dict = {}

    class _Settings:
        engine = 'bing'
        max_results = 3

    ws.search('测试', _Settings(), timeout=5.0, verify_ssl=True, retry_meta=meta)
    summary = ws.summarize_retry_meta(meta)
    assert summary['attempts'] == 3           # 2（主引擎含 1 次重试）+ 1（备用）
    assert summary['engines'] == ('bing', 'baidu')
    assert summary['fallback'] is True
    assert '换了引擎' in summary['note'] or '备用' in summary['note']
    assert 'transport' in summary['reasons'] or '传输失败' in summary['note']


# ---------------------------------------------------------------- 4. DNS pin


def test_connection_class_pins_the_vetted_ip_and_keeps_host_and_verification():
    from pet.chat import network_policy as policy

    conn = policy.PinnedHTTPConnection('public.example:80', pin=(PUBLIC_A,))
    # Host 头来自 `conn.host`：必须是原域名，不是被钉住的 IP
    assert conn.host == 'public.example'
    assert conn.port == 80
    assert conn.pin_addresses == (PUBLIC_A,)

    recorded = []

    def fake_create(address, *args, **kwargs):
        recorded.append(address)
        raise OSError('stop-here')

    original = socket.create_connection
    socket.create_connection = fake_create
    try:
        with pytest.raises(OSError):
            conn.connect()
    finally:
        socket.create_connection = original
    assert recorded and recorded[0][0] == PUBLIC_A, recorded


def test_https_connection_keeps_sni_and_certificate_hostname_check():
    from pet.chat import network_policy as policy

    context = ssl.create_default_context()
    conn = policy.PinnedHTTPSConnection('public.example:443', pin=(PUBLIC_A,), context=context)
    assert conn.host == 'public.example'
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED

    captured = {}
    real_wrap = context.wrap_socket

    def fake_wrap(sock, server_hostname=None, **kwargs):
        captured['server_hostname'] = server_hostname
        raise OSError('stop-here')

    class _FakeSock:
        def setsockopt(self, *args):
            pass

        def settimeout(self, value):
            pass

        def close(self):
            pass

    original_create = socket.create_connection
    socket.create_connection = lambda address, *a, **k: _FakeSock()
    context.wrap_socket = fake_wrap
    try:
        with pytest.raises(OSError):
            conn.connect()
    finally:
        socket.create_connection = original_create
        context.wrap_socket = real_wrap
    assert captured.get('server_hostname') == 'public.example', captured


def test_fetch_tries_only_vetted_addresses_in_order():
    attempts = []

    def fake_create(address, *args, **kwargs):
        attempts.append(address[0])
        if address[0] == PUBLIC_A:
            raise OSError('first candidate refused')
        return _FakeConnectedSocket()

    class _FakeConnectedSocket:
        def __init__(self):
            self.closed = False

        def sendall(self, data):
            pass

        def makefile(self, *args, **kwargs):
            raise OSError('stop-here')

        def close(self):
            self.closed = True

        def settimeout(self, value):
            pass

        def setsockopt(self, *args):
            pass

    original = socket.create_connection
    socket.create_connection = fake_create
    try:
        with pytest.raises(np.FetchFailure):
            np.fetch('http://two.example/x', timeout=3.0, verify_ssl=True, resolver=PUBLIC,
                     proxies={})
    finally:
        socket.create_connection = original
    assert attempts[:2] == [PUBLIC_A, PUBLIC_B], attempts


def test_each_redirect_hop_is_repinned_to_that_hop_s_address():
    opener = _Opener({
        'http://public.example/start': _Response(302, {'Location': 'http://second.example/end'}),
        'http://second.example/end': _Response(200, {}, b'ok'),
    })
    pins: list = []
    payload = np.fetch('http://public.example/start', timeout=3.0, verify_ssl=True,
                       resolver=PUBLIC, opener=opener, pin_log=pins, proxies={})
    assert payload.status == 200
    assert [entry['host'] for entry in pins] == ['public.example', 'second.example']
    assert [entry['addresses'] for entry in pins] == [(PUBLIC_A,), (PUBLIC_B,)]


def test_pinned_fetch_works_on_a_public_host():
    opener = _Opener({'http://public.example/x': _Response(200, {}, b'<html>hi</html>')})
    payload = np.fetch('http://public.example/x', timeout=3.0, verify_ssl=True,
                       resolver=PUBLIC, opener=opener, proxies={})
    assert payload.status == 200 and payload.raw == b'<html>hi</html>'


def test_private_dns_answer_is_refused_before_any_connection():
    opener = _Opener({})
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.fetch('http://evil.example/x', timeout=3.0, verify_ssl=True,
                 resolver=_resolver({'evil.example': ['10.0.0.7']}), opener=opener, proxies={})
    assert excinfo.value.code == 'web_blocked_private_address'
    assert opener.requested == []


# ---------------------------------------------------------------- 4/9. 代理：明确不支持


def test_pinned_fetch_refuses_a_proxy_because_target_resolution_moves_away():
    opener = _Opener({})
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.fetch('http://public.example/x', timeout=3.0, verify_ssl=True, resolver=PUBLIC,
                 opener=opener, proxies={'http': 'http://127.0.0.1:3128'})
    assert excinfo.value.code == 'web_proxy_unsupported'
    assert '代理' in str(excinfo.value)
    assert opener.requested == [], '代理不支持时不许偷偷直连出去'


def test_pinned_fetch_refuses_the_ambient_system_proxy(monkeypatch):
    """上一条是"显式传了代理表"，这一条是"本机开着代理"的真实入口：``proxies=None``
    时判定取自 ``urllib.request.getproxies()``，同样必须在连接之前拒绝。

    两条合起来才覆盖两种开发机环境：没代理时走直连（本文件其余用例），有代理时
    诚实地说不读，而不是把校验过的地址交给代理解析。``proxy_bypass`` 也一并钉成
    「不豁免」——它在 Windows 上同样读注册表，否则这条用例又变成环境依赖。
    """
    monkeypatch.setattr(urllib.request, 'getproxies',
                        lambda: {'http': 'http://127.0.0.1:7890',
                                 'https': 'http://127.0.0.1:7890'})
    monkeypatch.setattr(urllib.request, 'proxy_bypass', lambda host: False)
    opener = _Opener({})
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.fetch('http://public.example/x', timeout=3.0, verify_ssl=True, resolver=PUBLIC,
                 opener=opener)
    assert excinfo.value.code == 'web_proxy_unsupported'
    assert '系统代理' in str(excinfo.value), str(excinfo.value)
    assert opener.requested == [], '走系统代理时不许偷偷直连出去'


def test_proxy_exemption_is_honoured_like_the_system_does():
    """系统 `proxy_bypass` 豁免的地址不算"走代理"：直连路径仍然可用。"""
    opener = _Opener({'http://public.example/x': _Response(200, {}, b'ok')})
    payload = np.fetch('http://public.example/x', timeout=3.0, verify_ssl=True,
                       resolver=PUBLIC, opener=opener,
                       proxies={'http': 'http://proxy.invalid:3128'},
                       proxy_bypass=lambda host: True)
    assert payload.status == 200


def test_unresolvable_host_is_classified_with_a_readable_reason():
    with pytest.raises(np.NetworkPolicyError) as excinfo:
        np.check_url('http://unknown.example/', resolver=_resolver({}))
    assert excinfo.value.code == 'web_blocked_unresolved'
    assert '解析' in str(excinfo.value)


# ---------------------------------------------------------------- 5. 付费 POST 与预算


def test_search_api_post_is_not_sent_after_cancel(monkeypatch):
    from pet.chat import web_search as ws

    def _boom(*args, **kwargs):
        raise AssertionError('取消之后不该发 POST')

    # 搜索 API 的 POST 与 GET 共用同一个拨号缝（`network_policy._open`）：
    # 从 2026-10-31 起它不再经过 `urllib.request.urlopen`，替换点必须钉在这里。
    monkeypatch.setattr(ws.np, '_open', _boom)
    cancel = threading.Event()
    cancel.set()
    with tx.execution_scope(cancel_event=cancel, deadline=None):
        with pytest.raises(tx.ToolCancelled):
            ws._http_post_json('https://api.bochaai.com/v1/web-search', {},
                               {'Authorization': 'Bearer x'}, timeout=5.0, verify_ssl=True)


def test_search_api_post_uses_the_remaining_budget_as_its_timeout(monkeypatch):
    from pet.chat import web_search as ws

    seen = {}

    class _Resp:
        def __init__(self):
            self._body = b'{}'

        def read(self, amount=None):
            chunk, self._body = self._body, b''
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_dial(opener, request, timeout=None, **kwargs):
        seen['timeout'] = timeout
        return _Resp()

    monkeypatch.setattr(ws.np, '_open', fake_dial)
    monkeypatch.setattr(ws.np, 'check_url', lambda url: np.Target('https', 'api.bochaai.com',
                                                                443, url, ('1.1.1.1',)))
    with tx.execution_scope(cancel_event=None, deadline=tx.Deadline(2.0)):
        ws._http_post_json('https://api.bochaai.com/v1/web-search', {},
                           {'Authorization': 'Bearer x'}, timeout=30.0, verify_ssl=True)
    # 配置的 30 秒被"剩余预算"压下来：既不是 30，也不超过预算
    assert seen['timeout'] is not None and 0.1 <= seen['timeout'] < 2.5, seen


def test_search_api_post_is_never_retried(monkeypatch):
    from pet.chat import web_search as ws

    calls = []

    class _Resp:
        def read(self, amount=None):
            return b'{"data": {"webPages": {"value": []}}}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_dial(opener, request, timeout=None, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError('连接被重置')
        return _Resp()

    monkeypatch.setattr(ws.np, '_open', fake_dial)
    monkeypatch.setattr(ws.np, 'check_url', lambda url: np.Target('https', 'api.bochaai.com',
                                                                443, url, ('1.1.1.1',)))
    with pytest.raises(ws.WebSearchError):
        ws._http_post_json('https://api.bochaai.com/v1/web-search', {},
                           {'Authorization': 'Bearer x'}, timeout=5.0, verify_ssl=True)
    assert len(calls) == 1, '搜索 API 的 POST 被自动重放了'


def test_body_read_stops_between_chunks_when_cancelled():
    """响应体按块读：块与块之间按停要立刻停（不是读完再判）。"""
    cancel = threading.Event()

    class _Streaming:
        def __init__(self):
            self.chunks = 1000
            self.read_calls = 0

        def read(self, amount=None):
            self.read_calls += 1
            if self.read_calls == 2:
                cancel.set()          # 第二块之后按停
            if self.chunks <= 0:
                return b''
            self.chunks -= 1
            return b'x' * 1024

        def close(self):
            pass

    response = _Streaming()
    with pytest.raises(tx.ToolCancelled):
        np.read_body(response, np.MAX_FETCH_BYTES, cancel=cancel)
    assert response.read_calls < 10, f'取消之后还在读：{response.read_calls} 次'


def test_body_read_stops_when_the_budget_runs_out():
    class _Streaming:
        def __init__(self):
            self.read_calls = 0

        def read(self, amount=None):
            self.read_calls += 1
            return b'x' * 1024

        def close(self):
            pass

    response = _Streaming()
    with pytest.raises(tx.ToolTimeout):
        np.read_body(response, np.MAX_FETCH_BYTES, deadline=tx.Deadline(0.0))
    assert response.read_calls <= 1
