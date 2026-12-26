# -*- coding: utf-8 -*-
"""AI 对话自动压缩（滚动摘要）测试。

覆盖 .scratch/chat-compact/SPEC.md §5 的 8 项：
1. should_compact 条数/字符触发与非法阈值；
2. plan_compaction 的未覆盖 + 尾部保留、covered 单调、幂等；
3. build_summary_request 的旧摘要/新消息/单条截断；
4. render_summary_block 空值；
5. build_messages 注入顺序与 summary_text 为空时的逐字节兼容；
6. 被覆盖消息不进 history；
7. ChatSession 老文件往返与 summary 容错；
8. 配置默认值 / 夹取 / reload 白名单。
另外用真实 SessionStore 验证后台调度落盘且不改 messages。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet import config as config_mod
from pet.chat.compaction import (
    PER_MESSAGE_CHAR_CAP,
    SUMMARY_CHAR_CAP,
    SUMMARY_HEADER,
    SUMMARY_PROMPT,
    build_summary_request,
    plan_compaction,
    render_summary_block,
    schedule_compaction,
    should_compact,
    uncovered_messages,
)
from pet.chat.models import ChatMessage, ChatSession
from pet.chat.prompt import PromptBuilder, ROLEPLAY_GUIDE
from pet.chat.session_store import SessionStore
from pet.config import Config

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


def _messages(count: int, *, content: str = "内容") -> list[ChatMessage]:
    return [
        ChatMessage("user", f"{content}{index}", message_id=f"m{index}")
        for index in range(1, count + 1)
    ]


# ---------------------------------------------------------------- 1. should_compact
def test_should_compact_by_message_count():
    assert should_compact(_messages(3), trigger_messages=3, trigger_chars=10_000) is True
    assert should_compact(_messages(2), trigger_messages=3, trigger_chars=10_000) is False


def test_should_compact_by_character_count():
    messages = [ChatMessage("user", "12345", message_id="a"), ChatMessage("assistant", "12345", message_id="b")]
    assert should_compact(messages, trigger_messages=100, trigger_chars=10) is True
    assert should_compact(messages, trigger_messages=100, trigger_chars=11) is False


def test_should_compact_rejects_empty_or_invalid_thresholds():
    messages = _messages(3)
    assert should_compact([], trigger_messages=1, trigger_chars=1) is False
    for bad in (0, -1, "abc", None, float("nan")):
        assert should_compact(messages, trigger_messages=bad, trigger_chars=1) is False
        assert should_compact(messages, trigger_messages=1, trigger_chars=bad) is False


# ---------------------------------------------------------------- 2. plan_compaction
def test_plan_compaction_skips_covered_and_keeps_recent_tail():
    messages = _messages(6)
    plan = plan_compaction(messages, ("m2",), keep_recent=2)
    assert [m.message_id for m in plan.to_summarize] == ["m1", "m3", "m4"]
    assert plan.covered_ids == ("m2", "m1", "m3", "m4")
    assert [m.message_id for m in plan.keep] == ["m5", "m6"]


def test_plan_compaction_is_monotonic_and_idempotent():
    messages = _messages(6)
    first = plan_compaction(messages, ("m4", "m2"), keep_recent=3)
    assert first.covered_ids[:2] == ("m4", "m2")
    assert first.covered_ids == ("m4", "m2", "m1", "m3")
    second = plan_compaction(messages, first.covered_ids, keep_recent=3)
    assert second.to_summarize == []
    assert second.covered_ids == first.covered_ids


# ---------------------------------------------------------------- 3. summary request
def test_build_summary_request_contains_previous_summary_and_messages():
    long_text = "长" * (PER_MESSAGE_CHAR_CAP + 100)
    messages = [
        ChatMessage("user", long_text, message_id="a"),
        ChatMessage("assistant", "收到", message_id="b"),
    ]
    request = build_summary_request("旧摘要内容", messages)
    assert request[0]["role"] == "system"
    assert request[0]["content"] == SUMMARY_PROMPT
    assert request[1]["role"] == "user"
    body = request[1]["content"]
    assert "旧摘要内容" in body
    assert "用户: " + ("长" * PER_MESSAGE_CHAR_CAP) in body
    assert ("长" * (PER_MESSAGE_CHAR_CAP + 1)) not in body
    assert "助手: 收到" in body


# ---------------------------------------------------------------- 4. render_summary_block
def test_render_summary_block_empty_and_non_empty():
    assert render_summary_block("") == ""
    assert render_summary_block("   \n\t") == ""
    assert render_summary_block(None) == ""
    assert render_summary_block(" 前情 ") == f"{SUMMARY_HEADER}\n前情"


# ---------------------------------------------------------------- 5. PromptBuilder 兼容
def _fixed_history() -> list[ChatMessage]:
    return [
        ChatMessage("user", "早上好", created_at="2026-10-22T10:00:00+00:00", message_id="h1"),
        ChatMessage("assistant", "早上好呀", created_at="2026-10-22T10:01:00+00:00", message_id="h2"),
    ]


def test_build_messages_empty_summary_is_byte_identical():
    builder = PromptBuilder()
    baseline = builder.build_messages(
        _Settings(), "shenshen", _fixed_history(), "今天做什么", now=NOW)
    for empty in (None, "", "   ", "\n\t"):
        assert builder.build_messages(
            _Settings(), "shenshen", _fixed_history(), "今天做什么", now=NOW,
            summary_text=empty,
        ) == baseline


def test_build_messages_injects_summary_between_memory_and_recall():
    builder = PromptBuilder()
    system = builder.build_messages(
        _Settings(), "shenshen", _fixed_history(), "继续", now=NOW,
        memory_text="【关于用户的记忆】记忆段",
        summary_text=render_summary_block("早期剧情摘要"),
        roleplay_enabled=True,
        roleplay_scene="屋里",
    )[0]["content"]
    persona = _Settings().default_system_prompt.strip()
    positions = [
        system.index(persona),
        system.index(ROLEPLAY_GUIDE),
        system.index("【关于用户的记忆】记忆段"),
        system.index("【前情提要】\n早期剧情摘要"),
        # v2d B6：时间块挪到 system 最后一段（它每分钟变，后面不能再跟内容）
        system.index("【时间信息】"),
    ]
    assert positions == sorted(positions)


class _Settings:
    """PromptBuilder 需要的最小设置面（避开 Config 的磁盘/provider 初始化）。"""

    default_system_prompt = "你是一只可爱的桌面宠物。"
    history_message_limit = 40
    history_char_limit = 24000


# ------------------------------------------------- 5b. 与记忆 v2a-fix 共存（合并 gate）
def test_summary_coexists_with_user_snapshot_and_recall_hit(tmp_path):
    """摘要段 / 记忆 user 快照 / recall 命中三段共存：顺序固定，互不吞并。

    v2d B6 起的注入链是「user 快照 → 摘要 → recall 命中 → time」，压缩仍插在
    user 快照之后、recall 之前；命中回写（note_hits）与已见去重必须照旧生效。
    """
    from pet.chat.memory import ChatMemory, memory_payload
    from pet.chat.memory_recall import _SEEN

    saved = dict(_SEEN)
    _SEEN.clear()
    try:
        mem = ChatMemory(tmp_path / "memory.json")
        mem.add("我住在杭州", layer="user")
        mem.add("我不吃辣", layer="user")
        mem.add("那个 Bug 出在网关层", layer="topic")
        hits: list[list[str]] = []
        payload = memory_payload(mem, True)

        history = _fixed_history()
        system = PromptBuilder().build_messages(
            _Settings(), "shenshen", history, "那个 Bug 怎么样了", now=NOW,
            memory_payload=payload,
            summary_text=render_summary_block("早期剧情摘要"),
        )[0]["content"]

        persona = _Settings().default_system_prompt.strip()
        positions = [
            system.index(persona),
            system.index("我住在杭州"),
            system.index(f"{SUMMARY_HEADER}\n早期剧情摘要"),
            system.index("那个 Bug 出在网关层"),
            # v2d B6：时间块是 system 最后一段
            system.index("【时间信息】"),
        ]
        assert positions == sorted(positions), system
        assert "【相关记忆】" in system
        # 命中回写仍生效（真回写）：默认 note_hits 落盘 topic 的 last_hit_at
        assert mem.flush_hits(5.0) is True
        topic = next(entry for entry in mem.load() if entry["text"] == "那个 Bug 出在网关层")
        assert topic.get("last_hit_at"), "命中回写没落盘"
        # 上报口径：本轮被注入条目的 id 全部交给 note_hits（不只 topic）
        payload.note_hits = hits.append
        PromptBuilder().build_messages(
            _Settings(), "shenshen", history, "那个 Bug 怎么样了", now=NOW,
            memory_payload=payload, summary_text=render_summary_block("早期剧情摘要"),
        )
        assert hits == [[topic["id"]]]
    finally:
        _SEEN.clear()
        _SEEN.update(saved)


def test_summary_present_but_first_turn_does_not_recall(tmp_path):
    """首轮（无历史）不命中：摘要与 user 快照照常注入，recall 段缺席。"""
    from pet.chat.memory import ChatMemory, memory_payload
    from pet.chat.memory_recall import _SEEN

    saved = dict(_SEEN)
    _SEEN.clear()
    try:
        mem = ChatMemory(tmp_path / "memory.json")
        mem.add("我住在杭州", layer="user")
        mem.add("那个 Bug 出在网关层", layer="topic")
        system = PromptBuilder().build_messages(
            _Settings(), "shenshen", [], "那个 Bug 怎么样了", now=NOW,
            memory_payload=memory_payload(mem, True),
            summary_text=render_summary_block("早期剧情摘要"),
        )[0]["content"]
        assert "我住在杭州" in system
        assert f"{SUMMARY_HEADER}\n早期剧情摘要" in system
        assert "【相关记忆】" not in system
        assert "那个 Bug 出在网关层" not in system
    finally:
        _SEEN.clear()
        _SEEN.update(saved)


def test_summary_does_not_disturb_seen_dedup_across_turns(tmp_path):
    """已见去重照旧：同一会话第二轮起，第 3 个名额跳过上一轮已注入的条目。"""
    from pet.chat.memory import ChatMemory, memory_payload
    from pet.chat.memory_recall import _SEEN

    saved = dict(_SEEN)
    _SEEN.clear()
    try:
        mem = ChatMemory(tmp_path / "memory.json")
        mem.add("我住在杭州", layer="user")
        for index in range(4):
            mem.add(f"网关故障记录{index}", layer="fact")
        payload = memory_payload(mem, True)
        history = _fixed_history()
        summary = render_summary_block("早期剧情摘要")

        first = PromptBuilder().build_messages(
            _Settings(), "shenshen", history, "网关故障怎么办", now=NOW,
            memory_payload=payload, summary_text=summary,
        )[0]["content"]
        second = PromptBuilder().build_messages(
            _Settings(), "shenshen", history, "网关故障怎么办", now=NOW,
            memory_payload=payload, summary_text=summary,
        )[0]["content"]

        def recalled(text: str) -> set[str]:
            section = text.split("【相关记忆】", 1)[1]
            return {line for line in section.splitlines() if "网关故障记录" in line}

        assert len(recalled(first)) == 3
        assert recalled(second) != recalled(first), "已见去重应替换第 3 个名额"
        assert f"{SUMMARY_HEADER}\n早期剧情摘要" in second, "摘要不因去重消失"
        assert "我住在杭州" in second, "user 快照每轮恒定注入，与去重无关"
    finally:
        _SEEN.clear()
        _SEEN.update(saved)


# ---------------------------------------------------------------- 6. covered 不进 history
def test_covered_messages_are_not_in_send_side_history():
    all_messages = [
        ChatMessage("user", "旧内容一", created_at="2026-10-22T09:00:00+00:00", message_id="c1"),
        ChatMessage("assistant", "旧内容二", created_at="2026-10-22T09:01:00+00:00", message_id="c2"),
        ChatMessage("user", "新内容", created_at="2026-10-22T11:00:00+00:00", message_id="c3"),
    ]
    covered = {"c1", "c2"}
    history = uncovered_messages(all_messages, covered)
    messages = PromptBuilder().build_messages(
        _Settings(), "shenshen", history, "继续", now=NOW,
        summary_text=render_summary_block("旧内容摘要"),
    )
    joined = "\n".join(item["content"] for item in messages)
    assert "旧内容一" not in joined
    assert "旧内容二" not in joined
    assert "新内容" in joined
    assert "【前情提要】\n旧内容摘要" in messages[0]["content"]


# ---------------------------------------------------------------- 7. ChatSession 往返
def _raw_session(**extra) -> dict:
    raw = {"session_id": "s1", "character_id": "shenshen", "messages": []}
    raw.update(extra)
    return raw


def test_old_session_without_summary_round_trips_without_summary_key():
    session = ChatSession.from_dict(_raw_session())
    assert session.summary == {}
    assert "summary" not in session.to_dict()


def test_session_summary_round_trips_verbatim():
    summary = {"text": "摘要", "covered": ["m1", "m2"], "updated_at": "2026-10-22T12:00:00+00:00"}
    session = ChatSession.from_dict(_raw_session(summary=summary))
    assert session.summary == summary
    assert session.to_dict()["summary"] == summary


def test_session_summary_tolerates_bad_shapes():
    for bad in ("text", [], {"text": "t"}, {"covered": "m1"}, {"text": "t", "covered": None}):
        assert ChatSession.from_dict(_raw_session(summary=bad)).summary == {}


def test_summary_round_trip_keeps_messages_order_and_content():
    original = _messages(4)
    session = ChatSession("s1", "shenshen", "p", "prompt", messages=original,
                          summary={"text": "t", "covered": ["m1"], "updated_at": "now"})
    restored = ChatSession.from_dict(session.to_dict())
    assert [(m.role, m.content, m.message_id) for m in restored.messages] == [
        (m.role, m.content, m.message_id) for m in original
    ]


# ---------------------------------------------------------------- 8. 配置默认值/夹取
def _config_with(tmp_path, data: dict) -> Config:
    cfg_dir = tmp_path / config_mod.APP_DIR_NAME
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps({"version": 4, **data}, ensure_ascii=False), encoding="utf-8")
    return Config(tmp_path)


def test_chat_compaction_config_defaults(tmp_path):
    cfg = Config(tmp_path)
    assert cfg.get("chat_auto_compact") is True
    assert cfg.get("chat_compact_trigger_messages") == 40
    assert cfg.get("chat_compact_trigger_chars") == 24000
    assert cfg.get("chat_compact_keep_recent") == 12


def test_chat_compaction_config_is_clamped_on_load(tmp_path):
    cfg = _config_with(tmp_path, {
        "chat_auto_compact": "false",
        "chat_compact_trigger_messages": 1,
        "chat_compact_trigger_chars": 999999,
        "chat_compact_keep_recent": -3,
    })
    assert cfg.get("chat_auto_compact") is False
    assert cfg.get("chat_compact_trigger_messages") == 20
    assert cfg.get("chat_compact_trigger_chars") == 200000
    assert cfg.get("chat_compact_keep_recent") == 4


def test_chat_compaction_config_is_clamped_on_set(tmp_path):
    cfg = Config(tmp_path)
    cfg.set("chat_compact_trigger_messages", 1)
    cfg.set("chat_compact_trigger_chars", 999999)
    cfg.set("chat_compact_keep_recent", 999)
    cfg.set("chat_auto_compact", "false")
    assert cfg.get("chat_compact_trigger_messages") == 20
    assert cfg.get("chat_compact_trigger_chars") == 200000
    assert cfg.get("chat_compact_keep_recent") == 100
    assert cfg.get("chat_auto_compact") is False


# ---------------------------------------------------------------- 后台调度落盘
def test_schedule_compaction_persists_summary_without_touching_messages(tmp_path):
    cfg = Config(tmp_path)
    cfg.set("chat_compact_trigger_messages", 20)
    cfg.set("chat_compact_keep_recent", 4)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    store.save(session)

    done = threading.Event()
    captured: dict = {}

    class _Provider:
        def _complete_json(self, payload, provider_config, response_holder):
            captured["request"] = payload
            return {"content": "后台摘要"}

    def _on_summary(session_id, summary, session_updated_at):
        captured["session_id"] = session_id
        captured["summary"] = summary
        captured["session_updated_at"] = session_updated_at
        done.set()

    try:
        scheduled = schedule_compaction(
            config=cfg,
            store=store,
            session_id=session.session_id,
            character_id="shenshen",
            messages=session.messages,
            covered_ids=(),
            prev_summary="",
            provider=_Provider(),
            provider_config=cfg.chat_settings().active_config,
            on_summary=_on_summary,
        )
        assert scheduled is True
        assert done.wait(10), "后台压缩未在时限内完成"
    finally:
        store.flush(timeout=10)

    assert captured["session_id"] == session.session_id
    assert captured["summary"]["text"] == "后台摘要"
    assert len(captured["summary"]["covered"]) == 18  # 22 - keep_recent 4
    assert captured["summary"]["updated_at"]
    assert captured["request"]["stream"] is False

    fresh = store.load(session.session_id, "shenshen")
    assert fresh is not None
    assert captured["session_updated_at"] == fresh.updated_at
    assert fresh.summary["text"] == "后台摘要"
    assert [m.message_id for m in fresh.messages] == [f"m{i}" for i in range(1, 23)]


def test_schedule_compaction_guard_switch_off(tmp_path):
    cfg = Config(tmp_path)
    cfg.set("chat_auto_compact", False)
    assert schedule_compaction(
        config=cfg, store=None, session_id="s1", character_id="shenshen",
        messages=_messages(200), provider=None, provider_config=None,
    ) is False


def test_schedule_compaction_guard_below_threshold(tmp_path):
    cfg = Config(tmp_path)
    assert schedule_compaction(
        config=cfg, store=None, session_id="s1", character_id="shenshen",
        messages=_messages(2), provider=None, provider_config=None,
    ) is False


def test_summary_cap_constant_is_exported():
    # SUMMARY_CHAR_CAP 是消费方/测试共用的上限常量，避免两处各写一个数字。
    assert SUMMARY_CHAR_CAP == 1200


# ---------------------------------------------------------------- 设置组
def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_settings_toggle_writes_back_and_defaults_on(tmp_path, monkeypatch):
    """「对话自动压缩」开关：默认开、拨到关后写回、重开读回关闭态。"""
    import pet.modern_settings_dialog as settings_mod
    from pet.chat.ai_settings_page import _AiSettingsPage

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    config = Config(tmp_path)
    page = _AiSettingsPage(config)
    try:
        assert page.chat_auto_compact.isChecked() is True  # 默认开
        page.chat_auto_compact.setChecked(False)
        page.save()
        assert config.get("chat_auto_compact") is False
        reopened = _AiSettingsPage(config)
        try:
            assert reopened.chat_auto_compact.isChecked() is False
        finally:
            reopened.deleteLater()
    finally:
        page.deleteLater()


def test_settings_row_claimed_in_ai_domain(tmp_path, monkeypatch):
    """行必须挂在「AI 与对话」域的「对话历史」组里，不掉进「待分类（开发期）」。"""
    import pet.modern_settings_dialog as settings_mod
    from pet.modern_settings_dialog import ModernSettingsDialog, SettingRow

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dlg = ModernSettingsDialog(Config(tmp_path), include_ai=True)
    try:
        pages = [dlg.pages.widget(i) for i in range(dlg.pages.count())]
        row = dlg.findChild(SettingRow, "settingRow_chat_auto_compact")
        assert row is not None
        assert any(page.isAncestorOf(row) for page in pages), "行没挂进任何设置域"
        domain = next(
            page for page in pages if page.isAncestorOf(row)
        )
        assert dlg.sidebar.item(dlg.pages.indexOf(domain)).text() == "AI 与对话"
        from PySide6.QtWidgets import QLabel

        assert "对话历史" in [label.text() for label in dlg.findChildren(QLabel)]
    finally:
        dlg.close()


# ---------------------------------------------------------------- 真实发送路径
def _window_with_summary(tmp_path, monkeypatch):
    """真实 ChatWindow：6 条已落盘历史，前 3 条被摘要覆盖，发送时的 payload 由 test 断言。"""
    from pet.chat.widgets import ChatWindow

    _qapp()
    window = ChatWindow(Config(tmp_path), "shenshen")
    sent: list = []
    monkeypatch.setattr(window.service, "send", lambda *a, **k: sent.append(a))
    session = window.session
    session.messages = [
        ChatMessage("user" if index % 2 == 0 else "assistant", f"旧话{index}", message_id=f"m{index}")
        for index in range(6)
    ]
    session.summary = {
        "text": "用户喜欢喝冰美式。",
        "covered": ["m0", "m1", "m2"],
        "updated_at": "2026-10-22T00:00:00+00:00",
    }
    assert window.store.save(session) is True
    return window, sent


def _payload_messages(call) -> list[dict]:
    return call[0]


def _body(entries) -> list[str]:
    """用户消息带「[日期 时间] 」时间标记，断言只看正文。"""
    return [str(entry).rsplit("] ", 1)[-1] for entry in entries]


def test_send_path_drops_covered_history_and_injects_summary(tmp_path, monkeypatch):
    """真实发送路径：被 covered 的旧消息不进 payload，摘要段进 system 末尾。"""
    window, sent = _window_with_summary(tmp_path, monkeypatch)
    try:
        window.input.setPlainText("今天喝什么")
        window.send_message()
        assert len(sent) == 1
        messages = _payload_messages(sent[0])
        system = messages[0]["content"]
        assert SUMMARY_HEADER in system and "用户喜欢喝冰美式。" in system
        history = _body([m["content"] for m in messages[1:-1]])
        assert history == ["旧话3", "旧话4", "旧话5"], "被覆盖的旧消息不应进 payload"
        assert messages[-1] == {"role": "user", "content": "今天喝什么"}
        # 原文全量留盘：会话自己的 messages 一条不少
        assert [m.content for m in window.session.messages[:6]] == [f"旧话{i}" for i in range(6)]
    finally:
        window.close()
        window.deleteLater()


def test_send_path_switch_off_is_the_old_behavior(tmp_path, monkeypatch):
    """关掉总开关：完整历史照发、摘要段不注入（已落盘的 summary 保留不删）。"""
    window, sent = _window_with_summary(tmp_path, monkeypatch)
    try:
        window.config.set("chat_auto_compact", False)
        window.input.setPlainText("今天喝什么")
        window.send_message()
        assert len(sent) == 1
        messages = _payload_messages(sent[0])
        assert SUMMARY_HEADER not in messages[0]["content"]
        history = _body([m["content"] for m in messages[1:-1]])
        assert history == [f"旧话{i}" for i in range(6)]
        assert window.session.summary["covered"] == ["m0", "m1", "m2"], "关开关不删盘上摘要"
    finally:
        window.close()
        window.deleteLater()


# ---------------------------------------------------------------- K2：窗口/触发对齐
def test_default_trigger_matches_the_send_window(tmp_path):
    """K2：默认触发阈值必须就是发送窗口，不能等到 80 条才压而 40 条就 trim。"""
    from pet.chat.compaction import DEFAULT_TRIGGER_MESSAGES

    cfg = Config(tmp_path)
    settings = cfg.chat_settings()
    assert settings.history_message_limit == 40
    assert DEFAULT_TRIGGER_MESSAGES == 40
    assert cfg.get("chat_compact_trigger_messages") == settings.history_message_limit


def test_schedule_compaction_fires_at_the_send_window_not_at_80(tmp_path):
    """40 条未覆盖历史就该安排压缩；旧默认 80 会让第 41 条起形成黑洞。"""
    cfg = Config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(40)
    store.save(session)
    started = threading.Event()
    release = threading.Event()

    class _Provider:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(5)
            return {"content": "窗口摘要"}

    try:
        scheduled = schedule_compaction(
            config=cfg,
            store=store,
            session_id=session.session_id,
            character_id="shenshen",
            messages=session.messages,
            provider=_Provider(),
            provider_config=cfg.chat_settings().active_config,
        )
        assert scheduled is True
        assert started.wait(5), "40 条时必须真的派出压缩，而不是等 80"
    finally:
        release.set()
        store.flush(timeout=10)


def test_alignment_caps_a_configured_trigger_above_the_send_window(tmp_path):
    """即使有人把触发阈值写成 80，窗口 40 一到也必须安排压缩。"""
    cfg = Config(tmp_path)
    cfg.set("chat_compact_trigger_messages", 80)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(40)
    store.save(session)
    started = threading.Event()
    release = threading.Event()

    class _Provider:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(5)
            return {"content": "对齐摘要"}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id="shenshen", messages=session.messages,
            provider=_Provider(), provider_config=cfg.chat_settings().active_config,
        ) is True
        assert started.wait(5)
    finally:
        release.set()
        store.flush(timeout=10)


def test_compaction_state_reports_inflight_and_failure(tmp_path):
    """K2 竞态：在途/失败必须是可读状态，装配口据此注入确定性降级事实。"""
    from pet.chat.compaction import compaction_state

    cfg = Config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(40)
    store.save(session)
    started = threading.Event()
    release = threading.Event()

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(5)
            return {"content": "模型摘要"}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id="shenshen", messages=session.messages,
            provider=_Blocking(), provider_config=cfg.chat_settings().active_config,
        ) is True
        assert started.wait(5)
        assert compaction_state(session.session_id).state == "inflight"
    finally:
        release.set()
        store.flush(timeout=10)

    deadline = __import__("time").monotonic() + 10
    while compaction_state(session.session_id).state != "idle" and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)
    assert compaction_state(session.session_id).state == "idle"

    class _Failing:
        def _complete_json(self, payload, provider_config, response_holder):
            raise RuntimeError("provider down")

    session2 = store.create("shenshen", "openai-main", "prompt")
    session2.messages = _messages(40)
    store.save(session2)
    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session2.session_id,
            character_id="shenshen", messages=session2.messages,
            provider=_Failing(), provider_config=cfg.chat_settings().active_config,
        ) is True
        deadline = __import__("time").monotonic() + 10
        while compaction_state(session2.session_id).state != "failed" and __import__("time").monotonic() < deadline:
            __import__("time").sleep(0.01)
        state = compaction_state(session2.session_id)
        assert state.state == "failed"
        assert "RuntimeError" in state.failure
    finally:
        store.flush(timeout=10)
