# -*- coding: utf-8 -*-
"""D5 上下文溢出自动恢复 + D6 多模型失败降级（对标 HARNESS-GAP §P1-5 / §P1-6）。

两条缺口（取证 `HARNESS-GAP-2026-10-31.md` §1.1 第 7 行 / 第 19 行）：

* **D5**「有滚动摘要，没有『溢出错误 → 压缩 → 重试』」：provider 收到上下文超限类错误时
  这一轮直接废掉——而**同一批消息**裁掉早期历史本来还能答。
* **D6**「主模型挂了就这一轮废掉」：没有降级链，用户只能自己去设置里换模型重发。

四条硬规（本文件逐条有用例）：

1. **只重试一次**（`OVERFLOW_RECOVERIES` / `MODEL_FALLBACKS` 写死为 1），任何循环都是
   烧钱的入口；
2. **不许静默**：压缩与降级都必须在流里留一句**看得懂的中文**（`StreamEvent('status')`
   → 气泡 activity → 随回答落盘），并留下终止原因码；
3. **压缩/裁剪复用既有引擎**：`pet.chat.compaction` 的确定性降级摘要
   （`render_degraded_history`）与 `pet.assistant.context_spill.Spiller.compact_marker`，
   **不造第二套压缩**，也不新增任何模型请求；
4. **凭据不进回声/日志**：话术只带分类与 provider 显示名，绝不带端点、key 或服务端错误
   原文（原文照旧过既有凭据闸 `agent_progress.safe_error_text`）。

本文件不建 QApplication、不碰面板：走的是 provider 的真实 `stream()` 编排。
"""

from __future__ import annotations

import json
import logging
import threading

import pytest

from pet.assistant import terminal_report as report_mod
from pet.assistant import turn_journal as journal
from pet.chat import agent_progress as ap
from pet.chat import compaction
from pet.chat import terminal_reason as reason
from pet.chat.models import ChatSettings, ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider, ProviderError, StreamEvent

#: 真实 DeepSeek 口径的溢出错误正文（服务端 400 + 这句）。
OVERFLOW_TEXT = ("This model's maximum context length is 8192 tokens. "
                 "However, you requested 12000 tokens (10000 in the messages).")
#: 限流（D6 的触发条件之一）。
RATE_LIMIT_TEXT = "Rate limit reached for requests"


# ---------------------------------------------------------------- 替身
class _Response:
    """`urlopen` 的最小替身：`_stream_once` 按块读字节。"""

    def __init__(self, body: bytes) -> None:
        self._body = bytes(body)
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        pass


class _BreakAfterFirstChunk:
    """第一次读照常给一段正文，之后连接断掉（模拟"已经吐了一半"）。"""

    def __init__(self, text="半截回答") -> None:
        self._first = ("data: " + json.dumps(_content(text), ensure_ascii=False)
                       + "\n\n").encode("utf-8")
        self._reads = 0

    def read(self, size: int = -1) -> bytes:
        self._reads += 1
        if self._reads == 1:
            return self._first
        if self._reads == 2:
            raise ProviderError("连接在流中途断了", 503)
        return b""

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


def _content(text):
    return {"choices": [{"delta": {"content": text}, "finish_reason": None}]}


def _finish(name="stop"):
    return {"choices": [{"delta": {}, "finish_reason": name}]}


def _ok_body(text="答完了"):
    return _sse(_content(text), _finish())


class _Journal:
    """只认 provider 与本模块之间那一条契约：码写进 `generation_terminal`。"""

    def __init__(self) -> None:
        object.__setattr__(self, "terminals", [])

    def __getattr__(self, name):
        return lambda *a, **kw: None

    def derive_generation(self, outcome):
        return outcome, ""

    def note_generation_terminal(self, outcome, *, code=""):
        self.terminals.append((outcome, code))
        return outcome, code


class _Attempts:
    """`_open` 的替身：按脚本顺序作答，并记下每一次真实请求的 payload/config。"""

    def __init__(self, script) -> None:
        self.script = list(script)
        self.payloads: list[dict] = []

    def __call__(self, payload, config, accept, on_submit=None):
        self.payloads.append({"payload": payload, "config": config})
        item = self.script.pop(0) if self.script else None
        if isinstance(item, BaseException):
            raise item
        if item is None:
            return _Response(_ok_body())
        return item if hasattr(item, "read") else _Response(item)


def _primary(**kw) -> ProviderConfig:
    return ProviderConfig("main", name="主模型", model="m-main",
                          base_url="http://127.0.0.1:1",
                          chat_path="/v1/chat/completions", **kw)


def _fallback(**kw) -> ProviderConfig:
    return ProviderConfig("spare", name="备用模型", model="m-spare",
                          base_url="http://127.0.0.1:2",
                          chat_path="/v1/chat/completions", **kw)


def _overflow_error(status=400, text=OVERFLOW_TEXT) -> ProviderError:
    return ProviderError(text, status)


def _timeout_error() -> ProviderError:
    """`_open` 的超时形状：`TimeoutError` 被包成 ProviderError（没有 HTTP 状态）。"""
    cause = TimeoutError("timed out")
    error = ProviderError("网络请求失败：timed out")
    error.__cause__ = cause
    error.__context__ = cause
    return error


def _status_lines(events) -> list[str]:
    return [event.text for event in events
            if isinstance(event, StreamEvent) and event.kind == "status"]


def _answer_text(events) -> str:
    return "".join(event for event in events if isinstance(event, str))


def _request_chars(messages) -> int:
    return sum(len(message.get("content") or "")
               for message in messages if isinstance(message, dict))


def _history(turns=30, *, size=2000) -> list[dict]:
    """带 system 的普通历史：每轮 user + assistant 各一条，够撑爆一个小窗口。"""
    messages = [{"role": "system", "content": "你是肥鱼助手。"}]
    for index in range(turns):
        filler = f"第{index}轮正文。" + "细节" * (size // 2)
        messages.append({"role": "user", "content": filler})
        messages.append({"role": "assistant", "content": filler})
    messages.append({"role": "user", "content": "这一轮要回答的问题"})
    return messages


def _drive(monkeypatch, *, config, messages=None, script=(), journal_obj=None):
    """跑一次真实 `stream()`：网络层是替身，编排与收口全走生产代码。

    → ``(attempts, events, error)``：``events`` 是流到异常/结束为止**真的收到**的事件
    （所以要自己循环，`list()` 会在异常时把已经收到的事件一起丢掉）。
    """
    provider = OpenAICompatibleProvider()
    attempts = _Attempts(script)
    monkeypatch.setattr(provider, "_open", attempts)
    config.turn_journal = journal_obj
    cancel = threading.Event()
    events: list = []
    error = None
    try:
        for item in provider.stream(
                messages if messages is not None else _history(), config, cancel):
            events.append(item)
    except ProviderError as exc:
        error = exc
    return attempts, events, error


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    """同 provider 重试的**策略**换成零等待（行为、次数、分类全部照旧）。

    真实策略的退避是 0.5 s 起步，本文件关心的是"试了几次、按什么顺序"，不是墙钟；
    等待时长与 `Retry-After` 的语义由 `tests/test_model_transport_recovery.py` 用
    秒表替身单独钉住。
    """
    from pet.chat import providers
    from pet.chat import tool_execution as tx

    monkeypatch.setattr(
        providers, "SAME_PROVIDER_RETRY",
        tx.RetryPolicy(max_attempts=providers.SAME_PROVIDER_ATTEMPTS, base_delay=0.0,
                       max_delay=0.0, jitter=0.0, max_wait=10.0))


# ================================================================
# D5：溢出 → 压缩 → 重试一次
# ================================================================
def test_a_context_overrun_is_compacted_once_then_retried(monkeypatch):
    """伪造溢出错误 → **恰好一次**压缩 + **一次**重试，且请求真的变小了。"""
    spy = _Journal()
    attempts, events, error = _drive(
        monkeypatch, config=_primary(), journal_obj=spy,
        script=[_overflow_error(), _ok_body()])

    assert error is None, error
    assert len(attempts.payloads) == 2, "溢出之后必须重试，且只重试一次"
    first = attempts.payloads[0]["payload"]["messages"]
    second = attempts.payloads[1]["payload"]["messages"]
    assert _request_chars(second) < _request_chars(first), (
        f"重试的请求没有变小：{_request_chars(first)} → {_request_chars(second)}")
    # 被移出窗口的历史必须留下确定性摘要（不许静默丢），标题来自既有引擎
    assert compaction.DEGRADED_HISTORY_HEADER in second[0]["content"]
    # 回声上屏：一句看得懂的中文，带条数
    lines = _status_lines(events)
    assert any("压缩" in line and "上下文" in line for line in lines), lines
    # 正文照常交付
    assert _answer_text(events) == "答完了"
    # 状态码：这一轮是"压缩后回答"，不是"正常结束"
    assert spy.terminals[-1] == ("completed", reason.REASON_CONTEXT_RECOVERED)


def test_a_second_overrun_does_not_loop_and_keeps_the_original_error(monkeypatch):
    """压缩后仍然超限 → 保留原始错误如实报出，**不许**再来一次。"""
    spy = _Journal()
    attempts, _events, error = _drive(
        monkeypatch, config=_primary(), journal_obj=spy,
        script=[_overflow_error(), _overflow_error(), _ok_body()])

    assert error is not None, "两次都超限就必须如实报错，不许装成功"
    assert "maximum context length" in str(error), str(error)
    # 恰好两次请求：第一次 + 唯一的一次重试（第三份脚本一次都不许被消费）
    assert len(attempts.payloads) == 2
    assert spy.terminals[-1][0] == "failed"


def test_the_retry_count_is_a_hard_coded_constant(monkeypatch):
    """重试次数写死成常量，且行为侧真的只发 1 + N 次请求。"""
    from pet.chat import providers

    assert providers.OVERFLOW_RECOVERIES == 1
    assert providers.MODEL_FALLBACKS == 1
    attempts, _events, error = _drive(
        monkeypatch, config=_primary(),
        script=[_overflow_error()] * 5)
    assert error is not None
    assert len(attempts.payloads) == 1 + providers.OVERFLOW_RECOVERIES


def test_an_overrun_with_nothing_left_to_shrink_is_not_retried(monkeypatch):
    """无处可裁（消息本来就少）→ 不重试，原错误直接上抛（重发同一份请求是白烧钱）。"""
    attempts, _events, error = _drive(
        monkeypatch, config=_primary(),
        messages=[{"role": "user", "content": "只有一句"}],
        script=[_overflow_error()] * 3)
    assert error is not None
    assert len(attempts.payloads) == 1


def test_a_non_overflow_error_is_not_compacted(monkeypatch):
    """400 但不是"上下文超限"（这里是参数错误）→ 一次压缩都不做。"""
    attempts, _events, error = _drive(
        monkeypatch, config=_primary(),
        script=[ProviderError("Unknown parameter: temperature", 400)])
    assert error is not None
    assert len(attempts.payloads) == 1


def test_the_overflow_recovery_reuses_the_existing_spill_marker():
    """裁剪的第二刀是既有 `Spiller.compact_marker`（不造第二套修剪器）。"""
    calls = []

    class _Spill:
        def compact_marker(self, content):
            calls.append(len(content))
            return "【工具结果已省略（可回查）】\nresult_id=ctx-0123456789ab"

    messages = [{"role": "system", "content": "你是肥鱼助手。"},
                {"role": "tool", "tool_call_id": "c1", "content": "X" * 9000},
                {"role": "user", "content": "问题"}]
    recovery = compaction.shrink_for_overflow(messages, spill=_Spill())
    assert calls == [9000], calls
    assert recovery.compacted_markers == 1
    assert recovery.changed is True
    assert recovery.after_chars < recovery.before_chars


# ================================================================
# D6：主模型失败 → 切备选（回声必须上屏）
# ================================================================
def test_a_rate_limited_primary_switches_to_the_configured_fallback(monkeypatch):
    """主模型 429（同一家先有界重试，用尽）→ 切备选 → 成功，界面有一句看得懂的话。"""
    from pet.chat import providers

    spy = _Journal()
    primary = _primary()
    primary.fallbacks = [_fallback()]
    budget = providers.SAME_PROVIDER_RETRY.max_attempts

    attempts, events, error = _drive(
        monkeypatch, config=primary, journal_obj=spy,
        script=[ProviderError(RATE_LIMIT_TEXT, 429)] * budget + [_ok_body("备选答的")])

    assert error is None, error
    # 先在同一家上把尝试次数用尽，**之后**才换备选（顺序是契约）
    assert len(attempts.payloads) == budget + 1
    assert [item["config"].model for item in attempts.payloads[:budget]] == ["m-main"] * budget
    # 最后一条请求真的换了模型 / 端点
    last = attempts.payloads[-1]
    assert last["config"].model == "m-spare"
    assert last["config"].base_url == "http://127.0.0.1:2"
    assert last["payload"]["model"] == "m-spare"
    # 回声上屏（provider 显示名，不是端点、不是 key）
    echo = [line for line in _status_lines(events) if "已切到" in line]
    assert echo, _status_lines(events)
    assert "备用模型" in echo[0]
    assert "http" not in echo[0]
    # 同 provider 的重试也必须看得见（不许悄悄重打）：用"同一条线路"这一句区分
    retries = [line for line in _status_lines(events) if "同一条线路" in line]
    assert len(retries) == budget - 1, _status_lines(events)
    # 正文来自备选
    assert _answer_text(events) == "备选答的"
    # 状态码：这一轮是"换过模型"，不是"正常结束"
    assert spy.terminals[-1] == ("completed", reason.REASON_MODEL_FALLBACK)


def test_without_a_configured_fallback_the_failure_is_reported_as_it_is(monkeypatch):
    """没有备选 → 同 provider 有界重试用尽后如实报错，绝不假装成功，也不许说"已切到"。"""
    from pet.chat import providers

    spy = _Journal()
    budget = providers.SAME_PROVIDER_RETRY.max_attempts
    attempts, events, error = _drive(
        monkeypatch, config=_primary(), journal_obj=spy,
        script=[ProviderError(RATE_LIMIT_TEXT, 429)] * (budget + 2))
    assert error is not None
    assert "Rate limit" in str(error)
    assert len(attempts.payloads) == budget, "没有备选就更要重试，但必须有界"
    assert not [line for line in _status_lines(events) if "已切到" in line]
    assert spy.terminals[-1][0] == "failed"


def test_an_auth_error_does_not_switch_models(monkeypatch):
    """401/403 不是"没响应"，是配置/凭据错了：换模型只会掩盖真问题。"""
    primary = _primary()
    primary.fallbacks = [_fallback()]
    attempts, _events, error = _drive(
        monkeypatch, config=primary,
        script=[ProviderError("Invalid API key", 401)])
    assert error is not None
    assert len(attempts.payloads) == 1


def test_the_fallback_is_attempted_only_once(monkeypatch):
    """备选也失败 → 每家各自有界，且只切一次（不找第三个）。"""
    from pet.chat import providers

    budget = providers.SAME_PROVIDER_RETRY.max_attempts
    primary = _primary()
    primary.fallbacks = [_fallback(), _fallback()]
    attempts, _events, error = _drive(
        monkeypatch, config=primary,
        script=[ProviderError(RATE_LIMIT_TEXT, 429)] * budget
        + [ProviderError("upstream timeout", 504)] * budget
        + [_ok_body("第三个不该被用到")])
    assert error is not None
    assert len(attempts.payloads) == budget * (1 + providers.MODEL_FALLBACKS)
    assert [item["config"].model for item in attempts.payloads] == (
        ["m-main"] * budget + ["m-spare"] * budget)


def test_a_half_delivered_answer_is_never_retried(monkeypatch):
    """已经吐过正文之后再失败 → 不重试（否则同一段回答会出现两遍）。"""
    primary = _primary()
    primary.fallbacks = [_fallback()]
    attempts, events, error = _drive(
        monkeypatch, config=primary,
        script=[_BreakAfterFirstChunk()])
    assert error is not None
    assert len(attempts.payloads) == 1


def test_a_timeout_triggers_the_fallback(monkeypatch):
    """超时（`_open` 把 TimeoutError 包成 ProviderError）先同家重试，用尽再换备选。"""
    from pet.chat import providers

    budget = providers.SAME_PROVIDER_RETRY.max_attempts
    primary = _primary()
    primary.fallbacks = [_fallback()]

    attempts, events, error = _drive(
        monkeypatch, config=primary,
        script=[_timeout_error()] * budget + [_ok_body()])
    assert error is None, error
    assert len(attempts.payloads) == budget + 1
    assert attempts.payloads[-1]["config"].model == "m-spare"
    assert any("已切到" in line for line in _status_lines(events))


def test_a_plain_successful_stream_is_unchanged(monkeypatch):
    """没有失败时零变化：一次请求、零回声、零终止码、payload 键序不变。"""
    spy = _Journal()
    attempts, events, error = _drive(
        monkeypatch, config=_primary(), journal_obj=spy, script=[_ok_body()])
    assert error is None
    assert len(attempts.payloads) == 1
    assert _status_lines(events) == []
    assert spy.terminals[-1] == ("completed", "")
    assert list(attempts.payloads[0]["payload"]) == [
        "model", "messages", "stream", "temperature", "max_tokens"]


def test_the_fallback_echo_reaches_the_ui_signal(monkeypatch):
    """回声**真的上屏**：走真实 `ChatService._Worker` → `activity` 信号（不是只在流里）。"""
    import time as time_mod

    from PySide6.QtWidgets import QApplication

    from pet.chat import providers
    from pet.chat.service import ChatService

    app = QApplication.instance() or QApplication([])
    primary = _primary()
    primary.fallbacks = [_fallback()]
    budget = providers.SAME_PROVIDER_RETRY.max_attempts
    provider = OpenAICompatibleProvider()
    provider._open = _Attempts([ProviderError(RATE_LIMIT_TEXT, 429)] * budget
                               + [_ok_body("备选答的")])
    service = ChatService(provider=provider)
    seen: list[tuple[str, str]] = []
    done: list[str] = []
    failed: list[str] = []
    service.activity.connect(lambda rid, kind, text: seen.append((kind, text)))
    service.finished.connect(lambda rid, text: done.append(text))
    service.error.connect(lambda rid, text: failed.append(text))
    service.send([{"role": "user", "content": "问一句"}], primary)
    deadline = time_mod.monotonic() + 20.0
    while time_mod.monotonic() < deadline and not done and not failed:
        app.processEvents()
        time_mod.sleep(0.005)
    assert not failed, failed
    assert done == ["备选答的"], done
    lines = [text for kind, text in seen if kind == "status"]
    assert any("已切到" in line for line in lines), seen


# ================================================================
# 配置：备选从既有 providers 派生（不新增偏好键）
# ================================================================
def test_fallback_candidates_come_from_the_existing_providers_table():
    """备选 = `ChatSettings.providers` 里**其它**可用的那几个；不新增任何配置键。"""
    settings = ChatSettings.from_dict({
        "active_provider": "main",
        "providers": {
            "main": {"name": "主模型", "model": "m-main",
                     "base_url": "https://api.deepseek.com"},
            "spare": {"name": "备用模型", "model": "m-spare",
                      "base_url": "https://api.example.com"},
            "empty": {"name": "空的", "model": "", "base_url": ""},
            "twin": {"name": "同款", "model": "m-main",
                     "base_url": "https://api.deepseek.com"},
        },
    })
    assert [item.provider_id for item in settings.fallback_candidates("main")] == ["spare"]
    active = settings.active_config
    assert [item.provider_id for item in active.fallbacks] == ["spare"]
    # 运行时注入的两个面都不落盘（旧配置文件格式一个字都不变）
    assert "fallbacks" not in active.to_dict()
    assert "fallback_key" not in active.to_dict()


def test_a_single_provider_config_never_degrades():
    """只有一家 provider 的用户：备选为空 ⇒ D6 这条路整体不存在。"""
    settings = ChatSettings.from_dict({
        "active_provider": "main",
        "providers": {"main": {"model": "m-main",
                               "base_url": "https://api.deepseek.com"}},
    })
    assert settings.fallback_candidates("main") == []
    assert settings.active_config.fallbacks == []


def test_the_fallback_credential_is_read_only_when_a_switch_really_happens(monkeypatch):
    """凭据**只在真要切的时候、且只在空 key 时**读一次（稳态一次都不碰钥匙串）。"""
    from pet.chat import providers as providers_mod

    reads = []

    def fake_secret(provider):
        reads.append(provider.api_key_ref)
        return "sk-from-store"

    monkeypatch.setattr(providers_mod, "_secret_of", fake_secret)
    # 稳态：没有备选 → 一个都不读
    assert providers_mod.fallback_configs(_primary()) == []
    assert reads == []
    # 备选自己带 key → 不读存储
    inline = _primary()
    inline.fallbacks = [_fallback(api_key="sk-inline")]
    assert providers_mod.fallback_configs(inline)[0].api_key == "sk-inline"
    assert reads == []
    # 空 key → 走既有凭据链一次
    empty = _primary()
    empty.fallbacks = [_fallback(api_key_ref="provider/spare")]
    assert providers_mod.fallback_configs(empty)[0].api_key == "sk-from-store"
    assert reads == ["provider/spare"]
    # 注入了 `fallback_key`（助手路径）→ 用它，不再有第二条凭据链
    reads.clear()
    injected = _primary()
    injected.fallback_key = lambda provider: "sk-injected"
    injected.fallbacks = [_fallback(api_key_ref="provider/spare")]
    assert providers_mod.fallback_configs(injected)[0].api_key == "sk-injected"
    assert reads == []


# ================================================================
# 状态码：新码必须有中文措辞（不出裸码）+ 读侧看得见
# ================================================================
def _turn(code, outcome="completed"):
    return journal.fold_events([
        {"kind": "turn_started"},
        {"kind": "model_call", "phase": "answer", "state": "started"},
        {"kind": "model_call", "phase": "answer", "state": "completed"},
        {"kind": "generation_terminal", "outcome": outcome, "code": code},
        {"kind": "delivery_committed", "outcome": outcome, "message_id": "m1"},
        {"kind": "turn_terminal", "outcome": outcome},
    ])


NEW_CODES = (reason.REASON_CONTEXT_RECOVERED, reason.REASON_MODEL_FALLBACK)


def test_the_new_codes_are_registered_in_the_single_vocabulary():
    for code in NEW_CODES:
        assert code in reason.REASONS, code
        assert code in reason.TERMINATION_ORDER, code
        assert reason.pick([code]) == code, code


def test_the_new_codes_have_chinese_wording_not_bare_codes():
    """播报表里必须有一句中文——否则界面上吐的是 `turn_model_fallback` 这种裸码。"""
    for code in NEW_CODES:
        text = ap.reason_text(code)
        assert text != code, f"{code} 在播报表里没有措辞（裸码上屏）"
        assert any("\u4e00" <= char <= "\u9fff" for char in text), text
        assert text in ap.REASON_TEXT.values(), text


def test_every_reason_code_still_has_exactly_one_visible_state_line():
    seen = {}
    for code in reason.REASONS:
        text = report_mod.state_text_for(code)
        assert text, f"{code} 没有状态行"
        assert text not in seen, f"{code} 与 {seen[text]} 共用同一句「{text}」"
        seen[text] = code


def test_the_reader_shows_the_recovery_fact():
    """读侧看得见：`report_for` 不把"换过模型/压缩后回答"说成"完成"。"""
    assert report_mod.report_for(_turn(reason.REASON_MODEL_FALLBACK)).code == (
        reason.REASON_MODEL_FALLBACK)
    assert report_mod.report_for(_turn(reason.REASON_CONTEXT_RECOVERED)).code == (
        reason.REASON_CONTEXT_RECOVERED)
    assert report_mod.report_for(_turn("")).code == journal.REASON_NORMAL_END
    # 更具体的失败事实优先：这一轮真的失败了，就不许拿"换过模型"盖过去
    failed = journal.fold_events([
        {"kind": "turn_started"},
        {"kind": "generation_terminal", "outcome": "failed",
         "code": reason.REASON_MODEL_FALLBACK},
    ])
    assert report_mod.report_for(failed, "failed").code == journal.REASON_FAILED


# ================================================================
# 凭据：不进回声、不进日志
# ================================================================
def test_credentials_never_reach_the_echo_or_the_logs(monkeypatch, caplog):
    """服务端错误正文回显了 key：回声只给分类，日志一个字符都不带。"""
    from pet.chat import providers

    key = "sk-live-ZZZZ1111222233334444"
    detail = json.dumps({"error": {"message": f"rate limited for key {key}"}})
    sanitized = providers._safe_error_detail(detail)
    assert key not in sanitized, "凭据闸自己漏了（既有缺陷，先修闸）"

    primary = _primary(api_key=key)
    primary.fallbacks = [_fallback(api_key="sk-live-OTHERKEY9999")]
    budget = providers.SAME_PROVIDER_RETRY.max_attempts
    caplog.set_level(logging.DEBUG)
    _attempts, events, error = _drive(
        monkeypatch, config=primary,
        script=[ProviderError(sanitized, 429)] * budget
        + [ProviderError(sanitized, 429)] * budget)

    assert error is not None
    blob = " ".join(_status_lines(events))
    assert key not in blob and "sk-live" not in blob, blob
    assert all(key not in record.getMessage() for record in caplog.records)
    # 回声照旧要有（失败事实不许被隐私闸吞掉）：重试与切备选两条都得说
    assert any("重试" in line for line in _status_lines(events))
    assert any("已切到" in line for line in _status_lines(events))


# ================================================================
# 裁剪纯函数（compaction.shrink_for_overflow）
# ================================================================
def test_the_shrink_keeps_the_recent_tail_and_covers_the_rest():
    messages = _history(turns=10, size=600)
    before = _request_chars(messages)
    recovery = compaction.shrink_for_overflow(messages, keep_recent=4)
    assert recovery.dropped_messages > 0
    assert recovery.changed is True
    # 尾部原样保留（同一批对象，不是复制出来的新消息）
    assert recovery.messages[-4:] == messages[-4:]
    # 丢掉的每一条都在确定性摘要里有指纹（不许静默丢）
    digest = recovery.messages[0]["content"]
    assert compaction.DEGRADED_HISTORY_HEADER in digest
    assert f"共 {recovery.dropped_messages} 条" in digest
    # 源消息一个字节都没改
    assert _request_chars(messages) == before
    assert recovery.before_chars == before


def test_the_shrink_never_splits_a_tool_call_pair():
    """不能把 `tool` 结果和它的 assistant 调用切开（那会让下一次请求直接 400）。"""
    messages = [{"role": "system", "content": "系统"},
                {"role": "user", "content": "第一问"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
                {"role": "tool", "tool_call_id": "c1", "content": "结果一"},
                {"role": "user", "content": "第二问"},
                {"role": "assistant", "content": "答二"},
                {"role": "user", "content": "第三问"}]
    recovery = compaction.shrink_for_overflow(messages, keep_recent=2)
    roles = [item.get("role") for item in recovery.messages]
    assert "tool" not in roles, roles          # 要么整组丢，要么整组留
    assert recovery.messages[-1]["content"] == "第三问"


def test_the_shrink_is_a_no_op_when_there_is_nothing_to_drop():
    messages = [{"role": "system", "content": "系统"},
                {"role": "user", "content": "一句话"}]
    recovery = compaction.shrink_for_overflow(messages, keep_recent=8)
    assert recovery.changed is False
    assert recovery.messages == messages
    # 幂等：已经裁过的再裁一次不改变任何东西（不会反复改写请求）
    once = compaction.shrink_for_overflow(_history(turns=10, size=600), keep_recent=4)
    twice = compaction.shrink_for_overflow(once.messages, keep_recent=4)
    assert twice.changed is False
    assert twice.messages == once.messages
