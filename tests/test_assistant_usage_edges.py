# -*- coding: utf-8 -*-
"""K7 返工（Astra P2-2 与测试缺口）：记账的**边界**必须恰好一次、不重不漏。

四类反例，全部在公共 seam 上：

1. **线程隔离**：真实规划轮（生成线程）与后台 `_complete_json`（压缩/记忆提炼线程）
   并发时，暂存的 usage 不许串账，取走即清空；
2. **收到响应就入账**：usage 有效但 `choices` 空/消息结构畸形时，`_complete_json` 抛错
   也必须把已经拿到的用量记上（那一次请求真的发生过）；而**零请求**（取消先赢、
   网络失败）不许记成"未提供"；
3. **恰好一次**：流式取消、`GeneratorExit`、读异常三种收尾各记一次，不重复；
4. **侧车恰好一次**：多个 meter 并发 finish、重复 finish 不重复入账；删会话不动
   另一个实例同 ID 的侧车。

不联网、不需要凭据：只把 `_open` 换成本地字节，SSE/JSON 解析与全部编排都是生产代码。
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import usage as usage_mod  # noqa: E402
from pet.chat import agent_tools as agent_tools_mod  # noqa: E402
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec  # noqa: E402
from pet.chat.providers import (  # noqa: E402
    OpenAICompatibleProvider,
    ProviderError,
    stash_usage,
    take_response_received,
    take_stashed_usage,
)
from pet.config import Config  # noqa: E402

SESSION = "sess-edges"
USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


# ---------------------------------------------------------------- 替身


class _FakeResponse:
    """`urlopen` 的最小替身：`chunks` 里的元素可以是字节，也可以是异常（原样抛出）。"""

    def __init__(self, body: bytes = b"", *, chunks=None) -> None:
        self._body = body
        self._chunks = list(chunks or [])
        self._pos = 0
        self.status = 200

    def read(self, size: int = -1) -> bytes:
        if self._chunks:
            item = self._chunks.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        pass


def _sse(*payloads) -> bytes:
    lines = []
    for payload in payloads:
        lines.append("data: " + json.dumps(payload, ensure_ascii=False))
        lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _content(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": None}]}


def _with_usage(usage) -> dict:
    return {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": usage}


def _probe_registry(ran):
    def handler(_args):
        ran.append(1)
        return ToolOutcome("探针完成")

    return ToolRegistry([ToolSpec(
        "probe", "探针", {"type": "object", "properties": {}}, handler,
        timeout_s=30.0, idempotent=True)])


class _PlannerProvider(OpenAICompatibleProvider):
    """规划请求回 JSON、最终回答回 SSE；两者都可脚本化。"""

    def __init__(self, *, planner_body, answer_body=b"") -> None:
        self.planner_body = planner_body
        self.answer_body = answer_body
        self.planner_calls = 0
        self.answer_calls = 0

    def _open(self, payload, config, accept, on_submit=None):
        if on_submit is not None:
            on_submit()
        if accept == "text/event-stream":
            self.answer_calls += 1
            if isinstance(self.answer_body, Exception):
                raise self.answer_body
            if isinstance(self.answer_body, _FakeResponse):
                return self.answer_body
            return _FakeResponse(self.answer_body)
        self.planner_calls += 1
        if isinstance(self.planner_body, Exception):
            raise self.planner_body
        return _FakeResponse(self.planner_body)


def _config(cfg, meter):
    provider_config = cfg.chat_settings().active_config
    provider_config.usage_sink = meter
    provider_config.agent = None
    return provider_config


def _meter(cfg, turn_id="t1", session_id=SESSION):
    return usage_mod.UsageMeter(cfg, session_id=session_id, turn_id=turn_id)


def _drain(provider, config, *, cancel_after=None):
    parts = []
    cancel = threading.Event()
    generator = provider.stream(
        [{"role": "user", "content": "你好"}], config, cancel)
    for index, item in enumerate(generator):
        if isinstance(item, str):
            parts.append(item)
        if cancel_after is not None and index + 1 >= cancel_after:
            cancel.set()
            generator.close()   # 消费端提前关闭 → GeneratorExit
            break
    return "".join(parts)


@pytest.fixture(autouse=True)
def _restore_registry():
    original = agent_tools_mod.build_registry
    yield
    agent_tools_mod.build_registry = original


# ---------------------------------------------------------------- 1. 线程隔离


def test_the_usage_stash_is_per_thread_and_cleared_after_take(tmp_path):
    """真实 `_complete_json` 在两个线程里各拿到自己的 usage，互不串账。"""
    local = threading.local()

    class _ThreadProvider(OpenAICompatibleProvider):
        def _open(self, payload, config, accept, on_submit=None):
            if on_submit is not None:
                on_submit()
            body = json.dumps(
                {"choices": [{"message": {"content": ""}}],
                 "usage": getattr(local, "usage", None)}).encode("utf-8")
            return _FakeResponse(body)

    provider = _ThreadProvider()
    results: dict[str, dict] = {}
    barrier = threading.Barrier(2)

    def worker(name: str, usage: dict):
        local.usage = usage
        config = Config(base=tmp_path / name).chat_settings().active_config
        barrier.wait(10)
        provider._complete_json({"messages": []}, config, None)
        results[name] = take_stashed_usage(provider)

    threads = [
        threading.Thread(target=worker, args=("a", {"prompt_tokens": 1, "completion_tokens": 1,
                                                   "total_tokens": 2})),
        threading.Thread(target=worker, args=("b", {"prompt_tokens": 90, "completion_tokens": 9,
                                                   "total_tokens": 99})),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    # 谁先谁后不重要：两边的读数必须各自是自己的（不能都是同一个值）
    totals = sorted(item["total_tokens"] for item in results.values())
    assert totals == [2, 99], results
    # 取走即清空：同一线程再取一次是 None
    assert take_stashed_usage(provider) is None
    stash_usage(provider, {"prompt_tokens": 5})
    assert take_stashed_usage(provider)["prompt_tokens"] == 5
    assert take_stashed_usage(provider) is None


def test_a_background_complete_json_does_not_book_into_the_turn(tmp_path):
    """后台旁路（压缩/记忆提炼）借同一个 provider_config，但不许算进本回合。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    provider = _PlannerProvider(planner_body=json.dumps(
        {"choices": [{"message": {"content": "摘要"}}], "usage": USAGE}).encode("utf-8"))
    provider_config = _config(cfg, meter)

    done = threading.Event()

    def background():
        provider._complete_json({"messages": []}, provider_config, None)
        # 后台路径只暂存、不取走 → 不进本回合
        done.set()

    thread = threading.Thread(target=background)
    thread.start()
    assert done.wait(20)
    thread.join(20)

    meter.finish()
    assert meter.snapshot().turn.requests == 0
    assert meter.snapshot().turn.missing == 0
    assert meter.snapshot().cumulative is None, "后台旁路的用量不该入助手的账"


# ---------------------------------------------------------------- 2. 收到响应就入账


def test_a_valid_usage_with_empty_choices_still_counts(tmp_path):
    """P2-2：usage 有效但 `choices` 为空 → 规划失败，可**用量照记**。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    ran: list = []
    agent_tools_mod.build_registry = lambda config: _probe_registry(ran)
    provider = _PlannerProvider(
        planner_body=json.dumps({"choices": [], "usage": USAGE}).encode("utf-8"),
        answer_body=_sse(_content("答完")))

    _drain(provider, _config(cfg, meter))

    snapshot = meter.snapshot()
    assert provider.planner_calls >= 1
    assert snapshot.turn.prompt == 100, snapshot.turn
    assert snapshot.turn.total == 120, snapshot.turn
    # 规划请求的用量记实数；最终回答那次没给 usage，所以只该多一次"未提供"
    assert snapshot.turn.requests + snapshot.turn.missing == 2, snapshot.turn
    assert snapshot.turn.requests == 1, snapshot.turn


def test_an_unparsable_message_body_with_usage_still_counts(tmp_path):
    """消息结构畸形（缺 message）也必须把已经拿到的用量记上。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    ran: list = []
    agent_tools_mod.build_registry = lambda config: _probe_registry(ran)
    provider = _PlannerProvider(
        planner_body=json.dumps({"choices": [{"delta": "x"}], "usage": USAGE}).encode("utf-8"),
        answer_body=_sse(_content("答完")))

    _drain(provider, _config(cfg, meter))

    assert meter.snapshot().turn.total == 120, meter.snapshot().turn


def test_a_response_without_usage_counts_as_not_provided_once(tmp_path):
    """收到了响应但没给 usage → 记一次"未提供"（不是 0，也不是不计）。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    ran: list = []
    agent_tools_mod.build_registry = lambda config: _probe_registry(ran)
    provider = _PlannerProvider(
        planner_body=json.dumps({"choices": []}).encode("utf-8"),
        answer_body=_sse(_content("答完")))

    _drain(provider, _config(cfg, meter))

    snapshot = meter.snapshot()
    assert snapshot.turn.missing >= 1
    assert snapshot.turn.total is None


def test_a_network_failure_before_any_response_records_nothing(tmp_path):
    """零请求 / 请求没到达：既不算用量，也不许记成"未提供"。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    ran: list = []
    agent_tools_mod.build_registry = lambda config: _probe_registry(ran)
    provider = _PlannerProvider(
        planner_body=ProviderError("网络连接失败"),
        answer_body=ProviderError("网络连接失败"))

    with pytest.raises(ProviderError):
        _drain(provider, _config(cfg, meter))

    snapshot = meter.snapshot()
    assert snapshot.turn.requests == 0, snapshot.turn
    assert snapshot.turn.missing == 0, f"零请求被记成未提供了：{snapshot.turn}"


def test_a_precancelled_turn_sends_no_request_and_records_nothing(tmp_path):
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    ran: list = []
    agent_tools_mod.build_registry = lambda config: _probe_registry(ran)
    provider = _PlannerProvider(
        planner_body=json.dumps({"choices": []}).encode("utf-8"),
        answer_body=_sse(_content("不该出现")))
    cancel = threading.Event()
    cancel.set()

    assert list(provider.stream(
        [{"role": "user", "content": "你好"}], _config(cfg, meter), cancel)) == []
    assert provider.planner_calls == 0 and provider.answer_calls == 0
    meter.finish()
    snapshot = meter.snapshot()
    assert snapshot.turn.requests == 0 and snapshot.turn.missing == 0
    assert snapshot.cumulative is None


# ---------------------------------------------------------------- 3. 流式收尾恰好一次


def test_a_cancelled_stream_books_its_usage_exactly_once(tmp_path):
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    provider = _PlannerProvider(
        planner_body=b"{}",
        answer_body=_sse(_content("第一段"), _content("第二段"), _with_usage(USAGE)))

    _drain(provider, _config(cfg, meter), cancel_after=1)

    snapshot = meter.snapshot()
    assert snapshot.turn.requests + snapshot.turn.missing == 1, snapshot.turn
    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None
    assert record.requests + record.missing == 1, record
    assert (record.total or 0) in (0, 120), record


def test_a_generator_exit_books_exactly_once(tmp_path):
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    provider = _PlannerProvider(
        planner_body=b"{}",
        answer_body=_sse(_content("一段"), _with_usage(USAGE)))
    config = _config(cfg, meter)
    generator = provider.stream([{"role": "user", "content": "你好"}], config,
                                threading.Event())
    first = next(item for item in generator if isinstance(item, str))
    assert isinstance(first, str)
    generator.close()  # GeneratorExit

    snapshot = meter.snapshot()
    assert snapshot.turn.requests + snapshot.turn.missing == 1, snapshot.turn
    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None and record.requests + record.missing == 1


def test_a_stream_read_error_books_exactly_once(tmp_path):
    """读流出错（连接被重置）→ 这一次请求仍算一次，且只算一次。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    provider = _PlannerProvider(planner_body=b"{}")
    provider.answer_body = _FakeResponse(chunks=[
        ("data: " + json.dumps(_content("一段"), ensure_ascii=False) + "\n\n").encode("utf-8"),
        OSError("connection reset by peer"),
    ])

    with pytest.raises((OSError, ProviderError)):
        _drain(provider, _config(cfg, meter))

    snapshot = meter.snapshot()
    assert snapshot.turn.requests + snapshot.turn.missing == 1, snapshot.turn
    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None
    assert record.requests + record.missing == 1, record


# ---------------------------------------------------------------- 4. 侧车恰好一次


def test_two_meters_of_the_same_session_book_exactly_once(tmp_path):
    cfg = Config(base=tmp_path)
    meters = [_meter(cfg, turn_id=f"t{index}") for index in range(2)]
    for meter in meters:
        meter.record("answer", {"prompt_tokens": 10, "completion_tokens": 0,
                                "total_tokens": 10})

    threads = [threading.Thread(target=meter.finish) for meter in meters]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None
    assert record.total == 20, f"并发收口重复入账了：{record}"
    assert record.requests == 2


def test_repeated_finish_never_double_books(tmp_path):
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})
    assert meter.finish() is True
    assert meter.finish() is True
    assert meter.finish() is True
    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None and record.total == 10, record


def test_concurrent_finish_of_one_meter_books_exactly_once(tmp_path, monkeypatch):
    """两个线程同时收口同一 meter，不能拿走同一份 pending 并重复入账。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 10, "completion_tokens": 0,
                            "total_tokens": 10})
    real_merge = usage_mod._merge_into_sidecar
    both_read_pending = threading.Barrier(2)

    def gated_merge(*args, **kwargs):
        try:
            both_read_pending.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            # 串行化之后第二个 finish 会看到空 pending，不再进入写盘。
            pass
        return real_merge(*args, **kwargs)

    monkeypatch.setattr(usage_mod, "_merge_into_sidecar", gated_merge)
    threads = [threading.Thread(target=meter.finish) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
        assert not thread.is_alive()

    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None
    assert record.total == 10, f"同一差额被并发 finish 重复入账：{record}"
    assert record.requests == 1


def test_deleting_a_session_never_touches_another_instances_sidecar(tmp_path):
    """两个实例同 ID：删掉 A 的会话，不许动 B 的侧车。"""
    from pet.chat.session_store import SessionStore

    cfg = Config(base=tmp_path)
    other_cfg = Config(base=tmp_path)
    local = usage_mod.UsageMeter(cfg, session_id=SESSION, turn_id="t-local")
    local.record("answer", {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4})
    local.finish()
    remote = usage_mod.UsageMeter(
        other_cfg, session_id=SESSION, turn_id="t-remote", instance_id="slot-7")
    remote.record("answer", {"prompt_tokens": 30, "completion_tokens": 10,
                             "total_tokens": 40})
    remote.finish()
    remote_path = usage_mod.usage_path(
        other_cfg, SESSION, instance_id="slot-7")
    assert remote_path is not None and remote_path.is_file()

    store = SessionStore(cfg.dir)
    session = store.create("assistant", "openai-main", "prompt")
    session.session_id = SESSION
    store.save(session)
    assert store.flush(timeout=20) is True
    assert store.delete(session) is True
    assert store.flush(timeout=20) is True

    assert remote_path.is_file(), "删会话把另一个实例的侧车带走了"
    assert usage_mod.read_session_usage(
        other_cfg, SESSION, instance_id="slot-7").total == 40
    assert usage_mod.read_session_usage(cfg, SESSION).total == 4


def test_time_budget_of_the_edges_suite_stays_sane(tmp_path):
    """这条只是把上面的时间预算显式化：整套边界用例不该靠长时间等待。"""
    started = time.monotonic()
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", USAGE)
    assert meter.finish() is True
    assert time.monotonic() - started < 5.0
