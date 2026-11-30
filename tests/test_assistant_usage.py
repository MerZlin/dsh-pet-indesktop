# -*- coding: utf-8 -*-
"""K7 计量：provider `usage` 解析、本轮/会话累计、归属与重启恢复。

三条硬要求（总账批 9）：

1. **解析真 usage**：非流式（planner）与**流末** usage 都要认；provider 不给时**主面
   不摆读数**（缺读数的解释只在悬停明细里），**绝不伪造 0**（`0` 是"确实用了 0 个
   token"，与"没给"是两件事）。
2. **归属严格**：只按 assistant 命名空间 + 实例 + 会话 + 回合记账。角色扮演/普通 AI
   的消耗一个 token 都不许进助手的账；两个实例、两个会话的累计互不相加。
3. **累计不只在内存**：会话累计写在会话侧车（`sessions[-inst]/assistant/usage/`），
   重启与审计轮转之后仍读得回来。

本文件只碰公共 seam：`pet.chat.providers`（解析/上报）、`pet.assistant.usage`
（归属与侧车）、真实 `AssistantPanel` + 假 service（显示）。不联网、不跑真实 provider。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import usage as usage_mod  # noqa: E402
from pet.chat.providers import (  # noqa: E402
    OpenAICompatibleProvider,
    SSEParser,
    parse_usage,
    stash_usage,
    take_stashed_usage,
)
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _seed_sessions,
    _send,
)

app = QApplication.instance() or QApplication([])

SESSION = "sess-usage-1"


# ---------------------------------------------------------------- 替身


class _FakeResponse:
    """`urlopen` 的最小替身：`_stream_answer` 按块读字节。"""

    def __init__(self, body: bytes = b"") -> None:
        self._body = body
        self._pos = 0
        self.status = 200
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


def _sse(*payloads) -> bytes:
    lines = []
    for payload in payloads:
        lines.append("data: " + json.dumps(payload, ensure_ascii=False))
        lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _content_event(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": None}]}


def _usage_event(usage) -> dict:
    return {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": usage}


def _provider(body: bytes) -> OpenAICompatibleProvider:
    provider = OpenAICompatibleProvider()
    provider._open = lambda payload, config, accept, on_submit=None: _FakeResponse(body)
    return provider


def _meter(cfg, session_id: str = SESSION, turn_id: str = "turn-1"):
    return usage_mod.UsageMeter(
        cfg, session_id=session_id, turn_id=turn_id, instance_id=_instance(cfg))


def _instance(cfg) -> str:
    return str(getattr(cfg, "instance_id", "") or "")


def _stream_config(cfg, meter):
    provider_config = cfg.chat_settings().active_config
    provider_config.usage_sink = meter
    # 工具阶段必须关掉：本文件只测"一次最终回答"的用量，规划轮由 task/工具测试覆盖。
    provider_config.agent = None
    return provider_config


def _drain(provider, config) -> str:
    import threading

    parts = []
    for item in provider.stream(
            [{"role": "user", "content": "你好"}], config, threading.Event()):
        if isinstance(item, str):
            parts.append(item)
    return "".join(parts)


# ---------------------------------------------------------------- 1. 纯解析


def test_no_usage_is_none_and_never_zero():
    """没有 usage 字段 → `None`（未提供）；**不是** 0。"""
    assert parse_usage(None) is None
    assert parse_usage({}) is None
    assert parse_usage("usage") is None
    assert parse_usage([]) is None
    assert parse_usage({"total_tokens": None}) is None


@pytest.mark.parametrize("bad", [
    {"prompt_tokens": -1},
    {"prompt_tokens": "abc"},
    {"prompt_tokens": True},
    {"prompt_tokens": 10 ** 12},
    {"prompt_tokens": float("nan")},
    {"prompt_tokens": float("inf")},
])
def test_malformed_negative_and_oversize_usage_is_not_fabricated(bad):
    """畸形/负数/超大一律按**未提供**处理，绝不夹成 0 或最大值。"""
    assert parse_usage(bad) is None


def test_partial_usage_keeps_per_field_honesty():
    parsed = parse_usage({"prompt_tokens": 12})
    assert parsed["prompt_tokens"] == 12
    assert parsed["completion_tokens"] is None
    # 只给了两个分项时可以算出总数（算术，不是编造）
    assert parse_usage({"prompt_tokens": 7, "completion_tokens": 3})["total_tokens"] == 10
    # 显式给了 total 就以它为准
    assert parse_usage(
        {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 99})["total_tokens"] == 99


def test_zero_is_a_real_reading_not_missing():
    parsed = parse_usage({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    assert parsed == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_stream_end_usage_is_captured_by_the_parser():
    """流末 usage：只在最后一块里出现，parser 也要认出来。"""
    parser = SSEParser()
    parser.feed_events(_sse(_content_event("你"), _content_event("好")))
    assert parser.usage is None, "正文块里没有 usage，不许凭空造"
    parser.feed_events(_sse(_usage_event(
        {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16})))
    assert parser.usage == {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}


def test_stream_usage_that_grows_across_chunks_keeps_the_latest_per_field():
    parser = SSEParser()
    parser.feed_events(_sse(_usage_event({"prompt_tokens": 11, "completion_tokens": 1})))
    parser.feed_events(_sse(_usage_event({"prompt_tokens": 11, "completion_tokens": 9})))
    assert parser.usage["completion_tokens"] == 9
    assert parser.usage["prompt_tokens"] == 11
    assert parser.usage["total_tokens"] == 20


def test_stashed_usage_is_thread_scoped():
    """非流式 usage 先按线程暂存，取走即清空（并发线程不会串账）。"""
    provider = OpenAICompatibleProvider()
    assert take_stashed_usage(provider) is None
    stash_usage(provider, {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7})
    assert take_stashed_usage(provider)["total_tokens"] == 7
    assert take_stashed_usage(provider) is None, "取走必须清空，否则下一轮会重复记账"


# ---------------------------------------------------------------- 2. 真实流式路径


def test_a_real_stream_turn_records_turn_and_cumulative(tmp_path):
    """真实 `_stream_answer` + 真实 parser：一轮结束后本轮与会话累计都有数。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    provider = _provider(_sse(
        _content_event("你好呀"),
        _usage_event({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120})))

    assert _drain(provider, _stream_config(cfg, meter)) == "你好呀"

    snapshot = meter.snapshot()
    assert snapshot.turn.prompt == 100
    assert snapshot.turn.completion == 20
    assert snapshot.turn.total == 120
    assert snapshot.turn.missing == 0
    assert snapshot.cumulative is not None
    assert snapshot.cumulative.total == 120


def test_a_turn_without_usage_reports_missing_and_writes_no_fake_zero(tmp_path):
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    provider = _provider(_sse(_content_event("没有用量字段的回答")))

    _drain(provider, _stream_config(cfg, meter))

    snapshot = meter.snapshot()
    assert snapshot.turn.prompt is None
    assert snapshot.turn.completion is None
    assert snapshot.turn.total is None
    assert snapshot.turn.missing == 1, "有请求但没 usage，要如实计数而不是记 0"
    # 侧车里也不能出现伪造的 0
    record = usage_mod.read_session_usage(
        cfg, SESSION, instance_id=_instance(cfg))
    assert record is not None, "有请求就该有会话记录（哪怕用量未提供）"
    assert record.total is None
    assert record.missing == 1


# ---------------------------------------------------------------- 3. 归属与隔离


def test_a_roleplay_or_plain_chat_request_never_lands_in_the_assistant_ledger(
        tmp_path):
    """角色扮演/普通 AI 的回合没有 sink：一个 token 都不许进助手的账。"""
    cfg = Config(base=tmp_path)
    provider = _provider(_sse(
        _content_event("角色在说话"),
        _usage_event({"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550})))
    provider_config = cfg.chat_settings().active_config
    provider_config.agent = None
    assert getattr(provider_config, "usage_sink", None) is None

    _drain(provider, provider_config)

    assert usage_mod.read_session_usage(
        cfg, SESSION, instance_id=_instance(cfg)) is None, "角色消耗不许写进助手侧车"


def test_two_sessions_and_two_instances_do_not_share_the_cumulative(tmp_path):
    cfg = Config(base=tmp_path)
    first = _meter(cfg, session_id="sess-a", turn_id="t1")
    first.record("answer", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    first.finish()

    second = _meter(cfg, session_id="sess-b", turn_id="t1")
    second.record("answer", {"prompt_tokens": 100, "completion_tokens": 1, "total_tokens": 101})
    second.finish()

    other_instance = usage_mod.UsageMeter(
        cfg, session_id="sess-a", turn_id="t1", instance_id="slot-7")
    other_instance.record(
        "answer", {"prompt_tokens": 1000, "completion_tokens": 7, "total_tokens": 1007})
    other_instance.finish()

    assert usage_mod.read_session_usage(
        cfg, "sess-a", instance_id=_instance(cfg)).total == 15
    assert usage_mod.read_session_usage(
        cfg, "sess-b", instance_id=_instance(cfg)).total == 101
    assert usage_mod.read_session_usage(cfg, "sess-a", instance_id="slot-7").total == 1007


def test_the_turn_total_only_counts_this_turn_and_cumulative_keeps_growing(tmp_path):
    cfg = Config(base=tmp_path)
    first = _meter(cfg, turn_id="t1")
    first.record("planner", {"prompt_tokens": 40, "completion_tokens": 4, "total_tokens": 44})
    first.record("answer", {"prompt_tokens": 60, "completion_tokens": 6, "total_tokens": 66})
    first.finish()
    assert first.snapshot().turn.total == 110
    assert first.snapshot().cumulative.total == 110

    second = _meter(cfg, turn_id="t2")
    second.record("answer", {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10})
    second.finish()
    snapshot = second.snapshot()
    assert snapshot.turn.total == 10, "本轮只能是本轮的"
    assert snapshot.cumulative.total == 120, "累计要跨回合"


def test_a_restart_recovers_the_cumulative_from_the_session_sidecar(tmp_path):
    """重启 = 进程内状态全没：累计必须从侧车读回来，不能只在内存里。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 30, "completion_tokens": 3, "total_tokens": 33})
    meter.finish()
    path = usage_mod.usage_path(cfg, SESSION, instance_id=_instance(cfg))
    assert path is not None and path.is_file()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["total_tokens"] == 33
    assert on_disk["character"] == "assistant"
    assert on_disk["session_id"] == SESSION

    # 模拟重启：新进程只有侧车可读
    fresh = _meter(cfg, turn_id="turn-after-restart")
    assert fresh.snapshot().turn.total is None, "新进程里本轮还没有任何读数"
    assert fresh.snapshot().cumulative.total == 33, "累计要能读盘恢复"

    fresh.record("answer", {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
    fresh.finish()
    assert fresh.snapshot().cumulative.total == 35


def test_audit_rotation_does_not_touch_the_token_cumulative(tmp_path):
    """审计轮转（`.jsonl` → `.jsonl.1`）不得让累计归零：它是会话侧车，不读审计。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 70, "completion_tokens": 7, "total_tokens": 77})
    meter.finish()

    audit = Path(cfg.dir) / "chat-agent-audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    audit.write_text('{"ts":"2026-10-26T10:00:00+08:00","tool":"fs_read",'
                     '"duration_ms":3.0}\n', encoding="utf-8")
    audit.replace(audit.with_name(audit.name + ".1"))  # 轮转
    audit.write_text("", encoding="utf-8")

    assert usage_mod.read_session_usage(
        cfg, SESSION, instance_id=_instance(cfg)).total == 77


def test_a_broken_sidecar_reads_as_unavailable_instead_of_zero(tmp_path):
    cfg = Config(base=tmp_path)
    path = usage_mod.usage_path(cfg, SESSION, instance_id=_instance(cfg))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{不是 JSON", encoding="utf-8")
    assert usage_mod.read_session_usage(
        cfg, SESSION, instance_id=_instance(cfg)) is None

    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})
    meter.finish()
    # 坏文件被新记录替换，但读数来自这一次真实上报
    assert usage_mod.read_session_usage(
        cfg, SESSION, instance_id=_instance(cfg)).total == 6


def test_usage_paths_stay_inside_the_assistant_namespace(tmp_path):
    cfg = Config(base=tmp_path)
    assert usage_mod.usage_path(cfg, "../evil") is None
    assert usage_mod.usage_path(cfg, "") is None
    path = usage_mod.usage_path(cfg, SESSION, instance_id=_instance(cfg))
    assert path is not None
    assert "assistant" in path.parts
    assert path.suffix == ".json"


# ---------------------------------------------------------------- 4. UI


def test_panel_stays_quiet_when_the_provider_gives_no_usage(tmp_path):
    """P1（ops5.5 UI 评审）：没用量数据时那一行**整段不写**，不摆「本轮 未提供」。

    用户读不懂 token 数是常态；"未提供"占着状态行右端、每一轮都在闪，是开发者读数
    上屏。缺读数的解释留在悬停明细（`usage_detail`）里，不在主面上占字。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert panel.usage_text() == "", panel.usage_text()
        assert panel.usage_label.isHidden() is True, "没有读数时整段收起，不留空标签"
        assert "0" not in panel.usage_text(), "没给用量时不许伪造 0"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_panel_shows_the_turn_and_cumulative_numbers(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        provider_config = service.sent[-1][1]
        sink = getattr(provider_config, "usage_sink", None)
        assert sink is not None, "助手回合必须带计量 sink"
        sink.record("answer", {
            "prompt_tokens": 1234, "completion_tokens": 66, "total_tokens": 1300})
        sink.finish()
        service.finished.emit(rid, "好了")
        app.processEvents()
        text = panel.usage_text()
        assert "1.3k" in text, text  # 2026-11-23 复审 P1：两条路同一把紧凑尺
        assert "累计" in text, text
        assert "未提供" not in text, text
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_panel_shows_the_recorded_cumulative_right_after_open(tmp_path):
    # 面板打开时用的是它自己的最近会话；把累计写到那个会话上
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel.session.session_id
        record = usage_mod.UsageMeter(
            cfg, session_id=session_id, turn_id="seed2", instance_id=_instance(cfg))
        record.record(
            "answer", {"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000})
        record.finish()
        panel.refresh_usage()
        assert "1k" in panel.usage_text(), panel.usage_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_panel_usage_text_survives_a_turn_that_never_reached_the_model(tmp_path):
    """请求没到达模型 → 一个读数都没有 → 那一行整段不写（不是「本轮 未提供」）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        service.error.emit(rid, "网络连接失败")
        app.processEvents()
        assert panel.usage_text() == "", panel.usage_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_deleting_a_session_removes_only_its_usage_sidecar(tmp_path, monkeypatch):
    panel, _service, cfg = _panel(tmp_path)
    try:
        first, second = _seed_sessions(cfg, [("甲", "甲的用量"), ("乙", "乙的用量")])
        for session_id in (first, second):
            meter = usage_mod.UsageMeter(
                cfg, session_id=session_id, turn_id=f"{session_id}-turn",
                instance_id=_instance(cfg))
            meter.record("answer", {
                "prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3})
            meter.finish()
        first_path = usage_mod.usage_path(cfg, first, instance_id=_instance(cfg))
        second_path = usage_mod.usage_path(cfg, second, instance_id=_instance(cfg))
        assert first_path.is_file() and second_path.is_file()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda _title: True)
        assert panel.delete_session(first) is True
        _pump_deferred()

        assert not first_path.exists(), "删除会话不能留下它的计量侧车"
        assert second_path.is_file(), "别的会话的累计一个字都不能动"
    finally:
        panel.close()
        _pump_deferred()


# ---------------------------------------------------------------- 5. K7 返工（Astra P1/P2-3/P2-4）


def test_a_failed_sidecar_write_keeps_the_delta_and_retries_exactly_once(
        tmp_path, monkeypatch):
    """P1：写失败时差额**保留**，下一次收口幂等重试，恢复后恰好一次入账。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    real_write = usage_mod._write_payload
    failures = {"left": 1}

    def flaky_write(path, payload):
        if failures["left"] > 0:
            failures["left"] -= 1
            return False
        return real_write(path, payload)

    monkeypatch.setattr(usage_mod, "_write_payload", flaky_write)
    meter.record("answer", {"prompt_tokens": 10, "completion_tokens": 5,
                            "total_tokens": 15})
    assert meter.finish() is False, "写失败不许报成功"
    snapshot = meter.snapshot()
    assert snapshot.flush_failed is True
    assert snapshot.unflushed is not None and snapshot.unflushed.total == 15
    assert usage_mod.read_session_usage(cfg, SESSION) is None, "盘上还不该有数"

    # 恢复后重试：恰好一次（不是 30）
    assert meter.finish() is True
    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None and record.total == 15, record
    assert meter.snapshot().unflushed is None
    # 再收口一次也不会重复入账
    assert meter.finish() is True
    assert usage_mod.read_session_usage(cfg, SESSION).total == 15


def test_a_late_record_after_a_failed_finish_retries_the_whole_delta(
        tmp_path, monkeypatch):
    """P1：失败之后迟到的旁路请求会把**旧差额一起**重试（合计不丢也不重）。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    real_write = usage_mod._write_payload
    failures = {"left": 1}

    def flaky_write(path, payload):
        if failures["left"] > 0:
            failures["left"] -= 1
            return False
        return real_write(path, payload)

    monkeypatch.setattr(usage_mod, "_write_payload", flaky_write)
    meter.record("answer", {"prompt_tokens": 10, "completion_tokens": 0,
                            "total_tokens": 10})
    assert meter.finish() is False
    # 迟到的旁路请求（收口之后）→ 触发重试，把这 5 和上次没写成的 10 一起入账
    meter.record("answer", {"prompt_tokens": 5, "completion_tokens": 0,
                            "total_tokens": 5})
    record = usage_mod.read_session_usage(cfg, SESSION)
    assert record is not None and record.total == 15, record
    assert meter.snapshot().unflushed is None


def test_the_ui_shows_unsaved_tokens_instead_of_hiding_a_failed_write(
        tmp_path, monkeypatch):
    """P1：写失败期间界面必须说"还有一笔没保存"，不能只显示旧累计。"""
    panel, service, cfg = _panel(tmp_path)
    real_write = usage_mod._write_payload
    monkeypatch.setattr(usage_mod, "_write_payload", lambda path, payload: False)
    try:
        rid = _send(panel, service, "做件事")
        sink = getattr(service.sent[-1][1], "usage_sink", None)
        assert sink is not None
        sink.record("answer", {"prompt_tokens": 7, "completion_tokens": 3,
                               "total_tokens": 10})
        assert sink.finish() is False
        service.finished.emit(rid, "好了")
        app.processEvents()
        text = panel.usage_text()
        assert "未保存" in text, text
        assert "10" in text, text
        assert "没写进会话记录" in panel.usage_label.toolTip(), panel.usage_label.toolTip()

        # 盘恢复之后（下一次收口）如实回到"已保存"，不再说未保存
        monkeypatch.setattr(usage_mod, "_write_payload", real_write)
        assert sink.finish() is True
        panel.refresh_usage()
        assert "未保存" not in panel.usage_text(), panel.usage_text()
        assert "未保存" not in panel.usage_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_partial_total_is_reported_as_a_lower_bound(tmp_path):
    """P2-3：一次完整 + 一次只给 prompt → 合计只能写成"下界"，不能是裸数字。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 100, "completion_tokens": 20,
                            "total_tokens": 120})
    meter.record("answer", {"prompt_tokens": 50})  # 只给了 prompt
    snapshot = meter.snapshot()

    assert snapshot.turn.total == 120, "缺总量的请求不进合计"
    assert snapshot.turn.partial_total == 1
    assert snapshot.turn.complete is False
    line = usage_mod.usage_line(snapshot.turn, snapshot.cumulative)
    assert "≥120" in line, line
    detail = usage_mod.usage_detail(snapshot.turn, snapshot.cumulative)
    assert "下界" in detail, detail
    # 另一个分项确实累加了（它自己有数）
    assert snapshot.turn.prompt == 150


def test_mixed_field_coverage_never_fakes_a_complete_total(tmp_path):
    """不同请求给不同字段：合计永远只是已知部分，且标注始终跟着走。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"total_tokens": 300})                    # 只有总量
    meter.record("answer", {"prompt_tokens": 10})                    # 只有 prompt
    meter.record("answer", {"prompt_tokens": 5, "completion_tokens": 5,
                            "total_tokens": 10})                     # 完整
    snapshot = meter.snapshot()
    assert snapshot.turn.total == 310, snapshot.turn
    assert snapshot.turn.partial_total == 1, snapshot.turn
    assert "≥310" in usage_mod.usage_line(snapshot.turn, snapshot.cumulative)
    assert snapshot.turn.prompt == 15, snapshot.turn


def test_a_fully_reported_turn_is_not_marked_as_partial(tmp_path):
    """真 0 与"未提供"仍然是两件事：完整上报（含 0）不能被标成下界。"""
    cfg = Config(base=tmp_path)
    meter = _meter(cfg)
    meter.record("answer", {"prompt_tokens": 0, "completion_tokens": 0,
                            "total_tokens": 0})
    line = usage_mod.usage_line(meter.snapshot().turn, None)
    assert line == "本轮 0", line
    assert "≥" not in line and "未提供" not in line


def test_usage_line_omits_a_side_without_any_reading(tmp_path):
    """P1（ops5.5 UI 评审）：没有读数的一侧**整段不写**，两侧都没有就是空串。

    常态下 provider 不给 usage，于是状态行右端长期顶着「本轮 未提供」——那是一句
    开发者读数。缺读数的解释留在悬停明细（`usage_detail`）里，主面只留真数字。
    """
    empty = usage_mod.TokenTotals()
    assert usage_mod.usage_line(empty, None) == ""
    assert usage_mod.usage_line(empty, empty) == ""
    # 请求过、但服务端没给 usage：也只是缺读数，不是 0，也不上屏
    missing = usage_mod.TokenTotals(None, None, None, 0, 1, 0)
    assert usage_mod.usage_line(missing, None) == ""
    # 只有累计有数：只写累计（本轮那一侧不写「未提供」）
    only_cumulative = usage_mod.TokenTotals(None, None, 1300, 1, 0, 0)
    assert usage_mod.usage_line(empty, only_cumulative) == "累计 1.3k"
    # 解释还在 tooltip 里
    assert "未提供" in usage_mod.usage_detail(empty, only_cumulative)


def test_a_new_round_starts_without_a_stale_turn_reading(tmp_path):
    """P2-4：第二轮派发时，上一轮的本轮读数必须立刻消失（缺读数就整段不写），累计保留。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "第一轮")
        sink = getattr(service.sent[-1][1], "usage_sink", None)
        sink.record("answer", {"prompt_tokens": 1000, "completion_tokens": 300,
                               "total_tokens": 1300})
        sink.finish()
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert "1.3k" in panel.usage_text(), panel.usage_text()

        # 第二轮一开始（还没有任何读数）就不许再顶着上一轮的数字
        panel.set_input_text("第二轮")
        panel.send_message()
        app.processEvents()
        text = panel.usage_text()
        assert "本轮" not in text, text
        assert "累计 1.3k" in text, text
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_unflushed_delta_is_handed_to_the_next_turn_and_booked_once(
        tmp_path, monkeypatch):
    """P1：上一轮没写成的差额由下一轮接手，恢复后**恰好一次**入账。"""
    panel, service, cfg = _panel(tmp_path)
    real_write = usage_mod._write_payload
    broken = {"on": True}

    def flaky_write(path, payload):
        return False if broken["on"] else real_write(path, payload)

    monkeypatch.setattr(usage_mod, "_write_payload", flaky_write)
    try:
        rid = _send(panel, service, "第一轮")
        first = getattr(service.sent[-1][1], "usage_sink", None)
        first.record("answer", {"prompt_tokens": 8, "completion_tokens": 2,
                                "total_tokens": 10})
        assert first.finish() is False
        service.finished.emit(rid, "好了")
        app.processEvents()
        # 收口时的有界重试也失败 → 界面必须说"未保存"，不能只显示旧累计
        assert "未保存" in panel.usage_text(), panel.usage_text()
        assert usage_mod.read_session_usage(cfg, panel.session.session_id) is None

        # 盘恢复之后派发下一轮：差额交棒给新 meter 并立即入账（恰好一次）
        broken["on"] = False
        _send(panel, service, "第二轮")
        second = getattr(service.sent[-1][1], "usage_sink", None)
        assert second is not first
        assert first.pending.empty, "交棒之后旧 meter 不许留着同一笔"
        # 新回合还没收口 → 差额挂在新 meter 上等它自己的收口（不抢跑写盘）
        assert second.pending.total == 10, second.pending
        assert "未保存" in panel.usage_text(), "交棒不能把写失败提示抹掉"

        second.record("answer", {"prompt_tokens": 4, "completion_tokens": 1,
                                 "total_tokens": 5})
        assert second.finish() is True
        record = usage_mod.read_session_usage(cfg, panel.session.session_id)
        assert record is not None and record.total == 15, record
        # 再收口一次也不会把这 10 记第二次
        assert second.finish() is True
        assert usage_mod.read_session_usage(
            cfg, panel.session.session_id).total == 15
        panel.refresh_usage()
        assert "未保存" not in panel.usage_text(), panel.usage_text()
    finally:
        panel.deleteLater()
        _pump_deferred()
