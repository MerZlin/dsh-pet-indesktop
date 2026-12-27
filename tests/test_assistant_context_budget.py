# -*- coding: utf-8 -*-
"""K2：历史窗口边界与确定性降级覆盖（公共 seam）。

背景（docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md 批 4）：发送窗口是 40 条 /
24000 字，压缩触发旧默认却是 80 条。第 41 条起，消息既被 trim 掉、又没有任何摘要
覆盖——模型永远看不到它们。这里先钉住公共 seam：凡是因窗口被裁掉的消息，必须在
请求里出现，或被一段**有界、明确标记、确定性**的降级摘要逐条覆盖；不是等 80 条
才压，也不是只报一个总数。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from pet.assistant import prompt as asst_prompt
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat import compaction
from pet.chat.models import ChatMessage, ChatSettings
from pet.chat.prompt import PromptBuilder
from pet.config import Config

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
DEGRADED_HEADER = "【历史降级摘要（确定性、非模型生成）】"


def _config(tmp_path, *, auto_compact=True, tools=False):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_auto_compact", auto_compact)
    cfg.set("chat_agent_tools", tools)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    return cfg


def _session(cfg, count):
    session = asst_session.new_session(cfg, provider_id="k2", system_prompt="")
    session.messages = [
        ChatMessage(
            "user" if index % 2 == 0 else "assistant",
            f"历史消息-{index:03d}",
            message_id=f"k2-{index:03d}",
            created_at="",
        )
        for index in range(count)
    ]
    return session


def _system(plan):
    return str(plan.messages[0]["content"])


def _kept(plan):
    return list(plan.messages[1:-1])


def _assert_every_dropped_message_is_covered(plan, count):
    system = _system(plan)
    kept = _kept(plan)
    assert len(kept) <= 40
    assert len(kept) == min(count, 40)
    for index in range(count):
        marker = f"历史消息-{index:03d}"
        if any(marker in item["content"] for item in kept):
            continue
        assert marker in system, f"第 {index} 条既没进请求，也没有被降级摘要覆盖"


@pytest.mark.parametrize("count", [40, 41, 79, 80, 81])
def test_history_window_boundaries_cover_every_trimmed_message(tmp_path, count):
    cfg = _config(tmp_path)
    session = _session(cfg, count)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    _assert_every_dropped_message_is_covered(plan, count)
    if count <= 40:
        assert DEGRADED_HEADER not in _system(plan)
    else:
        assert DEGRADED_HEADER in _system(plan)
        assert f"共 {count - 40} 条" in _system(plan)


def test_24000_char_window_covers_the_trimmed_prefix(tmp_path):
    cfg = _config(tmp_path)
    cfg.data["chat"]["history_message_limit"] = 100
    cfg.data["chat"]["history_char_limit"] = 24000
    session = asst_session.new_session(cfg, provider_id="k2", system_prompt="")
    session.messages = [
        ChatMessage(
            "user",
            f"H{index:03d}|" + "x" * 390,
            message_id=f"char-{index:03d}",
            created_at="",
        )
        for index in range(80)
    ]
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    kept = _kept(plan)
    system = _system(plan)

    assert sum(len(item["content"]) for item in kept) <= 24000
    assert len(kept) < 80, "这个夹具必须真的触发字符裁剪"
    dropped = [item for item in session.messages if item.content not in {m["content"] for m in kept}]
    assert dropped, "夹具没有裁剪任何消息，测试无效"
    for message in dropped:
        assert message.content[:8] in system
    assert DEGRADED_HEADER in system
    block = system.split(DEGRADED_HEADER, 1)[1]
    assert len(DEGRADED_HEADER) + len(block) <= compaction.DEGRADED_HISTORY_CHAR_CAP


def test_single_overlong_message_keeps_tail_and_covers_the_dropped_prefix(tmp_path):
    cfg = _config(tmp_path)
    cfg.data["chat"]["history_message_limit"] = 100
    cfg.data["chat"]["history_char_limit"] = 24000
    session = asst_session.new_session(cfg, provider_id="k2", system_prompt="")
    long_message = ChatMessage(
        "user", "前缀标记PREFIX-|" + "y" * 30000, message_id="long-1", created_at=""
    )
    session.messages = [long_message]
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    kept = _kept(plan)
    assert len(kept) == 1
    assert len(kept[0]["content"]) <= 24000
    assert "前缀标记PREFIX-" in _system(plan)
    assert DEGRADED_HEADER in _system(plan)


def test_many_trimmed_messages_stay_bounded_but_each_is_represented(tmp_path):
    cfg = _config(tmp_path)
    session = _session(cfg, 200)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    system = _system(plan)
    block = system.split(DEGRADED_HEADER, 1)[1]
    assert len(DEGRADED_HEADER) + len(block) <= compaction.DEGRADED_HISTORY_CHAR_CAP
    for index in range(160):
        assert f"历史消息-{index:03d}" in system


def test_chat_prompt_uses_the_same_bounded_coverage(tmp_path):
    settings = ChatSettings(history_message_limit=40, history_char_limit=24000)
    history = [
        ChatMessage(
            "user" if index % 2 == 0 else "assistant",
            f"聊天历史-{index:03d}",
            message_id=f"chat-{index:03d}",
            created_at="",
        )
        for index in range(81)
    ]
    messages = PromptBuilder().build_messages(
        settings, "shenshen", history, "继续", now=NOW
    )
    system = messages[0]["content"]
    kept = [item["content"] for item in messages[1:-1]]
    assert len(kept) == 40
    for index in range(41):
        marker = f"聊天历史-{index:03d}"
        if any(marker in item for item in kept):
            continue
        assert marker in system, "AI 聊天同样不许出现 41–79 条历史黑洞"
    assert DEGRADED_HEADER in system


def test_auto_compact_off_keeps_the_old_window_only_behavior(tmp_path):
    cfg = _config(tmp_path, auto_compact=False)
    session = _session(cfg, 81)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    system = _system(plan)
    assert DEGRADED_HEADER not in system, "关掉自动压缩就不许凭空多出摘要段"
    assert len(_kept(plan)) == 40
    assert "历史消息-000" not in system


def test_chat_auto_compact_off_keeps_the_old_window_behavior(tmp_path):
    cfg = _config(tmp_path, auto_compact=False)
    settings = cfg.chat_settings()
    history = [
        ChatMessage("user", f"关开关历史-{index:03d}", created_at="")
        for index in range(81)
    ]
    messages = PromptBuilder().build_messages(
        settings, "shenshen", history, "继续", now=NOW
    )
    system = messages[0]["content"]
    assert DEGRADED_HEADER not in system
    assert len(messages[1:-1]) == 40
    assert "关开关历史-000" not in system


def test_tools_off_still_covers_history_without_work_record(tmp_path):
    cfg = _config(tmp_path, tools=False)
    session = _session(cfg, 81)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    assert plan.runtime is None
    assert plan.work_record is None
    assert "历史降级摘要" in _system(plan)
    assert "工具工作记录" not in _system(plan)


def test_role_session_gets_no_assistant_work_record_but_keeps_coverage(tmp_path):
    cfg = _config(tmp_path, tools=True)
    session = _session(cfg, 81)
    session.character_id = "shenshen"
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    assert plan.work_record is None
    assert "工具工作记录" not in _system(plan)
    assert "历史降级摘要" in _system(plan)
    assert session.character_id == "shenshen"


def test_degraded_header_is_not_an_unbounded_second_history(tmp_path):
    """降级摘要是有界溢出：240 条被裁消息也不许把请求撑成无界。"""
    cfg = _config(tmp_path)
    session = _session(cfg, 240)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    system = _system(plan)
    assert len(system) <= 24000 + compaction.DEGRADED_HISTORY_CHAR_CAP + 4000
    assert len(_kept(plan)) == 40


def test_time_block_remains_the_last_segment_after_coverage(tmp_path):
    cfg = _config(tmp_path)
    session = _session(cfg, 81)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    assert _system(plan).split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)
