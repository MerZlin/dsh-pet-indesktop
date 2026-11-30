# -*- coding: utf-8 -*-
"""9A2b：自动压缩的两道新闸（rapid-refill 熔断 + 连续失败熔断）。

本文件对应 `.scratch/assistant-45-completion/K9A2B-COMPACTION-GUARD-CONTRACT.md`
「必须先红的反例矩阵」的 10 条。纪律：

* 只加闸，不改既有语义——`state` 仍然只有真抛异常才是 ``failed``，``outcome``
  仍然是结果码；新事实一律走新字段（``failure_streak`` / ``refill``）；
* 每个用例都数**真实派发出去几次摘要请求**（provider 替身收到的调用次数），
  不靠缓存/日志推断"有没有发"；
* 状态表是进程级真源，函数级用例前后自己隔离（`_isolated_state`）。
"""

from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.chat import compaction  # noqa: E402
from pet.chat.compaction import (  # noqa: E402
    compaction_state,
    render_degraded_history,
    schedule_compaction,
    should_compact,
)
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.session_store import SessionStore  # noqa: E402
from pet.config import Config  # noqa: E402

#: 三个常量在这里**钉死**（`test_the_guard_constants_are_exported_and_pinned` 同时
#: 钉住模块导出值）：4 条 / 2000 字那种量级会让"每回合 2 条消息"的会话在第三个回合
#: 就重新放行，等于没闸；这里取"约三分之一触发阈值"。
FAILURE_STREAK_LIMIT = 3
RAPID_REFILL_MIN_NEW_MESSAGES = 12
RAPID_REFILL_MIN_NEW_CHARS = 8000

#: 新接口：先按模块真实属性取，取不到时用上面的钉死值兜底——**只**为了让反例矩阵
#: 在实现之前也能逐条跑出 FAILED（而不是整篇 ImportError）。
compaction_guard = getattr(compaction, "compaction_guard", lambda session_id: None)
refill_guard = getattr(compaction, "refill_guard", None)
GUARD_REFILL = getattr(compaction, "GUARD_REFILL", "refill")
GUARD_FAILURE_STREAK = getattr(compaction, "GUARD_FAILURE_STREAK", "failures")
FAILURE_STREAK_LIMIT = getattr(compaction, "FAILURE_STREAK_LIMIT", FAILURE_STREAK_LIMIT)
RAPID_REFILL_MIN_NEW_MESSAGES = getattr(
    compaction, "RAPID_REFILL_MIN_NEW_MESSAGES", RAPID_REFILL_MIN_NEW_MESSAGES)
RAPID_REFILL_MIN_NEW_CHARS = getattr(
    compaction, "RAPID_REFILL_MIN_NEW_CHARS", RAPID_REFILL_MIN_NEW_CHARS)

CHARACTER = "shenshen"
#: 等后台线程收口的上限（CI 慢 runner 是本地数倍慢，只做上限，不做固定 sleep）
BUDGET = 30.0


# ---------------------------------------------------------------- 夹具

def test_the_guard_constants_are_exported_and_pinned():
    """三个常量必须是模块级导出值，且与这里钉死的数一致（不许变成配置项）。"""
    assert compaction.FAILURE_STREAK_LIMIT == FAILURE_STREAK_LIMIT == 3
    assert compaction.RAPID_REFILL_MIN_NEW_MESSAGES == RAPID_REFILL_MIN_NEW_MESSAGES == 12
    assert compaction.RAPID_REFILL_MIN_NEW_CHARS == RAPID_REFILL_MIN_NEW_CHARS == 8000
    assert callable(compaction.compaction_guard)
    assert callable(compaction.refill_guard)
    assert compaction.GUARD_REFILL and compaction.GUARD_FAILURE_STREAK


@pytest.fixture(autouse=True)
def _isolated_state():
    """进程级状态表在用例之间隔离：真源只有一份，但用例不许互相污染。"""
    with compaction._inflight_lock:
        saved_states = dict(compaction._states)
        saved_inflight = set(compaction._inflight)
        compaction._states.clear()
        compaction._inflight.clear()
    try:
        yield
    finally:
        with compaction._inflight_lock:
            compaction._states.clear()
            compaction._states.update(saved_states)
            compaction._inflight.clear()
            compaction._inflight.update(saved_inflight)


def _config(tmp_path, **overrides) -> Config:
    cfg = Config(base=tmp_path)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_agent_tools", False)
    cfg.set("chat_auto_compact", True)
    for key, value in overrides.items():
        cfg.set(key, value)
    return cfg


def _content(index: int, chars: int) -> str:
    """定长内容：字符涨跌可控，别让"条数"和"字符"两个阈值互相掩盖。"""
    body = f"{index:04d}"
    return (body + "历" * chars)[: max(1, chars)]


def _new_messages(start: int, count: int, chars: int) -> list[ChatMessage]:
    return [
        ChatMessage("user" if (start + i) % 2 == 0 else "assistant",
                    _content(start + i, chars), message_id=f"m{start + i:04d}")
        for i in range(1, count + 1)
    ]


def _session(store, count: int, *, chars: int):
    session = store.create(CHARACTER, "openai-main", "prompt")
    session.messages = _new_messages(0, count, chars)
    assert store.save(session) is True
    assert store.flush(timeout=10) is True
    return session


class _Provider:
    """摘要请求替身：按模式回应，并数清**真的派出去了几次**。"""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.requests: list[dict] = []

    def _complete_json(self, payload, provider_config, response_holder):
        self.requests.append(payload)
        if self.mode == "raise":
            raise RuntimeError("summary provider down")
        if self.mode == "empty":
            return {"content": "   "}
        return {"content": "这一段历史的摘要正文。"}

    @property
    def calls(self) -> int:
        return len(self.requests)


def _covered(session) -> tuple:
    summary = session.summary if isinstance(session.summary, dict) else {}
    return tuple(summary.get("covered") or ())


def _wait_quiet(session_id: str, budget: float = BUDGET) -> None:
    """等到这次派发的后台线程收口（``inflight`` 消失）；没派发就直接返回。"""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if compaction_state(session_id).state != "inflight":
            return
        time.sleep(0.01)


def _dispatch(cfg, store, session, provider, **extra) -> bool:
    return schedule_compaction(
        config=cfg,
        store=store,
        session_id=session.session_id,
        character_id=CHARACTER,
        messages=list(session.messages),
        covered_ids=_covered(session),
        provider=provider,
        provider_config=cfg.chat_settings().active_config,
        **extra,
    )


def _turn(cfg, store, session, provider, *, new: int = 2, chars: int = 1, **extra):
    """一个"回合"：按真实发送路径的做法先落新消息，再用**最新快照**派发。"""
    session = store.load(session.session_id, CHARACTER) or session
    session.messages = list(session.messages) + _new_messages(
        len(session.messages), new, chars)
    assert store.save(session) is True
    # 屏障不在这里断言：`commit_failed` 用例会故意让 flush 报失败（那正是它的靶子）。
    store.flush(timeout=10)
    scheduled = _dispatch(cfg, store, session, provider, **extra)
    _wait_quiet(session.session_id)
    return scheduled


# ------------------------------------------------- 1. rapid-refill：5 次只许 1 次请求

def _refill_setup(tmp_path):
    """压完仍然超阈值：keep_recent 100 + 字符阈值 4000，尾巴自己就够阈值。"""
    cfg = _config(tmp_path, chat_compact_keep_recent=100,
                  chat_compact_trigger_chars=4000, chat_compact_trigger_messages=20)
    store = SessionStore(cfg.dir)
    session = _session(store, 130, chars=40)
    uncovered = [m for m in session.messages]
    assert should_compact(uncovered, trigger_messages=20, trigger_chars=4000)
    # 尾巴（keep_recent 100 条）单独就够触发：这才是"压了等于没压"
    assert should_compact(uncovered[-100:], trigger_messages=20, trigger_chars=4000)
    return cfg, store, session


def test_rapid_refill_sends_exactly_one_summary_request(tmp_path):
    cfg, store, session = _refill_setup(tmp_path)
    provider = _Provider("ok")

    scheduled = []
    for _round in range(5):
        scheduled.append(_turn(cfg, store, session, provider, new=2, chars=40))
    store.flush(timeout=10)

    assert provider.calls == 1, f"rapid-refill 必须只发 1 次摘要请求，实际 {provider.calls}"
    assert scheduled == [True, False, False, False, False], scheduled


def test_rapid_refill_keeps_the_reason_readable(tmp_path):
    cfg, store, session = _refill_setup(tmp_path)
    provider = _Provider("ok")
    assert _turn(cfg, store, session, provider, new=2, chars=40) is True
    assert _turn(cfg, store, session, provider, new=2, chars=40) is False
    store.flush(timeout=10)

    guard = compaction_guard(session.session_id)
    assert guard.blocked is True, guard
    assert guard.reason == GUARD_REFILL, guard
    assert guard.refill is not None
    assert guard.refill.needed_messages > 0 or guard.refill.needed_chars > 0, guard.refill
    # 被拒的那一次不许把上一次成功的结果码改写掉（既有语义）
    state = compaction_state(session.session_id)
    assert state.outcome == "ok", state
    assert state.state == "idle", state


# ------------------------------------------------- 2. refill 之后仍要能再压一次

def test_rapid_refill_lets_a_real_refill_through(tmp_path):
    cfg, store, session = _refill_setup(tmp_path)
    provider = _Provider("ok")
    assert _turn(cfg, store, session, provider, new=2, chars=40) is True
    assert provider.calls == 1

    # 只加一点点：仍然拒绝（确认闸不是在"第一次之后就永久放行"）
    assert _turn(cfg, store, session, provider, new=2, chars=40) is False
    assert provider.calls == 1

    # 攒够新增量（多于常量）：必须放行
    assert RAPID_REFILL_MIN_NEW_MESSAGES > 0
    assert _turn(cfg, store, session, provider,
                 new=RAPID_REFILL_MIN_NEW_MESSAGES + 1, chars=1) is True
    store.flush(timeout=10)
    assert provider.calls == 2, "攒够新增历史之后必须允许再压一次"


def test_refill_guard_is_pure_and_exact():
    """纯函数：给两个 (条数, 字符) 就能算，不依赖时间/Qt/磁盘。"""
    baseline = (100, 4000)
    just_below = refill_guard(
        (100 + RAPID_REFILL_MIN_NEW_MESSAGES - 1,
         4000 + RAPID_REFILL_MIN_NEW_CHARS - 1), baseline)
    assert just_below.blocked is True
    assert just_below.needed_messages == 1
    assert just_below.needed_chars == 1
    by_messages = refill_guard(
        (100 + RAPID_REFILL_MIN_NEW_MESSAGES, 4000), baseline)
    assert by_messages.blocked is False
    by_chars = refill_guard(
        (100, 4000 + RAPID_REFILL_MIN_NEW_CHARS), baseline)
    assert by_chars.blocked is False
    # 未覆盖量变小（被别的路径压掉了）不许算成"倒退成放行"
    shrunk = refill_guard((90, 3000), baseline)
    assert shrunk.blocked is True
    assert shrunk.new_messages == 0 and shrunk.new_chars == 0


# ------------------------------------------------- 3. 连续失败熔断

def _turn_setup(tmp_path):
    """小会话：条数触发（20），keep_recent 4，每次成功都能真的压下去。"""
    cfg = _config(tmp_path, chat_compact_trigger_messages=20, chat_compact_keep_recent=4)
    store = SessionStore(cfg.dir)
    session = _session(store, 20, chars=5)
    return cfg, store, session


def test_consecutive_failures_stop_after_the_limit(tmp_path):
    cfg, store, session = _turn_setup(tmp_path)
    provider = _Provider("raise")

    scheduled = [_turn(cfg, store, session, provider) for _round in range(6)]
    store.flush(timeout=10)

    assert provider.calls == FAILURE_STREAK_LIMIT, (
        f"连续失败必须恰好重试 {FAILURE_STREAK_LIMIT} 次，实际 {provider.calls}")
    assert scheduled == [True] * FAILURE_STREAK_LIMIT + [False] * 3, scheduled

    guard = compaction_guard(session.session_id)
    assert guard.blocked is True, guard
    assert guard.reason == GUARD_FAILURE_STREAK, guard
    assert guard.failure_streak == FAILURE_STREAK_LIMIT, guard
    state = compaction_state(session.session_id)
    assert state.state == "failed", state          # 既有语义：真异常才是 failed
    assert state.outcome == "failed", state
    assert state.failure_streak == FAILURE_STREAK_LIMIT, state


def test_commit_failed_counts_as_a_failure(tmp_path, monkeypatch):
    cfg, store, session = _turn_setup(tmp_path)
    provider = _Provider("ok")
    # save 只是异步接受：屏障报失败 = 摘要没落盘 = commit_failed
    monkeypatch.setattr(store, "flush", lambda timeout=10.0: False)

    # 每次多攒 20 条：写回失败时盘上摘要仍可能落盘，未覆盖量会掉下去——那属于
    # "这一轮没到阈值"，不是本用例要测的东西。
    scheduled = [_turn(cfg, store, session, provider, new=20) for _round in range(4)]

    assert provider.calls == FAILURE_STREAK_LIMIT, provider.calls
    assert scheduled == [True] * FAILURE_STREAK_LIMIT + [False], scheduled
    state = compaction_state(session.session_id)
    assert state.outcome == "commit_failed", state
    assert state.state == "idle", "commit_failed 不是异常，state 不许变成 failed"
    assert state.failure_streak == FAILURE_STREAK_LIMIT, state
    assert compaction_guard(session.session_id).blocked is True


def test_empty_and_skipped_are_not_failures(tmp_path):
    cfg, store, session = _turn_setup(tmp_path)
    provider = _Provider("empty")

    scheduled = [_turn(cfg, store, session, provider) for _round in range(5)]
    store.flush(timeout=10)

    assert scheduled == [True] * 5, scheduled
    assert provider.calls == 5, "空摘要只是没压成，不许熔断"
    state = compaction_state(session.session_id)
    assert state.outcome == "empty", state
    assert state.failure_streak == 0, state
    assert compaction_guard(session.session_id).blocked is False

    # skipped（场景边界/身份不符主动放弃）同样不是失败
    with compaction._inflight_lock:
        compaction._states.pop(session.session_id, None)
    skipped = _Provider("ok")
    for _round in range(5):
        assert _turn(cfg, store, session, skipped,
                     expect_identity=("rev-x", "anchor-x")) is True
    store.flush(timeout=10)
    assert skipped.calls == 0, "身份不符时一个请求都不许发"
    state = compaction_state(session.session_id)
    assert state.outcome == "skipped", state
    assert state.failure_streak == 0, state
    assert compaction_guard(session.session_id).blocked is False


def test_a_success_resets_the_failure_streak(tmp_path):
    cfg, store, session = _turn_setup(tmp_path)
    failing = _Provider("raise")
    assert _turn(cfg, store, session, failing) is True
    assert _turn(cfg, store, session, failing) is True
    store.flush(timeout=10)
    assert compaction_state(session.session_id).failure_streak == 2

    ok = _Provider("ok")
    assert _turn(cfg, store, session, ok) is True
    store.flush(timeout=10)
    state = compaction_state(session.session_id)
    assert state.outcome == "ok", state
    assert state.failure_streak == 0, "任意一次成功必须立刻清零"
    assert compaction_guard(session.session_id).blocked is False

    # 清零之后还能继续压（先把未覆盖历史重新攒到触发阈值以上）
    assert _turn(cfg, store, session, ok, new=20) is True
    store.flush(timeout=10)
    assert ok.calls == 2


# ------------------------------------------------- 4. 非助手会话首次压缩逐字节不变

def test_the_first_compaction_request_shape_is_byte_identical(tmp_path):
    """同一份输入 → 摘要请求与改动前逐字节一致（只有"要不要派发"变了）。"""
    from pet.chat.compaction import SUMMARY_PROMPT
    from pet.chat.providers import thinking_payload

    cfg = _config(tmp_path, chat_compact_trigger_messages=20, chat_compact_keep_recent=4)
    store = SessionStore(cfg.dir)
    session = _session(store, 20, chars=5)
    provider = _Provider("ok")

    assert _turn(cfg, store, session, provider, new=0) is True
    store.flush(timeout=10)
    assert provider.calls == 1
    payload = provider.requests[0]

    expected_lines = ["【待摘要对话】"]
    for index in range(1, 17):  # 20 - keep_recent 4 = 16 条进摘要
        label = "用户" if index % 2 == 0 else "助手"
        expected_lines.append(f"{label}: {_content(index, 5)}")
    assert payload["messages"] == [
        {"role": "system", "content": SUMMARY_PROMPT},
        {"role": "user", "content": "\n".join(expected_lines)},
    ]
    assert payload["stream"] is False
    assert payload["max_tokens"] == 600
    assert payload["temperature"] == 0.2
    assert payload["model"] == cfg.chat_settings().active_config.model
    thinking = thinking_payload(cfg.chat_settings().active_config, force_disable=True)
    assert {key: value for key, value in payload.items()
            if key not in {"model", "messages", "stream", "max_tokens", "temperature"}} == thinking


# ------------------------------------------------- 5. 总开关关掉：零请求、不读状态

def test_switch_off_never_touches_the_guard_state(tmp_path, monkeypatch):
    cfg = _config(tmp_path, chat_auto_compact=False,
                  chat_compact_trigger_messages=20, chat_compact_keep_recent=4)
    store = SessionStore(cfg.dir)
    session = _session(store, 40, chars=5)
    provider = _Provider("ok")

    class _NoTouch(dict):
        def _boom(self, *args, **kwargs):
            raise AssertionError("chat_auto_compact=False 时不许读压缩状态")

        get = __getitem__ = __contains__ = pop = __len__ = __iter__ = _boom

    monkeypatch.setattr(compaction, "_states", _NoTouch())
    assert _dispatch(cfg, store, session, provider) is False
    store.flush(timeout=10)
    assert provider.calls == 0


# ------------------------------------------------- 6. 状态表有界

def test_the_state_table_stays_bounded_under_many_sessions(tmp_path):
    cfg = _config(tmp_path, chat_compact_trigger_messages=20, chat_compact_keep_recent=4)

    class _NoSessionStore:
        root = None

        def load(self, session_id, character_id=None):
            return None

    class _Boom:
        def _complete_json(self, payload, provider_config, response_holder):
            raise RuntimeError("down")

    provider_config = cfg.chat_settings().active_config
    for index in range(600):
        compaction._run_safely(
            f"bounded-{index:04d}", CHARACTER, [], (), "", _Boom(),
            provider_config, _NoSessionStore(), None)

    with compaction._inflight_lock:
        tracked = len(compaction._states)
        streaks = [state.failure_streak for state in compaction._states.values()]
    assert tracked <= compaction._MAX_TRACKED_STATES, tracked
    assert tracked > 0
    assert max(streaks) == 1, "每个会话各自记一次失败（不串号）"


# ------------------------------------------------- 7. 降级行文案不误导

def _degraded_messages():
    return [ChatMessage("user", "旧话一条", message_id="d1")]


@pytest.mark.parametrize("status", [
    GUARD_REFILL,
    f"{GUARD_FAILURE_STREAK}:{FAILURE_STREAK_LIMIT}",
])
def test_the_degraded_line_says_paused_and_never_claims_compressed(status):
    text = render_degraded_history(_degraded_messages(), status=status)
    assert "暂停" in text, text
    assert "已压缩" not in text, text
    assert "没有被模型摘要覆盖" not in text, "熔断原因不许退化成泛泛的默认文案"


def test_the_two_guard_lines_are_different_and_existing_branches_are_unchanged():
    refill = render_degraded_history(_degraded_messages(), status=GUARD_REFILL)
    failures = render_degraded_history(
        _degraded_messages(),
        status=f"{GUARD_FAILURE_STREAK}:{FAILURE_STREAK_LIMIT}")
    assert refill != failures
    assert f"{FAILURE_STREAK_LIMIT} 次" in failures, failures
    # 既有分支文案保持原样（有既有测试钉着，这里再钉一次不许被新分支顺手改掉）
    inflight = render_degraded_history(_degraded_messages(), status="inflight")
    assert "尚未完成" in inflight
    failed = render_degraded_history(
        _degraded_messages(), status="failed", failure="RuntimeError")
    assert "RuntimeError" in failed and "没有重试等待" in failed
    plain = render_degraded_history(_degraded_messages())
    assert "这些消息没有被模型摘要覆盖" in plain


# ------------------------------------------------- 8. 接线：装配口与面板读得到熔断事实

def test_the_assistant_turn_labels_the_paused_state(tmp_path):
    """装配口：连续失败到上限时，降级段必须说"已暂停"，而不是泛泛的"没覆盖"。"""
    from tests.test_assistant_turn import _race_config, _summarized_session, _system

    from pet.assistant import turn as asst_turn

    cfg = _race_config(tmp_path)
    store, session = _summarized_session(cfg)
    with compaction._inflight_lock:
        compaction._states[session.session_id] = compaction.CompactionState(
            "failed", "RuntimeError", outcome="failed",
            failure_streak=FAILURE_STREAK_LIMIT, refill=None)
    try:
        system = _system(asst_turn.prepare_turn(cfg, user_text="继续", session=session))
        assert "历史降级摘要" in system
        assert "暂停" in system, system
        assert f"连续失败 {FAILURE_STREAK_LIMIT} 次" in system, "次数要如实说"
        assert "已压缩" not in system
        # 未覆盖历史仍然逐条覆盖（熔断只停"再压一次"，不停降级覆盖）
        assert "未覆盖历史-040" in system
    finally:
        with compaction._inflight_lock:
            compaction._states.pop(session.session_id, None)
        store.flush(timeout=10)


def test_the_assistant_turn_labels_the_rapid_refill_gate(tmp_path):
    """装配口：压了等于没压时，降级段说"暂缓"，同样不是"没覆盖"。"""
    from tests.test_assistant_turn import _race_config, _summarized_session, _system

    from pet.assistant import turn as asst_turn

    cfg = _race_config(tmp_path)
    store, session = _summarized_session(cfg)
    verdict = compaction.refill_guard((100, 4000), (100, 4000))
    with compaction._inflight_lock:
        compaction._states[session.session_id] = compaction.CompactionState(
            "idle", outcome="ok", refill=verdict)
    try:
        system = _system(asst_turn.prepare_turn(cfg, user_text="继续", session=session))
        assert "历史降级摘要" in system
        assert "暂停" in system, system
        assert "压了等于没压" in system
        assert "已压缩" not in system
    finally:
        with compaction._inflight_lock:
            compaction._states.pop(session.session_id, None)
        store.flush(timeout=10)


def test_the_panel_label_says_paused_instead_of_retrying_forever():
    """面板：到上限之后不许再显示"下一轮会重试"——那是在承诺一件不会发生的事。"""
    from pet.assistant.panel import _compaction_display

    one = compaction.CompactionState("failed", "RuntimeError", outcome="failed",
                                     failure_streak=1)
    text, tooltip, kind = _compaction_display(one)
    assert "压缩失败" in text and "下一轮会重试" in tooltip, (text, tooltip)

    limit = compaction.CompactionState("failed", "RuntimeError", outcome="failed",
                                      failure_streak=FAILURE_STREAK_LIMIT)
    text, tooltip, kind = _compaction_display(limit)
    assert "暂停" in text, text
    assert "已压缩" not in text
    # P2 #10：暂停态不再只是"不会重试"，而是**说清可继续的动作**（重试入口在问题行上）
    assert "再试一次" in tooltip, tooltip
    assert "不会再自动重试" not in tooltip, tooltip
    assert "RuntimeError" in tooltip, tooltip
    assert kind == "failed"

    refill = compaction.CompactionState("idle", outcome="ok", omitted_messages=30,
                                       refill=compaction.refill_guard((100, 4000), (100, 4000)))
    text, tooltip, kind = _compaction_display(refill)
    assert text.startswith("已压缩"), text      # 既有文案一个字没改
    assert "暂停" in tooltip, tooltip


def test_the_guard_api_tolerates_junk_inputs():
    """空/畸形输入一律优雅降级：不抛、不当成"已熔断"，也不当成"压得很好"。"""
    from pet.chat.compaction import CompactionGuard, RefillVerdict, guard_for, guard_status

    for junk in (None, "", 0, object(), (None, None), ("a", "b"), (-5, -9)):
        verdict = refill_guard(junk, junk)
        assert isinstance(verdict, RefillVerdict), junk
        assert verdict.new_messages >= 0 and verdict.new_chars >= 0, junk
    assert compaction_guard(None) == CompactionGuard()
    assert compaction_guard("") == CompactionGuard()
    assert guard_for(None) == CompactionGuard()
    assert guard_status(None) == ""
    assert guard_status(CompactionGuard()) == ""
    # 阈值 0 会让闸永远放行，这不该被当成"配好了"（仍然按常量算差多少）
    assert refill_guard((5, 500), (5, 500)).blocked is True


def test_the_first_compaction_request_for_a_roleplay_session_is_byte_identical(tmp_path):
    """角色扮演会话：首次压缩请求同样是 `SUMMARY_PROMPT + STATE_PROMPT`（未变）。"""
    from pet.chat.compaction import STATE_PROMPT, SUMMARY_PROMPT
    from pet.chat.roleplay_state import next_state

    cfg = _config(tmp_path, chat_compact_trigger_messages=20, chat_compact_keep_recent=4)
    store = SessionStore(cfg.dir)
    session = _session(store, 20, chars=5)
    session.roleplay = next_state(None, scene="屋里", cast="阿明：高个子", anchor="m0001")
    assert store.save(session) is True
    assert store.flush(timeout=10) is True
    provider = _Provider("ok")

    assert _turn(cfg, store, session, provider, new=0) is True
    store.flush(timeout=10)
    assert provider.calls == 1
    payload = provider.requests[0]

    expected_lines = ["【待摘要对话】"]
    for index in range(1, 17):
        label = "用户" if index % 2 == 0 else "助手"
        expected_lines.append(f"{label}: {_content(index, 5)}")
    assert payload["messages"] == [
        {"role": "system", "content": SUMMARY_PROMPT + STATE_PROMPT},
        {"role": "user", "content": "\n".join(expected_lines)},
    ]
    assert payload["max_tokens"] == 800, "抽取状态时仍是 800（未变）"
    assert payload["stream"] is False and payload["temperature"] == 0.2
