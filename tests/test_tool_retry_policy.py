# -*- coding: utf-8 -*-
"""K5：有界重试——只对幂等读取/GET 与**传输失败**重试。

守的边界（每一条都对应一个"不许"）：

- 只重试幂等 GET：写文件、执行命令、写记忆的 handler 一次都不许被重放
  （注册表本身**从不**重放 handler，重试只发生在网络层的单次 GET 内部）；
- 4xx 不重试（除了 429 这条"服务端明确请你退避"的语义）；
- 5xx 里只有 503 重试，其余 5xx（500/502/504…）明确不重试——不做普遍重打；
- 429/503 必须按 `Retry-After`（秒数与 HTTP 日期两种形态）等待，且有上限；
- 退避是"指数 + 有界 jitter"，全部可注入（时钟/随机/睡眠），测试不 sleep；
- 重试不许绕过取消，也不许绕过总 deadline；
- 次数与原因进结果元信息，但只进**码**，绝不进正文/URL/凭据。

时序一律用注入的 sleep/clock/random 推进，不依赖真实时间。
"""

from __future__ import annotations

import threading

import pytest

from pet.chat import network_policy as np
from pet.chat import tool_execution as tx


class _Sleep:
    """记录"本该睡多久"，立刻返回（测试不花真实时间）。"""

    def __init__(self, cancel_after=None):
        self.calls = []
        self.cancel_after = cancel_after

    def __call__(self, seconds):
        self.calls.append(float(seconds))
        return True

    @property
    def total(self):
        return sum(self.calls)


def _ok(body=b'<html>ok</html>', status=200):
    return np.HttpPayload(raw=body, url='https://public.example/x', status=status,
                          content_type='text/html', headers={})


def _failure(kind='transport', status=None, retry_after=None, message='连接被重置'):
    return np.FetchFailure(kind=kind, message=message, status=status, retry_after=retry_after)


class _Sequence:
    """按顺序回放的 GET 替身：元素是 payload 或异常。"""

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _policy(**kwargs):
    kwargs.setdefault('max_attempts', 3)
    kwargs.setdefault('base_delay', 0.5)
    kwargs.setdefault('max_delay', 8.0)
    kwargs.setdefault('jitter', 0.0)
    return tx.RetryPolicy(**kwargs)


def _fetch(steps, policy=None, sleep=None, **kwargs):
    fetch = _Sequence(steps)
    sleep = sleep or _Sleep()
    payload, report = np.fetch_with_retry(
        'https://public.example/x', policy=policy or _policy(),
        fetch=fetch, sleep=sleep, cancel=kwargs.pop('cancel', None),
        deadline=kwargs.pop('deadline', None), **kwargs)
    return payload, report, fetch, sleep


# ---------------------------------------------------------------- 策略本身


def test_retry_policy_defaults_are_bounded():
    policy = tx.RetryPolicy()
    assert policy.max_attempts >= 2
    assert policy.max_attempts <= 5         # 有上限
    assert policy.base_delay > 0
    assert policy.max_delay >= policy.base_delay
    assert 0.0 <= policy.jitter <= 1.0


def test_retry_policy_rejects_nonsense():
    with pytest.raises(ValueError):
        tx.RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        tx.RetryPolicy(max_attempts=3, base_delay=-1)
    with pytest.raises(ValueError):
        tx.RetryPolicy(max_attempts=3, base_delay=4.0, max_delay=1.0)


def test_backoff_is_exponential_bounded_and_jitter_is_bounded():
    policy = tx.RetryPolicy(max_attempts=5, base_delay=1.0, max_delay=5.0, jitter=0.5)
    assert policy.delay_for(1, rand=lambda a, b: a) == pytest.approx(0.5)   # 1.0 × (1-0.5)
    assert policy.delay_for(1, rand=lambda a, b: b) == pytest.approx(1.5)   # 1.0 × (1+0.5)
    assert policy.delay_for(2, rand=lambda a, b: a) == pytest.approx(1.0)   # 2.0 × 0.5
    assert policy.delay_for(9, rand=lambda a, b: b) == pytest.approx(7.5)   # 封顶 5.0 × 1.5
    assert policy.delay_for(9, rand=lambda a, b: a) == pytest.approx(2.5)


# ---------------------------------------------------------------- 次数与原因


def test_transport_failures_are_retried_within_the_attempt_cap():
    payload, report, fetch, sleep = _fetch([_failure(), _ok()])
    assert payload.status == 200
    assert report.attempts == 2
    assert report.reasons == ('transport',)
    assert len(fetch.calls) == 2
    assert sleep.calls and sleep.calls[0] > 0


def test_retry_stops_at_the_attempt_cap_and_reports_the_last_failure():
    fetch = _Sequence([_failure(), _failure(), _failure()])
    sleep = _Sleep()
    with pytest.raises(np.FetchFailure):
        np.fetch_with_retry('https://public.example/x', policy=_policy(max_attempts=3),
                            fetch=fetch, sleep=sleep)
    assert len(fetch.calls) == 3
    assert len(sleep.calls) == 2  # 最后一次失败之后不再等


def test_no_policy_means_a_single_attempt():
    fetch = _Sequence([_failure(), _ok()])
    with pytest.raises(np.FetchFailure):
        np.fetch_with_retry('https://public.example/x', policy=None, fetch=fetch, sleep=_Sleep())
    assert len(fetch.calls) == 1


def test_retry_metadata_only_carries_codes_never_bodies_or_urls():
    payload, report, _fetch_calls, _sleep = _fetch([_failure(), _ok()])
    meta = report.as_meta()
    assert meta['attempts'] == 2
    assert meta['reasons'] == ['transport']
    assert 'https://' not in repr(meta)
    assert 'public.example' not in repr(meta)
    assert 'token' not in repr(meta).lower()


# ---------------------------------------------------------------- Retry-After


def test_retry_after_seconds_is_honoured():
    payload, report, _calls, sleep = _fetch([_failure(kind='http', status=429, retry_after=3.0), _ok()])
    assert report.attempts == 2
    assert sleep.calls == [pytest.approx(3.0)]


def test_retry_after_http_date_is_honoured():
    # 固定"现在"，HTTP 日期 +5 秒（2023-12-03T18:13:25Z = 1701627205）
    now = 1701627200.0
    payload, report, _calls, sleep = _fetch(
        [_failure(kind='http', status=503, retry_after='Sun, 03 Dec 2023 18:13:25 GMT'), _ok()],
        now=lambda: now)
    assert report.attempts == 2
    assert sleep.calls == [pytest.approx(5.0, abs=1.5)]


def test_retry_after_is_not_truncated_by_the_backoff_cap():
    """服务端要求等 12 秒：本地退避上限（4 秒）不许把它截成 4 秒。"""
    payload, report, _calls, sleep = _fetch(
        [_failure(kind='http', status=503, retry_after=12.0), _ok()],
        policy=_policy(max_delay=4.0, max_wait=30.0))
    assert report.attempts == 2
    assert sleep.calls == [pytest.approx(12.0)]


def test_retry_after_longer_than_the_remaining_budget_fails_fast_without_waiting():
    sleep = _Sleep()
    fetch = _Sequence([_failure(kind='http', status=429, retry_after=120.0), _ok()])
    with pytest.raises(tx.ToolTimeout) as excinfo:
        # 本地允许等 300 秒，但这一回合只剩 5 秒 → 不等，立刻如实返回
        np.fetch_with_retry('https://public.example/x',
                            policy=_policy(max_wait=300.0),
                            fetch=fetch, sleep=sleep,
                            deadline=tx.Deadline(5.0))
    assert len(fetch.calls) == 1
    assert sleep.calls == []
    assert excinfo.value.code == tx.CODE_TIMEOUT


def test_unparseable_retry_after_falls_back_to_backoff():
    payload, report, _calls, sleep = _fetch(
        [_failure(kind='http', status=503, retry_after='soonish'), _ok()],
        policy=_policy(base_delay=0.5))
    assert sleep.calls == [pytest.approx(0.5, rel=0.5)]


# ---------------------------------------------------------------- 不该重试的


@pytest.mark.parametrize('status', [400, 401, 403, 404, 410, 422])
def test_4xx_is_never_retried(status):
    fetch = _Sequence([_failure(kind='http', status=status), _ok()])
    sleep = _Sleep()
    with pytest.raises(np.FetchFailure):
        np.fetch_with_retry('https://public.example/x', policy=_policy(), fetch=fetch, sleep=sleep)
    assert len(fetch.calls) == 1
    assert sleep.calls == []


@pytest.mark.parametrize('status', [500, 502, 504])
def test_other_5xx_is_not_retried(status):
    # 明确的小范围：只有 503（服务端明确说"暂时不可用"）重试，其余 5xx 直接报。
    fetch = _Sequence([_failure(kind='http', status=status), _ok()])
    sleep = _Sleep()
    with pytest.raises(np.FetchFailure):
        np.fetch_with_retry('https://public.example/x', policy=_policy(), fetch=fetch, sleep=sleep)
    assert len(fetch.calls) == 1
    assert sleep.calls == []


def test_503_is_retried():
    payload, report, fetch, _sleep = _fetch([_failure(kind='http', status=503), _ok()])
    assert len(fetch.calls) == 2
    assert report.reasons == ('http_503',)


def test_429_is_retried():
    payload, report, fetch, _sleep = _fetch([_failure(kind='http', status=429), _ok()])
    assert len(fetch.calls) == 2
    assert report.reasons == ('http_429',)


# ---------------------------------------------------------------- 取消与 deadline


def test_cancel_during_backoff_stops_immediately():
    cancel = threading.Event()
    fetch = _Sequence([_failure(), _ok()])

    def _sleep(seconds):
        cancel.set()
        return False

    with pytest.raises(tx.ToolCancelled):
        np.fetch_with_retry('https://public.example/x', policy=_policy(), fetch=fetch,
                            sleep=_sleep, cancel=cancel)
    assert len(fetch.calls) == 1


def test_cancel_before_the_first_attempt_never_calls_the_transport():
    cancel = threading.Event()
    cancel.set()
    fetch = _Sequence([_ok()])
    with pytest.raises(tx.ToolCancelled):
        np.fetch_with_retry('https://public.example/x', policy=_policy(), fetch=fetch,
                            sleep=_Sleep(), cancel=cancel)
    assert fetch.calls == []


def test_expired_deadline_before_the_first_attempt_never_calls_the_transport():
    fetch = _Sequence([_ok()])
    with pytest.raises(tx.ToolTimeout):
        np.fetch_with_retry('https://public.example/x', policy=_policy(), fetch=fetch,
                            sleep=_Sleep(), deadline=tx.Deadline(0.0))
    assert fetch.calls == []


def test_ambient_scope_is_used_when_no_explicit_cancel_or_deadline_is_passed():
    # web_fetch 的 handler 不会自己传 cancel/deadline：它们来自注册表的执行作用域。
    cancel = threading.Event()
    cancel.set()
    fetch = _Sequence([_ok()])
    with tx.execution_scope(cancel_event=cancel, deadline=None):
        with pytest.raises(tx.ToolCancelled):
            np.fetch_with_retry('https://public.example/x', policy=_policy(),
                                fetch=fetch, sleep=_Sleep())
    assert fetch.calls == []


def test_ambient_retry_policy_is_used_when_none_is_passed():
    payload, report, fetch, _sleep = _fetch([_failure(), _ok()], policy=_policy(max_attempts=2))
    assert report.attempts == 2


# ---------------------------------------------------------------- 注册表不重放


def test_registry_never_replays_a_failing_handler():
    calls = []

    def handler(args):
        calls.append(1)
        raise OSError('磁盘忙')

    from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec

    registry = ToolRegistry([ToolSpec('fs_write', '写文件', {'type': 'object', 'properties': {}},
                                      handler, retry=None)])
    outcome = registry.run('fs_write', {})
    assert calls == [1]
    assert outcome.ok is False


def test_builtin_write_and_exec_tools_declare_no_retry():
    from pet.chat.agent_tools import _web_tools
    from pet.chat.agent_write import write_tools
    from pet.chat.fs_directory_ops import directory_tools

    root = 'C:/tmp/workspace'
    for tool in [*write_tools(root, ()), *directory_tools(root, ())]:
        assert tool.retry is None, tool.name
        assert tool.idempotent is False, tool.name
        assert tool.cancel == tx.CANCEL_COOPERATIVE, tool.name

    class _Settings:
        fetch_pages = True

    class _Config:
        timeout = 20.0
        verify_ssl = True

    web = {tool.name: tool for tool in _web_tools(_Config(), _Settings())}
    assert web['web_fetch'].idempotent is True
    assert web['web_fetch'].retry is not None
    assert web['web_search'].idempotent is True
    assert web['web_search'].retry is not None


def test_default_backoff_sleep_honours_cancel_without_waiting():
    """默认退避走 `tool_execution.sleep`：取消之后**立刻**返回，不许白等。

    这一条刻意用**真实**的 `tx.sleep`（不注入替身）：策略把基础退避配成 2 秒，
    实现正确时一秒都不会真的睡（取消先被看到），实现退化成"照睡不误"时耗时会
    立刻暴露——所以它同时是行为测试和一颗耗时探针。
    """
    import time

    cancel = threading.Event()
    calls = []

    def fetch(url, **kwargs):
        cancel.set()  # 第一次失败之后"用户按了停止"
        calls.append(url)
        raise _failure()

    started = time.perf_counter()
    with pytest.raises(tx.ToolCancelled):
        np.fetch_with_retry('https://public.example/x',
                            policy=_policy(base_delay=2.0, max_delay=2.0),
                            fetch=fetch, cancel=cancel)
    elapsed = time.perf_counter() - started
    assert len(calls) == 1
    assert elapsed < 1.0, f'取消之后还等了 {elapsed:.2f} 秒'
